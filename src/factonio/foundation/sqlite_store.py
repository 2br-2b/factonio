"""SQLite mechanics shared by Factonio's own stores (`resources.db` today; `trail.db` and `summaries.db` keep local
copies until they move here): read-only opens, the one-time setup guard and ``BEGIN IMMEDIATE`` transactions.
Stdlib only, so every layer may use it."""

from __future__ import annotations

import fcntl
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

LOCK_POLL_S = 0.01


def open_ro(path: Path, *, timeout_s: float, immutable: bool = False) -> sqlite3.Connection:
    """``mode=ro`` connection with rows by name: never creates, migrates or write-locks the store. ``immutable`` (only
    for a store with no ``-wal`` / ``-shm``, see `store_kanban.sqlite_idle`) takes no lock and leaves no sidecars, so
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
    racing first writers would otherwise fail at once. Both locks are polled until ``deadline`` (`time.monotonic`),
    then ``on_timeout(message)`` is raised."""
    if not thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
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
