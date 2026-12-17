"""Mechanical Verification gate (`mechanical_verify`).

The pure core (vocabulary, CI pre-gate matrix, receipt build/validate, earned fast path, fail-closed Mechanical Checks,
historical receipt read compat, `gate_verify_on_ci` config/registry, trail receipts and audit semantics) and the
end-to-end gate on real git worktrees (`run_mechanical_verify_local`, `run_mechanical_verify`, spawn gating, stacked PR
bases, unavailable base refs, Unit-scoped holdouts, CLI/tool/API surfaces). Shared builders live in
`tests/_mechanical_verify.py`.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.verification import formal as fv
from factonio.foundation import vocabulary
from tests._harness_fixtures import _commit_all, _git, _harnessed_repo, _rendezvous_repo, _write, start_approval_stub
from tests._mechanical_verify import (
    FORMAL,
    MECHANICAL_CHECKS,
    SHA,
    WORKSTREAM,
    _ci,
    _feature_repo,
    _receipt,
    _register,
    _register_repo,
    _store,
)
from tests._repo_fixtures import SHA as PR_SHA
from tests._repo_fixtures import TWO_VENDORS, _cli, _get_task, _task_count, _tools, _trail_rows

setUpModule = start_approval_stub

OTHER_SHA = "b" * 40
GREEN_GATE: dict[str, Any] = {
    "ok": True, "head_sha": SHA, "checks": {"passed": ["lint", "test"], "failed": [], "pending": []},
    "head_rollup_state": "SUCCESS", "approval_gates": [], "review_automation_running": False,
}
# Legacy script/cleanliness fields a historical schema-v1 `trail.db` receipt may still carry.
LEGACY_MECHANICAL_CHECKS = {"scripts_ok": True, "repo_clean": True, "scripts_run": 2, "scripts_passed": 2}
SKIPPED_MECHANICAL_CHECKS = {"status": "skipped", "ran": False, "ok": True}


def _gate(**over: Any) -> dict[str, Any]:
    gate = copy.deepcopy(GREEN_GATE)
    gate.update(over)
    return gate


def _validate(receipt: Any, **over: Any) -> tuple[bool, list[str]]:
    kwargs: dict[str, Any] = {"target_mode": "pr", "head_sha": SHA, "pr_number": 7}
    kwargs.update(over)
    return fv.validate_mechanical_verify_receipt(receipt, **kwargs)


class TestVocabulary(unittest.TestCase):
    def test_mechanical_verify_vocabulary(self):
        self.assertEqual(vocabulary.GATE_VERIFY_ON_CI_POLICIES, ("auto", "always", "never"))
        self.assertEqual(vocabulary.MECHANICAL_VERIFY_STATUSES, ("pass", "fail", "pending", "skipped"))
        self.assertEqual(vocabulary.MECHANICAL_VERIFY_DECISION, "mechanical_verify")
        from factonio.config import config

        self.assertIs(config.GATE_VERIFY_ON_CI_POLICIES, vocabulary.GATE_VERIFY_ON_CI_POLICIES)


class TestCiPreGate(unittest.TestCase):
    def test_skipped_matrix_needs_no_pr_gate(self):
        for policy, rigor, mode in (("never", "high", "pr"), ("auto", "standard", "pr"), ("always", "high", "local"),
                                    ("auto", "high", "local"), ("never", "standard", "local")):
            with self.subTest(policy=policy, rigor=rigor, mode=mode):
                out = _ci(policy, rigor, mode)
                self.assertEqual((out["required"], out["status"], out["ok"]), (False, "skipped", True))
                self.assertEqual(out["reasons"], [])

    def test_required_matrix_passes_on_green_ci(self):
        for policy, rigor in (("always", "standard"), ("always", "high"), ("auto", "high")):
            with self.subTest(policy=policy, rigor=rigor):
                out = _ci(policy, rigor, pr_gate_result=GREEN_GATE, expected_head_sha=SHA.upper())
                self.assertEqual(out, {"policy": policy, "required": True, "status": "pass", "ok": True,
                                       "checks_passed": 2, "checks_failed": 0, "checks_pending": 0, "reasons": []})

    def test_unknown_inputs_raise(self):
        for kwargs in ({"policy": "AUTO"}, {"policy": ""}, {"policy": None}, {"rigor": "low"}, {"rigor": 1},
                       {"target_mode": "branch"}, {"target_mode": None}):
            base = {"policy": "auto", "rigor": "standard", "target_mode": "pr", **kwargs}
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                fv.evaluate_ci_pre_gate(**base)

    def test_fail_closed_cases(self):
        cases = {
            "absent": None,
            "query failed": _gate(ok=False),
            "ok not strictly true": _gate(ok=1),
            "no head": _gate(head_sha=None),
            "short head": _gate(head_sha="abc123"),
            "truncated": _gate(contexts_truncated=True),
            "failed check": _gate(checks={"passed": [], "failed": ["test"], "pending": []}),
            "rollup failure": _gate(head_rollup_state="FAILURE"),
            "rollup error": _gate(head_rollup_state="error"),
            "malformed checks": _gate(checks={"failed": "test", "pending": []}),
            "checks not an object": _gate(checks=None),
            "failed beats pending": _gate(checks={"passed": [], "failed": ["a"], "pending": ["b"]}),
            "approval does not hide a failed check": _gate(head_rollup_state="FAILURE", approval_gates=["approve"],
                                                           checks={"passed": [], "failed": ["x"], "pending": []}),
            "approval does not hide truncation": _gate(head_rollup_state="FAILURE", approval_gates=["approve"],
                                                       contexts_truncated=True),
        }
        for label, gate in cases.items():
            with self.subTest(label):
                out = _ci("always", pr_gate_result=gate)
                self.assertEqual((out["status"], out["ok"], out["required"]), ("fail", False, True))
                self.assertTrue(out["reasons"])

    def test_head_sha_mismatch_and_invalid_expected_fail(self):
        self.assertEqual(_ci("always", pr_gate_result=GREEN_GATE, expected_head_sha=OTHER_SHA)["status"], "fail")
        self.assertEqual(_ci("always", pr_gate_result=GREEN_GATE, expected_head_sha="abc")["status"], "fail")
        self.assertEqual(_ci("always", pr_gate_result=GREEN_GATE)["status"], "pass")

    def test_pending_cases(self):
        cases = {
            "pending check": _gate(checks={"passed": [], "failed": [], "pending": ["ci"]}),
            "review automation": _gate(review_automation_running=True),
            "rollup pending": _gate(head_rollup_state="PENDING"),
        }
        for label, gate in cases.items():
            with self.subTest(label):
                out = _ci("auto", "high", pr_gate_result=gate)
                self.assertEqual((out["status"], out["ok"]), ("pending", False))

    def test_tier4_approval_gates_alone_never_fail_or_pend(self):
        for rollup in ("FAILURE", "ERROR", "PENDING"):
            with self.subTest(rollup=rollup):
                out = _ci("always", pr_gate_result=_gate(head_rollup_state=rollup, approval_gates=["deploy-approval"]))
                self.assertEqual((out["status"], out["ok"]), ("pass", True))


class TestBuildReceipt(unittest.TestCase):
    def test_canonical_passing_receipt(self):
        r = _receipt()
        self.assertEqual((r["schema_version"], r["status"], r["ok"]), (1, "pass", True))
        self.assertEqual(r["head_sha"], SHA)
        self.assertEqual((r["target_mode"], r["pr_number"], r["base_branch"]), ("pr", 7, "main"))
        # Even a stale caller's `executable: true` becomes an opaque prose label.
        self.assertEqual(r["scenarios"], [{"name": "scenario-01", "executable": False},
                                          {"name": "scenario-02", "executable": False}])
        self.assertEqual(r["hook_results"][0], {"name": "arch", "kind": "architecture", "ok": True})
        self.assertEqual(set(r["mechanical_checks"]), {"status", "ran", "ok", "harness_valid", "doctor_ok", "hooks_ok",
                                                   "read_only_probes_ok", "formal_specs_in_sync", "failed_sub_checks"})
        self.assertNotIn("scenario_symptom_errors", r)
        self.assertIsNone(_receipt(scenarios=None)["scenarios"])
        self.assertIsNone(_receipt(scenarios="x")["scenarios"])
        self.assertEqual(_receipt(scenarios=[])["scenarios"], [])
        self.assertEqual(r["mechanical_checks"]["failed_sub_checks"], [])
        self.assertEqual(set(r["formal_spec"]), {"status", "in_sync", "checked", "hook_count", "stale_count", "errors"})
        self.assertEqual(set(r["ci_gate"]), {"policy", "required", "status", "ok", "checks_passed", "checks_failed",
                                             "checks_pending", "reasons"})
        self.assertEqual(r["gate_loosening"], {"checked": True, "loosened": False, "findings": []})
        self.assertFalse(vocabulary.contains_holdout_reference(json.dumps(r)))

    def test_barrier_scrubbing(self):
        r = _receipt(public_errors=["hook failed in holdout/s1.py", "lint failed"],
                     gate_loosening={"checked": True, "loosened": False, "findings": [{"holdout_path": "x"}]})
        self.assertEqual(r["public_errors"], [vocabulary.HOLDOUT_REDACTED, "lint failed"])
        self.assertEqual(r["gate_loosening"]["findings"], [{}])
        self.assertEqual(r["status"], "fail")
        self.assertFalse(vocabulary.contains_holdout_reference(json.dumps(r, ensure_ascii=False)))

    def test_surviving_barrier_reference_fails_closed(self):
        with mock.patch.object(fv, "scrub_public", side_effect=lambda v: v), self.assertRaises(ValueError):
            _receipt(public_errors=["see holdout/s1.py"])
        with self.assertRaises(ValueError):
            _receipt(gate_loosening={"loosened": False, "findings": [object()]})

    def test_invalid_identity_raises(self):
        bad = (
            {"head_sha": "abc"}, {"head_sha": None}, {"head_sha": "g" * 40}, {"target_mode": "branch"},
            {"pr_number": None}, {"pr_number": True}, {"pr_number": 0}, {"pr_number": "7"}, {"repo": ""},
            {"repo": "  "}, {"repo": "acme/x\x00y"}, {"ci_gate": None}, {"base_ref": ""}, {"base_branch": "ma\nin"},
            {"target_mode": "local", "pr_number": None, "branch": "feat/x", "base_branch": None},
            {"target_mode": "local", "pr_number": None, "branch": " ", "base_branch": "main"},
            {"target_mode": "local", "pr_number": None, "branch": "feat\x1b[31m", "base_branch": "main"},
        )
        for over in bad:
            with self.subTest(over=over), self.assertRaises(ValueError):
                _receipt(**over)

    def test_local_target(self):
        r = _receipt(target_mode="local", pr_number=99, branch="feat/x", base_branch="main", ci_gate=_ci(mode="local"))
        self.assertEqual((r["target_mode"], r["pr_number"], r["branch"], r["status"]), ("local", None, "feat/x", "pass"))
        self.assertEqual(r["ci_gate"]["status"], "skipped")

    def test_non_boolean_flags_fail_closed(self):
        for flag, value in (("hooks_ok", "true"), ("doctor_ok", 1), ("read_only_probes_ok", None), ("ran", "yes")):
            with self.subTest(flag=flag):
                r = _receipt(mechanical_checks={**MECHANICAL_CHECKS, flag: value})
                self.assertIs(r["mechanical_checks"][flag], False)
                self.assertEqual((r["status"], r["ok"]), ("fail", False))

    def test_ci_short_circuit_statuses(self):
        skipped_local = {"status": "skipped"}
        failing = _ci("always", pr_gate_result=_gate(ok=False))
        pending = _ci("always", pr_gate_result=_gate(review_automation_running=True))
        self.assertEqual(_receipt(ci_gate=failing, mechanical_checks=skipped_local)["status"], "fail")
        self.assertEqual(_receipt(ci_gate=pending, mechanical_checks=skipped_local)["status"], "pending")
        self.assertEqual(_receipt(ci_gate={**_ci(), "status": "bogus"})["status"], "fail")
        self.assertEqual(_receipt(ci_gate={**_ci(), "ok": False})["status"], "fail")

    def test_formal_loosening_and_error_lists(self):
        self.assertEqual(_receipt(formal_spec={**FORMAL, "status": "fail"})["status"], "fail")
        self.assertEqual(_receipt(formal_spec={**FORMAL, "status": "pending"})["status"], "pending")
        self.assertEqual(_receipt(formal_spec={**FORMAL, "in_sync": False})["status"], "fail")
        self.assertEqual(_receipt(formal_spec={**FORMAL, "status": "skipped", "in_sync": False})["status"], "pass")
        self.assertEqual(_receipt(formal_spec={"status": "weird"})["formal_spec"]["status"], "fail")
        self.assertEqual(_receipt(formal_spec=None)["formal_spec"]["status"], "skipped")
        for loosening in ({"loosened": True}, {"loosened": "no"}, {"loosened": None}):
            with self.subTest(loosening=loosening):
                self.assertEqual(_receipt(gate_loosening=loosening)["status"], "fail")
        with self.assertRaises(TypeError):
            _receipt(scenario_symptom_errors=[])

    def test_unharnessed_repo_passes_with_nothing_to_run(self):
        local = SKIPPED_MECHANICAL_CHECKS
        r = _receipt(harness_present=False, mechanical_checks=local, formal_spec={"status": "skipped"}, gate_loosening=None)
        self.assertEqual((r["status"], r["harness_present"]), ("pass", False))
        self.assertEqual(_receipt(harness_present=False, mechanical_checks={**local, "ok": False})["status"], "fail")
        for flag in ("repo_clean", "scripts_ok"):
            with self.subTest(legacy=flag):
                self.assertEqual(_receipt(harness_present=False, mechanical_checks={**local, flag: False})["status"],
                                 "fail")
        self.assertEqual(_receipt(harness_present=True, mechanical_checks=local)["status"], "fail")
        self.assertIs(_receipt(harness_present="yes")["harness_present"], False)


class TestValidateReceipt(unittest.TestCase):
    def test_passing_receipt_validates(self):
        self.assertEqual(_validate(_receipt()), (True, []))
        self.assertEqual(_validate(_receipt(), head_sha=SHA.upper(), base_branch="main"), (True, []))

    def test_identity_mismatches_fail(self):
        r = _receipt()
        for over in ({"head_sha": OTHER_SHA}, {"head_sha": "aaaa"}, {"pr_number": 8}, {"pr_number": None},
                     {"pr_number": "7"}, {"target_mode": "local", "branch": "x"}, {"target_mode": "bogus"},
                     {"base_branch": "dev"}):
            with self.subTest(over=over):
                ok, errors = _validate(r, **over)
                self.assertFalse(ok)
                self.assertTrue(errors)

    def test_local_target_matching(self):
        r = _receipt(target_mode="local", pr_number=None, branch="feat/x", base_branch="main", ci_gate=_ci(mode="local"))
        self.assertTrue(_validate(r, target_mode="local", pr_number=None, branch="feat/x", base_branch="main")[0])
        self.assertFalse(_validate(r, target_mode="local", pr_number=None, branch="feat/y")[0])
        self.assertFalse(_validate(r, target_mode="local", pr_number=None, branch=None)[0])

    def test_tampered_receipts_fail_closed(self):
        tampers = {
            "schema 2": lambda r: r.update(schema_version=2),
            "schema str": lambda r: r.update(schema_version="1"),
            "schema bool": lambda r: r.update(schema_version=True),
            "status fail": lambda r: r.update(status="fail"),
            "ok truthy": lambda r: r.update(ok=1),
            "string flag": lambda r: r["mechanical_checks"].update(hooks_ok="true"),
            "legacy scripts not ok": lambda r: r["mechanical_checks"].update(scripts_ok=False),
            "legacy repo not clean": lambda r: r["mechanical_checks"].update(repo_clean=False),
            "legacy executable holdouts not ok": lambda r: r["mechanical_checks"].update(executable_holdouts_ok=None),
            "legacy symptoms present": lambda r: r.update(scenario_symptom_errors=["scenario-01 failed (exit 3)"]),
            "legacy symptoms not a list": lambda r: r.update(scenario_symptom_errors=None),
            "formal fail": lambda r: r["formal_spec"].update(status="fail"),
            "formal missing": lambda r: r.pop("formal_spec"),
            "loosened": lambda r: r["gate_loosening"].update(loosened=True),
            "loosening missing": lambda r: r.pop("gate_loosening"),
            "ci missing": lambda r: r.pop("ci_gate"),
            "errors not list": lambda r: r.update(public_errors="boom"),
            "errors present": lambda r: r.update(public_errors=["boom"]),
            "barrier": lambda r: r.update(note="see holdout/scenario.md"),
            "barrier key": lambda r: r.update({"HOLDOUT": 1}),
            "unserializable": lambda r: r.update(extra=float("nan")),
        }
        for label, tamper in tampers.items():
            with self.subTest(label):
                r = copy.deepcopy(_receipt())
                tamper(r)
                ok, errors = _validate(r)
                self.assertFalse(ok)
                self.assertTrue(errors)
        self.assertEqual(_validate(None), (False, ["receipt must be an object"]))

    def test_require_ci_pass(self):
        skipped = _receipt()
        self.assertTrue(_validate(skipped)[0])
        self.assertFalse(_validate(skipped, require_ci_pass=True)[0])
        green = _receipt(ci_gate=_ci("always", pr_gate_result=GREEN_GATE))
        self.assertEqual(_validate(green, require_ci_pass=True), (True, []))


class TestDeriveFastPath(unittest.TestCase):
    def test_earned_fast_path(self):
        mode = fv.derive_fast_path_from_receipt(_receipt(scenarios=[]), rigor="standard")
        self.assertEqual(mode["diff_mode"], "fast_path", mode["diff_escalation_reasons"])
        self.assertFalse(mode["exploratory_checks_required"])
        self.assertTrue(mode["fast_path_enabled"])
        self.assertEqual(mode["covered_pure_core_files"], ["validators.py"])

    def test_escalations(self):
        cases = {
            "high rigor": (_receipt(), {"rigor": "high"}),
            "unknown ui": (_receipt(has_ui=None), {}),
            "ui override": (_receipt(), {"has_ui": True}),
            "unharnessed": (_receipt(harness_present=False, mechanical_checks=SKIPPED_MECHANICAL_CHECKS), {}),
            "failing receipt": (_receipt(public_errors=["x"]), {}),
            "globs override": (_receipt(), {"pure_core_globs": ["other/**"]}),
            "prose scenario": (_receipt(scenarios=[{"executable": False}]), {}),
            "stale executable scenario": (_receipt(scenarios=[{"executable": True}]), {}),
            "unclassified scenarios": (_receipt(scenarios=None), {}),
            "malformed persisted scenario": ({**_receipt(scenarios=[]), "scenarios": ["x"]}, {}),
            "forged executable persisted scenario": ({**_receipt(scenarios=[]),
                                                      "scenarios": [{"name": "scenario-01", "executable": True}]}, {}),
        }
        for label, (receipt, kw) in cases.items():
            with self.subTest(label):
                mode = fv.derive_fast_path_from_receipt(receipt, **{"rigor": "standard", **kw})
                self.assertTrue(mode["exploratory_checks_required"])
                if "scenario" not in label:
                    self.assertEqual(mode["diff_mode"], "full")
        with self.assertRaises(ValueError):
            fv.derive_fast_path_from_receipt(None, rigor="standard")  # type: ignore[arg-type]

    def test_tampered_pass_status_is_not_trusted(self):
        r = copy.deepcopy(_receipt())
        r["mechanical_checks"]["hooks_ok"] = False
        self.assertEqual(fv.derive_fast_path_from_receipt(r, rigor="standard")["diff_mode"], "full")


EXTRA_FAILING_FLAGS: tuple[tuple[str, Any], ...] = (
    ("executable_holdouts_ok", False), ("executable_holdouts_ok", None), ("executable_holdouts_ok", "true"),
    ("scripts_ok", False), ("scripts_ok", None), ("repo_clean", False), ("repo_clean", None), ("repo_clean", "yes"),
    ("custom_ok", False), ("custom_ok", None), ("custom_ok", 1), ("custom_ok", "yes"), ("custom_ok", []),
)


EXECUTION_FLAGS = ("ran", "ok", "harness_valid", "doctor_ok", "hooks_ok", "read_only_probes_ok", "formal_specs_in_sync")


def _without(*flags: str) -> dict[str, Any]:
    """A passing receipt whose persisted `mechanical_checks` has ``flags`` deleted (forged / incomplete evidence)."""
    r = copy.deepcopy(_receipt())
    for flag in flags:
        r["mechanical_checks"].pop(flag)
    return r


class TestMechanicalChecksFailClosed(unittest.TestCase):
    """Failing or missing Mechanical Checks evidence can never build, validate or earn a fast path as passing."""

    def _assert_blocked(self, r: dict[str, Any]) -> None:
        self.assertFalse(_validate(r)[0])
        mode = fv.derive_fast_path_from_receipt(r, rigor="standard")
        self.assertFalse(mode["fast_path_enabled"])
        self.assertEqual(mode["diff_mode"], "full")
        self.assertTrue(mode["exploratory_checks_required"])

    def test_failing_extra_flags_survive_projection(self):
        for harness_present in (True, False):
            for flag, value in EXTRA_FAILING_FLAGS:
                with self.subTest(flag=flag, value=value, harness_present=harness_present):
                    r = _receipt(harness_present=harness_present, mechanical_checks={**MECHANICAL_CHECKS, flag: value})
                    self.assertEqual((r["status"], r["ok"]), ("fail", False))
                    self.assertEqual(r["mechanical_checks"]["status"], "fail")
                    self.assertEqual(len(r["mechanical_checks"]["failed_sub_checks"]), 1)
                    self.assertFalse(vocabulary.contains_holdout_reference(json.dumps(r)))
                    self._assert_blocked(r)
                    forged = copy.deepcopy(r)
                    forged.update(status="pass", ok=True)
                    forged["mechanical_checks"]["status"] = "pass"
                    self._assert_blocked(forged)

    def test_passing_extra_flags_still_pass(self):
        r = _receipt(mechanical_checks={**MECHANICAL_CHECKS, **LEGACY_MECHANICAL_CHECKS, "custom_ok": True})
        self.assertEqual((r["status"], r["mechanical_checks"]["failed_sub_checks"]), ("pass", []))
        self.assertEqual(_validate(r), (True, []))

    def test_present_failed_sub_checks_must_be_an_empty_list(self):
        for value in (None, "", "x", "bad", {}, 0, ["[redacted]"], ["custom_ok"]):
            with self.subTest(value=value):
                r = copy.deepcopy(_receipt())
                r["mechanical_checks"]["failed_sub_checks"] = value
                ok, errors = _validate(r)
                self.assertFalse(ok)
                self.assertTrue(any("sub-check" in e or "failed_sub_checks" in e for e in errors), errors)
                self._assert_blocked(r)

    def test_schema_v1_receipt_may_omit_failed_sub_checks(self):
        r = _without("failed_sub_checks")
        self.assertEqual(set(r["mechanical_checks"]), {"status", *fv.MECHANICAL_CHECKS_FLAGS})
        self.assertEqual(_validate(r), (True, []))
        mode = fv.derive_fast_path_from_receipt(r, rigor="standard")
        self.assertTrue(mode["fast_path_enabled"])
        self.assertEqual(mode["diff_mode"], "fast_path")

    def test_omitted_failed_sub_checks_still_needs_canonical_flags_and_no_failing_extra(self):
        for flag in fv.MECHANICAL_CHECKS_FLAGS:
            with self.subTest(missing=flag):
                self._assert_blocked(_without("failed_sub_checks", flag))
            with self.subTest(false=flag):
                r = _without("failed_sub_checks")
                r["mechanical_checks"][flag] = False
                self._assert_blocked(r)
        for flag, value in EXTRA_FAILING_FLAGS:
            with self.subTest(extra=flag, value=value):
                r = _without("failed_sub_checks")
                r["mechanical_checks"][flag] = value
                self._assert_blocked(r)

    def test_harnessed_receipt_requires_every_canonical_flag(self):
        for flag in fv.MECHANICAL_CHECKS_FLAGS:
            with self.subTest(missing=flag):
                ok, errors = _validate(_without(flag))
                self.assertFalse(ok)
                self.assertTrue(any(flag in e for e in errors), errors)
                self._assert_blocked(_without(flag))
        self._assert_blocked(_without(*EXECUTION_FLAGS))
        minimal = copy.deepcopy(_receipt())
        minimal["mechanical_checks"] = {"status": "pass", "scripts_ok": True, "repo_clean": True, "failed_sub_checks": []}
        self._assert_blocked(minimal)
        self.assertEqual(_receipt(mechanical_checks={"status": "pass", "scripts_ok": True, "repo_clean": True})["status"],
                         "fail")

    def test_present_failing_custom_flag_in_persisted_receipt_fails(self):
        r = copy.deepcopy(_receipt())
        r["mechanical_checks"]["custom_ok"] = None
        self._assert_blocked(r)

    def test_unharnessed_receipt_needs_no_script_flags(self):
        local = SKIPPED_MECHANICAL_CHECKS
        r = _receipt(harness_present=False, mechanical_checks=local, formal_spec={"status": "skipped"}, gate_loosening=None)
        self.assertEqual(_validate(r), (True, []))

    def test_boolean_pr_number_never_matches(self):
        r = copy.deepcopy(_receipt(pr_number=1))
        self.assertEqual(_validate(r, pr_number=1), (True, []))
        r["pr_number"] = True
        ok, errors = _validate(r, pr_number=1)
        self.assertFalse(ok)
        self.assertTrue(any("pr_number" in e for e in errors), errors)
        self.assertFalse(_validate(_receipt(pr_number=1), pr_number=True)[0])


def _historical(symptoms: Any = (), **legacy: Any) -> dict[str, Any]:
    """A passing receipt as an older Factonio persisted it: legacy script/cleanliness fields included."""
    r = copy.deepcopy(_receipt(scenarios=[]))
    r["mechanical_checks"].update({**LEGACY_MECHANICAL_CHECKS, **legacy})
    r["scenario_symptom_errors"] = list(symptoms)
    return r


class TestHistoricalReceiptReadCompat(unittest.TestCase):
    """Schema-v1 receipts persisted with the retired script fields still parse, and any failing one fails closed."""

    def test_passing_historical_receipt_still_validates_and_earns_the_fast_path(self):
        from factonio import trail

        r = _historical()
        self.assertEqual(_validate(r), (True, []))
        self.assertEqual(fv.mechanical_verify_blocking_reasons(r), ([], []))
        mode = fv.derive_fast_path_from_receipt(r, rigor="standard")
        self.assertEqual((mode["diff_mode"], mode["exploratory_checks_required"]), ("fast_path", False))
        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            _log(trail, db, r)
            [gate] = trail.mechanical_verify_from_trail(["t1"], db_path=db)["t1"]
        self.assertEqual((gate["status"], gate["ok"], gate["mechanical_checks"], gate["scenario_symptom_error_count"]),
                         ("pass", True, "pass", 0))

    def test_failing_legacy_fields_fail_closed(self):
        cases = {
            "scripts_ok false": {"scripts_ok": False},
            "repo_clean false": {"repo_clean": False},
            "repo_clean non-bool": {"repo_clean": 1},
            "executable_holdouts_ok false": {"executable_holdouts_ok": False},
            "symptoms present": {"symptoms": ["scenario-01 failed (exit 3)"]},
        }
        for label, legacy in cases.items():
            for harness_present in (True, False):
                with self.subTest(label, harness_present=harness_present):
                    r = _historical(**legacy)
                    r["harness_present"] = harness_present
                    ok, errors = _validate(r)
                    self.assertFalse(ok)
                    self.assertTrue(errors)
                    mode = fv.derive_fast_path_from_receipt(r, rigor="standard")
                    self.assertEqual((mode["diff_mode"], mode["exploratory_checks_required"]), ("full", True))


class TestMechanicalChecksFailClosedPersisted(unittest.TestCase):
    """The same invariants after a real SQLite `trail.db` round trip (log -> find -> validate / derive)."""

    def _reuse(self, receipt: dict[str, Any], pr_number: int = 7) -> tuple[bool, dict[str, Any]]:
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            _log(trail, db, receipt)
            found = trail.find_mechanical_verify_receipt(workstream="t1", repo_slug="acme-sample", target_mode="pr",
                                                            head_sha=SHA, pr_number=pr_number, db_path=db)
        self.assertIsNotNone(found)
        evidence = found["evidence"]
        ok = fv.validate_mechanical_verify_receipt(evidence, target_mode="pr", head_sha=SHA, pr_number=pr_number)[0]
        return ok, fv.derive_fast_path_from_receipt(evidence, rigor="standard")

    def test_passing_receipt_is_reusable(self):
        ok, mode = self._reuse(_receipt())
        self.assertTrue(ok)
        self.assertEqual(mode["diff_mode"], "fast_path")

    def test_extra_failing_flags_are_not_reusable(self):
        for flag, value in EXTRA_FAILING_FLAGS:
            with self.subTest(flag=flag, value=value):
                built = _receipt(mechanical_checks={**MECHANICAL_CHECKS, flag: value})
                forged = {**copy.deepcopy(built), "status": "pass", "ok": True}
                for receipt in (built, forged):
                    ok, mode = self._reuse(receipt)
                    self.assertFalse(ok)
                    self.assertEqual(mode["diff_mode"], "full")
                    self.assertFalse(mode["fast_path_enabled"])

    def test_incomplete_mechanical_checks_is_not_reusable(self):
        cases = {f"missing {flag}": _without(flag) for flag in fv.MECHANICAL_CHECKS_FLAGS}
        cases["missing all execution flags"] = _without(*EXECUTION_FLAGS)
        cases["missing failed_sub_checks and a flag"] = _without("failed_sub_checks", "hooks_ok")
        cases["non-list failed_sub_checks"] = copy.deepcopy(_receipt())
        cases["non-list failed_sub_checks"]["mechanical_checks"]["failed_sub_checks"] = None
        for label, receipt in cases.items():
            with self.subTest(label):
                ok, mode = self._reuse(receipt)
                self.assertFalse(ok)
                self.assertFalse(mode["fast_path_enabled"])

    def test_receipt_omitting_failed_sub_checks_is_reusable(self):
        ok, mode = self._reuse(_without("failed_sub_checks"))
        self.assertTrue(ok)
        self.assertEqual(mode["diff_mode"], "fast_path")

    def test_boolean_pr_number_is_not_reusable(self):
        forged = {**copy.deepcopy(_receipt(pr_number=1)), "pr_number": True}
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            _log(trail, db, forged)
            found = trail.find_mechanical_verify_receipt(workstream="t1", repo_slug="acme-sample", target_mode="pr",
                                                            head_sha=SHA, pr_number=1, db_path=db)
        if found is not None:
            self.assertFalse(fv.validate_mechanical_verify_receipt(found["evidence"], target_mode="pr",
                                                                      head_sha=SHA, pr_number=1)[0])


def _write_root_config(home: Path, text: str) -> None:
    (home / "config.yaml").write_text(text, encoding="utf-8")


class TestGateVerifyOnCiConfig(unittest.TestCase):
    def test_defaults_and_manifest(self):
        import hermes_yaml as yaml

        from factonio.config.config import DEFAULT_SETTINGS

        self.assertEqual(DEFAULT_SETTINGS["default_gate_verify_on_ci"], "auto")
        schema = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))["config_schema"]
        entry = schema["default_gate_verify_on_ci"]
        self.assertEqual((entry["type"], entry["choices"], entry["default"]), ("str", ["auto", "always", "never"], "auto"))

    def test_global_default_resolution(self):
        from factonio.config.config import resolve_default_gate_verify_on_ci, save_settings

        with isolated_hermes_home(stores=True) as home:
            self.assertEqual(resolve_default_gate_verify_on_ci(), "auto")
            self.assertFalse((home / "config.yaml").exists())
            save_settings({"default_rigor": "high"})
            self.assertEqual(resolve_default_gate_verify_on_ci(), "auto")
            save_settings({"default_gate_verify_on_ci": "always"})
            self.assertEqual(resolve_default_gate_verify_on_ci(), "always")
            for bad in (None, "", " ", "sometimes", 1, True):
                with self.subTest(bad=bad):
                    save_settings({"default_gate_verify_on_ci": bad})
                    with self.assertRaises(ValueError):
                        resolve_default_gate_verify_on_ci()
            for corrupt in ("plugins: [\n", "plugins: 3\n", "plugins:\n  entries:\n    factonio:\n      settings: x\n"):
                with self.subTest(corrupt=corrupt):
                    _write_root_config(home, corrupt)
                    with self.assertRaises(ValueError):
                        resolve_default_gate_verify_on_ci()

    def test_precedence_and_fail_closed_persisted_values(self):
        from factonio.config.config import list_repos, resolve_gate_verify_on_ci, save_settings

        with isolated_hermes_home(stores=True) as home:
            self.assertEqual(resolve_gate_verify_on_ci(), "auto")
            save_settings({"default_gate_verify_on_ci": "never"})
            self.assertEqual(resolve_gate_verify_on_ci(repo={"slug": "legacy"}), "never")
            self.assertEqual(resolve_gate_verify_on_ci(repo={"gate_verify_on_ci": "always"}), "always")
            self.assertEqual(resolve_gate_verify_on_ci(repo={"gate_verify_on_ci": "always"}, override="auto"), "auto")
            for bad in (None, "", "sometimes", 0):
                with self.subTest(repo_value=bad), self.assertRaises(ValueError):
                    resolve_gate_verify_on_ci(repo={"slug": "x", "gate_verify_on_ci": bad})
            for bad in ("", "sometimes", 1):
                with self.subTest(override=bad), self.assertRaises(ValueError):
                    resolve_gate_verify_on_ci(override=bad)

            _register(home, gate_verify_on_ci="always")
            self.assertEqual(resolve_gate_verify_on_ci(repo_slug="acme-sample"), "always")
            self.assertEqual(resolve_gate_verify_on_ci(repo_slug="acme/sample"), "always")
            self.assertEqual(resolve_gate_verify_on_ci(repo_slug="missing-repo"), "never")
            for bad in (None, ""):
                with self.subTest(repos_json=bad):
                    repos = list_repos()
                    repos["acme-sample"]["gate_verify_on_ci"] = bad
                    save_settings({"repos": repos})
                    with self.assertRaises(ValueError):
                        resolve_gate_verify_on_ci(repo_slug="acme-sample")
                    self.assertEqual(resolve_gate_verify_on_ci(repo_slug="acme-sample", override="never"), "never")


class TestGateVerifyOnCiRegistry(unittest.TestCase):
    def test_editable_and_clearable(self):
        from factonio.repos import _CLEARABLE_REPO_FIELDS, EDITABLE_REPO_FIELDS

        self.assertIn("gate_verify_on_ci", EDITABLE_REPO_FIELDS)
        self.assertIn("gate_verify_on_ci", _CLEARABLE_REPO_FIELDS)

    def test_update_sets_clears_and_rejects_before_side_effects(self):
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            self.assertNotIn("gate_verify_on_ci", _store(home)["acme-sample"])
            res = update_repo("acme-sample", gate_verify_on_ci=" Always ")
            self.assertEqual((res["repo"]["gate_verify_on_ci"], res["updated_fields"]), ("always", ["gate_verify_on_ci"]))
            self.assertEqual(_store(home)["acme-sample"]["gate_verify_on_ci"], "always")
            for clear in (None, "inherit", "INHERIT"):
                with self.subTest(clear=clear):
                    update_repo("acme-sample", gate_verify_on_ci="never")
                    update_repo("acme-sample", gate_verify_on_ci=clear)
                    self.assertNotIn("gate_verify_on_ci", _store(home)["acme-sample"])
            update_repo("acme-sample", gate_verify_on_ci="never")
            before = _store(home)
            for bad in ("", "  ", "default", "sometimes", 1, True, ["auto"], {"v": "auto"}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    update_repo("acme-sample", merge_policy="ask", gate_verify_on_ci=bad)
            self.assertEqual(_store(home), before)

    def test_add_repo_sets_preserves_and_validates_first(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local = home / "dev" / "sample"
            with mock.patch("factonio.repos._run_gh") as gh, self.assertRaises(ValueError):
                add_repo("acme/sample", local_path=str(local), gate_verify_on_ci="")
            gh.assert_not_called()
            self.assertFalse(local.exists())
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

            self.assertEqual(_register(home, gate_verify_on_ci="never")["repo"]["gate_verify_on_ci"], "never")
            self.assertEqual(_register(home)["repo"]["gate_verify_on_ci"], "never")
            self.assertNotIn("gate_verify_on_ci", _register(home, gate_verify_on_ci=None)["repo"])
            self.assertNotIn("gate_verify_on_ci", _store(home)["acme-sample"])

    def test_dashboard_patch_maps_invalid_values_to_422(self):
        from fastapi import HTTPException

        from dashboard import plugin_api

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for bad in ("", 3, "sometimes"):
                with self.subTest(bad=bad), self.assertRaises(HTTPException) as ctx:
                    plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "gate_verify_on_ci": bad}, profile=None)
                self.assertEqual(ctx.exception.status_code, 422)
            plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "gate_verify_on_ci": "always"}, profile=None)
            self.assertEqual(_store(home)["acme-sample"]["gate_verify_on_ci"], "always")
            plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "gate_verify_on_ci": None}, profile=None)
            self.assertNotIn("gate_verify_on_ci", _store(home)["acme-sample"])


def _log(trail: Any, db: Path, receipt: dict[str, Any], **kw: Any) -> dict[str, Any]:
    kw.setdefault("workstream", "t1")
    kw.setdefault("repo_slug", "acme-sample")
    kw.setdefault("phase", "verify")
    kw.setdefault("why", "Mechanical Verification on the exact head")
    return trail.log_decision("mechanical_verify", evidence=receipt, result=receipt["status"], db_path=init_trail_store(db),
                              **kw)


class TestTrailReceipts(unittest.TestCase):
    def test_find_is_read_only_and_exact(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = home / "trail.db"
            find = dict(workstream="t1", repo_slug="acme-sample", target_mode="pr", head_sha=SHA, pr_number=7, db_path=db)
            self.assertIsNone(trail.find_mechanical_verify_receipt(**find))
            self.assertFalse(db.exists())

            older = _log(trail, db, _receipt())
            newest = _log(trail, db, _receipt(public_errors=["lint failed"]))
            _log(trail, db, _receipt(pr_number=8))
            _log(trail, db, _receipt(head_sha=OTHER_SHA))
            _log(trail, db, _receipt(), workstream="t2")
            _log(trail, db, _receipt(), repo_slug="other-repo")
            found = trail.find_mechanical_verify_receipt(**find)
            self.assertEqual(found["id"], newest["id"])
            self.assertEqual(found["evidence"]["status"], "fail")

            fix = trail.log_decision("mechanical_verify", workstream="t1", repo_slug="acme-sample", phase="verify",
                                     why="correction", evidence=_receipt(), result="pass", supersedes_id=newest["id"],
                                     db_path=db)
            self.assertEqual(trail.find_mechanical_verify_receipt(**find)["id"], fix["id"])
            self.assertNotEqual(older["id"], fix["id"])
            self.assertIsNone(trail.find_mechanical_verify_receipt(**{**find, "base_branch": "dev"}))
            self.assertEqual(trail.find_mechanical_verify_receipt(**{**find, "head_sha": SHA.upper(),
                                                                        "base_branch": "main"})["id"], fix["id"])

    def test_find_matches_the_unit_strictly(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            find = dict(workstream="t1", repo_slug="acme-sample", target_mode="pr", head_sha=SHA, pr_number=7, db_path=db)
            legacy = _log(trail, db, _receipt())
            api = _log(trail, db, {**_receipt(), "unit": "api"})
            unscoped = _log(trail, db, {**_receipt(), "unit": None})
            self.assertEqual(trail.find_mechanical_verify_receipt(**find, unit="api")["id"], api["id"])
            self.assertEqual(trail.find_mechanical_verify_receipt(**find, unit="API")["id"], api["id"])
            self.assertEqual(trail.find_mechanical_verify_receipt(**find)["id"], unscoped["id"])
            self.assertIsNone(trail.find_mechanical_verify_receipt(**find, unit="web"))
            only_api = home / "only-api.db"
            _log(trail, only_api, {**_receipt(), "unit": "api"})
            self.assertIsNone(trail.find_mechanical_verify_receipt(**{**find, "db_path": only_api}))
            self.assertNotEqual(legacy["id"], unscoped["id"])
            only_legacy = home / "only-legacy.db"
            old = _log(trail, only_legacy, _receipt())
            self.assertEqual(trail.find_mechanical_verify_receipt(**{**find, "db_path": only_legacy})["id"], old["id"])
            self.assertIsNone(trail.find_mechanical_verify_receipt(**{**find, "db_path": only_legacy}, unit="api"))
            for bad in ("", "a/b", "../api", "holdout-x", 3, True):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    trail.find_mechanical_verify_receipt(**find, unit=bad)

    def test_find_local_target_and_validation(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            local = _receipt(target_mode="local", pr_number=None, branch="feat/x", base_branch="main",
                             ci_gate=_ci(mode="local"))
            row = _log(trail, db, local)
            kw = dict(workstream="t1", repo_slug="acme-sample", target_mode="local", head_sha=SHA, db_path=db)
            self.assertEqual(trail.find_mechanical_verify_receipt(branch="feat/x", **kw)["id"], row["id"])
            self.assertIsNone(trail.find_mechanical_verify_receipt(branch="feat/y", **kw))
            self.assertIsNone(trail.find_mechanical_verify_receipt(
                workstream="t1", repo_slug="acme-sample", target_mode="pr", head_sha=SHA, pr_number=7, db_path=db))
            bad = ({"target_mode": "x"}, {"head_sha": "abc"}, {"branch": ""}, {"branch": None}, {"workstream": ""},
                   {"repo_slug": " "}, {"branch": "feat/x", "base_branch": ""}, {"branch": "a\x00b"})
            for over in bad:
                with self.subTest(over=over), self.assertRaises(ValueError):
                    trail.find_mechanical_verify_receipt(**{**kw, "branch": "feat/x", **over})
            with self.assertRaises(ValueError):
                trail.find_mechanical_verify_receipt(**{**kw, "target_mode": "pr", "pr_number": 0})

    def test_find_resolves_registered_repo_slug(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            db = init_trail_store(home / "trail.db")
            row = _log(trail, db, _receipt(), repo_slug="acme/sample")
            self.assertEqual(row["repo_slug"], "acme-sample")
            for slug in ("acme-sample", "acme/sample"):
                found = trail.find_mechanical_verify_receipt(workstream="t1", repo_slug=slug, target_mode="pr",
                                                                head_sha=SHA, pr_number=7, db_path=db)
                self.assertEqual(found["id"], row["id"], slug)

    def test_gate_summaries_are_public_typed_and_newest_per_target(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = home / "trail.db"
            self.assertEqual(trail.mechanical_verify_from_trail(["t1"], db_path=db), {})
            self.assertFalse(db.exists())
            _log(trail, db, _receipt(public_errors=["lint"]))
            newest_pr = _log(trail, db, _receipt())
            local = _receipt(target_mode="local", pr_number=None, branch="holdout-branch", base_branch="main",
                             ci_gate=_ci(mode="local"))
            _log(trail, db, local)
            _log(trail, db, _receipt(), workstream="holdout-workstream")
            trail.log_decision("mechanical_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="x",
                               evidence={"status": "pass", "target_mode": "pr", "pr_number": 9}, result="pass",
                               db_path=db)
            out = trail.mechanical_verify_from_trail(["t1", "t2", "holdout-workstream", "", None], db_path=db)
            self.assertEqual(set(out), {"t1", "t2"})
            self.assertEqual(out["t2"], [])
            by_target = {(g["target_mode"], g["pr_number"] or g["branch"]): g for g in out["t1"]}
            self.assertEqual(set(by_target), {("pr", 7), ("local", vocabulary.HOLDOUT_REDACTED)})
            pr_gate = by_target[("pr", 7)]
            self.assertEqual(pr_gate["decision_id"], newest_pr["id"])
            self.assertEqual({k: pr_gate[k] for k in ("status", "ok", "harness_present", "mechanical_checks",
                                                      "formal_spec", "gate_loosening", "scenario_count")},
                             {"status": "pass", "ok": True, "harness_present": True, "mechanical_checks": "pass",
                              "formal_spec": "pass", "gate_loosening": False, "scenario_count": 2})
            self.assertEqual(pr_gate["scenario_symptom_error_count"], 0)
            self.assertEqual(pr_gate["ci_gate"], {"policy": "auto", "required": False, "status": "skipped"})
            text = json.dumps(out)
            self.assertFalse(vocabulary.contains_holdout_reference(text))
            for leaked in ("changed_files", "validators.py", "public_errors", "scenario-01"):
                self.assertNotIn(leaked, text)

    def test_unreadable_trail_yields_empty(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            bad = home / "trail.db"
            bad.mkdir()
            self.assertEqual(trail.mechanical_verify_from_trail(["t1"], db_path=bad), {})
            self.assertIsNone(trail.find_mechanical_verify_receipt(
                workstream="t1", repo_slug="r", target_mode="pr", head_sha=SHA, pr_number=1, db_path=bad))


class TestTrailAuditSemantics(unittest.TestCase):
    def _kinds(self, audit: dict[str, Any], decision_id: str) -> list[str]:
        return [f["kind"] for f in audit["findings"] if f["decision_id"] == decision_id]

    def test_blocking_receipt_is_not_enacting_loosening_and_escalates_until_pass(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            blocked = _log(trail, db, _receipt(gate_loosening={"checked": True, "loosened": True,
                                                               "findings": ["skip_test added"]}),
                           why="Mechanical Verification blocked the PR: gate_loosening / skip_test detected")
            pending = _log(trail, db, _receipt(ci_gate=_ci("always", pr_gate_result=_gate(
                review_automation_running=True)), mechanical_checks={"status": "skipped"}), why="CI pending; skip_gate")
            self.assertEqual((blocked["result"], pending["result"]), ("fail", "pending"))
            audit = trail.audit_trail_evidence(workstream="t1", db_path=db)
            self.assertEqual(self._kinds(audit, blocked["id"]), ["unclosed_escalation"])
            self.assertEqual(self._kinds(audit, pending["id"]), [])
            attention = trail.query_decisions(workstream="t1", signal="attention", db_path=db)
            self.assertIn(blocked["id"], [r["id"] for r in attention])

            passed = _log(trail, db, _receipt())
            audit = trail.audit_trail_evidence(workstream="t1", db_path=db)
            self.assertEqual(self._kinds(audit, blocked["id"]), [])
            self.assertEqual(self._kinds(audit, passed["id"]), [])
            attention = [r["id"] for r in trail.query_decisions(workstream="t1", signal="attention", db_path=db)]
            self.assertIn(blocked["id"], attention)
            self.assertNotIn(passed["id"], attention)

    def test_truthy_override_key_is_still_flagged(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            row = _log(trail, db, {**_receipt(public_errors=["x"]), "skip_gate": True})
            self.assertIn("gate_loosening", self._kinds(trail.audit_trail_evidence(workstream="t1", db_path=db), row["id"]))

    def test_fail_result_escalates_for_any_decision(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            row = trail.log_decision("verify_diff", workstream="t1", phase="verify", why="diff rejected",
                                     evidence={"pr_number": 5}, result="fail", db_path=db)
            self.assertIn("unclosed_escalation",
                          self._kinds(trail.audit_trail_evidence(workstream="t1", db_path=db), row["id"]))
            trail.log_decision("land_change", workstream="t1", phase="merge", why="merged", evidence={"change_id": 5},
                               result="merged", db_path=db)
            self.assertEqual(self._kinds(trail.audit_trail_evidence(workstream="t1", db_path=db), row["id"]), [])


class TestTrailAuditGateLooseningOverrides(unittest.TestCase):
    """Only a receipt's structured, non-enacting `gate_loosening` check result is exempt (persisted trail.db)."""

    def _audit_kinds(self, receipt: dict[str, Any], result: str) -> list[str]:
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            row = trail.log_decision("mechanical_verify", workstream="t1", repo_slug="acme-sample", phase="verify",
                                     why="Mechanical Verification", evidence=receipt, result=result, db_path=db)
            audit = trail.audit_trail_evidence(workstream="t1", db_path=db)
        return [f["kind"] for f in audit["findings"] if f["decision_id"] == row["id"]]

    def test_scalar_truthy_override_is_flagged_on_every_result(self):
        for result in ("pass", "fail", "pending"):
            for value in (True, 1, "yes"):
                with self.subTest(result=result, value=value):
                    minimal = {"pr_number": 7, "gate_loosening": value}
                    self.assertIn("gate_loosening", self._audit_kinds(minimal, result))
                    full = {**_receipt(), "status": result, "gate_loosening": value}
                    self.assertIn("gate_loosening", self._audit_kinds(full, result))

    def test_passing_receipt_reporting_loosening_is_flagged(self):
        for check in ({"checked": True, "loosened": True, "findings": ["skip_test added"]},
                      {"checked": True, "loosened": "yes", "findings": []}, {"checked": True, "findings": []}):
            with self.subTest(check=check):
                receipt = {**_receipt(), "gate_loosening": check}
                self.assertIn("gate_loosening", self._audit_kinds(receipt, "pass"))

    def test_structured_clean_or_blocking_check_is_exempt(self):
        clean = {"checked": True, "loosened": False, "findings": []}
        loosened = {"checked": True, "loosened": True, "findings": ["skip_test added"]}
        self.assertEqual(self._audit_kinds(_receipt(gate_loosening=clean), "pass"), [])
        for result in ("fail", "pending"):
            for check in (clean, loosened):
                with self.subTest(result=result, check=check):
                    receipt = {**_receipt(), "status": result, "gate_loosening": check}
                    self.assertNotIn("gate_loosening", self._audit_kinds(receipt, result))


