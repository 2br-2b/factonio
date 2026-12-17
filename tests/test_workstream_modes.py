"""Clean-room tests for workstream modes (refactor, perf, investigate) and `hermes factonio start`."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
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


def _checkout(path: Path) -> Path:
    """A real git checkout at ``path`` with one committed tracked file, ``README.md``."""
    from tests._harness_fixtures import _commit_all, _git, _write

    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _write(path, "README.md", "# sample\n")
    _commit_all(path, "initial")
    return path


def _register(home: Path, spec: str = "acme/sample") -> dict:
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    if not (local / ".git").exists():
        _checkout(local)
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

        with isolated_hermes_home(stores=True) as home:
            path = investigation_report_path("acme-sample-i3")
            self.assertEqual(path, run_data_dir("acme-sample-i3") / "investigation.md")
            self.assertTrue(path.is_relative_to(home))
            self.assertFalse(path.exists())


class TestStartWorkstreamModes(unittest.TestCase):
    def test_existing_modes_unchanged_with_additive_keys(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for mode in ("chore", "", None, False):
                with self.subTest(mode=mode), self.assertRaises(ValueError) as ctx:
                    start_workstream("acme/sample", "Do it", mode=mode)  # type: ignore[arg-type]  # fail-closed probe
                self.assertIn("investigate", str(ctx.exception))
            self.assertEqual(_task_count(), 0)

    def test_mode_is_canonicalized(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream("acme/sample", "Speed up parse", mode="  PERF ", issue_number=4)
            self.assertEqual(res["mode"], "perf")

    def test_bug_card_probes_in_a_clone_or_worktree_never_a_scratch_copy(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            body = _task(start_workstream("acme/sample", "Crash", mode="bug", issue_number=5)["task_id"]).body
        contract = body[body.index("## Bug Regression Contract"):]
        self.assertIn("`git clone` or `git worktree`", contract)
        ref = (PLUGIN_ROOT / "skills" / "define" / "references" / "spec-and-modes-reference.md").read_text()
        self.assertIn("`git clone` or `git worktree`", ref)
        for text in (body, ref):
            self.assertNotIn("scratch copy", text)

    def test_refactor_embeds_behavior_preservation_pins(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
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

    def test_perf_requires_outcomes_and_keeps_checklist_optional(self):
        from factonio.orchestrator import (
            BENCHMARK_MEASUREMENT_MANTRAS,
            BENCHMARK_PRE_OPT_QUESTIONS,
            start_workstream,
        )

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream("acme/sample", "Cut p95 of /v1/events", mode="perf", issue_number=8)
            self.assertEqual(res["mode"], "perf")
            self.assertEqual(res["phase"], "define")
            body = _task(res["task_id"]).body
            self.assertIn("## Performance Contract (benchmark-checklist)", body)
            contract = body.split("## Performance Contract (benchmark-checklist)\n", 1)[1]
            required, optional = contract.split("### Optional references (not extra deliverables)\n", 1)
            for deliverable in ("user-visible operation", "representative workload", "measured baseline",
                                "owner's target", "correctness constraints",
                                "exact reproducible before/after comparison command"):
                self.assertIn(deliverable, required)
            # The checklist survives only as optional reference text, never as a mandatory recipe.
            for i, q in enumerate(BENCHMARK_PRE_OPT_QUESTIONS, 1):
                self.assertIn(f"{i}. {q}", optional)
                self.assertNotIn(q, required)
            for i, m in enumerate(BENCHMARK_MEASUREMENT_MANTRAS, 1):
                self.assertIn(f"{i}. {m}", optional)
                self.assertNotIn(m, required)
            for recipe in ("every pre-optimization question", "every measurement mantra", "profiler", "Answer every"):
                self.assertNotIn(recipe, required)

    def test_refactor_and_perf_skip_define_carry_contract_on_implement_card(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with self.assertRaises(ValueError) as ctx:
                start_workstream("acme/sample", "Look into it", mode="investigate", skip_define=True)
            self.assertIn("skip_define", str(ctx.exception))
            self.assertEqual(_task_count(), 0)
            self.assertEqual(trail.query_decisions(repo="acme-sample"), [])

    def test_investigate_trail_records_read_only(self):
        from factonio import trail
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True):
            schema = self._tools()["factonio_start"]["schema"]
        mode = schema["parameters"]["properties"]["mode"]
        self.assertEqual(mode["enum"], list(WORKSTREAM_MODES))
        self.assertEqual(mode["default"], "feature")
        self.assertNotIn("kind", schema["parameters"]["properties"])

    def test_tool_starts_investigate_and_reports_errors(self):
        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True) as home:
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
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            run = self._cli()
            code, out, _ = run("--json", "start", "acme/sample", "Long request text", "--title", "Short",
                               "--mode", "bug", "--skip-define", "--escaped-from", "t_verify1", "--issue", "9")
            self.assertEqual(code, 0)
            res = json.loads(out)
            self.assertEqual(res["phase"], "build")
            self.assertEqual(_task(res["task_id"]).title, "[escape] [build] Short")

    def test_start_text_output(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            run = self._cli()
            code, out, _ = run("start", "acme/sample", "Why slow?", "--mode", "investigate", "--issue", "5")
            self.assertEqual(code, 0)
            self.assertIn("Started investigate workstream acme-sample-i5", out)
            self.assertIn("investigation.md", out)

    def test_start_errors_exit_nonzero(self):
        with isolated_hermes_home(stores=True) as home:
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
        with isolated_hermes_home(stores=True):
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
        self.assertLess(text.index("### 1b. Direction"), text.index(heading))
        self.assertLess(text.index(heading), text.index("### 2. Write `spec.md`"))
        section = text.split(heading, 1)[1].split("### 2.", 1)[0]
        for needle in ("`refactor`", "`perf`", "`investigate`", "user-visible operation", "representative workload",
                       "measured baseline", "owner's target", "correctness constraints",
                       "reproducible before/after comparison command", "investigation.md", "open pull requests"):
            self.assertIn(needle, section)
        for ritual in ("7 pre-optimization questions", "measurement mantras", "every Unit follows"):
            self.assertNotIn(ritual, section)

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
        from factonio.metrics.cards import define_planned_units

        return define_planned_units(_snapshot(*cards), mode)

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
        from factonio.metrics.cards import define_planned_units

        good = _define("t_d", {"planned_units": 2})
        self.assertIsNone(self._planned(good, mode="investigate"))
        self.assertIsNone(define_planned_units(None, "feature"))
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

        with isolated_hermes_home(stores=True) as home:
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

        with isolated_hermes_home(stores=True) as home:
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


USE_CASES = "## Goals and acceptance criteria\n### Use cases\n- Starting state: s. Action: a. Expected: e.\n## Non-goals\n"
DAG_SPEC = "# Spec\n\n" + USE_CASES + "\n## Task DAG\n1. `unit-a`: the work (depends on: none)\n"


class TestDefineHandoffGate(unittest.TestCase):
    """`kanban_complete` of a Define Card passes the `pre_tool_call` hook only once its declared outputs pass every
    handoff check; the refusal names each failed check and never a scenario path or name."""

    def setUp(self) -> None:
        from unittest import mock

        from factonio.entrypoints import agent_tools
        from factonio.orchestrator import define_guardrails

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home(stores=True))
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
        Path(res["acceptance_path"]).write_text("# Acceptance\n" + USE_CASES)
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
        self._write(res, spec=f"# Spec\nSee {holdout}.\n{USE_CASES}", scenarios=("unit-a/login_flow.md", "check.py"))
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
                self._write(res, spec="# S\n" + USE_CASES + dags[n % 3], scenarios=("unit-a/s1.md", "unit-a/empty-dir/.keep.md"))
                self.assertIsNone(self._complete(res["task_id"]))
        res = self._start("feature", 9)
        for spec in ("## Task DAG\nNone yet.\n## Other\n1. `unit-a`\n", "### Task DAG\n1. `unit-a`\n",
                     "## Task DAG\n1. unit-a\n", "## Task DAG\n1. `Unit_A`\n", "1. `unit-a`\n"):
            with self.subTest(spec=spec):
                self._write(res, spec=USE_CASES + spec)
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

    def test_only_cards_carrying_the_define_skill_are_gated(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        res = self._start("feature")
        header = _task(res["task_id"]).body
        with connect_closing() as conn:
            title_only = [kb.create_task(conn, title="[define] Reconcile expectations", body=body, tenant="ws-t")
                          for body in ("", header)]
            skilled = kb.create_task(conn, title="[define] Skill no header", skills=["factonio:define"], tenant="ws-t")
        for card_id in title_only:
            with self.subTest(card=card_id):
                card = self.dg.load_define_card(card_id)
                assert card is not None
                self.assertEqual((card.factory, card.arena), (False, False))
                self.assertIsNone(self._complete(card_id))
                leak = self._complete(card_id, {"summary": "all holdouts passed"})
                assert leak is not None
                self.assertIn("kanban_complete summary mentions", leak["message"])
        self.assertTrue(self.dg.load_define_card(skilled).factory)
        self.assertEqual(self._failed(self._complete(skilled)), ["outputs_undeclared"])
        self.assertEqual(self._failed(self._complete(res["task_id"])),
                         ["spec_missing", "acceptance_missing", "scenarios_missing"])

    def test_gate_fails_closed_with_a_barrier_clean_message(self):
        import sqlite3
        from unittest import mock

        res = self._start("feature")
        self._write(res)
        for target, exc, prefix in (
                ("read_handoff_state", OSError(f"cannot read {res['holdout_dir']}/s1.md"), "handoff"),
                ("load_define_card", sqlite3.OperationalError("cannot open kanban.db"), "role_drift guard"),
                ("define_handoff_failures", RuntimeError("boom"), "handoff")):
            with self.subTest(target=target), mock.patch.object(self.dg, target, side_effect=exc):
                out = self._complete(res["task_id"])
                assert out is not None
                prefix = "kanban_complete define handoff gate" if prefix == "handoff" else prefix
                self.assertTrue(out["message"].startswith(f"BLOCKED: {prefix} failed closed:"), out["message"])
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
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": res["task_id"]}):
            for name in ("terminal", "kanban_block", "factonio_change_gate", ""):
                self.assertIsNone(self.hook(tool_name=name, args={}))
        leak = self._complete(res["task_id"], {"summary": "all holdouts passed"})
        assert leak is not None
        self.assertIn("kanban_complete summary mentions", leak["message"])
        self.assertNotIn("define handoff", leak["message"])


class TestInterventionProducer(unittest.TestCase):
    """`factonio_request_intervention` and the `kanban_block` handoff check, through the real plugin manager's
    `pre_tool_call` hook and tool registry in an isolated Hermes home."""

    def setUp(self) -> None:
        from unittest import mock

        from hermes_cli.plugins import PluginManager

        from factonio.orchestrator import define_guardrails

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home(stores=True))
        for key in ("HERMES_TENANT", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
            stack.enter_context(mock.patch.dict(os.environ, {key: ""}))
            os.environ.pop(key)
        stack.enter_context(mock.patch.dict(os.environ, {"HERMES_PROFILE": ""}))
        for clear in (define_guardrails.clear_define_card_cache, define_guardrails.clear_registered_roots_cache):
            clear()
            self.addCleanup(clear)
        (self.home / "plugins").mkdir(parents=True, exist_ok=True)
        os.symlink(str(PLUGIN_ROOT), str(self.home / "plugins" / "factonio"))
        (self.home / "config.yaml").write_text("plugins:\n  enabled:\n    - factonio\n", encoding="utf-8")
        self.mgr = PluginManager()
        self.mgr.discover_and_load(force=True)
        _register(self.home)

    def _card(self, n: int = 1, skills: Any = None) -> tuple[str, int]:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio.orchestrator import start_workstream

        card = start_workstream("acme/sample", f"Ask {n}", mode="feature", issue_number=300 + n)["task_id"]
        with connect_closing() as conn:
            if skills is not None:
                conn.execute("UPDATE tasks SET skills = ? WHERE id = ?", (json.dumps(skills), card))
                conn.commit()
            claimed = kb.claim_task(conn, card)
        assert claimed is not None
        return card, int(claimed.current_run_id)

    def _env(self, card: str, run: Any) -> Any:
        from unittest import mock

        return mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": card, "HERMES_KANBAN_RUN_ID": str(run)})

    def _request(self, card: str, run: Any, **args: Any) -> dict:
        with self._env(card, run):
            return self._dispatch(**args)

    def _dispatch(self, **args: Any) -> dict:
        """One registered `factonio_request_intervention` call under the current process environment."""
        from tools.registry import registry

        body = {"kind": "decision", "headline": "Which cold cases must stay under 2 s?", "why": "The contract gates them.",
                "options": [{"id": "one", "label": "1x only", "consequence": "One contract."},
                            {"id": "two", "label": "1x and 2x", "consequence": "Three contracts."}],
                "recommendation": {"option_id": "two", "why": "Covers a loaded host."}, **args}
        return json.loads(registry.dispatch("factonio_request_intervention", body, scope=self.mgr.scope_key))

    def _block(self, card: str, run: Any, kind: Any = "needs_input") -> list[Any]:
        with self._env(card, run):
            return self.mgr.invoke_hook("pre_tool_call", tool_name="kanban_block", args={"reason": "r", "kind": kind})

    def _rows(self, card: str) -> list[dict]:
        from factonio import trail

        return [r for r in trail.query_decisions(card_id=card) if r["decision"] == "intervention_request"]

    def test_a_valid_request_is_bound_to_the_card_and_run_and_a_second_supersedes_it(self):
        card, run = self._card()
        first = self._request(card, run)
        self.assertEqual((first["ok"], first["card_id"], first["run_id"], first["supersedes_id"]), (True, card, run, None))
        (row,) = self._rows(card)
        self.assertEqual((row["id"], row["actor"], row["phase"], row["result"], row["workstream"]),
                         (first["request_id"], "worker", "define", "recorded", _task(card).tenant))
        self.assertEqual((row["evidence"]["schema"], row["evidence"]["run_id"], row["evidence"]["kind"],
                          [o["id"] for o in row["evidence"]["options"]]), (1, run, "decision", ["one", "two"]))
        second = self._request(card, run, kind="blocker", options=[], recommendation=None)
        self.assertEqual(second["supersedes_id"], first["request_id"])
        self.assertEqual([r["superseded_by"] for r in self._rows(card)], [[], [second["request_id"]]])

    def test_invalid_input_names_each_field_and_writes_nothing(self):
        card, run = self._card()
        for args, error in (({"options": []}, "options: a decision has 2..6 options"),
                            ({"run_id": run}, "run_id: bound from the worker run; do not supply it"),
                            ({"card_id": "t_other"}, "card_id: unknown field"),
                            ({"why": "See holdout/s1.md"}, "why: names a restricted scenario term; rephrase it"),
                            ({"headline": "two\nlines\x00"}, "headline: a single-line string of 1..300 characters")):
            with self.subTest(error=error):
                out = self._request(card, run, **args)
                self.assertEqual((out["ok"], out["written"]), (False, False))
                self.assertIn(error, out["errors"])
        self.assertEqual(self._rows(card), [])

    def test_the_request_binds_only_to_the_workers_own_running_card_and_current_run(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        card, run = self._card()
        for env_card, env_run in ((card, run + 1), (card, "x"), ("", run), ("t_missing", run)):
            with self.subTest(card=env_card, run=env_run):
                out = self._request(env_card, env_run)
                self.assertFalse(out["ok"])
                self.assertIn("nothing was written", out["error"])
        with connect_closing() as conn:
            self.assertTrue(kb.block_task(conn, card, reason="r", kind="needs_input"))
        self.assertIn("recorded no request to correct", self._request(card, run)["error"])  # no generic permission
        self.assertEqual(self._rows(card), [])

    def _fresh_request(self, card: str, run: Any, headline: str) -> dict:
        """One `factonio_request_intervention` call from a fresh worker process with the plugin registered."""
        import subprocess

        code = ("import json, sys\nfrom hermes_cli.plugins import PluginManager\nfrom tools.registry import registry\n"
                "mgr = PluginManager()\nmgr.discover_and_load(force=True)\nprint(json.dumps(json.loads(registry.dispatch("
                "'factonio_request_intervention', json.loads(sys.argv[1]), scope=mgr.scope_key))))")
        body = {"kind": "blocker", "headline": headline, "why": "Only the owner can grant it."}
        env = {**os.environ, "HERMES_KANBAN_TASK": card, "HERMES_KANBAN_RUN_ID": str(run),
               "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
        done = subprocess.run([sys.executable, "-c", code, json.dumps(body)], env=env, capture_output=True, text=True,
                              timeout=120, check=True)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_a_blocked_run_corrects_its_own_request_from_a_fresh_process_and_nothing_else_can(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio.projections import memo
        from tests.test_v2_workstreams import API, _client

        def headline(cid: str) -> Any:
            memo.clear()
            items = _client()[1].get(f"{API}/v2/inbox").json()["items"]
            return next(i["intervention"]["headline"] for i in items if i.get("card_id") == cid)

        card, run = self._card()
        first = self._request(card, run)
        with connect_closing() as conn:
            self.assertTrue(kb.block_task(conn, card, reason="r", kind="needs_input"))
        before = _task(card)
        self.assertEqual(headline(card), "Which cold cases must stay under 2 s?")
        fixed = self._fresh_request(card, run, "Grant the deploy key")
        self.assertEqual((fixed["ok"], fixed["supersedes_id"]), (True, first["request_id"]))
        self.assertEqual(headline(card), "Grant the deploy key")
        after = _task(card)
        self.assertEqual((after.status, after.current_run_id, after.block_kind, after.block_recurrences),
                         (before.status, before.current_run_id, before.block_kind, before.block_recurrences))
        rows = self._rows(card)
        self.assertEqual([(r["id"], r["superseded_by"]) for r in rows],
                         [(fixed["request_id"], []), (first["request_id"], [fixed["request_id"]])])
        other, other_run = self._card(2)  # an unrelated live Card cannot reach this one with its own run id
        self.assertFalse(self._request(card, other_run)["ok"])
        with connect_closing() as conn:  # resumed: a new run now owns the Card
            self.assertTrue(kb.unblock_task(conn, card))
            self.assertIsNotNone(kb.claim_task(conn, card))
        self.assertIn("is not running in run", self._fresh_request(card, run, "Stale run")["error"])
        with connect_closing() as conn:
            self.assertTrue(kb.block_task(conn, other, reason="r", kind="capability"))  # not a needs_input block
            self.assertTrue(kb.complete_task(conn, card, result="done", force=True))  # closed
        self.assertFalse(self._request(other, other_run)["ok"])
        self.assertFalse(self._request(card, run)["ok"])
        self.assertEqual(len(self._rows(card)), 2)
        self.assertEqual(self._rows(other), [])

    def _shell(self) -> dict[str, Any]:
        """The globals of the `agent_tools_intervention` module the loaded plugin's hook actually calls."""
        (hook,) = self.mgr._hooks["pre_tool_call"]
        return hook.__globals__["handoff_directive"].__globals__

    def _tool(self) -> dict[str, Any]:
        """The globals of the `agent_tools_intervention` module the registered request tool actually calls (a Card
        start re-registers the tools, so resolve after it)."""
        from tools.registry import registry

        entry = registry.get_entry("factonio_request_intervention", scope=self.mgr.scope_key)
        assert entry is not None
        (spec,) = [c.cell_contents for c in entry.handler.__closure__ or () if hasattr(c.cell_contents, "handler")]
        return spec.handler.__globals__

    def test_overlapping_requests_of_one_run_keep_one_unforked_chain(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock

        card, run = self._card()
        shell, barrier, raced = self._tool(), threading.Barrier(4), []
        validate = shell["iv"].request_from_args

        def together(args: Any, run_id: int) -> Any:  # every call validated, then all race for the append
            out = validate(args, run_id)
            barrier.wait(timeout=15)
            raced.append(run_id)
            return out

        with self._env(card, run), mock.patch.object(shell["iv"], "request_from_args", together), \
                ThreadPoolExecutor(4) as pool:  # one environment binding around the pool, never patched per thread
            outs = list(pool.map(lambda n: self._dispatch(headline=f"Parallel {n}"), range(4)))
        self.assertEqual(raced, [run] * 4)  # the patch reached the registered tool: all four overlapped
        final = self._request(card, run, headline="Final correction")
        rows = self._rows(card)
        self.assertTrue(all(o["ok"] for o in outs + [final]))
        self.assertEqual([r["id"] for r in rows if not r["is_superseded"]], [final["request_id"]])
        self.assertEqual(sorted(o["supersedes_id"] is None for o in outs), [False, False, False, True])
        chain = {r["id"]: r["supersedes_id"] for r in rows}
        link, seen = final["request_id"], []
        while link is not None:
            seen.append(link)
            link = chain[link]
        self.assertEqual(sorted(seen), sorted(chain))  # one linear chain through every row, nothing rewritten
        self.assertEqual([len(r["superseded_by"]) for r in rows], [0, 1, 1, 1, 1])

    def test_overlapping_handoff_checks_refuse_at_most_twice_with_accurate_numbering(self):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock

        card, run = self._card()
        shell, start = self._shell(), threading.Barrier(3)
        read = shell["_has_request"]

        def slow(*args: Any) -> Any:  # widen the window between the count read and the increment
            time.sleep(0.2)
            return read(*args)

        def check(_: int) -> Any:
            start.wait(timeout=15)
            return shell["handoff_directive"]("kanban_block", {"reason": "r", "kind": "needs_input"})

        with self._env(card, run), mock.patch.dict(shell, {"_has_request": slow}), ThreadPoolExecutor(3) as pool:
            outs = list(pool.map(check, range(3)))
        messages = sorted(o["message"][:52] for o in outs if o is not None)
        self.assertEqual(messages, ["BLOCKED: kanban_block needs_input handoff (1 of 2): ",
                                    "BLOCKED: kanban_block needs_input handoff (2 of 2): "])
        self.assertEqual(self._block(card, run), [])

    def _blocked_with_request(self) -> tuple[str, int, dict]:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        card, run = self._card()
        first = self._request(card, run)
        with connect_closing() as conn:
            self.assertTrue(kb.block_task(conn, card, reason="r", kind="needs_input"))
        return card, run, first

    def test_a_correction_validated_before_a_resume_or_close_is_refused_at_commit(self):
        from unittest import mock

        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        def resume(conn: Any, card: str) -> None:
            self.assertTrue(kb.unblock_task(conn, card))
            self.assertIsNotNone(kb.claim_task(conn, card))

        def close(conn: Any, card: str) -> None:
            self.assertTrue(kb.complete_task(conn, card, result="done", force=True))

        for name, change in (("resume", resume), ("close", close)):
            with self.subTest(name):
                card, run, first = self._blocked_with_request()
                shell = self._tool()
                validate = shell["iv"].request_from_args

                def paused(args: Any, run_id: int, card: str = card, change: Any = change, validate: Any = validate) -> Any:
                    with connect_closing() as conn:  # the Card moves on after this call's binding, before its append
                        change(conn, card)
                    return validate(args, run_id)

                with mock.patch.object(shell["iv"], "request_from_args", paused):
                    out = self._request(card, run, headline="Stale correction")
                self.assertFalse(out.get("ok"), out)
                self.assertIn("is not running in run", out["error"])
                self.assertEqual([(r["id"], r["superseded_by"]) for r in self._rows(card)], [(first["request_id"], [])])

    def test_a_resume_waits_for_a_correction_already_inside_its_trail_append(self):
        import sqlite3
        import threading
        from unittest import mock

        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing, write_txn

        card, run, first = self._blocked_with_request()
        shell, inside, release = self._tool(), threading.Event(), threading.Event()
        current = shell["iv"].current_request_id
        contended: list[bool] = []
        seen_at_lock: list[list[str]] = []

        def held(*args: Any) -> Any:  # inside the Trail transaction, under the kanban.db lock
            inside.set()
            self.assertTrue(release.wait(15))
            return current(*args)

        def resume() -> None:
            try:
                self.assertTrue(inside.wait(15))
                with connect_closing() as conn:
                    conn.execute("PRAGMA busy_timeout=0")
                    try:  # the resume's writer really meets the correction's lock
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute("ROLLBACK")
                        contended.append(False)
                    except sqlite3.OperationalError as exc:
                        contended.append("locked" in str(exc))
                    conn.execute("PRAGMA busy_timeout=30000")
                    release.set()
                    with write_txn(conn):  # granted only once the correction's Trail row committed
                        seen_at_lock.append([r["id"] for r in self._rows(card) if not r["is_superseded"]])
                    self.assertTrue(kb.unblock_task(conn, card))
                    self.assertIsNotNone(kb.claim_task(conn, card))
            finally:
                release.set()

        with mock.patch.object(shell["iv"], "current_request_id", held):
            thread = threading.Thread(target=resume)
            thread.start()
            fixed = self._request(card, run, headline="Correction in flight")
            thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(contended, [True])
        self.assertEqual((fixed["ok"], fixed["supersedes_id"]), (True, first["request_id"]))
        self.assertEqual(seen_at_lock, [[fixed["request_id"]]])
        self.assertEqual(_task(card).status, "running")
        self.assertIn("is not running in run", self._request(card, run, headline="Too late")["error"])
        self.assertEqual([r["id"] for r in self._rows(card) if not r["is_superseded"]], [fixed["request_id"]])

    def test_a_request_never_creates_a_missing_board(self):
        from unittest import mock

        from factonio import trail

        card, run = self._card()
        before = trail.query_decisions(card_id=card)
        missing = self.home / "gone" / "kanban.db"
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_DB": str(missing)}):
            out = self._request(card, run)
        self.assertFalse(out.get("ok"), out)
        self.assertIn("no Kanban board at", out["error"])
        self.assertFalse(missing.parent.exists())
        self.assertEqual(trail.query_decisions(card_id=card), before)
        self.assertTrue(self._request(card, run)["ok"])  # the live board still accepts the request

    _OVERLAP = (
        "import json, sys, threading, time\nfrom concurrent.futures import ThreadPoolExecutor\n"
        "from hermes_cli import plugins\nplugins.discover_plugins(force=True)\n"
        "(hook,) = plugins.get_plugin_manager()._hooks['pre_tool_call']\n"
        "shell = hook.__globals__['handoff_directive'].__globals__\nread, gate = shell['_has_request'], threading.Barrier(3)\n"
        "shell['_has_request'] = lambda *a: (time.sleep(0.3), read(*a))[1]  # every call still checking together\n"
        "def call(n):\n    gate.wait(15)\n    ids = {'tool_call_id': f'call_{n}', 'turn_id': 't'} if sys.argv[1] == 'ids' else {}\n"
        "    return plugins.get_pre_tool_call_directive('kanban_block', {'reason': 'r', 'kind': 'needs_input'}, **ids)[1]\n"
        "with ThreadPoolExecutor(3) as pool:\n    print(json.dumps(list(pool.map(call, range(3)))))\n")

    def test_overlapping_registered_handoff_calls_through_the_host_dispatcher(self):
        """Three overlapping `kanban_block` needs_input calls in a fresh worker process, through Hermes's own
        `pre_tool_call` dispatcher. With the distinct `tool_call_id` every model tool call carries: refusal 1 of 2,
        2 of 2, then the block proceeds. Without call ids the host keys the calls as one and fails the overlapping
        ones closed before the plugin runs (host limit, base included): the plugin still refuses at most once."""
        import subprocess

        card, run = self._card()
        env = {**os.environ, "HERMES_KANBAN_TASK": card, "HERMES_KANBAN_RUN_ID": str(run),
               "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}

        def overlap(mode: str) -> list[Any]:
            done = subprocess.run([sys.executable, "-c", self._OVERLAP, mode], env=env, capture_output=True, text=True,
                                  timeout=120, check=True)
            return sorted(json.loads(done.stdout.strip().splitlines()[-1]), key=str)

        refusal, host = "BLOCKED: kanban_block needs_input handoff ({} of 2): ", "host"
        self.assertEqual(self._kinds(overlap("ids")), [refusal.format(1), refusal.format(2), "proceed"])
        self.assertEqual(self._kinds(overlap("none")), [refusal.format(1), host, host])  # a fresh process: own count

    # Hermes's two fail-closed texts: the owner-named one, and the bare one when it cannot track the owner.
    _HOST_BLOCKS = ("pre_tool_call plugin 'factonio' timed out or is still running "
                    "(disable or fix plugin 'factonio' if tools remain blocked)",
                    "pre_tool_call plugin callback timed out or is still running")

    @classmethod
    def _kinds(cls, results: list[Any]) -> list[str]:
        return ["proceed" if m is None else m[:52] if m.startswith("BLOCKED: kanban_block") else
                "host" if m in cls._HOST_BLOCKS else m for m in results]

    def test_overlap_kinds_accept_only_the_exact_host_block_texts(self):
        self.assertEqual(self._kinds([None, *self._HOST_BLOCKS]), ["proceed", "host", "host"])
        for unknown in ("pre_tool_call plugin 'other' timed out or is still running", "pre_tool_call plugin callback",
                        self._HOST_BLOCKS[1] + ".", "timed out"):
            self.assertEqual(self._kinds([unknown]), [unknown])

    def test_needs_input_block_is_refused_twice_without_a_request_then_proceeds(self):
        card, run = self._card()
        refusals = [self._block(card, run) for _ in range(3)]
        self.assertEqual([[v["action"] for v in r] for r in refusals], [["block"], ["block"], []])
        self.assertIn("(1 of 2)", refusals[0][0]["message"])
        self.assertIn("factonio_request_intervention", refusals[1][0]["message"])
        other, other_run = self._card(2)
        self.assertTrue(self._request(other, other_run)["ok"])
        self.assertEqual(self._block(other, other_run), [])
        self.assertEqual(self._block(other, other_run + 1)[0]["action"], "block")  # a request of another run

    def test_exemptions_never_refuse(self):
        from unittest import mock

        card, run = self._card()
        for kind in ("capability", "transient", "dependency", None):
            self.assertEqual(self._block(card, run, kind), [], kind)
        self.assertEqual(self._block(card, ""), [])  # no run id
        plain, plain_run = self._card(2, skills=[])
        self.assertEqual(self._block(plain, plain_run), [])  # not a Factonio Card
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_DB": str(self.home)}), \
                self.assertLogs("factonio.agent_tools", "WARNING"):  # an unreadable kanban.db: the check fails
            self.assertEqual(self._block(card, run), [])  # a failed check
        self.assertEqual(self._block(card, run)[0]["action"], "block")
        (self.home / "dev" / "sample" / "README.md").write_text("edited\n")
        with self._env(card, run):
            drift = self.mgr.invoke_hook("pre_tool_call", tool_name="terminal", args={"command": "ls"})
        self.assertTrue(drift[0]["message"].startswith("BLOCKED: role_drift:"))
        self.assertEqual(self._block(card, run), [])  # the role-drift guard refused this process
        from factonio import trail

        (row,) = [r for r in trail.query_decisions(card_id=card) if r["decision"] == "role_drift"]
        self.assertEqual(row["evidence"]["run_id"], run)


class TestRoleDriftGuard(unittest.TestCase):
    """While a Define Card's workspace, or a checkout within three levels of its scratch directory or of a workspace
    with no `.git` entry, reports a modified tracked file, every tool call except `kanban_block` is refused; the first
    detection lands one Trail row."""

    def setUp(self) -> None:
        from unittest import mock

        from factonio.entrypoints import agent_tools
        from factonio.orchestrator import define_guardrails

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home(stores=True))
        for key in ("HERMES_TENANT", "HERMES_KANBAN_TASK"):
            stack.enter_context(mock.patch.dict(os.environ, {key: ""}))
            os.environ.pop(key)
        stack.enter_context(mock.patch.dict(os.environ, {"HERMES_PROFILE": ""}))
        define_guardrails.clear_define_card_cache()
        self.addCleanup(define_guardrails.clear_define_card_cache)
        define_guardrails.clear_registered_roots_cache()
        self.addCleanup(define_guardrails.clear_registered_roots_cache)
        stack.enter_context(mock.patch.object(agent_tools, "_ROLE_DRIFT_LOGGED", set()))
        self.dg, self.tools = define_guardrails, agent_tools
        self.hook = agent_tools.make_pre_tool_call_hook(None)
        _register(self.home)
        self.workspace = (self.home / "dev" / "sample").resolve()

    def _start(self, mode: str = "feature", n: int = 1) -> str:
        from factonio.orchestrator import start_workstream

        return start_workstream("acme/sample", f"Drift {mode} {n}", mode=mode, issue_number=200 + n)["task_id"]

    def _call(self, card_id: str, tool: str = "terminal") -> Any:
        from unittest import mock

        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": card_id}):
            return self.hook(tool_name=tool, args={"command": "ls"})

    def _scratch(self, card_id: str, rel: str = "clone") -> Path:
        return _checkout(self.home / "cache" / "scratch" / card_id / rel)

    def _rows(self, card_id: str) -> list[dict]:
        from factonio import trail

        return [r for r in trail.query_decisions(card_id=card_id) if r["decision"] == "role_drift"]

    def _assert_drift(self, card_id: str, expected: dict[Path, list[str]]) -> str:
        out = self._call(card_id)
        assert out is not None, "expected a role_drift block"
        msg = out["message"]
        self.assertEqual(out["action"], "block")
        self.assertTrue(msg.startswith("BLOCKED: role_drift: this Define Card's checkouts hold "
                                       f"{sum(map(len, expected.values()))} modified tracked file(s)."), msg)
        lines = msg.splitlines()
        self.assertEqual(lines[1:1 + len(expected)], [f"- {p}: {', '.join(f)}" for p, f in expected.items()])
        self.assertIn('Call kanban_block with kind "needs_input" and this reason:', msg)
        reason = lines[lines.index('Stop now. Call kanban_block with kind "needs_input" and this reason:') + 1]
        self.assertEqual(reason, "role_drift: " + "; ".join(f"{p}: {', '.join(f)}" for p, f in expected.items()))
        self.assertIsNone(self._call(card_id, "kanban_block"))
        return reason

    def test_modified_and_staged_files_block_in_workspace_and_scratch_until_kanban_block(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from tests._harness_fixtures import _git

        from unittest import mock

        from hermes_cli.plugins import _dispatch_pre_tool_call_hooks

        card = self._start()
        self.assertIsNone(self._call(card))
        (self.workspace / "README.md").write_text("edited\n")
        self._assert_drift(card, {self.workspace: ["README.md"]})

        def invoke(event: str, **kw: Any) -> list[Any]:
            return [self.hook(**kw)] if event == "pre_tool_call" else []

        with mock.patch("hermes_cli.lifecycle.invoke_hook", side_effect=invoke), \
                mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": card}):
            self.assertIn("BLOCKED: role_drift:", str(_dispatch_pre_tool_call_hooks("terminal", {"command": "ls"})[0]))
            self.assertIsNone(_dispatch_pre_tool_call_hooks("kanban_block", {"reason": "role_drift: x"})[0])
        _git(self.workspace, "checkout", "--", "README.md")
        deep = self._scratch(card, "a/b/c")
        (deep / "new.txt").write_text("x\n")
        _git(deep, "add", "new.txt")
        (deep / "README.md").write_text("edited\n")
        reason = self._assert_drift(card, {deep: ["README.md", "new.txt"]})
        for name in ("read_file", "kanban_complete", "kanban_heartbeat", "delegate_task", "factonio_log_decision"):
            self.assertTrue(self._call(card, name)["message"].startswith("BLOCKED: role_drift:"), name)
        with connect_closing() as conn:
            self.assertIsNotNone(kb.claim_task(conn, card))
            self.assertTrue(kb.block_task(conn, card, reason=reason, kind="needs_input"))
        task = _task(card)
        self.assertEqual((task.status, task.block_kind), ("blocked", "needs_input"))

    def test_files_are_capped_per_checkout_and_every_checkout_is_listed(self):
        card = self._start()
        clone = self._scratch(card)
        names = [f"f{i:02d}.txt" for i in range(12)]
        from tests._harness_fixtures import _commit_all

        for name in names:
            (clone / name).write_text("x\n")
        _commit_all(clone, "more")
        for name in names:
            (clone / name).write_text("y\n")
        (self.workspace / "README.md").write_text("edited\n")
        msg = self._call(card)["message"]
        self.assertIn("hold 13 modified tracked file(s)", msg)
        self.assertIn(f"- {self.workspace}: README.md\n", msg)
        self.assertIn(f"- {clone}: {', '.join(names[:10])} (+2 more)\n", msg)

    def test_clean_checkouts_pass_in_every_mode(self):
        from tests._harness_fixtures import _commit_all, _git

        for n, mode in enumerate(("feature", "bug", "refactor", "perf", "investigate")):
            with self.subTest(mode=mode):
                card = self._start(mode, n)
                clone = self._scratch(card)
                (clone / "build.log").write_text("untracked\n")
                (self.home / "cache" / "scratch" / card / "probe.py").write_text("print(1)\n")
                (clone / "README.md").write_text("v2\n")
                _commit_all(clone, "new commit")
                _git(clone, "checkout", "-q", "--detach", "HEAD~1")
                too_deep = self._scratch(card, "a/b/c/d")
                vendored = self._scratch(card, "node_modules/pkg")
                nested = _checkout(clone / "sub" / "inner")
                linked = self.home / "cache" / "scratch" / card / "link"
                linked.symlink_to(self.workspace.parent / "elsewhere", target_is_directory=True)
                _checkout(self.workspace.parent / "elsewhere")
                for dirty in (too_deep, vendored, nested, self.workspace.parent / "elsewhere"):
                    (dirty / "README.md").write_text("drift outside the walk\n")
                (self.workspace / "untracked.txt").write_text("x\n")
                self.assertIsNone(self._call(card))
                self.assertEqual(self._rows(card), [])
                shutil.rmtree(self.workspace.parent / "elsewhere")
                (self.workspace / "untracked.txt").unlink()

    def test_first_detection_appends_one_trail_row_and_a_failed_write_still_blocks(self):
        from unittest import mock

        from factonio import trail

        card = self._start()
        before = len(trail.query_decisions(card_id=card))
        (self.workspace / "README.md").write_text("edited\n")
        with mock.patch.object(self.tools, "log_decision", side_effect=RuntimeError("trail.db locked")), \
                self.assertLogs("factonio.agent_tools", "WARNING"):
            self.assertTrue(self._call(card)["message"].startswith("BLOCKED: role_drift:"))
        self.assertEqual(self._rows(card), [])
        for _ in range(3):
            self.assertTrue(self._call(card)["message"].startswith("BLOCKED: role_drift:"))
        rows = self._rows(card)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["phase"], row["actor"], row["card_id"], row["result"]), ("define", "worker", card, "blocked"))
        self.assertEqual(row["workstream"], _task(card).tenant)
        self.assertEqual(row["evidence"], {"checkouts": [{"path": str(self.workspace), "files": ["README.md"],
                                                          "count": 1}], "total": 1})
        with self.assertRaisesRegex(ValueError, "reserved"):
            self.tools._tool_log_decision({"decision": "Role_Drift ", "why": "forged"})
        with self.assertRaisesRegex(ValueError, "reserved system decision"):
            self.tools._tool_log_decision({"decision": "note", "supersedes_id": row["id"]})
        self.assertEqual(len(trail.query_decisions(card_id=card)), before + 1)

    def test_concurrent_first_detections_read_the_row_once_and_append_one_trail_row(self):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock

        card, n = self._start(), 8
        (self.workspace / "README.md").write_text("edited\n")
        real_log = self.tools.log_decision

        def slow_log(*args: Any, **kwargs: Any) -> Any:
            time.sleep(0.05)  # widens the check-then-append window every concurrent first detection races through
            return real_log(*args, **kwargs)

        barrier = threading.Barrier(n)

        def detect(_: int) -> Any:
            barrier.wait(timeout=10)
            return self.hook(tool_name="read_file", args={})  # `_call` patches os.environ, which is not thread-safe

        with mock.patch.object(self.tools, "log_decision", side_effect=slow_log), \
                mock.patch.object(self.dg, "read_task_row", wraps=self.dg.read_task_row) as opened, \
                mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": card}), ThreadPoolExecutor(n) as pool:
            results = list(pool.map(detect, range(n)))
        self.assertEqual([r["action"] for r in results], ["block"] * n)
        self.assertTrue(all(r["message"].startswith("BLOCKED: role_drift:") for r in results))
        self.assertEqual(len(self._rows(card)), 1)
        self.assertEqual(opened.call_count, 1)

    def test_guard_fails_closed_and_kanban_block_always_passes(self):
        import sqlite3
        from unittest import mock

        from hermes_cli.kanban_db_connect import connect_closing

        card = self._start()
        broken = self.home / "cache" / "scratch" / card / "broken"
        broken.mkdir(parents=True)
        (broken / ".git").write_text("garbage\n")
        failures = {"git exits non-zero": None,
                    "card read raises": mock.patch.object(self.dg, "load_define_card",
                                                          side_effect=sqlite3.OperationalError("disk I/O error")),
                    "git cannot spawn": mock.patch.object(self.dg, "run_git_ro", side_effect=OSError("no git"))}
        for label, patch in failures.items():
            with self.subTest(label), patch or contextlib.nullcontext():
                out = self._call(card)
                self.assertEqual(out["action"], "block")
                self.assertTrue(out["message"].startswith("BLOCKED: role_drift guard failed closed: "), out["message"])
                self.assertTrue(out["message"].endswith('Call kanban_block with kind "needs_input" and reason '
                                                        '"role_drift: guard failed closed".'))
                self.assertIsNone(self._call(card, "kanban_block"))
        (broken / ".git").unlink()
        self.assertIsNone(self._call(card))
        # An existing workspace that is not itself a checkout is walked and passes, even inside another repository.
        # A removed workspace fails closed (docs/pipeline.md: restore the workspace, remove only scratch clones).
        for not_a_checkout in (self.home / "not-a-checkout", self.workspace / "sub", self.home / "removed"):
            if not_a_checkout.name != "removed":
                not_a_checkout.mkdir()
            with connect_closing() as conn:
                conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(not_a_checkout), card))
                conn.commit()
            self.dg.clear_define_card_cache()
            if not_a_checkout.name == "removed":
                self.assertIn("role_drift guard failed closed", self._call(card)["message"])
            else:
                self.assertIsNone(self._call(card))
            self.assertIsNone(self._call(card, "kanban_block"))

    def _set_workspace(self, card_id: str, workspace: Path | str) -> None:
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(workspace), card_id))
            conn.commit()
        self.dg.clear_define_card_cache()

    def test_a_non_checkout_workspace_is_walked_and_never_reads_its_enclosing_checkout(self):
        from unittest import mock

        from tests._harness_fixtures import _git

        card = self._start()
        enclosing = _checkout(self.home / "enclosing")
        for rel in ("foo:bar/notrepo", "plain/notrepo", "a\nb/notrepo", "-lead/notrepo", "g*[?]/notrepo"):
            not_a_checkout = enclosing / rel
            not_a_checkout.mkdir(parents=True)
            self._set_workspace(card, not_a_checkout)
            for state in ("clean", "dirty"):
                (enclosing / "README.md").write_text("drift\n" if state == "dirty" else "# sample\n")
                with self.subTest(rel=rel, state=state):
                    with mock.patch.object(self.dg, "run_git_ro", side_effect=AssertionError("git ran")):
                        self.assertIsNone(self._call(card))
                    self.assertIsNone(self._call(card, "kanban_block"))
            clone = _checkout(not_a_checkout / "clone")
            (clone / "README.md").write_text("edited\n")
            with self.subTest(rel=rel, clone=True):
                entry = str(clone).replace("\n", "\\x0a") + ": README.md"
                lines = self._call(card)["message"].splitlines()
                self.assertEqual((lines[1], lines[2]), (f"- {entry}", 'Stop now. Call kanban_block with kind '
                                                                       '"needs_input" and this reason:'))
                self.assertEqual(lines[3], f"role_drift: {entry}")
            shutil.rmtree(clone)
        self._set_workspace(card, "dev/sample")
        self.assertIn("is not absolute", self._call(card)["message"])
        # A linked worktree and a submodule checkout (`.git` is a file) report their own files, under a colon path too.
        _git(self.workspace, "worktree", "add", "-q", str(self.home / "wt:x" / "linked"))
        sub = self.home / "super:y"
        _checkout(sub)
        _git(sub, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.workspace), "m")
        _git(sub, "commit", "-qm", "submodule")
        for checkout in (self.home / "wt:x" / "linked", sub / "m"):
            self.assertTrue((checkout / ".git").is_file())
            self._set_workspace(card, checkout)
            (enclosing / "README.md").write_text("# sample\n")
            self.assertIsNone(self._call(card))
            (checkout / "README.md").write_text("edited\n")
            self._assert_drift(card, {checkout: ["README.md"]})

    def test_a_title_only_cards_plain_workspace_is_walked_like_scratch(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        plain = self.home / "plainws"
        plain.mkdir()
        with connect_closing() as conn:
            card = kb.create_task(conn, title="[define] Follow-up", body="Fix the expectation.",
                                  workspace_kind="dir", workspace_path=str(plain))
        self.assertIsNone(self._call(card))
        outside = _checkout(self.home / "outside")
        (outside / "README.md").write_text("drift outside the walk\n")
        (plain / "link").symlink_to(outside, target_is_directory=True)
        for rel in ("a/b/c/d", "node_modules/pkg", "x/node_modules/pkg"):
            (_checkout(plain / rel) / "README.md").write_text("drift outside the walk\n")
        self.assertIsNone(self._call(card))
        for rel in ("clone", "p/q/r"):
            with self.subTest(rel=rel):
                clone = _checkout(plain / rel)
                (clone / "README.md").write_text("edited\n")
                self._assert_drift(card, {clone: ["README.md"]})
                shutil.rmtree(clone)
        self.assertIsNone(self._call(card))
        clone, deep = _checkout(plain / "clone"), _checkout(plain / "p" / "q" / "r")
        scratch = self._scratch(card)
        for dirty in (clone, deep, scratch):
            (dirty / "README.md").write_text("edited\n")
        self._assert_drift(card, {clone: ["README.md"], deep: ["README.md"], scratch: ["README.md"]})
        self._set_workspace(card, clone)  # the workspace itself is a checkout: read with git status as today
        self._assert_drift(card, {clone: ["README.md"], scratch: ["README.md"]})
        self.assertEqual(len(self._rows(card)), 1)
        self._set_workspace(card, plain)
        broken = plain / "garbage"
        broken.mkdir()
        (broken / ".git").write_text("garbage\n")
        out = self._call(card)
        self.assertTrue(out["message"].startswith("BLOCKED: role_drift guard failed closed: "), out["message"])
        self.assertIsNone(self._call(card, "kanban_block"))
        for path, detail in ((plain / "gone", "does not exist"), (plain / "file.txt", "Not a directory")):
            if path.name == "file.txt":
                path.write_text("x\n")
            self._set_workspace(card, path)
            out = self._call(card)
            self.assertTrue(out["message"].startswith("BLOCKED: role_drift guard failed closed: "), out["message"])
            self.assertIn(detail, out["message"])
        if os.geteuid() != 0:
            self._set_workspace(card, plain)
            shutil.rmtree(broken)
            for dirty in (clone, deep, scratch):
                (dirty / "README.md").write_text("# sample\n")
            self.assertIsNone(self._call(card))
            plain.chmod(0)
            self.addCleanup(plain.chmod, 0o700)
            self.assertIn("role_drift guard failed closed", self._call(card)["message"])
            plain.chmod(0o700)
            self.assertIsNone(self._call(card))

    def test_checkout_config_neither_redirects_nor_hides_status(self):
        from tests._harness_fixtures import _git

        hook = self.home / "fsmonitor.sh"
        hook.write_text("#!/bin/sh\nprintf 'token\\0'\n")  # v2 hook reporting no changed path
        hook.chmod(0o755)
        twin = _checkout(self.home / "twin")
        cases = {"core.worktree": [("core.worktree", str(twin))],
                 "core.fsmonitor": [("core.fsmonitor", str(hook)), ("core.fsmonitorHookVersion", "2")],
                 "submodule.ignore": [("submodule.m.ignore", "all")], "diff.ignoreSubmodules": [
                     ("diff.ignoreSubmodules", "all")]}
        for n, (label, settings) in enumerate(cases.items(), start=2):
            with self.subTest(label):
                card = self._start(n=n)
                clone = self._scratch(card)
                if label.endswith("ignore") or label.endswith("Submodules"):
                    _git(clone, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(twin), "m")
                    _git(clone, "commit", "-qm", "submodule")
                    edited, expected = clone / "m" / "README.md", ["m"]
                else:
                    edited, expected = clone / "README.md", ["README.md"]
                for key, value in settings:
                    _git(clone, "config", key, value)
                if label == "core.fsmonitor":
                    _git(clone, "status")  # caches the hook's token in the index, so git trusts the hook from now on
                edited.write_text("edited\n")
                self._assert_drift(card, {clone: expected})

    def test_no_line_boundary_in_a_path_can_split_the_refusal(self):
        from tests._harness_fixtures import _commit_all

        breaks = [chr(c) for c in range(0x110000) if len(f"a{chr(c)}b".splitlines()) == 2]
        names = sorted(f"{ord(ch):x}{ch}.txt" for ch in breaks)
        card = self._start()
        clone = self._scratch(card, "line\nbreak")
        plain = self._scratch(card, "café-日本")
        for checkout, files in ((clone, names), (plain, ["naïve-ü-文件.txt"])):
            for name in files:
                (checkout / name).write_text("x\n")
            _commit_all(checkout, "odd names")
            for name in files:
                (checkout / name).write_text("y\n")

        def escaped(text: str) -> str:
            return "".join(ch if ch not in breaks else f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else
                           f"\\u{ord(ch):04x}" for ch in text)

        entries = [f"{escaped(str(clone))}: {', '.join(map(escaped, names))}", f"{plain}: naïve-ü-文件.txt"]
        message = self._call(card)["message"]
        self.assertEqual(message.splitlines()[1:3], [f"- {entry}" for entry in sorted(entries)])
        self.assertIn(f"\nrole_drift: {'; '.join(sorted(entries))}\n", message)
        self.assertEqual(len(message.splitlines()), 6)
        self.assertIn("\\u2028", message)

    def test_the_documented_recovery_clears_a_drifted_submodule(self):
        import re
        import shlex

        from tests._harness_fixtures import _git

        twin = _checkout(self.home / "twin")
        _git(self.workspace, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(twin), "m")
        _git(self.workspace, "commit", "-qm", "submodule")
        card = self._start()
        (self.workspace / "m" / "README.md").write_text("edited\n")
        (self.workspace / "README.md").write_text("edited\n")
        self._assert_drift(card, {self.workspace: ["README.md", "m"]})
        bullet = next(line for line in (PLUGIN_ROOT / "docs" / "pipeline.md").read_text().splitlines()
                      if line.startswith("- **`role_drift` block:**"))
        command = shlex.split(re.search(r"restore the listed checkout \(`(git restore [^`]+)`", bullet).group(1))
        _git(self.workspace, *command[1:])
        self.assertIsNone(self._call(card))

    def test_a_symlinked_scratch_root_is_not_followed(self):
        card = self._start()
        outside = self.workspace.parent / "outside"
        (_checkout(outside / "clone") / "README.md").write_text("drift outside the scratch tree\n")
        scratch = self.home / "cache" / "scratch" / card
        scratch.parent.mkdir(parents=True, exist_ok=True)
        scratch.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.dg.scratch_checkouts(scratch), [])
        self.assertIsNone(self._call(card))

    def test_inherited_git_location_variables_redirect_neither_the_fixture_nor_the_guard(self):
        from unittest import mock

        from factonio.foundation.git_cli import GIT_LOCATION_ENV_VARS
        from tests._harness_fixtures import _git

        caller = _checkout(self.home / "caller")
        head = _git(caller, "rev-parse", "HEAD")
        hook_env = {"GIT_DIR": str(caller / ".git"), "GIT_WORK_TREE": str(caller),
                    "GIT_INDEX_FILE": str(caller / ".git" / "index")}
        self.assertLessEqual(set(hook_env), GIT_LOCATION_ENV_VARS)
        with mock.patch.dict(os.environ, hook_env):
            fixture = _checkout(self.home / "fixture")
        self.assertTrue((fixture / ".git").is_dir())
        self.assertEqual(_git(caller, "rev-parse", "HEAD"), head)
        self.assertEqual(_git(caller, "status", "--porcelain"), "")
        card = self._start()
        (caller / "README.md").write_text("dirty caller\n")
        with mock.patch.dict(os.environ, hook_env):
            self.assertIsNone(self._call(card))
        (self.workspace / "README.md").write_text("edited\n")
        clean = {"GIT_DIR": str(fixture / ".git"), "GIT_WORK_TREE": str(fixture),
                 "GIT_INDEX_FILE": str(fixture / ".git" / "index")}
        with mock.patch.dict(os.environ, clean):
            self._assert_drift(card, {self.workspace: ["README.md"]})

    def test_other_cards_and_sessions_run_no_git_and_read_the_row_once(self):
        from unittest import mock

        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            build = kb.create_task(conn, title="[build] unit", skills=["factonio:build"], body="## Factonio Build Card\n",
                                   workspace_kind="dir", workspace_path=str(self.workspace))
            arena = kb.create_task(conn, title="[define] arena candidate", skills=["factonio:define"], body=(
                "## Factonio Arena Candidate Card (define)\n- Workstream: `w`\n"
                "- Arena: `ar_abcdef12` (role=`candidate`, target=`define`, slot=`a`, vendor=`openai`, model=`m`)\n"
                "\n## Request\nx\n"))
        (self.workspace / "README.md").write_text("edited\n")
        self._scratch(build)
        with mock.patch.object(self.dg, "run_git_ro", side_effect=AssertionError("git ran")), \
                mock.patch.object(self.dg, "read_task_row", wraps=self.dg.read_task_row) as opened:
            for card in (build, self._start("quick"), "t_missing"):
                for tool in ("terminal", "read_file", "kanban_complete"):
                    self.assertIsNone(self._call(card, tool), (card, tool))
            self.assertEqual(opened.call_count, 3)
            self.assertIsNone(self.hook(tool_name="terminal", args={}))
            self.assertEqual(opened.call_count, 3)
        arena_clone = self._scratch(arena)
        (arena_clone / "README.md").write_text("edited\n")
        self.assertTrue(self._call(arena)["message"].startswith("BLOCKED: role_drift: "))

    # --- copies of a registered Repository without .git ---------------------------------------------------------

    _WIDE_FILES = ("README.md", "LICENSE", "Makefile", "package.json", ".gitignore")

    def _wide(self, name: str = "wide", files: tuple[str, ...] = _WIDE_FILES) -> Path:
        """A registered fixture Repository with ``files`` at its root (plus ``src/a.txt`` and a root symlink)."""
        from factonio.repos import add_repo
        from tests._harness_fixtures import _commit_all, _git

        repo = self.home / "dev" / name
        repo.mkdir(parents=True)
        _git(repo, "init", "-q")
        for rel in (*files, "src/a.txt"):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(f"{rel}\n")
        (repo / "link.md").symlink_to("README.md")
        _commit_all(repo, "initial")
        add_repo(f"acme/{name}", local_path=str(repo), clone=False, inspect_remote=False)
        self.dg.clear_registered_roots_cache()
        return repo

    def _archive(self, repo: Path, dest: Path) -> Path:
        import tarfile

        from tests._harness_fixtures import _git

        tar = self.home / f"{repo.name}.tar"
        _git(repo, "archive", "-o", str(tar), "HEAD")
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar) as archive:
            archive.extractall(dest, filter="data")
        return dest

    def test_copy_matches_is_a_subset_test_over_root_file_names(self):
        roots = ((("acme-a",), frozenset({"a", "b", "c", "d"})), (("acme-b", "acme-c"), frozenset({"a", "b", "c", "e"})))
        cases = {frozenset("abcd"): ("acme-a",), frozenset("abcde"): ("acme-a", "acme-b", "acme-c"),
                 frozenset("abc"): (), frozenset("abcdx"): ("acme-a",), frozenset(): (), frozenset("abce"):
                 ("acme-b", "acme-c")}
        for names, expected in cases.items():
            with self.subTest(names=sorted(names)):
                self.assertEqual(self.dg.copy_matches(names, roots), expected)
        self.assertEqual(self.dg.copy_matches(frozenset("abcd"), ()), ())

    def test_an_archive_copy_blocks_with_its_entry_until_it_is_deleted(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        repo = self._wide()
        card = self._start()
        copy = self._archive(repo, self.home / "cache" / "scratch" / card / "copy")
        (copy / "README.md").write_text("edited in the copy\n")
        entry = f"{copy}: copy of acme-wide (no .git)"
        out = self._call(card)
        lines = out["message"].splitlines()
        self.assertEqual(out["action"], "block")
        self.assertTrue(lines[0].startswith("BLOCKED: role_drift: this Define Card can see 1 copy(ies) of a "
                                            "registered Repository without .git."), lines[0])
        self.assertEqual(lines[1:4], [f"- {entry}", 'Stop now. Call kanban_block with kind "needs_input" and this '
                                                    'reason:', f"role_drift: {entry}"])
        self.assertIn("git clone or git worktree", lines[4])
        self.assertEqual(len(lines), 5)
        self.assertIsNone(self._call(card, "kanban_block"))
        rows = self._rows(card)
        self.assertEqual([r["evidence"] for r in rows], [{"checkouts": [], "total": 0, "copies": [
            {"path": str(copy), "repositories": ["acme-wide"]}]}])
        self.assertIn("copy", rows[0]["why"])
        with connect_closing() as conn:
            self.assertIsNotNone(kb.claim_task(conn, card))
            self.assertTrue(kb.block_task(conn, card, reason=lines[3], kind="needs_input"))
        shutil.rmtree(copy)
        self.assertIsNone(self._call(card))
        self.assertEqual(len(self._rows(card)), 1)

    def test_a_title_only_cards_workspace_copy_and_a_modified_clone_give_both_entries(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        repo = self._wide()
        plain = self.home / "plainws"
        plain.mkdir()
        with connect_closing() as conn:
            card = kb.create_task(conn, title="[define] Follow-up", body="Fix the expectation.",
                                  workspace_kind="dir", workspace_path=str(plain))
        self.assertIsNone(self._call(card))
        shutil.copytree(repo, plain, symlinks=True, dirs_exist_ok=True)  # depth 0: the workspace itself is the copy
        shutil.rmtree(plain / ".git")
        cp_copy = shutil.copytree(repo, self.home / "cache" / "scratch" / card / "x" / "cp", symlinks=True)
        shutil.rmtree(cp_copy / ".git")
        clone = self._scratch(card)
        (clone / "README.md").write_text("edited\n")
        msg = self._call(card)["message"]
        entries = [f"{clone}: README.md", f"{cp_copy}: copy of acme-wide (no .git)", f"{plain}: copy of acme-wide "
                   "(no .git)"]
        self.assertTrue(msg.startswith("BLOCKED: role_drift: this Define Card can see 2 copy(ies) of a registered "
                                       "Repository without .git, and its checkouts hold 1 modified tracked file(s)."))
        self.assertEqual(msg.splitlines()[1:4], [f"- {entries[0]}", *sorted(f"- {e}" for e in entries[1:])])
        self.assertIn("\nrole_drift: " + "; ".join([entries[0], *sorted(entries[1:])]) + "\n", msg)
        evidence = self._rows(card)[0]["evidence"]
        self.assertEqual((evidence["total"], [c["path"] for c in evidence["copies"]]),
                         (1, sorted([str(plain), str(cp_copy)])))

    def test_near_copies_clones_and_worktrees_pass(self):
        from tests._harness_fixtures import _git

        repo = self._wide()
        card = self._start()
        scratch = self.home / "cache" / "scratch" / card
        _git(repo, "clone", "-q", str(repo), str(scratch / "clone"))
        _git(repo, "worktree", "add", "-q", "--detach", str(scratch / "wt"))
        lacking = self._archive(repo, scratch / "lacking")
        (lacking / "Makefile").unlink()
        symlinked = self._archive(repo, scratch / "symlinked")
        (symlinked / "LICENSE").unlink()
        (symlinked / "LICENSE").symlink_to("README.md")
        self._archive(repo, scratch / "a" / "b" / "c" / "deep")
        self._archive(repo, scratch / "node_modules" / "pkg")
        self._archive(repo, scratch / "x" / "node_modules")
        self.assertIsNone(self._call(card))
        self.assertEqual(self._rows(card), [])

    def test_small_unborn_and_missing_registrations_are_skipped(self):
        from factonio.repos import add_repo
        from tests._harness_fixtures import _git

        small = self._wide("small", files=("README.md", "LICENSE", "go.mod"))
        unborn = self.home / "dev" / "unborn"
        unborn.mkdir(parents=True)
        _git(unborn, "init", "-q")
        add_repo("acme/unborn", local_path=str(unborn), clone=False, inspect_remote=False)
        gone = self._wide("gone")
        card = self._start()
        self._archive(small, self.home / "cache" / "scratch" / card / "small")
        self._archive(gone, self.home / "cache" / "scratch" / card / "gone")
        shutil.rmtree(gone)
        self.dg.clear_registered_roots_cache()
        self.assertEqual(self.dg.registered_root_files(), ())
        self.assertIsNone(self._call(card))

    def test_an_unreadable_registration_fails_closed_until_it_is_repaired(self):
        from factonio.config.config import list_repos, save_repos_store

        repo = self._wide()
        card = self._start()
        self.assertIsNone(self._call(card))
        (repo / ".git").rename(repo / "dotgit.moved")
        self.dg.clear_registered_roots_cache()
        for _ in range(2):  # a failure is not cached
            out = self._call(card)
            self.assertTrue(out["message"].startswith("BLOCKED: role_drift guard failed closed: "), out["message"])
            self.assertIn(f"registered Repository {repo} cannot be read as a git checkout", out["message"])
            self.assertIsNone(self._call(card, "kanban_block"))
        (repo / "dotgit.moved").rename(repo / ".git")
        self.assertIsNone(self._call(card))
        copy = self._archive(repo, self.home / "cache" / "scratch" / card / "copy")
        save_repos_store({**list_repos(), "acme-alias": {**list_repos()["acme-wide"], "slug": "acme-alias"}})
        self.dg.clear_registered_roots_cache()
        self.assertIn(f"- {copy}: copy of acme-alias, acme-wide (no .git)\n", self._call(card)["message"])

    def test_other_cards_and_sessions_read_no_registration(self):
        from unittest import mock

        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        repo = self._wide()
        with connect_closing() as conn:
            build = kb.create_task(conn, title="[build] unit", skills=["factonio:build"], body="## Factonio Build Card\n",
                                   workspace_kind="dir", workspace_path=str(self.workspace))
        quick, define = self._start("quick"), self._start()
        self._archive(repo, self.home / "cache" / "scratch" / build / "copy")
        self.dg.clear_registered_roots_cache()
        with mock.patch.object(self.dg, "list_repos", side_effect=AssertionError("registry read")), \
                mock.patch.object(self.dg.git_cli, "run_git_ro", side_effect=AssertionError("git ran")):
            for card in (build, quick, "t_missing"):
                self.assertIsNone(self._call(card), card)
            self.assertIsNone(self.hook(tool_name="terminal", args={}))
            self.assertIn("registry read", self._call(define)["message"])


if __name__ == "__main__":
    unittest.main()
