"""Workstream pause (#476 Unit 1), creation gate: every early return and replay path passes the Card creation gate
before any effect, the resume and hold exemptions are the owner's own, one board per Workstream, no partly
runnable Verification round, and one rollback path for a first pause (review findings 5, 6, 11, 12, 13, 15, 16;
owner decision d_26a3bed82418).

Every case drives the owner CLI (`handle_cli`), the agent tools or the orchestrator entry points with real stores,
git and Mechanical Verification (never stubbed); faults are injected only at the failing step.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import unittest
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests.test_workstream_pause import (  # noqa: E402
    PANEL,
    SHA_A,
    WS,
    _board,
    _branch,
    _create,
    _open_holds,
    _register_repo,
    _rows,
    _status,
    _verify_cards,
)
from tests.test_workstream_pause_state import _failing  # noqa: E402
from tests.test_workstream_pause_stores import _card, _cli, _stores, _tool  # noqa: E402


@contextlib.contextmanager
def _started() -> Iterator[dict[str, Any]]:
    """A Workstream with a registered repository, a ``feat`` branch, its Trail entry and one queued Card."""
    from factonio import trail

    with isolated_hermes_home(stores=True) as home:
        repo, entry = _register_repo(home)
        head = _branch(repo, "feat")
        trail.log_decision("start_workstream", workstream=WS, phase="define", result="spawned")
        with _board() as conn:
            queued = _create(conn, "[define] queued", skill="factonio:define")
        yield {"home": home, "repo": repo, "slug": entry["slug"], "head": head, "queued": queued}


def _race_a_start(slug: str, ws: str, mode: str, point: str, rival: str) -> list[BaseException]:
    """Thread A runs a public start on the unnamed board and, once past its gate, waits at ``point`` (``card``:
    inside its Card insert; ``entry``: before its start entry's append) while thread B (``rival``: a public start, or
    a first Card through the creation point) commits on board ``other``; returns the errors either raised."""
    import threading

    from hermes_cli import kanban_db as kb

    from factonio import trail
    from factonio.foundation import store_kanban as sk
    from factonio.orchestrator import start_workstream
    from factonio.orchestrator.pause import board_lock

    waiting, finished = threading.Event(), threading.Event()
    real_create, real_log, real_once = kb.create_task, trail.log_decision, trail.log_decision_once
    errors: list[BaseException] = []

    def hold_a(at: str) -> None:
        if threading.current_thread().name == "A" and at == point:
            waiting.set()
            assert finished.wait(30), "the rival on board other did not finish"

    def create(conn: Any, **kw: Any) -> Any:
        hold_a("card")
        return real_create(conn, **kw)

    def log(decision: str, **kw: Any) -> Any:
        if decision == "start_workstream":
            hold_a("entry")
        return (real_once if "existing" in kw else real_log)(decision, **kw)

    def run(board: Any) -> None:
        try:
            if board is None or rival == "start":
                start_workstream(slug, "Concurrent origin", mode=mode, board=board)
            else:
                with board_lock(board), sk.open_board(board) as conn:
                    sk.create_workstream_task(conn, workstream=ws, title="[build] B", assignee="factonio",
                                              skills=["factonio:build"])
        except BaseException as exc:
            errors.append(exc)
        finally:
            if board is not None:
                finished.set()

    with mock.patch.object(kb, "create_task", side_effect=create), \
            mock.patch.object(trail, "log_decision", side_effect=log), \
            mock.patch.object(trail, "log_decision_once", side_effect=log):
        a = threading.Thread(target=run, args=(None,), name="A")
        a.start()
        assert waiting.wait(30), "start A never passed its gate"
        b = threading.Thread(target=run, args=("other",), name="B")
        b.start()
        b.join(40)
        a.join(40)
    return errors


class TestEarlyReturnsPassTheGate(unittest.TestCase):
    """Findings 5, 6 and 11: start creates no run directory before its state check; a deferred Arena judge checks
    the manifest's Workstream before any shortcut; Verify that stops after Mechanical Verification names the pause."""

    def test_a_refused_start_creates_no_run_directory(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            _, entry = _register_repo(home)
            trail.log_decision("start_workstream", workstream="other-ws", phase="define", result="spawned")
            with _board() as conn:  # the Workstream's Card exists, its Trail entries do not: lost history
                _card(conn, "[define] old", ws="local-svc-a-request")
            runs = home / "plugin-data" / "factonio" / "runs"
            before = sorted(p.name for p in runs.iterdir()) if runs.exists() else []
            res = _cli("start", entry["slug"], "A request", "--mode", "quick")
            self.assertEqual((res["rc"], res.get("blocked_by"), res.get("workstream")),
                             (1, "state_unknown", "local-svc-a-request"), res)
            self.assertEqual(sorted(p.name for p in runs.iterdir()) if runs.exists() else [], before)

    @contextlib.contextmanager
    def _arena(self) -> Iterator[dict[str, Any]]:
        with _started() as ctx:
            spawned = _tool("spawn_arena", repo=ctx["slug"], workstream=WS, request="r", candidate_models=PANEL,
                            auto_judge=False)
            self.assertTrue(spawned["ok"], spawned)
            yield ctx

    def test_a_deferred_judge_on_an_unknown_board_is_refused_before_any_shortcut(self):
        for damage in ("missing", "corrupt"):
            with self.subTest(damage=damage), self._arena() as ctx:
                board = ctx["home"] / "kanban.db"
                if damage == "missing":
                    board.unlink()
                else:
                    board.write_bytes(b"not a database" * 100)
                before = _stores(ctx["home"], digest=damage == "corrupt")
                res = _tool("evaluate_arena", workstream=WS, spawn_judge=True)
                self.assertEqual((res["ok"], res.get("blocked_by"), res.get("workstream")),
                                 (False, "state_unknown", WS), res)
                self.assertIn("board kanban.db", res["error"])
                self.assertEqual(_stores(ctx["home"], digest=damage == "corrupt"), before)

    def test_an_existing_judge_is_no_shortcut_past_a_pause_or_a_missing_trail(self):
        from factonio import trail
        from factonio.orchestrator import pause_actions as A

        with self._arena() as ctx:
            first = _tool("evaluate_arena", workstream=WS, spawn_judge=True)
            self.assertTrue((first["ok"], first["spawned_judge"]) == (True, True), first)
            decision = A.pause_workstream(WS)["decision_id"]
            res = _tool("evaluate_arena", workstream=WS, spawn_judge=True)
            self.assertEqual(res["ok"], False, res)
            self.assertIn(f"paused (decision {decision})", res["error"])
            self.assertTrue(_tool("evaluate_arena", workstream=WS)["ok"])  # reading stays allowed
            trail.trail_db_path().unlink()
            res = _tool("evaluate_arena", workstream=WS, spawn_judge=True)
            self.assertEqual((res["ok"], res.get("blocked_by"), res.get("workstream")), (False, "state_unknown", WS))
            self.assertFalse(trail.trail_db_path().exists())
            self.assertEqual(_status(ctx["queued"]), "todo")

    def test_verify_that_stops_after_mechanical_verification_names_the_pause(self):
        from factonio import orchestrator as O
        from factonio.orchestrator import pause_actions as A

        with _started() as ctx:
            decision = A.pause_workstream(WS)["decision_id"]
            base = ("verify", ctx["slug"], "--workstream", WS, "--branch", "feat", "--head-sha")
            for name, argv in (("mechanical-only", (*base, ctx["head"], "--mechanical-only")),
                               ("failing gate", (*base, SHA_A))):
                with self.subTest(name), mock.patch.object(O, "run_mechanical_verify",
                                                           wraps=O.run_mechanical_verify) as mv:
                    res = _cli(*argv)
                    mv.assert_called_once()
                self.assertEqual((res["rc"], res["ok"]), (1, False), res)
                self.assertIn(f"paused (decision {decision})", res["error"])
            self.assertEqual((_verify_cards(), _rows("spawn_verify")), ([], []))


class TestOneBoardPerWorkstream(unittest.TestCase):
    """Finding 13: a Workstream's Cards live on the board its start (or pause) entry recorded; creating a Card or
    pausing it on another board refuses, naming both boards, so creation and pause serialize on that board."""

    def test_another_board_refuses_creation_and_pause_naming_both_boards(self):
        from hermes_cli.kanban_db_boards import create_board

        from factonio.foundation.store_kanban import resolve_kanban_db_path
        from factonio.orchestrator import pause_actions as A, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _, entry = _register_repo(home)
            started = _cli("start", entry["slug"], "Board request", "--mode", "quick")
            ws = started["workstream"]
            home_board = os.path.realpath(resolve_kanban_db_path(None))
            self.assertEqual(_rows("start_workstream", ws)[0]["evidence"]["board"], home_board)
            create_board("other")
            other = os.path.realpath(resolve_kanban_db_path("other"))
            with self.assertRaises(ValueError) as refused:
                spawn_build_card(entry["slug"], ws, "u", "body", board="other")
            self.assertEqual((getattr(refused.exception, "blocked_by", None),
                              getattr(refused.exception, "workstream", None)), ("other_board", ws))
            self.assertIn(home_board, str(refused.exception))
            self.assertIn(other, str(refused.exception))
            with _board("other") as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            paused = A.pause_workstream(ws, board="other")
            self.assertEqual((paused["ok"], paused["blocked_by"], paused["board"], paused["workstream_board"]),
                             (False, "other_board", other, home_board))
            self.assertEqual(_rows("pause_workstream", ws), [])
            self.assertTrue(spawn_build_card(entry["slug"], ws, "u", "body")["ok"])  # its own board still works
            self.assertEqual(_rows("workstream_board", ws), [])  # the start entry records the board

    def test_wrong_board_creation_names_both_boards_paused_or_not(self):
        from hermes_cli.kanban_db_boards import create_board

        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation import store_kanban as sk
        from factonio.orchestrator import pause_actions as A

        with _started():
            home_board = os.path.realpath(sk.resolve_kanban_db_path(None))
            create_board("other")
            other = os.path.realpath(sk.resolve_kanban_db_path("other"))
            for paused in (False, True):
                if paused:
                    self.assertTrue(A.pause_workstream(WS)["ok"])
                with self.subTest(paused=paused):
                    with kanban_spawn_lock(sk.resolve_kanban_db_path("other")), sk.open_board("other") as conn, \
                            self.assertRaises(sk.WorkstreamOnOtherBoard) as refused:
                        sk.create_workstream_task(conn, workstream=WS, title="[build] late", assignee="factonio")
                    self.assertEqual(refused.exception.blocked_by, "other_board")
                    self.assertIn(home_board, str(refused.exception))
                    self.assertIn(other, str(refused.exception))
            with _board("other") as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_a_workstream_with_no_recorded_board_lives_on_the_unnamed_board(self):
        """The race the review reproduced (a pause on board A between board B's check and its insert) cannot
        happen: board B refuses before its check passes."""
        from hermes_cli.kanban_db_boards import create_board

        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation import store_kanban as sk

        with _started():
            create_board("other")
            with kanban_spawn_lock(sk.resolve_kanban_db_path("other")), sk.open_board("other") as conn, \
                    self.assertRaisesRegex(sk.WorkstreamOnOtherBoard, "lives on board"):
                sk.create_workstream_task(conn, workstream=WS, title="[build] late", assignee="factonio")

    def test_an_arena_that_starts_a_workstream_on_a_named_board_keeps_it_there(self):
        """Code Check t_d64fffe8: a standalone Arena on board ``other`` records that board with its first Card, so
        its deferred judge, pause and resume work there, and creation on the unnamed board still refuses."""
        from hermes_cli.kanban_db_boards import create_board

        from factonio.arena.arena import evaluate_arena
        from factonio.foundation import store_kanban as sk
        from factonio.orchestrator import pause_actions as A, pause_resume as R, spawn_build_card
        from tests.test_arena import _spawn
        from tests.test_verify_panel import _register

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            create_board("other")
            other = os.path.realpath(sk.resolve_kanban_db_path("other"))
            home_board = os.path.realpath(sk.resolve_kanban_db_path(None))
            spawned = _spawn(workstream=None, auto_judge=False, board="other")
            ws = spawned["workstream"]
            self.assertEqual([r["evidence"]["board"] for r in _rows("workstream_board", ws)], [other])
            judged = evaluate_arena(arena_id=spawned["arena_id"], workstream=ws, spawn_judge=True, board="other")
            self.assertEqual((judged["ok"], judged["spawned_judge"]), (True, True), judged)
            with _board("other") as conn:
                self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id = ?",
                                              (judged["judge"]["task_id"],)).fetchone()[0], "todo")
            paused = A.pause_workstream(ws, board="other")
            self.assertEqual((paused["ok"], paused["paused"], paused["board"]), (True, True, other), paused)
            resumed = R.resume_workstream(ws, board="other")
            self.assertEqual((resumed["ok"], resumed["paused"]), (True, False), resumed)
            with self.assertRaises(sk.WorkstreamOnOtherBoard) as refused:
                spawn_build_card("acme/svc", ws, "u", "body")
            self.assertEqual(refused.exception.blocked_by, "other_board")
            self.assertIn(other, str(refused.exception))
            self.assertIn(home_board, str(refused.exception))
            with _board() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(len(_rows("workstream_board", ws)), 1)

    def test_a_first_card_after_trail_only_history_records_its_board(self):
        """The class of t_d64fffe8: a Workstream the Trail knows only from a row with no Card (Design skipped) gets
        its board from its first Card (a Build here), not the unnamed board; a failed board record leaves no Card."""
        from hermes_cli.kanban_db_boards import create_board

        from factonio.foundation import store_kanban as sk
        from factonio.orchestrator import pause as P, spawn_build_card, spawn_design_card

        with isolated_hermes_home(stores=True) as home:
            _, entry = _register_repo(home)
            create_board("other")
            other = os.path.realpath(sk.resolve_kanban_db_path("other"))
            fresh = "fresh-ws"
            self.assertTrue(spawn_design_card(entry["slug"], fresh, provider="off", board="other")["skipped"])
            with mock.patch.object(P, "log_decision_once", side_effect=sqlite3.OperationalError("disk I/O error")), \
                    self.assertRaises(sqlite3.OperationalError):
                spawn_build_card(entry["slug"], fresh, "u", "body", board="other")
            with _board("other") as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(_rows("workstream_board", fresh), [])
            self.assertTrue(spawn_build_card(entry["slug"], fresh, "u", "body", board="other")["ok"])
            self.assertEqual([r["evidence"]["board"] for r in _rows("workstream_board", fresh)], [other])
            self.assertTrue(spawn_build_card(entry["slug"], fresh, "u2", "body", board="other")["ok"])
            with self.assertRaises(sk.WorkstreamOnOtherBoard):
                spawn_build_card(entry["slug"], fresh, "u3", "body")
            self.assertEqual(len(_rows("workstream_board", fresh)), 1)

    def test_two_boards_racing_for_a_first_card_leave_it_on_one_board(self):
        """Code Check t_3eb4b813 finding 2: two board-local locks both pass the gate before either records the
        board. The Trail-side compare-and-set lets one board win; the other raises `WorkstreamOnOtherBoard` and its
        Card rolls back, so after pausing on the winning board real dispatcher ticks start nothing anywhere."""
        import threading

        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_boards import create_board

        from factonio import trail
        from factonio.foundation import store_kanban as sk
        from factonio.orchestrator.pause import board_lock
        from factonio.orchestrator.pause_actions import pause_workstream
        from tests.test_workstream_pause import _dispatch

        ws = "acme-origin-race"
        with isolated_hermes_home(stores=True):
            create_board("other")
            other = os.path.realpath(sk.resolve_kanban_db_path("other"))
            trail.log_decision("note", workstream=ws, why="Workstream with no start entry")
            waiting, finished = threading.Event(), threading.Event()
            real = kb.create_task
            errors: list[BaseException] = []

            def scheduled_create(conn: Any, **kw: Any) -> Any:
                if kw.get("title") == "[build] A":  # A passed its gate; B creates and records before A goes on
                    waiting.set()
                    assert finished.wait(20), "board other did not finish"
                return real(conn, **kw)

            def spawn(board: Any, name: str) -> None:
                try:
                    with board_lock(board), sk.open_board(board) as conn:
                        sk.create_workstream_task(conn, workstream=ws, title=f"[build] {name}", assignee="factonio",
                                                  skills=["factonio:build"])
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    if name == "B":
                        finished.set()

            with mock.patch.object(kb, "create_task", side_effect=scheduled_create):
                a = threading.Thread(target=spawn, args=(None, "A"))
                a.start()
                self.assertTrue(waiting.wait(20))
                b = threading.Thread(target=spawn, args=("other", "B"))
                b.start()
                b.join(25)
                a.join(25)
            self.assertEqual([type(e) for e in errors], [sk.WorkstreamOnOtherBoard], errors)
            self.assertIn(other, str(errors[0]))
            cards = {}
            for board in (None, "other"):
                with _board(board) as conn:
                    cards[board] = [r[0] for r in conn.execute("SELECT title FROM tasks WHERE tenant = ?", (ws,))]
            self.assertEqual(cards, {None: [], "other": ["[build] B"]})
            self.assertEqual([r["evidence"]["board"] for r in _rows("workstream_board", ws)], [other])
            paused = pause_workstream(ws, board="other")
            self.assertEqual((paused["ok"], paused["paused"]), (True, True), paused)
            self.assertEqual(_dispatch(3), [])

    def test_a_start_racing_another_board_claims_the_origin_or_rolls_back(self):
        """Code Check t_81cadf4c finding 1: a public start on the unnamed board passes its gate, then waits (inside
        its Card insert, or before its start entry's append) while a start or a first Card on board ``other``
        commits. The waiting start checks the board on its Card and claims it with its entry's compare-and-set, so it
        raises `WorkstreamOnOtherBoard` naming both boards and leaves no Card; after a pause on ``other`` real
        dispatcher ticks start nothing on the unnamed board."""
        for mode, point, rival in (("quick", "card", "start"), ("quick", "entry", "start"),
                                   ("feature", "card", "start"), ("feature", "entry", "start"),
                                   ("quick", "card", "card"), ("quick", "entry", "card")):
            with self.subTest(mode=mode, point=point, rival=rival):
                self._start_race(mode, point, rival)

    def _start_race(self, mode: str, point: str, rival: str) -> None:
        from hermes_cli.kanban_db_boards import create_board

        from factonio.foundation import store_kanban as sk
        from factonio.foundation.validators import make_workstream
        from factonio.orchestrator.pause_actions import pause_workstream
        from tests.test_workstream_pause import _dispatch

        with isolated_hermes_home(stores=True) as home:
            _, entry = _register_repo(home)
            create_board("other")
            other = os.path.realpath(sk.resolve_kanban_db_path("other"))
            home_board = os.path.realpath(sk.resolve_kanban_db_path(None))
            ws = make_workstream(entry["slug"], label="Concurrent origin")
            errors = _race_a_start(entry["slug"], ws, mode, point, rival)
            self.assertEqual([type(e) for e in errors], [sk.WorkstreamOnOtherBoard], errors)
            self.assertEqual(getattr(errors[0], "blocked_by", None), "other_board")
            self.assertIn(other, str(errors[0]))
            self.assertIn(home_board, str(errors[0]))
            cards = {}
            for board in (None, "other"):
                with _board(board) as conn:
                    cards[board] = len(conn.execute("SELECT id FROM tasks WHERE tenant = ?", (ws,)).fetchall())
            self.assertEqual(cards, {None: 0, "other": 1})
            origins = [r["evidence"]["board"] for name in ("start_workstream", "workstream_board")
                       for r in _rows(name, ws)]
            self.assertEqual(origins, [other])
            paused = pause_workstream(ws, board="other")
            self.assertEqual((paused["ok"], paused["paused"], len(paused["held"])), (True, True, 1), paused)
            self.assertEqual(_dispatch(3), [])

    def test_a_first_pause_racing_a_first_card_on_another_board_is_refused(self):
        """The first pause's row claims its board with the same compare-and-set: a Workstream whose Trail named no
        board yet (a Card from before recorded boards) gets a first Card on board ``other`` between the pause's
        read and its row. The pause refuses ``other_board`` naming both boards, records nothing and undoes its
        hold, so it never claims to hold a Workstream that runs elsewhere."""
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_boards import create_board

        from factonio import trail
        from factonio.foundation import store_kanban as sk
        from factonio.orchestrator import pause_actions as A
        from factonio.orchestrator.pause import board_lock

        ws = "acme-legacy-pause"
        with isolated_hermes_home(stores=True):
            create_board("other")
            other = os.path.realpath(sk.resolve_kanban_db_path("other"))
            home_board = os.path.realpath(sk.resolve_kanban_db_path(None))
            trail.log_decision("note", workstream=ws, why="Workstream from before recorded boards")
            with _board() as conn:
                legacy = kb.create_task(conn, title="[build] legacy", assignee="factonio", tenant=ws)
            real = A.record_pause_once

            def rival_first(*args: Any, **kw: Any) -> Any:
                with board_lock("other"), sk.open_board("other") as conn:
                    sk.create_workstream_task(conn, workstream=ws, title="[build] B", assignee="factonio")
                return real(*args, **kw)

            with mock.patch.object(A, "record_pause_once", side_effect=rival_first):
                paused = A.pause_workstream(ws)
            self.assertEqual((paused["ok"], paused.get("blocked_by"), paused.get("paused")),
                             (False, "other_board", False), paused)
            self.assertIn(other, paused["error"])
            self.assertIn(home_board, paused["error"])
            self.assertEqual((_rows("pause_workstream", ws), _open_holds(), _status(legacy)), ([], [], "ready"))
            self.assertEqual([r["evidence"]["board"] for r in _rows("workstream_board", ws)], [other])

    def test_the_pause_summary_counts_pending_decisions_on_the_governing_board(self):
        """Code Check t_64027d25: status of a Workstream on another board (any caller board, the public CLI) and a
        repeated pause from another board count its pending owner decisions on the board its held Cards are read
        from."""
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_boards import create_board

        from factonio import trail
        from factonio.foundation.store_kanban import resolve_kanban_db_path
        from factonio.orchestrator import pause_actions as A
        from factonio.orchestrator.panel import workstream_status

        with isolated_hermes_home(stores=True):
            create_board("other")
            trail.record_transition("start_workstream", workstream=WS, phase="define", why="seed", result="spawned",
                                    evidence={"board": os.path.realpath(resolve_kanban_db_path("other"))})
            with _board("other") as conn:
                asks = _create(conn, "[define] asks", skill="factonio:define")
                queued = _create(conn, "[define] queued", skill="factonio:define")
                kb.claim_task(conn, asks)
                self.assertTrue(kb.block_task(conn, asks, reason="Which database?", kind="needs_input"))
            paused = A.pause_workstream(WS, board="other")
            self.assertEqual((paused["ok"], paused["pending_decisions"]), (True, 1), paused)
            for board in ("other", None):
                with self.subTest(board=board):
                    summary = workstream_status(workstream=WS, board=board)["pause"]
                    self.assertEqual(summary["pending_decisions"], 1)
                    self.assertEqual(sorted(summary["held"]), sorted(paused["held"]))
            cli = _cli("status", "--workstream", WS)
            self.assertEqual((cli["rc"], cli["paused"], cli["pause"]["pending_decisions"]), (0, True, 1), cli)
            self.assertIn(queued, cli["pause"]["held"])
            again = A.pause_workstream(WS)  # the caller's board holds nothing of it
            self.assertEqual((again["already_paused"], again["pending_decisions"]), (True, 1), again)


