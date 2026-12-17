"""Factonio cold sidebar dogfood: the standalone example is not a live Harness hook. Any raised
target is journey loosening; `tools/journeys/cold_sidebar_probe.py` seeds an isolated synthetic home, measures every journey in fresh
processes and writes evidence Factonio evaluates: a smoke run is the positive control; a wrong workload, a wrong head,
an unmeetable target, an unseeded home (the boundary never observed), reads slowed past 3 s by an injected
`sitecustomize` and synthetic contract-scale evidence at and around the strict bound are the negative controls."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.adapters.reports.journey_perf import parse_journey_evidence  # noqa: E402
from factonio.foundation.journey_contract import validate_journey  # noqa: E402
from factonio.harness import schema as hs  # noqa: E402
from factonio.harness.check import journey_probe_errors  # noqa: E402
from factonio.harness.journey_eval import evaluate_journeys  # noqa: E402
from factonio.harness.reports import journey_loosening  # noqa: E402
from factonio.harness.schema_parts.glob_fields import any_match  # noqa: E402

PROBE = PLUGIN_ROOT / "tools" / "journeys" / "cold_sidebar_probe.py"
PROPOSAL = PLUGIN_ROOT / "docs" / "examples" / "journey-contracts" / "factonio-cold-sidebar.json"
IDS = ["factonio.sidebar.cold.complete", "factonio.sidebar.cold.concurrent-batch", "factonio.sidebar.cold.first-useful"]
SIGNALS = {"factonio.sidebar.cold.complete": "sidebar.inbox", "factonio.sidebar.cold.concurrent-batch": "sidebar.batch",
           "factonio.sidebar.cold.first-useful": "sidebar.workstreams"}
SMOKE_SCALE = {"workstreams": 3, "cards-per-workstream": 3, "trail-rows": 6}
CONTRACT_SCALE = {"workstreams": 177, "cards-per-workstream": 6, "trail-rows": 2000}
# Imported by every probe child via PYTHONPATH: in a timed trial (`--_trial`), the first sqlite3.connect (all are
# inside the measured read set) sleeps once, so every journey's measured duration is at least the delay.
SLOW_SITECUSTOMIZE = """import sqlite3, sys, threading, time
if "--_trial" in sys.argv:
    _connect, _once = sqlite3.connect, threading.Lock()
    def _slow(*args, **kwargs):
        if _once.acquire(blocking=False):
            time.sleep(3.2)
        return _connect(*args, **kwargs)
    sqlite3.connect = _slow
