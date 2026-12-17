"""`GET /v2/insights`: pure bucketing and tile folding (`projections/insights.py`), the use-case property that every
tile is folded from the one bucket series, repository filtering, the strict error envelope and the read-only,
barrier-free route."""

from __future__ import annotations

import atexit
import json
import random
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests.test_watchdog_metrics_api import (
    _api,
    _kanban_conn,
    _seed_kanban_db,
    _seed_tri_state_db,
    _seed_unit_cards,
    _unit_body,
    _write_registry,
)

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.projections import insights, memo  # noqa: E402
from factonio.projections.insights import DAY_MS, Fact  # noqa: E402

try:  # the `property-tests` toolchain (`uv run --with hypothesis==6.131.9`); the seeded stdlib driver always runs
    from hypothesis import configuration, given, settings
    from hypothesis import strategies as st
except ImportError:  # pragma: no cover - depends on the interpreter
    given = None
else:  # never write `.hypothesis/` into the working tree
    _HYPOTHESIS_HOME = tempfile.mkdtemp(prefix="factonio-hypothesis-")
    atexit.register(shutil.rmtree, _HYPOTHESIS_HOME, True)
    configuration.set_hypothesis_home_dir(_HYPOTHESIS_HOME)

URL = "/api/plugins/factonio/v2/insights"
TILE_KEYS = ["code_check_pass_rate", "behavior_check_pass_rate", "escape_rate", "avg_retries", "workstreams_count"]
BARRIER = "hold" + "out"
DAY_END = 20_797 * DAY_MS  # 2026-12-10 00:00 UTC
NOW_MS = DAY_END - 11 * 3_600_000  # 2026-12-09 13:00 UTC


def _pinned_clock() -> Any:
    """Pin ``time.time`` to `NOW_MS` (midday UTC) so seeds an hour back share today's bucket at any wall-clock time."""
    return mock.patch("time.time", return_value=NOW_MS / 1000)


def _fact(kind: str, days_ago: float, ws: Optional[str] = "ws-a", value: float = 1.0) -> Fact:
    return Fact(kind, int(NOW_MS - days_ago * DAY_MS), ws, value)


def _tile(payload: dict[str, Any], key: str) -> dict[str, Any]:
    return next(t for t in payload["tiles"] if t["key"] == key)


# --- pure core ------------------------------------------------------------------------------------------------


class TestBucketEdges(unittest.TestCase):
    def test_daily_windows_end_at_the_current_utc_day_end(self):
        for key, count in (("7d", 7), ("30d", 30)):
            edges = insights.bucket_edges(key, NOW_MS, None)
            self.assertEqual(len(edges), count)
            self.assertEqual(edges[-1][1], DAY_END)
            self.assertEqual(edges[0][0], DAY_END - count * DAY_MS)
            self.assertTrue(all(e - s == DAY_MS for s, e in edges))
            self.assertTrue(all(a[1] == b[0] for a, b in zip(edges, edges[1:], strict=False)))
        midnight = DAY_END - DAY_MS
        self.assertEqual(insights.bucket_edges("7d", midnight, None)[-1][1], DAY_END)
        self.assertEqual(insights.bucket_edges("7d", DAY_END - 1, None)[-1][1], DAY_END)

    def test_all_spans_the_first_card_in_at_most_60_whole_day_buckets(self):
        self.assertEqual(insights.bucket_edges("all", NOW_MS, None), [(DAY_END - DAY_MS, DAY_END)])
        for days_back, width_days in ((0, 1), (59, 1), (60, 2), (119, 2), (120, 3), (1000, 17)):
            first = NOW_MS - days_back * DAY_MS
            edges = insights.bucket_edges("all", NOW_MS, first)
            with self.subTest(days_back=days_back):
                self.assertLessEqual(len(edges), 60)
                self.assertTrue(all(e - s == width_days * DAY_MS for s, e in edges))
                self.assertLessEqual(edges[0][0], first)
                self.assertGreater(edges[0][0] + width_days * DAY_MS, first - DAY_MS)
                self.assertEqual(edges[-1][1], DAY_END)
        self.assertEqual(insights.bucket_edges("all", NOW_MS, NOW_MS + 5 * DAY_MS), [(DAY_END - DAY_MS, DAY_END)])
        with self.assertRaises(ValueError):
            insights.bucket_edges("90d", NOW_MS, None)


