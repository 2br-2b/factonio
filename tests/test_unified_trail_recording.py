"""Unified domain-owned trail recording: `pr_gate`, stack `pr_gate`, `merge_pr` and `harness_audit` rows
are written once by the domain functions, identically for domain calls, the CLI, Agent Tools and the
Dashboard API, with no duplicate rows and no false-positive `trail --audit` gate loosening."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import auto_policy_gate

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

REPO = "acme/sample"
WORKSTREAM = "acme-sample-par"
SHA_A = "a" * 40
SHA_B = "b" * 40
TRAIL_KEYS = {"decision", "phase", "result", "evidence", "why", "actor", "workstream", "card_id", "repo_slug"}


@contextlib.contextmanager
def _no_worker_env() -> Iterator[None]:
    saved = {k: os.environ.pop(k, None) for k in ("HERMES_TENANT", "HERMES_KANBAN_TASK")}
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def _pr_node(number: int, *, head: str, base: str, sha: str, failed: tuple[str, ...] = ()) -> dict[str, Any]:
    contexts = [{"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    contexts += [{"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": "FAILURE"} for n in failed]
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
    return {
        "number": number, "url": f"https://github.com/{REPO}/pull/{number}", "title": f"PR {number}",
        "state": "OPEN", "isDraft": False, "headRefName": head, "headRefOid": sha, "baseRefName": base,
        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
        "reviewThreads": {**page, "nodes": []},
        "commits": {"nodes": [{"commit": {"oid": sha, "statusCheckRollup": {
            "state": "FAILURE" if failed else "SUCCESS", "contexts": {**page, "nodes": contexts},
        }}}]},
    }


class FakeGh:
    """`factonio.repos._run_gh` stand-in serving PR #21 (on main) and stacked PR #22 (on feat/a)."""

    def __init__(self, *, failed: tuple[str, ...] = ()) -> None:
        self.prs = {
            21: _pr_node(21, head="feat/a", base="main", sha=SHA_A, failed=failed),
            22: _pr_node(22, head="feat/b", base="feat/a", sha=SHA_B),
        }
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:2] == ["api", "graphql"]:
            number = int(next(a.split("=", 1)[1] for a in args if a.startswith("number=")))
            out: Any = {"data": {"repository": {"pullRequest": self.prs[number], "defaultBranchRef": {"name": "main"}}}}
        elif args[:2] == ["pr", "merge"]:
            out = ""
        elif args[:2] == ["pr", "view"]:
            out = {"state": "MERGED", "mergedAt": "2026-11-28T12:00:00Z", "baseRefName": "main"}
        else:
            raise AssertionError(f"unexpected gh call {args}")
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(out) if out != "" else "", "")


class _Ctx:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}
        self.cli: dict[str, Any] = {}

    def register_tool(self, **kw: Any) -> None:
        self.tools[kw["name"]] = kw

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"setup_fn": setup_fn, "handler_fn": handler_fn}


def _tool(name: str):
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _Ctx()
    register_tools(ctx)
    handler = ctx.tools[name]["handler"]
    return lambda args: json.loads(handler(args))


def _cli(*argv: str) -> tuple[int, str]:
    from factonio.entrypoints.commands import register_cli

    ctx = _Ctx()
    register_cli(ctx, PLUGIN_ROOT)
    parser = argparse.ArgumentParser(prog="hermes factonio")
    ctx.cli["factonio"]["setup_fn"](parser)
    out, code = io.StringIO(), 0
    with contextlib.redirect_stdout(out):
        try:
            ctx.cli["factonio"]["handler_fn"](parser.parse_args(list(argv)))
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue()


def _api_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location("factonio_test_unified_trail_api", PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/factonio")
    return TestClient(app)


def _rows(decision: str) -> list[dict[str, Any]]:
    from factonio import trail

    return list(reversed([r for r in trail.query_decisions(limit=500) if r["decision"] == decision]))


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x"}
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=path, check=True, env=env, capture_output=True)
    return path


