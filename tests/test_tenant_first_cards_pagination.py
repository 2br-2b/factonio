"""Regression repro for flat cross-workstream LIMIT 100 session pagination truncation on GET /cards.

Reproduces the observed bug on a >100-card multi-workstream session and a >100-card single-workstream
workstream through the public FastAPI HTTP surface:
  1. Older workstreams outside the newest 100 cross-workstream cards vanish from the session.
  2. A completed 2-unit workstream whose earlier PR unit + [define] fall past rank 100 gets clipped
     to 1 visible PR unit against planned_units=2 (producing false 1/2 units / Waiting demotion).
  3. A single-workstream GET /cards?workstream=<t>&session_id=<sid> clips large (>100-card) workstreams.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


def _api_client() -> TestClient:
    spec = importlib.util.spec_from_file_location("factonio_repro_api", PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/factonio")
    return TestClient(app)


def _init_kanban_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            assignee TEXT,
            status TEXT NOT NULL DEFAULT 'ready',
            tenant TEXT,
            session_id TEXT,
            skills TEXT,
            model_override TEXT,
            provider_override TEXT,
            block_kind TEXT,
            created_at REAL,
            started_at REAL,
            completed_at REAL,
            result TEXT,
            body TEXT,
            last_failure_error TEXT
        );
        CREATE TABLE IF NOT EXISTS task_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            started_at REAL,
            ended_at REAL,
            outcome TEXT,
            metadata TEXT,
            summary TEXT,
            error TEXT
        );
        CREATE TABLE IF NOT EXISTS task_links (
            parent_id TEXT NOT NULL,
            child_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kanban_notify_subs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            platform TEXT,
            chat_id TEXT,
            thread_id TEXT,
            notifier_profile TEXT,
            delivery_mode TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant);
        CREATE INDEX IF NOT EXISTS idx_tasks_session_id ON tasks(session_id);
        """
    )
    return conn


def _insert_card(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    title: str,
    workstream: str,
    session_id: str,
    skill: str,
    created_at: float,
    status: str = "done",
    body: str = "",
    run_meta: dict[str, Any] | None = None,
    parents: tuple[str, ...] = (),
) -> None:
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, "
        "completed_at, body) VALUES (?, ?, 'factonio', ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            task_id,
            title,
            status,
            workstream,
            session_id,
            json.dumps([skill]),
            created_at,
            created_at + 1.0,
            created_at + 5.0 if status == "done" else None,
            body,
        ),
    )
    if run_meta is not None:
        conn.execute(
            "INSERT INTO task_runs (task_id, started_at, ended_at, outcome, metadata) VALUES (?, ?, ?, 'completed', ?)",
            (task_id, created_at + 1.0, created_at + 5.0, json.dumps(run_meta)),
        )
    for parent_id in parents:
        conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent_id, task_id))


def _record_merged_pr(workstream: str, pr_number: int) -> None:
    from factonio import trail

    trail.log_decision(
        "land_change",
        workstream=workstream,
        repo_slug="omnim-ai-factonio",
        phase="merge",
        card_id=f"t_merge_{pr_number}",
        actor="orchestrator",
        why=f"Merged PR #{pr_number}",
        evidence={
            "repo": "omnim-ai/factonio",
            "change_id": pr_number,
            "url": f"https://github.com/omnim-ai/factonio/pull/{pr_number}",
        },
        result="merged",
    )


class TestWorkstreamFirstCardsPaginationRepro(unittest.TestCase):
    def test_multi_workstream_over_100_cards_preserves_all_workstreams_and_units(self) -> None:
        session_id = "sess_pagination_repro"
        vanished_workstream = "omnim-ai-factonio-older-vanished"
        two_unit_workstream = "omnim-ai-factonio-collapsed-two-units"
        newest_workstream = "omnim-ai-factonio-newest-active"
        base_ts = time.time() - 10_000.0

        with isolated_hermes_home() as home:
            db_path = home / "kanban.db"
            with contextlib.closing(_init_kanban_db(db_path)) as conn:
                # 1) Older completed workstream (45 cards, ranks #135..#91 -> completely outside top 100).
                for i in range(45):
                    _insert_card(
                        conn,
                        task_id=f"t_old_{i:03d}",
                        title=f"[build] Older unit card {i}",
                        workstream=vanished_workstream,
                        session_id=session_id,
                        skill="factonio:build",
                        created_at=base_ts + i,
                        body="- Repository: `omnim-ai/factonio`\n- Unit: `old-u`\nPR #101",
                        run_meta={"published_pr": "https://github.com/omnim-ai/factonio/pull/101"},
                    )

                # 2) Two-unit completed workstream: [define] (planned_units=2) + PR #176 (ranks outside top 100)
                #    and PR #177 (6 newest cards inside top 100).
                _insert_card(
                    conn,
                    task_id="t_two_define",
                    title="[define] Show Workstream Status in Collapsed Sidebar",
                    workstream=two_unit_workstream,
                    session_id=session_id,
                    skill="factonio:define",
                    created_at=base_ts + 50,
                    body="- Repository: `omnim-ai/factonio`\n- Mode: `feature`",
                    run_meta={"phase": "define", "planned_units": 2},
                )
                for i in range(18):
                    is_verify = i % 3 != 0
                    _insert_card(
                        conn,
                        task_id=f"t_176_{i:02d}",
                        title=f"[{'verify:code' if is_verify else 'build'}] PR #176 card {i}",
                        workstream=two_unit_workstream,
                        session_id=session_id,
                        skill="factonio:verify-code" if is_verify else "factonio:build",
                        created_at=base_ts + 60 + i,
                        body="- Repository: `omnim-ai/factonio`\n- Unit: `planned-units-backend`\n",
                        run_meta={
                            "published_pr": "https://github.com/omnim-ai/factonio/pull/176",
                            **({"verdict": "pass"} if is_verify else {}),
                        },
                    )
                for i in range(6):
                    is_verify = i % 2 == 1
                    _insert_card(
                        conn,
                        task_id=f"t_177_{i:02d}",
                        title=f"[{'verify:code' if is_verify else 'build'}] PR #177 card {i}",
                        workstream=two_unit_workstream,
                        session_id=session_id,
                        skill="factonio:verify-code" if is_verify else "factonio:build",
                        created_at=base_ts + 500 + i,
                        body="- Repository: `omnim-ai/factonio`\n- Unit: `sidebar-collapsed-workstream-ui`\n",
                        run_meta={
                            "published_pr": "https://github.com/omnim-ai/factonio/pull/177",
                            **({"verdict": "pass"} if is_verify else {}),
                        },
                    )

                # 3) Newest workstream (95 cards) pushes t_old_* and t_two_define/t_176_* past rank 100.
                for i in range(95):
                    _insert_card(
                        conn,
                        task_id=f"t_new_{i:03d}",
                        title=f"[build] Newest workstream card {i}",
                        workstream=newest_workstream,
                        session_id=session_id,
                        skill="factonio:build",
                        created_at=base_ts + 600 + i,
                        status="running" if i == 94 else "done",
                        body="- Repository: `omnim-ai/factonio`\n- Unit: `newest-u`\n",
                        run_meta={"published_pr": "https://github.com/omnim-ai/factonio/pull/210"},
                    )
                conn.commit()

            _record_merged_pr(vanished_workstream, 101)
            _record_merged_pr(two_unit_workstream, 176)
            _record_merged_pr(two_unit_workstream, 177)

            client = _api_client()

            # Legacy GET /cards?session_id=<sid> must not drop older workstreams or clip PR #176.
            legacy = client.get(f"/api/plugins/factonio/cards?session_id={session_id}")
            self.assertEqual(legacy.status_code, 200, legacy.text)
            legacy_body = legacy.json()
            self.assertIn(vanished_workstream, legacy_body["workstreams"])
            self.assertIn(two_unit_workstream, legacy_body["workstreams"])
            two_unit_prs = {
                c["pr"]["number"]
                for c in legacy_body["cards"]
                if c.get("workstream") == two_unit_workstream and isinstance(c.get("pr"), dict)
            }
            self.assertEqual(two_unit_prs, {176, 177})

            # Tier-1 lightweight summary GET /workstreams?session_id=<sid> must expose all 3 workstreams
            # accurately with zero raw cards[] / mechanical_verifications payloads.
            summary = client.get(f"/api/plugins/factonio/workstreams?session_id={session_id}")
            self.assertEqual(summary.status_code, 200, summary.text)
            summary_body = summary.json()
            self.assertNotIn("cards", summary_body)
            by_workstream = {w["workstream"]: w for w in summary_body["workstreams"]}
            self.assertEqual(set(by_workstream), {vanished_workstream, two_unit_workstream, newest_workstream})
            two = by_workstream[two_unit_workstream]
            self.assertNotIn("mechanical_verifications", two)
            self.assertEqual(two["planned_units"], 2)
            self.assertTrue(two["closed"])
            self.assertEqual(two["state"], "completed")
            self.assertEqual(len(two["units"]), 2)
            self.assertTrue(all(u["merged"] and u["is_complete"] for u in two["units"]))

    def test_single_workstream_detail_fetch_returns_over_100_cards_unclipped(self) -> None:
        session_id = "sess_large_single"
        workstream = "omnim-ai-factonio-large-single"
        base_ts = time.time() - 5_000.0

        with isolated_hermes_home() as home:
            db_path = home / "kanban.db"
            with contextlib.closing(_init_kanban_db(db_path)) as conn:
                for i in range(128):
                    _insert_card(
                        conn,
                        task_id=f"t_big_{i:03d}",
                        title=f"[build] Card {i}",
                        workstream=workstream,
                        session_id=session_id,
                        skill="factonio:build",
                        created_at=base_ts + i,
                        body="- Repository: `omnim-ai/factonio`\n- Unit: `big-u`\n",
                    )
                conn.commit()

            client = _api_client()
            resp = client.get(f"/api/plugins/factonio/cards?workstream={workstream}&session_id={session_id}")
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertEqual(len(body["cards"]), 128)


# --- Targeted Unit 1 tests (workstream-first summary core, single-open fail-closed API) -----------------------------

def _wire(cid: str, phase: str, *, at: float, status: str = "done", **extra: Any) -> dict[str, Any]:
    """One serialized Thread Card as `GET /cards` emits it (the fields the summary core reads)."""
    return {"id": cid, "phase": phase, "status": status, "created_at": at, "started_at": None, "workstream": "ws",
            "title": f"[{phase}] {cid}", "parents": [], "pr": None, "local_target": None, "unit": None,
            "verdict": None, "block_kind": None, "block_reason": None, "last_error": None, "summary": None,
            "panel_id": None, "panel_vendor": None, **extra}


def _pr(n: int) -> dict[str, Any]:
    return {"repo": "acme/api", "number": n, "url": f"https://github.com/acme/api/pull/{n}"}


SHA = "c" * 40