class TestTrailAuditFailTargetScope(unittest.TestCase):
    """A `fail` escalation closes only on a later pass/merged/published row for the exact same target."""

    def _unclosed(self, failing: dict[str, Any], resolving: dict[str, Any], **resolve_kw: Any) -> bool:
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            row = _log(trail, db, failing)
            self.assertEqual(row["result"], "fail")
            kw: dict[str, Any] = {"workstream": "t1", "repo_slug": "acme-sample", "phase": "verify", "why": "resolved"}
            kw.update(resolve_kw)
            trail.log_decision(kw.pop("decision", "mechanical_verify"), evidence=resolving,
                               result=kw.pop("result", "pass"), db_path=db, **kw)
            audit = trail.audit_trail_evidence(workstream="t1", db_path=db)
        return "unclosed_escalation" in [f["kind"] for f in audit["findings"] if f["decision_id"] == row["id"]]

    def _local(self, branch: str, base: str = "main", **over: Any) -> dict[str, Any]:
        return _receipt(target_mode="local", pr_number=None, branch=branch, base_branch=base,
                        ci_gate=_ci(mode="local"), **over)

    def test_pr_targets(self):
        failing = _receipt(public_errors=["lint failed"])
        self.assertTrue(self._unclosed(failing, _receipt(pr_number=8)))
        self.assertFalse(self._unclosed(failing, _receipt(pr_number=7)))
        self.assertFalse(self._unclosed(failing, {"change_id": 7}, decision="land_change", phase="merge",
                                        result="merged"))
        self.assertTrue(self._unclosed(failing, {**_receipt(), "pr_number": True}))
        self.assertTrue(self._unclosed(failing, {**_receipt(), "pr_number": "7"}))
        self.assertTrue(self._unclosed(failing, _receipt(), repo_slug="other-repo"))
        self.assertTrue(self._unclosed(failing, {"pr_number": 7}, decision="note", result="resolved"))

    def test_shared_card_does_not_close_a_different_target(self):
        failing = _receipt(public_errors=["lint failed"])
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            row = _log(trail, db, failing, card_id="c1")
            _log(trail, db, _receipt(pr_number=8), card_id="c1")
            kinds = [f["kind"] for f in trail.audit_trail_evidence(workstream="t1", db_path=db)["findings"]
                     if f["decision_id"] == row["id"]]
        self.assertIn("unclosed_escalation", kinds)

    def test_local_branch_targets(self):
        failing = self._local("feat-a", public_errors=["lint failed"])
        self.assertTrue(self._unclosed(failing, self._local("feat-b")))
        self.assertFalse(self._unclosed(failing, self._local("feat-a")))
        self.assertTrue(self._unclosed(failing, self._local("feat-a", base="dev")))
        self.assertTrue(self._unclosed(failing, _receipt(pr_number=7, branch="feat-a")))

    def test_targetless_fail_closes_only_on_same_card(self):
        failing = {"verdict": "fail"}
        self.assertTrue(self._unclosed(failing | {"status": "fail"}, {"pr_number": 8}))
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            row = trail.log_decision("verify_diff", workstream="t1", repo_slug="acme-sample", phase="verify", why="x",
                                     evidence=failing, result="fail", card_id="c1", db_path=db)
            trail.log_decision("verify_diff", workstream="t1", repo_slug="acme-sample", phase="verify", why="y",
                               evidence={"verdict": "pass"}, result="pass", card_id="c2", db_path=db)
            audit = trail.audit_trail_evidence(workstream="t1", db_path=db)
            self.assertIn(row["id"], [f["decision_id"] for f in audit["findings"]])
            trail.log_decision("verify_diff", workstream="t1", repo_slug="acme-sample", phase="verify", why="z",
                               evidence={"verdict": "pass"}, result="pass", card_id="c1", db_path=db)
            audit = trail.audit_trail_evidence(workstream="t1", db_path=db)
            self.assertNotIn("unclosed_escalation",
                             [f["kind"] for f in audit["findings"] if f["decision_id"] == row["id"]])


