"""Clean-room real-git tests for stacked PRs: base_branch landing, true-base gate/merge, restack continuity."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import _commit, _git, _git_env, _proc, _trail_rows

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


_LINES = "".join(f"line {i}\n" for i in range(1, 11))


def _edit_line(text: str, n: int, new: str) -> str:
    lines = text.splitlines(keepends=True)
    lines[n - 1] = new + "\n"
    return "".join(lines)


class StackFixture:
    """Bare origin + upstream `seed` clone (simulates GitHub) + registered operator clone `local`.

    origin/main: init; feat/parent: 2 commits on main; feat/child: 1 commit on feat/parent.
    """

    def __init__(self, home: Path) -> None:
        self.home = home
        self.origin = home / "origin.git"
        _git(home, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.seed = home / "seed"
        _git(home, "clone", "-q", str(self.origin), str(self.seed))
        _git(self.seed, "symbolic-ref", "HEAD", "refs/heads/main")
        self.init_sha = _commit(self.seed, {"a.txt": _LINES, "README": "hello\n"}, "init")
        _git(self.seed, "push", "-q", "origin", "main")
        _git(self.seed, "checkout", "-q", "-b", "feat/parent")
        _commit(self.seed, {"p.txt": "p1\n"}, "parent 1")
        self.parent_tip = _commit(self.seed, {"p.txt": "p1\np2\n"}, "parent 2")
        _git(self.seed, "push", "-q", "origin", "feat/parent")
        _git(self.seed, "checkout", "-q", "-b", "feat/child")
        self.child_sha = _commit(self.seed, {"a.txt": _edit_line(_LINES, 5, "child line 5")}, "child")
        _git(self.seed, "push", "-q", "origin", "feat/child")
        _git(self.seed, "checkout", "-q", "main")
        self.local = home / "dev" / "sample"
        self.local.parent.mkdir(parents=True, exist_ok=True)
        _git(home, "clone", "-q", str(self.origin), str(self.local))

    def add_child(self, branch: str, files: dict[str, str]) -> str:
        _git(self.seed, "checkout", "-q", "-B", branch, self.parent_tip)
        sha = _commit(self.seed, files, branch)
        _git(self.seed, "push", "-q", "origin", branch)
        _git(self.seed, "checkout", "-q", "main")
        return sha

    def squash_merge_parent(self, *, main_edit: Optional[tuple[int, str]] = None) -> str:
        """Squash-merge feat/parent into main, add a later main commit, and delete feat/parent."""
        _git(self.seed, "checkout", "-q", "main")
        _git(self.seed, "merge", "-q", "--squash", "feat/parent")
        _git(self.seed, "commit", "-q", "-m", "Parent (#5)")
        if main_edit is not None:
            text = (self.seed / "a.txt").read_text(encoding="utf-8")
            _commit(self.seed, {"a.txt": _edit_line(text, *main_edit)}, "main edit")
        else:
            _commit(self.seed, {"u.txt": "unrelated\n"}, "unrelated")
        _git(self.seed, "push", "-q", "origin", "main")
        _git(self.seed, "push", "-q", "origin", "--delete", "feat/parent")
        _git(self.seed, "branch", "-q", "-D", "feat/parent")
        return _git(self.seed, "rev-parse", "main")

    def origin_ref(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}")


def _pr_node(number: int, head_branch: str, head_sha: str, base_branch: str, state: str = "OPEN") -> dict:
    return {
        "number": number,
        "url": f"https://github.com/acme/sample/pull/{number}",
        "title": f"PR {number}",
        "state": state,
        "isDraft": False,
        "headRefName": head_branch,
        "headRefOid": head_sha,
        "baseRefName": base_branch,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
        "commits": {"nodes": [{"commit": {"oid": head_sha, "statusCheckRollup": {
            "state": "SUCCESS",
            "contexts": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
                {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ]},
        }}}]},
    }


class StackGh:
    """Fake `gh` serving GraphQL gates per PR number, parent `pr view`, `pr edit`, `pr list`, and merge."""

    def __init__(self, prs: dict[int, dict], *, default_branch: Optional[str] = "main",
                 views: Optional[dict[int, dict]] = None, children: Optional[list[dict]] = None,
                 edit_rc: int = 0) -> None:
        self.prs = prs
        self.default_branch = default_branch
        self.views = views or {}
        self.children = children or []
        self.edit_rc = edit_rc
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:2] == ["api", "graphql"]:
            number = next(int(a.split("=", 1)[1]) for a in args if a.startswith("number="))
            repo: dict[str, Any] = {"pullRequest": self.prs[number]}
            if self.default_branch:
                repo["defaultBranchRef"] = {"name": self.default_branch}
            return _proc(json.dumps({"data": {"repository": repo}}))
        if args[:2] == ["pr", "view"]:
            return _proc(json.dumps(self.views[int(args[2])]))
        if args[:2] == ["pr", "edit"]:
            return _proc("", rc=self.edit_rc, stderr="edit failed" if self.edit_rc else "")
        if args[:2] == ["pr", "list"]:
            return _proc(json.dumps(self.children))
        if args[:2] == ["pr", "merge"]:
            return _proc("")
        raise AssertionError(f"unexpected gh call {args}")

    def edits(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["pr", "edit"]]


def _register(local: Path) -> None:
    from factonio.repos import add_repo

    add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False, publish_policy="auto")


def _register_ask(local: Path) -> None:
    from factonio.repos import add_repo

    add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False, publish_policy="ask")


def _side_effects(repo: Path) -> tuple[int, str, int]:
    """``(card count, local refs/heads/*, spawn_build trail rows)`` for zero-side-effect assertions."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        cards = len(kb.list_tasks(conn))
    return cards, _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/"), len(_trail_rows("spawn_build"))


def _worktree_count(repo: Path) -> int:
    return sum(1 for line in _git(repo, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree "))


def _checkout_state(repo: Path) -> tuple[str, str, str]:
    return (
        _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "status", "--porcelain"),
    )


def _restack_dirs() -> set[str]:
    return {p.name for p in Path(tempfile.gettempdir()).glob("factonio-restack-*")}


def _isolate_tempdir(test: unittest.TestCase) -> None:
    """Point `tempfile` and `TMPDIR` at a private per-test dir so `_restack_dirs()` never sees parallel workers' dirs."""
    private = tempfile.TemporaryDirectory(prefix="factonio-test-tmp-")
    test.addCleanup(private.cleanup)
    for patcher in (mock.patch.object(tempfile, "tempdir", private.name),
                    mock.patch.dict(os.environ, {"TMPDIR": private.name})):
        patcher.start()
        test.addCleanup(patcher.stop)


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestSeedAndStackedSpawn(unittest.TestCase):
    def test_seed_stacked_branch_resolution_and_failures(self):
        from factonio.repos import seed_stacked_branch

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            before = _checkout_state(fx.local)

            remote_only = seed_stacked_branch(fx.local, "feat/parent", "sample/stack-a")
            self.assertEqual(
                (remote_only["ok"], remote_only["seeded"], remote_only["base_ref"], remote_only["base_commit"]),
                (True, True, "refs/remotes/origin/feat/parent", fx.parent_tip),
            )
            self.assertEqual(_git(fx.local, "rev-parse", "refs/heads/sample/stack-a"), fx.parent_tip)

            _git(fx.local, "branch", "-q", "feat/parent", fx.init_sha)
            local_first = seed_stacked_branch(fx.local, "feat/parent", "sample/stack-b")
            self.assertEqual((local_first["base_ref"], local_first["base_commit"]), ("refs/heads/feat/parent", fx.init_sha))

            again = seed_stacked_branch(fx.local, "feat/parent", "sample/stack-a")
            self.assertEqual((again["ok"], again["seeded"], again.get("already_exists")), (True, False, True))

            missing = seed_stacked_branch(fx.local, "feat/nope", "sample/stack-c")
            self.assertEqual((missing["ok"], missing["seeded"]), (False, False))
            self.assertIn("not found", missing["reason"])
            self.assertFalse(_git(fx.local, "branch", "--list", "sample/stack-c"))

            not_repo = home / "plain"
            not_repo.mkdir()
            self.assertEqual(seed_stacked_branch(not_repo, "main", "x/y")["ok"], False)
            fake_git = home / "fake"
            (fake_git / ".git").mkdir(parents=True)
            self.assertEqual(seed_stacked_branch(fake_git, "main", "x/y")["seeded"], False)
            with self.assertRaises(ValueError):
                seed_stacked_branch(fx.local, "-evil", "x/y")

            self.assertEqual(_checkout_state(fx.local), before)

    def test_stacked_spawn_seeds_branch_and_unstacked_is_unchanged(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)

            plain = spawn_build_card("acme/sample", "acme-sample-t1", "Unit A", "Do A")
            self.assertEqual(
                (plain["base_branch"], plain["is_stacked"], plain["stack_parent_pr"], plain["branch_seeded"]),
                ("main", False, None, False),
            )

            stacked = spawn_build_card(
                "acme/sample", "acme-sample-t1", "Unit B", "Do B", base_branch="feat/parent", stack_parent_pr=5,
            )
            self.assertEqual(
                (stacked["base_branch"], stacked["is_stacked"], stacked["stack_parent_pr"], stacked["branch_seeded"]),
                ("feat/parent", True, 5, True),
            )
            branch = stacked["branch_name"]
            self.assertRegex(branch, r"^[a-z0-9-]+/stack-[0-9a-f]{8}$")
            self.assertEqual(_git(fx.local, "rev-parse", f"refs/heads/{branch}"), fx.parent_tip)
            self.assertEqual(_git(fx.local, "rev-parse", "--abbrev-ref", "HEAD"), "main")

            with connect_closing() as conn:
                plain_task = kb.get_task(conn, plain["task_id"])
                stacked_task = kb.get_task(conn, stacked["task_id"])
            assert plain_task and stacked_task and plain_task.body and stacked_task.body
            self.assertNotIn("Target base branch", plain_task.body)
            self.assertNotIn("Stacked Change", plain_task.body)
            self.assertIn("## Unit\nDo A\n\n## Change Publication (forge: `github`)", plain_task.body)
            self.assertIn("gh pr create --repo acme/sample --base main --head", plain_task.body)
            self.assertEqual(stacked_task.branch_name, branch)
            self.assertIn("- Target base branch: `feat/parent`", stacked_task.body)
            self.assertIn("- Stack parent Change: `acme/sample#5`", stacked_task.body)
            self.assertIn("gh pr create --base feat/parent", stacked_task.body)
            self.assertIn("origin/feat/parent...HEAD", stacked_task.body)

            rows = {r["card_id"]: r for r in _trail_rows("spawn_build")}
            ev = rows[stacked["task_id"]]["evidence"]
            self.assertEqual(
                (ev["base_branch"], ev["is_stacked"], ev["stack_parent_pr"], ev["branch_seeded"]),
                ("feat/parent", True, 5, True),
            )
            self.assertEqual(rows[plain["task_id"]]["evidence"]["is_stacked"], False)
            self.assertEqual((plain["seed_branch"], stacked["seed_branch"], ev["seed_branch"]), (None, None, None))
            self.assertNotIn("Retry Continuation", plain_task.body + stacked_task.body)
            self.assertNotIn("Seed branch", plain_task.body + stacked_task.body)

    def test_branch_plan_keeps_stacking_and_only_changes_the_seed_source(self):
        from factonio.orchestrator.build import branch_plan

        def plan(target: str, parent: Optional[int] = None, seed: Optional[str] = None):
            return branch_plan(target_base=target, default_branch="main", stack_parent_pr=parent, seed_branch=seed)

        self.assertEqual(plan("main"), (False, None))
        self.assertEqual(plan("main", 5), (True, None))
        self.assertEqual(plan("feat/p"), (True, "feat/p"))
        self.assertEqual(plan("main", seed="feat/a"), (False, "feat/a"))
        self.assertEqual(plan("feat/p", 5, "feat/a"), (True, "feat/a"))
        for target in ("main", "feat/p"):
            with self.assertRaisesRegex(ValueError, "seed_branch must differ"):
                plan(target, seed=target)

    def test_seeded_plain_retry_continues_previous_attempt_without_stacking(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register_ask(fx.local)
            before = _checkout_state(fx.local)
            res = spawn_build_card("acme/sample", "acme-sample-t1", "Unit A retry", "Fix A", seed_branch="feat/child")
            self.assertEqual(
                (res["base_branch"], res["is_stacked"], res["stack_parent_pr"], res["branch_seeded"], res["seed_branch"]),
                ("main", False, None, True, "feat/child"),
            )
            branch = res["branch_name"]
            self.assertRegex(branch, r"^[a-z0-9-]+/retry-[0-9a-f]{8}$")
            self.assertEqual(_git(fx.local, "rev-parse", f"refs/heads/{branch}"), fx.child_sha)
            self.assertEqual(_checkout_state(fx.local), before)
            with connect_closing() as conn:
                task = kb.get_task(conn, res["task_id"])
            assert task and task.body
            self.assertEqual(task.branch_name, branch)
            self.assertIn("- Seed branch: `feat/child`\n", task.body)
            self.assertNotIn("Target base branch", task.body)
            self.assertNotIn("## Stacked Change", task.body)
            retry_at = task.body.index("## Retry Continuation")
            self.assertLess(task.body.index("## Unit\nFix A"), retry_at)
            self.assertLess(retry_at, task.body.index("## Local-Only Delivery"))
            self.assertIn("full Change against `main`, never only the Retry delta", task.body)
            self.assertIn("proves red against `origin/main` (`prove-red`)", task.body)
            self.assertIn("`base_branch` (`main`)", task.body)
            ev = {r["card_id"]: r for r in _trail_rows("spawn_build")}[res["task_id"]]["evidence"]
            self.assertEqual((ev["seed_branch"], ev["is_stacked"], ev["base_branch"], ev["branch_name"]),
                             ("feat/child", False, "main", branch))

    def test_seeded_stacked_retry_seeds_from_seed_branch_not_parent_tip(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register_ask(fx.local)
            res = spawn_build_card("acme/sample", "acme-sample-t1", "Unit B retry", "Fix B", base_branch="feat/parent",
                                   stack_parent_pr=5, seed_branch="feat/child")
            self.assertEqual((res["base_branch"], res["is_stacked"], res["branch_seeded"], res["seed_branch"]),
                             ("feat/parent", True, True, "feat/child"))
            self.assertRegex(res["branch_name"], r"/retry-[0-9a-f]{8}$")
            self.assertEqual(_git(fx.local, "rev-parse", f"refs/heads/{res['branch_name']}"), fx.child_sha)
            with connect_closing() as conn:
                task = kb.get_task(conn, res["task_id"])
            assert task and task.body
            self.assertIn("- Target base branch: `feat/parent`", task.body)
            self.assertLess(task.body.index("## Stacked Change"), task.body.index("## Retry Continuation"))
            self.assertLess(task.body.index("## Retry Continuation"), task.body.index("## Local-Only Delivery"))
            self.assertIn("full Change against `feat/parent`", task.body)
            self.assertIn("proves red against `origin/feat/parent` (`prove-red`)", task.body)
            self.assertIn("`base_branch` (`feat/parent`)", task.body)

    def test_seeded_retry_on_local_forge_proves_red_against_the_local_base(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import spawn_build_card
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            add_repo("local/sample", local_path=str(fx.local))
            res = spawn_build_card("local/sample", "local-sample-t1", "Unit A retry", "Fix A", seed_branch="feat/child")
            self.assertEqual(_git(fx.local, "rev-parse", f"refs/heads/{res['branch_name']}"), fx.child_sha)
            with connect_closing() as conn:
                task = kb.get_task(conn, res["task_id"])
            assert task and task.body
            self.assertIn("proves red against `main` (`prove-red`)", task.body)
            self.assertNotIn("origin/main", task.body.split("## Retry Continuation", 1)[1].split("\n## ", 1)[0])

    def test_seeded_retry_resolves_tilde_repo_path_and_fails_closed_on_missing_checkout(self):
        from factonio.orchestrator import spawn_build_card
        from tests._repo_fixtures import _set_repo_field

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register_ask(fx.local)
            # isolated_hermes_home sets HOME to the parent of the yielded `.hermes` dir.
            _set_repo_field("acme-sample", path="~/" + fx.local.relative_to(home.parent).as_posix())
            res = spawn_build_card("acme/sample", "acme-sample-t1", "Unit A retry", "Fix A", seed_branch="feat/child")
            self.assertEqual((res["ok"], res["branch_seeded"]), (True, True))
            self.assertEqual(_git(fx.local, "rev-parse", f"refs/heads/{res['branch_name']}"), fx.child_sha)

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register_ask(home / "dev" / "missing")
            before = _side_effects(fx.local)
            with self.assertRaisesRegex(ValueError, "could not seed a Retry branch: not a git repository"):
                spawn_build_card("acme/sample", "acme-sample-t1", "Unit", "Body", seed_branch="feat/child")
            self.assertEqual(_side_effects(fx.local), before)

    def test_seed_branch_fails_closed_without_any_side_effect(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register_ask(fx.local)
            before = _side_effects(fx.local)
            cases: list[tuple[dict[str, Any], str]] = [
                ({"seed_branch": bad}, "seed_branch") for bad in ("", "-evil", "a..b", "x:y", "a b", 7, "a`b")
            ] + [
                # Revision expressions resolve past the target-base guard or drop the previous tip.
                ({"seed_branch": rev}, "seed_branch .* is not a valid branch name")
                for rev in ("main^0", "feat/child~1", "main@{0}", "feat/child^{commit}", "HEAD", "@")
            ] + [
                ({"seed_branch": "feat/parent^0", "base_branch": "feat/parent"}, "not a valid branch name"),
                ({"seed_branch": "holdout/payment-decline.md"}, "must not reference an Information Barrier"),
                ({"seed_branch": "feat/HOLDOUT-x"}, "must not reference an Information Barrier"),
            ] + [
                ({"seed_branch": "main"}, "must differ"),
                ({"seed_branch": "feat/parent", "base_branch": "feat/parent"}, "must differ"),
                ({"seed_branch": "feat/nope"}, "not found"),
                ({"seed_branch": "feat/nope", "base_branch": "feat/parent", "stack_parent_pr": 5}, "not found"),
            ]
            for kwargs, message in cases:
                with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, message):
                    spawn_build_card("acme/sample", "acme-sample-t1", "Unit", "Body", **kwargs)
            self.assertEqual(_side_effects(fx.local), before)

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            before = _side_effects(fx.local)
            with self.assertRaisesRegex(ValueError, "publish_policy 'ask'"):
                spawn_build_card("acme/sample", "acme-sample-t1", "Unit", "Body", seed_branch="feat/child")
            self.assertEqual(_side_effects(fx.local), before)

    def test_spawn_excludes_managed_worktrees_before_creating_the_card_and_replay_skips_it(self):
        from factonio import repos
        from factonio.foundation import store_kanban
        from factonio.orchestrator import build, spawn_build_card

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            exclude = fx.local / ".git" / "info" / "exclude"
            order: list[str] = []
            real_ensure, real_create = repos.ensure_worktrees_excluded, store_kanban.create_workstream_task

            def ensure(path: str) -> dict[str, Any]:
                order.append(f"ensure:{path}")
                return real_ensure(path)

            def create(*args: Any, **kw: Any) -> str:
                order.append("create")
                return real_create(*args, **kw)

            with mock.patch("factonio.repos.ensure_worktrees_excluded", ensure), \
                    mock.patch.object(build, "create_workstream_task", create):
                first = spawn_build_card("acme/sample", "acme-sample-t1", "Unit A", "Do A", idempotency_key="k-a")
                replay = spawn_build_card("acme/sample", "acme-sample-t1", "Unit A", "Do A", idempotency_key="k-a")
            self.assertEqual(order[:2], [f"ensure:{fx.local}", "create"])
            self.assertEqual(order.count(f"ensure:{fx.local}"), 1)
            self.assertEqual((first["worktrees_excluded"], replay["task_id"], replay["worktrees_excluded"]),
                             (True, first["task_id"], False))
            self.assertTrue(exclude.read_text(encoding="utf-8").endswith("/.worktrees/\n"))
            self.assertFalse((fx.local / ".gitignore").exists())
            rows = [r for r in _trail_rows("spawn_build") if r["card_id"] == first["task_id"]]
            self.assertEqual(sorted(r["evidence"]["worktrees_excluded"] for r in rows), [False, True])
            again = spawn_build_card("acme/sample", "acme-sample-t1", "Unit B", "Do B")
            self.assertEqual(again["worktrees_excluded"], True)
            self.assertEqual(exclude.read_text(encoding="utf-8").count("/.worktrees/"), 1)

    def test_stacked_spawn_without_resolvable_base_does_not_pin_branch(self):
        from factonio.orchestrator import spawn_build_card
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local = home / "dev" / "fake"
            (local / ".git").mkdir(parents=True)
            add_repo("acme/fake", local_path=str(local), clone=False, inspect_remote=False)
            res = spawn_build_card("acme/fake", "acme-fake-t", "Unit", "Body", base_branch="feat/x")
            self.assertEqual((res["is_stacked"], res["branch_seeded"], res["branch_name"], res["worktrees_excluded"]),
                             (True, False, None, False))
            self.assertFalse((local / ".git" / "info").exists())
            for bad in ({"stack_parent_pr": 0}, {"stack_parent_pr": True}, {"base_branch": "a..b"}):
                with self.assertRaises(ValueError):
                    spawn_build_card("acme/fake", "acme-fake-t", "Unit", "Body", **bad)


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestTrueBaseGateMergeAndPatchId(unittest.TestCase):
    def test_gate_reports_true_base_default_branch_and_is_stacked(self):
        from factonio.repos import inspect_pr_gate

        with isolated_hermes_home(stores=True):
            gh = StackGh({7: _pr_node(7, "feat/child", "c" * 40, "feat/parent")})
            with mock.patch("factonio.repos._run_gh", gh):
                gate = inspect_pr_gate("acme/sample", 7)
            self.assertEqual((gate["base_branch"], gate["default_branch"], gate["is_stacked"]), ("feat/parent", "main", True))
            self.assertIn("defaultBranchRef", next(a for a in gh.calls[0] if a.startswith("query=")))
            self.assertTrue(gate["ready_to_merge"])

            legacy = StackGh({7: _pr_node(7, "feat/x", "c" * 40, "main")}, default_branch=None)
            with mock.patch("factonio.repos._run_gh", legacy):
                gate = inspect_pr_gate("acme/sample", 7)
            self.assertEqual((gate["default_branch"], gate["is_stacked"]), ("main", False))

    def test_merge_stacked_pr_syncs_true_base_and_honors_delete_branch(self):
        from factonio.repos import merge_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            # Upstream merges the child into feat/parent.
            _git(fx.seed, "checkout", "-q", "-B", "feat/parent", "origin/feat/parent")
            _git(fx.seed, "merge", "-q", "--ff-only", "origin/feat/child")
            _git(fx.seed, "push", "-q", "origin", "feat/parent")
            _git(fx.seed, "checkout", "-q", "main")
            gh = StackGh(
                {7: _pr_node(7, "feat/child", fx.child_sha, "feat/parent")},
                views={7: {"state": "MERGED", "mergedAt": "2026-11-25T00:00:00Z", "baseRefName": "feat/parent"}},
            )
            with mock.patch("factonio.repos._run_gh", gh):
                res = merge_pr(
                    "acme/sample", 7, expected_head_sha=fx.child_sha, delete_branch=False, allow_stacked_merge=True,
                )
            self.assertTrue(res["merged"], res)
            self.assertEqual((res["base_branch"], res["is_stacked"], res["delete_branch"]), ("feat/parent", True, False))
            merge_call = next(c for c in gh.calls if c[:2] == ["pr", "merge"])
            self.assertNotIn("--delete-branch", merge_call)
            self.assertTrue(res["local_synced"], res["local_sync_note"])
            self.assertIn("feat/parent", res["local_sync_note"])
            self.assertEqual(_git(fx.local, "rev-parse", "refs/heads/feat/parent"), fx.child_sha)
            self.assertEqual(_git(fx.local, "rev-parse", "--abbrev-ref", "HEAD"), "main")

            with mock.patch("factonio.repos._run_gh", gh):
                default = merge_pr("acme/sample", 7, allow_stacked_merge=True)
            self.assertIn("--delete-branch", [c for c in gh.calls if c[:2] == ["pr", "merge"]][-1])
            self.assertTrue(default["delete_branch"])

    def test_merge_refuses_stacked_pr_by_default(self):
        from factonio.repos import merge_pr

        with isolated_hermes_home(stores=True):
            gh = StackGh(
                {7: _pr_node(7, "feat/child", "c" * 40, "feat/parent")},
                views={7: {"state": "MERGED", "mergedAt": "2026-11-25T00:00:00Z", "baseRefName": "feat/parent"}},
            )
            with mock.patch("factonio.repos._run_gh", gh):
                res = merge_pr("acme/sample", 7, expected_head_sha="c" * 40)
            self.assertFalse(res["ok"])
            self.assertFalse(res["merged"])
            self.assertFalse(res["queued"])
            self.assertIn("stacked", res["error"])
            self.assertIn("allow_stacked_merge", res["error"])
            self.assertTrue(res["gate"]["is_stacked"])
            self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh.calls))

            # Explicit override merges into the parent branch; unstacked PRs never need it.
            with mock.patch("factonio.repos._run_gh", gh):
                forced = merge_pr("acme/sample", 7, expected_head_sha="c" * 40, allow_stacked_merge=True)
            self.assertTrue(forced["merged"], forced)
            plain = StackGh(
                {8: _pr_node(8, "feat/x", "d" * 40, "main")},
                views={8: {"state": "MERGED", "mergedAt": "2026-11-25T00:00:00Z", "baseRefName": "main"}},
            )
            with mock.patch("factonio.repos._run_gh", plain):
                self.assertTrue(merge_pr("acme/sample", 8, expected_head_sha="d" * 40)["merged"])

    def test_inspect_pr_patch_id_and_drift_use_true_base(self):
        from factonio.repos import assess_trunk_drift, compute_patch_id, inspect_pr_patch_id

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            gh = StackGh({7: _pr_node(7, "feat/child", fx.child_sha, "feat/parent")})
            with mock.patch("factonio.repos._run_gh", gh):
                res = inspect_pr_patch_id("acme/sample", 7, fetch=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["base_branch"], res["base_ref"], res["merge_base"]), ("feat/parent", "origin/feat/parent", fx.parent_tip))
            expected = compute_patch_id(fx.seed, fx.child_sha, base_ref=fx.parent_tip)
            self.assertEqual(res["patch_id"], expected)
            self.assertNotEqual(res["patch_id"], compute_patch_id(fx.local, fx.child_sha, base_ref="origin/main"))

            drift = assess_trunk_drift(fx.local, fx.child_sha, base_branch="feat/parent", default_branch="main")
            self.assertEqual((drift["trunk_ref"], drift["merge_base"], drift["pr_files"]), ("origin/feat/parent", fx.parent_tip, ["a.txt"]))
            fallback = assess_trunk_drift(fx.local, fx.child_sha, default_branch="main")
            self.assertEqual(fallback["trunk_ref"], "origin/main")


def _child_gh(fx: StackFixture) -> StackGh:
    """PR #7 feat/child -> feat/parent, with parent PR #5 (feat/parent -> main) already merged."""
    return StackGh(
        {7: _pr_node(7, "feat/child", fx.child_sha, "feat/parent")},
        views={5: {"headRefOid": fx.parent_tip, "headRefName": "feat/parent", "baseRefName": "main", "state": "MERGED"}},
    )


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestRestack(unittest.TestCase):
    def setUp(self) -> None:
        _isolate_tempdir(self)

    def _assert_clean(self, fx: StackFixture, before: tuple, tmp_before: set[str]) -> None:
        self.assertEqual(_checkout_state(fx.local), before)
        self.assertEqual(_worktree_count(fx.local), 1)
        self.assertEqual(_restack_dirs() - tmp_before, set())

    def test_squash_merged_deleted_parent_restacks_with_identical_patch_id(self):
        from factonio.repos import restack_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            new_main = fx.squash_merge_parent()
            before, tmp_before = _checkout_state(fx.local), _restack_dirs()
            gh = _child_gh(fx)
            with mock.patch("factonio.repos._run_gh", gh):
                res = restack_pr("acme/sample", 7, parent_pr=5, workstream="acme-sample-t1", card_id="t_orch")

            self.assertTrue(res["ok"], res)
            self.assertEqual((res["rebase_mode"], res["old_base_commit"], res["old_base_source"]), ("onto", fx.parent_tip, "parent_pr #5"))
            self.assertEqual((res["target_base"], res["old_base_branch"]), ("main", "feat/parent"))
            self.assertIsNotNone(res["before_patch_id"])
            self.assertEqual(res["before_patch_id"], res["after_patch_id"])
            self.assertEqual((res["verdict_continuous"], res["reverify_required"], res["conflict"]), (True, False, False))
            self.assertEqual((res["pushed"], res["retargeted"]), (True, True))
            new_head = res["new_head_sha"]
            self.assertEqual(fx.origin_ref("feat/child"), new_head)
            self.assertEqual(_git(fx.origin, "rev-parse", f"{new_head}^"), new_main)
            self.assertEqual(_git(fx.origin, "rev-list", "--count", f"{new_main}..{new_head}"), "1")
            self.assertEqual(gh.edits(), [["pr", "edit", "7", "--repo", "acme/sample", "--base", "main"]])
            self._assert_clean(fx, before, tmp_before)

            row = _trail_rows("restack_change")[0]
            self.assertEqual((row["result"], row["phase"], row["workstream"], row["card_id"]), ("continuous", "gate", "acme-sample-t1", "t_orch"))
            self.assertEqual(row["evidence"]["after_patch_id"], res["after_patch_id"])
            generated = {"generated_conflict_files": [], "generated_only_conflict": False,
                         "generated_overlapping_files": [], "generated_overlap_checked": True, "generated_rebuilt": False}
            self.assertEqual({k: res[k] for k in generated}, generated)
            self.assertEqual({k: row["evidence"][k] for k in generated}, generated)

    def test_semantic_context_change_requires_reverify(self):
        from factonio.repos import restack_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            fx.squash_merge_parent(main_edit=(3, "main line 3"))
            before, tmp_before = _checkout_state(fx.local), _restack_dirs()
            with mock.patch("factonio.repos._run_gh", _child_gh(fx)):
                res = restack_pr("acme/sample", 7, old_base_sha=fx.parent_tip)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["old_base_source"], "old_base_sha")
            self.assertNotEqual(res["before_patch_id"], res["after_patch_id"])
            self.assertEqual((res["verdict_continuous"], res["reverify_required"], res["pushed"]), (False, True, True))
            self.assertEqual(_trail_rows("restack_change")[0]["result"], "reverify_required")
            self._assert_clean(fx, before, tmp_before)

    def test_conflict_aborts_cleanly_without_push_or_retarget(self):
        from factonio.repos import restack_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            fx.squash_merge_parent(main_edit=(5, "main line 5"))
            before, tmp_before = _checkout_state(fx.local), _restack_dirs()
            gh = _child_gh(fx)
            with mock.patch("factonio.repos._run_gh", gh):
                res = restack_pr("acme/sample", 7, parent_pr=5)
            self.assertFalse(res["ok"])
            self.assertEqual((res["conflict"], res["verdict_continuous"], res["reverify_required"]), (True, False, True))
            self.assertEqual(res["conflict_files"], ["a.txt"])
            self.assertIn("conflict", res["error"])
            self.assertEqual((res["generated_conflict_files"], res["generated_only_conflict"], res["generated_rebuilt"]),
                             ([], False, False))
            self.assertEqual(_trail_rows("restack_change")[0]["evidence"]["generated_only_conflict"], False)
            self.assertEqual((res["pushed"], res["retargeted"]), (False, False))
            self.assertEqual(fx.origin_ref("feat/child"), fx.child_sha)
            self.assertEqual(gh.edits(), [])
            self.assertEqual(_trail_rows("restack_change")[0]["result"], "conflict")
            self._assert_clean(fx, before, tmp_before)

    def test_dry_run_and_no_push_flags(self):
        from factonio.repos import restack_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            fx.squash_merge_parent()
            before, tmp_before = _checkout_state(fx.local), _restack_dirs()
            gh = _child_gh(fx)
            with mock.patch("factonio.repos._run_gh", gh):
                dry = restack_pr("acme/sample", 7, parent_pr=5, dry_run=True)
                no_push = restack_pr("acme/sample", 7, parent_pr=5, push=False, retarget=False)
            for res in (dry, no_push):
                self.assertTrue(res["ok"], res)
                self.assertTrue(res["verdict_continuous"])
                self.assertEqual((res["pushed"], res["retargeted"]), (False, False))
                self.assertNotEqual(res["new_head_sha"], fx.child_sha)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(fx.origin_ref("feat/child"), fx.child_sha)
            self.assertEqual(gh.edits(), [])
            self._assert_clean(fx, before, tmp_before)

    def test_refuses_closed_pr_and_stale_lease(self):
        from factonio.repos import restack_pr

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            fx.squash_merge_parent()
            closed = StackGh({7: _pr_node(7, "feat/child", fx.child_sha, "feat/parent", state="CLOSED")})
            with mock.patch("factonio.repos._run_gh", closed):
                res = restack_pr("acme/sample", 7, old_base_sha=fx.parent_tip)
            self.assertFalse(res["ok"])
            self.assertIn("only OPEN", res["error"])

            # Someone pushed to the child after the gate read: --force-with-lease must refuse.
            _git(fx.seed, "checkout", "-q", "-B", "feat/child", "origin/feat/child")
            racer = _commit(fx.seed, {"r.txt": "race\n"}, "race")
            _git(fx.seed, "push", "-q", "origin", "feat/child")
            gh = _child_gh(fx)
            with mock.patch("factonio.repos._run_gh", gh):
                res = restack_pr("acme/sample", 7, old_base_sha=fx.parent_tip)
            self.assertFalse(res["ok"])
            self.assertIn("force-with-lease", res["error"])
            self.assertEqual(fx.origin_ref("feat/child"), racer)
            self.assertEqual(gh.edits(), [])
            self.assertEqual(_worktree_count(fx.local), 1)

    def test_refspec_and_option_injection_is_refused_before_any_git_call(self):
        from factonio.repos import restack_pr
        from factonio.repos import git_ops

        bad = ("+refs/heads/main:refs/heads/x", "abc:def", "HEAD", "main", "a" * 39, "a" * 40 + ":x", "-" + "a" * 40,
               "g" * 40, "", "a" * 40 + "\n", " " + "a" * 40, "a" * 40 + "\r", "\n" + "b" * 64)
        with isolated_hermes_home(stores=True), mock.patch("factonio.repos._run_gh") as gh, \
                mock.patch("factonio.repos._run_git") as git:
            for value in bad:
                for kwargs in ({"old_base_sha": value}, {"verified_head_sha": value}):
                    with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "full 40- or 64-character"):
                        restack_pr("acme/sample", 7, **kwargs)
        gh.assert_not_called()
        git.assert_not_called()
        calls: list[list[str]] = []

        def fake_git(args: list[str], **_: Any) -> Any:
            calls.append(list(args))
            return mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch("factonio.repos._run_git", fake_git):
            git_ops.fetch_refspec(Path("."), "origin", "+refs/heads/a:refs/remotes/origin/a")
            git_ops.verify_commit(Path("."), "refs/heads/a")
            git_ops.sync_local_default_branch(Path("."), "main")
        self.assertEqual(calls[0], ["fetch", "--no-tags", "--", "origin", "+refs/heads/a:refs/remotes/origin/a"])
        self.assertEqual(calls[1], ["rev-parse", "--verify", "--quiet", "--end-of-options", "refs/heads/a^{commit}"])
        self.assertEqual(calls[2][:2], ["rev-parse", "--abbrev-ref"])

    def test_restack_stack_restacks_every_open_child(self):
        from factonio.repos import restack_stack

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            second = fx.add_child("feat/child2", {"c2.txt": "two\n"})
            fx.squash_merge_parent()
            gh = StackGh(
                {
                    7: _pr_node(7, "feat/child", fx.child_sha, "feat/parent"),
                    8: _pr_node(8, "feat/child2", second, "feat/parent"),
                },
                views={5: {"headRefOid": fx.parent_tip, "headRefName": "feat/parent", "baseRefName": "main", "state": "MERGED"}},
                children=[{"number": 8, "headRefName": "feat/child2"}, {"number": 7, "headRefName": "feat/child"}],
            )
            with mock.patch("factonio.repos._run_gh", gh):
                res = restack_stack("acme/sample", parent_pr=5)
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["from_branch"], res["new_base"], res["parent_head_sha"]), ("feat/parent", "main", fx.parent_tip))
            self.assertEqual([r["pr_number"] for r in res["results"]], [7, 8])
            self.assertTrue(all(r["verdict_continuous"] and r["old_base_commit"] == fx.parent_tip for r in res["results"]))
            list_call = next(c for c in gh.calls if c[:2] == ["pr", "list"])
            self.assertEqual(list_call[list_call.index("--base") + 1], "feat/parent")
            self.assertEqual(len(gh.edits()), 2)
            with self.assertRaises(ValueError):
                restack_stack("acme/sample")


class _CliCtx:
    def __init__(self) -> None:
        self.cli: dict = {}

    def register_cli_command(self, name, *, help, setup_fn, handler_fn):
        self.cli[name] = (setup_fn, handler_fn)


class _ToolCtx:
    def __init__(self) -> None:
        self.tools: dict[str, dict[str, Any]] = {}

    def register_tool(self, *, name, toolset, schema, handler, **kw):
        self.tools[name] = {"schema": schema, "handler": handler}


def _run_cli(*argv: str) -> tuple[int, str]:
    from factonio.entrypoints.commands import register_cli

    ctx = _CliCtx()
    register_cli(ctx, PLUGIN_ROOT)
    setup_fn, handler_fn = ctx.cli["factonio"]
    parser = argparse.ArgumentParser(prog="hermes factonio")
    setup_fn(parser)
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            handler_fn(parser.parse_args(list(argv)))
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue() + err.getvalue()


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestRestackCliAndTools(unittest.TestCase):
    def test_cli_restack_text_json_and_usage(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            fx.squash_merge_parent()
            gh = _child_gh(fx)
            with mock.patch("factonio.repos._run_gh", gh):
                code, out = _run_cli("restack-change", "acme/sample", "7", "--parent-change", "5", "--dry-run")
                self.assertEqual(code, 0, out)
                self.assertIn("CONTINUOUS: acme/sample#7 feat/parent -> main", out)
                code, out = _run_cli("restack-change", "acme/sample", "7", "--parent-change", "5", "--no-push", "--no-retarget", "--json")
                self.assertEqual(code, 0, out)
                data = json.loads(out)
                self.assertEqual((data["verdict_continuous"], data["pushed"], data["retargeted"]), (True, False, False))
            self.assertEqual(fx.origin_ref("feat/child"), fx.child_sha)
            code, out = _run_cli("restack-change", "acme/sample")
            self.assertEqual(code, 1)
            self.assertIn("change_id, --parent-change, or --from-branch", out)

    def test_tools_registered_and_handlers_route(self):
        import hermes_yaml as yaml
        from factonio.entrypoints.agent_tools import register_tools

        ctx = _ToolCtx()
        register_tools(ctx)
        manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertIn("factonio_restack_change", manifest["provides_tools"])
        self.assertEqual(sorted(manifest["provides_tools"]), sorted(ctx.tools))
        props = ctx.tools["factonio_spawn_build"]["schema"]["parameters"]["properties"]
        self.assertIn("base_branch", props)
        self.assertEqual(props["stack_parent_change_id"]["type"], "integer")
        self.assertEqual(props["seed_branch"]["type"], "string")
        rs_props = ctx.tools["factonio_restack_change"]["schema"]["parameters"]["properties"]
        self.assertTrue({"change_id", "parent_change_id", "from_branch", "new_base", "old_base_sha", "dry_run"} <= set(rs_props))

        handler = ctx.tools["factonio_restack_change"]["handler"]
        with mock.patch("factonio.entrypoints.agent_tools.restack_pr", return_value={"ok": True, "pr_number": 7}) as one, \
                mock.patch("factonio.entrypoints.agent_tools.restack_stack", return_value={"ok": True, "results": []}) as many:
            self.assertTrue(json.loads(handler({"repo": "acme/sample", "change_id": 7, "dry_run": True, "workstream": "t1"}))["ok"])
            self.assertTrue(json.loads(handler({"repo": "acme/sample", "parent_change_id": 5}))["ok"])
        self.assertEqual(one.call_args.args, ("acme/sample", 7))
        self.assertEqual((one.call_args.kwargs["dry_run"], one.call_args.kwargs["workstream"]), (True, "t1"))
        self.assertEqual(many.call_args.kwargs["parent_pr"], 5)

        spawn = ctx.tools["factonio_spawn_build"]["handler"]
        base_args = {"repo": "acme/sample", "workstream": "t", "title": "x", "body": "y"}
        with mock.patch("factonio.entrypoints.agent_tools.spawn_build_card", return_value={"ok": True}) as card:
            spawn({**base_args, "seed_branch": " raw "})
            self.assertEqual(card.call_args.kwargs["seed_branch"], " raw ")
            spawn(base_args)
            self.assertIsNone(card.call_args.kwargs["seed_branch"])

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = StackFixture(home)
            _register(fx.local)
            refused = json.loads(spawn({**base_args, "seed_branch": "feat/child"}))
            self.assertFalse(refused["ok"])
            bad = json.loads(spawn({"repo": "acme/sample", "workstream": "t", "title": "x", "body": "y", "stack_parent_change_id": -1}))
            self.assertFalse(bad["ok"])
            good = json.loads(spawn({
                "repo": "acme/sample", "workstream": "t", "title": "x", "body": "y",
                "base_branch": "feat/parent", "stack_parent_change_id": 5,
            }))
            self.assertEqual((good["is_stacked"], good["branch_seeded"], good["stack_parent_pr"]), (True, True, 5))


if __name__ == "__main__":
    unittest.main()