class TestWorkstreamSummaryCore(unittest.TestCase):
    def _ws(self, cards: list[dict[str, Any]], meta: Any = None, trail: Any = (), **kw: Any) -> dict[str, Any]:
        from factonio.metrics.workstream_summary import summarize_workstream

        return summarize_workstream(kw.pop("workstream", "acme-api-feature"), cards, meta,
                                    None if trail is None else list(trail), **kw)

    def test_merged_two_unit_workstream_is_completed_and_compact(self):
        cards = [_wire("d", "define", at=1)]
        for n, at in ((7, 2), (8, 5)):
            cards += [_wire(f"b{n}", "build", at=at, pr=_pr(n)), _wire(f"v{n}", "verify-code", at=at + 1, pr=_pr(n),
                                                                         verdict="pass")]
        meta = {"mode": "feature", "planned_units": 2, "closed": True, "closed_reason": "all_units_merged",
                "merged_prs": [{"repo": "acme/api", "number": 7}, {"number": 8}], "mechanical_verifications": [{"x": 1}],
                "report_path": "/secret/investigation.md", "display_name": "Auth rework"}
        ws = self._ws(cards, meta, repos=["acme/api"])
        self.assertEqual((ws["state"], ws["mode"], ws["planned_units"], ws["closed"], ws["card_count"]),
                         ("completed", "feature", 2, True, 5))
        self.assertEqual([(u["key"], u["state"], u["badge"], u["merged"], u["is_complete"]) for u in ws["units"]],
                         [("pr:acme/api#8", "merged", "Merged", True, True), ("pr:acme/api#7", "merged", "Merged",
                                                                             True, True)])
        self.assertEqual(set(ws["units"][0]), {"key", "kind", "title", "state", "badge", "tone", "merged",
                                               "is_complete", "countersigned"})
        self.assertEqual((ws["framing"], ws["repo"], ws["display_name"]),
                         ({"define": "done", "design": "skipped"}, "acme/api", "Auth rework"))
        self.assertTrue(ws["can_archive"])
        self.assertEqual((ws["human_badge"], ws["human_turn"]), (None, False))
        for leaked in ("mechanical_verifications", "report_path", "cards"):
            self.assertNotIn(leaked, ws)

    def test_needs_input_and_rejects_drive_attention_subtitle_and_badge(self):
        reject = _wire("v1", "verify-code", at=2, pr=_pr(3), verdict="reject", summary="Tests  fail\nhard")
        blocked = _wire("b2", "build", at=3, status="blocked", block_kind="needs_input", unit="pay",
                        block_reason="Which DB?")
        ws = self._ws([_wire("b1", "build", at=1, pr=_pr(3)), reject, blocked], {"merged_prs": []})
        self.assertEqual((ws["state"], ws["human_badge"], ws["human_turn"]), ("attention", "Needs reply", True))
        merged = self._ws([blocked | {"pr": _pr(3)}, _wire("b1", "build", at=1, pr=_pr(3))], {"merged_prs": [{"number": 3}]})
        self.assertEqual((merged["human_badge"], merged["human_turn"]), (None, False), "a merged unit is settled")
        self.assertEqual([u["badge"] for u in ws["units"]], ["Needs reply", "Rejected"])
        self.assertEqual(ws["attention_subtitle"], {"text": "Which DB?", "tone": "bad"})
        self.assertEqual(ws["unresolved_attention"], 2)
        reject["attention_summary"] = {"headline": "Two tests fail", "detail": "Fix the parser."}
        self.assertEqual(self._ws([reject])["attention_subtitle"], {"text": "Two tests fail", "tone": "bad"})
        reject["attention_summary"] = None
        self.assertEqual(self._ws([reject])["attention_subtitle"]["text"], "Tests fail hard")
        fixed = self._ws([_wire("b1", "build", at=1, pr=_pr(3)), reject,
                          _wire("b3", "build", at=4, pr=_pr(3), status="running")])
        self.assertEqual((fixed["state"], fixed["units"][0]["badge"], fixed["attention_subtitle"]),
                         ("active", "Building", None))

    def test_shared_framing_attention_design_awaiting_and_stray_running(self):
        from factonio.metrics.workstream_summary import empty_session

        define = _wire("d", "define", at=1, status="triage", block_reason="x" * 120)
        ws = self._ws([define, _wire("g", "design", at=2)])
        self.assertEqual((ws["shared_attention"], ws["framing"]["define"]), ("block", "attention"))
        self.assertEqual(len(ws["attention_subtitle"]["text"]), 80)
        self.assertTrue(ws["attention_subtitle"]["text"].endswith("…"))
        design = self._ws([_wire("d", "define", at=1), _wire("g", "design", at=2)])
        self.assertEqual((design["framing"]["design"], design["human_badge"], design["human_turn"]),
                         ("awaiting", "Approve design", True))
        approved = [{"decision": "approve_design", "card_id": "g", "ts": "2026-01-01T00:00:00Z"}]
        self.assertEqual(self._ws([_wire("g", "design", at=2)], trail=approved)["framing"]["design"], "done")
        unknown = self._ws([_wire("g", "design", at=2)], trail=None)
        self.assertEqual((unknown["human_badge"], unknown["human_turn"]), (None, False))
        stray = self._ws([_wire("x", "verify-formal", at=1, status="running")], workstream="")
        self.assertEqual((stray["has_stray_running"], stray["can_archive"], stray["state"]), (True, False, "active"))
        self.assertEqual(empty_session()["counts"]["total_cards"], 0)

    def test_completion_durations_golden_vector_and_fail_closed_inputs(self):
        from factonio.metrics.workstream_summary import completion_durations

        cards = [{"created_at": 1796572669, "completed_at": 1796572900, "active_duration_seconds": 200},
                 {"created_at": 1796573000, "completed_at": 1796573700, "active_duration_seconds": 900},
                 {"created_at": 1796573710, "completed_at": 1796573900, "active_duration_seconds": None}]
        land = {"decision": "land_change", "result": "merged", "is_superseded": False}
        rows = [land | {"ts": "2026-12-06T16:19:19.989415Z"}, land | {"is_superseded": True, "ts": "2026-12-06T17:20:00Z"},
                land | {"result": "blocked", "ts": "2026-12-06T17:20:00Z"}]
        self.assertEqual(completion_durations(cards, rows), (1290, 1100))  # ms truncation: never 1291
        self.assertEqual(completion_durations(cards, []), (1231, 1100))
        self.assertEqual(completion_durations(cards, None), (None, 1100))
        no_active = [c | {"active_duration_seconds": None} for c in cards]
        self.assertEqual(completion_durations(no_active, rows), (1290, None))
        for out in (completion_durations(cards, rows), completion_durations([], [])):
            self.assertTrue(all(type(v) in (int, type(None)) for v in out), out)
        base = [{"created_at": 1000, "completed_at": 1010}]
        late = {"decision": "merge_pr", "result": "merged", "ts": "1970-01-01T00:20:00.9999Z"}
        self.assertEqual(completion_durations(base, [late])[0], 200, "historical merge_pr rows count")
        self.assertEqual(completion_durations(base, [late | {"ts": "1970-01-01T01:20:00+01:00"}])[0], 200)
        for ts in ("1970-01-01T00:20:00", "1970-01-01 00:20:00Z", "1970-01-01T00:20:00+0100", 1200, 1200.0, True,
                   None, "", "1970-01-01T00:20:00z", "\u0661970-01-01T00:20:00Z", "1970-02-30T00:20:00Z"):
            self.assertEqual(completion_durations(base, [late | {"ts": ts}])[0], 10, repr(ts))
        day = [{"created_at": 1796515200, "completed_at": 1796515260}]  # Desktop `trailMs` agrees on every offset below
        for offset in ("+00:60", "-00:60", "+24:00", "-24:00", "+99:00", "+23:60"):
            self.assertEqual(completion_durations(day, [late | {"ts": f"2026-12-06T23:59:59{offset}"}])[0], 60, offset)
        for offset, wall in (("+23:58", 119), ("-23:59", 172739), ("-00:00", 86399)):
            self.assertEqual(completion_durations(day, [late | {"ts": f"2026-12-06T23:59:59{offset}"}])[0], wall, offset)
        for bad_row in (late | {"result": "pass"}, late | {"decision": "publish_change"}, late | {"is_superseded": True},
                        late | {"decision": ["land_change"]}, "land_change", None):
            self.assertEqual(completion_durations(base, [bad_row])[0], 10, repr(bad_row))
        self.assertEqual(completion_durations(base, [late | {"ts": "1970-01-01T00:00:01Z"}])[0], 10, "max end wins")
        bad_numbers = (True, False, float("nan"), float("inf"), -float("inf"), -5, 0, "1500", None)
        for bad in bad_numbers:
            got = completion_durations([{"created_at": 1000, "completed_at": 1010}, {"created_at": bad, "completed_at": bad,
                                        "active_duration_seconds": bad}], [])
            self.assertEqual(got, (10, 0 if type(bad) is int and bad == 0 else None), repr(bad))  # 0s active is real
        self.assertEqual(completion_durations([{"created_at": 1000.5, "completed_at": 999,
                                                "active_duration_seconds": 0.9}], []), (0, 0), "clamped at zero")
        self.assertEqual(completion_durations([{"created_at": 1000}], []), (None, None), "no end")
        self.assertEqual(completion_durations([{"completed_at": 1000}], [late]), (None, None), "no start")
        self.assertEqual(completion_durations([{"created_at": 1, "active_duration_seconds": 2.7},
                                               {"active_duration_seconds": 3.6}], [])[1], 6, "floor of the sum")
        huge = [{"created_at": 1000, "completed_at": 1e308, "active_duration_seconds": 1e308},
                {"created_at": 2000, "completed_at": 10**400, "active_duration_seconds": 1e308}]
        wall, active = completion_durations(huge, [])
        self.assertEqual((type(wall), type(active)), (int, int), "finite JSON numbers never overflow")
        self.assertEqual((wall, active), (10**400 - 1000, 2 * 10**308))  # JSON decimal 1e308, not its binary float
        self.assertEqual(completion_durations(huge[:1], [late]), (10**308 - 1000, 10**308))
        for parts, floor_sum in (((0.3, 0.7), 1), ((50.9, 0.1), 51), ((0.1, 0.2, 0.7), 1)):  # decimal, as JSON/JS sum
            cards = [{"active_duration_seconds": a} for a in parts]
            self.assertEqual(completion_durations(cards, [])[1], floor_sum, repr(parts))
        self.assertEqual(completion_durations([{"created_at": 0.4, "completed_at": 1.4}], [])[0], 1, "decimal wall")
        for start in (2**53 + 1, 10**400):  # the start stays exact: never rounded through float
            exact = [{"created_at": start, "completed_at": start + 2}, {"created_at": start + 1, "completed_at": start}]
            self.assertEqual(completion_durations(exact, [])[0], 2, repr(start))

    def test_completion_fields_only_on_completed_workstreams(self):
        merged = [{"decision": "land_change", "result": "merged", "is_superseded": False, "ts": "1970-01-01T00:00:40Z"}]
        done = [_wire("b", "build", at=10, pr=_pr(7), completed_at=20, active_duration_seconds=5),
                _wire("v", "verify-code", at=21, pr=_pr(7), verdict="pass", completed_at=30, active_duration_seconds=4)]
        ws = self._ws(done, {"merged_prs": [{"number": 7}]}, trail=merged)
        self.assertEqual((ws["state"], ws["completion_wall_seconds"], ws["completion_active_seconds"]),
                         ("completed", 30, 9))
        self.assertIsNone(self._ws(done, {"merged_prs": [{"number": 7}]}, trail=None)["completion_wall_seconds"])
        inv = self._ws([_wire("i", "investigate", at=100, completed_at=160.7, active_duration_seconds=50.9)],
                       {"mode": "investigate", "read_only": True}, workstream="acme-api-inv")
        self.assertEqual((inv["state"], inv["units"], inv["completion_wall_seconds"], inv["completion_active_seconds"]),
                         ("completed", [], 60, 50))
        running = done + [_wire("b2", "build", at=40, status="running", unit="next", active_duration_seconds=3)]
        reject = [done[0], done[1] | {"verdict": "reject"}]
        for cards, state in ((running, "active"), (reject, "attention")):
            ws = self._ws(cards, {"merged_prs": []}, trail=merged)
            self.assertEqual((ws["state"], ws["completion_wall_seconds"], ws["completion_active_seconds"]),
                             (state, None, None))
        huge = [_wire("i", "investigate", at=100, completed_at=1e308, active_duration_seconds=1e308),
                _wire("j", "investigate", at=101, completed_at=1e308, active_duration_seconds=1e308)]
        big = self._ws(huge, {"mode": "investigate", "read_only": True}, workstream="acme-api-inv")
        self.assertEqual((big["state"], big["completion_wall_seconds"], big["completion_active_seconds"]),
                         ("completed", 10**308 - 100, 2 * 10**308))
        exact = self._ws([_wire("i", "investigate", at=2**53 + 1, completed_at=2**53 + 3)],
                         {"mode": "investigate", "read_only": True}, workstream="acme-api-inv")
        self.assertEqual((exact["state"], exact["completion_wall_seconds"], exact["created_at"]),
                         ("completed", 2, float(2**53 + 1)), "exact wall; the created_at projection is unchanged")

    def test_repo_prefers_resolved_meta_then_normalized_longest_prefix(self):
        cards = [_wire("d", "define", at=1)]
        cases = [
            ({"repo": "acme/web"}, ["acme/api"], "acme/web"),          # resolved pre-PR repo wins
            ({"repo": "acme/holdout-x"}, ["acme/api"], None),          # tainted resolved value: fail closed
            ({"repo": "not a repo"}, ["acme/api"], None),              # malformed resolved value: fail closed
            ({"repo": None}, ["acme/api"], None),                      # served null is authoritative
            ({}, ["Acme/API"], "Acme/API"),                            # legacy meta: case-insensitive prefix
            (None, ["acme/api", "acme/api-v2"], "acme/api-v2"),        # longest prefix wins
            (None, ["acme/my.api"], None),                              # `acme-my-api-` does not prefix
            (None, ["acme/holdout-api", "x", 7], None),                 # tainted / invalid candidates skipped
        ]
        for meta, repos, expected in cases:
            with self.subTest(meta=meta, repos=repos):
                self.assertEqual(self._ws(cards, meta, workstream="acme-api-v2-feature", repos=repos)["repo"],
                                 expected)
        self.assertEqual(self._ws(cards, None, workstream="acme-my-api-x", repos=["acme/my.api"])["repo"],
                         "acme/my.api")
        self.assertEqual(self._ws(cards, {}, workstream="ACME-API-feature", repos=["acme/api"])["repo"], "acme/api")
        self.assertIsNone(self._ws(cards, None, workstream="acme-api-", repos=["acme/api"])["repo"])

    def test_empty_card_matched_registry_entry_falls_through_to_trail_budget(self):
        from factonio.metrics.cards import _resolve_repo_max_retries

        repos = {"acme-empty": {}, "acme-api": {"repo": "acme/api", "max_fix_rounds": 5}}
        cards = [{"pr": {"repo": "acme-empty", "pr_number": 1}}]
        self.assertEqual(_resolve_repo_max_retries("zz-x", cards, "acme-api", repos, 4), 5)
        self.assertEqual(_resolve_repo_max_retries("acme-api-x", cards, None, repos, 4), 5)

    def test_local_branch_ready_to_publish_and_panel_consensus(self):
        target = {"repo": "acme/api", "branch": "feat/x", "head_sha": SHA}
        lanes = [_wire(f"v{i}", "verify-code", at=2 + i, local_target=target, verdict="pass", panel_id="vp_1",
                       panel_vendor=vendor) for i, vendor in enumerate(("openai", "anthropic"))]
        cards = [_wire("b", "build", at=1, local_target=target), *lanes]
        passed = [{"decision": "verify_panel_consensus", "result": "pass", "ts": "2026-01-02T00:00:00Z",
                   "evidence": {"panel_id": "vp_1", "lanes": ["v0", "v1"]}}]
        ws = self._ws(cards, trail=passed)
        self.assertEqual((ws["human_badge"], ws["human_turn"], ws["units"][0]["state"], ws["units"][0]["badge"],
                          ws["units"][0]["tone"]), ("Ready to publish", True, "human", "Ready to publish", "warn"))
        pending = self._ws(cards)
        self.assertEqual((pending["human_turn"], pending["units"][0]["badge"], pending["state"]),
                         (False, "Pending", "active"))
        lanes[1]["verdict"] = "reject"
        lanes[1]["summary"] = "Unsafe"
        split = self._ws(cards, trail=passed)
        self.assertEqual((split["units"][0]["badge"], split["state"]), ("Rejected", "attention"))
        self.assertEqual(split["attention_subtitle"], {"text": "anthropic reject vs openai pass", "tone": "bad"})
        spawned = [{"decision": "spawn_verify", "ts": "2026-01-01T00:00:00Z",
                    "evidence": {"panel_id": "vp_1", "expected_lane_count": 3, "panel_lanes": [{"task_id": "v9"}]}}]
        lanes[1]["verdict"] = "pass"
        short = self._ws(cards, trail=passed + spawned)
        self.assertEqual(short["units"][0]["badge"], "Inconclusive")

    def test_standard_local_verification_and_mechanical_holds(self):
        target = {"repo": "acme/api", "branch": "feat/y", "head_sha": SHA}
        cards = [_wire("b", "build", at=1, local_target=target),
                 _wire("c", "verify-code", at=2, local_target=target, verdict="pass"),
                 _wire("h", "verify-behavior", at=3, local_target=target, verdict="pass")]
        self.assertTrue(self._ws(cards)["human_turn"])
        gate = {"target_mode": "local", "branch": "feat/y", "repo_slug": "acme-api", "status": "fail",
                "ts": "2099-01-01T00:00:00Z"}
        held = self._ws(cards, {"mechanical_verifications": [gate]})
        self.assertEqual(held["units"][0]["state"], "human", "a ready local branch stays the human's turn")
        pr_cards = [_wire("b", "build", at=1, pr=_pr(5)), _wire("c", "verify-code", at=2, pr=_pr(5), verdict="pass")]
        pr_gate = {"target_mode": "pr", "pr_number": 5, "repo_slug": "acme-api", "ts": "2099-01-01T00:00:00Z"}
        cases = [({"status": "fail"}, "Blocked", "attention"), ({"status": "pending"}, "Waiting on CI", "active"),
                 ({"status": "pass", "mechanical_checks": {"status": "pass", "failed_sub_checks": ["doctor"]}},
                  "Blocked", "attention"),
                 ({"status": "pass", "harness_present": False, "ci_gate": {"status": "pending"}}, "Waiting on CI",
                  "active"),
                 ({"status": "skipped", "harness_present": False, "local_layer_a": "fail"}, "Blocked", "attention"),
                 ({"status": "running", "live": True}, "Verifying", "active"),
                 ({"status": "pass", "mechanical_checks": {"status": "pass", "cqs_ok": 1}}, "Blocked", "attention"),
                 ({"status": "pass", "mechanical_checks": "pass"}, "Passed", "completed")]
        for extra, badge, state in cases:
            with self.subTest(extra=extra):
                ws = self._ws(pr_cards, {"mechanical_verifications": [{**pr_gate, **extra}]})
                self.assertEqual((ws["units"][0]["badge"], ws["state"]), (badge, state))
        live = {**pr_gate, "status": "running", "live": True}
        self.assertTrue(self._ws(pr_cards, {"mechanical_verifications": [live]})["has_live_checks"])
        settled = {"mechanical_verifications": [live], "merged_prs": [{"repo": "acme-api", "number": 5}]}
        self.assertFalse(self._ws(pr_cards, settled)["has_live_checks"])
        stale = {**pr_gate, "status": "fail", "ts": "1970-01-01T00:00:00.5Z"}
        self.assertEqual(self._ws(pr_cards, {"mechanical_verifications": [stale]})["units"][0]["badge"], "Passed")

    def test_nested_repo_publishes_and_a_landed_local_branch_settles_at_its_exact_head(self):
        target = {"repo": "group/sub/app", "branch": "feat/z", "head_sha": SHA, "base_branch": "main"}
        cards = [_wire("b", "build", at=1, local_target=target),
                 _wire("c", "verify-code", at=2, local_target=target, verdict="pass"),
                 _wire("h", "verify-behavior", at=3, local_target=target, verdict="pass")]
        self.assertEqual(self._ws(cards)["units"][0]["badge"], "Ready to publish")
        landed = {"repo": "group/sub/app", "number": None, "change_id": "feat/z", "head_sha": SHA, "base_branch": "main"}
        ws = self._ws(cards, {"merged_prs": [landed]})
        unit = ws["units"][0]
        self.assertEqual((unit["badge"], unit["merged"], unit["is_complete"], ws["human_turn"], ws["human_badge"]),
                         ("Merged", True, True, False, None))
        for other in ({"head_sha": "d" * 40}, {"base_branch": "release"}, {"repo": "group/other"},
                      {"change_id": "feat/q"}, {"number": 4}):
            with self.subTest(other=other):
                unsettled = self._ws(cards, {"merged_prs": [{**landed, **other}]})["units"][0]
                self.assertEqual((unsettled["badge"], unsettled["merged"]), ("Ready to publish", False))

    def test_older_landing_on_a_reused_local_branch_never_settles_a_newer_round(self):
        def rnd(branch: str, sha: str, at: int, code: str = "pass") -> list[dict[str, Any]]:
            t = {"repo": "group/sub/app", "branch": branch, "head_sha": sha, "base_branch": "main"}
            return [_wire(f"b{sha[0]}", "build", at=at, local_target=t),
                    _wire(f"c{sha[0]}", "verify-code", at=at + 1, local_target=t, verdict=code),
                    _wire(f"h{sha[0]}", "verify-behavior", at=at + 2, local_target=t, verdict="pass")]

        def unit(branch: str, cards: list[dict[str, Any]]) -> tuple[Any, ...]:
            landed = {"repo": "group/sub/app", "number": None, "change_id": branch, "head_sha": SHA,
                      "base_branch": "main"}
            (u,) = self._ws(cards, {"merged_prs": [landed]})["units"]
            return u["badge"], u["merged"], u["is_complete"]

        for branch in ("feat/kept", "feat/gone"):
            self.assertEqual(unit(branch, rnd(branch, SHA, 1)), ("Merged", True, True), branch)
        new, b = "e" * 40, "feat/kept"
        newer = {
            "Building": [_wire("be", "build", at=4, status="running",
                               local_target={"repo": "group/sub/app", "branch": b, "head_sha": new})],
            "Rejected": rnd(b, new, 4, code="reject"),
            "Ready to publish": rnd(b, new, 4),
        }
        for badge, extra in newer.items():
            self.assertEqual(unit(b, rnd(b, SHA, 1) + extra), (badge, False, False), badge)
        targetless = _wire("bx", "build", at=4, status="running", parents=["hc"])
        self.assertEqual(unit(b, rnd(b, SHA, 1) + [targetless]), ("Building", False, False))
        late = _wire("lc", "verify-code", at=5, verdict="pass",
                     local_target={"repo": "group/sub/app", "branch": b, "head_sha": SHA, "base_branch": "main"})
        self.assertEqual(unit(b, rnd(b, SHA, 1) + [targetless, late]), ("Building", False, False))
        self.assertEqual(unit(b, rnd(b, SHA, 1) + [late]), ("Merged", True, True))
        dev = _wire("bd", "build", at=6, status="running", local_target={"repo": "group/sub/app", "branch": b,
                                                                           "head_sha": SHA.upper(), "base_branch": "dev"})
        self.assertEqual(unit(b, rnd(b, SHA, 1) + [dev])[1:], (False, False))

    def test_a_superseded_verified_round_of_a_landed_unit_never_asks_to_publish(self):
        def rnd(sha: str, at: int) -> list[dict[str, Any]]:
            t = {"repo": "group/sub/app", "branch": "feat/kept", "head_sha": sha, "base_branch": "main"}
            return [_wire(f"b{sha[0]}", "build", at=at, local_target=t),
                    _wire(f"c{sha[0]}", "verify-code", at=at + 1, local_target=t, verdict="pass"),
                    _wire(f"h{sha[0]}", "verify-behavior", at=at + 2, local_target=t, verdict="pass")]

        landed = {"repo": "group/sub/app", "number": None, "change_id": "feat/kept", "head_sha": SHA,
                  "base_branch": "main"}
        settled = self._ws(rnd("a" * 40, 1) + rnd(SHA, 4), {"merged_prs": [landed]})
        self.assertEqual([(u["badge"], u["merged"]) for u in settled["units"]], [("Merged", True)])
        self.assertEqual((settled["human_turn"], settled["human_badge"], settled["state"]), (False, None, "completed"))
        current = self._ws(rnd("a" * 40, 1), {"merged_prs": [landed]})
        self.assertEqual((current["human_turn"], current["human_badge"]), (True, "Ready to publish"))

    def test_only_the_newest_round_of_a_local_branch_asks_to_publish(self):
        def rnd(sha: str, at: int, branch: str = "feat/kept", repo: str = "acme/api", pr: Any = None,
                **build: Any) -> list[dict[str, Any]]:
            t = {"repo": repo, "branch": branch, "head_sha": sha, "base_branch": "main"}
            return [_wire(f"b{sha[0]}{branch[-1]}", "build", at=at, local_target=t, pr=pr, **build),
                    _wire(f"c{sha[0]}{branch[-1]}", "verify-code", at=at + 1, local_target=t, pr=pr, verdict="pass"),
                    _wire(f"h{sha[0]}{branch[-1]}", "verify-behavior", at=at + 2, local_target=t, pr=pr,
                          verdict="pass")]

        def view(cards: list[dict[str, Any]]) -> tuple[Any, ...]:
            ws = self._ws(cards)
            return ws["human_badge"], ws["state"], [(u["key"], u["badge"], u["is_complete"]) for u in ws["units"]]

        old, new, published = "a" * 40, "e" * 40, {**_pr(8), "published": True}
        # The newer head was published as Change #8: the obsolete older local round never asks to publish.
        self.assertEqual(view(rnd(old, 1) + rnd(new, 4, pr=published)), (None, "completed", [
            ("pr:acme/api#8", "Passed", True), ("local:feat/kept", "Passed", True)]))
        self.assertEqual(view(rnd(old, 1) + rnd(new, 4, repo="ACME/API", pr=published))[0], None)
        # A newer, unverified head on the branch supersedes the older verified round too.
        running = _wire("bn", "build", at=9, status="running", local_target=rnd(new, 4)[0]["local_target"])
        self.assertEqual(view(rnd(old, 1) + [running])[0], None)
        # Reverse direction: the older head was published; the newer verified head is the one to publish.
        self.assertEqual(view(rnd(old, 1, pr=published) + rnd(new, 4)), ("Ready to publish", "completed", [
            ("local:feat/kept", "Ready to publish", False), ("pr:acme/api#8", "Passed", True)]))
        # Independent branches and repos never suppress each other.
        for other in (rnd(new, 4, branch="feat/other", pr=published), rnd(new, 4, repo="acme/web", pr=published)):
            with self.subTest(other=other[0]["local_target"]):
                badge, _, units = view(rnd(old, 1) + other)
                self.assertEqual((badge, units[-1]), ("Ready to publish", ("local:feat/kept", "Ready to publish", False)))
        # A newer verify lane (not a Build) on the same branch never supersedes the Build.
        lane = _wire("lx", "verify-code", at=9, verdict="pass", local_target=rnd(new, 4)[0]["local_target"])
        self.assertEqual(view(rnd(old, 1) + [lane])[0], "Ready to publish")

    def test_late_rejection_settles_only_with_its_landed_local_round(self):
        def rnd(sha: str, at: int, code: str = "pass") -> list[dict[str, Any]]:
            t = {"repo": "group/sub/app", "branch": "feat/kept", "head_sha": sha, "base_branch": "main"}
            return [_wire(f"b{sha[0]}", "build", at=at, local_target=t),
                    _wire(f"c{sha[0]}", "verify-code", at=at + 1, local_target=t, verdict=code),
                    _wire(f"h{sha[0]}", "verify-behavior", at=at + 2, local_target=t, verdict="pass")]

        def landed(sha: str) -> dict[str, Any]:
            return {"merged_prs": [{"repo": "group/sub/app", "number": None, "change_id": "feat/kept",
                                    "head_sha": sha, "base_branch": "main"}]}

        old = "a" * 40
        late = _wire("lr", "verify-code", at=10, verdict="reject",
                     local_target={"repo": "group/sub/app", "branch": "feat/kept", "head_sha": old,
                                   "base_branch": "main"})
        settled = self._ws(rnd(old, 1) + rnd(SHA, 4) + [late], landed(SHA))
        self.assertEqual([(u["badge"], u["merged"], u["is_complete"]) for u in settled["units"]],
                         [("Merged", True, True)])
        self.assertEqual((settled["state"], settled["unresolved_attention"]), ("completed", 0))
        active = self._ws(rnd(old, 1) + rnd(SHA, 4, code="reject"), landed(old))
        self.assertEqual([(u["badge"], u["merged"]) for u in active["units"]], [("Rejected", False)])
        self.assertEqual((active["state"], active["unresolved_attention"]), ("attention", 1))

    def test_creation_order_parity_status_stability_and_created_at(self):
        from factonio.metrics.workstream_summary import order_workstreams

        # Parity fixture shared with the Desktop `partitionWorkstreamUnits` test: Units newest-first, tie id DESC.
        parity = [_wire("d", "define", at=1), _wire("b7", "build", at=2, pr=_pr(7)),
                  _wire("v7", "verify-code", at=3, pr=_pr(7)), _wire("b8", "build", at=5, pr=_pr(8)),
                  _wire("b9", "build", at=5, pr=_pr(9))]
        self.assertEqual([u["key"] for u in self._ws(parity)["units"]], ["pr:acme/api#9", "pr:acme/api#8",
                                                                        "pr:acme/api#7"])
        self.assertEqual(self._ws(parity)["created_at"], 1.0)
        bad = [_wire(f"x{i}", "build", at=0, created_at=at)
               for i, at in enumerate((None, 0, -3.0, float("nan"), float("inf"), True, "5"))]
        self.assertIsNone(self._ws(bad)["created_at"])
        self.assertEqual(self._ws(bad + [_wire("y", "build", at=7), _wire("z", "define", at=4.5)])["created_at"], 4.5)

        def order(variant: dict[str, Any], extra: tuple[dict[str, Any], ...] = ()) -> list[str]:
            fixtures = {"old": [_wire("o1", "build", at=10, pr=_pr(1))], "new": [_wire("n1", "define", at=20)],
                        "none": [_wire("u1", "build", at=0, created_at=None)]}
            rows = [self._ws([c | variant for c in cards] + (list(extra) if ws == "old" else []), workstream=ws)
                    for ws, cards in fixtures.items()]
            return [w["workstream"] for w in order_workstreams(rows)]

        self.assertEqual(order({}), ["new", "old", "none"])
        for variant in ({"status": "running"}, {"status": "blocked", "block_kind": "needs_input"},
                        {"verdict": "reject"}, {"started_at": 99.0}, {"status": "triage", "block_reason": "x"}):
            with self.subTest(variant=variant):
                self.assertEqual(order(variant), ["new", "old", "none"])
        self.assertEqual(order({}, (_wire("o2", "build", at=30, status="blocked", block_kind="needs_input"),)),
                         ["new", "old", "none"], "a newer card never moves an existing Workstream up")

    def test_session_ordering_and_counts(self):
        from factonio.metrics.workstream_summary import clip_line, order_workstreams, served_line, session_counts

        rows = [{"workstream": t, "state": s, "created_at": at, "unresolved_attention": a, "card_count": n}
                for t, s, at, a, n in (("b", "completed", 9.0, 0, 2), ("c", "active", 1.0, 0, 3),
                                       ("a", "active", 1.0, 0, 1), ("d", "attention", None, 2, 4))]
        # Newest creation first whatever the state; ties by `workstream` code-point ASC; null created_at last.
        self.assertEqual([w["workstream"] for w in order_workstreams(rows)], ["b", "a", "c", "d"])
        nulls = [{"workstream": t, "created_at": None} for t in ("b", "B", "a")] + [{"workstream": "z"}]
        self.assertEqual([w["workstream"] for w in order_workstreams(nulls)], ["B", "a", "b", "z"])
        self.assertEqual(session_counts(rows), {"all": 4, "active": 3, "attention": 1, "done": 1,
                                                "unresolved_attention": 2, "total_cards": 10})
        self.assertEqual((served_line(" Name ", 55), served_line("a\tb", 55), served_line("x" * 56, 55)),
                         ("Name", None, None))
        self.assertIsNone(served_line("see holdout/scenario.md", 55))
        self.assertEqual((clip_line("a\x00 \n b", 80), clip_line("   ", 80), clip_line(3, 80)), ("a b", None, None))