# -- End-to-end gate on real git worktrees -----------------------------------------------------------

def _harness_removal_repo(home: Path, *removed: str) -> tuple[Path, str]:
    """``(repo, head_sha)``: a harnessed ``main`` (also ``origin/main``) and a ``feat`` branch deleting ``removed``."""
    repo = _harnessed_repo(home)
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, "svc/core.py", "X = 1\n")
    for name in removed:
        _git(repo, "rm", "-q", f".factonio/{name}")
    head = _commit_all(repo, "drop the harness")
    _git(repo, "checkout", "-q", "main")
    return repo, head


def _stacked_removal_repo(home: Path) -> tuple[Path, str]:
    """``(repo, head_sha)``: ``main`` (= ``origin/main``) predates the harness, ``stack-base`` (= ``origin/stack-base``)
    adds it with required hooks, and ``feat``, stacked on ``stack-base``, deletes the whole ``.factonio/``."""
    repo = _harnessed_repo(home)
    harnessed = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "stack-base", harnessed)
    _git(repo, "update-ref", "refs/remotes/origin/stack-base", harnessed)
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "-b", "feat", "stack-base")
    _write(repo, "svc/core.py", "X = 1\n")
    _git(repo, "rm", "-r", "-q", ".factonio")
    head = _commit_all(repo, "drop the stack base's harness")
    _git(repo, "checkout", "-q", "main")
    return repo, head


