"""Clean-room tests for watchdog tick detection, metrics aggregation, and the Dashboard API.

Also hosts the shared fast fixtures other metrics/watchdog suites import: one module-cached
``dashboard/plugin_api.py`` + ``TestClient`` (the router resolves ``HERMES_HOME`` per request, never at
import) and :func:`_kanban_conn`, which seeds a ``kanban.db`` from a cached schema template in one
transaction instead of re-running the fsync-heavy schema init and one autocommit per ``INSERT``.
"""

from __future__ import annotations

import atexit
import contextlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


# AI Verification-focused suite: the Mechanical Verification gate is stubbed to `skipped` (covered in tests/test_mechanical_verify_gate.py).
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

_CACHE: dict[str, Any] = {}


def _load_plugin_api(name: str = "factonio_test_plugin_api") -> ModuleType:
    """The process-wide ``dashboard/plugin_api.py`` module (``name`` only labels the first load)."""
    mod = _CACHE.get("plugin_api")
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "dashboard" / "plugin_api.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CACHE["plugin_api"] = mod
    return mod


def _client(mod: ModuleType) -> Any:
    """A cached ``TestClient`` mounting ``mod.router`` under ``/api/plugins/factonio``."""
    key = f"client:{id(mod)}"
    if key not in _CACHE:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(mod.router, prefix="/api/plugins/factonio")
        _CACHE[key] = (mod, TestClient(app))
    return _CACHE[key][1]


def _api() -> Any:
    return _client(_load_plugin_api())


def _kanban_template() -> Path:
    """An initialized, empty ``kanban.db`` built once per process by Hermes's own ``connect``."""
    path = _CACHE.get("kanban_template")
    if path is None:
        from hermes_cli.kanban_db_connect import connect_closing

        root = Path(tempfile.mkdtemp(prefix="factonio-kanban-template-"))
        atexit.register(shutil.rmtree, root, True)
        path = root / "kanban.db"
        with isolated_hermes_home(stores=True), connect_closing(db_path=path) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _CACHE["kanban_template"] = path
    return path


def _fresh_kanban(db_path: Path) -> Path:
    """Copy the schema template to ``db_path`` unless a board already exists there."""
    if not db_path.exists():
        db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_kanban_template(), db_path)
    return db_path


@contextlib.contextmanager
def _kanban_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Hermes ``connect_closing`` on a template-backed board, wrapping the seed in one transaction."""
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(db_path=_fresh_kanban(db_path)) as conn:
        conn.execute("BEGIN")
        yield conn
        if conn.in_transaction:
            conn.commit()


class _SeededHome(unittest.TestCase):
    """One ``isolated_hermes_home(stores=True)`` per class, seeded once by ``seed_home`` and only read by the tests."""

    home: Path
    now_ts: float

    @classmethod
    def seed_home(cls, home: Path, now_ts: float) -> None:
        raise NotImplementedError

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.home = cls.enterClassContext(isolated_hermes_home(stores=True))
        cls.now_ts = time.time()
        cls.seed_home(cls.home, cls.now_ts)


class _FakeState:
    def __init__(self) -> None:
        self._data: dict = {}

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value) -> None:
        self._data[key] = value


class _FakeCtx:
    def __init__(self) -> None:
        self.state = _FakeState()
        self.events: list[tuple[str, dict]] = []

    def emit(self, name: str, payload: dict) -> None:
        self.events.append((name, payload))


def _seed_kanban_db(db_path: Path, now_ts: float) -> None:
    with _kanban_conn(db_path) as conn:
        # 1. Done Definition card (120s)
        conn.execute(
            """
            INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, completed_at)
            VALUES (?, ?, 'factonio', 'done', 'acme-api-i1', 'sess_1', ?, ?, ?, ?)
            """,
            ("t_def1", "[define] Add webhooks", json.dumps(["factonio:define"]), now_ts - 600, now_ts - 600, now_ts - 480),
        )
        conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)
            VALUES ('t_def1', 'factonio', 'completed', ?, ?, 'completed', '{}')
            """,
            (now_ts - 600, now_ts - 480),
        )

        # 2. Done Implement card with 2 runs (rework!)
        conn.execute(
            """
            INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, completed_at)
            VALUES (?, ?, 'factonio', 'done', 'acme-api-i1', 'sess_1', ?, ?, ?, ?)
            """,
            ("t_imp1", "[implement] Webhook delivery", json.dumps(["factonio:implement"]), now_ts - 470, now_ts - 470, now_ts - 200),
        )
        conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)
            VALUES ('t_imp1', 'factonio', 'completed', ?, ?, 'completed', ?)
            """,
            (now_ts - 470, now_ts - 350, json.dumps({"repo": "acme/api", "pr_number": 9})),
        )
        conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)
            VALUES ('t_imp1', 'factonio', 'completed', ?, ?, 'completed', ?)
            """,
            (now_ts - 300, now_ts - 200, json.dumps({"repo": "acme/api", "pr_number": 9, "published_pr": "https://github.com/acme/api/pull/9"})),
        )

        # 3. Done Diff Check (pass) + Black-Box Check (pass)
        conn.execute(
            """
            INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, completed_at)
            VALUES ('t_vdiff1', '[verify:diff] acme/api#9', 'factonio', 'done', 'acme-api-i1', 'sess_1', ?, ?, ?, ?)
            """,
            (json.dumps(["factonio:verify-diff"]), now_ts - 190, now_ts - 190, now_ts - 130),
        )
        conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)
            VALUES ('t_vdiff1', 'factonio', 'completed', ?, ?, 'completed', ?)
            """,
            (now_ts - 190, now_ts - 130, json.dumps({"verdict": "pass"})),
        )
        conn.execute(
            """
            INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, completed_at)
            VALUES ('t_vbb1', '[verify:blackbox] acme/api#9', 'factonio', 'done', 'acme-api-i1', 'sess_1', ?, ?, ?, ?)
            """,
            (json.dumps(["factonio:verify-blackbox"]), now_ts - 190, now_ts - 190, now_ts - 110),
        )
        conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)
            VALUES ('t_vbb1', 'factonio', 'completed', ?, ?, 'completed', ?)
            """,
            (now_ts - 190, now_ts - 110, json.dumps({"verdict": "pass"})),
        )

        # 4. Stale running card (silent 35m) + triage card + escape card
        conn.execute(
            """
            INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, last_heartbeat_at)
            VALUES ('t_stale1', '[implement] Stuck task', 'factonio', 'running', 'acme-api-i2', 'sess_2', ?, ?, ?, ?)
            """,
            (json.dumps(["factonio:implement"]), now_ts - 2500, now_ts - 2500, now_ts - 2100),
        )
        conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, last_heartbeat_at)
            VALUES ('t_stale1', 'factonio', 'running', ?, ?)
            """,
            (now_ts - 2500, now_ts - 2100),
        )
        conn.execute(
            """
            INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, result, created_at)
            VALUES ('t_esc1', '[escape] [define] Missed timeout bug', 'factonio', 'triage', 'acme-api-i3', 'sess_3', ?, 'Escalated', ?)
            """,
            (json.dumps(["factonio:define"]), now_ts - 100),
        )


class TestWatchdogMetricsAndApi(unittest.TestCase):
    def test_watchdog_detects_throttles_and_deduplicates(self):
        from factonio.runtime.watchdog import run_watchdog_tick

        with isolated_hermes_home(stores=True) as home:
            now_ts = time.time()
            db_path = home / "kanban.db"
            _seed_kanban_db(db_path, now_ts)
            ctx = _FakeCtx()

            # First tick emits 2 alerts (stale_running + triage)
            first = run_watchdog_tick(ctx, now=now_ts, db_path_override=db_path)
            self.assertTrue(first["ran"])
            kinds = {a["kind"] for a in first["alerts"]}
            self.assertEqual(kinds, {"stale_running", "triage"})
            self.assertEqual(len(ctx.events), 2)

            # Second tick 60s later is throttled
            second = run_watchdog_tick(ctx, now=now_ts + 60, db_path_override=db_path)
            self.assertFalse(second["ran"])
            self.assertEqual(second["reason"], "throttled")

            # Third tick 6 minutes later scans again but deduplicates unchanged alerts
            third = run_watchdog_tick(ctx, now=now_ts + 360, db_path_override=db_path)
            self.assertTrue(third["ran"])
            self.assertEqual(third["alerts"], [])

    def test_metrics_and_dashboard_api_routes(self):
        with isolated_hermes_home(stores=True) as home:
            now_ts = time.time()
            _seed_kanban_db(home / "kanban.db", now_ts)

            client = _api()

            r_metrics = client.get("/api/plugins/factonio/metrics?range=30d")
            self.assertEqual(r_metrics.status_code, 200)
            m = r_metrics.json()
            self.assertEqual(m["totals"]["workstreams"], 3)
            self.assertEqual(m["verification"]["code"]["pass"], 1)
            self.assertEqual(m["verification"]["behavior"]["pass"], 1)
            self.assertEqual(m["rework"]["cards_with_rework"], 1)
            self.assertEqual(m["escapes"]["count"], 1)
            self.assertEqual(m["phases"]["define"]["median_seconds"], 120.0)

            r_cards = client.get("/api/plugins/factonio/cards?session_id=sess_1")
            self.assertEqual(r_cards.status_code, 200)
            cards = r_cards.json()["cards"]
            self.assertEqual(len(cards), 4)
            imp_card = next(c for c in cards if c["id"] == "t_imp1")
            self.assertEqual(imp_card["pr"]["number"], 9)

            for ep in ("/status", "/repos", "/models", "/doctor"):
                resp = client.get(f"/api/plugins/factonio{ep}")
                self.assertEqual(resp.status_code, 200, f"Endpoint {ep} failed: {resp.text}")

    def test_repos_api_get_defaults_and_patch(self):
        from unittest import mock

        from factonio.config.config import save_settings
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False)
            save_settings({"design_approval": "ask"})

            mod = _load_plugin_api()
            client = _client(mod)
            base = "/api/plugins/factonio"
            no_claude = {"claude_bin": None, "available": False}

            with mock.patch.object(mod._config, "detect_claude_design_support", return_value=no_claude):
                r = client.get(f"{base}/repos")
                self.assertEqual(r.status_code, 200)
                body = r.json()
                self.assertEqual(
                    body["defaults"],
                    {"merge_policy": "ask", "merge_method": "squash", "publish_policy": "ask", "max_retries": 3,
                     "design_provider": "hermes",
                     "design_approval": "ask", "default_rigor": "standard", "overlap_rebase_policy": "strict",
                     "gate_verify_on_ci": "auto"},
                )
                item = body["repos"][0]
                for key in ("slug", "repo", "url", "path", "default_branch", "merge_policy", "publish_policy", "max_retries",
                            "has_required_checks", "models"):
                    self.assertIn(key, item)
                self.assertIsNone(item["design_provider"])
                self.assertIsNone(item["design_approval"])
                self.assertEqual(item["effective_design_provider"], "hermes")
                self.assertEqual(item["effective_design_approval"], "ask")
                self.assertEqual(item["resolved_design_provider"], "hermes")

                r = client.patch(
                    f"{base}/repos/acme-sample",
                    json={"confirmed": True, "merge_policy": "auto", "max_retries": 4, "default_branch": "develop",
                          "design_provider": "off", "design_approval": "auto"},
                )
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                self.assertTrue(body["ok"])
                repo = body["repo"]
                self.assertEqual(repo["merge_policy"], "auto")
                self.assertEqual(repo["max_retries"], 4)
                self.assertEqual(repo["default_branch"], "develop")
                self.assertEqual(repo["design_provider"], "off")
                self.assertEqual(repo["effective_design_provider"], "off")
                self.assertEqual(repo["resolved_design_provider"], "off")
                self.assertEqual(repo["design_approval"], "auto")

                r = client.patch(f"{base}/repos/acme-sample", json={"confirmed": True, "design_provider": None, "design_approval": "inherit"})
                self.assertEqual(r.status_code, 200, r.text)
                repo = r.json()["repo"]
                self.assertIsNone(repo["design_provider"])
                self.assertIsNone(repo["design_approval"])
                self.assertEqual(repo["effective_design_provider"], "hermes")
                self.assertEqual(repo["effective_design_approval"], "ask")

                save_settings({"design_provider": "auto"})
                legacy = client.get(f"{base}/repos").json()
                self.assertEqual(legacy["defaults"]["design_provider"], "auto")
                self.assertEqual(legacy["repos"][0]["effective_design_provider"], "auto")
                self.assertEqual(legacy["repos"][0]["resolved_design_provider"], "hermes")
                r = client.patch(f"{base}/repos/acme-sample", json={"confirmed": True, "design_provider": "auto"})
                self.assertEqual(r.status_code, 422, r.text)
                save_settings({"design_provider": "hermes"})

                store = json.loads((home / "plugin-data" / "factonio" / "repos.json").read_text(encoding="utf-8"))
                before = store
                bad = [
                    {},
                    [],
                    {"slug": "x"},
                    {"repo": "evil/repo"},
                    {"path": "/tmp"},
                    {"models": {}},
                    {"merge_policy": "ask", "bogus": 1},
                    {"merge_policy": "always"},
                    {"max_retries": 0}, {"max_fix_rounds": 3},
                    {"max_retries": "3"},
                    {"max_retries": True},
                    {"default_branch": ""},
                    {"default_branch": "a b"},
                    {"design_provider": "nope"},
                ]
                for payload in bad:
                    with self.subTest(payload=payload):
                        r = client.patch(f"{base}/repos/acme-sample", json={**payload, "confirmed": True} if isinstance(payload, dict) else payload)
                        self.assertEqual(r.status_code, 422, r.text)
                after = json.loads((home / "plugin-data" / "factonio" / "repos.json").read_text(encoding="utf-8"))
                self.assertEqual(before, after)

                r = client.patch(f"{base}/repos/nope-missing", json={"confirmed": True, "merge_policy": "ask"})
                self.assertEqual(r.status_code, 404, r.text)

                r = client.get(f"{base}/repos")
                self.assertEqual(r.json()["repos"][0]["merge_policy"], "auto")

    def test_repos_api_publish_policy(self):
        from factonio.config.config import list_repos, save_repos_store, save_settings
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            for name in ("sample", "legacy"):
                local = home / "dev" / name
                (local / ".git").mkdir(parents=True)
                add_repo(f"acme/{name}", local_path=str(local), clone=False, inspect_remote=False, publish_policy="auto")
            store = list_repos()
            store["acme-legacy"].pop("publish_policy", None)
            save_repos_store(store)
            save_settings({"default_publish_policy": "ask"})

            client = _api()
            base = "/api/plugins/factonio"
            repos_json = home / "plugin-data" / "factonio" / "repos.json"

            body = client.get(f"{base}/repos").json()
            self.assertEqual(body["defaults"]["publish_policy"], "ask")
            by_slug = {r["slug"]: r for r in body["repos"]}
            # A persisted explicit "auto" is unaffected by the "ask" global default.
            self.assertEqual(by_slug["acme-sample"]["publish_policy"], "auto")
            # Legacy records without the key inherit the current global default.
            self.assertNotIn("publish_policy", json.loads(repos_json.read_text(encoding="utf-8"))["acme-legacy"])
            self.assertEqual(by_slug["acme-legacy"]["publish_policy"], "ask")

            for value in ("ask", "auto"):
                with self.subTest(value=value):
                    r = client.patch(f"{base}/repos/acme-sample", json={"confirmed": True, "publish_policy": value})
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertEqual(r.json()["repo"]["publish_policy"], value)
                    stored = json.loads(repos_json.read_text(encoding="utf-8"))["acme-sample"]
                    self.assertEqual(stored["publish_policy"], value)

            before = repos_json.read_text(encoding="utf-8")
            for bad in ("always", None, "", 1, True, ["ask"]):
                with self.subTest(bad=bad):
                    r = client.patch(f"{base}/repos/acme-sample", json={"confirmed": True, "publish_policy": bad})
                    self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(repos_json.read_text(encoding="utf-8"), before)

            # Invalid global config never reads as "auto": GET stays 200 and reports null.
            save_settings({"default_publish_policy": "sometimes"})
            r = client.get(f"{base}/repos")
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertIsNone(body["defaults"]["publish_policy"])
            by_slug = {x["slug"]: x for x in body["repos"]}
            self.assertIsNone(by_slug["acme-legacy"]["publish_policy"])
            self.assertEqual(by_slug["acme-sample"]["publish_policy"], "auto")

    def test_dashboard_manifest_discovered_by_hermes(self):
        from hermes_cli.web_server_dashboard import _discover_dashboard_plugins

        with isolated_hermes_home(stores=True) as home:
            plugins_dir = home / "plugins"
            plugins_dir.mkdir(parents=True, exist_ok=True)
            (plugins_dir / "factonio").symlink_to(PLUGIN_ROOT)

            discovered = {p.get("name"): p for p in _discover_dashboard_plugins()}
            self.assertIn("factonio", discovered)
            entry = discovered["factonio"]
            self.assertTrue(entry.get("has_api"))
            self.assertEqual(entry.get("_api_file"), "plugin_api.py")
            self.assertTrue((PLUGIN_ROOT / "dashboard" / "manifest.json").is_file())
            manifest = json.loads((PLUGIN_ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
            self.assertNotIn("read-only", manifest["description"].lower())


def _seed_enrichment_db(db_path: Path, now_ts: float) -> None:
    """Cards exercising enriched /cards metadata: recovery, rejects, live runs, statuses."""
    def task(conn, tid, title, status, workstream, session, skill, created, **extra):
        cols = ["id", "title", "assignee", "status", "tenant", "session_id", "skills", "created_at", *extra]
        vals = [tid, title, "factonio", status, workstream, session, json.dumps([skill]), created, *extra.values()]
        conn.execute(
            f"INSERT INTO tasks ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", vals
        )

    def run(conn, tid, status, started, ended=None, outcome=None, metadata=None, summary=None, error=None):
        conn.execute(
            """
            INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata, summary, error)
            VALUES (?, 'factonio', ?, ?, ?, ?, ?, ?, ?)
            """,
            (tid, status, started, ended, outcome, json.dumps(metadata or {}), summary, error),
        )

    with _kanban_conn(db_path) as conn:
        # Implement card: run 1 crashed, run 2 completed cleanly; stale last_failure_error remains.
        task(conn, "t_rec", "[implement] Recovered", "done", "ws-a", "sess_a", "factonio:implement",
             now_ts - 1000, started_at=now_ts - 900, completed_at=now_ts - 500,
             result="Implemented PR", last_failure_error="Traceback: boom")
        run(conn, "t_rec", "crashed", now_ts - 1000, now_ts - 900, "crashed", error="Traceback: boom")
        run(conn, "t_rec", "completed", now_ts - 800, now_ts - 500, "completed",
            {"repo": "acme/api", "pr_number": 7}, summary="Opened PR #7")

        # Diff verify rejected via explicit metadata verdict (upper-case -> normalized).
        task(conn, "t_vd_rej", "[verify:diff] acme/api#7", "done", "ws-a", "sess_a", "factonio:verify-diff",
             now_ts - 450, started_at=now_ts - 450, completed_at=now_ts - 400)
        run(conn, "t_vd_rej", "completed", now_ts - 450, now_ts - 400, "completed",
            {"verdict": "REJECT"}, summary="Missing tests")

        # Black-box verify: no metadata verdict, latest outcome changes_requested -> fallback reject.
        task(conn, "t_vb_cr", "[verify:blackbox] acme/api#7", "ready", "ws-a", "sess_a", "factonio:verify-blackbox",
             now_ts - 440, started_at=now_ts - 440, result="Holdout 2 failed")
        run(conn, "t_vb_cr", "changes_requested", now_ts - 440, now_ts - 380, "changes_requested",
            summary="Holdout 2 failed")

        # Black-box verify done without verdict metadata -> fallback pass.
        task(conn, "t_vb_ok", "[verify:blackbox] acme/api#8", "done", "ws-b", "sess_b", "factonio:verify-blackbox",
             now_ts - 300, started_at=now_ts - 300, completed_at=now_ts - 250, result="All scenarios passed")
        run(conn, "t_vb_ok", "completed", now_ts - 300, now_ts - 250, "completed")

        # Running implement card: one finished crashed run (60s) + live in-flight run (120s).
        task(conn, "t_live", "[implement] Live", "running", "ws-b", "sess_b", "factonio:implement",
             now_ts - 400, started_at=now_ts - 120, last_failure_error="spawn failed")
        run(conn, "t_live", "crashed", now_ts - 400, now_ts - 340, "spawn_failed", error="spawn failed")
        run(conn, "t_live", "running", now_ts - 120)

        # Blocked card: summary from run, but result not used as summary fallback when blocked.
        task(conn, "t_blk", "[implement] Blocked", "blocked", "ws-b", "sess_b", "factonio:implement",
             now_ts - 200, block_kind="needs_input", result="Need API key")
        # Triage card without runs.
        task(conn, "t_tri", "[escape] [define] Escaped", "triage", "ws-c", "sess_c", "factonio:define",
             now_ts - 150, result="Escalated")
        # Todo + review cards without runs.
        task(conn, "t_todo", "[implement] Later", "todo", "ws-c", "sess_c", "factonio:implement", now_ts - 140)
        task(conn, "t_rev", "[implement] In review", "review", "ws-c", "sess_c", "factonio:implement", now_ts - 130)


class TestCardsEnrichment(_SeededHome):
    NEW_FIELDS = ("started_at", "session_id", "active_duration_seconds", "verdict", "summary",
                  "last_outcome", "last_error")

    def _assert_enriched(self, data: dict, now_ts: float) -> None:
        cards = {c["id"]: c for c in data["cards"]}
        for c in cards.values():
            for field in self.NEW_FIELDS:
                self.assertIn(field, c, f"{c['id']} missing {field}")
            # Legacy keys preserved.
            for legacy in ("id", "title", "status", "phase", "workstream", "parents", "model", "provider",
                           "block_kind", "block_reason", "pr", "runs", "elapsed_seconds", "created_at",
                           "completed_at"):
                self.assertIn(legacy, c)

        rec = cards["t_rec"]
        self.assertEqual(rec["session_id"], "sess_a")
        self.assertAlmostEqual(rec["started_at"], now_ts - 900, delta=1)
        self.assertEqual(rec["runs"], 2)
        self.assertEqual(rec["last_outcome"], "completed")
        self.assertIsNone(rec["last_error"])  # clean retry clears stale failures
        self.assertEqual(rec["summary"], "Opened PR #7")
        self.assertIsNone(rec["verdict"])
        self.assertAlmostEqual(rec["active_duration_seconds"], 100 + 300, delta=2)
        self.assertEqual(rec["pr"]["number"], 7)

        vd = cards["t_vd_rej"]
        self.assertEqual(vd["verdict"], "reject")
        self.assertEqual(vd["summary"], "Missing tests")
        self.assertIsNone(vd["last_error"])

        vb_cr = cards["t_vb_cr"]
        self.assertEqual(vb_cr["verdict"], "reject")
        self.assertEqual(vb_cr["last_outcome"], "changes_requested")
        self.assertIsNone(vb_cr["last_error"])

        vb_ok = cards["t_vb_ok"]
        self.assertEqual(vb_ok["verdict"], "pass")
        self.assertEqual(vb_ok["summary"], "All scenarios passed")  # falls back to tasks.result

        live = cards["t_live"]
        self.assertIsNone(live["last_outcome"])
        self.assertEqual(live["last_error"], "spawn failed")  # task not done -> last_failure_error
        self.assertGreaterEqual(live["active_duration_seconds"], 60 + 120 - 2)
        self.assertLessEqual(live["active_duration_seconds"], 60 + 120 + 30)

        blk = cards["t_blk"]
        self.assertIsNone(blk["summary"])  # result is the block reason, not a summary
        self.assertEqual(blk["block_reason"], "Need API key")
        self.assertIsNone(blk["active_duration_seconds"])
        self.assertIsNone(blk["last_outcome"])
        self.assertIsNone(blk["verdict"])
        self.assertIsNone(cards["t_tri"]["summary"])
        self.assertIsNone(cards["t_todo"]["started_at"])

    def _assert_all_counts(self, counts: dict) -> None:
        self.assertEqual(counts, {
            "running": 1, "blocked": 1, "triage": 1, "ready": 1, "done": 3,
            "todo": 1, "review": 1, "rejected": 2, "inconclusive": 0, "attention": 4,
            "unresolved_attention": 4, "total": 9,
        })

    @classmethod
    def seed_home(cls, home: Path, now_ts: float) -> None:
        _seed_enrichment_db(home / "kanban.db", now_ts)

    def test_thread_cards_enriched_fields_and_counts(self):
        from factonio import metrics

        db_path = self.home / "kanban.db"
        all_cards = metrics.thread_cards(db_path)
        self._assert_enriched(all_cards, self.now_ts)
        self._assert_all_counts(all_cards["counts"])

        sess_a = metrics.thread_cards(db_path, session_id="sess_a")
        self.assertEqual({c["id"] for c in sess_a["cards"]}, {"t_rec", "t_vd_rej", "t_vb_cr"})
        self.assertEqual(sess_a["counts"]["rejected"], 2)
        self.assertEqual(sess_a["counts"]["attention"], 2)
        self.assertEqual(sess_a["counts"]["total"], 3)

    def test_cards_api_enriched_fields_and_counts(self):
        client = _api()
        r_all = client.get("/api/plugins/factonio/cards")
        self.assertEqual(r_all.status_code, 200)
        self._assert_enriched(r_all.json(), self.now_ts)
        self._assert_all_counts(r_all.json()["counts"])

        r_b = client.get("/api/plugins/factonio/cards?session_id=sess_b")
        self.assertEqual(r_b.status_code, 200)
        body = r_b.json()
        self.assertEqual({c["id"] for c in body["cards"]}, {"t_vb_ok", "t_live", "t_blk"})
        self.assertEqual(body["counts"]["blocked"], 1)
        self.assertEqual(body["counts"]["rejected"], 0)
        self.assertEqual(body["counts"]["attention"], 1)
        self.assertEqual(body["counts"]["total"], 3)
        self.assertTrue(all(c["session_id"] == "sess_b" for c in body["cards"]))

        r_status = client.get("/api/plugins/factonio/status")
        self.assertEqual(r_status.status_code, 200)
        self.assertEqual(r_status.json()["counts"]["total"], 9)

    def test_thread_cards_minimal_legacy_schema_and_missing_db(self):
        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            missing = metrics.thread_cards(home / "nope.db")
            self.assertEqual(missing["cards"], [])
            self.assertEqual(missing["counts"]["total"], 0)
            self.assertEqual(missing["counts"]["attention"], 0)
            self.assertIn("todo", missing["counts"])

            now_ts = time.time()
            db_path = home / "legacy.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT,
                    tenant TEXT, session_id TEXT, skills TEXT, model_override TEXT,
                    provider_override TEXT, block_kind TEXT, created_at REAL, started_at REAL,
                    completed_at REAL, result TEXT, body TEXT);
                CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
                    started_at REAL, ended_at REAL, outcome TEXT, metadata TEXT);
                """
            )
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, result)"
                " VALUES ('t_old', '[verify:diff] x/y#1', 'factonio', 'blocked', 'ws', 's1', ?, ?, ?, 'stuck')",
                (json.dumps(["factonio:verify-diff"]), now_ts - 100, now_ts - 100),
            )
            conn.execute(
                "INSERT INTO task_runs (task_id, started_at, ended_at, outcome, metadata) VALUES ('t_old', ?, ?, 'blocked', '{}')",
                (now_ts - 100, now_ts - 40),
            )
            conn.commit()
            conn.close()

            data = metrics.thread_cards(db_path)
            self.assertEqual(len(data["cards"]), 1)
            card = data["cards"][0]
            self.assertIsNone(card["summary"])
            self.assertIsNone(card["last_error"])
            self.assertIsNone(card["verdict"])
            self.assertEqual(card["last_outcome"], "blocked")
            self.assertAlmostEqual(card["active_duration_seconds"], 60, delta=1)
            self.assertEqual(data["counts"]["attention"], 1)
            self.assertEqual(data["counts"]["total"], 1)



