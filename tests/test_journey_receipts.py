"""Exact-head journey evidence on Mechanical Verification receipts (Unit ``journey-receipt-freshness``).

The pure receipt projection and freshness rule (`harness.journey_receipt`), the receipt the orchestrator logs,
receipt reuse bound to the host UTC day and the resolved base commit (real git, a real ``journey_perf`` hook), and
landing (`land_change` local path, `merge_pr` forge path) refusing a stale journey receipt. Legacy receipts without
journey hooks are byte-identical and never judged.
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import journey_receipt as jr  # noqa: E402
from tests._harness_fixtures import (  # noqa: E402
    _commit_all, _git, _make_repo, _write, approve_test_repo, start_approval_stub)
from tests._mechanical_verify import SHA, WORKSTREAM, _receipt, _register_repo  # noqa: E402
from tests import test_merge_method_and_ask_defaults as ask_suite  # noqa: E402

setUpModule = start_approval_stub

BASE = "b" * 40
TODAY = date(2026, 12, 12)


def _journey(jid: str, **over: Any) -> dict[str, Any]:
    """One `journey_eval.evaluate_journeys` journey (a met ``max`` target) with violation text the receipt drops."""
    out = {"id": jid, "hook": "journeys", "verdict": "met", "statistic": "max", "value_ms": 5.0, "target_ms": 2000,
           "target_met": True, "ceiling_ms": None, "review_by": None, "successes": 5, "failures": 0,
           "violations": [{"code": "x", "message": "x: /home/someone/private"}]}
    out.update(over)
    return out


def _hook_result(*journeys: dict[str, Any], as_of: str = TODAY.isoformat(), name: str = "journeys",
                 ok: bool = True) -> dict[str, Any]:
    evaluation = {"as_of": as_of, "head_sha": SHA, "claim": "ci_reproducibility", "journeys": list(journeys),
                  "target_misses": [], "uncontracted": ["extra"]}
    return {"name": name, "kind": "custom", "optional": False, "ok": ok, "stdout": "", "stderr": "",
            "report": {"ok": ok, "errors": [], "journeys": evaluation}}


def _fields(*hooks: dict[str, Any], base: str = BASE) -> dict[str, Any]:
    return jr.journey_receipt_fields(list(hooks), base)


def _journey_receipt(fields: Optional[dict[str, Any]] = None, **over: Any) -> dict[str, Any]:
    """A passing schema-v1 receipt plus journey ``fields`` (default: one met journey) via the orchestrator's merge."""
    from factonio.orchestrator.mechanical_verify import with_journey_fields

    receipt = _receipt(**over)
    return with_journey_fields(receipt, _fields(_hook_result(_journey("app.cold"))) if fields is None else fields)


class TestJourneyReceiptFields(unittest.TestCase):
    def test_results_keep_the_public_verdict_fields_only_sorted_by_id(self):
        within = _journey("b.warm", verdict="within_ceiling", value_ms=2500.0, target_met=False, ceiling_ms=3000,
                          review_by="2027-01-10")
        failed = _journey("a.cold", verdict="failed", value_ms=None, target_met=False, successes=0, failures=5)
        out = _fields(_hook_result(within), _hook_result(failed, name="other", ok=False), base=BASE.upper())
        self.assertEqual([r["id"] for r in out["journey_results"]], ["a.cold", "b.warm"])
        self.assertEqual(set(out["journey_results"][0]), set(jr.JOURNEY_RESULT_KEYS))
        self.assertNotIn("violations", json.dumps(out))
        self.assertNotIn("private", json.dumps(out))
        self.assertEqual(out["journey_results"][1], {k: within[k] for k in jr.JOURNEY_RESULT_KEYS})
        self.assertEqual((out["target_misses"], out["journey_as_of"], out["journey_valid_through"],
                          out["journey_base_sha"]), (["b.warm"], "2026-12-12", "2027-01-10", BASE))
        self.assertEqual(list(out), ["journey_results", "target_misses", "journey_as_of", "journey_valid_through",
                                     "journey_base_sha"])

    def test_valid_through_is_the_earliest_active_review_by_and_absent_without_one(self):
        def ceiling(jid: str, review_by: str) -> dict[str, Any]:
            return _journey(jid, ceiling_ms=3000, review_by=review_by)

        out = _fields(_hook_result(ceiling("a", "2027-02-01"), ceiling("b", "2026-12-20"), ceiling("c", "2026-12-01")))
        self.assertEqual(out["journey_valid_through"], "2026-12-20")  # the overdue 2026-12-01 ceiling is not active
        self.assertEqual(_fields(_hook_result(ceiling("a", "2026-12-12")))["journey_valid_through"], "2026-12-12")
        self.assertNotIn("journey_valid_through", _fields(_hook_result(_journey("a"))))
        self.assertNotIn("journey_valid_through", _fields(_hook_result(ceiling("a", "2026-11-30"))))

    def test_as_of_is_the_earliest_evaluation_day_and_an_invalid_day_fails_the_shape(self):
        out = _fields(_hook_result(_journey("a")), _hook_result(_journey("b"), as_of="2026-12-11", name="late"))
        self.assertEqual(out["journey_as_of"], "2026-12-11")
        bad = _fields(_hook_result(_journey("a"), as_of="12/12/2026"))
        self.assertIsNone(bad["journey_as_of"])
        self.assertIn("journey_as_of must be a YYYY-MM-DD date", jr.journey_receipt_shape_errors(bad))

    def test_no_evaluated_journey_hook_yields_no_fields(self):
        for results in (None, [], [{"name": "arch", "ok": True}], [{"name": "r", "report": {"ok": True}}],
                        [{"name": "r", "report": {"journeys": None}}], ["junk"]):
            with self.subTest(results=results):
                self.assertEqual(jr.journey_receipt_fields(results, BASE), {})

    def test_receipt_base_ref_follows_the_target_mode(self):
        self.assertEqual(jr.receipt_base_ref("local", "main"), "refs/heads/main")
        self.assertEqual(jr.receipt_base_ref("pr", "main"), "origin/main")


