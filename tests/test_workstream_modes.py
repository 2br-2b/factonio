"""Clean-room tests for workstream modes (refactor, perf, investigate) and `hermes factonio start`."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


class _FakeCtx:
    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any) -> None:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}


def _register(home: Path, spec: str = "acme/sample") -> dict:
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    (local / ".git").mkdir(parents=True, exist_ok=True)
    return add_repo(spec, local_path=str(local), clone=False, inspect_remote=False)


def _task(task_id: str) -> Any:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        task = kb.get_task(conn, task_id)
    assert task is not None
    return task


def _task_count() -> int:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        return len(kb.list_tasks(conn))


class TestWorkstreamModeConstants(unittest.TestCase):
    def test_modes_and_benchmark_checklist(self):
        from factonio.orchestrator import (
            BENCHMARK_MEASUREMENT_MANTRAS,
            BENCHMARK_PRE_OPT_QUESTIONS,
            WORKSTREAM_MODES,
        )

        self.assertEqual(WORKSTREAM_MODES, ("feature", "bug", "quick", "refactor", "perf", "investigate"))
        for items in (BENCHMARK_PRE_OPT_QUESTIONS, BENCHMARK_MEASUREMENT_MANTRAS):
            self.assertIsInstance(items, tuple)
            self.assertEqual(len(items), 7)
            self.assertEqual(len(set(items)), 7)
            self.assertTrue(all(isinstance(i, str) and i.strip() for i in items))

    def test_investigation_report_path(self):
        from factonio.orchestrator import investigation_report_path, run_data_dir

        with isolated_hermes_home() as home:
            path = investigation_report_path("acme-sample-i3")
            self.assertEqual(path, run_data_dir("acme-sample-i3") / "investigation.md")
            self.assertTrue(path.is_relative_to(home))
            self.assertFalse(path.exists())


class TestStartWorkstreamModes(unittest.TestCase):
    def test_existing_modes_unchanged_with_additive_keys(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            feat = start_workstream("acme/sample", "Add caching", mode="feature", issue_number=1)
            bug = start_workstream("acme/sample", "Crash on empty body", mode="bug", issue_number=2)
            quick = start_workstream("acme/sample", "Fix typo", mode="quick", issue_number=3)

            for res, kind, phase in ((feat, "feature", "define"), (bug, "bug", "define"), (quick, "quick", "build")):
                self.assertTrue(res["ok"])
                self.assertEqual(res["mode"], kind)
                self.assertEqual(res["phase"], phase)
                self.assertFalse(res["read_only"])
                self.assertIsNone(res["report_path"])
            feat_task = _task(feat["task_id"])
            self.assertEqual(feat_task.title, "[define] Add caching")
            self.assertIn("## Factonio Define Card (feature definition)", feat_task.body)
            self.assertNotRegex(feat_task.body, r"(?m)^## .*Contract")
            bug_task = _task(bug["task_id"])
            self.assertIn("## Factonio Define Card (bug diagnosis)", bug_task.body)
            quick_task = _task(quick["task_id"])
            self.assertEqual(quick_task.title, "[build] Fix typo")
            self.assertEqual(quick_task.skills, ["factonio:build"])

    def test_unknown_mode_rejected_before_any_card(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            for mode in ("chore", "", None, False):
                with self.subTest(mode=mode), self.assertRaises(ValueError) as ctx:
                    start_workstream("acme/sample", "Do it", mode=mode)  # type: ignore[arg-type]  # fail-closed probe
                self.assertIn("investigate", str(ctx.exception))
            self.assertEqual(_task_count(), 0)

    def test_mode_is_canonicalized(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            res = start_workstream("acme/sample", "Speed up parse", mode="  PERF ", issue_number=4)
            self.assertEqual(res["mode"], "perf")

    def test_refactor_embeds_behavior_preservation_pins(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            res = start_workstream("acme/sample", "Split repos.py into modules", mode="refactor", issue_number=7)
            self.assertEqual((res["mode"], res["phase"], res["read_only"], res["report_path"]),
                             ("refactor", "define", False, None))
            task = _task(res["task_id"])
            self.assertEqual(task.title, "[define] Split repos.py into modules")
            self.assertEqual(task.skills, ["factonio:define"])
            body = task.body
            self.assertIn("- Mode: `refactor`", body)
            self.assertIn("## Refactor Contract (behavior preservation)", body)
            self.assertIn("characterization tests", body)
            self.assertIn("BEFORE any internal edit", body)
            self.assertIn("zero unintended behavioral drift", body)
            self.assertIn(res["spec_path"], body)

    def test_perf_embeds_seven_questions_and_seven_mantras(self):
        from factonio.orchestrator import (
            BENCHMARK_MEASUREMENT_MANTRAS,
            BENCHMARK_PRE_OPT_QUESTIONS,
            start_workstream,
        )

        with isolated_hermes_home() as home:
            _register(home)
            res = start_workstream("acme/sample", "Cut p95 of /v1/events", mode="perf", issue_number=8)
            self.assertEqual(res["mode"], "perf")
            self.assertEqual(res["phase"], "define")
            body = _task(res["task_id"]).body
            self.assertIn("## Performance Contract (benchmark-checklist)", body)
            self.assertIn("### 7 Pre-Optimization Questions", body)
            self.assertIn("### 7 Measurement Mantras", body)
            for i, q in enumerate(BENCHMARK_PRE_OPT_QUESTIONS, 1):
                self.assertIn(f"{i}. {q}", body)
            for i, m in enumerate(BENCHMARK_MEASUREMENT_MANTRAS, 1):
                self.assertIn(f"{i}. {m}", body)
            self.assertLess(body.index("### 7 Pre-Optimization Questions"), body.index("### 7 Measurement Mantras"))

    def test_refactor_and_perf_skip_define_carry_contract_on_implement_card(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            ref = start_workstream("acme/sample", "Rename helper", mode="refactor", skip_define=True, issue_number=10)
            perf = start_workstream("acme/sample", "Cache regex", mode="perf", skip_define=True, issue_number=11)
            self.assertEqual((ref["phase"], perf["phase"]), ("build", "build"))
            ref_task, perf_task = _task(ref["task_id"]), _task(perf["task_id"])
            self.assertTrue(ref_task.title.startswith("[build] "))
            self.assertIn("## Refactor Contract (behavior preservation)", ref_task.body)
            self.assertIn("## Performance Contract (benchmark-checklist)", perf_task.body)

    def test_investigate_is_read_only_define_card(self):
        from factonio.metrics import classify_phase
        from factonio.orchestrator import investigation_report_path, start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            res = start_workstream(
                "acme/sample", "Why do webhooks double-fire?\nSeen in prod.", mode="investigate", issue_number=12,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "investigate")
            self.assertEqual(res["phase"], "define")
            self.assertEqual(res["skill"], "factonio:define")
            self.assertTrue(res["read_only"])
            self.assertEqual(res["report_path"], str(investigation_report_path(res["workstream"])))
            self.assertTrue(res["report_path"].endswith("investigation.md"))
            self.assertEqual(res["completion_contract"], "local-only")

            task = _task(res["task_id"])
            self.assertEqual(task.title, "[define] [investigate] Why do webhooks double-fire?")
            self.assertEqual(classify_phase({"title": task.title, "skills": json.dumps(task.skills)}), "define")
            self.assertEqual(classify_phase({"title": task.title}), "define")
            body = task.body
            self.assertIn("read-only investigation", body)
            self.assertIn("## Investigation Contract (read-only)", body)
            self.assertIn(res["report_path"], body)
            self.assertIn("do NOT commit, push, create branches, or open pull requests", body)
            self.assertIn("Speculative fixes are forbidden", body)
            self.assertNotIn(res["holdout_dir"], body)
            self.assertNotIn("Task DAG", body.split("## Investigation Contract", 1)[0])

    def test_investigate_rejects_skip_define_without_creating_cards(self):
        from factonio import trail
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            with self.assertRaises(ValueError) as ctx:
                start_workstream("acme/sample", "Look into it", mode="investigate", skip_define=True)
            self.assertIn("skip_define", str(ctx.exception))
            self.assertEqual(_task_count(), 0)
            self.assertEqual(trail.query_decisions(repo="acme-sample"), [])

    def test_investigate_trail_records_read_only(self):
        from factonio import trail
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home() as home:
            _register(home)
            res = start_workstream("acme/sample", "Root-cause flaky CI", mode="investigate", issue_number=13)
            rows = trail.query_decisions(workstream=res["workstream"])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["decision"], "start_workstream")
            self.assertEqual(rows[0]["phase"], "define")
            self.assertEqual(rows[0]["evidence"]["mode"], "investigate")
            self.assertTrue(rows[0]["evidence"]["read_only"])


class TestStartToolSchema(unittest.TestCase):
    def _tools(self) -> dict[str, Any]:
        from factonio.entrypoints.agent_tools import register_tools

        ctx = _FakeCtx()
        register_tools(ctx)
        return ctx.tools

    def test_mode_enum_matches_workstream_modes(self):
        from factonio.orchestrator import WORKSTREAM_MODES

        with isolated_hermes_home():
            schema = self._tools()["factonio_start"]["schema"]
        mode = schema["parameters"]["properties"]["mode"]
        self.assertEqual(mode["enum"], list(WORKSTREAM_MODES))
        self.assertEqual(mode["default"], "feature")
        self.assertNotIn("kind", schema["parameters"]["properties"])

    def test_tool_starts_investigate_and_reports_errors(self):
        with isolated_hermes_home() as home:
            _register(home)
            handler = self._tools()["factonio_start"]["handler"]
            ok = json.loads(handler({"repo": "acme/sample", "request": "Trace leak", "mode": "investigate",
                                     "issue_number": 21}))
            self.assertTrue(ok["ok"])
            self.assertTrue(ok["read_only"])
            self.assertTrue(ok["report_path"].endswith("investigation.md"))
            err = json.loads(handler({"repo": "acme/sample", "request": "x", "mode": "investigate",
                                      "skip_define": True}))
            self.assertFalse(err["ok"])
            self.assertIn("skip_define", err["error"])
            bad = json.loads(handler({"repo": "acme/sample", "request": "x", "mode": "nope"}))
            self.assertFalse(bad["ok"])

    def test_tool_rejects_explicit_invalid_mode_without_side_effects(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            _register(home)
            handler = self._tools()["factonio_start"]["handler"]
            for mode in (False, None, 0, "", "   ", ["feature"], {"mode": "feature"}, True):
                with self.subTest(mode=mode):
                    res = json.loads(handler({"repo": "acme/sample", "request": "Fix it", "issue_number": 3,
                                              "mode": mode}))
                    self.assertFalse(res["ok"])
                    self.assertIn("mode must be one of", res["error"])
            self.assertEqual(_task_count(), 0)
            self.assertEqual(trail.query_decisions(repo="acme-sample"), [])
            ok = json.loads(handler({"repo": "acme/sample", "request": "Fix it", "issue_number": 3}))
            self.assertTrue(ok["ok"])
            self.assertEqual(ok["mode"], "feature")

    def test_tool_rejects_legacy_kind_without_side_effects(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            _register(home)
            handler = self._tools()["factonio_start"]["handler"]
            for args in ({"kind": "bug"}, {"kind": "bug", "mode": "bug"}, {"kind": None}):
                with self.subTest(args=args):
                    res = json.loads(handler({"repo": "acme/sample", "request": "Fix it", "issue_number": 3, **args}))
                    self.assertEqual(res, {"ok": False, "error": "kind is no longer accepted: pass mode."})
            self.assertEqual(_task_count(), 0)
            self.assertEqual(trail.query_decisions(repo="acme-sample"), [])
            self.assertFalse((home / "plugin-data" / "factonio" / "runs" / "acme-sample-i3").exists())


class TestStartCli(unittest.TestCase):
    def _cli(self):
        from factonio.entrypoints.commands import register_cli

        ctx = _FakeCtx()
        register_cli(ctx, PLUGIN_ROOT)
        entry = ctx.cli["factonio"]
        parser = argparse.ArgumentParser(prog="hermes factonio")
        entry["setup_fn"](parser)

        def run(*argv: str) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            code = 0
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    entry["handler_fn"](parser.parse_args(list(argv)))
                except SystemExit as exc:
                    code = int(exc.code or 0)
            return code, out.getvalue(), err.getvalue()

        return run

    def test_start_json_for_every_mode(self):
        from factonio.orchestrator import WORKSTREAM_MODES

        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()
            for n, kind in enumerate(WORKSTREAM_MODES, 1):
                code, out, err = run("start", "acme/sample", f"Request {kind}", "--mode", kind,
                                     "--issue", str(100 + n), "--json")
                self.assertEqual(code, 0, err)
                res = json.loads(out)
                self.assertEqual(res["mode"], kind)
                self.assertEqual(res["workstream"], f"acme-sample-i{100 + n}")
                self.assertEqual(res["read_only"], kind == "investigate")
                self.assertEqual(res["phase"], "build" if kind == "quick" else "define")
            self.assertEqual(_task_count(), len(WORKSTREAM_MODES))

    def test_start_flags_title_skip_define_and_escape(self):
        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()
            code, out, _ = run("--json", "start", "acme/sample", "Long request text", "--title", "Short",
                               "--mode", "bug", "--skip-define", "--escaped-from", "t_verify1", "--issue", "9")
            self.assertEqual(code, 0)
            res = json.loads(out)
            self.assertEqual(res["phase"], "build")
            self.assertEqual(_task(res["task_id"]).title, "[escape] [build] Short")

    def test_start_text_output(self):
        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()
            code, out, _ = run("start", "acme/sample", "Why slow?", "--mode", "investigate", "--issue", "5")
            self.assertEqual(code, 0)
            self.assertIn("Started investigate workstream acme-sample-i5", out)
            self.assertIn("investigation.md", out)

    def test_start_errors_exit_nonzero(self):
        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()
            code, out, _ = run("start", "acme/sample", "x", "--mode", "investigate", "--skip-define", "--json")
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])
            code, _, err = run("start", "acme/sample", "x", "--mode", "investigate", "--skip-define")
            self.assertEqual(code, 1)
            self.assertIn("skip_define", err)
            code, out, _ = run("start", "acme/missing", "x", "--json")
            self.assertEqual(code, 1)
            self.assertIn("not registered", json.loads(out)["error"])
            code, _, _ = run("start", "acme/sample", "x", "--mode", "chore")
            self.assertEqual(code, 2)
            for legacy in (("--kind", "bug"), ("--kind=quick",), ("--mode", "bug", "--kind", "bug")):
                with self.subTest(argv=legacy):
                    code, _, err = run("start", "acme/sample", "x", *legacy)
                    self.assertEqual(code, 2)
                    self.assertIn("--kind", err)
            self.assertEqual(_task_count(), 0)

    def test_usage_mentions_start(self):
        with isolated_hermes_home():
            code, out, _ = self._cli()()
        self.assertEqual(code, 0)
        self.assertIn("start", out)


class TestModeSkillProse(unittest.TestCase):
    @staticmethod
    def _read(rel: str) -> str:
        return (PLUGIN_ROOT / rel).read_text(encoding="utf-8")

    def test_define_section_1c_order_and_content(self):
        text = self._read("skills/define/SKILL.md")
        heading = "### 1c. Mode-Specific Contracts (refactor, perf, investigate)"
        self.assertIn(heading, text)
        self.assertLess(text.index("### 1b. Architect"), text.index(heading))
        self.assertLess(text.index(heading), text.index("### 2. Write `spec.md`"))
        section = text.split(heading, 1)[1].split("### 2.", 1)[0]
        for needle in ("`refactor`", "`perf`", "`investigate`", "7 pre-optimization questions",
                       "7 measurement mantras", "investigation.md", "open pull requests"):
            self.assertIn(needle, section)

    def test_verify_diff_mode_checks_inside_checklist(self):
        text = self._read("skills/verify-code/SKILL.md")
        checklist = text.split("## Review Checklist", 1)[1].split("\n## ", 1)[0]
        self.assertIn("11. **Mode-specific checks", checklist)
        self.assertLess(checklist.index("10. **Gate-Integrity Audit"), checklist.index("11. **Mode-specific checks"))
        mode = checklist.split("11. **Mode-specific checks", 1)[1]
        for needle in ("`refactor`", "zero unintended behavioral drift", "`perf`", "identical inputs", "warmup",
                       "variance", "correctness regression"):
            self.assertIn(needle, mode)

    def test_orchestrator_section_1_lists_modes_without_touching_merge_gate(self):
        text = self._read("skills/orchestrator/SKILL.md")
        section1 = text.split("### 1. Intake and Clarification", 1)[1].split("### 2.", 1)[0]
        for needle in ('mode="refactor"', 'mode="perf"', 'mode="investigate"', "`benchmark-checklist`",
                       "`report_path`", "`skip_define` is rejected", "hermes factonio start"):
            self.assertIn(needle, section1)
        gate = text.split("### 5. Merge Gate", 1)[1].split("## Decision Trail", 1)[0]
        self.assertNotIn("investigate", gate)

    def test_orchestrator_prompt_section_stays_small(self):
        import factonio

        self.assertLess(len(factonio.ORCHESTRATOR_PROMPT_SECTION), 2900)


_CANDIDATE = "- Arena: `ar_abcdef` (role=`candidate`, target=`spec`, slot=`a`, vendor=`v`, model=`m`)"


def _define(task_id: str, meta: Any, *, status: str = "done", body: str = "", runs: int = 1) -> tuple[dict, list]:
    row = {"id": task_id, "title": f"[define] {task_id}", "status": status, "skills": '["factonio:define"]',
           "body": body}
    return row, [{"metadata": {"planned_units": 99}}] * (runs - 1) + [{"metadata": meta}] * (runs > 0)


def _snapshot(*cards: tuple[dict, list]) -> tuple[list, dict]:
    return [row for row, _ in cards], {row["id"]: runs for row, runs in cards}


class TestDefinePlannedUnits(unittest.TestCase):
    """`workstreams[workstream].planned_units`: latest done canonical Define run, fail closed to ``None``."""

    def _planned(self, *cards: tuple[dict, list], mode: Any = "feature") -> Any:
        from factonio.metrics.cards import _define_planned_units

        return _define_planned_units(_snapshot(*cards), mode)

    def test_positive_int_from_latest_run_metadata(self):
        self.assertEqual(self._planned(_define("t_d", {"planned_units": 3}, runs=2)), 3)
        self.assertEqual(self._planned(_define("t_d", json.dumps({"planned_units": 2}))), 2)

    def test_fails_closed_on_invalid_values(self):
        for value in (None, 0, -1, True, False, 2.0, float("nan"), "2", {"n": 2}, [2]):
            with self.subTest(value=value):
                self.assertIsNone(self._planned(_define("t_d", {"planned_units": value})))
        for meta in ({}, "{not json", "[2]", None):
            with self.subTest(meta=meta):
                self.assertIsNone(self._planned(_define("t_d", meta)))
        self.assertIsNone(self._planned(_define("t_d", {"planned_units": 2}, runs=0)))

    def test_investigate_unreadable_and_no_define_return_none(self):
        from factonio.metrics.cards import _define_planned_units

        good = _define("t_d", {"planned_units": 2})
        self.assertIsNone(self._planned(good, mode="investigate"))
        self.assertIsNone(_define_planned_units(None, "feature"))
        build = ({"id": "t_b", "title": "[build] x", "status": "done", "skills": '["factonio:build"]'},
                 [{"metadata": {"planned_units": 4}}])
        self.assertIsNone(self._planned(build))

    def test_newest_completed_canonical_define_wins_without_stale_leak(self):
        old = _define("t_old", {"planned_units": 2})
        self.assertEqual(self._planned(old, _define("t_new", {"planned_units": 5})), 5)
        self.assertIsNone(self._planned(old, _define("t_new", {"planned_units": "5"})))
        for skipped in (_define("t_run", {"planned_units": 7}, status="running"),
                        _define("t_arch", {"planned_units": 7}, status="archived"),
                        _define("t_cand", {"planned_units": 7}, body=_CANDIDATE)):
            with self.subTest(skipped=skipped[0]["id"]):
                self.assertEqual(self._planned(old, skipped), 2)

    def test_get_cards_projects_planned_units_read_only(self):
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio import metrics
        from tests.test_merged_pr_unit_settlement import _client, _load_plugin_api

        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            with connect_closing(db_path=db) as conn:
                for i, (tid, workstream, meta) in enumerate((("t_a", "ws-a", {"planned_units": 3}),
                                                         ("t_b", "ws-b", {"planned_units": True}))):
                    conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at)"
                                 " VALUES (?, ?, 'factonio', 'done', ?, '[\"factonio:define\"]', ?)",
                                 (tid, f"[define] {tid}", workstream, 1000 + i))
                    conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, outcome, metadata)"
                                 " VALUES (?, 'factonio', 'completed', ?, 'completed', ?)",
                                 (tid, 1000 + i, json.dumps(meta)))
                conn.commit()
            before = db.read_bytes()
            first = metrics.thread_cards(db, workstream="ws-a")["workstreams"]["ws-a"]["planned_units"]
            self.assertEqual(first, 3)
            client = _client(_load_plugin_api("factonio_planned_units_api"))
            for workstream, want in (("ws-a", 3), ("ws-b", None), ("ws-missing", None)):
                body = client.get(f"/api/plugins/factonio/cards?workstream={workstream}").json()
                self.assertIs(type(body["workstreams"][workstream]["planned_units"]), type(want), workstream)
                self.assertEqual(body["workstreams"][workstream]["planned_units"], want, workstream)
            self.assertEqual(db.read_bytes(), before)
            self.assertIsNone(metrics.thread_cards(home / "absent.db", workstream="ws-a")["workstreams"]["ws-a"]
                              ["planned_units"])

    @unittest.skipIf(os.geteuid() == 0, "root reads mode-000 files")
    def test_get_cards_fails_closed_on_unreadable_kanban_db(self):
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio import metrics
        from tests.test_merged_pr_unit_settlement import _client, _load_plugin_api

        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            with connect_closing(db_path=db) as conn:
                conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at)"
                             " VALUES ('t_a', '[define] a', 'factonio', 'done', 'ws-a', '[\"factonio:define\"]', 1)")
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, outcome, metadata)"
                             " VALUES ('t_a', 'factonio', 'completed', 1, 'completed', '{\"planned_units\": 3}')")
                conn.commit()
            client = _client(_load_plugin_api("factonio_planned_units_unreadable_api"))
            listing = sorted(p.name for p in home.iterdir())
            db.chmod(0)
            self.addCleanup(lambda: db.exists() and db.chmod(0o600))
            with self.assertRaises(PermissionError):
                db.read_bytes()
            result = metrics.thread_cards(db, workstream="ws-a")
            self.assertEqual((result["cards"], result["workstreams"]["ws-a"]["planned_units"]), ([], None))
            response = client.get("/api/plugins/factonio/cards?workstream=ws-a")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["cards"], [])
            self.assertIsNone(response.json()["workstreams"]["ws-a"]["planned_units"])
            self.assertEqual(sorted(p.name for p in home.iterdir()), listing)


DAG_SPEC = "# Spec\n\n## Goals\n- x\n\n## Task DAG\n1. `unit-a`: the work (depends on: none)\n"


class TestDefineHandoffGate(unittest.TestCase):
    """`kanban_complete` of a Define Card passes the `pre_tool_call` hook only once its declared outputs pass every
    handoff check; the refusal names each failed check and never a scenario path or name."""

    def setUp(self) -> None:
        from unittest import mock

        from factonio.entrypoints import agent_tools
        from factonio.orchestrator import define_guardrails

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home())
        for key in ("HERMES_TENANT", "HERMES_KANBAN_TASK"):
            stack.enter_context(mock.patch.dict(os.environ, {key: ""}))
            os.environ.pop(key)
        stack.enter_context(mock.patch.dict(os.environ, {"HERMES_PROFILE": ""}))
        define_guardrails.clear_define_card_cache()
        self.addCleanup(define_guardrails.clear_define_card_cache)
        self.dg, self.tools = define_guardrails, agent_tools
        self.hook = agent_tools.make_pre_tool_call_hook(None)
        _register(self.home)
        self.clean = {"summary": "spec written", "metadata": {"holdout_count": 1}}

    def _start(self, mode: str, n: int = 1) -> dict:
        from factonio.orchestrator import start_workstream

        return start_workstream("acme/sample", f"Request {mode} {n}", mode=mode, issue_number=100 + n)

    def _complete(self, card_id: str, args: Any = None) -> Any:
        from unittest import mock

        from factonio.foundation.vocabulary import contains_holdout_reference

        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": card_id}):
            out = self.hook(tool_name="kanban_complete", args=self.clean if args is None else args)
        if out is not None:
            self.assertEqual(out["action"], "block")
            self.assertFalse(contains_holdout_reference(out["message"]), out["message"])
        return out

    def _failed(self, out: Any) -> list[str]:
        assert out is not None
        lines = out["message"].splitlines()
        self.assertTrue(lines[0].startswith("BLOCKED: kanban_complete define handoff:"), lines[0])
        self.assertEqual(lines[-1], "Fix each one, then call kanban_complete again.")
        self.assertIn(f"{len(lines) - 2} check(s) failed.", lines[0])
        return [line[2:].split(":", 1)[0] for line in lines[1:-1]]

    @staticmethod
    def _write(res: dict, spec: str = DAG_SPEC, scenarios: tuple[str, ...] = ("s1.md",)) -> None:
        Path(res["spec_path"]).write_text(spec)
        Path(res["acceptance_path"]).write_text("# Acceptance\n")
        for name in scenarios:
            target = Path(res["holdout_dir"]) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("Given ... When ... Then ...\n")

    def test_header_round_trip_for_every_define_mode(self):
        for n, mode in enumerate(("feature", "bug", "refactor", "perf", "investigate")):
            with self.subTest(mode=mode):
                res = self._start(mode, n)
                card = self.dg.load_define_card(res["task_id"])
                assert card is not None
                self.assertEqual((card.card_id, card.mode, card.arena, card.workstream),
                                 (res["task_id"], mode, False, res["workstream"]))
                self.assertEqual(card.workspace, (self.home / "dev" / "sample").resolve())
                self.assertEqual(card.scratch, self.home / "cache" / "scratch" / res["task_id"])
                spec_mode = mode != "investigate"
                self.assertEqual(card.spec_path, Path(res["spec_path"]) if spec_mode else None)
                self.assertEqual(card.acceptance_path, Path(res["acceptance_path"]) if spec_mode else None)
                self.assertEqual(card.scenario_dir, Path(res["holdout_dir"]) if spec_mode else None)
                self.assertEqual(card.report_path, None if spec_mode else Path(res["report_path"]))

    def test_names_each_failed_check_then_the_same_call_passes(self):
        from hermes_cli.plugins import _dispatch_pre_tool_call_hooks
        from unittest import mock

        res = self._start("feature")
        status = _task(res["task_id"]).status
        self.assertEqual(self._failed(self._complete(res["task_id"])),
                         ["spec_missing", "acceptance_missing", "scenarios_missing"])
        holdout = Path(res["holdout_dir"])
        self._write(res, spec=f"# Spec\nSee {holdout}.\n", scenarios=("unit-a/login_flow.md", "check.py"))
        out = self._complete(res["task_id"])
        self.assertEqual(self._failed(out),
                         ["spec_task_dag_missing", "spec_references_hidden_scenarios", "scenarios_not_prose"])
        self.assertIn("- scenarios_not_prose: 1 entry in the hidden scenario directory is not a prose .md file (.py).",
                      out["message"])
        for leak in ("login_flow.md", "unit-a/login_flow.md", "check.py"):
            Path(res["spec_path"]).write_text(DAG_SPEC + f"Mirrors {leak}.\n")
            self.assertEqual(self._failed(self._complete(res["task_id"])),
                             ["spec_references_hidden_scenarios", "scenarios_not_prose"])
        (holdout / "check.py").unlink()
        Path(res["spec_path"]).write_text(DAG_SPEC)
        self.assertEqual(_task(res["task_id"]).status, status)

        def invoke(event: str, **kw: Any) -> list[Any]:
            return [self.hook(**kw)] if event == "pre_tool_call" else []

        with mock.patch("hermes_cli.lifecycle.invoke_hook", side_effect=invoke), \
                mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": res["task_id"]}):
            self.assertIsNone(_dispatch_pre_tool_call_hooks("kanban_complete", self.clean)[0])
            Path(res["acceptance_path"]).write_text("")
            block, _ = _dispatch_pre_tool_call_hooks("kanban_complete", self.clean)
        self.assertIn("- acceptance_missing:", str(block))

    def test_valid_outputs_pass_in_each_spec_mode_and_dag_shapes(self):
        dags = ("## Task DAG\n1. `unit-a`: x\n", "## Task DAG\n- `unit-a` x\n", "## Task DAG\nIntro.\n\n  * `a1`\n")
        for n, mode in enumerate(("feature", "bug", "refactor", "perf")):
            with self.subTest(mode=mode):
                res = self._start(mode, n)
                self._write(res, spec="# S\n" + dags[n % 3], scenarios=("unit-a/s1.md", "unit-a/empty-dir/.keep.md"))
                self.assertIsNone(self._complete(res["task_id"]))
        res = self._start("feature", 9)
        for spec in ("## Task DAG\nNone yet.\n## Other\n1. `unit-a`\n", "### Task DAG\n1. `unit-a`\n",
                     "## Task DAG\n1. unit-a\n", "## Task DAG\n1. `Unit_A`\n", "1. `unit-a`\n"):
            with self.subTest(spec=spec):
                self._write(res, spec=spec)
                self.assertEqual(self._failed(self._complete(res["task_id"])), ["spec_task_dag_missing"])

    def test_scenario_entries_must_be_non_empty_prose_files(self):
        res = self._start("feature")
        self._write(res)
        holdout = Path(res["holdout_dir"])
        (holdout / "notes.txt").write_text("x")
        (holdout / "README").write_text("x")
        (holdout / "evil.holdout-name").write_text("x")
        (holdout / "link.md").symlink_to(holdout / "s1.md")
        out = self._complete(res["task_id"])
        self.assertEqual(self._failed(out), ["scenarios_not_prose"])
        self.assertIn("4 entries in the hidden scenario directory are not a prose .md file "
                      "(.txt, no extension, not a regular file, other extension).", out["message"])
        for extra in ("notes.txt", "README", "evil.holdout-name", "link.md"):
            (holdout / extra).unlink()
        (holdout / "s1.md").write_text("")
        self.assertEqual(self._failed(self._complete(res["task_id"])), ["scenarios_missing"])

    def test_investigate_needs_only_the_report(self):
        res = self._start("investigate")
        out = self._complete(res["task_id"])
        self.assertEqual(self._failed(out), ["report_missing"])
        Path(res["report_path"]).write_text("# Report\n")
        self.assertIsNone(self._complete(res["task_id"]))

    def test_undeclared_outputs_are_refused(self):
        from hermes_cli.kanban_db_connect import connect_closing

        res = self._start("feature")
        self._write(res)
        body = _task(res["task_id"]).body
        variants = (body.replace("- Specification output path:", "- Spec path:"),
                    body.replace(f"`{res['acceptance_path']}`", "`acceptance.md`"),
                    body.replace("- Mode: `feature`", "- Mode: `chore`").replace("- Workstream Mode: `feature`", ""),
                    body.replace(f"- Hidden Holdout directory: `{res['holdout_dir']}`\n",
                                 f"- Hidden Holdout directory: `{res['holdout_dir']}`\n- Hidden Holdout directory: `/x`\n"))
        for variant in variants:
            with self.subTest(variant=variant[:400]):
                self.assertNotEqual(variant, body)
                with connect_closing() as conn:
                    conn.execute("UPDATE tasks SET body = ? WHERE id = ?", (variant, res["task_id"]))
                    conn.commit()
                self.dg.clear_define_card_cache()
                self.assertEqual(self._failed(self._complete(res["task_id"])), ["outputs_undeclared"])

    def test_gate_fails_closed_with_a_barrier_clean_message(self):
        import sqlite3
        from unittest import mock

        res = self._start("feature")
        self._write(res)
        for target, exc in (("read_handoff_state", OSError(f"cannot read {res['holdout_dir']}/s1.md")),
                            ("load_define_card", sqlite3.OperationalError("cannot open kanban.db")),
                            ("define_handoff_failures", RuntimeError("boom"))):
            with self.subTest(target=target), mock.patch.object(self.dg, target, side_effect=exc):
                out = self._complete(res["task_id"])
                assert out is not None
                self.assertTrue(out["message"].startswith("BLOCKED: kanban_complete define handoff gate failed closed:"))
        if os.geteuid() != 0:
            acceptance = Path(res["acceptance_path"])
            acceptance.chmod(0)
            self.addCleanup(acceptance.chmod, 0o600)
            out = self._complete(res["task_id"])
            assert out is not None
            self.assertTrue(out["message"].startswith("BLOCKED: kanban_complete define handoff gate failed closed:"))
            acceptance.chmod(0o600)
            sub = Path(res["holdout_dir"]) / "unit-a"
            sub.mkdir()
            sub.chmod(0)
            self.addCleanup(sub.chmod, 0o700)
            out = self._complete(res["task_id"])
            assert out is not None
            self.assertIn("define handoff gate failed closed: the hidden scenario directory could not be read",
                          out["message"])
            sub.chmod(0o700)
        self.assertIsNone(self._complete(res["task_id"]))

    def test_other_cards_and_sessions_complete_as_today(self):
        from unittest import mock

        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        quick = self._start("quick")
        with connect_closing() as conn:
            arena = kb.create_task(conn, title="[define] arena candidate", skills=["factonio:define"], body=(
                "## Factonio Arena Candidate Card (define)\n- Workstream: `w`\n"
                "- Arena: `ar_abcdef12` (role=`candidate`, target=`define`, slot=`a`, vendor=`openai`, model=`m`)\n"
                "- Candidate spec output path: `/nowhere/spec.md`\n\n## Request\nx\n"))
            other = kb.create_task(conn, title="plain card")
        for card_id in (quick["task_id"], arena, other, "t_missing"):
            with self.subTest(card=card_id):
                self.assertIsNone(self._complete(card_id))
        self.assertIsNone(self.hook(tool_name="kanban_complete", args=self.clean))
        res = self._start("feature")
        with mock.patch.object(self.dg, "load_define_card", side_effect=AssertionError("not fast")), \
                mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": res["task_id"]}):
            for name in ("terminal", "kanban_block", "factonio_change_gate", ""):
                self.assertIsNone(self.hook(tool_name=name, args={}))
        leak = self._complete(res["task_id"], {"summary": "all holdouts passed"})
        assert leak is not None
        self.assertIn("kanban_complete summary mentions", leak["message"])
        self.assertNotIn("define handoff", leak["message"])


if __name__ == "__main__":
    unittest.main()