def _seed_tri_state_db(db_path: Path, now_ts: float) -> None:
    """Verification cards with pass / reject / inconclusive verdicts (metadata and run outcome)."""
    rows = [
        # (id, title, status, skill, run outcome, metadata)
        ("t_d_pass", "[verify:diff] acme/api#1", "done", "factonio:verify-diff", "completed", {"verdict": "pass"}),
        # Done card with an explicit inconclusive verdict must NOT fall back to pass.
        ("t_d_inc", "[verify:diff] acme/api#2", "done", "factonio:verify-diff", "completed", {"verdict": "Inconclusive"}),
        # No metadata verdict, run outcome inconclusive.
        ("t_d_inc2", "[verify:diff] acme/api#3", "blocked", "factonio:verify-diff", "inconclusive", {}),
        ("t_b_pass", "[verify:blackbox] acme/api#1", "done", "factonio:verify-blackbox", "completed", {}),
        ("t_b_rej", "[verify:blackbox] acme/api#2", "done", "factonio:verify-blackbox", "completed", {"verdict": "reject"}),
        ("t_b_inc", "[verify:blackbox] acme/api#3", "done", "factonio:verify-blackbox", "completed",
         {"verdict": "inconclusive", "disclosed_limits": ["no browser"]}),
    ]
    with _kanban_conn(db_path) as conn:
        for i, (tid, title, status, skill, outcome, meta) in enumerate(rows):
            created = now_ts - 500 + i
            conn.execute(
                """
                INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, completed_at)
                VALUES (?, ?, 'factonio', ?, 'ws-tri', 'sess_tri', ?, ?, ?, ?)
                """,
                (tid, title, status, json.dumps([skill]), created, created, created + 60 if status == "done" else None),
            )
            conn.execute(
                """
                INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)
                VALUES (?, 'factonio', ?, ?, ?, ?, ?)
                """,
                (tid, outcome, created, created + 60, outcome, json.dumps(meta)),
            )


class TestTriStateVerdicts(_SeededHome):
    @classmethod
    def seed_home(cls, home: Path, now_ts: float) -> None:
        _seed_tri_state_db(home / "kanban.db", now_ts)

    def _assert_metrics(self, m: dict) -> None:
        self.assertEqual(m["verification"]["code"], {"pass": 1, "reject": 0, "inconclusive": 2, "pass_rate": 0.333})
        self.assertEqual(m["verification"]["behavior"], {"pass": 1, "reject": 1, "inconclusive": 1, "pass_rate": 0.333})

    def _assert_cards(self, data: dict) -> None:
        verdicts = {c["id"]: c["verdict"] for c in data["cards"]}
        self.assertEqual(verdicts, {
            "t_d_pass": "pass", "t_d_inc": "inconclusive", "t_d_inc2": "inconclusive",
            "t_b_pass": "pass", "t_b_rej": "reject", "t_b_inc": "inconclusive",
        })
        counts = data["counts"]
        self.assertEqual(counts["inconclusive"], 3)
        self.assertEqual(counts["rejected"], 1)
        self.assertEqual(counts["blocked"], 1)
        self.assertEqual(counts["attention"], 1 + 1 + 3)  # blocked + rejected + inconclusive
        self.assertEqual(counts["total"], 6)

    def test_card_verdict_never_defaults_inconclusive_to_pass(self):
        from factonio.metrics import _card_verdict

        done = [{"outcome": "completed", "metadata": json.dumps({"verdict": "INCONCLUSIVE"})}]
        self.assertEqual(_card_verdict("verify-blackbox", "done", done), "inconclusive")
        self.assertEqual(_card_verdict("verify-diff", "done", [{"outcome": "inconclusive", "metadata": "{}"}]), "inconclusive")
        self.assertEqual(_card_verdict("verify-diff", "done", [{"outcome": "completed", "metadata": "{}"}]), "pass")
        self.assertEqual(_card_verdict("verify-diff", "ready", [{"outcome": "changes_requested"}]), "reject")
        self.assertIsNone(_card_verdict("verify-diff", "running", []))

    def test_metrics_and_thread_cards_count_inconclusive(self):
        from factonio import metrics

        home = self.home
        empty = metrics.compute_metrics(home / "missing.db")
        self.assertEqual(empty["verification"]["code"]["inconclusive"], 0)
        self.assertEqual(empty["verification"]["behavior"]["inconclusive"], 0)
        self.assertEqual(metrics.thread_cards(home / "missing.db")["counts"]["inconclusive"], 0)

        self._assert_metrics(metrics.compute_metrics(home / "kanban.db", now=self.now_ts))
        self._assert_cards(metrics.thread_cards(home / "kanban.db"))

    def test_dashboard_api_passes_inconclusive_through(self):
        client = _api()
        r = client.get("/api/plugins/factonio/metrics?range=7d")
        self.assertEqual(r.status_code, 200)
        self._assert_metrics(r.json())
        r = client.get("/api/plugins/factonio/cards?workstream=ws-tri")
        self.assertEqual(r.status_code, 200)
        self._assert_cards(r.json())
        r = client.get("/api/plugins/factonio/status")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["counts"]["inconclusive"], 3)
        self.assertEqual(r.json()["counts"]["attention"], 5)


def _seed_window_tasks(db_path: Path, now_ts: float, slack: float = 0) -> None:
    """Four cards straddling the 1d and 3d window boundaries by `slack` (+1s) seconds."""
    from hermes_cli.kanban_db_connect import connect_closing

    ages = {"t_1d_in": 86400 - slack, "t_1d_out": 86401 + slack, "t_3d_in": 259200 - slack, "t_3d_out": 259201 + slack}
    with connect_closing(db_path=db_path) as conn:
        for tid, age in ages.items():
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at)"
                " VALUES (?, ?, 'factonio', 'todo', 'ws-win', 's_win', ?, ?)",
                (tid, f"[define] {tid}", json.dumps(["factonio:define"]), now_ts - age),
            )
        conn.commit()


class TestShortRanges(unittest.TestCase):
    BAD_RANGES = ("2d", "24h", "1D", "3D", " 1d", "1d ", "3d\n", "", "7")

    def test_range_seconds_order_and_default(self):
        import inspect

        from factonio import metrics

        self.assertEqual(list(metrics.RANGE_SECONDS), ["1d", "3d", "7d", "30d", "90d", "all"])
        self.assertEqual((metrics.RANGE_SECONDS["1d"], metrics.RANGE_SECONDS["3d"]), (86400, 259200))
        self.assertEqual(inspect.signature(metrics.compute_metrics).parameters["range_key"].default, "30d")

    def test_compute_metrics_1d_3d_cutoffs_include_boundary(self):
        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            now_ts = time.time()
            _seed_window_tasks(home / "kanban.db", now_ts)
            cards = {
                r: metrics.compute_metrics(home / "kanban.db", range_key=r, now=now_ts)["totals"]["cards"]
                for r in ("1d", "3d", "7d", "all")
            }
            self.assertEqual(cards, {"1d": 1, "3d": 3, "7d": 4, "all": 4})
            self.assertEqual(metrics.compute_metrics(home / "kanban.db", range_key="1d", now=now_ts)["range"], "1d")

    def test_compute_metrics_trail_decisions_follow_1d_3d_windows(self):
        from factonio import metrics, trail

        with isolated_hermes_home(stores=True) as home:
            logged = time.time()
            trail.log_decision("explicit:window", workstream="ws-win")
            db = home / "kanban.db"

            def count(r: str, later: float) -> int:
                return metrics.compute_metrics(db, range_key=r, now=logged + later)["trail"]["decision_count"]

            self.assertEqual(count("1d", 86400 - 60), 1)
            self.assertEqual(count("1d", 86400 + 60), 0)
            self.assertEqual(count("3d", 259200 - 60), 1)
            self.assertEqual(count("3d", 259200 + 60), 0)

    def test_compute_metrics_rejects_non_literal_ranges(self):
        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            for bad in self.BAD_RANGES:
                with self.assertRaisesRegex(ValueError, "1d, 3d, 7d, 30d, 90d, all"):
                    metrics.compute_metrics(home / "kanban.db", range_key=bad)

    def test_metrics_api_default_short_ranges_and_422(self):
        with isolated_hermes_home(stores=True) as home:
            now_ts = time.time()
            # The route reads the wall clock, so keep a margin around each boundary.
            _seed_window_tasks(home / "kanban.db", now_ts, slack=600)
            client = _client(_load_plugin_api("factonio_test_plugin_api_short_ranges"))
            base = "/api/plugins/factonio/metrics"
            self.assertEqual(client.get(base).json()["range"], "30d")
            for r, cards in (("1d", 1), ("3d", 3), ("7d", 4), ("30d", 4), ("90d", 4), ("all", 4)):
                resp = client.get(base, params={"range": r})
                self.assertEqual(resp.status_code, 200, r)
                self.assertEqual((resp.json()["range"], resp.json()["totals"]["cards"]), (r, cards))
            for bad in self.BAD_RANGES:
                self.assertEqual(client.get(base, params={"range": bad}).status_code, 422, repr(bad))


def _seed_mode_cards(db_path: Path, now_ts: float, report: Path) -> None:
    """Workstream cards stamped the way `orchestrator.start_workstream` stamps them."""
    from factonio.orchestrator import mode_contract_section

    def task(conn, tid, title, workstream, skill, created, body, status="done"):
        conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, body)"
            " VALUES (?, ?, 'factonio', ?, ?, 'sess_m', ?, ?, ?)",
            (tid, title, status, workstream, json.dumps([skill]), created, body),
        )

    with _kanban_conn(db_path) as conn:
        task(conn, "t_legacy", "[define] Old work", "ws-legacy", "factonio:define", now_ts - 900,
             "## Factonio Definition Card\n- Workstream: `ws-legacy`\n")
        task(conn, "t_legacy_impl", "[implement] Old impl", "ws-legacy", "factonio:implement", now_ts - 800, "body")
        task(conn, "t_inv", "[define] [investigate] Why slow", "ws-inv", "factonio:define", now_ts - 700,
             f"- Mode: `investigate`\n- Investigation report path: `{report}`\n\n" + mode_contract_section(
                 "investigate", report_path=report))
        task(conn, "t_inv_tag", "[define] [investigate] Title only", "ws-inv-tag", "factonio:define", now_ts - 650,
             "No header lines here.\n")
        task(conn, "t_inv_hold", "[define] [investigate] Leak", "ws-inv-hold", "factonio:define", now_ts - 640,
             "- Mode: `investigate`\n- Investigation report path: `/runs/x/holdout/secret.md`\n")
        task(conn, "t_feat", "[define] Feature", "ws-feat", "factonio:define", now_ts - 600,
             "- Mode: `feature`\n- Investigation report path: `/tmp/should-not-leak.md`\n")
        task(conn, "t_refactor", "[implement] Tidy", "ws-refactor", "factonio:implement", now_ts - 500,
             "## Factonio Implementation Card\n\n" + mode_contract_section("refactor"))
        task(conn, "t_perf", "[implement] Speed", "ws-perf", "factonio:implement", now_ts - 400,
             "## Factonio Implementation Card\n\n" + mode_contract_section("perf"))
        task(conn, "t_trail", "[define] Trail wins", "ws-trail", "factonio:define", now_ts - 300, "- Mode: `feature`\n")


# Additive fail-closed enrichment: no registered repo and no merged `merge_pr` rows.
_UNENRICHED = {
    "repo": None, "max_retries": None, "merged_prs": [], "mechanical_verifications": [],
    "closed": False, "closed_reason": None, "waiting_reason": None, "units": {}, "planned_units": None,
    "governing_trail": [], "change_gates": [],
    # Opt-in `summaries.db` fields: empty while no summary row exists.
    "display_name": None, "unit_names": {}, "panel_summaries": {}, "gate_summaries": {},
}
_LEGACY_MODE = {"mode": None, "read_only": False, "report_exists": False, **_UNENRICHED}


class TestWorkstreamModes(unittest.TestCase):
    def test_parse_workstream_mode_sources_and_fallbacks(self):
        from factonio.metrics import parse_workstream_mode
        from factonio.orchestrator import mode_contract_section

        self.assertEqual(parse_workstream_mode({"body": "- Mode: `bug`\n"}), {"mode": "bug", "report_path": None})
        self.assertIsNone(parse_workstream_mode({"body": "- Mode: `chaos`\n", "title": "[define] x"}))
        self.assertIsNone(parse_workstream_mode({"body": "plain", "title": "[implement] x"}))
        self.assertEqual(parse_workstream_mode({"title": "[define] [investigate] X", "body": ""}),
                         {"mode": "investigate", "report_path": None})
        runs = [{"metadata": json.dumps({"report_path": "/r/investigation.md"})}]
        self.assertEqual(parse_workstream_mode({"title": "[define] [investigate] X", "body": ""}, runs)["report_path"],
                         "/r/investigation.md")
        self.assertEqual(parse_workstream_mode({"body": mode_contract_section("refactor")})["mode"], "refactor")
        self.assertEqual(parse_workstream_mode({"body": "## Behavior-Preservation Contract (refactor)\nx"})["mode"], "refactor")
        self.assertEqual(parse_workstream_mode({"body": mode_contract_section("perf")})["mode"], "perf")
        # A heading quoted mid-line is not a contract section.
        self.assertIsNone(parse_workstream_mode({"body": "see `## Performance Contract (benchmark-checklist)` docs"}))
        # report_path is only ever parsed for investigate.
        self.assertIsNone(parse_workstream_mode({"body": "- Mode: `feature`\n- Investigation report path: `/x`\n"},
                                                runs)["report_path"])

    def test_workstream_modes_shared_constant(self):
        from factonio import orchestrator; from factonio.config import config

        self.assertIs(orchestrator.WORKSTREAM_MODES, config.WORKSTREAM_MODES)
        self.assertEqual(config.WORKSTREAM_MODES, ("feature", "bug", "quick", "refactor", "perf", "investigate"))

    def test_trail_modes_newest_valid_row_and_read_only(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            db = trail.trail_db_path()
            self.assertEqual(trail.workstream_modes_from_trail(["ws"]), {})
            init_trail_store(absent=True)  # the reads above created none: only Workstream start does
            trail.log_decision("start_workstream", workstream="ws", evidence={"mode": "perf"})
            trail.log_decision("start_workstream", workstream="ws", evidence={"mode": "bogus", "kind": "bug"})
            trail.log_decision("start_workstream", workstream="ws-inv", evidence={"mode": "investigate"})
            trail.log_decision("start_workstream", workstream="ws-old", evidence={"kind": "feature"})
            trail.log_decision("start_workstream", workstream="ws-old", evidence={"kind": "refactor", "read_only": True})
            trail.log_decision("merge", workstream="ws-x", evidence={"kind": "bug"})
            before = db.read_bytes()
            modes = trail.workstream_modes_from_trail(["ws", "ws-inv", "ws-old", "ws-x", "", "ws-none"])
            self.assertEqual(modes, {
                "ws": {"mode": "perf", "read_only": False},
                "ws-inv": {"mode": "investigate", "read_only": True},
                "ws-old": {"mode": "refactor", "read_only": True},
            })
            self.assertEqual(db.read_bytes(), before)
            self.assertEqual(trail.workstream_modes_from_trail([]), {})

            corrupt = home / "corrupt.db"
            corrupt.write_bytes(b"not sqlite" * 50)
            self.assertEqual(trail.workstream_modes_from_trail(["ws"], db_path=corrupt), {})
            self.assertEqual(trail.workstream_modes_from_trail(["ws"], db_path=home), {})
            missing = home / "nope" / "trail.db"
            self.assertEqual(trail.workstream_modes_from_trail(["ws"], db_path=missing), {})
            self.assertFalse(missing.parent.exists())

    def test_thread_cards_workstreams_resolution(self):
        from factonio import metrics, trail

        with isolated_hermes_home(stores=True) as home:
            now_ts = time.time()
            report = home / "reports" / "investigation.md"
            report.parent.mkdir()
            report.write_text("# Root cause\n", encoding="utf-8")
            _seed_mode_cards(home / "kanban.db", now_ts, report)
            trail.log_decision("start_workstream", workstream="ws-trail", evidence={"mode": "perf", "read_only": False})
            runs_dir = home / "plugin-data" / "factonio" / "runs"

            data = metrics.thread_cards(home / "kanban.db", session_id="sess_m")
            ws = data["workstreams"]
            self.assertEqual(set(ws), {"ws-legacy", "ws-inv", "ws-inv-tag", "ws-inv-hold", "ws-feat", "ws-refactor",
                                       "ws-perf", "ws-trail"})
            self.assertEqual(ws["ws-legacy"], _LEGACY_MODE)
            # A card-stamped report path is never trusted or exposed: only runs/<workstream>/investigation.md counts.
            for t in ("ws-inv", "ws-inv-tag", "ws-inv-hold"):
                self.assertEqual(ws[t], {"mode": "investigate", "read_only": True, "report_exists": False, **_UNENRICHED})
            fallback = runs_dir / "ws-inv-tag" / "investigation.md"
            self.assertEqual(ws["ws-feat"], {"mode": "feature", "read_only": False, "report_exists": False, **_UNENRICHED})
            self.assertEqual(ws["ws-refactor"]["mode"], "refactor")
            self.assertEqual(ws["ws-perf"]["mode"], "perf")
            self.assertEqual(ws["ws-trail"]["mode"], "perf")  # trail.db wins over the card header
            for t in ("ws-refactor", "ws-perf", "ws-trail"):
                self.assertEqual((ws[t]["read_only"], ws[t]["report_exists"]), (False, False))
            by_id = {c["id"]: c for c in data["cards"]}
            self.assertIsNone(by_id["t_legacy"]["workstream_mode"])
            self.assertIsNone(by_id["t_legacy_impl"]["workstream_mode"])
            self.assertEqual(by_id["t_inv"]["workstream_mode"], "investigate")
            self.assertEqual(by_id["t_trail"]["workstream_mode"], "perf")
            self.assertNotIn("holdout", json.dumps(data).lower())
            self.assertNotIn("should-not-leak", json.dumps(data))
            # Read-only: the fallback report path is computed, never created.
            self.assertFalse(runs_dir.exists())

            # An empty (but present) report is not ready.
            fallback.parent.mkdir(parents=True)
            fallback.write_text("", encoding="utf-8")
            self.assertFalse(metrics.thread_cards(home / "kanban.db", workstream="ws-inv-tag")["workstreams"]["ws-inv-tag"]
                             ["report_exists"])
            fallback.write_text("# Findings\n", encoding="utf-8")
            self.assertTrue(metrics.thread_cards(home / "kanban.db", workstream="ws-inv-tag")["workstreams"]["ws-inv-tag"]
                            ["report_exists"])
            (runs_dir / "ws-inv").mkdir()
            (runs_dir / "ws-inv" / "investigation.md").write_text("# Root cause\n", encoding="utf-8")
            inv = metrics.thread_cards(home / "kanban.db", workstream="ws-inv")["workstreams"]["ws-inv"]
            self.assertEqual((inv["report_exists"], inv["closed_reason"]), (True, "investigation_complete"))

            # An explicitly queried workstream with no cards still gets a (legacy) entry.
            only = metrics.thread_cards(home / "kanban.db", workstream="ws-empty")
            self.assertEqual((only["cards"], only["workstreams"], only["arenas"]), ([], {"ws-empty": _LEGACY_MODE}, []))

    def test_cards_never_create_kanban_trail_or_runs(self):
        from factonio import metrics

        with isolated_hermes_home(fresh=True) as home:
            data_dir = home / "plugin-data"
            client = _api()
            for url in ("/api/plugins/factonio/cards", "/api/plugins/factonio/cards?workstream=ws-x",
                        "/api/plugins/factonio/cards?session_id=s1"):
                r = client.get(url)
                self.assertEqual(r.status_code, 200, r.text)
            body = client.get("/api/plugins/factonio/cards?workstream=ws-x").json()
            self.assertEqual(body["workstreams"], {"ws-x": _LEGACY_MODE})
            self.assertEqual(body["arenas"], [])
            direct = metrics.thread_cards(home / "kanban.db", workstream="ws-y")
            self.assertEqual(direct["workstreams"], {"ws-y": _LEGACY_MODE})
            self.assertFalse((home / "kanban.db").exists())
            self.assertFalse(data_dir.exists())

    def test_cards_api_exposes_workstreams_and_card_modes(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            now_ts = time.time()
            _seed_mode_cards(home / "kanban.db", now_ts, home / "nowhere.md")
            trail.log_decision("start_workstream", workstream="ws-legacy", evidence={"mode": "quick"})
            client = _api()
            body = client.get("/api/plugins/factonio/cards?workstream=ws-legacy").json()
            self.assertEqual(body["workstreams"], {"ws-legacy": {**_LEGACY_MODE, "mode": "quick"}})
            self.assertEqual({c["workstream_mode"] for c in body["cards"]}, {"quick"})
            inv = client.get("/api/plugins/factonio/cards?workstream=ws-inv").json()["workstreams"]["ws-inv"]
            self.assertEqual((inv["mode"], inv["report_exists"]), ("investigate", False))
            self.assertFalse((home / "plugin-data" / "factonio" / "runs").exists())


def _seed_pr_cards(db_path: Path, now_ts: float, cards: list[tuple[str, str, dict | None]]) -> None:
    """``(task_id, workstream, run metadata)`` implement cards; metadata ``repo`` / ``pr_number`` becomes ``card.pr``."""
    with _kanban_conn(db_path) as conn:
        for i, (tid, workstream, meta) in enumerate(cards):
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, body)"
                " VALUES (?, ?, 'factonio', 'done', ?, 'sess_e', ?, ?, 'body')",
                (tid, f"[implement] {tid}", workstream, json.dumps(["factonio:implement"]), now_ts - 1000 + i),
            )
            if meta is not None:
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                    " VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                    (tid, now_ts - 900, now_ts - 800, json.dumps(meta)),
                )


