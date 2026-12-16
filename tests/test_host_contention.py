"""Timing-sensitive Mechanical Verification hooks under host contention (regression of PRs #513 / #514).

- the ``tests-python`` hook's glob-matcher complexity check (`tests.test_starter_helpers`) must not fail when the host
  stalls inside its timed block although the matcher did no extra work;
- an ``exclusive`` hook (the journey probe) of one hook run must never overlap a hook of another, concurrent hook run
  on the same host (`factonio.harness.run_harness_hooks`).
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import approval_stub as approval_stub_ctx

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


class _StalledClock(types.SimpleNamespace):
    """A ``time`` module stand-in whose monotonic clocks jump one second per reading: a host stalled by contention
    while the code under test did no extra work."""

    def __init__(self) -> None:
        super().__init__()
        self._now = time.monotonic()

    def _tick(self) -> float:
        self._now += 1.0
        return self._now

    def monotonic(self) -> float:
        return self._tick()

    def perf_counter(self) -> float:
        return self._tick()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


SOLO_HOOK = """import pathlib, sys, time
logs = pathlib.Path(sys.argv[1])
(logs / "solo.start").write_text(repr(time.time()))
deadline = time.time() + 60
while not (logs / "release").exists() and time.time() < deadline:
    time.sleep(0.02)
(logs / "solo.end").write_text(repr(time.time()))
"""

OTHER_HOOK = """import pathlib, sys, time
logs = pathlib.Path(sys.argv[1])
(logs / "other.start").write_text(repr(time.time()))
(logs / "other.end").write_text(repr(time.time()))
"""


def _wait_for(path: Path, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return path.exists()


class TestTimingHooksUnderHostContention(unittest.TestCase):
    def test_glob_matcher_complexity_check_survives_a_stalled_host(self) -> None:
        """The `tests-python` hook failure of PR #514 (d_27964dc37fe7): the matcher check must judge work, not time."""
        from tests import test_starter_helpers as starter

        case = starter.TestStructureCheck("test_globs_overrides_and_config_validation")
        result = unittest.TestResult()
        with mock.patch.object(starter, "time", _StalledClock(), create=True):
            case.run(result)
        problems = [text for _, text in result.failures + result.errors]
        self.assertEqual(problems, [], "a host stall alone failed the glob-matcher complexity check:\n"
                         + "\n".join(problems))

    def test_an_exclusive_hook_never_overlaps_a_hook_of_another_run_on_the_host(self) -> None:
        """The `journeys-cold-sidebar` misses of PRs #513/#514: two hook runs on one host overlapped the probe."""
        from factonio.harness import bootstrap_verify_harness, run_harness_hooks
        from tests._harness_fixtures import _commit_all, _make_repo, approval_stub

        with isolated_hermes_home() as home, approval_stub():
            logs = home / "logs"
            logs.mkdir()
            solo, other = home / "solo.py", home / "other.py"
            solo.write_text(SOLO_HOOK, encoding="utf-8")
            other.write_text(OTHER_HOOK, encoding="utf-8")
            repos = {}
            for name, script, exclusive in (("a", solo, True), ("b", other, False)):
                repo = _make_repo(home, name)
                written = bootstrap_verify_harness(str(repo), hooks=[
                    {"name": "arch", "kind": "architecture", "command": "true"}])
                self.assertTrue(written["written"], written)
                _commit_all(repo, "harness")
                path = repo / ".factonio" / "harness.json"
                manifest = json.loads(path.read_text(encoding="utf-8"))
                manifest["hooks"] = [{"name": f"timed-{name}", "kind": "custom", "exclusive": exclusive,
                                      "command": [sys.executable, str(script), str(logs)]}]
                path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
                repos[name] = repo

            results: dict[str, Any] = {}

            def run(name: str) -> None:
                results[name] = run_harness_hooks(repos[name])

            first = threading.Thread(target=run, args=("a",), daemon=True)
            first.start()
            self.assertTrue(_wait_for(logs / "solo.start", 30), "the exclusive hook never started")
            second = threading.Thread(target=run, args=("b",), daemon=True)
            second.start()
            _wait_for(logs / "other.start", 3)  # on an unserialized host the other hook starts at once
            (logs / "release").write_text("go", encoding="utf-8")
            first.join(90)
            second.join(90)
            self.assertFalse(first.is_alive() or second.is_alive(), "a hook run never finished")
            self.assertTrue(results["a"]["ok"] and results["b"]["ok"], results)
            solo_end = float((logs / "solo.end").read_text())
            other_start = float((logs / "other.start").read_text())
            self.assertGreaterEqual(other_start, solo_end,
                                    "a hook of a concurrent run started while the exclusive hook was measuring")


