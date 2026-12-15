"""`summaries.db` I/O shell: a WAL SQLite cache + durable queue of opt-in `factonio_summary` results.

Lives at `<root HERMES_HOME>/plugin-data/factonio/summaries.db`, separate from the append-only `trail.db`.
Readers open it `?mode=ro` (never creating it). Every exported call fails closed (empty / ``None`` / ``False``)
on a missing, unreadable, directory or corrupt store instead of raising `sqlite3.Error` / `OSError`. Writers
serialize first-use schema init on a `summaries.db.lock` sidecar `flock` with a bounded wait; caller-thread
writes (`enqueue_summary`, `put_ready_sync`) use `CALLER_BUSY_TIMEOUT_MS` so contention fails fast. Rows are
keyed by `PRIMARY KEY (kind, entity_key, input_digest)` so enqueues are idempotent `INSERT OR IGNORE`s.
The DB path is looked up through the `summaries` facade at call time (`summaries.summaries_db_path`).
"""

from __future__ import annotations

import functools
import hashlib
import logging
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, ParamSpec, TypeVar, cast

try:
    import fcntl
except ImportError:  # non-POSIX: the in-process lock alone serializes init
    fcntl = None  # type: ignore[assignment]

from ..config.config import PLUGIN_ID, get_root_hermes_home_path
from ..foundation.store_kanban import sqlite_idle
from . import core

logger = logging.getLogger(__name__)

DB_NAME = "summaries.db"
BUSY_TIMEOUT_MS = 5000  # background drainer writes
CALLER_BUSY_TIMEOUT_MS = 50  # caller-thread writes: lock and SQLite contention waits
CLAIM_LEASE_S = 60.0
_LOCK_POLL_S = 0.005
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()  # resolved DB paths whose schema this process has already ensured

