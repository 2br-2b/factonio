"""`GET /v2/inbox` and the `GET /status` ``attention`` summary: the single-source attention read model.

Pure core (zero I/O): `workstream_items` turns one memoized `workstreams.project_view` pair into its reply / design /
publish / land / review items (exactly what `workstreams.project_view` counts, so a workstream's ``needs_you_count``
equals its needs-you items), `reply_items` also serves the workstream-less needs-input cards
(`workstreams.loose_replies`), `harness_items` reads the `repos.load_repos` harness snapshot, and `build_inbox`
scopes, orders and summarizes them; open audit findings (`ledger.flagged_on`) are only counted (``audit_count``),
never items: they live in Ledger → Flagged. Each item has a `LANES` ``lane`` and only ``needs_you`` items are
counted as needs-you (`rejection_lane`, `harness_items`, closed workstreams). The `/v2/inbox` and `/status` adapters
gather those read-only inputs (`workstreams.load_scope`, `repos.load_repos`) and call `build_inbox`; nothing here does
I/O.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Any, Optional

from ..metrics.workstream_summary import dissent_lead, verdict_tone
from . import actions, interventions, taxonomy
from .served import TITLE_MAX_CHARS, served_text

KINDS: tuple[str, ...] = tuple(code for code, _ in taxonomy.INBOX_KINDS)
KIND_LABELS: dict[str, str] = dict(taxonomy.INBOX_KINDS)
LANES: tuple[str, ...] = tuple(code for code, _ in taxonomy.INBOX_LANES)  # `order_items` rank
QUERY_PARAMS: tuple[str, ...] = ("scope", "session_id", "focus_session")
PREVIEW_MAX = 5
NEEDS_MAX = 3  # `GET /v2/workstreams` ``needs``: a bounded preview; ``needs_you_count`` is the total
LOOSE_LINK = "/cards"  # shortcut: a workstream-less card has no /v2 detail; link a /v2 card view once one exists
SENTENCES: dict[str, str] = {
    "reply_blocked": interventions.SENTENCES["message"],  # by intervention type: `interventions.sentence`
    "approve_design": "A design waits for your approval before Build starts.",
    "publish_change": "A verified local branch waits for you to publish it as a Change.",
    "land_change": "A verified Change with a green Merge Gate waits for you to land it.",
    "review_rejection": "Verification did not pass this unit; countersign the round to accept it.",
    "approve_harness": "The live .factonio/ harness is not approved; Mechanical Verification waits for you.",
    "audit_finding": "The trail audit flagged this decision; add evidence to close it.",
    "specialist_rejection": "A required specialist reviewer rejected this unit or was inconclusive; countersign the "
                            "failing reviews to accept them.",
}
CLOSED_REASON = "The workstream is closed."
IDLE_HARNESS_REASON = "No workstream is waiting on this harness."
# One-line Needs-you ``reason`` of the gate kinds (`make_item`; `rejection_reason` and `reply_reason` decide theirs).
PUBLISH_REASON = "Verified branch ready to publish"
DESIGN_REASON = "Design waits for your approval"
HARNESS_REASON = "Harness waits for your approval"
_TYPE_LABELS: dict[str, str] = dict(taxonomy.INTERVENTION_TYPES)
_PHASE_LABELS: dict[str, str] = dict(taxonomy.CARD_PHASES_LABELS)

Item = dict[str, Any]
WorkstreamView = tuple[Mapping[str, Any], Mapping[str, Any]]  # `workstreams.project_view`: (detail, attention facts)


# --- item builders (pure) ----------------------------------------------------------------------------------------


def item_id(kind: str, ident: Sequence[Any]) -> str:
    """A stable, path-free id: the kind plus a digest of what identifies the item (never a raw host string)."""
    digest = hashlib.sha256(json.dumps([kind, *ident], default=str).encode("utf-8")).hexdigest()[:16]
    return f"{kind}-{digest}"


ITEM_ID_MAX = 64  # the longest `KINDS` code (16 chars) + "-" + 16 hex digits is 33; anything longer is malformed
_KIND_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz_")
_HEX_CHARS = frozenset("0123456789abcdef")


def is_item_id(text: str) -> bool:
    """Whether ``text`` has the `item_id` shape (``[a-z_]+-`` then 16 lowercase hex digits), checked without a regex
    and bounded by `ITEM_ID_MAX` first, so an arbitrarily long request path costs constant time."""
    if len(text) > ITEM_ID_MAX:
        return False
    kind, _, digest = text.rpartition("-")
    return bool(kind) and set(kind) <= _KIND_CHARS and len(digest) == 16 and set(digest) <= _HEX_CHARS


def make_item(kind: str, ident: Sequence[Any], *, title: Any, deep_link: str, lane: str = "needs_you",
              lane_reason: Optional[str] = None, roots: Sequence[str] = (), context: Any = None,
              actions_: Iterable[Mapping[str, Any]] = (), intervention: Optional[Mapping[str, Any]] = None,
              reason: Optional[str] = None, **refs: Any) -> Item:
    """One inbox item in ``lane`` (`LANES`; ``needs_you`` iff the lane is ``needs_you``, ``lane_reason`` says why it
    is not); served text is clipped and host-path / barrier-checked (`served.served_text`), and ``refs`` sets
    ``workstream``, ``unit_key``, ``repo``, ``card_id`` and ``created_ms`` (``None`` when absent). ``intervention``
    defaults to the gate brief (`interventions.gate_brief`) of the served title and Repository, keyed by the
    item id and its actions' pins (a gate's version: its head SHA, digest or card). ``reason`` is the one-line
    Needs-you reason, built by the caller from structured facts only (``None`` outside ``needs_you``)."""
    if lane not in LANES:
        raise ValueError(f"unknown inbox lane {lane!r}")
    title = served_text(title, TITLE_MAX_CHARS, roots) or KIND_LABELS[kind]
    out = {"id": item_id(kind, ident), "kind": kind, "needs_you": lane == "needs_you", "lane": lane,
           "lane_reason": served_text(lane_reason, roots=roots), "title": title,
           "sentence": SENTENCES[kind], "context": served_text(context, roots=roots),
           "reason": served_text(reason, REASON_MAX, roots) if lane == "needs_you" else None}
    out.update({key: refs.get(key) for key in ("workstream", "unit_key", "repo", "card_id", "created_ms")})
    acts = [dict(a) for a in actions_]
    key = interventions.request_key(kind, out["id"], [out["created_ms"], *(a.get("pins") for a in acts)])
    brief = dict(intervention) if intervention is not None else \
        interventions.gate_brief(kind, title, served_text(refs.get("repo"), roots=roots), key)
    return {**out, "deep_link": deep_link, "actions": acts, "in_session": None, "intervention": brief}


def _of_kind(unit: Mapping[str, Any], kind: str) -> list[Mapping[str, Any]]:
    return [a for a in unit["actions"] if a["kind"] == kind]


def _unit_ms(unit: Mapping[str, Any]) -> Optional[int]:
    """The latest round's end (else its start): when the unit last moved."""
    last = unit["rounds"][-1] if unit["rounds"] else {}
    return last.get("ended_ms") or last.get("started_ms")