_REMOVALS = (("verify.md", "harness.json"), ("verify.md",), ("harness.json",))


def _holdout(files: dict[str, str], workstream: str = WORKSTREAM) -> Path:
    from factonio.config.config import holdout_dir_path

    top = holdout_dir_path(workstream)
    for rel, text in files.items():
        _write(top, rel, text)
    return top


def _green(sha: str, **over: Any) -> dict[str, Any]:
    return {"ok": True, "head_sha": sha, "base_branch": "main", "contexts_truncated": False,
            "checks": {"passed": ["ci"], "failed": [], "pending": []}, "head_rollup_state": "SUCCESS",
            "approval_gates": [], "review_automation_running": False, **over}


class _GateStub:
    """A recording `inspect_pr_gate` stand-in."""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result, self.calls = result, 0

    def __call__(self, full_repo: str, pr: int, **kw: Any) -> dict[str, Any]:
        self.calls += 1
        return dict(self.result)


class _RunnerSpy:
    """Wraps the real `run_mechanical_verify_local` and counts invocations."""

    def __init__(self, override: Optional[dict[str, Any]] = None) -> None:
        self.calls, self.override = 0, override

    def __call__(self, repo_spec: str, **kw: Any) -> dict[str, Any]:
        from factonio.harness import run_mechanical_verify_local

        self.calls += 1
        res = run_mechanical_verify_local(repo_spec, **kw)
        return {**res, **(self.override or {})}


def _receipt_rows(workstream: str = WORKSTREAM) -> list[dict[str, Any]]:
    return _trail_rows("mechanical_verify", workstream)


def _offline() -> Any:
    """No network: `add` registers with offline remote info instead of `gh api`."""
    from factonio.repos.registry import _offline_remote_info

    return mock.patch("factonio.repos.inspect_github_repo", side_effect=_offline_remote_info)


class _GitFault:
    """Wraps the harness `run_git` seam: git commands starting with any ``failing`` prefix exit 1 without running."""

    def __init__(self, *failing: tuple[str, ...]) -> None:
        from factonio.harness import run_git

        self.real, self.failing, self.failed = run_git, failing, []

    def __call__(self, args: list[str], **kw: Any) -> Any:
        import subprocess

        if any(tuple(args[:len(f)]) == f for f in self.failing):
            self.failed.append(tuple(args[:2]))
            return subprocess.CompletedProcess(["git", *args], 1, "", "injected failure")
        return self.real(args, **kw)

    def patch(self) -> Any:
        return mock.patch("factonio.harness.run_git", side_effect=self)


