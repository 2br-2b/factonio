"""Manual Done of a Workstream: at most one ``close_workstream`` Decision Trail row, decided by
`metrics.workstream_closure.manual_done_decision` over the one snapshot the served status is projected from.

Owner surfaces only (CLI ``hermes factonio done``, ``POST /workstreams/{workstream}/done``, the owner / orchestrator
agent tool ``factonio_mark_done``); the closure the row feeds is `metrics.workstream_closure.workstream_closure`.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from typing import Any, Callable, Mapping, Optional

from ..foundation.store_kanban import open_kanban_ro, resolve_kanban_db_path
from ..foundation.validators import validate_workstream_slug
from ..metrics import thread_cards
from ..metrics.workstream_closure import manual_done_decision
from ..metrics.workstream_summary import change_lifecycle, norm_phase, workstream_projection
from ..trail import IdempotencyConflictError, log_decision_once

DONE_ACTORS: tuple[str, ...] = ("cli", "human", "agent")
WHY_MAX_CHARS = 500


def _result(workstream: Any) -> dict[str, Any]:
    echo = workstream[:200].replace("\x00", "") if isinstance(workstream, str) else None
    return {"ok": False, "done": False, "already_done": False, "refused": False, "not_found": False,
            "db_error": False, "workstream": echo, "decision_id": None, "live_card_ids": [], "open_unit_keys": [],
            "error": None}


def _clean_why(why: Any) -> Optional[str]:
    if why is None:
        return None
    if not isinstance(why, str) or not why.strip() or len(why) > WHY_MAX_CHARS or "\x00" in why:
        raise ValueError(f"why must be non-blank text of at most {WHY_MAX_CHARS} characters without NUL bytes")
    return why.strip()


def started_units(units: Any, meta: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``[{key, change_id, state}]`` of every `workstream_projection` unit with a non-archived Build card; ``state``
    is its `change_lifecycle` (``open`` / ``merged`` / ``closed`` / ``unknown``)."""
    out = []
    for unit in units:
        if any(norm_phase(c) == "build" and c.get("status") != "archived" for c in unit["cards"]):
            key = str(unit["key"])
            change_id = {"pr": unit["number"], "local": key.removeprefix("local:")}.get(unit["kind"])
            out.append({"key": key, "change_id": change_id, "state": change_lifecycle(unit, meta.get("change_gates"))})
    return out


class _Settled(Exception):
    """Ends the Done write transaction without a row; ``result`` is the final response."""

    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("manual Done settled without a write")
        self.result = result


Snapshot = tuple[list[dict[str, Any]], Mapping[str, Any], Mapping[str, Any]]


def _snapshot(workstream: str, board: Optional[str], tconn: sqlite3.Connection) -> Optional[Snapshot]:
    """``(live cards, meta, closure inputs)`` of ``workstream`` from ONE `thread_cards` read (one `kanban.db` read
    transaction; every `trail.db` read on ``tconn``, the Done write transaction), else ``None`` (no live card)."""
    path = resolve_kanban_db_path(board)
    kconn = open_kanban_ro(path, strict=True)
    if kconn is None:
        return None
    inputs: dict[str, dict[str, Any]] = {}
    with closing(kconn):
        res = thread_cards(path, workstream=workstream, conn=kconn, trail_conn=tconn, closure_inputs=inputs)
    cards = [c for c in res.get("cards") or () if isinstance(c, dict) and c.get("workstream") == workstream]
    meta = (res.get("workstreams") or {}).get(workstream)
    closure = inputs.get(workstream)
    return (cards, meta, closure) if cards and isinstance(meta, Mapping) and closure else None


def _decide(res: dict[str, Any], workstream: str, board: Optional[str], row: dict[str, Any]
            ) -> Callable[[sqlite3.Connection], None]:
    """`log_decision_once` ``existing``: read the snapshot and decide inside the write transaction. ``not_found``,
    a refusal or ``already_done`` raises `_Settled` (nothing written); ``write`` adds the repo and the observed
    ``units`` / ``planned_units`` / ``card_ids`` to ``row`` (the appended row's late fields)."""
    def existing(tconn: sqlite3.Connection) -> None:
        read = _snapshot(workstream, board, tconn)
        if read is None:
            raise _Settled({**res, "not_found": True, "error": f"No live Factonio workstream {workstream!r}"})
        cards, meta, inputs = read
        units = started_units(workstream_projection(workstream, cards, meta, meta.get("governing_trail"))[1], meta)
        verdict = manual_done_decision(inputs, units, time.time())
        if verdict["action"] == "already_done":
            raise _Settled({**res, "ok": True, "done": True, "already_done": True,
                            "decision_id": verdict["decision_id"]})
        if verdict["action"] != "write":
            raise _Settled({**res, "refused": True, "error": verdict["error"],
                            "live_card_ids": verdict["live_card_ids"], "open_unit_keys": verdict["open_unit_keys"]})
        row["repo_slug"] = str(meta.get("repo") or "")
        row["evidence"].update(units=units, planned_units=meta.get("planned_units"), card_ids=verdict["card_ids"])
    return existing


def mark_workstream_done(workstream: Any, *, why: Any = None, actor: str = "cli", idempotency_key: Any = None,
                         board: Optional[str] = None) -> dict[str, Any]:
    """Mark ``workstream`` Done: ``{ok, done, already_done, refused, not_found, db_error, workstream, decision_id,
    live_card_ids, open_unit_keys, error}``.

    Inside the one write transaction it reads the workstream once and applies `manual_done_decision`: a live card,
    an open unit or a closure the rule would not grant refuses; an already closed workstream is ``already_done``
    (with its Done row's id while one is in force); otherwise one ``close_workstream`` row (phase ``merge``, result
    ``done``, evidence ``{actor, why, units, planned_units, card_ids}``) is appended. A committed ``idempotency_key``
    replays its stored outcome. Unknown workstream: ``not_found``; an unreadable store: ``db_error``. Every outcome
    but ``done`` writes nothing."""
    res = _result(workstream)
    try:
        clean, clean_why = validate_workstream_slug(workstream), _clean_why(why)
        if actor not in DONE_ACTORS:
            raise ValueError(f"actor must be one of {', '.join(DONE_ACTORS)}")
    except ValueError as exc:
        return {**res, "error": str(exc)}
    res["workstream"] = clean
    request = {"actor": actor, "why": clean_why}
    row: dict[str, Any] = {"evidence": dict(request)}
    try:
        stored, _ = log_decision_once(
            "close_workstream", existing=_decide(res, clean, board, row), late=lambda: row, request_evidence=request,
            workstream=clean, phase="merge", actor=actor, why=clean_why or f"Workstream {clean} marked Done",
            result="done", idempotency_key=idempotency_key,
        )
    except _Settled as settled:
        return settled.result
    except IdempotencyConflictError as exc:
        return {**res, "refused": True, "error": str(exc)}
    except ValueError as exc:
        return {**res, "error": str(exc)}
    except (sqlite3.Error, OSError):
        return {**res, "db_error": True, "error": "a Factonio store is unreadable or unwritable; nothing was recorded"}
    return {**res, "ok": True, "done": True, "decision_id": stored["id"]}
