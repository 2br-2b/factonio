"""SQLite mechanics shared by every store Factonio opens (`trail.db`, `summaries.db`, `resources.db`, and `kanban.db`
read-only): idle detection, read-only opens, the one-time setup guard and ``BEGIN IMMEDIATE`` transactions. Each
store keeps its own schema, queries, migrations and failure policy. Stdlib only, so every layer may use it."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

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
