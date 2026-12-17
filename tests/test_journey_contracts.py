"""Journey contracts: the strict ``report.journeys`` schema of a required, schema-v4 ``journey_perf`` hook
(`foundation/journey_contract.py`, `registries.validate_report_config`, `harness/schema.py`), the canonical config
round trip, the probe-file rule of `harness check`, the read-only `harness journeys` listing, the pure evidence
evaluation (`harness/journey_eval.py`) and `harness journeys --evidence`. Hook-run gating lives in
`tests/test_harness_report_gate.py`."""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _make_repo, harness_cli

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.adapters.reports.journey_perf import parse_journey_evidence
from factonio.foundation.journey_contract import MIN_SAMPLES_FOR, validate_journey, validate_journeys
from factonio.foundation.ports import ReportSummary
from factonio.foundation.registries import validate_report_config
from factonio.harness import schema as hs
from factonio.harness.journey_eval import evaluate_journeys, nearest_rank
from factonio.harness.reports import JOURNEYS_NOT_EVALUATED, evaluate_report


def journey(**overrides: Any) -> dict[str, Any]:
    """A valid proxy journey contract; ``overrides`` replace (``None`` deletes) top-level keys."""
    raw: dict[str, Any] = {
        "id": "app.cold-open", "trigger": "user opens the sidebar",
        "end_boundary": {"description": "first workstream row rendered", "signal": "sidebar.rows"},
        "scope": "proxy", "proxy_of": "desktop sidebar cold open", "provider": "none", "phase": "first_useful_result",
        "cache": "cold", "metric": "latency", "statistic": "max", "unit": "ms", "target": 2000,
        "target_comparison": "lt", "workload": {"description": "seeded home", "scale": {"workstreams": 177}},
        "concurrency": 1, "environment": "ci linux x86_64",
        "samples": {"min": 5, "warmup": 1, "max_failures": 0, "timeout_ms": 10000},
        "probe": "tools/probe.py", "fixtures": ["fixtures/home/**"],
    }
    for key, value in overrides.items():
        if value is None:
            raw.pop(key, None)
        else:
            raw[key] = value
    return raw


def report(*journeys: dict[str, Any], path: str = "build/journeys.json") -> dict[str, Any]:
    return {"parser": "journey_perf", "path": path, "journeys": list(journeys) or [journey()]}


def hook(name: str = "journeys", **overrides: Any) -> dict[str, Any]:
    return {"name": name, "kind": "custom", "command": "python3 tools/probe.py", "optional": False,
            "report": report(), **overrides}


