"""Persistent per-repository `{cache_dir}` root (`runtime.cache_root_scope`): one fail-closed, `0700` root outside
every checkout, keyed by the approval key and shared by setup, hooks, read-only probes and later runs, while the
built-in `HOOK_CACHE_ENV` Python caches stay per hook and throwaway."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _git, _harnessed_repo, _make_repo, approval_stub, approve_test_repo

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import approval as ha
from factonio.harness import runtime as hr


def _manifest(repo: Path) -> Path:
    return repo / ".factonio" / "harness.json"


def _load(repo: Path) -> dict[str, Any]:
    return json.loads(_manifest(repo).read_text(encoding="utf-8"))


def _save(repo: Path, data: dict[str, Any]) -> None:
    _manifest(repo).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


_MARKER = "import os; p = os.path.join(os.environ['MY_CACHE_DIR'], 'marker'); "


class TestPersistentCacheRoot(unittest.TestCase):
    """`{cache_dir}` resolves to ONE persistent per-repository root shared by setup, hooks and read-only probes."""

    def _cache_repo(self, home: Path, out: Path, sub: str = "shared") -> Path:
        """A v3 harness whose ``writer`` hook warms ``MY_CACHE_DIR`` (``{cache_dir}/<sub>``, recording its path in
        ``out``), whose ``reader`` hook and read-only ``tests`` probe require that warm marker."""
        repo = _harnessed_repo(home)
        data = _load(repo)
        warm = "open(p + '.tmp', 'w').write('warm'); os.replace(p + '.tmp', p); "  # atomic: hooks may run in parallel
        writer = _py(_MARKER + warm + f"open({str(out)!r}, 'w').write(os.environ['MY_CACHE_DIR'])")
        reader = _py(_MARKER + "import sys, time; [time.sleep(0.05) for _ in range(100) if not os.path.exists(p)]; "
                     "sys.exit(0 if open(p).read() == 'warm' else 7)")  # waits for a parallel writer
        data["hooks"] = [{"name": "writer", "kind": "custom", "optional": False, "command": writer},
                         {"name": "reader", "kind": "static_check", "optional": False, "command": reader}]
        data["feature_map"][2].update(read_only=True, commands=[shlex.join(reader)])
        _save(repo, {**data, "cache_env": {"MY_CACHE_DIR": "{cache_dir}/" + sub}})
        _commit_all(repo, "cache env hooks")
        approve_test_repo(repo)
        return repo

    def _clean(self, repo: Path) -> None:
        self.assertEqual(_git(repo, "status", "--porcelain", "--ignored"), "")

    def test_cache_root_path_is_keyed_by_the_approval_key_outside_the_checkout(self) -> None:
        root = hr.cache_root_path(Path("/h"), "repo:acme")
        self.assertEqual(root, Path("/h/plugin-data/factonio/caches") / hashlib.sha256(b"repo:acme").hexdigest()[:16])
        self.assertNotEqual(root, hr.cache_root_path(Path("/h"), "path:/src/acme"))

    def test_a_shared_root_is_reused_as_is_and_never_removed(self) -> None:
        with tempfile.TemporaryDirectory() as shared:
            for cache_env in ({"X": "{cache_dir}/x"}, None):
                with hr.cache_root_scope(Path(shared), cache_env, shared=shared) as scope:
                    self.assertEqual(scope, (shared, []))
                self.assertTrue(os.path.isdir(shared))

    def test_hooks_across_runs_and_read_only_probes_share_the_persistent_root(self) -> None:
        from factonio.harness import check_harness, run_harness_hooks, run_read_only_probes

        with isolated_hermes_home() as home:
            out = home / "cache-path"
            repo = self._cache_repo(home, out)
            first = run_harness_hooks(repo, kinds=["custom"])
            second = run_harness_hooks(repo, kinds=["static_check"])  # a later call still sees the warm marker
            probes = run_read_only_probes(repo)
            self.assertEqual((first["ok"], second["ok"], probes["ok"]), (True, True, True), (second, probes))
            self.assertEqual((first["warnings"], second["warnings"], probes["warnings"]), ([], [], []))
            root = hr.cache_root_path(home, ha.resolve_approval_key(repo))
            self.assertEqual(out.read_text(), os.path.realpath(root / "shared"))
            self.assertEqual(stat.S_IMODE(os.lstat(root).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(root.parent).st_mode), 0o700)
            chk = check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
            self.assertTrue(chk["ok"], chk["errors"])
            self.assertNotIn(hr.CACHE_ROOT_WARNING, chk["warnings"])
            self._clean(repo)

    def test_an_unusable_root_falls_back_to_one_throwaway_dir_per_check_and_writes_nothing_through_it(self) -> None:
        from factonio.harness import check_harness, run_mechanical_checks

        def symlinked_caches(caches: Path, outside: Path) -> None:
            caches.symlink_to(outside, target_is_directory=True)

        def symlinked_root(caches: Path, outside: Path) -> None:
            caches.mkdir()
            (caches / root_name).symlink_to(outside, target_is_directory=True)

        def internal_symlink(caches: Path, _: Path) -> None:  # stays inside the root, still never written through
            (caches / root_name / "target").mkdir(parents=True)
            (caches / root_name / "shared").symlink_to(caches / root_name / "target", target_is_directory=True)

        cases = {
            "internal symlink": (internal_symlink, False),
            "symlinked caches": (symlinked_caches, False),
            "symlinked repo root": (symlinked_root, False),
            "caches is a file": (lambda caches, _: caches.write_text("x"), False),
            "foreign owner": (lambda caches, _: (caches / root_name).mkdir(parents=True), True),
        }
        real_root = hr.persistent_cache_root

        def foreign_root(key: str, cache_env: Any = None, slotted: Any = None) -> tuple[str, Optional[str]]:
            with mock.patch.object(hr.os, "getuid", return_value=os.getuid() + 1):  # only the root sees another uid
                return real_root(key, cache_env, slotted)

        for label, (plant, foreign) in cases.items():
            with self.subTest(label), isolated_hermes_home() as home, tempfile.TemporaryDirectory() as outside:
                out = home / "cache-path"
                repo = self._cache_repo(home, out)
                caches = home / "plugin-data" / "factonio" / "caches"
                caches.parent.mkdir(parents=True, exist_ok=True)
                root_name = hr.cache_root_path(home, ha.resolve_approval_key(repo)).name
                plant(caches, Path(outside))
                with mock.patch.object(hr, "persistent_cache_root", foreign_root if foreign else real_root):
                    chk = check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
                    first = out.read_text()
                    mech = run_mechanical_checks(str(repo))
                    path, warning = hr.persistent_cache_root(ha.resolve_approval_key(repo), TestCacheRootFailsClosed.ENV)
                shutil.rmtree(path)
                # the read-only probe reads the marker the hooks warmed in the check's ONE throwaway dir
                self.assertTrue(chk["ok"], chk["errors"])
                self.assertEqual((chk["hook_results"]["passed"], chk["read_only_probes_results"]["passed"]), (2, 1))
                self.assertTrue(mech["ok"], mech["errors"])
                self.assertEqual(chk["warnings"].count(hr.CACHE_ROOT_WARNING), 1, chk["warnings"])
                self.assertEqual(warning, hr.CACHE_ROOT_WARNING)
                for used in (first, out.read_text()):
                    self.assertFalse(Path(used).is_relative_to(caches))
                    self.assertFalse(os.path.lexists(used), "the throwaway cache dir must be removed")
                self.assertEqual(os.listdir(outside), [])
                if foreign:
                    self.assertEqual(os.listdir(caches / root_name), [])
                if label == "internal symlink":
                    self.assertEqual(os.listdir(caches / root_name / "target"), [])
                self._clean(repo)

    def test_an_internal_symlink_below_the_root_falls_back_once_for_setup_hooks_and_probes(self) -> None:
        from factonio.harness import check_harness

        cache_env = {"MY_CACHE_DIR": "{cache_dir}/linked/created"}
        with isolated_hermes_home() as home:
            out, setup_out = home / "cache-path", home / "setup-cache"
            repo = self._cache_repo(home, out, "linked/created")
            data = _load(repo)
            data["setup_steps"] = [{"cwd": ".", "argv": _py(
                _MARKER + f"open({str(setup_out)!r}, 'w').write(os.environ['MY_CACHE_DIR'])")}]
            _save(repo, data)
            _commit_all(repo, "cache env setup")
            approve_test_repo(repo)
            root = hr.cache_root_path(home, ha.resolve_approval_key(repo))
            (root / "target").mkdir(parents=True)
            (root / "linked").symlink_to(root / "target", target_is_directory=True)
            with hr.cache_root_scope(repo, cache_env) as (scoped, warnings):
                self.assertEqual(warnings, [hr.CACHE_ROOT_WARNING])
                self.assertFalse(Path(scoped).is_relative_to(root))
            self.assertFalse(os.path.lexists(scoped))
            chk = check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
            self.assertTrue(chk["ok"], chk["errors"])
            self.assertEqual((chk["setup"]["ok"], chk["hook_results"]["passed"],
                              chk["read_only_probes_results"]["passed"]), (True, 2, 1))
            self.assertEqual(chk["warnings"].count(hr.CACHE_ROOT_WARNING), 1, chk["warnings"])
            self.assertEqual(setup_out.read_text(), out.read_text())  # ONE throwaway root for the whole check
            self.assertFalse(Path(out.read_text()).is_relative_to(root))
            self.assertFalse(os.path.lexists(out.read_text()), "the throwaway cache dir must be removed")
            self.assertEqual(os.listdir(root / "target"), [])  # nothing created through the symlink
            self._clean(repo)

    def test_setup_steps_resolve_cache_env_under_the_same_root(self) -> None:
        with isolated_hermes_home() as home, hr.open_runner_session(home) as host:
            out = home / "setup-cache"
            write = _py(f"import os; open({str(out)!r}, 'w').write(os.environ['MY_CACHE_DIR'])")
            res = hr.run_setup_steps(home, [{"cwd": ".", "argv": write}], 30,
                                     cache_env={"MY_CACHE_DIR": "{cache_dir}/s"}, runner_session=host,
                                     approval_key="repo:acme")
            self.assertEqual((res["ok"], res["warnings"]), (True, []))
            self.assertEqual(out.read_text(), os.path.realpath(hr.cache_root_path(home, "repo:acme") / "s"))

    def test_setup_fails_closed_without_running_when_a_cache_entry_escapes_the_root(self) -> None:
        with isolated_hermes_home() as home, hr.open_runner_session(home) as host, \
                tempfile.TemporaryDirectory() as outside:
            out = home / "setup-ran"
            root = Path(hr.persistent_cache_root("repo:acme")[0])
            (root / "s").symlink_to(outside, target_is_directory=True)
            step = [{"cwd": ".", "argv": _py(f"open({str(out)!r}, 'w')")}]
            # planted after the caller's scope validated its root: refused, nothing ran
            res = hr.run_setup_steps(home, step, 30, cache_env={"MY_CACHE_DIR": "{cache_dir}/s"}, runner_session=host,
                                     approval_key="repo:acme", cache_root=str(root))
            self.assertEqual((res["ok"], res["status"], res["label"]), (False, "fail", "setup_steps"))
            self.assertIn("cache_env MY_CACHE_DIR resolves outside", res["error"])
            self.assertFalse(out.exists())
            # present when the scope opens: the call falls back to a throwaway root instead
            fallback = hr.run_setup_steps(home, step, 30, cache_env={"MY_CACHE_DIR": "{cache_dir}/s"},
                                          runner_session=host, approval_key="repo:acme")
            self.assertEqual((fallback["ok"], fallback["warnings"]), (True, [hr.CACHE_ROOT_WARNING]))
            self.assertEqual(os.listdir(outside), [])

    def test_an_internal_symlink_planted_mid_run_fails_closed_without_writing_through_it(self) -> None:
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home() as home, approval_stub():
            repo = _make_repo(home)
            root = Path(hr.persistent_cache_root("repo:acme")[0])
            (root / "target").mkdir()
            (root / "linked").symlink_to(root / "target", target_is_directory=True)
            linked = {"MY_CACHE_DIR": "{cache_dir}/linked/created", "NPM_CONFIG_CACHE": "{cache_dir}/linked"}
            for env in ({"MY_CACHE_DIR": linked["MY_CACHE_DIR"]}, {"NPM_CONFIG_CACHE": linked["NPM_CONFIG_CACHE"]}):
                with self.subTest(env=env):
                    with self.assertRaisesRegex(ValueError, "could not be created"):
                        hr.cache_env_vars(None, env, str(root), repo)
                    with self.assertRaisesRegex(ValueError, "could not be created"), \
                            hr.hook_cache_vars(None, env, str(root), str(home / "scratch"), repo):
                        pass
            hooks = [{"name": "h", "kind": "custom", "command": "true"}]
            res = run_harness_hooks(repo, hooks=hooks, cache_env=linked, approval_key="repo:acme",
                                    cache_root=str(root))
            self.assertEqual((res["ok"], res["failed_required"]), (False, ["h"]))
            self.assertIn("hook did not run: cache_env", res["results"][0]["stderr"])
            self.assertEqual(os.listdir(root / "target"), [])

    def test_mechanical_verify_keys_setup_hooks_and_probes_by_the_registered_checkout(self) -> None:
        from factonio.harness import run_mechanical_verify_local

        for unusable in (False, True):
            with self.subTest(unusable=unusable), isolated_hermes_home(fresh=True) as home, \
                    tempfile.TemporaryDirectory() as outside:
                out, setup_out = home / "cache-path", home / "setup-cache"
                (home / "plugin-data" / "factonio").mkdir(parents=True, mode=0o700)  # a usable work root: no warning
                repo = self._cache_repo(home, out)
                data = _load(repo)
                data["setup_steps"] = [{"cwd": ".", "argv": _py(  # setup warms the cache for the (parallel) hooks
                    _MARKER + "open(p, 'w').write('warm'); "
                    f"open({str(setup_out)!r}, 'w').write(os.environ['MY_CACHE_DIR'])")}]
                _save(repo, data)
                head = _commit_all(repo, "cache env setup")
                approve_test_repo(repo)
                caches = home / "plugin-data" / "factonio" / "caches"
                if unusable:  # setup, hooks and probes still share the run's ONE throwaway root
                    caches.parent.mkdir(parents=True, exist_ok=True)
                    caches.symlink_to(outside, target_is_directory=True)
                res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=head)
                self.assertEqual(res["mechanical_checks"]["status"], "pass", res["public_errors"])
                self.assertEqual(setup_out.read_text(), out.read_text())
                self.assertEqual(res["warnings"], [hr.CACHE_ROOT_WARNING] if unusable else [])
                if unusable:
                    self.assertFalse(Path(out.read_text()).is_relative_to(caches))
                    self.assertFalse(os.path.lexists(out.read_text()), "the throwaway cache dir must be removed")
                    self.assertEqual(os.listdir(outside), [])
                else:  # never the clone's own key
                    want = os.path.realpath(hr.cache_root_path(home, ha.resolve_approval_key(repo)) / "shared")
                    self.assertEqual(out.read_text(), want)
                self._clean(repo)


class TestCacheEnvRuns(unittest.TestCase):
    """Read-only probes get the shared ``cache_env``; the built-in Python caches stay per hook and throwaway."""

    ENV_PROBE = (f"{shlex.quote(sys.executable)} -c \"import os; "
                 "print(os.environ.get('MY_CACHE_DIR'), os.environ['PYTHONDONTWRITEBYTECODE'])\"")

    def test_read_only_probes_resolve_cache_env_under_the_persistent_root(self):
        from factonio.harness import run_read_only_probes
        from factonio.harness.approval import resolve_approval_key
        from factonio.harness.runtime import cache_root_path

        fmap = [{"id": "q", "read_only": True, "commands": [self.ENV_PROBE]}]
        with isolated_hermes_home() as home, approval_stub():
            repo = _make_repo(home)
            res = run_read_only_probes(repo, feature_map=fmap, cache_env={"MY_CACHE_DIR": "{cache_dir}/q"})
            keyed = run_read_only_probes(repo, feature_map=fmap, cache_env={"MY_CACHE_DIR": "{cache_dir}/q"},
                                         approval_key="repo:acme")
            plain = run_read_only_probes(repo, feature_map=fmap)  # no harness.json: no effective cache_env
            self.assertEqual(_git(repo, "status", "--porcelain", "--ignored"), "")
        for probe, key in ((res, resolve_approval_key(str(repo))), (keyed, "repo:acme")):
            self.assertTrue(probe["ok"], probe)
            want = os.path.realpath(cache_root_path(home, key) / "q")
            self.assertEqual([r["stdout"] for r in probe["results"][0]["runs"]], [f"{want} 1\n"] * 2)
        self.assertTrue(plain["ok"], plain)
        self.assertEqual(plain["results"][0]["runs"][0]["stdout"], "None 1\n")

    def test_hooks_without_cache_env_keep_per_hook_throwaway_python_caches_and_no_persistent_root(self):
        """Schema v2 (and explicit hooks) have no `cache_env`: only the per-hook `HOOK_CACHE_ENV` dirs exist."""
        from factonio.harness import run_harness_hooks

        probe = 'printf "%s|%s|%s" "$PYTHONPYCACHEPREFIX" "$MYPY_CACHE_DIR" "$RUFF_CACHE_DIR"'
        hooks = [{"name": f"probe-{i}", "kind": "custom", "command": probe} for i in range(2)]
        with isolated_hermes_home() as home, approval_stub():
            repo = _make_repo(home)
            res = run_harness_hooks(repo, hooks=hooks)
            self.assertTrue(res["ok"], res["results"])
            self.assertEqual(res["warnings"], [])
            dirs = [r["stdout"].split("|") for r in res["results"]]
            parents = {str(Path(d).parent) for d in dirs[0] + dirs[1]}
            self.assertEqual(len(parents), 2, parents)  # one cache dir per hook
            self.assertFalse(any(os.path.lexists(p) for p in parents), "per-hook caches must be removed")
            self.assertFalse((home / "plugin-data" / "factonio" / "caches").exists())


class TestNpmCacheSlots(unittest.TestCase):
    """Each hook holds its own flock'd persistent `slot-<n>` of every `PARALLEL_UNSAFE_CACHE_ENV_KEYS` cache, so no
    two hooks (concurrent in one run or across overlapping runs) share one; every other key stays shared."""

    CACHE_ENV = {"NPM_CONFIG_CACHE": "{cache_dir}/npm", "GOCACHE": "{cache_dir}/go", "MYPY_CACHE_DIR": "{cache_dir}/mypy"}

    def _run(self, repo: Path, parallel: bool, barrier: Optional[Path] = None) -> list[list[str]]:
        from factonio.harness import run_harness_hooks

        if barrier is not None:
            barrier.mkdir()
        wait = "" if barrier is None else (  # both hooks hold their slot at once
            f"import pathlib, time; b = pathlib.Path({str(barrier)!r}); (b / str(os.getpid())).touch(); "
            "[time.sleep(0.05) for _ in range(200) if len(list(b.iterdir())) < 2]; ")
        probe = _py("import os; " + wait + "print('|'.join(os.environ[k] for k in "
                    "('NPM_CONFIG_CACHE', 'GOCACHE', 'MYPY_CACHE_DIR')), end='')")
        hooks = [{"name": f"formal-{i}", "kind": "custom", "command": shlex.join(probe)} for i in range(2)]
        with mock.patch.dict(os.environ, {hr.PARALLEL_HOOKS_ENV: ""}):
            res = run_harness_hooks(repo, hooks=hooks, cache_env=self.CACHE_ENV, parallel_hooks=parallel,
                                    approval_key="repo:acme")
        self.assertTrue(res["ok"], res["results"])
        return [r["stdout"].split("|") for r in res["results"]]

    def _hold(self, root: Path, slot: int) -> int:
        fd = os.open(root / f"slot-{slot}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    @unittest.skipIf((os.cpu_count() or 1) < 2, "needs two concurrent hooks")
    def test_concurrent_hooks_never_share_an_npm_slot_and_reuse_them_across_runs(self) -> None:
        with isolated_hermes_home() as home, approval_stub():
            repo = _make_repo(home)
            first = self._run(repo, True, home / "b1")
            second = self._run(repo, True, home / "b2")
            serial = self._run(repo, False)
            root = os.path.realpath(hr.cache_root_path(home, "repo:acme"))
        slots = {os.path.join(root, "npm", f"slot-{n}") for n in range(2)}
        self.assertEqual({r[0] for r in first}, slots)  # zero collision between concurrent hooks
        self.assertEqual({r[0] for r in second}, slots)  # persistent: later runs reuse the warmed slots
        self.assertEqual({r[0] for r in serial}, {os.path.join(root, "npm", "slot-0")})
        self.assertEqual({r[1] for r in first + second + serial}, {os.path.join(root, "go")})
        for run in (first, second, serial):  # mypy holds the same slot index as npm in each hook
            self.assertEqual([r[2] for r in run], [r[0].replace(os.path.join(root, "npm"), os.path.join(root, "mypy"))
                                                    for r in run])

    def test_a_held_slot_moves_the_hook_to_the_next_free_one_and_all_busy_uses_a_throwaway(self) -> None:
        with isolated_hermes_home() as home, approval_stub():
            repo = _make_repo(home)
            root = Path(hr.persistent_cache_root("repo:acme")[0])
            os.close(self._hold(root, 0))  # released: the next run takes slot-0 again
            free = self._run(repo, False)
            fd = self._hold(root, 0)  # an overlapping run holds slot-0
            try:
                held = self._run(repo, False)
                with mock.patch.object(hr, "CACHE_SLOTS", 1):
                    busy = self._run(repo, False)
            finally:
                os.close(fd)
            real = os.path.realpath(root)
        self.assertEqual({r[0] for r in free}, {os.path.join(real, "npm", "slot-0")})
        self.assertEqual({r[0] for r in held}, {os.path.join(real, "npm", "slot-1")})
        self.assertEqual({r[2] for r in free + held}, {os.path.join(real, "mypy", f"slot-{n}") for n in range(2)})
        for npm, go, mypy in busy:
            for private in (npm, mypy):
                self.assertFalse(Path(private).is_relative_to(real), private)
                self.assertFalse(os.path.lexists(private), "the throwaway slotted cache must be removed")
            self.assertEqual(go, os.path.join(real, "go"))


    def test_setup_holds_its_own_slot_exactly_like_a_hook(self) -> None:
        """A setup step runs holding its ``slot-<n>`` lock, so a concurrent hook (or setup) takes another slot."""
        with isolated_hermes_home() as home, hr.open_runner_session(home) as host:
            out = home / "seen"
            record = (f"import fcntl, os, pathlib\nn = pathlib.Path(os.environ['NPM_CONFIG_CACHE'])\nstate = 'shared'\n"
                      "if n.name.startswith('slot-'):\n"
                      "    fd = os.open(n.parent.parent / (n.name + '.lock'), os.O_RDWR)\n"
                      "    try:\n        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n        state = 'free'\n"
                      "    except BlockingIOError:\n        state = 'held'\n"
                      f"open({str(out)!r}, 'w').write(f\"{{n}}|{{os.environ['GOCACHE']}}|{{state}}|{{os.environ['MYPY_CACHE_DIR']}}\")")

            def setup(**kw: Any) -> list[str]:
                res = hr.run_setup_steps(home, [{"cwd": ".", "argv": _py(record)}], 30, cache_env=self.CACHE_ENV,
                                         runner_session=host, approval_key="repo:acme", **kw)
                self.assertTrue(res["ok"], res)
                return out.read_text().split("|")

            root = Path(hr.persistent_cache_root("repo:acme")[0])
            real = os.path.realpath(root)
            go = os.path.join(real, "go")

            def slot(n: int) -> list[str]:  # setup holds one slot index for every slotted cache
                return [os.path.join(real, "npm", f"slot-{n}"), go, "held", os.path.join(real, "mypy", f"slot-{n}")]

            self.assertEqual(setup(), slot(0))
            fd = self._hold(root, 0)  # an overlapping hook holds slot-0
            try:
                self.assertEqual(setup(), slot(1))
                with mock.patch.object(hr, "CACHE_SLOTS", 1):
                    busy = setup()
            finally:
                os.close(fd)
            self.assertEqual(busy[1:3], [go, "shared"])
            for private in (busy[0], busy[3]):
                self.assertFalse(Path(private).is_relative_to(real), busy)
                self.assertFalse(os.path.lexists(private), "the throwaway slotted cache must be removed")
            self.assertEqual(setup(slotted_cache_env=()), [os.path.join(real, "npm"), go, "shared",
                                                           os.path.join(real, "mypy")])

    def test_slotted_keys_come_from_the_stack_pack_registry_or_the_callers_effective_set(self) -> None:
        from factonio.foundation.registries import STACK_PACK_REGISTRY

        union = frozenset(k for _, p in STACK_PACK_REGISTRY.items() for k in p.slotted_cache_env)
        self.assertEqual(hr.PARALLEL_UNSAFE_CACHE_ENV_KEYS, union)
        self.assertEqual(union, frozenset({"NPM_CONFIG_CACHE", "MYPY_CACHE_DIR"}))
        self.assertEqual(hr.parallel_unsafe_cache_env_keys(), union)
        with self.assertRaises(AttributeError):
            hr.NOT_A_RUNTIME_CONSTANT  # noqa: B018 - module __getattr__ serves only the legacy constant
        env = {"NPM_CONFIG_CACHE": "{cache_dir}/npm", "X_DIR": "{cache_dir}/x"}
        slots = [f"npm/slot-{n}" for n in range(hr.CACHE_SLOTS)]
        self.assertEqual(hr._cache_env_check_paths(env), ["npm", "x", *slots])
        self.assertEqual(hr._cache_env_check_paths(env, ()), ["npm", "x"])
        self.assertEqual(hr._cache_env_check_paths(env, {"X_DIR"}), ["npm", "x",
                                                                    *(f"x/slot-{n}" for n in range(hr.CACHE_SLOTS))])


class TestStackCacheDefaults(unittest.TestCase):
    """The ``js_ts`` / ``rust`` Stack Pack cache defaults resolve below ``{cache_dir}`` in real setup, hook and
    read-only probe children; only the pack's ``slotted_cache_env`` gets a ``slot-<n>``; ``null`` opts out."""

    KEYS = ("NPM_CONFIG_CACHE", "TURBO_CACHE_DIR", "NX_CACHE_DIRECTORY", "COREPACK_HOME", "SCCACHE_DIR",
            "CARGO_TARGET_DIR", "PLAYWRIGHT_BROWSERS_PATH")

    def _runs(self, cache_env: dict[str, Any]) -> tuple[Path, list[tuple[str, dict[str, Optional[str]]]]]:
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            out = home / "env.jsonl"
            repo = _harnessed_repo(home)
            data = _load(repo)

            def dump(where: str) -> list[str]:
                return _py(f"import json, os; open({str(out)!r}, 'a').write(json.dumps([{where!r}, "
                           f"{{k: os.environ.get(k) for k in {self.KEYS!r}}}]) + '\\n')")

            data["hooks"] = [{"name": "env", "kind": "custom", "optional": False, "command": dump("hook")}]
            data["feature_map"][2].update(read_only=True, commands=[shlex.join(dump("probe"))])
            data["setup_steps"] = [{"cwd": ".", "argv": dump("setup")}]
            data.pop("toolkit")  # the detected python toolkit no longer matches the replaced stack
            _save(repo, {**data, "stack": ["node", "rust"], "cache_env": cache_env})
            _commit_all(repo, "node + rust caches")
            approve_test_repo(repo)
            chk = check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
            self.assertTrue(chk["ok"], chk["errors"])
            root = Path(os.path.realpath(hr.cache_root_path(home, ha.resolve_approval_key(repo))))
            return root, [(where, env) for where, env in map(json.loads, out.read_text().splitlines())]

    def test_new_defaults_resolve_below_cache_dir_and_only_npm_is_slotted(self) -> None:
        root, seen = self._runs({})
        self.assertEqual(sorted(w for w, _ in seen), ["hook", "probe", "probe", "setup"])
        for where, env in seen:
            with self.subTest(where):
                for key, sub in (("TURBO_CACHE_DIR", "turbo"), ("NX_CACHE_DIRECTORY", "nx"),
                                 ("COREPACK_HOME", "corepack"), ("SCCACHE_DIR", "sccache"),
                                 ("CARGO_TARGET_DIR", "cargo-target")):
                    self.assertEqual(env[key], str(root / sub))
                self.assertIsNone(env["PLAYWRIGHT_BROWSERS_PATH"])  # opt-in only, never a default
                npm = str(root / "npm" / "slot-0") if where != "probe" else str(root / "npm")
                self.assertEqual(env["NPM_CONFIG_CACHE"], npm)

    def test_null_opts_out_of_each_new_default_and_of_the_npm_slot(self) -> None:
        opt_outs = dict.fromkeys(("TURBO_CACHE_DIR", "NX_CACHE_DIRECTORY", "COREPACK_HOME", "SCCACHE_DIR",
                                  "NPM_CONFIG_CACHE"))
        _, seen = self._runs(opt_outs)
        for where, env in seen:
            with self.subTest(where):
                self.assertEqual({k: env[k] for k in opt_outs}, opt_outs)
                self.assertTrue(env["CARGO_TARGET_DIR"])

    def test_effective_slotted_set_is_the_matched_packs_minus_null_opt_outs(self) -> None:
        v3 = {"schema_version": 3, "stack": ["node", "rust"]}
        self.assertEqual(hr.effective_stack_metadata(v3)["slotted_cache_env"], ["NPM_CONFIG_CACHE"])
        self.assertEqual(hr.snapshot_cache_env(v3)["slotted_cache_env"], ["NPM_CONFIG_CACHE"])
        off = {**v3, "cache_env": {"NPM_CONFIG_CACHE": None}}
        self.assertEqual(hr.snapshot_cache_env(off)["slotted_cache_env"], [])
        mine = {**v3, "cache_env": {"NPM_CONFIG_CACHE": "{cache_dir}/mine"}}  # an override stays slotted
        self.assertEqual(hr.snapshot_cache_env(mine)["slotted_cache_env"], ["NPM_CONFIG_CACHE"])
        py = {"schema_version": 3, "stack": ["python"], "cache_env": {"NPM_CONFIG_CACHE": "{cache_dir}/npm"}}
        self.assertEqual(hr.snapshot_cache_env(py)["slotted_cache_env"], ["MYPY_CACHE_DIR"])  # no npm slot
        both = {**v3, "stack": ["node", "python"]}
        self.assertEqual(hr.snapshot_cache_env(both)["slotted_cache_env"], ["MYPY_CACHE_DIR", "NPM_CONFIG_CACHE"])
        moved = {**both, "cache_env": {"MYPY_CACHE_DIR": "{cache_dir}/types"}}  # an override stays slotted
        self.assertEqual(hr.snapshot_cache_env(moved)["slotted_cache_env"], ["MYPY_CACHE_DIR", "NPM_CONFIG_CACHE"])
        no_mypy = {**both, "cache_env": {"MYPY_CACHE_DIR": None}}
        self.assertEqual(hr.snapshot_cache_env(no_mypy)["slotted_cache_env"], ["NPM_CONFIG_CACHE"])
        self.assertEqual(hr.snapshot_cache_env({**v3, "schema_version": 2})["slotted_cache_env"], [])


