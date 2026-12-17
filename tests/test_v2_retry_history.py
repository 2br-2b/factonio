"""`/v2` Unit retry and rerun history (sidebar retries Unit 1, `retry-projection`): the additive
`UnitSummaryV2.retry_summary`, `CardV2.superseded` / `earlier_runs` and `RoundV2.mechanical`, the required specialist
hold on the Merge Gate, the thin reads behind them and their wire schemas."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import unittest
from datetime import datetime, timezone
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.metrics.workstream_summary.evidence import round_plan  # noqa: E402
from factonio.projections import memo  # noqa: E402
from factonio.projections import unit_history as uh  # noqa: E402
from factonio.projections import workstreams as ws  # noqa: E402
from factonio.projections.workstream_reads import load_runs  # noqa: E402
from factonio.trail import receipt_history_from_trail  # noqa: E402
from tests.test_v2_workstreams import (  # noqa: E402
    API, OTHER_SHA, SHA, T0, _card, _client, _facts, _gate, _home, _kinds, _pr, _schemas, _verified_pr_unit,
)

MANUAL_RECLAIM = "manual_reclaim: switched model"


def _run(start: Any, end: Optional[float] = None, outcome: Optional[str] = "completed", **kw: Any) -> dict[str, Any]:
    return {"started_at": start, "ended_at": end, "outcome": outcome, "error": None, "metadata": None, **kw}


def _done_runs(cards: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """One completed run per card (a running card's open), so nothing is a rerun."""
    return {c["id"]: [_run(c["created_at"] + 1, None if c["status"] == "running" else c["created_at"] + 4,
                           None if c["status"] == "running" else "completed")] for c in cards}


def _detail(cards: list[dict[str, Any]], runs: Optional[dict[str, list[dict[str, Any]]]] = None,
            **kw: Any) -> dict[str, Any]:
    runs = _done_runs(cards) if runs is None else runs
    spans = {k: [(r["started_at"], r["ended_at"]) for r in v] for k, v in runs.items()}
    detail = ws.project_workstream(_facts(cards, attempts=ws.card_attempts(cards, spans), runs=runs, **kw))
    _schemas().WorkstreamDetailResponse.model_validate(detail)
    summary = ws.summary_of(detail, [])
    # List and detail agree by construction: the summary is a slice of the same detail.
    assert [u["retry_summary"] for u in summary["units"]] == [u["retry_summary"] for u in detail["units"]]
    return detail


def _unit(cards: list[dict[str, Any]], runs: Optional[dict[str, list[dict[str, Any]]]] = None,
          **kw: Any) -> dict[str, Any]:
    return _detail(cards, runs, **kw)["units"][0]


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _receipt(at: float, status: str = "pass", *, decision: str, head: str = SHA, number: int = 7,
             repo: str = "acme/api", passed: int = 2, total: int = 2, formal: Optional[str] = "pass",
             duration: Any = 60.0, live: bool = False) -> dict[str, Any]:
    """One public `mechanical_verifications` / history receipt (`live_progress.public_gate` shape)."""
    hooks = [{"name": f"h{i}", "kind": "static_check", "optional": False, "status": "pass" if i < passed else "fail",
              "duration_s": 1.0} for i in range(total)]
    hooks += [{"name": "formal", "kind": "formal_spec", "optional": False, "status": "pass", "duration_s": 2.0},
              {"name": "extra", "kind": "static_check", "optional": True, "status": "fail", "duration_s": 1.0}]
    return {"decision_id": None if live else decision, "ts": _iso(at), "repo": repo, "repo_slug": repo.replace("/", "-"),
            "target_mode": "pr", "pr_number": number, "branch": None, "head_sha": head,
            "status": "running" if live else status, "ok": status == "pass", "harness_present": True,
            "mechanical_checks": status, "formal_spec": formal, "live": live, "duration_s": None if live else duration,
            "hooks": hooks, "check_group_durations": {"harness": None, "formal": None, "ci": None},
            **({"started_at": _iso(at)} if live else {})}


def _plan(rounds: list[list[dict[str, Any]]]) -> Any:
    """`evidence.round_plan` of PR #7's ``rounds`` (no run heads)."""
    return round_plan("pr", 7, None, rounds, {})


def _two_rounds(second: str = "running") -> list[dict[str, Any]]:
    """Round 1: a Build and a rejecting Code Check; round 2: a retry Build (``second``)."""
    return [_card("t_b1", "build", "done", T0, pr=_pr()),
            _card("t_v1", "verify-code", "done", T0 + 100, pr=_pr(), parents=["t_b1"], verdict="reject"),
            _card("t_b2", "build", second, T0 + 1000, pr=_pr(head=OTHER_SHA))]


class TestRetrySummary(unittest.TestCase):
    def test_a_clean_first_pass_serves_null_and_empty_history(self):
        unit = _unit(_verified_pr_unit())
        self.assertIsNone(unit["retry_summary"])
        self.assertEqual({(c["superseded"], len(c["earlier_runs"])) for r in unit["rounds"] for c in r["cards"]},
                         {(False, 0)})
        self.assertIsNone(unit["rounds"][0]["mechanical"])  # no attributable receipt: nothing invented

    def test_a_proven_interruption_restart_is_one_round_zero_retries_one_rerun_and_only_the_new_clock(self):
        cards = [_card("t_b1", "build", "running", T0, pr=_pr(), completed_at=None)]
        runs = {"t_b1": [_run(T0 + 5, T0 + 65, "reclaimed", error=MANUAL_RECLAIM), _run(T0 + 600)]}
        unit = _unit(cards, runs)
        self.assertEqual(unit["retry_summary"], {"used": 0, "limit": 3, "rounds": ["running"], "reruns": 1})
        [card] = unit["rounds"][0]["cards"]
        self.assertEqual(card["earlier_runs"], [{"label": "Interrupted", "tone": "warn", "active_seconds": 60}])
        self.assertEqual((card["active_seconds"], card["anchor_epoch_ms"]), (0, int((T0 + 600) * 1000)))
        self.assertEqual(unit["live_anchors_ms"], [int((T0 + 600) * 1000)])

    def test_a_budgeted_restart_spends_a_retry_and_leaves_a_rerun_in_one_round(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr())]
        runs = {"t_b1": [_run(T0 + 5, T0 + 50, "crashed", error="worker died"), _run(T0 + 60, T0 + 90)]}
        summary = _unit(cards, runs)["retry_summary"]
        self.assertEqual((summary["used"], summary["reruns"], len(summary["rounds"])), (1, 1, 1))

    def test_retries_count_rounds_oldest_first_against_the_configured_limit_never_max_rounds(self):
        unit = _unit(_two_rounds())
        self.assertEqual(unit["retry_summary"], {"used": 1, "limit": 3, "rounds": ["fail", "running"], "reruns": 0})
        self.assertEqual(unit["retry"], {"round": 2, "max_rounds": 4})  # the legacy field keeps its meaning
        for max_retries, limit in ((0, 0), (None, None), (True, None), ("3", None), (-1, None)):
            with self.subTest(max_retries=max_retries):
                got = _unit(_two_rounds(), meta={"max_retries": max_retries})["retry_summary"]
                self.assertEqual(got["limit"], limit)

    def test_used_past_the_limit_is_not_clipped_and_a_settled_pass_reads_pass(self):
        cards = []
        for i in range(6):
            build = f"t_b{i}"
            cards.append(_card(build, "build", "done", T0 + 1000 * i, pr=_pr()))
            cards.append(_card(f"t_v{i}", "verify-code", "done", T0 + 1000 * i + 100, pr=_pr(), parents=[build],
                               verdict="pass" if i == 5 else "reject" if i % 2 else "inconclusive"))
        summary = _unit(cards)["retry_summary"]
        self.assertEqual((summary["used"], summary["limit"]), (5, 3))
        # The newest round's Mechanical Verification has no receipt: missing evidence never reads as success.
        self.assertEqual(summary["rounds"], ["warn", "fail", "warn", "fail", "warn", "pending"])

    def test_superseded_standard_checks_count_once_and_parallel_panel_lanes_never_do(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_c1", "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="reject"),
                 _card("t_c2", "verify-code", "done", T0 + 20, pr=_pr(), parents=["t_b1"], verdict="pass"),
                 _card("t_k1", "verify-behavior", "done", T0 + 21, pr=_pr(), parents=["t_b1"], verdict="reject"),
                 _card("t_b2", "build", "done", T0 + 1000, pr=_pr()),
                 _card("t_p1", "verify-code", "done", T0 + 1010, pr=_pr(), parents=["t_b2"], verdict="pass",
                       panel_id="vp_0123abcdef"),
                 _card("t_p2", "verify-code", "running", T0 + 1011, pr=_pr(), parents=["t_b2"], panel_id="vp_0123abcdef",
                       completed_at=None)]
        unit = _unit(cards)
        flags = {c["id"]: c["superseded"] for r in unit["rounds"] for c in r["cards"]}
        self.assertEqual({k for k, v in flags.items() if v}, {"t_c1"})
        self.assertEqual(len(unit["rounds"][1]["cards"]), 3)  # both lanes still served
        self.assertEqual(unit["retry_summary"], {"used": 1, "limit": 3, "rounds": ["fail", "running"], "reruns": 1})
        self.assertEqual(unit["rounds"][0]["verdicts"], {"verify-code": "pass", "verify-behavior": "reject"})

    def test_a_blocked_check_replaced_by_a_pass_never_governs_and_a_new_build_keeps_the_round_mark(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_c1", "verify-code", "blocked", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="reject"),
                 _card("t_c2", "verify-code", "done", T0 + 20, pr=_pr(), parents=["t_b1"], verdict="pass")]
        receipt = _receipt(T0 + 50, decision="d1")
        unit = _unit(cards, receipts=[receipt], meta={"mechanical_verifications": [receipt]})
        self.assertEqual(unit["spine"][:3], ["pass", "pass", "pass"])
        self.assertEqual(unit["stage_flow"][2]["status"], "pass")
        self.assertEqual(unit["retry_summary"], {"used": 0, "limit": 3, "rounds": ["pass"], "reruns": 1})
        self.assertEqual({c["id"]: c["superseded"] for c in unit["rounds"][0]["cards"]},
                         {"t_b1": False, "t_c1": True, "t_c2": False})
        # The same round, once a new Build starts, keeps its mark: current and history fold one selection.
        retried = [*cards, _card("t_b2", "build", "running", T0 + 1000, pr=_pr(head=OTHER_SHA), completed_at=None)]
        summary = _unit(retried, receipts=[receipt], meta={"mechanical_verifications": [receipt]})["retry_summary"]
        self.assertEqual(summary["rounds"], ["pass", "running"])

    def test_earlier_runs_are_safe_words_oldest_first_and_invalid_spans_are_null(self):
        runs = [_run(T0, T0 + 30, "blocked", error="/home/alice/secret traceback"), _run(T0 + 40, T0 + 20, "crashed"),
                _run("x", T0 + 50, "spawn_failed"), _run(T0 + 60, None, None), _run(T0 + 70, T0 + 75, "mystery")]
        got = uh.earlier_runs([*runs, _run(T0 + 100)], "done")
        self.assertEqual([(r["label"], r["tone"], r["active_seconds"]) for r in got],
                         [("Blocked", "bad", 30), ("Crashed", "bad", None), ("Failed to start", "bad", None),
                          ("Ended", "muted", None), ("Ended", "muted", 5)])
        self.assertNotIn("alice", json.dumps(got))
        self.assertEqual(len(uh.earlier_runs(runs, "ready")), 5)  # a queued Card's runs are all earlier

    def test_a_required_specialist_rejection_marks_its_round_and_an_advisory_one_never_does(self):
        cards = _verified_pr_unit()
        for role, mark, state in (("required", "fail", "blocked"), ("advisory", None, "pass")):
            with self.subTest(role=role):
                reviewers = [_reviewer("sec", role, "reject")]  # advisory reviewers never change the gate state
                review = {"round": {"head_sha": SHA}, "reviewers": reviewers, "history": [], "state": state}
                self.assertEqual(uh.specialist_marks(review, _plan([cards])), [mark])
        countersigned = {"round": {"head_sha": SHA}, "reviewers": [_reviewer("sec", "required", "reject")],
                         "history": [], "state": "countersigned"}
        self.assertEqual(uh.specialist_marks(countersigned, _plan([cards])), ["warn"])
        foreign = {"round": {"head_sha": OTHER_SHA}, "reviewers": [_reviewer("sec", "required", "reject")],
                   "history": [], "state": "blocked"}
        # Another revision's rejection never correlates (no fail), but the blocked live gate caps the current round.
        self.assertEqual(uh.specialist_marks(foreign, _plan([cards])), ["warn"])
        self.assertEqual(uh.specialist_marks({**foreign, "state": "pass"}, _plan([cards])), [None])


