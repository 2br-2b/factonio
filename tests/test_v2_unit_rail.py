"""`/v2` Unit rail facts: the current-iteration execution clocks (stage, Card / lane and unit timers read only the
current attempt of the newest round) and the three additive served fields (`panel.expected_lanes`,
`panel.decided_lanes`, `merge_gate.ready_to_land`) the Desktop rail renders without deciding anything, and the
`change.merged_ms` landing date looked up in one `LandingIndex` per projection."""

from __future__ import annotations

import json
import random
import sys
import unittest
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.metrics.workstream_summary import compute_panels  # noqa: E402
from factonio.metrics.workstream_summary import core as ws_core  # noqa: E402
from factonio.projections import actions  # noqa: E402
from factonio.projections import workstream_units as wu  # noqa: E402
from factonio.projections import workstreams as ws  # noqa: E402
from tests.test_v2_workstreams import (  # noqa: E402
    API, OTHER_SHA, PANEL, SHA, T0, _card, _client, _facts, _fixtures, _gate, _home, _pr, _receipt, _schemas,
    _verified_pr_unit,
)


def _ms(seconds: float) -> int:
    return int(seconds * 1000)


def _detail(cards: list[dict[str, Any]], runs: dict[str, list[tuple[Any, Any]]], **kw: Any) -> dict[str, Any]:
    """The schema-validated `project_workstream` detail of ``cards`` with the kanban ``runs`` of each card."""
    detail = ws.project_workstream(_facts(cards, attempts=ws.card_attempts(cards, runs), **kw))
    _schemas().WorkstreamDetailResponse.model_validate(detail)
    return detail


def _unit(cards: list[dict[str, Any]], runs: dict[str, list[tuple[Any, Any]]], **kw: Any) -> dict[str, Any]:
    return _detail(cards, runs, **kw)["units"][0]


def _stage(unit: dict[str, Any], code: str) -> tuple[Any, Any, Any]:
    s = next(s for s in unit["stage_flow"] if s["stage"] == code)
    return s["status"], s["started_ms"], s["ended_ms"]


def _card_of(unit: dict[str, Any], cid: str) -> dict[str, Any]:
    return next(c for r in unit["rounds"] for c in r["cards"] if c["id"] == cid)


def _retry_unit(shift: float = 0.0) -> tuple[list[dict[str, Any]], dict[str, list[tuple[Any, Any]]]]:
    """A long first Build round (rejected), a long gap, then a short retry Build: round 1 shifted by ``shift``."""
    b1, v1 = T0 + shift, T0 + shift + 4000
    cards = [_card("t_b1", "build", "done", b1, pr=_pr(), completed_at=b1 + 3600),
             _card("t_v1", "verify-code", "done", v1, pr=_pr(), parents=["t_b1"], verdict="reject",
                   completed_at=v1 + 900),
             _card("t_b2", "build", "done", T0 + 20_000, pr=_pr(), completed_at=T0 + 20_120)]
    runs = {"t_b1": [(b1 + 10, b1 + 3600)], "t_v1": [(v1 + 5, v1 + 900)], "t_b2": [(T0 + 20_030, T0 + 20_120)]}
    return cards, runs


