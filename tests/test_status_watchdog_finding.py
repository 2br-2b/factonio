"""`watchdog_finding` on status Cards: the tick's deterministic rules, read-only, without a model or `summaries.db`."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests.test_watchdog_liveness import _add_task, _bind_guard_llm
from tests.test_watchdog_metrics_api import _FakeCtx, _kanban_conn

WS = "acme-api-i9"
WATCHDOG_MODEL = "auxiliary:\n  factonio_watchdog:\n    provider: openrouter\n    model: cheap-1\n"


def _seed(home: Path, now: float) -> Path:
    """``t_stale``: heartbeat 50m old (``stale_running``); ``t_fresh``: just started (no finding)."""
    db = home / "kanban.db"
    _add_task(db, "t_stale", now=now, started_ago=3600, heartbeat_ago=3000, workstream=WS)
    _add_task(db, "t_fresh", now=now, started_ago=5, heartbeat_ago=1, workstream=WS)
    return db


def _status_cards() -> dict[str, dict[str, Any]]:
    from factonio.orchestrator import workstream_status

    return {c["id"]: c for c in workstream_status(workstream=WS)["cards"]}


def _snapshot(home: Path) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*"))
            if p.is_file() and not p.name.endswith("-shm")}


def _tick(ctx: _FakeCtx, db: Path, home: Path, now: float) -> dict[str, Any]:
    from factonio.runtime.watchdog import run_watchdog_tick

    return run_watchdog_tick(ctx, now=now, db_path_override=db, pid_alive_fn=lambda p: True, runs_root=home / "none")


class TestStatusWatchdogFinding(unittest.TestCase):
    def setUp(self) -> None:
        self.llm = _bind_guard_llm(self)

    def test_finding_shape_without_summaries_db_slot_or_tick(self):
        with isolated_hermes_home() as home:
            _seed(home, time.time())
            cards = _status_cards()
            self.assertFalse((home / "plugin-data" / "factonio" / "summaries.db").exists())
        finding = cards["t_stale"]["watchdog_finding"]
        self.assertEqual(set(finding), {"kind", "reason", "run_id", "key"})
        self.assertEqual(finding["kind"], "stale_running")
        self.assertIn("no heartbeat", finding["reason"])
        self.assertIsInstance(finding["run_id"], int)
        self.assertRegex(finding["key"], rf"^[0-9a-f]{{16}}:stale_running:{finding['run_id']}$")
        self.assertIsNone(cards["t_fresh"]["watchdog_finding"])
        self.assertIsNone(cards["t_stale"]["watchdog_alert"], "the summary-backed field stays unchanged")

    def test_status_calls_no_model_even_with_a_configured_watchdog_model(self):
        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text(WATCHDOG_MODEL, encoding="utf-8")
            _seed(home, time.time())
            self.assertEqual(_status_cards()["t_stale"]["watchdog_finding"]["kind"], "stale_running")
        self.llm.complete.assert_not_called()

    def test_status_read_is_byte_identical_and_creates_no_summary_rows(self):
        from factonio import trail
        from factonio.foundation.store_kanban import open_kanban_ro

        with isolated_hermes_home() as home:
            db = _seed(home, time.time())
            conn = open_kanban_ro(db)  # a live board's WAL sidecars already exist; SQLite creates them on first open
            assert conn is not None
            conn.execute("SELECT 1 FROM tasks").fetchall()
            conn.close()
            trail.query_decisions(limit=1)  # so do the installed Decision Trail's
            before = _snapshot(home)
            _status_cards()
            self.assertEqual(_snapshot(home), before)

    def test_key_is_the_tick_alert_identity_and_follows_the_run(self):
        from factonio.runtime.watchdog import _alert_dedup_key

        with isolated_hermes_home() as home:
            now = time.time()
            db = _seed(home, now)
            first = _status_cards()["t_stale"]["watchdog_finding"]
            alert = next(a for a in _tick(_FakeCtx(), db, home, now)["alerts"] if a["task_id"] == "t_stale")
            self.assertEqual((first["key"], first["run_id"]), (_alert_dedup_key(alert), alert["run_id"]))
            with _kanban_conn(db) as conn:
                conn.execute("UPDATE task_runs SET ended_at = ?, status = 'reclaimed' WHERE task_id = 't_stale'", (now,))
                cur = conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, last_heartbeat_at) "
                                   "VALUES ('t_stale', 'factonio', 'running', ?, ?)", (now - 3600, now - 3000))
                conn.execute("UPDATE tasks SET current_run_id = ? WHERE id = 't_stale'", (cur.lastrowid,))
            second = _status_cards()["t_stale"]["watchdog_finding"]
        self.assertEqual(second["run_id"], cur.lastrowid)
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertNotEqual(second["key"], first["key"])

    def test_status_reads_leave_tick_deduplication_untouched(self):
        with isolated_hermes_home() as home:
            now = time.time()
            db = _seed(home, now)
            ctx = _FakeCtx()
            _status_cards()
            first = _tick(ctx, db, home, now)
            self.assertEqual([a["task_id"] for a in first["alerts"]], ["t_stale"])
            state = json.dumps(ctx.state._data, sort_keys=True, default=str)
            _status_cards()
            self.assertEqual(json.dumps(ctx.state._data, sort_keys=True, default=str), state)
            second = _tick(ctx, db, home, now + 360)
            self.assertTrue(second["ran"])
            self.assertEqual(second["alerts"], [])
            self.assertEqual([name for name, _ in ctx.events], ["watchdog_alert"])

    def test_text_status_appends_the_kind_and_json_carries_the_field(self):
        from factonio.entrypoints.commands_workstreams import handle_status

        with isolated_hermes_home() as home:
            _seed(home, time.time())
            out = {}
            for as_json in (False, True):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    handle_status(SimpleNamespace(workstream=WS), as_json, PLUGIN_ROOT)
                out[as_json] = buf.getvalue()
        lines = {ln.split("|")[0].strip(): ln for ln in out[False].splitlines() if "|" in ln}
        self.assertTrue(lines["t_stale"].endswith(" [watchdog: stale_running]"), lines["t_stale"])
        self.assertNotIn("[watchdog:", lines["t_fresh"])
        cards = {c["id"]: c for c in json.loads(out[True])["cards"]}
        self.assertEqual(cards["t_stale"]["watchdog_finding"]["kind"], "stale_running")
        self.assertIsNone(cards["t_fresh"]["watchdog_finding"])


if __name__ == "__main__":
    unittest.main()