class TestJourneyReceiptShape(unittest.TestCase):
    def test_a_well_formed_receipt_and_a_legacy_receipt_have_no_errors(self):
        self.assertEqual(jr.journey_receipt_shape_errors(_fields(_hook_result(_journey("a")))), [])
        self.assertEqual(jr.journey_receipt_shape_errors({"head_sha": SHA}), [])
        self.assertFalse(jr.is_journey_receipt({"head_sha": SHA}))
        self.assertFalse(jr.is_journey_receipt(None))

    def test_every_malformed_or_inconsistent_field_fails_closed(self):
        good = _fields(_hook_result(_journey("a"), _journey("b", ceiling_ms=3000, review_by="2027-01-01")))

        def result(**over: Any) -> dict[str, Any]:
            out = copy.deepcopy(good)
            out["journey_results"][0].update(over)
            return out

        def top(**over: Any) -> dict[str, Any]:
            out = copy.deepcopy(good)
            for key, value in over.items():
                if value is ...:
                    out.pop(key)
                else:
                    out[key] = value
            return out

        extra = result()
        extra["journey_results"][0]["violations"] = []
        cases = {
            "results not a list": top(journey_results={}), "results missing": top(journey_results=...),
            "extra result key": extra, "result not an object": top(journey_results=["a"]),
            "empty id": result(id=""), "id not a string": result(id=1), "empty hook": result(hook=""),
            "unknown verdict": result(verdict="passed"), "unknown statistic": result(statistic="mean"),
            "negative value": result(value_ms=-1), "nan value": result(value_ms=float("nan")),
            "bool value": result(value_ms=True), "zero target": result(target_ms=0),
            "inf target": result(target_ms=float("inf")), "string target_met": result(target_met="yes"),
            "ceiling without review_by": result(ceiling_ms=3000), "review_by without ceiling": result(review_by="2027-01-01"),
            "malformed review_by": result(ceiling_ms=3000, review_by="2027-1-1"),
            "negative successes": result(successes=-1), "bool failures": result(failures=True),
            "float successes": result(successes=5.0),
            "met without the target": result(target_met=False),
            "within_ceiling without a ceiling": result(verdict="within_ceiling", target_met=False),
            "within_ceiling with the target met": result(verdict="within_ceiling", ceiling_ms=3000,
                                                         review_by="2027-01-01"),
            "target met without a value": result(value_ms=None, verdict="failed"),
            "duplicate ids": top(journey_results=[good["journey_results"][0]] * 2),
            "hidden target miss": {**_fields(_hook_result(_journey("a", verdict="failed", value_ms=2500.0,
                                                                  target_met=False))), "target_misses": []},
            "invented target miss": top(target_misses=["a"]),
            "target_misses missing": top(target_misses=...),
            "missing as_of": top(journey_as_of=...), "malformed as_of": top(journey_as_of="2026-13-01"),
            "valid_through dropped": top(journey_valid_through=...),
            "valid_through extended": top(journey_valid_through="2027-03-01"),
            "valid_through null": top(journey_valid_through=None),
            "missing base": top(journey_base_sha=...), "short base": top(journey_base_sha="abc123"),
            "oversized value": result(value_ms=10**400), "oversized target": result(target_ms=10**400),
            "oversized ceiling": result(ceiling_ms=10**400, review_by="2027-01-01"),
            "target met above the target": result(value_ms=2000.5),
            "target missed below the target": result(value_ms=1999.5, target_met=False, verdict="failed"),
            "within_ceiling without a value": result(verdict="within_ceiling", value_ms=None, target_met=False,
                                                     ceiling_ms=3000, review_by="2027-01-01"),
            "within_ceiling above the ceiling": result(verdict="within_ceiling", value_ms=3000.5, target_met=False,
                                                       ceiling_ms=3000, review_by="2027-01-01"),
            "met with an overdue ceiling": result(ceiling_ms=3000, review_by="2026-12-11"),
        }
        for label, receipt in cases.items():
            with self.subTest(label):
                self.assertTrue(jr.is_journey_receipt(receipt))
                self.assertNotEqual(jr.journey_receipt_shape_errors(receipt), [])
                self.assertNotEqual(jr.journey_receipt_errors(receipt, as_of=TODAY, base_sha=BASE), [])

    def test_a_value_equal_to_its_target_or_ceiling_is_consistent_under_lt_and_le(self):
        cases = {
            "le met": _journey("a", value_ms=2000),
            "lt missed": _journey("a", verdict="failed", value_ms=2000.0, target_met=False),
            "le within the ceiling": _journey("a", verdict="within_ceiling", value_ms=3000, target_met=False,
                                              ceiling_ms=3000, review_by="2027-01-01"),
            "lt beyond the ceiling": _journey("a", verdict="failed", value_ms=3000, target_met=False, ceiling_ms=3000,
                                              review_by="2027-01-01"),
            "review due today": _journey("a", ceiling_ms=3000, review_by=TODAY.isoformat()),
            "overdue and failed": _journey("a", verdict="failed", ceiling_ms=3000, review_by="2026-12-11"),
        }
        for label, journey in cases.items():
            with self.subTest(label):
                self.assertEqual(jr.journey_receipt_shape_errors(_fields(_hook_result(journey))), [])

    def test_contradictions_and_oversized_numbers_name_their_field_without_raising(self):
        def errors(**over: Any) -> list[str]:
            return jr.journey_receipt_shape_errors(_fields(_hook_result(_journey("a", **over))))

        self.assertEqual(errors(value_ms=2500.0), ["journey_results[0] has an invalid target_met"])
        self.assertEqual(errors(target_ms=10**400), ["journey_results[0] has an invalid target_ms"])
        self.assertEqual(errors(verdict="within_ceiling", value_ms=3500.0, target_met=False, ceiling_ms=3000,
                                review_by="2027-01-01"), ["journey_results[0] has an invalid verdict"])
        self.assertEqual(errors(ceiling_ms=3000, review_by="2026-12-11"),
                         ["journey_results[0] has a ceiling overdue on journey_as_of but is not failed"])
        for ceiling in (1000, 2000):  # a contract ceiling is always above its target
            self.assertEqual(errors(ceiling_ms=ceiling, review_by="2027-01-01"),
                             ["journey_results[0] has an invalid ceiling"])
        receipt = _fields(_hook_result(_journey("a")))
        receipt["journey_results"][0]["value_ms"] = 10**400
        self.assertEqual(jr.journey_receipt_errors(receipt, as_of=TODAY, base_sha=BASE),
                         ["journey_results[0] has an invalid value_ms"])

    def test_a_lone_journey_key_marks_a_journey_receipt_that_fails_closed(self):
        for key in jr.JOURNEY_RECEIPT_KEYS:
            with self.subTest(key=key):
                receipt = {key: None}
                self.assertTrue(jr.is_journey_receipt(receipt))
                self.assertNotEqual(jr.journey_receipt_errors(receipt, as_of=TODAY, base_sha=BASE), [])


class TestJourneyReceiptFreshness(unittest.TestCase):
    def _errors(self, receipt: dict[str, Any], *, as_of: date = TODAY, base: Optional[str] = BASE) -> list[str]:
        return jr.journey_receipt_errors(receipt, as_of=as_of, base_sha=base)

    def test_a_fresh_journey_receipt_and_a_legacy_receipt_pass(self):
        receipt = _fields(_hook_result(_journey("a", ceiling_ms=3000, review_by="2026-12-20")))
        self.assertEqual(self._errors(receipt), [])
        self.assertEqual(self._errors(receipt, base=BASE.upper(), as_of=date(2026, 12, 20)), [])
        legacy = {"head_sha": SHA}
        self.assertEqual(self._errors(legacy, base=None, as_of=date(2099, 1, 1)), [])

    def test_another_or_unresolvable_base_commit_is_stale(self):
        receipt = _fields(_hook_result(_journey("a")))
        self.assertEqual(self._errors(receipt, base="c" * 40),
                         ["stale journey evidence: measured against base bbbbbbbbbbbb, the base is now cccccccccccc"])
        for base in (None, "", "bbbb", BASE + " "):
            with self.subTest(base=base):
                self.assertEqual(self._errors(receipt, base=base),
                                 ["journey evidence cannot be bound: the base commit could not be resolved"])

    def test_a_ceiling_valid_through_yesterday_is_stale_and_a_dateless_receipt_never_expires(self):
        receipt = _fields(_hook_result(_journey("a", ceiling_ms=3000, review_by="2026-12-20")))
        self.assertEqual(self._errors(receipt, as_of=date(2026, 12, 21)),
                         ["stale journey evidence: a journey ceiling was valid through 2026-12-20, before today "
                          "2026-12-21"])
        self.assertEqual(self._errors(_fields(_hook_result(_journey("a"))), as_of=TODAY + timedelta(days=3650)), [])

    def test_a_day_change_alone_never_expires_and_a_ceiling_holds_through_its_review_by(self):
        next_day = TODAY + timedelta(days=1)
        self.assertEqual(self._errors(_fields(_hook_result(_journey("a"))), as_of=next_day), [])
        receipt = _fields(_hook_result(_journey("a", ceiling_ms=3000, review_by="2026-12-20")))
        for day in (next_day, date(2026, 12, 19), date(2026, 12, 20)):
            with self.subTest(day=day):
                self.assertEqual(self._errors(receipt, as_of=day), [])
        self.assertEqual(len(self._errors(receipt, as_of=date(2026, 12, 21))), 1)

    def test_evidence_from_a_later_day_and_a_failed_journey_fail_closed(self):
        receipt = _fields(_hook_result(_journey("a")))
        self.assertEqual(self._errors(receipt, as_of=TODAY - timedelta(days=1)),
                         ["journey evidence dated 2026-12-12 is later than today 2026-12-11"])
        failed = _fields(_hook_result(_journey("a"), _journey("z", verdict="failed", value_ms=None, target_met=False)))
        self.assertEqual(self._errors(failed), ["journey evidence failed for z"])


