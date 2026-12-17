"""`GET /v2/insights?performance=1` (`projections/performance.py`, `projections/insights.py`): seeded unequal
samples, sample-based statistics, shared UTC time boundaries, receipt timings (overlapping Formal hooks), repository
and worker scoping, observation freshness, strict errors, and the read-only, Insights-only read path."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._mechanical_verify import FORMAL, HOOK_RESULTS, HOOKS, MECHANICAL_CHECKS, _receipt
from tests.test_insights_observation import _admitted, _call
from tests.test_watchdog_metrics_api import _api, _kanban_conn, _load_plugin_api, _write_registry

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.foundation import store_kanban  # noqa: E402
from factonio.metrics import observation as obs  # noqa: E402
from factonio.metrics import observation_store as store  # noqa: E402
from factonio.projections import insights, memo  # noqa: E402
from factonio.projections import performance as pf  # noqa: E402

URL = "/api/plugins/factonio/v2/insights"
HOUR_MS, DAY_MS = 3_600_000, 86_400_000
METRIC_IDS = ["step_seconds", "output_tokens_per_call", "call_seconds", "calls_per_run", "run_seconds",
              "mechanical_seconds", "formal_seconds"]
UNITS = ["seconds", "tokens", "seconds", "calls", "seconds", "seconds", "seconds"]
LEGACY_KEYS = ["buckets", "generated_ms", "phase_durations", "range", "repo", "tiles"]
BARRIER = "hold" + "out"


def _summary(calls: int, *, output: Optional[int] = None, seconds: Optional[float] = None, lost: int = 0,
             output_calls: Optional[int] = None, duration_calls: Optional[int] = None) -> obs.RunSummary:
    return obs.RunSummary("k" * 64, "default", "t1", 1, "ws", "build", "anthropic", "m", calls,
                          calls if duration_calls is None else duration_calls, seconds or 0.0,
                          calls if output_calls is None else output_calls, output or 0, 0, lost, 0, 0,
                          1_800_000_000.0 if calls else None, 1_800_000_000.0 if calls else None)


def _run(identity: str, ended_s: float, wall: float, phase: str = "build") -> pf.WorkerRun:
    return pf.WorkerRun(identity, "ws", phase, ended_s - wall, ended_s, None)


def _formal_receipt(*, mechanical: Optional[float] = 20.0, formal: tuple[Any, ...] = ((11.0, True), (17.0, True)),
                    total: Optional[float] = 28.0, required: bool = True, repo: str = "acme/api") -> dict[str, Any]:
    """Required ``f1`` and optional ``f2`` Formal hooks with ``formal`` ``(duration_s, ok)`` timings."""
    results = [{"name": f"f{i + 1}", "kind": "formal_spec", "ok": ok, **({"duration_s": d} if d is not None else {})}
               for i, (d, ok) in enumerate(formal)]
    spec = {**FORMAL, "hook_count": len(formal), **({"duration_s": total} if total is not None else {})}
    checks = {**MECHANICAL_CHECKS, **({"duration_s": mechanical} if mechanical is not None else {})}
    return _receipt(repo=repo, mechanical_checks=checks, formal_spec=spec,
                    required_hooks=[*HOOKS, *([{"name": "f1", "kind": "formal_spec", "optional": False}] if required else [])],
                    hook_results=[*HOOK_RESULTS, *results[:1]], optional_hook_results=results[1:])


def _replace(summary: obs.RunSummary, **changes: Any) -> obs.RunSummary:
    import dataclasses

    return dataclasses.replace(summary, **changes)


def _facts(fact: Optional[pf.Receipt]) -> tuple[Any, ...]:
    assert fact is not None
    return fact.mechanical_s, fact.formal_s, fact.formal_ran


def _series(perf: dict[str, Any], metric: str) -> dict[str, Any]:
    return next(s for s in perf["series"] if s["metric"] == metric)


def _unexecuted(label: str) -> dict[str, Any]:
    """A receipt that stays valid while one timed execution did not run and pass (`_formal_receipt` hooks)."""
    receipt = _formal_receipt()
    checks, required, optional = receipt["mechanical_checks"], receipt["hook_results"][-1], receipt["optional_hook_results"][0]
    {"skipped checks": lambda: (receipt.update(harness_present=False), checks.update(status="skipped", ran=False)),
     "failed hook": lambda: required.update(ok=False),
     "skipped optional Formal hook": lambda: optional.update(skipped=True),
     "not-run hook": lambda: optional.update(ran=False),
     "skipped Formal gate": lambda: receipt["formal_spec"].update(status="skipped")}[label]()
    return receipt


_UNEXECUTED = {"skipped checks": (None, 28.0), "failed hook": (20.0, None), "skipped optional Formal hook": (20.0, None),
               "not-run hook": (20.0, None), "skipped Formal gate": (20.0, None)}


class TestPerformanceSummaryCore(unittest.TestCase):
    def test_performance_summary_statistics_average_the_middle_pair_and_use_nearest_rank_p90(self):
        self.assertEqual(pf.stats([4.0, 1.0, 3.0, 2.0]), (4, 2.5, 4.0))
        self.assertEqual(pf.stats([float(v) for v in range(1, 11)]), (10, 5.5, 9.0))
        self.assertEqual(pf.stats([float(v) for v in range(1, 12)]), (11, 6.0, 10.0))
        self.assertEqual(pf.stats([7.0]), (1, 7.0, 7.0))
        self.assertEqual(pf.stats([]), (0, None, None))

    def test_performance_summary_unequal_runs_are_one_sample_each_not_call_weighted(self):
        light = pf.run_observations(_run("a", 1_800_000_000, 30), _summary(1, output=100, seconds=2.0))
        heavy = pf.run_observations(_run("b", 1_800_000_100, 90), _summary(9, output=8100, seconds=90.0))
        values = {o.metric: [] for o in light}
        for o in light + heavy:
            values[o.metric].append(o.value)
        self.assertEqual(values["output_tokens_per_call"], [100.0, 900.0])
        self.assertEqual(pf.stats(values["output_tokens_per_call"]), (2, 500.0, 900.0))
        self.assertEqual(values["calls_per_run"], [1.0, 9.0])
        self.assertEqual(values["step_seconds"], [30.0, 10.0])  # wall including tools / observed calls
        self.assertEqual(values["call_seconds"], [2.0, 10.0])
        self.assertEqual(values["run_seconds"], [30.0, 90.0])
        self.assertEqual({o.ts_ms for o in heavy}, {1_800_000_100_000})  # dated by the run end

    def test_performance_summary_call_metrics_need_complete_paired_evidence(self):
        values = pf.call_values(40.0, _summary(4, output=400, seconds=8.0, output_calls=3))
        self.assertEqual(values, {"step_seconds": 10.0, "output_tokens_per_call": None, "call_seconds": 2.0,
                                  "calls_per_run": 4.0})
        self.assertEqual(pf.call_values(40.0, _summary(4, output=400, seconds=8.0, duration_calls=2))["call_seconds"],
                         None)
        for summary in (None, _summary(4, output=400, seconds=8.0, lost=1), _summary(0)):
            with self.subTest(summary=summary):
                self.assertEqual(set(pf.call_values(40.0, summary).values()), {None})

    def test_performance_summary_a_run_without_observation_keeps_only_its_wall_time(self):
        found = {o.metric: o.value for o in pf.run_observations(_run("old", 1_800_000_000, 75), None)}
        self.assertEqual(found, {"step_seconds": None, "output_tokens_per_call": None, "call_seconds": None,
                                 "calls_per_run": None, "run_seconds": 75.0})
        self.assertEqual(pf.run_route(None), "unknown")

    def test_performance_summary_receipts_keep_wall_and_overlapping_formal_sum_apart(self):
        fact = pf.receipt_fact("d", 5, "pass", _formal_receipt())
        self.assertEqual((fact.mechanical_s, fact.formal_s, fact.formal_ran), (20.0, 28.0, True))
        self.assertEqual([o.value for o in pf.receipt_observations(fact)], [20.0, 28.0])
        gaps = {"untimed hook": _formal_receipt(formal=((11.0, True), (None, True))),
                "failed optional hook": _formal_receipt(formal=((11.0, True), (17.0, False))),
                "total mismatch": _formal_receipt(total=27.0), "no recorded total": _formal_receipt(total=None)}
        for label, receipt in gaps.items():
            with self.subTest(label=label):
                fact = pf.receipt_fact("d", 5, "pass", receipt)
                self.assertEqual((fact.mechanical_s, fact.formal_s, fact.formal_ran), (20.0, None, True))
        legacy = pf.receipt_fact("d", 5, "pass", _receipt(repo="acme/api"))
        self.assertEqual((legacy.mechanical_s, legacy.formal_s, legacy.formal_ran), (None, None, False))
        self.assertEqual(len(pf.receipt_observations(legacy)), 1)
        self.assertEqual(pf.receipt_fact("d", 5, "pass", _formal_receipt(mechanical=None)).formal_s, 28.0)
        self.assertIsNone(pf.receipt_fact("d", 5, "fail", _formal_receipt()))
        self.assertIsNone(pf.receipt_fact("d", None, "pass", _formal_receipt()))
        failing = _formal_receipt()
        failing["status"], failing["ok"] = "fail", False
        self.assertIsNone(pf.receipt_fact("d", 5, "pass", failing))
        for evidence in ("{not json", "[]", json.dumps({**_formal_receipt(), "schema_version": "1"})):
            row = {"id": "d", "ts": "2026-12-09T10:00:00.000000Z", "repo_slug": "acme-api", "result": "pass",
                   "evidence_json": evidence}
            self.assertIsNone(pf.receipt_row(row))
        row = {"id": "d", "ts": "2026-12-09T10:00:00.000000Z", "repo_slug": "acme-api", "result": "pass",
               "evidence_json": json.dumps(_formal_receipt())}
        slug, repo, fact = pf.receipt_row(row)
        self.assertEqual((slug, repo, fact.ts_ms), ("acme-api", "acme/api", 1_796_810_400_000))
        self.assertIsNone(pf.receipt_row({**row, "ts": "yesterday"}))

    def test_performance_summary_only_executed_passing_checks_are_timings(self):
        for label, (mechanical, formal) in _UNEXECUTED.items():
            with self.subTest(label=label):
                self.assertEqual(_facts(pf.receipt_fact("d", 5, "pass", _unexecuted(label))), (mechanical, formal, True))
        for status, ran, ok in (("pending", True, True), ("pass", False, True), ("pass", True, False)):
            receipt = _formal_receipt()
            receipt["mechanical_checks"].update(status=status, ran=ran, ok=ok)
            fact = pf.receipt_fact("d", 5, "pass", receipt)
            self.assertTrue(fact is None or fact.mechanical_s is None, (status, ran, ok))
        kept = _formal_receipt(total=11.0)  # the skipped optional hook is not part of the executed Formal sum
        kept["optional_hook_results"][0]["skipped"] = True
        self.assertEqual(_facts(pf.receipt_fact("d", 5, "pass", kept)), (20.0, 11.0, True))

    def test_performance_summary_buckets_are_inclusive_exclusive_and_never_future(self):
        edges = [(0, 100), (100, 200), (200, 300)]
        window = pf.Window(edges, 250, 300)
        seen = [pf.Observation("run_seconds", ts, v, str(ts)) for ts, v in
                ((0, 1.0), (99, 2.0), (100, 3.0), (250, 4.0), (251, 99.0), (300, 99.0), (-1, 99.0),
                 (-300, 10.0), (-50, 6.0), (-49, 77.0))]
        out = pf.series("run_seconds", "seconds", seen, window, False)
        self.assertEqual([(p["count"], p["median"]) for p in out["points"]], [(2, 1.5), (1, 3.0), (1, 4.0)])
        self.assertEqual((out["count"], out["median"], out["p90"], out["state"]), (4, 2.5, 4.0, "ok"))
        # previous: the same elapsed portion ([-300, -50]) of the immediately previous equal span
        self.assertEqual((out["previous_median"], out["change_pct"]), (8.0, -68.8))
        self.assertEqual([p["state"] for p in out["points"]], ["ok", "ok", "ok"])
        zero = pf.series("run_seconds", "seconds", [*seen, pf.Observation("run_seconds", -200, 0.0, "z")][:4]
                         + [pf.Observation("run_seconds", -200, 0.0, "z")], window, False)
        self.assertEqual((zero["previous_median"], zero["change_pct"]), (0.0, None))
        flat = pf.series("run_seconds", "seconds", seen, pf.Window(edges, 250, None), False)
        self.assertEqual((flat["previous_median"], flat["change_pct"]), (None, None))
        gap = pf.series("call_seconds", "seconds", [pf.Observation("call_seconds", 120, None, "g")], window, False)
        self.assertEqual([p["state"] for p in gap["points"]], ["empty", "partial", "empty"])
        self.assertEqual((gap["state"], gap["count"], gap["median"]), ("partial", 0, None))
        down = pf.series("call_seconds", "seconds", seen, window, True)
        self.assertEqual((down["state"], down["count"], down["previous_median"]), ("unavailable", 0, None))
        self.assertEqual({p["state"] for p in down["points"]}, {"unavailable"})

    def test_performance_summary_hourly_and_day_windows(self):
        now = 20_796 * DAY_MS + 13 * HOUR_MS + 5 * 60_000  # 2026-12-09 13:05 UTC
        rolling = insights.bucket_edges("24h", now, None)
        self.assertEqual((len(rolling), rolling[-1], rolling[0][0]), (24, (now - 5 * 60_000, now - 5 * 60_000 + HOUR_MS),
                                                                     now - 5 * 60_000 + HOUR_MS - DAY_MS))
        day = insights.bucket_edges("24h", now, None, 20_790 * DAY_MS)
        self.assertEqual((day[0][0], day[-1][1], {e - s for s, e in day}), (20_790 * DAY_MS, 20_791 * DAY_MS, {HOUR_MS}))
        self.assertEqual(insights.parse_query({"range": "24h", "day": "2026-12-09"}, now).day_ms, 20_796 * DAY_MS)
        parsed = insights.parse_query({"performance": "1", "phase": "build", "route": "anthropic"}, now)
        self.assertEqual(parsed, insights.Query("30d", None, None, True, "build", "anthropic"))
        for query in ({"day": "2026-12-09"}, {"range": "7d", "day": "2026-12-09"}, {"range": "24h", "day": "2026-12-10"},
                      {"range": "24h", "day": "2026-02-30"}, {"range": "24h", "day": "2026-1-09"},
                      {"range": "24h", "day": "２０２６-12-09"}, {"range": "24h", "day": "1969-12-31"},
                      {"performance": "0"}, {"performance": "true"}, {"performance": ""}, {"phase": "build"},
                      {"route": "x"}, {"range": "1d"}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                insights.parse_query(query, now)


    def test_performance_summary_hourly_tiles_fold_from_hourly_buckets_with_the_previous_day(self):
        now = 20_796 * DAY_MS + 13 * HOUR_MS + 5 * 60_000
        facts = [insights.Fact("code", now - h * HOUR_MS, "ws", float(h % 2)) for h in range(0, 48, 3)]
        edges = insights.bucket_edges("24h", now, None)
        payload = insights.project(facts, range_key="24h", repo=None, now_ms=now, edges=edges)
        earlier = insights.project(facts, range_key="24h", repo=None, now_ms=now - DAY_MS,
                                   edges=insights.bucket_edges("24h", now - DAY_MS, None))
        self.assertEqual(sum(b["code_check"]["total"] for b in payload["buckets"]), 8)
        self.assertEqual([t["previous"] for t in payload["tiles"]], [t["value"] for t in earlier["tiles"]])

    def test_performance_summary_quality_sections_share_the_time_cut(self):
        now = 20_796 * DAY_MS + 13 * HOUR_MS + 5 * 60_000
        late = [insights.Fact("code", now + 1, "ws", 1.0), insights.Fact("phase:build", now + 60_000, "ws", 9.0)]
        for key in ("24h", "7d", "30d", "all"):
            edges = insights.bucket_edges(key, now, None)
            span = edges[-1][1] - edges[0][0]
            shifted = [(s - span, e - span) for s, e in edges]
            facts = [insights.Fact("code", now, "ws", 1.0), insights.Fact("behavior", edges[0][0], "ws", 0.0),
                     insights.Fact("phase:build", now - 1, "ws", 30.0), insights.Fact("code", now - span, "ws", 0.0),
                     insights.Fact("escape", now - span - 1, "ws", 1.0)]
            with self.subTest(range=key):
                # without future facts every section is the uncut fold (the legacy payload)
                payload = insights.project(facts, range_key=key, repo=None, now_ms=now, edges=edges)
                buckets = insights.fold_buckets(facts, edges)
                prior = None if key == "all" else insights.fold_buckets(facts, shifted)
                self.assertEqual((payload["buckets"], payload["tiles"], payload["phase_durations"]),
                                 (buckets, insights.fold_tiles(buckets, prior),
                                  insights.phase_durations(facts, edges[0][0], edges[-1][1])))
                # samples after the cut (and the previous window's tail after the shifted cut) contribute nothing
                tail = [] if key == "all" else [insights.Fact("code", now - span + 1, "ws", 1.0)]
                cut = insights.project([*facts, *late, *tail], range_key=key, repo=None, now_ms=now, edges=edges)
                self.assertEqual(cut, payload)

    def test_performance_summary_change_pct_uses_unrounded_sample_medians(self):
        def change(current: float, prior: float) -> dict[str, Any]:
            seen = [pf.Observation("call_seconds", 150, current, "c"), pf.Observation("call_seconds", 50, prior, "p")]
            return pf.series("call_seconds", "seconds", seen, pf.Window([(100, 200)], 200, 100), False)

        out = change(0.0024, 0.0014)
        self.assertEqual((out["median"], out["previous_median"], out["change_pct"]), (0.002, 0.001, 71.4))
        small = change(0.0008, 0.0004)  # a positive prior median that rounds to zero for display still compares
        self.assertEqual((small["previous_median"], small["change_pct"]), (0.0, 100.0))

    def test_performance_summary_extreme_run_epochs_are_invalid_not_a_crash(self):
        task = {"id": "t", "assignee": "factonio", "skills": '["factonio:build"]', "workstream": "ws"}
        runs = {"t": [{"id": i, "started_at": 1_800_000_000, "ended_at": end, "profile": "factonio"}
                      for i, end in enumerate((1e308, 1_800_000_005, 5e12, -1.0), 1)]}
        found = pf.worker_runs([task], runs, [], board="default", generation=None)
        self.assertEqual([(r.identity, r.ended_s - r.started_s) for r in found], [("t#2", 5.0)])

    def test_performance_summary_extreme_values_are_gaps_or_finite_never_a_crash(self):
        from dashboard import schemas

        big, inf, nan = 1e308, float("inf"), float("nan")
        huge = _summary(1, output=1, seconds=1.0)
        cases: list[tuple[str, Any, Any]] = [
            ("median of a 1e308 pair", lambda: pf.stats([big, big]), (2, big, big)),
            ("odd count near the maximum", lambda: pf.stats([big, 1.0, big]), (3, big, big)),
            ("median helper", lambda: pf.median([big, big / 2]), big * 0.75),
            ("finite gate", lambda: [pf.finite_number(v) for v in (inf, -inf, nan, 10**400, True, "1", 2)],
             [None, None, None, None, None, None, 2.0]),
            ("call metrics from an integer total beyond float range",
             lambda: pf.call_values(5.0, _replace(huge, output_sum=10**400))["output_tokens_per_call"], None),
            ("call metrics from a non-finite duration total",
             lambda: pf.call_values(5.0, _replace(huge, duration_sum=inf))["call_seconds"], None),
            ("wall seconds per call stays finite", lambda: pf.call_values(big, huge)["step_seconds"], big),
            ("Formal 1e308 pair keeps Mechanical wall time", lambda: _facts(
                pf.receipt_fact("d", 5, "pass", _formal_receipt(formal=((big, True), (big, True)), total=big))),
             (20.0, None, True)),
            ("Formal infinite duration", lambda: _facts(
                pf.receipt_fact("d", 5, "pass", _formal_receipt(formal=((inf, True), (1.0, True)), total=inf))),
             (20.0, None, True)),
            ("Mechanical non-finite wall time", lambda: _facts(pf.receipt_fact("d", 5, "pass", _formal_receipt(
                mechanical=nan))), (None, 28.0, True)),
            ("change_pct overflow", lambda: pf._change_pct(big, 1e-300), None),
            ("change_pct finite", lambda: pf._change_pct(big, big / 2), 100.0),
            ("epoch-to-ms overflow", lambda: [insights._ms(v) for v in (1e306, -1e306, inf, nan, 1_800_000_000)],
             [None, None, None, None, 1_800_000_000_000]),
            ("phase median of a 1e308 pair", lambda: insights.phase_durations(
                [insights.Fact("phase:build", 5, "ws", big)] * 2, 0, 10)[2]["median_seconds"], big),
        ]
        for label, compute, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(compute(), expected)
        window = pf.Window([(100, 200)], 200, 100)
        for values in ((big, big), (big, 1e-300), (0.0, big)):
            seen = [pf.Observation(metric, ts, v, f"{metric}{ts}") for metric, _ in pf.METRICS
                    for ts, v in ((150, values[0]), (160, values[0]), (50, values[1]))]
            for out in pf.project_performance(seen, window, calls_unavailable=False, scope=[], phase=None, route=None,
                                              phases=[], routes=[])["series"]:
                with self.subTest(values=values, metric=out["metric"]):
                    schemas.InsightsPerformanceSeries.model_validate(out)  # finite numbers only on the wire
                    self.assertEqual((out["count"], out["median"]), (2, round(values[0], 3)))

    def test_performance_summary_snapshot_digests_only_samples_a_series_reads(self):
        window = pf.Window([(100, 200)], 150, 100)
        seen = [pf.Observation("run_seconds", 120, 1.0, "now"), pf.Observation("run_seconds", 30, 2.0, "prior")]

        def token(*extra: pf.Observation) -> str:
            return pf.snapshot(["24h"], window, [*seen, *extra], ["ok"])

        for unread in (180, 150 + 1, 70, 99):  # past the time cut, or past the shifted cut of the comparison span
            with self.subTest(ts=unread):
                self.assertEqual(token(pf.Observation("run_seconds", unread, 9.0, "x")), token())
        self.assertNotEqual(token(pf.Observation("run_seconds", 40, 9.0, "x")), token())
        self.assertNotEqual(token(pf.Observation("run_seconds", 150, 9.0, "x")), token())

    def test_performance_summary_wire_models_reject_hostile_payloads(self):
        from dashboard import schemas

        point = {"start_ms": 0, "end_ms": 10, "state": "ok", "count": 1, "median": 1.0, "p90": 1.0}
        series = {"metric": "run_seconds", "unit": "seconds", "state": "ok", "count": 1, "median": 1.0, "p90": 1.0,
                  "previous_median": None, "change_pct": None, "points": [point]}
        schemas.InsightsPerformanceSeries.model_validate(series)
        for bad in ({"median": float("nan")}, {"p90": float("inf")}, {"count": 0}, {"count": 2, "median": None},
                    {"unit": "ms"}, {"state": "fresh"}, {"count": True}, {"extra": 1}, {"median": "1"},
                    {"points": [{**point, "count": -1}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                schemas.InsightsPerformanceSeries.model_validate({**series, **bad})
        legacy = {"range": "24h", "repo": None, "tiles": [], "phase_durations": [], "generated_ms": 1,
                  "buckets": [{"start_ms": 0, "end_ms": 10, "code_check": {"pass": 0, "total": 0},
                               "behavior_check": {"pass": 0, "total": 0}, "escapes": {"escaped": 0, "verified": 0},
                               "retries": {"retries": 0, "units": 0}, "workstreams_started": 0}]}
        perf = {"snapshot": "s", "phase": None, "route": None, "phases": [], "routes": [], "series": [series]}
        schemas.InsightsPerformanceResponse.model_validate({**legacy, "performance": perf})
        misaligned = {**perf, "series": [{**series, "points": [{**point, "end_ms": 11}]}]}
        with self.assertRaises(ValueError):
            schemas.InsightsPerformanceResponse.model_validate({**legacy, "performance": misaligned})
        with self.assertRaises(ValueError):
            schemas.InsightsResponse.model_validate({**legacy, "performance": perf})


# --- route ---------------------------------------------------------------------------------------------------------


def _seed_card(db: Path, task: str, ws: str, repo: str, skills: str, runs: list[tuple[int, float, float, bool]]) -> None:
    """One Factonio Card stamped with ``repo`` and its ``(run_id, started, ended, admitted)`` runs."""
    with _kanban_conn(db) as conn:
        conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, skills, body, created_at) VALUES "
                     "(?, ?, 'factonio', 'done', ?, ?, ?, ?)",
                     (task, f"[x] {task}", ws, json.dumps([skills]), f"- Repository: `{repo}`\n",
                      int(min(r[1] for r in runs)) - 60))
        for run_id, started, ended, admitted in runs:
            conn.execute("INSERT INTO task_runs (id, task_id, profile, status, started_at, ended_at) VALUES "
                         "(?, ?, 'factonio', 'done', ?, ?)", (run_id, task, int(started), int(ended)))
            if admitted:
                payload = _admitted(run_id, f"sess-{run_id}", task=task)
                conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES "
                             "(?, ?, 'owner_admitted', ?, ?)", (task, run_id, payload, int(started) + 1))


def _observe(db: Path, task: str, run_id: int, ws: str, calls: list[tuple[float, float, int]], now: float,
             provider: str = "anthropic") -> None:
    """Record ``(ended_at, duration, output)`` calls for one admitted run through the Unit 1 writer."""
    task_row, run, event, generation = store_kanban.query_run_attribution(db, task, run_id)
    binding = obs.WorkerBinding("default", task, run_id, ws)
    ctx = obs.run_context(binding, task_row, run, obs.admission_record("default", task, run_id, event), generation)
    assert ctx is not None
    facts = []
    for ended, duration, output in calls:
        payload = _call(f"{run_id}-{int(ended)}", session=f"sess-{run_id}", ago=now - ended + duration, dur=duration,
                        out=output, now=now)
        payload["provider"] = provider
        fact = obs.call_fact(payload)
        assert fact is not None
        facts.append(fact)
    store.record_calls(ctx, facts, now=now)


def _log_receipt(receipt: dict[str, Any], repo_slug: str = "acme-api", workstream: str = "ws-api",
                 card_id: str = "") -> None:
    from factonio import trail
    from factonio.foundation.vocabulary import MECHANICAL_VERIFY_DECISION

    trail.log_decision(MECHANICAL_VERIFY_DECISION, workstream=workstream, repo_slug=repo_slug, phase="verify",
                       card_id=card_id, actor="orchestrator", evidence=receipt, result=receipt["status"], why="mv")


class TestPerformanceSummaryRoute(unittest.TestCase):
    """Seeded in the previous full UTC hour: two observed acme/api runs (1 call of 100 tokens; 9 calls of 900),
    a retried attempt that predates observation, one acme/web run, and one receipt with overlapping Formal hooks."""

    def setUp(self) -> None:
        memo.clear()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home())
        self.now = time.time()
        base = (self.now // 3600) * 3600 - 3600  # the previous full hour: always in the past, one bucket
        self.base = base
        db = self.db = self.home / "kanban.db"
        _write_registry(self.home, {"acme-api": {"repo": "acme/api"}, "acme-web": {"repo": "acme/web"}}, None)
        _seed_card(db, "t1", "ws-api", "acme/api", "factonio:build", [(1, base + 60, base + 600, True),
                                                                       (3, base - 7200, base - 5400, False)])
        _seed_card(db, "t2", "ws-api", "acme/api", "factonio:verify-code", [(2, base + 100, base + 1200, True)])
        _seed_card(db, "w1", "ws-web", "acme/web", "factonio:build", [(4, base + 100, base + 900, True)])
        _observe(db, "t1", 1, "ws-api", [(base + 300, 2.0, 100)], self.now)
        _observe(db, "t2", 2, "ws-api", [(base + 200 + 60 * i, 10.0, 900) for i in range(9)], self.now,
                 provider="openai")
        _observe(db, "w1", 4, "ws-web", [(base + 500, 4.0, 5000)], self.now)
        _log_receipt(_formal_receipt())
        _log_receipt(_formal_receipt(mechanical=99.0, repo="acme/web"), repo_slug="acme-web", workstream="ws-web")
        _log_receipt(_formal_receipt(mechanical=55.0), repo_slug="acme-web")  # logged under a mismatched slug
        clock = SimpleNamespace(time=lambda: self.clock, monotonic=time.monotonic, sleep=time.sleep)
        self.clock = time.time()  # pinned after seeding: paired requests share one clock and bucket set
        stack.enter_context(mock.patch.object(_load_plugin_api(), "time", clock))

    def _get(self, query: str) -> Any:
        return _api().get(URL + query)

    def _perf(self, query: str = "") -> dict[str, Any]:
        res = self._get("?performance=1&range=24h&repo=acme-api" + query)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _bucket(self, series: dict[str, Any], start_s: float) -> dict[str, Any]:
        return next(p for p in series["points"] if p["start_ms"] == int(start_s * 1000))

    def test_performance_summary_seeded_unequal_samples(self):
        data = self._perf()
        self.assertEqual(sorted(data), sorted([*LEGACY_KEYS, "performance"]))
        perf = data["performance"]
        self.assertEqual(sorted(perf), ["phase", "phases", "route", "routes", "series", "snapshot"])
        self.assertEqual(([s["metric"] for s in perf["series"]], [s["unit"] for s in perf["series"]]),
                         (METRIC_IDS, UNITS))
        self.assertEqual((perf["phase"], perf["route"], perf["phases"], perf["routes"]),
                         (None, None, ["build", "verify-code"], ["anthropic", "openai", "unknown"]))
        spans = [(b["start_ms"], b["end_ms"]) for b in data["buckets"]]
        for series in perf["series"]:
            self.assertEqual([(p["start_ms"], p["end_ms"]) for p in series["points"]], spans)
        output = _series(perf, "output_tokens_per_call")
        self.assertEqual({k: self._bucket(output, self.base)[k] for k in ("count", "median", "p90")},
                         {"count": 2, "median": 500.0, "p90": 900.0})
        self.assertEqual(output["state"], "partial")  # the retried attempt predates observation
        self.assertEqual(self._bucket(output, self.base - 7200)["state"], "partial")
        self.assertEqual(self._bucket(output, self.base - 7200)["count"], 0)
        runs = _series(perf, "run_seconds")
        self.assertEqual((runs["state"], runs["count"], runs["median"]), ("ok", 3, 1100.0))
        self.assertEqual(self._bucket(runs, self.base - 7200)["count"], 1)
        self.assertEqual((_series(perf, "calls_per_run")["median"], _series(perf, "call_seconds")["p90"]), (5.0, 10.0))
        step = _series(perf, "step_seconds")
        self.assertEqual(self._bucket(step, self.base)["median"], round((540 + 1100 / 9) / 2, 3))
        mech, formal = _series(perf, "mechanical_seconds"), _series(perf, "formal_seconds")
        self.assertEqual((mech["count"], mech["median"], formal["count"], formal["median"]), (1, 20.0, 1, 28.0))
        legacy = self._get("?range=24h&repo=acme-api").json()
        self.assertEqual({k: v for k, v in data.items() if k not in ("performance", "generated_ms")},
                         {k: v for k, v in legacy.items() if k != "generated_ms"})
        text = json.dumps(perf)
        for word in ('"t1', '"t2', "sess-", '"f1', "hook", "card", "req", BARRIER, str(self.home)):
            self.assertFalse(word in text, word)

    def test_performance_summary_future_facts_in_the_current_hour_count_nowhere(self):
        hour = (self.now // 3600) * 3600
        self.clock = hour + 1800  # pinned mid-hour so the future facts below fall inside the current bucket
        before = self._perf()
        future = int(hour + 2400)
        _seed_card(self.db, "f1", "ws-api", "acme/api", "factonio:verify-code", [(9, self.base + 100, future, False)])
        _seed_card(self.db, "f2", "ws-api", "acme/api", "factonio:design", [(10, self.base + 200, future, False)])
        with _kanban_conn(self.db) as conn:
            conn.execute("UPDATE tasks SET completed_at = ? WHERE id IN ('f1', 'f2')", (future,))
        memo.clear()
        after = self._perf()
        self.assertEqual(after["buckets"][-1]["start_ms"], int(hour * 1000))
        self.assertEqual(sum(b["code_check"]["total"] for b in after["buckets"]),
                         sum(b["code_check"]["total"] for b in before["buckets"]))
        for key in ("buckets", "tiles", "phase_durations"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["performance"]["series"], before["performance"]["series"])
        self.clock = future + 1  # the same cards count once their dates are no longer future
        memo.clear()
        later = self._perf()
        self.assertEqual(sum(b["code_check"]["total"] for b in later["buckets"]),
                         sum(b["code_check"]["total"] for b in before["buckets"]) + 1)
        self.assertNotEqual(later["phase_durations"], before["phase_durations"])
        self.assertEqual(_series(later["performance"], "run_seconds")["count"],
                         _series(before["performance"], "run_seconds")["count"] + 2)

    def test_performance_summary_legacy_shape_default_and_capability(self):
        for query in ("", "?range=7d", "?range=all", "?range=24h", "?repo=acme-api"):
            with self.subTest(query=query):
                res = self._get(query)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(sorted(res.json()), LEGACY_KEYS)
        self.assertEqual((self._get("").json()["range"], len(self._get("").json()["buckets"])), ("30d", 30))
        status = _api().get("/api/plugins/factonio/status").json()
        self.assertIn("v2_insights_performance", status["capabilities"])
        for key, count in (("7d", 7), ("30d", 30)):
            data = self._get(f"?performance=1&range={key}").json()
            self.assertEqual(len(data["buckets"]), count)
            self.assertEqual(len(_series(data["performance"], "run_seconds")["points"]), count)
        whole = self._get("?performance=1&range=all").json()
        self.assertIsNone(_series(whole["performance"], "run_seconds")["previous_median"])
        self.assertLessEqual(whole["buckets"][0]["start_ms"], int((self.base - 7200) * 1000))

    def test_performance_summary_phase_and_route_narrow_only_workers(self):
        full = self._perf()["performance"]
        for query, runs in (("&phase=build", 2), ("&route=openai", 1), ("&phase=verify-code&route=openai", 1),
                            ("&phase=build&route=openai", 0), ("&route=unknown", 1)):
            with self.subTest(query=query):
                perf = self._perf(query)["performance"]
                self.assertEqual(_series(perf, "run_seconds")["count"], runs)
                self.assertEqual((perf["phases"], perf["routes"]), (full["phases"], full["routes"]))
                self.assertEqual(_series(perf, "mechanical_seconds"), _series(full, "mechanical_seconds"))
                self.assertNotEqual(perf["snapshot"], full["snapshot"])
        build = self._perf("&phase=build")["performance"]
        self.assertEqual((build["phase"], _series(build, "output_tokens_per_call")["median"]), ("build", 100.0))

    def test_performance_summary_repository_scope_is_applied_before_aggregation(self):
        web = self._get("?performance=1&range=24h&repo=acme-web").json()["performance"]
        self.assertEqual((_series(web, "output_tokens_per_call")["median"], web["routes"]), (5000.0, ["anthropic"]))
        self.assertEqual(_series(web, "mechanical_seconds")["median"], 99.0)
        both = self._get("?performance=1&range=24h").json()["performance"]
        mech = _series(both, "mechanical_seconds")  # the mismatched-slug receipt is a gap in every scope
        self.assertEqual((_series(both, "run_seconds")["count"], mech["count"], mech["state"]), (4, 2, "partial"))

    def test_performance_summary_invalid_requests_are_422(self):
        for query in ("?performance=1&repo=unknown", "?performance=1&phase=design", "?performance=1&route=x",
                      "?performance=1&phase=", "?performance=2", "?performance=1&performance=1", "?phase=build",
                      "?range=24h&day=2999-01-01", "?range=7d&day=2026-01-01", "?performance=1&cursor=x",
                      "?performance=1&range=24h&day=2026-13-01"):
            with self.subTest(query=query):
                res = self._get(query)
                self.assertEqual(res.status_code, 422, res.text)
                self.assertEqual(res.json()["detail"]["code"], "invalid_request")
                self.assertNotIn("2999", res.text)
        self.assertEqual(self._get("?performance=1&range=24h&repo=acme-api&profile=other").status_code, 200)

    def test_performance_summary_day_zoom_selects_exactly_one_past_date(self):
        day = time.strftime("%Y-%m-%d", time.gmtime(self.base))
        data = self._get(f"?performance=1&range=24h&day={day}&repo=acme-api").json()
        start = int(self.base // 86400 * 86400 * 1000)
        self.assertEqual((data["buckets"][0]["start_ms"], data["buckets"][-1]["end_ms"]), (start, start + DAY_MS))
        self.assertEqual(self._get(f"?range=24h&day={day}").status_code, 200)

    def test_performance_summary_unavailable_observations_leave_independent_series_usable(self):
        path = store.observations_db_path()
        path.write_bytes(b"damaged" * 1000)
        perf = self._perf()["performance"]
        for metric in ("step_seconds", "output_tokens_per_call", "call_seconds", "calls_per_run"):
            self.assertEqual((_series(perf, metric)["state"], _series(perf, metric)["count"]), ("unavailable", 0))
        self.assertEqual((_series(perf, "run_seconds")["state"], _series(perf, "run_seconds")["count"]), ("ok", 3))
        self.assertEqual(_series(perf, "formal_seconds")["median"], 28.0)
        self.assertEqual(perf["routes"], ["unknown"])

    def test_performance_summary_fresh_observations_change_the_snapshot_without_a_board_write(self):
        def digest(perf: dict[str, Any]) -> str:  # the token is `<version>.<time cut>.<digest>`
            return perf["snapshot"].rsplit(".", 1)[1]

        first = self._perf()["performance"]
        self.assertEqual(digest(self._perf()["performance"]), digest(first))
        _observe(self.db, "t1", 1, "ws-api", [(self.base + 400, 4.0, 300)], self.now)  # late arrival
        later = self._perf()["performance"]
        self.assertNotEqual(digest(later), digest(first))
        self.assertEqual(self._bucket(_series(later, "calls_per_run"), self.base)["median"], 5.5)
        web = digest(self._get("?performance=1&range=24h&repo=acme-web").json()["performance"])
        _observe(self.db, "w1", 4, "ws-web", [(self.base + 600, 1.0, 10)], self.now)  # another repository
        self.assertEqual(digest(self._perf()["performance"]), digest(later))
        self.assertNotEqual(digest(self._get("?performance=1&range=24h&repo=acme-web").json()["performance"]), web)

    def test_performance_summary_reads_are_read_only_and_never_reach_the_sidebar(self):
        files = sorted(p for p in self.home.rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm")))
        before = [(p, p.read_bytes()) for p in files]
        self._perf()
        self._get("?performance=1&range=all")
        self.assertEqual([(p, p.read_bytes()) for p in files], before)
        self.assertEqual(sorted(p for p in self.home.rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm"))),
                         files)
        with mock.patch.object(insights, "read_run_summaries", side_effect=AssertionError("observations read")), \
                mock.patch.object(insights, "load_paired", side_effect=AssertionError("performance read")):
            for route in ("/status", "/v2/workstreams", "/v2/inbox", "/v2/events", "/v2/repos", "/v2/insights",
                          "/v2/insights?range=24h"):
                with self.subTest(route=route):
                    self.assertEqual(_api().get("/api/plugins/factonio" + route).status_code, 200)

    def test_performance_summary_malformed_observation_rows_never_become_numbers(self):
        with sqlite3.connect(store.observations_db_path()) as conn:
            conn.execute("DROP TRIGGER IF EXISTS x")
            conn.execute("UPDATE runs SET output_sum = 0 WHERE route = 'openai'")
        conn.close()
        perf = self._perf()["performance"]
        output = _series(perf, "output_tokens_per_call")
        self.assertEqual((output["count"], output["median"], output["state"]), (1, 100.0, "partial"))
        self.assertNotIn("openai", perf["routes"])


    def test_performance_summary_scope_needs_explicit_repository_evidence(self):
        base = self.base
        _seed_card(self.db, "prefix", "acme-api-prefix-only", "acme/api", "factonio:build", [(30, base + 100, base + 200, False)])
        _seed_card(self.db, "clash", "ws-clash", "acme/api", "factonio:build", [(31, base + 100, base + 300, False)])
        _seed_card(self.db, "spec", "ws-spec", "acme/api", "factonio:verify-specialist", [(32, base + 100, base + 400, False)])
        with _kanban_conn(self.db) as conn:
            conn.execute("UPDATE tasks SET body = '' WHERE id = 'prefix'")  # only the Workstream name names the repo
            conn.execute("UPDATE tasks SET body = body || '- Repository: `acme/web`\n' WHERE id = 'clash'")
        perf = self._perf()["performance"]
        runs = _series(perf, "run_seconds")
        self.assertEqual((runs["count"], perf["phases"]), (4, ["build", "verify-code", "verify-specialist"]))
        self.assertEqual(self._perf("&phase=verify-specialist")["performance"]["phases"], perf["phases"])
        web = self._get("?performance=1&range=24h&repo=acme-web").json()["performance"]
        self.assertEqual(_series(web, "run_seconds")["count"], 1)

    def _summary_counts(self, sql: str, *params: Any) -> tuple[Any, ...]:
        """acme-api ``(output count, median, run count, routes)`` after ``sql`` on run 1's stored summary, restored."""
        path = store.observations_db_path()
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            saved = dict(conn.execute("SELECT * FROM runs WHERE run_id = 1").fetchone())
            conn.execute(sql + " WHERE run_id = 1", params)
        conn.close()
        try:
            perf = self._perf()["performance"]
        finally:
            with sqlite3.connect(path) as conn:
                conn.execute(f"UPDATE runs SET {', '.join(f'{k} = ?' for k in saved)} WHERE run_key = ?",
                             [*saved.values(), saved["run_key"]])
            conn.close()
        output, runs = _series(perf, "output_tokens_per_call"), _series(perf, "run_seconds")
        return output["count"], output["median"], runs["count"], perf["routes"]

    def test_performance_summary_stored_summary_contradicting_its_run_is_a_gap(self):
        kept, gap = (2, 500.0, 3, ["anthropic", "openai", "unknown"]), (1, 900.0, 3, ["openai", "unknown"])
        self.assertEqual(self._summary_counts("UPDATE runs SET calls = calls"), kept)
        for column, value in (("board", "other"), ("task_id", "w1"), ("run_id", 4), ("workstream", "ws-web"),
                              ("phase", "verify-code")):
            with self.subTest(column=column):  # each identity field alone; the run's wall time still counts
                self.assertEqual(self._summary_counts(f"UPDATE runs SET {column} = ?", value), gap)
        self.assertEqual(self._summary_counts("UPDATE runs SET task_id = 'w1', workstream = 'ws-web'"), gap)
        start, end = self.base + 60, self.base + 600  # run 1 on the board; board seconds are truncated
        for when, expected in ((start, kept), (end + 0.999, kept), (start - 0.001, gap), (end + 1, gap),
                               (self.base + 1800, gap)):
            with self.subTest(call_ended=when - self.base):
                self.assertEqual(self._summary_counts(
                    "UPDATE runs SET first_call_ended = ?, last_call_ended = ?", when, when), expected)

    def test_performance_summary_receipt_contradicting_board_identity_is_a_gap(self):
        def mechanical(repo: str = "acme-api") -> tuple[Any, ...]:
            self.clock = time.time()  # the receipt just logged is inside the time cut
            mech = _series(self._get(f"?performance=1&range=24h&repo={repo}").json()["performance"], "mechanical_seconds")
            return mech["state"], mech["count"]

        for count, (workstream, card) in enumerate((("ws-api", "t1"), ("ws-api", "not-on-board"), ("ws-unproven", "")),
                                                   start=2):
            with self.subTest(workstream=workstream, card=card):  # agreeing, unlinked or unproven identity
                _log_receipt(_formal_receipt(mechanical=40.0), workstream=workstream, card_id=card)
                self.assertEqual(mechanical(), ("ok", count))
        _log_receipt(_formal_receipt(mechanical=40.0), card_id="w1")  # a ws-web Card under ws-api
        self.assertEqual(mechanical(), ("partial", 4))
        _log_receipt(_formal_receipt(mechanical=40.0, repo="acme/web"), repo_slug="acme-web")  # ws-api is acme-api's
        self.assertEqual(mechanical("acme-web"), ("partial", 1))

    def _verify_counts(self) -> dict[str, tuple[Any, ...]]:
        self.clock = time.time()  # the receipts just logged are inside the time cut
        out = {}
        for query in ("&range=24h", "&range=7d", "&range=all", "&range=24h&repo=acme-api", "&range=24h&repo=acme-web"):
            res = self._get("?performance=1" + query)
            self.assertEqual(res.status_code, 200, res.text)
            for metric in ("mechanical_seconds", "formal_seconds"):
                series = _series(res.json()["performance"], metric)
                out[f"{query} {metric}"] = (series["count"], series["median"], series["p90"])
        return out

    def test_performance_summary_receipt_without_registered_repository_is_a_gap_in_every_view(self):
        baseline = self._verify_counts()
        malformed = (None, 42, 4.5, True, {}, [], "", " ", "not-a-repository", "acme/../api", "acme/api\x00",
                     "acme/gone")  # the last is well-formed but unregistered
        for slug in ("unregistered", "acme-api"):
            for repo in malformed:
                with self.subTest(slug=slug, repo=repo):  # unknown or registered slug, unproven Workstream, no Card
                    receipt = _formal_receipt(mechanical=999.0)
                    receipt["repo"] = repo
                    _log_receipt(receipt, repo_slug=slug, workstream="unproven-ws")
                    self.assertEqual(self._verify_counts(), baseline)

    def test_performance_summary_receipt_of_a_since_unregistered_repository_becomes_a_gap(self):
        registry = {"acme-api": {"repo": "acme/api"}, "acme-web": {"repo": "acme/web"}}
        _write_registry(self.home, {**registry, "acme-old": {"repo": "acme/old"}}, None)
        _log_receipt(_formal_receipt(mechanical=999.0, repo="Acme/Old"), repo_slug="acme-old", workstream="ws-old")
        both = self._verify_counts()["&range=24h mechanical_seconds"]
        self.assertEqual(both[0], 3)  # registered and unlinked (no Card, unproven Workstream): a measurement
        _write_registry(self.home, registry, None)
        self.assertEqual(self._verify_counts()["&range=24h mechanical_seconds"][0], 2)

    def _race(self) -> None:
        with _kanban_conn(self.db) as conn:
            conn.execute("UPDATE task_runs SET started_at = started_at - 100 WHERE id = 1")
            conn.execute("INSERT INTO task_events (task_id, run_id, kind, created_at) VALUES ('t1', 1, 'completed', ?)",
                         (int(self.now),))

    def test_performance_summary_a_concurrent_commit_never_mixes_revisions(self):
        before = self._perf()
        for name in ("_read_trail", "read_run_summaries"):  # inside the paired board/Trail read; the observation read
            with self.subTest(between=name):
                memo.clear()
                real, raced = getattr(insights, name), []

                def racing(*args: Any, real: Any = real, raced: list[int] = raced) -> Any:
                    if not raced:
                        raced.append(1)
                        self._race()
                    return real(*args)

                with mock.patch.object(insights, name, side_effect=racing):
                    torn = self._perf()
                self.assertEqual(raced, [1])
                self.assertEqual(torn, self._perf())
                self.assertNotEqual(torn["phase_durations"], before["phase_durations"])
                before = torn

    def test_performance_summary_selection_errors_are_rechecked_against_a_concurrent_commit(self):
        def design_run() -> None:
            _seed_card(self.db, "d1", "ws-api", "acme/api", "factonio:design", [(40, self.base + 100, self.base + 300,
                                                                                 False)])
            with _kanban_conn(self.db) as conn:  # a real run commit emits its event
                conn.execute("INSERT INTO task_events (task_id, run_id, kind, created_at) VALUES ('d1', 40, "
                             "'completed', ?)", (int(self.base + 300),))

        def new_repo() -> None:
            _write_registry(self.home, {"acme-api": {"repo": "acme/api"}, "acme-web": {"repo": "acme/web"},
                                        "acme-new": {"repo": "acme/new"}}, None)

        cases = (("read_run_summaries", design_run, "?performance=1&range=24h&repo=acme-api&phase=design"),
                 ("load_paired", new_repo, "?performance=1&range=24h&repo=acme-new"))
        for name, commit, query in cases:
            with self.subTest(during=name):
                memo.clear()
                self.assertEqual(self._get(query).status_code, 422)  # still invalid on a consistent read
                real, raced = getattr(insights, name), []

                def racing(*args: Any, real: Any = real, raced: list[int] = raced, commit: Any = commit) -> Any:
                    out = real(*args)  # the commit lands after this read, before the selection is checked
                    if not raced:
                        raced.append(1)
                        commit()
                    return out

                with mock.patch.object(insights, name, side_effect=racing):
                    res = self._get(query)
                self.assertEqual((raced, res.status_code), ([1], 200), res.text)
                self.assertEqual(res.json(), self._get(query).json())
        perf = self._perf("&phase=design")["performance"]
        self.assertEqual((perf["phase"], _series(perf, "run_seconds")["count"]), ("design", 1))

    def test_performance_summary_a_store_that_keeps_moving_is_unavailable_not_mixed(self):
        real = insights._read_trail

        def churn(*args: Any) -> Any:
            self._race()
            return real(*args)

        with mock.patch.object(insights, "_read_trail", side_effect=churn) as spy:
            res = self._get("?performance=1&range=24h&repo=acme-api")
        self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
        self.assertEqual(spy.call_count, insights.PAIRED_READ_ATTEMPTS)

    def test_performance_summary_extreme_stored_epoch_is_excluded(self):
        with _kanban_conn(self.db) as conn:
            conn.execute("UPDATE task_runs SET ended_at = 1e308 WHERE id = 1")
        res = self._get("?performance=1&range=24h&repo=acme-api")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(_series(res.json()["performance"], "run_seconds")["count"], 2)

    def _store_raw_receipt(self, evidence: str) -> None:
        """A stored copy of an existing acme-api decision with raw ``evidence`` (non-finite JSON numbers included)."""
        from factonio import trail

        with sqlite3.connect(trail.trail_db_path()) as conn:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT * FROM decisions WHERE repo_slug = 'acme-api' LIMIT 1").fetchone())
            row.update(id=f"raw-{len(evidence)}-{hash(evidence)}", evidence_json=evidence)
            conn.execute(f"INSERT INTO decisions ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                         list(row.values()))
        conn.close()

    def test_performance_summary_overflowing_stored_receipt_gaps_only_itself(self):
        self.clock = time.time() + 300  # one cutoff after every receipt below: both reads share one bucket set
        scopes = ("acme-api", "acme-web")
        before = {r: self._get(f"?performance=1&range=24h&repo={r}").json()["performance"] for r in scopes}
        _log_receipt(_formal_receipt(formal=((1e308, True), (1e308, True)), total=1e308))  # finite, sum overflows
        for raw in ("NaN", "Infinity", "1e400"):  # non-finite numbers JSON text can store
            receipt = json.dumps(_formal_receipt()).replace('"duration_s": 20.0', f'"duration_s": {raw}', 1)
            self._store_raw_receipt(receipt.replace('"duration_s": 28.0', f'"duration_s": {raw}', 1))
        for query in ("?performance=1", "?performance=1&repo=acme-web", "?performance=1&repo=acme-api",
                      "?performance=1&range=all&repo=acme-api", "?repo=acme-api"):
            with self.subTest(query=query):
                res = self._get(query)
                self.assertEqual(res.status_code, 200, res.text)
        web = self._get("?performance=1&range=24h&repo=acme-web").json()["performance"]
        self.assertEqual(web["series"], before["acme-web"]["series"])  # another repository's evidence is inert
        perf = self._perf()["performance"]
        mech, formal = _series(perf, "mechanical_seconds"), _series(perf, "formal_seconds")
        self.assertEqual((mech["state"], mech["count"], mech["median"]), ("ok", 2, 20.0))  # wall time kept
        self.assertEqual((formal["state"], formal["count"], formal["median"]), ("partial", 1, 28.0))
        self.assertEqual(_series(perf, "run_seconds"), _series(before["acme-api"], "run_seconds"))
        with mock.patch.object(pf, "receipt_row", wraps=pf.receipt_row) as parse:
            self._get("?performance=1&range=24h&repo=acme-web")
        self.assertEqual({c.args[0]["repo_slug"] for c in parse.call_args_list}, {"acme-web"})  # scoped before parsing

    def test_performance_summary_reads_receipts_from_a_pre_v4_trail_store(self):
        from factonio import trail

        with sqlite3.connect(trail.trail_db_path()) as conn:
            conn.execute("ALTER TABLE decisions RENAME COLUMN workstream TO tenant")
        conn.close()
        memo.clear()
        mech = _series(self._perf()["performance"], "mechanical_seconds")
        self.assertEqual((mech["state"], mech["count"], mech["median"]), ("ok", 1, 20.0))

    def test_performance_summary_receipt_naming_an_unassigned_card_is_a_gap(self):
        with _kanban_conn(self.db) as conn:
            conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, created_at) VALUES "
                         "('u1', '[x] u1', 'factonio', 'done', NULL, ?)", (int(self.base),))
        _log_receipt(_formal_receipt(), card_id="u1")  # a known Card outside ws-api: a Workstream mismatch
        _log_receipt(_formal_receipt(), card_id="absent")  # an unlinked receipt still counts
        self.clock = time.time()
        mech = _series(self._perf()["performance"], "mechanical_seconds")
        self.assertEqual((mech["state"], mech["count"], mech["median"]), ("partial", 2, 20.0))

    def test_performance_summary_stored_unexecuted_timings_are_gaps(self):
        for label in _UNEXECUTED:
            _log_receipt(_unexecuted(label))
        self.clock = time.time()
        perf = self._perf()["performance"]
        mech, form = _series(perf, "mechanical_seconds"), _series(perf, "formal_seconds")
        self.assertEqual((mech["state"], mech["count"], mech["median"], mech["p90"]), ("partial", 5, 20.0, 20.0))
        self.assertEqual((form["state"], form["count"], form["median"], form["p90"]), ("partial", 2, 28.0, 28.0))


if __name__ == "__main__":
    unittest.main()