class TestCurrentAttempt(unittest.TestCase):
    def test_only_the_newest_run_of_a_card_is_its_current_attempt(self):
        runs = [(T0, T0 + 3000), (T0 + 9000, T0 + 9045)]
        self.assertEqual(ws.current_attempt(runs, "done"), (_ms(T0 + 9000), _ms(T0 + 9045)))
        self.assertEqual(ws.current_attempt([*runs, (T0 + 9500, None)], "running"), (_ms(T0 + 9500), None))
        # A Card restarted and waiting for its next run: no clock yet, never the previous attempt.
        for queued in ("todo", "ready", "scheduled"):
            with self.subTest(status=queued):
                self.assertEqual(ws.current_attempt(runs, queued), (None, None))
        # An ended Card with an open newest run, a running Card without one, malformed or absent evidence: unavailable,
        # never an earlier attempt or a creation time.
        for bad_runs, status in (([(T0, T0 + 5), (T0 + 10, None)], "done"), ([(T0, T0 + 5)], "running"),
                                 ([(T0, T0 + 5), ("x", T0 + 20)], "done"), ([(T0, T0 + 5), (T0 + 20, T0 + 10)], "done"),
                                 ([(T0, T0 + 5), (True, None)], "running"), ([], "done"), ([], "running")):
            with self.subTest(runs=bad_runs, status=status):
                self.assertEqual(ws.current_attempt(bad_runs, status), (None, None))
        self.assertEqual(ws.current_attempt([(T0, T0 + 5)], "blocked"), (_ms(T0), _ms(T0 + 5)))

    def test_a_retry_build_shows_only_its_own_elapsed_time_and_round_one_shifts_change_nothing(self):
        cards, runs = _retry_unit()
        unit = _unit(cards, runs)
        self.assertEqual(_stage(unit, "build"), ("pass", _ms(T0 + 20_030), _ms(T0 + 20_120)))
        self.assertEqual((_card_of(unit, "t_b2")["active_seconds"], _card_of(unit, "t_b2")["anchor_epoch_ms"]), (90, None))
        for shift in (-50_000, -7_200, 3_333):
            with self.subTest(shift=shift):
                moved = _unit(*_retry_unit(shift))
                for key in ("stage_flow", "spine", "active_seconds", "live_anchors_ms", "anchor_epoch_ms"):
                    self.assertEqual(moved[key], unit[key], key)
                self.assertEqual(moved["rounds"][-1], unit["rounds"][-1])
        # Past rounds keep their own evidence; the aggregate wall clock still spans every round.
        self.assertEqual([r["duration_seconds"] for r in unit["rounds"]], [4900, 120])
        self.assertEqual(_card_of(unit, "t_v1")["active_seconds"], 895)
        self.assertEqual(unit["wall_seconds"], 20_120)

    def test_a_running_retry_ticks_from_its_open_run_and_stops_at_its_end(self):
        cards, runs = _retry_unit()
        cards[2].update(status="running", completed_at=None)
        runs["t_b2"] = [(T0 + 20_030, None)]
        unit = _unit(cards, runs)
        self.assertEqual(_stage(unit, "build"), ("running", _ms(T0 + 20_030), None))
        self.assertEqual((_card_of(unit, "t_b2")["active_seconds"], _card_of(unit, "t_b2")["anchor_epoch_ms"]),
                         (0, _ms(T0 + 20_030)))
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"], unit["anchor_epoch_ms"]),
                         (0, [_ms(T0 + 20_030)], _ms(T0 + 20_030)))
        self.assertEqual(ws.summary_of({**_detail(cards, runs)}, [])["units"][0]["active_seconds"], 0)

    def test_a_queued_retry_shows_no_stale_clock_before_it_starts(self):
        cards, runs = _retry_unit()
        cards[2].update(status="ready", completed_at=None)
        runs["t_b2"] = []
        unit = _unit(cards, runs)
        self.assertEqual(_stage(unit, "build"), ("pending", None, None))
        b2 = _card_of(unit, "t_b2")
        self.assertEqual((b2["active_seconds"], b2["anchor_epoch_ms"]), (None, None))
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"]), (0, []))  # known: nothing ran yet

    def test_a_restarted_card_carries_no_earlier_attempt_into_its_clocks(self):
        card = _card("t_b1", "build", "running", T0, pr=_pr(), completed_at=None)
        restarted = {"t_b1": [(T0 + 10, T0 + 5000), (T0 + 9000, None)]}
        unit = _unit([card], restarted)
        self.assertEqual(_stage(unit, "build"), ("running", _ms(T0 + 9000), None))
        self.assertEqual((_card_of(unit, "t_b1")["active_seconds"], _card_of(unit, "t_b1")["anchor_epoch_ms"]),
                         (0, _ms(T0 + 9000)))
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"]), (0, [_ms(T0 + 9000)]))
        ended = _unit([{**card, "status": "done", "completed_at": T0 + 9050}],
                      {"t_b1": [(T0 + 10, T0 + 5000), (T0 + 9000, T0 + 9050)]})
        self.assertEqual(_stage(ended, "build"), ("pass", _ms(T0 + 9000), _ms(T0 + 9050)))
        self.assertEqual((_card_of(ended, "t_b1")["active_seconds"], ended["active_seconds"]), (50, 50))
        # Requeued after a run: nothing ticks and nothing stale is served.
        waiting = _unit([{**card, "status": "ready"}], {"t_b1": [(T0 + 10, T0 + 5000)]})
        self.assertEqual((_stage(waiting, "build"), _card_of(waiting, "t_b1")["active_seconds"]),
                         (("pending", None, None), None))

    def test_a_same_card_build_restart_drops_the_verification_that_ran_before_it(self):
        def restarted(build: str, prior: tuple[float, float] = (T0 + 200, T0 + 3200), lane: Any = None) -> Any:
            """A Build that ran, a 3000s Code Check, a gap, the same Build Card restarted (``lane``: a Behavior
            Check run after the restart, ``(status, run)``); the detail and its summary."""
            cards = [_card("t_b1", "build", build, T0, pr=_pr(), completed_at=T0 + 10_050 if build == "done" else None),
                     _card("t_vc", "verify-code", "done", T0 + 150, pr=_pr(), parents=["t_b1"], verdict="reject",
                           completed_at=prior[1])]
            again = {"ready": [], "running": [(T0 + 10_000, None)], "done": [(T0 + 10_000, T0 + 10_050)]}[build]
            runs: dict[str, list[tuple[Any, Any]]] = {"t_b1": [(T0, T0 + 100), *again], "t_vc": [prior]}
            if lane is not None:
                cards.append(_card("t_vb", "verify-behavior", lane[0], T0 + 160, pr=_pr(), parents=["t_b1"],
                                   completed_at=None))
                runs["t_vb"] = lane[1]
            detail = _detail(cards, runs)
            return detail["units"][0], ws.summary_of(detail, [])["units"][0]

        cases = (("ready", (0, [])), ("running", (0, [_ms(T0 + 10_000)])), ("done", (50, [])))
        for build, want in cases:
            for prior in ((T0 + 200, T0 + 3200), (T0 + 900, T0 + 9_999), (T0 - 40_000, T0 - 39_000)):
                with self.subTest(build=build, prior=prior):
                    unit, summary = restarted(build, prior)
                    self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"]), want)
                    self.assertEqual((summary["active_seconds"], summary["live_anchors_ms"]), want)
                    self.assertEqual(_card_of(unit, "t_vc")["active_seconds"], (prior[1] - prior[0]))  # history kept
                    self.assertEqual(_stage(unit, "ai_verification"), ("fail", None, None))  # status kept, no stale span
        # Verification of the restarted iteration counts: ended, live, and unavailable without run evidence.
        unit, _ = restarted("done", lane=("done", [(T0 + 10_100, T0 + 10_140)]))
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"]), (90, []))
        self.assertEqual(_stage(unit, "ai_verification"), ("fail", _ms(T0 + 10_100), _ms(T0 + 10_140)))
        unit, _ = restarted("done", lane=("running", [(T0 + 10_100, None)]))
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"]), (50, [_ms(T0 + 10_100)]))
        self.assertEqual(_stage(unit, "ai_verification"), ("running", _ms(T0 + 10_100), None))
        unit, _ = restarted("done", lane=("done", []))
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"]), (None, []))
        self.assertEqual(unit["wall_seconds"], 10_050)  # aggregate accounting still spans every attempt

    def test_missing_run_evidence_is_unavailable_never_a_card_age_or_a_cumulative_total(self):
        cards, _ = _retry_unit()
        unit = _unit(cards, {})
        self.assertEqual(_stage(unit, "build"), ("pass", None, None))
        self.assertEqual((_card_of(unit, "t_b2")["active_seconds"], unit["active_seconds"]), (None, None))
        running = _card("t_b1", "build", "running", T0, pr=_pr(), completed_at=None)
        bare = _unit([running], {})
        self.assertEqual((_stage(bare, "build"), bare["live_anchors_ms"]), (("running", None, None), []))

    def test_a_running_unit_without_timing_serves_no_clock_never_a_measured_zero(self):
        running = _card("t_b1", "build", "running", T0, pr=_pr(), completed_at=None)
        restarted = {"t_b1": [(T0 + 10, T0 + 5000)]}  # an earlier attempt only: the current one is unrecorded
        for runs in ({}, restarted):
            with self.subTest(runs=runs):
                detail = _detail([running], runs)
                unit, summary = detail["units"][0], ws.summary_of(detail, [])["units"][0]
                self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"], unit["anchor_epoch_ms"]),
                                 (None, [], None))
                self.assertEqual((summary["active_seconds"], summary["live_anchors_ms"]), (None, []))
        # One lane without evidence beside a ticking lane: no partial clock (it would undercount as measured).
        b, vc = T0, T0 + 600
        cards = [_card("t_b1", "build", "done", b, pr=_pr(), completed_at=b + 300),
                 _card("t_vc", "verify-code", "running", vc, pr=_pr(), parents=["t_b1"], completed_at=None),
                 _card("t_vb", "verify-behavior", "running", vc, pr=_pr(), parents=["t_b1"], completed_at=None)]
        partial = _unit(cards, {"t_b1": [(b + 5, b + 300)], "t_vc": [(vc + 9, None)]})
        self.assertEqual((partial["active_seconds"], partial["live_anchors_ms"]), (None, []))
        self.assertEqual(_card_of(partial, "t_vc")["anchor_epoch_ms"], _ms(vc + 9))  # the lane keeps its own clock
        # A measured zero stays a zero: an ended attempt of no length.
        zero = _unit([{**running, "status": "done", "completed_at": T0 + 1}], {"t_b1": [(T0 + 1, T0 + 1)]})
        self.assertEqual((zero["active_seconds"], zero["live_anchors_ms"]), (0, []))

    def test_a_running_framing_card_without_timing_serves_no_clock(self):
        define = _card("t_df", "define", "running", T0, completed_at=None)
        for runs in ({}, {"t_df": [(T0, T0 + 40)]}):
            with self.subTest(runs=runs):
                detail = _detail([define], runs)
                latest = detail["framing_steps"][0]["latest"]
                self.assertEqual((latest["active_seconds"], latest["anchor_epoch_ms"]), (None, None))
                active = ws.summary_of(detail, [])["framing_active"]
                self.assertEqual((active["active_seconds"], active["anchor_epoch_ms"]), (None, None))
                _schemas().WorkstreamSummaryV2.model_validate(ws.summary_of(detail, []))

    def test_ai_verification_lanes_time_their_own_current_runs_from_the_earliest_start(self):
        b, vc, vb = T0, T0 + 600, T0 + 610
        cards = [_card("t_b1", "build", "done", b, pr=_pr(), completed_at=b + 300),
                 _card("t_vc", "verify-code", "done", vc, pr=_pr(), parents=["t_b1"], verdict="pass",
                       completed_at=vc + 400),
                 _card("t_vb", "verify-behavior", "running", vb, pr=_pr(), parents=["t_b1"], completed_at=None)]
        runs = {"t_b1": [(b + 5, b + 300)], "t_vc": [(vc + 100, vc + 400)], "t_vb": [(vb + 7, vb + 50), (vb + 200, None)]}
        unit = _unit(cards, runs)
        self.assertEqual(_stage(unit, "ai_verification"), ("running", _ms(vc + 100), None))
        self.assertEqual((_card_of(unit, "t_vb")["active_seconds"], _card_of(unit, "t_vb")["anchor_epoch_ms"]),
                         (0, _ms(vb + 200)))
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"]), (295 + 300, [_ms(vb + 200)]))
        runs["t_vb"] = [(vb + 7, vb + 50), (vb + 200, vb + 290)]
        cards[2].update(status="done", verdict="pass", completed_at=vb + 290)
        settled = _unit(cards, runs, meta={"change_gates": [_gate()]})
        self.assertEqual(_stage(settled, "ai_verification"), ("pass", _ms(vc + 100), _ms(vc + 400)))
        self.assertEqual(_stage(settled, "merge_gate")[1], _ms(vc + 400))
        # A lane without run evidence leaves the stage end unavailable rather than a partial span.
        del runs["t_vc"]
        self.assertEqual(_stage(_unit(cards, runs), "ai_verification"), ("pass", _ms(vb + 200), None))

    def test_a_restarted_framing_card_also_times_only_its_current_attempt(self):
        define = _card("t_df", "define", "running", T0, completed_at=None)
        detail = _detail([define], {"t_df": [(T0, T0 + 40), (T0 + 100, None)]})
        latest = detail["framing_steps"][0]["latest"]
        self.assertEqual((latest["active_seconds"], latest["anchor_epoch_ms"]), (0, _ms(T0 + 100)))
        self.assertEqual([detail["framing_steps"][0][k] for k in ("started_ms", "ended_ms", "wall_seconds")],
                         [_ms(T0 + 100), None, None])
        # A finished step after an earlier Define card and a restart: only the newest card's current attempt, frozen.
        cards = [_card("t_d0", "define", "done", T0 - 9000, completed_at=T0 - 8000),
                 {**define, "status": "done", "completed_at": T0 + 160}]
        runs = {"t_d0": [(T0 - 8900, T0 - 8000)], "t_df": [(T0, T0 + 40), (T0 + 100, T0 + 160)]}
        step = _detail(cards, runs)["framing_steps"][0]
        self.assertEqual([step[k] for k in ("started_ms", "ended_ms", "wall_seconds")],
                         [_ms(T0 + 100), _ms(T0 + 160), 60])
        self.assertEqual(_detail(cards, {})["framing_steps"][0]["wall_seconds"], None)  # no run evidence: unavailable