class TestCacheRootFailsClosed(unittest.TestCase):
    """An unwritable, replaced or conflicting cache root never escapes as an exception nor writes outside it."""

    ENV = {"MY_CACHE_DIR": "{cache_dir}/shared"}

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unwritable_owned_root_falls_back_to_a_throwaway_root(self) -> None:
        with isolated_hermes_home() as home:
            root = hr.cache_root_path(home, "repo:acme")
            self.assertEqual(hr.persistent_cache_root("repo:acme"), (str(root), None))
            os.chmod(root, 0o500)
            try:
                path, warning = hr.persistent_cache_root("repo:acme")
            finally:
                os.chmod(root, 0o700)
            shutil.rmtree(path)
            self.assertEqual(warning, hr.CACHE_ROOT_WARNING)
            self.assertNotEqual(path, str(root))
            self.assertEqual(os.listdir(root), [])

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unwritable_owned_component_above_a_missing_entry_falls_back_to_a_throwaway_root(self) -> None:
        env = {"MY_CACHE_DIR": "{cache_dir}/a/b"}
        with isolated_hermes_home() as home:
            root = hr.cache_root_path(home, "repo:acme")
            self.assertEqual(hr.persistent_cache_root("repo:acme", env), (str(root), None))
            (root / "a").mkdir(0o500)
            try:
                path, warning = hr.persistent_cache_root("repo:acme", env)
            finally:
                os.chmod(root / "a", 0o700)
            shutil.rmtree(path)
            self.assertEqual((warning, os.listdir(root / "a")), (hr.CACHE_ROOT_WARNING, []))
            self.assertNotEqual(path, str(root))
            self.assertEqual(hr.persistent_cache_root("repo:acme", env), (str(root), None))

    def test_a_shared_root_replaced_by_a_symlink_fails_closed_before_resolving(self) -> None:
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home() as home, approval_stub(), tempfile.TemporaryDirectory() as outside:
            repo = _make_repo(home)
            root = Path(hr.persistent_cache_root("repo:acme")[0])
            moved = root.parent / "moved"
            root.rename(moved)  # e.g. by an approved setup step, after the scope validated the root
            root.symlink_to(moved, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "cache_env root"):
                hr.cache_env_vars(None, self.ENV, str(root), repo)
            root.unlink()
            moved.rename(root)
            root.parent.rename(Path(outside) / "caches")  # the caches/ parent replaced: an owned root behind it
            root.parent.symlink_to(Path(outside) / "caches", target_is_directory=True)
            hooks = [{"name": f"h{i}", "kind": "custom", "command": "true"} for i in range(2)]
            res = run_harness_hooks(repo, hooks=hooks, cache_env=self.ENV, approval_key="repo:acme",
                                    cache_root=str(root))
            self.assertEqual((res["ok"], res["ran"], res["failed_required"]), (False, 2, ["h0", "h1"]))
            self.assertIn("cache_env root", res["results"][0]["stderr"])
            self.assertEqual(os.listdir(Path(outside) / "caches" / root.name), [])

    def test_a_conflicting_cache_entry_planted_mid_run_is_a_structured_failure_of_every_step(self) -> None:
        from factonio.harness import check_harness, run_harness_hooks, run_mechanical_verify_local, run_read_only_probes

        with isolated_hermes_home() as home:
            repo = TestPersistentCacheRoot()._cache_repo(home, home / "cache-path")
            data = _load(repo)
            data["setup_steps"] = [{"cwd": ".", "argv": _py(  # after the run's scope validated its root
                "import os; p = os.environ['MY_CACHE_DIR']; os.rmdir(p); open(p, 'w').write('not a directory')")}]
            _save(repo, data)
            head = _commit_all(repo, "setup")
            approve_test_repo(repo)
            mv = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=head)
            root = Path(hr.persistent_cache_root(ha.resolve_approval_key(repo))[0])
            held = {"cache_root": str(root)}  # the caller's invocation root, validated before the entry appeared
            with hr.open_runner_session(repo) as host:
                setup = hr.run_setup_steps(repo, [{"cwd": ".", "argv": _py("pass")}], 30, cache_env=self.ENV,
                                           runner_session=host, **held)
            hooks = run_harness_hooks(repo, **held)
            probes = run_read_only_probes(repo, **held)
            chk = check_harness(str(repo), run_hooks=True, run_read_only_probes=True, run_setup=False, **held)
            self.assertEqual((setup["ok"], setup["label"]), (False, "setup_steps"))
            self.assertEqual((hooks["ok"], hooks["ran"]), (False, 2))  # every hook recorded, none skipped
            self.assertFalse(probes["ok"])
            self.assertFalse(chk["ok"])
            self.assertEqual(mv["mechanical_checks"]["status"], "fail")
            self.assertEqual([h["ok"] for h in mv["hook_results"]], [False, False])  # setup ran, then planted it
            for text in (setup["error"], hooks["results"][1]["stderr"], *probes["errors"], *mv["public_errors"]):
                self.assertNotIn("runtime session", text)
            for text in (setup["error"], hooks["results"][1]["stderr"], probes["errors"][0],
                         *(h["output_excerpt"] for h in mv["hook_results"])):
                self.assertIn("cache_env MY_CACHE_DIR could not be created", text)
            self.assertEqual((root / "shared").read_text(), "not a directory")


