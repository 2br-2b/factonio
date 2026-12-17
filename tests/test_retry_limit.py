"""Unit `retry-limit-assessment`: at the Retry limit no Build spawns, one read-only assessment Card decides an outcome,
and only the owner's recorded `retry_limit_decision` lets Builds continue (pure core, shells, tool, CLI, gates)."""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import sqlite3
import sys
import unittest
from typing import Any, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.verification import retry_assessment as ra  # noqa: E402  (sys.path set above)
from tests.test_findings_ledger import REPO, SHA1, SHA2, WS, _register, _seed, card, run  # noqa: E402
from tests.test_orchestrator_unit_guards import _call_tool, _run_cli, _tools  # noqa: E402

D1, D2 = "d_" + "a" * 12, "d_" + "b" * 12
HIDDEN = "/x/plugin-data/factonio/runs/ws/holdout/u1/login.md"


def decision(did: str, choice: str, *, unit: Optional[str] = "u1", card_id: str = "t_as", **ev: Any) -> dict[str, Any]:
    return {"id": did, "decision": "retry_limit_decision", "why": "owner why",
            "evidence": {"schema": 1, "unit": unit, "choice": choice, "assessment_card_id": card_id, **ev}}


def build(stamp: Optional[str] = None, card_id: str = "b") -> dict[str, Any]:
    header = ra.retry_decision_stamp_line(stamp) if stamp else ""
    return {"id": card_id, "phase": "build", "body": f"## Factonio Build Card\n{header}\n## Unit\nwork\n- Retry decision: `{D2}`\n"}