"""
INTEGRITY_CODES = {"invalid_evidence", "stale_evidence", "missing_evidence", "evidence_mismatch", "too_many_failures",
                   "insufficient_samples"}


def _proposal() -> dict[str, Any]:
    return json.loads(PROPOSAL.read_text(encoding="utf-8"))


def _head() -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=PLUGIN_ROOT, capture_output=True, text=True,
                          check=True).stdout.strip()


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "FACTONIO_"))}
    return {**env, **extra}


def _probe(*argv: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(PROBE), *argv], cwd=PLUGIN_ROOT, env=_env(**env), capture_output=True,
                          text=True, timeout=600, check=False)


def _contracts(**overrides: Any) -> list[tuple[str, Any]]:
    hook = _proposal()
    return [(hook["name"], validate_journey({**raw, **overrides})) for raw in hook["report"]["journeys"]]


def _contract_evidence(head: str, **changes: Any) -> dict[str, Any]:
    """Evidence exactly as the proposal contracts require (10 successful samples at 2999.999 ms after warmup 1 on the
    contract workload), with ``changes`` (key -> value or ``callable(journey) -> value``) applied to every journey."""
    journeys = []
    for c in _proposal()["report"]["journeys"]:
        j = {"id": c["id"], "scope": c["scope"], "phase": c["phase"], "cache": c["cache"],
             "concurrency": c["concurrency"], "warmup": 1, "workload_scale": CONTRACT_SCALE,
             "samples": [{"outcome": "success", "duration_ms": 2999.999, "signal": SIGNALS[c["id"]]}] * 10}
        journeys.append({**j, **{k: v(j) if callable(v) else v for k, v in changes.items()}})
    return {"schema_version": 1, "head_sha": head, "journeys": journeys}


def _codes(result: dict[str, Any]) -> dict[str, list[str]]:
    return {j["id"]: [v["code"] for v in j["violations"]] for j in result["journeys"]}


class TestColdSidebarProposal(unittest.TestCase):
    def test_the_proposal_is_a_valid_strict_three_second_max_contract_on_every_journey(self) -> None:
        hook = _proposal()
        [valid] = hs.validate_hooks([hook])
        journeys = valid["report"]["journeys"]
        self.assertEqual([j["id"] for j in journeys], IDS)
        for j in journeys:
            with self.subTest(j["id"]):
                self.assertEqual((j["statistic"], j["target"], j["target_comparison"], j["scope"], j["cache"],
                                  j["metric"], j["unit"], j["probe"]),
                                 ("max", 3000, "lt", "proxy", "cold", "latency", "ms",
                                  "tools/journeys/cold_sidebar_probe.py"))
                self.assertNotIn("ceiling", j)
                self.assertIn("excludes Desktop render", j["proxy_of"])
                self.assertEqual(j["end_boundary"]["signal"], SIGNALS[j["id"]])
        self.assertEqual({j["id"]: (j["phase"], j["concurrency"]) for j in journeys},
                         {"factonio.sidebar.cold.first-useful": ("first_useful_result", 1),
                          "factonio.sidebar.cold.complete": ("completion", 1),
                          "factonio.sidebar.cold.concurrent-batch": ("completion", 8)})
        self.assertEqual(journey_probe_errors(PLUGIN_ROOT, [hook]), [])

    def test_the_example_is_standalone_not_a_live_harness_hook(self) -> None:
        live = json.loads((PLUGIN_ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        self.assertEqual(hs.validate_manifest(live), [])
        hook = _proposal()
        self.assertEqual((hook["name"], hook["kind"]), ("journeys-cold-sidebar", "custom"))
        self.assertNotIn(hook["name"], [h["name"] for h in live["hooks"]])
        self.assertNotIn(hook["command"], [h["command"] for h in live["hooks"]])
        self.assertEqual(hook["command"], "python3 tools/journeys/cold_sidebar_probe.py --scale proposal "
                                          "--out build/factonio/journeys/cold-sidebar.json")
        self.assertIn("synthetic proxy", hook["description"])
        self.assertIn("neither a real-history nor an Electron render guarantee", hook["description"])
        for j in hook["report"]["journeys"]:
            with self.subTest(j["id"]):
                self.assertNotIn("ceiling", j)
                self.assertEqual((j["samples"], j["workload"]["scale"]), (
                    {"min": 10, "warmup": 1, "max_failures": 0, "timeout_ms": 30000}, CONTRACT_SCALE))

    def test_raising_an_example_target_is_journey_loosening(self) -> None:
        hooks = [_proposal()]
        raised = [_proposal()]
        for j in raised[0]["report"]["journeys"]:
            j["target"] = 3001
        self.assertEqual(journey_loosening(hooks, hooks, [], match=any_match), [])
        self.assertEqual(journey_loosening(hooks, raised, [], match=any_match), [
            {"hook": "journeys-cold-sidebar", "journey": i, "reason": "raises `target` from 3000 to 3001 ms"}
            for i in IDS])


class TestColdSidebarStrictBound(unittest.TestCase):
    def _evaluate(self, doc: dict[str, Any], head: str) -> dict[str, Any]:
        evidence = parse_journey_evidence(json.dumps(doc).encode("utf-8"))
        return evaluate_journeys(_contracts(), evidence, datetime.now(timezone.utc).date(), head)

    def test_samples_just_under_the_bound_meet_and_one_sample_at_exactly_3000_ms_misses(self) -> None:
        head = "a" * 40
        met = self._evaluate(_contract_evidence(head), head)
        self.assertTrue(met["ok"])
        self.assertEqual((_codes(met), met["target_misses"]), (dict.fromkeys(IDS, []), []))
        self.assertEqual([(j["verdict"], j["value_ms"], j["successes"], j["failures"]) for j in met["journeys"]],
                         [("met", 2999.999, 10, 0)] * 3)
        at_bound = self._evaluate(_contract_evidence(head, samples=lambda j: [
            *j["samples"][:9], {**j["samples"][0], "duration_ms": 3000.0}]), head)
        self.assertFalse(at_bound["ok"])
        self.assertEqual((_codes(at_bound), at_bound["target_misses"]), (dict.fromkeys(IDS, ["target_missed"]), IDS))
        self.assertEqual([j["value_ms"] for j in at_bound["journeys"]], [3000.0] * 3)

    def test_every_integrity_violation_fails_each_contract_with_its_code(self) -> None:
        head = "a" * 40
        cases: dict[str, tuple[dict[str, Any], str, list[str]]] = {
            "one failed sample": (_contract_evidence(head, samples=lambda j: [
                *j["samples"][:9], {"outcome": "failure", "duration_ms": 10.0}]), head,
                ["too_many_failures", "insufficient_samples"]),
            "one sample reports another signal": (_contract_evidence(head, samples=lambda j: [
                *j["samples"][:9], {**j["samples"][0], "signal": "sidebar.incomplete"}]), head,
                ["too_many_failures", "insufficient_samples"]),
            "nine samples": (_contract_evidence(head, samples=lambda j: j["samples"][:9]), head,
                             ["insufficient_samples"]),
            "evidence of another commit": (_contract_evidence("b" * 40), head, ["stale_evidence"]),
            "warmup 0": (_contract_evidence(head, warmup=0), head, ["evidence_mismatch"]),
            "concurrency 4": (_contract_evidence(head, concurrency=4), head, ["evidence_mismatch"]),
            "one workstream short": (_contract_evidence(head, workload_scale={**CONTRACT_SCALE, "workstreams": 176}),
                                     head, ["evidence_mismatch"]),
        }
        for name, (doc, checkout, codes) in cases.items():
            with self.subTest(name):
                result = self._evaluate(doc, checkout)
                self.assertFalse(result["ok"])
                self.assertEqual(_codes(result), dict.fromkeys(IDS, codes))
                self.assertTrue(all(j["verdict"] == "failed" for j in result["journeys"]))
        for missing in IDS:
            with self.subTest(missing=missing):
                doc = _contract_evidence(head)
                doc["journeys"] = [j for j in doc["journeys"] if j["id"] != missing]
                result = self._evaluate(doc, head)
                self.assertFalse(result["ok"])
                self.assertEqual(_codes(result), {i: ["missing_evidence"] if i == missing else [] for i in IDS})


class TestColdSidebarSlowReads(unittest.TestCase):
    def test_negative_control_reads_slowed_past_3_s_make_every_journey_miss_the_strict_target(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factonio-dogfood-slow-") as tmp:
            (Path(tmp) / "sitecustomize.py").write_text(SLOW_SITECUSTOMIZE, encoding="utf-8")
            out = Path(tmp) / "slow.json"
            path = os.pathsep.join(filter(None, [tmp, os.environ.get("PYTHONPATH")]))
            run = _probe("--scale", "smoke", "--out", str(out), PYTHONPATH=path)
            self.assertEqual(run.returncode, 0, run.stderr)
            raw = json.loads(out.read_text(encoding="utf-8"))
            evidence = parse_journey_evidence(out.read_bytes())
        for j in raw["journeys"]:
            with self.subTest(j["id"]):
                self.assertEqual([(s["outcome"], s["signal"]) for s in j["samples"]], [("success", SIGNALS[j["id"]])])
                self.assertGreaterEqual(j["samples"][0]["duration_ms"], 3000)
        smoke = _contracts(workload={"description": "smoke", "scale": SMOKE_SCALE},
                           samples={"min": 1, "warmup": 0, "max_failures": 0, "timeout_ms": 30000})
        result = evaluate_journeys(smoke, evidence, datetime.now(timezone.utc).date(), _head())
        self.assertFalse(result["ok"])
        self.assertEqual((_codes(result), result["target_misses"]), (dict.fromkeys(IDS, ["target_missed"]), IDS))
        self.assertEqual({(j["target_ms"], j["successes"], j["failures"]) for j in result["journeys"]}, {(3000, 1, 0)})


class TestColdSidebarProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="factonio-dogfood-")
        cls.out = Path(cls.tmp.name) / "build" / "evidence.json"
        cls.smoke = _probe("--scale", "smoke", "--out", str(cls.out))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def _evidence(self) -> Any:
        self.assertEqual(self.smoke.returncode, 0, self.smoke.stderr)
        return parse_journey_evidence(self.out.read_bytes())

    def test_seeding_creates_the_trail_a_workstream_start_creates(self) -> None:
        """Trail writers never create `trail.db`; the seeder creates it first, as a Workstream start would."""
        import importlib.util

        from factonio import trail
        from tests._env import isolated_hermes_home

        spec = importlib.util.spec_from_file_location("cold_sidebar_probe_seed", PROBE)
        assert spec is not None and spec.loader is not None
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        with isolated_hermes_home(fresh=True):
            self.assertFalse(trail.trail_db_path().exists())
            self.assertEqual(probe.seed_home(SMOKE_SCALE), {"workstreams": 3})
            self.assertEqual(len(trail.query_decisions(limit=50)), SMOKE_SCALE["trail-rows"])

    def test_a_smoke_run_writes_parseable_exact_head_evidence_for_every_journey(self) -> None:
        self._evidence()
        raw = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual((raw["schema_version"], raw["head_sha"], [j["id"] for j in raw["journeys"]]),
                         (1, _head(), IDS))
        self.assertEqual(raw["probe"]["scale"], "smoke")
        for j in raw["journeys"]:
            with self.subTest(j["id"]):
                self.assertEqual((j["workload_scale"], j["warmup"], len(j["samples"])), (SMOKE_SCALE, 0, 1))
                self.assertEqual([(s["outcome"], s["signal"]) for s in j["samples"]], [("success", SIGNALS[j["id"]])])

    def test_positive_control_smoke_evidence_satisfies_contracts_stated_for_its_own_workload(self) -> None:
        smoke = _contracts(workload={"description": "smoke", "scale": SMOKE_SCALE},
                           samples={"min": 1, "warmup": 0, "max_failures": 0, "timeout_ms": 30000})
        result = evaluate_journeys(smoke, self._evidence(), datetime.now(timezone.utc).date(), _head())
        raw = {j["id"]: j for j in json.loads(self.out.read_text(encoding="utf-8"))["journeys"]}
        for j in result["journeys"]:
            with self.subTest(j["id"]):
                self.assertEqual(set(_codes(result)[j["id"]]) & INTEGRITY_CODES, set())
                self.assertEqual((j["successes"], j["failures"], j["value_ms"]),
                                 (1, 0, raw[j["id"]]["samples"][0]["duration_ms"]))
                self.assertEqual(j["verdict"] == "met", j["value_ms"] < 2000)

    def test_negative_controls_wrong_workload_head_or_unmeetable_target_fail(self) -> None:
        evidence, today, head = self._evidence(), datetime.now(timezone.utc).date(), _head()
        proposal = evaluate_journeys(_contracts(), evidence, today, head)
        self.assertEqual({k: "evidence_mismatch" in v for k, v in _codes(proposal).items()}, dict.fromkeys(IDS, True))
        self.assertTrue(all(j["verdict"] == "failed" for j in proposal["journeys"]))
        stale = evaluate_journeys(_contracts(), evidence, today, "0" * 40)
        self.assertEqual({k: v[:1] for k, v in _codes(stale).items()}, dict.fromkeys(IDS, ["stale_evidence"]))
        tiny = _contracts(target=0.001, workload={"description": "smoke", "scale": SMOKE_SCALE},
                          samples={"min": 1, "warmup": 0, "max_failures": 0, "timeout_ms": 30000})
        missed = evaluate_journeys(tiny, evidence, today, head)
        self.assertEqual((_codes(missed), missed["target_misses"]), (dict.fromkeys(IDS, ["target_missed"]), IDS))

    def test_negative_control_an_unseeded_home_never_reports_the_end_boundary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factonio-empty-home-") as tmp:
            (Path(tmp) / ".hermes").mkdir()
            env = {"HOME": tmp, "HERMES_HOME": f"{tmp}/.hermes", "HERMES_KANBAN_DB": f"{tmp}/.hermes/kanban.db",
                   "PYTHONPATH": os.pathsep.join([str(PLUGIN_ROOT), str(PLUGIN_ROOT / "src")])}
            for kind in ("first_useful", "complete", "batch"):
                with self.subTest(kind):
                    run = subprocess.run([sys.executable, str(PROBE), "--_trial", kind, "--concurrency", "2",
                                          "--expected", json.dumps({"workstreams": 3})], cwd=tmp, env=_env(**env),
                                         capture_output=True, text=True, timeout=300, check=False)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    sample = json.loads(run.stdout)
                    self.assertEqual((sample["outcome"], sample["signal"]), ("failure", "sidebar.incomplete"))

    def test_contracts_come_from_the_hook_env_unknown_journeys_fail_closed_and_the_home_is_isolated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factonio-dogfood-env-") as tmp:
            out = Path(tmp) / "e.json"
            unknown = [{**_proposal()["report"]["journeys"][0], "id": "app.other"}]
            run = _probe("--scale", "smoke", "--out", str(out), FACTONIO_JOURNEY_CONTRACTS=json.dumps(unknown),
                         FACTONIO_HEAD_SHA="e" * 40)
            self.assertEqual((run.returncode, out.exists()), (1, False))
            self.assertIn("does not measure journey(s) ['app.other']", run.stderr)
            one = [_proposal()["report"]["journeys"][0]]
            real = Path(tmp) / "real-home"
            run = _probe("--scale", "smoke", "--out", str(out), FACTONIO_JOURNEY_CONTRACTS=json.dumps(one),
                         FACTONIO_HEAD_SHA="e" * 40, HERMES_HOME=str(real), HERMES_KANBAN_DB=str(real / "kanban.db"),
                         HERMES_DELEGATED_CHILD_CONTEXT="1")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertFalse(real.exists(), "the probe seeds and reads only its own synthetic home")
            raw = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual((raw["head_sha"], [j["id"] for j in raw["journeys"]]), ("e" * 40, [one[0]["id"]]))


HISTORY_PROBE = PLUGIN_ROOT / "tools/journeys/sidebar_history_probe.py"


def history_trace_env(owner: type[unittest.TestCase]) -> dict[str, str]:
    """Env under which `sidebar_history_probe.py` children append to this process's coverage data (``{}`` when not
    under coverage); the trace directory is removed with ``owner``'s class cleanups."""
    coverage = sys.modules.get("coverage")
    current = coverage.Coverage.current() if coverage else None
    if current is None:
        return {}
    trace = tempfile.TemporaryDirectory(prefix="factonio-history-coverage-")
    owner.addClassCleanup(trace.cleanup)
    directory = Path(trace.name)
    config = directory / "coverage.ini"
    config.write_text("[run]\nparallel = true\nsource = " + str(PLUGIN_ROOT)
                      + "\ndata_file = " + current.config.data_file + "\n")
    (directory / "sitecustomize.py").write_text("import coverage\ncoverage.process_startup()\n")
    return {"COVERAGE_PROCESS_START": str(config),
            "PYTHONPATH": os.pathsep.join(filter(None, [str(directory), os.environ.get("PYTHONPATH")]))}