def _rendezvous_feature_repo(home: Path) -> tuple[Path, Path, str]:
    """``(repo, markers, head_sha)``: `_feature_repo`'s shape over a harness whose two hooks wait for each other."""
    repo, markers = _rendezvous_repo(home)
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, "svc/core.py", "X = 1\n")
    head = _commit_all(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    return repo, markers, head


class TestMechanicalVerifyParallelHooks(unittest.TestCase):
    """`run_mechanical_verify_local` runs the hooks concurrently whenever `check_harness` accepts ``parallel_hooks``."""

    def test_rendezvous_hooks_overlap_with_serialized_progress_and_no_checkout_writes(self):
        import threading
        import time

        from factonio.harness import run_mechanical_verify_local

        gate = threading.Lock()
        events: list[dict[str, Any]] = []
        overlapped: list[dict[str, Any]] = []

        def progress(event: dict[str, Any]) -> None:
            if not gate.acquire(blocking=False):
                overlapped.append(event)
                return
            try:
                time.sleep(0.01)  # widen the window an unserialized concurrent delivery would hit
                events.append(event)
            finally:
                gate.release()

        with isolated_hermes_home(stores=True) as home, mock.patch("os.cpu_count", return_value=4):
            repo, markers, head = _rendezvous_feature_repo(home)
            before = (_git(repo, "worktree", "list", "--porcelain"), _git(repo, "status", "--porcelain", "--ignored"),
                      _git(repo, "rev-parse", "HEAD"))
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main", progress_cb=progress)
            after = (_git(repo, "worktree", "list", "--porcelain"), _git(repo, "status", "--porcelain", "--ignored"),
                     _git(repo, "rev-parse", "HEAD"))
            self.assertEqual(before, after)
            self.assertEqual(res["mechanical_checks"]["status"], "pass", res)
            self.assertEqual([(h["name"], h["ok"]) for h in res["hook_results"]], [("arch", True), ("props", True)])
            self.assertEqual([h["name"] for h in res["required_hooks"]], ["arch", "props"])
            self.assertEqual(sorted(p.name for p in markers.iterdir()), ["arch", "props"])
        self.assertEqual(overlapped, [])
        for kind in ("hook_started", "hook_finished"):
            self.assertEqual(sorted(e["name"] for e in events if e.get("event") == kind), ["arch", "props"])

    def test_forwards_parallel_hooks_and_keeps_fixed_signature_doubles(self):
        from factonio.harness import run_mechanical_verify_local
        from factonio.harness.check import check_harness as real

        seen: list[dict[str, Any]] = []

        def spy(repo_spec: str, **kwargs: Any) -> dict[str, Any]:
            seen.append({k: getattr(v, "runner_id", v) for k, v in kwargs.items() if k not in ("base_ref", "approval_key", "cache_root")})
            return real(repo_spec, **kwargs)

        def fixed(repo_spec: str, *, run_doctor: bool, run_hooks: bool, run_read_only_probes: bool, base_ref: Any,
                  progress_cb: Any) -> dict[str, Any]:
            seen.append({"fixed": True})
            return real(repo_spec, run_doctor=run_doctor, run_hooks=run_hooks, run_read_only_probes=run_read_only_probes, base_ref=base_ref,
                        progress_cb=progress_cb)

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            for double in (spy, fixed):
                with mock.patch("factonio.harness.check_harness", double):
                    res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
                self.assertEqual(res["mechanical_checks"]["status"], "pass", res)
        self.assertEqual(seen, [{"run_doctor": True, "run_hooks": True, "run_read_only_probes": True, "progress_cb": None,
                                 "parallel_hooks": True, "run_setup": False, "runner_session": "host"}, {"fixed": True}])


class TestRunMechanicalVerifyLocal(unittest.TestCase):
    def test_exact_head_in_a_throwaway_worktree_leaves_the_checkout_untouched(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            marker = home / "ran.txt"
            top = _holdout({"check_one.py": f"open({str(marker)!r}, 'w').write('x')\n", "story.md": "x"})
            before = (_git(repo, "worktree", "list", "--porcelain"), _git(repo, "status", "--porcelain"),
                      _git(repo, "rev-parse", "HEAD"))
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main", holdout_dir=top)
            after = (_git(repo, "worktree", "list", "--porcelain"), _git(repo, "status", "--porcelain"),
                     _git(repo, "rev-parse", "HEAD"))
            self.assertEqual(before, after)
            self.assertFalse((repo / "svc" / "core.py").exists(), "the registered checkout stays on main")
            self.assertTrue(res["harness_present"])
            duration = res["mechanical_checks"].pop("duration_s")  # additive Mechanical Verification wall-clock timing
            self.assertTrue(isinstance(duration, float) and duration >= 0, duration)
            self.assertEqual(res["mechanical_checks"], {"status": "pass", "ran": True, "ok": True, "harness_valid": True,
                                                    "doctor_ok": True, "hooks_ok": True, "read_only_probes_ok": True,
                                                    "formal_specs_in_sync": True})
            self.assertEqual(res["scenarios"], [{"name": "scenario-01", "executable": False},
                                                {"name": "scenario-02", "executable": False}])
            self.assertFalse(marker.exists(), "Mechanical Verification never executes a hidden scenario")
            self.assertNotIn("scenario_symptom_errors", res)
            self.assertEqual(res["changed_files"], ["svc/core.py"])
            self.assertEqual(res["gate_loosening"], {"checked": True, "loosened": False, "findings": []})
            self.assertEqual([h["name"] for h in res["hook_results"]], ["arch", "props"])

    def test_failing_or_mutating_script_never_runs(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=False)
            marker = home / "ran.txt"
            top = _holdout({"secret_probe_name.py": f"open({str(marker)!r}, 'w').write('x')\nraise SystemExit(3)\n",
                            "secret_probe_name.sh": f"touch {str(marker)!r}\nexit 3\n"})
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main", holdout_dir=top)
            self.assertFalse(res["harness_present"])
            self.assertEqual((res["mechanical_checks"]["status"], res["public_errors"]), ("skipped", []))
            self.assertEqual(res["scenarios"], [{"name": "scenario-01", "executable": False},
                                                {"name": "scenario-02", "executable": False}])
            self.assertFalse(marker.exists())
            blob = json.dumps(res)
            for leak in ("secret_probe_name", str(top), "holdout"):
                self.assertNotIn(leak, blob)

    def test_unharnessed_head_without_scenarios_is_skipped(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=False)
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
            self.assertEqual(res["mechanical_checks"]["status"], "skipped")
            self.assertTrue(res["mechanical_checks"]["ok"])
            self.assertEqual(res["formal_spec"]["status"], "skipped")
            self.assertEqual(res["gate_loosening"], {"checked": True, "loosened": False, "findings": []})
            self.assertEqual(res["public_errors"], [])

    def test_removed_harness_is_gate_loosening_and_fails_closed(self):
        from factonio.harness import run_mechanical_verify_local

        for removed in _REMOVALS:
            with self.subTest(removed=removed), isolated_hermes_home(stores=True) as home:
                repo, head = _harness_removal_repo(home, *removed)
                res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/remotes/origin/main")
                gate = res["gate_loosening"]
                self.assertEqual((gate["checked"], gate["loosened"]), (True, True))
                for name in removed:
                    self.assertTrue(any(f".factonio/{name}" in f and "removed" in f for f in gate["findings"]),
                                    gate["findings"])
                mechanical_checks = res["mechanical_checks"]
                self.assertEqual((mechanical_checks["status"], mechanical_checks["ok"]), ("fail", False))
                for finding in gate["findings"]:
                    self.assertIn(finding, res["public_errors"])

    def test_missing_commit_and_unpinned_harness_fail_closed(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, _ = _feature_repo(home)
            missing = run_mechanical_verify_local(str(repo), head_sha="f" * 40, base_ref="refs/heads/main")
            self.assertEqual(missing["mechanical_checks"]["status"], "fail")
            self.assertIn("not available", missing["public_errors"][0])
            unpinned = run_mechanical_verify_local(str(repo), head_sha=None)
            self.assertEqual(unpinned["mechanical_checks"]["status"], "fail")
            with self.assertRaises(ValueError):
                run_mechanical_verify_local(str(repo), head_sha="abc123")

    def test_unharnessed_git_repo_fails_closed_when_the_exact_commit_is_unavailable(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, _ = _feature_repo(home, harness=False)
            missing = run_mechanical_verify_local(str(repo), head_sha="f" * 40, base_ref="refs/heads/main")
            self.assertEqual((missing["mechanical_checks"]["status"], missing["mechanical_checks"]["ok"]), ("fail", False))
            self.assertFalse(missing["harness_present"])
            self.assertIn("not available", missing["public_errors"][0])
            unpinned = run_mechanical_verify_local(str(repo), head_sha=None)
            self.assertEqual(unpinned["mechanical_checks"]["status"], "fail")

    def test_clone_or_checkout_failure_fails_closed_with_or_without_a_harness(self):
        import tempfile

        from factonio.harness import run_mechanical_verify_local

        for step in (("-c", "core.hooksPath=/dev/null", "init"), ("-c", "core.hooksPath=/dev/null", "checkout"),
                     ("update-ref",)):
            for harness in (False, True):
                with self.subTest(step=step[-1], harness=harness), isolated_hermes_home(stores=True) as home:
                    repo, _, head = _feature_repo(home, harness=harness)
                    scratch = home / "mechanical-verify-tmp"
                    scratch.mkdir()
                    fault = _GitFault(step)
                    with fault.patch(), mock.patch.object(tempfile, "tempdir", str(scratch)):
                        res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
                    self.assertEqual(len(fault.failed), 1)
                    self.assertEqual((res["mechanical_checks"]["status"], res["mechanical_checks"]["ok"]), ("fail", False))
                    self.assertEqual(res["public_errors"],
                                     [f"could not check out {head[:12]} in a private throwaway clone"])
                    self.assertEqual(list(scratch.iterdir()), [], "partial clone rolled back")

    def test_unborrowable_object_store_fails_closed_and_rolls_back(self):
        import tempfile
        from pathlib import Path

        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=True)
            scratch = home / "mechanical-verify-tmp"
            scratch.mkdir()
            with mock.patch.object(Path, "write_text", side_effect=OSError(28, "No space left on device")), \
                    mock.patch.object(tempfile, "tempdir", str(scratch)):
                res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
            self.assertEqual((res["mechanical_checks"]["status"], res["public_errors"]),
                             ("fail", [f"could not check out {head[:12]} in a private throwaway clone"]))
            self.assertEqual(list(scratch.iterdir()), [], "partial clone rolled back")

    def test_registered_hooks_never_run_and_a_failed_checkout_rolls_back_the_partial_clone(self):
        import os
        import tempfile

        from factonio.harness import run_mechanical_verify_local
        from factonio.orchestrator import spawn_verification_pair

        for harness in (False, True):
            with self.subTest(harness=harness), isolated_hermes_home(stores=True) as home:
                repo, _, head = _feature_repo(home, harness=harness)
                _register_repo(repo)
                marker = home / "hook_ran"
                hook_body = f"#!/bin/sh\ntouch {str(marker)!r}\nexit 1\n"
                for rel in ("hooks/post-checkout", "custom-hooks/post-checkout"):
                    hook = repo / ".git" / rel
                    hook.parent.mkdir(parents=True, exist_ok=True)
                    hook.write_text(hook_body, encoding="utf-8")
                    os.chmod(hook, 0o755)
                _git(repo, "config", "core.hooksPath", str(repo / ".git" / "custom-hooks"))
                before = _git(repo, "worktree", "list", "--porcelain")
                scratch = home / "mechanical-verify-tmp"
                scratch.mkdir()
                with mock.patch.object(tempfile, "tempdir", str(scratch)):
                    res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
                    self.assertEqual(list(scratch.iterdir()), [], "temp dir left behind")
                    self.assertEqual(res["mechanical_checks"]["ok"], True, res["public_errors"])
                    fault = _GitFault(("-c", "core.hooksPath=/dev/null", "checkout"))
                    with fault.patch():
                        failed = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
                        spawned = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
                    self.assertEqual(list(scratch.iterdir()), [], "partial clone left behind")
                self.assertFalse(marker.exists(), "registered post-checkout / core.hooksPath hooks never run")
                self.assertEqual((failed["mechanical_checks"]["status"], failed["mechanical_checks"]["ok"]), ("fail", False))
                self.assertIn("could not check out", failed["public_errors"][0])
                self.assertNotIn("cleanup failed", failed["public_errors"][0])
                self.assertEqual((spawned["ok"], spawned["mechanical_verify_status"]), (False, "fail"))
                self.assertEqual((spawned["spawned_cards"], _task_count()), ([], 0))
                self.assertEqual(_git(repo, "worktree", "list", "--porcelain"), before)

    def test_failed_teardown_fails_closed(self):
        import shutil
        import tempfile

        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=False)
            scratch = home / "mechanical-verify-tmp"
            scratch.mkdir()
            with mock.patch.object(tempfile, "tempdir", str(scratch)):
                # the reusable slot is wiped relative to its directory fd: its first rmdir fails the teardown
                with mock.patch("factonio.harness.work_root.os.rmdir", side_effect=PermissionError) as rmdir:
                    res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
                self.assertEqual(rmdir.call_count, 1)
                mechanical_checks = res["mechanical_checks"]
                self.assertEqual((mechanical_checks["status"], mechanical_checks["ok"]), ("fail", False))
                self.assertEqual(res["public_errors"], ["Mechanical Verification worktree cleanup failed."])
                for left in scratch.iterdir():
                    shutil.rmtree(left)
                clean = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
                self.assertEqual((clean["mechanical_checks"]["status"], clean["mechanical_checks"]["ok"]), ("skipped", True))
                self.assertEqual(list(scratch.iterdir()), [])
            self.assertNotIn("prunable", _git(repo, "worktree", "list", "--porcelain"))

    def test_non_git_directory_skips_only_without_a_harness(self):
        from factonio.harness import bootstrap_verify_harness, run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            plain = home / "plain"
            plain.mkdir()
            self.assertEqual(run_mechanical_verify_local(str(plain), head_sha=PR_SHA)["mechanical_checks"]["status"], "skipped")
            top = _holdout({"check.py": "pass\n"})
            res = run_mechanical_verify_local(str(plain), head_sha=PR_SHA, holdout_dir=top)
            self.assertEqual((res["mechanical_checks"]["status"], res["scenarios"]),
                             ("skipped", [{"name": "scenario-01", "executable": False}]))
            bootstrap_verify_harness(str(plain), hooks=[{"name": "arch", "kind": "architecture", "command": "true"}])
            harnessed = run_mechanical_verify_local(str(plain), head_sha=PR_SHA)
            self.assertEqual((harnessed["mechanical_checks"]["status"], harnessed["harness_present"]), ("fail", True))

    def test_unresolvable_base_ref_fails_a_harnessed_head(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/nope")
            self.assertEqual(res["mechanical_checks"]["status"], "fail")
            self.assertTrue(any("base ref" in e for e in res["public_errors"]))


class TestRunMechanicalVerify(unittest.TestCase):
    def test_local_pass_logs_one_pinned_receipt_and_reuses_it(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo, publish_policy="ask")
            spy = _RunnerSpy()
            first = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy)
            self.assertEqual((first["status"], first["ok"], first["reused"]), ("pass", True, False))
            self.assertEqual(first["receipt"]["ci_gate"]["status"], "skipped")
            rows = _receipt_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["phase"], rows[0]["result"], rows[0]["id"]), ("verify", "pass", first["decision_id"]))
            self.assertEqual(rows[0]["evidence"]["head_sha"], head)
            self.assertEqual((rows[0]["evidence"]["branch"], rows[0]["evidence"]["base_branch"]), ("feat", "main"))
            again = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy)
            self.assertEqual((again["reused"], again["decision_id"], spy.calls), (True, first["decision_id"], 1))
            forced = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy,
                                              force_rerun=True)
            self.assertEqual((forced["reused"], spy.calls, len(_receipt_rows())), (False, 2, 2))

    def test_new_head_sha_invalidates_the_receipt(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            spy = _RunnerSpy()
            run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy)
            _git(repo, "checkout", "-q", "feat")
            _write(repo, "svc/core.py", "X = 2\n")
            new_head = _commit_all(repo, "next")
            _git(repo, "checkout", "-q", "main")
            res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=new_head, run_mechanical_checks_fn=spy)
            self.assertEqual((res["reused"], res["head_sha"], spy.calls), (False, new_head, 2))

    def test_local_head_drift_fails_without_running(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, base, _ = _feature_repo(home)
            _register_repo(repo)
            spy = _RunnerSpy()
            res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=base, run_mechanical_checks_fn=spy)
            self.assertEqual((res["status"], spy.calls), ("fail", 0))
            self.assertIn("head_drift", res["public_errors"][0])

    def test_local_branch_drift_after_a_cached_pass_fails_closed_with_zero_cards(self):
        from factonio.orchestrator import run_mechanical_verify, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            spy = _RunnerSpy()
            first = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy)
            self.assertEqual(first["status"], "pass")
            _git(repo, "checkout", "-q", "feat")
            _write(repo, "svc/core.py", "X = 3\n")
            _commit_all(repo, "moved on")
            _git(repo, "checkout", "-q", "main")
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy)
            self.assertEqual((res["ok"], res["blocked_by"], res["mechanical_verify_status"]),
                             (False, "mechanical_verification", "fail"))
            self.assertFalse(res["reused"])
            self.assertIn("head_drift", res["public_errors"][0])
            self.assertEqual((res["spawned_cards"], _task_count(), spy.calls), ([], 0, 1))
            self.assertEqual([r["result"] for r in _receipt_rows()], ["fail", "pass"])

    def test_ci_pre_gate_matrix(self):
        from factonio.orchestrator import run_mechanical_verify

        cases = [  # (policy, rigor, CI required on a PR)
            ("auto", "standard", False), ("auto", "high", True), ("always", "standard", True),
            ("always", "high", True), ("never", "standard", False), ("never", "high", False),
        ]
        for policy, rigor, required in cases:
            with self.subTest(policy=policy, rigor=rigor), isolated_hermes_home(stores=True) as home:
                repo, _, head = _feature_repo(home)
                _register_repo(repo, gate_verify_on_ci=policy)
                red = _GateStub(_green(head, checks={"passed": [], "failed": ["ci"], "pending": []}))
                spy = _RunnerSpy()
                res = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, rigor=rigor, pr_gate_fn=red,
                                               run_mechanical_checks_fn=spy)
                self.assertEqual((red.calls, res["ci_required"]), (1, required),
                                 "a PR's actual base is always resolved from live metadata")
                self.assertEqual(res["status"], "fail" if required else "pass")
                self.assertEqual(spy.calls, 0 if required else 1, "a failing required CI skips local compute")
                local = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, rigor=rigor,
                                                 pr_gate_fn=red, run_mechanical_checks_fn=spy)
                self.assertEqual((local["status"], local["receipt"]["ci_gate"]["status"]), ("pass", "skipped"))
                self.assertEqual(red.calls, 1, "local targets never query remote CI")

    def test_pending_ci_then_settled_ci_logs_a_fresh_receipt(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo, gate_verify_on_ci="always")
            gate = _GateStub(_green(head, checks={"passed": [], "failed": [], "pending": ["ci"]}))
            pending = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, pr_gate_fn=gate)
            self.assertEqual((pending["status"], pending["ok"]), ("pending", False))
            self.assertEqual(pending["receipt"]["mechanical_checks"]["status"], "skipped")
            gate.result = _green(head)
            settled = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, pr_gate_fn=gate)
            self.assertEqual((settled["status"], settled["reused"]), ("pass", False))
            self.assertEqual([r["result"] for r in _receipt_rows()], ["pass", "pending"])

    def test_receipt_without_ci_is_upgraded_with_live_ci_without_rerunning(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            spy, gate = _RunnerSpy(), _GateStub(_green(head))
            std = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, run_mechanical_checks_fn=spy, pr_gate_fn=gate)
            self.assertEqual((std["receipt"]["ci_gate"]["status"], gate.calls), ("skipped", 1))
            self.assertEqual(std["receipt"]["ci_gate"]["checks_passed"], 0, "a skipped CI pre-gate counts nothing")
            high = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, rigor="high", run_mechanical_checks_fn=spy,
                                            pr_gate_fn=gate)
            self.assertEqual((high["status"], high["receipt"]["ci_gate"]["status"], spy.calls), ("pass", "pass", 1))
            self.assertNotEqual(high["decision_id"], std["decision_id"])
            self.assertEqual(len(_receipt_rows()), 2)

    def test_pr_head_sha_resolved_from_the_live_gate_and_mismatch_fails(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo, gate_verify_on_ci="always")
            res = run_mechanical_verify("acme/svc", WORKSTREAM, 7, pr_gate_fn=_GateStub(_green(head)))
            self.assertEqual((res["status"], res["head_sha"]), ("pass", head))
            other = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha="e" * 40,
                                             pr_gate_fn=_GateStub(_green(head)))
            self.assertEqual(other["status"], "fail")

    def test_harness_failures_fail_the_gate(self):
        from factonio.orchestrator import run_mechanical_verify

        overrides = {
            "mechanical_checks": {"mechanical_checks": {"status": "fail", "ran": True, "ok": False, "hooks_ok": False}},
            "formal": {"formal_spec": {"status": "fail", "in_sync": False, "checked": True, "hook_count": 1}},
            "gate_loosening": {"gate_loosening": {"checked": True, "loosened": True, "findings": ["loosened"]}},
        }
        for label, override in overrides.items():
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                repo, _, head = _feature_repo(home)
                _register_repo(repo)
                res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head,
                                               run_mechanical_checks_fn=_RunnerSpy(override))
                self.assertEqual((res["status"], res["ok"]), ("fail", False))
                self.assertTrue(res["reasons"])
                self.assertEqual(_receipt_rows()[0]["result"], "fail")

    def test_receipt_and_result_are_barrier_safe(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            top = _holdout({"leaky_name_check.py": "print(open(__file__).read()); raise SystemExit(1)\n"})
            leak = {"public_errors": [f"hook printed {top}/leaky_name_check.py"]}
            res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head,
                                           run_mechanical_checks_fn=_RunnerSpy(leak))
            self.assertEqual(res["status"], "fail")
            self.assertNotIn("scenario_symptom_errors", res)
            self.assertEqual(res["receipt"]["scenarios"], [{"name": "scenario-01", "executable": False}])
            for blob in (json.dumps(res), json.dumps(_receipt_rows()[0]["evidence"])):
                self.assertNotIn("leaky_name_check", blob)
                self.assertNotIn("holdout", blob)

    def test_invalid_inputs_raise_before_anything_runs(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            for kwargs in ({"gate_verify_on_ci": "sometimes"}, {"gate_verify_on_ci": ""}, {"rigor": "extreme"}):
                with self.subTest(**kwargs), self.assertRaises(ValueError):
                    run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, **kwargs)
            with self.assertRaises(ValueError):
                run_mechanical_verify("acme/svc", WORKSTREAM, 7, branch="feat", head_sha=head)
            self.assertEqual(_receipt_rows(), [])


