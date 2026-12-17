"""Unit `findings-ledger`: the pure-core ledger (ids, lanes, rounds, kinds, statuses, the Behavior barrier), the generated
`## Findings Ledger` on every Retry Build Card, the complete-round precondition, the implicit Unit's Retry budget, and
the Verify handoff rules (`complete-verify-reports`; its Card and hook shell is tests/test_verify_reports.py), and the
non-code-only and recurrence rules (`non-code-findings`; shells in tests/test_non_code_findings.py)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.verification import findings_ledger as fl  # noqa: E402  (sys.path set above)
from factonio.verification.panel import summarize_unit_retries  # noqa: E402

REPO = "acme/svc"
WS = "acme-svc-ledger"
SHA1, SHA2 = "1" * 40, "2" * 40
HIDDEN = "/home/x/plugin-data/factonio/runs/ws/holdout/u1/login.md"
SKILLS = {"build": "factonio:build", "code": "factonio:verify-code", "behavior": "factonio:verify-behavior",
          "specialist": "factonio:verify-specialist"}
SPECIALIST = "- Specialist reviewer: `sec` (role=`{role}`, policy=`none`, brief=`" + "a" * 64 + "`)\n"


def card(cid: str, kind: str, n: int, *, unit: Optional[str] = "u1", status: str = "done", header: str = "",
         ) -> dict[str, Any]:
    stamp = f"- Unit: `{unit}`\n" if unit is not None else ""
    return {"id": cid, "title": f"[{kind}] {cid}", "status": status, "workstream": WS, "created_at": 100 + n,
            "skills": json.dumps([SKILLS[kind]]), "body": f"## Factonio Card\n{stamp}{header}\n## Unit\nwork\n"}


def run(verdict: Optional[str] = None, findings: Optional[list[Any]] = None, **meta: Any) -> dict[str, Any]:
    data = {**({"verdict": verdict} if verdict else {}), **({"findings": findings} if findings is not None else {}),
            **meta}
    return {"metadata": json.dumps(data), "outcome": "completed"}


def receipt(rid: str, status: str, errors: list[Any], *, unit: Optional[str] = "u1", card_id: str = "",
            head: str = SHA1) -> dict[str, Any]:
    return {"id": rid, "decision": "mechanical_verify", "card_id": card_id,
            "evidence": {"status": status, "public_errors": errors, "unit": unit, "head_sha": head}}


BEHAVIOR_FINDING = {"rule": "login works", "kind": "code", "input": "POST /login", "observed": f"see {HIDDEN}",
                    "expected": "200", "script": "curl ...", "scenario": "login.md"}


def round_one() -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    tasks = [card("t_b1", "build", 0), card("t_code", "code", 1), card("t_beh", "behavior", 2)]
    runs = {"t_b1": [run(head_sha=SHA1)],
            "t_code": [run("reject", [{"rule": "r1", "kind": "code", "location": "a.py:1", "issue": "bad"},
                                      "plain string finding"], head_sha=SHA1)],
            "t_beh": [run("reject", [BEHAVIOR_FINDING], head_sha=SHA1)]}
    return tasks, runs


def round_two() -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    tasks, runs = round_one()
    tasks += [card("t_b2", "build", 3), card("t_code2", "code", 4), card("t_beh2", "behavior", 5)]
    runs.update({
        "t_b2": [run(head_sha=SHA2)],
        "t_code2": [run("reject", [{"rule": "r3", "kind": "code", "issue": "new"}], head_sha=SHA2,
                        prior_findings=[{"id": "t_code#1", "status": "fixed"}, {"id": "t_code#2", "status": "open"}])],
        "t_beh2": [run("pass", [], head_sha=SHA2)],
    })
    return tasks, runs


def by_id(ledger: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["id"]: e for e in ledger["entries"]}


def panel_lane(cid: str, n: int, vendor: str, panel: str = "vp_abc") -> dict[str, Any]:
    return card(cid, "code", n, header=f"- Verification panel: `{panel}` (rigor=`high`, vendor=`{vendor}`, model=`m`)\n")


def status_of(tasks: list[dict[str, Any]], runs: dict[str, Any], fid: str) -> str:
    return by_id(fl.build_findings_ledger(tasks, runs, [], unit="u1"))[fid]["status"]


class TestLedgerUseCases(unittest.TestCase):
    def test_round_one_lists_every_finding_open_with_behavior_symptoms_only(self):
        ledger = fl.build_findings_ledger(*round_one(), [], unit="u1")
        entries = by_id(ledger)
        self.assertEqual(list(entries), ["t_code#1", "t_code#2", "t_beh#1"])
        self.assertEqual({e["status"] for e in entries.values()}, {"open"})
        self.assertEqual({e["kind"] for e in entries.values()}, {"code"})
        self.assertEqual({e["round"] for e in entries.values()}, {1})
        self.assertEqual({e["head_sha"] for e in entries.values()}, {SHA1})
        beh = entries["t_beh#1"]
        self.assertEqual((beh["lane"], beh["rule"]), ("behavior", "login works"))
        self.assertEqual(beh["details"], {"input": "POST /login", "observed": fl.WITHHELD_BARRIER, "expected": "200"})
        self.assertEqual(entries["t_code#1"]["details"], {"location": "a.py:1", "issue": "bad"})
        self.assertEqual(entries["t_code#2"]["details"], {"finding": "plain string finding"})
        self.assertEqual(entries["t_code#2"]["rule"], fl.RULE_NOT_STATED)
        text = fl.render_findings_ledger(ledger, retry_number=1, max_retries=3)
        for leaked in ("holdout", "login.md", "curl", "script", "scenario:"):
            self.assertNotIn(leaked, text)
        self.assertIn("Counts: open code 3, open non-code 0, fixed 0; this is Retry 1 of max_retries 3.", text)

    def test_round_two_statuses_follow_the_newest_later_verdict_of_each_lane(self):
        ledger = fl.build_findings_ledger(*round_two(), [], unit="u1")
        groups = fl.ledger_groups(ledger)
        self.assertEqual([e["id"] for e in groups[fl.GROUP_OPEN_CODE]], ["t_code#2", "t_code2#1"])
        self.assertEqual([e["id"] for e in groups[fl.GROUP_FIXED]], ["t_code#1", "t_beh#1"])
        self.assertEqual(groups[fl.GROUP_OPEN_NON_CODE], [])
        self.assertEqual(by_id(ledger)["t_code2#1"]["round"], 2)
        text = fl.render_findings_ledger(ledger, retry_number=2, max_retries=3)
        order = [text.index(f"### {g}") for g in (fl.GROUP_OPEN_CODE, fl.GROUP_OPEN_NON_CODE, fl.GROUP_FIXED)]
        self.assertEqual(order, sorted(order))
        self.assertIn(f"### {fl.GROUP_OPEN_NON_CODE}\nnone\n", text)
        self.assertIn(fl.NO_UNREQUESTED_SURFACE, text)

    def test_bare_string_and_symptomless_behavior_findings_are_withheld_with_their_id(self):
        tasks = [card("t_b1", "build", 0), card("t_beh", "behavior", 1)]
        runs = {"t_beh": [run("reject", ["scenario 3 failed at step 2", {"rule": "r", "script": "x"}])]}
        entries = by_id(fl.build_findings_ledger(tasks, runs, [], unit="u1"))
        self.assertEqual(entries["t_beh#1"]["details"], {"finding": fl.WITHHELD_UNSTRUCTURED})
        self.assertEqual(entries["t_beh#2"]["details"], {"finding": fl.WITHHELD_UNSTRUCTURED})
        self.assertEqual((entries["t_beh#2"]["rule"], entries["t_beh#1"]["round"]), ("r", 1))
        rendered = fl.render_entry(entries["t_beh#1"])
        self.assertIn("`t_beh#1` (lane `behavior`, round 1", rendered)
        self.assertNotIn("scenario 3", rendered)

    def test_unfinished_verify_cards_name_only_the_units_open_lanes(self):
        tasks, _ = round_two()
        tasks[-1] = {**tasks[-1], "status": "running"}
        tasks.append(card("t_other", "code", 9, unit="u2", status="running"))
        tasks.append(card("t_old", "code", 10, status="cancelled"))
        self.assertEqual(fl.unfinished_verify_cards(tasks, "u1"), ["t_beh2"])
        self.assertEqual(fl.unfinished_verify_cards(tasks, None), [])


class TestLedgerRules(unittest.TestCase):
    def test_kinds_fail_closed_to_code_and_route_non_code_to_their_own_group(self):
        tasks = [card("t_b1", "build", 0), card("t_beh", "behavior", 1)]
        items = [{"kind": k, "input": "i", "observed": "o", "expected": "e"}
                 for k in ("scenario", "verification", "Scenario", None, 3)]
        ledger = fl.build_findings_ledger(tasks, {"t_beh": [run("inconclusive", items)]}, [], unit="u1")
        self.assertEqual([e["kind"] for e in ledger["entries"]], ["scenario", "verification", "code", "code", "code"])
        groups = fl.ledger_groups(ledger)
        self.assertEqual(len(groups[fl.GROUP_OPEN_NON_CODE]), 2)
        self.assertEqual(len(groups[fl.GROUP_OPEN_CODE]), 3)

    def test_a_later_reject_that_does_not_list_a_finding_keeps_it_open(self):
        tasks = [card("t_b1", "build", 0), card("t_c1", "code", 1), card("t_b2", "build", 2), card("t_c2", "code", 3),
                 card("t_b3", "build", 4), card("t_c3", "code", 5, status="blocked")]
        runs = {"t_c1": [run("reject", ["x"])], "t_c2": [run("reject", [])], "t_c3": [run("pass", [])]}
        self.assertEqual(by_id(fl.build_findings_ledger(tasks, runs, [], unit="u1"))["t_c1#1"]["status"], "open")
        runs["t_c2"] = [run("reject", [], prior_findings=[{"id": "t_c1#1", "status": "fixed"}])]
        self.assertEqual(by_id(fl.build_findings_ledger(tasks, runs, [], unit="u1"))["t_c1#1"]["status"], "fixed")

    def test_panel_lanes_decide_together_and_any_open_mark_wins(self):
        tasks = [card("t_b1", "build", 0), card("t_c1", "code", 1), card("t_b2", "build", 2),
                 panel_lane("t_p1", 3, "openai"), panel_lane("t_p2", 4, "anthropic")]
        runs = {"t_c1": [run("reject", ["x", "y"])], "t_p1": [run("pass", [])],
                "t_p2": [run("reject", [], prior_findings=[{"id": "t_c1#1", "status": "fixed"},
                                                           {"id": "t_c1#2", "status": "open"}])]}
        entries = by_id(fl.build_findings_ledger(tasks, runs, [], unit="u1"))
        self.assertEqual((entries["t_c1#1"]["status"], entries["t_c1#2"]["status"]), ("fixed", "open"))
        runs["t_p1"] = [run("pass", [], prior_findings=[{"id": "t_c1#1", "status": "open"}])]
        self.assertEqual(by_id(fl.build_findings_ledger(tasks, runs, [], unit="u1"))["t_c1#1"]["status"], "open")

    def test_a_deciding_panel_counts_its_lanes_created_before_the_findings_card(self):
        tasks = [card("t_b1", "build", 0), panel_lane("t_p1", 1, "openai"), card("t_c1", "code", 2),
                 panel_lane("t_p2", 3, "anthropic")]
        runs = {"t_c1": [run("reject", ["x"])], "t_p1": [run("pass", [])], "t_p2": [run("pass", [])]}
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "fixed")
        runs["t_p1"] = [run("pass", [], prior_findings=[{"id": "t_c1#1", "status": "open"}])]
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "open")
        runs["t_p1"] = [run("reject", [])]
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "open")
        tasks[1] = {**tasks[1], "status": "cancelled"}
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "fixed")

    def test_a_same_panel_sibling_never_decides_in_either_creation_order(self):
        for first, second in (("t_a", "t_o"), ("t_o", "t_a")):
            tasks = [card("t_b1", "build", 0), panel_lane(first, 1, "anthropic"), panel_lane(second, 2, "openai")]
            runs = {"t_a": [run("reject", [{"rule": "r", "kind": "code", "location": "a.py:1", "issue": "bad"}])],
                    "t_o": [run("pass", [], prior_findings=[{"id": "t_a#1", "status": "fixed"}])]}
            self.assertEqual(status_of(tasks, runs, "t_a#1"), "open", first)
            tasks.append(card("t_c9", "code", 3))
            runs["t_c9"] = [run("pass", [], prior_findings=[{"id": "t_a#1", "status": "fixed"}])]
            self.assertEqual(status_of(tasks, runs, "t_a#1"), "fixed", first)

    def test_re_verifying_the_same_build_decides_by_verify_card_order(self):
        for lane, header in (("code", ""), ("behavior", ""), ("specialist", SPECIALIST.format(role="required"))):
            tasks = [card("t_b1", "build", 0), card("t_old", lane, 1, header=header),
                     card("t_new", lane, 2, header=header)]
            runs = {"t_old": [run("reject", [{"rule": "r", "input": "i", "observed": "o", "expected": "e"}])],
                    "t_new": [run("pass", [], prior_findings=[{"id": "t_old#1", "status": "fixed"}])]}
            self.assertEqual(status_of(tasks, runs, "t_old#1"), "fixed", lane)
        tasks = [card("t_b1", "build", 0), card("t_old", "code", 1), panel_lane("t_n1", 2, "openai", "vp_new"),
                 panel_lane("t_n2", 3, "anthropic", "vp_new")]
        runs = {"t_old": [run("reject", ["bad"])], "t_n1": [run("pass", [])], "t_n2": [run("pass", [])]}
        self.assertEqual(status_of(tasks, runs, "t_old#1"), "fixed")

    def test_the_newest_card_decides_even_when_it_verifies_the_findings_older_build(self):
        tasks = [card("t_b1", "build", 0), card("t_old", "code", 1), card("t_b2", "build", 2),
                 card("t_new", "code", 3), {**card("t_late", "code", 4), "parents": ["t_b1"]}]
        runs = {"t_old": [run("reject", ["bad"])], "t_new": [run("pass", [])],
                "t_late": [run("reject", [], prior_findings=[{"id": "t_old#1", "status": "open"}])]}
        self.assertEqual(status_of(tasks, runs, "t_old#1"), "open")

    def test_a_late_card_verifying_an_older_build_never_fixes_a_newer_builds_finding(self):
        for lane, header in (("code", ""), ("behavior", ""), ("specialist", SPECIALIST.format(role="required"))):
            tasks = [card("t_b1", "build", 0), card("t_b2", "build", 1), card("t_new", lane, 2, header=header),
                     {**card("t_late", lane, 3, header=header), "parents": ["t_b1"]}]
            runs = {"t_new": [run("reject", [{"rule": "r", "input": "i", "observed": "o", "expected": "e"}])],
                    "t_late": [run("pass", [], prior_findings=[{"id": "t_new#1", "status": "fixed"}])]}
            ledger = fl.build_findings_ledger(tasks, runs, [], unit="u1")
            self.assertEqual(by_id(ledger)["t_new#1"]["status"], "open", lane)
            self.assertEqual([(e["id"], e["round"]) for e in ledger["entries"]], [("t_new#1", 2)], lane)

    def test_a_late_older_build_pass_leaves_a_fixed_finding_fixed(self):
        for lane in ("code", "behavior"):
            tasks = [card("t_b1", "build", 0), card("t_b2", "build", 1), card("t_new", lane, 2),
                     card("t_fix", lane, 3), {**card("t_late", lane, 4), "parents": ["t_b1"]}]
            runs = {"t_new": [run("reject", [{"rule": "r", "input": "i", "observed": "o", "expected": "e"}])],
                    "t_fix": [run("pass", [], prior_findings=[{"id": "t_new#1", "status": "fixed"}])],
                    "t_late": [run("pass", [])]}
            self.assertEqual(status_of(tasks, runs, "t_new#1"), "fixed", lane)

    def test_a_late_card_verifying_an_older_build_reopens_a_newer_builds_finding(self):
        for lane in ("code", "behavior"):
            tasks = [card("t_b1", "build", 0), card("t_b2", "build", 1), card("t_new", lane, 2),
                     card("t_fix", lane, 3), {**card("t_late", lane, 4), "parents": ["t_b1"]}]
            runs = {"t_new": [run("reject", [{"rule": "r", "input": "i", "observed": "o", "expected": "e"}])],
                    "t_fix": [run("pass", [])],
                    "t_late": [run("reject", [], prior_findings=[{"id": "t_new#1", "status": "open"}])]}
            self.assertEqual(status_of(tasks, runs, "t_new#1"), "open", lane)
            runs["t_late"] = [run("reject", [])]
            self.assertEqual(status_of(tasks, runs, "t_new#1"), "open", lane)
        tasks = [card("t_b1", "build", 0), card("t_b2", "build", 1), card("t_new", "code", 2), card("t_fix", "code", 3),
                 {**panel_lane("t_p1", 4, "openai"), "parents": ["t_b1"]},
                 {**panel_lane("t_p2", 5, "anthropic"), "parents": ["t_b1"]}]
        runs = {"t_new": [run("reject", ["bad"])], "t_fix": [run("pass", [])], "t_p1": [run("pass", [])],
                "t_p2": [run("pass", [])]}
        self.assertEqual(status_of(tasks, runs, "t_new#1"), "fixed")
        runs["t_p2"] = [run("pass", [], prior_findings=[{"id": "t_new#1", "status": "open"}])]
        self.assertEqual(status_of(tasks, runs, "t_new#1"), "open")

    def test_only_a_genuinely_later_panel_decides_a_panel_lanes_finding(self):
        tasks = [card("t_b1", "build", 0), panel_lane("t_a", 1, "anthropic"), panel_lane("t_o", 2, "openai"),
                 card("t_b2", "build", 3), panel_lane("t_a2", 4, "anthropic", "vp_new"),
                 panel_lane("t_o2", 5, "openai", "vp_new")]
        runs = {"t_a": [run("reject", ["bad"])], "t_o": [run("pass", [])], "t_a2": [run("pass", [])],
                "t_o2": [run("pass", [])]}
        self.assertEqual(status_of(tasks, runs, "t_a#1"), "fixed")
        runs["t_o2"] = [run("pass", [], prior_findings=[{"id": "t_a#1", "status": "open"}])]
        self.assertEqual(status_of(tasks, runs, "t_a#1"), "open")
        self.assertEqual(status_of(tasks[:4], runs, "t_a#1"), "open")

    def test_head_is_the_verify_cards_target_with_verdict_metadata_only_filling_a_gap(self):
        local = f"- Local branch target: `feat` (base=`main`, head=`{SHA1}`)\n"
        tasks = [card("t_b1", "build", 0), card("t_pr", "code", 1, header=f"- Expected HEAD SHA: `{SHA1}`\n"),
                 card("t_loc", "behavior", 2, header=local), card("t_old", "code", 3),
                 card("t_bad", "code", 4, header=f"- Expected HEAD SHA: `{SHA1}`\n- Expected HEAD SHA: `{SHA2}`\n")]
        runs = {"t_pr": [run("reject", ["x"], head_sha=SHA2)], "t_loc": [run("reject", [{"input": "i"}])],
                "t_old": [run("reject", ["y"])], "t_bad": [run("reject", ["z"], head_sha=SHA2)]}
        heads = {e["id"]: e["head_sha"] for e in fl.build_findings_ledger(tasks, runs, [], unit="u1")["entries"]}
        self.assertEqual(heads, {"t_pr#1": SHA1, "t_loc#1": SHA1, "t_old#1": None, "t_bad#1": SHA2})

    def test_a_verdicts_own_findings_stay_open_until_a_later_verdict(self):
        tasks = [card("t_c1", "code", 0), card("t_s1", "specialist", 1, header=SPECIALIST.format(role="required"))]
        runs = {"t_c1": [run("pass", ["non-blocking nit"])], "t_s1": [run("pass", ["advice"])]}
        ledger = fl.build_findings_ledger(tasks, runs, [], unit="u1")
        self.assertEqual([(e["id"], e["status"]) for e in ledger["entries"]], [("t_c1#1", "open"), ("t_s1#1", "open")])

    def test_newest_verdict_run_is_read_and_cards_without_a_verdict_are_skipped(self):
        tasks = [card("t_c1", "code", 0), card("t_c2", "code", 1)]
        runs = {"t_c1": [run("reject", ["old"]), run("reject", ["new"]), run(note="crash, no verdict")],
                "t_c2": [run(findings=["no verdict"])]}
        ledger = fl.build_findings_ledger(tasks, runs, [], unit="u1")
        self.assertEqual([(e["id"], e["details"]) for e in ledger["entries"]], [("t_c1#1", {"finding": "new"})])

    def test_required_specialists_only_and_fixed_by_a_later_pass_of_the_same_reviewer(self):
        tasks = [card("t_b1", "build", 0), card("t_s1", "specialist", 1, header=SPECIALIST.format(role="required")),
                 card("t_a1", "specialist", 2, header=SPECIALIST.format(role="advisory")),
                 card("t_b2", "build", 3), card("t_s2", "specialist", 4, header=SPECIALIST.format(role="required"))]
        runs = {"t_s1": [run("reject", ["leak"])], "t_a1": [run("reject", ["style"])], "t_s2": [run("pass", [])]}
        ledger = fl.build_findings_ledger(tasks, runs, [], unit="u1")
        self.assertEqual([(e["id"], e["lane"], e["status"]) for e in ledger["entries"]],
                         [("t_s1#1", "specialist:sec", "fixed")])
        self.assertEqual(fl.unfinished_verify_cards([{**tasks[2], "status": "running"}], "u1"), [])

    def test_the_newest_card_of_the_same_reviewer_decides_a_specialist_finding(self):
        req = SPECIALIST.format(role="required")
        tasks = [card("t_b1", "build", 0), card("t_b2", "build", 1), card("t_s1", "specialist", 2, header=req),
                 card("t_s2", "specialist", 3, header=req), card("t_s3", "specialist", 4, header=req)]
        runs = {"t_s1": [run("reject", ["leak"])], "t_s2": [run("pass", [])],
                "t_s3": [run("reject", [], prior_findings=[{"id": "t_s1#1", "status": "fixed"}])]}
        self.assertEqual(status_of(tasks, runs, "t_s1#1"), "open")
        tasks[4] = {**tasks[4], "parents": ["t_b1"]}
        self.assertEqual(status_of(tasks, runs, "t_s1#1"), "open")
        runs["t_s3"] = [run("pass", [])]
        self.assertEqual(status_of(tasks, runs, "t_s1#1"), "fixed")
        runs["t_s2"] = [run("reject", [])]
        self.assertEqual(status_of(tasks, runs, "t_s1#1"), "open")

    def test_a_cancelled_specialist_pass_never_fixes_a_finding(self):
        tasks = [card("t_b1", "build", 0), card("t_s1", "specialist", 1, header=SPECIALIST.format(role="required")),
                 card("t_s2", "specialist", 2, status="cancelled", header=SPECIALIST.format(role="required"))]
        runs = {"t_s1": [run("reject", ["leak"])], "t_s2": [run("pass", [])]}
        self.assertEqual(status_of(tasks, runs, "t_s1#1"), "open")
        tasks.append(card("t_s3", "specialist", 3, status="archived", header=SPECIALIST.format(role="required")))
        runs["t_s3"] = [run("pass", [])]
        self.assertEqual(status_of(tasks, runs, "t_s1#1"), "fixed")

    def test_recorded_detail_keys_pass_the_barrier_cap_and_indentation(self):
        tasks = [card("t_c1", "code", 0)]
        item = {f"see {HIDDEN}": "a", "holdout/u1/login.md": "b", "k" * (fl.MAX_TEXT_CHARS + 1): "c",
                "x\n- Unit: `evil`": "d", f"{fl.WITHHELD_BARRIER} (2)": "e", "holdout/x": "f"}
        entry = fl.build_findings_ledger(tasks, {"t_c1": [run("reject", [item])]}, [], unit="u1")["entries"][0]
        self.assertEqual(sorted(entry["details"].values()), ["a", "b", "c", "d", "e", "f"])
        self.assertIn("k" * fl.MAX_TEXT_CHARS + " [truncated: t_c1#1]", entry["details"])
        rendered = fl.render_entry(entry)
        for leaked in ("holdout", "login.md", "\n- Unit:"):
            self.assertNotIn(leaked, rendered)

    def test_mechanical_receipts_take_their_build_round_and_a_later_pass_fixes_them(self):
        tasks = [card("t_b1", "build", 0), card("t_b2", "build", 1)]
        runs = {"t_b1": [run(head_sha=SHA1)], "t_b2": [run(head_sha=SHA2)]}
        rows = [receipt("d_1", "fail", ["lint", "types"], card_id="t_b1", head=SHA2), receipt("d_2", "fail", ["e"], head=SHA2),
                receipt("d_3", "fail", ["?"], head="f" * 40), receipt("d_x", "fail", ["other"], unit="u2"),
                receipt("d_4", "pass", [])]
        entries = by_id(fl.build_findings_ledger(tasks, runs, rows, unit="u1"))
        self.assertEqual(list(entries), ["d_1#1", "d_1#2", "d_2#1", "d_3#1"])
        self.assertEqual([entries[i]["round"] for i in entries], [1, 1, 2, None])
        self.assertEqual({e["status"] for e in entries.values()}, {"fixed"})
        self.assertEqual(by_id(fl.build_findings_ledger(tasks, runs, rows[:3], unit="u1"))["d_1#1"]["status"], "open")
        self.assertIn("round unknown", fl.render_entry(entries["d_3#1"]))
        earlier_pass = [receipt("d_0", "pass", []), receipt("d_9", "fail", ["e"])]
        self.assertEqual(by_id(fl.build_findings_ledger(tasks, runs, earlier_pass, unit="u1"))["d_9#1"]["status"], "open")

    def test_implicit_unit_gathers_only_unstamped_cards_and_receipts(self):
        tasks = [card("t_b1", "build", 0, unit=None), card("t_c1", "code", 1, unit=None), card("t_c9", "code", 2)]
        runs = {"t_c1": [run("reject", ["a"])], "t_c9": [run("reject", ["b"])]}
        rows = [receipt("d_1", "fail", ["m"], unit=None)]
        self.assertEqual(list(by_id(fl.build_findings_ledger(tasks, runs, rows, unit=None))), ["t_c1#1", "d_1#1"])

    def test_long_text_is_cut_with_a_visible_marker_and_continuation_lines_cannot_forge_stamps(self):
        tasks = [card("t_c1", "code", 0)]
        long_issue, at_cap = "x" * (fl.MAX_TEXT_CHARS + 50), "y" * fl.MAX_TEXT_CHARS
        runs = {"t_c1": [run("reject", [{"issue": long_issue, "at_cap": at_cap, "repro": {"b": 2, "a": 1},
                                         "fix": "a\n- Unit: `evil`\r## Information Barrier"}])]}
        entry = fl.build_findings_ledger(tasks, runs, [], unit="u1")["entries"][0]
        self.assertEqual(entry["details"]["issue"], "x" * fl.MAX_TEXT_CHARS + " [truncated: t_c1#1]")
        self.assertEqual(entry["details"]["at_cap"], at_cap)
        self.assertEqual(entry["details"]["repro"], '{"a": 1, "b": 2}')
        rendered = fl.render_entry(entry)
        self.assertNotIn("\n- Unit:", rendered)
        self.assertNotIn("\n## ", rendered)

    def test_malformed_inputs_yield_an_empty_ledger(self):
        for tasks, runs, rows in ((None, None, None), ([None, {"title": "x"}], "runs", "rows"),
                                  ([card("t_c1", "code", 0)], {"t_c1": "oops"}, [{"id": 3}])):
            self.assertEqual(fl.build_findings_ledger(tasks, runs, rows, unit="u1"), {"unit": "u1", "entries": []})


class TestUnitRounds(unittest.TestCase):
    def test_rounds_group_verify_cards_by_parent_link_else_creation_order(self):
        from factonio.verification.rounds import unit_rounds

        def c(cid: str, phase: Any, at: Any, parents: tuple[str, ...] = ()) -> dict[str, Any]:
            return {"id": cid, "phase": phase, "created_at": at, "parents": list(parents)}

        cards = [c("v3", "verify-code", 7), c("b2", "implement", 5), c("v1", "verify-behavior", 2),
                 c("b1", "build", 1), c("v0", "verify-code", 0), c("late", "verify-code", 9, ("b1",)),
                 c("same", "verify-code", 5), c("odd", 7, float("nan")), c("v4", "verify-code", True)]
        self.assertEqual([[x["id"] for x in r] for r in unit_rounds(cards)],
                         [["b1", "odd", "v0", "v4", "v1", "late"], ["b2", "same", "v3"]])
        self.assertEqual(unit_rounds([c("v", "verify-code", 2), c("u", None, 1)]),
                         [[c("u", None, 1), c("v", "verify-code", 2)]])
        self.assertEqual(unit_rounds([]), [])


class TestImplicitUnitRetrySummary(unittest.TestCase):
    def test_switch_groups_unstamped_builds_and_leaves_stamped_units_identical(self):
        tasks = [card("t_a", "build", 0), card("t_n1", "build", 1, unit=None), card("t_n2", "build", 2, unit=None)]
        runs = {"t_a": [{}, {}]}
        legacy = summarize_unit_retries(tasks, runs, max_retries=3)
        implicit = summarize_unit_retries(tasks, runs, max_retries=3, implicit_unit=True)
        self.assertEqual(list(legacy["by_unit"]), ["u1"])
        self.assertEqual(implicit["by_unit"]["u1"], legacy["by_unit"]["u1"])
        self.assertEqual(implicit["by_unit"][None]["executions"], 2)
        self.assertEqual(implicit["by_unit"][None]["unit"], None)
        self.assertEqual(summarize_unit_retries(tasks, runs, max_retries=3, implicit_unit=1)["by_unit"].keys(),
                         legacy["by_unit"].keys())


class TestNewestRoundEvidence(unittest.TestCase):
    """What the Retry limit may assess: the Unit's Build Cards and whether its newest round has any evidence."""

    def test_unit_builds_are_the_units_build_cards_in_card_order_archived_too(self):
        tasks = [card("t_b2", "build", 3, status="archived"), card("t_b1", "build", 0), card("t_c", "code", 1),
                 card("t_x", "build", 2, unit="other"), card("t_n", "build", 4, unit=None)]
        self.assertEqual([c["id"] for c in fl.unit_builds(tasks, "u1")], ["t_b1", "t_b2"])
        self.assertEqual([c["id"] for c in fl.unit_builds(tasks, None)], ["t_n"])
        self.assertEqual(fl.unit_builds(None, "u1"), [])

    def test_only_a_completed_verdict_or_receipt_of_the_newest_round_counts(self):
        tasks, runs = round_one()
        self.assertTrue(fl.newest_round_has_evidence(tasks, runs, [], unit="u1"))
        self.assertFalse(fl.newest_round_has_evidence(tasks, runs, [], unit="other"))
        running = [{**t, "status": "running"} if t["id"] != "t_b1" else t for t in tasks]
        self.assertFalse(fl.newest_round_has_evidence(running, runs, [], unit="u1"))
        newer = [*tasks, card("t_b2", "build", 3)]
        self.assertFalse(fl.newest_round_has_evidence(newer, runs, [], unit="u1"))
        self.assertTrue(fl.newest_round_has_evidence(newer, runs, [receipt("d_1", "fail", ["x"], card_id="t_b2", head=SHA2)],
                                                     unit="u1"))
        for other in (receipt("d_2", "fail", ["x"], card_id="t_b1"), receipt("d_3", "fail", ["x"], card_id="t_b2",
                                                                              unit="other")):
            with self.subTest(receipt=other["id"]):
                self.assertFalse(fl.newest_round_has_evidence(newer, runs, [other], unit="u1"))
        self.assertFalse(fl.newest_round_has_evidence(tasks[1:], runs, [], unit="u1"))  # no Build: nothing to assess
        self.assertFalse(fl.newest_round_has_evidence(tasks, None, None, unit="u1"))


