"""`/v2` Unit retry and rerun history (pure, zero I/O): each Card's ``superseded`` and ``earlier_runs``, each round's
``mechanical`` receipt history and the Unit's ``retry_summary`` (`UnitSummaryV2` / `RoundV2` / `CardV2`).

Nothing is re-decided here. `build_unit` already planned the rounds (`evidence.round_plan`: windows, scopes, heads,
governing checks) and attributed their receipts (`evidence.attribute`, the current round's being the one its status
read); the Build Retry budget is the stamped `summarize_unit_retries` entry (`WorkstreamFacts.budgets`), Panel holds
are `units.verify_panel_hold`, countersigns `units.countersigned_round` and specialist results the recorded rounds of
the served `specialist_review`, the live gate capping only the current round. Every round is marked by the same rules
from its own evidence, so a new Build, a policy change or a later review never repaints an earlier round.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple, Optional

from ..foundation.vocabulary import duration_or_none
from ..metrics.workstream_summary import ts_seconds, verdict_tone
from ..metrics.workstream_summary.core import Panels
from ..metrics.workstream_summary.evidence import RoundPlan, RoundReceipts, attribute
from ..metrics.workstream_summary.holds import receipt_status
from ..metrics.workstream_summary.units import (
    CountersignIndex,
    countersigned_rounds,
    index_countersigns as index_countersigns,
    verify_panel_hold,
)
from ..repos.specialist_gate import SIGNED_ROUNDS
from ..verification.land_gate import SPECIALIST_CLEAR_STATES
from ..verification.panel import summarize_unit_retries
from .workstream_units import CARD_STAGE, CHECK_STAGE, QUEUED, WorkstreamFacts, ai_status, run_seconds, unit_plan

Run = Mapping[str, Any]  # one kanban run of a Card: ``started_at``, ``ended_at``, ``outcome`` (+ budget evidence)

# Served ``(label, tone)`` of an earlier run by its recorded kanban outcome (never its error text).
RUN_WORDS: dict[str, tuple[str, str]] = {
    "completed": ("Done", "ok"), "blocked": ("Blocked", "bad"), "crashed": ("Crashed", "bad"),
    "timed_out": ("Timed out", "bad"), "spawn_failed": ("Failed to start", "bad"), "gave_up": ("Gave up", "bad"),
    "reclaimed": ("Interrupted", "warn"), "rate_limited": ("Rate limited", "warn"),
    "review_requested": ("Review", "info"), "changes_requested": ("Changes requested", "warn"),
    "dependency_wait": ("Waiting", "muted"),
}
RUN_ENDED: tuple[str, str] = ("Ended", "muted")  # an unknown or unrecorded outcome
_FORMAL = frozenset({"pass", "fail", "skipped"})
# Round mark of one required reviewer state (any other state fails closed); unavailable evidence never reads as pass.
_REVIEWER_MARKS = {"pass": None, "pending": "running", "reject": "fail", "crashed": "fail", "malformed": "fail",
                   "inconclusive": "warn", "stale": "warn", "missing": "warn", "not_started": "warn"}


def earlier_runs(runs: Sequence[Run], status: Any) -> list[dict[str, Any]]:
    """Every execution before a Card's current one, oldest first: all runs of a queued Card (`QUEUED`, its next run
    has not started), else all but its newest."""
    prior = list(runs) if status in QUEUED else list(runs)[:-1]
    out = []
    for run in prior:
        label, tone = RUN_WORDS.get(str(run.get("outcome")), RUN_ENDED)
        out.append({"label": label, "tone": tone, "active_seconds": run_seconds(run)})
    return out


def mechanical_run(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """One `MechanicalRunV2`: the receipt's state (`holds.receipt_status`), its required Harness hooks (never Formal
    or CI), its Formal outcome (``None``: not run) and recorded wall time (``None`` while live or unknown)."""
    hooks = receipt.get("hooks")
    harness = [h for h in (hooks if isinstance(hooks, (list, tuple)) else ())
               if isinstance(h, Mapping) and h.get("optional") is not True and h.get("kind") != "formal_spec"]
    formal = receipt.get("formal_spec")
    return {"state": CHECK_STAGE.get(receipt_status(receipt), "pending"),
            "harness_passed": sum(1 for h in harness if h.get("status") == "pass"), "harness_total": len(harness),
            "formal": formal if formal in _FORMAL else None,
            "duration_seconds": None if receipt.get("live") is True else duration_or_none(receipt.get("duration_s"))}


def round_mechanical(found: RoundReceipts) -> Optional[dict[str, Any]]:
    """A round's `MechanicalRoundV2`: its governing receipt and the distinct executions it replaced, oldest first."""
    if found.governing is None:
        return None
    return {**mechanical_run(found.governing), "earlier_runs": [mechanical_run(r) for r in found.earlier]}


