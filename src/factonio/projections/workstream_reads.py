"""Thin `mode=ro` reads of the `/v2` workstream projection (`workstreams._project_batch`), each one batched query on
the request's lent connection inside its read snapshot: every card's board order and kanban runs and each
workstream's ``start_workstream`` reason.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional, Sequence

from .. import trail
from ..foundation.store_kanban import KANBAN_WORKSTREAM_COLUMN, chunked_in_query, table_columns
from ..foundation.validators import FULL_SHA_RE

_RUN_FIELDS = ("started_at", "ended_at", "outcome", "error", "metadata", "head_sha")


def load_runs(conn: sqlite3.Connection, names: Sequence[str]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """``(runs, seq)``: each card's runs oldest first (times, outcome, the full head its metadata recorded and only the
    budget evidence `run_spends_retry` reads: the error of a crashed or reclaimed run, a crashed run's metadata) and
    its board insertion order (``tasks`` rowid: the same-second tie-break of `rounds.card_age_key`); never served."""
    error = "CASE WHEN r.outcome IN ('crashed', 'reclaimed') THEN r.error END" \
        if "error" in table_columns(conn, "task_runs") else "NULL"
    rows = chunked_in_query(conn, f"SELECT t.id, t.rowid, r.id, r.started_at, r.ended_at, r.outcome, {error}, CASE WHEN "
                            "r.outcome = 'crashed' THEN r.metadata END, CASE WHEN json_valid(r.metadata) THEN "
                            "json_extract(r.metadata, '$.head_sha') END FROM tasks t LEFT JOIN task_runs r ON "
                            f"r.task_id = t.id WHERE t.{KANBAN_WORKSTREAM_COLUMN} IN ({{placeholders}}) "
                            "ORDER BY t.rowid, r.id", list(names))
    runs: dict[str, list[dict[str, Any]]] = {}
    seq: dict[str, int] = {}
    for row in rows:
        seq[str(row[0])] = int(row[1])
        if row[2] is not None:
            head = row[8].lower() if isinstance(row[8], str) and FULL_SHA_RE.fullmatch(row[8].lower()) else None
            runs.setdefault(str(row[0]), []).append(dict(zip(_RUN_FIELDS, (*row[3:8], head), strict=True)))
    return runs, seq


def start_whys(conn: Optional[sqlite3.Connection], names: Sequence[str]) -> dict[str, str]:
    if conn is None or not names or conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = "
                                                 "'decisions'").fetchone() is None:
        return {}
    col = trail.workstream_column(conn, "decisions")
    rows = chunked_in_query(conn, f"SELECT {col}, why FROM decisions WHERE decision = 'start_workstream' AND {col} "
                            "IN ({placeholders}) ORDER BY ts DESC, rowid DESC", list(names))
    return {str(r[0]): r[1] for r in rows if isinstance(r[1], str)}  # newest first, so the earliest row wins
