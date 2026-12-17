"""Pure Core: Workstream pause state, the owner's resume plan, the forge operations a pause reports and whether a
worker's command writes to a forge (zero I/O).

The Decision Trail is the authority: a Workstream is paused while its newest ``pause_workstream`` /
``resume_workstream`` row is a pause, or a resume whose pause still has an open hold Card (`pause_state`).
`resume_plan` decides, from facts the shell gathered just now,
what a resume releases, invalidates, unblocks and starts, and refuses (``state_unknown``) whenever a fact it needs is
missing; nothing here reads a stored plan. The shell is `orchestrator.pause` / `orchestrator.pause_actions`.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Collection, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlencode

from ..foundation.validators import is_full_sha
from .panel_parts.stamps import BEHAVIOR_TASK_KEYS, CODE_TASK_KEYS, classify_phase, has_pr_metadata, parse_json_list
from ..foundation.vocabulary import (
    BEHAVIOR_CHECK_MODES_MECHANICAL_ONLY,
    PAUSE_HOLD_KEY_PREFIX,
    PAUSE_WORKSTREAM_DECISION,
    RESUME_WORKSTREAM_DECISION,
    SPECIALIST_PHASE,
    VERIFY_PHASES,
    WORKSTREAM_PAUSE_DECISIONS,
)

# A worker that must stop at a published Change blocks with this reason prefix; resume unblocks exactly those.
PAUSE_BLOCK_PREFIX = "workstream_paused:"
# Verify Cards: Code Check, Behavior Check, Panel lanes, specialist reviewers and Formal Check. Resume archives every
# unfinished one created before it and starts fresh rounds instead; it never releases, unblocks or reuses one.
VERIFY_CARD_PHASES: frozenset[str] = frozenset({*VERIFY_PHASES, SPECIALIST_PHASE, "verify-formal"})
# Trail decisions that sent something to a forge, with the results that mean it was sent.
FORGE_DECISIONS: Mapping[str, frozenset[str]] = {
    "publish_change": frozenset({"published"}),
    "land_change": frozenset({"merged", "queued"}),
    "restack_change": frozenset({"continuous", "reverify_required"}),
}
TERMINAL_STATUSES = frozenset({"done", "archived"})
# The result the owner's resume completes a pause's hold Card with: only such a hold marks that resume finished.
HOLD_RELEASED_RESULT = "resumed"
# The result of the one ``resume_workstream`` row, written first as intent (owner decision d_0c058598037f): only the
# row plus a hold Card completed with `HOLD_RELEASED_RESULT` is a finished resume.
RESUMING_RESULT = "resuming"
FORMAL_SKILL, FORMAL_TITLE = "factonio:verify-formal", "[verify:formal]"


def card_phase(task: Mapping[str, Any]) -> str:
    """`classify_phase`, plus the Formal Check (skill ``factonio:verify-formal`` or a ``[verify:formal]`` title), which
    the panel classifier leaves ``other``: resume archives a Formal Check like every other Verify Card."""
    phase = classify_phase(dict(task))
    if phase != "other":
        return phase
    formal = FORMAL_SKILL in {s.lower() for s in parse_json_list(task.get("skills"))}
    return "verify-formal" if formal or str(task.get("title") or "").lower().startswith(FORMAL_TITLE) else phase


def invalidated_reason(pause_id: Any) -> str:
    """Why resume archived an unfinished Verify Card (recorded on the Card and listed under ``invalidated``)."""
    return (f"Resume of pause {pause_id} archives every unfinished Verification Card created before it and starts "
            "a fresh full round for each Unit that is due.")


def resumed_pause_id(row: Mapping[str, Any]) -> Optional[str]:
    """The pause decision id a ``resume_workstream`` row resumed (``None`` for any other row)."""
    raw = row.get("evidence")
    pause = raw.get("pause_decision_id") if isinstance(raw, Mapping) else None
    return pause if row.get("decision") == RESUME_WORKSTREAM_DECISION and isinstance(pause, str) and pause else None


def pause_state(rows: Sequence[Mapping[str, Any]], open_hold_pauses: Collection[str] = (),
                released_pauses: Collection[str] = ()) -> dict[str, Any]:
    """``{paused, decision}`` from one Workstream's Trail rows, newest first: the first pause / resume row decides;
    other decisions are ignored. ``decision`` is that row (``None`` when the Workstream was never paused).

    Resume commits its row before it creates or releases anything and completes the pause's hold Card last (with
    `HOLD_RELEASED_RESULT`), so a resume row whose pause has no hold Card completed that way (``released_pauses``),
    or still has an open one (``open_hold_pauses``), is a resume that has not finished: the Workstream stays paused,
    with ``resuming`` naming that pause id, until the owner's next resume finishes it. A hold someone archived or
    completed by hand, or a missing one, never reads as a finished resume."""
    for row in rows:
        name = row.get("decision")
        if name in WORKSTREAM_PAUSE_DECISIONS:
            resumed = resumed_pause_id(row)
            if resumed is not None and (resumed in open_hold_pauses or resumed not in released_pauses):
                return {"paused": True, "decision": row, "resuming": resumed}
            return {"paused": name == PAUSE_WORKSTREAM_DECISION, "decision": row}
    return {"paused": False, "decision": None}


def is_hold(task: Mapping[str, Any]) -> bool:
    """Whether ``task`` is a pause's hold Card (unassigned, keyed `PAUSE_HOLD_KEY_PREFIX`)."""
    return str(task.get("idempotency_key") or "").startswith(PAUSE_HOLD_KEY_PREFIX) and not task.get("assignee")


