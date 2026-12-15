"""Regression tests for merged PR unit settlement and superseded hard-blocks / triage cards.

Exercises public boundaries (`metrics.thread_cards`, `GET /api/plugins/factonio/cards`,
`GET /api/plugins/factonio/status`) against isolated `kanban.db` and `trail.db` fixtures:
1. Trigger 1: confirmed-merged PR with leftover Retry-2 blocked/triage cards settles to 0 alerts.
2. Trigger 2: confirmed-merged PR (merged under another workstream) with an unsuperseded inconclusive
   verdict in the feature workstream settles to 0 alerts, and fails closed when `trail.db` is unreadable.
3. Unmerged unit supersession: strictly newer Build supersedes older non-`needs_input` blocked and
   triage cards in the same unit while preserving `needs_input` blocks.
"""

from __future__ import annotations

import importlib.util
import json
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home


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


def _insert_cards(
    db_path: Path,
    workstream: str,
    rows: list[dict[str, Any]],
    links: list[tuple[str, str]] = (),  # type: ignore[assignment]
) -> None:
    from hermes_cli.kanban_db_connect import connect_closing

    now_ts = time.time()
    with connect_closing(db_path=db_path) as conn:
        for row in rows:
            created = now_ts - 1000 + row["offset"]
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills,"
                " block_kind, result, created_at, started_at, body)"
                " VALUES (?, ?, 'factonio', ?, ?, 'sess_repro', ?, ?, ?, ?, ?, ?)",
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