def rejection_lane(change: Optional[Mapping[str, Any]], retry: Optional[str]) -> tuple[str, Optional[str]]:
    """``(lane, lane_reason)`` of a ``review_rejection`` whose unit serves ``change`` (`ChangeV2`, ``state`` its
    `change_lifecycle`): ``maintenance`` once the forge reports it merged or closed, ``handled`` while a Build retry
    runs (``retry``: its reason), ``maintenance`` while its lifecycle is unconfirmed, else ``needs_you``."""
    state = (change or {}).get("state", "unknown")
    cid = (change or {}).get("change_id")
    name = f"Change #{cid}" if type(cid) is int else f"Change {cid}" if cid else "The Change"
    if state == "merged":
        return "maintenance", f"{name} was merged on the forge without a countersign."
    if state == "closed":
        return "maintenance", f"{name} was closed on the forge."
    if retry:
        return "handled", f"{retry.rstrip('.')}."
    if state != "open":
        return "maintenance", f"{name} is not confirmed open on the forge yet; a refresh re-checks it."
    return "needs_you", None


REASON_MAX = 80
_DISSENT_BUCKETS = {"reject": "reject", "warn": "inconclusive", "pass": "pass"}


def rejection_reason(unit: Mapping[str, Any]) -> str:
    """The one-line ``review_rejection`` reason of a served unit, from its served panel only (lane vendors and
    verdicts in `dissent_lead` shape, never worker text): ``AI review rejected: <lead>`` while its rejecting or
    inconclusive panel disagrees and the line fits `REASON_MAX`, else ``AI review rejected`` / ``inconclusive``."""
    panel = _mapping(unit.get("panel"))
    inconclusive = panel.get("consensus") == "inconclusive" or (not panel and unit.get("badge") == "Inconclusive")
    head = f"AI review {'inconclusive' if inconclusive else 'rejected'}"
    buckets: dict[str, list[Mapping[str, Any]]] = {"reject": [], "inconclusive": [], "pass": []}
    lanes = panel.get("lanes") if panel.get("has_disagreement") is True else None
    for lane in map(_mapping, lanes if isinstance(lanes, list) else ()):
        bucket = _DISSENT_BUCKETS.get(str(verdict_tone(lane.get("verdict"))))
        if bucket is not None:
            buckets[bucket].append({"panel_vendor": lane.get("vendor")})
    lead = dissent_lead(buckets) if panel.get("consensus") in ("reject", "inconclusive") else None
    line = f"{head}: {lead}" if lead else head
    return line if len(line) <= REASON_MAX and served_text(line, REASON_MAX) == line else head


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def unit_items(unit: Mapping[str, Any], detail: Mapping[str, Any], base: Mapping[str, Any],
               roots: Sequence[str] = ()) -> list[Item]:
    """``publish_change`` (a publishable unit), ``land_change`` (an enabled land action: verified, Merge Gate green at
    head, policy ``ask``), ``review_rejection`` (a countersign action, in its `rejection_lane`: while a Build retry
    runs, its disabled reason is the retry context and sentence) and ``specialist_rejection`` (the served
    ``countersign_specialists`` action of its ``specialist_review``, in the same lanes; pending reviews have none)."""
    ident = (detail["workstream"], unit["key"])
    common: dict[str, Any] = {**base, "unit_key": unit["key"], "created_ms": _unit_ms(unit), "title": unit["title"], "roots": roots}
    out = []
    if unit["state"] == "human":
        out.append(make_item("publish_change", ident, context=detail["title"], reason=PUBLISH_REASON,
                             actions_=_of_kind(unit, "publish_change"), **common))
    land = [a for a in _of_kind(unit, "land_change") if a["enabled"]]
    if land:
        number = (unit.get("change") or {}).get("change_id")
        out.append(make_item("land_change", ident, context=detail["title"], actions_=land, **common,
                             reason=f"Merge Gate ready: land #{number}" if type(number) is int else "Merge Gate ready"))
    sign = _of_kind(unit, "countersign")
    if sign:
        reason = sign[0]["disabled_reason"]
        lane, why = rejection_lane(unit.get("change"), None if sign[0]["enabled"] else reason)
        item = make_item("review_rejection", ident, lane=lane, lane_reason=why, context=reason or unit["badge"],
                         reason=rejection_reason(unit), actions_=[*sign, *_of_kind(unit, "revoke_countersign")],
                         **common)
        out.append({**item, "sentence": f"{reason.rstrip('.')}."} if reason else item)
    review = unit.get("specialist_review") or {}
    sign = [a for a in review.get("actions", ()) if a["kind"] == "countersign_specialists"]
    if sign:
        reason = sign[0]["disabled_reason"]
        lane, why = rejection_lane(unit.get("change"), None if sign[0]["enabled"] else reason)
        item = make_item("specialist_rejection", ident, lane=lane, lane_reason=why, context=review["reason"],
                         actions_=sign, **common)
        out.append({**item, "sentence": f"{reason.rstrip('.')}."} if reason else item)
    return out