class TestEvidenceAwareMarks(unittest.TestCase):
    """Current and earlier rounds share one mark: verdict evidence, Panel consensus and a governing-head receipt."""

    def test_completed_checks_without_verdicts_never_read_pass_and_keep_their_mark_after_a_new_build(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_c1", "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"]),
                 _card("t_c2", "verify-code", "done", T0 + 20, pr=_pr(), parents=["t_b1"])]
        receipt = _receipt(T0 + 50, decision="d1")
        kw: dict[str, Any] = {"receipts": [receipt], "meta": {"mechanical_verifications": [receipt]}}
        self.assertEqual(_unit(cards, **kw)["retry_summary"]["rounds"], ["pending"])
        retried = [*cards, _card("t_b2", "build", "running", T0 + 1000, pr=_pr(head=OTHER_SHA), completed_at=None)]
        self.assertEqual(_unit(retried, **kw)["retry_summary"]["rounds"], ["pending", "running"])

    def test_an_inconclusive_panel_round_stays_warn_once_a_new_build_starts(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_p1", "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="pass",
                       panel_id="vp_0123abcdef", panel_vendor="openai", vendor="openai")]
        failed, passed = _receipt(T0 + 30, "fail", decision="d1", passed=1), _receipt(T0 + 50, decision="d2")
        kw: dict[str, Any] = {"receipts": [failed, passed], "meta": {"mechanical_verifications": [passed]}}
        unit = _unit(cards, **kw)
        self.assertEqual((unit["panel"]["consensus"], unit["retry_summary"]["rounds"]), ("inconclusive", ["warn"]))
        retried = [*cards, _card("t_b2", "build", "running", T0 + 1000, pr=_pr(head=OTHER_SHA), completed_at=None)]
        self.assertEqual(_unit(retried, **kw)["retry_summary"]["rounds"], ["warn", "running"])

    def test_a_superseded_checks_revision_never_lends_its_receipt_to_the_governing_head(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr(head=OTHER_SHA)),
                 _card("t_c1", "verify-code", "blocked", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="reject"),
                 _card("t_c2", "verify-code", "done", T0 + 20, pr=_pr(head=OTHER_SHA), parents=["t_b1"], verdict="pass")]
        receipt = _receipt(T0 + 50, decision="d1")  # at the superseded check's revision only
        unit = _unit(cards, receipts=[receipt], meta={"mechanical_verifications": [receipt]})
        self.assertIsNone(unit["rounds"][0]["mechanical"])
        self.assertEqual((unit["spine"][1], unit["retry_summary"]["rounds"]), ("pending", ["pending"]))
        # Governing sources that disagree name no exact head: nothing governs.
        split = [*cards[:1], {**cards[2], "pr": _pr()}]
        unit = _unit(split, receipts=[receipt], meta={"mechanical_verifications": [receipt]})
        self.assertEqual((unit["rounds"][0]["mechanical"], unit["spine"][1]), (None, "pending"))


