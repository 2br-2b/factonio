"""Persisted projection store (`projections/store_codec.py` pure core, `projections/store.py` thin shell): exact typed
strict-JSON entries, header / hash rejection, directory safety and the deterministic restart contract (a restarted
process projects nothing on an unchanged home, re-projects only what a change touches and serves exactly the bodies
of an empty store). A "restart" here empties every process-local table the way a fresh interpreter starts."""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.projections import memo, store, store_codec as codec  # noqa: E402
from factonio.projections import workstream_grains as grains  # noqa: E402
from factonio.projections import workstreams as ws  # noqa: E402

try:
    from hypothesis import configuration, given, settings
    from hypothesis import strategies as st
except ImportError:  # the Hermes venv has no Hypothesis; the `property-tests` hook runs the properties
    given = settings = st = None  # type: ignore[assignment]  # placeholders, every use is skipped below
else:
    _HYPOTHESIS_HOME = tempfile.mkdtemp(prefix="factonio-hypothesis-")  # never a `.hypothesis/` in the checkout
    atexit.register(shutil.rmtree, _HYPOTHESIS_HOME, True)
    configuration.set_hypothesis_home_dir(_HYPOTHESIS_HOME)

API = "/api/plugins/factonio"
HEADER = codec.Header("c" * 64, "3.11", (7, 3), ("ki", "ti"), "/home/someone/.hermes")


def _restart() -> None:
    """Forget everything a process keeps in memory (memo, grains, race counter, loaded homes, store counters)."""
    memo.clear()
    grains.GRAINS.clear()
    grains._RACES[0] = 0
    store._LOADED.clear()
    store.STATS.update(used=0, rejected=0)


@contextlib.contextmanager
def _home() -> Iterator[Path]:
    _restart()
    with isolated_hermes_home() as home:
        try:
            yield home
        finally:
            _restart()


def _seed(home: Path) -> Any:
    from tests import test_summary_api_enrichment as enrichment

    now = time.time()
    enrichment._seed_cards(home, now)
    enrichment._seed_summaries(now)
    return enrichment


def _bodies() -> dict[str, Any]:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api

    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    client = TestClient(app)
    out = {path: client.get(API + path) for path in ("/status", "/v2/workstreams", "/v2/inbox")}
    for res in out.values():
        assert res.status_code == 200, res.text
    return {"counts": out["/status"].json()["counts"], "list": out["/v2/workstreams"].json(),
            "inbox": out["/v2/inbox"].json()}


def _projected() -> tuple[list[str], dict[str, Any]]:
    """One `load_scope(None)`: the workstreams it projected and every served detail."""
    names: list[str] = []
    real = ws._project_batch

    def spy(own: list[str], *args: Any) -> Any:
        names.extend(own)
        return real(own, *args)

    with mock.patch.object(ws, "_project_batch", side_effect=spy):
        views = ws.load_scope(None).views
    return sorted(names), {d["workstream"]: d for d, _ in views}


def _store_dir() -> Path:
    from factonio.config.config import get_root_hermes_home_path

    path = store.store_dir(os.path.realpath(get_root_hermes_home_path()))
    assert path is not None
    return path