class TestJourneyReceiptBuild(unittest.TestCase):
    def test_legacy_receipts_stay_byte_identical(self):
        from factonio.orchestrator.mechanical_verify import with_journey_fields

        legacy = _receipt()
        before = json.dumps(legacy, sort_keys=False)
        self.assertIs(with_journey_fields(legacy, {"hook_results": [], "public_errors": []}), legacy)
        self.assertEqual(json.dumps(legacy, sort_keys=False), before)
        self.assertFalse(jr.is_journey_receipt(legacy))

    def test_a_journey_receipt_keeps_its_fields_and_still_validates_on_the_exact_head(self):
        from factonio.verification.formal import validate_mechanical_verify_receipt

        miss = _journey("app.cold", verdict="within_ceiling", value_ms=2500.0, target_met=False, ceiling_ms=3000,
                        review_by="2027-01-10")
        receipt = _journey_receipt(_fields(_hook_result(miss)))
        self.assertEqual((receipt["status"], receipt["ok"], receipt["target_misses"]), ("pass", True, ["app.cold"]))
        self.assertEqual(receipt["journey_results"][0]["verdict"], "within_ceiling")
        self.assertEqual(validate_mechanical_verify_receipt(receipt, target_mode="pr", head_sha=SHA, pr_number=7),
                         (True, []))
        self.assertFalse(validate_mechanical_verify_receipt(receipt, target_mode="pr", head_sha="c" * 40,
                                                            pr_number=7)[0])

    def test_a_malformed_journey_field_fails_the_receipt_closed(self):
        fields = _fields(_hook_result(_journey("app.cold")))
        fields["target_misses"] = ["app.cold"]
        receipt = _journey_receipt(fields)
        self.assertEqual((receipt["status"], receipt["ok"]), ("fail", False))
        self.assertIn("target_misses must list exactly the journeys whose computed value misses its target",
                      receipt["public_errors"])

    def test_journey_fields_are_barrier_scrubbed(self):
        from factonio.foundation.vocabulary import contains_holdout_reference

        receipt = _journey_receipt(_fields(_hook_result(_journey("holdout-probe"))))
        self.assertFalse(contains_holdout_reference(json.dumps(receipt)))
        self.assertEqual(receipt["status"], "pass")

    def test_distinct_redacted_journey_ids_stay_distinct_and_target_misses_follow_them(self):
        from factonio.foundation.vocabulary import contains_holdout_reference

        miss = _journey("holdout-probe2", verdict="within_ceiling", value_ms=2500.0, target_met=False,
                        ceiling_ms=3000, review_by="2027-01-10")
        receipt = _journey_receipt(_fields(_hook_result(_journey("holdout-probe"), miss, _journey("app.cold"))))
        self.assertEqual((receipt["status"], receipt["ok"]), ("pass", True), receipt["public_errors"])
        self.assertFalse(contains_holdout_reference(json.dumps(receipt)))
        self.assertEqual([r["id"] for r in receipt["journey_results"]], ["app.cold", "[redacted]-1", "[redacted]-2"])
        self.assertEqual(receipt["target_misses"], ["[redacted]-2"])
        self.assertEqual(jr.journey_receipt_errors(receipt, as_of=TODAY, base_sha=BASE), [])


# --- real git + a real `journey_perf` hook --------------------------------------------------------------------


def _probe_command(durations: str = "[5.0] * 5", *, commit: bool = False, then: str = "") -> list[str]:
    """A probe echoing its contracts from `FACTONIO_JOURNEY_CONTRACTS`, writing ``durations`` as successful samples
    bound to `FACTONIO_HEAD_SHA`; with ``commit`` it then commits, moving ``HEAD`` off the verified head, and it
    finally runs the Python statements ``then`` (e.g. rewriting a pinned file)."""
    code = ("import json, os; os.makedirs('out', exist_ok=True); "
            "c = json.loads(os.environ['FACTONIO_JOURNEY_CONTRACTS']); "
            "j = [{'id': x['id'], 'scope': x['scope'], 'phase': x['phase'], 'cache': x['cache'], "
            "'concurrency': x['concurrency'], 'warmup': x['samples']['warmup'], "
            "'workload_scale': x['workload']['scale'], 'samples': [{'outcome': 'success', 'duration_ms': d, "
            f"'signal': x['end_boundary']['signal']}} for d in {durations}]}} for x in c]; "
            "json.dump({'schema_version': 1, 'head_sha': os.environ['FACTONIO_HEAD_SHA'], 'journeys': j}, "
            "open('out/journeys.json', 'w'))")
    if commit:
        code += ("; import subprocess; subprocess.run(['git', '-c', 'user.name=p', '-c', 'user.email=p@example.com', "
                 "'-c', 'commit.gpgsign=false', 'commit', '-q', '--allow-empty', '-m', 'hook'], check=True)")
    return [sys.executable, "-c", f"{code}; {then}" if then else code]


def _journey_feature_repo(home: Path, *, review_by: Optional[str] = None, durations: str = "[5.0] * 5",
                          commit: bool = False, then: str = "") -> tuple[Path, str, str]:
    """``(repo, base_sha, head_sha)``: a schema-v4 Harness whose required ``journey_perf`` hook runs a real probe on
    ``main`` (pinning ``tools/probe.py`` and ``fixtures/home/**``), plus a ``feat`` branch; with ``review_by`` the
    journey carries a ceiling until that day."""
    from factonio.harness import bootstrap_verify_harness
    from tests.test_journey_contracts import hook, journey, report

    repo = _make_repo(home)
    _write(repo, "tools/probe.py", "print('probe')\n")
    _write(repo, "fixtures/home/a.json", "{}\n")
    ceiling = {"ceiling": {"value": 3000, "owner": "perf-team", "reason": "migration", "review_by": review_by}}
    contract = journey(**(ceiling if review_by else {}))
    res = bootstrap_verify_harness(str(repo), hooks=[hook(command=_probe_command(durations, commit=commit, then=then),
                                                          report=report(contract, path="out/journeys.json"))])
    assert res["written"], res
    base = _commit_all(repo, "journey harness")
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, "svc/core.py", "X = 1\n")
    head = _commit_all(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    return repo, base, head


class _RunnerSpy:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, repo_spec: str, **kw: Any) -> dict[str, Any]:
        from factonio.harness import run_mechanical_verify_local

        self.calls += 1
        return run_mechanical_verify_local(repo_spec, **kw)


def _corrupt_receipt_rows(repo_slug: str, workstream: str) -> None:
    """Newest-first receipt rows written out of band whose evidence names no Change: invalid JSON, nesting deeper
    than the decoder allows, invalid UTF-8 and a JSON non-object."""
    import sqlite3
    from contextlib import closing

    from factonio.foundation.vocabulary import MECHANICAL_VERIFY_DECISION
    from factonio.trail import trail_db_path

    bad: tuple[Any, ...] = ("{not-json", "[" * 200_000, b'{"repo": "\xff"}', '"text"')
    with closing(sqlite3.connect(trail_db_path())) as conn:
        for i, raw in enumerate(bad):
            value = "CAST(? AS TEXT)" if isinstance(raw, bytes) else "?"
            conn.execute("INSERT INTO decisions (id, ts, workstream, repo_slug, decision, evidence_json) "
                         f"VALUES (?, ?, ?, ?, ?, {value})",
                         (f"d_corrupt{i}", f"2999-01-01T00:00:0{i}Z", workstream, repo_slug,
                          MECHANICAL_VERIFY_DECISION, raw))
        conn.commit()


def _today() -> date:
    from factonio.orchestrator.mechanical_verify import utc_today

    return utc_today()