class TestCardFacts(unittest.TestCase):
    """`card_facts` keeps the `metrics.kpi` rules and dates each fact as the Specification decides."""

    @staticmethod
    def _task(tid: str, title: str, skill: str, *, ws: Optional[str] = "ws-a", status: str = "done",
              created: Any = 1000.0, completed: Any = 2000.0, body: str = "") -> dict[str, Any]:
        return {"id": tid, "title": title, "status": status, "workstream": ws, "skills": json.dumps([skill]),
                "created_at": created, "completed_at": completed, "body": body, "result": None}

    def test_verdicts_are_dated_by_the_verify_card_completion(self):
        tasks = [self._task("c1", "[verify:code] x", "factonio:verify-code", created=10.0, completed=900.0),
                 self._task("b1", "[verify:behavior] x", "factonio:verify-behavior", completed=None, status="running"),
                 self._task("c2", "[verify:code] y", "factonio:verify-code", created=20.0, completed=950.0)]
        runs = {"c1": [{"metadata": json.dumps({"verdict": "pass"}), "outcome": "completed"}],
                "c2": [{"metadata": json.dumps({"verdict": "reject"}), "outcome": "completed"}]}
        verdicts = sorted(f for f in insights.card_facts(tasks, runs) if f.kind in ("code", "behavior"))
        self.assertEqual(verdicts, [Fact("code", 900_000, "ws-a", 1.0), Fact("code", 950_000, "ws-a", 0.0)])

    def test_units_escapes_starts_and_durations(self):
        stamped = _unit_body("u1")
        tasks = [
            self._task("old", "[define] x", "factonio:define", status="archived", created=5.0, completed=6.0),
            self._task("b1", "[build] a", "factonio:build", created=10.0, body=stamped),
            self._task("b2", "[build] a again", "factonio:build", created=40.0, body=stamped),
            self._task("b3", "[build] solo", "factonio:build", created=50.0, ws="ws-b"),
            self._task("never", "[build] never ran", "factonio:build", created=60.0, ws="ws-b", completed=None,
                       status="todo"),
            self._task("e1", "[escape] [define] missed", "factonio:define", created=70.0, completed=None,
                       status="triage"),
            self._task("only-archived", "[define] gone", "factonio:define", ws="ws-c", status="archived"),
        ]
        run = {"started_at": 100.0, "ended_at": 130.0, "outcome": "completed", "metadata": "{}"}
        runs = {"b1": [run], "b2": [run, run], "b3": [run, run, run]}
        facts = insights.card_facts(tasks, runs)
        by_kind: dict[str, list[Fact]] = {}
        for f in facts:
            by_kind.setdefault(f.kind, []).append(f)
        self.assertEqual(sorted(by_kind["unit"]), [Fact("unit", 10_000, "ws-a", 3.0), Fact("unit", 50_000, "ws-b", 3.0)])
        self.assertEqual(by_kind["escape"], [Fact("escape", 70_000, "ws-a", 1.0)])
        # Earliest *live* card: ws-a's archived Define card does not start it; ws-c has no live card.
        self.assertEqual(sorted(by_kind["started"]), [Fact("started", 10_000, "ws-a", 1.0),
                                                      Fact("started", 50_000, "ws-b", 1.0)])
        self.assertEqual(min(f.ts_ms for f in by_kind["first"]), 5_000)
        self.assertEqual(sorted(f.value for f in by_kind["phase:build"]), [30.0, 60.0, 90.0])
        self.assertNotIn("phase:define", by_kind)  # only done cards have a duration (the archived one does not)

    def test_not_done_verify_cards_keep_their_verdict(self):
        """``blocked`` + inconclusive and ``ready`` + changes requested count like `metrics.kpi`, dated by the
        last run's end, else the card's creation."""
        tasks = [self._task("blk", "[verify:diff] x", "factonio:verify-diff", status="blocked", created=10.0,
                            completed=None),
                 self._task("rdy", "[verify:code] y", "factonio:verify-code", status="ready", created=20.0,
                            completed=None),
                 self._task("bare", "[verify:behavior] z", "factonio:verify-behavior", status="ready", created=30.0,
                            completed=None)]
        runs = {"blk": [{"outcome": "inconclusive", "metadata": "{}", "ended_at": 70.0}],
                "rdy": [{"outcome": "changes_requested", "metadata": "{}", "ended_at": None}],
                "bare": [{"outcome": "changes_requested", "metadata": "{}", "ended_at": 80.0}]}
        verdicts = sorted(f for f in insights.card_facts(tasks, runs) if f.kind in ("code", "behavior"))
        self.assertEqual(verdicts, [Fact("behavior", 80_000, "ws-a", 0.0), Fact("code", 20_000, "ws-a", 0.0),
                                    Fact("code", 70_000, "ws-a", 0.0)])

    def test_a_cancelled_card_that_never_ran_does_not_date_its_unit(self):
        stamped = _unit_body("u1")
        tasks = [self._task("gone", "[build] a", "factonio:build", status="cancelled", created=10.0, body=stamped),
                 self._task("ran", "[build] a again", "factonio:build", created=500.0, body=stamped),
                 self._task("ran-c", "[build] cancelled after a run", "factonio:build", status="cancelled",
                            created=300.0, ws="ws-b", body=stamped),
                 self._task("ran-b", "[build] b", "factonio:build", created=400.0, ws="ws-b", body=stamped)]
        run = {"started_at": 600.0, "ended_at": 630.0, "outcome": "completed", "metadata": "{}"}
        units = sorted(f for f in insights.card_facts(tasks, {"ran": [run], "ran-c": [run], "ran-b": [run]})
                       if f.kind == "unit")
        self.assertEqual(units, [Fact("unit", 300_000, "ws-b", 2.0), Fact("unit", 500_000, "ws-a", 1.0)])

    def test_bad_timestamps_never_date_a_fact(self):
        for bad in (None, True, "5", float("nan"), float("inf")):
            task = self._task("c", "[verify:code] x", "factonio:verify-code", created=bad, completed=bad)
            with self.subTest(bad=bad):
                self.assertEqual(insights.card_facts([task], {}), [])