def _write_registry(home: Path, repos: dict | None, settings: dict | None) -> None:
    if repos is not None:
        store = home / "plugin-data" / "factonio" / "repos.json"
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(repos), encoding="utf-8")
    if settings is not None:  # JSON is valid YAML
        cfg = {"plugins": {"entries": {"factonio": {"settings": settings}}}}
        (home / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")


def _append_filler_decisions(db: Path, count: int) -> None:
    """Append ``count`` ``tick`` rows in one transaction (``trail.log_decision`` commits once per row)."""
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        ts = conn.execute("SELECT MAX(ts) FROM decisions").fetchone()[0]
        conn.executemany(
            "INSERT INTO decisions(id, ts, workstream, decision, why) VALUES (?, ?, 'noise', 'tick', ?)",
            [(f"d_{i:012x}", ts, f"filler {i}") for i in range(count)],
        )


class TestWorkstreamEnrichment(unittest.TestCase):
    """Additive ``max_retries`` / ``merged_prs`` on ``thread_cards()`` ``workstreams`` (read-only, fail-closed)."""

    def _merge(self, trail, number, *, workstream="", repo="acme/api", result="merged", **evidence):
        return trail.log_decision("land_change", workstream=workstream, repo_slug=repo, phase="merge",
                                  evidence={"change_id": number, **evidence}, result=result)

    def test_workstream_repos_newest_public_slug_and_read_only(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            db = trail.trail_db_path()
            self.assertEqual(trail.workstream_repos_from_trail(["ws"]), {})
            init_trail_store(absent=True)  # the reads above created none: only Workstream start does
            trail.log_decision("start_workstream", workstream="ws", repo_slug="acme-old")
            trail.log_decision("start_workstream", workstream="ws", repo_slug="acme-api")
            trail.log_decision("start_workstream", workstream="ws", repo_slug="")
            trail.log_decision("start_workstream", workstream="ws-leak", repo_slug="acme-ok")
            trail.log_decision("start_workstream", workstream="ws-leak", repo_slug="acme/holdout-x")
            trail.log_decision("land_change", workstream="ws-merge", repo_slug="acme-api")
            before = db.read_bytes()
            self.assertEqual(trail.workstream_repos_from_trail(["ws", "ws-leak", "ws-merge", "", "ws-none"]),
                             {"ws": "acme-api", "ws-leak": "acme-ok"})
            self.assertEqual(trail.workstream_repos_from_trail(["ws", "ws-leak"], fail_closed=True)["ws-leak"], "[redacted]")
            self.assertEqual(db.read_bytes(), before)
            self.assertEqual(trail.workstream_repos_from_trail([]), {})
            corrupt = home / "corrupt.db"
            corrupt.write_bytes(b"not sqlite" * 50)
            self.assertEqual(trail.workstream_repos_from_trail(["ws"], db_path=corrupt), {})
            self.assertEqual(trail.workstream_repos_from_trail(["ws"], db_path=home), {})
            missing = home / "nope" / "trail.db"
            self.assertEqual(trail.workstream_repos_from_trail(["ws"], db_path=missing), {})
            self.assertFalse(missing.parent.exists())

    def test_merged_prs_match_exclude_dedupe_sort_and_withhold_barrier(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            db = trail.trail_db_path()
            self.assertEqual(trail.merged_prs_from_trail(["ws-a"]), {})
            init_trail_store(absent=True)  # the reads above created none: only Workstream start does
            self._merge(trail, 5, workstream="ws-a")                       # by workstream
            self._merge(trail, 5, workstream="ws-a")                       # duplicate
            self._merge(trail, 5, workstream="ws-a", repo="ACME/api")      # case-insensitive duplicate
            self._merge(trail, 7)                                      # blank workstream, matched by card PR
            self._merge(trail, 7, workstream="ws-a", repo="")              # repo-less duplicate of #7
            self._merge(trail, 8, repo="acme-api")                     # registry slug alias
            self._merge(trail, 3, workstream="ws-a", repo="weird slug", url="https://github.com/acme/web/pull/3")
            self._merge(trail, 4, workstream="ws-a", repo="", url="https://github.com/acme/web/pull/40")
            self._merge(trail, 12, workstream="ws-a", repo="acme/holdout-api")
            self._merge(trail, 13, workstream="ws-a", repo="", url="https://github.com/acme/holdouts/pull/13")
            self._merge(trail, 9, workstream="ws-a", result="refused")
            self._merge(trail, 10, workstream="ws-a", result="queued")
            sup = self._merge(trail, 11, workstream="ws-a")
            trail.log_decision("land_change", workstream="ws-a", repo_slug="acme/api", evidence={"change_id": 11},
                               result="refused", supersedes_id=sup["id"])
            for bad in (True, "6", 0, -1, 6.0, None):
                self._merge(trail, bad, workstream="ws-a")
            self._merge(trail, 20, workstream="ws-b")
            self._merge(trail, 21, repo="acme/other")                  # blank workstream, on no card
            trail.log_decision("land_change", workstream="ws-a", repo_slug="acme/api", evidence=None, result="merged")
            trail.log_decision("change_gate", workstream="ws-a", repo_slug="acme/api", evidence={"pr_number": 30},
                               result="merged")
            before = db.read_bytes()

            out = trail.merged_prs_from_trail(
                ["ws-a", "ws-b", "ws-empty", ""],
                card_prs_by_workstream={"ws-a": [("acme/api", 7), ("Acme/API", 8), ("bad", True), "junk"]},
                repo_aliases={"acme-api": "acme/api", "acme/api": "acme/api"},
            )
            self.assertEqual(out["ws-a"], [
                {"repo": None, "number": 4, "ts": mock.ANY},
                {"repo": None, "number": 12, "ts": mock.ANY},
                {"repo": None, "number": 13, "ts": mock.ANY},
                {"repo": "acme/api", "number": 5, "ts": mock.ANY},
                {"repo": "acme/api", "number": 7, "ts": mock.ANY},
                {"repo": "acme/api", "number": 8, "ts": mock.ANY},
                {"repo": "acme/web", "number": 3, "ts": mock.ANY},
            ])
            self.assertEqual(out["ws-b"], [{"repo": "acme/api", "number": 20, "ts": mock.ANY}])
            self.assertEqual(out["ws-empty"], [])
            self.assertEqual(set(out), {"ws-a", "ws-b", "ws-empty"})
            self.assertNotIn("holdout", json.dumps(out).lower())
            self.assertEqual(db.read_bytes(), before)

            # Without the alias map the slug-only row still matches a card PR via the card repo's slug.
            plain = trail.merged_prs_from_trail(["ws-c"], card_prs_by_workstream={"ws-c": [("acme/api", 8)]})
            self.assertEqual(plain, {"ws-c": [{"repo": None, "number": 8, "ts": mock.ANY}]})
            self.assertEqual(trail.merged_prs_from_trail([]), {})
            corrupt = home / "corrupt.db"
            corrupt.write_bytes(b"not sqlite" * 50)
            self.assertEqual(trail.merged_prs_from_trail(["ws-a"], db_path=corrupt), {})
            missing = home / "nope" / "trail.db"
            self.assertEqual(trail.merged_prs_from_trail(["ws-a"], db_path=missing), {})
            self.assertFalse(missing.parent.exists())

    def test_thread_cards_max_retries_and_merged_prs(self):
        from factonio import metrics, trail

        repos = {
            "acme-api": {"repo": "acme/api", "max_fix_rounds": 5},
            "acme-web": {"repo": "acme/web"},
            "acme-bad": {"repo": "acme/bad", "max_fix_rounds": True},
            "acme-zero": {"repo": "acme/zero", "max_fix_rounds": 0},
            "acme-str": {"repo": "acme/str", "max_fix_rounds": "4"},
        }
        cards = [
            ("t_api", "acme-api-i1", {"repo": "acme/api", "pr_number": 7}),
            ("t_web", "ws-web", None),
            ("t_pref", "acme-web-feature", None),
            ("t_bad", "acme-bad-x", None),
            ("t_zero", "acme-zero-x", None),
            ("t_str", "acme-str-x", None),
            ("t_unreg", "ws-unreg", {"repo": "zzz/unknown", "pr_number": 2}),
            ("t_none", "ws-none", None),
        ]
        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, repos, {"default_max_fix_rounds": 4})
            _seed_pr_cards(home / "kanban.db", time.time(), cards)
            trail.log_decision("start_workstream", workstream="ws-web", repo_slug="acme-web")
            self._merge(trail, 7, repo="acme/api")                     # blank workstream, stored under slug acme-api
            self._merge(trail, 6, workstream="acme-api-i1", result="refused")
            _append_filler_decisions(trail.trail_db_path(), 101)       # push the merge outside /trail's window
            stores = [home / "plugin-data" / "factonio" / "repos.json", home / "config.yaml", trail.trail_db_path(),
                      home / "kanban.db"]
            before = [p.read_bytes() for p in stores]

            ws = metrics.thread_cards(home / "kanban.db", session_id="sess_e")["workstreams"]
            self.assertEqual({t: ws[t]["max_retries"] for t in ws}, {
                "acme-api-i1": 5,        # repos.json override (card PR repo)
                "ws-web": 4,             # config default (start_workstream repo_slug)
                "acme-web-feature": 4,   # config default (workstream prefix)
                "acme-bad-x": None, "acme-zero-x": None, "acme-str-x": None,  # invalid stored values
                "ws-unreg": None, "ws-none": None,                           # unknown / unregistered repo
            })
            self.assertEqual(ws["acme-api-i1"]["merged_prs"], [{"repo": "acme/api", "number": 7, "ts": mock.ANY}])
            self.assertEqual({t for t in ws if ws[t]["merged_prs"]}, {"acme-api-i1"})
            self.assertEqual(ws["ws-web"]["mode"], None)
            self.assertEqual([p.read_bytes() for p in stores], before)
            self.assertFalse((home / "plugin-data" / "factonio" / "runs").exists())

            # Global default when config.yaml sets none, and fail-closed on an invalid default.
            (home / "config.yaml").unlink()
            self.assertEqual(metrics.thread_cards(home / "kanban.db", workstream="ws-web")["workstreams"]["ws-web"]
                             ["max_retries"], 3)
            _write_registry(home, None, {"default_max_fix_rounds": "x"})
            ws = metrics.thread_cards(home / "kanban.db", session_id="sess_e")["workstreams"]
            self.assertEqual((ws["ws-web"]["max_retries"], ws["acme-api-i1"]["max_retries"]), (None, 5))

    def test_cards_api_fail_closed_on_corrupt_stores(self):
        with isolated_hermes_home(fresh=True) as home:
            _seed_pr_cards(home / "kanban.db", time.time(), [("t_api", "acme-api-i1",
                                                              {"repo": "acme/api", "pr_number": 7})])
            data_dir = home / "plugin-data" / "factonio"
            data_dir.mkdir(parents=True)
            (data_dir / "repos.json").write_text("{not json", encoding="utf-8")
            (data_dir / "trail.db").write_bytes(b"not sqlite" * 50)
            (home / "config.yaml").write_text(": : bad yaml [", encoding="utf-8")
            before = sorted((p.name, p.read_bytes()) for p in [*data_dir.iterdir(), home / "config.yaml"])
            client = _api()
            r = client.get("/api/plugins/factonio/cards?workstream=acme-api-i1")
            self.assertEqual(r.status_code, 200, r.text)
            entry = r.json()["workstreams"]["acme-api-i1"]
            self.assertEqual((entry["max_retries"], entry["merged_prs"]), (None, []))
            self.assertEqual(sorted((p.name, p.read_bytes()) for p in [*data_dir.iterdir(), home / "config.yaml"]),
                             before)

    def test_registry_lookup_errors_degrade_to_none(self):
        from unittest import mock

        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, {"acme-api": {"repo": "acme/api", "max_fix_rounds": 5}}, None)
            def cards():
                return metrics.thread_cards(home / "kanban.db", workstream="acme-api-i1")["workstreams"]

            self.assertEqual(cards()["acme-api-i1"]["max_retries"], 5)
            with mock.patch.object(metrics, "list_repos", side_effect=OSError("io")):
                self.assertEqual(cards()["acme-api-i1"]["max_retries"], None)


class TestWorkstreamEnrichmentFailClosed(unittest.TestCase):
    """PR #69 fix round 1: oversized URL PR numbers, corrupt / unreadable config.yaml, explicit null budgets."""

    _CARDS: list[tuple[str, str, dict | None]] = [("t_api", "acme-api-i1", {"repo": "acme/api", "pr_number": 7})]

    def _both(self, home: Path) -> tuple[dict, dict]:
        """``workstreams["acme-api-i1"]`` via ``thread_cards()`` and via HTTP ``GET /cards``."""
        from factonio import metrics

        direct = metrics.thread_cards(home / "kanban.db", workstream="acme-api-i1")["workstreams"]["acme-api-i1"]
        r = _api().get("/api/plugins/factonio/cards?workstream=acme-api-i1")
        self.assertEqual(r.status_code, 200, r.text)
        return direct, r.json()["workstreams"]["acme-api-i1"]

    def test_oversized_url_pr_number_on_unrelated_workstream_never_crashes_cards(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            _seed_pr_cards(home / "kanban.db", time.time(), self._CARDS)
            trail.log_decision("land_change", workstream="other-unrelated-workstream", repo_slug="", phase="merge",
                               result="merged",
                               evidence={"change_id": 7, "url": "https://github.com/acme/api/pull/" + "7" * 4400})
            trail.log_decision("land_change", workstream="acme-api-i1", repo_slug="acme/api", phase="merge",
                               result="merged", evidence={"change_id": 7})
            trail.log_decision("land_change", workstream="ws-other", repo_slug="", phase="merge", result="merged",
                               evidence={"change_id": 9, "url": "https://github.com/acme/web/pull/9"})
            for direct in self._both(home):
                self.assertEqual(direct["merged_prs"], [{"repo": "acme/api", "number": 7, "ts": mock.ANY}])
            out = trail.merged_prs_from_trail(["other-unrelated-workstream", "ws-other"])
            self.assertEqual(out, {"other-unrelated-workstream": [{"repo": None, "number": 7, "ts": mock.ANY}],
                                   "ws-other": [{"repo": "acme/web", "number": 9, "ts": mock.ANY}]})

    def test_corrupt_or_unreadable_config_yaml_fails_closed(self):
        from factonio import trail

        cases = [("invalid yaml", b": : bad yaml ["), ("invalid utf-8", b"\xff\xfe"),
                 ("non-mapping root", b"- a\n- b\n"), ("non-mapping settings", b"plugins: [1]\n"),
                 ("explicit null default", b"plugins: {entries: {factonio: {settings: {default_max_fix_rounds: null}}}}\n"),
                 ("unreadable", None)]
        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            _seed_pr_cards(home / "kanban.db", time.time(), self._CARDS)
            trail.log_decision("start_workstream", workstream="acme-api-i1", repo_slug="acme-api")
            cfg = home / "config.yaml"
            for label, raw in cases:
                with self.subTest(label=label):
                    _write_registry(home, None, {"default_max_fix_rounds": 5})
                    if raw is not None:
                        cfg.write_bytes(raw)
                    elif os.geteuid() == 0:
                        self.skipTest("root bypasses chmod 000")
                    before = cfg.read_bytes()
                    if raw is None:
                        cfg.chmod(0)
                    try:
                        for entry in self._both(home):
                            self.assertIsNone(entry["max_retries"])
                            self.assertEqual(entry["merged_prs"], [])
                    finally:
                        cfg.chmod(0o600)
                    self.assertEqual(cfg.read_bytes(), before)

    # Fix round 2: safe YAML constructors raise ValueError / RecursionError, not only YAMLError.
    _CONSTRUCTOR_FAILURES = [("invalid date", "date: 2026-99-99\n"), ("invalid time", "t: 2026-01-01 25:00:00\n"),
                             ("invalid int", "a: !!int 0x\n"), ("invalid float", "a: !!float abc\n"),
                             ("deep nesting", "[" * 5000 + "]" * 5000 + "\n")]

    def test_yaml_constructor_failures_fail_closed_for_cards(self):
        from factonio.config import config

        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            _seed_pr_cards(home / "kanban.db", time.time(), self._CARDS)
            cfg = home / "config.yaml"
            for label, raw in self._CONSTRUCTOR_FAILURES:
                with self.subTest(label=label):
                    cfg.write_text(raw, encoding="utf-8")
                    self.assertIsNone(config.read_plugin_settings_strict(cfg))
                    self.assertIsNone(config.read_plugin_settings_strict())
                    self.assertIsNone(config.resolve_default_max_retries())
                    for entry in self._both(home):
                        self.assertIsNone(entry["max_retries"])
                    self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

    def test_yaml_constructor_failures_keep_permissive_settings_consumers(self):
        from factonio.config import config

        with isolated_hermes_home(stores=True) as home:
            cfg = home / "config.yaml"
            for label, raw in self._CONSTRUCTOR_FAILURES:
                with self.subTest(label=label):
                    cfg.write_text(raw, encoding="utf-8")
                    self.assertEqual(config.load_settings(use_root=True), config.DEFAULT_SETTINGS)
                    r = _api().get("/api/plugins/factonio/models")
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

    def test_absent_config_yaml_uses_default_and_is_never_created(self):
        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            _seed_pr_cards(home / "kanban.db", time.time(), self._CARDS)
            cfg = home / "config.yaml"
            cfg.unlink(missing_ok=True)
            for entry in self._both(home):
                self.assertEqual(entry["max_retries"], 3)
            self.assertFalse(cfg.exists())
            _write_registry(home, None, {"other": 1})       # valid mapping, key omitted -> default
            for entry in self._both(home):
                self.assertEqual(entry["max_retries"], 3)

    def test_explicit_null_repo_override_fails_closed(self):
        with isolated_hermes_home(stores=True) as home:
            _seed_pr_cards(home / "kanban.db", time.time(), self._CARDS)
            _write_registry(home, {"acme-api": {"repo": "acme/api", "max_fix_rounds": None}},
                            {"default_max_fix_rounds": 4})
            for entry in self._both(home):
                self.assertIsNone(entry["max_retries"])
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            for entry in self._both(home):
                self.assertEqual(entry["max_retries"], 4)


def _write_harness(repo: Path, manifest: object, *, raw: str | None = None) -> None:
    hdir = repo / ".factonio"
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / "verify.md").write_text("# Verify\n\n## Launch\n## Doctor\n## Drive\n## Evidence\n## Cleanup\n",
                                    encoding="utf-8")
    (hdir / "harness.json").write_text(raw if raw is not None else json.dumps(manifest), encoding="utf-8")


_HOOKS = [
    {"name": "unit", "kind": "custom", "command": "true"},
    {"name": "lint", "kind": "custom", "command": "true", "optional": True},
    {"name": "inv", "kind": "formal_spec", "command": "true", "covers": ["src/**"], "sync_commit": "ab" * 20,
     "bounds": "model of src/ request handling", "mutation_proof": {"command": "false"}},
    {"name": "shots", "kind": "visual_diff", "command": "true", "baseline_paths": ["docs/images/*.png"]},
    {"name": "loose", "kind": "visual_diff", "command": "true", "optional": True, "baseline_paths": ["a.png"],
     "frozen_baseline": False},
    {"name": "nobase", "kind": "visual_diff", "command": "true"},
]


class TestHarnessSummary(unittest.TestCase):
    _ABSENT = {"present": False, "mode": "absent", "required_hooks": 0, "optional_hooks": 0, "invariant_hooks": 0,
               "formal_spec_hooks": 0, "visual_diff_hooks": 0, "frozen_visual_hooks": 0, "has_manifest_error": False}

    def test_summary_shapes_and_malformed_manifests(self):
        from factonio.harness import summarize_harness_readonly

        with isolated_hermes_home(stores=True) as home:
            for bad in (None, "", "   ", str(home / "missing"), home / "file.txt"):
                if isinstance(bad, Path):
                    bad.write_text("x", encoding="utf-8")
                with self.subTest(path=bad):
                    self.assertEqual(summarize_harness_readonly(bad), self._ABSENT)
            bare = home / "bare"
            bare.mkdir()
            self.assertEqual(summarize_harness_readonly(bare), self._ABSENT)

            repo = home / "repo"
            _write_harness(repo, {"schema_version": 3, "hooks": _HOOKS})
            self.assertEqual(summarize_harness_readonly(repo), {
                "present": True, "mode": "full", "required_hooks": 4, "optional_hooks": 2, "invariant_hooks": 1,
                "formal_spec_hooks": 1, "visual_diff_hooks": 3, "frozen_visual_hooks": 1, "has_manifest_error": False,
            })
            for label, manifest, raw in (
                ("invalid json", None, "{not json"),
                ("non-object", ["x"], None),
                ("schema_version", {"schema_version": 5, "hooks": []}, None),
                ("deprecated schema v1", {"schema_version": 1, "hooks": [_HOOKS[0]]}, None),
                ("deprecated invariant kind", {"schema_version": 3, "hooks": [
                    {"name": "old", "kind": "invariant", "command": "true"}]}, None),
                ("unknown kind", {"schema_version": 3, "hooks": [{"name": "x", "kind": "bogus", "command": "true"}]},
                 None),
                ("bool schema", {"schema_version": True, "hooks": []}, None),
                ("hooks not list", {"schema_version": 3, "hooks": "x"}, None),
                ("hooks null", {"schema_version": 3, "hooks": None}, None),
                ("hook not object", {"schema_version": 3, "hooks": [1, _HOOKS[0]]}, None),
            ):
                with self.subTest(label=label):
                    _write_harness(repo, manifest, raw=raw)
                    out = summarize_harness_readonly(repo)
                    self.assertTrue(out["has_manifest_error"])
                    self.assertEqual(set(out), set(self._ABSENT))
            _write_harness(repo, {"schema_version": 3})
            self.assertEqual(summarize_harness_readonly(repo)["has_manifest_error"], False)
            _write_harness(repo, {"schema_version": 3, "hooks": [_HOOKS[1]]})
            out = summarize_harness_readonly(repo)
            self.assertEqual((out["required_hooks"], out["optional_hooks"], out["has_manifest_error"]), (0, 1, False))

            only_md = home / "only-md"
            (only_md / ".factonio").mkdir(parents=True)
            (only_md / ".factonio" / "verify.md").write_text("# Verify\n", encoding="utf-8")
            self.assertEqual(summarize_harness_readonly(only_md)["mode"], "verify_md_only")

    def test_summary_runs_no_subprocess_and_touches_no_git_index(self):
        import subprocess
        from unittest import mock

        from factonio.harness import summarize_harness_readonly

        def boom(*a, **k):
            raise AssertionError("subprocess spawned")

        with isolated_hermes_home(stores=True) as home:
            repo = home / "repo"
            (repo / ".git").mkdir(parents=True)
            _write_harness(repo, {"schema_version": 3, "hooks": _HOOKS})
            with mock.patch.object(subprocess, "run", boom), mock.patch.object(subprocess, "Popen", boom), \
                    mock.patch.object(subprocess, "check_output", boom):
                self.assertTrue(summarize_harness_readonly(repo)["present"])
                self.assertTrue(summarize_harness_readonly(PLUGIN_ROOT)["present"])
            self.assertEqual(sorted(p.name for p in (repo / ".git").iterdir()), [])

    def test_repo_own_harness_is_summarized(self):
        from factonio.harness import summarize_harness_readonly

        out = summarize_harness_readonly(PLUGIN_ROOT)
        self.assertEqual((out["present"], out["mode"], out["has_manifest_error"]), (True, "full", False))
        self.assertGreaterEqual(out["required_hooks"], 1)

    def test_repos_api_exposes_harness_and_patch_rejects_it(self):
        import subprocess
        from unittest import mock

        from factonio.repos import add_repo

        def boom(*a, **k):
            raise AssertionError("subprocess spawned")

        with isolated_hermes_home(stores=True) as home:
            good = home / "dev" / "good"
            (good / ".git").mkdir(parents=True)
            _write_harness(good, {"schema_version": 3, "hooks": _HOOKS})
            bad = home / "dev" / "bad"
            (bad / ".git").mkdir(parents=True)
            _write_harness(bad, None, raw="{oops")
            plain = home / "dev" / "plain"
            (plain / ".git").mkdir(parents=True)
            nullhooks = home / "dev" / "nullhooks"
            (nullhooks / ".git").mkdir(parents=True)
            _write_harness(nullhooks, {"schema_version": 3, "hooks": None})
            for spec, path in (("acme/good", good), ("acme/bad", bad), ("acme/plain", plain),
                               ("acme/nullhooks", nullhooks)):
                add_repo(spec, local_path=str(path), clone=False, inspect_remote=False)
            api = _load_plugin_api()
            client = _client(api)
            base = "/api/plugins/factonio"
            no_claude = {"claude_bin": None, "available": False}
            mod = api._config
            with mock.patch.object(mod, "detect_claude_design_support", return_value=no_claude), \
                    mock.patch.object(subprocess, "run", boom), mock.patch.object(subprocess, "Popen", boom):
                r = client.get(f"{base}/repos")
                self.assertEqual(r.status_code, 200, r.text)
                by_slug = {item["slug"]: item["harness"] for item in r.json()["repos"]}
            self.assertEqual(by_slug["acme-good"]["frozen_visual_hooks"], 1)
            self.assertEqual(by_slug["acme-good"]["required_hooks"], 4)
            self.assertTrue(by_slug["acme-bad"]["has_manifest_error"])
            self.assertEqual((by_slug["acme-nullhooks"]["present"], by_slug["acme-nullhooks"]["has_manifest_error"]),
                             (True, True))
            self.assertEqual(by_slug["acme-plain"], TestHarnessSummary._ABSENT)
            for repo in (good, bad, plain):
                self.assertEqual(list((repo / ".git").iterdir()), [])

            store = home / "plugin-data" / "factonio" / "repos.json"
            before = store.read_bytes()
            for payload in ({"harness": {"present": True}}, {"merge_policy": "ask", "harness": None}):
                r = client.patch(f"{base}/repos/acme-good", json={**payload, "confirmed": True})
                self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(store.read_bytes(), before)
            with mock.patch.object(mod, "detect_claude_design_support", return_value=no_claude):
                r = client.patch(f"{base}/repos/acme-good", json={"confirmed": True, "merge_policy": "ask"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["repo"]["harness"]["required_hooks"], 4)


def _seed_arena_cards(db_path: Path, now_ts: float, bodies: dict[str, str], workstream: str = "ws-arena") -> None:
    with _kanban_conn(db_path) as conn:
        for i, (tid, body) in enumerate(bodies.items()):
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, body)"
                " VALUES (?, ?, 'factonio', 'running', ?, 'sess_a', ?, ?, ?)",
                (tid, f"[define] Arena card {i}", workstream, json.dumps(["factonio:define"]), now_ts - 100 + i, body),
            )