def reply_reason(brief: Mapping[str, Any], phase: Any) -> str:
    """The ``reply_blocked`` reason: the intervention type label (unknown: ``Message``) and the card's phase word."""
    label = _TYPE_LABELS.get(str(brief.get("type")), _TYPE_LABELS["message"])
    word = _PHASE_LABELS.get(phase) if isinstance(phase, str) else None
    return f"{label} · {word}" if word else label


def reply_items(replies: Iterable[Mapping[str, Any]], roots: Sequence[str] = (), **base: Any) -> list[Item]:
    """One ``reply_blocked`` item per `attention_facts` ``reply`` fact: the block reason as context, its
    `interventions.reply_brief`, the sentence of that brief's type, its `reply_reason` and ``actions``
    (``recheck_blocker`` iff `interventions.recheckable`, else none); ``base`` sets ``workstream``, ``repo`` and
    ``deep_link``."""
    out = []
    for card in replies:
        item = make_item("reply_blocked", (base.get("workstream"), card["card_id"]),
                         title=card["title"] or card["card_id"], context=card["reason"], unit_key=card["unit_key"],
                         card_id=card["card_id"], created_ms=card["created_ms"], roots=roots, **base)
        brief = interventions.reply_brief(card.get("status"), card["card_id"], card["title"], card.get("block"),
                                          card.get("message"), item["context"], roots)
        acts = [actions.recheck_blocker_action(item_id=item["id"])] if interventions.recheckable(brief) else []
        out.append({**item, "sentence": interventions.sentence(brief), "intervention": brief, "actions": acts,
                    "reason": reply_reason(brief, card.get("phase")) if item["needs_you"] else None})
    return out


