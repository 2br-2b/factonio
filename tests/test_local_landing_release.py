"""Local-forge landing releases the landed branch's managed Build worktree, then deletes the branch.

A deleting local landing removes a clean, unlocked, unowned ``.worktrees/t_<hex>`` worktree (re-judged live right
before removal), or only detaches one whose sole local data is non-regenerable ignored files, and compare-and-deletes
the branch while the base still contains the landing; it holds the branch with a specific reason and every byte
otherwise. Also covers the Build-title squash subject and crash-replay of an interrupted release.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import _cli, _commit, _git, _git_env, seed_local_verification
from tests.test_local_and_ghes_repos import _local_git, _NoGh

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


def _build_run(repo: str, branch: str, title: Any, *, phase: str = "build", status: str = "done") -> str:
    """A Build card for ``repo@branch`` whose (``done``) run metadata carries ``pr_title`` ``title``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        task_id = kb.create_task(conn, title=f"[build] {branch}", body="b", assignee="factonio", tenant="t-pub")
        if status == "done":
            meta = {"phase": phase, "repo": repo, "branch": branch, "pr_title": title, "head_sha": "a" * 40}
            assert kb.complete_task(conn, task_id, summary="built", metadata=meta), task_id
    return task_id


def _untracked(_repo: Path, path: Path) -> str:
    for name in ("b.txt", "a/c.txt"):
        (path / name).parent.mkdir(exist_ok=True)
        (path / name).write_text("scratch\n", encoding="utf-8")
    return "has 2 untracked file(s), e.g. a/c.txt"


def _status_nested_repo(_repo: Path, path: Path) -> str:
    with _git_env():
        _git(path, "init", "-q", "vendor")
    return f"contains nested repository {path.resolve() / 'vendor'}"