def _write_arena_manifest(home: Path, workstream: str, arena_id: str, manifest: object, *, raw: str | None = None) -> None:
    adir = home / "plugin-data" / "factonio" / "runs" / workstream / "arena" / arena_id
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "manifest.json").write_text(raw if raw is not None else json.dumps(manifest), encoding="utf-8")


def _arena_stamp(aid: str, role: str, target: str, vendor: str, slot: str | None = None) -> str:
    slot_part = f", slot=`{slot}`" if slot else ""
    return f"## Card\n- Arena: `{aid}` (role=`{role}`, target=`{target}`{slot_part}, vendor=`{vendor}`)\n"


class TestArenaInformationBarrierApi(unittest.TestCase):
    def test_cards_never_leak_holdout_in_any_arena_field(self):
        with isolated_hermes_home(stores=True) as home:
            aid = "ar_1111111111"
            _seed_arena_cards(home / "kanban.db", time.time(), {
                "t_a1": _arena_stamp(aid, "candidate", "define", "holdout-vendor", slot="c1-holdout-slot"),
                "t_a2": _arena_stamp(aid, "candidate", "define", "openai", slot="c2-openai"),
                "t_a3": _arena_stamp(aid, "judge", "define", "google/holdout/v"),
                "t_a4": _arena_stamp("ar_2222222222", "holdout", "holdout/x", "openai"),
                "t_a5": _arena_stamp("ar_2222222222", "reviewer", "build", "openai"),
            })
            _write_arena_manifest(home, "ws-arena", aid, {
                "arena_id": aid, "workstream": "ws-arena", "repo": "acme/holdout/repo", "target": "define",
                "title": "Copy holdout/scenario-1.md", "created_at_ns": 2,
                "candidates": [
                    {"slot": "c1-holdout-slot", "vendor": "holdout-vendor", "model": "holdout/model", "task_id": "t_a1"},
                    {"slot": "c2-openai", "vendor": "openai", "model": "gpt", "task_id": "t_a2"},
                    {"slot": "c3", "vendor": "x", "task_id": "t_holdout_gone"},
                ],
                "judge": {"task_id": "t_a3", "vendor": "holdout-judge", "model": "holdout/judge-model"},
            })
            for bad_id, manifest in (
                ("ar_3333333333", {"workstream": "holdout/ws", "target": "define"}),
                ("ar_4444444444", {"workstream": "other-ws", "target": "define"}),
                ("ar_5555555555", {"workstream": "ws-arena", "target": "holdout"}),
                ("ar_6666666666", {"workstream": "ws-arena", "target": "build"}),
            ):
                _write_arena_manifest(home, "ws-arena", bad_id, {"arena_id": bad_id, "created_at_ns": 1, **manifest})

            r = _api().get("/api/plugins/factonio/cards?workstream=ws-arena")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("holdout", r.text.lower())
            body = r.json()
            self.assertEqual([a["arena_id"] for a in body["arenas"]], [aid])
            arena = body["arenas"][0]
            self.assertEqual((arena["workstream"], arena["repo"], arena["target"], arena["title"]),
                             ("ws-arena", None, "define", None))
            self.assertEqual([{k: c[k] for k in ("slot", "vendor", "model", "task_id")} for c in arena["candidates"]], [
                {"slot": None, "vendor": None, "model": None, "task_id": "t_a1"},
                {"slot": "c2-openai", "vendor": "openai", "model": "gpt", "task_id": "t_a2"},
                {"slot": "c3", "vendor": "x", "model": None, "task_id": None},
            ])
            self.assertEqual((arena["judge"]["task_id"], arena["judge"]["vendor"], arena["judge"]["model"]),
                             ("t_a3", None, None))
            keys = ("arena_id", "arena_role", "arena_slot", "arena_vendor", "arena_target")
            by_id = {c["id"]: {k: c[k] for k in keys} for c in body["cards"]}
            self.assertEqual(by_id, {
                "t_a1": {"arena_id": aid, "arena_role": "candidate", "arena_slot": None, "arena_vendor": None,
                         "arena_target": "define"},
                "t_a2": {"arena_id": aid, "arena_role": "candidate", "arena_slot": "c2-openai", "arena_vendor": "openai",
                         "arena_target": "define"},
                "t_a3": {"arena_id": aid, "arena_role": "judge", "arena_slot": None, "arena_vendor": None,
                         "arena_target": "define"},
                "t_a4": {"arena_id": "ar_2222222222", "arena_role": None, "arena_slot": None, "arena_vendor": "openai",
                         "arena_target": None},
                "t_a5": {"arena_id": "ar_2222222222", "arena_role": None, "arena_slot": None, "arena_vendor": "openai",
                         "arena_target": None},
            })

    def test_cards_skip_non_finite_arena_timestamp_and_keep_valid_sibling(self):
        from factonio.arena.arena import _created_ns

        self.assertEqual(_created_ns({"created_at_ns": float("inf")}), 0)
        self.assertEqual(_created_ns({"created_at_ns": float("nan"), "created_at": 3}), 3_000_000_000)
        self.assertEqual(_created_ns({"created_at_ns": True}), 0)
        with isolated_hermes_home(stores=True) as home:
            _seed_arena_cards(home / "kanban.db", time.time(), {"t_c1": "plain body"})
            good = {"arena_id": "ar_aaaaaaaaaa", "workstream": "ws-arena", "target": "define", "title": "Good",
                    "created_at_ns": 5_000_000_000, "candidates": []}
            _write_arena_manifest(home, "ws-arena", "ar_aaaaaaaaaa", good)
            _write_arena_manifest(home, "ws-arena", "ar_bbbbbbbbbb", None, raw=(
                '{"arena_id": "ar_bbbbbbbbbb", "workstream": "ws-arena", "target": "define", "created_at_ns": 1e309}'))
            _write_arena_manifest(home, "ws-arena", "ar_cccccccccc", None, raw=(
                '{"arena_id": "ar_cccccccccc", "workstream": "ws-arena", "target": "define", "created_at": -1e309}'))
            r = _api().get("/api/plugins/factonio/cards?workstream=ws-arena")
            self.assertEqual(r.status_code, 200, r.text)
            arenas = r.json()["arenas"]
            self.assertEqual([(a["arena_id"], a["title"], a["created_at"]) for a in arenas], [("ar_aaaaaaaaaa", "Good", 5)])

    def test_cards_judge_cross_vendor_is_strict_bool_or_null(self):
        cases = (
            ('"/runs/probe-ws/holdout/private-scenario.md"', None),
            ('{"nested": "holdout/secret.md"}', None),
            ('["holdout/a.md"]', None),
            ("1e309", None),
            ("1", None),
            ('"true"', None),
            ("true", True),
            ("false", False),
            ("null", None),
        )
        with isolated_hermes_home(stores=True) as home:
            aid = "ar_dddddddddd"
            _seed_arena_cards(home / "kanban.db", time.time(), {
                "t_j1": _arena_stamp(aid, "judge", "define", "google"),
            }, workstream="ws-cv")
            for raw_cv, expected in cases:
                with self.subTest(cross_vendor=raw_cv):
                    _write_arena_manifest(home, "ws-cv", aid, None, raw=(
                        '{"arena_id": "ar_dddddddddd", "workstream": "ws-cv", "target": "define", "created_at_ns": 7,'
                        ' "candidates": [], "judge": {"task_id": "t_j1", "vendor": "google", "model": "gemini",'
                        f' "cross_vendor": {raw_cv}}}}}'))
                    r = _api().get("/api/plugins/factonio/cards?workstream=ws-cv")
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertNotIn("holdout", r.text.lower())
                    judge = r.json()["arenas"][0]["judge"]
                    self.assertEqual(judge, {"task_id": "t_j1", "status": "running", "vendor": "google",
                                             "model": "gemini", "cross_vendor": expected})
                    self.assertIs(type(judge["cross_vendor"]), type(expected))

    def test_cards_arena_fields_reject_non_string_manifest_values(self):
        with isolated_hermes_home(stores=True) as home:
            aid = "ar_eeeeeeeeee"
            _seed_arena_cards(home / "kanban.db", time.time(), {
                "t_c1": _arena_stamp(aid, "candidate", "define", "openai", slot="c1"),
                "t_j1": _arena_stamp(aid, "judge", "define", "google"),
            }, workstream="ws-typed")
            _write_arena_manifest(home, "ws-typed", aid, None, raw=(
                '{"arena_id": "ar_eeeeeeeeee", "workstream": "ws-typed", "target": "define", "created_at_ns": 9e9,'
                ' "repo": {"p": "holdout/r"}, "title": 1e309,'
                ' "candidates": [{"slot": ["holdout"], "vendor": 1e309, "model": {"x": "holdout/m"}, "task_id": "t_c1"}],'
                ' "judge": {"task_id": "t_j1", "vendor": ["holdout/v"], "label": 1e309, "cross_vendor": true}}'))
            r = _api().get("/api/plugins/factonio/cards?workstream=ws-typed")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("holdout", r.text.lower())
            arena = r.json()["arenas"][0]
            self.assertEqual((arena["repo"], arena["title"], arena["created_at"]), (None, None, 9))
            self.assertEqual(arena["candidates"], [{"slot": None, "vendor": None, "model": None, "task_id": "t_c1",
                                                    "status": "running", "artifact_ready": False}])
            self.assertEqual(arena["judge"], {"task_id": "t_j1", "status": "running", "vendor": None, "model": None,
                                              "cross_vendor": True})
            for key in ("ready_for_synthesis", "synthesized", "canonical_artifact_exists"):
                self.assertIs(type(arena[key]), bool)
            self.assertTrue(all(isinstance(a, str) for a in arena["advisories"]))


class TestTrailInformationBarrierApi(unittest.TestCase):
    def test_trail_list_and_detail_scrub_holdout_keys_paths_counts_and_text(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            leak = trail.log_decision(
                "arena_synthesis", workstream="ws-t", phase="define", actor="judge",
                why="Judge read holdout/scenario-1.md before synthesis",
                result="merged spec; see runs/ws-t/holdout/",
                evidence={
                    "holdout_path": "/runs/ws-t/holdout", "holdout_files": 3, "HoldOut_Count": 2,
                    "kind": "define", "winner": "c1",
                    "nested": {"note": "copied holdout/b.md", "items": ["ok", "x/holdout/b", 7],
                               "holdout_dir": "/x"},
                },
            )
            normal = trail.log_decision("merge", workstream="ws-t", phase="merge", actor="orchestrator", why="CI green",
                                        evidence={"pr": 7, "checks": ["unit", "lint"]})
            client = _api()
            base = "/api/plugins/factonio"
            listing = client.get(f"{base}/trail?workstream=ws-t")
            detail = client.get(f"{base}/trail/{leak['id']}")
            for r in (listing, detail):
                self.assertEqual(r.status_code, 200, r.text)
                self.assertNotIn("holdout", r.text.lower())
                self.assertNotIn("scenario-1", r.text)
            row = detail.json()["decision"]
            self.assertEqual(row["evidence"], {"kind": "define", "winner": "c1",
                                               "nested": {"note": "[redacted]", "items": ["ok", "[redacted]", 7]}})
            self.assertEqual((row["why"], row["result"], row["decision"], row["workstream"]),
                             ("[redacted]", "[redacted]", "arena_synthesis", "ws-t"))
            by_id = {d["id"]: d for d in listing.json()["decisions"]}
            self.assertEqual(by_id[leak["id"]], row)
            self.assertEqual(by_id[normal["id"]], trail.get_decision(normal["id"]))
            self.assertEqual(client.get(f"{base}/trail/{normal['id']}").json()["decision"],
                             trail.get_decision(normal["id"]))


# --- Interactive control-plane API (publish-pr, report, harness audit, panel/arena evaluate) -------

_CP = "/api/plugins/factonio"
_SHA = "ab" * 20


def _cp_register(home: Path, *, git_repo: bool = False) -> Path:
    from tests._repo_fixtures import _register

    _fresh_kanban(home / "kanban.db")
    return _register(home, git_repo=git_repo)


def _cp_complete(task_id: str, verdict, **meta) -> None:
    from tests._repo_fixtures import _complete

    _complete(task_id, verdict, **meta)


def _trail_rows(decision: str) -> list[dict]:
    from factonio.trail import query_decisions

    return [r for r in query_decisions(limit=1000) if r["decision"] == decision]


class TestLocalBranchVerificationStatus(unittest.TestCase):
    def test_metadata_prefill_is_scrubbed(self):
        from factonio.metrics import _local_target_from_metadata

        base = {"branch": "feat/y", "head_sha": _SHA, "repo": "acme/svc"}
        got = _local_target_from_metadata({**base, "pr_title": "Add y", "pr_body": "## Why\ny"})
        self.assertEqual((got["pr_title"], got["pr_body"]), ("Add y", "## Why\ny"))
        for title, body in (("", "  "), (7, ["x"]), ("see holdout/s1.md", "copied hold-out/x"), (None, None)):
            with self.subTest(title=title):
                got = _local_target_from_metadata({**base, "pr_title": title, "pr_body": body})
                self.assertNotIn("pr_title", got)
                self.assertNotIn("pr_body", got)

    def test_standard_pair_states(self):
        from factonio.metrics import local_branch_verification_status as status
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            missing = status(home / "nope.db", repo="acme/svc", branch="feat/x", head_sha=_SHA)
            self.assertEqual((missing["verified"], missing["mode"]), (False, "none"))
            self.assertFalse((home / "nope.db").exists())
            _cp_register(home)
            self.assertFalse(status(db, repo="acme/svc", branch="feat/x", head_sha=_SHA)["verified"])
            pair = spawn_verification_pair("acme/svc", "ws-loc", branch="feat/x", head_sha=_SHA)
            pending = status(db, repo="acme/svc", branch="feat/x", head_sha=_SHA)
            self.assertEqual((pending["verified"], pending["mode"], pending["consensus"]), (False, "standard", "pending"))
            self.assertEqual(len(pending["lanes"]), 2)
            _cp_complete(pair["verify_code_task_id"], "pass")
            _cp_complete(pair["verify_behavior_task_id"], None)
            self.assertFalse(status(db, repo="acme/svc", branch="feat/x", head_sha=_SHA)["verified"],
                             "a done card without an explicit verdict never counts as a pass")
            again = spawn_verification_pair("acme/svc", "ws-loc", branch="feat/x", head_sha=_SHA)
            _cp_complete(again["verify_code_task_id"], "pass")
            _cp_complete(again["verify_behavior_task_id"], "pass")
            self.assertFalse(status(db, repo="acme/svc", branch="feat/x", head_sha=_SHA)["verified"])

        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _cp_register(home)
            pair = spawn_verification_pair("acme/svc", "ws-loc", branch="feat/x", head_sha=_SHA)
            _cp_complete(pair["verify_code_task_id"], "pass")
            _cp_complete(pair["verify_behavior_task_id"], "pass")
            ok = status(db, repo="acme/svc", branch="feat/x", head_sha=_SHA.upper())
            self.assertEqual((ok["verified"], ok["mode"], ok["consensus"], ok["base_branch"]),
                             (True, "standard", "pass", "main"))
            self.assertTrue(status(db, repo="ACME/svc", branch="feat/x", head_sha=_SHA, workstream="ws-loc")["verified"])
            for kwargs in ({"head_sha": "cd" * 20}, {"branch": "feat/x2"}, {"repo": "acme/other"},
                           {"workstream": "ws-other"}, {"head_sha": _SHA[:12]}):
                with self.subTest(kwargs=kwargs):
                    args = {"repo": "acme/svc", "branch": "feat/x", "head_sha": _SHA, **kwargs}
                    self.assertFalse(status(db, **args)["verified"])
            reject = spawn_verification_pair("acme/svc", "ws-loc", branch="feat/x", head_sha=_SHA)
            _cp_complete(reject["verify_behavior_task_id"], "reject", findings=["boom"])
            rej = status(db, repo="acme/svc", branch="feat/x", head_sha=_SHA)
            self.assertEqual((rej["verified"], rej["consensus"]), (False, "reject"))

    def test_panel_round(self):
        from factonio.metrics import local_branch_verification_status as status
        from factonio.orchestrator import spawn_verification_pair
        from tests._repo_fixtures import TWO_VENDORS

        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _cp_register(home)
            loc = spawn_verification_pair("acme/svc", "ws-p", branch="feat/p", head_sha=_SHA, rigor="high",
                                          panel_models=TWO_VENDORS)
            lanes = loc["panel"]["lanes"]
            for lane in lanes[:1]:
                _cp_complete(lane["verify_code_task_id"], "pass")
                _cp_complete(lane["verify_behavior_task_id"], "pass")
            partial = status(db, repo="acme/svc", branch="feat/p", head_sha=_SHA)
            self.assertEqual((partial["verified"], partial["mode"], partial["consensus"]), (False, "panel", "pending"))
            self.assertEqual(partial["panel_id"], loc["panel"]["panel_id"])
            for lane in lanes[1:]:
                _cp_complete(lane["verify_code_task_id"], "pass")
                _cp_complete(lane["verify_behavior_task_id"], "pass")
            ok = status(db, repo="acme/svc", branch="feat/p", head_sha=_SHA)
            self.assertEqual((ok["verified"], ok["consensus"], len(ok["lanes"])), (True, "pass", 4))
            # Archiving a spawned lane shrinks the panel: the recorded roster makes it fail closed.
            from hermes_cli.kanban_db_connect import connect_closing

            with connect_closing(db_path=db) as conn:
                conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (lanes[1]["verify_code_task_id"],))
                conn.commit()
            shrunk = status(db, repo="acme/svc", branch="feat/p", head_sha=_SHA)
            self.assertEqual((shrunk["verified"], shrunk["consensus"]), (False, "inconclusive"))


