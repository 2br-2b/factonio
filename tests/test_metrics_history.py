"""Clean-room tests for `trail.db` schema v2 long-term metric snapshots: the v1 -> v2 migration,
append-only `metric_snapshots`, best-effort capture and milestone hooks, `GET /metrics/history`,
the additive `/metrics` `history` block, `hermes factonio metrics`, read-only `trail.db` GET paths, and the
`metrics/` package facade seams."""

from __future__ import annotations

import ast
import contextlib
import gc
import importlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import ANY
import warnings
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests.test_trail import _api_client, _no_worker_env, _tools, bulk_trail_rows
from tests.test_verify_panel import TWO_VENDORS, _cli, _complete, _register
from tests.test_watchdog_metrics_api import _api, _pr_meta, _seed_kanban_db, _seed_unit_cards

_V1_META = "INSERT INTO schema_meta(key, value, updated_at) VALUES ('schema_version', ?, '2026-01-01T00:00:00.000000Z')"
# Frozen historical v1 DDL (pre-v4 `tenant` column and index), never the live `trail._SCHEMA_SQL`, so the legacy
# fixtures below really exercise the v4 `decisions.tenant -> decisions.workstream` rename.
_V1_SCHEMA_SQL = """
CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE decisions (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    tenant TEXT NOT NULL DEFAULT '',
    repo_slug TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT '',
    card_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'orchestrator',
    decision TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    result TEXT NOT NULL DEFAULT '',
    supersedes_id TEXT NULL REFERENCES decisions(id)
);
CREATE INDEX idx_decisions_tenant_ts ON decisions(tenant, ts);
CREATE INDEX idx_decisions_repo_ts ON decisions(repo_slug, ts);
CREATE INDEX idx_decisions_card ON decisions(card_id);
CREATE INDEX idx_decisions_supersedes ON decisions(supersedes_id);
CREATE TRIGGER trg_decisions_no_update BEFORE UPDATE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only: UPDATE is not allowed (log a superseding row instead)'); END;
CREATE TRIGGER trg_decisions_no_delete BEFORE DELETE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only: DELETE is not allowed'); END;
"""


def _decisions_schema(db: Path) -> tuple[list[str], set[str]]:
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(decisions)")]
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE tbl_name='decisions'")}
    return cols, names


# AI Verification-focused suite: the Mechanical Verification gate is stubbed to `skipped` (covered in tests/test_mechanical_verify_gate.py).
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

def _make_v1_store(db: Path, decisions: int = 0) -> list[tuple]:
    """Build a store exactly as v1 code left it (v1 DDL + `schema_version = "1"`), with decisions."""
    db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_V1_SCHEMA_SQL)
        conn.execute(_V1_META, ("1",))
        prev = None
        for i in range(decisions):
            row_id = f"d_{i:012x}"
            conn.execute(
                "INSERT INTO decisions(id, ts, tenant, repo_slug, phase, card_id, actor, decision, why, evidence_json, "
                "result, supersedes_id) VALUES (?, ?, ?, 'acme-api', 'verify', ?, 'orchestrator', ?, 'why', ?, 'ok', ?)",
                (row_id, f"2026-01-01T00:00:{i % 60:02d}.{i:06d}Z", f"t{i % 3}", f"t_{i}", f"decision_{i}",
                 json.dumps({"n": i}), prev if i % 5 == 4 else None),
            )
            prev = row_id
        conn.commit()
        return _dump_decisions(conn)


