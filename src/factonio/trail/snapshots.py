"""`metric_snapshots` (schema v3): append-only long-term factory KPI time series."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from ..foundation.vocabulary import canonical_or_legacy
from .store import (
    DEFAULT_LIMIT,
    LEGACY_WORKSTREAM_COLUMN,
    SNAPSHOT_COLUMNS,
    SNAPSHOT_INT_COLUMNS,
    SNAPSHOT_KPI_COLUMNS,
    SNAPSHOT_LEGACY_COLUMNS,
    clamp_limit,
    facade,
    iso,
    now_iso,
    parse_iso,
    query_trail_ro,
    read_trail_snapshot,
    resolve_db_path,
    resolve_repo_slug,
    trail_db_exists,
    with_retry,
    workstream_column,
)

_SINCE_REL_RE = re.compile(r"^(\d{1,5})d$")
_SNAPSHOT_TEXT_MAX = 200


def resolve_since(since: Any, *, now: Optional[datetime] = None) -> Optional[str]:
    """Resolve ``since`` (``1d``/``3d``/``7d``/``30d``/``90d``/``<N>d``, ``all``, or ISO-8601) to a UTC `ts` bound.

    ``None``, ``""`` and ``all`` mean unbounded (``None``). Raises ``ValueError`` otherwise.
    """
    if since is None:
        return None
    text = str(since).strip()
    if not text or text.lower() == "all":
        return None
    rel = _SINCE_REL_RE.match(text.lower())
    try:
        if rel:
            base = now if now is not None else datetime.now(timezone.utc)
            return iso(base - timedelta(days=int(rel.group(1))))
        return iso(parse_iso(text))
    except (ValueError, OverflowError):
        raise ValueError(
            f"Invalid since {since!r}: expected 1d, 3d, 7d, 30d, 90d, all, or an ISO-8601 timestamp"
        ) from None


def _num(value: Any, kind: type) -> Any:
    if value is None or isinstance(value, bool):
        return None
    try:
        return kind(value)
    except (TypeError, ValueError):
        return None


# Canonical `compute_metrics` phase key and the historical key read when the canonical one is absent.
_METRIC_PHASE_KEYS = (("define", "define"), ("design", "design"), ("build", "implement"),
                      ("verify-code", "verify-diff"), ("verify-behavior", "verify-blackbox"))


def flatten_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Map a `compute_metrics` result onto the typed `metric_snapshots` KPI columns.

    Canonical metric keys (``verification.code``, ``phases.build``, ...) are read first, then their historical
    spellings. Top-level keys that already name a KPI column (canonical, else schema-v2) take precedence, so callers
    may pass pre-flattened values. Missing counts are ``0``; missing rates/durations are ``None``.
    """
    m = metrics if isinstance(metrics, Mapping) else {}

    def sub(*keys: str) -> Mapping[str, Any]:
        node: Any = m
        for key in keys:
            node = node.get(key) if isinstance(node, Mapping) else None
        return node if isinstance(node, Mapping) else {}

    totals, rework, escapes = sub("totals"), sub("rework"), sub("escapes")
    code = sub("verification", "code") or sub("verification", "diff")
    behavior = sub("verification", "behavior") or sub("verification", "blackbox")
    panels, trail_block = sub("verification_panels"), sub("trail")
    raw: dict[str, Any] = {
        "workstreams_total": totals.get("workstreams"),
        "cards_total": totals.get("cards"),
        "cards_done": totals.get("done"),
        "cards_active": totals.get("running"),
        "cards_blocked": totals.get("blocked"),
        "code_pass": code.get("pass"),
        "code_reject": code.get("reject"),
        "code_inconclusive": code.get("inconclusive"),
        "code_pass_rate": code.get("pass_rate"),
        "behavior_pass": behavior.get("pass"),
        "behavior_reject": behavior.get("reject"),
        "behavior_inconclusive": behavior.get("inconclusive"),
        "behavior_pass_rate": behavior.get("pass_rate"),
        "first_pass_rate": rework.get("first_pass_rate"),
        "escape_count": escapes.get("count"),
        "verified_total": escapes.get("verified_total"),
        "escape_rate": escapes.get("escape_rate"),
        "rework_cards": rework.get("cards_with_rework"),
        "avg_runs_per_build_card": canonical_or_legacy(rework, "avg_runs_per_build_card", "avg_runs_per_implement_card"),
        "panels_total": panels.get("total"),
        "panels_pass": panels.get("pass"),
        "panels_reject": panels.get("reject"),
        "panels_inconclusive": panels.get("inconclusive"),
        "panels_pending": panels.get("pending"),
        "panels_disagreements": panels.get("disagreements"),
        "trail_decisions_total": trail_block.get("decision_count"),
    }
    for phase, legacy in _METRIC_PHASE_KEYS:
        raw[f"median_{phase.replace('-', '_')}_s"] = (sub("phases", phase) or sub("phases", legacy)).get("median_seconds")
    for legacy, key in SNAPSHOT_LEGACY_COLUMNS.items():
        if legacy in m:
            raw[key] = m[legacy]
    raw.update({key: m[key] for key in SNAPSHOT_KPI_COLUMNS if key in m})
    return _typed_kpis(raw)