class TestFoldTiles(unittest.TestCase):
    def test_tiles_are_sums_of_bucket_terms_with_previous_and_delta(self):
        facts = [_fact("code", 0.1), _fact("code", 1.2, value=0.0), _fact("behavior", 2.5),
                 _fact("escape", 2.5), _fact("unit", 3.5, value=3.0), _fact("unit", 3.5, value=1.0),
                 _fact("started", 4.5), _fact("started", 4.5, ws="ws-b"),
                 _fact("code", 8.5), _fact("unit", 9.5, value=1.0), _fact("started", 9.5, ws="ws-z")]
        payload = insights.project(facts, range_key="7d", repo=None, now_ms=NOW_MS)
        self.assertEqual([t["key"] for t in payload["tiles"]], TILE_KEYS)
        code = _tile(payload, "code_check_pass_rate")
        self.assertEqual((code["numerator"], code["denominator"], code["value"]), (1, 2, 0.5))
        self.assertEqual((code["previous"], code["delta"]), (1.0, -0.5))
        self.assertEqual(_tile(payload, "behavior_check_pass_rate")["value"], 1.0)
        self.assertEqual(_tile(payload, "behavior_check_pass_rate")["previous"], None)
        self.assertEqual(_tile(payload, "behavior_check_pass_rate")["delta"], None)
        escape = _tile(payload, "escape_rate")  # verified = max(window code passes, window behavior passes)
        self.assertEqual((escape["numerator"], escape["denominator"], escape["value"]), (1, 1, 1.0))
        retries = _tile(payload, "avg_retries")
        self.assertEqual((retries["numerator"], retries["denominator"], retries["value"]), (2, 2, 1.0))
        self.assertEqual((retries["previous"], retries["delta"]), (0.0, 1.0))
        workstreams = _tile(payload, "workstreams_count")
        self.assertEqual((workstreams["value"], workstreams["previous"], workstreams["delta"]), (2.0, 1.0, 1.0))
        self.assertEqual(len(payload["buckets"]), 7)
        self.assertEqual(payload["generated_ms"], NOW_MS)

    def test_escape_verified_is_additive_across_midnight_and_bucket_width(self):
        """A Code Check pass before midnight and a Behavior Check pass + escape after it: the buckets' ``verified``
        sum to the tile denominator (``kpi``'s ``max`` of the window totals), whatever the ``all`` bucket width."""
        midnight = DAY_END - DAY_MS
        facts = [Fact("first", midnight - 60_000, "ws-a", 0.0), Fact("code", midnight - 60_000, "ws-a", 1.0),
                 Fact("behavior", midnight + 60_000, "ws-a", 1.0), Fact("escape", midnight + 120_000, "ws-a", 1.0)]
        daily = insights.project(facts, range_key="7d", repo=None, now_ms=NOW_MS)
        self.assertEqual([b["escapes"]["verified"] for b in daily["buckets"][-2:]], [1, 0])  # Code Check dominates
        narrow = insights.project(facts, range_key="all", repo=None, now_ms=NOW_MS)
        wide = insights.project([*facts, Fact("first", NOW_MS - 400 * DAY_MS, "ws-old", 0.0)], range_key="all",
                                repo=None, now_ms=NOW_MS)
        self.assertEqual({b["end_ms"] - b["start_ms"] for b in narrow["buckets"]}, {DAY_MS})
        self.assertGreater(wide["buckets"][0]["end_ms"] - wide["buckets"][0]["start_ms"], DAY_MS)
        for payload in (daily, narrow, wide):
            escape = _tile(payload, "escape_rate")
            self.assertEqual(sum(b["escapes"]["verified"] for b in payload["buckets"]), 1)
            self.assertEqual((escape["numerator"], escape["denominator"], escape["value"]), (1, 1, 1.0))

    def test_escape_verified_follows_the_window_dominant_stream(self):
        facts = [_fact("code", 0.5), _fact("behavior", 1.5), _fact("behavior", 2.5), _fact("escape", 2.5)]
        payload = insights.project(facts, range_key="7d", repo=None, now_ms=NOW_MS)
        self.assertEqual([b["escapes"]["verified"] for b in payload["buckets"][-4:]], [0, 1, 1, 0])
        escape = _tile(payload, "escape_rate")
        self.assertEqual((escape["numerator"], escape["denominator"], escape["value"]), (1, 2, 0.5))

    def test_empty_series_is_null_rates_zero_count_and_all_has_no_previous(self):
        payload = insights.project([], range_key="all", repo=None, now_ms=NOW_MS)
        self.assertEqual(len(payload["buckets"]), 1)
        for tile in payload["tiles"]:
            self.assertIsNone(tile["previous"])
            self.assertIsNone(tile["delta"])
            self.assertEqual(tile["value"], 0.0 if tile["key"] == "workstreams_count" else None)
        no_retries = insights.project([_fact("unit", 0.5)], range_key="7d", repo=None, now_ms=NOW_MS)
        self.assertEqual(_tile(no_retries, "avg_retries")["value"], 0.0)

    def test_phase_durations_cover_the_window_in_spec_order(self):
        facts = [_fact("phase:build", 1, value=v) for v in (10.0, 20.0, 30.0, 40.0)]
        facts += [_fact("phase:verify-code", 40, value=99.0), _fact("phase:unknown", 1, value=5.0)]
        rows = insights.project(facts, range_key="7d", repo=None, now_ms=NOW_MS)["phase_durations"]
        self.assertEqual([(r["phase"], r["label"]) for r in rows],
                         [("define", "Define"), ("design", "Design"), ("build", "Build"),
                          ("verify-code", "Code Check"), ("verify-behavior", "Behavior Check")])
        build = rows[2]
        self.assertEqual((build["count"], build["median_seconds"], build["p90_seconds"]), (4, 25.0, 40.0))
        self.assertEqual((rows[3]["count"], rows[3]["median_seconds"], rows[3]["p90_seconds"]), (0, None, None))

    def test_repo_filter_keeps_only_workstreams_resolving_to_the_repo(self):
        facts = [_fact("code", 1, ws="ws-a"), _fact("code", 1, ws="ws-b"), _fact("code", 1, ws=None),
                 _fact("code", 1, ws="ws-u")]
        kept = insights.for_repo(facts, {"ws-a": "Acme/API", "ws-b": "acme/web", "ws-u": None}, "acme/api")
        self.assertEqual(kept, [facts[0]])