class TestSpawnGate(unittest.TestCase):
    def test_fail_and_pending_spawn_zero_cards(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo, gate_verify_on_ci="always")
            for checks, status in (({"passed": [], "failed": ["ci"], "pending": []}, "fail"),
                                   ({"passed": [], "failed": [], "pending": ["ci"]}, "pending")):
                with self.subTest(status):
                    res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head,
                                                  pr_gate_fn=_GateStub(_green(head, checks=checks)))
                    self.assertEqual((res["ok"], res["blocked_by"], res["mechanical_verify_status"]),
                                     (False, "mechanical_verification", status))
                    self.assertEqual(res["spawned_cards"], [])
                    self.assertIsNone(res["verify_code_task_id"])
                    self.assertEqual(res["mechanical_verify_receipt"]["status"], status)
                    self.assertTrue(res["mechanical_verify_reasons"])
                    self.assertEqual(_task_count(), 0)
            self.assertEqual(_trail_rows("spawn_verify", WORKSTREAM), [])

    def test_high_rigor_panel_is_gated_too(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            red = _GateStub(_green(head, checks={"passed": [], "failed": ["ci"], "pending": []}))
            res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, rigor="high", panel_models=TWO_VENDORS,
                                          pr_gate_fn=red)
            self.assertEqual((res["ok"], res["mechanical_verify_status"], _task_count()), (False, "fail", 0))
            ok = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, rigor="high", panel_models=TWO_VENDORS,
                                         pr_gate_fn=_GateStub(_green(head)))
            self.assertTrue(ok["ok"], ok)
            self.assertEqual(len(ok["spawned_cards"]), 4)
            for lane in ok["panel"]["lanes"]:
                for key in ("verify_code_task_id", "verify_behavior_task_id"):
                    self.assertIn("## Mechanical Verification Receipt", _get_task(lane[key]).body)

    def test_mechanical_checks_failure_blocks_with_actionable_public_errors(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            bad = {"mechanical_checks": {"status": "fail", "ran": True, "ok": False, "hooks_ok": False},
                   "public_errors": ["Required hook 'arch' failed"]}
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head,
                                          run_mechanical_checks_fn=_RunnerSpy(bad))
            self.assertEqual((res["ok"], res["blocked_by"], _task_count()), (False, "mechanical_verification", 0))
            self.assertEqual(res["public_errors"], ["Required hook 'arch' failed"])

    def test_mechanical_only_logs_a_receipt_without_cards(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head, mechanical_only=True)
            self.assertEqual((res["ok"], res["status"], res["mechanical_only"]), (True, "pass", True))
            self.assertEqual((res["spawned_cards"], _task_count()), ([], 0))
            self.assertEqual(res["mechanical_verify_decision_id"], _receipt_rows()[0]["id"])

    def test_pass_stamps_receipt_on_both_cards(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
            self.assertTrue(res["ok"], res)
            did = res["mechanical_verify_decision_id"]
            diff = _get_task(res["verify_code_task_id"]).body
            bb = _get_task(res["verify_behavior_task_id"]).body
            for body in (diff, bb):
                self.assertIn("## Mechanical Verification Receipt", body)
                self.assertIn(f"`{did}`", body)
                self.assertIn(f"pinned to head `{head}`", body)
            self.assertIn("### Mechanical Verification (Passed — Do Not Re-Run)", diff)
            self.assertIn("Do NOT re-run unit tests, `ruff`, `mypy`", diff)
            stamp = diff[diff.index("## Mechanical Verification Receipt"):]
            self.assertNotIn(".factonio", stamp)
            self.assertNotIn("holdout", stamp)
            self.assertIn("### Mechanical Verification (Passed — Exploratory Checks Only)", bb)
            self.assertIn("Do NOT re-run the baseline already proven on this head", bb)
            self.assertNotIn("--run-hooks", bb, "Mechanical Verification already proved the hooks on this head")
            row = _trail_rows("spawn_verify", WORKSTREAM)[0]
            self.assertEqual(row["evidence"]["mechanical_verify_decision_id"], did)
            self.assertEqual(row["evidence"]["mechanical_verify"]["status"], "pass")
            self.assertEqual(sorted(res["spawned_cards"]), sorted([res["verify_code_task_id"],
                                                                   res["verify_behavior_task_id"]]))

    def test_earned_fast_path_skips_blackbox_automatically(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, globs=["svc/*.py"])
            _register_repo(repo)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head, has_ui=False)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["verification_mode"]["diff_mode"], "fast_path")
            self.assertEqual((res["blackbox_mode"], res["verify_behavior_task_id"]), ("mechanical_only", None))
            self.assertEqual(res["spawned_cards"], [res["verify_code_task_id"]])
            self.assertEqual(_task_count(), 1)
            unknown_ui = spawn_verification_pair("acme/svc", WORKSTREAM + "-ui", branch="feat", head_sha=head)
            self.assertEqual(unknown_ui["blackbox_mode"], "full", "unknown has_ui never earns the fast path")

    def test_caller_fast_path_never_overrides_a_real_receipt(self):
        from factonio.orchestrator import spawn_verification_pair
        from tests.test_mechanical_checks import _eligible_fast_path

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, globs=["svc/*.py"])
            _register_repo(repo)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head, has_ui=True,
                                          fast_path=_eligible_fast_path())
            self.assertEqual((res["verification_mode"]["diff_mode"], res["blackbox_mode"]), ("full", "full"))

    def test_unharnessed_pass_stamps_only_what_was_proven(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=False)
            _register_repo(repo)
            _holdout({"check.py": "pass\n"})
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
            self.assertTrue(res["ok"], res)
            diff = _get_task(res["verify_code_task_id"]).body
            bb = _get_task(res["verify_behavior_task_id"]).body
            self.assertIn("No verification harness: Mechanical Verification proved no tests", diff)
            self.assertNotIn("Do Not Re-Run", diff)
            self.assertIn("Nothing deterministic was proven locally; run Mechanical Checks and Exploratory Checks as usual.", bb)
            self.assertNotIn("script", bb.split("## Mechanical Verification Receipt")[1])
            self.assertIn(f"`mechanical_verify_receipt: {res['mechanical_verify_decision_id']}`", bb)

    def test_removed_harness_spawns_zero_cards(self):
        from factonio.orchestrator import spawn_verification_pair

        for removed in _REMOVALS:
            with self.subTest(removed=removed), isolated_hermes_home(stores=True) as home:
                repo, head = _harness_removal_repo(home, *removed)
                _register_repo(repo)
                res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
                self.assertEqual((res["ok"], res["blocked_by"], res["mechanical_verify_status"]),
                                 (False, "mechanical_verification", "fail"))
                self.assertEqual((res["spawned_cards"], _task_count()), ([], 0))
                self.assertTrue(any("removed" in e for e in res["public_errors"]), res["public_errors"])
                self.assertEqual([r["result"] for r in _receipt_rows()], ["fail"])

    def test_never_harnessed_repo_still_spawns(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=False)
            _register_repo(repo)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(res["spawned_cards"]), 2)

    def test_unavailable_commit_on_an_unharnessed_repo_spawns_zero_cards(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, _ = _feature_repo(home, harness=False)
            _register_repo(repo)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha="f" * 40,
                                          pr_gate_fn=_GateStub(_green("f" * 40)))
            self.assertEqual((res["ok"], res["blocked_by"], res["mechanical_verify_status"]),
                             (False, "mechanical_verification", "fail"))
            self.assertEqual((res["spawned_cards"], _task_count()), ([], 0))
            self.assertEqual([r["result"] for r in _receipt_rows()], ["fail"])

    def test_unpinned_mock_checkout_is_skipped_without_receipt(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            plain = home / "dev" / "svc"
            plain.mkdir(parents=True)
            _register_repo(plain)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=PR_SHA, pr_gate_fn=_GateStub(_green(PR_SHA)))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["mechanical_verify_status"], "pass")
            self.assertNotIn("Do Not Re-Run", _get_task(res["verify_code_task_id"]).body)


