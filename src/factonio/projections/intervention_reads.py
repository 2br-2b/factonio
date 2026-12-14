"""Thin shell of `interventions`: the per-card block facts of one `/v2` read, from the request's already-open
`kanban.db` / `trail.db` connections (each inside its read snapshot). Three chunked, card-id-indexed queries per batch
whatever the number of cards: the newest block event, the comments since it and the bound Trail rows. `load_detail`
reads one card's detail facts (`GET /v2/inbox/{item_id}` only; never on a list read).
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

from ..foundation.store_kanban import chunked_in_query, read_snapshot, table_columns
from ..trail.store import read_trail_snapshot
from .interventions import BOUND_DECISIONS, COMMENT_MAX_BYTES, DETAIL_EVENT_KINDS, detail
from .watermark import (
    STORE_UNAVAILABLE,
    StoreChangedError,
    StoreUnavailableError,
    Watermark,
    has_table,
    open_kanban,
    open_trail,
    read_watermark,
    store_identities,
    watermark_on,
)
from .workstream_units import epoch_ms

BlockFacts = dict[str, dict[str, Any]]  # card id -> {reason, event, rows, replies_since}
_BLOCK_KINDS = "('blocked', 'block_loop_detected')"
_NEWEST_BLOCK = f"SELECT MAX(id) FROM task_events WHERE kind IN {_BLOCK_KINDS}"


def _json(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, (str, bytes)) else None
    except ValueError:
        return None


def _events(conn: sqlite3.Connection, ids: list[str]) -> BlockFacts:
    rows = chunked_in_query(conn, "SELECT task_id, id, run_id, kind, payload, created_at FROM task_events WHERE id IN "
                            f"({_NEWEST_BLOCK} AND task_id IN ({{placeholders}}) GROUP BY task_id)", ids)
    out: BlockFacts = {}
    for task_id, event_id, run_id, kind, raw, created in rows:
        payload = _json(raw)
        payload = payload if isinstance(payload, dict) else {}
        out[str(task_id)] = {"reason": payload.get("reason"), "replies_since": 0, "rows": [],
                             "event": {"id": event_id, "run_id": run_id, "kind": kind, "payload": payload,
                                       "created_ms": epoch_ms(created)}}
    return out


def _replies_since(conn: sqlite3.Connection, ids: list[str]) -> dict[str, int]:
    """Comments by anyone but the card's assignee added after the card's newest block event: its later ``commented``
    events (each `kanban_db.add_comment` appends one, so event ids order them exactly, never second-resolution
    timestamps)."""
    rows = chunked_in_query(
        conn, "SELECT c.task_id, COUNT(*) FROM task_events c JOIN tasks t ON t.id = c.task_id WHERE c.kind = 'commented' "
        f"AND c.task_id IN ({{placeholders}}) AND c.id > ({_NEWEST_BLOCK} AND task_id = c.task_id) AND TRIM(COALESCE("
        "CASE WHEN json_valid(c.payload) THEN json_extract(c.payload, '$.author') END, '')) != TRIM(COALESCE("
        "t.assignee, '')) GROUP BY c.task_id", ids)
    return {str(task_id): int(count) for task_id, count in rows}


def _repo_of(path: Any, registry: Mapping[str, Any]) -> Optional[str]:
    """The registered slug whose checkout ``path`` is (or contains, e.g. a ``.worktrees/`` checkout), else ``None``.
    The deepest matching root wins whatever the slug order (a checkout nested in another registered one is its own);
    two slugs tied at that root are ambiguous and fail closed to ``None``."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    target = os.path.normpath(path)
    depth: dict[str, int] = {}
    for slug, entry in registry.items():
        root = entry.get("path") if isinstance(entry, Mapping) else None
        if not isinstance(root, str) or not root.strip():
            continue
        for base in {os.path.normpath(os.path.expanduser(root.strip())), os.path.realpath(os.path.expanduser(root))}:
            if target == base or target.startswith(base.rstrip(os.sep) + os.sep):
                depth[str(slug)] = max(depth.get(str(slug), -1), len(base.rstrip(os.sep)))
    deepest = max(depth.values(), default=-1)
    best = [slug for slug, n in depth.items() if n == deepest]
    return best[0] if len(best) == 1 else None


