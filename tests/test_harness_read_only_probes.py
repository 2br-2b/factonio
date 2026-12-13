"""`read_only: true` probe snapshots (`harness/read_only_probes.py`): git-native state (status, ``HEAD``, refs, index,
git dirs, listed and hidden-flag paths) with no tracked-file cap, every mutation class (a)-(k) failing closed, and
the bounded non-git walk."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _git, approve_test_repo

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import read_only_probes as rop  # noqa: E402  (sys.path bootstrap above)
from factonio.harness.schema import MAX_SCAN_FILES  # noqa: E402


def _touch(root: Path, rel: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")


def _bulk(root: Path, count: int) -> None:
    (root / "a").mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (root / f"a/f{i:05d}.txt").write_text("", encoding="utf-8")


def _probe_repo(home: Path, commands: list[str], *, git: bool = True, bulk: int = 0, lax: bool = False,
                attributes: str = "") -> Path:
    """A harnessed repo whose `read_only: true` feature runs ``commands`` (watching ignored ``watched/**``), with
    ``bulk`` committed filler files and, in git, every pre-existing state class: a clean tracked file, a tracked
    symlink, an already-modified file, an untracked file, an ``assume-unchanged`` and a ``skip-worktree`` file and a
    second branch ``side``. ``lax`` sets the stat-trusting git config a probe snapshot must override; ``attributes``
    is the committed ``.gitattributes``."""
    from factonio.harness import bootstrap_verify_harness

    repo = home / "probe"
    repo.mkdir()
    if git:
        _git(repo, "init", "-q")
    for rel in ("tracked.txt", "dirty.txt", "hidden-au.txt", "hidden-sw.txt", "watched/w.txt"):
        _touch(repo, rel)
    (repo / ".gitignore").write_text("watched/\n", encoding="utf-8")
    if attributes:
        (repo / ".gitattributes").write_text(attributes, encoding="utf-8")
    os.symlink("tracked.txt", repo / "link")
    os.utime(repo / "tracked.txt", (1_700_000_000, 1_700_000_000))  # not racily clean: git trusts its stat data
    _bulk(repo, bulk)
    bootstrap_verify_harness(str(repo), hooks=[{"name": "lint", "kind": "static_check", "command": "true"}])
    hj = repo / ".factonio" / "harness.json"
    manifest = json.loads(hj.read_text(encoding="utf-8"))
    manifest["feature_map"] = [{"id": "queries", "surface": "CLI", "paths": ["*.txt"], "read_only": True,
                                "commands": commands, "watch_paths": ["watched/**"]}]
    hj.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if git:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed")
        _git(repo, "branch", "side")
        _git(repo, "update-index", "--assume-unchanged", "hidden-au.txt")
        _git(repo, "update-index", "--skip-worktree", "hidden-sw.txt")
        (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        _touch(repo, "untracked.txt")
        if lax:
            for key, value in (("core.filemode", "false"), ("core.trustctime", "false"), ("core.checkStat", "minimal")):
                _git(repo, "config", key, value)
    approve_test_repo(repo)
    return repo


def _probe(repo: Path) -> dict:
    from factonio.harness import run_read_only_probes

    return run_read_only_probes(repo)


class TestGitNativeReadOnlyProbes(unittest.TestCase):
    """`snapshot_probe_state` in git hashes only what `git status` lists or flags hide, never every tracked file."""

    def setUp(self) -> None:
        self.ctx = isolated_hermes_home()
        self.home = self.ctx.__enter__()

    def tearDown(self) -> None:
        self.ctx.__exit__(None, None, None)

    def test_clean_repo_past_the_file_cap_passes_a_pure_query_with_unchanged_json_shape(self) -> None:
        created_before = int(time.time()) - 1  # every bulk ctime is in the racy window however slow the runner
        repo = _probe_repo(self.home, ["git log -1 --format=%H", "cat a/f04499.txt tracked.txt"], bulk=4500,
                           attributes="* text=auto\n")  # eol normalization must not list (or cap) clean files
        self.assertGreater(len(_git(repo, "ls-files", "-z").split("\0")), MAX_SCAN_FILES + 500)
        fresh = rop.snapshot_probe_state(repo, ["watched/**"], True, racy_since=created_before)
        self.assertEqual((fresh["inventory_error"], fresh["files"], list(fresh["watched"])),
                         (rop.GIT_RACY_CAPPED, {}, ["watched/w.txt"]))
        clock = iter([created_before + 1])  # the probe's first window starts at created_before, then real time
        fake_time = mock.Mock(time=lambda: next(clock, None) or time.time(), sleep=mock.Mock(side_effect=time.sleep))
        with mock.patch.object(rop, "time", fake_time):
            res = _probe(repo)  # waits out the fresh checkout's ctime second once instead of hashing 4,500 files
        fake_time.sleep.assert_called_once()
        snap = rop.snapshot_probe_state(repo, ["watched/**"], True)
        self.assertEqual((sorted(snap["files"]), list(snap["watched"])),
                         (["dirty.txt", "hidden-au.txt", "hidden-sw.txt", "untracked.txt"], ["watched/w.txt"]))
        self.assertIsNone(snap["inventory_error"])
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual((res["ran"], res["passed"]), (2, 2))
        for result in res["results"]:
            self.assertEqual(set(result), {"feature", "command", "ok", "reasons", "state_changes", "output_diverged",
                                           "runs"})
            self.assertEqual(result["state_changes"], {"run_1": [], "run_2": []})
            self.assertFalse(result["output_diverged"])
            self.assertEqual(rop.probe_digest(result["runs"][0]), rop.probe_digest(result["runs"][1]))
        self.assertFalse(any("4000" in e for e in res["errors"]))

    def test_touched_but_byte_identical_checkout_past_the_file_cap_passes_and_raw_edits_still_fail(self) -> None:
        """Stale index stat data alone (4,500 touched, unchanged files; empty `git status`) is no listed path, even
        when the raw bytes are a normalized CRLF checkout, while a raw edit `git status` normalizes away (clean filter,
        CRLF to LF) of one of them still fails closed."""
        cases = (  # (label, config, .gitattributes, committed bytes, rewrite command)
            ("clean filter", (("filter.lower.clean", "tr A-Z a-z"), ("filter.lower.smudge", "cat")),
             "target.txt filter=lower\n", b"hello\n", "printf 'HELLO\\n' > target.txt"),
            ("autocrlf", (("core.autocrlf", "true"),), "", b"hello\r\n", "printf 'hello\\n' > target.txt"),
        )
        for label, config, attributes, committed, rewrite in cases:
            with self.subTest(case=label), isolated_hermes_home() as home:
                repo = home / "touched"
                repo.mkdir()
                _git(repo, "init", "-q")
                for key, value in config:
                    _git(repo, "config", key, value)
                if attributes:
                    (repo / ".gitattributes").write_text(attributes, encoding="utf-8")
                for name in ("target.txt", *(f"f{i:05d}.txt" for i in range(4500))):
                    (repo / name).write_bytes(committed)
                _git(repo, "add", ".")
                _git(repo, "commit", "-q", "-m", "seed")
                time.sleep(1.1)  # the index predates every touch
                for path in repo.glob("*.txt"):
                    os.utime(path, None)
                time.sleep(2.05 - time.time() % 1)  # every ctime predates the probe's racy window
                status = ("--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all")
                self.assertEqual(_git(repo, *status), "")
                stale = _git(repo, "--no-optional-locks", "diff-files", "--name-only", "-z").split("\0")
                self.assertEqual(len([p for p in stale if p]), 4501)
                res = rop.run_read_only_probe(repo, "true", [], True, 30)
                self.assertTrue(res["ok"], res["reasons"])
                self.assertEqual((res["reasons"], res["state_changes"]), ([], {"run_1": [], "run_2": []}))
                res = rop.run_read_only_probe(repo, rewrite, [], True, 30)
                hidden = label == "clean filter"  # `git status` cannot see it
                if hidden:
                    self.assertEqual(_git(repo, *status), "")
                self.assertFalse(res["ok"])
                changed = [*([] if hidden else ["git status"]), "target.txt"]
                self.assertEqual(res["state_changes"], {"run_1": changed, "run_2": changed})

    def test_edit_of_a_clean_file_past_the_file_cap_fails_closed(self) -> None:
        repo = _probe_repo(self.home, ["printf q >> a/f04499.txt"], bulk=4500)
        res = _probe(repo)
        self.assertFalse(res["ok"])
        self.assertEqual(res["results"][0]["state_changes"]["run_1"], ["git status", "a/f04499.txt"])

    def test_every_mutation_class_fails_closed(self) -> None:
        stamp = self.home / "stamp"
        cases = (
            ("a edit clean tracked", "printf q >> tracked.txt", "tracked.txt"),
            ("a same-size rewrite restoring mtime",
             f"cp -p tracked.txt '{stamp}' && printf 'y\\n' > tracked.txt && touch -r '{stamp}' tracked.txt",
             "tracked.txt"),
            ("a chmod clean tracked", "chmod 755 tracked.txt", "tracked.txt"),
            ("b edit already-modified", "printf q >> dirty.txt", "dirty.txt"),
            ("c stage a change", "git add dirty.txt", "git index"),
            ("d create untracked", "printf n > new.txt", "new.txt"),
            ("e edit pre-existing untracked", "printf q >> untracked.txt", "untracked.txt"),
            ("f delete tracked", "rm tracked.txt", "tracked.txt"),
            ("f delete untracked", "rm untracked.txt", "untracked.txt"),
            ("g file to symlink", "rm tracked.txt && ln -s dirty.txt tracked.txt", "tracked.txt"),
            ("g retarget symlink", "ln -sfn dirty.txt link", "link"),
            ("h create tag", "git tag -f v1", "git refs"),
            ("h move ref", "git update-ref refs/heads/side \"$(git -c user.name=t -c user.email=t@e commit-tree -m x 'HEAD^{tree}')\"", "git refs"),
            ("h delete ref", "git update-ref -d refs/heads/side", "git refs"),
            ("h move HEAD", "git symbolic-ref HEAD refs/heads/side", "HEAD"),
            ("h detach HEAD", "git update-ref --no-deref HEAD HEAD", "HEAD"),
            ("h rewrite index", "git read-tree HEAD", "git index"),
            ("i git config", "git config probe.key x", "git metadata"),
            ("i git hook", "printf '#!/bin/sh\\n' > .git/hooks/post-commit", "git metadata"),
            ("i info/exclude", "printf 'x\\n' >> .git/info/exclude", "git metadata"),
            ("j assume-unchanged", "printf q >> hidden-au.txt", "hidden-au.txt"),
            ("j skip-worktree", "printf q >> hidden-sw.txt", "hidden-sw.txt"),
            ("k watch_paths file", "printf q >> watched/w.txt", "watched/w.txt"),
        )
        lax = {"a same-size rewrite restoring mtime", "a chmod clean tracked"}
        for label, command, changed in [*cases, *((f"{label} (lax config)", command, changed)
                                                  for label, command, changed in cases if label in lax)]:
            with self.subTest(case=label), isolated_hermes_home() as home:
                repo = _probe_repo(home, [command], lax=label.endswith("(lax config)"))
                if "restoring mtime" in label:  # git compares whole-second ctimes: rewrite in a later second
                    time.sleep(max(0.0, os.lstat(repo / "tracked.txt").st_ctime_ns // 10**9 + 1.05 - time.time()))
                res = _probe(repo)
                self.assertFalse(res["ok"], res["results"])
                self.assertIn(changed, res["results"][0]["state_changes"]["run_1"], res["results"][0])
                self.assertTrue(any("run 1 changed" in e for e in res["errors"]), res["errors"])

    def test_same_second_rewrite_restoring_mtime_fails_closed_without_waiting(self) -> None:
        """Also when the index file's own mtime is older than the ctime it caches (`racy_paths` reads live ctimes)."""
        source = ("import os; from pathlib import Path; p = Path('f.txt'); s = p.stat(); p.write_bytes(b'jello\\n'); "
                  "os.utime(p, ns=(s.st_atime_ns, s.st_mtime_ns))")
        for aged_index in (False, True):
            with self.subTest(aged_index=aged_index):
                self._same_second_rewrite(source, aged_index)

    def _same_second_rewrite(self, source: str, aged_index: bool) -> None:
        for _ in range(6):  # commit, probe and rewrite inside one ctime second git cannot tell apart
            with isolated_hermes_home() as home:
                time.sleep(1.05 - time.time() % 1)
                repo, target = home / "racy", home / "racy" / "f.txt"
                repo.mkdir()
                _git(repo, "init", "-q")
                target.write_bytes(b"hello\n")
                os.utime(target, ns=(1_700_000_000 * 10**9, 1_700_000_000 * 10**9))
                _git(repo, "add", ".")
                _git(repo, "commit", "-q", "-m", "seed")
                if aged_index:  # newer than f.txt's mtime (not racily clean to git), older than its cached ctime
                    os.utime(repo / ".git" / "index", (1_700_000_100, 1_700_000_100))
                cached = os.lstat(target).st_ctime_ns // 10**9
                res = rop.run_read_only_probe(repo, f"{shlex.quote(sys.executable)} -c {shlex.quote(source)}", [], True,
                                              30)
                if os.lstat(target).st_ctime_ns // 10**9 != cached:
                    continue
                self.assertEqual(target.read_bytes(), b"jello\n")
                self.assertEqual(_git(repo, "--no-optional-locks", "status", "--porcelain=v1"), "")
                self.assertFalse(res["ok"])
                self.assertEqual(res["state_changes"], {"run_1": ["f.txt"], "run_2": ["f.txt"]})
                return
        self.fail("the rewrite never shared the committed ctime second")

    def test_rewrites_hidden_by_git_content_normalization_fail_closed(self) -> None:
        """`git status` compares clean-filtered / `ident` / eol / encoding-normalized bytes; raw edits still fail."""
        lower = (("filter.lower.clean", "tr A-Z a-z"), ("filter.lower.smudge", "cat"))
        cases = (  # (label, config, .gitattributes, committed f.txt, rewritten f.txt)
            ("clean filter", lower, "f.txt filter=lower\n", b"hello\n", b"HELLO\n"),
            ("required clean filter", (*lower, ("filter.lower.required", "true")), "f.txt filter=lower\n",
             b"hello\n", b"HELLO\n"),
            ("ident", (), "f.txt ident\n", b"$Id$\n", b"$Id: " + b"0" * 40 + b" $\n"),
            ("text lf to crlf", (), "*.txt text\n", b"a\nb\n", b"a\r\nb\r\n"),
            ("autocrlf crlf to lf", (("core.autocrlf", "true"),), "", b"a\r\nb\r\n", b"a\nb\n"),
            ("text=auto mixed eol line", (), "* text=auto\n", b"a\r\nb\nc\r\n", b"a\r\nb\r\nc\n"),
            ("working-tree-encoding", (), "f.txt working-tree-encoding=UTF-16LE\n", b"h\0i\0\n\0",
             b"\xff\xfeh\0i\0\n\0"),
        )
        repos = []
        for label, config, attributes, committed, _ in cases:
            repo = self.home / label.replace(" ", "-")
            repo.mkdir()
            _git(repo, "init", "-q")
            for key, value in config:
                _git(repo, "config", key, value)
            (repo / ".gitattributes").write_text(attributes, encoding="utf-8")
            (repo / "f.txt").write_bytes(committed)
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "seed")
            repos.append(repo)
        time.sleep(2.05 - time.time() % 1)  # every ctime and the index predate the probe's racy window
        for (label, _, _, _, rewritten), repo in zip(cases, repos, strict=True):
            with self.subTest(case=label):
                source = repo / "rewritten"
                source.write_bytes(rewritten)
                res = rop.run_read_only_probe(repo, f"cat {shlex.quote(str(source))} > f.txt", [], True, 30)
                self.assertEqual((repo / "f.txt").read_bytes(), rewritten)
                self.assertFalse(res["ok"], res)
                self.assertIn("f.txt", res["state_changes"]["run_1"])
                self.assertIn("f.txt", res["state_changes"]["run_2"])

    def test_nested_root_watched_file_never_shares_a_key_with_a_top_level_git_path(self) -> None:
        repo = self.home / "nested"
        (repo / "sub").mkdir(parents=True)
        _git(repo, "init", "-q")
        (repo / "watched.txt").write_text("tracked\n", encoding="utf-8")
        (repo / ".gitignore").write_text("sub/watched.txt\n", encoding="utf-8")
        (repo / "sub" / "watched.txt").write_text("ignored original\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=p", "-c", "user.email=p@example.invalid", "commit", "-qm", "seed")
        (repo / "watched.txt").write_text("already dirty\n", encoding="utf-8")  # top-level git path watched.txt
        index = (repo / ".git" / "index").read_bytes()
        res = rop.run_read_only_probe(repo / "sub", "printf 'changed\\n' > watched.txt", ["watched.txt"], True, 30)
        self.assertEqual((repo / "sub" / "watched.txt").read_text(encoding="utf-8"), "changed\n")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["reasons"], ["run 1 changed watched.txt", "run 2 changed watched.txt"])
        self.assertEqual((repo / ".git" / "index").read_bytes(), index)

    def test_racy_paths_window(self) -> None:
        top = self.home / "top"
        top.mkdir()
        (top / "fresh").write_bytes(b"")
        second = os.lstat(top / "fresh").st_ctime_ns // 10**9
        for since, racy in ((second - 1, ["fresh", "gone"]), (second, ["fresh", "gone"]), (second + 1, ["gone"])):
            with self.subTest(since=since):
                self.assertEqual(rop.racy_paths(top, ["fresh", "gone"], since), racy)

    def test_more_than_4000_status_and_hidden_flag_paths_fail_closed(self) -> None:
        for listed, ok in ((MAX_SCAN_FILES, True), (MAX_SCAN_FILES + 1, False)):
            with self.subTest(listed=listed), isolated_hermes_home() as home:
                repo = _probe_repo(home, ["true"], bulk=2000)
                _git(repo, "update-index", "--assume-unchanged", *(f"a/f{i:05d}.txt" for i in range(2000)))
                # 4 pre-existing listed paths (dirty, untracked, two hidden-flag files) + 2000 hidden filler.
                (repo / "u").mkdir()
                for i in range(listed - 2004):
                    (repo / "u" / f"{i:05d}").write_bytes(b"")
                snap = rop.snapshot_probe_state(repo, [], True, racy_since=int(time.time()) + 2)  # none racy
                res = _probe(repo)
                self.assertIs(res["ok"], ok, res["errors"])
                if ok:
                    self.assertEqual(len(snap["files"]), MAX_SCAN_FILES)
                    continue
                self.assertEqual((snap["inventory_error"], snap["files"]), (rop.GIT_LISTING_CAPPED, {}))
                self.assertIn("Read-only probe for feature 'queries' command `true` is not a pure query: more than "
                              "4000 modified, untracked or hidden-flag paths; unlisted files are unverifiable",
                              res["errors"])

    def test_git_failures_fail_closed(self) -> None:
        from factonio import harness

        repo = _probe_repo(self.home, ["true"])
        real = harness._git_ro
        for probe in rop._GIT_STATE_PROBES:
            def failing(root: Path, args: list[str], probe: tuple[str, ...] = probe, **kw: object) -> object:
                proc = real(root, args, **kw)
                return proc if tuple(args) != probe else subprocess.CompletedProcess(args, 128, "", "fatal")
            with self.subTest(probe=probe[-3:]), mock.patch.object(harness, "_git_ro", failing):
                res = _probe(repo)
                self.assertFalse(res["ok"])
                self.assertEqual(res["results"][0]["reasons"], [rop.GIT_STATE_UNREADABLE])
        for label, patch in (
            ("git meta unreadable", mock.patch.object(rop, "git_meta_snapshot", side_effect=PermissionError(13, "x"))),
            ("no git dir", mock.patch.object(rop, "git_dir", return_value=None)),
            ("no common dir", mock.patch.object(rop, "git_common_dir", return_value=None)),
            ("malformed status", mock.patch.object(rop, "git_listed_paths", return_value=None)),
        ):
            with self.subTest(case=label), patch:
                self.assertEqual(_probe(repo)["results"][0]["reasons"], [rop.GIT_STATE_UNREADABLE])
        self.assertTrue(_probe(repo)["ok"])

    def test_unreadable_listed_path_fails_closed(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root bypasses file permissions")
        repo = _probe_repo(self.home, ["true"])
        for rel in ("untracked.txt", "tracked.txt"):  # stat-dirty tracked: never handed to `hash-object`
            with self.subTest(path=rel):
                os.chmod(repo / rel, 0)
                try:
                    res = _probe(repo)
                finally:
                    os.chmod(repo / rel, 0o600)
                self.assertFalse(res["ok"])
                self.assertEqual(res["results"][0]["reasons"],
                                 [f"could not read {rel}; unreadable paths are unverifiable"])

    def test_failing_required_smudge_filter_fails_closed(self) -> None:
        """`cat-file --filters` exits 128 on a failing required smudge filter: the checkout is unverifiable."""
        repo = self.home / "smudge"
        repo.mkdir()
        _git(repo, "init", "-q")
        for key, value in (("filter.lower.clean", "tr A-Z a-z"), ("filter.lower.smudge", "exit 1"),
                           ("filter.lower.required", "true")):
            _git(repo, "config", key, value)
        (repo / ".gitattributes").write_text("f.txt filter=lower\n", encoding="utf-8")
        (repo / "f.txt").write_bytes(b"hello\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "seed")
        time.sleep(1.05 - time.time() % 1)  # the index predates the rewrite
        (repo / "f.txt").write_bytes(b"HELLO\n")  # same clean-filtered blob: `git status` stays empty
        time.sleep(2.05 - time.time() % 1)  # every ctime predates the probe's racy window
        self.assertEqual(_git(repo, "--no-optional-locks", "status", "--porcelain=v1"), "")
        res = rop.run_read_only_probe(repo, "true", [], True, 30)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reasons"], [rop.GIT_STATE_UNREADABLE])

    def test_raw_content_dirty_drops_only_byte_identical_paths_and_fails_closed(self) -> None:
        from factonio import harness

        top = self.home / "hashed"
        top.mkdir()
        _git(top, "init", "-q")
        (top / "same").write_bytes(b"a\n")
        (top / "edited").write_bytes(b"b\n")
        same, edited = (_git(top, "hash-object", "-w", "--no-filters", name) for name in ("same", "edited"))
        records = [(same, "same"), (same, "edited"), ("", "link")]
        self.assertNotEqual(same, edited)
        self.assertEqual(rop.raw_content_dirty(top, records), ["link", "edited"])
        self.assertEqual(rop.raw_content_dirty(top, [("", "link")]), ["link"])
        self.assertEqual(rop.raw_content_dirty(top, []), [])
        self.assertEqual(rop.raw_content_dirty(top, [(same, "same"), (same, "missing")]), ["missing"])
        for rc, stdout in ((0, f"{same}\n"), (0, f"{same}\n{same}\n{same}\n"), (0, f"{same}\n{same}"),
                           (128, f"{same}\n{same}\n")):
            with self.subTest(rc=rc, stdout=stdout), mock.patch.object(
                    harness, "_git_ro", return_value=subprocess.CompletedProcess([], rc, stdout, "")):
                self.assertIsNone(rop.raw_content_dirty(top, [(same, "same"), (same, "edited")]))

    def test_checkout_identical_drops_only_exact_checkout_bytes_and_fails_closed(self) -> None:
        from factonio import harness

        top = self.home / "crlf"
        top.mkdir()
        _git(top, "init", "-q")
        _git(top, "config", "core.autocrlf", "true")
        names = ("clean", "eol", "edited", " lead", "trail ", "gone", "fifo")
        for name in names:
            (top / name).write_bytes(b"a\r\nb\r\n")
        _git(top, "add", ".")
        _git(top, "commit", "-q", "-m", "seed")
        (top / "eol").write_bytes(b"a\nb\r\n")  # same normalized blob, other raw bytes
        (top / "edited").write_bytes(b"a\r\nB\r\n")
        (top / "gone").unlink()
        (top / "fifo").unlink()
        os.mkfifo(top / "fifo")
        check = [(_git(top, "rev-parse", f":{name}").strip(), name) for name in names]
        self.assertEqual(rop.checkout_identical(top, check), {"clean"})
        self.assertEqual(rop.checkout_identical(top, [(check[0][0], "eol"), check[0]]), {"clean"})
        self.assertEqual(rop.raw_content_dirty(top, check[:5]), ["eol", "edited", " lead", "trail "])
        with mock.patch.object(rop, "_FILTER_BATCH", 1):
            self.assertEqual(rop.checkout_identical(top, [check[0], check[0]]), {"clean"})
        real = harness._git_ro
        for label, reply in (("git error", lambda out: subprocess.CompletedProcess([], 128, out, b"fatal")),
                             ("truncated", lambda out: subprocess.CompletedProcess([], 0, out[:-1], b"")),
                             ("missing blob", lambda out: subprocess.CompletedProcess(
                                 [], 0, out.replace(b" blob ", b" tree ", 1), b""))):
            def fake(root: Path, args: list[str], reply: Callable[[bytes], object] = reply, **kw: Any) -> object:
                proc = real(root, args, **kw)
                return reply(proc.stdout) if args[0] == "cat-file" else proc
            with self.subTest(case=label), mock.patch.object(harness, "_git_ro", fake):
                self.assertIsNone(rop.checkout_identical(top, check[:1]))
                self.assertIsNone(rop.raw_content_dirty(top, check[1:2]))
            with self.subTest(case=f"{label} in an early batch"), mock.patch.object(harness, "_git_ro", fake), \
                    mock.patch.object(rop, "_FILTER_BATCH", 1):
                self.assertIsNone(rop.checkout_identical(top, [check[0], check[0]]))

    def test_listing_parser_and_change_labels(self) -> None:
        status = " M dirty.txt\0?? new dir/a b.txt\0D  gone\0UU both\0"
        flags = "H tracked.txt\0h hidden-au.txt\0S hidden-sw.txt\0s both\0H dirty.txt\0H filtered\0"
        self.assertEqual(rop.git_listed_paths(status, ["dirty.txt", "filtered"], flags),
                         ["both", "dirty.txt", "filtered", "gone", "hidden-au.txt", "hidden-sw.txt",
                          "new dir/a b.txt"])
        self.assertEqual(rop.git_listed_paths("", [], ""), [])
        for bad_status, bad_flags in (("?? \0", ""), ("M x\0", ""), ("", "Hx\0"), ("", "H \0"), (" Mxy\0", "")):
            with self.subTest(status=bad_status, flags=bad_flags):
                self.assertIsNone(rop.git_listed_paths(bad_status, [], bad_flags))
        oid, zero = "1" * 40, "0" * 40
        raw = "".join(f":{a} {b} {oid} {zero} {s}\0{p}\0" for a, b, s, p in (
            ("100644", "100644", "M", "plain"), ("100755", "100755", "M", "exec"), ("100644", "100755", "M", "chmod"),
            ("120000", "120000", "M", "link"), ("100644", "000000", "D", "gone"), ("160000", "160000", "M", "sub"),
            ("100644", "100644", "M", "new\nline"), ("100644", "100644", "M", "cr\r"), ("100644", "100644", "M", '"q')))
        self.assertEqual(rop.diff_files_records(raw), [
            (oid, "plain"), (oid, "exec"), ("", "chmod"), ("", "link"), ("", "gone"), ("", "sub"), ("", "new\nline"),
            ("", "cr\r"), ("", '"q')])
        self.assertEqual(rop.diff_files_records(""), [])
        for bad in (f":100644 100644 {oid} {zero} M\0", f":100644 100644 {oid} M\0p\0", f"100644 100644 {oid} {zero} M\0p\0",
                    f":100644 100644 {oid} {zero} M\0\0", f":100644 100644 {oid} {zero} M\0p"):
            with self.subTest(raw=bad):
                self.assertIsNone(rop.diff_files_records(bad))
        keys = ("git_status", "git_index", "head", "git_refs", "git_meta")
        before = {**dict.fromkeys(keys), "files": {"b": ("reg",), "a": ("missing",)}, "watched": {"a": ("x",)}}
        after = {**{k: 1 for k in keys}, "files": {"a": ("reg",), "c": ("reg",)}, "watched": {"a": ("y",), "d": ()}}
        self.assertEqual(rop.probe_state_changes(before, after),
                         ["git status", "git index", "HEAD", "git refs", "git metadata", "a", "b", "c", "d"])
        same = {**after, "files": {"w": ("reg",)}, "watched": {"w": ("old",)}}
        self.assertEqual(rop.probe_state_changes(same, {**same, "watched": {"w": ("new",)}}), ["w"])
        self.assertEqual(rop.probe_state_changes(before, before), [])


class TestNonGitReadOnlyProbeCap(unittest.TestCase):
    def test_non_git_walk_keeps_the_4000_entry_cap(self) -> None:
        for count, ok in ((10, True), (MAX_SCAN_FILES + 1, False)):
            with self.subTest(count=count), isolated_hermes_home() as home:
                repo = _probe_repo(home, ["cat tracked.txt"], git=False, bulk=count)
                snap = rop.snapshot_probe_state(repo, [], False)
                self.assertLessEqual(len(snap["files"]), MAX_SCAN_FILES)
                self.assertIn("tracked.txt" if ok else "a/f00000.txt", snap["files"])
                res = _probe(repo)
                self.assertIs(res["ok"], ok, res["errors"])
                if not ok:
                    self.assertEqual(res["results"][0]["reasons"], [
                        "repository inventory exceeded 4000 files or could not be listed; unlisted files are "
                        "unverifiable"])


class TestProbeHermesHome(unittest.TestCase):
    def test_a_hermes_query_in_a_fresh_home_starts_no_detached_installer(self) -> None:
        # Hermes's boot spawns its detached default-plugin installer only when this policy allows it; that child
        # outlived the probe and raced its `trap "rm -rf $d" EXIT` cleanup (CI run 48987510604).
        policy = ("import os, pathlib; from hermes_cli.default_plugins import fetch_policy; "
                  "print(fetch_policy(pathlib.Path(os.environ['HERMES_HOME'])))")
        import hermes_cli

        hermes_root = str(Path(hermes_cli.__file__).resolve().parent.parent)
        with isolated_hermes_home() as home:
            repo, fresh = home / "repo", home / "fresh-home"
            repo.mkdir()
            fresh.mkdir()
            command = (f"HERMES_HOME={shlex.quote(str(fresh))} PYTHONPATH={shlex.quote(hermes_root)} "
                       f"{shlex.quote(sys.executable)} -c {shlex.quote(policy)}")
            res = rop.run_read_only_probe(repo, command, [], False, 60)
            self.assertTrue(res["ok"], res["reasons"])
            self.assertEqual([run["stdout"] for run in res["runs"]], ["denied\n", "denied\n"], res["runs"])
            self.assertEqual(list(fresh.iterdir()), [])



if __name__ == "__main__":
    unittest.main()