class TestJourneyContractSchema(unittest.TestCase):
    def test_a_valid_contract_round_trips_canonically(self) -> None:
        raw = journey(fixtures=["z/**", "a/*.json"], target_comparison=None,
                      workload={"description": "w", "scale": {"rows": 3, "cards": 2}},
                      ceiling={"value": 3000, "owner": "sidebar owner", "reason": "known slow path",
                               "review_by": "2027-01-31"}, production_slo="p99 < 1 s in prod")
        config = validate_report_config(report(raw), hook_kind="custom")
        canonical = config.to_dict()
        self.assertEqual(validate_report_config(canonical, hook_kind="custom"), config)
        self.assertEqual(validate_report_config(json.loads(json.dumps(canonical)), hook_kind="custom").to_dict(),
                         canonical)
        entry = canonical["journeys"][0]
        self.assertEqual(list(entry), sorted(entry))
        self.assertEqual((entry["target_comparison"], entry["target"], entry["fixtures"], entry["workload"]["scale"]),
                         ("le", 2000.0, ["a/*.json", "z/**"], {"cards": 2, "rows": 3}))
        self.assertEqual(entry["ceiling"], {"owner": "sidebar owner", "reason": "known slow path",
                                            "review_by": "2027-01-31", "value": 3000.0})
        self.assertEqual(canonical["thresholds"], {})
        self.assertNotIn("proxy_of", validate_journey(journey(scope="end_to_end", proxy_of=None)).to_dict())

    def test_strict_lt_is_distinct_from_the_le_default(self) -> None:
        lt, le = (validate_report_config(report(journey(target_comparison=c)), hook_kind="custom").to_dict()
                  for c in ("lt", "le"))
        self.assertNotEqual(lt, le)
        self.assertEqual(le, validate_report_config(report(journey(target_comparison=None)), hook_kind="custom")
                         .to_dict())

    def test_every_key_but_the_four_optional_ones_is_required(self) -> None:
        optional = {"proxy_of", "target_comparison", "production_slo", "ceiling"}
        for key in sorted(set(journey()) - optional):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_journey(journey(**{key: None}))
        for path in (("end_boundary", "signal"), ("workload", "scale"), ("samples", "timeout_ms"),
                     ("samples", "warmup")):
            raw = journey()
            del raw[path[0]][path[1]]
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_journey(raw)

    def test_malformed_or_ambiguous_contracts_fail_closed(self) -> None:
        ceiling = {"value": 3000, "owner": "o", "reason": "r", "review_by": "2027-01-31"}
        bad: dict[str, dict[str, Any]] = {
            "unknown key": {"extra": 1}, "proxy without proxy_of": {"proxy_of": None},
            "end_to_end with proxy_of": {"scope": "end_to_end"},
            "end_to_end simulated": {"scope": "end_to_end", "proxy_of": None, "provider": "simulated"},
            "unknown target_comparison": {"target_comparison": "lte"}, "unknown statistic": {"statistic": "p75"},
            "unknown scope": {"scope": "e2e"}, "unknown phase": {"phase": "done"}, "unknown cache": {"cache": "hot"},
            "metric other than latency": {"metric": "throughput"}, "unit other than ms": {"unit": "s"},
            "zero target": {"target": 0}, "negative target": {"target": -1}, "bool target": {"target": True},
            "string target": {"target": "2000"}, "nan target": {"target": float("nan")},
            "infinite target": {"target": float("inf")}, "overflowing target": {"target": 10**400},
            "ceiling equal to target": {"ceiling": {**ceiling, "value": 2000}},
            "ceiling below target": {"ceiling": {**ceiling, "value": 10}},
            "malformed review_by": {"ceiling": {**ceiling, "review_by": "2027-02-30"}},
            "loose review_by": {"ceiling": {**ceiling, "review_by": "2027-1-31"}},
            "unknown ceiling key": {"ceiling": {**ceiling, "renew": True}},
            "bad id": {"id": "App Open"}, "padded trigger": {"trigger": " opens "},
            "multi-line environment": {"environment": "a\nb"}, "empty trigger": {"trigger": ""},
            "bad signal": {"end_boundary": {"description": "d", "signal": "Rows Rendered"}},
            "zero concurrency": {"concurrency": 0}, "float concurrency": {"concurrency": 1.0},
            "bool concurrency": {"concurrency": True},
            "empty scale": {"workload": {"description": "w", "scale": {}}},
            "zero scale": {"workload": {"description": "w", "scale": {"rows": 0}}},
            "zero timeout": {"samples": {"min": 5, "warmup": 0, "max_failures": 0, "timeout_ms": 0}},
            "negative warmup": {"samples": {"min": 5, "warmup": -1, "max_failures": 0, "timeout_ms": 1}},
            "absolute probe": {"probe": "/tmp/probe.py"}, "dotdot probe": {"probe": "tools/../probe.py"},
            "git probe": {"probe": ".git/hooks/probe"}, "glob probe": {"probe": "tools/*.py"},
            "directory probe": {"probe": "tools/"}, "absolute fixture": {"fixtures": ["/etc/**"]},
            "duplicate fixture": {"fixtures": ["a/**", "a/**"]}, "git fixture": {"fixtures": [".git/**"]},
            "fixtures not a list": {"fixtures": "a/**"},
        }
        for why, overrides in bad.items():
            with self.subTest(why), self.assertRaises(ValueError):
                validate_journey(journey(**overrides))

    def test_percentiles_need_enough_samples_to_differ_from_the_maximum(self) -> None:
        self.assertEqual(dict(MIN_SAMPLES_FOR), {"p50": 2, "p90": 10, "p95": 20, "p99": 100, "max": 1})
        for statistic, least in MIN_SAMPLES_FOR.items():
            with self.subTest(statistic=statistic):
                ok = journey(statistic=statistic, samples={"min": least, "warmup": 0, "max_failures": 0,
                                                           "timeout_ms": 5})
                self.assertEqual(validate_journey(ok).samples_min, least)
                if least > 1:
                    with self.assertRaises(ValueError):
                        validate_journey(journey(statistic=statistic, samples={**ok["samples"], "min": least - 1}))

    def test_journey_lists_are_bounded_and_ids_unique(self) -> None:
        with self.assertRaises(ValueError):
            validate_journeys([])
        with self.assertRaises(ValueError):
            validate_journeys([journey(), journey()])
        with self.assertRaises(ValueError):
            validate_journeys([journey(id=f"j{i}") for i in range(33)])
        self.assertEqual([j.id for j in validate_journeys([journey(id="b"), journey(id="a")])], ["a", "b"])

    def test_journeys_belong_to_journey_perf_only_and_journey_perf_requires_them(self) -> None:
        with self.assertRaises(ValueError):
            validate_report_config({"parser": "journey_perf", "path": "build/j.json"}, hook_kind="custom")
        with self.assertRaises(ValueError):
            validate_report_config({"parser": "junit", "path": "b/j.xml", "journeys": [journey()]}, hook_kind="custom")
        for kind in ("o11y_check", "property_test", "static_check"):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                validate_report_config(report(), hook_kind=kind)
        with self.assertRaises(ValueError):
            validate_report_config({**report(), "thresholds": {"max_p95_ms": 1}}, hook_kind="custom")

    def test_the_documented_contract_example_validates(self) -> None:
        text = (PLUGIN_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
        section = text.split("#### Contract schema", 1)[1].split("\n### ", 1)[0]
        blocks = section.split("```json\n")[1:]
        self.assertEqual(len(blocks), 1)
        contract = validate_journey(json.loads(blocks[0].split("```", 1)[0]))
        self.assertEqual((contract.statistic, contract.target, contract.target_comparison), ("max", 2000.0, "lt"))

    def test_legacy_reports_never_opt_in(self) -> None:
        for raw, kind in (({"parser": "junit", "path": "b/j.xml"}, "custom"),
                          ({"parser": "otel_traces", "path": "b/t.json"}, "o11y_check")):
            with self.subTest(parser=raw["parser"]):
                config = validate_report_config(raw, hook_kind=kind)
                self.assertEqual((config.journeys, "journeys" in config.to_dict()), ((), False))


class TestJourneyHookRules(unittest.TestCase):
    def test_a_journey_hook_must_be_required(self) -> None:
        self.assertEqual(hs.validate_hooks([hook()])[0]["report"]["journeys"][0]["id"], "app.cold-open")
        with self.assertRaisesRegex(ValueError, "must be required"):
            hs.validate_hooks([hook(optional=True)])

    def test_journey_ids_are_unique_across_the_manifest(self) -> None:
        other = hook("other", report=report(journey(), path="build/other.json"))
        with self.assertRaisesRegex(ValueError, "both declare journey 'app.cold-open'"):
            hs.validate_hooks([hook(), other])
        renamed = hook("other", report=report(journey(id="app.warm-open"), path="build/other.json"))
        self.assertEqual(len(hs.validate_hooks([hook(), renamed])), 2)

    def test_pathological_fixture_globs_fail_closed(self) -> None:
        with self.assertRaisesRegex(ValueError, "wildcards"):
            hs.validate_hooks([hook(report=report(journey(fixtures=["/".join(["*"] * 40)])))])

    def test_journey_perf_needs_a_schema_v4_manifest(self) -> None:
        phases = {key: [] for key in ("launch", "doctor", "drive", "evidence", "cleanup")}
        manifest = {"schema_version": 4, "phases": phases, "feature_map": [], "hooks": [hook()]}
        self.assertEqual(hs.validate_manifest(manifest), [])
        want = "hooks[0].report parser 'journey_perf' requires a schema_version 4 harness.json"
        self.assertIn(f"harness.json {want}", hs.validate_manifest({**manifest, "schema_version": 3}))
        self.assertIn(want, hs.hook_report_version_errors(None, [hook()]))


HEAD = "c" * 40
AS_OF = date(2027, 1, 10)


def entry(durations: Any = (100.0,) * 5, *, signal: Any = "sidebar.rows", outcome: str = "success",
          **overrides: Any) -> dict[str, Any]:
    """An evidence journey echoing `journey()`'s conditions, one sample per duration (``signal=None`` omits it)."""
    sample: dict[str, Any] = {"outcome": outcome} if signal is None else {"outcome": outcome, "signal": signal}
    raw: dict[str, Any] = {"id": "app.cold-open", "scope": "proxy", "phase": "first_useful_result", "cache": "cold",
                           "concurrency": 1, "warmup": 1, "workload_scale": {"workstreams": 177},
                           "samples": [{**sample, "duration_ms": d} for d in durations]}
    return {**raw, **overrides}


def evidence_doc(*entries: dict[str, Any], head: str = HEAD) -> dict[str, Any]:
    return {"schema_version": 1, "head_sha": head, "journeys": list(entries) or [entry()]}


def evaluate(contract: dict[str, Any], *entries: dict[str, Any], head: Any = HEAD, as_of: date = AS_OF,
             evidence_head: str = HEAD) -> dict[str, Any]:
    parsed = parse_journey_evidence(json.dumps(evidence_doc(*entries, head=evidence_head)).encode())
    return evaluate_journeys([("journeys", validate_journey(contract))], parsed, as_of, head)


def codes(result: dict[str, Any]) -> list[list[str]]:
    return [[v["code"] for v in j["violations"]] for j in result["journeys"]]


class TestJourneyEvaluation(unittest.TestCase):
    def test_a_met_journey_reports_every_result_field(self) -> None:
        res = evaluate(journey(), entry([120.0, 80.5, 99.0, 1.0, 7.0]))
        self.assertEqual(res, {
            "ok": True, "as_of": "2027-01-10", "head_sha": HEAD, "claim": "ci_reproducibility", "target_misses": [],
            "uncontracted": [], "journeys": [{
                "id": "app.cold-open", "hook": "journeys", "verdict": "met", "statistic": "max", "value_ms": 120.0,
                "target_ms": 2000.0, "target_met": True, "ceiling_ms": None, "review_by": None, "successes": 5,
                "failures": 0, "violations": []}]})

    def test_strict_lt_fails_at_the_target_and_inclusive_le_passes(self) -> None:
        at_target = entry([2000.0] * 5)
        strict = evaluate(journey(), at_target)
        self.assertEqual((strict["ok"], strict["journeys"][0]["target_met"], codes(strict), strict["target_misses"]),
                         (False, False, [["target_missed"]], ["app.cold-open"]))
        self.assertIn("max 2000 ms is not < target 2000 ms", strict["journeys"][0]["violations"][0]["message"])
        inclusive = evaluate(journey(target_comparison="le"), at_target)
        self.assertEqual((inclusive["ok"], inclusive["journeys"][0]["verdict"], inclusive["target_misses"]),
                         (True, "met", []))
        above = evaluate(journey(target_comparison="le"), entry([2000.001] * 5))
        self.assertEqual((above["ok"], codes(above)), (False, [["target_missed"]]))

    def test_the_statistic_is_the_nearest_rank_of_successful_samples(self) -> None:
        values = [float(v) for v in range(100, 0, -1)]
        self.assertEqual([nearest_rank(values, s) for s in ("p50", "p90", "p95", "p99", "max")],
                         [50.0, 90.0, 95.0, 99.0, 100.0])
        self.assertEqual([nearest_rank([3.0, 1.0, 2.0], s) for s in ("p50", "max")], [2.0, 3.0])
        self.assertEqual((nearest_rank([7.0], "p99"), nearest_rank([], "p50")), (7.0, None))
        p90 = journey(statistic="p90", target=95, samples={"min": 10, "warmup": 1, "max_failures": 0,
                                                            "timeout_ms": 10000})
        res = evaluate(p90, entry([float(v) for v in range(10, 101, 10)]))
        self.assertEqual((res["journeys"][0]["value_ms"], res["ok"]), (90.0, True))

    def test_only_success_with_the_boundary_signal_within_the_timeout_counts(self) -> None:
        samples = entry([1.0] * 5)["samples"] + [
            {"outcome": "success", "duration_ms": 1.0, "signal": "sidebar.spinner"},
            {"outcome": "success", "duration_ms": 1.0},
            {"outcome": "failure", "duration_ms": 1.0, "signal": "sidebar.rows"},
            {"outcome": "timeout", "duration_ms": 1.0, "signal": "sidebar.rows"},
            {"outcome": "success", "duration_ms": 10000.001, "signal": "sidebar.rows"},
            {"outcome": "success", "duration_ms": 10000, "signal": "sidebar.rows"}]
        allowed = {"min": 5, "warmup": 1, "max_failures": 5, "timeout_ms": 10000}
        res = evaluate(journey(target=20000, samples=allowed), entry(samples=samples))
        self.assertEqual((res["ok"], res["journeys"][0]["successes"], res["journeys"][0]["failures"]), (True, 6, 5))
        self.assertEqual(res["journeys"][0]["value_ms"], 10000.0, "the over-timeout sample is excluded")
        strict = evaluate(journey(target=20000, samples={**allowed, "max_failures": 4}), entry(samples=samples))
        self.assertEqual(codes(strict), [["too_many_failures"]])
        self.assertIn("5 failed samples, more than max_failures 4", strict["journeys"][0]["violations"][0]["message"])

    def test_too_few_successes_fail_and_none_leaves_no_value(self) -> None:
        few = evaluate(journey(), entry([1.0] * 4))
        self.assertEqual((codes(few), few["journeys"][0]["value_ms"]), ([["insufficient_samples"]], 1.0))
        spinner = evaluate(journey(), entry([1.0] * 5, signal="sidebar.spinner"))
        self.assertEqual(codes(spinner), [["too_many_failures", "insufficient_samples"]])
        self.assertEqual((spinner["journeys"][0]["value_ms"], spinner["journeys"][0]["target_met"],
                          spinner["target_misses"]), (None, False, []))

    def test_a_miss_inside_an_active_ceiling_passes_but_is_still_a_target_miss(self) -> None:
        ceiling = {"value": 3000, "owner": "sidebar owner", "reason": "projection rewrite", "review_by": "2027-02-01"}
        within = evaluate(journey(ceiling=ceiling), entry([2500.0] * 5))
        j = within["journeys"][0]
        self.assertEqual((within["ok"], j["verdict"], j["target_met"], j["ceiling_ms"], j["review_by"],
                          within["target_misses"]), (True, "within_ceiling", False, 3000.0, "2027-02-01",
                                                      ["app.cold-open"]))
        over = evaluate(journey(ceiling=ceiling), entry([3000.0] * 5))
        self.assertEqual((over["ok"], codes(over)), (False, [["target_missed"]]))
        met = evaluate(journey(ceiling=ceiling), entry([10.0] * 5))
        self.assertEqual((met["journeys"][0]["verdict"], met["target_misses"]), ("met", []))

    def test_an_overdue_or_over_horizon_ceiling_fails_even_a_met_target(self) -> None:
        def ceiling(review_by: str) -> dict[str, Any]:
            return journey(ceiling={"value": 3000, "owner": "o", "reason": "r", "review_by": review_by})

        for review_by, want in (("2027-01-09", "ceiling_review_overdue"), ("2027-04-11", "ceiling_horizon_exceeded")):
            for durations in ([10.0] * 5, [2500.0] * 5):
                with self.subTest(review_by=review_by, durations=durations[0]):
                    res = evaluate(ceiling(review_by), entry(durations))
                    self.assertEqual((res["ok"], codes(res)[0][0]), (False, want))
                    if durations[0] > 2000:
                        self.assertEqual(codes(res), [[want, "target_missed"]])
        for review_by in ("2027-01-10", "2027-04-10"):
            with self.subTest(active=review_by):
                res = evaluate(ceiling(review_by), entry([2500.0] * 5))
                self.assertEqual(res["journeys"][0]["verdict"], "within_ceiling")

    def test_stale_evidence_fails_on_another_head_or_an_unresolvable_checkout(self) -> None:
        res = evaluate(journey(), entry(), evidence_head="d" * 40)
        self.assertEqual((res["ok"], codes(res)), (False, [["stale_evidence"]]))
        self.assertIn(f"evidence measured {'d' * 40}, not the checkout HEAD {HEAD}",
                      res["journeys"][0]["violations"][0]["message"])
        unresolvable = evaluate(journey(), entry(), head=None)
        self.assertEqual((unresolvable["head_sha"], codes(unresolvable)), (None, [["stale_evidence"]]))

    def test_invalid_missing_and_uncontracted_evidence(self) -> None:
        contracts = [("journeys", validate_journey(journey())), ("other", validate_journey(journey(id="b.warm")))]
        invalid = evaluate_journeys(contracts, "not json", AS_OF, HEAD)
        self.assertEqual((invalid["ok"], codes(invalid), invalid["journeys"][0]["violations"][0]["message"]),
                         (False, [["invalid_evidence"]] * 2, "invalid_evidence: not json"))
        parsed = parse_journey_evidence(json.dumps(evidence_doc(entry(), entry(id="zz.extra"))).encode())
        res = evaluate_journeys(contracts, parsed, AS_OF, HEAD)
        self.assertEqual(([(j["id"], j["hook"]) for j in res["journeys"]], codes(res), res["uncontracted"]),
                         ([("app.cold-open", "journeys"), ("b.warm", "other")], [[], ["missing_evidence"]],
                          ["zz.extra"]))
        self.assertFalse(res["ok"])

    def test_echoed_conditions_must_match_the_contract(self) -> None:
        for field, value in (("scope", "end_to_end"), ("phase", "completion"), ("cache", "warm"), ("concurrency", 2),
                             ("warmup", 0), ("workload_scale", {"workstreams": 176}),
                             ("workload_scale", {"workstreams": 177, "cards": 1})):
            with self.subTest(field=field, value=value):
                res = evaluate(journey(), entry(**{field: value}))
                self.assertEqual(codes(res), [["evidence_mismatch"]])
                self.assertTrue(res["journeys"][0]["violations"][0]["message"].endswith(f"in {field}"))

    def test_a_contracted_report_without_an_evaluation_fails_closed(self) -> None:
        config = validate_report_config(report(journey(), journey(id="app.warm-open")), hook_kind="custom")
        summary = ReportSummary("journey_perf", {"journeys": 2, "samples": 40}, (), 0)
        self.assertEqual(evaluate_report(config, summary)["violations"], [JOURNEYS_NOT_EVALUATED])
        evaluation = evaluate(journey(), entry([2000.0] * 5))
        self.assertEqual(evaluate_report(config, summary, journeys=evaluation)["violations"],
                         [evaluation["journeys"][0]["violations"][0]["message"]])


def _journey_repo(home: Path, hooks: list[dict[str, Any]]) -> Path:
    """A committed schema-v4 Harness (never approved) plus ``tools/probe.py``."""
    from factonio.harness import bootstrap_verify_harness

    repo = _make_repo(home)
    (repo / "tools").mkdir()
    (repo / "tools" / "probe.py").write_text("print('probe')\n", encoding="utf-8")
    res = bootstrap_verify_harness(str(repo), hooks=hooks)
    assert res["written"], res
    _commit_all(repo, "journey harness")
    return repo


class TestJourneyCheckAndListing(unittest.TestCase):
    def test_check_rejects_a_probe_that_is_not_a_regular_checkout_file(self) -> None:
        from factonio.harness import check_harness

        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [hook()])
            self.assertEqual(check_harness(str(repo))["manifest_errors"], [])
            want = "hook 'journeys' journey 'app.cold-open' probe 'tools/probe.py' is not a regular, non-symlink file"
            (home / "outside.py").write_text("x\n", encoding="utf-8")
            for why, swap in (("missing", lambda p: None), ("symlink", lambda p: p.symlink_to(home / "outside.py")),
                              ("directory", lambda p: p.mkdir())):
                with self.subTest(why):
                    probe = repo / "tools" / "probe.py"
                    if probe.is_dir() and not probe.is_symlink():
                        probe.rmdir()
                    elif os.path.lexists(probe):
                        probe.unlink()
                    swap(probe)
                    code, out, _ = run("harness", "check", str(repo), "--json")
                    payload = json.loads(out)
                    self.assertEqual(code, 1)
                    self.assertTrue(any(want in e for e in payload["manifest_errors"]), payload["manifest_errors"])
            (repo / "tools" / "probe.py").rmdir()
            os.symlink("../api", repo / "tools" / "linkdir")
            relinked = hook(report=report(journey(probe="tools/linkdir/server.py")))
            from factonio.harness.check import journey_probe_errors
            self.assertEqual(len(journey_probe_errors(repo, [relinked])), 1)

    def test_journeys_lists_contracts_read_only_without_approval(self) -> None:
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [hook(), {"name": "lint", "kind": "static_check", "command": "true"}])
            before = sorted((str(p), p.stat().st_mtime_ns) for p in home.rglob("*") if not p.is_symlink())
            code, out, _ = run("harness", "journeys", str(repo), "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"], payload["errors"]), (0, True, []))
            want = {"hook": "journeys", **validate_report_config(report(), hook_kind="custom").to_dict()["journeys"][0]}
            self.assertEqual(payload["journeys"], [want])
            self.assertEqual(sorted((str(p), p.stat().st_mtime_ns) for p in home.rglob("*") if not p.is_symlink()),
                             before, "harness journeys wrote nothing")
            code, text, _ = run("harness", "journeys", str(repo))
            self.assertEqual(code, 0)
            self.assertIn("app.cold-open [journeys]: max < 2000 ms (proxy, first_useful_result, cold, signal "
                          "sidebar.rows)", text)

    def test_journeys_is_empty_without_contracts_and_fails_on_an_invalid_harness(self) -> None:
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [{"name": "lint", "kind": "static_check", "command": "true"}])
            code, out, _ = run("harness", "journeys", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["journeys"], json.loads(out)["ok"]), (0, [], True))
            manifest_path = repo / ".factonio" / "harness.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            broken = copy.deepcopy(manifest)
            broken["hooks"].append(hook(optional=True))
            manifest_path.write_text(json.dumps(broken), encoding="utf-8")
            code, out, _ = run("harness", "journeys", str(repo), "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"], payload["journeys"]), (1, False, []))
            self.assertTrue(any("must be required" in e for e in payload["errors"]), payload["errors"])
            (repo / ".factonio" / "verify.md").unlink()
            manifest_path.unlink()
            code, out, _ = run("harness", "journeys", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))

    def test_text_listing_keeps_every_declared_bound_exactly(self) -> None:
        run = harness_cli()
        precise = journey(target=2000.001, ceiling={"value": 2500.0000125, "owner": "sidebar owner",
                                                    "reason": "projection rewrite", "review_by": "2027-01-01"})
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [hook(report=report(precise))])
            code, text, _ = run("harness", "journeys", str(repo))
            self.assertEqual(code, 0, text)
            self.assertIn("max < 2000.001 ms (", text)
            self.assertIn("ceiling 2500.0000125 ms until 2027-01-01", text)


