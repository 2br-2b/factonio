"""`trail.db` storage layer: schema + v1 -> v5 migration, bounded lock/retry budget, connections, row shape.

Patchable seams (`_connect`, `_open`, `_open_trail_ro`, `trail_db_path`, `_BUSY_TIMEOUT_MS`,
`_DURABLE_DEADLINE_S`, `_RETRY_ATTEMPTS`, ...) are read from the `trail` package facade at call time
(`facade()`), so `mock.patch("factonio.trail.<name>")` reaches every module of the package.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import stat
import sys
import threading
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable, Iterator, Optional, TypeVar

try:
    import fcntl
except ImportError:  # non-POSIX: fall back to the in-process lock plus retry
    fcntl = None  # type: ignore[assignment]

from ..config.config import (
    KANBAN_WORKSTREAM_COLUMN,
    PLUGIN_ID,
    StoreProblem,
    get_root_hermes_home_path,
    open_kanban_ro,
    resolve_kanban_db_path,
    sqlite_problem,
    store_health,
)
from ..foundation.vocabulary import StateUnknown, contains_holdout_reference, trail_phase_filter_values

SCHEMA_VERSION = "5"
DEFAULT_LIMIT = 100
MAX_LIMIT = 1000

BUSY_TIMEOUT_MS = 5000
RETRY_ATTEMPTS = 8
RETRY_BASE_DELAY = 0.02
RETRY_MAX_DELAY = 0.5
# Wall-clock cap for one durable operation (all retries, lock waits and busy waits together).
DURABLE_DEADLINE_S = 30.0
# Best-effort telemetry (milestone snapshot capture) must never stall the factory step it rides on.
BEST_EFFORT_BUDGET_S = 0.75
BEST_EFFORT_BUSY_TIMEOUT_MS = 100
LOCK_POLL_S = 0.01
INIT_LOCK = threading.Lock()
_T = TypeVar("_T")


def facade() -> ModuleType:
    """The `trail` package module, where every patchable seam is looked up at call time."""
    return sys.modules[__name__.rpartition(".")[0]]


@dataclass(frozen=True)
class _Budget:
    deadline: float
    busy_timeout_ms: int


_BUDGET: ContextVar[Optional[_Budget]] = ContextVar("factonio_trail_budget", default=None)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    workstream TEXT NOT NULL DEFAULT '',
    repo_slug TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT '',
    card_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'orchestrator',
    decision TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    result TEXT NOT NULL DEFAULT '',
    supersedes_id TEXT NULL REFERENCES decisions(id)
);

CREATE INDEX IF NOT EXISTS idx_decisions_repo_ts ON decisions(repo_slug, ts);
CREATE INDEX IF NOT EXISTS idx_decisions_card ON decisions(card_id);
CREATE INDEX IF NOT EXISTS idx_decisions_supersedes ON decisions(supersedes_id);

CREATE TRIGGER IF NOT EXISTS trg_decisions_no_update
BEFORE UPDATE ON decisions
BEGIN
    SELECT RAISE(ABORT, 'decisions is append-only: UPDATE is not allowed (log a superseding row instead)');
END;

CREATE TRIGGER IF NOT EXISTS trg_decisions_no_delete
BEFORE DELETE ON decisions
BEGIN
    SELECT RAISE(ABORT, 'decisions is append-only: DELETE is not allowed');
END;
"""

