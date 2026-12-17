"""`observations.db` I/O shell: owner-private worker model-call measurements (rules in `metrics/observation.py`).

Lives at `<root HERMES_HOME>/plugin-data/factonio/observations.db` (file ``0600``, never opened through a symlink),
independent of `kanban.db`, `trail.db`, session logs and OTLP. Only the bounded observation writer
(`metrics/worker_observation.py`) writes, with short lock budgets and no retries: each `record_calls` is one
``BEGIN IMMEDIATE`` transaction on the WAL database that inserts distinct calls idempotently (``PRIMARY KEY (run_key,
request_digest)``), folds them into the compact ``runs`` summary, counts each lost request once unless it is (or
later becomes) a stored call (``lost_calls``) and prunes a bounded batch of expired per-call rows.
Readers (`read_run_summaries`, `read_run_calls`) open it ``mode=ro`` (never creating it), read every result from one
snapshot (`store_kanban.read_snapshot`), so a concurrent commit never pairs one revision's summary with another's
calls, revalidate every row and deny call detail past the retention boundary even before it is physically pruned.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from ..config.config import PLUGIN_ID, get_root_hermes_home_path
from ..foundation.store_kanban import chunked_in_query, guarded_ro, open_kanban_ro, read_snapshot
from .observation import (
    RETENTION_S,
    CallFact,
    CallRow,
    LostEvent,
    RunContext,
    RunSummary,
    checked_detail,
    eligible,
    loss_key_end,
    invalidate_call,
    empty_summary,
    fold_call,
    request_digest,
    valid_call,
    valid_summary,
    with_anomalies,
)

DB_NAME = "observations.db"
WRITE_TIMEOUT_S = 0.25
READ_TIMEOUT_S = 1.0
PRUNE_BATCH = 500

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_key TEXT PRIMARY KEY,
    board TEXT NOT NULL,
    task_id TEXT NOT NULL,
    run_id INTEGER NOT NULL CHECK (run_id > 0),
    workstream TEXT NOT NULL,
    phase TEXT NOT NULL,
    route TEXT NOT NULL,
    model TEXT NOT NULL,
    calls INTEGER NOT NULL CHECK (calls >= 0),
    duration_calls INTEGER NOT NULL CHECK (duration_calls BETWEEN 0 AND calls),
    duration_sum REAL NOT NULL CHECK (duration_sum >= 0),
    output_calls INTEGER NOT NULL CHECK (output_calls BETWEEN 0 AND calls),
    output_sum INTEGER NOT NULL CHECK (output_sum >= 0),
    ambiguous_output INTEGER NOT NULL CHECK (ambiguous_output >= 0),
    lost INTEGER NOT NULL CHECK (lost >= 0),
    unclassified INTEGER NOT NULL CHECK (unclassified >= 0),
    conflicts INTEGER NOT NULL CHECK (conflicts >= 0),
    first_call_ended REAL,
    last_call_ended REAL
);
CREATE INDEX IF NOT EXISTS idx_runs_task ON runs(board, task_id, run_id);
CREATE TABLE IF NOT EXISTS calls (
    run_key TEXT NOT NULL REFERENCES runs(run_key),
    request_digest TEXT NOT NULL,
    ended_at REAL NOT NULL,
    duration REAL CHECK (duration >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens > 0),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    output_ambiguous INTEGER NOT NULL CHECK (output_ambiguous IN (0, 1)),
    conflict INTEGER NOT NULL CHECK (conflict IN (0, 1)),
    PRIMARY KEY (run_key, request_digest)
);
CREATE INDEX IF NOT EXISTS idx_calls_ended ON calls(ended_at);
CREATE TABLE IF NOT EXISTS lost_calls (
    run_key TEXT NOT NULL REFERENCES runs(run_key),
    request_digest TEXT NOT NULL,
    ended_at REAL NOT NULL,
    PRIMARY KEY (run_key, request_digest)
);
CREATE INDEX IF NOT EXISTS idx_lost_ended ON lost_calls(ended_at);
"""

_RUN_COLUMNS = ("run_key", "board", "task_id", "run_id", "workstream", "phase", "route", "model", "calls",
                "duration_calls", "duration_sum", "output_calls", "output_sum", "ambiguous_output", "lost",
                "unclassified", "conflicts", "first_call_ended", "last_call_ended")