class TestPublishPrApi(unittest.TestCase):
    OK = {"repo": "acme/svc", "branch": "feat/x", "expected_head_sha": _SHA, "title": "Add x", "confirmed": True}

    def _verified(self, home: Path, sha: str = _SHA) -> None:
        from factonio.orchestrator import spawn_verification_pair

        pair = spawn_verification_pair("acme/svc", "ws-pub", branch="feat/x", head_sha=sha)
        _cp_complete(pair["verify_code_task_id"], "pass")
        _cp_complete(pair["verify_behavior_task_id"], "pass")

    def test_strict_validation_and_unregistered(self):
        from unittest import mock

        with isolated_hermes_home(stores=True) as home:
            _cp_register(home)
            mod = _load_plugin_api()
            client = _client(mod)
            bad = [
                None, [], "x",
                {**self.OK, "confirmed": False}, {**self.OK, "confirmed": "true"}, {**self.OK, "confirmed": 1},
                {k: v for k, v in self.OK.items() if k != "confirmed"},
                {**self.OK, "body_file": "/etc/passwd"}, {**self.OK, "remote": "evil"}, {**self.OK, "actor": "human"},
                {**self.OK, "expected_head_sha": _SHA[:12]}, {**self.OK, "expected_head_sha": "g" * 40},
                {**self.OK, "expected_head_sha": _SHA + "0"}, {**self.OK, "expected_head_sha": 7},
                {**self.OK, "title": ""}, {**self.OK, "title": "   "}, {**self.OK, "title": "a\nb"},
                {**self.OK, "title": None}, {**self.OK, "branch": True}, {**self.OK, "branch": 12},
                {**self.OK, "branch": {"x": 1}}, {**self.OK, "repo": ["acme/svc"]}, {**self.OK, "draft": "true"},
                {**self.OK, "draft": 1}, {**self.OK, "draft": None}, {**self.OK, "body": 5},
                {**self.OK, "body": "x\x00"}, {**self.OK, "base_branch": False}, {**self.OK, "workstream": "../ws"},
                {**self.OK, "workstream": "ws/a"}, {**self.OK, "card_id": 3},
            ]
            with mock.patch.object(mod._repos, "publish_pr", side_effect=AssertionError("must not publish")):
                for payload in bad:
                    with self.subTest(payload=payload):
                        r = client.post(f"{_CP}/publish-change", json=payload)
                        self.assertEqual(r.status_code, 422, r.text)
                r = client.post(f"{_CP}/publish-change", json={**self.OK, "repo": "acme/unknown"})
                self.assertEqual(r.status_code, 404, r.text)
            self.assertEqual(_trail_rows("publish_change"), [])

    def test_unverified_refuses_without_git_or_gh(self):
        import subprocess as sp
        from unittest import mock

        with isolated_hermes_home(stores=True) as home:
            _cp_register(home)
            mod = _load_plugin_api()
            client = _client(mod)
            with mock.patch.object(mod._repos, "publish_pr", side_effect=AssertionError("must not publish")), \
                    mock.patch.object(sp, "run", side_effect=AssertionError("no subprocess")), \
                    mock.patch.object(sp, "Popen", side_effect=AssertionError("no subprocess")):
                r = client.post(f"{_CP}/publish-change", json=self.OK)
            self.assertEqual(r.status_code, 409, r.text)
            detail = r.json()["detail"]
            self.assertEqual({k: detail[k] for k in ("ok", "published", "pushed", "created", "refused")},
                             {"ok": False, "published": False, "pushed": False, "created": False, "refused": True})
            self.assertFalse(detail["verification"]["verified"])
            rows = _trail_rows("publish_change")
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["actor"], rows[0]["result"], rows[0]["phase"]), ("human", "refused", "publish"))
            self.assertEqual(rows[0]["evidence"]["expected_head_sha"], _SHA)
            self.assertFalse(rows[0]["evidence"]["gate"]["pushed"])

            self._verified(home)
            with mock.patch.object(mod._repos, "publish_pr", side_effect=AssertionError("must not publish")):
                drifted = client.post(f"{_CP}/publish-change", json={**self.OK, "expected_head_sha": "cd" * 20})
                wrong_base = client.post(f"{_CP}/publish-change", json={**self.OK, "base_branch": "develop"})
            self.assertEqual((drifted.status_code, wrong_base.status_code), (409, 409))
            self.assertEqual(len(_trail_rows("publish_change")), 3)

    def test_verified_publish_maps_outcomes(self):
        from unittest import mock

        with isolated_hermes_home(stores=True) as home:
            _cp_register(home)
            self._verified(home)
            mod = _load_plugin_api()
            client = _client(mod)
            published = {"ok": True, "published": True, "refused": False, "pr_number": 12,
                         "url": "https://github.com/acme/svc/pull/12", "head_sha": _SHA}
            with mock.patch.object(mod._repos, "publish_pr", return_value=published) as pub:
                r = client.post(f"{_CP}/publish-change", json={**self.OK, "expected_head_sha": _SHA.upper(),
                                                           "body": "## Why\nx", "draft": True, "workstream": "ws-pub"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["pr_number"], r.json()["verification"]["mode"]), (12, "standard"))
            args, kwargs = pub.call_args
            self.assertEqual(args, ("acme/svc", "feat/x"))
            self.assertEqual(
                {k: kwargs[k] for k in ("expected_head_sha", "remote", "actor", "base_branch", "draft", "body", "workstream")},
                {"expected_head_sha": _SHA, "remote": "origin", "actor": "human", "base_branch": "main",
                 "draft": True, "body": "## Why\nx", "workstream": "ws-pub"},
            )
            self.assertNotIn("body_file", kwargs)
            for res, code in (({"ok": False, "refused": True, "error": "HEAD drift"}, 409),
                              ({"ok": False, "refused": False, "pushed": True, "error": "gh pr create failed"}, 502)):
                with self.subTest(code=code), mock.patch.object(mod._repos, "publish_pr", return_value=res):
                    self.assertEqual(client.post(f"{_CP}/publish-change", json=self.OK).status_code, code)

    def test_real_head_drift_is_refused_before_push(self):
        from tests._repo_fixtures import _git, _git_env

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = _cp_register(home, git_repo=True)
            _git(repo, "checkout", "-q", "-b", "feat/x")
            (repo / "new.txt").write_text("x\n", encoding="utf-8")
            _git(repo, "add", "new.txt")
            _git(repo, "commit", "-q", "-m", "feat")
            head = _git(repo, "rev-parse", "HEAD")
            self._verified(home, sha=head)
            (repo / "new.txt").write_text("y\n", encoding="utf-8")
            _git(repo, "commit", "-q", "-am", "moved after verification")
            client = _api()
            r = client.post(f"{_CP}/publish-change", json={**self.OK, "expected_head_sha": head})
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("drift", r.json()["detail"]["error"].lower())
            self.assertFalse(r.json()["detail"]["pushed"])
            self.assertIs(r.json()["detail"]["ok"], False)
            self.assertIs(r.json()["detail"]["refused"], True)
            row = _trail_rows("publish_change")[0]
            self.assertEqual((row["actor"], row["result"]), ("human", "refused"))


class TestInvestigationReportApi(unittest.TestCase):
    def _runs(self, home: Path) -> Path:
        return home / "plugin-data" / "factonio" / "runs"

    def test_absent_present_truncated_and_scrubbed(self):
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            r = client.get(f"{_CP}/workstreams/ws-inv/report")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json(), {"ok": True, "exists": False, "workstream": "ws-inv", "filename": "investigation.md",
                                        "content": None, "updated_at": None, "size_bytes": 0, "truncated": False,
                                        "redacted": False})
            self.assertFalse(self._runs(home).exists(), "the viewer never creates runs/ directories")
            run = self._runs(home) / "ws-inv"
            run.mkdir(parents=True)
            (run / "investigation.md").write_text("# Findings\n\nSlow query in `db.py`.\n", encoding="utf-8")
            body = client.get(f"{_CP}/workstreams/ws-inv/report").json()
            self.assertEqual((body["exists"], body["content"], body["truncated"], body["redacted"]),
                             (True, "# Findings\n\nSlow query in `db.py`.\n", False, False))
            self.assertTrue(body["updated_at"].endswith("Z"))
            self.assertEqual(body["size_bytes"], len("# Findings\n\nSlow query in `db.py`.\n"))
            # Mixed-case workstreams resolve to the same safe run directory the orchestrator writes.
            self.assertEqual(client.get(f"{_CP}/workstreams/WS-Inv/report").json()["content"], body["content"])
            (run / "investigation.md").write_text("ok line\nsee holdout/scenario-1.md\nend\n", encoding="utf-8")
            scrubbed = client.get(f"{_CP}/workstreams/ws-inv/report")
            self.assertNotIn("holdout", scrubbed.text.lower())
            self.assertNotIn("scenario-1", scrubbed.text)
            self.assertEqual((scrubbed.json()["content"], scrubbed.json()["redacted"]), ("ok line\n[redacted]\nend\n", True))
            (run / "investigation.md").write_text("a hol\ndout/x\n", encoding="utf-8")
            self.assertEqual(client.get(f"{_CP}/workstreams/ws-inv/report").json()["content"], "[redacted]")
            big = "x" * (256 * 1024 + 10)
            (run / "investigation.md").write_text(big, encoding="utf-8")
            capped = client.get(f"{_CP}/workstreams/ws-inv/report").json()
            self.assertEqual((capped["content"], capped["truncated"], capped["redacted"], capped["size_bytes"]),
                             ("[redacted]", True, True, len(big)))
            for resp in (r, scrubbed, client.get(f"{_CP}/workstreams/ws-inv/report")):
                self.assertNotIn(str(home), resp.text)
            (run / "investigation.md").write_bytes(b"PK\x00\x01binary")
            self.assertEqual(client.get(f"{_CP}/workstreams/ws-inv/report").status_code, 422)

    def test_workstream_validation_and_confinement(self):
        import os as _os

        with isolated_hermes_home(stores=True) as home:
            client = _api()
            for workstream in ("..", ".hidden", "-x", "a..b", "holdout", "ws-holdout-1", "a%00b", "a%0Ab", "a b",
                           "x" * 129, "%2E%2E", "ws%5Cx", "ws~1"):
                with self.subTest(workstream=workstream):
                    r = client.get(f"{_CP}/workstreams/{workstream}/report")
                    self.assertIn(r.status_code, (404, 422), r.text)
                    self.assertNotEqual(r.status_code, 200)
            self.assertEqual(client.get(f"{_CP}/workstreams/a%2Fb/report").status_code, 404)
            outside = home / "secret.md"
            outside.write_text("TOP SECRET\n", encoding="utf-8")
            runs = self._runs(home)
            (runs / "ws-link").mkdir(parents=True)
            (runs / "ws-link" / "investigation.md").symlink_to(outside)
            (runs / "ws-dirlink").symlink_to(home)
            (home / "investigation.md").write_text("ESCAPED\n", encoding="utf-8")
            (runs / "ws-dir" / "investigation.md").mkdir(parents=True)
            (runs / "ws-fifo").mkdir()
            _os.mkfifo(runs / "ws-fifo" / "investigation.md")
            for workstream in ("ws-link", "ws-dirlink", "ws-dir", "ws-fifo"):
                with self.subTest(workstream=workstream):
                    r = client.get(f"{_CP}/workstreams/{workstream}/report")
                    self.assertEqual(r.status_code, 403, r.text)
                    self.assertNotIn("SECRET", r.text)
                    self.assertNotIn("ESCAPED", r.text)


    def test_symlinked_ancestors_and_mid_walk_swap_fail_closed(self):
        import os as _os
        import shutil
        from unittest import mock

        with isolated_hermes_home(fresh=True) as home:
            client = _api()
            outside = home / "outside"
            (outside / "ws-a").mkdir(parents=True)
            (outside / "ws-a" / "investigation.md").write_text("OUTSIDE SECRET\n", encoding="utf-8")
            runs = self._runs(home)
            runs.parent.mkdir(parents=True)
            runs.symlink_to(outside, target_is_directory=True)
            r = client.get(f"{_CP}/workstreams/ws-a/report")
            self.assertEqual(r.status_code, 403, r.text)
            self.assertNotIn("SECRET", r.text)
            runs.unlink()
            fdata = home / "plugin-data" / "factonio"
            shutil.move(str(fdata), str(home / "fdata"))
            fdata.symlink_to(home / "fdata", target_is_directory=True)
            (home / "fdata" / "runs").symlink_to(outside, target_is_directory=True)
            self.assertEqual(client.get(f"{_CP}/workstreams/ws-a/report").status_code, 403)
            fdata.unlink()
            runs.mkdir(parents=True)
            self.assertEqual(client.get(f"{_CP}/workstreams/ws-a/report").json()["exists"], False)
            (runs / "ws-a").symlink_to(outside / "ws-a", target_is_directory=True)
            r = client.get(f"{_CP}/workstreams/ws-a/report")
            self.assertEqual(r.status_code, 403, r.text)
            self.assertNotIn("SECRET", r.text)
            (runs / "ws-a").unlink()
            (runs / "ws-a").mkdir()
            (runs / "ws-a" / "investigation.md").write_text("inside\n", encoding="utf-8")
            self.assertEqual(client.get(f"{_CP}/workstreams/ws-a/report").json()["content"], "inside\n")

            mod = _load_plugin_api()
            real_open = _os.open

            def swapping_open(path, flags, *args, **kwargs):
                if path == "investigation.md":
                    _os.rename(runs / "ws-a", runs / "ws-a.old")
                    (runs / "ws-a").symlink_to(outside / "ws-a", target_is_directory=True)
                return real_open(path, flags, *args, **kwargs)

            with mock.patch.object(mod.os, "open", side_effect=swapping_open):
                r = _client(mod).get(f"{_CP}/workstreams/ws-a/report")
            self.assertEqual(r.status_code, 403, r.text)
            self.assertNotIn("SECRET", r.text)
            self.assertNotIn("inside", r.text)

    def test_utf8_cap_path_redaction_and_post_redaction_cap(self):
        cap = 256 * 1024
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            run = self._runs(home) / "ws-u"
            run.mkdir(parents=True)
            report = run / "investigation.md"
            for ch in ("\u00e9", "\u65e5", "\U0001F680"):
                for pad in range(1, len(ch.encode("utf-8"))):
                    with self.subTest(ch=ch, pad=pad):
                        report.write_text("a" * (cap - pad) + "\n" + ch * 3, encoding="utf-8")  # read cuts line 2
                        body = client.get(f"{_CP}/workstreams/ws-u/report").json()
                        self.assertTrue(body["truncated"])
                        self.assertLessEqual(len(body["content"].encode("utf-8")), cap)
                        self.assertNotIn("\ufffd", body["content"])
                        self.assertEqual((body["content"], body["redacted"]), ("a" * (cap - pad) + "\n", False))
            report.write_text("\u65e5\u672c" * 60000, encoding="utf-8")
            body = client.get(f"{_CP}/workstreams/ws-u/report").json()
            self.assertEqual((body["truncated"], body["content"]), (True, "[redacted]"))

            report.write_text("holdout\n" * 45000, encoding="utf-8")
            body = client.get(f"{_CP}/workstreams/ws-u/report").json()
            self.assertEqual((body["truncated"], body["redacted"]), (True, True))
            self.assertLessEqual(len(body["content"].encode("utf-8")), cap)
            self.assertNotIn("holdout", body["content"])

            report.write_text("\x07\n" * 50000, encoding="utf-8")
            body = client.get(f"{_CP}/workstreams/ws-u/report").json()
            self.assertEqual((body["truncated"], body["redacted"]), (True, True))
            self.assertLessEqual(len(body["content"].encode("utf-8")), cap)
            self.assertNotIn("\x07", body["content"])

    def _report(self, client, report: Path, text: str) -> dict:
        report.write_text(text, encoding="utf-8", newline="")
        return client.get(f"{_CP}/workstreams/ws-r/report").json()

    def test_holdout_and_terminal_control_lines_redacted(self):
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            run = self._runs(home) / "ws-r"
            run.mkdir(parents=True)
            report = run / "investigation.md"
            leaks = (
                "see holdout/scenario-1.md", "see \x1b[1mhold\x1b[0mout/x.md", "see hold out/x.md",
                "\x1b[31m/home/alice/secret.txt\x1b[0m", "\x1b]8;;file:///etc/passwd\x07link\x1b]8;;\x07",
                "\x9b31m\\\\fileserver\\share\\secret.txt", "bell \x07 here", "nul-free \x0b vertical tab",
                "delete \x7f char", "c1 \x85 next-line",
            )
            for leak in leaks:
                with self.subTest(text=leak):
                    body = self._report(client, report, f"intro src/app.py\n{leak}\noutro\n")
                    self.assertEqual((body["content"], body["redacted"]), ("intro src/app.py\n[redacted]\noutro\n", True))
            kept = "col\tvalue\r\nsecond line\r\n"
            body = self._report(client, report, kept)
            self.assertEqual((body["content"], body["redacted"]), (kept, False))

    def test_hermes_home_and_runs_root_lines_redacted(self):
        import os as _os
        from unittest import mock

        with isolated_hermes_home(stores=True) as home:
            real = home.parent / "real-home"
            real.mkdir()
            link = home.parent / "linked-home"
            link.symlink_to(real, target_is_directory=True)
            with mock.patch.dict(_os.environ, {"HERMES_HOME": str(link)}):
                client = _api()
                run = self._runs(link) / "ws-r"
                run.mkdir(parents=True)
                report = run / "investigation.md"
                back = chr(92)
                leaks = (
                    f"wrote {link}/notes.txt", f"resolved {real.resolve()}/notes.txt",
                    f"upper {str(link).upper()}/x", f"windows {str(real.resolve()).replace('/', back)}{back}x",
                    "see ~/.hermes/plugin-data/factonio/runs/ws-r/spec.md",
                    "see C:\\Users\\a\\Plugin-Data\\Factonio\\Runs\\ws\\spec.md",
                    "|https://github.com/org/repo|/srv/plugin-data/factonio/runs/x|",
                )
                for leak in leaks:
                    with self.subTest(text=leak):
                        body = self._report(client, report, f"intro\n{leak}\noutro\n")
                        self.assertEqual((body["content"], body["redacted"]), ("intro\n[redacted]\noutro\n", True))
                        self.assertNotIn(str(real.resolve()), json.dumps(body))
                        self.assertNotIn(str(link), json.dumps(body))
                        self.assertEqual(body["filename"], "investigation.md")

    def test_ordinary_markdown_prose_preserved(self):
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            run = self._runs(home) / "ws-r"
            run.mkdir(parents=True)
            kept = ("# Investigation\n"
                    "| source | route |\n|---|---|\n"
                    "|https://github.com/org/repo|/api/plugins/factonio/cards|\n"
                    "Edit src/app.py and dashboard/plugin_api.py; see https://github.com/omnim-ai/factonio/pull/47\n"
                    "Traceback (most recent call last):\n"
                    '  File "src/app.py", line 12, in main\n'
                    "ValueError: bad input\n"
                    "Open the /factonio page; ./a/b ../a/b v1/v2\n"
                    "We should hold out for review.\n"
                    "`code` [link](https://example.com/a/b) \u65e5\u672c \U0001F680\n")
            body = self._report(client, run / "investigation.md", kept)
            self.assertEqual((body["content"], body["redacted"], body["filename"]), (kept, False, "investigation.md"))


class TestHarnessAuditApi(unittest.TestCase):
    def test_validation_status_codes_and_read_only_audit(self):
        from factonio.config.config import get_repo
        from factonio.harness import bootstrap_verify_harness
        from tests.test_verify_harness import _commit_all, _index_fingerprint

        with isolated_hermes_home(stores=True) as home:
            client = _api()
            self.assertEqual(client.post(f"{_CP}/repos/acme-svc/harness/audit").status_code, 404)
            repo = _cp_register(home, git_repo=True)
            bootstrap_verify_harness("acme/svc")
            _commit_all(repo, "harness")
            for payload in ([], "x", {"base_ref": "-x"}, {"base_ref": "--output=/tmp/x"}, {"base_ref": 5},
                            {"base_ref": None}, {"base_ref": "main\n"}, {"base_ref": "a b"}, {"force": True}):
                with self.subTest(payload=payload):
                    self.assertEqual(client.post(f"{_CP}/repos/acme-svc/harness/audit", json=payload).status_code, 422)
            index_before = _index_fingerprint(repo)
            files_before = sorted(p.name for p in repo.rglob("*") if ".git" not in p.parts)
            r = client.post(f"{_CP}/repos/acme-svc/harness/audit")
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual((body["ok"], body["slug"], body["repo"], body["present"]), (True, "acme-svc", "acme/svc", True))
            for key in ("mode", "severity", "drifted", "drift_classification", "stale_invariants", "manifest_errors",
                        "gate_loosening", "recommendations"):
                self.assertIn(key, body)
            self.assertNotIn("repo_path", body)
            self.assertNotIn(str(repo), r.text)
            self.assertEqual(client.post(f"{_CP}/repos/acme-svc/harness/audit", json={"base_ref": "HEAD"}).status_code, 200)
            bad_ref = client.post(f"{_CP}/repos/acme-svc/harness/audit", json={"base_ref": "nope"})
            self.assertEqual(bad_ref.status_code, 422)
            self.assertNotIn(str(repo), bad_ref.text)
            self.assertNotIn(str(repo.resolve()), bad_ref.text)
            self.assertEqual(_index_fingerprint(repo), index_before)
            self.assertEqual(sorted(p.name for p in repo.rglob("*") if ".git" not in p.parts), files_before)
            rows = _trail_rows("harness_audit")
            self.assertEqual(len(rows), 2)
            self.assertEqual({(r["actor"], r["phase"], r["repo_slug"]) for r in rows}, {("human", "harness", "acme-svc")})
            self.assertEqual(rows[0]["result"], body["severity"])

            import shutil

            shutil.rmtree(Path(get_repo("acme-svc")["path"]))
            self.assertEqual(client.post(f"{_CP}/repos/acme-svc/harness/audit").status_code, 409)

    def test_repos_listing_stays_subprocess_free(self):
        import subprocess as sp
        from unittest import mock

        with isolated_hermes_home(stores=True) as home:
            _cp_register(home, git_repo=True)
            client = _api()
            with mock.patch.object(sp, "run", side_effect=AssertionError("no subprocess")), \
                    mock.patch.object(sp, "Popen", side_effect=AssertionError("no subprocess")):
                self.assertEqual(client.get(f"{_CP}/repos").status_code, 200)


class TestPanelAndArenaEvaluateApi(unittest.TestCase):
    def test_panel_evaluate(self):
        from factonio.orchestrator import spawn_verification_pair
        from tests._repo_fixtures import TWO_VENDORS

        with isolated_hermes_home(stores=True) as home:
            _cp_register(home)
            client = _api()
            url = f"{_CP}/panels/evaluate"
            for payload in (None, [], {}, {"pr_number": 3, "branch": "feat/x"}, {"pr_number": True},
                            {"pr_number": "3"}, {"pr_number": 0}, {"pr_number": 2.0}, {"branch": ""},
                            {"branch": 5}, {"panel_id": None}, {"workstream": "../x"}, {"record": False},
                            {"workstream": "ws", "board": "x"}):
                with self.subTest(payload=payload):
                    self.assertEqual(client.post(url, json=payload).status_code, 422)
            self.assertEqual(client.post(url, json={"pr_number": 9}).status_code, 404)
            res = spawn_verification_pair("acme/svc", "ws-pan", 9, rigor="high", panel_models=TWO_VENDORS)
            for lane in res["panel"]["lanes"]:
                _cp_complete(lane["verify_code_task_id"], "pass", findings=["see holdout/s.md"])
                _cp_complete(lane["verify_behavior_task_id"], "pass")
            r = client.post(url, json={"workstream": "ws-pan", "pr_number": 9})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["consensus"], r.json()["merge_allowed"]), ("pass", True))
            self.assertNotIn("holdout", r.text.lower())
            self.assertEqual(len(_trail_rows("verify_panel_consensus")), 1)
            again = client.post(url, json={"panel_id": res["panel"]["panel_id"]})
            self.assertEqual((again.status_code, again.json()["recorded"]), (200, False))
            self.assertEqual(len(_trail_rows("verify_panel_consensus")), 1)

    def test_arena_evaluate_is_read_only_and_path_free(self):
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            url = f"{_CP}/arenas/evaluate"
            for payload in (None, [], {}, {"arena_id": "ar_1111111111", "spawn_judge": True}, {"arena_id": 5},
                            {"arena_id": "../ar_1"}, {"arena_id": "AR_11111111"}, {"workstream": "../x"},
                            {"workstream": "ws", "judge_model": "x"}):
                with self.subTest(payload=payload):
                    self.assertEqual(client.post(url, json=payload).status_code, 422)
            self.assertEqual(client.post(url, json={"arena_id": "ar_1111111111"}).status_code, 404)
            aid = "ar_1111111111"
            _seed_arena_cards(home / "kanban.db", time.time(), {
                "t_a1": _arena_stamp(aid, "candidate", "define", "anthropic", slot="c1"),
                "t_a2": _arena_stamp(aid, "candidate", "define", "openai", slot="c2"),
            })
            _write_arena_manifest(home, "ws-arena", aid, {
                "arena_id": aid, "workstream": "ws-arena", "repo": "acme/svc", "target": "define",
                "title": "Pick a spec", "created_at_ns": 5,
                "candidates": [
                    {"slot": "c1", "vendor": "anthropic", "model": "holdout/m", "task_id": "t_a1",
                     "dir": str(home / "runs" / "c1"), "spec_path": str(home / "holdout" / "spec.md")},
                    {"slot": "c2", "vendor": "openai", "model": "gpt", "task_id": "t_a2", "dir": str(home / "c2")},
                ],
            }, raw=None)
            data_dir = home / "plugin-data"

            def snapshot() -> list[tuple[str, int]]:
                return sorted((str(p), p.stat().st_mtime_ns) for p in data_dir.rglob("*"))

            before = snapshot()
            for payload in ({"arena_id": aid}, {"workstream": "ws-arena"}, {"arena_id": aid, "workstream": "ws-arena"}):
                with self.subTest(payload=payload):
                    r = client.post(url, json=payload)
                    self.assertEqual(r.status_code, 200, r.text)
                    body = r.json()
                    self.assertNotIn("holdout", r.text.lower())
                    self.assertNotIn(str(home), r.text)
                    self.assertNotIn("manifest_path", body)
                    self.assertEqual((body["ok"], body["arena_id"], body["workstream"], body["repo"]),
                                     (True, aid, "ws-arena", "acme/svc"))
                    self.assertEqual([c["model"] for c in body["candidates"]], [None, "gpt"])
                    self.assertIsNone(body["judge"])
            self.assertEqual(snapshot(), before, "never spawns a judge or writes a manifest")
            from hermes_cli.kanban_db_connect import connect_closing

            with connect_closing(db_path=home / "kanban.db") as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
            self.assertEqual(_trail_rows("spawn_arena_judge"), [])


    def test_arena_evaluate_malformed_candidates_is_404_not_500(self):
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            url = f"{_CP}/arenas/evaluate"
            for i, bad in enumerate((123, True, "c1", {"slot": "c1"})):
                aid = f"ar_{i + 2}{i + 2}{i + 2}{i + 2}222222"
                with self.subTest(candidates=bad):
                    _write_arena_manifest(home, "ws-c", aid, {"arena_id": aid, "workstream": "ws-c", "candidates": bad,
                                                               "created_at_ns": 10 + i})
                    r = client.post(url, json={"arena_id": aid, "workstream": "ws-c"})
                    self.assertEqual(r.status_code, 404, r.text)
                    self.assertEqual(client.post(url, json={"workstream": "ws-c"}).status_code, 404)
                    cards = client.get(f"{_CP}/cards")
                    self.assertEqual(cards.status_code, 200, cards.text)
            good = "ar_9999999999"
            _write_arena_manifest(home, "ws-c", good, {"arena_id": good, "workstream": "ws-c", "candidates": [],
                                                        "created_at_ns": 1})
            self.assertEqual(client.post(url, json={"arena_id": good}).status_code, 200)
            self.assertEqual(client.post(url, json={"workstream": "ws-c"}).status_code, 404, "newest manifest is corrupt")


