"""Workstream pause (#476 Unit 1), store boundary: one non-mutating health check of the board and the Decision Trail
in front of every pause, resume, start, status and Card creation, one ``state_unknown`` envelope naming the
Workstream and the store, existing-only Workstream Trail writers with start as the only Workstream creator of
`trail.db` (a Repository-level write still creates it), archived Cards
as Workstream history, and ``paused: null`` in status whenever the state is unknown.

Every case drives the public owner CLI (`handle_cli`) or the agent tools with real stores, git and Mechanical
Verification (observed, never replaced).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests.test_workstream_pause import WS, _board, _branch, _register_repo, _rows  # noqa: E402

OTHER = "acme-other-ws"


def _cli(*argv: str) -> dict[str, Any]:
    """`hermes factonio <argv> --json` in process: its JSON plus ``rc``; an escaping exception fails the test."""
    from factonio.entrypoints.commands import handle_cli, setup_parser

    parser = argparse.ArgumentParser()
    setup_parser(parser)
    out, code = io.StringIO(), 0
    try:
        with contextlib.redirect_stdout(out):
            handle_cli(parser.parse_args([*argv, "--json"]), PLUGIN_ROOT)
    except SystemExit as exc:
        code = int(exc.code or 0)
    return {**json.loads(out.getvalue()), "rc": code}


def _tool(name: str, **args: Any) -> dict[str, Any]:
    from factonio.entrypoints.agent_tools import TOOL_SPECS, _json_tool_handler

    spec = next(s for s in TOOL_SPECS if s.name == f"factonio_{name}")
    return json.loads(_json_tool_handler(spec)(args))


def _card(conn: Any, title: str, *, ws: str = WS, assignee: str = "factonio") -> str:
    """A Card created straight through Hermes: no Trail entry is written for it."""
    from hermes_cli import kanban_db as kb

    return kb.create_task(conn, title=title, assignee=assignee, tenant=ws, skills=["factonio:define"])


def _count(path: Path, table: str) -> Any:
    if not path.exists():
        return None
    try:
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.Error:
        return "unreadable"


def _stores(home: Path, *, digest: bool = False) -> dict[str, Any]:
    """Each store's presence, permission bits, row count and (``digest``: a store no SQLite connection holds) bytes."""
    from factonio import trail

    out: dict[str, Any] = {}
    for path, table in ((home / "kanban.db", "tasks"), (trail.trail_db_path(), "decisions")):
        if not path.exists():
            out[path.name] = None
            continue
        out[path.name] = (oct(path.stat().st_mode & 0o777), _count(path, table),
                          hashlib.sha256(path.read_bytes()).hexdigest() if digest else None)
    return out


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Another writer holds ``path``'s write lock past both stores' (shortened) busy waits."""
    from factonio import trail

    holder = sqlite3.connect(str(path))
    holder.execute("BEGIN IMMEDIATE")
    try:
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_BUSY_TIMEOUT_MS": "100"}), \
                mock.patch.multiple(trail, _BUSY_TIMEOUT_MS=100, _RETRY_ATTEMPTS=1, _DURABLE_DEADLINE_S=0.5):
            yield
    finally:
        holder.rollback()
        holder.close()


@contextlib.contextmanager
def _read_only(path: Path) -> Iterator[None]:
    path.chmod(0o444)
    try:
        yield
    finally:
        for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
            with contextlib.suppress(FileNotFoundError):
                path.with_name(name).chmod(0o600)


@contextlib.contextmanager
def _workstream() -> Iterator[dict[str, Any]]:
    """A started Workstream: a registered repository with a ``feat`` branch, a queued Card and its Trail entry."""
    from factonio import trail

    with isolated_hermes_home(stores=True) as home:
        repo, entry = _register_repo(home)
        head = _branch(repo, "feat")
        trail.log_decision("start_workstream", workstream=WS, phase="define", result="spawned")
        with _board() as conn:
            queued = _card(conn, "[define] queued")
        yield {"home": home, "repo": repo, "slug": entry["slug"], "head": head, "queued": queued}


def _commands(ctx: dict[str, Any]) -> dict[str, Callable[[], dict[str, Any]]]:
    """Every pause, resume, start, Verification and Card-creating surface of one Workstream."""
    slug = ctx["slug"]
    return {
        "pause": lambda: _cli("pause", WS),
        "resume": lambda: _cli("resume", WS),
        "start": lambda: _cli("start", slug, "Another request", "--mode", "quick"),
        "verify": lambda: _cli("verify", slug, "--workstream", WS, "--branch", "feat", "--head-sha", ctx["head"]),
        "spawn_build": lambda: _tool("spawn_build", repo=slug, workstream=WS, title="t", body="b"),
        "spawn_design": lambda: _tool("spawn_design", repo=slug, workstream=WS, provider="hermes"),
        "design_off": lambda: _tool("spawn_design", repo=slug, workstream=WS, provider="off"),
    }


class TestStoreBoundary(unittest.TestCase):
    """Review findings 1-4 and 10 (owner decision d_26a3bed82418): a damaged board or Trail refuses every command with
    ``{ok: false, workstream, blocked_by: state_unknown, error}`` naming the store, changes nothing (no row, no Card,
    no Mechanical Verification, no created, initialized or re-permissioned store), and status reports ``paused:
    null``."""

    def _assert_refused_everywhere(self, ctx: dict[str, Any], store: str, *, digest: bool = False,
                                   cold: bool = False) -> None:
        from hermes_cli import kanban_db_connect as kdc

        from factonio import orchestrator as O

        before = _stores(ctx["home"], digest=digest)
        for name, run in _commands(ctx).items():
            with self.subTest(command=name), mock.patch.object(O, "run_mechanical_verify",
                                                               wraps=O.run_mechanical_verify) as mv:
                if cold:
                    kdc._INITIALIZED_PATHS.clear()
                res = run()
                expected_ws = "local-svc-another-request" if name == "start" else WS
                self.assertEqual((res["ok"], res.get("blocked_by"), res.get("workstream")),
                                 (False, "state_unknown", expected_ws), res)
                self.assertIn(store, res["error"])
                if "rc" in res:
                    self.assertEqual(res["rc"], 1)
                mv.assert_not_called()
                self.assertEqual(_stores(ctx["home"], digest=digest), before)
        status = _cli("status", "--workstream", WS)
        self.assertEqual((status["rc"], status["paused"]), (0, None), status)
        self.assertIn(store, status["pause_error"])
        self.assertEqual(_stores(ctx["home"], digest=digest), before)

    def test_an_empty_board_is_never_initialized(self):
        with _workstream() as ctx:
            (ctx["home"] / "kanban.db").write_bytes(b"")
            self._assert_refused_everywhere(ctx, "board kanban.db is uninitialized", digest=True, cold=True)

    def test_a_missing_board_is_refused_naming_the_workstream_and_never_created(self):
        with _workstream() as ctx:
            (ctx["home"] / "kanban.db").unlink()
            self._assert_refused_everywhere(ctx, "board kanban.db is missing")

    def test_a_read_only_board_is_refused_and_keeps_its_permissions(self):
        with _workstream() as ctx, _read_only(ctx["home"] / "kanban.db"):
            self._assert_refused_everywhere(ctx, "board kanban.db is unreadable")

    def test_a_write_locked_board_is_refused(self):
        with _workstream() as ctx, _locked(ctx["home"] / "kanban.db"):
            self._assert_refused_everywhere(ctx, "board kanban.db is unreadable (database is locked)")

    def test_a_read_only_trail_is_refused_and_status_never_reports_not_paused(self):
        from factonio import trail

        with _workstream() as ctx, _read_only(trail.trail_db_path()):
            self._assert_refused_everywhere(ctx, "Decision Trail trail.db is unreadable")

    def test_a_write_locked_trail_is_refused(self):
        from factonio import trail

        with _workstream() as ctx, _locked(trail.trail_db_path()):
            self._assert_refused_everywhere(ctx, "Decision Trail trail.db is unreadable")

    def test_an_incomplete_trail_schema_is_refused_and_never_repaired(self):
        from factonio import trail

        for damage in ("DROP TABLE schema_meta", "ALTER TABLE decisions DROP COLUMN evidence_json"):
            with self.subTest(damage=damage), _workstream() as ctx:
                with contextlib.closing(sqlite3.connect(trail.trail_db_path())) as conn:
                    conn.execute(damage)
                    conn.commit()
                self._assert_refused_everywhere(ctx, "Decision Trail trail.db is incomplete")

    def test_an_unopenable_spawn_lock_is_state_unknown_naming_the_workstream(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores file permissions")
        with _workstream() as ctx:
            lock = ctx["home"] / "kanban.db.factonio-spawn.lock"
            lock.touch()
            lock.chmod(0)
            try:
                for res in (_tool("spawn_build", repo=ctx["slug"], workstream=WS, title="t", body="b"),
                            _cli("pause", WS)):
                    self.assertEqual((res["ok"], res.get("blocked_by"), res.get("workstream")),
                                     (False, "state_unknown", WS), res)
                    self.assertIn("spawn lock", res["error"])
            finally:
                lock.chmod(0o600)


class TestOnlyStartCreatesTheTrail(unittest.TestCase):
    """Review findings 7 and 8: Trail writers append only to an existing `trail.db`; Workstream start creates it on a
    fresh install only, after establishing eligibility, and a start that records no entry leaves no store behind."""

    @contextlib.contextmanager
    def _fresh_install(self) -> Iterator[dict[str, Any]]:
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            repo, entry = _register_repo(home)
            with connect_closing():
                pass
            self.assertFalse(trail.trail_db_path().exists())
            yield {"home": home, "slug": entry["slug"], "trail": trail.trail_db_path()}

    def test_a_fresh_start_that_records_no_entry_leaves_no_trail_behind(self):
        from hermes_cli import kanban_db as kb

        from tests.test_workstream_pause_state import _commit_denied

        faults = {"trail_commit": _commit_denied(),
                  "board_insert": mock.patch.object(kb, "create_task",
                                                    side_effect=sqlite3.OperationalError("disk I/O error"))}
        for name, fault in faults.items():
            with self.subTest(fault=name), self._fresh_install() as ctx:
                with fault:
                    res = _cli("start", ctx["slug"], "First request", "--mode", "quick")
                self.assertEqual((res["rc"], res["ok"], res.get("blocked_by"), res.get("workstream")),
                                 (1, False, "state_unknown", "local-svc-first-request"), res)
                self.assertEqual(sorted(p.name for p in ctx["trail"].parent.glob("*trail.db*")), [])
                self.assertEqual(_count(ctx["home"] / "kanban.db", "tasks"), 0)
                res = _cli("start", ctx["slug"], "First request", "--mode", "quick")  # still a fresh install
                self.assertEqual((res["rc"], res["ok"]), (0, True), res)
                self.assertEqual([r["card_id"] for r in _rows("start_workstream", res["workstream"])],
                                 [res["task_id"]])

    def test_a_missing_trail_beside_a_card_of_the_same_workstream_is_lost_state(self):
        with self._fresh_install() as ctx:
            with _board() as conn:
                _card(conn, "[define] not ours", ws="local-svc-first-request", assignee="someone")
            res = _cli("start", ctx["slug"], "First request", "--mode", "quick")
            self.assertEqual((res["rc"], res.get("blocked_by")), (1, "state_unknown"), res)
            self.assertFalse(ctx["trail"].exists())

    def test_no_other_writer_recreates_a_missing_trail(self):
        from factonio import trail

        with _workstream() as ctx:
            path = trail.trail_db_path()
            for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
                with contextlib.suppress(FileNotFoundError):
                    path.with_name(name).unlink()
            note = _tool("log_decision", workstream=WS, decision="note", why="a note")
            self.assertEqual((note["ok"], note.get("blocked_by")), (False, "state_unknown"), note)
            for res in (_tool("mark_done", workstream=WS),
                        _tool("spawn_design", repo=ctx["slug"], workstream=WS, provider="off")):
                self.assertFalse(res["ok"], res)
            with self.assertRaises(sqlite3.OperationalError):
                trail.log_decision("note", workstream=OTHER, why="an incidental writer")
            self.assertFalse(path.exists())

    def test_a_repository_level_owner_write_creates_a_missing_trail_and_workstreams_stay_unknown(self):
        """Owner decision d_7dfac9ffd32a: a write no Workstream scopes (the specialist policy, a Workstream-less note
        or metric snapshot) keeps creating a missing `trail.db`; the Workstream whose history it lost stays
        ``state_unknown``."""
        from factonio import trail
        from tests.test_trail import _no_worker_env

        with _workstream() as ctx, _no_worker_env():
            path = trail.trail_db_path()
            writes = {"note": lambda: trail.log_decision("note", why="a Repository-level note")["workstream"] == "",
                      "snapshot": lambda: trail.record_metric_snapshot({}, source="manual")["workstream"] == "",
                      "specialists": lambda: _cli("specialists", "set", ctx["slug"], "sdk", "--name", "SDK", "--role",
                                                  "required", "--brief", "Flag removed methods.", "--confirm")}
            for name, write in writes.items():
                for part in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
                    with contextlib.suppress(FileNotFoundError):
                        path.with_name(part).unlink()
                res = write()
                self.assertTrue(res and path.exists(), (name, res))
            assert isinstance(res, dict)
            self.assertEqual((res["rc"], res["ok"], res["changed"]), (0, True, True), res)
            self.assertEqual([r["repo_slug"] for r in trail.query_decisions(limit=500)
                              if r["decision"] == "update_specialist_policy"], [ctx["slug"]])
            paused = _cli("pause", WS)
            self.assertEqual((paused["rc"], paused.get("blocked_by")), (1, "state_unknown"), paused)
            self.assertIn("has Cards but no Decision Trail entries", paused["error"])
            self.assertEqual(_rows("pause_workstream", WS), [])


class TestWorkstreamHistory(unittest.TestCase):
    """Review findings 7 and 9: a Workstream with Cards on the board, archived ones included, but no Trail entry has
    lost history (``state_unknown``), and no note can make that unknown state read as known."""

    @contextlib.contextmanager
    def _lost_history(self, *, archived: bool) -> Iterator[dict[str, Any]]:
        from hermes_cli import kanban_db as kb

        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            _, entry = _register_repo(home)
            trail.log_decision("start_workstream", workstream=OTHER, phase="define", result="spawned")
            with _board() as conn:
                card = _card(conn, "[define] old")
                if archived:
                    kb.archive_task(conn, card)
            yield {"home": home, "slug": entry["slug"]}

    def test_archived_cards_are_history(self):
        with self._lost_history(archived=True) as ctx:
            before = _stores(ctx["home"])
            for res in (_tool("spawn_build", repo=ctx["slug"], workstream=WS, title="t", body="b"), _cli("pause", WS)):
                self.assertEqual((res["ok"], res.get("blocked_by"), res.get("workstream")),
                                 (False, "state_unknown", WS), res)
                self.assertIn("has Cards but no Decision Trail entries", res["error"])
            self.assertEqual(_stores(ctx["home"]), before)
            self.assertIsNone(_cli("status", "--workstream", WS)["paused"])

    def test_a_note_never_stands_in_for_lost_history(self):
        with self._lost_history(archived=False) as ctx:
            note = _tool("log_decision", workstream=WS, decision="note", why="first words")
            self.assertEqual((note["ok"], note.get("blocked_by"), note.get("workstream")),
                             (False, "state_unknown", WS), note)
            self.assertEqual(_rows("note"), [])
            build = _tool("spawn_build", repo=ctx["slug"], workstream=WS, title="t", body="b")
            self.assertEqual((build["ok"], build.get("blocked_by")), (False, "state_unknown"), build)
            other: Optional[dict[str, Any]] = _tool("log_decision", workstream=OTHER, decision="note", why="known")
            assert other is not None
            self.assertTrue(other["ok"], other)


if __name__ == "__main__":
    unittest.main()