SNAPSHOT_INT_COLUMNS = (
    "workstreams_total",
    "cards_total",
    "cards_done",
    "cards_active",
    "cards_blocked",
    "code_pass",
    "code_reject",
    "code_inconclusive",
    "behavior_pass",
    "behavior_reject",
    "behavior_inconclusive",
    "escape_count",
    "verified_total",
    "rework_cards",
    "panels_total",
    "panels_pass",
    "panels_reject",
    "panels_inconclusive",
    "panels_pending",
    "panels_disagreements",
    "trail_decisions_total",
)
SNAPSHOT_REAL_COLUMNS = (
    "code_pass_rate",
    "behavior_pass_rate",
    "first_pass_rate",
    "escape_rate",
    "avg_runs_per_build_card",
    "median_define_s",
    "median_design_s",
    "median_build_s",
    "median_verify_code_s",
    "median_verify_behavior_s",
)
# Physical column order of `metric_snapshots` (and the key order of returned snapshot rows).
SNAPSHOT_COLUMNS = (
    "id",
    "ts",
    "source",
    "range_key",
    "repo_slug",
    "workstream",
    "workstreams_total",
    "cards_total",
    "cards_done",
    "cards_active",
    "cards_blocked",
    "code_pass",
    "code_reject",
    "code_inconclusive",
    "code_pass_rate",
    "behavior_pass",
    "behavior_reject",
    "behavior_inconclusive",
    "behavior_pass_rate",
    "first_pass_rate",
    "escape_count",
    "verified_total",
    "escape_rate",
    "rework_cards",
    "avg_runs_per_build_card",
    "median_define_s",
    "median_design_s",
    "median_build_s",
    "median_verify_code_s",
    "median_verify_behavior_s",
    "panels_total",
    "panels_pass",
    "panels_reject",
    "panels_inconclusive",
    "panels_pending",
    "panels_disagreements",
    "trail_decisions_total",
    "payload_json",
)
# Schema-v2 `metric_snapshots` column -> its canonical schema-v3 name (renamed in place by `_migrate`; projected on
# read-only queries of a store that has not been migrated yet).
SNAPSHOT_LEGACY_COLUMNS: dict[str, str] = {
    "diff_pass": "code_pass",
    "diff_reject": "code_reject",
    "diff_inconclusive": "code_inconclusive",
    "diff_pass_rate": "code_pass_rate",
    "blackbox_pass": "behavior_pass",
    "blackbox_reject": "behavior_reject",
    "blackbox_inconclusive": "behavior_inconclusive",
    "blackbox_pass_rate": "behavior_pass_rate",
    "avg_runs_per_implement_card": "avg_runs_per_build_card",
    "median_implement_s": "median_build_s",
    "median_verify_diff_s": "median_verify_code_s",
    "median_verify_blackbox_s": "median_verify_behavior_s",
}
SNAPSHOT_KPI_COLUMNS = tuple(c for c in SNAPSHOT_COLUMNS if c in SNAPSHOT_INT_COLUMNS or c in SNAPSHOT_REAL_COLUMNS)


def _snapshot_column_ddl(name: str) -> str:
    if name == "id":
        return "id TEXT PRIMARY KEY"
    if name == "ts":
        return "ts TEXT NOT NULL"
    if name == "source":
        return "source TEXT NOT NULL DEFAULT 'manual'"
    if name == "range_key":
        return "range_key TEXT NOT NULL DEFAULT 'all'"
    if name in ("repo_slug", "workstream"):
        return f"{name} TEXT NOT NULL DEFAULT ''"
    if name == "payload_json":
        return "payload_json TEXT NOT NULL DEFAULT '{}'"
    if name in SNAPSHOT_INT_COLUMNS:
        return f"{name} INTEGER NOT NULL DEFAULT 0"
    return f"{name} REAL NULL"


# Applied in one transaction by the v1 -> v4 migration; every statement is idempotent. The `(workstream, ts)` indexes
# are created by `_rename_legacy_workstream_columns` (after a pre-v4 `tenant` column is renamed), never here or in
# `SCHEMA_SQL`, which run before that rename.
MIGRATION_V2_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS metric_snapshots (\n    "
    + ",\n    ".join(_snapshot_column_ddl(c) for c in SNAPSHOT_COLUMNS)
    + "\n)",
    "CREATE INDEX IF NOT EXISTS idx_metric_snapshots_ts ON metric_snapshots(ts)",
    "CREATE INDEX IF NOT EXISTS idx_metric_snapshots_repo_ts ON metric_snapshots(repo_slug, ts)",
    "CREATE INDEX IF NOT EXISTS idx_metric_snapshots_source_ts ON metric_snapshots(source, ts)",
    """CREATE TRIGGER IF NOT EXISTS trg_metric_snapshots_no_update
BEFORE UPDATE ON metric_snapshots
BEGIN
    SELECT RAISE(ABORT, 'metric_snapshots is append-only: UPDATE is not allowed');
END""",
    """CREATE TRIGGER IF NOT EXISTS trg_metric_snapshots_no_delete
BEFORE DELETE ON metric_snapshots
BEGIN
    SELECT RAISE(ABORT, 'metric_snapshots is append-only: DELETE is not allowed');
END""",
)
MIGRATION_V2_SQL = ";\n\n".join(MIGRATION_V2_STATEMENTS) + ";\n"

