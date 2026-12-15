"""Pure Core: the one Workstream closure rule (served status, spawn guard) and manual Done over it."""

from __future__ import annotations

import math
from typing import Any, Mapping, Optional, Sequence

from ..foundation.vocabulary import INACTIVE_CARD_STATUSES
from ..verification.panel import evaluate_workstream_closure

BETWEEN_UNITS = "between_units"
# Change states that settle a started unit for manual Done (`ports.CHANGE_STATES` minus ``open``).
SETTLED_CHANGE_STATES: tuple[str, ...] = ("merged", "closed")


def planned_unit_count(planned_units: Any, quick: Any) -> Optional[int]:
    """The known planned unit count: ``1`` for a quick (Define-less) workstream, else a positive int, else ``None``."""
    if quick is True:
        return 1
    return planned_units if type(planned_units) is int and planned_units > 0 else None


def _finite(value: Any) -> Optional[float]:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _reopened(cards: Sequence[Mapping[str, Any]], marks: Mapping[str, Any], done_at: float) -> bool:
    """Does a card the Done row did not observe exist? With the row's recorded ``card_ids`` (every card id seen when
    Done was accepted): any card outside that set. A legacy row without them: a card created strictly after
    ``done_at``. A malformed record or a card with no readable id / creation time reopens (fail closed)."""
    seen = marks.get("card_ids")
    if seen is not None:
        if not isinstance(seen, (list, tuple)) or not all(isinstance(i, str) for i in seen):
            return True
        known = set(seen)
        return any(not isinstance(c.get("id"), str) or c["id"] not in known for c in cards)
    return any((created := _finite(c.get("created_at"))) is None or created > done_at for c in cards)


def done_row_current(cards: Sequence[Mapping[str, Any]], marks: Mapping[str, Any]) -> bool:
    """Is the newest ``close_workstream`` row of ``marks`` still in force for ``cards`` (none new since, `_reopened`)?"""
    done_at = _finite(marks.get("marked_done_at"))
    return done_at is not None and not _reopened(cards, marks, done_at)


def workstream_closure(
    mode: Optional[str],
    cards: Any,
    merged_prs: Any,
    *,
    planned_units: Any = None,
    marks: Optional[Mapping[str, Any]] = None,
    report_exists: bool = False,
) -> dict[str, Any]:
    """``{closed, reason, waiting_reason, units_total, merged_units, active_cards}``: the single closure decision.

    ``marks`` are the trail facts of `trail.workstream_closure_marks_from_trail` (``quick``: the start row skipped
    Define; ``marked_done_at``: the newest ``close_workstream`` row, epoch seconds; ``card_ids``: the card ids it
    observed, ``None`` on a legacy row). ``investigate`` is unchanged
    (`evaluate_workstream_closure`). Delivery closes with ``planned_units_merged`` when the planned count is known (a
    quick workstream, mode ``quick`` or ``marks.quick``, counts 1), at least that many units exist, every unit is
    merged and no card is active; else with ``marked_done`` when a Done row exists, no card is active and none is new
    since (`_reopened`). Not closed with every unit merged and no active card: ``waiting_reason`` ``between_units``.
    Malformed input stays open."""
    base = evaluate_workstream_closure(mode, cards, merged_prs, report_exists=report_exists)
    out = {**base, "waiting_reason": None}
    if mode == "investigate":
        return out
    marks = marks if isinstance(marks, Mapping) else {}
    all_merged = base["closed"] is True
    planned = planned_unit_count(planned_units, mode == "quick" or marks.get("quick") is True)
    if all_merged and planned is not None and base["units_total"] >= planned:
        return {**out, "closed": True, "reason": "planned_units_merged"}
    rows = [c for c in (cards if isinstance(cards, (list, tuple)) else []) if isinstance(c, Mapping)]
    if base["active_cards"] == 0 and done_row_current(rows, marks):
        return {**out, "closed": True, "reason": "marked_done"}
    return {**out, "closed": False, "reason": None, "waiting_reason": BETWEEN_UNITS if all_merged else None}


def manual_done_refusal(cards: Sequence[Mapping[str, Any]], units: Sequence[Mapping[str, Any]]
                        ) -> Optional[dict[str, Any]]:
    """``None`` when manual Done is allowed, else ``{error, live_card_ids, open_unit_keys}``.

    ``cards``: every workstream card (``id``, ``status``); live = not ``done`` / ``archived`` / ``cancelled``.
    ``units``: the started units (``key``, Change ``state``); open = a state outside `SETTLED_CHANGE_STATES`
    (open, unknown or never published)."""
    live = sorted(str(c.get("id")) for c in cards if c.get("status") not in INACTIVE_CARD_STATUSES)
    open_keys = [str(u.get("key")) for u in units if u.get("state") not in SETTLED_CHANGE_STATES]
    if not live and not open_keys:
        return None
    parts = ([f"live card(s) {', '.join(live)}"] if live else []) + (
        [f"unit(s) {', '.join(open_keys)} with a Change neither merged nor closed"] if open_keys else [])
    return {"error": f"Refusing to mark the workstream Done: {'; '.join(parts)}",
            "live_card_ids": live, "open_unit_keys": open_keys}


# Why the closure rule keeps an eligible workstream open even with a Done row, by mode (``None``: any other mode).
NOT_CLOSABLE: dict[Optional[str], str] = {
    "investigate": "an investigation closes only when its Define card is done and its report exists, not by Done",
    None: "the closure rule keeps it open even with a Done row",
}


def manual_done_decision(inputs: Mapping[str, Any], units: Sequence[Mapping[str, Any]], now: float
                         ) -> dict[str, Any]:
    """Manual Done over ONE snapshot: ``{action, decision_id, card_ids, error, live_card_ids, open_unit_keys}``.

    ``inputs``: the exact `workstream_closure` keyword inputs the served status was decided on; ``units``: its started
    units (`manual_done_refusal`). ``refuse`` a live card or open unit, else ``already_done`` when the rule already
    closes (``decision_id``: the Done row in force, else ``None``), else ``write`` when the same rule closes with a
    Done row observing ``card_ids`` (every snapshot card) at ``now``, else ``refuse`` with the rule's reason."""
    out: dict[str, Any] = {"action": "refuse", "decision_id": None, "card_ids": [], "error": None,
                           "live_card_ids": [], "open_unit_keys": []}
    cards = [c for c in inputs.get("cards") or () if isinstance(c, Mapping)]
    refusal = manual_done_refusal(cards, units)
    if refusal is not None:
        return {**out, **refusal}
    marks = inputs.get("marks") or {}
    if workstream_closure(**inputs)["closed"] is True:
        current = done_row_current(cards, marks)
        return {**out, "action": "already_done", "decision_id": marks.get("marked_done_id") if current else None}
    card_ids = sorted(c["id"] for c in cards if isinstance(c.get("id"), str))
    candidate = {**marks, "marked_done_at": now, "marked_done_id": None, "card_ids": card_ids}
    if workstream_closure(**{**inputs, "marks": candidate})["closed"] is True:
        return {**out, "action": "write", "card_ids": card_ids}
    reason = NOT_CLOSABLE.get(inputs.get("mode")) or NOT_CLOSABLE[None]
    return {**out, "error": f"Refusing to mark the workstream Done: {reason}"}