# --- Countersigned Unit state ------------------------------------------------------------------------------------

CS_HEAD, CS_OTHER = "a" * 40, "b" * 40


def _cs_pr(head: str = CS_HEAD) -> dict[str, Any]:
    return {**_pr(7), "head_sha": head}


def _countersign(**over: Any) -> dict[str, Any]:
    """One public `governing_trail` ``countersign_rejection`` row covering PR acme/api#7 card ``v1`` at `CS_HEAD`."""
    ev = {"change_id": 7, "repo": "acme/api", "head_sha": CS_HEAD, "verify_card_ids": ["v1"], **over.pop("ev", {})}
    return {"id": "d_cs1", "ts": "2026-01-02T00:00:00Z", "workstream": "ws", "decision": "countersign_rejection",
            "phase": "merge", "result": "countersigned", "actor": "cli", "why": "flaky e2e accepted",
            "is_superseded": False, "evidence": ev, **over}


def _cs_cards(**over: Any) -> list[dict[str, Any]]:
    """Build ``b1`` -> rejected Code Check ``v1`` + passing Behavior Check ``v2`` on PR acme/api#7."""
    head = over.pop("head", CS_HEAD)
    cards = [_wire("b1", "build", at=1, pr=_cs_pr(head)),
             _wire("v1", "verify-code", at=2, pr=_cs_pr(head), verdict="reject", summary="Unsafe parser"),
             _wire("v2", "verify-behavior", at=3, pr=_cs_pr(head), verdict="pass")]
    for card in cards:
        card.update(over.pop(card["id"], {}))
    return cards + over.pop("extra", [])


