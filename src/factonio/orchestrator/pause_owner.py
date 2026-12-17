"""What the owner's pause and resume share (`orchestrator.pause_actions`, `orchestrator.pause_resume`): the
owner-only preflight, the recorded reason, the Workstream's repository, the one pause / resume row writer and the
board-scoped pending-decision count."""

from __future__ import annotations

import contextlib
import os
import sqlite3
from typing import Any, Callable, Mapping, Optional

from ..config.config import in_worker_context
from ..foundation.store_kanban import CardStateUnknown, resolve_kanban_db_path
from ..foundation.validators import validate_workstream_slug
from ..foundation.vocabulary import WORKSTREAM_PAUSE_DECISIONS, scrub_loosening_hints
from ..trail import log_decision_once
from ..trail.decisions import workstream_repos_on_conn
from ..trail.pause import latest_on, read_known
from .common import facade

WHY_MAX_CHARS = 4000
OWNER_ONLY = ("`hermes factonio {action}` is owner-only: run it outside the factonio worker profile and outside any "
              "Kanban worker run (HERMES_KANBAN_TASK).")


def pending_decisions(workstream: str, board: Optional[str]) -> int:
    """The Workstream's needs-you count from the served read model, read on ``board`` (the board the Workstream
    lives on, which the action runs on). A count that cannot be read raises `CardStateUnknown` naming this read and
    its error, never a fallback: pause evidence and resume decide work from it."""
    from hermes_cli.kanban_db import scoped_current_board

    try:
        with scoped_current_board(board) if board else contextlib.nullcontext():
            return int(facade().needs_you_total(workstream))
    except Exception as exc:
        raise CardStateUnknown(f"the pending decisions cannot be read ({exc})", workstream) from None


def reported_pending(workstream: str, board: Optional[str]) -> Optional[int]:
    """`pending_decisions` for a result that decides nothing: read now, ``None`` when unknown (never an earlier
    count)."""
    try:
        return pending_decisions(workstream, board)
    except CardStateUnknown:
        return None


def _board_slug(db_path: str) -> Optional[str]:
    """The slug of the Hermes board whose `kanban.db` is ``db_path`` (a real path, as pause entries record it),
    ``None`` when no board resolves to it."""
    from hermes_cli.kanban_db import kanban_db_path
    from hermes_cli.kanban_db_boards import list_boards

    slugs = (str(meta.get("slug") or "") for meta in list_boards())
    return next((s for s in slugs if s and os.path.realpath(kanban_db_path(board=s)) == db_path), None)


def pending_on_board(workstream: str, db_path: Optional[str], *, strict: bool = False) -> Optional[int]:
    """`pending_decisions` on the board whose `kanban.db` is ``db_path`` (the board a pause entry recorded, where its
    held Cards are read), whichever board the caller runs on; a board no slug resolves to is an unknown count. An
    unknown count raises `CardStateUnknown` if ``strict`` (pause evidence), else it is ``None`` (only shown, never
    decided on: status and the pause summary)."""
    try:
        here = db_path is None or db_path == os.path.realpath(resolve_kanban_db_path(None))
        slug = None if here else _board_slug(str(db_path))
        if not here and slug is None:
            raise LookupError(f"no board resolves to {db_path}")
        return pending_decisions(workstream, slug)
    except Exception as exc:
        if not strict:
            return None
        if isinstance(exc, CardStateUnknown):
            raise
        raise CardStateUnknown(f"the pending decisions cannot be read ({exc})", workstream) from None


def refused(workstream: Any, error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "workstream": workstream if isinstance(workstream, str) else None, "error": error, **extra}


def _clean_why(why: Any) -> Optional[str]:
    if why is None:
        return None
    if not isinstance(why, str) or "\x00" in why or len(why) > WHY_MAX_CHARS:
        raise ValueError(f"why must be a string of at most {WHY_MAX_CHARS} characters without NUL")
    return why.strip() or None


def preflight(workstream: Any, why: Any, action: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """``(refusal, clean why)``: refused inside a worker, for an invalid Workstream name or an invalid ``why``."""
    if in_worker_context():
        return refused(workstream, OWNER_ONLY.format(action=action)), None
    try:
        validate_workstream_slug(workstream)
        return None, _clean_why(why)
    except ValueError as exc:
        return refused(workstream, str(exc)), None


def decision_why(default: str, why: Optional[str]) -> str:
    return scrub_loosening_hints(f"{default}: {why}" if why else default, default)[:WHY_MAX_CHARS]


def repo_slug(workstream: str) -> str:
    """The Workstream's repository from its start entry (``""`` when none); `TrailUnavailable` when unreadable."""
    return read_known(workstream, lambda conn: workstream_repos_on_conn(conn, [workstream]).get(workstream, ""))


def record_pause_once(decision: str, *, workstream: str, actor: str, why: str, evidence: Mapping[str, Any],
                      result: str, repo: str, row_id: Optional[str] = None,
                      idempotency_key: Optional[str] = None,
                      claim: Optional[Callable[[sqlite3.Connection], Any]] = None
                      ) -> tuple[dict[str, Any], bool]:
    """Append one ``decision`` row unless the Workstream's newest pause / resume row already is one, checked inside
    the append's own ``BEGIN IMMEDIATE`` transaction: ``(row, written)``; an existing row is returned unchanged. A
    written row gets ``row_id`` and ``idempotency_key`` when given. A ``claim`` (a first pause's board,
    `orchestrator.pause.claimed_board`) runs first in the same transaction; what it raises appends nothing. The row goes only to an existing `trail.db` (only
    Workstream start creates it); a missing one, or any other Trail store error, is `TrailUnavailable` (``state_unknown``)."""
    if decision not in WORKSTREAM_PAUSE_DECISIONS:
        raise ValueError(f"decision must be one of {', '.join(WORKSTREAM_PAUSE_DECISIONS)}")

    def existing(conn: sqlite3.Connection) -> Optional[str]:
        if claim is not None:
            claim(conn)
        latest = latest_on(conn, [workstream]).get(workstream)
        return str(latest["id"]) if latest is not None and latest["decision"] == decision else None

    row, status = log_decision_once(
        decision, existing=existing, workstream=workstream, repo_slug=repo, phase="gate",
        actor=actor, why=why, evidence=dict(evidence), result=result, row_id=row_id, idempotency_key=idempotency_key)
    return row, status == "written"
