"""Session scope and status tallies of Thread Cards over `kanban.db` (read-only).

Patchable seams (``list_arena_summaries``) are looked up on the `metrics` facade at call time.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

from ..foundation.store_kanban import KANBAN_WORKSTREAM_COLUMN, WORKSTREAM_SELECT
from ..foundation.vocabulary import INCONCLUSIVE_VERDICTS, REJECT_VERDICTS, WORKER_PROFILE
from ..verification.panel import card_verdict, classify_phase

# A named workstream's `GET /status` shares decided by one read of an exact store state (`thread_cards`
# ``status_shares``): ``(unresolved_attention, rejected, inconclusive)`` over its live cards.
StatusShare = tuple[int, int, int]


def _facade() -> ModuleType:
    """The `metrics` package facade: patchable seams resolve there at call time."""
    return sys.modules[__name__.rpartition(".")[0]]


_COUNT_KEYS = ("running", "blocked", "triage", "ready", "done", "todo", "review")


def empty_counts() -> dict[str, int]:
    counts = {k: 0 for k in _COUNT_KEYS}
    counts.update({"rejected": 0, "inconclusive": 0, "attention": 0, "unresolved_attention": 0, "total": 0})
    return counts


def status_tally(conn: sqlite3.Connection, assignee: str) -> dict[str, int]:
    """`empty_counts` with exact per-status and ``total`` counts over every live card of ``assignee`` (no clip)."""
    counts = empty_counts()
    for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM tasks WHERE assignee = ? AND status != 'archived' GROUP BY status",
        (assignee,),
    ):
        st, n = str(r["status"] or ""), int(r["n"])
        if st in _COUNT_KEYS:
            counts[st] += n
        counts["total"] += n
    return counts


def held_workstream_keys(conn: sqlite3.Connection, assignee: str) -> set[str]:
    rows = conn.execute(
        f"SELECT DISTINCT {WORKSTREAM_SELECT} FROM tasks WHERE assignee = ? AND status IN ('blocked', 'triage')",
        (assignee,),
    ).fetchall()
    return {str(r["workstream"] or "") for r in rows}


def arena_summaries(workstream_ids: list[str], db_path: Path,
                     conn: Optional[sqlite3.Connection] = None) -> list[dict[str, Any]]:
    if not workstream_ids:
        return []
    if conn is not None:  # a lent connection: its sqlite3.Error propagates (the caller fails closed)
        return _facade().list_arena_summaries(workstreams=workstream_ids, db_path=db_path, conn=conn)
    try:
        return _facade().list_arena_summaries(workstreams=workstream_ids, db_path=db_path)
    except (sqlite3.Error, OSError, ValueError):
        return []


def _discover_session_scope(conn: sqlite3.Connection, session_id: str, assignee: str) -> tuple[list[str], list[str]]:
    """``(sorted workstreams, sorted workstream-less card ids)`` of chat ``session_id`` (no ``LIMIT``).

    Cards stamped with ``session_id`` or subscribed via ``kanban_notify_subs`` count. Only live cards of
    ``assignee`` seed a workstream: an archived or foreign task reusing a workstream slug never pulls another session in.
    """
    rows = conn.execute(
        f"SELECT id, {WORKSTREAM_SELECT} FROM tasks WHERE session_id = ? AND assignee = ? AND status != 'archived'",
        (session_id, assignee),
    ).fetchall()
    try:
        rows += conn.execute(
            f"""
            SELECT t.id, t.{KANBAN_WORKSTREAM_COLUMN} AS workstream
              FROM kanban_notify_subs s
              JOIN tasks t ON t.id = s.task_id
             WHERE s.chat_id = ? AND t.assignee = ? AND t.status != 'archived'
            """,
            (session_id, assignee),
        ).fetchall()
    except sqlite3.Error:
        pass
    workstream_ids = {r["workstream"] for r in rows if str(r["workstream"] or "").strip()}
    loose = {r["id"] for r in rows if not str(r["workstream"] or "").strip()}
    return sorted(workstream_ids), sorted(loose)


def scope_workstream_ids(conn: sqlite3.Connection, session_id: Optional[str], assignee: str = WORKER_PROFILE
                         ) -> list[str]:
    """Sorted workstreams with a live card of ``assignee``: every one (``session_id`` ``None``) or those of chat
    ``session_id`` (`_discover_session_scope`). ``sqlite3.Error`` propagates (callers fail closed)."""
    if session_id is not None:
        return _discover_session_scope(conn, session_id, assignee)[0]
    rows = conn.execute(f"SELECT DISTINCT {KANBAN_WORKSTREAM_COLUMN} FROM tasks WHERE assignee = ? "
                        "AND status != 'archived'", (assignee,)).fetchall()
    return sorted(str(r[0]) for r in rows if str(r[0] or "").strip())


def scope_running_count(conn: sqlite3.Connection, session_id: Optional[str], assignee: str = WORKER_PROFILE) -> int:
    """Live ``running`` cards of ``assignee``: every one (``session_id`` ``None``, workstream-less included, exactly
    the `status_counts` ``running``) or the `thread_cards` session scope of ``session_id`` (its stamped and
    subscribed cards and every card of its workstreams). ``sqlite3.Error`` propagates (callers fail closed)."""
    where, params = ["assignee = ?", "status = 'running'"], [assignee]
    if session_id is not None:
        session_scope(conn, session_id, assignee, where, params)
    return int(conn.execute(f"SELECT COUNT(*) FROM tasks WHERE {' AND '.join(where)}", params).fetchone()[0])


def session_scope(
    conn: sqlite3.Connection, session_id: str, assignee: str, where: list[str], params: list[Any]
) -> list[str]:
    """AND the session scope (its stamped cards, workstream-less subscribed cards and every card of its workstreams)
    onto ``where``; returns the session's workstreams."""
    workstream_ids, loose = _discover_session_scope(conn, session_id, assignee)
    clauses = ["session_id = ?"]
    params.append(session_id)
    for column, values in (("id", loose), (KANBAN_WORKSTREAM_COLUMN, workstream_ids)):
        if values:
            clauses.append(f"{column} IN ({','.join('?' for _ in values)})")
            params.extend(values)
    where.append("(" + " OR ".join(clauses) + ")")
    return workstream_ids


