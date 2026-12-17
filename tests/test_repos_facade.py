"""`repos/` subpackage facade: public re-exports, legacy names, and call-time patch seams."""

from __future__ import annotations

import ast
import dataclasses
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests._env import isolated_hermes_home

ROOT = Path(__file__).resolve().parent.parent
SUBMODULES = (
    "registry", "git_ops", "pr_gate", "publish_merge", "close_archive", "restack", "worktrees", "generated",
    "gate_refresh", "countersign", "publish_change", "publish_verify",
)
SEAMS = {
    "_run_gh", "_run_git", "_run_git_ro", "_graphql_sleep", "_require_clean_str",
    "inspect_github_repo", "audit_worktrees", "_dirty_inventory", "_guarded_cleanup", "_branch_housekeeping", "tempfile",
}
LEGACY_PRIVATE = {
    "_CLEARABLE_REPO_FIELDS", "_validate_publish_policy", "_PR_GATE_QUERY", "_GateQueryError",
    "_gate_graphql", "_parse_worktree_porcelain",
}
PUBLIC = {
    "RepoNotFoundError", "EDITABLE_REPO_FIELDS", "OWNER_ONLY_REPO_FIELDS", "AGENT_EDITABLE_REPO_FIELDS",
    "owner_only_fields_error", "WORKTREE_BUCKETS", "normalize_repo", "parse_status_z",
    "inspect_github_repo", "add_repo", "update_repo", "remove_repo", "inspect_pr_gate", "inspect_stack_gate",
    "compute_patch_id", "verify_patch_continuity", "assess_trunk_drift", "merge_pr", "publish_pr",
    "inspect_change_gate", "land_change",
    "seed_stacked_branch", "ensure_worktrees_excluded", "inspect_pr_patch_id", "restack_pr", "restack_stack", "audit_worktrees",
    "prune_safe_worktrees", "strip_regenerable_worktrees", "close_pr", "archive_workstream", "refresh_change_gate", "kick_gate_refresh_if_due",
    "COUNTERSIGN_OWNER_ONLY_ERROR", "CountersignConflictError", "CountersignForgeError", "CountersignOwnerOnlyError",
    "CountersignUnavailableError", "countersign_change", "countersign_specialists", "revoke_countersign",
    "SPECIALIST_POLICY_OWNER_ONLY_ERROR", "SpecialistPolicyConflictError", "SpecialistPolicyOwnerOnlyError",
    "SpecialistPolicyUnavailableError", "write_specialist_policy",
}
# Names the former ``repos.py`` imported from other factonio modules; still importable from the facade.
LEGACY_REEXPORTS = {
    "config.config": (
        "DESIGN_APPROVAL_POLICIES", "DESIGN_PROVIDERS", "MERGE_POLICIES", "PUBLISH_POLICIES", "RIGOR_LEVELS",
        "get_repo", "list_repos", "load_settings", "repos_store_lock", "resolve_publish_policy", "save_settings",
        "single_line",
    ),
    "foundation.git_cli": ("git_err", "run_gh", "run_git"),
    "metrics": ("capture_metrics_snapshot",),
    "foundation.store_kanban": ("open_kanban_ro", "resolve_kanban_db_path"),
    "foundation.validators": (
        "OWNER_REPO_RE", "require_clean_str", "validate_branch_field", "validate_default_branch",
        "validate_full_sha", "validate_git_ref_name", "validate_pr_number",
    ),
    "foundation.vocabulary": ("INACTIVE_CARD_STATUSES", "scrub_loosening_hints"),
}
LEGACY_STDLIB = (
    "Any", "Iterable", "Optional", "Path", "closing", "fnmatch", "json", "os", "re", "shutil", "sqlite3",
    "subprocess", "time",
)


