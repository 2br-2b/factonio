"""Workstream pause and owner-triggered resume (#476 Unit 1): pure core, reserved Trail decisions, the board hold
through the real Kanban dispatcher, spawn refusals at the single Card creation gate, exactly-once resume recomputed
from live state, stale-evidence invalidation and the owner-only CLI. Every test runs in
`isolated_hermes_home(stores=True)` with temporary git repositories only; unknown state, incomplete resumes, no
automatic recovery and creation races live in `tests/test_workstream_pause_state.py`."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from functools import partial
from pathlib import Path
from typing import Any, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _git, _make_repo

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub  # noqa: E402

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

WS, OTHER = "acme-svc-ws", "acme-svc-other"
SHA_A, SHA_B = "a" * 40, "b" * 40
PANEL = ["openai/gpt-5", "anthropic/claude-opus-4-6"]


def _known(ws: str) -> None:
    """Give ``ws`` the Trail entry Workstream start writes before its first Card (Cards without one: state_unknown)."""
    from factonio import trail

    if not trail.query_decisions(workstream=ws, limit=1):
        trail.record_transition("start_workstream", workstream=ws, phase="build", why="seed", result="spawned")


def _create(conn: Any, title: str, *, ws: str = WS, skill: str = "factonio:build", **kw: Any) -> str:
    from hermes_cli import kanban_db as kb

    _known(ws)
    return kb.create_task(conn, title=title, assignee="factonio", tenant=ws, skills=[skill], **kw)


@contextlib.contextmanager
def _board(board: Optional[str] = None) -> Iterator[Any]:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(board=board) as conn:
        yield conn


def _status(task_id: str) -> str:
    from hermes_cli import kanban_db as kb

    with _board() as conn:
        task = kb.get_task(conn, task_id)
        assert task is not None
        return task.status


def _rows(decision: str, ws: str = WS) -> list[dict[str, Any]]:
    from factonio import trail

    return [r for r in trail.query_decisions(workstream=ws, limit=500) if r["decision"] == decision]


def _end(task_id: str, outcome: str) -> None:
    """Finish running Card ``task_id`` by completing (``complete``) or blocking it, as a worker would."""
    from hermes_cli import kanban_db as kb

    with _board() as conn:
        if outcome == "complete":
            assert kb.complete_task(conn, task_id, result="done", summary="finished")
        else:
            assert kb.block_task(conn, task_id, reason="ask", kind="needs_input")


def _pause_with_a_tick_while_linking(*, block_started: bool = False) -> tuple[list[str], dict[str, Any]]:
    """`pause_workstream` with one real dispatcher tick while it links its holds, right before its first link and
    before the pause row commits; ``block_started``: the Card that tick started blocks before pause re-reads the
    board. Returns the Cards the tick started and the pause result (raises what the pause raises)."""
    from hermes_cli import kanban_db as kb

    from factonio.orchestrator import pause_actions as A

    ticked: list[list[str]] = []
    real_link = kb.link_tasks

    def tick_then_link(conn: Any, parent: str, child: str, **kw: Any) -> bool:
        first = not ticked
        if first:
            ticked.append(_dispatch(1))
        try:
            return real_link(conn, parent, child, **kw)
        finally:
            for card in ticked[0] if first and block_started else ():
                _end(card, "block")

    with mock.patch.object(kb, "link_tasks", side_effect=tick_then_link):
        result = A.pause_workstream(WS)
    return ticked[0], result


def _dispatch(ticks: int = 3) -> list[str]:
    """``ticks`` real Hermes `dispatch_once` calls; returns the Cards they spawned."""
    from hermes_cli import kanban_db_dispatch as kbd

    spawned: list[str] = []

    def spawn(task: Any, workspace: str, board: Any = None) -> int:
        spawned.append(task.id)
        return 0

    with _board() as conn, mock.patch("hermes_cli.kanban_db_dispatch._profile_exists_fn", return_value=None):
        for _ in range(ticks):
            kbd.dispatch_once(conn, spawn_fn=spawn)
    return spawned


def _run_concurrently(*fns: Any) -> list[Any]:
    """Run ``fns`` in parallel threads; return their results in order and re-raise the first worker exception."""
    results: list[Any] = [None] * len(fns)
    errors: list[BaseException] = []

    def run(i: int, fn: Any) -> None:
        try:
            results[i] = fn()
        except BaseException as exc:  # re-raised in the test thread below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    if errors:
        raise errors[0]
    return results


def _register_repo(home: Path) -> tuple[Path, dict[str, Any]]:
    from factonio.repos import add_repo

    repo = _make_repo(home / "dev")
    res = add_repo(local_path=str(repo), clone=False, inspect_remote=False)
    return repo, res["repo"]


def _branch(repo: Path, branch: str, name: str = "f.txt", text: str = "1") -> str:
    """Commit ``name`` on ``branch`` (created from ``main`` when new) and return to ``main``: its head."""
    exists = bool(_git(repo, "branch", "--list", branch).strip())
    _git(repo, "checkout", "-q", *(() if exists else ("-b",)), branch, *(() if exists else ("main",)))
    (repo / name).write_text(text)
    head = _commit_all(repo, f"{branch} {text}")
    _git(repo, "checkout", "-q", "main")
    return head


def _verify_card(conn: Any, repo: dict[str, Any], branch: str, sha: Optional[str], unit: Optional[str] = None,
                 **kw: Any) -> str:
    unit_line = f"- Unit: `{unit}`\n" if unit else ""
    head = f", head=`{sha}`" if sha else ""
    body = (f"## Factonio Code Check Card (local branch target)\n- Repository: `{repo['repo']}` (`{repo['path']}`)\n"
            f"- Local branch target: `{branch}` (base=`main`{head})\n- Workstream: `{WS}`\n{unit_line}\n"
            "## Information\n")
    return _create(conn, f"[verify:code] {branch}", skill="factonio:verify-code", body=body, **kw)


def _finish_build(build: str, entry: dict[str, Any], branch: str, head: str) -> None:
    from hermes_cli import kanban_db as kb

    with _board() as conn:
        kb.complete_task(conn, build, result="ok", summary="kept its local commit", force=True, metadata={
            "branch": branch, "head_sha": head, "base_branch": "main", "repo": entry["repo"]})


def _fake_round(entry: dict[str, Any], kw: dict[str, Any], *, done: bool = False) -> dict[str, Any]:
    """What a real `spawn_verification_pair` leaves: a Code Check and a Behavior Check (under the open hold Card,
    keyed to the run, when the owner's resume creates them), then the ``spawn_verify`` row naming both."""
    from hermes_cli import kanban_db as kb

    from factonio import trail

    with _board() as conn:
        held: dict[str, Any] = {}
        if kw.get("resume_of"):
            [hold] = _open_holds()
            held = {"parents": [hold], "idempotency_key": f"factonio-resume:{kw['resume_of']}:{os.urandom(4).hex()}"}
        code = _verify_card(conn, entry, kw["branch"], kw["head_sha"], kw.get("unit"), **held)
        if held:
            held["idempotency_key"] += ":behavior"
        behavior = _create(conn, f"[verify:behavior] {kw['branch']}", skill="factonio:verify-behavior", **held)
        for card in (code, behavior) if done else ():
            kb.complete_task(conn, card, result="pass", summary="pass", force=True)
    trail.record_transition("spawn_verify", workstream=WS, repo_slug=entry["slug"], phase="verify",
                            card_id=kw.get("impl_card_id") or "", why="round", result="spawned", evidence={
                                "branch": kw["branch"], "head_sha": kw["head_sha"], "unit": kw.get("unit"),
                                "verify_code_task_id": code, "verify_behavior_task_id": behavior})
    return {"ok": True, "verify_code_task_id": code, "verify_behavior_task_id": behavior}


def _count() -> int:
    """Work Cards (the pause's own hold Card has no assignee)."""
    with _board() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM tasks WHERE COALESCE(assignee, '') != ''").fetchone()[0])


def _verify_cards() -> list[dict[str, Any]]:
    """Unarchived Verify Cards (Code, Behavior and specialist checks), oldest first."""
    with _board() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, title, status FROM tasks WHERE (title LIKE '[verify:%' OR title LIKE '[specialist:%') "
            "AND status != 'archived' ORDER BY rowid").fetchall()]


def _open_holds() -> list[str]:
    with _board() as conn:
        return [r[0] for r in conn.execute("SELECT id FROM tasks WHERE idempotency_key LIKE 'factonio-pause:%' "
                                           "AND status NOT IN ('done', 'archived')")]


@contextlib.contextmanager
def _paused_with_finished_build(unit: str = "unit-a") -> Iterator[dict[str, Any]]:
    """A Build of ``unit`` finishes on ``feat/c`` while the Workstream is paused, with one queued Card held; the
    Verification resume starts is counted through a mocked `spawn_verification_pair` that leaves a real round."""
    from hermes_cli import kanban_db as kb

    from factonio.orchestrator import pause_actions as A

    with isolated_hermes_home(stores=True) as home:
        repo, entry = _register_repo(home)
        head = _branch(repo, "feat/c", "c.txt")
        with _board() as conn:
            build = _create(conn, "[build] c", body=f"## Factonio Build Card\n- Unit: `{unit}`\n")
            kb.claim_task(conn, build)
            queued = _create(conn, "[build] queued")
        A.pause_workstream(WS)
        _finish_build(build, entry, "feat/c", head)
        calls: list[dict[str, Any]] = []

        def spawn(repo_spec: str, ws: str, **kw: Any) -> dict[str, Any]:
            calls.append({"repo": repo_spec, "ws": ws, **kw})
            return _fake_round(entry, kw)

        with mock.patch("factonio.orchestrator.spawn_verification_pair", side_effect=spawn):
            yield {"home": home, "repo": repo, "entry": entry, "head": head, "build": build, "queued": queued,
                   "calls": calls}


