"""Clean-room tests for the append-only `trail.db` decision trail, its API/CLI/tool surfaces,
automatic transition logging, the `/correct` retro prompt, escaped-regression gap analysis,
vendor-family cross-model warnings, and pstack attribution."""

from __future__ import annotations

import argparse
import contextlib
import gc
import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import unittest
import warnings
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home
from tests._repo_fixtures import auto_policy_gate

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


class _FakeCtx:
    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any) -> None:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}


@contextlib.contextmanager
def _no_worker_env():
    """Hide the outer Kanban worker's workstream/card so tests observe their own defaults."""
    saved = {k: os.environ.pop(k, None) for k in ("HERMES_TENANT", "HERMES_KANBAN_TASK")}
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def _register_repo(home: Path, spec: str = "acme/sample") -> None:
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    (local / ".git").mkdir(parents=True, exist_ok=True)
    add_repo(spec, local_path=str(local), clone=False, inspect_remote=False)


def _tools() -> dict[str, dict[str, Any]]:
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _FakeCtx()
    register_tools(ctx)
    return ctx.tools


def _api_client(name: str):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/factonio")
    return TestClient(app)


class TestTrailStore(unittest.TestCase):
    def test_store_location_pragmas_schema_and_indexes(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            profile_home = home / "profiles" / "factonio"
            profile_home.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(profile_home)}):
                path = trail.trail_db_path()
                self.assertEqual(path, home / "plugin-data" / "factonio" / "trail.db")
                trail.log_decision("probe", workstream="t1")
            self.assertTrue(path.is_file())

            with contextlib.closing(trail._connect()) as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
                self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                meta = dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())
                self.assertEqual(meta["schema_version"], "5")
                cols = [r[1] for r in conn.execute("PRAGMA table_info(decisions)").fetchall()]
                self.assertEqual(
                    cols,
                    ["id", "ts", "workstream", "repo_slug", "phase", "card_id", "actor", "decision", "why",
                     "evidence_json", "result", "supersedes_id"],
                )
                triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
                self.assertEqual(triggers, {
                    "trg_decisions_no_update", "trg_decisions_no_delete",
                    "trg_metric_snapshots_no_update", "trg_metric_snapshots_no_delete",
                    "trg_decision_idempotency_no_update", "trg_decision_idempotency_no_delete",
                })
                indexed = set()
                for (idx,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='decisions' AND sql IS NOT NULL"
                ):
                    indexed.add(tuple(r[2] for r in conn.execute(f"PRAGMA index_info({idx})")))
                self.assertTrue(
                    {("workstream", "ts"), ("repo_slug", "ts"), ("card_id",), ("supersedes_id",)} <= indexed, indexed
                )

    def test_rows_are_immutable_and_corrections_supersede(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            first = trail.log_decision(
                "choose_store", workstream="t1", phase="define", why="kanban.db is fenced", evidence={"pr_number": 3}
            )
            self.assertRegex(first["id"], r"^d_[0-9a-f]{12}$")
            self.assertRegex(first["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
            self.assertEqual(first["actor"], "orchestrator")
            self.assertEqual(first["evidence"], {"pr_number": 3})
            self.assertEqual((first["superseded_by"], first["is_superseded"]), ([], False))

            with contextlib.closing(sqlite3.connect(str(trail.trail_db_path()), isolation_level=None)) as raw:
                with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    raw.execute("UPDATE decisions SET why = 'rewritten' WHERE id = ?", (first["id"],))
                with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    raw.execute("DELETE FROM decisions WHERE id = ?", (first["id"],))
                raw.execute("PRAGMA foreign_keys=ON")
                with self.assertRaises(sqlite3.IntegrityError):
                    raw.execute(
                        "INSERT INTO decisions(id, ts, decision, supersedes_id) VALUES ('d_x', 'now', 'x', 'd_missing')"
                    )

            with self.assertRaisesRegex(ValueError, "does not reference"):
                trail.log_decision("fix", supersedes_id="d_000000000000")
            with self.assertRaisesRegex(ValueError, "non-empty"):
                trail.log_decision("  ")
            with self.assertRaisesRegex(ValueError, "JSON object"):
                trail.log_decision("x", evidence=["not", "a", "dict"])  # type: ignore[arg-type]

            fix = trail.log_decision("choose_store_v2", workstream="t1", phase="define", supersedes_id=first["id"])
            rows = {r["id"]: r for r in trail.query_decisions(workstream="t1")}
            self.assertEqual(rows[first["id"]]["why"], "kanban.db is fenced")
            self.assertEqual(rows[first["id"]]["superseded_by"], [fix["id"]])
            self.assertTrue(rows[first["id"]]["is_superseded"])
            self.assertEqual(rows[fix["id"]]["supersedes_id"], first["id"])
            self.assertFalse(rows[fix["id"]]["is_superseded"])

            summary = trail.summarize_trail(workstream="t1")
            self.assertEqual((summary["total"], summary["active"], summary["superseded"]), (2, 1, 1))

    def test_query_filters_limit_summary_and_renderers(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            self.assertEqual(trail.query_decisions(), [])
            self.assertEqual(trail.summarize_trail()["total"], 0)
            self.assertFalse(trail.trail_db_path().exists(), "reads must not create trail.db")

            _register_repo(home)
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            trail.log_decision("a", workstream="t1", repo_slug="acme/sample", phase="define", card_id="t_1")
            trail.log_decision("b", workstream="t1", repo_slug="acme-sample", phase="implement", card_id="t_2",
                               actor="worker", evidence={"head_sha": "abc"}, result="spawned")
            trail.log_decision("c|pipe", workstream="t2", repo_slug="other", phase="implement", why="line1\nline2")

            self.assertEqual([r["decision"] for r in trail.query_decisions()], ["c|pipe", "b", "a"])
            self.assertEqual({r["repo_slug"] for r in trail.query_decisions(repo="acme/sample")}, {"acme-sample"})
            self.assertEqual(len(trail.query_decisions(repo="acme-sample")), 2)
            self.assertEqual([r["decision"] for r in trail.query_decisions(phase="implement", workstream="t1")], ["b"])
            self.assertEqual([r["decision"] for r in trail.query_decisions(card_id="t_1")], ["a"])
            self.assertEqual(len(trail.query_decisions(limit=1)), 1)

            payload = trail.trail_payload(workstream="t1", limit=1)
            self.assertEqual(set(payload), {"decisions", "summary", "filters"})
            self.assertEqual(len(payload["decisions"]), 1)
            self.assertEqual(payload["summary"]["total"], 2, "summary is not truncated by limit")
            self.assertEqual(payload["summary"]["by_phase"], {"define": 1, "implement": 1})
            self.assertEqual(payload["summary"]["by_actor"], {"orchestrator": 1, "worker": 1})
            self.assertEqual(payload["filters"], {"workstream": "t1", "repo": None, "phase": None, "card_id": None, "limit": 1})

            rows = trail.query_decisions()
            text = trail.render_trail_text(rows)
            self.assertIn("worker: b -> spawned", text)
            self.assertIn("evidence: head_sha=abc", text)
            md = trail.render_trail_markdown(rows)
            self.assertTrue(md.startswith("## Decision Trail"))
            self.assertIn("c\\|pipe", md)
            self.assertIn("line1 line2", md)
            self.assertEqual(len([ln for ln in md.splitlines() if ln.startswith("| ")]), 4)
            self.assertIn("No decisions", trail.render_trail_text([]))
            self.assertIn("_No decisions recorded._", trail.render_trail_markdown([]))


_COLD_START_CHILD = """
import sys, time
from pathlib import Path
from factonio import trail
db, go, tag = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
while not go.exists():
    time.sleep(0.001)
trail._connect(db_path=db, create=True).close()  # every first writer races the one create-capable open
if tag.endswith("a"):
    ok = trail.record_transition("auto:" + tag, workstream="mp", db_path=db) is not None
else:
    try:
        trail.log_decision("explicit:" + tag, workstream="mp", db_path=db)
        ok = True
    except Exception as exc:
        print(repr(exc), file=sys.stderr)
        ok = False
sys.exit(0 if ok else 3)
"""


class TestConcurrentColdStart(unittest.TestCase):
    """First writers racing on a brand-new trail.db must never lose a decision: each initializes it through the one
    create-capable open (Trail writers themselves append only to an existing store), then appends."""

    STORES = 12
    WRITERS = 12
    ROUNDS = 3

    def test_concurrent_first_writers_threads_persist_every_row(self):
        import threading

        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            failures: list[str] = []
            fail_lock = threading.Lock()
            stores = [home / f"cold-{i}" / "trail.db" for i in range(self.STORES * self.ROUNDS)]

            def writer(db: Path, n: int, barrier: threading.Barrier) -> None:
                barrier.wait()
                tag = f"{db.parent.name}-{n}"
                trail._connect(db_path=db, create=True).close()
                if n % 2:
                    ok = trail.record_transition(f"auto:{tag}", workstream="cold", db_path=db) is not None
                    err = "record_transition dropped the decision"
                else:
                    try:
                        trail.log_decision(f"explicit:{tag}", workstream="cold", db_path=db)
                        ok, err = True, ""
                    except Exception as exc:  # collected and asserted below
                        ok, err = False, repr(exc)
                if not ok:
                    with fail_lock:
                        failures.append(f"{tag}: {err}")

            total = 0
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                for r in range(self.ROUNDS):
                    batch = stores[r * self.STORES : (r + 1) * self.STORES]
                    barrier = threading.Barrier(len(batch) * self.WRITERS)
                    threads = [
                        threading.Thread(target=writer, args=(db, n, barrier))
                        for db in batch
                        for n in range(self.WRITERS)
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=120)
                    total += len(threads)
                gc.collect()

            self.assertEqual(failures, [], f"{len(failures)}/{total} cold-start writes failed")
            for db in stores:
                rows = trail.query_decisions(db_path=db, limit=1000)
                self.assertEqual(len(rows), self.WRITERS, db)
                self.assertEqual(len({r["id"] for r in rows}), self.WRITERS, db)
            leaked = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(leaked, [], [str(w.message) for w in leaked])

    def test_concurrent_first_writers_processes_persist_every_row(self):
        import subprocess
        import time

        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
            go = home / "go"
            stores = [home / f"mp-{i}" / "trail.db" for i in range(4)]
            procs = []
            for db in stores:
                for n in range(6):
                    tag = f"{db.parent.name}-{n}{'a' if n % 2 else 'e'}"
                    procs.append(subprocess.Popen(
                        [sys.executable, "-c", _COLD_START_CHILD, str(db), str(go), tag],
                        env=env, stderr=subprocess.PIPE, text=True,
                    ))
            time.sleep(1.0)
            go.touch()
            results = [(p.wait(timeout=120), p.stderr.read()) for p in procs]
            for p in procs:
                p.stderr.close()
            failed = [r for r in results if r[0] != 0]
            self.assertEqual(failed, [], f"{len(failed)}/{len(procs)} cross-process cold-start writes failed")
            for db in stores:
                self.assertEqual(len(trail.query_decisions(db_path=db, limit=1000)), 6, db)

    def test_corrupt_store_fails_fast_without_retry(self):
        import time

        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = home / "bad" / "trail.db"
            db.parent.mkdir(parents=True)
            db.write_bytes(b"this is not a sqlite database" * 64)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                started = time.monotonic()
                with self.assertRaises(sqlite3.DatabaseError):
                    trail.log_decision("x", db_path=db)
                elapsed = time.monotonic() - started
                self.assertIsNone(trail.record_transition("y", db_path=db))
                gc.collect()
            self.assertLess(elapsed, 1.0)
            leaked = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(leaked, [], [str(w.message) for w in leaked])


class TestAutomaticTransitions(unittest.TestCase):
    def test_orchestrator_transitions_and_escape_gap_analysis(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio import trail
        from factonio.orchestrator import (
            spawn_design_card,
            spawn_build_card,
            spawn_verification_pair,
            start_workstream,
        )

        with isolated_hermes_home(stores=True) as home:
            _register_repo(home)
            plain = start_workstream("acme/sample", "Add caching", mode="feature", issue_number=5)
            with connect_closing() as conn:
                plain_task = kb.get_task(conn, plain["task_id"])
            assert plain_task is not None
            plain_body = plain_task.body or ""
            self.assertNotIn("Verification Gap Analysis", plain_body)

            started = start_workstream(
                "acme/sample", "Duplicate webhooks double-credit", mode="bug", issue_number=18,
                escaped_from="t_verify9",
            )
            with connect_closing() as conn:
                escape_task = kb.get_task(conn, started["task_id"])
            assert escape_task is not None
            body = escape_task.body or ""
            self.assertIn("## Verification Gap Analysis (required)", body)
            self.assertIn("`t_verify9`", body)
            self.assertIn("Architecture -> Types -> Lint/CI check naming the fix -> Behavioral test -> Skill text last", body)
            self.assertIn("analyzes BOTH independent verification lanes", body)
            self.assertIn("naming a single gate, or CI alone, is not sufficient", body)
            self.assertIn("1. Why Code Check missed the bug", body)
            self.assertIn("2. Why Behavior Check missed the bug", body)
            self.assertIn("fails against the original escaped failure before the fix", body)
            self.assertNotIn("Names the gate that should have caught it", body)
            workstream = started["workstream"]

            design = spawn_design_card("acme/sample", workstream, provider="hermes", parents=[started["task_id"]])
            impl = spawn_build_card("acme/sample", workstream, "Idempotency keys", "Dedupe by delivery id")
            ver = spawn_verification_pair("acme/sample", workstream, 21, impl_card_id=impl["task_id"], head_sha="abc1234def",
                                          pr_gate_fn=lambda repo, pr, **kw: {"ok": True, "base_branch": "main"})
            spawn_design_card("acme/sample", workstream, provider="off")

            rows = list(reversed(trail.query_decisions(workstream=workstream)))
            self.assertEqual(
                [(r["decision"], r["phase"]) for r in rows],
                [
                    ("start_workstream", "define"),
                    ("escaped_regression", "escape"),
                    ("spawn_design", "design"),
                    ("spawn_build", "build"),
                    ("spawn_verify", "verify"),
                    ("skip_design", "design"),
                ],
            )
            self.assertTrue(all(r["repo_slug"] == "acme-sample" for r in rows))
            self.assertEqual(rows[0]["card_id"], started["task_id"])
            self.assertEqual(rows[1]["evidence"]["escaped_from"], "t_verify9")
            self.assertEqual(rows[2]["card_id"], design["task_id"])
            self.assertEqual(rows[3]["card_id"], impl["task_id"])
            self.assertEqual(rows[4]["card_id"], impl["task_id"])
            self.assertEqual(rows[4]["evidence"]["pr_number"], 21)
            self.assertEqual(rows[4]["evidence"]["verify_code_task_id"], ver["verify_code_task_id"])
            self.assertEqual(rows[5]["result"], "skipped")
            self.assertEqual(len(trail.query_decisions(workstream=plain["workstream"])), 1)

    def test_a_start_whose_trail_entry_fails_creates_no_card(self):  # #476: the entry precedes the first Card
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register_repo(home)
            with mock.patch("factonio.trail.log_decision_once", side_effect=sqlite3.OperationalError("disk I/O error")):
                with self.assertRaisesRegex(StateUnknown, "disk I/O error"):  # a structured refusal, never raw
                    start_workstream("acme/sample", "Never recorded", mode="quick")
            with contextlib.closing(sqlite3.connect(home / "kanban.db")) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_pr_gate_and_merge_tools_record_outcomes(self):
        from factonio import trail

        # Trail rows are recorded by the domain functions, so mock only the real `gh` boundary.
        head = "a" * 40
        gate_blocked = _gh_pr_fixture(head_sha=head, passed=["lint"], failed=["CI check failed: unit"])
        green = _gh_pr_fixture(head_sha=head, passed=["lint", "unit"], failed=[])

        with isolated_hermes_home(stores=True) as home, _no_worker_env():
            _register_repo(home)
            (home / "dev" / "sample" / ".git").rmdir()  # no readable checkout: the pinned formal_spec gate is skipped
            tools = _tools()
            with mock.patch("factonio.repos._run_gh", _FakeGh(gate_blocked)):
                out = json.loads(tools["factonio_change_gate"]["handler"](
                    {"repo": "acme/sample", "change_id": 21, "workstream": "acme-sample-i18", "card_id": "t_impl"}))
            self.assertEqual(out["blocker_category"], "ci_failed")
            with mock.patch("factonio.repos._run_gh", _FakeGh(gate_blocked)), auto_policy_gate():
                tools["factonio_land_change"]["handler"](
                    {"repo": "acme/sample", "change_id": 21, "expected_head_sha": "b" * 40, "workstream": "acme-sample-i18"})
            with mock.patch("factonio.repos._run_gh", _FakeGh(green)), auto_policy_gate():
                with mock.patch.dict(os.environ, {"HERMES_TENANT": "acme-sample-i18"}):
                    tools["factonio_land_change"]["handler"]({"repo": "acme/sample", "change_id": 21,
                                                           "expected_head_sha": head, "card_id": "t_w"})

            rows = list(reversed(trail.query_decisions(workstream="acme-sample-i18")))
            self.assertEqual([(r["decision"], r["phase"], r["result"]) for r in rows], [
                ("change_gate", "gate", "blocked"),
                ("land_change", "merge", "refused"),
                ("land_change", "merge", "merged"),
            ])
            gate_row = rows[0]
            self.assertEqual(gate_row["repo_slug"], "acme-sample")
            self.assertEqual(gate_row["card_id"], "t_impl")
            self.assertIn("CI check failed", gate_row["why"])
            self.assertEqual(
                (gate_row["evidence"]["checks_failed"], gate_row["evidence"]["blocker_category"]), (1, "ci_failed")
            )
            self.assertIn("HEAD mismatch", rows[1]["why"])
            self.assertEqual(rows[1]["evidence"]["expected_head_sha"], "b" * 40)
            self.assertEqual((rows[2]["actor"], rows[2]["card_id"]), ("orchestrator", "t_w"))


def _gh_pr_fixture(*, head_sha: str, passed: list[str], failed: list[str]) -> dict[str, Any]:
    """GraphQL `pullRequest` node for PR #21 with the given completed check runs."""
    contexts = [{"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": "SUCCESS"} for n in passed]
    contexts += [{"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": "FAILURE"} for n in failed]
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
    return {
        "number": 21, "url": "https://github.com/acme/sample/pull/21", "title": "Add retries", "state": "OPEN",
        "isDraft": False, "headRefName": "feat/retries", "headRefOid": head_sha, "baseRefName": "main",
        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
        "reviewThreads": {**page, "nodes": []},
        "commits": {"nodes": [{"commit": {"oid": head_sha, "statusCheckRollup": {
            "state": "FAILURE" if failed else "SUCCESS", "contexts": {**page, "nodes": contexts},
        }}}]},
    }


class _FakeGh:
    """Stand-in for `factonio.repos._run_gh`: serves the gate query, `pr merge`, and a MERGED readback."""

    def __init__(self, pr: dict[str, Any]) -> None:
        self.pr = pr

    def __call__(self, args: list[str], **kwargs: Any):
        import subprocess

        if args[:2] == ["api", "graphql"]:
            out = {"data": {"repository": {"pullRequest": self.pr, "defaultBranchRef": {"name": "main"}}}}
        elif args[:2] == ["pr", "merge"]:
            out = None
        elif args[:2] == ["pr", "view"]:
            out = {"state": "MERGED", "mergedAt": "2026-11-28T12:00:00Z", "baseRefName": "main"}
        else:
            raise AssertionError(f"unexpected gh call {args}")
        return subprocess.CompletedProcess(args=["gh", *args], returncode=0, stdout=json.dumps(out) if out else "")


class TestLogDecisionTool(unittest.TestCase):
    def test_registered_and_declared_in_manifest(self):
        import hermes_yaml as yaml

        tools = _tools()
        self.assertIn("factonio_log_decision", tools)
        schema = tools["factonio_log_decision"]["schema"]
        self.assertEqual(schema["parameters"]["required"], ["decision", "why"])
        self.assertIn("supersedes_id", schema["parameters"]["properties"])
        manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual(sorted(manifest["provides_tools"]), sorted(tools))

    def test_tool_logs_supersedes_and_validates(self):
        from factonio import trail

        with isolated_hermes_home(stores=True), _no_worker_env():
            handler = _tools()["factonio_log_decision"]["handler"]
            first = json.loads(handler({
                "decision": "attack_the_premise", "why": "Both fixes assumed network access", "phase": "implement",
                "workstream": "t1", "card_id": "t_9", "evidence": {"probe": "curl -I https://x", "exit_code": 6},
                "result": "premise_false",
            }))
            self.assertTrue(first["ok"], first)
            row = first["decision"]
            self.assertEqual((row["actor"], row["evidence"]["exit_code"]), ("orchestrator", 6))

            second = json.loads(handler({
                "decision": "attack_the_premise", "why": "Probe was run on the wrong base",
                "supersedes_id": row["id"], "evidence": json.dumps({"base": "main"}),
            }))
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["decision"]["evidence"], {"base": "main"})

            bad = json.loads(handler({"decision": "x", "why": "y", "supersedes_id": "d_nope"}))
            self.assertFalse(bad["ok"])
            self.assertIn("does not reference", bad["error"])

            with mock.patch.dict(os.environ, {"HERMES_TENANT": "t-env", "HERMES_KANBAN_TASK": "t_card"}):
                env_row = json.loads(handler({"decision": "countersign", "why": "both verdicts pass"}))["decision"]
            self.assertEqual((env_row["workstream"], env_row["card_id"], env_row["actor"]), ("t-env", "t_card", "worker"))
            self.assertTrue(next(r for r in trail.query_decisions(workstream="t1"))["is_superseded"])


class TestReservedDecisionsAndRuntimeActor(unittest.TestCase):
    def test_reserved_system_decisions_are_case_insensitive_and_human_decisions_pass(self):
        from factonio import trail

        self.assertEqual(trail.RESERVED_SYSTEM_DECISIONS, frozenset({
            "deterministic_verify", "phase_3a", "mechanical_verify", "spawn_verify", "verify_panel", "pause_workstream",
            "verify_panel_consensus", "land_change", "publish_change", "change_gate", "restack_change", "close_change",
            "merge_pr", "publish_pr", "pr_gate", "restack_pr", "close_pr", "intervention_request", "blocker_recheck",
            "close_workstream", "archive_workstream", "start_workstream", "resume_workstream", "escaped_regression", "spawn_implement",
            "spawn_build", "spawn_design", "skip_design", "spawn_arena", "spawn_arena_judge", "evaluate_arena", "harness_approval",
            "harness_audit", "harness_migrate", "bootstrap_verify", "update_repo", "issue_intake_triage", "issue_intake_verify_fix",
            "skill_eval", "countersign_rejection", "countersign_specialist", "update_specialist_policy", "journey_contract_acceptance", "role_drift", "retry_limit_decision", "spawn_assessment", "spawn_amendment",
            "workstream_board"}))
        for name in ("land_change", "LAND_CHANGE", " Spawn_Verify ", "phase_3a\t", "spawn_build", " Spawn_Build ",
                     "spawn_implement", "SPAWN_IMPLEMENT", "merge_pr", " Close_PR ", "countersign_rejection", " Countersign_Specialist ",
                     " Countersign_Rejection\n", "COUNTERSIGN_REJECTION", " Intervention_Request ", "BLOCKER_RECHECK"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "reserved"):
                trail.validate_user_decision(name)
        for name in ("pivot", "fork", "merge_countersign", "override", "note", "arena_synthesis", "harness_drift",
                     "merge_pr_note", "countersign", "countersign override", "countersign_rejection_note"):
            self.assertEqual(trail.validate_user_decision(name), name)
        with self.assertRaises(ValueError):
            trail.validate_user_decision(None)  # non-strings fail closed
        with isolated_hermes_home(stores=True):
            self.assertEqual(trail.log_decision("land_change", why="system path")["decision"], "land_change")
            with self.assertRaisesRegex(ValueError, "reserved"):
                trail.log_decision("Land_Change", why="forged", reject_reserved=True)
            for system in ("spawn_build", "spawn_implement"):
                sys_id = trail.log_decision(system, phase="build", why="system path")["id"]
                for kwargs in ({"decision": system}, {"decision": "note", "supersedes_id": sys_id}):
                    with self.subTest(system=system, kwargs=kwargs), self.assertRaisesRegex(ValueError, "reserved"):
                        trail.log_decision(**kwargs, why="forged", reject_reserved=True)
            self.assertEqual(len(trail.query_decisions()), 3)

    def test_tool_refuses_reserved_names_and_caller_actor_and_scrubs_the_barrier(self):
        from factonio import trail

        with isolated_hermes_home(stores=True), _no_worker_env():
            handler = _tools()["factonio_log_decision"]["handler"]
            self.assertNotIn("actor", _tools()["factonio_log_decision"]["schema"]["parameters"]["properties"])
            for args in ({"decision": "Land_Change", "why": "x"}, {"decision": "deterministic_verify", "why": "x"},
                         {"decision": " Countersign_Rejection ", "why": "x"},
                         {"decision": "note", "why": "x", "actor": "human"},
                         {"decision": "note", "why": "x", "actor": "orchestrator"}):
                with self.subTest(args=args):
                    out = json.loads(handler(args))
                    self.assertFalse(out["ok"], out)
            self.assertEqual(trail.query_decisions(), [])
            row = json.loads(handler({"decision": "note", "why": "see holdout/s1.md", "result": "hold-out ok",
                                      "evidence": {"holdout_dir": "/x", "note": "HOLDOUT", "n": 1}}))["decision"]
            self.assertEqual((row["actor"], row["why"], row["result"], row["evidence"]),
                             ("orchestrator", "[redacted]", "[redacted]", {"note": "[redacted]", "n": 1}))
            with mock.patch.dict(os.environ, {"HERMES_PROFILE": "factonio"}):
                self.assertEqual(json.loads(handler({"decision": "note", "why": "w"}))["decision"]["actor"], "worker")

    def test_public_corrections_never_supersede_reserved_system_rows(self):
        from factonio import trail

        with isolated_hermes_home(stores=True), _no_worker_env():
            system = trail.log_decision("spawn_verify", phase="verify", why="system", evidence={"pr_number": 7})
            user = trail.log_decision("pivot", why="user", reject_reserved=True)
            for decision in ("note", "pivot", "fork"):
                with self.subTest(decision=decision), self.assertRaisesRegex(ValueError, "reserved"):
                    trail.log_decision(decision, why="hide it", supersedes_id=system["id"], reject_reserved=True)
            out = json.loads(_tools()["factonio_log_decision"]["handler"](
                {"decision": "note", "why": "hide it", "supersedes_id": system["id"]}))
            self.assertFalse(out["ok"], out)
            self.assertFalse(trail.get_decision(system["id"])["is_superseded"])
            self.assertEqual(len(trail.query_decisions()), 2)
            fixed = trail.log_decision("note", why="fix", supersedes_id=user["id"], reject_reserved=True)
            self.assertEqual(fixed["supersedes_id"], user["id"])
            internal = trail.log_decision("spawn_verify", why="re-spawn", supersedes_id=system["id"])
            self.assertTrue(trail.get_decision(system["id"])["is_superseded"], internal)

    def test_repo_and_phase_are_scrubbed_before_persistence(self):
        from factonio import trail

        with isolated_hermes_home(stores=True), _no_worker_env():
            row = trail.log_decision("note", why="w", repo_slug="acme/holdout-x", phase="holdout/s1.md",
                                     reject_reserved=True)
            self.assertEqual((row["repo_slug"], row["phase"]), ("[redacted]", "[redacted]"))
            with contextlib.closing(sqlite3.connect(trail.trail_db_path())) as conn:
                stored = conn.execute("SELECT repo_slug, phase FROM decisions WHERE id = ?", (row["id"],)).fetchone()
            self.assertEqual(stored, ("[redacted]", "[redacted]"))
            clean = trail.log_decision("note", why="w", repo_slug="acme/sample", phase="implement")
            self.assertEqual((clean["repo_slug"], clean["phase"]), ("acme/sample", "implement"))


class TestTrailCliAndApi(unittest.TestCase):
    def _cli(self):
        from factonio.entrypoints.commands import register_cli

        ctx = _FakeCtx()
        register_cli(ctx, PLUGIN_ROOT)
        entry = ctx.cli["factonio"]
        parser = argparse.ArgumentParser(prog="hermes factonio")
        entry["setup_fn"](parser)

        def run(*argv: str) -> tuple[int, str]:
            out = io.StringIO()
            code = 0
            with contextlib.redirect_stdout(out):
                try:
                    entry["handler_fn"](parser.parse_args(list(argv)))
                except SystemExit as exc:
                    code = int(exc.code or 0)
            return code, out.getvalue()

        return run

    def _seed(self) -> dict[str, Any]:
        from factonio import trail

        a = trail.log_decision("spawn_verify", workstream="acme-api-i42", repo_slug="acme-api", phase="verify",
                               card_id="t_abc123", why="PR #42 opened at abc1234",
                               evidence={"pr_number": 42, "head_sha": "abc1234"}, result="spawned")
        trail.log_decision("change_gate", workstream="acme-api-i42", repo_slug="acme-api", phase="gate", result="blocked")
        trail.log_decision("spawn_verify", workstream="acme-api-i42", repo_slug="acme-api", phase="verify",
                           card_id="t_abc123", why="re-verify after rebase", supersedes_id=a["id"])
        trail.log_decision("start_workstream", workstream="other-i1", repo_slug="other", phase="define")
        return a

    def test_cli_trail_text_markdown_json(self):
        with isolated_hermes_home(stores=True):
            run = self._cli()
            code, out = run("trail")
            self.assertEqual(code, 0)
            self.assertIn("total=0", out)

            first = self._seed()
            code, out = run("trail", "--workstream", "acme-api-i42")
            self.assertEqual(code, 0)
            self.assertIn("total=3 active=2 superseded=1", out)
            self.assertIn("superseded by", out)
            self.assertNotIn("other-i1", out)

            code, out = run("trail", "--phase", "verify", "--card", "t_abc123", "--markdown")
            self.assertEqual(code, 0)
            self.assertIn("## Decision Trail", out)
            self.assertIn("~~spawn_verify~~", out)
            self.assertIn(f"supersedes {first['id']}", out)

            for argv in (("trail", "--repo", "acme-api", "--limit", "2", "--json"), ("--json", "trail", "--repo", "acme-api", "--limit", "2")):
                code, out = run(*argv)
                self.assertEqual(code, 0)
                data = json.loads(out)
                self.assertEqual(len(data["decisions"]), 2)
                self.assertEqual(data["summary"]["total"], 3)
                self.assertEqual(data["filters"]["repo"], "acme-api")
                self.assertEqual(data["filters"]["limit"], 2)

    def test_get_decision_and_single_decision_api(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            self.assertIsNone(trail.get_decision("d_000000000000"))
            client = _api_client("factonio_test_plugin_api_trail_one")
            self.assertEqual(client.get("/api/plugins/factonio/trail/d_000000000000").status_code, 404)

            first = self._seed()
            correction = next(d for d in trail.query_decisions(limit=10) if d["supersedes_id"] == first["id"])
            row = trail.get_decision(first["id"])
            self.assertEqual(row["id"], first["id"])
            self.assertEqual(row["evidence"], {"head_sha": "abc1234", "pr_number": 42})
            self.assertEqual(row["superseded_by"], [correction["id"]])
            self.assertTrue(row["is_superseded"])
            self.assertEqual(trail.get_decision(correction["id"])["supersedes_id"], first["id"])
            self.assertFalse(trail.get_decision(correction["id"])["is_superseded"])
            self.assertIsNone(trail.get_decision("d_missing"))
            self.assertIsNone(trail.get_decision(""))
            other_db = home / "other-trail.db"
            self.assertIsNone(trail.get_decision(first["id"], db_path=other_db))
            self.assertFalse(other_db.exists())

            resp = client.get(f"/api/plugins/factonio/trail/{first['id']}")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(set(resp.json()), {"decision"})
            api_row = resp.json()["decision"]
            self.assertEqual(api_row, row)
            self.assertEqual(
                list(api_row),
                ["id", "ts", "workstream", "repo_slug", "phase", "card_id", "actor", "decision", "why", "evidence",
                 "result", "supersedes_id", "superseded_by", "is_superseded"],
            )
            missing = client.get("/api/plugins/factonio/trail/d_missing")
            self.assertEqual(missing.status_code, 404)
            self.assertIn("d_missing", missing.json()["detail"])
            # The list route and its exact filters contract are untouched by the single-row route.
            listing = client.get("/api/plugins/factonio/trail").json()
            self.assertEqual(set(listing), {"decisions", "summary", "filters", "workstream_names"})
            self.assertEqual(listing["workstream_names"], {})
            self.assertEqual(listing["filters"], {"workstream": None, "repo": None, "phase": None, "card_id": None, "limit": 100})

    def test_trail_api_contract_and_metrics_summary(self):
        with isolated_hermes_home(stores=True):
            client = _api_client("factonio_test_plugin_api_trail")
            empty = client.get("/api/plugins/factonio/trail").json()
            self.assertEqual(empty["decisions"], [])
            self.assertEqual(empty["filters"], {"workstream": None, "repo": None, "phase": None, "card_id": None, "limit": 100})
            self.assertEqual(empty["summary"]["total"], 0)
            m_empty = client.get("/api/plugins/factonio/metrics").json()
            self.assertEqual(
                m_empty["trail"],
                {"decision_count": 0, "active_count": 0, "superseded_count": 0, "by_workstream": {}, "by_phase": {}},
            )

            first = self._seed()
            resp = client.get("/api/plugins/factonio/trail", params={"workstream": "acme-api-i42", "phase": "verify"})
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(set(body), {"decisions", "summary", "filters", "workstream_names"})
            row = next(d for d in body["decisions"] if d["id"] == first["id"])
            self.assertEqual(
                list(row),
                ["id", "ts", "workstream", "repo_slug", "phase", "card_id", "actor", "decision", "why", "evidence",
                 "result", "supersedes_id", "superseded_by", "is_superseded"],
            )
            self.assertEqual(row["evidence"], {"head_sha": "abc1234", "pr_number": 42})
            self.assertTrue(row["is_superseded"])
            self.assertEqual(len(row["superseded_by"]), 1)
            self.assertEqual(
                {k: body["summary"][k] for k in ("total", "active", "superseded", "by_phase", "by_actor", "by_workstream")},
                {"total": 2, "active": 1, "superseded": 1, "by_phase": {"verify": 2},
                 "by_actor": {"orchestrator": 2}, "by_workstream": {"acme-api-i42": 2}},
            )
            self.assertTrue(body["summary"]["latest_ts"].endswith("Z"))
            self.assertEqual(body["filters"]["phase"], "verify")

            by_card = client.get("/api/plugins/factonio/trail?card_id=t_abc123&limit=1").json()
            self.assertEqual((len(by_card["decisions"]), by_card["summary"]["total"]), (1, 2))
            self.assertEqual(client.get("/api/plugins/factonio/trail?limit=0").status_code, 422)

            metrics = client.get("/api/plugins/factonio/metrics?range=30d").json()
            for key in ("range", "workstream", "totals", "phases", "verification", "rework", "escapes"):
                self.assertIn(key, metrics)
            self.assertEqual(
                metrics["trail"],
                {"decision_count": 4, "active_count": 3, "superseded_count": 1,
                 "by_workstream": {"acme-api-i42": 3, "other-i1": 1},
                 "by_phase": {"define": 1, "gate": 1, "verify": 2}},
            )
            scoped = client.get("/api/plugins/factonio/metrics?workstream=other-i1").json()["trail"]
            self.assertEqual((scoped["decision_count"], scoped["by_workstream"]), (1, {"other-i1": 1}))
            cards = client.get("/api/plugins/factonio/cards").json()
            self.assertEqual(set(cards), {"cards", "counts", "workstreams", "arenas"})

    def test_unreadable_trail_db_does_not_break_metrics(self):
        from factonio import trail
        from factonio.metrics import compute_metrics

        with isolated_hermes_home(stores=True) as home:
            path = trail.trail_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"this is not a sqlite database" * 64)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                metrics = compute_metrics(home / "kanban.db")
                gc.collect()
            leaked = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(leaked, [], [str(w.message) for w in leaked])
            self.assertEqual(metrics["trail"]["decision_count"], 0)
            self.assertIn("totals", metrics)


class TestTrailAudit(unittest.TestCase):
    KEYS = {"ok", "clean", "inspected", "active_inspected", "counts", "findings", "filters"}

    def _kinds(self, audit: dict[str, Any]) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for f in audit["findings"]:
            out.setdefault(f["kind"], set()).add(f["decision_id"])
        return out

    def test_absent_store_is_clean_and_never_created(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            audit = trail.audit_trail_evidence()
            self.assertEqual(set(audit), self.KEYS)
            self.assertTrue(audit["ok"] and audit["clean"])
            self.assertEqual((audit["inspected"], audit["active_inspected"], audit["findings"]), (0, 0, []))
            self.assertEqual(audit["counts"], {k: 0 for k in trail.AUDIT_FINDING_KINDS})
            self.assertFalse(trail.trail_db_path().exists())
            other = home / "elsewhere" / "trail.db"
            self.assertTrue(trail.audit_trail_evidence(db_path=other)["clean"])
            self.assertFalse(other.parent.exists())

    def test_existing_non_file_store_fails_closed_api_and_cli(self):
        from factonio import trail

        run = TestTrailCliAndApi._cli(self)

        def make_dir(p: Path) -> None:
            p.mkdir(parents=True)

        def make_dangling(p: Path) -> None:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.symlink_to(p.parent / "missing-target.db")

        for label, make in (("directory", make_dir), ("dangling symlink", make_dangling)):
            with self.subTest(label), isolated_hermes_home(fresh=True):
                db = trail.trail_db_path()
                make(db)
                audit = trail.audit_trail_evidence()
                self.assertFalse(audit["ok"], audit)
                self.assertFalse(audit["clean"], audit)
                self.assertEqual(set(audit), self.KEYS | {"error"})
                self.assertIn("trail.db unreadable", audit["error"])
                self.assertEqual(audit["findings"], [])
                self.assertFalse(trail.audit_trail_evidence(db_path=db)["clean"])

                code, out = run("trail", "--audit", "--json")
                self.assertEqual(code, 1, out)
                data = json.loads(out)
                self.assertFalse(data["ok"] or data["clean"])
                code, out = run("trail", "--audit")
                self.assertEqual(code, 1, out)
                self.assertIn("Trail audit: ERROR", out)
                self.assertTrue(os.path.lexists(db))
                self.assertFalse(db.is_file())

        with isolated_hermes_home(fresh=True):
            code, out = run("trail", "--audit", "--json")
            self.assertEqual(code, 0, out)
            data = json.loads(out)
            self.assertTrue(data["ok"] and data["clean"])
            self.assertFalse(os.path.lexists(trail.trail_db_path()))

        with isolated_hermes_home() as home:
            trail.log_decision("spawn_verify", workstream="w", phase="verify", card_id="t_v", why="PR opened",
                               evidence={"pr_number": 3}, result="spawned")
            link = home / "linked" / "trail.db"
            link.parent.mkdir()
            link.symlink_to(trail.trail_db_path())
            audit = trail.audit_trail_evidence(db_path=link)
            self.assertTrue(audit["ok"] and audit["clean"], audit)
            self.assertEqual(audit["inspected"], 1)

    def test_each_finding_kind_and_superseded_rows_are_skipped(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            log = trail.log_decision
            good = log("spawn_verify", workstream="w", phase="verify", card_id="t_v", why="PR opened",
                       evidence={"pr_number": 7, "head_sha": "abc"}, result="spawned")
            blank = log("note", workstream="w", phase="implement", card_id="t_i", why="", evidence={"files": ["a.py"]})
            nulls = log("note", workstream="w", phase="define", card_id="t_d", why="scoped", evidence={"x": None, "y": ""})
            weak = log("verify_verdict", workstream="w", phase="verify-diff", card_id="t_v", why="looked fine",
                       evidence={"notes": "lgtm"}, result="spawned")
            override = log("countersign override", workstream="w", phase="gate", card_id="t_g", why="human ok",
                           evidence={"approver": "alice"})
            loosen = log("relax ci", workstream="w", phase="implement", card_id="t_l", why="Skip test for flaky suite",
                         evidence={"files": ["ci.yml"]})
            flagged_ev = log("land_change", workstream="w", phase="merge", card_id="t_m", why="stacked tip",
                             evidence={"pr_number": 9, "allow_stacked_merge": True}, result="merged")
            unflagged_ev = log("land_change", workstream="w", phase="merge", card_id="t_m2", why="bottom of stack",
                               evidence={"pr_number": 8, "allow_stacked_merge": False}, result="merged")
            # A weak row corrected by a well-evidenced superseding row is not reported.
            old = log("verify_verdict", workstream="w", phase="verify", card_id="t_s", why="", evidence={})
            fixed = log("verify_verdict", workstream="w", phase="verify", card_id="t_s", why="re-ran suite",
                        evidence={"tests_run": 12, "verdict": "pass"}, result="pass", supersedes_id=old["id"])

            audit = trail.audit_trail_evidence(workstream="w")
            kinds = self._kinds(audit)
            self.assertEqual(kinds["missing_evidence"], {blank["id"], nulls["id"]})
            self.assertEqual(kinds["weak_evidence"], {weak["id"], override["id"]})
            self.assertEqual(kinds["gate_loosening"], {loosen["id"], flagged_ev["id"]})
            self.assertNotIn("unclosed_escalation", kinds)
            flagged = {f["decision_id"] for f in audit["findings"]}
            for clean_row in (good, unflagged_ev, old, fixed):
                self.assertNotIn(clean_row["id"], flagged)
            self.assertEqual((audit["inspected"], audit["active_inspected"]), (10, 9))
            self.assertEqual(
                audit["counts"],
                {"missing_evidence": 2, "weak_evidence": 2, "unclosed_escalation": 0, "gate_loosening": 2},
            )
            self.assertFalse(audit["clean"])
            self.assertTrue(audit["ok"])
            loose = next(f for f in audit["findings"] if f["decision_id"] == loosen["id"])
            self.assertEqual(loose["tokens"], ["skip_test"])
            self.assertEqual((loose["workstream"], loose["phase"], loose["card_id"]), ("w", "implement", "t_l"))

    def test_unclosed_escalations_respect_scope_order_and_phase_filter(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            log = trail.log_decision
            ev = {"pr_number": 1}
            closed = log("verify_verdict", workstream="w", phase="verify", card_id="t_a", why="bug", evidence=ev,
                         result="reject")
            log("land_change", workstream="w", phase="merge", card_id="t_a", why="fixed", evidence=ev, result="merged")
            # A different PR, so the later PR #1 `ready` row cannot close it via PR-scoped closure.
            other_card = log("verify_verdict", workstream="w", phase="verify", card_id="t_b", why="bug",
                             evidence={"pr_number": 2}, result="inconclusive")
            workstream_wide = log("change_gate", workstream="w", phase="gate", why="conflict", evidence=ev, result="blocked")
            log("change_gate", workstream="w", phase="gate", card_id="t_c", why="green", evidence=ev, result="ready")
            # A resolution logged before the escalation does not close it.
            log("change_gate", workstream="x", phase="gate", why="green", evidence=ev, result="ready")
            late = log("harness_init", workstream="x", phase="harness", why="doctor failed", evidence=ev,
                       result="proof_failed")
            escape = log("escaped_regression", workstream="x", phase="escape", card_id="t_fix", why="escaped",
                         evidence={"escaped_from": "t_v", "fix_card_id": "t_fix"}, result="recorded")

            audit = trail.audit_trail_evidence()
            unclosed = self._kinds(audit)["unclosed_escalation"]
            self.assertEqual(unclosed, {other_card["id"], late["id"], escape["id"]})
            self.assertNotIn(closed["id"], unclosed)
            self.assertNotIn(workstream_wide["id"], unclosed)
            # Escape rows also need a verifiable artifact.
            self.assertIn(escape["id"], self._kinds(audit)["weak_evidence"])

            # --phase verify still sees the later `merged` row from the merge phase.
            scoped = trail.audit_trail_evidence(workstream="w", phase="verify")
            self.assertEqual(scoped["inspected"], 2)
            self.assertEqual(self._kinds(scoped)["unclosed_escalation"], {other_card["id"]})
            self.assertEqual(scoped["filters"], {"workstream": "w", "repo": None, "phase": "verify", "card_id": None})

            log("verify_verdict", workstream="w", phase="verify", card_id="t_b", why="fixed", evidence={"pr_number": 2},
                result="pass")
            self.assertTrue(trail.audit_trail_evidence(workstream="w", card_id="t_b")["clean"])

    def test_pr_scoped_escalations_close_across_cards_only_for_the_same_pr(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            log = trail.log_decision
            gate = log("change_gate", workstream="w", phase="gate", card_id="t_verify", why="CI red",
                       evidence={"pr_number": 26, "head_sha": "a" * 40}, result="blocked")
            nested = log("verify_verdict", workstream="w", phase="verify", card_id="t_panel", why="bug",
                         evidence={"gate": {"pr_number": 27}}, result="reject")
            other_pr = log("change_gate", workstream="w", phase="gate", card_id="t_other", why="CI red",
                           evidence={"pr_number": 28}, result="blocked")
            no_pr = log("verify_verdict", workstream="w", phase="verify", card_id="t_nopr", why="bug",
                        evidence={"tests_run": 3}, result="reject")
            cross_workstream = log("change_gate", workstream="v", phase="gate", card_id="t_v", why="CI red",
                               evidence={"pr_number": 26}, result="blocked")
            stale = log("change_gate", workstream="w", phase="gate", card_id="t_stale", why="CI red",
                        evidence={"pr_number": 29}, result="blocked")
            wrong = log("land_change", workstream="w", phase="merge", card_id="t_rebase", why="merged",
                        evidence={"pr_number": 29}, result="merged")
            log("land_change", workstream="w", phase="merge", card_id="t_rebase", why="merged",
                evidence={"pr_number": 29, "head_sha": "b" * 40}, result="blocked", supersedes_id=wrong["id"])

            # Later rebase/merge cards and a workstream-wide row resolve PRs 26/27 (plus a no-PR resolver).
            log("land_change", workstream="w", phase="merge", card_id="t_rebase", why="merged",
                evidence={"pr_number": 26, "head_sha": "c" * 40}, result="merged")
            log("change_gate", workstream="w", phase="gate", why="green", evidence={"pr_number": "27"}, result="ready")
            log("land_change", workstream="w", phase="merge", card_id="t_x", why="merged", evidence={"tests_run": 3},
                result="merged")
            log("land_change", workstream="w", phase="merge", card_id="t_y", why="merged",
                evidence={"pr_number": True}, result="merged")

            unclosed = self._kinds(trail.audit_trail_evidence())["unclosed_escalation"]
            self.assertNotIn(gate["id"], unclosed)
            self.assertNotIn(nested["id"], unclosed)
            # Different PR, no PR (strict card scope), other workstream, superseded resolver: all stay open.
            self.assertEqual(unclosed, {other_pr["id"], no_pr["id"], cross_workstream["id"], stale["id"]})

        # A resolution logged before the escalation never closes it, even for the same PR.
        with isolated_hermes_home(stores=True):
            trail.log_decision("land_change", workstream="w", phase="merge", card_id="t_m", why="merged",
                               evidence={"change_id": 30}, result="merged")
            late = trail.log_decision("change_gate", workstream="w", phase="gate", card_id="t_g", why="CI red",
                                      evidence={"pr_number": 30}, result="blocked")
            self.assertEqual(self._kinds(trail.audit_trail_evidence())["unclosed_escalation"], {late["id"]})

    def test_malformed_pr_numbers_are_treated_as_absent_without_crashing_audit(self):
        from factonio import trail

        for bad in ("²", "9" * 5000, "١٢", " 0 ", "-3"):
            with self.subTest(pr_number=bad[:8]), isolated_hermes_home(stores=True):
                esc = trail.log_decision("change_gate", workstream="w", phase="gate", card_id="t_g", why="CI red",
                                         evidence={"pr_number": bad}, result="blocked")
                trail.log_decision("land_change", workstream="w", phase="merge", card_id="t_m", why="merged",
                                   evidence={"gate": {"change_id": bad}}, result="merged")
                audit = trail.audit_trail_evidence()
                self.assertTrue(audit["ok"])
                self.assertEqual(audit["counts"]["unclosed_escalation"], 1)
                self.assertEqual(self._kinds(audit)["unclosed_escalation"], {esc["id"]})

        # A malformed resolver in an unrelated workstream must not break a scoped audit.
        with isolated_hermes_home(stores=True):
            trail.log_decision("land_change", workstream="w", phase="merge", card_id="t_m", why="merged",
                               evidence={"change_id": "²"}, result="merged")
            esc = trail.log_decision("change_gate", workstream="other", phase="gate", card_id="t_o", why="CI red",
                                     evidence={"pr_number": 5}, result="blocked")
            audit = trail.audit_trail_evidence(workstream="other")
            self.assertTrue(audit["ok"])
            self.assertEqual(self._kinds(audit)["unclosed_escalation"], {esc["id"]})

    def test_non_enacting_rows_flag_only_explicit_override_keys(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            log = trail.log_decision
            quiet = [
                log("start", workstream="w", phase="define", why="Wave 4: harden gate_loosening detection",
                    evidence={"request": "fix gate_loosening and allow_stacked_merge false positives"},
                    result="started"),
                log("spawn_implement", workstream="w", phase="implement", card_id="t_i",
                    why="Implement gate-loosening detector", evidence={"title": "gate_loosening audit",
                                                                     "allow_stacked_merge": False},
                    result="spawned"),
                log("spawn_design", workstream="w", phase="design", card_id="t_d", why="skip test UI",
                    evidence={"title": "design"}, result="spawned"),
                log("spawn_verify", workstream="w", phase="verify", card_id="t_v", why="verify force_merge fix",
                    evidence={"pr_number": 5, "skip_test": "false"}, result="spawned"),
                log("verify_panel_consensus", workstream="w", phase="verify", card_id="t_p",
                    why="Blocked: refused merge still logs allow_stacked_merge=True (gate_loosening)",
                    evidence={"pr_number": 5, "findings": ["allow_stacked_merge hint in why"]}, result="reject"),
                log("land_change", workstream="w", phase="merge", card_id="t_m", why="needs allow_stacked_merge",
                    evidence={"pr_number": 5, "error": "pass allow_stacked_merge=True"}, result="refused"),
            ]
            loud = [
                log("spawn_implement", workstream="w", phase="implement", card_id="t_i2", why="dispatch",
                    evidence={"title": "x", "bypass_gate": True}, result="spawned"),
                log("verify_panel_consensus", workstream="w", phase="verify", card_id="t_p2", why="reject",
                    evidence={"pr_number": 6, "skip-gate": "yes"}, result="reject"),
                log("land_change", workstream="w", phase="merge", card_id="t_m2", why="refused",
                    evidence={"pr_number": 6, "allow_patch_continuity": True}, result="refused"),
                # Enacting rows keep full prose + evidence scanning.
                log("verify_panel_consensus", workstream="w", phase="verify", card_id="t_p3", why="ok to force merge",
                    evidence={"pr_number": 7}, result="pass"),
                log("note", workstream="w", phase="implement", card_id="t_n", why="raise timeout for CI",
                    evidence={"files": ["ci.yml"]}),
                log("land_change", workstream="w", phase="merge", card_id="t_m3", why="continuity",
                    evidence={"pr_number": 8, "allow_patch_continuity": True}, result="merged"),
            ]

            audit = trail.audit_trail_evidence(workstream="w")
            flagged = {f["decision_id"]: f["tokens"] for f in audit["findings"] if f["kind"] == "gate_loosening"}
            self.assertEqual(set(flagged), {r["id"] for r in loud}, flagged)
            for row in quiet:
                self.assertNotIn(row["id"], flagged)
            self.assertEqual(flagged[loud[0]["id"]], ["bypass_gate"])
            self.assertEqual(flagged[loud[1]["id"]], ["skip_gate"])
            self.assertEqual(flagged[loud[2]["id"]], ["allow_patch_continuity"])
            self.assertEqual(flagged[loud[5]["id"]], ["allow_patch_continuity"])

    def test_inspects_every_row_beyond_display_limit_and_is_read_only(self):
        import hashlib

        from factonio import trail

        with isolated_hermes_home(stores=True):
            trail.log_decision("seed", workstream="bulk", phase="define", why="seed", evidence={"files": ["x"]})
            path = trail.trail_db_path()
            total = trail.MAX_LIMIT + 25
            with contextlib.closing(sqlite3.connect(path)) as conn:
                conn.executemany(
                    "INSERT INTO decisions(id, ts, workstream, phase, decision, why, evidence_json)"
                    " VALUES (?, ?, 'bulk', 'define', 'note', '', '{}')",
                    [(f"d_bulk{i:07d}", f"2026-01-01T00:00:00.{i:06d}Z") for i in range(total)],
                )
                conn.commit()
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            audit = trail.audit_trail_evidence(workstream="bulk")
            self.assertEqual(audit["inspected"], total + 1)
            self.assertEqual(audit["counts"]["missing_evidence"], total)
            # Opened mode=ro: the store itself is byte-identical (SQLite may add WAL sidecars only).
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
            self.assertEqual(len(trail.query_decisions(workstream="bulk", limit=trail.MAX_LIMIT)), trail.MAX_LIMIT)

    def test_legacy_tier_pr_gate_rows_read_audit_render_and_recall_without_mutation(self):
        import copy
        import hashlib

        from factonio import trail
        from factonio.repos.pr_gate import resolve_blocker_category, resolve_highest_blocker_category

        legacy_single = {"pr_number": 7, "head_sha": "a" * 40, "blocker_tier": 3,
                         "checks_passed": 1, "checks_failed": 0, "checks_pending": 2}
        legacy_stack = {"stack_pr_numbers": [7, 8], "order": [7, 8], "contiguous_ready_run": [7],
                        "ceiling": {"pr_number": 8, "blocker_tier": 4, "blockers": ["PR is still a draft"]},
                        "highest_blocker_tier": 4}
        legacy_ready = {"stack_pr_numbers": [7, 8], "order": [7, 8], "contiguous_ready_run": [7, 8],
                        "ceiling": None, "highest_blocker_tier": None}
        with isolated_hermes_home(stores=True):
            for evidence, why, result in ((legacy_single, "Pending checks: ci", "blocked"),
                                          (legacy_stack, "next_action=human_gate", "blocked"),
                                          (legacy_ready, "All stacked PRs clear every merge gate tier", "ready")):
                trail.log_decision("change_gate", workstream="legacy", repo_slug="acme-sample", phase="gate",
                                   why=why, evidence=evidence, result=result)
            path = trail.trail_db_path()
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            rows = trail.query_decisions(workstream="legacy")[1:]
            self.assertEqual([r["evidence"] for r in rows], [legacy_stack, legacy_single], "raw provenance as stored")
            audit = trail.audit_trail_evidence(workstream="legacy")
            self.assertTrue(audit["ok"] and audit["clean"], audit["findings"])
            self.assertEqual(audit["inspected"], 3)
            self.assertIn("blocker_tier=3", trail.render_trail_text(rows))
            self.assertTrue(trail.render_trail_markdown(rows).startswith("## Decision Trail"))
            recall = trail.recall_decisions(repo="acme-sample", query="pending checks")
            self.assertTrue(recall["ok"])
            self.assertEqual(recall["scanned"], 3)
            snapshot = copy.deepcopy(rows)
            self.assertEqual(resolve_blocker_category(rows[1]["evidence"]), "ci_pending")
            self.assertEqual(resolve_highest_blocker_category(rows[0]["evidence"]), "human_approval")
            self.assertIsNone(resolve_highest_blocker_category(legacy_ready))
            self.assertEqual(resolve_blocker_category(rows[0]["evidence"]["ceiling"]), "human_approval")
            self.assertEqual(rows, snapshot, "resolvers never mutate evidence")
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before, "reads never mutate trail.db")

    def test_blocker_category_resolvers_cover_canonical_legacy_and_unknown(self):
        from factonio.repos.pr_gate import BLOCKER_CATEGORIES, resolve_blocker_category, resolve_highest_blocker_category

        for cat in BLOCKER_CATEGORIES:
            self.assertEqual(resolve_blocker_category({"blocker_category": cat, "blocker_tier": 1}), cat)
            self.assertEqual(resolve_highest_blocker_category({"highest_blocker_category": cat}), cat)
        for tier, cat in ((1, "conflicts"), (2, "review_threads"), (3, "ci_failed"), (4, "human_approval")):
            self.assertEqual(resolve_blocker_category({"blocker_tier": tier}), cat)
            self.assertEqual(resolve_highest_blocker_category({"highest_blocker_tier": tier}), cat)
        for key, cat in (("tier_1", "conflicts"), ("tier_2", "review_threads"), ("tier_3_failed", "ci_failed"),
                         ("tier_4", "human_approval"), ("tier_3_pending", "ci_pending")):
            self.assertEqual(resolve_highest_blocker_category({"highest_blocker_tier": key}), cat)
            self.assertEqual(resolve_blocker_category({"blocker_tier": key}), cat)
        # Explicit legacy string labels win over check counts; only the raw integer 3 is disambiguated.
        self.assertEqual(resolve_blocker_category(
            {"blocker_tier": "tier_3_failed", "checks_failed": 0, "checks_pending": 2}), "ci_failed")
        self.assertEqual(resolve_blocker_category(
            {"blocker_tier": "tier_3_pending", "checks_failed": 2, "checks_pending": 0}), "ci_pending")
        self.assertEqual(resolve_highest_blocker_category(
            {"highest_blocker_tier": "tier_3_failed", "checks_failed": 0, "checks_pending": 2}), "ci_failed")
        pending = {"blocker_tier": 3, "checks_failed": 0, "checks_pending": 2}
        self.assertEqual(resolve_blocker_category(pending), "ci_pending")
        self.assertEqual(resolve_blocker_category({**pending, "checks_failed": 1}), "ci_failed")
        self.assertEqual(resolve_blocker_category({**pending, "checks_pending": 0}), "ci_failed")
        self.assertEqual(resolve_blocker_category({**pending, "checks_pending": True}), "ci_failed")
        self.assertIsNone(resolve_blocker_category({**pending, "blocker_tier": 3.0}))
        for bad in ({}, {"blocker_tier": None}, {"blocker_tier": True}, {"blocker_tier": 0}, {"blocker_tier": 5},
                    {"blocker_tier": 3.0}, {"blocker_tier": "3"}, {"blocker_category": "tier_1"},
                    {"blocker_category": ["conflicts"]}):
            self.assertIsNone(resolve_blocker_category(bad), bad)
        for bad in ({}, {"highest_blocker_tier": False}, {"highest_blocker_tier": "tier_5"},
                    {"highest_blocker_category": "CONFLICTS"}):
            self.assertIsNone(resolve_highest_blocker_category(bad), bad)

    def test_unreadable_store_reports_error_not_clean(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            path = trail.trail_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"this is not a sqlite database" * 64)
            audit = trail.audit_trail_evidence()
            self.assertFalse(audit["ok"])
            self.assertFalse(audit["clean"])
            self.assertIn("trail.db unreadable", audit["error"])
            self.assertIn("ERROR", trail.render_trail_audit_text(audit))
            self.assertIn("**Error:**", trail.render_trail_audit_markdown(audit))

    def test_renderers(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            clean = trail.audit_trail_evidence()
            self.assertTrue(trail.render_trail_audit_text(clean).startswith("Trail audit: CLEAN"))
            md = trail.render_trail_audit_markdown(clean)
            self.assertTrue(md.startswith("## Trail Audit\n"))
            self.assertIn("**Clean:** no findings", md)
            self.assertIn("| gate_loosening | 0 |", md)

            row = trail.log_decision("force-merge | now", workstream="w", phase="merge", card_id="t_m", why="")
            audit = trail.audit_trail_evidence()
            text = trail.render_trail_audit_text(audit)
            self.assertIn("ATTENTION - 3 finding(s)", text)
            self.assertIn(f"! gate_loosening {row['id']}", text)
            md = trail.render_trail_audit_markdown(audit)
            self.assertIn("**Attention:** 3 finding(s)", md)
            self.assertIn("force-merge \\| now", md)
            self.assertIn("`t_m`", md)

    def test_cli_trail_audit_exit_codes_and_formats(self):
        run = TestTrailCliAndApi._cli(self)
        from factonio import trail

        with isolated_hermes_home(stores=True):
            code, out = run("trail", "--audit")
            self.assertEqual(code, 0)
            self.assertIn("Trail audit: CLEAN", out)

            trail.log_decision("spawn_verify", workstream="good", phase="verify", card_id="t_ok", why="PR opened",
                               evidence={"pr_number": 3}, result="spawned")
            bad = trail.log_decision("verify_verdict", workstream="bad", phase="verify", card_id="t_bad",
                                     why="", evidence={}, result="reject")
            code, out = run("trail", "--audit", "--workstream", "good")
            self.assertEqual(code, 0, out)

            code, out = run("trail", "--audit")
            self.assertEqual(code, 1)
            self.assertIn("ATTENTION", out)
            self.assertIn(bad["id"], out)

            for argv in (("trail", "--audit", "--card", "t_bad", "--json"),
                         ("--json", "trail", "--audit", "--phase", "verify", "--repo", "", "--card", "t_bad")):
                code, out = run(*argv)
                self.assertEqual(code, 1)
                data = json.loads(out)
                self.assertEqual(set(data), self.KEYS)
                self.assertEqual(data["filters"]["card_id"], "t_bad")
                self.assertEqual(
                    data["counts"],
                    {"missing_evidence": 1, "weak_evidence": 1, "unclosed_escalation": 1, "gate_loosening": 0},
                )

            code, out = run("trail", "--audit", "--markdown", "--workstream", "bad")
            self.assertEqual(code, 1)
            self.assertTrue(out.startswith("## Trail Audit"))
            self.assertIn("`unclosed_escalation`", out)


class TestRetroAndSkills(unittest.TestCase):
    def test_retro_prompt_mines_trail_and_applies_correct_ladder(self):
        from factonio import RETRO_BLUEPRINT_PROMPT as prompt

        self.assertIn("factonio_status", prompt)
        self.assertIn("trail.db", prompt)
        self.assertIn("hermes factonio trail --json", prompt)
        self.assertIn(">= 2 occurrences", prompt)
        self.assertIn(
            "Architecture (make it unrepresentable) -> Types -> Lint/CI check whose failure message names the fix "
            "-> Behavioral test -> Skill text last",
            prompt,
        )
        self.assertIn("MUST be shown to fail on a real past failure", prompt)
        self.assertIn("factonio_log_decision", prompt)

    def test_skills_document_gap_analysis_and_ketchup_handoffs(self):
        define = (PLUGIN_ROOT / "skills" / "define" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("### 3b. Verification Gap Analysis", define)
        self.assertIn("`## Verification Gap Analysis`", define)
        self.assertIn("analyzes **both** independent Verify lanes", define)
        self.assertIn("**Why Code Check missed the bug:**", define)
        self.assertIn("**Why Behavior Check missed the bug:**", define)
        self.assertNotIn("Names the gate that should have caught the regression", define)
        orch = (PLUGIN_ROOT / "skills" / "orchestrator" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("## Human Handoffs (Ketchup)", orch)
        for phrase in ("Plain language first", "Visuals before prose", "Self-contained", "Evidence and risk"):
            self.assertIn(phrase, orch)
        self.assertIn("factonio_log_decision", orch)


class TestCrossVendorWarning(unittest.TestCase):
    def test_infer_model_vendor_across_routers(self):
        from factonio.config.config import infer_model_vendor

        cases = [
            (("anthropic", "claude-sonnet-4-5"), "anthropic"),
            (("openrouter", "anthropic/claude-opus-4"), "anthropic"),
            (("vertex", "claude-3-5-sonnet@20240620"), "anthropic"),
            (("bedrock", "us.anthropic.claude-3-7-sonnet-20250219-v1:0"), "anthropic"),
            (("vertex", "gemini-2.5-pro"), "google"),
            (("openrouter", "google/gemini-2.5-flash"), "google"),
            (("openai", "gpt-5.1"), "openai"),
            (("openrouter", "openai/o3-mini"), "openai"),
            (("openrouter", "meta-llama/llama-3.3-70b-instruct"), "meta"),
            (("openrouter", "x-ai/grok-4"), "xai"),
            (("openrouter", "moonshotai/kimi-k2"), "moonshot"),
            (("deepseek", "deepseek-chat"), "deepseek"),
            (("anthropic", "internal-alias"), "anthropic"),
            (("openrouter", "mystery-model"), None),
            ((None, "mystery-model"), None),
        ]
        for (provider, model), expected in cases:
            with self.subTest(provider=provider, model=model):
                self.assertEqual(infer_model_vendor(provider, model), expected)

    def _configure(self, home: Path, implement: dict[str, str], verify: dict[str, str]) -> None:
        from factonio.config.config import save_settings

        save_settings({"repos": {"acme-api": {
            "slug": "acme-api", "repo": "acme/api", "path": str(home / "acme-api"),
            "models": {"implement": implement, "verify": verify},
        }}})

    def test_warning_levels(self):
        from factonio.config.config import check_cross_model_warning

        cases = [
            ({"provider": "anthropic", "model": "claude-opus-4"}, {"provider": "anthropic", "model": "claude-opus-4"},
             "same model"),
            ({"provider": "anthropic", "model": "claude-opus-4"}, {"provider": "openrouter", "model": "anthropic/claude-opus-4"},
             "same model"),
            ({"provider": "anthropic", "model": "claude-opus-4"}, {"provider": "openrouter", "model": "anthropic/claude-sonnet-4"},
             "same vendor/model family (anthropic)"),
            ({"provider": "vertex", "model": "gemini-2.5-pro"}, {"provider": "openrouter", "model": "google/gemini-2.5-flash"},
             "same vendor/model family (google)"),
            ({"provider": "openai", "model": "gpt-5.1"}, {"provider": "openrouter", "model": "openai/o3"},
             "same vendor/model family (openai)"),
            ({"provider": "anthropic", "model": "claude-opus-4"}, {"provider": "openrouter", "model": "openai/gpt-5.1"}, None),
            ({"provider": "openrouter", "model": "mystery-a"}, {"provider": "openrouter", "model": "mystery-b"}, None),
        ]
        with isolated_hermes_home(stores=True) as home:
            for implement, verify, expected in cases:
                with self.subTest(implement=implement, verify=verify):
                    self._configure(home, implement, verify)
                    warn = check_cross_model_warning(repo_slug="acme-api")
                    if expected is None:
                        self.assertIsNone(warn)
                    else:
                        self.assertIn(expected, warn or "")
                        self.assertIn("factonio_verify", warn or "")
                        if expected != "same model":
                            self.assertNotIn("same model as", warn or "")


class TestIsoFormatting(unittest.TestCase):
    """`_iso` pads years to 4 digits on every Python/platform (strftime("%Y") does not)."""

    def test_iso_pads_sub_1000_years_and_converts_offsets(self):
        from datetime import datetime, timedelta, timezone

        from factonio import trail

        cases = [
            (datetime(1, 1, 1, 5, 30, 0, 123, tzinfo=timezone(timedelta(hours=2))), "0001-01-01T03:30:00.000123Z"),
            (datetime(42, 7, 4, 12, 34, 56, 789, tzinfo=timezone.utc), "0042-07-04T12:34:56.000789Z"),
            (datetime(999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc), "0999-12-31T23:59:59.999999Z"),
            (datetime(2026, 11, 26, 23, 30, tzinfo=timezone(timedelta(hours=-5))), "2026-11-27T04:30:00.000000Z"),
        ]
        for dt, expected in cases:
            self.assertEqual(trail._iso(dt), expected)
            self.assertEqual(trail.resolve_since(expected), expected)

    def test_resolve_since_normalizes_sub_1000_year_inputs(self):
        from factonio import trail

        self.assertEqual(trail.resolve_since("0042-07-04T14:34:56.000789+02:00"), "0042-07-04T12:34:56.000789Z")
        self.assertEqual(trail.resolve_since("0999-12-31"), "0999-12-31T00:00:00.000000Z")

    def test_now_iso_is_4_digit_utc_microseconds(self):
        import re

        from factonio import trail

        stamp = trail._now_iso()
        self.assertRegex(stamp, re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$"))
        self.assertEqual(trail._iso(trail._parse_iso(stamp)), stamp)


def _trail_api(name: str):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/factonio")
    return TestClient(app)


_LEGACY_FILTERS = {"workstream": None, "repo": None, "phase": None, "card_id": None, "limit": 100}


class TestTrailSignalFilters(unittest.TestCase):
    """Additive read-only `GET /trail` filters: actor, q, signal, include_superseded."""

    def _seed(self) -> dict[str, dict[str, Any]]:
        from factonio import trail

        rows: dict[str, dict[str, Any]] = {}
        rows["tick1"] = trail.log_decision("change_gate", workstream="w", phase="gate", why="CI pending",
                                           evidence={"pr_number": 7}, result="pending")
        rows["tick2"] = trail.log_decision("bootstrap_verify", workstream="w", phase="harness", why="harness ok",
                                           evidence={"files": 2}, result="clean")
        rows["human_gate"] = trail.log_decision("change_gate", workstream="w", phase="gate", actor="human",
                                                why="Manual gate check", evidence={"pr_number": 7}, result="ready")
        rows["gate_err"] = trail.log_decision("change_gate", workstream="w", phase="gate", why="gh failed",
                                              evidence={"pr_number": 7}, result="error")
        rows["spawn"] = trail.log_decision("spawn_verify", workstream="w", phase="verify", card_id="t_v1",
                                           why="Spawn Webhook Retry checks", evidence={"pr_number": 7})
        rows["orig"] = trail.log_decision("merge_strategy", workstream="w", phase="merge", why="squash",
                                          evidence={"pr_number": 7})
        rows["fix"] = trail.log_decision("merge_strategy", workstream="w", phase="merge", why="rebase instead",
                                         evidence={"pr_number": 7}, supersedes_id=rows["orig"]["id"])
        rows["escape"] = trail.log_decision("escape", workstream="w", phase="escape", why="bug escaped",
                                            evidence={"pr_number": 7})
        rows["blank"] = trail.log_decision("note", workstream="w", phase="define", why="", evidence={})
        rows["secret"] = trail.log_decision("arena_synthesis", workstream="w", phase="define", why="read holdout/scenario-9.md",
                                            evidence={"winner": "c1"})
        return rows

    def test_legacy_filters_shape_and_read_only_store(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True):
            client = _trail_api("factonio_test_trail_filters_legacy")
            path = trail.trail_db_path()
            empty = client.get("/api/plugins/factonio/trail")
            self.assertEqual(empty.status_code, 200, empty.text)
            self.assertEqual(empty.json()["filters"], _LEGACY_FILTERS)
            self.assertFalse(path.exists(), "GET /trail must never create trail.db")
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            self._seed()
            before = (path.read_bytes(), path.stat().st_mtime_ns)
            listing = client.get("/api/plugins/factonio/trail").json()
            self.assertEqual(listing["filters"], _LEGACY_FILTERS)
            self.assertEqual(len(listing["decisions"]), 10)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            explicit = client.get("/api/plugins/factonio/trail?signal=all&include_superseded=true").json()
            self.assertEqual(explicit["filters"], {**_LEGACY_FILTERS, "signal": "all", "include_superseded": True})
            self.assertEqual(len(explicit["decisions"]), 10)

    def test_actor_signal_superseded_and_attention(self):
        with isolated_hermes_home(stores=True):
            rows = self._seed()
            client = _trail_api("factonio_test_trail_filters_signal")
            base = "/api/plugins/factonio/trail"

            def ids(query: str) -> set[str]:
                r = client.get(f"{base}?{query}")
                self.assertEqual(r.status_code, 200, r.text)
                return {d["id"] for d in r.json()["decisions"]}

            self.assertEqual(ids("actor=human"), {rows["human_gate"]["id"]})
            key = ids("signal=key")
            self.assertNotIn(rows["tick1"]["id"], key)
            self.assertNotIn(rows["tick2"]["id"], key)
            for name in ("human_gate", "gate_err", "spawn", "orig", "fix", "escape"):
                self.assertIn(rows[name]["id"], key, name)
            active = ids("include_superseded=false")
            self.assertNotIn(rows["orig"]["id"], active)
            self.assertIn(rows["fix"]["id"], active)
            attention = ids("signal=attention")
            self.assertIn(rows["escape"]["id"], attention)
            self.assertIn(rows["gate_err"]["id"], attention)
            self.assertIn(rows["blank"]["id"], attention, "missing_evidence audit finding")
            self.assertNotIn(rows["tick1"]["id"], attention)
            self.assertNotIn(rows["orig"]["id"], attention)
            summary = client.get(f"{base}?signal=key").json()["summary"]
            self.assertEqual(summary["total"], len(key))
            for bad in ("signal=keys", "signal=", "include_superseded=maybe", f"q={'x' * 201}"):
                with self.subTest(bad=bad):
                    self.assertEqual(client.get(f"{base}?{bad}").status_code, 422)

    def test_keyword_search_is_parameterized_and_barrier_safe(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            rows = self._seed()
            pct = trail.log_decision("note", workstream="w", phase="define", why="coverage at 100% now", evidence={"k": "v"})
            client = _trail_api("factonio_test_trail_filters_q")
            base = "/api/plugins/factonio/trail"

            def search(q: str) -> list[str]:
                r = client.get(base, params={"q": q})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["filters"]["q"], q)
                return [d["id"] for d in r.json()["decisions"]]

            self.assertEqual(search("WEBHOOK retry"), [rows["spawn"]["id"]])
            self.assertEqual(search("t_v1"), [rows["spawn"]["id"]])
            self.assertEqual(search("100%"), [pct["id"]])
            self.assertEqual(search("%"), [pct["id"]], "LIKE wildcards are escaped")
            underscored = search("_")
            self.assertIn(rows["tick1"]["id"], underscored)
            self.assertNotIn(rows["blank"]["id"], underscored)
            # Barrier oracle guard: no search can reveal which row held redacted holdout text.
            for probe in ("holdout", "HOLD-OUT/", "scenario-9", "hold\u200bout"):
                with self.subTest(probe=probe):
                    r = client.get(base, params={"q": probe})
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["decisions"], [])
                    self.assertEqual(r.json()["summary"]["total"], 0)
                    self.assertNotIn("holdout", r.text.lower())
            self.assertEqual(search("c1"), [rows["secret"]["id"]], "unredacted evidence stays searchable")

    def test_attention_is_not_drowned_by_routine_gate_polls(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            escape = trail.log_decision("escape", workstream="w", phase="escape", card_id="t_e", why="bug escaped",
                                        evidence={"pr_number": 3}, result="escalated")
            weak = trail.log_decision("verify_verdict", workstream="w", phase="verify", card_id="t_v", why="looked fine",
                                      evidence={"note": "eyeballed"}, result="pass")
            blocked = trail.log_decision("spawn_implement", workstream="w", phase="implement", card_id="t_b",
                                         why="needs creds", evidence={"pr_number": 4}, result="blocked")
            for i in range(60):
                trail.log_decision("change_gate", workstream="w", phase="gate", why=f"CI pending {i}",
                                   evidence={"pr_number": 7, "poll": i}, result="blocked")
            client = _trail_api("factonio_test_trail_attention_drown")
            body = client.get("/api/plugins/factonio/trail?signal=attention&limit=50").json()
            got = [d["id"] for d in body["decisions"]]
            self.assertEqual(set(got), {escape["id"], weak["id"], blocked["id"]})
            self.assertEqual(body["summary"]["total"], 3)
            self.assertFalse([d for d in body["decisions"] if d["decision"] == "change_gate"])
            key = client.get("/api/plugins/factonio/trail?signal=key&limit=50").json()
            self.assertEqual(key["summary"]["total"], 3)

    def test_keyword_search_is_unicode_casefolded_on_decoded_evidence(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            upper = trail.log_decision("note", workstream="w", phase="define", why="CAF\u00c9 opened", evidence={"k": 1})
            cafe = trail.log_decision("note", workstream="w", phase="define", why="x", evidence={"note": "caf\u00e9"})
            quoted = trail.log_decision("note", workstream="w", phase="define", why="y",
                                        evidence={"note": 'alpha"beta', "path": "a\\b", "nested": [{"Stra\u00dfe": True}]})
            trail.log_decision("note", workstream="w", phase="define", why="z", evidence={"holdout_note": "zebra-secret",
                                                                                     "x": "see holdout/s.md quokka"})
            client = _trail_api("factonio_test_trail_unicode_q")

            def search(q: str) -> tuple[set[str], int]:
                r = client.get("/api/plugins/factonio/trail", params={"q": q})
                self.assertEqual(r.status_code, 200, r.text)
                return {d["id"] for d in r.json()["decisions"]}, r.json()["summary"]["total"]

            self.assertEqual(search("caf\u00e9"), ({upper["id"], cafe["id"]}, 2))
            self.assertEqual(search("CAF\u00c9"), ({upper["id"], cafe["id"]}, 2))
            self.assertEqual(search('alpha"beta'), ({quoted["id"]}, 1))
            self.assertEqual(search("a\\b"), ({quoted["id"]}, 1))
            self.assertEqual(search("strasse"), ({quoted["id"]}, 1), "casefold matches decoded evidence keys")
            self.assertEqual(search("\\u00e9"), (set(), 0), "raw JSON escapes are not searchable text")
            for probe in ("zebra-secret", "quokka", "holdout_note"):
                with self.subTest(probe=probe):
                    self.assertEqual(search(probe), (set(), 0))

    def test_non_finite_evidence_is_json_safe(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            row = trail.log_decision("note", workstream="w", phase="eval", why="score", evidence={"score": float("nan"),
                                                                                              "hi": float("inf")})
            client = _trail_api("factonio_test_trail_filters_nan")
            r = client.get("/api/plugins/factonio/trail")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["decisions"][0]["evidence"], {"score": None, "hi": None})
            self.assertEqual(client.get(f"/api/plugins/factonio/trail/{row['id']}").status_code, 200)


class TestTrailAuditApi(unittest.TestCase):
    def test_audit_route_precedes_detail_and_is_read_only(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True):
            client = _trail_api("factonio_test_trail_audit_api")
            base = "/api/plugins/factonio/trail/audit"
            empty = client.get(base)
            self.assertEqual(empty.status_code, 200, empty.text)
            self.assertEqual((empty.json()["clean"], empty.json()["inspected"]), (True, 0))
            self.assertFalse(trail.trail_db_path().exists())
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            bad = trail.log_decision("land_change", workstream="w", phase="merge", why="holdout/s1.md said ok",
                                     evidence={"holdout_files": 3}, result="merged")
            trail.log_decision("note", workstream="other", phase="define", why="", evidence={})
            r = client.get(base, params={"workstream": "w"})
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["filters"], {"workstream": "w", "repo": None, "phase": None, "card_id": None})
            self.assertFalse(body["clean"])
            self.assertEqual({f["decision_id"] for f in body["findings"]}, {bad["id"]})
            self.assertNotIn("holdout", r.text.lower())

    def test_audit_unreadable_store_is_503(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True):
            client = _trail_api("factonio_test_trail_audit_503")
            path = trail.trail_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.mkdir()
            self.assertEqual(client.get("/api/plugins/factonio/trail/audit").status_code, 503)
            path.rmdir()
            path.write_bytes(b"not a sqlite database" * 100)
            for url in ("/trail/audit", "/trail", "/trail/d_000000000000"):
                with self.subTest(url=url):
                    self.assertEqual(client.get(f"/api/plugins/factonio{url}").status_code, 503)


class TestHumanDecisionsApi(unittest.TestCase):
    URL = "/api/plugins/factonio/trail/decisions"
    OK = {"decision": "approve_design", "phase": "design", "why": "Previews match DESIGN.md", "confirmed": True}

    def test_validation_is_strict(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True):
            client = _trail_api("factonio_test_human_decisions_validation")
            bad = [
                [], "x", None,
                {**self.OK, "actor": "human"},
                {**self.OK, "actor": "orchestrator"},
                {**self.OK, "confirmed": False},
                {**self.OK, "confirmed": "true"},
                {k: v for k, v in self.OK.items() if k != "confirmed"},
                {**self.OK, "decision": ""},
                {**self.OK, "decision": "   "},
                {**self.OK, "decision": 1},
                {**self.OK, "decision": True},
                {**self.OK, "why": None},
                {**self.OK, "why": {"a": 1}},
                {**self.OK, "phase": "verify-diff"},
                {**self.OK, "phase": "DESIGN"},
                {**self.OK, "workstream": "../x"},
                {**self.OK, "workstream": 5},
                {**self.OK, "repo": False},
                {**self.OK, "card_id": "t\x00x"},
                {**self.OK, "evidence": ["a"]},
                {**self.OK, "evidence": "{}"},
                {**self.OK, "evidence": {"blob": "x" * (17 * 1024)}},
                {**self.OK, "spawn": True},
                *({**self.OK, "decision": d} for d in ("land_change", "Spawn_Verify", "DETERMINISTIC_VERIFY", "skill_eval",
                                                       " Countersign_Rejection ")),
            ]
            for payload in bad:
                with self.subTest(payload=payload):
                    self.assertEqual(client.post(self.URL, json=payload).status_code, 422)
            self.assertEqual(client.post(self.URL, content=b"[1]", headers={"content-type": "application/json"}).status_code, 422)
            self.assertFalse(trail.trail_db_path().exists(), "rejected requests never write trail.db")
            missing = client.post(self.URL, json={**self.OK, "supersedes_id": "d_000000000000"})
            self.assertEqual(missing.status_code, 404, missing.text)

    def test_append_supersede_and_scrub(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            client = _trail_api("factonio_test_human_decisions_ok")
            first = client.post(self.URL, json={**self.OK, "workstream": "ws-1", "card_id": "t_d1", "result": "approved",
                                                "evidence": {"design_dir": "runs/ws-1/design", "previews": 2}})
            self.assertEqual(first.status_code, 201, first.text)
            row = first.json()["decision"]
            self.assertTrue(first.json()["ok"])
            self.assertEqual((row["actor"], row["decision"], row["phase"], row["workstream"], row["result"]),
                             ("human", "approve_design", "design", "ws-1", "approved"))
            fix = client.post(self.URL, json={"decision": "request_revision", "phase": "design", "confirmed": True,
                                              "why": "Contrast too low\nsee holdout/a.md", "supersedes_id": row["id"],
                                              "evidence": {"holdout_note": "x", "ok": 1}})
            self.assertEqual(fix.status_code, 201, fix.text)
            self.assertNotIn("holdout", fix.text.lower())
            self.assertEqual(fix.json()["decision"]["why"], "[redacted]")
            self.assertEqual(fix.json()["decision"]["evidence"], {"ok": 1})
            stored = trail.get_decision(row["id"])
            self.assertEqual(stored["superseded_by"], [fix.json()["decision"]["id"]])
            self.assertEqual(stored["result"], "approved", "the original row is never mutated")
            self.assertEqual(trail.get_decision(fix.json()["decision"]["id"])["actor"], "human")
            stored_fix = trail.get_decision(fix.json()["decision"]["id"])
            self.assertEqual((stored_fix["why"], stored_fix["evidence"]), ("[redacted]", {"ok": 1}))  # scrubbed at rest


def _decision_count(db: Path) -> tuple[int, int]:
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        count = [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("decisions", "decision_idempotency")]
    return count[0], count[1]


class TestDecisionIdempotency(unittest.TestCase):
    """`log_decision_idempotent` and `POST /trail/decisions`: replay, conflict, unburned keys, one row under a race."""

    URL = "/api/plugins/factonio/trail/decisions"
    OK = {"decision": "note", "phase": "build", "why": "retry-safe", "confirmed": True, "workstream": "ws-1"}

    def test_replay_conflict_and_failed_requests_never_burn_the_key(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True):
            db = trail.trail_db_path()
            kw = {"workstream": "ws-1", "phase": "build", "why": "w", "actor": "human", "reject_reserved": True}
            for bad in ("", " k", "k\n", "a b", "x" * 129, "holdout-key", "k\x00", "\ud800", 7, b"k"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    trail.log_decision_idempotent("note", idempotency_key=bad, **kw)
            with self.assertRaises(trail.DecisionNotFoundError):
                trail.log_decision_idempotent("note", supersedes_id="d_000000000000", idempotency_key="k1", **kw)
            self.assertFalse(db.exists(), "rejected requests never create trail.db")

            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            row, replayed = trail.log_decision_idempotent("note", evidence={"a": 1, "b": [1, 2]},
                                                          idempotency_key="k1", **kw)
            self.assertFalse(replayed)
            again, replayed = trail.log_decision_idempotent(" note ", evidence={"b": [1, 2], "a": 1},
                                                            idempotency_key="k1", **kw)
            self.assertEqual((again, replayed), (row, True))
            self.assertEqual(_decision_count(db), (1, 1))
            for change in ({"why": "other"}, {"workstream": "ws-2"}, {"phase": "verify"}, {"result": "x"},
                           {"evidence": {"a": 2, "b": [1, 2]}}, {"actor": "orchestrator"}, {"card_id": "t_1"}):
                with self.subTest(change=change), self.assertRaises(trail.IdempotencyConflictError):
                    trail.log_decision_idempotent("note", **{**kw, "evidence": {"a": 1, "b": [1, 2]}, **change},
                                                  idempotency_key="k1")
            with self.assertRaises(trail.DecisionNotFoundError):
                trail.log_decision_idempotent("fix", supersedes_id="d_000000000000", idempotency_key="k2", **kw)
            with self.assertRaisesRegex(ValueError, "reserved"):
                trail.log_decision_idempotent("land_change", idempotency_key="k2", **kw)
            self.assertEqual(_decision_count(db), (1, 1))
            fix, replayed = trail.log_decision_idempotent("fix", supersedes_id=row["id"], idempotency_key="k2", **kw)
            self.assertEqual((fix["supersedes_id"], replayed), (row["id"], False))
            self.assertEqual(trail.log_decision("fix", supersedes_id=row["id"], idempotency_key="k2", **kw), fix)
            self.assertIsInstance(trail.DecisionNotFoundError("x"), LookupError)
            plain = trail.log_decision("note", **kw)
            self.assertNotEqual(trail.log_decision("note", **kw)["id"], plain["id"], "no key: every call appends")
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                stored = conn.execute("SELECT key_hash, decision_id FROM decision_idempotency ORDER BY created_at").fetchall()
                self.assertEqual(stored, [(hashlib.sha256(b"k1").hexdigest(), row["id"]),
                                          (hashlib.sha256(b"k2").hexdigest(), fix["id"])], "only key digests persist")
                for stmt in ("UPDATE decision_idempotency SET request_hash = ''", "DELETE FROM decision_idempotency"):
                    with self.subTest(stmt=stmt), self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                        conn.execute(stmt)

    def test_concurrent_duplicate_requests_persist_one_row(self):
        import threading

        from factonio import trail

        with isolated_hermes_home(stores=True):
            trail.log_decision("seed")
            barrier, results, errors = threading.Barrier(8), [], []

            def post() -> None:
                barrier.wait()
                try:
                    results.append(trail.log_decision_idempotent("note", why="race", evidence={"n": 1},
                                                                 idempotency_key="race-key"))
                except Exception as exc:  # surfaced below
                    errors.append(exc)

            threads = [threading.Thread(target=post) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len({row["id"] for row, _ in results}), 1)
            self.assertEqual(sorted(replayed for _, replayed in results), [False] + [True] * 7)
            self.assertEqual(_decision_count(trail.trail_db_path()), (2, 1))

    def test_http_header_and_body_keys(self):
        from factonio import trail

        with isolated_hermes_home(fresh=True):
            client = _trail_api("factonio_test_human_decisions_idempotency")
            db = trail.trail_db_path()
            for headers, body in (([("Idempotency-Key", "a"), ("Idempotency-Key", "a")], {}),
                                  ([("Idempotency-Key", "a")], {"idempotency_key": "b"}),
                                  ([("Idempotency-Key", "a b")], {}), ([], {"idempotency_key": ""}),
                                  ([], {"idempotency_key": None}), ([], {"idempotency_key": "x" * 129}),
                                  ([], {"idempotency_key": "holdout"}), ([], {"tenant": "ws-1"})):
                with self.subTest(headers=headers, body=body):
                    res = client.post(self.URL, json={**self.OK, **body}, headers=headers)
                    self.assertEqual(res.status_code, 422, res.text)
            missing = client.post(self.URL, json={**self.OK, "supersedes_id": "d_000000000000", "idempotency_key": "k"})
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertFalse(db.exists(), "rejected requests never write trail.db")

            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            first = client.post(self.URL, json={**self.OK, "evidence": {"a": 1, "b": 2}}, headers={"Idempotency-Key": "k"})
            self.assertEqual(first.status_code, 201, first.text)
            self.assertEqual(set(first.json()), {"ok", "decision"})
            self.assertNotIn("idempotency_key", first.json()["decision"])
            for headers, body in (({"Idempotency-Key": "k"}, {}), ({}, {"idempotency_key": "k"}),
                                  ({"Idempotency-Key": "k"}, {"idempotency_key": "k"})):
                with self.subTest(headers=headers, body=body):
                    replay = client.post(self.URL, json={**self.OK, "evidence": {"b": 2, "a": 1}, **body}, headers=headers)
                    self.assertEqual(replay.status_code, 200, replay.text)
                    self.assertEqual(replay.json(), {**first.json(), "replayed": True})
            conflict = client.post(self.URL, json={**self.OK, "why": "changed", "idempotency_key": "k"})
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertEqual(client.post(self.URL, json=self.OK).status_code, 201)
            self.assertEqual(_decision_count(db), (2, 1))
            with mock.patch("factonio.trail._connect", side_effect=sqlite3.OperationalError("disk I/O error")):
                self.assertEqual(client.post(self.URL, json={**self.OK, "idempotency_key": "z"}).status_code, 503)


def bulk_trail_rows(db: Path, count: int, *, workstream: str = "w", phase: str = "verify", decision: str = "change_gate") -> None:
    """Append ``count`` newer unrelated rows in one transaction (the store must already exist)."""
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.executemany(
            "INSERT INTO decisions(id, ts, workstream, phase, decision, why, result) VALUES (?, ?, ?, ?, ?, 'poll', 'pending')",
            [(f"d_noise{i:07d}", f"2999-01-01T00:00:{i % 60:02d}.{i:06d}Z", workstream, phase, decision) for i in range(count)],
        )
        conn.commit()


class TestSingleSnapshotAndUnwindowedReads(unittest.TestCase):
    """`GET /trail` pairs and governing lookups: one `trail.db` connection, one read snapshot, no recent-N window."""

    def test_trail_payload_reads_one_connection_and_never_tears_under_a_concurrent_append(self):
        from factonio import trail
        from factonio.trail import decisions, store

        with isolated_hermes_home(stores=True):
            trail.log_decision("escape", workstream="w", phase="escape", why="", evidence={})
            trail.log_decision("note", workstream="w", phase="define", why="ok", evidence={"k": 1})
            for kwargs in ({"signal": "attention"}, {"q": "ok"}, {}):
                with self.subTest(**kwargs), mock.patch("factonio.trail._open_trail_ro", wraps=store.open_trail_ro) as op:
                    payload = trail.trail_payload(limit=1000, **kwargs)
                    self.assertEqual(op.call_count, 1)
                    self.assertEqual(payload["summary"]["total"], len(payload["decisions"]))
                    self.assertGreater(len(payload["decisions"]), 0)
            for fn in (trail.query_decisions, trail.summarize_trail):
                with mock.patch("factonio.trail._open_trail_ro", wraps=store.open_trail_ro) as op:
                    fn(signal="attention")
                self.assertEqual(op.call_count, 1, fn.__name__)

            real = decisions._summarize_trail_on_conn

            def append_then_summarize(*args: Any, **kwargs: Any) -> dict[str, Any]:
                trail.log_decision("note", workstream="w", phase="define", why="concurrent", evidence={"k": 2})
                return real(*args, **kwargs)

            with mock.patch.object(decisions, "_summarize_trail_on_conn", side_effect=append_then_summarize):
                payload = trail.trail_payload(limit=1000)
            self.assertEqual(payload["summary"]["total"], len(payload["decisions"]))
            self.assertEqual(len(trail.query_decisions(limit=1000)), len(payload["decisions"]) + 1)

    def test_read_trail_snapshot_is_reentrant_and_always_rolls_back(self):
        from factonio.trail import store

        with store.read_trail_snapshot(None):
            pass
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            with self.assertRaises(RuntimeError), store.read_trail_snapshot(conn):
                self.assertTrue(conn.in_transaction)
                with store.read_trail_snapshot(conn):
                    pass
                self.assertTrue(conn.in_transaction, "a nested snapshot joins the outer one")
                raise RuntimeError("boom")
            self.assertFalse(conn.in_transaction)

    def test_query_decisions_by_name_is_unwindowed_and_fails_closed(self):
        from factonio import trail
        from factonio.trail import store

        with isolated_hermes_home(fresh=True):
            db = trail.trail_db_path()
            self.assertEqual(trail.query_decisions_by_name("spawn_verify"), [])
            self.assertFalse(db.exists(), "a missing trail.db is never created")
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            spawn = trail.log_decision("spawn_verify", workstream="w", phase="verify", evidence={"pr_number": 7})
            trail.log_decision("spawn_verify", workstream="other", phase="verify", evidence={"pr_number": 8})
            bulk_trail_rows(db, 600)
            windowed = trail.query_decisions(workstream="w", phase="verify", limit=500)
            self.assertNotIn(spawn["id"], [r["id"] for r in windowed])
            with mock.patch("factonio.trail._open_trail_ro", wraps=store.open_trail_ro) as op:
                rows = trail.query_decisions_by_name("spawn_verify", workstream="w", phase="verify",
                                                     include_superseded=False)
            self.assertEqual(op.call_count, 1)
            self.assertEqual([(r["id"], r["is_superseded"]) for r in rows], [(spawn["id"], False)])
            self.assertEqual(len(trail.query_decisions_by_name("spawn_verify")), 2)
            self.assertEqual(trail.query_decisions_by_name("spawn_verify", workstream="w", since="2999-12-31T00:00:00Z"), [])
            self.assertEqual(trail.query_decisions_by_name("spawn_verify", workstream="w", phase="design"), [])
            fix = trail.log_decision("note", workstream="w", phase="verify", why="redo", supersedes_id=spawn["id"])
            self.assertEqual(trail.query_decisions_by_name("spawn_verify", workstream="w", include_superseded=False), [])
            rows = trail.query_decisions_by_name("spawn_verify", workstream="w")
            self.assertEqual([(r["is_superseded"], r["superseded_by"]) for r in rows], [(True, [fix["id"]])])
            for bad in ({"decision": ""}, {"decision": "  "}, {"decision": 3}, {"include_superseded": "yes"}):
                args = {"decision": "spawn_verify", **bad}
                with self.subTest(**args):
                    with self.assertRaises(ValueError):
                        trail.query_decisions_by_name(args.pop("decision"), **args)
            self.assertIsNone(trail.query_decisions_by_name_safe(""))
            self.assertEqual(len(trail.query_decisions_by_name_safe("spawn_verify", workstream="w") or []), 1)
            self.assertNotIn("query_decisions_by_name_safe", trail.__all__)
            for leftover in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
                leftover.unlink(missing_ok=True)
            db.write_bytes(b"not a sqlite database" * 100)
            self.assertIsNone(trail.query_decisions_by_name_safe("spawn_verify"))
            with self.assertRaises(sqlite3.DatabaseError):
                trail.query_decisions_by_name("spawn_verify")


# Shared host-path fixture: (evidence value, is a host path).
HOST_PATH_CASES: tuple[tuple[str, bool], ...] = (
    ("/home/u/.hermes/plugin-data/x.md", True), ("/", True), ("~/a", True), ("~\\a", True), ("C:\\x", True),
    ("d:/x", True), (" /tmp/a", True), ("see /Users/a/b", True), ("x (/var/y)", True), ("a=~/q", True),
    ("plugin-data/runs", True), ("X/.HERMES", True), ("hermes_home", True), ("hermes-home", True),
    ("a...b", False), ("3f80d2a..a0d89dd", False), ("GET /cards", False), ("feat/x", False), ("acme/api", False),
    ("", False), ("..", False), ("home/u", False), ("panel (a/b) disagreed...", False),
)


class TestHostPathScrubAndPublishedChanges(unittest.TestCase):
    def test_host_path_fixture_table(self):
        from factonio.foundation import vocabulary

        for value, expected in HOST_PATH_CASES:
            with self.subTest(value=value):
                self.assertIs(vocabulary.is_host_path_value(value), expected)
        nested = {"a": [v for v, _ in HOST_PATH_CASES], "b": {"c": "/home/x", "d": 1}, "e": None}
        safe = [v for v, host in HOST_PATH_CASES if not host]
        self.assertEqual(vocabulary.scrub_host_paths(nested), {"a": safe, "b": {"d": 1}, "e": None})

    def test_trail_routes_omit_nested_host_paths_of_historical_rows(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            row = trail.log_decision("bootstrap_verify", workstream="w", phase="harness", why="ok", evidence={
                "repo_path": str(home / "r"), "files": [str(home / "r/.factonio/verify.md"), ".factonio/harness.json"],
                "proof": {"log": "/tmp/p.log", "ok": True}, "disagreement_summary": "a...b", "range": "3f80d2a..a0d89dd"})
            client = _trail_api("factonio_trail_host_paths")
            listed = client.get("/api/plugins/factonio/trail?workstream=w").json()["decisions"][0]["evidence"]
            single = client.get(f"/api/plugins/factonio/trail/{row['id']}").json()["decision"]["evidence"]
            for ev in (listed, single):
                self.assertEqual(ev, {"files": [".factonio/harness.json"], "proof": {"ok": True},
                                      "disagreement_summary": "a...b", "range": "3f80d2a..a0d89dd"})

    def test_published_changes_fail_closed_matrix_and_governing_projection(self):
        from factonio import trail

        sha, url = "A" * 40, "https://github.com/acme/api/pull/42"
        good = {"repo": "acme/api", "branch": "feat/x", "base_branch": "main", "head_sha": sha, "change_id": 42, "url": url}
        with isolated_hermes_home(fresh=True):
            self.assertEqual(trail.published_changes_from_trail(["w"]), {})  # absent trail.db
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            bad = [{"change_id": 0}, {"change_id": True}, {"change_id": "42"}, {"change_id": None}, {"repo": "x"},
                   {"repo": None}, {"branch": "a..b"}, {"branch": ""}, {"head_sha": "abc"}, {"head_sha": None}]
            for i, over in enumerate(bad):
                trail.log_decision("publish_change", workstream="w", why=str(i), evidence={**good, **over},
                                   result="published")
            trail.log_decision("publish_change", workstream="w", why="refused", evidence=good, result="refused")
            trail.log_decision("publish_change", workstream="other", why="o", evidence=good, result="published")
            self.assertEqual(trail.published_changes_from_trail(["w"]), {"w": []})
            old = trail.log_decision("publish_change", workstream="w", why="s", evidence=good, result="published")
            trail.log_decision("note", workstream="w", why="undo", evidence={}, supersedes_id=old["id"])
            self.assertEqual(trail.published_changes_from_trail(["w"]), {"w": []})
            legacy = {**good, "branch": "feat/y", "url": url}
            del legacy["change_id"]
            trail.log_decision("publish_pr", workstream="w", why="legacy", result="published",
                               evidence={**legacy, "pr_number": 8})  # url names another change: dropped
            trail.log_decision("publish_pr", workstream="w", why="canonical wins", result="published",
                               evidence={**legacy, "branch": "feat/q", "change_id": None, "pr_number": 9})
            trail.log_decision("publish_change", workstream="", why="cli", result="published",
                               evidence={**good, "branch": "feat/cli", "change_id": 5, "base_branch": "a..b"})
            trail.log_decision("publish_change", workstream="w", why="ok", evidence=good, result="published")
            trail.log_decision("publish_change", workstream="w", why="dup", evidence=good, result="published")
            entries = trail.published_changes_from_trail(["w", "z"])
            cli = {**good, "branch": "feat/cli", "head_sha": sha.lower(), "change_id": 5, "url": None, "base_branch": None}
            self.assertEqual(entries["w"], [{**good, "head_sha": sha.lower()}, cli,
                                            {**good, "branch": "feat/y", "head_sha": sha.lower(), "change_id": 8,
                                             "url": None}])
            self.assertEqual(entries["z"], [cli])
            from factonio.metrics.workstream_summary import public_governing_row

            gov = [public_governing_row(r) for r in trail.governing_decisions_from_trail(["w"])["w"] or []]
            self.assertEqual({r["result"] for r in gov}, {"published"})  # refused / note rows never govern
            evs = [r["evidence"] for r in gov if r["decision"] in ("publish_change", "publish_pr")]
            low = {**legacy, "head_sha": sha.lower()}
            self.assertEqual(evs[:4], [{**good, "head_sha": sha.lower()}] * 2 + [
                {**low, "branch": "feat/q"}, {**low, "pr_number": 8}])


if __name__ == "__main__":
    unittest.main()
