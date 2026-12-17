"""Workstream pause / resume rows in `trail.db`: the newest one per Workstream, read-only.

`latest_pause_rows` reads, in one chunked query, each Workstream's newest ``pause_workstream`` /
``resume_workstream`` row; `verification.pause.pause_state` decides what it means. `latest_on` reads the same on a
caller's connection (the owner writers check it inside their append transaction). `pause_row` adds whether the
Workstream has any Trail row at all; `histories_on` reads both for a whole `/v2` list page in one chunked query
(`rows_by_id_on`: the pauses its resumes name outside it).
`require_writable` proves the store takes a write now, appending nothing. None ever creates `trail.db`: a missing,
unreadable, read-only, locked or corrupt one raises `TrailUnavailable` (``state_unknown``), so every caller fails
closed.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, TypeVar

from ..foundation.vocabulary import ORIGIN_DECISIONS, WORKSTREAM_PAUSE_DECISIONS
from ..config.config import StoreProblem
from .store import (
    query_trail_ro,
    read_trail_snapshot,
    resolve_db_path,
    row_to_dict,
    store_errors,
    trail_health,
    workstream_column,
)

_LATEST_SQL = "SELECT * FROM decisions WHERE decision IN ({decisions}) AND {ws} IN ({names}) ORDER BY ts DESC, rowid DESC"
_CHUNK = 400  # well under SQLite's bound-variable limit
T = TypeVar("T")


def _require_store(path: Path, *, write_probe: bool = False) -> None:
    """Inside `store_errors`: a `trail.db` that `trail_health` finds missing or unusable raises (never created)."""
    problem = trail_health(path, write_probe=write_probe)
    if problem == "missing":
        raise FileNotFoundError(f"no such file: {path.name}")
    if problem is not None:
        raise StoreProblem(path.name, problem)


def _decision_params() -> tuple[str, list[str]]:
    return ", ".join("?" for _ in WORKSTREAM_PAUSE_DECISIONS), list(WORKSTREAM_PAUSE_DECISIONS)


def latest_on(conn: sqlite3.Connection, names: list[str]) -> dict[str, dict[str, Any]]:
    """`latest_pause_rows` on an open ``conn`` holding a ``decisions`` table."""
    marks, params = _decision_params()
    col = workstream_column(conn, "decisions")
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(names), _CHUNK):
        chunk = names[start:start + _CHUNK]
        sql = _LATEST_SQL.format(decisions=marks, ws=col, names=", ".join("?" for _ in chunk))
        for row in conn.execute(sql, [*params, *chunk]).fetchall():
            item = row_to_dict(row)
            out.setdefault(str(item["workstream"]), item)
    return out


def latest_pause_rows(workstreams: Iterable[Any], *, db_path: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """``{workstream: newest pause / resume row}`` (rows shaped like `query_decisions`, without supersession); a
    Workstream never paused is absent."""
    names = sorted({w for w in workstreams if isinstance(w, str) and w})
    if not names:
        return {}
    path = resolve_db_path(db_path)
    with store_errors():
        _require_store(path)
        with closing(query_trail_ro(path)) as own, read_trail_snapshot(own):
            return latest_on(own, names)


_HISTORY_SQL = ("SELECT * FROM decisions WHERE {ws} IN ({names}) AND (decision IN ({decisions}) OR rowid IN "
                "(SELECT MIN(rowid) FROM decisions WHERE {ws} IN ({names}) GROUP BY {ws})) ORDER BY ts DESC, rowid DESC")


def histories_on(conn: sqlite3.Connection, names: list[str]) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """``({workstream: its pause / resume rows, newest first}, the Workstreams with any Trail row)`` of ``names``
    on an open ``conn`` holding a ``decisions`` table, in one chunked query: `pause_row` for a whole list page."""
    marks, params = _decision_params()
    col = workstream_column(conn, "decisions")
    rows: dict[str, list[dict[str, Any]]] = {}
    known: set[str] = set()
    for start in range(0, len(names), _CHUNK):
        chunk = names[start:start + _CHUNK]
        holes = ", ".join("?" for _ in chunk)
        for row in conn.execute(_HISTORY_SQL.format(ws=col, names=holes, decisions=marks), [*chunk, *params, *chunk]):
            item = row_to_dict(row)
            known.add(str(item["workstream"]))
            if item["decision"] in params:
                rows.setdefault(str(item["workstream"]), []).append(item)
    return rows, known


def rows_by_id_on(conn: sqlite3.Connection, ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """`decision_row` of each of ``ids`` on an open ``conn``, in one chunked query (an absent id is left out)."""
    wanted, out = sorted(set(ids)), dict[str, dict[str, Any]]()
    for start in range(0, len(wanted), _CHUNK):
        chunk = wanted[start:start + _CHUNK]
        for row in conn.execute(f"SELECT * FROM decisions WHERE id IN ({', '.join('?' for _ in chunk)})", chunk):
            item = row_to_dict(row)
            out[str(item["id"])] = item
    return out


def pause_row(workstream: str, *, db_path: Optional[Path] = None
              ) -> tuple[Optional[dict[str, Any]], bool, Optional[str], bool]:
    """``(newest pause / resume row or None, whether the Trail has any row of workstream, the board its newest origin
    row (`ORIGIN_DECISIONS`) recorded or None, whether it has an origin row at all)`` from one snapshot."""
    path = resolve_db_path(db_path)
    with store_errors(workstream):
        _require_store(path)
        with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
            col = workstream_column(conn, "decisions")
            known = conn.execute(f"SELECT 1 FROM decisions WHERE {col} = ? LIMIT 1", (workstream,)).fetchone()
            board, has_origin = origin_board_on(conn, workstream)
            return latest_on(conn, [workstream]).get(workstream), known is not None, board, has_origin


def origin_board_on(conn: sqlite3.Connection, workstream: str) -> tuple[Optional[str], bool]:
    """``(the board the Workstream's newest origin row recorded or None, whether it has an origin row)`` on ``conn``."""
    origin = origin_on(conn, workstream)
    evidence = row_to_dict(origin).get("evidence") if origin is not None else None
    board = evidence.get("board") if isinstance(evidence, dict) else None
    return board if isinstance(board, str) and board else None, origin is not None


def origin_on(conn: sqlite3.Connection, workstream: str) -> Optional[sqlite3.Row]:
    """The Workstream's newest origin row (its start entry, or the board its first Card recorded) on ``conn``."""
    col = workstream_column(conn, "decisions")
    return conn.execute(f"SELECT * FROM decisions WHERE decision IN (?, ?) AND {col} = ? ORDER BY ts DESC, rowid DESC "
                        "LIMIT 1", (*ORIGIN_DECISIONS, workstream)).fetchone()


def decision_row(decision_id: str, workstream: str, *, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """One row by id (shaped like `latest_on`'s), ``None`` when absent; read-only, never creates the store."""
    path = resolve_db_path(db_path)
    with store_errors(workstream):
        _require_store(path)
        with closing(query_trail_ro(path)) as conn:
            row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            return row_to_dict(row) if row is not None else None


def read_known(workstream: str, read: Callable[[sqlite3.Connection], T], *, db_path: Optional[Path] = None) -> T:
    """``read`` over one read-only snapshot of a healthy `trail.db` (never created); a Trail that cannot be read, or
    a read that fails, raises `TrailUnavailable` instead of reading as nothing."""
    path = resolve_db_path(db_path)
    with store_errors(workstream):
        _require_store(path)
        with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
            return read(conn)


def require_writable(workstream: Optional[str] = None, *, db_path: Optional[Path] = None) -> None:
    """`TrailUnavailable` unless `trail.db` passes `trail_health`: it exists with the complete current schema, is
    readable and writable and takes a write lock within the busy timeout (rolled back; never creates the store)."""
    with store_errors(workstream):
        _require_store(resolve_db_path(db_path), write_probe=True)