def tied(cid: str, kind: str, seq: Optional[int], *, header: str = "", parents: tuple[str, ...] = ()) -> dict[str, Any]:
    """A card created at the same second as every other `tied` card; ``seq`` is its Kanban rowid."""
    return {**card(cid, kind, 0, header=header), **({"seq": seq} if seq is not None else {}), "parents": list(parents)}


def tied_older_build_pass(lane: str, *, seqs: bool = True) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Builds ``t_z_old`` then ``t_a_new`` (ids sort the other way), a finding on the newer Build, then a late pass
    linked to the older Build that marks it fixed; all created in the same second."""
    header = SPECIALIST.format(role="required") if lane == "specialist" else ""
    s = (lambda n: n) if seqs else (lambda n: None)
    tasks = [tied("t_z_old", "build", s(1)), tied("t_a_new", "build", s(2)),
             tied("t_m_find", lane, s(3), header=header, parents=("t_a_new",)),
             tied("t_b_late", lane, s(4), header=header, parents=("t_z_old",))]
    runs = {"t_m_find": [run("reject", [{"rule": "r", "input": "i", "observed": "o", "expected": "e"}])],
            "t_b_late": [run("pass", [], prior_findings=[{"id": "t_m_find#1", "status": "fixed"}])]}
    return tasks, runs


class TestTiedCreationTimes(unittest.TestCase):
    def test_equal_timestamps_order_cards_by_board_insertion_not_card_id(self):
        for lane in ("code", "behavior", "specialist"):
            tasks, runs = tied_older_build_pass(lane)
            for order in (tasks, tasks[::-1]):
                ledger = fl.build_findings_ledger(order, runs, [], unit="u1")
                self.assertEqual([(e["id"], e["round"], e["status"]) for e in ledger["entries"]],
                                 [("t_m_find#1", 2, "open")], lane)

    def test_without_rowids_equal_timestamps_keep_the_board_reads_input_order(self):
        for lane in ("code", "behavior", "specialist"):
            self.assertEqual(status_of(*tied_older_build_pass(lane, seqs=False), "t_m_find#1"), "open", lane)

    def test_equal_timestamp_verify_cards_decide_in_insertion_order(self):
        tasks = [tied("t_z_b1", "build", 1), tied("t_y_old", "code", 2), tied("t_a_new", "code", 3)]
        runs = {"t_y_old": [run("reject", ["bad"])],
                "t_a_new": [run("pass", [], prior_findings=[{"id": "t_y_old#1", "status": "fixed"}])]}
        later_reject = {"t_a_new": [run("reject", ["bad"])],
                        "t_y_old": [run("pass", [], prior_findings=[{"id": "t_a_new#1", "status": "fixed"}])]}
        for order in (tasks, tasks[::-1]):
            self.assertEqual(status_of(order, runs, "t_y_old#1"), "fixed")
            self.assertEqual(status_of(order, later_reject, "t_a_new#1"), "open")

    def test_unit_rounds_break_timestamp_ties_by_rowid(self):
        from factonio.verification.rounds import unit_rounds

        cards = [{"id": "a_new", "phase": "build", "created_at": 5, "seq": 2},
                 {"id": "z_old", "phase": "build", "created_at": 5, "seq": 1},
                 {"id": "b_ver", "phase": "verify-code", "created_at": 5, "seq": 3}]
        self.assertEqual([[c["id"] for c in r] for r in unit_rounds(cards)], [["z_old"], ["a_new", "b_ver"]])


class TestBehaviorBasenameBarrier(unittest.TestCase):
    FIELDS = ("rule", "input", "observed", "expected")

    def _entry(self, item: dict[str, Any], **kw: Any) -> dict[str, Any]:
        tasks = [card("t_b1", "build", 0), card("t_beh", "behavior", 1)]
        return by_id(fl.build_findings_ledger(tasks, {"t_beh": [run("reject", [item])]}, [], unit="u1", **kw))["t_beh#1"]

    def _shown(self, entry: dict[str, Any]) -> dict[str, str]:
        return {"rule": entry["rule"], **entry["details"]}

    def test_a_restricted_scenario_basename_is_withheld_standalone_or_in_prose(self):
        item = {"rule": "checkout-flow.md", "input": "ran Checkout-Flow.md step 2", "observed": "checkout-flow.md fails",
                "expected": "as in checkout-flow.md: 200", "kind": "code"}
        entry = self._entry(item, restricted_names=["checkout-flow.md", "other.md"])
        self.assertEqual(self._shown(entry), dict.fromkeys(self.FIELDS, fl.WITHHELD_BARRIER))
        rendered = fl.render_entry(entry)
        self.assertNotIn("checkout-flow", rendered.lower())
        clean = self._entry({**item, "rule": "login works", "input": "POST /login"}, restricted_names=["checkout-flow.md"])
        self.assertEqual((clean["rule"], clean["details"]["input"]), ("login works", "POST /login"))

    def test_a_basename_of_a_hidden_path_named_in_the_finding_is_withheld_everywhere(self):
        item = {"scenario": "holdout/u1/cart.md", "rule": "cart.md", "input": "run cart.md", "observed": "cart.md broke",
                "expected": "cart.md passes"}
        self.assertEqual(self._shown(self._entry(item)), dict.fromkeys(self.FIELDS, fl.WITHHELD_BARRIER))
        deep: Any = ["holdout/u1/deep.md"]
        for _ in range(50):
            deep = {"k": [deep]}
        item = {"meta": deep, "rule": "r", "input": "i", "observed": "deep.md broke", "expected": "e"}
        self.assertEqual(self._entry(item)["details"]["observed"], fl.WITHHELD_BARRIER)
        item = {"script": f"bash {HIDDEN}", "rule": "r", "input": "i", "observed": "see LOGIN.md", "expected": "e"}
        self.assertEqual(self._shown(self._entry(item)),
                         {"rule": "r", "input": "i", "observed": fl.WITHHELD_BARRIER, "expected": "e"})

    def test_an_unknown_restricted_listing_withholds_every_behavior_field(self):
        item = {"rule": "r", "input": "i", "observed": "o", "expected": "e"}
        self.assertEqual(self._shown(self._entry(item, restricted_names=None)),
                         dict.fromkeys(self.FIELDS, fl.WITHHELD_BARRIER))
        self.assertEqual(self._shown(self._entry(item)), dict(zip(self.FIELDS, "rioe", strict=True)))
        self.assertEqual(self._shown(self._entry(item, restricted_names=["", "  ", "holdout"])),
                         dict(zip(self.FIELDS, "rioe", strict=True)))


# --- Shell: `spawn_build_card` on a real Kanban board -------------------------------------------------------------


def _register(home: Path, **kw: Any) -> None:
    """Register the repository on an installed board whose Workstream ``WS`` has its start entry (Factonio creates
    no Card for a Workstream whose Cards have no Decision Trail history)."""
    from hermes_cli.kanban_db_connect import connect_closing

    from factonio import trail
    from factonio.repos import add_repo

    local = home / "dev" / "svc"
    (local / ".git").mkdir(parents=True, exist_ok=True)
    add_repo(REPO, local_path=str(local), clone=False, inspect_remote=False, **kw)
    with connect_closing(db_path=_board()):
        pass
    trail.log_decision("start_workstream", workstream=WS, repo_slug=REPO, phase="define", result="spawned")


def _board() -> Path:
    return Path(os.environ["HERMES_KANBAN_DB"])


def _seed(tasks: list[dict[str, Any]], runs: dict[str, list[dict[str, Any]]]) -> None:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(db_path=_board()) as conn:
        for t in tasks:
            conn.execute("INSERT INTO tasks (id, title, body, assignee, status, tenant, skills, created_at) "
                         "VALUES (?, ?, ?, 'factonio', ?, ?, ?, ?)",
                         (t["id"], t["title"], t["body"], t["status"], WS, t["skills"], t["created_at"]))
            for r in runs.get(t["id"], []):
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, error, "
                             "metadata) VALUES (?, 'factonio', ?, ?, ?, ?, ?, ?)",
                             (t["id"], r["outcome"], t["created_at"], t["created_at"] + 1, r["outcome"],
                              r.get("error"), r["metadata"]))
            for parent in t.get("parents", ()):
                conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, t["id"]))


def _bodies() -> dict[str, str]:
    with contextlib.closing(sqlite3.connect(_board())) as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT id, body FROM tasks")}


def _spawn_rows() -> list[dict[str, Any]]:
    from factonio import trail

    return [r for r in trail.query_decisions(workstream=WS, limit=500) if r["decision"] == "spawn_build"]


class TestRetryBuildCards(unittest.TestCase):
    def test_first_build_has_no_ledger_and_each_retry_gets_the_full_generated_ledger(self):
        from factonio import trail
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home() as home:
            _register(home, max_retries=3)
            first = spawn_build_card(REPO, f"{WS}-new", "Unit", "Do it", unit="u1")
            self.assertNotIn(fl.LEDGER_HEADING, _bodies()[first["task_id"]])
            _seed(*round_two())
            trail.log_decision("mechanical_verify", workstream=WS, repo_slug=REPO, phase="verify", card_id="t_b2",
                               evidence={"status": "fail", "public_errors": ["ruff failed"], "unit": "u1",
                                         "head_sha": SHA2}, result="fail", why="mv")
            res = spawn_build_card(REPO, WS, "Unit", "Fix the rest", unit="u1")
            body = _bodies()[res["task_id"]]
            ledger = body[body.index(fl.LEDGER_HEADING):]
            self.assertIn("this is Retry 2 of max_retries 3", ledger)
            self.assertIn("open code 3, open non-code 0, fixed 2", ledger)
            open_code = ledger.split(f"### {fl.GROUP_OPEN_CODE}", 1)[1].split("\n### ", 1)[0]
            for fid in ("`t_code#2`", "`t_code2#1`", "#1` (lane `mechanical`, round 2"):
                self.assertIn(fid, open_code)
            self.assertIn(fl.NO_UNREQUESTED_SURFACE, body)
            self.assertNotIn("holdout", ledger)
            self.assertNotIn(HIDDEN, body)
            self.assertNotIn("login.md", body)

    def test_retry_is_refused_while_a_verify_card_of_the_unit_is_unfinished(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home() as home:
            _register(home, max_retries=3)
            tasks, runs = round_two()
            tasks[-1] = {**tasks[-1], "status": "running"}
            _seed(tasks, runs)
            before = set(_bodies())
            with self.assertRaisesRegex(ValueError, r"still unfinished: t_beh2\."):
                spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")
            self.assertEqual(set(_bodies()), before)
            self.assertEqual(_spawn_rows(), [])

    def test_a_late_verify_card_keeps_the_round_of_the_build_it_is_linked_to(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home() as home:
            _register(home, max_retries=3)
            _seed([card("t_b1", "build", 0), card("t_b2", "build", 1), card("t_new", "code", 2),
                   {**card("t_late", "code", 3), "parents": ["t_b1"]}],
                  {"t_new": [run("reject", ["broken"])], "t_late": [run("reject", ["stale"])]})
            task_id = spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")["task_id"]
            body = _bodies()[task_id]
            self.assertIn("`t_late#1` (lane `code`, round 1", body)
            self.assertIn("`t_new#1` (lane `code`, round 2", body)

    def test_tied_timestamp_retry_keeps_a_newer_builds_finding_open(self):
        from factonio.orchestrator import spawn_build_card

        for lane in ("code", "behavior", "specialist"):
            with self.subTest(lane=lane), isolated_hermes_home() as home:
                _register(home, max_retries=3)
                _seed(*tied_older_build_pass(lane))  # inserted oldest first: rowid is the true creation order
                task_id = spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")["task_id"]
                body = _bodies()[task_id]
                ledger = body[body.index(fl.LEDGER_HEADING):]
                self.assertIn("Counts: open code 1, open non-code 0, fixed 0;", ledger)
                open_code = ledger.split(f"### {fl.GROUP_OPEN_CODE}", 1)[1].split("\n### ", 1)[0]
                self.assertIn("`t_m_find#1` (lane `", open_code)
                self.assertIn(", round 2,", open_code)

    def test_retry_ledger_withholds_a_restricted_scenario_basename(self):
        from factonio.config.config import holdout_dir_path
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home() as home:
            _register(home, max_retries=3)
            (holdout_dir_path(WS) / "u1").mkdir()
            (holdout_dir_path(WS) / "u1" / "checkout-flow.md").write_text("hidden\n", encoding="utf-8")
            finding = {"rule": "checkout-flow.md", "kind": "code", "input": "step 2 of checkout-flow.md",
                       "observed": "checkout-flow.md", "expected": "checkout-flow.md passes"}
            _seed([card("t_b1", "build", 0), card("t_beh", "behavior", 1)], {"t_beh": [run("reject", [finding])]})
            task_id = spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")["task_id"]
            body = _bodies()[task_id]
            self.assertNotIn("checkout-flow", body)
            self.assertIn(f"rule: {fl.WITHHELD_BARRIER}", body)
            for key in ("input", "observed", "expected"):
                self.assertIn(f"  - {key}: {fl.WITHHELD_BARRIER}", body)

    def test_restricted_names_come_from_a_read_only_listing_and_fail_closed(self):
        from factonio.orchestrator.guards import _run_dir, restricted_scenario_names

        with isolated_hermes_home() as home:
            self.assertEqual(restricted_scenario_names(WS), [])
            self.assertFalse(_run_dir(WS).exists())
            hidden = _run_dir(WS) / "holdout"
            (hidden / "u1" / "deep").mkdir(parents=True)
            for rel in ("top.md", "u1/a.md", "u1/deep/b.feature"):
                (hidden / rel).write_text("x\n", encoding="utf-8")
            self.assertEqual(restricted_scenario_names(WS), ["a.md", "b.feature", "top.md"])
            (hidden / "u1" / "link.md").symlink_to(home / "elsewhere.md")
            self.assertIsNone(restricted_scenario_names(WS))
            hidden.rename(home / "real")
            hidden.symlink_to(home / "real", target_is_directory=True)
            self.assertIsNone(restricted_scenario_names(WS))

    def test_retry_is_refused_when_the_parent_link_read_fails(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home() as home:
            _register(home, max_retries=3)
            _seed([card("t_b1", "build", 0), card("t_b2", "build", 1), card("t_new", "code", 2),
                   {**card("t_late", "code", 3), "parents": ["t_b1"]}],
                  {"t_new": [run("reject", ["broken"])], "t_late": [run("reject", ["stale"])]})
            with contextlib.closing(sqlite3.connect(_board())) as conn, conn:
                conn.execute("ALTER TABLE task_links RENAME COLUMN child_id TO kid")
            before = set(_bodies())
            with self.assertRaisesRegex(ValueError, r"kanban\.db is unreadable .*no such column"):
                spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")
            self.assertEqual(set(_bodies()), before)
            self.assertEqual(_spawn_rows(), [])

    def test_strict_parent_reads_skip_only_a_missing_link_table(self):
        from factonio.metrics import load_card_parents

        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(load_card_parents(conn, ["t_c"]), {})
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such table: task_deps"):
                load_card_parents(conn, ["t_c"], strict=True)
            conn.execute("CREATE TABLE task_deps (parent_id TEXT, child_id TEXT)")
            self.assertEqual(load_card_parents(conn, ["t_c"], strict=True), {})
            conn.execute("INSERT INTO task_deps VALUES ('t_b', 't_c')")
            self.assertEqual(load_card_parents(conn, ["t_c"], strict=True), {"t_c": ["t_b"]})
            conn.execute("CREATE TABLE task_links (parent_id TEXT, kid TEXT)")
            self.assertEqual(load_card_parents(conn, ["t_c"]), {"t_c": ["t_b"]})
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such column: child_id"):
                load_card_parents(conn, ["t_c"], strict=True)

    def test_unstamped_builds_share_the_implicit_units_retry_budget(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            _seed([card("t_n1", "build", 0, unit=None), card("t_n2", "build", 1, unit=None)], {})
            before = set(_bodies())
            with self.assertRaisesRegex(ValueError, r"implicit Unit .*Retry budget exhausted"):
                spawn_build_card(REPO, WS, "Again", "Do it")
            self.assertEqual(set(_bodies()), before)
            self.assertEqual(_spawn_rows(), [])

    def test_implicit_unit_retry_within_budget_carries_its_ledger(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home() as home:
            _register(home, max_retries=2)
            _seed([card("t_n1", "build", 0, unit=None), card("t_c", "code", 1, unit=None)],
                  {"t_c": [run("reject", ["broken"])]})
            task_id = spawn_build_card(REPO, WS, "Again", "Do it")["task_id"]
            body = _bodies()[task_id]
            self.assertIn("this is Retry 1 of max_retries 2", body)
            self.assertIn("`t_c#1`", body)


# Runs that spend no Retry: a dispatcher quota wall, an operator's manual reclaim, a terminal provider refusal.
UNBUDGETED_RUNS = {
    "rate_limited": {"outcome": "rate_limited", "metadata": "{}"},
    "manual_reclaim": {"outcome": "reclaimed", "error": "manual_reclaim: operator", "metadata": "{}"},
    "provider_refused": {"outcome": "crashed", "metadata": "{}",
                         "error": "pid 42 exited on a terminal provider error (exit 78): refused"},
}


class TestRetryGuaranteesWithoutBudgetedRuns(unittest.TestCase):
    """The guarantees hold whenever the Unit has an earlier Build Card (archived or not), whatever Retry budget it spent."""

    def _earlier_build(self, outcome: str, verify_status: str,
                       build_status: str = "ready") -> tuple[list[dict[str, Any]], dict[str, Any]]:
        tasks = [card("t_b1", "build", 0, status=build_status), card("t_c", "code", 1, status=verify_status)]
        runs = {"t_b1": [UNBUDGETED_RUNS[outcome]],
                **({"t_c": [run("reject", ["broken"])]} if verify_status == "done" else {})}
        return tasks, runs

    def test_the_unit_already_has_a_build_whatever_its_runs_spent(self):
        for outcome in UNBUDGETED_RUNS:
            with self.subTest(outcome=outcome):
                tasks, runs = self._earlier_build(outcome, "done")
                entry = summarize_unit_retries(tasks, runs, implicit_unit=True)["by_unit"]["u1"]
                self.assertEqual(entry["executions"], 0)  # Retry budget accounting is unchanged
                self.assertTrue(fl.has_build_card(tasks, "u1"))
        self.assertTrue(fl.has_build_card([card("t_b1", "build", 0, status="archived")], "u1"))
        self.assertFalse(fl.has_build_card([card("t_b1", "build", 0, unit="u2")], "u1"))
        self.assertFalse(fl.has_build_card([card("t_c", "code", 0)], "u1"))
        self.assertTrue(fl.has_build_card([card("t_b1", "build", 0, status="cancelled")], "u1"))

    def test_another_build_is_refused_while_the_units_verify_is_running(self):
        from factonio.orchestrator import spawn_build_card

        for outcome in UNBUDGETED_RUNS:
            with self.subTest(outcome=outcome), isolated_hermes_home() as home:
                _register(home, max_retries=3)
                _seed(*self._earlier_build(outcome, "running"))
                before = set(_bodies())
                with self.assertRaisesRegex(ValueError, r"still unfinished: t_c\."):
                    spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")
                self.assertEqual(set(_bodies()), before)
                self.assertEqual(_spawn_rows(), [])

    def test_with_verify_done_the_new_build_carries_the_findings_ledger(self):
        from factonio.orchestrator import spawn_build_card

        for outcome in UNBUDGETED_RUNS:
            with self.subTest(outcome=outcome), isolated_hermes_home() as home:
                _register(home, max_retries=3)
                _seed(*self._earlier_build(outcome, "done"))
                task_id = spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")["task_id"]
                body = _bodies()[task_id]
                ledger = body[body.index(fl.LEDGER_HEADING):]
                self.assertIn("open code 1, open non-code 0, fixed 0; this is Retry 0 of max_retries 3", ledger)
                self.assertIn("`t_c#1` (lane `code`, round 1", ledger)

    def test_with_every_earlier_build_archived_a_running_verify_still_refuses_another_build(self):
        from factonio.orchestrator import spawn_build_card

        for outcome in UNBUDGETED_RUNS:
            with self.subTest(outcome=outcome), isolated_hermes_home() as home:
                _register(home, max_retries=3)
                _seed(*self._earlier_build(outcome, "running", build_status="archived"))
                before = set(_bodies())
                with self.assertRaisesRegex(ValueError, r"still unfinished: t_c\.$"):
                    spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")
                self.assertEqual(set(_bodies()), before)
                self.assertEqual(_spawn_rows(), [])

    def test_with_every_earlier_build_archived_and_verify_done_the_new_build_carries_the_ledger(self):
        from factonio.orchestrator import spawn_build_card

        for outcome in UNBUDGETED_RUNS:
            with self.subTest(outcome=outcome), isolated_hermes_home() as home:
                _register(home, max_retries=3)
                _seed(*self._earlier_build(outcome, "done", build_status="archived"))
                task_id = spawn_build_card(REPO, WS, "Unit", "Fix", unit="u1")["task_id"]
                body = _bodies()[task_id]
                self.assertIn(fl.LEDGER_HEADING, body)
                ledger = body[body.index(fl.LEDGER_HEADING):]
                self.assertIn("open code 1, open non-code 0, fixed 0; this is Retry 0 of max_retries 3", ledger)
                self.assertIn("`t_c#1` (lane `code`, round 1", ledger)
                self.assertIn(fl.NO_UNREQUESTED_SURFACE, body)



class TestExplicitVerdictRuns(unittest.TestCase):
    """A Card's Verdict is its newest run carrying explicit verdict metadata; an outcome-only run never replaces it."""

    def test_a_newer_outcome_only_run_never_erases_an_earlier_explicit_reject(self):
        tasks = [card("t_b1", "build", 0), card("t_c1", "code", 1)]
        for outcome in ("inconclusive", "changes_requested", "crashed", "completed"):
            for later_meta in ("{}", "", json.dumps({"verdict": ""}), json.dumps({"findings": ["shadow"]})):
                with self.subTest(outcome=outcome, later_meta=later_meta):
                    runs = {"t_c1": [run("reject", [{"rule": "r1", "issue": "bad"}, "second"]),
                                     {"metadata": later_meta, "outcome": outcome}]}
                    entries = fl.build_findings_ledger(tasks, runs, [], unit="u1")["entries"]
                    self.assertEqual([(e["id"], e["status"], e["details"]) for e in entries],
                                     [("t_c1#1", "open", {"issue": "bad"}), ("t_c1#2", "open", {"finding": "second"})])

    def test_a_newer_explicit_verdict_still_replaces_an_older_one(self):
        tasks = [card("t_c1", "code", 0)]
        runs = {"t_c1": [run("reject", ["old"]), {"metadata": "{}", "outcome": "inconclusive"},
                         run("reject", ["new"]), {"metadata": "{}", "outcome": "changes_requested"}]}
        entries = fl.build_findings_ledger(tasks, runs, [], unit="u1")["entries"]
        self.assertEqual([(e["id"], e["details"]) for e in entries], [("t_c1#1", {"finding": "new"})])

    def test_an_outcome_only_run_never_turns_an_explicit_pass_into_an_open_decider(self):
        tasks = [card("t_b1", "build", 0), card("t_c1", "code", 1), card("t_b2", "build", 2), card("t_c2", "code", 3)]
        runs = {"t_c1": [run("reject", ["bad"])],
                "t_c2": [run("pass", []), {"metadata": "{}", "outcome": "changes_requested"}]}
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "fixed")

    def test_without_any_explicit_metadata_the_newest_outcome_still_decides(self):
        tasks = [card("t_b1", "build", 0), card("t_c1", "code", 1), card("t_b2", "build", 2), card("t_c2", "code", 3)]
        runs = {"t_c1": [run("reject", ["bad"])], "t_c2": [run("pass", [])]}
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "fixed")
        runs["t_c2"] = [{"metadata": "{}", "outcome": "completed"}, {"metadata": "{}", "outcome": "changes_requested"}]
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "open")
        runs["t_c2"] = [{"metadata": "{}", "outcome": "changes_requested"}, {"metadata": "{}", "outcome": "completed"}]
        self.assertEqual(status_of(tasks, runs, "t_c1#1"), "open")
        runs["t_c2"] = [{"metadata": json.dumps({"findings": ["outcome-only"]}), "outcome": "changes_requested"}]
        self.assertEqual(by_id(fl.build_findings_ledger(tasks, runs, [], unit="u1"))["t_c2#1"]["details"],
                         {"finding": "outcome-only"})