class TestStampsAndDecisions(unittest.TestCase):
    def test_stamps_parse_only_from_the_header_and_writers_round_trip(self):
        self.assertEqual(ra.parse_retry_decision_stamp(build(D1)["body"]), D1)
        self.assertIsNone(ra.parse_retry_decision_stamp(build()["body"]))  # a stamp below the header is prose
        self.assertIsNone(ra.parse_retry_decision_stamp(f"## H\n- Retry decision: `{D1}`\n- Retry decision: `{D2}`\n"))
        self.assertEqual(ra.parse_amendment_stamp(f"## H\n- Amendment for decision: `{D2}`\n\n## Brief\n"), D2)
        for bad in ("d_short", "x" + D1, "`d`"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ra.retry_decision_stamp_line(bad)
        self.assertEqual(ra.assessment_idempotency_key("ws", None, "t_b2"), "retry-assessment:ws:-:t_b2")
        self.assertEqual(ra.assessment_idempotency_key("ws", "u1", "t_b2"), "retry-assessment:ws:u1:t_b2")

    def test_the_newest_valid_decision_of_the_unit_governs(self):
        rows = [decision(D1, "complete_fix"), decision(D2, "verification_problem"),
                decision("d_" + "c" * 12, "complete_fix", unit="other"),
                {**decision("d_" + "e" * 12, "complete_fix"), "evidence": {"schema": 2, "unit": "u1"}},
                decision("d_" + "f" * 12, "bogus"), decision("d_" + "9" * 12, "complete_fix", card_id=" ")]
        self.assertEqual(ra.governing_decision(rows, "u1"),
                         {"id": D2, "choice": "verification_problem", "assessment_card_id": "t_as", "why": "owner why"})
        self.assertIsNone(ra.governing_decision(rows, None))
        self.assertEqual(ra.governing_decision([decision(D1, "spec_conflict", unit=None)], None)["id"], D1)
        self.assertFalse(ra.valid_retry_decision({**decision(D1, "complete_fix"), "decision": "note"}, "u1"))


class TestRetryAllowance(unittest.TestCase):
    def allowance(self, builds: list[dict[str, Any]], dec: Optional[dict[str, Any]], amended: bool = False,
                  budget: tuple[bool, str] = (False, "Retry budget exhausted"),
                  runs: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        gov = ra.governing_decision([dec], "u1") if dec else None
        return ra.retry_allowance(builds, 2, gov, amended, budget=budget, runs=runs or {})

    def test_without_a_decision_the_existing_budget_decides_and_its_refusal_is_the_limit(self):
        self.assertEqual(self.allowance([], None, budget=(True, "")),
                         {"allowed": True, "reason": "", "awaiting": None, "limit": False, "decision_id": None})
        refused = self.allowance([], None)
        self.assertEqual((refused["allowed"], refused["limit"], refused["reason"]), (False, True, "Retry budget exhausted"))

    def test_complete_fix_allows_exactly_one_stamped_build(self):
        self.assertTrue(self.allowance([build()], decision(D2, "complete_fix"))["allowed"])
        spent = self.allowance([build(), build(D2)], decision(D2, "complete_fix"))
        self.assertEqual((spent["allowed"], spent["limit"], spent["decision_id"]), (False, True, D2))
        self.assertIn("(1 of 1)", spent["reason"])

    def test_verification_problem_allows_none_and_amendment_choices_wait_for_a_done_amendment(self):
        none = self.allowance([build()], decision(D1, "verification_problem"))
        self.assertEqual((none["allowed"], none["awaiting"], none["limit"]), (False, "none", False))
        for choice in ra.AMENDMENT_CHOICES:
            with self.subTest(choice=choice):
                waiting = self.allowance([build()], decision(D1, choice))
                self.assertEqual((waiting["allowed"], waiting["awaiting"]), (False, "amendment"))
                stamped = [build(D1, f"b{n}") for n in range(3)]
                self.assertTrue(self.allowance(stamped[:2], decision(D1, choice), amended=True)["allowed"])
                spent = self.allowance(stamped, decision(D1, choice), amended=True)
                self.assertEqual((spent["allowed"], spent["limit"]), (False, True))

    def test_an_amended_approach_without_a_positive_limit_allows_nothing(self):
        gov = ra.governing_decision([decision(D1, "different_approach")], "u1")
        self.assertFalse(ra.retry_allowance([], None, gov, True, budget=(True, ""), runs={})["allowed"])
        self.assertFalse(ra.retry_allowance([], 0, gov, True, budget=(True, ""), runs={})["allowed"])

    def test_an_amended_budget_counts_dispatcher_reruns_of_stamped_builds_except_interruptions(self):
        crashed, limited = {"outcome": "crashed"}, {"outcome": "rate_limited"}
        for choice in ra.AMENDMENT_CHOICES:
            with self.subTest(choice=choice):
                rerun = self.allowance([build(D1)], decision(D1, choice), True, runs={"b": [crashed] * 3})
                self.assertEqual((rerun["allowed"], rerun["limit"], rerun["decision_id"]), (False, True, D1))
                self.assertIn("Retry budget exhausted: 2 of 2 retries used", rerun["reason"])
                spared = self.allowance([build(D1)], decision(D1, choice), True, runs={"b": [crashed, limited, limited]})
                self.assertTrue(spared["allowed"])
                self.assertTrue(self.allowance([build(D2)], decision(D1, choice), True, runs={"b": [crashed] * 3})["allowed"])

    def test_assessment_needs_a_done_newest_build_with_evidence_and_no_unfinished_verify(self):
        done = {"id": "b", "status": " Done "}
        self.assertTrue(ra.can_assess(done, has_evidence=True, unfinished=[]))
        self.assertFalse(ra.can_assess(None, has_evidence=True, unfinished=[]))
        self.assertFalse(ra.can_assess({"status": "running"}, has_evidence=True, unfinished=[]))
        self.assertFalse(ra.can_assess(done, has_evidence=False, unfinished=[]))
        self.assertFalse(ra.can_assess(done, has_evidence=True, unfinished=["t_v"]))
        self.assertEqual((ra.assessment_awaiting("done"), ra.assessment_awaiting("running"),
                          ra.assessment_awaiting(None)), ("owner_decision", "assessment", "assessment"))


LEDGER_BODY = ("## Factonio Retry Assessment Card\n- Unit: `u1`\n\n## Assessment\nx\n\n## Findings Ledger\nGenerated\n\n"
               "### Open: fix in this Change\n- `t_c#1` (lane `code`, round 1, head `x`, kind `code`): rule: r\n"
               "  - issue: a\n- `d_1#2` (lane `mechanical`, round 2, head `x`, kind `code`): rule: r\n\n"
               "### Open: routed to a scenario or verification fix (change no code for these)\n"
               "- `t_b#1` (lane `behavior`, round 1, head `x`, kind `scenario`): rule: r\n")


def item(*ids: str, **kw: Any) -> dict[str, Any]:
    return {"finding_ids": list(ids), "location": "a.py:1", "violation": "v", "fix": "f", **kw}


class TestAssessmentOutcome(unittest.TestCase):
    def test_open_code_ids_come_only_from_the_ledgers_open_code_group(self):
        self.assertEqual(ra.ledger_open_code_ids(LEDGER_BODY), ["t_c#1", "d_1#2"])
        self.assertEqual(ra.ledger_open_code_ids(LEDGER_BODY.replace("\n", "\r\n")), ["t_c#1", "d_1#2"])
        self.assertEqual(ra.ledger_open_code_ids("## Findings Ledger\n### Fixed in earlier rounds (keep fixed)\n"), [])
        self.assertEqual(ra.ledger_open_code_ids(None), [])
        tight = "\n## Findings Ledger\n### Open: fix in this Change\n- `a#1` (lane `code`, round 1): rule: r\n"
        self.assertEqual(ra.ledger_open_code_ids(tight), ["a#1"])
        self.assertEqual(ra.ledger_open_code_ids(tight.replace("## Findings Ledger", "## Brief")), [])
        self.assertEqual(ra.ledger_open_code_ids("\n### Open: fix in this Change\n- `a#1` (lane `x`\n"
                                                 "\n## Findings Ledger\nnone\n"), [])

    def test_exactly_one_outcome_with_a_why_and_a_complete_inventory_for_complete_fix(self):
        ids = ["t_c#1", "d_1#2"]
        ok = {"outcome": "complete_fix", "why": "w", "recommendation": "r", "inventory": [item("t_c#1"), item("d_1#2")]}
        self.assertEqual(ra.assessment_handoff_failures(ok, ids), [])
        self.assertEqual(ra.assessment_handoff_failures({"outcome": "spec_conflict", "why": "w", "recommendation": "r"},
                                                        ids), [])
        cases = {
            "metadata.outcome": [None, {}, {"outcome": "complete_fix,spec_conflict", "why": "w"}, {"why": "w"}],
            "metadata.why": [{**ok, "why": "  "}, {"outcome": "spec_conflict", "recommendation": "r"}],
            "non-empty inventory": [{"outcome": "complete_fix", "why": "w"}, {**ok, "inventory": []}],
            "miss open-code ledger ids: d_1#2": [{**ok, "inventory": [item("t_c#1")]}],
            "inventory[0] must be an object": [{**ok, "inventory": ["t_c#1", item(*ids)]}],
            "inventory[0].finding_ids": [{**ok, "inventory": [item(), item(*ids)]},
                                         {**ok, "inventory": [{**item(*ids), "finding_ids": ["t_c#1", " "]}]}],
            "inventory[0].fix": [{**ok, "inventory": [item(*ids, fix="")]}],
        }
        for needle, metas in cases.items():
            for meta in metas:
                with self.subTest(meta=meta):
                    self.assertIn(needle, " ".join(ra.assessment_handoff_failures(meta, ids)))

    def test_every_outcome_needs_a_non_blank_text_recommendation(self):
        ids = ["t_c#1"]
        for outcome in ra.OUTCOMES:
            meta = {"outcome": outcome, "why": "w", "recommendation": "r", "inventory": [item(*ids)]}
            self.assertEqual(ra.assessment_handoff_failures(meta, ids), [], outcome)
            for bad in ({"recommendation": ""}, {"recommendation": " \n"}, {"recommendation": None},
                        {"recommendation": 3}, {"recommendation": ["r"]}):
                with self.subTest(outcome=outcome, bad=bad):
                    failures = ra.assessment_handoff_failures({**meta, **bad}, ids)
                    self.assertEqual(failures, ["metadata.recommendation must be a non-blank string"])
            missing = {k: v for k, v in meta.items() if k != "recommendation"}
            self.assertEqual(ra.assessment_handoff_failures(missing, ids),
                             ["metadata.recommendation must be a non-blank string"])

    def test_the_owners_complete_fix_needs_the_full_inventory_whatever_the_outcome(self):
        ids = ["t_c#1", "d_1#2"]
        for outcome in ra.OUTCOMES[1:]:
            meta = {"outcome": outcome, "why": "w", "recommendation": "r"}
            with self.subTest(outcome=outcome):
                self.assertEqual(ra.retry_choice_failures(meta, ids, outcome), [])
                self.assertIn("non-empty inventory", " ".join(ra.retry_choice_failures(meta, ids, "complete_fix")))
                partial = {**meta, "inventory": [item("t_c#1")]}
                self.assertIn("miss open-code ledger ids: d_1#2",
                              " ".join(ra.retry_choice_failures(partial, ids, "complete_fix")))
                self.assertEqual(ra.retry_choice_failures({**meta, "inventory": [item(*ids)]}, ids, "complete_fix"), [])
        self.assertIn("metadata.outcome", " ".join(ra.retry_choice_failures({}, ids, "verification_problem")))

    def test_fix_inventory_and_assessment_card_render_scrubbed(self):
        inv = ra.render_fix_inventory([item("t_c#1", violation=f"see {HIDDEN}", fix="multi\nline")], "because\nso")
        self.assertTrue(inv.startswith(f"\n{ra.FIX_INVENTORY_HEADING}\n"))
        self.assertNotIn("holdout", inv)
        self.assertIn("[withheld: barrier]", inv)
        self.assertIn("  - fix: multi line", inv)
        self.assertIn("Owner's why: because so", inv)
        header = {"full_repo": REPO, "repo_path": "/r", "workstream": WS, "unit_line": "- Unit: `u1`\n",
                  "retries_used": 1, "max_retries": 1, "spec_path": "/s/spec.md", "diff_command": "gh pr diff 7"}
        body = ra.render_assessment_card(header=header, builds=[("t_b1", "[build] A"), ("t_b2", HIDDEN)], ledger="L")
        top = body.split("\n## ", 2)[1]
        for line in ("- Retry assessment: retries 1 of 1", "- Previous Build Card: `t_b1` ([build] A)",
                     "- Cumulative diff of the newest Change: `gh pr diff 7`", "- Unit: `u1`"):
            self.assertIn(line, body)
        self.assertNotIn("holdout", body.split("## Information Barrier")[0])
        self.assertTrue(body.endswith("L"))
        self.assertNotIn("Information Barrier", top)

    def test_newest_assessment_metadata_and_diff_command(self):
        tasks = [{"id": "a1", "title": "[assess] x", "body": "## H\n- Unit: `u1`\n", "created_at": 1},
                 {"id": "a2", "title": "[assess] y", "body": "## H\n- Unit: `u1`\n", "created_at": 2},
                 {"id": "a3", "title": "[assess] z", "body": "## H\n", "created_at": 3},
                 {"id": "b1", "title": "[build] z", "body": "## H\n- Unit: `u1`\n", "created_at": 4}]
        self.assertEqual(ra.newest_assessment(tasks, "u1")["id"], "a2")
        self.assertEqual(ra.newest_assessment(tasks, None)["id"], "a3")
        self.assertIsNone(ra.newest_assessment(None, "u1"))
        self.assertEqual(ra.assessment_metadata([{"metadata": "{}"}, {"metadata": '{"outcome": "x"}'}]), {"outcome": "x"})
        self.assertEqual(ra.assessment_metadata(None), {})
        pr = {"repo": "a/b c", "number": 7}
        self.assertEqual(ra.change_diff_command(pr, None, forge="github", repo_path="/r", default_branch="main"),
                         "gh pr diff 7 --repo 'a/b c'")
        self.assertTrue(ra.change_diff_command(pr, None, forge="gitlab", repo_path="/r", default_branch="m")
                        .startswith("glab mr diff 7"))
        local = {"head_sha": SHA1, "base_branch": None}
        self.assertEqual(ra.change_diff_command(None, local, forge="local", repo_path="/r x", default_branch="main"),
                         f"git -C '/r x' diff main...{SHA1}")
        self.assertIn("no Change", ra.change_diff_command(None, None, forge="local", repo_path="/r", default_branch="m"))

ASSESS_BODY = ("## Factonio Retry Assessment Card\n- Repository: `acme/svc` (`/r`)\n- Workstream: `ws`\n- Unit: `u1`\n"
               + LEDGER_BODY.split("\n", 2)[2])
BOUND = {"repo": {"slug": "acme-svc", "repo": "acme/svc"}, "workstream": "ws", "unit": "u1"}


def assessment(body: str = ASSESS_BODY, **meta: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``(tasks, runs)``: one done assessment Card ``t_as`` with a full complete_fix inventory (``meta`` overrides)."""
    full = {"outcome": "complete_fix", "why": "w", "recommendation": "r", "inventory": [item("t_c#1", "d_1#2")], **meta}
    tasks = [{"id": "t_as", "status": "done", "skills": json.dumps(["factonio:assess"]), "body": body},
             {"id": "t_b", "status": "done", "skills": json.dumps(["factonio:build"]), "body": body}]
    return tasks, {"t_as": [{"metadata": json.dumps(full)}]}


def bound_row(did: str = D1, choice: str = "complete_fix", *, repo_slug: str = "acme-svc", **ev: Any) -> dict[str, Any]:
    return {**decision(did, choice, **{"workstream": "ws", **ev}), "repo_slug": repo_slug}


class TestDecisionBinding(unittest.TestCase):
    def failures(self, row: dict[str, Any], body: str = ASSESS_BODY, **meta: Any) -> list[str]:
        tasks, runs = assessment(body, **meta)
        return ra.decision_binding_failures(row, tasks=tasks, runs=runs, **BOUND)

    def test_a_decision_binds_only_to_its_assessments_repository_workstream_unit_card_and_choice(self):
        self.assertEqual(self.failures(bound_row()), [])
        cases = ((bound_row(repo_slug="other-unrelated"), "Repository 'other-unrelated'"),
                 (bound_row(workstream="other-ws"), "Workstream 'other-ws'"),
                 (bound_row(unit="u2"), "no schema-1 Retry-limit decision of u1"),
                 (bound_row(card_id="t_b"), "t_b is no assessment Card"),
                 (bound_row(card_id="t_gone"), "t_gone is no assessment Card"),
                 ({**bound_row(), "evidence": {**bound_row()["evidence"], "schema": 2}}, "no schema-1"))
        for row, needle in cases:
            with self.subTest(needle=needle):
                self.assertIn(needle, "; ".join(self.failures(row)))
        for stamp, other in (("`acme/svc`", "`other/unrelated`"), ("`ws`", "`other-ws`"), ("`u1`", "`u2`")):
            with self.subTest(stamp=other):
                self.assertIn("is stamped for", "; ".join(self.failures(bound_row(), ASSESS_BODY.replace(stamp, other, 1))))
        unbacked = self.failures(bound_row(), outcome="different_approach", inventory=[])
        self.assertIn("non-empty inventory", "; ".join(unbacked))
        self.assertEqual(self.failures(bound_row(choice="different_approach"), outcome="different_approach",
                                       inventory=[]), [])

    def test_a_mismatched_row_authorizes_nothing_and_an_older_bound_row_still_governs(self):
        tasks, runs = assessment()
        mismatched = [bound_row(D2, repo_slug="other-unrelated"), bound_row(D2, workstream="w2"),
                      bound_row(D2, card_id="t_b")]
        for bad in mismatched:
            with self.subTest(bad=bad):
                self.assertIsNone(ra.bound_decision([bad], tasks=tasks, runs=runs, **BOUND))
                self.assertEqual(ra.bound_decision([bound_row(), bad], tasks=tasks, runs=runs, **BOUND)["id"], D1)


# --- Shells: spawn guard, assessment Card, owner decision -----------------------------------------------------------

REVIEW = [{"rule": "r1", "kind": "code", "location": "a.py:1", "issue": "bad"}, "plain"]


def at_limit(*, newest_status: str = "done", verify_status: str = "done", unit: Optional[str] = "u1") -> None:
    """``max_retries: 1`` Unit ``unit`` (``None``: implicit): two Builds, each rejected by a Code Check."""
    b1, b2 = card("t_b1", "build", 0, unit=unit), card("t_b2", "build", 2, status=newest_status, unit=unit)
    tasks = [b1, card("t_c1", "code", 1, unit=unit), b2, card("t_c2", "code", 3, status=verify_status, unit=unit)]
    tasks[1]["parents"], tasks[3]["parents"] = ("t_b1",), ("t_b2",)
    _seed(tasks, {"t_b1": [run(pr_number=7, repo=REPO, head_sha=SHA1)],
                  "t_b2": [run(pr_number=7, repo=REPO, head_sha=SHA2)],
                  "t_c1": [run("reject", REVIEW, head_sha=SHA1)],
                  "t_c2": [run("reject", [{"rule": "r2", "kind": "code", "issue": "still"}], head_sha=SHA2)]})


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(os.environ["HERMES_KANBAN_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def _cards() -> dict[str, dict[str, Any]]:
    with contextlib.closing(_db()) as conn:
        return {r["id"]: dict(r) for r in conn.execute("SELECT id, title, body, status, skills, workspace_kind FROM tasks")}


def _complete(card_id: str, meta: dict[str, Any], status: str = "done") -> None:
    with contextlib.closing(_db()) as conn, conn:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card_id))
        conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
                     "VALUES (?, 'factonio', 'done', 1, 2, 'completed', ?)", (card_id, json.dumps(meta)))


def _rows(name: str) -> list[dict[str, Any]]:
    from factonio import trail

    return [r for r in trail.query_decisions(workstream=WS, limit=500) if r["decision"] == name]


def _spawn(tools: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="Again", body="Fix", unit="u1",
                      **extra)


def _full_fix(card_id: str) -> dict[str, Any]:
    ids = ra.ledger_open_code_ids(_cards()[card_id]["body"])
    return {"outcome": "complete_fix", "why": "one more", "recommendation": "do it", "inventory": [item(*ids)]}


class TestLimitSpawnsOneAssessment(unittest.TestCase):
    def test_limit_reached_creates_one_assessment_card_and_replays_it(self):
        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            at_limit()
            before = set(_cards())
            out = _spawn(tools)
            limit = out["retry_limit"]
            self.assertIs(out["ok"], False)
            self.assertEqual({k: limit[k] for k in ("unit", "retries_used", "max_retries", "decision_id", "awaiting")},
                             {"unit": "u1", "retries_used": 1, "max_retries": 1, "decision_id": None,
                              "awaiting": "assessment"})
            created = set(_cards()) - before
            self.assertEqual(created, {limit["assessment_task_id"]})
            again = _spawn(tools)
            self.assertEqual(again["retry_limit"]["assessment_task_id"], limit["assessment_task_id"])
            self.assertEqual(set(_cards()) - before, created)
            self.assertEqual(len(_rows("spawn_assessment")), 1)
            self.assertEqual(_rows("spawn_build"), [])
            self.assert_assessment_card(_cards()[limit["assessment_task_id"]])

    def assert_assessment_card(self, row: dict[str, Any]) -> None:
        from factonio.verification.panel import classify_phase

        self.assertTrue(row["title"].startswith("[assess] "))
        self.assertEqual((json.loads(row["skills"]), row["workspace_kind"]), (["factonio:assess"], "scratch"))
        self.assertEqual(classify_phase(row), "assess")
        for line in ("- Unit: `u1`", "- Retry assessment: retries 1 of 1", f"gh pr diff 7 --repo {REPO}",
                     "- Previous Build Card: `t_b1`", "- Previous Build Card: `t_b2`", "## Findings Ledger",
                     "Do not search for or read any `holdout/` files"):
            self.assertIn(line, row["body"])
        self.assertEqual(ra.ledger_open_code_ids(row["body"]), ["t_c1#1", "t_c1#2", "t_c2#1"])

    def test_a_paused_workstream_gets_no_assessment_card(self):
        from factonio import trail
        from factonio.orchestrator.pause_actions import pause_workstream

        tools = _tools()
        with isolated_hermes_home(stores=True) as home:
            _register(home, max_retries=1)
            at_limit()
            trail.log_decision("start_workstream", workstream=WS, phase="define", result="spawned")
            self.assertIs(pause_workstream(WS, why="hold")["ok"], True)
            before = set(_cards())
            out = _spawn(tools)
            self.assertIs(out["ok"], False, out)
            self.assertNotIn("retry_limit", out)
            self.assertIn("pause", out["error"])
            self.assertEqual(set(_cards()), before)
            self.assertEqual((_rows("spawn_assessment"), _rows("spawn_build")), ([], []))

    def test_nothing_to_assess_creates_nothing_and_awaits_verify(self):
        tools = _tools()
        for newest, verify in (("running", "done"), ("done", "running")):
            with self.subTest(newest=newest, verify=verify), isolated_hermes_home() as home:
                _register(home, max_retries=1)
                at_limit(newest_status=newest, verify_status=verify)
                before = set(_cards())
                out = _spawn(tools)
                self.assertEqual((out["ok"], out["retry_limit"]["awaiting"], out["retry_limit"]["assessment_task_id"]),
                                 (False, "verify", None))
                self.assertEqual(set(_cards()), before)
                self.assertEqual(_rows("spawn_assessment"), [])

    def test_overflow_flag_and_log_decision_are_refused_with_nothing_written(self):
        from factonio.orchestrator import spawn_build_card

        self.assertNotIn("allow_retry_overflow", inspect.signature(spawn_build_card).parameters)
        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            at_limit()
            before = set(_cards())
            out = _spawn(tools, allow_retry_overflow=True)
            self.assertEqual(out, {"ok": False, "error": mock.ANY})
            self.assertIn("the owner records a Retry-limit decision", out["error"])
            for name in ("retry_limit_decision", "Spawn_Assessment ", "spawn_amendment"):
                logged = _call_tool(tools, "factonio_log_decision", decision=name, why="x", workstream=WS)
                self.assertIs(logged["ok"], False, logged)
            self.assertEqual(set(_cards()), before)
            self.assertEqual((_rows("retry_limit_decision"), _rows("spawn_assessment")), ([], []))


class TestOwnerDecision(unittest.TestCase):
    def _assessed(self, tools: dict[str, Any]) -> str:
        at_limit()
        return _spawn(tools)["retry_limit"]["assessment_task_id"]

    def _decide(self, assess_id: str, choice: str, *extra: str) -> tuple[int, str]:
        return _run_cli("retry-decision", REPO, "--workstream", WS, "--unit", "u1", "--assessment", assess_id,
                        "--choice", choice, "--why", "owner says", *extra, "--json")

    def test_decision_is_refused_until_the_newest_assessment_is_done_with_a_valid_outcome(self):
        from factonio.orchestrator.retry_limit import record_retry_decision

        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            assess_id = self._assessed(tools)
            code, out = self._decide(assess_id, "complete_fix", "--confirm")
            self.assertEqual(code, 1)
            self.assertIn("is not done", out)
            _complete(assess_id, {"outcome": "complete_fix", "why": "w", "inventory": [item("t_c1#1")]})
            with self.assertRaisesRegex(ValueError, "holds no valid outcome.*t_c1#2"):
                record_retry_decision(REPO, WS, "u1", assess_id, "complete_fix", "w", actor="cli")
            for bad in ({"assessment_card_id": "t_b2"}, {"unit": None}, {"choice": "retry"}, {"why": " "}):
                args = {"assessment_card_id": assess_id, "unit": "u1", "choice": "complete_fix", "why": "w", **bad}
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    record_retry_decision(REPO, WS, args["unit"], args["assessment_card_id"], args["choice"],
                                          args["why"], actor="cli")
            code, out = self._decide(assess_id, "complete_fix")  # no --confirm
            self.assertIn("needs --confirm", out)
            self.assertEqual(_rows("retry_limit_decision"), [])

    def test_complete_fix_allows_one_build_then_the_limit_flow_starts_again(self):
        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            assess_id = self._assessed(tools)
            self.assertEqual(_spawn(tools)["retry_limit"]["awaiting"], "assessment")
            _complete(assess_id, _full_fix(assess_id))
            self.assertEqual(_spawn(tools)["retry_limit"]["awaiting"], "owner_decision")
            code, out = self._decide(assess_id, "complete_fix", "--confirm")
            self.assertEqual(code, 0, out)
            decision_id = json.loads(out)["decision_id"]
            row = _rows("retry_limit_decision")[0]
            self.assertEqual(row["evidence"], {"schema": 1, "workstream": WS, "unit": "u1", "assessment_card_id": assess_id,
                                               "choice": "complete_fix", "retries_used": 1, "max_retries": 1})
            self.assertEqual((row["actor"], row["why"]), ("cli", "owner says"))
            self.assertIn("decided once", self._decide(assess_id, "verification_problem", "--confirm")[1])
            fixed = _spawn(tools)
            self.assertIs(fixed["ok"], True, fixed)
            body = _cards()[fixed["task_id"]]["body"]
            self.assertEqual(ra.parse_retry_decision_stamp(body), decision_id)
            self.assertLess(body.index(ra.FIX_INVENTORY_HEADING), body.index("## Findings Ledger"))
            self.assertEqual(_rows("spawn_build")[0]["evidence"]["retry_decision_id"], decision_id)
            self.assert_second_build_waits_then_reassesses(tools, fixed["task_id"], decision_id)

    def assert_second_build_waits_then_reassesses(self, tools: dict[str, Any], build_id: str, decision_id: str) -> None:
        before = set(_cards())
        waiting = _spawn(tools)["retry_limit"]
        self.assertEqual((waiting["awaiting"], waiting["decision_id"], waiting["assessment_task_id"]),
                         ("verify", decision_id, None))
        self.assertEqual(set(_cards()), before)
        _complete(build_id, {"pr_number": 7, "repo": REPO, "head_sha": "3" * 40})
        verify = card("t_c3", "code", 9)
        verify["parents"] = (build_id,)
        _seed([verify], {"t_c3": [run("reject", ["again"], head_sha="3" * 40)]})
        again = _spawn(tools)["retry_limit"]
        self.assertEqual(again["awaiting"], "assessment")
        key = ra.assessment_idempotency_key(WS, "u1", build_id)
        with contextlib.closing(_db()) as conn:
            keyed = conn.execute("SELECT id FROM tasks WHERE idempotency_key = ?", (key,)).fetchone()
        self.assertEqual(keyed["id"], again["assessment_task_id"])

    def test_verification_problem_refuses_every_build_and_amendments_gate_the_rest(self):
        tools = _tools()
        for choice, awaiting in (("verification_problem", "none"), ("different_approach", "amendment")):
            with self.subTest(choice=choice), isolated_hermes_home() as home:
                _register(home, max_retries=1)
                assess_id = self._assessed(tools)
                _complete(assess_id, {"outcome": "spec_conflict", "why": "w", "recommendation": "r"})
                self.assertEqual(self._decide(assess_id, choice, "--confirm")[0], 0)
                before = set(_cards())
                out = _spawn(tools)
                self.assertEqual((out["ok"], out["retry_limit"]["awaiting"]), (False, awaiting))
                self.assertEqual(set(_cards()), before)

    def _amended(self, tools: dict[str, Any]) -> str:
        """A done ``different_approach`` assessment, the owner's decision on it and its done amendment Card."""
        assess_id = self._assessed(tools)
        _complete(assess_id, {"outcome": "different_approach", "why": "w", "recommendation": "r"})
        decision_id = json.loads(self._decide(assess_id, "different_approach", "--confirm")[1])["decision_id"]
        amend = card("t_am", "build", 20, status="running")
        amend.update(title="[define] [amend] x", skills=json.dumps(["factonio:define"]),
                     body=f"## Factonio Define Card\n- Amendment for decision: `{decision_id}`\n\n## Brief\nx\n")
        _seed([amend], {})
        self.assertEqual(_spawn(tools)["retry_limit"]["awaiting"], "amendment")
        _complete("t_am", {})
        return decision_id

    def test_a_done_amendment_card_unlocks_a_fresh_budget_under_the_decision(self):
        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            decision_id = self._amended(tools)
            first = _spawn(tools)
            self.assertIs(first["ok"], True, first)
            self.assertEqual(ra.parse_retry_decision_stamp(_cards()[first["task_id"]]["body"]), decision_id)
            self.assertNotIn(ra.FIX_INVENTORY_HEADING, _cards()[first["task_id"]]["body"])
            self.assertIs(_spawn(tools)["ok"], True)  # max_retries + 1 Builds under the decision
            spent = _spawn(tools)["retry_limit"]
            self.assertEqual((spent["decision_id"], spent["awaiting"]), (decision_id, "verify"))

    def test_a_re_run_stamped_build_spends_the_fresh_budget(self):
        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            decision_id = self._amended(tools)
            first = _spawn(tools)["task_id"]
            with contextlib.closing(_db()) as conn, conn:
                for outcome in ("crashed", "crashed"):
                    conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome) "
                                 "VALUES (?, 'factonio', 'failed', 1, 2, ?)", (first, outcome))
            before = set(_cards())
            spent = _spawn(tools)
            self.assertIs(spent["ok"], False, spent)
            self.assertEqual(spent["retry_limit"]["decision_id"], decision_id)
            self.assertIn("Retry budget exhausted", spent["error"])
            self.assertEqual(set(_cards()), before)

    def test_complete_fix_is_refused_on_an_assessment_without_a_full_inventory(self):
        from factonio.orchestrator.retry_limit import record_retry_decision

        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            assess_id = self._assessed(tools)
            meta = {"outcome": "different_approach", "why": "w", "recommendation": "r"}
            for inventory, needle in (([], "non-empty inventory"), ([item("t_c1#1")], "t_c1#2, t_c2#1")):
                with contextlib.closing(_db()) as conn, conn:
                    conn.execute("DELETE FROM task_runs WHERE task_id = ?", (assess_id,))
                _complete(assess_id, {**meta, "inventory": inventory})
                with self.subTest(inventory=inventory), \
                        self.assertRaisesRegex(ValueError, f"no valid outcome for complete_fix.*{needle}"):
                    record_retry_decision(REPO, WS, "u1", assess_id, "complete_fix", "w", actor="cli")
            code, out = self._decide(assess_id, "complete_fix", "--confirm")
            self.assertEqual(code, 1, out)
            self.assertEqual(_rows("retry_limit_decision"), [])
            self.assertEqual(self._decide(assess_id, "different_approach", "--confirm")[0], 0)

    def test_cli_is_refused_inside_a_kanban_worker_run(self):
        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            assess_id = self._assessed(tools)
            _complete(assess_id, _full_fix(assess_id))
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                code, out = self._decide(assess_id, "complete_fix", "--confirm")
            self.assertEqual(code, 1)
            self.assertIn("owner-only", out)
            self.assertEqual(_rows("retry_limit_decision"), [])


class TestApprovalGatedTool(unittest.TestCase):
    def setUp(self) -> None:
        from factonio.entrypoints import agent_tools

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home())
        stack.enter_context(mock.patch.object(agent_tools, "_PENDING_ESCALATIONS", {}))
        stack.enter_context(mock.patch.object(agent_tools, "_AUTHORIZED_ESCALATIONS", []))
        self.gate, self.tools = agent_tools, _tools()
        self.hook = agent_tools.make_pre_tool_call_hook(None)
        _register(self.home, max_retries=1)
        self.assess_id = _spawn_assessment(self.tools)
        self.args = {"repo": REPO, "workstream": WS, "unit": "u1", "assessment_card_id": self.assess_id,
                     "choice": "complete_fix", "why": "owner says"}

    def _session(self, *, off: bool = False, yolo: bool = False, human: bool = True) -> contextlib.ExitStack:
        stack = contextlib.ExitStack()
        for name, value in (("_approvals_off", off), ("_yolo_active", yolo), ("_interactive_human", human)):
            stack.enter_context(mock.patch.object(self.gate, name, return_value=value))
        return stack

    def _record(self, args: dict[str, Any]) -> dict[str, Any]:
        return _call_tool(self.tools, "factonio_record_retry_decision", **args)

    def test_every_call_asks_a_human_and_only_the_approved_arguments_are_recorded(self):
        with self._session():
            out = self.hook(tool_name="factonio_record_retry_decision", args=self.args)
        self.assertEqual(out["action"], "approve", out)
        self.assertIn("complete_fix", out["message"])
        self.assertIs(self._record(self.args)["ok"], False)  # pending prompts never authorize
        self.gate.post_approval_response(pattern_key=f"plugin_rule:{out['rule_key']}", choice="once")
        self.assertIs(self._record({**self.args, "why": "other"})["ok"], False)
        recorded = self._record(self.args)
        self.assertIs(recorded["ok"], True, recorded)
        self.assertEqual(_rows("retry_limit_decision")[0]["actor"], "human")
        self.assertIs(self._record(self.args)["ok"], False)  # one-shot

    def test_workers_unattended_yolo_approvals_off_and_bad_arguments_are_blocked(self):
        for kw in ({"off": True}, {"yolo": True}, {"human": False}):
            with self.subTest(kw=kw), self._session(**kw):
                out = self.hook(tool_name="factonio_record_retry_decision", args=self.args)
                self.assertEqual(out["action"], "block")
        with self._session():
            for bad in ({"why": ""}, {"unit": 3}, {"repo": "nope/nope"}):
                out = self.hook(tool_name="factonio_record_retry_decision", args={**self.args, **bad})
                self.assertEqual(out["action"], "block", bad)
        with self._session(), mock.patch.object(self.gate, "is_worker_profile", return_value=True), \
                mock.patch("factonio.entrypoints.agent_tools_retry.is_worker_profile", return_value=True):
            out = self.hook(tool_name="factonio_record_retry_decision", args=self.args)
        self.assertIn("owner-only", out["message"])
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_w"}):
            self.assertIn("owner-only", self._record(self.args)["error"])
        self.assertEqual(_rows("retry_limit_decision"), [])
        self.assertNotIn("factonio_record_retry_decision", _worker_tools())