_P = ParamSpec("_P")
_R = TypeVar("_R")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS summaries (
    kind TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    input_digest TEXT NOT NULL,
    repo_slug TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready', 'failed')),
    input_json TEXT NOT NULL,
    output_json TEXT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    claimed_until REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (kind, entity_key, input_digest)
);
CREATE INDEX IF NOT EXISTS idx_summaries_due ON summaries(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_summaries_entity ON summaries(kind, entity_key, updated_at);
"""


def facade() -> ModuleType:
    """The `summaries` package module, where the patchable `summaries_db_path` seam is looked up."""
    return sys.modules[__name__.rpartition(".")[0]]


def summaries_db_path() -> Path:
    """Location of the summary cache (always under the root HERMES_HOME)."""
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / DB_NAME


def resolve_db_path(db_path: Optional[Path]) -> Path:
    return Path(db_path) if db_path is not None else Path(facade().summaries_db_path())


def _now(now: Optional[float]) -> float:
    return time.time() if now is None else float(now)


def fail_closed(default: Any) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Turn storage failures (`sqlite3.Error`, `OSError`) into ``default``; input `ValueError`s still raise."""
    def wrap(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(fn)
        def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            try:
                return fn(*args, **kwargs)
            except (OSError, sqlite3.Error) as exc:
                logger.debug("summaries.db %s failed: %s", fn.__name__, exc)
                return cast(_R, default)
        return guarded
    return wrap


# --- read-only side ---------------------------------------------------------------------------------


def open_summaries_ro(path: Path) -> Optional[sqlite3.Connection]:
    """``mode=ro`` connection, or ``None`` when the file is absent, not a regular file, or will not open. An idle
    store (`sqlite_idle`) opens ``immutable=1`` so a read leaves no ``-wal`` / ``-shm`` behind.

    shortcut: an immutable read racing a checkpoint may misread these best-effort names / summaries for that one
    response (the next request re-keys on the changed file); pin a read snapshot if they ever gate a decision."""
    try:
        if not path.is_file():
            return None
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(f"{uri}&immutable=1" if sqlite_idle(path) else uri, uri=True,
                               timeout=BUSY_TIMEOUT_MS / 1000)
    except (OSError, sqlite3.Error):
        return None
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _reading(db_path: Optional[Path]) -> Iterator[Optional[sqlite3.Connection]]:
    conn = open_summaries_ro(resolve_db_path(db_path))
    try:
        yield conn
    finally:
        if conn is not None:
            conn.close()


def _load_persisted(text: Any) -> Any:
    """A persisted JSON column decoded strictly, or ``None`` when it is absent, malformed or too deeply nested."""
    try:
        return core.loads_strict(text)
    except (TypeError, ValueError, RecursionError):
        return None


def _decode(kind: str, output_json: Any) -> Any:
    return core.sanitize_served_entry(kind, _load_persisted(output_json))


_KEY_CHUNK = 500


def _ready_rows(conn: sqlite3.Connection, kind: str, keys: Optional[list[str]]) -> list[sqlite3.Row]:
    """`ready` rows of ``kind`` (all, or those in ``keys`` in chunks of `_KEY_CHUNK`), oldest first."""
    sql = ("SELECT entity_key, output_json, input_json, created_at, updated_at FROM summaries "
           "WHERE kind = ? AND status = 'ready'")
    if keys is None:
        return conn.execute(sql + " ORDER BY updated_at ASC", (kind,)).fetchall()
    rows: list[sqlite3.Row] = []
    for start in range(0, len(keys), _KEY_CHUNK):
        chunk = keys[start:start + _KEY_CHUNK]
        rows += conn.execute(sql + f" AND entity_key IN ({', '.join('?' * len(chunk))})", (kind, *chunk)).fetchall()
    return sorted(rows, key=lambda r: r["updated_at"])


def read_ready(kind: str, entity_keys: Optional[Iterable[str]] = None, *,
               db_path: Optional[Path] = None) -> dict[str, Any]:
    """``{entity_key: barrier-rechecked payload}`` of the latest `ready` row per entity (``{}`` on any failure).

    Name kinds map to the name string, attention kinds to ``{"headline", "detail"}``; rows failing the
    read-time re-check are omitted. Never creates `summaries.db`.
    """
    return {key: entry["payload"] for key, entry in read_ready_details(kind, entity_keys, db_path=db_path).items()}


def read_ready_details(kind: str, entity_keys: Optional[Iterable[str]] = None, *,
                       db_path: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """`read_ready` plus row context: ``{entity_key: {"payload", "fields", "created_at", "updated_at"}}``.

    ``fields`` are the row's stored (already scrubbed) input fields with any barrier-tainted key or value
    dropped. Same fail-closed, read-only contract as `read_ready`.
    """
    core.normalize_kind(kind)
    keys = None if entity_keys is None else sorted({k for k in entity_keys if isinstance(k, str)})
    return {} if keys == [] else _read_ready_rows(kind, keys, db_path)


_TOKEN_SELECT = "SELECT kind, entity_key, input_digest, status, updated_at FROM summaries"


def _token_rows(conn: sqlite3.Connection, wanted: list[tuple[str, str]]) -> dict[tuple[str, str], list[tuple[Any, ...]]]:
    """Every row of each ``wanted`` key, ``input_digest`` order: chunked ``IN``, or one sequential scan once there are
    at least as many keys as store pages (random row reads of a cold file cost more), sorting only the kept rows
    (``input_digest`` is unique within a key)."""
    rows: dict[tuple[str, str], list[tuple[Any, ...]]] = {k: [] for k in wanted}
    if len(wanted) >= int(conn.execute("PRAGMA page_count").fetchone()[0]):
        for row in conn.execute(_TOKEN_SELECT):
            if (found := rows.get((row[0], row[1]))) is not None:
                found.append(tuple(row))
        for found in rows.values():
            found.sort(key=lambda r: r[2])
        return rows
    by_kind: dict[str, list[str]] = {}
    for kind, key in wanted:
        by_kind.setdefault(kind, []).append(key)
    for kind, ents in by_kind.items():
        for start in range(0, len(ents), _KEY_CHUNK):
            chunk = ents[start:start + _KEY_CHUNK]
            for row in conn.execute(f"{_TOKEN_SELECT} WHERE kind = ? AND entity_key IN ({', '.join('?' * len(chunk))}) "
                                    "ORDER BY input_digest", (kind, *chunk)):
                rows.setdefault((row[0], row[1]), []).append(tuple(row))
    return rows


def read_set_tokens(keys: Iterable[tuple[str, str]], *, db_path: Optional[Path] = None
                    ) -> dict[tuple[str, str], str]:
    """Freshness token of every ``(kind, entity_key)`` in ``keys``: a digest of the file identity ``(dev, ino)`` and
    every row of that key (``kind, entity_key, input_digest, status, updated_at``); ``absent`` without the file,
    ``unreadable`` when it will not open or query (a recovered store re-keys). Read-only (`_token_rows`)."""
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    path = resolve_db_path(db_path)
    try:
        st = path.stat()
        with _reading(db_path) as conn:
            if conn is None:
                return dict.fromkeys(wanted, "unreadable")
            rows = _token_rows(conn, wanted)
    except FileNotFoundError:
        return dict.fromkeys(wanted, "absent")
    except (OSError, sqlite3.Error):
        return dict.fromkeys(wanted, "unreadable")
    ident = [st.st_dev, st.st_ino]
    return {k: hashlib.sha256(repr([ident, rows[k]]).encode("utf-8")).hexdigest()[:16] for k in wanted}


def _public_fields(input_json: Any) -> dict[str, Any]:
    prepared = _load_persisted(input_json)
    fields = prepared.get("fields") if isinstance(prepared, dict) else None
    if not isinstance(fields, dict):
        return {}
    return {k: v for k, v in fields.items() if not core.references_holdout([k, v])}


@fail_closed({})
def _read_ready_rows(kind: str, keys: Optional[list[str]], db_path: Optional[Path]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    with _reading(db_path) as conn:
        for row in [] if conn is None else _ready_rows(conn, kind, keys):
            value = _decode(kind, row["output_json"])
            if value is not None:
                out[row["entity_key"]] = {"payload": value, "fields": _public_fields(row["input_json"]),
                                          "created_at": row["created_at"], "updated_at": row["updated_at"]}
    return out


@fail_closed(None)
def lookup_digest(kind: str, entity_key: str, input_digest: str, *,
                  db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """``{"status", "payload"}`` of one row (payload re-checked; ``None`` unless ready), else ``None``."""
    with _reading(db_path) as conn:
        row = None if conn is None else conn.execute(
            "SELECT status, output_json FROM summaries WHERE kind = ? AND entity_key = ? AND input_digest = ?",
            (kind, entity_key, input_digest),
        ).fetchone()
    if row is None:
        return None
    payload = _decode(kind, row["output_json"]) if row["status"] == "ready" else None
    return {"status": row["status"], "payload": payload}


@fail_closed(False)
def has_due_pending(*, now: Optional[float] = None, db_path: Optional[Path] = None) -> bool:
    """True when an unclaimed `pending` row is due; ``False`` on a missing or unreadable DB."""
    at = _now(now)
    with _reading(db_path) as conn:
        row = None if conn is None else conn.execute(
            "SELECT 1 FROM summaries WHERE status = 'pending' AND next_attempt_at <= ? AND claimed_until <= ? "
            "LIMIT 1", (at, at),
        ).fetchone()
    return row is not None


# --- write side -------------------------------------------------------------------------------------


def _flock_until(fd: int, deadline: float) -> None:
    """Non-blocking ``LOCK_EX`` retried until ``deadline`` (monotonic), then ``TimeoutError``."""
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("summaries.db.lock is held by another writer") from None
            time.sleep(_LOCK_POLL_S)


@contextmanager
def _init_guard(path: Path, wait_s: float) -> Iterator[None]:
    """In-process and sidecar-`flock` exclusion, each waited for at most ``wait_s`` (``TimeoutError``)."""
    deadline = time.monotonic() + wait_s
    if not _INIT_LOCK.acquire(timeout=wait_s):
        raise TimeoutError("summaries.db init lock is busy")
    try:
        with open(path.with_name(path.name + ".lock"), "a") as fh:
            if fcntl is not None:
                _flock_until(fh.fileno(), deadline)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        _INIT_LOCK.release()


def _connect(target: Path, busy_ms: int) -> sqlite3.Connection:
    conn = sqlite3.connect(str(target), timeout=busy_ms / 1000, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    except sqlite3.Error:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def open_summaries_rw(path: Optional[Path] = None, *, busy_ms: int = BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """Writable WAL connection waiting at most ``busy_ms`` on contention.

    The schema is created once per process and path under the sidecar lock; later opens skip the lock.
    """
    target = resolve_db_path(path)
    key = str(target.resolve())
    if key in _INITIALIZED and target.is_file():
        return _connect(target, busy_ms)
    target.parent.mkdir(parents=True, exist_ok=True)
    with _init_guard(target, busy_ms / 1000):
        conn = _connect(target, busy_ms)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA_SQL)
        except sqlite3.Error:
            conn.close()
            raise
    _INITIALIZED.add(key)
    return conn


@contextmanager
def _writing(db_path: Optional[Path], busy_ms: int = BUSY_TIMEOUT_MS) -> Iterator[sqlite3.Connection]:
    """One ``BEGIN IMMEDIATE`` transaction, committed on success and rolled back on error.

    A storage error forgets the path's schema-ready mark so the next write re-runs the guarded init.
    """
    target = resolve_db_path(db_path)
    try:
        with closing(open_summaries_rw(target, busy_ms=busy_ms)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
    except sqlite3.Error:
        _INITIALIZED.discard(str(target.resolve()))
        raise


def prepared_key(kind: str, entity_key: str, fields: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """``(prepared input, digest)`` after validating ``kind`` and ``entity_key``."""
    core.validate_entity_key(entity_key)
    prepared = core.prepare_summary_input(kind, fields)
    return prepared, core.compute_input_digest(prepared)


def enqueue_summary(kind: str, entity_key: str, fields: Mapping[str, Any], *, repo_slug: Optional[str] = None,
                    now: Optional[float] = None, db_path: Optional[Path] = None) -> Optional[str]:
    """Idempotently queue a `pending` row; returns its digest, or ``None`` when the store is unwritable or busy.

    Bounded for caller threads: lock and SQLite contention waits are capped at `CALLER_BUSY_TIMEOUT_MS`.

    Callers must only enqueue when the opt-in `summary` model is configured (`worker.enqueue_if_enabled`).
    Invalid ``kind`` / ``entity_key`` / ``fields`` raise ``ValueError``.
    """
    prepared, digest = prepared_key(kind, entity_key, fields)
    return _insert_pending(kind, entity_key, digest, str(repo_slug or ""), core.canonical_json(prepared),
                           _now(now), db_path)


@fail_closed(None)
def _insert_pending(kind: str, entity_key: str, digest: str, repo_slug: str, input_json: str, at: float,
                    db_path: Optional[Path]) -> Optional[str]:
    with _writing(db_path, CALLER_BUSY_TIMEOUT_MS) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO summaries (kind, entity_key, input_digest, repo_slug, status, input_json, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
            (kind, entity_key, digest, repo_slug, input_json, at, at),
        )
    return digest


def _claimed(row: sqlite3.Row) -> Optional[dict[str, Any]]:
    """The leased row as a work item, or ``None`` when its stored input is not a JSON object."""
    prepared = _load_persisted(row["input_json"])
    if not isinstance(prepared, dict):
        return None
    return {"kind": row["kind"], "entity_key": row["entity_key"], "input_digest": row["input_digest"],
            "repo_slug": row["repo_slug"], "input": prepared, "attempts": row["attempts"]}


@fail_closed([])
def claim_due_pending(*, limit: int = 8, now: Optional[float] = None, lease_s: float = CLAIM_LEASE_S,
                      db_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Lease up to ``limit`` due `pending` rows (oldest first); ``[]`` when `summaries.db` is missing or unusable.

    A row whose stored input no longer decodes to an object is marked `failed` instead of being returned.
    """
    target = resolve_db_path(db_path)
    if not target.is_file():
        return []
    at = _now(now)
    with _writing(target) as conn:
        rows = conn.execute(
            "SELECT * FROM summaries WHERE status = 'pending' AND next_attempt_at <= ? AND claimed_until <= ? "
            "ORDER BY next_attempt_at ASC, created_at ASC LIMIT ?", (at, at, max(0, int(limit))),
        ).fetchall()
        claimed: list[dict[str, Any]] = []
        for row in rows:
            item = _claimed(row)
            key = (row["kind"], row["entity_key"], row["input_digest"])
            if item is None:
                conn.execute("UPDATE summaries SET status = 'failed', last_error = 'invalid stored input', "
                             "updated_at = ? WHERE kind = ? AND entity_key = ? AND input_digest = ?", (at, *key))
                continue
            claimed.append(item)
            conn.execute("UPDATE summaries SET claimed_until = ? WHERE kind = ? AND entity_key = ? "
                         "AND input_digest = ?", (at + lease_s, *key))
    return claimed


@fail_closed(False)
def release_claim(kind: str, entity_key: str, input_digest: str, *, db_path: Optional[Path] = None) -> bool:
    """Drop the lease on a `pending` row without counting an attempt (due again immediately)."""
    with _writing(db_path) as conn:
        cur = conn.execute(
            "UPDATE summaries SET claimed_until = 0 WHERE kind = ? AND entity_key = ? AND input_digest = ? "
            "AND status = 'pending'", (kind, entity_key, input_digest),
        )
        return cur.rowcount == 1


def _checked_payload(kind: str, payload: Any) -> str:
    """Canonical JSON of a payload that passes the served-entry re-check, else ``ValueError``."""
    if core.sanitize_served_entry(kind, payload) is None:
        raise ValueError(f"{kind} payload fails the summary output contract")
    return core.canonical_json(dict(payload))


@fail_closed(False)
def mark_ready(kind: str, entity_key: str, input_digest: str, payload: Mapping[str, Any], *,
               now: Optional[float] = None, db_path: Optional[Path] = None) -> bool:
    """Store a validated payload on a `pending` row (one more attempt); ``False`` if no pending row matched."""
    output = _checked_payload(kind, payload)
    with _writing(db_path) as conn:
        cur = conn.execute(
            "UPDATE summaries SET status = 'ready', output_json = ?, attempts = attempts + 1, claimed_until = 0, "
            "last_error = '', updated_at = ? WHERE kind = ? AND entity_key = ? AND input_digest = ? "
            "AND status = 'pending'", (output, _now(now), kind, entity_key, input_digest),
        )
        return cur.rowcount == 1


@fail_closed(None)
def mark_retry_or_failed(kind: str, entity_key: str, input_digest: str, error: Any, *,
                         now: Optional[float] = None, db_path: Optional[Path] = None) -> Optional[str]:
    """Count a failed attempt: back to `pending` with backoff, or `failed` after `MAX_SUMMARY_ATTEMPTS`.

    Returns the new status, or ``None`` when no `pending` row matched or the store is unusable.
    """
    at = _now(now)
    key = (kind, entity_key, input_digest)
    with _writing(db_path) as conn:
        row = conn.execute(
            "SELECT attempts FROM summaries WHERE kind = ? AND entity_key = ? AND input_digest = ? "
            "AND status = 'pending'", key,
        ).fetchone()
        if row is None:
            return None
        attempts = int(row["attempts"]) + 1
        status = core.status_after_failure(attempts)
        conn.execute(
            "UPDATE summaries SET status = ?, attempts = ?, next_attempt_at = ?, claimed_until = 0, last_error = ?, "
            "updated_at = ? WHERE kind = ? AND entity_key = ? AND input_digest = ?",
            (status, attempts, at + core.retry_backoff_seconds(attempts), core.clip_error(error), at, *key),
        )
    return status


def put_ready_sync(kind: str, entity_key: str, fields: Mapping[str, Any], payload: Mapping[str, Any], *,
                   repo_slug: Optional[str] = None, now: Optional[float] = None,
                   db_path: Optional[Path] = None) -> Optional[str]:
    """Cache a synchronously produced payload as `ready` (new row, or upgrading a `pending` one); its digest.

    Existing `ready` and `failed` rows are never overwritten. ``None`` when the store is unwritable or busy
    (caller-thread bound: `CALLER_BUSY_TIMEOUT_MS`).
    """
    prepared, digest = prepared_key(kind, entity_key, fields)
    output = _checked_payload(kind, payload)
    return _upsert_ready(kind, entity_key, digest, str(repo_slug or ""), core.canonical_json(prepared), output,
                         _now(now), db_path)


@fail_closed(None)
def _upsert_ready(kind: str, entity_key: str, digest: str, repo_slug: str, input_json: str, output: str,
                  at: float, db_path: Optional[Path]) -> Optional[str]:
    with _writing(db_path, CALLER_BUSY_TIMEOUT_MS) as conn:
        conn.execute(
            "INSERT INTO summaries (kind, entity_key, input_digest, repo_slug, status, input_json, output_json, "
            "attempts, created_at, updated_at) VALUES (?, ?, ?, ?, 'ready', ?, ?, 1, ?, ?) "
            "ON CONFLICT (kind, entity_key, input_digest) DO UPDATE SET status = 'ready', "
            "output_json = excluded.output_json, attempts = summaries.attempts + 1, claimed_until = 0, "
            "updated_at = excluded.updated_at WHERE summaries.status = 'pending'",
            (kind, entity_key, digest, repo_slug, input_json, output, at, at),
        )
    return digest
