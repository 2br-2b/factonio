"""Clean-room tests for the GraphQL PR gate (pagination, retries, blocker categories, approval gates, review automation,
flake signal, review-bot threads), merge readback/local sync, git patch helpers, tiered trunk drift, patch
continuity and the stack gate."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import (
    HEAD_SHA,
    FakeGh,
    Gh,
    Repo,
    _check,
    _commit,
    _git,
    _git_env,
    _make_origin,
    _page,
    _pr,
    _pr_node,
    _proc,
    _status,
    _thread,
    auto_policy_gate,
)

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

LEGACY_KEYS = (
    "ok", "repo", "pr_number", "url", "title", "state", "is_draft", "head_branch", "head_sha",
    "base_branch", "mergeable", "merge_state_status", "checks", "checks_green", "ready_to_merge", "blockers",
)
NEW_KEYS = ("review_decision", "unresolved_threads", "blocker_category", "head_rollup_state")


def _gate(fixture: dict, **kwargs: Any) -> dict:
    from factonio.repos import inspect_pr_gate

    with mock.patch("factonio.repos._run_gh", FakeGh(fixture, **kwargs)):
        return inspect_pr_gate("acme/sample", 12)


def _gate_node(node: dict, **kwargs: Any) -> dict:
    from factonio.repos import inspect_pr_gate

    with mock.patch("factonio.repos._run_gh", Gh({int(node["number"]): node})):
        return inspect_pr_gate("acme/sample", int(node["number"]), **kwargs)


class TestGraphqlPrGate(unittest.TestCase):
    def test_ready_pr_preserves_legacy_keys_and_adds_new_keys(self):
        with isolated_hermes_home():
            fake = FakeGh(_pr())
            from factonio.repos import inspect_pr_gate

            with mock.patch("factonio.repos._run_gh", fake):
                gate = inspect_pr_gate("acme/sample", 12)
            for key in (*LEGACY_KEYS, *NEW_KEYS):
                self.assertIn(key, gate)
            self.assertTrue(gate["ok"])
            self.assertTrue(gate["ready_to_merge"])
            self.assertTrue(gate["checks_green"])
            self.assertEqual(gate["blockers"], [])
            self.assertIsNone(gate["blocker_category"])
            self.assertEqual(gate["review_decision"], "APPROVED")
            self.assertEqual(gate["unresolved_threads"], [])
            self.assertEqual(gate["head_rollup_state"], "SUCCESS")
            self.assertEqual(gate["head_sha"], HEAD_SHA)
            self.assertEqual(gate["checks"], {"passed": ["ci"], "failed": [], "pending": []})
            # Uses GraphQL, not `gh pr view`.
            self.assertEqual([c[:2] for c in fake.calls], [["api", "graphql"]])
            self.assertIn("number=12", fake.calls[0])

    def test_paginates_more_than_100_checks_and_status_contexts(self):
        page1 = [_check(f"job-{i}") for i in range(100)]
        page2 = [_check(f"job-{i}") for i in range(100, 160)] + [_status("legacy/ci"), _status("deploy", "ERROR")]
        page3 = [_check("slow", None, "IN_PROGRESS"), _status("coverage", "PENDING")]
        with isolated_hermes_home():
            fake = FakeGh(_pr(context_pages=[_page(page1, "ctx-1"), _page(page2, "ctx-2"), _page(page3)],
                              rollup_state="FAILURE"))
            from factonio.repos import inspect_pr_gate

            with mock.patch("factonio.repos._run_gh", fake):
                gate = inspect_pr_gate("acme/sample", 12)
            self.assertEqual(len(gate["checks"]["passed"]), 161)
            self.assertIn("legacy/ci", gate["checks"]["passed"])
            self.assertEqual(gate["checks"]["failed"], ["deploy (error)"])
            self.assertEqual(gate["checks"]["pending"], ["slow", "coverage"])
            self.assertFalse(gate["checks_green"])
            self.assertEqual(gate["head_rollup_state"], "FAILURE")
            self.assertEqual(gate["blocker_category"], "ci_failed")
            cursors = [FakeGh._fields(c).get("contextsCursor") for c in fake.calls]
            self.assertEqual(cursors, [None, "ctx-1", "ctx-2"])

    def test_paginates_review_threads_and_normalizes_unresolved(self):
        long_body = "Line one\n\n   needs   work " + ("x" * 400)
        page1 = [_thread(f"T{i}", resolved=(i % 2 == 0)) for i in range(100)]
        page2 = [
            _thread("T-last", body=long_body, line=None, original_line=42, path="src/db.py"),
            _thread("T-ok", resolved=True),
        ]
        with isolated_hermes_home():
            fake = FakeGh(_pr(thread_pages=[_page(page1, "thr-1"), _page(page2)]))
            from factonio.repos import inspect_pr_gate

            with mock.patch("factonio.repos._run_gh", fake):
                gate = inspect_pr_gate("acme/sample", 12)
            threads = gate["unresolved_threads"]
            self.assertEqual(len(threads), 51)
            self.assertEqual(
                set(threads[0]),
                {"id", "comment_id", "path", "line", "author", "is_review_bot", "body", "created_at"},
            )
            last = threads[-1]
            self.assertEqual(last["id"], "T-last")
            self.assertEqual(last["path"], "src/db.py")
            self.assertEqual(last["line"], 42)  # falls back to originalLine
            self.assertEqual(last["author"], "reviewer")
            self.assertEqual(last["created_at"], "2026-11-20T10:00:00Z")
            self.assertLessEqual(len(last["body"]), 200)
            self.assertTrue(last["body"].startswith("Line one needs work x"))
            self.assertTrue(last["body"].endswith("..."))
            self.assertEqual(threads[0]["body"], "Please fix")
            self.assertEqual(gate["blocker_category"], "review_threads")
            self.assertEqual(gate["blockers"], ["Unresolved review threads (51)"])
            self.assertFalse(gate["ready_to_merge"])
            cursors = [FakeGh._fields(c).get("threadsCursor") for c in fake.calls]
            self.assertEqual(cursors, [None, "thr-1"])

    def test_pagination_is_capped_at_20_pages(self):
        pages = [_page([_check(f"c{i}")], f"ctx-{i + 1}") for i in range(30)]
        with isolated_hermes_home():
            fake = FakeGh(_pr(context_pages=pages))
            from factonio.repos import inspect_pr_gate

            with mock.patch("factonio.repos._run_gh", fake):
                gate = inspect_pr_gate("acme/sample", 12)
            self.assertEqual(len(fake.calls), 20)
            self.assertEqual(len(gate["checks"]["passed"]), 20)
            self.assertFalse(gate["ready_to_merge"])  # incomplete check list never reads as green
            self.assertEqual(gate["blocker_category"], "ci_failed")

    def test_each_blocker_category_in_isolation(self):
        cases = {
            "conflicts": _pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
            "review_threads": _pr(thread_pages=[_page([_thread("T1")])]),
            "ci_failed": _pr(context_pages=[_page([_check("ci", "TIMED_OUT")])], rollup_state="FAILURE"),
            "human_approval": _pr(isDraft=True),
        }
        expected = {
            "conflicts": ["PR has merge conflicts"],
            "review_threads": ["Unresolved review threads (1)"],
            "ci_failed": ["Failed checks: ci (timed_out)"],
            "human_approval": ["PR is still a draft"],
        }
        with isolated_hermes_home():
            for category, fx in cases.items():
                gate = _gate(fx)
                self.assertEqual(gate["blocker_category"], category)
                self.assertEqual(gate["blockers"], expected[category])
                self.assertFalse(gate["ready_to_merge"])
            # conflicts via mergeStateStatus alone.
            self.assertEqual(_gate(_pr(mergeStateStatus="DIRTY"))["blocker_category"], "conflicts")
            # ci_pending via pending checks.
            self.assertEqual(
                _gate(_pr(context_pages=[_page([_check("ci", None, "QUEUED")])], rollup_state="PENDING"))["blockers"],
                ["Pending checks: ci"],
            )
            # ci_failed: BLOCKED + head rollup ERROR even with no individual contexts.
            gate = _gate(_pr(mergeStateStatus="BLOCKED", context_pages=[_page([])], rollup_state="ERROR"))
            self.assertEqual(gate["blocker_category"], "ci_failed")
            self.assertEqual(gate["blockers"], ["Merge blocked with head statusCheckRollup=ERROR"])
            self.assertFalse(gate["checks_green"])
            # BLOCKED with green CI (branch protection / ruleset / required review) is a human_approval gate, not CI.
            gate = _gate(_pr(mergeStateStatus="BLOCKED"))
            self.assertEqual(gate["blocker_category"], "human_approval")
            self.assertEqual(gate["blockers"], [
                "Merge blocked by branch protection, ruleset, or required review (mergeStateStatus=BLOCKED)",
            ])
            self.assertTrue(gate["checks_green"])
            self.assertFalse(gate["ready_to_merge"])
            # REVIEW_REQUIRED is a human_approval review gate with green CI.
            gate = _gate(_pr(reviewDecision="REVIEW_REQUIRED"))
            self.assertEqual(gate["blocker_category"], "human_approval")
            self.assertEqual(gate["blockers"], ["Review decision is REVIEW_REQUIRED"])
            self.assertTrue(gate["checks_green"])
            self.assertFalse(gate["ready_to_merge"])
            # human_approval gates.
            self.assertEqual(_gate(_pr(state="MERGED"))["blockers"], ["PR state is MERGED"])
            self.assertEqual(
                _gate(_pr(reviewDecision="CHANGES_REQUESTED"))["blockers"],
                ["Review decision is CHANGES_REQUESTED"],
            )
            self.assertIsNone(_gate(_pr(reviewDecision=None))["review_decision"])

    def test_blockers_are_ordered_by_category(self):
        fx = _pr(
            state="CLOSED",
            isDraft=True,
            reviewDecision="CHANGES_REQUESTED",
            mergeable="CONFLICTING",
            mergeStateStatus="BLOCKED",
            thread_pages=[_page([_thread("T1"), _thread("T2")])],
            context_pages=[_page([_check("lint", "FAILURE"), _check("test", None, "IN_PROGRESS")])],
            rollup_state="FAILURE",
        )
        with isolated_hermes_home():
            gate = _gate(fx)
        self.assertEqual(gate["blocker_category"], "conflicts")
        self.assertEqual(gate["blockers"], [
            "PR has merge conflicts",
            "Unresolved review threads (2)",
            "Failed checks: lint (failure)",
            "Merge blocked with head statusCheckRollup=FAILURE",
            "PR state is CLOSED",
            "PR is still a draft",
            "Review decision is CHANGES_REQUESTED",
            "Pending checks: test",
        ])
        # Without conflicts the highest-priority category becomes review_threads, then ci_failed, then human_approval.
        with isolated_hermes_home():
            fx["pr"]["mergeable"] = "MERGEABLE"
            self.assertEqual(_gate(fx)["blocker_category"], "review_threads")
            fx["thread_pages"] = [_page([])]
            self.assertEqual(_gate(fx)["blocker_category"], "ci_failed")
            fx["context_pages"] = [_page([_check("ci")])]
            fx["rollup_state"] = "SUCCESS"
            gate = _gate(fx)
            self.assertEqual(gate["blocker_category"], "human_approval")
            self.assertTrue(gate["checks_green"])

    def test_errors_return_clean_failure(self):
        from factonio.repos import inspect_pr_gate

        responses = {
            "gh exit": _proc("", rc=1, stderr="HTTP 401: Bad credentials"),
            "invalid json": _proc("not json"),
            "graphql errors": _proc(json.dumps({"errors": [{"message": "Could not resolve to a Repository"}]})),
            "missing pr": _proc(json.dumps({"data": {"repository": {"pullRequest": None}}})),
            "missing repo": _proc(json.dumps({"data": {"repository": None}})),
        }
        # Retryable failures (invalid JSON, rate limits) back off; keep the test instant.
        with isolated_hermes_home(), mock.patch("factonio.repos._graphql_sleep", lambda _s: None):
            for label, resp in responses.items():
                with mock.patch("factonio.repos._run_gh", return_value=resp):
                    gate = inspect_pr_gate("acme/sample", "12")
                self.assertEqual(set(gate), {"ok", "repo", "pr_number", "error"}, label)
                self.assertFalse(gate["ok"])
                self.assertEqual(gate["repo"], "acme/sample")
                self.assertEqual(gate["pr_number"], 12)
                self.assertTrue(gate["error"], label)
            with mock.patch("factonio.repos._run_gh", return_value=responses["gh exit"]):
                self.assertIn("Bad credentials", inspect_pr_gate("acme/sample", 12)["error"])
            with mock.patch("factonio.repos._run_gh", return_value=responses["graphql errors"]):
                self.assertIn("Could not resolve", inspect_pr_gate("acme/sample", 12)["error"])

            # A failing follow-up page is an error, not a silently partial gate.
            fake = FakeGh(_pr(context_pages=[_page([_check("a")], "ctx-1"), _page([_check("b")])]))
            calls = {"n": 0}

            def flaky(args, **kw):
                calls["n"] += 1
                return fake(args, **kw) if calls["n"] == 1 else _proc("", rc=1, stderr="rate limited")

            with mock.patch("factonio.repos._run_gh", side_effect=flaky):
                gate = inspect_pr_gate("acme/sample", 12)
            self.assertFalse(gate["ok"])
            self.assertIn("rate limited", gate["error"])


class TestPrGateCli(unittest.TestCase):
    def _run(self, fixture: Any, *argv: str) -> tuple[int, str]:
        from factonio.entrypoints.commands import register_cli

        class _Ctx:
            cli: dict = {}

            def register_cli_command(self, name, *, help, setup_fn, handler_fn):
                self.cli[name] = (setup_fn, handler_fn)

        ctx = _Ctx()
        register_cli(ctx, PLUGIN_ROOT)
        setup_fn, handler_fn = ctx.cli["factonio"]
        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_fn(parser)
        out = io.StringIO()
        code = 0
        runner = fixture if isinstance(fixture, mock.Mock) else FakeGh(fixture)
        with mock.patch("factonio.repos._run_gh", runner), contextlib.redirect_stdout(out):
            try:
                handler_fn(parser.parse_args(list(argv)))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue()

    def test_text_output_ready_blocked_and_error(self):
        with isolated_hermes_home():
            code, out = self._run(_pr(), "change-gate", "acme/sample", "12")
            self.assertEqual(code, 0)
            self.assertIn("READY: acme/sample#12", out)
            self.assertIn("Review: decision=APPROVED unresolved_threads=0", out)

            blocked = _pr(reviewDecision=None, thread_pages=[_page([_thread("T1"), _thread("T2")])])
            code, out = self._run(blocked, "change-gate", "acme/sample", "12")
            self.assertEqual(code, 1)
            self.assertIn("BLOCKED (review_threads): acme/sample#12", out)
            self.assertIn("Review: decision=NONE unresolved_threads=2", out)
            self.assertIn("Blocker: Unresolved review threads (2)", out)

            err = mock.Mock(return_value=_proc("", rc=1, stderr="no auth"))
            code, out = self._run(err, "change-gate", "acme/sample", "12")
            self.assertEqual(code, 1)
            self.assertIn("Error: no auth", out)

    def test_json_output_preserved(self):
        with isolated_hermes_home():
            code, out = self._run(_pr(mergeable="CONFLICTING"), "--json", "change-gate", "acme/sample", "12")
            self.assertEqual(code, 1)
            data = json.loads(out)
            self.assertEqual(data["blocker_category"], "conflicts")
            for key in (*LEGACY_KEYS, *NEW_KEYS):
                self.assertIn(key, data)
            code, out = self._run(_pr(), "--json", "change-gate", "acme/sample", "12")
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["ready_to_merge"])


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestMergeReadbackAndLocalSync(unittest.TestCase):
    def _merge(self, readback: Any, *, local: Optional[Path] = None, merge_rc: int = 0) -> tuple[dict, FakeGh]:
        from factonio.repos import add_repo, merge_pr

        if local is not None:
            add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False)
        fake = FakeGh(_pr(), merge_rc=merge_rc, readback=readback)
        # The fake PR head is absent from a real fixture checkout, which a pinned merge now refuses; these tests
        # cover readback and local sync, so the formal_spec gate (pinned in TestMergePinnedFormalGate) is stubbed.
        with mock.patch("factonio.repos._run_gh", fake), \
                mock.patch("factonio.repos.pr_gate._local_formal_spec_gate", return_value=None):
            return merge_pr("acme/sample", 12, expected_head_sha=HEAD_SHA), fake

    def test_queued_closed_and_readback_failures(self):
        with isolated_hermes_home(stores=True):
            res, fake = self._merge({"state": "OPEN", "mergedAt": None, "baseRefName": "main"})
            self.assertTrue(res["ok"])
            self.assertFalse(res["merged"])
            self.assertTrue(res["queued"])
            self.assertEqual(res["state"], "OPEN")
            self.assertFalse(res["local_synced"])
            self.assertIn("queued", res["local_sync_note"])
            for key in ("repo", "pr_number", "url", "head_sha", "method"):
                self.assertIn(key, res)
            view = [c for c in fake.calls if c[:2] == ["pr", "view"]][0]
            self.assertEqual(view[view.index("--json") + 1], "state,mergedAt,baseRefName,mergeCommit")

            res, _ = self._merge({"state": "CLOSED", "mergedAt": None, "baseRefName": "main"})
            self.assertFalse(res["ok"])
            self.assertFalse(res["merged"])
            self.assertFalse(res["queued"])
            self.assertIn("CLOSED", res["error"])

            res, _ = self._merge(_proc("", rc=1, stderr="network down"))
            self.assertFalse(res["ok"])
            self.assertFalse(res["merged"])
            self.assertIn("network down", res["error"])

            res, _ = self._merge(_proc("{oops"))
            self.assertFalse(res["ok"])
            self.assertFalse(res["merged"])

            res, fake = self._merge(None, merge_rc=1)
            self.assertFalse(res["ok"])
            self.assertFalse(res["merged"])
            self.assertFalse(any(c[:2] == ["pr", "view"] for c in fake.calls))

    def test_merged_without_registered_checkout_does_not_fail(self):
        with isolated_hermes_home(stores=True):
            res, _ = self._merge({"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"})
            self.assertTrue(res["ok"])
            self.assertTrue(res["merged"])
            self.assertFalse(res["queued"])
            self.assertEqual(res["merged_at"], "2026-11-25T12:00:00Z")
            self.assertFalse(res["local_synced"])
            self.assertIn("skipped", res["local_sync_note"])

    def test_merged_fast_forwards_clean_checked_out_default_branch(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            _, local, seed = _make_origin(home)
            new_sha = _commit(seed, {"a.txt": "merged\n"}, "squash merge")
            _git(seed, "push", "-q", "origin", "main")
            res, _ = self._merge(
                {"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"}, local=local
            )
            self.assertTrue(res["ok"] and res["merged"])
            self.assertTrue(res["local_synced"], res["local_sync_note"])
            self.assertEqual(_git(local, "rev-parse", "main"), new_sha)
            self.assertEqual((local / "a.txt").read_text(), "merged\n")

    def test_merged_skips_dirty_checked_out_default_branch(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            _, local, seed = _make_origin(home)
            before = _git(local, "rev-parse", "main")
            _commit(seed, {"a.txt": "merged\n"}, "squash merge")
            _git(seed, "push", "-q", "origin", "main")
            (local / "a.txt").write_text("local edit\n")
            res, _ = self._merge(
                {"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"}, local=local
            )
            self.assertTrue(res["ok"] and res["merged"])
            self.assertFalse(res["local_synced"])
            self.assertIn("dirty", res["local_sync_note"])
            self.assertEqual(_git(local, "rev-parse", "main"), before)
            self.assertEqual((local / "a.txt").read_text(), "local edit\n")

    def test_merged_updates_default_branch_ref_while_other_branch_checked_out(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            _, local, seed = _make_origin(home)
            _git(local, "checkout", "-q", "-b", "feature")
            feature_sha = _commit(local, {"c.txt": "feature\n"}, "feature work")
            (local / "c.txt").write_text("uncommitted\n")
            new_sha = _commit(seed, {"a.txt": "merged\n"}, "squash merge")
            _git(seed, "push", "-q", "origin", "main")
            res, _ = self._merge(
                {"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"}, local=local
            )
            self.assertTrue(res["ok"] and res["merged"])
            self.assertTrue(res["local_synced"], res["local_sync_note"])
            self.assertEqual(_git(local, "rev-parse", "main"), new_sha)
            self.assertEqual(_git(local, "rev-parse", "--abbrev-ref", "HEAD"), "feature")
            self.assertEqual(_git(local, "rev-parse", "HEAD"), feature_sha)
            self.assertEqual((local / "c.txt").read_text(), "uncommitted\n")
            self.assertEqual((local / "a.txt").read_text(), "a\n")

    def test_merged_never_touches_default_branch_checked_out_in_other_worktree(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            _, local, seed = _make_origin(home)
            _git(local, "checkout", "-q", "-b", "feature")
            wt = home / "wt-main"
            _git(local, "worktree", "add", "-q", str(wt), "main")
            before = _git(local, "rev-parse", "main")
            _commit(seed, {"a.txt": "merged\n"}, "squash merge")
            _git(seed, "push", "-q", "origin", "main")
            res, _ = self._merge(
                {"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"}, local=local
            )
            self.assertTrue(res["ok"] and res["merged"])
            self.assertFalse(res["local_synced"])
            self.assertTrue(res["local_sync_note"].startswith("skipped"))
            self.assertEqual(_git(local, "rev-parse", "main"), before)
            self.assertEqual((wt / "a.txt").read_text(), "a\n")

    def test_diverged_default_branch_is_never_rewritten(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            _, local, seed = _make_origin(home)
            local_only = _commit(local, {"b.txt": "local only\n"}, "local commit")
            _commit(seed, {"a.txt": "merged\n"}, "squash merge")
            _git(seed, "push", "-q", "origin", "main")
            res, _ = self._merge(
                {"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"}, local=local
            )
            self.assertTrue(res["ok"] and res["merged"])
            self.assertFalse(res["local_synced"])
            self.assertEqual(_git(local, "rev-parse", "main"), local_only)


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestPatchIdAndTrunkDrift(unittest.TestCase):
    def _feature_repo(self, home: Path) -> tuple[Path, Path, str]:
        _, local, seed = _make_origin(home)
        _git(local, "checkout", "-q", "-b", "feature")
        _commit(local, {"a.txt": "a\nfeature 1\n"}, "feature 1")
        head = _commit(local, {"c.txt": "new file\n"}, "feature 2")
        return local, seed, head

    def test_compute_patch_id_modes(self):
        from factonio.repos import compute_patch_id

        with isolated_hermes_home() as home, _git_env():
            local, _, head = self._feature_repo(home)
            single = compute_patch_id(local, head)
            self.assertRegex(single, r"^[0-9a-f]{40}$")
            whole = compute_patch_id(local, head, base_ref="main")
            self.assertRegex(whole, r"^[0-9a-f]{40}$")
            self.assertNotEqual(single, whole)
            self.assertEqual(compute_patch_id(local, "main..feature"), whole)
            # Same content → same id as the raw `git patch-id --stable` pipeline.
            diff = _git(local, "diff", "main...feature") + "\n"
            raw = subprocess.run(["git", "patch-id", "--stable"], cwd=local, input=diff, capture_output=True,
                                 text=True, check=True).stdout.split()[0]
            self.assertEqual(whole, raw)
            # Empty diff → None.
            self.assertIsNone(compute_patch_id(local, "main", base_ref="main"))
            with self.assertRaises(ValueError):
                compute_patch_id(local, "--output=/tmp/x")
            with self.assertRaises(ValueError):
                compute_patch_id(local, "main feature")
            with self.assertRaises(ValueError):
                compute_patch_id(local, head, base_ref="-p")
            with self.assertRaises(RuntimeError):
                compute_patch_id(local, "does-not-exist")

    def test_verify_patch_continuity_across_mechanical_rebase(self):
        from factonio.repos import verify_patch_continuity

        with isolated_hermes_home() as home, _git_env():
            local, seed, verified = self._feature_repo(home)
            same = verify_patch_continuity(local, verified, verified, base_ref="main")
            self.assertTrue(same["ok"] and same["continuous"] and same["same_commit"])

            # Trunk advances on an unrelated file; mechanical rebase keeps the patch-id.
            _commit(seed, {"b.txt": "trunk\n"}, "trunk change")
            _git(seed, "push", "-q", "origin", "main")
            _git(local, "fetch", "-q", "origin")
            _git(local, "rebase", "-q", "origin/main")
            rebased = _git(local, "rev-parse", "HEAD")
            self.assertNotEqual(rebased, verified)
            res = verify_patch_continuity(local, verified, rebased, base_ref="origin/main")
            self.assertTrue(res["ok"])
            self.assertTrue(res["continuous"], res)
            self.assertFalse(res["same_commit"])
            self.assertEqual(res["verified_patch_id"], res["head_patch_id"])
            self.assertEqual(res["verified_sha"], verified)
            self.assertEqual(res["head_sha"], rebased)
            self.assertIn("patch-id", res["reason"])

            # A content change after verification breaks continuity.
            changed = _commit(local, {"c.txt": "new file\nsneaky\n"}, "post-verify change")
            res = verify_patch_continuity(local, verified, changed, base_ref="origin/main")
            self.assertTrue(res["ok"])
            self.assertFalse(res["continuous"])
            self.assertNotEqual(res["verified_patch_id"], res["head_patch_id"])

            # Separate bases for the verified and live commits.
            res = verify_patch_continuity(local, verified, rebased, base_ref="origin/main", verified_base_ref="main")
            self.assertTrue(res["continuous"])

            bad = verify_patch_continuity(local, verified, "f" * 40, base_ref="main")
            self.assertFalse(bad["ok"])
            self.assertFalse(bad["continuous"])
            self.assertIn("error", bad)
            self.assertFalse(verify_patch_continuity(local, "-x", verified)["ok"])

    def test_assess_trunk_drift(self):
        from factonio.repos import assess_trunk_drift

        with isolated_hermes_home() as home, _git_env():
            local, seed, _ = self._feature_repo(home)
            calm = assess_trunk_drift(local, "feature")
            self.assertTrue(calm["ok"])
            self.assertEqual(calm["trunk_ref"], "origin/main")
            self.assertEqual(calm["trunk_commits_ahead"], 0)
            self.assertFalse(calm["has_drift"])
            self.assertFalse(calm["has_overlap"])
            self.assertEqual(calm["pr_files"], ["a.txt", "c.txt"])
            self.assertEqual(calm["trunk_files"], [])

            _commit(seed, {"a.txt": "a\ntrunk\n", "d.txt": "d\n"}, "trunk 1")
            _commit(seed, {"e.txt": "e\n"}, "trunk 2")
            _git(seed, "push", "-q", "origin", "main")
            stale = assess_trunk_drift(local, "feature")  # no fetch: still sees old origin/main
            self.assertEqual(stale["trunk_commits_ahead"], 0)

            drift = assess_trunk_drift(local, "feature", fetch=True)
            self.assertTrue(drift["ok"])
            self.assertEqual(drift["trunk_commits_ahead"], 2)
            self.assertTrue(drift["has_drift"])
            self.assertEqual(drift["trunk_files"], ["a.txt", "d.txt", "e.txt"])
            self.assertEqual(drift["overlapping_files"], ["a.txt"])
            self.assertTrue(drift["has_overlap"])
            self.assertRegex(drift["merge_base"], r"^[0-9a-f]{40}$")
            self.assertEqual(drift["head_ref"], "feature")

            for kwargs in ({"default_branch": "-bad"}, {"remote": "no/such"}, {"remote": "nope"}):
                bad = assess_trunk_drift(local, "feature", **kwargs)
                self.assertFalse(bad["ok"])
                self.assertEqual(
                    {k: bad[k] for k in ("has_drift", "has_overlap", "overlapping_files")},
                    {"has_drift": False, "has_overlap": False, "overlapping_files": []},
                )
                self.assertTrue(bad["error"])
            self.assertFalse(assess_trunk_drift(local, "--evil")["ok"])


# ---------------------------------------------------------------------------
# Merge Gate hardening: approval gates, review automation, flake signal, GraphQL retry, stack gate
# ---------------------------------------------------------------------------


class TestApprovalGatesAndAutomation(unittest.TestCase):
    def test_action_required_and_code_review_gate_are_human_approval_not_ci(self):
        node = _pr_node(
            contexts=[_check("ci"), _check("Code Review Gate", "FAILURE"), _check("deploy-approval", "ACTION_REQUIRED")],
            rollup_state="FAILURE",
            mergeStateStatus="BLOCKED",
        )
        with isolated_hermes_home():
            gate = _gate_node(node)
        self.assertEqual(set(gate["checks"]), {"passed", "failed", "pending"})
        self.assertEqual(gate["checks"], {"passed": ["ci"], "failed": [], "pending": []})
        self.assertEqual(gate["approval_gates"], ["Code Review Gate", "deploy-approval"])
        self.assertTrue(gate["checks_green"])
        self.assertEqual(gate["blocker_category"], "human_approval")
        self.assertEqual(gate["blockers"], ["Approval gate required: Code Review Gate, deploy-approval"])
        self.assertEqual(gate["blocker_categories"], {"conflicts": [], "review_threads": [], "ci_failed": [], "human_approval": gate["blockers"], "ci_pending": []})
        self.assertFalse(gate["ready_to_merge"])

    def test_passing_approval_check_stays_passed_and_real_ci_failure_stays_ci_failed(self):
        with isolated_hermes_home():
            ok = _gate_node(_pr_node(contexts=[_check("ci"), _check("Owner Approval"), _status("Manual Approval")]))
            self.assertEqual(ok["checks"]["passed"], ["ci", "Owner Approval", "Manual Approval"])
            self.assertEqual(ok["approval_gates"], [])
            self.assertTrue(ok["ready_to_merge"])

            mixed = _gate_node(_pr_node(
                contexts=[_check("ci", "FAILURE"), _check("code review gate", "ACTION_REQUIRED")],
                rollup_state="FAILURE",
                mergeStateStatus="BLOCKED",
            ))
            self.assertEqual(mixed["checks"]["failed"], ["ci (failure)"])
            self.assertEqual(mixed["approval_gates"], ["code review gate"])
            self.assertFalse(mixed["checks_green"])
            self.assertEqual(mixed["blocker_category"], "ci_failed")
            self.assertIn("Merge blocked with head statusCheckRollup=FAILURE", mixed["blockers"])
            self.assertIn("Approval gate required: code review gate", mixed["blockers"])

            # Empty contexts + BLOCKED + ERROR rollup is still a ci_failed CI blocker.
            empty = _gate_node(_pr_node(contexts=[], rollup_state="ERROR", mergeStateStatus="BLOCKED"))
            self.assertEqual(empty["blocker_category"], "ci_failed")
            self.assertFalse(empty["checks_green"])

    def test_pending_review_automation_detected(self):
        with isolated_hermes_home():
            gate = _gate_node(_pr_node(
                contexts=[_check("ci"), _check("Cursor Bugbot", None, "IN_PROGRESS"), _status("Security Review", "PENDING")],
                rollup_state="PENDING",
            ))
            self.assertTrue(gate["review_automation_running"])
            self.assertEqual(gate["pending_review_automations"], ["Cursor Bugbot", "Security Review"])
            self.assertEqual(gate["checks"]["pending"], ["Cursor Bugbot", "Security Review"])
            self.assertEqual(gate["blocker_category"], "ci_pending")

            done = _gate_node(_pr_node(contexts=[_check("ci"), _check("Cursor Bugbot"), _check("PR Review Automation", "NEUTRAL")]))
            self.assertFalse(done["review_automation_running"])
            self.assertEqual(done["pending_review_automations"], [])
            self.assertTrue(done["ready_to_merge"])


_GATE_BLOCKED = "Merge blocked by branch protection, ruleset, or required review (mergeStateStatus=BLOCKED)"


class TestHumanApprovalReviewAndBranchProtection(unittest.TestCase):
    def test_merge_blocked_by_gate_predicate(self):
        from factonio.repos.pr_gate import _is_merge_blocked_by_gate as blocked

        self.assertTrue(blocked("BLOCKED", [], [], False, "SUCCESS"))
        self.assertTrue(blocked("BLOCKED", [], [], False, None))
        self.assertTrue(blocked("BLOCKED", [], [], False, "PENDING"))
        for state in ("CLEAN", "UNSTABLE", "BEHIND", "DIRTY", "UNKNOWN", "", "blocked"):
            self.assertFalse(blocked(state, [], [], False, "SUCCESS"), state)
        self.assertFalse(blocked("BLOCKED", ["ci (failure)"], [], False, "SUCCESS"))
        self.assertFalse(blocked("BLOCKED", [], ["ci"], False, "SUCCESS"))
        self.assertFalse(blocked("BLOCKED", [], [], True, "SUCCESS"))
        self.assertFalse(blocked("BLOCKED", [], [], False, "FAILURE"))
        self.assertFalse(blocked("BLOCKED", [], [], False, "ERROR"))

    def test_gate_human_approval_appends_in_fixed_order(self):
        from factonio.repos.pr_gate import BLOCKER_CATEGORIES, _gate_human_approval

        categories: dict[str, list[str]] = {cat: [] for cat in BLOCKER_CATEGORIES}
        _gate_human_approval(
            categories, "CLOSED", "CLOSED", True, "REVIEW_REQUIRED", ["Owner Approval"], merge_blocked_by_gate=True,
        )
        self.assertEqual(categories["human_approval"], [
            "PR state is CLOSED",
            "PR is still a draft",
            "Review decision is REVIEW_REQUIRED",
            "Approval gate required: Owner Approval",
            _GATE_BLOCKED,
        ])
        self.assertEqual([categories[c] for c in BLOCKER_CATEGORIES if c != "human_approval"], [[], [], [], []])
        for decision in ("APPROVED", "", "COMMENTED", "review_required"):
            categories = {cat: [] for cat in BLOCKER_CATEGORIES}
            _gate_human_approval(categories, "OPEN", "OPEN", False, decision, [])
            self.assertEqual(categories["human_approval"], [], decision)

    def test_review_required_is_human_approval_with_green_checks(self):
        with isolated_hermes_home():
            gate = _gate_node(_pr_node(reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"))
        self.assertEqual(gate["blocker_category"], "human_approval")
        self.assertTrue(gate["checks_green"])
        self.assertFalse(gate["ready_to_merge"])
        self.assertEqual(gate["review_decision"], "REVIEW_REQUIRED")
        self.assertEqual(gate["blockers"], ["Review decision is REVIEW_REQUIRED", _GATE_BLOCKED])
        self.assertEqual(gate["blocker_categories"], {"conflicts": [], "review_threads": [], "ci_failed": [], "human_approval": gate["blockers"], "ci_pending": []})

    def test_green_ci_blocked_is_human_approval_and_failing_ci_blocked_stays_ci_failed(self):
        with isolated_hermes_home():
            green = _gate_node(_pr_node(contexts=[_check("ci")], mergeStateStatus="BLOCKED"))
            failed = _gate_node(_pr_node(contexts=[_check("ci", "FAILURE")], rollup_state="FAILURE", mergeStateStatus="BLOCKED"))
            pending = _gate_node(_pr_node(contexts=[_check("ci", None, "QUEUED")], rollup_state="PENDING",
                                     mergeStateStatus="BLOCKED"))
            review_and_failed = _gate_node(_pr_node(contexts=[_check("ci", "FAILURE")], rollup_state="FAILURE",
                                               mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED"))
        self.assertEqual((green["blocker_category"], green["blockers"]), ("human_approval", [_GATE_BLOCKED]))
        self.assertTrue(green["checks_green"])
        self.assertFalse(green["ready_to_merge"])

        self.assertEqual(failed["blocker_category"], "ci_failed")
        self.assertEqual(failed["blockers"], [
            "Failed checks: ci (failure)", "Merge blocked with head statusCheckRollup=FAILURE",
        ])
        self.assertFalse(failed["checks_green"])

        self.assertEqual((pending["blocker_category"], pending["blockers"]), ("ci_pending", ["Pending checks: ci"]))
        self.assertFalse(pending["checks_green"])

        self.assertEqual(review_and_failed["blocker_category"], "ci_failed")
        self.assertEqual(review_and_failed["blocker_categories"]["human_approval"], ["Review decision is REVIEW_REQUIRED"])

    def test_approval_gate_with_failing_rollup_has_no_duplicate_blocked_blocker(self):
        with isolated_hermes_home():
            gate = _gate_node(_pr_node(contexts=[_check("ci"), _check("Owner Approval", "ACTION_REQUIRED")],
                                  rollup_state="FAILURE", mergeStateStatus="BLOCKED"))
        self.assertEqual(gate["blocker_category"], "human_approval")
        self.assertTrue(gate["checks_green"])
        self.assertEqual(gate["blockers"], ["Approval gate required: Owner Approval"])

    def test_merge_pr_refuses_review_required_and_green_blocked(self):
        from factonio.repos import merge_pr

        cases: tuple[dict[str, Any], ...] = ({"reviewDecision": "REVIEW_REQUIRED"}, {"mergeStateStatus": "BLOCKED"})
        for fields in cases:
            gh = Gh({12: _pr_node(**fields)})
            with isolated_hermes_home(), mock.patch("factonio.repos._run_gh", gh):
                res = merge_pr("acme/sample", 12, expected_head_sha=HEAD_SHA, check_trunk_drift=False)
            self.assertFalse(res["ok"], fields)
            self.assertFalse(res.get("merged"), fields)
            self.assertFalse([c for c in gh.calls if c[:2] == ["pr", "merge"]], fields)


class TestFlakeSignalAndThreads(unittest.TestCase):
    def test_had_previous_passing_ci(self):
        with isolated_hermes_home():
            flaky = _gate_node(_pr_node(
                contexts=[_check("ci", "FAILURE")], rollup_state="FAILURE",
                history=[("b" * 40, "SUCCESS"), ("c" * 40, None), (HEAD_SHA, "FAILURE")],
            ))
            self.assertTrue(flaky["had_previous_passing_ci"])
            self.assertEqual(flaky["blocker_category"], "ci_failed")
            # Only the head itself passed: not a flake signal.
            head_only = _gate_node(_pr_node(history=[("b" * 40, "FAILURE"), (HEAD_SHA, "SUCCESS")]))
            self.assertFalse(head_only["had_previous_passing_ci"])
            # No history at all (older fixtures) is False, not an error.
            self.assertFalse(_gate_node(_pr_node())["had_previous_passing_ci"])

        from factonio.repos import _PR_GATE_QUERY

        self.assertIn("commitHistory: commits(last: 50)", _PR_GATE_QUERY)
        self.assertIn("commits(last: 1)", _PR_GATE_QUERY)
        self.assertIn("databaseId author { login __typename }", _PR_GATE_QUERY)

    def test_thread_comment_id_and_review_bot(self):
        def thread(tid: str, author: Optional[dict], db_id: Any = 101) -> dict:
            return {"id": tid, "isResolved": False, "path": "a.py", "line": 3, "originalLine": None,
                    "comments": {"nodes": [{"databaseId": db_id, "author": author, "body": "x",
                                            "createdAt": "2026-11-20T10:00:00Z"}]}}

        threads = [
            thread("T1", {"login": "coderabbitai", "__typename": "Bot"}),
            thread("T2", {"login": "cursor[bot]", "__typename": "User"}, 202),
            thread("T3", {"login": "Copilot", "__typename": "User"}),
            thread("T4", {"login": "alice", "__typename": "User"}, None),
            thread("T5", None, "bad"),
            thread("T6", {"login": "acme-bot", "__typename": "User"}),
        ]
        with isolated_hermes_home():
            gate = _gate_node(_pr_node(threads=threads))
        got = {t["id"]: (t["comment_id"], t["is_review_bot"]) for t in gate["unresolved_threads"]}
        self.assertEqual(got, {
            "T1": (101, True), "T2": (202, True), "T3": (101, True),
            "T4": (None, False), "T5": (None, False), "T6": (101, True),
        })


class TestGraphqlRetry(unittest.TestCase):
    def _run(self, script: list, **kwargs: Any) -> tuple[Any, list[float], Gh]:
        from factonio.repos import _gate_graphql, _GateQueryError

        sleeps: list[float] = []
        gh = Gh(script=script)
        with mock.patch("factonio.repos._run_gh", gh):
            try:
                out: Any = _gate_graphql("acme/sample", 12, sleep_fn=sleeps.append, **kwargs)
            except _GateQueryError as exc:
                out = exc
        return out, sleeps, gh

    def _ok(self) -> subprocess.CompletedProcess:
        return _proc(json.dumps({"data": {"repository": {"pullRequest": _pr_node()}}}))

    def test_retryable_failures_recover_with_backoff(self):
        retryable = [
            _proc("", rc=1, stderr="HTTP 502: Bad Gateway"),
            _proc("", rc=1, stderr="API rate limit exceeded for user (HTTP 403)"),
            _proc("", rc=1, stderr="HTTP 429: Too Many Requests"),
            _proc("", rc=1, stderr="Post https://api.github.com/graphql: dial tcp: i/o timeout"),
            _proc('{"data": {"repo'),
            subprocess.TimeoutExpired(["gh"], 30),
            _proc(json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]})),
        ]
        with isolated_hermes_home():
            for failure in retryable:
                out, sleeps, gh = self._run([failure, self._ok()])
                self.assertIsInstance(out, dict, failure)
                self.assertEqual(out["number"], 12)
                self.assertEqual(sleeps, [0.25], failure)
                self.assertEqual(gh.graphql_calls(), 2)

    def test_exhausted_retries_and_backoff_cap(self):
        from factonio.repos import _GateQueryError

        with isolated_hermes_home():
            out, sleeps, gh = self._run([_proc("", rc=1, stderr="HTTP 503")] * 5)
            self.assertIsInstance(out, _GateQueryError)
            self.assertIn("HTTP 503", str(out))
            self.assertEqual(gh.graphql_calls(), 3)
            self.assertEqual(sleeps, [0.25, 0.5])

            out, sleeps, gh = self._run([_proc("", rc=1, stderr="connection reset by peer")] * 8, max_attempts=7)
            self.assertEqual(gh.graphql_calls(), 7)
            self.assertEqual(sleeps, [0.25, 0.5, 1.0, 2.0, 4.0, 4.0])

    def test_non_retryable_failures_fail_fast(self):
        from factonio.repos import _GateQueryError

        fatal = [
            _proc("", rc=1, stderr="HTTP 401: Bad credentials"),
            _proc("", rc=1, stderr="HTTP 403: Resource not accessible by integration"),
            _proc("", rc=1, stderr="To get started with GitHub CLI, please run: gh auth login"),
            _proc(json.dumps({"errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a Repository"}]})),
            _proc(json.dumps({"errors": [{"message": "Field 'bogus' doesn't exist on type 'PullRequest'"}]})),
            _proc(json.dumps({"data": {"repository": {"pullRequest": None}}})),
        ]
        with isolated_hermes_home():
            for failure in fatal:
                out, sleeps, gh = self._run([failure, self._ok()])
                self.assertIsInstance(out, _GateQueryError, failure)
                self.assertEqual(gh.graphql_calls(), 1, failure)
                self.assertEqual(sleeps, [], failure)

    def test_inspect_pr_gate_uses_patchable_sleep_hook(self):
        from factonio.repos import inspect_pr_gate

        sleeps: list[float] = []
        gh = Gh(script=[_proc("", rc=1, stderr="HTTP 502"), self._ok()])
        with isolated_hermes_home(), mock.patch("factonio.repos._run_gh", gh), \
                mock.patch("factonio.repos._graphql_sleep", sleeps.append):
            gate = inspect_pr_gate("acme/sample", 12)
        self.assertTrue(gate["ok"])
        self.assertTrue(gate["ready_to_merge"])
        self.assertEqual(sleeps, [0.25])


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestTieredTrunkDrift(unittest.TestCase):
    def test_policies(self):
        from factonio.repos import assess_trunk_drift

        cases = [
            ({}, "clean", False),
            ({"c.txt": "c\n"}, "disjoint", False),
            ({"uv.lock": "x\n", "web/package-lock.json": "{}\n"}, "lockfile_only", False),
            ({"a.txt": "trunk\n"}, "overlap_rebase_required", True),
            ({".github/workflows/ci.yml": "on: pull_request\n"}, "workflow_rebase_required", True),
        ]
        for files, policy, rebase in cases:
            with self.subTest(policy=policy), isolated_hermes_home() as home, _git_env():
                repo = Repo(home)
                if files:
                    repo.trunk(files)
                res = assess_trunk_drift(repo.local, "origin/feat/x", fetch=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual((res["policy"], res["rebase_required"]), (policy, rebase))
                expected_wf = [".github/workflows/ci.yml"] if policy == "workflow_rebase_required" else []
                self.assertEqual(res["workflow_files"], expected_wf)
        with isolated_hermes_home() as home, _git_env():
            bad = assess_trunk_drift(Repo(home).local, "feat/x", remote="nope")
            self.assertEqual(
                (bad["ok"], bad["policy"], bad["rebase_required"], bad["workflow_files"]),
                (False, "unavailable", False, []),
            )

    def test_gate_wires_drift_and_patch_continuity(self):
        from factonio.repos import inspect_pr_gate

        with isolated_hermes_home() as home, _git_env():
            repo = Repo(home)
            node = _pr_node(head_branch="feat/x", head_sha=repo.head)
            gh = Gh({12: node})
            # Unregistered: no local checkout -> trunk_drift None, never an error.
            with mock.patch("factonio.repos._run_gh", gh):
                gate = inspect_pr_gate("acme/sample", 12)
            self.assertTrue(gate["ok"])
            self.assertIsNone(gate["trunk_drift"])
            self.assertIsNone(gate["patch_continuity"])

            repo.register()
            repo.trunk({"a.txt": "trunk\n"})
            with mock.patch("factonio.repos._run_gh", gh):
                stale = inspect_pr_gate("acme/sample", 12)  # fetch=False: local origin/main has not moved
                drifted = inspect_pr_gate("acme/sample", 12, fetch=True)
                skipped = inspect_pr_gate("acme/sample", 12, check_trunk_drift=False)
            self.assertEqual(stale["trunk_drift"]["policy"], "clean")
            self.assertTrue(stale["ready_to_merge"])
            self.assertEqual(drifted["trunk_drift"]["policy"], "overlap_rebase_required")
            self.assertEqual(drifted["blocker_category"], "conflicts")
            self.assertEqual(drifted["blockers"], ["Trunk drift requires rebase (overlap_rebase_required): a.txt"])
            self.assertFalse(drifted["ready_to_merge"])
            self.assertIsNone(skipped["trunk_drift"])

            # Unresolvable head (e.g. mock SHA) -> None, no blocker.
            with mock.patch("factonio.repos._run_gh", Gh({12: _pr_node()})):
                self.assertIsNone(inspect_pr_gate("acme/sample", 12)["trunk_drift"])

            with mock.patch("factonio.repos._run_gh", gh):
                same = inspect_pr_gate("acme/sample", 12, verified_head_sha=repo.head, check_trunk_drift=False)
                missing = inspect_pr_gate("acme/sample", 12, verified_head_sha="f" * 40, check_trunk_drift=False)
            self.assertEqual(
                {k: same["patch_continuity"][k] for k in ("ok", "continuous", "same_commit")},
                {"ok": True, "continuous": True, "same_commit": True},
            )
            self.assertFalse(missing["patch_continuity"]["ok"])
            self.assertFalse(missing["patch_continuity"]["continuous"])

    def test_merge_patch_continuity_is_opt_in(self):
        from factonio.repos import merge_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = Repo(home)
            repo.register()
            verified = repo.head
            repo.trunk({"c.txt": "unrelated\n"})
            _git(repo.seed, "checkout", "-q", "feat/x")
            _git(repo.seed, "rebase", "-q", "main")
            rebased = _git(repo.seed, "rev-parse", "HEAD")
            _git(repo.seed, "push", "-q", "--force", "origin", "feat/x")
            _git(repo.seed, "checkout", "-q", "main")
            _git(repo.local, "fetch", "-q", "origin")
            views = {12: {"state": "MERGED", "mergedAt": "2026-11-26T00:00:00Z", "baseRefName": "main"}}

            gh = Gh({12: _pr_node(head_sha=rebased)}, views=views)
            with mock.patch("factonio.repos._run_gh", gh):
                strict = merge_pr("acme/sample", 12, expected_head_sha=verified)
            self.assertFalse(strict["ok"])
            self.assertIn("HEAD mismatch", strict["error"])
            self.assertTrue(strict["patch_continuity"]["continuous"])
            self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh.calls))

            with mock.patch("factonio.repos._run_gh", gh):
                carried = merge_pr("acme/sample", 12, expected_head_sha=verified, allow_patch_continuity=True)
            self.assertTrue(carried["merged"], carried)
            self.assertEqual(carried["head_sha"], rebased)
            self.assertEqual(carried["expected_head_sha"], verified)
            self.assertTrue(carried["patch_continuity"]["continuous"])
            merge_call = next(c for c in gh.calls if c[:2] == ["pr", "merge"])
            self.assertEqual(merge_call[merge_call.index("--match-head-commit") + 1], rebased)

            # A content change after verification is refused even with the opt-in.
            _git(repo.seed, "checkout", "-q", "feat/x")
            changed = _commit(repo.seed, {"a.txt": "a\nfeature\nsneaky\n"}, "post-verify")
            _git(repo.seed, "push", "-q", "origin", "feat/x")
            _git(repo.seed, "checkout", "-q", "main")
            _git(repo.local, "fetch", "-q", "origin")
            gh = Gh({12: _pr_node(head_sha=changed)}, views=views)
            with mock.patch("factonio.repos._run_gh", gh):
                refused = merge_pr("acme/sample", 12, expected_head_sha=verified, allow_patch_continuity=True)
            self.assertFalse(refused["ok"])
            self.assertIn("patch continuity not proven", refused["error"])
            self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh.calls))


    def test_non_ascii_and_special_paths_are_not_quoted(self):
        from factonio.repos import assess_trunk_drift, inspect_pr_gate

        workflow = ".github/workflows/déploy \"x\".yml"
        cases = [
            ({workflow: "on: push\n"}, "workflow_rebase_required", True, [workflow]),
            ({"café/uv.lock": "x\n", "naïve\tdir/package-lock.json": "{}\n"}, "lockfile_only", False, []),
        ]
        for files, policy, rebase, wf in cases:
            with self.subTest(policy=policy), isolated_hermes_home() as home, _git_env():
                repo = Repo(home)
                repo.trunk(files)
                res = assess_trunk_drift(repo.local, "origin/feat/x", fetch=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["trunk_files"], sorted(files))
                self.assertEqual((res["policy"], res["rebase_required"], res["workflow_files"]), (policy, rebase, wf))

                repo.register()
                with mock.patch("factonio.repos._run_gh", Gh({12: _pr_node(head_branch="feat/x", head_sha=repo.head)})):
                    gate = inspect_pr_gate("acme/sample", 12)
                self.assertEqual(gate["trunk_drift"]["policy"], policy)
                self.assertEqual(gate["ready_to_merge"], not rebase)
                self.assertEqual(gate["blocker_category"], "conflicts" if rebase else None)
                if rebase:
                    self.assertEqual(gate["blockers"], [f"Trunk drift requires rebase (workflow_rebase_required): {workflow}"])

    def _byte_commit(self, repo: Path, branch: str, files: dict[bytes, bytes], msg: str) -> str:
        _git(repo, "checkout", "-q", branch)
        for name, content in files.items():
            path = os.path.join(os.fsencode(repo), name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                with open(path, "wb") as fh:
                    fh.write(content)
            except OSError as exc:  # e.g. filesystems that reject non-UTF-8 names
                self.skipTest(f"filesystem rejects non-UTF-8 filename {name!r}: {exc}")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", msg)
        _git(repo, "push", "-q", "origin", branch)
        sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-q", "main")
        return sha

    def test_non_utf8_trunk_filename_does_not_fail_open(self):
        from factonio.repos import assess_trunk_drift, inspect_pr_gate, merge_pr

        cases = [
            ({b"asset-\xff.txt": b"x\n", b".github/workflows/ci.yml": b"on: pull_request\n"},
             "workflow_rebase_required", ".github/workflows/ci.yml"),
            ({b"asset-\xfe.txt": b"x\n", b"a.txt": b"trunk\n"}, "overlap_rebase_required", "a.txt"),
        ]
        for files, policy, blocker_path in cases:
            with self.subTest(policy=policy), isolated_hermes_home() as home, _git_env():
                repo = Repo(home)
                self._byte_commit(repo.seed, "main", files, "trunk")
                res = assess_trunk_drift(repo.local, "origin/feat/x", fetch=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual((res["policy"], res["rebase_required"]), (policy, True))
                asset = next(n for n in files if n.startswith(b"asset-"))
                self.assertIn(asset.decode("utf-8", "replace"), res["trunk_files"])
                json.dumps(res).encode("utf-8")  # display lists are serializable UTF-8 (no lone surrogates)

                repo.register()
                node = _pr_node(head_branch="feat/x", head_sha=repo.head)
                with mock.patch("factonio.repos._run_gh", Gh({12: node})):
                    gate = inspect_pr_gate("acme/sample", 12)
                self.assertEqual(gate["trunk_drift"]["policy"], policy)
                self.assertFalse(gate["ready_to_merge"])
                self.assertEqual(gate["blocker_category"], "conflicts")
                self.assertEqual(gate["blockers"], [f"Trunk drift requires rebase ({policy}): {blocker_path}"])

                views = {12: {"state": "MERGED", "mergedAt": "2026-11-26T00:00:00Z", "baseRefName": "main"}}
                gh = Gh({12: node}, views=views)
                with mock.patch("factonio.repos._run_gh", gh):
                    refused = merge_pr("acme/sample", 12, expected_head_sha=repo.head)
                self.assertFalse(refused["ok"], refused)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh.calls))

                code, out = TestCliAndTools()._cli({12: node}, "--json", "change-gate", "acme/sample", "12")
                self.assertEqual(code, 1, out)
                data = json.loads(out)
                self.assertFalse(data["ready_to_merge"])
                self.assertEqual(data["trunk_drift"]["policy"], policy)

    def test_non_utf8_paths_compare_as_raw_bytes(self):
        from factonio.repos import assess_trunk_drift

        cases = [
            ({b"bin-\xff.dat": b"t\n"}, {b"bin-\xfe.dat": b"b\n"}, "disjoint", False, []),
            ({b"shared-\xff.dat": b"t\n"}, {b"shared-\xff.dat": b"b\n"}, "overlap_rebase_required", True,
             [b"shared-\xff.dat".decode("utf-8", "replace")]),
        ]
        for trunk, branch, policy, overlap, overlapping in cases:
            with self.subTest(policy=policy), isolated_hermes_home() as home, _git_env():
                repo = Repo(home)
                self._byte_commit(repo.seed, "feat/x", branch, "branch")
                self._byte_commit(repo.seed, "main", trunk, "trunk")
                _git(repo.local, "fetch", "-q", "origin")
                res = assess_trunk_drift(repo.local, "origin/feat/x", fetch=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["pr_files"], sorted(["a.txt", *(n.decode("utf-8", "replace") for n in branch)]))
                self.assertEqual((res["policy"], res["has_overlap"], res["overlapping_files"]),
                                 (policy, overlap, overlapping))
                json.dumps(res).encode("utf-8")

    def test_fork_head_branch_colliding_with_origin_branch_fetches_pull_ref(self):
        from factonio.repos import inspect_pr_gate

        with isolated_hermes_home() as home, _git_env():
            repo = Repo(home)
            repo.register()
            # Fork PR: its head lives only at refs/pull/12/head; headRefName "main" collides with origin/main.
            _git(repo.seed, "checkout", "-q", "-b", "fork-main", "main")
            fork_head = _commit(repo.seed, {"b.txt": "b\nfork\n"}, "fork change")
            _git(repo.seed, "push", "-q", "origin", "fork-main:refs/pull/12/head")
            _git(repo.seed, "checkout", "-q", "main")
            repo.trunk({"b.txt": "b\ntrunk\n"})
            with self.assertRaises(AssertionError):
                _git(repo.local, "cat-file", "-e", f"{fork_head}^{{commit}}")

            node = _pr_node(head_branch="main", head_sha=fork_head)
            with mock.patch("factonio.repos._run_gh", Gh({12: node})):
                gate = inspect_pr_gate("acme/sample", 12, fetch=True)
            self.assertIsNotNone(gate["trunk_drift"], gate)
            self.assertEqual(gate["trunk_drift"]["policy"], "overlap_rebase_required")
            self.assertEqual(gate["trunk_drift"]["overlapping_files"], ["b.txt"])
            self.assertEqual(gate["blocker_category"], "conflicts")
            self.assertFalse(gate["ready_to_merge"])
            self.assertEqual(_git(repo.local, "rev-parse", "refs/factonio/change/12/head"), fork_head)

    def test_fetch_applies_to_patch_continuity_without_trunk_drift(self):
        from factonio.repos import inspect_pr_gate, merge_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = Repo(home)
            repo.register()
            verified = repo.head
            _git(repo.local, "fetch", "-q", "origin")  # verified commit is local
            repo.trunk({"c.txt": "unrelated\n"})
            _git(repo.seed, "checkout", "-q", "feat/x")
            _git(repo.seed, "rebase", "-q", "main")
            rebased = _git(repo.seed, "rev-parse", "HEAD")
            _git(repo.seed, "push", "-q", "--force", "origin", "feat/x")
            _git(repo.seed, "checkout", "-q", "main")
            node = _pr_node(head_branch="feat/x", head_sha=rebased)
            views = {12: {"state": "MERGED", "mergedAt": "2026-11-26T00:00:00Z", "baseRefName": "main"}}

            with mock.patch("factonio.repos._run_gh", Gh({12: node})):
                unfetched = inspect_pr_gate("acme/sample", 12, verified_head_sha=verified, check_trunk_drift=False)
            self.assertFalse(unfetched["patch_continuity"]["ok"])
            self.assertIn("not available locally", unfetched["patch_continuity"]["error"])

            with mock.patch("factonio.repos._run_gh", Gh({12: node})):
                fetched = inspect_pr_gate(
                    "acme/sample", 12, verified_head_sha=verified, check_trunk_drift=False, fetch=True,
                )
            self.assertIsNone(fetched["trunk_drift"])
            self.assertTrue(fetched["patch_continuity"]["ok"], fetched["patch_continuity"])
            self.assertTrue(fetched["patch_continuity"]["continuous"])

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = Repo(home)
            repo.register()
            verified = repo.head
            _git(repo.local, "fetch", "-q", "origin")
            repo.trunk({"c.txt": "unrelated\n"})
            _git(repo.seed, "checkout", "-q", "feat/x")
            _git(repo.seed, "rebase", "-q", "main")
            rebased = _git(repo.seed, "rev-parse", "HEAD")
            _git(repo.seed, "push", "-q", "--force", "origin", "feat/x")
            _git(repo.seed, "checkout", "-q", "main")
            gh = Gh({12: _pr_node(head_branch="feat/x", head_sha=rebased)}, views=views)
            with mock.patch("factonio.repos._run_gh", gh):
                merged = merge_pr(
                    "acme/sample", 12, expected_head_sha=verified, allow_patch_continuity=True,
                    check_trunk_drift=False, fetch=True,
                )
            self.assertTrue(merged["merged"], merged)
            self.assertEqual(merged["head_sha"], rebased)
            self.assertTrue(merged["patch_continuity"]["continuous"])


def _stack_prs(**overrides: dict) -> dict[int, dict]:
    prs = {
        10: _pr_node(10, head_branch="s/1", head_sha="1" * 40, base_branch="main"),
        11: _pr_node(11, head_branch="s/2", head_sha="2" * 40, base_branch="s/1"),
        12: _pr_node(12, head_branch="s/3", head_sha="3" * 40, base_branch="s/2"),
    }
    for key, fields in overrides.items():
        n = int(key.lstrip("p"))
        prs[n] = _pr_node(n, head_branch=prs[n]["headRefName"], head_sha=prs[n]["headRefOid"],
                          base_branch=prs[n]["baseRefName"], **fields)
    return prs


class TestMergePinnedFormalGate(unittest.TestCase):
    """A merge pinned to a verified head fetches a missing PR head and never skips the `formal_spec` gate silently."""

    def _gates(self, *, pinned: bool, specs: list[str]) -> tuple[Any, mock.Mock]:
        from factonio.repos import pr_gate

        kw = {"state_u": "OPEN", "head_sha": "a" * 40, "head_branch": "feat/x", "verified_head_sha": "a" * 40,
              "check_trunk_drift": False, "fetch": False, "true_base": "main", "default_branch": "main",
              "entry": None, "change_id": 12, "remote": "origin"}
        with mock.patch.object(pr_gate, "verify_commit", return_value=None), \
                mock.patch.object(pr_gate, "check_formal_specs_at_commit", return_value={"formal_specs": specs}), \
                mock.patch.object(pr_gate, "_fetch_gate_refs") as fetch:
            return pr_gate._local_gates(Path("/checkout"), merge_pinned=pinned, **kw)[2], fetch

    def test_missing_head_is_fetched_and_blocks_even_without_local_formal_specs(self):
        for specs in (["fast-path-formal"], []):  # local HEAD's hooks never vouch for an unreadable PR head
            with self.subTest(specs=specs):
                gate, fetch = self._gates(pinned=True, specs=specs)
                fetch.assert_called_once()
                self.assertEqual((gate["blocking"], gate["ok"], gate["checked"]), (True, False, False))
                self.assertIn("required formal_spec hooks cannot be verified at PR head", gate["findings"][0])
        gate, fetch = self._gates(pinned=False, specs=["fast-path-formal"])
        self.assertEqual((gate, fetch.call_count), (None, 0))

    def test_listed_but_unreadable_harness_file_blocks_a_pinned_merge(self):
        from factonio.harness import loosening
        from factonio.repos import pr_gate

        with isolated_hermes_home() as home, _git_env():
            _, local, _seed = _make_origin(home)
            head = _git(local, "rev-parse", "HEAD")
            self.assertEqual(pr_gate._local_formal_spec_gate(local, head_sha=head, required=True)["blocking"], False)
            (local / ".factonio").mkdir()
            (local / ".factonio" / "harness.json").write_text('{"schema_version": 2, "hooks": []}\n')
            pinned = _commit(local, {}, "harness")
            real_git_ro = loosening.facade()._git_ro

            def show_fails(root: Any, args: list[str], **kw: Any) -> Any:
                if args[0] == "show" and args[1].endswith(":.factonio/harness.json"):
                    return subprocess.CompletedProcess(args, 128, "", "fatal: missing promisor object")
                return real_git_ro(root, args, **kw)

            with mock.patch.object(loosening.facade(), "_git_ro", side_effect=show_fails):
                gate = pr_gate._local_formal_spec_gate(local, head_sha=pinned, required=True)
                self.assertEqual((gate["blocking"], gate["ok"]), (True, False))
                self.assertIn("cannot be verified at PR head", gate["findings"][0])
                categories: dict[str, list[str]] = {"ci_failed": [], "ci_pending": []}
                pr_gate._gate_ci(categories, [], [], False, merge_blocked_by_rollup=False, head_rollup_state=None,
                                 formal_spec_gate=gate)
                self.assertEqual(len(categories["ci_failed"]), 1)
                self.assertEqual(pr_gate._local_formal_spec_gate(local, head_sha=head, required=True)["blocking"],
                                 False, "a readable commit without formal hooks still passes")

    def test_blocking_gate_is_a_ci_failed_blocker(self):
        from factonio.repos.pr_gate import _gate_ci

        categories: dict[str, list[str]] = {"ci_failed": [], "ci_pending": []}
        _gate_ci(categories, [], [], False, merge_blocked_by_rollup=False, head_rollup_state=None,
                 formal_spec_gate={"blocking": True, "findings": ["cannot be verified"]})
        self.assertEqual(categories["ci_failed"], ["formal_spec gate: cannot be verified"])


class TestStackGate(unittest.TestCase):
    def _stack(self, prs: dict[int, dict], numbers: Any) -> dict:
        from factonio.repos import inspect_stack_gate

        with mock.patch("factonio.repos._run_gh", Gh(prs)):
            return inspect_stack_gate("acme/sample", numbers)

    def test_all_ready_orders_bottom_to_top(self):
        with isolated_hermes_home():
            res = self._stack(_stack_prs(), [12, 10, 11])
        self.assertTrue(res["ok"])
        self.assertEqual(res["order"], [10, 11, 12])
        self.assertTrue(res["ready_to_merge"])
        self.assertEqual(res["contiguous_ready_run"], [10, 11, 12])
        self.assertIsNone(res["ceiling"])
        self.assertIsNone(res["highest_blocker_category"])
        self.assertIsNone(res["lowest_pending_frontier"])
        self.assertEqual(res["next_action"]["action"], "merge_bottom")
        self.assertEqual(res["next_action"]["pr_number"], 10)
        self.assertEqual(
            list(res["categories_summary"]), ["conflicts", "review_threads", "ci_failed", "human_approval", "ci_pending"],
        )

    def test_category_major_order_across_stack(self):
        prs = _stack_prs(
            p10={"isDraft": True},
            p11={"contexts": [_check("ci", None, "QUEUED")], "rollup_state": "PENDING"},
            p12={"mergeable": "CONFLICTING"},
        )
        with isolated_hermes_home():
            res = self._stack(prs, [10, 11, 12])
        # conflicts on the tip outrank the bottom's human_approval and the middle's pending checks.
        self.assertEqual(res["next_action"]["category"], "conflicts")
        self.assertEqual(res["next_action"]["pr_number"], 12)
        self.assertEqual(res["highest_blocker_category"], "conflicts")
        self.assertEqual([e["pr_number"] for e in res["categories_summary"]["human_approval"]], [10])
        self.assertEqual([e["pr_number"] for e in res["categories_summary"]["ci_pending"]], [11])
        frontier = res["lowest_pending_frontier"]
        self.assertEqual(frontier["pr_number"], 11)
        self.assertEqual(frontier["pending_checks"], ["ci"])
        self.assertEqual(frontier["pending_review_automations"], [])
        self.assertFalse(frontier["review_automation_running"])
        self.assertEqual(
            (frontier["head_branch"], frontier["base_branch"], frontier["head_sha"]), ("s/2", "s/1", "2" * 40),
        )
        self.assertEqual(res["contiguous_ready_run"], [])
        ceiling = res["ceiling"]
        self.assertEqual(ceiling["pr_number"], 10)
        self.assertEqual(ceiling["blocker_category"], "human_approval")
        self.assertEqual(ceiling["blockers"], ["PR is still a draft"])
        self.assertEqual((ceiling["head_branch"], ceiling["base_branch"], ceiling["head_sha"]), ("s/1", "main", "1" * 40))
        self.assertFalse(res["ready_to_merge"])

        # Pending is the lowest priority: a failed CI check above it wins next_action.
        prs = _stack_prs(
            p10={"contexts": [_check("ci", None, "QUEUED")], "rollup_state": "PENDING"},
            p12={"contexts": [_check("ci", "FAILURE")], "rollup_state": "FAILURE"},
        )
        with isolated_hermes_home():
            res = self._stack(prs, [10, 11, 12])
        self.assertEqual((res["next_action"]["category"], res["next_action"]["pr_number"]), ("ci_failed", 12))
        self.assertEqual(res["lowest_pending_frontier"]["pr_number"], 10)

        # Ready prefix then a ceiling.
        with isolated_hermes_home():
            res = self._stack(_stack_prs(p12={"reviewDecision": "CHANGES_REQUESTED"}), [10, 11, 12])
        self.assertEqual(res["contiguous_ready_run"], [10, 11])
        self.assertEqual(res["ceiling"]["pr_number"], 12)
        self.assertEqual(res["ceiling"]["blocker_category"], "human_approval")
        self.assertIsNone(res["lowest_pending_frontier"])
        self.assertEqual(res["next_action"]["action"], "human_gate")

        # REVIEW_REQUIRED and green-CI BLOCKED are human_approval gates, never CI reruns.
        for fields in ({"reviewDecision": "REVIEW_REQUIRED"}, {"mergeStateStatus": "BLOCKED"}):
            with isolated_hermes_home():
                res = self._stack(_stack_prs(p11=fields), [10, 11, 12])
            self.assertEqual(res["contiguous_ready_run"], [10], fields)
            self.assertEqual((res["ceiling"]["pr_number"], res["ceiling"]["blocker_category"]), (11, "human_approval"), fields)
            self.assertEqual(res["highest_blocker_category"], "human_approval", fields)
            self.assertEqual([e["pr_number"] for e in res["categories_summary"]["human_approval"]], [11], fields)
            self.assertEqual(res["categories_summary"]["ci_failed"], [], fields)
            self.assertEqual(
                (res["next_action"]["action"], res["next_action"]["category"]), ("human_gate", "human_approval"), fields,
            )

        # Review automation alone makes a PR the pending frontier.
        bot = _check("Cursor Bugbot", None, "IN_PROGRESS")
        with isolated_hermes_home():
            res = self._stack(_stack_prs(p11={"contexts": [_check("ci"), bot], "rollup_state": "PENDING"}), [10, 11, 12])
        frontier = res["lowest_pending_frontier"]
        self.assertEqual(frontier["pr_number"], 11)
        self.assertTrue(frontier["review_automation_running"])
        self.assertEqual(frontier["pending_review_automations"], ["Cursor Bugbot"])

    def test_cycle_is_detected_without_looping(self):
        prs = {
            1: _pr_node(1, head_branch="x", head_sha="1" * 40, base_branch="y"),
            2: _pr_node(2, head_branch="y", head_sha="2" * 40, base_branch="x"),
        }
        with isolated_hermes_home():
            res = self._stack(prs, [1, 2])
        self.assertTrue(res["ok"])
        self.assertTrue(res["cycle_detected"])
        self.assertEqual(res["order"], [1, 2])
        self.assertFalse(res["ready_to_merge"])
        self.assertEqual(res["next_action"]["action"], "fix_stack_cycle")

    def test_validation_and_errors(self):
        from factonio.repos import inspect_stack_gate

        with isolated_hermes_home():
            for bad in ([], [0], ["x"], [True], "12,13", None):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    inspect_stack_gate("acme/sample", bad)
            res = self._stack(_stack_prs(), [10, 99])
        self.assertFalse(res["ok"])
        self.assertIn("PR #99", res["error"])
        self.assertFalse(res["ready_to_merge"])


class TestCliAndTools(unittest.TestCase):
    def setUp(self) -> None:
        gate = auto_policy_gate()  # exercise the merge domain behind factonio_land_change
        gate.start()
        self.addCleanup(gate.stop)

    def _cli(self, prs: dict[int, dict], *argv: str) -> tuple[int, str]:
        from factonio.entrypoints.commands import register_cli

        class _Ctx:
            cli: dict = {}

            def register_cli_command(self, name, *, help, setup_fn, handler_fn):
                self.cli[name] = (setup_fn, handler_fn)

        ctx = _Ctx()
        register_cli(ctx, PLUGIN_ROOT)
        setup_fn, handler_fn = ctx.cli["factonio"]
        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_fn(parser)
        out = io.StringIO()
        code = 0
        with mock.patch("factonio.repos._run_gh", Gh(prs)), contextlib.redirect_stdout(out):
            try:
                handler_fn(parser.parse_args(list(argv)))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue()

    def _tools(self) -> dict:
        from factonio.entrypoints.agent_tools import register_tools

        class _Ctx:
            tools: dict = {}

            def register_tool(self, *, name, toolset, schema, handler, **kw):
                self.tools[name] = {"schema": schema, "handler": handler}

        ctx = _Ctx()
        register_tools(ctx)
        return ctx.tools

    def test_cli_stack_and_single_gate(self):
        with isolated_hermes_home():
            code, out = self._cli(_stack_prs(), "change-gate", "acme/sample", "--stack", "12,11,10")
            self.assertEqual(code, 0, out)
            self.assertIn("READY: acme/sample stack #10 -> #11 -> #12", out)
            self.assertIn("Next action: merge_bottom on #10", out)

            code, out = self._cli(_stack_prs(p11={"isDraft": True}), "--json", "change-gate", "acme/sample", "--stack", "10,11,12")
            self.assertEqual(code, 1)
            data = json.loads(out)
            self.assertEqual(data["ceiling"]["pr_number"], 11)
            self.assertEqual(data["ceiling"]["blocker_category"], "human_approval")
            self.assertIsNone(data["lowest_pending_frontier"])

            pending = _stack_prs(p11={"contexts": [_check("ci", None, "QUEUED")], "rollup_state": "PENDING"})
            code, out = self._cli(pending, "change-gate", "acme/sample", "--stack", "10,11,12")
            self.assertEqual(code, 1)
            self.assertIn("BLOCKED (ci_pending): acme/sample stack #10 -> #11 -> #12", out)
            self.assertIn("Ready run: #10; ceiling: #11; pending frontier: #11", out)
            self.assertEqual(data["contiguous_ready_run"], [10])

            code, out = self._cli(_stack_prs(), "change-gate", "acme/sample", "--stack", "10,abc")
            self.assertEqual(code, 1)
            self.assertIn("Error:", out)

            code, out = self._cli(_stack_prs(), "change-gate", "acme/sample")
            self.assertEqual(code, 1)
            self.assertIn("pass a change_id or --stack", out)

            node = _pr_node(10, contexts=[_check("ci"), _check("Code Review Gate", "ACTION_REQUIRED")])
            code, out = self._cli({10: node}, "change-gate", "acme/sample", "10")
            self.assertEqual(code, 1)
            self.assertIn("BLOCKED (human_approval)", out)
            self.assertIn("Approval gates: Code Review Gate", out)

    def test_tool_schemas_and_stack_handler(self):
        with isolated_hermes_home():
            tools = self._tools()
            gate_schema = tools["factonio_change_gate"]["schema"]["parameters"]
            self.assertEqual(gate_schema["required"], ["repo"])
            for key in ("change_id", "stack_change_ids", "verified_head_sha", "fetch"):
                self.assertIn(key, gate_schema["properties"])
            merge_props = tools["factonio_land_change"]["schema"]["parameters"]["properties"]
            for key in ("allow_stacked_merge", "allow_patch_continuity", "fetch"):
                self.assertIn(key, merge_props)
                self.assertFalse(merge_props[key]["default"])

            handler = tools["factonio_change_gate"]["handler"]
            self.assertFalse(json.loads(handler({"repo": "acme/sample"}))["ok"])
            gh_calls = Gh(_stack_prs())
            with mock.patch("factonio.repos._run_gh", gh_calls):
                for bad in ("false", 0, 1, None):
                    for target in ({"change_id": 10}, {"stack_change_ids": [10, 11]}):
                        out = json.loads(handler({"repo": "acme/sample", **target, "fetch": bad}))
                        self.assertEqual((out["ok"], out["error"]), (False, "fetch must be a boolean"), (bad, target))
            self.assertEqual(gh_calls.calls, [])
            with mock.patch("factonio.repos._run_gh", Gh(_stack_prs())):
                stack = json.loads(handler({"repo": "acme/sample", "stack_change_ids": [11, 10, 12]}))
                single = json.loads(handler({"repo": "acme/sample", "change_id": 10}))
            self.assertEqual(stack["order"], [10, 11, 12])
            self.assertTrue(stack["ready_to_merge"])
            self.assertTrue(single["ready_to_merge"])
            self.assertIn("approval_gates", single)

            from factonio import trail

            rows = [r for r in trail.query_decisions(limit=50) if r["decision"] == "change_gate"]
            self.assertTrue(any((r.get("evidence") or {}).get("stack_change_ids") == [11, 10, 12] for r in rows), rows)

    def test_merge_tool_refuses_stacked_by_default(self):
        with isolated_hermes_home(stores=True):
            handler = self._tools()["factonio_land_change"]["handler"]
            views = {11: {"state": "MERGED", "mergedAt": "2026-11-26T00:00:00Z", "baseRefName": "s/1"}}
            gh = Gh(_stack_prs(), views=views)
            with mock.patch("factonio.repos._run_gh", gh):
                refused = json.loads(handler({"repo": "acme/sample", "change_id": 11}))
                forced = json.loads(handler({"repo": "acme/sample", "change_id": 11, "allow_stacked_merge": True}))
            self.assertEqual((refused["ok"], refused["refused"]), (False, True))
            self.assertIn("stacked", refused["error"])
            self.assertTrue(forced["merged"], forced)

            from factonio import trail

            rows = [r for r in trail.query_decisions(limit=50) if r["decision"] == "land_change"]
            flags = sorted(bool((r.get("evidence") or {}).get("allow_stacked_merge")) for r in rows)
            self.assertEqual(flags, [False, True])


class TestMergeTrailAudit(unittest.TestCase):
    """Cross-unit: refused merges must not read as gate loosening in `trail --audit`."""

    CTX = {"repo": "acme/sample", "workstream": "demo-stack", "card_id": "t_demo", "actor": "orchestrator"}

    def setUp(self) -> None:
        gate = auto_policy_gate()  # exercise the merge domain behind factonio_land_change
        gate.start()
        self.addCleanup(gate.stop)

    def _handler(self):
        from factonio.entrypoints.agent_tools import register_tools

        tools: dict[str, Any] = {}

        class _Ctx:
            def register_tool(self, **kw: Any) -> None:
                tools[kw["name"]] = kw

            def __getattr__(self, name: str) -> Any:
                return lambda *a, **k: None

        register_tools(_Ctx())
        return tools["factonio_land_change"]["handler"]

    def _audit(self) -> dict:
        from factonio import trail

        return trail.audit_trail_evidence(workstream=self.CTX["workstream"])

    def test_refused_stacked_merge_then_bottom_up_is_clean(self):
        with isolated_hermes_home(stores=True):
            handler = self._handler()
            prs = _stack_prs()
            views = {10: {"state": "MERGED", "mergedAt": "2026-11-26T00:00:00Z", "baseRefName": "main"},
                     11: {"state": "MERGED", "mergedAt": "2026-11-26T00:01:00Z", "baseRefName": "main"}}
            with mock.patch("factonio.repos._run_gh", Gh(prs, views=views)):
                refused = json.loads(handler({**self.CTX, "change_id": 11}))
            self.assertFalse(refused["ok"])
            self.assertIn("allow_stacked_merge=True", refused["error"])

            restacked = dict(prs)
            restacked[11] = _pr_node(11, head_branch="s/2", head_sha="2" * 40, base_branch="main")
            with mock.patch("factonio.repos._run_gh", Gh(restacked, views=views)):
                first = json.loads(handler({**self.CTX, "change_id": 10}))
                second = json.loads(handler({**self.CTX, "change_id": 11}))
            self.assertTrue(first["merged"], first)
            self.assertTrue(second["merged"], second)

            audit = self._audit()
            self.assertEqual(audit["counts"]["gate_loosening"], 0, audit)
            self.assertTrue(audit["clean"], audit)

    def test_refused_head_mismatch_without_continuity_is_not_loosening(self):
        with isolated_hermes_home(stores=True):
            handler = self._handler()
            with mock.patch("factonio.repos._run_gh", Gh({12: _pr_node(12)})):
                refused = json.loads(handler({**self.CTX, "change_id": 12, "expected_head_sha": "b" * 40}))
            self.assertFalse(refused["ok"])
            self.assertIn("HEAD mismatch", refused["error"])
            self.assertEqual(self._audit()["counts"]["gate_loosening"], 0)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_patch_continuity_override_is_flagged_but_refused_mismatch_is_not(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            handler = self._handler()
            repo = Repo(home)
            repo.register()
            verified = repo.head
            repo.trunk({"c.txt": "unrelated\n"})
            _git(repo.seed, "checkout", "-q", "feat/x")
            _git(repo.seed, "rebase", "-q", "main")
            rebased = _git(repo.seed, "rev-parse", "HEAD")
            _git(repo.seed, "push", "-q", "--force", "origin", "feat/x")
            _git(repo.seed, "checkout", "-q", "main")
            _git(repo.local, "fetch", "-q", "origin")
            views = {12: {"state": "MERGED", "mergedAt": "2026-11-26T00:00:00Z", "baseRefName": "main"}}
            args = {**self.CTX, "change_id": 12, "expected_head_sha": verified}

            with mock.patch("factonio.repos._run_gh", Gh({12: _pr_node(head_sha=rebased)}, views=views)):
                refused = json.loads(handler(args))
            self.assertFalse(refused["ok"])
            self.assertIn("HEAD mismatch", refused["error"])
            self.assertEqual(self._audit()["counts"]["gate_loosening"], 0)

            with mock.patch("factonio.repos._run_gh", Gh({12: _pr_node(head_sha=rebased)}, views=views)):
                carried = json.loads(handler({**args, "allow_patch_continuity": True}))
            self.assertTrue(carried["merged"], carried)
            audit = self._audit()
            self.assertEqual(audit["counts"]["gate_loosening"], 1, audit)
            finding = next(f for f in audit["findings"] if f["kind"] == "gate_loosening")
            self.assertEqual(finding["tokens"], ["allow_patch_continuity"])
            self.assertEqual(finding["result"], "merged")

    def test_explicit_stacked_override_is_flagged(self):
        with isolated_hermes_home(stores=True):
            handler = self._handler()
            views = {11: {"state": "MERGED", "mergedAt": "2026-11-26T00:00:00Z", "baseRefName": "s/1"}}
            with mock.patch("factonio.repos._run_gh", Gh(_stack_prs(), views=views)):
                forced = json.loads(handler({**self.CTX, "change_id": 11, "allow_stacked_merge": True}))
            self.assertTrue(forced["merged"], forced)
            audit = self._audit()
            self.assertFalse(audit["clean"])
            self.assertEqual(audit["counts"]["gate_loosening"], 1, audit)


def _timed(name: str, conclusion: Optional[str], status: str, started: Any, completed: Any) -> dict:
    return {**_check(name, conclusion, status), "startedAt": started, "completedAt": completed}


class TestGateCheckDetailsAndSnapshots(unittest.TestCase):
    def test_github_check_details_map_every_state_and_exclude_approval_gates(self):
        contexts = [
            {**_timed("unit", "SUCCESS", "COMPLETED", "2026-12-01T10:00:00Z", "2026-12-01T10:01:30Z"),
             "detailsUrl": "https://github.com/acme/sample/actions/runs/1/job/2"},
            _timed("neutral", "NEUTRAL", "COMPLETED", None, None),
            _timed("docs", "SKIPPED", "COMPLETED", "2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z"),
            _timed("lint", "FAILURE", "COMPLETED", "2026-12-01T10:02:00Z", "2026-12-01T10:01:00Z"),
            _timed("e2e", None, "IN_PROGRESS", "2026-12-01T10:00:00Z", None),
            _check("deploy", None, "QUEUED"), _check("stale", "STALE"),
            _check("owner", "ACTION_REQUIRED"), _check("Code Review Gate", None, "PENDING"),
            {**_status("legacy/ci"), "targetUrl": "https://ci.example.com/b/3"}, _status("coverage", "PENDING"), _status("expected", "EXPECTED"),
            _status("bad", "ERROR"), _status("manual approval", "PENDING"),
        ]
        with isolated_hermes_home():
            gate = _gate(_pr(context_pages=[_page(contexts)], rollup_state="FAILURE"))
        self.assertEqual(gate["check_details"], [
            {"name": "unit", "status": "pass", "optional": False, "duration_s": 90.0,
             "url": "https://github.com/acme/sample/actions/runs/1/job/2"},
            {"name": "neutral", "status": "pass", "optional": False, "duration_s": None, "url": None},
            {"name": "docs", "status": "skipped", "optional": False, "duration_s": 0.0, "url": None},
            {"name": "lint", "status": "fail", "optional": False, "duration_s": None, "url": None},
            {"name": "e2e", "status": "running", "optional": False, "duration_s": None, "url": None},
            {"name": "deploy", "status": "queued", "optional": False, "duration_s": None, "url": None},
            {"name": "stale", "status": "queued", "optional": False, "duration_s": None, "url": None},
            {"name": "legacy/ci", "status": "pass", "optional": False, "duration_s": None,
             "url": "https://ci.example.com/b/3"},
            {"name": "coverage", "status": "running", "optional": False, "duration_s": None, "url": None},
            {"name": "expected", "status": "queued", "optional": False, "duration_s": None, "url": None},
            {"name": "bad", "status": "fail", "optional": False, "duration_s": None, "url": None},
        ])
        # The legacy buckets are unchanged (skipped still counts as passed there).
        self.assertEqual(gate["checks"], {"passed": ["unit", "neutral", "docs", "legacy/ci"],
                                          "failed": ["lint (failure)", "bad (error)"],
                                          "pending": ["e2e", "deploy", "stale (stale)", "coverage", "expected"]})
        self.assertEqual(gate["approval_gates"], ["owner", "Code Review Gate", "manual approval"])
        self.assertIs(gate["threads_truncated"], False)
        self.assertIn("... on CheckRun { name status conclusion startedAt completedAt detailsUrl databaseId ",
                      " ".join(_PR_GATE_QUERY().split()))
        self.assertIn("... on StatusContext { context state targetUrl }", _PR_GATE_QUERY())

    def test_every_remote_gate_persists_a_snapshot_with_its_source(self):
        from factonio.repos import inspect_pr_gate
        from factonio.trail import read_gate_snapshot

        with isolated_hermes_home():
            with mock.patch("factonio.repos._run_gh", FakeGh(_pr())):
                inspect_pr_gate("acme/sample", 12, record_trail=False)
            snap = read_gate_snapshot("acme-sample", 12)
            self.assertEqual((snap["source"], snap["ok"], snap["head_sha"], snap["change_ref"], snap["url"]),
                             ("change_gate", True, HEAD_SHA, "#12", "https://github.com/acme/sample/pull/12"))
            self.assertEqual((snap["ci"]["checks_passed"], snap["reviews"]["approved"]), (1, True))
            with mock.patch("factonio.repos._run_gh", return_value=_proc("", rc=1, stderr="HTTP 401: Bad credentials")):
                failed = inspect_pr_gate("acme/sample", 12, record_trail=False, source="land_change")
            self.assertFalse(failed["ok"])
            err = read_gate_snapshot("acme-sample", 12)
            self.assertEqual((err["source"], err["ok"], err["error_kind"], err["last_ok_at"], err["ci"]["checks"]),
                             ("land_change", False, "auth", snap["checked_at"], []))
            self.assertNotIn("Bad credentials", json.dumps(err))
            with mock.patch("factonio.repos._run_gh", FakeGh(_pr(number=13))):
                inspect_pr_gate("acme/sample", 13, record_trail=False, source=None)
            self.assertIsNone(read_gate_snapshot("acme-sample", 13))

    def test_capture_failure_never_alters_or_breaks_the_gate(self):
        from factonio.repos import inspect_pr_gate

        with isolated_hermes_home():
            with mock.patch("factonio.repos._run_gh", FakeGh(_pr())):
                baseline = inspect_pr_gate("acme/sample", 12, record_trail=False, source=None)
            with mock.patch("factonio.repos._run_gh", FakeGh(_pr())), \
                    mock.patch("factonio.trail.gate_snapshots.atomic_write_json", side_effect=OSError("ro")):
                self.assertEqual(inspect_pr_gate("acme/sample", 12, record_trail=False), baseline)

    def test_local_forge_and_local_only_repositories_never_write_snapshots(self):
        from factonio.repos.forge import capture_gate_result
        from factonio.trail.gate_snapshots import gate_snapshots_dir

        with isolated_hermes_home():
            capture_gate_result({"repo": "local/app", "slug": "local-app", "forge": "local"}, "local/app", 3,
                                {"ok": True}, source="change_gate")
            capture_gate_result(None, "acme/sample", 3, {"ok": False, "local_only": True}, source="change_gate")
            capture_gate_result({"repo": "acme/sample", "slug": "acme-sample", "local_only": True}, "acme/sample", 3,
                                {"ok": True}, source="change_gate")
            self.assertFalse(gate_snapshots_dir().exists())

    def test_gitlab_forge_gate_emits_details_and_captures_only_with_a_source(self):
        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.foundation.ports import ChangeCheck, ChangeState
        from factonio.repos import add_repo, get_repo
        from factonio.repos.pr_gate import inspect_forge_gate
        from factonio.trail import read_gate_snapshot

        checks = (ChangeCheck("unit", "pass", optional=False, duration_s=3.5), ChangeCheck("flaky", "skipped",
                                                                                         optional=True),
                  ChangeCheck("e2e", "pending", url="http://x/-/jobs/2"), ChangeCheck("lint", "fail", url="https://x/-/jobs/1"))
        live = ChangeState(forge="gitlab", change_id=3, state="open", head_sha="a" * 40, head_branch="f",
                           base_branch="main", mergeable=None, approved=None, checks=checks)
        with isolated_hermes_home() as home:
            (home / "gl" / ".git").mkdir(parents=True)
            add_repo("https://gitlab.com/grp/app", local_path=str(home / "gl"), clone=False, inspect_remote=False)
            kw: dict[str, Any] = {"verified_head_sha": None, "check_trunk_drift": False, "fetch": False,
                                  "remote": "origin", "merge_pinned": False}
            with mock.patch.object(GitLabForgeAdapter, "inspect_change", return_value=live):
                gate = inspect_forge_gate("grp-app", get_repo("grp-app"), 3, **kw)
                self.assertIsNone(read_gate_snapshot("grp-app", 3))
                inspect_forge_gate("grp-app", get_repo("grp-app"), 3, source="land_change", **kw)
            self.assertEqual(gate["check_details"], [
                {"name": "unit", "status": "pass", "optional": False, "duration_s": 3.5, "url": None},
                {"name": "flaky", "status": "skipped", "optional": True, "duration_s": None, "url": None},
                {"name": "e2e", "status": "queued", "optional": False, "duration_s": None, "url": "http://x/-/jobs/2"},
                {"name": "lint", "status": "fail", "optional": False, "duration_s": None, "url": "https://x/-/jobs/1"},
            ])
            snap = read_gate_snapshot("grp-app", 3)
            self.assertEqual((snap["forge_label"], snap["change_ref"], snap["url"], snap["source"]),
                             ("GitLab", "!3", "https://gitlab.com/grp/app/-/merge_requests/3", "land_change"))
            self.assertEqual((snap["reviews"]["approved"], snap["branch"]["mergeable"], snap["ci"]["checks_skipped"]),
                             (None, None, 1))
            # Only the forge's https run link survives into the stored snapshot; the http one is dropped.
            self.assertEqual([c["url"] for c in snap["ci"]["checks"]], [None, None, None, "https://x/-/jobs/1"])

    def test_forge_gate_forwards_only_the_adapters_previous_passing_ci(self):
        import dataclasses

        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.foundation.ports import ChangeCheck, ChangeState
        from factonio.repos import add_repo, get_repo
        from factonio.repos.pr_gate import inspect_forge_gate

        live = ChangeState(forge="gitlab", change_id=3, state="open", head_sha="a" * 40, head_branch="f",
                           base_branch="main", checks=(ChangeCheck("lint", "fail"),))
        kw: dict[str, Any] = {"verified_head_sha": None, "check_trunk_drift": False, "fetch": False,
                              "remote": "origin", "merge_pinned": False}
        with isolated_hermes_home() as home:
            (home / "gl" / ".git").mkdir(parents=True)
            add_repo("https://gitlab.com/grp/app", local_path=str(home / "gl"), clone=False, inspect_remote=False)
            for value, expected in ((True, True), (False, False), ("yes", False), (1, False)):
                state = dataclasses.replace(live, had_previous_passing_ci=value)
                with self.subTest(value=value), mock.patch.object(GitLabForgeAdapter, "inspect_change",
                                                                  return_value=state):
                    gate = inspect_forge_gate("grp-app", get_repo("grp-app"), 3, **kw)
                    self.assertIs(gate["had_previous_passing_ci"], expected)
            local = home / "local"
            local.mkdir()
            _git(local, "init", "-q", "-b", "main")
            with _git_env():
                _commit(local, {"README.md": "hello\n"}, "init")
                _git(local, "checkout", "-q", "-b", "feat/x")
                _commit(local, {"x.txt": "x\n"}, "feat")
            add_repo("local/app", local_path=str(local))
            gate = inspect_forge_gate("local-app", get_repo("local-app"), "feat/x", **kw)
            self.assertEqual((gate["ok"], gate["forge"], gate["had_previous_passing_ci"]), (True, "local", False))

    def test_mechanical_verify_pr_metadata_captures_as_mechanical_verify(self):
        from factonio.orchestrator.mechanical_verify import safe_pr_gate

        with mock.patch("factonio.repos.inspect_pr_gate", return_value={"ok": True}) as gate:
            self.assertEqual(safe_pr_gate(None, "acme/sample", 7), {"ok": True})
        gate.assert_called_once_with("acme/sample", 7, fetch=True, record_trail=False, source="mechanical_verify")
        injected = mock.Mock(return_value={"ok": True})
        safe_pr_gate(injected, "acme/sample", 7)
        injected.assert_called_once_with("acme/sample", 7, fetch=True, record_trail=False)


def _PR_GATE_QUERY() -> str:
    from factonio.repos import _PR_GATE_QUERY as query

    return query


class TestGateRefresh(unittest.TestCase):
    def setUp(self):
        from factonio.repos import gate_refresh

        self.mod = gate_refresh
        self.assertEqual((gate_refresh.MAX_WORKERS, gate_refresh.BATCH_LIMIT, gate_refresh.REFRESH_TIMEOUT_S),
                         (2, 4, 30.0))

    def _fake_gate(self, release: threading.Event, calls: list) -> Any:
        def inspect(repo_slug: str, change_id: int, **kw: Any) -> dict:
            calls.append((repo_slug, change_id, kw))
            release.wait(5)
            return {"ok": True, "repo": "acme/sample", "state": "OPEN", "head_sha": HEAD_SHA, "check_details": []}
        return inspect

    def test_concurrent_refreshes_of_one_change_share_a_single_query(self):
        from tests._mechanical_verify import _register

        with isolated_hermes_home() as home:
            _register(home)
            release, calls, results = threading.Event(), [], []
            with mock.patch("factonio.repos.inspect_pr_gate", self._fake_gate(release, calls)):
                threads = [threading.Thread(target=lambda: results.append(self.mod.refresh_change_gate("acme-sample", 7)))
                           for _ in range(3)]
                for t in threads:
                    t.start()
                time.sleep(0.2)
                release.set()
                for t in threads:
                    t.join(5)
            self.assertEqual(len(calls), 1)
            # The refresh persists the snapshot itself (tagged with its source), never inside the query.
            self.assertEqual(calls[0][2], {"check_trunk_drift": False, "fetch": False, "record_trail": False,
                                           "source": None})
            self.assertEqual([(ok, snap["source"], err) for ok, snap, err in results],
                             [(True, "manual_refresh", None)] * 3)
            self.assertEqual(self.mod._INFLIGHT, {})
            self.assertEqual(self.mod.REFRESH_SLOTS.live, 0)

    def test_busy_slots_timeouts_and_failures_fail_closed_without_raw_errors(self):
        with isolated_hermes_home():
            held = [self.mod.REFRESH_SLOTS.try_acquire() for _ in range(2)]
            try:
                self.assertEqual(self.mod.refresh_change_gate("acme-sample", 7)[::2],
                                 (False, "Merge Gate refresh is busy; try again shortly"))
            finally:
                for _ in held:
                    self.mod.REFRESH_SLOTS.release()
            release = threading.Event()
            with mock.patch("factonio.repos.inspect_pr_gate", self._fake_gate(release, [])):
                self.assertEqual(self.mod.refresh_change_gate("acme-sample", 8, timeout_s=0.1),
                                 (False, None, "Merge Gate refresh timed out"))
                release.set()
                for _ in range(50):
                    if not self.mod._INFLIGHT:
                        break
                    time.sleep(0.05)
            failing = {"ok": False, "repo": "acme/sample", "error": "dial tcp /home/me/.hermes: no such host"}
            with mock.patch("factonio.repos.inspect_pr_gate", return_value=failing):
                self.assertEqual(self.mod.refresh_change_gate("acme-sample", 9),
                                 (False, None, "Merge Gate refresh failed (unreachable)"))
            with mock.patch("factonio.repos.inspect_pr_gate", side_effect=RuntimeError("/home/me boom")):
                self.assertEqual(self.mod.refresh_change_gate("acme-sample", 9),
                                 (False, None, "Merge Gate refresh failed (query_error)"))
            self.assertEqual(self.mod.REFRESH_SLOTS.live, 0)

    def test_raising_or_malformed_queries_persist_a_fail_closed_error_snapshot(self):
        from factonio.trail import capture_gate_snapshot, read_gate_snapshot
        from tests._mechanical_verify import _register

        with isolated_hermes_home() as home:
            _register(home)
            green = {"ok": True, "repo": "acme/sample", "state": "OPEN", "head_sha": HEAD_SHA, "ready_to_merge": True,
                     "mergeable": "MERGEABLE", "unresolved_threads": [],
                     "check_details": [{"name": "unit", "status": "pass", "optional": False}]}
            healthy = capture_gate_snapshot(green, repo_slug="acme-sample", forge="github", change_id=7,
                                            entry_has_required_checks=True)
            self.assertIs(healthy["ready_to_merge"], True)
            for label, patch in (("raises", {"side_effect": RuntimeError("/home/me boom")}),
                                 ("malformed", {"return_value": ["not", "a", "gate"]})):
                with self.subTest(label), mock.patch("factonio.repos.inspect_pr_gate", **patch):
                    ok, snap, err = self.mod.refresh_change_gate("acme-sample", 7)
                    stored = read_gate_snapshot("acme-sample", 7)
                    self.assertEqual((ok, err), (False, "Merge Gate refresh failed (query_error)"))
                    for view in (snap, stored):
                        self.assertEqual((view["ok"], view["error_kind"], view["ready_to_merge"], view["ci"]["checks"],
                                          view["ci"]["checks_passed"], view["last_ok_at"], view["source"]),
                                         (False, "query_error", False, [], 0, healthy["checked_at"], "manual_refresh"))
            self.assertEqual((self.mod._INFLIGHT, self.mod.REFRESH_SLOTS.live), ({}, 0))

    def test_kick_refreshes_only_due_open_remote_targets_in_one_bounded_batch(self):
        from datetime import datetime, timedelta, timezone

        from factonio.trail import capture_gate_snapshot

        now = datetime.now(timezone.utc)
        with isolated_hermes_home():
            fresh = {"ok": True, "repo": "acme/sample", "state": "OPEN", "head_sha": HEAD_SHA, "head_rollup_state":
                     "SUCCESS", "check_details": [{"name": "a", "status": "pass", "optional": False}]}
            capture_gate_snapshot(fresh, repo_slug="acme-sample", forge="github", change_id=1,
                                  now=now - timedelta(seconds=30))
            capture_gate_snapshot({**fresh, "state": "MERGED"}, repo_slug="acme-sample", forge="github", change_id=2,
                                  now=now - timedelta(hours=1))
            capture_gate_snapshot(fresh, repo_slug="acme-sample", forge="github", change_id=3,
                                  now=now - timedelta(seconds=180))
            base = {"forge": "github", "repo_slug": "acme-sample"}
            targets = [
                {**base, "change_id": 1}, {**base, "change_id": 1, "head_sha": "c" * 40},  # terminal, but the head moved
                {**base, "change_id": 2}, {**base, "change_id": 4, "merged": True}, {**base, "change_id": 5,
                                                                                       "state": "closed"},
                {**base, "forge": "local", "change_id": 6}, {**base, "change_id": 3}, {**base, "change_id": 7},
                {**base, "change_id": 8}, {**base, "change_id": 9}, {**base, "change_id": 10}, "junk",
                {**base, "change_id": True},
            ]
            seen: list = []
            with mock.patch.object(self.mod, "refresh_change_gate", side_effect=lambda *a, **k: seen.append((a, k))):
                self.assertIsNone(self.mod.kick_gate_refresh_if_due([targets[0], targets[2], targets[5]], now=now))
                worker = self.mod.kick_gate_refresh_if_due(targets, now=now)
                self.assertIsNotNone(worker)
                worker.join(5)
            self.assertEqual(seen, [((("acme-sample", n), {"source": "background_refresh"})) for n in (1, 3, 7, 8)])

    def test_kick_never_starts_a_second_worker_or_raises(self):
        release = threading.Event()
        blocker = threading.Thread(target=release.wait, args=(5,), daemon=True)
        blocker.start()
        target = {"forge": "github", "repo_slug": "acme-sample", "change_id": 1}
        try:
            with isolated_hermes_home(), mock.patch.dict(self.mod._WORKER, {"thread": blocker}):
                self.assertIsNone(self.mod.kick_gate_refresh_if_due([target]))
            with mock.patch.object(self.mod, "read_gate_snapshot", side_effect=OSError("boom")):
                self.assertIsNone(self.mod.kick_gate_refresh_if_due([target]))
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