OTHER_REPO = "other/unrelated"


class TestDecisionBindsItsAssessment(unittest.TestCase):
    """Owner consent binds to exactly the Repository, Workstream, Unit and assessment Card it was shown for."""

    def setUp(self) -> None:
        from factonio.entrypoints import agent_tools
        from factonio.repos import add_repo

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        home = stack.enter_context(isolated_hermes_home())
        for name in ("_approvals_off", "_yolo_active", "_interactive_human"):
            stack.enter_context(mock.patch.object(agent_tools, name, return_value=name == "_interactive_human"))
        _register(home, max_retries=1)
        (home / "dev" / "other" / ".git").mkdir(parents=True)
        add_repo(OTHER_REPO, local_path=str(home / "dev" / "other"), clone=False, inspect_remote=False, max_retries=1)
        self.gate, self.tools = agent_tools, _tools()

    def _assessed(self, unit: Optional[str]) -> str:
        at_limit(unit=unit)
        out = _call_tool(self.tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="Again", body="Fix",
                         **({"unit": unit} if unit else {}))
        _complete(out["retry_limit"]["assessment_task_id"], _full_fix(out["retry_limit"]["assessment_task_id"]))
        return out["retry_limit"]["assessment_task_id"]

    def assert_refused(self, args: dict[str, Any]) -> None:
        from factonio.entrypoints.agent_tools_retry import record_approved_decision

        unit = ("--unit", args["unit"]) if args.get("unit") else ()
        code, out = _run_cli("retry-decision", args["repo"], "--workstream", args["workstream"], *unit, "--assessment",
                             args["assessment_card_id"], "--choice", args["choice"], "--why", "w", "--confirm", "--json")
        self.assertEqual(code, 1, out)
        hook = self.gate.make_pre_tool_call_hook(None)(tool_name="factonio_record_retry_decision", args=args)
        self.assertEqual(hook["action"], "block", hook)
        with self.assertRaises(ValueError):  # even with an approval for exactly these arguments
            record_approved_decision(args, consume=lambda key: True)
        self.assertEqual(_rows("retry_limit_decision"), [])

    def assert_mismatches_refused(self, unit: Optional[str]) -> None:
        assess_id = self._assessed(unit)
        args = {"repo": REPO, "workstream": WS, "unit": unit, "assessment_card_id": assess_id,
                "choice": "complete_fix", "why": "w"}
        for bad in ({"repo": OTHER_REPO}, {"workstream": "acme-svc-other"}, {"unit": "u2"},
                    {"assessment_card_id": "t_b2"}):
            with self.subTest(bad=bad):
                self.assert_refused({k: v for k, v in {**args, **bad}.items() if v is not None})
        self.assertIs(_spawn_unit(self.tools, unit)["ok"], False)

    def test_a_decision_naming_another_repository_workstream_unit_or_assessment_is_refused(self):
        self.assert_mismatches_refused("u1")

    def test_the_implicit_units_decision_is_bound_the_same_way(self):
        self.assert_mismatches_refused(None)

    def test_a_mismatched_row_already_in_the_trail_authorizes_no_build(self):
        from factonio.trail import log_decision_once

        assess_id = self._assessed("u1")
        evidence = {"schema": 1, "workstream": WS, "unit": "u1", "assessment_card_id": assess_id,
                    "choice": "complete_fix"}
        for slug, ev in (("other-unrelated", {}), ("acme-svc", {"workstream": "acme-svc-other"}),
                         ("acme-svc", {"assessment_card_id": "t_b2"})):
            log_decision_once("retry_limit_decision", existing=lambda conn: None, workstream=WS, repo_slug=slug,
                              phase="build", card_id=assess_id, actor="cli", why="w", evidence={**evidence, **ev})
            refused = _spawn(self.tools)
            self.assertEqual((refused["ok"], refused["retry_limit"]["decision_id"],
                              refused["retry_limit"]["awaiting"]), (False, None, "owner_decision"), (slug, ev))
        log_decision_once("retry_limit_decision", existing=lambda conn: None, workstream=WS, repo_slug="acme-svc",
                          phase="build", card_id=assess_id, actor="cli", why="w", evidence=evidence)
        self.assertIs(_spawn(self.tools)["ok"], True)