class TestPauseCore(unittest.TestCase):
    def test_latest_pause_or_resume_row_decides(self):
        from factonio.verification.pause import pause_state

        self.assertEqual(pause_state([]), {"paused": False, "decision": None})
        pause, resume = {"decision": "pause_workstream", "id": "p"}, {"decision": "resume_workstream", "id": "r"}
        self.assertTrue(pause_state([{"decision": "note"}, pause, resume])["paused"])
        self.assertEqual(pause_state([resume, pause]), {"paused": False, "decision": resume})
        resumed = {"decision": "resume_workstream", "id": "r", "evidence": {"pause_decision_id": "p"}}
        self.assertEqual(pause_state([resumed, pause], {"p"}), {"paused": True, "decision": resumed, "resuming": "p"})
        self.assertEqual(pause_state([resumed], {"q"}, {"p"}), {"paused": False, "decision": resumed})
        # finding 18: only a hold the resume completed finishes it; a missing or hand-archived hold does not
        for open_, released in (((), ()), ({"q"}, {"q"}), ({"p"}, {"p"})):
            self.assertEqual(pause_state([resumed], open_, released),
                             {"paused": True, "decision": resumed, "resuming": "p"})
        self.assertEqual((pause_state([resume], {"p"}), pause_state([pause], {"p"})),
                         ({"paused": False, "decision": resume}, {"paused": True, "decision": pause}))

    def test_resume_plan_archives_every_unfinished_verify_card_and_releases_other_held_work(self):
        """UC4, UC22, UC23: a pre-resume Verify Card is archived whatever its commit, status or block reason; only
        this run's own Cards are kept, and only non-Verification Cards are released or unblocked."""
        from factonio.verification.pause import invalidated_reason, resume_plan

        plan = resume_plan({"pause_id": "d_p", "pending_decisions": 2, "verify_cards": ["t_v1", "t_v2", "t_own"],
                            "own": ["t_own"], "held": ["t_b"],
                            "blocked": [{"card_id": "t_x", "block_reason": "workstream_paused: feat@" + SHA_A},
                                        {"card_id": "t_y", "block_reason": "needs a human"}]})
        self.assertFalse(plan["state_unknown"])
        self.assertEqual(plan["invalidated"], [{"card_id": c, "reason": invalidated_reason("d_p")}
                                               for c in ("t_v1", "t_v2")])
        self.assertIn("d_p", invalidated_reason("d_p"))
        self.assertEqual((plan["released"], plan["unblock"], plan["pending_decisions"]), (["t_b"], ["t_x"], 2))
        self.assertTrue(any("approved none" in s for s in plan["next_steps"]))

    def test_resume_plan_starts_a_round_at_the_recorded_head(self):
        from factonio.verification.pause import resume_plan

        builds = [{"card_id": "t_1", "branch": "f1", "recorded_head": SHA_A, "live_head": SHA_B, "repo": "r"},
                  {"card_id": "t_2", "branch": "f2", "recorded_head": SHA_B, "repo": "r"},
                  {"card_id": "t_3", "branch": None, "pr_number": None, "recorded_head": SHA_A}]
        facts = {"pending_decisions": 0, "completed": [{"repo": "R", "branch": "f2", "unit": None,
                                                        "head_sha": SHA_B.upper()}]}
        plan = resume_plan({**facts, "builds": builds[:2]})
        self.assertEqual([(s["card_id"], s["head_sha"]) for s in plan["start"]], [("t_1", SHA_A)])
        self.assertFalse(plan["state_unknown"])
        # finding 20: a done Build with no target is never skipped silently; resume refuses, naming it
        plan = resume_plan({**facts, "builds": builds})
        self.assertTrue(plan["state_unknown"])
        self.assertIn("build t_3 recorded no target", plan["unknown"][0])

    def test_verification_identity_is_repository_target_unit_and_head(self):
        from factonio.verification.pause import resume_plan, verification_key

        build = {"card_id": "t_a", "repo": "acme/svc", "branch": "f", "unit": "unit-a", "recorded_head": SHA_A}
        same = {"repo": "ACME/svc", "branch": "f", "unit": "unit-a", "head_sha": SHA_A}
        for name, other in (("other unit", {"unit": "unit-b"}), ("no unit", {"unit": None}),
                            ("other repo", {"repo": "acme/web"}), ("other branch", {"branch": "g"}),
                            ("other head", {"head_sha": SHA_B}), ("pr target", {"branch": None, "pr_number": 7})):
            with self.subTest(name):
                plan = resume_plan({"pending_decisions": 0, "builds": [build], "completed": [{**same, **other}]})
                self.assertEqual([s["card_id"] for s in plan["start"]], ["t_a"])
        plan = resume_plan({"pending_decisions": 0, "builds": [build], "completed": [same]})
        self.assertEqual(plan["start"], [])
        self.assertEqual(verification_key({"pr_number": 7, "repo": "R", "unit": "u"}, SHA_A), ("r", "pr", 7, "u", SHA_A))
        for fact, head in (({"branch": "f"}, "short"), ({"branch": ""}, SHA_A), ({"pr_number": True}, SHA_A)):
            self.assertIsNone(verification_key(fact, head))

    def test_a_landed_unit_is_never_due_and_never_reads_its_branch(self):
        """UC24: a merged ``land_change`` for the Build's target settles it, with or without a recorded head."""
        from factonio.verification.pause import is_landed, needs_live_head, resume_plan

        landed = [{"repo": "Acme/Svc", "branch": "f"}, {"repo": "acme/svc", "pr_number": 9}]
        for build in ({"card_id": "t", "repo": "acme/svc", "branch": "f", "recorded_head": SHA_A},
                      {"card_id": "t", "repo": "acme/svc", "branch": "f", "recorded_head": None},
                      {"card_id": "t", "repo": "acme/svc", "pr_number": 9, "recorded_head": None}):
            with self.subTest(build=build):
                facts = {"pending_decisions": 0, "builds": [build], "landed": landed}
                self.assertTrue(is_landed(build, landed))
                self.assertFalse(needs_live_head(build, facts))
                self.assertEqual((resume_plan(facts)["start"], resume_plan(facts)["state_unknown"]), ([], False))
        for other in ({"repo": "acme/web", "branch": "f"}, {"repo": "acme/svc", "branch": "g"},
                      {"repo": "acme/svc", "pr_number": 8}):
            self.assertFalse(is_landed({"repo": "acme/svc", "branch": "f"}, [other]))
        self.assertFalse(is_landed({"repo": "acme/svc"}, landed))

    def test_a_restack_recorded_after_the_build_moves_its_recorded_head(self):
        from factonio.verification.pause import recorded_head

        build = {"repo": "acme/svc", "pr_number": 7, "recorded_head": SHA_A, "completed_at": "2026-01-02"}
        later = {"repo": "ACME/svc", "pr_number": 7, "head_sha": SHA_B, "ts": "2026-01-03"}
        self.assertEqual(recorded_head(build, [later]), SHA_B)
        for other in ({"ts": "2026-01-01"}, {"pr_number": 8}, {"repo": "acme/web"}, {"head_sha": "short"}):
            with self.subTest(other=other):
                self.assertEqual(recorded_head(build, [{**later, **other}]), SHA_A)
        newest = {**later, "head_sha": "c" * 40, "ts": "2026-01-04"}
        self.assertEqual(recorded_head(build, [later, newest]), "c" * 40)
        self.assertEqual(recorded_head({**build, "pr_number": None, "branch": "f"}, [later]), SHA_A)
        self.assertIsNone(recorded_head({**build, "recorded_head": "short"}, []))

    def test_only_the_newest_done_build_of_each_unit_owes_verification(self):
        from factonio.verification.pause import newest_builds

        builds = [{"id": "a1", "unit": "a", "status": "done"}, {"id": "a2", "unit": "a", "status": "done"},
                  {"id": "b1", "unit": "b", "status": "done"}, {"id": "b2", "unit": "b", "status": "todo"},
                  {"id": "c1", "unit": "c", "status": "running"}, {"id": "n1", "unit": None, "status": "done"}]
        self.assertEqual([b["id"] for b in newest_builds(builds)], ["a2", "n1"])

    def test_a_failed_mechanical_verification_at_the_head_starts_nothing(self):
        from factonio.verification.pause import resume_plan

        build = {"card_id": "t_a", "repo": "r", "branch": "f", "unit": "u", "recorded_head": SHA_A}
        fail = {"repo": "r", "branch": "f", "head_sha": SHA_A, "unit": "u", "result": "fail"}
        failed = resume_plan({"pending_decisions": 0, "builds": [build], "mv_results": [fail]})
        self.assertEqual((failed["start"], failed["state_unknown"]), ([], False))
        self.assertTrue(any("Mechanical Verification failed" in s for s in failed["next_steps"]))
        others = ({"head_sha": SHA_B}, {"unit": "v"}, {"branch": "g"}, {"repo": "other"}, {"pr_number": 7})
        for other in others:
            plan = resume_plan({"pending_decisions": 0, "builds": [build], "mv_results": [{**fail, **other}]})
            self.assertEqual(len(plan["start"]), 1, other)

    def test_only_the_newest_mechanical_verification_result_of_an_identity_counts(self):
        """A later pass (or pending run) at the same target, head and Unit supersedes an earlier failure, and a
        later failure supersedes an earlier pass (advisory evidence-integrity finding, t_72020144)."""
        from factonio.verification.pause import resume_plan

        build = {"card_id": "t_a", "repo": "r", "branch": "f", "unit": "u", "recorded_head": SHA_A}
        mv = {"repo": "r", "branch": "f", "head_sha": SHA_A, "unit": "u"}
        for results, started in ((["fail", "pass"], 1), (["fail", "pending"], 1), (["pass", "fail"], 0),
                                 (["fail", "pass", "fail"], 0)):
            plan = resume_plan({"pending_decisions": 0, "builds": [build],
                                "mv_results": [{**mv, "result": r} for r in results]})
            self.assertEqual((len(plan["start"]), plan["failed"] == ["t_a"]), (started, not started), results)
            self.assertEqual(any("Mechanical Verification failed" in s for s in plan["next_steps"]), not started)

    def test_a_round_counts_only_with_every_required_card(self):
        from factonio.verification.pause import round_card_ids

        lanes = [{"verify_code_task_id": "c1", "verify_behavior_task_id": "b1"},
                 {"verify_code_task_id": "c2", "verify_behavior_task_id": "b2"}]
        for evidence, ids in (
                ({"verify_code_task_id": "c", "verify_behavior_task_id": "b"}, ["c", "b"]),
                ({"verify_code_task_id": "c", "verify_behavior_task_id": None, "blackbox_mode": "mechanical_only"},
                 ["c"]),
                ({"verify_code_task_id": "c", "verify_behavior_task_id": None}, None),
                ({"verify_code_task_id": None, "verify_behavior_task_id": "b"}, None),
                ({"verify_code_task_id": "c1", "verify_behavior_task_id": "b1", "panel_lanes": lanes},
                 ["c1", "b1", "c2", "b2"]),
                ({"panel_lanes": [lanes[0], {"verify_code_task_id": "c2"}]}, None),
                ({"panel_lanes": [lanes[0], "junk"]}, None)):
            with self.subTest(evidence=evidence):
                self.assertEqual(round_card_ids(evidence), ids)
        pair = {"verify_code_task_id": "c", "verify_behavior_task_id": "b"}
        required, advisory = {"role": "required", "card_id": "s1"}, {"role": "advisory", "card_id": None}
        for roster, ids in (({"reviewers": [required, advisory]}, ["c", "b", "s1"]),
                            ({"reviewers": [{**required, "card_id": None}, advisory]}, None),
                            ({"reviewers": [required, "junk"]}, None), ({"reviewers": None}, None), ("junk", None)):
            with self.subTest(roster=roster):
                self.assertEqual(round_card_ids({**pair, "specialists": roster}), ids)

    def test_any_unknown_fact_refuses(self):
        """UC14: a due Build with neither a recorded head nor a resolvable branch refuses, naming the Build."""
        from factonio.verification.pause import resume_plan

        no_head = {"card_id": "t_nohead", "branch": "f", "recorded_head": None}
        for facts in ({"pending_decisions": None}, {"pending_decisions": -1},
                      {"pending_decisions": 0, "builds": [no_head]},
                      {"pending_decisions": 0, "builds": [{**no_head, "live_head": "nope"}]}):
            with self.subTest(facts=facts):
                self.assertTrue(resume_plan(facts)["state_unknown"])
        self.assertIn("t_nohead", resume_plan({"pending_decisions": 0, "builds": [no_head]})["unknown"][0])
        fallback = resume_plan({"pending_decisions": 0, "builds": [{**no_head, "live_head": SHA_B}]})
        self.assertEqual([s["head_sha"] for s in fallback["start"]], [SHA_B])

    def test_forge_operations_keep_only_sent_writes_after_the_start(self):
        from factonio.verification.pause import forge_operations

        rows = [{"decision": "publish_change", "result": "published", "ts": "2026-01-02", "card_id": "t_1",
                 "evidence": {"url": "https://x/pull/1", "head_sha": SHA_A}},
                {"decision": "land_change", "result": "refused", "ts": "2026-01-03", "evidence": {}},
                {"decision": "restack_change", "result": "continuous", "ts": "2026-01-03",
                 "evidence": {"new_head_sha": SHA_B}},
                {"decision": "publish_change", "result": "published", "ts": "2025-12-31", "evidence": {}},
                {"decision": "land_change", "result": "merged", "ts": "2026-01-01", "evidence": {}},
                {"decision": "note", "result": "published", "ts": "2026-01-04", "evidence": {}}]
        self.assertEqual(forge_operations(rows, "2026-01-01"), [
            {"card_id": None, "kind": "restack_change", "url": None, "head_sha": SHA_B},
            {"card_id": "t_1", "kind": "publish_change", "url": "https://x/pull/1", "head_sha": SHA_A},
            {"card_id": None, "kind": "land_change", "url": None, "head_sha": None}])

    def test_only_a_finished_resume_starts_the_forge_window(self):
        from factonio.verification.pause import forge_window_start

        def resume(ts: str, pause: str) -> dict[str, Any]:
            return {"decision": "resume_workstream", "ts": ts, "evidence": {"pause_decision_id": pause}}

        rows = [resume("2026-01-01", "d_p1"), resume("2026-01-03", "d_p2")]
        self.assertEqual((forge_window_start(rows, None), forge_window_start(rows, "d_p2"),
                          forge_window_start(rows[1:], "d_p2"), forge_window_start([], None)),
                         ("2026-01-03", "2026-01-01", "", ""))


