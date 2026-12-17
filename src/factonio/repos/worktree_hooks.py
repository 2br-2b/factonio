"""Card-exit implicit worktree housekeeping (Domain Operations layer thin adapter).

`kanban_task_completed` and `on_kanban_worker_exited` for a card assigned to the ``factonio`` profile prune dead
owned worktree registrations in every registered Repository checkout and, for a terminal (``done`` / ``archived``)
Build card, release its ``<checkout>/.worktrees/t_<hex>`` workspace through the fail-closed engine in
`repos.worktrees` (`housekeep_card_exit`). Inside the card's own worker process (``HERMES_KANBAN_TASK`` is the card)
the workspace removal is deferred to a one-shot `atexit` handler: Hermes clears ``worker_pid`` on completion, so it
never emits `on_kanban_worker_exited` for a self-completed card. Hooks read `kanban.db` read-only, make no network
calls, write no trail rows, log one line to ``factonio.worktree_hooks`` and swallow every exception so a hook can
never break a Kanban transition.
"""

from __future__ import annotations

import atexit
import logging
import os
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping, Optional

from ..config.config import list_repos
from ..foundation.store_kanban import current_board, open_kanban_ro, resolve_kanban_db_path, select_list, table_columns
from ..foundation.vocabulary import WORKER_PROFILE
from ..verification.panel import classify_phase
from .forge import entry_checkout
from .worktree_ownership import WorktreeCleanup, empty_cleanup, prune_owned_worktree_metadata
from .worktrees import housekeep_card_exit  # bound to `worktrees._release_holder`

logger = logging.getLogger("factonio.worktree_hooks")

TERMINAL_STATUSES = frozenset({"done", "archived"})
_TASK_COLUMNS = ("id", "title", "status", "assignee", "skills", "workspace_path")
_DEFERRED: set[tuple[str, str, str]] = set()  # (task id, board, pinned db) whose `atexit` release is registered


def _resolve_hook_board(board: Any) -> tuple[Optional[str], Optional[Path]]:
    """``(board, pinned kanban.db)`` for a hook payload. Hermes fires hooks with ``board=get_current_board()``, and
    outside a worker that explicit slug outranks a ``HERMES_KANBAN_DB`` / ``HERMES_KANBAN_WORKSPACES_ROOT`` pin in
    Hermes's resolvers; the current board *is* the pinned one, so it resolves to ``(None, pin)``."""
    slug = board if isinstance(board, str) and board else None
    pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pinned and (slug is None or slug == current_board()):
        return None, Path(pinned).expanduser()
    return slug, None