class TestRoundMechanical(unittest.TestCase):
    def test_two_receipts_of_an_earlier_build_stay_there_and_a_receiptless_retry_has_none(self):
        old, new = _receipt(T0 + 200, "fail", decision="d1", passed=1), _receipt(T0 + 400, decision="d2")
        unit = _unit(_two_rounds(), receipts=[old, new], meta={"mechanical_verifications": [new]})
        first, second = (r["mechanical"] for r in unit["rounds"])
        self.assertEqual(first, {"state": "pass", "harness_passed": 2, "harness_total": 2, "formal": "pass",
                                 "duration_seconds": 60.0, "earlier_runs": [
                                     {"state": "fail", "harness_passed": 1, "harness_total": 2, "formal": "pass",
                                      "duration_seconds": 60.0}]})
        self.assertIsNone(second)
        self.assertEqual(unit["stage_flow"][1]["status"], "pending")  # agrees: no current receipt
        self.assertEqual(unit["retry_summary"]["reruns"], 1)

    def test_a_live_rerun_governs_the_current_round_over_the_receipt_it_replaces(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr())]
        done, live = _receipt(T0 + 100, "fail", decision="d1", passed=0), _receipt(T0 + 300, decision="", live=True)
        unit = _unit(cards, receipts=[done, live], meta={"mechanical_verifications": [live]})
        mech = unit["rounds"][0]["mechanical"]
        self.assertEqual((mech["state"], mech["duration_seconds"], len(mech["earlier_runs"])), ("running", None, 1))
        self.assertEqual(unit["stage_flow"][1]["status"], "running")
        self.assertEqual(unit["retry_summary"], {"used": 0, "limit": 3, "rounds": ["running"], "reruns": 1})
        # Repeated polls of the same live run are one execution, never reruns.
        again = _unit(cards, receipts=[done, {**live, "updated_at": "x"}],
                      meta={"mechanical_verifications": [{**live, "updated_at": "x"}]})
        self.assertEqual(again["retry_summary"]["reruns"], 1)

    def test_foreign_targets_repositories_revisions_and_pre_build_receipts_are_never_borrowed(self):
        cards = _two_rounds("done")
        stray = [_receipt(T0 + 200, decision="d_pr", number=8), _receipt(T0 + 210, decision="d_repo", repo="zeta/web"),
                 _receipt(T0 + 220, decision="d_head", head="c" * 40), _receipt(T0 - 50, decision="d_early")]
        unit = _unit(cards, receipts=stray)
        self.assertEqual([r["mechanical"] for r in unit["rounds"]], [None, None])
        self.assertEqual(unit["retry_summary"]["reruns"], 0)  # never replaced executions of this Unit

    def test_a_late_receipt_for_the_previous_revision_never_governs_the_current_round(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_b2", "build", "done", T0 + 1000, pr=_pr(head=OTHER_SHA)),
                 _card("t_c2", "verify-code", "done", T0 + 1100, pr=_pr(head=OTHER_SHA), parents=["t_b2"], verdict="pass")]
        late = _receipt(T0 + 1200, decision="d_late")  # recorded after round 2 started, for round 1's head
        for current in (late, _receipt(T0 + 1300, decision="", live=True)):  # nor a live run of that revision
            with self.subTest(live=current["live"]):
                unit = _unit(cards, receipts=[late, current] if current["live"] else [late],
                             meta={"mechanical_verifications": [current]})
                self.assertEqual([r["mechanical"] for r in unit["rounds"]], [None, None])
                self.assertEqual((unit["spine"][1], unit["stage_flow"][1]["status"]), ("pending", "pending"))
                self.assertNotIn("h0", [c["name"] for c in unit["checks"]])
                self.assertFalse(unit["fast_path"])
                self.assertEqual(unit["retry_summary"]["rounds"], ["pending", "pending"])
        # The current round's own newest receipt governs instead, and every current view agrees with it.
        own = _receipt(T0 + 1150, "fail", decision="d_own", head=OTHER_SHA, passed=1)
        unit = _unit(cards, receipts=[own, late], meta={"mechanical_verifications": [late]})
        self.assertEqual((unit["rounds"][1]["mechanical"]["state"], unit["rounds"][1]["mechanical"]["earlier_runs"]),
                         ("fail", []))
        self.assertEqual((unit["spine"][1], unit["retry_summary"]["rounds"][-1]), ("fail", "fail"))

    def test_a_receipt_recorded_after_the_governing_one_is_never_an_earlier_run_or_a_rerun(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr(head=OTHER_SHA)),
                 _card("t_c1", "verify-code", "blocked", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="reject"),
                 _card("t_c2", "verify-code", "done", T0 + 20, pr=_pr(head=OTHER_SHA), parents=["t_b1"], verdict="pass")]
        governing = _receipt(T0 + 50, decision="d_b", head=OTHER_SHA)
        late = _receipt(T0 + 60, "fail", decision="d_a", passed=0)  # the superseded revision, after the governing one
        unit = _unit(cards, receipts=[governing, late], meta={"mechanical_verifications": [governing]})
        self.assertEqual((unit["rounds"][0]["mechanical"]["state"], unit["rounds"][0]["mechanical"]["earlier_runs"]),
                         ("pass", []))
        self.assertEqual(unit["retry_summary"]["reruns"], 1)  # the superseded Code Check only
        early = {**late, "ts": _iso(T0 + 40)}  # the same failure before the governing receipt was replaced by it
        unit = _unit(cards, receipts=[early, governing], meta={"mechanical_verifications": [governing]})
        self.assertEqual([r["state"] for r in unit["rounds"][0]["mechanical"]["earlier_runs"]], ["fail"])
        self.assertEqual(unit["retry_summary"]["reruns"], 2)

    def test_harness_counts_exclude_formal_and_optional_hooks_and_formal_and_time_stay_distinct(self):
        self.assertEqual(uh.mechanical_run(_receipt(T0, decision="d", passed=3, total=4)),
                         {"state": "pass", "harness_passed": 3, "harness_total": 4, "formal": "pass",
                          "duration_seconds": 60.0})
        for formal, served in (("skipped", "skipped"), (None, None), ("pending", None), ("fail", "fail")):
            with self.subTest(formal=formal):
                self.assertEqual(uh.mechanical_run(_receipt(T0, decision="d", formal=formal))["formal"], served)
        for duration, served in ((0, 0.0), (None, None), (float("nan"), None), (-1, None), (True, None)):
            with self.subTest(duration=duration):
                self.assertEqual(uh.mechanical_run(_receipt(T0, decision="d", duration=duration))["duration_seconds"],
                                 served)