class TestMechanicalReceiptsInTrailOrder(unittest.TestCase):
    """`mechanical_receipts` orders legacy and current receipts by Decision Trail append order (rowid), never `ts`."""

    def _append(self, rows: list[tuple[str, str, list[str]]], stamps: list[str]) -> list[str]:
        from factonio import trail

        with mock.patch("factonio.trail.decisions.now_iso", side_effect=stamps):  # the trail's own clock
            return [trail.log_decision(name, workstream=WS, repo_slug=REPO, phase="verify", card_id="t_b1", why="mv",
                                       evidence={"status": status, "public_errors": errors, "unit": "u1",
                                                 "head_sha": SHA1}, result=status)["id"]
                    for name, status, errors in rows]

    def _ledger(self) -> tuple[list[str], dict[str, dict[str, Any]]]:
        from factonio.orchestrator.guards import mechanical_receipts

        receipts = mechanical_receipts(WS)
        tasks = [card("t_b1", "build", 0)]
        ledger = fl.build_findings_ledger(tasks, {"t_b1": [run(head_sha=SHA1)]}, receipts, unit="u1")
        return [r["id"] for r in receipts], by_id(ledger)

    def test_a_tied_legacy_pass_appended_first_never_fixes_a_newer_current_failure(self):
        tie = "2026-01-01T00:00:00+00:00"
        with isolated_hermes_home():
            ids = self._append([("deterministic_verify", "pass", []), ("mechanical_verify", "fail", ["ruff"])],
                               [tie, tie])
            order, entries = self._ledger()
            self.assertEqual(order, ids)
            self.assertEqual(entries[f"{ids[1]}#1"]["status"], "open")

    def test_append_order_wins_over_a_skewed_timestamp(self):
        with isolated_hermes_home():
            ids = self._append([("mechanical_verify", "fail", ["ruff"]), ("deterministic_verify", "pass", []),
                                ("mechanical_verify", "fail", ["types"])],
                               ["2026-01-01T00:00:03+00:00", "2026-01-01T00:00:01+00:00",
                                "2026-01-01T00:00:02+00:00"])
            order, entries = self._ledger()
            self.assertEqual(order, ids)
            self.assertEqual((entries[f"{ids[0]}#1"]["status"], entries[f"{ids[2]}#1"]["status"]), ("fixed", "open"))

    def test_other_workstreams_and_decisions_are_left_out_and_an_unreadable_trail_fails_closed(self):
        from factonio import trail
        from factonio.orchestrator.guards import mechanical_receipts

        with isolated_hermes_home(fresh=True):
            self.assertEqual(mechanical_receipts(WS), [])
            for bad in ((), ("",), (" ",), ("mechanical_verify", 7)):
                with self.assertRaisesRegex(ValueError, "decisions must be non-empty strings"):
                    trail.query_decisions_in_append_order(bad, workstream=WS)  # type: ignore[arg-type]  # bad input
            self.assertFalse(trail.trail_db_path().exists())
            init_trail_store()
            trail.log_decision("mechanical_verify", workstream="other-ws", why="x", evidence={"status": "fail"})
            trail.log_decision("spawn_build", workstream=WS, why="x")
            ids = self._append([("mechanical_verify", "fail", ["ruff"])], ["2026-01-01T00:00:00+00:00"])
            self.assertEqual([r["id"] for r in mechanical_receipts(WS)], ids)
            trail.trail_db_path().write_bytes(b"not a database" * 100)
            with self.assertRaisesRegex(ValueError, "trail.db is unreadable"):
                mechanical_receipts(WS)


