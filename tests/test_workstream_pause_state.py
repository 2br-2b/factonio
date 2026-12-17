"""Workstream pause (#476 Unit 1), the failure modes: unknown state fails closed on every surface and changes
nothing, an incomplete resume stays paused until the owner's next resume, nothing recovers automatically, and Card
creation racing a pause either finishes before it (and is held) or is refused. Helpers come from
`tests/test_workstream_pause.py`; every test runs in an isolated Hermes home with temporary git repositories."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from functools import partial
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub  # noqa: E402
from tests.test_workstream_pause import (  # noqa: E402
    OTHER,
    PANEL,
    WS,
    _board,
    _branch,
    _count,
    _create,
    _dispatch,
    _fake_round,
    _finish_build,
    _open_holds,
    _register_repo,
    _rows,
    _run_concurrently,
    _status,
    _verify_card,
    _verify_cards,
)

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub


def _snapshot(path: Path) -> Any:
    """A store file as the refusal must leave it: absent, or its mode and bytes."""
    if not os.path.lexists(path):
        return None
    st = os.lstat(path)
    return (st.st_mode, path.read_bytes() if os.access(path, os.R_OK) and path.is_file() else None)


def _board_state() -> list[tuple[str, str]]:
    with _board() as conn:
        return [(r[0], r[1]) for r in conn.execute("SELECT id, status FROM tasks ORDER BY rowid")]


@contextlib.contextmanager
def _paused_finished_feature() -> Iterator[dict[str, Any]]:
    """A real repository whose Build finished on ``feat`` while the Workstream was paused, one queued Card held."""
    from hermes_cli import kanban_db as kb

    from factonio.orchestrator import pause_actions as A

    with isolated_hermes_home(stores=True) as home:
        repo, entry = _register_repo(home)
        head = _branch(repo, "feat")
        with _board() as conn:
            build = _create(conn, "[build] feature")
            kb.claim_task(conn, build)
            queued = _create(conn, "[define] queued", skill="factonio:define")
        decision = A.pause_workstream(WS)["decision_id"]
        _finish_build(build, entry, "feat", head)
        yield {"home": home, "repo": repo, "entry": entry, "head": head, "build": build, "queued": queued,
               "decision": decision}


def _failing(skill: str, exc: BaseException) -> Any:
    """A `create_verify_card` stand-in that raises ``exc`` for Cards of ``skill`` and creates every other Card."""
    from factonio.orchestrator import verify as V

    real = V.create_verify_card

    def create(ctx: Any, conn: Any, **kw: Any) -> str:
        if kw["skill"] == skill:
            raise exc
        return real(ctx, conn, **kw)

    return mock.patch.object(V, "create_verify_card", side_effect=create)


@contextlib.contextmanager
def _unwritable_trail(path: Path, damage: str) -> Iterator[None]:
    """`trail.db` readable but taking no write: mode 0444, or another writer's lock held past a short busy wait."""
    from factonio import trail

    if damage == "mode0444":
        path.chmod(0o444)
        try:
            yield
        finally:  # SQLite creates a missing -wal / -shm with the store's mode
            for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
                with contextlib.suppress(FileNotFoundError):
                    path.with_name(name).chmod(0o600)
        return
    holder = sqlite3.connect(str(path))
    holder.execute("BEGIN IMMEDIATE")
    try:
        with mock.patch.multiple(trail, _BUSY_TIMEOUT_MS=50, _RETRY_ATTEMPTS=1, _DURABLE_DEADLINE_S=0.5):
            yield
    finally:
        holder.rollback()
        holder.close()


@contextlib.contextmanager
def _commit_denied() -> Iterator[None]:
    """Every `trail.db` connection opened inside refuses ``COMMIT`` (SQLite authorizer): the append is staged, then
    its commit fails."""
    real = sqlite3.connect

    def deny(action: int, arg1: Any, *_: Any) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT" else sqlite3.SQLITE_OK

    def connect(database: Any, *args: Any, **kw: Any) -> sqlite3.Connection:
        conn = real(database, *args, **kw)
        if "trail.db" in str(database):
            conn.set_authorizer(deny)
        return conn

    with mock.patch("sqlite3.connect", side_effect=connect):
        yield


