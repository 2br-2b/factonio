"""Unit `complete-verify-reports`: `## Prior Findings` and the Retry-round surface rule on Verify Cards, the structured
Verdict schema and the Verify handoff gate on a worker's own Code Check / Behavior Check `kanban_complete`."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import unittest
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.verification import findings_ledger as fl  # noqa: E402  (sys.path set above)
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub  # noqa: E402
from tests.test_findings_ledger import (  # noqa: E402
    BEHAVIOR_FINDING, CODE, COVERAGE, HIDDEN, REPO, SYMPTOMS, WS, _bodies, _register, _seed, card, meta, round_one,
    run, status,
)

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub
BLOCKER = ("code", "blocking")

# --- Shell: Verify Cards and the worker hook on a real Kanban board -----------------------------------------------


def _spawn(**kw: Any) -> dict[str, Any]:
    from factonio.orchestrator import spawn_verification_pair

    return spawn_verification_pair(REPO, WS, 7, unit="u1", **kw)


def _section(body: str, heading: str) -> Optional[str]:
    if f"\n{heading}\n" not in body:
        return None
    return body.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0]


def _round_two_board(builds: int) -> None:
    tasks, runs = round_one()
    if builds > 1:
        tasks.append(card("t_b2", "build", 3))
        runs["t_b2"] = [run(head_sha="2" * 40)]
    _seed(tasks, runs)


class TestVerifyCardBodies(unittest.TestCase):
    def test_first_round_cards_have_the_verdict_report_and_no_prior_findings(self):
        with isolated_hermes_home() as home:
            _register(home)
            _seed([card("t_b1", "build", 0)], {})
            res = _spawn()
            bodies = _bodies()
            for key in ("verify_code_task_id", "verify_behavior_task_id"):
                body = bodies[res[key]]
                self.assertIn("\n## Verdict Report\n", body)
                self.assertIsNone(_section(body, fl.PRIOR_FINDINGS_HEADING))
                self.assertNotIn(fl.SURFACE_RULE, body)
                self.assertIsNone(fl.parse_prior_findings_stamp(body))

    def test_retry_round_cards_list_their_own_lanes_open_findings_and_code_gets_the_surface_rule(self):
        with isolated_hermes_home() as home:
            _register(home)
            _round_two_board(builds=2)
            res = _spawn()
            code, behavior = (_bodies()[res[k]] for k in ("verify_code_task_id", "verify_behavior_task_id"))
        code_prior = _section(code, fl.PRIOR_FINDINGS_HEADING)
        assert code_prior is not None
        listed = [line for line in code_prior.splitlines() if line.startswith("`")]
        self.assertEqual([line.split("`")[1] for line in listed], ["t_code#1", "t_code#2"])
        self.assertIn("status", code_prior)
        self.assertEqual(fl.parse_prior_findings_stamp(code), {"t_code#1": BLOCKER, "t_code#2": BLOCKER})
        self.assertNotIn("t_beh#1", code)
        self.assertIn(f"blocking `code` finding with rule `{fl.SURFACE_RULE}`", code)
        beh_prior = _section(behavior, fl.PRIOR_FINDINGS_HEADING)
        assert beh_prior is not None
        self.assertEqual([line.split("`")[1] for line in beh_prior.splitlines() if line.startswith("`")], ["t_beh#1"])
        self.assertIn(f"recorded: {json.dumps(BEHAVIOR_FINDING)}", beh_prior)
        self.assertNotIn(fl.SURFACE_RULE, behavior)
        self.assertEqual(fl.parse_prior_findings_stamp(behavior), {"t_beh#1": BLOCKER})

    def test_behavior_cards_get_recorded_findings_intact_while_the_build_ledger_keeps_the_barrier(self):
        from factonio.orchestrator import spawn_build_card

        items = [BEHAVIOR_FINDING, "GET /status returns 500 instead of 200",
                 {"rule": "r", "kind": "code", "input": "GET /big", "observed": "y" * (fl.MAX_TEXT_CHARS + 300),
                  "expected": "200", "trace": "kept"}]
        tasks = [card("t_b1", "build", 0), card("t_code", "code", 1), card("t_beh", "behavior", 2)]
        with isolated_hermes_home() as home:
            _register(home, max_retries=3)
            _seed(tasks, {"t_code": [run("pass", [])], "t_beh": [run("reject", items)]})
            build_id = spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")["task_id"]
            build = _bodies()[build_id]
            res = _spawn()
            behavior, code = (_bodies()[res[k]] for k in ("verify_behavior_task_id", "verify_code_task_id"))
        prior = _section(behavior, fl.PRIOR_FINDINGS_HEADING)
        assert prior is not None
        lines = [line for line in prior.splitlines() if line.startswith("`")]
        self.assertEqual([json.loads(line.split(": recorded: ", 1)[1]) for line in lines], items)
        self.assertEqual(fl.parse_prior_findings_stamp(behavior), dict.fromkeys(("t_beh#1", "t_beh#2", "t_beh#3"),
                                                                                BLOCKER))
        self.assertNotIn("t_beh#", code)
        self.assertIn(f"`t_beh#2` (lane `behavior`, round 1, head `unknown`, kind `code`): rule: "
                      f"{fl.RULE_NOT_STATED}\n  - finding: {fl.WITHHELD_UNSTRUCTURED}", build)
        self.assertIn("[truncated: t_beh#3]", build)
        for hidden in (HIDDEN, "login.md", "curl", "GET /status", "trace", "kept", "y" * (fl.MAX_TEXT_CHARS + 1)):
            self.assertNotIn(hidden, build)

    def test_re_verifying_the_same_build_lists_prior_findings_without_the_surface_rule(self):
        with isolated_hermes_home() as home:
            _register(home)
            _round_two_board(builds=1)
            code_id = _spawn()["verify_code_task_id"]
            code = _bodies()[code_id]
        self.assertEqual(fl.parse_prior_findings_stamp(code), {"t_code#1": BLOCKER, "t_code#2": BLOCKER})
        self.assertNotIn(fl.SURFACE_RULE, code)

    def test_a_lane_whose_earlier_verdict_fixed_everything_still_gets_an_empty_section(self):
        tasks = [card("t_b1", "build", 0), card("t_code", "code", 1), card("t_code2", "code", 2)]
        runs = {"t_code": [run("reject", [CODE])],
                "t_code2": [run("pass", [], prior_findings=[status("t_code#1", "fixed")])]}
        with isolated_hermes_home() as home:
            _register(home)
            _seed(tasks, runs)
            res = _spawn()
            code, behavior = (_bodies()[res[k]] for k in ("verify_code_task_id", "verify_behavior_task_id"))
        self.assertEqual(fl.parse_prior_findings_stamp(code), {})
        section = _section(code, fl.PRIOR_FINDINGS_HEADING)
        assert section is not None
        self.assertEqual(section.rsplit("\n\n", 1)[1], "none\n")
        self.assertIsNone(_section(behavior, fl.PRIOR_FINDINGS_HEADING))

    def test_panel_lanes_carry_the_same_prior_findings(self):
        from tests.test_verify_panel import TWO_VENDORS

        with isolated_hermes_home() as home:
            _register(home)
            _round_two_board(builds=2)
            res = _spawn(rigor="high", panel_models=TWO_VENDORS)
            bodies = _bodies()
        lanes = res["panel"]["lanes"]
        self.assertEqual(len(lanes), 2)
        for lane in lanes:
            code, behavior = bodies[lane["verify_code_task_id"]], bodies[lane["verify_behavior_task_id"]]
            self.assertEqual(fl.parse_prior_findings_stamp(code), {"t_code#1": BLOCKER, "t_code#2": BLOCKER})
            self.assertEqual(fl.parse_prior_findings_stamp(behavior), {"t_beh#1": BLOCKER})
            self.assertIn(fl.SURFACE_RULE, code)

    def test_an_unreadable_board_refuses_before_any_card(self):
        with isolated_hermes_home() as home:
            _register(home)
            _seed([card("t_b1", "build", 0)], {})
            with mock.patch("factonio.orchestrator.verify_prior.query_workstream_cards",
                            return_value=("unreadable", [], {})), \
                    self.assertRaisesRegex(ValueError, "kanban.db is unreadable"):
                _spawn()
            self.assertEqual(set(_bodies()), {"t_b1"})


class TestVerifyHandoffThroughTheHook(unittest.TestCase):
    def _hook(self, stack: contextlib.ExitStack) -> Any:
        from factonio.entrypoints import agent_tools

        stack.enter_context(mock.patch.dict(os.environ, {"HERMES_PROFILE": ""}))
        for key in ("HERMES_TENANT", "HERMES_KANBAN_TASK"):
            os.environ.pop(key, None)
        return agent_tools.make_pre_tool_call_hook(None)

    @staticmethod
    def _complete(hook: Any, card_id: str, metadata: Any) -> Any:
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": card_id}):
            return hook(tool_name="kanban_complete", args={"summary": "verified", "metadata": metadata})

    def test_own_verify_cards_are_gated_and_other_cards_are_not(self):
        with contextlib.ExitStack() as stack:
            home = stack.enter_context(isolated_hermes_home())
            hook = self._hook(stack)
            _register(home)
            _round_two_board(builds=2)
            res = _spawn()
            code_id, beh_id = res["verify_code_task_id"], res["verify_behavior_task_id"]
            out = self._complete(hook, code_id, meta("reject", [CODE], [status("t_code#1", "fixed")]))
            assert out is not None
            self.assertEqual(out["action"], "block")
            self.assertTrue(out["message"].startswith(fl.VERIFY_HANDOFF_PREFIX))
            self.assertIn("`t_code#2`", out["message"])
            both = [status("t_code#1", "fixed"), status("t_code#2", "open")]
            self.assertIsNone(self._complete(hook, code_id, meta("reject", [], both)))
            self.assertIsNone(self._complete(hook, code_id, json.dumps(meta("reject", [], both))))
            self.assertEqual(self._complete(hook, code_id, "{not json")["action"], "block")
            beh = {"rule": "r", "kind": "verification", "severity": "non-blocking", **SYMPTOMS}
            out = self._complete(hook, beh_id, meta("inconclusive", [beh]))
            self.assertIn("prior_findings is missing `t_beh#1`", out["message"])
            self.assertNotIn("holdout", out["message"])
            self.assertIsNone(self._complete(hook, beh_id, meta("inconclusive", [beh], [status("t_beh#1", "fixed")])))
            self.assertIsNone(self._complete(hook, "t_b2", {"anything": True}))
            self.assertIsNone(self._complete(hook, "t_absent", None))

    def test_a_code_finding_missing_any_evidence_field_is_refused_by_the_hook(self):
        with contextlib.ExitStack() as stack:
            home = stack.enter_context(isolated_hermes_home())
            hook = self._hook(stack)
            _register(home)
            _seed([card("t_b1", "build", 0)], {})
            code_id = _spawn()["verify_code_task_id"]
            self.assertIsNone(self._complete(hook, code_id, meta("reject", [CODE])))
            bare = {k: CODE[k] for k in ("rule", "severity", "kind")}
            cases = [({k: v for k, v in CODE.items() if k != f}, [f]) for f in fl.CODE_EVIDENCE]
            cases += [({**CODE, f: bad}, [f]) for f in fl.CODE_EVIDENCE for bad in ("", " ", None, 3, ["x"])]
            for item, missing in [*cases, (bare, list(fl.CODE_EVIDENCE))]:
                with self.subTest(item=item):
                    out = self._complete(hook, code_id, meta("reject", [item]))
                    assert out is not None
                    self.assertEqual(out["action"], "block")
                    self.assertEqual(out["message"], fl.verify_handoff_message(
                        [f"findings[1].{f} must be a non-blank string" for f in missing]))

    def test_open_prior_findings_support_a_reject_only_at_their_recorded_blocking_severity(self):
        advisory = {**CODE, "severity": "non-blocking"}
        beh_advisory = {"rule": "r", "kind": "code", "severity": "non-blocking", **SYMPTOMS}
        tasks = [card("t_b1", "build", 0), card("t_code", "code", 1), card("t_beh", "behavior", 2),
                 card("t_b2", "build", 3)]
        runs = {"t_code": [run("pass", [advisory, CODE, "legacy string finding"])],
                "t_beh": [run("reject", [beh_advisory, BEHAVIOR_FINDING])]}
        with contextlib.ExitStack() as stack:
            home = stack.enter_context(isolated_hermes_home())
            hook = self._hook(stack)
            _register(home)
            _seed(tasks, runs)
            res = _spawn()
            code_id, beh_id = res["verify_code_task_id"], res["verify_behavior_task_id"]
            self.assertEqual(fl.parse_prior_findings_stamp(_bodies()[code_id]),
                             {"t_code#1": ("code", "non-blocking"), "t_code#2": BLOCKER, "t_code#3": BLOCKER})

            def reject(card_id: str, ids: list[str], opened: str, verdict: str = "reject") -> Any:
                found = [{"rule": "r", "kind": "scenario", "severity": "non-blocking", **SYMPTOMS}] \
                    if verdict == "inconclusive" else []
                prior = [status(i, "open" if i == opened else "fixed") for i in ids]
                return self._complete(hook, card_id, meta(verdict, found, prior))

            codes, behs = ["t_code#1", "t_code#2", "t_code#3"], ["t_beh#1", "t_beh#2"]
            refused = fl.verify_handoff_message(["reject needs at least one blocking code finding (new, or a "
                                                 "blocking prior one reported open)"])
            self.assertEqual(reject(code_id, codes, "t_code#1"), {"action": "block", "message": refused})
            self.assertEqual(reject(beh_id, behs, "t_beh#1"), {"action": "block", "message": refused})
            self.assertIsNone(reject(code_id, codes, "t_code#2"))
            self.assertIsNone(reject(code_id, codes, "t_code#3"))  # legacy: no recorded severity stays blocking
            self.assertIsNone(reject(beh_id, behs, "t_beh#2"))
            self.assertIsNone(reject(beh_id, behs, "t_beh#1", "inconclusive"))
            self.assertEqual(reject(beh_id, behs, "t_beh#2", "inconclusive")["action"], "block")

    def test_the_gate_fails_closed(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(isolated_hermes_home())
            hook = self._hook(stack)
            with mock.patch("factonio.entrypoints.agent_tools_verify_handoff.load_verify_card",
                            side_effect=RuntimeError("boom")):
                out = self._complete(hook, "t_x", meta("pass"))
        self.assertEqual(out["action"], "block")
        self.assertEqual(out["message"], f"{fl.VERIFY_HANDOFF_PREFIX} gate failed closed: boom")


class TestReadersKeepWorkingOnObjectFindings(unittest.TestCase):
    def test_panel_consensus_reads_object_and_legacy_string_findings(self):
        from factonio.verification.panel import aggregate_panel_verdicts

        obj = {"rule": "r", "kind": "code", "severity": "blocking", "issue": "overflow at 31", **SYMPTOMS}
        lanes = [{"status": "done", "verdict": "reject", "vendor": "anthropic", "phase": "verify-code",
                  "task_id": "t_1", "findings": [obj]},
                 {"status": "done", "verdict": "reject", "vendor": "openai", "phase": "verify-behavior",
                  "task_id": "t_2", "findings": ["legacy string finding"]}]
        res = aggregate_panel_verdicts(lanes)
        self.assertEqual(res["consensus"], "reject")
        self.assertEqual([f["item"] for f in res["findings"]], [obj, "legacy string finding"])

    def test_the_ledger_reads_gate_shaped_verdicts(self):
        tasks = [card("t_b1", "build", 0), card("t_c", "code", 1), card("t_bh", "behavior", 2)]
        runs = {"t_c": [run("reject", [CODE], coverage=COVERAGE, prior_findings=[])],
                "t_bh": [run("inconclusive", [{"rule": "r", "kind": "verification", "severity": "non-blocking",
                                               **SYMPTOMS}], coverage=COVERAGE)]}
        entries = {e["id"]: e for e in fl.build_findings_ledger(tasks, runs, [], unit="u1")["entries"]}
        self.assertEqual({k: (e["kind"], e["rule"]) for k, e in entries.items()},
                         {"t_c#1": ("code", "r"), "t_bh#1": ("verification", "r")})
        self.assertEqual(entries["t_bh#1"]["details"], SYMPTOMS)


if __name__ == "__main__":
    unittest.main()