_CS_PANEL = [_wire(f"p{i}", "verify-code", at=2.5 + i, pr=_cs_pr(), verdict=v, panel_id="vp_1", panel_vendor=vendor)
             for i, (v, vendor) in enumerate((("reject", "openai"), ("pass", "anthropic")))]
_CS_GATE = {"target_mode": "pr", "pr_number": 7, "repo_slug": "acme-api", "ts": "2099-01-01T00:00:00Z"}

# name -> (cards, meta, governing rows, (unit state, badge, tone, countersigned, merged, is_complete), ws state)
COUNTERSIGN_PARITY: dict[str, tuple[Any, ...]] = {
    "pre_land_covered": (_cs_cards(), {}, [_countersign()],
                         ("countersigned", "Countersigned", "muted", True, False, False), "active"),
    "no_countersign": (_cs_cards(), {}, [], ("attention", "Rejected", "bad", False, False, False), "attention"),
    "merged_and_covered": (_cs_cards(), {"merged_prs": [{"number": 7, "repo": "acme/api"}]}, [_countersign()],
                           ("merged", "Countersigned", "muted", True, True, True), "completed"),
    "merged_uncovered": (_cs_cards(), {"merged_prs": [{"number": 7, "repo": "acme/api"}]}, [],
                         ("merged", "Merged", "ok", False, True, True), "completed"),
    "revoked": (_cs_cards(), {}, [_countersign(is_superseded=True)],
                ("attention", "Rejected", "bad", False, False, False), "attention"),
    "head_moved": (_cs_cards(head=CS_OTHER), {}, [_countersign()],
                   ("attention", "Rejected", "bad", False, False, False), "attention"),
    "headless_cards": (_cs_cards(head=None), {}, [_countersign()],
                       ("countersigned", "Countersigned", "muted", True, False, False), "active"),
    "partial_failing_set": (_cs_cards(v2={"verdict": "inconclusive"}), {}, [_countersign()],
                            ("attention", "Rejected", "bad", False, False, False), "attention"),
    "inconclusive_covered": (_cs_cards(v1={"verdict": "inconclusive"}), {}, [_countersign()],
                             ("countersigned", "Countersigned", "muted", True, False, False), "active"),
    "other_change": (_cs_cards(), {}, [_countersign(ev={"change_id": 8})],
                     ("attention", "Rejected", "bad", False, False, False), "attention"),
    "agent_actor": (_cs_cards(), {}, [_countersign(actor=None)],
                    ("attention", "Rejected", "bad", False, False, False), "attention"),
    "newer_retry_round": (_cs_cards(extra=[_wire("b2", "build", at=4, pr=_cs_pr(), status="running")]), {},
                          [_countersign()], ("running", "Building", "info", False, False, False), "active"),
    "pending_lane": (_cs_cards(v2={"verdict": None, "status": "ready"}), {}, [_countersign()],
                     ("attention", "Rejected", "bad", False, False, False), "attention"),
    "hard_block_wins": (_cs_cards(extra=[_wire("x", "verify-behavior", at=4, pr=_cs_pr(), status="blocked")]), {},
                        [_countersign()], ("attention", "Rejected", "bad", False, False, False), "attention"),
    "needs_input_wins": (_cs_cards(v2={"verdict": None, "status": "blocked", "block_kind": "needs_input"}), {},
                         [_countersign()], ("needs_input", "Needs reply", "warn", False, False, False), "attention"),
    "mechanical_fail_wins": (_cs_cards(), {"mechanical_verifications": [{**_CS_GATE, "status": "fail"}]},
                             [_countersign()], ("attention", "Blocked", "bad", True, False, False), "attention"),
    "ci_wait_wins": (_cs_cards(), {"mechanical_verifications": [{**_CS_GATE, "status": "pending"}]},
                     [_countersign()], ("gate_wait", "Waiting on CI", "warn", True, False, False), "active"),
    "panel_covered": (_cs_cards(v1={"verdict": "pass"}, extra=_CS_PANEL), {},
                      [_countersign(ev={"verify_card_ids": [], "panel_id": "vp_1"})],
                      ("countersigned", "Countersigned", "muted", True, False, False), "active"),
    "panel_uncovered": (_cs_cards(v1={"verdict": "pass"}, extra=_CS_PANEL), {}, [_countersign()],
                        ("attention", "Rejected", "bad", False, False, False), "attention"),
    "covered_panel_mechanical_fail": (
        _cs_cards(v1={"verdict": "pass"}, extra=_CS_PANEL),
        {"mechanical_verifications": [{**_CS_GATE, "status": "fail"}],
         "panel_summaries": {"vp_1": {"headline": "Vendors split on the parser", "detail": "openai rejects."}}},
        [_countersign(ev={"verify_card_ids": [], "panel_id": "vp_1"})],
        ("attention", "Blocked", "bad", True, False, False), "attention"),
}


def _cs_live(*checks: str, **over: Any) -> dict[str, Any]:
    """A live `change_gates` Merge Gate snapshot of PR acme/api#7 at `CS_HEAD`, after Build ``b1``, plus a passed
    Mechanical Verification receipt (so only the live forge snapshot can hold the countersigned Unit)."""
    snap = {"forge": "github", "repo_slug": "acme/api", "change_id": 7, "state": "open", "ok": True,
            "head_sha": CS_HEAD, "checked_at": "2099-01-01T00:00:00Z",
            "ci": {"checks": [{"name": f"c{i}", "status": s} for i, s in enumerate(checks)]}, **over}
    receipt = {**_CS_GATE, "status": "pass", "mechanical_checks": {"status": "pass"}}
    return {"mechanical_verifications": [receipt], "change_gates": [snap]}


_CS_HELD_FAIL = ("attention", "Blocked", "bad", True, False, False)
_CS_HELD_WAIT = ("gate_wait", "Waiting on CI", "warn", True, False, False)
_CS_COVERED = ("countersigned", "Countersigned", "muted", True, False, False)
COUNTERSIGN_PARITY.update({
    "live_ci_running": (_cs_cards(), _cs_live("pass", "running"), [_countersign()], _CS_HELD_WAIT, "active"),
    "live_ci_queued": (_cs_cards(), _cs_live("queued"), [_countersign()], _CS_HELD_WAIT, "active"),
    "live_ci_failed": (_cs_cards(), _cs_live("pass", "fail"), [_countersign()], _CS_HELD_FAIL, "attention"),
    "live_ci_optional_fail_passes": (_cs_cards(), _cs_live(ci={"checks": [
        {"name": "lint", "status": "fail", "optional": True}, {"name": "test", "status": "pass"}]}),
        [_countersign()], _CS_COVERED, "active"),
    "live_ci_passed": (_cs_cards(), _cs_live("pass", "skipped"), [_countersign()], _CS_COVERED, "active"),
    "live_no_required_checks": (_cs_cards(), _cs_live(has_required_checks=False), [_countersign()], _CS_COVERED,
                                "active"),
    "live_checks_unreported": (_cs_cards(), _cs_live(), [_countersign()], _CS_HELD_WAIT, "active"),
    "live_ci_truncated": (_cs_cards(), _cs_live("pass", ci={"checks": [{"name": "t", "status": "pass"}],
                                                            "checks_truncated": True}),
                          [_countersign()], _CS_HELD_WAIT, "active"),
    "live_rollup_pending": (_cs_cards(), _cs_live("pass", ci={"checks": [{"name": "t", "status": "pass"}],
                                                              "head_rollup_state": "PENDING"}),
                            [_countersign()], _CS_HELD_WAIT, "active"),
    "live_forge_unreachable": (_cs_cards(), _cs_live(ok=False, head_sha=None, ci=None), [_countersign()],
                               ("attention", "CI unavailable", "warn", True, False, False), "attention"),
    "live_outdated_head": (_cs_cards(), _cs_live("pass", head_sha=CS_OTHER), [_countersign()], _CS_HELD_WAIT,
                           "active"),
    "live_pre_build_snapshot": (_cs_cards(b1={"started_at": 4_102_444_801}), _cs_live("pass"), [_countersign()],
                                _CS_HELD_WAIT, "active"),
    "live_error_names_other_head": (_cs_cards(), _cs_live(ok=False, head_sha=CS_OTHER), [_countersign()],
                                    _CS_COVERED, "active"),
    "live_newest_snapshot_wins": (_cs_cards(), {"change_gates": [
        *_cs_live("fail", checked_at="2098-01-01T00:00:00Z")["change_gates"], *_cs_live("pass")["change_gates"]]},
        [_countersign()], _CS_COVERED, "active"),
    "live_other_change_ignored": (_cs_cards(), _cs_live("fail", change_id=8), [_countersign()], _CS_COVERED,
                                  "active"),
    "live_other_repo_ignored": (_cs_cards(), _cs_live("fail", repo_slug="acme/web"), [_countersign()], _CS_COVERED,
                                "active"),
    "live_local_forge_ignored": (_cs_cards(), _cs_live("fail", forge="local"), [_countersign()], _CS_COVERED,
                                 "active"),
    "live_closed_change_ignored": (_cs_cards(), _cs_live("fail", state="closed"), [_countersign()], _CS_COVERED,
                                   "active"),
    "live_bad_checked_at_ignored": (_cs_cards(), _cs_live("fail", checked_at="yesterday"), [_countersign()],
                                    _CS_COVERED, "active"),
    "live_fail_after_merge_ignored": (_cs_cards(), {**_cs_live("fail"), "merged_prs": [{"number": 7, "repo": "acme/api"}]}, [_countersign()],
                                      ("merged", "Countersigned", "muted", True, True, True), "completed"),
    "live_ci_fail_holds_uncovered_rejection": (_cs_cards(), _cs_live("fail"), [],
                                               ("attention", "Rejected", "bad", False, False, False), "attention"),
    "live_ci_fail_holds_passed_unit": (_cs_cards(v1={"verdict": "pass"}), _cs_live("fail"), [],
                                       ("attention", "Blocked", "bad", False, False, False), "attention"),
    "live_ci_pass_keeps_passed_unit": (_cs_cards(v1={"verdict": "pass"}), _cs_live("pass"), [],
                                       ("done", "Passed", "ok", False, False, True), "completed"),
})