class TestCacheEnvNullOptOut(unittest.TestCase):
    """A schema-v3 ``cache_env`` ``null`` leaves its variable unset in real setup, hook and read-only probe child
    processes of `harness check` and Mechanical Verification, even when the host allowlist or a default cache redirect
    would set it."""

    KEYS = ("MYPY_CACHE_DIR", "RUFF_CACHE_DIR", "GOCACHE", "CARGO_TARGET_DIR", "GOPATH", "PYTHONPYCACHEPREFIX",
            "GOMODCACHE", "UV_CACHE_DIR")
    UNSET = ("MYPY_CACHE_DIR", "RUFF_CACHE_DIR", "GOCACHE", "CARGO_TARGET_DIR", "GOPATH")
    OPT_OUTS = {**dict.fromkeys(UNSET), "UNSET_DIR": None}
    HOST = {"GOCACHE": "/host/go-cache", "CARGO_TARGET_DIR": "/host/target", "GOPATH": "/host/gopath"}

    def _runs(self, cache_env: dict[str, Any]) -> Iterator[tuple[str, dict[str, Optional[str]]]]:
        """``(where, env KEYS)`` seen by each setup step, hook and read-only probe child of `check_harness` then
        `run_mechanical_verify_local` (stack ``python`` + ``go`` + ``rust``) with ``HOST`` in the parent environment."""
        from factonio.harness import check_harness, run_mechanical_verify_local

        with isolated_hermes_home() as home, mock.patch.dict(os.environ, self.HOST):
            out = home / "env.jsonl"
            repo = _harnessed_repo(home)
            data = _load(repo)

            def dump(where: str) -> list[str]:
                return _py(f"import json, os; open({str(out)!r}, 'a').write(json.dumps([{where!r}, "
                           f"{{k: os.environ.get(k) for k in {self.KEYS!r}}}]) + '\\n')")

            data["hooks"] = [{"name": "env", "kind": "custom", "optional": False, "command": dump("hook")}]
            data["feature_map"][2].update(read_only=True, commands=[shlex.join(dump("probe"))])
            data["setup_steps"] = [{"cwd": ".", "argv": dump("setup")}]
            _save(repo, {**data, "stack": ["python", "go", "rust"], "cache_env": cache_env})
            head = _commit_all(repo, "cache_env opt-outs")
            approve_test_repo(repo)
            chk = check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
            self.assertTrue(chk["ok"], chk["errors"])
            mv = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=head)
            self.assertEqual(mv["mechanical_checks"]["status"], "pass", mv["public_errors"])
            manifest = _load(repo)  # standalone setup (e.g. `prove-red` without a session) applies its own opt-outs
            alone = hr.run_setup_steps(repo, manifest["setup_steps"], 30,
                                       cache_env=hr.effective_stack_metadata(manifest)["cache_env"])
            self.assertTrue(alone["ok"], alone)
            seen = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(sorted(w for w, _ in seen), sorted(["setup", "hook", "probe", "probe"] * 2 + ["setup"]))
        yield from ((w, env) for w, env in seen)

    def test_null_unsets_pack_defaults_hook_cache_redirects_and_allowlisted_host_values(self) -> None:
        for where, env in self._runs(self.OPT_OUTS):
            with self.subTest(where):
                self.assertEqual({k: env[k] for k in self.UNSET}, dict.fromkeys(self.UNSET))
                self.assertTrue(env["GOMODCACHE"] and env["UV_CACHE_DIR"])  # other pack defaults still apply
                if where == "hook":  # only the opted-out hook cache redirects are dropped
                    self.assertTrue(env["PYTHONPYCACHEPREFIX"])

    def test_without_null_the_same_variables_are_set(self) -> None:  # the probe above is sensitive
        for where, env in self._runs({}):
            with self.subTest(where):
                self.assertTrue(env["GOCACHE"] and env["GOCACHE"] != self.HOST["GOCACHE"])
                self.assertTrue(env["CARGO_TARGET_DIR"] and env["MYPY_CACHE_DIR"] and env["RUFF_CACHE_DIR"])
                self.assertEqual(env["GOPATH"], self.HOST["GOPATH"])

    def test_check_harness_hands_its_approved_snapshot_opt_outs_to_setup_hooks_and_probes(self) -> None:
        from factonio.harness import check as check_mod

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            data.pop("toolkit")  # the detected python toolkit no longer matches the replaced stack
            data["feature_map"][2].update(read_only=True, commands=["true"])
            manifest = {**data, "stack": ["rust"], "cache_env": {"CARGO_TARGET_DIR": None},
                        "setup_steps": [{"cwd": ".", "argv": ["true"]}]}
            _save(repo, manifest)
            _commit_all(repo, "rust opt-out")
            approve_test_repo(repo)
            names = ("run_setup_steps", "run_harness_hooks", "run_read_only_probes")
            spies = {n: mock.patch.object(check_mod, n, wraps=getattr(check_mod, n)) for n in names}
            with spies["run_setup_steps"] as setup, spies["run_harness_hooks"] as hooks, \
                    spies["run_read_only_probes"] as probes:
                chk = check_mod.check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
        self.assertTrue(chk["ok"], chk["errors"])
        want = {"cache_env": hr.effective_stack_metadata(manifest)["cache_env"],
                "cache_env_opt_outs": frozenset({"CARGO_TARGET_DIR"})}
        for spy in (setup, hooks, probes):
            with self.subTest(spy=spy):
                self.assertEqual({k: spy.call_args.kwargs[k] for k in want}, want)

    def test_opt_outs_are_v3_only_and_validated(self) -> None:
        v3 = {"schema_version": 3, "cache_env": {"GOCACHE": None, "X_DIR": "{cache_dir}/x"}}
        self.assertEqual(hr.effective_cache_env_opt_outs(v3), frozenset({"GOCACHE"}))
        self.assertEqual(hr.effective_cache_env_opt_outs({**v3, "schema_version": 2}), frozenset())
        self.assertEqual(hr.effective_cache_env_opt_outs({"schema_version": 3}), frozenset())
        with self.assertRaises(ValueError):
            hr.effective_cache_env_opt_outs({"schema_version": 3, "cache_env": {"GOCACHE": 0}})
        self.assertEqual(hr.without_opt_outs({"A": "1", "B": "2"}, {"B", "C"}), {"A": "1"})