class TestPauseStateUnknown(unittest.TestCase):
    """UC9 to UC13 and UC19: a missing, unreadable or corrupt Trail or board, or Cards with no Trail entry, refuse
    pause, resume, Verify and start with ``state_unknown``; status reports ``paused: null``; nothing changes."""

    def _assert_unknown_everywhere(self, entry: dict[str, Any], ws: str, store: Path, *, start: bool = True) -> None:
        from factonio.foundation.store_kanban import CardStateUnknown
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A, spawn_verification_pair, start_workstream
        from factonio.orchestrator import pause_resume as R
        from factonio.orchestrator.panel import workstream_status

        before = (_snapshot(store), _board_state(), _count())
        for action in (A.pause_workstream, R.resume_workstream):
            with self.assertRaisesRegex(StateUnknown, "state_unknown") as refused:
                action(ws)
            self.assertEqual((refused.exception.blocked_by, refused.exception.workstream), ("state_unknown", ws))
            self.assertNotIsInstance(refused.exception, ValueError)  # one family: never a request error
        with mock.patch("factonio.orchestrator.run_mechanical_verify") as gate, \
                self.assertRaisesRegex(CardStateUnknown, "state_unknown") as caught:
            spawn_verification_pair(entry["slug"], ws, branch="feat", head_sha="a" * 40)
        self.assertEqual((gate.call_count, caught.exception.workstream), (0, ws))
        self.assertNotIsInstance(caught.exception, ValueError)
        if start:  # a damaged Trail refuses every start; a lost history refuses only its own Workstream
            with self.assertRaisesRegex(CardStateUnknown, "state_unknown") as started:
                start_workstream(entry["slug"], "A new request", mode="quick")
            self.assertNotIsInstance(started.exception, ValueError)
        status = workstream_status(workstream=ws)
        self.assertEqual((status["paused"], status["pause"]), (None, None))
        self.assertIn("state_unknown", status["pause_error"])
        self.assertEqual((_snapshot(store), _board_state(), _count()), before)

    def test_a_missing_unreadable_or_corrupt_trail(self):
        """UC9, UC10, UC11: the Trail is never created and its mode and bytes stay as they were."""
        from factonio import trail
        from factonio.orchestrator import pause_actions as A

        damages = ["missing", "garbage", "truncated"] + ([] if os.geteuid() == 0 else ["mode000"])
        for damage in damages:
            with self.subTest(damage=damage), isolated_hermes_home(stores=True) as home:
                _repo, entry = _register_repo(home)
                with _board() as conn:
                    _create(conn, "[build] queued")
                A.pause_workstream(WS)
                path = trail.trail_db_path()
                if damage == "missing":
                    path.unlink()
                elif damage == "mode000":
                    path.chmod(0)
                else:
                    raw = path.read_bytes()
                    path.write_bytes(b"not a database" * 100 if damage == "garbage" else raw[:100] + b"\0" * 4000)
                try:
                    self._assert_unknown_everywhere(entry, WS, path)
                finally:
                    with contextlib.suppress(OSError):
                        path.chmod(0o600)

    def test_cards_without_trail_entries(self):
        """UC13: W2's Cards are on the board, the readable Trail holds only other Workstreams' rows."""
        from hermes_cli import kanban_db as kb

        from factonio import trail
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            with _board() as conn:
                _create(conn, "[build] other workstream", ws=OTHER)
                kb.create_task(conn, title="[build] lost history", assignee="factonio", tenant=WS)
            self._assert_unknown_everywhere(entry, WS, trail.trail_db_path(), start=False)
            self.assertEqual(trail.query_decisions(workstream=WS, limit=10), [])
            self.assertTrue(A.pause_workstream(OTHER)["ok"])

    def test_a_failed_undo_leaves_an_open_hold_that_every_surface_reads_as_unknown(self):
        """Owner decision d_e3fe0486b8cd: when the Trail refuses the pause row and undoing the hold fails too, the
        refusal names the open hold Card, and status, pause, resume and Card creation refuse ``state_unknown``."""
        from hermes_cli import kanban_db as kb

        from factonio import trail
        from factonio.foundation.store_kanban import CardStateUnknown
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            with _board() as conn:
                _create(conn, "[build] queued")
            with mock.patch.object(A, "record_pause_once", side_effect=_trail_refuses()), \
                    mock.patch.object(kb, "archive_task", side_effect=sqlite3.OperationalError("disk I/O error")), \
                    self.assertRaisesRegex(StateUnknown, "state_unknown") as refused:
                A.pause_workstream(WS)
            [hold] = _open_holds()
            self.assertIn(hold, str(refused.exception))
            self.assertEqual((refused.exception.workstream, _rows("pause_workstream")), (WS, []))
            self._assert_unknown_everywhere(entry, WS, trail.trail_db_path(), start=False)
            with self.assertRaisesRegex(CardStateUnknown, "open pause hold Card"):
                spawn_build_card(entry["slug"], WS, "u", "body")

    def test_a_missing_or_corrupt_board(self):
        """UC12: never created, its bytes untouched, no traceback."""
        from factonio.foundation.store_kanban import CardStateUnknown, resolve_kanban_db_path
        from factonio.orchestrator import pause_actions as A, spawn_verification_pair
        from factonio.orchestrator import pause_resume as R
        from factonio.orchestrator.panel import workstream_status

        for damage in ("missing", "garbage"):
            with self.subTest(damage=damage), isolated_hermes_home(stores=True) as home:
                _repo, entry = _register_repo(home)
                with _board() as conn:
                    _create(conn, "[build] queued")
                A.pause_workstream(WS)
                board = resolve_kanban_db_path(None)
                for suffix in ("-wal", "-shm"):
                    board.with_name(board.name + suffix).unlink(missing_ok=True)
                board.unlink()
                if damage == "garbage":
                    board.write_bytes(b"not a database" * 100)
                before, rows = _snapshot(board), _rows("pause_workstream") + _rows("resume_workstream")
                for action in (R.resume_workstream, A.pause_workstream):
                    with self.assertRaisesRegex(CardStateUnknown, "state_unknown: the board kanban.db is"):
                        action(WS)
                with self.assertRaisesRegex(CardStateUnknown, "kanban.db is"):
                    spawn_verification_pair(entry["slug"], WS, branch="feat", head_sha="a" * 40)
                self.assertIsNone(workstream_status(workstream=WS)["paused"])
                self.assertEqual((_snapshot(board), _rows("pause_workstream") + _rows("resume_workstream")),
                                 (before, rows))

    def test_the_cli_refuses_as_json_with_exit_1_and_no_traceback(self):
        """UC9 and UC11 through the real `hermes factonio` subprocess: `verify` and `status` always; `pause` and
        `resume` only outside a Kanban worker (they are owner-only and refuse there before reading any store)."""
        from factonio.config.config import in_worker_context
        from tests.test_owner_cli_e2e import CLI_TIMEOUT, _hermes

        owner = not in_worker_context()
        with _hermes() as h:
            seed = ("from hermes_cli import kanban_db as kb\nfrom hermes_cli.kanban_db_connect import connect_closing\n"
                    "from factonio import trail\nfrom factonio.trail.store import connect\n"
                    "connect(create=True).close()\n"
                    "trail.log_decision('start_workstream', workstream='acme-ws', phase='build', result='spawned')\n"
                    "with connect_closing() as c:\n"
                    "    kb.create_task(c, title='[build] q', assignee='factonio', tenant='acme-ws')\n")
            subprocess.run([sys.executable, "-c", seed], env=h.env(), check=True, timeout=CLI_TIMEOUT)
            argvs: list[tuple[str, ...]] = [
                ("verify", h.slug, "--workstream", "acme-ws", "--branch", "feat", "--head-sha", "a" * 40),
                *([("pause", "acme-ws"), ("resume", "acme-ws")] if owner else [])]
            trail_db = h.data / "trail.db"
            trail_db.unlink()
            self._cli_refuses(h, argvs, "trail.db is missing")
            self.assertFalse(os.path.lexists(trail_db))
            trail_db.write_bytes(b"not a database" * 100)
            self._cli_refuses(h, argvs, "trail.db is corrupt")
            self.assertEqual(trail_db.read_bytes(), b"not a database" * 100)

    def test_every_pause_and_resume_branch_refuses_an_unwritable_trail_before_touching_the_board(self):
        """Regression (Code Check rejects t_dfbc4565, t_b89e602d): pause and resume check that `trail.db` takes a
        write before reading any state, so a readable Trail that takes no write (mode 0444, or a write lock that
        does not clear) refuses every branch through the real command dispatch with the structured ``state_unknown``
        result and exit 1; the board, its holds and the Trail stay exactly as they were."""
        import argparse
        import io

        from factonio import trail
        from factonio.entrypoints.commands import handle_cli, setup_parser
        from factonio.orchestrator import pause_resume as R

        if os.geteuid() == 0:
            self.skipTest("root writes a mode-0444 file")

        def first_pause(ctx: dict[str, Any]) -> tuple[str, str]:
            with _board() as conn:
                _create(conn, "[build] other queued", ws=OTHER)
            return "pause", OTHER

        def repeat_pause(ctx: dict[str, Any]) -> tuple[str, str]:
            with _board() as conn:  # queued after the pause, straight through Hermes
                _create(conn, "[define] newly queued", skill="factonio:define")
            return "pause", WS

        def repeat_resume(ctx: dict[str, Any]) -> tuple[str, str]:
            self.assertTrue(R.resume_workstream(WS)["ok"])
            return "resume", WS

        def interrupted_resume(ctx: dict[str, Any]) -> tuple[str, str]:
            with _failing("factonio:verify-behavior", OSError("crash after the Code Check Card")):
                self.assertTrue(R.resume_workstream(WS)["resume_incomplete"])
            return "resume", WS

        branches = {"first pause": first_pause, "repeat pause": repeat_pause, "resume": lambda ctx: ("resume", WS),
                    "repeat resume": repeat_resume, "interrupted resume": interrupted_resume}
        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_parser(parser)
        for branch, arrange in branches.items():
            for damage in ("mode0444", "locked"):
                with self.subTest(branch=branch, damage=damage), _paused_finished_feature() as ctx:
                    command, ws = arrange(ctx)
                    with _board() as conn:
                        before = (list(conn.iterdump()), _open_holds(), trail.query_decisions(limit=500))
                    out = io.StringIO()
                    with _unwritable_trail(trail.trail_db_path(), damage), \
                            mock.patch("factonio.orchestrator.pause_owner.in_worker_context", return_value=False), \
                            contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                            self.assertRaises(SystemExit) as caught:
                        handle_cli(parser.parse_args([command, ws, "--json"]), PLUGIN_ROOT)
                    res = json.loads(out.getvalue())
                    self.assertEqual((caught.exception.code, res["ok"], res["blocked_by"], res["workstream"]),
                                     (1, False, "state_unknown", ws), res)
                    self.assertIn("state_unknown: the Decision Trail trail.db is unreadable", res["error"])
                    with _board() as conn:
                        after = (list(conn.iterdump()), _open_holds(), trail.query_decisions(limit=500))
                    self.assertEqual(after, before)

    def test_the_cli_turns_a_read_only_trail_into_a_refusal_in_json_and_plain_output(self):
        """Regression (Code Check reject t_dfbc4565): `hermes factonio pause` / `resume` through the real command
        dispatch, as JSON and as text: exit 1, the structured refusal, no exception. The owner-only check is
        stubbed: under a Kanban worker it refuses before reading any store."""
        import argparse
        import io

        from factonio import trail
        from factonio.entrypoints.commands import handle_cli, setup_parser

        if os.geteuid() == 0:
            self.skipTest("root writes a mode-0444 file")
        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_parser(parser)
        with _paused_finished_feature():
            with _board() as conn:
                _create(conn, "[build] other queued", ws=OTHER)
            with _unwritable_trail(trail.trail_db_path(), "mode0444"), \
                    mock.patch("factonio.orchestrator.pause_owner.in_worker_context", return_value=False):
                for argv in (("pause", OTHER), ("resume", WS)):
                    for fmt in (("--json",), ()):
                        with self.subTest(argv=argv[0], json=bool(fmt)):
                            out, err = io.StringIO(), io.StringIO()
                            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                                    self.assertRaises(SystemExit) as caught:
                                handle_cli(parser.parse_args([*argv, *fmt]), PLUGIN_ROOT)
                            self.assertEqual(caught.exception.code, 1)
                            self.assertIn("state_unknown: the Decision Trail trail.db is unreadable",
                                          (out if fmt else err).getvalue())
                            if fmt:
                                res = json.loads(out.getvalue())
                                self.assertEqual((res["ok"], res["blocked_by"]), (False, "state_unknown"), res)

    def _cli_refuses(self, h: Any, argvs: list[tuple[str, ...]], problem: str) -> None:
        from tests.test_owner_cli_e2e import CLI, CLI_TIMEOUT

        for argv in argvs:
            with self.subTest(argv=argv[0], problem=problem):
                proc = subprocess.run([*CLI, *argv, "--json"], env=h.env(), capture_output=True, text=True,
                                      timeout=CLI_TIMEOUT, check=False)
                self.assertNotIn("Traceback", proc.stderr)
                res = json.loads(proc.stdout)
                self.assertEqual((proc.returncode, res["ok"], res.get("blocked_by"), res["workstream"]),
                                 (1, False, "state_unknown", "acme-ws"), res)
                self.assertIn(problem, res["error"])
        code, status = h.run("status", "--workstream", "acme-ws")
        self.assertEqual((code, status["paused"]), (0, None), status)
        self.assertIn(problem, status["pause_error"])