# --- Verify reports: the Verdict schema, the Verify handoff rules and the Prior findings stamp -----------------

COVERAGE = {"checked": ["the diff"], "unchecked": []}
CODE = {"rule": "r", "kind": "code", "severity": "blocking", "location": "a.py:1", "issue": "bad",
        "repro": "pytest -k bad -> fails", "attribution": "introduced by the PR", "fix": "check the bound"}
SYMPTOMS = {"input": "POST /x", "observed": "500", "expected": "200"}
BLOCKER, ADVISORY = ("code", "blocking"), ("code", "non-blocking")
PRIOR_A = {"t_a#1": BLOCKER, "t_a#2": BLOCKER}
PRIOR_1 = {"t_a#1": BLOCKER}


def meta(verdict: str, findings: Optional[list[Any]] = None, prior: Optional[list[Any]] = None, **extra: Any
         ) -> dict[str, Any]:
    out: dict[str, Any] = {"verdict": verdict, "findings": findings or [], "coverage": COVERAGE, **extra}
    return out if prior is None else {**out, "prior_findings": prior}


def status(fid: str, value: str) -> dict[str, str]:
    return {"id": fid, "status": value, "evidence": "ran the repro"}


def fails(lane: str, prior: Optional[dict[str, tuple[str, str]]], metadata: Any) -> list[str]:
    return fl.verify_handoff_failures(lane, prior, metadata)


