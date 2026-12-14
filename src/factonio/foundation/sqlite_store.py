"""SQLite mechanics shared by every store Factonio opens (`trail.db`, `summaries.db`, `resources.db`, and `kanban.db`
read-only): idle detection, read-only and writable opens, the one-time setup guard and schema setup, read snapshots,
``BEGIN IMMEDIATE`` transactions and table introspection. Each store keeps its own schema, queries, migrations and
failure policy. Stdlib only, so every layer may use it."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

LOCK_POLL_S = 0.01


def sqlite_idle(path: Path) -> bool:
    """Neither ``-wal`` nor ``-shm`` sits next to the resolved SQLite ``path`` (idle and fully checkpointed): only then
    may a reader open it ``immutable=1``, which takes no lock and never creates either sidecar, so its caller must fail
    closed when the file changes under the read."""
    real = path.resolve()
    return not any(os.path.lexists(f"{real}{suffix}") for suffix in ("-wal", "-shm"))


def open_ro(path: Path, *, timeout_s: float, immutable: bool = False) -> sqlite3.Connection:
    """``mode=ro`` connection with rows by name: never creates, migrates or write-locks the store. ``immutable`` (only
    for a store with no ``-wal`` / ``-shm``, see `sqlite_idle`) takes no lock and leaves no sidecars, so
    its caller must fail closed if the file changes during the read."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(f"{uri}&immutable=1" if immutable else uri, uri=True, timeout=timeout_s)
    conn.row_factory = sqlite3.Row
    return conn


def open_rw(path: Path, *, busy_ms: int, autocommit: bool = True) -> sqlite3.Connection:
    """Writable connection (creating the file) that waits up to ``busy_ms`` on a lock, with rows by name.
    ``autocommit`` leaves transactions to the caller (`immediate`); otherwise Python opens deferred ones."""
    conn = sqlite3.connect(str(path), timeout=busy_ms / 1000, isolation_level=None if autocommit else "DEFERRED")
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    except sqlite3.Error:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def init_guard(path: Path, thread_lock: threading.Lock, deadline: float,
               on_timeout: Callable[[str], BaseException]) -> Iterator[None]:
    """Hold ``thread_lock`` and an exclusive ``flock`` on the sidecar ``<path>.lock`` around a store's first-time setup.

    Switching a fresh file to WAL needs an exclusive lock and SQLite does not always call its busy handler for it, so
    racing first writers would otherwise fail at once. Both locks are polled until ``deadline`` (`time.monotonic`;
    ``inf`` waits for as long as it takes), then ``on_timeout(message)`` is raised."""
    wait_s = deadline - time.monotonic()
    if not thread_lock.acquire(timeout=-1 if wait_s == float("inf") else max(0.0, wait_s)):
        raise on_timeout(f"{path.name} init lock is busy")
    try:
        with open(path.with_name(path.name + ".lock"), "a") as fh:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise on_timeout(f"{path.name}.lock is held by another writer") from None
                    time.sleep(min(LOCK_POLL_S, remaining))
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        thread_lock.release()


def ensure_schema(conn: sqlite3.Connection, path: Path, schema_sql: str, *, ready: set[str],
                  thread_lock: threading.Lock, deadline: float, on_timeout: Callable[[str], BaseException]) -> None:
    """Switch ``path`` to WAL and run the idempotent ``schema_sql`` on ``conn`` under `init_guard`, once per process and
    file: ``ready`` remembers the resolved paths already set up. An empty file (new, or deleted and recreated while
    this process runs) is set up again."""
    key = str(path.resolve())
    if key in ready and path.stat().st_size > 0:
        return
    with init_guard(path, thread_lock, deadline, on_timeout):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(schema_sql)
    ready.add(key)


@contextmanager
def read_snapshot(conn: Optional[sqlite3.Connection]) -> Iterator[None]:
    """Hold one deferred read transaction on ``conn`` so every read inside sees one committed WAL revision.

    Always rolled back on exit (reads only); a ``None`` connection or one already inside a transaction is a no-op.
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


@contextmanager
def immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One ``BEGIN IMMEDIATE`` transaction (the write lock is taken up front), committed on success and rolled back
    on any error, which is re-raised."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def table_columns(conn: sqlite3.Connection, table: str, *, strict: bool = False) -> set[str]:
    """Column names of ``table`` (empty when it does not exist). An unreadable or corrupt database also reads as
    empty, unless ``strict`` propagates its `sqlite3.Error` (callers that must fail closed)."""
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        if strict:
            raise
        return set()


def has_table(conn: sqlite3.Connection, table: str) -> bool:
    """Whether ``table`` exists; a corrupt or unreadable store raises (unlike `table_columns`)."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None