@contextlib.contextmanager
def _damaged_trail(path: Path, damage: str) -> Iterator[None]:
    """`_unwritable_trail`, or ``corrupt``: non-SQLite bytes in place of `trail.db`, restored afterwards."""
    if damage != "corrupt":
        with _unwritable_trail(path, damage):
            yield
        return
    raw = path.read_bytes()
    path.write_bytes(b"not a database" * 100)
    try:
        yield
    finally:
        path.write_bytes(raw)


class TestTrailFaultsRefuseEveryCardCreatingCommand(unittest.TestCase):
    """Regression (Code Check reject t_65922269): a read-only, locked or corrupt `trail.db` refuses every
    Card-creating command through its real entry point (CLI dispatch, or the agent tool wrapper) with the structured
    ``state_unknown`` refusal naming the Trail, exit 1, no escaped exception and no Card."""

    def test_every_card_creating_command_refuses_on_a_damaged_trail(self):
        import argparse

        from factonio import trail
        from factonio.entrypoints.agent_tools import TOOL_SPECS, _json_tool_handler
        from factonio.entrypoints.commands import handle_cli, setup_parser

        if os.geteuid() == 0:
            self.skipTest("root writes a mode-0444 file")
        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_parser(parser)
        tools = {spec.name: _json_tool_handler(spec) for spec in TOOL_SPECS}
        with _paused_finished_feature() as ctx, mock.patch("factonio.orchestrator.pause_owner.in_worker_context", return_value=False):
            slug = ctx["entry"]["slug"]
            with _board() as conn:
                _create(conn, "[build] other queued", ws=OTHER)
            cli = {
                "start": ("start", slug, "A new request", "--mode", "quick"),
                "verify": ("verify", slug, "--workstream", OTHER, "--branch", "feat", "--head-sha", ctx["head"]),
                "arena": ("arena", "spawn", slug, "--request", "r", "--workstream", OTHER,
                          *(a for m in PANEL for a in ("--candidate", m))),
                "pause": ("pause", OTHER),
                "resume": ("resume", WS),
            }
            tool_args = {"build": ("factonio_spawn_build", {"repo": slug, "workstream": OTHER, "title": "u",
                                                             "body": "b"}),
                         "design": ("factonio_spawn_design", {"repo": slug, "workstream": OTHER})}
            path = trail.trail_db_path()
            for damage in ("mode0444", "locked", "corrupt"):
                before = _count()
                with _damaged_trail(path, damage):
                    for name, argv in cli.items():
                        for fmt in (("--json",), ()):
                            with self.subTest(damage=damage, command=name, json=bool(fmt)):
                                self._assert_cli_refusal(handle_cli, parser, [*argv, *fmt], bool(fmt))
                    for name, (tool, args) in tool_args.items():
                        with self.subTest(damage=damage, command=name):
                            res = json.loads(tools[tool](args))
                            self.assertEqual((res["ok"], res.get("blocked_by")), (False, "state_unknown"), res)
                            self.assertIn("trail.db", res["error"])
                    self.assertEqual(_count(), before, damage)

    def _assert_cli_refusal(self, handle_cli: Any, parser: Any, argv: list[str], as_json: bool) -> None:
        import io

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as caught:
            handle_cli(parser.parse_args(argv), PLUGIN_ROOT)
        self.assertEqual(caught.exception.code, 1, (out.getvalue(), err.getvalue()))
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())
        text = (out if as_json else err).getvalue()
        self.assertIn("state_unknown", text)
        self.assertIn("trail.db", text)
        if as_json:
            res = json.loads(out.getvalue())
            self.assertEqual((res["ok"], res.get("blocked_by")), (False, "state_unknown"), res)