# --- use-case property: tiles and series agree --------------------------------------------------------------

KINDS = ("code", "behavior", "escape", "unit", "started", "first", "phase:build", "phase:define")


def _random_facts(rng: random.Random) -> list[Fact]:
    out = []
    for _ in range(rng.randint(0, 40)):
        kind = rng.choice(KINDS)
        value = float(rng.randint(0, 1)) if kind in ("code", "behavior") else float(rng.randint(1, 4))
        out.append(Fact(kind, NOW_MS - rng.randint(-DAY_MS, 400 * DAY_MS), rng.choice(["ws-a", "ws-b", None]), value))
    return out


def _check_agreement(case: unittest.TestCase, facts: list[Fact], range_key: str, now_ms: int) -> None:
    payload = insights.project(facts, range_key=range_key, repo=None, now_ms=now_ms)
    buckets = payload["buckets"]
    spans = [(b["start_ms"], b["end_ms"]) for b in buckets]
    case.assertEqual(spans[-1][1], (now_ms // DAY_MS + 1) * DAY_MS)
    case.assertEqual(len({e - s for s, e in spans}), 1)
    case.assertTrue(all(a[1] == b[0] for a, b in zip(spans, spans[1:], strict=False)))
    case.assertEqual(len(spans), {"7d": 7, "30d": 30}.get(range_key, len(spans)))
    case.assertLessEqual(len(spans), 60)
    def total(section: str, field: str) -> int:
        return sum(b[section][field] for b in buckets)

    expected = {
        "code_check_pass_rate": (total("code_check", "pass"), total("code_check", "total")),
        "behavior_check_pass_rate": (total("behavior_check", "pass"), total("behavior_check", "total")),
        "escape_rate": (total("escapes", "escaped"), max(total("code_check", "pass"), total("behavior_check", "pass"))),
        "avg_retries": (total("retries", "retries"), total("retries", "units")),
        "workstreams_count": (sum(b["workstreams_started"] for b in buckets), 1),
    }
    case.assertEqual(total("escapes", "verified"), expected["escape_rate"][1])
    for tile in payload["tiles"]:
        num, den = expected[tile["key"]]
        case.assertEqual((tile["numerator"], tile["denominator"]), (num, den))
        case.assertEqual(tile["value"], num / den if den else None)
        if tile["value"] is not None and tile["previous"] is not None:
            case.assertEqual(tile["delta"], tile["value"] - tile["previous"])
        else:
            case.assertIsNone(tile["delta"])
    lo, hi = spans[0][0], spans[-1][1]
    code_in_window = [f for f in facts if f.kind == "code" and lo <= f.ts_ms < hi]
    case.assertEqual(sum(b["code_check"]["total"] for b in buckets), len(code_in_window))
    if range_key == "all":
        case.assertTrue(all(t["previous"] is None for t in payload["tiles"]))
        firsts = [f.ts_ms for f in facts if f.kind == "first"]
        case.assertLessEqual(lo, min([*firsts, now_ms]))
    else:  # `previous` is exactly the value of the immediately preceding equal window
        earlier = insights.project(facts, range_key=range_key, repo=None, now_ms=now_ms - (hi - lo))
        case.assertEqual([t["previous"] for t in payload["tiles"]], [t["value"] for t in earlier["tiles"]])


class TestTilesAgreeWithSeries(unittest.TestCase):
    def test_seeded_arbitrary_fixtures(self):
        rng = random.Random(20261209)
        for i in range(300):
            facts, range_key = _random_facts(rng), rng.choice(insights.RANGES)
            now_ms = NOW_MS + rng.randint(0, DAY_MS - 1)
            with self.subTest(i=i):
                _check_agreement(self, facts, range_key, now_ms)

    if given is not None:
        @settings(max_examples=150, derandomize=True, database=None, deadline=None)
        @given(seed=st.integers(0, 2**32 - 1), range_key=st.sampled_from(insights.RANGES),
               offset=st.integers(0, DAY_MS - 1))
        def test_hypothesis_arbitrary_fixtures(self, seed: int, range_key: str, offset: int) -> None:
            _check_agreement(self, _random_facts(random.Random(seed)), range_key, NOW_MS + offset)

    def test_repo_partition_is_additive(self):
        rng = random.Random(7)
        ws_repos = {"ws-a": "acme/api", "ws-b": "acme/web"}
        for i in range(100):
            facts = _random_facts(rng)
            whole = insights.project(facts, range_key="30d", repo=None, now_ms=NOW_MS)
            parts = [insights.project(insights.for_repo(facts, ws_repos, r), range_key="30d", repo=None,
                                      now_ms=NOW_MS) for r in ("acme/api", "acme/web")]
            lo, hi = whole["buckets"][0]["start_ms"], whole["buckets"][-1]["end_ms"]
            loose = [f for f in facts if f.workstream is None and lo <= f.ts_ms < hi and f.ts_ms <= NOW_MS]
            unassigned = {"code_check_pass_rate": sum(1 for f in loose if f.kind == "code" and f.value == 1.0),
                          "workstreams_count": sum(1 for f in loose if f.kind == "started")}
            for key, extra in unassigned.items():
                with self.subTest(i=i, key=key):
                    total = sum(_tile(p, key)["numerator"] for p in parts)
                    self.assertEqual(total + extra, _tile(whole, key)["numerator"])


# --- the route -------------------------------------------------------------------------------------------------


def _seed_verify(db: Path, cards: list[tuple[str, str, str, str, float, Optional[dict[str, Any]]]]) -> None:
    """``(id, kind, workstream, status, completed_at, run metadata)`` verify cards (kind ``code`` / ``behavior``)."""
    with _kanban_conn(db) as conn:
        for tid, kind, ws, status, completed, meta in cards:
            conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at, completed_at) "
                         "VALUES (?, ?, 'factonio', ?, ?, ?, ?, ?)",
                         (tid, f"[verify:{kind}] {BARRIER} /home/x", status, ws,
                          json.dumps([f"factonio:verify-{kind}"]), completed - 60, completed))
            if meta is not None:
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                             " VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                             (tid, completed - 60, completed, json.dumps(meta)))