class TestRailServedFields(unittest.TestCase):
    def _lanes(self, *verdicts: Any, status: str = "done") -> list[dict[str, Any]]:
        vendors = ("openai", "xai", "openai", "xai")
        phases = ("verify-code", "verify-code", "verify-behavior", "verify-behavior")
        out = [_card("t_b1", "build", "done", T0, pr=_pr())]
        for i, verdict in enumerate(verdicts):
            done = verdict is not None and status == "done"
            out.append(_card(f"t_l{i}", phases[i], "done" if done else "ready", T0 + 10 + i, pr=_pr(), parents=["t_b1"],
                             verdict=verdict, panel_id=PANEL, panel_vendor=vendors[i],
                             completed_at=T0 + 20 + i if done else None))
        return out

    def test_panel_serves_expected_and_decided_lanes(self):
        spawn = {"decision": "spawn_verify", "evidence": {"panel_id": PANEL, "expected_lane_count": 4}}
        cases = (((None, None, None, None), (), 4, 0), (("pass", None, "pass", None), (), 4, 2),
                 (("pass", "pass", "pass", "pass"), (), 4, 4), (("pass", "reject", "pass"), (spawn,), 4, 3),
                 (("pass", "inconclusive"), (), 2, 2))
        for verdicts, rows, expected, decided in cases:
            with self.subTest(verdicts=verdicts):
                panel = compute_panels(self._lanes(*verdicts), list(rows))[PANEL]
                self.assertEqual((panel["expected_lanes"], panel["decided_lanes"]), (expected, decided))
                unit = ws.project_workstream(_facts(self._lanes(*verdicts), meta={"governing_trail": list(rows)}))
                served = unit["units"][0]["panel"]
                self.assertEqual((served["expected_lanes"], served["decided_lanes"]), (expected, decided))
                _schemas().WorkstreamDetailResponse.model_validate(unit)

    def test_schema_bounds_the_lane_counts(self):
        unit = ws.project_workstream(_facts(self._lanes("pass", None)))["units"][0]
        model = _schemas().PanelV2
        model.model_validate(unit["panel"])
        for bad in ({"decided_lanes": 3}, {"expected_lanes": 1}, {"decided_lanes": -1}, {"expected_lanes": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                model.model_validate({**unit["panel"], **bad})

    def test_ready_to_land_is_the_land_precondition_and_stage_statuses_do_not_move(self):
        cards = self._lanes("pass", None, "pass", None)
        consensus = {"decision": "verify_panel_consensus", "result": "pass", "ts": "2027-01-01T00:00:00+00:00",
                     "evidence": {"panel_id": PANEL}}
        meta = {"change_gates": [_gate()], "mechanical_verifications": [_receipt("acme-api", "ruff")],
                "governing_trail": [consensus]}
        before = ws.project_workstream(_facts(cards, meta=meta))["units"][0]
        self.assertEqual((before["spine"], before["merge_gate"]["state"], before["merge_gate"]["ready_to_land"],
                          before["merge_state"]), (["pass", "pass", "pending", "pending"], "pending", False, "held"))
        self.assertEqual((before["panel"]["consensus"], before["panel"]["decided_lanes"], before["panel"]["expected_lanes"]),
                         ("pending", 2, 4))
        verified = ws.project_workstream(_facts(self._lanes("pass", "pass", "pass", "pass"), meta=meta))["units"][0]
        self.assertEqual((verified["state"], verified["merge_gate"]["ready_to_land"], verified["merge_state"]),
                         ("done", True, "ready"))
        auto = ws.project_workstream(_facts(self._lanes("pass", "pass", "pass", "pass"), meta=meta,
                                            merge_policy="auto"))["units"][0]
        self.assertTrue(auto["merge_gate"]["ready_to_land"])  # readiness, not who lands it
        merged = ws.project_workstream(_facts(cards, meta={**meta, "merged_prs": [{"repo": "acme/api", "number": 7}]}))
        self.assertTrue(merged["units"][0]["merge_gate"]["ready_to_land"])
        stale = ws.project_workstream(_facts(self._lanes("pass", "pass", "pass", "pass"),
                                             meta={"change_gates": [_gate("c" * 40)]}))["units"][0]
        self.assertFalse(stale["merge_gate"]["ready_to_land"])

    def test_recheck_panel_is_relabelled_and_keeps_its_contract(self):
        act = actions.recheck_panel_action(panel_id="vp_0123abcdef", workstream="ws-a")
        self.assertEqual((act["label"], act["consequence_label"]),
                         ("Re-evaluate panel", "Recomputes consensus from the lanes' current verdicts. "
                                               "Starts no new checks."))
        self.assertEqual((act["kind"], act["endpoint"], act["pins"], act["confirmation"]),
                         ("recheck_panel", "/panels/evaluate", {"panel_id": "vp_0123abcdef", "workstream": "ws-a"},
                          "none"))


class TestLandingIndex(unittest.TestCase):
    def test_each_lookup_returns_exactly_the_first_entry_the_linear_reader_returns(self):
        rng = random.Random(526)
        repos, heads = (None, "", " ", "acme/api", "ACME/API ", "acme/web", 7), (SHA, SHA.upper(), "c" * 40, None)
        for _ in range(1000):
            entries: list[Any] = [rng.choice((None, "x", {"number": "7"})) if rng.random() < 0.1 else {
                "repo": rng.choice(repos), "number": rng.choice((None, None, 0, 1, 2, True, 2.0)), "head_sha": rng.choice(heads),
                "change_id": rng.choice(("feat-x", "feat-y", 3, None)), "base_branch": rng.choice((None, "main", "dev"))}
                for _ in range(rng.randint(0, 8))]
            index = ws_core.LandingIndex(entries)
            for key in ("pr:acme/api#1", "pr:acme/api #2", "pr:#2", "pr:acme/web#2", "pr:acme/api#0", "local:x", None):
                self.assertIs(index.pr_entry(key), ws_core.merged_pr_entry(key, entries), (key, entries))
            seed = rng.choice([e for e in entries if isinstance(e, dict) and e["number"] is None] or [{}])  # near-hit
            near = {k: seed.get(k) if rng.random() < 0.8 else rng.choice((None, "feat-x", SHA, "acme/api", "main"))
                    for k in ("change_id", "head_sha", "repo", "base_branch")}
            target = {"branch": near.pop("change_id"), **near}
            card = {"local_target": rng.choice((target, target, target, None, "feat-x"))}
            self.assertIs(index.local_entry(card), ws_core.landed_local_entry(card, entries), (card, entries))

    def _lookup_work(self, units: int) -> dict[str, int]:
        """`LandingIndex` builds and matcher calls made inside `merged_ms` while projecting ``units`` merged PR and
        ``units`` landed local units over ``units`` unrelated history rows; each unit's served date is checked."""
        history = [{"repo": "acme/other", "number": n, "ts": T0} for n in range(1, units + 1)]
        landed = [{"repo": "acme/api", "number": n, "ts": T0 + n} for n in range(1, units + 1)]
        local = [{"repo": "acme/api", "number": None, "change_id": f"b{n}", "head_sha": SHA, "base_branch": "main",
                  "ts": T0 + n} for n in range(units)]
        cards = [_card(f"t_p{n}", "build", "done", T0 + n, pr=_pr(n)) for n in range(1, units + 1)]
        cards += [_card(f"t_l{n}", "build", "done", T0 + n, local_target={
            "repo": "acme/api", "branch": f"b{n}", "head_sha": SHA, "base_branch": "main"}) for n in range(units)]
        work = {"builds": 0, "compares": 0}
        in_lookup = False
        real_ms, real_init = wu.merged_ms, ws_core.LandingIndex.__init__

        def looked_up(*args: Any) -> Any:
            nonlocal in_lookup
            in_lookup = True
            try:
                return real_ms(*args)
            finally:
                in_lookup = False

        def built(index: Any, merged: Any) -> None:
            work["builds"] += 1
            real_init(index, merged)

        def counted(real: Any) -> Any:
            def compare(*args: Any) -> bool:
                work["compares"] += in_lookup
                return real(*args)
            return compare

        with mock.patch.object(wu, "merged_ms", looked_up), mock.patch.object(ws_core.LandingIndex, "__init__", built), \
                mock.patch.object(ws_core, "_merged_pr_matches", counted(ws_core._merged_pr_matches)), \
                mock.patch.object(ws_core, "_landed_local_matches", counted(ws_core._landed_local_matches)):
            served = ws.project_workstream(_facts(cards, meta={"merged_prs": history + landed + local}))["units"]
        self.assertEqual(sorted(u["change"]["merged_ms"] for u in served),
                         sorted(int(e["ts"] * 1000) for e in landed + local))
        return work

    def test_merged_ms_lookup_work_grows_linearly_with_merged_units(self):
        for units in (32, 64, 128):  # one build; one in-bucket compare per local unit, none per PR unit
            self.assertEqual(self._lookup_work(units), {"builds": 1, "compares": units}, units)


class TestServedLocalChange(unittest.TestCase):
    """A served Change agrees with its merge truth: head, landing and redaction never break the unit."""

    def test_a_late_build_for_an_older_head_never_becomes_the_served_head(self):
        old = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        cards = [_card("t_b1", "build", "done", T0, local_target=old),
                 _card("t_b2", "build", "done", T0 + 20, local_target={**old, "head_sha": OTHER_SHA}),
                 _card("t_b3", "build", "done", T0 + 30, local_target=old)]
        row = {"repo": "acme/api", "number": None, "change_id": "feat-x", "base_branch": "main"}
        landed = [{**row, "head_sha": SHA, "ts": T0 + 10}, {**row, "head_sha": OTHER_SHA, "ts": T0 + 25}]
        change = ws.project_workstream(_facts(cards, meta={"merged_prs": landed}))["units"][0]["change"]
        self.assertEqual((change["head_sha"], change["state"], change["merged_ms"]),
                         (OTHER_SHA, "merged", int((T0 + 25) * 1000)))

    def test_a_merged_local_unit_with_a_withheld_branch_still_serves_its_merged_change(self):
        target = {"repo": "acme/api", "branch": "/srv/checkouts/acme/feat", "head_sha": SHA, "base_branch": "main"}
        entry = {"repo": "acme/api", "number": None, "change_id": target["branch"], "head_sha": SHA,
                 "base_branch": "main", "ts": T0 + 100}
        facts = _facts([_card("t_b1", "build", "done", T0, local_target=target)], meta={"merged_prs": [entry]},
                       host_roots=("/srv/checkouts/acme",))
        detail = ws.project_workstream(facts)
        unit = detail["units"][0]
        self.assertEqual(unit["change"], {"forge": "local", "change_id": "[redacted]", "url": None, "head_sha": SHA,
                                          "state": "merged", "merged_ms": int((T0 + 100) * 1000)})
        self.assertEqual((unit["merge_state"], unit["badge"], unit["activity"]), ("merged", "Merged", "merged"))
        self.assertNotIn("/srv/checkouts", json.dumps(detail))
        _schemas().WorkstreamDetailResponse.model_validate(detail)
        _schemas().WorkstreamSummaryV2.model_validate(ws.summary_of(ws.with_attention(detail, {}), []))

    def test_a_merged_unit_without_a_servable_change_never_reads_merged(self):
        detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"merged_prs": [{"repo": "acme/api",
                                                                                       "number": 7, "ts": T0}]}))
        self.assertEqual(detail["units"][0]["merge_state"], "merged")
        with mock.patch.object(ws, "change_view", return_value=None):
            detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"merged_prs": [{"repo": "acme/api",
                                                                                           "number": 7, "ts": T0}]}))
        unit = detail["units"][0]
        self.assertEqual((unit["change"], unit["spine"][-1], unit["badge"]), (None, "pending", "Verifying"))
        self.assertNotIn("merged", (unit["merge_state"], unit["activity"]))
        _schemas().WorkstreamDetailResponse.model_validate(detail)
        _schemas().WorkstreamSummaryV2.model_validate(ws.summary_of(ws.with_attention(detail, {}), []))