class TestCountersignedUnitState(unittest.TestCase):
    def test_python_typescript_parity_cases(self):
        from factonio.metrics.workstream_summary import summarize_workstream

        for name, (cards, meta, rows, unit, state) in COUNTERSIGN_PARITY.items():
            with self.subTest(name):
                ws = summarize_workstream("acme-api-cs", cards, meta, rows, repos=["acme/api"])
                self.assertEqual(len(ws["units"]), 1)
                u = ws["units"][0]
                self.assertEqual(tuple(u[k] for k in ("state", "badge", "tone", "countersigned", "merged",
                                                      "is_complete")), unit)
                self.assertEqual(ws["state"], state)
                settled = unit[0] in ("countersigned", "merged", "running", "gate_wait", "done")
                self.assertEqual(ws["unresolved_attention"] == 0, settled)

    def test_covered_panel_never_leads_the_attention_subtitle(self):
        from factonio.metrics.workstream_summary import summarize_workstream

        cards, meta, rows, _, _ = COUNTERSIGN_PARITY["covered_panel_mechanical_fail"]
        ws = summarize_workstream("acme-api-cs", cards, meta, rows, repos=["acme/api"])
        self.assertEqual(ws["attention_subtitle"], {"text": "AI checks held", "tone": "bad"})
        open_panel = summarize_workstream("acme-api-cs", cards, meta, [], repos=["acme/api"])
        self.assertEqual(open_panel["attention_subtitle"], {"text": "Vendors split on the parser", "tone": "bad"})
        no_summary = summarize_workstream("acme-api-cs", cards, {**meta, "panel_summaries": {}}, [], repos=["acme/api"])
        self.assertEqual(no_summary["attention_subtitle"], {"text": "openai reject vs anthropic pass", "tone": "bad"})

    def test_covered_cards_leave_unresolved_attention_and_the_subtitle(self):
        from factonio.metrics.workstream_summary import (
            build_unit, compute_panels, countersigned_card_ids, workstream_unresolved_attention, _Scope,
        )

        cards, rows = _cs_cards(), [_countersign()]
        self.assertEqual(workstream_unresolved_attention(cards), 1)
        self.assertEqual(workstream_unresolved_attention(cards, (), rows), 0)
        covered = countersigned_card_ids(cards, rows, None)
        self.assertEqual(covered, {"v1": rows[0]})
        self.assertEqual(countersigned_card_ids(cards, [{"decision": "land_change"}, "x"], None), {})
        panels = compute_panels(cards, rows)
        unit = build_unit("pr:acme/api#7", cards, _Scope(cards, (), covered), {}, panels)
        self.assertEqual((unit["countersigned"], unit["countersign_id"], unit["panel_hold"]), (True, "d_cs1", None))
        newer = _countersign(id="d_cs2", ts="2026-01-03T00:00:00Z")
        self.assertEqual(countersigned_card_ids(cards, [rows[0], newer], None)["v1"]["id"], "d_cs2")
        two_heads = _cs_cards(v2={"verdict": "reject", "pr": _cs_pr(CS_OTHER)})
        both = _countersign(ev={"verify_card_ids": ["v1", "v2"]})
        self.assertEqual(countersigned_card_ids(two_heads, [both], None), {}, "covered cards disagree on the head")

    def test_local_branch_countersign_and_cards_counts(self):
        from factonio.metrics.cards import _unresolved_attention_count

        target = {"repo": "acme/api", "branch": "feat/x", "head_sha": CS_HEAD}
        cards = [_wire("b1", "build", at=1, local_target=target),
                 _wire("v1", "verify-code", at=2, local_target=target, verdict="reject")]
        row = _countersign(ev={"change_id": "feat/x"})
        ws = summarize_workstream_units(cards, [row])
        self.assertEqual((ws["state"], ws["units"][0]["state"]), ("active", "countersigned"))
        self.assertEqual(summarize_workstream_units(cards, [_countersign()])["units"][0]["badge"], "Rejected")
        no_repo = [c | {"local_target": {k: v for k, v in target.items() if k != "repo"}} for c in cards]
        self.assertEqual(summarize_workstream_units(no_repo, [row])["units"][0]["badge"], "Rejected")
        self.assertEqual(_unresolved_attention_count(cards), 1)
        self.assertEqual(_unresolved_attention_count(cards, governing_by_workstream={"ws": [row]}), 0)
        self.assertEqual(_unresolved_attention_count(cards, governing_by_workstream={"ws": None}), 1)

    def test_paginated_cards_decide_countersign_coverage_over_the_complete_workstream(self):
        from factonio import trail
        from factonio.metrics.cards import thread_cards

        for behavior, expected in ((("ready", None), 1), (("done", "pass"), 0)):
            with self.subTest(behavior=behavior), isolated_hermes_home() as home:
                db = home / "kanban.db"
                with contextlib.closing(_init_kanban_db(db)) as conn:
                    # Newest first: the rejected Code Check `v1` alone fills a `limit=1` page.
                    for cid, phase, at, (status, verdict) in (("b1", "build", 1, ("done", None)),
                                                              ("v2", "verify-behavior", 2, behavior),
                                                              ("v1", "verify-code", 3, ("done", "reject"))):
                        _insert_card(conn, task_id=cid, title=f"[{phase}] acme/api#7", workstream="ws",
                                     session_id="s", skill=f"factonio:{phase}", created_at=at, status=status,
                                     body=f"- Repository: `acme/api`\n- Expected HEAD SHA: `{CS_HEAD}`\n"
                                          "- Pull Request: `acme/api#7`",
                                     run_meta={"phase": phase, "verdict": verdict, "repo": "acme/api", "pr_number": 7,
                                               "head_sha": CS_HEAD,
                                               "published_pr": "https://github.com/acme/api/pull/7"})
                    conn.commit()
                trail.log_decision("countersign_rejection", workstream="ws", repo_slug="acme-api", actor="cli",
                                   phase="merge", why="Owner accepted the rejection", result="countersigned",
                                   evidence={"repo": "acme/api", "change_id": 7, "head_sha": CS_HEAD,
                                             "verify_card_ids": ["v1"], "panel_id": None})
                for limit in (None, 1):
                    out = thread_cards(db, workstream="ws", limit=limit)
                    self.assertEqual(out["cards"][0]["id"], "v1")
                    self.assertEqual(len(out["cards"]), 3 if limit is None else 1)
                    self.assertEqual(out["counts"]["unresolved_attention"], expected, f"limit={limit}")
        from factonio.metrics.cards import _complete_live_cards

        self.assertEqual(_complete_live_cards(None, [{"id": "v1", "workstream": "ws"}], {"ws": None}, "factonio"),
                         {"ws": []}, "an unreadable snapshot never lends a page countersign coverage")