class TestStackedPrBase(unittest.TestCase):
    """A PR is judged against its own live base branch, never the repository default, under every CI policy."""

    def test_stacked_pr_deleting_its_base_harness_fails_closed_under_every_policy(self):
        from factonio.orchestrator import spawn_verification_pair

        for policy, rigor in (("never", "standard"), ("auto", "standard"), ("always", "standard")):
            with self.subTest(policy=policy), isolated_hermes_home(stores=True) as home:
                repo, head = _stacked_removal_repo(home)
                _register_repo(repo, gate_verify_on_ci=policy)
                gate = _GateStub(_green(head, base_branch="stack-base"))
                res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, rigor=rigor, pr_gate_fn=gate)
                self.assertEqual((res["ok"], res["blocked_by"], res["mechanical_verify_status"]),
                                 (False, "mechanical_verification", "fail"))
                receipt = res["mechanical_verify_receipt"]
                self.assertEqual((receipt["gate_loosening"]["checked"], receipt["gate_loosening"]["loosened"]),
                                 (True, True))
                self.assertEqual((receipt["base_branch"], receipt["base_ref"]), ("stack-base", "origin/stack-base"))
                self.assertEqual((res["spawned_cards"], _task_count(), gate.calls), ([], 0, 1))
                self.assertEqual([r["result"] for r in _receipt_rows()], ["fail"])

    def test_same_head_against_the_older_default_branch_passes(self):
        """Sensitivity control: only the actual base makes the deletion visible."""
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, head = _stacked_removal_repo(home)
            _register_repo(repo, gate_verify_on_ci="never")
            res = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head,
                                           pr_gate_fn=_GateStub(_green(head, base_branch="main")))
            self.assertEqual((res["status"], res["base_branch"]), ("pass", "main"))
            self.assertFalse(res["receipt"]["gate_loosening"]["loosened"])

    def test_unresolvable_pr_base_fails_closed_with_zero_cards(self):
        from factonio.orchestrator import spawn_verification_pair

        def boom(full_repo: str, pr: int, **kw: Any) -> dict[str, Any]:
            raise RuntimeError("gh unavailable")

        for policy in ("never", "auto", "always"):
            with isolated_hermes_home(stores=True) as home:
                repo, head = _stacked_removal_repo(home)
                _register_repo(repo, gate_verify_on_ci=policy)
                gates = {
                    "query failed": _GateStub({"ok": False, "error": "gh failed"}),
                    "query raised": boom,
                    "missing base": _GateStub(_green(head, base_branch=None)),
                    "empty base": _GateStub(_green(head, base_branch="")),
                    "padded base": _GateStub(_green(head, base_branch=" stack-base")),
                    "non-string base": _GateStub(_green(head, base_branch=["stack-base"])),
                }
                for label, gate in gates.items():
                    with self.subTest(policy=policy, gate=label):
                        spy = _RunnerSpy()
                        res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, pr_gate_fn=gate,
                                                      run_mechanical_checks_fn=spy)
                        self.assertEqual((res["ok"], res["blocked_by"]), (False, "mechanical_verification"))
                        self.assertEqual((res["spawned_cards"], _task_count(), spy.calls), ([], 0, 0))
                        if policy != "always":  # a required CI pre-gate on a failed query already fails first
                            self.assertEqual(res["mechanical_verify_status"], "fail")
                            self.assertTrue(any("base_unresolved" in e for e in res["public_errors"]),
                                            res["public_errors"])
                        self.assertNotEqual(res["mechanical_verify_status"], "pass")

    def test_unpinned_pr_with_unresolvable_base_fails_closed(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home(stores=True) as home:
            repo, head = _stacked_removal_repo(home)
            _register_repo(repo, gate_verify_on_ci="never")
            spy = _RunnerSpy()
            res = run_mechanical_verify("acme/svc", WORKSTREAM, 7, run_mechanical_checks_fn=spy,
                                           pr_gate_fn=_GateStub(_green(head, base_branch=None)))
            self.assertEqual((res["status"], res["ok"], spy.calls), ("fail", False, 0))
            self.assertTrue(any("base_unresolved" in e for e in res["public_errors"]), res)

    def test_retargeted_pr_never_reuses_a_receipt_from_another_base(self):
        from factonio.orchestrator import run_mechanical_verify, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, head = _stacked_removal_repo(home)
            _register_repo(repo, gate_verify_on_ci="never")
            spy, gate = _RunnerSpy(), _GateStub(_green(head, base_branch="main"))
            first = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, run_mechanical_checks_fn=spy, pr_gate_fn=gate)
            self.assertEqual((first["status"], first["receipt"]["base_branch"]), ("pass", "main"))
            again = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, run_mechanical_checks_fn=spy, pr_gate_fn=gate)
            self.assertEqual((again["reused"], again["decision_id"], spy.calls), (True, first["decision_id"], 1))
            gate.result = _green(head, base_branch="stack-base")
            res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, run_mechanical_checks_fn=spy, pr_gate_fn=gate)
            self.assertFalse(res["reused"])
            self.assertEqual((res["ok"], res["mechanical_verify_status"], spy.calls), (False, "fail", 2))
            self.assertEqual(res["mechanical_verify_receipt"]["base_branch"], "stack-base")
            self.assertTrue(res["mechanical_verify_receipt"]["gate_loosening"]["loosened"])
            self.assertEqual((res["spawned_cards"], _task_count()), ([], 0))

    def test_a_pr_receipt_without_a_base_branch_is_never_reused(self):
        from factonio.verification.formal import build_mechanical_verify_evidence, evaluate_ci_pre_gate
        from factonio.orchestrator import run_mechanical_verify
        from factonio.trail import log_decision
        from factonio.foundation.vocabulary import MECHANICAL_VERIFY_DECISION

        with isolated_hermes_home(stores=True) as home:
            repo, head = _stacked_removal_repo(home)
            _register_repo(repo, gate_verify_on_ci="never")
            ci = evaluate_ci_pre_gate(policy="never", rigor="standard", target_mode="pr")
            legacy = build_mechanical_verify_evidence(target_mode="pr", repo="acme/svc", head_sha=head, ci_gate=ci,
                                                         pr_number=7, base_ref="origin/main",
                                                         mechanical_checks={"status": "skipped", "ok": True,
                                                                        "scripts_ok": True, "repo_clean": True},
                                                         gate_loosening={"checked": True, "loosened": False})
            self.assertEqual((legacy["status"], legacy["base_branch"]), ("pass", None))
            log_decision(MECHANICAL_VERIFY_DECISION, workstream=WORKSTREAM, repo_slug="acme/svc", phase="verify",
                         card_id="", actor="test", evidence=legacy, result="pass", why="legacy receipt")
            spy = _RunnerSpy()
            res = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, run_mechanical_checks_fn=spy,
                                           pr_gate_fn=_GateStub(_green(head, base_branch="stack-base")))
            self.assertEqual((res["reused"], res["status"], spy.calls), (False, "fail", 1))


class TestUnavailableGitBaseRef(unittest.TestCase):
    """A comparison base that cannot be resolved in Git fails closed before any harness-presence branch."""

    def _assert_blocked(self, res: dict[str, Any], ref: str) -> None:
        self.assertEqual((res["ok"], res["blocked_by"], res["mechanical_verify_status"]), (False, "mechanical_verification", "fail"))
        mechanical_checks = res["mechanical_verify_receipt"]["mechanical_checks"]
        self.assertEqual((mechanical_checks["status"], mechanical_checks["ok"]), ("fail", False))
        self.assertTrue(any("base_unresolved" in e and ref in e for e in res["public_errors"]), res["public_errors"])
        self.assertEqual((res["spawned_cards"], _task_count()), ([], 0))
        self.assertEqual([r["result"] for r in _receipt_rows()], ["fail"], "no passing receipt is persisted")

    def test_pr_whose_base_remote_ref_is_missing_fails_closed_under_every_policy(self):
        from factonio.orchestrator import spawn_verification_pair

        for policy, rigor in (("never", "standard"), ("auto", "standard"), ("always", "standard")):
            with self.subTest(policy=policy), isolated_hermes_home(stores=True) as home:
                repo, head = _stacked_removal_repo(home)
                _git(repo, "update-ref", "-d", "refs/remotes/origin/stack-base")
                _register_repo(repo, gate_verify_on_ci=policy)
                spy = _RunnerSpy()
                gate = _GateStub(_green(head, base_branch="stack-base"))
                res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, rigor=rigor, pr_gate_fn=gate,
                                              run_mechanical_checks_fn=spy)
                self.assertEqual(spy.calls, 1)
                self._assert_blocked(res, "origin/stack-base")
                again = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, rigor=rigor, pr_gate_fn=gate)
                self.assertEqual((again["ok"], again["spawned_cards"], _task_count()), (False, [], 0))

    def test_local_missing_base_branch_fails_closed_harnessed_or_not(self):
        from factonio.orchestrator import spawn_verification_pair

        for label in ("harness deleted", "never harnessed"):
            with self.subTest(head=label), isolated_hermes_home(stores=True) as home:
                if label == "harness deleted":
                    repo, head = _harness_removal_repo(home, "verify.md", "harness.json")
                else:
                    repo, _, head = _feature_repo(home, harness=False)
                _register_repo(repo)
                res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", base_branch="missing-local-base",
                                              head_sha=head)
                self._assert_blocked(res, "refs/heads/missing-local-base")

    def test_cli_verify_with_missing_local_base_exits_non_zero_with_zero_cards(self):
        run = _cli()
        with isolated_hermes_home(stores=True) as home, _offline():
            repo, head = _harness_removal_repo(home, "verify.md", "harness.json")
            _register_repo(repo)
            code, out, _ = run("verify", "acme/svc", "--workstream", WORKSTREAM, "--branch", "feat",
                               "--base-branch", "missing-local-base", "--head-sha", head, "--json")
            payload = json.loads(out)
            self.assertNotEqual(code, 0)
            self.assertEqual((payload["mechanical_verify_status"], payload["spawned_cards"], _task_count()), ("fail", [], 0))
            self.assertEqual([r["result"] for r in _receipt_rows()], ["fail"])

    def test_runner_without_a_base_ref_fails_closed_in_a_git_checkout(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=False)
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=None)
            self.assertEqual((res["mechanical_checks"]["status"], res["mechanical_checks"]["ok"]), ("fail", False))
            self.assertTrue(any("base_unresolved" in e for e in res["public_errors"]), res["public_errors"])

    def test_resolvable_never_harnessed_repository_still_skips_and_spawns(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home, harness=False)
            _register_repo(repo)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", base_branch="main", head_sha=head)
            self.assertEqual((res["ok"], res["mechanical_verify_status"]), (True, "pass"))
            self.assertEqual((len(res["spawned_cards"]), _task_count()), (2, 2))
            rows = _receipt_rows()
            self.assertEqual([r["result"] for r in rows], ["pass"])
            receipt = rows[0]["evidence"]
            self.assertEqual(receipt["mechanical_checks"]["status"], "skipped")
            self.assertEqual(receipt["gate_loosening"], {"checked": True, "loosened": False, "findings": []})


_UNIT_LAYOUT = {"api/check_api.py": "print('api')\n", "web/check_web.py": "print('web')\n",
                "web/check_web_two.py": "print('web 2')\n"}


def _bb_holdout_line(body: str) -> str:
    return next(line for line in body.splitlines() if line.startswith("- Hidden Holdout directory:"))