class TestLocalLandingReleasesBuildWorktree(unittest.TestCase):
    """A deleting local landing removes the branch's clean, managed ``.worktrees/t_<hex>`` Build worktree before the
    compare-and-delete of the branch, holds the branch (untouched worktree) otherwise, and squashes / merges under the
    latest completed Build run's ``pr_title``."""

    WT = ".worktrees/t_0a1b2c"

    def _fixture(self, home: Path, wt: str = WT) -> tuple[Path, Path, str]:
        from factonio.repos import add_repo

        repo = _local_git(home, branch="main")
        (repo / ".git" / "info" / "exclude").write_text(".worktrees/\n", encoding="utf-8")
        path = repo / wt
        with _git_env():
            _git(repo, "worktree", "add", "-q", "-b", "feat/x", str(path), "main")
            sha = _commit(path, {"x.txt": "x\n"}, "wip commit")
        add_repo("local/app", local_path=str(repo))
        seed_local_verification("local/app", "feat/x", sha, "main")
        return repo, path, sha

    def _land(self, sha: str, **kw: Any) -> dict[str, Any]:
        from factonio.repos import land_change

        with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()):
            return land_change("local-app", "feat/x", expected_head_sha=sha, workstream="t-pub", **kw)

    def _branch(self, repo: Path) -> str:
        return _git(repo, "for-each-ref", "--format=%(objectname)", "refs/heads/feat/x").strip()

    def _snapshot(self, path: Path) -> dict[str, bytes]:
        return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*"))
                if p.is_file() and ".git" not in p.relative_to(path).parts[:1]}

    def test_clean_managed_worktree_is_removed_and_the_build_title_is_the_squash_subject(self):
        from tests._repo_fixtures import _trail_rows

        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._fixture(home)
            _build_run("local/app", "feat/x", "  feat: older title ")
            _build_run("local/app", "feat/x", "feat: add x  ")
            _build_run("local/app", "feat/x", "feat: still running", status="running")
            out = self._land(sha)
            self.assertEqual((out["ok"], out["merged"], out["error"]), (True, True, None), out)
            self.assertFalse(path.exists())
            self.assertNotIn(str(path), _git(repo, "worktree", "list", "--porcelain"))
            self.assertEqual(self._branch(repo), "")
            self.assertEqual(_git(repo, "log", "-1", "--format=%s", "main").strip(), "feat: add x")
            (row,) = _trail_rows("land_change")
            self.assertEqual((row["evidence"]["delete_branch"], row["evidence"]["merged"]), (True, True))

    def test_held_worktrees_keep_branch_and_files_byte_identical(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        def dirty(_repo: Path, path: Path) -> str:
            (path / "notes.txt").write_text("scratch\n", encoding="utf-8")
            (path / "x.txt").write_text("edited\n", encoding="utf-8")
            (path / "y.txt").write_text("new\n", encoding="utf-8")
            return "has 1 uncommitted tracked change(s), e.g. x.txt"


        def deep_nested_repo(_repo: Path, path: Path) -> str:
            (path / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
            with _git_env():
                _git(path, "add", ".gitignore")
                _git(path, "commit", "-q", "--amend", "--no-edit")
                nested = path / "node_modules" / "private"
                nested.mkdir(parents=True)
                _git(nested, "init", "-q")
                _commit(nested, {"index.js": "x\n"}, "private history")
            return f"contains nested repository {path.resolve() / 'node_modules' / 'private'}"

        def locked(repo: Path, path: Path) -> str:
            _git(repo, "worktree", "lock", "--reason", "busy", str(path))
            return "is locked"

        def hidden_edit(flag: str) -> Any:
            def prepare(_repo: Path, path: Path) -> str:  # status and `git worktree remove` both skip this edit
                _git(path, "update-index", flag, "x.txt")
                (path / "x.txt").write_text("valuable uncommitted local work\n", encoding="utf-8")
                self.assertEqual(_git(path, "status", "--porcelain"), "")
                return "has index entries hidden from git status (assume-unchanged or skip-worktree)"
            return prepare

        def active_card(_repo: Path, path: Path) -> str:
            with connect_closing() as conn:
                card = kb.create_task(conn, title="[build] busy", body="b", assignee="factonio", tenant="t-pub",
                                      workspace_kind="dir", workspace_path=str(path))
            return f"is the workspace of active card {card}"

        cases = [("tracked beats untracked", self.WT, dirty), ("untracked", self.WT, _untracked),
                 ("nested repo listed by status", self.WT, _status_nested_repo),
                 ("ignored nested repo at depth 2", self.WT, deep_nested_repo), ("locked", self.WT, locked),
                 ("active card", self.WT, active_card),
                 ("assume-unchanged edit", self.WT, hidden_edit("--assume-unchanged")),
                 ("skip-worktree edit", self.WT, hidden_edit("--skip-worktree")),
                 ("unmanaged name", ".worktrees/feature", None), ("outside .worktrees", "../elsewhere", None)]
        for label, wt, prepare in cases:
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, sha = self._fixture(home, wt)
                reason = prepare(repo, path) if prepare else "is not a managed .worktrees/<task> worktree"
                sha = _git(path, "rev-parse", "HEAD").strip()
                if prepare is deep_nested_repo:  # amended HEAD needs fresh verification
                    seed_local_verification("local/app", "feat/x", sha, "main")
                before = self._snapshot(path)
                out = self._land(sha)
                self.assertEqual((out["ok"], out["merged"]), (True, True), out)
                self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree "
                                                f"'{path.resolve()}' {reason}")
                self.assertEqual(self._branch(repo), sha)
                self.assertEqual(self._snapshot(path), before)

    def test_ignored_bare_repo_or_unlistable_dir_holds_the_worktree(self):
        def bare_repo(path: Path) -> None:
            bare = path / "node_modules" / "private.git"
            _git(path, "init", "-q", "--bare", str(bare))
            commit = _git(bare, "commit-tree", "4b825dc642cb6eb9a060e54bf8d69288fbee4904", "-m", "private history")
            _git(bare, "update-ref", "refs/heads/main", commit)

        def sealed_dir(path: Path) -> None:
            sealed = path / "node_modules" / "sealed"
            sealed.mkdir(parents=True)
            (sealed / "data").write_text("x\n", encoding="utf-8")
            sealed.chmod(0)

        cases = [("ignored bare repo", bare_repo)]
        if os.geteuid() != 0:  # root lists a mode-000 directory
            cases.append(("unlistable ignored dir", sealed_dir))
        for label, prepare in cases:
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, _ = self._fixture(home)
                with _git_env():
                    _commit(path, {".gitignore": "node_modules/\n"}, "ignore node_modules")
                    prepare(path)
                sha = _git(path, "rev-parse", "HEAD").strip()
                seed_local_verification("local/app", "feat/x", sha, "main")
                before = self._snapshot(path)
                sealed = path / "node_modules" / "sealed"
                try:
                    out = self._land(sha)
                    after = self._snapshot(path)
                finally:
                    if sealed.is_dir():
                        sealed.chmod(0o700)
                self.assertEqual((out["ok"], out["merged"]), (True, True), out)
                why = f"contains nested repository {path.resolve() / 'node_modules' / 'private.git'}" \
                    if prepare is bare_repo else f"cannot inspect {sealed.resolve()} for nested repositories"
                self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree '{path.resolve()}' {why}")
                self.assertEqual(self._branch(repo), sha)
                self.assertEqual(_git(repo, "show", "main:.gitignore"), "node_modules/")
                self.assertEqual(after, before)
                if prepare is bare_repo:
                    log = _git(path / "node_modules" / "private.git", "log", "--format=%s", "main")
                    self.assertEqual(log, "private history")
                else:
                    self.assertEqual((sealed / "data").read_text(encoding="utf-8"), "x\n")

    def test_tracked_edits_hidden_from_git_status_hold_the_worktree(self):
        """Edits `git status` and `git worktree remove` miss (stat-cache config, a same-size rewrite with restored
        mtime inside the cached ctime's second, a clean filter) hold the worktree; bytes checkout recreates release."""
        def rewrite(path: Path, data: str, *, backdate: bool = True) -> None:
            f = path / "x.txt"
            if backdate:  # a settled (non-racy) index entry whose ctime is cached right now
                st = f.stat()
                os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))
                _git(path, "update-index", "--refresh")
            st = f.stat()
            f.write_text(data, encoding="utf-8")
            os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))

        def stat_cache(path: Path) -> str:
            _git(path, "config", "core.trustctime", "false")
            _git(path, "config", "core.checkStat", "minimal")
            rewrite(path, "valuable\n")
            self.assertEqual(_git(path, "status", "--porcelain"), "")
            return "valuable\n"

        def racy_ctime(path: Path) -> str:
            rewrite(path, "valuable\n")
            return "valuable\n"

        def clean_filter(path: Path) -> str:
            _git(path, "config", "filter.lower.clean", "tr A-Z a-z")
            _commit(path, {".gitattributes": "x.txt filter=lower\n", "x.txt": "hello\n"}, "lower")
            rewrite(path, "HELLO\n", backdate=False)
            self.assertEqual(_git(path, "status", "--porcelain"), "")
            return "HELLO\n"

        def recreatable_checkout(path: Path) -> None:  # eol=crlf, an executable and a symlink release
            (path / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (path / "run.sh").chmod(0o755)
            (path / "link").symlink_to("x.txt")
            _commit(path, {".gitattributes": "*.txt text eol=crlf\n", "x.txt": "a\nb\n"}, "crlf")
            (path / "x.txt").unlink()
            _git(path, "checkout", "--", "x.txt")
            self.assertEqual((path / "x.txt").read_bytes(), b"a\r\nb\r\n")

        for label, prepare in [("stat cache", stat_cache), ("racy ctime", racy_ctime),
                               ("clean filter", clean_filter), ("recreatable checkout", recreatable_checkout)]:
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, _ = self._fixture(home)
                with _git_env():
                    _commit(path, {"x.txt": "original\n"}, "original")
                    kept = prepare(path)
                    sha = _git(path, "rev-parse", "HEAD").strip()
                    seed_local_verification("local/app", "feat/x", sha, "main")
                out = self._land(sha)
                self.assertEqual((out["ok"], out["merged"]), (True, True), out)
                if kept is None:
                    self.assertEqual(out["error"], None)
                    self.assertFalse(path.exists())
                    self.assertEqual(self._branch(repo), "")
                    continue
                self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree "
                                                f"'{path.resolve()}' has tracked edits hidden from git status")
                self.assertEqual((path / "x.txt").read_text(encoding="utf-8"), kept)
                self.assertEqual(self._branch(repo), sha)

    def test_many_recreatable_checkouts_release_unless_one_hides_an_edit(self):
        """Every raw-vs-blob mismatch is re-checked against checkout bytes (more than one batch of 300 CRLF files):
        a clean checkout releases, one edit hidden from `git status` anywhere in it holds."""
        names = [f"f{i:03}.txt" for i in range(300)]

        def stat_cache_edit(path: Path, name: str) -> bytes:  # same size, restored mtime, stat cache trusted
            _git(path, "config", "core.trustctime", "false")
            _git(path, "config", "core.checkStat", "minimal")
            f = path / name
            st = f.stat()
            os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))
            _git(path, "update-index", "--refresh")
            st = f.stat()
            f.write_bytes(f"EDIT\r\n{name}\r\n".encode())
            os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
            return f.read_bytes()

        for label, edited in [("clean", None), ("first batch edit", names[0]), ("last batch edit", names[-1])]:
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, _ = self._fixture(home)
                with _git_env():
                    _commit(path, {".gitattributes": "*.txt text eol=crlf\n",
                                   **{n: f"line\n{n}\n" for n in names}}, "crlf")
                    for n in names:
                        (path / n).unlink()
                    _git(path, "checkout", "--", ".")
                    self.assertEqual((path / names[0]).read_bytes(), b"line\r\nf000.txt\r\n")
                    kept = stat_cache_edit(path, edited) if edited else None
                    self.assertEqual(_git(path, "status", "--porcelain"), "")
                    sha = _git(path, "rev-parse", "HEAD").strip()
                    seed_local_verification("local/app", "feat/x", sha, "main")
                out = self._land(sha)
                self.assertEqual((out["ok"], out["merged"]), (True, True), out)
                if kept is None:
                    self.assertEqual(out["error"], None)
                    self.assertFalse(path.exists())
                    self.assertEqual(self._branch(repo), "")
                    continue
                self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree "
                                                f"'{path.resolve()}' has tracked edits hidden from git status")
                self.assertEqual((path / str(edited)).read_bytes(), kept)
                self.assertEqual(self._branch(repo), sha)

    def test_files_appearing_after_the_first_scan_hold_the_worktree(self):
        from factonio.repos import worktrees

        real_owners = worktrees._release_owners

        def owners_then_write(holders: Any, *args: Any) -> Any:
            (Path(holders[0]["path"]) / ".env").write_text("SECRET=1\n", encoding="utf-8")
            return real_owners(holders, *args)

        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._fixture(home)
            with mock.patch.object(worktrees, "_release_owners", owners_then_write):
                out = self._land(sha)
            self.assertEqual((out["ok"], out["merged"]), (True, True), out)
            self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree "
                                            f"'{path.resolve()}' has 1 untracked file(s), e.g. .env")
            self.assertEqual((path / ".env").read_text(encoding="utf-8"), "SECRET=1\n")
            self.assertEqual(self._branch(repo), sha)

    def test_release_warning_joins_an_adapter_landing_problem(self):
        with isolated_hermes_home(stores=True) as home:
            _repo, path, sha = self._fixture(home)
            (path / "notes.txt").write_text("scratch\n", encoding="utf-8")
            with mock.patch("factonio.adapters.forges.local._sync_checkout", return_value="sync failed"):
                out = self._land(sha)
            self.assertEqual((out["ok"], out["merged"]), (True, True), out)
            self.assertEqual(out["error"], f"landed, but sync failed; branch 'feat/x' was kept: worktree "
                                            f"'{path.resolve()}' has 1 untracked file(s), e.g. notes.txt")

    def test_keep_branch_never_touches_worktrees_and_titles_fall_back(self):
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._fixture(home)
            _build_run("local/app", "feat/x", "feat: multi\nline")
            out = self._land(sha, delete_branch=False, method="merge")
            self.assertEqual((out["ok"], out["merged"], out["error"]), (True, True, None), out)
            self.assertTrue(path.is_dir())
            self.assertEqual(self._branch(repo), sha)
            self.assertEqual(_git(repo, "log", "-1", "--format=%s", "main").strip(), "Merge branch 'feat/x'")

    def test_uninitialized_gitlink_with_local_files_holds_and_an_empty_one_releases(self):
        def unique_file(sub: Path) -> None:
            (sub / "unique.txt").write_bytes(b"only copy\x00\xff\n")

        def file_in_place(sub: Path) -> None:
            sub.rmdir()
            sub.write_text("not a directory\n", encoding="utf-8")

        for label, prepare, why in (("empty", None, ""),
                                    ("unique local file", unique_file, "has tracked edits hidden from git status"),
                                    ("file in place", file_in_place, "has 1 uncommitted tracked change(s), e.g. sub")):
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, sha = self._fixture(home)
                with _git_env():  # an uninitialized submodule: a gitlink entry and its (empty) directory, no .git
                    _git(path, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
                    _git(path, "commit", "-q", "-m", "add uninitialized submodule")
                (path / "sub").mkdir()
                if prepare:
                    prepare(path / "sub")
                sha = _git(path, "rev-parse", "HEAD").strip()
                seed_local_verification("local/app", "feat/x", sha, "main")
                before = self._snapshot(path)
                out = self._land(sha)
                self.assertEqual((out["ok"], out["merged"]), (True, True), out)
                if prepare is None:
                    self.assertIsNone(out["error"], out)
                    self.assertFalse(path.exists())
                    self.assertEqual(self._branch(repo), "")
                    continue
                self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree "
                                                f"'{path.resolve()}' {why}")
                self.assertEqual(self._branch(repo), sha)
                self.assertEqual(self._snapshot(path), before)
                if prepare is unique_file:
                    self.assertEqual((path / "sub" / "unique.txt").read_bytes(), b"only copy\x00\xff\n")

    def test_release_is_idempotent_and_fails_closed_on_wrong_head_or_unreadable_kanban(self):
        from factonio.config.config import get_repo
        from factonio.repos.worktrees import release_local_branch

        with isolated_hermes_home() as home:
            repo, path, sha = self._fixture(home)
            entry = get_repo("local-app")
            assert entry is not None
            other = "c" * 40
            with _git_env():
                _git(repo, "merge", "-q", "--ff-only", "feat/x")  # landed: main contains sha
                self.assertEqual(release_local_branch(entry, "feat/x", other, base_branch="main", landed_sha=sha),
                                 (f"branch 'feat/x' was kept: worktree '{path.resolve()}' is not at {other[:12]}", []))
                bad_db = home / "kanban-dir"
                bad_db.mkdir()
                self.assertEqual(release_local_branch(entry, "feat/x", sha, base_branch="main", kanban_db_path=bad_db),
                                 (f"branch 'feat/x' was kept: worktree '{path.resolve()}' ownership could not be "
                                  "verified (Kanban unreadable)", []))
                dangling = home / "dangling-kanban.db"
                dangling.symlink_to(home / "nowhere.db")
                with mock.patch("factonio.repos.worktrees._default_kanban_db_path", return_value=dangling):
                    self.assertEqual(release_local_branch(entry, "feat/x", sha, base_branch="main"),
                                     (f"branch 'feat/x' was kept: worktree '{path.resolve()}' ownership could not "
                                      "be verified (Kanban unreadable)", []))
                _git(repo, "branch", "old", "main~1")
                for base, why in (("feat/x", "base branch 'feat/x' is not another branch"),
                                  (None, "base_branch must be a non-empty branch name; got None"),
                                  ("old", f"'old' no longer contains {sha[:12]}"),
                                  ("gone", f"could not confirm 'gone' contains {sha[:12]}: ")):
                    self.assertTrue((release_local_branch(entry, "feat/x", sha, base_branch=base)[0] or "")
                                    .startswith(f"branch 'feat/x' was kept: {why}"), base)
                self.assertTrue(path.is_dir())
                self.assertEqual(self._branch(repo), sha)
                _git(repo, "worktree", "remove", str(path))  # crash after removal, before branch deletion
                self.assertEqual(release_local_branch(entry, "feat/x", sha, base_branch="main"), (None, []))
                self.assertEqual(self._branch(repo), "")
                self.assertEqual(release_local_branch(entry, "feat/x", sha, base_branch="main"), (None, []))  # gone
                _git(repo, "branch", "feat/x", "main~1")
                moved, _ = release_local_branch(entry, "feat/x", sha, base_branch="main")
            self.assertIn("branch 'feat/x' was kept: HEAD drift", moved or "")
            self.assertEqual(self._branch(repo), _git(repo, "rev-parse", "main~1").strip())

    def test_release_refuses_invalid_inputs_before_any_git_call(self):
        from factonio.config.config import get_repo
        from factonio.repos import worktrees
        from factonio.repos.worktrees import release_local_branch

        with isolated_hermes_home() as home:
            repo, path, sha = self._fixture(home)
            entry = get_repo("local-app")
            assert entry is not None
            ok: dict[str, Any] = {"branch": "feat/x", "sha": sha, "base_branch": "main", "landed_sha": None}
            cases = [({"sha": "HEAD"}, "sha must be a full"), ({"sha": sha[:12]}, "sha must be a full"),
                     ({"sha": f" {sha}"}, "sha must be a full"), ({"landed_sha": "HEAD"}, "landed_sha must be a full"),
                     ({"landed_sha": sha + "\n"}, "landed_sha must be a full"),
                     ({"branch": "HEAD"}, "branch 'HEAD' is not a valid local branch name"),
                     ({"branch": "main~1"}, "branch 'main~1' is not a valid local branch name"),
                     ({"branch": "-x"}, "branch must not start with"),
                     ({"branch": "x\x1b[31m"}, "branch must not contain control characters"),
                     ({"base_branch": None}, "base_branch must be a non-empty branch name"),
                     ({"base_branch": "@"}, "base_branch '@' is not a valid local branch name"),
                     ({"base_branch": "main^"}, "base_branch 'main^' is not a valid local branch name"),
                     ({"base_branch": "a b"}, "base_branch must not contain whitespace")]
            untouchable = mock.Mock(side_effect=AssertionError("git called"))
            with mock.patch.object(worktrees, "run_git_ro", untouchable), \
                    mock.patch.object(worktrees, "run_git", untouchable), \
                    mock.patch.object(worktrees, "entry_checkout", untouchable):
                for over, why in cases:
                    args = {**ok, **over}
                    out, notes = release_local_branch(entry, args["branch"], args["sha"],
                                                      base_branch=args["base_branch"], landed_sha=args["landed_sha"])
                    self.assertEqual(notes, [])
                    kept = f"branch {args['branch']!r} was kept: "
                    self.assertTrue((out or "").startswith(kept + why), (over, out))
            untouchable.assert_not_called()
            self.assertTrue(path.is_dir())
            self.assertEqual(self._branch(repo), sha)

    def test_unreadable_mode_000_kanban_refuses_cleanly_through_the_cli(self):
        from factonio.foundation.store_kanban import resolve_kanban_db_path

        if os.geteuid() == 0:
            self.skipTest("root reads mode-000 files")
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._fixture(home)
            main = _git(repo, "rev-parse", "main").strip()
            db = resolve_kanban_db_path()
            db.chmod(0o000)
            try:
                with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()):
                    code, out, err = _cli()("--json", "land-change", "local-app", "feat/x", "--expected-head-sha", sha,
                                            "--workstream", "t-pub")
            finally:
                db.chmod(0o600)
            self.assertNotIn("Traceback", out + err)
            res = json.loads(out)
            self.assertEqual((code, res["ok"], res["merged"], res["refused"]), (1, False, False, True), res)
            self.assertEqual(res["error"], "kanban.db is unreadable or corrupt; refusing to land any Change until "
                                           "Factonio's kanban.db is restored")
            self.assertEqual((_git(repo, "rev-parse", "main").strip(), self._branch(repo)), (main, sha))
            self.assertTrue(path.is_dir())

    def test_changes_after_the_first_scan_are_re_read_live_before_removal(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio.foundation.store_kanban import resolve_kanban_db_path

        def detach_and_commit(_repo: Path, path: Path, sha: str) -> str:
            with _git_env():
                _git(path, "checkout", "-q", "--detach")
                _commit(path, {"new.txt": "new work\n"}, "detached work")
            return f"is not at {sha[:12]}"

        def commit_on_branch(_repo: Path, path: Path, sha: str) -> str:
            with _git_env():
                _commit(path, {"new.txt": "new work\n"}, "more work")
            return f"is not at {sha[:12]}"

        def lock(repo: Path, path: Path, _sha: str) -> str:
            _git(repo, "worktree", "lock", "--reason", "busy", str(path))
            return "is locked"

        def bind_card(_repo: Path, path: Path, _sha: str) -> str:
            with connect_closing() as conn:
                card = kb.create_task(conn, title="[build] late", body="b", assignee="factonio", tenant="t-pub",
                                      workspace_kind="dir", workspace_path=str(path))
            return f"is the workspace of active card {card}"

        def unreadable_kanban(_repo: Path, _path: Path, _sha: str) -> str:
            resolve_kanban_db_path().chmod(0o000)
            return "ownership could not be verified (Kanban unreadable)"

        def bind_card_then_vanish_kanban(repo: Path, path: Path, sha: str) -> str:
            bind_card(repo, path, sha)
            db = resolve_kanban_db_path()
            db.rename(db.with_name("kanban.saved"))
            return "ownership could not be verified (Kanban unreadable)"

        def hide_edit(_repo: Path, path: Path, _sha: str) -> str:
            _git(path, "update-index", "--skip-worktree", "x.txt")
            (path / "x.txt").write_text("valuable uncommitted local work\n", encoding="utf-8")
            return "has index entries hidden from git status (assume-unchanged or skip-worktree)"

        for change in (detach_and_commit, commit_on_branch, lock, bind_card, unreadable_kanban,
                       bind_card_then_vanish_kanban, hide_edit):
            if change is unreadable_kanban and os.geteuid() == 0:
                continue
            with self.subTest(change.__name__), isolated_hermes_home(stores=True) as home:
                self._assert_held_after_first_scan(home, change)

    def test_head_moving_during_the_live_recheck_holds_the_worktree(self):
        def detach_and_commit(_repo: Path, path: Path, sha: str) -> str:
            with _git_env():
                _git(path, "checkout", "-q", "--detach")
                _commit(path, {"new.txt": "new work\n"}, "detached work")
            return f"is not at {sha[:12]}"

        def lock(repo: Path, path: Path, _sha: str) -> str:
            _git(repo, "worktree", "lock", "--reason", "busy", str(path))
            return "is locked"

        for change in (detach_and_commit, lock):  # after the live cleanliness scan, right before the removal
            with self.subTest(change.__name__), isolated_hermes_home(stores=True) as home:
                self._assert_held_after_first_scan(home, change, call=2)

    def test_base_moving_off_the_landing_before_deletion_keeps_the_branch(self):
        from factonio import repos

        real_run_git = repos._run_git
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._fixture(home)

            def remove_then_rewind(args: list[str], **kw: Any) -> Any:
                proc = real_run_git(args, **kw)
                if args[:2] == ["worktree", "remove"]:
                    real_run_git(["update-ref", "refs/heads/main", "main~1"], cwd=repo)
                return proc

            with mock.patch.object(repos, "_run_git", side_effect=remove_then_rewind):
                out = self._land(sha, method="merge")
            self.assertEqual((out["ok"], out["merged"]), (True, True), out)
            self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: 'main' no longer contains "
                                           f"{out['landed_sha'][:12]}")
            self.assertFalse(path.exists())
            self.assertEqual(self._branch(repo), sha)

    def test_inherited_git_location_variables_never_redirect_the_release(self):
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._fixture(home)
            other = _local_git(home, "other", branch="main")
            with _git_env():
                _git(other, "worktree", "add", "-q", "-b", "feat/x", str(other / self.WT), "main")
            before = _git(other, "worktree", "list", "--porcelain")
            hook_env = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                        "GIT_INDEX_FILE": str(other / ".git" / "index")}
            with mock.patch.dict(os.environ, hook_env):
                out = self._land(sha)
            self.assertEqual((out["ok"], out["merged"], out["error"]), (True, True, None), out)
            self.assertFalse(path.exists())
            self.assertEqual(self._branch(repo), "")
            self.assertEqual(_git(other, "worktree", "list", "--porcelain"), before)
            self.assertTrue((other / self.WT).is_dir())

    def test_landing_a_branch_onto_itself_is_refused_before_the_merged_shortcut(self):
        from factonio.repos import land_change

        with isolated_hermes_home(stores=True) as home:
            repo, path, _sha = self._fixture(home)
            main = _git(repo, "rev-parse", "main").strip()
            seed_local_verification("local/app", "main", main, "main")
            with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()):
                out = land_change("local-app", "main", expected_head_sha=main, workstream="t-pub")
            self.assertEqual((out["ok"], out["merged"], out["refused"], out["error"]),
                             (False, False, True, "cannot land 'main' onto itself"), out)
            self.assertEqual(_git(repo, "rev-parse", "main").strip(), main)
            self.assertTrue(path.is_dir())

    def test_filtered_files_are_compared_with_checkout_bytes_even_when_their_raw_hash_matches(self):
        for label, edit, held in [("smudged as checked out", None, False),
                                  ("edited back to the stored blob", b"lower\n", True)]:
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, sha = self._fixture(home)
                with _git_env():
                    _git(path, "config", "filter.upper.clean", "tr A-Z a-z")
                    _git(path, "config", "filter.upper.smudge", "tr a-z A-Z")
                    _commit(path, {".gitattributes": "*.up filter=upper\n", "a.up": "lower\n"}, "filtered")
                    (path / "a.up").unlink()
                    _git(path, "checkout", "--", "a.up")
                    self.assertEqual((path / "a.up").read_bytes(), b"LOWER\n")
                    if edit is not None:
                        (path / "a.up").write_bytes(edit)
                    self.assertEqual(_git(path, "status", "--porcelain"), "")
                    sha = _git(path, "rev-parse", "HEAD").strip()
                    seed_local_verification("local/app", "feat/x", sha, "main")
                before = self._snapshot(path)
                out = self._land(sha)
                self.assertEqual((out["ok"], out["merged"]), (True, True), out)
                if not held:
                    self.assertEqual(out["error"], None)
                    self.assertFalse(path.exists())
                    continue
                self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree "
                                                f"'{path.resolve()}' has tracked edits hidden from git status")
                self.assertEqual(self._snapshot(path), before)
                self.assertEqual(self._branch(repo), sha)

    def test_tracked_files_are_hashed_and_compared_in_bounded_chunks(self):
        from factonio.repos import worktrees

        with tempfile.TemporaryDirectory() as tmp:
            big, same, tail = Path(tmp) / "big", Path(tmp) / "same", Path(tmp) / "tail"
            data = bytes(range(256)) * 800 + b"end"
            big.write_bytes(data)
            same.write_bytes(data)
            tail.write_bytes(data[:-1] + b"E")
            want = _git(Path(tmp), "hash-object", "--no-filters", str(big)).strip()
            with mock.patch.object(worktrees, "_READ_CHUNK", 7):
                self.assertEqual(worktrees._tracked_oid(big, "100644", "sha1"), want)
                self.assertIsNone(worktrees._tracked_oid(big, "100755", "sha1"))
                self.assertTrue(worktrees._same_as_checkout(big, "100644", same))
                self.assertFalse(worktrees._same_as_checkout(big, "100644", tail))
                self.assertFalse(worktrees._same_as_checkout(big, "100644", Path(tmp) / "missing"))

    def _assert_held_after_first_scan(self, home: Path, change: Any, call: int = 1) -> None:
        """``change(repo, path, sha)`` runs once, right after the ``call``-th Kanban ownership query (1: the first
        porcelain snapshot's, 2: the live recheck's, after its cleanliness scan), and returns the hold reason the
        live pre-removal recheck must report (touching nothing)."""
        from factonio.foundation.store_kanban import resolve_kanban_db_path
        from factonio.repos import worktrees

        real_owners = worktrees._release_owners
        repo, path, sha = self._fixture(home)
        seen: dict[str, Any] = {}
        calls: list[int] = []

        def owners_then_change(holders: Any, *args: Any) -> Any:
            owners = real_owners(holders, *args)
            calls.append(1)
            if len(calls) == call:
                seen["reason"] = change(repo, path, sha)
                seen["files"] = self._snapshot(path)
                seen["head"] = _git(path, "rev-parse", "HEAD").strip()
            return owners

        try:
            with mock.patch.object(worktrees, "_release_owners", owners_then_change):
                out = self._land(sha)
        finally:
            if resolve_kanban_db_path().exists():
                resolve_kanban_db_path().chmod(0o600)
        self.assertEqual((out["ok"], out["merged"]), (True, True), out)
        self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: worktree '{path.resolve()}' "
                                       f"{seen['reason']}")
        self.assertEqual(self._snapshot(path), seen["files"])
        self.assertEqual(_git(path, "rev-parse", "HEAD").strip(), seen["head"])
        self.assertIn(str(path.resolve()), _git(repo, "worktree", "list", "--porcelain"))
        self.assertNotEqual(self._branch(repo), "")

    def test_replay_after_a_crash_before_branch_deletion_finishes_the_release(self):
        from factonio.adapters.forges import local as local_forge
        from factonio.foundation.ports import ForgeError
        from tests._repo_fixtures import _trail_rows

        for method, diverged, later_main_commit in (("squash", False, False), ("squash", True, True),
                                                     ("merge", False, False), ("merge", True, False),
                                                     ("rebase", False, False), ("rebase", True, True)):
            with self.subTest(method=method, diverged=diverged), isolated_hermes_home(stores=True) as home:
                repo, path, sha = self._fixture(home)
                if diverged:
                    with _git_env():
                        _commit(repo, {"main.txt": "main\n"}, "main moves on")
                with mock.patch.object(local_forge, "_delete_branch", side_effect=ForgeError("interrupted")):
                    first = self._land(sha, method=method)
                self.assertEqual((first["ok"], first["merged"]), (True, True), first)
                self.assertEqual(first["error"], "landed, but branch 'feat/x' was kept: interrupted")
                self.assertFalse(path.exists())
                self.assertEqual(self._branch(repo), sha)
                if later_main_commit:
                    with _git_env():
                        _commit(repo, {"later.txt": "later\n"}, "later work on main")
                main = _git(repo, "rev-parse", "main").strip()
                again = self._land(sha, method=method)
                self.assertEqual((again["ok"], again["merged"], again["refused"], again["error"]),
                                 (True, True, False, None), again)
                self.assertEqual(_git(repo, "rev-parse", "main").strip(), main)  # no duplicate landing commit
                self.assertEqual(self._branch(repo), "")
                self.assertEqual([r["evidence"]["merged"] for r in _trail_rows("land_change")], [True, True])

    def test_replay_still_refuses_a_moved_missing_or_conflicting_branch(self):
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._fixture(home)
            with _git_env():
                _commit(repo, {"x.txt": "conflicting main\n"}, "main conflicts")
            main = _git(repo, "rev-parse", "main").strip()
            conflict = self._land(sha, method="squash")
            self.assertEqual((conflict["ok"], conflict["merged"], conflict["refused"]), (False, False, True), conflict)
            self.assertEqual((_git(repo, "rev-parse", "main").strip(), self._branch(repo)), (main, sha))
            self.assertTrue(path.is_dir())
            with _git_env():
                moved = _commit(path, {"y.txt": "y\n"}, "moved on")
            drift = self._land(sha, method="squash")
            self.assertEqual((drift["ok"], drift["merged"]), (False, False), drift)
            self.assertIn("HEAD mismatch", drift["error"])
            self.assertEqual((_git(repo, "rev-parse", "main").strip(), self._branch(repo)), (main, moved))
            _git(repo, "worktree", "remove", str(path))
            _git(repo, "branch", "-D", "feat/x")
            gone = self._land(sha, method="squash")
            self.assertEqual((gone["ok"], gone["merged"]), (False, False), gone)
            self.assertEqual(_git(repo, "rev-parse", "main").strip(), main)

    def _ignore_and_fill(self, path: Path, ignore: str, files: dict[str, str], manifest: Any = None) -> str:
        """Commit ``.gitignore`` (and ``.factonio/harness.json`` when ``manifest`` is given: a dict as JSON, else the
        raw text), write the ignored ``files``, re-seed verification and return the new HEAD."""
        tracked = {".gitignore": ignore}
        if manifest is not None:
            tracked[".factonio/harness.json"] = manifest if isinstance(manifest, str) else json.dumps(manifest)
        with _git_env():
            sha = _commit(path, tracked, "ignore local data")
        for rel, data in files.items():
            (path / rel).parent.mkdir(parents=True, exist_ok=True)
            (path / rel).write_text(data, encoding="utf-8")
        seed_local_verification("local/app", "feat/x", sha, "main")
        return sha

    def _assert_detached(self, repo: Path, path: Path, sha: str, out: dict[str, Any], detail: str,
                         before: dict[str, bytes]) -> None:
        self.assertEqual((out["ok"], out["merged"], out["error"]), (True, True, None), out)
        self.assertEqual(out["release_notes"], [f"worktree '{path.resolve()}' was kept, detached at {sha[:12]}: it "
                                                f"holds {detail}"])
        self.assertEqual(self._snapshot(path), before)  # nothing deleted, ignored data intact
        self.assertEqual(_git(path, "symbolic-ref", "-q", "HEAD", check=False), "")
        self.assertEqual(_git(path, "rev-parse", "HEAD"), sha)
        self.assertIn("factonio: release landed branch feat/x", _git(path, "reflog", "-1", "HEAD"))
        self.assertIn(f"worktree {path.resolve()}\nHEAD {sha}\ndetached", _git(repo, "worktree", "list", "--porcelain"))
        self.assertEqual(self._branch(repo), "")

    def test_non_regenerable_ignored_files_detach_the_worktree_and_delete_the_branch(self):
        with isolated_hermes_home(stores=True) as home:
            repo, path, _ = self._fixture(home)
            sha = self._ignore_and_fill(path, ".env\n*.log\n__pycache__/\n", {
                ".env": "SECRET=1\n", "logs/a.log": "x\n", "logs/b.log": "y\n", "__pycache__/m.pyc": "c\n"})
            before = self._snapshot(path)
            out = self._land(sha)
            self._assert_detached(repo, path, sha, out,
                                  "3 ignored file(s) outside regenerable paths, e.g. .env", before)

    def test_manifest_regenerable_dirs_are_removable_only_through_real_directories(self):
        v3 = {"schema_version": 3, "regenerable_dirs": ["out", "gen/cache"]}
        ignore = "out/\ngen/cache/\n.env\n"
        regen = {"out/app.bin": "b\n", "gen/cache/k/v.txt": "v\n"}
        for label, manifest, extra, detail in [
            ("v3 regenerable dirs", v3, {}, None),
            ("plus local data", v3, {".env": "S=1\n"}, "1 ignored file(s) outside regenerable paths, e.g. .env"),
            ("no manifest", None, {}, "2 ignored file(s) outside regenerable paths, e.g. gen/cache/"),
            ("v2 manifest", {**v3, "schema_version": 2}, {},
             "2 ignored file(s) outside regenerable paths, e.g. gen/cache/"),
            ("invalid declaration", {**v3, "regenerable_dirs": "out"}, {},
             "2 ignored file(s) outside regenerable paths, e.g. gen/cache/"),
            ("unparsable manifest", "{not json", {}, "2 ignored file(s) outside regenerable paths, e.g. gen/cache/"),
        ]:
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, _ = self._fixture(home)
                sha = self._ignore_and_fill(path, ignore, {**regen, **extra}, manifest)
                before = self._snapshot(path)
                out = self._land(sha)
                if detail:
                    self._assert_detached(repo, path, sha, out, detail, before)
                    continue
                self.assertEqual((out["ok"], out["merged"], out["error"]), (True, True, None), out)
                self.assertNotIn("release_notes", out)
                self.assertFalse(path.exists())
                self.assertEqual(self._branch(repo), "")

    def test_a_symlink_inside_a_regenerable_dir_is_never_removed_through(self):
        with isolated_hermes_home(stores=True) as home:
            repo, path, _ = self._fixture(home)
            outside = home / "precious"
            outside.mkdir()
            (outside / "data.txt").write_text("only copy\n", encoding="utf-8")
            sha = self._ignore_and_fill(path, "out/*\n", {"out/app.bin": "b\n"},
                                        {"schema_version": 3, "regenerable_dirs": ["out"]})
            (path / "out" / "link").symlink_to(outside, target_is_directory=True)
            before = self._snapshot(path)
            out = self._land(sha)
            self._assert_detached(repo, path, sha, out, "1 ignored file(s) outside regenerable paths, e.g. out/link",
                                  before)
            self.assertTrue((path / "out" / "link").is_symlink())
            self.assertEqual((outside / "data.txt").read_text(encoding="utf-8"), "only copy\n")

    def test_an_opaque_ignored_dir_hiding_a_symlink_is_detached_not_removed(self):
        # `out/` (not `out/*`) makes git report only the opaque `!! out/`, never what is inside it.
        v3 = {"schema_version": 3, "regenerable_dirs": ["out"]}
        for label, rel, make in [
            ("manifest dir, file symlink", "out/", lambda p, t: (p / "out" / "link").symlink_to(t / "data.txt")),
            ("manifest dir, nested dir symlink", "out/",
             lambda p, t: (p / "out" / "k" / "link").symlink_to(t, target_is_directory=True)),
            ("built-in dir, nested symlink", "dist/", lambda p, t: (p / "dist" / "k" / "link").symlink_to(t)),
        ]:
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, path, _ = self._fixture(home)
                outside = home / "precious"
                outside.mkdir()
                (outside / "data.txt").write_text("only copy\n", encoding="utf-8")
                sha = self._ignore_and_fill(path, "out/\ndist/\n", {"out/k/app.bin": "b\n", "dist/k/w.whl": "w\n"},
                                            v3)
                make(path, outside)
                before = self._snapshot(path)
                out = self._land(sha)
                self._assert_detached(repo, path, sha, out,
                                      f"1 ignored file(s) outside regenerable paths, e.g. {rel}", before)
                self.assertTrue(any(p.is_symlink() for p in (path / rel).rglob("*")), label)
                self.assertEqual((outside / "data.txt").read_text(encoding="utf-8"), "only copy\n")

    def test_release_state_precedence_and_status_failure(self):
        from factonio.repos import worktrees
        from factonio.repos.worktrees import _release_state

        with isolated_hermes_home() as home:
            repo, path, sha = self._fixture(home)
            self.assertEqual(_release_state(path, sha, repo), ("clean", None))
            (path / "scratch.txt").write_text("", encoding="utf-8")
            _git(path, "update-index", "--skip-worktree", "x.txt")
            self.assertEqual(_release_state(path, sha, repo), ("held", "has 1 untracked file(s), e.g. scratch.txt"))
            (path / "scratch.txt").unlink()
            self.assertEqual(_release_state(path, sha, repo), ("held", "has index entries hidden from git status "
                                                                       "(assume-unchanged or skip-worktree)"))
            real = worktrees.run_git_ro

            def failing_status(args: list[str], **kw: Any) -> Any:
                proc = real(args, **kw)
                return proc if args[0] != "status" else type(proc)(proc.args, 128, b"", b"fatal")

            with mock.patch.object(worktrees, "run_git_ro", side_effect=failing_status):
                self.assertEqual(_release_state(path, sha, repo), ("held", "could not be inspected (git status failed)"))

    def test_head_moving_before_the_detach_is_refused_by_compare_and_swap(self):
        from factonio import repos

        real_run_git = repos._run_git
        with isolated_hermes_home(stores=True) as home:
            repo, path, _ = self._fixture(home)
            sha = self._ignore_and_fill(path, ".env\n", {".env": "SECRET=1\n"})
            moved: list[str] = []

            def commit_then_detach(args: list[str], **kw: Any) -> Any:
                if args[:2] == ["update-ref", "--no-deref"]:
                    with _git_env():
                        moved.append(_commit(path, {"late.txt": "late\n"}, "late work"))
                return real_run_git(args, **kw)

            with mock.patch.object(repos, "_run_git", side_effect=commit_then_detach):
                out = self._land(sha)
            self.assertEqual((out["ok"], out["merged"]), (True, True), out)
            self.assertTrue(out["error"].startswith(f"landed, but branch 'feat/x' was kept: worktree "
                                                    f"'{path.resolve()}' could not be detached: "), out)
            self.assertNotIn("release_notes", out)
            self.assertEqual(_git(path, "symbolic-ref", "HEAD"), "refs/heads/feat/x")
            self.assertEqual(self._branch(repo), moved[0])
            self.assertEqual((path / ".env").read_text(encoding="utf-8"), "SECRET=1\n")

    def test_replay_after_a_crash_between_detach_and_branch_deletion_deletes_the_branch(self):
        from factonio.adapters.forges import local as local_forge
        from factonio.foundation.ports import ForgeError

        with isolated_hermes_home(stores=True) as home:
            repo, path, _ = self._fixture(home)
            sha = self._ignore_and_fill(path, ".env\n", {".env": "SECRET=1\n"})
            with mock.patch.object(local_forge, "_delete_branch", side_effect=ForgeError("interrupted")):
                first = self._land(sha)
            self.assertEqual((first["ok"], first["merged"]), (True, True), first)
            self.assertEqual(first["error"], "landed, but branch 'feat/x' was kept: interrupted")
            self.assertEqual(len(first["release_notes"]), 1, first)
            self.assertEqual(_git(path, "symbolic-ref", "-q", "HEAD", check=False), "")
            self.assertEqual(self._branch(repo), sha)
            again = self._land(sha)
            self.assertEqual((again["ok"], again["merged"], again["error"]), (True, True, None), again)
            self.assertEqual(self._branch(repo), "")
            self.assertEqual((_git(path, "rev-parse", "HEAD"), (path / ".env").read_text(encoding="utf-8")),
                             (sha, "SECRET=1\n"))

    def test_build_title_lookup_validates_and_never_raises(self):
        from factonio.foundation.store_kanban import query_local_build_title, resolve_kanban_db_path

        with isolated_hermes_home() as home:
            db = resolve_kanban_db_path()
            self.assertIsNone(query_local_build_title(db, repo="local/app", branch="feat/x"))  # no board yet
            cases = [
                ("valid", "feat: ok", {}, "feat: ok"),
                ("max length", "x" * 200, {}, "x" * 200),
                ("too long", "x" * 201, {}, None),
                ("blank", "   ", {}, None),
                ("not a string", 42, {}, None),
                ("control char", "feat:\x1b[31m red", {}, None),
                ("line separator", "feat:\u2028two", {}, None),
                ("barrier reference", "feat: read holdout/scenario.md", {}, None),
                ("other repo", "feat: ok", {"repo": "local/other"}, None),
                ("other phase", "feat: ok", {"phase": "verify"}, None),
            ]
            for label, title, over, want in cases:
                with self.subTest(label):
                    branch = f"feat/{label.replace(' ', '-')}"
                    meta_repo = over.get("repo", "local/app")
                    _build_run(meta_repo, branch, title, phase=over.get("phase", "build"))
                    self.assertEqual(query_local_build_title(db, repo="local/app", branch=branch), want)
            _build_run("local/app", "feat/x", "feat: exact x")
            for _ in range(25):  # newer runs whose metadata contains "feat/x" must not displace the exact match
                _build_run("local/app", "feat/x2", "feat: x2")
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("UPDATE task_runs SET metadata = '{not json' WHERE id = (SELECT max(id) FROM task_runs)")
            self.assertEqual(query_local_build_title(db, repo="local/app", branch="feat/x"), "feat: exact x")
            real_loads = json.loads
            too_deep: list[str] = []

            def deep_first(raw: str) -> Any:  # the newest exact-match record is too deeply nested to decode
                if not too_deep:
                    too_deep.append(raw)
                    raise RecursionError("maximum recursion depth exceeded")
                return real_loads(raw)

            _build_run("local/app", "feat/x", "feat: newest but undecodable")
            with mock.patch("factonio.foundation.store_kanban.json.loads", side_effect=deep_first):
                self.assertEqual(query_local_build_title(db, repo="local/app", branch="feat/x"), "feat: exact x")
            self.assertIn("feat: newest but undecodable", too_deep[0])
            self.assertIsNone(query_local_build_title(home / "missing.db", repo="local/app", branch="feat/valid"))
            garbage = home / "garbage.db"
            garbage.write_bytes(b"not a database")
            self.assertIsNone(query_local_build_title(garbage, repo="local/app", branch="feat/valid"))
            if os.geteuid() != 0:  # root reads mode-000 files
                db.chmod(0o000)
                try:
                    self.assertIsNone(query_local_build_title(db, repo="local/app", branch="feat/x"))
                finally:
                    db.chmod(0o600)


