"""Unit `non-code-findings`: open `scenario` / `verification` findings never trigger a Build Retry, a recurring one
(`F@C`) refuses Verify before Mechanical Verification until a `verification_fix` row resolves that exact token, and
`factonio:orchestrator` states the routing (pure core, `spawn_build_card`, `spawn_verification_pair`, tool and CLI)."""

from __future__ import annotations

import sys
import unittest
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.verification import findings_ledger as fl  # noqa: E402  (sys.path set above)
from tests._mechanical_verify import skipped_mechanical_verify  # noqa: E402
from tests.test_findings_ledger import (  # noqa: E402
    NC_SCENARIO, REPO, WS, _bodies, _register, _seed, card, nc_first_round, nc_reverified, run, status,
)
from tests.test_orchestrator_unit_guards import _call_tool, _run_cli, _tools  # noqa: E402
from tests.test_retry_limit import _rows  # noqa: E402

# --- Shells on a real Kanban board and Decision Trail ---------------------------------------------------------


def _spawn_verify(tools: dict[str, Any]) -> dict[str, Any]:
    return _call_tool(tools, "factonio_spawn_verify", repo=REPO, workstream=WS, change_id="7", unit="u1")


def _log_fix(tools: dict[str, Any], *tokens: str, fix: str = "rewrote the scenario") -> dict[str, Any]:
    return _call_tool(tools, "factonio_log_decision", decision="verification_fix", workstream=WS, repo=REPO,
                      why="scenario fixed", evidence={"unit": "u1", "resolves": list(tokens), "fix": fix})


class TestBuildRefusal(unittest.TestCase):
    def test_a_retry_with_only_non_code_findings_is_refused_and_verify_still_runs(self):
        tools = _tools()
        with isolated_hermes_home() as home, \
                mock.patch("factonio.orchestrator.run_mechanical_verify", side_effect=skipped_mechanical_verify):
            _register(home, max_retries=3)
            _seed(*nc_first_round())
            before = set(_bodies())
            out = _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="Again", body="Fix", unit="u1")
            self.assertIs(out["ok"], False, out)
            self.assertIn("t_b1#1", out["error"])
            self.assertIn("never a Build Retry", out["error"])
            self.assertEqual((set(_bodies()), _rows("spawn_build")), (before, []))
            self.assertIs(_spawn_verify(tools)["ok"], True)  # a first occurrence never blocks Verify

    def test_at_the_retry_limit_the_refusal_spawns_no_assessment(self):
        from factonio.orchestrator import spawn_build_card
        from factonio.orchestrator.retry_limit import RetryLimitReached

        for kind, refused in (("scenario", ValueError), ("code", RetryLimitReached)):
            with self.subTest(kind=kind), isolated_hermes_home() as home:
                _register(home, max_retries=1)
                tasks = [card("t_i1", "build", 0), card("t_c1", "code", 1), card("t_i2", "build", 2),
                         card("t_c2", "code", 3), card("t_b2", "behavior", 4)]
                tasks[1]["parents"], tasks[3]["parents"], tasks[4]["parents"] = ("t_i1",), ("t_i2",), ("t_i2",)
                _seed(tasks, {"t_c1": [run("reject", [{"rule": "x", "kind": "code", "issue": "bad"}])],
                              "t_c2": [run("pass", [], prior_findings=[status("t_c1#1", "fixed")])],
                              "t_b2": [run("reject", [{**NC_SCENARIO, "kind": kind}])]})
                with self.assertRaises(refused) as caught:
                    spawn_build_card(REPO, WS, "Again", "Fix", unit="u1")
                self.assertIs(type(caught.exception), refused)
                self.assertEqual(len(_rows("spawn_assessment")), int(kind == "code"))

    def test_open_code_and_scenario_findings_allow_the_build_with_both_groups(self):
        from factonio.orchestrator import spawn_build_card

        tasks, runs = nc_first_round()
        runs["t_c1"] = [run("reject", [{"rule": "x", "kind": "code", "issue": "bad"}])]
        with isolated_hermes_home() as home:
            _register(home, max_retries=3)
            _seed(tasks, runs)
            task_id = spawn_build_card(REPO, WS, "Again", "Fix", unit="u1")["task_id"]
            body = _bodies()[task_id]
        open_code = body.split(f"### {fl.GROUP_OPEN_CODE}\n", 1)[1].split("\n### ", 1)[0]
        non_code = body.split(f"### {fl.GROUP_OPEN_NON_CODE}\n", 1)[1].split("\n### ", 1)[0]
        self.assertIn("`t_c1#1`", open_code)
        self.assertIn("`t_b1#1`", non_code)
        self.assertNotIn("`t_b1#1`", open_code)


