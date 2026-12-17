"""Implicit worktree housekeeping engine (`factonio.repos.worktrees`): the pure ownership / branch / trigger /
metadata-prune core, and the fail-closed shell on real scratch git repositories.

Only owned ``<checkout>/.worktrees/t_<hex>`` worktrees and owned dead registrations are ever touched; clean ones go
with ``git worktree remove`` (never ``--force``), ignored-data ones are only detached, and anything dirty, hidden,
nested, locked, owned by an active card or unjudgeable (unreadable Kanban) keeps every byte, its HEAD, branch and
admin dir. No trigger ever runs a repository-wide ``git worktree prune``; ``worktrees --prune-safe`` prunes owned dead
registrations through the same targeted pruner.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import _commit, _git, _git_env

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

BRANCH = "acme/t_0a1b2c-build-x"
WT = ".worktrees/t_0a1b2c"
CLEANUP_KEYS = {"removed", "detached", "pruned_metadata", "branches_deleted", "held", "errors"}


class _GitSpy:
    """Wraps the real `_run_git` seam and records every git argv."""

    def __init__(self) -> None:
        from factonio.repos import git_ops

        self.real = git_ops.run_git_default
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return self.real(args, **kw)

    def assert_never_forced_or_pruned(self, case: unittest.TestCase) -> None:
        case.assertFalse([c for c in self.calls if "--force" in c or "-f" in c], self.calls)
        case.assertFalse([c for c in self.calls if c[-2:] == ["worktree", "prune"] or c[:2] == ["worktree", "prune"]])


class _Fixture:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.origin = home / "origin.git"
        self.repo = home / "work" / "app"
        self.repo.mkdir(parents=True)
        _git(home, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        _commit(self.repo, {"README.md": "hello\n", ".gitignore": "__pycache__/\n.env\n"}, "init")
        (self.repo / ".git" / "info" / "exclude").write_text(".worktrees/\n", encoding="utf-8")
        self.ws_root = Path(os.environ["HERMES_KANBAN_WORKSPACES_ROOT"])
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing():  # a real board: implicit housekeeping requires a readable Kanban DB
            pass

    def worktree(self, rel: str = WT, branch: str = BRANCH) -> tuple[Path, str]:
        path = self.repo / rel
        _git(self.repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
        return path, _commit(path, {"work.txt": f"{rel}\n"}, "work")

    def branch_sha(self, branch: str = BRANCH) -> str:
        return _git(self.repo, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")

    def admin_dirs(self) -> set[str]:
        admin = self.repo / ".git" / "worktrees"
        return {p.name for p in admin.iterdir()} if admin.is_dir() else set()


def _snapshot(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*"))
            if p.is_file() and not p.is_symlink() and p.relative_to(path).parts[0] != ".git"}


@contextlib.contextmanager
def _scratch() -> Iterator[tuple[_Fixture, _GitSpy]]:
    spy = _GitSpy()
    with isolated_hermes_home() as home, _git_env(), mock.patch("factonio.repos._run_git", spy):
        yield _Fixture(home), spy


def _card(path: Path | str, *, branch: str | None = None, kind: str | None = None) -> str:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        return kb.create_task(conn, title="[build] busy", body="b", assignee="factonio", tenant="t-hk",
                              workspace_kind=kind or ("worktree" if branch else "dir"), workspace_path=str(path),
                              branch_name=branch)


class TestHousekeepingPureCore(unittest.TestCase):
    def test_worker_branch_names(self) -> None:
        from factonio.repos.worktrees import is_factonio_worker_branch

        for name in ("tozes-factonio/t_1a2b3c4d-build-x", "acme/stack-0525b002", "a/retry-2", "x.y_z/t_0", "a/t_ab/c"):
            self.assertTrue(is_factonio_worker_branch(name), name)
        for name in ("main", "t_abc", "a/b/t_abc", "a/T_ABC", "a/t_xyz", "/t_ab", "-a/t_ab", "a/t_ab..x",
                     "a/t_ab\n", "a/t_ab x", "a/stack", "a/t_", "a/t_ab.lock", None, 7, b"a/t_ab"):
            self.assertFalse(is_factonio_worker_branch(name), repr(name))

    def test_owned_label_containment(self) -> None:
        from factonio.repos.worktrees import owned_worktree_label

        with isolated_hermes_home() as home:
            repo, ws = home / "repo", home / "ws"
            (repo / ".worktrees").mkdir(parents=True)
            ws.mkdir()
            ok = {f"{repo}/.worktrees/t_0a": ".worktrees/t_0a", f"{repo}/.worktrees/t_0a/sub": ".worktrees/t_0a/sub",
                  f"{ws}/t_beef/review": "kanban-workspaces/t_beef/review", f"{ws}//t_beef/./base/": "kanban-workspaces/t_beef/base"}
            for path, label in ok.items():
                self.assertEqual(owned_worktree_label(path, repo, [ws]), label, path)
            (repo / ".worktrees" / "t_dead").symlink_to(home)  # symlink escape
            (ws / "t_0b").symlink_to(repo)
            for path in (f"{repo}/.worktrees/T_0A", f"{repo}/.worktrees/t_xyz", f"{repo}/.worktrees", f"{repo}/manual",
                         f"{repo}/.worktrees/../.worktrees/t_0a", f"{ws}/manual", f"{ws}", f"{ws}-x/t_0a",
                         f"{repo}/.worktrees/t_dead", f"{repo}/.worktrees/t_dead/x", f"{ws}/t_0b", "t_0a",
                         f"{repo}/.worktrees/t_0a\0", f"{ws}/T_BEEF/review", None):
                self.assertIsNone(owned_worktree_label(path, repo, [ws]), path)
            self.assertIsNone(owned_worktree_label(f"{ws}/t_beef", repo, [None]))
            moved = home / "elsewhere"
            moved.mkdir()
            (repo / ".worktrees").rename(home / "real-wt")
            (repo / ".worktrees").symlink_to(home / "real-wt")  # a symlinked .worktrees escapes the checkout
            self.assertIsNone(owned_worktree_label(f"{repo}/.worktrees/t_0a", repo, [ws]))

    def test_release_decision_per_trigger(self) -> None:
        from factonio.repos.worktrees import release_decision

        sha = "a" * 40

        def decide(trigger: str, **facts: Any) -> tuple[Any, str]:
            holder = {"path": "/r/.worktrees/t_0a", "real": "/r/.worktrees/t_0a", "locked": False, "head_sha": sha,
                      "state": "clean", "detail": None, **facts}
            ((_, reason, action),) = release_decision([holder], "/r", sha, {}, trigger)  # type: ignore[arg-type]  # bad trigger probed
            return reason, action

        ignored = {"state": "ignored", "detail": "1 ignored file(s) outside regenerable paths, e.g. .env"}
        self.assertEqual(decide("land"), (None, "remove"))
        self.assertEqual(decide("close", **ignored), (None, "detach"))
        self.assertEqual(decide("land", **ignored), (None, "detach"))
        self.assertEqual(decide("publish"), (None, "remove"))
        self.assertEqual(decide("publish", **ignored)[0], f"kept until land/close: it holds {ignored['detail']}")
        self.assertEqual(decide("card_exit", pushed=True), (None, "remove"))
        for pushed in (False, None, 1):
            self.assertEqual(decide("card_exit", pushed=pushed)[0], "HEAD is not on any origin remote ref (local-only)")
        self.assertTrue(decide("card_exit", pushed=True, **ignored)[0].startswith("kept until land/close"))
        self.assertEqual(decide("archive", merged=True), (None, "remove"))
        self.assertEqual(decide("archive", merged=True, **ignored), (None, "detach"))
        for merged in (False, None):
            self.assertEqual(decide("archive", merged=merged)[0], "not merged into base and no merged/closed Change")
        self.assertEqual(decide("archive", merged=True, locked=True)[0], "is locked")  # safety holds come first
        self.assertEqual(decide("card_exit", pushed=True, state="held", detail="dirty")[0], "dirty")
        with self.assertRaises(ValueError):
            decide("sweep")

    def test_metadata_prune_decision(self) -> None:
        from factonio.repos.worktrees import metadata_prune_decision

        roots = ("/r", ["/ws"])
        ok = {"real_dir": True, "locked": False, "gitdir": "/ws/t_0a/review/.git", "target_exists": False}
        self.assertIsNone(metadata_prune_decision(ok, roots, {}))
        self.assertIsNone(metadata_prune_decision({**ok, "gitdir": "/r/.worktrees/t_0a/.git"}, roots, {}))
        cases = [({"real_dir": False}, "admin dir is not a real directory"), ({"locked": True}, "is locked"),
                 ({"locked": None}, "is locked"), ({"gitdir": None}, "does not record an owned worktree path"),
                 ({"gitdir": "/ws/t_0a/review"}, "does not record an owned worktree path"),
                 ({"gitdir": "/ws/manual/.git"}, "does not record an owned worktree path"),
                 ({"gitdir": "/ws/t_0a/../x/.git"}, "does not record an owned worktree path"),
                 ({"gitdir": "../../t_0a/.git"}, "does not record an owned worktree path"),
                 ({"target_exists": True}, "worktree path still exists"),
                 ({"target_exists": None}, "worktree path still exists")]
        for over, why in cases:
            self.assertEqual(metadata_prune_decision({**ok, **over}, roots, {}), why, over)
        self.assertEqual(metadata_prune_decision(ok, roots, None), "ownership could not be verified (Kanban unreadable)")
        self.assertEqual(metadata_prune_decision(ok, roots, {"/ws/t_0a/review": "t_1"}),
                         "is the workspace of active card t_1")

    def test_workspaces_root_resolution(self) -> None:
        from factonio.repos.worktrees import kanban_workspaces_root

        with isolated_hermes_home() as home:
            self.assertEqual(kanban_workspaces_root(), home / "kanban" / "workspaces")
            with mock.patch.dict(sys.modules, {"hermes_cli.kanban_db": None}):
                self.assertEqual(kanban_workspaces_root(), home / "kanban" / "workspaces")
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACES_ROOT": ""}):
                    self.assertEqual(kanban_workspaces_root(), home / "kanban" / "workspaces")
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACES_ROOT": "/pinned"}):
                    self.assertEqual(kanban_workspaces_root(), Path("/pinned"))
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACES_ROOT": ""}), \
                        mock.patch("factonio.repos.worktree_ownership.get_root_hermes_home_path", side_effect=RuntimeError):
                    self.assertIsNone(kanban_workspaces_root())


class TestHousekeepBranch(unittest.TestCase):
    def _land(self, fx: _Fixture, sha: str, **kw: Any) -> dict[str, Any]:
        from factonio.repos.worktrees import housekeep_branch

        args: dict[str, Any] = {"trigger": "land", "delete_branch": True, **kw}
        out = housekeep_branch(str(fx.repo), BRANCH, sha, **args)
        self.assertEqual(set(out), CLEANUP_KEYS)
        self.assertNotIn(str(fx.home), json.dumps(out))  # path-free labels and reasons
        return dict(out)

    def test_clean_worktree_is_removed_and_branch_compare_deleted_idempotently(self) -> None:
        with _scratch() as (fx, spy):
            path, sha = fx.worktree()
            (path / "__pycache__").mkdir()
            (path / "__pycache__" / "m.pyc").write_bytes(b"\0")
            out = self._land(fx, sha)
            self.assertEqual(out["removed"], [{"worktree": WT, "branch": BRANCH}])
            self.assertEqual(out["branches_deleted"], [{"branch": BRANCH, "sha": sha}])
            self.assertEqual((out["held"], out["errors"], out["detached"]), ([], [], []))
            self.assertFalse(path.exists())
            self.assertEqual((fx.branch_sha(), fx.admin_dirs()), ("", set()))
            self.assertEqual(self._land(fx, sha), {k: [] for k in CLEANUP_KEYS})  # crash replay: nothing to do
            self.assertIn(["update-ref", "--no-deref", "-m", "factonio: housekeeping (land)", "-d", f"refs/heads/{BRANCH}",
                           sha],
                          spy.calls)
            spy.assert_never_forced_or_pruned(self)

    def test_publish_and_keep_branch_remove_the_worktree_but_keep_the_branch(self) -> None:
        for trigger in ("publish", "land", "close"):
            with self.subTest(trigger), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                out = self._land(fx, sha, trigger=trigger, delete_branch=False)
                self.assertEqual((out["removed"], out["branches_deleted"]), ([{"worktree": WT, "branch": BRANCH}], []))
                self.assertEqual(fx.branch_sha(), sha)
                spy.assert_never_forced_or_pruned(self)

    def test_non_regenerable_ignored_data_is_detached_only_when_the_branch_goes(self) -> None:
        for trigger, delete, held in (("land", True, None), ("close", True, None), ("publish", False, "kept until"),
                                      ("land", False, "holds ignored data")):
            with self.subTest(trigger=trigger, delete=delete), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                (path / ".env").write_bytes(b"SECRET=1\n")
                before = _snapshot(path)
                out = self._land(fx, sha, trigger=trigger, delete_branch=delete)
                self.assertEqual(_snapshot(path), before)
                self.assertEqual(out["removed"], [])
                if held:
                    self.assertTrue(out["held"][0]["reason"].startswith(held), out)
                    self.assertEqual((fx.branch_sha(), _git(path, "symbolic-ref", "HEAD")), (sha, f"refs/heads/{BRANCH}"))
                    continue
                (detached,) = out["detached"]
                self.assertEqual((detached["worktree"], detached["sha"]), (WT, sha))
                self.assertIn(".env", detached["reason"])
                self.assertEqual(out["branches_deleted"], [{"branch": BRANCH, "sha": sha}])
                self.assertEqual(_git(path, "rev-parse", "HEAD"), sha)
                self.assertEqual(_git(path, "symbolic-ref", "-q", "HEAD", check=False), "")
                spy.assert_never_forced_or_pruned(self)

    def test_held_worktrees_keep_files_head_branch_and_admin_dir(self) -> None:
        def dirty(_fx: _Fixture, path: Path) -> str:
            (path / "work.txt").write_text("edited\n", encoding="utf-8")
            return "has 1 uncommitted tracked change(s), e.g. work.txt"

        def untracked(_fx: _Fixture, path: Path) -> str:
            (path / "notes.txt").write_text("wip\n", encoding="utf-8")
            return "has 1 untracked file(s), e.g. notes.txt"

        def hidden(_fx: _Fixture, path: Path) -> str:
            _git(path, "update-index", "--skip-worktree", "work.txt")
            (path / "work.txt").write_text("hidden work\n", encoding="utf-8")
            return "has index entries hidden from git status (assume-unchanged or skip-worktree)"

        def nested(_fx: _Fixture, path: Path) -> str:
            _git(path, "init", "-q", "__pycache__/inner")
            return f"contains nested repository {WT}/__pycache__/inner"

        def locked(fx: _Fixture, path: Path) -> str:
            _git(fx.repo, "worktree", "lock", "--reason", "busy", str(path))
            return "is locked"

        def active(_fx: _Fixture, path: Path) -> str:
            return f"is the workspace of active card {_card(path)}"

        def unreadable(fx: _Fixture, _path: Path) -> str:
            Path(os.environ["HERMES_KANBAN_DB"]).unlink()
            Path(os.environ["HERMES_KANBAN_DB"]).mkdir()
            return "ownership could not be verified (Kanban unreadable)"

        for prepare in (dirty, untracked, hidden, nested, locked, active, unreadable):
            for trigger in ("land", "archive", "card_exit"):
                with self.subTest(prepare.__name__, trigger=trigger), _scratch() as (fx, spy):
                    path, sha = fx.worktree()
                    _git(path, "push", "-q", "origin", BRANCH)
                    why = prepare(fx, path)
                    before, admins = _snapshot(path), fx.admin_dirs()
                    out = self._land(fx, sha, trigger=trigger, merged=True)
                    self.assertEqual(out["held"][0], {"worktree": WT, "branch": BRANCH, "reason": why})
                    self.assertEqual((out["removed"], out["detached"], out["branches_deleted"]), ([], [], []))
                    self.assertEqual((_snapshot(path), fx.admin_dirs(), fx.branch_sha()), (before, admins, sha))
                    self.assertEqual(_git(path, "symbolic-ref", "HEAD"), f"refs/heads/{BRANCH}")
                    spy.assert_never_forced_or_pruned(self)

    def test_branch_guards(self) -> None:
        with _scratch() as (fx, _spy):
            _path, sha = fx.worktree(".worktrees/t_0b", "feature/x")
            _git(fx.repo, "worktree", "remove", str(fx.repo / ".worktrees/t_0b"))
            from factonio.repos.worktrees import housekeep_branch

            out = housekeep_branch(str(fx.repo), "feature/x", sha, trigger="land", delete_branch=True)
            self.assertEqual(out["held"], [{"worktree": None, "branch": "feature/x",
                                            "reason": "is not a Factonio worker branch"}])
            _path, sha = fx.worktree()
            _git(fx.repo, "worktree", "remove", str(fx.repo / WT))
            other = _git(fx.repo, "rev-parse", "main")
            out = housekeep_branch(str(fx.repo), BRANCH, other, trigger="land", delete_branch=True)
            self.assertEqual(out["held"][0]["reason"], f"moved off {other[:12]}")
            _card(fx.home / "nowhere", branch=BRANCH)
            out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
            self.assertTrue(out["held"][0]["reason"].startswith("is the branch of active card "), out)
            out = housekeep_branch({"path": str(fx.repo), "default_branch": BRANCH}, BRANCH, sha, trigger="land",
                                   delete_branch=True)
            self.assertEqual(out["held"][0]["reason"], "is the repository's base/default branch")
            out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True,
                                   kanban_db_path=fx.home / "missing.db")
            self.assertEqual(out["held"][0]["reason"], "ownership could not be verified (Kanban unreadable)")
            out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="archive", delete_branch=True)
            self.assertEqual(out["held"][0]["reason"], "not merged into base and no merged/closed Change")
            self.assertEqual(fx.branch_sha(), sha)

    def test_ignored_data_is_held_with_its_symbolic_head_when_the_branch_is_kept(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        kept = "holds ignored data outside regenerable paths; kept with its branch"
        for name, branch, entry_extra, why in (
                ("non-worker", "feature/x", {}, f"{kept} (is not a Factonio worker branch)"),
                ("default", BRANCH, {"default_branch": BRANCH}, f"{kept} (is the repository's base/default branch)"),
                ("active-card", BRANCH, {}, "is the workspace of active card ")):
            with self.subTest(name), _scratch() as (fx, spy):
                path, sha = fx.worktree(branch=branch)
                if name == "active-card":
                    _card(fx.home / "nowhere", branch=branch)
                (path / ".env").write_bytes(b"KEEP=secret\n")
                before = _snapshot(path)
                out = housekeep_branch({"path": str(fx.repo), **entry_extra}, branch, sha, trigger="land",
                                       delete_branch=True)
                self.assertEqual((out["detached"], out["removed"], out["branches_deleted"]), ([], [], []))
                held = [h for h in out["held"] if h["worktree"] == WT]
                self.assertEqual(len(held), 1, out)
                self.assertTrue(held[0]["reason"].startswith(why), out)
                self.assertEqual((_git(path, "symbolic-ref", "HEAD"), fx.branch_sha(branch), _snapshot(path)),
                                 (f"refs/heads/{branch}", sha, before))
                spy.assert_never_forced_or_pruned(self)

    def test_a_branch_moving_during_compare_and_delete_is_held_not_an_error(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        with _scratch() as (fx, spy):
            _path, sha = fx.worktree()
            _git(fx.repo, "worktree", "remove", str(fx.repo / WT))
            moved = _git(fx.repo, "rev-parse", "main")
            real = spy.real

            def race(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                if args[:1] == ["update-ref"] and "-d" in args:  # another process moves the branch first
                    _git(fx.repo, "update-ref", f"refs/heads/{BRANCH}", moved)
                return real(args, **kw)

            spy.real = race
            out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
            self.assertEqual((out["branches_deleted"], out["errors"]), ([], []))
            self.assertEqual(out["held"], [{"worktree": None, "branch": BRANCH, "reason": f"moved off {sha[:12]}"}])
            self.assertEqual(fx.branch_sha(), moved)

    def test_errors_are_isolated_and_never_raised(self) -> None:
        from factonio.repos import worktree_housekeeping as engine, worktree_ownership
        from factonio.repos.worktrees import empty_cleanup, housekeep_branch, prune_owned_worktree_metadata

        with _scratch() as (fx, _spy):
            _path, sha = fx.worktree()
            self.assertTrue(housekeep_branch(str(fx.home / "gone"), BRANCH, sha, trigger="land",
                                             delete_branch=True)["errors"])
            self.assertTrue(housekeep_branch({"path": str(fx.home / "gone")}, BRANCH, sha, trigger="land",
                                             delete_branch=True)["errors"])
            for bad in ({"sha": "HEAD"}, {"branch": "a b"}, {"trigger": "sweep"}):
                args: dict[str, Any] = {"branch": BRANCH, "sha": sha, "trigger": "land", **bad}
                out = housekeep_branch(str(fx.repo), args.pop("branch"), args.pop("sha"), delete_branch=True, **args)
                self.assertEqual(len(out["errors"]), 1, bad)
                self.assertEqual(out["errors"][0]["worktree"], None)
            with mock.patch.object(engine, "_release_worktree", side_effect=RuntimeError("boom " + "x" * 400)):
                out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
            (err,) = out["errors"]
            self.assertEqual((err["worktree"], err["branch"], len(err["error"])), (WT, BRANCH, 200))
            self.assertTrue(err["error"].startswith("RuntimeError: boom"))
            self.assertEqual(out["held"][0]["reason"], "is still checked out in a worktree")
            self.assertEqual(fx.branch_sha(), sha)
            sink = empty_cleanup()
            with mock.patch.object(worktree_ownership, "_admin_entries", side_effect=OSError("no common dir")):
                self.assertIs(prune_owned_worktree_metadata(fx.repo, out=sink), sink)
            self.assertEqual(sink["errors"], [{"worktree": None, "branch": None, "error": "OSError: no common dir"}])


class TestCardExitAndArchiveSweep(unittest.TestCase):
    def test_card_exit_removes_only_a_pushed_clean_owned_workspace(self) -> None:
        from factonio.repos.worktrees import housekeep_card_exit

        with _scratch() as (fx, spy):
            path, sha = fx.worktree()
            row = {"id": "t_0a1b2c", "status": "done", "workspace_path": str(path)}
            local = housekeep_card_exit(row)
            self.assertEqual(local["held"], [{"worktree": WT, "branch": BRANCH,
                                              "reason": "HEAD is not on any origin remote ref (local-only)"}])
            self.assertEqual(housekeep_card_exit({**row, "status": "running"}), {k: [] for k in CLEANUP_KEYS})
            manual, _ = fx.worktree("manual", "acme/t_0d-x")
            _git(manual, "push", "-q", "origin", "acme/t_0d-x")
            self.assertEqual(housekeep_card_exit({**row, "workspace_path": str(manual)}), {k: [] for k in CLEANUP_KEYS})
            _git(path, "push", "-q", "origin", BRANCH)
            out = housekeep_card_exit(row)
            self.assertEqual((out["removed"], out["branches_deleted"]), ([{"worktree": WT, "branch": BRANCH}], []))
            self.assertEqual((path.exists(), manual.is_dir(), fx.branch_sha()), (False, True, sha))
            self.assertEqual(housekeep_card_exit(row), {k: [] for k in CLEANUP_KEYS})  # gone: nothing to do
            spy.assert_never_forced_or_pruned(self)

    def test_archive_sweep_releases_only_merged_or_closed_work(self) -> None:
        from factonio.repos.worktrees import sweep_archived_cards

        with _scratch() as (fx, spy):
            merged_path, merged_sha = fx.worktree(".worktrees/t_0a", "acme/t_0a-x")
            _git(fx.repo, "merge", "-q", "--ff-only", "acme/t_0a-x")
            open_path, open_sha = fx.worktree(".worktrees/t_0b", "acme/t_0b-y")
            gone_path, gone_sha = fx.worktree(".worktrees/t_0c", "acme/t_0c-z")
            _git(fx.repo, "worktree", "remove", str(gone_path))
            _git(fx.repo, "merge", "-q", "--ff-only", "acme/t_0c-z")  # main now contains t_0a and t_0c
            entry = {"path": str(fx.repo), "default_branch": "main", "repo": None}
            cards = [{"status": "archived", "workspace_path": str(merged_path), "branch_name": "acme/t_0a-x"},
                     {"status": "archived", "workspace_path": str(open_path), "branch_name": None},
                     {"status": "archived", "workspace_path": str(gone_path), "branch_name": "acme/t_0c-z"},
                     {"status": "done", "workspace_path": str(open_path)},
                     {"status": "archived", "workspace_path": str(fx.repo), "branch_name": "main"}]
            out = sweep_archived_cards(entry, cards)
            self.assertEqual(out["removed"], [{"worktree": ".worktrees/t_0a", "branch": "acme/t_0a-x"}])
            self.assertEqual(out["branches_deleted"], [{"branch": "acme/t_0a-x", "sha": merged_sha},
                                                       {"branch": "acme/t_0c-z", "sha": gone_sha}])
            self.assertIn({"worktree": ".worktrees/t_0b", "branch": "acme/t_0b-y",
                           "reason": "not merged into base and no merged/closed Change"}, out["held"])
            self.assertEqual(out["errors"], [])
            self.assertTrue(open_path.is_dir())
            self.assertEqual(fx.branch_sha("acme/t_0b-y"), open_sha)
            self.assertEqual(fx.branch_sha("main"), gone_sha)
            again = sweep_archived_cards(entry, cards)
            self.assertEqual((again["removed"], again["branches_deleted"], again["errors"]), ([], [], []))
            self.assertTrue(sweep_archived_cards({"path": str(fx.home / "gone")}, cards)["errors"])
            spy.assert_never_forced_or_pruned(self)

    def test_archive_needs_the_exact_head_sha_of_a_merged_or_closed_change(self) -> None:
        from factonio.repos.worktrees import sweep_archived_cards

        for state in ("CLOSED", "MERGED"):
            with self.subTest(state), _scratch() as (fx, spy):
                path, old = fx.worktree()
                _git(path, "push", "-q", "origin", BRANCH)
                new = _commit(path, {"more.txt": "new unpushed work\n"}, "more")  # after the Change was finished
                gh = _FakeGh([{"number": 7, "state": state, "headRefName": BRANCH, "headRefOid": old, "url": "u",
                              "isCrossRepository": False}])
                entry = {"path": str(fx.repo), "default_branch": "main", "repo": "acme/app"}
                cards = [{"status": "archived", "workspace_path": str(path), "branch_name": BRANCH}]
                before = _snapshot(path)
                with mock.patch("factonio.repos._run_gh", gh):
                    out = sweep_archived_cards(entry, cards)
                self.assertTrue(gh.calls and "headRefOid" in gh.calls[0][gh.calls[0].index("--json") + 1])
                self.assertEqual((out["removed"], out["detached"], out["branches_deleted"], out["errors"]),
                                 ([], [], [], []))
                unmerged = "not merged into base and no merged/closed Change"
                self.assertEqual(out["held"], [{"worktree": WT, "branch": BRANCH, "reason": unmerged},
                                               {"worktree": None, "branch": BRANCH, "reason": unmerged}])
                self.assertEqual((_snapshot(path), fx.branch_sha(), _git(path, "symbolic-ref", "HEAD")),
                                 (before, new, f"refs/heads/{BRANCH}"))
                gh.items[0]["headRefOid"] = new.upper()  # authoritative provenance at the exact current SHA
                with mock.patch("factonio.repos._run_gh", gh):
                    out = sweep_archived_cards(entry, cards)
                self.assertEqual(out["removed"], [{"worktree": WT, "branch": BRANCH}])
                self.assertEqual(out["branches_deleted"], [{"branch": BRANCH, "sha": new}])
                spy.assert_never_forced_or_pruned(self)


class _FakeGh:
    """``gh pr list --json ...`` over ``items`` (newest first) like GitHub: ``--head=<branch>`` filters and
    ``--limit`` caps; records every argv."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        heads = [a[len("--head="):] for a in args if a.startswith("--head=")]
        rows = [i for i in self.items if not heads or i.get("headRefName") == heads[0]]
        return subprocess.CompletedProcess(args, 0, json.dumps(rows[:int(args[args.index("--limit") + 1])]), "")


