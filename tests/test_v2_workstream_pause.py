"""Workstream pause and resume over the dashboard API (#476): the owner's `POST /workstreams/{workstream}/pause`
and `/resume` routes (status mapping, idempotent repeats, actor human), their `/status` capabilities, and ``paused`` /
``pause`` in the `GET /v2/workstreams` list and `GET /v2/workstreams/{workstream}` detail, with ``Paused`` as the
sole status label. Every test drives the real board, Decision Trail and orchestrator owner actions in an isolated Hermes
home (`tests/test_workstream_pause.py` helpers); `tests/test_v2_workstreams.py` holds the read model's other routes."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.projections import memo  # noqa: E402
from factonio.projections import workstream_pause as wp  # noqa: E402
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub  # noqa: E402
from tests.test_workstream_pause import WS, _board, _create, _open_holds, _rows, _status  # noqa: E402
from tests.test_workstream_pause_state import _failing, _paused_finished_feature  # noqa: E402

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

API = "/api/plugins/factonio"
PAUSE_KEYS = {"ok", "workstream", "paused", "already_paused", "decision_id", "running", "held", "pending_decisions",
              "forge_operations"}
RESUME_KEYS = {"ok", "workstream", "paused", "already_resumed", "resume_incomplete", "decision_id", "released",
               "invalidated", "started", "unblocked", "incomplete", "pending_decisions", "next_steps", "warnings"}
SUMMARY_KEYS = {"decision_id", "paused_at_ms", "actor", "why", "running", "held", "pending_decisions",
                "forge_operations", "review_href"}


def _client() -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api

    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    return TestClient(app)


@contextlib.contextmanager
def _home() -> Iterator[Path]:
    memo.clear()
    with isolated_hermes_home(stores=True) as home:
        yield home
    memo.clear()


@contextlib.contextmanager
def _queued() -> Iterator[tuple[Path, Any, str]]:
    """A Workstream with one ready Build Card (its start entry recorded)."""
    with _home() as home:
        with _board() as conn:
            card = _create(conn, "[build] queued")
        yield home, _client(), card


def _listed(client: Any, workstream: str = WS) -> dict[str, Any]:
    res = client.get(f"{API}/v2/workstreams")
    assert res.status_code == 200, res.text
    return next(w for w in res.json()["workstreams"] if w["workstream"] == workstream)


def _detail(client: Any, workstream: str = WS) -> dict[str, Any]:
    res = client.get(f"{API}/v2/workstreams/{workstream}")
    assert res.status_code == 200, res.text
    return res.json()


def _post(client: Any, action: str, body: Any = None, workstream: str = WS) -> Any:
    return client.post(f"{API}/workstreams/{workstream}/{action}", json={"confirmed": True} if body is None else body)


class TestPauseRoutes(unittest.TestCase):
    def test_capabilities_name_both_routes(self):
        with _queued() as (_, client, _card):
            caps = client.get(f"{API}/status").json()["capabilities"]
            self.assertTrue({"workstream_pause", "workstream_resume"} <= set(caps), caps)

    def test_pause_holds_the_queued_card_records_actor_human_and_a_repeat_is_idempotent(self):
        with _queued() as (_, client, card):
            first = _post(client, "pause", {"confirmed": True, "why": "Waiting on legal"})
            self.assertEqual(first.status_code, 200, first.text)
            body = first.json()
            self.assertEqual(set(body), PAUSE_KEYS)
            self.assertEqual((body["ok"], body["paused"], body["already_paused"], body["held"], body["running"]),
                             (True, True, False, [card], []))
            [row] = _rows("pause_workstream")
            self.assertEqual((row["id"], row["actor"]), (body["decision_id"], "human"))
            self.assertIn("Waiting on legal", row["why"])
            again = _post(client, "pause")
            self.assertEqual((again.status_code, again.json()["already_paused"], again.json()["decision_id"]),
                             (200, True, body["decision_id"]))
            self.assertEqual((len(_rows("pause_workstream")), _status(card)), (1, "todo"))

    def test_resume_releases_the_hold_and_a_repeat_is_already_resumed(self):
        with _queued() as (_, client, card):
            paused = _post(client, "pause").json()
            res = _post(client, "resume")
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertEqual(set(body), RESUME_KEYS)
            self.assertEqual((body["ok"], body["paused"], body["already_resumed"], body["resume_incomplete"],
                              body["released"], body["incomplete"], body["warnings"]),
                             (True, False, False, False, [card], [], []))
            [row] = _rows("resume_workstream")
            self.assertEqual((body["decision_id"], row["actor"], row["evidence"]["pause_decision_id"]),
                             (row["id"], "human", paused["decision_id"]))
            self.assertEqual((_status(card), _open_holds()), ("ready", []))
            again = _post(client, "resume")
            self.assertEqual((again.status_code, again.json()["already_resumed"], again.json()["decision_id"]),
                             (200, True, row["id"]))
            self.assertEqual(len(_rows("resume_workstream")), 1)

    def test_bad_bodies_are_422_and_change_nothing(self):
        bodies = [None, [], {}, {"confirmed": False}, {"confirmed": "true"}, {"confirmed": True, "actor": "x"},
                  {"confirmed": True, "why": "a\x00b"}, {"confirmed": True, "why": 7}, {"confirmed": True, "why": " "},
                  {"confirmed": True, "why": "x" * 4001}]
        with _queued() as (_, client, card):
            for action in ("pause", "resume"):
                for body in bodies:
                    with self.subTest(action=action, body=body):
                        res = client.post(f"{API}/workstreams/{WS}/{action}", json=body)
                        self.assertEqual(res.status_code, 422, res.text)
                res = client.post(f"{API}/workstreams/Bad Name/{action}", json={"confirmed": True})
                self.assertEqual(res.status_code, 422, res.text)
            self.assertEqual((_rows("pause_workstream"), _open_holds(), _status(card)), ([], [], "ready"))

    def test_a_worker_context_is_403_and_changes_nothing(self):
        with _queued() as (_, client, card):
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                for action in ("pause", "resume"):
                    res = _post(client, action)
                    self.assertEqual(res.status_code, 403, res.text)
            self.assertEqual((_rows("pause_workstream"), _open_holds(), _status(card)), ([], [], "ready"))

    def test_an_unknown_workstream_is_404(self):
        with _queued() as (_, client, _card):
            for action in ("pause", "resume"):
                res = _post(client, action, workstream="ws-none")
                self.assertEqual((res.status_code, res.json()["detail"]["code"]), (404, "not_found"), res.text)
            self.assertEqual(_rows("pause_workstream", "ws-none"), [])

    def test_unknown_state_is_409_state_unknown_and_creates_no_store(self):
        from factonio import trail

        with _queued() as (_, client, card):
            path = Path(trail.trail_db_path())
            path.unlink()
            for action in ("pause", "resume"):
                res = _post(client, action)
                detail = res.json()["detail"]
                self.assertEqual((res.status_code, detail["blocked_by"], detail["ok"]), (409, "state_unknown", False))
                self.assertTrue(detail["message"].startswith("state_unknown"), detail)
            self.assertFalse(path.exists())
            self.assertEqual((_open_holds(), _status(card)), ([], "ready"))

    def test_another_board_is_409_other_board_naming_both_by_name_never_by_path(self):
        from hermes_cli.kanban_db_boards import create_board

        from factonio.foundation.store_kanban import resolve_kanban_db_path

        from factonio import trail

        with _queued() as (home, client, card):
            here = os.path.realpath(resolve_kanban_db_path(None))
            trail.log_decision("start_workstream", workstream=WS, why="seed", evidence={"board": here})
            create_board("other")
            other = {"HERMES_KANBAN_BOARD": "other", "HERMES_KANBAN_DB": str(resolve_kanban_db_path("other"))}
            with mock.patch.dict(os.environ, other):
                refused = [_post(client, "pause")]
            self.assertEqual((_rows("pause_workstream"), _status(card)), ([], "ready"))
            paused = _post(client, "pause").json()["decision_id"]
            with mock.patch.dict(os.environ, other):
                refused.append(_post(client, "resume"))
            for res, verb in zip(refused, ("pause", "resume"), strict=True):
                detail = res.json()["detail"]
                self.assertEqual((res.status_code, detail["blocked_by"]), (409, "other_board"), res.text)
                self.assertEqual(detail["message"], f"Workstream {WS!r} lives on board 'default', which its start or "
                                 f"pause entry recorded: the {verb} on board 'other' is refused; run it on board "
                                 "'default'.")
                _assert_no_home_path(self, home, res.text)
            self.assertEqual((_rows("resume_workstream"), _detail(client)["pause"]["decision_id"]), ([], paused))

    def test_no_refusal_carries_a_hermes_home_path(self):
        from dashboard import control_actions

        from factonio.foundation.store_kanban import CardStateUnknown

        with _queued() as (home, client, _card):
            real = os.path.realpath(home)
            raised = CardStateUnknown(f"the board kanban.db is unreadable (cannot open {real}/kanban.db)", WS)
            incomplete = {"ok": False, "workstream": WS, "paused": True, "already_resumed": False,
                          "resume_incomplete": True, "decision_id": "d_000000000001", "pending_decisions": None,
                          "error": f"Resume incomplete: {home}/x failed", "incomplete": [f"build at {real}/wt failed"],
                          "warnings": [{"read": f"the board {home}/kanban.db", "error": "locked"}]}
            for action, name, effect in (("pause", "pause_workstream", {"side_effect": raised}),
                                         ("resume", "resume_workstream", {"side_effect": raised}),
                                         ("resume", "resume_workstream", {"return_value": incomplete})):
                with self.subTest(action=action, effect=effect), \
                        mock.patch.object(control_actions._orchestrator, name, **effect):
                    res = _post(client, action)
                self.assertEqual(res.status_code, 409, res.text)
                self.assertIn("[path]", res.json()["detail"]["message"])
                _assert_no_home_path(self, home, res.text)

    def test_an_incomplete_resume_is_409_with_the_full_result_and_stays_paused(self):
        with _paused_finished_feature() as ctx:
            memo.clear()
            client = _client()
            with _failing("factonio:verify-behavior", OSError("disk full on the Behavior Check")):
                res = _post(client, "resume")
            detail = res.json()["detail"]
            self.assertEqual((res.status_code, detail["blocked_by"], detail["code"]), (409, "resume_incomplete", "conflict"))
            self.assertTrue(RESUME_KEYS <= set(detail), detail)
            self.assertEqual((detail["ok"], detail["paused"], detail["resume_incomplete"], detail["decision_id"]),
                             (False, True, True, ctx["decision"]))
            self.assertTrue(any("disk full" in item for item in detail["incomplete"]), detail)
            self.assertEqual(detail["message"], detail["error"])
            # The `resuming` row with its hold still open reads paused, and Resume stays offered.
            self.assertEqual((len(_rows("resume_workstream")), len(_open_holds())), (1, 1))
            self.assertEqual((_listed(client)["paused"], _detail(client)["paused"]), (True, True))
            done = _post(client, "resume")
            self.assertEqual((done.status_code, done.json()["ok"], done.json()["paused"]), (200, True, False), done.text)
            self.assertEqual((_listed(client)["paused"], _detail(client)["pause"]), (False, None))


class TestPausedReadModels(unittest.TestCase):
    def test_list_and_detail_serve_paused_and_the_pause_summary_then_resume_restores_the_status(self):
        with _queued() as (_, client, card):
            before = _listed(client)
            self.assertEqual((before["paused"], _detail(client)["pause"]), (False, None))
            decision = _post(client, "pause", {"confirmed": True, "why": "Hold for review"}).json()["decision_id"]
            listed, detail = _listed(client), _detail(client)
            for view in (listed, detail):
                self.assertEqual((view["paused"], view["status_label"], view["tone"], view["status_reason"]),
                                 (True, "Paused", "muted", None))
                self.assertEqual((view["status"], view["needs_you_count"]), (before["status"], before["needs_you_count"]))
            pause = detail["pause"]
            self.assertEqual(set(pause), SUMMARY_KEYS)
            self.assertEqual((pause["decision_id"], pause["actor"], pause["held"], pause["running"],
                              pause["forge_operations"], pause["pending_decisions"], pause["review_href"]),
                             (decision, "human", [card], [], [], 0, f"/factonio?tab=ledger&workstream={WS}"))
            self.assertIn("Hold for review", pause["why"])
            self.assertIsInstance(pause["paused_at_ms"], int)
            self.assertNotIn("pause", listed)
            filtered = client.get(f"{API}/v2/workstreams", params={"status": before["status"]}).json()
            self.assertIn(WS, [w["workstream"] for w in filtered["workstreams"]])
            _post(client, "resume")
            after_list, after_detail = _listed(client), _detail(client)
            self.assertEqual((after_list["paused"], after_list["status_label"], after_detail["pause"]),
                             (False, before["status_label"], None))

    def test_review_href_is_the_desktop_ledger_route_encoded(self):
        from factonio.verification.pause import review_href
        self.assertEqual(review_href("a b&c/d"), "/factonio?tab=ledger&workstream=a+b%26c%2Fd")

    def test_unknown_state_is_null_and_never_fails_the_list(self):
        from hermes_cli import kanban_db as kb

        with _queued() as (_, client, _card):
            with _board() as conn:  # Cards but no Decision Trail entries: unknown, as every surface reads it
                kb.create_task(conn, title="[build] orphan", assignee="factonio", tenant="ws-orphan",
                               skills=["factonio:build"])
            self.assertEqual((_listed(client, "ws-orphan")["paused"], _listed(client)["paused"]), (None, False))
            orphan = _detail(client, "ws-orphan")
            self.assertEqual((orphan["paused"], orphan["pause"], orphan["status_label"] == "Paused"),
                             (None, None, False))
            with _board() as conn:  # an open hold Card with no pause behind it: unknown too
                kb.create_task(conn, title=f"[pause] {WS}", tenant=WS, created_by="factonio",
                               initial_status="blocked", idempotency_key="factonio-pause:d_000000000000")
            memo.clear()
            self.assertEqual(_listed(client)["paused"], None)

    def test_a_broken_trail_query_reads_every_listed_workstream_as_unknown(self):
        from factonio.orchestrator import pause

        with _queued() as (_, client, _card):
            with mock.patch.object(pause, "histories_on", side_effect=sqlite3.OperationalError("database is locked")):
                self.assertIsNone(_listed(client)["paused"])

    def test_reads_of_a_paused_workstream_change_no_store(self):
        from factonio import trail

        with _queued() as (home, client, _card):
            _post(client, "pause")
            memo.clear()
            files = sorted(str(p.relative_to(home)) for p in home.rglob("*") if "projections" not in str(p))
            rows = len(trail.query_decisions(limit=500))
            with _board() as conn:
                board = conn.execute("SELECT id, status FROM tasks ORDER BY id").fetchall()
            for _ in range(2):
                _listed(client), _detail(client)
            self.assertEqual(len(trail.query_decisions(limit=500)), rows)
            with _board() as conn:
                self.assertEqual(conn.execute("SELECT id, status FROM tasks ORDER BY id").fetchall(), board)
            # The pause snapshot (the paused detail's summary) reads `trail.db` without `immutable=1`, so SQLite may
            # leave its own -wal / -shm beside an existing store; no other file appears and no store changes.
            now = sorted(str(p.relative_to(home)) for p in home.rglob("*") if "projections" not in str(p))
            self.assertEqual([f for f in now if not f.endswith(("-wal", "-shm"))], files)
            self.assertTrue(all(f[:-4] in files for f in now if f not in files), now)


@contextlib.contextmanager
def _counted() -> Iterator[dict[str, int]]:
    """Every SQLite connection opened in the block, by store file name."""
    real, counts = sqlite3.connect, {"kanban.db": 0, "trail.db": 0}

    def connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        name = str(database).split("?")[0].rsplit("/", 1)[-1]
        if name in counts:
            counts[name] += 1
        return real(database, *args, **kwargs)

    with mock.patch("sqlite3.connect", side_effect=connect):
        yield counts


class TestPausedListReadsInOneBatch(unittest.TestCase):
    """The list's pause flag comes from one batched read per page (store checks once, one hold Card query, one Trail
    query), never one read per paused Workstream; the detail alone builds the pause summary."""

    def _warm_reads(self, paused: int, limit: int) -> tuple[dict[str, int], dict[str, Any]]:
        from factonio import orchestrator

        with _home():
            names = [f"ws-batch-{i}" for i in range(paused)]
            for name in names:
                with _board() as conn:
                    _create(conn, "[build] queued", ws=name)
                self.assertTrue(orchestrator.pause_workstream(name)["ok"])
            client = _client()
            client.get(f"{API}/v2/workstreams", params={"limit": limit})  # warm: the read model's views memoized
            with _counted() as counts:
                res = client.get(f"{API}/v2/workstreams", params={"limit": limit})
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            nxt = client.get(f"{API}/v2/workstreams", params={"limit": limit, "before": body["next_cursor"]}).json()
            self.assertEqual([w["paused"] for w in body["workstreams"] + nxt["workstreams"]], [True] * 2 * limit)
            return dict(counts), body

    def test_connections_do_not_grow_with_paused_workstreams_and_the_page_is_honoured(self):
        few, few_body = self._warm_reads(2, 1)
        many, many_body = self._warm_reads(8, 1)
        self.assertEqual(many, few)
        self.assertLessEqual(many["trail.db"], 3, many)  # the store check and one page read, never one per Workstream
        for body, total in ((few_body, 2), (many_body, 8)):
            self.assertEqual((len(body["workstreams"]), body["has_more"], body["total_count"]), (1, True, total))
            self.assertEqual((body["workstreams"][0]["status_label"], body["workstreams"][0]["paused"]), ("Paused", True))

    def test_a_pause_recorded_on_another_board_reads_like_owner_status_there(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_boards import create_board

        from factonio import orchestrator
        from factonio.foundation.store_kanban import resolve_kanban_db_path

        with _queued() as (_, client, _card):
            _post(client, "pause")
            default = Path(resolve_kanban_db_path(None))
            create_board("other")
            other = {"HERMES_KANBAN_BOARD": "other", "HERMES_KANBAN_DB": str(resolve_kanban_db_path("other"))}
            with mock.patch.dict(os.environ, other):
                with _board("other") as conn:  # a Card on a board the pause did not record
                    kb.create_task(conn, title="[build] stray", assignee="factonio", tenant=WS, skills=["factonio:build"])
                memo.clear()
                self.assertEqual((_listed(client)["paused"], _detail(client)["paused"]), (True, True))
                self.assertTrue(orchestrator.workstream_status(workstream=WS)["paused"])
                default.rename(default.with_name("kanban.db.away"))  # the pause's board unreadable: unknown everywhere
                try:
                    self.assertEqual((_listed(client)["paused"], _detail(client)["paused"]), (None, None))
                    self.assertIsNone(orchestrator.workstream_status(workstream=WS)["paused"])
                finally:
                    default.with_name("kanban.db.away").rename(default)


class TestPauseResponsesRedactHostPaths(unittest.TestCase):
    def test_a_running_card_titled_with_the_hermes_home_leaves_neither_the_pause_response_nor_the_detail(self):
        from hermes_cli import kanban_db as kb

        with _home() as home:
            secret = f"{os.path.realpath(home)}/private-project"
            with _board() as conn:
                card = _create(conn, f"[build] {secret}\x1b[31m")
                self.assertTrue(kb.claim_task(conn, card))
            client = _client()
            res = _post(client, "pause", {"confirmed": True, "why": f"see {home}/notes"})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual([c["card_id"] for c in res.json()["running"]], [card])
            detail = client.get(f"{API}/v2/workstreams/{WS}")
            self.assertEqual((detail.status_code, detail.json()["pause"]["running"][0]["card_id"]), (200, card))
            for text, view in ((res.text, res.json()["running"][0]), (detail.text, detail.json()["pause"]["running"][0])):
                _assert_no_home_path(self, home, text)
                self.assertIn("[path]", view["title"])
                self.assertNotIn("\x1b", view["title"])
            self.assertNotIn(str(home), detail.json()["pause"]["why"])
            self.assertEqual(_post(client, "pause").json()["already_paused"], True)
            resumed = _post(client, "resume", {"confirmed": True, "why": f"done in {home}"})
            self.assertEqual(resumed.status_code, 200, resumed.text)
            _assert_no_home_path(self, home, resumed.text)


TRAIL_FAULTS = ("read-only", "unreadable", "corrupt", "missing", "uninitialized", "empty", "locked")
BOARD_FAULTS = ("read-only", "locked")  # a board the list cannot read has no Workstream to serve


@contextlib.contextmanager
def _fault(path: Path, fault: str) -> Iterator[None]:
    """``fault`` applied to the SQLite store at ``path`` for the block (a lock released, permissions restored); store
    busy waits are cut to 100 ms so a held lock reads as unreadable at once."""
    from factonio import trail

    lock, waits = None, contextlib.ExitStack()
    waits.enter_context(mock.patch.dict(os.environ, {"HERMES_KANBAN_BUSY_TIMEOUT_MS": "100"}))
    waits.enter_context(mock.patch.multiple(trail, _BUSY_TIMEOUT_MS=100, _RETRY_ATTEMPTS=1, _DURABLE_DEADLINE_S=0.5))
    if fault in ("missing", "uninitialized"):
        path.unlink()
        if fault == "uninitialized":
            sqlite3.connect(path).close()
    elif fault in ("corrupt", "empty"):
        path.write_bytes(b"not a SQLite store" * 64 if fault == "corrupt" else b"")
    elif fault == "locked":
        lock = sqlite3.connect(path, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
    else:
        path.chmod(0o444 if fault == "read-only" else 0)
    try:
        with waits:
            yield
    finally:
        if lock is not None:
            lock.rollback()
            lock.close()
        if path.exists():
            path.chmod(0o600)


def _assert_no_home_path(case: unittest.TestCase, home: Path, text: str) -> None:
    for root in {str(home), os.path.realpath(home)}:
        case.assertNotIn(root, text)


class TestPauseStoreFaults(unittest.TestCase):
    """Any fault of the Decision Trail, or of a board the list still reads, serves ``paused: null`` with ``200`` on
    the list and the detail, as owner status reports it, whether or not the Workstream was paused and however warm
    the read model's memo is."""

    def test_every_store_fault_reads_null_on_the_list_the_detail_and_status(self):
        from factonio import orchestrator, trail
        from factonio.foundation.store_kanban import resolve_kanban_db_path

        root = hasattr(os, "geteuid") and os.geteuid() == 0  # root ignores permission bits
        cases = [(s, f) for s, faults in (("trail", TRAIL_FAULTS), ("board", BOARD_FAULTS)) for f in faults
                 if not (root and f in ("read-only", "unreadable"))]
        for (store, fault), paused in ((case, p) for case in cases for p in (False, True)):
            with self.subTest(store=store, fault=fault, paused=paused), _queued() as (home, client, _card):
                if paused:
                    _post(client, "pause")
                self.assertEqual((_listed(client)["paused"], _detail(client)["paused"]), (paused, paused))
                path = Path(trail.trail_db_path() if store == "trail" else resolve_kanban_db_path(None))
                with _fault(path, fault):
                    for _ in range(2):  # warm or cold, every read is the owner status read
                        listed, detail = _listed(client), _detail(client)
                        self.assertEqual((listed["paused"], detail["paused"], detail["pause"]), (None, None, None))
                        self.assertNotIn("Paused", (listed["status_label"], detail["status_label"]))
                    self.assertIsNone(orchestrator.workstream_status(workstream=WS)["paused"])
                    _assert_no_home_path(self, home, client.get(f"{API}/v2/workstreams").text)