def _evidence(decision: str, evidence: Any, registry: Mapping[str, Any]) -> Any:
    """Row evidence with every ``role_drift`` checkout ``path`` replaced by its registered ``repo`` (or ``None``) and
    copy paths dropped: no host path reaches the pure core."""
    if decision != "role_drift" or not isinstance(evidence, dict):
        return evidence
    checkouts = [{"repo": _repo_of(c.get("path"), registry), "files": c.get("files")}
                 for c in evidence.get("checkouts") or () if isinstance(c, Mapping)]
    return {"run_id": evidence.get("run_id"), "checkouts": checkouts, "copies": bool(evidence.get("copies"))}


def _trail_rows(conn: Optional[sqlite3.Connection], ids: list[str], registry: Mapping[str, Any]
                ) -> dict[str, list[dict[str, Any]]]:
    if conn is None or not has_table(conn, "decisions"):
        return {}
    names = ", ".join(f"'{name}'" for name in BOUND_DECISIONS)
    rows = chunked_in_query(
        conn, "SELECT d.card_id, d.id, d.ts, d.decision, d.evidence_json, EXISTS (SELECT 1 FROM decisions s WHERE "
        f"s.supersedes_id = d.id) FROM decisions d WHERE d.decision IN ({names}) AND d.card_id IN ({{placeholders}}) "
        "ORDER BY d.rowid", ids)
    out: dict[str, list[dict[str, Any]]] = {}
    for card_id, row_id, ts, decision, raw, superseded in rows:
        out.setdefault(str(card_id), []).append({
            "id": row_id, "ts_ms": epoch_ms(ts), "decision": decision, "superseded": bool(superseded),
            "evidence": _evidence(decision, _json(raw), registry)})
    return out


def load_blocks(kconn: sqlite3.Connection, tconn: Optional[sqlite3.Connection], cards: Sequence[Mapping[str, Any]],
                registry: Mapping[str, Any]) -> BlockFacts:
    """``{card id: {reason, event, rows, replies_since}}`` of every ``blocked`` / ``triage`` card in ``cards``:
    its newest block event (``reason`` is that event's), the comments since it and its `BOUND_DECISIONS` Trail rows
    (oldest first, host paths replaced by registered slugs). ``sqlite3.Error`` propagates (callers fail closed)."""
    ids = sorted({str(c.get("id")) for c in cards if c.get("status") in ("blocked", "triage")})
    if not ids or not has_table(kconn, "task_events"):
        return {}
    out = _events(kconn, ids)
    for card_id, count in _replies_since(kconn, ids).items():
        if card_id in out:
            out[card_id]["replies_since"] = count
    for card_id, rows in _trail_rows(tconn, ids, registry).items():
        if card_id in out:
            out[card_id]["rows"] = rows
    return out


# --- `GET /v2/inbox/{item_id}`: one card's detail facts from one read snapshot per store ---------------------------

_DETAIL_ATTEMPTS = 3  # the inbox read and the card read must see one store state; else re-read, then fail closed
_DETAIL_EVENTS = ", ".join(f"'{kind}'" for kind in DETAIL_EVENT_KINDS)


def _card_rows(kconn: sqlite3.Connection, card_id: str) -> dict[str, Any]:
    """The card's assignee and reason, its block / close events, comments and runs: four card-id-indexed queries
    whatever the number of rows (a comment body is read to one byte past `COMMENT_MAX_BYTES` characters; ``cut``
    records that the read dropped its suffix). Free text stays source text: the pure core withholds its lines
    (`served.served_lines`) before any display cleanup could hide a protected one."""
    task = kconn.execute("SELECT assignee, result, status FROM tasks WHERE id = ?", (card_id,)).fetchone()
    events = kconn.execute(f"SELECT id, run_id, kind, payload, created_at FROM task_events WHERE task_id = ? AND kind "
                           f"IN ({_DETAIL_EVENTS}) ORDER BY id", (card_id,)).fetchall()
    comments = kconn.execute(f"SELECT author, substr(body, 1, {COMMENT_MAX_BYTES + 1}), created_at, length(body) > "
                             f"{COMMENT_MAX_BYTES + 1} FROM task_comments WHERE task_id = ? ORDER BY created_at, id",
                             (card_id,)).fetchall() \
        if has_table(kconn, "task_comments") else []
    summary = "summary" if "summary" in table_columns(kconn, "task_runs", strict=True) else "NULL"
    runs = kconn.execute(f"SELECT id, profile, outcome, started_at, ended_at, {summary} FROM task_runs WHERE task_id = ? "
                         "ORDER BY id", (card_id,)).fetchall()
    payloads = [(e, _json(e[3])) for e in events]
    return {"assignee": task[0] if task else None,
            "reason": task[1] if task and task[2] in ("blocked", "triage") else None,
            "events": [{"id": e[0], "run_id": e[1], "kind": e[2], "created_ms": epoch_ms(e[4]),
                        "payload": p if isinstance(p, dict) else {}} for e, p in payloads],
            "comments": [{"author": a, "body": b, "created_ms": epoch_ms(t), "cut": bool(cut)}
                         for a, b, t, cut in comments],
            "runs": [{"id": r[0], "profile": r[1], "outcome": r[2], "started_ms": epoch_ms(r[3]),
                      "ended_ms": epoch_ms(r[4]), "summary": r[5]} for r in runs]}