# Schema v5: append-only `decision_idempotency` (SHA-256 digests only: raw client keys and payloads never persist).
MIGRATION_V5_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS decision_idempotency (
    key_hash TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    decision_id TEXT NOT NULL REFERENCES decisions(id),
    created_at TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_decision_idempotency_decision ON decision_idempotency(decision_id)",
    """CREATE TRIGGER IF NOT EXISTS trg_decision_idempotency_no_update
BEFORE UPDATE ON decision_idempotency
BEGIN
    SELECT RAISE(ABORT, 'decision_idempotency is append-only: UPDATE is not allowed');
END""",
    """CREATE TRIGGER IF NOT EXISTS trg_decision_idempotency_no_delete
BEFORE DELETE ON decision_idempotency
BEGIN
    SELECT RAISE(ABORT, 'decision_idempotency is append-only: DELETE is not allowed');
END""",
)

# Pre-v4 name of the Workstream column of `decisions` and `metric_snapshots` (read-only compatibility only).
LEGACY_WORKSTREAM_COLUMN = "tenant"
WORKSTREAM_TABLES = ("decisions", "metric_snapshots")

COLUMNS = (
    "id",
    "ts",
    "workstream",
    "repo_slug",
    "phase",
    "card_id",
    "actor",
    "decision",
    "why",
    "evidence_json",
    "result",
    "supersedes_id",
)


def trail_db_path() -> Path:
    """Location of the decision trail store (always under the root HERMES_HOME)."""
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / "trail.db"


def iso(dt: datetime) -> str:
    # Explicit padding: strftime("%Y") drops leading zeros for years < 1000 on some platforms.
    utc = dt.astimezone(timezone.utc)
    return (
        f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}"
        f"T{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}.{utc.microsecond:06d}Z"
    )


def now_iso() -> str:
    return iso(datetime.now(timezone.utc))


def parse_iso(value: str) -> datetime:
    """Parse ISO-8601 as an aware UTC datetime; ``ValueError`` for anything unrepresentable."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        # Offsets at 0001-01-01 / 9999-12-31 fall outside datetime's range once shifted to UTC.
        return dt.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError(f"timestamp {value!r} is out of range in UTC") from None


def _is_transient(exc: BaseException) -> bool:
    """SQLITE_BUSY / SQLITE_LOCKED surface as OperationalError; corruption never does."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class TrailUnavailable(StateUnknown, sqlite3.OperationalError):
    """``state_unknown`` from the Trail store itself: `trail.db` is missing, unreadable (read-only, or a lock that did
    not clear) or corrupt. Still a ``sqlite3.OperationalError`` (never a ``ValueError``), so callers that map a Trail
    failure (``503``, best effort) keep doing so."""


def _store_failure(exc: BaseException) -> bool:
    """A failure of the store, not of the request: I/O, locks, read-only, or a file that is not a database."""
    return isinstance(exc, (OSError, sqlite3.OperationalError)) or type(exc) is sqlite3.DatabaseError


store_problem = sqlite_problem  # what a store failure says about the SQLite file (one classifier)


@contextmanager
def store_errors(workstream: Optional[str] = None) -> Iterator[None]:
    """Turn a store failure inside into `TrailUnavailable` naming `trail.db` and what is wrong with it: the one place
    Trail store errors become ``state_unknown``. Request errors (``ValueError``, constraint violations) pass."""
    try:
        yield
    except StateUnknown:
        raise
    except Exception as exc:
        if not _store_failure(exc):
            raise
        name = resolve_db_path(None).name
        detail = "" if isinstance(exc, StoreProblem) else f" ({exc})"
        raise TrailUnavailable(f"the Decision Trail {name} is {store_problem(exc)}{detail}", workstream) from exc


def _locked(what: str) -> sqlite3.OperationalError:
    # Phrased like SQLITE_BUSY so callers and `_is_transient` treat it as lock contention.
    return sqlite3.OperationalError(f"database is locked ({what})")


@contextmanager
def _deadline_scope(seconds: float, busy_timeout_ms: int) -> Iterator[_Budget]:
    """Bound every trail.db lock/busy wait in this context; an enclosing tighter budget wins."""
    outer = _BUDGET.get()
    budget = _Budget(time.monotonic() + max(0.0, seconds), max(1, int(busy_timeout_ms)))
    if outer is not None:
        budget = _Budget(min(outer.deadline, budget.deadline), min(outer.busy_timeout_ms, budget.busy_timeout_ms))
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        _BUDGET.reset(token)


def best_effort(seconds: float = BEST_EFFORT_BUDGET_S) -> Any:
    """Context manager: trail.db access inside gives up (``database is locked``) after ``seconds``.

    Used by optional telemetry so a held `trail.db.lock` or a long SQLite write transaction
    degrades to a skipped snapshot instead of stalling a merge, panel consensus or retro log.
    """
    return _deadline_scope(seconds, BEST_EFFORT_BUSY_TIMEOUT_MS)