class _Base(unittest.TestCase):
    STORES = False  # landing suites need Factonio's kanban.db and trail.db

    def setUp(self) -> None:
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home(stores=self.STORES))
        stack.enter_context(_no_worker_env())
        from factonio.repos import add_repo

        self.checkout = _git_repo(self.home / "dev" / "sample")
        add_repo(REPO, local_path=str(self.checkout), clone=False, inspect_remote=False)
        # The fake PR heads are absent from this real checkout, which a pinned merge refuses; trail parity is the
        # subject here, so the formal_spec gate (pinned in tests/test_pr_gate_and_git.py) is stubbed.
        stack.enter_context(mock.patch("factonio.repos.pr_gate._local_formal_spec_gate", return_value=None))

    def assert_audit_has_no_gate_loosening(self) -> None:
        from factonio import trail

        audit = trail.audit_trail_evidence()
        self.assertTrue(audit["ok"], audit)
        self.assertEqual(audit["counts"]["gate_loosening"], 0, audit["findings"])


class TestPrGateParity(_Base):
    def _expected(self, row: dict[str, Any]) -> dict[str, Any]:
        return {k: row[k] for k in ("decision", "phase", "result", "why", "evidence", "repo_slug")}

    def test_domain_cli_and_tool_record_one_identical_row_each(self):
        from factonio.repos import inspect_pr_gate

        gh = FakeGh(failed=("unit",))
        with mock.patch("factonio.repos._run_gh", gh):
            gate = inspect_pr_gate(REPO, 21, workstream=WORKSTREAM, card_id="t_dom", actor="orchestrator")
            self.assertEqual(len(_rows("change_gate")), 1)
            code, _ = _cli("--json", "change-gate", REPO, "21")
            self.assertEqual(len(_rows("change_gate")), 2)
            with mock.patch.dict(os.environ, {"HERMES_TENANT": WORKSTREAM, "HERMES_KANBAN_TASK": "t_tool"}):
                out = _tool("factonio_change_gate")({"repo": REPO, "change_id": 21})
        self.assertFalse(gate["ready_to_merge"])
        self.assertEqual(code, 1, "a blocked gate still exits 1")
        self.assertEqual(out["blocker_category"], "ci_failed")

        domain, cli, tool = _rows("change_gate")
        self.assertTrue(TRAIL_KEYS <= set(domain))
        self.assertEqual(self._expected(domain), self._expected(cli))
        self.assertEqual(self._expected(domain), self._expected(tool))
        self.assertEqual(
            (domain["result"], domain["phase"], domain["repo_slug"], domain["why"]),
            ("blocked", "gate", "acme-sample", "Failed checks: unit (failure)"),
        )
        self.assertEqual(domain["evidence"], {
            "change_id": 21, "head_sha": SHA_A, "url": f"https://github.com/{REPO}/pull/21", "blocker_category": "ci_failed",
            "checks_passed": 1, "checks_failed": 1, "checks_pending": 0,
        })
        self.assertEqual((domain["workstream"], domain["card_id"], domain["actor"]), (WORKSTREAM, "t_dom", "orchestrator"))
        self.assertEqual((cli["workstream"], cli["card_id"], cli["actor"]), ("", "", "orchestrator"))
        self.assertEqual((tool["workstream"], tool["card_id"], tool["actor"]), (WORKSTREAM, "t_tool", "worker"))
        self.assert_audit_has_no_gate_loosening()

    def test_record_trail_false_writes_nothing(self):
        from factonio.repos import inspect_pr_gate, inspect_stack_gate

        with mock.patch("factonio.repos._run_gh", FakeGh()):
            self.assertTrue(inspect_pr_gate(REPO, 21, record_trail=False)["ok"])
            self.assertTrue(inspect_stack_gate(REPO, [22, 21], record_trail=False)["ok"])
        self.assertEqual(_rows("change_gate"), [])

    def test_stack_gate_records_one_row_not_one_per_pr(self):
        from factonio.repos import inspect_stack_gate

        with mock.patch("factonio.repos._run_gh", FakeGh()):
            stack = inspect_stack_gate(REPO, [22, 21], workstream=WORKSTREAM)
            code, _ = _cli("--json", "change-gate", REPO, "--stack", "22,21")
            tool = _tool("factonio_change_gate")({"repo": REPO, "stack_change_ids": [22, 21], "workstream": WORKSTREAM})
        self.assertEqual(stack["order"], [21, 22])
        self.assertEqual((code, tool["order"]), (0, [21, 22]))
        rows = _rows("change_gate")
        self.assertEqual(len(rows), 3, "one row per stack call, none for the per-PR inspections")
        for row in rows:
            self.assertEqual((row["result"], row["phase"]), ("ready", "gate"))
            self.assertEqual(row["why"], "All stacked PRs clear every merge gate category")
            self.assertEqual(row["evidence"]["stack_change_ids"], [22, 21])
            self.assertEqual(row["evidence"]["order"], [21, 22])
        self.assertEqual([r["workstream"] for r in rows], [WORKSTREAM, "", WORKSTREAM])

    def test_invalid_input_records_nothing(self):
        from factonio.repos import inspect_stack_gate

        with self.assertRaises(ValueError):
            inspect_stack_gate(REPO, [])
        self.assertFalse(_tool("factonio_change_gate")({"repo": REPO, "stack_change_ids": "21"})["ok"])
        self.assertEqual(_rows("change_gate"), [])