class TestNoPartlyRunnableRound(unittest.TestCase):
    """Finding 15: an ordinary Verification round whose lane, required reviewer or receipt fails leaves no Card and
    no row; Mechanical Verification runs for real."""

    def _assert_nothing_left(self, res: dict[str, Any]) -> None:
        self.assertEqual((res["ok"], res.get("blocked_by"), res.get("workstream")), (False, "state_unknown", WS), res)
        self.assertEqual((_verify_cards(), _rows("spawn_verify")), ([], []))
        self.assertEqual([r["result"] for r in _rows("mechanical_verify")], ["pass"])

    def test_a_failed_behavior_check_leaves_no_code_check(self):
        from factonio.foundation.store_kanban import CardStateUnknown

        with _started() as ctx, _failing("factonio:verify-behavior", CardStateUnknown("kanban.db locked", WS)):
            self._assert_nothing_left(_tool("spawn_verify", repo=ctx["slug"], workstream=WS, branch="feat",
                                            head_sha=ctx["head"]))

    def test_a_failed_required_reviewer_leaves_no_round(self):
        from factonio.config.config import list_repos, save_repos_store

        with _started() as ctx:
            repos = list_repos()
            repos[ctx["slug"]]["specialist_reviewers"] = [{"id": "maint", "name": "Maint", "role": "required",
                                                          "brief": "Flag duplication.", "model": None}]
            save_repos_store(repos)
            with _failing("factonio:verify-specialist", OSError("disk I/O error")):
                res = _cli("verify", ctx["slug"], "--workstream", WS, "--branch", "feat", "--head-sha", ctx["head"])
            self.assertEqual(res["rc"], 1)
            self.assertIn("maint", res["error"])
            self._assert_nothing_left(res)

    def test_a_round_whose_receipt_is_not_recorded_leaves_no_card(self):
        from factonio import trail

        real = trail.log_decision

        def refuse_receipt(decision: str, **kw: Any) -> Any:
            if decision == "spawn_verify":
                raise sqlite3.OperationalError("disk I/O error")
            return real(decision, **kw)

        with _started() as ctx, mock.patch.object(trail, "log_decision", side_effect=refuse_receipt):
            res = _tool("spawn_verify", repo=ctx["slug"], workstream=WS, branch="feat", head_sha=ctx["head"])
            self.assertEqual(res["ok"], False, res)
            self.assertEqual((_verify_cards(), _rows("spawn_verify")), ([], []))