def _head(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                          check=True).stdout.strip()


class TestJourneyEvidenceCli(unittest.TestCase):
    def test_evidence_without_any_journey_contract_fails_with_a_json_error(self) -> None:
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [{"name": "lint", "kind": "static_check", "command": "true"}])
            for argv in (("harness", "journeys", str(repo), "--evidence", "build/journeys.json", "--json"),
                         ("harness", "journeys", "--evidence", "build/journeys.json", str(repo), "--json")):
                with self.subTest(argv=argv):
                    code, out, _ = run(*argv)
                    payload = json.loads(out)
                    self.assertEqual((code, payload["ok"], payload["journeys"]), (1, False, []))
                    self.assertIn("no journey contract is declared", payload["error"])
                    self.assertEqual(payload["errors"], [payload["error"]])
            code, text, _ = run("harness", "journeys", str(repo), "--evidence", "build/journeys.json")
            self.assertEqual(code, 1)
            self.assertIn("no journey contract is declared", text)
            code, out, _ = run("harness", "check", str(repo), "--evidence", "build/journeys.json", "--json")
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))

    def test_evidence_is_evaluated_on_the_checkout_head_without_running_anything(self) -> None:
        run = harness_cli()
        review_by = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
        ceiling = {"value": 3000, "owner": "o", "reason": "r", "review_by": review_by}
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [hook(report=report(journey(id="app.warm"), journey()))])
            path, head = home / "evidence.json", _head(repo)
            before = sorted((str(p), p.stat().st_mtime_ns) for p in repo.rglob("*"))

            def evaluate_cli(*entries: dict[str, Any], evidence_head: str = head) -> tuple[int, dict[str, Any], str]:
                path.write_text(json.dumps(evidence_doc(*entries, head=evidence_head)), encoding="utf-8")
                code, out, _ = run("harness", "journeys", str(repo), "--evidence", str(path), "--json")
                return code, json.loads(out), run("harness", "journeys", str(repo), "--evidence", str(path))[1]

            code, payload, text = evaluate_cli(entry(), entry(id="app.warm", durations=[1999.5] * 5))
            self.assertEqual((code, payload["ok"], payload["errors"], payload["head_sha"], payload["claim"]),
                             (0, True, [], head, "ci_reproducibility"))
            self.assertEqual([(j["id"], j["hook"], j["verdict"], j["value_ms"]) for j in payload["journeys"]],
                             [("app.cold-open", "journeys", "met", 100.0), ("app.warm", "journeys", "met", 1999.5)])
            self.assertIn("  journey app.warm: max 1999.5 ms vs target 2000 ms (met)\n", text)
            self.assertNotIn("target misses", text)
            code, payload, text = evaluate_cli(entry(), entry(id="app.warm", durations=[2000] * 5))
            self.assertEqual((code, payload["ok"], payload["target_misses"]), (1, False, ["app.warm"]))
            self.assertEqual(payload["errors"], ["target_missed: journey `app.warm` max 2000 ms is not < target "
                                                 "2000 ms"])
            self.assertIn("journey app.warm: max 2000 ms vs target 2000 ms (failed)", text)
            self.assertIn("  target misses: app.warm\n", text)
            code, payload, _ = evaluate_cli(entry(), entry(id="app.warm"), evidence_head="d" * 40)
            self.assertEqual((code, [j["violations"][0]["code"] for j in payload["journeys"]]),
                             (1, ["stale_evidence"] * 2))
            code, payload, _ = evaluate_cli(entry())
            self.assertEqual((code, [[v["code"] for v in j["violations"]] for j in payload["journeys"]]),
                             (1, [[], ["missing_evidence"]]))
            self.assertEqual(sorted((str(p), p.stat().st_mtime_ns) for p in repo.rglob("*")), before)
            within = _journey_repo(home / "ceiling", [hook(report=report(journey(ceiling=ceiling)))])
            path.write_text(json.dumps(evidence_doc(entry([2500.0] * 5), head=_head(within))), encoding="utf-8")
            code, out, _ = run("harness", "journeys", str(within), "--evidence", str(path), "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["journeys"][0]["verdict"], payload["target_misses"]),
                             (0, "within_ceiling", ["app.cold-open"]))

    def test_unreadable_or_malformed_evidence_files_fail_closed(self) -> None:
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [hook()])
            good = home / "good.json"
            good.write_text(json.dumps(evidence_doc(head=_head(repo))), encoding="utf-8")
            (home / "link.json").symlink_to(good)
            (home / "dir.json").mkdir()
            (home / "bad.json").write_text("{not json", encoding="utf-8")
            (home / "dup.json").write_text(json.dumps(evidence_doc(entry(), entry(), head=_head(repo))),
                                           encoding="utf-8")
            with open(home / "huge.json", "wb") as fh:
                fh.truncate(16 * 1024 * 1024 + 1)
            code, out, _ = run("harness", "journeys", str(repo), "--evidence", str(good), "--json")
            self.assertEqual((code, json.loads(out)["ok"]), (0, True))
            for name in ("link.json", "dir.json", "bad.json", "dup.json", "huge.json", "absent.json"):
                with self.subTest(name=name):
                    code, out, _ = run("harness", "journeys", str(repo), "--evidence", str(home / name), "--json")
                    payload = json.loads(out)
                    self.assertEqual((code, payload["ok"]), (1, False))
                    self.assertEqual([v["code"] for v in payload["journeys"][0]["violations"]], ["invalid_evidence"])
                    self.assertEqual(payload["evidence"], str(home / name))

    def test_check_text_prints_one_line_per_journey_and_the_target_misses(self) -> None:
        from factonio.entrypoints.commands_harness import print_harness

        evaluation = evaluate(journey(), entry([2000.25] * 5))
        res = {"ok": False, "repo": "r", "mode": "hooks", "errors": [], "warnings": [], "hook_results": {"results": [
            {"name": "journeys", "ok": False, "exit_code": 0, "report": {"journeys": evaluation}},
            {"name": "lint", "ok": True, "exit_code": 0}]}}
        out = io.StringIO()
        with redirect_stdout(out):
            print_harness("check", res)
        self.assertEqual(out.getvalue().splitlines()[1:], [
            "  Hooks: [FAIL] journeys (exit 0)", "    journey app.cold-open: max 2000.25 ms vs target 2000 ms (failed)",
            "    target misses: app.cold-open", "  Hooks: [OK  ] lint (exit 0)"])


