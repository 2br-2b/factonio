"""`/v2` specialist reviews: a Unit's ``specialist_review`` (`GET /v2/workstreams/{workstream}`, the
``specialist_rejection`` inbox item) and a Repository's policy view (`GET /v2/repos`, `GET /v2/repos/{slug}`).

Pure core (zero I/O): `unit_request` names the target, live head and base a Unit's review is decided at,
`review_view` serves one review decided by `repos.specialist_gate` (never re-decided here) as text with the
server's labels, tones and pinned `ActionV2` list, and `policy_view` / `policy_summary` serve the stored policy.
Thin shell: `with_reviews` decides the reviews of one workstream through `specialist_gate.specialist_reviews` over
the request's lent read snapshots, only for a Unit whose Repository stores a policy or whose exact target any
Workstream recorded a roster for (`rosters`, one index per `trail.db` revision, extended by appended rows; otherwise
it reads nothing); `review_versions` keys a memoized view by the reviews it decided, re-decided per read, and by
whether a target it left undecided gained a roster, since a target's rounds, rostered Cards and countersigns may live
in any Workstream.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Hashable, Mapping, Sequence
from typing import Any, NamedTuple, Optional

from ..config.config import get_repo, resolve_phase_model
from ..config.config.specialists import specialist_policy_view, stored_policy
from ..foundation.validators import FULL_SHA_RE
from ..foundation.vocabulary import HOLDOUT_REDACTED
from ..metrics.workstream_summary import (
    change_lifecycle, unit_change, unit_gate_snapshot, unit_head, workstream_projection,
)
from ..metrics.workstream_summary.core import local_round_current
from ..repos.registry import SPECIALIST_POLICY_OWNER_ONLY_ERROR
from ..repos.specialist_gate import (
    RosterIndex, repo_spellings, review_applies, roster_index, specialist_reviews,
)
from . import actions
from .served import served_text
from .workstream_actions import WorkstreamFacts, retry_reason, retry_round, unit_policy
from .workstream_units import lifecycle_unit, safe_card_id

TEXT_MAX = 2000
# Served ``(label, tone)`` of each review / reviewer state; an unknown state reads as blocking (fail closed).
REVIEW_LABELS: dict[str, tuple[str, str]] = {
    "blocked": ("Blocked", "bad"), "pass": ("Passed", "ok"), "countersigned": ("Countersigned", "info"),
    "not_applicable": ("Not required", "muted"), "not_recorded": ("Not recorded", "warn"),
}
REVIEWER_LABELS: dict[str, tuple[str, str]] = {
    "pending": ("Running", "info"), "not_started": ("Not started", "warn"), "missing": ("No result", "warn"),
    "stale": ("Stale", "warn"), "crashed": ("Crashed", "bad"), "malformed": ("Unreadable", "bad"),
    "pass": ("Passed", "ok"), "reject": ("Rejected", "bad"), "inconclusive": ("Inconclusive", "warn"),
}
_MODEL_KEYS = ("provider", "model", "reasoning_effort", "source")
_ROUND_TEXT = ("ts", "base_branch", "branch", "workstream")


# --- Unit reviews (pure) -------------------------------------------------------------------------------------------


def _full_sha(value: Any) -> Optional[str]:
    return value.lower() if isinstance(value, str) and FULL_SHA_RE.fullmatch(value) else None


def unit_request(unit: Mapping[str, Any], change_gates: Any) -> Optional[dict[str, Any]]:
    """``{repo, target, live_head, target_base, change_id, lifecycle}`` of a Unit's Change: a numbered Change at the
    ``(head, base)`` pair its newest Merge Gate snapshot records, only while that snapshot is ``ok`` and fresh for the
    Unit's head (the pair the landing gate reads live), else at the Unit's head against an unknown base; a local
    branch at the head and base of its current round (`local_round_current`, as `change_view` serves it) over the
    Cards its Repository stamped at a full SHA (never another Repository's stamp of the same branch). A missing head
    or base is passed as ``None``, so a required review blocks as ``stale`` (fail closed). ``lifecycle`` is the
    Change's `change_lifecycle` (``open`` for a local branch), so a closed Change's review is served read-only. A
    merged Unit's request is ``landed`` (`specialist_gate.landed_review`: pinned to what its landing recorded, never
    a snapshot). ``None`` for a Unit without a Change."""
    change = unit_change(str(unit["key"]), unit["cards"])
    if change is None:
        return None
    repo, cid = change
    numbered = unit["kind"] == "pr" and type(cid) is int
    if unit["merged"]:
        return {"repo": repo, "target": {"pr_number": cid} if numbered else {"branch": cid}, "change_id": cid,
                "live_head": None, "target_base": None, "landed": True}
    if numbered:
        gate = unit_gate_snapshot(unit, change_gates)
        snap = gate["snapshot"] if gate is not None and not gate["stale"] and gate["snapshot"].get("ok") is True \
            else {}
        head, base = _full_sha(snap.get("head_sha")), snap.get("base_branch")
        pinned = head is not None and isinstance(base, str) and bool(base.strip())
        return {"repo": repo, "target": {"pr_number": cid}, "change_id": cid,
                "live_head": head if pinned else unit_head(unit["cards"]), "target_base": base if pinned else None,
                "lifecycle": change_lifecycle(unit, change_gates)}
    current, _ = local_round_current([c for c in unit["cards"] if isinstance(t := c.get("local_target"), Mapping)
                                      and t.get("repo") == repo and t.get("branch") == cid
                                      and _full_sha(t.get("head_sha"))])
    newest = current["local_target"] if current is not None else {}
    return {"repo": repo, "target": {"branch": cid}, "change_id": cid, "live_head": _full_sha(newest.get("head_sha")),
            "target_base": newest.get("base_branch"), "lifecycle": change_lifecycle(unit, change_gates)}


def _text(value: Any, roots: Sequence[str], limit: int = TEXT_MAX) -> Optional[str]:
    """Served text; a withheld string reads as the redaction marker, never as absent."""
    if not isinstance(value, str) or not value.strip():
        return None
    return served_text(value, limit, roots) or HOLDOUT_REDACTED


def _model(value: Any, roots: Sequence[str]) -> Optional[dict[str, Optional[str]]]:
    if not isinstance(value, Mapping) or not value:
        return None
    return {k: served_text(value.get(k), 200, roots) for k in _MODEL_KEYS}


def _reviewer(row: Mapping[str, Any], roots: Sequence[str]) -> dict[str, Any]:
    label, tone = REVIEWER_LABELS.get(str(row.get("state")), REVIEWER_LABELS["malformed"])
    act = row.get("action")
    return {"id": str(row.get("id")), "name": _text(row.get("name"), roots, 80) or str(row.get("id")),
            "role": str(row.get("role")), "state": str(row.get("state")), "label": label, "tone": tone,
            "verdict": row.get("verdict") if isinstance(row.get("verdict"), str) else None,
            "reason": _text(row.get("reason"), roots),
            "findings": [_text(f, roots) or HOLDOUT_REDACTED for f in row.get("findings") or ()],
            "model": _model(row.get("model"), roots),
            "card_id": safe_card_id(row.get("card_id")),
            "head_sha": _full_sha(row.get("head_sha")), "brief_sha256": row.get("brief_sha256"),
            "action": act[:1].upper() + act[1:] if isinstance(act, str) and act else None}


def redacted_review(review: Mapping[str, Any], roots: Sequence[str]) -> dict[str, Any]:
    """``review`` (`specialist_gate.specialist_review`) in its own shape with the free text `review_view` serves
    (the reason and every reviewer's name, reason and findings, history included) withheld under the host ``roots``
    exactly as there; ids, digests, heads and revisions are kept as is."""
    def row(r: Mapping[str, Any]) -> dict[str, Any]:
        return {**r, "name": _text(r.get("name"), roots, 80) or r.get("id"), "reason": _text(r.get("reason"), roots),
                "findings": [_text(f, roots) or HOLDOUT_REDACTED for f in r.get("findings") or ()]}

    return {**review, "reason": _text(review.get("reason"), roots),
            "reviewers": [row(r) for r in review.get("reviewers") or ()],
            "history": [{**h, "reviewers": [row(r) for r in h.get("reviewers") or ()]}
                        for h in review.get("history") or ()]}


def _round(round_: Optional[Mapping[str, Any]], roots: Sequence[str]) -> Optional[dict[str, Any]]:
    if round_ is None:
        return None
    return {"id": str(round_["id"]), "index": round_.get("index"), "head_sha": _full_sha(round_.get("head_sha")),
            "policy_revision": round_.get("policy_revision"),
            "pr_number": round_["pr_number"] if type(round_.get("pr_number")) is int else None,
            "rostered": round_.get("rostered") is True,
            **{k: served_text(round_.get(k), 200, roots) for k in _ROUND_TEXT}}


def review_actions(review: Mapping[str, Any], request: Mapping[str, Any], *, slug: Optional[str],
                   retry_reason: Optional[str] = None) -> list[dict[str, Any]]:
    """``countersign_specialists`` of a review the server judged countersignable (every required reviewer completed,
    at least one ``reject`` / ``inconclusive``), pinned to its exact failing set, required revision, live head and
    base (disabled while a Build retry runs); ``revoke_countersign`` of the countersign that decided it. None without
    a registered slug or a full live head."""
    head, cid = _full_sha(request.get("live_head")), request.get("change_id")
    if slug is None or head is None:
        return []
    if review["state"] == "countersigned" and isinstance(review.get("countersign_id"), str):
        return [actions.revoke_countersign_action(repo=slug, change_id=cid, countersign_id=review["countersign_id"])]
    failing = list(review.get("failing_reviewer_ids") or ())
    if review["state"] != "blocked" or not review.get("countersignable") or not failing \
            or not isinstance(review.get("policy_revision"), str):
        return []
    return [actions.countersign_specialists_action(
        repo=slug, change_id=cid, expected_head_sha=head, specialist_reviewer_ids=failing,
        policy_revision=review["policy_revision"], base_branch=request.get("target_base"),
        disabled_reason=retry_reason)]


def review_view(decided: Optional[Mapping[str, Any]], *, slug: Optional[str], roots: Sequence[str] = (),
                retry_reason: Optional[str] = None) -> Optional[dict[str, Any]]:
    """The served ``specialist_review`` of one decided review (``decided``: `unit_request` plus ``review``), or
    ``None`` when nothing applies (no policy and no roster, `specialist_gate.review_applies`). A ``landed`` review is
    read-only: pinned to its landed round's head and base, with no action; so is a closed Change's (the countersign
    route refuses it), pinned to its live head and base."""
    review = decided.get("review") if decided is not None else None
    landed = decided is not None and decided.get("landed") is True
    if decided is None or review is None or not (review_applies(review) or landed and review["history"]):
        return None
    label, tone = REVIEW_LABELS.get(str(review["state"]), REVIEW_LABELS["blocked"])
    read_only = landed or decided.get("lifecycle") == "closed"
    pin = review.get("round") or {} if landed else {"head_sha": decided.get("live_head"),
                                                    "base_branch": decided.get("target_base")}
    return {"state": str(review["state"]), "label": label, "tone": tone,
            "reason": _text(review.get("reason"), roots) or label,
            "policy_revision": review.get("policy_revision"), "head_sha": _full_sha(pin.get("head_sha")),
            "base_branch": served_text(pin.get("base_branch"), 200, roots),
            "round": _round(review.get("round"), roots), "countersignable": review.get("countersignable") is True,
            "failing_reviewer_ids": list(review.get("failing_reviewer_ids") or ()),
            "countersign_id": review.get("countersign_id"),
            "reviewers": [_reviewer(r, roots) for r in review.get("reviewers") or ()],
            "history": [{**(_round(h, roots) or {}), "reviewers": [_reviewer(r, roots) for r in h.get("reviewers") or ()]}
                        for h in review.get("history") or ()],
            "actions": [] if read_only else review_actions(review, decided, slug=slug, retry_reason=retry_reason)}


def unit_review(unit: Mapping[str, Any], facts: WorkstreamFacts) -> Optional[dict[str, Any]]:
    """The served ``specialist_review`` of one Unit row of `workstreams.project_view` (``None`` when nothing applies),
    its countersign pinned to the registered slug of the Change's Repository and disabled while a Build retry
    runs."""
    decided = facts.specialist_reviews.get(str(unit["key"]))
    if decided is None:
        return None
    retry = retry_round(unit["cards"])
    slug = unit_policy({"repo": decided["repo"]}, facts)[2] if str(decided["repo"]).strip() else None
    return review_view(decided, slug=slug, roots=facts.host_roots,
                       retry_reason=retry_reason(retry, facts.meta.get("max_retries")) if retry is not None else None)


# --- Unit reviews (thin shell) -------------------------------------------------------------------------------------


def _has_policy(registry: Mapping[str, Any], repo: Any) -> bool:
    try:
        entry = get_repo(repo, dict(registry)) if isinstance(repo, str) and repo.strip() else None
    except ValueError:
        return False
    return entry is not None and stored_policy(entry) != []  # an invalid stored value counts (fail closed)


def _spellings(registry: Mapping[str, Any], repo: Any) -> tuple[str, ...]:
    """The ``repo_slug`` spellings the gate reads ``repo``'s rows under (`specialist_gate.repo_spellings`)."""
    try:
        entry = get_repo(repo, dict(registry)) if isinstance(repo, str) and repo.strip() else None
    except ValueError:
        entry = None
    return repo_spellings(entry or {"repo": str(repo or ""), "slug": ""})


def _applies(registry: Mapping[str, Any], index: RosterIndex, repo: Any, target: Optional[Mapping[str, Any]] = None
             ) -> bool:
    """Whether a review may apply: the Repository stores a policy, or any Workstream recorded a roster of ``target``
    (of any of its targets when ``None``) in ``index`` (`specialist_gate.roster_index`)."""
    if _has_policy(registry, repo):
        return True
    keys = _spellings(registry, repo)
    return index.covers(keys, target) if target is not None else bool(index.of(keys)[0])


Requests = tuple[tuple[str, str], ...]  # sorted ``(Unit key, canonical JSON `unit_request`)`` of one view
# Sorted ``(repo, canonical JSON target)`` a view left undecided.
Skipped = tuple[tuple[str, str], ...]
# Its requests, the digest of the reviews decided for them and its undecided targets (`with_reviews`).
Reviewed = tuple[Requests, str, Skipped]


def _card_targets(cards: Sequence[Mapping[str, Any]]) -> set[tuple[str, str]]:
    """``(repo, canonical JSON target)`` of every Change or branch a card's ``pr`` / ``local_target`` names: a
    superset of its Units' `unit_request` targets, read without folding the Units."""
    out = set()
    for card in cards:
        for field, key, name in (("pr", "number", "pr_number"), ("local_target", "branch", "branch")):
            ref = card.get(field)
            if isinstance(ref, Mapping) and isinstance(ref.get("repo"), str) and ref["repo"].strip() \
                    and ref.get(key) is not None:
                out.add((ref["repo"], json.dumps({name: ref[key]}, sort_keys=True, default=str)))
    return out


def with_reviews(facts: WorkstreamFacts, registry: Mapping[str, Any], *, trail_conn: Optional[sqlite3.Connection],
                 kanban_conn: Optional[sqlite3.Connection], repos: Sequence[str], index: RosterIndex
                 ) -> tuple[WorkstreamFacts, Reviewed]:
    """``(facts with specialist_reviews, what it decided)``: each Unit whose review may apply (`_applies` for its
    exact target, whichever Workstream recorded the roster, linked local-first rounds included) gets `unit_request`
    plus its ``review`` read over the lent connections (each inside the caller's read snapshot); the other targets
    are returned as skipped, so `review_versions` re-keys the view once one gains a roster. Reads nothing when no
    ``repos`` entry (every Repository its cards name) may need a review.
    shortcut: the Units are folded twice for such a workstream (here and in `project_view`); pass the fold through
    `WorkstreamFacts` if a policy-heavy board makes it measurable."""
    if not any(_applies(registry, index, r) for r in (*repos, facts.meta.get("repo")) if r):
        return facts, ((), "", tuple(sorted(_card_targets(facts.cards))))
    _, units, _ = workstream_projection(facts.workstream, facts.cards, facts.meta, facts.meta.get("governing_trail"),
                                        arenas=facts.arenas)
    requests: dict[str, dict[str, Any]] = {}
    skipped: set[tuple[str, str]] = set()
    for unit in units:
        if (req := unit_request(lifecycle_unit(unit, facts), facts.meta.get("change_gates"))) is None:
            continue
        if _applies(registry, index, req["repo"], req["target"]):
            requests[str(unit["key"])] = req
        else:
            skipped.add((str(req["repo"]), json.dumps(req["target"], sort_keys=True)))
    decided = specialist_reviews(requests, registry, trail_conn=trail_conn, kanban_conn=kanban_conn) \
        if requests else {}
    facts = dataclasses.replace(facts, specialist_reviews={k: {**requests[k], "review": v} for k, v in decided.items()})
    return facts, (*reviewed(facts), tuple(sorted(skipped)))


def _digest(requests: Requests, decided: Mapping[str, Any]) -> str:
    rows = [(k, r, decided.get(k)) for k, r in requests]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def reviewed(facts: WorkstreamFacts) -> tuple[Requests, str]:
    """The requests ``facts``' reviews were decided for (`with_reviews`) and the digest of those decisions (``((),
    "")`` when it decided none). Pure."""
    if not facts.specialist_reviews:
        return (), ""
    requests = tuple(sorted((k, json.dumps({f: v for f, v in d.items() if f != "review"}, sort_keys=True))
                            for k, d in facts.specialist_reviews.items()))
    return requests, _digest(requests, {k: d["review"] for k, d in facts.specialist_reviews.items()})


def _recheck(sets: Mapping[str, Requests], registry: Mapping[str, Any], *, trail_conn: Optional[sqlite3.Connection],
             kanban_conn: Optional[sqlite3.Connection]) -> dict[str, str]:
    """Each name's `reviewed` digest as `specialist_reviews` decides its recorded requests now: one batched read over
    the lent snapshots, nothing read without requests."""
    flat = {f"{n}\0{k}": json.loads(r) for n, reqs in sets.items() for k, r in reqs}
    if not flat:
        return {}
    decided = specialist_reviews(flat, registry, trail_conn=trail_conn, kanban_conn=kanban_conn)
    return {n: _digest(reqs, {k: decided[f"{n}\0{k}"] for k, _ in reqs}) for n, reqs in sets.items()}


class _Record(NamedTuple):
    under: Hashable  # the memo version without specialist state the view was projected at
    reviewed: Reviewed
    version: Hashable  # the memo version the view was stored under


_RECORDS: dict[str, _Record] = {}
_RECORDS_MAX = 512  # one per memoized workstream view (`memo.MAX_ENTRIES`; not imported, keeping this module stable)
_LOCK = threading.Lock()
_INDEX: dict[str, tuple[int, str, RosterIndex]] = {}  # trail.db identity -> (rowid, its anchor, index up to it)


def rosters(trail_conn: Optional[sqlite3.Connection], *, identity: str, upto: int,
            anchor: Callable[[int], str]) -> RosterIndex:
    """`specialist_gate.roster_index` of `trail.db` (identity ``identity``) up to row ``upto`` over the caller's lent
    snapshot (``anchor(rowid)``: that row's `watermark.trail_anchor` in it), extending the index `keep_rosters` kept:
    a read at the kept row reads nothing, a later one only the rows appended since (``decisions`` is append-only); a
    store whose kept row changed is indexed afresh."""
    with _LOCK:
        hit = _INDEX.get(identity)
    if hit is not None and hit[0] == upto and anchor(upto) == hit[1]:
        return hit[2]
    base = hit if hit is not None and hit[0] < upto and anchor(hit[0]) == hit[1] else None
    index = roster_index(trail_conn, after=base[0] if base else 0, upto=upto)
    return base[2].merged(index) if base else index


def keep_rosters(identity: str, upto: int, anchor: str, index: RosterIndex) -> None:
    """Keep the `rosters` index of a read whose snapshots closed unchanged (one `trail.db` per process)."""
    with _LOCK:
        _INDEX.clear()
        _INDEX[identity] = (upto, anchor, index)


def review_versions(unders: Mapping[str, Hashable], registry: Mapping[str, Any], *, store: Hashable,
                    trail_conn: Optional[sqlite3.Connection], kanban_conn: Optional[sqlite3.Connection],
                    index: RosterIndex) -> dict[str, Hashable]:
    """The memo version of each workstream view given its version ``unders[name]`` without specialist state: the
    version its last projection was stored under while the reviews it decided (its exact targets, whichever
    Workstream recorded their rounds, rostered Cards or countersigns) still decide the same over the caller's read
    snapshots and no target it left undecided may need a review now (a policy, or a roster in ``index``); else
    ``under`` plus the new decisions' digest, or, with no usable record of ``under``, plus the whole ``store`` state
    (its watermark: only reads of that exact state share the cold projection). A view that decided no review reads
    nothing here."""
    with _LOCK:
        records = {n: r for n, u in unders.items() if (r := _RECORDS.get(n)) is not None and r.under == u}
    known = {n: r for n, r in records.items()
             if not any(_applies(registry, index, repo, json.loads(t)) for repo, t in r.reviewed[2])}
    now = _recheck({n: r.reviewed[0] for n, r in known.items() if r.reviewed[0]}, registry, trail_conn=trail_conn,
                   kanban_conn=kanban_conn)
    out: dict[str, Hashable] = {}
    inert = not index.rostered and not any(_has_policy(registry, slug) for slug in registry)
    for name, under in unders.items():
        r = known.get(name)
        if r is not None and now.get(name, "") == r.reviewed[1]:
            out[name] = r.version
        elif name in now:
            out[name] = (under, now[name])
        else:  # no record: only a read where no review can apply shares (or restores) the plain version
            out[name] = under if inert else (under, ("unrecorded", store))
    return out


def record_reviews(name: str, under: Hashable, version: Hashable, done: Reviewed) -> None:
    """Record what the view of ``name`` stored under ``version`` decided (`review_versions` reads it back)."""
    with _LOCK:
        _RECORDS.pop(name, None)
        _RECORDS[name] = _Record(under, done, version)
        while len(_RECORDS) > _RECORDS_MAX:
            del _RECORDS[next(iter(_RECORDS))]


# --- Repository policy (pure view, read only when a policy is stored) ----------------------------------------------


def policy_summary(entry: Mapping[str, Any]) -> dict[str, Any]:
    """``{required_count, advisory_count, required_policy_revision, valid}`` of a registry entry's stored policy
    (an invalid policy counts nothing and is never read as empty). Pure: no model is resolved."""
    view = specialist_policy_view(stored_policy(entry), {})
    roles = [r["role"] for r in view["reviewers"]]
    return {"required_count": roles.count("required"), "advisory_count": roles.count("advisory"),
            "required_policy_revision": view["required_policy_revision"], "valid": view["valid"]}


def policy_view(slug: str, entry: Mapping[str, Any], *, worker: bool, reads: Any = None) -> dict[str, Any]:
    """The full ``specialist_policy`` of one Repository (`config.specialists.specialist_policy_view`: digests and
    every reviewer with its brief, model selection and resolved model) plus whether this process may edit it
    (``editable``; ``edit_disabled_reason`` says why not). The Code Check model is resolved only when a policy is
    stored."""
    code_check = resolve_phase_model("verify", repo_slug=slug, subphase="verify_code", reads=reads) \
        if stored_policy(entry) != [] else {}
    view = specialist_policy_view(stored_policy(entry), code_check)
    reviewers = [{**r, "model": {"selection": r["model"]["selection"],
                                 **{k: r["model"].get(k) for k in ("provider", "model", "reasoning_effort")}},
                  "resolved_model": {k: r["resolved_model"].get(k) for k in _MODEL_KEYS}} for r in view["reviewers"]]
    return {**view, "reviewers": reviewers, "editable": not worker,
            "edit_disabled_reason": SPECIALIST_POLICY_OWNER_ONLY_ERROR if worker else None}