class TestHandoffUseCases(unittest.TestCase):
    def test_reject_missing_a_listed_prior_id_is_blocked_naming_it(self):
        out = fails("code", PRIOR_A, meta("reject", [CODE], [status("t_a#1", "fixed")]))
        self.assertEqual(len(out), 1, out)
        self.assertIn("`t_a#2`", out[0])
        self.assertNotIn("`t_a#1`", out[0])

    def test_pass_with_a_prior_finding_reported_open_is_blocked(self):
        out = fails("code", PRIOR_A, meta("pass", [], [status("t_a#1", "fixed"), status("t_a#2", "open")]))
        self.assertEqual(out, ["pass allows no prior finding reported open (`t_a#2`)"])

    def test_behavior_inconclusive_with_one_scenario_finding_is_accepted(self):
        finding = {"rule": "r", "kind": "scenario", "severity": "non-blocking", **SYMPTOMS}
        self.assertEqual(fails("behavior", None, meta("inconclusive", [finding])), [])

    def test_behavior_reject_whose_only_finding_lacks_observed_is_blocked(self):
        finding = {"rule": "r", "kind": "code", "severity": "blocking", "input": "POST /x", "expected": "200"}
        self.assertEqual(fails("behavior", None, meta("reject", [finding])),
                         ["findings[1].observed must be a non-blank string"])

    def test_first_round_code_pass_with_empty_findings_and_coverage_is_accepted(self):
        self.assertEqual(fails("code", None, meta("pass", [], coverage={"checked": [], "unchecked": []})), [])