class TestJourneyReceiptReuse(unittest.TestCase):
    def _run(self, spy: _RunnerSpy, head: str) -> dict[str, Any]:
        from factonio.orchestrator import run_mechanical_verify

        return run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy)

    def test_receipt_records_journey_results_bound_to_the_base_and_reuse_follows_the_base_commit(self):
        with isolated_hermes_home() as home:
            repo, base, head = _journey_feature_repo(home)
            _register_repo(repo)
            spy = _RunnerSpy()
            before = _today()
            first = self._run(spy, head)
            receipt = first["receipt"]
            self.assertEqual((first["status"], first["reused"]), ("pass", False), first.get("public_errors"))
            self.assertIn(receipt["journey_as_of"], {before.isoformat(), _today().isoformat()})
            self.assertEqual([(r["id"], r["hook"], r["verdict"], r["value_ms"], r["successes"])
                              for r in receipt["journey_results"]], [("app.cold-open", "journeys", "met", 5.0, 5)])
            self.assertEqual((receipt["target_misses"], receipt["journey_base_sha"]), ([], base))
            self.assertNotIn("journey_valid_through", receipt)
            again = self._run(spy, head)
            self.assertEqual((again["reused"], again["decision_id"], spy.calls), (True, first["decision_id"], 1))
            _write(repo, "README.md", "moved base\n")
            moved = _commit_all(repo, "base moves")
            rerun = self._run(spy, head)
            self.assertEqual((rerun["reused"], spy.calls, rerun["receipt"]["journey_base_sha"]), (False, 2, moved))
            self.assertEqual(rerun["status"], "pass", rerun.get("public_errors"))
            from factonio.orchestrator import mechanical_verify as omv

            real = omv.git_ok

            def no_base(cwd: str, args: list[str]) -> Optional[str]:
                return None if args[-1] == "refs/heads/main^{commit}" else real(cwd, args)

            with mock.patch.object(omv, "git_ok", side_effect=no_base):
                unresolved = self._run(spy, head)
            self.assertEqual((unresolved["reused"], spy.calls), (False, 3))
            _corrupt_receipt_rows("acme-svc", WORKSTREAM)
            kept = self._run(spy, head)
            self.assertEqual((kept["reused"], kept["decision_id"], spy.calls), (True, unresolved["decision_id"], 3),
                             "unattributable rows never hide or replace the readable receipt")

    def test_a_receipt_past_its_ceiling_review_is_never_reused(self):
        with isolated_hermes_home() as home:
            review_by = (_today() + timedelta(days=10)).isoformat()
            repo, _, head = _journey_feature_repo(home, review_by=review_by)
            _register_repo(repo)
            spy = _RunnerSpy()
            first = self._run(spy, head)
            self.assertEqual((first["status"], first["receipt"]["journey_valid_through"]), ("pass", review_by))
            later = date.fromisoformat(review_by)  # the inclusive boundary itself, whatever the clock did meanwhile
            with mock.patch("factonio.orchestrator.mechanical_verify.utc_today", return_value=later):
                self.assertEqual((self._run(spy, head)["reused"], spy.calls), (True, 1))
            with mock.patch("factonio.orchestrator.mechanical_verify.utc_today", return_value=later + timedelta(days=1)):
                self.assertEqual((self._run(spy, head)["reused"], spy.calls), (False, 2))

    def test_a_numbered_change_reuses_only_against_the_live_forge_base_never_an_unfetched_ref(self):
        from factonio.orchestrator import mechanical_verify as omv

        with isolated_hermes_home() as home:
            seed = _make_repo(home, "seed")
            first = _git(seed, "rev-parse", "HEAD")
            origin = home / "origin.git"
            _git(home, "clone", "-q", "--bare", str(seed), str(origin))
            clone = home / "clone"
            _git(home, "clone", "-q", str(origin), str(clone))
            _write(seed, "README.md", "moved\n")
            moved = _commit_all(seed, "base moves")
            _git(seed, "push", "-q", str(origin), "main")  # the base fetch "failed": origin/main stays on `first`
            t = {"workstream": WORKSTREAM, "slug": "acme-sample", "target_mode": "pr", "head_sha": SHA, "pr": 7,
                 "branch": None, "base_branch": "main", "unit": None, "ci_required": False, "local": None,
                 "path": str(clone)}

            def reused(base_sha: str) -> bool:
                receipt = {**_journey_receipt(_fields(_hook_result(_journey("app.cold"), as_of=_today().isoformat()),
                                                      base=base_sha)), "unit": None}
                with mock.patch.object(omv, "find_mechanical_verify_receipt",
                                       return_value={"id": "d_1", "evidence": receipt}):
                    return omv.mv_reuse(t, None) is not None

            self.assertEqual((reused(first), reused(moved)), (False, True))
            self.assertEqual(_git(clone, "rev-parse", "origin/main"), first)  # read-only: no ref was updated

    def test_a_failing_journey_hook_records_its_results_and_target_misses(self):
        with isolated_hermes_home() as home:
            repo, _, head = _journey_feature_repo(home, durations="[2500.0] * 5")
            _register_repo(repo)
            res = self._run(_RunnerSpy(), head)
            receipt = res["receipt"]
            self.assertEqual((res["status"], receipt["target_misses"]), ("fail", ["app.cold-open"]))
            self.assertEqual([(r["verdict"], r["value_ms"], r["target_met"]) for r in receipt["journey_results"]],
                             [("failed", 2500.0, False)])
            self.assertEqual(res["verification_mode"], None)


    def test_a_loosened_journey_fails_before_evaluation_and_the_receipt_keeps_the_legacy_gate_shape(self):
        with isolated_hermes_home() as home:
            repo, _, _ = _journey_feature_repo(home)
            _git(repo, "checkout", "-q", "feat")
            path = repo / ".factonio/harness.json"
            path.write_text(path.read_text().replace('"target": 2000', '"target": 2500'))
            head = _commit_all(repo, "relax the target")
            _register_repo(repo)
            approve_test_repo("acme/svc")
            _git(repo, "checkout", "-q", "main")
            raw: list[dict[str, Any]] = []

            class Recorder(_RunnerSpy):
                def __call__(self, repo_spec: str, **kw: Any) -> dict[str, Any]:
                    raw.append(copy.deepcopy(super().__call__(repo_spec, **kw)))
                    return raw[-1]

            res = self._run(Recorder(), head)
            entry = {"hook": "journeys", "journey": "app.cold-open", "reason": "raises `target` from 2000 to 2500 ms"}
            self.assertEqual(raw[0]["gate_loosening"]["loosened_journeys"], [entry])
            receipt = res["receipt"]
            self.assertEqual((res["status"], receipt["gate_loosening"]["loosened"]), ("fail", True))
            self.assertEqual(set(receipt["gate_loosening"]), {"checked", "loosened", "findings"})
            self.assertTrue(any("journey 'app.cold-open'" in f for f in receipt["gate_loosening"]["findings"]))
            self.assertFalse(jr.is_journey_receipt(receipt))

