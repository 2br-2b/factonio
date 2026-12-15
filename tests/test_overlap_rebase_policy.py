"""Merge Gate `overlap_rebase_policy` (`strict` | `conflicts_only`): fail-closed config resolution, the clearable
repo override, the pure `evaluate_overlap_rebase_drift` waiver, real-git gate / merge behavior, and every adapter
(CLI, Agent Tools, Dashboard API)."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import Gh, Repo, _cli, _git, _git_env, _pr_node, _store, _tools

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

CORRUPT_CONFIGS = ("plugins: [\n", "plugins: 3\n", "plugins:\n  entries:\n    factonio:\n      settings: x\n")
BAD_VALUES: tuple[Any, ...] = (None, "", "  ", "default", "inherit", "loose", 1, True, ["strict"], {"v": "strict"})


def _write_root_config(home: Path, text: str) -> None:
    (home / "config.yaml").write_text(text, encoding="utf-8")


def _register(home: Path, **kw: Any) -> dict[str, Any]:
    from factonio.repos import add_repo

    local = home / "dev" / "sample"
    (local / ".git").mkdir(parents=True, exist_ok=True)
    return add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False, **kw)


def _set_raw_policy(value: Any) -> None:
    from factonio.config.config import list_repos, save_settings

    repos = list_repos()
    repos["acme-sample"]["overlap_rebase_policy"] = value
    save_settings({"repos": repos})


def _drift(policy: str = "overlap_rebase_required", **over: Any) -> dict[str, Any]:
    drift = {
        "ok": True,
        "policy": policy,
        "rebase_required": policy in {"overlap_rebase_required", "workflow_rebase_required"},
        "has_overlap": policy == "overlap_rebase_required",
        "overlapping_files": ["CHANGELOG.md"] if policy == "overlap_rebase_required" else [],
        "workflow_files": [".github/workflows/ci.yml"] if policy == "workflow_rebase_required" else [],
        "trunk_files": ["CHANGELOG.md"],
        "pr_files": ["CHANGELOG.md", "a.py"],
        "trunk_commits_ahead": 2,
    }
    drift.update(over)
    return drift


class TestOverlapRebasePolicyConfig(unittest.TestCase):
    def test_vocabulary_defaults_and_manifest(self):
        import hermes_yaml as yaml

        from factonio.config import config
        from factonio.foundation import vocabulary

        self.assertEqual(vocabulary.OVERLAP_REBASE_POLICIES, ("strict", "conflicts_only"))
        self.assertIs(config.OVERLAP_REBASE_POLICIES, vocabulary.OVERLAP_REBASE_POLICIES)
        self.assertEqual(config.DEFAULT_SETTINGS["default_overlap_rebase_policy"], "strict")
        schema = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))["config_schema"]
        entry = schema["default_overlap_rebase_policy"]
        self.assertEqual(
            (entry["type"], entry["choices"], entry["default"]), ("str", ["strict", "conflicts_only"], "strict")
        )

    def test_strict_parser(self):
        from factonio.config.config import strict_overlap_rebase_policy

        self.assertEqual(strict_overlap_rebase_policy(" Conflicts_Only ", source="x"), "conflicts_only")
        self.assertEqual(strict_overlap_rebase_policy("STRICT", source="x"), "strict")
        for bad in BAD_VALUES:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^src must be one of strict, conflicts_only"):
                strict_overlap_rebase_policy(bad, source="src")

    def test_global_default_resolution_fails_closed(self):
        from factonio.config.config import resolve_default_overlap_rebase_policy, save_settings

        with isolated_hermes_home() as home:
            self.assertEqual(resolve_default_overlap_rebase_policy(), "strict")
            self.assertFalse((home / "config.yaml").exists())
            save_settings({"default_rigor": "high"})
            self.assertEqual(resolve_default_overlap_rebase_policy(), "strict")
            save_settings({"default_overlap_rebase_policy": "conflicts_only"})
            self.assertEqual(resolve_default_overlap_rebase_policy(), "conflicts_only")
            for bad in (None, "", " ", "loose", 1, True):
                with self.subTest(bad=bad):
                    save_settings({"default_overlap_rebase_policy": bad})
                    with self.assertRaises(ValueError):
                        resolve_default_overlap_rebase_policy()
            for corrupt in CORRUPT_CONFIGS:
                with self.subTest(corrupt=corrupt):
                    _write_root_config(home, corrupt)
                    with self.assertRaisesRegex(ValueError, "unreadable or malformed"):
                        resolve_default_overlap_rebase_policy()

    def test_precedence_and_persisted_values(self):
        from factonio.config.config import resolve_overlap_rebase_policy, save_settings

        with isolated_hermes_home() as home:
            self.assertEqual(resolve_overlap_rebase_policy(), "strict")
            save_settings({"default_overlap_rebase_policy": "conflicts_only"})
            self.assertEqual(resolve_overlap_rebase_policy(repo={"slug": "legacy"}), "conflicts_only")
            self.assertEqual(resolve_overlap_rebase_policy(repo={"overlap_rebase_policy": "strict"}), "strict")
            self.assertEqual(
                resolve_overlap_rebase_policy(repo={"overlap_rebase_policy": "strict"}, override="conflicts_only"),
                "conflicts_only",
            )
            for bad in (None, "", "loose", 0):
                with self.subTest(repo_value=bad), self.assertRaisesRegex(ValueError, "repos.x.overlap_rebase_policy"):
                    resolve_overlap_rebase_policy(repo={"slug": "x", "overlap_rebase_policy": bad})
            for bad in ("", "loose", 1):
                with self.subTest(override=bad), self.assertRaises(ValueError):
                    resolve_overlap_rebase_policy(override=bad)

            _register(home, overlap_rebase_policy="strict")
            self.assertEqual(resolve_overlap_rebase_policy(repo_slug="acme-sample"), "strict")
            self.assertEqual(resolve_overlap_rebase_policy(repo_slug="acme/sample"), "strict")
            self.assertEqual(resolve_overlap_rebase_policy(repo_slug="missing-repo"), "conflicts_only")
            for bad in (None, "", "loose"):
                with self.subTest(repos_json=bad):
                    _set_raw_policy(bad)
                    with self.assertRaises(ValueError):
                        resolve_overlap_rebase_policy(repo_slug="acme-sample")
                    self.assertEqual(resolve_overlap_rebase_policy(repo_slug="acme-sample", override="strict"), "strict")
            _write_root_config(home, CORRUPT_CONFIGS[0])
            with self.assertRaises(ValueError):
                resolve_overlap_rebase_policy(repo={"slug": "legacy"})


class TestOverlapRebasePolicyRegistry(unittest.TestCase):
    def test_editable_and_clearable(self):
        from factonio.repos import _CLEARABLE_REPO_FIELDS, EDITABLE_REPO_FIELDS
        from factonio.repos.registry import validate_overlap_rebase_policy_override

        self.assertIn("overlap_rebase_policy", EDITABLE_REPO_FIELDS)
        self.assertIn("overlap_rebase_policy", _CLEARABLE_REPO_FIELDS)
        self.assertIsNone(validate_overlap_rebase_policy_override(None))
        self.assertIsNone(validate_overlap_rebase_policy_override(" Inherit "))
        self.assertEqual(validate_overlap_rebase_policy_override(" CONFLICTS_ONLY"), "conflicts_only")
        for bad in ("", " ", "default", "loose", 1, False):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_overlap_rebase_policy_override(bad)

    def test_update_sets_clears_idempotently_and_rejects_atomically(self):
        from factonio.repos import update_repo

        with isolated_hermes_home() as home:
            _register(home)
            self.assertNotIn("overlap_rebase_policy", _store(home)["acme-sample"])
            res = update_repo("acme-sample", overlap_rebase_policy=" Conflicts_Only ")
            self.assertEqual(
                (res["repo"]["overlap_rebase_policy"], res["updated_fields"]),
                ("conflicts_only", ["overlap_rebase_policy"]),
            )
            first = _store(home)
            update_repo("acme-sample", overlap_rebase_policy="conflicts_only")
            self.assertEqual(_store(home), first)
            for clear in (None, "inherit", "INHERIT"):
                with self.subTest(clear=clear):
                    update_repo("acme-sample", overlap_rebase_policy="strict")
                    update_repo("acme-sample", overlap_rebase_policy=clear)
                    self.assertNotIn("overlap_rebase_policy", _store(home)["acme-sample"])
                    cleared = _store(home)
                    update_repo("acme-sample", overlap_rebase_policy=clear)
                    self.assertEqual(_store(home), cleared)
            update_repo("acme-sample", overlap_rebase_policy="strict")
            before = _store(home)
            for bad in ("", "  ", "default", "loose", 1, True, ["strict"], {"v": "strict"}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    update_repo("acme-sample", merge_policy="ask", overlap_rebase_policy=bad)
            self.assertEqual(_store(home), before)

    def test_add_repo_sets_preserves_and_validates_first(self):
        from factonio.repos import add_repo

        with isolated_hermes_home() as home:
            local = home / "dev" / "sample"
            for bad in ("", "default", "loose"):
                with self.subTest(bad=bad), mock.patch("factonio.repos._run_gh") as gh, self.assertRaises(ValueError):
                    add_repo("acme/sample", local_path=str(local), overlap_rebase_policy=bad)
                gh.assert_not_called()
            self.assertFalse(local.exists())
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

            added = _register(home, overlap_rebase_policy="conflicts_only")
            self.assertEqual(added["repo"]["overlap_rebase_policy"], "conflicts_only")
            self.assertEqual(_register(home)["repo"]["overlap_rebase_policy"], "conflicts_only")
            self.assertNotIn("overlap_rebase_policy", _register(home, overlap_rebase_policy="inherit")["repo"])
            self.assertNotIn("overlap_rebase_policy", _store(home)["acme-sample"])


class TestEvaluateOverlapRebaseDrift(unittest.TestCase):
    def _eval(self, drift: Any, policy: str = "conflicts_only", mergeable: str = "MERGEABLE",
              state: str = "CLEAN") -> Any:
        from factonio.repos.pr_gate import evaluate_overlap_rebase_drift

        return evaluate_overlap_rebase_drift(
            drift, overlap_rebase_policy=policy, mergeable_u=mergeable, merge_state_u=state
        )

    def test_waives_mergeable_overlap_without_mutating_input(self):
        from factonio.foundation.vocabulary import GATE_LOOSENING_TOKENS

        drift = _drift()
        snapshot = copy.deepcopy(drift)
        for state in ("CLEAN", "BLOCKED", "UNSTABLE", "BEHIND", "HAS_HOOKS", "UNKNOWN", ""):
            with self.subTest(state=state):
                out = self._eval(drift, state=state)
                self.assertIsNot(out, drift)
                self.assertEqual(drift, snapshot)
                self.assertEqual(
                    {k: out[k] for k in ("policy", "rebase_required", "overlap_waived", "overlap_rebase_policy")},
                    {"policy": "overlap_allowed", "rebase_required": False, "overlap_waived": True,
                     "overlap_rebase_policy": "conflicts_only"},
                )
                self.assertEqual(out["waiver_reason"], "overlap_rebase_policy=conflicts_only; GitHub reports MERGEABLE")
                self.assertFalse(any(tok in out["waiver_reason"].lower() for tok in GATE_LOOSENING_TOKENS))
                for key in ("overlapping_files", "has_overlap", "trunk_files", "pr_files", "trunk_commits_ahead"):
                    self.assertEqual(out[key], snapshot[key])

    def test_never_waives_outside_the_exact_condition(self):
        cases = [
            ("strict", _drift(), "MERGEABLE", "CLEAN"),
            ("bogus", _drift(), "MERGEABLE", "CLEAN"),
            ("", _drift(), "MERGEABLE", "CLEAN"),
            ("conflicts_only", _drift(), "MERGEABLE", "DIRTY"),
            ("conflicts_only", _drift(), "MERGEABLE", "CONFLICTING"),
            ("conflicts_only", _drift(), "CONFLICTING", "CLEAN"),
            ("conflicts_only", _drift(), "UNKNOWN", "CLEAN"),
            ("conflicts_only", _drift(), "", "CLEAN"),
            ("conflicts_only", _drift("workflow_rebase_required"), "MERGEABLE", "CLEAN"),
            ("conflicts_only", _drift("workflow_rebase_required", has_overlap=True,
                                      overlapping_files=["a.py"]), "MERGEABLE", "CLEAN"),
            ("conflicts_only", _drift(ok=False), "MERGEABLE", "CLEAN"),
        ]
        for policy, drift, mergeable, state in cases:
            with self.subTest(policy=policy, drift=drift["policy"], mergeable=mergeable, state=state):
                out = self._eval(drift, policy, mergeable, state)
                self.assertEqual((out["policy"], out["rebase_required"]), (drift["policy"], drift["rebase_required"]))
                self.assertFalse(out["overlap_waived"])
                self.assertIsNone(out["waiver_reason"])
                expected = "conflicts_only" if policy == "conflicts_only" else "strict"
                self.assertEqual(out["overlap_rebase_policy"], expected)

    def test_generated_overlap_and_failed_attribute_lookup_are_never_waived(self):
        gen = {"generated_overlapping_files": ["dist/a.js"], "generated_attr_checked": True}
        cases = [
            _drift("generated_rebase_required", rebase_required=True, has_overlap=True,
                   overlapping_files=["dist/a.js"], generated_only_overlap=True, **gen),
            _drift(overlapping_files=["a.py", "dist/a.js"], non_generated_overlapping_files=["a.py"],
                   generated_only_overlap=False, **gen),
            _drift(generated_overlapping_files=[], generated_attr_checked=False),
            _drift(generated_attr_checked=None),
            _drift(generated_attr_checked="true"),
            _drift(generated_attr_checked=1),
        ]
        for drift in cases:
            with self.subTest(drift=drift):
                out = self._eval(drift)
                self.assertEqual((out["policy"], out["rebase_required"]), (drift["policy"], True))
                self.assertFalse(out["overlap_waived"])
                self.assertIsNone(out["waiver_reason"])

    def test_hand_authored_overlap_still_waives_with_or_without_attribute_fields(self):
        for drift in (_drift(), _drift(generated_overlapping_files=[], non_generated_overlapping_files=["CHANGELOG.md"],
                                       generated_only_overlap=False, generated_attr_checked=True)):
            with self.subTest(drift=drift):
                out = self._eval(drift)
                self.assertEqual((out["policy"], out["rebase_required"], out["overlap_waived"]),
                                 ("overlap_allowed", False, True))

    def test_non_rebase_policies_pass_through_and_none_is_none(self):
        self.assertIsNone(self._eval(None))
        for policy in ("clean", "disjoint", "lockfile_only", "unavailable"):
            with self.subTest(policy=policy):
                out = self._eval(_drift(policy))
                self.assertEqual((out["policy"], out["rebase_required"], out["overlap_waived"]), (policy, False, False))

    def test_resolve_gate_policy_fails_closed_to_strict(self):
        from factonio.config.config import save_settings
        from factonio.repos.pr_gate import _resolve_gate_overlap_policy

        with isolated_hermes_home() as home:
            self.assertEqual(_resolve_gate_overlap_policy(None), "strict")
            self.assertEqual(_resolve_gate_overlap_policy({"overlap_rebase_policy": "conflicts_only"}), "conflicts_only")
            for bad in (None, "", "loose", 3):
                with self.subTest(bad=bad):
                    self.assertEqual(_resolve_gate_overlap_policy({"overlap_rebase_policy": bad}), "strict")
            save_settings({"default_overlap_rebase_policy": "conflicts_only"})
            self.assertEqual(_resolve_gate_overlap_policy({"slug": "x"}), "conflicts_only")
            _write_root_config(home, CORRUPT_CONFIGS[1])
            self.assertEqual(_resolve_gate_overlap_policy({"slug": "x"}), "strict")


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestOverlapRebasePolicyGate(unittest.TestCase):
    """Real git drift plus a fake GitHub GraphQL node: waiver, fail-closed conflicts, other categories and exact-HEAD merge."""

    def _setup(self, home: Path, policy: Any = "conflicts_only", trunk: dict[str, str] | None = None) -> Repo:
        repo = Repo(home)
        repo.register()
        if policy is not None:
            _set_raw_policy(policy)
        repo.trunk(trunk or {"a.txt": "trunk\n"})
        _git(repo.local, "fetch", "-q", "origin")
        return repo

    def _gate(self, repo: Repo, **node_fields: Any) -> dict[str, Any]:
        from factonio.repos import inspect_pr_gate

        node = _pr_node(head_branch="feat/x", head_sha=repo.head, **node_fields)
        with mock.patch("factonio.repos._run_gh", Gh({12: node})):
            return inspect_pr_gate("acme/sample", 12)

    def test_conflicts_only_waives_mergeable_overlap(self):
        from factonio import trail
        from factonio.repos import inspect_stack_gate

        with isolated_hermes_home() as home, _git_env(), mock.patch.dict(os.environ, {"HERMES_TENANT": ""}):
            repo = self._setup(home)
            gate = self._gate(repo)
            self.assertTrue(gate["ready_to_merge"], gate["blockers"])
            self.assertIsNone(gate["blocker_category"])
            self.assertEqual(gate["overlap_rebase_policy"], "conflicts_only")
            drift = gate["trunk_drift"]
            self.assertEqual(
                (drift["policy"], drift["rebase_required"], drift["overlap_waived"], drift["has_overlap"]),
                ("overlap_allowed", False, True, True),
            )
            self.assertEqual(drift["overlapping_files"], ["a.txt"])
            self.assertTrue(drift["waiver_reason"])

            node = _pr_node(head_branch="feat/x", head_sha=repo.head)
            with mock.patch("factonio.repos._run_gh", Gh({12: node})):
                stack = inspect_stack_gate("acme/sample", [12])
            self.assertEqual(stack["prs"][0]["trunk_drift_policy"], "overlap_allowed")
            self.assertTrue(stack["prs"][0]["ready_to_merge"], stack)
            audit = trail.audit_trail_evidence()
            self.assertEqual(audit["counts"]["gate_loosening"], 0, audit["findings"])

    def test_strict_default_and_invalid_config_keep_conflicts(self):
        with isolated_hermes_home() as home, _git_env():
            repo = self._setup(home, policy=None)
            gate = self._gate(repo)
            self.assertEqual((gate["overlap_rebase_policy"], gate["blocker_category"]), ("strict", "conflicts"))
            self.assertEqual(gate["blockers"], ["Trunk drift requires rebase (overlap_rebase_required): a.txt"])
            self.assertFalse(gate["trunk_drift"]["overlap_waived"])
            for bad in (None, "", "loose", 7):
                with self.subTest(bad=bad):
                    _set_raw_policy(bad)
                    gate = self._gate(repo)
                    self.assertEqual((gate["overlap_rebase_policy"], gate["blocker_category"]), ("strict", "conflicts"))
                    self.assertFalse(gate["ready_to_merge"])
            from factonio.repos import update_repo

            update_repo("acme-sample", overlap_rebase_policy=None)
            _write_root_config(home, CORRUPT_CONFIGS[1])
            gate = self._gate(repo)
            self.assertEqual((gate["overlap_rebase_policy"], gate["blocker_category"]), ("strict", "conflicts"))

    def test_conflicts_only_still_blocks_conflicts_workflows_and_unknown(self):
        with isolated_hermes_home() as home, _git_env():
            repo = self._setup(home)
            cases = [
                ({"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}, "overlap_rebase_required"),
                ({"mergeable": "MERGEABLE", "mergeStateStatus": "DIRTY"}, "overlap_rebase_required"),
                ({"mergeable": "MERGEABLE", "mergeStateStatus": "CONFLICTING"}, "overlap_rebase_required"),
                ({"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}, "overlap_rebase_required"),
                ({"mergeable": "", "mergeStateStatus": "CLEAN"}, "overlap_rebase_required"),
                ({"mergeable": None, "mergeStateStatus": "CLEAN"}, "overlap_rebase_required"),
            ]
            for fields, policy in cases:
                with self.subTest(fields=fields):
                    gate = self._gate(repo, **fields)
                    self.assertEqual(gate["blocker_category"], "conflicts")
                    self.assertFalse(gate["ready_to_merge"])
                    drift = gate["trunk_drift"]
                    self.assertEqual((drift["policy"], drift["rebase_required"], drift["overlap_waived"]),
                                     (policy, True, False))

        with isolated_hermes_home() as home, _git_env():
            repo = self._setup(home, trunk={".github/workflows/ci.yml": "on: pull_request\n", "a.txt": "trunk\n"})
            gate = self._gate(repo)
            self.assertEqual(gate["trunk_drift"]["policy"], "workflow_rebase_required")
            self.assertEqual(gate["blocker_category"], "conflicts")
            self.assertFalse(gate["trunk_drift"]["overlap_waived"])

    def test_conflicts_only_blocks_generated_only_overlap_on_clean_mergeable_pr(self):
        with isolated_hermes_home() as home, _git_env():
            repo = self._setup(home, trunk={".gitattributes": "a.txt linguist-generated=true\n", "a.txt": "trunk\n"})
            gate = self._gate(repo)
            self.assertFalse(gate["ready_to_merge"])
            self.assertEqual(gate["blocker_category"], "conflicts")
            self.assertEqual(gate["blockers"], ["Trunk drift requires rebase (generated_rebase_required): a.txt"])
            drift = gate["trunk_drift"]
            self.assertEqual(
                (drift["policy"], drift["rebase_required"], drift["overlap_waived"], drift["generated_only_overlap"]),
                ("generated_rebase_required", True, False, True),
            )
            self.assertEqual(drift["generated_overlapping_files"], ["a.txt"])

    def test_waiver_keeps_other_categories(self):
        thread = {"isResolved": False, "isOutdated": False, "path": "a.txt", "line": 1,
                  "comments": {"nodes": [{"author": {"login": "rev"}, "body": "fix", "databaseId": 5, "url": "u"}]}}
        cases = [
            ({"threads": [thread]}, "review_threads"),
            ({"contexts": [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED",
                            "conclusion": "FAILURE"}], "rollup_state": "FAILURE"}, "ci_failed"),
            ({"contexts": [{"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS",
                            "conclusion": None}], "rollup_state": "PENDING"}, "ci_pending"),
            ({"isDraft": True}, "human_approval"),
            ({"reviewDecision": "CHANGES_REQUESTED"}, "human_approval"),
            ({"state": "CLOSED"}, "human_approval"),
        ]
        with isolated_hermes_home() as home, _git_env():
            repo = self._setup(home)
            for fields, category in cases:
                with self.subTest(category=category, fields=sorted(fields)):
                    gate = self._gate(repo, **fields)
                    self.assertFalse(gate["ready_to_merge"])
                    self.assertEqual(gate["blocker_category"], category)
                    self.assertEqual(gate["blocker_categories"]["conflicts"], [])

    def test_merge_pr_merges_waived_overlap_only_on_exact_head(self):
        from factonio.repos import merge_pr

        views = {12: {"state": "MERGED", "mergedAt": "2026-11-30T00:00:00Z", "baseRefName": "main"}}
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._setup(home)
            gh = Gh({12: _pr_node(head_branch="feat/x", head_sha=repo.head)}, views=views)
            with mock.patch("factonio.repos._run_gh", gh):
                stale = merge_pr("acme/sample", 12, expected_head_sha="f" * 40)
            self.assertFalse(stale["ok"])
            self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh.calls))
            with mock.patch("factonio.repos._run_gh", gh):
                merged = merge_pr("acme/sample", 12, expected_head_sha=repo.head)
            self.assertTrue(merged.get("merged"), merged)
            merge_call = next(c for c in gh.calls if c[:2] == ["pr", "merge"])
            self.assertEqual(merge_call[merge_call.index("--match-head-commit") + 1], repo.head)

            gh = Gh({12: _pr_node(head_branch="feat/x", head_sha=repo.head, mergeable="UNKNOWN")}, views=views)
            with mock.patch("factonio.repos._run_gh", gh):
                refused = merge_pr("acme/sample", 12, expected_head_sha=repo.head)
            self.assertFalse(refused["ok"])
            self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh.calls))

            _set_raw_policy("strict")
            gh = Gh({12: _pr_node(head_branch="feat/x", head_sha=repo.head)}, views=views)
            with mock.patch("factonio.repos._run_gh", gh):
                strict = merge_pr("acme/sample", 12, expected_head_sha=repo.head)
            self.assertFalse(strict["ok"])
            self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh.calls))

    def test_conflicts_only_retries_transient_unknown_mergeable_once(self):
        from factonio.repos import inspect_pr_gate
        from factonio.repos.pr_gate import GateQueryError

        with isolated_hermes_home() as home, _git_env():
            repo = self._setup(home)
            nodes = [
                _pr_node(head_branch="feat/x", head_sha=repo.head, mergeable="UNKNOWN", merge_state="UNKNOWN"),
                _pr_node(head_branch="feat/x", head_sha=repo.head, mergeable="MERGEABLE", merge_state="CLEAN"),
            ]
            sleeps: list[float] = []
            with mock.patch("factonio.repos._graphql_sleep", sleeps.append), \
                 mock.patch("factonio.repos.pr_gate.gate_graphql", side_effect=nodes):
                gate = inspect_pr_gate("acme/sample", 12, record_trail=False)
            self.assertEqual(len(sleeps), 1)
            self.assertTrue(gate["ready_to_merge"])
            self.assertEqual(gate["mergeable"], "MERGEABLE")
            self.assertTrue(gate["trunk_drift"]["overlap_waived"])

            # Retry error still fails closed to overlap_rebase_required.
            err_nodes: list[Any] = [
                _pr_node(head_branch="feat/x", head_sha=repo.head, mergeable="UNKNOWN", merge_state="UNKNOWN"),
                GateQueryError("transient error"),
            ]
            with mock.patch("factonio.repos._graphql_sleep", lambda _s: None), \
                 mock.patch("factonio.repos.pr_gate.gate_graphql", side_effect=err_nodes):
                failed = inspect_pr_gate("acme/sample", 12, record_trail=False)
            self.assertFalse(failed["ready_to_merge"])
            self.assertFalse(failed["trunk_drift"]["overlap_waived"])
            self.assertEqual(failed["trunk_drift"]["policy"], "overlap_rebase_required")


class TestOverlapRebasePolicyAdapters(unittest.TestCase):
    def test_cli_add_update_list_and_errors(self):
        with isolated_hermes_home() as home:
            run = _cli()
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            with mock.patch("factonio.repos.inspect_github_repo", return_value={
                "url": "https://github.com/acme/sample", "default_branch": "main",
                "has_required_checks": False, "required_checks": [],
            }), mock.patch("factonio.repos._run_gh"):
                code, _, _ = run("add", "acme/sample", "--path", str(local), "--no-clone",
                                 "--overlap-rebase-policy", "conflicts_only")
            self.assertEqual(code, 0)
            self.assertEqual(_store(home)["acme-sample"]["overlap_rebase_policy"], "conflicts_only")

            code, out, _ = run("list")
            self.assertEqual(code, 0)
            self.assertIn("overlap_rebase=conflicts_only", out)

            code, out, _ = run("update", "acme-sample", "--overlap-rebase-policy", "strict")
            self.assertEqual(code, 0)
            self.assertIn("Overlap rebase: strict", out)
            code, out, _ = run("edit", "acme-sample", "--overlap-rebase-policy", "inherit", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["updated_fields"], ["overlap_rebase_policy"])
            self.assertNotIn("overlap_rebase_policy", _store(home)["acme-sample"])
            code, out, _ = run("list")
            self.assertNotIn("overlap_rebase=", out)

            before = _store(home)
            for bad in ("default", "", "loose"):
                with self.subTest(bad=bad):
                    code, _, _ = run("update", "acme-sample", "--overlap-rebase-policy", bad)
                    self.assertEqual(code, 1)
            self.assertEqual(_store(home), before)

    def _assert_cli_rejects(self, run: Any, home: Path, argv: tuple[str, ...], as_json: str) -> None:
        before = _store(home)
        if as_json == "before":
            argv = ("--json", *argv)
        elif as_json == "after":
            argv = (*argv, "--json")
        with mock.patch("factonio.repos._run_gh") as gh, \
                mock.patch("factonio.repos.inspect_github_repo") as inspect:
            code, out, err = run(*argv)
        self.assertEqual(code, 1, (out, err))
        if as_json:
            payload = json.loads(out)
            self.assertIs(payload["ok"], False)
            self.assertIn("overlap_rebase_policy", payload["error"])
        else:
            self.assertEqual(out, "")
            self.assertIn("overlap_rebase_policy", err)
        gh.assert_not_called()
        inspect.assert_not_called()
        self.assertEqual(_store(home), before)

    def test_cli_invalid_policy_exits_1_without_writes_or_gh(self):
        with isolated_hermes_home() as home:
            _register(home, overlap_rebase_policy="conflicts_only")
            run = _cli()
            fresh = home / "dev" / "fresh"
            for bad in ("", "  ", "default", "loose", "bogus"):
                for as_json in ("", "before", "after"):
                    for argv in (
                        ("add", "acme/fresh", "--path", str(fresh), "--overlap-rebase-policy", bad),
                        ("update", "acme-sample", "--merge-policy", "ask", "--overlap-rebase-policy", bad),
                        ("edit", "acme-sample", "--overlap-rebase-policy", bad),
                    ):
                        with self.subTest(argv=argv, as_json=as_json):
                            self._assert_cli_rejects(run, home, argv, as_json)
            for as_json in ("", "before", "after"):
                for argv in (
                    ("add", "acme/fresh", "--path", str(fresh), "--overlap-rebase-policy", "inherit"),
                    ("add", "acme/sample", "--path", str(home / "dev" / "sample"), "--no-clone",
                     "--overlap-rebase-policy", "inherit"),
                ):
                    with self.subTest(argv=argv, as_json=as_json):
                        self._assert_cli_rejects(run, home, argv, as_json)
            self.assertFalse(fresh.exists())
            self.assertNotIn("acme-fresh", _store(home))
            self.assertEqual(_store(home)["acme-sample"]["overlap_rebase_policy"], "conflicts_only")

    def test_cli_pr_gate_prints_waiver(self):
        from factonio.entrypoints.commands import _print_pr_gate_signals

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_pr_gate_signals({"trunk_drift": _drift("overlap_allowed", rebase_required=False,
                                                          overlap_waived=True)})
            _print_pr_gate_signals({"trunk_drift": _drift(overlap_waived=False)})
        first, second = out.getvalue().splitlines()
        self.assertTrue(first.endswith(" overlap_waived=True"), first)
        self.assertIn("policy=overlap_allowed rebase_required=False", first)
        self.assertNotIn("overlap_waived", second)

    def test_agent_tools_refuse_owner_only_overlap_rebase_policy(self):
        tools = _tools()
        add, update = tools["factonio_add_repo"], tools["factonio_update_repo"]
        for tool in (add, update):
            self.assertNotIn("overlap_rebase_policy", tool["schema"]["parameters"]["properties"])
        with isolated_hermes_home() as home:
            _register(home)
            before = _store(home)
            for value in ("conflicts_only", "strict", "inherit", None, "loose"):
                with self.subTest(value=value), mock.patch("factonio.repos._run_gh") as gh, \
                        mock.patch("factonio.repos.inspect_github_repo") as inspect:
                    for handler, base in ((add["handler"], {"repo": "acme/sample", "clone": False}),
                                          (update["handler"], {"repo": "acme-sample"})):
                        res = json.loads(handler({**base, "overlap_rebase_policy": value}))
                        self.assertIn("Owner-only field(s) overlap_rebase_policy", res["error"])
                    gh.assert_not_called()
                    inspect.assert_not_called()
            self.assertEqual(_store(home), before)

    def test_dashboard_serializes_and_fails_closed(self):
        from fastapi import HTTPException

        from factonio.config.config import load_settings, save_settings
        from dashboard import plugin_api

        with isolated_hermes_home() as home:
            _register(home)
            repo = plugin_api._serialize_repo("acme-sample", _store(home)["acme-sample"], load_settings())
            self.assertEqual((repo["overlap_rebase_policy"], repo["effective_overlap_rebase_policy"]),
                             (None, "strict"))
            self.assertEqual(plugin_api._repo_defaults(load_settings())["overlap_rebase_policy"], "strict")

            plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "overlap_rebase_policy": "conflicts_only"}, profile=None)
            repo = plugin_api._serialize_repo("acme-sample", _store(home)["acme-sample"], load_settings())
            self.assertEqual((repo["overlap_rebase_policy"], repo["effective_overlap_rebase_policy"]),
                             ("conflicts_only", "conflicts_only"))
            before = _store(home)
            for bad in ("", "default", 3, "loose"):
                with self.subTest(bad=bad), self.assertRaises(HTTPException) as ctx:
                    plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "overlap_rebase_policy": bad}, profile=None)
                self.assertEqual(ctx.exception.status_code, 422)
            self.assertEqual(_store(home), before)

            for bad in (None, "", "loose", 5):
                with self.subTest(stored=bad):
                    _set_raw_policy(bad)
                    repo = plugin_api._serialize_repo("acme-sample", _store(home)["acme-sample"], load_settings())
                    self.assertIsNone(repo["effective_overlap_rebase_policy"])
                    self.assertNotEqual(repo["overlap_rebase_policy"], "conflicts_only")
            plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "overlap_rebase_policy": None}, profile=None)
            save_settings({"default_overlap_rebase_policy": "conflicts_only"})
            self.assertEqual(plugin_api._safe_overlap_rebase_policy(), "conflicts_only")
            save_settings({"default_overlap_rebase_policy": "loose"})
            self.assertIsNone(plugin_api._safe_overlap_rebase_policy())
            _write_root_config(home, "plugins: [\n")
            self.assertIsNone(plugin_api._safe_overlap_rebase_policy())
            self.assertIsNone(plugin_api._safe_overlap_rebase_policy({"slug": "acme-sample"}))


if __name__ == "__main__":
    unittest.main()