def _load_task(task_id: str, board: Optional[str], db_path: Optional[Path]) -> Optional[dict[str, Any]]:
    """The card row, read-only; ``None`` when missing or the board is unreadable."""
    conn = open_kanban_ro(db_path or resolve_kanban_db_path(board))
    if conn is None:
        return None
    with closing(conn):
        cols = select_list(_TASK_COLUMNS, table_columns(conn, "tasks"))
        row = conn.execute(f"SELECT {cols} FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row is not None else None


def _releasable(task: dict[str, Any]) -> bool:
    return task.get("status") in TERMINAL_STATUSES and classify_phase(task) == "build"


def _registered_checkouts() -> list[Path]:
    """Each distinct registered Repository checkout (resolved), in registry order."""
    seen: dict[Path, None] = {}
    for entry in list_repos().values():
        checkout = entry_checkout(entry)
        if checkout is not None:
            seen.setdefault(checkout.resolve(), None)
    return list(seen)


def _prune_registered(board: Optional[str], db_path: Optional[Path], out: WorktreeCleanup) -> None:
    try:
        checkouts = _registered_checkouts()
    except Exception as exc:  # an unreadable registry skips the prune, never the card exit
        out["errors"].append({"worktree": None, "branch": None, "error": f"registry: {type(exc).__name__}"})
        return
    for checkout in checkouts:
        prune_owned_worktree_metadata(checkout, board=board, kanban_db_path=db_path, out=out)


def _log_summary(event: str, task_id: str, note: str, out: WorktreeCleanup) -> None:
    logger.info("factonio worktree housekeeping %s %s%s: removed=%d pruned_metadata=%d held=%d errors=%d", event,
                task_id, note, len(out["removed"]), len(out["pruned_metadata"]), len(out["held"]),
                len(out["errors"]))


def _leave_workspace(workspace: Any) -> None:
    """chdir to the workspace's main checkout (else ``/``) when the process sits in or below ``workspace`` or in an
    already deleted directory, so the release never deletes the live process's working directory."""
    if not isinstance(workspace, str) or not workspace:
        return
    real = Path(os.path.realpath(workspace))
    try:
        cwd: Optional[Path] = Path(os.path.realpath(os.getcwd()))
    except OSError:  # the cwd is already gone
        cwd = None
    if cwd is not None and not cwd.is_relative_to(real):
        return
    checkout = real.parent.parent  # <checkout>/.worktrees/t_<hex>
    os.chdir(checkout if checkout.is_dir() else "/")


def _deferred_release(task_id: str, board: Optional[str], db_path: Optional[Path]) -> None:
    """`atexit` in the card's own worker: re-read the card and release its workspace once the process is exiting."""
    try:
        task = _load_task(task_id, board, db_path)
        if task is None or task.get("assignee") != WORKER_PROFILE or not _releasable(task):
            return
        _leave_workspace(task.get("workspace_path"))
        _log_summary("worker exit", task_id, "", housekeep_card_exit(task, board=board, kanban_db_path=db_path))
    except Exception as exc:  # an exiting worker never fails on housekeeping
        logger.warning("factonio worktree housekeeping worker exit skipped: %s", type(exc).__name__)


def _defer(task_id: str, board: Optional[str], db_path: Optional[Path]) -> None:
    key = (task_id, board or "", str(db_path or ""))
    if key not in _DEFERRED:
        _DEFERRED.add(key)
        atexit.register(_deferred_release, task_id, board, db_path)


def _housekeep(event: str, kwargs: Mapping[str, Any]) -> Optional[WorktreeCleanup]:
    task_id = kwargs.get("task_id")
    if not isinstance(task_id, str) or not task_id or kwargs.get("assignee") != WORKER_PROFILE:
        return None
    board, db_path = _resolve_hook_board(kwargs.get("board"))
    task = _load_task(task_id, board, db_path)
    if task is None or task.get("assignee") != WORKER_PROFILE:
        return None  # unknown or foreign card: fail closed
    release = _releasable(task)
    deferred = release and os.environ.get("HERMES_KANBAN_TASK") == task_id
    if deferred:
        _defer(task_id, board, db_path)
    out = housekeep_card_exit(task, board=board, kanban_db_path=db_path) if release and not deferred \
        else empty_cleanup()
    _prune_registered(board, db_path, out)
    _log_summary(event, task_id, " (workspace deferred to worker exit)" if deferred else "", out)
    return out


def _guarded(event: str, kwargs: Mapping[str, Any]) -> Optional[WorktreeCleanup]:
    try:
        return _housekeep(event, kwargs)
    except Exception as exc:  # a hook never breaks a Kanban transition
        logger.warning("factonio worktree housekeeping %s skipped: %s", event, type(exc).__name__)
        return None


def on_task_completed(**kwargs: Any) -> Optional[WorktreeCleanup]:
    """`kanban_task_completed`: card-exit housekeeping (workspace removal deferred inside the card's own worker)."""
    return _guarded("kanban_task_completed", kwargs)


def on_worker_exited(**kwargs: Any) -> Optional[WorktreeCleanup]:
    """`on_kanban_worker_exited`: card-exit housekeeping in the dispatcher after a crashed / reclaimed worker."""
    return _guarded("on_kanban_worker_exited", kwargs)