class TestMergeParity(_Base):
    STORES = True

    def test_merge_records_exactly_one_merge_row_and_no_gate_row(self):
        from factonio.repos import merge_pr

        with mock.patch("factonio.repos._run_gh", FakeGh()), auto_policy_gate():
            res = merge_pr(REPO, 21, expected_head_sha=SHA_A, workstream=WORKSTREAM, card_id="t_m", actor="orchestrator")
            tool = _tool("factonio_land_change")({"repo": REPO, "change_id": 21, "expected_head_sha": SHA_A, "workstream": WORKSTREAM})
        self.assertTrue(res["merged"] and tool["merged"])
        self.assertEqual(_rows("change_gate"), [], "merge's internal gate inspection never records a pr_gate row")
        domain, via_tool = _rows("land_change")
        for row in (domain, via_tool):
            self.assertEqual((row["result"], row["phase"], row["repo_slug"]), ("merged", "merge", "acme-sample"))
            self.assertEqual(row["evidence"], {
                "change_id": 21, "repo": REPO, "head_sha": SHA_A, "expected_head_sha": SHA_A, "landed_sha": None,
                "method": "squash", "delete_branch": True, "merged": True, "url": f"https://github.com/{REPO}/pull/21",
                "worktree_cleanup": {"removed": [], "detached": [], "pruned_metadata": [], "branches_deleted": [],
                                     "errors": [], "held": [{"worktree": None, "branch": "feat/a",
                                                             "reason": "is not a Factonio worker branch"}]},
            })
            self.assertEqual(row["why"], "Change #21 merged")
        self.assertEqual((domain["card_id"], via_tool["card_id"]), ("t_m", ""))
        self.assert_audit_has_no_gate_loosening()

    def test_refusals_are_scrubbed_and_overrides_stay_in_evidence(self):
        from factonio import trail
        from factonio.repos import merge_pr

        with mock.patch("factonio.repos._run_gh", FakeGh()):
            stacked = merge_pr(REPO, 22, workstream=WORKSTREAM)
            stale = merge_pr(REPO, 21, expected_head_sha=SHA_B, allow_patch_continuity=False, workstream=WORKSTREAM)
        bogus_gh = FakeGh()
        with mock.patch("factonio.repos._run_gh", bogus_gh):
            bogus = merge_pr(REPO, 21, method="octopus; rm -rf", workstream=WORKSTREAM, record_trail=True)
        self.assertIn("allow_stacked_merge=True", stacked["error"], "the caller still sees the override hint")
        self.assertFalse(stale["ok"])
        self.assertEqual((bogus["ok"], bogus["merged"], bogus["queued"]), (False, False, False))
        self.assertEqual(bogus_gh.calls, [], "an invalid method fails closed before any gh call")
        refused_stacked, refused_stale, refused_method = _rows("land_change")
        self.assertEqual(refused_stacked["result"], "refused")
        self.assertEqual(
            refused_stacked["why"], "Refused stacked Change #22 on 'feat/a': merge the stack bottom-up and restack"
        )
        self.assertNotIn("allow_stacked_merge", json.dumps(refused_stacked))
        self.assertIn("HEAD mismatch", refused_stale["why"])
        self.assertEqual(refused_method["result"], "refused")
        self.assertIsNone(refused_method["evidence"]["method"], "caller text never reaches evidence")
        self.assert_audit_has_no_gate_loosening()

        with mock.patch("factonio.repos._run_gh", FakeGh()):
            forced = merge_pr(REPO, 22, allow_stacked_merge=True, workstream=WORKSTREAM)
        self.assertTrue(forced["merged"])
        override = _rows("land_change")[-1]
        self.assertIs(override["evidence"]["allow_stacked_merge"], True)
        audit = trail.audit_trail_evidence()
        self.assertEqual(audit["counts"]["gate_loosening"], 1, "a real override is still flagged")

    def test_inspect_patch_id_and_restack_never_record_gate_rows(self):
        from factonio.repos import inspect_pr_patch_id, restack_pr

        with mock.patch("factonio.repos._run_gh", FakeGh()):
            inspect_pr_patch_id(REPO, 21)
            self.assertEqual(_rows("change_gate"), [])
            restacked = restack_pr(REPO, 21, dry_run=True, workstream=WORKSTREAM)
        self.assertEqual(restacked["old_head_sha"], SHA_A, "restack inspected the live PR gate")
        self.assertEqual(len(_rows("restack_change")), 1, "restack records only its own row")
        self.assertEqual(_rows("change_gate"), [])