class TestHandoffVerdictSchema(unittest.TestCase):
    def test_code_findings_are_code_kind_objects_with_rule_and_severity(self):
        bad = [{**CODE, "kind": "scenario"}, {**CODE, "rule": "  "}, {**CODE, "severity": "major"}, "a string"]
        out = fails("code", None, meta("reject", [CODE, *bad]))
        self.assertEqual(out, ["findings[2].kind must be code", "findings[3].rule must be a non-blank string",
                               "findings[4].severity must be blocking or non-blocking",
                               "findings[5] must be an object with rule, severity and kind"])

    def test_code_findings_need_every_evidence_field_as_non_blank_text(self):
        self.assertEqual(fl.CODE_EVIDENCE, ("location", "issue", "repro", "attribution", "fix"))
        for field in fl.CODE_EVIDENCE:
            absent = {k: v for k, v in CODE.items() if k != field}
            for item in (absent, *({**CODE, field: bad} for bad in ("", "  \n", None, 7, ["a.py:1"], {"x": "y"}))):
                with self.subTest(field=field, value=item.get(field, "<absent>")):
                    self.assertEqual(fails("code", None, meta("reject", [item])),
                                     [f"findings[1].{field} must be a non-blank string"])
        bare = {"rule": "promised behavior", "severity": "blocking", "kind": "code"}
        self.assertEqual(fails("code", None, meta("reject", [bare])),
                         [f"findings[1].{k} must be a non-blank string" for k in fl.CODE_EVIDENCE])
        self.assertIn("non-blank `location`, `issue`, `repro`, `attribution` and `fix`", fl.verdict_report_section("code"))

    def test_behavior_kinds_and_symptoms(self):
        ok = [{"rule": "r", "kind": k, "severity": "non-blocking", **SYMPTOMS} for k in fl.FINDING_KINDS]
        self.assertEqual(fails("behavior", None, meta("inconclusive", ok)), [])
        out = fails("behavior", None, meta("inconclusive", [{"rule": "r", "kind": "flaky", "severity": "blocking",
                                                             "input": 3, "observed": " ", "expected": "e"}]))
        self.assertEqual(out[:3], ["findings[1].kind must be code | scenario | verification",
                                   "findings[1].input must be a non-blank string",
                                   "findings[1].observed must be a non-blank string"])

    def test_coverage_must_hold_two_lists_of_strings(self):
        for coverage in (None, [], {"checked": []}, {"checked": ["a"], "unchecked": [1]}, {"checked": "a",
                                                                                           "unchecked": []}):
            with self.subTest(coverage=coverage):
                self.assertTrue(fails("code", None, meta("pass", coverage=coverage)))

    def test_verdict_rules_per_lane(self):
        scenario = {"rule": "r", "kind": "scenario", "severity": "blocking", **SYMPTOMS}
        cases = [
            ("code", meta("inconclusive"), ["verdict must be pass | reject"]),
            ("code", meta("reject", [{**CODE, "severity": "non-blocking"}]),
             ["reject needs at least one blocking code finding (new, or a blocking prior one reported open)"]),
            ("code", meta("pass", [CODE]), ["pass allows no blocking finding"]),
            ("code", meta("pass", [{**CODE, "severity": "non-blocking"}]), []),
            ("behavior", meta("reject", [scenario]),
             ["reject needs at least one blocking code finding (new, or a blocking prior one reported open)"]),
            ("behavior", meta("pass", [scenario]), ["pass allows no blocking finding"]),
            ("behavior", meta("inconclusive", [{**scenario, "kind": "code"}]),
             ["inconclusive allows no blocking code finding (new, or a blocking prior one reported open)",
              "inconclusive needs at least one scenario or verification finding (new, or a prior finding reported "
              "open)"]),
            ("behavior", meta("inconclusive"),
             ["inconclusive needs at least one scenario or verification finding (new, or a prior finding reported "
              "open)"]),
        ]
        for lane, metadata, expected in cases:
            with self.subTest(lane=lane, verdict=metadata["verdict"]):
                self.assertEqual(fails(lane, None, metadata), expected)

    def test_prior_findings_reported_open_count_by_their_kind(self):
        prior = {"t_b#1": BLOCKER, "t_b#2": ("verification", "non-blocking")}
        reported = [status("t_b#1", "open"), status("t_b#2", "fixed")]
        self.assertEqual(fails("behavior", prior, meta("reject", [], reported)), [])
        reported = [status("t_b#1", "fixed"), status("t_b#2", "open")]
        self.assertEqual(fails("behavior", prior, meta("inconclusive", [], reported)), [])
        self.assertEqual(fails("code", PRIOR_1, meta("reject", [], [status("t_a#1", "open")])), [])

    def test_an_open_prior_code_finding_counts_as_blocking_only_at_its_recorded_severity(self):
        refused = "reject needs at least one blocking code finding (new, or a blocking prior one reported open)"
        for lane in fl.VERIFY_LANES:
            with self.subTest(lane=lane):
                self.assertEqual(fails(lane, {"t_a#1": ADVISORY}, meta("reject", [], [status("t_a#1", "open")])),
                                 [refused])
                self.assertEqual(fails(lane, {"t_a#1": BLOCKER}, meta("reject", [], [status("t_a#1", "open")])), [])
        scenario = {"rule": "r", "kind": "scenario", "severity": "non-blocking", **SYMPTOMS}
        self.assertEqual(fails("behavior", {"t_a#1": ADVISORY},
                               meta("inconclusive", [scenario], [status("t_a#1", "open")])), [])
        self.assertEqual(fails("behavior", {"t_a#1": BLOCKER},
                               meta("inconclusive", [scenario], [status("t_a#1", "open")])),
                         ["inconclusive allows no blocking code finding (new, or a blocking prior one reported open)"])

    def test_recorded_severity_downgrades_only_an_explicit_non_blocking_finding(self):
        cases = [({"severity": "non-blocking"}, "non-blocking"), ({"severity": "blocking"}, "blocking"),
                 ({"rule": "r"}, "blocking"), ({"severity": "major"}, "blocking"), ({"severity": None}, "blocking"),
                 ("non-blocking", "blocking"), (None, "blocking"), (["non-blocking"], "blocking")]
        for item, expected in cases:
            with self.subTest(item=item):
                self.assertEqual(fl.recorded_severity(item), expected)

    def test_prior_findings_list_exactly_the_cards_ids_with_valid_statuses(self):
        cases = [
            (None, [status("t_a#1", "fixed")], ["prior_findings must be empty or absent: this Card has no "
                                                "## Prior Findings section"]),
            (None, [], []),
            ({}, None, []),
            (PRIOR_1, None, ["prior_findings is missing `t_a#1`: give every id of the Card's "
                                       "## Prior Findings a status"]),
            (PRIOR_1, [status("t_a#1", "fixed"), status("t_z#9", "fixed")],
             ["prior_findings lists `t_z#9`, not in the Card's ## Prior Findings"]),
            (PRIOR_1, [status("t_a#1", "fixed"), status("t_a#1", "fixed")],
             ["prior_findings[2] lists `t_a#1` twice"]),
            (PRIOR_1, [{"id": "t_a#1", "status": "gone", "evidence": ""}],
             ["prior_findings[1].status must be fixed or open", "prior_findings[1].evidence must be a non-blank string"]),
            (PRIOR_1, "t_a#1", ['prior_findings must be a list of {"id", "status", "evidence"} objects',
                                          "prior_findings is missing `t_a#1`: give every id of the Card's "
                                          "## Prior Findings a status"]),
            (PRIOR_1, [status("t_a#1", "fixed"), {"status": "open"}],
             ["prior_findings[2] must be an object with a string id"]),
        ]
        for prior, reported, expected in cases:
            with self.subTest(prior=prior, reported=reported):
                metadata = meta("pass") if reported is None else {**meta("pass"), "prior_findings": reported}
                self.assertEqual(fails("code", prior, metadata), expected)

    def test_failure_lines_never_echo_a_recorded_value(self):
        secret = f"see {HIDDEN}"
        metadata = {"verdict": secret, "findings": [{"rule": secret, "kind": secret, "severity": secret}],
                    "coverage": {"checked": [secret], "unchecked": secret},
                    "prior_findings": [{"id": secret, "status": secret, "evidence": secret}]}
        out = fails("behavior", PRIOR_1, metadata)
        self.assertTrue(out)
        self.assertFalse([line for line in out if "holdout" in line or "login" in line], out)
        self.assertIn("prior_findings lists an id that is not a finding id, not in the Card's ## Prior Findings", out)
        message = fl.verify_handoff_message(out)
        self.assertTrue(message.startswith(f"{fl.VERIFY_HANDOFF_PREFIX} {len(out)} check(s) failed.\n"))
        self.assertEqual(len(message.splitlines()), len(out) + 2)

    def test_metadata_must_be_an_object(self):
        out = fails("code", None, None)
        self.assertEqual(out[:2], ["metadata must be a JSON object", "verdict must be pass | reject"])

    def test_documented_examples_pass_the_gate(self):
        """Every metadata example the Verify skills and references document is a complete report."""
        for lane, skill in (("code", "verify-code"), ("behavior", "verify-behavior")):
            for path in sorted((PLUGIN_ROOT / "skills" / skill).rglob("*.md")):
                blocks = re.findall(r"```json\n(.*?)```", path.read_text(encoding="utf-8"), re.S)
                for block in blocks:
                    if '"verdict"' not in block:
                        continue
                    example = json.loads(block.replace('"blocking|non-blocking"', '"non-blocking"')
                                         .replace('"fixed|open"', '"fixed"'))
                    prior = {p["id"]: BLOCKER for p in example.get("prior_findings") or []} or None
                    with self.subTest(path=path.name, verdict=example["verdict"]):
                        self.assertEqual(fails(lane, prior, example), [])