class TestCacheEnvToolchainSwitchGuard(unittest.TestCase):
    """Compiler-wrapper / toolchain-switch names never ride in a manifest or Stack Pack ``cache_env``, even as a
    ``null`` opt-out, while the cache-directory names stay accepted."""

    BLOCKED = ("RUSTC", "RUSTDOC", "CARGO_BUILD_RUSTC", "CARGO_BUILD_RUSTDOC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER",
               "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
               "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER", "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER",
               "CC_WRAPPER", "X_LINKER", "X_RUNNER")
    ACCEPTED = ("CARGO_TARGET_DIR", "SCCACHE_DIR", "CARGO_HOME", "GOCACHE", "GOMODCACHE", "UV_CACHE_DIR",
                "PNPM_STORE_DIR", "BUN_INSTALL_CACHE_DIR")

    def test_manifest_rejects_each_blocked_name_and_accepts_cache_dirs_and_their_opt_outs(self) -> None:
        from factonio.harness.schema import validate_manifest

        with isolated_hermes_home() as home:
            data = _load(_harnessed_repo(home))
        self.assertEqual(validate_manifest({**data, "cache_env": {k: "{cache_dir}/x" for k in self.ACCEPTED}}), [])
        self.assertEqual(validate_manifest({**data, "cache_env": dict.fromkeys(self.ACCEPTED)}), [])
        for key in self.BLOCKED:
            for value in ("{cache_dir}/x", None):
                with self.subTest(key=key, value=value):
                    errors = validate_manifest({**data, "cache_env": {key: value}})
                    self.assertTrue(any(f"'{key}' is a blocked environment variable" in e for e in errors), errors)

    def test_stack_pack_rejects_each_blocked_name(self) -> None:
        import dataclasses

        from factonio.foundation.registries import STACK_PACK_REGISTRY, validate_stack_pack

        rust = STACK_PACK_REGISTRY.get("rust")
        self.assertIs(validate_stack_pack(rust), rust)
        for key in self.BLOCKED:
            pack = dataclasses.replace(rust, cache_env={**rust.cache_env, key: "{cache_dir}/x"})
            with self.subTest(key=key), self.assertRaisesRegex(
                    ValueError, f"^stack pack 'rust' cache_env key '{key}' is a blocked environment variable$"):
                validate_stack_pack(pack)


