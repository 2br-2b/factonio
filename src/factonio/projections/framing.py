"""`/v2` Define and Design steps of a workstream (pure, zero I/O): ``framing_steps`` of `GET /v2/workstreams` summaries
and `GET /v2/workstreams/{workstream}` detail, the two framing stages served like a unit's stage flow.

Each step's status comes from the workstream's served ``framing`` (`metrics.workstream_summary`, never re-decided
here); its cards, latest card, current-attempt timers and arena count come from the workstream's Define / Design
cards outside every unit and its served arenas. `with_needs` links each step to the first needs-you inbox item on one
of its cards.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from ..metrics.workstream_summary import chrono_key, norm_phase
from .workstream_units import Attempt, Card, attempts_span, card_view

FRAMING_PHASES: tuple[tuple[str, str], ...] = (("define", "Define"), ("design", "Design"))
FRAMING_STATUSES: tuple[str, ...] = ("pending", "running", "pass", "warn", "fail", "skipped", "awaiting")
# `metrics.workstream_summary` framing words -> step status (``attention`` splits on the latest card: `_attention`).
_WORD_STATUS = {"queued": "pending", "running": "running", "done": "pass", "awaiting": "awaiting",
                "skipped": "skipped"}
_BLOCKED = frozenset({"blocked", "triage"})
Timers = Mapping[str, Attempt]  # card id -> its `current_attempt`


def _status(word: Optional[str], latest: Optional[Mapping[str, Any]], skipped: bool) -> str:
    """The step status of one served framing word: no word is ``pending`` (``skipped`` when later work started
    without a card of the step); ``attention`` is ``fail`` on a blocked latest card, else ``warn``."""
    if word is None:
        return "skipped" if skipped else "pending"
    if word == "attention":
        return "fail" if latest is not None and latest["status"] in _BLOCKED else "warn"
    return _WORD_STATUS.get(word, "pending")


def _latest(card: Optional[Card], timers: Timers, roots: Sequence[str]) -> Optional[dict[str, Any]]:
    if card is None:
        return None
    view = card_view(card, timers, roots)
    return {"card_id": view["id"], "title": view["title"], "status": view["status"], "vendor": view["vendor"],
            "model_short": view["model_short"], "active_seconds": view["active_seconds"],
            "anchor_epoch_ms": view["anchor_epoch_ms"]}


def framing_steps(framing: Mapping[str, Optional[str]], cards: Sequence[Card], arenas: Sequence[Mapping[str, Any]],
                  timers: Timers, *, has_units: bool, roots: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Exactly two steps, ``define`` then ``design``, from the served ``framing`` words, the workstream's Define /
    Design ``cards`` outside every unit, its served ``arenas`` (``target`` = phase) and the cards' current-attempt
    ``timers``; a step is timed by its newest card's current attempt only. ``need`` stays ``None`` here (`with_needs`)."""
    by_phase = {phase: sorted((c for c in cards if norm_phase(c) == phase), key=chrono_key)
                for phase, _ in FRAMING_PHASES}
    later = {"define": bool(by_phase["design"]) or has_units, "design": has_units}
    out = []
    for phase, label in FRAMING_PHASES:
        own = by_phase[phase]
        latest = _latest(own[-1] if own else None, timers, roots)
        status = _status(framing.get(phase), latest, later[phase])
        started, ended = attempts_span(own[-1:], timers, own[-1].get("status") == "running") if own else (None, None)
        out.append({"phase": phase, "label": label, "status": status, "card_count": len(own), "latest": latest,
                    "wall_seconds": (ended - started) // 1000 if started and ended and ended >= started else None,
                    "started_ms": started, "ended_ms": ended, "need": None,
                    "arena_count": sum(1 for a in arenas if a["target"] == phase)})
    return out


def with_needs(steps: Sequence[Mapping[str, Any]], framing_cards: Sequence[Mapping[str, Any]],
               items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``steps`` with each ``need`` set to ``{item_id, kind}`` of the first needs-you item in ``items`` (inbox order,
    each carrying ``card_id``) on one of the step's served ``framing_cards``; other steps keep ``None``."""
    phase_of = {c["id"]: c["phase"] for c in framing_cards}
    out = []
    for step in steps:
        item = next((i for i in items if phase_of.get(i.get("card_id")) == step["phase"]), None)
        out.append({**step, "need": None if item is None else {"item_id": item["item_id"], "kind": item["kind"]}})
    return out