def _card_decisions(tconn: Optional[sqlite3.Connection], card_id: str, registry: Mapping[str, Any]
                    ) -> list[dict[str, Any]]:
    """Every Trail row of the card, oldest first (one card-id-indexed query): bound rows with their evidence (host
    paths replaced by registered slugs), every other row without it."""
    if tconn is None or not has_table(tconn, "decisions"):
        return []
    rows = tconn.execute("SELECT d.id, d.ts, d.decision, d.actor, d.why, d.result, d.evidence_json, EXISTS (SELECT 1 "
                         "FROM decisions s WHERE s.supersedes_id = d.id) FROM decisions d WHERE d.card_id = ? "
                         "ORDER BY d.rowid", (card_id,)).fetchall()
    return [{"id": row_id, "ts_ms": epoch_ms(ts), "decision": decision, "actor": actor, "why": why,
             "result": result, "superseded": bool(superseded),
             "evidence": _evidence(decision, _json(raw), registry) if decision in BOUND_DECISIONS else None}
            for row_id, ts, decision, actor, why, result, raw, superseded in rows]


def _card_facts(card_id: Optional[str], registry: Mapping[str, Any]) -> tuple[Optional[dict[str, Any]], Watermark]:
    """``(facts of card_id or None, the watermark they were read at)`` through one `kanban.db` and one `trail.db`
    connection inside one read snapshot each; free text unredacted (the pure core's line policy withholds it)."""
    identities = store_identities()
    with open_kanban() as kconn, open_trail() as tconn, read_snapshot(kconn), read_trail_snapshot(tconn):
        mark = watermark_on(kconn, tconn, identities)
        if card_id is None or kconn is None or not has_table(kconn, "task_events"):
            return None, mark
        facts = _card_rows(kconn, card_id)
        facts["rows"] = _card_decisions(tconn, card_id, registry)
        return facts, mark


def load_detail(item_id: str, load_items: Callable[[], Sequence[Mapping[str, Any]]], registry: Mapping[str, Any],
                roots: Sequence[str], decisions_before: Optional[str] = None, prior_before: Optional[str] = None
                ) -> Optional[dict[str, Any]]:
    """The `interventions.detail` body of the served inbox item ``item_id`` (``load_items``: the global inbox items;
    ``decisions_before`` / ``prior_before``: a served ``decisions_next`` / ``prior_next``, else
    `interventions.CursorError`), else
    ``None``. The inbox and the card facts are read between two equal watermarks, so both describe one store
    state; otherwise the read is redone, then `StoreUnavailableError` (never a mixed or partial body)."""
    try:
        for _ in range(_DETAIL_ATTEMPTS):
            before = read_watermark()
            item = next((i for i in load_items() if i.get("id") == item_id), None)
            if item is None:
                return None
            try:
                facts, after = _card_facts(item.get("card_id"), registry)
            except StoreChangedError:
                continue
            if after == before:
                return detail(item, facts, roots, decisions_before, prior_before)
    except (sqlite3.Error, OSError) as exc:
        raise StoreUnavailableError(STORE_UNAVAILABLE) from exc
    raise StoreUnavailableError(STORE_UNAVAILABLE)