def _spawn_unit(tools: dict[str, Any], unit: Optional[str]) -> dict[str, Any]:
    return _call_tool(tools, "factonio_spawn_build", repo=REPO, workstream=WS, title="Again", body="Fix",
                      **({"unit": unit} if unit else {}))


def _spawn_assessment(tools: dict[str, Any]) -> str:
    at_limit()
    assess_id = _spawn(tools)["retry_limit"]["assessment_task_id"]
    _complete(assess_id, _full_fix(assess_id))
    return assess_id


def _worker_tools() -> set[str]:
    from factonio.entrypoints.agent_tools import register_tools
    from tests.test_orchestrator_unit_guards import _FakeCtx

    ctx = _FakeCtx()
    with mock.patch("factonio.entrypoints.agent_tools.is_worker_profile", return_value=True):
        register_tools(ctx)
    return set(ctx.tools)


class TestAssessmentCompletionGate(unittest.TestCase):
    def test_kanban_complete_on_an_assessment_card_needs_a_valid_outcome(self):
        from factonio.entrypoints.agent_tools import make_pre_tool_call_hook

        hook = make_pre_tool_call_hook(None)
        tools = _tools()
        with isolated_hermes_home() as home:
            _register(home, max_retries=1)
            at_limit()
            assess_id = _spawn(tools)["retry_limit"]["assessment_task_id"]
            good = _full_fix(assess_id)
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": assess_id}):
                for meta in ({}, {"outcome": "complete_fix", "why": "w"}, "not json",
                             {**good, "inventory": good["inventory"][:0]}):
                    with self.subTest(meta=meta):
                        out = hook(tool_name="kanban_complete", args={"summary": "s", "metadata": meta})
                        self.assertEqual(out["action"], "block", out)
                        self.assertIn("assessment Card", out["message"])
                self.assertIsNone(hook(tool_name="kanban_complete", args={"summary": "s", "metadata": good}))
                self.assertIsNone(hook(tool_name="kanban_complete", args={"metadata": json.dumps(good)}))
                for outcome, bad in ((o, b) for o in ra.OUTCOMES for b in (None, "", "  ", 7)):
                    meta = {**good, "outcome": outcome, "recommendation": bad}
                    for sent in (meta, {k: v for k, v in meta.items() if k != "recommendation"}):
                        with self.subTest(outcome=outcome, sent=sent):
                            out = hook(tool_name="kanban_complete", args={"summary": "s", "metadata": sent})
                            self.assertIn("metadata.recommendation", (out or {}).get("message", ""))
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_b2"}):
                self.assertIsNone(hook(tool_name="kanban_complete", args={"summary": "s", "metadata": {}}))

    def test_assessment_and_verify_handoff_gates_share_one_metadata_parser(self):
        from factonio.entrypoints import agent_tools_retry, agent_tools_verify_handoff
        from factonio.entrypoints.agent_tools_common import completion_metadata

        for module in (agent_tools_retry, agent_tools_verify_handoff):
            self.assertIs(module.completion_metadata, completion_metadata)
            self.assertNotIn("json.loads", inspect.getsource(module))
        for args, expected in (({"metadata": '{"a": 1}'}, {"a": 1}), ({"metadata": {"a": 1}}, {"a": 1}),
                               ({"metadata": "not json"}, None), ({}, None), ("metadata", None)):
            with self.subTest(args=args):
                self.assertEqual(completion_metadata(args), expected)