def _row(key: str, state: str, merge_state: str = "not_started", change_state: Any = None) -> dict[str, Any]:
    """A served Unit row carrying only what `with_attention` reads to decide its ``activity``."""
    return {"key": key, "state": state, "merge_state": merge_state, "need": None, "badge": "Queued",
            "status_line": state, "change": None if change_state is None else {"change_id": 7, "state": change_state}}


def _ordered(units: list[dict[str, Any]], items: Any = None) -> list[tuple[str, str]]:
    detail = {"units": units, "framing_steps": [], "framing_cards": []}
    return [(u["key"], u["activity"]) for u in ws.with_attention(detail, items or {})["units"]]


class TestUnitOrder(unittest.TestCase):
    """Both v2 Workstream reads serve Units by final activity: needs you, active, queued, unknown, done; stable."""

    ROWS = (("needs_you", "needs_input", "not_started", None), ("attention", "attention", "not_started", None),
            ("running", "running", "not_started", None), ("running", "gate_wait", "not_started", None),
            ("waiting", "done", "ready", "open"), ("queued", "queued", "not_started", None),
            ("merged", "merged", "merged", "merged"), ("closed", "done", "held", "closed"))
    RANK = {"needs_you": 0, "attention": 1, "running": 1, "waiting": 1, "queued": 2, "merged": 4, "closed": 4}

    def test_interleaved_activities_group_by_priority_keeping_newest_first_ties(self):
        units = [_row("q1", "queued"), _row("m1", "merged", "merged", "merged"), _row("w1", "done", "ready", "open"),
                 _row("r1", "running"), _row("c1", "done", "held", "closed"), _row("n1", "needs_input"),
                 _row("q2", "queued"), _row("a1", "attention"), _row("n2", "human"), _row("g1", "gate_wait")]
        self.assertEqual(_ordered(units), [
            ("n1", "needs_you"), ("n2", "needs_you"), ("w1", "waiting"), ("r1", "running"), ("a1", "attention"),
            ("g1", "running"), ("q1", "queued"), ("q2", "queued"), ("m1", "merged"), ("c1", "closed")])
        self.assertEqual(_ordered([]), [])

    def test_an_owner_need_from_enrichment_moves_an_older_unit_first(self):
        units = [_row("q1", "queued"), _row("r1", "running"), _row("old", "queued")]
        item = {"id": "i_1", "kind": "reply", "needs_you": True}
        self.assertEqual(_ordered(units, {"old": item}), [("old", "needs_you"), ("r1", "running"), ("q1", "queued")])
        self.assertEqual(_ordered(units, {"old": {**item, "needs_you": False, "context": "x"}}),
                         [("r1", "running"), ("q1", "queued"), ("old", "queued")])

    def test_an_unknown_activity_sorts_after_queued_and_before_done_in_its_own_order(self):
        units = [_row("m1", "merged", "merged", "merged"), _row("x1", "running"), _row("q1", "queued"),
                 _row("x2", "running"), _row("r1", "attention")]
        odd = {"x1": "mystery", "x2": None}
        with mock.patch.object(ws, "unit_activity", side_effect=lambda u: odd.get(u["key"], wu.unit_activity(u))):
            self.assertEqual(_ordered(units), [("r1", "attention"), ("q1", "queued"), ("x1", "mystery"), ("x2", None),
                                               ("m1", "merged")])
        for bad in ({}, {"activity": ["queued"]}, {"activity": 0}, {"activity": " queued"}):
            self.assertEqual(wu.activity_rank(bad), 3, bad)

    def test_random_lists_keep_membership_and_rows_sort_stably_and_repeatably(self):
        rng = random.Random(1)
        for _ in range(300):
            units = [_row(f"u{i}", *rng.choice(self.ROWS)[1:]) for i in range(rng.randint(0, 9))]
            detail = {"units": units, "framing_steps": [], "framing_cards": []}
            served = ws.with_attention(detail, {})
            got = [(u["key"], u["activity"]) for u in served["units"]]
            annotated = [(u["key"], wu.unit_activity(u)) for u in units]
            self.assertEqual(got, sorted(annotated, key=lambda kv: self.RANK[kv[1]]))
            self.assertEqual(ws.with_attention(served, {})["units"], served["units"])
            self.assertEqual([u["key"] for u in detail["units"]], [f"u{i}" for i in range(len(units))])  # no mutation

    def test_list_and_detail_routes_serve_the_same_priority_order_on_warm_and_filtered_reads(self):
        from factonio import trail

        with _home() as home:
            _fixtures()[1]._insert_cards(home / "kanban.db", "ws-order", [
                {"id": "t_n", "title": "[build] N", "status": "blocked", "block_kind": "needs_input",
                 "skill": "factonio:build", "offset": 0, "meta": {"repo": "acme/api", "pr_number": 1}},
                {"id": "t_m", "title": "[build] M", "status": "done", "skill": "factonio:build", "offset": 10,
                 "meta": {"repo": "acme/api", "pr_number": 2}},
                {"id": "t_r", "title": "[build] R", "status": "running", "skill": "factonio:build", "offset": 20,
                 "meta": {"repo": "acme/api", "pr_number": 3}},
                {"id": "t_q", "title": "[build] Q", "status": "ready", "skill": "factonio:build", "offset": 30}])
            trail.log_decision("land_change", workstream="ws-order", repo_slug="acme/api", why="Gate green",
                               evidence={"repo": "acme/api", "change_id": 2}, result="merged")
            api, client = _client()
            want = [("pr:acme/api#1", "needs_you"), ("pr:acme/api#3", "running"), ("card:t_q", "queued"),
                    ("pr:acme/api#2", "merged")]
            for _ in range(2):  # cold, then warm
                res = client.get(f"{API}/v2/workstreams/ws-order")
                self.assertEqual(res.status_code, 200, res.text)
                detail = api._schemas.WorkstreamDetailResponse.model_validate(res.json()).model_dump(mode="json")
                self.assertEqual([(u["key"], u["activity"]) for u in detail["units"]], want)
                for params in ({"scope": "global"}, {"scope": "global", "limit": "1"},
                               {"scope": "global", "status": detail["status"]}):
                    res = client.get(f"{API}/v2/workstreams", params=params)
                    self.assertEqual(res.status_code, 200, res.text)
                    [summary] = res.json()["workstreams"]
                    self.assertEqual(summary["version"], detail["version"])
                    self.assertEqual([(u["key"], u["activity"]) for u in summary["units"]], want, params)
            self.assertEqual(client.get(f"{API}/v2/workstreams", params={"limit": "0"}).json()["detail"]["code"],
                             "invalid_request")
            self.assertEqual(client.get(f"{API}/v2/workstreams/ws-none").status_code, 404)