class TestHarnessAuditParity(_Base):
    def test_domain_cli_tool_and_dashboard_record_one_row_each(self):
        from factonio.harness import audit_harness

        domain = audit_harness(REPO, workstream=WORKSTREAM, card_id="t_h")
        self.assertEqual(len(_rows("harness_audit")), 1)
        code, out = _cli("--json", "harness", "audit", REPO)
        self.assertEqual(len(_rows("harness_audit")), 2)
        audit_tool = _tool("factonio_bootstrap_verify")  # registered outside the worker run (owner-only there)
        with mock.patch.dict(os.environ, {"HERMES_TENANT": WORKSTREAM, "HERMES_KANBAN_TASK": "t_w"}):
            tool = audit_tool({"action": "audit", "repo": REPO})
        self.assertEqual(len(_rows("harness_audit")), 3)
        r = _api_client().post("/api/plugins/factonio/repos/acme-sample/harness/audit", json={})
        self.assertEqual(r.status_code, 200, r.text)

        self.assertEqual(domain["severity"], "missing")
        self.assertEqual((code, json.loads(out)["severity"]), (1, "missing"), "a drifted audit still exits 1")
        self.assertEqual(tool["severity"], "missing")
        rows = _rows("harness_audit")
        self.assertEqual(len(rows), 4)
        for row in rows:
            self.assertEqual((row["phase"], row["result"], row["repo_slug"]), ("harness", "missing", "acme-sample"))
            self.assertEqual(row["why"], "Harness audit: severity missing")
            self.assertEqual(row["evidence"], {**rows[0]["evidence"]})
            self.assertEqual(
                set(row["evidence"]),
                {"drifted", "severity", "drift_classification", "base_ref", "base_commit", "head_commit",
                 "stale_invariants", "manifest_errors"},
            )
        self.assertEqual(
            [(row["actor"], row["workstream"], row["card_id"]) for row in rows],
            [("orchestrator", WORKSTREAM, "t_h"), ("orchestrator", "", ""), ("worker", WORKSTREAM, "t_w"), ("human", "", "")],
        )
        self.assert_audit_has_no_gate_loosening()

    def test_record_trail_false_and_invalid_input_write_nothing(self):
        from factonio.harness import audit_harness

        self.assertEqual(audit_harness(REPO, record_trail=False)["severity"], "missing")
        with self.assertRaises(ValueError):
            audit_harness(REPO, base_ref="definitely-not-a-ref")
        self.assertEqual(_rows("harness_audit"), [])