class TestGuidance(unittest.TestCase):
    def test_guidance_states_the_limit_flow_and_drops_the_contradicting_advice(self):
        files = ("skills/orchestrator/SKILL.md", "skills/orchestrator/references/workflow-reference.md",
                 "docs/pipeline.md", "docs/cli-and-tools.md", "src/factonio/__init__.py",
                 "src/factonio/entrypoints/agent_tools_schemas.py", "skills/build/SKILL.md")
        for rel in files:
            text = (PLUGIN_ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                for retired in ("Attack the Premise on Retry 3", "Retry spiral breaker", "over budget, escalate",
                                "Attack the Premise probe", "allow_retry_overflow=True"):
                    self.assertNotIn(retired, text)
        skill = (PLUGIN_ROOT / "skills/orchestrator/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("never on silence", skill)
        assess = (PLUGIN_ROOT / "skills/assess/SKILL.md").read_text(encoding="utf-8")
        for needle in ra.OUTCOMES + ("`inventory`", "\"recommendation\"", "holdout/", "`why`"):
            self.assertIn(needle, assess)


PURE_CORE_CASES = (TestStampsAndDecisions, TestRetryAllowance, TestAssessmentOutcome, TestDecisionBinding)


def _cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for item in suite:
        yield from _cases(item) if isinstance(item, unittest.TestSuite) else (item,)


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: Optional[str]) -> unittest.TestSuite:
    """The zero-I/O cases first, so a failfast mutation run (`mutation-core`) kills a pure-core mutant before the
    slower shell cases run."""
    first = [loader.loadTestsFromTestCase(case) for case in PURE_CORE_CASES]
    rest = [test for test in _cases(tests) if not isinstance(test, PURE_CORE_CASES)]
    return unittest.TestSuite([*first, unittest.TestSuite(rest)])


if __name__ == "__main__":
    unittest.main()