class TestPauseDecisionsReserved(unittest.TestCase):
    def test_names_are_reserved_and_classified(self):
        from factonio import trail
        from factonio.projections import taxonomy

        for name in ("pause_workstream", " Resume_Workstream "):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "reserved"):
                trail.validate_user_decision(name)
        self.assertEqual(taxonomy.classify("pause_workstream"),
                         taxonomy.Classification("pause_workstream", "Workstream paused", "lifecycle", "key"))
        self.assertEqual(taxonomy.classify_result("resumed"), ("Resumed", "info"))

    def test_the_note_tool_cannot_write_either_name(self):
        from factonio import trail

        with isolated_hermes_home(stores=True):
            for name in ("pause_workstream", "resume_workstream"):
                with self.assertRaises(ValueError):
                    trail.log_decision(name, workstream=WS, reject_reserved=True)
            self.assertEqual(_rows("pause_workstream"), [])


class TestPauseRealDispatchBoundary(unittest.TestCase):
    """Each pause guarantee through the real Hermes dispatcher (`dispatch_once`); Factonio runs no hook."""

    def test_pause_during_an_active_build(self):
        """UC1: the running Build finishes with its commit, the queued Card stays unstarted, Verify is refused."""
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_actions as A, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            head = _branch(repo, "feat/b")
            with _board() as conn:
                running = _create(conn, "[build] running")
                kb.claim_task(conn, running)
                queued = _create(conn, "[define] queued", skill="factonio:define")
                child = _create(conn, "[build] after", parents=[running])
            res = A.pause_workstream(WS)
            self.assertEqual(([r["card_id"] for r in res["running"]], res["held"]), ([running], [queued, child]))
            for tick in range(4):
                with self.subTest(tick=tick):
                    self.assertEqual(_dispatch(1), [])
            _finish_build(running, entry, "feat/b", head)
            self.assertEqual((_dispatch(3), _status(running), _status(queued), _status(child)),
                             ([], "done", "todo", "todo"))
            with self.assertRaisesRegex(ValueError, f"is paused \\(decision {res['decision_id']}\\)"):
                spawn_verification_pair(entry["slug"], WS, branch="feat/b", head_sha=head, impl_card_id=running)
            self.assertEqual((len(_rows("pause_workstream")), _rows("spawn_verify")), (1, []))

    def test_card_unblocked_while_paused_stays_held(self):
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                blocked = _create(conn, "[build] blocked")
                kb.block_task(conn, blocked, reason="ask", kind="needs_input")
            self.assertEqual(A.pause_workstream(WS)["held"], [blocked])
            with _board() as conn:
                kb.unblock_task(conn, blocked)
            self.assertEqual(_dispatch(3), [])
            self.assertEqual(_status(blocked), "todo")

    def test_card_started_while_pause_links_is_reported_running(self):
        """UC28: a real dispatcher tick while pause links its holds, before the row commits, starts Q: both pauses
        list Q under `running`, the repeated pause holds a still-queued Card, and Q's completion or block is
        recorded."""
        from factonio.orchestrator import pause_actions as A

        for outcome in ("complete", "block"):
            with self.subTest(outcome=outcome), isolated_hermes_home(stores=True):
                with _board() as conn:
                    q = _create(conn, "[build] queued")
                started, first = _pause_with_a_tick_while_linking()
                self.assertEqual((started, first["ok"], [r["card_id"] for r in first["running"]], first["held"]),
                                 ([q], True, [q], []))
                self.assertEqual(first["running"][0]["phase"], "build")
                with _board() as conn:
                    leaked = _create(conn, "[build] leaked")  # a queued Card nothing holds yet
                second = A.pause_workstream(WS)
                self.assertEqual((second["already_paused"], second["decision_id"], len(_rows("pause_workstream"))),
                                 (True, first["decision_id"], 1))
                self.assertEqual(([r["card_id"] for r in second["running"]], second["held"]), ([q], [leaked]))
                self.assertEqual(_dispatch(3), [])
                _end(q, outcome)
                self.assertEqual((_status(q), _dispatch(3), _status(leaked)),
                                 ("done" if outcome == "complete" else "blocked", [], "todo"))

    def test_card_started_while_pause_links_that_blocks_before_the_reread_refuses_the_pause(self):
        """UC28 variant (Code Check reject at 070423bd): the Card the tick started blocks before the re-read, so it
        is neither running nor held; pause undoes the hold, refuses with state_unknown naming it and records no
        row; the owner's next pause holds it."""
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                q = _create(conn, "[build] queued")
            with self.assertRaisesRegex(StateUnknown, f"state_unknown: .*{q}.*already running"):
                _pause_with_a_tick_while_linking(block_started=True)
            self.assertEqual((_status(q), _open_holds(), _rows("pause_workstream")), ("blocked", [], []))
            again = A.pause_workstream(WS)
            self.assertEqual((again["ok"], again["already_paused"], again["running"], again["held"]),
                             (True, False, [], [q]))
            self.assertEqual(len(_rows("pause_workstream")), 1)

    def test_pause_persists_across_a_store_reopen_in_a_fresh_process(self):
        from factonio.orchestrator import pause_actions as A

        script = (
            "import json\nfrom unittest import mock\n"
            "from hermes_cli import kanban_db_dispatch as kbd\nfrom hermes_cli.kanban_db_connect import connect_closing\n"
            "from factonio.orchestrator import pause as P\nspawned = []\n"
            "with connect_closing() as conn, mock.patch.object(kbd, '_profile_exists_fn', return_value=None):\n"
            "    for _ in range(3):\n"
            "        kbd.dispatch_once(conn, spawn_fn=lambda t, w, board=None: spawned.append(t.id) or 0)\n"
            "print(json.dumps({'spawned': spawned, 'paused': P.pause_snapshot(%r) is not None}))\n" % WS)
        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
                other = _create(conn, "[build] other", ws=OTHER)
            A.pause_workstream(WS)
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
            out = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120,
                                 check=True)
            self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1]), {"spawned": [other], "paused": True})
            self.assertEqual(_status(queued), "todo")

    def test_another_workstream_dispatches_and_creates_cards(self):
        """UC20: W is paused, W3 dispatches in the same tick and still gets new Cards."""
        from factonio.orchestrator import pause_actions as A, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            with _board() as conn:
                queued = _create(conn, "[build] queued")
                other = _create(conn, "[build] other", ws=OTHER)
            A.pause_workstream(WS)
            self.assertEqual(_dispatch(1), [other])
            created = spawn_build_card(entry["slug"], OTHER, "u", "body")
            self.assertEqual((_status(queued), _status(other), _status(created["task_id"])),
                             ("todo", "running", "ready"))

    def test_cards_hermes_requeues_or_a_worker_creates_are_held_by_pausing_again(self):
        """UC18: pause does not hold a re-queued running Card or a worker's own `kanban_create`; pausing again does."""
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                requeued = _create(conn, "[build] crashed later")
                kb.claim_task(conn, requeued)
                queued = _create(conn, "[build] queued")
            first = A.pause_workstream(WS)
            self.assertEqual(first["held"], [queued])
            with _board() as conn:
                self.assertTrue(kb.reclaim_task(conn, requeued, reason="worker crashed"))
                direct = kb.create_task(conn, title="[build] direct", assignee="factonio", tenant=WS)
            self.assertEqual((_status(requeued), _status(direct)), ("ready", "ready"))
            again = A.pause_workstream(WS)
            self.assertEqual((again["already_paused"], again["decision_id"]), (True, first["decision_id"]))
            self.assertEqual(sorted(again["held"]), sorted([requeued, queued, direct]))
            self.assertEqual((_dispatch(3), [_status(c) for c in (requeued, direct)]), ([], ["todo", "todo"]))
            self.assertEqual(len(_rows("pause_workstream")), 1)


