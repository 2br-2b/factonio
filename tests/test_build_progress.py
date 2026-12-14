"""`build_progress` on running Build Cards in both status surfaces (`factonio_status`, `hermes factonio status`).

The pure core (`metrics.build_progress`) is tested directly; the 12 Specification examples run against real Kanban
claims whose worktrees Hermes creates (`claim_task` then `_resolve_worktree_workspace`, the dispatcher's order).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import _cli, _commit, _git, _git_env, _tools

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.metrics.build_progress import (  # noqa: E402  (after the src path insert)
    LABELS,
    UNKNOWN_REASONS,
    BuildEvidence,
    build_progress,
    card_stamps,
    progress_key,
    start_reference,
)

WS = "acme-app-progress"
NO_CHANGES = "Active · no deliverable observed"
SECRET_FILE = "secret-notes-7f3a.txt"
SECRET_COMMENT = "private comment body 9c1e"
NULL = "0" * 40
A, B, C = "a" * 40, "b" * 40, "c" * 40


def _ev(**kw: Any) -> BuildEvidence:
    base = {"card_id": "t_1", "run_id": 7, "head": "1" * 40, "base": "main", "commits_beyond_base": 0,
            "uncommitted_paths": 0, "start_reference": "worktree_created", "branch_changed_since_start": False,
            "diff_id": "empty"}
    return BuildEvidence(**{**base, **kw})


class TestBuildProgressCore(unittest.TestCase):
    """Zero-I/O decision table, wire shape and key (also the `mutation-core` target tests)."""

    def test_state_table_first_match_wins(self):
        cases = [
            (_ev(run_id=None), "unknown", ["run_unresolved"]),
            (_ev(unreadable="base_unresolved"), "unknown", ["base_unresolved"]),
            (_ev(unreadable="anything else"), "unknown", ["git_failed"]),
            (_ev(commits_beyond_base=None), "unknown", ["git_failed"]),
            (_ev(uncommitted_paths=None), "unknown", ["git_failed"]),
            (_ev(start_reference="reflog", branch_changed_since_start=None), "unknown", ["git_failed"]),
            (_ev(), "no_changes", ["clean_worktree", "no_commits_beyond_base", "worktree_created_by_run"]),
            (_ev(start_reference=None, branch_changed_since_start=None), "no_changes",
             ["clean_worktree", "no_commits_beyond_base"]),
            (_ev(commits_beyond_base=2, start_reference=None, branch_changed_since_start=None),
             "changes_unattributed", ["clean_worktree", "commits_beyond_base", "start_reference_missing"]),
            (_ev(commits_beyond_base=1, branch_changed_since_start=True), "changes_this_run",
             ["branch_changed_since_start", "clean_worktree", "commits_beyond_base", "worktree_created_by_run"]),
            (_ev(uncommitted_paths=1), "changes_this_run",
             ["no_commits_beyond_base", "uncommitted_changes", "worktree_created_by_run"]),
            (_ev(uncommitted_paths=3, start_reference="reflog"), "changes_unattributed",
             ["no_commits_beyond_base", "uncommitted_changes", "uncommitted_not_attributable"]),
            (_ev(commits_beyond_base=1), "inherited_changes_only",
             ["branch_unchanged_since_start", "clean_worktree", "commits_beyond_base", "worktree_created_by_run"]),
            (_ev(commits_beyond_base=1, start_reference="reflog"), "inherited_changes_only",
             ["branch_unchanged_since_start", "clean_worktree", "commits_beyond_base"]),
        ]
        for ev, state, reasons in cases:
            with self.subTest(ev=ev):
                out = build_progress(ev)
                self.assertEqual((out["state"], out["reasons"]), (state, reasons))
                self.assertEqual((out["label"], out["caveat"]), LABELS[state])

    def test_wire_shape_evidence_and_milestone(self):
        out = build_progress(_ev(head="0123456789abcdef" * 2 + "01234567", milestone_at=1700, start_reference="bogus"))
        self.assertEqual(list(out), ["state", "label", "caveat", "run_id", "reasons", "evidence", "milestone", "key"])
        self.assertEqual(out["evidence"], {"head": "0123456789ab", "base": "main", "commits_beyond_base": 0,
                                           "uncommitted_paths": 0, "start_reference": None,
                                           "branch_changed_since_start": False})
        self.assertEqual(out["milestone"], {"kind": "worker_comment", "at": 1700})
        self.assertEqual(out["run_id"], 7)
        self.assertRegex(out["key"], r"^bp_[0-9a-f]{16}$")
        unknown = build_progress(_ev(unreadable="git_failed", head=None, commits_beyond_base=None))
        self.assertEqual((unknown["evidence"]["head"], unknown["milestone"]), (None, None))
        self.assertIn("stall", LABELS["no_changes"][1])
        self.assertEqual(UNKNOWN_REASONS, {"run_unresolved", "workspace_unavailable", "repository_unregistered",
                                           "base_unresolved", "git_failed"})

    def test_key_ignores_head_and_tracks_every_identity_field(self):
        base = build_progress(_ev(commits_beyond_base=1, diff_id="d1"))
        self.assertEqual(base["key"], build_progress(_ev(commits_beyond_base=1, diff_id="d1", head="9" * 40))["key"])
        for change in ({"card_id": "t_2"}, {"run_id": 8}, {"diff_id": "d2"}, {"commits_beyond_base": 2},
                       {"uncommitted_paths": 1}, {"milestone_at": 5}, {"branch_changed_since_start": True},
                       {"start_reference": "reflog"}):
            with self.subTest(change=change):
                self.assertNotEqual(build_progress(_ev(**{"commits_beyond_base": 1, "diff_id": "d1", **change}))["key"],
                                    base["key"])
        ev = _ev()
        self.assertEqual(progress_key("t_1", 7, "no_changes", [], ev, None),
                         progress_key("t_1", 7, "no_changes", [], ev, None))
        self.assertNotEqual(progress_key("t_1", 7, "no_changes", [], ev, None),
                            progress_key("t_1", 7, "unknown", [], ev, None))
        self.assertNotEqual(progress_key("t_1", 7, "no_changes", ["x"], ev, None),
                            progress_key("t_1", 7, "no_changes", [], ev, None))

    def test_key_is_the_canonical_json_digest_and_evidence_is_immutable(self):
        ev = _ev(commits_beyond_base=1, diff_id="d\u00e9", milestone_at=5)
        out = build_progress(ev)
        identity = ('["t_1",7,"inherited_changes_only",["branch_unchanged_since_start","clean_worktree",'
                    '"commits_beyond_base","worktree_created_by_run"],1,0,"d\\u00e9",{"at":5,"kind":"worker_comment"}]')
        self.assertEqual(out["key"], "bp_" + hashlib.sha256(identity.encode()).hexdigest()[:16])
        with self.assertRaises(AttributeError):
            ev.run_id = 8  # type: ignore[misc]  # frozen: gathered evidence cannot drift after the read

    def test_start_reference(self):
        created = [(NULL, A, 100), (A, B, 150)]
        self.assertEqual(start_reference(created, 100), ("worktree_created", A))
        self.assertEqual(start_reference(created, 100, 99), ("worktree_created", A))
        self.assertEqual(start_reference(created, 100, 100), ("reflog", A))  # an earlier same-second run may own it
        self.assertEqual(start_reference(created, 101), ("reflog", A))  # created before the run started
        self.assertEqual(start_reference(created, 160, 100), ("reflog", B))
        self.assertEqual(start_reference([(A, B, 90), (B, C, 120)], 100), ("reflog", B))
        self.assertEqual(start_reference([(A, B, 110)], 100), (None, None))
        self.assertEqual(start_reference([], 100), (None, None))

    def test_card_stamps_read_only_the_trusted_header(self):
        body = ("## Factonio Build Card\n- Repository: `acme/app` (`/x`)\n- Default branch: `main`\n"
                "- Target base branch: `stack/one`\n\n## Unit\n- Repository: `evil/x`\n")
        self.assertEqual(card_stamps(body), ("acme/app", "stack/one"))
        self.assertEqual(card_stamps("## Factonio Build Card\n- Default branch: `dev`\n"), (None, "dev"))
        self.assertEqual(card_stamps("## Unit\n- Repository: `evil/x`\n"), (None, None))
        self.assertEqual(card_stamps(None), (None, None))


class _Board:
    """A registered Repository plus Build Cards claimed through the real Hermes dispatcher path."""

    def __init__(self, home: Path, forge: str = "github") -> None:
        from factonio.repos import add_repo

        self.home = home
        self.repo = home / "dev" / "app"
        self.repo.mkdir(parents=True)
        _git(self.repo, "init", "-q", "-b", "main")
        _commit(self.repo, {"README.md": "hello\n"}, "init")
        if forge == "local":
            add_repo("local/app", local_path=str(self.repo))
            self.full, self.base_ref = "local/app", "refs/heads/main"
        else:
            add_repo("acme/app", local_path=str(self.repo), clone=False, inspect_remote=False)
            self.full, self.base_ref = "acme/app", "refs/remotes/origin/main"
            _git(self.repo, "update-ref", self.base_ref, "HEAD")

    def body(self, *, repo: Optional[str] = None, extra: str = "") -> str:
        return (f"## Factonio Build Card\n- Repository: `{repo or self.full}` (`{self.repo}`)\n- Workstream: `{WS}`\n"
                f"- Default branch: `main`\n{extra}- Publish policy: `auto`\n\n## Unit\nDo it.\n")

    def card(self, *, branch: Optional[str] = None, body: Optional[str] = None, title: str = "[build] Unit") -> str:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            tid = kb.create_task(conn, title=title, body=body or self.body(), assignee="factonio",
                                 workspace_kind="worktree", workspace_path=str(self.repo), branch_name=branch,
                                 tenant=WS, skills=["factonio:build"] if title.startswith("[build]") else None)
        self.claim(tid)
        return tid

    def claim(self, tid: str) -> Path:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_workspace as kbw
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            task = kb.claim_task(conn, tid)
            assert task is not None
            ws, _branch = kbw._resolve_worktree_workspace(task)
            kbw.set_workspace_path(conn, tid, ws)
        return Path(ws)

    def reclaim(self, tid: str) -> Path:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            self_ok = kb.reclaim_task(conn, tid, reason="test")
            assert self_ok
        time.sleep(1.05)  # the second run starts in a later second than the first
        return self.claim(tid)

    def ws(self, tid: str) -> Path:
        return self.repo / ".worktrees" / tid

    def advance_base(self) -> None:
        """A commit lands on the base (another Change merged)."""
        side = self.home / "dev" / "side"
        if not side.exists():
            _git(self.repo, "worktree", "add", "-q", "--detach", str(side), self.base_ref)
        _git(side, "checkout", "-q", "--detach", self.base_ref)
        sha = _commit(side, {f"base-{time.time_ns()}.txt": "base\n"}, "base moves")
        _git(self.repo, "update-ref", self.base_ref, sha)

    def heartbeat(self, tid: str, n: int) -> None:
        from hermes_cli import kanban_db_dispatch as kbd
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            for _ in range(n):
                assert kbd.heartbeat_worker(conn, tid, note=f"hb note {SECRET_COMMENT}")

    def comment(self, tid: str, author: str, body: str) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            kb.add_comment(conn, tid, author, body)

    def progress(self, tid: Optional[str] = None) -> Any:
        from factonio.orchestrator import workstream_status

        cards = {c["id"]: c for c in workstream_status(workstream=WS)["cards"]}
        return cards if tid is None else cards[tid]["build_progress"]


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        ctx = isolated_hermes_home()
        self.home = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        env = _git_env()
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        self.board = _Board(self.home)

    def assert_state(self, out: dict[str, Any], state: str, attribution: list[str]) -> None:
        self.assertEqual(out["state"], state, out)
        self.assertEqual([r for r in out["reasons"] if r not in {
            "commits_beyond_base", "no_commits_beyond_base", "uncommitted_changes", "clean_worktree"}], attribution)


class TestBuildProgressExamples(_Case):
    def test_01_incident_and_02_legitimate_baseline_are_identical_controls(self):
        b = self.board
        incident = b.card()
        b.advance_base()
        _git(b.ws(incident), "merge", "-q", "--ff-only", b.base_ref)  # the worktree fast-forwards to the base
        b.heartbeat(incident, 300)
        out1 = b.progress(incident)
        self.assert_state(out1, "no_changes", ["worktree_created_by_run"])
        self.assertEqual(out1["label"], NO_CHANGES)
        self.assertIn("Not evidence of a stall", out1["caveat"])

        legit = b.card()
        for args in (("status",), ("log", "-3"), ("diff",), ("fetch", "--dry-run", ".")):
            _git(b.ws(legit), *args, check=False)
        (self.home / "scratch").mkdir()
        (self.home / "scratch" / SECRET_FILE).write_text("benchmark\n", encoding="utf-8")
        out2 = b.progress(legit)
        self.assertEqual({k: out2[k] for k in ("state", "label", "caveat", "reasons")},
                         {k: out1[k] for k in ("state", "label", "caveat", "reasons")})

    def test_03_fresh_worktree_with_an_uncommitted_file(self):
        tid = self.board.card()
        (self.board.ws(tid) / SECRET_FILE).write_text("x\n", encoding="utf-8")
        out = self.board.progress(tid)
        self.assert_state(out, "changes_this_run", ["worktree_created_by_run"])
        self.assertEqual(out["evidence"]["uncommitted_paths"], 1)

    def test_04_fresh_worktree_with_one_commit(self):
        tid = self.board.card()
        _commit(self.board.ws(tid), {"feature.py": "x = 1\n"}, "feat")
        out = self.board.progress(tid)
        self.assert_state(out, "changes_this_run", ["branch_changed_since_start", "worktree_created_by_run"])
        self.assertEqual((out["evidence"]["commits_beyond_base"], out["evidence"]["uncommitted_paths"]), (1, 0))

    def _seeded(self, inherited: str = "y = 2\n", files: Optional[dict[str, str]] = None) -> str:
        b = self.board
        _git(b.repo, "branch", "seed", b.base_ref)
        side = self.home / "dev" / "seed"
        _git(b.repo, "worktree", "add", "-q", str(side), "seed")
        _commit(side, files or {"inherited.py": inherited}, "inherited")
        _git(b.repo, "worktree", "remove", "--force", str(side))
        return b.card(branch="seed")

    def test_05_06_07_seeded_branch_rebase_keeps_key_new_commit_changes_it(self):
        b = self.board
        tid = self._seeded()
        out5 = b.progress(tid)
        self.assert_state(out5, "inherited_changes_only", ["branch_unchanged_since_start", "worktree_created_by_run"])
        self.assertEqual(out5["label"], LABELS["inherited_changes_only"][0])

        b.advance_base()
        _git(b.ws(tid), "rebase", "-q", b.base_ref)
        out6 = b.progress(tid)
        self.assert_state(out6, "inherited_changes_only", ["branch_unchanged_since_start", "worktree_created_by_run"])
        self.assertNotEqual(out6["evidence"]["head"], out5["evidence"]["head"])
        self.assertEqual(out6["key"], out5["key"])

        _commit(b.ws(tid), {"new.py": "z = 3\n"}, "new work")
        self.assert_state(b.progress(tid), "changes_this_run", ["branch_changed_since_start", "worktree_created_by_run"])

    def test_06_nearby_upstream_edits_and_diff_settings_keep_inherited_identity(self):
        b = self.board
        lines = "".join(f"{w}\n" for w in ("one", "two", "three", "four", "five", "six", "seven"))
        _commit(b.repo, {"seven.txt": lines}, "seven lines")
        _git(b.repo, "update-ref", b.base_ref, "HEAD")
        tid = self._seeded(files={"seven.txt": lines.replace("four", "BRANCH")})
        ws = b.ws(tid)
        start = b.progress(tid)
        self.assert_state(start, "inherited_changes_only", ["branch_unchanged_since_start", "worktree_created_by_run"])
        side = self.home / "dev" / "side"
        _git(b.repo, "worktree", "add", "-q", "--detach", str(side), b.base_ref)
        for upstream in (lines.replace("one", "UPSTREAM"), "zero\n-1\n" + lines.replace("one", "UPSTREAM")):
            _commit(side, {"seven.txt": upstream}, "upstream nearby edit")
            _git(b.repo, "update-ref", b.base_ref, _git(side, "rev-parse", "HEAD"))
            _git(ws, "rebase", "-q", b.base_ref)  # clean: only the diff context and line numbers move
            out = b.progress(tid)
            self.assertEqual((out["state"], out["key"]), (start["state"], start["key"]), out)
        for key, value in (("diff.context", "9"), ("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true"),
                           ("diff.algorithm", "patience"), ("diff.renames", "copies"), ("diff.relative", "true"),
                           ("color.ui", "always"), ("diff.indentHeuristic", "false"), ("diff.orderFile", "/dev/null"),
                           ("diff.suppressBlankEmpty", "true"), ("diff.interHunkContext", "20")):
            _git(ws, "config", key, value)
        self.assertEqual(b.progress(tid)["key"], start["key"])

    def test_06_whitespace_only_amend_of_an_inherited_commit_is_a_change(self):
        b = self.board
        tid = self._seeded('VALUE = "a b"\n')
        ws = b.ws(tid)
        before = b.progress(tid)
        self.assert_state(before, "inherited_changes_only", ["branch_unchanged_since_start", "worktree_created_by_run"])
        (ws / "inherited.py").write_text('VALUE = "ab"\n', encoding="utf-8")
        _git(ws, "commit", "-q", "--amend", "-am", "inherited")
        out = b.progress(tid)
        self.assert_state(out, "changes_this_run", ["branch_changed_since_start", "worktree_created_by_run"])
        self.assertEqual(out["evidence"]["commits_beyond_base"], 1)
        self.assertNotEqual(out["key"], before["key"])

    def test_06_base_moving_during_the_read_uses_one_base_commit(self):
        from factonio.metrics import build_progress_evidence as bpe

        b = self.board
        tid = self._seeded()
        head = _git(b.ws(tid), "rev-parse", "HEAD")
        real, merge_bases = bpe.run_git_ro, []

        def base_lands_mid_read(args: list[str], **kw: Any) -> Any:
            if "merge-base" in args:
                merge_bases.append(args)
                if len(merge_bases) == 2:  # the branch merges into the base between the two diff reads
                    _git(b.repo, "update-ref", b.base_ref, head)
            return real(args, **kw)

        with mock.patch.object(bpe, "run_git_ro", base_lands_mid_read):
            out = b.progress(tid)
        self.assertEqual(len(merge_bases), 2)
        self.assert_state(out, "inherited_changes_only", ["branch_unchanged_since_start", "worktree_created_by_run"])
        self.assertEqual(out["evidence"]["commits_beyond_base"], 1)

    def test_07_binary_only_change_counts(self):
        tid = self._seeded()
        ws = self.board.ws(tid)
        (ws / "blob.bin").write_bytes(b"\x00\x01")
        _git(ws, "add", "blob.bin")
        _git(ws, "commit", "-q", "-m", "bin")
        base_key = self.board.progress(tid)["key"]
        self.assert_state(self.board.progress(tid), "changes_this_run",
                          ["branch_changed_since_start", "worktree_created_by_run"])
        (ws / "blob.bin").write_bytes(b"\x00\x02")
        _git(ws, "commit", "-q", "-am", "bin2")
        self.assertNotEqual(self.board.progress(tid)["key"], base_key)

    def test_08_09_second_run_on_a_kept_worktree(self):
        b = self.board
        tid = b.card()
        _commit(b.ws(tid), {"first.py": "a = 1\n"}, "first run")
        first = b.progress(tid)
        self.assert_state(first, "changes_this_run", ["branch_changed_since_start", "worktree_created_by_run"])
        ws = b.reclaim(tid)
        self.assertEqual(ws, b.ws(tid))
        out8 = b.progress(tid)
        self.assert_state(out8, "inherited_changes_only", ["branch_unchanged_since_start"])
        self.assertEqual(out8["evidence"]["start_reference"], "reflog")
        self.assertGreater(out8["run_id"], first["run_id"])
        self.assertNotEqual(out8["key"], first["key"])

        (ws / SECRET_FILE).write_text("who wrote me?\n", encoding="utf-8")
        self.assert_state(b.progress(tid), "changes_unattributed", ["uncommitted_not_attributable"])

    def test_10_commits_present_head_history_expired(self):
        tid = self.board.card()
        ws = self.board.ws(tid)
        _commit(ws, {"f.py": "x\n"}, "work")
        Path(_git(ws, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD")).unlink()
        out = self.board.progress(tid)
        self.assert_state(out, "changes_unattributed", ["start_reference_missing"])
        self.assertIsNone(out["evidence"]["start_reference"])
        self.assertIsNone(out["evidence"]["branch_changed_since_start"])

    def test_11_unreadable_evidence_is_unknown_with_one_reason(self):
        b = self.board
        gone = b.card()
        unregistered = b.card(body=b.body(repo="other/unknown"))
        no_base = b.card(body=b.body(extra="- Target base branch: `missing-base`\n"))
        broken = b.card()
        (b.ws(broken) / ".git").write_text("gitdir: /nonexistent/factonio-test\n", encoding="utf-8")
        unborn = b.card()
        unresolved = b.card()
        shutil.rmtree(b.ws(gone))
        Path(_git(b.ws(unborn), "rev-parse", "--path-format=absolute", "--git-dir"), "HEAD").write_text(
            "ref: refs/heads/never-born\n", encoding="utf-8")
        with closing(sqlite3.connect(self.home / "kanban.db")) as conn, conn:
            conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (unresolved,))
        cards = b.progress()
        expected = {gone: "workspace_unavailable", unregistered: "repository_unregistered",
                    no_base: "base_unresolved", broken: "workspace_unavailable", unborn: "git_failed",
                    unresolved: "run_unresolved"}
        for tid, reason in expected.items():
            with self.subTest(reason=reason):
                out = cards[tid]["build_progress"]
                self.assertEqual((out["state"], out["reasons"]), ("unknown", [reason]))
                self.assertEqual(out["label"], LABELS["unknown"][0])

    def test_12_milestone_only_from_the_assignee_and_no_text(self):
        b = self.board
        tid = b.card()
        b.comment(tid, "default", f"orchestrator {SECRET_COMMENT}")
        self.assertIsNone(b.progress(tid)["milestone"])
        b.comment(tid, "factonio", f"worker {SECRET_COMMENT}")
        out = b.progress(tid)
        self.assert_state(out, "no_changes", ["worktree_created_by_run"])
        self.assertEqual(out["milestone"]["kind"], "worker_comment")
        self.assertIsInstance(out["milestone"]["at"], int)
        self.assertNotIn(SECRET_COMMENT, json.dumps(b.progress()))


class TestBuildProgressSurfaces(_Case):
    def test_heartbeats_change_nothing(self):
        tid = self.board.card()
        _commit(self.board.ws(tid), {"f.py": "x\n"}, "work")
        before = self.board.progress(tid)
        self.board.heartbeat(tid, 25)
        self.assertEqual(self.board.progress(tid), before)

    def test_only_running_build_cards_carry_the_object(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        b = self.board
        build = b.card()
        verify = b.card(title="[verify:code] acme/app#1")
        with connect_closing() as conn:
            done = kb.create_task(conn, title="[build] done", body=b.body(), assignee="factonio", tenant=WS,
                                  skills=["factonio:build"])
        cards = b.progress()
        self.assertIsInstance(cards[build]["build_progress"], dict)
        self.assertIsNone(cards[verify]["build_progress"])
        self.assertIsNone(cards[done]["build_progress"])

    def test_both_surfaces_agree_and_text_appends_the_label(self):
        b = self.board
        clean = b.card()
        dirty = b.card()
        (b.ws(dirty) / SECRET_FILE).write_text("x\n", encoding="utf-8")
        api = b.progress()
        tool = json.loads(_tools()["factonio_status"]["handler"]({"workstream": WS}))
        code, js, _ = _cli()("status", "--workstream", WS, "--json")
        self.assertEqual(code, 0)
        cli = {c["id"]: c for c in json.loads(js)["cards"]}
        for tid in (clean, dirty):
            self.assertEqual(tool["cards"][[c["id"] for c in tool["cards"]].index(tid)]["build_progress"],
                             api[tid]["build_progress"])
            self.assertEqual(cli[tid]["build_progress"], api[tid]["build_progress"])
        code, text, err = _cli()("status", "--workstream", WS)
        self.assertEqual((code, err), (0, ""))
        lines = {tid: next(line for line in text.splitlines() if tid in line) for tid in (clean, dirty)}
        self.assertTrue(lines[clean].endswith(f" [{NO_CHANGES}]"), lines[clean])
        self.assertTrue(lines[dirty].endswith(f" [{LABELS['changes_this_run'][0]}]"), lines[dirty])
        blob = json.dumps(api)
        for secret in (SECRET_FILE, str(b.ws(dirty)), str(b.repo)):
            self.assertNotIn(secret, json.dumps([c["build_progress"] for c in api.values()]))
        self.assertIn(clean, blob)

    def test_local_forge_uses_the_local_base_branch(self):
        board = _Board(self.home / "local-home", forge="local")
        tid = board.card()
        _commit(board.ws(tid), {"f.py": "x\n"}, "work")
        out = board.progress(tid)
        self.assert_state(out, "changes_this_run", ["branch_changed_since_start", "worktree_created_by_run"])
        self.assertEqual(out["evidence"]["base"], "main")

    def test_status_is_read_only_and_offline(self):
        b = self.board
        clean = b.card()
        dirty = b.card()
        (b.ws(dirty) / SECRET_FILE).write_text("x\n", encoding="utf-8")
        _commit(b.ws(clean), {"f.py": "x\n"}, "work")
        b.comment(clean, "factonio", "note")
        later = time.time() + 5
        os.utime(b.ws(clean) / "README.md", (later, later))  # stat-dirty: a locking `git status` rewrites the index

        def snapshot() -> dict[str, str]:
            # SQLite's -wal / -shm sidecars appear on any read-only WAL open (`thread_cards` already); rows are
            # compared through a full dump instead.
            out = {}
            for root, _dirs, files in os.walk(self.home):
                for name in files:
                    path = Path(root) / name
                    if not name.endswith(("-shm", "-wal")) and not path.is_symlink():
                        out[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
            with closing(sqlite3.connect(f"{(self.home / 'kanban.db').as_uri()}?mode=ro", uri=True)) as conn:
                out["rows"] = hashlib.sha256("\n".join(conn.iterdump()).encode()).hexdigest()
            return out

        before = snapshot()
        with mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network call")):
            b.progress()
            _cli()("status", "--workstream", WS)
        self.assertEqual(snapshot(), before)

    def test_unreadable_store_keeps_null(self):
        from factonio.metrics.build_progress_evidence import build_progress_for_cards

        cards = [{"id": "t_x", "status": "running", "phase": "build"}]
        self.assertEqual(build_progress_for_cards(self.home / "missing.db", cards), {})
        (self.home / "bad.db").write_bytes(b"not a database" * 100)
        self.assertEqual(build_progress_for_cards(self.home / "bad.db", cards), {})


if __name__ == "__main__":
    unittest.main()