class TestJourneyCompatibility(unittest.TestCase):
    def test_check_and_audit_always_report_an_empty_loosened_journeys_list(self) -> None:
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _journey_repo(home, [{"name": "lint", "kind": "static_check", "command": "true"}])
            for argv in (("check", str(repo)), ("check", str(repo), "--base", "HEAD"), ("audit", str(repo)),
                         ("audit", str(repo), "--base", "HEAD")):
                with self.subTest(argv=argv):
                    code, out, _ = run("harness", *argv, "--json")
                    gate = json.loads(out)["gate_loosening"]
                    self.assertEqual((code, gate["loosened"], gate["loosened_journeys"]), (0, False, []))


GUIDE = PLUGIN_ROOT / "docs" / "journey-contracts.md"


def _guide_hooks() -> dict[str, dict[str, Any]]:
    """Every ```json block of the journey-contracts guide, each a hook object, keyed by hook name."""
    blocks = GUIDE.read_text(encoding="utf-8").split("```json\n")[1:]
    hooks = [json.loads(block.split("```", 1)[0]) for block in blocks]
    return {h["name"]: h for h in hooks}


class TestJourneyGuideExamples(unittest.TestCase):
    def test_every_guide_example_is_a_valid_journey_hook_and_ids_stay_unique(self) -> None:
        hooks = _guide_hooks()
        self.assertEqual(sorted(hooks), ["journeys-chat", "journeys-cold-sidebar", "journeys-orders"])
        normalized = hs.validate_hooks(list(hooks.values()))
        self.assertEqual([h["report"]["parser"] for h in normalized], ["journey_perf"] * 3)

    def test_trading_and_chat_examples_label_simulated_providers_as_proxies(self) -> None:
        hooks = _guide_hooks()
        (order,) = validate_journeys(hooks["journeys-orders"]["report"]["journeys"])
        self.assertEqual((order.scope, order.provider, order.statistic, order.cache), ("proxy", "simulated", "p99",
                                                                                         "warm"))
        self.assertGreaterEqual(order.samples_min, MIN_SAMPLES_FOR["p99"])
        chat = validate_journeys(hooks["journeys-chat"]["report"]["journeys"])
        self.assertEqual({c.phase: c.end_boundary_signal for c in chat},
                         {"first_useful_result": "chat.first-token", "completion": "chat.done"})
        self.assertTrue(all((c.scope, c.provider) == ("proxy", "simulated") and c.production_slo for c in chat))

    def test_the_sidebar_example_is_the_documented_strict_three_second_max_on_every_journey(self) -> None:
        sidebar = _guide_hooks()["journeys-cold-sidebar"]
        example = json.loads((GUIDE.parent / "examples" / "journey-contracts" / "factonio-cold-sidebar.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(sidebar, example)
        contracts = validate_journeys(sidebar["report"]["journeys"])
        self.assertEqual({(c.statistic, c.target, c.target_comparison, c.ceiling) for c in contracts},
                         {("max", 3000.0, "lt", None)})
        self.assertEqual(sorted((c.id, c.concurrency) for c in contracts),
                         [("factonio.sidebar.cold.complete", 1), ("factonio.sidebar.cold.concurrent-batch", 8),
                          ("factonio.sidebar.cold.first-useful", 1)])

    def test_the_guide_obeys_the_repository_prose_rules(self) -> None:
        sys.path.insert(0, str(PLUGIN_ROOT / "tools"))
        try:
            import check_repo_integrity as integrity
        finally:
            sys.path.pop(0)
        self.assertEqual(integrity.prose_findings(GUIDE.read_text(encoding="utf-8"), "docs/journey-contracts.md"), [])


if __name__ == "__main__":
    unittest.main()