def _seed_board(db_path: Path, cards: list[tuple[str, str, str, int, dict[str, Any]]]) -> None:
    """Seed Hermes's real kanban schema with ``(id, title, workstream, created_at, run_metadata)`` cards."""
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(db_path=db_path) as conn:
        for card_id, title, workstream, created, meta in cards:
            skill = "factonio:implement" if title.startswith("[implement]") else "factonio:verify-diff"
            skill = "factonio:verify-blackbox" if title.startswith("[verify:blackbox]") else skill
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at) VALUES (?, ?, 'factonio', 'done', ?, ?, ?)",
                (card_id, title, workstream, json.dumps([skill]), created),
            )
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
                "VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                (card_id, created, created + 1, json.dumps(meta)),
            )


class TestUpdateRepoTrail(_Base):
    """Every successful `update_repo` (domain, CLI, Agent Tool, Dashboard) appends one immutable row naming its actor."""

    URL = "/api/plugins/factonio/repos/acme-sample"

    def test_each_surface_records_one_row_with_its_actor_and_field_names_only(self):
        from factonio.repos import update_repo

        update_repo(REPO, merge_policy="auto", max_retries=4)
        code, _ = _cli("--json", "update", REPO, "--merge-policy", "ask")
        self.assertEqual(code, 0)
        self.assertEqual(_tool("factonio_update_repo")({"repo": REPO, "design_provider": "off"})["updated_fields"],
                         ["design_provider"])
        r = _api_client().patch(self.URL, json={"confirmed": True, "generated_rebuild_command": ["make", "secret-gen"]})
        self.assertEqual(r.status_code, 200, r.text)
        rows = _rows("update_repo")
        self.assertEqual([(row["actor"], row["evidence"]) for row in rows], [
            ("orchestrator", {"updated_fields": ["max_retries", "merge_policy"], "repo": REPO}),
            ("cli", {"updated_fields": ["merge_policy"], "repo": REPO}),
            ("orchestrator", {"updated_fields": ["design_provider"], "repo": REPO}),
            ("human", {"updated_fields": ["generated_rebuild_command"], "repo": REPO}),
        ])
        for row in rows:
            self.assertEqual((row["phase"], row["result"], row["repo_slug"], row["workstream"]), ("gate", "updated", "acme-sample", ""))
        self.assertEqual(rows[0]["why"], "Updated repository settings: max_retries, merge_policy")
        self.assertNotIn("secret-gen", json.dumps(rows))
        self.assert_audit_has_no_gate_loosening()

    def test_refused_unconfirmed_and_failed_updates_write_no_row(self):
        from factonio.repos import RepoNotFoundError, update_repo

        client = _api_client()
        before = (self.home / "plugin-data" / "factonio" / "repos.json").read_bytes()
        for body in ({"merge_policy": "ask"}, {"confirmed": False, "merge_policy": "ask"}, {"confirmed": "true", "merge_policy": "ask"},
                     {"confirmed": 1, "merge_policy": "ask"}, {"confirmed": None, "merge_policy": "ask"}, {"confirmed": True},
                     {"confirmed": True, "merge_policy": "always"}, {"confirmed": True, "actor": "cli", "merge_policy": "ask"},
                     {"confirmed": True, "repo": "evil/x"}, ["confirmed"]):
            with self.subTest(body=body):
                self.assertEqual(client.patch(self.URL, json=body).status_code, 422)
        self.assertEqual(client.patch("/api/plugins/factonio/repos/nope", json={"confirmed": True, "merge_policy": "ask"}).status_code, 404)
        with self.assertRaises(ValueError):
            update_repo(REPO, merge_policy="always")
        with self.assertRaises(RepoNotFoundError):
            update_repo("nope/missing", merge_policy="ask")
        with self.assertRaises(ValueError):
            update_repo(REPO)
        self.assertNotEqual(_cli("--json", "update", REPO, "--max-fix-rounds", "0")[0], 0)
        self.assertEqual((self.home / "plugin-data" / "factonio" / "repos.json").read_bytes(), before)
        self.assertEqual(_rows("update_repo"), [])