class TestPausePureCore(unittest.TestCase):
    def test_with_pause_replaces_the_label_only_while_paused(self):
        view = {"status": "needs_you", "status_label": "Needs you", "tone": "warn", "status_reason": None}
        self.assertEqual(wp.with_pause(view, True, {"decision_id": "d_1"}),
                         {"status": "needs_you", "status_label": "Paused", "tone": "muted", "status_reason": None,
                          "paused": True, "pause": {"decision_id": "d_1"}})
        for paused in (False, None):
            self.assertEqual(wp.with_pause(view, paused, {"decision_id": "d_1"}), {**view, "paused": paused, "pause": None})
        self.assertNotIn("pause", wp.with_pause(view, True))

    def test_refusal_status(self):
        cases = [({"ok": True}, (200, None)), ({"ok": False, "not_found": True}, (404, None)),
                 ({"ok": False, "blocked_by": "state_unknown"}, (409, "state_unknown")),
                 ({"ok": False, "blocked_by": "other_board"}, (409, "other_board")),
                 ({"ok": False, "paused": True, "resume_incomplete": True, "blocked_by": "state_unknown"},
                  (409, "resume_incomplete")),
                 ({"ok": False, "paused": None, "resume_incomplete": True, "blocked_by": "state_unknown"},
                  (409, "state_unknown")),
                 ({"ok": False, "error": "holding failed"}, (409, None))]
        for res, expected in cases:
            with self.subTest(res=res):
                self.assertEqual(wp.refusal_status(res), expected)

    def test_resume_result_keeps_the_contract_keys_and_renders_warnings(self):
        res = {"ok": True, "workstream": WS, "paused": False, "already_resumed": False, "resume_incomplete": False,
               "decision_id": "d_2", "resume_decision_id": "d_2", "released": ["t_1"], "unblocked": None,
               "invalidated": [{"card_id": "t_v", "reason": "Out of date", "phase": "verify-code"}],
               "started": [{"card_id": "t_s", "phase": "verify-code", "unit": "u"}], "incomplete": [],
               "pending_decisions": None, "next_steps": ["Approve it."],
               "warnings": [{"read": "the board kanban.db after the release", "error": "locked"}]}
        out = wp.resume_result(res)
        self.assertEqual(set(out), RESUME_KEYS)
        self.assertEqual((out["unblocked"], out["invalidated"], out["started"], out["pending_decisions"]),
                         ([], [{"card_id": "t_v", "reason": "Out of date"}], [{"card_id": "t_s", "phase": "verify-code"}],
                          None))
        self.assertEqual(out["warnings"], ["The board kanban.db after the release failed after the release: locked"])
        self.assertEqual(set(wp.pause_result({**dict.fromkeys(PAUSE_KEYS), "board": "/host/kanban.db"})), PAUSE_KEYS)


if __name__ == "__main__":
    unittest.main()