_CONTAINER_CLI = """#!{python}
import json, os, re, sys
args = sys.argv[1:]
if args[0] == "up":
    root = args[args.index("--workspace-folder") + 1]
    print(json.dumps({{"outcome": "success", "containerId": "c0ffee", "remoteWorkspaceFolder": root}}))
    sys.exit(0)
with open({roots!r}, "a") as log:  # the container cache roots this emulated exec may create on the host
    log.writelines(m + "\\n" for m in re.findall(r"/tmp/factonio-cache-[0-9a-f]{{16}}", " ".join(args)))
env, i = {{"PATH": os.environ["PATH"], **{image}}}, 1
while args[i].startswith("--"):
    if args[i] == "--remote-env":
        key, _, value = args[i + 1].partition("=")
        env[key] = value
    i += 2
os.execvpe(args[i], args[i:], env)
"""


def _remove_container_roots(log: Path) -> None:
    """Remove exactly the ``/tmp/factonio-cache-<16 hex>`` roots an emulated exec logged to ``log``."""
    for line in set(log.read_text(encoding="utf-8").splitlines()) if log.exists() else ():
        if re.fullmatch(r"/tmp/factonio-cache-[0-9a-f]{16}", line):
            shutil.rmtree(line, ignore_errors=True)


class TestCacheEnvNullOptOutInContainer(unittest.TestCase):
    """A ``null`` ``cache_env`` name is unset inside a Dev Container even when its image ``ENV`` / ``containerEnv``
    sets it: an emulated ``devcontainer exec`` (the image environment plus every ``--remote-env``) runs the real
    `DevcontainerEnvSession` argv for setup, hooks and read-only probes."""

    IMAGE = {"CARGO_TARGET_DIR": "/image/target", "KEEP_DIR": "/image/keep"}

    def _session(self, root: Path, workspace: str = "/workspaces/repo") -> Any:
        from factonio.adapters.runners.devcontainer import DevcontainerEnvSession, _Container

        return DevcontainerEnvSession(_Container("devcontainer", "docker", root, root / "dc.json", "0" * 16), workspace)

    def test_argv_unsets_each_name_right_before_the_command_and_never_forwards_it(self) -> None:
        from factonio.adapters.runners.devcontainer import CD_AND_EXEC
        from factonio.adapters.runners.mise import MiseEnvSession

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "sub").mkdir()
            session = self._session(root)
            env = {"CARGO_TARGET_DIR": "/tmp/factonio-cache-ab/t", "CI": "1"}
            unset = ("CARGO_TARGET_DIR", "B_DIR", "CARGO_TARGET_DIR")
            argv = session.argv(["make", "test"], root, env, unset_env=unset)
            self.assertEqual(argv[-8:], ["env", "-u", "B_DIR", "-u", "CARGO_TARGET_DIR", "--", "make", "test"])
            self.assertEqual([a for a in argv if a.startswith("CARGO_TARGET_DIR=")], [])  # never `--remote-env KEY=...`
            self.assertIn("CI=1", argv)
            self.assertEqual(session.argv("make", root / "sub", env, unset_env=["B_DIR"])[-12:],
                             ["sh", "-c", CD_AND_EXEC, "_", "/workspaces/repo/sub", "env", "-u", "B_DIR", "--",
                              "sh", "-c", "make"])
            plain = session.argv(["make", "test"], root, env)
            self.assertEqual((plain[-2:], "env" in plain, "CARGO_TARGET_DIR=/tmp/factonio-cache-ab/t" in plain),
                             (["make", "test"], False, True))
            for bad in (["A=B"], [""], ["-u"], [1], ["A B"]):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    session.argv(["make"], root, env, unset_env=bad)
        self.assertEqual(MiseEnvSession("mise", ("python@3",), {}).argv("x", unset_env={"B_DIR"}),
                         ["mise", "exec", "python@3", "--", "env", "-u", "B_DIR", "--", "sh", "-c", "x"])

    def test_host_session_leaves_unset_names_out_of_the_child_environment(self) -> None:
        from factonio.adapters.runners.host import HostEnvSession

        res = HostEnvSession().run(["sh", "-c", 'printf "%s:%s" "${B_DIR+x}" "$C_DIR"'], cwd=Path.cwd(), timeout=30,
                                   env={"PATH": os.environ["PATH"], "B_DIR": "1", "C_DIR": "2"}, unset_env=("B_DIR",))
        self.assertEqual(res.stdout, ":2")

    def test_setup_hooks_and_probes_in_a_devcontainer_see_opted_out_image_values_unset(self) -> None:
        from factonio.harness import check_harness

        roots = Path(tempfile.mkdtemp()) / "container-roots.txt"  # outlives the home; cleanups run LIFO
        self.addCleanup(shutil.rmtree, roots.parent, ignore_errors=True)
        self.addCleanup(_remove_container_roots, roots)  # only the roots this test's emulator touched
        with isolated_hermes_home() as home:
            bindir, out = home / "bin", home / "seen.txt"
            bindir.mkdir()
            cli = _CONTAINER_CLI.format(python=sys.executable, image=self.IMAGE, roots=str(roots))
            for tool, text in (("devcontainer", cli),
                               ("docker", "#!/bin/sh\nexit 0\n")):
                (bindir / tool).write_text(text, encoding="utf-8")
                (bindir / tool).chmod(0o700)

            def show(where: str) -> str:
                return f'printf "{where}:%s:%s\\n" "${{CARGO_TARGET_DIR+x}}" "$KEEP_DIR" >> {shlex.quote(str(out))}'

            repo = _harnessed_repo(home)
            (repo / ".devcontainer").mkdir()
            (repo / ".devcontainer" / "devcontainer.json").write_text('{"image": "x"}\n', encoding="utf-8")
            data = _load(repo)
            override = ["env", "CARGO_TARGET_DIR=/override", "sh", "-c",
                        f'printf "override:%s\\n" "$CARGO_TARGET_DIR" >> {shlex.quote(str(out))}']
            data["hooks"] = [{"name": "env", "kind": "custom", "optional": False, "command": ["sh", "-c", show("hook")]},
                             {"name": "override", "kind": "custom", "optional": False, "command": override}]
            data["feature_map"][2].update(read_only=True, commands=[show("probe")])
            _save(repo, {**data, "setup_steps": [{"cwd": ".", "argv": ["sh", "-c", show("setup")]}],
                         "runtime": {"runner": "devcontainer"}, "cache_env": {"CARGO_TARGET_DIR": None}})
            _commit_all(repo, "devcontainer cache_env opt-out")
            approve_test_repo(repo)
            with mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}):
                chk = check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
            seen = sorted(out.read_text(encoding="utf-8").splitlines())
        self.assertTrue(chk["ok"], chk["errors"])
        self.assertEqual(seen, sorted(["setup::/image/keep", "hook::/image/keep", "probe::/image/keep",
                                       "probe::/image/keep", "override:/override"]))