def run_history_probe(case: unittest.TestCase, trace_env: dict[str, str], *args: str, **env: str) -> dict[str, Any]:
    result = subprocess.run([sys.executable, str(HISTORY_PROBE), *args], env=_env(**{**trace_env, **env}), cwd=PLUGIN_ROOT,
                            capture_output=True, text=True, timeout=900, check=False)
    case.assertEqual(result.returncode, 0, result.stderr)
    return json.loads(result.stdout)


class _HistoryProbeCase(unittest.TestCase):
    """One coverage trace env per class. The history probe tests are split over several classes because
    `tools/run_tests.py` shards per class: one class holding every probe run dominated its CI shard."""
    probe = HISTORY_PROBE

    @classmethod
    def setUpClass(cls) -> None:
        cls.trace_env = history_trace_env(cls)

    def run_probe(self, *args: str, **env: str) -> dict[str, Any]:
        return run_history_probe(self, self.trace_env, *args, **env)


class TestHistorySidebarProbe(_HistoryProbeCase):

    def test_inactive_history_proposal_is_valid_without_changing_live_journeys(self) -> None:
        example = json.loads((PROPOSAL.parent / "factonio-sidebar-history.json").read_text())
        [hook] = hs.validate_hooks([example])
        self.assertEqual(len(hook["report"]["journeys"]), 9)
        self.assertEqual(journey_probe_errors(PLUGIN_ROOT, [example]), [])
        live = json.loads((PLUGIN_ROOT / ".factonio/harness.json").read_text())
        self.assertEqual([j for h in live["hooks"] for j in (h.get("report") or {}).get("journeys", [])], [])
        for j in hook["report"]["journeys"]:
            self.assertEqual((j["target"], j["target_comparison"], j["samples"]),
                             (3000, "lt", {"min": 10, "warmup": 1, "max_failures": 0, "timeout_ms": 30000}))
            self.assertNotIn("ceiling", j)

    def test_measure_smoke(self) -> None:
        scale = "smoke"
        with tempfile.TemporaryDirectory(prefix="factonio-history-measure-") as tmp:
            out = Path(tmp) / "evidence.json"
            # Untraced keeps sample reads well inside their timeout; other tests trace the functional child paths.
            self.run_probe("measure", "--scale", scale, "--out", str(out), COVERAGE_PROCESS_START="")
            raw = json.loads(out.read_text())
            parse_journey_evidence(out.read_bytes())
        self.assertEqual((raw["schema_version"], raw["head_sha"], len(raw["journeys"])), (1, _head(), 12))
        for j in raw["journeys"]:
            self.assertEqual(len(j["samples"]), 10 if scale == "contract" else 1)
            self.assertTrue(all(s["outcome"] == "success" for s in j["samples"]), j)
            # A restart reuses the earlier process's stored projections; a rebuild uses none and projects everything.
            restart = ".restart-" in j["id"]
            want = (0, None) if restart else (j["workload_scale"]["listed"], 0)
            for sample in j["samples"]:
                self.assertEqual(sample["projected_workstreams"], want[0], j)
                self.assertTrue(sample["store_entries_used"] > 0 if restart else sample["store_entries_used"] == 0, j)
        # wall_seconds is a recorded host fact; timing targets belong to the journeys hook and the history pilot.
        probe, wall = raw["probe"], raw["probe"]["wall_seconds"]
        self.assertEqual((probe["scale"], probe["external_home"]), (scale, False))
        self.assertTrue(type(wall) in (int, float) and math.isfinite(wall) and wall >= 0, probe)

    def test_precondition_records_a_projecting_restart_or_a_store_using_rebuild_as_a_failure(self) -> None:
        sys.path.insert(0, str(self.probe.parent))
        import sidebar_history_probe as probe
        ok = {"outcome": "success", "duration_ms": 1.0, "projected_workstreams": 0, "store_entries_used": 3,
              "store_entries_rejected": 0}
        self.assertEqual(probe.precondition("restart-1x", ok), ok)
        self.assertEqual(probe.precondition("restart-2x", {**ok, "projected_workstreams": 1})["signal"],
                         "sidebar.precondition")
        rebuild = {**ok, "projected_workstreams": 3, "store_entries_used": 0}
        self.assertEqual(probe.precondition("rebuild-1x", rebuild), rebuild)
        for found in ({"store_entries_used": 1}, {"store_entries_rejected": 1}):
            self.assertEqual(probe.precondition("rebuild-1x", {**rebuild, **found})["outcome"], "failure")
        failed = {**ok, "outcome": "timeout", "projected_workstreams": 9}
        self.assertEqual(probe.precondition("restart-1x", failed), failed)

    def test_a_failed_live_process_read_fails_the_changed_history_control(self) -> None:
        sys.path.insert(0, str(self.probe.parent))
        import sidebar_history_probe as probe
        read = {"outcome": "success", "digests": {"list": "d"}, "projected": ["ws-a"], "projected_workstreams": 1}
        live = {"before": dict(read), "after": dict(read)}
        self.assertTrue(probe.matches_live(read, read, live, 1))
        self.assertTrue(probe.matches_live(read, read, live, None))
        for side in ("before", "after"):
            with self.subTest(side=side):
                self.assertFalse(probe.matches_live(read, read, {**live, side: {**read, "outcome": "failure"}}, 1))
        self.assertFalse(probe.matches_live(read, read, live, 0))

    def test_incomplete_read_sets_never_report_success(self) -> None:
        from unittest.mock import patch
        sys.path.insert(0, str(self.probe.parent))
        import sidebar_history_probe as probe
        status = {"counts": {"total": 1}}
        page = {"workstreams": [{}], "has_more": False}
        empty = {"workstreams": [], "has_more": False}
        expected = {"listed": 1, "status_counts": {"total": 1},
                    "inbox": {"needs_you": 0, "maintenance": 0, "handled": 0}}
        responses = ([status, None], [status, {**page, "has_more": True}], [None, page],
                     [status, empty], [{"counts": {"total": 2}}, page], [status, page, None],
                     [status, {**page, "workstreams": [{}, {}]}, {"items": []}],
                     [status, page, {"items": [{"lane": "needs_you"}]}])
        for response in responses:
            with self.subTest(response=response), patch.object(probe, "_get", side_effect=response):
                self.assertIsNone(probe.read_set(None, expected, "complete"))
        import history_workload as workload
        with self.assertRaises(ValueError):
            workload.distribution(1, 2)

    def test_failed_calibration_is_recorded_and_refused_without_a_ratio(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        sys.path.insert(0, str(self.probe.parent))
        import sidebar_history_probe as probe
        with tempfile.TemporaryDirectory(prefix="factonio-history-failed-calibration-") as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            out = root / "calibration.json"
            for outcome, duration in (("failure", 0.0), ("timeout", 30000.0), ("success", 0.0)):
                with self.subTest(outcome=outcome, duration=duration), patch.object(probe, "child", return_value={}), \
                        patch.object(probe, "source_counts", return_value={}), \
                        patch.object(probe, "take_samples", return_value=[{"outcome": outcome, "duration_ms": duration}]):
                    with self.assertRaises(ValueError):
                        probe.calibrate(SimpleNamespace(home=source, out=out, scale="smoke"))
                    raw = json.loads(out.read_text())
                    self.assertEqual(set(raw["read_sets"]), {"first-useful", "complete", "batch"})
                    self.assertTrue(all(s["outcome"] == outcome for pair in raw["read_sets"].values()
                                        for samples in pair.values() for s in samples))

    def test_rebuild_uses_pristine_seed_even_after_restart_reads_write(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        sys.path.insert(0, str(self.probe.parent))
        import sidebar_history_probe as probe
        expected = {"listed": 3}
        reads = []
        def child(command: list[str], home: Path, cache: Path | None = None) -> dict[str, Any]:
            if command[0] == "_seed":
                home.mkdir(parents=True)
                return expected
            marker = home / "read-marker"
            reads.append((home, marker.exists()))
            marker.touch()
            return {"outcome": "success", "duration_ms": 1.0}
        with tempfile.TemporaryDirectory(prefix="factonio-history-pristine-") as tmp, patch.object(probe, "child", child):
            out = Path(tmp) / "evidence.json"
            probe.measure(SimpleNamespace(scale="smoke", only=None, home=None, out=out))
        self.assertEqual(len(reads), 14)
        self.assertEqual([seen for home, seen in reads if home.name == "trial"], [False] * 6)
        restart_homes = {home for home, _ in reads if home.name != "trial"}
        self.assertEqual(len(restart_homes), 2)
        self.assertTrue(all(home.name != "home" for home in restart_homes))

    def test_seed_and_read_smoke_are_deterministic(self) -> None:
        probe = PLUGIN_ROOT / "tools/journeys/sidebar_history_probe.py"
        results = []
        with tempfile.TemporaryDirectory(prefix="factonio-history-test-") as tmp:
            for i in range(2):
                directory = str(Path(tmp) / str(i))
                def run(*args: str) -> dict[str, Any]:
                    result = subprocess.run([sys.executable, str(probe), *args], env=_env(), cwd=PLUGIN_ROOT,
                                            capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return json.loads(result.stdout)
                seed = run("seed", "--scale", "smoke", "--dir", directory)
                self.assertEqual((seed["workstreams"], seed["listed"], seed["cards"], seed["trail_rows"]),
                                 (4, 3, 12, 24))
                read = run("read", "--dir", directory)
                self.assertEqual(read["outcome"], "success")
                self.assertEqual(read["projected_workstreams"], 3)
                self.assertEqual(set(read["digests"]), {"workstreams", "inbox", "status_counts"})
                for read_set in ("first-useful", "complete", "batch"):
                    selected = run("read", "--dir", directory, "--read-set", read_set)
                    self.assertEqual(selected["outcome"], "success")
                    expected = {k: v for k, v in read["digests"].items()
                                if read_set != "first-useful" or k != "inbox"}
                    self.assertEqual(selected["digests"], expected)
                results.append((seed, read["digests"]))
        self.assertEqual(results[0], results[1])


class TestHistorySyntheticHomes(_HistoryProbeCase):
    def test_repeated_new_workstreams_keep_physical_and_expected_counts_equal(self) -> None:
        import sqlite3
        with tempfile.TemporaryDirectory(prefix="factonio-history-repeat-") as tmp:
            directory = Path(tmp)
            self.run_probe("seed", "--scale", "smoke", "--dir", str(directory))
            affected = []
            for i in range(3):
                result = self.run_probe("mutate", "--dir", str(directory), "--change", "new-workstream")
                affected.extend(result["affected_workstreams"])
                with sqlite3.connect(f"{(directory / 'home/kanban.db').as_uri()}?mode=ro", uri=True) as conn:
                    physical = conn.execute("SELECT count(*), count(DISTINCT tenant) FROM tasks").fetchone()
                expected = json.loads((directory / "expected.json").read_text())
                self.assertEqual(physical, (expected["cards"], expected["workstreams"]))
                self.assertEqual((expected["cards"], expected["listed"]), (13 + i, 4 + i))
                self.assertEqual(self.run_probe("read", "--dir", str(directory))["outcome"], "success")
            self.assertEqual(len(set(affected)), 3)

    def test_home_is_copied_read_only_and_active_home_is_refused(self) -> None:
        import hashlib
        with tempfile.TemporaryDirectory(prefix="factonio-history-source-") as tmp:
            directory = Path(tmp) / "seed"
            self.run_probe("seed", "--scale", "smoke", "--dir", str(directory))
            home = directory / "home"
            def fingerprint() -> dict[str, str]:
                return {str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in home.rglob("*") if p.is_file()}
            before = fingerprint()
            out = Path(tmp) / "external.json"
            self.run_probe("measure", "--scale", "smoke", "--only", "rebuild-1x", "--home", str(home), "--out", str(out))
            self.assertEqual(before, fingerprint())
            raw = json.loads(out.read_text())
            self.assertTrue(raw["probe"]["external_home"])
            self.assertTrue(all(j["workload_scale"]["external_home"] == 1 for j in raw["journeys"]))
            for command in ("measure", "calibrate"):
                for target in (home / "evidence.json", Path(tmp) / "linked-output"):
                    if target.parent != home and not target.is_symlink():
                        target.symlink_to(home / "evidence.json")
                    run = subprocess.run([sys.executable, str(self.probe), command, "--home", str(home),
                                          "--out", str(target)], env=_env(), capture_output=True, text=True, timeout=60)
                    self.assertEqual((run.returncode, fingerprint()), (2, before))
            calibration = Path(tmp) / "calibration.json"
            self.run_probe("calibrate", "--scale", "smoke", "--home", str(home), "--out", str(calibration))
            paired = json.loads(calibration.read_text())
            self.assertEqual((paired["kind"], paired["warmup"], set(paired["read_sets"])),
                             ("history_calibration", 0, {"first-useful", "complete", "batch"}))
            for pair in paired["read_sets"].values():
                self.assertEqual({name: [s["outcome"] for s in samples] for name, samples in pair.items()},
                                 {"frozen": ["success"], "generated": ["success"]})
            self.assertEqual(before, fingerprint())
            out.unlink()
            run = subprocess.run([sys.executable, str(self.probe), "measure", "--home", str(home), "--out", str(out)],
                                 env=_env(HERMES_HOME=str(home)), capture_output=True, text=True, timeout=60)
            self.assertEqual((run.returncode, out.exists(), fingerprint()), (2, False, before))

    def test_every_mutation_runs_against_synthetic_history(self) -> None:
        import shutil
        with tempfile.TemporaryDirectory(prefix="factonio-history-mutations-") as tmp:
            source = Path(tmp) / "source"
            self.run_probe("seed", "--scale", "smoke", "--dir", str(source))
            changes = ("card-event", "trail-row", "new-workstream", "gate-snapshot", "summary", "unrelated-summary",
                       "superseding-row", "registry", "replace-store")
            for change in changes:
                with self.subTest(change):
                    directory = Path(tmp) / change
                    shutil.copytree(source, directory)
                    result = self.run_probe("mutate", "--dir", str(directory), "--change", change)
                    self.assertIn("affected_workstreams", result)
                    read = self.run_probe("read", "--dir", str(directory))
                    self.assertEqual(read["outcome"], "success", read)


def check_pinned_scale(case: _HistoryProbeCase, scale: str, counts: tuple[int, int, int, int]) -> None:
    """Seeds pinned ``scale`` and checks its exact physical ``counts`` (workstreams, listed, cards, trail rows),
    representative body shape and a successful read; the calibration scale also pins its full history shape."""
    import sqlite3
    import statistics
    def untraced(*args: str) -> dict[str, Any]:
        # Seeding thousands of rows under a child trace overloads the host; the smoke tests trace these paths.
        return case.run_probe(*args, COVERAGE_PROCESS_START="")

    with tempfile.TemporaryDirectory(prefix="factonio-history-scales-") as tmp:
        directory = Path(tmp) / scale
        result = untraced("seed", "--scale", scale, "--dir", str(directory))
        home = directory / "home"
        with sqlite3.connect(f"{(home / 'kanban.db').as_uri()}?mode=ro", uri=True) as conn:
            physical = (conn.execute("SELECT count(DISTINCT tenant) FROM tasks").fetchone()[0],
                        conn.execute("SELECT count(DISTINCT tenant) FROM tasks WHERE status != 'archived'").fetchone()[0],
                        conn.execute("SELECT count(*) FROM tasks").fetchone()[0])
            bodies = sorted(row[0] for row in conn.execute("SELECT length(body) FROM tasks"))
            case.assertEqual((statistics.median(bodies), bodies[(9 * len(bodies) + 9) // 10 - 1]), (4582, 7814))
            if scale == "calibration":
                status = dict(conn.execute("SELECT status, count(*) FROM tasks GROUP BY status"))
                case.assertEqual(status, {"done": 4155, "archived": 150, "running": 5})
                case.assertEqual(conn.execute("SELECT count(*) FROM task_runs").fetchone()[0], 4676)
                case.assertEqual(conn.execute("SELECT count(*) FROM task_events").fetchone()[0], 77752)
                case.assertEqual(conn.execute("SELECT count(*) FROM task_comments").fetchone()[0], 233)
                sizes = sorted(row[0] for row in conn.execute("SELECT count(*) FROM tasks WHERE status != 'archived' GROUP BY tenant"))
                case.assertEqual((statistics.median(sizes), sizes[(9 * len(sizes) + 9) // 10 - 1], max(sizes)), (15, 58, 238))
        with sqlite3.connect(f"{(home / 'plugin-data/factonio/trail.db').as_uri()}?mode=ro", uri=True) as conn:
            trail_rows = conn.execute("SELECT count(*) FROM decisions").fetchone()[0]
        case.assertEqual((*physical, trail_rows), counts)
        case.assertEqual(tuple(result[k] for k in ("workstreams", "listed", "cards", "trail_rows")), counts)
        read = untraced("read", "--dir", str(directory))
        case.assertEqual((read["outcome"], read["projected_workstreams"]), ("success", counts[1]))
        if scale == "calibration":
            for _ in range(2):
                untraced("mutate", "--dir", str(directory), "--change", "gate-snapshot")
                read = untraced("read", "--dir", str(directory))
                case.assertEqual(read["outcome"], "success", read)


class TestHistoryCalibrationScale(_HistoryProbeCase):
    def test_calibration_scale_seeds_exact_physical_counts_and_representative_shape(self) -> None:
        check_pinned_scale(self, "calibration", (190, 177, 4310, 11715))


class TestHistory1xScale(_HistoryProbeCase):
    def test_1x_scale_seeds_exact_physical_counts_and_representative_shape(self) -> None:
        check_pinned_scale(self, "1x", (203, 189, 4546, 12420))


class TestHistory2xScale(_HistoryProbeCase):
    def test_2x_scale_seeds_exact_physical_counts_and_representative_shape(self) -> None:
        check_pinned_scale(self, "2x", (406, 378, 9092, 24840))


if __name__ == "__main__":
    unittest.main()
