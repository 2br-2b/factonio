"""Superseded CI attempts: only the latest attempt of a check counts in the Merge Gate.

GitHub: `factonio.repos.inspect_pr_gate` over the GraphQL shape recorded on PR #498 head 14d62383 (a CANCELLED check
run replaced by a newer attempt of the same check). GitLab: the head-pipeline shape is pinned alongside.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


# ---------------------------------------------------------------------------------------------------------------
# 2. A superseded CANCELLED check run
# ---------------------------------------------------------------------------------------------------------------

HEAD = "14d62383719a7410eefaa5cebe3a94f9c2fb6ce5"
ACTIONS_APP = 15368
ARCHITECTURE_WORKFLOW = 440971888
CI_WORKFLOW = 430437761


def _run(name: str, conclusion: Optional[str], run_id: Optional[int], *, workflow: Optional[int] = ARCHITECTURE_WORKFLOW,
         app: Optional[int] = ACTIONS_APP, started: str = "2026-12-14T06:36:12Z",
         status: str = "COMPLETED") -> dict[str, Any]:
    """One `statusCheckRollup` CheckRun node, as GitHub serves it with the creation id and check-suite identity."""
    node: dict[str, Any] = {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
                            "startedAt": started, "completedAt": started, "detailsUrl": f"https://ci/{run_id}"}
    if run_id is not None:
        node["databaseId"] = run_id
    if app is not None:
        node["checkSuite"] = {"app": {"databaseId": app},
                              "workflowRun": None if workflow is None else {"workflow": {"databaseId": workflow}}}
    return node


# PR #498 at 14d62383 (`hermes factonio trail` d_a224c0aabdbf / d_5224d3bb049c): run 1089 (labeled event) was
# cancelled when run 1088 was re-run; the re-run's copied success keeps attempt 1's earlier timestamps but has the
# larger check-run id. GitHub's own rollup state stays FAILURE.
PR_498 = [
    _run("Architecture map & doc parity", "CANCELLED", 151445953800),
    _run("Architecture map & doc parity", "SUCCESS", 151445966893, started="2026-12-14T06:35:16Z"),
    _run("ARCHITECTURE.md freshness", "CANCELLED", 151445954285),
    _run("ARCHITECTURE.md freshness", "SUCCESS", 151445965580, started="2026-12-14T06:36:16Z"),
    _run("CI passed", "SUCCESS", 151457443414, workflow=CI_WORKFLOW),
]


class _GraphQL:
    """Fake `gh`: one single-page PR gate GraphQL node at ``HEAD`` with ``contexts`` and the rollup ``state``."""

    def __init__(self, contexts: list[dict[str, Any]], state: str) -> None:
        self.contexts, self.state, self.queries = contexts, state, []

    def __call__(self, args: list[str], **_: Any) -> subprocess.CompletedProcess:
        self.queries.extend(a.split("=", 1)[1] for a in args if a.startswith("query="))
        page = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
        pr = {"number": 498, "url": "https://github.com/acme/sample/pull/498", "title": "t", "state": "OPEN",
              "isDraft": False, "headRefName": "feat", "headRefOid": HEAD, "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
              "reviewThreads": {**page, "nodes": []},
              "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": {
                  "state": self.state, "contexts": {**page, "nodes": self.contexts}}}}]}}
        body = json.dumps({"data": {"repository": {"pullRequest": pr}}})
        return subprocess.CompletedProcess(args, 0, body, "")


class TestSupersededCancelledChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(isolated_hermes_home())

    def gate(self, contexts: list[dict[str, Any]], state: str = "FAILURE") -> dict[str, Any]:
        from factonio.repos import inspect_pr_gate

        fake = _GraphQL(contexts, state)
        with mock.patch("factonio.repos._run_gh", fake):
            gate = inspect_pr_gate("acme/sample", 498, check_trunk_drift=False, record_trail=False, source=None,
                                   raw_conclusions=True)
        self.queries = fake.queries
        return gate

    def consumers(self, gate: dict[str, Any]) -> tuple[str, Any]:
        """``(Mechanical Verification CI pre-gate status, deferred forge_checks unmet reason)`` over ``gate``."""
        from factonio.repos.pr_gate import split_conclusions
        from factonio.verification.deferred_criteria import deferral_ci_status
        from factonio.verification.formal import evaluate_ci_pre_gate

        ci = evaluate_ci_pre_gate(policy="always", rigor="standard", target_mode="pr", pr_gate_result=gate,
                                  expected_head_sha=HEAD)
        conclusions, public = split_conclusions(gate)
        _, why = deferral_ci_status("green", frozenset({"forge_checks"}), forge="github", checks=public["checks"],
                                    check_conclusions=conclusions, blocker_categories=public["blocker_categories"])
        return ci["status"], why

    def test_the_gate_asks_github_for_each_check_runs_creation_id_and_suite(self) -> None:
        self.gate(PR_498)
        fragments = [q.split("... on CheckRun", 1)[-1].split("... on StatusContext", 1)[0] for q in self.queries]
        self.assertTrue(fragments)
        for fragment in fragments:
            compact = " ".join(fragment.split())
            self.assertIn("databaseId", compact)
            self.assertIn("checkSuite { app { databaseId } workflowRun { workflow { databaseId } } }", compact)

    def test_a_cancelled_attempt_replaced_by_a_newer_success_is_ignored(self) -> None:
        gate = self.gate(PR_498)
        self.assertEqual(gate["checks"]["failed"], [], gate["blockers"])
        self.assertEqual((gate["ready_to_merge"], gate["checks_green"], gate["blockers"]), (True, True, []))
        self.assertEqual(self.consumers(gate), ("pass", None))

    def test_a_cancelled_check_without_a_newer_attempt_still_blocks(self) -> None:
        gate = self.gate([_run("ARCHITECTURE.md freshness", "SUCCESS", 151445965580),
                          _run("ARCHITECTURE.md freshness", "CANCELLED", 151445970000),
                          _run("CI passed", "SUCCESS", 151457443414, workflow=CI_WORKFLOW)])
        self.assertEqual(gate["checks"]["failed"], ["ARCHITECTURE.md freshness (cancelled)"])
        self.assertFalse(gate["ready_to_merge"])
        self.assertEqual(self.consumers(gate)[0], "fail")
        self.assertIsNotNone(self.consumers(gate)[1])

    def test_attempts_of_other_workflows_apps_or_without_ids_never_replace_a_failure(self) -> None:
        cases = {
            "another workflow": [_run("build", "FAILURE", 10, workflow=1), _run("build", "SUCCESS", 20, workflow=2)],
            "another app": [_run("build", "FAILURE", 10, app=1), _run("build", "SUCCESS", 20, app=2)],
            "no creation id": [_run("build", "CANCELLED", None), _run("build", "SUCCESS", 20)],
        }
        for name, contexts in cases.items():
            with self.subTest(name):
                gate = self.gate(contexts)
                self.assertFalse(gate["ready_to_merge"], gate)
                self.assertEqual(len(gate["checks"]["failed"]), 1, gate["checks"])

    def test_a_newer_pending_attempt_is_pending_not_failed(self) -> None:
        gate = self.gate([_run("build", "CANCELLED", 10), _run("build", None, 20, status="IN_PROGRESS")], "PENDING")
        self.assertEqual((gate["checks"]["failed"], gate["checks"]["pending"]), ([], ["build"]))
        self.assertEqual(self.consumers(gate)[0], "pending")


class TestLatestCheckAttemptsCore(unittest.TestCase):
    """Pure core: `gate_rules.latest_check_attempts` / `effective_rollup_state` edge cases."""

    def latest(self, contexts: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
        from factonio.repos.gate_rules import latest_check_attempts

        return latest_check_attempts(contexts)

    def test_kept_preserves_order_and_superseded_is_sorted_by_id(self) -> None:
        status = {"__typename": "StatusContext", "context": "build", "state": "FAILURE"}
        contexts = [_run("b", "FAILURE", 30), status, _run("a", "CANCELLED", 20), _run("a", "SUCCESS", 40),
                    _run("b", "SUCCESS", 50), _run("a", "FAILURE", 10)]
        kept, superseded = self.latest(contexts)
        self.assertEqual(kept, [status, contexts[3], contexts[4]])
        self.assertEqual(superseded, [{"name": "a", "conclusion": "FAILURE", "id": 10},
                                      {"name": "a", "conclusion": "CANCELLED", "id": 20},
                                      {"name": "b", "conclusion": "FAILURE", "id": 30}])
        self.assertEqual(len(contexts), 6)

    def test_a_null_workflow_run_is_its_own_workflow(self) -> None:
        kept, superseded = self.latest([_run("x", "FAILURE", 1, workflow=None), _run("x", "SUCCESS", 2, workflow=None),
                                        _run("x", "FAILURE", 3)])
        self.assertEqual([c["databaseId"] for c in kept], [2, 3])
        self.assertEqual([s["id"] for s in superseded], [1])

    def test_incomplete_identity_never_replaces_nor_is_replaced(self) -> None:
        malformed = {
            "bool id": {**_run("x", "FAILURE", 1), "databaseId": True},
            "string id": {**_run("x", "FAILURE", 1), "databaseId": "1"},
            "zero id": _run("x", "FAILURE", 0),
            "no app": _run("x", "FAILURE", 1, app=None),
            "bool app": {**_run("x", "FAILURE", 1), "checkSuite": {"app": {"databaseId": True}, "workflowRun": None}},
            "missing workflowRun": {**_run("x", "FAILURE", 1), "checkSuite": {"app": {"databaseId": ACTIONS_APP}}},
            "workflow without id": {**_run("x", "FAILURE", 1),
                                    "checkSuite": {"app": {"databaseId": ACTIONS_APP}, "workflowRun": {}}},
            "empty name": _run(" ", "FAILURE", 1),
        }
        for label, node in malformed.items():
            with self.subTest(label):
                kept, superseded = self.latest([node, _run(node["name"], "SUCCESS", 2), _run("x", "SUCCESS", 3)])
                self.assertIn(node, kept)
                self.assertNotIn(1, [s["id"] for s in superseded])

    def test_equal_ids_are_both_kept(self) -> None:
        kept, superseded = self.latest([_run("x", "FAILURE", 5), _run("x", "SUCCESS", 5)])
        self.assertEqual((len(kept), superseded), (2, []))

    def test_effective_rollup_is_success_only_when_every_condition_holds(self) -> None:
        from factonio.repos.gate_rules import effective_rollup_state

        dropped = [{"name": "x", "conclusion": "CANCELLED", "id": 1}]
        base: dict[str, Any] = {"failed": [], "pending": [], "approval_gates": [], "truncated": False,
                                "superseded": dropped}
        self.assertEqual(effective_rollup_state("FAILURE", **base), "SUCCESS")
        self.assertEqual(effective_rollup_state("ERROR", **base), "SUCCESS")
        keeps = {"PENDING": ("PENDING", {}), "SUCCESS": ("SUCCESS", {}), "None": (None, {}),
                 "failed": ("FAILURE", {"failed": ["y (failure)"]}), "pending": ("FAILURE", {"pending": ["y"]}),
                 "truncated": ("FAILURE", {"truncated": True}), "approval": ("FAILURE", {"approval_gates": ["g"]}),
                 "no drop": ("FAILURE", {"superseded": []}),
                 "only passing drops": ("FAILURE", {"superseded": [{"name": "x", "conclusion": "SUCCESS", "id": 1},
                                                                    {"name": "y", "conclusion": None, "id": 2}]})}
        for label, (raw, override) in keeps.items():
            with self.subTest(label):
                self.assertEqual(effective_rollup_state(raw, **{**base, **override}), raw)


class TestSupersededGateFields(unittest.TestCase):
    def test_the_gate_reports_raw_rollup_and_counts_only_latest_attempts(self) -> None:
        from factonio.repos import inspect_pr_gate
        from factonio.repos.pr_gate import split_conclusions

        with isolated_hermes_home(), mock.patch("factonio.repos._run_gh", _GraphQL(PR_498, "FAILURE")):
            gate = inspect_pr_gate("acme/sample", 498, check_trunk_drift=False, record_trail=False, source=None,
                                   raw_conclusions=True)
        self.assertEqual((gate["head_rollup_state"], gate["head_rollup_state_raw"]), ("SUCCESS", "FAILURE"))
        self.assertEqual(gate["superseded_checks"], [
            {"name": "Architecture map & doc parity", "conclusion": "CANCELLED", "id": 151445953800},
            {"name": "ARCHITECTURE.md freshness", "conclusion": "CANCELLED", "id": 151445954285}])
        self.assertEqual([c["name"] for c in gate["check_details"]],
                         ["Architecture map & doc parity", "ARCHITECTURE.md freshness", "CI passed"])
        self.assertEqual([c["raw"] for c in split_conclusions(gate)[0]], ["SUCCESS", "SUCCESS", "SUCCESS"])


class _Glab:
    """A scripted `glab` runner for `GitLabForgeAdapter.inspect_change` (MR, approvals, jobs, discussions, pipelines)."""

    def __init__(self, head_pipeline: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
        self.head_pipeline, self.jobs, self.paths = head_pipeline, jobs, []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess:
        path = argv[-1]
        self.paths.append(path)
        if path.endswith("/merge_requests/7"):
            out: Any = {"iid": 7, "state": "opened", "sha": "ab" * 20, "source_branch": "feat",
                        "target_branch": "main", "source_project_id": 10, "target_project_id": 10,
                        "head_pipeline": self.head_pipeline}
        elif path.endswith("/approvals"):
            out = {"approved": True}
        elif "/jobs?" in path:
            out = self.jobs
        else:
            out = []
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")


class TestGitLabPipelineAttempts(unittest.TestCase):
    """GitLab already serves only the latest attempt: the MR's head pipeline and its non-retried jobs."""

    def inspect(self, pipeline: dict[str, Any], jobs: list[dict[str, Any]]) -> tuple[list[tuple[str, str]], _Glab]:
        from factonio.adapters.forges import GitLabForgeAdapter
        from factonio.foundation import git_cli

        adapter = GitLabForgeAdapter()
        fake = _Glab(pipeline, jobs)
        with git_cli.use_runner(fake):
            state = adapter.inspect_change(adapter.parse_spec("https://gitlab.com/grp/svc"), 7)
        return [(c.name, c.status) for c in state.checks], fake

    def test_the_newest_pipeline_replaces_a_cancelled_one_and_retried_jobs_are_never_read(self) -> None:
        checks, fake = self.inspect({"id": 10, "sha": "ab" * 20, "status": "success"},
                                    [{"id": 101, "name": "unit", "status": "success"}])
        self.assertEqual(checks, [("unit", "pass")])
        jobs_paths = [p for p in fake.paths if "/jobs?" in p]
        self.assertEqual(len(jobs_paths), 1)
        self.assertIn("/pipelines/10/jobs?", jobs_paths[0])
        self.assertNotIn("include_retried", jobs_paths[0])

    def test_a_cancelled_head_pipeline_still_blocks(self) -> None:
        checks, _ = self.inspect({"id": 10, "sha": "ab" * 20, "status": "canceled"},
                                 [{"id": 101, "name": "unit", "status": "canceled"}])
        self.assertIn(("unit", "fail"), checks)


if __name__ == "__main__":
    unittest.main()
