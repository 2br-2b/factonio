"""`repos.cache_gc` and `hermes factonio cache status|prune`: read-only status and owner-only, lock-safe pruning of the
persistent caches (`<P>/caches/`) and throwaway checkouts (`<P>/work/`)."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _make_repo

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import runtime as hr  # noqa: E402
from factonio.harness.dep_policy import SCHEMA_TAG  # noqa: E402
from factonio.repos import cache_gc  # noqa: E402

KEY = "a" * 64
ORPHAN = "0123456789abcdef"


def _mkdir(path: Path, mode: int = 0o700) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(mode)
    return path


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def _tree(top: Path) -> dict[str, tuple[int, int]]:
    """Every path below ``top`` (never followed) with its mode and size: a write anywhere changes it."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(top):
        for name in [*dirnames, *filenames]:
            st = os.lstat(os.path.join(dirpath, name))
            out[os.path.relpath(os.path.join(dirpath, name), top)] = (st.st_mode, st.st_size)
    return out


@contextlib.contextmanager
def _held(path: Path, mode: int = fcntl.LOCK_EX) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


class _Layout:
    """A registered Repository plus a populated ``<P>`` with tool caches, one sealed dep snapshot, an orphan cache
    root, a leftover ``.trash-*``, a stale and a live run directory and two ``mv-slots`` keys."""

    def __init__(self, home: Path) -> None:
        from factonio import repos

        repo = _make_repo(home)
        repos.add_repo("acme/api", local_path=str(repo), clone=False, inspect_remote=False)
        self.slug = next(iter(repos.list_repos()))
        self.plugin = home / "plugin-data" / "factonio"
        self.caches = _mkdir(self.plugin / "caches")
        self.root = _mkdir(hr.cache_root_path(home, f"repo:{self.slug}"))
        _write(self.root / "npm" / "pkg.tgz", 1000)
        self.deps = _mkdir(self.root / "deps")
        entry = _mkdir(self.deps / KEY)
        _write(entry / "tree" / "node_modules" / "x.js", 300)
        meta = {"schema": SCHEMA_TAG, "key": KEY, "tree": "node_modules", "file_count": 1, "dir_count": 1,
                "symlink_count": 0, "logical_bytes": 300, "created_at": 1}
        (entry / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        entry.chmod(0o500)
        (self.deps / f"{KEY}.used").touch()
        self.orphan = _mkdir(self.caches / ORPHAN)
        _write(self.orphan / "cargo" / "big", 2000)
        _write(self.caches / ".trash-dead" / "junk", 10)
        self.work = _mkdir(self.plugin / "work")
        _write(self.work / "mv-123-stale" / "checkout" / "f", 50)
        (self.work / "mv-123-stale.lock").touch()
        _write(self.work / "prove-456-live" / "f", 50)
        (self.work / "prove-456-live.lock").touch()
        self.slots = _mkdir(self.work / "mv-slots")
        _mkdir(self.slots / self.root.name / "slot-0")
        (self.slots / self.root.name / "slot-0.lock").touch()
        _mkdir(self.slots / ORPHAN / "slot-0")


def _cli():
    from tests.test_worktree_audit import _cli as worktree_cli

    return worktree_cli()


class TestCacheStatus(unittest.TestCase):
    def test_status_reports_every_area_and_is_strictly_read_only(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            with _held(lay.work / "prove-456-live.lock"), _held(lay.root / "slot-2.lock"), \
                    _held(lay.slots / lay.root.name / "slot-0.lock"), _held(lay.root / hr.INUSE_LOCK, fcntl.LOCK_SH):
                before = _tree(lay.plugin)
                res = cache_gc.cache_status()
                self.assertEqual(_tree(lay.plugin), before)
            self.assertTrue(res["ok"])
            (repo,) = res["repos"]
            self.assertEqual(repo["slug"], lay.slug)
            self.assertEqual(repo["cache_root"], {"id": lay.root.name, "exists": True, "usable": True, "in_use": True})
            self.assertEqual([(e["name"], e["bytes"], e["exact"]) for e in repo["cache_env"]], [("npm", 1000, True)])
            self.assertEqual((repo["deps"]["count"], repo["deps"]["bytes"]), (1, 300))
            self.assertRegex(repo["deps"]["last_used"], r"^\d{4}-\d\d-\d\dT")
            self.assertEqual(repo["busy_slots"], {"cache": [2], "mv": [0]})
            self.assertEqual([(o["name"], o["bytes"], o["busy"]) for o in res["caches"]["orphans"]],
                             [(ORPHAN, 2000, False), (".trash-dead", 10, False)])
            self.assertEqual(sorted(s["name"] for s in res["work"]["stale"]),
                             ["mv-123-stale", f"mv-slots/{ORPHAN}"])
            self.assertEqual(res["size_basis"], "logical")
            self.assertFalse((lay.root / "slot-0.lock").exists())  # probes create no lock file

            res = cache_gc.cache_status()  # nothing held any more
            self.assertEqual(res["repos"][0]["busy_slots"], {"cache": [], "mv": []})
            self.assertFalse(res["repos"][0]["cache_root"]["in_use"])
            self.assertIn("prove-456-live", [s["name"] for s in res["work"]["stale"]])

    def test_a_flocked_mv_slot_directory_is_a_busy_mv_slot(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            key = lay.slots / lay.root.name
            (key / "slot-0.lock").unlink()
            slot_dir = os.open(key / "slot-0", os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(slot_dir, fcntl.LOCK_EX)
                busy = cache_gc.cache_status()["repos"][0]["busy_slots"]
            finally:
                os.close(slot_dir)
            self.assertEqual(busy, {"cache": [], "mv": [0]})
            self.assertFalse((key / "slot-0.lock").exists())
            self.assertEqual(cache_gc.cache_status()["repos"][0]["busy_slots"], {"cache": [], "mv": []})

    def test_an_absent_root_and_an_unregistered_repo(self) -> None:
        from factonio.repos import RepoNotFoundError

        with isolated_hermes_home() as home:
            _make_repo(home)
            from factonio import repos

            repos.add_repo("acme/api", local_path=str(home / "svc"), clone=False, inspect_remote=False)
            res = cache_gc.cache_status()
            self.assertTrue(res["ok"])
            root = res["repos"][0]
            self.assertEqual((root["cache_root"]["exists"], root["cache_root"]["usable"]), (False, False))
            self.assertEqual((root["cache_env"], root["deps"]["count"], root["deps"]["last_used"]), ([], 0, None))
            with self.assertRaises(RepoNotFoundError):
                cache_gc.cache_status("nope/missing")

    def test_cache_env_dirs_name_the_effective_cache_env_keys(self) -> None:
        with mock.patch.object(cache_gc, "discover_harness", return_value={"manifest": {}}), \
                mock.patch.object(cache_gc, "effective_stack_metadata",
                                  return_value={"cache_env": {"NPM_CONFIG_CACHE": "{cache_dir}/npm",
                                                              "X": "{cache_dir}/npm/x", "UV": "{cache_dir}/uv"}}):
            self.assertEqual(cache_gc._cache_env_dirs({"path": "/r"}), {"npm": ["NPM_CONFIG_CACHE", "X"], "uv": ["UV"]})
        with mock.patch.object(cache_gc, "discover_harness", side_effect=OSError):
            self.assertEqual(cache_gc._cache_env_dirs({"path": "/r"}), {})

    def test_a_symlinked_or_writable_caches_or_work_area_is_refused_and_never_read(self) -> None:
        with isolated_hermes_home() as home, tempfile.TemporaryDirectory() as outside:
            lay = _Layout(home)
            _write(Path(outside) / ORPHAN / "f", 5)
            lay.caches.rename(home / "caches-real")
            lay.caches.symlink_to(outside, target_is_directory=True)
            lay.work.chmod(0o770)
            res = cache_gc.cache_status()
            self.assertFalse(res["ok"])
            self.assertEqual((res["caches"]["usable"], res["work"]["usable"]), (False, False))
            self.assertIn("symlink", res["caches"]["error"])
            self.assertEqual((res["caches"]["orphans"], res["work"]["stale"]), ([], []))
            self.assertEqual(res["repos"][0]["cache_root"], {"id": lay.root.name, "exists": False, "usable": False,
                                                             "in_use": False})
            with mock.patch.object(cache_gc.os, "getuid", return_value=os.getuid() + 1):
                self.assertEqual(cache_gc.area("work")[1] is not None, True)

    @unittest.skipIf(os.geteuid() == 0, "root ignores permission bits")
    def test_an_unwritable_root_a_group_readable_work_or_a_symlinked_plugin_dir_is_unusable(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            lay.root.chmod(0o500)
            lay.work.chmod(0o750)
            try:
                res = cache_gc.cache_status()
            finally:
                lay.root.chmod(0o700)
            self.assertFalse(res["repos"][0]["cache_root"]["usable"])
            self.assertEqual((res["ok"], res["caches"]["usable"], res["work"]["usable"]), (False, True, False))
        with isolated_hermes_home(fresh=True) as home, tempfile.TemporaryDirectory() as empty:
            plugin = home / "plugin-data" / "factonio"
            plugin.parent.mkdir(parents=True)
            plugin.symlink_to(empty, target_is_directory=True)
            res = cache_gc.cache_status()
            self.assertEqual((res["ok"], res["caches"]["usable"], res["work"]["usable"]), (False, False, False))
            self.assertEqual(os.listdir(empty), [])


class TestCachePrune(unittest.TestCase):
    def _prune(self, *selectors: str, dry_run: bool = False) -> dict:
        return cache_gc.prune_caches(None, selectors, dry_run=dry_run)

    def test_owner_only_selector_required_and_unsafe_rmtree_refused(self) -> None:
        with isolated_hermes_home():
            with mock.patch.object(cache_gc, "in_worker_context", return_value=True):
                with self.assertRaisesRegex(ValueError, "owner-only"):
                    self._prune("deps")
            with self.assertRaisesRegex(ValueError, "selector"):
                self._prune()
            self.assertEqual(cache_gc.prune_caches(None, iter(("work",)), dry_run=True)["selectors"], ["work"])
            with mock.patch.object(cache_gc.shutil.rmtree, "avoids_symlink_attacks", False):
                with self.assertRaisesRegex(ValueError, "symlink attacks"):
                    self._prune("work")

    def test_dry_run_reports_everything_and_changes_nothing(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            before = _tree(lay.plugin)
            res = self._prune(*cache_gc.SELECTORS, dry_run=True)
            self.assertEqual(_tree(lay.plugin), before)
            self.assertTrue(res["ok"], res)
            self.assertEqual(sorted((r["kind"], r["name"]) for r in res["removed"]), sorted([
                ("deps", KEY), ("orphans", ORPHAN), ("orphans", ".trash-dead"), ("tool_caches", "npm"),
                ("work", "mv-123-stale"), ("work", "prove-456-live"), ("work", f"mv-slots/{ORPHAN}")]))
            self.assertGreaterEqual(res["reclaimed_bytes"], 300 + 1000 + 2000 + 10 + 50 + 50)
            self.assertTrue(res["dry_run"])

    def test_prune_removes_only_unlocked_entries_through_same_fs_trash(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            trashed: list[Path] = []
            real_remove = cache_gc.remove_temp_dir

            def remove(path: Path) -> bool:
                trashed.append(path)
                return real_remove(path)

            with _held(lay.work / "prove-456-live.lock"), mock.patch.object(cache_gc, "remove_temp_dir", remove):
                res = self._prune(*cache_gc.SELECTORS)
            self.assertTrue(res["ok"], res)
            self.assertEqual([(b["kind"], b["name"]) for b in res["busy"]], [("work", "prove-456-live")])
            self.assertTrue((lay.work / "prove-456-live" / "f").is_file())
            for gone in (lay.deps / KEY, lay.deps / f"{KEY}.used", lay.deps / f"{KEY}.lock", lay.root / "npm",
                         lay.orphan, lay.caches / ".trash-dead", lay.work / "mv-123-stale",
                         lay.work / "mv-123-stale.lock", lay.slots / ORPHAN):
                self.assertFalse(os.path.lexists(gone), gone)
            self.assertTrue((lay.slots / lay.root.name / "slot-0").is_dir())  # a registered Repository's slots stay
            self.assertTrue(lay.deps.is_dir())
            self.assertTrue(trashed)
            for path in trashed:
                self.assertTrue(path.name.startswith(".trash-"), path)
                self.assertIn(path.parent, (lay.caches, lay.work))
                self.assertFalse(os.path.lexists(path))
            self.assertEqual(sorted(n for n in os.listdir(lay.caches)), sorted([lay.root.name]))
            self.assertGreaterEqual(res["reclaimed_bytes"], 300 + 1000 + 2000 + 10 + 50)

    def test_a_real_prune_reports_exactly_what_its_dry_run_reported(self) -> None:
        for selectors in (("deps", "orphans"), cache_gc.SELECTORS):
            with self.subTest(selectors=selectors), isolated_hermes_home() as home:
                _Layout(home)
                dry = self._prune(*selectors, dry_run=True)
                real = self._prune(*selectors)
                self.assertTrue(real["ok"], real)

                def items(res: dict) -> list[tuple]:
                    return sorted((r["kind"], r["repo"], r["name"], r["bytes"]) for r in res["removed"])

                self.assertEqual(items(real), items(dry))
                self.assertEqual(real["reclaimed_bytes"], dry["reclaimed_bytes"])
                self.assertEqual([r["name"] for r in real["removed"] if r["name"].startswith(".trash-")],
                                 [".trash-dead"])  # never a .trash-<random> this run staged itself

    def test_held_locks_keep_entries_busy(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            with _held(lay.deps / ".store.lock", fcntl.LOCK_SH), _held(lay.root / hr.INUSE_LOCK, fcntl.LOCK_SH), \
                    _held(lay.orphan / hr.INUSE_LOCK, fcntl.LOCK_SH), _held(lay.slots / ORPHAN / "slot-3.lock"):
                res = self._prune("deps", "tool_caches", "orphans", "work")
            self.assertEqual(sorted((b["kind"], b["name"]) for b in res["busy"]), sorted([
                ("deps", KEY), ("tool_caches", "npm"), ("orphans", ORPHAN), ("work", f"mv-slots/{ORPHAN}")]))
            for kept in (lay.deps / KEY / "meta.json", lay.root / "npm" / "pkg.tgz", lay.orphan / "cargo" / "big",
                         lay.slots / ORPHAN / "slot-0"):
                self.assertTrue(os.path.lexists(kept), kept)
            with _held(lay.deps / f"{KEY}.lock", fcntl.LOCK_SH):
                res = self._prune("deps")
            self.assertEqual([b["name"] for b in res["busy"]], [KEY])
            self.assertTrue((lay.deps / KEY).is_dir())
            slot_dir = os.open(lay.slots / ORPHAN / "slot-0", os.O_RDONLY | os.O_DIRECTORY)
            try:  # a run holding the slot directory itself (its slot-<n>.lock unlinked meanwhile)
                fcntl.flock(slot_dir, fcntl.LOCK_EX)
                stale = cache_gc.cache_status()["work"]["stale"]
                res = self._prune("work")
            finally:
                os.close(slot_dir)
            self.assertNotIn(f"mv-slots/{ORPHAN}", [s["name"] for s in stale])
            self.assertIn(("work", f"mv-slots/{ORPHAN}"), [(b["kind"], b["name"]) for b in res["busy"]])
            self.assertTrue((lay.slots / ORPHAN / "slot-0").is_dir())

    def test_an_active_dep_store_or_cache_slot_keeps_its_root_busy(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            checkout = hr.cache_root_path(home, f"path:{home / 'checkout'}")  # an unregistered (orphan) root
            _write(checkout / "deps" / KEY / "tree" / "x", 5)
            _write(lay.root / "npm" / "slot-0" / "y", 5)
            with _held(checkout / "deps" / ".store.lock", fcntl.LOCK_SH), _held(lay.root / "slot-0.lock"):
                status = cache_gc.cache_status()
                res = self._prune("orphans", "tool_caches")
            self.assertIn((checkout.name, True), [(o["name"], o["busy"]) for o in status["caches"]["orphans"]])
            self.assertEqual(sorted((b["kind"], b["name"]) for b in res["busy"]),
                             [("orphans", checkout.name), ("tool_caches", "npm")])
            self.assertTrue((checkout / "deps" / KEY / "tree" / "x").is_file())
            self.assertTrue((lay.root / "npm" / "slot-0" / "y").is_file())
            self.assertFalse(lay.orphan.exists())  # a free orphan still goes
            _mkdir(lay.orphan)
            with _held(lay.orphan / "slot-7.lock"):
                res = self._prune("orphans")
            self.assertEqual(([b["name"] for b in res["busy"]], [r["name"] for r in res["removed"]]),
                             ([ORPHAN], [checkout.name]))
            self.assertEqual(sorted(r["name"] for r in self._prune("orphans", "tool_caches")["removed"]), [ORPHAN, "npm"])

    def test_a_scoped_cache_root_in_use_is_kept_by_tool_cache_prune(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            with hr.cache_root_scope(home, {"N": "{cache_dir}/npm"}, f"repo:{lay.slug}") as (root, warnings):
                self.assertEqual((root, warnings), (str(lay.root), []))
                res = self._prune("tool_caches")
                self.assertEqual([b["name"] for b in res["busy"]], ["npm"])
            self.assertEqual([r["name"] for r in self._prune("tool_caches")["removed"]], ["npm"])

    def test_a_scoped_tool_cache_below_deps_tmp_is_kept_by_deps_prune(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            _write(lay.deps / ".tmp-uv" / "wheel", 7)
            with hr.cache_root_scope(home, {"UV_CACHE_DIR": "{cache_dir}/deps/.tmp-uv"}, f"repo:{lay.slug}") as (
                    root, warnings):
                self.assertEqual((root, warnings), (str(lay.root), []))
                res = self._prune("deps")
                self.assertIn(".tmp-uv", [b["name"] for b in res["busy"]])
                self.assertTrue((lay.deps / ".tmp-uv" / "wheel").is_file())
            self.assertIn(".tmp-uv", [r["name"] for r in self._prune("deps")["removed"]])

    def test_a_scoped_tool_cache_at_a_deps_key_name_is_kept_by_deps_prune(self) -> None:
        tool = "b" * 64
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            _write(lay.deps / tool / "wheel", 7)
            with hr.cache_root_scope(home, {"UV_CACHE_DIR": f"{{cache_dir}}/deps/{tool}"}, f"repo:{lay.slug}") as (
                    root, warnings):
                self.assertEqual((root, warnings), (str(lay.root), []))
                res = self._prune("deps")
                self.assertEqual(sorted(b["name"] for b in res["busy"]), sorted([KEY, tool]))
                self.assertTrue((lay.deps / tool / "wheel").is_file())
            self.assertEqual(sorted(r["name"] for r in self._prune("deps")["removed"]), sorted([KEY, tool]))
            self.assertFalse((lay.deps / tool).exists())

    def test_a_root_recreated_while_a_prune_waits_on_its_old_lock_is_kept(self) -> None:
        """Prune B opens an orphan root's ``.inuse.lock``; prune A removes that root; a `cache_root_scope` recreates
        it and holds the new lock shared; B's lock on the deleted inode must not let it remove the live root."""
        approval, env = "path:/independent-checkout", {"UV_CACHE_DIR": "{cache_dir}/uv"}
        with isolated_hermes_home() as home, contextlib.ExitStack() as live:
            with hr.cache_root_scope(home, env, approval) as (path, _):
                root = Path(path)
            _write(root / "uv" / "old", 5)
            old_lock = os.lstat(root / hr.INUSE_LOCK).st_ino
            real_flock, fired = fcntl.flock, []

            def interleave(fd: int, op: int) -> None:
                if os.fstat(fd).st_ino == old_lock and not fired:
                    fired.append(fd)
                    with mock.patch.object(fcntl, "flock", real_flock):
                        self.assertEqual([r["name"] for r in self._prune("orphans")["removed"]], [root.name])
                        self.assertEqual(live.enter_context(hr.cache_root_scope(home, env, approval)), (str(root), []))
                    _write(root / "uv" / "live", 5)
                real_flock(fd, op)

            with mock.patch.object(fcntl, "flock", interleave):
                res = self._prune("orphans")
            self.assertEqual(([b["name"] for b in res["busy"]], res["removed"]), ([root.name], []))
            self.assertTrue((root / "uv" / "live").is_file())

    def test_an_entry_replaced_while_its_locks_are_taken_is_kept(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            real_hold_all = cache_gc._hold_all

            def hold_all(stack: contextlib.ExitStack, cand: cache_gc.Candidate, create: bool) -> bool:
                if cand.name == "mv-123-stale" and create:
                    cand.path.rename(lay.work / "moved")
                    _write(cand.path / "new", 5)
                return real_hold_all(stack, cand, create)

            with mock.patch.object(cache_gc, "_hold_all", hold_all):
                res = self._prune("work")
            self.assertIn("mv-123-stale", [b["name"] for b in res["busy"]])
            self.assertTrue((lay.work / "mv-123-stale" / "new").is_file())
            slot = _mkdir(lay.slots / ORPHAN / "slot-0")  # the free key just went with the rest of work/
            real_flock = fcntl.flock

            def swap_slot_dir(fd: int, op: int) -> None:
                if os.fstat(fd).st_ino == os.lstat(slot).st_ino:  # a run replaces slot-0/ before the lock lands
                    slot.rename(lay.slots / ORPHAN / "old")
                    _mkdir(slot)
                real_flock(fd, op)

            with mock.patch.object(fcntl, "flock", swap_slot_dir):
                res = self._prune("work")
            self.assertIn(f"mv-slots/{ORPHAN}", [b["name"] for b in res["busy"]])
            self.assertTrue(slot.is_dir())

    def test_a_refused_area_is_an_error_and_left_untouched(self) -> None:
        with isolated_hermes_home() as home, tempfile.TemporaryDirectory() as outside:
            lay = _Layout(home)
            _write(Path(outside) / "mv-1-x" / "f", 5)
            lay.work.rename(home / "work-real")
            lay.work.symlink_to(outside, target_is_directory=True)
            (lay.caches / ".trash-link").symlink_to(outside, target_is_directory=True)  # never followed or removed
            res = self._prune("work", "orphans")
            self.assertTrue((lay.caches / ".trash-link").is_symlink())
            self.assertNotIn(".trash-link", [r["name"] for r in res["removed"]])
            self.assertFalse(res["ok"])
            self.assertEqual([(e["kind"], e["name"]) for e in res["errors"]], [("work", "work")])
            self.assertTrue((Path(outside) / "mv-1-x" / "f").is_file())
            self.assertFalse(lay.orphan.exists())  # the usable caches/ area was still pruned

    def test_a_rename_failure_is_reported_and_the_entry_kept(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            with mock.patch.object(cache_gc.os, "rename", side_effect=PermissionError(13, "Permission denied")):
                res = self._prune("orphans")
            self.assertFalse(res["ok"])
            self.assertEqual({e["error"] for e in res["errors"]}, {"Permission denied"})
            self.assertTrue(lay.orphan.is_dir())


    def test_a_leftover_that_cannot_be_unlinked_still_removes_the_renamed_entry(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            real_unlink = os.unlink

            def unlink(path: Any, *args: Any, **kw: Any) -> None:
                if str(path).endswith(".used"):
                    raise PermissionError(13, "Permission denied")
                real_unlink(path, *args, **kw)

            with mock.patch.object(cache_gc.os, "unlink", side_effect=unlink):
                res = self._prune("deps")
            self.assertEqual([r["name"] for r in res["removed"]], [KEY])
            (error,) = res["errors"]
            self.assertRegex(error["error"], rf"^renamed to \.trash-[0-9a-f]{{16}}; {KEY}\.used could not be removed")
            self.assertFalse(os.path.lexists(lay.deps / KEY))
            self.assertEqual([n for n in os.listdir(lay.deps) if n.startswith(".trash-")], [])  # removed by finish

    def test_a_capped_measurement_makes_the_reclaimed_total_a_lower_bound(self) -> None:
        from factonio.repos.worktrees import SizeReport

        with isolated_hermes_home() as home:
            _Layout(home)
            res = self._prune("orphans", dry_run=True)
            self.assertTrue(res["reclaimed_exact"])
            with mock.patch.object(cache_gc, "logical_size", return_value=SizeReport(2048, 0, False)):
                res = self._prune("orphans", dry_run=True)
                code, out, _ = _cli()("cache", "prune", "--orphans", "--dry-run")
            self.assertFalse(res["reclaimed_exact"])
            self.assertEqual(code, 0)
            self.assertIn("Reclaimable: >=4.0 KiB", out)


class TestCacheCli(unittest.TestCase):
    def test_status_prune_exit_codes(self) -> None:
        with isolated_hermes_home() as home:
            lay = _Layout(home)
            run = _cli()
            code, out, _ = run("cache", "status", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["repos"][0]["slug"], lay.slug)
            code, out, _ = run("cache", "status")
            self.assertEqual(code, 0)
            self.assertIn("cache root", out)
            self.assertIn("logical", out)

            code, out, err = run("cache", "prune")
            self.assertEqual(code, 2)
            self.assertIn("--deps", err)
            code, out, _ = run("cache", "prune", "--json")
            self.assertEqual((code, json.loads(out)["ok"]), (2, False))

            with mock.patch.object(cache_gc, "in_worker_context", return_value=True):
                code, out, _ = run("cache", "prune", "--deps", "--json")
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertIn("owner-only", json.loads(out)["error"])
            self.assertTrue((lay.deps / KEY).is_dir())

            code, out, _ = run("cache", "prune", "--orphans", "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn("Would remove", out)
            self.assertTrue(lay.orphan.is_dir())
            code, out, _ = run("cache", "prune", lay.slug, "--tool-caches", "--orphans")
            self.assertEqual(code, 0)
            self.assertIn("Removed", out)
            self.assertFalse(lay.orphan.exists())
            code, _, _ = run("cache", "status", "nope/missing")
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
