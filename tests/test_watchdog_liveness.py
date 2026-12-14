"""Clean-room tests for watchdog PID/side-effect liveness, phase thresholds, bounded triage and Unit Retry caps."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests.test_watchdog_metrics_api import (
    _FakeCtx,
    _kanban_conn,
    _SeededHome,
    _seed_unit_cards,
    _write_registry,
)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Factonio Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Factonio Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def _add_task(
    db_path: Path,
    tid: str,
    *,
    now: float,
    skill: str = "factonio:implement",
    started_ago: float = 3600,
    heartbeat_ago: float | None = None,
    pid: int | None = None,
    claim_lock: str | None = None,
    max_runtime: int | None = None,
    workspace: str | None = None,
    workstream: str = "acme-api-i9",
    events: tuple[tuple[str, float], ...] = (),
    comments: tuple[tuple[str, str, float], ...] = (),
) -> None:
    beat = now - heartbeat_ago if heartbeat_ago is not None else None
    with _kanban_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at,
                               started_at, last_heartbeat_at, worker_pid, claim_lock, max_runtime_seconds,
                               workspace_path)
            VALUES (?, ?, 'factonio', 'running', ?, 'sess', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (tid, f"[card] {tid}", workstream, json.dumps([skill]), now - started_ago, now - started_ago,
             beat, pid, claim_lock, max_runtime, workspace),
        )
        cur = conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, last_heartbeat_at, worker_pid,
                                   claim_lock, max_runtime_seconds)
            VALUES (?, 'factonio', 'running', ?, ?, ?, ?, ?)
            """,
            (tid, now - started_ago, beat, pid, claim_lock, max_runtime),
        )
        run_id = cur.lastrowid
        for kind, ago in events:
            conn.execute(
                "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, NULL, ?)",
                (tid, run_id, kind, now - ago),
            )
        for author, body, ago in comments:
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (tid, author, body, now - ago),
            )


def _scan(db_path: Path, now: float, **kwargs):
    from factonio.runtime.watchdog import scan_stuck_cards

    kwargs.setdefault("runs_root", db_path.parent / "no-runs")
    return {f["task_id"]: f for f in scan_stuck_cards(db_path, now=now, **kwargs)}


class _CountingTriage:
    def __init__(self, response) -> None:
        self.response = response
        self.calls: list[dict] = []

    def __call__(self, context: dict):
        self.calls.append(context)
        if isinstance(self.response, BaseException):
            raise self.response
        if callable(self.response):
            return self.response(context)
        return self.response


def _bind_guard_llm(case: unittest.TestCase) -> mock.Mock:
    """Bind a plugin ``ctx.llm`` that fails the test when called (unbound again on cleanup)."""
    from factonio.summaries import set_plugin_llm

    llm = mock.Mock()
    llm.complete.side_effect = AssertionError("LLM must not be called")
    set_plugin_llm(llm)
    case.addCleanup(set_plugin_llm, None)
    return llm


class TestPhaseThresholds(unittest.TestCase):
    def test_phase_defaults_floor_cap_and_overrides(self):
        from factonio.config.config import PHASE_STALE_HEARTBEAT_MINUTES, resolve_stale_heartbeat_minutes as r

        self.assertEqual(
            PHASE_STALE_HEARTBEAT_MINUTES,
            {"verify-code": 10, "verify-behavior": 15, "define": 20, "build": 25, "design": 30},
        )
        for phase, minutes in PHASE_STALE_HEARTBEAT_MINUTES.items():
            self.assertEqual(r(phase), minutes)
            self.assertEqual(r(phase, stale_heartbeat_minutes=20), minutes)
        self.assertEqual(r("other"), 20)
        self.assertEqual(r(None), 20)
        # Floor when configured above the default.
        self.assertEqual(r("verify-diff", stale_heartbeat_minutes=40), 40)
        self.assertEqual(r("design", stale_heartbeat_minutes=25), 30)
        self.assertEqual(r("other", stale_heartbeat_minutes=40), 40)
        # Cap when configured below the default.
        self.assertEqual(r("design", stale_heartbeat_minutes=12), 12)
        self.assertEqual(r("verify-diff", stale_heartbeat_minutes=12), 10)
        # Per-phase override wins over both.
        self.assertEqual(r("implement", stale_heartbeat_minutes=40, phase_overrides={"implement": 5}), 5)
        self.assertEqual(r("implement", stale_heartbeat_minutes=12, phase_overrides={"design": 99}), 12)
        self.assertEqual(r("implement", phase_overrides={"implement": 0}), 25)

    def test_initial_progress_window_defaults_cap_and_opt_out(self):
        from factonio.config.config import (
            DEFAULT_INITIAL_PROGRESS_MINUTES,
            DEFAULT_SETTINGS,
            resolve_initial_progress_minutes as r,
        )

        self.assertEqual(DEFAULT_INITIAL_PROGRESS_MINUTES, 10)
        self.assertEqual(DEFAULT_SETTINGS["initial_progress_minutes"], 10)
        self.assertEqual(r("implement"), 10)
        self.assertEqual(r("design", initial_progress_minutes=12), 12)
        # Capped at the phase stale threshold so it never fires after the full check.
        self.assertEqual(r("verify-diff"), 10)
        self.assertEqual(r("verify-diff", initial_progress_minutes=15), 10)
        self.assertEqual(r("implement", initial_progress_minutes=40), 25)
        self.assertEqual(r("implement", phase_overrides={"implement": 5}), 5)
        self.assertEqual(r("implement", stale_heartbeat_minutes=6), 6)
        # Explicit non-positive values disable the check; junk falls back to the default.
        self.assertIsNone(r("implement", initial_progress_minutes=0))
        self.assertIsNone(r("implement", initial_progress_minutes=-3))
        self.assertIsNone(r("implement", initial_progress_minutes="0"))
        self.assertEqual(r("implement", initial_progress_minutes="junk"), 10)
        self.assertEqual(r("implement", initial_progress_minutes=None), 10)

    def test_initial_progress_minutes_in_config_schema(self):
        import hermes_yaml as yaml

        schema = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))["config_schema"]
        self.assertEqual(schema["initial_progress_minutes"]["type"], "int")
        self.assertEqual(schema["initial_progress_minutes"]["default"], 10)