def _pr(number: int, state: str, sha: str, branch: str = BRANCH) -> dict[str, Any]:
    return {"number": number, "state": state, "headRefName": branch, "headRefOid": sha, "url": "u",
            "isCrossRepository": False}


def _after_first_prune(spy: _GitSpy, then: Any) -> None:
    """Run ``then(<removed path>)`` right after the first successful ``git worktree remove``."""
    real, done = spy.real, []

    def run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        proc = real(args, **kw)
        if args[:2] == ["worktree", "remove"] and proc.returncode == 0 and not done:
            done.append(args[2])
            then(args[2])
        return proc

    spy.real = run


class TestRetry6PanelRegressions(unittest.TestCase):
    """Verification panel `vp_8ed0e301a8`: complete Change discovery, per-candidate ownership, prune first."""

    def _archive(self, fx: _Fixture, path: Path, items: list[dict[str, Any]]) -> tuple[dict[str, Any], _FakeGh]:
        from factonio.repos.worktrees import sweep_archived_cards

        gh = _FakeGh(items)
        entry = {"path": str(fx.repo), "default_branch": "main", "repo": "acme/app"}
        with mock.patch("factonio.repos._run_gh", gh):
            out = sweep_archived_cards(entry, [{"status": "archived", "workspace_path": str(path)}])
        self.assertEqual(out["errors"], [])
        return dict(out), gh

    def test_an_open_change_beyond_the_first_200_pull_requests_holds_the_branch(self) -> None:
        from factonio.repos.worktree_remote import finished_change_heads

        for open_pr in (True, False):
            with self.subTest(open_pr=open_pr), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                others = [_pr(n, "MERGED", "a" * 40, f"acme/t_{n:x}-o") for n in range(249, 1, -1)]
                items = [_pr(250, "CLOSED", sha), *others, *([_pr(1, "OPEN", sha)] if open_pr else [])]
                with mock.patch("factonio.repos._run_gh", _FakeGh(items)):
                    heads, err = finished_change_heads("acme/app")  # repository-wide: capped, so refused
                self.assertEqual((heads, err), ({}, "gh pr list reached its 200-pull-request limit; refusing a "
                                                    "partial list"))
                out, gh = self._archive(fx, path, items)
                self.assertIn(f"--head={BRANCH}", gh.calls[0])
                if open_pr:
                    self.assertEqual((out["removed"], out["branches_deleted"]), ([], []))
                    self.assertIn({"worktree": WT, "branch": BRANCH,
                                   "reason": "not merged into base and no merged/closed Change"}, out["held"])
                    self.assertEqual((path.is_dir(), fx.branch_sha()), (True, sha))
                else:  # the same >200-PR repository still releases a branch whose only Change closed
                    self.assertEqual(out["branches_deleted"], [{"branch": BRANCH, "sha": sha}])
                    self.assertEqual((out["held"], path.exists()), ([], False))
                spy.assert_never_forced_or_pruned(self)

    def test_a_branch_listing_that_reaches_its_limit_fails_closed(self) -> None:
        with _scratch() as (fx, spy):
            path, sha = fx.worktree()
            before = _snapshot(path)
            out, _gh = self._archive(fx, path, [_pr(n, "CLOSED", sha) for n in range(100, 0, -1)])
            self.assertEqual((out["removed"], out["detached"], out["branches_deleted"]), ([], [], []))
            self.assertIn({"worktree": None, "branch": BRANCH,
                           "reason": "not merged into base and no merged/closed Change"}, out["held"])
            self.assertEqual((_snapshot(path), fx.branch_sha()), (before, sha))
            spy.assert_never_forced_or_pruned(self)

    def test_ownership_is_reread_before_each_metadata_prune(self) -> None:
        for how in ("kanban vanished", "card claims it"):
            with self.subTest(how), _scratch() as (fx, spy):
                self._prune_while(fx, spy, how)
                spy.assert_never_forced_or_pruned(self)

    def _prune_while(self, fx: _Fixture, spy: _GitSpy, how: str) -> None:
        """Two dead owned registrations; right after the first is pruned, Kanban vanishes or a card claims the other."""
        from factonio.repos.worktrees import empty_cleanup, prune_owned_worktree_metadata

        dead = [fx.repo / ".worktrees" / "t_0e", fx.ws_root / "t_0f" / "review"]
        for p in dead:
            _git(fx.repo, "worktree", "add", "-q", "--detach", str(p), "main")
            shutil.rmtree(p)
        db, seen = Path(os.environ["HERMES_KANBAN_DB"]), {}

        def claim(first: str) -> None:
            (seen["second"],) = [p for p in dead if str(p) != first]
            if how == "kanban vanished":
                db.unlink()
            else:
                seen["card"] = _card(seen["second"])

        _after_first_prune(spy, claim)
        before = fx.admin_dirs()
        out = prune_owned_worktree_metadata(fx.repo, out=empty_cleanup())
        reason = "ownership could not be verified (Kanban unreadable)" if how == "kanban vanished" else \
            f"is the workspace of active card {seen['card']}"
        label = ".worktrees/t_0e" if seen["second"] == dead[0] else "kanban-workspaces/t_0f/review"
        self.assertEqual(out["held"], [{"worktree": label, "branch": None, "reason": reason}])
        self.assertEqual((len(out["pruned_metadata"]), out["errors"]), (1, []))
        (left,) = fx.admin_dirs()
        self.assertEqual(before - {left}, {out["pruned_metadata"][0]["admin"]})
        gitdir = (fx.repo / ".git" / "worktrees" / left / "gitdir").read_text(encoding="utf-8").strip()
        self.assertEqual(gitdir, f"{seen['second']}/.git")

    def test_a_dead_owned_registration_on_the_branch_is_pruned_before_landing(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        for sibling in (False, True):
            with self.subTest(sibling=sibling), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                _git(fx.repo, "merge", "-q", "--ff-only", BRANCH)
                if sibling:  # a live ignored-data worktree plus a dead Kanban review registration on the branch
                    (path / ".env").write_bytes(b"KEEP=1\n")
                    dead, label, admin = fx.ws_root / "t_0f" / "review", "kanban-workspaces/t_0f/review", "review"
                    _git(fx.repo, "worktree", "add", "-q", "--force", str(dead), BRANCH)
                else:
                    dead, label, admin = path, WT, "t_0a1b2c"
                shutil.rmtree(dead)
                land = {"trigger": "land", "delete_branch": True}
                out = housekeep_branch(str(fx.repo), BRANCH, sha, **land)
                self.assertEqual(out["pruned_metadata"], [{"worktree": label, "admin": admin}])
                self.assertEqual((out["branches_deleted"], out["held"], out["errors"], out["removed"]),
                                 ([{"branch": BRANCH, "sha": sha}], [], [], []))
                self.assertEqual([d["worktree"] for d in out["detached"]], [WT] if sibling else [])
                self.assertEqual((fx.branch_sha(), fx.admin_dirs()), ("", {"t_0a1b2c"} if sibling else set()))
                self.assertEqual(housekeep_branch(str(fx.repo), BRANCH, sha, **land), {k: [] for k in CLEANUP_KEYS})
                spy.assert_never_forced_or_pruned(self)

    def test_a_dead_owned_registration_on_an_archived_branch_is_pruned_before_the_sweep(self) -> None:
        from factonio.repos.worktrees import sweep_archived_cards

        with _scratch() as (fx, spy):
            path, sha = fx.worktree()
            _git(fx.repo, "merge", "-q", "--ff-only", BRANCH)
            shutil.rmtree(path)
            entry = {"path": str(fx.repo), "default_branch": "main", "repo": None}
            cards = [{"status": "archived", "workspace_path": str(path), "branch_name": BRANCH}]
            out = sweep_archived_cards(entry, cards)
            self.assertEqual(out["pruned_metadata"], [{"worktree": WT, "admin": "t_0a1b2c"}])
            self.assertEqual((out["branches_deleted"], out["held"], out["errors"]),
                             ([{"branch": BRANCH, "sha": sha}], [], []))
            self.assertEqual((fx.branch_sha(), fx.admin_dirs()), ("", set()))
            self.assertEqual(sweep_archived_cards(entry, cards), {k: [] for k in CLEANUP_KEYS})
            spy.assert_never_forced_or_pruned(self)

    def test_a_raising_prune_never_blocks_branch_housekeeping(self) -> None:
        from factonio.repos import worktree_housekeeping as engine
        from factonio.repos.worktrees import housekeep_branch

        with _scratch() as (fx, _spy):
            path, sha = fx.worktree()
            with mock.patch.object(engine, "prune_owned", side_effect=OSError("prune boom")):
                out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
            self.assertEqual(out["errors"], [{"worktree": None, "branch": None, "error": "OSError: prune boom"}])
            self.assertEqual((out["removed"], out["branches_deleted"]),
                             ([{"worktree": WT, "branch": BRANCH}], [{"branch": BRANCH, "sha": sha}]))
            self.assertFalse(path.exists())


def _dead(fx: _Fixture) -> dict[str, Path]:
    """Missing registrations: owned (``.worktrees`` and Kanban workspaces), manual, elsewhere, locked and active."""
    paths = {"owned": fx.repo / ".worktrees" / "t_0e", "review": fx.ws_root / "t_0f" / "review",
             "manual": fx.ws_root / "manual", "elsewhere": fx.home / "elsewhere",
             "locked": fx.ws_root / "t_1a" / "base", "active": fx.ws_root / "t_1b" / "base"}
    for name, path in paths.items():
        _git(fx.repo, "worktree", "add", "-q", "--detach", str(path), "main")
        if name == "locked":
            _git(fx.repo, "worktree", "lock", str(path))
        shutil.rmtree(path)
    _card(paths["active"])
    return paths


class TestTargetedMetadataPrune(unittest.TestCase):

    def test_only_unlocked_unowned_dead_owned_registrations_are_pruned(self) -> None:
        from factonio.repos.worktrees import empty_cleanup, prune_owned_worktree_metadata

        with _scratch() as (fx, spy):
            paths = _dead(fx)
            before = fx.admin_dirs()
            out = prune_owned_worktree_metadata(fx.repo, out=empty_cleanup())
            self.assertEqual(sorted(p["worktree"] for p in out["pruned_metadata"]),
                             [".worktrees/t_0e", "kanban-workspaces/t_0f/review"])
            self.assertEqual(sorted((h["worktree"], h["reason"]) for h in out["held"]),
                             [("kanban-workspaces/t_1a/base", "is locked"),
                              ("kanban-workspaces/t_1b/base", f"is the workspace of active card {_active(paths)}")])
            self.assertEqual(out["errors"], [])
            self.assertEqual(before - fx.admin_dirs(), {p["admin"] for p in out["pruned_metadata"]})
            self.assertEqual(prune_owned_worktree_metadata(fx.repo, out=empty_cleanup())["pruned_metadata"], [])
            spy.assert_never_forced_or_pruned(self)

    def test_unreadable_kanban_or_untrusted_admin_files_prune_nothing(self) -> None:
        from factonio.repos.worktrees import empty_cleanup, prune_owned_worktree_metadata

        with _scratch() as (fx, _spy):
            _dead(fx)
            before = fx.admin_dirs()
            out = prune_owned_worktree_metadata(fx.repo, kanban_db_path=fx.home / "missing.db", out=empty_cleanup())
            self.assertEqual(out["pruned_metadata"], [])
            self.assertEqual({h["reason"] for h in out["held"]} - {"is locked"},
                             {"ownership could not be verified (Kanban unreadable)"})
            admin = fx.repo / ".git" / "worktrees"
            for name in sorted(before):
                gitdir = admin / name / "gitdir"
                if "t_0e" in gitdir.read_text(encoding="utf-8"):
                    real = admin / name / "gitdir.real"
                    gitdir.rename(real)
                    gitdir.symlink_to(real)  # a symlinked gitdir file is never followed
            out = prune_owned_worktree_metadata(fx.repo, out=empty_cleanup())
            self.assertNotIn(".worktrees/t_0e", [p["worktree"] for p in out["pruned_metadata"]])
            self.assertEqual(len(fx.admin_dirs()), len(before) - 1)


def _active(paths: dict[str, Path]) -> str:
    from factonio.repos.worktrees import _active_cards, _resolve_kanban_db

    (card,) = [c for c in _active_cards(_resolve_kanban_db(None)) if c["workspace_path"] == str(paths["active"])]
    return str(card["id"])


class TestPruneSafeParity(unittest.TestCase):
    def test_owned_missing_registrations_are_safe_and_pruned_without_a_repo_wide_prune(self) -> None:
        from factonio.repos import audit_worktrees, prune_safe_worktrees

        with _scratch() as (fx, spy):
            paths = _dead(fx)
            buckets = {w["path"]: w["bucket"] for w in audit_worktrees(str(fx.repo), check_pr=False)["worktrees"]}
            self.assertEqual({k: buckets[str(p)] for k, p in paths.items()},
                             {"owned": "safe", "review": "safe", "manual": "review", "elsewhere": "review",
                              "locked": "review", "active": "hold-active-card"})
            before = fx.admin_dirs()
            res = prune_safe_worktrees(str(fx.repo), check_pr=False)
            self.assertEqual(sorted((r["path"], r["method"]) for r in res["removed"]),
                             sorted((str(paths[k]), "metadata prune") for k in ("owned", "review")))
            self.assertEqual(res["errors"], [])
            self.assertEqual(len(before - fx.admin_dirs()), 2)  # held manual / locked / active admin dirs remain
            spy.assert_never_forced_or_pruned(self)


class TestRetry2SafetyRegressions(unittest.TestCase):
    """Verification panel `vp_b16294744b` and review-thread regressions, each on a real scratch repository."""

    def _all_entrypoints(self, fx: _Fixture, path: Path, sha: str) -> dict[str, dict[str, Any]]:
        from factonio.repos.worktrees import (
            empty_cleanup, housekeep_branch, housekeep_card_exit, prune_owned_worktree_metadata, sweep_archived_cards,
        )

        entry = {"path": str(fx.repo), "default_branch": "main", "repo": None}
        return {"land": dict(housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)),
                "card_exit": dict(housekeep_card_exit({"status": "done", "workspace_path": str(path)})),
                "archive": dict(sweep_archived_cards(entry, [{"status": "archived", "workspace_path": str(path)}])),
                "prune": dict(prune_owned_worktree_metadata(fx.repo, out=empty_cleanup()))}

    def test_a_vanished_resolved_kanban_db_fails_closed_for_every_entrypoint(self) -> None:
        for how in ("env", "default"):
            with self.subTest(how), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                _git(path, "push", "-q", "origin", BRANCH)
                _git(fx.repo, "merge", "-q", "--ff-only", BRANCH)
                dead = fx.ws_root / "t_0e" / "review"
                _git(fx.repo, "worktree", "add", "-q", "--detach", str(dead), "main")
                shutil.rmtree(dead)
                db = Path(os.environ["HERMES_KANBAN_DB"])
                env = {"HERMES_KANBAN_DB": str(db)} if how == "env" else {}
                with mock.patch.dict(os.environ, env, clear=False):
                    if how == "default":
                        os.environ.pop("HERMES_KANBAN_DB")
                        from factonio.repos.worktree_cards import default_kanban_db_path

                        self.assertEqual(default_kanban_db_path(), db)  # the default resolution names this board
                    db.unlink()
                    before, admins = _snapshot(path), fx.admin_dirs()
                    outs = self._all_entrypoints(fx, path, sha)
                for name, out in outs.items():
                    self.assertEqual((out["removed"], out["detached"], out["pruned_metadata"], out["branches_deleted"]),
                                     ([], [], [], []), name)
                    self.assertIn("ownership could not be verified (Kanban unreadable)",
                                  {h["reason"] for h in out["held"]}, name)
                    self.assertEqual(out["errors"], [], name)
                self.assertEqual((_snapshot(path), fx.admin_dirs(), fx.branch_sha()), (before, admins, sha))
                spy.assert_never_forced_or_pruned(self)

    def test_registrations_below_an_active_managed_workspace_are_held(self) -> None:
        from factonio.repos import audit_worktrees, prune_safe_worktrees
        from factonio.repos.worktrees import empty_cleanup, prune_owned_worktree_metadata

        with _scratch() as (fx, spy):
            scratch_ws, dir_ws = fx.ws_root / "t_77", fx.repo / ".worktrees" / "t_55555555"
            dead = {"scratch": scratch_ws / "review", "dir": dir_ws / "sub", "other": fx.repo / ".worktrees" / "t_66"}
            for p in dead.values():
                _git(fx.repo, "worktree", "add", "-q", "--detach", str(p), "main")
                shutil.rmtree(p)
            cards = {"scratch": _card(scratch_ws, kind="scratch"), "dir": _card(dir_ws)}
            _card(fx.repo)  # a running Define card on the main checkout owns only the checkout itself
            audit = {w["path"]: w for w in audit_worktrees(str(fx.repo), check_pr=False)["worktrees"]}
            for name in ("scratch", "dir"):
                self.assertEqual((audit[str(dead[name])]["bucket"], audit[str(dead[name])]["active_card"]),
                                 ("hold-active-card", cards[name]), name)
            self.assertEqual(audit[str(dead["other"])]["bucket"], "safe")
            out = prune_owned_worktree_metadata(fx.repo, out=empty_cleanup())
            self.assertEqual([p["worktree"] for p in out["pruned_metadata"]], [".worktrees/t_66"])
            self.assertEqual(sorted(h["reason"] for h in out["held"]),
                             sorted(f"is the workspace of active card {cards[n]}" for n in ("scratch", "dir")))
            self.assertEqual(prune_safe_worktrees(str(fx.repo), check_pr=False)["removed"], [])
            self.assertEqual(len(fx.admin_dirs()), 2)
            spy.assert_never_forced_or_pruned(self)

    def test_card_exit_releases_only_the_exiting_cards_workspace(self) -> None:
        from factonio.repos.worktrees import housekeep_card_exit

        with _scratch() as (fx, spy):
            path, sha = fx.worktree()
            _git(path, "push", "-q", "origin", BRANCH)
            other = fx.repo / ".worktrees" / "t_0d"
            _git(fx.repo, "worktree", "add", "-q", "--force", str(other), BRANCH)
            admins = fx.admin_dirs()
            out = housekeep_card_exit({"status": "done", "workspace_path": str(path)})
            self.assertEqual((out["removed"], out["held"], out["errors"]), ([{"worktree": WT, "branch": BRANCH}], [], []))
            self.assertEqual((path.exists(), other.is_dir(), _git(other, "symbolic-ref", "HEAD")),
                             (False, True, f"refs/heads/{BRANCH}"))
            self.assertEqual(len(admins - fx.admin_dirs()), 1)
            plain = fx.ws_root / "t_0f"  # a non-git scratch workspace: nothing to do, no git error
            plain.mkdir()
            self.assertEqual(housekeep_card_exit({"status": "done", "workspace_path": str(plain)}),
                             {k: [] for k in CLEANUP_KEYS})
            spy.assert_never_forced_or_pruned(self)

    def test_setup_and_post_scope_failures_never_leak_host_paths(self) -> None:
        from factonio.repos import worktree_housekeeping as engine, worktree_ownership
        from factonio.repos.worktrees import empty_cleanup, housekeep_branch, prune_owned_worktree_metadata

        with _scratch() as (fx, _spy):
            _path, sha = fx.worktree()
            gone = fx.home / "gone"
            args: tuple[Any, ...] = (str(gone), gone, {"path": str(gone)})
            for arg in args:
                out = housekeep_branch(arg, BRANCH, sha, trigger="land", delete_branch=True)
                self.assertEqual([e["error"] for e in out["errors"]], ["OSError: the repository checkout is missing"])
            out = prune_owned_worktree_metadata(gone, out=empty_cleanup())
            self.assertEqual([e["error"] for e in out["errors"]], ["OSError: the repository checkout is missing"])
            boom = OSError(f"boom at {fx.repo}/.worktrees/t_0a1b2c and {fx.home}/kanban.db and {fx.home.parent}/x")
            with mock.patch.object(engine, "_housekeep", side_effect=boom):
                out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
            sink = empty_cleanup()
            with mock.patch.object(worktree_ownership, "_admin_entries", side_effect=boom):
                prune_owned_worktree_metadata(fx.repo, out=sink)
            for result in (out, sink):
                self.assertEqual(result["errors"], [{"worktree": None, "branch": None, "error":
                                 "OSError: boom at .worktrees/t_0a1b2c and <hermes-home>/kanban.db and ~/x"}])
                self.assertNotIn(str(fx.home.parent), json.dumps(result))

    def test_an_open_or_fork_change_never_counts_as_finished(self) -> None:
        from factonio.repos.worktrees import sweep_archived_cards

        for name, extra in (("open", {"number": 8, "state": "OPEN", "isCrossRepository": False}),
                            ("fork", None)):
            with self.subTest(name), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                closed = {"number": 7, "state": "CLOSED", "headRefName": BRANCH, "headRefOid": sha, "url": "u",
                          "isCrossRepository": name == "fork"}
                items = [closed] + ([{**closed, **extra}] if extra else [])
                entry = {"path": str(fx.repo), "default_branch": "main", "repo": "acme/app"}
                with mock.patch("factonio.repos._run_gh", _FakeGh(items)):
                    out = sweep_archived_cards(entry, [{"status": "archived", "workspace_path": str(path)}])
                self.assertEqual((out["removed"], out["branches_deleted"]), ([], []))
                self.assertIn({"worktree": WT, "branch": BRANCH,
                               "reason": "not merged into base and no merged/closed Change"}, out["held"])
                self.assertEqual((path.is_dir(), fx.branch_sha()), (True, sha))
                spy.assert_never_forced_or_pruned(self)

    def test_prune_safe_never_prunes_a_held_registration(self) -> None:
        from factonio.repos import prune_safe_worktrees, worktrees
        from factonio.repos.worktrees import empty_cleanup, prune_owned_worktree_metadata

        with _scratch() as (fx, spy):
            branch_owned, _ = fx.worktree(".worktrees/t_0e", "acme/t_0e-x")
            drift = fx.repo / ".worktrees" / "t_0f"
            _git(fx.repo, "worktree", "add", "-q", "--detach", str(drift), "main")
            safe = fx.ws_root / "t_1c" / "review"
            _git(fx.repo, "worktree", "add", "-q", "--detach", str(safe), "main")
            for p in (branch_owned, drift, safe):
                shutil.rmtree(p)
            owner = _card(fx.home / "elsewhere", branch="acme/t_0e-x")
            real = worktrees._recheck_before_removal

            def recheck(wt: dict[str, Any], main: Path, **kw: Any) -> Any:
                if wt["path"] == str(drift):
                    _card(drift)  # an active card claims it between the audit and the removal
                return real(wt, main, **kw)

            with mock.patch.object(worktrees, "_recheck_before_removal", recheck):
                res = prune_safe_worktrees(str(fx.repo), check_pr=False)
            self.assertEqual([r["path"] for r in res["removed"]], [str(safe)], res)
            held_paths = [h["path"] for h in res["held"]]
            self.assertIn(str(branch_owned), held_paths)
            self.assertIn(str(drift), held_paths)
            self.assertFalse(set(held_paths) & {r["path"] for r in res["removed"]})
            self.assertEqual(len(fx.admin_dirs()), 2)
            out = prune_owned_worktree_metadata(fx.repo, out=empty_cleanup())  # implicit pruning: branch-owned too
            self.assertIn({"worktree": ".worktrees/t_0e", "branch": None,
                           "reason": f"is the workspace of active card {owner}"}, out["held"])
            self.assertNotIn(".worktrees/t_0e", [p["worktree"] for p in out["pruned_metadata"]])
            spy.assert_never_forced_or_pruned(self)

    def test_an_audited_missing_registration_that_reappears_is_held_not_forced(self) -> None:
        from factonio.repos.worktree_prune import prune_single_candidate

        with _scratch() as (fx, spy):
            path, _sha = fx.worktree()
            held: list[tuple[Any, ...]] = []
            wt = {"path": str(path), "branch": BRANCH, "exists": False}
            attempted = prune_single_candidate(
                wt, fx.repo, lambda *_a: (None, [], None), db_path=None, db_required=True,
                hold=lambda *a: held.append(a), note_kanban_error=lambda _e: None, removed=[], errors=[],
                prune_missing=mock.Mock())
            self.assertFalse(attempted)
            self.assertEqual(held, [(wt, "review", "worktree changed since audit: its missing directory reappeared")])
            self.assertTrue(path.is_dir())
            spy.assert_never_forced_or_pruned(self)


