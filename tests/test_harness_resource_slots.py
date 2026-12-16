"""Shared host resource slots (#475): the owner's `settings.resources`, the `resources.db` FIFO slot store, and the
`run_harness_hooks` hand-off, waiting messages and crash recovery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


def setUpModule() -> None:
    from tests._harness_fixtures import start_approval_stub
    start_approval_stub()


def _write_resources(home: Path, body: str) -> None:
    (home / "config.yaml").write_text(
        "plugins:\n  entries:\n    factonio:\n      settings:\n" + body, encoding="utf-8")


class TestHostResources(unittest.TestCase):
    def test_absent_is_empty_and_values_are_parsed(self):
        from factonio.config.config import resolve_host_resources

        with isolated_hermes_home() as home:
            self.assertEqual(resolve_host_resources(), {})
            _write_resources(home, "        resources:\n          browser: 1\n          port: ['10001']\n")
            self.assertEqual(resolve_host_resources(), {"browser": ("0",), "port": ("10001",)})

    def test_save_validates_compacts_and_keeps_other_settings(self):
        from factonio.config.config import load_settings, resolve_host_resources, save_host_resources

        with isolated_hermes_home() as home:
            _write_resources(home, "        stale_heartbeat_minutes: 30\n")
            saved = save_host_resources({"browser": ["0"], "Port": ["10001", "10002"]})
            self.assertEqual(saved, {"browser": ("0",), "Port": ("10001", "10002")})
            self.assertEqual(resolve_host_resources(), saved)
            settings = load_settings(use_root=True)
            self.assertEqual((settings["resources"], settings["stale_heartbeat_minutes"]),
                             ({"browser": 1, "Port": ["10001", "10002"]}, 30))
            before = (home / "config.yaml").read_bytes()
            for bad in ({"browser": []}, {"bad-name": 1}, {"1st": 1}, {"gpu": 1, "GPU": 2}, {"port": ["a,b"]}, ["x"]):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    save_host_resources(bad)
            self.assertEqual((home / "config.yaml").read_bytes(), before)
            self.assertEqual(save_host_resources({}), {})
            self.assertEqual(resolve_host_resources(), {})

    def test_corrupt_config_or_bad_value_raises(self):
        from factonio.config.config import resolve_host_resources

        with isolated_hermes_home() as home:
            for body in ("        resources: 3\n", "        resources:\n          browser: 0\n"):
                _write_resources(home, body)
                with self.subTest(body=body), self.assertRaises(ValueError):
                    resolve_host_resources()
            (home / "config.yaml").write_text("plugins: [\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                resolve_host_resources()


class TestHookSchema(unittest.TestCase):
    HOOK = {"name": "e2e", "kind": "custom", "command": "true", "resources": {"port": 1, "browser": 1}}

    def test_resources_are_validated_sorted_and_v3_only(self):
        from factonio.harness import schema as hs

        self.assertEqual(hs.validate_hooks([self.HOOK])[0]["resources"], {"browser": 1, "port": 1})
        self.assertEqual(hs.validate_hooks([{**self.HOOK, "resources": {"GPU": 1}}])[0]["resources"], {"GPU": 1})
        for bad in ({}, {"browser": 0}, {"bad-name": 1}, {"gpu": 1, "GPU": 1}, [1]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hs.validate_hooks([{**self.HOOK, "resources": bad}])
        self.assertIn("resources", hs.V3_ONLY_HOOK_KEYS)
        self.assertTrue(hs.hook_report_version_errors({"schema_version": 2}, [self.HOOK]))
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 3}, [self.HOOK]), [])

    def test_adding_a_claim_keeps_the_approval_digest(self):
        from factonio.harness import approval as ha
        from tests.test_harness_exclusive_hooks import _harness_repo, _set_hooks

        with isolated_hermes_home() as home:
            repo, _ = _harness_repo(home)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            digest = ha.compute_harness_command_digest(manifest)[0]
            live = _set_hooks(repo, [{**manifest["hooks"][0], "resources": {"browser": 1}}, manifest["hooks"][1]])
            self.assertEqual(ha.compute_harness_command_digest(live)[0], digest)


HOLDER = {"hook": "e2e", "repo": "svc"}


def _slots() -> Any:
    from factonio.harness.runtime_parts import resource_slots
    return resource_slots


def _fast_polls(case: unittest.TestCase) -> None:
    patcher = mock.patch.object(_slots(), "POLL_INTERVAL_S", 0.01)
    patcher.start()
    case.addCleanup(patcher.stop)


class _Waiter(threading.Thread):
    """Runs `hold_resources` in a thread: ``waiting`` is set on the first wait message, ``held`` once it holds, and it
    releases when ``release`` is set."""

    def __init__(self, claims: dict[str, int], caps: Any) -> None:
        super().__init__(daemon=True)
        self.claims, self.caps = claims, caps
        self.waiting, self.held, self.release = threading.Event(), threading.Event(), threading.Event()
        self.messages: list[str] = []
        self.labels: dict[str, tuple[str, ...]] = {}

    def on_wait(self, info: dict[str, Any]) -> None:
        self.messages.append(info["message"])
        self.waiting.set()

    def capacities(self) -> Any:
        # Once released, a still-queued waiter sees capacity that fits its claim, so cleanup never waits on it.
        if self.release.is_set():
            return {name: tuple(str(i) for i in range(count)) for name, count in self.claims.items()}
        return self.caps()

    def run(self) -> None:
        with _slots().hold_resources(self.claims, HOLDER, self.on_wait, capacities_fn=self.capacities) as held:
            self.labels = held
            self.held.set()
            self.release.wait(30)


class TestSlotStore(unittest.TestCase):
    def setUp(self) -> None:
        _fast_polls(self)
        self.waiters: list[_Waiter] = []
        self.addCleanup(self._release_all)

    def _release_all(self) -> None:
        for w in self.waiters:
            w.release.set()
        for w in self.waiters:
            w.join(30)

    def _start(self, claims: dict[str, int], caps: Any) -> _Waiter:
        w = _Waiter(claims, caps)
        self.waiters.append(w)
        w.start()
        return w

    def test_one_slot_serializes_and_unrelated_resources_do_not_wait(self):
        with isolated_hermes_home():
            caps = lambda: {"browser": ("0",), "lint": ("0",)}
            first = self._start({"browser": 1}, caps)
            self.assertTrue(first.held.wait(30))
            second = self._start({"browser": 1}, caps)
            self.assertTrue(second.waiting.wait(30))
            self.assertFalse(second.held.is_set())
            other = self._start({"lint": 1}, caps)
            self.assertTrue(other.held.wait(30))
            first.release.set()
            self.assertTrue(second.held.wait(30))
            self.assertEqual(second.labels, {"browser": ("0",)})
            self.assertEqual(second.messages, ["Waiting for browser resource: all 1 slot in use"])

    def test_two_slots_third_waits_then_gets_the_freed_label(self):
        with isolated_hermes_home():
            caps = lambda: {"port": ("10001", "10002")}
            a = self._start({"port": 1}, caps)
            self.assertTrue(a.held.wait(30))
            b = self._start({"port": 1}, caps)
            self.assertTrue(b.held.wait(30))
            self.assertEqual({a.labels["port"], b.labels["port"]}, {("10001",), ("10002",)})
            c = self._start({"port": 1}, caps)
            self.assertTrue(c.waiting.wait(30))
            a.release.set()
            self.assertTrue(c.held.wait(30))
            self.assertEqual(c.labels, a.labels)

    def test_fifo_head_keeps_idle_slots_so_a_big_job_is_not_starved(self):
        with isolated_hermes_home():
            caps = lambda: {"db": ("0", "1", "2", "3")}
            small = self._start({"db": 2}, caps)
            self.assertTrue(small.held.wait(30))
            big = self._start({"db": 3}, caps)
            self.assertTrue(big.waiting.wait(30))
            later = self._start({"db": 2}, caps)
            self.assertTrue(later.waiting.wait(30))
            self.assertEqual(later.messages, ["Waiting for db resource: 1 ahead in the queue"])
            self.assertEqual(big.messages, ["Waiting for db resource: 2 of 4 slots free, needs 3"])
            small.release.set()
            self.assertTrue(big.held.wait(30))
            self.assertFalse(later.held.is_set())
            big.release.set()
            self.assertTrue(later.held.wait(30))

    def test_unmeetable_claims_wait_with_a_message_and_never_block_others(self):
        with isolated_hermes_home():
            caps_now: dict[str, Any] = {"browser": ("0",)}
            caps = lambda: dict(caps_now)
            too_big = self._start({"browser": 2}, caps)
            self.assertTrue(too_big.waiting.wait(30))
            self.assertEqual(too_big.messages[-1], "Waiting for browser resource: needs 2 slots but this host has 1; "
                                                   "raise settings.resources.browser")
            missing = self._start({"gpu": 1}, caps)
            self.assertTrue(missing.waiting.wait(30))
            self.assertEqual(missing.messages[-1], "Waiting for gpu resource: this host doesn't configure it; "
                                                   "add settings.resources.gpu")
            fits = self._start({"browser": 1}, caps)
            self.assertTrue(fits.held.wait(30))
            fits.release.set()
            fits.join(30)
            caps_now["browser"] = ("0", "1")
            self.assertTrue(too_big.held.wait(30))

    def test_invalid_settings_wait_with_a_message(self):
        with isolated_hermes_home():
            def broken() -> Any:
                raise ValueError("settings.resources.browser must be a positive integer")

            w = self._start({"browser": 1}, broken)
            self.assertTrue(w.waiting.wait(30))
            self.assertEqual(w.messages[-1], "Waiting for browser resource: this host's settings.resources is "
                                             "invalid; fix the root config.yaml")
            self.assertFalse(w.held.is_set())

    def test_a_killed_holder_frees_its_slot_at_once(self):
        with isolated_hermes_home() as home:
            code = ("import sys; sys.path.insert(0, sys.argv[1]);"
                    "from factonio.harness.runtime_parts.resource_slots import hold_resources;"
                    "cm = hold_resources({'browser': 1}, {'hook': 'h', 'repo': 'r'},"
                    " capacities_fn=lambda: {'browser': ('0',)}); cm.__enter__();"
                    "print('held', flush=True); sys.stdin.read()")
            proc = subprocess.Popen([sys.executable, "-c", code, str(PLUGIN_ROOT / "src")], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, text=True)
            assert proc.stdout is not None and proc.stdin is not None
            self.assertEqual(proc.stdout.readline().strip(), "held")
            status = _slots().resource_status({"browser": ("0",)})
            self.assertEqual([h["hook"] for h in status["browser"]["held"]], ["h"])
            proc.kill()
            proc.wait(30)
            proc.stdout.close()
            proc.stdin.close()
            with _slots().hold_resources({"browser": 1}, HOLDER, lambda i: self.fail(i),
                                         capacities_fn=lambda: {"browser": ("0",)}) as held:
                self.assertEqual(held, {"browser": ("0",)})
            self.assertEqual(_slots().resource_status({"browser": ("0",)})["browser"],
                             {"capacity": 1, "labels": ["0"], "retiring": [], "held": [], "queued": []})
            self.assertEqual(os.stat(home / "plugin-data" / "factonio" / "resources.db").st_mode & 0o777, 0o600)

    def test_waiting_card_ids_lists_only_live_queued_workers(self):
        with isolated_hermes_home():
            caps = lambda: {"browser": ("0",)}
            holder = self._start({"browser": 1}, caps)
            self.assertTrue(holder.held.wait(30))
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_wait"}):
                waiter = self._start({"browser": 1}, caps)
                self.assertTrue(waiter.waiting.wait(30))
            self.assertEqual(_slots().waiting_card_ids(), frozenset({"t_wait"}))
            holder.release.set()
            self.assertTrue(waiter.held.wait(30))
            self.assertEqual(_slots().waiting_card_ids(), frozenset())

    def test_a_fresh_store_is_set_up_once_under_the_shared_init_guard(self):
        from factonio.foundation import sqlite_store
        from factonio.harness.runtime_parts import resource_slots as rs

        caps = {"browser": ("0",)}
        with isolated_hermes_home(), mock.patch.object(sqlite_store, "init_guard", wraps=sqlite_store.init_guard) as guard:
            for _ in range(2):
                with rs.hold_resources({"browser": 1}, {"hook": "e2e", "repo": "svc"}, capacities_fn=lambda: caps):
                    pass
            self.assertEqual(guard.call_count, 1)
            path = rs.resources_db_path()
            self.assertTrue(path.with_name("resources.db.lock").is_file())
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            path.unlink()  # a store deleted while this process runs is set up again, not used schema-less
            with rs.hold_resources({"browser": 1}, {"hook": "e2e", "repo": "svc"}, capacities_fn=lambda: caps):
                pass
            self.assertEqual(guard.call_count, 2)

    def test_resource_env(self):
        self.assertEqual(_slots().resource_env({"port": ("10001", "10002"), "browser": ("0",)}),
                         {"FACTONIO_RESOURCE_PORT": "10001,10002", "FACTONIO_RESOURCE_BROWSER": "0"})


ENV_HOOK = ("import os, pathlib, sys; "
            "pathlib.Path(sys.argv[1]).write_text(os.environ.get('FACTONIO_RESOURCE_BROWSER', '-'))")


class TestRunnerHandOff(unittest.TestCase):
    def setUp(self) -> None:
        _fast_polls(self)

    def _repo(self, home: Path, out: Path) -> Path:
        from tests.test_harness_exclusive_hooks import _harness_repo, _set_hooks

        repo, _ = _harness_repo(home)
        _set_hooks(repo, [{"name": "e2e", "kind": "custom", "resources": {"browser": 1},
                           "command": [sys.executable, "-c", ENV_HOOK, str(out)]},
                          {"name": "lint", "kind": "static_check", "command": "true"}])
        return repo

    def test_hook_gets_its_labels_and_the_wait_is_not_its_duration(self):
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home() as home:
            _write_resources(home, "        resources:\n          browser: ['9222']\n")
            out = home / "env.txt"
            repo = self._repo(home, out)
            events: list[dict[str, Any]] = []
            results: list[dict[str, Any]] = []
            waiting = threading.Event()

            def progress(event: dict[str, Any]) -> None:
                events.append(event)
                if event.get("event") == "hook_waiting":
                    waiting.set()

            with _slots().hold_resources({"browser": 1}, HOLDER, capacities_fn=lambda: {"browser": ("9222",)}):
                runner = threading.Thread(target=lambda: results.append(run_harness_hooks(repo, progress_cb=progress)))
                runner.start()
                self.assertTrue(waiting.wait(30))
                self.assertFalse(out.exists())
            runner.join(60)
            res = results[0]
            self.assertTrue(res["ok"], res)
            self.assertEqual(out.read_text(), "9222")
            e2e = next(r for r in res["results"] if r["name"] == "e2e")
            self.assertEqual(e2e["resources"], {"browser": ["9222"]})
            self.assertGreaterEqual(e2e["resource_wait_s"], 0)
            kinds = [(e.get("event"), e.get("name")) for e in events]
            self.assertLess(kinds.index(("hook_waiting", "e2e")), kinds.index(("hook_started", "e2e")))
            waited = next(e for e in events if e.get("event") == "hook_waiting")
            self.assertEqual(waited["message"], "Waiting for browser resource: all 1 slot in use")

    def test_an_owner_stop_puts_the_running_hook_back_in_the_queue_ahead_of_later_hooks(self):
        from factonio.harness import run_harness_hooks
        from tests.test_harness_exclusive_hooks import _harness_repo, _set_hooks

        with isolated_hermes_home() as home:
            _write_resources(home, "        resources:\n          browser: 1\n")
            runs = home / "runs.txt"
            repo, _ = _harness_repo(home)
            # The first run never ends on its own; the rerun after the stop passes at once.
            script = ("import sys, time, pathlib; p = pathlib.Path(sys.argv[1]); n = len(p.read_text()) if p.exists() else 0;"
                      " p.write_text('x' * (n + 1)); time.sleep(60 if n == 0 else 0)")
            _set_hooks(repo, [{"name": "e2e", "kind": "custom", "resources": {"browser": 1},
                               "command": [sys.executable, "-c", script, str(runs)]}])
            started = threading.Event()
            events: list[dict[str, Any]] = []
            results: list[dict[str, Any]] = []

            def progress(event: dict[str, Any]) -> None:
                events.append(event)
                if event.get("event") == "hook_started":
                    started.set()

            runner = threading.Thread(target=lambda: results.append(run_harness_hooks(repo, progress_cb=progress)))
            runner.start()
            self.assertTrue(started.wait(30))
            for _ in range(600):
                if runs.exists():
                    break
                threading.Event().wait(0.05)
            late = _Waiter({"browser": 1}, lambda: {"browser": ("0",)})
            late.start()
            self.assertTrue(late.waiting.wait(30))
            reason = "the host owner removed the shared resource slot it held"
            for _ in range(200):
                if _slots().stop_outside({}, reason):
                    break
                threading.Event().wait(0.05)
            runner.join(60)
            e2e = results[0]["results"][0]
            self.assertEqual((e2e["ok"], e2e["requeued"], runs.read_text()), (True, [reason], "xx"))
            self.assertFalse(late.held.is_set())
            self.assertEqual([e.get("event") for e in events if e.get("name") == "e2e"].count("hook_started"), 2)
            self.assertTrue(late.held.wait(30))
            late.release.set()
            late.join(30)

    def test_a_hook_without_resources_never_touches_the_store(self):
        from factonio.harness import run_harness_hooks
        from tests.test_harness_exclusive_hooks import _harness_repo

        with isolated_hermes_home() as home:
            repo, _ = _harness_repo(home)
            self.assertTrue(run_harness_hooks(repo)["ok"])
            self.assertFalse((home / "plugin-data" / "factonio" / "resources.db").exists())


class TestCli(unittest.TestCase):
    def test_parser_accepts_run_hooks_and_resources(self):
        import argparse
        from factonio.entrypoints.commands_harness import build_harness_parser

        p = build_harness_parser(argparse.ArgumentParser())
        self.assertEqual(p.parse_args(["run-hooks", ".", "--hook", "unit", "--hook", "e2e"]).hook_names,
                         ["unit", "e2e"])
        self.assertEqual(p.parse_args(["resources", "."]).action, "resources")

    def test_run_hooks_filters_by_name_and_rejects_unknown_names(self):
        from factonio.harness import run_harness_hooks
        from tests.test_harness_exclusive_hooks import _harness_repo

        with isolated_hermes_home() as home:
            repo, _ = _harness_repo(home)
            self.assertEqual([r["name"] for r in run_harness_hooks(repo, names=["props"])["results"]], ["props"])
            with self.assertRaises(ValueError):
                run_harness_hooks(repo, names=["nope"])

    def test_resources_reports_capacity_claims_and_holders(self):
        from factonio.harness import harness_resources
        from tests.test_harness_exclusive_hooks import _harness_repo, _set_hooks

        with isolated_hermes_home() as home:
            _write_resources(home, "        resources:\n          browser: 1\n")
            repo, _ = _harness_repo(home)
            _set_hooks(repo, [{"name": "e2e", "kind": "custom", "command": "true", "resources": {"browser": 1}}])
            with mock.patch("factonio.harness.runtime.owned_worktree",
                            return_value={"root": repo, "approval_key": "k", "label": "svc"}), \
                    mock.patch("factonio.harness.runtime.owned_label", return_value="svc"), \
                    _slots().hold_resources({"browser": 1}, HOLDER, capacities_fn=lambda: {"browser": ("0",)}):
                out = harness_resources(str(repo))
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["claims"], {"e2e": {"browser": 1}})
            self.assertEqual([h["hook"] for h in out["resources"]["browser"]["held"]], ["e2e"])
            _write_resources(home, "        resources: 3\n")
            with mock.patch("factonio.harness.runtime.owned_worktree", return_value={"root": repo, "approval_key": "k"}), \
                    mock.patch("factonio.harness.runtime.owned_label", return_value="svc"):
                bad = harness_resources(str(repo))
            self.assertFalse(bad["ok"])
            self.assertIn("settings.resources", bad["error"])


class TestClaimLoosening(unittest.TestCase):
    def test_removing_or_lowering_a_committed_claim_is_gate_loosening(self):
        from factonio.harness import detect_harness_gate_loosening
        from tests._harness_fixtures import _commit_all
        from tests.test_harness_exclusive_hooks import _harness_repo, _set_hooks

        with isolated_hermes_home() as home:
            repo, plain_base = _harness_repo(home)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            arch, props = manifest["hooks"]
            _set_hooks(repo, [arch, {**props, "resources": {"browser": 2}}])  # adding a claim tightens the gate
            gate = detect_harness_gate_loosening(repo, plain_base)
            self.assertEqual((gate["loosened"], gate["findings"]), (False, []), gate)
            base = _commit_all(repo, "claim")
            short = base[:12]
            cases = (({"browser": 2}, []), ({"browser": 3}, []), ({"browser": 2, "port": 1}, []),
                     ({"browser": 1}, ["lowers `resources.browser` from 2 to 1"]),
                     ({"port": 1}, ["removes its committed `resources.browser` (2)"]),
                     (None, ["removes its committed `resources.browser` (2)"]))
            for claims, reasons in cases:
                with self.subTest(claims=claims):
                    _set_hooks(repo, [arch, props if claims is None else {**props, "resources": claims}])
                    gate = detect_harness_gate_loosening(repo, base)
                    self.assertEqual(gate["findings"], [f"Gate loosening: hook 'props' {why} (vs {short})"
                                                        for why in reasons], gate)
                    self.assertEqual((gate["loosened"], gate["loosened_hook_commands"]),
                                     (bool(reasons), ["props"] if reasons else []))



def _row(rid: int, hold: str, resource: str, *, needed: int = 1, label: Any = None, waiting: bool = False,
         within: str = "", hook: str = "h") -> dict[str, Any]:
    return {"id": rid, "hold": hold, "within": within, "resource": resource, "needed": needed, "label": label,
            "acquired_at": None if waiting else 1.0, "hook": hook, "repo": "r"}


class TestDeadlocks(unittest.TestCase):
    CAPS = {"browser": ("0",), "port": ("1",)}

    def test_a_hook_waiting_inside_a_hook_that_holds_its_slot_is_the_victim(self):
        rows = [_row(1, "outer", "browser", label="0", hook="e2e"), _row(2, "inner", "browser", waiting=True, within="outer", hook="nested")]
        victim = _slots().deadlock_victim(rows, self.CAPS)
        self.assertEqual(victim[0], 2)
        self.assertEqual(victim[1], "Shared resources would deadlock: e2e (r) holds browser and runs a hook that waits; "
                                    "nested (r) holds nothing and waits for browser. This hook gave up so the others can run.")

    def test_a_cycle_through_another_workstream_names_its_newest_waiter_not_a_bystander(self):
        rows = [_row(1, "p", "browser", label="0"), _row(2, "q", "port", label="1"), _row(3, "p", "port", waiting=True),
                _row(4, "r", "browser", waiting=True, within="q"), _row(5, "s", "browser", waiting=True)]
        self.assertEqual(_slots().deadlock_victim(rows, self.CAPS)[0], 4)

    def test_ordinary_waits_and_claims_the_owner_must_raise_are_not_cycles(self):
        dl = _slots().deadlock_victim
        self.assertIsNone(dl([_row(1, "a", "browser", label="0"), _row(2, "b", "browser", waiting=True)], self.CAPS))
        self.assertIsNone(dl([_row(1, "a", "browser", label="0"), _row(2, "b", "gpu", waiting=True, within="a")], self.CAPS))
        self.assertIsNone(dl([_row(1, "a", "browser", label="0"), _row(2, "b", "port", waiting=True, within="a")], self.CAPS))

    def test_a_nested_run_that_needs_its_outer_hooks_slot_gives_up_instead_of_hanging(self):
        _fast_polls(self)
        with isolated_hermes_home():
            with _slots().hold_resources({"browser": 1}, HOLDER, capacities_fn=lambda: {"browser": ("0",)}) as held:
                code = ("import sys; sys.path.insert(0, sys.argv[1]);"
                        "from factonio.harness.runtime_parts import resource_slots as rs; rs.POLL_INTERVAL_S = 0.01\n"
                        "try:\n"
                        "    with rs.hold_resources({'browser': 1}, {'hook': 'nested', 'repo': 'r'}, capacities_fn=lambda: {'browser': ('0',)}):\n"
                        "        print('held')\n"
                        "except rs.ResourceDeadlock as exc:\n"
                        "    print(exc)")
                out = subprocess.run([sys.executable, "-c", code, str(PLUGIN_ROOT / "src")], capture_output=True, text=True,
                                     timeout=60, env={**os.environ, **_slots().resource_env(held)})
            self.assertTrue(out.stdout.startswith("Shared resources would deadlock: e2e (svc) holds browser"), out.stdout + out.stderr)


class TestCapacityChanges(unittest.TestCase):
    def test_lowering_capacity_lets_hooks_on_removed_slots_finish_before_another_starts(self):
        _fast_polls(self)
        with isolated_hermes_home():
            caps = {"now": ("0", "1", "2")}
            holders = [_Waiter({"browser": 1}, lambda: {"browser": caps["now"]}) for _ in range(3)]
            for w in holders:
                w.start()
                self.assertTrue(w.held.wait(30))
            self.assertEqual([w.labels["browser"] for w in holders], [("0",), ("1",), ("2",)])
            caps["now"] = ("0", "1")
            holders[0].release.set()
            holders[0].join(30)
            late = _Waiter({"browser": 1}, lambda: {"browser": caps["now"]})
            late.start()
            self.assertTrue(late.waiting.wait(30))
            self.assertEqual(late.messages[-1], "Waiting for browser resource: 1 removed slot is still in use; it frees up "
                                                "as those hooks end")
            self.assertEqual(_slots().resource_status({"browser": caps["now"]})["browser"]["retiring"], ["2"])
            holders[2].release.set()
            self.assertTrue(late.held.wait(30))
            self.assertEqual(late.labels["browser"], ("0",))
            for w in (holders[1], late):
                w.release.set()
                w.join(30)

    def test_a_process_the_hook_starts_after_the_stop_arrived_is_ended_too(self):
        _fast_polls(self)
        with isolated_hermes_home():
            with _slots().hold_resources({"browser": 1}, HOLDER, capacities_fn=lambda: {"browser": ("0",)}) as held:
                _slots().stop_outside({}, "slot removed")
                for _ in range(600):
                    if held.stopped is not None:
                        break
                    threading.Event().wait(0.01)
                late = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                        env={**os.environ, **_slots().resource_env(held)})
                self.assertIsNotNone(late.wait(30))

    def test_the_owner_stop_ends_only_the_hook_on_a_removed_slot(self):
        _fast_polls(self)
        with isolated_hermes_home():
            caps = lambda: {"browser": ("0", "1")}  # noqa: E731
            keep = _Waiter({"browser": 1}, caps)
            keep.start()
            self.assertTrue(keep.held.wait(30))
            with _slots().hold_resources({"browser": 1}, HOLDER, capacities_fn=caps) as held:
                self.assertEqual(held["browser"], ("1",))
                sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                           env={**os.environ, **_slots().resource_env(held)})
                self.assertEqual(_slots().stop_outside({"browser": ("0",)}, "slot removed"), 1)
                self.assertIsNotNone(sleeper.wait(30))
                self.assertEqual(held.stopped, "slot removed")
            keep.release.set()
            keep.join(30)
            self.assertTrue(keep.held.is_set())


if __name__ == "__main__":
    unittest.main()