def _reviewer(rid: str, role: str, state: str) -> dict[str, Any]:
    return {"id": rid, "name": rid, "role": role, "state": state, "verdict": state, "reason": None, "findings": [],
            "model": None, "card_id": None, "head_sha": SHA, "brief_sha256": None, "action": None}


def _decided(state: str, reviewers: list[dict[str, Any]]) -> dict[str, Any]:
    review = {"state": state, "reason": "x", "reviewers": reviewers, "history": [], "countersignable": False,
              "failing_reviewer_ids": [], "policy_revision": "e" * 64, "countersign_id": None,
              "round": {"id": "d_round", "index": 1, "head_sha": SHA, "policy_revision": "e" * 64, "pr_number": 7,
                        "rostered": True}}
    return {"repo": "acme/api", "review": review, "live_head": SHA, "change_id": 7, "target_base": "main"}


class TestSpecialistHold(unittest.TestCase):
    def _ready(self, review: Optional[dict[str, Any]]) -> dict[str, Any]:
        reviews = {} if review is None else {"pr:acme/api#7": review}
        return _unit(_verified_pr_unit(), meta={"change_gates": [_gate()]}, specialist_reviews=reviews)

    def test_a_required_block_holds_landing_with_green_checks_and_leaves_ai_untouched(self):
        clear = self._ready(None)
        self.assertEqual((clear["spine"], clear["merge_state"], clear["merge_gate"]["ready_to_land"]),
                         (["pass", "pending", "pass", "pending"], "ready", True))
        held = self._ready(_decided("blocked", [_reviewer("sec", "required", "reject")]))
        self.assertEqual((held["spine"], held["merge_state"], held["merge_gate"]["state"]),
                         (["pass", "pending", "pass", "warn"], "held", "warn"))
        self.assertFalse(held["merge_gate"]["ready_to_land"])
        self.assertEqual(_kinds(held)["land_change"]["disabled_reason"], "A required specialist review blocks landing.")
        self.assertEqual((held["stage_flow"][2], held["rounds"], held["panel"]),
                         (clear["stage_flow"][2], clear["rounds"], clear["panel"]))
        self.assertEqual(held["specialist_review"]["state"], "blocked")  # the existing payload, unchanged

    def test_advisory_only_findings_and_cleared_reviews_never_hold_or_tint(self):
        for state in ("pass", "countersigned", "not_applicable"):
            with self.subTest(state=state):
                unit = self._ready(_decided(state, [_reviewer("ux", "advisory", "reject")]))
                self.assertEqual((unit["spine"][3], unit["merge_state"], unit["merge_gate"]["ready_to_land"]),
                                 ("pending", "ready", True))
                self.assertIsNone(unit["retry_summary"])

    def test_unavailable_or_unsettled_required_reviews_never_read_as_a_passed_round(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()), _card("t_b2", "build", "done", T0 + 1000, pr=_pr()),
                 _card("t_c2", "verify-code", "done", T0 + 1100, pr=_pr(), parents=["t_b2"], verdict="pass")]
        receipt = _receipt(T0 + 1200, decision="d_current")
        expected = {"pass": "pass", "pending": "running", "stale": "warn", "missing": "warn", "not_started": "warn",
                    "reject": "fail", "inconclusive": "warn", "mystery": "fail"}
        for state, mark in expected.items():
            with self.subTest(state=state):
                review = _decided("pass" if state == "pass" else "blocked", [_reviewer("sec", "required", state)])
                unit = _unit(cards, receipts=[receipt], meta={"mechanical_verifications": [receipt],
                                                              "change_gates": [_gate()]},
                             specialist_reviews={"pr:acme/api#7": review})
                self.assertEqual(unit["spine"][:3], ["pass", "pass", "pass"])  # green built-in checks
                self.assertEqual(unit["retry_summary"]["rounds"][-1], mark)
                self.assertEqual(unit["merge_gate"]["ready_to_land"], state == "pass")
        # A blocked decision without a round or reviewer rows (no tracked Verify round) still holds its round.
        bare = _decided("blocked", [])
        bare["review"]["round"] = None
        unit = _unit(cards, receipts=[receipt], meta={"mechanical_verifications": [receipt], "change_gates": [_gate()]},
                     specialist_reviews={"pr:acme/api#7": bare})
        self.assertEqual(unit["retry_summary"]["rounds"][-1], "warn")
        unpinned = {"state": "blocked", "round": None, "reviewers": [_reviewer("sec", "required", "missing")],
                    "history": []}
        # Required reviewers with no recorded round: no round has a review of its own, so none reads cleared.
        self.assertEqual(uh.specialist_marks(unpinned, _plan([cards[:1], cards[1:]])), ["warn", "warn"])


    def test_a_same_head_build_never_takes_the_earlier_rounds_required_rejection(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_c0", "verify-code", "done", T0 + 5, pr=_pr(), parents=["t_b1"], verdict="pass"),
                 _card("t_c1", "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="pass")]
        decided = _decided("blocked", [_reviewer("sec", "required", "reject")])
        decided["review"]["round"]["ts"] = _iso(T0 + 30)  # reviewed in Round 1's Build window
        receipt = _receipt(T0 + 50, decision="d_first")
        kw: dict[str, Any] = {"receipts": [receipt], "meta": {"mechanical_verifications": [receipt]},
                              "specialist_reviews": {"pr:acme/api#7": decided}}
        self.assertEqual(_unit(cards, **kw)["retry_summary"]["rounds"], ["fail"])
        retried = [*cards, _card("t_b2", "build", "running", T0 + 1000, pr=_pr(), completed_at=None)]
        self.assertEqual(_unit(retried, **kw)["retry_summary"]["rounds"], ["fail", "running"])
        # Recorded only after the retry started, the first review of Round 1's head still holds Round 1.
        decided["review"]["round"]["ts"] = _iso(T0 + 2000)
        self.assertEqual(_unit(retried, **kw)["retry_summary"]["rounds"], ["fail", "running"])
        rounds = _plan([cards, retried[3:]])
        review = {"state": "blocked", "round": {"head_sha": SHA, "ts": _iso(T0 + 1100)},
                  "reviewers": [_reviewer("sec", "required", "reject")],
                  "history": [{"head_sha": SHA, "ts": _iso(T0 + 30), "reviewers": [_reviewer("sec", "required", "pass")]}]}
        self.assertEqual(uh.specialist_marks(review, rounds), [None, "fail"])  # each round keeps its own result
        # A time that cannot place the result holds only the rounds at its head without a review of their own.
        for ts in (None, "not a time", _iso(T0 - 10)):
            with self.subTest(ts=ts):
                untimed = {**review, "round": {"head_sha": SHA, "ts": ts}}
                self.assertEqual(uh.specialist_marks(untimed, rounds), [None, "fail"])
                cleared = {**review, "round": {"head_sha": SHA, "ts": ts}, "reviewers": [], "state": "pass",
                           "history": [{**review["history"][0], "reviewers": [_reviewer("sec", "required", "reject")]}]}
                self.assertEqual(uh.specialist_marks(cleared, rounds), ["fail", None])


class TestWireSchemas(unittest.TestCase):
    def test_additions_validate_strictly_and_older_payloads_still_do(self):
        s = _schemas()
        s.RetrySummaryV2.model_validate({"used": 0, "limit": None, "rounds": ["pass"], "reruns": 1})
        for bad in ({"used": 0, "limit": 3, "rounds": ["pass"], "reruns": 0}, {"used": -1, "limit": 3, "rounds": ["pass"], "reruns": 1},
                    {"used": 1, "limit": 3, "rounds": [], "reruns": 0}, {"used": True, "limit": 3, "rounds": ["pass"], "reruns": 0},
                    {"used": 1, "limit": 3, "rounds": ["done"], "reruns": 0}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                s.RetrySummaryV2.model_validate(bad)
        run = {"state": "pass", "harness_passed": 1, "harness_total": 2, "formal": None, "duration_seconds": None}
        s.MechanicalRoundV2.model_validate({**run, "earlier_runs": [run]})
        for over in ({"harness_passed": 3}, {"duration_seconds": float("inf")}, {"duration_seconds": -1},
                     {"formal": "pending"}, {"earlier_runs": []}):
            with self.subTest(over=over), self.assertRaises(ValueError):
                s.MechanicalRunV2.model_validate({**run, **over})
        for label in ("", "  ", "x" * 41, "a\x00"):
            with self.subTest(label=label), self.assertRaises(ValueError):
                s.EarlierRunV2.model_validate({"label": label, "tone": "bad", "active_seconds": None})
        older = {"id": "t_1", "phase": "build", "title": "t", "status": "done", "verdict": None, "vendor": None,
                 "model_short": None, "active_seconds": None, "anchor_epoch_ms": None, "panel_id": None}
        self.assertEqual(s.CardV2.model_validate(older).model_dump()["earlier_runs"], [])
        detail = _unit(_verified_pr_unit())
        legacy = {k: v for k, v in detail.items() if k != "retry_summary"}
        legacy["rounds"] = [{k: v for k, v in r.items() if k != "mechanical"} for r in detail["rounds"]]
        s.UnitDetailV2.model_validate(legacy)

    def test_openapi_describes_the_additions_on_both_gets(self):
        api, client = _client()
        spec = client.get("/openapi.json").json()
        schemas = spec["components"]["schemas"]
        self.assertIn("retry_summary", schemas["UnitSummaryV2"]["properties"])
        self.assertIn("retry_summary", schemas["UnitDetailV2"]["properties"])
        self.assertEqual(set(schemas["RetrySummaryV2"]["properties"]), {"used", "limit", "rounds", "reruns"})
        self.assertTrue({"superseded", "earlier_runs"} <= set(schemas["CardV2"]["properties"]))
        self.assertIn("mechanical", schemas["RoundV2"]["properties"])
        self.assertEqual(set(schemas["MechanicalRoundV2"]["properties"]) - set(schemas["MechanicalRunV2"]["properties"]),
                         {"earlier_runs"})
        for path, model in ((f"{API}/v2/workstreams", "WorkstreamListResponse"),
                            (f"{API}/v2/workstreams/{{workstream}}", "WorkstreamDetailResponse")):
            responses = spec["paths"][path]["get"]["responses"]
            self.assertEqual(responses["200"]["content"]["application/json"]["schema"]["$ref"],
                             f"#/components/schemas/{model}")
            for code in ("404", "422", "503"):
                self.assertEqual(responses[code]["content"]["application/json"]["schema"]["$ref"],
                                 "#/components/schemas/V2Error")


class TestThinReads(unittest.TestCase):
    def test_runs_carry_outcome_and_budget_evidence_only_where_a_rule_reads_it(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE tasks (id TEXT, tenant TEXT); CREATE TABLE task_runs (id INTEGER PRIMARY KEY, "
                           "task_id TEXT, started_at INTEGER, ended_at INTEGER, outcome TEXT, metadata TEXT, error TEXT);"
                           "INSERT INTO tasks VALUES ('t_1', 'ws-a'), ('t_2', 'ws-b');")
        rows = [("t_1", 1, 2, "crashed", '{"exit_kind": "x"}', "boom"), ("t_1", 3, 4, "completed", '{"big": 1}', "e"),
                ("t_1", 5, 6, "reclaimed", None, MANUAL_RECLAIM), ("t_2", 1, 2, "completed", None, None)]
        conn.executemany("INSERT INTO task_runs (task_id, started_at, ended_at, outcome, metadata, error) "
                         "VALUES (?, ?, ?, ?, ?, ?)", rows)
        got, seq = load_runs(conn, ["ws-a"])
        self.assertEqual((list(got), seq), (["t_1"], {"t_1": 1}))
        self.assertEqual([(r["outcome"], r["error"], r["metadata"]) for r in got["t_1"]],
                         [("crashed", "boom", '{"exit_kind": "x"}'), ("completed", None, None),
                          ("reclaimed", MANUAL_RECLAIM, None)])

    def test_receipt_history_needs_a_lent_connection_and_tolerates_a_store_without_decisions(self):
        keep = lambda *_: True  # noqa: E731
        self.assertEqual(receipt_history_from_trail(["ws-a"], conn=None, keep=keep), {})
        self.assertEqual(receipt_history_from_trail(["ws-a"], conn=sqlite3.connect(":memory:"), keep=keep), {})


class TestStoreBackedRoutes(unittest.TestCase):
    def test_list_and_detail_serve_the_same_history_from_kanban_runs_and_trail_receipts(self):
        from factonio import trail
        from hermes_cli.kanban_db_connect import connect_closing
        from tests._mechanical_verify import _receipt as _evidence, _register
        from tests.test_mechanical_verify_dashboard import _log_receipt

        with _home() as home:
            _register(home)
            now = time.time()
            body = ("- Repository: `acme/sample`\n- Unit: `u-1`\n## Unit\nSee https://github.com/acme/sample/pull/7 "
                    "and acme/sample#7.\n")
            with connect_closing(db_path=home / "kanban.db") as conn:
                for tid, ws_name in (("t_b", "ws-r"), ("t_s", "ws-s")):
                    conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at, body) "
                                 "VALUES (?, '[build] u-1', 'factonio', 'done', ?, ?, ?, ?)",
                                 (tid, ws_name, json.dumps(["factonio:build"]), int(now - 900), body))
                meta = json.dumps({"repo": "acme/sample", "pr_number": 7, "head_sha": SHA})
                for start, outcome in ((now - 800, "crashed"), (now - 600, "completed")):
                    conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, "
                                 "metadata) VALUES ('t_b', 'factonio', ?, ?, ?, ?, ?)",
                                 (outcome, int(start), int(start + 60), outcome, meta))
            failing = {"status": "fail", "ok": False, "failed_sub_checks": ["hooks"]}
            for evidence in (_evidence(mechanical_checks={**_evidence()["mechanical_checks"], **failing}),
                             _evidence()):
                _log_receipt(trail, evidence, workstream="ws-r")
            _, client = _client()
            memo.clear()
            with mock.patch.object(ws, "_runs", wraps=ws._runs) as runs, \
                    mock.patch.object(ws, "receipt_history_from_trail", wraps=receipt_history_from_trail) as history:
                self.assertEqual(client.get(f"{API}/v2/workstreams").status_code, 200)
            # One batched read each for every Workstream of the cold projection: never per Unit or per Workstream.
            self.assertEqual((runs.call_count, history.call_count), (1, 1))
            self.assertEqual(sorted(history.call_args.args[0]), ["ws-r", "ws-s"])
            for _ in range(2):  # repeated reads are stable
                listing = client.get(f"{API}/v2/workstreams").json()
                detail = client.get(f"{API}/v2/workstreams/ws-r").json()
                [row] = [w for w in listing["workstreams"] if w["workstream"] == "ws-r"]
                [unit] = detail["units"]
                self.assertEqual(row["units"][0]["retry_summary"], unit["retry_summary"])
                self.assertEqual((unit["retry_summary"]["used"], unit["retry_summary"]["reruns"]), (1, 2))
                mech = unit["rounds"][0]["mechanical"]
                self.assertEqual((mech["state"], [r["state"] for r in mech["earlier_runs"]]), ("pass", ["fail"]))
                self.assertEqual(unit["rounds"][0]["cards"][0]["earlier_runs"][0]["label"], "Crashed")
            self.assertEqual(client.get(f"{API}/v2/workstreams/ws-none").status_code, 404)
            bad = client.get(f"{API}/v2/workstreams", params={"limit": "0"})
            self.assertEqual((bad.status_code, bad.json()["detail"]["code"]), (422, "invalid_request"))


if __name__ == "__main__":
    unittest.main()