class TestCaptureFixturesServedContract(unittest.TestCase):
    """The README capture fixtures serve the Merge Gate the way `workstream_units` does (`servedPayload`)."""

    def test_a_green_landable_change_reads_ready_with_or_without_a_need_and_a_pending_gate_never_ended(self):
        from tests.test_desktop_plugin import _HAS_NODE, _shim_probe
        if not _HAS_NODE:
            self.skipTest("node is required for the capture fixtures")
        v2 = _shim_probe()["v2"]
        details = [u for model, p in v2.values() if model == "WorkstreamDetailResponse" for u in p["units"]]
        self.assertTrue(any(u["stage_flow"][3]["status"] == "pending" for u in details))
        for unit in details:
            if unit["stage_flow"][3]["status"] == "pending":
                self.assertIsNone(unit["stage_flow"][3]["ended_ms"], unit["key"])
        for scene, want in (("pass", "ready"), ("fastpath", "ready"), ("blocked", "held"), ("pending", "held")):
            listed = v2[f"verify-{scene} /v2/workstreams?scope=session"][1]["workstreams"][0]["units"][0]
            [detail] = v2[f"verify-{scene} /v2/workstreams/omnim-ai-factonio-search-filters"][1]["units"]
            for unit in (listed, detail):
                self.assertEqual(unit["merge_state"], want, scene)
        for surface in ("sidebar", "dashboard"):  # the calm scene drops the land_change need, never the readiness
            [calm] = [u for w in v2[f"calm/{surface} /v2/workstreams?scope=global"][1]["workstreams"]
                      for u in w["units"] if u["key"] == "pr:352"]
            self.assertEqual((calm["need"], calm["merge_state"], calm["badge"]), (None, "ready", "Ready to merge"))

    def test_the_landing_copy_case_serves_the_previews_three_reruns_and_only_its_reruns_scene_four(self):
        from tests.test_desktop_plugin import _HAS_NODE, _shim_probe
        if not _HAS_NODE:
            self.skipTest("node is required for the capture fixtures")
        v2 = _shim_probe()["v2"]

        def landing(scene: str) -> tuple:
            [unit] = [u for u in v2[f"retry-{scene} /v2/workstreams/omnim-ai-factonio-landing-copy"][1]["units"] if u["key"] == "local:landing-copy"]
            [rnd] = unit["rounds"]
            replaced = [c["phase"] for c in rnd["cards"] if c["superseded"]]
            mech = rnd["mechanical"]
            return (unit["retry_summary"]["reruns"], replaced, [(e["harness_passed"], e["harness_total"]) for e in mech["earlier_runs"]],
                    (mech["harness_passed"], mech["harness_total"]))

        for scene in ("1", "all"):
            self.assertEqual(landing(scene), (3, ["verify-code", "verify-behavior"], [(6, 7)], (7, 7)), scene)
        self.assertEqual(landing("reruns"), (4, ["verify-code", "verify-behavior", "verify-behavior"], [(6, 7)], (7, 7)))