def _seed_archive_cards(db_path: Path, cards: list[tuple[str, str, str]]) -> None:
    """``(id, workstream, status)`` Factonio implement cards."""
    with _kanban_conn(db_path) as conn:
        for i, (card_id, workstream, status) in enumerate(cards):
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at) "
                "VALUES (?, ?, 'factonio', ?, ?, ?, ?)",
                (card_id, f"[implement] {card_id}", status, workstream, json.dumps(["factonio:implement"]), 100 + i),
            )


class TestWorkstreamArchiveApi(unittest.TestCase):
    """`POST /workstreams/{workstream}/archive`: fail-closed validation and status mapping."""

    def test_validation_rejects_before_touching_kanban(self):
        with isolated_hermes_home() as home:
            client = _api()
            url = f"{_CP}/workstreams/ws-a/archive"
            for body in (None, [], "x", 1, {}, {"confirmed": False}, {"confirmed": "true"}, {"confirmed": 1},
                         {"confirmed": True, "actor": "orchestrator"}, {"confirmed": True, "extra": 1},
                         {"confirmed": True, "why": ""}, {"confirmed": True, "why": 5},
                         {"confirmed": True, "why": "x" * 501}, {"confirmed": True, "repo": "a\x00b"}):
                with self.subTest(body=body):
                    r = client.post(url, json=body) if body is not None else client.post(url)
                    self.assertEqual(r.status_code, 422, r.text)
            for workstream in ("a..b", "-x", "x" * 200, "ws%20a", "holdout-ws"):
                with self.subTest(workstream=workstream):
                    r = client.post(f"{_CP}/workstreams/{workstream}/archive", json={"confirmed": True})
                    self.assertEqual(r.status_code, 422, r.text)
            self.assertFalse((home / "kanban.db").exists())

    def test_status_mapping_and_cards_disappear(self):
        with isolated_hermes_home() as home:
            client = _api()
            board = home / "kanban.db"
            url = f"{_CP}/workstreams/ws-a/archive"
            r = client.post(url, json={"confirmed": True})
            self.assertEqual(r.status_code, 404, r.text)
            self.assertFalse(board.exists(), "an absent kanban.db is never created")

            _seed_archive_cards(board, [("t_a1", "ws-a", "done"), ("t_a2", "ws-a", "blocked"),
                                        ("t_b1", "ws-b", "running"), ("t_b2", "ws-b", "done")])
            self.assertEqual(client.post(f"{_CP}/workstreams/ws-none/archive", json={"confirmed": True}).status_code, 404)
            r = client.post(f"{_CP}/workstreams/ws-b/archive", json={"confirmed": True})
            self.assertEqual(r.status_code, 409, r.text)
            detail = r.json()["detail"]
            self.assertEqual({k: detail[k] for k in ("ok", "archived", "refused", "running_card_ids", "code")},
                             {"ok": False, "archived": False, "refused": True, "running_card_ids": ["t_b1"], "code": "conflict"})
            self.assertEqual((detail["message"], "running" in detail["error"]), (detail["error"], True))

            r = client.post(url, json={"confirmed": True, "why": "abandoned plan"})
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual((body["ok"], body["archived"], body["archived_count"]), (True, True, 2))
            cards = client.get(f"{_CP}/cards").json()["cards"]
            self.assertEqual(sorted(c["id"] for c in cards), ["t_b1", "t_b2"])
            self.assertEqual(client.get(f"{_CP}/cards", params={"workstream": "ws-a"}).json()["cards"], [])
            again = client.post(url, json={"confirmed": True})
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual((again.json()["already_archived"], again.json()["archived_count"]), (True, 0))
            rows = _trail_rows("archive_workstream")
            self.assertEqual([(r["result"], r["actor"]) for r in rows], [("archived", "human"), ("refused", "human")])

    def test_corrupt_kanban_is_503_and_unchanged(self):
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            board = home / "kanban.db"
            board.write_bytes(b"not sqlite" * 100)
            before = board.read_bytes()
            r = client.post(f"{_CP}/workstreams/ws-a/archive", json={"confirmed": True})
            self.assertEqual(r.status_code, 503, r.text)
            self.assertEqual(r.json()["detail"], "kanban.db unreadable")
            self.assertEqual(board.read_bytes(), before)

    def test_unreadable_kanban_path_is_503_without_host_paths(self):
        with isolated_hermes_home() as home:
            client = _api()
            board = home / "kanban.db"
            for make in (board.mkdir, lambda: board.symlink_to(home / "missing-target.db")):
                with self.subTest(make=make):
                    if board.is_symlink():
                        board.unlink()
                    elif board.is_dir():
                        board.rmdir()
                    make()
                    r = client.post(f"{_CP}/workstreams/ws-a/archive", json={"confirmed": True})
                    self.assertEqual(r.status_code, 503, r.text)
                    self.assertEqual(r.json()["detail"], "kanban.db unreadable")
                    self.assertNotIn(str(home), r.text)
                    self.assertNotIn("missing-target", r.text)

    def test_holdout_text_is_scrubbed_from_responses(self):
        with isolated_hermes_home(stores=True) as home:
            client = _api()
            _seed_archive_cards(home / "kanban.db", [("t_holdout_x", "ws-a", "running")])
            r = client.post(f"{_CP}/workstreams/ws-a/archive", json={"confirmed": True})
            self.assertEqual(r.status_code, 409, r.text)
            self.assertNotIn("holdout", r.text.lower())


def _ua_card(cid, phase, *, status="done", verdict=None, created: object = 0, workstream: object = "ws", pr=None,
             branch=None, parents=(), panel_id=None, unit=None):
    return {
        "id": cid, "phase": phase, "status": status, "verdict": verdict, "created_at": created, "workstream": workstream,
        "pr": {"repo": pr[0], "number": pr[1]} if pr else None,
        "local_target": {"branch": branch} if branch else None,
        "parents": list(parents), "panel_id": panel_id, "unit": unit,
    }


class TestUnresolvedAttentionCore(unittest.TestCase):
    """Pure unit-scoped `counts.unresolved_attention` helpers in `metrics/cards.py`."""

    def _count(self, cards):
        from factonio.metrics.cards import _unresolved_attention_count

        return _unresolved_attention_count(cards)

    def _key(self, card, cards):
        from factonio.metrics.cards import _card_unit_key

        return _card_unit_key(card, {c["id"]: c for c in cards})

    def test_unit_key_precedence_and_other_phases(self):
        impl = _ua_card("t_i", "implement", pr=("Acme/API", 7), branch="feat")
        local = _ua_card("t_l", "verify-diff", branch="feat")
        child = _ua_card("t_c", "verify-blackbox", parents=["t_def", "t_i"])
        define = _ua_card("t_def", "define")
        pre_pr = _ua_card("t_p", "implement")
        orphan = _ua_card("t_o", "verify-diff", parents=["t_missing"])
        cards = [impl, local, child, define, pre_pr, orphan]
        self.assertEqual(self._key(impl, cards), "pr:acme/api#7")
        self.assertEqual(self._key(local, cards), "local:feat")
        self.assertEqual(self._key(child, cards), "pr:acme/api#7")  # non-unit parent skipped
        self.assertEqual(self._key(define, cards), "other:define")
        self.assertEqual(self._key(pre_pr, cards), "card:t_p")
        self.assertEqual(self._key(orphan, cards), "unlinked")
        bad_pr = _ua_card("t_b", "verify-diff", branch="b")
        for number in (0, -1, True, "7", 1.0, None):
            bad_pr["pr"] = {"repo": "a/b", "number": number}
            self.assertEqual(self._key(bad_pr, [bad_pr]), "local:b", number)
        blank = _ua_card("t_w", "verify-diff", branch="   ")
        self.assertEqual(self._key(blank, [blank]), "unlinked")

    def test_unit_key_cycle_safe_parent_resolution(self):
        a = _ua_card("t_a", "verify-diff", parents=["t_b"])
        b = _ua_card("t_b", "verify-blackbox", parents=["t_a"])
        self.assertEqual(self._key(a, [a, b]), "unlinked")
        selfloop = _ua_card("t_s", "implement", parents=["t_s"])
        self.assertEqual(self._key(selfloop, [selfloop]), "card:t_s")
        # A targetless verify card inherits the nearest implement ancestor's pre-PR unit through a cycle.
        impl = _ua_card("t_i", "implement", parents=["t_v"])
        verify = _ua_card("t_v", "verify-diff", parents=["t_i"])
        self.assertEqual(self._key(verify, [impl, verify]), "card:t_i")
        # A failed branch does not block a later parent that has a target.
        later = _ua_card("t_x", "verify-diff", parents=["t_a", "t_pr"])
        pr_impl = _ua_card("t_pr", "implement", pr=("a/b", 3))
        self.assertEqual(self._key(later, [a, b, later, pr_impl]), "pr:a/b#3")
        # Deep chains do not hit the recursion limit.
        chain = [_ua_card(f"t_{i}", "verify-diff", parents=[f"t_{i + 1}"]) for i in range(3000)]
        chain.append(_ua_card("t_3000", "implement", branch="deep"))
        self.assertEqual(self._key(chain[0], chain), "local:deep")

    def test_blocked_triage_and_unresolved_verdicts_count(self):
        cards = [
            _ua_card("t_b", "implement", status="blocked", pr=("a/b", 1)),
            _ua_card("t_t", "define", status="triage"),
            _ua_card("t_r", "verify-diff", verdict="reject", pr=("a/b", 2), created=10),
            _ua_card("t_n", "verify-blackbox", verdict="inconclusive", pr=("a/b", 2), created=11),
            _ua_card("t_ok", "verify-diff", verdict="pass", pr=("a/b", 3)),
            _ua_card("t_run", "implement", status="running", pr=("a/b", 3)),
        ]
        self.assertEqual(self._count(cards), 4)
        self.assertEqual(self._count([]), 0)

    def test_blocked_and_rejected_card_counts_once(self):
        card = _ua_card("t_x", "verify-diff", status="blocked", verdict="reject", pr=("a/b", 1))
        self.assertEqual(self._count([card]), 1)
        # A newer fix round supersedes a hard (non-`needs_input`) block together with its verdict ...
        fix = _ua_card("t_f", "implement", pr=("a/b", 1), created=5)
        self.assertEqual(self._count([card, fix]), 0)
        # ... but a `needs_input` block stays open while the unit is unmerged.
        ask = {**card, "block_kind": "needs_input"}
        self.assertEqual(self._count([ask, fix]), 1)

    def test_hard_block_and_triage_supersession_is_unit_scoped(self):
        from factonio.metrics.cards import _is_superseded_block

        blk = {**_ua_card("t_b", "verify-diff", status="blocked", pr=("a/b", 1), created=10), "block_kind": "transient"}
        tri = _ua_card("t_t", "verify-blackbox", status="triage", pr=("a/b", 1), created=11)
        self.assertEqual(self._count([blk, tri]), 2)
        newer_build = _ua_card("t_i", "build", status="running", pr=("a/b", 1), created=20)
        self.assertEqual(self._count([blk, tri, newer_build]), 0)  # canonical `build` folds onto implement
        same_phase = _ua_card("t_d", "verify-code", verdict="pass", pr=("a/b", 1), created=20)
        self.assertEqual(self._count([blk, tri, same_phase]), 1)  # only the Behavior Check triage stays open
        older = _ua_card("t_o", "implement", pr=("a/b", 1), created=5)
        self.assertEqual(self._count([blk, older]), 1)
        for other in (
            _ua_card("t_x", "implement", pr=("a/b", 2), created=20),
            _ua_card("t_x", "implement", pr=("a/b", 1), created=20, workstream="ws-2"),
            _ua_card("t_x", "implement", branch="feat", created=20),
        ):
            self.assertEqual(self._count([blk, other]), 1, other)
        peer = {**_ua_card("t_p", "verify-diff", verdict="pass", pr=("a/b", 1), created=20), "panel_id": "vp"}
        self.assertEqual(self._count([{**blk, "panel_id": "vp"}, peer]), 1)
        for card in (_ua_card("t_n", "verify-diff", status="done", pr=("a/b", 1)),
                     {**blk, "block_kind": "needs_input"}):
            self.assertFalse(_is_superseded_block(card, [card, newer_build]))
        self.assertTrue(_is_superseded_block(blk, [blk, newer_build]))

    def test_hard_block_supersession_keeps_explicit_unit_boundaries(self):
        def blocked(unit, status="blocked"):
            return {**_ua_card("t_a", "verify-diff", status=status, unit=unit, created=1), "block_kind": "transient"}

        def passed(unit, phase="verify-diff", cid="t_p"):
            return _ua_card(cid, phase, verdict="pass", unit=unit, created=9)

        for status in ("blocked", "triage"):
            alpha = blocked("alpha", status)
            self.assertEqual(self._key(alpha, [alpha]), "unlinked")
            # Distinct explicit slugs never supersede inside the `unlinked` sentinel ...
            self.assertEqual(self._count([alpha, passed("beta")]), 1, status)
            # ... nor do unstamped cards, stamped or not on the other side.
            self.assertEqual(self._count([alpha, passed(None)]), 1, status)
            self.assertEqual(self._count([blocked(None, status), passed(None)]), 1, status)
            self.assertEqual(self._count([blocked("  ", status), passed("beta")]), 1, status)
            # Same-Unit Retry still supersedes (trimmed, case-insensitive slugs).
            self.assertEqual(self._count([alpha, passed(" ALPHA ")]), 0, status)
            self.assertEqual(self._count([alpha, passed("alpha", phase="verify-code")]), 0, status)
        # Inside a PR unit distinct explicit slugs never supersede; a legacy unstamped peer still does.
        pr_blk = {**_ua_card("t_b", "verify-diff", status="blocked", pr=("a/b", 1), unit="alpha", created=1),
                  "block_kind": "transient"}

        def build(unit):
            return _ua_card("t_i", "implement", pr=("a/b", 1), unit=unit, created=9)

        self.assertEqual(self._count([pr_blk, build("beta")]), 1)
        self.assertEqual(self._count([pr_blk, build("alpha")]), 0)
        self.assertEqual(self._count([pr_blk, build(None)]), 0)
        self.assertEqual(self._count([{**pr_blk, "unit": None}, build("beta")]), 0)

    def test_mixed_era_phases_normalize_identically(self):
        rej = _ua_card("t_r", "verify-code", verdict="reject", pr=("a/b", 1), created=10)
        legacy_pass = _ua_card("t_d", "verify-diff", verdict="pass", pr=("a/b", 1), created=20)
        self.assertEqual(self._count([rej, legacy_pass]), 0)
        impl = _ua_card("t_i", "build", created=1)
        child = _ua_card("t_c", "verify-behavior", verdict="inconclusive", parents=["t_i"], created=2)
        self.assertEqual(self._key(child, [impl, child]), "card:t_i")
        self.assertEqual(self._key(_ua_card("t_z", "weird"), []), "other:weird")
        self.assertEqual(self._key(_ua_card("t_z", None), []), "other:None")

    def test_merged_pr_units_are_settled(self):
        from factonio.metrics.cards import _key_is_merged, _unresolved_attention_count

        ask = {**_ua_card("t_a", "verify-diff", status="blocked", pr=("Acme/API", 7)), "block_kind": "needs_input"}
        inc = _ua_card("t_n", "verify-blackbox", verdict="inconclusive", pr=("acme/api", 7), created=2)
        open_rej = _ua_card("t_r", "verify-diff", verdict="reject", pr=("acme/api", 8))
        cards = [ask, inc, open_rej]

        def count(merged, workstream="ws"):
            return _unresolved_attention_count(cards, merged_prs_by_workstream={workstream: merged})

        self.assertEqual(_unresolved_attention_count(cards), 3)
        self.assertEqual(count([{"repo": "acme/api", "number": 7}]), 1)
        self.assertEqual(count([{"repo": "ACME/Api", "number": 7}]), 1)
        self.assertEqual(count([{"repo": "", "number": 7}]), 1)
        self.assertEqual(count([{"number": 7}]), 1)
        self.assertEqual(count([{"repo": "acme/api", "number": 7}], workstream="ws-2"), 3)  # other workstream
        for bad in ([{"repo": "other/api", "number": 7}], [{"repo": "acme/api", "number": "7"}],
                    [{"repo": "acme/api", "number": True}], [7], [None], [{"repo": "acme/api", "number": 0}], []):
            self.assertEqual(count(bad), 3, bad)
        self.assertTrue(_key_is_merged("pr:#7", [{"repo": "acme/api", "number": 7}]))
        for key in ("local:feat", "card:t_1", "unlinked", "pr:acme/api#x", "pr:acme/api#0", "pr:acme/api"):
            self.assertFalse(_key_is_merged(key, [{"repo": "acme/api", "number": 7}]), key)

    def test_newer_implement_or_same_phase_supersedes_within_unit(self):
        rej = _ua_card("t_r", "verify-diff", verdict="reject", pr=("a/b", 1), created=10)
        inc = _ua_card("t_n", "verify-blackbox", verdict="inconclusive", pr=("a/b", 1), created=10)
        fix = _ua_card("t_fix", "implement", status="running", pr=("A/B", 1), created=20)
        self.assertEqual(self._count([rej, inc, fix]), 0)
        newer_diff = _ua_card("t_d2", "verify-diff", verdict="pass", pr=("a/b", 1), created=20)
        self.assertEqual(self._count([rej, inc, newer_diff]), 1)  # only the inconclusive black-box stays open
        older_impl = _ua_card("t_old", "implement", pr=("a/b", 1), created=5)
        self.assertEqual(self._count([rej, older_impl]), 1)
        # Equal created_at: the id tiebreak decides which card is newer.
        tie = _ua_card("t_s", "verify-diff", verdict="pass", pr=("a/b", 1), created=10)
        self.assertEqual(self._count([rej, tie]), 0)
        tie_lower = _ua_card("t_a", "verify-diff", verdict="pass", pr=("a/b", 1), created=10)
        self.assertEqual(self._count([rej, tie_lower]), 1)
        # Missing / non-numeric / NaN created_at falls back to 0 instead of raising; a same-time Build never supersedes.
        weird = _ua_card("t_z", "implement", pr=("a/b", 1), created="soon")
        missing = _ua_card("t_q", "verify-diff", verdict="reject", pr=("a/b", 1), created=None)
        self.assertEqual([self._count([missing, weird]), self._count([missing, {**weird, "created_at": 1}])], [1, 0])
        nan = _ua_card("t_y", "implement", pr=("a/b", 1), created=float("nan"))
        self.assertEqual(self._count([rej, nan]), 1)

    def test_cross_unit_and_cross_workstream_never_supersede(self):
        rej = _ua_card("t_r", "verify-diff", verdict="reject", pr=("a/b", 1), created=10)
        other_pr = _ua_card("t_fix", "implement", pr=("a/b", 2), created=20)
        other_repo = _ua_card("t_fix2", "implement", pr=("c/d", 1), created=20)
        other_workstream = _ua_card("t_fix3", "implement", pr=("a/b", 1), created=20, workstream="ws-2")
        define = _ua_card("t_def", "define", created=20)
        self.assertEqual(self._count([rej, other_pr, other_repo, other_workstream, define]), 1)
        local_rej = _ua_card("t_lr", "verify-diff", verdict="reject", branch="feat", created=10)
        other_branch = _ua_card("t_lf", "implement", branch="feat-2", created=20)
        self.assertEqual(self._count([local_rej, other_branch]), 1)
        none_workstream = _ua_card("t_nt", "verify-diff", verdict="reject", pr=("a/b", 1), created=10, workstream=None)
        empty_workstream = _ua_card("t_et", "implement", pr=("a/b", 1), created=20, workstream="")
        self.assertEqual(self._count([none_workstream, empty_workstream]), 0)  # `workstream or ""` groups them

    def test_panel_peers_never_supersede_each_other(self):
        a = _ua_card("t_pa", "verify-diff", verdict="reject", pr=("a/b", 1), created=10, panel_id="vp_1")
        b = _ua_card("t_pb", "verify-diff", verdict="inconclusive", pr=("a/b", 1), created=11, panel_id="vp_1")
        self.assertEqual(self._count([a, b]), 2)
        c = _ua_card("t_pc", "verify-diff", verdict="pass", pr=("a/b", 1), created=12, panel_id="vp_2")
        self.assertEqual(self._count([a, b, c]), 0)

    def test_parent_linked_cards_share_the_unit(self):
        impl = _ua_card("t_i", "implement", created=1)
        rej = _ua_card("t_r", "verify-diff", verdict="reject", parents=["t_i"], created=2)
        self.assertEqual(self._count([impl, rej]), 1)
        fix = _ua_card("t_f", "implement", parents=["t_r"], created=3)
        self.assertEqual(self._count([impl, rej, fix]), 0)
        unrelated = _ua_card("t_u", "implement", created=3)
        self.assertEqual(self._count([impl, rej, unrelated]), 1)

    def test_unit_slug_boundary_mirrors_desktop(self):
        prev = _ua_card("t_p", "implement", unit="unit-2", pr=("a/b", 123))
        bridge = _ua_card("t_b", "verify-diff", parents=["t_p"])
        stamped = _ua_card("t_s", "verify-diff", unit="unit-3", parents=["t_p"])
        same = _ua_card("t_q", "implement", unit="unit-3", branch="feat/3")
        cards = [prev, bridge, stamped, same]
        cases = [
            (_ua_card("t_n", "implement", unit="unit-3", parents=["t_p"]), "card:t_n"),
            (_ua_card("t_v", "verify-diff", unit="unit-3", parents=["t_p"]), "unlinked"),
            (_ua_card("t_r", "implement", unit=" UNIT-2 ", parents=["t_p"]), "pr:a/b#123"),
            (_ua_card("t_m", "implement", unit="unit-3", parents=["t_b"]), "card:t_m"),
            (_ua_card("t_m", "implement", unit="unit-2", parents=["t_b"]), "pr:a/b#123"),
            (_ua_card("t_u", "implement", parents=["t_s"]), "card:t_u"),
            (_ua_card("t_u", "verify-blackbox", parents=["t_s"]), "unlinked"),
            (_ua_card("t_x", "implement", unit="unit-3", parents=["t_p", "t_q"]), "local:feat/3"),
        ]
        for card, want in cases:
            self.assertEqual(self._key(card, [*cards, card]), want, card)

    def test_implement_to_implement_folds_only_for_same_unit_or_unstamped_pre_pr(self):
        def key(child_unit, parent_unit, **target):
            parent = _ua_card("t_p", "implement", unit=parent_unit, **target)
            child = _ua_card("t_c", "implement", unit=child_unit, parents=["t_p"])
            return self._key(child, [parent, child])

        self.assertEqual(key("u1", "u1", pr=("a/b", 9)), "pr:a/b#9")
        self.assertEqual(key("u1", "U1", branch="feat"), "local:feat")
        self.assertEqual(key("u1", "u1"), "card:t_p")
        for child_unit, parent_unit in (("u1", None), (None, "u1")):
            self.assertEqual(key(child_unit, parent_unit, pr=("a/b", 9)), "card:t_c")
            self.assertEqual(key(child_unit, parent_unit), "card:t_c")
        self.assertEqual(key(None, None, pr=("a/b", 9)), "card:t_c")
        self.assertEqual(key(None, None, branch="feat"), "card:t_c")
        self.assertEqual(key(None, None), "card:t_p")
        for withheld in ("holdout/x", "HOLDOUT", "  ", "", 7):
            self.assertEqual(key(withheld, withheld, pr=("a/b", 9)), "card:t_c", withheld)
            self.assertEqual(key("u1", withheld, pr=("a/b", 9)), "card:t_c", withheld)

    def test_verify_links_keep_inheriting_without_conflicting_unit(self):
        impl = _ua_card("t_i", "implement", unit="u1", pr=("a/b", 4))
        rej = _ua_card("t_v", "verify-diff", unit="u1", pr=("a/b", 4))
        bare = _ua_card("t_j", "implement", branch="x")
        cards = [impl, rej, bare]
        for card, want in (
            (_ua_card("t_r", "implement", parents=["t_v"]), "pr:a/b#4"),
            (_ua_card("t_r", "implement", unit="U1", parents=["t_v"]), "pr:a/b#4"),
            (_ua_card("t_w", "verify-blackbox", parents=["t_i"]), "pr:a/b#4"),
            (_ua_card("t_w", "verify-diff", unit="u9", parents=["t_j"]), "local:x"),
        ):
            self.assertEqual(self._key(card, [*cards, card]), want, card)

    def test_cross_unit_pre_pr_build_never_supersedes_parent_reject(self):
        impl = _ua_card("t_i", "implement", unit="u2", pr=("a/b", 123), created=1)
        rej = _ua_card("t_r", "verify-diff", unit="u2", verdict="reject", parents=["t_i"], created=2)
        nxt = _ua_card("t_n", "implement", status="running", unit="u3", parents=["t_i"], created=3)
        self.assertEqual(self._count([impl, rej, nxt]), 1)
        retry = _ua_card("t_n", "implement", status="running", unit="u2", parents=["t_i"], created=3)
        self.assertEqual(self._count([impl, rej, retry]), 0)

    def test_superseded_helper_ignores_non_open_verdicts(self):
        from factonio.metrics.cards import _is_superseded_verdict

        newer = _ua_card("t_n", "implement", pr=("a/b", 1), created=99)
        for verdict in ("pass", None, "weird"):
            card = _ua_card("t_c", "verify-diff", verdict=verdict, pr=("a/b", 1))
            self.assertFalse(_is_superseded_verdict(card, [card, newer]))
        for verdict in ("reject", "fail", "block", "changes_requested", "inconclusive"):
            card = _ua_card("t_c", "verify-diff", verdict=verdict, pr=("a/b", 1))
            self.assertTrue(_is_superseded_verdict(card, [card, newer]), verdict)
            self.assertFalse(_is_superseded_verdict(card, [card]), verdict)