class TestJourneyReceiptLanding(unittest.TestCase):
    """`land_change` (local path) and `merge_pr` (forge path) refuse a stale journey receipt at the landed head."""

    def _log(self, receipt: dict[str, Any]) -> None:
        from factonio.foundation.vocabulary import MECHANICAL_VERIFY_DECISION
        from factonio.trail import log_decision

        log_decision(MECHANICAL_VERIFY_DECISION, workstream="t-pub", repo_slug="local/app", phase="verify",
                     card_id="", actor="test", evidence=receipt, result=receipt["status"], why="receipt")

    def _local_receipt(self, sha: str, base_sha: str, **fields_over: Any) -> dict[str, Any]:
        fields = {**_fields(_hook_result(_journey("app.cold", **fields_over), as_of=_today().isoformat()),
                            base=base_sha)}
        return _journey_receipt(fields, target_mode="local", repo="local/app", head_sha=sha, pr_number=None,
                                branch="feat/x", base_branch="main", base_ref="refs/heads/main")

    def test_local_landing_refuses_a_stale_journey_receipt_and_lands_a_fresh_one(self):
        from factonio.repos import add_repo, land_change
        from tests._repo_fixtures import _commit, _git_env, seed_local_verification
        from tests.test_local_and_ghes_repos import _local_git, _NoGh

        with isolated_hermes_home() as home:
            repo = _local_git(home, branch="main")
            with _git_env():
                _git(repo, "checkout", "-q", "-b", "feat/x")
                sha = _commit(repo, {"x.txt": "x\n"}, "feat")
                _git(repo, "checkout", "-q", "main")
            add_repo("local/app", local_path=str(repo))
            seed_local_verification("local/app", "feat/x", sha, "main")
            base = _git(repo, "rev-parse", "refs/heads/main").strip()

            def land() -> dict[str, Any]:
                with mock.patch("factonio.repos._run_gh", _NoGh()), _git_env():
                    return land_change("local-app", "feat/x", expected_head_sha=sha, delete_branch=False,
                                       workstream="t-pub")

            self._log(self._local_receipt(sha, "c" * 40))
            stale = land()
            self.assertEqual((stale["merged"], stale["refused"]), (False, True), stale)
            self.assertIn("stale journey evidence: measured against base cccccccccccc", stale["error"])
            review_by = _today().isoformat()
            self._log(self._local_receipt(sha, base, ceiling_ms=3000, review_by=review_by))
            with mock.patch("factonio.repos.publish_verify.utc_today", return_value=_today() + timedelta(days=1)):
                expired = land()
            self.assertIn(f"a journey ceiling was valid through {review_by}", expired["error"])
            self.assertEqual(_git(repo, "rev-parse", "refs/heads/main").strip(), base)
            _corrupt_receipt_rows("local-app", "t-pub")
            self.assertIn(f"a journey ceiling was valid through {review_by}", expired["error"])
            landed = land()
            self.assertTrue(landed["merged"], landed)

    def test_the_forge_gate_judges_the_live_and_the_active_round_heads_before_any_countersign(self):
        from factonio.repos import publish_verify as pv

        other, seen = "c" * 40, []

        def rows(_repo: str, _change: Any, head: str, **_kw: Any) -> list[dict[str, Any]]:
            seen.append(head)
            return [{"id": "d_round", "evidence": _journey_receipt()}] if head == other else []

        with mock.patch.object(pv, "_latest_spawn_verify", return_value=(True, {"evidence": {"head_sha": other.upper()}})), \
                mock.patch.object(pv, "latest_mechanical_verify_receipts", side_effect=rows), \
                mock.patch.object(pv, "verify_state_outcome") as state:
            accepted, outcome = pv.verify_gate("acme/sample", 7, live_head=SHA, allow_patch_continuity=True, cwd=None,
                                               base_branch="main")
        self.assertEqual((seen, accepted, outcome.countersignable), ([SHA, other], None, False))
        with mock.patch.object(pv, "_latest_spawn_verify", return_value=(True, None)) as spawn, \
                mock.patch.object(pv, "latest_mechanical_verify_receipts", return_value=[]), \
                mock.patch.object(pv, "_read_verify_cards", return_value=[]):
            pv.verify_gate("acme/sample", 7, live_head=SHA, allow_patch_continuity=True, cwd=None, base_branch="main")
        self.assertEqual(spawn.call_count, 1, "the journey check and the verdict judge one round read")
        self.assertEqual(outcome.refusal, "Mechanical Verification receipt d_round cannot land: journey evidence "
                                          "cannot be bound: the base commit could not be resolved")
        state.assert_not_called()

    def test_a_trail_without_its_schema_holds_no_receipt_but_a_corrupt_one_is_unreadable(self):
        from factonio.trail import trail_db_path
        from factonio.trail.countersign import latest_mechanical_verify_receipts

        with isolated_hermes_home():
            db = trail_db_path()
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(b"")
            self.assertEqual(latest_mechanical_verify_receipts("acme/sample", 7, SHA), [])
            db.write_bytes(b"not a database" * 100)
            self.assertIsNone(latest_mechanical_verify_receipts("acme/sample", 7, SHA))

    def test_unreadable_receipts_refuse_a_journey_check(self):
        from factonio.repos.publish_verify import journey_receipt_refusal

        with mock.patch("factonio.repos.publish_verify.latest_mechanical_verify_receipts", return_value=None):
            self.assertEqual(journey_receipt_refusal("acme/sample", 7, [SHA], "main", None),
                             f"the Mechanical Verification receipts at {SHA} could not be read")
        with mock.patch("factonio.repos.publish_verify.latest_mechanical_verify_receipts", side_effect=ValueError):
            self.assertIsNotNone(journey_receipt_refusal("acme/sample", 7, [SHA], "main", None))
        with mock.patch("factonio.repos.publish_verify.latest_mechanical_verify_receipts") as rows:
            self.assertIsNone(journey_receipt_refusal("acme/sample", 7, ["abc", None], "main", None))
        rows.assert_not_called()


    def test_unattributable_rows_never_count_hide_or_block_and_attributable_invalid_evidence_refuses(self):
        """Owner decision d_c01ae145c58d: the journey check stays scoped to the landing Change."""
        from factonio.repos.publish_verify import journey_receipt_refusal
        from factonio.trail.countersign import latest_mechanical_verify_receipts

        with isolated_hermes_home():
            fields = _fields(_hook_result(_journey("app.cold"), as_of=_today().isoformat()))
            self._log(_journey_receipt(fields, repo="acme/sample", pr_number=7, head_sha=SHA))
            _corrupt_receipt_rows("acme/sample", "t-pub")
            rows = latest_mechanical_verify_receipts("acme/sample", 7, SHA) or []
            self.assertEqual([r["evidence"]["journey_base_sha"] for r in rows], [BASE], "the readable row stays latest")
            with mock.patch("factonio.repos.publish_verify._current_base_commit", return_value="c" * 40):
                stale = journey_receipt_refusal("acme/sample", 7, [SHA], "main", None)
            self.assertIn("stale journey evidence: measured against base bbbbbbbbbbbb", stale or "")
            self.assertEqual(latest_mechanical_verify_receipts("acme/sample", 8, SHA), [])
            self.assertIsNone(journey_receipt_refusal("acme/sample", 8, [SHA], "main", None))
            invalid = copy.deepcopy(fields)
            invalid["target_misses"] = ["app.cold"]
            self._log({**_journey_receipt(fields, repo="acme/sample", pr_number=7, head_sha=SHA), **invalid})
            with mock.patch("factonio.repos.publish_verify._current_base_commit", return_value=BASE):
                refused = journey_receipt_refusal("acme/sample", 7, [SHA], "main", None)
            self.assertIn("target_misses must list exactly", refused or "")

    def test_a_newer_receipt_without_journey_fields_never_hides_a_stale_journey_receipt(self):
        from factonio.repos.publish_verify import journey_receipt_refusal

        with isolated_hermes_home():
            fields = _fields(_hook_result(_journey("app.cold"), as_of=_today().isoformat()))
            self._log(_journey_receipt(fields, repo="acme/sample", pr_number=7, head_sha=SHA))
            blocked = _receipt(repo="acme/sample", pr_number=7, head_sha=SHA)  # a newer rerun without journey fields
            self._log({**blocked, "status": "fail", "ok": False})
            with mock.patch("factonio.repos.publish_verify._current_base_commit", return_value="c" * 40):
                refused = journey_receipt_refusal("acme/sample", 7, [SHA], "main", None)
            self.assertIn("stale journey evidence: measured against base bbbbbbbbbbbb", refused or "")

    def test_an_unusable_checkout_refuses_instead_of_raising(self):
        from factonio.repos import publish_verify as pv

        row = {"id": "d_mv", "evidence": _journey_receipt()}
        with mock.patch.object(pv, "latest_mechanical_verify_receipts", return_value=[row]), \
                mock.patch.object(pv, "verify_commit", side_effect=FileNotFoundError("gone")):
            refusal = pv.journey_receipt_refusal("acme/sample", "feat/x", [SHA], "main", Path("/nonexistent"))
        self.assertIn("the base commit could not be resolved", refusal or "")

    def test_a_numbered_change_lands_only_against_the_forge_base_not_an_unfetched_origin_ref(self):
        from factonio.repos import publish_verify as pv

        with isolated_hermes_home() as home:
            seed = _make_repo(home, "seed")
            first = _git(seed, "rev-parse", "HEAD")
            origin = home / "origin.git"
            _git(home, "clone", "-q", "--bare", str(seed), str(origin))
            clone = home / "clone"
            _git(home, "clone", "-q", str(origin), str(clone))
            _write(seed, "README.md", "moved\n")
            moved = _commit_all(seed, "base moves")
            _git(seed, "push", "-q", str(origin), "main")
            self.assertEqual(_git(clone, "rev-parse", "origin/main"), first)  # never fetched

            def refusal(base_sha: str) -> Optional[str]:
                row = {"id": "d_mv", "evidence": _journey_receipt(_fields(_hook_result(
                    _journey("app.cold"), as_of=_today().isoformat()), base=base_sha))}
                with mock.patch.object(pv, "latest_mechanical_verify_receipts", return_value=[row]):
                    return pv.journey_receipt_refusal("acme/sample", 7, [SHA], "main", clone)

            self.assertIn(f"measured against base {first[:12]}, the base is now {moved[:12]}", refusal(first) or "")
            self.assertIsNone(refusal(moved))
            self.assertEqual(_git(clone, "rev-parse", "origin/main"), first)  # read-only: no ref was updated
            _git(clone, "remote", "set-url", "origin", str(home / "gone.git"))
            self.assertIn("the base commit could not be resolved", refusal(moved) or "")


class TestJourneyReceiptMergePr(unittest.TestCase):
    """`merge_pr` on a repository registered without a checkout, so no base commit resolves."""

    setUp = ask_suite.TestMergePrMethod.setUp

    def test_merge_pr_refuses_a_journey_receipt_whose_base_cannot_be_resolved_but_not_a_legacy_one(self):
        from factonio.foundation.vocabulary import MECHANICAL_VERIFY_DECISION
        from factonio.repos import merge_pr
        from factonio.trail import log_decision
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import REPO, SHA as PR_SHA, FakeGh, _verify_card

        for kind in ("code", "behavior"):  # a receipt tracks the Change: its passing cards must be on the board
            _complete(_verify_card(kind), "pass")

        def merge(receipt: dict[str, Any]) -> tuple[dict[str, Any], FakeGh]:
            log_decision(MECHANICAL_VERIFY_DECISION, workstream="t-pr", repo_slug=REPO, phase="verify", card_id="",
                         actor="test", evidence=receipt, result=receipt["status"], why="receipt")
            gh = FakeGh()
            with mock.patch("factonio.repos._run_gh", gh):
                return merge_pr(REPO, 21, expected_head_sha=PR_SHA), gh

        legacy, gh = merge(_receipt(repo=REPO, pr_number=21, head_sha=PR_SHA))
        self.assertTrue(legacy["merged"], legacy)
        _corrupt_receipt_rows(REPO, "t-pr")
        legacy, gh = merge(_receipt(repo=REPO, pr_number=21, head_sha=PR_SHA))
        self.assertTrue(legacy["merged"], legacy)
        res, gh = merge(_journey_receipt(repo=REPO, pr_number=21, head_sha=PR_SHA))
        self.assertEqual((res["merged"], res.get("refused")), (False, True), res)
        self.assertIn("journey evidence cannot be bound: the base commit could not be resolved", res["error"])
        self.assertEqual([c for c in gh.calls if c[:2] == ["pr", "merge"]], [])


# --- owner acceptance of journey loosening (Unit ``journey-owner-acceptance``) -------------------------------

from factonio.harness import journey_acceptance as ja  # noqa: E402

HEAD = "c" * 40
ENTRY = {"hook": "journeys", "journey": "app.cold", "reason": "raises `target` from 2000 to 2500 ms"}