class TestRailBackendProbe(unittest.TestCase):
    """`tools/rail_backend_probe.py`, the Behavior Check's self-contained backend setup, run end to end: real Kanban /
    trail / gate stores in a throwaway home, read through the real router in fresh interpreters."""

    def test_the_probe_seeds_reads_and_passes_every_check_in_a_throwaway_home(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "report.json"
            run = subprocess.run([sys.executable, str(PLUGIN_ROOT / "tools" / "rail_backend_probe.py"), "--keep-home",
                                  str(home), "--out", str(out)], capture_output=True, text=True, timeout=600, check=False)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue((home / "probe" / ".hermes" / "kanban.db").is_file())  # everything lives under the home
        self.assertEqual(run.returncode, 0, [c for c in report["checks"] if not c["ok"]] or run.stderr[-2000:])
        self.assertEqual(len(report["checks"]), 24)
        facts = report["facts"]
        self.assertEqual([(facts[k]["consensus"], facts[k]["decided_lanes"], facts[k]["ready_to_land"]) for k in
                          ("pending", "pass")], [("pending", 2, False), ("pass", 4, True)])
        self.assertEqual(facts["restart"]["done"]["card_active_seconds"], 90)
        self.assertEqual(sorted({tuple(m["unit"][:1]) for m in facts["mixed"].values()}), [(0,), (50,), (90,)])


if __name__ == "__main__":
    unittest.main()