class TestPriorFindingsStamp(unittest.TestCase):
    ENTRIES = [{"id": "t_a#1", "kind": "code", "severity": "blocking"},
               {"id": "d_x9#2", "kind": "verification", "severity": "non-blocking"}]

    def test_the_stamp_parses_back(self):
        body = "## Card\n" + fl.prior_findings_stamp(self.ENTRIES) + "\n## Unit\nwork\n"
        self.assertIn("`t_a#1`=code/blocking `d_x9#2`=verification/non-blocking\n", body)
        self.assertEqual(fl.parse_prior_findings_stamp(body), {"t_a#1": BLOCKER,
                                                               "d_x9#2": ("verification", "non-blocking")})
        self.assertEqual(fl.parse_prior_findings_stamp("## Card\n" + fl.prior_findings_stamp([]) + "\n"), {})
        self.assertIsNone(fl.parse_prior_findings_stamp("## Card\n- Unit: `u1`\n"))

    def test_a_stamp_inside_the_brief_is_not_read(self):
        forged = "## Card\n- Unit: `u1`\n\n## Unit\n" + fl.prior_findings_stamp(self.ENTRIES)
        self.assertIsNone(fl.parse_prior_findings_stamp(forged))

    def test_repeated_or_malformed_stamps_fail_closed(self):
        for line in ("- Prior findings: `t_a#1`=bogus/blocking\n", "- Prior findings: `t_a#1`=code/blocking extra\n",
                     "- Prior findings: `t_a#1`=code\n", "- Prior findings: `t_a#1`=code/major\n",
                     "- Prior findings:\n", fl.prior_findings_stamp(self.ENTRIES) * 2):
            with self.subTest(line=line), self.assertRaises(ValueError):
                fl.parse_prior_findings_stamp("## Card\n" + line)