def _seed_unresolved_attention_db(db_path: Path, now_ts: float) -> None:
    rows = [
        # (id, title, status, skill, created offset, run metadata)
        ("t_i1", "[implement] Unit A", "done", "factonio:implement", 0, {"repo": "acme/api", "pr_number": 7}),
        ("t_d1", "[verify:diff] acme/api#7", "done", "factonio:verify-diff", 10, {"verdict": "reject"}),
        ("t_b1", "[verify:blackbox] acme/api#7", "done", "factonio:verify-blackbox", 11, {"verdict": "inconclusive"}),
        ("t_i2", "[implement] Unit A fix", "running", "factonio:implement", 20, {"repo": "acme/api", "pr_number": 7}),
        ("t_d2", "[verify:diff] acme/api#8", "done", "factonio:verify-diff", 30, {"verdict": "reject"}),
        ("t_blk", "[implement] Unit C", "blocked", "factonio:implement", 40, None),
        ("t_both", "[verify:diff] acme/api#9", "blocked", "factonio:verify-diff", 50, {"verdict": "reject"}),
        ("t_arch", "[verify:diff] acme/api#10", "archived", "factonio:verify-diff", 60, {"verdict": "reject"}),
        ("t_arch_blk", "[implement] Archived", "archived", "factonio:implement", 61, None),
    ]
    with _kanban_conn(db_path) as conn:
        for tid, title, status, skill, offset, meta in rows:
            created = now_ts - 1000 + offset
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at)"
                " VALUES (?, ?, 'factonio', ?, 'ws-ua', 'sess_ua', ?, ?, ?)",
                (tid, title, status, json.dumps([skill]), created, created),
            )
            if meta is not None:
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                    " VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                    (tid, created, created + 5, json.dumps(meta)),
                )


class TestUnresolvedAttentionApi(_SeededHome):
    """`counts.unresolved_attention` on `thread_cards`, `GET /cards` and `GET /status`."""

    @classmethod
    def seed_home(cls, home: Path, now_ts: float) -> None:
        _seed_unresolved_attention_db(home / "kanban.db", now_ts)

    LEGACY_KEYS = ("running", "blocked", "triage", "ready", "done", "todo", "review",
                   "rejected", "inconclusive", "attention", "total")

    def _assert_counts(self, counts: dict) -> None:
        for key in self.LEGACY_KEYS:
            self.assertIn(key, counts)
        # t_d1 / t_b1 are superseded by the newer fix implement t_i2 on acme/api#7; t_d2 (PR #8) stays
        # open; t_blk is blocked; t_both is blocked AND rejected (counted once); archived cards excluded.
        self.assertEqual(counts["unresolved_attention"], 3)
        self.assertIs(type(counts["unresolved_attention"]), int)
        self.assertEqual(counts["total"], 7)
        self.assertEqual(counts["attention"], 2 + 3 + 1)  # legacy sum unchanged: blocked + rejected + inconclusive

    def test_thread_cards_and_empty_db(self):
        from factonio import metrics

        self.assertEqual(metrics.thread_cards(self.home / "missing.db")["counts"]["unresolved_attention"], 0)
        self._assert_counts(metrics.thread_cards(self.home / "kanban.db")["counts"])

    def test_status_and_cards_endpoints_expose_unresolved_attention(self):
        client = _api()
        r_status = client.get("/api/plugins/factonio/status")
        self.assertEqual(r_status.status_code, 200, r_status.text)
        self._assert_counts(r_status.json()["counts"])
        r_cards = client.get("/api/plugins/factonio/cards?workstream=ws-ua")
        self.assertEqual(r_cards.status_code, 200, r_cards.text)
        self._assert_counts(r_cards.json()["counts"])
        self.assertNotIn("t_arch", {c["id"] for c in r_cards.json()["cards"]})

    def test_unresolved_attention_adds_no_sql_queries(self):
        from unittest import mock

        from factonio import metrics
        from factonio.metrics import cards as cards_mod

        real_open = metrics._open_ro

        def traced_run(db_path):
            statements: list[str] = []

            def open_traced(path):
                conn = real_open(path)
                if conn is not None:
                    conn.set_trace_callback(statements.append)
                return conn

            with mock.patch("factonio.metrics._open_ro", side_effect=open_traced):
                result = metrics.thread_cards(db_path)
            return statements, result["counts"]["unresolved_attention"]

        with_count, value = traced_run(self.home / "kanban.db")
        with mock.patch.object(cards_mod, "_unresolved_attention_count", return_value=0):
            without_count, stub = traced_run(self.home / "kanban.db")
        self.assertEqual((value, stub), (3, 0))
        self.assertTrue(with_count)
        self.assertEqual(with_count, without_count)


def _seed_session_scope_cards(db_path: Path, cards: list[tuple[str, str, str, str, str | None]],
                              subs: list[tuple[str, str]]) -> None:
    """``(id, assignee, status, workstream, session_id)`` cards plus ``(task_id, chat_id)`` notify subscriptions."""
    with _kanban_conn(db_path) as conn:
        for i, (card_id, assignee, status, workstream, session_id) in enumerate(cards):
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (card_id, f"[implement] {card_id}", assignee, status, workstream, session_id,
                 json.dumps(["factonio:implement"]), 100 + i),
            )
        for task_id, chat_id in subs:
            conn.execute(
                "INSERT INTO kanban_notify_subs (task_id, platform, chat_id, created_at) VALUES (?, 'desktop', ?, 1)",
                (task_id, chat_id),
            )


class TestCardsStrictSessionScope(_SeededHome):
    """`GET /cards?session_id=` never leaks another session's live workstream."""

    CARDS = [
        # An archived card in sess_old reuses the workstream that sess_new is live in.
        ("t_arch", "factonio", "archived", "ws-reused", "sess_old"),
        ("t_new", "factonio", "running", "ws-reused", "sess_new"),
        # A non-Factonio task in sess_other shares a live Factonio workstream of sess_b.
        ("t_foreign", "other-agent", "running", "ws-shared", "sess_other"),
        ("t_fact", "factonio", "running", "ws-shared", "sess_b"),
        # Subscriptions: an archived subscribed card must not seed; a live one keeps its workstream siblings.
        ("t_sub_arch", "factonio", "archived", "ws-sub-old", None),
        ("t_sub_new", "factonio", "running", "ws-sub-old", "sess_y"),
        ("t_sub_live", "factonio", "running", "ws-sub-live", None),
        ("t_sub_sib", "factonio", "todo", "ws-sub-live", "sess_z"),
        ("t_sub_foreign", "other-agent", "running", "ws-sub-foreign", None),
        ("t_sub_foreign_sib", "factonio", "running", "ws-sub-foreign", "sess_w"),
    ]
    SUBS = [("t_sub_arch", "sess_sub_old"), ("t_sub_live", "sess_sub_live"), ("t_sub_foreign", "sess_sub_foreign")]

    @classmethod
    def seed_home(cls, home: Path, now_ts: float) -> None:
        _seed_session_scope_cards(home / "kanban.db", cls.CARDS, cls.SUBS)

    def _scoped_ids(self, client, session_id):
        r = client.get("/api/plugins/factonio/cards", params={"session_id": session_id})
        self.assertEqual(r.status_code, 200, r.text)
        return sorted(c["id"] for c in r.json()["cards"]), r.json()["counts"]["total"]

    def test_archived_and_foreign_tasks_never_seed_a_workstream(self):
        client = _api()
        for session_id in ("sess_old", "sess_other", "sess_sub_old", "sess_sub_foreign", "sess_unknown"):
            with self.subTest(session_id=session_id):
                self.assertEqual(self._scoped_ids(client, session_id), ([], 0))
        # Live Factonio cards keep direct, workstream-sibling and subscription discovery.
        self.assertEqual(self._scoped_ids(client, "sess_new"), (["t_new"], 1))
        self.assertEqual(self._scoped_ids(client, "sess_b"), (["t_fact"], 1))
        self.assertEqual(self._scoped_ids(client, "sess_sub_live"), (["t_sub_live", "t_sub_sib"], 2))
        self.assertEqual(self._scoped_ids(client, "sess_z"), (["t_sub_live", "t_sub_sib"], 2))

    def test_blank_session_id_fails_closed_but_omitted_lists_all(self):
        client = _api()
        for blank in ("", " ", "\t \n"):
            with self.subTest(session_id=blank):
                self.assertEqual(self._scoped_ids(client, blank), ([], 0))
        r_all = client.get("/api/plugins/factonio/cards")
        self.assertEqual(r_all.status_code, 200, r_all.text)
        self.assertEqual(
            sorted(c["id"] for c in r_all.json()["cards"]),
            ["t_fact", "t_new", "t_sub_foreign_sib", "t_sub_live", "t_sub_new", "t_sub_sib"],
        )
        # A padded session ID scopes to the trimmed ID.
        self.assertEqual(self._scoped_ids(client, "  sess_new "), (["t_new"], 1))


class TestCardsSessionAndWorkstreamEdges(_SeededHome):
    """`session_id` stays enforced next to `workstream`, and blank workstreams never seed a session scope."""

    CARDS = [
        ("t_a", "factonio", "running", "ws-a", "sess_a"),
        ("t_b", "factonio", "running", "ws-b", "sess_b"),
        # Live cards with a whitespace-only workstream in two different sessions.
        ("t_blank_q", "factonio", "running", "   ", "sess_q"),
        ("t_blank_r", "factonio", "running", "   ", "sess_r"),
    ]

    @classmethod
    def seed_home(cls, home: Path, now_ts: float) -> None:
        _seed_session_scope_cards(home / "kanban.db", cls.CARDS, [])

    def _get(self, client, **params):
        r = client.get("/api/plugins/factonio/cards", params=params)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        return sorted(c["id"] for c in body["cards"]), body

    def test_session_id_and_workstream_are_both_enforced(self):
        client = _api()
        ids, body = self._get(client, session_id="sess_a", workstream="ws-b")
        self.assertEqual(ids, [])
        self.assertEqual(body["counts"]["total"], 0)
        self.assertEqual(body["workstreams"], {}, "a foreign workstream's context must not ride along")
        self.assertEqual(body["arenas"], [])
        self.assertEqual(self._get(client, session_id="sess_a", workstream="ws-a")[0], ["t_a"])
        # A blank session_id fails closed even next to a workstream.
        ids, body = self._get(client, session_id="  ", workstream="ws-a")
        self.assertEqual((ids, body["workstreams"], body["arenas"]), ([], {}, []))
        # Without session_id, workstream alone keeps its Dashboard contract.
        ids, body = self._get(client, workstream="ws-b")
        self.assertEqual(ids, ["t_b"])
        self.assertIn("ws-b", body["workstreams"])

    def test_blank_workstream_never_seeds_cross_session_siblings(self):
        client = _api()
        self.assertEqual(self._get(client, session_id="sess_q")[0], ["t_blank_q"])
        self.assertEqual(self._get(client, session_id="sess_r")[0], ["t_blank_r"])

    def test_status_tool_with_explicit_workstream_ignores_the_calling_session(self):
        from factonio.entrypoints import agent_tools

        res = agent_tools._tool_status({"workstream": "ws-b"}, session_id="sess_a")
        self.assertEqual([c["id"] for c in res["cards"]], ["t_b"])
        res = agent_tools._tool_status({}, session_id="sess_a")
        self.assertEqual([c["id"] for c in res["cards"]], ["t_a"])


# --- Units, unified Retries and read-only Workstream closure (metrics, Dashboard API, repo registry) -------

IMPL_SKILLS = json.dumps(["factonio:implement"])


def _unit_body(unit: str | None, extra: str = "") -> str:
    return (f"- Unit: `{unit}`\n" if unit is not None else "") + extra + "Implement the thing.\n"


def _seed_unit_cards(db: Path, cards: list[dict[str, Any]], now: float) -> None:
    """Implement cards: ``{id, workstream, status, unit|body, runs: [metadata...], created, failures}``."""
    with _kanban_conn(db) as conn:
        for i, c in enumerate(cards):
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, body,"
                " consecutive_failures, result) VALUES (?, ?, 'factonio', ?, ?, 'sess_u', ?, ?, ?, ?, ?)",
                (c["id"], c.get("title", f"[implement] {c['id']}"), c.get("status", "done"), c.get("workstream", "ws-u"),
                 c.get("skills", IMPL_SKILLS), c.get("created", now - 5000 + i),
                 c.get("body", _unit_body(c.get("unit"))), c.get("failures", 0), c.get("result")),
            )
            for meta in c.get("runs", []):
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                    " VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                    (c["id"], now - 4000, now - 3900, json.dumps(meta)),
                )


def _pr_meta(number: int, repo: str = "acme/api") -> dict[str, Any]:
    return {"repo": repo, "pr_number": number}


class TestThreadCardUnitFields(unittest.TestCase):
    def test_cards_carry_unit_and_retries_without_breaking_legacy(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [
                {"id": "t_a", "unit": "auth-flow", "runs": [{}, {}, {}]},
                {"id": "t_legacy", "body": "plain legacy body\n", "runs": [{}]},
                {"id": "t_bad", "body": "- Unit: `Bad Slug`\n"},
                {"id": "t_conflict", "body": "- Unit: `a`\n- Unit: `b`\n"},
                {"id": "t_hold", "body": "- Unit: `holdout`\n", "runs": [{}, {}]},
            ], now)
            cards = {c["id"]: c for c in metrics.thread_cards(db, workstream="ws-u")["cards"]}
            self.assertEqual((cards["t_a"]["unit"], cards["t_a"]["retries"], cards["t_a"]["runs"]), ("auth-flow", 2, 3))
            self.assertEqual((cards["t_legacy"]["unit"], cards["t_legacy"]["retries"]), (None, 0))
            self.assertEqual((cards["t_bad"]["unit"], cards["t_bad"]["retries"]), (None, 0))
            self.assertIsNone(cards["t_conflict"]["unit"])
            self.assertEqual((cards["t_hold"]["unit"], cards["t_hold"]["retries"]), (None, 1))

    def test_cards_api_surfaces_unit_and_workstream_units(self):
        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            _seed_unit_cards(home / "kanban.db", [{"id": "t_a", "unit": "u1", "runs": [{}, {}]}], now)
            client = _api()
            body = client.get("/api/plugins/factonio/cards?workstream=ws-u").json()
            self.assertEqual(body["cards"][0]["unit"], "u1")
            self.assertEqual(body["cards"][0]["retries"], 1)
            ws = body["workstreams"]["ws-u"]
            self.assertEqual(ws["units"]["u1"]["retries"], 1)
            self.assertEqual((ws["closed"], ws["closed_reason"]), (False, None))