def _dump_decisions(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT * FROM decisions ORDER BY rowid").fetchall()]


def _meta(db: Path) -> dict[str, str]:
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        return {k: v for k, v, _ in conn.execute("SELECT key, value, updated_at FROM schema_meta").fetchall()}


def _snapshot_metrics(**kpis: Any) -> dict[str, Any]:
    return {"range": "all", **kpis}


_SNAPSHOT_CHILD = """
import sys, time
from pathlib import Path
from factonio import trail
db, go, tag = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
while not go.exists():
    time.sleep(0.001)
try:
    if tag.endswith("s"):
        trail.record_metric_snapshot({"cards_total": 1}, source="mp", workstream=tag, db_path=db)
    else:
        trail.log_decision("explicit:" + tag, workstream="mp", db_path=db)
except Exception as exc:
    print(repr(exc), file=sys.stderr)
    sys.exit(3)
"""


class TestSchemaV2Migration(unittest.TestCase):
    def test_fresh_store_is_v2_with_snapshot_table_indexes_and_triggers(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            trail.record_metric_snapshot(_snapshot_metrics(), source="manual")
            path = trail.trail_db_path()
            self.assertEqual(_meta(path)["schema_version"], "5")
            with contextlib.closing(trail._connect()) as conn:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(metric_snapshots)").fetchall()]
                self.assertEqual(tuple(cols), trail.SNAPSHOT_COLUMNS)
                self.assertEqual(cols[0], "id")
                self.assertEqual(cols[-1], "payload_json")
                triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
                self.assertEqual(triggers, {
                    "trg_decisions_no_update", "trg_decisions_no_delete",
                    "trg_metric_snapshots_no_update", "trg_metric_snapshots_no_delete",
                    "trg_decision_idempotency_no_update", "trg_decision_idempotency_no_delete",
                })
                indexed = set()
                for (idx,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='metric_snapshots' AND sql IS NOT NULL"
                ):
                    indexed.add(tuple(r[2] for r in conn.execute(f"PRAGMA index_info({idx})")))
                self.assertEqual(indexed, {("ts",), ("repo_slug", "ts"), ("workstream", "ts"), ("source", "ts")})
                types = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(metric_snapshots)").fetchall()}
                self.assertEqual(types["cards_total"], "INTEGER")
                self.assertEqual(types["code_pass_rate"], "REAL")
                self.assertEqual(types["median_verify_behavior_s"], "REAL")

    def test_v1_store_migrates_preserving_every_decision_idempotently(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = home / "legacy" / "trail.db"
            before = _make_v1_store(db, decisions=40)
            self.assertEqual(_meta(db)["schema_version"], "1")
            cols, names = _decisions_schema(db)
            self.assertIn("tenant", cols)
            self.assertIn("idx_decisions_tenant_ts", names)

            rows = trail.query_decisions(db_path=db, limit=1000)
            self.assertEqual(len(rows), 40)
            self.assertEqual({r["workstream"] for r in rows}, {"t0", "t1", "t2"})
            self.assertEqual(_meta(db)["schema_version"], "1", "read-only queries never migrate trail.db")
            self.assertEqual(_decisions_schema(db), (cols, names))
            with contextlib.closing(trail._connect(db)):
                pass
            self.assertEqual(_meta(db)["schema_version"], "5")
            cols, names = _decisions_schema(db)
            self.assertEqual(cols[2], "workstream")
            self.assertNotIn("tenant", cols)
            self.assertNotIn("idx_decisions_tenant_ts", names)
            self.assertLessEqual({"idx_decisions_workstream_ts", "trg_decisions_no_update", "trg_decisions_no_delete"},
                                 names)
            self.assertEqual(len(trail.query_decisions(workstream="t1", db_path=db, limit=1000)), 13)
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                self.assertEqual(_dump_decisions(conn), before)
                stamp = conn.execute("SELECT updated_at FROM schema_meta WHERE key='schema_version'").fetchone()[0]
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM metric_snapshots").fetchone()[0], 0)
            superseded = [r for r in rows if r["is_superseded"]]
            self.assertEqual(len(superseded), 8)

            trail.record_metric_snapshot(_snapshot_metrics(cards_total=3), db_path=db)
            trail.log_decision("after_migration", db_path=db)
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                self.assertEqual(_dump_decisions(conn)[:40], before)
                self.assertEqual(
                    conn.execute("SELECT updated_at FROM schema_meta WHERE key='schema_version'").fetchone()[0], stamp
                )
            self.assertEqual(trail.summarize_trail(db_path=db)["total"], 41)
            self.assertEqual(len(trail.query_metric_snapshots(db_path=db)), 1)

    def test_missing_version_migrates_and_newer_version_is_never_downgraded(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            unversioned = home / "unversioned" / "trail.db"
            unversioned.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(str(unversioned))) as conn:
                conn.executescript(trail._SCHEMA_SQL)
            trail.record_metric_snapshot(_snapshot_metrics(), db_path=unversioned)
            self.assertEqual(_meta(unversioned)["schema_version"], "5")

            newer = home / "newer" / "trail.db"
            newer.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(str(newer))) as conn:
                conn.executescript(trail._SCHEMA_SQL)
                conn.executescript(trail._MIGRATION_V2_SQL)
                conn.execute(_V1_META, ("6",))
                conn.commit()
            trail.log_decision("on_newer", db_path=newer)
            trail.record_metric_snapshot(_snapshot_metrics(), db_path=newer)
            self.assertEqual(_meta(newer)["schema_version"], "6")

    def test_concurrent_cold_v1_migration_with_snapshot_writes_across_processes(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
            go = home / "go"
            stores = [home / f"mig-{i}" / "trail.db" for i in range(4)]
            baselines = {db: _make_v1_store(db, decisions=10) for db in stores}
            procs = []
            for db in stores:
                for n in range(8):
                    tag = f"{db.parent.name}-{n}{'s' if n % 2 else 'd'}"
                    procs.append(subprocess.Popen(
                        [sys.executable, "-c", _SNAPSHOT_CHILD, str(db), str(go), tag],
                        env=env, stderr=subprocess.PIPE, text=True,
                    ))
            time.sleep(1.0)
            go.touch()
            results = [(p.wait(timeout=120), p.stderr.read()) for p in procs]
            for p in procs:
                p.stderr.close()
            failed = [r for r in results if r[0] != 0]
            self.assertEqual(failed, [], f"{len(failed)}/{len(procs)} concurrent migrate+write children failed")
            for db in stores:
                self.assertEqual(_meta(db)["schema_version"], "5")
                self.assertEqual(len(trail.query_metric_snapshots(db_path=db, limit=1000)), 4, db)
                self.assertEqual(trail.summarize_trail(db_path=db)["total"], 14, db)
                self.assertNotIn("tenant", _decisions_schema(db)[0], db)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    self.assertEqual(_dump_decisions(conn)[:10], baselines[db])

    def test_concurrent_cold_v1_migration_threads(self):
        import threading

        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            stores = [home / f"th-{i}" / "trail.db" for i in range(6)]
            for db in stores:
                _make_v1_store(db, decisions=3)
            errors: list[str] = []
            barrier = threading.Barrier(len(stores) * 6)

            def writer(db: Path, n: int) -> None:
                barrier.wait()
                try:
                    if n % 2:
                        trail.record_metric_snapshot({"cards_total": n}, source="thread", db_path=db)
                    else:
                        trail.log_decision(f"t{n}", db_path=db)
                except Exception as exc:  # collected and asserted below
                    errors.append(repr(exc))

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                threads = [threading.Thread(target=writer, args=(db, n)) for db in stores for n in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=120)
                gc.collect()
            self.assertEqual(errors, [])
            for db in stores:
                self.assertEqual(len(trail.query_metric_snapshots(db_path=db)), 3)
                self.assertEqual(trail.summarize_trail(db_path=db)["total"], 6)
                self.assertNotIn("tenant", _decisions_schema(db)[0], db)
            leaked = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(leaked, [], [str(w.message) for w in leaked])


class TestSnapshotStore(unittest.TestCase):
    def test_snapshots_are_append_only(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            snap = trail.record_metric_snapshot(_snapshot_metrics(cards_total=2))
            self.assertRegex(snap["id"], r"^ms_[0-9a-f]{12}$")
            with contextlib.closing(sqlite3.connect(str(trail.trail_db_path()), isolation_level=None)) as raw:
                with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    raw.execute("UPDATE metric_snapshots SET cards_total = 99 WHERE id = ?", (snap["id"],))
                with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    raw.execute("DELETE FROM metric_snapshots WHERE id = ?", (snap["id"],))
                with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    raw.execute("DELETE FROM metric_snapshots")
            rows = trail.query_metric_snapshots()
            self.assertEqual([(r["id"], r["cards_total"]) for r in rows], [(snap["id"], 2)])

    def test_record_flattens_metrics_validates_and_is_idempotent_on_retry(self):
        from factonio import trail

        metrics = {
            "range": "30d",
            "totals": {"cards": 9, "done": 5, "running": 2, "blocked": 1, "triage": 1, "workstreams": 3},
            "phases": {"define": {"median_seconds": 120.0}, "verify-behavior": {"median_seconds": 80.5}},
            "verification": {"code": {"pass": 3, "reject": 1, "inconclusive": 0, "pass_rate": 0.75},
                             "behavior": {"pass": 2, "reject": 0, "inconclusive": 1, "pass_rate": 0.667}},
            "rework": {"avg_runs_per_build_card": 1.5, "cards_with_rework": 1, "first_pass_rate": 0.5},
            "escapes": {"count": 1, "verified_total": 3, "escape_rate": 0.333},
            "verification_panels": {"total": 2, "pass": 1, "reject": 1, "inconclusive": 0, "pending": 0,
                                    "disagreements": 1},
            "trail": {"decision_count": 17},
        }
        with isolated_hermes_home(stores=True) as home:
            _register(home, "acme/api")
            real_connect = trail._connect
            calls = {"n": 0}

            class _FlakyConn:
                """Commits for real, then reports a transient lock (simulating a lost ack)."""

                def __init__(self, conn: sqlite3.Connection) -> None:
                    self._conn = conn

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._conn, name)

                def commit(self) -> None:
                    self._conn.commit()
                    if calls["n"] == 1:
                        raise sqlite3.OperationalError("database is locked")

            def flaky_connect(db_path=None, **kwargs):
                calls["n"] += 1
                return _FlakyConn(real_connect(db_path, **kwargs))

            with mock.patch.object(trail, "_connect", side_effect=flaky_connect):
                snap = trail.record_metric_snapshot(
                    metrics, source="merge", repo_slug="acme/api", workstream="acme-api-i1", extra={"pr_number": 9}
                )
            self.assertEqual(calls["n"], 2)
            self.assertEqual(len(trail.query_metric_snapshots()), 1)
            expected = {
                "source": "merge", "range_key": "30d", "repo_slug": "acme-api", "workstream": "acme-api-i1",
                "workstreams_total": 3, "cards_total": 9, "cards_done": 5, "cards_active": 2, "cards_blocked": 1,
                "code_pass": 3, "code_reject": 1, "code_inconclusive": 0, "code_pass_rate": 0.75,
                "behavior_pass": 2, "behavior_reject": 0, "behavior_inconclusive": 1, "behavior_pass_rate": 0.667,
                "first_pass_rate": 0.5, "escape_count": 1, "verified_total": 3, "escape_rate": 0.333,
                "rework_cards": 1, "avg_runs_per_build_card": 1.5, "median_define_s": 120.0,
                "median_design_s": None, "median_build_s": None, "median_verify_code_s": None,
                "median_verify_behavior_s": 80.5, "panels_total": 2, "panels_pass": 1, "panels_reject": 1,
                "panels_inconclusive": 0, "panels_pending": 0, "panels_disagreements": 1,
                "trail_decisions_total": 17,
            }
            self.assertEqual({k: snap[k] for k in expected}, expected)
            self.assertEqual(list(snap)[: len(trail.SNAPSHOT_COLUMNS) - 1], list(trail.SNAPSHOT_COLUMNS[:-1]))
            self.assertEqual(snap["payload"], {"metrics": metrics, "extra": {"pr_number": 9}})

            with self.assertRaisesRegex(ValueError, "mapping"):
                trail.record_metric_snapshot(["nope"])  # type: ignore[arg-type]
            with self.assertRaisesRegex(ValueError, "JSON object"):
                trail.record_metric_snapshot({}, extra=["nope"])  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                trail.record_metric_snapshot({}, ts="yesterday-ish")

    def test_query_filters_since_limit_and_chronological_order(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            self.assertEqual(trail.query_metric_snapshots(), [])
            self.assertEqual(trail.summarize_metric_snapshots()["total"], 0)
            self.assertFalse(trail.trail_db_path().exists(), "queries must never create trail.db")
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db

            _register(home, "acme/api")
            now = time.time()
            seeded = []
            for i, (age_days, source, repo, workstream) in enumerate([
                (120, "merge", "acme/api", "t1"),
                (45, "merge", "acme/api", "t1"),
                (20, "panel_consensus", "acme/web", "t2"),
                (5, "retro", "", ""),
                (1, "merge", "acme/web", "t2"),
                (0, "manual", "acme/api", "t1"),
            ]):
                ts = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(now - age_days * 86400 - 60))
                seeded.append(trail.record_metric_snapshot(
                    {"cards_total": i}, source=source, repo_slug=repo or None, workstream=workstream, ts=ts))

            rows = trail.query_metric_snapshots()
            self.assertEqual([r["cards_total"] for r in rows], [0, 1, 2, 3, 4, 5])
            self.assertEqual([r["ts"] for r in rows], sorted(r["ts"] for r in rows))
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(limit=2)], [4, 5])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(limit=2, order="desc")], [5, 4])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(since="7d")], [3, 4, 5])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(since="30d")], [2, 3, 4, 5])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(since="90d")], [1, 2, 3, 4, 5])
            self.assertEqual(len(trail.query_metric_snapshots(since="all")), 6)
            self.assertEqual(
                [r["cards_total"] for r in trail.query_metric_snapshots(since=seeded[2]["ts"])], [2, 3, 4, 5]
            )
            naive = seeded[4]["ts"].rstrip("Z")
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(since=naive)], [4, 5])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(repo="acme/api")], [0, 1, 5])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(repo="acme-api")], [0, 1, 5])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(workstream="t2")], [2, 4])
            self.assertEqual([r["cards_total"] for r in trail.query_metric_snapshots(source="merge")], [0, 1, 4])
            self.assertEqual(
                [r["cards_total"] for r in trail.query_metric_snapshots(source="merge", workstream="t1", since="90d")], [1]
            )
            self.assertNotIn("payload", trail.query_metric_snapshots(include_payload=False)[0])
            with self.assertRaisesRegex(ValueError, "Invalid since"):
                trail.query_metric_snapshots(since="last tuesday")
            with self.assertRaises(ValueError):
                trail.query_metric_snapshots(order="sideways")

            summary = trail.summarize_metric_snapshots(since="30d")
            self.assertEqual(summary["total"], 4)
            self.assertEqual(summary["by_source"], {"manual": 1, "merge": 1, "panel_consensus": 1, "retro": 1})
            self.assertEqual(summary["by_repo"], {"acme-api": 1, "acme/web": 2, "unscoped": 1})
            self.assertEqual(summary["first_ts"], seeded[2]["ts"])
            self.assertEqual(summary["latest_ts"], seeded[5]["ts"])
            self.assertEqual(summary["latest"]["id"], seeded[5]["id"])
            self.assertNotIn("payload", summary["latest"])

            payload = trail.metrics_history_payload(repo="acme/api", limit=5000)
            self.assertEqual(set(payload), {"snapshots", "summary", "filters"})
            self.assertEqual(payload["filters"]["limit"], 1000)
            self.assertEqual(payload["filters"]["repo"], "acme/api")
            self.assertEqual(payload["summary"]["total"], 3)
            self.assertEqual(len(payload["snapshots"]), 3)
            self.assertEqual(trail.metrics_history_payload(limit=0)["filters"]["limit"], 1)


class TestCaptureAndMetrics(unittest.TestCase):
    def test_compute_metrics_adds_first_pass_rate_and_history_block(self):
        from factonio.metrics import compute_metrics

        with isolated_hermes_home(stores=True) as home:
            empty = compute_metrics(home / "kanban.db")
            self.assertIsNone(empty["rework"]["first_pass_rate"])
            self.assertEqual(empty["history"], {"snapshot_count": 0, "latest_ts": None})

            _seed_kanban_db(home / "kanban.db", time.time())
            m = compute_metrics(home / "kanban.db", range_key="30d")
            for key in ("range", "workstream", "totals", "phases", "verification", "rework", "escapes",
                        "verification_panels", "trail", "history"):
                self.assertIn(key, m)
            self.assertEqual(m["rework"]["cards_with_rework"], 1)
            self.assertEqual(m["rework"]["avg_runs_per_build_card"], 1.5)
            self.assertEqual(m["rework"]["first_pass_rate"], 0.5)

    def test_capture_snapshot_survives_kanban_db_reset(self):
        from factonio import trail
        from factonio.metrics import capture_metrics_snapshot, compute_metrics

        with isolated_hermes_home(stores=True) as home:
            kanban = home / "kanban.db"
            _seed_kanban_db(kanban, time.time())
            snap = capture_metrics_snapshot(kanban, source="manual", workstream="acme-api-i1", repo_slug="acme/api")
            self.assertIsNotNone(snap)
            self.assertEqual(
                (snap["workstreams_total"], snap["cards_total"], snap["code_pass"], snap["behavior_pass"]), (3, 6, 1, 1)
            )
            self.assertEqual((snap["rework_cards"], snap["first_pass_rate"], snap["escape_count"]), (1, 0.5, 1))
            self.assertEqual(snap["median_define_s"], 120.0)
            self.assertEqual((snap["workstream"], snap["range_key"]), ("acme-api-i1", "all"))
            self.assertEqual(snap["payload"]["metrics"]["totals"]["cards"], 6)

            scoped = capture_metrics_snapshot(kanban, workstream="acme-api-i2", scope_to_workstream=True)
            self.assertEqual((scoped["workstreams_total"], scoped["cards_total"]), (1, 1))

            for suffix in ("", "-wal", "-shm"):
                Path(str(kanban) + suffix).unlink(missing_ok=True)
            after_reset = compute_metrics(kanban, range_key="all")
            self.assertEqual(after_reset["totals"]["cards"], 0)
            self.assertEqual(after_reset["history"]["snapshot_count"], 2)
            self.assertEqual(after_reset["history"]["latest_ts"], scoped["ts"])
            self.assertEqual(compute_metrics(kanban, workstream="acme-api-i1")["history"]["snapshot_count"], 1)

            fresh = capture_metrics_snapshot(kanban, source="manual")
            history = trail.query_metric_snapshots()
            self.assertEqual([r["id"] for r in history], [snap["id"], scoped["id"], fresh["id"]])
            self.assertEqual([r["cards_total"] for r in history], [6, 1, 0])

    def test_capture_is_best_effort_on_corrupt_or_unwritable_trail_db(self):
        from factonio import trail
        from factonio.metrics import capture_metrics_snapshot, compute_metrics

        with isolated_hermes_home(stores=True) as home:
            path = trail.trail_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"this is not a sqlite database" * 64)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                started = time.monotonic()
                with self.assertLogs("factonio.metrics", level="WARNING") as logs:
                    self.assertIsNone(capture_metrics_snapshot(home / "kanban.db", source="merge"))
                elapsed = time.monotonic() - started
                metrics = compute_metrics(home / "kanban.db")
                gc.collect()
            self.assertLess(elapsed, 2.0)
            self.assertIn("merge", "\n".join(logs.output))
            self.assertEqual(metrics["history"], {"snapshot_count": 0, "latest_ts": None})
            self.assertIn("totals", metrics)
            leaked = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(leaked, [], [str(w.message) for w in leaked])

            client = _api_client("factonio_test_history_corrupt")
            self.assertEqual(client.get("/api/plugins/factonio/metrics").json()["history"]["snapshot_count"], 0)
            self.assertEqual(client.get("/api/plugins/factonio/metrics/history").status_code, 503)

            with mock.patch("factonio.trail._connect", side_effect=PermissionError("read-only file system")):
                with self.assertLogs("factonio.metrics", level="WARNING"):
                    self.assertIsNone(capture_metrics_snapshot(home / "kanban.db"))

        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return
        with isolated_hermes_home(stores=True) as home:
            locked = home / "ro"
            locked.mkdir()
            locked.chmod(0o500)
            try:
                with self.assertLogs("factonio.metrics", level="WARNING"):
                    self.assertIsNone(capture_metrics_snapshot(home / "kanban.db", trail_db=locked / "sub" / "trail.db"))
            finally:
                locked.chmod(0o700)

    def test_history_and_trail_fail_closed_on_an_unusable_trail_db_path(self):
        from factonio import trail

        def directory(p: Path) -> None:
            p.mkdir()

        def dangling(p: Path) -> None:
            p.symlink_to(p.parent / "missing.db")

        def corrupt(p: Path) -> None:
            p.write_bytes(b"not sqlite" * 64)

        cases = [("absent", None, 200), ("directory", directory, 503), ("dangling symlink", dangling, 503),
                 ("corrupt", corrupt, 503)]
        if hasattr(os, "mkfifo"):
            cases.append(("fifo", os.mkfifo, 503))
        for name, make, status in cases:
            with self.subTest(name), isolated_hermes_home(fresh=True):
                path = trail.trail_db_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                if make is not None:
                    make(path)
                client = _api_client("factonio_test_history_unusable")
                r = client.get("/api/plugins/factonio/metrics/history")
                self.assertEqual(r.status_code, status, r.text)
                if status == 503:
                    self.assertEqual(r.json(), {"detail": "trail.db metric history unavailable"})
                    self.assertEqual(client.get("/api/plugins/factonio/trail").json(), {"detail": "trail.db unreadable"})
                else:
                    self.assertEqual((r.json()["snapshots"], r.json()["summary"]["total"]), ([], 0))
                    self.assertEqual(client.get("/api/plugins/factonio/trail").status_code, 200)
                    self.assertFalse(os.path.lexists(path))  # reads never create the store