# --- per-round marks and the retry summary ----------------------------------------------------------------------


def fold_marks(states: Sequence[Optional[str]]) -> str:
    """One governing mark of a round's stage states: ``running`` while any runs, then ``fail`` > ``warn``; ``pass``
    only when every present state passed or was skipped and one passed; otherwise ``pending`` (missing evidence
    never reads as success)."""
    present = [s for s in states if s is not None]
    for state in ("running", "fail", "warn"):
        if state in present:
            return state
    return "pass" if "pass" in present and set(present) <= {"pass", "skipped"} else "pending"


def _worst(a: Optional[str], b: Optional[str]) -> Optional[str]:
    return fold_marks([a, b]) if a and b else a or b


def verify_state(rnd: RoundPlan, hold: Any, countersigned: bool) -> str:
    """AI Verification of one round (`workstream_units.ai_status` of its governing checks under its own Panel
    ``hold`` and countersign); a pass needs every governing check's own passing verdict."""
    if not rnd.active:
        return "pending"
    status = ai_status(rnd.active, hold, countersigned)
    return "pending" if status == "pass" and any(verdict_tone(c.get("verdict")) != "pass" for c in rnd.active) \
        else status


def _review_mark(reviewers: Any) -> Optional[str]:
    """The required reviewers' fold (``running`` > ``fail`` > ``warn``; ``None`` once all passed or none is
    required); advisory reviewers never count."""
    marks = [_REVIEWER_MARKS.get(str(r.get("state")), "fail") for r in reviewers or ()
             if isinstance(r, Mapping) and r.get("role") == "required"]
    return next((s for s in ("running", "fail", "warn") if s in marks), None)


Recorded = tuple[Any, Any, Optional[str], bool, Optional[str]]  # (head, ts, required mark, has required, base_branch)


def _base_ok(round_base: Optional[str], rev_base: Optional[str]) -> bool:
    """Whether a recorded review's base is compatible with its round, from that round's own evidence only: Cards with
    conflicting bases (``""``) never match; a base named on the Cards needs the same recorded review base; Cards naming
    no base (normal PR Cards) attribute the review by revision and window alone."""
    if round_base is None:
        return True
    return round_base != "" and round_base == rev_base


def recorded_rounds(review: Mapping[str, Any], signed: Sequence[str] = ()) -> list[Recorded]:
    """Every specialist round of ``review`` oldest first, marked by its own recorded roster, roles, revision, base
    and brief (`history`; the gate keeps the newest round there too once a policy change staled its current rows, which
    then only decide live eligibility) with a required rejection an owner countersign covers reading ``warn``
    (``signed``: the round ids the gate found covered; the newest round's when it is ``countersigned``)."""
    signed_ids = frozenset(signed)
    current = review.get("round") if isinstance(review.get("round"), Mapping) else None
    rows = [(h, h.get("id") in signed_ids) for h in review.get("history") or () if isinstance(h, Mapping)]
    if current is not None and (current.get("id") is None or current.get("id") not in {h.get("id") for h, _ in rows}):
        rows.append(({**current, "reviewers": review.get("reviewers")},
                     review.get("state") == "countersigned" or current.get("id") in signed_ids))
    out = []
    for row, covered in sorted(rows, key=lambda r: int(r[0]["index"]) if type(r[0].get("index")) is int else 0):
        reviewers = row.get("reviewers")
        mark = _review_mark(reviewers)
        has_req = any(isinstance(r, Mapping) and r.get("role") == "required" for r in reviewers or ())
        raw_base = row.get("base_branch")
        base = raw_base.strip() or None if isinstance(raw_base, str) else None
        out.append((row.get("head_sha"), row.get("ts"), "warn" if mark == "fail" and covered else mark, has_req, base))
    return out


def _start_index(plan: Sequence[RoundPlan], idxs: Iterable[int]) -> tuple[list[float], list[int]]:
    pairs = sorted((s, i) for i in idxs if (s := plan[i].start) is not None)
    starts, max_idx, hi = [], [], -1
    for start, idx in pairs:
        hi = idx if idx > hi else hi
        starts.append(start)
        max_idx.append(hi)
    return starts, max_idx