class TestMergeWorkstreamInference(_Base):
    """`merge_pr(..., workstream=None)` recovers its workstream from kanban.db, read-only and fail-closed."""

    STORES = True

    WS = "acme-sample-workstream"
    PR21 = {"repo": REPO, "pr_number": 21}

    def _merge(self, **kw: Any) -> tuple[dict[str, Any], dict[str, Any], mock.MagicMock]:
        from factonio.repos import merge_pr, publish_merge

        snap = mock.MagicMock(wraps=publish_merge.capture_metrics_snapshot)
        with mock.patch("factonio.repos._run_gh", FakeGh()), mock.patch.object(publish_merge, "capture_metrics_snapshot", snap):
            res = merge_pr(REPO, 21, expected_head_sha=SHA_A, **kw)
        return res, _rows("land_change")[-1], snap

    def _board(self) -> Path:
        return Path(os.environ["HERMES_KANBAN_DB"])

    def test_blank_workstream_is_inferred_for_trail_row_and_metrics_snapshot(self):
        from factonio import trail

        _seed_board(self._board(), [
            ("t_imp69", "[implement] sample feature", self.WS, 100, self.PR21),
            ("t_vd69", "[verify:diff] acme/sample#21", self.WS, 200, {"verdict": "pass"}),
            ("t_vb69", "[verify:blackbox] acme/sample#21", self.WS, 250, {"verdict": "pass"}),
            ("t_other", "[implement] other PR", "acme-sample-other", 300, {"repo": REPO, "pr_number": 99}),
        ])
        for blank in (None, "", "   "):
            res, row, snap = self._merge(workstream=blank)
            self.assertTrue(res["merged"])
            self.assertEqual((row["workstream"], row["card_id"]), (self.WS, "t_imp69"), repr(blank))
            self.assertEqual(snap.call_args.kwargs["workstream"], self.WS, "the merge metrics snapshot gets it too")
        visible = [r for r in trail.query_decisions(limit=50, workstream=self.WS) if r["decision"] == "land_change"]
        self.assertEqual(len(visible), 3, "rows are visible to /trail?workstream=<ws>")

    def test_explicit_card_id_is_kept_when_workstream_is_inferred(self):
        _seed_board(self._board(), [("t_imp69", "[implement] sample", self.WS, 100, self.PR21)])
        _res, row, _snap = self._merge(workstream=None, card_id="t_mine")
        self.assertEqual((row["workstream"], row["card_id"]), (self.WS, "t_mine"))

    def test_explicit_workstream_is_never_overridden(self):
        _seed_board(self._board(), [("t_imp69", "[implement] sample", self.WS, 100, self.PR21)])
        _res, row, snap = self._merge(workstream="explicit-ws", card_id=None)
        self.assertEqual((row["workstream"], row["card_id"]), ("explicit-ws", ""))
        self.assertEqual(snap.call_args.kwargs["workstream"], "explicit-ws")

    def test_ambiguous_zero_and_absent_board_fail_closed_without_creating_kanban_db(self):
        board = self._board()
        board.unlink()
        res, row, snap = self._merge(workstream=None)
        self.assertEqual((res["merged"], res["check"], row["workstream"], row["card_id"]), (False, "verify_state", "", ""))
        self.assertIn("kanban.db is missing", res["error"])
        snap.assert_not_called()
        self.assertFalse(board.exists(), "neither inference nor the land gate creates kanban.db")

        _seed_board(board, [("t_x", "[implement] other", self.WS, 100, {"repo": REPO, "pr_number": 99})])
        _res, row, _snap = self._merge(workstream=None)
        self.assertEqual((row["workstream"], row["card_id"]), ("", ""), "zero matches")

        _seed_board(board, [
            ("t_a", "[implement] a", self.WS, 100, self.PR21),
            ("t_b", "[implement] b", "acme-sample-rival", 200, self.PR21),
        ])
        _res, row, _snap = self._merge(workstream=None)
        self.assertEqual((row["workstream"], row["card_id"]), ("", ""), "ambiguous multi-workstream match")

    def test_unreadable_board_fails_closed(self):
        self._board().write_bytes(b"not a sqlite database at all" * 64)
        _res, row, _snap = self._merge(workstream=None)
        self.assertEqual((row["workstream"], row["card_id"]), ("", ""))