class TestResumeIncomplete(unittest.TestCase):
    """UC5, UC6, UC16: a resume that cannot finish leaves the Workstream paused (its row recorded first, its hold open)
    with every Card it created held; only the owner's next resume continues it, archiving those Cards and starting a
    fresh full round, and records no second row."""

    def _assert_incomplete(self, res: dict[str, Any], decision: str, needle: str) -> None:
        from factonio.orchestrator.panel import workstream_status

        self.assertEqual((res["ok"], res["paused"], res["resume_incomplete"], res["decision_id"]),
                         (False, True, True, decision), res)
        self.assertTrue(any(needle in item for item in res["incomplete"]), res["incomplete"])
        self.assertEqual(len(_rows("resume_workstream")), 1)  # recorded first (owner decision d_a94f36af5537)
        self.assertEqual(len(_open_holds()), 1)  # an open hold keeps it paused
        self.assertTrue(workstream_status(workstream=WS)["paused"])

    def _assert_one_fresh_round(self, res: dict[str, Any], earlier: list[str], lanes: list[str]) -> None:
        cards = _verify_cards()
        self.assertTrue(res["ok"], res)
        self.assertEqual(sorted(c["title"].split()[0] for c in cards), sorted(lanes))
        self.assertEqual({c["status"] for c in cards}, {"ready"})
        self.assertEqual(([_status(c) for c in earlier], set(earlier) - {i["card_id"] for i in res["invalidated"]}),
                         (["archived"] * len(earlier), set()))
        self.assertEqual(sorted(c["card_id"] for c in res["started"]), sorted(c["id"] for c in cards))
        self.assertEqual((len(_rows("resume_workstream")), _open_holds()), (1, []))

    def test_an_interrupted_resume_stays_paused_and_the_next_starts_a_fresh_full_round(self):
        """UC5 and UC26 (b), injected creation error: the created Code Check C1 stays under the hold across ticks;
        the next resume archives it and creates one fresh Code Check and Behavior Check."""
        from factonio.orchestrator import pause_resume as R

        with _paused_finished_feature() as ctx:
            with _failing("factonio:verify-behavior", OSError("disk full on the Behavior Check")):
                first = R.resume_workstream(WS)
            self._assert_incomplete(first, ctx["decision"], "disk full on the Behavior Check")
            [c1] = _verify_cards()
            self.assertEqual((c1["title"].split()[0], c1["status"]), ("[verify:code]", "todo"))
            before = _board_state()
            self.assertEqual((_dispatch(3), _board_state()), ([], before))
            second = R.resume_workstream(WS)
            self._assert_one_fresh_round(second, [c1["id"]], ["[verify:code]", "[verify:behavior]"])
            self.assertEqual(_status(ctx["queued"]), "ready")

    def test_a_pending_gate_keeps_the_resume_incomplete_until_a_later_resume(self):
        """UC5, CI pending: nothing is created; the next resume starts the round once."""
        from factonio.orchestrator import pause_resume as R

        pending = {"ok": False, "blocked_by": "mechanical_verification", "mechanical_verify_status": "pending",
                   "error": "CI still pending"}
        with _paused_finished_feature() as ctx:
            with mock.patch("factonio.orchestrator.spawn_verification_pair", return_value=pending):
                first = R.resume_workstream(WS)
            self._assert_incomplete(first, ctx["decision"], "CI still pending")
            self.assertEqual((_verify_cards(), _status(ctx["queued"])), ([], "todo"))
            second = R.resume_workstream(WS)
            self.assertEqual((second["ok"], len(_verify_cards()), _status(ctx["queued"])), (True, 2, "ready"))

    def test_a_transient_trail_lock_at_creation_is_never_a_final_refusal(self):
        """Regression (Code Check rejects t_74893a9d, t_6ae9666b): a failed state read at the creation gate keeps
        the Verification due and the Workstream paused."""
        from factonio.orchestrator import pause as P, verify as V
        from factonio.orchestrator import pause_resume as R

        real = V.create_verify_card

        def locked(ctx: Any, conn: Any, **kw: Any) -> str:
            with mock.patch.object(P, "pause_row", side_effect=sqlite3.OperationalError("database is locked")):
                return real(ctx, conn, **kw)

        with _paused_finished_feature() as ctx:
            with mock.patch.object(V, "create_verify_card", side_effect=locked):
                first = R.resume_workstream(WS)
            self._assert_incomplete(first, ctx["decision"], "database is locked")
            self.assertEqual((_verify_cards(), _status(ctx["queued"])), ([], "todo"))
            self.assertTrue(R.resume_workstream(WS)["ok"])
            self.assertEqual(len(_verify_cards()), 2)


    def test_a_trail_that_fails_the_resume_row_leaves_the_hold_open_and_creates_no_card(self):
        """Regression (Behavior Check reject t_494c8c36, owner decision d_a94f36af5537): resume commits its row
        before it creates or releases anything. A Trail that denies the row's commit, is locked or read-only at the
        append refuses ``state_unknown`` with the hold open, no Card created and no row; the next resume finishes."""
        from factonio import trail
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_resume as R
        from factonio.orchestrator import pause_owner as O

        for damage in ("commit", "locked") + (() if os.geteuid() == 0 else ("mode0444",)):
            with self.subTest(damage=damage), _paused_finished_feature() as ctx, contextlib.ExitStack() as faults:
                real, holds = O.log_decision_once, _open_holds()

                def append(*args: Any, _damage: str = damage, _faults: Any = faults, _real: Any = real,
                           **kw: Any) -> Any:
                    _faults.enter_context(_commit_denied() if _damage == "commit"
                                          else _unwritable_trail(trail.trail_db_path(), _damage))
                    return _real(*args, **kw)

                with mock.patch("factonio.orchestrator.pause_owner.log_decision_once", side_effect=append), \
                        self.assertRaisesRegex(StateUnknown, "state_unknown: .*trail.db"):
                    R.resume_workstream(WS)
                faults.close()
                self.assertEqual((_open_holds(), _verify_cards(), _rows("resume_workstream")), (holds, [], []))
                self.assertEqual(_status(ctx["queued"]), "todo")
                self._assert_one_fresh_round(R.resume_workstream(WS), [], ["[verify:code]", "[verify:behavior]"])
                self.assertEqual(_status(ctx["queued"]), "ready")

    def test_a_board_failure_after_the_row_commits_refuses_and_the_next_resume_finishes(self):
        """Owner decision d_a94f36af5537: with the row committed, a failed release refuses ``state_unknown``; the
        Workstream still reads paused with every Card held, and the next resume ends with one fresh round per due
        Unit and the one row."""
        from factonio.orchestrator import spawn_build_card
        from factonio.orchestrator import pause_resume as R
        from factonio.orchestrator.panel import workstream_status

        with _paused_finished_feature() as ctx:
            with mock.patch.object(R, "release_holds", side_effect=sqlite3.OperationalError("disk I/O error")):
                first = R.resume_workstream(WS)
            self.assertEqual((first["ok"], first["paused"], first["resume_incomplete"], first.get("blocked_by")),
                             (False, True, True, "state_unknown"), first)
            self.assertIn("disk I/O error", first["error"])
            [row] = _rows("resume_workstream")
            earlier = [c["id"] for c in _verify_cards()]
            self.assertEqual((len(_open_holds()), len(earlier), {_status(c) for c in earlier}), (1, 2, {"todo"}))
            self.assertEqual((_status(ctx["queued"]), _dispatch(3)), ("todo", []))
            self.assertTrue(workstream_status(workstream=WS)["paused"])
            with self.assertRaisesRegex(ValueError, "is paused"):
                spawn_build_card(ctx["entry"]["slug"], WS, "u", "body")
            second = R.resume_workstream(WS)
            self.assertEqual((second["already_resumed"], second["decision_id"]), (False, row["id"]))
            self._assert_one_fresh_round(second, earlier, ["[verify:code]", "[verify:behavior]"])
            self.assertEqual(_status(ctx["queued"]), "ready")
            self.assertEqual((R.resume_workstream(WS)["already_resumed"], len(_rows("resume_workstream"))), (True, 1))

    def test_a_store_error_while_finishing_reports_the_cards_it_created_and_stays_paused(self):
        from factonio.orchestrator import pause_resume as R

        with _paused_finished_feature() as ctx:
            with mock.patch.object(R, "_finish", side_effect=sqlite3.DatabaseError("database disk image is malformed")):
                res = R.resume_workstream(WS)
            self._assert_incomplete(res, ctx["decision"], "database disk image is malformed")
            self.assertIn("state_unknown", res["error"])
            self.assertEqual(sorted(c["card_id"] for c in res["started"]), sorted(c["id"] for c in _verify_cards()))
            self.assertEqual((len(res["started"]), _status(ctx["queued"]), len(_open_holds())), (2, "todo", 1))

    def test_re_pausing_and_changing_the_model_yields_one_card_per_lane_with_the_new_model(self):
        """UC6: the interrupted run's Code Check is archived; the fresh round uses the current settings."""
        from factonio.config.config import list_repos, save_repos_store
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with _paused_finished_feature() as ctx:
            with _failing("factonio:verify-behavior", OSError("crash after the Code Check Card")):
                self._assert_incomplete(R.resume_workstream(WS), ctx["decision"], "crash after the Code Check")
            earlier = [c["id"] for c in _verify_cards()]
            again = A.pause_workstream(WS)
            self.assertEqual((again["already_paused"], again["decision_id"], len(_rows("pause_workstream"))),
                             (True, ctx["decision"], 1))
            repos = list_repos()
            repos[ctx["entry"]["slug"]]["models"] = {"verify_code": {"provider": "openai", "model": "gpt-5"}}
            save_repos_store(repos)
            done = R.resume_workstream(WS)
            self._assert_one_fresh_round(done, earlier, ["[verify:code]", "[verify:behavior]"])
            with _board() as conn:
                models = [r[0] for r in conn.execute("SELECT model_override FROM tasks WHERE title LIKE "
                                                     "'[verify:code]%' AND status != 'archived'")]
            self.assertEqual(models, ["gpt-5"])
            self.assertEqual((R.resume_workstream(WS)["started"], len(_verify_cards())), ([], 2))

    def test_a_missing_required_specialist_keeps_resume_incomplete_and_the_next_starts_a_full_round(self):
        """UC16: the built-in pair alone is not a complete round; the next resume archives it and creates the pair
        and the reviewer afresh."""
        from factonio.config.config import list_repos, save_repos_store
        from factonio.orchestrator import pause_resume as R

        with _paused_finished_feature() as ctx:
            repos = list_repos()
            repos[ctx["entry"]["slug"]]["specialist_reviewers"] = [
                {"id": "maint", "name": "Maintainability", "role": "required", "brief": "Flag duplication.",
                 "model": None}]
            save_repos_store(repos)
            with _failing("factonio:verify-specialist", OSError("disk full on the required specialist")):
                first = R.resume_workstream(WS)
            self._assert_incomplete(first, ctx["decision"], "maint")
            earlier = [c["id"] for c in _verify_cards()]
            self.assertEqual(len(earlier), 2)
            second = R.resume_workstream(WS)
            self._assert_one_fresh_round(second, earlier, ["[verify:code]", "[verify:behavior]", "[specialist:maint]"])
            self.assertEqual(_status(ctx["queued"]), "ready")

    def test_a_failed_mechanical_verification_is_reported_and_starts_nothing(self):
        from factonio import trail
        from factonio.orchestrator import pause_resume as R

        with _paused_finished_feature() as ctx:
            trail.record_transition("mechanical_verify", workstream=WS, phase="verify", result="fail",
                                    evidence={"repo": ctx["entry"]["repo"], "branch": "feat", "head_sha": ctx["head"],
                                              "unit": None})
            with mock.patch("factonio.orchestrator.spawn_verification_pair") as spawn:
                res = R.resume_workstream(WS)
            self.assertEqual((res["ok"], spawn.call_count, _verify_cards()), (True, 0, []))
            self.assertTrue(any("Mechanical Verification failed" in s for s in res["next_steps"]), res)

    def test_a_later_pass_at_the_same_identity_supersedes_an_earlier_failure(self):
        """Advisory evidence-integrity finding (t_72020144): Mechanical Verification fails, then passes for the same
        target, head and Unit; resume uses the newest result and starts the due round."""
        from factonio import trail
        from factonio.orchestrator import pause_resume as R

        with _paused_finished_feature() as ctx:
            receipt = {"repo": ctx["entry"]["repo"], "branch": "feat", "head_sha": ctx["head"], "unit": None}
            for result in ("fail", "pass"):
                trail.record_transition("mechanical_verify", workstream=WS, repo_slug=ctx["entry"]["slug"],
                                        phase="verify", result=result, evidence=receipt)
            res = R.resume_workstream(WS)
            self.assertTrue(res["ok"], res)
            self.assertFalse(any("Mechanical Verification failed" in s for s in res["next_steps"]), res)
            self.assertEqual(sorted(c["title"].split()[0] for c in _verify_cards()),
                             ["[verify:behavior]", "[verify:code]"])


    def test_fresh_round_keys_are_unique_to_each_run_and_never_return_an_earlier_card(self):
        """Hermes returns any unarchived Card for a known idempotency key, even a ``done`` one; each resume call's
        Panel lanes carry keys of their own, holding the pause and no model."""
        from hermes_cli import kanban_db as kb

        from factonio import orchestrator

        from factonio.foundation.store_kanban import owner_action
        from factonio.orchestrator import pause_actions as A

        with _paused_finished_feature() as ctx:
            # A resume of the pause is running: its row is recorded and the pause's hold Card is still open.
            A.record_pause_once("resume_workstream", workstream=WS, actor="cli", why="resume", result="resumed",
                                evidence={"pause_decision_id": ctx["decision"]}, repo=ctx["entry"]["slug"])

            def spawn() -> list[str]:
                with owner_action(WS, ctx["decision"]):
                    res = orchestrator.spawn_verification_pair(
                        ctx["entry"]["slug"], WS, branch="feat", head_sha=ctx["head"], base_branch="main",
                        rigor="high", panel_models=PANEL, impl_card_id=ctx["build"], resume_of=ctx["decision"])
                return [lane[k] for lane in res["panel"]["lanes"] for k in ("verify_code_task_id",
                                                                             "verify_behavior_task_id")]

            first = spawn()
            with _board() as conn:
                for card in first:
                    kb.complete_task(conn, card, result="pass", summary="pass", force=True)
            second = spawn()
            with _board() as conn:
                keys = [r[0] for r in conn.execute("SELECT idempotency_key FROM tasks WHERE id IN (%s)" % ",".join(
                    "?" * len(first + second)), first + second)]
            self.assertEqual((len(set(first + second)), len(set(keys))), (8, 8))
            self.assertTrue(all(k.startswith(f"factonio-resume:{ctx['decision']}:") for k in keys), keys)
            self.assertFalse(any(m.split("/")[-1] in k for k in keys for m in PANEL), keys)
            self.assertEqual({c["status"] for c in _verify_cards()}, {"todo"})


    def test_panel_members_of_one_vendor_family_each_get_their_own_cards(self):
        """Regression (Code Check reject t_b295a26d): resume keys each Card by its lane and panel member, never by
        its title, so two members of one vendor family get a Card each; within one run a lane's key is stable."""
        from collections import Counter
        from factonio.orchestrator import pause_resume as R

        from factonio.config.config import list_repos, save_repos_store
        from factonio.orchestrator import verify as V

        panel = ["anthropic/claude-opus-4-6", "anthropic/claude-sonnet-4-5", "openai/gpt-5"]
        with _paused_finished_feature() as ctx:
            repos = list_repos()
            repos[ctx["entry"]["slug"]].update(default_rigor="high", models={"verify_panel": panel})
            save_repos_store(repos)
            res = R.resume_workstream(WS)
            self.assertTrue(res["ok"], res)
            cards = _verify_cards()
            with _board() as conn:
                models = Counter(r[0] for r in conn.execute(
                    "SELECT model_override FROM tasks WHERE title LIKE '[verify:%' AND status != 'archived'"))
            self.assertEqual((len(cards), sorted(models.values()), len(models)), (6, [2, 2, 2], 3), models)
            self.assertEqual(sorted(c["card_id"] for c in res["started"]), sorted(c["id"] for c in cards))
            again = R.resume_workstream(WS)
            self.assertEqual((again["already_resumed"], again["started"], len(_verify_cards())), (True, [], 6))
        run = {"resume_of": "d_x", "resume_nonce": "n1", "unit": "u", "target_info": {"head_sha": "a" * 40}}
        self.assertEqual(V._resume_key(run, "panel:1:code"), V._resume_key(dict(run), "panel:1:code"))
        self.assertNotEqual(V._resume_key(run, "panel:0:code"), V._resume_key(run, "panel:1:code"))