def _head_windows(plan: Sequence[RoundPlan]
                  ) -> tuple[dict[str, list[int]], tuple[list[float], list[int]], list[tuple[Optional[str], Optional[str]]]]:
    """Per governing head its round indexes, every round's ``(sorted starts, prefix max index)`` (a review's Build
    window is found among all rounds, never only among those at its revision) and each round's ``(head, base)``."""
    by_head: dict[str, list[int]] = {}
    keys: list[tuple[Optional[str], Optional[str]]] = []
    for i, rnd in enumerate(plan):
        keys.append((rnd.head, rnd.base))
        if rnd.head is not None:
            by_head.setdefault(rnd.head, []).append(i)
    return by_head, _start_index(plan, range(len(plan))), keys


def _place_recorded(records: Sequence[Recorded], keys: Sequence[tuple[Optional[str], Optional[str]]],
                    by_head: Mapping[str, list[int]], windows: tuple[list[float], list[int]]
                    ) -> tuple[dict[int, list[Optional[str]]], dict[str, Optional[str]],
                               dict[str, tuple[list[int], list[Optional[str]]]]]:
    """``(placed, unattributed, later_hold)``: each recorded review lands in the round whose Build window holds its
    time only when that round's governing revision and base (``keys``) match it; otherwise (outside every window,
    untimed, another round's revision or base) it is unattributed and may only hold rounds at its revision."""
    placed: dict[int, list[Optional[str]]] = {}
    unattributed: dict[str, Optional[str]] = {}
    later_hold: dict[str, tuple[list[int], list[Optional[str]]]] = {}
    starts, max_idx = windows
    for sha, ts, mark, _, rev_base in records:
        head, at = str(sha or "").lower(), ts_seconds(ts)
        pos = bisect_right(starts, at) - 1 if at is not None else -1
        ridx = max_idx[pos] if pos >= 0 else -1
        if ridx >= 0 and keys[ridx][0] == head and _base_ok(keys[ridx][1], rev_base):
            placed.setdefault(ridx, []).append(mark)
            if mark is not None:
                js, marks = later_hold.setdefault(head, ([], []))
                js.append(ridx)
                marks.append(mark)
        elif head in by_head:
            unattributed[head] = _worst(unattributed.get(head), mark)
    for head, (js, marks) in later_hold.items():
        if len(js) > 1:
            pairs = sorted(zip(js, marks, strict=True), key=lambda p: p[0])
            later_hold[head] = ([p[0] for p in pairs], [p[1] for p in pairs])
    return placed, unattributed, later_hold


def specialist_marks(review: Optional[Mapping[str, Any]], plan: Sequence[RoundPlan], signed: Sequence[str] = ()
                     ) -> list[Optional[str]]:
    """Per Build round its required specialist result (``None``: none), decided from that round's own Cards and the
    specialist rounds recorded in its Build window (`_place_recorded`). Unattributed reviews and later same-head
    reviews may hold a round, never clear it. Whenever required specialists apply (a recorded required review or a
    required reviewer on the live roster), a round without an attributed review of its own reads ``warn``, never
    ``pass``; a cleared live gate is the current round's own review. The live gate (never persisted) caps only the
    current round: uncleared, it never reads as passed."""
    out: list[Optional[str]] = [None] * len(plan)
    if not review or not plan:
        return out
    records = recorded_rounds(review, signed)
    by_head, windows, keys = _head_windows(plan)
    placed, unattributed, later_hold = _place_recorded(records, keys, by_head, windows)
    required = any(has_req for _, _, _, has_req, _ in records) or any(
        isinstance(r, Mapping) and r.get("role") == "required" for r in review.get("reviewers") or ())
    last, cleared = len(plan) - 1, review.get("state") in SPECIALIST_CLEAR_STATES
    for i, (rhead, _) in enumerate(keys):
        if own := placed.get(i):  # a round's own attributed review alone decides it
            out[i] = own[-1]
            continue
        holds = [unattributed.get(rhead)] if rhead is not None else []
        if rhead is not None and (entry := later_hold.get(rhead)) is not None:
            pos = bisect_right(entry[0], i)
            holds.append(entry[1][pos] if pos < len(entry[0]) else None)
        for mark in holds:  # unattributed or later evidence may only hold; a historical round never runs
            out[i] = _worst(out[i], "warn" if mark == "running" and i != last else mark)
        if required and out[i] is None and not (cleared and i == last):
            out[i] = "warn"
    if not cleared:
        live = _review_mark(review.get("reviewers")) or "warn"
        out[last] = _worst(out[last], live if last in placed or live != "fail" else "warn")
    return out