class TestInsightsRoute(unittest.TestCase):
    def setUp(self) -> None:
        memo.clear()

    def _get(self, query: str = "") -> Any:
        return _api().get(URL + query)

    def _assert_error(self, res: Any, status: int, code: str) -> None:
        self.assertEqual(res.status_code, status, res.text)
        body = res.json()
        self.assertEqual(list(body), ["detail"])
        self.assertEqual(sorted(body["detail"]), ["code", "message"])
        self.assertEqual(body["detail"]["code"], code)

    def test_shape_defaults_and_kpi_agreement(self):
        from factonio import metrics

        with isolated_hermes_home() as home, _pinned_clock():
            now = time.time()
            _seed_kanban_db(home / "kanban.db", now)
            _seed_unit_cards(home / "kanban.db", [
                {"id": "u1", "workstream": "acme-api-i1", "unit": "u", "runs": [{}, {}]},
                {"id": "u2", "workstream": "acme-api-i1", "unit": "u", "runs": [{}]},
                {"id": "u3", "workstream": "acme-api-i1", "unit": "v", "runs": [{}]},
            ], now)
            res = self._get()
            self.assertEqual(res.status_code, 200, res.text)
            data = res.json()
            self.assertEqual(sorted(data), ["buckets", "generated_ms", "phase_durations", "range", "repo", "tiles"])
            self.assertEqual((data["range"], data["repo"], len(data["buckets"])), ("30d", None, 30))
            self.assertEqual([t["key"] for t in data["tiles"]], TILE_KEYS)
            kpi = metrics.compute_metrics(home / "kanban.db", range_key="30d")
            code, behavior = _tile(data, "code_check_pass_rate"), _tile(data, "behavior_check_pass_rate")
            self.assertEqual((code["numerator"], code["denominator"]), (kpi["verification"]["code"]["pass"], 1))
            self.assertEqual(behavior["numerator"], kpi["verification"]["behavior"]["pass"])
            retries = _tile(data, "avg_retries")
            self.assertEqual((retries["numerator"], retries["denominator"]),
                             (kpi["rework"]["total_retries"], kpi["rework"]["units_total"]))
            escape = _tile(data, "escape_rate")
            self.assertEqual((escape["numerator"], escape["denominator"]),
                             (kpi["escapes"]["count"], kpi["escapes"]["verified_total"]))
            self.assertEqual(_tile(data, "workstreams_count")["value"], float(kpi["totals"]["workstreams"]))
            self.assertEqual(_tile(data, "workstreams_count")["denominator"], 1)
            for key, count in (("7d", 7), ("all", 1)):
                payload = self._get(f"?range={key}").json()
                self.assertEqual((payload["range"], len(payload["buckets"])), (key, count))

    def test_verdicts_follow_completion_into_the_window(self):
        with isolated_hermes_home() as home, _pinned_clock():
            now = time.time()
            _seed_verify(home / "kanban.db", [
                ("c-in", "code", "ws", "done", now - 3600, {"verdict": "pass"}),
                ("c-old", "code", "ws", "done", now - 10 * 86400, {"verdict": "reject"}),
                ("b-in", "behavior", "ws", "done", now - 3600, {"verdict": "inconclusive"}),
            ])
            week = self._get("?range=7d").json()
            self.assertEqual(week["buckets"][-1]["code_check"], {"pass": 1, "total": 1})
            self.assertEqual(week["buckets"][-1]["behavior_check"], {"pass": 0, "total": 1})
            code = _tile(week, "code_check_pass_rate")
            self.assertEqual((code["value"], code["previous"], code["delta"]), (1.0, 0.0, 1.0))

    def test_not_done_verify_verdicts_match_kpi(self):
        from factonio import metrics

        with isolated_hermes_home() as home, _pinned_clock():
            _seed_tri_state_db(home / "kanban.db", time.time())
            data = self._get("?range=7d").json()
            kpi = metrics.compute_metrics(home / "kanban.db", range_key="7d")["verification"]
            for key, phase in (("code_check_pass_rate", "code"), ("behavior_check_pass_rate", "behavior")):
                tile, counts = _tile(data, key), kpi[phase]
                with self.subTest(phase=phase):
                    self.assertEqual((tile["numerator"], tile["denominator"]),
                                     (counts["pass"], counts["pass"] + counts["reject"] + counts["inconclusive"]))
            self.assertEqual(_tile(data, "code_check_pass_rate")["denominator"], 3)  # the blocked card counts

    def test_cancelled_unrun_card_does_not_push_a_unit_out_of_the_window(self):
        with isolated_hermes_home() as home, _pinned_clock():
            now = time.time()
            _seed_unit_cards(home / "kanban.db", [
                {"id": "gone", "unit": "u", "status": "cancelled", "created": now - 20 * 86400},
                {"id": "ran", "unit": "u", "created": now - 86400, "runs": [{}]},
            ], now)
            retries = _tile(self._get("?range=7d").json(), "avg_retries")
            self.assertEqual((retries["numerator"], retries["denominator"], retries["value"]), (0, 1, 0.0))

    def test_repo_filter_uses_the_resolved_workstream_repo(self):
        with isolated_hermes_home() as home:
            now = time.time()
            _write_registry(home, {"acme-api": {"repo": "acme/api"}, "acme-web": {"repo": "acme/web"},
                                   "acme-none": {"repo": "acme/none"}}, None)
            _seed_unit_cards(home / "kanban.db", [
                {"id": "a1", "workstream": "ws-one", "runs": [{"repo": "acme/api", "pr_number": 1}] * 2},
                {"id": "w1", "workstream": "ws-two", "runs": [{"repo": "acme/web", "pr_number": 2}]},
                {"id": "p1", "workstream": "acme-web-prefixed", "runs": [{}]},
            ], now)
            api = self._get("?repo=acme-api&range=all").json()
            web = self._get("?repo=acme-web&range=all").json()
            none = self._get("?repo=acme-none&range=all").json()
            self.assertEqual(api["repo"], "acme-api")
            self.assertEqual((_tile(api, "avg_retries")["numerator"], _tile(api, "avg_retries")["denominator"]), (1, 1))
            self.assertEqual(_tile(api, "workstreams_count")["value"], 1.0)
            self.assertEqual(_tile(web, "workstreams_count")["value"], 2.0)
            self.assertEqual(_tile(web, "avg_retries")["denominator"], 2)
            self.assertEqual(_tile(none, "workstreams_count")["value"], 0.0)
            self.assertEqual(_tile(self._get("?range=all").json(), "workstreams_count")["value"], 3.0)

    def test_invalid_queries_are_422_envelopes(self):
        with isolated_hermes_home() as home:
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            for query in ("?range=90d", "?range=", "?range=7D", "?range=7d&range=30d", "?window=7d",
                          "?repo=unknown", "?repo=", "?repo=%20acme-api", "?repo=acme/api", "?repo=ACME-API"):
                with self.subTest(query=query):
                    self._assert_error(self._get(query), 422, "invalid_request")
            self.assertEqual(self._get("?range=7d&repo=acme-api&profile=x").status_code, 200)

    def test_unreadable_stores_are_503(self):
        with isolated_hermes_home() as home:
            (home / "kanban.db").write_bytes(b"not a sqlite database" * 64)
            self._assert_error(self._get(), 503, "store_unavailable")
        with isolated_hermes_home() as home:
            _seed_kanban_db(home / "kanban.db", time.time())
            store = home / "plugin-data" / "factonio" / "repos.json"
            store.parent.mkdir(parents=True, exist_ok=True)
            store.write_text("{not json", encoding="utf-8")
            res = self._get()
            self._assert_error(res, 503, "store_unavailable")
            self.assertNotIn(str(home), res.text)

    def test_malformed_registry_entries_are_503_filtered_or_not(self):
        for entry in (None, [], "oops", {"repo": 123}, {"repo": "acme/api", "path": 7}, {"slug": False}):
            with isolated_hermes_home() as home:
                _seed_kanban_db(home / "kanban.db", time.time())
                _write_registry(home, {"acme-api": entry, "acme-web": {"repo": "acme/web"}}, None)
                for query in ("", "?repo=acme-api", "?repo=acme-web"):
                    with self.subTest(entry=entry, query=query):
                        memo.clear()
                        res = self._get(query)
                        self._assert_error(res, 503, "store_unavailable")
                        self.assertNotIn(str(home), res.text)

    def test_trail_missing_required_columns_is_503(self):
        """A `trail.db` whose ``decisions`` table passes watermark reads but lacks ``decision`` / ``repo_slug``."""
        import sqlite3

        from factonio import trail

        with isolated_hermes_home(fresh=True) as home:
            _write_registry(home, {"acme-api": {"repo": "acme/api"}}, None)
            _seed_unit_cards(home / "kanban.db", [{"id": "a1", "workstream": "ws-one", "runs": [{}]}], time.time())
            path = trail.trail_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(path) as conn:
                conn.execute("CREATE TABLE decisions (id TEXT, ts TEXT)")
                conn.execute("INSERT INTO decisions VALUES ('d1', '2026-12-09')")
            conn.close()
            for query in ("?repo=acme-api", ""):
                with self.subTest(query=query):
                    memo.clear()
                    res = self._get(query)
                    self._assert_error(res, 503, "store_unavailable")
                    self.assertNotIn(str(home), res.text)

    def test_read_only_barrier_free_and_advertised(self):
        with isolated_hermes_home() as home:
            now = time.time()
            _write_registry(home, {f"acme-{BARRIER}": {"repo": f"acme/{BARRIER}-x"}}, None)
            _seed_verify(home / "kanban.db", [("c1", "code", f"ws-{BARRIER}", "done", now - 60, {"verdict": "pass"})])
            stores = [home / "kanban.db", home / "plugin-data" / "factonio" / "repos.json"]
            # SQLite may open `-wal` / `-shm` side files for a `mode=ro` reader; no store is created or changed.
            def state() -> tuple[list[bytes], list[str]]:
                names = sorted(p.name for p in home.rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm")))
                return [p.read_bytes() for p in stores], names

            before = state()
            texts = [self._get(q).text for q in ("", "?range=7d", "?range=all", f"?repo=acme-{BARRIER}")]
            self.assertEqual(state(), before)
            for text in texts:
                self.assertNotIn(BARRIER, text.lower())
                self.assertNotIn(str(home), text)
                self.assertNotIn("/home/", text)
                self.assertNotIn("NaN", text)
                self.assertNotIn("Infinity", text)
            status = _api().get("/api/plugins/factonio/status").json()
            self.assertIn("v2_insights", status["capabilities"])

    def test_empty_home_is_an_empty_series(self):
        with isolated_hermes_home():
            data = self._get("?range=7d").json()
            self.assertEqual(len(data["buckets"]), 7)
            self.assertTrue(all(b["code_check"] == {"pass": 0, "total": 0} for b in data["buckets"]))
            self.assertEqual([t["value"] for t in data["tiles"]], [None, None, None, None, 0.0])


if __name__ == "__main__":
    unittest.main()