class TestInferMergeTrailContext(unittest.TestCase):
    """Pure core: deterministic workstream/card selection over (task, runs) pairs."""

    @staticmethod
    def _card(card_id: str, workstream: Any, created: Any, *, phase: str = "implement", number: int = 21,
              repo: str = REPO) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        title = "[implement] x" if phase == "implement" else "[verify:diff] x"
        task = {"id": card_id, "title": title, "workstream": workstream, "skills": json.dumps([f"factonio:{phase}"]),
                "body": "", "result": "", "created_at": created}
        return task, [{"metadata": json.dumps({"repo": repo, "pr_number": number})}]

    def test_selects_newest_implement_else_newest_card(self):
        from factonio.repos.publish_merge import infer_merge_trail_context as infer

        cards = [self._card("t_i1", "ws", 10), self._card("t_i2", "ws", 20), self._card("t_v", "ws", 30, phase="verify-diff")]
        self.assertEqual(infer(REPO, 21, cards), ("ws", "t_i2"))
        self.assertEqual(infer("ACME/Sample", 21, cards), ("ws", "t_i2"), "repo match is case-insensitive")
        tie = [self._card("t_a", "ws", 10), self._card("t_b", "ws", 10)]
        self.assertEqual(infer(REPO, 21, tie), ("ws", "t_b"), "ties break by id")
        only_verify = [self._card("t_v1", "ws", 5, phase="verify-diff"), self._card("t_v2", "ws", 9, phase="verify-diff")]
        self.assertEqual(infer(REPO, 21, only_verify), ("ws", "t_v2"))
        self.assertEqual(infer(REPO, 21, [self._card("t_n", "ws", float("nan"))]), ("ws", "t_n"))

    def test_fails_closed_on_bad_inputs_blank_workstreams_and_ambiguity(self):
        from factonio.repos.publish_merge import infer_merge_trail_context as infer

        cards = [self._card("t_i", "ws", 1)]
        for repo, number in ((None, 21), ("", 21), ("  ", 21), (REPO, True), (REPO, 0), (REPO, -3), (REPO, "21"), (REPO, 21.0)):
            self.assertEqual(infer(repo, number, cards), (None, None), (repo, number))
        self.assertEqual(infer(REPO, 21, []), (None, None))
        self.assertEqual(infer(REPO, 22, cards), (None, None), "other PR number")
        self.assertEqual(infer("acme/other", 21, cards), (None, None), "other repo")
        for blank in (None, "", "  ", 7):
            self.assertEqual(infer(REPO, 21, [self._card("t_b", blank, 1)]), (None, None), repr(blank))
        self.assertEqual(infer(REPO, 21, [self._card("t_a", "ws", 1), self._card("t_b", "ws2", 2)]), (None, None))
        self.assertEqual(infer(REPO, 21, [self._card("t_a", "ws", 1), self._card("t_b", " ws ", 2)]), ("ws", "t_b"))


if __name__ == "__main__":
    unittest.main()
