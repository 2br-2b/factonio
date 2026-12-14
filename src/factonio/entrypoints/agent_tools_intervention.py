"""Producer side of owner interventions: the worker tool ``factonio_request_intervention`` and the ``pre_tool_call``
handoff check on ``kanban_block``. Thin shell: every rule (validation, run binding, when to refuse, the refusal text)
lives in `projections.interventions`; this module only reads the worker env, ``kanban.db`` (under a write lock it
never writes through, see `_locked_window`) and ``trail.db`` and appends the reserved ``intervention_request`` Trail
row.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import closing, contextmanager
from typing import Any, Iterator, Optional

from ..foundation.store_kanban import open_kanban_ro, resolve_kanban_db_path, task_workstream
from ..projections import interventions as iv
from ..trail import query_decisions_by_name
from ..trail.decisions import log_decision_superseding
from ..verification.panel_parts.stamps import classify_phase, parse_json_list
from .agent_tools_common import ToolSpec

logger = logging.getLogger("factonio.agent_tools")

REQUEST_TOOL = "factonio_request_intervention"
HANDOFF_TOOL = "kanban_block"
_TRAIL_PHASES = {"define": "define", "design": "design", "build": "build", "verify-code": "verify",
                 "verify-behavior": "verify"}

# Per process (one worker run): Cards whose tool call the role-drift guard refused, and the handoff refusals so far.
_STATE_LOCK = threading.Lock()
_HANDOFF_LOCK = threading.Lock()
_DRIFT_REFUSED: set[str] = set()
_HANDOFF_REFUSALS: dict[str, int] = {}


def note_drift_refusal(card_id: str) -> None:
    """Record that the role-drift guard refused a call of ``card_id`` in this process (the handoff check then never
    refuses its ``kanban_block``: the guard's own instruction tells the worker to block)."""
    with _STATE_LOCK:
        _DRIFT_REFUSED.add(card_id)


def _env_card() -> str:
    return (os.environ.get("HERMES_KANBAN_TASK") or "").strip()


def _env_run() -> Optional[int]:
    return iv.parse_run_id(os.environ.get("HERMES_KANBAN_RUN_ID"))


_CARD_SQL = "SELECT id, title, status, skills, tenant AS workstream, current_run_id FROM tasks WHERE id = ?"


def _card_row(card_id: str) -> Optional[dict[str, Any]]:
    """The worker's Card row (read-only), ``None`` when the store or the row is absent."""
    conn = open_kanban_ro(resolve_kanban_db_path(), strict=True)
    if conn is None:
        return None
    with closing(conn):
        row = conn.execute(_CARD_SQL, (card_id,)).fetchone()
    return dict(row) if row is not None else None


def _card_facts(conn: Any, card_id: str) -> Optional[tuple[dict[str, Any], Optional[dict[str, Any]], Optional[int]]]:
    """The Card row, its newest block event and its newest run id, read on ``conn``."""
    row = conn.execute(_CARD_SQL, (card_id,)).fetchone()
    if row is None:
        return None
    event = conn.execute("SELECT kind, run_id, payload FROM task_events WHERE task_id = ? AND kind IN "
                         "('blocked', 'block_loop_detected') ORDER BY id DESC LIMIT 1", (card_id,)).fetchone()
    latest = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ?", (card_id,)).fetchone()[0]
    block = None
    if event is not None:
        try:
            payload = json.loads(event["payload"] or "null")
        except ValueError:
            payload = None
        block = {"kind": event["kind"], "run_id": event["run_id"], "payload": payload}
    return dict(row), block, latest


def _request_rows() -> list[dict[str, Any]]:
    # shortcut: reads every active request row (one indexed name lookup, no LIMIT window); filter by card id in SQL
    # if request rows ever number in the tens of thousands.
    return query_decisions_by_name(iv.REQUEST_DECISION, include_superseded=False)


# --- the worker tool ------------------------------------------------------------------------------------------


def _env_binding() -> tuple[str, int]:
    card_id, run_id = _env_card(), _env_run()
    if not card_id or run_id is None:
        raise PermissionError(f"{REQUEST_TOOL} runs only in a Kanban worker run (HERMES_KANBAN_TASK and "
                              "HERMES_KANBAN_RUN_ID); nothing was written.")
    return card_id, run_id


@contextmanager
def _locked_window(card_id: str, run_id: int) -> Iterator[tuple[dict[str, Any], str]]:
    """The Card row and request window (`interventions.request_window`), held authoritative until the block exits.

    Reads the Card under a ``kanban.db`` write lock (Hermes ``write_txn``, no Kanban write), kept until the caller's
    Trail append commits, so an unblock, claim or close of the Card waits for it instead of slipping in between.
    Lock order is always ``kanban.db`` then ``trail.db``. ``PermissionError``, before any open, when the board file
    is missing, and outside the Card's current worker run or its own ``needs_input`` block."""
    from hermes_cli.kanban_db_connect import connect_closing, write_txn

    path = resolve_kanban_db_path()
    if not path.is_file():  # Hermes's connect would create and initialize a missing board
        raise PermissionError(f"{REQUEST_TOOL}: no Kanban board at {path}; nothing was written.")
    with connect_closing(db_path=path) as conn, write_txn(conn):
        facts = _card_facts(conn, card_id)
        window = iv.request_window(facts[0], facts[1], facts[2], run_id) if facts is not None else None
        if facts is None or window is None:
            raise PermissionError(f"{REQUEST_TOOL}: Card {card_id} is not running in run {run_id} (nor blocked by "
                                  "that run's own needs_input block); nothing was written.")
        yield facts[0], window


def tool_request_intervention(args: dict[str, Any], **_: Any) -> dict[str, Any]:
    """Validate one owner request and append it as the Card's ``intervention_request`` for the current run. A second
    request of the same run supersedes the first, also after that run's own ``needs_input`` block (a correction).
    Invalid input returns ``{ok: false, errors}`` and writes nothing."""
    card_id, run_id = _env_binding()
    request, errors = iv.request_from_args(args, run_id)
    if request is None:
        return {"ok": False, "errors": errors, "written": False}
    previous: list[Optional[str]] = [None]
    with _locked_window(card_id, run_id) as (row, window):

        def chain(rows: list[dict[str, Any]]) -> Optional[str]:
            previous[0] = iv.current_request_id(rows, card_id, run_id)
            if previous[0] is None and window == "blocked":
                raise PermissionError(f"{REQUEST_TOOL}: run {run_id} of Card {card_id} recorded no request to "
                                      "correct before its block; nothing was written.")
            return previous[0]

        written = log_decision_superseding(
            iv.REQUEST_DECISION, chain=chain, phase=_TRAIL_PHASES.get(classify_phase(row)), actor="worker",
            card_id=card_id, workstream=task_workstream(row) or None, why=request["headline"], result="recorded",
            evidence=request)
    return {"ok": True, "request_id": written["id"], "card_id": card_id, "run_id": run_id, "kind": request["kind"],
            "supersedes_id": previous[0], "next": (
                "Call kanban_block with kind \"needs_input\"; the owner sees this request, not only the reason."
                if window == "running" else "The owner now sees this corrected request; the Card stays blocked.")}


REQUEST_INTERVENTION_TOOL = ToolSpec(
    name=REQUEST_TOOL,
    description=(
        "Worker only: record what the owner must decide (or the blocker only the owner can clear) before calling "
        "kanban_block with kind needs_input. Validated and bound to this Card's current run; invalid input returns "
        "{ok: false, errors} naming each field and writes nothing. Every string is one line. kind \"decision\": 2..6 "
        "options and a recommendation; kind \"blocker\": neither. A second call in the same run replaces the first, also "
        "after this run's own needs_input block."),
    parameters={
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["decision", "blocker"]},
            "headline": {"type": "string", "description": "The question or blocker in plain language (1..300)."},
            "why": {"type": "string", "description": "Why it matters and what waits on it (1..600)."},
            "options": {"type": "array", "description": "decision: 2..6 {id (lowercase slug), label, consequence}.",
                        "items": {"type": "object", "properties": {
                            "id": {"type": "string"}, "label": {"type": "string"},
                            "consequence": {"type": "string"}}}},
            "recommendation": {"type": "object", "description": "decision: {option_id, why}.",
                               "properties": {"option_id": {"type": "string"}, "why": {"type": "string"}}},
            "attempts": {"type": "array", "description": "0..8 {what, result}: what you already tried.",
                         "items": {"type": "object", "properties": {
                             "what": {"type": "string"}, "result": {"type": "string"}}}},
            "evidence": {"type": "array", "description": "0..8 {label, detail} supporting facts.",
                         "items": {"type": "object", "properties": {
                             "label": {"type": "string"}, "detail": {"type": "string"}}}},
        },
        "required": ["kind", "headline", "why"],
    },
    handler=tool_request_intervention,
)