def _gate(*entries: dict[str, str], extra: tuple[str, ...] = (), base: str = BASE) -> dict[str, Any]:
    """A raw loosened gate whose findings are exactly the journey ``entries`` plus ``extra`` lines."""
    findings = [ja.journey_finding_text(e, base[:12]) for e in entries] + list(extra)
    return {"checked": True, "loosened": True, "base_commit": base, "loosened_journeys": list(entries),
            "findings": findings}


def _accepted(*entries: dict[str, str], base: str = BASE, head: str = HEAD) -> Optional[dict[str, Any]]:
    candidate = {"decision_id": "d_000000000001", "base_sha": base, "head_sha": head,
                 "findings_digest": ja.journey_findings_digest(list(entries) or [ENTRY])}
    return ja.accepted_digests([candidate], base_sha=base, head_sha=head)


class TestJourneyAcceptanceCore(unittest.TestCase):
    def test_the_digest_is_canonical_over_order_duplicates_and_the_barrier_projection(self):
        other = {**ENTRY, "reason": "changes its pinned `probe` / `fixtures` file(s) tools/probe.py"}
        digest = ja.journey_findings_digest([ENTRY, other])
        self.assertEqual(ja.journey_findings_digest([other, ENTRY, dict(ENTRY)]), digest)
        self.assertNotEqual(ja.journey_findings_digest([ENTRY]), digest)
        self.assertNotEqual(ja.journey_findings_digest([{**ENTRY, "hook": "other"}]), ja.journey_findings_digest([ENTRY]))
        for bad in ([], None, [{"hook": "h", "journey": "j"}], [{**ENTRY, "reason": ""}], [{**ENTRY, "hook": 1}], ["x"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ja.journey_findings_digest(bad)  # type: ignore[arg-type]

    def test_an_exact_match_accepts_and_keeps_the_findings(self):
        gate = _gate(ENTRY)
        out = ja.accept_journey_loosening(gate, _accepted(ENTRY), head_sha=HEAD)
        self.assertEqual((out["loosened"], out["findings"], out["loosened_journeys"]),
                         (False, gate["findings"], [ENTRY]))
        self.assertEqual(out[ja.ACCEPTED_KEY], {"decision_id": "d_000000000001",
                                                "findings_digest": ja.journey_findings_digest([ENTRY])})
        public = ja.accept_journey_loosening({k: v for k, v in gate.items() if k != "base_commit"}, _accepted(ENTRY),
                                             head_sha=HEAD)
        self.assertTrue(public["loosened"], "a gate without its base commit is never accepted")

    def test_mixed_unmatched_or_rebound_findings_fail_closed(self):
        other = {**ENTRY, "journey": "app.warm"}
        cases = {
            "a non-journey finding too": (_gate(ENTRY, extra=("Gate loosening: required hook 'lint' was removed",)),
                                          _accepted(ENTRY)),
            "another journey finding": (_gate(ENTRY, other), _accepted(ENTRY)),
            "fewer findings than accepted": (_gate(ENTRY), _accepted(ENTRY, other)),
            "another base": (_gate(ENTRY, base="e" * 40), _accepted(ENTRY)),
            "finding text against another base": (_gate(ENTRY, base="e" * 40) | {"base_commit": BASE},
                                                  _accepted(ENTRY)),
            "no acceptance": (_gate(ENTRY), None),
            "unchecked": (_gate(ENTRY) | {"checked": False}, _accepted(ENTRY)),
            "malformed journeys": (_gate(ENTRY) | {"loosened_journeys": [{"hook": "journeys"}]}, _accepted(ENTRY)),
            "a finding that is not text": (_gate(ENTRY) | {"findings": [{"x": 1}]}, _accepted(ENTRY)),
        }
        for label, (gate, accepted) in cases.items():
            with self.subTest(label):
                out = ja.accept_journey_loosening(gate, accepted, head_sha=HEAD)
                self.assertTrue(out["loosened"])
                self.assertNotIn(ja.ACCEPTED_KEY, out)
        candidate = {"decision_id": "d_1", "base_sha": BASE, "head_sha": HEAD, "findings_digest": "x"}
        self.assertIsNone(ja.accepted_digests([candidate], base_sha=BASE, head_sha="f" * 40))
        self.assertIsNone(ja.accepted_digests([candidate], base_sha="e" * 40, head_sha=HEAD))
        stale = ja.accept_journey_loosening({**_gate(ENTRY), ja.ACCEPTED_KEY: {"x": 1}}, None, head_sha=HEAD)
        self.assertNotIn(ja.ACCEPTED_KEY, stale)

    def test_the_acceptance_binds_the_checked_out_head(self):
        self.assertFalse(ja.accept_journey_loosening(_gate(ENTRY), _accepted(ENTRY), head_sha=HEAD.upper())["loosened"])
        for head in ("f" * 40, None, ""):
            with self.subTest(head=head):
                out = ja.accept_journey_loosening(_gate(ENTRY), _accepted(ENTRY), head_sha=head)
                self.assertEqual((out["loosened"], ja.ACCEPTED_KEY in out), (True, False))

    def test_only_paths_outside_the_harness_and_pinned_measurement_files_are_violations(self):
        from factonio.harness.schema import any_match

        changed = [".factonio/harness.json", ".factonio", "tools/probe.py", "fixtures/home/a.json", "svc/core.py",
                   ".factonio-evil/x", "fixtures/other.json"]
        self.assertEqual(ja.upgrade_path_violations(changed, ["tools/probe.py", "fixtures/home/**"], any_match),
                         [".factonio-evil/x", "fixtures/other.json", "svc/core.py"])

    def test_candidates_are_active_owner_rows_with_well_formed_evidence(self):
        from factonio.trail.loosening_acceptance import acceptance_candidate

        ev = ja.build_acceptance_evidence(repo="acme/svc", base_sha=BASE.upper(), head_sha=HEAD,
                                          loosened_journeys=[ENTRY, ENTRY], approval_digest="a" * 64)
        self.assertEqual((ev["base_sha"], ev["loosened_journeys"]), (BASE, [ENTRY]))
        row = {"id": "d_000000000001", "decision": "journey_contract_acceptance", "actor": "cli", "is_superseded": False,
               "evidence": ev}
        self.assertEqual(acceptance_candidate(row, repo="ACME/svc", head_sha=HEAD.upper()),
                         {"decision_id": "d_000000000001", "base_sha": BASE, "head_sha": HEAD,
                          "findings_digest": ev["findings_digest"]})
        for label, bad in {"agent actor": {**row, "actor": "worker"}, "superseded": {**row, "is_superseded": True},
                           "other decision": {**row, "decision": "note"},
                           "other repo": row | {"evidence": {**ev, "repo": "acme/other"}},
                           "bad digest": row | {"evidence": {**ev, "findings_digest": "x"}},
                           "bad schema": row | {"evidence": {**ev, "schema_version": 2}},
                           "short sha": row | {"evidence": {**ev, "base_sha": "b" * 12}}}.items():
            with self.subTest(label):
                self.assertIsNone(acceptance_candidate(bad, repo="acme/svc"))
        self.assertIsNone(acceptance_candidate(row, repo="acme/svc", head_sha="f" * 40))
        for bad_kw in ({"base_sha": "b" * 12}, {"approval_digest": "A" * 64}, {"loosened_journeys": []},
                       {"repo": "holdout/x"}):
            with self.subTest(bad_kw), self.assertRaises(ValueError):
                ja.build_acceptance_evidence(**{"repo": "acme/svc", "base_sha": BASE, "head_sha": HEAD,
                                                "loosened_journeys": [ENTRY], "approval_digest": "a" * 64, **bad_kw})

    def test_the_receipt_records_a_valid_acceptance_and_fails_unaccepted_findings_closed(self):
        accepted = {"decision_id": "d_000000000001", "findings_digest": "d" * 64}
        gate = {"checked": True, "loosened": False, "findings": ["Gate loosening: journey x"]}
        ok = _receipt(gate_loosening=gate)
        self.assertEqual(ja.with_journey_acceptance(ok, {"gate_loosening": {**gate, ja.ACCEPTED_KEY: accepted}}),
                         {**ok, ja.ACCEPTED_KEY: accepted})
        self.assertEqual(set(ok["gate_loosening"]), {"checked", "loosened", "findings"})
        for fields in ({}, {"gate_loosening": {**gate, ja.ACCEPTED_KEY: {**accepted, "extra": 1}}},
                       {ja.ACCEPTED_KEY: {**accepted, "decision_id": "note"}}):
            with self.subTest(fields=fields):
                bad = ja.with_journey_acceptance(_receipt(gate_loosening=gate), fields)
                self.assertEqual((bad["status"], bad["ok"]), ("fail", False))
                self.assertIn(ja.UNACCEPTED_FINDINGS_ERROR, bad["public_errors"])
                self.assertNotIn(ja.ACCEPTED_KEY, bad)
        legacy = _receipt()
        self.assertEqual(ja.with_journey_acceptance(copy.deepcopy(legacy), {ja.ACCEPTED_KEY: accepted}), legacy)

    def test_reuse_and_landing_need_an_active_acceptance_on_the_same_base(self):
        accepted = {"decision_id": "d_000000000001", "findings_digest": "d" * 64}
        receipt = {"head_sha": HEAD, ja.ACCEPTED_KEY: accepted,
                   "gate_loosening": {"checked": True, "loosened": False, "findings": ["f"]}}
        live = [{**accepted, "base_sha": BASE, "head_sha": HEAD}]
        self.assertEqual(jr.acceptance_receipt_errors(receipt, live, BASE.upper()), [])
        self.assertIn("not the current base", jr.acceptance_receipt_errors(receipt, live, "e" * 40)[0])
        self.assertIn("not the current base", jr.acceptance_receipt_errors(receipt, live, None)[0])
        self.assertIn("not an active owner acceptance", jr.acceptance_receipt_errors(receipt, [], BASE)[0])
        forged = {k: v for k, v in receipt.items() if k != ja.ACCEPTED_KEY}
        self.assertTrue(jr.claims_acceptance(forged))
        self.assertIn("must be exactly", jr.acceptance_receipt_errors(forged, live, BASE)[0])
        self.assertEqual(jr.acceptance_receipt_errors(_receipt(), live, BASE), [])
        self.assertFalse(jr.claims_acceptance(_receipt()))


class TestJourneyAcceptanceMechanicalVerification(unittest.TestCase):
    """A real ``journey_perf`` Harness whose head relaxes the target: owner acceptance, Mechanical Verification,
    reuse and landing (`hermes factonio harness approve --accept-journey-loosening` runs as the owner here)."""

    def _relaxed(self, home: Path, *, commit: bool = False, then: str = "", pinned: bool = False,
                 companion: str = "") -> tuple[Path, str, str]:
        """``(repo, base, head)``: ``head`` on branch ``relax`` raises the target, or with ``pinned`` instead changes
        the pinned probe and fixture (the hook runs ``then`` after measuring); it also writes any ``companion``."""
        repo, base, _ = _journey_feature_repo(home, commit=commit, then=then)
        _register_repo(repo)
        _git(repo, "checkout", "-q", "-b", "relax")
        if companion:
            _write(repo, companion, "pins the relaxed target\n")
        if pinned:
            _write(repo, "tools/probe.py", "print('probe v1')\n")
            _write(repo, "fixtures/home/a.json", '{"v": 1}\n')
        else:
            path = repo / ".factonio/harness.json"
            path.write_text(path.read_text().replace('"target": 2000', '"target": 2500'))
        head = _commit_all(repo, "relax the target")
        _git(repo, "checkout", "-q", "main")
        return repo, base, head

    def _run(self, head: str, spy: Optional[_RunnerSpy] = None) -> dict[str, Any]:
        from factonio.orchestrator import run_mechanical_verify

        return run_mechanical_verify("acme/svc", WORKSTREAM, branch="relax", head_sha=head,
                                     run_mechanical_checks_fn=spy or _RunnerSpy())

    def _accept(self, head: str, base: str = "main", **kw: Any) -> dict[str, Any]:
        from factonio.repos.journey_acceptance import accept_journey_loosening_change

        return accept_journey_loosening_change("acme/svc", ref=head, base_ref=base, why="owner relaxes the bound", **kw)

    def test_a_companion_acceptance_passes_its_head_and_a_new_head_voids_it(self):
        with isolated_hermes_home() as home:
            repo, _, head = self._relaxed(home, companion="docs/contract.md")
            accepted = self._accept(head, allowed_paths=["docs/contract.md"])["journey_acceptance"]
            self.assertEqual(accepted["allowed_paths"], ["docs/contract.md"])
            spy = _RunnerSpy()
            res = self._run(head, spy)
            self.assertEqual((res["status"], res["receipt"][ja.ACCEPTED_KEY]["decision_id"]),
                             ("pass", accepted["decision_id"]), res["reasons"])
            _git(repo, "checkout", "-q", "relax")
            _write(repo, "docs/contract.md", "pins it again\n")
            new_head = _commit_all(repo, "touch the companion again")
            _git(repo, "checkout", "-q", "main")
            moved = self._run(new_head, spy)
            self.assertEqual((moved["status"], moved["receipt"]["gate_loosening"]["loosened"]), ("fail", True))
            self.assertNotIn(ja.ACCEPTED_KEY, moved["receipt"])

    def test_mechanical_verification_passes_only_an_exactly_accepted_head(self):
        from factonio.orchestrator.mechanical_verify import mechanical_verify_sections

        with isolated_hermes_home() as home:
            repo, base, head = self._relaxed(home)
            before = self._run(head)
            self.assertEqual((before["status"], before["receipt"]["gate_loosening"]["loosened"]), ("fail", True))
            accepted = self._accept(head)["journey_acceptance"]
            self.assertEqual((accepted["base_sha"], accepted["head_sha"], accepted["status"]), (base, head, "written"))
            spy = _RunnerSpy()
            res = self._run(head, spy)
            receipt = res["receipt"]
            self.assertEqual((res["status"], res["public_errors"]), ("pass", []), res["reasons"])
            self.assertEqual(receipt[ja.ACCEPTED_KEY], {"decision_id": accepted["decision_id"],
                                                        "findings_digest": accepted["findings_digest"]})
            self.assertEqual(receipt["gate_loosening"]["loosened"], False)
            self.assertIn("raises `target` from 2000 to 2500 ms", receipt["gate_loosening"]["findings"][0])
            self.assertIsNone(res["verification_mode"], "an accepted loosening never earns the fast path")
            self.assertIn(accepted["decision_id"], mechanical_verify_sections(res)[0])
            self.assertEqual((self._run(head, spy)["reused"], spy.calls), (True, 1))
            _write(repo, "README.md", "moved base\n")
            _commit_all(repo, "base moves")
            moved = self._run(head, spy)
            self.assertEqual((moved["reused"], moved["status"], spy.calls), (False, "fail", 2),
                             "the acceptance binds the old base: the moved base loosens the gate again")

    def test_a_revoked_acceptance_is_neither_reused_nor_landed(self):
        from factonio.repos import publish_verify as pv
        from factonio.trail import log_decision

        with isolated_hermes_home() as home:
            repo, base, head = self._relaxed(home)
            accepted = self._accept(head)["journey_acceptance"]
            spy = _RunnerSpy()
            self.assertEqual(self._run(head, spy)["status"], "pass")
            self.assertIsNone(pv.journey_receipt_refusal("acme/svc", "relax", [head], "main", repo))
            log_decision("journey_contract_acceptance", repo_slug="acme-svc", phase="harness", actor="cli",
                         why="revoked", evidence={}, result="revoked", supersedes_id=accepted["decision_id"])
            refusal = pv.journey_receipt_refusal("acme/svc", "relax", [head], "main", repo)
            self.assertIn("is not an active owner acceptance of this head", refusal or "")
            again = self._run(head, spy)
            self.assertEqual((again["reused"], again["status"], spy.calls), (False, "fail", 2))

    def test_a_hook_that_moves_head_voids_the_acceptance(self):
        with isolated_hermes_home() as home:
            _, _, head = self._relaxed(home, commit=True)
            self._accept(head)
            res = self._run(head)
            receipt = res["receipt"]
            self.assertEqual((res["status"], receipt["gate_loosening"]["loosened"]), ("fail", True), res["reasons"])
            self.assertNotIn(ja.ACCEPTED_KEY, receipt)

    def test_check_harness_accepts_only_on_the_accepted_head_before_and_after_hooks_run(self):
        from factonio.harness import check_harness
        from factonio.trail.loosening_acceptance import journey_acceptances

        with isolated_hermes_home() as home:
            repo, base, head = self._relaxed(home, commit=True)
            self._accept(head)
            accepted = ja.accepted_digests(journey_acceptances("acme/svc", head), base_sha=base, head_sha=head)
            _git(repo, "checkout", "-q", "--detach", head)
            self.assertTrue(check_harness(str(repo), base_ref="main", accepted_journey_loosening=accepted)["ok"])
            ran = check_harness(str(repo), base_ref="main", run_hooks=True, accepted_journey_loosening=accepted)
            moved = _git(repo, "rev-parse", "HEAD")
            self.assertNotEqual(moved, head, "the hook committed")
            self.assertEqual((ran["ok"], ran["gate_loosening"]["loosened"]), (False, True), ran["errors"])
            static = check_harness(str(repo), base_ref="main", accepted_journey_loosening=accepted)
            self.assertEqual((static["ok"], static["gate_loosening"]["loosened"]), (False, True))

    # Statements a hook runs after measuring: each leaves the accepted pinned-path findings textually identical.
    PIN_TAMPERS = {
        "unstaged rewrite": "open('tools/probe.py', 'w').write('print(2)\\n')",
        "staged rewrite, worktree restored": (
            "import subprocess; open('tools/probe.py', 'w').write('print(2)\\n'); "
            "subprocess.run(['git', 'add', 'tools/probe.py'], check=True); "
            "open('tools/probe.py', 'w').write(\"print('probe v1')\\n\")"),
        "hidden by assume-unchanged": (
            "import subprocess; subprocess.run(['git', 'update-index', '--assume-unchanged', 'tools/probe.py'], "
            "check=True); open('tools/probe.py', 'w').write('print(2)\\n')"),
        "missing probe": "os.remove('tools/probe.py')",
        "probe replaced by an identical symlink": (
            "os.rename('tools/probe.py', 'tools/real.py'); os.symlink('real.py', 'tools/probe.py')"),
        "exec bit flipped": "os.chmod('tools/probe.py', 0o755)",
        "sibling fixture rewritten": "open('fixtures/home/a.json', 'w').write('{\"v\": 2}\\n')",
        "ignored fixture added": "open('.gitignore', 'a').write('*.bin\\n'); open('fixtures/home/b.bin', 'w').write('x')",
    }

    def _hooked_check(self, home: Path, then: str) -> tuple[Path, dict[str, Any]]:
        from factonio.harness import check_harness
        from factonio.trail.loosening_acceptance import journey_acceptances

        repo, base, head = self._relaxed(home, then=then, pinned=True)
        reasons = {e["reason"] for e in self._accept(head)["journey_acceptance"]["loosened_journeys"]}
        self.assertEqual(reasons, {"changes its pinned `probe` / `fixtures` file(s) fixtures/home/a.json, tools/probe.py"})
        accepted = ja.accepted_digests(journey_acceptances("acme/svc", head), base_sha=base, head_sha=head)
        _git(repo, "checkout", "-q", "--detach", head)
        self.assertTrue(check_harness(str(repo), base_ref="main", accepted_journey_loosening=accepted)["ok"])
        return repo, check_harness(str(repo), base_ref="main", run_hooks=True, accepted_journey_loosening=accepted)

    def test_check_harness_accepts_only_while_pinned_inputs_match_the_accepted_head(self):
        controls = {"no rewrite": "", "identical rewrite": "open('tools/probe.py', 'w').write(\"print('probe v1')\\n\")",
                    "unpinned output": "open('notes.txt', 'w').write('x')"}
        for label, then in {**controls, **self.PIN_TAMPERS}.items():
            with self.subTest(label), isolated_hermes_home() as home:
                _, ran = self._hooked_check(home, then)
                if label in controls:
                    self.assertEqual((ran["ok"], ran["gate_loosening"]["loosened"]), (True, False), ran["errors"])
                    self.assertIn(ja.ACCEPTED_KEY, ran["gate_loosening"])
                    continue
                self.assertEqual((ran["ok"], ran["gate_loosening"]["loosened"]), (False, True), ran["errors"])
                self.assertNotIn(ja.ACCEPTED_KEY, ran["gate_loosening"])

    def test_a_pinned_input_changed_before_the_check_voids_the_acceptance(self):
        from factonio.harness import check_harness
        from factonio.trail.loosening_acceptance import journey_acceptances

        for label, edit in {"unstaged": ("tools/probe.py", "print(2)\n"), "untracked fixture": (
                "fixtures/home/b.json", "{}\n")}.items():
            with self.subTest(label), isolated_hermes_home() as home:
                repo, base, head = self._relaxed(home, pinned=True)
                self._accept(head)
                accepted = ja.accepted_digests(journey_acceptances("acme/svc", head), base_sha=base, head_sha=head)
                _git(repo, "checkout", "-q", "--detach", head)
                _write(repo, *edit)
                static = check_harness(str(repo), base_ref="main", accepted_journey_loosening=accepted)
                self.assertEqual((static["ok"], static["gate_loosening"]["loosened"]), (False, True))

    def test_an_indeterminate_pinned_input_check_fails_closed(self):
        from factonio.harness import loosening

        with isolated_hermes_home() as home:
            repo, base, head = self._relaxed(home, pinned=True)
            _git(repo, "checkout", "-q", "--detach", head)
            gate = {"base_commit": base}
            self.assertEqual(loosening.accepted_head(repo, gate), head)
            real = loosening.facade()._git_ro

            def failing(cwd: Any, args: list[str], **kw: Any) -> Any:
                return mock.Mock(returncode=128, stdout="") if args[0] == "ls-tree" else real(cwd, args, **kw)

            self.assertIsNone(loosening.accepted_head(repo, {}), "no base commit")
            for label, patches in {"unreadable tree": {"_git_ro": failing},
                                   "live tree past the scan cap": {"_MAX_LIVE_SCAN": 1}}.items():
                with self.subTest(label), mock.patch.multiple(loosening.facade(), **patches):
                    self.assertIsNone(loosening.accepted_head(repo, gate))
            with mock.patch.object(loosening, "baseline_gates", side_effect=OSError("unreadable")):
                self.assertIsNone(loosening.accepted_head(repo, gate))

    def test_mechanical_verification_fails_a_hook_that_rewrites_an_accepted_pinned_input(self):
        for then, status in (("", "pass"), (self.PIN_TAMPERS["unstaged rewrite"], "fail")):
            with self.subTest(then=then), isolated_hermes_home() as home:
                _, _, head = self._relaxed(home, then=then, pinned=True)
                self._accept(head)
                res = self._run(head)
                self.assertEqual(res["status"], status, res["reasons"])
                self.assertEqual(ja.ACCEPTED_KEY in res["receipt"], status == "pass")

    def test_a_pr_rerun_never_forwards_an_acceptance_of_a_stale_cached_base(self):
        with isolated_hermes_home() as home:
            repo, base, head = self._relaxed(home)
            origin = home / "origin.git"
            _git(home, "clone", "-q", "--bare", str(repo), str(origin))
            _git(repo, "remote", "add", "origin", str(origin))
            _git(repo, "fetch", "-q", "origin")
            self.assertEqual(self._accept(head, "origin/main")["journey_acceptance"]["base_sha"], base)
            _git(repo, "checkout", "-q", "-b", "next", "main")
            _write(repo, "README.md", "the base moves\n")
            moved = _commit_all(repo, "base moves")
            _git(repo, "checkout", "-q", "main")
            _git(repo, "push", "-q", "origin", "next:refs/heads/staging")  # objects only: origin/main stays cached
            _git(origin, "update-ref", "refs/heads/main", moved)
            self.assertEqual(_git(repo, "rev-parse", "origin/main"), base)
            spy = _RunnerSpy()
            stale = self._pr_run(head, spy)
            self.assertEqual((stale["status"], spy.calls), ("fail", 1), "an acceptance of the cached base is stale")
            self.assertNotIn(ja.ACCEPTED_KEY, stale["receipt"])
            _git(repo, "fetch", "-q", "origin")
            self.assertEqual(self._accept(head, "origin/main")["journey_acceptance"]["base_sha"], moved)
            fresh = self._pr_run(head, spy)
            self.assertEqual((fresh["status"], fresh["receipt"]["journey_base_sha"]), ("pass", moved), fresh["reasons"])

    def _pr_run(self, head: str, spy: _RunnerSpy) -> dict[str, Any]:
        from factonio.orchestrator import run_mechanical_verify

        def gate(full_repo: str, pr: int, **kw: Any) -> dict[str, Any]:
            return {"ok": True, "head_sha": head, "base_branch": "main", "checks": {"passed": [], "failed": [],
                                                                                   "pending": []}}

        return run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, pr_gate_fn=gate,
                                     run_mechanical_checks_fn=spy)

    def test_agent_written_rows_never_accept(self):
        from factonio.trail import log_decision

        with isolated_hermes_home() as home:
            _, base, head = self._relaxed(home)
            evidence = ja.build_acceptance_evidence(
                repo="acme/svc", base_sha=base, head_sha=head, approval_digest="a" * 64, loosened_journeys=[
                    {"hook": "journeys", "journey": "app.cold-open", "reason": "raises `target` from 2000 to 2500 ms"}])
            for name in ("journey_contract_acceptance", " Journey_Contract_Acceptance "):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "reserved"):
                    log_decision(name, evidence=evidence, reject_reserved=True)
            for actor in ("worker", "orchestrator", "human"):
                log_decision("journey_contract_acceptance", repo_slug="acme-svc", actor=actor, evidence=evidence)
            log_decision("spec_authorized_journey_loosening", actor="cli", evidence=evidence)
            self.assertEqual(self._run(head)["status"], "fail")


if __name__ == "__main__":
    unittest.main()