def _proc(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


class TestFacadeSurface(unittest.TestCase):
    def test_monolith_is_gone_and_package_has_every_submodule(self):
        self.assertFalse((ROOT / "repos.py").exists())
        for name in ("__init__", *SUBMODULES):
            self.assertTrue((ROOT / "src/factonio/repos" / f"{name}.py").is_file(), name)

    def test_public_names_are_exported_and_shared_with_their_owner(self):
        from factonio import repos

        reexports = {name for names in LEGACY_REEXPORTS.values() for name in names}
        self.assertEqual(set(repos.__all__), PUBLIC | reexports)
        for name in PUBLIC:
            obj = getattr(repos, name)
            owners = [m for m in SUBMODULES if getattr(getattr(repos, m), name, None) is obj]
            if name not in {"normalize_repo", "parse_status_z", "WORKTREE_BUCKETS"}:
                self.assertTrue(owners, f"{name} is not the submodule object")

    def test_every_public_name_of_the_former_repos_py_is_importable(self):
        from factonio import repos
        from factonio.repos import (  # noqa: F401 - the import itself is the regression check
            MERGE_POLICIES,
            capture_metrics_snapshot,
            get_repo,
            list_repos,
            load_settings,
            open_kanban_ro,
            resolve_kanban_db_path,
            resolve_publish_policy,
            run_gh,
            run_git,
            save_settings,
            validate_full_sha,
        )

        for module_name, names in LEGACY_REEXPORTS.items():
            source = __import__(f"factonio.{module_name}", fromlist=["_"])
            for name in names:
                self.assertIs(getattr(repos, name), getattr(source, name), name)
        for name in LEGACY_STDLIB:
            self.assertTrue(hasattr(repos, name), name)
        namespace: dict = {}
        exec("from factonio.repos import *", namespace)
        self.assertIn("get_repo", namespace)
        self.assertIn("MERGE_POLICIES", namespace)

    def test_legacy_private_names_and_seams_stay_importable(self):
        from factonio import repos

        for name in LEGACY_PRIVATE | SEAMS:
            self.assertTrue(hasattr(repos, name), name)
        self.assertTrue(issubclass(repos._GateQueryError, RuntimeError))
        self.assertIs(repos._GateQueryError, repos.pr_gate.GateQueryError)
        self.assertIn("default_rigor", repos._CLEARABLE_REPO_FIELDS)

    def test_submodules_reach_seams_only_through_the_facade(self):
        """A bare seam name in a submodule would bind at import time and escape `mock.patch`."""
        from factonio import repos

        for mod in SUBMODULES:
            tree = ast.parse((ROOT / "src/factonio/repos" / f"{mod}.py").read_text(encoding="utf-8"))
            bare = sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in SEAMS})
            self.assertEqual(bare, [], mod)
            via = {
                n.attr for n in ast.walk(tree)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "_facade"
            }
            self.assertLessEqual(via, SEAMS, mod)
            for attr in via:
                self.assertTrue(hasattr(repos, attr), f"{mod} uses missing seam {attr}")


class TestSeamsReachEverySubmodule(unittest.TestCase):
    def test_run_git_patch_reaches_git_ops(self):
        from factonio import repos

        calls: list[list[str]] = []

        def fake(args, **_kw):
            calls.append(list(args))
            return _proc("" if args[0] == "show" else "pid commit\n")

        with mock.patch("factonio.repos._run_git", side_effect=fake):
            self.assertIsNone(repos.compute_patch_id("/nonexistent", "abc123"))
        self.assertEqual(calls, [["show", "--format=", "--patch", "abc123", "--"]])

    def test_run_gh_patch_reaches_registry_and_pr_gate(self):
        from factonio import repos

        with mock.patch("factonio.repos._run_gh", return_value=_proc(returncode=1)) as gh:
            info = repos.inspect_github_repo("o/r")
            with self.assertRaises(repos._GateQueryError):
                repos._gate_graphql("o/r", 1, max_attempts=1)
        self.assertEqual(info["default_branch"], "main")
        self.assertEqual(gh.call_count, 4)

    def test_graphql_sleep_patch_drives_capped_backoff(self):
        from factonio import repos

        transient = _proc(returncode=1)
        transient.stderr = "HTTP 502 bad gateway"
        with mock.patch("factonio.repos._run_gh", return_value=transient), \
                mock.patch("factonio.repos._graphql_sleep") as sleep:
            with self.assertRaises(repos._GateQueryError):
                repos._gate_graphql("o/r", 7)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.25, 0.5])

    def test_inspect_github_repo_patch_reaches_add_repo(self):
        from factonio import repos

        with isolated_hermes_home():
            with mock.patch("factonio.repos.inspect_github_repo", side_effect=RuntimeError("seam")):
                with self.assertRaisesRegex(RuntimeError, "seam"):
                    repos.add_repo("acme/sample", local_path="/nonexistent/acme-sample", clone=False)