class TestSpawnRefusalsWhilePaused(unittest.TestCase):
    def test_every_spawn_path_refuses_with_no_card(self):
        from factonio.arena import arena
        from factonio.orchestrator import pause_actions as A, spawn_build_card, spawn_design_card, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            with _board() as conn:
                _create(conn, "[build] seed")
            decision = A.pause_workstream(WS)["decision_id"]
            calls = {
                "build": lambda: spawn_build_card(entry["slug"], WS, "u", "body"),
                "design": lambda: spawn_design_card(entry["slug"], WS),
                "verify": lambda: spawn_verification_pair(entry["slug"], WS, branch="f", head_sha=SHA_A),
                "arena": lambda: arena.spawn_arena(entry["slug"], WS, "request", candidate_models=PANEL),
            }
            before = _count()
            for name, call in calls.items():
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"paused \\(decision {decision}\\)"):
                    call()
            self.assertEqual(_count(), before)
            self.assertEqual(_rows("spawn_build") + _rows("spawn_verify"), [])

    def test_an_arena_whose_derived_workstream_is_paused_refuses(self):
        from factonio.arena import arena
        from factonio.foundation.validators import make_workstream
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            derived = make_workstream(entry["slug"], label="request")
            with _board() as conn:
                _create(conn, "[build] seed", ws=derived)
            decision = A.pause_workstream(derived)["decision_id"]
            before = _count()
            with self.assertRaisesRegex(ValueError, f"paused \\(decision {decision}\\)"):
                arena.spawn_arena(entry["slug"], None, "request", candidate_models=PANEL)
            self.assertEqual(_count(), before)

    def test_verify_cli_refuses_and_exits_1(self):
        from factonio.entrypoints.commands_workstreams import handle_verify
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            with _board() as conn:
                _create(conn, "[build] seed")
            A.pause_workstream(WS)
            args = argparse.Namespace(repo=entry["slug"], workstream=WS, pr_number=None, branch="f", head_sha=SHA_A,
                                      base_branch=None, impl_card_id=None, run_hint=None, rigor=None,
                                      gate_verify_on_ci=None, mechanical_only=False, has_ui=None, unit=None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                handle_verify(args, True, PLUGIN_ROOT)
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("is paused", json.loads(out.getvalue())["error"])


class TestOneCardCreationPoint(unittest.TestCase):
    """`create_workstream_task` is the only Card creation point: it needs `kanban_spawn_lock` and refuses a paused
    Workstream there, so a pause recorded between any spawn path's preflight and its Cards creates zero Cards."""

    def test_creation_needs_the_spawn_lock_of_its_own_board(self):
        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation.store_kanban import (
            CardCreationRefused,
            CardStateUnknown,
            create_workstream_task,
            open_board,
            resolve_kanban_db_path,
        )

        with isolated_hermes_home(stores=True) as home:
            with _board() as conn:
                with self.assertRaisesRegex(CardCreationRefused, "kanban_spawn_lock"):
                    create_workstream_task(conn, workstream=WS, title="[build] unlocked", assignee="factonio")
                with kanban_spawn_lock(home / "other" / "kanban.db"), \
                        self.assertRaisesRegex(CardCreationRefused, "kanban_spawn_lock"):
                    create_workstream_task(conn, workstream=WS, title="[build] another board's lock",
                                           assignee="factonio")
            with kanban_spawn_lock(resolve_kanban_db_path(None)), _board() as conn, \
                    self.assertRaisesRegex(CardCreationRefused, "open_board"):
                create_workstream_task(conn, workstream=WS, title="[build] create-capable", assignee="factonio")
            self.assertEqual(_count(), 0)
            with kanban_spawn_lock(resolve_kanban_db_path(None)), open_board() as conn:
                create_workstream_task(conn, workstream=WS, title="[build] locked", assignee="factonio")
                create_workstream_task(conn, workstream=WS, title="[build] same spawn", assignee="factonio")
            self.assertEqual(_count(), 2)  # one spawn's own Cards are not a lost history
            self.assertEqual(len(_rows("workstream_board")), 1)  # its first Card recorded the board in the Trail
            from hermes_cli import kanban_db as kb

            with kanban_spawn_lock(resolve_kanban_db_path(None)), open_board() as conn:
                create_workstream_task(conn, workstream=WS, title="[build] later", assignee="factonio")
                kb.create_task(conn, title="[build] lost", assignee="factonio", tenant="lost-ws")  # no Trail entry
            with kanban_spawn_lock(resolve_kanban_db_path(None)), open_board() as conn, \
                    self.assertRaisesRegex(CardStateUnknown, "has Cards but no Decision Trail entries"):
                create_workstream_task(conn, workstream="lost-ws", title="[build] after", assignee="factonio")
            self.assertEqual(_count(), 4)

    def test_only_the_hold_and_the_owners_resume_of_that_pause_are_exempt(self):
        """Review finding 12: the hold exemption is the owner's own hold operation, and the resume exemption needs
        the owner's running resume of that pause (its row recorded, the hold still open), a Verification Card and
        that pause's open hold Card as parent."""
        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation import store_kanban as sk
        from factonio.foundation.vocabulary import PAUSE_HOLD_KEY_PREFIX
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                seed = _create(conn, "[build] seed")
                done = _create(conn, "[define] done", skill="factonio:define")
            decision = A.pause_workstream(WS)["decision_id"]
            [hold_id] = _open_holds()
            hold = {"title": "[pause] x", "initial_status": "blocked",
                    "idempotency_key": f"{PAUSE_HOLD_KEY_PREFIX}{decision}:9"}
            before = _count()
            card = {"workstream": WS, "title": "[verify:code] x", "assignee": "factonio", "parents": [hold_id]}
            lock = partial(kanban_spawn_lock, sk.resolve_kanban_db_path(None))
            with lock(), sk.open_board() as conn:
                for kw, error in (({}, f"paused \\(decision {decision}\\)"),
                                  ({"resume_of": decision}, "owner's own resume"),
                                  ({"resume_of": decision, "parents": []}, "child of the pause hold")):
                    with self.subTest(kw=kw), self.assertRaisesRegex(sk.CardCreationRefused, error):
                        sk.create_workstream_task(conn, **{**card, **kw})
                for bad, error in (({"assignee": "factonio"}, "hold exemption"), ({"initial_status": "ready"}, "hold"),
                                   ({"idempotency_key": "other"}, "hold exemption"), ({}, "owner's own pause")):
                    with self.subTest(bad=bad), self.assertRaisesRegex(sk.CardCreationRefused, error):
                        sk.create_workstream_task(conn, workstream=WS, pause_hold=True, **{**hold, **bad})
                with sk.owner_action(WS, decision):
                    with self.assertRaisesRegex(sk.CardCreationRefused, f"no resume of pause {decision}"):
                        sk.create_workstream_task(conn, **card, resume_of=decision)  # no resume is running
                    self.assertTrue(sk.create_workstream_task(conn, workstream=WS, pause_hold=True, **hold))
                    with sk.owner_action(WS, "d_other"), self.assertRaisesRegex(sk.CardCreationRefused, "paused"):
                        sk.create_workstream_task(conn, **card, resume_of="d_other")
                self.assertEqual(_count(), before)
            A.record_pause_once("resume_workstream", workstream=WS, actor="cli", why="resume", result="resumed",
                                evidence={"pause_decision_id": decision}, repo="")
            with lock(), sk.open_board() as conn, sk.owner_action(WS, decision):
                for kw, error in (({"title": "[build] x", "skills": ["factonio:build"]}, "only Verification Cards"),
                                  ({"parents": [done]}, "child of that pause's open hold Card")):
                    with self.subTest(kw=kw), self.assertRaisesRegex(sk.CardCreationRefused, error):
                        sk.create_workstream_task(conn, **{**card, **kw}, resume_of=decision)
                resumed = sk.create_workstream_task(conn, **card, resume_of=decision)
                for gate, error in (([], "no pause gate"), ([mock.Mock(side_effect=OSError("disk"))], "cannot be read")):
                    with self.subTest(error=error), mock.patch.object(sk, "_CARD_GATE", gate), \
                            self.assertRaisesRegex(sk.CardStateUnknown, error):
                        sk.create_workstream_task(conn, workstream=OTHER, title="[build] other", assignee="factonio")
            self.assertEqual((_count(), _status(resumed), _status(seed)), (before + 1, "todo", "todo"))

    def test_only_start_creates_a_missing_trail_and_only_with_its_entry_before_its_first_card(self):
        """UC19 and its counterpart: a fresh install creates the Trail; Cards without a Trail are lost state."""
        from factonio import trail
        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A, spawn_build_card, start_workstream
        from factonio.orchestrator import pause_resume as R

        with isolated_hermes_home(stores=True) as home:
            entry = _register_repo(home)[1]
            path = trail.trail_db_path()
            path.unlink()  # a fresh install: an initialized board, no Factonio Card, no trail.db
            for refused in (A.pause_workstream, R.resume_workstream):
                with self.assertRaisesRegex(StateUnknown, "state_unknown: the Decision Trail trail.db is missing"):
                    refused(WS)
            with self.assertRaisesRegex(StateUnknown, "state_unknown"):
                spawn_build_card(entry["slug"], WS, "u", "body")
            self.assertEqual((_count(), path.exists()), (0, False))
            started = start_workstream(entry["slug"], "Fresh", mode="quick")
            rows = trail.query_decisions(limit=50)
            self.assertEqual([(r["decision"], r["card_id"]) for r in rows], [("start_workstream", started["task_id"])])
            self.assertEqual(_count(), 1)
            path.unlink()  # its Cards are on the board, its Trail entries are gone: lost state, never "never paused"
            ws = started["workstream"]
            with self.assertRaisesRegex(StateUnknown, "state_unknown"):
                spawn_build_card(entry["slug"], ws, "u", "body")
            with self.assertRaisesRegex(StateUnknown, "state_unknown"):
                start_workstream(entry["slug"], "Again", mode="quick")
            with self.assertRaisesRegex(StateUnknown, "state_unknown: the Decision Trail trail.db is missing"):
                A.pause_workstream(ws)
            self.assertEqual((_count(), path.exists()), (1, False))

    def test_a_missing_or_unreadable_trail_refuses_every_card_including_a_workstreams_first(self):
        """Regression (Behavior Check reject t_920c004a): no first-Card exception."""
        from factonio import trail
        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation import store_kanban as sk

        for damage in ("missing", "directory", "garbage"):
            with self.subTest(damage=damage), isolated_hermes_home(stores=True):
                with _board() as conn:
                    _create(conn, "[build] seed")
                path = trail.trail_db_path()
                path.unlink()
                if damage == "directory":
                    path.mkdir()
                elif damage == "garbage":
                    path.write_bytes(b"not a database" * 100)
                with kanban_spawn_lock(sk.resolve_kanban_db_path(None)), sk.open_board() as conn:
                    for ws in (WS, OTHER):  # OTHER has no Card on the board
                        with self.assertRaisesRegex(sk.CardStateUnknown, "state_unknown: the Decision Trail"):
                            sk.create_workstream_task(conn, workstream=ws, title="[build] late", assignee="factonio")
                self.assertEqual(_count(), 1)
                self.assertEqual(os.path.lexists(path), damage != "missing", "the Trail is never created")

    @contextlib.contextmanager
    def _paused_at_lock(self, module: Any, ws: str = WS) -> Iterator[None]:
        """Record the owner's pause right before ``module`` takes `kanban_spawn_lock`: after every preflight."""
        from factonio.config import config
        from factonio.orchestrator import pause_actions as A

        real = config.kanban_spawn_lock

        @contextlib.contextmanager
        def pause_then_lock(path: Any) -> Iterator[None]:
            self.assertTrue(A.pause_workstream(ws)["ok"])
            with real(path):
                yield

        with mock.patch.object(module, "kanban_spawn_lock", pause_then_lock):
            yield

    def _refused_with_no_card(self, call: Any, ws: str = WS) -> None:
        before = _count()
        with self.assertRaisesRegex(ValueError, "is paused \\(decision d_"):
            call()
        self.assertEqual((_count(), _rows("pause_workstream", ws)[0]["result"]), (before, "paused"))

    def test_a_pause_between_preflight_and_creation_creates_no_build_design_or_start_card(self):
        from factonio.foundation.validators import make_workstream
        from factonio.orchestrator import build, design, spawn_build_card, spawn_design_card, start, start_workstream

        paths = {
            "build": (build, lambda slug: spawn_build_card(slug, WS, "u", "body")),
            "design": (design, lambda slug: spawn_design_card(slug, WS)),
            "start": (start, lambda slug: start_workstream(slug, "request", issue_number=7)),
        }
        for name, (module, call) in paths.items():
            with self.subTest(path=name), isolated_hermes_home(stores=True) as home:
                _repo, entry = _register_repo(home)
                ws = make_workstream(entry["slug"], issue_number=7) if name == "start" else WS
                with _board() as conn:
                    _create(conn, "[build] seed", ws=ws)
                with self._paused_at_lock(module, ws):
                    self._refused_with_no_card(partial(call, entry["slug"]), ws)
                self.assertEqual(_rows("spawn_build", ws) + _rows("spawn_design", ws), [])
                self.assertEqual([r["why"] for r in _rows("start_workstream", ws)], ["seed"])

    def test_start_records_its_trail_entry_before_its_first_card(self):
        from factonio import trail
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            entry = _register_repo(home)[1]
            real, seen = trail.log_decision_once, []

            def log(*args: Any, **kwargs: Any) -> Any:
                with _board() as other:  # what any other reader of the board sees while the row is written
                    seen.append(other.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
                return real(*args, **kwargs)

            with mock.patch("factonio.trail.log_decision_once", side_effect=log):
                started = start_workstream(entry["slug"], "Ordered", mode="quick")
            [row] = _rows("start_workstream", started["workstream"])
            self.assertEqual((seen, _count(), row["card_id"]), ([0], 1, started["task_id"]))

    def test_a_pause_during_arena_preparation_creates_no_card(self):
        """Regression (Code Check reject t_e55fb3e5): the pause lands right after the real validation returns."""
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                self._arena_paused_after_validation(explicit)

    def _arena_paused_after_validation(self, explicit: bool) -> None:
        from factonio.arena import arena
        from factonio.foundation.validators import make_workstream
        from factonio.orchestrator import pause_actions as A

        real = arena.validate_spawn_arena
        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            ws = WS if explicit else make_workstream(entry["slug"], label="request")
            with _board() as conn:
                _create(conn, "[build] seed", ws=ws)

            def validate_then_pause(*args: Any, **kwargs: Any) -> Any:
                spec = real(*args, **kwargs)
                self.assertTrue(A.pause_workstream(ws)["ok"])
                return spec

            with mock.patch.object(arena, "validate_spawn_arena", side_effect=validate_then_pause):
                self._refused_with_no_card(lambda: arena.spawn_arena(
                    entry["slug"], ws if explicit else None, "request", candidate_models=PANEL), ws)
            self.assertEqual(_rows("spawn_arena", ws), [])
            self.assertEqual(list((home / "plugin-data").rglob("manifest.json")), [])

    def test_a_pause_before_a_deferred_arena_judge_creates_no_card(self):
        from hermes_cli import kanban_db as kb

        from factonio.arena import arena

        with isolated_hermes_home(stores=True) as home:
            _repo, entry = _register_repo(home)
            _known(WS)
            res = arena.spawn_arena(entry["slug"], WS, "request", candidate_models=PANEL, auto_judge=False)
            with _board() as conn:
                for card in res["candidate_task_ids"]:
                    kb.complete_task(conn, card, result="ok", summary="done", force=True)
            with self._paused_at_lock(arena):
                self._refused_with_no_card(lambda: arena.evaluate_arena(
                    arena_id=res["arena_id"], spawn_judge=True, judge_model="google/gemini-2.5-pro"))
            self.assertIsNone(arena.evaluate_arena(arena_id=res["arena_id"])["judge"])

    def test_a_pause_during_the_gate_creates_no_card_of_any_lane(self):
        """Standard, Panel and specialist lanes: the pause lands while the Mechanical Verification gate runs."""
        from factonio import orchestrator
        from factonio.config.config import list_repos, save_repos_store
        from factonio.orchestrator import pause_actions as A
        from tests._mechanical_verify import skipped_mechanical_verify

        reviewer = {"id": "maint", "name": "Maintainability", "role": "required", "brief": "Flag duplication.",
                    "model": None}
        for rigor, panel in (("standard", None), ("high", PANEL)):
            with self.subTest(rigor=rigor), isolated_hermes_home(stores=True) as home:
                repo, entry = _register_repo(home)
                head = _branch(repo, "feat")
                repos = list_repos()
                repos[entry["slug"]]["specialist_reviewers"] = [reviewer]
                save_repos_store(repos)
                with _board() as conn:
                    _create(conn, "[build] seed")

                def gate(*args: Any, **kwargs: Any) -> dict[str, Any]:
                    self.assertTrue(A.pause_workstream(WS)["ok"])
                    return skipped_mechanical_verify(*args, **kwargs)

                with mock.patch("factonio.orchestrator.run_mechanical_verify", side_effect=gate):
                    self._refused_with_no_card(partial(
                        orchestrator.spawn_verification_pair, entry["slug"], WS, branch="feat", head_sha=head,
                        base_branch="main", rigor=rigor, panel_models=panel))
                self.assertEqual(_rows("spawn_verify"), [])


class TestResumeIsIdempotent(unittest.TestCase):
    def test_concurrent_and_repeated_resume_record_one_row(self):
        """UC3: one row, one decision id, the queued Card released once."""
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            A.pause_workstream(WS)
            results = _run_concurrently(*[partial(R.resume_workstream, WS)] * 4)
            again = R.resume_workstream(WS)
            self.assertEqual(len(_rows("resume_workstream")), 1)
            self.assertEqual(sorted(r["already_resumed"] for r in results), [False, True, True, True])
            self.assertEqual({r["decision_id"] for r in [*results, again]}, {_rows("resume_workstream")[0]["id"]})
            self.assertEqual((_status(queued), _open_holds()), ("ready", []))
            self.assertTrue(A.pause_workstream(WS)["ok"])
            self.assertEqual(len(_rows("pause_workstream")), 2)  # a new pause after a resume is a new row

    def test_resume_with_a_verification_due_starts_one_round_and_repeats_start_nothing(self):
        """UC3: the Build finished during the pause at a head that is still current."""
        from factonio.orchestrator import pause_resume as R

        with _paused_with_finished_build() as ctx:
            first = R.resume_workstream(WS)
            self.assertEqual((first["ok"], [c["phase"] for c in first["started"]]),
                             (True, ["verify-code", "verify-behavior"]))
            repeats = [R.resume_workstream(WS), *_run_concurrently(*[partial(R.resume_workstream, WS)] * 2)]
            self.assertEqual({(r["already_resumed"], r["decision_id"], len(r["started"])) for r in repeats},
                             {(True, first["decision_id"], 0)})
            self.assertEqual(([(c["head_sha"], c["unit"]) for c in ctx["calls"]], len(_rows("resume_workstream"))),
                             ([(ctx["head"], "unit-a")], 1))
            self.assertEqual(_status(ctx["queued"]), "ready")

    def test_a_crash_while_releasing_is_finished_by_the_next_resume(self):
        """UC7 under owner decision d_a94f36af5537: the row is recorded first and the hold is completed last, so a
        crash after one unblock leaves the hold open (round R1 held) and status Paused. The next resume archives R1,
        starts one fresh round R2, finishes the unblocks and writes no second row."""
        from hermes_cli import kanban_db as kb
        from factonio.orchestrator import pause_resume as R

        from factonio.orchestrator import spawn_build_card
        from factonio.orchestrator.panel import workstream_status

        real = kb.unblock_task
        with _paused_with_finished_build() as ctx:
            with _board() as conn:
                stopped = [_create(conn, f"[build] stopped {i}") for i in range(2)]
                for card in stopped:
                    kb.block_task(conn, card, kind="needs_input", reason=f"workstream_paused: feat@{SHA_A}")
            calls: list[str] = []

            def crash_on_second(conn: Any, task_id: str) -> bool:
                calls.append(task_id)
                if len(calls) == 2:
                    raise RuntimeError("crash between unblocks")
                return real(conn, task_id)

            with mock.patch.object(kb, "unblock_task", side_effect=crash_on_second):
                crashed = R.resume_workstream(WS)
            self.assertEqual((crashed["ok"], crashed["paused"], crashed["resume_incomplete"], crashed["blocked_by"]),
                             (False, True, True, "state_unknown"))
            self.assertIn("crash between unblocks", crashed["error"])
            first_round = [c["id"] for c in _verify_cards()]
            self.assertEqual((len(_open_holds()), len(_rows("resume_workstream")), _status(ctx["queued"])),
                             (1, 1, "todo"))
            self.assertEqual({_status(c) for c in first_round}, {"todo"})
            self.assertTrue(workstream_status(workstream=WS)["paused"])
            with self.assertRaisesRegex(ValueError, "is paused"):
                spawn_build_card(ctx["entry"]["slug"], WS, "u", "body")
            again = R.resume_workstream(WS)
            self.assertEqual((again["ok"], again["already_resumed"], len(_rows("resume_workstream"))), (True, False, 1))
            self.assertEqual(sorted(i["card_id"] for i in again["invalidated"]), sorted(first_round))
            self.assertEqual([_status(c) for c in [*first_round, *stopped]], ["archived"] * 2 + ["ready"] * 2)
            second_round = _verify_cards()
            self.assertEqual(sorted((c["title"].split()[0], c["status"]) for c in second_round),
                             [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])
            self.assertEqual(([c["card_id"] for c in again["started"]], len(ctx["calls"]), _open_holds()),
                             ([c["id"] for c in second_round], 2, []))

    def test_a_hold_crash_records_no_pause_and_on_a_paused_workstream_keeps_the_gate_closed(self):
        """Pause holds before it records: a first pause whose hold crashes undoes the hold, records nothing and
        refuses with ``state_unknown`` naming the board (review finding 16); a
        repeat pause whose hold crashes keeps the recorded pause (the creation gate stays closed) until the owner
        pauses again."""
        from hermes_cli import kanban_db as kb

        from factonio.foundation.store_kanban import CardStateUnknown
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            with mock.patch.object(kb, "link_tasks", side_effect=RuntimeError("crash")), \
                    self.assertRaises(CardStateUnknown) as first:  # one rollback path: undone, then state_unknown
                A.pause_workstream(WS)
            self.assertEqual((first.exception.workstream, _status(queued), _open_holds(), _rows("pause_workstream")),
                             (WS, "ready", [], []))
            self.assertIn("holding the queued Cards on the board kanban.db failed (crash)", str(first.exception))
            paused = A.pause_workstream(WS)
            with _board() as conn:
                late = _create(conn, "[build] queued after the pause")
            with mock.patch.object(A, "hold_cards", side_effect=RuntimeError("crash")):
                crashed = A.pause_workstream(WS)
            self.assertEqual((crashed["ok"], crashed["paused"], crashed["decision_id"], _status(late)),
                             (False, True, paused["decision_id"], "ready"))
            self.assertIn("run `hermes factonio pause", crashed["error"])
            again = A.pause_workstream(WS)
            self.assertEqual((again["already_paused"], again["held"], again["decision_id"]),
                             (True, [queued, late], paused["decision_id"]))
            self.assertEqual((len(_rows("pause_workstream")), _status(late)), (1, "todo"))


class TestPauseIsBoardScoped(unittest.TestCase):
    """Regression (Code Check rejects t_6ae9666b, t_74893a9d): the pause entry records its board; the hold lives and
    is released only there, and Card creation is refused on every board."""

    def test_holds_are_created_and_released_only_on_the_pause_board(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_boards import create_board

        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation import store_kanban as sk
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True):
            create_board("other")
            with _board() as conn:
                held = _create(conn, "[build] board A")
            with _board("other") as conn:
                elsewhere = _create(conn, "[build] board B")
            paused = A.pause_workstream(WS)
            [row] = _rows("pause_workstream")
            self.assertEqual(row["evidence"]["board"], os.path.realpath(sk.resolve_kanban_db_path(None)))
            again = A.pause_workstream(WS, board="other")
            self.assertEqual((again["already_paused"], again["decision_id"], again["held"]),
                             (True, paused["decision_id"], []))
            with _board("other") as conn:
                self.assertEqual(kb.get_task(conn, elsewhere).status, "ready")
            with kanban_spawn_lock(sk.resolve_kanban_db_path("other")), sk.open_board("other") as conn, \
                    self.assertRaisesRegex(sk.WorkstreamOnOtherBoard, "lives on board"):  # paused or not
                sk.create_workstream_task(conn, workstream=WS, title="[build] late", assignee="factonio")
            wrong = R.resume_workstream(WS, board="other")
            self.assertEqual((wrong["ok"], wrong["paused"], _rows("resume_workstream"), _status(held)),
                             (False, True, [], "todo"))
            self.assertIn("board", wrong["error"])
            with mock.patch.object(R, "release_holds", side_effect=OSError("disk I/O error")):
                self.assertTrue(R.resume_workstream(WS)["resume_incomplete"])  # recorded, hold still open
            with kanban_spawn_lock(sk.resolve_kanban_db_path("other")), sk.open_board("other") as conn, \
                    self.assertRaisesRegex(sk.WorkstreamOnOtherBoard, "lives on board"):  # paused or not
                sk.create_workstream_task(conn, workstream=WS, title="[build] late", assignee="factonio")
            self.assertEqual(A.pause_workstream(WS, board="other")["decision_id"], paused["decision_id"])
            done = R.resume_workstream(WS)
            self.assertEqual((done["ok"], _status(held)), (True, "ready"))
            self.assertEqual(_rows("resume_workstream")[0]["evidence"]["board"], row["evidence"]["board"])
            # One board per Workstream (owner decision d_26a3bed82418): the resume entry keeps it on its board.
            moved = A.pause_workstream(WS, board="other")
            self.assertEqual((moved["ok"], moved["blocked_by"], moved["workstream_board"], len(_rows("pause_workstream"))),
                             (False, "other_board", row["evidence"]["board"], 1))
            self.assertEqual(_status(held), "ready")


class TestResumeInvalidatesStaleEvidence(unittest.TestCase):
    def test_every_earlier_verify_card_is_archived_and_one_fresh_round_starts(self):
        """UC4: held Code Checks from before the pause, at an old head and at a still-current one, are archived with
        their reason recorded on the Card; one fresh full round starts at the Build's recorded head."""
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_actions as A, pause_resume as R
        from factonio.verification.pause import invalidated_reason

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            heads = {branch: _branch(repo, branch, f"{branch[-1]}.txt") for branch in ("feat/b", "feat/c")}
            old = heads["feat/c"]
            with _board() as conn:
                build = _create(conn, "[build] c", body="## Factonio Build Card\n- Unit: `api-guards`\n")
                kb.claim_task(conn, build)
                stale = _verify_card(conn, entry, "feat/c", old)
                current = _verify_card(conn, entry, "feat/b", heads["feat/b"])
            decision = A.pause_workstream(WS)["decision_id"]
            new = _branch(repo, "feat/c", "c.txt", "2")
            _finish_build(build, entry, "feat/c", new)
            calls: list[dict[str, Any]] = []

            def spawn(repo_spec: str, ws: str, **kw: Any) -> dict[str, Any]:
                calls.append({"repo": repo_spec, "ws": ws, **kw})
                return _fake_round(entry, kw)

            with mock.patch("factonio.orchestrator.spawn_verification_pair", side_effect=spawn):
                res = R.resume_workstream(WS)
                again = R.resume_workstream(WS)
            self.assertTrue(res["ok"], res)
            reason = invalidated_reason(decision)
            self.assertEqual(res["invalidated"], [{"card_id": stale, "reason": reason},
                                                  {"card_id": current, "reason": reason}])
            self.assertEqual((_status(stale), _status(current), res["released"]), ("archived", "archived", []))
            with _board() as conn:
                self.assertEqual([c.body for c in kb.list_comments(conn, stale)], [reason])
            self.assertEqual([(c["branch"], c["head_sha"], c["impl_card_id"], c["unit"], c["resume_of"]) for c in calls],
                             [("feat/c", new, build, "api-guards", decision)])
            self.assertEqual([c["phase"] for c in res["started"]], ["verify-code", "verify-behavior"])
            self.assertEqual((again["already_resumed"], again["started"], len(_verify_cards())), (True, [], 2))

    def test_pause_between_a_build_and_its_verify(self):
        """UC2: `verify` exits 1 naming the pause; resume starts exactly one real round for the Build's head."""
        from factonio.entrypoints.commands_workstreams import handle_verify
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        def verify_cards() -> list[tuple[str, str]]:
            with _board() as conn:
                return [(r[0].split()[0], r[1]) for r in conn.execute(
                    "SELECT title, status FROM tasks WHERE title LIKE '[verify:%' ORDER BY rowid")]

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            head = _branch(repo, "feat")
            with _board() as conn:
                build = _create(conn, "[build] feature")
            _finish_build(build, entry, "feat", head)
            decision = A.pause_workstream(WS)["decision_id"]
            args = argparse.Namespace(repo=entry["slug"], workstream=WS, pr_number=None, branch="feat", head_sha=head,
                                      base_branch="main", impl_card_id=build, run_hint=None, rigor=None,
                                      gate_verify_on_ci=None, mechanical_only=False, has_ui=None, unit=None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                handle_verify(args, True, PLUGIN_ROOT)
            self.assertEqual((cm.exception.code, verify_cards()), (1, []))
            self.assertIn(f"paused (decision {decision})", json.loads(out.getvalue())["error"])
            res = R.resume_workstream(WS)
            self.assertEqual((res["ok"], verify_cards()),
                             (True, [("[verify:code]", "ready"), ("[verify:behavior]", "ready")]))
            self.assertEqual((R.resume_workstream(WS)["started"], len(verify_cards())), ([], 2))


    def test_a_build_without_a_head_reads_its_branch_and_refuses_while_it_is_gone(self):
        """UC14: the Build recorded a branch but no commit and did not land; with its branch gone resume refuses
        naming the Build and changes nothing, and once the branch is back the held check is archived and one fresh
        round starts at the branch head."""
        from hermes_cli import kanban_db as kb

        from factonio.foundation.vocabulary import StateUnknown
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            with _board() as conn:
                build = _create(conn, "[build] n")
                kb.claim_task(conn, build)
                held = _verify_card(conn, entry, "feat/n", None)
            A.pause_workstream(WS)
            with _board() as conn:
                kb.complete_task(conn, build, result="ok", summary="no head", force=True,
                                 metadata={"branch": "feat/n", "repo": entry["repo"]})
            before = _rows("pause_workstream") + _rows("resume_workstream")
            with self.assertRaisesRegex(StateUnknown, f"state_unknown: .*build {build} recorded no head") as refused:
                R.resume_workstream(WS)
            self.assertEqual((refused.exception.blocked_by, refused.exception.workstream), ("state_unknown", WS))
            self.assertEqual((_rows("pause_workstream") + _rows("resume_workstream"), _status(held), len(_open_holds())),
                             (before, "todo", 1))
            head = _branch(repo, "feat/n")
            with mock.patch("factonio.orchestrator.spawn_verification_pair",
                            side_effect=lambda _r, _w, **kw: _fake_round(entry, kw)) as spawn:
                done = R.resume_workstream(WS)
            self.assertEqual((done["ok"], _status(held), spawn.call_args.kwargs["head_sha"]), (True, "archived", head))

    def test_two_units_at_one_commit_each_get_their_own_round(self):
        """UC15: Unit B's completed round at the same commit does not stand in for Unit A's."""
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_resume as R

        with _paused_with_finished_build("unit-a") as ctx:
            with _board() as conn:
                other = _create(conn, "[build] b", body="## Factonio Build Card\n- Unit: `unit-b`\n")
                kb.claim_task(conn, other)
            _finish_build(other, ctx["entry"], "feat/c", ctx["head"])
            _fake_round(ctx["entry"], {"branch": "feat/c", "head_sha": ctx["head"], "unit": "unit-b"}, done=True)
            res = R.resume_workstream(WS)
            self.assertEqual([(c["unit"], c["head_sha"]) for c in ctx["calls"]], [("unit-a", ctx["head"])])
            self.assertEqual([c["phase"] for c in res["started"]], ["verify-code", "verify-behavior"])

    def test_an_unfinished_or_partial_round_at_the_same_identity_leaves_the_unit_due(self):
        """A round counts only when every required Card is ``done``: one missing a Card, or one still running, does
        not, so its Unit gets a fresh round."""
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_resume as R

        for variant in ("partial", "unfinished"):
            with self.subTest(variant=variant), _paused_with_finished_build() as ctx:
                first = _fake_round(ctx["entry"], {"branch": "feat/c", "head_sha": ctx["head"], "unit": "unit-a"},
                                    done=variant == "unfinished")
                with _board() as conn:
                    if variant == "partial":  # its Behavior Check is gone: that round is not complete
                        kb.archive_task(conn, first["verify_behavior_task_id"])
                    else:  # its Code Check was reopened: not every required Card is done
                        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (first["verify_code_task_id"],))
                        conn.commit()
                R.resume_workstream(WS)
                self.assertEqual([c["head_sha"] for c in ctx["calls"]], [ctx["head"]])

    def test_a_verify_card_blocked_during_the_pause_is_archived_never_unblocked(self):
        """UC22: Code Check V for h1 was running at the pause and blocked with ``workstream_paused:``; Build B2 on
        the same Unit and branch then recorded h2. V is archived and listed as invalidated, never unblocked, and the
        fresh round targets h2."""
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            h1 = _branch(repo, "feat/u")
            with _board() as conn:
                check = _verify_card(conn, entry, "feat/u", h1, "unit-u")
                build = _create(conn, "[build] u2", body="## Factonio Build Card\n- Unit: `unit-u`\n")
                for card in (check, build):
                    kb.claim_task(conn, card)
            A.pause_workstream(WS)
            with _board() as conn:
                kb.block_task(conn, check, kind="needs_input", reason=f"workstream_paused: feat/u@{h1}")
            h2 = _branch(repo, "feat/u", "f.txt", "2")
            _finish_build(build, entry, "feat/u", h2)
            with mock.patch("factonio.orchestrator.spawn_verification_pair",
                            side_effect=lambda _r, _w, **kw: _fake_round(entry, kw)) as spawn:
                res = R.resume_workstream(WS)
            self.assertTrue(res["ok"], res)
            self.assertEqual(([i["card_id"] for i in res["invalidated"]], res["unblocked"], _status(check)),
                             ([check], [], "archived"))
            self.assertEqual([c.kwargs["head_sha"] for c in spawn.call_args_list], [h2])
            self.assertNotIn(h1, " ".join(c["title"] for c in _verify_cards()))

    def test_a_half_created_round_is_archived_and_replaced_by_one_full_round(self):
        """UC23: an ordinary Verify created Code Check C0 for h, then failed before its Behavior Check (no
        ``spawn_verify`` row); C0 was held. Resume archives C0 and creates one fresh pair for h, released together."""
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True) as home:
            repo, entry = _register_repo(home)
            head = _branch(repo, "feat")
            with _board() as conn:
                build = _create(conn, "[build] feature")
            _finish_build(build, entry, "feat", head)
            with _board() as conn:
                half = _verify_card(conn, entry, "feat", head)
            A.pause_workstream(WS)
            res = R.resume_workstream(WS)
            self.assertTrue(res["ok"], res)
            self.assertEqual(([i["card_id"] for i in res["invalidated"]], _status(half)), ([half], "archived"))
            self.assertEqual(sorted((c["title"].split()[0], c["status"]) for c in _verify_cards()),
                             [("[verify:behavior]", "ready"), ("[verify:code]", "ready")])
            self.assertEqual(sorted(c["card_id"] for c in res["started"]), sorted(c["id"] for c in _verify_cards()))

    def test_a_verify_card_that_appears_while_resume_runs_is_archived_before_release(self):
        from hermes_cli import kanban_db as kb

        from factonio.orchestrator import pause_resume as R

        with _paused_with_finished_build() as ctx:
            late: list[str] = []

            def spawn(repo_spec: str, ws: str, **kw: Any) -> dict[str, Any]:
                with _board() as conn:  # a worker creates a check directly through Hermes meanwhile
                    late.append(kb.create_task(conn, title="[verify:code] late", assignee="factonio", tenant=WS,
                                               skills=["factonio:verify-code"]))
                return _fake_round(ctx["entry"], kw)

            with mock.patch("factonio.orchestrator.spawn_verification_pair", side_effect=spawn):
                res = R.resume_workstream(WS)
            self.assertEqual((res["ok"], _status(late[0])), (True, "archived"))
            self.assertIn(late[0], [i["card_id"] for i in res["invalidated"]])
            self.assertEqual(len(_verify_cards()), 2)


class TestResumeGrantsNoApproval(unittest.TestCase):
    def test_resume_writes_no_approval_and_reports_pending(self):
        """UC21: every pending decision stays pending, and resume reads no earlier resume's evidence."""
        from factonio import trail
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                _create(conn, "[build] queued")
            A.pause_workstream(WS)
            with mock.patch.object(R, "_pending_decisions", return_value=2):
                res = R.resume_workstream(WS)
            self.assertEqual(res["pending_decisions"], 2)
            self.assertTrue(any("approved none" in s for s in res["next_steps"]))
            names = {r["decision"] for r in trail.query_decisions(workstream=WS, limit=500)}
            self.assertEqual(names, {"start_workstream", "pause_workstream", "resume_workstream"})


class TestOwnerOnlyAndCli(unittest.TestCase):
    def test_worker_context_refuses_with_no_state_change(self):
        from factonio.orchestrator import pause_actions as A, pause_resume as R

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                for fn in (A.pause_workstream, R.resume_workstream):
                    res = fn(WS)
                    self.assertFalse(res["ok"])
                    self.assertIn("owner-only", res["error"])
            self.assertEqual((_rows("pause_workstream"), _status(queued)), ([], "ready"))

    def test_bad_input_and_unknown_workstream_refuse(self):
        from factonio.orchestrator import pause_actions as A

        with isolated_hermes_home(stores=True):
            for ws, why in (("../x", None), ("", None), (WS, 5), (WS, "a\x00b"), (WS, "x" * 4001)):
                with self.subTest(ws=ws, why=why):
                    self.assertFalse(A.pause_workstream(ws, why=why)["ok"])
            self.assertIn("unknown workstream", A.pause_workstream("no-cards")["error"])

    def test_cli_json_and_exit_codes(self):
        import argparse as ap

        from factonio.entrypoints.commands import handle_cli, setup_parser

        parser = ap.ArgumentParser()
        setup_parser(parser)

        def run(*argv: str, as_json: bool = True) -> tuple[int, str]:
            out = io.StringIO()
            code = 0
            with contextlib.redirect_stdout(out):
                try:
                    handle_cli(parser.parse_args([*argv, *(["--json"] if as_json else [])]), PLUGIN_ROOT)
                except SystemExit as exc:
                    code = int(exc.code or 0)
            return code, out.getvalue()

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                _create(conn, "[build] queued")
            code_p, paused = run("pause", WS, "--why", "check")
            code_t, text = run("pause", WS, as_json=False)
            code_r, resumed = run("resume", WS)
            code_x, refused = run("resume", "no/such")
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                code_w, worker = run("pause", WS)
        self.assertEqual((code_p, json.loads(paused)["paused"], len(json.loads(paused)["held"])), (0, True, 1))
        self.assertEqual(code_t, 0)
        self.assertIn("already paused", text)
        self.assertIn("run `hermes factonio pause acme-svc-ws` again to hold them", text)
        self.assertEqual((code_r, json.loads(resumed)["paused"], json.loads(resumed)["already_resumed"]),
                         (0, False, False))
        self.assertEqual((code_x, json.loads(refused)["ok"]), (1, False))
        self.assertEqual((code_w, json.loads(worker)["ok"]), (1, False))
        self.assertIn("owner-only", json.loads(worker)["error"])

    def test_status_reports_the_pause_read_only(self):
        from factonio.orchestrator import pause_actions as A
        from factonio.orchestrator.panel import workstream_status

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            self.assertIs(workstream_status(workstream=WS)["paused"], False)
            decision = A.pause_workstream(WS)["decision_id"]
            st = workstream_status(workstream=WS)
            self.assertEqual((st["paused"], st["pause"]["decision_id"], st["pause"]["held"]), (True, decision, [queued]))
            self.assertEqual(st["pause"]["review_href"], f"/factonio?tab=ledger&workstream={WS}")
            self.assertEqual(len(_rows("pause_workstream")), 1)

    def test_status_text_ordinary_then_paused(self):
        from factonio.entrypoints.commands_workstreams import handle_status
        from factonio.orchestrator import pause_actions as A

        def text() -> list[str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                handle_status(argparse.Namespace(workstream=WS), False, PLUGIN_ROOT)
            return out.getvalue().splitlines()

        with isolated_hermes_home(stores=True):
            with _board() as conn:
                queued = _create(conn, "[build] queued")
            ordinary = text()
            decision = A.pause_workstream(WS)["decision_id"]
            paused = text()
        self.assertTrue(ordinary[0].startswith("Factonio Cards: running=0 ready=1 "), ordinary)
        self.assertTrue(any(ln.startswith("CI pre-gate (default_gate_verify_on_ci): ") for ln in ordinary), ordinary)
        self.assertTrue(any(ln.startswith("Merge method (default_merge_method): ") for ln in ordinary), ordinary)
        self.assertFalse([ln for ln in ordinary if ln.startswith(("Paused", "Warning"))], ordinary)
        self.assertRegex(next(ln for ln in ordinary if queued in ln), rf"^  {queued} \| ready +\| .+ \| \[build\] queued")
        self.assertIn(f"Paused (decision {decision}): 0 running, 1 held, 0 waiting for your decision. "
                      f"Resume: hermes factonio resume {WS}", paused)
        self.assertLess(paused.index(next(ln for ln in paused if ln.startswith("Paused"))),
                        paused.index(next(ln for ln in paused if queued in ln)), "the pause line precedes the Cards")

    def test_status_text_warnings_and_panels(self):
        from factonio.entrypoints.commands_workstreams import _print_status

        res: dict[str, Any] = {
            "counts": dict.fromkeys(("running", "ready", "blocked", "triage", "done"), 0), "workstream": WS,
            "settings_publish_policy_error": "bad policy", "settings_gate_verify_on_ci_error": "bad ci",
            "settings_merge_method_error": "bad merge", "pause_error": "trail unreadable", "cards": [],
            "panels": [{"panel_id": "p1", "consensus": "pending", "completed_count": 1, "lane_count": 3}],
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_status(res)
        self.assertEqual(out.getvalue().splitlines()[1:], [
            "Warning: bad policy", "Warning: bad ci", "Warning: bad merge", "Warning: trail unreadable",
            "  Panel p1: pending (1/3 lanes done)"])
        res.update(pause_error=None, pause={"decision_id": "d_p", "running": [], "held": ["t_1"],
                                             "pending_decisions": None})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_status(res)
        self.assertIn("Paused (decision d_p): 0 running, 1 held, unknown waiting for your decision. "
                      f"Resume: hermes factonio resume {WS}", out.getvalue().splitlines())


_FORGE_CLASSES = ("TestPausedForgeGates", "TestPausedWorkerPushGuard")


def __getattr__(name: str) -> Any:
    """The spec's dotted names `tests.test_workstream_pause.TestPausedForgeGates` / `.TestPausedWorkerPushGuard`
    resolve to the Unit 2 classes in `tests.test_workstream_pause_forge`; module discovery never lists them here, so
    the full suite runs them once."""
    if name in _FORGE_CLASSES:
        from tests import test_workstream_pause_forge

        return getattr(test_workstream_pause_forge, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    unittest.main()