class TestUnitScopedMechanicalVerify(unittest.TestCase):
    """`holdout/<unit-slug>/` through `run_mechanical_verify_local`, unit-scoped receipts and Behavior Check card scoping."""

    def test_local_runner_scopes_the_inventory_to_the_unit(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            top = _holdout({**_UNIT_LAYOUT, "web/check_web_fail.py": "raise SystemExit(5)\n"})
            kw = {"head_sha": head, "base_ref": "refs/heads/main", "holdout_dir": top}
            res = run_mechanical_verify_local(str(repo), unit="api", **kw)
            self.assertEqual(res["mechanical_checks"]["status"], "pass", res)
            self.assertEqual(res["scenarios"], [{"name": "scenario-01", "executable": False}])
            missing = run_mechanical_verify_local(str(repo), unit="cli", **kw)
            self.assertEqual((missing["mechanical_checks"]["status"], missing["scenarios"], missing["public_errors"]),
                             ("pass", None, []))
            for blob in (json.dumps(res), json.dumps(missing)):
                for leak in (str(top), "check_web", "holdout"):
                    self.assertNotIn(leak, blob)
            everything = run_mechanical_verify_local(str(repo), **kw)
            self.assertEqual((everything["mechanical_checks"]["status"], len(everything["scenarios"])), ("pass", 4))
            unpinned = run_mechanical_verify_local(str(repo), unit="cli", base_ref="refs/heads/main", holdout_dir=top)
            self.assertEqual((unpinned["mechanical_checks"]["status"], unpinned["scenarios"]), ("fail", None))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root bypasses mode-000 permissions")
    def test_local_runner_leaves_unreadable_top_level_entries_unclassified(self):
        from factonio.harness import run_mechanical_verify_local

        for locked_rel in ("web", "__pycache__", "notes_secret.md"):
            with self.subTest(locked=locked_rel), isolated_hermes_home(stores=True) as home:
                repo, _, head = _feature_repo(home)
                marker = home / "ran.txt"
                top = _holdout({"api/check_api.py": f"open({str(marker)!r}, 'w').write('x')\n",
                                "web/check_web_secret.py": "print('web')\n", "__pycache__/x_secret.pyc": "x",
                                "notes_secret.md": "x"})
                locked = top / locked_rel
                locked.chmod(0)
                try:
                    res = run_mechanical_verify_local(str(repo), unit="api", head_sha=head, base_ref="refs/heads/main",
                                             holdout_dir=top)
                finally:
                    locked.chmod(0o755)
                self.assertEqual((res["mechanical_checks"]["status"], res["scenarios"], res["public_errors"]),
                                 ("pass", None, []))
                self.assertFalse(marker.exists(), "no hidden scenario ever runs")
                for leak in (str(top), "secret", "web", "notes", "holdout"):
                    self.assertNotIn(leak, json.dumps(res))

    def test_local_runner_validates_unit_before_any_repo_or_disk_access(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home(stores=True) as home:
            for bad in ("../api", "a/b", "", "holdout-a", 7, False):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^unit "):
                    run_mechanical_verify_local(str(home / "no-such-repo"), head_sha="x", holdout_dir=home / "nope", unit=bad)

    def test_receipts_are_reused_only_for_the_same_unit(self):
        from factonio.orchestrator import run_mechanical_verify
        from factonio.trail import find_mechanical_verify_receipt

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            _holdout(_UNIT_LAYOUT)
            spy = _RunnerSpy()

            def run(unit: Optional[str]) -> dict[str, Any]:
                return run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy,
                                                unit=unit)

            api = run("api")
            self.assertEqual((api["status"], api["unit"], api["reused"], spy.calls), ("pass", "api", False, 1))
            self.assertEqual((api["receipt"]["unit"], len(api["receipt"]["scenarios"])), ("api", 1))
            self.assertEqual((run("api")["reused"], spy.calls), (True, 1))
            web = run("web")
            self.assertEqual((web["reused"], web["unit"], len(web["receipt"]["scenarios"]), spy.calls),
                             (False, "web", 2, 2))
            unscoped = run(None)
            self.assertEqual((unscoped["reused"], spy.calls), (False, 3))
            self.assertNotIn("unit", unscoped)
            self.assertIsNone(unscoped["receipt"]["unit"])
            self.assertEqual(len(unscoped["receipt"]["scenarios"]), 3)
            self.assertEqual((run(None)["reused"], run("api")["reused"], run("web")["reused"], spy.calls),
                             (True, True, True, 3))
            self.assertEqual({r["evidence"]["unit"] for r in _receipt_rows()}, {"api", "web", None})
            self.assertIn("(unit api)", next(r["why"] for r in _receipt_rows() if r["evidence"]["unit"] == "api"))
            look = {"workstream": WORKSTREAM, "repo_slug": "acme/svc", "target_mode": "local", "head_sha": head,
                    "branch": "feat"}
            for unit, decision in (("api", api["decision_id"]), ("web", web["decision_id"]),
                                   (None, unscoped["decision_id"])):
                self.assertEqual(find_mechanical_verify_receipt(**look, unit=unit)["id"], decision)
            self.assertIsNone(find_mechanical_verify_receipt(**look, unit="cli"))
            with self.assertRaises(ValueError):
                find_mechanical_verify_receipt(**look, unit="../api")

    def test_unit_scoped_receipt_is_never_reused_for_another_unit_or_unscoped(self):
        from factonio.orchestrator import run_mechanical_verify
        from factonio.trail import find_mechanical_verify_receipt

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            _holdout(_UNIT_LAYOUT)
            spy = _RunnerSpy()
            run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy, unit="api")
            look = {"workstream": WORKSTREAM, "repo_slug": "acme/svc", "target_mode": "local", "head_sha": head,
                    "branch": "feat"}
            self.assertIsNone(find_mechanical_verify_receipt(**look))
            self.assertIsNone(find_mechanical_verify_receipt(**look, unit="web"))
            missing = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy,
                                               unit="cli")
            self.assertEqual((missing["status"], missing["ok"], missing["unit"], spy.calls), ("pass", True, "cli", 2))
            self.assertIsNone(missing["receipt"]["scenarios"], "an unresolvable unit scope stays unclassified")
            with self.assertRaises(ValueError):
                run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=spy,
                                         unit="API/x")
            self.assertEqual((spy.calls, len(_receipt_rows())), (2, 2))

    def test_behavior_check_cards_point_at_the_unit_directory(self):
        from factonio.config.config import holdout_dir_path
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            _holdout(_UNIT_LAYOUT)
            root = holdout_dir_path(WORKSTREAM)
            for unit, expected in (("api", root / "api"), ("cli", root), (None, root)):
                with self.subTest(unit=unit):
                    res = spawn_verification_pair("acme/svc", WORKSTREAM, branch="feat", head_sha=head,
                                                  unit=unit, has_ui=True)
                    self.assertTrue(res["ok"], res)
                    bb = _get_task(res["verify_behavior_task_id"]).body
                    self.assertEqual(_bb_holdout_line(bb), f"- Hidden Holdout directory: `{expected}`")
                    diff = _get_task(res["verify_code_task_id"]).body
                    self.assertNotIn("Hidden Holdout directory", diff)
                    self.assertNotIn(str(root), diff)

    def test_panel_and_pr_behavior_cards_are_scoped_too(self):
        from factonio.config.config import holdout_dir_path
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            _holdout(_UNIT_LAYOUT)
            res = spawn_verification_pair("acme/svc", WORKSTREAM, 7, head_sha=head, rigor="high", panel_models=TWO_VENDORS,
                                          pr_gate_fn=_GateStub(_green(head)), unit="web")
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["unit"], res["mechanical_verify"]["unit"], len(res["spawned_cards"])), ("web", "web", 4))
            for lane in res["panel"]["lanes"]:
                bb = _get_task(lane["verify_behavior_task_id"]).body
                self.assertEqual(_bb_holdout_line(bb), f"- Hidden Holdout directory: `{holdout_dir_path(WORKSTREAM) / 'web'}`")
                diff = _get_task(lane["verify_code_task_id"]).body
                self.assertNotIn("Hidden Holdout directory", diff)
                self.assertNotIn(str(holdout_dir_path(WORKSTREAM)), diff)

    def test_cli_verify_and_spawn_tool_forward_unit(self):
        run = _cli()
        tools = _tools()
        with isolated_hermes_home(stores=True) as home, _offline():
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            _holdout(_UNIT_LAYOUT)
            base = ("verify", "acme/svc", "--workstream", WORKSTREAM, "--branch", "feat", "--head-sha", head,
                    "--mechanical-only")
            code, out, _ = run(*base, "--unit", "api", "--json")
            self.assertEqual(code, 0, out)
            payload = json.loads(out)
            self.assertEqual((payload["unit"], payload["receipt"]["unit"]), ("api", "api"))
            code, out, _ = run(*base, "--unit", "api")
            self.assertEqual(code, 0)
            self.assertIn("  unit: api", out)
            code, out, _ = run(*base, "--unit", "cli", "--json")
            self.assertEqual((code, json.loads(out)["receipt"]["scenarios"]), (0, None))
            code, out, _ = run(*base, "--unit", "../api", "--json")
            self.assertEqual(code, 1)
            self.assertIn("unit", json.loads(out)["error"])
            spawn = tools["factonio_spawn_verify"]["handler"]
            res = json.loads(spawn({"repo": "acme/svc", "workstream": WORKSTREAM, "branch": "feat", "head_sha": head,
                                    "mechanical_only": True, "unit": "web"}))
            self.assertEqual((res["status"], res["unit"], len(res["receipt"]["scenarios"])), ("pass", "web", 2))
            schema = tools["factonio_bootstrap_verify"]["schema"]["parameters"]["properties"]
            self.assertEqual(schema["unit"]["type"], "string")

    def test_define_card_instructs_unit_subdirectories(self):
        from factonio.orchestrator import _build_define_card

        ctx = {"full_repo": "acme/svc", "repo_path": "/r", "workstream": WORKSTREAM, "issue_line": "", "escape_line": "",
               "request": "x", "mode_section": "", "escaped_from": None, "escape_prefix": "", "short_title": "x"}
        _, body = _build_define_card(ctx, mode="feature", spec_path=Path("/s/spec.md"), holdout_dir=Path("/h/holdout"),
                                     report_path=None, acceptance_path=Path("/s/acceptance.md"))
        self.assertIn("A multi-unit Task DAG (>1 unit) puts each unit's scenarios in `/h/holdout/<unit-slug>/`", body)
        self.assertIn("`units[].slug`) so Behavior Check scopes to that unit", body)
        self.assertIn("Hidden scenarios are prose `.md` files only, never executable scripts", body)
        self.assertNotIn("prefers executable", body)


class TestSurfaces(unittest.TestCase):
    def test_tool_schemas(self):
        tools = _tools()
        verify = tools["factonio_spawn_verify"]["schema"]["parameters"]["properties"]
        self.assertEqual(verify["mechanical_only"]["type"], "boolean")
        self.assertEqual(verify["gate_verify_on_ci"]["enum"], ["auto", "always", "never"])
        for tool in ("factonio_add_repo", "factonio_update_repo"):  # owner-only: removed from agent schemas
            self.assertNotIn("gate_verify_on_ci", tools[tool]["schema"]["parameters"]["properties"])
        self.assertNotIn("skip_mechanical_verify", verify)

    def test_add_update_status_tools(self):
        from factonio.config.config import get_repo

        tools = _tools()
        with isolated_hermes_home(stores=True) as home, _offline():
            repo, _, head = _feature_repo(home)
            add, upd = tools["factonio_add_repo"]["handler"], tools["factonio_update_repo"]["handler"]
            base = {"repo": "acme/svc", "local_path": str(repo), "clone": False}
            self.assertIn("Owner-only", json.loads(add({**base, "gate_verify_on_ci": "always"}))["error"])
            json.loads(add(base))
            for value in ("never", "inherit", ""):
                self.assertIn("Owner-only", json.loads(upd({"repo": "acme/svc", "gate_verify_on_ci": value}))["error"])
            self.assertNotIn("gate_verify_on_ci", get_repo("acme/svc"))
            status = json.loads(tools["factonio_status"]["handler"]({}))
            self.assertEqual(status["settings_gate_verify_on_ci"], "auto")
            spawn = tools["factonio_spawn_verify"]["handler"]
            res = json.loads(spawn({"repo": "acme/svc", "workstream": WORKSTREAM, "branch": "feat", "head_sha": head,
                                    "mechanical_only": True}))
            self.assertEqual((res["status"], res["spawned_cards"]), ("pass", []))
            rejected = json.loads(spawn({"repo": "acme/svc", "workstream": WORKSTREAM, "branch": "feat", "head_sha": head,
                                         "mechanical_only": "yes"}))
            self.assertIn("error", rejected)

    def test_cli_add_update_list_status_verify(self):
        from factonio.config.config import get_repo

        run = _cli()
        with isolated_hermes_home(stores=True) as home, _offline():
            repo, base, head = _feature_repo(home)
            code, _, _ = run("add", "acme/svc", "--path", str(repo), "--no-clone", "--gate-verify-on-ci", "never")
            self.assertEqual(code, 0)
            self.assertEqual(get_repo("acme/svc")["gate_verify_on_ci"], "never")
            code, out, _ = run("update", "acme/svc", "--gate-verify-on-ci", "always")
            self.assertEqual((code, get_repo("acme/svc")["gate_verify_on_ci"]), (0, "always"))
            self.assertIn("CI pre-gate: always", out)
            code, out, _ = run("list")
            self.assertIn("ci_pre_gate=always", out)
            code, out, _ = run("status", "--json")
            self.assertEqual(json.loads(out)["settings_gate_verify_on_ci"], "auto")
            code, out, _ = run("verify", "acme/svc", "--workstream", WORKSTREAM, "--branch", "feat", "--head-sha", head,
                               "--mechanical-only", "--json")
            self.assertEqual(code, 0, out)
            payload = json.loads(out)
            self.assertEqual((payload["status"], payload["spawned_cards"]), ("pass", []))
            code, out, _ = run("verify", "acme/svc", "--workstream", WORKSTREAM, "--branch", "feat", "--head-sha", base,
                               "--mechanical-only")
            self.assertEqual(code, 1)
            self.assertIn("Mechanical Verification: fail", out)
            self.assertIn("head_drift", out)
            code, _, err = run("update", "acme/svc", "--gate-verify-on-ci", "sometimes")
            self.assertNotEqual(code, 0)

    def test_cli_list_resolves_the_effective_ci_pre_gate_fail_closed(self):
        from factonio.config.config import save_settings

        run = _cli()
        with isolated_hermes_home(stores=True) as home, _offline():
            repo, _, _ = _feature_repo(home)
            self.assertEqual(run("add", "acme/svc", "--path", str(repo), "--no-clone")[0], 0)
            code, out, _ = run("list")
            self.assertEqual(code, 0)
            self.assertIn("ci_pre_gate=auto", out)
            code, out, _ = run("list", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["repos"]["acme-svc"]["effective_gate_verify_on_ci"], "auto")
            save_settings({"default_gate_verify_on_ci": "never"})
            self.assertIn("ci_pre_gate=never", run("list")[1])
            for bad in (None, "", "strict"):
                with self.subTest(default=bad):
                    save_settings({"default_gate_verify_on_ci": bad})
                    code, out, err = run("list")
                    self.assertEqual(code, 1)
                    self.assertIn("default_gate_verify_on_ci", err)
                    self.assertNotIn("ci_pre_gate=", out)
                    code, out, _ = run("list", "--json")
                    payload = json.loads(out)
                    self.assertEqual((code, payload["ok"]), (1, False))
                    self.assertIsNone(payload["repos"]["acme-svc"]["effective_gate_verify_on_ci"])
                    self.assertTrue(any("default_gate_verify_on_ci" in e for e in payload["errors"]))

    def test_cli_verify_ui_flags_drive_the_earned_fast_path(self):
        run = _cli()
        with isolated_hermes_home(stores=True) as home, _offline():
            repo, _, head = _feature_repo(home, globs=["svc/*.py"])
            _register_repo(repo)
            target = ("--branch", "feat", "--head-sha", head, "--json")
            code, out, _ = run("verify", "acme/svc", "--workstream", WORKSTREAM, *target, "--mechanical-only")
            self.assertEqual(code, 0, out)
            receipt_id = json.loads(out)["decision_id"]
            code, out, _ = run("verify", "acme/svc", "--workstream", WORKSTREAM, *target, "--no-ui")
            self.assertEqual(code, 0, out)
            fast = json.loads(out)
            self.assertEqual((fast["mechanical_verify_decision_id"], fast["mechanical_verify"]["reused"]), (receipt_id, True))
            self.assertEqual((fast["verification_mode"]["diff_mode"], fast["blackbox_mode"]),
                             ("fast_path", "mechanical_only"))
            self.assertEqual((fast["spawned_cards"], _task_count()), ([fast["verify_code_task_id"]], 1))
            for flags in (("--has-ui",), ()):
                with self.subTest(flags=flags):
                    before = _task_count()
                    code, out, _ = run("verify", "acme/svc", "--workstream", WORKSTREAM, *target, *flags)
                    full = json.loads(out)
                    self.assertEqual((code, full["mechanical_verify_decision_id"]), (0, receipt_id))
                    self.assertEqual((full["verification_mode"]["diff_mode"], full["blackbox_mode"]),
                                     ("full", "full"))
                    self.assertEqual((len(full["spawned_cards"]), _task_count() - before), (2, 2))
            code, out, _ = run("verify", "acme/svc", "--workstream", WORKSTREAM, "--branch", "feat", "--head-sha", head,
                               "--no-ui")
            self.assertEqual(code, 0, out)
            self.assertIn("Verification: diff_mode=fast_path blackbox_mode=mechanical_only", out)
            code, _, err = run("verify", "acme/svc", "--workstream", WORKSTREAM, *target, "--no-ui", "--has-ui")
            self.assertEqual(code, 2)
            self.assertIn("not allowed with", err)

    def test_no_new_top_level_tool(self):
        manifest = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertNotIn("factonio_verify", manifest.replace("factonio_verify_", "").replace("factonio_spawn_verify", ""))

if __name__ == "__main__":
    unittest.main()