class TestMilestoneHooks(unittest.TestCase):
    def test_confirmed_merge_captures_snapshot_and_queued_merge_does_not(self):
        from factonio import trail
        from tests._repo_fixtures import HEAD_SHA, FakeGh, _pr, auto_policy_gate

        with isolated_hermes_home(stores=True) as home, _no_worker_env(), auto_policy_gate():
            (_register(home, "acme/sample") / ".git").rmdir()  # no readable checkout: the pinned formal_spec gate is skipped
            _seed_kanban_db(home / "kanban.db", time.time())
            tools = _tools()
            queued = FakeGh(_pr(), readback={"state": "OPEN", "mergedAt": None, "baseRefName": "main"})
            with mock.patch("factonio.repos._run_gh", queued):
                out = json.loads(tools["factonio_land_change"]["handler"](
                    {"repo": "acme/sample", "change_id": 12, "expected_head_sha": HEAD_SHA, "workstream": "acme-sample-i3"}))
            self.assertTrue(out["queued"])
            self.assertEqual(trail.query_metric_snapshots(), [])

            merged = FakeGh(_pr(), readback={"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"})
            with mock.patch("factonio.repos._run_gh", merged):
                out = json.loads(tools["factonio_land_change"]["handler"](
                    {"repo": "acme/sample", "change_id": 12, "expected_head_sha": HEAD_SHA, "workstream": "acme-sample-i3"}))
            self.assertEqual((out["merged"], out["change_id"]), (True, 12))
            snaps = trail.query_metric_snapshots()
            self.assertEqual(len(snaps), 1)
            snap = snaps[0]
            self.assertEqual(out["metrics_snapshot_id"], snap["id"])
            self.assertEqual((snap["source"], snap["repo_slug"], snap["workstream"]), ("merge", "acme-sample", "acme-sample-i3"))
            self.assertEqual(snap["payload"]["extra"]["pr_number"], 12)
            self.assertEqual(snap["payload"]["extra"]["head_sha"], HEAD_SHA)
            # Factory-wide KPIs, not scoped to the triggering workstream.
            self.assertEqual(snap["workstreams_total"], 3)
            merge_rows = [r for r in trail.query_decisions(workstream="acme-sample-i3") if r["decision"] == "land_change"]
            self.assertEqual([r["result"] for r in merge_rows], ["merged", "queued"])

            with mock.patch("factonio.trail._connect", side_effect=sqlite3.DatabaseError("file is not a database")):
                with mock.patch("factonio.repos._run_gh", merged), self.assertLogs("factonio.metrics", level="WARNING"):
                    from factonio.repos import merge_pr

                    res = merge_pr("acme/sample", 12, expected_head_sha=HEAD_SHA, workstream="acme-sample-i3")
            self.assertTrue(res["merged"])
            self.assertIsNone(res["metrics_snapshot_id"])

    def test_newly_recorded_panel_consensus_captures_one_snapshot(self):
        from factonio import trail
        from factonio.orchestrator import evaluate_verification_panel, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = spawn_verification_pair("acme/svc", "t-snap", 9, rigor="high", panel_models=TWO_VENDORS)
            pid = res["panel"]["panel_id"]
            pending = evaluate_verification_panel(panel_id=pid)
            self.assertEqual(pending["consensus"], "pending")
            self.assertIsNone(pending["metrics_snapshot_id"])
            self.assertEqual(trail.query_metric_snapshots(), [])

            for lane in res["panel"]["lanes"]:
                _complete(lane["verify_code_task_id"], "pass")
                _complete(lane["verify_behavior_task_id"], "pass")
            unrecorded = evaluate_verification_panel(panel_id=pid, record_trail=False)
            self.assertEqual((unrecorded["consensus"], unrecorded["metrics_snapshot_id"]), ("pass", None))
            self.assertEqual(trail.query_metric_snapshots(), [])

            ev = evaluate_verification_panel(panel_id=pid)
            self.assertTrue(ev["recorded"])
            snaps = trail.query_metric_snapshots(source="panel_consensus")
            self.assertEqual(len(snaps), 1)
            self.assertEqual(ev["metrics_snapshot_id"], snaps[0]["id"])
            self.assertEqual((snaps[0]["workstream"], snaps[0]["repo_slug"]), ("t-snap", "acme-svc"))
            self.assertEqual(snaps[0]["payload"]["extra"]["panel_id"], pid)
            self.assertEqual(snaps[0]["payload"]["extra"]["consensus"], "pass")
            self.assertEqual(snaps[0]["payload"]["extra"]["pr_number"], 9)
            self.assertFalse(snaps[0]["payload"]["extra"]["has_disagreement"])
            self.assertEqual((snaps[0]["panels_total"], snaps[0]["panels_pass"]), (1, 1))

            again = evaluate_verification_panel(panel_id=pid)
            self.assertFalse(again["recorded"])
            self.assertIsNone(again["metrics_snapshot_id"])
            self.assertEqual(len(trail.query_metric_snapshots()), 1)

    def test_retro_decision_captures_snapshot_other_phases_do_not(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home, _no_worker_env():
            _register(home, "acme/api")
            tools = _tools()
            handler = tools["factonio_log_decision"]["handler"]
            plain = json.loads(handler({"decision": "pivot", "phase": "build", "workstream": "acme-api-i9"}))
            self.assertTrue(plain["ok"])
            self.assertNotIn("metrics_snapshot_id", plain)
            self.assertEqual(trail.query_metric_snapshots(), [])

            retro = json.loads(handler({
                "decision": "adopt_lint_rule", "phase": "retro", "repo": "acme/api", "workstream": "acme-api-i9",
                "evidence": {"occurrences": 2},
            }))
            self.assertTrue(retro["ok"])
            snaps = trail.query_metric_snapshots()
            self.assertEqual(len(snaps), 1)
            self.assertEqual(retro["metrics_snapshot_id"], snaps[0]["id"])
            self.assertEqual(
                (snaps[0]["source"], snaps[0]["repo_slug"], snaps[0]["workstream"]), ("retro", "acme-api", "acme-api-i9")
            )
            self.assertEqual(snaps[0]["payload"]["extra"],
                             {"decision_id": retro["decision"]["id"], "decision": "adopt_lint_rule"})
            self.assertEqual(snaps[0]["trail_decisions_total"], 2)

            with mock.patch("factonio.metrics.record_metric_snapshot", side_effect=sqlite3.OperationalError("disk I/O error")):
                with self.assertLogs("factonio.metrics", level="WARNING"):
                    failed = json.loads(handler({"decision": "retro_2", "phase": "retro"}))
            self.assertTrue(failed["ok"])
            self.assertIsNone(failed["metrics_snapshot_id"])

    def test_retro_prompt_mentions_history_and_snapshot_capture(self):
        import factonio

        self.assertIn("hermes factonio metrics --history --json", factonio.RETRO_BLUEPRINT_PROMPT)
        self.assertIn("metric_snapshots", factonio.RETRO_BLUEPRINT_PROMPT)
        self.assertIn("captures a metrics snapshot", factonio.RETRO_BLUEPRINT_PROMPT)
        self.assertTrue(100 < len(factonio.ORCHESTRATOR_PROMPT_SECTION) < 3000)


class TestHistoryApiAndCli(unittest.TestCase):
    def _seed(self) -> list[dict[str, Any]]:
        from factonio import trail

        now = time.time()
        rows = []
        for i, (age_days, source, repo, workstream) in enumerate([
            (60, "merge", "acme/api", "t1"), (10, "panel_consensus", "acme/api", "t1"),
            (3, "merge", "acme/web", "t2"), (1, "retro", "acme/api", "t1"),
        ]):
            ts = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(now - age_days * 86400))
            rows.append(trail.record_metric_snapshot(
                {"cards_total": i, "code_pass_rate": 0.5 + i / 10}, source=source, repo_slug=repo, workstream=workstream, ts=ts))
        return rows

    def test_history_api_filters_order_limits_and_metrics_history_block(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home, "acme/api")
            client = _api_client("factonio_test_history_api")
            empty = client.get("/api/plugins/factonio/metrics/history")
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(empty.json()["snapshots"], [])
            self.assertEqual(empty.json()["summary"]["total"], 0)
            self.assertEqual(empty.json()["filters"]["limit"], 100)

            _seed_kanban_db(home / "kanban.db", time.time())
            seeded = self._seed()
            base = "/api/plugins/factonio/metrics/history"
            data = client.get(base).json()
            self.assertEqual(set(data), {"snapshots", "summary", "filters"})
            self.assertEqual([s["id"] for s in data["snapshots"]], [r["id"] for r in seeded])
            self.assertEqual([s["code_pass_rate"] for s in data["snapshots"]], [0.5, 0.6, 0.7, 0.8])
            self.assertEqual(data["summary"]["total"], 4)
            self.assertEqual(data["filters"],
                             {"workstream": None, "repo": None, "source": None, "since": None, "since_ts": None, "limit": 100})

            limited = client.get(base, params={"limit": 2}).json()
            self.assertEqual([s["id"] for s in limited["snapshots"]], [seeded[2]["id"], seeded[3]["id"]])
            self.assertEqual(limited["summary"]["total"], 4)
            self.assertEqual(
                [s["id"] for s in client.get(base, params={"repo": "acme/api"}).json()["snapshots"]],
                [seeded[0]["id"], seeded[1]["id"], seeded[3]["id"]],
            )
            self.assertEqual(
                [s["id"] for s in client.get(base, params={"workstream": "t2"}).json()["snapshots"]], [seeded[2]["id"]]
            )
            self.assertEqual(
                [s["id"] for s in client.get(base, params={"source": "merge", "since": "30d"}).json()["snapshots"]],
                [seeded[2]["id"]],
            )
            iso = client.get(base, params={"since": seeded[1]["ts"]}).json()
            self.assertEqual(len(iso["snapshots"]), 3)
            self.assertEqual(iso["filters"]["since_ts"], seeded[1]["ts"])
            self.assertEqual(len(client.get(base, params={"since": "all"}).json()["snapshots"]), 4)
            for bad in ({"limit": 0}, {"limit": 1001}, {"since": "soon"}):
                self.assertEqual(client.get(base, params=bad).status_code, 422, bad)
            self.assertEqual(client.get(base, params={"limit": 1000}).status_code, 200)

            m = client.get("/api/plugins/factonio/metrics?range=30d").json()
            for key in ("range", "workstream", "totals", "phases", "verification", "rework", "escapes",
                        "verification_panels", "trail"):
                self.assertIn(key, m)
            self.assertEqual(m["totals"]["workstreams"], 3)
            self.assertEqual(m["rework"]["cards_with_rework"], 1)
            self.assertEqual(m["rework"]["first_pass_rate"], 0.5)
            self.assertEqual(m["history"], {"snapshot_count": 4, "latest_ts": seeded[3]["ts"]})
            self.assertEqual(client.get("/api/plugins/factonio/metrics?workstream=t2").json()["history"]["snapshot_count"], 1)
            self.assertEqual(client.get("/api/plugins/factonio/trail").status_code, 200)

    def test_cli_metrics_json_snapshot_and_history(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home, _no_worker_env():
            _register(home, "acme/api")
            _seed_kanban_db(home / "kanban.db", time.time())
            run = _cli()

            code, out, _ = run("metrics", "--json")
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["range"], "30d")
            self.assertEqual(data["totals"]["workstreams"], 3)
            self.assertEqual(data["history"], {"snapshot_count": 0, "latest_ts": None})

            code, out, _ = run("metrics")
            self.assertEqual(code, 0)
            self.assertIn("Factonio metrics (range=30d)", out)
            self.assertIn("first_pass_rate=50.0%", out)
            self.assertIn("History: 0 snapshot(s)", out)

            code, out, _ = run("metrics", "--snapshot", "--repo", "acme/api", "--workstream", "acme-api-i1", "--json")
            self.assertEqual(code, 0)
            snap = json.loads(out)
            self.assertTrue(snap["ok"])
            self.assertEqual(
                (snap["snapshot"]["source"], snap["snapshot"]["repo_slug"], snap["snapshot"]["workstream"]),
                ("manual", "acme-api", "acme-api-i1"),
            )
            self.assertEqual(snap["snapshot"]["range_key"], "all")
            self.assertEqual(snap["snapshot"]["workstreams_total"], 3)

            code, out, _ = run("--json", "metrics", "--snapshot", "--range", "7d")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["snapshot"]["range_key"], "7d")

            code, out, _ = run("metrics", "--snapshot")
            self.assertEqual(code, 0)
            self.assertIn("Captured metric snapshot ms_", out)

            code, out, _ = run("metrics", "--history", "--json", "--limit", "2")
            self.assertEqual(code, 0)
            hist = json.loads(out)
            self.assertEqual(hist["summary"]["total"], 3)
            self.assertEqual(len(hist["snapshots"]), 2)
            ts = [s["ts"] for s in hist["snapshots"]]
            self.assertEqual(ts, sorted(ts))

            code, out, _ = run("metrics", "--history", "--repo", "acme/api", "--json")
            self.assertEqual([s["id"] for s in json.loads(out)["snapshots"]], [snap["snapshot"]["id"]])

            code, out, _ = run("metrics", "--history", "--snapshot", "--workstream", "acme-api-i1", "--json")
            self.assertEqual(code, 0)
            both = json.loads(out)
            self.assertEqual(both["snapshot"]["id"], both["snapshots"][-1]["id"])
            self.assertEqual(both["summary"]["total"], 2)

            code, out, _ = run("metrics", "--history", "--since", "7d")
            self.assertEqual(code, 0)
            self.assertIn("Metric snapshots: total=4", out)
            self.assertIn("[manual]", out)
            self.assertEqual(out.count("ms_"), 4)

            code, out, err = run("metrics", "--history", "--since", "whenever")
            self.assertEqual(code, 1)
            self.assertIn("Invalid since", err)
            code, out, _ = run("metrics", "--history", "--limit", "0", "--json")
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])

            self.assertEqual(len(trail.query_metric_snapshots()), 4)

            path = trail.trail_db_path()
            for suffix in ("", "-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
            path.write_bytes(b"this is not a sqlite database" * 64)
            code, out, _ = run("metrics", "--snapshot", "--json")
            self.assertEqual(code, 1)
            self.assertIn("could not capture", json.loads(out)["error"])
            code, out, _ = run("metrics", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["history"]["snapshot_count"], 0)


_FLOCK_HOLDER = """
import fcntl, sys
fh = open(sys.argv[1], "a")
fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.read()
"""


def _make_rollback_v1_store(db: Path) -> None:
    """A pre-WAL v1 store (rollback journal), where an EXCLUSIVE transaction also blocks readers."""
    db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.executescript(_V1_SCHEMA_SQL)
        conn.execute(_V1_META, ("1",))
        conn.commit()


@contextlib.contextmanager
def _exclusive_txn(db: Path):
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        yield conn
    finally:
        conn.rollback()
        conn.close()


@contextlib.contextmanager
def _flock_held_by_child(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-c", _FLOCK_HOLDER, str(lock_path)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        yield proc
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
        proc.stdout.close()


class TestShortRangeHistoryAndCli(unittest.TestCase):
    _AGES = (0.5, 2, 5)  # days: inside 1d, inside 3d, outside both

    def _seed(self) -> list[dict[str, Any]]:
        from factonio import trail

        now = time.time()
        return [
            trail.record_metric_snapshot(
                {"cards_total": i}, source="merge", repo_slug="acme/api", workstream="t1",
                ts=time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(now - age * 86400)),
            )
            for i, age in enumerate(self._AGES)
        ]

    def test_resolve_since_short_ranges_and_hint(self):
        from datetime import datetime, timezone

        from factonio.trail.snapshots import resolve_since

        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(resolve_since("1d", now=now), "2026-11-30T12:00:00.000000Z")
        self.assertEqual(resolve_since("3d", now=now), "2026-11-28T12:00:00.000000Z")
        with self.assertRaisesRegex(ValueError, r"Invalid since '2h': expected 1d, 3d, 7d, 30d, 90d, all, or an ISO-8601"):
            resolve_since("2h", now=now)

    def test_history_api_since_1d_3d_and_422_hint(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home, "acme/api")
            seeded = self._seed()
            client = _api_client("factonio_test_history_short_ranges")
            base = "/api/plugins/factonio/metrics/history"
            for since, want in (("1d", [0]), ("3d", [0, 1]), ("7d", [0, 1, 2])):
                resp = client.get(base, params={"since": since, "limit": 100})
                self.assertEqual(resp.status_code, 200, since)
                self.assertEqual(sorted(s["cards_total"] for s in resp.json()["snapshots"]), want, since)
                self.assertEqual(resp.json()["filters"]["since"], since)
            self.assertEqual(len(seeded), 3)
            bad = client.get(base, params={"since": "24h"})
            self.assertEqual(bad.status_code, 422)
            self.assertIn("1d, 3d, 7d, 30d, 90d, all", bad.text)

    def test_cli_short_ranges_default_and_invalid(self):
        with isolated_hermes_home(stores=True) as home, _no_worker_env():
            _register(home, "acme/api")
            _seed_kanban_db(home / "kanban.db", time.time())
            self._seed()
            run = _cli()
            code, out, _ = run("metrics", "--json")
            self.assertEqual((code, json.loads(out)["range"]), (0, "30d"))
            for r in ("1d", "3d"):
                code, out, _ = run("metrics", "--range", r, "--json")
                self.assertEqual((code, json.loads(out)["range"]), (0, r))
            for flag, r, want in (("--since", "1d", 1), ("--since", "3d", 2), ("--range", "1d", 1), ("--range", "3d", 2)):
                code, out, _ = run("metrics", "--history", flag, r, "--json")
                self.assertEqual(code, 0, (flag, r))
                self.assertEqual(json.loads(out)["summary"]["total"], want, (flag, r))
            for bad in ("2d", "1D", " 1d", ""):
                code, _, _ = run("metrics", "--range", bad)
                self.assertNotEqual(code, 0, repr(bad))
            code, _, err = run("metrics", "--history", "--since", "24h")
            self.assertEqual(code, 1)
            self.assertIn("1d, 3d, 7d, 30d, 90d, all", err)
            code, out, _ = run("metrics", "--help")
            self.assertEqual(code, 0)
            self.assertIn("1d,3d,7d,30d,90d,all", out)
            self.assertIn("history: 1d, 3d, 7d, 30d, 90d, all", " ".join(out.split()))


@unittest.skipIf(sys.platform == "win32", "POSIX flock")
class TestBestEffortLockBudget(unittest.TestCase):
    def test_held_trail_lock_never_stalls_capture_or_confirmed_merge(self):
        from factonio import trail
        from factonio.metrics import capture_metrics_snapshot
        from factonio.repos import merge_pr
        from tests._repo_fixtures import HEAD_SHA, FakeGh, _pr

        with isolated_hermes_home(fresh=True) as home, _no_worker_env():
            (_register(home, "acme/sample") / ".git").rmdir()  # no readable checkout: the pinned formal_spec gate is skipped
            _seed_kanban_db(home / "kanban.db", time.time())
            db = trail.trail_db_path()
            self.assertFalse(db.exists())
            merged = FakeGh(_pr(), readback={"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"})
            with _flock_held_by_child(db.with_name(db.name + ".lock")):
                start = time.monotonic()
                with self.assertLogs("factonio.metrics", level="WARNING"):
                    snap = capture_metrics_snapshot(source="merge", repo_slug="acme-sample", workstream="t1")
                self.assertLess(time.monotonic() - start, 2.0)
                self.assertIsNone(snap)

                start = time.monotonic()  # trail.db is still uninitialized: landing refuses at once, unrecorded
                with mock.patch("factonio.repos._run_gh", merged):
                    res = merge_pr("acme/sample", 12, expected_head_sha=HEAD_SHA, workstream="t1")
                self.assertLess(time.monotonic() - start, 2.0)
                self.assertEqual((res["merged"], res["check"]), (False, "verify_state"), res)
                self.assertIn("refusing to land any Change until Factonio's trail.db is restored", res["error"])
                self.assertFalse([c for c in merged.calls if c[:2] == ["pr", "merge"]])

                # Durable writes never create the store (only Workstream start does): they refuse at once.
                with mock.patch.object(trail, "_DURABLE_DEADLINE_S", 0.3):
                    start = time.monotonic()
                    with self.assertRaisesRegex(sqlite3.OperationalError, "missing"):
                        trail.log_decision("durable_but_bounded", workstream="t1")
                    self.assertLess(time.monotonic() - start, 2.0)

            init_trail_store()  # Workstream start creates the store on a fresh install
            self.assertIsNotNone(capture_metrics_snapshot(source="merge", workstream="t1"))
            # Once the store is initialized, a held init lock no longer matters at all.
            with _flock_held_by_child(db.with_name(db.name + ".lock")):
                start = time.monotonic()
                self.assertIsNotNone(capture_metrics_snapshot(source="merge", workstream="t1"))
                self.assertLess(time.monotonic() - start, 2.0)
            self.assertEqual(len(trail.query_metric_snapshots()), 2)

    def test_spent_budget_still_completes_uncontended_cold_init_but_fails_fast_when_held(self):
        """Regression for the CI flake: slow uncontended cold init must not read as lock contention.

        A spent best-effort budget (``lock_budget_s=0``) stands in for a slow CI disk eating 0.75 s
        in the schema migration; an unmigrated v1 `trail.db` takes the init lock on its first write (writers
        never create or initialize a store).
        """
        from factonio import trail
        from factonio.metrics import capture_metrics_snapshot

        with isolated_hermes_home(fresh=True) as home, _no_worker_env():
            _seed_kanban_db(home / "kanban.db", time.time())
            db = trail.trail_db_path()
            db.parent.mkdir(parents=True, exist_ok=True)
            _make_rollback_v1_store(db)
            lock = db.with_name(db.name + ".lock")
            with _flock_held_by_child(lock), self.assertLogs("factonio.metrics", level="WARNING") as logs:
                start = time.monotonic()
                self.assertIsNone(capture_metrics_snapshot(source="merge", workstream="t1", lock_budget_s=0.0))
                self.assertLess(time.monotonic() - start, 1.0)
            self.assertIn("locked", "\n".join(logs.output))

            snap = capture_metrics_snapshot(source="merge", workstream="t1", lock_budget_s=0.0)
            self.assertIsNotNone(snap)
            self.assertEqual([r["id"] for r in trail.query_metric_snapshots()], [snap["id"]])

    def test_sqlite_exclusive_lock_degrades_capture_within_budget(self):
        from factonio import trail
        from factonio.metrics import capture_metrics_snapshot

        with isolated_hermes_home(stores=True) as home:
            _seed_kanban_db(home / "kanban.db", time.time())
            wal = home / "wal" / "trail.db"
            trail.log_decision("seed", db_path=init_trail_store(wal))
            rollback = home / "rollback" / "trail.db"
            _make_rollback_v1_store(rollback)
            for db in (wal, rollback):
                with _exclusive_txn(db), self.assertLogs("factonio.metrics", level="WARNING"):
                    start = time.monotonic()
                    snap = capture_metrics_snapshot(home / "kanban.db", source="merge", trail_db=db)
                    elapsed = time.monotonic() - start
                self.assertIsNone(snap, db)
                self.assertLess(elapsed, 2.0, db)
                self.assertIsNotNone(capture_metrics_snapshot(home / "kanban.db", source="merge", trail_db=db), db)
            self.assertEqual(_decisions_schema(rollback)[0][2], "workstream")

    def test_snapshot_write_runs_a_single_retry_loop(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = home / "rollback" / "trail.db"
            _make_rollback_v1_store(db)
            real_open = trail._open
            calls = []

            def spy(path, **kw):
                calls.append(path)
                return real_open(path, **kw)

            with _exclusive_txn(db), mock.patch.object(trail, "_BUSY_TIMEOUT_MS", 5), \
                    mock.patch.object(trail, "_open", side_effect=spy):
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    trail.record_metric_snapshot(_snapshot_metrics(), db_path=db)
                self.assertEqual(len(calls), trail._RETRY_ATTEMPTS)
                calls.clear()
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    trail.log_decision("blocked", db_path=db)
                self.assertEqual(len(calls), trail._RETRY_ATTEMPTS)
            self.assertEqual(trail.record_metric_snapshot(_snapshot_metrics(), db_path=db)["source"], "manual")


class TestHistoryContractFixes(unittest.TestCase):
    def test_history_summary_reports_snapshot_count_independent_of_limit(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home, _no_worker_env():
            _register(home, "acme/api")
            client = _api_client("factonio_test_history_count")
            base = "/api/plugins/factonio/metrics/history"
            run = _cli()
            self.assertEqual(client.get(base).json()["summary"]["snapshot_count"], 0)
            self.assertEqual(trail.metrics_history_payload()["summary"]["snapshot_count"], 0)
            code, out, _ = run("metrics", "--history", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["summary"]["snapshot_count"], 0)

            for i in range(5):
                trail.record_metric_snapshot(_snapshot_metrics(cards_total=i), source="merge", workstream="t1")
            trail.record_metric_snapshot(_snapshot_metrics(), source="retro", workstream="t2")

            api = client.get(base, params={"workstream": "t1", "limit": 2}).json()
            self.assertEqual(len(api["snapshots"]), 2)
            self.assertEqual((api["summary"]["snapshot_count"], api["summary"]["total"]), (5, 5))
            payload = trail.metrics_history_payload(workstream="t1", limit=2)
            self.assertEqual((len(payload["snapshots"]), payload["summary"]["snapshot_count"]), (2, 5))
            self.assertEqual(trail.metrics_history_payload(limit=2)["summary"]["snapshot_count"], 6)
            code, out, _ = run("metrics", "--history", "--json", "--workstream", "t1", "--limit", "2")
            self.assertEqual(code, 0)
            cli = json.loads(out)
            self.assertEqual((len(cli["snapshots"]), cli["summary"]["snapshot_count"]), (2, 5))

    def test_out_of_range_iso_offsets_are_rejected_cleanly(self):
        from factonio import trail

        boundary = ("0001-01-01T00:00:00+02:00", "9999-12-31T23:59:59-02:00")
        with isolated_hermes_home(stores=True) as home, _no_worker_env():
            _register(home, "acme/api")
            trail.record_metric_snapshot(_snapshot_metrics())
            client = _api_client("factonio_test_history_overflow")
            run = _cli()
            for since in (*boundary, "99999999999d"):
                with self.assertRaisesRegex(ValueError, "Invalid since"):
                    trail.resolve_since(since)
                res = client.get("/api/plugins/factonio/metrics/history", params={"since": since})
                self.assertEqual(res.status_code, 422, since)
                self.assertIn("Invalid since", res.json()["detail"])
                code, out, err = run("metrics", "--history", "--since", since)
                self.assertEqual(code, 1, since)
                self.assertIn("Invalid since", err)
                self.assertNotIn("Traceback", out + err)
                code, out, _ = run("metrics", "--history", "--since", since, "--json")
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(out)["ok"])
            for ts in boundary:
                with self.assertRaisesRegex(ValueError, "Invalid ts"):
                    trail.record_metric_snapshot(_snapshot_metrics(), ts=ts)
            self.assertEqual(trail.resolve_since("0001-01-01T00:00:00Z"), "0001-01-01T00:00:00.000000Z")
            self.assertEqual(len(trail.query_metric_snapshots()), 1)



# --- Read paths never re-journal, migrate or create `trail.db` -----------------------------------------------

class TestTrailReadPathsKeepJournalMode(unittest.TestCase):
    """GET reads open an existing `trail.db` with ``mode=ro``: never re-journaled, migrated or created."""

    def _delete_journal_store(self, *, drop_snapshots: bool = False) -> Path:
        import sqlite3

        from factonio import trail

        trail.log_decision("land_change", workstream="ws-u", repo_slug="acme/api", phase="merge",
                           evidence={"change_id": 7}, result="merged")
        trail.record_metric_snapshot({"trail": {}}, source="manual", workstream="ws-u")
        path = trail.trail_db_path()
        conn = sqlite3.connect(str(path))
        try:
            if drop_snapshots:  # a pre-v2 store: read paths must not migrate it
                conn.execute("DROP TABLE metric_snapshots")
                conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.assertEqual(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
        finally:
            conn.close()
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse(Path(f"{path}{suffix}").exists(), suffix)
        return path

    def _assert_untouched(self, path: Path, before: bytes, files: set[Path]) -> None:
        import sqlite3

        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(set(path.parent.iterdir()), files)
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            conn.close()

    def test_get_endpoints_preserve_delete_journal_bytes(self):
        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            _seed_unit_cards(home / "kanban.db", [{"id": "t_1", "unit": "auth", "runs": [_pr_meta(7)]}], now)
            path = self._delete_journal_store()
            before, files = path.read_bytes(), set(path.parent.iterdir())
            client = _api()
            for url in ("/metrics?range=all", "/metrics?range=all&workstream=ws-u", "/cards?workstream=ws-u",
                        "/cards", "/metrics/history", "/trail?workstream=ws-u"):
                with self.subTest(url=url):
                    resp = client.get(f"/api/plugins/factonio{url}")
                    self.assertEqual(resp.status_code, 200, resp.text)
                    self._assert_untouched(path, before, files)
            body = client.get("/api/plugins/factonio/metrics?range=all").json()
            self.assertEqual(body["history"]["snapshot_count"], 1)

    def test_pre_v2_store_reads_snapshots_as_empty_without_migrating(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            path = self._delete_journal_store(drop_snapshots=True)
            before, files = path.read_bytes(), set(path.parent.iterdir())
            self.assertEqual(trail.query_metric_snapshots(), [])
            self.assertEqual(trail.summarize_metric_snapshots()["total"], 0)
            self._assert_untouched(path, before, files)


# --- `metrics/` package facade and pure `verification.py`: re-exports, legacy names, call-time seams --------

SUBMODULES = ("kpi", "cards", "card_summaries")
SEAMS = {
    "record_metric_snapshot", "compute_metrics", "default_kanban_db_path", "query_decisions", "query_decisions_by_name",
    "summarize_trail",
    "summarize_metric_snapshots", "best_effort", "list_repos", "resolve_default_max_retries",
    "get_root_hermes_home_path", "list_arena_summaries", "workstream_modes_from_trail",
    "workstream_repos_from_trail", "merged_prs_from_trail", "mechanical_verify_from_trail", "governing_decisions_from_trail",
    "published_changes_from_trail", "read_live_check_progress", "_open_ro", "_table_columns", "logger", "read_summary_details",
    "read_gate_snapshots_for_targets",
}
OWNED = {
    "kpi": ("RANGE_SECONDS", "capture_metrics_snapshot", "card_expected_head", "compute_metrics",
            "default_kanban_db_path"),
    "cards": ("change_gate_targets", "session_workstreams", "status_counts", "thread_cards"),
}
# Names the former ``metrics.py`` imported from other factonio modules; still the very same objects.
LEGACY_REEXPORTS = {
    "arena.arena": ("list_arena_summaries",),
    "config.config": ("PLUGIN_ID", "WORKER_PROFILE", "get_root_hermes_home_path", "list_repos",
               "resolve_default_max_retries"),
    "foundation.store_kanban": ("chunked_in_query", "open_kanban_ro", "resolve_kanban_db_path", "table_columns"),
    "trail": ("BEST_EFFORT_BUDGET_S", "best_effort", "contains_holdout_reference", "mechanical_verify_from_trail",
              "merged_prs_from_trail", "governing_decisions_from_trail", "published_changes_from_trail",
              "query_decisions", "query_decisions_by_name", "read_gate_snapshots_for_targets", "read_live_check_progress",
              "record_metric_snapshot", "summarize_metric_snapshots",
              "summarize_trail", "workstream_modes_from_trail", "workstream_repos_from_trail"),
    "foundation.validators": ("OWNER_REPO_RE", "SLUG_RE", "is_full_sha", "safe_workstream_dirname"),
    "verification.panel": ("BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY", "aggregate_panel_verdicts", "card_targets",
                     "card_verdict", "classify_phase", "expected_panel_lane_ids", "extract_local_target",
                     "load_panel_lanes", "load_runs_by_task", "local_branch_verification_status",
                     "local_target_from_metadata", "panel_lane", "parse_arena_tag", "parse_panel_tag",
                     "parse_workstream_mode", "summarize_panel", "text_or_none", "valid_mechanical_checks_receipt"),
    "foundation.vocabulary": ("INCONCLUSIVE_VERDICTS", "REJECT_VERDICTS", "VERIFY_PHASES"),
}
LEGACY_PRIVATE = {
    "_card_targets": "card_targets", "_card_verdict": "card_verdict", "_extract_local_target": "extract_local_target",
    "_local_target_from_metadata": "local_target_from_metadata", "_panel_lane": "panel_lane",
    "_text_or_none": "text_or_none", "_open_ro": "open_kanban_ro", "_table_columns": "table_columns",
    "_card_expected_head": "card_expected_head", "_REJECT_VERDICTS": "REJECT_VERDICTS",
    "_INCONCLUSIVE_VERDICTS": "INCONCLUSIVE_VERDICTS", "_VERIFY_PHASES": "VERIFY_PHASES",
}
LEGACY_STDLIB = (
    "Any", "Iterable", "Mapping", "Optional", "Path", "Sequence", "closing", "datetime", "logging", "nullcontext",
    "sqlite3", "statistics", "time", "timezone",
)


def _minimal_kanban(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE tasks (id TEXT, title TEXT, assignee TEXT, status TEXT, tenant TEXT, session_id TEXT, "
        "skills TEXT, model_override TEXT, provider_override TEXT, block_kind TEXT, created_at REAL, "
        "started_at REAL, completed_at REAL, consecutive_failures INTEGER, result TEXT, body TEXT);"
        "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, started_at REAL, ended_at REAL, "
        "outcome TEXT, metadata TEXT);"
    )
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, status, tenant, created_at, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("t1", "[implement] x", "factonio", "done", "acme", 1.0, ""),
    )
    conn.commit()
    conn.close()
    return path


class TestFacadeSurface(unittest.TestCase):
    def test_monolith_is_gone_and_package_has_every_submodule(self):
        self.assertFalse((PLUGIN_ROOT / "metrics.py").exists())
        for name in ("__init__", *SUBMODULES):
            self.assertTrue((PLUGIN_ROOT / "src/factonio/metrics" / f"{name}.py").is_file(), name)

    def test_owned_names_are_the_submodule_objects(self):
        from factonio import metrics

        for sub, names in OWNED.items():
            for name in names:
                self.assertIs(getattr(metrics, name), getattr(getattr(metrics, sub), name), name)

    def test_reexports_keep_identity_and_all_is_exact(self):
        from factonio import metrics, repos

        for module_name, names in LEGACY_REEXPORTS.items():
            source = importlib.import_module(f"factonio.{module_name}")
            for name in names:
                self.assertIs(getattr(metrics, name), getattr(source, name), name)
        public = {n for names in LEGACY_REEXPORTS.values() for n in names}
        public |= {n for names in OWNED.values() for n in names} | {"logger"}
        self.assertEqual(sorted(metrics.__all__), sorted(public))
        self.assertIs(repos.capture_metrics_snapshot, metrics.capture_metrics_snapshot)
        namespace: dict = {}
        exec("from factonio.metrics import *", namespace)
        self.assertIn("thread_cards", namespace)
        self.assertNotIn("sqlite3", namespace)

    def test_legacy_private_and_stdlib_names_stay_importable(self):
        from factonio import metrics

        for alias, name in LEGACY_PRIVATE.items():
            self.assertIs(getattr(metrics, alias), getattr(metrics, name), alias)
        for name in LEGACY_STDLIB:
            self.assertTrue(hasattr(metrics, name), name)
        self.assertEqual(metrics.logger.name, "factonio.metrics")

    def test_submodules_reach_seams_only_through_the_facade(self):
        """A bare seam name in a submodule would bind at import time and escape `mock.patch`."""
        from factonio import metrics

        for mod in SUBMODULES:
            tree = ast.parse((PLUGIN_ROOT / "src/factonio/metrics" / f"{mod}.py").read_text(encoding="utf-8"))
            bare = sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in SEAMS})
            self.assertEqual(bare, [], mod)
            via = {
                n.attr for n in ast.walk(tree)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Call)
                and getattr(n.value.func, "id", None) == "_facade"
            }
            self.assertTrue(via, mod)
            self.assertLessEqual(via, SEAMS, mod)
            for attr in via:
                self.assertTrue(hasattr(metrics, attr), f"{mod} uses missing seam {attr}")

    def test_kpi_never_imports_arena(self):
        tree = ast.parse((PLUGIN_ROOT / "src/factonio/metrics" / "kpi.py").read_text(encoding="utf-8"))
        targets = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertNotIn("arena", targets)


class TestAlternatePackageRoot(unittest.TestCase):
    def test_facade_resolves_under_an_alternate_package_root(self):
        name = "_factonio_metrics_alt_root"
        spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "src/factonio/__init__.py", submodule_search_locations=[str(PLUGIN_ROOT / "src/factonio")])
        assert spec is not None
        sys.modules[name] = importlib.util.module_from_spec(spec)  # bare package root: `__init__` is not executed
        try:
            alt = importlib.import_module(f"{name}.metrics")
            self.assertIs(alt.kpi._facade(), alt)
            self.assertIs(alt.cards._facade(), alt)
            with isolated_hermes_home() as home:
                db = _minimal_kanban(home / "kanban.db")
                with mock.patch.object(alt, "summarize_metric_snapshots", return_value={"total": 7}):
                    out = alt.compute_metrics(db, range_key="all", trail_db=home / "trail.db")
                self.assertEqual(out["history"]["snapshot_count"], 7)
                self.assertEqual(out["totals"]["cards"], 1)
        finally:
            for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
                del sys.modules[key]