def retry_used(plan: Sequence[RoundPlan], runs: Mapping[str, Sequence[Run]],
               budgets: Mapping[str, Mapping[str, Any]]) -> int:
    """Build retries the Unit consumed: the stamped `summarize_unit_retries` entry (archived executions included) of
    its newest Build counted in one, else the implicit Unit of its own Builds; ``0`` without a Build."""
    builds = [rnd.build for rnd in plan if rnd.build is not None]
    entry = next((budgets[i] for i in (str(b.get("id")) for b in reversed(builds)) if i in budgets), None)
    if entry is None and builds:
        ids = {str(b.get("id")) for b in builds}
        entry = next((e for e in summarize_unit_retries(builds, runs, implicit_unit=True)["by_unit"].values()
                      if ids & {str(i) for i in e["card_ids"]}), None)
    return int(entry["retries"]) if entry is not None else 0


class UnitHistory(NamedTuple):
    cards: list[list[dict[str, Any]]]  # per round, per card (round order): ``{superseded, earlier_runs}``
    mechanical: list[Optional[dict[str, Any]]]  # per round: `round_mechanical`
    retry_summary: Optional[dict[str, Any]]


def _round_marks(unit: Mapping[str, Any], facts: WorkstreamFacts, panels: Panels, plan: Sequence[RoundPlan],
                 mechanical: Sequence[Optional[Mapping[str, Any]]], *,
                 countersigns: Optional[CountersignIndex] = None) -> list[str]:
    """One governing mark per round from its own Build, receipt, AI Verification (its own Panel hold and countersign;
    the current round's exactly as `stage_flow` folds it) and required specialist result."""
    decided = facts.specialist_reviews.get(str(unit["key"])) or {}
    specialist = specialist_marks(unit.get("specialist_review"), plan,
                                  (decided.get("review") or {}).get(SIGNED_ROUNDS) or ())
    signed_ai = countersigned_rounds(str(unit["key"]), plan, facts.meta.get("governing_trail"), panels,
                                     indexed=countersigns)
    marks = []
    for i, (rnd, mech, spec) in enumerate(zip(plan, mechanical, specialist, strict=True)):
        current = i == len(plan) - 1
        hold = unit["panel_hold"] if current else verify_panel_hold(rnd.active, panels)
        ai = verify_state(rnd, hold, unit["countersigned"] if current else i in signed_ai)
        build = CARD_STAGE.get(str(rnd.build.get("status")), "pending") if rnd.build is not None else "pending"
        marks.append(fold_marks([build, str(mech["state"]) if mech else "pending", ai, spec]))
    return marks


def unit_history(unit: Mapping[str, Any], facts: WorkstreamFacts, panels: Panels, *,
                 countersigns: Optional[CountersignIndex] = None) -> UnitHistory:
    """The Unit's display history. ``retry_summary`` is ``None`` when it used no Build retry and replaced nothing;
    ``reruns`` counts exactly the earlier runs of its Build Cards, the replaced receipts and the superseded built-in
    check Cards over every round (never Panel lanes, specialists or new rounds); ``limit`` is the effective
    ``max_retries`` (``None`` when unknown), never a round count."""
    plan = unit_plan(unit)
    found = unit.get("round_receipts") or attribute(plan, facts.evidence.receipts)
    prior = [[earlier_runs(facts.runs.get(str(c.get("id")), ()), c.get("status")) for c in rnd.cards] for rnd in plan]
    cards = [[{"superseded": str(c.get("id")) in rnd.superseded, "earlier_runs": before}
              for c, before in zip(rnd.cards, row, strict=True)] for rnd, row in zip(plan, prior, strict=True)]
    mechanical = [round_mechanical(f) for f in found]
    reruns = (sum(len(row[0]) for rnd, row in zip(plan, prior, strict=True) if rnd.build is not None)
              + sum(len(f.earlier) for f in found if f.governing is not None) + sum(len(r.superseded) for r in plan))
    used = retry_used(plan, facts.runs, facts.budgets)
    if used == 0 and reruns == 0:
        return UnitHistory(cards, mechanical, None)
    max_retries = facts.meta.get("max_retries")
    return UnitHistory(cards, mechanical, {
        "used": used, "limit": max_retries if type(max_retries) is int and max_retries >= 0 else None,
        "rounds": _round_marks(unit, facts, panels, plan, mechanical, countersigns=countersigns), "reruns": reruns})