def summarize_workstream_units(cards: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    from factonio.metrics.workstream_summary import summarize_workstream

    return summarize_workstream("acme-api-cs", cards, {}, rows, repos=["acme/api"])


def _seed_session(db_path: Path) -> None:
    now = time.time() - 1_000.0
    with contextlib.closing(_init_kanban_db(db_path)) as conn:
        _insert_card(conn, task_id="t_a1", title="[build] A", workstream="acme-api-alpha", session_id="sess_1",
                     skill="factonio:build", created_at=now, status="blocked", body="- Unit: `a`\n")
        conn.execute("UPDATE tasks SET block_kind = 'needs_input', result = 'Pick a DB' WHERE id = 't_a1'")
        _insert_card(conn, task_id="t_b1", title="[build] B", workstream="acme-api-beta", session_id="sess_1",
                     skill="factonio:build", created_at=now + 5, status="running")
        _insert_card(conn, task_id="t_loose", title="[build] loose", workstream="", session_id="sess_1",
                     skill="factonio:build", created_at=now + 6)
        _insert_card(conn, task_id="t_arch", title="[build] archived", workstream="acme-api-gone", session_id="sess_1",
                     skill="factonio:build", created_at=now + 7, status="archived")
        _insert_card(conn, task_id="t_other", title="[build] other", workstream="acme-api-other", session_id="sess_2",
                     skill="factonio:build", created_at=now + 8)
        conn.execute("UPDATE tasks SET assignee = 'someone' WHERE id = 't_other'")
        _insert_card(conn, task_id="t_sub", title="[build] sub", workstream="acme-api-sub", session_id="",
                     skill="factonio:build", created_at=now + 9)
        conn.execute("INSERT INTO kanban_notify_subs (task_id, platform, chat_id) VALUES ('t_sub', 'local', 'sess_1')")
        conn.commit()


class TestWorkstreamsApi(unittest.TestCase):
    EMPTY = {"workstreams": [], "counts": {"all": 0, "active": 0, "attention": 0, "done": 0,
                                           "unresolved_attention": 0, "total_cards": 0}}

    def test_session_summary_scope_order_and_single_open(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            _seed_session(home / "kanban.db")
            client = _api_client()
            with mock.patch.object(metrics, "_open_ro", wraps=metrics.open_kanban_ro) as opener:
                body = client.get("/api/plugins/factonio/workstreams?session_id=%20sess_1%20").json()
                self.assertEqual(opener.call_count, 1)
                for path in ("/cards?session_id=sess_1", "/cards?workstream=acme-api-beta&session_id=sess_1",
                             "/cards?workstream=acme-api-beta", "/cards"):
                    opener.reset_mock()
                    self.assertEqual(client.get(f"/api/plugins/factonio{path}").status_code, 200)
                    self.assertEqual(opener.call_count, 1, path)
            self.assertEqual(body["session_id"], "sess_1")
            self.assertEqual([w["workstream"] for w in body["workstreams"]],
                             ["acme-api-sub", "", "acme-api-beta", "acme-api-alpha"])
            self.assertEqual([type(w["created_at"]) for w in body["workstreams"]], [float] * 4)
            self.assertEqual(sorted(body["workstreams"], key=lambda w: -w["created_at"]), body["workstreams"])
            alpha = body["workstreams"][-1]
            self.assertEqual((alpha["state"], alpha["human_badge"], alpha["human_turn"], alpha["attention_subtitle"]),
                             ("attention", "Needs reply", True, {"text": "Pick a DB", "tone": "warn"}))
            self.assertEqual([(w["human_badge"], w["human_turn"]) for w in body["workstreams"][:-1]],
                             [(None, False)] * 3)
            self.assertEqual(body["counts"], {"all": 4, "active": 4, "attention": 1, "done": 0,
                                              "unresolved_attention": 1, "total_cards": 4})
            self.assertNotIn("mechanical_verifications", json.dumps(body))
            loose = client.get("/api/plugins/factonio/cards?ungrouped=true&session_id=sess_1").json()
            self.assertEqual([c["id"] for c in loose["cards"]], ["t_loose"])
            for path in ("/cards?ungrouped=true", "/cards?ungrouped=true&workstream=acme-api-beta&session_id=sess_1"):
                self.assertEqual(client.get(f"/api/plugins/factonio{path}").json()["cards"], [], path)
            limited = client.get("/api/plugins/factonio/cards?session_id=sess_1&limit=1").json()
            self.assertEqual(len(limited["cards"]), 1)
            self.assertEqual(set(limited["workstreams"]), {"acme-api-alpha", "acme-api-beta", "acme-api-sub"})
            self.assertEqual(client.get("/api/plugins/factonio/cards?limit=2001").status_code, 422)

    def test_completed_workstream_durations_fail_closed_on_an_unreadable_trail(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            now = time.time() - 1_000.0
            with contextlib.closing(_init_kanban_db(home / "kanban.db")) as conn:
                _insert_card(conn, task_id="t_inv", title="[investigate] why", workstream="acme-api-inv",
                             session_id="sess_d", skill="factonio:investigate", created_at=now, run_meta={})
                _insert_card(conn, task_id="t_run", title="[build] B", workstream="acme-api-live", session_id="sess_d",
                             skill="factonio:build", created_at=now, status="running")
                conn.commit()
            client = _api_client()

            def rows() -> dict[str, tuple[Any, ...]]:
                resp = client.get("/api/plugins/factonio/workstreams?session_id=sess_d")
                self.assertEqual(resp.status_code, 200, resp.text)
                return {w["workstream"]: (w["state"], w["completion_wall_seconds"], w["completion_active_seconds"])
                        for w in resp.json()["workstreams"]}

            self.assertEqual(rows(), {"acme-api-inv": ("completed", 5, 4), "acme-api-live": ("active", None, None)})
            _record_merged_pr("acme-api-inv", 9)
            state, wall, active = rows()["acme-api-inv"]
            self.assertEqual((state, type(wall), active), ("completed", int, 4))
            self.assertGreaterEqual(wall, 999, "a later merged landing extends the wall time")
            trail.trail_db_path().unlink()
            trail.trail_db_path().write_bytes(b"not a database" * 100)
            self.assertEqual(rows()["acme-api-inv"], ("completed", None, 4))

    def _seed_repo_board(self, home: Path, cards: dict[str, tuple[str, Any]], registry: Any) -> Path:
        """``{workstream: (card body, run metadata)}`` running define cards in ``sess_r`` plus a ``repos.json``."""
        data = home / "plugin-data" / "factonio"
        data.mkdir(parents=True)
        (data / "repos.json").write_text(registry if isinstance(registry, str) else json.dumps(registry), "utf-8")
        now = time.time() - 1_000.0
        with contextlib.closing(_init_kanban_db(home / "kanban.db")) as conn:
            for i, (ws, (body, run_meta)) in enumerate(cards.items()):
                _insert_card(conn, task_id=f"t_{i}", title="[define] D", workstream=ws, session_id="sess_r",
                             skill="factonio:define", created_at=now + i, status="running", body=body,
                             run_meta=run_meta)
            conn.commit()
        return data

    def test_pre_pr_repo_resolves_in_chain_order_and_fails_closed(self):
        from factonio import metrics, trail

        local = {"publish_policy": "ask", "repo": "acme/local", "branch": "feat/x", "base_branch": "main",
                 "head_sha": "a" * 40}
        stamp = "- Repository: `{}` (`/src`)\n".format
        cards = {  # workstream: (body, run metadata), trail slug, expected repo
            "ws-stamp": ((stamp("acme/web"), None), "acme-api", "acme/web"),        # card stamp beats trail
            "ws-local": ((stamp("acme/web"), local), None, "acme/local"),           # local target beats stamp
            "ws-trail": (("- Repository: `not a repo`\n", None), "acme-api", "acme/api"),  # registered slug
            "ws-raw": (("", None), "Acme/Raw", "Acme/Raw"),                          # public unregistered path
            "acme-api-feature": (("", None), None, "acme/api"),                     # registered prefix
            "ws-none": (("", None), "unregistered-slug", None),
            "ws-taint": ((stamp("acme/holdout-x"), None), "acme-api", None),        # no fallthrough past taint
            "ws-taint-slug": (("", None), "taint", None),                           # registered tainted repo
            "taint-feature": (("", None), None, None),                              # tainted registered prefix
        }
        with isolated_hermes_home(fresh=True) as home:
            data = self._seed_repo_board(home, {ws: c[0] for ws, c in cards.items()},
                                         {"acme-api": {"repo": "acme/api", "max_retries": 2},
                                          "taint": {"repo": "acme/holdout-x"}})
            init_trail_store()  # only Workstream start creates trail.db
            for ws, (_card, slug, _want) in cards.items():
                if slug:
                    trail.log_decision("start_workstream", workstream=ws, repo_slug=slug)
            stores = [home / "kanban.db", data / "repos.json", trail.trail_db_path()]
            before = [p.read_bytes() for p in stores]
            expected = {ws: want for ws, (_c, _s, want) in cards.items()}
            client = _api_client()
            with mock.patch.object(metrics, "_open_ro", wraps=metrics.open_kanban_ro) as opener:
                summary = client.get("/api/plugins/factonio/workstreams?session_id=sess_r").json()
                self.assertEqual(opener.call_count, 1)
            self.assertEqual({w["workstream"]: w["repo"] for w in summary["workstreams"]}, expected)
            for limit in (1, 100):
                page = client.get(f"/api/plugins/factonio/cards?session_id=sess_r&limit={limit}").json()
                self.assertEqual({ws: e["repo"] for ws, e in page["workstreams"].items()}, expected, limit)
            for ws, want in expected.items():
                scoped = client.get(f"/api/plugins/factonio/cards?workstream={ws}&session_id=sess_r").json()
                self.assertEqual(scoped["workstreams"][ws]["repo"], want, ws)
                self.assertTrue(all(c["pr"] is None for c in scoped["cards"]), ws)
            # The retry budget walks the same chain but only stops at a *registered* repo (the trail slug here).
            self.assertEqual((page["workstreams"]["ws-stamp"]["max_retries"],
                              page["workstreams"]["ws-trail"]["max_retries"]), (2, 2))
            self.assertNotIn("holdout", json.dumps(summary).lower())
            self.assertEqual([p.read_bytes() for p in stores], before)

    def test_pre_pr_repo_fails_closed_when_the_newest_trail_slug_is_tainted(self):
        from factonio import trail

        slugs = {  # workstream: start_workstream slugs oldest-first, expected repo
            "ws-newer-taint": (("acme-api", "acme/holdout-x"), None),  # no older public row stands in
            "acme-api-taint": (("acme/holdout-x",), None),             # nor a valid registered prefix
            "ws-older-taint": (("acme/holdout-x", "acme-api"), "acme/api"),
        }
        with isolated_hermes_home(fresh=True) as home:
            self._seed_repo_board(home, dict.fromkeys(slugs, ("", None)), {"acme-api": {"repo": "acme/api",
                                                                                         "max_retries": 2}})
            init_trail_store()  # only Workstream start creates trail.db
            for ws, (logged, _want) in slugs.items():
                for slug in logged:
                    trail.log_decision("start_workstream", workstream=ws, repo_slug=slug)
            client = _api_client()
            expected = {ws: want for ws, (_logged, want) in slugs.items()}
            summary = client.get("/api/plugins/factonio/workstreams?session_id=sess_r").json()
            self.assertEqual({w["workstream"]: w["repo"] for w in summary["workstreams"]}, expected)
            page = client.get("/api/plugins/factonio/cards?session_id=sess_r").json()
            self.assertEqual({ws: e["repo"] for ws, e in page["workstreams"].items()}, expected)
            # The retry budget keeps reading the newest *public* trail slug (and the registered prefix).
            self.assertEqual({ws: e["max_retries"] for ws, e in page["workstreams"].items()}, dict.fromkeys(slugs, 2))
            self.assertNotIn("holdout", (json.dumps(summary) + json.dumps(page)).lower())

    def test_pre_pr_repo_fails_closed_on_each_unreadable_store(self):
        registry = json.dumps({"acme-api": {"repo": "acme/api"}})
        with isolated_hermes_home(fresh=True) as home:
            data = self._seed_repo_board(home, {"ws-stamp": ("- Repository: `acme/web`\n", None),
                                                "acme-api-feature": ("", None)}, registry)
            client = _api_client()
            healthy = {"ws-stamp": "acme/web", "acme-api-feature": "acme/api"}
            failed = dict.fromkeys(healthy)

            def repos() -> tuple[dict[str, Any], dict[str, Any]]:
                summary = client.get("/api/plugins/factonio/workstreams?session_id=sess_r")
                page = client.get("/api/plugins/factonio/cards?session_id=sess_r")
                self.assertEqual((summary.status_code, page.status_code), (200, 200), summary.text + page.text)
                return ({w["workstream"]: w["repo"] for w in summary.json()["workstreams"]},
                        {ws: e["repo"] for ws, e in page.json()["workstreams"].items()})

            self.assertEqual(repos(), (healthy, healthy))  # absent trail.db is healthy, not unreadable
            self.assertFalse((data / "trail.db").exists(), "a missing trail.db is never created")
            (data / "repos.json").write_text("{not json", "utf-8")
            self.assertEqual(repos(), (failed, failed), "corrupt repos.json")
            (data / "repos.json").write_text(registry, "utf-8")
            (data / "trail.db").write_bytes(b"not sqlite" * 50)
            self.assertEqual(repos(), (failed, failed), "corrupt trail.db")
            (data / "trail.db").unlink()
            with mock.patch("factonio.metrics.cards.query_workstreams_cards", return_value=("unreadable", {}, {})):
                self.assertEqual(repos(), (failed, failed), "unreadable kanban snapshot")
            self.assertEqual(repos(), (healthy, healthy))
            before = sorted((p.name, p.read_bytes()) for p in data.iterdir())
            (home / "kanban.db").chmod(0o000)
            try:
                self.assertEqual(repos(), ({}, {}))
                for ws in healthy:  # a valid registry prefix never stands in for an unreadable kanban.db
                    resp = client.get(f"/api/plugins/factonio/cards?workstream={ws}")
                    self.assertEqual((resp.status_code, resp.json()["workstreams"][ws]["repo"]), (200, None), ws)
            finally:
                (home / "kanban.db").chmod(0o600)
            self.assertEqual(sorted((p.name, p.read_bytes()) for p in data.iterdir()), before)

    def test_ascii_whitespace_workstreams_are_ungrouped_on_both_routes(self):
        with isolated_hermes_home() as home:
            _seed_session(home / "kanban.db")
            with contextlib.closing(sqlite3.connect(home / "kanban.db")) as conn:
                for i, blank in enumerate(("\t", " \r\n", "\x0b\x0c")):
                    _insert_card(conn, task_id=f"t_ws{i}", title="[build] ws", workstream=blank, session_id="sess_1",
                                 skill="factonio:build", created_at=time.time() - 500 + i)
                conn.commit()
            client = _api_client()
            body = client.get("/api/plugins/factonio/workstreams?session_id=sess_1").json()
            loose = [w for w in body["workstreams"] if w["workstream"] == ""]
            self.assertEqual([w["card_count"] for w in loose], [4])
            self.assertEqual(len(body["workstreams"]), 4)
            cards = client.get("/api/plugins/factonio/cards?ungrouped=true&session_id=sess_1").json()["cards"]
            self.assertEqual(sorted(c["id"] for c in cards), ["t_loose", "t_ws0", "t_ws1", "t_ws2"])

    def test_blank_session_and_unreadable_db_fail_closed(self):
        import os
        import shutil

        with isolated_hermes_home() as home:
            client = _api_client()
            db = home / "kanban.db"
            for query in ("", "?session_id=", "?session_id=%20%20"):
                resp = client.get(f"/api/plugins/factonio/workstreams{query}")
                self.assertEqual((resp.status_code, resp.json()), (200, self.EMPTY), query)
            self.assertEqual(client.get("/api/plugins/factonio/workstreams?session_id=sess_1").json()["workstreams"], [])
            self.assertFalse(db.exists(), "a missing kanban.db is never created")
            retired = client.get("/api/plugins/factonio/workstreams?session_id=sess_1&tenant=acme-api-beta")
            self.assertEqual(retired.status_code, 422)
            self.assertIn("pass 'workstream'", retired.text)
            _seed_session(db)
            db.chmod(0o000)
            try:
                resp = client.get("/api/plugins/factonio/workstreams?session_id=sess_1")
                self.assertEqual((resp.status_code, resp.json()), (200, {**self.EMPTY, "session_id": "sess_1"}))
                for path in ("/cards?session_id=sess_1", "/cards?workstream=acme-api-beta"):
                    resp = client.get(f"/api/plugins/factonio{path}")
                    self.assertEqual((resp.status_code, resp.json().get("cards")), (200, []), path)
            finally:
                db.chmod(0o600)
            shutil.copy(db, home / "good.db")
            db.unlink()
            for shape in ("dir", "dangling", "corrupt"):
                if shape == "dir":
                    db.mkdir()
                elif shape == "dangling":
                    os.symlink(home / "nowhere.db", db)
                else:
                    db.write_bytes(b"not a database" * 100)
                resp = client.get("/api/plugins/factonio/workstreams?session_id=sess_1")
                self.assertEqual((resp.status_code, resp.json()["workstreams"]), (200, []), shape)
                self.assertEqual(client.get("/api/plugins/factonio/cards?session_id=sess_1").status_code, 200)
                db.rmdir() if shape == "dir" else db.unlink()


def _seed_governed(db_path: Path, workstream: str) -> None:
    """One PR unit verified by a two-lane panel `vp_abc`, plus a done shared design card `t_g`."""
    now = time.time() - 1_000.0
    pr = {"repo": "omnim-ai/factonio", "pr_number": 7}
    with contextlib.closing(_init_kanban_db(db_path)) as conn:
        _insert_card(conn, task_id="t_g", title="[design] D", workstream=workstream, session_id="s_gov",
                     skill="factonio:design", created_at=now - 10)
        _insert_card(conn, task_id="t_b", title="[build] U", workstream=workstream, session_id="s_gov",
                     skill="factonio:build", created_at=now, body="- Unit: `u1`\n", run_meta=pr, parents=("t_g",))
        for i, vendor in enumerate(("openai", "anthropic")):
            _insert_card(conn, task_id=f"t_v{i}", title="[verify:code] omnim-ai/factonio#7", workstream=workstream,
                         session_id="s_gov", skill="factonio:verify-code", created_at=now + 2 + i,
                         body=f"- Unit: `u1`\n- Verification panel: `vp_abc` (rigor=`high`, vendor=`{vendor}`, "
                              "model=`m`)\n", run_meta={**pr, "verdict": "pass"}, parents=("t_b",))
        conn.commit()


class TestGoverningTrailRowsSurviveUnrelatedActivity(unittest.TestCase):
    """`GET /workstreams` reads governing panel / design decisions regardless of later unrelated trail rows."""

    T = "acme-api-governed"

    def _summary(self, client: TestClient) -> dict[str, Any]:
        body = client.get("/api/plugins/factonio/workstreams?session_id=s_gov").json()
        self.assertEqual([w["workstream"] for w in body["workstreams"]], [self.T])
        return body["workstreams"][0]

    def _noise(self, count: int = 205) -> None:
        from factonio import trail

        for _ in range(count):
            trail.log_decision("change_gate", workstream=self.T, phase="verify", actor="orchestrator", why="poll",
                               evidence={"repo": "omnim-ai/factonio", "pr_number": 7}, result="pending")

    def test_panel_consensus_pass_survives_205_unrelated_rows_until_superseded(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            _seed_governed(home / "kanban.db", self.T)
            consensus = trail.log_decision("verify_panel_consensus", workstream=self.T, phase="verify",
                                           actor="orchestrator", why="ok", result="pass",
                                           evidence={"panel_id": "vp_abc", "lanes": ["t_v0", "t_v1"]})
            client = _api_client()
            expected = ("completed", [("Passed", True)])
            ws = self._summary(client)
            self.assertEqual((ws["state"], [(u["badge"], u["is_complete"]) for u in ws["units"]]), expected)
            self._noise()
            ws = self._summary(client)
            self.assertEqual((ws["state"], [(u["badge"], u["is_complete"]) for u in ws["units"]]), expected)
            trail.log_decision("note", workstream=self.T, phase="verify", actor="human", why="reopen",
                               supersedes_id=consensus["id"])
            ws = self._summary(client)
            self.assertEqual((ws["state"], [(u["badge"], u["is_complete"]) for u in ws["units"]]),
                             ("active", [("Pending", False)]))

    def test_design_approval_survives_205_unrelated_rows_until_superseded(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            _seed_governed(home / "kanban.db", self.T)
            with contextlib.closing(sqlite3.connect(str(home / "kanban.db"))) as conn:
                conn.execute("DELETE FROM tasks WHERE id != 't_g'")
                conn.commit()
            client = _api_client()
            self.assertEqual(self._summary(client)["framing"]["design"], "awaiting")
            approval = trail.log_decision("design_approved", workstream=self.T, phase="design", card_id="t_g",
                                          actor="human", why="ship it")
            self._noise()
            ws = self._summary(client)
            self.assertEqual((ws["framing"]["design"], ws["human_badge"], ws["human_turn"]), ("done", None, False))
            trail.log_decision("note", workstream=self.T, phase="design", actor="human", why="redo",
                               supersedes_id=approval["id"])
            ws = self._summary(client)
            self.assertEqual((ws["framing"]["design"], ws["human_badge"], ws["human_turn"]),
                             ("awaiting", "Approve design", True))

    def test_governing_reader_is_read_only_and_fails_closed(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            db = home / "trail.db"
            self.assertEqual(trail.governing_decisions_from_trail([self.T, "", 3], db_path=db), {self.T: []})
            self.assertFalse(db.exists(), "a missing trail.db is never created")
            init_trail_store(db)  # only Workstream start creates trail.db
            trail.log_decision("Design_Approved", workstream=self.T, phase="design", card_id="t_g", db_path=db)
            trail.log_decision("spawn_verify", workstream="other", phase="verify", db_path=db)
            rows = trail.governing_decisions_from_trail([self.T, "other"], db_path=db)
            self.assertEqual({t: [r["decision"] for r in v or ()] for t, v in rows.items()},
                             {self.T: ["Design_Approved"], "other": ["spawn_verify"]})
            trail.log_decision("verify_panel_consensus", workstream="other", phase="verify", db_path=db)
            # Chunked: more workstreams than SQLite's bound-variable limit, newest first within each workstream.
            with contextlib.closing(sqlite3.connect(":memory:")) as probe:
                many = [f"t{i:06d}" for i in range(probe.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) + 1)]
            rows = trail.governing_decisions_from_trail([*many, self.T, "other"], db_path=db)
            self.assertEqual(len(rows), len(many) + 2)
            self.assertEqual([r["decision"] for r in rows["other"] or ()], ["verify_panel_consensus", "spawn_verify"])
            self.assertEqual([r["decision"] for r in rows[self.T] or ()], ["Design_Approved"])
            db.unlink()
            for shape in ("dir", "corrupt"):
                db.mkdir() if shape == "dir" else db.write_bytes(b"not a database" * 100)
                self.assertEqual(trail.governing_decisions_from_trail([self.T], db_path=db), {self.T: None}, shape)
                db.rmdir() if shape == "dir" else db.unlink()


# --- Lightweight unclipped `GET /status` and additive `workstreams[tenant].governing_trail` -------------------

def _seed_status_board(db_path: Path) -> None:
    """260 live cards (+1 archived): a clean bulk tenant, an attention tenant whose blocked PR #7 unit is merged,
    an unmerged rejected Code Check, an inconclusive untenanted card and a held untenanted card."""
    now = time.time() - 50_000.0
    with contextlib.closing(_init_kanban_db(db_path)) as conn:
        for i in range(250):
            _insert_card(conn, task_id=f"t_bulk{i:03d}", title=f"[build] bulk {i}", workstream="ws-bulk", session_id="s",
                         skill="factonio:build", created_at=now + 1_000 + i, status="running" if i % 5 else "done")
        pr7 = {"published_pr": "https://github.com/omnim-ai/factonio/pull/7"}
        _insert_card(conn, task_id="t_m_build", title="[build] merged", workstream="ws-att", session_id="s",
                     skill="factonio:build", created_at=now, body="- Unit: `u1`\n", run_meta=pr7)
        _insert_card(conn, task_id="t_m_block", title="[verify:code] merged", workstream="ws-att", session_id="s",
                     skill="factonio:verify-code", created_at=now + 1, status="blocked", body="- Unit: `u1`\n",
                     run_meta={**pr7, "verdict": "reject"}, parents=("t_m_build",))
        _insert_card(conn, task_id="t_rej", title="[verify:code] open", workstream="ws-att", session_id="s",
                     skill="factonio:verify-code", created_at=now + 2, body="- Unit: `u2`\n",
                     run_meta={"verdict": "reject"})
        _insert_card(conn, task_id="t_inc", title="[verify:behavior] loose", workstream="", session_id="s",
                     skill="factonio:verify-behavior", created_at=now + 3, run_meta={})
        conn.execute("UPDATE task_runs SET outcome = 'inconclusive' WHERE task_id = 't_inc'")
        _insert_card(conn, task_id="t_triage", title="[define] loose", workstream="", session_id="s",
                     skill="factonio:define", created_at=now + 4, status="triage")
        _insert_card(conn, task_id="t_arch", title="[verify:code] gone", workstream="ws-att", session_id="s",
                     skill="factonio:verify-code", created_at=now + 5, status="archived", run_meta={"verdict": "reject"})
        conn.commit()


class TestLightweightStatusCounts(unittest.TestCase):
    def test_status_counts_are_unclipped_and_match_the_full_card_projection(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            _seed_status_board(home / "kanban.db")
            client = _api_client()
            self.assertEqual(client.get("/api/plugins/factonio/status").json()["counts"]["unresolved_attention"], 4)
            _record_merged_pr("ws-att", 7)
            counts = client.get("/api/plugins/factonio/status").json()["counts"]
            full = metrics.thread_cards(home / "kanban.db", limit=10_000)["counts"]
            self.assertEqual(counts, full)
            self.assertEqual(
                {k: counts[k] for k in ("total", "running", "done", "blocked", "triage", "rejected", "inconclusive")},
                {"total": 255, "running": 200, "done": 53, "blocked": 1, "triage": 1, "rejected": 2, "inconclusive": 1},
            )
            self.assertEqual((counts["attention"], counts["unresolved_attention"]), (5, 3))  # merged PR #7 settled
            self.assertLess(metrics.thread_cards(home / "kanban.db", limit=200)["counts"]["total"], counts["total"])

    def test_status_counts_decode_each_run_metadata_once(self):
        from factonio import metrics
        from factonio.metrics import card_memo
        from factonio.verification import panel

        with isolated_hermes_home() as home:
            _seed_status_board(home / "kanban.db")
            decoded: list[str] = []
            real = card_memo.parse_json_dict

            def parse(raw: Any) -> Any:
                if isinstance(raw, str):
                    decoded.append(raw)
                return real(raw)

            with mock.patch.object(card_memo, "parse_json_dict", side_effect=parse), \
                    mock.patch.object(panel, "parse_json_dict", side_effect=parse):
                counts = metrics.status_counts(home / "kanban.db", repos={})
            with contextlib.closing(sqlite3.connect(home / "kanban.db")) as conn:
                runs = conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]
            self.assertEqual(counts["rejected"], 2)
            self.assertIn('{"verdict": "reject"}', decoded)
            self.assertLessEqual(len(decoded), runs)  # the tally's verdict decodes are shared, never repeated

    def test_clean_board_reads_kanban_once_and_never_touches_trail_summaries_or_arena(self):
        from factonio import metrics, trail

        with isolated_hermes_home() as home:
            with contextlib.closing(_init_kanban_db(home / "kanban.db")) as conn:
                for i in range(3):
                    _insert_card(conn, task_id=f"t_{i}", title="[build] x", workstream="ws", session_id="s",
                                 skill="factonio:build", created_at=time.time(), run_meta={"verdict": "pass"})
                conn.commit()
            trail.log_decision("note", workstream="ws")
            seams = ("merged_prs_from_trail", "governing_decisions_from_trail", "list_arena_summaries",
                     "read_live_check_progress", "read_summary_details", "list_repos")
            with contextlib.ExitStack() as stack:
                mocks = [stack.enter_context(mock.patch.object(metrics, name)) for name in seams]
                trail_open = stack.enter_context(mock.patch("factonio.trail._open_trail_ro"))
                kanban_open = stack.enter_context(mock.patch.object(metrics, "_open_ro", wraps=metrics._open_ro))
                counts = metrics.status_counts(home / "kanban.db", repos={})
            self.assertEqual((counts["total"], counts["attention"], counts["unresolved_attention"]), (3, 0, 0))
            self.assertEqual([m.call_count for m in (*mocks, trail_open)], [0] * (len(seams) + 1))
            self.assertEqual(kanban_open.call_count, 1)

    def test_status_counts_fail_closed_on_missing_or_unusable_kanban_db(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            zero = metrics.status_counts(db)
            self.assertEqual(set(zero.values()), {0})
            self.assertFalse(db.exists(), "a missing kanban.db is never created")
            for shape in ("dir", "corrupt", "no tasks table"):
                if shape == "dir":
                    db.mkdir()
                elif shape == "corrupt":
                    db.write_bytes(b"not a database" * 100)
                else:
                    sqlite3.connect(str(db)).close()
                self.assertEqual(metrics.status_counts(db), zero, shape)
                resp = _api_client().get("/api/plugins/factonio/status")
                self.assertEqual((resp.status_code, resp.json()["counts"]), (200, zero), shape)
                db.rmdir() if shape == "dir" else db.unlink()


_PUBLIC_GOVERNING_KEYS = ("id", "ts", "workstream", "repo_slug", "phase", "card_id", "decision", "result",
                          "is_superseded", "evidence")


class TestEmbeddedGoverningTrail(unittest.TestCase):
    T = "acme-api-governed"

    def test_cards_embed_scrubbed_unwindowed_governing_trail_and_workstreams_never_do(self):
        from factonio import metrics, trail

        with isolated_hermes_home() as home:
            _seed_governed(home / "kanban.db", self.T)
            consensus = trail.log_decision("verify_panel_consensus", workstream=self.T, phase="verify", result="pass",
                                           why="holdout/s1.md agreed", evidence={"panel_id": "vp_abc"})
            design = trail.log_decision("design_approved", workstream=self.T, phase="design", card_id="t_g", actor="human")
            _record_merged_pr(self.T, 7)
            trail.log_decision("land_change", workstream=self.T, phase="merge", result="refused", evidence={"change_id": 7})
            for _ in range(205):
                trail.log_decision("change_gate", workstream=self.T, phase="verify", result="pending")
            client = _api_client()
            body = client.get(f"/api/plugins/factonio/cards?workstream={self.T}")
            self.assertEqual(body.status_code, 200, body.text)
            rows = body.json()["workstreams"][self.T]["governing_trail"]
            self.assertEqual([(r["decision"], r["result"]) for r in rows][:1], [("land_change", "merged")])
            self.assertEqual({r["decision"] for r in rows}, {"land_change", "design_approved", "verify_panel_consensus"})
            self.assertIn(consensus["id"], [r["id"] for r in rows])
            self.assertIn(design["id"], [r["id"] for r in rows])
            self.assertNotIn("holdout", body.text.lower())
            with mock.patch.object(metrics, "governing_decisions_from_trail",
                                   wraps=metrics.governing_decisions_from_trail) as gov:
                summary = client.get("/api/plugins/factonio/workstreams?session_id=s_gov")
            self.assertEqual(gov.call_count, 1)
            self.assertNotIn("governing_trail", summary.text)
            self.assertEqual(summary.json()["workstreams"][0]["state"], "completed")
            trail.trail_db_path().unlink()
            trail.trail_db_path().write_bytes(b"not a database" * 100)
            body = client.get(f"/api/plugins/factonio/cards?workstream={self.T}")
            self.assertEqual((body.status_code, body.json()["workstreams"][self.T]["governing_trail"]), (200, None))

    def test_governing_trail_is_an_allowlisted_projection_that_never_leaks_host_paths(self):
        from factonio import trail

        paths = {"repo_path": "/srv/private/repositories/acme", "spec_path": "/srv/private/runs/ws/spec.md",
                 "design_dir": "/srv/private/runs/ws/design"}
        with isolated_hermes_home() as home:
            _seed_governed(home / "kanban.db", self.T)
            trail.log_decision("spawn_verify", workstream=self.T, phase="verify", why="spawned /srv/private/runs/ws",
                               evidence={**paths, "panel_id": "vp_abc", "rigor": "high", "worktree_path": "/srv/private/wt",
                                         "panel_lanes": [{"verify_code_task_id": "t_v0", "worktree": "/srv/private/a"},
                                                         {"verify_code_task_id": "t_v1"}]})
            trail.log_decision("verify_panel_consensus", workstream=self.T, phase="verify", result="pass",
                               evidence={**paths, "panel_id": "vp_abc", "disagreement_summary": "/srv/private/x",
                                         "lanes": [{"task_id": "t_v0", "verdict": "pass", "report": "/srv/private/r"},
                                                   {"task_id": "t_v1", "verdict": "pass"}],
                                         "lane_fingerprint": [["t_v0", "pass"], ["t_v1", "pass"]]})
            trail.log_decision("design_approved", workstream=self.T, phase="design", card_id="t_g", actor="human",
                               evidence=paths)
            trail.log_decision("land_change", workstream=self.T, repo_slug="omnim-ai-factonio", phase="merge",
                               result="merged", evidence={**paths, "repo": "omnim-ai/factonio", "change_id": 7,
                                                          "url": "https://github.com/omnim-ai/factonio/pull/7"})
            client = _api_client()
            body = client.get(f"/api/plugins/factonio/cards?workstream={self.T}")
            self.assertEqual(body.status_code, 200, body.text)
            self.assertNotIn("/srv/private", body.text)
            rows = {r["decision"]: r for r in body.json()["workstreams"][self.T]["governing_trail"]}
            self.assertEqual(rows["spawn_verify"]["evidence"], {
                "panel_id": "vp_abc", "panel_lanes": [{"verify_code_task_id": "t_v0"}, {"verify_code_task_id": "t_v1"}]})
            consensus = rows["verify_panel_consensus"]
            self.assertEqual((consensus["result"], consensus["is_superseded"]), ("pass", False))
            self.assertEqual(consensus["evidence"], {"panel_id": "vp_abc",
                                                     "lanes": [{"task_id": "t_v0"}, {"task_id": "t_v1"}]})
            for row in rows.values():
                self.assertEqual(set(row), set(_PUBLIC_GOVERNING_KEYS), row["decision"])
            self.assertEqual((rows["design_approved"]["card_id"], rows["design_approved"]["phase"],
                              rows["design_approved"]["evidence"]), ("t_g", "design", {}))
            self.assertEqual(rows["land_change"]["evidence"], {"repo": "omnim-ai/factonio", "change_id": 7,
                                                            "url": "https://github.com/omnim-ai/factonio/pull/7"})
            self.assertEqual((rows["land_change"]["result"], rows["land_change"]["repo_slug"]), ("merged", "omnim-ai-factonio"))
            self.assertFalse({"why", "actor", "evidence_json"} & {k for r in rows.values() for k in r})
            summary = client.get("/api/plugins/factonio/workstreams?session_id=s_gov")
            self.assertEqual(summary.json()["workstreams"][0]["state"], "completed")
            self.assertNotIn("/srv/private", summary.text)

    def _governing(self, *decisions: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, list[dict[str, Any]]]]:
        """Log ``decisions`` (a ``supersedes_id`` of ``"<prev>"`` links to the previous row), then project `/cards`."""
        from factonio import trail

        with isolated_hermes_home() as home:
            _seed_governed(home / "kanban.db", self.T)
            prev: dict[str, Any] = {}
            for decision, kwargs in decisions:
                if kwargs.get("supersedes_id") == "<prev>":
                    kwargs = {**kwargs, "supersedes_id": prev["id"]}
                prev = trail.log_decision(decision, workstream=self.T, **kwargs)
            body = _api_client().get(f"/api/plugins/factonio/cards?workstream={self.T}")
        self.assertEqual(body.status_code, 200, body.text)
        rows: dict[str, list[dict[str, Any]]] = {}
        for row in body.json()["workstreams"][self.T]["governing_trail"]:
            owner = ("actor", "why") if row["decision"] == "countersign_rejection" else ()
            self.assertEqual(set(row), {*_PUBLIC_GOVERNING_KEYS, *owner})
            rows.setdefault(row["decision"], []).append(row)
        return body.text, rows

    def test_design_rows_never_expose_evidence_or_supersession_links(self):
        text, rows = self._governing(
            ("request_design_revision", {"phase": "design", "card_id": "t_g", "evidence": {"panel_id": "vp_abc"}}),
            ("design_approved", {"phase": "design", "card_id": "t_g", "supersedes_id": "<prev>",
                                 "evidence": {"repo": "file:///srv/private/repo", "url": "file:///srv/private/report",
                                              "pr_number": -1, "panel_id": "vp_deadbeef"}}),
        )
        self.assertEqual([r["evidence"] for r in rows["design_approved"] + rows["request_design_revision"]], [{}, {}])
        self.assertEqual([r["is_superseded"] for r in rows["request_design_revision"]], [True])
        for needle in ("file://", "/srv/private", "supersedes_id", "superseded_by", "vp_deadbeef"):
            self.assertNotIn(needle, text)

    def test_consensus_disagreement_summary_drops_embedded_paths_anywhere(self):
        unsafe = ("Report at /srv/private/panel/notes.md", "see file://x", "see ~/notes", r"see C:\notes",
                  r"see \\host\share", "a\x00b", "   ")
        text, rows = self._governing(*[
            ("verify_panel_consensus", {"phase": "verify", "result": "reject", "evidence": {
                "panel_id": f"vp_{i:06x}", "has_disagreement": True, "disagreement_summary": summary,
                "lane_count": 2, "expected_lane_count": True, "missing_lane_ids": ["t_ok", "/srv/private/x"]}})
            for i, summary in enumerate((*unsafe, "code=pass, behavior=reject"))
        ])
        self.assertNotIn("/srv/private", text)
        by_panel = {r["evidence"]["panel_id"]: r["evidence"] for r in rows["verify_panel_consensus"]}
        safe = by_panel.pop(f"vp_{len(unsafe):06x}")
        self.assertEqual(safe, {"panel_id": f"vp_{len(unsafe):06x}", "has_disagreement": True, "lane_count": 2,
                                "disagreement_summary": "code=pass, behavior=reject", "missing_lane_ids": ["t_ok"]})
        self.assertEqual([("disagreement_summary" in ev) for ev in by_panel.values()], [False] * len(unsafe))

    def test_land_change_evidence_keeps_only_positive_ids_canonical_repos_and_forge_urls(self):
        bad = {"change_id": -1, "repo": "file:///srv/private/repo", "url": "file:///srv/private/report", "why": "x"}
        text, rows = self._governing(
            ("land_change", {"phase": "merge", "result": "merged", "card_id": "t_bad", "evidence": bad}),
            ("land_change", {"phase": "merge", "result": "merged", "card_id": "t_bool", "evidence": {
                "change_id": True, "repo": "omnim-ai/factonio", "url": "http://github.com/omnim-ai/factonio/pull/7"}}),
            ("land_change", {"phase": "merge", "result": "merged", "card_id": "t_ok", "evidence": {
                "change_id": 7, "repo": "omnim-ai/factonio", "url": "https://github.com/omnim-ai/factonio/pull/7"}}),
        )
        self.assertNotIn("/srv/private", text)
        self.assertNotIn("file://", text)
        self.assertEqual({r["card_id"]: r["evidence"] for r in rows["land_change"]}, {
            "t_bad": {}, "t_bool": {"repo": "omnim-ai/factonio"},
            "t_ok": {"change_id": 7, "repo": "omnim-ai/factonio", "url": "https://github.com/omnim-ai/factonio/pull/7"},
        })

    def test_countersign_rows_are_governing_with_supersession_and_a_path_free_projection(self):
        ev = {"schema_version": 1, "repo": "omnim-ai/factonio", "forge": "github", "change_id": 7, "head_sha": "a" * 40,
              "base_branch": "main", "verify_card_ids": ["t_v0"], "panel_id": None, "verdicts": {"t_v0": "reject"},
              "panel_consensus": None, "live_state": "open", "worktree": "/srv/private/wt"}
        text, rows = self._governing(
            ("countersign_rejection", {"phase": "merge", "result": "countersigned", "actor": "cli", "card_id": "t_v0",
                                       "why": "flaky e2e accepted", "evidence": ev}),
            ("countersign_rejection", {"phase": "merge", "result": "revoked", "actor": "human", "card_id": "t_v0",
                                       "why": "see /srv/private/notes", "supersedes_id": "<prev>",
                                       "evidence": {**ev, "head_sha": "b" * 40}}),
            ("countersign_rejection", {"phase": "merge", "result": "countersigned", "actor": "worker",
                                       "card_id": "t_v1", "why": "forged", "evidence": {**ev, "panel_id": "vp_abc"}}),
            ("countersign", {"phase": "merge", "why": "free-form note", "evidence": ev}),
        )
        self.assertNotIn("/srv/private", text)
        self.assertNotIn("countersign", rows, "free-form countersign notes are not governing rows")
        by_card = {(r["card_id"], r["result"]): r for r in rows["countersign_rejection"]}
        self.assertEqual(set(by_card), {("t_v0", "countersigned"), ("t_v0", "revoked"), ("t_v1", "countersigned")})
        first, revoked, forged = by_card[("t_v0", "countersigned")], by_card[("t_v0", "revoked")], by_card[("t_v1", "countersigned")]
        self.assertEqual((first["is_superseded"], first["actor"], first["why"]), (True, "cli", "flaky e2e accepted"))
        self.assertEqual(first["evidence"], {"change_id": 7, "repo": "omnim-ai/factonio", "head_sha": "a" * 40,
                                             "verify_card_ids": ["t_v0"]})
        self.assertEqual((revoked["is_superseded"], revoked["actor"], revoked["why"], revoked["evidence"]["head_sha"]),
                         (False, "human", None, "b" * 40))
        self.assertEqual((forged["actor"], forged["evidence"]["panel_id"]), (None, "vp_abc"))


class TestStatusCountsParseVerdictJson(unittest.TestCase):
    def test_an_escaped_verdict_key_counts_like_the_full_card_projection(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            with contextlib.closing(_init_kanban_db(home / "kanban.db")) as conn:
                _insert_card(conn, task_id="t_esc", title="[verify:code] escaped", workstream="ws-esc", session_id="s",
                             skill="factonio:verify-code", created_at=time.time(), run_meta={})
                conn.execute("UPDATE task_runs SET metadata = ? WHERE task_id = 't_esc'", (r'{"\u0076erdict":"reject"}',))
                conn.commit()
            expected = {"rejected": 1, "attention": 1, "unresolved_attention": 1}
            full = metrics.thread_cards(home / "kanban.db", limit=10_000)["counts"]
            self.assertEqual({k: full[k] for k in expected}, expected)
            counts = metrics.status_counts(home / "kanban.db", repos={})
            self.assertEqual(counts, full)
            resp = _api_client().get("/api/plugins/factonio/status")
            self.assertEqual((resp.status_code, {k: resp.json()["counts"][k] for k in expected}), (200, expected))


STAMP = "- Repository: `omnim-ai/factonio` (`/src/factonio`)\n"


class TestWorkstreamsFallbackNameRepro(unittest.TestCase):
    def test_summary_serves_the_fallback_topic_the_expanded_header_shows(self) -> None:
        truncated = "omnim-ai-factonio-collapsed-workstream-tit"  # make_workstream: 24-char tail, hard-truncated
        tagged = "omnim-ai-factonio-sidebar-framing-inline-l"
        fits = "omnim-ai-factonio-wave-5-desktop-ui"  # the slug already spells the whole topic
        with isolated_hermes_home() as home:
            now = time.time() - 1_000.0
            with contextlib.closing(_init_kanban_db(home / "kanban.db")) as conn:
                _insert_card(conn, task_id="t_trunc", title="[define] Collapsed workstream title parity",
                             workstream=truncated, session_id="sess_fb", skill="factonio:define", created_at=now,
                             status="running", body=STAMP)
                # Oldest framing card's title is tags only: skipped; ALL leading tags are stripped from the next.
                _insert_card(conn, task_id="t_tag0", title="[design]", workstream=tagged, session_id="sess_fb",
                             skill="factonio:design", created_at=now + 1, status="running", body=STAMP)
                _insert_card(conn, task_id="t_tag1", title="[define] [arena:a1] Sidebar framing inline ledger",
                             workstream=tagged, session_id="sess_fb", skill="factonio:define", created_at=now + 2,
                             status="running", body=STAMP)
                _insert_card(conn, task_id="t_fits", title="[define] wave 5 desktop UI", workstream=fits,
                             session_id="sess_fb", skill="factonio:define", created_at=now + 3, status="running",
                             body=STAMP)
                conn.commit()
            resp = _api_client().get("/api/plugins/factonio/workstreams?session_id=sess_fb")
            self.assertEqual(resp.status_code, 200, resp.text)
            rows = {w["workstream"]: w for w in resp.json()["workstreams"]}
            self.assertEqual({t: rows[t]["repo"] for t in rows}, dict.fromkeys((truncated, tagged, fits),
                                                                               "omnim-ai/factonio"))
            self.assertEqual({t: rows[t].get("fallback_name", "<missing>") for t in rows}, {
                truncated: "Collapsed workstream title parity",
                tagged: "Sidebar framing inline ledger",
                fits: None,
            })



def _arena(ws: str, title: Any, **extra: Any) -> dict[str, Any]:
    return {"arena_id": "ar_7f4c9b", "workstream": ws, "title": title, **extra}


class TestWorkstreamFallbackName(unittest.TestCase):
    """Workstream fallback topic vectors."""

    WS = "omnim-ai-factonio-sidebar-framing-inline-l"

    def _topic(self, ws: str, repo: Any, cards: list[dict[str, Any]], arenas: list[Any]) -> Any:
        from factonio.metrics.workstream_summary import workstream_fallback_name

        return workstream_fallback_name(ws, repo, cards, arenas)

    def test_desktop_parity_table(self):
        ws, ledger, long = self.WS, "Sidebar framing inline ledger", f"{'a' * 20}-{'b' * 20}-short".ljust(64, "x")
        long_repo = f"{'a' * 20}/{'b' * 20}"
        cases = [  # (workstream, repo, arena title, expected)
            (ws, None, ledger, ledger),                                         # pre-PR, no known repo
            (ws, "omnim-ai/factonio", ledger, ledger),                          # 24-char tail hard-truncated
            (ws, "Omnim-AI/Factonio", ledger, ledger),
            ("omnim-ai-factonio-wave-5-desktop-ui", "omnim-ai/factonio", "wave 5 desktop UI parity", None),
            ("cache-miss-spike", None, "Cache miss spike", None),
            ("wave-5-desktop-ui", None, "UI polish", None),
            ("improve-factonio-sidebar", None, "Improve factonio sidebar", None),
            ("acme-cache-miss-spike", None, "Cache miss spike", None),       # needs <owner> and <repo> segments
            ("omnim-ai-factonio-improve-factonio-sidebar", "omnim-ai/factonio", "Improve factonio sidebar", None),
            ("omnim-ai-factonio-cache-miss-spike", None, "Cache miss spike", "Cache miss spike"),
            (long, long_repo, f"{long[42:]} and more", f"{long[42:]} and more"),  # a 64-char slug is truncated
            (long[:63], long_repo, f"{long[42:63]} and more", None),
            ("", None, "X", None),
            ("-factonio-cache-miss-spike", "!!!/factonio", "Cache miss spike", "Cache miss spike"),  # empty kebab
            ("acme--cache-miss-spike", "acme/!!!", "Cache miss spike", "Cache miss spike"),
            (ws, None, "!!!", None),
            ("acme-api-", None, "!!!", None),
        ]
        for workstream, repo, title, expected in cases:
            with self.subTest(workstream=workstream, repo=repo):
                self.assertEqual(self._topic(workstream, repo, [], [_arena(workstream, title)]), expected)
        self.assertIsNone(self._topic(ws, None, [], []))
        for words in (["a"], ["wave", "5"], ["x1", "y", "z9"]):  # equal tail never falls back once known
            slug = f"acme-api-{'-'.join(words)}"
            self.assertIsNone(self._topic(slug, "acme/api", [], [_arena(slug, " ".join(words))]))

    def test_framing_titles_all_tags_stripped_oldest_first_id_tie_break(self):
        ws, ledger = self.WS, "Sidebar framing inline ledger"
        cards = [_wire("b", "build", at=1, title=f"{ledger} build"), _wire("d", "define", at=5,
                 title=f"[define] [arena:x] {ledger}"), _wire("e", "design", at=2, title="[design]")]
        self.assertEqual(self._topic(ws, None, cards, [_arena(ws, None)]), ledger)
        self.assertIsNone(self._topic(ws, None, [_wire("h", "define", at=1, title="Sidebar framing holdout/x")], []))
        newer = _wire("n", "design", at=9, title=f"{ledger} v2 redo")
        self.assertEqual(self._topic(ws, None, [newer, _wire("o", "define", at=3, title=ledger)], []), ledger)
        missing = _wire("u", "define", at=0, created_at=None, title=ledger)  # a missing created_at reads as 0
        self.assertEqual(self._topic(ws, None, [missing, newer], []), ledger)
        tie = [_wire("t_b", "define", at=4, title=f"{ledger} v2 redo"), _wire("t_a", "design", at=4, title=ledger)]
        for order in (tie, tie[::-1]):
            self.assertEqual(self._topic(ws, None, order, []), ledger, "equal created_at: id ASC")
        self.assertEqual(self._topic(ws, None, [_wire("x", "define", at=1, title=7)], []), None)

    def test_barrier_taint_falls_through_and_repo_candidates(self):
        ws, ledger = self.WS, "Sidebar framing inline ledger"
        arenas = [_arena(ws, "see holdout/x"), _arena(ws, "Hidden", arena_id="holdout/a"), _arena("other", "Other"),
                  "junk", _arena(ws, ledger)]
        self.assertEqual(self._topic(ws, None, [], arenas), ledger)
        cards = [_wire("a", "define", at=1, title="[define] holdout/s1 topic"), _wire("b", "define", at=2, title=ledger)]
        self.assertEqual(self._topic(ws, None, cards, []), ledger)
        tail = "collapsed-workstream-tit"  # not truncated vs. this topic once the repo prefix is known
        slug, topic = f"omnim-ai-factonio-{tail}", [_arena(f"omnim-ai-factonio-{tail}", "Collapsed workstream tit")]
        self.assertEqual(self._topic(slug, None, [], topic), "Collapsed workstream tit")  # unstripped full slug
        self.assertIsNone(self._topic(slug, None, [], [{**topic[0], "repo": "omnim-ai/factonio"}]), "arena repo")
        for key in ("pr", "local_target"):
            self.assertIsNone(self._topic(slug, None, [_wire("c", "build", at=1, **{key: {"repo": "omnim-ai/factonio"}})],
                                          topic), key)
        tainted = [_wire("c", "build", at=1, local_target={"repo": "omnim-ai/holdout"}), _arena("other", "x",
                   repo="omnim-ai/factonio")]
        self.assertEqual(self._topic(slug, None, tainted[:1], [*topic, tainted[1]]), "Collapsed workstream tit")

    def test_summary_row_always_carries_fallback_name(self):
        from factonio.metrics.workstream_summary import summarize_workstream

        ws, ledger = self.WS, "Sidebar framing inline ledger"
        card = _wire("d", "define", at=1, title=f"[define] {ledger}", workstream=ws)
        row = summarize_workstream(ws, [card], {"repo": "omnim-ai/factonio"}, [])
        self.assertEqual((row["repo"], row["fallback_name"]), ("omnim-ai/factonio", ledger))
        named = summarize_workstream(ws, [card], {"display_name": "Ledger work"}, [], arenas=[_arena(ws, ledger)])
        self.assertEqual((named["display_name"], named["fallback_name"]), ("Ledger work", None))
        self.assertIsNone(summarize_workstream("", [card], None, [])["fallback_name"])
        fits = summarize_workstream("acme-api-feature", [card], None, [], repos=["acme/api"])
        self.assertIsNone(fits["fallback_name"], "the slug does not hide this topic")
        other = summarize_workstream(ws, [], None, [], arenas=[_arena("other", ledger), _arena(ws, ledger)])
        self.assertEqual(other["fallback_name"], ledger)
        self.assertIsNone(summarize_workstream(ws, [], None, [], arenas=[_arena("other", ledger)])["fallback_name"])

    def test_route_serves_arena_topic_and_nulls_a_tainted_value(self):
        from factonio import metrics

        ws = "omnim-ai-factonio-collapsed-workstream-tit"
        with isolated_hermes_home() as home:
            with contextlib.closing(_init_kanban_db(home / "kanban.db")) as conn:
                _insert_card(conn, task_id="t_b", title="[build] x", workstream=ws, session_id="sess_ar",
                             skill="factonio:build", created_at=time.time() - 10, status="running")
                conn.commit()
            client = _api_client()
            arenas = [_arena(ws, "Collapsed workstream title parity", repo="omnim-ai/factonio")]
            with mock.patch.object(metrics, "list_arena_summaries", return_value=arenas) as loader:
                row = client.get("/api/plugins/factonio/workstreams?session_id=sess_ar").json()["workstreams"][0]
            self.assertEqual(loader.call_count, 1)
            self.assertEqual(row["fallback_name"], "Collapsed workstream title parity")
            forged = {"session_id": "s", "counts": {}, "workstreams": [{"workstream": ws, "fallback_name": "holdout/a"}]}
            with mock.patch.object(metrics, "session_workstreams", return_value=forged):
                body = client.get("/api/plugins/factonio/workstreams?session_id=s").json()
            self.assertIsNone(body["workstreams"][0]["fallback_name"])


if __name__ == "__main__":
    unittest.main()