def hold_pause(task: Mapping[str, Any]) -> str:
    """The pause decision id a hold Card's key (the prefix, the id, maybe ``:<n>``) names."""
    return str(task["idempotency_key"])[len(PAUSE_HOLD_KEY_PREFIX):].split(":", 1)[0]


def open_holds(tasks: Iterable[Mapping[str, Any]]) -> list[str]:
    return [str(t["id"]) for t in tasks if is_hold(t) and t["status"] not in TERMINAL_STATUSES]


def open_hold_pauses(tasks: Iterable[Mapping[str, Any]]) -> set[str]:
    """The pause decision id of every open hold Card."""
    return {hold_pause(t) for t in tasks if is_hold(t) and t["status"] not in TERMINAL_STATUSES}


def released_pauses(holds: Iterable[Mapping[str, Any]]) -> set[str]:
    """The pause decision id of every hold Card the owner's resume completed (``done`` with `HOLD_RELEASED_RESULT`,
    archived later or not). A hold archived or completed any other way, or a missing one, releases no resume."""
    return {hold_pause(h) for h in holds if is_hold(h) and h["result"] == HOLD_RELEASED_RESULT and h["completed_at"]}


def settled_state(workstream: str, row: Optional[Mapping[str, Any]], holds: tuple[Collection[str], Collection[str]],
                  pause_of: Callable[[str], Optional[Mapping[str, Any]]], open_hold_ids: Sequence[str]
                  ) -> dict[str, Any]:
    """The shell's state read (`orchestrator.pause.read_state`) over the facts it read: the newest pause / resume
    ``row``, its pause's ``holds`` (``(open, released)`` pause ids), the Trail row of a pause by id (``pause_of``)
    and the Workstream's open hold Cards. ``{paused, decision}`` (plus ``resuming``: that resume row, while a resume
    that recorded its row has not finished), or ``{unknown: why}`` when the state cannot be established."""
    state = pause_state([row] if row is not None else [], *holds)
    if state.get("resuming") and row is not None:
        resumed = str(state["resuming"])
        pause = pause_of(resumed)
        if pause is None or pause["decision"] != PAUSE_WORKSTREAM_DECISION:
            return {"unknown": f"the resume {row['id']} of workstream {workstream!r} names pause {resumed}, which "
                               "the Decision Trail does not hold"}
        return {"paused": True, "decision": pause, "resuming": row}
    if not state["paused"] and open_hold_ids:
        return {"unknown": f"workstream {workstream!r} has an open pause hold Card but the Decision Trail records no "
                           "pause for it"}
    return state