class TestWatchdogLiveness(unittest.TestCase):
    def setUp(self) -> None:
        self.llm = _bind_guard_llm(self)

    def test_is_pid_alive_real_processes(self):
        from factonio.runtime.watchdog import _is_pid_alive

        self.assertTrue(_is_pid_alive(os.getpid()))
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        self.assertFalse(_is_pid_alive(proc.pid))
        self.assertIsNone(_is_pid_alive(0))

    def test_a_card_queued_for_a_resource_slot_is_not_stale(self):
        import threading
        from factonio.harness.runtime_parts import resource_slots

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            for tid in ("t_wait", "t_stuck"):
                _add_task(db, tid, now=now, skill="factonio:verify-diff", started_ago=22 * 60, heartbeat_ago=22 * 60,
                          pid=os.getpid(), events=(("edited", 21 * 60),))
            caps = lambda: {"browser": ("0",)}
            queued, release = threading.Event(), threading.Event()

            def wait_for_slot() -> None:
                with resource_slots.hold_resources({"browser": 1}, {"hook": "h", "repo": "r"}, lambda i: queued.set(),
                                                   capacities_fn=caps):
                    release.wait(30)

            with mock.patch.object(resource_slots, "POLL_INTERVAL_S", 0.01):
                with resource_slots.hold_resources({"browser": 1}, {"hook": "h", "repo": "r"}, capacities_fn=caps):
                    with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_wait"}):
                        waiter = threading.Thread(target=wait_for_slot, daemon=True)
                        waiter.start()
                        self.assertTrue(queued.wait(30))
                    found = _scan(db, now, pid_alive_fn=lambda pid: True)
                    self.assertNotIn("t_wait", found)
                    self.assertEqual(found["t_stuck"]["kind"], "stale_running")
                    # Hard stops still fire for a queued Card.
                    self.assertEqual(_scan(db, now, pid_alive_fn=lambda pid: False)["t_wait"]["kind"], "dead_worker")
                release.set()
                waiter.join(30)
            self.assertEqual(_scan(db, now, pid_alive_fn=lambda pid: True)["t_wait"]["kind"], "stale_running")

    def test_dead_worker_is_immediate_and_deterministic(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            # Fresh heartbeat and fresh side effects: only the dead PID can flag it.
            _add_task(db, "t_dead", now=now, started_ago=60, heartbeat_ago=5, pid=424242,
                      events=(("edited", 10),))
            triage = _CountingTriage({"classification": "working", "rationale": "x"})
            found = _scan(db, now, pid_alive_fn=lambda pid: False, triage_fn=triage)
            self.assertEqual(found["t_dead"]["kind"], "dead_worker")
            self.assertEqual(found["t_dead"]["worker_pid"], 424242)
            self.assertIn("424242", found["t_dead"]["reason"])
            self.assertEqual(triage.calls, [])

    def test_real_dead_pid_detected_without_injection(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait()
            _add_task(db, "t_dead", now=now, started_ago=60, heartbeat_ago=5, pid=proc.pid)
            _add_task(db, "t_alive", now=now, started_ago=60, heartbeat_ago=5, pid=os.getpid())
            found = _scan(db, now)
            self.assertEqual(found["t_dead"]["kind"], "dead_worker")
            self.assertNotIn("t_alive", found)

    def test_remote_claim_host_pid_is_not_probed(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_remote", now=now, started_ago=60, heartbeat_ago=5, pid=4242,
                      claim_lock="some-other-host.invalid:999")
            probe = mock.Mock(return_value=False)
            found = _scan(db, now, pid_alive_fn=probe)
            self.assertNotIn("t_remote", found)
            probe.assert_not_called()

    def test_runtime_exceeded_before_side_effects(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_long", now=now, started_ago=7200, heartbeat_ago=5, pid=1234, max_runtime=3600,
                      events=(("edited", 5),))
            triage = _CountingTriage({"classification": "working", "rationale": "x"})
            found = _scan(db, now, pid_alive_fn=lambda pid: True, triage_fn=triage)
            self.assertEqual(found["t_long"]["kind"], "runtime_exceeded")
            self.assertEqual(triage.calls, [])

    def test_phase_aware_thresholds_in_scan(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            for tid, skill in (("t_vd", "factonio:verify-diff"), ("t_vb", "factonio:verify-blackbox"),
                               ("t_def", "factonio:define"), ("t_imp", "factonio:implement"),
                               ("t_des", "factonio:design")):
                # One real post-start event 21m ago isolates the steady-state phase thresholds
                # from the early silent_start window.
                _add_task(db, tid, now=now, skill=skill, started_ago=22 * 60, heartbeat_ago=22 * 60,
                          events=(("edited", 21 * 60),))
            found = _scan(db, now)
            self.assertEqual(set(found), {"t_vd", "t_vb", "t_def"})
            self.assertEqual(found["t_vd"]["threshold_minutes"], 10)
            self.assertEqual(found["t_vd"]["phase"], "verify-code")
            self.assertEqual(found["t_vd"]["kind"], "stale_running")
            self.assertEqual(found["t_vd"]["stall_signal"], "stale_heartbeat")

            # A configured floor of 40m silences all of them; a per-phase override re-enables one.
            self.assertEqual(_scan(db, now, stale_heartbeat_minutes=40), {})
            found = _scan(db, now, stale_heartbeat_minutes=40, phase_overrides={"design": 21})
            self.assertEqual(set(found), {"t_des"})

            # Opting out of silent_start gives the same steady-state result without the event.
            for tid, skill in (("t_vd2", "factonio:verify-diff"), ("t_imp2", "factonio:implement")):
                _add_task(db, tid, now=now, skill=skill, started_ago=22 * 60, heartbeat_ago=22 * 60)
            found = _scan(db, now, initial_progress_minutes=0)
            self.assertEqual(set(found), {"t_vd", "t_vb", "t_def", "t_vd2"})
            self.assertEqual(found["t_vd2"]["kind"], "stale_running")

    def test_fresh_side_effects_suppress_stale_heartbeat(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_event", now=now, started_ago=3600, heartbeat_ago=3000, pid=1,
                      events=(("heartbeat", 30), ("completed_step", 120)))
            _add_task(db, "t_comment", now=now, started_ago=3600, heartbeat_ago=3000, pid=1,
                      comments=(("factonio", "pushed fix", 60),))
            # Heartbeat events and watchdog comments are not side effects.
            _add_task(db, "t_beats", now=now, started_ago=3600, heartbeat_ago=3000, pid=1,
                      events=(("heartbeat", 30),), comments=(("factonio:watchdog", "alert", 10),))
            triage = _CountingTriage({"classification": "stalled", "rationale": "loop"})
            found = _scan(db, now, pid_alive_fn=lambda pid: True, triage_fn=triage)
            self.assertEqual(set(found), {"t_beats"})
            self.assertEqual([c["task_id"] for c in triage.calls], ["t_beats"])

    def test_workspace_git_and_run_dir_mtime_count_as_side_effects(self):
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, GIT_ENV):
            now = time.time()
            db = home / "kanban.db"
            ws = home / "ws"
            ws.mkdir()
            subprocess.run(["git", "init", "-q", str(ws)], check=True)
            (ws / "a.txt").write_text("a", encoding="utf-8")
            subprocess.run(["git", "-C", str(ws), "add", "a.txt"], check=True)
            subprocess.run(["git", "-C", str(ws), "commit", "-qm", "a"], check=True)
            _add_task(db, "t_git", now=now, started_ago=3600, heartbeat_ago=3000, pid=1, workspace=str(ws))

            runs_root = home / "plugin-data" / "factonio" / "runs"
            (runs_root / "workstream-fresh").mkdir(parents=True)
            (runs_root / "workstream-fresh" / "spec.md").write_text("spec", encoding="utf-8")
            _add_task(db, "t_rundir", now=now, started_ago=3600, heartbeat_ago=3000, pid=1, workstream="workstream-fresh")

            stale_ws = home / "stale-ws"
            stale_ws.mkdir()
            (stale_ws / "old.txt").write_text("old", encoding="utf-8")
            old = now - 7200
            os.utime(stale_ws / "old.txt", (old, old))
            os.utime(stale_ws, (old, old))
            _add_task(db, "t_stale_ws", now=now, started_ago=3600, heartbeat_ago=3000, pid=1,
                      workspace=str(stale_ws))

            found = _scan(db, now, pid_alive_fn=lambda pid: True, runs_root=runs_root)
            self.assertEqual(set(found), {"t_stale_ws"})

            # Uncommitted edits to tracked files are tree activity too.
            future = now + 3600
            (ws / "a.txt").write_text("b", encoding="utf-8")
            os.utime(ws / "a.txt", (future - 60, future - 60))
            found = _scan(db, future, pid_alive_fn=lambda pid: True, runs_root=home / "none")
            self.assertNotIn("t_git", found)

    def test_fresh_nested_file_in_old_untracked_dir_is_a_side_effect(self):
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, GIT_ENV):
            now = time.time()
            db = home / "kanban.db"
            ws = home / "ws"
            ws.mkdir()
            subprocess.run(["git", "init", "-q", str(ws)], check=True)
            (ws / "a.txt").write_text("a", encoding="utf-8")
            subprocess.run(["git", "-C", str(ws), "add", "a.txt"], check=True)
            old = now - 7200
            subprocess.run(
                ["git", "-C", str(ws), "commit", "-qm", "a"], check=True,
                env={**os.environ, "GIT_AUTHOR_DATE": f"@{int(old)}", "GIT_COMMITTER_DATE": f"@{int(old)}"},
            )
            newdir = ws / "newdir" / "deep"
            newdir.mkdir(parents=True)
            (newdir / "work.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "newdir" / "old.txt").write_text("old", encoding="utf-8")
            for path in (ws / "a.txt", ws / "newdir" / "old.txt", newdir, ws / "newdir", ws / ".git" / "index"):
                os.utime(path, (old, old))
            # Fresh write to an existing nested file leaves both directory mtimes old.
            (newdir / "work.py").write_text("x = 2\n", encoding="utf-8")
            os.utime(newdir, (old, old))
            os.utime(ws / "newdir", (old, old))

            _add_task(db, "t_nested", now=now, started_ago=3600, heartbeat_ago=30, pid=1,
                      events=(("heartbeat", 30), ("claimed", 3600)), workspace=str(ws))
            triage = _CountingTriage({"classification": "stalled", "rationale": "loop"})
            found = _scan(db, now, pid_alive_fn=lambda pid: True, triage_fn=triage)
            self.assertEqual(found, {})
            self.assertEqual(triage.calls, [])

            from factonio.runtime.watchdog import _workspace_activity_ts

            self.assertGreaterEqual(_workspace_activity_ts(str(ws)), now - 60)

    def test_heartbeating_loop_without_side_effects(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_loop", now=now, started_ago=3600, heartbeat_ago=30, pid=1,
                      events=(("heartbeat", 30), ("heartbeat", 330), ("claimed", 3600)))
            found = _scan(db, now, pid_alive_fn=lambda pid: True)
            self.assertEqual(found["t_loop"]["kind"], "no_side_effects")
            self.assertEqual(found["t_loop"]["stall_signal"], "no_side_effects")
            self.assertIsNone(found["t_loop"]["triage"])
            self.assertGreaterEqual(found["t_loop"]["side_effect_age_seconds"], 3500)

    def test_triage_classifications(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1)

            working = _CountingTriage('```json\n{"classification": "working", "rationale": "long test run"}\n```')
            self.assertEqual(_scan(db, now, pid_alive_fn=lambda p: True, triage_fn=working), {})
            self.assertEqual(len(working.calls), 1)
            ctx = working.calls[0]
            self.assertEqual(ctx["task_id"], "t_a")
            self.assertEqual(ctx["stall_signal"], "stale_heartbeat")

            stalled = _CountingTriage({"classification": "stalled", "rationale": "same tool call repeated"})
            f = _scan(db, now, pid_alive_fn=lambda p: True, triage_fn=stalled)["t_a"]
            self.assertEqual(f["kind"], "stale_running")
            self.assertIn("same tool call repeated", f["reason"])
            self.assertEqual(f["triage"]["classification"], "stalled")

            needs = _CountingTriage({"classification": "needs_input", "rationale": "waiting on credentials"})
            f = _scan(db, now, pid_alive_fn=lambda p: True, triage_fn=needs)["t_a"]
            self.assertEqual(f["kind"], "triage_needs_input")
            self.assertIn("waiting on credentials", f["reason"])

    def test_triage_fallbacks_are_deterministic(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1)
            for response in (RuntimeError("boom"), "not json", {"classification": "maybe"},
                             lambda ctx: time.sleep(2) or {"classification": "working"}):
                with self.subTest(response=repr(response)[:30]):
                    t0 = time.monotonic()
                    f = _scan(db, now, pid_alive_fn=lambda p: True,
                              triage_fn=_CountingTriage(response), triage_timeout_s=0.2)["t_a"]
                    self.assertLess(time.monotonic() - t0, 1.5)
                    self.assertEqual(f["kind"], "stale_running")
                    self.assertIsNone(f["triage"])

    def test_triage_cooldown(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1)
            cooldowns: dict = {}
            triage = _CountingTriage({"classification": "working", "rationale": "compiling"})
            for offset in (0, 300, 600):
                self.assertEqual(
                    _scan(db, now + offset, pid_alive_fn=lambda p: True, triage_fn=triage,
                          triage_cooldowns=cooldowns), {},
                )
            self.assertEqual(len(triage.calls), 1)
            _scan(db, now + 16 * 60, pid_alive_fn=lambda p: True, triage_fn=triage, triage_cooldowns=cooldowns)
            self.assertEqual(len(triage.calls), 2)

            failing = _CountingTriage(RuntimeError("down"))
            cooldowns = {}
            for offset in (0, 60):
                f = _scan(db, now + offset, pid_alive_fn=lambda p: True, triage_fn=failing,
                          triage_cooldowns=cooldowns)
                self.assertEqual(f["t_a"]["kind"], "stale_running")
            self.assertEqual(len(failing.calls), 1)

    def test_no_llm_without_explicit_watchdog_model(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1)
            (home / "config.yaml").write_text("model:\n  provider: anthropic\n  default: some-model\n", encoding="utf-8")
            f = _scan(db, now, pid_alive_fn=lambda p: True)["t_a"]
            self.assertEqual(f["kind"], "stale_running")
            self.assertIsNone(f["triage"])
            self.llm.complete.assert_not_called()

    def test_explicit_repo_watchdog_model_uses_ctx_llm_with_repo_overrides(self):
        from factonio.config.config import save_repos_store
        from factonio.runtime.watchdog import run_watchdog_tick

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            save_repos_store({"acme-api": {"repo": "acme/api", "path": str(home),
                                           "models": {"watchdog": {"provider": "openrouter", "model": "cheap-1"}}}})
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1, workstream="acme-api-i7")
            _add_task(db, "t_other", now=now, started_ago=3600, heartbeat_ago=3000, pid=1, workstream="zzz-i1")
            ctx = _FakeCtx()
            ctx.llm = mock.Mock()
            ctx.llm.complete.return_value = mock.Mock(text='{"classification": "needs_input", "rationale": "asked"}')
            out = run_watchdog_tick(ctx, now=now, db_path_override=db, pid_alive_fn=lambda p: True,
                                    runs_root=home / "none")
            self.assertEqual({a["task_id"]: a["kind"] for a in out["alerts"]},
                             {"t_a": "triage_needs_input", "t_other": "stale_running"})
            self.llm.complete.assert_not_called()
            self.assertEqual(ctx.llm.complete.call_count, 1)
            kwargs = ctx.llm.complete.call_args.kwargs
            self.assertEqual((kwargs["task"], kwargs["purpose"]), ("factonio_watchdog", "factonio_watchdog_triage"))
            self.assertEqual((kwargs["provider"], kwargs["model"]), ("openrouter", "cheap-1"))
            self.assertLessEqual(kwargs["timeout"], 15.0)
            self.assertLessEqual(kwargs["max_tokens"], 256)

    def test_triage_degrades_on_trust_error_missing_llm_and_skips_overrides_for_aux_slots(self):
        from agent.plugin_llm import PluginLlmTrustError

        from factonio.summaries import set_plugin_llm

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            (home / "config.yaml").write_text(
                "auxiliary:\n  factonio_watchdog:\n    provider: openrouter\n    model: cheap-1\n", encoding="utf-8")
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1)
            self.llm.complete.side_effect = PluginLlmTrustError("denied")
            f = _scan(db, now, pid_alive_fn=lambda p: True)["t_a"]
            self.assertEqual((f["kind"], f["triage"]), ("stale_running", None))
            self.assertNotIn("provider", self.llm.complete.call_args.kwargs, "aux slot: Hermes applies it via task")
            set_plugin_llm(None)
            f = _scan(db, now + 3600, pid_alive_fn=lambda p: True)["t_a"]
            self.assertEqual((f["kind"], f["triage"]), ("stale_running", None))
            self.assertEqual(self.llm.complete.call_count, 1)

    def test_tick_persists_cooldowns_and_ignores_watchdog_comments_for_dedupe(self):
        from factonio.runtime.watchdog import STATE_KEY_TRIAGE_COOLDOWNS, run_watchdog_tick

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1)
            ctx = _FakeCtx()
            triage = _CountingTriage({"classification": "stalled", "rationale": "idle"})
            kw = dict(db_path_override=db, pid_alive_fn=lambda p: True, triage_fn=triage,
                      runs_root=home / "none")
            first = run_watchdog_tick(ctx, now=now, **kw)
            self.assertEqual([a["kind"] for a in first["alerts"]], ["stale_running"])
            self.assertIn("t_a", ctx.state.get(STATE_KEY_TRIAGE_COOLDOWNS))

            with _kanban_conn(db) as conn:
                conn.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('t_a', 'factonio:watchdog', ?, ?)",
                    (first["alerts"][0]["reason"], now + 1),
                )
            second = run_watchdog_tick(ctx, now=now + 360, **kw)
            self.assertTrue(second["ran"])
            self.assertEqual(second["alerts"], [])
            self.assertEqual(len(triage.calls), 1)

            with _kanban_conn(db) as conn:
                conn.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('t_a', 'human', 'ping?', ?)",
                    (now - 3500,),
                )
            third = run_watchdog_tick(ctx, now=now + 720, **kw)
            self.assertEqual(len(third["alerts"]), 1)

    def test_alerts_notifications_and_triage_context_are_barrier_scrubbed(self):
        from factonio.runtime.watchdog import run_watchdog_tick

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            leak = "see /runs/x/hold-out/case.md"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1,
                      comments=(("human", f"ping {leak}", 3500), (leak, "ok", 3400)))
            _add_task(db, "t_b", now=now)
            _add_task(db, "t_c", now=now)
            with _kanban_conn(db) as conn:
                conn.execute("UPDATE tasks SET title = ? WHERE id = 't_a'", (f"[build] {leak}",))
                conn.execute("UPDATE tasks SET status = 'blocked', result = ?, consecutive_failures = 9 WHERE id = 't_b'", (leak,))
                conn.execute("UPDATE tasks SET status = 'triage', result = ? WHERE id = 't_c'", (leak,))
            triage = _CountingTriage({"classification": "stalled", "rationale": f"looped on {leak}"})
            sent: list[dict] = []
            out = run_watchdog_tick(_FakeCtx(), now=now, db_path_override=db, pid_alive_fn=lambda p: True,
                                    triage_fn=triage, runs_root=home / "none", notify_fn=sent.append)
        alerts = {a["task_id"]: a for a in out["alerts"]}
        self.assertEqual((set(alerts), sent), ({"t_a", "t_b", "t_c"}, out["alerts"]))
        self.assertNotIn("hold-out", json.dumps([out, triage.calls]))
        self.assertEqual(triage.calls[0]["recent_comments"], [{"author": "[redacted]", "body": "ok"},
                                                               {"author": "human", "body": "[redacted]"}])
        self.assertEqual((triage.calls[0]["title"], alerts["t_a"]["title"], alerts["t_a"]["reason"], alerts["t_c"]["reason"]),
                         ("[redacted]", "[redacted]", "[redacted]", "[redacted]"))
        self.assertRegex(alerts["t_b"]["reason"], r"^Blocked after 9 consecutive failures \(cap \d+\): \[redacted\]$")

    def test_dedup_is_kind_aware_so_escalation_alerts_once(self):
        from factonio.runtime.watchdog import run_watchdog_tick

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=4242)
            ctx = _FakeCtx()
            alive = {"value": True}
            kw = dict(db_path_override=db, pid_alive_fn=lambda p: alive["value"], runs_root=home / "none")

            first = run_watchdog_tick(ctx, now=now, **kw)
            self.assertEqual([a["kind"] for a in first["alerts"]], ["stale_running"])

            alive["value"] = False
            second = run_watchdog_tick(ctx, now=now + 360, **kw)
            self.assertEqual([a["kind"] for a in second["alerts"]], ["dead_worker"])
            self.assertEqual([e[1]["kind"] for e in ctx.events], ["stale_running", "dead_worker"])

            third = run_watchdog_tick(ctx, now=now + 720, **kw)
            self.assertTrue(third["ran"])
            self.assertEqual(third["alerts"], [])
            self.assertEqual(len(ctx.events), 2)

    def test_dedup_realerts_for_a_new_run(self):
        from factonio.runtime.watchdog import run_watchdog_tick

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=4242)
            ctx = _FakeCtx()
            kw = dict(db_path_override=db, pid_alive_fn=lambda p: False, runs_root=home / "none")
            self.assertEqual(len(run_watchdog_tick(ctx, now=now, **kw)["alerts"]), 1)
            self.assertEqual(run_watchdog_tick(ctx, now=now + 360, **kw)["alerts"], [])
            with _kanban_conn(db) as conn:
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, status, started_at, worker_pid)"
                    " VALUES ('t_a', 'factonio', 'running', ?, 4243)",
                    (now + 400,),
                )
            third = run_watchdog_tick(ctx, now=now + 720, **kw)
            self.assertEqual([a["kind"] for a in third["alerts"]], ["dead_worker"])

    def test_minimal_legacy_schema(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "legacy.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT,
                    tenant TEXT, created_at REAL, started_at REAL, result TEXT);
                CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, started_at REAL);
                """
            )
            conn.execute(
                "INSERT INTO tasks VALUES ('t_old', '[verify:diff] x/y#1', 'factonio', 'running', 'ws', ?, ?, NULL)",
                (now - 3600, now - 3600),
            )
            conn.execute(
                "INSERT INTO tasks VALUES ('t_blk', '[implement] y', 'factonio', 'blocked', 'ws', ?, ?, 'stuck')",
                (now - 7200, now - 7200),
            )
            conn.execute("INSERT INTO task_runs (task_id, started_at) VALUES ('t_old', ?)", (now - 3600,))
            conn.commit()
            conn.close()
            found = _scan(db, now)
            self.assertEqual(found["t_old"]["kind"], "stale_running")
            self.assertEqual(found["t_old"]["phase"], "verify-code")
            self.assertIsNone(found["t_old"]["pid_alive"])
            self.assertEqual(found["t_blk"]["kind"], "blocked_waiting")


_STARTUP_EVENTS = (("created", 12 * 60), ("claimed", 12 * 60), ("spawned", 12 * 60),
                   ("owner_admitted", 12 * 60), ("worker_bound", 12 * 60), ("heartbeat", 30))


class TestSilentStart(unittest.TestCase):
    def setUp(self) -> None:
        self.llm = _bind_guard_llm(self)

    def test_startup_bookkeeping_and_heartbeats_alone_flag_silent_start(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_silent", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1,
                      events=_STARTUP_EVENTS, comments=(("factonio:watchdog", "earlier alert", 60),))
            found = _scan(db, now, pid_alive_fn=lambda p: True)
            f = found["t_silent"]
            self.assertEqual(f["kind"], "silent_start")
            self.assertEqual(f["stall_signal"], "silent_start")
            self.assertEqual(f["phase"], "build")
            self.assertEqual(f["initial_progress_minutes"], 10)
            self.assertEqual(f["threshold_minutes"], 25)
            self.assertIsNone(f["triage"])
            self.assertIn("12m", f["reason"])

    def test_silent_start_waits_for_the_initial_window(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_young", now=now, started_ago=9 * 60, heartbeat_ago=30, pid=1,
                      events=(("claimed", 9 * 60), ("heartbeat", 30)))
            self.assertEqual(_scan(db, now, pid_alive_fn=lambda p: True), {})
            self.assertEqual(_scan(db, now + 60, pid_alive_fn=lambda p: True)["t_young"]["kind"], "silent_start")

    def test_any_post_start_side_effect_suppresses_silent_start(self):
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, GIT_ENV):
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_event", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1,
                      events=(*_STARTUP_EVENTS, ("edited", 11 * 60)))
            _add_task(db, "t_comment", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1,
                      events=_STARTUP_EVENTS, comments=(("factonio", "reading spec", 11 * 60),))
            ws = home / "ws"
            ws.mkdir()
            (ws / "new.py").write_text("x = 1\n", encoding="utf-8")
            _add_task(db, "t_ws", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1,
                      events=_STARTUP_EVENTS, workspace=str(ws))
            # A workspace whose only mtimes predate the run start is not progress.
            stale_ws = home / "stale-ws"
            stale_ws.mkdir()
            (stale_ws / "old.txt").write_text("old", encoding="utf-8")
            old = now - 7200
            os.utime(stale_ws / "old.txt", (old, old))
            os.utime(stale_ws, (old, old))
            _add_task(db, "t_old_ws", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1,
                      events=_STARTUP_EVENTS, workspace=str(stale_ws))
            found = _scan(db, now, pid_alive_fn=lambda p: True)
            self.assertEqual(set(found), {"t_old_ws"})
            self.assertEqual(found["t_old_ws"]["kind"], "silent_start")

    def test_opt_out_and_phase_cap(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_imp", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1, events=_STARTUP_EVENTS)
            _add_task(db, "t_vd", now=now, skill="factonio:verify-diff", started_ago=6 * 60, heartbeat_ago=30,
                      pid=1, events=(("claimed", 6 * 60),))
            self.assertEqual(_scan(db, now, pid_alive_fn=lambda p: True, initial_progress_minutes=0), {})
            self.assertEqual(_scan(db, now, pid_alive_fn=lambda p: True, initial_progress_minutes=None).keys(),
                             {"t_imp"})
            found = _scan(db, now, pid_alive_fn=lambda p: True, initial_progress_minutes=5)
            self.assertEqual(set(found), {"t_imp", "t_vd"})
            self.assertEqual(found["t_vd"]["initial_progress_minutes"], 5)
            # A window wider than the phase threshold is capped: the full check owns the card then.
            found = _scan(db, now + 5 * 60, pid_alive_fn=lambda p: True, initial_progress_minutes=60)
            self.assertEqual(found["t_vd"]["kind"], "no_side_effects")
            self.assertNotIn("t_imp", found)  # 17m in, window capped at the 25m implement threshold
            found = _scan(db, now + 13 * 60, pid_alive_fn=lambda p: True, initial_progress_minutes=60)
            self.assertEqual(found["t_imp"]["kind"], "no_side_effects")

    def test_silent_start_is_triage_eligible(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1, events=_STARTUP_EVENTS)
            working = _CountingTriage({"classification": "working", "rationale": "cloning a big repo"})
            self.assertEqual(_scan(db, now, pid_alive_fn=lambda p: True, triage_fn=working), {})
            self.assertEqual(working.calls[0]["stall_signal"], "silent_start")
            self.assertEqual(working.calls[0]["initial_progress_minutes"], 10)

            stalled = _CountingTriage({"classification": "stalled", "rationale": "no tool calls"})
            f = _scan(db, now, pid_alive_fn=lambda p: True, triage_fn=stalled)["t_a"]
            self.assertEqual(f["kind"], "silent_start")
            self.assertIn("no tool calls", f["reason"])

    def test_cached_silent_start_verdict_does_not_mute_escalation(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=20 * 60, heartbeat_ago=30, pid=1,
                      events=(("claimed", 20 * 60), ("worker_bound", 20 * 60), ("heartbeat", 30)))
            cooldowns: dict = {}
            triage = _CountingTriage({"classification": "working", "rationale": "compiling"})
            self.assertEqual(_scan(db, now, pid_alive_fn=lambda p: True, triage_fn=triage,
                                   triage_cooldowns=cooldowns), {})
            self.assertEqual(cooldowns["t_a"]["stall_signal"], "silent_start")
            # 6 minutes later (inside the 15m cooldown) the card crosses the 25m implement threshold.
            triage.response = {"classification": "stalled", "rationale": "still nothing"}
            f = _scan(db, now + 6 * 60, pid_alive_fn=lambda p: True, triage_fn=triage,
                      triage_cooldowns=cooldowns)["t_a"]
            self.assertEqual(f["kind"], "no_side_effects")
            self.assertEqual(len(triage.calls), 2)
            self.assertEqual(triage.calls[1]["stall_signal"], "no_side_effects")

    def test_tick_escalates_silent_start_with_kind_aware_dedup(self):
        from factonio.runtime.watchdog import run_watchdog_tick

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1, events=_STARTUP_EVENTS)
            ctx = _FakeCtx()
            kw = dict(db_path_override=db, pid_alive_fn=lambda p: True, runs_root=home / "none")
            first = run_watchdog_tick(ctx, now=now, **kw)
            self.assertEqual([a["kind"] for a in first["alerts"]], ["silent_start"])
            second = run_watchdog_tick(ctx, now=now + 6 * 60, **kw)
            self.assertTrue(second["ran"])
            self.assertEqual(second["alerts"], [])
            third = run_watchdog_tick(ctx, now=now + 14 * 60, **kw)
            self.assertEqual([a["kind"] for a in third["alerts"]], ["no_side_effects"])
            fourth = run_watchdog_tick(ctx, now=now + 20 * 60, **kw)
            self.assertEqual(fourth["alerts"], [])
            self.assertEqual([e[1]["kind"] for e in ctx.events], ["silent_start", "no_side_effects"])

    def test_tick_honors_configured_opt_out(self):
        from factonio.runtime.watchdog import run_watchdog_tick

        with isolated_hermes_home() as home:
            now = time.time()
            db = home / "kanban.db"
            _add_task(db, "t_a", now=now, started_ago=12 * 60, heartbeat_ago=30, pid=1, events=_STARTUP_EVENTS)
            (home / "config.yaml").write_text(
                "plugins:\n  entries:\n    factonio:\n      settings:\n        initial_progress_minutes: 0\n",
                encoding="utf-8",
            )
            ctx = _FakeCtx()
            result = run_watchdog_tick(ctx, now=now, db_path_override=db, pid_alive_fn=lambda p: True,
                                       runs_root=home / "none")
            self.assertTrue(result["ran"])
            self.assertEqual(result["alerts"], [])


class TestWatchdogUnitRetries(_SeededHome):
    """A blocked Unit-stamped Build card reaches `retry_cap_reached` on its Unit's unified Retries."""

    @classmethod
    def seed_home(cls, home: Path, now_ts: float) -> None:
        _seed_unit_cards(home / "kanban.db", [
            {"id": "t_u1", "unit": "auth", "runs": [{}, {}], "created": now_ts - 9000},
            {"id": "t_u2", "unit": "auth", "status": "blocked", "runs": [{}], "failures": 1, "result": "stuck",
             "created": now_ts - 8000},
            {"id": "t_l", "body": "legacy\n", "status": "blocked", "runs": [{}], "failures": 1,
             "created": now_ts - 8000},
            {"id": "t_v", "unit": "solo", "status": "blocked", "runs": [{}], "failures": 0, "created": now_ts - 8000},
        ], now_ts)

    def _scan(self, **kw: Any) -> dict[str, dict]:
        from factonio.runtime import watchdog

        db = self.home / "kanban.db"
        findings = watchdog.scan_stuck_cards(db, now=self.now_ts, pid_alive_fn=lambda pid: False,
                                             runs_root=db.parent / "no-runs", **kw)
        return {f["task_id"]: f for f in findings}

    def test_unit_retries_reach_the_cap(self):
        db = self.home / "kanban.db"
        before = db.read_bytes()
        found = self._scan(max_retries=2)
        self.assertEqual(found["t_u2"]["kind"], "retry_cap_reached")
        self.assertEqual(found["t_u2"]["reason"],
                         "Blocked after 1 consecutive failures, 2 Unit retries (cap 2): stuck")
        self.assertNotEqual(found.get("t_l", {}).get("kind"), "retry_cap_reached")
        self.assertNotEqual(found.get("t_v", {}).get("kind"), "retry_cap_reached")
        self.assertNotEqual(self._scan(max_retries=3).get("t_u2", {}).get("kind"), "retry_cap_reached")
        self.assertEqual(db.read_bytes(), before)

    def test_legacy_reason_unchanged(self):
        found = self._scan(max_retries=1)
        self.assertEqual(found["t_l"]["reason"], "Blocked after 1 consecutive failures (cap 1): no reason")

    def test_unknown_limit_fails_closed(self):
        for bad in (None, 0, True, "3"):
            with self.subTest(limit=bad):
                found = self._scan(max_retries=bad)
                self.assertEqual(found["t_u2"]["kind"], "retry_cap_reached")
                self.assertIn("Retry limit unknown", found["t_u2"]["reason"])
                self.assertEqual(found["t_l"]["kind"], "retry_cap_reached")
                self.assertNotEqual(found.get("t_v", {}).get("kind"), "retry_cap_reached")

    def test_unreadable_workstream_query_falls_back_to_failures(self):
        with mock.patch("factonio.runtime.watchdog.query_workstream_cards", return_value=("unreadable", [], {})):
            found = self._scan(max_retries=2)
        self.assertNotEqual(found.get("t_u2", {}).get("kind"), "retry_cap_reached")

    def test_tick_resolves_default_max_retries(self):
        from factonio.runtime import watchdog

        now = time.time()
        cases = (({"default_max_retries": 5, "default_max_fix_rounds": 1}, False),
                 ({"default_max_fix_rounds": 1}, True), (None, False), ({"default_max_retries": 0}, True))
        for settings, capped in cases:
            with self.subTest(settings=settings), isolated_hermes_home() as home:
                db = home / "kanban.db"
                _seed_unit_cards(db, [{"id": "t_l", "body": "x\n", "status": "blocked", "runs": [{}], "failures": 1,
                                       "created": now - 60}], now)
                _write_registry(home, None, settings)
                out = watchdog.run_watchdog_tick(_FakeCtx(), now=now, db_path_override=db,
                                                 pid_alive_fn=lambda pid: False, runs_root=home / "no-runs")
                kinds = {a["task_id"]: a["kind"] for a in out["alerts"]}
                self.assertEqual(kinds.get("t_l") == "retry_cap_reached", capped)


if __name__ == "__main__":
    unittest.main()