class TestResumeDueFromRecords(unittest.TestCase):
    """UC24, UC25, UC27: due Units come from recorded Build heads, completed rounds and land records; a missing
    branch never refuses resume on its own, and only a Build that recorded no head reads its live branch."""

    def test_due_units_ignore_live_branches_except_the_no_head_fallback(self):
        """Over generated Build, round and land records, deleting every branch changes the plan only for Units
        whose Build recorded no head."""
        import random

        from factonio.verification.pause import resume_plan

        rng = random.Random(476)
        heads = [c * 40 for c in "abcdef"]
        for _ in range(300):
            builds, completed, landed = [], [], []
            for i in range(rng.randint(1, 5)):
                build = {"card_id": f"t_{i}", "repo": "acme/svc", "branch": f"f{i}", "unit": f"u{i}",
                         "recorded_head": rng.choice([None, *heads])}
                builds.append(build)
                if rng.random() < 0.3:
                    completed.append({"repo": "acme/svc", "branch": f"f{i}", "unit": f"u{i}",
                                      "head_sha": rng.choice(heads)})
                if rng.random() < 0.3:
                    landed.append({"repo": "acme/svc", "branch": f"f{i}"})
            facts = {"pending_decisions": 0, "completed": completed, "landed": landed}
            live = resume_plan({**facts, "builds": [{**b, "live_head": rng.choice(heads)} for b in builds]})
            gone = resume_plan({**facts, "builds": builds})
            fallback = {b["card_id"] for b in builds if b["recorded_head"] is None}
            self.assertEqual([s for s in live["start"] if s["card_id"] not in fallback],
                             [s for s in gone["start"] if s["card_id"] not in fallback])
            self.assertEqual(gone["state_unknown"], any(f"build {c} " in " ".join(gone["unknown"]) for c in fallback))

    def _unit(self, conn: Any, unit: str) -> str:
        from hermes_cli import kanban_db as kb

        build = _create(conn, f"[build] {unit}", body=f"## Factonio Build Card\n- Unit: `{unit}`\n")
        kb.claim_task(conn, build)
        return build

    def _verified(self, ctx: dict[str, Any], unit: str, branch: str) -> str:
        """A Unit whose Build recorded ``branch``'s head and whose round there is all ``done``; then the branch is
        deleted."""
        head = _branch(ctx["repo"], branch, f"{unit}.txt")
        with _board() as conn:
            build = self._unit(conn, unit)
        _finish_build(build, ctx["entry"], branch, head)
        _fake_round(ctx["entry"], {"branch": branch, "head_sha": head, "unit": unit}, done=True)
        subprocess.run(["git", "-C", str(ctx["repo"]), "branch", "-D", branch], check=True, capture_output=True)
        return head

    def _resume_without_branch_reads(self) -> dict[str, Any]:
        from factonio.orchestrator import pause_resume as R

        with mock.patch.object(R, "live_head", side_effect=AssertionError("a live branch was read")):
            return R.resume_workstream(WS)

    def test_a_verified_unit_that_landed_beside_a_running_one(self):
        """UC24: Unit A landed locally (merged ``land_change``, branch deleted); Unit B finishes during the pause.
        A gets no Card, its branch is never read, and one fresh round starts for B at hB."""
        from factonio import trail
        from factonio.orchestrator import pause_actions as A

        with _paused_finished_feature() as ctx:
            head = self._verified(ctx, "unit-a", "done/a")
            trail.record_transition("land_change", repo_slug=ctx["entry"]["slug"], phase="merge", result="merged",
                                    why="landed", evidence={"change_id": "done/a", "repo": ctx["entry"]["repo"],
                                                            "head_sha": head, "delete_branch": True})
            with _board() as conn:
                running = self._unit(conn, "unit-b")
            A.pause_workstream(WS)
            hb = _branch(ctx["repo"], "next/b", "b.txt")
            _finish_build(running, ctx["entry"], "next/b", hb)
            res = self._resume_without_branch_reads()
            self.assertTrue(res["ok"], res)
            started = {c["card_id"] for c in res["started"]}
            titles = [c["title"] for c in _verify_cards() if c["id"] in started]
            self.assertEqual(sorted(t.split("@")[-1] for t in titles), ["feat", "feat", "next/b", "next/b"])
            self.assertEqual(len(_rows("resume_workstream")), 1)

    def test_a_done_build_with_no_verification_gets_a_round_whether_or_not_its_branch_exists(self):
        """UC25: the recorded head is known, so a deleted branch without a land record does not refuse; the real
        round is created at that head."""
        for deleted in (False, True):
            with self.subTest(deleted=deleted), _paused_finished_feature() as ctx:
                if deleted:
                    subprocess.run(["git", "-C", str(ctx["repo"]), "branch", "-D", "feat"], check=True,
                                   capture_output=True)
                res = self._resume_without_branch_reads()
                self.assertTrue(res["ok"], res)
                self.assertEqual(sorted((c["title"].split()[0], c["status"]) for c in _verify_cards()),
                                 [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])
                [row] = _rows("spawn_verify")
                self.assertEqual(row["evidence"]["head_sha"], ctx["head"])

    def test_an_already_verified_unit_whose_branch_was_deleted_is_not_due(self):
        """UC27: a done round at the recorded head settles the Unit; the missing branch causes no refusal."""
        with _paused_finished_feature() as ctx:
            self._verified(ctx, "unit-a", "done/a")
            with mock.patch("factonio.orchestrator.spawn_verification_pair",
                            side_effect=lambda _r, _w, **kw: _fake_round(ctx["entry"], kw)) as spawn:
                res = self._resume_without_branch_reads()
            self.assertTrue(res["ok"], res)
            self.assertEqual([c.kwargs.get("unit") for c in spawn.call_args_list], [None])  # only the feature Build

    def test_a_done_mechanical_only_round_in_any_recorded_spelling_settles_its_unit(self):
        """Evidence-integrity review t_99add702: a done Code Check-only round settles its Unit whether its row uses
        the canonical spelling or the pre-rename one the panel reader accepts (``layer_a_deterministic``,
        ``layer_a_receipt``, ``verify_diff_task_id``): resume starts no round and archives nothing of it."""
        from hermes_cli import kanban_db as kb

        from factonio import trail

        receipt = {"ran": True, "ok": True, "hooks_ok": True}
        spellings = {"canonical": {"blackbox_mode": "mechanical_only", "mechanical_checks_receipt": receipt},
                     "historical": {"blackbox_mode": "layer_a_deterministic", "layer_a_receipt": receipt}}
        for name, mode in spellings.items():
            with self.subTest(spelling=name), _paused_finished_feature() as ctx:
                with _board() as conn:
                    code = _verify_card(conn, ctx["entry"], "feat", ctx["head"])
                    kb.complete_task(conn, code, result="pass", summary="pass", force=True)
                lane = "verify_code_task_id" if name == "canonical" else "verify_diff_task_id"
                trail.record_transition("spawn_verify", workstream=WS, repo_slug=ctx["entry"]["slug"], phase="verify",
                                        card_id=ctx["build"], why="round", result="spawned", evidence={
                                            "branch": "feat", "head_sha": ctx["head"], lane: code,
                                            "blackbox_card_id": None, **mode})
                with mock.patch("factonio.orchestrator.spawn_verification_pair",
                                side_effect=AssertionError("a Verification round was started")):
                    res = self._resume_without_branch_reads()
                self.assertTrue(res["ok"], res)
                self.assertEqual((res["started"], res["invalidated"], _status(code)), ([], [], "done"))


