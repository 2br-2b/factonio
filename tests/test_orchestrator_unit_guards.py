"""Unit 3 (`orchestrator-unit-retry-guards`): `Unit` stamping, unified `Retry` budget and closed-`Workstream` guards
across `start_workstream`, `spawn_build_card`, `spawn_design_card`, `spawn_verification_pair`,
`workstream_closure_status`, the agent tools and the CLI."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

# AI Verification-focused: the Mechanical Verification gate is stubbed to `skipped` (covered in tests/test_mechanical_verify_gate.py).
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

REPO = "acme/svc"
WS = "acme-svc-ws"
SHA = "a" * 40
TWO_VENDORS = ["anthropic/claude-opus-4-6", "openai/gpt-5"]
UNIT_STAMP = "- Unit: `api-guards`\n"


def _register(home: Path, **kw: Any) -> Path:
    from factonio.repos import add_repo

    local = home / "dev" / "svc"
    (local / ".git").mkdir(parents=True, exist_ok=True)
    add_repo(REPO, local_path=str(local), clone=False, inspect_remote=False, **kw)
    return local


def _board() -> Path:
    return Path(os.environ["HERMES_KANBAN_DB"])


def _tasks() -> dict[str, dict[str, Any]]:
    if not _board().exists():
        return {}
    with contextlib.closing(sqlite3.connect(_board())) as conn:
        conn.row_factory = sqlite3.Row
        return {r["id"]: dict(r) for r in conn.execute("SELECT id, title, body, tenant, status FROM tasks")}


def _rows(decision: str, workstream: Optional[str] = None) -> list[dict[str, Any]]:
    from factonio import trail

    return [r for r in trail.query_decisions(workstream=workstream, limit=500) if r["decision"] == decision]


def _seed(cards: list[tuple[str, str, str, str, Optional[dict[str, Any]]]], *, body: str = "") -> None:
    """``(id, title, workstream, status, run_metadata)`` cards on Hermes's real schema (via a first real spawn), each
    Workstream with the Trail entry its start records first (Cards without one are a lost history)."""
    from hermes_cli.kanban_db_connect import connect_closing

    from factonio import trail

    for workstream in sorted({card[2] for card in cards}):
        trail.record_transition("start_workstream", workstream=workstream, phase="build", why="seed", result="spawned")
    with connect_closing(db_path=_board()) as conn:
        for i, (card_id, title, workstream, status, meta) in enumerate(cards):
            skill = "factonio:define" if title.startswith("[define]") else "factonio:implement"
            conn.execute(
                "INSERT INTO tasks (id, title, body, assignee, status, tenant, skills, created_at) "
                "VALUES (?, ?, ?, 'factonio', ?, ?, ?, ?)",
                (card_id, title, body, status, workstream, json.dumps([skill]), 100 + i),
            )
            if meta is not None:
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
                    "VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                    (card_id, 100 + i, 101 + i, json.dumps(meta)),
                )


def _merged(number: int, workstream: str = WS) -> None:
    from factonio import trail

    trail.log_decision("land_change", workstream=workstream, repo_slug=REPO, phase="merge", why="merged",
                       evidence={"change_id": number}, result="merged")


def _closed_delivery_ws() -> None:
    _seed([("t_plan", "[define] Plan", WS, "done", {"planned_units": 1}),
           ("t_done", "[implement] Unit A", WS, "done", {"pr_number": 5, "repo": REPO})])
    _merged(5)


class TestStartWorkstreamUnit(unittest.TestCase):
    def test_direct_build_stamps_unit_trail_and_result(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream(REPO, "Fix it", mode="quick", unit="API-Guards")
            self.assertEqual(res["unit"], "api-guards")
            self.assertIn(UNIT_STAMP, _tasks()[res["task_id"]]["body"])
            self.assertEqual(_rows("start_workstream")[0]["evidence"]["unit"], "api-guards")
            skip = start_workstream(REPO, "Bug fix", mode="bug", skip_define=True, unit="api-guards")
            self.assertIn(UNIT_STAMP, _tasks()[skip["task_id"]]["body"])

    def test_omitted_unit_keeps_legacy_shape(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream(REPO, "Fix it", mode="quick")
            self.assertNotIn("unit", res)
            self.assertNotIn("- Unit:", _tasks()[res["task_id"]]["body"])
            self.assertNotIn("unit", _rows("start_workstream")[0]["evidence"])

    def test_define_workstream_and_invalid_slugs_fail_closed_without_cards(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for kind in ("feature", "bug", "investigate", "refactor", "perf"):
                with self.assertRaisesRegex(ValueError, "unit applies only to direct Build workstreams"):
                    start_workstream(REPO, "Plan it", mode=kind, unit="api-guards")
            for bad in ("", "  ", "Bad Unit", "-x", "a\x00b", "holdout", 7, True, "a" * 65):
                with self.assertRaises(ValueError):
                    start_workstream(REPO, "Fix it", mode="quick", unit=bad)
            self.assertEqual(_tasks(), {})
            self.assertEqual(_rows("start_workstream"), [])


class TestWorkstreamClosureStatus(unittest.TestCase):
    def test_delivery_closes_only_when_every_unit_merged_and_idle(self):
        from factonio.orchestrator import workstream_closure_status

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            _seed([("t_a", "[implement] A", WS, "done", {"pr_number": 5, "repo": REPO}),
                   ("t_b", "[implement] B", WS, "done", {"pr_number": 6, "repo": REPO})])
            _merged(5)
            st = workstream_closure_status(WS)
            self.assertEqual((st["ok"], st["closed"], st["units_total"], st["merged_units"]), (True, False, 2, 1))
            _merged(6)
            st = workstream_closure_status(WS)  # no planned count: between units, never closed by inference
            self.assertEqual((st["closed"], st["reason"], st["waiting_reason"]), (False, None, "between_units"))
            _seed([("t_plan", "[define] Plan", WS, "done", {"planned_units": 2})])
            st = workstream_closure_status(WS)
            self.assertEqual((st["closed"], st["reason"], st["closed_reason"]), (True, "planned_units_merged",
                                                                                 "planned_units_merged"))
            _seed([("t_c", "[implement] C", WS, "running", None)])
            st = workstream_closure_status(WS)
            self.assertEqual((st["closed"], st["active_cards"]), (False, 1))
            self.assertEqual(workstream_closure_status("acme-svc-other")["closed"], False)

    def test_investigation_closes_with_done_define_and_report(self):
        from factonio.config.config import get_root_hermes_home_path
        from factonio.orchestrator import workstream_closure_status

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            run_dir = get_root_hermes_home_path() / "plugin-data" / "factonio" / "runs" / WS
            _seed([("t_def", "[define] [investigate] Why", WS, "done", None)], body="- Mode: `investigate`\n")
            st = workstream_closure_status(WS)
            self.assertEqual((st["mode"], st["closed"], st["report_exists"]), ("investigate", False, False))
            self.assertFalse(run_dir.exists())  # read-only: never creates the run directory
            run_dir.mkdir(parents=True)
            (run_dir / "investigation.md").write_text("# Root cause\n", encoding="utf-8")
            st = workstream_closure_status(WS)
            self.assertEqual((st["closed"], st["reason"]), (True, "investigation_complete"))

    def test_missing_and_unreadable_kanban_db(self):
        from factonio.orchestrator import workstream_closure_status

        with isolated_hermes_home():
            st = workstream_closure_status(WS)
            self.assertEqual((st["ok"], st["closed"], st["units_total"]), (True, False, 0))
            self.assertFalse(_board().exists())
            _board().write_bytes(b"not a sqlite database at all" * 64)
            before = _board().read_bytes()
            st = workstream_closure_status(WS)
            self.assertEqual((st["ok"], st["closed"]), (False, False))
            self.assertIn("unreadable", st["error"])
            self.assertEqual(_board().read_bytes(), before)


class TestSpawnImplementationGuards(unittest.TestCase):
    def test_unit_stamp_result_trail_and_resolved_limit(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=2)
            res = spawn_build_card(REPO, WS, "Unit A", "Do A", unit="API-Guards")
            body = _tasks()[res["task_id"]]["body"]
            self.assertIn(UNIT_STAMP, body)
            self.assertIn("- Max retries: `2`\n", body)
            self.assertEqual(res["unit"], "api-guards")
            ev = _rows("spawn_build")[0]["evidence"]
            self.assertEqual(ev["unit"], "api-guards")
            self.assertNotIn("retry_decision_id", ev)
            self.assertNotIn("closed_workstream_override", ev)
            legacy = spawn_build_card(REPO, "acme-svc-legacy", "Unit B", "Do B")
            self.assertNotIn("unit", legacy)
            self.assertNotIn("- Unit:", _tasks()[legacy["task_id"]]["body"])

    def test_card_title_carries_exactly_one_build_tag(self):
        from factonio.orchestrator import spawn_build_card

        cases = {
            "Foo": "[build] Foo",
            "[build] [build] Foo": "[build] Foo",
            "  [BUILD]\t[Build]  Unit 8: X ": "[build] Unit 8: X",
            "[build][build]Foo": "[build] Foo",
            "[design] Foo": "[build] [design] Foo",
            "Foo [build]": "[build] Foo [build]",
        }
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for i, (title, expected) in enumerate(cases.items()):
                with self.subTest(title=title):
                    res = spawn_build_card(REPO, f"acme-svc-t{i}", title, "Do")
                    self.assertEqual(_tasks()[res["task_id"]]["title"], expected)
                    self.assertEqual(_rows("spawn_build", f"acme-svc-t{i}")[0]["why"], title.strip())

    def test_max_retries_alias_wins_and_invalid_limit_displays_default(self):
        from factonio.orchestrator import get_repo, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=2)
            repo = get_repo(REPO)
            with mock.patch("factonio.orchestrator.get_repo", return_value={**repo, "max_retries": 5}):
                res = spawn_build_card(REPO, WS, "Unit A", "Do A")
            self.assertIn("- Max retries: `5`\n", _tasks()[res["task_id"]]["body"])
            with mock.patch("factonio.orchestrator.get_repo", return_value={**repo, "max_retries": None}):
                res = spawn_build_card(REPO, f"{WS}-b", "Unit B", "Do B")  # a first Build: no Retry budget needed
            self.assertIn("- Max retries: `3`\n", _tasks()[res["task_id"]]["body"])

    def test_invalid_inputs_fail_closed_before_side_effects(self):
        from factonio.config.config import get_root_hermes_home_path
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            bad_calls: list[dict[str, Any]] = [
                {"unit": ""}, {"unit": "Bad Unit"}, {"unit": 3}, {"unit": "holdout-x"},
                {"allow_closed_workstream": 0}, {"allow_closed_workstream": "true"},
            ]
            for kw in bad_calls:
                with self.subTest(kw=kw), self.assertRaises(ValueError):
                    spawn_build_card(REPO, WS, "Unit A", "Do A", **kw)
            self.assertEqual(_tasks(), {})
            self.assertEqual(_rows("spawn_build"), [])
            self.assertFalse((get_root_hermes_home_path() / "plugin-data" / "factonio" / "runs" / WS).exists())

    def test_retry_budget_enforced_per_unit_without_override(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=1)
            first = spawn_build_card(REPO, WS, "A", "Do A", unit="api-guards")
            retry = spawn_build_card(REPO, WS, "A again", "Retry A", unit="api-guards")
            with mock.patch("factonio.repos.seed_stacked_branch") as seed:
                with self.assertRaisesRegex(ValueError, r"1 of 1 retries used.*retries used: 1, max_retries: 1"):
                    spawn_build_card(REPO, WS, "A third", "Retry A", unit="api-guards",
                                              base_branch="feat/base")
                seed.assert_not_called()
            self.assertEqual(set(_tasks()), {first["task_id"], retry["task_id"]})
            other = spawn_build_card(REPO, WS, "B", "Do B", unit="other-unit")
            with self.assertRaises(TypeError):
                spawn_build_card(REPO, WS, "A forced", "Retry A", unit="api-guards", **{"allow_retry_overflow": True})
            evidence = {r["card_id"]: r["evidence"] for r in _rows("spawn_build")}
            self.assertEqual(set(evidence), {first["task_id"], retry["task_id"], other["task_id"]})
            for tid in (first["task_id"], retry["task_id"], other["task_id"]):
                self.assertNotIn("retry_decision_id", evidence[tid])

    def test_unknown_retry_budget_denies_repeat_build(self):
        from factonio.orchestrator import get_repo, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            repo = get_repo(REPO)
            with mock.patch("factonio.orchestrator.get_repo", return_value={**repo, "max_retries": 0}):
                spawn_build_card(REPO, WS, "A", "Do A", unit="api-guards")
                with self.assertRaisesRegex(ValueError, "Retry budget unknown"):
                    spawn_build_card(REPO, WS, "A again", "Retry A", unit="api-guards")
            self.assertEqual(len(_tasks()), 1)

    def test_cancelled_unrun_cards_do_not_consume_budget(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=1)
            _seed([("t_x", "[implement] A", WS, "cancelled", None),
                   ("t_y", "[implement] A", WS, "blocked", {"outcome": "blocked"})], body=UNIT_STAMP)
            spawn_build_card(REPO, WS, "A retry", "Retry A", unit="api-guards")
            with self.assertRaisesRegex(ValueError, "Retry budget exhausted"):
                spawn_build_card(REPO, WS, "A again", "Retry A", unit="api-guards")

    def test_known_interruptions_spend_no_retry_but_unknown_crashes_do(self):
        from factonio.orchestrator import spawn_build_card
        from tests.test_glossary_read_compat import EXEMPT_RUNS, insert_task_runs

        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            _seed([("t_a", "[implement] A", WS, "done", {}), ("t_b", "[implement] A", WS, "blocked", None)],
                  body=UNIT_STAMP)
            insert_task_runs(_board(), "t_b", EXEMPT_RUNS)
            retry = spawn_build_card(REPO, WS, "A retry", "Retry A", unit="api-guards")
            self.assertNotIn("retry_decision_id",
                             {r["card_id"]: r["evidence"] for r in _rows("spawn_build")}[retry["task_id"]])
            insert_task_runs(_board(), retry["task_id"], [{"outcome": "crashed", "error": "pid 9 exited with code 1"},
                                                          EXEMPT_RUNS[2]])
            with self.assertRaisesRegex(ValueError, r"Retry budget exhausted: 1 of 1 retries used"):
                spawn_build_card(REPO, WS, "A again", "Retry A", unit="api-guards")
            self.assertEqual(len(_tasks()), 3)

    def test_closed_workstream_refused_unless_overridden(self):
        from factonio.config.config import get_root_hermes_home_path
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            _closed_delivery_ws()
            with self.assertRaisesRegex(ValueError, r"is closed \(planned_units_merged\).*factonio_start.*"
                                                    r"allow_closed_workstream=True"):
                spawn_build_card(REPO, WS, "Late", "Late unit")
            self.assertEqual(set(_tasks()), {"t_plan", "t_done"})
            self.assertEqual(_rows("spawn_build"), [])
            self.assertFalse((get_root_hermes_home_path() / "plugin-data" / "factonio" / "runs" / WS).exists())
            res = spawn_build_card(REPO, WS, "Late", "Late unit", allow_closed_workstream=True)
            self.assertIs(_rows("spawn_build")[0]["evidence"]["closed_workstream_override"], True)
            # The override is only recorded when it was actually needed.
            open_ws = spawn_build_card(REPO, "acme-svc-open", "U", "Do", allow_closed_workstream=True)
            ev = {r["card_id"]: r["evidence"] for r in _rows("spawn_build")}
            self.assertNotIn("closed_workstream_override", ev[open_ws["task_id"]])
            self.assertIn(res["task_id"], ev)

    def test_unreadable_kanban_db_fails_closed(self):
        from factonio.foundation.store_kanban import BoardUnavailable
        from factonio.orchestrator import spawn_design_card, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            _board().write_bytes(b"garbage" * 200)
            for spawn in (lambda: spawn_build_card(REPO, WS, "A", "Do A", unit="api-guards"),
                          lambda: spawn_design_card(REPO, WS, allow_closed_workstream=True)):
                with self.assertRaisesRegex(BoardUnavailable, "^state_unknown: the board kanban.db is corrupt"):
                    spawn()
            self.assertEqual(_rows("spawn_build") + _rows("spawn_design"), [])


class TestSpawnDesignGuard(unittest.TestCase):
    def test_closed_workstream_refused_before_any_card_or_directory(self):
        from factonio.config.config import get_root_hermes_home_path
        from factonio.orchestrator import spawn_design_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            _closed_delivery_ws()
            for bad in (1, "yes", None):
                with self.assertRaisesRegex(ValueError, "allow_closed_workstream must be a boolean"):
                    spawn_design_card(REPO, WS, allow_closed_workstream=bad)
            with self.assertRaisesRegex(ValueError, "is closed"):
                spawn_design_card(REPO, WS, title="Late design")
            self.assertEqual(set(_tasks()), {"t_plan", "t_done"})
            self.assertFalse((get_root_hermes_home_path() / "plugin-data" / "factonio" / "runs" / WS).exists())
            self.assertEqual(_rows("spawn_design"), [])
            res = spawn_design_card(REPO, WS, title="Late design", allow_closed_workstream=True)
            self.assertTrue(res["ok"])
            self.assertIs(_rows("spawn_design")[0]["evidence"]["closed_workstream_override"], True)
            fresh = spawn_design_card(REPO, "acme-svc-fresh", title="Design")
            ev = {r["card_id"]: r["evidence"] for r in _rows("spawn_design")}
            self.assertNotIn("closed_workstream_override", ev[fresh["task_id"]])


class TestSpawnVerifyUnit(unittest.TestCase):
    def _assert_stamped(self, ids: list[str]) -> None:
        tasks = _tasks()
        for tid in ids:
            self.assertIn(UNIT_STAMP, tasks[tid]["body"])

    def test_standard_pr_and_local_targets(self):
        from factonio.orchestrator import spawn_verification_pair
        from factonio.verification.panel import parse_unit_slug

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            pr = spawn_verification_pair(REPO, WS, 5, unit="API-Guards")
            local = spawn_verification_pair(REPO, WS, branch="feat/x", head_sha=SHA, unit="api-guards")
            for res in (pr, local):
                self.assertEqual(res["unit"], "api-guards")
                ids = [res["verify_code_task_id"], res["verify_behavior_task_id"]]
                self._assert_stamped(ids)
                self.assertEqual({parse_unit_slug(_tasks()[t]["body"]) for t in ids}, {"api-guards"})
            self.assertEqual([r["evidence"]["unit"] for r in _rows("spawn_verify")], ["api-guards", "api-guards"])
            plain = spawn_verification_pair(REPO, "acme-svc-plain", 6)
            self.assertNotIn("unit", plain)
            self.assertNotIn("- Unit:", _tasks()[plain["verify_code_task_id"]]["body"])
            self.assertNotIn("unit", _rows("spawn_verify", "acme-svc-plain")[0]["evidence"])

    def test_high_rigor_panel_lanes(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for target in ({"pr_number": 5}, {"branch": "feat/x", "head_sha": SHA}):
                res = spawn_verification_pair(REPO, WS, rigor="high", panel_models=TWO_VENDORS, unit="api-guards",
                                              **target)
                lanes = res["panel"]["lanes"]
                self.assertEqual(len(lanes), 2)
                self._assert_stamped([lane[k] for lane in lanes for k in ("verify_code_task_id",
                                                                         "verify_behavior_task_id")])
                self.assertEqual(res["unit"], "api-guards")

    def test_invalid_unit_fails_before_gate_or_cards(self):
        from factonio import orchestrator

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for bad in ("", "Bad Unit", 5, False, "x\x1b[31m"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    orchestrator.spawn_verification_pair(REPO, WS, 5, unit=bad)
            self.assertEqual(_tasks(), {})
            self.assertEqual(_rows("spawn_verify"), [])


class _FakeCtx:
    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = (setup_fn, handler_fn)

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any, **_: Any) -> None:
        self.tools[name] = {"schema": schema, "handler": handler}


def _tools() -> dict[str, dict[str, Any]]:
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _FakeCtx()
    register_tools(ctx)
    return ctx.tools


def _run_cli(*argv: str) -> tuple[int, str]:
    from factonio.entrypoints.commands import register_cli

    ctx = _FakeCtx()
    register_cli(ctx, PLUGIN_ROOT)
    setup_fn, handler_fn = ctx.cli["factonio"]
    parser = argparse.ArgumentParser(prog="hermes factonio")
    setup_fn(parser)
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            handler_fn(parser.parse_args(list(argv)))
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue()


class TestToolsAndCli(unittest.TestCase):
    def test_tool_schemas_expose_optional_unit_and_overrides(self):
        tools = _tools()
        props = {name: tools[name]["schema"]["parameters"]["properties"] for name in tools}
        for name in ("factonio_start", "factonio_spawn_build", "factonio_spawn_verify"):
            self.assertEqual(props[name]["unit"]["type"], "string")
            self.assertNotIn("unit", tools[name]["schema"]["parameters"]["required"])
        self.assertNotIn("allow_retry_overflow", props["factonio_spawn_build"])
        for name in ("factonio_spawn_build", "factonio_spawn_design"):
            self.assertEqual(props[name]["allow_closed_workstream"]["type"], "boolean")
        self.assertEqual(props["factonio_update_repo"]["max_retries"]["minimum"], 1)
        self.assertNotIn("unit", props["factonio_update_repo"])

    def test_tools_forward_raw_values_so_domain_fails_closed(self):
        tools = _tools()

        def call(name: str, **args: Any) -> dict[str, Any]:
            return json.loads(tools[name]["handler"](args))

        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=1)
            ok = call("factonio_spawn_build", repo=REPO, workstream=WS, title="A", body="Do", unit="api-guards")
            self.assertEqual(ok["unit"], "api-guards")
            n = len(_tasks())
            for args in ({"unit": "Bad Unit"}, {"allow_retry_overflow": "yes"}, {"allow_closed_workstream": 1}):
                out = call("factonio_spawn_build", repo=REPO, workstream=WS, title="A", body="Do", **args)
                self.assertFalse(out.get("ok", True), out)
            self.assertEqual(len(_tasks()), n)
            out = call("factonio_start", repo=REPO, request="Plan", mode="feature", unit="api-guards")
            self.assertFalse(out.get("ok", True), out)
            out = call("factonio_spawn_verify", repo=REPO, workstream=WS, change_id=5, unit="api-guards")
            self.assertEqual(out["unit"], "api-guards")

    def test_cli_start_unit_and_resolved_limit_output(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=4)
            code, out = _run_cli("start", REPO, "Fix it", "--mode", "quick", "--unit", "api-guards")
            self.assertEqual(code, 0, out)
            self.assertIn("Unit: api-guards", out)
            code, out = _run_cli("start", REPO, "Plan it", "--unit", "api-guards")
            self.assertNotEqual(code, 0)
            self.assertIn("unit applies only to direct Build workstreams", out)
            code, out = _run_cli("list")
            self.assertEqual(code, 0, out)
            self.assertIn("max_retries=4", out)
            code, out = _run_cli("update", REPO, "--max-retries", "2")
            self.assertEqual(code, 0, out)
            self.assertIn("Max retries: 2", out)


def _call_tool(tools: dict[str, dict[str, Any]], name: str, **args: Any) -> dict[str, Any]:
    return json.loads(tools[name]["handler"](args))


class TestUnitStampConflicts(unittest.TestCase):
    """A supplied `- Unit:` line must never make a generated card parse as another Unit or as unstamped."""

    CONFLICTS = ("- Unit: `other`\n", "- Unit: `BAD!`\n", "- Unit: other\n", "x\n- Unit: `auth`\n- Unit: `other`\n")

    def test_spawn_implement_tool_rejects_conflicting_body_stamps_before_any_card(self):
        from factonio.config.config import get_root_hermes_home_path

        tools = _tools()
        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=2)
            for body in self.CONFLICTS:
                with self.subTest(body=body):
                    out = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="A", body=body,
                                     unit="auth")
                    self.assertIs(out.get("ok"), False, out)
            # Omitting `unit` cannot smuggle a valid stamp past the Retry guard either.
            out = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="A",
                             body="- Unit: `other`\n")
            self.assertIs(out.get("ok"), False, out)
            self.assertEqual(_tasks(), {})
            self.assertEqual(_rows("spawn_build"), [])
            self.assertFalse((get_root_hermes_home_path() / "plugin-data" / "factonio" / "runs" / WS).exists())

    def test_valid_cards_parse_back_and_enforce_max_retries(self):
        from factonio.verification.panel import parse_unit_slug

        tools = _tools()
        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=2)
            ids = []
            for i in range(3):  # the initial Build plus max_retries=2 repeat Builds
                out = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title=f"A{i}",
                                 body="- Unit: `auth`\nDo A", unit="auth")
                self.assertIs(out.get("ok"), True, out)
                ids.append(out["task_id"])
            self.assertEqual({parse_unit_slug(_tasks()[t]["body"]) for t in ids}, {"auth"})
            for body in ("Do A", "- Unit: `other`\n"):
                out = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="A4", body=body,
                                 unit="auth")
                self.assertIs(out.get("ok"), False, out)
            self.assertEqual(set(_tasks()), set(ids))

    def test_start_and_verify_reject_conflicting_supplied_stamps(self):
        from factonio.orchestrator import spawn_verification_pair, start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for text in self.CONFLICTS:
                with self.subTest(text=text):
                    with self.assertRaisesRegex(ValueError, "`- Unit:` stamp"):
                        start_workstream(REPO, "Fix it\n" + text, mode="quick", unit="auth")
                    with self.assertRaisesRegex(ValueError, "`- Unit:` stamp"):
                        spawn_verification_pair(REPO, WS, 5, run_hint=text, unit="auth")
            with self.assertRaisesRegex(ValueError, "`- Unit:` stamp"):
                start_workstream(REPO, "Fix it\n- Unit: `other`\n", mode="quick")
            self.assertEqual(_tasks(), {})
            self.assertEqual(_rows("start_workstream") + _rows("spawn_verify"), [])

    def test_generated_body_conflict_fails_before_card_or_branch(self):
        from factonio import orchestrator

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with mock.patch.object(orchestrator, "_format_impl_verification_contract",
                                   return_value="- Unit: `other`\n"), \
                    mock.patch("factonio.repos.seed_stacked_branch") as seed:
                with self.assertRaisesRegex(ValueError, "Generated Build card body"):
                    orchestrator.spawn_build_card(REPO, WS, "A", "Do A", unit="auth", base_branch="feat/b")
                seed.assert_not_called()
            with mock.patch.object(orchestrator, "_format_harness_section", return_value="- Unit: `other`\n"):
                with self.assertRaisesRegex(ValueError, "Generated Verification card body"):
                    orchestrator.spawn_verification_pair(REPO, WS, 5, unit="auth")
                with self.assertRaisesRegex(ValueError, "Generated Verification card body"):
                    orchestrator.spawn_verification_pair(REPO, WS, 5, unit="auth", rigor="high",
                                                         panel_models=TWO_VENDORS)
            self.assertEqual(_tasks(), {})


class TestSpawnSerialization(unittest.TestCase):
    def test_concurrent_retries_cannot_exceed_budget(self):
        import threading
        import time

        from factonio import orchestrator

        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=1)
            initial = orchestrator.spawn_build_card(REPO, WS, "A", "Do A", unit="api-guards")
            barrier = threading.Barrier(2, timeout=10)
            real_get_repo, real_snapshot = orchestrator.get_repo, orchestrator._closure_snapshot

            def get_repo(spec: str) -> Any:
                barrier.wait()  # both callers enter the spawn together
                return real_get_repo(spec)

            def slow_snapshot(*a: Any, **kw: Any) -> Any:
                snap = real_snapshot(*a, **kw)
                time.sleep(0.3)  # without serialization both callers would read the same budget here
                return snap

            outcomes: list[Any] = []

            def spawn(i: int) -> None:
                try:
                    outcomes.append(orchestrator.spawn_build_card(REPO, WS, f"Retry {i}", "Retry A",
                                                                           unit="api-guards"))
                except ValueError as exc:
                    outcomes.append(exc)

            with mock.patch.object(orchestrator, "get_repo", get_repo), \
                    mock.patch.object(orchestrator, "_closure_snapshot", slow_snapshot):
                threads = [threading.Thread(target=spawn, args=(i,)) for i in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(30)
            ok = [o for o in outcomes if isinstance(o, dict)]
            errors = [o for o in outcomes if isinstance(o, ValueError)]
            self.assertEqual((len(ok), len(errors)), (1, 1), outcomes)
            self.assertIn("Retry budget exhausted", str(errors[0]))
            self.assertEqual(set(_tasks()), {initial["task_id"], ok[0]["task_id"]})
            for row in _rows("spawn_build"):
                self.assertNotIn("retry_decision_id", row["evidence"])

    def test_spawn_lock_excludes_other_processes(self):
        import subprocess

        from factonio.config.config import kanban_spawn_lock

        probe = ("import fcntl, os, sys\n"
                 "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                 "try:\n    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\nexcept BlockingIOError:\n    sys.exit(3)\n"
                 "sys.exit(0)\n")
        with isolated_hermes_home():
            lock_file = str(_board()) + ".factonio-spawn.lock"
            with kanban_spawn_lock(_board()):
                held = subprocess.run([sys.executable, "-c", probe, lock_file], check=False).returncode
            self.assertEqual(held, 3)
            self.assertEqual(subprocess.run([sys.executable, "-c", probe, lock_file], check=False).returncode, 0)
            self.assertFalse(_board().exists())  # the lock never creates kanban.db

    def test_idempotent_replay_after_budget_exhausted(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=1)
            spawn_build_card(REPO, WS, "A", "Do A", unit="api-guards")
            retry = spawn_build_card(REPO, WS, "A again", "Retry A", unit="api-guards", idempotency_key="k1")
            with mock.patch("factonio.repos.seed_stacked_branch") as seed:
                replay = spawn_build_card(REPO, WS, "A again", "Retry A", unit="api-guards",
                                                   idempotency_key="k1", base_branch="feat/base")
                seed.assert_not_called()
            self.assertEqual(replay["task_id"], retry["task_id"])
            self.assertEqual(len(_tasks()), 2)
            with self.assertRaisesRegex(ValueError, "Retry budget exhausted"):
                spawn_build_card(REPO, WS, "A again", "Retry A", unit="api-guards", idempotency_key="k2")
            self.assertEqual(len(_tasks()), 2)

    def test_design_idempotent_replay_on_closed_workstream(self):
        from factonio.orchestrator import spawn_design_card

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            first = spawn_design_card(REPO, WS, title="Design", idempotency_key="d1")
            with contextlib.closing(sqlite3.connect(_board())) as conn, conn:
                conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (first["task_id"],))
            _closed_delivery_ws()
            self.assertEqual(spawn_design_card(REPO, WS, title="Design", idempotency_key="d1")["task_id"],
                             first["task_id"])
            with self.assertRaisesRegex(ValueError, "is closed"):
                spawn_design_card(REPO, WS, title="Design", idempotency_key="d2")
            self.assertEqual(set(_tasks()), {first["task_id"], "t_plan", "t_done"})


class TestWorkstreamSlugAndShellQuoting(unittest.TestCase):
    def test_every_entrypoint_rejects_a_workstream_that_is_not_one_path_component(self):
        from factonio.arena.arena import spawn_arena
        from factonio.orchestrator import spawn_design_card, spawn_build_card, spawn_verification_pair
        from factonio.orchestrator.mechanical_verify import run_mechanical_verify  # the real gate (this module stubs it)

        calls = {
            "design": lambda t: spawn_design_card(REPO, t),
            "build": lambda t: spawn_build_card(REPO, t, "Unit", "Body"),
            "verify": lambda t: spawn_verification_pair(REPO, t, 5, head_sha=SHA),
            "mechanical verify": lambda t: run_mechanical_verify(REPO, t, 5, head_sha=SHA),
            "arena": lambda t: spawn_arena(REPO, t, "Build it", candidate_models=TWO_VENDORS),
        }
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for name, call in calls.items():
                for bad in ("foo/bar", "../x", "a\nb", " ws", "holdout-x", *(() if name == "arena" else ("",))):
                    with self.subTest(name=name, workstream=bad), self.assertRaisesRegex(ValueError, "workstream"):
                        call(bad)
            self.assertEqual(_tasks(), {})
            self.assertFalse((home / "plugin-data" / "factonio" / "runs" / "foo-bar").exists())

    def test_stacked_build_shell_snippets_quote_the_target_base(self):
        from factonio.orchestrator.build import stack_sections

        _, plain = stack_sections(full_repo=REPO, target_base="release/0.4.x", default_branch="main",
                                  stack_parent_pr=7, publish_policy="auto")
        self.assertIn("`git fetch origin release/0.4.x`", plain)
        hostile = "feat;touch $HOME/pwned"
        _, odd = stack_sections(full_repo=REPO, target_base=hostile, default_branch="main",
                                stack_parent_pr=None, publish_policy="auto")
        for snippet in (f"git fetch origin '{hostile}'", f"'origin/{hostile}...HEAD'",
                        f"gh pr create --base '{hostile}'"):
            self.assertIn(snippet, odd)


class TestToolNullFlags(unittest.TestCase):
    def test_explicit_null_boolean_flags_fail_closed(self):
        tools = _tools()
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            out = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="A", body="Do",
                             allow_closed_workstream=None)
            self.assertIs(out.get("ok"), False, out)
            self.assertIn("allow_closed_workstream must be a boolean", out.get("error", ""))
            out = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="A", body="Do",
                             allow_retry_overflow=None)
            self.assertIs(out.get("ok"), False, out)
            self.assertIn("the owner records a Retry-limit decision", out.get("error", ""))
            out = _call_tool(tools, "factonio_spawn_design", repo=REPO, workstream=WS, allow_closed_workstream=None)
            self.assertIs(out.get("ok"), False, out)
            self.assertEqual(_tasks(), {})
            ok = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="A", body="Do")
            self.assertIs(ok.get("ok"), True, ok)  # an omitted flag keeps its False default


class TestJourneyContractPropagation(unittest.TestCase):
    """Unit 6 (`journey-phase-workflow`): Define, Build and both Verify Card bodies list the journey contracts in
    force with the no-weakening line; journey-free repositories render exactly as before."""

    CEILING = {"value": 1200.25, "owner": "Owner Name", "reason": "private reason", "review_by": "2027-01-31"}

    def _hooks(self, **overrides: Any) -> list[dict[str, Any]]:
        from tests.test_journey_contracts import hook, journey, report

        warm = journey(id="app.warm", cache="warm", statistic="p95", target=800.5, target_comparison=None,
                       samples={"min": 20, "warmup": 0, "max_failures": 0, "timeout_ms": 5000}, ceiling=self.CEILING)
        return [{"name": "lint", "kind": "static_check", "command": "true", "optional": False},
                hook(report=report(journey(**overrides), warm))]

    def test_lines_render_contract_fields_and_never_owner_text(self):
        from factonio.orchestrator.contracts import (JOURNEY_BLIND_LINE, JOURNEY_NO_WEAKENING_LINE,
                                                     contract_journey_lines)

        lines = contract_journey_lines(self._hooks(), forbid_holdout=False)
        self.assertEqual(contract_journey_lines(self._hooks()), [*lines[:-1], JOURNEY_BLIND_LINE])
        self.assertEqual(lines, [
            "- Journey `app.cold-open` (hook `journeys`): trigger `user opens the sidebar`; ends at signal "
            "`sidebar.rows`; `max` < 2000 ms (proxy, first_useful_result, cold); no ceiling",
            "- Journey `app.warm` (hook `journeys`): trigger `user opens the sidebar`; ends at signal `sidebar.rows`; "
            "`p95` <= 800.5 ms (proxy, first_useful_result, warm); ceiling 1200.25 ms until 2027-01-31",
            JOURNEY_NO_WEAKENING_LINE])
        self.assertNotIn("Owner Name", "".join(lines))
        self.assertNotIn("private reason", "".join(lines))
        for phrase in ("never edit, remove or move a journey", "`needs_input`", "harness journeys . --json"):
            self.assertIn(phrase, JOURNEY_NO_WEAKENING_LINE)

    def test_legacy_invalid_and_unsafe_contracts_fail_closed(self):
        from factonio.orchestrator.contracts import contract_journey_lines

        legacy = [{"name": "lint", "kind": "static_check", "command": "true"}, "junk", {"report": "x"},
                  {"name": "junit", "kind": "custom", "report": {"parser": "junit", "path": "r.xml"}}]
        self.assertEqual(contract_journey_lines(legacy), [])
        self.assertEqual(contract_journey_lines([]), [])
        invalid = self._hooks(statistic="p99")  # p99 needs samples.min >= 100: never rendered as if valid
        self.assertEqual(contract_journey_lines(invalid, forbid_holdout=False)[0], (
            "- Journey hook `journeys`: invalid contract (`hermes factonio harness check . --json` lists the errors); "
            "never relax it to pass."))
        self.assertEqual(contract_journey_lines(invalid)[0], (
            "- Journey hook `journeys`: invalid contract (ask the owner (`needs_input`)); never relax it to pass."))
        self.assertNotIn("app.warm", "".join(contract_journey_lines(invalid)))
        hidden = self._hooks(trigger="replays holdout/s1.md")
        strict, relaxed = contract_journey_lines(hidden), contract_journey_lines(hidden, forbid_holdout=False)
        self.assertIn("- Journey `app.cold-open` (hook `journeys`): trigger (withheld);", strict[0])
        self.assertIn("trigger `replays holdout/s1.md`", relaxed[0])
        self.assertIn("trigger (withheld)", contract_journey_lines(self._hooks(trigger="a `b` c"))[0])
        unnamed = self._hooks()
        unnamed[1]["name"] = "holdout-perf"
        ticked = self._hooks()
        ticked[1]["name"] = "a`b"
        self.assertEqual(contract_journey_lines(ticked, forbid_holdout=False)[0], (
            "- 2 journey contract(s) withheld from this card (unsafe text): list them with `hermes factonio harness "
            "journeys . --json`."))
        self.assertTrue(contract_journey_lines(unnamed)[0].startswith(
            "- 2 journey contract(s) withheld from this card: never look them up"))

    def test_blind_cards_never_point_at_an_unfiltered_lookup(self):
        """Withholding is not undone by a footer, the invalid-contract fallback or the evidence pointer: blind
        lines never direct a lookup that prints the withheld contract (synthetic restricted strings only)."""
        from factonio.orchestrator.contracts import (JOURNEY_BLIND_LINE, JOURNEY_RULE, JOURNEY_WITHHELD_BLIND_LINE,
                                                     contract_journey_lines)

        unnamed = self._hooks()
        unnamed[1]["name"] = "holdout-perf"
        cases = {"withheld_id": (self._hooks(id="holdout.s1"), 1), "withheld_signal": (
            self._hooks(end_boundary={"description": "row rendered", "signal": "holdout.rows"}), 1), "withheld_hook": (unnamed, 2),
            "invalid": (self._hooks(statistic="p99", trigger="replays holdout/s1.md"), 0)}
        for case, (hooks, count) in cases.items():
            with self.subTest(case=case):
                lines = contract_journey_lines(hooks)
                text = "\n".join(lines)
                self.assertEqual(lines[-1], JOURNEY_RULE)
                for leak in ("holdout", "List them with", "--evidence <file>", "harness check . --json"):
                    self.assertNotIn(leak, text.replace(JOURNEY_WITHHELD_BLIND_LINE.format(count=count), ""))
                self.assertEqual(JOURNEY_WITHHELD_BLIND_LINE.format(count=count) in lines, bool(count))
        safe = contract_journey_lines(self._hooks(trigger="replays holdout/s1.md"))
        self.assertEqual(safe[-1], JOURNEY_BLIND_LINE)  # only the trigger is withheld; evidence never prints it
        self.assertNotIn("List them with", "\n".join(safe))
        for phrase in ("never look them up", "`--evidence`", "`.factonio/harness.json`", "(`needs_input`)"):
            self.assertIn(phrase, JOURNEY_WITHHELD_BLIND_LINE)
        for ref in ("build/references/workflow-reference.md", "define/references/spec-and-modes-reference.md"):
            text = (PLUGIN_ROOT / "skills" / ref).read_text(encoding="utf-8")
            self.assertIn("withholds", text.split("--evidence <file> --json`", 1)[1].split("\n", 1)[0], ref)

    def _harness(self, home: Path, hooks: list[dict[str, Any]]) -> None:
        from factonio.harness import bootstrap_verify_harness

        res = bootstrap_verify_harness(str(_register(home)), hooks=hooks)
        self.assertTrue(res["written"], res)

    def _bodies(self) -> dict[str, str]:
        from factonio.orchestrator import spawn_build_card, spawn_verification_pair, start_workstream

        ids = {"define": start_workstream(REPO, "Plan it")["task_id"],
               "build": spawn_build_card(REPO, WS, "Unit A", "Do A")["task_id"]}
        pair = spawn_verification_pair(REPO, WS, 5)
        ids.update(code=pair["verify_code_task_id"], behavior=pair["verify_behavior_task_id"])
        return {phase: _tasks()[tid]["body"] for phase, tid in ids.items()}

    def test_every_phase_card_inherits_the_contracts(self):
        with isolated_hermes_home(stores=True) as home:
            self._harness(home, self._hooks())
            bodies = self._bodies()
        for phase, body in bodies.items():
            with self.subTest(phase=phase):
                self.assertIn("- Journey `app.cold-open` (hook `journeys`)", body)
                self.assertIn("`p95` <= 800.5 ms (proxy, first_useful_result, warm); ceiling 1200.25 ms", body)
                self.assertEqual(body.count("- Journey contracts are the owner's yardstick"), 1)
        for phase in ("define", "code"):
            self.assertIn("## Journey Contracts in Force\n- Journey `app.cold-open`", bodies[phase])
        self.assertLess(bodies["build"].index("## Repo Verification Contract"), bodies["build"].index("- Journey"))
        self.assertLess(bodies["behavior"].index("## Repo Verification Harness"),
                        bodies["behavior"].index("- Journey"))

    def test_journey_free_harness_cards_carry_no_journey_text(self):
        with isolated_hermes_home(stores=True) as home:
            self._harness(home, self._hooks()[:1])
            bodies = self._bodies()
        for phase, body in bodies.items():
            with self.subTest(phase=phase):
                self.assertNotIn("Journey", body)
        self.assertIn("## Repo Verification Contract", bodies["build"])

    def test_holdout_text_never_reaches_holdout_blind_cards(self):
        with isolated_hermes_home(stores=True) as home:
            self._harness(home, self._hooks(trigger="replays holdout/s1.md"))
            bodies = self._bodies()
        for phase in ("define", "build", "code"):
            self.assertIn("trigger (withheld)", bodies[phase])
        self.assertIn("trigger `replays holdout/s1.md`", bodies["behavior"])
        self.assertIn("## Repo Verification Contract", bodies["build"])

    def test_withheld_contracts_are_not_looked_up_by_blind_cards(self):
        with isolated_hermes_home(stores=True) as home:
            self._harness(home, self._hooks(id="holdout.s1"))
            bodies = self._bodies()
        for phase in ("define", "build", "code"):
            with self.subTest(phase=phase):
                self.assertIn("- 1 journey contract(s) withheld from this card: never look them up", bodies[phase])
                for leak in ("holdout.s1", "List them with", "journeys . --evidence"):
                    self.assertNotIn(leak, bodies[phase])
        self.assertIn("- Journey `holdout.s1`", bodies["behavior"])
        self.assertIn("List them with `hermes factonio harness journeys . --json`", bodies["behavior"])


class TestBehaviorJourneyFidelityReview(unittest.TestCase):
    """Unit 6: the Behavior Check workflow itself (not Code Check) judges journey fidelity code-blind."""

    SKILL_DIR = PLUGIN_ROOT / "skills" / "verify-behavior"

    def test_reference_requires_all_three_fidelity_checks_with_rerun(self):
        ref = (self.SKILL_DIR / "references" / "harness-and-verdict-reference.md").read_text(encoding="utf-8")
        journey = ref.split("### Journey contracts (`journey_perf`)", 1)[1].split("\n## ", 1)[0]
        review = journey.split("**Independent fidelity review", 1)[1]
        for check in ("| Real user outcome |", "| Proxy vs end-to-end honesty |", "| Realistic workload |"):
            self.assertGreater(len(review.split(check, 1)[1].split("\n", 1)[0].strip(" |")), 40, check)
        for needle in ("harness journeys . --evidence <file> --json", "never trust a number the probe prints",
                       "your own drive of the public entrypoint", "never the probe source or the diff",
                       "never repeat them", "`journey-fidelity-unverified: <journey id>", "`disclosed_limits`",
                       "in `summary`", "A fidelity failure is `reject`", "its `journey_results` are the hook's result",
                       "never re-run the hook command as declared"):
            self.assertIn(needle, journey)
        for needle in ("spinner", "simulated provider", "`proxy_of`", "cold", "concurrent"):
            self.assertIn(needle, review)

    def test_skill_step_points_to_fidelity_review(self):
        skill = (self.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        step = skill.split("- **Journey contracts:**", 1)[1].split("\n", 1)[0]
        for needle in ("re-run each journey `probe`", "never trust a probe's statistic",
                       "Judge fidelity (reference): real outcome, honest proxy, realistic workload."):
            self.assertIn(needle, step)


if __name__ == "__main__":
    unittest.main()
