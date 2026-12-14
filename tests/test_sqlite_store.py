"""`foundation.sqlite_store`: the SQLite mechanics Factonio's own stores share (read-only opens, the one-time setup
guard, ``BEGIN IMMEDIATE`` transactions). Store tests cover their schemas and queries, not these mechanics."""

import contextlib
import fcntl
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Iterator

from factonio.foundation.sqlite_store import immediate, init_guard, open_ro, sqlite_idle

_FAST_S = 1.0


@contextlib.contextmanager
def _db() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="factonio-sqlite-store-") as tmp:
        path = Path(tmp) / "store.db"
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.executescript("PRAGMA journal_mode=WAL; CREATE TABLE t (v INTEGER); INSERT INTO t VALUES (1);")
        yield path


def _values(path: Path) -> list[int]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return [r[0] for r in conn.execute("SELECT v FROM t ORDER BY v")]


class _Boom(Exception):
    pass


class TestOpenRo(unittest.TestCase):
    def test_reads_rows_by_name_and_refuses_writes(self):
        with _db() as path, contextlib.closing(open_ro(path, timeout_s=1)) as conn:
            self.assertEqual(conn.execute("SELECT v FROM t").fetchone()["v"], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO t VALUES (2)")

    def test_a_question_mark_or_hash_in_the_path_stays_part_of_the_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            weird = Path(tmp) / "board?x=1#frag dir"
            weird.mkdir()
            path = weird / "store.db"
            with contextlib.closing(sqlite3.connect(path)) as conn:
                conn.executescript("CREATE TABLE t (v INTEGER); INSERT INTO t VALUES (1), (2), (3);")
            with contextlib.closing(open_ro(path, timeout_s=1)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM t").fetchone()["n"], 3)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("INSERT INTO t VALUES (9)")
            self.assertEqual(sorted(p.name for p in weird.iterdir()), ["store.db"], "nothing created beside the db")

    def test_never_creates_a_missing_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent.db"
            with self.assertRaises(sqlite3.OperationalError):
                open_ro(missing, timeout_s=1).execute("SELECT 1")
            self.assertFalse(missing.exists())

    def test_immutable_read_leaves_no_sidecars(self):
        with _db() as path:
            for sidecar in ("-wal", "-shm"):
                path.with_name(path.name + sidecar).unlink(missing_ok=True)
            with contextlib.closing(open_ro(path, timeout_s=1, immutable=True)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 1)
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["store.db"])


class TestSqliteIdle(unittest.TestCase):
    def test_idle_only_without_wal_or_shm_beside_the_resolved_file(self):
        with _db() as path:
            for sidecar in ("-wal", "-shm"):
                path.with_name(path.name + sidecar).unlink(missing_ok=True)
            self.assertTrue(sqlite_idle(path))
            link = path.with_name("link.db")
            link.symlink_to(path)
            self.assertTrue(sqlite_idle(link))
            for sidecar in ("-wal", "-shm"):
                with self.subTest(sidecar=sidecar):
                    beside = path.with_name(path.name + sidecar)
                    beside.write_bytes(b"")
                    self.assertEqual((sqlite_idle(path), sqlite_idle(link)), (False, False))
                    beside.unlink()


class TestImmediate(unittest.TestCase):
    def test_commits_on_success_and_rolls_back_on_error(self):
        with _db() as path, contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            with immediate(conn):
                conn.execute("INSERT INTO t VALUES (2)")
            with self.assertRaises(_Boom), immediate(conn):
                conn.execute("INSERT INTO t VALUES (3)")
                raise _Boom
            self.assertEqual(_values(path), [1, 2])
            self.assertFalse(conn.in_transaction)

    def test_holds_the_write_lock_for_the_whole_block(self):
        with _db() as path, contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn, \
                contextlib.closing(sqlite3.connect(path, isolation_level=None, timeout=0)) as other:
            with immediate(conn):
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("BEGIN IMMEDIATE")
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")


class TestInitGuard(unittest.TestCase):
    @staticmethod
    def _guard(path: Path, lock: threading.Lock, wait_s: float) -> contextlib.AbstractContextManager[None]:
        return init_guard(path, lock, time.monotonic() + wait_s, TimeoutError)

    def test_takes_and_releases_the_sidecar_lock(self):
        with _db() as path:
            lock = threading.Lock()
            with self._guard(path, lock, 1):
                self.assertTrue(lock.locked())
                with open(path.with_name("store.db.lock"), "a") as fh, self.assertRaises(BlockingIOError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(lock.locked())
            with open(path.with_name("store.db.lock"), "a") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_held_sidecar_lock_times_out_by_the_deadline(self):
        with _db() as path, open(path.with_name("store.db.lock"), "a") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            lock = threading.Lock()
            start = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "store.db.lock"), self._guard(path, lock, 0.1):
                self.fail("entered while another holder had the sidecar lock")
            self.assertLess(time.monotonic() - start, _FAST_S)
            self.assertFalse(lock.locked())

    def test_a_held_thread_lock_times_out_by_the_deadline(self):
        with _db() as path:
            lock = threading.Lock()
            with lock:
                start = time.monotonic()
                with self.assertRaisesRegex(TimeoutError, "store.db"), self._guard(path, lock, 0.1):
                    self.fail("entered while another thread held the init lock")
                self.assertLess(time.monotonic() - start, _FAST_S)

    def test_an_unbounded_deadline_waits_for_the_holder(self):
        with _db() as path:
            lock = threading.Lock()
            lock.acquire()
            threading.Timer(0.1, lock.release).start()
            with init_guard(path, lock, float("inf"), TimeoutError):
                self.assertTrue(lock.locked())
            self.assertFalse(lock.locked())

    def test_an_error_inside_releases_both_locks(self):
        with _db() as path:
            lock = threading.Lock()
            with self.assertRaises(_Boom), self._guard(path, lock, 1):
                raise _Boom
            self.assertFalse(lock.locked())
            with open(path.with_name("store.db.lock"), "a") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
