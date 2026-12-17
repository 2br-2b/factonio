"""Glossary Alignment PR 2, Unit 3 (`canonical-writers-and-desktop`): canonical card / trail writers.

New cards carry canonical skills, title prefixes and headers (`factonio:build` / `[build]` / `## Factonio Build
Card`, Code Check, Behavior Check, Define, Design); `spawn_verification_pair` results and `spawn_verify` evidence
carry only the canonical keys; `trail.db` records `spawn_build` with `phase="build"`. Every reader (`trail`,
`trail --audit`, `metrics`, `verification` parsers) projects historical and canonical boards identically.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub  # noqa: E402

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

SHA = "a" * 40
TWO_VENDORS = ["anthropic/claude-opus-4-6", "openai/gpt-5"]
DUAL_IDS = (("verify_code_task_id", "verify_diff_task_id"), ("verify_behavior_task_id", "verify_blackbox_task_id"))
DUAL_MODELS = (("code_model", "diff_model"), ("behavior_model", "blackbox_model"))
# Canonical writer output -> the historical spelling the same card / row carried before this Unit.
LEGACY_SKILL = {"factonio:build": "factonio:implement", "factonio:verify-code": "factonio:verify-diff",
                "factonio:verify-behavior": "factonio:verify-blackbox"}
LEGACY_PREFIX = {"[build]": "[implement]", "[verify:code]": "[verify:diff]", "[verify:behavior]": "[verify:blackbox]"}


def _register(home: Path, spec: str = "acme/svc") -> None:
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    (local / ".git").mkdir(parents=True, exist_ok=True)
    add_repo(spec, local_path=str(local), clone=False, inspect_remote=False)


def _task(task_id: str) -> dict[str, Any]:
    with closing(sqlite3.connect(os.environ["HERMES_KANBAN_DB"])) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    assert row is not None, task_id
    return {**dict(row), "skills": json.loads(row["skills"] or "[]")}


def _rows(workstream: str, decision: str) -> list[dict[str, Any]]:
    from factonio.trail import query_decisions

    return [r for r in query_decisions(workstream=workstream, limit=500) if r["decision"] == decision]


def _complete(task_id: str, **meta: Any) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        assert kb.complete_task(conn, task_id, summary="done", metadata=meta), task_id


def _cli(*argv: str) -> tuple[int, Any]:
    from tests.test_verify_panel import _cli as make_cli

    code, out, err = make_cli()(*argv)
    return code, json.loads(out) if out.strip() else err


class TestCanonicalCardWriters(unittest.TestCase):
    def test_direct_build_card_and_start_workstream_row(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream("acme/svc", "Fix typo", mode="quick", unit="docs")
            task = _task(res["task_id"])
            self.assertEqual(res["phase"], "build")
            self.assertEqual(task["skills"], ["factonio:build"])
            self.assertEqual(task["title"], "[build] Fix typo")
            self.assertTrue(task["body"].startswith("## Factonio Build Card\n"))
            self.assertIn("- Max retries: `3`\n", task["body"])
            self.assertIn("preloaded `factonio:build` skill", task["body"])
            self.assertNotIn("factonio:implement", task["body"])
            [row] = _rows(res["workstream"], "start_workstream")
            self.assertEqual((row["phase"], row["evidence"]["skill"]), ("build", "factonio:build"))

    def test_define_cards_keep_the_mode_stamp_parser(self):
        from factonio.orchestrator import start_workstream
        from factonio.verification.panel import parse_workstream_mode

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for kind, label in (("feature", "feature definition"), ("bug", "bug diagnosis"),
                                ("investigate", "read-only investigation")):
                with self.subTest(kind=kind):
                    res = start_workstream("acme/svc", f"Look at {kind}", mode=kind)
                    task = _task(res["task_id"])
                    self.assertEqual(task["skills"], ["factonio:define"])
                    self.assertTrue(task["body"].startswith(f"## Factonio Define Card ({label})\n"))
                    self.assertIn(f"- Workstream Mode: `{kind}`\n- Mode: `{kind}`\n", task["body"])
                    self.assertEqual(parse_workstream_mode(task)["mode"], kind)
                    [row] = _rows(res["workstream"], "start_workstream")
                    self.assertEqual(row["phase"], "define")
                    if kind != "investigate":
                        self.assertIn(f"- Specification output path: `{res['spec_path']}`\n", task["body"])
                        self.assertIn(f"- Acceptance Contract output path: `{res['acceptance_path']}`\n", task["body"])
                        self.assertIn("- Hidden Holdout directory: `", task["body"])

    def test_spawned_build_and_design_cards(self):
        from factonio.orchestrator import spawn_build_card, spawn_design_card
        from factonio.verification.panel import parse_unit_slug

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = spawn_build_card("acme/svc", "acme-svc-ws", "Unit A", "Do A", unit="unit-a")
            task = _task(res["task_id"])
            self.assertEqual(res["phase"], "build")
            self.assertEqual((task["skills"], task["title"]), (["factonio:build"], "[build] Unit A"))
            self.assertTrue(task["body"].startswith("## Factonio Build Card\n"))
            for line in ("- Specification: `", "- Max retries: `3`\n", "\n## Unit\nDo A\n"):
                self.assertIn(line, task["body"])
            self.assertEqual(parse_unit_slug(task["body"]), "unit-a")
            [row] = _rows("acme-svc-ws", "spawn_build")
            self.assertEqual(row["phase"], "build")

            design = spawn_design_card("acme/svc", "acme-svc-ws", provider="hermes")
            body = _task(design["task_id"])["body"]
            self.assertTrue(body.startswith("## Factonio Design Card\n- Repository: `acme/svc` ("))
            self.assertIn("- Workstream: `acme-svc-ws`\n- Specification: `", body)

    def test_standard_pair_titles_headers_and_dual_keys(self):
        from factonio.orchestrator import spawn_verification_pair
        from factonio.verification.panel import classify_phase, local_target_from_body

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = spawn_verification_pair("acme/svc", "t-std", 5, head_sha=SHA)
            for canon, legacy in DUAL_IDS + DUAL_MODELS:
                self.assertNotIn(legacy, res, canon)
            code, behavior = _task(res["verify_code_task_id"]), _task(res["verify_behavior_task_id"])
            self.assertEqual((code["title"], code["skills"]), ("[verify:code] acme/svc#5", ["factonio:verify-code"]))
            self.assertEqual((behavior["title"], behavior["skills"]),
                             ("[verify:behavior] acme/svc#5", ["factonio:verify-behavior"]))
            self.assertTrue(code["body"].startswith("## Factonio Code Check Card\n"))
            self.assertTrue(behavior["body"].startswith("## Factonio Behavior Check Card\n"))
            self.assertIn(f"- Expected HEAD SHA: `{SHA}`", code["body"])
            self.assertEqual([classify_phase(code), classify_phase(behavior)], ["verify-code", "verify-behavior"])
            [row] = _rows("t-std", "spawn_verify")
            for canon, legacy in DUAL_IDS + DUAL_MODELS:
                self.assertEqual(row["evidence"][canon], res[canon])
                self.assertNotIn(legacy, row["evidence"])
            self.assertEqual(row["evidence"]["code_model"]["phase"], "verify")
            self.assertIsNotNone(row["evidence"]["behavior_model"])

            local = spawn_verification_pair("acme/svc", "t-loc", branch="feat/x", base_branch="main", head_sha=SHA)
            lcode = _task(local["verify_code_task_id"])
            self.assertTrue(lcode["body"].startswith("## Factonio Code Check Card (local branch target)\n"))
            self.assertTrue(_task(local["verify_behavior_task_id"])["body"].startswith(
                "## Factonio Behavior Check Card (local branch target)\n"))
            self.assertEqual(local_target_from_body(lcode["body"]),
                             {"repo": "acme/svc", "branch": "feat/x", "base_branch": "main", "head_sha": SHA,
                              "source": "card"})

    def test_panel_lanes_carry_dual_keys(self):
        from factonio.config.config import save_settings
        from factonio.orchestrator import spawn_verification_pair
        from factonio.verification.panel import expected_panel_lane_ids, parse_panel_tag

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            save_settings({"verify_panel": TWO_VENDORS})
            res = spawn_verification_pair("acme/svc", "t-hi", 7, head_sha=SHA, rigor="high")
            lanes = res["panel"]["lanes"]
            self.assertEqual(len(lanes), 2)
            for canon, legacy in DUAL_IDS + DUAL_MODELS:
                self.assertNotIn(legacy, res, canon)
            [row] = _rows("t-hi", "spawn_verify")
            for canon, legacy in DUAL_MODELS:
                self.assertEqual((row["evidence"][canon], legacy in row["evidence"]), (res[canon], False))
            recorded = row["evidence"]["panel_lanes"]
            for lane, ev_lane in zip(lanes, recorded, strict=True):
                vendor = lane["vendor"]
                for canon, legacy in DUAL_IDS + DUAL_MODELS:
                    self.assertEqual((ev_lane[canon], legacy in lane, legacy in ev_lane), (lane[canon], False, False))
                self.assertEqual(lane["code_model"], lane["model_resolved"])
                self.assertEqual(lane["behavior_model"]["model"], lane["model"])
                code = _task(lane["verify_code_task_id"])
                self.assertEqual(code["title"], f"[verify:code] acme/svc#7 [panel:{vendor}]")
                self.assertEqual(_task(lane["verify_behavior_task_id"])["title"],
                                 f"[verify:behavior] acme/svc#7 [panel:{vendor}]")
                self.assertEqual(parse_panel_tag(code["body"])["panel_id"], res["panel"]["panel_id"])
            ids = [lane[k] for lane in lanes for k in ("verify_code_task_id", "verify_behavior_task_id")]
            self.assertEqual(sorted(expected_panel_lane_ids(res["panel"]["panel_id"], [{"workstream": "t-hi"}]) or []),
                             sorted(ids))


def _rewrite_legacy(task_ids: list[str]) -> None:
    """Rewrite the given cards and their `trail.db` ``build`` rows to their pre-glossary spellings."""
    from factonio.trail import trail_db_path

    with closing(sqlite3.connect(os.environ["HERMES_KANBAN_DB"])) as conn, conn:
        for tid in task_ids:
            title, skills = conn.execute("SELECT title, skills FROM tasks WHERE id = ?", (tid,)).fetchone()
            for canon, legacy in LEGACY_PREFIX.items():
                title = title.replace(canon, legacy)
            legacy_skills = [LEGACY_SKILL.get(s, s) for s in json.loads(skills)]
            conn.execute("UPDATE tasks SET title = ?, skills = ? WHERE id = ?", (title, json.dumps(legacy_skills), tid))
    # Simulates rows written before this Unit: the append-only guard is lifted only around the fixture rewrite.
    with closing(sqlite3.connect(trail_db_path())) as conn, conn:
        guards = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'decisions'"
                              ).fetchall()
        for name, _ in guards:
            conn.execute(f'DROP TRIGGER "{name}"')
        conn.executemany("UPDATE decisions SET phase = 'implement' WHERE phase = 'build' AND card_id = ?",
                         [(tid,) for tid in task_ids])
        for _, sql in guards:
            conn.execute(sql)


class TestMixedEraParity(unittest.TestCase):
    """`trail`, `trail --audit` and `metrics` count canonical, historical and mixed boards identically."""

    def _board(self, home: Path) -> list[str]:
        from factonio.orchestrator import spawn_build_card, spawn_verification_pair, start_workstream

        _register(home)
        quick = start_workstream("acme/svc", "Quick fix", mode="quick")
        impl = spawn_build_card("acme/svc", "t-mix", "Unit A", "Do A", unit="unit-a")
        _complete(impl["task_id"], pr_number=5, repo="acme/svc", head_sha=SHA)
        pair = spawn_verification_pair("acme/svc", "t-mix", 5, head_sha=SHA, impl_card_id=impl["task_id"])
        _complete(pair["verify_code_task_id"], verdict="pass")
        _complete(pair["verify_behavior_task_id"], verdict="reject")
        return [quick["task_id"], impl["task_id"], pair["verify_code_task_id"], pair["verify_behavior_task_id"]]

    def _snapshot(self) -> dict[str, Any]:
        from factonio.metrics import compute_metrics

        m = compute_metrics(Path(os.environ["HERMES_KANBAN_DB"]), now=None)
        snap: dict[str, Any] = {k: m[k] for k in ("totals", "phases", "verification", "rework", "escapes",
                                                   "verification_panels")}
        for phase in ("build", "implement", "verify", "define"):
            code, payload = _cli("trail", "--json", "--phase", phase)
            self.assertEqual(code, 0, payload)
            snap[f"trail:{phase}"] = (payload["summary"]["total"], sorted(d["decision"] for d in payload["decisions"]))
            code, audit = _cli("trail", "--json", "--audit", "--phase", phase)
            snap[f"audit:{phase}"] = (code, audit["clean"], audit["inspected"], audit["counts"], len(audit["findings"]))
        code, metrics = _cli("metrics", "--json")
        self.assertEqual(code, 0, metrics)
        snap["cli_metrics"] = {k: metrics[k] for k in ("totals", "phases", "verification", "rework")}
        return snap

    def test_canonical_historical_and_mixed_boards_match(self):
        with isolated_hermes_home(stores=True) as home:
            ids = self._board(home)
            canonical = self._snapshot()
            self.assertEqual(canonical["phases"]["build"]["count"], 2)
            self.assertEqual(canonical["phases"]["verify-code"]["count"], 1)
            self.assertEqual(canonical["trail:build"], canonical["trail:implement"])
            self.assertEqual(canonical["trail:build"][0], 2)
            _rewrite_legacy(ids[::2])
            self.assertEqual(sorted(r["phase"] for r in _rows("t-mix", "spawn_build")), ["build"])
            mixed = self._snapshot()
            _rewrite_legacy(ids)
            self.assertEqual(sorted(r["phase"] for r in _rows("t-mix", "spawn_build")), ["implement"])
            self.assertEqual(_task(ids[2])["skills"], ["factonio:verify-diff"])
            historical = self._snapshot()
        self.assertEqual(mixed, canonical)
        self.assertEqual(historical, canonical)


if __name__ == "__main__":
    unittest.main()