def trail_writable(db_path: Optional[Path] = None) -> bool:
    """Whether ``trail.db`` accepts a write now: a no-op ``DELETE`` in a rolled-back write transaction under
    `best_effort` (a held lock or read-only store is ``False``); never appends a row."""
    try:
        with best_effort():
            conn = facade()._connect(db_path, retry=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM decisions WHERE 0")
                conn.rollback()
            finally:
                conn.close()
    except (sqlite3.Error, OSError):
        return False
    return True


def _remaining() -> float:
    budget = _BUDGET.get()
    return float("inf") if budget is None else budget.deadline - time.monotonic()


def busy_timeout_ms() -> int:
    """SQLite busy wait for the next statement: the budget's cap, clipped to the time left.

    The budget bounds *waiting on locks*, not uncontended work. Once it is spent (e.g. a cold
    WAL switch + schema creation on a slow CI disk), statements still run with a 1 ms busy wait,
    so an uncontended store succeeds while a held lock fails fast as ``database is locked``.
    """
    budget = _BUDGET.get()
    if budget is None:
        return facade()._BUSY_TIMEOUT_MS
    remaining_ms = int(_remaining() * 1000)
    return max(1, min(budget.busy_timeout_ms, remaining_ms))


def with_retry(op: Callable[[], _T], *, workstream: Optional[str] = None) -> _T:
    """Run ``op``, retrying transient lock contention with jittered exponential backoff.

    The single retry loop for an operation: ``op`` itself must not retry. Attempts are capped by
    `_RETRY_ATTEMPTS` and by a wall-clock deadline (the active budget, else `_DURABLE_DEADLINE_S`)
    that also bounds every lock and busy wait inside ``op``. A store failure left after the retries is
    `TrailUnavailable` (``state_unknown`` for ``workstream``).
    """
    seams = facade()
    attempts = seams._RETRY_ATTEMPTS
    with store_errors(workstream), _deadline_scope(seams._DURABLE_DEADLINE_S, seams._BUSY_TIMEOUT_MS):
        delay = RETRY_BASE_DELAY
        for attempt in range(attempts):
            try:
                return op()
            except sqlite3.OperationalError as exc:
                if not _is_transient(exc) or attempt == attempts - 1:
                    raise
                pause = delay * (0.5 + random.random())
                if pause >= _remaining():
                    raise
                time.sleep(pause)
                delay = min(delay * 2, RETRY_MAX_DELAY)
    raise AssertionError("unreachable")


@contextmanager
def _init_guard(path: Path) -> Iterator[None]:
    """Serialize WAL switch + schema creation across threads and (on POSIX) processes.

    Switching a fresh file to WAL needs an exclusive lock and SQLite does not always
    invoke the busy handler for it, so racing first writers would otherwise fail fast.
    Both locks are polled only until the active deadline, never waited on indefinitely.
    """
    remaining = _remaining()
    if not INIT_LOCK.acquire(timeout=-1 if remaining == float("inf") else max(0.0, remaining)):
        raise _locked("trail.db init lock timeout")
    try:
        if fcntl is None:
            yield
            return
        with open(path.with_name(path.name + ".lock"), "a") as fh:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = _remaining()
                    if remaining <= 0:
                        raise _locked("trail.db.lock timeout") from None
                    time.sleep(min(LOCK_POLL_S, remaining))
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        INIT_LOCK.release()


def _schema_version(conn: sqlite3.Connection) -> int:
    """Stored `schema_meta.schema_version` as an integer; missing or unparseable is ``0``."""
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    try:
        return int(str(row[0]).strip()) if row is not None else 0
    except (TypeError, ValueError):
        return 0


def workstream_column(conn: sqlite3.Connection, table: str) -> str:
    """The physical Workstream column of ``table``: ``workstream``, or ``tenant`` on a pre-v4 store that a read-only
    query must read without migrating it."""
    present = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    return LEGACY_WORKSTREAM_COLUMN if LEGACY_WORKSTREAM_COLUMN in present and "workstream" not in present else "workstream"


def row_workstream(row: Any) -> Any:
    """A `decisions` / `metric_snapshots` row's (or row mapping's) Workstream, whichever schema era selected it."""
    return row["workstream"] if "workstream" in row.keys() else row[LEGACY_WORKSTREAM_COLUMN]


def _rename_legacy_snapshot_columns(conn: sqlite3.Connection) -> None:
    present = {str(row[1]) for row in conn.execute("PRAGMA table_info(metric_snapshots)")}
    for legacy, canonical in SNAPSHOT_LEGACY_COLUMNS.items():
        if legacy in present and canonical not in present:
            conn.execute(f"ALTER TABLE metric_snapshots RENAME COLUMN {legacy} TO {canonical}")


def _rename_legacy_workstream_columns(conn: sqlite3.Connection) -> None:
    for table in WORKSTREAM_TABLES:
        if workstream_column(conn, table) == LEGACY_WORKSTREAM_COLUMN:
            conn.execute(f"ALTER TABLE {table} RENAME COLUMN {LEGACY_WORKSTREAM_COLUMN} TO workstream")
        conn.execute(f"DROP INDEX IF EXISTS idx_{table}_{LEGACY_WORKSTREAM_COLUMN}_ts")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_workstream_ts ON {table}(workstream, ts)")


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring the store up to `SCHEMA_VERSION` (v1 -> v2 -> v3 -> v4 -> v5) atomically; never downgrade a newer store.

    v3 renames the schema-v2 `metric_snapshots` KPI columns to their canonical names and v4 renames the pre-v4
    `tenant` column of `decisions` and `metric_snapshots` to `workstream`, both in place (rows and the append-only
    triggers are preserved); v5 adds the append-only `decision_idempotency` table."""
    target = int(SCHEMA_VERSION)
    if _schema_version(conn) >= target:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-read under the write lock: another (non-flock) writer may have migrated meanwhile.
        if _schema_version(conn) < target:
            for stmt in MIGRATION_V2_STATEMENTS:
                conn.execute(stmt)
            _rename_legacy_snapshot_columns(conn)
            _rename_legacy_workstream_columns(conn)
            for stmt in MIGRATION_V5_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                """
                INSERT INTO schema_meta(key, value, updated_at) VALUES ('schema_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (SCHEMA_VERSION, now_iso()),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _initialized(conn: sqlite3.Connection) -> bool:
    """Already WAL at the current schema version: no exclusive init step (or init lock) needed."""
    try:
        wal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        return wal and _schema_version(conn) >= int(SCHEMA_VERSION)
    except sqlite3.OperationalError as exc:
        if _is_transient(exc):
            raise
        return False  # e.g. no schema_meta table yet


_TRAIL_TABLES = ("schema_meta", "decisions")
_DECISION_COLUMNS = ("id", "ts", "decision", "evidence_json")
_VERSIONED_TABLES = (("metric_snapshots", 2), ("decision_idempotency", 5))


def _schema_problem(conn: sqlite3.Connection) -> Optional[str]:
    """The Decision Trail schema a store's own ``schema_version`` promises, beyond `_TRAIL_TABLES`: its versioned
    tables and a Workstream column (``tenant`` before v4). An older, complete schema is healthy (writers
    migrate it in place, `docs/compatibility.md`); an incomplete one is not."""
    version = _schema_version(conn)  # 0 when unrecorded: the oldest stores, migrated in place like the rest
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    gaps = [f"no {table} table" for table, since in _VERSIONED_TABLES
            if since <= version <= int(SCHEMA_VERSION) and table not in names]  # a newer store's schema is its own
    if not {"workstream", "tenant"} & {str(r[1]) for r in conn.execute("PRAGMA table_info(decisions)")}:
        gaps.append("table decisions has no workstream column")
    return f"incomplete ({'; '.join(gaps)})" if gaps else None


def trail_health(path: Path, *, write_probe: bool = True) -> Optional[str]:
    """What is wrong with `trail.db` at ``path`` (`store_kanban.store_health`: missing, unreadable, read-only, locked,
    corrupt, or without the complete current schema), ``None`` when it is healthy. Never creates or changes it."""
    return store_health(path, tables=_TRAIL_TABLES, columns={"decisions": _DECISION_COLUMNS}, check=_schema_problem,
                        busy_s=busy_timeout_ms() / 1000, write_probe=write_probe)


def open_store(path: Path, *, create: bool = False) -> sqlite3.Connection:
    """One read-write connection (WAL, busy timeout, FKs) to an existing `trail.db` with a complete schema
    (`trail_health`; ``mode=rw``: never created or initialized, a complete older schema migrated in place; otherwise
    ``FileNotFoundError`` or a `StoreProblem`). ``create=True`` (`bootstrap_store`, test fixtures) also creates and
    initializes it."""
    busy_ms = busy_timeout_ms()
    if not create and not trail_db_exists(path):
        raise FileNotFoundError(f"no such file: {path.name}")
    target, uri = (str(path), False) if create else (f"{path.resolve().as_uri()}?mode=rw", True)
    conn = sqlite3.connect(target, uri=uri, timeout=busy_ms / 1000)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        if not create:
            problem = store_health(path, tables=_TRAIL_TABLES, columns={"decisions": _DECISION_COLUMNS},
                                   check=_schema_problem, busy_s=busy_ms / 1000, write_probe=False)
            if problem is not None:
                raise StoreProblem(path.name, problem)
            if _schema_version(conn) < int(SCHEMA_VERSION):
                with _init_guard(path):
                    _migrate(conn)  # a complete older schema, migrated in place; never an initialization
            return conn
        if _initialized(conn):
            return conn
        with _init_guard(path):
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA_SQL)
            _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def connect(db_path: Optional[Path] = None, *, retry: bool = True, create: bool = False) -> sqlite3.Connection:
    """Open an existing trail store with WAL, busy timeout, and FK enforcement (`open_store`; ``create=True``:
    creating it if needed). Only Workstream start creates `trail.db`, through `bootstrap_store`.

    Pass ``retry=False`` from inside an operation that already runs under `with_retry`.
    """
    seams = facade()
    path = Path(db_path) if db_path is not None else seams.trail_db_path()
    if not create:
        return with_retry(lambda: seams._open(path, create=False)) if retry else seams._open(path, create=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    return with_retry(lambda: seams._open(path, create=True)) if retry else seams._open(path, create=True)


def require_board_history(conn: sqlite3.Connection, workstream: str) -> None:
    """`TrailUnavailable` when ``workstream`` has no row on ``conn`` but Cards on the board (in any status): its
    Trail history is lost, and a first row written now (a note) would make that unknown state read as known."""
    col = workstream_column(conn, "decisions")
    if conn.execute(f"SELECT 1 FROM decisions WHERE {col} = ? LIMIT 1", (workstream,)).fetchone() is not None:
        return
    board = open_kanban_ro(resolve_kanban_db_path(), strict=True)
    if board is None:
        return
    with closing(board):
        cards = board.execute(f"SELECT 1 FROM tasks WHERE {KANBAN_WORKSTREAM_COLUMN} = ? LIMIT 1", (workstream,))
        if cards.fetchone() is not None:
            raise TrailUnavailable(f"workstream {workstream!r} has Cards but no Decision Trail entries; a note cannot "
                                   "stand in for its lost history", workstream)


def _remove_store(path: Path, *, init_lock: bool = False) -> None:
    for name in (path.name, f"{path.name}-wal", f"{path.name}-shm", f"{path.name}-journal",
                 *((f"{path.name}.lock",) if init_lock else ())):
        try:
            path.with_name(name).unlink()
        except FileNotFoundError:
            pass


def bootstrap_store(path: Optional[Path] = None) -> tuple[int, int]:
    """Create `trail.db` (fresh install only: the caller established that none exists and nothing was lost) as an
    initialized, empty store that appears atomically, never half-built; returns its ``(st_dev, st_ino)`` for
    `discard_bootstrap`. ``FileExistsError`` when one appeared meanwhile (left as is)."""
    target = resolve_db_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".{target.name}.bootstrap-{os.getpid()}-{threading.get_ident()}")
    _remove_store(staging, init_lock=True)
    try:
        open_store(staging, create=True).close()  # the last close checkpoints the WAL into the file
        os.link(staging, target)
        st = os.stat(target)
        return st.st_dev, st.st_ino
    finally:
        _remove_store(staging, init_lock=True)


def discard_bootstrap(identity: tuple[int, int], path: Optional[Path] = None) -> bool:
    """Remove the `trail.db` `bootstrap_store` created when it is still that file and holds no row (a start that did
    not record its entry leaves no store behind); ``True`` when removed. Any other store is left alone.
    shortcut: a writer that opened the empty store just before the unlink appends into the removed file; only start
    knows the store exists this early, upgrade to an unlink under every writer's lock if that ever changes."""
    target = resolve_db_path(path)
    try:
        st = os.stat(target)
        if (st.st_dev, st.st_ino) != identity:
            return False
        with closing(sqlite3.connect(f"{target.resolve().as_uri()}?mode=rw", uri=True,
                                     timeout=busy_timeout_ms() / 1000)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute("SELECT 1 FROM decisions LIMIT 1").fetchone() is not None:
                    return False
                _remove_store(target)
            finally:
                conn.rollback()
        return True
    except (OSError, sqlite3.Error):
        return False


def open_trail_ro(path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    # mode=ro: never creates trail.db, never migrates it, never takes a write lock (immutable: `sqlite_idle` callers).
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(f"{uri}&immutable=1" if immutable else uri, uri=True, timeout=facade()._BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    return conn


def query_trail_ro(path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    """Read-only `trail.db` handle for every query path: never creates, migrates, or write-locks it
    (``immutable=1`` only for an idle store whose caller fails closed on a change, see `store_kanban.sqlite_idle`)."""
    seams = facade()
    conn = seams._open_trail_ro(path, immutable=True) if immutable else seams._open_trail_ro(path)
    try:
        # Budget-aware like `open_store`: best-effort telemetry reads give up fast on a held lock.
        conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms()}")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def read_trail_snapshot(conn: Optional[sqlite3.Connection]) -> Iterator[None]:
    """Hold one deferred read transaction on ``conn`` so paired reads see one committed `trail.db` revision.

    Always rolled back on exit (reads only); a ``None`` connection or one already in a transaction is a no-op.
    """
    if conn is None or conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def trail_db_exists(path: Path) -> bool:
    """``False`` only when `trail.db` is genuinely absent; ``True`` for a regular file (symlinks followed).

    Anything else that exists there (directory, FIFO, dangling symlink) raises ``OSError`` so read paths fail
    closed instead of reading an unusable store as an empty one.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError("trail.db is not a regular file")
    return True


def resolve_db_path(db_path: Optional[Path]) -> Path:
    """``db_path`` as a `Path`, else the (patchable) default `trail_db_path()`."""
    return Path(db_path) if db_path is not None else facade().trail_db_path()


def resolve_repo_slug(repo: Optional[str]) -> str:
    """Map a registered `owner/repo` (or slug) to its slug; fall back to the raw value."""
    raw = str(repo or "").strip()
    if not raw:
        return ""
    try:
        from ..config.config import get_repo

        entry = get_repo(raw)
        if entry and entry.get("slug"):
            return str(entry["slug"])
    except Exception:
        pass
    return raw


def clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, value))


def decode_evidence(evidence_json: Any) -> dict[str, Any]:
    """A row's public ``evidence`` (`row_to_dict`): its decoded `evidence_json` object, a non-object wrapped as
    ``{"value": ...}``, ``{}`` when blank or malformed."""
    try:
        evidence = json.loads(evidence_json or "{}")
    except ValueError:
        evidence = {}
    return evidence if isinstance(evidence, dict) else {"value": evidence}


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Public row shape; key order follows the documented `/trail` API contract."""
    out: dict[str, Any] = {}
    for key in COLUMNS:
        if key == "evidence_json":
            out["evidence"] = decode_evidence(row["evidence_json"])
        elif key == "workstream":
            out[key] = row_workstream(row)
        else:
            out[key] = row[key]
    return out


def _superseded_by_map(conn: sqlite3.Connection, ids: Iterable[str]) -> dict[str, list[str]]:
    id_list = [i for i in ids if i]
    mapping: dict[str, list[str]] = {i: [] for i in id_list}
    if not id_list:
        return mapping
    for start in range(0, len(id_list), 500):
        chunk = id_list[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"SELECT id, supersedes_id FROM decisions WHERE supersedes_id IN ({placeholders}) ORDER BY ts ASC, rowid ASC",
            chunk,
        ).fetchall():
            mapping.setdefault(r["supersedes_id"], []).append(r["id"])
    return mapping


def enrich(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    items = [row_to_dict(r) for r in rows]
    sup = _superseded_by_map(conn, (d["id"] for d in items))
    for d in items:
        d["superseded_by"] = sup.get(d["id"], [])
        d["is_superseded"] = bool(d["superseded_by"])
    return items


# --- shared `decisions` WHERE builder (queries, summaries, audit) -------------------------------

# Routine machine ticks the `key` signal folds away (a human, superseding or failing row is never routine).
_ROUTINE_DECISIONS = ("change_gate", "pr_gate", "bootstrap_verify")  # pr_gate: historical read-only name
_KEY_EXEMPT_PHASES = ("escape", "retro")
_KEY_EXEMPT_RESULTS = ("proof_failed", "product_regression", "error", "refused", "escalated")
_ATTENTION_PHASES = ("escape", "watchdog")
_ATTENTION_RESULTS = (
    "reject", "blocked", "escalated", "needs_input", "inconclusive", "conflict", "proof_failed", "refused",
    "error", "stalled", "dead_worker", "stop_the_line", "product_regression", "changes_requested", "fix_incomplete",
    "fail",
)


def _sql_list(values: Iterable[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _routine_sql(a: str) -> str:
    """Routine machine tick (`change_gate` / `bootstrap_verify` polls): never human, superseding or failing."""
    return (
        f"(lower(trim({a}decision)) IN ({_sql_list(_ROUTINE_DECISIONS)})"
        f" AND lower(trim({a}actor)) != 'human' AND {a}supersedes_id IS NULL"
        f" AND lower(trim({a}phase)) NOT IN ({_sql_list(_KEY_EXEMPT_PHASES)})"
        f" AND lower(trim({a}result)) NOT IN ({_sql_list(_KEY_EXEMPT_RESULTS)}))"
    )


def _append_scalar_filters(
    where: list[str],
    params: list[Any],
    a: str,
    *,
    workstream: Optional[str],
    repo: Optional[str],
    phase: Optional[str],
    card_id: Optional[str],
    since: Optional[str],
    actor: Optional[str],
    workstream_col: str,
) -> None:
    if workstream:
        where.append(f"{a}{workstream_col} = ?")
        params.append(str(workstream).strip())
    if repo:
        raw = str(repo).strip()
        slug = resolve_repo_slug(raw)
        where.append(f"{a}repo_slug IN (?, ?)")
        params.extend([slug, raw])
    if phase:
        # Canonical and legacy spellings (`build` / `implement`, ...) are one read filter.
        values = trail_phase_filter_values(str(phase))
        where.append(f"{a}phase = ?" if len(values) == 1 else f"{a}phase IN ({', '.join('?' for _ in values)})")
        params.extend(values)
    if card_id:
        where.append(f"{a}card_id = ?")
        params.append(str(card_id).strip())
    if since:
        where.append(f"{a}ts >= ?")
        params.append(since)
    if actor and actor.strip():
        where.append(f"{a}actor = ?")
        params.append(actor.strip())


def _append_signal_filter(
    where: list[str],
    params: list[Any],
    a: str,
    active: str,
    signal: Optional[str],
    attention_ids: Optional[tuple[list[str], list[str]]],
) -> None:
    if signal == "key":
        where.append(f"NOT {_routine_sql(a)}")
    elif signal == "attention":
        # Evidence findings always surface; routine polls never bury real escalations, escapes and failures.
        evidence_ids, escalation_ids = attention_ids or ([], [])
        where.append(
            f"({active} AND ({a}id IN (SELECT value FROM json_each(?))"
            f" OR (NOT {_routine_sql(a)} AND ({a}id IN (SELECT value FROM json_each(?))"
            f" OR lower(trim({a}phase)) IN ({_sql_list(_ATTENTION_PHASES)})"
            f" OR lower(trim({a}result)) IN ({_sql_list(_ATTENTION_RESULTS)})))))"
        )
        params.extend([json.dumps(evidence_ids), json.dumps(escalation_ids)])


def filter_sql(
    *,
    workstream: Optional[str],
    repo: Optional[str],
    phase: Optional[str],
    card_id: Optional[str],
    since: Optional[str],
    alias: str = "",
    actor: Optional[str] = None,
    q: Optional[str] = None,
    signal: Optional[str] = None,
    include_superseded: Optional[bool] = None,
    attention_ids: Optional[tuple[list[str], list[str]]] = None,
    workstream_col: str = "workstream",
) -> tuple[str, list[Any]]:
    """``(WHERE clause, params)`` over `decisions`; ``workstream_col`` is the store's `workstream_column`."""
    a = f"{alias}." if alias else ""
    # Correlated subqueries need the outer table spelled out: a bare `id` would bind to the inner alias.
    outer = alias or "decisions"
    where: list[str] = []
    params: list[Any] = []
    _append_scalar_filters(
        where, params, a, workstream=workstream, repo=repo, phase=phase, card_id=card_id, since=since, actor=actor,
        workstream_col=workstream_col,
    )
    if isinstance(q, str) and contains_holdout_reference(q.strip()):
        # Barrier oracle guard: a search naming holdout must not reveal which rows were redacted.
        # Every other `q` is matched in Python on decoded public text (`public_match`), never via SQL LIKE.
        where.append("0")
    active = f"NOT EXISTS (SELECT 1 FROM decisions s_ WHERE s_.supersedes_id = {outer}.id)"
    if include_superseded is False:
        where.append(active)
    _append_signal_filter(where, params, a, active, signal, attention_ids)
    return (" WHERE " + " AND ".join(where)) if where else "", params