class TestCodec(unittest.TestCase):
    VALUE = {"b": (1, "x", None, True, 2.5), "a": [frozenset({("k", "v"), ("a", "b")}), {"n": -3}], "": ()}

    def test_round_trip_keeps_types_and_key_order(self):
        entry = codec.Entry(("v2_workstream", "ws-a"), (("k1.t2", "a"), ("g", 0), 4), None, self.VALUE)
        back = codec.decode_entry(HEADER, codec.encode_entry(HEADER, entry))
        self.assertEqual(back, entry)
        self.assertEqual(list(back.payload), ["b", "a", ""])
        self.assertIs(type(back.payload["b"]), tuple)
        self.assertIs(type(back.payload["a"][0]), frozenset)
        self.assertEqual(codec.encode_value(frozenset({"b", "a"})), codec.encode_value(frozenset({"a", "b"})))

    def test_unsupported_values_are_refused_on_encode(self):
        for bad in (float("nan"), float("inf"), {1: "x"}, {"x"}, b"x", object(), mock.sentinel.x):
            with self.subTest(bad=bad), self.assertRaises(codec.EntryError):
                codec.encode_value(bad)

    def test_foreign_damaged_or_malformed_entries_are_rejected(self):
        raw = codec.encode_entry(HEADER, codec.Entry(("k",), 1, None, ["x"]))
        foreign = [HEADER._replace(code="d" * 64), HEADER._replace(python="3.14"), HEADER._replace(schemas=(7, 4)),
                   HEADER._replace(stores=("ki", "other")),
                   HEADER._replace(home="/elsewhere")]
        for other in foreign:
            with self.subTest(header=other), self.assertRaises(codec.EntryError):
                codec.decode_entry(other, raw)
        damaged = [raw[:-1], raw[: len(raw) // 2], raw[:-3] + b"y" + raw[-2:], b"\xff" + raw[1:],
                   raw.replace(b'"format":1', b'"format":2'), raw + b" ", b"", b"{}"]
        for bad in damaged:
            with self.subTest(raw=bad), self.assertRaises(codec.EntryError):
                codec.decode_entry(HEADER, bad)

    def test_value_decoder_is_strict(self):
        for bad in (b'{"t":[1],"s":[2]}', b'{"x":[1]}', b'{"t":1}', b'{"s":[1,1]}', b'{"d":[["a",1],["a",2]]}',
                    b'{"d":[[1,2]]}', b'{"s":[[1]]}', b"NaN", b"[Infinity]", b"1e999", b"[1,]", b"\xc3("):
            with self.subTest(raw=bad), self.assertRaises(codec.EntryError):
                codec.decode_value(bad)
        self.assertEqual(codec.decode_value(b'{"d":[["z",{"t":[]}],["a",{"s":[]}]]}'), {"z": (), "a": frozenset()})

    def test_duplicate_keys_raise_the_codec_error(self):
        entry = codec.encode_entry(HEADER, codec.Entry(("k",), 1, None, {"a": 1}))
        body = b'[[{"t":["k"]},1,null],0,{"a":1,"a":2}]'
        dup = entry[: entry.index(b'"sha256":"') + 10] + hashlib.sha256(body).hexdigest().encode() + b'","entry":' + body + b"}"
        for decode in (lambda: codec.decode_value(b'{"d":[["a",1],["a",2]]}'), lambda: codec.decode_entry(HEADER, dup)):
            with self.subTest(decode=decode):
                with self.assertRaises(codec.EntryError) as caught:
                    decode()
                self.assertEqual(str(caught.exception), "duplicate object key")


    def test_strings_that_cannot_round_trip_are_refused(self):
        lone, pair, astral = "\ud83d", "\ud83d\ude00", "\U0001f600"
        for bad in (lone, pair, [pair], (pair,), {pair: 1}, {"k": pair}, ({pair: 1},), frozenset({pair})):
            with self.subTest(bad=bad), self.assertRaises(codec.EntryError):
                codec.encode_entry(HEADER, codec.Entry(("k",), 1, None, bad))
        with self.assertRaises(codec.EntryError):
            codec.encode_entry(HEADER, codec.Entry((pair,), 1, None, None))
        for good in (astral, {astral: [astral]}, (astral,), {astral: (astral,)}):
            with self.subTest(good=good):
                entry = codec.Entry((astral,), 1, None, good)
                self.assertEqual(codec.decode_entry(HEADER, codec.encode_entry(HEADER, entry)), entry)

    def test_integers_too_long_to_convert_are_refused(self):
        huge = 10 ** 5000
        for bad in (huge, (huge, ()), [huge], {"n": huge}, ({"n": huge},)):
            with self.subTest(type=type(bad)), self.assertRaises(codec.EntryError):
                codec.encode_entry(HEADER, codec.Entry(("k",), 1, None, bad))
        for key, version in (((huge,), 1), (("k",), (huge, ()))):
            with self.assertRaises(codec.EntryError):
                codec.encode_entry(HEADER, codec.Entry(key, version, None, None))
        self.assertEqual(codec.encode_value(10 ** 40), b"1" + b"0" * 40)


class TestRestart(unittest.TestCase):
    def test_unchanged_restart_projects_nothing_and_serves_empty_store_bodies(self):
        with _home() as home:
            enrichment = _seed(home)
            first = _bodies()
            listed = {enrichment.WORKSTREAM, enrichment.OTHER}
            self.assertEqual({p.name for p in _store_dir().iterdir()} >= {codec.entry_name(("v2_workstream", n))
                                                                          for n in listed}, True)
            _restart()
            names, _ = _projected()
            self.assertEqual(names, [])
            self.assertGreaterEqual(store.STATS["used"], len(listed))
            self.assertEqual(_bodies(), first)
            _restart()
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(home.parent / "empty-cache")}):
                self.assertEqual(_bodies(), first)  # the oracle: a process starting with an empty store
            self.assertFalse(str(_store_dir()).startswith(str(home)))

    def test_a_card_change_re_projects_only_its_workstream_and_an_unrelated_summary_nothing(self):
        from factonio import summaries
        from hermes_cli.kanban_db_connect import connect_closing
        from hermes_cli import kanban_db as kb

        with _home() as home:
            enrichment = _seed(home)
            _bodies()
            summaries.put_ready_sync("card_name", "t_unrelated", {"title": "x"}, {"name": "Unrelated"})
            _restart()
            self.assertEqual(_projected()[0], [])
            with connect_closing() as conn:
                kb.add_comment(conn, "t_def", "tester", "a changed history")
            _restart()
            changed, views = _projected()
            self.assertEqual(changed, [enrichment.WORKSTREAM])
            _restart()
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(home.parent / "oracle")}):
                self.assertEqual(_projected()[1], views)

    def test_memo_clear_never_reloads_and_a_fresh_version_never_repeats_a_stored_race(self):
        with _home() as home:
            _seed(home)
            _bodies()
            _restart()
            ws.load_scope(None)
            races = grains._RACES[0]
            self.assertGreaterEqual(races, 1)
            memo.clear()
            self.assertEqual(_projected()[0], sorted(grains.GRAINS))  # a memo-cold rebuild, no store reload
            self.assertEqual(grains._RACES[0], races)

    def test_a_memo_cold_rebuild_never_rewrites_what_this_process_wrote(self):
        with _home() as home:
            enrichment = _seed(home)
            ws.load_scope(None)
            files = {p.name: p.stat().st_ino for p in _store_dir().iterdir()}
            memo.clear()
            self.assertGreater(len(_projected()[0]), 0)
            self.assertEqual({p.name: p.stat().st_ino for p in _store_dir().iterdir()}, files)
            target = _store_dir() / codec.entry_name(("v2_workstream", enrichment.WORKSTREAM))
            target.unlink()
            _restart()  # a new process rewrites what it computes again
            ws.load_scope(None)
            self.assertTrue(target.exists())

    def test_a_summary_store_that_loses_read_permission_is_never_served_from_the_store(self):
        from factonio import summaries

        with _home() as home:
            _seed(home)
            _bodies()
            db = summaries.summaries_db_path()
            db.chmod(0o000)
            try:
                _restart()
                restarted = _projected()[1]
                _restart()
                with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(home.parent / "oracle")}):
                    self.assertEqual(restarted, _projected()[1])
            finally:
                db.chmod(0o600)

    def test_a_long_lived_process_keeps_at_most_the_retention_cap_of_entry_files(self):
        from factonio.projections import repos as proj_repos
        from tests.test_v2_inbox import _insert

        batch = memo.MAX_ENTRIES // 2 + 4  # two disjoint batches together exceed the cap
        with _home() as home, mock.patch.object(proj_repos.config, "in_worker_context", return_value=False):
            for n in range(2):
                if n:
                    with sqlite3.connect(home / "kanban.db") as conn:
                        conn.execute("UPDATE tasks SET status='archived'")
                for i in range(batch):
                    _insert(home, f"ws-{n}-{i}", [{"id": f"t_{n}_{i}", "title": "[build] Done", "status": "done",
                                                   "skill": "factonio:build", "offset": i}])
                self.assertEqual(len(ws.load_scope(None).views), batch)
                files = [p.name for p in _store_dir().iterdir()]
                self.assertLessEqual(len(files), memo.MAX_ENTRIES)
                self.assertLessEqual(len(store._WRITTEN[str(_store_dir())]), memo.MAX_ENTRIES)
                self.assertLessEqual(set(store._WRITTEN[str(_store_dir())]), set(files))
            self.assertTrue({codec.entry_name(("v2_workstream", f"ws-1-{i}")) for i in range(batch)} <= set(files))

    def test_an_entry_evicted_by_the_cap_is_rewritten_by_the_next_save(self):
        entries = [codec.Entry(("k", i), 1, None, [i]) for i in range(3)]
        with _home():
            head = HEADER._replace(home=os.path.realpath(os.environ["HERMES_HOME"]))
            path = store.store_dir(head.home)
            for age, entry in enumerate(entries):
                store.save(head, [entry], keep=2)
                stamp = (1_000_000_000 + age) * 10**9  # strictly increasing mtimes: the order never rests on a tick
                os.utime(path / codec.entry_name(entry.key), ns=(stamp, stamp))
            first = path / codec.entry_name(("k", 0))
            self.assertEqual((sorted(p.name for p in path.iterdir()), first.exists()),
                             (sorted(codec.entry_name(e.key) for e in entries[1:]), False))
            self.assertEqual(set(store._WRITTEN[str(path)]), {p.name for p in path.iterdir()})
            store.save(head, [entries[0]], keep=2)
            self.assertEqual((first.exists(), len(list(path.iterdir()))), (True, 2))

    def test_a_save_finishing_while_another_save_drops_evicted_names_fails_neither(self):
        import threading

        entries = [codec.Entry(("k", i), 1, None, [i]) for i in range(3)]
        real, raced = store._names, []

        class Name(str):  # the first comparison of a kept name runs a whole concurrent save at that exact point
            __hash__ = str.__hash__

            def __eq__(self, other: object) -> bool:
                if not raced:
                    raced.append(threading.Thread(target=store.save, args=(head, [entries[2]], 3)))
                    raced[0].start()
                    raced[0].join()
                return str.__eq__(self, other)

        def names(fd: int, keep: int, fresh: frozenset[str] = frozenset()) -> list[str]:
            return [Name(n) for n in real(fd, keep, fresh)]

        with _home():
            head = HEADER._replace(home=os.path.realpath(os.environ["HERMES_HOME"]))
            path = store.store_dir(head.home)
            store.save(head, [entries[0]], keep=3)
            with mock.patch.object(store, "_names", names):
                store.save(head, [entries[1]], keep=3)
            self.assertEqual(len(raced), 1)
            self.assertEqual(set(store._WRITTEN[str(path)]), {p.name for p in path.iterdir()})
            self.assertEqual(len(store._WRITTEN[str(path)]), 3)

    def test_import_and_process_start_touch_no_store(self):
        with _home() as home:
            import importlib

            from dashboard import plugin_api

            importlib.reload(store)
            importlib.reload(plugin_api)
            self.assertFalse((home.parent / ".cache").exists())
            _seed(home)
            self.assertFalse((home.parent / ".cache").exists())

    def test_concurrent_first_reads_hash_the_sources_once(self):
        import threading

        saved, hashed, gate, real = list(store._CODE), [], threading.Barrier(4), Path.rglob

        def rglob(self_: Path, pattern: str) -> Any:
            hashed.append(1)
            return real(self_, pattern)

        def first() -> None:
            gate.wait()
            store.source_digest()

        store._CODE.clear()
        try:
            with mock.patch.object(Path, "rglob", rglob):
                threads = [threading.Thread(target=first) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.assertEqual(len(hashed), len(store._SOURCE_ROOTS))  # one walk per source root, not per thread
        finally:
            store._CODE[:] = saved


class TestRejection(unittest.TestCase):
    def _damaged_restart(self, damage: Any) -> None:
        with _home() as home:
            enrichment = _seed(home)
            first = _bodies()
            target = _store_dir() / codec.entry_name(("v2_workstream", enrichment.WORKSTREAM))
            damage(target)
            _restart()
            names, _ = _projected()
            self.assertEqual(names, [enrichment.WORKSTREAM])
            self.assertEqual(store.STATS["rejected"], 1)
            _restart()
            self.assertEqual(_bodies(), first)
            self.assertEqual((store.STATS["rejected"], _projected()[0]), (0, []))  # repaired by the earlier read

    def test_damaged_foreign_or_misplaced_entries_are_rejected_then_repaired(self):
        def foreign(path: Path) -> None:
            path.write_bytes(path.read_bytes().replace(b'"python":"', b'"python":"2.', 1))

        def misplaced(path: Path) -> None:
            other = path.with_name(codec.entry_name(("v2_workstream", "acme-api-other")))
            path.write_bytes(other.read_bytes())

        def linked(path: Path) -> None:
            shadow = path.parent.parent / "shadow.json"
            shadow.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(shadow)

        for damage in (lambda p: p.write_bytes(p.read_bytes()[:-9]), foreign, misplaced, linked,
                       lambda p: p.write_bytes(json.dumps({"format": 1}).encode())):
            with self.subTest(damage=damage):
                self._damaged_restart(damage)

    def test_unsafe_store_directories_are_never_used_and_reads_still_succeed(self):
        def symlinked(path: Path) -> None:
            moved = path.with_name(path.name + "-real")
            path.rename(moved)
            path.symlink_to(moved)

        for unsafe in (lambda p: p.chmod(0o755), lambda p: p.chmod(0o000), lambda p: p.chmod(0o500), symlinked):
            with self.subTest(unsafe=unsafe), _home() as home:
                _seed(home)
                first = _bodies()
                directory = _store_dir()
                unsafe(directory)
                real = directory.with_name(directory.name + "-real")
                before = {p.name: p.read_bytes() for p in real.iterdir()} if directory.is_symlink() else None
                try:
                    for _ in range(2):  # never repaired: every restart reads around it with empty-store bodies
                        _restart()
                        self.assertEqual((_bodies(), store.STATS["used"]), (first, 0))
                    if before is not None:  # never followed nor written through
                        self.assertTrue(directory.is_symlink())
                        self.assertEqual({p.name: p.read_bytes() for p in real.iterdir()}, before)
                finally:
                    with contextlib.suppress(OSError):
                        directory.chmod(0o700)

    def test_a_store_inside_the_hermes_home_is_refused(self):
        with _home() as home, mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(home / "cache")}):
            _seed(home)
            first = _bodies()
            self.assertFalse((home / "cache").exists())
            _restart()
            self.assertEqual((_bodies(), store.STATS["used"]), (first, 0))

    def test_store_write_failures_never_fail_a_read(self):
        with _home() as home, mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            _seed(home)
            first = _bodies()
            self.assertEqual([p.name for p in _store_dir().iterdir()], [])  # temp files rolled back
            _restart()
            self.assertEqual(_bodies(), first)

    def test_undecodable_path_bytes_are_hashed_without_raising(self):
        home = os.fsdecode(b"/home/\xff/.hermes")
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/cache"}):
            self.assertEqual(store.store_dir(home), Path("/cache/factonio/projections", __import__("hashlib").sha256(
                b"/home/\xff/.hermes").hexdigest()[:16]))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "src")
            root.mkdir()
            (root / os.fsdecode(b"\xff.py")).write_bytes(b"x = 1\n")
            saved = list(store._CODE)
            store._CODE.clear()
            try:
                with mock.patch.object(store, "_SOURCE_ROOTS", (root,)):
                    self.assertRegex(store.source_digest(), "^[0-9a-f]{64}$")
            finally:
                store._CODE[:] = saved

    def test_a_fifo_entry_is_rejected_without_blocking(self):
        import threading

        with _home() as home:
            enrichment = _seed(home)
            first = _bodies()
            target = _store_dir() / codec.entry_name(("v2_workstream", enrichment.WORKSTREAM))
            target.unlink()
            os.mkfifo(target, 0o600)
            _restart()
            result: list[Any] = []
            reader = threading.Thread(target=lambda: result.append(_projected()[0]), daemon=True)
            reader.start()
            reader.join(30)
            if reader.is_alive():  # unblock the stuck open so the thread ends, then fail
                os.close(os.open(target, os.O_WRONLY | os.O_NONBLOCK))
                reader.join(30)
                self.fail("a FIFO entry blocked the first read")
            self.assertEqual((result, store.STATS["rejected"]), ([[enrichment.WORKSTREAM]], 1))
            _restart()
            self.assertEqual(_bodies(), first)

    def test_short_writes_complete_the_entry_and_a_stalled_write_keeps_the_old_one(self):
        real = os.write
        entry = codec.Entry(("k",), 1, None, ["x" * 100])

        def short(fd: int, data: Any) -> int:
            return real(fd, bytes(data[:7]))

        with _home():
            head = HEADER._replace(home=os.path.realpath(os.environ["HERMES_HOME"]))
            with mock.patch.object(os, "write", short):
                store.save(head, [entry], memo.MAX_ENTRIES)
            path = store.store_dir(head.home) / codec.entry_name(("k",))
            self.assertEqual(codec.decode_entry(head, path.read_bytes()), entry)
            before = path.read_bytes()
            store._WRITTEN.clear()
            with mock.patch.object(os, "write", lambda fd, data: 0):
                store.save(head, [entry._replace(version=2)], memo.MAX_ENTRIES)
            self.assertEqual((path.read_bytes(), [p.name for p in path.parent.iterdir()]), (before, [path.name]))

    def test_arena_workstreams_are_never_persisted(self):
        from factonio.arena.arena.manifests import runs_root

        with _home() as home:
            enrichment = _seed(home)
            (runs_root() / enrichment.WORKSTREAM / "arena").mkdir(parents=True)
            _bodies()
            names = {p.name for p in _store_dir().iterdir()}
            self.assertNotIn(codec.entry_name(("v2_workstream", enrichment.WORKSTREAM)), names)
            self.assertIn(codec.entry_name(("v2_workstream", enrichment.OTHER)), names)