def listed_state(workstream: str, row: Optional[Mapping[str, Any]], known: bool, own: Sequence[Mapping[str, Any]],
                 held_on: Optional[Sequence[Mapping[str, Any]]], pause_of: Callable[[str], Optional[Mapping[str, Any]]]
                 ) -> Optional[bool]:
    """`orchestrator.pause.governed_pause_snapshot`'s answer from a `/v2` list page's batched rows: ``row`` the newest
    pause / resume row, ``known`` whether the Trail has any row of the Workstream, ``own`` its hold Cards on the board
    read, ``held_on`` those on the board its pause recorded (``None`` when unreadable: a resume's holds and a pause's
    summary are read there) and ``pause_of`` a Trail row by id. ``True`` paused (a resume whose hold is still open
    included), ``False`` not, ``None`` unknown (Cards but no Trail row, or `settled_state` cannot establish it)."""
    resumed = row is not None and bool(resumed_pause_id(row))
    if not known or (resumed and held_on is None):
        return None
    holds = (open_hold_pauses(held_on or ()), released_pauses(held_on or ())) if resumed else (set(), set())
    state = settled_state(workstream, row, holds, pause_of, open_holds(own))
    if "unknown" in state or (state["paused"] and held_on is None):
        return None
    return bool(state["paused"])


def pause_refusal(workstream: str, decision_id: Any, action: str) -> str:
    """The refusal every gated action returns while ``workstream`` is paused (names the pause decision)."""
    return (f"Workstream {workstream!r} is paused (decision {decision_id}): {action} is refused until the owner "
            f"runs `hermes factonio resume {workstream}`.")


def _required_reviewer_ids(evidence: Mapping[str, Any]) -> list[Any]:
    """The Card id of every ``required`` reviewer on the round's recorded specialist roster (``None`` for one never
    created); a roster that is present but unreadable yields ``[None]``."""
    roster = evidence.get("specialists")
    if roster is None:
        return []
    reviewers = roster.get("reviewers") if isinstance(roster, Mapping) else None
    if not isinstance(reviewers, list) or not all(isinstance(r, Mapping) for r in reviewers):
        return [None]
    return [r.get("card_id") for r in reviewers if r.get("role") == "required"]


def _first_id(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    """The first present id among ``keys`` (canonical first, then legacy)."""
    return next((mapping[k] for k in keys if mapping.get(k) is not None), None)


def _lane_ids(evidence: Mapping[str, Any]) -> Optional[list[Any]]:
    """The built-in lane Card ids of a ``spawn_verify`` row (canonical or legacy keys), ``None`` when its roster is
    malformed: a high-rigor round needs at least two Panel lanes, each a mapping."""
    lanes = evidence.get("panel_lanes")
    if lanes is not None or evidence.get("rigor") == "high":
        if not isinstance(lanes, list) or len(lanes) < 2 or not all(isinstance(lane, Mapping) for lane in lanes):
            return None
        return [i for lane in lanes for i in (_first_id(lane, CODE_TASK_KEYS), _first_id(lane, BEHAVIOR_TASK_KEYS))]
    ids = [_first_id(evidence, CODE_TASK_KEYS)]
    if evidence.get("blackbox_mode") not in BEHAVIOR_CHECK_MODES_MECHANICAL_ONLY:
        ids.append(_first_id(evidence, BEHAVIOR_TASK_KEYS))
    return ids


def round_card_ids(evidence: Mapping[str, Any]) -> Optional[list[str]]:
    """Every Card a recorded Verification round (``spawn_verify`` evidence) requires: the Code Check, the Behavior
    Check unless a Mechanical Checks receipt replaced it, both Cards of every Panel lane, and every required reviewer
    on its specialist roster, read from the canonical or the legacy keys; ``None`` when one is missing, the roster is
    malformed or two lanes name the same Card (a partial round never counts as started)."""
    lanes = _lane_ids(evidence)
    ids = None if lanes is None else [*lanes, *_required_reviewer_ids(evidence)]
    if ids is None or not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids):
        return None
    return [str(i) for i in ids]


