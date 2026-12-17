"""Owner action: pause one Workstream (`hermes factonio pause`), and what pause and resume share.

Pause runs only when the owner asks; nothing finishes, retries or repairs it in the background. It reads its
evidence, links every queued Card under one hold Card on its board, then records its row on the existing Trail, which
closes the Card creation gate: a Card the dispatcher starts before its link is reported running, and any failure
before the row commits gets the hold undone. Resume is `orchestrator.pause_resume`. A ``state_unknown`` refusal
before anything changed is raised (`StateUnknown`): the CLI entry point renders it for every command.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping, Optional

from ..foundation.store_kanban import CardStateUnknown, WorkstreamOnOtherBoard, board_file, open_board, owner_action
from ..foundation.vocabulary import PAUSE_WORKSTREAM_DECISION, StateUnknown
from ..trail import new_decision_id
from ..trail.pause import require_writable
from ..trail.store import store_errors
from .pause import (
    board_errors,
    board_lock,
    claimed_board,
    ensure_hold,
    forge_rows,
    held_ids,
    hold_cards,
    on_pause_board,
    read_state,
    row_board,
    running_cards,
    undo_first_hold,
    unheld_cards,
    work_cards,
    workstream_tasks,
)
from .pause_owner import (decision_why, pending_on_board, preflight, record_pause_once, refused, repo_slug,
                          unknown_workstream)

# --- pause -----------------------------------------------------------------------------------------------------------

def pause_workstream(workstream: Any, *, why: Any = None, actor: str = "cli", board: Optional[str] = None
                     ) -> dict[str, Any]:
    """Pause one Workstream at its next transition (owner-only, idempotent): hold every queued Card under one hold
    Card, then record ``pause_workstream``. Running Cards finish; Factonio creates no Card for it. On a paused
    Workstream it records nothing and holds every queued Card not yet held. Returns ``{ok, workstream, paused,
    already_paused, decision_id, running, held, pending_decisions, forge_operations}``, ``running`` and ``held`` read
    from the board after the hold; raises `StateUnknown` when the board or the Decision Trail cannot be read or
    written, with the hold undone (or named, when undoing it failed too). A Workstream that lives on another board is
    refused (``blocked_by: other_board``), naming both boards."""
    refusal, clean_why = preflight(workstream, why, "pause")
    if refusal is not None:
        return refusal
    with board_errors(workstream), board_lock(board), open_board(board) as conn:
        require_writable(workstream)  # every branch, before any read: a Trail that takes no write is unknown
        return _locked_pause(conn, workstream, clean_why, actor)


def _pause_evidence(workstream: str, board: Optional[str], active_pause: Optional[str], *, strict: bool = True
                    ) -> tuple[dict[str, Any], str]:
    """``(what the pause reports, the Workstream's repository)`` from the Decision Trail and ``board`` (the real path
    of the board that holds the pause, where its pending decisions are counted), read before the hold so its failure
    changes nothing: any piece that cannot be read is `StateUnknown` (a count that cannot be read is ``None``
    unless ``strict``)."""
    with store_errors(workstream):
        forge = forge_rows(workstream, active_pause)
        repo = repo_slug(workstream)
    return {"workstream": workstream, "board": board, "forge_operations": forge,
            "pending_decisions": pending_on_board(workstream, board, strict=strict)}, repo


def _held_now(conn: sqlite3.Connection, workstream: str, refused: Mapping[str, str]) -> dict[str, Any]:
    """The board after the hold: a Card the dispatcher started before its link is ``running``, every linked one
    ``held``. A Card that is neither (``refused``: the link errors `hold_cards` met), or a board failure, is
    ``state_unknown``."""
    with board_errors(workstream):
        tasks = workstream_tasks(conn, workstream)
        held = held_ids(conn, tasks)
        report = {"running": running_cards(conn, tasks), "held": held}
    gaps = unheld_cards(held, tasks)
    if gaps:
        why = "; ".join(f"{card}: {refused.get(card, 'not linked under the hold Card')}" for card in gaps)
        raise CardStateUnknown(f"after the hold, Card {', '.join(gaps)} of the workstream is neither running, finished "
                               f"nor held ({why}); run `hermes factonio pause {workstream}` again", workstream)
    return report


def _paused_elsewhere(conn: sqlite3.Connection, workstream: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """A pause another board holds: this board holds nothing for it. Its pending decisions are counted on that board
    (``None`` when they cannot be: the pause stands either way)."""
    tasks = workstream_tasks(conn, workstream)
    evidence, _repo = _pause_evidence(workstream, row_board(row), str(row["id"]), strict=False)
    return {"ok": True, "paused": True, "already_paused": True, "decision_id": row["id"], **evidence,
            "running": running_cards(conn, tasks), "held": []}


def _locked_pause(conn: sqlite3.Connection, workstream: str, why: Optional[str], actor: str) -> dict[str, Any]:
    """`pause_workstream` under the board lock on the existing board ``conn``, which the pause entry records: its
    hold lives there only. While another board holds the pause, this one holds nothing; a Workstream that lives on
    another board is refused. Every Trail read comes before the hold, and the hold comes before the row, so a
    dispatcher tick never starts a Card that was queued when the row committed."""
    state = read_state(conn, workstream)
    row = state["decision"]
    tasks = workstream_tasks(conn, workstream)
    board = board_file(conn)
    if board is None:
        raise CardStateUnknown("the board file cannot be told", workstream)
    if state["paused"] and not on_pause_board(conn, row):
        return _paused_elsewhere(conn, workstream, row)
    if not state["paused"] and state["board"] not in (None, board):
        other = WorkstreamOnOtherBoard(workstream, str(state["board"]), board, "pausing it")
        return refused(workstream, str(other), blocked_by=other.blocked_by, paused=False, board=board,
                        workstream_board=state["board"])
    if not state["paused"] and not work_cards(tasks):
        return unknown_workstream(workstream)
    active = str(row["id"]) if state["paused"] else None
    evidence, repo = _pause_evidence(workstream, board, active)  # every Trail read before the hold changes anything
    if not state["paused"]:
        return _first_pause(conn, workstream, why, actor, new_decision_id(), evidence, repo)
    try:
        with board_errors(workstream), owner_action(workstream, str(row["id"])):
            link_errors = hold_cards(conn, workstream, str(row["id"]))
    except StateUnknown:  # a store failed: the recorded pause keeps its hold
        raise
    except Exception as exc:  # Hermes refused or crashed; the row stands, so the creation gate is closed
        return refused(workstream, f"The pause {row['id']} is recorded, so Factonio creates no Card, but holding "
                        f"the queued Cards failed ({exc}); run `hermes factonio pause {workstream}` again.",
                        paused=True, decision_id=row["id"])
    return {"ok": True, "workstream": workstream, "paused": True, "already_paused": True, "decision_id": row["id"],
            **evidence, **_held_now(conn, workstream, link_errors)}  # a gap refuses and keeps this hold


def _first_pause(conn: sqlite3.Connection, workstream: str, why: Optional[str], actor: str, decision_id: str,
                 evidence: Mapping[str, Any], repo: str) -> dict[str, Any]:
    """Hold, re-read the board and append the first pause's row, named ``decision_id``, to the existing Trail (never
    created). Every failure after the hold Card exists and before the row commits takes `undo_first_hold`."""
    hold: Optional[str] = None
    stage = "holding the queued Cards on the board kanban.db"
    try:
        with board_errors(workstream), owner_action(workstream, decision_id):
            hold = ensure_hold(conn, workstream, decision_id)
            link_errors = hold_cards(conn, workstream, decision_id)
        stage = "reading the board kanban.db after the hold"
        report = {**evidence, **_held_now(conn, workstream, link_errors)}
        stage = "recording the pause in the Decision Trail trail.db"
        row, written = record_pause_once(
            PAUSE_WORKSTREAM_DECISION, workstream=workstream, actor=actor, repo=repo,
            why=decision_why(f"Paused workstream {workstream}", why), evidence=report, result="paused", row_id=decision_id,
            claim=lambda trail: claimed_board(trail, workstream, evidence["board"]))
    except WorkstreamOnOtherBoard as other:  # a first Card on another board claimed the Workstream meanwhile
        undo_first_hold(conn, workstream, decision_id, hold, None)
        return refused(workstream, str(other), blocked_by=other.blocked_by, paused=False, board=evidence["board"],
                       workstream_board=other.recorded)
    except Exception as exc:
        undo_first_hold(conn, workstream, decision_id, hold, exc if isinstance(exc, StateUnknown)
                         else CardStateUnknown(f"{stage} failed ({exc})", workstream))
        raise  # unreachable: the undo always raises the cause
    if not written:  # a pause was recorded meanwhile: this board holds nothing for it
        undo_first_hold(conn, workstream, decision_id, hold, None)
        return _paused_elsewhere(conn, workstream, row)
    return {"ok": True, "workstream": workstream, "paused": True, "already_paused": False, "decision_id": row["id"],
            **report}