class TestSeamsReachEverySubmodule(unittest.TestCase):
    def test_open_ro_patch_reaches_kpi_and_cards(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            db = _minimal_kanban(home / "kanban.db")
            self.assertEqual(metrics.compute_metrics(db, range_key="all", trail_db=home / "t.db")["totals"]["cards"], 1)
            with mock.patch.object(metrics, "_open_ro", return_value=None) as opener:
                self.assertEqual(metrics.compute_metrics(db, range_key="all", trail_db=home / "t.db")["totals"]["cards"], 0)
                self.assertEqual(metrics.thread_cards(db, trail_db=home / "t.db")["cards"], [])
            self.assertGreaterEqual(opener.call_count, 2)

    def test_table_columns_patch_reaches_thread_cards(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            db = _minimal_kanban(home / "kanban.db")
            with mock.patch.object(metrics, "_table_columns", wraps=metrics.table_columns) as cols:
                cards = metrics.thread_cards(db, trail_db=home / "t.db")["cards"]
            self.assertEqual([c["id"] for c in cards], ["t1"])
            cols.assert_any_call(mock.ANY, "tasks")

    def test_compute_and_record_patches_reach_capture_snapshot(self):
        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            with mock.patch.object(metrics, "compute_metrics", return_value={"k": 1}) as compute, \
                    mock.patch.object(metrics, "record_metric_snapshot", return_value={"id": "s"}) as record, \
                    mock.patch.object(metrics, "default_kanban_db_path", return_value=db) as default:
                self.assertEqual(metrics.capture_metrics_snapshot(trail_db=home / "t.db"), {"id": "s"})
            default.assert_called_once_with()
            compute.assert_called_once()
            self.assertEqual(compute.call_args.args, (db,))
            self.assertEqual(record.call_args.args, ({"k": 1},))
            with mock.patch.object(metrics, "record_metric_snapshot", side_effect=RuntimeError("boom")), \
                    self.assertLogs("factonio.metrics", level="WARNING"):
                self.assertIsNone(metrics.capture_metrics_snapshot(db, trail_db=home / "t.db"))

    def test_trail_seams_reach_kpi(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            db = _minimal_kanban(home / "kanban.db")
            with mock.patch.object(metrics, "summarize_trail", return_value={"total": 3}), \
                    mock.patch.object(metrics, "query_decisions", side_effect=sqlite3.OperationalError("x")) as q:
                out = metrics.compute_metrics(db, range_key="all", trail_db=home / "t.db")
            self.assertEqual(out["trail"]["decision_count"], 3)
            q.assert_called_once()

    def test_registry_and_arena_seams_reach_cards(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            db = _minimal_kanban(home / "kanban.db")
            arenas = [{"arena_id": "ar_1"}]
            report = home / "root" / "plugin-data" / "factonio" / "runs" / "acme" / "investigation.md"
            report.parent.mkdir(parents=True)
            report.write_text("# Root cause\n", encoding="utf-8")
            with mock.patch.object(metrics, "list_repos", return_value={"acme": {"repo": "o/acme", "max_fix_rounds": 4}}), \
                    mock.patch.object(metrics, "resolve_default_max_retries", return_value=2), \
                    mock.patch.object(metrics, "list_arena_summaries", return_value=arenas) as arena, \
                    mock.patch.object(metrics, "workstream_modes_from_trail", return_value={"acme": {"mode": "investigate"}}), \
                    mock.patch.object(metrics, "workstream_repos_from_trail", return_value={}), \
                    mock.patch.object(metrics, "merged_prs_from_trail", return_value={"acme": ["m"]}), \
                    mock.patch.object(metrics, "get_root_hermes_home_path", return_value=home / "root"):
                out = metrics.thread_cards(db, trail_db=home / "t.db")
            self.assertEqual(out["arenas"], arenas)
            arena.assert_called_once_with(workstreams=["acme"], db_path=db)
            ws = out["workstreams"]["acme"]
            self.assertEqual((ws["mode"], ws["max_retries"], ws["merged_prs"]), ("investigate", 4, ["m"]))
            self.assertEqual((ws["report_exists"], "report_path" in ws), (True, False))
            with mock.patch.object(metrics, "list_repos", side_effect=OSError("io")), \
                    mock.patch.object(metrics, "logger") as log:
                metrics.thread_cards(db, trail_db=home / "t.db")
            log.debug.assert_called_once()


class TestConfinedReportExists(unittest.TestCase):
    """`/cards` ``report_exists`` reads only ``<runs>/<safe workstream>/investigation.md`` through pinned no-follow fds."""

    def _exists(self, home: Path, db: Path, body: str = "") -> bool:
        from factonio import metrics

        with mock.patch.object(metrics, "workstream_modes_from_trail", return_value={"acme": {"mode": "investigate"}}), \
                mock.patch.object(metrics, "get_root_hermes_home_path", return_value=home / "root"):
            if body:
                with contextlib.closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("UPDATE tasks SET body = ?", (body,))
            ws = metrics.thread_cards(db, trail_db=home / "t.db")["workstreams"]["acme"]
        self.assertNotIn("report_path", ws)
        return ws["report_exists"]

    def test_only_a_regular_non_empty_file_under_the_run_dir_counts(self):
        with isolated_hermes_home() as home:
            db = _minimal_kanban(home / "kanban.db")
            real_runs = home / "real-runs"
            run = real_runs / "acme"
            run.mkdir(parents=True)
            (home / "root" / "plugin-data" / "factonio").mkdir(parents=True)
            # A symlinked runs root is the trusted anchor (macOS /tmp -> /private/tmp): it resolves.
            (home / "root" / "plugin-data" / "factonio" / "runs").symlink_to(real_runs, target_is_directory=True)
            outside = home / "elsewhere.md"
            outside.write_text("# forged\n", encoding="utf-8")
            self.assertFalse(self._exists(home, db))  # warm-up: one-off lazy imports/handles are not a per-call leak
            fds = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
            forged = f"- Mode: `investigate`\n- Investigation report path: `{outside}`\n"
            self.assertFalse(self._exists(home, db, forged))  # a card-stamped path is never consulted
            report = run / "investigation.md"
            report.write_text("", encoding="utf-8")
            self.assertFalse(self._exists(home, db))
            report.write_text("# Root cause\n", encoding="utf-8")
            self.assertTrue(self._exists(home, db))
            report.unlink()
            report.symlink_to(outside)
            self.assertFalse(self._exists(home, db))
            report.unlink()
            report.mkdir()
            self.assertFalse(self._exists(home, db))
            report.rmdir()
            os.mkfifo(report)
            self.assertFalse(self._exists(home, db))
            report.unlink()
            run.rename(home / "moved")
            (home / "moved" / "investigation.md").write_text("# Root cause\n", encoding="utf-8")
            run.symlink_to(home / "moved", target_is_directory=True)
            self.assertFalse(self._exists(home, db))
            if fds is not None:
                self.assertEqual(len(os.listdir("/proc/self/fd")), fds)


class TestVerificationSeams(unittest.TestCase):
    _SHA = "a" * 40

    def test_open_kanban_ro_patch_reaches_both_loaders(self):
        from factonio.verification import panel as verification

        with isolated_hermes_home() as home:
            db = _minimal_kanban(home / "kanban.db")
            with mock.patch("factonio.verification.panel.open_kanban_ro", return_value=None) as opener:
                self.assertEqual(verification.load_panel_lanes(db), {})
                status = verification.local_branch_verification_status(
                    db, repo="o/r", branch="b", head_sha=self._SHA)
            self.assertEqual(opener.call_count, 2)
            self.assertIn("kanban.db not found", status["reason"])
            with mock.patch("factonio.verification.panel.open_kanban_ro", side_effect=lambda p: _broken()):
                status = verification.local_branch_verification_status(
                    db, repo="o/r", branch="b", head_sha=self._SHA)
                self.assertEqual(verification.load_panel_lanes(db), {})
            self.assertIn("kanban.db unreadable", status["reason"])

    def test_query_decisions_patch_reaches_roster_lookup(self):
        from factonio.verification import panel as verification

        rows = [{"decision": "spawn_verify", "evidence": {"panel_id": "vp_x", "panel_lanes": [
            {"verify_diff_task_id": "d1", "verify_blackbox_task_id": "b1"}]}}]
        with mock.patch("factonio.verification.panel.query_decisions", return_value=rows) as q:
            self.assertEqual(verification.expected_panel_lane_ids("vp_x", [{"workstream": "t"}]), ["d1", "b1"])
        self.assertEqual(q.call_args.kwargs["workstream"], "t")
        for exc in (sqlite3.OperationalError("x"), OSError("x"), ValueError("x")):
            with mock.patch("factonio.verification.panel.query_decisions", side_effect=exc):
                self.assertIsNone(verification.expected_panel_lane_ids("vp_x", []))

    def test_loader_reexports_are_the_store_objects(self):
        from factonio.foundation import store_kanban
        from factonio import trail
        from factonio.verification import panel as verification

        self.assertIs(verification.load_runs_by_task, store_kanban.load_runs_by_task)
        self.assertIs(verification.open_kanban_ro, store_kanban.open_kanban_ro)
        self.assertIs(verification.query_decisions, trail.query_decisions)
        self.assertIs(trail.query_decisions_safe, trail.decisions.query_decisions_safe)
        self.assertNotIn("query_decisions_safe", trail.__all__)

    def test_query_decisions_safe_uses_the_trail_facade_seam(self):
        from factonio import trail

        with mock.patch("factonio.trail.query_decisions", return_value=["sentinel"]) as q:
            self.assertEqual(trail.query_decisions_safe(phase="verify", limit=5), ["sentinel"])
        q.assert_called_once_with(workstream=None, phase="verify", limit=5, db_path=None, include_superseded=None)
        with mock.patch("factonio.trail.query_decisions", side_effect=sqlite3.DatabaseError("x")):
            self.assertIsNone(trail.query_decisions_safe())
        with mock.patch("factonio.trail.query_decisions", side_effect=KeyError("x")), self.assertRaises(KeyError):
            trail.query_decisions_safe()


def _broken() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn  # no `tasks` table: every query raises sqlite3.OperationalError



# Ported verbatim from the Define `repro/test_merged_pr_verify_parent_folding.py` (module imports shared).
def _load_plugin_api(name: str):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _client(mod):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/factonio")
    return TestClient(app)


def _seed_merged_verify_parent_cards(
    db_path: Path,
    workstream: str,
    *,
    child_status: str = "blocked",
    child_block_kind: str | None = "transient",
    child_result: str | None = "Build failed before opening PR",
    verify_verdict: str = "pass",
    child_body: str = "",
) -> None:
    from hermes_cli.kanban_db_connect import connect_closing

    now_ts = time.time()
    rows: list[dict[str, Any]] = [
        {
            "id": "t_b5f745bb",
            "title": "[build] Unit 2",
            "status": "done",
            "skill": "factonio:build",
            "offset": 0,
            "meta": {"repo": "omnim-ai/factonio", "pr_number": 192},
        },
        {
            "id": "t_22df9d0f",
            "title": "[verify:code] omnim-ai/factonio#192",
            "status": "done",
            "skill": "factonio:verify-code",
            "offset": 10,
            "meta": {"verdict": verify_verdict},
        },
        {
            "id": "t_4a95dc08",
            "title": "[verify:behavior] omnim-ai/factonio#192",
            "status": "done",
            "skill": "factonio:verify-behavior",
            "offset": 15,
            "meta": {"verdict": "pass"},
        },
        {
            "id": "t_87e621d3",
            "title": "[build] Unit 3",
            "status": child_status,
            "block_kind": child_block_kind,
            "result": child_result,
            "skill": "factonio:build",
            "offset": 60,
            "body": child_body,
        },
    ]
    links = [
        ("t_b5f745bb", "t_22df9d0f"),
        ("t_b5f745bb", "t_4a95dc08"),
        ("t_22df9d0f", "t_87e621d3"),
        ("t_4a95dc08", "t_87e621d3"),
    ]
    with connect_closing(db_path=db_path) as conn:
        for row in rows:
            created = now_ts - 1000 + row["offset"]
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills,"
                " block_kind, result, created_at, started_at, body)"
                " VALUES (?, ?, 'factonio', ?, ?, 'sess_repro_vp', ?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["title"],
                    row["status"],
                    workstream,
                    json.dumps([row["skill"]]),
                    row.get("block_kind"),
                    row.get("result"),
                    created,
                    created,
                    row.get("body", ""),
                ),
            )
            meta = row.get("meta")
            if meta is not None:
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                    " VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                    (row["id"], created, created + 5, json.dumps(meta)),
                )
        for parent_id, child_id in links:
            conn.execute(
                "INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)",
                (parent_id, child_id),
            )
        conn.commit()


class TestMergedPrVerifyParentFolding(unittest.TestCase):
    """A pre-PR Build child of a merged PR's verify cards must not fold into the merged PR unit."""

    def test_blocked_pre_pr_child_of_merged_pr_verify_cards_counts_as_unresolved_attention(self):
        from factonio import metrics, trail

        with isolated_hermes_home(stores=True) as home:
            workstream = "ws-merged-vp"
            _seed_merged_verify_parent_cards(home / "kanban.db", workstream)
            trail.log_decision(
                "land_change",
                workstream=workstream,
                repo_slug="omnim-ai/factonio",
                evidence={"repo": "omnim-ai/factonio", "change_id": 192},
                result="merged",
            )
            res = metrics.thread_cards(home / "kanban.db", workstream=workstream)
            self.assertEqual(res["workstreams"][workstream]["merged_prs"], [{"repo": "omnim-ai/factonio", "number": 192, "ts": ANY}])
            self.assertEqual(res["counts"]["unresolved_attention"], 1)

            client = _client(_load_plugin_api("factonio_repro_merged_vp"))
            r_cards = client.get(f"/api/plugins/factonio/cards?workstream={workstream}")
            self.assertEqual(r_cards.status_code, 200, r_cards.text)
            self.assertEqual(r_cards.json()["counts"]["unresolved_attention"], 1)

            r_status = client.get("/api/plugins/factonio/status")
            self.assertEqual(r_status.status_code, 200, r_status.text)
            self.assertEqual(r_status.json()["counts"]["unresolved_attention"], 1)

    def test_open_pr_verify_parent_fix_round_still_inherits_and_supersedes_reject(self):
        from factonio import metrics

        with isolated_hermes_home(stores=True) as home:
            workstream = "ws-open-vp"
            _seed_merged_verify_parent_cards(
                home / "kanban.db",
                workstream,
                child_status="running",
                child_block_kind=None,
                child_result=None,
                verify_verdict="reject",
            )
            res = metrics.thread_cards(home / "kanban.db", workstream=workstream)
            self.assertEqual(res["workstreams"][workstream]["merged_prs"], [])
            self.assertEqual(res["counts"]["unresolved_attention"], 0)



def _mp_card(cid: str, phase: str, *, pr: int | None = None, parents: tuple[str, ...] = (), **extra: Any) -> dict[str, Any]:
    card: dict[str, Any] = {"id": cid, "phase": phase, "status": "done", "workstream": "ws", "parents": list(parents), **extra}
    if pr is not None:
        card["pr"] = {"repo": "Acme/API", "number": pr}
    return card


class TestMergedPrParentInheritanceCore(unittest.TestCase):
    """Pure-core parity with desktop ``canUseInheritedKey``: targetless Build never joins a merged PR unit."""

    MERGED = ({"repo": "acme/api", "number": 9},)

    def _key(self, card_id: str, cards: list[dict[str, Any]], merged: Any = ()) -> str:
        from factonio.metrics.cards import _card_unit_key

        by_id = {c["id"]: c for c in cards}
        return _card_unit_key(by_id[card_id], by_id, merged_prs=merged)

    def _board(self, build: str, code: str, unit: str | None = None, **kid: Any) -> list[dict[str, Any]]:
        stamp = {"unit": unit} if unit else {}
        kid.setdefault("parents", ("vc",))
        return [
            _mp_card("b", build, pr=9, created_at=1, **stamp),
            _mp_card("vc", code, pr=9, created_at=2, verdict="pass", parents=("b",), **stamp),
            _mp_card("k", build, created_at=3, **{"status": "running", **stamp, **kid}),
        ]

    def test_verify_and_build_parents_across_eras_and_stamps(self):
        for build in ("implement", "build"):
            for code in ("verify-diff", "verify-code"):
                for unit in (None, "u1"):
                    for parents in (("vc",), ("b",)):
                        with self.subTest(build=build, code=code, unit=unit, parents=parents):
                            cards = self._board(build, code, unit, parents=parents)
                            legacy = "card:k" if parents == ("b",) and not unit else "pr:acme/api#9"
                            self.assertEqual(self._key("k", cards), legacy)
                            self.assertEqual(self._key("k", cards, self.MERGED), "card:k")
                            self.assertEqual(self._key("k", cards, iter(self.MERGED)), "card:k")
                            self.assertEqual(self._key("k", cards, [{"repo": "acme/api", "number": 8}]), legacy)

    def test_targetless_verify_settles_and_verify_of_child_joins_child(self):
        cards = self._board("build", "verify-code") + [
            _mp_card("tv", "verify-behavior", created_at=4, status="blocked", parents=("b",)),
            _mp_card("kv", "verify-code", created_at=5, verdict="reject", parents=("k",)),
        ]
        self.assertEqual(self._key("tv", cards, self.MERGED), "pr:acme/api#9")
        self.assertEqual(self._key("kv", cards, self.MERGED), "card:k")

    def test_multi_hop_and_multi_parent_fall_through(self):
        base = self._board("build", "verify-code")[:2] + [
            _mp_card("o", "verify-code", pr=10, created_at=1, verdict="reject"),
            _mp_card("h", "verify-code", created_at=2, parents=("b",)),
            _mp_card("d", "verify-code", created_at=2),
        ]

        def with_parents(*parents: str) -> list[dict[str, Any]]:
            return base + [_mp_card("k", "build", created_at=3, status="running", parents=parents)]

        self.assertEqual(self._key("k", with_parents("h"), self.MERGED), "card:k")
        self.assertEqual(self._key("k", with_parents("h")), "pr:acme/api#9")
        self.assertEqual(self._key("k", with_parents("vc", "o"), self.MERGED), "pr:acme/api#10")
        self.assertEqual(self._key("k", with_parents("o", "vc"), self.MERGED), "pr:acme/api#10")
        self.assertEqual(self._key("k", with_parents("d", "vc", "h"), self.MERGED), "card:k")
        self.assertEqual(self._key("k", with_parents("d", "o")), "pr:acme/api#10")

    def test_deep_and_cyclic_chains_stay_iterative(self):
        chain = [_mp_card(f"t_{i}", "verify-code", parents=(f"t_{i + 1}",)) for i in range(3000)]
        chain.append(_mp_card("t_3000", "build", pr=9))
        chain.insert(0, _mp_card("kid", "build", parents=("t_0",)))
        self.assertEqual(self._key("kid", chain), "pr:acme/api#9")
        self.assertEqual(self._key("kid", chain, self.MERGED), "card:kid")
        self.assertEqual(self._key("t_0", chain, self.MERGED), "pr:acme/api#9")
        cyc = [_mp_card("x", "build", parents=("y",)), _mp_card("y", "verify-code", parents=("x",))]
        self.assertEqual((self._key("x", cyc, self.MERGED), self._key("y", cyc, self.MERGED)), ("card:x", "card:x"))

    def test_unresolved_attention_counts_blocked_triage_needs_input_children(self):
        from factonio.metrics.cards import _unresolved_attention_count

        kids = ({"status": "blocked", "block_kind": "transient"}, {"status": "triage"}, {"status": "blocked", "block_kind": "needs_input"})
        for build in ("implement", "build"):
            for kid in kids:
                for parents in (("vc",), ("b",)):
                    with self.subTest(build=build, kid=kid, parents=parents):
                        cards = self._board(build, "verify-code", "u1", parents=parents, **kid)
                        merged = {"ws": self.MERGED}
                        self.assertEqual(_unresolved_attention_count(cards, merged_prs_by_workstream=merged), 1)
        open_retry = self._board("build", "verify-code")
        open_retry[1]["verdict"] = "reject"
        self.assertEqual(_unresolved_attention_count(open_retry, merged_prs_by_workstream={"ws": ()}), 0)
        self.assertEqual(_unresolved_attention_count(open_retry, merged_prs_by_workstream={"ws": self.MERGED}), 0)


def _panel_body(vendor: str) -> str:
    return f"- Verification panel: `vp_abc123` (rigor=`high`, vendor=`{vendor}`, model=`m`)\n\n## Unit\nx\n"


class TestCardVendorField(unittest.TestCase):
    """`GET /cards` emits an additive, barrier-scrubbed ``vendor`` (panel stamp first, else inferred)."""

    INFERRED = (
        ("anthropic", "claude-opus-4-5", "anthropic"),
        ("openai", "gpt-5", "openai"),
        ("vertex", "gemini-2.5-pro", "google"),
        ("openrouter", "openai/gpt-5", "openai"),
        ("nous", "anthropic/claude-sonnet-4", "anthropic"),
        ("bedrock", "us.anthropic.claude-3-7-sonnet", "anthropic"),
        ("openrouter", "mystery-model", None),
        ("auto", None, None),
        (None, None, None),
        ("", "", None),
    )

    def test_card_vendor_prefers_panel_stamp_else_infers_and_fails_closed(self):
        from factonio.metrics import cards

        for provider, model, want in self.INFERRED:
            with self.subTest(provider=provider, model=model):
                row = {"provider_override": provider, "model_override": model}
                self.assertEqual(cards._card_vendor(row, None), want)
                self.assertEqual(cards._card_vendor(row, "  "), want)
        claude = {"provider_override": "anthropic", "model_override": "claude-opus-4-5"}
        self.assertEqual(cards._card_vendor(claude, " openai "), "openai")
        for tainted in ("holdout", "my-holdout-vendor"):
            with self.subTest(tainted=tainted):
                self.assertIsNone(cards._card_vendor(claude, tainted))
        with mock.patch.object(cards, "infer_model_vendor", return_value="holdout"):
            self.assertIsNone(cards._card_vendor(claude, None))

    def _seed(self, db: Path, now: float) -> None:
        from tests.test_watchdog_metrics_api import _kanban_conn

        verify = json.dumps(["factonio:verify-code"])
        rows = [
            ("t_std", verify, "vertex", "gemini-2.5-pro", "## Unit\nx\n"),
            ("t_router", verify, "openrouter", "openai/gpt-5", ""),
            ("t_lane", verify, "anthropic", "claude-opus-4-5", _panel_body("openai")),
            ("t_taint", verify, "anthropic", "claude-opus-4-5", _panel_body("holdout")),
            ("t_unknown", verify, None, None, ""),
            ("t_build", json.dumps(["factonio:build"]), "bedrock", "us.anthropic.claude-3-7-sonnet", ""),
        ]
        with _kanban_conn(db) as conn:
            for i, (tid, skills, provider, model, body) in enumerate(rows):
                conn.execute(
                    "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, body,"
                    " provider_override, model_override) VALUES (?, ?, 'factonio', 'running', 'ws-v', 'sess_v', ?, ?, ?, ?, ?)",
                    (tid, f"[card] {tid}", skills, now - 100 + i, body, provider, model),
                )

    def test_cards_projection_emits_vendor_and_preserves_existing_fields(self):
        from factonio import metrics

        want = {
            "t_std": ("google", None, "vertex", "gemini-2.5-pro"),
            "t_router": ("openai", None, "openrouter", "openai/gpt-5"),
            "t_lane": ("openai", "openai", "anthropic", "claude-opus-4-5"),
            "t_taint": (None, "holdout", "anthropic", "claude-opus-4-5"),
            "t_unknown": (None, None, None, None),
            "t_build": ("anthropic", None, "bedrock", "us.anthropic.claude-3-7-sonnet"),
        }
        with isolated_hermes_home(stores=True) as home:
            self._seed(home / "kanban.db", time.time())
            direct = {c["id"]: c for c in metrics.thread_cards(home / "kanban.db", workstream="ws-v")["cards"]}
            resp = _api().get("/api/plugins/factonio/cards?workstream=ws-v")
            self.assertEqual(resp.status_code, 200, resp.text)
            served = {c["id"]: c for c in resp.json()["cards"]}
        for tid, (vendor, panel_vendor, provider, model) in want.items():
            with self.subTest(card=tid):
                card = direct[tid]
                self.assertEqual(
                    (card["vendor"], card["panel_vendor"], card["provider"], card["model"]),
                    (vendor, panel_vendor, provider, model),
                )
                self.assertIn("vendor", served[tid])
                self.assertEqual(served[tid]["vendor"], vendor)
                self.assertEqual((served[tid]["provider"], served[tid]["model"]), (provider, model))
        self.assertNotIn("holdout", json.dumps(served["t_taint"]).lower())


class TestSingleSnapshotHistoryAndUnwindowedKpi(unittest.TestCase):
    def test_history_payload_reads_one_connection_and_never_tears_under_a_concurrent_append(self):
        from factonio import trail
        from factonio.trail import snapshots, store

        with isolated_hermes_home(stores=True):
            for i in range(3):
                trail.record_metric_snapshot(_snapshot_metrics(cards_total=i), source="manual")
            with mock.patch("factonio.trail._open_trail_ro", wraps=store.open_trail_ro) as op:
                payload = trail.metrics_history_payload(limit=1000)
            self.assertEqual(op.call_count, 1)
            self.assertEqual(payload["summary"]["total"], len(payload["snapshots"]))
            self.assertEqual(payload["summary"]["latest"]["id"], payload["snapshots"][-1]["id"])
            real = snapshots._summarize_metric_snapshots_on_conn

            def append_then_summarize(*args: Any, **kwargs: Any) -> dict[str, Any]:
                trail.record_metric_snapshot(_snapshot_metrics(cards_total=9), source="manual")
                return real(*args, **kwargs)

            with mock.patch.object(snapshots, "_summarize_metric_snapshots_on_conn", side_effect=append_then_summarize):
                payload = trail.metrics_history_payload(limit=1000)
            self.assertEqual(payload["summary"]["total"], len(payload["snapshots"]))
            self.assertEqual(payload["summary"]["latest"]["id"], payload["snapshots"][-1]["id"])
            self.assertEqual(trail.summarize_metric_snapshots()["total"], len(payload["snapshots"]) + 1)

    def test_mechanical_checks_kpi_rows_survive_over_500_newer_verify_rows(self):
        from factonio import trail
        from factonio.metrics import kpi

        with isolated_hermes_home(stores=True):
            trail.log_decision("spawn_verify", workstream="ws", phase="verify",
                               evidence={"blackbox_mode": "mechanical_only", "verify_code_task_id": "t_d"})
            bulk_trail_rows(trail.trail_db_path(), 600, workstream="ws")
            self.assertEqual(trail.query_decisions(workstream="ws", phase="verify", limit=500)[-1]["decision"], "change_gate")
            rows = kpi._mechanical_checks_rows(workstream="ws", since=None, trail_db=None)
            self.assertEqual([(r["_row_workstream"], r["verify_code_task_id"]) for r in rows], [("ws", "t_d")])


if __name__ == "__main__":
    unittest.main()