def round_lane_ids(evidence: Mapping[str, Any]) -> list[str]:
    """Every Card id a ``spawn_verify`` row names, whole or partial (lanes and reviewers): what a superseded round
    leaves on the board."""
    lanes = evidence.get("panel_lanes")
    found = [_first_id(lane, keys) for lane in lanes if isinstance(lane, Mapping)
             for keys in (CODE_TASK_KEYS, BEHAVIOR_TASK_KEYS)] if isinstance(lanes, list) else []
    found += [_first_id(evidence, CODE_TASK_KEYS), _first_id(evidence, BEHAVIOR_TASK_KEYS)]
    roster = evidence.get("specialists")
    reviewers = roster.get("reviewers") if isinstance(roster, Mapping) else None
    found += [r.get("card_id") for r in reviewers if isinstance(r, Mapping)] if isinstance(reviewers, list) else []
    return list(dict.fromkeys(str(i) for i in found if isinstance(i, str) and i))


def _head(value: Any) -> Optional[str]:
    return value.lower() if is_full_sha(value) else None


def _target(fact: Mapping[str, Any]) -> Optional[tuple[str, Any]]:
    number = fact.get("pr_number")
    if isinstance(number, int) and not isinstance(number, bool):
        return ("pr", number)
    branch = fact.get("branch")
    return ("branch", branch) if isinstance(branch, str) and branch else None


def _repo(fact: Mapping[str, Any]) -> Optional[str]:
    repo = fact.get("repo")
    return repo.lower() if isinstance(repo, str) else None


def verification_key(fact: Mapping[str, Any], head: Any) -> Optional[tuple[Any, ...]]:
    """The identity a Verification round is matched on: ``(repo, target kind, target, unit, head)``, ``None``
    without a full head or a target. Workstream is implicit: callers only compare facts of one Workstream."""
    sha, target = _head(head), _target(fact)
    if sha is None or target is None:
        return None
    return (_repo(fact), *target, fact.get("unit"), sha)


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def build_target(pr: Optional[Mapping[str, Any]], local: Optional[Mapping[str, Any]], handoff: Mapping[str, Any]
                 ) -> dict[str, Any]:
    """The target a done Build is verified at, ``{branch, pr_number, base_branch, repo, head_sha}``, from structured
    facts first: ``local`` (its stamped or handoff local target, with its base) and ``pr`` (`card_targets`), except
    that a branch its newest handoff names without Change metadata outranks a Change reference `card_targets` only
    read from free text (an issue in the title is no Change). ``head_sha`` is ``None`` when none was recorded."""
    branch = _text(handoff.get("branch"))
    if local is None and branch is not None and not has_pr_metadata(handoff):
        pr, local = None, {"branch": branch, "base_branch": _text(handoff.get("base_branch")), "head_sha": None}
    repo = _text((local or pr or {}).get("repo")) or _text(handoff.get("repo"))
    if local is not None:
        return {"branch": local.get("branch"), "pr_number": None, "base_branch": local.get("base_branch"),
                "repo": repo, "head_sha": _head(local.get("head_sha"))}
    if pr is not None:
        return {"branch": None, "pr_number": pr.get("number"), "base_branch": None, "repo": repo,
                "head_sha": _head(handoff.get("head_sha"))}
    return {"branch": None, "pr_number": None, "base_branch": None, "repo": repo, "head_sha": None}