# Latest run of every live card whose verdict could be reject / inconclusive: any non-empty run metadata (parsed
# by `card_verdict`'s exact JSON parser, so an escaped ``verdict`` key still counts) or a fail-closed run outcome
# (`explicit_verify_verdict`). `card_verdict` re-decides each candidate exactly.
_VERDICT_OUTCOMES = tuple(sorted({"changes_requested", *INCONCLUSIVE_VERDICTS}))
_VERDICT_CANDIDATES_SQL = (
    f"SELECT t.id, t.title, t.status, t.{WORKSTREAM_SELECT}, t.skills, r.id AS run_id, r.outcome, r.metadata "
    "FROM tasks t JOIN task_runs r ON r.id = (SELECT MAX(r2.id) FROM task_runs r2 WHERE r2.task_id = t.id) "
    "WHERE t.assignee = ? AND t.status != 'archived' AND (coalesce(r.metadata, '') != ''"
    + "".join(" OR instr(lower(coalesce(r.outcome, '')), ?) > 0" for _ in _VERDICT_OUTCOMES) + ")"
)


def verdict_tally(conn: sqlite3.Connection, assignee: str, known: Optional[Mapping[str, StatusShare]] = None,
                  decode: Optional[Callable[[Any, str], Any]] = None) -> tuple[int, int, set[str]]:
    """``(rejected, inconclusive, their workstream keys)`` over every live card's latest-run verdict. A named
    workstream in ``known`` (shares decided on this exact store state) adds its share's tallies; its cards are not
    re-decided. ``decode(run id, metadata)``: the read's shared decoder of a run metadata that can spell a verdict."""
    known = {k: share for k, share in (known or {}).items() if k}
    rejected, inconclusive = sum(s[1] for s in known.values()), sum(s[2] for s in known.values())
    keys = {k for k, share in known.items() if share[1] or share[2]}
    sql, params = _VERDICT_CANDIDATES_SQL, [assignee, *_VERDICT_OUTCOMES]
    if known:  # their latest runs (and run metadata) are never read
        sql += f" AND coalesce(t.{KANBAN_WORKSTREAM_COLUMN}, '') NOT IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(sorted(known)))
    for r in conn.execute(sql, params):
        key = str(r["workstream"] or "")
        if key in known:
            continue
        row = dict(r)
        raw = row["metadata"]
        if decode is not None and isinstance(raw, str) and ('"verdict"' in raw or "\\u" in raw):
            row["metadata"] = decode(row["run_id"], raw)
        verdict = card_verdict(classify_phase(row), str(row["status"] or ""), [row])
        if verdict in REJECT_VERDICTS:
            rejected += 1
        elif verdict in INCONCLUSIVE_VERDICTS:
            inconclusive += 1
        else:
            continue
        keys.add(key)
    return rejected, inconclusive, keys


def verdict_counts(cards: Iterable[Mapping[str, Any]]) -> dict[str, tuple[int, int]]:
    """``{workstream or "": (rejected, inconclusive)}`` of Thread Cards (their latest-run ``verdict``)."""
    out: dict[str, tuple[int, int]] = {}
    for card in cards:
        key = str(card.get("workstream") or "")
        rejected, inconclusive = out.get(key, (0, 0))
        verdict = card.get("verdict")
        if verdict in REJECT_VERDICTS:
            rejected += 1
        elif verdict in INCONCLUSIVE_VERDICTS:
            inconclusive += 1
        out[key] = (rejected, inconclusive)
    return out