class TestMergedPrUnitSettlement(unittest.TestCase):
    """Public API & metrics regression suite for merged PR units and superseded hard-blocks."""

    def test_trigger1_merged_pr_with_stale_retry_blocks_settles_to_zero_attention(self):
        from factonio import metrics, trail

        with isolated_hermes_home() as home:
            pr_meta = {"repo": "omnim-ai/factonio", "pr_number": 152}
            _insert_cards(
                home / "kanban.db",
                "ws-pr152",
                [
                    {"id": "t_r2_i", "title": "[build] Retry 2", "status": "done", "skill": "factonio:build",
                     "offset": 0, "meta": pr_meta},
                    {"id": "t_r2_c", "title": "[verify:code] #152", "status": "blocked", "block_kind": "transient",
                     "result": "API timeout", "skill": "factonio:verify-code", "offset": 10},
                    {"id": "t_r2_b", "title": "[verify:behavior] #152", "status": "triage",
                     "result": "Retried", "skill": "factonio:verify-behavior", "offset": 11},
                    {"id": "t_r2_n", "title": "[verify:code] #152 ask", "status": "blocked", "block_kind": "needs_input",
                     "result": "Old question", "skill": "factonio:verify-code", "offset": 12},
                    {"id": "t_r3_i", "title": "[build] Retry 3", "status": "done", "skill": "factonio:build",
                     "offset": 20, "meta": pr_meta},
                    {"id": "t_r3_c", "title": "[verify:code] #152 r3", "status": "done", "skill": "factonio:verify-code",
                     "offset": 30, "meta": {"verdict": "pass"}},
                    {"id": "t_r3_b", "title": "[verify:behavior] #152 r3", "status": "done",
                     "skill": "factonio:verify-behavior", "offset": 31, "meta": {"verdict": "pass"}},
                ],
                links=[
                    ("t_r2_i", "t_r2_c"),
                    ("t_r2_i", "t_r2_b"),
                    ("t_r2_i", "t_r2_n"),
                    ("t_r3_i", "t_r3_c"),
                    ("t_r3_i", "t_r3_b"),
                ],
            )
            trail.log_decision(
                "land_change",
                workstream="ws-pr152",
                repo_slug="omnim-ai/factonio",
                evidence={"repo": "omnim-ai/factonio", "change_id": 152},
                result="merged",
            )
            res = metrics.thread_cards(home / "kanban.db", workstream="ws-pr152")
            self.assertEqual(res["counts"]["unresolved_attention"], 0)
            client = _client(_load_plugin_api("factonio_repro_merged_t1"))
            r_cards = client.get("/api/plugins/factonio/cards?workstream=ws-pr152")
            self.assertEqual(r_cards.status_code, 200, r_cards.text)
            self.assertEqual(r_cards.json()["counts"]["unresolved_attention"], 0)
            r_status = client.get("/api/plugins/factonio/status")
            self.assertEqual(r_status.status_code, 200, r_status.text)
            self.assertEqual(r_status.json()["counts"]["unresolved_attention"], 0)

    def test_trigger2_cross_workstream_merged_pr_settles_inconclusive_and_fails_closed_without_trail(self):
        from factonio import metrics, trail

        with isolated_hermes_home() as home:
            pr_meta = {"repo": "omnim-ai/factonio", "pr_number": 155}
            _insert_cards(
                home / "kanban.db",
                "ws-feat-155",
                [
                    {"id": "t_155_i", "title": "[build] PR 155", "status": "done", "skill": "factonio:build",
                     "offset": 0, "meta": pr_meta},
                    {"id": "t_155_c", "title": "[verify:code] #155", "status": "done", "skill": "factonio:verify-code",
                     "offset": 10, "meta": {"verdict": "pass"}},
                    {"id": "t_155_b", "title": "[verify:behavior] #155", "status": "done",
                     "skill": "factonio:verify-behavior", "offset": 11, "meta": {"verdict": "inconclusive"}},
                ],
                links=[("t_155_i", "t_155_c"), ("t_155_i", "t_155_b")],
            )
            # Fail-closed before trail.db exists: zero PRs treated as merged.
            before = metrics.thread_cards(home / "kanban.db", workstream="ws-feat-155")
            self.assertEqual(before["counts"]["unresolved_attention"], 1)

            # Merged under a dedicated re-verification workstream for the same (repo, pr_number).
            trail.log_decision("land_change", workstream="ws-reverify-155", repo_slug="omnim-ai/factonio",
                               evidence={"repo": "omnim-ai/factonio", "change_id": 155}, result="merged")
            client = _client(_load_plugin_api("factonio_repro_merged_t2"))
            r_cards = client.get("/api/plugins/factonio/cards?workstream=ws-feat-155")
            self.assertEqual(r_cards.status_code, 200, r_cards.text)
            payload = r_cards.json()
            (landed,) = payload["workstreams"]["ws-feat-155"]["merged_prs"]
            self.assertEqual(landed, {"repo": "omnim-ai/factonio", "number": 155, "ts": landed["ts"]})
            self.assertEqual(payload["counts"]["unresolved_attention"], 0)
            r_status = client.get("/api/plugins/factonio/status")
            self.assertEqual(r_status.status_code, 200, r_status.text)
            self.assertEqual(r_status.json()["counts"]["unresolved_attention"], 0)
            # That other workstream's landing also dates the unit's merged Change (`GET /v2/workstreams`).
            units = client.get("/api/plugins/factonio/v2/workstreams/ws-feat-155").json()["units"]
            landed_ms = int(datetime.fromisoformat(landed["ts"]).timestamp() * 1000)
            self.assertEqual([(u["merge_state"], u["change"]["merged_ms"]) for u in units], [("merged", landed_ms)])

            # Corrupt trail.db fails closed: zero PRs treated as merged.
            corrupt = home / "corrupt-trail.db"
            corrupt.write_bytes(b"not sqlite" * 32)
            degraded = metrics.thread_cards(home / "kanban.db", workstream="ws-feat-155", trail_db=corrupt)
            self.assertEqual(degraded["counts"]["unresolved_attention"], 1)

    def test_unmerged_retry_supersedes_hard_block_and_triage_but_preserves_needs_input(self):
        from factonio import metrics

        with isolated_hermes_home() as home:
            _insert_cards(
                home / "kanban.db",
                "ws-unmerged",
                [
                    # PR #160: older transient block + triage superseded by newer Build
                    {"id": "t_160_i1", "title": "[build] PR 160 r1", "status": "done", "skill": "factonio:build",
                     "offset": 0, "meta": {"repo": "omnim-ai/factonio", "pr_number": 160}},
                    {"id": "t_160_blk", "title": "[verify:code] #160", "status": "blocked", "block_kind": "transient",
                     "result": "Transient failure", "skill": "factonio:verify-code", "offset": 10},
                    {"id": "t_160_tri", "title": "[verify:behavior] #160", "status": "triage",
                     "result": "Needs retry", "skill": "factonio:verify-behavior", "offset": 11},
                    {"id": "t_160_i2", "title": "[build] PR 160 r2", "status": "running", "skill": "factonio:build",
                     "offset": 20, "meta": {"repo": "omnim-ai/factonio", "pr_number": 160}},
                    # PR #161: needs_input stays active while unmerged even with a newer Build
                    {"id": "t_161_i1", "title": "[build] PR 161 r1", "status": "done", "skill": "factonio:build",
                     "offset": 30, "meta": {"repo": "omnim-ai/factonio", "pr_number": 161}},
                    {"id": "t_161_ask", "title": "[verify:code] #161 ask", "status": "blocked",
                     "block_kind": "needs_input", "result": "Confirm policy?", "skill": "factonio:verify-code",
                     "offset": 40},
                    {"id": "t_161_i2", "title": "[build] PR 161 r2", "status": "running", "skill": "factonio:build",
                     "offset": 50, "meta": {"repo": "omnim-ai/factonio", "pr_number": 161}},
                ],
                links=[
                    ("t_160_i1", "t_160_blk"),
                    ("t_160_i1", "t_160_tri"),
                    ("t_161_i1", "t_161_ask"),
                ],
            )
            res = metrics.thread_cards(home / "kanban.db", workstream="ws-unmerged")
            self.assertEqual(res["counts"]["unresolved_attention"], 1)


if __name__ == "__main__":
    unittest.main()