def _hook_repo(home: Path, hooks: list[dict[str, Any]], name: str = "svc") -> Path:
    """A repository whose committed harness runs exactly ``hooks``."""
    from factonio.harness import bootstrap_verify_harness
    from tests._harness_fixtures import _commit_all, _make_repo

    repo = _make_repo(home, name)
    written = bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture", "command": "true"}])
    assert written["written"], written
    _commit_all(repo, "harness")
    path = repo / ".factonio" / "harness.json"
    manifest = {**json.loads(path.read_text(encoding="utf-8")), "hooks": hooks}
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return repo


def _turnstile_taken(directory: Path) -> bool:
    """Whether some holder (a waiting exclusive hook) owns the turnstile right now."""
    import fcntl

    fd = os.open(directory / "hooks.turnstile", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def stat_mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class TestHostHookLock(unittest.TestCase):
    """`host_hook_lock`: shared hooks share the host, an exclusive one waits for them and then holds off newcomers,
    nested runs inherit the held lock, and an unusable lock fails the hook closed; every hook result carries ``host``."""

    def setUp(self) -> None:
        self.home = self.enterContext(isolated_hermes_home())
        self.enterContext(approval_stub_ctx())
        os.environ.pop("FACTONIO_HOST_HOOK_LOCK", None)

    def test_every_hook_result_carries_host_facts_and_lock_wait_never_counts_as_duration(self) -> None:
        from factonio.harness import run_harness_hooks
        from factonio.harness.runtime_parts.host_lock import host_hook_lock

        repo = _hook_repo(self.home, [{"name": "solo", "kind": "custom", "exclusive": True, "command": "true"},
                                      {"name": "env", "kind": "custom", "command": [
                                          sys.executable, "-c", "import os; print(os.environ['FACTONIO_HOST_HOOK_LOCK'])"]}])
        results: dict[str, Any] = {}
        with host_hook_lock(True) as held:  # another run holds the host
            self.assertEqual(held["lock"], "exclusive")
            runner = threading.Thread(target=lambda: results.update(run_harness_hooks(repo)), daemon=True)
            runner.start()
            time.sleep(0.6)
            self.assertFalse(results, "a hook ran while another run held the host exclusively")
        runner.join(60)
        self.assertTrue(results["ok"], results)
        by_name = {r["name"]: r for r in results["results"]}
        self.assertEqual([by_name[n]["host"]["lock"] for n in ("solo", "env")], ["exclusive", "shared"])
        lock_file = os.path.realpath(self.home / "plugin-data" / "factonio" / "host-locks" / "hooks.lock")
        self.assertEqual(by_name["env"]["stdout"].strip(), lock_file)
        solo = by_name["solo"]["host"]
        self.assertGreaterEqual(solo["lock_wait_s"], 0.5)
        self.assertLess(by_name["solo"]["duration_s"], solo["lock_wait_s"])
        for host in (r["host"] for r in results["results"]):
            self.assertEqual(set(host), {"lock", "lock_wait_s", "started_at", "ended_at", "load_1m", "cpus"})
            self.assertTrue(0 <= host["lock_wait_s"] < float("inf"))
            self.assertLessEqual(host["started_at"], host["ended_at"])
            self.assertEqual((len(host["load_1m"]), host["cpus"]), (2, os.cpu_count()))
            self.assertTrue(all(isinstance(v, float) for v in host["load_1m"]), host)
        self.assertEqual(stat_mode(lock_file), 0o600)
        self.assertEqual(stat_mode(os.path.dirname(lock_file)), 0o700)

    def test_unscheduled_repository_uses_mechanical_approval_key_and_never_exports_a_lock(self) -> None:
        from factonio.harness import run_harness_hooks
        from factonio.harness.runtime_parts.host_lock import host_lock_dir

        key = "repo:omnim-ai-factonio"
        hook = {"name": "env", "kind": "custom", "command": [
            sys.executable, "-c", "import os; print(os.getenv('FACTONIO_HOST_HOOK_LOCK'))"]}
        repo = _hook_repo(self.home, [hook])
        policy = host_lock_dir().parent / "unscheduled-hooks"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(key + "\n")
        with self.subTest(key=key):
            result = run_harness_hooks(repo, approval_key=key, parallel_hooks=True)
            self.assertTrue(result["ok"], result)
            entry = result["results"][0]
            self.assertEqual(entry["stdout"].strip(), "None")
            self.assertEqual((entry["host"]["lock"], entry["host"]["lock_wait_s"]), ("none", 0.0))
            self.assertEqual(len(entry["host"]["load_1m"]), 2)
            self.assertFalse(host_lock_dir().exists())
            other = run_harness_hooks(repo, approval_key=key + "-other")
            self.assertEqual(other["results"][0]["host"]["lock"], "shared")
            solo = {**hook, "name": "solo", "exclusive": True}
            mixed = run_harness_hooks(repo, approval_key=key, hooks=[solo, hook])
            self.assertEqual([x["host"]["lock"] for x in mixed["results"]], ["exclusive", "shared"])
            declared = _hook_repo(self.home, [solo, hook], name="mixed")
            filtered = run_harness_hooks(declared, approval_key=key, hooks=[hook])
            self.assertEqual(filtered["results"][0]["host"]["lock"], "shared")

    def test_mechanical_checkout_does_not_open_scheduler_for_opted_in_repository(self) -> None:
        from factonio.harness.runtime_parts.host_lock import host_lock_dir
        from tests.test_mechanical_verify_setup_command import _mechanical_verify, _setup_repo

        marker = self.home / "probe-result"
        repo, head = _setup_repo(self.home, hooks=[{"name": "probe", "kind": "custom", "command": [
            sys.executable, "-c", "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text("
            "str(os.getenv('FACTONIO_HOST_HOOK_LOCK')))", str(marker)]}])
        key = "repo:omnim-ai-factonio"
        policy = host_lock_dir().parent / "unscheduled-hooks"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(key + "\n")
        with mock.patch("factonio.harness.mechanical_verify.resolve_approval_key", return_value=key):
            receipt = _mechanical_verify(repo, head)
        self.assertEqual(receipt["mechanical_checks"]["status"], "pass", receipt)
        self.assertEqual(marker.read_text(), "None")
        self.assertFalse(host_lock_dir().exists())

    def test_shared_holders_overlap_and_a_waiting_exclusive_holds_off_newcomers(self) -> None:
        from factonio.harness.runtime_parts.host_lock import host_hook_lock, host_lock_dir

        order: list[str] = []
        release = threading.Event()

        def hold(name: str, exclusive: bool) -> None:
            with host_hook_lock(exclusive):
                order.append(name)
                if name == "reader-1":
                    release.wait(30)

        first = threading.Thread(target=hold, args=("reader-1", False), daemon=True)
        first.start()
        deadline = time.monotonic() + 10
        while not order and time.monotonic() < deadline:
            time.sleep(0.01)
        with host_hook_lock(False) as shared:  # a second shared holder never waits on the first
            self.assertEqual((order, shared["lock"]), (["reader-1"], "shared"))
        writer = threading.Thread(target=hold, args=("writer", True), daemon=True)
        writer.start()
        while not _turnstile_taken(host_lock_dir()) and time.monotonic() < deadline:
            time.sleep(0.01)
        late = threading.Thread(target=hold, args=("reader-2", False), daemon=True)
        late.start()
        time.sleep(0.3)
        release.set()
        for thread in (first, writer, late):
            thread.join(30)
        self.assertEqual(order, ["reader-1", "writer", "reader-2"])

    def test_a_nested_run_inherits_the_held_lock_instead_of_deadlocking(self) -> None:
        from factonio.harness import run_harness_hooks
        from factonio.harness.runtime_parts.host_lock import held_lock_env, host_hook_lock

        repo = _hook_repo(self.home, [{"name": "inner", "kind": "custom", "exclusive": True, "command": "true"}])
        with host_hook_lock(True), mock.patch.dict(os.environ, held_lock_env()):
            result = run_harness_hooks(repo)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["results"][0]["host"]["lock"], "inherited")
        with mock.patch.dict(os.environ, {"FACTONIO_HOST_HOOK_LOCK": "/elsewhere/hooks.lock"}), \
                host_hook_lock(False) as other:
            self.assertEqual(other["lock"], "shared")  # another home's lock is never inherited

    def test_the_lock_descriptors_are_never_inherited_by_hook_processes(self) -> None:
        from factonio.harness.runtime_parts import host_lock

        opened: list[int] = []
        real_open = os.open

        def tracking(*args: Any, **kwargs: Any) -> int:
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            self.assertFalse(os.get_inheritable(fd))
            self.assertTrue(args[1] & os.O_CLOEXEC and args[1] & os.O_NOFOLLOW)
            return fd

        with mock.patch.object(host_lock.os, "open", tracking), host_lock.host_hook_lock(True):
            self.assertEqual(len(opened), 2)

    def test_an_unusable_lock_fails_its_hook_closed_and_other_hooks_still_run(self) -> None:
        from factonio.harness import run_harness_hooks

        directory = self.home / "plugin-data" / "factonio" / "host-locks"
        directory.mkdir(parents=True)
        (directory / "hooks.lock").symlink_to(self.home / "elsewhere")
        marker = self.home / "ran"
        repo = _hook_repo(self.home, [
            {"name": "blocked", "kind": "custom", "command": [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]},
            {"name": "optional", "kind": "custom", "optional": True, "command": "true"}])
        result = run_harness_hooks(repo)
        blocked, optional = result["results"]
        self.assertFalse(marker.exists() or result["ok"])
        self.assertEqual((blocked["exit_code"], blocked["ok"], optional["ok"]), (None, False, False))
        self.assertTrue(blocked["stderr"].startswith("hook did not run: host hook lock unavailable: "), blocked)
        self.assertEqual(result["failed_required"], ["blocked"])


