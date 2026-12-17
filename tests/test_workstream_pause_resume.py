"""Workstream pause (#476 Unit 1), resume correctness (review findings 17-26; owner decision d_26a3bed82418).

Resume never unblocks a Card stopped by the pause before the hold is complete; a replacement hold never outlives a
refused resume row and only a hold the resume completed finishes it; resume verifies each Unit's exact recorded commit
without its live branch; Build targets come from structured facts and later restacks match by repository and target;
Formal Check Cards are Verify Cards; round accounting reads canonical and legacy evidence and retires superseded
lanes; finalization reconciles the fresh rounds against a final board read; every post-row failure returns one
consistent incomplete result; pending decisions are read on the governing board; pause evidence lists every sent
forge operation.

Every case drives the owner CLI (`handle_cli`) or the orchestrator entry points with real stores, git and Mechanical
Verification (never stubbed); faults are injected only at the failing step.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import unittest
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests.test_workstream_pause import (  # noqa: E402
    SHA_A,
    SHA_B,
    WS,
    _board,
    _branch,
    _create,
    _dispatch,
    _finish_build,
    _open_holds,
    _register_repo,
    _rows,
    _status,
    _verify_card,
    _verify_cards,
)
from tests.test_workstream_pause_state import _commit_denied, _failing  # noqa: E402
from tests.test_workstream_pause_stores import _cli  # noqa: E402

STOPPED = f"workstream_paused: feat@{SHA_A}"


@contextlib.contextmanager
def _paused() -> Iterator[dict[str, Any]]:
    """A real repository: Build B finishes on ``feat`` while the Workstream is paused; queued Card Q is held, and
    Card S, running when the pause was recorded, then blocks with a ``workstream_paused:`` reason."""
    from hermes_cli import kanban_db as kb

    from factonio.orchestrator import pause_actions as A

    with isolated_hermes_home(stores=True) as home:
        repo, entry = _register_repo(home)
        head = _branch(repo, "feat")
        with _board() as conn:
            build = _create(conn, "[build] feature")
            stopped = _create(conn, "[define] other work", skill="factonio:define")
            for card in (build, stopped):
                kb.claim_task(conn, card)
            queued = _create(conn, "[define] queued", skill="factonio:define")
        decision = A.pause_workstream(WS)["decision_id"]
        _finish_build(build, entry, "feat", head)
        with _board() as conn:
            assert kb.block_task(conn, stopped, reason=STOPPED, kind="needs_input")
        yield {"home": home, "repo": repo, "entry": entry, "head": head, "build": build, "queued": queued,
               "stopped": stopped, "decision": decision}


def _lanes() -> list[tuple[str, str]]:
    return sorted((c["title"].split()[0], c["status"]) for c in _verify_cards())


def _paused_status() -> Any:
    from factonio.orchestrator.panel import workstream_status

    return workstream_status(workstream=WS)["paused"]


def _git(repo: Any, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _spawn_row(ctx: dict[str, Any], **evidence: Any) -> None:
    from factonio import trail

    trail.record_transition("spawn_verify", workstream=WS, repo_slug=ctx["entry"]["slug"], phase="verify",
                            why="round", result="spawned", evidence={"branch": "feat", "head_sha": ctx["head"],
                                                                     **evidence})


def _done(*cards: str) -> None:
    from hermes_cli import kanban_db as kb

    with _board() as conn:
        for card in cards:
            assert kb.complete_task(conn, card, result="pass", summary="pass", force=True)


class TestReleaseOnlyWithTheHold(unittest.TestCase):
    """Finding 17: a Card stopped by the pause is unblocked only under the hold, released with it."""

    def test_a_failed_hold_completion_leaves_the_stopped_card_unstarted(self):
        from hermes_cli import kanban_db as kb

        real = kb.complete_task
        with _paused() as ctx:
            [hold] = _open_holds()

            def refuse_hold(conn: Any, task_id: str, **kw: Any) -> bool:
                return False if task_id == hold else real(conn, task_id, **kw)

            with mock.patch.object(kb, "complete_task", side_effect=refuse_hold):
                first = _cli("resume", WS)
            self.assertEqual((first["rc"], first["ok"], first["paused"], first["resume_incomplete"],
                              first["blocked_by"]), (1, False, True, True, "state_unknown"))
            self.assertIn(f"completing the hold Card {hold} failed", first["error"])
            self.assertIn(_status(ctx["stopped"]), ("blocked", "todo"))
            self.assertEqual((_dispatch(3), _paused_status(), _open_holds()), ([], True, [hold]))
            second = _cli("resume", WS)
            self.assertEqual((second["rc"], second["ok"], second["already_resumed"]), (0, True, False))
            self.assertEqual((_status(ctx["stopped"]), _status(ctx["queued"]), _open_holds()), ("ready", "ready", []))
            self.assertEqual(len(_rows("resume_workstream")), 1)

    def test_the_pause_output_and_the_cli_guide_state_the_external_unblock_limit(self):
        from factonio.entrypoints.commands import handle_cli, setup_parser

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                _create(conn, "[define] queued", skill="factonio:define")
            parser = argparse.ArgumentParser()
            setup_parser(parser)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                handle_cli(parser.parse_args(["pause", WS]), PLUGIN_ROOT)
        self.assertIn("unblock_task", out.getvalue())
        self.assertIn("unblock_task", (PLUGIN_ROOT / "docs" / "cli-and-tools.md").read_text(encoding="utf-8"))


class TestTheHoldCompletionIsTheCommitBoundary(unittest.TestCase):
    """Code Check t_81cadf4c finding 2: the hold completion commits the release, so a read that fails after it (the
    board's release check, the hold or summary read) never reports the released Workstream paused or its Cards held:
    resume returns ``ok`` with the committed release and unblock evidence and names the failed read in ``warnings``;
    the Workstream runs and a repeat finds it resumed. A failure before the completion stays an incomplete resume."""

    def test_a_read_failing_after_the_release_reports_the_committed_resume(self):
        from factonio.orchestrator import pause as P, pause_resume as R

        for name, warned in (("workstream_tasks", True), ("released_hold_pauses", True), ("_final", False)):
            with self.subTest(read=name):
                self._fault_after_release([m for m in (P, R) if hasattr(m, name)], name, warned)

    def _fault_after_release(self, modules: list[Any], name: str, warned: bool) -> None:
        from hermes_cli import kanban_db as kb

        from factonio.verification.pause import HOLD_RELEASED_RESULT

        real_complete, real_read = kb.complete_task, getattr(modules[0], name)
        released: list[str] = []

        def complete(conn: Any, task_id: str, **kw: Any) -> bool:
            done = real_complete(conn, task_id, **kw)
            if done and kw.get("result") == HOLD_RELEASED_RESULT:
                released.append(task_id)
            return done

        def read(*args: Any, **kw: Any) -> Any:
            if released:
                raise sqlite3.OperationalError("disk I/O error (after the release)")
            return real_read(*args, **kw)

        with _paused() as ctx:
            with contextlib.ExitStack() as faults:
                faults.enter_context(mock.patch.object(kb, "complete_task", side_effect=complete))
                for module in modules:
                    faults.enter_context(mock.patch.object(module, name, side_effect=read))
                res = _cli("resume", WS)
            self.assertEqual((res["rc"], res["ok"], res["paused"], res["resume_incomplete"], res.get("blocked_by")),
                             (0, True, False, False, None), res)
            self.assertEqual((res["released"], res["unblocked"], len(res["started"])),
                             ([ctx["queued"]], [ctx["stopped"]], 2), res)
            self.assertEqual([w["read"] for w in res["warnings"]],
                             ["the board kanban.db after the release"] if warned else [])
            self.assertTrue(all("disk I/O error" in w["error"] for w in res["warnings"]), res)
            self.assertEqual((_paused_status(), _open_holds(), _status(ctx["queued"]), _status(ctx["stopped"])),
                             (False, [], "ready", "ready"))
            again = _cli("resume", WS)
            self.assertEqual((again["rc"], again["already_resumed"]), (0, True), again)
            self.assertEqual(sorted(_dispatch(3)), sorted([ctx["queued"], ctx["stopped"],
                                                           *(c["card_id"] for c in res["started"])]))


class TestResumeHasOneCommitPoint(unittest.TestCase):
    """Code Check t_e1acf149 findings 1 and 2: the durable completion of the hold Card is resume's one commit point.
    Hermes's ``complete_task`` commits the hold, then clears failure counters, recomputes readiness, cleans up and
    re-reads the Card; a failure in that post-commit work is read back from the hold Card and reported as the
    committed resume with a warning, never as paused. The summary is read after the under-hold unblocks."""

    def test_a_hermes_failure_after_the_hold_commits_reports_the_committed_resume(self):
        for stage in (None, "get_task", "_clear_failure_counter", "recompute_ready", "_cleanup_workspace"):
            with self.subTest(stage=stage):
                self._fault_inside_completion(stage)

    def _fault_inside_completion(self, stage: Any) -> None:
        from hermes_cli import kanban_db as kb

        with _paused() as ctx:
            [hold] = _open_holds()
            faults: list[str] = []
            with contextlib.ExitStack() as stack:
                if stage is not None:
                    real = getattr(kb, stage)

                    def fail(conn: Any, *args: Any, **kw: Any) -> Any:
                        done = conn.execute("SELECT status FROM tasks WHERE id = ?", (hold,)).fetchone()[0] == "done"
                        if done and not faults:
                            faults.append(stage)
                            raise sqlite3.OperationalError(f"disk I/O error (Hermes post-commit {stage})")
                        return real(conn, *args, **kw)

                    stack.enter_context(mock.patch.object(kb, stage, side_effect=fail))
                res = _cli("resume", WS)
            self.assertEqual(faults, [stage] if stage else [])
            self.assertEqual((res["rc"], res["ok"], res["paused"], res["resume_incomplete"], res.get("blocked_by")),
                             (0, True, False, False, None), res)
            self.assertEqual((res["released"], res["unblocked"], len(res["started"])),
                             ([ctx["queued"]], [ctx["stopped"]], 2), res)
            self.assertEqual([w["read"] for w in res["warnings"]],
                             [f"Hermes's completion of the hold Card {hold}"] if stage else [], res)
            self.assertEqual((_paused_status(), _open_holds()), (False, []))
            again = _cli("resume", WS)
            self.assertEqual((again["rc"], again["already_resumed"]), (0, True), again)
            self.assertEqual(sorted(_dispatch(3)), sorted([ctx["queued"], ctx["stopped"],
                                                           *(c["card_id"] for c in res["started"])]))

    def test_a_completion_that_did_not_commit_stays_paused_and_an_unreadable_one_promises_neither(self):
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_resume as R

        real = kb.complete_task
        with _paused() as ctx:
            [hold] = _open_holds()

            def raises(conn: Any, task_id: str, **kw: Any) -> bool:
                if task_id == hold:
                    raise sqlite3.OperationalError("database is locked")
                return real(conn, task_id, **kw)

            with mock.patch.object(kb, "complete_task", side_effect=raises):
                held = _cli("resume", WS)
                with mock.patch.object(R, "released_hold_pauses", side_effect=sqlite3.OperationalError("disk I/O")):
                    unknown = _cli("resume", WS)
            self.assertEqual((held["rc"], held["ok"], held["paused"], held["resume_incomplete"], held["blocked_by"]),
                             (1, False, True, True, "state_unknown"), held)
            self.assertIn("database is locked", held["error"])
            self.assertEqual((unknown["rc"], unknown["ok"], unknown["paused"], unknown["blocked_by"]),
                             (1, False, None, "state_unknown"), unknown)
            self.assertIn("whether it committed cannot be read", unknown["error"])
            self.assertEqual((_paused_status(), _open_holds(), _dispatch(3)), (True, [hold], []))
            done = _cli("resume", WS)
            self.assertEqual((done["ok"], done["paused"], _status(ctx["stopped"])), (True, False, "ready"), done)

    def test_the_summary_is_read_after_the_cards_the_resume_unblocked(self):
        from factonio.orchestrator.pause_owner import pending_decisions

        with _paused() as ctx:
            self.assertEqual(pending_decisions(WS, None), 1)  # the Card the pause stopped, blocked needs_input
            res = _cli("resume", WS)
            self.assertEqual((res["ok"], res["unblocked"]), (True, [ctx["stopped"]]), res)
            self.assertEqual((res["pending_decisions"], pending_decisions(WS, None)), (0, 0), res)
            self.assertFalse([s for s in res["next_steps"] if "owner decision(s)" in s], res)


class TestTheFinalPendingCountIsReadBeforeTheCommit(unittest.TestCase):
    """Code Check t_488ab8b4 finding 1: the pending owner decisions read after the under-hold unblocks is a fallible
    read before the hold completes. When it fails the hold stays open (``state_unknown`` naming that read) and no
    earlier count is ever reported; a re-run finishes with the count read then."""

    def test_a_final_count_read_failure_keeps_the_hold_open_until_a_rerun(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent):
                self._final_count_fails(persistent)

    def _final_count_fails(self, persistent: bool) -> None:
        from factonio.orchestrator.common import facade

        with _paused() as ctx:
            [hold] = _open_holds()
            real, faults = facade().needs_you_total, []

            def count(*args: Any, **kw: Any) -> Any:
                if _status(ctx["stopped"]) == "todo" and (persistent or not faults):  # after the under-hold unblock
                    faults.append("needs_you_total")
                    raise sqlite3.OperationalError("database is locked (pending owner decisions)")
                return real(*args, **kw)

            with mock.patch.object(facade(), "needs_you_total", side_effect=count):
                res = _cli("resume", WS)
            self.assertTrue(faults)
            self.assertEqual((res["rc"], res["ok"], res["paused"], res["resume_incomplete"], res.get("blocked_by")),
                             (1, False, True, True, "state_unknown"), res)
            self.assertIn("the pending decisions cannot be read (database is locked (pending owner decisions))",
                          res["error"])
            self.assertEqual(res["pending_decisions"], None if persistent else 0, res)
            self.assertFalse([s for s in res["next_steps"] if "owner decision(s)" in s], res)
            self.assertEqual((_paused_status(), _open_holds(), _dispatch(3)), (True, [hold], []))
            done = _cli("resume", WS)
            self.assertEqual((done["rc"], done["ok"], done["paused"], done["pending_decisions"]), (0, True, False, 0),
                             done)
            self.assertEqual((_paused_status(), _open_holds(), _status(ctx["stopped"])), (False, [], "ready"))

    def test_an_unreadable_initial_count_refuses_and_a_readable_one_releases(self):
        from factonio.orchestrator.common import facade

        with _paused() as ctx:
            [hold] = _open_holds()
            with mock.patch.object(facade(), "needs_you_total", side_effect=sqlite3.OperationalError("disk I/O")):
                refused = _cli("resume", WS)
            self.assertEqual((refused["rc"], refused["ok"], refused.get("blocked_by")), (1, False, "state_unknown"))
            self.assertIn("the pending decisions cannot be read (disk I/O)", refused["error"])
            self.assertEqual((_paused_status(), _open_holds(), _status(ctx["stopped"])), (True, [hold], "blocked"))
            res = _cli("resume", WS)
            self.assertEqual((res["ok"], res["paused"], res["pending_decisions"], res["warnings"]), (True, False, 0, []))


class TestTheHoldMarksAFinishedResume(unittest.TestCase):
    """Finding 18: no replacement hold outlives a refused resume row; a hold archived by hand never finishes a
    recorded resume."""

    def test_a_refused_resume_row_leaves_no_replacement_hold(self):
        from hermes_cli import kanban_db as kb

        with _paused():
            with _board() as conn:
                kb.archive_task(conn, _open_holds()[0])
            with _commit_denied():
                res = _cli("resume", WS)
            self.assertEqual((res["rc"], res["ok"], res["blocked_by"]), (1, False, "state_unknown"))
            self.assertEqual((_open_holds(), _rows("resume_workstream"), _verify_cards()), ([], [], []))

    def test_a_hold_archived_after_an_interrupted_resume_keeps_it_unfinished(self):
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_resume as R

        with _paused():
            with _failing("factonio:verify-behavior", OSError("disk full on the Behavior Check")):
                self.assertTrue(R.resume_workstream(WS)["resume_incomplete"])
            with _board() as conn:
                kb.archive_task(conn, _open_holds()[0])
            self.assertTrue(_paused_status())
            res = _cli("resume", WS)
            self.assertEqual((res["ok"], res["already_resumed"]), (True, False), res)
            self.assertEqual(_lanes(), [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])
            self.assertEqual((_open_holds(), len(_rows("resume_workstream")), _paused_status()), ([], 1, False))


class TestResumeVerifiesTheRecordedCommit(unittest.TestCase):
    """Finding 19 and UC25 with Mechanical Verification not stubbed: the round verifies the recorded commit whether
    the branch was deleted or moved; a commit that cannot be verified keeps the resume incomplete, naming both
    heads."""

    def test_a_deleted_or_moved_branch_still_gets_a_round_at_the_recorded_head(self):
        for change in ("deleted", "moved"):
            with self.subTest(change=change), _paused() as ctx:
                if change == "deleted":
                    _git(ctx["repo"], "branch", "-D", "feat")
                else:
                    self.assertNotEqual(_branch(ctx["repo"], "feat", text="later"), ctx["head"])
                res = _cli("resume", WS)
                self.assertEqual((res["rc"], res["ok"]), (0, True), res)
                self.assertEqual(_lanes(), [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])
                [row] = _rows("spawn_verify")
                self.assertEqual(row["evidence"]["head_sha"], ctx["head"])
                self.assertEqual([r["evidence"]["head_sha"] for r in _rows("mechanical_verify")], [ctx["head"]])
                with _board() as conn:
                    body = conn.execute("SELECT body FROM tasks WHERE title LIKE '[verify:code]%'").fetchone()[0]
                self.assertIn(f"rev-parse --verify '{ctx['head']}^{{commit}}'", body)

    def test_a_recorded_commit_that_cannot_be_verified_keeps_the_resume_incomplete(self):
        from hermes_cli import kanban_db as kb

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            live = _branch(repo, "feat")
            with _board() as conn:
                build = _create(conn, "[build] feature")
                kb.claim_task(conn, build)
            _cli("pause", WS)
            _finish_build(build, entry, "feat", SHA_A)  # a commit the checkout does not have
            res = _cli("resume", WS)
            self.assertEqual((res["rc"], res["ok"], res["paused"], res["resume_incomplete"]), (1, False, True, True))
            self.assertIn(f"recorded head {SHA_A}, live head {live}", res["error"])
            self.assertEqual((_verify_cards(), len(_open_holds()), _paused_status()), ([], 1, True))


class TestTargetsFromStructuredFacts(unittest.TestCase):
    """Finding 20: a branch handoff outranks an issue named in the title; a Build with no target refuses; a later
    unscoped restack of the same repository and Change moves the recorded head."""

    def test_a_branch_handoff_with_an_issue_in_its_title_is_verified_on_its_branch(self):
        from hermes_cli import kanban_db as kb

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            head = _branch(repo, "feat")
            with _board() as conn:
                build = _create(conn, "[build] fix acme/svc#42", body="## Factonio Build Card\n- GitHub Issue: "
                                                                     "`acme/svc#42`\n")
                kb.claim_task(conn, build)
            _cli("pause", WS)
            with _board() as conn:
                kb.complete_task(conn, build, result="ok", summary="ok", force=True,
                                 metadata={"repo": entry["repo"], "branch": "feat", "base_branch": "main"})
            res = _cli("resume", WS)
            self.assertEqual((res["rc"], res["ok"]), (0, True), res)
            [row] = _rows("spawn_verify")
            self.assertEqual((row["evidence"]["branch"], row["evidence"]["head_sha"]), ("feat", head))

    def test_a_done_build_without_a_target_refuses_naming_it(self):
        from hermes_cli import kanban_db as kb

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                build = _create(conn, "[build] no target")
                kb.claim_task(conn, build)
            _cli("pause", WS)
            _done(build)
            res = _cli("resume", WS)
            self.assertEqual((res["rc"], res["blocked_by"]), (1, "state_unknown"))
            self.assertIn(f"build {build} recorded no target", res["error"])
            self.assertEqual((_rows("resume_workstream"), _paused_status()), ([], True))

    def test_an_unscoped_restack_of_the_same_change_moves_the_recorded_head(self):
        from factonio.orchestrator import pause_resume as R
        from factonio.repos.restack import _record_restack

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                build = _create(conn, "[build] target", body="## Factonio Build Card\n- Unit: `abc`\n")
            with _board() as conn:
                from hermes_cli import kanban_db as kb

                kb.complete_task(conn, build, result="ok", summary="done", force=True,
                                 metadata={"repo": "acme/sample", "pr_number": 42, "head_sha": SHA_A})
            _record_restack({"ok": True, "pr_number": 42, "new_head_sha": SHA_B, "dry_run": False, "pushed": True},
                            repo_slug="acme/sample", workstream=None, card_id=None, actor="cli")
            with _board() as conn:
                plan = R._plan(conn, WS, "d_x", None)
            self.assertEqual([(s["card_id"], s["pr_number"], s["head_sha"]) for s in plan["start"]],
                             [(build, 42, SHA_B)])


class TestEveryVerifyCardIsInvalidated(unittest.TestCase):
    """Finding 21: a Formal Check Card is a Verify Card: resume archives it with its reason, never releases it."""

    def test_a_formal_check_is_archived_not_released(self):
        with _paused():
            with _board() as conn:
                formal = _create(conn, "[verify:formal] model drift", skill="factonio:verify-formal")
                titled = _create(conn, "[verify:formal] by title", skill="factonio:other")
            res = _cli("resume", WS)
            self.assertTrue(res["ok"], res)
            self.assertEqual((_status(formal), _status(titled)), ("archived", "archived"))
            self.assertTrue({formal, titled} <= {i["card_id"] for i in res["invalidated"]})
            self.assertFalse({formal, titled} & set(res["released"]))


class TestRoundAccounting(unittest.TestCase):
    """Finding 22: completed rounds are read from canonical and legacy evidence, a malformed roster never counts,
    and a partial round's finished lane is retired so no lane keeps two unarchived Cards."""

    def test_a_completed_legacy_round_is_not_rerun(self):
        with _paused() as ctx:
            with _board() as conn:
                code = _verify_card(conn, ctx["entry"], "feat", ctx["head"])
                behavior = _create(conn, "[verify:behavior] feat", skill="factonio:verify-behavior")
            _done(code, behavior)
            _spawn_row(ctx, verify_diff_task_id=code, verify_blackbox_task_id=behavior)
            res = _cli("resume", WS)
            self.assertEqual((res["ok"], res["started"]), (True, []), res)
            self.assertEqual(_lanes(), [("[verify:behavior]", "done"), ("[verify:code]", "done")])

    def test_a_partial_round_leaves_one_unarchived_card_per_lane(self):
        with _paused() as ctx:
            with _board() as conn:
                code = _verify_card(conn, ctx["entry"], "feat", ctx["head"])
                behavior = _create(conn, "[verify:behavior] feat", skill="factonio:verify-behavior")
            _done(code)
            _spawn_row(ctx, verify_code_task_id=code, verify_behavior_task_id=behavior)
            res = _cli("resume", WS)
            self.assertTrue(res["ok"], res)
            self.assertEqual((_status(code), _status(behavior)), ("archived", "archived"))
            self.assertEqual(_lanes(), [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])

    def test_a_malformed_high_rigor_roster_never_counts_as_completed(self):
        with _paused() as ctx:
            with _board() as conn:
                code = _verify_card(conn, ctx["entry"], "feat", ctx["head"])
            _done(code)
            _spawn_row(ctx, rigor="high", panel_lanes=[], verify_code_task_id=code, verify_behavior_task_id=code)
            res = _cli("resume", WS)
            self.assertTrue(res["ok"], res)
            self.assertEqual(_lanes(), [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])


class TestFinalBoardRead(unittest.TestCase):
    """Finding 23: release only when a final board read shows every fresh round whole under the hold."""

    def _around_finish(self, before: Any) -> Any:
        from factonio.orchestrator import pause_resume as R

        real = R._finish

        def finish(conn: Any, *args: Any, **kw: Any) -> Any:
            before(conn)
            return real(conn, *args, **kw)

        return mock.patch.object(R, "_finish", side_effect=finish)

    def test_a_fresh_card_lost_before_the_release_keeps_the_resume_incomplete(self):
        from hermes_cli import kanban_db as kb

        with _paused() as ctx:
            def lose_code(conn: Any) -> None:
                code = next(c["id"] for c in _verify_cards() if c["title"].startswith("[verify:code]"))
                kb.archive_task(conn, code)

            with self._around_finish(lose_code):
                first = _cli("resume", WS)
            self.assertEqual((first["ok"], first["resume_incomplete"]), (False, True), first)
            self.assertIn("is missing or archived", first["error"])
            self.assertEqual((_status(ctx["queued"]), _lanes()), ("todo", [("[verify:behavior]", "todo")]))
            self.assertEqual((_dispatch(3), _paused_status()), ([], True))
            self.assertTrue(_cli("resume", WS)["ok"])
            self.assertEqual(_lanes(), [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])

    def test_a_round_whose_build_was_superseded_is_archived_not_released(self):
        with _paused():
            def newer_build(conn: Any) -> None:
                _create(conn, "[build] newer attempt")

            with self._around_finish(newer_build):
                res = _cli("resume", WS)
            self.assertTrue(res["ok"], res)
            self.assertEqual((_verify_cards(), res["started"]), ([], []))
            self.assertEqual(len([i for i in res["invalidated"] if "no longer due" in i["reason"]]), 2)


class TestFinalPlanUnknown(unittest.TestCase):
    """A fact that becomes unknown while resume runs keeps the hold open: a Build running at pause that finishes
    during the real Verification of another, recording no head on a branch that does not resolve."""

    def test_a_build_finishing_unknown_during_resume_keeps_it_incomplete_until_repaired(self):
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            head = _branch(repo, "feat")
            with _board() as conn:
                build = _create(conn, "[build] first", body="- Unit: `first`\n")
                late = _create(conn, "[build] second", body="- Unit: `second`\n")
                for card in (build, late):
                    assert kb.claim_task(conn, card)
                queued = _create(conn, "[define] queued", skill="factonio:define")
            A.pause_workstream(WS)
            _finish_build(build, entry, "feat", head)
            real = R._start

            def start_then_finish_late(*args: Any, **kw: Any) -> Any:
                result = real(*args, **kw)  # real Mechanical Verification and Card creation
                with _board() as conn:
                    assert kb.complete_task(conn, late, result="done", summary="no head", metadata={
                        "branch": "gone", "base_branch": "main", "repo": entry["repo"]})
                return result

            with mock.patch.object(R, "_start", side_effect=start_then_finish_late):
                first = _cli("resume", WS)
            self.assertEqual((first["rc"], first["ok"], first["paused"], first["resume_incomplete"],
                              first["blocked_by"]), (1, False, True, True, "state_unknown"), first)
            self.assertIn(late, first["error"])
            self.assertTrue(any(late in item for item in first["incomplete"]), first["incomplete"])
            self.assertEqual((_status(queued), len(_open_holds()), _paused_status(), _dispatch(3)),
                             ("todo", 1, True, []))
            self.assertEqual(_lanes(), [("[verify:behavior]", "todo"), ("[verify:code]", "todo")])
            late_head = _branch(repo, "gone", "g.txt")  # the evidence is repaired: the branch resolves
            second = _cli("resume", WS)
            self.assertEqual((second["rc"], second["ok"], second["paused"]), (0, True, False), second)
            self.assertEqual((_status(queued), _open_holds(), len(_rows("resume_workstream"))), ("ready", [], 1))
            with _board() as conn:  # one round per Build at its own head: no duplicate lane
                bodies = [(c["title"].split()[0], kb.get_task(conn, c["id"]).body or "") for c in _verify_cards()]
            self.assertEqual(sorted((lane, head in body, late_head in body) for lane, body in bodies), [
                ("[verify:behavior]", False, True), ("[verify:behavior]", True, False),
                ("[verify:code]", False, True), ("[verify:code]", True, False)])
            self.assertEqual(sorted(s for _, s in _lanes()), ["ready"] * 4)


class TestOneIncompleteResult(unittest.TestCase):
    """Finding 24: after the row commits every failure returns the same incomplete result: partial progress, the
    missing item, its cause and ``blocked_by: state_unknown`` when a store failed."""

    def test_a_lane_that_hits_an_unknown_store_is_named(self):
        from factonio.foundation.store_kanban import CardStateUnknown
        from factonio.orchestrator import verify as V

        real = V._create_verify_card

        def create(ctx: Any, conn: Any, **kw: Any) -> str:
            if kw["skill"] == "factonio:verify-behavior":
                raise CardStateUnknown("kanban.db locked", WS)
            return real(ctx, conn, **kw)

        with _paused():
            with mock.patch.object(V, "_create_verify_card", side_effect=create):
                res = _cli("resume", WS)
            self.assertEqual((res["rc"], res["paused"], res["resume_incomplete"], res["blocked_by"]),
                             (1, True, True, "state_unknown"))
            self.assertIn("The behavior Card for build", res["error"])
            self.assertIn("kanban.db locked", res["error"])
            self.assertEqual([c["phase"] for c in res["started"]], ["verify-code"])

    def test_an_archive_failure_after_the_row_is_an_incomplete_result(self):
        from hermes_cli import kanban_db as kb

        with _paused() as ctx:
            with _board() as conn:
                earlier = _verify_card(conn, ctx["entry"], "feat", ctx["head"])
            with mock.patch.object(kb, "archive_task", side_effect=sqlite3.OperationalError("disk I/O error")):
                res = _cli("resume", WS)
            self.assertEqual((res["rc"], res["ok"], res["paused"], res["resume_incomplete"], res["blocked_by"]),
                             (1, False, True, True, "state_unknown"))
            self.assertIn("archiving the unfinished Verify Cards failed", res["error"])
            self.assertEqual((_status(earlier), len(_rows("resume_workstream"))), ("ready", 1))
            self.assertTrue(_cli("resume", WS)["ok"])

    def test_a_required_reviewer_that_was_not_created_is_named_with_its_cause(self):
        from factonio.config.config import list_repos, save_repos_store

        with _paused() as ctx:
            repos = list_repos()
            repos[ctx["entry"]["slug"]]["specialist_reviewers"] = [
                {"id": "maint", "name": "Maint", "role": "required", "brief": "Flag duplication.", "model": None}]
            save_repos_store(repos)
            with _failing("factonio:verify-specialist", RuntimeError("reviewer quota exhausted")):
                res = _cli("resume", WS)
            self.assertEqual((res["ok"], res["resume_incomplete"]), (False, True), res)
            self.assertIn("maint (RuntimeError: reviewer quota exhausted)", res["error"])


class TestPendingDecisionsOnTheGoverningBoard(unittest.TestCase):
    """Finding 25: pending owner decisions are read on the board the Workstream lives on, and the count and
    ``next_steps`` come from one read after resume archived its Verify Cards."""

    def test_a_workstream_on_another_board_counts_its_own_decisions(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_boards import create_board

        from factonio import trail
        from factonio.foundation.store_kanban import resolve_kanban_db_path
        from factonio.orchestrator import pause_actions as A
        from factonio.orchestrator import pause_resume as R

        with isolated_hermes_home(stores=True):
            create_board("other")
            board = os.path.realpath(resolve_kanban_db_path("other"))
            trail.record_transition("start_workstream", workstream=WS, phase="build", why="seed", result="spawned",
                                    evidence={"board": board})
            with _board("other") as conn:
                asks = kb.create_task(conn, title="[define] asks", assignee="factonio", tenant=WS,
                                      skills=["factonio:define"])
                kb.create_task(conn, title="[define] queued", assignee="factonio", tenant=WS,
                               skills=["factonio:define"])
                kb.claim_task(conn, asks)
                assert kb.block_task(conn, asks, reason="Which database?", kind="needs_input")
            self.assertEqual(A.pause_workstream(WS, board="other")["pending_decisions"], 1)
            res = R.resume_workstream(WS, board="other")
            self.assertEqual((res["ok"], res["pending_decisions"]), (True, 1), res)
            self.assertIn("1 owner decision(s) are still waiting", " ".join(res["next_steps"]))

    def test_the_count_and_next_steps_agree_after_a_waiting_verify_card_is_archived(self):
        from hermes_cli import kanban_db as kb

        with _paused() as ctx:
            with _board() as conn:
                waiting = _verify_card(conn, ctx["entry"], "feat", ctx["head"])
                kb.claim_task(conn, waiting)
                assert kb.block_task(conn, waiting, reason="Is this flaky test expected?", kind="needs_input")
            res = _cli("resume", WS)
            self.assertTrue(res["ok"], res)
            steps = " ".join(res["next_steps"])
            self.assertEqual(f"{res['pending_decisions']} owner decision(s)" in steps, res["pending_decisions"] > 0)
            self.assertIn(f"Verify Card {waiting} was blocked waiting for the owner", steps)


class TestResumeRecordsFirstAsIntent(unittest.TestCase):
    """Owner decision d_0c058598037f (Code Check t_3eb4b813 finding 1; issue #562 item 2): resume writes one
    ``resume_workstream`` row, result ``resuming`` and its evidence the plan as intent, before any effect. While the
    hold Card is open the Workstream reads paused; a re-run finishes under that same row, never rewritten, and every
    Card a run creates is linked to the resume decision."""

    def _faults(self, ctx: dict[str, Any]) -> dict[str, Any]:
        from hermes_cli import kanban_db as kb

        from factonio.config.config import list_repos, save_repos_store
        from factonio.foundation.store_kanban import CardStateUnknown
        from factonio.orchestrator import verify as V

        real_create, real_complete, holds = V._create_verify_card, kb.complete_task, set(_open_holds())

        def lane(c: Any, conn: Any, **kw: Any) -> str:
            if kw["skill"] == "factonio:verify-behavior":
                raise CardStateUnknown("kanban.db locked", WS)
            return real_create(c, conn, **kw)

        def hold(conn: Any, task_id: str, **kw: Any) -> bool:
            return False if task_id in holds else real_complete(conn, task_id, **kw)

        @contextlib.contextmanager
        def reviewer() -> Iterator[None]:
            repos = list_repos()
            repos[ctx["entry"]["slug"]]["specialist_reviewers"] = [
                {"id": "maint", "name": "Maint", "role": "required", "brief": "Flag duplication.", "model": None}]
            save_repos_store(repos)
            with _failing("factonio:verify-specialist", RuntimeError("reviewer quota exhausted")):
                yield

        with _board() as conn:  # an earlier unfinished Verify Card, held like every queued Card, for resume to archive
            kb.link_tasks(conn, next(iter(holds)), _verify_card(conn, ctx["entry"], "feat", ctx["head"]))
        return {"archive": mock.patch.object(kb, "archive_task", side_effect=sqlite3.OperationalError("disk I/O")),
                "lane": mock.patch.object(V, "_create_verify_card", side_effect=lane), "reviewer": reviewer(),
                "release": mock.patch.object(kb, "complete_task", side_effect=hold)}

    def _linked(self, decision: str) -> list[str]:
        """The unarchived Verify Cards whose body links resume decision ``decision``."""
        with _board() as conn:
            bodies = dict(conn.execute("SELECT id, body FROM tasks WHERE status != 'archived'").fetchall())
        return [c["id"] for c in _verify_cards() if f"- Resume decision: `{decision}`" in (bodies.get(c["id"]) or "")]

    def test_every_incomplete_run_leaves_one_resuming_row_paused_and_a_rerun_finishes(self):
        from factonio.orchestrator.pause import pause_snapshot

        for fault in ("archive", "lane", "reviewer", "release"):
            with self.subTest(fault=fault), _paused() as ctx:
                with self._faults(ctx)[fault]:
                    first = _cli("resume", WS)
                self.assertEqual((first["rc"], first["ok"], first["paused"], first["resume_incomplete"]),
                                 (1, False, True, True), first)
                [row] = _rows("resume_workstream")
                self.assertEqual((row["result"], row["evidence"]["pause_decision_id"]), ("resuming", ctx["decision"]))
                self.assertFalse({"released", "invalidated", "started", "unblocked"} & set(row["evidence"]))
                self.assertEqual(sorted(row["evidence"]["intent"]), ["archive", "release", "start", "unblock"])
                self.assertEqual(first["resume_decision_id"], row["id"])
                self.assertEqual([s["card_id"] for s in row["evidence"]["intent"]["start"]], [ctx["build"]])
                snapshot = pause_snapshot(WS) or {}
                self.assertEqual((_paused_status(), snapshot.get("decision_id"), _dispatch(3)),
                                 (True, ctx["decision"], []))
                self.assertEqual(self._linked(row["id"]), [c["card_id"] for c in first["started"]])
                second = _cli("resume", WS)
                self.assertEqual((second["rc"], second["ok"], second["paused"], second["decision_id"],
                                  second["resume_decision_id"]), (0, True, False, row["id"], row["id"]), second)
                self.assertEqual(_rows("resume_workstream"), [row])  # the same row, never rewritten
                self.assertEqual((_paused_status(), pause_snapshot(WS), _status(ctx["queued"])),
                                 (False, None, "ready"))
                self.assertEqual(sorted(self._linked(row["id"])), sorted(c["card_id"] for c in second["started"]))
                self.assertTrue(second["started"])


class TestPauseEvidenceListsSentOperations(unittest.TestCase):
    """Finding 26: pause lists every sent forge operation whether or not a Card runs, never a dry run, status lists a
    send reported later, and running Cards carry their stamped branch and head."""

    def test_sent_operations_dry_runs_later_sends_and_stamped_targets(self):
        from hermes_cli import kanban_db as kb

        from factonio import trail
        from factonio.orchestrator.panel import workstream_status

        with isolated_hermes_home(stores=True) as home:
            _, entry = _register_repo(home)
            with _board() as conn:
                done = _create(conn, "[define] done", skill="factonio:define")
                verify = _verify_card(conn, entry, "feat", SHA_B)
                kb.claim_task(conn, verify)
                _create(conn, "[define] queued", skill="factonio:define")
            _done(done)
            trail.log_decision("publish_change", workstream=WS, card_id=done, result="published",
                               evidence={"url": "https://example.test/pull/1", "head_sha": SHA_A})
            trail.log_decision("restack_change", workstream=WS, result="continuous",
                               evidence={"change_id": 1, "new_head_sha": SHA_B, "dry_run": True})
            paused = _cli("pause", WS)
            self.assertEqual(paused["forge_operations"], [{"card_id": done, "kind": "publish_change",
                                                           "url": "https://example.test/pull/1", "head_sha": SHA_A}])
            [running] = paused["running"]
            self.assertEqual((running["card_id"], running["branch"], running["head_sha"]), (verify, "feat", SHA_B))
            trail.log_decision("land_change", workstream=WS, card_id=done, result="queued",
                               evidence={"url": "https://example.test/pull/1"})
            status = workstream_status(workstream=WS)["pause"]
            self.assertEqual([op["kind"] for op in status["forge_operations"]], ["land_change", "publish_change"])


    def test_an_unfinished_resume_keeps_the_active_pause_forge_window(self):
        """Evidence-integrity t_00173687: a resume row is intent until its hold is completed, so while the same
        pause stays in force its sent forge operations stay listed; a finished resume ends the window."""
        from hermes_cli import kanban_db as kb

        from factonio import trail
        from factonio.orchestrator.pause import pause_snapshot

        sent = [{"card_id": None, "kind": "publish_change", "url": "https://example.test/pull/7", "head_sha": SHA_B}]
        real = kb.complete_task
        with _paused():
            [hold] = _open_holds()
            trail.log_decision("publish_change", workstream=WS, result="published",
                               evidence={"url": "https://example.test/pull/7", "head_sha": SHA_B})
            with mock.patch.object(kb, "complete_task",
                                   side_effect=lambda c, t, **kw: False if t == hold else real(c, t, **kw)):
                self.assertTrue(_cli("resume", WS)["resume_incomplete"])
            self.assertEqual(len(_rows("resume_workstream")), 1)
            self.assertEqual((pause_snapshot(WS) or {}).get("forge_operations"), sent)
            self.assertEqual(_cli("pause", WS)["forge_operations"], sent)
            self.assertTrue(_cli("resume", WS)["ok"])
            self.assertEqual(_cli("pause", WS)["forge_operations"], [])


if __name__ == "__main__":
    unittest.main()