class TestPriorFindingsSection(unittest.TestCase):
    def test_behavior_lines_carry_the_finding_as_recorded_and_code_lines_never_a_holdout(self):
        long_text = "x" * (fl.MAX_TEXT_CHARS + 200)
        tasks = [card("t_b1", "build", 0), card("t_code", "code", 1), card("t_beh", "behavior", 2)]
        items = [BEHAVIOR_FINDING, "GET /status returns 500 instead of 200",
                 {"rule": "r", "kind": "code", "input": "i", "observed": long_text, "expected": "e"}]
        code_item = {**CODE, "repro": f"compare with {HIDDEN}"}
        runs = {"t_beh": [run("reject", items)], "t_code": [run("reject", [code_item])]}
        ledger = fl.build_findings_ledger(tasks, runs, [], unit="u1", restricted_names=["login.md"])
        recorded = fl.recorded_findings(tasks, runs, unit="u1")
        lines = [fl.render_prior_line(e) for e in fl.prior_findings(ledger, "behavior", recorded)]
        self.assertEqual([json.loads(line.split(": recorded: ", 1)[1]) for line in lines], items)
        self.assertTrue(all("\n" not in line for line in lines))
        self.assertEqual(by_id(ledger)["t_beh#2"]["details"], {"finding": fl.WITHHELD_UNSTRUCTURED})
        self.assertIn("[truncated: t_beh#3]", by_id(ledger)["t_beh#3"]["details"]["observed"])
        code_line = fl.render_prior_line(fl.prior_findings(ledger, "code", recorded)[0])
        self.assertNotIn("holdout", code_line)
        self.assertIn(f"repro: {fl.WITHHELD_BARRIER}; attribution: introduced by the PR", code_line)

    def test_round_two_inputs_are_the_open_entries_of_each_lane(self):
        tasks, runs = round_two()
        ledger = fl.build_findings_ledger(tasks, runs, [], unit="u1")
        recorded = fl.recorded_findings(tasks, runs, unit="u1")
        code = fl.prior_findings(ledger, "code", recorded)
        self.assertEqual([e["id"] for e in code], ["t_code#2", "t_code2#1"])
        self.assertEqual([e["recorded"] for e in code], ["plain string finding", {"rule": "r3", "kind": "code",
                                                                                  "issue": "new"}])
        self.assertEqual([e["severity"] for e in code], ["blocking", "blocking"])  # legacy: none recorded
        self.assertEqual(fl.prior_findings(ledger, "behavior", recorded), [])
        self.assertEqual(recorded["t_beh#1"], BEHAVIOR_FINDING)
        with self.assertRaises(KeyError):
            fl.prior_findings(ledger, "code", {})
        self.assertEqual(fl.completed_verdict_lanes(tasks, runs, unit="u1"), frozenset({"code", "behavior"}))
        self.assertEqual(fl.completed_verdict_lanes(tasks, runs, unit="u2"), frozenset())
        self.assertEqual((fl.build_card_count(tasks, "u1"), fl.build_card_count(tasks, None)), (2, 0))
        running = [{**t, "status": "running"} if t["id"] in ("t_beh", "t_beh2") else t for t in tasks]
        self.assertEqual(fl.completed_verdict_lanes(running, runs, unit="u1"), frozenset({"code"}))

    def test_each_line_starts_with_the_id_and_unknowns_are_named(self):
        recorded = {"rule": "r\n  one", "issue": "multi\nline\u2028x"}
        entry = {"id": "t_a#1", "lane": "code", "head_sha": SHA1, "round": 2, "kind": "code", "rule": "r one",
                 "details": {"issue": "multi line"}, "recorded": recorded}
        self.assertEqual(fl.render_prior_line(entry), f"`t_a#1` (round 2, head `{SHA1[:12]}`, kind `code`): "
                                                      f"recorded: {json.dumps(recorded)}")
        bare = {**entry, "head_sha": None, "round": None, "recorded": "legacy"}
        self.assertEqual(fl.render_prior_line(bare),
                         '`t_a#1` (round unknown, head `unknown`, kind `code`): recorded: "legacy"')
        zero = fl.render_prior_line({**bare, "round": 0})
        self.assertIn("(round 0,", zero)
        section = fl.render_prior_findings([entry, bare])
        self.assertTrue(section.startswith(f"\n{fl.PRIOR_FINDINGS_HEADING}\n"))
        self.assertEqual([line for line in section.splitlines() if line.startswith("`")],
                         [fl.render_prior_line(entry), fl.render_prior_line(bare)])
        self.assertTrue(fl.render_prior_findings([]).endswith("\n\nnone\n"))


# --- Non-code findings: never a Build Retry; recurrences and their fix records (shells: test_non_code_findings) ---

NC_SCENARIO = {"rule": "r", "kind": "scenario", "severity": "blocking", "input": "i", "observed": "o", "expected": "e"}
NC_CODE = {"rule": "c", "kind": "code", "severity": "blocking", "input": "i", "observed": "o", "expected": "e"}


def nc_first_round(finding: dict[str, Any] = NC_SCENARIO, verdict: str = "inconclusive"
                   ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Round 1: Code Check `pass`, Behavior Check `t_b1` with one finding."""
    tasks = [card("t_i1", "build", 0), card("t_c1", "code", 1), card("t_b1", "behavior", 2)]
    return tasks, {"t_c1": [run("pass", [])], "t_b1": [run(verdict, [finding])]}


def nc_reverified(*marks: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Round 1 plus one re-verifying Behavior Check `t_b<n>` per mark, each reporting `t_b1#1` with that status."""
    tasks, runs = nc_first_round()
    for n, mark in enumerate(marks, start=2):
        tasks.append(card(f"t_b{n}", "behavior", n + 1))
        runs[f"t_b{n}"] = [run("inconclusive" if mark == "open" else "pass", [], prior_findings=[status("t_b1#1", mark)])]
    return tasks, runs


def nc_fix_row(*tokens: Any, unit: Optional[str] = "u1", fix: Any = "rewrote the scenario", **over: Any) -> dict[str, Any]:
    evidence = {**({"unit": unit} if unit is not None else {}), "resolves": list(tokens), "fix": fix}
    return {"id": "d_fix", "decision": "verification_fix", "evidence": {**evidence, **over}}


class TestNonCodeOnly(unittest.TestCase):
    def test_open_non_code_findings_without_open_code_are_listed(self):
        ledger = fl.build_findings_ledger(*nc_first_round(), [], unit="u1")
        self.assertEqual(fl.open_non_code_only(ledger), ["t_b1#1"])

    def test_an_open_code_finding_lets_the_build_carry_both_groups(self):
        tasks, runs = nc_first_round()
        runs["t_c1"] = [run("reject", [{"rule": "x", "kind": "code", "issue": "bad"}])]
        ledger = fl.build_findings_ledger(tasks, runs, [], unit="u1")
        self.assertEqual(fl.open_non_code_only(ledger), [])
        groups = fl.ledger_groups(ledger)
        self.assertEqual(([e["id"] for e in groups[fl.GROUP_OPEN_CODE]], [e["id"] for e in groups[fl.GROUP_OPEN_NON_CODE]]),
                         (["t_c1#1"], ["t_b1#1"]))

    def test_fixed_or_code_kind_findings_are_not_non_code_only(self):
        self.assertEqual(fl.open_non_code_only(fl.build_findings_ledger(*nc_reverified("fixed"), [], unit="u1")), [])
        legacy = fl.build_findings_ledger(*nc_first_round({"rule": "r", "kind": "bogus"}, "reject"), [], unit="u1")
        self.assertEqual(fl.open_non_code_only(legacy), [])  # an invalid kind reads as code (fail closed)
        self.assertEqual(fl.open_non_code_only({"entries": []}), [])


class TestRecurrences(unittest.TestCase):
    def test_a_first_occurrence_is_never_a_recurrence(self):
        self.assertEqual(fl.non_code_recurrences(*nc_first_round(), unit="u1"), [])

    def test_each_later_same_lane_verdict_listing_it_open_is_one_token(self):
        self.assertEqual(fl.non_code_recurrences(*nc_reverified("open"), unit="u1"), ["t_b1#1@t_b2"])
        self.assertEqual(fl.non_code_recurrences(*nc_reverified("open", "fixed", "open"), unit="u1"),
                         ["t_b1#1@t_b2", "t_b1#1@t_b4"])
        self.assertEqual(fl.non_code_recurrences(*nc_reverified("fixed"), unit="u1"), [])

    def test_code_findings_other_lanes_and_other_units_never_recur(self):
        tasks, runs = nc_first_round(NC_CODE, "reject")
        tasks.append(card("t_b2", "behavior", 3))
        runs["t_b2"] = [run("reject", [], prior_findings=[status("t_b1#1", "open")])]
        self.assertEqual(fl.non_code_recurrences(tasks, runs, unit="u1"), [])
        tasks, runs = nc_first_round()
        tasks.append(card("t_c2", "code", 3))
        runs["t_c2"] = [run("reject", [], prior_findings=[status("t_b1#1", "open")])]
        self.assertEqual(fl.non_code_recurrences(tasks, runs, unit="u1"), [])
        self.assertEqual(fl.non_code_recurrences(*nc_reverified("open"), unit="u2"), [])

    def test_only_a_completed_later_verdict_makes_a_recurrence(self):
        tasks, runs = nc_reverified("open")
        for state in ("running", "blocked", "ready", "cancelled"):
            tasks[-1] = {**tasks[-1], "status": state}
            with self.subTest(state=state):
                self.assertEqual(fl.non_code_recurrences(tasks, runs, unit="u1"), [])
        tasks[-1] = {**tasks[-1], "status": "archived"}
        self.assertEqual(fl.non_code_recurrences(tasks, runs, unit="u1"), ["t_b1#1@t_b2"])

    def test_a_same_panel_sibling_never_makes_a_recurrence(self):
        tasks, runs = nc_first_round()
        panel = "- Verification panel: `vp_a` (rigor=`high`, vendor=`{}`, model=`m`)\n"
        tasks[2] = card("t_b1", "behavior", 2, header=panel.format("x"))
        tasks.append(card("t_b2", "behavior", 3, header=panel.format("y")))
        runs["t_b2"] = [run("inconclusive", [], prior_findings=[status("t_b1#1", "open")])]
        self.assertEqual(fl.non_code_recurrences(tasks, runs, unit="u1"), [])


class TestFixRecords(unittest.TestCase):
    def test_only_exact_tokens_with_a_non_blank_fix_of_the_same_unit_resolve(self):
        self.assertEqual(fl.resolved_recurrences([nc_fix_row("t_b1#1@t_b2", "t_b1#1@t_b3 ")], "u1"),
                         {"t_b1#1@t_b2", "t_b1#1@t_b3 "})
        for row in (nc_fix_row("t_b1#1@t_b2", fix=" "), nc_fix_row("t_b1#1@t_b2", fix=None),
                    nc_fix_row("t_b1#1@t_b2", unit="u2"), nc_fix_row("t_b1#1@t_b2", unit=None),
                    nc_fix_row(resolves="t_b1#1@t_b2"), {**nc_fix_row("t_b1#1@t_b2"), "decision": "note"},
                    {"decision": "verification_fix", "evidence": "{}"}, "row"):
            with self.subTest(row=row):
                self.assertEqual(fl.resolved_recurrences([row], "u1"), frozenset())
        self.assertEqual(fl.resolved_recurrences([nc_fix_row("x", 3, None)], "u1"), {"x"})
        self.assertEqual(fl.resolved_recurrences(None, "u1"), frozenset())

    def test_an_omitted_unit_resolves_for_the_implicit_unit(self):
        self.assertEqual(fl.resolved_recurrences([nc_fix_row("t_b1#1@t_b2", unit=None)], None), {"t_b1#1@t_b2"})
        self.assertEqual(fl.resolved_recurrences([nc_fix_row("t_b1#1@t_b2")], None), frozenset())


if __name__ == "__main__":
    unittest.main()