class TestNoAutomaticRecovery(unittest.TestCase):
    """UC17: no hook reads pause state; ticks, Card completions and a plugin re-registration change nothing."""

    @staticmethod
    def _hooks() -> dict[str, list[Any]]:
        import factonio

        ctx = mock.MagicMock()
        factonio.register(ctx)
        hooks: dict[str, list[Any]] = {}
        for call in ctx.register_hook.call_args_list:
            hooks.setdefault(call.args[0], []).append(call.args[1])
        return hooks

    def test_no_registered_hook_belongs_to_the_pause(self):
        hooks = self._hooks()
        self.assertNotIn("kanban_task_claimed", hooks)
        modules = {getattr(cb, "__module__", "") for cbs in hooks.values() for cb in cbs}
        self.assertEqual([m for m in modules if "pause" in m], [])
        self.assertNotIn("kanban_task_claimed", (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    def test_ticks_completions_and_a_restart_change_nothing(self):
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_resume as R

        with _paused_finished_feature():
            with _failing("factonio:verify-behavior", OSError("interrupted")):
                self.assertTrue(R.resume_workstream(WS)["resume_incomplete"])
            with _board() as conn:
                running = _create(conn, "[build] running")
                kb.claim_task(conn, running)
            before = (_board_state(), len(_rows("pause_workstream")), _rows("resume_workstream"), _count())
            hooks = self._hooks()  # a fresh registration, as after a gateway restart
            self.assertEqual(_dispatch(3), [])
            with _board() as conn:
                kb.complete_task(conn, running, result="ok", summary="done", force=True)
            for name, kwargs in (("on_kanban_dispatch_tick", {"board": None, "dry_run": False}),
                                 ("kanban_task_completed", {"task_id": running, "board": None})):
                for cb in hooks.get(name, []):
                    with contextlib.suppress(Exception):  # observers; only their effect on the board matters
                        cb(**kwargs)
            self.assertEqual(_dispatch(3), [])
            after = (_board_state(), len(_rows("pause_workstream")), _rows("resume_workstream"), _count())
            self.assertEqual(after[1:], before[1:])
            self.assertEqual([s for s in after[0] if s[0] != running], [s for s in before[0] if s[0] != running])


def _trail_refuses() -> Any:
    from factonio.trail.store import TrailUnavailable

    return TrailUnavailable("the Decision Trail trail.db is unreadable (locked)", WS)


def _move_trail(aside: Path, *, back: bool = False) -> None:
    """Move `trail.db` with its WAL files into ``aside`` (``back``: return them)."""
    from factonio import trail

    path = trail.trail_db_path()
    aside.mkdir(exist_ok=True)
    for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
        src, dst = (aside / name, path.with_name(name)) if back else (path.with_name(name), aside / name)
        with contextlib.suppress(FileNotFoundError):
            os.replace(src, dst)


def _work_board() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Every work Card's status and every dependency link (the pause's own hold Card has no assignee)."""
    with _board() as conn:
        cards = [(r[0], r[1]) for r in conn.execute(
            "SELECT id, status FROM tasks WHERE COALESCE(assignee, '') != '' ORDER BY rowid")]
        links = [(r[0], r[1]) for r in conn.execute("SELECT parent_id, child_id FROM task_links ORDER BY 1, 2")]
    return cards, links


class TestPauseHoldsBeforeItRecords(unittest.TestCase):
    """Regression (Code Check reject t_474d07a9, owner decision d_e3fe0486b8cd): pause links every queued Card under
    the hold Card before it records its row, so a real dispatcher tick starts a Card only before its link (reported
    under ``running``) and never once the row commits; a Trail that refuses the row leaves the board as it was."""

    def test_a_dispatcher_claim_during_the_hold_is_reported_running_never_neither(self):
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                claimed = _create(conn, "[build] claimed while pause links")
                blocked = _create(conn, "[define] blocked", skill="factonio:define")
                kb.block_task(conn, blocked, reason="ask", kind="needs_input")
            real_link, ticks = kb.link_tasks, []

            def tick_then_link(conn: Any, parent: str, child: str, **kw: Any) -> bool:
                if not ticks:  # one real dispatcher tick on its own connection, before the first link
                    ticks.append(_dispatch(1))
                return real_link(conn, parent, child, **kw)

            with mock.patch.object(kb, "link_tasks", side_effect=tick_then_link):
                res = A.pause_workstream(WS)
            self.assertEqual((ticks, _status(claimed)), ([[claimed]], "running"))
            self.assertEqual((res["ok"], [r["card_id"] for r in res["running"]], res["held"]),
                             (True, [claimed], [blocked]))
            [row] = _rows("pause_workstream")
            self.assertEqual(([r["card_id"] for r in row["evidence"]["running"]], row["evidence"]["held"]),
                             ([claimed], [blocked]))

    def test_a_card_queued_when_the_row_commits_is_held_and_no_tick_starts_it(self):
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued at pause")
            real, seen = A.record_pause_once, {}

            def record_between_ticks(*args: Any, **kw: Any) -> Any:
                seen["before"] = (_dispatch(1), _status(queued))
                recorded = real(*args, **kw)
                seen["after"] = (_dispatch(1), _status(queued), len(_rows("pause_workstream")))
                return recorded

            with mock.patch.object(A, "record_pause_once", side_effect=record_between_ticks):
                res = A.pause_workstream(WS)
            self.assertEqual(seen, {"before": ([], "todo"), "after": ([], "todo", 1)})
            self.assertEqual((res["ok"], res["running"], res["held"]), (True, [], [queued]))
            self.assertEqual((_dispatch(3), _status(queued)), ([], "todo"))

    def test_a_trail_that_refuses_the_row_leaves_the_board_unchanged(self):
        from hermes_cli import kanban_db as kb

        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                ready = _create(conn, "[build] ready")
                _create(conn, "[build] after it", parents=[ready])
                blocked = _create(conn, "[define] blocked", skill="factonio:define")
                kb.block_task(conn, blocked, reason="ask", kind="needs_input")
            before = _work_board()
            for failure, message in ((_trail_refuses(), "the Decision Trail trail.db is unreadable"),
                                     (ValueError("bad row"), "recording the pause in the Decision Trail trail.db failed \\(bad row\\)")):
                with self.subTest(failure=failure), mock.patch.object(A, "record_pause_once", side_effect=failure), \
                        self.assertRaisesRegex(StateUnknown, f"state_unknown: {message}") as refused:
                    A.pause_workstream(WS)
                self.assertEqual(refused.exception.workstream, WS)
                self.assertEqual((_work_board(), _open_holds(), _rows("pause_workstream")), (before, [], []))
            self.assertEqual(_dispatch(1), [ready])

    def test_a_pause_another_board_recorded_meanwhile_undoes_this_boards_hold(self):
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            before = _work_board()
            theirs = {"id": "d_0123456789ab", "decision": "pause_workstream", "evidence": {"board": "/elsewhere.db"}}
            with mock.patch.object(A, "record_pause_once", return_value=(theirs, False)):
                res = A.pause_workstream(WS)
            self.assertEqual((res["ok"], res["already_paused"], res["decision_id"], res["held"], res["board"]),
                             (True, True, theirs["id"], [], "/elsewhere.db"))
            self.assertEqual((_work_board(), _open_holds(), _status(queued)), (before, [], "ready"))

    def test_a_store_that_fails_after_the_hold_gets_the_hold_undone_and_is_named(self):
        """Regression (Code Check reject t_dfcd92b7): a corrupt Trail or a failing board read after the hold undoes
        it and names the store that failed; once the store is restored, pause and resume both work."""
        from hermes_cli import kanban_db as kb

        from factonio import trail
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        for store, other in (("trail.db", "kanban.db"), ("kanban.db", "trail.db")):
            with self.subTest(store=store), isolated_hermes_home(stores=True) as home, \
                    contextlib.ExitStack() as faults:
                with _board() as conn:
                    kb.claim_task(conn, _create(conn, "[build] running"))  # its forge writes are evidence
                    queued = _create(conn, "[build] queued")
                before, aside, real = _work_board(), home / "aside", A.hold_cards

                def hold_then_fail(*args: Any, _store: str = store, _faults: Any = faults, _aside: Path = aside,
                                   _real: Any = real) -> Any:
                    held = _real(*args)
                    if _store == "trail.db":
                        _move_trail(_aside)
                        trail.trail_db_path().write_bytes(b"not a database" * 512)
                    else:
                        _faults.enter_context(mock.patch.object(
                            A, "held_ids", side_effect=sqlite3.OperationalError("disk I/O error")))
                    return held

                with mock.patch.object(A, "hold_cards", side_effect=hold_then_fail), \
                        self.assertRaisesRegex(StateUnknown, f"state_unknown: .*{store}") as refused:
                    A.pause_workstream(WS)
                faults.close()
                self.assertNotIn(other, str(refused.exception))
                if store == "trail.db":
                    trail.trail_db_path().unlink()
                    _move_trail(aside, back=True)
                self.assertEqual((_work_board(), _open_holds(), _rows("pause_workstream")), (before, [], []))
                self.assertEqual((A.pause_workstream(WS)["already_paused"], _status(queued)), (False, "todo"))
                self.assertEqual((R.resume_workstream(WS)["ok"], _open_holds()), (True, []))

    def test_a_repeated_pause_that_leaves_a_card_neither_running_nor_held_refuses_and_keeps_the_hold(self):
        """Regression (Code Check reject at 070423bd, spec pause step 3): a Card the dispatcher claims while a
        repeated pause links and that blocks before the re-read is neither running nor held; the repeated pause
        refuses with state_unknown naming it, records nothing and keeps the recorded pause's hold."""
        from hermes_cli import kanban_db as kb

        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                held = _create(conn, "[build] held")
            first = A.pause_workstream(WS)
            with _board() as conn:
                late = _create(conn, "[build] created after the pause")
            holds, real_link = _open_holds(), kb.link_tasks

            def claim_link_then_block(conn: Any, parent: str, child: str, **kw: Any) -> bool:
                kb.claim_task(conn, child)
                try:
                    return real_link(conn, parent, child, **kw)
                finally:
                    kb.block_task(conn, child, reason="ask", kind="needs_input")

            with mock.patch.object(kb, "link_tasks", side_effect=claim_link_then_block), \
                    self.assertRaisesRegex(StateUnknown, f"state_unknown: .*{late}"):
                A.pause_workstream(WS)
            self.assertEqual((_status(late), _status(held), _open_holds(), len(_rows("pause_workstream"))),
                             ("blocked", "todo", holds, 1))
            again = A.pause_workstream(WS)
            self.assertEqual((again["decision_id"], again["held"]), (first["decision_id"], [held, late]))

    def test_a_link_hermes_refuses_for_a_queued_card_is_never_swallowed(self):
        """Regression (Code Check reject at 070423bd): a link error for a Card that is neither running nor
        finished is surfaced: the first pause undoes its hold and refuses with state_unknown naming the Card and
        the error, before any row."""
        from hermes_cli import kanban_db as kb

        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            before = _work_board()
            with mock.patch.object(kb, "link_tasks", side_effect=ValueError("would create a cycle")), \
                    self.assertRaisesRegex(StateUnknown, f"state_unknown: .*{queued}.*would create a cycle"):
                A.pause_workstream(WS)
            self.assertEqual((_work_board(), _open_holds(), _rows("pause_workstream")), (before, [], []))

    def _assert_refused_unchanged(self, pattern: str, **patches: Any) -> None:
        """A first and a repeated pause each refuse with state_unknown matching ``pattern`` while ``patches``
        (``target=side_effect``) apply: the first changes nothing, the repeated one keeps the recorded hold."""
        from hermes_cli import kanban_db as kb

        from factonio import orchestrator
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            for repeated in (False, True):
                if repeated:
                    A.pause_workstream(WS)
                    with _board() as conn:
                        late = _create(conn, "[build] created after the pause")
                before, holds, rows = _work_board(), _open_holds(), len(_rows("pause_workstream"))
                with self.subTest(repeated=repeated), contextlib.ExitStack() as stack:
                    for target, effect in patches.items():
                        owner = {"link_tasks": kb, "needs_you_total": orchestrator}.get(target, A)
                        stack.enter_context(mock.patch.object(owner, target, side_effect=effect))
                    with self.assertRaisesRegex(StateUnknown, pattern) as refused:
                        A.pause_workstream(WS)
                    self.assertEqual((refused.exception.blocked_by, refused.exception.workstream),
                                     ("state_unknown", WS))
                self.assertEqual((_work_board(), _open_holds(), len(_rows("pause_workstream"))),
                                 (before, holds, rows))
                self.assertEqual(_status(queued), "todo" if repeated else "ready")
            self.assertEqual((_status(late), A.pause_workstream(WS)["held"]), ("ready", [queued, late]))

    def test_an_unreadable_pending_decision_count_refuses_before_the_hold(self):
        """Regression (Code Check reject t_2cec5840, spec pause step 1): pending decisions that cannot be read are
        unknown pause evidence; pause refuses with state_unknown and changes nothing."""
        for fault in (sqlite3.OperationalError("database is locked (pending decision read)"),
                      OSError(5, "Input/output error")):
            with self.subTest(fault=type(fault).__name__):
                self._assert_refused_unchanged("state_unknown: .*pending decisions.*(database is locked|Input/out)",
                                               needs_you_total=fault)

    def test_a_board_error_while_holding_refuses_state_unknown_naming_the_board(self):
        """Regression (Code Check reject t_2cec5840, spec pause steps 3 and 4): a store error while the hold is
        applied is state_unknown naming kanban.db; a first pause undoes its hold, a repeated one keeps it."""
        for fault in (sqlite3.OperationalError("database is locked (link)"), OSError(5, "Input/output error")):
            with self.subTest(fault=type(fault).__name__):
                self._assert_refused_unchanged("state_unknown: the board kanban.db is unreadable", link_tasks=fault)

    def test_an_uninitialized_trail_is_refused_and_never_initialized(self):
        """Regression (Code Check reject at 070423bd): pause and resume append only to an initialized Trail; an
        empty file or a schema-less SQLite file in its place is state_unknown, gets no schema, and pause's hold
        is undone (resume's stays open, so the Workstream stays paused)."""
        from factonio import trail
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A
        from factonio.orchestrator import pause_owner as O
        from factonio.orchestrator import pause_resume as R

        def empty(path: Path) -> None:
            path.write_bytes(b"")

        def schemaless(path: Path) -> None:
            with contextlib.closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE unrelated (x)")
                conn.commit()

        for action, plant in ((a, f) for a in ("pause", "resume") for f in (empty, schemaless)):
            with self.subTest(action=action, store=plant.__name__), isolated_hermes_home(stores=True) as home:
                with _board() as conn:
                    _create(conn, "[build] queued")
                if action == "resume":
                    A.pause_workstream(WS)
                before, aside, real = _work_board(), home / "aside", O.log_decision_once

                def swap_then_append(*args: Any, _aside: Path = aside, _real: Any = real, _plant: Any = plant,
                                     **kw: Any) -> Any:
                    _move_trail(_aside)
                    _plant(trail.trail_db_path())
                    return _real(*args, **kw)

                with mock.patch("factonio.orchestrator.pause_owner.log_decision_once", side_effect=swap_then_append), \
                        self.assertRaisesRegex(StateUnknown, "state_unknown: .*trail.db is uninitialized"):
                    {"pause": A.pause_workstream, "resume": R.resume_workstream}[action](WS)
                planted = trail.trail_db_path()
                with contextlib.closing(sqlite3.connect(f"{planted.as_uri()}?mode=ro", uri=True)) as conn:
                    tables = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
                self.assertEqual(tables, [] if plant is empty else ["unrelated"])
                planted.unlink()
                _move_trail(aside, back=True)
                self.assertEqual((_work_board(), _rows("pause_workstream" if action == "pause" else
                                                       "resume_workstream")), (before, []))
                self.assertEqual(len(_open_holds()), int(action == "resume"))
                self.assertTrue({"pause": A.pause_workstream, "resume": R.resume_workstream}[action](WS)["ok"])

    def test_a_trail_deleted_right_before_the_append_is_refused_and_never_recreated(self):
        """Regression (Code Check reject t_dfcd92b7): pause and resume append their row on the existing Trail
        only; only Workstream start creates trail.db."""
        from factonio import trail
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A
        from factonio.orchestrator import pause_owner as O
        from factonio.orchestrator import pause_resume as R

        for action in ("pause", "resume"):
            with self.subTest(action=action), isolated_hermes_home(stores=True) as home:
                with _board() as conn:
                    _create(conn, "[build] queued")
                if action == "resume":
                    A.pause_workstream(WS)
                before, aside, real = _work_board(), home / "aside", O.log_decision_once

                def vanish_then_append(*args: Any, _aside: Path = aside, _real: Any = real, **kw: Any) -> Any:
                    _move_trail(_aside)
                    return _real(*args, **kw)

                with mock.patch("factonio.orchestrator.pause_owner.log_decision_once", side_effect=vanish_then_append), \
                        self.assertRaisesRegex(StateUnknown, "state_unknown: .*trail.db is missing"):
                    {"pause": A.pause_workstream, "resume": R.resume_workstream}[action](WS)
                self.assertFalse(os.path.lexists(trail.trail_db_path()))
                _move_trail(aside, back=True)
                self.assertEqual((_work_board(), _rows("pause_workstream" if action == "pause" else
                                                       "resume_workstream")), (before, []))
                self.assertEqual(len(_open_holds()), int(action == "resume"))
                self.assertTrue({"pause": A.pause_workstream, "resume": R.resume_workstream}[action](WS)["ok"])


class TestCreationGateConcurrency(unittest.TestCase):
    def test_creations_racing_a_pause_are_held_or_refused(self):
        """UC8: two spawns race the owner's pause; nothing of W is ready once it returns."""
        from factonio.orchestrator import pause_actions as A, spawn_build_card, spawn_design_card

        for attempt in range(3):
            with self.subTest(attempt=attempt), isolated_hermes_home(stores=True) as home:
                _repo, entry = _register_repo(home)
                with _board() as conn:
                    _create(conn, "[build] seed")

                def attempt_spawn(fn: Any) -> Any:
                    try:
                        return fn()
                    except ValueError as exc:
                        return exc

                results = _run_concurrently(
                    partial(attempt_spawn, partial(spawn_build_card, entry["slug"], WS, "u", "body")),
                    partial(attempt_spawn, partial(spawn_design_card, entry["slug"], WS)),
                    partial(A.pause_workstream, WS))
                paused = results[2]
                created = [r["task_id"] for r in results[:2] if isinstance(r, dict)]
                for refused in (r for r in results[:2] if isinstance(r, Exception)):
                    self.assertIn(f"paused (decision {paused['decision_id']})", str(refused))
                self.assertEqual(sorted(set(created) & set(paused["held"])), sorted(created))
                with _board() as conn:
                    ready = conn.execute("SELECT COUNT(*) FROM tasks WHERE tenant = ? AND status = 'ready'",
                                         (WS,)).fetchone()[0]
                self.assertEqual(ready, 0)
                shutil.rmtree(home / "dev", ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