def observations_db_path() -> Path:
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / DB_NAME


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _owner_private(path: Path, *, tighten: bool = True) -> None:
    """Make an existing ``path`` an owner-private (``0600``) regular file of this user without opening it: closing any
    descriptor of the store would release the POSIX locks this process's SQLite connections hold on it. A symlink, a
    non-regular file or another user's file raises `OSError`; broader permissions (a restored ``0644`` copy) are
    tightened before SQLite opens it."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("observations store is not a regular file")
    if info.st_uid != os.geteuid():
        raise OSError("observations store is not owned by this user")
    if info.st_mode & 0o077:
        if not tighten:
            raise OSError("observations store is not private")
        os.chmod(path, 0o600)
        after = os.lstat(path)
        if after.st_ino != info.st_ino or not stat.S_ISREG(after.st_mode) or after.st_mode & 0o077:
            raise OSError("observations store changed while it was made private")


_APP_ID = 0x464F4253  # FOBS


def _check_schema(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA application_id").fetchone()[0] != _APP_ID:
        raise sqlite3.DatabaseError("not an observation store")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not {"runs", "calls", "lost_calls"} <= tables:
        raise sqlite3.DatabaseError("incomplete observation store")


def _check_paths(path: Path, *, write: bool) -> None:
    if path.parent.resolve() != path.parent.absolute():
        raise OSError("linked observation directory")
    if write:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            _owner_private(Path(f"{path}{suffix}"), tighten=write)
        except FileNotFoundError:
            pass


def _initialize(path: Path) -> None:
    """Publish only a committed, closed store. A crashed initializer cannot poison the final path."""
    with tempfile.TemporaryDirectory(dir=path.parent) as stage:
        db = Path(stage) / DB_NAME
        with closing(sqlite3.connect(db, timeout=WRITE_TIMEOUT_S, isolation_level=None)) as conn:
            conn.executescript(f"BEGIN IMMEDIATE; PRAGMA application_id={_APP_ID};{SCHEMA_SQL} COMMIT;")
            _check_schema(conn)
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
        db.chmod(0o600)
        # Serialize first publishers only; never replace a concurrent winner or adopt orphaned journals.
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.lexists(path):
                if any(os.path.lexists(f"{path}{s}") for s in ("-wal", "-shm", "-journal")):
                    raise OSError("orphaned observation sidecar")
                db.rename(path)
        finally:
            os.close(fd)


def _open_rw(path: Path) -> sqlite3.Connection:
    _check_paths(path, write=True)
    if not os.path.lexists(path):
        _initialize(path)
    _owner_private(path)
    conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=rw", uri=True, timeout=WRITE_TIMEOUT_S, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _summary_row(summary: RunSummary) -> tuple[Any, ...]:
    values = summary.__dict__
    return tuple(values["key" if c == "run_key" else c] for c in _RUN_COLUMNS)


def _load_summary(conn: sqlite3.Connection, ctx: RunContext) -> RunSummary:
    row = conn.execute("SELECT * FROM runs WHERE run_key = ?", (ctx.key,)).fetchone()
    if row is None:
        return empty_summary(ctx)
    summary = valid_summary({**dict(row), "key": row["run_key"]})
    if summary is None or (summary.board, summary.task_id, summary.run_id, summary.workstream, summary.phase) != (
            ctx.board, ctx.task_id, ctx.run_id, ctx.workstream, ctx.phase):
        raise sqlite3.DatabaseError("damaged observation summary")
    return summary


def _insert_call(conn: sqlite3.Connection, ctx: RunContext, fact: CallFact, summary: RunSummary) -> RunSummary:
    key = ctx.key, request_digest(ctx.key, fact.request_id)
    values = (fact.ended_at, fact.duration, fact.output_tokens, fact.provider, fact.model, int(fact.output_ambiguous))
    cur = conn.execute("INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0) "
                       "ON CONFLICT(run_key, request_digest) DO NOTHING", (*key, *values))
    if cur.rowcount:
        recovered = conn.execute("DELETE FROM lost_calls WHERE run_key = ? AND request_digest = ?", key).rowcount
        return with_anomalies(fold_call(summary, fact), lost=-recovered)
    row = conn.execute("SELECT * FROM calls WHERE run_key = ? AND request_digest = ?", key).fetchone()
    old = valid_call(dict(row))
    if old is None:
        raise sqlite3.DatabaseError("damaged observation detail")
    if old.conflict or tuple(row)[2:-1] == values:
        return summary
    # Keep one request identity, but neither version's disputed measurements.
    conn.execute("UPDATE calls SET conflict=1, duration=NULL, output_tokens=NULL, output_ambiguous=0, "
                 "provider='mixed', model='mixed' WHERE run_key=? AND request_digest=?", key)
    return invalidate_call(summary, old)


def _fold_facts(conn: sqlite3.Connection, ctx: RunContext, facts: Iterable[CallFact], now: float,
                summary: RunSummary) -> RunSummary:
    for fact in facts:
        if eligible(fact, now, ctx):
            summary = _insert_call(conn, ctx, fact, summary)
    return summary


def _note_lost(conn: sqlite3.Connection, ctx: RunContext, lost: Iterable[LostEvent], now: float) -> int:
    """How many ``lost`` requests are newly lost: neither stored nor already counted lost for this run, nor past
    retention (a replay of an expired, possibly pruned, request is never evidence). Each key is dated by its call's
    end when known, so it expires with the call."""
    newly = 0
    for event in lost:
        if event.request_id is None or not eligible(event, now, ctx):
            continue
        digest = request_digest(ctx.key, event.request_id)
        if conn.execute("SELECT 1 FROM calls WHERE run_key = ? AND request_digest = ?", (ctx.key, digest)).fetchone():
            continue
        ended = loss_key_end(event, now, ctx)
        newly += conn.execute("INSERT OR IGNORE INTO lost_calls VALUES (?, ?, ?)", (ctx.key, digest, ended)).rowcount
    return newly


def prune_expired(conn: sqlite3.Connection, now: float, limit: int = PRUNE_BATCH) -> int:
    """Delete at most ``limit`` call rows and ``limit`` lost-request keys past retention (run summaries are kept)."""
    cur = conn.execute("DELETE FROM calls WHERE rowid IN (SELECT rowid FROM calls WHERE ended_at <= ? LIMIT ?)",
                       (now - RETENTION_S, limit))
    conn.execute("DELETE FROM lost_calls WHERE rowid IN (SELECT rowid FROM lost_calls WHERE ended_at <= ? LIMIT ?)",
                 (now - RETENTION_S, limit))
    return cur.rowcount


def record_calls(ctx: RunContext, facts: Iterable[CallFact], *, now: float, lost: Iterable[LostEvent] = (),
                 unclassified: int = 0, db_path: Optional[Path] = None) -> RunSummary:
    """Store ``facts`` for one attributed run, its ``lost`` primary calls (each request counted once, and
    only while it is not a stored call) and its ``unclassified`` evidence, folded into its summary in one transaction;
    raises `sqlite3.Error` / `OSError` on a locked, damaged or unwritable store (the caller keeps the loss)."""
    with closing(_open_rw(Path(db_path) if db_path is not None else observations_db_path())) as conn:
        _check_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            summary = _fold_facts(conn, ctx, facts, now, _load_summary(conn, ctx))
            summary = with_anomalies(summary, lost=_note_lost(conn, ctx, lost, now), unclassified=unclassified)
            if summary.calls or summary.lost or summary.unclassified:
                if valid_summary(summary.__dict__) is None:
                    raise sqlite3.DatabaseError("invalid observation summary")
                conn.execute(f"INSERT OR REPLACE INTO runs ({', '.join(_RUN_COLUMNS)}) "
                             f"VALUES ({', '.join('?' for _ in _RUN_COLUMNS)})", _summary_row(summary))
            prune_expired(conn, now)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return summary


# --- public read contract ---------------------------------------------------------------------------------------


def _open_ro(path: Path, *, immutable: bool) -> Optional[sqlite3.Connection]:
    """``mode=ro`` connection (`store_kanban.open_kanban_ro`, strict) or ``None`` when the store is absent; a
    symlink or non-regular file raises."""
    _check_paths(path, write=False)
    return open_kanban_ro(path, timeout=READ_TIMEOUT_S, strict=True, immutable=immutable)


@contextmanager
def _reader(path: Path) -> Iterator[Optional[sqlite3.Connection]]:
    with guarded_ro(path, lambda p, immutable: _open_ro(p, immutable=immutable)) as conn, read_snapshot(conn):
        if conn is not None:
            _check_schema(conn)
        yield conn


def read_run_summaries(run_keys: Iterable[str], *,
                       db_path: Optional[Path] = None) -> tuple[str, dict[str, RunSummary]]:
    """``(status, {run_key: RunSummary})`` for ``run_keys``, read-only: status ``ok``, ``missing`` (no store yet) or
    ``unavailable`` (unreadable or damaged store). Malformed rows are dropped, never coerced."""
    keys = sorted(set(run_keys))
    try:
        with _reader(Path(db_path) if db_path is not None else observations_db_path()) as conn:
            if conn is None:
                return "missing", {}
            rows = chunked_in_query(conn, "SELECT * FROM runs WHERE run_key IN ({placeholders})", keys) if keys else []
    except (sqlite3.Error, OSError):
        return "unavailable", {}
    found = (valid_summary({**dict(r), "key": r["run_key"]}) for r in rows)
    return "ok", {s.key: s for s in found if s is not None}


def read_run_calls(run_key: str, *, now: float,
                   db_path: Optional[Path] = None) -> tuple[str, Optional[RunSummary], list[CallRow]]:
    """``(call_state, summary, calls)`` for one run, read-only: calls past retention are never returned (even when
    not yet pruned); ``call_state`` is `observation.call_detail_state` (``unavailable`` on any store failure)."""
    try:
        with _reader(Path(db_path) if db_path is not None else observations_db_path()) as conn:
            if conn is None:
                return "unavailable", None, []
            run = conn.execute("SELECT * FROM runs WHERE run_key = ?", (run_key,)).fetchone()
            rows = conn.execute("SELECT * FROM calls WHERE run_key = ? AND ended_at > ? ORDER BY ended_at, rowid",
                                (run_key, now - RETENTION_S)).fetchall()
    except (sqlite3.Error, OSError):
        return "unavailable", None, []
    summary = valid_summary({**dict(run), "key": run["run_key"]}) if run is not None else None
    return checked_detail(summary, [valid_call(dict(r)) for r in rows], now)