class TestHostFactsInReceipt(unittest.TestCase):
    """A failing hook's receipt error line names the host contention; passing hooks stay unchanged."""

    HOST = {"lock": "exclusive", "lock_wait_s": 12.345, "started_at": 1.0, "ended_at": 2.0, "load_1m": [33.04, 38.25],
            "cpus": 32}

    def test_failing_hook_error_ends_with_the_host_suffix(self) -> None:
        from factonio.harness.mechanical_checks import hook_evidence
        from factonio.harness.mechanical_verify import failing_hook_error

        chk = {"hooks": [{"name": h, "kind": "custom"} for h in ("journey", "lint")], "hook_results": {"results": [
            {"name": "journey", "kind": "custom", "ok": False, "exit_code": 1, "stderr": "miss", "host": self.HOST},
            {"name": "lint", "kind": "custom", "ok": True, "exit_code": 0, "host": self.HOST}]}}
        _, (failing, passing) = hook_evidence(chk, timings=True)
        self.assertEqual((failing["host"], "host" in passing), (self.HOST, False))
        self.assertEqual(failing_hook_error(failing), "Required hook 'journey' exited 1: miss; host: load 1m 33.0→38.2 on "
                         "32 CPUs, exclusive lock after 12.3 s wait")
        self.assertIsNone(failing_hook_error(passing))
        self.assertEqual(failing_hook_error({**failing, "host": None}), "Required hook 'journey' exited 1: miss")


if __name__ == "__main__":
    unittest.main()