def workstream_items(view: WorkstreamView, roots: Sequence[str] = ()) -> list[Item]:
    """Every inbox item of one workstream: replies to needs-input cards (the block reason as context), designs
    awaiting approval (with their approve / revision actions) and the unit items; all of them
    ``maintenance`` once the workstream is closed."""
    detail, facts = view
    name = detail["workstream"]
    base: dict[str, Any] = {"workstream": name, "repo": detail["repo"], "deep_link": f"/v2/workstreams/{name}"}
    out = reply_items(facts["reply"], roots, **base)
    for card in facts["designs"]:
        acts = [a for a in detail["actions"] if a["pins"].get("card_id") == card["card_id"]]
        out.append(make_item("approve_design", (name, card["card_id"]), title=card["title"] or card["card_id"],
                             context=detail["title"], actions_=acts, reason=DESIGN_REASON,
                             unit_key=card["unit_key"], card_id=card["card_id"], created_ms=card["created_ms"],
                             roots=roots, **base))
    for unit in detail["units"]:
        out += unit_items(unit, detail, base, roots)
    if facts.get("closed") is True:
        return [{**i, "needs_you": False, "lane": "maintenance", "lane_reason": CLOSED_REASON, "reason": None}
                for i in out]
    return out


def workstream_needs(view: WorkstreamView, roots: Sequence[str] = ()) -> list[dict[str, Any]]:
    """The first `NEEDS_MAX` needs-you items of one workstream in `order_items` order as ``{item_id, kind, title,
    unit_key}``: ``item_id`` is the ``id`` of the very same `GET /v2/inbox` item."""
    return workstream_refs(view, roots)["needs"]