def newest_builds(builds: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The newest Build Card of each Unit (``builds`` in creation order), when it is ``done``: only those can owe
    Verification (a newer Build that is queued, running or held owes none yet)."""
    newest: dict[Any, Mapping[str, Any]] = {}
    for build in builds:
        newest[build.get("unit")] = build
    return [b for b in newest.values() if b.get("status") == "done"]


def _same_change(row: Mapping[str, Any], build: Mapping[str, Any]) -> bool:
    return _target(row) == _target(build) and _repo(row) == _repo(build)


def is_landed(build: Mapping[str, Any], landed: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a ``land_change`` row with result ``merged`` (``landed``: ``repo``, ``branch`` / ``pr_number``) names
    the Build's target."""
    return _target(build) is not None and any(_same_change(row, build) for row in landed)


def recorded_head(build: Mapping[str, Any], restacks: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """The head the Build recorded: the ``new_head_sha`` of the newest restack of its Change recorded after it finished
    (``restacks``: ``repo``, ``pr_number``, ``head_sha``, ``ts``), else the full ``head_sha`` of its handoff."""
    finished = str(build.get("completed_at") or "")
    later = [r for r in restacks if _head(r.get("head_sha")) and str(r.get("ts") or "") >= finished]
    newest = max((r for r in later if _same_change(r, build)), key=lambda r: str(r.get("ts")), default=None)
    pr = build.get("pr_number") is not None
    return _head(newest["head_sha"]) if pr and newest is not None else _head(build.get("recorded_head"))


def needs_live_head(build: Mapping[str, Any], facts: Mapping[str, Any]) -> bool:
    """Whether resume may read the Build's live branch: only a Build that recorded no head and has no land record."""
    return (recorded_head(build, facts.get("restacks") or ()) is None
            and not is_landed(build, facts.get("landed") or ()))


def _due_verdict(build: Mapping[str, Any], facts: Mapping[str, Any], completed: frozenset[tuple[Any, ...]],
                 failed: frozenset[tuple[Any, ...]]) -> tuple[str, Optional[str]]:
    """``(start | skip | failed | unknown, head or reason)`` for the newest done Build of one Unit; a Build whose
    target (branch or Change) is unknown cannot be verified, so it refuses rather than being skipped."""
    if _target(build) is None:
        return "unknown", (f"build {build.get('card_id')} recorded no target (branch or Change) to verify; record "
                           "its target, then resume again")
    if is_landed(build, facts.get("landed") or ()):
        return "skip", None
    head = recorded_head(build, facts.get("restacks") or ()) or _head(build.get("live_head"))
    if head is None:
        return "unknown", (f"build {build.get('card_id')} recorded no head and its branch cannot be resolved; "
                           "restore the branch, then resume again")
    key = verification_key(build, head)
    if key in completed:
        return "skip", None
    return ("failed", head) if key in failed else ("start", head)


def _round_keys(facts: Mapping[str, Any]) -> frozenset[tuple[Any, ...]]:
    keys = (verification_key(v, v.get("head_sha")) for v in facts.get("completed") or ())
    return frozenset(k for k in keys if k is not None)


def mv_failed_keys(results: Sequence[Mapping[str, Any]]) -> frozenset[tuple[Any, ...]]:
    """The `verification_key` of every target, head and Unit whose newest Mechanical Verification result
    (``results`` oldest first: ``repo``, ``branch`` / ``pr_number``, ``unit``, ``head_sha``, ``result``) is ``fail``:
    a later pass or pending result at the same identity supersedes an earlier failure."""
    newest: dict[tuple[Any, ...], Any] = {}
    for result in results:
        key = verification_key(result, result.get("head_sha"))
        if key is not None:
            newest[key] = result.get("result")
    return frozenset(k for k, outcome in newest.items() if outcome == "fail")


def _plan_builds(facts: Mapping[str, Any], plan: dict[str, Any]) -> None:
    completed = _round_keys(facts)
    failed = mv_failed_keys(facts.get("mv_results") or ())
    for build in facts.get("builds") or ():
        verdict, value = _due_verdict(build, facts, completed, failed)
        if verdict == "unknown":
            plan["unknown"].append(value)
        elif verdict == "failed":
            plan["failed"].append(build["card_id"])
            plan["next_steps"].append(f"Mechanical Verification failed for build {build['card_id']} at its head; "
                                      "fix it before Verification can start.")
        elif verdict == "start":
            plan["start"].append({"card_id": build["card_id"], "repo": build.get("repo"), "branch": build.get("branch"),
                                  "pr_number": build.get("pr_number"), "head_sha": value,
                                  "base_branch": build.get("base_branch"), "unit": build.get("unit")})


def _superseded(facts: Mapping[str, Any], plan: Mapping[str, Any]) -> list[dict[str, str]]:
    """The ``done`` Cards of every recorded round, whole or partial, at the identity of a Unit that is due now: the
    fresh round replaces them, so they are archived (their history stays), and no lane keeps two unarchived Cards
    for one Unit and head."""
    due = {verification_key(s, s["head_sha"]) for s in plan["start"]}
    done = set(facts.get("done_verify") or ())
    out = []
    for row in facts.get("rounds") or ():
        if verification_key(row, row.get("head_sha")) in due:
            out += [{"card_id": c, "reason": SUPERSEDED_REASON} for c in row.get("card_ids") or () if c in done]
    return list({o["card_id"]: o for o in out}.values())


NO_LONGER_DUE = "Its Build is no longer due (a newer Build, a land record or a completed round settled it)."
SUPERSEDED_REASON = ("Resume starts a fresh full Verification round for this Card's Unit and head; this Card belongs "
                     "to an earlier round that never completed.")


def resume_plan(facts: Mapping[str, Any]) -> dict[str, Any]:
    """The resume decision over ``facts`` gathered now; ``state_unknown`` (with ``unknown`` reasons) refuses it.

    ``facts``: ``pause_id``; ``verify_cards`` (ids of every unfinished Verify Card) and ``own`` (those this resume
    run created, never archived); ``verify_blocked`` (``card_id``, ``block_reason`` of the blocked ones); ``held``
    (ids of held non-Verification Cards); ``blocked`` (``card_id``, ``block_reason`` of blocked non-Verification
    Cards); ``builds`` (`newest_builds` with ``card_id``, ``repo``, ``branch`` / ``pr_number``, ``base_branch``,
    ``unit``, ``recorded_head``, ``completed_at`` and, only when `needs_live_head`, ``live_head``); ``completed``
    (``repo``, target, ``unit``, ``head_sha`` of each round whose `round_card_ids` are all ``done``); ``rounds``
    (every recorded round's identity and ``card_ids``) with ``done_verify`` (ids of the ``done`` Verify Cards);
    ``landed``; ``restacks``; ``mv_results`` (every Mechanical Verification result, oldest first, `mv_failed_keys`);
    ``pending_decisions``. A Unit is due at its recorded head unless it landed or a completed round exists there.
    ``failed`` lists the Builds whose newest Mechanical Verification result at that identity is a failure. Resume approves nothing: pending decisions are only reported.
    """
    own, reason = set(facts.get("own") or ()), invalidated_reason(facts.get("pause_id"))
    stopped = [c["card_id"] for c in facts.get("blocked") or ()
               if str(c.get("block_reason") or "").startswith(PAUSE_BLOCK_PREFIX)]
    plan: dict[str, Any] = {
        "invalidated": [{"card_id": c, "reason": reason} for c in facts.get("verify_cards") or () if c not in own],
        "released": list(facts.get("held") or ()), "start": [], "failed": [], "unknown": [], "next_steps": [],
        "unblock": stopped}
    _plan_builds(facts, plan)
    plan["invalidated"] += _superseded(facts, plan)
    archived = {i["card_id"] for i in plan["invalidated"]}
    plan["next_steps"] += [f"Verify Card {c['card_id']} was blocked waiting for the owner ({c['block_reason']}); "
                           "resume archived it, and its Unit's fresh round replaces that request."
                           for c in facts.get("verify_blocked") or () if c["card_id"] in archived
                           and c.get("block_reason") and not str(c["block_reason"]).startswith(PAUSE_BLOCK_PREFIX)]
    plan["pending_decisions"] = _pending(facts.get("pending_decisions"), plan)
    plan["state_unknown"] = bool(plan["unknown"])
    return plan


def pending_step(pending: int) -> Optional[str]:
    """The ``next_steps`` line for ``pending`` waiting owner decisions (``None`` when there are none)."""
    return f"{pending} owner decision(s) are still waiting; resuming approved none of them." if pending else None


def counted(plans: Sequence[Mapping[str, Any]], pending: Optional[int]) -> dict[str, Any]:
    """``pending_decisions`` and ``next_steps`` from ``pending`` read now (``None``: unknown, no line), the other
    steps of ``plans`` kept; an earlier plan's count is never reported."""
    stale = {pending_step(p["pending_decisions"]) for p in plans}
    steps = list(dict.fromkeys(s for p in plans for s in p["next_steps"] if s not in stale))
    step = pending_step(pending) if pending else None
    return {"pending_decisions": pending, "next_steps": [*steps, *([step] if step else [])]}


def _pending(pending: Any, plan: dict[str, Any]) -> int:
    """The pending owner decisions to report (an unknown count refuses the resume); resume approves none."""
    if type(pending) is not int or pending < 0:
        plan["unknown"].append("the pending owner decisions cannot be counted")
        return 0
    step = pending_step(pending)
    if step:
        plan["next_steps"].append(step)
    return pending


def forge_window_start(resumes: Sequence[Mapping[str, Any]], active_pause: Optional[str]) -> str:
    """Where the sent-forge window of a pause starts (ISO-8601; ``""``: the Workstream's whole history): the newest
    finished resume. Only the row plus a completed hold is a finished resume, so while pause ``active_pause`` is in
    force (`pause_state`, which reads the holds) its own ``resume_workstream`` row is intent and ends nothing."""
    return max((str(r.get("ts") or "") for r in resumes
                if active_pause is None or resumed_pause_id(r) != str(active_pause)), default="")


def forge_operations(rows: Sequence[Mapping[str, Any]], since: str) -> list[dict[str, Any]]:
    """Forge writes the Trail recorded at or after ``since`` (ISO-8601; ``""``: all), newest first, as
    ``{card_id, kind, url, head_sha}``; refused or failed attempts and dry runs sent nothing and are skipped."""
    out = []
    for row in sorted(rows, key=lambda r: str(r.get("ts") or ""), reverse=True):
        sent = FORGE_DECISIONS.get(str(row.get("decision") or ""))
        if sent is None or row.get("result") not in sent or str(row.get("ts") or "") < since:
            continue
        raw = row.get("evidence")
        evidence: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        if evidence.get("dry_run") not in (None, False):
            continue  # a dry run sent nothing
        head = evidence.get("head_sha") or evidence.get("new_head_sha")
        out.append({"card_id": row.get("card_id") or None, "kind": row["decision"],
                    "url": evidence.get("url") if isinstance(evidence.get("url"), str) else None,
                    "head_sha": _head(head)})
    return out


_GIT_PUSH_RE = re.compile(r"\bgit\b[\s\S]*?\b(?:push|send-pack)\b", re.IGNORECASE)
_FORGE_CLI_RE = re.compile(r"\b(gh|glab)\b", re.IGNORECASE)
_SUBCOMMANDS_RE = re.compile(r"""[\s"',\[]*([a-z][\w-]*)[\s"',]+([a-z][\w-]*)""", re.IGNORECASE)


def forge_write_intent(text: str, read_only: Mapping[str, Collection[tuple[str, str]]]) -> bool:
    """Whether a shell command or code string may write to a forge: ``git`` with a later ``push`` / ``send-pack``, or
    a ``gh`` / ``glab`` call whose next two words are not a pair ``read_only`` lists for that CLI (the adapter passes
    `evals.barrier_argv.FORGE_CLI_READ_ONLY`). Raw-text, word-boundary matching, so quoting, argv lists and shell
    operators hide nothing; it over-blocks by design."""
    if _GIT_PUSH_RE.search(text):
        return True
    for match in _FORGE_CLI_RE.finditer(text):
        sub = _SUBCOMMANDS_RE.match(text, match.end())
        pair = (sub.group(1).lower(), sub.group(2).lower()) if sub else None
        if pair not in read_only.get(match.group(1).lower(), ()):
            return True
    return False


def build_handoff(handoffs: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """The newest of a Build's run handoffs (oldest first) that names a branch, a Change or a head."""
    return next((m for m in reversed(handoffs) if m.get("branch") or m.get("head_sha") or m.get("pr_number")), {})


def round_ids_of(res: Mapping[str, Any]) -> Optional[list[str]]:
    """Every Card the round a successful `spawn_verification_pair` reports requires (`round_card_ids`)."""
    panel = res.get("panel")
    lanes = {"panel_lanes": panel.get("lanes"), "rigor": "high"} if isinstance(panel, Mapping) else {}
    return round_card_ids({**res, **lanes})


def missing_reviewers(res: Mapping[str, Any]) -> list[str]:
    raw = res.get("specialists")
    roster: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    return [f"{r.get('id')} ({r.get('start_error') or 'not created'})" for r in roster.get("reviewers") or []
            if isinstance(r, Mapping) and r.get("role") == "required" and not r.get("card_id")]


def incomplete_result(result: Mapping[str, Any], incomplete: list[str], *, store: bool = False) -> dict[str, Any]:
    """``resume_incomplete``: still paused (the hold stays open), every Card this run created held; ``blocked_by:
    state_unknown`` when a store failed."""
    workstream = result["workstream"]
    return {"ok": False, "paused": True, "already_resumed": False, "resume_incomplete": True,
            "incomplete": incomplete, "released": [], "unblocked": [], **result,
            **({"blocked_by": "state_unknown"} if store else {}),
            "error": f"Resume incomplete; the workstream stays paused: {'; '.join(incomplete)}. Run "
                     f"`hermes factonio resume {workstream}` again."}


def unknown_result(result: Mapping[str, Any], why: str) -> dict[str, Any]:
    """The hold completion failed and its durable state cannot be read: neither paused nor resumed is promised."""
    workstream = result["workstream"]
    return {"ok": False, "paused": None, "already_resumed": False, "resume_incomplete": True, "incomplete": [why],
            "released": [], "unblocked": [], **result, "blocked_by": "state_unknown",
            "error": f"Resume outcome unknown: {why}. Run `hermes factonio status --workstream {workstream}`, then "
                     f"`hermes factonio resume {workstream}` again if it still reads paused."}


__all__ = [
    "FORGE_DECISIONS", "HOLD_RELEASED_RESULT", "NO_LONGER_DUE", "PAUSE_BLOCK_PREFIX", "PAUSE_WORKSTREAM_DECISION",
    "RESUME_WORKSTREAM_DECISION", "RESUMING_RESULT", "SUPERSEDED_REASON", "TERMINAL_STATUSES", "VERIFY_CARD_PHASES", "build_handoff", "build_target", "card_phase", "forge_window_start",
    "forge_operations", "forge_write_intent", "hold_pause", "incomplete_result", "is_hold", "open_hold_pauses", "open_holds",
    "released_pauses", "settled_state", "invalidated_reason", "missing_reviewers", "unknown_result",
    "round_ids_of", "is_landed", "mv_failed_keys", "needs_live_head", "newest_builds", "pause_refusal",
    "pause_state", "pending_step", "counted", "recorded_head", "resume_plan", "resumed_pause_id", "round_card_ids",
    "round_lane_ids", "verification_key",
]


def review_href(workstream: str) -> str:
    """The Desktop route of a Workstream's full review: its Ledger, filtered to the Workstream."""
    return "/factonio?" + urlencode({"tab": "ledger", "workstream": workstream})