_PM = "factonio.repos.publish_merge"
_WORKER = "tozes-factonio/t_0a1b2c-build-x"


def _cleanup(**kw: Any) -> dict[str, Any]:
    return {k: kw.get(k, []) for k in ("removed", "detached", "pruned_metadata", "branches_deleted", "held", "errors")}


def _dead_registration(repo: Path, name: str = "t_dead01") -> str:
    """A dead owned registration: ``.worktrees/<name>`` added detached, then its directory deleted."""
    import shutil

    with _git_env():
        _git(repo, "worktree", "add", "-q", "--detach", str(repo / ".worktrees" / name), "HEAD")
    shutil.rmtree(repo / ".worktrees" / name)
    return name


def _git_spy(calls: list[list[str]]) -> Any:
    from factonio import repos

    real_git, real_ro = repos._run_git, repos._run_git_ro

    def spy(real: Any) -> Any:
        def run(cmd: list[str], **kw: Any) -> Any:
            calls.append(list(cmd))
            return real(cmd, **kw)
        return run

    return mock.patch.multiple("factonio.repos", _run_git=spy(real_git), _run_git_ro=spy(real_ro))


class TestImplicitCleanupOnPublishAndLand(unittest.TestCase):
    """`publish_change` / `land_change` (GitHub, GitLab, local) run implicit housekeeping only after the primary
    operation is confirmed, report it as ``worktree_cleanup`` in the result and the operation's existing trail row,
    and never let it flip ``ok`` / ``published`` / ``merged`` or the CLI exit code."""

    WT = TestLocalLandingReleasesBuildWorktree.WT
    _local_fixture = TestLocalLandingReleasesBuildWorktree._fixture
    _snapshot = TestLocalLandingReleasesBuildWorktree._snapshot

    def _no_force_or_prune(self, calls: list[list[str]]) -> None:
        self.assertTrue(any(c[:2] == ["worktree", "remove"] for c in calls), calls)
        self.assertFalse([c for c in calls if "--force" in c or "-f" in c[:3] or c[:2] == ["worktree", "prune"]])

    def _assert_recorded(self, decision: str, res: dict[str, Any], home: Path) -> None:
        from tests._repo_fixtures import _trail_rows

        (row,) = _trail_rows(decision)
        self.assertEqual(row["evidence"]["worktree_cleanup"], res["worktree_cleanup"])
        self.assertNotIn(str(home), json.dumps(res["worktree_cleanup"]))

    # --- publish_change ----------------------------------------------------------------------------------------

    def _publish(self, fx: Any, gh: Any, calls: list[list[str]], **kw: Any) -> dict[str, Any]:
        from factonio import repos

        args = {"expected_head_sha": fx.sha, "title": "Add x", "body": "b", "workstream": "t-pub", **kw}
        with mock.patch("factonio.repos._run_gh", gh), _git_spy(calls):
            return repos.publish_pr("acme/sample", "feat/x", **args)

    def _publish_fixture(self, home: Path, *, ignored: bool = False) -> tuple[Any, Path]:
        from tests._repo_fixtures import PublishFixture

        fx = PublishFixture(home)
        (fx.local / ".git" / "info" / "exclude").write_text(".worktrees/\n.env\n", encoding="utf-8")
        path = fx.local / self.WT
        _git(fx.local, "worktree", "add", "-q", str(path), "feat/x")
        if ignored:
            (path / ".env").write_text("SECRET=1\n", encoding="utf-8")
        _dead_registration(fx.local)
        return fx, path

    def test_publish_removes_clean_owned_worktrees_keeps_the_branch_and_records_cleanup(self):
        from tests._repo_fixtures import PublishGh

        with isolated_hermes_home() as home, _git_env():
            fx, path = self._publish_fixture(home)
            calls: list[list[str]] = []
            res = self._publish(fx, PublishGh(head=fx.sha), calls)
            self.assertEqual((res["ok"], res["published"]), (True, True), res)
            self.assertEqual(res["worktree_cleanup"], _cleanup(
                removed=[{"worktree": self.WT, "branch": "feat/x"}],
                pruned_metadata=[{"worktree": ".worktrees/t_dead01", "admin": "t_dead01"}]))
            self.assertFalse(path.exists())
            self.assertEqual(_git(fx.local, "rev-parse", "refs/heads/feat/x"), fx.sha)  # local branch kept
            self.assertFalse((fx.local / ".git" / "worktrees" / "t_dead01").exists())
            self._assert_recorded("publish_change", res, home)
            self._no_force_or_prune(calls)

    def test_publish_holds_an_ignored_data_worktree_byte_identical(self):
        from tests._repo_fixtures import PublishGh

        with isolated_hermes_home() as home, _git_env():
            fx, path = self._publish_fixture(home, ignored=True)
            before = self._snapshot(path)
            res = self._publish(fx, PublishGh(head=fx.sha), [])
            self.assertEqual((res["ok"], res["published"]), (True, True), res)
            cleanup = res["worktree_cleanup"]
            self.assertEqual((cleanup["removed"], cleanup["detached"], cleanup["errors"]), ([], [], []))
            self.assertEqual([(h["worktree"], h["branch"]) for h in cleanup["held"]], [(self.WT, "feat/x")])
            self.assertEqual((self._snapshot(path), _git(path, "symbolic-ref", "HEAD")), (before, "refs/heads/feat/x"))

    def test_refused_or_failed_publish_omits_cleanup_and_touches_nothing(self):
        from tests._repo_fixtures import PublishGh

        with isolated_hermes_home() as home, _git_env():
            fx, path = self._publish_fixture(home)
            for label, gh, kw in (("refused head drift", PublishGh(head=fx.sha), {"expected_head_sha": fx.base_sha}),
                                  ("readback failed", PublishGh(head=fx.sha, view_rc=1), {}),
                                  ("readback mismatch", PublishGh(head=fx.base_sha), {}),
                                  *((f"readback state {state}", PublishGh(view_stdout=json.dumps({
                                      "number": 42, "url": "https://github.com/acme/sample/pull/42",
                                      "headRefOid": fx.sha, "baseRefName": "main", "isDraft": False, **state})), {})
                                    for state in ({"state": "CLOSED"}, {"state": "MERGED"}, {"state": "open"},
                                                  {"state": None}, {}))):
                with self.subTest(label):
                    res = self._publish(fx, gh, [], **kw)
                    self.assertEqual((res["ok"], res["published"]), (False, False), res)
                    self.assertNotIn("worktree_cleanup", res)
                    self.assertTrue(path.is_dir())
                    self.assertTrue((fx.local / ".git" / "worktrees" / "t_dead01").is_dir())

    def test_a_raising_publish_cleanup_is_an_error_entry_never_a_failed_publish(self):
        from tests._repo_fixtures import PublishGh

        with isolated_hermes_home() as home, _git_env():
            fx, path = self._publish_fixture(home)
            boom = RuntimeError(f"boom in {fx.local}")
            with mock.patch("factonio.repos._branch_housekeeping", side_effect=boom):
                res = self._publish(fx, PublishGh(head=fx.sha), [])
            self.assertEqual((res["ok"], res["published"], res["refused"]), (True, True, False), res)
            self.assertEqual(res["worktree_cleanup"], _cleanup(
                errors=[{"worktree": None, "branch": "feat/x", "error": "RuntimeError: boom in <checkout>"}]))
            self.assertTrue(path.is_dir())
            self._assert_recorded("publish_change", res, home)

    # --- land_change: local forge ------------------------------------------------------------------------------

    def _land_local(self, sha: str, **kw: Any) -> dict[str, Any]:
        from factonio.repos import land_change

        with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()):
            return land_change("local-app", "feat/x", expected_head_sha=sha, workstream="t-pub", **kw)

    def test_local_landing_folds_the_release_and_prunes_dead_owned_metadata(self):
        from factonio.config.config import get_repo
        from factonio.repos.worktrees import release_local_cleanup

        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._local_fixture(home)
            _dead_registration(repo)
            calls: list[list[str]] = []
            with _git_spy(calls):
                out = self._land_local(sha)
            self.assertEqual((out["ok"], out["merged"], out["error"]), (True, True, None), out)
            self.assertEqual(out["worktree_cleanup"], _cleanup(
                removed=[{"worktree": self.WT, "branch": "feat/x"}],
                pruned_metadata=[{"worktree": ".worktrees/t_dead01", "admin": "t_dead01"}],
                branches_deleted=[{"branch": "feat/x", "sha": sha}]))
            self.assertFalse(path.exists())
            self._assert_recorded("land_change", out, home)
            self._no_force_or_prune(calls)
            entry = get_repo("local-app")
            assert entry is not None
            with _git_env():  # a replay finds nothing left to do
                self.assertEqual(release_local_cleanup(entry, "feat/x", sha, base_branch="main", landed_sha=out["landed_sha"]),
                                 (None, [], _cleanup()))
                _git(repo, "branch", "old", "main~1")
                _git(repo, "branch", "feat/x", sha)
                kept, _, cleanup = release_local_cleanup(entry, "feat/x", sha, base_branch="old", landed_sha=out["landed_sha"])
            self.assertIn("'old' no longer contains", kept or "")  # base-ancestry refusal kept
            self.assertEqual(cleanup, _cleanup(held=[{"worktree": None, "branch": "feat/x", "reason": kept}]))
            self.assertEqual(_git(repo, "rev-parse", "refs/heads/feat/x"), sha)

    def test_a_raising_local_release_is_an_error_entry_never_a_failed_landing(self):
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._local_fixture(home)
            boom = RuntimeError(f"release exploded in {repo}")
            with mock.patch("factonio.repos.worktrees._release_local_branch", side_effect=boom):
                out = self._land_local(sha)
            self.assertEqual((out["ok"], out["merged"]), (True, True), out)
            self.assertEqual(out["worktree_cleanup"]["errors"], [
                {"worktree": None, "branch": "feat/x", "error": "RuntimeError: release exploded in <checkout>"}])
            self.assertEqual(out["worktree_cleanup"]["held"], [])
            self._assert_recorded("land_change", out, home)
            self.assertEqual((path.is_dir(), _git(repo, "rev-parse", "refs/heads/feat/x")), (True, sha))

    def test_an_io_failure_caught_inside_the_local_release_is_an_error_not_a_hold(self):
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._local_fixture(home)
            before = self._snapshot(path)
            boom = OSError(f"release IO failed in {repo}")
            with mock.patch("factonio.repos.worktrees._remove_holders", side_effect=boom):
                out = self._land_local(sha)
            self.assertEqual((out["ok"], out["merged"]), (True, True), out)
            self.assertEqual(out["error"], f"landed, but branch 'feat/x' was kept: release IO failed in {repo}")
            self.assertEqual(out["worktree_cleanup"], _cleanup(
                errors=[{"worktree": None, "branch": "feat/x", "error": "OSError: release IO failed in <checkout>"}]))
            self._assert_recorded("land_change", out, home)
            self.assertEqual((self._snapshot(path), _git(repo, "rev-parse", "refs/heads/feat/x")), (before, sha))

    def test_local_landing_reports_detached_and_held_worktrees_path_free(self):
        land = TestLocalLandingReleasesBuildWorktree
        with isolated_hermes_home(stores=True) as home:
            repo, path, _ = self._local_fixture(home)
            sha = land._ignore_and_fill(self, path, ".env\n", {".env": "SECRET=1\n"})
            before = self._snapshot(path)
            out = self._land_local(sha)
            self.assertEqual(out["release_notes"], [f"worktree '{path.resolve()}' was kept, detached at {sha[:12]}: "
                                                    "it holds 1 ignored file(s) outside regenerable paths, e.g. .env"])
            self.assertEqual(out["worktree_cleanup"], _cleanup(
                detached=[{"worktree": self.WT, "branch": "feat/x", "sha": sha,
                           "reason": "1 ignored file(s) outside regenerable paths, e.g. .env"}],
                branches_deleted=[{"branch": "feat/x", "sha": sha}]))
            self.assertEqual(self._snapshot(path), before)
        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._local_fixture(home)
            (path / "notes.txt").write_text("wip\n", encoding="utf-8")
            out = self._land_local(sha)
            self.assertEqual((out["ok"], out["merged"]), (True, True), out)
            self.assertEqual(out["worktree_cleanup"], _cleanup(held=[{
                "worktree": None, "branch": "feat/x",
                "reason": "branch 'feat/x' was kept: worktree '.worktrees/t_0a1b2c' has 1 untracked file(s), "
                          "e.g. notes.txt"}]))
            self.assertEqual((_git(repo, "rev-parse", "refs/heads/feat/x"), (path / "notes.txt").exists()), (sha, True))

    def test_local_keep_branch_or_refusal_touches_nothing_and_errors_never_flip_the_exit(self):
        from tests._repo_fixtures import _cli

        with isolated_hermes_home(stores=True) as home:
            repo, path, sha = self._local_fixture(home)
            _dead_registration(repo)
            for label, kw in (("keep branch", {"delete_branch": False}), ("refused", {"expected_head_sha": "c" * 40})):
                with self.subTest(label):
                    out = self._land_local(kw.pop("expected_head_sha", sha), **kw)
                    self.assertNotIn("worktree_cleanup", out)
                    self.assertTrue(path.is_dir())
                    self.assertTrue((repo / ".git" / "worktrees" / "t_dead01").is_dir())
                    self.assertEqual(_git(repo, "rev-parse", "refs/heads/feat/x"), sha)
            with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()), \
                    mock.patch(f"{_PM}.release_local_cleanup", side_effect=RuntimeError("boom")):
                code, stdout, _ = _cli()("land-change", "local-app", "feat/x", "--expected-head-sha", sha,
                                         "--workstream", "t-pub", "--json")
            out = json.loads(stdout)
            self.assertEqual((code, out["ok"], out["merged"]), (0, True, True), out)
            self.assertEqual(out["worktree_cleanup"]["errors"],
                             [{"worktree": None, "branch": "feat/x", "error": "RuntimeError: boom"}])

    # --- land_change: GitHub and GitLab --------------------------------------------------------------------------

    def _forge_fixture(self, home: Path, branch: str = _WORKER, *, ignored: bool = False) -> tuple[Any, Path, str]:
        from tests._repo_fixtures import PublishFixture

        with _git_env():
            fx = PublishFixture(home)
            (fx.local / ".git" / "info" / "exclude").write_text(".worktrees/\n.env\n", encoding="utf-8")
            path = fx.local / self.WT
            _git(fx.local, "worktree", "add", "-q", "-b", branch, str(path), "main")
            sha = _commit(path, {"w.txt": "w\n"}, "work")
        if ignored:
            (path / ".env").write_text("SECRET=1\n", encoding="utf-8")
        _dead_registration(fx.local)
        return fx, path, sha

    def _merge_github(self, branch: str, sha: str, *, state: str = "MERGED", expected: str = "", **kw: Any) -> Any:
        from factonio.repos import land_change
        from tests import test_merge_method_and_ask_defaults as ask

        class Gh(ask.FakeGh):
            def __call__(self, args: list[str], **kwargs: Any) -> Any:
                if args[:2] == ["api", "graphql"]:
                    node = {**ask._pr_node(), "headRefName": branch, "headRefOid": sha}
                    node["commits"]["nodes"][0]["commit"]["oid"] = sha
                    out = {"data": {"repository": {"pullRequest": node, "defaultBranchRef": {"name": "main"}}}}
                    return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(out), "")
                if args[:2] == ["pr", "view"] and state != "MERGED":
                    return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(
                        {"state": state, "mergedAt": None, "baseRefName": "main"}), "")
                return super().__call__(args, **kwargs)

        with _git_env(), mock.patch("factonio.repos._run_gh", Gh()), \
                mock.patch("factonio.repos.pr_gate._local_formal_spec_gate", return_value=None):
            return land_change("acme/sample", 21, expected_head_sha=expected or sha, check_trunk_drift=False, **kw)

    def test_github_merge_releases_owned_worktrees_and_deletes_the_worker_branch(self):
        for ignored in (False, True):
            with self.subTest(ignored=ignored), isolated_hermes_home(stores=True) as home:
                fx, path, sha = self._forge_fixture(home, ignored=ignored)
                before = self._snapshot(path)
                res = self._merge_github(_WORKER, sha)
                self.assertEqual((res["ok"], res["merged"]), (True, True), res)
                gone = {"worktree": self.WT, "branch": _WORKER}
                self.assertEqual(res["worktree_cleanup"], _cleanup(
                    removed=[] if ignored else [gone],
                    detached=[{**gone, "sha": sha, "reason": "1 ignored file(s) outside regenerable paths, e.g. .env"}]
                    if ignored else [],
                    pruned_metadata=[{"worktree": ".worktrees/t_dead01", "admin": "t_dead01"}],
                    branches_deleted=[{"branch": _WORKER, "sha": sha}]))
                self.assertEqual(_git(fx.local, "branch", "--list", _WORKER), "")
                self.assertEqual(path.exists(), ignored)
                if ignored:
                    self.assertEqual((self._snapshot(path), _git(path, "rev-parse", "HEAD")), (before, sha))
                self._assert_recorded("land_change", res, home)

    def test_github_merge_holds_non_worker_or_moved_branches_and_skips_unconfirmed_merges(self):
        with isolated_hermes_home(stores=True) as home:
            fx, path, sha = self._forge_fixture(home, "feature/custom")
            res = self._merge_github("feature/custom", sha)
            self.assertEqual(res["worktree_cleanup"]["held"],
                             [{"worktree": None, "branch": "feature/custom", "reason": "is not a Factonio worker branch"}])
            self.assertEqual(_git(fx.local, "rev-parse", "refs/heads/feature/custom"), sha)
        with isolated_hermes_home(stores=True) as home:
            fx, path, sha = self._forge_fixture(home)
            with _git_env():
                moved = _commit(path, {"later.txt": "l\n"}, "later")
            res = self._merge_github(_WORKER, sha)
            self.assertEqual((res["merged"], res["worktree_cleanup"]["branches_deleted"]), (True, []), res)
            self.assertEqual((_git(fx.local, "rev-parse", f"refs/heads/{_WORKER}"), path.is_dir()), (moved, True))
            _dead_registration(fx.local, "t_dead02")
            for label, kw in (("queued", {"state": "OPEN"}), ("refused", {"expected": "c" * 40}),
                              ("keep branch", {"delete_branch": False})):
                with self.subTest(label):
                    res = self._merge_github(_WORKER, moved, **kw)
                    self.assertNotIn("worktree_cleanup", res)
                    self.assertTrue(path.is_dir() and (fx.local / ".git" / "worktrees" / "t_dead02").is_dir())
            with mock.patch(f"{_PM}.housekeep_branch", side_effect=RuntimeError("boom")):
                res = self._merge_github(_WORKER, moved)
            self.assertEqual((res["ok"], res["merged"]), (True, True), res)
            self.assertEqual(res["worktree_cleanup"], _cleanup(
                errors=[{"worktree": None, "branch": _WORKER, "error": "RuntimeError: boom"}]))

    def test_gitlab_landing_releases_the_merge_request_head_branch(self):
        from factonio.repos import add_repo, land_change, remove_repo
        from factonio.verification.land_gate import GateDecision

        for merged in (True, False):
            with self.subTest(merged=merged), isolated_hermes_home(stores=True) as home:
                fx, path, sha = self._forge_fixture(home)
                remove_repo("acme/sample")
                add_repo("https://gitlab.com/grp/svc", local_path=str(fx.local), clone=False, inspect_remote=False)
                gate = {"ok": True, "forge": "gitlab", "repo": "grp/svc", "change_id": 3, "pr_number": 3,
                        "head_sha": sha, "head_branch": _WORKER, "base_branch": "main", "url": "u", "state": "OPEN"}

                def landed(res: dict[str, Any], *_a: Any, merged: bool = merged) -> bool:
                    res.update(ok=True, merged=merged, queued=not merged, refused=False, landed_sha=None, error=None)
                    return True

                with _git_env(), mock.patch(f"{_PM}.inspect_forge_gate", return_value=gate), \
                        mock.patch(f"{_PM}.land_authorization", return_value=GateDecision(True, "ok", "")), \
                        mock.patch(f"{_PM}.forge_gate_facts", return_value={}), \
                        mock.patch(f"{_PM}.gate_refusal", return_value=None), \
                        mock.patch(f"{_PM}._authorization_refusal", return_value=None), \
                        mock.patch(f"{_PM}._land_with_adapter", side_effect=landed):
                    res = land_change("grp-svc", 3, expected_head_sha=sha)
                self.assertEqual((res["ok"], res["merged"]), (True, merged), res)
                if not merged:
                    self.assertNotIn("worktree_cleanup", res)
                    self.assertTrue(path.is_dir())
                    continue
                self.assertEqual(res["worktree_cleanup"], _cleanup(
                    removed=[{"worktree": self.WT, "branch": _WORKER}],
                    pruned_metadata=[{"worktree": ".worktrees/t_dead01", "admin": "t_dead01"}],
                    branches_deleted=[{"branch": _WORKER, "sha": sha}]))
                self._assert_recorded("land_change", res, home)