class TestFirstPauseRollback(unittest.TestCase):
    """Finding 16: pause reads its repository evidence before holding, and every first-pause failure after the hold
    undoes it, checks the undo and refuses with ``state_unknown`` naming the store, or the hold Card left open."""

    def _assert_unchanged(self, ctx: dict[str, Any], res: dict[str, Any], store: str) -> None:
        self.assertEqual((res["rc"], res["ok"], res.get("blocked_by"), res.get("workstream")),
                         (1, False, "state_unknown", WS), res)
        self.assertIn(store, res["error"])
        self.assertEqual((_open_holds(), _rows("pause_workstream"), _status(ctx["queued"])), ([], [], "ready"))

    def test_an_unreadable_repository_entry_refuses_before_the_hold(self):

        with _started() as ctx, mock.patch("factonio.orchestrator.pause_owner.workstream_repos_on_conn",
                                                  side_effect=sqlite3.OperationalError("disk I/O error")):
            self._assert_unchanged(ctx, _cli("pause", WS), "trail.db")

    def test_a_link_failure_after_the_hold_is_undone_and_state_unknown(self):
        from hermes_cli import kanban_db as kb

        real = kb.link_tasks
        with _started() as ctx:
            with _board() as conn:
                second = _create(conn, "[define] second", skill="factonio:define")

            def fail_second(conn: Any, parent: str, child: str, **kw: Any) -> Any:
                if child == second:
                    raise RuntimeError("link error")
                return real(conn, parent, child, **kw)

            with mock.patch.object(kb, "link_tasks", side_effect=fail_second):
                self._assert_unchanged(ctx, _cli("pause", WS), "board kanban.db")
            self.assertEqual(_status(second), "ready")

    def test_a_failed_undo_names_the_hold_left_open(self):
        from hermes_cli import kanban_db as kb

        with _started():
            with mock.patch.object(kb, "link_tasks", side_effect=RuntimeError("link error")), \
                    mock.patch.object(kb, "archive_task", return_value=False):
                res = _cli("pause", WS)
            [hold] = _open_holds()
            self.assertEqual((res["rc"], res.get("blocked_by")), (1, "state_unknown"), res)
            self.assertIn(f"hold Card {hold} stays open", res["error"])
            self.assertEqual(_rows("pause_workstream"), [])
            self.assertEqual(_cli("pause", WS).get("blocked_by"), "state_unknown")  # unknown until the owner repairs


if __name__ == "__main__":
    unittest.main()