def workstream_refs(view: WorkstreamView, roots: Sequence[str] = ()) -> dict[str, Any]:
    """What a workstream summary / detail links to in `GET /v2/inbox`, from one `order_items` pass: ``needs``
    (`workstream_needs`), ``units`` (unit key -> its first item, needs-you first: `workstreams.with_attention`) and
    ``framing_need`` (``{item_id, kind}`` of the first needs-you item outside every unit, else ``None``) and
    ``framing_items`` (``{item_id, kind, card_id}`` of every needs-you item outside every unit, in order:
    `workstreams.with_attention`)."""
    items = order_items(workstream_items(view, roots))
    needs = [i for i in items if i["lane"] == "needs_you"]
    units: dict[str, Item] = {}
    for item in items:
        if item["unit_key"] is not None:
            units.setdefault(item["unit_key"], item)
    loose = [i for i in needs if i["unit_key"] is None]
    framing = loose[0] if loose else None
    return {"needs": [{"item_id": i["id"], "kind": i["kind"], "title": i["title"], "unit_key": i["unit_key"]}
                      for i in needs[:NEEDS_MAX]],
            "units": units, "framing_need": None if framing is None else {"item_id": framing["id"],
                                                                           "kind": framing["kind"]},
            "framing_items": [{"item_id": i["id"], "kind": i["kind"], "card_id": i["card_id"]} for i in loose]}


def _repo_names(repo: Mapping[str, Any]) -> set[str]:
    return {_lower(repo.get("slug")), _lower(repo.get("repo"))} - {""}


def harness_items(payload: Mapping[str, Any], keep: Callable[[Mapping[str, Any]], bool],
                  roots: Sequence[str] = (), active: Collection[str] = ()) -> list[Item]:
    """One ``approve_harness`` item per kept repository whose live harness digest is not approved (its
    ``approve_harness`` action pins that digest and is disabled with a reason in a worker context): ``needs_you``
    while an ``active`` workstream (its lowercase repository names) is on that repository, else ``maintenance``."""
    out = []
    for repo in payload.get("repos") or ():
        approve = _of_kind(repo["harness"], "approve_harness")
        if approve and keep(repo):
            slug = repo["slug"]
            waiting = bool(_repo_names(repo) & set(active))
            out.append(make_item("approve_harness", (slug, repo["harness"]["live_digest"]),
                                 lane="needs_you" if waiting else "maintenance",
                                 lane_reason=None if waiting else IDLE_HARNESS_REASON, reason=HARNESS_REASON,
                                 title=f"Approve the harness of {slug}", context=repo["harness"]["reason"],
                                 repo=slug, deep_link=f"/v2/repos/{slug}/harness", actions_=approve, roots=roots))
    return out


# --- scope, order, summary (pure) --------------------------------------------------------------------------------


def order_items(items: Iterable[Item]) -> list[Item]:
    """By lane (`LANES`: needs you, being handled, maintenance), then newest first (undated last), then by id: a total,
    deterministic order."""
    return sorted(items, key=lambda i: (LANES.index(i["lane"]), i["created_ms"] is None, -(i["created_ms"] or 0),
                                        i["id"]))


def summarize(items: Sequence[Item], running_count: int, audit_count: int,
              global_need_you: Optional[int] = None) -> dict[str, Any]:
    """``{need_you_count, running_count, audit_count, preview, outside_need_you_count, maintenance_count}``: the
    needs-you count, the open audit findings in scope, the first `PREVIEW_MAX` needs-you items as ``{kind, title}``
    (``items`` already in `order_items` order), given the global needs-you count the needs-you items outside this
    scope (never negative; ``None`` without it) and the ``maintenance`` lane count."""
    needs = [i for i in items if i["lane"] == "needs_you"]
    outside = None if global_need_you is None else max(0, global_need_you - len(needs))
    return {"need_you_count": len(needs), "running_count": running_count, "audit_count": audit_count,
            "preview": [{"kind": i["kind"], "title": i["title"]} for i in needs[:PREVIEW_MAX]],
            "outside_need_you_count": outside,
            "maintenance_count": sum(1 for i in items if i["lane"] == "maintenance")}