class TestStoreControls(unittest.TestCase):
    """`sidebar_history_probe.py controls` on a synthetic home: restart parity, changed history and rejection, in ~70
    probe children. A class of its own so `tools/run_tests.py` shards it apart from the other store tests."""

    @classmethod
    def setUpClass(cls) -> None:
        from tests import test_journey_dogfood as dogfood

        cls.dogfood = dogfood
        cls.trace_env = dogfood.history_trace_env(cls)

    def test_store_controls_pass_on_a_synthetic_home(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factonio-history-controls-") as tmp:
            out = Path(tmp) / "controls.json"
            run = self.dogfood.run_history_probe(self, self.trace_env, "controls", "--scale", "smoke", "--out", str(out))
            self.assertEqual(run["passed"], True)
            report = json.loads(out.read_text())
        checks = {c["check"].split(":")[0].split(" ")[0]: c for c in report["checks"]}
        self.assertTrue(all(c["pass"] for c in report["checks"]), report)
        self.assertEqual(len(report["checks"]), 22)
        self.assertEqual((checks["card-event"]["projected"], checks["unrelated-summary"]["projected"],
                          checks["registry"]["projected"]), (1, 0, 3))


def _tables() -> tuple[Any, ...]:
    return (memo._ENTRIES.copy(), dict(grains.GRAINS), grains._RACES[0], set(store._LOADED))


def _restore(tables: tuple[Any, ...]) -> None:
    _restart()
    memo._ENTRIES.update(tables[0])
    grains.GRAINS.update(tables[1])
    grains._RACES[0] = tables[2]
    store._LOADED.update(tables[3])


# The `property-tests` hook runs in a clean room (stdlib, Hypothesis, ruamel; no Hermes), so the restart property
# writes the Kanban tables the read path selects itself and, only where Hermes is absent, stands in for the two
# Hermes calls that path makes: the HERMES_HOME it resolves and the (empty) config of an isolated home.
_KANBAN_DDL = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT, status TEXT NOT NULL,
  created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER, tenant TEXT, result TEXT, skills TEXT,
  session_id TEXT, model_override TEXT, provider_override TEXT, block_kind TEXT);
CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, profile TEXT, status TEXT NOT NULL,
  started_at INTEGER NOT NULL, ended_at INTEGER, outcome TEXT, metadata TEXT);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, author TEXT NOT NULL,
  body TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL,
  payload TEXT, created_at INTEGER NOT NULL);
CREATE TABLE task_links (parent_id TEXT NOT NULL, child_id TEXT NOT NULL, PRIMARY KEY (parent_id, child_id));
"""


@contextlib.contextmanager
def _hermes_stand_ins() -> Iterator[None]:
    """``hermes_constants`` / ``hermes_cli.config`` stand-ins for the modules this interpreter cannot import (only
    those keys are added and removed: modules imported meanwhile stay loaded)."""
    out: dict[str, types.ModuleType] = {}
    if importlib.util.find_spec("hermes_constants") is None:
        out["hermes_constants"] = types.ModuleType("hermes_constants")
        out["hermes_constants"].__dict__.update(get_hermes_home=lambda: Path(os.environ["HERMES_HOME"]))
    if importlib.util.find_spec("hermes_cli") is None:
        out["hermes_cli"] = types.ModuleType("hermes_cli")  # no submodules: `kanban_db_path` falls back to the env
        out["hermes_cli.config"] = types.ModuleType("hermes_cli.config")
        out["hermes_cli.config"].__dict__.update(load_config_readonly=dict)  # an isolated home has no config.yaml
    sys.modules.update(out)
    try:
        yield
    finally:
        for name in out:
            sys.modules.pop(name, None)


def _kanban(home: Path) -> Any:
    return contextlib.closing(sqlite3.connect(home / "kanban.db"))


@contextlib.contextmanager
def _clean_room_home() -> Iterator[Path]:
    """`_home` seeded like `_seed` without Hermes: the same cards (raw SQL) and summaries."""
    from tests import test_summary_api_enrichment as enrichment

    with _hermes_stand_ins(), _home() as home:
        now = time.time()
        with _kanban(home) as conn, conn:
            conn.executescript(_KANBAN_DDL)
            enrichment._insert_cards(conn, now)
        enrichment._seed_summaries(now)
        yield home


def _change(home: Path, kind: str, n: int) -> None:
    """One history change of the restart property (``n`` keeps repeated changes distinct)."""
    from factonio import summaries, trail

    if kind == "comment":  # the rows Hermes `kanban_db.add_comment` writes
        with _kanban(home) as conn, conn:
            conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('t_def', 'tester', ?, ?)",
                         (f"change {n}", int(time.time())))
            conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES ('t_def', 'commented', ?, ?)",
                         (json.dumps({"author": "tester", "len": len(f"change {n}")}), int(time.time())))
    elif kind == "trail":
        trail.log_decision("approve_design", workstream="acme-api-other", phase="design", why=f"change {n}",
                           evidence={})
    elif kind == "summary":
        summaries.put_ready_sync("card_name", "t_def", {"title": f"x{n}"}, {"name": f"Renamed {n}"})
    elif kind == "unrelated":
        summaries.put_ready_sync("card_name", f"t_none_{n}", {"title": "x"}, {"name": "Unrelated"})


class TestStoreProperties(unittest.TestCase):
    if given is not None:
        _SCALAR = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=8),
                            st.floats(allow_nan=False, allow_infinity=False))
        _VALUE = st.recursive(_SCALAR, lambda inner: st.one_of(
            st.lists(inner, max_size=4), st.lists(inner, max_size=4).map(tuple),
            st.frozensets(st.one_of(st.integers(), st.text(max_size=4)), max_size=4),
            st.dictionaries(st.text(max_size=6), inner, max_size=4)), max_leaves=20)

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(_VALUE, st.data())
        def test_codec_is_total_exact_and_rejects_every_single_byte_change(self, value, data):
            entry = codec.Entry(("k", 1), (1, ("v",)), None, value)
            raw = codec.encode_entry(HEADER, entry)
            back = codec.decode_entry(HEADER, raw)
            self.assertEqual((back, codec.encode_value(back.payload)), (entry, codec.encode_value(value)))
            i = data.draw(st.integers(0, len(raw) - 1))
            flipped = raw[:i] + bytes([raw[i] ^ data.draw(st.integers(1, 255))]) + raw[i + 1:]
            for bad in (flipped, raw[:data.draw(st.integers(0, len(raw) - 1))]):
                with self.assertRaises(codec.EntryError):
                    codec.decode_entry(HEADER, bad)

        @settings(max_examples=12, deadline=None, derandomize=True, database=None)
        @given(st.lists(st.sampled_from(("comment", "trail", "summary", "unrelated", "none")), min_size=1, max_size=4))
        def test_restarts_serve_empty_store_bodies_and_project_what_a_live_process_projects(self, steps):
            with _clean_room_home() as home:
                self.assertEqual(_projected()[0], ["acme-api-names", "acme-api-other"])  # never a vacuous history
                live = _tables()
                for n, kind in enumerate(steps):
                    _change(home, kind, n)
                    _restart()
                    restarted, views = _projected()
                    _restore(live)  # the same history read by a process that never restarted
                    alive, live_views = _projected()
                    live = _tables()
                    _restart()
                    with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(home.parent / f"empty-{n}")}):
                        empty = _projected()[1]
                    self.assertEqual((restarted, views), (alive, live_views))
                    self.assertEqual(views, empty)
                    if kind in ("unrelated", "none"):
                        self.assertEqual(restarted, [])


if __name__ == "__main__":
    unittest.main()