class TestVerifyRefusal(unittest.TestCase):
    def test_a_recurrence_refuses_verify_until_its_exact_token_has_a_fix_record(self):
        tools = _tools()
        gate = mock.Mock(side_effect=skipped_mechanical_verify)
        with isolated_hermes_home() as home, mock.patch("factonio.orchestrator.run_mechanical_verify", gate):
            _register(home)
            _seed(*nc_reverified("open"))
            before = set(_bodies())
            out = _spawn_verify(tools)
            self.assertIs(out["ok"], False, out)
            self.assertIn("t_b1#1@t_b2", out["error"])
            self.assertEqual((gate.call_count, set(_bodies()), _rows("spawn_verify")), (0, before, []))
            self.assertIs(_log_fix(tools, "t_b1#1@t_b3", fix="x")["ok"], True)  # another token
            self.assertIs(_log_fix(tools, "t_b1#1@t_b2", fix=" ")["ok"], True)  # a blank fix
            self.assertIn("t_b1#1@t_b2", _spawn_verify(tools)["error"])
            self.assertIs(_log_fix(tools, "t_b1#1@t_b2")["ok"], True)
            self.assertIs(_spawn_verify(tools)["ok"], True)
            self.assertEqual(gate.call_count, 1)

    def test_a_new_recurrence_after_a_fix_refuses_again_through_the_cli(self):
        tools = _tools()
        gate = mock.Mock(side_effect=skipped_mechanical_verify)
        with isolated_hermes_home() as home, mock.patch("factonio.orchestrator.run_mechanical_verify", gate):
            _register(home)
            _seed(*nc_reverified("open", "open"))
            self.assertIs(_log_fix(tools, "t_b1#1@t_b2")["ok"], True)
            before = set(_bodies())
            code, out = _run_cli("verify", REPO, "--change", "7", "--workstream", WS, "--unit", "u1", "--json")
            self.assertNotEqual(code, 0, out)
            self.assertIn("t_b1#1@t_b3", out)
            self.assertNotIn("t_b1#1@t_b2", out)
            self.assertEqual((gate.call_count, set(_bodies()), _rows("mechanical_verify")), (0, before, []))

    def test_every_unresolved_token_is_listed(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home() as home:
            _register(home)
            _seed(*nc_reverified("open", "open"))
            with self.assertRaisesRegex(ValueError, r"t_b1#1@t_b2, t_b1#1@t_b3\."):
                spawn_verification_pair(REPO, WS, 7, unit="u1")

    def test_an_unreadable_trail_refuses(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home() as home:
            _register(home)
            _seed(*nc_reverified("open"))
            with mock.patch("factonio.orchestrator.verify_prior.query_decisions_in_append_order",
                            side_effect=OSError("gone")), self.assertRaisesRegex(ValueError, "trail.db is unreadable"):
                spawn_verification_pair(REPO, WS, 7, unit="u1")
            with mock.patch("factonio.orchestrator.verify_prior.query_workstream_cards",
                            return_value=("unreadable", [], {})), self.assertRaisesRegex(ValueError, "kanban.db"):
                spawn_verification_pair(REPO, WS, 7, unit="u1")


class TestOrchestratorRouting(unittest.TestCase):
    def test_the_skill_routes_non_code_findings_away_from_build_retries(self):
        text = (PLUGIN_ROOT / "skills" / "orchestrator" / "SKILL.md").read_text(encoding="utf-8")
        verify = text.split("### 4. Isolated Parallel Verify", 1)[1].split("### 5. Merge Gate", 1)[0]
        for phrase in ("non-code findings", "scenario fix (Define amendment)", "verification fix", "never a Build Retry"):
            self.assertIn(phrase, verify)


if __name__ == "__main__":
    unittest.main()