# --- the kanban_block handoff check -----------------------------------------------------------------------------


def _has_request(card_id: str, run_id: int) -> tuple[bool, bool]:
    """``(factonio card, request recorded for this run)``; raises when a store cannot be read."""
    row = _card_row(card_id)
    if row is None:
        return False, False
    factonio = iv.factonio_card(parse_json_list(row.get("skills")))
    rows = _request_rows() if factonio else []
    return factonio, iv.current_request_id(rows, card_id, run_id) is not None


def _handoff_due(card_id: str, run_id: Optional[int], kind: Any) -> Optional[int]:
    """The refusals so far when a check is due (`interventions.handoff_check_due`), else ``None``."""
    with _STATE_LOCK:
        drift_refused, refusals = card_id in _DRIFT_REFUSED, _HANDOFF_REFUSALS.get(card_id, 0)
    due = iv.handoff_check_due(kind, run_id, drift_refused=drift_refused, refusals=refusals)
    return refusals if due else None


def handoff_directive(tool_name: str, args: Any) -> Optional[dict[str, Any]]:
    """``pre_tool_call`` directive for a worker's ``kanban_block``: refuse a ``needs_input`` block whose run recorded
    no request (`interventions.decide_block_handoff`), at most `interventions.HANDOFF_MAX_REFUSALS` times per process
    even for overlapping calls. Never refuses after a role-drift refusal, without a run id, or when the check itself
    fails; an exempt call returns before any lock or store read."""
    card_id = _env_card()
    if tool_name != HANDOFF_TOOL or not card_id:
        return None
    run_id = _env_run()
    kind = args.get("kind") if isinstance(args, dict) else None
    if run_id is None or _handoff_due(card_id, run_id, kind) is None:
        return None
    with _HANDOFF_LOCK:  # one due check at a time: the count read, the store reads and the increment are one step
        refusals = _handoff_due(card_id, run_id, kind)
        if refusals is None:
            return None
        try:
            factonio, has_request = _has_request(card_id, run_id)
        except Exception:  # the check is advisory: a failed read must never strand a worker that needs to block
            logger.warning("kanban_block handoff check failed for %s; the block proceeds", card_id, exc_info=True)
            return None
        message = iv.decide_block_handoff(due=True, factonio=factonio, has_request=has_request, refusals=refusals)
        if message is None:
            return None
        with _STATE_LOCK:
            _HANDOFF_REFUSALS[card_id] = refusals + 1
    return {"action": "block", "message": message}