def _typed_kpis(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Counts coerce to non-negative ``int`` (missing -> ``0``); rates and durations to ``float`` or ``None``."""
    return {key: max(0, _num(raw.get(key), int) or 0) if key in SNAPSHOT_INT_COLUMNS else _num(raw.get(key), float)
            for key in SNAPSHOT_KPI_COLUMNS}


_CANONICAL_TO_LEGACY = {
    **{canon: legacy for legacy, canon in SNAPSHOT_LEGACY_COLUMNS.items()}, "workstream": LEGACY_WORKSTREAM_COLUMN,
}


def _snapshot_to_dict(row: sqlite3.Row, *, include_payload: bool = True) -> dict[str, Any]:
    """A snapshot row under canonical keys; a read-only query of an unmigrated pre-v4 store projects its legacy
    column names onto them (never writes)."""
    present = set(row.keys())
    out: dict[str, Any] = {}
    for key in SNAPSHOT_COLUMNS:
        if key != "payload_json":
            out[key] = row[key if key in present else _CANONICAL_TO_LEGACY.get(key, key)]
    if include_payload:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            payload = {}
        out["payload"] = payload if isinstance(payload, dict) else {"value": payload}
    return out


def _clean_text(value: Any, default: str = "") -> str:
    return (str(value).strip() if value is not None else "")[:_SNAPSHOT_TEXT_MAX] or default


def record_metric_snapshot(
    metrics: Optional[Mapping[str, Any]] = None,
    *,
    source: str = "manual",
    range_key: Optional[str] = None,
    repo_slug: Optional[str] = None,
    workstream: Optional[str] = None,
    extra: Optional[Mapping[str, Any]] = None,
    ts: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Append one point-in-time KPI snapshot and return it (with parsed ``payload``).

    ``metrics`` is a `compute_metrics` result (stored whole in ``payload_json.metrics``);
    ``extra`` is free-form trigger context (``payload_json.extra``). ``ts`` (ISO-8601) defaults
    to now. Raises ``ValueError`` for non-mapping input or an invalid ``ts``. A Workstream's snapshot appends only to an
    existing `trail.db` (`log_decision`); one with no Workstream creates a missing store.
    """
    if metrics is not None and not isinstance(metrics, Mapping):
        raise ValueError("metrics must be a mapping (a compute_metrics result)")
    if extra is not None and not isinstance(extra, Mapping):
        raise ValueError("extra must be a JSON object (mapping)")
    metrics_obj = dict(metrics or {})
    kpis = flatten_metrics(metrics_obj)
    try:
        stamp = iso(parse_iso(str(ts))) if ts else now_iso()
    except ValueError:
        raise ValueError(f"Invalid ts {ts!r}: expected an ISO-8601 timestamp") from None
    rk = _clean_text(range_key if range_key is not None else metrics_obj.get("range"), "all")
    payload_json = json.dumps({"metrics": metrics_obj, "extra": dict(extra or {})}, sort_keys=True, default=str)
    row_id = f"ms_{uuid.uuid4().hex[:12]}"
    values = {
        "id": row_id,
        "ts": stamp,
        "source": _clean_text(source, "manual"),
        "range_key": rk,
        "repo_slug": resolve_repo_slug(repo_slug),
        "workstream": _clean_text(workstream),
        **kpis,
        "payload_json": payload_json,
    }
    cols = ", ".join(SNAPSHOT_COLUMNS)
    marks = ", ".join("?" for _ in SNAPSHOT_COLUMNS)

    def _append() -> dict[str, Any]:
        with closing(facade()._connect(db_path, retry=False, create=not values["workstream"])) as conn:
            # Idempotent under retry: a commit that landed before a transient error is not duplicated.
            if conn.execute("SELECT 1 FROM metric_snapshots WHERE id = ?", (row_id,)).fetchone() is None:
                conn.execute(
                    f"INSERT INTO metric_snapshots({cols}) VALUES ({marks})",
                    [values[c] for c in SNAPSHOT_COLUMNS],
                )
                conn.commit()
            stored = conn.execute("SELECT * FROM metric_snapshots WHERE id = ?", (row_id,)).fetchone()
            return _snapshot_to_dict(stored)

    return with_retry(_append)


def _snapshot_filter_sql(
    *, workstream: Optional[str], repo: Optional[str], source: Optional[str], since_ts: Optional[str],
    workstream_col: str,
) -> tuple[str, list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if workstream:
        where.append(f"{workstream_col} = ?")
        params.append(str(workstream).strip())
    if repo:
        raw = str(repo).strip()
        where.append("repo_slug IN (?, ?)")
        params.extend([resolve_repo_slug(raw), raw])
    if source:
        where.append("source = ?")
        params.append(str(source).strip())
    if since_ts:
        where.append("ts >= ?")
        params.append(since_ts)
    return (" WHERE " + " AND ".join(where)) if where else "", params


def _snapshot_store(db_path: Optional[Path]) -> Optional[Path]:
    path = resolve_db_path(db_path)
    return path if trail_db_exists(path) else None


def _has_snapshot_table(conn: sqlite3.Connection) -> bool:
    """A pre-v2 store has no `metric_snapshots` yet; read paths never migrate it, they read it as empty."""
    sql = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metric_snapshots'"
    return conn.execute(sql).fetchone() is not None


def _snapshot_where(conn: sqlite3.Connection, f: Mapping[str, Any]) -> tuple[str, list[Any]]:
    """``(WHERE clause, params)`` of snapshot filters ``f`` (``workstream`` / ``repo`` / ``source`` / resolved ``since``)."""
    return _snapshot_filter_sql(
        workstream=f.get("workstream"), repo=f.get("repo"), source=f.get("source"), since_ts=f.get("since"),
        workstream_col=workstream_column(conn, "metric_snapshots"),
    )


def _query_metric_snapshots_on_conn(
    conn: sqlite3.Connection, f: Mapping[str, Any], *, cap: int, order: str, include_payload: bool
) -> list[dict[str, Any]]:
    """The latest ``cap`` snapshots matching filters ``f`` on the caller's ``conn`` (``[]`` without the table)."""
    if not _has_snapshot_table(conn):
        return []
    where_sql, params = _snapshot_where(conn, f)
    rows = conn.execute(
        f"SELECT * FROM metric_snapshots{where_sql} ORDER BY ts DESC, rowid DESC LIMIT ?", [*params, cap]
    ).fetchall()
    items = [_snapshot_to_dict(r, include_payload=include_payload) for r in rows]
    return list(reversed(items)) if order == "asc" else items


def query_metric_snapshots(
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    source: Optional[str] = None,
    since: Any = None,
    limit: Any = DEFAULT_LIMIT,
    order: str = "asc",
    include_payload: bool = True,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """The latest ``limit`` matching snapshots, oldest -> newest (``order="desc"`` for newest first).

    Returns ``[]`` when `trail.db` does not exist; never creates it. Raises ``ValueError`` on
    an invalid ``since`` or ``order`` and ``OSError`` when the path exists but is not a regular file.
    """
    if order not in ("asc", "desc"):
        raise ValueError("order must be 'asc' or 'desc'")
    since_ts = resolve_since(since)
    path = _snapshot_store(db_path)
    if path is None:
        return []
    f = {"workstream": workstream, "repo": repo, "source": source, "since": since_ts}
    # mode=ro: a query never creates, migrates, or re-journals (e.g. DELETE -> WAL) an existing store.
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        return _query_metric_snapshots_on_conn(conn, f, cap=clamp_limit(limit), order=order,
                                               include_payload=include_payload)


def _empty_snapshot_summary() -> dict[str, Any]:
    return {
        "total": 0,
        "snapshot_count": 0,
        "first_ts": None,
        "latest_ts": None,
        "by_source": {},
        "by_repo": {},
        "by_workstream": {},
        "latest": None,
    }


def _summarize_metric_snapshots_on_conn(conn: sqlite3.Connection, f: Mapping[str, Any]) -> dict[str, Any]:
    """Unclipped aggregate (and ``latest``) over every snapshot matching filters ``f`` on the caller's ``conn``."""
    if not _has_snapshot_table(conn):
        return _empty_snapshot_summary()
    col = workstream_column(conn, "metric_snapshots")
    where_sql, params = _snapshot_where(conn, f)
    rows = conn.execute(
        f"SELECT ts, source, repo_slug, {col} AS workstream FROM metric_snapshots{where_sql}", params
    ).fetchall()
    if not rows:
        return _empty_snapshot_summary()
    latest = conn.execute(
        f"SELECT * FROM metric_snapshots{where_sql} ORDER BY ts DESC, rowid DESC LIMIT 1", params
    ).fetchone()
    return {
        "total": len(rows),
        "snapshot_count": len(rows),
        "first_ts": min(r["ts"] for r in rows),
        "latest_ts": max(r["ts"] for r in rows),
        "by_source": dict(sorted(Counter(r["source"] or "unknown" for r in rows).items())),
        "by_repo": dict(sorted(Counter(r["repo_slug"] or "unscoped" for r in rows).items())),
        "by_workstream": dict(sorted(Counter(r["workstream"] or "unscoped" for r in rows).items())),
        "latest": _snapshot_to_dict(latest, include_payload=False) if latest is not None else None,
    }


def summarize_metric_snapshots(
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    source: Optional[str] = None,
    since: Any = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Aggregate over every matching snapshot (not truncated by a display limit), over one read snapshot.

    ``latest`` is the newest matching snapshot's KPI row (without ``payload``).
    """
    since_ts = resolve_since(since)
    path = _snapshot_store(db_path)
    if path is None:
        return _empty_snapshot_summary()
    f = {"workstream": workstream, "repo": repo, "source": source, "since": since_ts}
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        return _summarize_metric_snapshots_on_conn(conn, f)


def _history_on_one_snapshot(
    query: Mapping[str, Any], *, cap: int, include_payload: bool
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``(snapshots, summary)`` paired from one read-only connection and one read snapshot of `trail.db`."""
    path = _snapshot_store(query.get("db_path"))
    if path is None:
        return [], _empty_snapshot_summary()
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        snapshots = _query_metric_snapshots_on_conn(conn, query, cap=cap, order="asc", include_payload=include_payload)
        return snapshots, _summarize_metric_snapshots_on_conn(conn, query)


def metrics_history_payload(
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    source: Optional[str] = None,
    since: Any = None,
    limit: Any = DEFAULT_LIMIT,
    include_payload: bool = True,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """The `{snapshots, summary, filters}` contract shared by `GET /metrics/history` and the CLI.

    ``snapshots`` and ``summary`` come from one read-only connection and one read snapshot, so a concurrent append
    can never tear the pair (patched `query_metric_snapshots` / `summarize_metric_snapshots` facade seams are called
    instead).
    """
    clamped = clamp_limit(limit)
    since_ts = resolve_since(since)
    filters = {
        "workstream": workstream or None,
        "repo": repo or None,
        "source": source or None,
        "since": (str(since).strip() or None) if since is not None else None,
        "since_ts": since_ts,
        "limit": clamped,
    }
    query = {"workstream": workstream, "repo": repo, "source": source, "since": since_ts, "db_path": db_path}
    seams = facade()
    if seams.query_metric_snapshots is query_metric_snapshots and \
            seams.summarize_metric_snapshots is summarize_metric_snapshots:
        snapshots, summary = _history_on_one_snapshot(query, cap=clamped, include_payload=include_payload)
    else:
        snapshots = seams.query_metric_snapshots(limit=clamped, include_payload=include_payload, **query)
        summary = seams.summarize_metric_snapshots(**query)
    return {"snapshots": snapshots, "summary": summary, "filters": filters}
