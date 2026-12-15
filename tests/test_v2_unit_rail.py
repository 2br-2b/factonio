"""`/v2` Unit rail facts: the current-iteration execution clocks (stage, Card / lane and unit timers read only the
current attempt of the newest round) and the three additive served fields (`panel.expected_lanes`,
`panel.decided_lanes`, `merge_gate.ready_to_land`) the Desktop rail renders without deciding anything."""

from __future__ import annotations

import sys
import unittest
from typing import Any

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.metrics.workstream_summary import compute_panels  # noqa: E402
from factonio.projections import actions  # noqa: E402
from factonio.projections import workstreams as ws  # noqa: E402
from tests.test_v2_workstreams import PANEL, T0, _card, _facts, _gate, _pr, _receipt, _schemas  # noqa: E402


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
        self.assertEqual((before["spine"], before["merge_gate"]["state"], before["merge_gate"]["ready_to_land"]),
                         (["pass", "pass", "pending", "pass"], "pass", False))
        self.assertEqual((before["panel"]["consensus"], before["panel"]["decided_lanes"], before["panel"]["expected_lanes"]),
                         ("pending", 2, 4))
        verified = ws.project_workstream(_facts(self._lanes("pass", "pass", "pass", "pass"), meta=meta))["units"][0]
        self.assertEqual((verified["state"], verified["merge_gate"]["ready_to_land"]), ("done", True))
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
