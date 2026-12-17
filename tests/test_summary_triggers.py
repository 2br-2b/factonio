"""Unit 2 of the opt-in `factonio_summary` feature: lifecycle enqueue triggers, Kanban observer hooks and
bounded synchronous Watchdog alert rewriting."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests.test_verify_panel import _register

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

MODEL = {"phase": "summary", "provider": "openrouter", "model": "cheap-1", "source": "auxiliary.factonio_summary"}
ATTN_OK = json.dumps({"headline": "Build worker stopped responding", "detail": "No heartbeat for 40 minutes. "
                      "Restart the card or check the worker log."})


def _db(home: Path) -> Path:
    return home / "plugin-data" / "factonio" / "summaries.db"


def _rows(home: Path) -> list[dict[str, Any]]:
    if not _db(home).exists():
        return []
    with contextlib.closing(sqlite3.connect(_db(home))) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM summaries ORDER BY created_at, kind, entity_key")]


def _keys(home: Path) -> list[tuple[str, str]]:
    return sorted((r["kind"], r["entity_key"]) for r in _rows(home))


def _input(home: Path, kind: str, entity_key: str) -> dict[str, Any]:
    row = next(r for r in _rows(home) if r["kind"] == kind and r["entity_key"] == entity_key)
    return json.loads(row["input_json"])["fields"]


@contextlib.contextmanager
def _enabled(model: Any = MODEL) -> Iterator[mock.MagicMock]:
    """Summary slot configured, background drainer stubbed (rows stay `pending` for inspection)."""
    with mock.patch("factonio.summaries.resolve_explicit_summary_model", return_value=model), \
            mock.patch("factonio.runtime.summary_hooks.resolve_explicit_summary_model", return_value=model), \
            mock.patch("factonio.summaries.worker.kick_drainer") as kick:
        yield kick


@contextlib.contextmanager
def _real_drainer() -> Iterator[mock.MagicMock]:
    """Summary slot configured with the real background drainer and a fast injected provider call."""
    llm = mock.MagicMock(return_value=ATTN_OK)
    with mock.patch("factonio.summaries.resolve_explicit_summary_model", return_value=MODEL), \
            mock.patch("factonio.runtime.summary_hooks.resolve_explicit_summary_model", return_value=MODEL), \
            mock.patch("factonio.summaries.call_summary_llm", llm):
        yield llm


def _wait_status(home: Path, kind: str, entity_key: str, status: str, timeout_s: float = 10.0) -> list[str]:
    """Poll (no dispatch tick, no HTTP read) until the row reaches ``status``; returns the observed statuses."""
    deadline = time.monotonic() + timeout_s
    while True:
        seen = [r["status"] for r in _rows(home) if r["kind"] == kind and r["entity_key"] == entity_key]
        if seen == [status] or time.monotonic() > deadline:
            return seen
        time.sleep(0.02)


def _create_card(title: str, skill: str, *, workstream: str = "acme-svc-ws", assignee: str = "factonio") -> str:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        return kb.create_task(conn, title=title, body="body", assignee=assignee, created_by="factonio",
                              tenant=workstream, skills=[skill])


def _complete(task_id: str, verdict: str, summary: str) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        assert kb.complete_task(conn, task_id, summary=summary, metadata={"verdict": verdict})


def _set_status(task_id: str, status: str) -> None:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
        conn.commit()


class TestEnqueueBestEffort(unittest.TestCase):
    def test_never_raises_and_is_silent_when_off(self):
        from factonio import summaries

        with isolated_hermes_home(stores=True) as home:
            self.assertIsNone(summaries.enqueue_best_effort("card_name", "t_1", {"title": "x"}))
            self.assertFalse(_db(home).exists())
            with _enabled():
                self.assertIsNone(summaries.enqueue_best_effort("card_name", "", {"title": "x"}))
                self.assertIsNone(summaries.enqueue_best_effort("card_name", None, {"title": "x"}))
                self.assertIsNone(summaries.enqueue_best_effort("bogus_kind", "t_1", {"title": "x"}))
                self.assertIsNotNone(summaries.enqueue_best_effort("card_name", "t_1", {"title": "x"}))
            with mock.patch("factonio.summaries.enqueue_if_enabled", side_effect=RuntimeError("boom")):
                self.assertIsNone(summaries.enqueue_best_effort("card_name", "t_2", {"title": "x"}))
            self.assertEqual(_keys(home), [("card_name", "t_1")])

    def test_kick_flag_is_forwarded(self):
        from factonio import summaries

        with isolated_hermes_home(stores=True), _enabled() as kick:
            summaries.enqueue_best_effort("card_name", "t_1", {"title": "x"}, kick=False)
            kick.assert_not_called()
            summaries.enqueue_best_effort("card_name", "t_2", {"title": "x"})
            kick.assert_called_once()


class TestOrchestratorTriggers(unittest.TestCase):
    def test_off_by_default_creates_no_summaries_db(self):
        from factonio.orchestrator import spawn_design_card, spawn_build_card, start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            started = start_workstream("acme/svc", "Add rate limiting", mode="feature")
            spawn_design_card("acme/svc", started["workstream"], title="Rate limit UI")
            spawn_build_card("acme/svc", started["workstream"], "Token bucket", "Add a token bucket", unit="bucket")
            start_workstream("acme/svc", "Fix typo", mode="quick")
            self.assertFalse(_db(home).exists())

    def test_define_workstream_names_workstream_and_card_but_no_unit(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with _enabled() as kick:
                started = start_workstream("acme/svc", "Add rate limiting to POST /v1/events", mode="feature")
            workstream, tid = started["workstream"], started["task_id"]
            self.assertEqual(_keys(home), sorted([("workstream_name", workstream), ("card_name", tid)]))
            self.assertEqual(_input(home, "workstream_name", workstream)["request"],
                             "Add rate limiting to POST /v1/events")
            self.assertEqual(_input(home, "card_name", tid)["phase"], "define")
            self.assertTrue(kick.called)
            self.assertTrue(all(r["status"] == "pending" and r["repo_slug"] == "acme-svc" for r in _rows(home)))

    def test_direct_build_adds_a_stable_unit_name(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with _enabled():
                stamped = start_workstream("acme/svc", "Fix the typo", mode="quick", unit="typo-fix")
                plain = start_workstream("acme/svc", "Bump the version", mode="quick")
            keys = _keys(home)
            self.assertIn(("unit_name", f"{stamped['workstream']}::unit:typo-fix"), keys)
            self.assertIn(("unit_name", f"{plain['workstream']}::card:{plain['task_id']}"), keys)
            self.assertIn(("card_name", stamped["task_id"]), keys)

    def test_design_and_build_cards_are_named_and_verify_cards_are_not(self):
        from factonio.orchestrator import spawn_design_card, spawn_build_card, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            workstream = "acme-svc-ws"
            with _enabled():
                design = spawn_design_card("acme/svc", workstream, title="Rate limit settings", brief="A settings panel")
                impl = spawn_build_card("acme/svc", workstream, "Token bucket", "Add a token bucket",
                                                 unit="bucket")
                loose = spawn_build_card("acme/svc", workstream, "Docs", "Document the limiter")
                ver = spawn_verification_pair("acme/svc", workstream, pr_number=7, impl_card_id=impl["task_id"],
                                              head_sha="deadbeef" * 5, run_hint="pytest -q")
            keys = _keys(home)
            self.assertIn(("card_name", design["task_id"]), keys)
            self.assertEqual(_input(home, "card_name", design["task_id"])["brief"], "A settings panel")
            self.assertIn(("card_name", impl["task_id"]), keys)
            self.assertIn(("unit_name", f"{workstream}::unit:bucket"), keys)
            self.assertIn(("unit_name", f"{workstream}::card:{loose['task_id']}"), keys)
            for verify_id in (ver.get("verify_diff_task_id"), ver.get("verify_blackbox_task_id")):
                self.assertNotIn(verify_id, {k for _, k in keys})

    def test_idempotent_replay_does_not_duplicate_rows(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with _enabled():
                first = spawn_build_card("acme/svc", "acme-svc-ws", "Token bucket", "Body", unit="bucket",
                                                  idempotency_key="k1")
                again = spawn_build_card("acme/svc", "acme-svc-ws", "Token bucket", "Body", unit="bucket",
                                                  idempotency_key="k1")
            self.assertEqual(first["task_id"], again["task_id"])
            self.assertEqual(len(_rows(home)), 2)

    def test_enqueue_failure_never_breaks_the_spawn(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with mock.patch("factonio.summaries.enqueue_if_enabled", side_effect=sqlite3.OperationalError("locked")):
                started = start_workstream("acme/svc", "Add rate limiting", mode="quick", unit="limits")
            self.assertTrue(started["ok"])

    def test_holdout_references_in_inputs_are_redacted(self):
        from factonio.orchestrator import spawn_design_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with _enabled():
                card = spawn_design_card("acme/svc", "acme-svc-ws", title="Panel", brief="see holdout/s1.md")
            self.assertNotIn("holdout/", json.dumps(_input(home, "card_name", card["task_id"])))


class TestPanelAttention(unittest.TestCase):
    SUMMARY = {"panel_id": "vp_abc123", "consensus": "reject", "reason": "openai rejected",
               "disagreement_summary": "anthropic passed; openai rejected: missing test", "has_disagreement": True,
               "vendors": ["anthropic", "openai"], "pr": {"repo": "acme/svc", "number": 7}, "local_target": None}

    def test_reject_inconclusive_or_split_panels_are_queued_by_panel_id(self):
        from factonio.orchestrator import _enqueue_panel_attention

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with _enabled():
                _enqueue_panel_attention(self.SUMMARY, enabled=True)
                _enqueue_panel_attention({**self.SUMMARY, "panel_id": "vp_inc", "consensus": "inconclusive",
                                          "has_disagreement": False}, enabled=True)
                _enqueue_panel_attention({**self.SUMMARY, "panel_id": "vp_split", "consensus": "pending"},
                                         enabled=True)
                _enqueue_panel_attention({**self.SUMMARY, "panel_id": "vp_pass", "consensus": "pass",
                                          "has_disagreement": False}, enabled=True)
                _enqueue_panel_attention({**self.SUMMARY, "panel_id": "vp_ro"}, enabled=False)
            self.assertEqual(_keys(home), [("panel_disagreement", "vp_abc123"), ("panel_disagreement", "vp_inc"),
                                           ("panel_disagreement", "vp_split")])
            fields = _input(home, "panel_disagreement", "vp_abc123")
            self.assertEqual((fields["consensus"], fields["pr_number"]), ("reject", 7))
            self.assertEqual(_rows(home)[0]["repo_slug"], "acme/svc")

    def test_evaluate_panel_enqueues_only_when_recording(self):
        from factonio import orchestrator

        lanes = {"vp_abc123": [{"task_id": "t_1"}]}
        with isolated_hermes_home(stores=True) as home, _enabled(), \
                mock.patch.object(orchestrator, "load_panel_lanes", return_value=lanes), \
                mock.patch.object(orchestrator, "summarize_panel", return_value={**self.SUMMARY, "lanes": [],
                                                                                 "merge_allowed": False}), \
                mock.patch.object(orchestrator, "expected_panel_lane_ids", return_value=None):
            orchestrator.evaluate_verification_panel(panel_id="vp_abc123", record_trail=False)
            self.assertFalse(_db(home).exists())
            orchestrator.evaluate_verification_panel(panel_id="vp_abc123", record_trail=True)
            self.assertEqual(_keys(home), [("panel_disagreement", "vp_abc123")])


class TestArenaTriggers(unittest.TestCase):
    def test_arena_cards_and_new_workstream_are_named_through_the_spawn_listener(self):
        from factonio.arena.arena import _SPAWN_LISTENERS, add_spawn_listener
        from factonio.runtime.summary_hooks import on_arena_spawned
        from tests.test_arena import _spawn

        add_spawn_listener(on_arena_spawned)
        add_spawn_listener(on_arena_spawned)
        self.assertEqual(_SPAWN_LISTENERS.count(on_arena_spawned), 1)
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with _enabled():
                res = _spawn(workstream=None)
            keys = _keys(home)
            self.assertIn(("workstream_name", res["workstream"]), keys)
            for tid in res["candidate_task_ids"] + [res["judge_task_id"]]:
                self.assertIn(("card_name", tid), keys)
            self.assertEqual(_input(home, "card_name", res["judge_task_id"])["role"], "arena judge")

    def test_existing_workstream_is_not_renamed_and_listener_errors_are_contained(self):
        from factonio.arena import arena
        from tests.test_arena import _spawn

        def _boom(event: dict) -> None:
            raise RuntimeError("listener down")

        seen: list[dict] = []
        with isolated_hermes_home(stores=True) as home, mock.patch.object(arena, "_SPAWN_LISTENERS", [_boom, seen.append]):
            _register(home)
            res = _spawn(workstream="acme-svc-arena")
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0]["new_workstream"])
        self.assertEqual(len(seen[0]["cards"]), 3)

    def test_listener_is_silent_when_off(self):
        from factonio.runtime.summary_hooks import on_arena_spawned

        with isolated_hermes_home(stores=True) as home:
            on_arena_spawned({"repo_slug": "acme-svc", "workstream": "t", "new_workstream": True, "cards": [("t_1", "x")]})
            self.assertFalse(_db(home).exists())


class TestArenaEvaluateTriggers(unittest.TestCase):
    def setUp(self) -> None:
        from factonio.arena import arena
        from factonio.runtime.summary_hooks import on_arena_evaluated

        patcher = mock.patch.object(arena, "_EVALUATE_LISTENERS", [on_arena_evaluated])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _arena(self, home: Path) -> dict[str, Any]:
        from tests.test_arena import _spawn

        _register(home)
        return _spawn()

    def test_observer_enqueue_kicks_the_real_drainer_to_ready_without_a_tick(self):
        from factonio.arena.arena import evaluate_arena

        with isolated_hermes_home(stores=True) as home:
            res = self._arena(home)
            failed = res["candidate_task_ids"][0]
            _set_status(failed, "failed")
            with _real_drainer() as llm, \
                    mock.patch("factonio.runtime.summary_hooks.kick_drainer_if_pending") as tick:
                self.assertEqual(evaluate_arena(arena_id=res["arena_id"])["status"], "needs_attention")
                self.assertEqual(_wait_status(home, "card_attention", failed, "ready"), ["ready"])
            tick.assert_not_called()
            self.assertEqual(llm.call_count, 1)

    def test_failed_candidate_queues_one_idempotent_attention_row_for_that_card(self):
        from factonio.arena.arena import evaluate_arena

        with isolated_hermes_home(stores=True) as home:
            res = self._arena(home)
            failed = res["candidate_task_ids"][0]
            _set_status(failed, "failed")
            with _enabled() as kick:
                self.assertEqual(evaluate_arena(arena_id=res["arena_id"])["status"], "needs_attention")
                evaluate_arena(arena_id=res["arena_id"])
                self.assertEqual(kick.call_count, 2)
            self.assertEqual([(r["kind"], r["entity_key"], r["status"]) for r in _rows(home)],
                             [("card_attention", failed, "pending")])
            fields = _input(home, "card_attention", failed)
            self.assertEqual((fields["event"], fields["role"], fields["status"], fields["phase"]),
                             ("arena_needs_attention", "arena candidate", "failed", "define"))
            self.assertNotIn(str(home), json.dumps(fields))

    def test_cancelled_judge_is_the_attention_card(self):
        from factonio.arena.arena import evaluate_arena
        from tests.test_arena import _finish_candidates

        with isolated_hermes_home(stores=True) as home:
            res = self._arena(home)
            _finish_candidates(res)
            _set_status(res["judge_task_id"], "cancelled")
            with _enabled():
                evaluate_arena(arena_id=res["arena_id"])
            self.assertEqual(_keys(home), [("card_attention", res["judge_task_id"])])
            self.assertEqual(_input(home, "card_attention", res["judge_task_id"])["role"], "arena judge")

    def test_in_progress_dashboard_polling_and_off_are_silent(self):
        from factonio.arena.arena import evaluate_arena, evaluate_arena_public

        with isolated_hermes_home(stores=True) as home:
            res = self._arena(home)
            with _enabled():
                self.assertEqual(evaluate_arena(arena_id=res["arena_id"])["status"], "candidates_in_progress")
            self.assertFalse(_db(home).exists())
            _set_status(res["candidate_task_ids"][0], "failed")
            evaluate_arena(arena_id=res["arena_id"])
            self.assertFalse(_db(home).exists())
            with _enabled():
                self.assertEqual(evaluate_arena_public(arena_id=res["arena_id"])["arena"]["status"], "needs_attention")
            self.assertFalse(_db(home).exists())

    def test_listener_errors_are_contained(self):
        from factonio.arena import arena

        def _boom(event: dict) -> None:
            raise RuntimeError("listener down")

        seen: list[dict] = []
        with isolated_hermes_home(stores=True) as home, mock.patch.object(arena, "_EVALUATE_LISTENERS", [_boom, seen.append]):
            res = self._arena(home)
            ev = arena.evaluate_arena(arena_id=res["arena_id"])
        self.assertTrue(ev["ok"])
        self.assertEqual((seen[0]["arena_id"], seen[0]["repo_slug"], seen[0]["status"]),
                         (res["arena_id"], "acme-svc", "candidates_in_progress"))
        self.assertNotIn("manifest_path", seen[0])


def _gate(**kw: Any) -> dict[str, Any]:
    return {"ok": True, "repo": "Acme/Svc", "pr_number": 12, "title": "Add limiter", "ready_to_merge": False,
            "blockers": ["Failed checks: ci"], "blocker_category": "ci_failed", "head_sha": "a" * 40, **kw}


class TestGateTriggers(unittest.TestCase):
    def test_blocked_and_errored_gates_are_queued_but_ready_and_ci_waits_are_not(self):
        from factonio.repos.pr_gate import record_change_gate

        with isolated_hermes_home(stores=True) as home:
            with _enabled():
                record_change_gate("acme/svc", 12, _gate(), workstream=None, card_id=None, actor=None)
                record_change_gate("acme/svc", 13, _gate(pr_number=13, ready_to_merge=True, blockers=[]),
                                workstream=None, card_id=None, actor=None)
                record_change_gate("acme/svc", 14, _gate(pr_number=14, blockers=["Pending checks: ci"]),
                                workstream=None, card_id=None, actor=None)
                record_change_gate("acme/svc", 15, {"ok": False, "repo": "acme/svc", "pr_number": 15,
                                                 "error": "gh api graphql failed"},
                                workstream=None, card_id=None, actor=None)
            self.assertEqual(_keys(home), [("gate_hold", "acme/svc#12"), ("gate_hold", "acme/svc#15")])
            fields = _input(home, "gate_hold", "acme/svc#12")
            self.assertEqual((fields["decision"], fields["result"], fields["blockers"]),
                             ("change_gate", "blocked", ["Failed checks: ci"]))
            self.assertEqual(_input(home, "gate_hold", "acme/svc#15")["result"], "error")

    def test_pending_ci_with_another_blocker_is_still_a_hold(self):
        from factonio.repos.pr_gate import _only_waiting_on_ci

        self.assertTrue(_only_waiting_on_ci(_gate(blockers=["Pending checks: ci"])))
        self.assertFalse(_only_waiting_on_ci(_gate(blockers=["Pending checks: ci", "Unresolved review threads (1)"])))
        self.assertFalse(_only_waiting_on_ci(_gate(ok=False, blockers=["Pending checks: ci"])))
        self.assertFalse(_only_waiting_on_ci(_gate(blockers=[])))

    def test_merge_refusals_are_queued_and_merges_are_not(self):
        from factonio.repos.publish_merge import record_land

        common = dict(expected_head_sha=None, method="squash", delete_branch=True, allow_patch_continuity=False,
                      allow_stacked_merge=False, workstream=None, card_id=None, actor=None)
        with isolated_hermes_home(stores=True) as home:
            with _enabled():
                record_land("acme/svc", 12, {"ok": False, "error": "PR failed merge gate: Failed checks: ci",
                                               "gate": _gate()}, **common)
                record_land("acme/svc", 20, {"ok": False, "error": "HEAD mismatch", "gate": None}, **common)
                record_land("acme/svc", 21, {"ok": True, "merged": True, "gate": _gate(pr_number=21)}, **common)
            self.assertEqual(_keys(home), [("gate_hold", "acme/svc#12"), ("gate_hold", "acme/svc#20")])
            fields = _input(home, "gate_hold", "acme/svc#20")
            self.assertEqual((fields["decision"], fields["result"], fields["reason"]),
                             ("land_change", "refused", "HEAD mismatch"))

    def test_override_hints_never_reach_the_summary_input(self):
        from factonio.repos.pr_gate import enqueue_gate_hold

        with isolated_hermes_home(stores=True) as home, _enabled():
            enqueue_gate_hold("acme/svc", _gate(), decision="land_change", result="refused",
                              reason="stacked on 'base'; merge bottom-up, or pass allow_stacked_merge=True")
            self.assertNotIn("allow_stacked_merge", json.dumps(_rows(home)))

    def test_unidentifiable_gates_are_skipped(self):
        from factonio.repos.pr_gate import enqueue_gate_hold

        with isolated_hermes_home(stores=True) as home, _enabled():
            for bad in ({"repo": "", "pr_number": 1}, {"repo": "a/b", "pr_number": True}, {"repo": "a/b"}):
                enqueue_gate_hold("acme/svc", bad, decision="change_gate", result="blocked", reason="x")
            self.assertFalse(_db(home).exists())


class TestKanbanSummaryHooks(unittest.TestCase):
    def test_blocked_card_is_queued_by_card_id_and_kicks_the_drainer(self):
        from factonio.runtime.summary_hooks import on_task_blocked

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            tid = _create_card("[implement] Token bucket", "factonio:build")
            with _enabled() as kick:
                digest = on_task_blocked(task_id=tid, assignee="factonio", board=None, run_id=1,
                                         reason="Which rate limit should I use?")
            self.assertIsNotNone(digest)
            kick.assert_called_once_with(db_path=None)
            self.assertEqual(_keys(home), [("card_attention", tid)])
            fields = _input(home, "card_attention", tid)
            self.assertEqual((fields["event"], fields["phase"], fields["reason"]),
                             ("blocked", "build", "Which rate limit should I use?"))

    def test_blocked_observer_enqueue_kicks_the_real_drainer_to_ready_without_a_tick(self):
        from factonio.runtime.summary_hooks import on_task_blocked

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            tid = _create_card("[implement] Token bucket", "factonio:build")
            with _real_drainer() as llm, \
                    mock.patch("factonio.runtime.summary_hooks.kick_drainer_if_pending") as tick:
                started = time.monotonic()
                self.assertIsNotNone(on_task_blocked(task_id=tid, assignee="factonio", reason="Which limit?"))
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(_wait_status(home, "card_attention", tid, "ready"), ["ready"])
            tick.assert_not_called()
            self.assertEqual(llm.call_count, 1)
            self.assertIn("Build worker stopped responding", _rows(home)[0]["output_json"] or "")

    def test_hooks_ignore_other_assignees_and_are_silent_when_off(self):
        from factonio.runtime.summary_hooks import on_task_blocked, on_worker_exited

        with isolated_hermes_home(stores=True) as home:
            tid = _create_card("[implement] x", "factonio:build")
            other = _create_card("Other", "x", assignee="default")
            self.assertIsNone(on_task_blocked(task_id=tid, assignee="factonio", reason="r"))
            with _enabled(), mock.patch("factonio.runtime.summary_hooks._load_task") as load:
                self.assertIsNone(on_task_blocked(task_id=other, assignee="default", reason="r"))
                self.assertIsNone(on_task_blocked(task_id=None, assignee="factonio", reason="r"))
                self.assertIsNone(on_worker_exited(task_id=other, assignee="default", exit_kind="signaled"))
                load.assert_not_called()
            self.assertFalse(_db(home).exists())

    def test_repo_only_summary_model_enables_hooks(self):
        from factonio.runtime.summary_hooks import _summary_enabled_anywhere

        def _resolve(slug: Any = None) -> Any:
            return MODEL if slug == "acme-svc" else None

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with mock.patch("factonio.runtime.summary_hooks.resolve_explicit_summary_model", side_effect=_resolve):
                self.assertTrue(_summary_enabled_anywhere())
            with mock.patch("factonio.runtime.summary_hooks.resolve_explicit_summary_model", return_value=None):
                self.assertFalse(_summary_enabled_anywhere())

    def test_only_reject_or_inconclusive_verify_verdicts_are_queued(self):
        from factonio.runtime.summary_hooks import on_task_completed

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            rejected = _create_card("[verify:code] PR #7", "factonio:verify-code")
            inconclusive = _create_card("[verify:behavior] PR #7", "factonio:verify-behavior")
            passed = _create_card("[verify:code] PR #8", "factonio:verify-code")
            build = _create_card("[implement] x", "factonio:build")
            _complete(rejected, "reject", "Missing test for holdout/scenario.md path")
            _complete(inconclusive, "inconclusive", "Could not start server")
            _complete(passed, "pass", "ok")
            _complete(build, "reject", "n/a")
            with _enabled():
                for tid, summary in ((rejected, "Missing test for holdout/scenario.md path"),
                                     (inconclusive, "Could not start server"), (passed, "ok"), (build, "n/a")):
                    on_task_completed(task_id=tid, assignee="factonio", summary=summary)
            self.assertEqual(_keys(home), sorted([("card_attention", rejected), ("card_attention", inconclusive)]))
            fields = _input(home, "card_attention", rejected)
            self.assertEqual((fields["event"], fields["verdict"]), ("verdict", "reject"))
            self.assertNotIn("holdout/", json.dumps(fields))

    def test_worker_exit_failures_and_triage_are_queued_clean_exits_are_not(self):
        from factonio.runtime.summary_hooks import on_worker_exited

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            crashed = _create_card("[implement] crash", "factonio:build")
            clean = _create_card("[implement] clean", "factonio:build")
            limited = _create_card("[implement] limited", "factonio:build")
            triaged = _create_card("[implement] triage", "factonio:build")
            _set_status(triaged, "triage")
            with _enabled():
                on_worker_exited(task_id=crashed, assignee="factonio", exit_kind="signaled", exit_code=-9,
                                 outcome="crashed")
                on_worker_exited(task_id=clean, assignee="factonio", exit_kind="clean_exit", exit_code=0)
                on_worker_exited(task_id=limited, assignee="factonio", exit_kind="rate_limited", exit_code=75)
                on_worker_exited(task_id=triaged, assignee="factonio", exit_kind="clean_exit", exit_code=0)
            self.assertEqual(_keys(home), sorted([("card_attention", crashed), ("card_attention", triaged)]))
            self.assertEqual(_input(home, "card_attention", crashed)["exit_kind"], "signaled")
            self.assertEqual(_input(home, "card_attention", triaged)["status"], "triage")

    def test_missing_card_or_kanban_errors_never_raise(self):
        from factonio.runtime.summary_hooks import on_task_blocked, on_task_completed

        with isolated_hermes_home(stores=True) as home:
            with _enabled():
                self.assertIsNone(on_task_blocked(task_id="t_missing", assignee="factonio", reason="r"))
                with mock.patch("factonio.runtime.summary_hooks.open_kanban_ro", side_effect=sqlite3.DatabaseError("bad")):
                    self.assertIsNone(on_task_completed(task_id="t_x", assignee="factonio", summary="s"))
            self.assertFalse(_db(home).exists())

    def test_dispatch_tick_kicks_the_drainer_only_when_rows_are_due(self):
        from factonio.runtime.summary_hooks import on_dispatch_tick_drain

        with isolated_hermes_home(stores=True), mock.patch("factonio.runtime.summary_hooks.kick_drainer_if_pending") as kick:
            on_dispatch_tick_drain(dry_run=True)
            kick.assert_not_called()
            on_dispatch_tick_drain(board=None, dry_run=False)
            kick.assert_called_once_with()
            kick.side_effect = RuntimeError("boom")
            on_dispatch_tick_drain()
        with isolated_hermes_home(stores=True) as home:
            on_dispatch_tick_drain()
            self.assertFalse(_db(home).exists())

    def test_hooks_are_registered_with_the_plugin_context(self):
        import factonio
        from factonio.runtime import summary_hooks

        ctx = mock.MagicMock()
        factonio._register_summary_hooks(ctx)
        registered = {c.args[0]: c.args[1] for c in ctx.register_hook.call_args_list}
        self.assertEqual(registered, {
            "kanban_task_blocked": summary_hooks.on_task_blocked,
            "kanban_task_completed": summary_hooks.on_task_completed,
            "on_kanban_worker_exited": summary_hooks.on_worker_exited,
            "on_kanban_dispatch_tick": summary_hooks.on_dispatch_tick_drain,
        })
        from factonio.arena.arena import _EVALUATE_LISTENERS, _SPAWN_LISTENERS

        self.assertIn(summary_hooks.on_arena_spawned, _SPAWN_LISTENERS)
        self.assertIn(summary_hooks.on_arena_evaluated, _EVALUATE_LISTENERS)


class TestHookParityCheck(unittest.TestCase):
    def test_registered_hook_names_reads_literal_names_and_flags_dynamic_ones(self):
        sys.path.insert(0, str(PLUGIN_ROOT / "tools"))
        try:
            import check_repo_integrity as integrity
        finally:
            sys.path.pop(0)
        src = 'ctx.register_hook("a", f)\nctx.register_hook(name, g)\nctx.other("b", h)\nregister_hook("c")\n'
        self.assertEqual(integrity.registered_hook_names(src), ["a", "<dynamic>"])
        errors: list[str] = []
        integrity.check_hook_parity(errors)
        self.assertEqual(errors, [])

    def test_hook_parity_check_runs_without_pyyaml(self):
        import subprocess

        probe = ("import sys; sys.modules['yaml'] = None; sys.path.insert(0, sys.argv[1]); "
                 "import check_repo_integrity as i; errors = []; i.check_hook_parity(errors); "
                 "assert errors == [], errors; assert 'kanban_task_blocked' in i.registered_hook_names("
                 "open(sys.argv[2], encoding='utf-8').read())")
        proc = subprocess.run([sys.executable, "-c", probe, str(PLUGIN_ROOT / "tools"), str(PLUGIN_ROOT / "src/factonio/__init__.py")],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class TestWatchdogAlertSummaries(unittest.TestCase):
    def setUp(self) -> None:
        from factonio.summaries.worker import ALERT_SLOTS

        deadline = time.monotonic() + 5
        while ALERT_SLOTS.live and time.monotonic() < deadline:
            time.sleep(0.01)

    def _tick(self, home: Path, **kw: Any) -> tuple[dict, Any]:
        from factonio.runtime.watchdog import run_watchdog_tick
        from tests.test_watchdog_liveness import _FakeCtx, _add_task

        now = time.time()
        db = home / "kanban.db"
        _add_task(db, "t_a", now=now, started_ago=3600, heartbeat_ago=3000, pid=1, workstream="acme-svc-i9")
        ctx = _FakeCtx()
        res = run_watchdog_tick(ctx, now=now, db_path_override=db, pid_alive_fn=lambda p: False,
                                runs_root=home / "none", **kw)
        return res, ctx

    def test_unset_slot_keeps_alerts_deterministic_and_creates_no_db(self):
        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.summaries.call_summary_llm") as llm:
            res, ctx = self._tick(home)
            alert = res["alerts"][0]
            self.assertEqual(alert["kind"], "dead_worker")
            self.assertNotIn("raw_reason", alert)
            self.assertNotIn("summary", alert)
            llm.assert_not_called()
            self.assertFalse(_db(home).exists())

    def test_configured_slot_rewrites_reason_and_keeps_raw_diagnostics(self):
        with isolated_hermes_home(stores=True) as home, _enabled(), \
                mock.patch("factonio.summaries.call_summary_llm", return_value=ATTN_OK) as llm:
            res, ctx = self._tick(home)
            alert = res["alerts"][0]
            self.assertIn("Worker PID 1 is no longer running", alert["raw_reason"])
            self.assertEqual(alert["summary"]["headline"], "Build worker stopped responding")
            self.assertEqual(alert["reason"], f"{alert['summary']['headline']} — {alert['summary']['detail']}")
            self.assertEqual(ctx.events[0][1]["reason"], alert["reason"])
            self.assertLessEqual(llm.call_args.args[2], 10.0)
            self.assertEqual([(r["kind"], r["entity_key"], r["status"]) for r in _rows(home)],
                             [("watchdog_alert", "t_a", "ready")])

    def test_invalid_output_errors_and_timeouts_fall_back_deterministically(self):
        for effect in ({"return_value": "not json"}, {"side_effect": TimeoutError("slow")},
                       {"side_effect": RuntimeError("down")}):
            with self.subTest(effect=effect), isolated_hermes_home(stores=True) as home, _enabled(), \
                    mock.patch("factonio.summaries.call_summary_llm", **effect):
                res, _ = self._tick(home)
                alert = res["alerts"][0]
                self.assertNotIn("raw_reason", alert)
                self.assertTrue(alert["reason"].startswith("Worker PID 1 is no longer running"))

    def test_exhausted_tick_budget_skips_the_call(self):
        from factonio.runtime.watchdog import _summarize_alert

        item = {"task_id": "t_a", "kind": "dead_worker", "reason": "raw", "workstream": "acme-svc-i9"}
        with isolated_hermes_home(stores=True), _enabled(), mock.patch("factonio.summaries.call_summary_llm") as llm:
            _summarize_alert(item, {"slugs": None}, time.monotonic() - 1)
            llm.assert_not_called()
        self.assertEqual(item, {"task_id": "t_a", "kind": "dead_worker", "reason": "raw", "workstream": "acme-svc-i9"})

    def test_per_call_timeout_is_the_remaining_budget_capped_at_ten_seconds(self):
        from factonio.runtime import watchdog

        item = {"task_id": "t_a", "kind": "dead_worker", "reason": "raw", "workstream": "acme-svc-i9"}
        with mock.patch.object(watchdog, "summarize_watchdog_alert_sync", return_value=None) as sync, \
                mock.patch.object(watchdog, "list_repos", return_value={"acme-svc": {}}):
            watchdog._summarize_alert(dict(item), {"slugs": None}, time.monotonic() + 60)
            self.assertEqual(sync.call_args.kwargs["timeout_s"], 10.0)
            self.assertEqual(sync.call_args.kwargs["repo_slug"], "acme-svc")
            watchdog._summarize_alert(dict(item), {"slugs": None}, time.monotonic() + 2)
            self.assertLessEqual(sync.call_args.kwargs["timeout_s"], 2.0)
            sync.side_effect = RuntimeError("boom")
            broken = dict(item)
            watchdog._summarize_alert(broken, {"slugs": None}, time.monotonic() + 5)
            self.assertEqual(broken, item)


if __name__ == "__main__":
    unittest.main()