class TestWorkstreamUnitProjection(unittest.TestCase):
    REPOS = {"acme-api": {"repo": "acme/api", "slug": "acme-api", "max_retries": 2, "max_fix_rounds": 5}}

    def _merge(self, number: int, workstream: str = "ws-u") -> None:
        from factonio import trail

        trail.log_decision("land_change", workstream=workstream, repo_slug="acme/api", phase="merge",
                           evidence={"change_id": number}, result="merged")

    def test_units_unify_repeat_build_cards_and_runs(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _write_registry(home, self.REPOS, None)
            _seed_unit_cards(db, [
                {"id": "t_1", "unit": "auth", "runs": [_pr_meta(7)]},
                {"id": "t_2", "unit": "auth", "status": "archived", "runs": [_pr_meta(7), {}]},
                {"id": "t_3", "unit": "auth", "status": "cancelled"},  # never ran: excluded
                {"id": "t_4", "unit": "billing", "status": "running", "runs": [_pr_meta(8)]},
                {"id": "t_5", "body": "legacy\n", "runs": [_pr_meta(9)]},
            ], now)
            ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
            self.assertEqual((ws["max_retries"], "max_fix_rounds" in ws), (2, False))
            self.assertEqual(set(ws["units"]), {"auth", "billing"})
            self.assertEqual(ws["units"]["auth"], {
                "card_ids": ["t_1", "t_2"], "card_count": 2, "run_count": 3, "executions": 3, "retries": 2,
                "max_retries": 2, "retries_remaining": 0, "budget_exhausted": True,
            })
            self.assertEqual(
                {k: ws["units"]["billing"][k] for k in ("retries", "retries_remaining", "budget_exhausted")},
                {"retries": 0, "retries_remaining": 2, "budget_exhausted": False},
            )
            self.assertEqual((ws["closed"], ws["closed_reason"]), (False, None))

    def test_between_units_when_every_unit_merged_and_the_planned_count_is_unknown(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _write_registry(home, self.REPOS, None)
            _seed_unit_cards(db, [
                {"id": "t_1", "unit": "auth", "runs": [_pr_meta(7)]},
                {"id": "t_2", "body": "legacy\n", "runs": [_pr_meta(9)]},
            ], now)
            self._merge(7)
            ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
            self.assertEqual((ws["closed"], ws["closed_reason"]), (False, None))  # PR 9 not merged yet
            self._merge(9)
            ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
            self.assertEqual((ws["closed"], ws["closed_reason"], ws["waiting_reason"]), (False, None, "between_units"))
            self.assertEqual(ws["units"]["auth"]["retries"], 0)

    def test_no_stamps_no_units_and_read_only(self):
        from factonio import metrics, trail

        now = time.time()
        with isolated_hermes_home(fresh=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [{"id": "t_1", "body": "legacy\n", "runs": [{}]}], now)
            before = db.read_bytes()
            ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
            self.assertEqual((ws["units"], ws["closed"], ws["max_retries"]), ({}, False, None))
            self.assertEqual(db.read_bytes(), before)
            self.assertFalse(trail.trail_db_path().exists())
            self.assertFalse((home / "config.yaml").exists())
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

    def test_unreadable_workstream_query_fails_closed(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _write_registry(home, self.REPOS, None)
            _seed_unit_cards(db, [{"id": "t_1", "unit": "auth", "runs": [_pr_meta(7)]}], now)
            self._merge(7)
            for state in ("unreadable", "missing"):
                with self.subTest(state=state), \
                        mock.patch("factonio.metrics.cards.query_workstream_cards", return_value=(state, [], {})):
                    ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
                    self.assertEqual((ws["closed"], ws["closed_reason"], ws["units"]), (False, None, {}))
            ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
            self.assertEqual((ws["closed"], ws["waiting_reason"]), (False, "between_units"))

    def test_closure_and_merges_independent_of_card_page(self):
        from factonio import metrics, trail

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [
                {"id": "t_1", "unit": "auth", "runs": [_pr_meta(7)]},
                {"id": "t_2", "unit": "billing", "runs": [_pr_meta(8)]},
                {"id": "t_3", "unit": "search", "runs": [_pr_meta(9)]},
            ], now)
            for number in (7, 8, 9):  # workstream-less rows: correlated only through a card's PR
                trail.log_decision("land_change", repo_slug="acme/api", phase="merge",
                                   evidence={"change_id": number}, result="merged")
            expected = [{"repo": "acme/api", "number": n, "ts": mock.ANY} for n in (7, 8, 9)]
            for limit in (1, 2, 100):
                with self.subTest(limit=limit):
                    out = metrics.thread_cards(db, workstream="ws-u", limit=limit)
                    self.assertEqual(len(out["cards"]), min(limit, 3))
                    ws = out["workstreams"]["ws-u"]
                    self.assertEqual((ws["closed"], ws["waiting_reason"]), (False, "between_units"))
                    self.assertEqual(sorted(ws["merged_prs"], key=lambda m: m["number"]), expected)
                    self.assertEqual(set(ws["units"]), {"auth", "billing", "search"})

    def test_retry_limit_independent_of_card_page(self):
        now = time.time()
        stamp = "- Repository: `acme/api` (`/src/api`)\n"
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _write_registry(home, {"acme-api": {"repo": "acme/api", "slug": "acme-api", "max_retries": 2}}, None)
            _seed_unit_cards(db, [
                {"id": "t_1", "workstream": "ws-retry", "unit": "auth", "runs": [_pr_meta(10), _pr_meta(10)]},
                {"id": "t_2", "workstream": "ws-retry", "unit": "auth", "runs": [_pr_meta(10)]},
                {"id": "t_3", "workstream": "ws-retry", "status": "blocked", "body": _unit_body("auth", stamp)},
            ], now)
            client = _api()
            for limit in (1, 100):
                with self.subTest(limit=limit):
                    body = client.get(f"/api/plugins/factonio/cards?workstream=ws-retry&limit={limit}").json()
                    self.assertEqual(body["cards"][0]["id"], "t_3")
                    self.assertIsNone(body["cards"][0]["pr"])
                    ws = body["workstreams"]["ws-retry"]
                    self.assertEqual((ws["max_retries"], "max_fix_rounds" in ws), (2, False))
                    auth = ws["units"]["auth"]
                    self.assertEqual((auth["executions"], auth["retries"]), (4, 3))
                    self.assertEqual((auth["max_retries"], auth["retries_remaining"], auth["budget_exhausted"]),
                                     (2, 0, True))

    def test_local_target_retry_limit_independent_of_card_page(self):
        from factonio import metrics

        now = time.time()
        handoff = {"publish_policy": "ask", "repo": "acme/api", "branch": "feat/auth",
                   "base_branch": "main", "head_sha": "a" * 40}
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _write_registry(home, {"acme-api": {"repo": "acme/api", "slug": "acme-api", "max_fix_rounds": 7}}, None)
            _seed_unit_cards(db, [
                {"id": "t_local", "workstream": "zz-local", "unit": "auth", "runs": [handoff], "created": now - 500},
                {"id": "t_newer", "workstream": "zz-local", "body": "Plain follow-up.\n", "created": now - 100},
            ], now)
            before = db.read_bytes()
            pages = {limit: metrics.thread_cards(db, workstream="zz-local", limit=limit) for limit in (1, 100)}
            self.assertEqual([c["id"] for c in pages[1]["cards"]], ["t_newer"])
            local = {c["id"]: c for c in pages[100]["cards"]}["t_local"]
            self.assertIsNone(local["pr"])
            self.assertEqual(local["local_target"]["repo"], "acme/api")
            ws = pages[1]["workstreams"]["zz-local"]
            self.assertEqual(ws, pages[100]["workstreams"]["zz-local"])
            self.assertEqual((ws["max_retries"], "max_fix_rounds" in ws, ws["units"]["auth"]["max_retries"]), (7, False, 7))
            self.assertEqual(db.read_bytes(), before)

    def test_snapshot_rows_keep_both_card_targets(self):
        from factonio.metrics import cards as metric_cards

        now = time.time()
        handoff = {"repo": "acme/api", "branch": "feat/x", "head_sha": "b" * 40}
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [
                {"id": "t_pr", "workstream": "zz-t", "runs": [_pr_meta(7)]},
                {"id": "t_loc", "workstream": "zz-t", "runs": [handoff]},
            ], now)
            snapshot = metric_cards._workstream_snapshot(db, "zz-t", "factonio")
            assert snapshot is not None
            rows = {r["id"]: r for r in snapshot[0]}
            self.assertEqual((rows["t_pr"]["pr"]["number"], rows["t_pr"]["local_target"]), (7, None))
            self.assertIsNone(rows["t_loc"]["pr"])
            self.assertEqual(rows["t_loc"]["local_target"]["head_sha"], "b" * 40)

    def test_investigation_mode_and_closure_independent_of_card_page(self):
        from factonio import metrics, trail

        now = time.time()
        define = json.dumps(["factonio:define"])
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            report = home / "plugin-data" / "factonio" / "runs" / "ws-inv" / "investigation.md"
            report.parent.mkdir(parents=True)
            report.write_text("# Findings\n", encoding="utf-8")
            _seed_unit_cards(db, [
                {"id": "t_old", "workstream": "ws-inv", "skills": define, "title": "[define] [investigate] why slow",
                 "body": "- Mode: `investigate`\nInvestigate.\n", "created": now - 500},
                {"id": "t_new", "workstream": "ws-inv", "skills": define, "title": "[define] follow-up",
                 "body": "Plain follow-up.\n", "created": now - 100},
            ], now)
            pages = {limit: metrics.thread_cards(db, workstream="ws-inv", limit=limit) for limit in (1, 100)}
            self.assertEqual([c["id"] for c in pages[1]["cards"]], ["t_new"])
            self.assertEqual(len(pages[100]["cards"]), 2)
            ws = pages[1]["workstreams"]["ws-inv"]
            self.assertEqual(ws, pages[100]["workstreams"]["ws-inv"])
            self.assertEqual((ws["mode"], ws["read_only"], ws["report_exists"]), ("investigate", True, True))
            self.assertNotIn("report_path", ws)
            self.assertEqual((ws["closed"], ws["closed_reason"]), (True, "investigation_complete"))
            self.assertEqual(pages[1]["cards"][0]["workstream_mode"], "investigate")

            trail.log_decision("start_workstream", workstream="ws-inv", evidence={"mode": "feature"})
            pages = {limit: metrics.thread_cards(db, workstream="ws-inv", limit=limit) for limit in (1, 100)}
            ws = pages[1]["workstreams"]["ws-inv"]
            self.assertEqual(ws, pages[100]["workstreams"]["ws-inv"])
            self.assertEqual((ws["mode"], ws["read_only"], ws["report_exists"]), ("feature", False, False))
            self.assertFalse(ws["closed"])

    def test_retry_limit_from_body_repository_stamp_only(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _write_registry(home, {"acme-api": {"repo": "acme/api", "max_retries": 3}}, None)
            _seed_unit_cards(db, [
                {"id": "t_1", "workstream": "ws-x", "unit": "auth", "body": _unit_body("auth", "- Repository: `acme/api`\n")},
                {"id": "t_2", "workstream": "ws-x", "body": "- Repository: `ghost/nope`\n"},
                {"id": "t_3", "workstream": "ws-x", "body": "Repository: `acme/api` mentioned in prose\n"},
            ], now)
            for limit in (1, 100):
                ws = metrics.thread_cards(db, workstream="ws-x", limit=limit)["workstreams"]["ws-x"]
                self.assertEqual(ws["max_retries"], 3)
            _seed_unit_cards(db, [{"id": "t_9", "workstream": "ws-y", "body": "- Repository: `ghost/nope`\n"}], now)
            self.assertIsNone(metrics.thread_cards(db, workstream="ws-y")["workstreams"]["ws-y"]["max_retries"])

    def test_missing_db_for_queried_workstream(self):
        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            db = home / "nope" / "kanban.db"
            ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
            self.assertEqual((ws["closed"], ws["units"]), (False, {}))
            self.assertFalse(db.parent.exists())

    def test_retry_limit_precedence_and_fail_closed(self):
        from factonio import metrics

        now = time.time()
        cases = [
            ({"max_retries": 4, "max_fix_rounds": 2}, None, 4),
            ({"max_fix_rounds": 2}, None, 2),
            ({}, {"default_max_retries": 6, "default_max_fix_rounds": 2}, 6),
            ({}, {"default_max_fix_rounds": 2}, 2),
            ({"max_retries": None, "max_fix_rounds": 2}, None, None),
            ({"max_retries": 0}, None, None),
            ({}, {"default_max_retries": "x", "default_max_fix_rounds": 2}, None),
        ]
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [{"id": "t_1", "unit": "auth", "runs": [_pr_meta(7), {}]}], now)
            for overrides, settings, expected in cases:
                with self.subTest(overrides=overrides, settings=settings):
                    (home / "config.yaml").unlink(missing_ok=True)
                    _write_registry(home, {"acme-api": {"repo": "acme/api", **overrides}}, settings)
                    ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
                    self.assertEqual((ws["max_retries"], "max_fix_rounds" in ws), (expected, False))
                    unit = ws["units"]["auth"]
                    self.assertEqual(unit["max_retries"], expected)
                    if expected is None:
                        self.assertEqual((unit["retries_remaining"], unit["budget_exhausted"]), (None, None))

    def test_corrupt_config_fails_closed(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            (home / "config.yaml").write_text("plugins: [unclosed\n", encoding="utf-8")
            _seed_unit_cards(db, [{"id": "t_1", "unit": "auth", "runs": [_pr_meta(7)]}], now)
            ws = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]
            self.assertEqual((ws["max_retries"], "max_fix_rounds" in ws, ws["units"]["auth"]["max_retries"]),
                             (None, False, None))
            self.assertEqual((home / "config.yaml").read_text(encoding="utf-8"), "plugins: [unclosed\n")


class TestReworkUnits(unittest.TestCase):
    def test_repeat_build_cards_count_as_unit_retries(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [
                {"id": "t_a1", "unit": "auth", "runs": [{}]},
                {"id": "t_a2", "unit": "auth", "runs": [{}, {}]},
                {"id": "t_b1", "workstream": "ws-v", "unit": "auth", "runs": [{}]},  # same slug, other workstream
                {"id": "t_l1", "body": "legacy\n", "runs": [{}]},
                {"id": "t_l2", "body": "legacy\n"},  # never ran: not a Unit
                {"id": "t_s1", "unit": "solo", "status": "todo"},  # stamped but never ran: not counted
            ], now)
            rework = metrics.compute_metrics(db, range_key="all", now=now)["rework"]
            self.assertEqual(rework, {
                "avg_runs_per_build_card": round(5 / 4, 2),
                "cards_with_rework": 1,
                "first_pass_rate": round(2 / 3, 3),
                "units_total": 3,
                "units_with_retries": 1,
                "total_retries": 2,
                "avg_retries_per_unit": round(2 / 3, 2),
                "avg_executions_per_unit": round(5 / 3, 2),
            })

    def test_legacy_only_board_matches_per_card_counts(self):
        from factonio import metrics

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [
                {"id": "t_1", "body": "x\n", "runs": [{}, {}]},
                {"id": "t_2", "body": "x\n", "runs": [{}]},
                {"id": "t_3", "body": "x\n"},
            ], now)
            rework = metrics.compute_metrics(db, range_key="all", now=now)["rework"]
            self.assertEqual((rework["avg_runs_per_build_card"], rework["cards_with_rework"],
                              rework["first_pass_rate"]), (1.5, 1, 0.5))
            self.assertEqual((rework["units_total"], rework["total_retries"]), (2, 1))

    def test_queued_repeat_build_cards_count_as_one_unit_with_a_retry(self):
        from factonio import metrics

        now = time.time()
        cases = [
            ([{"id": "t_q1", "unit": "auth", "status": "ready"}, {"id": "t_q2", "unit": "auth", "status": "ready"}],
             {"units_total": 1, "units_with_retries": 1, "total_retries": 1, "cards_with_rework": 1,
              "avg_executions_per_unit": 2, "avg_runs_per_build_card": None}),
            ([{"id": "t_q1", "unit": "auth", "status": "ready"}],
             {"units_total": 0, "units_with_retries": 0, "total_retries": 0, "cards_with_rework": 0,
              "avg_executions_per_unit": None}),
            ([{"id": "t_c1", "unit": "auth", "status": "cancelled"}, {"id": "t_q2", "unit": "auth", "status": "ready"}],
             {"units_total": 0, "units_with_retries": 0, "total_retries": 0, "cards_with_rework": 0}),
        ]
        for cards, expected in cases:
            with self.subTest(cards=[c["id"] for c in cards]), isolated_hermes_home(stores=True) as home:
                db = home / "kanban.db"
                _seed_unit_cards(db, cards, now)
                rework = metrics.compute_metrics(db, range_key="all", now=now)["rework"]
                self.assertEqual({k: rework[k] for k in expected}, expected)
                units = metrics.thread_cards(db, workstream="ws-u")["workstreams"]["ws-u"]["units"]
                self.assertEqual(sum(u["retries"] for u in units.values()), rework["total_retries"])

    def test_empty_board_has_additive_keys(self):
        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            rework = metrics.compute_metrics(home / "kanban.db", range_key="all")["rework"]
            self.assertEqual(rework, {
                "avg_runs_per_build_card": None, "cards_with_rework": 0, "first_pass_rate": None,
                "units_total": 0, "units_with_retries": 0, "total_retries": 0,
                "avg_retries_per_unit": None, "avg_executions_per_unit": None,
            })


class TestMechanicalChecksCanonicalKeys(unittest.TestCase):
    def _rows(self, evidence: dict[str, Any]) -> list[dict[str, Any]]:
        from factonio import metrics
        from factonio.metrics import kpi

        row = {"decision": "spawn_verify", "workstream": "ws", "evidence": {"blackbox_mode": "mechanical_only",
                                                                         **evidence}}
        with mock.patch.object(metrics, "query_decisions", return_value=[row]):
            return kpi._mechanical_checks_rows(workstream=None, since=None, trail_db=None)

    def test_rows_skip_canonical_behavior_task(self):
        self.assertEqual(len(self._rows({"verify_code_task_id": "t_d"})), 1)
        self.assertEqual(self._rows({"verify_code_task_id": "t_d", "verify_behavior_task_id": "t_b"}), [])
        self.assertEqual(self._rows({"verify_diff_task_id": "t_d", "verify_blackbox_task_id": "t_b"}), [])

    def test_row_verified_and_diff_cards_read_canonical_keys(self):
        from factonio.metrics import kpi

        sha = "a" * 40
        card = {"id": "t_d", "title": "[verify:diff] x", "assignee": "factonio", "workstream": "ws",
                "skills": json.dumps(["factonio:verify-diff"]), "result": None,
                "body": f"- Local branch target: `feat` (base=`main`, head=`{sha}`)\n"}
        receipt = {"ran": True, "ok": True}
        base = {"mechanical_checks_receipt": receipt, "branch": "feat", "base_branch": "main", "head_sha": sha,
                "_row_workstream": "ws"}
        diff_cards = {"t_d": card}
        self.assertTrue(kpi._mechanical_checks_row_verified({**base, "verify_code_task_id": "t_d"}, diff_cards))
        self.assertTrue(kpi._mechanical_checks_row_verified({**base, "verify_diff_task_id": "t_d"}, diff_cards))
        self.assertFalse(kpi._mechanical_checks_row_verified({**base, "verify_code_task_id": "t_x"}, diff_cards))
        for key in ("behavior_card_id", "blackbox_card_id"):
            self.assertFalse(kpi._mechanical_checks_row_verified({**base, "verify_code_task_id": "t_d", key: "t_b"},
                                                       diff_cards), key)
        self.assertTrue(kpi._in_assignee_scope({"verify_code_task_id": "t_d"}, diff_cards, "factonio"))
        self.assertFalse(kpi._in_assignee_scope({"verify_code_task_id": "t_d"}, diff_cards, "other"))

    def test_diff_card_lookup_by_canonical_id(self):
        from factonio.metrics import kpi

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            _seed_unit_cards(db, [{"id": "t_d", "body": "x\n"}, {"id": "t_e", "body": "y\n"}], now)
            found = kpi._mechanical_checks_diff_cards(db, [{"verify_code_task_id": "t_d"}, {"verify_diff_task_id": "t_e"},
                                                 {"verify_code_task_id": ""}, {"verify_code_task_id": 5}])
            self.assertEqual(set(found), {"t_d", "t_e"})


class TestDashboardRetryLimitsAndBuildPhase(unittest.TestCase):
    def _repos(self, home: Path, repos: dict, settings: dict | None) -> dict:
        _write_registry(home, repos, settings)
        return _api().get("/api/plugins/factonio/repos").json()

    def test_repo_defaults_and_serialized_limits(self):
        repos = {
            "a": {"repo": "acme/a", "max_retries": 7, "max_fix_rounds": 2},
            "b": {"repo": "acme/b", "max_fix_rounds": 2},
            "c": {"repo": "acme/c"},
            "d": {"repo": "acme/d", "max_retries": 0, "max_fix_rounds": 2},
        }
        with isolated_hermes_home(stores=True) as home:
            body = self._repos(home, repos, {"default_max_retries": 5, "default_max_fix_rounds": 4})
            self.assertEqual(set(body["defaults"]), {
                "merge_policy", "merge_method", "publish_policy", "max_retries", "design_provider", "design_approval",
                "default_rigor", "overlap_rebase_policy", "gate_verify_on_ci",
            })
            self.assertEqual(body["defaults"]["max_retries"], 5)
            got = {r["slug"]: r["max_retries"] for r in body["repos"]}
            self.assertEqual(got, {"a": 7, "b": 2, "c": 5, "d": None})

    def test_invalid_and_corrupt_defaults_fail_closed(self):
        with isolated_hermes_home(stores=True) as home:
            body = self._repos(home, {"c": {"repo": "acme/c"}}, {"default_max_retries": None})
            self.assertEqual((body["defaults"]["max_retries"], body["repos"][0]["max_retries"]), (None, None))
        with isolated_hermes_home(stores=True) as home:
            body = self._repos(home, {"c": {"repo": "acme/c"}}, None)
            self.assertEqual((body["defaults"]["max_retries"], body["repos"][0]["max_retries"]), (3, 3))
            self.assertFalse((home / "config.yaml").exists())

    def test_trail_decision_accepts_only_canonical_build(self):
        from factonio import trail

        url = "/api/plugins/factonio/trail/decisions"
        ok = {"decision": "approve_build", "why": "Looks right", "confirmed": True}
        with isolated_hermes_home(fresh=True):
            client = _api()
            for bad in ("BUILD", "Build", "bogus", "verify-code", " build", "implement"):
                with self.subTest(phase=bad):
                    self.assertEqual(client.post(url, json={**ok, "phase": bad}).status_code, 422)
            init_trail_store(absent=True)  # the reads above created none: only Workstream start does
            res = client.post(url, json={**ok, "phase": "build"})
            self.assertEqual(res.status_code, 201, res.text)
            self.assertEqual(res.json()["decision"]["phase"], "build")
            trail.log_decision("approve_build", phase="implement", why="historical row")
            rows = trail.query_decisions(phase="build")
            self.assertEqual(len(rows), 2)


class TestRegistryRetryAliases(unittest.TestCase):
    def _add(self, home: Path, **kw: Any) -> dict:
        from factonio.repos import add_repo

        local = home / "dev" / "sample"
        (local / ".git").mkdir(parents=True, exist_ok=True)
        return add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False, **kw)["repo"]

    def _seed_existing(self, home: Path, entry: dict) -> None:
        store = home / "plugin-data" / "factonio" / "repos.json"
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"acme-sample": {"slug": "acme-sample", "repo": "acme/sample", **entry}}))

    def _store(self, home: Path) -> str:
        return (home / "plugin-data" / "factonio" / "repos.json").read_text(encoding="utf-8")

    def test_settings_default_max_retries_on_add(self):
        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, None, {"default_max_retries": 6, "default_max_fix_rounds": 2})
            self.assertEqual(self._add(home)["max_retries"], 6)
        with isolated_hermes_home(stores=True) as home:
            _write_registry(home, None, {"default_max_fix_rounds": 2})
            self.assertEqual(self._add(home)["max_retries"], 2)

    def _effective(self, home: Path) -> tuple[int, int]:
        """(resolver limit, ``GET /repos`` ``max_retries``) for the seeded repo."""
        from factonio.config import config

        body = _api().get("/api/plugins/factonio/repos").json()
        served = {r["slug"]: r["max_retries"] for r in body["repos"]}["acme-sample"]
        return config.resolve_repo_max_retries(config.get_repo("acme/sample")), served

    def _stored(self, home: Path) -> dict:
        return json.loads(self._store(home))["acme-sample"]

    def test_existing_max_retries_wins_and_explicit_arg_wins(self):
        with isolated_hermes_home(stores=True) as home:
            self._seed_existing(home, {"max_retries": 4, "max_fix_rounds": 2})
            entry = self._add(home)
            self.assertEqual((entry["max_retries"], "max_fix_rounds" in entry), (4, False))
            self.assertEqual(self._effective(home), (4, 4))
            entry = self._add(home, max_retries=5)
            self.assertEqual(entry["max_retries"], 5)
            self.assertNotIn("max_fix_rounds", self._stored(home))
            self.assertEqual(self._effective(home), (5, 5))

    def test_update_rewrites_stale_max_fix_rounds(self):
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            self._seed_existing(home, {"max_retries": 4, "max_fix_rounds": 2})
            update_repo("acme-sample", merge_policy="ask")
            self.assertEqual((self._stored(home)["max_retries"], self._stored(home)["merge_policy"]), (4, "ask"))
            self.assertEqual(self._effective(home), (4, 4))
            for bad in (0, -1, "bad", True, None):
                with self.subTest(bad=bad):
                    before = self._store(home)
                    with self.assertRaises(ValueError):
                        update_repo("acme-sample", max_retries=bad)
                    self.assertEqual(self._store(home), before)
            update_repo("acme-sample", max_retries=6)
            self.assertEqual(self._stored(home)["max_retries"], 6)
            self.assertNotIn("max_fix_rounds", self._stored(home))
            self.assertEqual(self._effective(home), (6, 6))

    def test_invalid_explicit_add_keeps_max_retries(self):
        with isolated_hermes_home(stores=True) as home:
            self._seed_existing(home, {"max_retries": 4})
            for bad in (0, -1, "bad", True):
                with self.subTest(bad=bad):
                    before = self._store(home)
                    with self.assertRaises(ValueError):
                        self._add(home, max_retries=bad)
                    self.assertEqual(self._store(home), before)

    def test_patch_explicit_limit_takes_effect(self):
        from factonio.config import config

        with isolated_hermes_home(stores=True) as home:
            self._seed_existing(home, {"max_retries": 4, "max_fix_rounds": 2})
            client = _api()
            url = "/api/plugins/factonio/repos/acme-sample"
            before = self._store(home)
            res = client.patch(url, json={"confirmed": True, "max_fix_rounds": 8})
            self.assertEqual(res.status_code, 422, res.text)
            self.assertEqual(self._store(home), before)
            res = client.patch(url, json={"confirmed": True, "merge_policy": "ask"})
            self.assertEqual((res.status_code, res.json()["repo"]["max_retries"]), (200, 4))
            self.assertEqual(self._stored(home)["max_retries"], 4)
            res = client.patch(url, json={"confirmed": True, "max_retries": 8})
            self.assertEqual((res.status_code, res.json()["repo"]["max_retries"]), (200, 8), res.text)
            served = {r["slug"]: r["max_retries"] for r in client.get("/api/plugins/factonio/repos").json()["repos"]}
            self.assertEqual(served["acme-sample"], 8)
            self.assertEqual(config.resolve_repo_max_retries(config.get_repo("acme/sample")), 8)
            self.assertNotIn("max_fix_rounds", self._stored(home))

    def test_invalid_aliases_fail_closed_without_writes(self):
        for existing, settings in (
            ({"max_retries": None}, None),
            ({"max_retries": 0, "max_fix_rounds": 2}, None),
            ({"max_retries": True}, None),
            ({}, {"default_max_retries": "3"}),
            ({}, {"default_max_fix_rounds": 0}),
            ({}, {"default_max_retries": None, "default_max_fix_rounds": 2}),
        ):
            with self.subTest(existing=existing, settings=settings), isolated_hermes_home(stores=True) as home:
                self._seed_existing(home, existing)
                _write_registry(home, None, settings)
                before = self._store(home)
                with self.assertRaisesRegex(ValueError, "max_retries.* must be an integer >= 1"):
                    self._add(home)
                self.assertEqual(self._store(home), before)

    def test_corrupt_config_fails_closed_only_when_inheriting(self):
        with isolated_hermes_home(stores=True) as home:
            self._seed_existing(home, {})
            (home / "config.yaml").write_text("plugins: [unclosed\n", encoding="utf-8")
            before = self._store(home)
            with self.assertRaisesRegex(ValueError, "pass max_retries explicitly"):
                self._add(home)
            self.assertEqual(self._store(home), before)
            self.assertEqual(self._add(home, max_retries=2)["max_retries"], 2)
            self.assertEqual((home / "config.yaml").read_text(encoding="utf-8"), "plugins: [unclosed\n")

    def test_refresh_reapplies_existing_max_retries(self):
        from factonio.repos import registry

        options = ("auto", "auto", 3)
        refresh = registry._refresh_inherited_options
        kw = {"merge_policy": None, "publish_policy": registry._UNSET}
        self.assertEqual(refresh({"max_retries": 5, "max_fix_rounds": 2}, options, max_retries=registry._UNSET, **kw)[2], 5)
        self.assertEqual(refresh({"max_fix_rounds": 2}, options, max_retries=registry._UNSET, **kw)[2], 2)
        self.assertEqual(refresh({}, options, max_retries=registry._UNSET, **kw)[2], 3)
        self.assertEqual(refresh({"max_retries": 5}, ("auto", "auto", 9), max_retries=9, **kw)[2], 9)
        with self.assertRaises(ValueError):
            refresh({"max_retries": -1}, options, max_retries=registry._UNSET, **kw)


if __name__ == "__main__":
    unittest.main()