class TestCacheRootInUseLock(unittest.TestCase):
    """`cache_root_scope` holds a shared `flock` on the persistent root's `.inuse.lock` (what `cache prune` must take
    exclusively) until it exits, and falls back to a throwaway root when the root was pruned meanwhile."""

    ENV = {"X": "{cache_dir}/x"}

    def _try_ex(self, lock: Path) -> bool:
        fd = os.open(lock, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def test_the_persistent_root_is_held_shared_for_the_whole_scope(self) -> None:
        with isolated_hermes_home() as home:
            lock = hr.cache_root_path(home, "repo:acme") / hr.INUSE_LOCK
            with hr.cache_root_scope(home, self.ENV, "repo:acme") as (root, warnings), \
                    hr.cache_root_scope(home, self.ENV, "repo:acme") as (again, _):
                self.assertEqual((root, again, warnings), (str(lock.parent), str(lock.parent), []))
                self.assertEqual(stat.S_IMODE(os.lstat(lock).st_mode), 0o600)
                self.assertFalse(self._try_ex(lock))
            self.assertTrue(self._try_ex(lock))

    def test_a_dep_store_without_cache_env_is_held_too(self) -> None:
        with isolated_hermes_home() as home:
            lock = hr.cache_root_path(home, "repo:acme") / hr.INUSE_LOCK
            with hr.cache_root_scope(home, {}, "repo:acme") as scope:
                self.assertEqual(scope, (None, []))
            with hr.cache_root_scope(home, {}, "repo:acme", dep_store=True) as scope:
                self.assertEqual(scope, (str(lock.parent), []))
                self.assertFalse(self._try_ex(lock))
            self.assertTrue(self._try_ex(lock))
            lock.unlink()
            lock.symlink_to(home / "elsewhere")
            with hr.cache_root_scope(home, {}, "repo:acme", dep_store=True) as (path, warnings):
                self.assertEqual(warnings, [])  # a throwaway root: dep_cache_request reports store_unusable
                self.assertNotEqual(path, str(lock.parent))
            self.assertFalse(os.path.exists(path))

    def test_a_root_pruned_or_a_symlinked_lock_falls_back_to_a_throwaway_root(self) -> None:
        with isolated_hermes_home() as home, tempfile.TemporaryDirectory() as outside:
            root = hr.cache_root_path(home, "repo:acme")
            real_flock = fcntl.flock

            def prune_meanwhile(fd: int, op: int) -> None:  # cache prune renamed the root away and a new one appeared
                os.rename(root, root.parent / ".trash-x")
                os.mkdir(root, 0o700)
                (root / hr.INUSE_LOCK).touch()
                real_flock(fd, op)

            with mock.patch.object(hr.fcntl, "flock", side_effect=prune_meanwhile):
                with hr.cache_root_scope(home, self.ENV, "repo:acme") as (path, warnings):
                    self.assertEqual(warnings, [hr.CACHE_ROOT_WARNING])
                    self.assertNotEqual(path, str(root))
            self.assertFalse(os.path.exists(path))
            (root / hr.INUSE_LOCK).unlink()
            (root / hr.INUSE_LOCK).symlink_to(Path(outside) / "target")
            with hr.cache_root_scope(home, self.ENV, "repo:acme") as (path, warnings):
                self.assertEqual(warnings, [hr.CACHE_ROOT_WARNING])
            self.assertEqual(os.listdir(outside), [])