def _lower(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def build_inbox(scope: str, views: Sequence[WorkstreamView], repos_payload: Mapping[str, Any],
                flagged: Iterable[Mapping[str, Any]], running_count: int, roots: Sequence[str] = (),
                loose: Iterable[Mapping[str, Any]] = (), *, global_need_you: Optional[int] = None,
                focus_ids: Optional[Collection[str]] = None) -> dict[str, Any]:
    """The `GET /v2/inbox` body over in-scope ``views`` and the in-scope workstream-less reply facts ``loose``
    (`workstreams.loose_replies`); in ``session`` scope harness items are kept only for the session's repositories,
    and a harness item needs you only while an ``active`` in-scope workstream is on its repository.
    ``summary.audit_count`` counts the open audit findings in scope: the views' own in ``session`` scope, every
    ``flagged`` row in ``global`` scope. ``running_count`` is the scope's live running card count
    (`metrics.scope_running_count`), ``global_need_you`` sets ``summary.outside_need_you_count`` (`summarize`),
    ``focus_ids`` (the item ids of a focused session's inbox) each item's ``in_session`` (else ``None``), and
    ``version`` digests the whole body."""
    repo_names = {_lower(d["repo"]) for d, _ in views} - {""}
    session = scope == "session"
    items = [i for view in views for i in workstream_items(view, roots)]
    items += reply_items(loose, roots, workstream=None, repo=None, deep_link=LOOSE_LINK)
    active = {_lower(d["repo"]) for d, _ in views if d["active"]} - {""}
    items += harness_items(repos_payload, lambda r: not session or bool(_repo_names(r) & repo_names), roots, active)
    audits = sum(len(f["audit"]) for _, f in views) if session else sum(1 for _ in flagged)
    if focus_ids is not None:
        items = [{**i, "in_session": i["id"] in focus_ids} for i in items]
    ordered = order_items(items)
    summary = summarize(ordered, running_count, audits, global_need_you)
    digest = hashlib.sha256(json.dumps([summary, ordered], sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {"scope": scope, "summary": summary, "items": ordered, "version": f"i{digest}"}


def scope_inbox(read: Any, session: bool, repos_payload: Mapping[str, Any], roots: Sequence[str] = ()
                ) -> dict[str, Any]:
    """The `GET /v2/inbox` body of one `workstreams.load_scope` global read: its ``focus`` session's inbox with
    ``outside_need_you_count`` (global minus session needs-you) when ``session``; else the global inbox, each item
    ``in_session`` iff the focused session's inbox serves it (``None`` without a focus)."""
    def body(scope: str, part: Any, **kw: Any) -> dict[str, Any]:
        return build_inbox(scope, part.views, repos_payload, read.flagged, part.running_count, roots,
                           part.loose_replies, **kw)

    if session and read.focus is None:
        raise ValueError("a session inbox needs the read's focus scope")
    if read.focus is None:
        return body("global", read)
    if session:
        return body("session", read.focus, global_need_you=body("global", read)["summary"]["need_you_count"])
    return body("global", read, focus_ids={i["id"] for i in body("session", read.focus)["items"]})


def countersign_refresh_targets(views: Iterable[WorkstreamView]) -> list[Mapping[str, Any]]:
    """The Merge Gate refresh targets (`attention_facts` ``gate_targets``) of every ``review_rejection``'s Change, in
    any lane: `POST /v2/refresh` kicks them and `repos.kick_gate_refresh_if_due` keeps only the unknown or due ones
    (dropping settled and fresh snapshots), so a still-open Change is re-confirmed and a merged / closed one demoted."""
    out: list[Mapping[str, Any]] = []
    for view in views:
        pins = {(_lower(a["pins"]["repo"]), a["pins"]["change_id"]) for i in workstream_items(view)
                if i["kind"] in ("review_rejection", "specialist_rejection") for a in i["actions"]
                if a["kind"] in ("countersign", "countersign_specialists")}
        out += [t for t in view[1]["gate_targets"] if (_lower(t["repo_slug"]), t["change_id"]) in pins]
    return out