class _CountingTempfile:
    """Stand-in for the `tempfile` module that counts and delegates to the real one."""

    def __init__(self) -> None:
        import tempfile as real

        self._real = real
        self.calls: list[str] = []

    def mkstemp(self, *a, **k):
        self.calls.append("mkstemp")
        return self._real.mkstemp(*a, **k)

    def mkdtemp(self, *a, **k):
        self.calls.append("mkdtemp")
        return self._real.mkdtemp(*a, **k)


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestTempfileSeam(unittest.TestCase):
    """Replacing the whole `factonio.repos.tempfile` module must reach every submodule caller."""

    def test_replaced_tempfile_module_reaches_publish_pr(self):
        from factonio import repos
        from tests._repo_fixtures import PublishFixture, PublishGh, _git_env

        with isolated_hermes_home() as home, _git_env():
            fx = PublishFixture(home)
            fake = _CountingTempfile()
            with mock.patch.object(repos, "tempfile", fake), mock.patch("factonio.repos._run_gh", PublishGh(head=fx.sha)):
                res = repos.publish_pr("acme/sample", "feat/x", expected_head_sha=fx.sha, title="Add x", body="b\n")
        self.assertTrue(res["ok"], res)
        self.assertEqual(fake.calls, ["mkstemp"])

    def test_replaced_tempfile_module_reaches_restack_pr(self):
        from factonio import repos
        from tests.test_stacked_prs import StackFixture, _child_gh, _git_env, _register

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            fx.squash_merge_parent()
            fake = _CountingTempfile()
            with mock.patch.object(repos, "tempfile", fake), mock.patch("factonio.repos._run_gh", _child_gh(fx)):
                res = repos.restack_pr("acme/sample", 7, parent_pr=5)
        self.assertTrue(res["ok"], res)
        self.assertEqual(fake.calls, ["mkdtemp"])


class TestValueModels(unittest.TestCase):
    def test_graphql_retry_policy_is_frozen_and_capped(self):
        from factonio.repos.pr_gate import GRAPHQL_RETRY

        self.assertEqual(GRAPHQL_RETRY.max_attempts, 3)
        delays = [GRAPHQL_RETRY.delay(n) for n in (0, 1, 2, 3, 4, 5, 10)]
        self.assertEqual(delays, [0.25, 0.25, 0.5, 1.0, 2.0, 4.0, 4.0])
        with self.assertRaises(dataclasses.FrozenInstanceError):
            GRAPHQL_RETRY.max_attempts = 9

    def test_stack_blocker_categories_keep_priority_order(self):
        # same-module tables under test
        from factonio.repos.pr_gate import _STACK_BLOCKER_CATEGORIES, BLOCKER_CATEGORIES

        self.assertEqual(
            [(c.key, c.priority, c.next_action) for c in _STACK_BLOCKER_CATEGORIES],
            [
                ("conflicts", 1, "resolve_conflicts_or_rebase"),
                ("review_threads", 2, "triage_review_threads"),
                ("ci_failed", 3, "fix_or_rerun_failed_ci"),
                ("human_approval", 4, "human_gate"),
                ("ci_pending", 5, "wait_for_pending_checks"),
            ],
        )
        self.assertEqual(BLOCKER_CATEGORIES, tuple(c.key for c in _STACK_BLOCKER_CATEGORIES))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            _STACK_BLOCKER_CATEGORIES[0].priority = 9


if __name__ == "__main__":
    unittest.main()