def _racing_delete(real: Any, repo: Path, moved: str | None) -> Any:
    """A `_run_git` whose branch delete loses a race: the ref moves to ``moved`` first, or (``None``) it fails."""
    def run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if args[:1] == ["update-ref"] and "-d" in args:
            if moved is None:
                return subprocess.CompletedProcess(args, 1, "", "error: injected")
            _git(repo, "update-ref", f"refs/heads/{BRANCH}", moved)
        return real(args, **kw)

    return run


class TestRetry2BranchGuards(unittest.TestCase):
    def test_validation_precedes_any_git_probe(self) -> None:
        from factonio.repos import worktree_housekeeping as engine
        from factonio.repos.worktrees import housekeep_branch

        with _scratch() as (fx, _spy), mock.patch.object(engine, "_sha_pushed") as probe:
            out = housekeep_branch(str(fx.repo), BRANCH, "HEAD", trigger="card_exit", delete_branch=False)
            self.assertEqual(len(out["errors"]), 1)
            probe.assert_not_called()

    def test_path_only_calls_protect_the_default_branch(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        with _scratch() as (fx, _spy):
            sha = _git(fx.repo, "rev-parse", "main")
            _git(fx.repo, "branch", "acme/stack-rel", "main")
            _git(fx.repo, "update-ref", "refs/remotes/origin/acme/stack-rel", sha)
            _git(fx.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/acme/stack-rel")
            out = housekeep_branch(str(fx.repo), "acme/stack-rel", sha, trigger="land", delete_branch=True)
            self.assertEqual(out["held"], [{"worktree": None, "branch": "acme/stack-rel",
                                            "reason": "is the repository's base/default branch"}])
            _git(fx.repo, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
            _git(fx.repo, "checkout", "-q", "--detach")
            out = housekeep_branch(str(fx.repo), "acme/stack-rel", sha, trigger="land", delete_branch=True)
            self.assertEqual(out["held"][0]["reason"], "the repository's default branch could not be established")
            self.assertEqual(fx.branch_sha("acme/stack-rel"), sha)

    def test_a_symbolic_worker_ref_never_deletes_its_target(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        with _scratch() as (fx, _spy):
            _git(fx.repo, "branch", "side", "main")
            sha = _git(fx.repo, "rev-parse", "side")
            _git(fx.repo, "symbolic-ref", "refs/heads/acme/t_0f-sym", "refs/heads/side")
            out = housekeep_branch(str(fx.repo), "acme/t_0f-sym", sha, trigger="land", delete_branch=True)
            self.assertEqual((out["branches_deleted"], out["held"][0]["reason"]), ([], "is a symbolic ref"))
            self.assertEqual(fx.branch_sha("side"), sha)

    def test_a_detached_holder_is_reattached_when_the_branch_delete_does_not_commit(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        for race in ("fails", "moves"):
            with self.subTest(race), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                (path / ".env").write_bytes(b"KEEP=1\n")
                before, moved = _snapshot(path), _git(fx.repo, "rev-parse", "main")
                spy.real = _racing_delete(spy.real, fx.repo, moved if race == "moves" else None)
                out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
                self.assertEqual((out["detached"], out["branches_deleted"], _snapshot(path)), ([], [], before))
                (kept,) = [h for h in out["held"] if h["worktree"] == WT]
                if race == "fails":
                    self.assertEqual(kept["reason"], "holds ignored data outside regenerable paths; kept with its "
                                                     "branch (the branch delete did not commit)")
                    self.assertEqual((_git(path, "symbolic-ref", "HEAD"), fx.branch_sha()), (f"refs/heads/{BRANCH}", sha))
                else:
                    self.assertTrue(kept["reason"].startswith(f"left detached at {sha[:12]}, its branch was kept"))
                    self.assertEqual((_git(path, "rev-parse", "HEAD"), fx.branch_sha()), (sha, moved))


def _raising_git(real: Any, args_match: Any, exc: BaseException, *, run_first: bool = False) -> Any:
    """A `_run_git` raising ``exc`` on the git call ``args_match`` accepts (after really running it with
    ``run_first``); every other git call is real."""
    def run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if args_match(args):
            if run_first:
                real(args, **kw)
            raise exc
        return real(args, **kw)

    return run


def _branch_delete(args: list[str]) -> bool:
    return args[:2] == ["update-ref", "--no-deref"] and "-d" in args


def _head_detach(args: list[str]) -> bool:
    return args[:2] == ["update-ref", "--no-deref"] and "HEAD" in args and "-d" not in args


class TestRetry3ExceptionSafeReconciliation(unittest.TestCase):
    def test_a_raising_branch_delete_still_reattaches_the_detached_holder(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        for name in ("timeout", "oserror"):
            with self.subTest(name), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                (path / ".env").write_bytes(b"KEEP=1\n")
                before = _snapshot(path)
                exc: BaseException = subprocess.TimeoutExpired(["git", "update-ref"], 120) if name == "timeout" \
                    else OSError(f"spawn failed in {fx.repo}")
                spy.real = _raising_git(spy.real, _branch_delete, exc)
                out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
                self.assertEqual((out["detached"], out["branches_deleted"], _snapshot(path)), ([], [], before))
                self.assertEqual(out["held"], [{"worktree": WT, "branch": BRANCH, "reason":
                                 "holds ignored data outside regenerable paths; kept with its branch (the branch "
                                 "delete did not commit)"}])
                (err,) = out["errors"]
                self.assertEqual((err["worktree"], err["branch"]), (None, BRANCH))
                self.assertTrue(err["error"].startswith("TimeoutExpired: " if name == "timeout" else
                                                        "OSError: spawn failed in <checkout>"), err)
                self.assertNotIn(str(fx.home), json.dumps(out))
                self.assertEqual((_git(path, "symbolic-ref", "HEAD"), fx.branch_sha()), (f"refs/heads/{BRANCH}", sha))

    def test_a_raising_detach_blocks_the_branch_delete_and_is_undone(self) -> None:
        from factonio.repos.worktrees import housekeep_branch

        for run_first in (True, False):
            with self.subTest(run_first=run_first), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                (path / ".env").write_bytes(b"KEEP=1\n")
                before = _snapshot(path)
                spy.real = _raising_git(spy.real, _head_detach, subprocess.TimeoutExpired(["git"], 120),
                                        run_first=run_first)
                out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
                self.assertEqual((out["detached"], out["branches_deleted"], _snapshot(path)), ([], [], before))
                self.assertEqual([(e["worktree"], e["error"][:16]) for e in out["errors"]], [(WT, "TimeoutExpired: ")])
                self.assertEqual(out["held"], [{"worktree": None, "branch": BRANCH,
                                                "reason": "a holder's detach raised; the branch is kept"}])
                self.assertEqual((_git(path, "symbolic-ref", "HEAD"), fx.branch_sha()), (f"refs/heads/{BRANCH}", sha))

    def test_a_raising_reconciliation_is_reported_per_holder(self) -> None:
        from factonio.repos import worktree_housekeeping as engine
        from factonio.repos.worktrees import housekeep_branch

        with _scratch() as (fx, spy):
            path, sha = fx.worktree()
            (path / ".env").write_bytes(b"KEEP=1\n")
            spy.real = _raising_git(spy.real, _branch_delete, OSError("delete boom"))
            with mock.patch.object(engine, "reattach_head", side_effect=OSError("reattach boom")):
                out = housekeep_branch(str(fx.repo), BRANCH, sha, trigger="land", delete_branch=True)
            self.assertEqual([(e["worktree"], e["error"]) for e in out["errors"]],
                             [(None, "OSError: delete boom"), (WT, "OSError: reattach boom")])
            self.assertEqual([d["worktree"] for d in out["detached"]], [WT])  # honestly still detached
            self.assertEqual((_git(path, "rev-parse", "HEAD"), fx.branch_sha()), (sha, sha))

    def test_a_raising_metadata_prune_never_stops_the_others(self) -> None:
        from factonio.repos import worktree_ownership
        from factonio.repos.worktrees import empty_cleanup, prune_owned_worktree_metadata

        with _scratch() as (fx, _spy):
            _dead(fx)
            real = worktree_ownership._prune_registration
            calls: list[str] = []

            def flaky(main: Path, admin: dict[str, Any]) -> Any:
                calls.append(admin["worktree"])
                if len(calls) == 1:
                    raise subprocess.TimeoutExpired(["git"], 120)
                return real(main, admin)

            with mock.patch.object(worktree_ownership, "_prune_registration", flaky):
                out = prune_owned_worktree_metadata(fx.repo, out=empty_cleanup())
            self.assertEqual((len(calls), len(out["pruned_metadata"]), len(out["errors"])), (2, 1, 1))
            self.assertTrue(out["errors"][0]["error"].startswith("TimeoutExpired: "))


class TestRetry3QualifiedBaseRefs(unittest.TestCase):
    def test_a_qualified_base_ref_protects_its_local_branch_and_worktrees(self) -> None:
        from factonio.repos.worktrees import sweep_archived_cards

        stack = "acme/stack-01"
        for base_ref in (f"refs/heads/{stack}", f"origin/{stack}", f"refs/remotes/origin/{stack}"):
            with self.subTest(base_ref), _scratch() as (fx, spy):
                path, sha = fx.worktree(".worktrees/t_0a", stack)
                _git(fx.repo, "update-ref", f"refs/remotes/origin/{stack}", sha)  # no push: the origin lacks it
                entry = {"path": str(fx.repo), "default_branch": "main", "repo": None}
                cards = [{"status": "archived", "workspace_path": str(path), "branch_name": stack}]
                out = sweep_archived_cards(entry, cards, base_ref=base_ref)
                self.assertEqual((out["removed"], out["detached"], out["branches_deleted"], out["errors"]),
                                 ([], [], [], []))
                base = "is the repository's base/default branch"
                self.assertEqual(out["held"], [{"worktree": ".worktrees/t_0a", "branch": stack, "reason": base},
                                               {"worktree": None, "branch": stack, "reason": base}])
                self.assertEqual((path.is_dir(), fx.branch_sha(stack)), (True, sha))
                spy.assert_never_forced_or_pruned(self)

    def test_local_branch_names_strips_every_qualified_spelling(self) -> None:
        from factonio.repos.worktree_cards import local_branch_names

        b = "acme/stack-01"
        for ref in (b, f"refs/heads/{b}", f"heads/{b}", f"origin/{b}", f"refs/remotes/origin/{b}",
                    f"remotes/up/{b}", f"refs/remotes/up/{b}", f"fork/x/{b}"):
            self.assertIn(b, local_branch_names(ref, ("origin", "fork/x")), ref)
        self.assertNotIn(b, local_branch_names(f"up/{b}"))  # not a configured remote: a local branch name
        self.assertEqual((local_branch_names(""), local_branch_names(None)), (frozenset(), frozenset()))


def _gl_mr(iid: int, state: str, sha: str | None, **extra: Any) -> dict[str, Any]:
    return {"iid": iid, "state": state, "source_branch": BRANCH, "target_branch": "main", "sha": sha,
            "diff_refs": {"head_sha": sha}, "source_project_id": 11, "target_project_id": 11, "web_url": "u", **extra}


class TestGitLabFinishedChanges(unittest.TestCase):
    """The archive sweep reads every GitLab MR state through the real adapter (only its `_paged` transport is faked)."""

    def _sweep(self, fx: _Fixture, path: Path, mrs: list[dict[str, Any]]) -> dict[str, Any]:
        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.repos import add_repo
        from factonio.repos.worktrees import sweep_archived_cards

        entry = add_repo("https://gitlab.com/grp/app", local_path=str(fx.repo), clone=False,
                         inspect_remote=False)["repo"]
        calls: list[tuple[str, dict[str, str]]] = []

        def paged(_self: Any, _repo: Any, api_path: str, query: dict[str, str], **_kw: Any) -> list[dict[str, Any]]:
            calls.append((api_path, dict(query)))
            return mrs

        with mock.patch.object(GitLabForgeAdapter, "_paged", paged), \
                mock.patch("factonio.repos._run_gh", side_effect=AssertionError("gh")):
            out = dict(sweep_archived_cards(entry, [{"status": "archived", "workspace_path": str(path)}]))
        self.assertEqual(calls, [("/merge_requests", {"state": "all"})])
        self.assertEqual(out["errors"], [])
        return out

    def test_closed_or_squash_merged_mr_at_the_exact_sha_releases(self) -> None:
        for state in ("closed", "merged"):
            with self.subTest(state), _scratch() as (fx, spy):
                path, sha = fx.worktree()
                _commit(fx.repo, {"work.txt": "squashed\n"}, "squash")  # base never contains the MR head
                self.assertNotEqual(_git(fx.repo, "merge-base", "main", sha), sha)
                out = self._sweep(fx, path, [_gl_mr(7, state, sha.upper())])
                self.assertEqual(out["removed"], [{"worktree": WT, "branch": BRANCH}])
                self.assertEqual(out["branches_deleted"], [{"branch": BRANCH, "sha": sha}])
                self.assertEqual((path.exists(), fx.branch_sha()), (False, ""))
                spy.assert_never_forced_or_pruned(self)

    def test_an_overflowing_mr_listing_fails_closed(self) -> None:
        from factonio.adapters.forges.common import ForgeError
        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.repos import add_repo
        from factonio.repos.worktree_remote import finished_change_heads
        from factonio.repos.worktrees import sweep_archived_cards

        with _scratch() as (fx, spy):
            path, sha = fx.worktree()
            entry = add_repo("https://gitlab.com/grp/app", local_path=str(fx.repo), clone=False,
                             inspect_remote=False)["repo"]
            with mock.patch.object(GitLabForgeAdapter, "_paged", side_effect=ForgeError("exceeds 50 pages")):
                heads, err = finished_change_heads(entry["repo"], [BRANCH])
                out = sweep_archived_cards(entry, [{"status": "archived", "workspace_path": str(path)}])
            self.assertEqual((heads, err), ({}, "change listing failed: exceeds 50 pages"))
            self.assertEqual((out["removed"], out["branches_deleted"]), ([], []))
            self.assertEqual((path.is_dir(), fx.branch_sha()), (True, sha))
            spy.assert_never_forced_or_pruned(self)

    def test_open_stale_fork_or_unauthoritative_mrs_hold(self) -> None:
        cases: dict[str, Any] = {
            "open wins": lambda sha, old: [_gl_mr(7, "closed", sha), _gl_mr(8, "opened", sha)],
            "locked": lambda sha, old: [_gl_mr(7, "closed", sha), _gl_mr(8, "locked", sha)],
            "stale": lambda sha, old: [_gl_mr(7, "closed", old), _gl_mr(8, "merged", old)],
            "fork": lambda sha, old: [_gl_mr(7, "closed", sha, source_project_id=12)],
            "no ids": lambda sha, old: [_gl_mr(7, "merged", sha, source_project_id=None)],
            "bool id": lambda sha, old: [_gl_mr(7, "merged", sha, source_project_id=True, target_project_id=True)],
            "no sha": lambda sha, old: [_gl_mr(7, "closed", None)],
            "short sha": lambda sha, old: [_gl_mr(7, "closed", sha[:12])],
            "sha disagrees": lambda sha, old: [{**_gl_mr(7, "closed", sha), "diff_refs": {"head_sha": old}}],
        }
        for name, mrs in cases.items():
            with self.subTest(name), _scratch() as (fx, spy):
                path, old = fx.worktree()
                sha = _commit(path, {"more.txt": "newer\n"}, "more")
                out = self._sweep(fx, path, mrs(sha, old))
                self.assertEqual((out["removed"], out["detached"], out["branches_deleted"]), ([], [], []))
                self.assertIn({"worktree": WT, "branch": BRANCH,
                               "reason": "not merged into base and no merged/closed Change"}, out["held"])
                self.assertEqual((path.is_dir(), fx.branch_sha()), (True, sha))
                spy.assert_never_forced_or_pruned(self)


def _exit_card(path: Path | str, *, status: str = "done", assignee: str = "factonio", title: str = "[build] x",
               skill: str = "factonio:build") -> str:
    """A real Kanban card in ``status`` (``done`` / ``archived`` / ``running``) whose workspace is ``path``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        tid = kb.create_task(conn, title=title, body="b", assignee=assignee, tenant="t-hk", skills=[skill],
                             workspace_kind="dir", workspace_path=str(path))  # "worktree" makes Hermes remove it
        if status in ("done", "archived"):
            assert kb.complete_task(conn, tid, summary="s", force=True, fire_lifecycle_hook=False)
        if status == "archived":
            assert kb.archive_task(conn, tid)
        return tid


def _fire(hook: str, tid: str, assignee: str | None = "factonio") -> Any:
    from factonio.repos import worktree_hooks

    return getattr(worktree_hooks, hook)(task_id=tid, board="default", assignee=assignee, run_id=None, summary="s")


def _trail_bytes() -> bytes | None:
    from factonio.trail import trail_db_path

    db = trail_db_path()
    return db.read_bytes() if db.exists() else None


def _register_repo(fx: _Fixture) -> None:
    from factonio.repos import add_repo

    add_repo("acme/app", local_path=str(fx.repo), clone=False, inspect_remote=False)


# A Build worker completing its own card from inside its workspace (Hermes fires `kanban_task_completed` in-process).
WORKER = """import os
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
with connect_closing() as conn:
    ok = kb.complete_task(conn, os.environ["HERMES_KANBAN_TASK"], summary="done", force=True)
print("completed" if ok else "refused", "workspace-present" if os.path.isdir(os.getcwd()) else "workspace-gone")
"""


def _registered_paths(fx: _Fixture) -> set[str]:
    """Every linked worktree path git still registers (live or missing), realpath-normalized."""
    listing = _git(fx.repo, "worktree", "list", "--porcelain", "-z").split("\0")
    paths = {os.path.realpath(r[len("worktree "):]) for r in listing if r.startswith("worktree ")}
    return paths - {os.path.realpath(fx.repo)}


@contextlib.contextmanager
def _pinned_cli() -> Iterator[tuple[_Fixture, Any]]:
    """A Factonio-enabled HERMES_HOME whose Kanban DB and workspaces root are pinned OUTSIDE it (Hermes's explicit
    ``board="default"`` hook payload resolves to ``<HERMES_HOME>/kanban.db`` unless the hook honors the pin), plus
    ``run(*argv)``: a real ``python -m hermes_cli.main`` (or ``python -c``) subprocess without inherited ``HERMES_*``."""
    with isolated_hermes_home() as home, _git_env():
        pinned = home.parent / "pinned"
        (pinned / "ws").mkdir(parents=True)
        (home / "plugins").mkdir()
        (home / "plugins" / "factonio").symlink_to(PLUGIN_ROOT)
        (home / "config.yaml").write_text("plugins:\n  enabled: [factonio]\nsecurity:\n  allow_lazy_installs: false\n",
                                          encoding="utf-8")
        pins = {"HERMES_KANBAN_DB": str(pinned / "board.db"), "HERMES_KANBAN_WORKSPACES_ROOT": str(pinned / "ws")}
        with mock.patch.dict(os.environ, pins):
            fx = _Fixture(home)

            def run(*argv: str, module: bool = True, cwd: Path | None = None,
                    **extra: str) -> subprocess.CompletedProcess[str]:
                env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
                env.update(HERMES_HOME=str(home), HERMES_DISABLE_LAZY_INSTALLS="1", PYTHONDONTWRITEBYTECODE="1",
                           **pins, **extra)
                head = (sys.executable, "-m", "hermes_cli.main") if module else (sys.executable,)
                return subprocess.run([*head, *argv], env=env, cwd=cwd or fx.home, capture_output=True, text=True,
                                      timeout=300, check=False)

            yield fx, run
            assert not (home / "kanban.db").exists(), "the pinned board must be the only one"


class TestCardExitHooks(unittest.TestCase):
    """`kanban_task_completed` / `on_kanban_worker_exited` on real git repos and a real isolated Kanban board."""

    def _pushed(self, fx: _Fixture, rel: str = WT, branch: str = BRANCH) -> tuple[Path, str]:
        path, sha = fx.worktree(rel, branch)
        _git(path, "push", "-q", "origin", branch)
        return path, sha

    def test_register_wires_both_card_exit_hooks(self) -> None:
        import factonio
        from factonio.repos import worktree_hooks

        ctx = mock.MagicMock()
        factonio._register_worktree_hooks(ctx)
        self.assertEqual({c.args[0]: c.args[1] for c in ctx.register_hook.call_args_list},
                         {"kanban_task_completed": worktree_hooks.on_task_completed,
                          "on_kanban_worker_exited": worktree_hooks.on_worker_exited})

    def test_foreign_or_unknown_cards_are_ignored(self) -> None:
        with _scratch() as (fx, spy):
            _register_repo(fx)
            path, sha = self._pushed(fx)
            _dead(fx)
            admins, trail = fx.admin_dirs(), _trail_bytes()
            other = _exit_card(path, assignee="someone")
            mine = _exit_card(path)
            spy.calls.clear()
            for hook in ("on_task_completed", "on_worker_exited"):
                for tid, assignee in ((other, "someone"), (other, "factonio"), (mine, None), (mine, "someone"),
                                      ("t_missing", "factonio")):
                    with self.subTest(hook, tid=tid, assignee=assignee):
                        self.assertIsNone(_fire(hook, tid, assignee))
            self.assertEqual((path.is_dir(), fx.admin_dirs(), fx.branch_sha(), _trail_bytes()),
                             (True, admins, sha, trail))
            self.assertEqual(spy.calls, [])

    def test_non_build_card_prunes_registered_checkouts_but_keeps_the_workspace(self) -> None:
        for title, skill in (("[verify:code] x", "factonio:verify-code"), ("[define] x", "factonio:define")):
            with self.subTest(skill), _scratch() as (fx, spy):
                _register_repo(fx)
                path, sha = self._pushed(fx)
                _dead(fx)
                out = _fire("on_task_completed", _exit_card(path, title=title, skill=skill))
                self.assertEqual(sorted(p["worktree"] for p in out["pruned_metadata"]),
                                 [".worktrees/t_0e", "kanban-workspaces/t_0f/review"])
                self.assertEqual((out["removed"], out["errors"]), ([], []))
                self.assertEqual((path.is_dir(), fx.branch_sha()), (True, sha))
                spy.assert_never_forced_or_pruned(self)

    def test_terminal_build_card_removes_its_pushed_clean_workspace_idempotently(self) -> None:
        for status in ("done", "archived"):
            with self.subTest(status), _scratch() as (fx, spy):  # repo deliberately NOT registered
                path, sha = self._pushed(fx)
                _dead(fx)
                tid = _exit_card(path, status=status)
                self.assertNotEqual(tid, path.name)
                trail = _trail_bytes()
                with self.assertLogs("factonio.worktree_hooks", "INFO") as logs:
                    out = _fire("on_task_completed", tid)
                self.assertEqual(set(out), CLEANUP_KEYS)
                self.assertEqual((out["removed"], out["branches_deleted"], out["errors"]),
                                 ([{"worktree": WT, "branch": BRANCH}], [], []))
                self.assertEqual(sorted(p["worktree"] for p in out["pruned_metadata"]),
                                 [".worktrees/t_0e", "kanban-workspaces/t_0f/review"])
                self.assertEqual((path.exists(), fx.branch_sha()), (False, sha))
                self.assertEqual(len(logs.output), 1)
                self.assertIn(f"kanban_task_completed {tid}: removed=1 pruned_metadata=2", logs.output[0])
                again = _fire("on_worker_exited", tid)
                self.assertEqual((again["removed"], again["pruned_metadata"], again["errors"]), ([], [], []))
                self.assertEqual(_trail_bytes(), trail)
                spy.assert_never_forced_or_pruned(self)

    def test_removal_is_deferred_inside_the_cards_own_worker(self) -> None:
        from factonio.repos import worktree_hooks

        with _scratch() as (fx, spy), mock.patch.object(worktree_hooks.atexit, "register") as register, \
                mock.patch.object(worktree_hooks, "_DEFERRED", set()):
            path, sha = self._pushed(fx)
            tid = _exit_card(path)
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": tid}), \
                    self.assertLogs("factonio.worktree_hooks", "INFO") as logs:
                outs = [_fire("on_task_completed", tid), _fire("on_task_completed", tid)]
            for out in outs:
                self.assertEqual((out["removed"], out["errors"], path.is_dir()), ([], [], True))
            self.assertIn("(workspace deferred to worker exit)", logs.output[0])
            self.assertEqual(register.call_count, 1)  # one-shot per card and board
            callback, *args = register.call_args.args
            with contextlib.chdir(path):
                callback(*args)  # the process exit: leaves the worktree first, then releases it
                self.assertEqual(Path.cwd().resolve(), fx.repo.resolve())
            self.assertEqual((path.exists(), fx.branch_sha()), (False, sha))
            callback(*args)  # idempotent
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_other"}):
                out = _fire("on_worker_exited", tid)
            self.assertEqual((out["removed"], out["errors"]), ([], []))
            spy.assert_never_forced_or_pruned(self)

    def test_hook_board_resolves_the_pinned_kanban_db(self) -> None:
        from factonio.repos import worktree_hooks

        with mock.patch.dict(os.environ, {"HERMES_KANBAN_DB": " /pin/k.db "}), \
                mock.patch.object(worktree_hooks, "current_board", return_value="default"):
            for board in ("default", None, ""):
                self.assertEqual(worktree_hooks._resolve_hook_board(board), (None, Path("/pin/k.db")))
            self.assertEqual(worktree_hooks._resolve_hook_board("other"), ("other", None))
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_DB": " "}):
            self.assertEqual(worktree_hooks._resolve_hook_board("default"), ("default", None))

    def test_real_cli_completion_honors_pinned_kanban_db_and_workspaces_root(self) -> None:
        with _pinned_cli() as (fx, run):
            _register_repo(fx)
            path, sha = self._pushed(fx)
            dead = _dead(fx)
            created = run("kanban", "create", "[build] x", "--assignee", "factonio", "--skill", "factonio:build",
                          "--tenant", "t-hk", "--workspace", f"dir:{path}", "--json")
            tid = json.loads(created.stdout)["id"]
            done = run("kanban", "complete", tid, "--summary", "done")
            self.assertEqual(done.returncode, 0, done.stderr[-2000:])
            self.assertEqual((path.exists(), fx.branch_sha()), (False, sha))
            kept = {k: str(p) for k, p in dead.items() if k not in ("owned", "review")}
            self.assertEqual(_registered_paths(fx), set(kept.values()))

    def test_self_completing_worker_releases_its_workspace_after_exit(self) -> None:
        with _pinned_cli() as (fx, run):
            path, sha = self._pushed(fx)
            tid = _exit_card(path, status="running")
            proc = run("-c", WORKER, module=False, cwd=path, HERMES_KANBAN_TASK=tid)
            self.assertEqual((proc.returncode, proc.stdout.split()), (0, ["completed", "workspace-present"]),
                             proc.stderr[-2000:])
            self.assertEqual((path.exists(), fx.branch_sha()), (False, sha))
            self.assertNotIn(str(path), _registered_paths(fx))

    def test_held_workspaces_are_untouched(self) -> None:
        def unpushed(fx: _Fixture) -> Path:
            return fx.worktree()[0]

        def ignored_data(fx: _Fixture) -> Path:
            path = self._pushed(fx)[0]
            (path / ".env").write_text("SECRET=1\n", encoding="utf-8")
            return path

        def dirty(fx: _Fixture) -> Path:
            path = self._pushed(fx)[0]
            (path / "work.txt").write_text("edited\n", encoding="utf-8")
            return path

        def locked(fx: _Fixture) -> Path:
            path = self._pushed(fx)[0]
            _git(fx.repo, "worktree", "lock", str(path))
            return path

        def active(fx: _Fixture) -> Path:
            path = self._pushed(fx)[0]
            _exit_card(path, status="running")
            return path

        for prepare in (unpushed, ignored_data, dirty, locked, active):
            with self.subTest(prepare.__name__), _scratch() as (fx, spy):
                path = prepare(fx)
                tid = _exit_card(path)
                before, admins, sha = _snapshot(path), fx.admin_dirs(), fx.branch_sha()
                out = _fire("on_worker_exited", tid)
                self.assertEqual((out["removed"], out["detached"], out["errors"]), ([], [], []))
                self.assertEqual([h["worktree"] for h in out["held"]], [WT])
                self.assertEqual((_snapshot(path), fx.admin_dirs(), fx.branch_sha()), (before, admins, sha))
                self.assertEqual(_git(path, "symbolic-ref", "HEAD"), f"refs/heads/{BRANCH}")
                spy.assert_never_forced_or_pruned(self)
        with _scratch() as (fx, _spy):  # the exiting card itself still active: nothing to release
            path = self._pushed(fx)[0]
            out = _fire("on_worker_exited", _exit_card(path, status="running"))
            self.assertEqual((out["removed"], out["held"], path.is_dir()), ([], [], True))

    def test_every_failure_is_swallowed_logged_and_writes_no_trail_row(self) -> None:
        from factonio.repos import worktree_hooks

        boom = mock.Mock(side_effect=RuntimeError("boom"))
        with _scratch() as (fx, _spy):
            _register_repo(fx)
            path, sha = self._pushed(fx)
            tid = _exit_card(path)
            trail = _trail_bytes()

            def swallowed(target: str) -> None:
                with self.subTest(target), mock.patch.object(worktree_hooks, target, boom), \
                        self.assertLogs("factonio.worktree_hooks", "WARNING") as logs:
                    for hook in ("on_task_completed", "on_worker_exited"):
                        self.assertIsNone(_fire(hook, tid))
                    self.assertEqual(logs.output, [f"WARNING:factonio.worktree_hooks:factonio worktree housekeeping "
                                                   f"{e} skipped: RuntimeError"
                                                   for e in ("kanban_task_completed", "on_kanban_worker_exited")])

            for target in ("open_kanban_ro", "housekeep_card_exit"):
                swallowed(target)
                self.assertEqual((path.is_dir(), fx.branch_sha()), (True, sha))
            with mock.patch.object(worktree_hooks, "list_repos", boom):  # registry failure: card exit still runs
                out = _fire("on_task_completed", tid)
            self.assertEqual(out["errors"], [{"worktree": None, "branch": None, "error": "registry: RuntimeError"}])
            self.assertEqual((out["removed"], path.exists()), ([{"worktree": WT, "branch": BRANCH}], False))
            swallowed("prune_owned_worktree_metadata")
            self.assertEqual(_trail_bytes(), trail)


if __name__ == "__main__":
    unittest.main()
