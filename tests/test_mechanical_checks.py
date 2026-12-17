"""The deterministic zero-LLM Mechanical Checks (`harness.run_mechanical_checks`,
`harness run-mechanical-checks`, `factonio_bootstrap_verify(action="run-mechanical-checks")`), the single-card deterministic fast path in
`spawn_verification_pair`, its downstream consumers (`local_branch_verification_status`, `compute_metrics`), the
`fast_path` tool parameter, the pinned Quint scaffold command and hyphenated-checkout `uvx mypy`.

Mechanical Checks run only deterministic Repository checks: nothing under the hidden scenario directory is ever executed,
it is only listed read-only into an opaque prose inventory."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _git, _harnessed_repo, _rendezvous_repo, approve_test_repo
from tests.test_verify_harness import TestSurfaces, _commit_all, _copy_tracked_checkout, _make_repo, _write

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

# AI Verification-focused suite: the Mechanical Verification gate is stubbed to `skipped` (covered in tests/test_mechanical_verify_gate.py).
from tests._mechanical_verify import _register_repo, start_legacy_gate_stub, stop_legacy_gate_stub
from tests._repo_fixtures import _trail_rows

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

SHA = "c" * 40
HAS_UVX = shutil.which("uvx") is not None
PASSING_RECEIPT = {"ran": True, "ok": True, "harness_valid": True, "doctor_ok": True, "hooks_ok": True,
                   "read_only_probes_ok": True, "formal_specs_in_sync": True}
_MECHANICAL_CHECKS_KEYS = {"ok", "ran", "repo", "doctor_ok", "hooks_ok", "read_only_probes_ok", "formal_specs_in_sync", "required_hooks",
                 "hook_results", "mechanical_checks_result", "holdout_scenarios", "errors"}
_BAD_ENTRIES = "scenario entry(ies) are symlinks, special files or unreadable"


def _scenarios(home: Path, files: dict[str, str]) -> Path:
    top = home / "runs" / "t-la" / "holdout"
    top.mkdir(parents=True)
    for rel, text in files.items():
        _write(top, rel, text)
    return top


def _marker_script(marker: Path, *, exit_code: int = 0) -> str:
    """A scenario script that would leave ``marker`` behind (and mutate the repo) if anything ever executed it."""
    return (f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text('ran')\n"
            f"pathlib.Path('mutated.txt').write_text('x')\nsys.exit({exit_code})\n")


def _prose(n: int) -> list[dict[str, Any]]:
    return [{"name": f"scenario-{i:02d}", "executable": False} for i in range(1, n + 1)]


def _run_cli(*argv: str) -> tuple[int, str, str]:
    return TestSurfaces("_cli")._cli()(*argv)


def _git_state(repo: Path) -> tuple[str, str]:
    status = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=repo, capture_output=True,
                            text=True, check=True).stdout
    refs = subprocess.run(["git", "for-each-ref"], cwd=repo, capture_output=True, text=True, check=True).stdout
    return status, refs


class TestNoHoldoutScriptExecution(unittest.TestCase):
    """The script runner, its classifier and the full-tree repo snapshot engine are gone."""

    def test_script_runner_and_snapshot_engine_are_removed(self):
        from factonio.verification import formal as formal_verification
        from factonio import harness
        from factonio.harness import mechanical_checks, mechanical_verify

        for module, names in ((formal_verification, ("classify_holdout_script", "HOLDOUT_SCRIPT_RUNNERS")),
                              (mechanical_checks, ("SCRIPT_ARGV", "run_scenario_script", "run_scenario_scripts",
                                         "snapshot_mechanical_checks_state", "mechanical_checks_scan_roots", "mechanical_checks_walk",
                                         "MAX_MECHANICAL_CHECKS_SCAN")),
                              (mechanical_verify, ("run_scenario_scripts",)),
                              (harness, ("_MAX_MECHANICAL_CHECKS_SCAN",))):
            for name in names:
                with self.subTest(module=module.__name__, name=name):
                    self.assertFalse(hasattr(module, name))

    def test_every_script_kind_is_listed_as_prose_and_never_executed(self):
        from factonio.harness import run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            before = _git_state(repo)
            markers = {ext: home / f"ran-{ext}.txt" for ext in ("py", "js", "mjs", "cjs", "sh")}
            top = _scenarios(home, {
                "a_check.py": _marker_script(markers["py"], exit_code=3),
                "b_check.js": f"require('fs').writeFileSync({str(markers['js'])!r}, 'ran')\n",
                "c_check.mjs": f"import fs from 'fs'; fs.writeFileSync({str(markers['mjs'])!r}, 'ran')\n",
                "d_check.cjs": f"require('fs').writeFileSync({str(markers['cjs'])!r}, 'ran')\n",
                "e_check.sh": f"#!/bin/sh\ntouch {str(markers['sh'])!r}\nexit 9\n",
                "f_story.md": "Prose scenario.",
            })
            (top / "e_check.sh").chmod(0o755)
            res = run_mechanical_checks(str(repo), holdout_dir=top, timeout=1)
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(res["holdout_scenarios"], _prose(6))
            self.assertEqual(res["errors"], [])
            for ext, marker in markers.items():
                self.assertFalse(marker.exists(), f"the .{ext} scenario must never run")
            self.assertEqual(_git_state(repo), before)


class TestRunBlackboxMechanicalChecks(unittest.TestCase):
    def test_passing_receipt_is_barrier_safe_fast_path_evidence(self):
        from factonio.verification.formal import evaluate_verification_fast_path
        from factonio.harness import run_mechanical_checks
        from factonio.foundation.vocabulary import contains_holdout_reference

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            marker = home / "ran.txt"
            top = _scenarios(home, {
                "secret-flow.md": "Prose scenario: the secret-flow walkthrough.",
                "sub/boundary_secret.py": _marker_script(marker),
            })
            res = run_mechanical_checks(str(repo), holdout_dir=top)
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(set(res), _MECHANICAL_CHECKS_KEYS)
            la = res["mechanical_checks_result"]
            self.assertEqual(la, PASSING_RECEIPT)
            self.assertEqual(res["holdout_scenarios"], _prose(2))
            self.assertEqual(res["required_hooks"], [{"name": "arch", "kind": "architecture", "optional": False},
                                                     {"name": "props", "kind": "property_test", "optional": False}])
            self.assertEqual(res["hook_results"], [{"name": "arch", "ok": True}, {"name": "props", "ok": True}])
            self.assertEqual(res["errors"], [])
            self.assertFalse(marker.exists())
            dump = json.dumps(res)
            for leak in (str(top), str(home), "secret", "boundary", ".md", ".py"):
                self.assertNotIn(leak, dump)
            for public in (la, res["errors"], res["required_hooks"], res["hook_results"], res["repo"],
                           [s["name"] for s in res["holdout_scenarios"]]):
                self.assertFalse(contains_holdout_reference(json.dumps(public)), public)
            self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True,
                                            text=True, check=True).stdout, "")
            # The receipt is exactly the evidence the fast path consumes; any Holdout still needs Exploratory Checks.
            common = {"enabled": True, "changed_files": ["validators.py"], "pure_core_globs": ["validators.py"],
                      "required_hooks": res["required_hooks"], "hook_results": res["hook_results"],
                      "mechanical_checks_result": la, "formal_specs_in_sync": res["formal_specs_in_sync"]}
            mode = evaluate_verification_fast_path(**common, holdout_scenarios=res["holdout_scenarios"])
            self.assertEqual((mode["diff_mode"], mode["exploratory_checks_required"]), ("fast_path", True), mode)
            self.assertEqual(mode["blackbox_escalation_reasons"], ["2 holdout scenario(s) require Exploratory Checks"])
            mode = evaluate_verification_fast_path(**common, holdout_scenarios=[])
            self.assertEqual((mode["diff_mode"], mode["exploratory_checks_required"]), ("fast_path", False), mode)

    def test_no_scenario_directory_runs_repository_checks_only(self):
        from factonio.harness import run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            res = run_mechanical_checks(str(repo))
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(set(res), _MECHANICAL_CHECKS_KEYS)
            self.assertEqual(res["mechanical_checks_result"], PASSING_RECEIPT)
            self.assertIsNone(res["holdout_scenarios"])
            empty = home / "empty-holdout"
            empty.mkdir()
            self.assertEqual(run_mechanical_checks(str(repo), holdout_dir=empty)["holdout_scenarios"], [])

    def test_symlinks_special_files_and_bounds_leave_the_inventory_unclassified(self):
        from factonio import harness
        from factonio.harness import run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            top = _scenarios(home, {"real_check.py": "print(1)\n"})
            os.symlink(repo / "pyproject.toml", top / "linked_secret.py")
            os.symlink(repo, top / "linked_dir")
            os.mkfifo(top / "pipe_secret")
            res = run_mechanical_checks(str(repo), holdout_dir=top)
            self.assertEqual((res["ok"], res["holdout_scenarios"], res["errors"]), (True, None, []))
            self.assertEqual(res["mechanical_checks_result"], PASSING_RECEIPT)
            for leak in ("linked", "pipe", "secret", str(top)):
                self.assertNotIn(leak, json.dumps(res))
        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            top = _scenarios(home, {f"s{i}.md": "x" for i in range(harness.MECHANICAL_CHECKS_MAX_ENTRIES + 1)})
            res = run_mechanical_checks(str(repo), holdout_dir=top)
            self.assertEqual((res["ok"], res["holdout_scenarios"]), (True, None))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read a mode-000 file")
    def test_unreadable_prose_scenario_is_unclassified_without_leaking(self):
        from factonio.harness import run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            top = _scenarios(home, {"real_check.py": "print(1)\n", "notes.md": "secret prose"})
            notes = top / "notes.md"
            notes.chmod(0)
            try:
                res = run_mechanical_checks(str(repo), holdout_dir=top)
            finally:
                notes.chmod(0o644)
            self.assertEqual((res["ok"], res["mechanical_checks_result"]["ok"], res["holdout_scenarios"]), (True, True, None))
            dump = json.dumps(res)
            for leak in ("notes", ".md", "secret", str(top), str(home)):
                self.assertNotIn(leak, dump)
            readable = run_mechanical_checks(str(repo), holdout_dir=top)
            self.assertEqual(readable["holdout_scenarios"], _prose(2))

    def test_invalid_inputs_raise_without_naming_the_directory(self):
        from factonio.harness import run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            top = _scenarios(home, {"a.md": "x"})
            link = home / "linked-dir"
            os.symlink(top, link)
            for kwargs in ({"holdout_dir": top / "missing"}, {"holdout_dir": top / "a.md"}, {"holdout_dir": link},
                           {"holdout_dir": ""}, {"holdout_dir": "  "}, {"holdout_dir": True},
                           {"holdout_dir": top, "timeout": 0}, {"holdout_dir": top, "timeout": True},
                           {"holdout_dir": top, "timeout": -5}, {"holdout_dir": top, "timeout": "9"},
                           {"timeout": 0}):
                with self.subTest(kwargs), self.assertRaises(ValueError) as cm:
                    run_mechanical_checks(str(repo), **kwargs)
                self.assertNotIn(str(home), str(cm.exception))

    def test_failing_harness_hook_fails_the_receipt(self):
        from factonio.harness import bootstrap_verify_harness, run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            top = home / "runs" / "t-la" / "holdout"
            noisy = f"printf '\\n  \\n' ; echo '{repo}/src/x.py: missing {top}/x.md' >&2; exit 3"
            bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture", "command": noisy}])
            _commit_all(repo, "harness")
            approve_test_repo(repo)
            res = run_mechanical_checks(str(repo), holdout_dir=_scenarios(home, {"x.md": "x"}))
            self.assertEqual((res["ok"], res["hooks_ok"], res["mechanical_checks_result"]["hooks_ok"]), (False, False, False))
            self.assertEqual(res["hook_results"], [{
                "name": "arch", "ok": False, "exit_code": 3, "timed_out": False,
                "output_excerpt": "[worktree]/src/x.py: missing [scenario-dir]/x.md"}])
            self.assertIn("Required hook 'arch' failed", res["errors"])
            self.assertNotIn(str(home), json.dumps(res))


class TestFailingHookDiagnostics(unittest.TestCase):
    """`failing_hook_diagnostics`: the barrier-safe exit code / excerpt / report fields of a failing hook result, added
    only to failing required `hook_evidence` entries."""

    def _diag(self, result: dict[str, Any], **kw: Any) -> dict[str, Any]:
        from factonio.harness.mechanical_checks import failing_hook_diagnostics

        return failing_hook_diagnostics(result, **kw)

    def test_last_nonblank_stderr_line_else_stdout(self):
        from factonio.harness.mechanical_checks import first_output_line

        self.assertEqual(first_output_line({"stderr": "\n  \n  boom  \nlater  \n", "stdout": "out"}), "later")
        self.assertEqual(first_output_line({"stderr": " \n", "stdout": "\n out line \n"}), "out line")
        self.assertEqual(first_output_line({"stderr": None}), "")
        self.assertEqual(self._diag({"exit_code": 1, "timed_out": False}),
                         {"exit_code": 1, "timed_out": False, "output_excerpt": ""})

    def test_bottom_up_failure_line_across_stacks(self):
        from factonio.harness.mechanical_checks import first_output_line

        bun_tail = "\n".join(f"(pass) test/ok{i}.test.ts > case" for i in range(150))
        bun = "...ror] partial cut line\n" + bun_tail + "\nplain test/x.test.ts FAILED\n 1 fail\n"
        self.assertGreater(len(bun), 4000)
        cases = (
            ("go multi-package", {"stdout": "ok   pkg 6.0s\n--- FAIL: TestLocate (0.00s)\nFAIL\nFAIL\tpkg2\t0.01s\n"},
             "--- FAIL: TestLocate (0.00s)"),
            ("truncated bun stderr", {"stderr": bun}, "plain test/x.test.ts FAILED"),
            ("bun (fail) marker", {"stderr": "(pass) a\n(fail) b > c [1.2ms]\n 1 pass\n 1 fail"}, "(fail) b > c [1.2ms]"),
            ("zero-count cargo summary", {"stdout": "test result: ok. 17 passed; 0 failed\ndone"}, "done"),
            ("zero-count pytest summary", {"stdout": "==== 3 passed, 0 errors, 0 failures ====\nbye"}, "bye"),
            ("cargo test", {"stdout": "running 2 tests\ntest a ... ok\ntest b ... FAILED\nfailures:\n    b\n"
                                      "test result: FAILED. 1 passed; 1 failed\n"},
             "test result: FAILED. 1 passed; 1 failed"),
            ("cargo check", {"stderr": "error[E0425]: cannot find value `x`\n --> src/main.rs:2:5\n"
                                       "error: could not compile `app` due to 1 previous error\n"},
             "error[E0425]: cannot find value `x`"),
            ("pytest", {"stdout": "tests/t.py::test_a PASSED\nE   AssertionError: 1 != 2\n"
                                  "FAILED tests/t.py::test_b - AssertionError\n=== 1 failed, 1 passed ===\n"},
             "FAILED tests/t.py::test_b - AssertionError"),
            ("tsc", {"stdout": "src/a.ts(3,1): error TS2304: Cannot find name 'x'.\nFound 1 error in src/a.ts:3\n"},
             "src/a.ts(3,1): error TS2304: Cannot find name 'x'."),
            ("github ::error", {"stdout": "::error file=a.py,line=1::bad\nall done\n"}, "::error file=a.py,line=1::bad"),
            ("unittest", {"stderr": "..F\nFAIL: test_x (t.T.test_x)\nAssertionError: False is not true\n"
                                    "Ran 3 tests in 0.1s\nFAILED (failures=1)\n"}, "FAILED (failures=1)"),
            ("cross marker", {"stdout": "✓ a\n✗ b fails here\n✓ c\n"}, "✗ b fails here"),
            ("go panic", {"stderr": "goroutine 1\npanic: runtime error: nil map\nexit status 2"},
             "panic: runtime error: nil map"),
            ("strong stdout beats weak stderr", {"stderr": "1 error generated", "stdout": "--- FAIL: TestX\nok"},
             "--- FAIL: TestX"),
            ("weak stdout beats plain stderr", {"stderr": "warning: x", "stdout": "make: *** Error 2\ndone"},
             "make: *** Error 2"),
            ("stderr first within a tier", {"stderr": "a FAILED\nz", "stdout": "b FAILED"}, "a FAILED"),
            ("truncation-only stream kept", {"stderr": "...cut partial line"}, "...cut partial line"),
            ("truncated stderr falls back", {"stderr": "...cut\n\n", "stdout": "out"}, "...cut"),
            ("empty", {"stderr": "", "stdout": " \n\t\n"}, ""),
        )
        for name, res, want in cases:
            with self.subTest(name):
                self.assertEqual(first_output_line(res), want)

    def test_excerpt_is_one_stripped_input_line_property(self):
        import random

        from factonio.harness.mechanical_checks import first_output_line

        vocab = ("ok", "FAIL", "FAILED", "0 failed", "1 error", "...", "error[E1]", "--- FAIL: T", "(fail) x", "✗ y",
                 "panic: z", "::error x", "", " ", "\t", "done", "0 errors", "Errors", "pass")
        rng = random.Random(20261207)
        for _ in range(500):
            streams = {k: "\n".join(" ".join(rng.choice(vocab) for _ in range(rng.randint(0, 3)))
                                    for _ in range(rng.randint(0, 6)))
                       for k in ("stderr", "stdout")}
            got = first_output_line(streams)
            lines = {ln.strip() for s in streams.values() for ln in s.splitlines() if ln.strip()}
            with self.subTest(streams=streams):
                self.assertEqual(got == "", not lines)
                self.assertTrue(got == "" or got in lines)
                self.assertEqual(got, got.strip())

    def test_bottom_up_excerpt_is_capped_and_redacted(self):
        noise = "ok pkg 0.1s\n" * 5
        out = self._diag({"stdout": noise + "--- FAIL: /tmp/wt-x/a_test.go reads holdout/s.md\n" + noise})
        self.assertEqual(out["output_excerpt"], "[redacted]")
        out = self._diag({"stderr": noise + "/tmp/wt-x/a.go: FAILED " + "x" * 400 + "\ntrailer"},
                         worktree_paths=("/tmp/wt-x",))
        self.assertTrue(out["output_excerpt"].startswith("[worktree]/a.go: FAILED x"))
        self.assertEqual(len(out["output_excerpt"]), 200)

    def test_exit_code_and_timed_out_are_strictly_typed(self):
        for raw, code in ((127, 127), (0, 0), (None, None), (True, None), ("1", None), (1.0, None)):
            with self.subTest(raw=raw):
                self.assertEqual(self._diag({"exit_code": raw})["exit_code"], code)
        for raw, flag in ((True, True), (False, False), (1, False), ("true", False), (None, False)):
            with self.subTest(timed_out=raw):
                self.assertIs(self._diag({"timed_out": raw})["timed_out"], flag)

    def test_excerpt_is_path_and_hidden_redacted_then_capped(self):
        line = "/tmp/wt-x/src/a.go:3: undefined in /secret/scen/s.md " + "x" * 400
        out = self._diag({"exit_code": 2, "stderr": line}, worktree_paths=("/tmp/wt-x",), hidden=("/secret/scen",))
        self.assertTrue(out["output_excerpt"].startswith("[worktree]/src/a.go:3: undefined in [scenario-dir]/s.md x"))
        self.assertEqual(len(out["output_excerpt"]), 200)
        self.assertEqual(self._diag({"stderr": "see holdout/scenario-3.md"})["output_excerpt"], "[redacted]")
        self.assertEqual(self._diag({"stdout": "bash: golangci-lint: command not found"})["output_excerpt"],
                         "bash: golangci-lint: command not found")

    def test_report_fields_only_with_a_report_capped_and_sanitized(self):
        self.assertNotIn("report_violations", self._diag({"exit_code": 1}))
        self.assertNotIn("report_error_code", self._diag({"exit_code": 1, "report": "not-a-mapping"}))
        violations = [f"/tmp/wt-x/m{i} exceeds 0" for i in range(8)]
        out = self._diag({"exit_code": 0, "report": {"ok": False, "error_code": None, "violations": violations}},
                         worktree_paths=("/tmp/wt-x",))
        self.assertEqual((out["report_error_code"], out["report_violations"]),
                         (None, [f"[worktree]/m{i} exceeds 0" for i in range(5)]))
        out = self._diag({"exit_code": None, "report": {"ok": False, "error_code": "stale", "violations": "bogus"}})
        self.assertEqual((out["report_error_code"], out["report_violations"]), ("stale", []))
        out = self._diag({"report": {"error_code": "invalid", "violations": ["holdout/x.md leaked", "y" * 300]}})
        self.assertEqual(out["report_violations"], ["[redacted]", "y" * 200])

    def test_passing_entries_are_unchanged_and_failing_ones_gain_diagnostics(self):
        from factonio.harness.mechanical_checks import hook_evidence

        passing = {"name": "a", "kind": "static_check", "optional": False, "ok": True, "exit_code": 0, "timed_out": False,
                   "stdout": "/tmp/wt-x ok", "stderr": "warn", "timeout_s": 60, "duration_s": 1.5,
                   "report": {"ok": True, "error_code": None, "violations": []}}
        failing = {**passing, "name": "b", "ok": False, "exit_code": 1, "stderr": "/tmp/wt-x/f: bad"}
        optional = {**failing, "name": "c", "optional": True}
        chk = {"hook_results": {"results": [passing, failing, optional]}}
        _, plain = hook_evidence(chk, worktree_paths=("/tmp/wt-x",))
        self.assertEqual(json.dumps(plain[0]), json.dumps({"name": "a", "ok": True}))
        self.assertEqual(plain[1], {"name": "b", "ok": False, "exit_code": 1, "timed_out": False,
                                    "output_excerpt": "[worktree]/f: bad", "report_error_code": None,
                                    "report_violations": []})
        _, timed = hook_evidence(chk, timings=True)
        self.assertEqual(json.dumps(timed[0]),
                         json.dumps({"name": "a", "ok": True, "kind": "static_check", "duration_s": 1.5, "timeout_s": 60}))
        self.assertEqual(list(timed[1]), ["name", "ok", "kind", "duration_s", "timeout_s", "exit_code", "timed_out",
                                          "output_excerpt", "report_error_code", "report_violations"])
        self.assertEqual(len(timed), 2, "optional hooks stay out of hook_results")

    def test_formal_receipt_entries_accept_diagnostics_but_fail_closed_on_name_and_ok(self):
        from factonio.verification import formal as fv

        diag = {"exit_code": 127, "timed_out": False, "output_excerpt": "sh: golangci-lint: command not found",
                "report_error_code": None, "report_violations": ["error_count 2 exceeds max_error_count 0"]}
        self.assertTrue(fv._valid_hook_result({"name": "lint", "ok": False, **diag}))
        for bad in ({"ok": False, **diag}, {"name": "/tmp/x", "ok": False, **diag}, {"name": "lint", "ok": 0, **diag},
                    {"name": "lint", **diag}, {"name": "lint", "ok": False, "kind": "bogus", **diag}):
            with self.subTest(bad=bad):
                self.assertFalse(fv._valid_hook_result(bad))

    def test_canonical_receipt_persists_failing_required_hook_diagnostics(self):
        from factonio.orchestrator.mechanical_verify import mv_log, mv_receipt
        from factonio.verification.formal import mechanical_verify_blocking_reasons
        from factonio.trail import find_mechanical_verify_receipt

        plain = {"exit_code": 127, "timed_out": False, "output_excerpt": "sh: golangci-lint: command not found"}
        report = {"exit_code": None, "timed_out": True, "output_excerpt": "", "report_error_code": "stale",
                  "report_violations": ["error_count 2 exceeds max_error_count 0"]}
        passing = {"name": "ok-hook", "kind": "static_check", "ok": True, "duration_s": 1.5, "timeout_s": 60}
        hooks = [{"name": n, "kind": "static_check", "optional": False} for n in ("ok-hook", "lint", "report")]
        fields = {"harness_present": True, "mechanical_checks": {**PASSING_RECEIPT, "hooks_ok": False}, "required_hooks": hooks,
                  "hook_results": [{**passing, **plain}, {"name": "lint", "ok": False, **plain},
                                   {"name": "report", "ok": False, "kind": "static_check", **report}],
                  "optional_hook_results": [{"name": "opt", "ok": False, **plain}]}
        t = {"target_mode": "pr", "full_repo": "acme/svc", "slug": "acme-svc", "workstream": "ws-diag", "head_sha": SHA,
             "pr": 7, "branch": None, "base_branch": "main", "local": False, "unit": None}
        ci = {"status": "skipped", "ok": True, "reasons": []}
        with isolated_hermes_home(stores=True):
            mv_log(t, mv_receipt(t, ci, fields), impl_card_id=None, actor="test")
            row = find_mechanical_verify_receipt(workstream="ws-diag", repo_slug="acme-svc", target_mode="pr",
                                                 head_sha=SHA, pr_number=7, branch=None, base_branch="main", unit=None)
        stored = (row or {})["evidence"]
        for receipt in (stored, mv_receipt(t, ci, json.loads(json.dumps(stored)))):
            self.assertEqual(json.dumps(receipt["hook_results"][0], sort_keys=True), json.dumps(passing, sort_keys=True))
            self.assertEqual(receipt["hook_results"][1:], [{"name": "lint", "ok": False, **plain},
                                                           {"name": "report", "kind": "static_check", "ok": False, **report}])
            self.assertEqual(receipt["optional_hook_results"], [{"name": "opt", "ok": False}])
            self.assertEqual(receipt["status"], "fail")
        bogus = mv_receipt(t, ci, {**fields, "hook_results": [{"name": "lint", "ok": False, **plain, "exit_code": "1",
                                                               "report_violations": [2]}]})
        self.assertEqual(bogus["hook_results"], [{"name": "lint", "ok": False, "timed_out": False,
                                                  "output_excerpt": plain["output_excerpt"]}])
        for bad in ({"name": "/tmp/x", "ok": False, **plain}, {"name": "lint", "ok": 0, **plain}):
            with self.subTest(bad=bad):
                got = mv_receipt(t, ci, {**fields, "mechanical_checks": PASSING_RECEIPT, "hook_results": [bad]})
                self.assertEqual(got["status"], "fail")
                self.assertTrue(any("hook_results must be a list" in r for r in mechanical_verify_blocking_reasons(got)[0]))


class TestFailingHookPublicError(unittest.TestCase):
    """`failing_hook_error`: one public line per failing required hook in the Mechanical Verification ``public_errors``."""

    def test_line_shapes(self):
        from factonio.harness.mechanical_verify import failing_hook_error

        base = {"name": "lint", "ok": False, "exit_code": 127, "timed_out": False, "timeout_s": 600,
                "output_excerpt": "bash: golangci-lint: command not found"}
        cases = [
            (base, "Required hook 'lint' exited 127: bash: golangci-lint: command not found"),
            ({**base, "output_excerpt": ""}, "Required hook 'lint' exited 127"),
            ({**base, "exit_code": None, "timed_out": True, "output_excerpt": ""}, "Required hook 'lint' timed out after 600s"),
            ({**base, "exit_code": None}, "Required hook 'lint' failed without an exit code: bash: golangci-lint: command not found"),
            ({**base, "exit_code": 0, "output_excerpt": "", "report_error_code": None,
              "report_violations": ["error_count 2 exceeds max_error_count 0", "x"]},
             "Required hook 'lint' exited 0; report: error_count 2 exceeds max_error_count 0"),
            ({**base, "exit_code": None, "output_excerpt": "", "report_error_code": "stale", "report_violations": []},
             "Required hook 'lint' failed without an exit code; report: stale"),
            ({**base, "report_error_code": None, "report_violations": []},
             "Required hook 'lint' exited 127: bash: golangci-lint: command not found"),
        ]
        for entry, line in cases:
            with self.subTest(line=line):
                self.assertEqual(failing_hook_error(entry), line)
        self.assertIsNone(failing_hook_error({"name": "lint", "ok": True}))
        self.assertIsNone(failing_hook_error({"name": "lint"}))

    def test_cli_and_tool_entrypoints(self):
        from factonio.entrypoints.agent_tools import _tool_bootstrap_verify

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            marker = home / "ran.txt"
            top = _scenarios(home, {"check_ok.py": _marker_script(marker, exit_code=2)})
            code, out, _ = _run_cli("harness", "run-mechanical-checks", str(repo), "--holdout-dir", str(top), "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["action"], payload["ok"]), (0, "run-mechanical-checks", True))
            self.assertEqual(payload["holdout_scenarios"], _prose(1))
            code, out, _ = _run_cli("harness", "run-mechanical-checks", str(repo), "--holdout-dir", str(top))
            self.assertEqual(code, 0)
            self.assertIn("PASS: ", out)
            self.assertIn("(hidden scenarios: 1 prose scenario(s); never executed)", out)
            self.assertIn("  hooks_ok: True", out)
            self.assertNotIn("script", out)
            code, out, _ = _run_cli("harness", "run-mechanical-checks", str(repo), "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"], payload["holdout_scenarios"]), (0, True, None))
            code, out, _ = _run_cli("harness", "run-mechanical-checks", str(repo))
            self.assertIn("(hidden scenarios: unclassified; never executed)", out)
            res = _tool_bootstrap_verify({"action": "run-mechanical-checks", "repo": str(repo), "holdout_dir": str(top),
                                          "timeout": 30})
            self.assertEqual((res["action"], res["ok"], res["holdout_scenarios"]), ("run-mechanical-checks", True, _prose(1)))
            res = _tool_bootstrap_verify({"action": "run-mechanical-checks", "repo": str(repo)})
            self.assertEqual((res["ok"], res["holdout_scenarios"]), (True, None))
            for blank in ("", "  "):
                with self.subTest(blank=blank), self.assertRaises(ValueError):
                    _tool_bootstrap_verify({"action": "run-mechanical-checks", "repo": str(repo), "holdout_dir": blank})
            code, out, _ = _run_cli("harness", "run-mechanical-checks", str(repo), "--holdout-dir", "", "--json")
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertFalse(marker.exists())


_MISSING_API = ("unit_scenarios_missing: no scenario directory for unit 'api' in the unit-partitioned scenario "
                "directory")
_PASS = "print('ok')\n"
_FAIL = "raise SystemExit(4)\n"


class TestMechanicalChecksParallelHooks(unittest.TestCase):
    """Mechanical Checks run the Repository hooks concurrently whenever `check_harness` accepts ``parallel_hooks``."""

    def test_parallel_hooks_kwargs_inspects_the_checker_signature(self):
        from factonio.harness import check_harness
        from factonio.harness.mechanical_checks import parallel_hooks_kwargs

        def named(repo_spec: str, *, parallel_hooks: bool = False) -> None: ...
        def var_kw(repo_spec: str, **kwargs: Any) -> None: ...
        def fixed(repo_spec: str, *, run_hooks: bool = False) -> None: ...

        self.assertEqual(parallel_hooks_kwargs(check_harness), {"parallel_hooks": True})
        self.assertEqual(parallel_hooks_kwargs(named), {"parallel_hooks": True})
        self.assertEqual(parallel_hooks_kwargs(var_kw), {"parallel_hooks": True})
        self.assertEqual(parallel_hooks_kwargs(fixed), {})
        self.assertEqual(parallel_hooks_kwargs(None), {})  # uninspectable: fail safe to the sequential default

    def test_rendezvous_hooks_overlap_in_manifest_order_without_checkout_writes(self):
        from factonio.harness import run_mechanical_checks

        with isolated_hermes_home(stores=True) as home, mock.patch("os.cpu_count", return_value=4):
            repo, markers = _rendezvous_repo(home)
            before = _git_state(repo)
            res = run_mechanical_checks(str(repo))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["hook_results"], [{"name": "arch", "ok": True}, {"name": "props", "ok": True}])
            self.assertEqual([h["name"] for h in res["required_hooks"]], ["arch", "props"])
            self.assertEqual(sorted(p.name for p in markers.iterdir()), ["arch", "props"])
            self.assertEqual(_git_state(repo), before)

    def test_forwards_parallel_hooks_and_keeps_fixed_signature_doubles(self):
        from factonio.harness import check_harness, run_mechanical_checks

        seen: list[dict[str, Any]] = []

        def spy(repo_spec: str, **kwargs: Any) -> dict[str, Any]:
            seen.append(kwargs)
            return check_harness(repo_spec, **kwargs)

        def fixed(repo_spec: str, *, run_doctor: bool, run_hooks: bool, run_read_only_probes: bool,
                  base_ref: Any) -> dict[str, Any]:
            seen.append({"fixed": True})
            return check_harness(repo_spec, run_doctor=run_doctor, run_hooks=run_hooks, run_read_only_probes=run_read_only_probes,
                                 base_ref=base_ref)

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            with mock.patch("factonio.harness.mechanical_checks.check_harness", spy):
                self.assertTrue(run_mechanical_checks(str(repo))["ok"])
            with mock.patch("factonio.harness.mechanical_checks.check_harness", fixed):
                res = run_mechanical_checks(str(repo))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["mechanical_checks_result"], PASSING_RECEIPT)
        self.assertEqual(seen, [{"run_doctor": True, "run_hooks": True, "run_read_only_probes": True, "base_ref": None,
                                 "parallel_hooks": True, "approval_key": f"path:{repo.resolve()}"}, {"fixed": True}])


class TestUnitScopedHoldoutDirs(unittest.TestCase):
    """`holdout/<unit-slug>/`: `harness.resolve_holdout_scope`, cache-dir pruning and `run_mechanical_checks(unit=...)`."""

    def test_resolve_holdout_scope_modes(self):
        from factonio.harness import resolve_holdout_scope

        with isolated_hermes_home(stores=True) as home:
            top = _scenarios(home, {"api/check_api.py": _PASS, "web/check_web.py": _FAIL, "shared.md": "x"})
            root = top.resolve()
            self.assertEqual(resolve_holdout_scope(top), {"root": root, "scoped_dir": root, "unit": None,
                                                          "mode": "all", "subdir": None, "errors": []})
            self.assertEqual(resolve_holdout_scope(top, unit="API"),
                             {"root": root, "scoped_dir": root / "api", "unit": "api", "mode": "unit",
                              "subdir": "api", "errors": []})
            self.assertEqual(resolve_holdout_scope(top, unit="cli"),
                             {"root": root, "scoped_dir": None, "unit": "cli", "mode": "missing", "subdir": None,
                              "errors": [_MISSING_API.replace("'api'", "'cli'")]})
        with isolated_hermes_home(stores=True) as home:
            top = _scenarios(home, {"check_flat.py": _PASS, ".pytest_cache/x": "", "__pycache__/y.pyc": "",
                                    "node_modules/z.js": ""})
            scope = resolve_holdout_scope(top, unit="api")
            self.assertEqual((scope["mode"], scope["scoped_dir"], scope["errors"]), ("flat", top.resolve(), []))

    def test_symlinks_and_special_entries_fail_closed_without_following(self):
        from factonio.harness import resolve_holdout_scope

        with isolated_hermes_home(stores=True) as home:
            top = _scenarios(home, {"web/check_web.py": _PASS})
            elsewhere = home / "elsewhere"
            elsewhere.mkdir()
            os.symlink(elsewhere, top / "api")
            scope = resolve_holdout_scope(top, unit="api")
            self.assertEqual((scope["mode"], scope["scoped_dir"], scope["subdir"]), ("bad", None, None))
            self.assertEqual(scope["errors"], [f"1 {_BAD_ENTRIES}"])
        with isolated_hermes_home(stores=True) as home:
            top = _scenarios(home, {"api/check_api.py": _PASS})
            os.symlink(home, top / "__pycache__")
            os.mkfifo(top / "pipe")
            scope = resolve_holdout_scope(top, unit="api")
            self.assertEqual((scope["mode"], scope["scoped_dir"]), ("bad", None))
            self.assertEqual(scope["errors"], [f"2 {_BAD_ENTRIES}"])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root bypasses mode-000 permissions")
    def test_unreadable_top_level_entry_leaves_the_unit_unclassified(self):
        from factonio.harness import resolve_holdout_scope, run_mechanical_checks
        from factonio.foundation.vocabulary import contains_holdout_reference

        for locked_rel, files in (("web", {"web/check_web_secret.py": _PASS}),
                                  (".pytest_cache", {".pytest_cache/v_secret": "x"}),
                                  ("__pycache__", {"__pycache__/x_secret.pyc": "x"}),
                                  ("notes_secret.md", {"notes_secret.md": "x"})):
            with self.subTest(locked=locked_rel), isolated_hermes_home(stores=True) as home:
                repo = _harnessed_repo(home)
                marker = home / "ran.txt"
                top = _scenarios(home, {"api/check_api.py": _marker_script(marker), **files})
                locked = top / locked_rel
                locked.chmod(0)
                try:
                    scope = resolve_holdout_scope(top, unit="api")
                    res = run_mechanical_checks(str(repo), holdout_dir=top, unit="api")
                finally:
                    locked.chmod(0o755)
                self.assertEqual((scope["mode"], scope["scoped_dir"], scope["subdir"], scope["errors"]),
                                 ("bad", None, None, [f"1 {_BAD_ENTRIES}"]))
                self.assertEqual((res["ok"], res["holdout_scenarios"], res["errors"], res["unit"]),
                                 (True, None, [], "api"))
                self.assertFalse(marker.exists())
                dump = json.dumps(res)
                for leak in (str(top), "secret", "web", "cache", "notes"):
                    self.assertNotIn(leak, dump)
                for public in (res["mechanical_checks_result"], res["errors"], res["unit"]):
                    self.assertFalse(contains_holdout_reference(json.dumps(public)), public)

    def test_invalid_unit_raises_before_touching_disk(self):
        from factonio.harness import resolve_holdout_scope, run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            missing = home / "no-such-dir"
            for bad in ("../api", "a/b", "", "  ", "a\x00b", "holdout", "a_b", 5, True, ["api"]):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^unit "):
                    resolve_holdout_scope(missing, unit=bad)
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^unit "):
                    run_mechanical_checks(str(missing), holdout_dir=missing, unit=bad)

    def test_walk_prunes_real_cache_dirs_but_not_symlinked_ones(self):
        from factonio.harness.mechanical_checks import walk_scenarios

        with isolated_hermes_home(stores=True) as home:
            top = _scenarios(home, {"a.py": "", "api/b.py": "", "api/__pycache__/b.pyc": "", ".pytest_cache/v": "",
                                    "node_modules/m.js": "", "api/.hidden/c.py": ""})
            self.assertEqual(walk_scenarios(top), (["a.py", "api/b.py"], []))
            os.symlink(home, top / "api" / ".cache")
            self.assertEqual(walk_scenarios(top), (["a.py", "api/b.py"], [f"1 {_BAD_ENTRIES}"]))

    def test_unit_lists_only_its_own_scenarios(self):
        from factonio.harness import run_mechanical_checks
        from factonio.foundation.vocabulary import contains_holdout_reference

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            marker = home / "ran.txt"
            top = _scenarios(home, {"api/check_api_secret.py": _marker_script(marker), "api/story.md": "x",
                                    "web/check_web_secret.py": _FAIL, "top_secret.py": _FAIL})
            res = run_mechanical_checks(str(repo), holdout_dir=top, unit="api")
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(set(res), _MECHANICAL_CHECKS_KEYS | {"unit"})
            self.assertEqual((res["unit"], res["holdout_scenarios"]), ("api", _prose(2)))
            dump = json.dumps(res)
            for leak in (str(top), "secret", "web", "story"):
                self.assertNotIn(leak, dump)
            for public in (res["mechanical_checks_result"], res["errors"], res["unit"], res["holdout_scenarios"]):
                self.assertFalse(contains_holdout_reference(json.dumps(public)), public)
            unscoped = run_mechanical_checks(str(repo), holdout_dir=top)
            self.assertEqual(set(unscoped), _MECHANICAL_CHECKS_KEYS)
            self.assertEqual((unscoped["ok"], unscoped["holdout_scenarios"]), (True, _prose(4)))
            self.assertFalse(marker.exists())

    def test_missing_unit_in_partitioned_dir_is_unclassified(self):
        from factonio.harness import run_mechanical_checks
        from factonio.foundation.vocabulary import contains_holdout_reference, scrub_public

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            marker = home / "ran.txt"
            top = _scenarios(home, {"web/check_web.py": _marker_script(marker)})
            res = run_mechanical_checks(str(repo), holdout_dir=top, unit="api")
            self.assertEqual((res["ok"], res["unit"], res["holdout_scenarios"], res["errors"]),
                             (True, "api", None, []))
            self.assertFalse(marker.exists(), "no other unit's script may run")
            self.assertFalse(contains_holdout_reference(_MISSING_API))
            self.assertEqual(scrub_public(_MISSING_API), _MISSING_API)
            self.assertNotIn("web", json.dumps(res))

    def test_flat_dir_with_unit_falls_back_to_every_scenario(self):
        from factonio.harness import run_mechanical_checks

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            top = _scenarios(home, {"check_one.py": _PASS, "check_two.py": _PASS, "__pycache__/x.pyc": "",
                                    ".pytest_cache/README.md": "x"})
            res = run_mechanical_checks(str(repo), holdout_dir=top, unit="api")
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual((res["unit"], res["holdout_scenarios"]), ("api", _prose(2)))

    def test_cli_and_tool_forward_unit(self):
        from factonio.entrypoints.agent_tools import _tool_bootstrap_verify

        with isolated_hermes_home(stores=True) as home:
            repo = _harnessed_repo(home)
            top = _scenarios(home, {"api/check_api.py": _PASS, "web/check_web.py": _FAIL})
            base = ("harness", "run-mechanical-checks", str(repo), "--holdout-dir", str(top))
            code, out, _ = _run_cli(*base, "--unit", "api", "--json")
            self.assertEqual((code, json.loads(out)["ok"], json.loads(out)["unit"]), (0, True, "api"))
            self.assertEqual(json.loads(out)["holdout_scenarios"], _prose(1))
            code, out, _ = _run_cli(*base, "--unit", "api")
            self.assertEqual(code, 0)
            self.assertIn("  unit: api", out)
            code, out, _ = _run_cli(*base, "--unit", "cli", "--json")
            self.assertEqual((code, json.loads(out)["holdout_scenarios"], json.loads(out)["unit"]), (0, None, "cli"))
            code, out, _ = _run_cli(*base, "--unit", "../web", "--json")
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertIn("unit", json.loads(out)["error"])
            code, out, _ = _run_cli(*base, "--json")
            self.assertEqual((code, json.loads(out)["holdout_scenarios"]), (0, _prose(2)))
            self.assertNotIn("unit", json.loads(out))
            args = {"action": "run-mechanical-checks", "repo": str(repo), "holdout_dir": str(top)}
            res = _tool_bootstrap_verify({**args, "unit": "api"})
            self.assertEqual((res["ok"], res["unit"]), (True, "api"))
            for bad in (None, "", "Web/x", 3):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    _tool_bootstrap_verify({**args, "unit": bad})


def _eligible_fast_path(**over: Any) -> dict[str, Any]:
    return {
        "enabled": True, "changed_files": ["validators.py"], "pure_core_globs": ["validators.py"],
        "required_hooks": [{"name": "arch", "kind": "architecture", "optional": False},
                           {"name": "props", "kind": "property_test", "optional": False}],
        "hook_results": [{"name": "arch", "ok": True}, {"name": "props", "ok": True}],
        "mechanical_checks_result": dict(PASSING_RECEIPT), "holdout_scenarios": [],
        "has_ui": False, "formal_specs_in_sync": True, **over,
    }


def _spawn(home: Path, **kwargs: Any) -> dict[str, Any]:
    from factonio.orchestrator import spawn_verification_pair
    from tests._repo_fixtures import _register

    _register(home)
    return spawn_verification_pair("acme/svc", "t-la", 5, head_sha=SHA, **kwargs)


def _spawn_rows(workstream: str = "t-la") -> list[dict[str, Any]]:
    from factonio.trail import query_decisions

    return [r for r in query_decisions(workstream=workstream, phase="verify") if r["decision"] == "spawn_verify"]


class TestMechanicalOnlySingleCard(unittest.TestCase):
    def test_clean_receipt_spawns_only_the_diff_card(self):
        from factonio.foundation.vocabulary import contains_holdout_reference
        from tests._repo_fixtures import _get_task
        from tests.test_verify_panel import _task_count

        with isolated_hermes_home(stores=True) as home:
            res = _spawn(home, fast_path=_eligible_fast_path())
            self.assertEqual(_task_count(), 1)
            self.assertEqual((res["verify_behavior_task_id"], res["blackbox_card_id"], res["behavior_model"]),
                             (None, None, None))
            self.assertEqual(res["blackbox_mode"], "mechanical_only")
            self.assertEqual(res["mechanical_checks_receipt"], PASSING_RECEIPT)
            self.assertEqual(res["verification_mode"]["diff_mode"], "fast_path")
            diff = _get_task(res["verify_code_task_id"])
            self.assertEqual(diff.title, "[verify:code] acme/svc#5")
            self.assertIn("- Diff mode: `fast_path`", diff.body)
            self.assertNotIn("scenario-01", diff.body)
            self.assertNotIn("Exploratory Checks", diff.body)
            row = _spawn_rows()[0]
            ev = row["evidence"]
            self.assertEqual((ev["blackbox_mode"], ev["verify_behavior_task_id"], ev["blackbox_card_id"],
                              ev["diff_mode"], ev["verify_code_task_id"]),
                             ("mechanical_only", None, None, "fast_path", res["verify_code_task_id"]))
            self.assertEqual(ev["mechanical_checks_receipt"], PASSING_RECEIPT)
            self.assertFalse(contains_holdout_reference(json.dumps(ev)))

    def test_anything_short_of_a_clean_standard_fast_path_keeps_both_cards(self):
        from tests.test_verify_panel import _task_count

        cases = {
            "no fast_path": {},
            "failing receipt": {"fast_path": _eligible_fast_path(mechanical_checks_result={**PASSING_RECEIPT, "ok": False})},
            "none sub-flag": {"fast_path": _eligible_fast_path(mechanical_checks_result={**PASSING_RECEIPT, "repo_clean": None})},
            "holdout reference": {"fast_path": _eligible_fast_path(mechanical_checks_result={**PASSING_RECEIPT,
                                                                                    "note": "holdout/s1.md"})},
            "prose scenario": {"fast_path": _eligible_fast_path(holdout_scenarios=[{"executable": False}])},
            "stale executable scenario": {"fast_path": _eligible_fast_path(holdout_scenarios=[{"executable": True}])},
            "unclassified scenarios": {"fast_path": _eligible_fast_path(holdout_scenarios=None)},
            "full diff": {"fast_path": _eligible_fast_path(changed_files=["commands.py"])},
            "not a mapping": {"fast_path": _eligible_fast_path(mechanical_checks_result=[True])},
        }
        for label, kwargs in cases.items():
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                res = _spawn(home, **kwargs)
                self.assertEqual(_task_count(), 2)
                self.assertEqual(res["blackbox_mode"], "full")
                self.assertEqual(res["blackbox_card_id"], res["verify_behavior_task_id"])
                self.assertIsNotNone(res["verify_behavior_task_id"])
                self.assertNotIn("mechanical_checks_receipt", res)
                ev = _spawn_rows()[0]["evidence"]
                self.assertEqual((ev["blackbox_mode"], ev["blackbox_card_id"]),
                                 ("full", res["verify_behavior_task_id"]))
                self.assertNotIn("mechanical_checks_receipt", ev)

    def test_high_rigor_panel_never_skips_blackbox(self):
        from tests.test_verify_panel import _task_count

        with isolated_hermes_home(stores=True) as home:
            res = _spawn(home, fast_path=_eligible_fast_path(), rigor="high",
                         panel_models=["openai/gpt-5", "anthropic/claude-opus-4-6"])
            self.assertEqual(_task_count(), 4)
            self.assertEqual(res["verification_mode"]["diff_mode"], "full")
            self.assertEqual((res["blackbox_mode"], res["blackbox_card_id"]),
                             ("full", res["verify_behavior_task_id"]))
            ev = _spawn_rows()[0]["evidence"]
            self.assertEqual((ev["blackbox_mode"], ev["blackbox_card_id"]),
                             ("full", res["verify_behavior_task_id"]))

    def test_tool_forwards_fast_path_raw(self):
        from factonio.entrypoints.agent_tools import _SPAWN_VERIFY_TOOL, _tool_spawn_verify
        from factonio.orchestrator import _FAST_PATH_KEYS
        from tests._repo_fixtures import _register
        from tests.test_verify_panel import _task_count

        props = _SPAWN_VERIFY_TOOL.parameters["properties"]
        self.assertEqual(set(props["fast_path"]["properties"]), set(_FAST_PATH_KEYS))
        self.assertNotIn("fast_path", _SPAWN_VERIFY_TOOL.parameters["required"])
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = _tool_spawn_verify({"repo": "acme/svc", "workstream": "t-la", "change_id": 5, "head_sha": SHA,
                                      "fast_path": _eligible_fast_path()})
            self.assertEqual((res["blackbox_mode"], _task_count()), ("mechanical_only", 1))
            for bad in ({**_eligible_fast_path(), "surprise": 1}, ["enabled"], "yes"):
                with self.assertRaises(ValueError):
                    _tool_spawn_verify({"repo": "acme/svc", "workstream": "t-la", "change_id": 6, "fast_path": bad})
            self.assertEqual(_task_count(), 1)
            weak = _tool_spawn_verify({"repo": "acme/svc", "workstream": "t-la", "change_id": 7,
                                       "fast_path": _eligible_fast_path(enabled="true")})
            self.assertEqual((weak["blackbox_mode"], weak["verification_mode"]["diff_mode"]), ("full", "full"))


class TestDownstreamConsumers(unittest.TestCase):
    def _local(self, home: Path, *, receipt: Any = PASSING_RECEIPT, verdict: str = "pass") -> tuple[dict, Path]:
        res = _spawn_local(home, verdict=verdict)
        self.assertEqual(res["blackbox_mode"], "mechanical_only")
        if receipt is not PASSING_RECEIPT:
            _supersede_with_receipt(res, receipt)
        return res, home / ".hermes" / "kanban.db"

    def test_local_status_accepts_a_valid_deterministic_receipt(self):
        from factonio.metrics import compute_metrics
        from factonio.verification.panel import local_branch_verification_status

        with isolated_hermes_home(stores=True) as home:
            res, _ = self._local(home)
            db = Path(os.environ["HERMES_KANBAN_DB"])
            status = local_branch_verification_status(db, repo="acme/svc", branch="feat", head_sha=res["sha"])
            self.assertEqual((status["verified"], status["mode"], status["consensus"], status["blackbox_mode"]),
                             (True, "standard", "pass", "mechanical_only"))
            self.assertEqual(status["reason"], f"verify-code and Mechanical Checks passed at {res['sha']}.")
            bb = compute_metrics(db)["verification"]["behavior"]
            self.assertEqual((bb["pass"], bb["mechanical_only"], bb["inconclusive"], bb["pass_rate"]),
                             (1, 1, 0, 1.0))

    def test_local_status_and_metrics_fail_closed_on_a_bad_receipt(self):
        from factonio.metrics import compute_metrics
        from factonio.verification.panel import local_branch_verification_status

        for label, receipt in (("failing", {**PASSING_RECEIPT, "ok": False}), ("missing", None),
                               ("holdout", {**PASSING_RECEIPT, "note": "holdout/x.md"})):
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                res, _ = self._local(home, receipt=receipt)
                db = Path(os.environ["HERMES_KANBAN_DB"])
                status = local_branch_verification_status(db, repo="acme/svc", branch="feat", head_sha=res["sha"])
                self.assertEqual((status["verified"], status["consensus"], status["blackbox_mode"]),
                                 (False, "pending", "mechanical_only"))
                self.assertIn("Mechanical Checks receipt", status["reason"])
                bb = compute_metrics(db)["verification"]["behavior"]
                self.assertEqual((bb["pass"], bb["mechanical_only"], bb["inconclusive"]), (0, 0, 1))

    def test_pending_diff_card_keeps_local_status_pending(self):
        from factonio.verification.panel import local_branch_verification_status

        with isolated_hermes_home(stores=True) as home:
            res, _ = self._local(home, verdict="")
            db = Path(os.environ["HERMES_KANBAN_DB"])
            status = local_branch_verification_status(db, repo="acme/svc", branch="feat", head_sha=res["sha"])
            self.assertEqual((status["verified"], status["consensus"]), (False, "pending"))
            self.assertEqual(status["reason"], "Local verification incomplete: missing a done explicit pass for "
                                               "verify-code.")

    def test_metrics_cli_prints_mechanical_only(self):
        with isolated_hermes_home(stores=True) as home:
            self._local(home)
            code, out, _ = _run_cli("metrics")
            self.assertEqual(code, 0)
            self.assertIn("Behavior Check: pass=1 reject=0 inconclusive=0 pass_rate=100.0% mechanical_only=1",
                          out)


def _spawn_local(home: Path, *, verdict: str) -> dict[str, Any]:
    from factonio.orchestrator import spawn_verification_pair
    from tests._repo_fixtures import _register

    _register(home, git_repo=True)
    subprocess.run(["git", "-C", str(home / "dev" / "svc"), "branch", "feat"], check=True)
    sha = subprocess.run(["git", "-C", str(home / "dev" / "svc"), "rev-parse", "HEAD"], capture_output=True,
                         text=True, check=True).stdout.strip()
    res = spawn_verification_pair("acme/svc", "t-loc", branch="feat", head_sha=sha,
                                  fast_path=_eligible_fast_path(mechanical_checks_result=dict(PASSING_RECEIPT)))
    _complete(res["verify_code_task_id"], verdict)
    return {**res, "sha": sha}


def _complete(task_id: str, verdict: str) -> None:
    from tests._repo_fixtures import _complete as complete

    if verdict:
        complete(task_id, verdict)


def _supersede_with_receipt(res: dict[str, Any], receipt: Any) -> None:
    """Re-record the row as a legacy (pre-persistence-scrub) row, so consumers' own barrier checks stay tested."""
    from factonio.trail import log_decision, query_decisions

    prior = [r for r in query_decisions(workstream="t-loc", phase="verify") if r["decision"] == "spawn_verify"][0]
    evidence = {**prior["evidence"], "mechanical_checks_receipt": receipt}
    with mock.patch("factonio.trail.decisions.scrub_public", side_effect=lambda value: value):
        log_decision("spawn_verify", workstream="t-loc", phase="verify", evidence=evidence, supersedes_id=prior["id"],
                     why="re-recorded receipt")


class TestMechanicalChecksMetricsTargetMatching(unittest.TestCase):
    """`compute_metrics` counts a Mechanical Checks pass only when its target matches the named Diff card."""

    def _local(self, home: Path) -> dict[str, Any]:
        res = _spawn_local(home, verdict="")
        self.assertEqual(res["blackbox_mode"], "mechanical_only")
        return res

    def _pr(self, home: Path) -> dict[str, Any]:
        res = _spawn(home, fast_path=_eligible_fast_path())
        self.assertEqual(res["blackbox_mode"], "mechanical_only")
        return res

    def _assert_counts(self, *, passed: int) -> None:
        from factonio.metrics import compute_metrics

        for label, out in (("api", compute_metrics(Path(os.environ["HERMES_KANBAN_DB"]))), ("cli", _metrics_json())):
            with self.subTest(label):
                bb = out["verification"]["behavior"]
                self.assertEqual((bb["pass"], bb["inconclusive"], bb.get("mechanical_only", 0)),
                                 (passed, 1 - passed, passed))
                self.assertEqual(out["escapes"]["verified_total"], passed)

    def test_exact_local_and_pr_targets_pass(self):
        for label, make in (("local", self._local), ("pr", self._pr)):
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                make(home)
                self._assert_counts(passed=1)

    def test_historical_spawn_rows_count_identically(self):
        legacy = {"blackbox_mode": "layer_a_deterministic", "layer_a_receipt": dict(PASSING_RECEIPT)}
        for label, make, workstream in (("local", self._local, "t-loc"), ("pr", self._pr, "t-la")):
            for receipt, passed in ((PASSING_RECEIPT, 1), ({**PASSING_RECEIPT, "read_only_probes_ok": False}, 0)):
                with self.subTest(label, passed=passed), isolated_hermes_home(stores=True) as home:
                    make(home)
                    _supersede(workstream, drop=("mechanical_checks_receipt",), **{**legacy, "layer_a_receipt": receipt})
                    self._assert_counts(passed=passed)

    def test_any_target_mismatch_is_inconclusive(self):
        cases = {
            "local": (self._local, "t-loc", {"branch": "other", "base_branch": "dev", "head_sha": "d" * 40,
                                             "verify_code_task_id": "t_missing", "verify_diff_task_id": "t_missing",
                                             "target_mode": "pr", "pr_number": 5}),
            "pr": (self._pr, "t-la", {"pr_number": 6, "verify_code_task_id": "t_missing",
                                      "verify_diff_task_id": "t_missing", "target_mode": "local", "branch": "feat"}),
        }
        for kind, (make, workstream, changes) in cases.items():
            for field, value in changes.items():
                with self.subTest(kind=kind, field=field), isolated_hermes_home(stores=True) as home:
                    make(home)
                    # A legacy-only row (no canonical key) is matched through `verify_diff_task_id`.
                    _supersede(workstream, drop=_LEGACY_ONLY_DROP.get(field, ()), **{field: value})
                    self._assert_counts(passed=0)

    def test_pr_head_sha_must_match_the_diff_card_expected_head(self):
        cases = {"superseded": "d" * 40, "missing": None, "abbreviated": "c" * 12, "non-hex": "z" * 40,
                 "not a string": 7, "padded": f" {SHA}"}
        for label, value in cases.items():
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                self._pr(home)
                _supersede("t-la", head_sha=value)
                self._assert_counts(passed=0)
        with self.subTest("key removed"), isolated_hermes_home(stores=True) as home:
            self._pr(home)
            _supersede("t-la", drop=("head_sha",))
            self._assert_counts(passed=0)
        with self.subTest("case-insensitive exact SHA"), isolated_hermes_home(stores=True) as home:
            self._pr(home)
            _supersede("t-la", head_sha=SHA.upper())
            self._assert_counts(passed=1)

    def test_pr_fast_path_without_a_full_head_sha_keeps_the_blackbox_card(self):
        from factonio.orchestrator import spawn_verification_pair
        from tests._repo_fixtures import _register
        from tests.test_verify_panel import _task_count

        for label, head in (("missing", None), ("abbreviated", "c" * 12)):
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                _register(home)
                res = spawn_verification_pair("acme/svc", "t-la", 5, head_sha=head, fast_path=_eligible_fast_path())
                self.assertEqual((res["blackbox_mode"], _task_count()), ("full", 2))
                self.assertIsNotNone(res["verify_behavior_task_id"])

    def test_diff_card_expected_head_stamp_is_parsed_strictly(self):
        from factonio.metrics import _card_expected_head

        line = f"- Expected HEAD SHA: `{SHA}`"
        self.assertEqual(_card_expected_head({"body": f"x\n{line}\ny"}), SHA)
        self.assertEqual(_card_expected_head({"body": f"{line}\n{line}"}), SHA)
        self.assertEqual(_card_expected_head({"body": f"- Expected HEAD SHA: `{SHA.upper()}`"}), SHA)
        for body in ("", None, "- Expected HEAD SHA: `abc`", f"- Expected HEAD SHA: {SHA}",
                     f"{line}\n- Expected HEAD SHA: `{'d' * 40}`", f"  {line}", f"{line} trailing"):
            with self.subTest(body=body):
                self.assertIsNone(_card_expected_head({"body": body}))

    def test_pr_number_must_be_an_exact_int_and_workstream_must_match(self):
        for label, changes in (("bool", {"pr_number": True}), ("str", {"pr_number": "5"})):
            with self.subTest(label), isolated_hermes_home(stores=True) as home:
                self._pr(home)
                _supersede("t-la", **changes)
                self._assert_counts(passed=0)
        with self.subTest("workstream"), isolated_hermes_home(stores=True) as home:
            res = self._pr(home)
            _supersede("t-la", new_workstream="t-other", verify_diff_task_id=res["verify_code_task_id"])
            from factonio.metrics import compute_metrics

            bb = compute_metrics(Path(os.environ["HERMES_KANBAN_DB"]), workstream="t-other")["verification"]["behavior"]
            self.assertEqual((bb["pass"], bb["inconclusive"]), (0, 1))


class TestMechanicalChecksMetricsAssigneeScope(unittest.TestCase):
    """`compute_metrics(assignee=...)` scopes Mechanical Checks rows by the named Diff card's assignee."""

    def _counts(self, **kwargs: Any) -> tuple[int, int, int, int, int, int]:
        from factonio.metrics import compute_metrics

        out = compute_metrics(Path(os.environ["HERMES_KANBAN_DB"]), **kwargs)
        bb, diff = out["verification"]["behavior"], out["verification"]["code"]
        return (out["totals"]["cards"], diff["pass"], bb["pass"], bb["inconclusive"],
                bb.get("mechanical_only", 0), out["escapes"]["verified_total"])

    def test_matching_assignee_counts_the_pass(self):
        with isolated_hermes_home(stores=True) as home:
            _spawn_local(home, verdict="pass")
            self.assertEqual(self._counts(), (1, 1, 1, 0, 1, 1))
            self.assertEqual(self._counts(assignee="factonio"), (1, 1, 1, 0, 1, 1))

    def test_other_assignee_excludes_the_row_entirely(self):
        with isolated_hermes_home(stores=True) as home:
            _spawn_local(home, verdict="pass")
            self.assertEqual(self._counts(assignee="does-not-exist"), (0, 0, 0, 0, 0, 0))

    def test_diff_card_reassigned_elsewhere_is_out_of_scope(self):
        import sqlite3
        from contextlib import closing

        with isolated_hermes_home(stores=True) as home:
            res = _spawn_local(home, verdict="pass")
            with closing(sqlite3.connect(os.environ["HERMES_KANBAN_DB"])) as conn, conn:
                conn.execute("UPDATE tasks SET assignee = 'someone-else' WHERE id = ?", (res["verify_code_task_id"],))
            self.assertEqual(self._counts(), (0, 0, 0, 0, 0, 0))
            self.assertEqual(self._counts(assignee="someone-else"), (1, 1, 1, 0, 1, 1))

    def test_missing_diff_card_on_matching_assignee_stays_inconclusive(self):
        with isolated_hermes_home(stores=True) as home:
            _spawn_local(home, verdict="pass")
            _supersede("t-loc", verify_code_task_id="t_missing", verify_diff_task_id="t_missing")
            self.assertEqual(self._counts()[2:5], (0, 1, 0))


class TestMechanicalChecksTempDirCleanup(unittest.TestCase):
    """`_remove_temp_dir` (Mechanical Verification worktree teardown) never follows a symlink."""

    def test_tmpdir_replaced_by_a_symlink_is_unlinked_not_followed(self):
        from factonio.harness import _remove_temp_dir

        with isolated_hermes_home(stores=True) as home:
            target = home / "outside"
            target.mkdir()
            (target / "keep.txt").write_text("k")
            os.chmod(target, 0o500)
            link = home / "factonio-layer-a-link"
            os.symlink(target, link)
            try:
                self.assertTrue(_remove_temp_dir(link))
                self.assertFalse(os.path.lexists(link))
                self.assertEqual((target / "keep.txt").read_text(), "k")
                self.assertEqual(os.stat(target).st_mode & 0o777, 0o500)
            finally:
                os.chmod(target, 0o700)


def _metrics_json() -> dict[str, Any]:
    code, out, err = _run_cli("metrics", "--json")
    assert code == 0, err
    return json.loads(out)


_LEGACY_ONLY_DROP: dict[str, tuple[str, ...]] = {"verify_diff_task_id": ("verify_code_task_id",)}


def _supersede(workstream: str, *, new_workstream: str = "", drop: tuple[str, ...] = (), **changes: Any) -> None:
    from factonio.trail import log_decision, query_decisions

    prior = [r for r in query_decisions(workstream=workstream, phase="verify") if r["decision"] == "spawn_verify"][0]
    evidence = {k: v for k, v in {**prior["evidence"], **changes}.items() if k not in drop}
    log_decision("spawn_verify", workstream=new_workstream or workstream, phase="verify", evidence=evidence,
                 supersedes_id=prior["id"], why="re-recorded target")


MALFORMED_FLAG_VALUES: tuple[Any, ...] = (0, 1, "yes", "true", [], {}, False, None)
STRICT_MECHANICAL_CHECKS_FLAGS: tuple[str, ...] = ("read_only_probes_ok", "doctor_ok", "hooks_ok", "formal_specs_in_sync", "scripts_ok",
                                         "repo_clean", "ran", "ok", "harness_valid", "executable_holdouts_ok",
                                         "custom_ok")


def _malformed_receipts() -> list[tuple[str, Any, dict[str, Any]]]:
    return [(flag, value, {**PASSING_RECEIPT, flag: value})
            for flag in STRICT_MECHANICAL_CHECKS_FLAGS for value in MALFORMED_FLAG_VALUES]


class TestStrictMechanicalChecksBooleanFlags(unittest.TestCase):
    """Every Mechanical Checks boolean sub-flag must be exactly ``True``: truthy or falsy non-bools never earn the fast path."""

    def test_fast_path_and_receipt_validation_fail_closed(self):
        from factonio.verification.formal import evaluate_verification_fast_path
        from factonio.verification.panel import valid_mechanical_checks_receipt

        self.assertEqual(evaluate_verification_fast_path(**_eligible_fast_path())["diff_mode"], "fast_path")
        self.assertTrue(valid_mechanical_checks_receipt(PASSING_RECEIPT))
        for flag, value, receipt in _malformed_receipts():
            with self.subTest(flag=flag, value=value):
                mode = evaluate_verification_fast_path(**_eligible_fast_path(mechanical_checks_result=receipt))
                self.assertEqual((mode["diff_mode"], mode["exploratory_checks_required"]), ("full", True))
                self.assertTrue(any("Mechanical Checks" in r for r in mode["diff_escalation_reasons"]), mode)
                self.assertFalse(valid_mechanical_checks_receipt(receipt))

    def test_spawn_keeps_both_cards(self):
        from factonio.entrypoints.agent_tools import _tool_spawn_verify
        from factonio.orchestrator import spawn_verification_pair
        from tests._repo_fixtures import _register
        from tests.test_verify_panel import _task_count

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for pr, (flag, value, receipt) in enumerate(_malformed_receipts(), start=10):
                with self.subTest(flag=flag, value=value):
                    before = _task_count()
                    fast_path = _eligible_fast_path(mechanical_checks_result=receipt)
                    res = (_tool_spawn_verify({"repo": "acme/svc", "workstream": "t-la", "change_id": pr, "head_sha": SHA,
                                               "fast_path": fast_path})
                           if pr % 2 else spawn_verification_pair("acme/svc", "t-la", pr, head_sha=SHA,
                                                                  fast_path=fast_path))
                    self.assertEqual(_task_count() - before, 2)
                    self.assertEqual(res["blackbox_mode"], "full")
                    self.assertIsNotNone(res["verify_behavior_task_id"])
                    self.assertNotIn("mechanical_checks_receipt", res)
                    ev = _spawn_rows()[0]["evidence"]
                    self.assertEqual((ev["pr_number"], ev["blackbox_mode"]), (pr, "full"))
                    self.assertNotIn("mechanical_checks_receipt", ev)

    def test_local_status_and_metrics_count_malformed_receipts_inconclusive(self):
        from factonio.metrics import compute_metrics
        from factonio.verification.panel import local_branch_verification_status

        with isolated_hermes_home(stores=True) as home:
            res = _spawn_local(home, verdict="pass")
            self.assertEqual(res["blackbox_mode"], "mechanical_only")
            db = Path(os.environ["HERMES_KANBAN_DB"])
            for i, (flag, value, receipt) in enumerate(_malformed_receipts()):
                with self.subTest(flag=flag, value=value):
                    _supersede_with_receipt(res, receipt)
                    status = local_branch_verification_status(db, repo="acme/svc", branch="feat", head_sha=res["sha"])
                    self.assertEqual((status["verified"], status["consensus"]), (False, "pending"))
                    bb = compute_metrics(db)["verification"]["behavior"]
                    self.assertEqual((bb["pass"], bb.get("mechanical_only", 0), bb["inconclusive"]), (0, 0, 1))
                    if i % len(STRICT_MECHANICAL_CHECKS_FLAGS) == 0:
                        cli = _metrics_json()["verification"]["behavior"]
                        self.assertEqual((cli["pass"], cli.get("mechanical_only", 0), cli["inconclusive"]),
                                         (0, 0, 1))


class TestQuintScaffoldCommand(unittest.TestCase):
    def test_capability_uses_the_pinned_typescript_backend(self):
        from factonio.verification import formal as fv
        from factonio.harness.profiles import CAPABILITY_SPECS, LOCAL_INSTALL_PATHS, detect_capabilities
        from factonio.foundation.vocabulary import QUINT_BACKEND, QUINT_PACKAGE, QUINT_RUN_COMMAND

        self.assertEqual(QUINT_RUN_COMMAND, "npx --yes @informalsystems/quint@0.35.0 run --backend typescript")
        self.assertEqual((fv.QUINT_PACKAGE, fv.QUINT_BACKEND), (QUINT_PACKAGE, QUINT_BACKEND))
        spec = {s.name: s for s in CAPABILITY_SPECS}["quint"]
        self.assertEqual((spec.binary, spec.command, spec.deps), ("quint", QUINT_RUN_COMMAND, ("@informalsystems/quint",)))
        self.assertIn("node_modules/.bin/quint", LOCAL_INSTALL_PATHS)
        self.assertIn("node_modules/@informalsystems/quint/package.json", LOCAL_INSTALL_PATHS)

        def caps(files: set[str], which: Any, local: tuple[str, ...] = (), manifests: Any = None) -> list[dict]:
            return detect_capabilities(files, manifests=manifests or {}, stack_profiles=["generic"], which=which,
                                       local_installs=local)["formal_verifiers"]

        npx_only = caps({"spec.qnt"}, lambda b: "/usr/bin/npx" if b == "npx" else None)
        self.assertEqual([(c["name"], c["configured"], c["installed"], c["command"]) for c in npx_only],
                         [("quint", True, False, QUINT_RUN_COMMAND)])
        local = caps(set(), lambda b: None, ("node_modules/.bin/quint",))
        self.assertEqual([(c["name"], c["configured"], c["installed"]) for c in local], [("quint", False, True)])
        dep = caps(set(), lambda b: None, (), {"package_json": {"devDependencies": {"@informalsystems/quint": "0.35.0"}}})
        self.assertEqual([(c["name"], c["configured"]) for c in dep], [("quint", True)])
        self.assertEqual(caps(set(), lambda b: None), [])


@unittest.skipUnless(HAS_UVX, "uvx is required for the mypy floor")
class TestHyphenatedCheckout(unittest.TestCase):
    def test_mypy_and_static_hooks_pass_from_a_hyphenated_checkout(self):
        from factonio.harness import check_harness, run_harness_hooks

        with isolated_hermes_home(stores=True) as home:
            repo = _copy_tracked_checkout(PLUGIN_ROOT, home / "work" / "factonio-audit")
            approve_test_repo(repo)
            env = {k: v for k, v in os.environ.items() if k != "MYPY_CACHE_DIR"}
            proc = subprocess.run(["uvx", "mypy"], cwd=repo, capture_output=True, text=True, env=env, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Success: no issues found", proc.stdout)
            static = run_harness_hooks(repo, kinds=["static_check"])
            self.assertTrue(static["ok"], static["failed_required"])
            self.assertIn("mypy-core", [r["name"] for r in static["results"] if r["ok"]])
            chk = check_harness(str(repo))
            self.assertTrue(chk["valid"], chk["errors"])


def _spec_digest(repo: Path, paths: list[str]) -> str:
    """`covered_sha256` computed independently from the spec: sha256 over `path NUL mode NUL sha256(content) LF`,
    sorted by the path's UTF-8 bytes (a symlink's content is its target)."""
    import hashlib
    import stat

    lines = []
    for rel in sorted(paths, key=lambda p: p.encode()):
        st = os.lstat(repo / rel)
        if stat.S_ISLNK(st.st_mode):
            mode, data = "120000", os.fsencode(os.readlink(repo / rel))
        else:
            mode, data = ("100755" if st.st_mode & stat.S_IXUSR else "100644"), (repo / rel).read_bytes()
        lines.append(f"{rel}\0{mode}\0{hashlib.sha256(data).hexdigest()}\n".encode())
    return hashlib.sha256(b"".join(lines)).hexdigest()


def _digest_repo(home: Path, *, optional: bool = False) -> tuple[Path, str, str]:
    """A repo whose committed `formal_spec` covers `api/**` with `covered_sha256` = the live digest; returns
    ``(repo, head, digest)``."""
    from factonio.harness import bootstrap_verify_harness
    from tests.test_verify_harness import _formal, _git

    repo = _make_repo(home)
    _write(repo, "api/util.py", "y = 2\n")
    initial = _commit_all(repo, "util")
    digest = _spec_digest(repo, ["api/server.py", "api/util.py"])
    hook = _formal("model", ["api/**"], initial, covered_sha256=digest, optional=optional)
    bootstrap_verify_harness(str(repo), hooks=[hook])
    head = _commit_all(repo, "harness")
    _git(repo, "tag", "base")
    return repo, head, digest


def _model_entry(chk: dict[str, Any]) -> dict[str, Any]:
    return {e["name"]: e for e in chk["formal_invariants"]["invariants"]}["model"]


DIGEST = "0123456789abcdef" * 4
TRACE_CFG = ".factonio/formal/m_trace.json"


class TestCoveredSha256HookMetadata(unittest.TestCase):
    def test_covered_sha256_validation_is_fail_closed(self):
        from factonio.harness import FORMAL_SPEC_OPTIONAL_META_KEYS, validate_hooks
        from factonio.harness.schema import EXPLICIT_NULL_META, FORMAL_SPEC_DIGEST_META_KEYS
        from tests.test_verify_harness import _formal

        self.assertEqual((FORMAL_SPEC_OPTIONAL_META_KEYS, FORMAL_SPEC_DIGEST_META_KEYS),
                         (("trace_config",), ("covered_sha256",)))
        self.assertNotIn("covered_sha256", EXPLICIT_NULL_META)
        hook = validate_hooks([_formal("m", ["api/**"], "ab" * 20, covered_sha256=DIGEST)])[0]
        self.assertEqual(hook["covered_sha256"], DIGEST)
        self.assertNotIn("covered_sha256", validate_hooks([_formal("m", ["api/**"], "ab" * 20)])[0])
        # `null` is an absent key (not in EXPLICIT_NULL_META), like `sync_commit`: the stricter sync_commit contract.
        self.assertNotIn("covered_sha256", validate_hooks([_formal("m", ["api/**"], "ab" * 20, covered_sha256=None)])[0])
        for bad in ("", DIGEST.upper(), DIGEST[:-1], DIGEST + "0", f" {DIGEST}", f"{DIGEST}\n", "g" * 64,
                    "\u0661" * 64, 5, True, [DIGEST], {"sha": DIGEST}):
            with self.assertRaisesRegex(ValueError, "covered_sha256 must be 64 lowercase hex", msg=repr(bad)):
                validate_hooks([_formal("m", ["api/**"], "ab" * 20, covered_sha256=bad)])
        with self.assertRaisesRegex(ValueError, "sync_commit"):
            validate_hooks([{k: v for k, v in _formal("m", ["api/**"], "ab" * 20, covered_sha256=DIGEST).items()
                             if k != "sync_commit"}])
        for kind in ("static_check", "architecture", "code_health", "property_test", "mutation", "visual_diff",
                     "custom"):
            with self.assertRaisesRegex(ValueError, "only allowed on `formal_spec` hooks", msg=kind):
                validate_hooks([{"name": "x", "kind": kind, "command": "true", "covered_sha256": DIGEST}])

    def test_verify_md_round_trips_covered_sha256(self):
        from factonio.harness import bootstrap_verify_harness, discover_harness
        from factonio.harness.markdown import parse_md_hooks, render_verify_md
        from tests.test_verify_harness import _formal, _git

        hook = _formal("m", ["api/**"], "ab" * 20, trace_config=TRACE_CFG, covered_sha256=DIGEST)
        md = render_verify_md({"hooks": [hook]})
        self.assertIn(f"trace_config: `{TRACE_CFG}`; covered_sha256: `{DIGEST}`]", md)
        self.assertEqual(parse_md_hooks(md)[0]["covered_sha256"], DIGEST)
        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[{**hook, "sync_commit": _git(repo, "rev-parse", "HEAD")}])
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["hooks"][0]["covered_sha256"], DIGEST)
            path.write_text(json.dumps({k: v for k, v in manifest.items() if k != "hooks"}), encoding="utf-8")
            self.assertEqual(discover_harness(repo)["hooks"][0]["covered_sha256"], DIGEST)


class TestCoveredDigestFreshness(unittest.TestCase):
    """`covered_sha256` alone decides `formal_spec` freshness, live and at a commit, and fails closed."""

    def test_canonical_digest_is_order_independent_and_fail_closed(self):
        import hashlib

        from factonio.harness.schema import covered_content_digest, covered_digest_fresh, covered_file_mode

        a, b = hashlib.sha256(b"a").hexdigest(), hashlib.sha256(b"b").hexdigest()
        entries = [("z.py", "100644", a), ("\u00e9.py", "100755", b), ("Z.py", "120000", a)]
        expected = hashlib.sha256(b"".join(
            p.encode() + b"\0" + m.encode() + b"\0" + h.encode() + b"\n"
            for p, m, h in sorted(entries, key=lambda e: e[0].encode()))).hexdigest()
        self.assertEqual(covered_content_digest(entries), expected)
        self.assertEqual(covered_content_digest(reversed(entries)), expected)
        self.assertEqual(covered_content_digest([]), hashlib.sha256(b"").hexdigest())
        for bad in (("x", "040000", a), ("x", "160000", a), ("x", "100644", a.upper()), ("x", "100644", a[:-1])):
            self.assertIsNone(covered_content_digest([entries[0], bad]), bad)
        self.assertEqual([covered_file_mode(m) for m in (0o100644, 0o100744, 0o100600, 0o120777, 0o040755, 0o010644)],
                         ["100644", "100755", "100644", "120000", None, None])
        self.assertTrue(covered_digest_fresh(a, a))
        self.assertFalse(covered_digest_fresh(a, b))
        self.assertFalse(covered_digest_fresh(None, None))

    def test_every_covered_change_class_is_stale_live_and_at_the_commit(self):
        from factonio.harness import audit_harness, check_formal_specs_at_commit, check_harness
        from tests.test_verify_harness import _git

        def chmod_x(repo: Path) -> None:
            (repo / "api/util.py").chmod(0o755)

        def symlink_swap(repo: Path) -> None:
            (repo / "api/util.py").unlink()
            (repo / "api/util.py").symlink_to("server.py")

        mutations = {
            "edit": lambda repo: _write(repo, "api/util.py", "y = 3\n"),
            "add": lambda repo: _write(repo, "api/new.py", "z = 1\n"),
            "delete": lambda repo: (repo / "api/util.py").unlink(),
            "chmod": chmod_x,
            "symlink": symlink_swap,
        }
        with isolated_hermes_home(stores=True) as home:
            repo, head, digest = _digest_repo(home)
            chk = check_harness(str(repo))
            self.assertTrue(chk["valid"], chk["errors"])
            entry = _model_entry(chk)
            self.assertEqual((entry["status"], entry["sync_source"], entry["covered_sha256"],
                              entry["live_covered_sha256"]), ("in_sync", "covered_sha256", digest, digest))
            self.assertEqual(check_formal_specs_at_commit(repo, "HEAD")["ok"], True)
            audit = audit_harness(str(repo))
            self.assertEqual(audit["formal_invariants"]["invariants"][0]["live_covered_sha256"], digest)
            for label, mutate in mutations.items():
                with self.subTest(label):
                    _git(repo, "reset", "-q", "--hard", "base")
                    _git(repo, "clean", "-qfd")
                    mutate(repo)
                    live = _spec_digest(repo, [p for p in ("api/server.py", "api/util.py", "api/new.py")
                                               if os.path.lexists(repo / p)])
                    self.assertNotEqual(live, digest)
                    chk = check_harness(str(repo))
                    self.assertFalse(chk["valid"])
                    entry = _model_entry(chk)
                    self.assertEqual((entry["status"], entry["live_covered_sha256"]), ("stale", live))
                    self.assertEqual(chk["formal_invariants"]["unresolved_sync_commits"], [])
                    msg = [e for e in chk["errors"] if e.startswith("Stale required formal_spec 'model'")]
                    self.assertEqual(len(msg), 1, chk["errors"])
                    self.assertIn(f"no longer match covered_sha256 {digest[:12]}: ", msg[0])
                    self.assertTrue(msg[0].endswith(f"; re-prove it and set covered_sha256 to {live}"), msg[0])
                    committed = _commit_all(repo, label)
                    at = check_formal_specs_at_commit(repo, committed)
                    self.assertFalse(at["ok"])
                    self.assertEqual(at["stale_formal_specs"][0]["live_covered_sha256"], live)
                    self.assertTrue(at["findings"][0].endswith(f"set covered_sha256 to {live}"), at["findings"])
            _git(repo, "reset", "-q", "--hard", "base")
            self.assertEqual(check_formal_specs_at_commit(repo, "HEAD")["ok"], True)

    def test_unreadable_covered_file_and_optional_specs(self):
        from factonio.harness import check_harness

        with isolated_hermes_home(stores=True) as home:
            repo, _, _ = _digest_repo(home, optional=True)
            _write(repo, "api/util.py", "y = 3\n")
            chk = check_harness(str(repo))
            self.assertTrue(chk["valid"], chk["errors"])
            self.assertEqual(_model_entry(chk)["status"], "stale")
            self.assertTrue(any(w.startswith("Stale optional formal_spec 'model': covered file(s) no longer match")
                                for w in chk["warnings"]), chk["warnings"])
        if os.geteuid() == 0:
            self.skipTest("root reads mode-000 files")
        with isolated_hermes_home(stores=True) as home:
            repo, _, _ = _digest_repo(home)
            (repo / "api/util.py").chmod(0)
            try:
                chk = check_harness(str(repo))
            finally:
                (repo / "api/util.py").chmod(0o644)
            entry = _model_entry(chk)
            self.assertEqual((chk["valid"], entry["status"], entry["live_covered_sha256"]), (False, "stale", None))
            self.assertTrue(any("not a regular file or symlink" in e for e in chk["errors"]), chk["errors"])

    def test_invalid_covered_sha256_is_a_manifest_error_and_nothing_runs(self):
        from factonio.harness import check_harness

        with isolated_hermes_home(stores=True) as home:
            repo, _, digest = _digest_repo(home)
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            marker = home / "ran"
            manifest["hooks"][0].update(covered_sha256=digest.upper(), command=_marker_script(marker))
            path.write_text(json.dumps(manifest), encoding="utf-8")
            approve_test_repo(repo)
            chk = check_harness(str(repo), run_hooks=True)
            self.assertFalse(chk["valid"])
            self.assertTrue(any("covered_sha256 must be 64 lowercase hex" in e for e in chk["errors"]), chk["errors"])
            self.assertFalse(marker.exists())


class TestSquashMergeProvenance(unittest.TestCase):
    """`verified_commit` receipts are provenance (a squash merge may orphan them); `sync_commit` must resolve unless
    `covered_sha256` is declared, which makes it provenance too."""

    def _repo(self, home: Path, *, sync: str) -> tuple[Path, str, str]:
        from factonio.harness import bootstrap_verify_harness
        from tests.test_verify_harness import _formal, _git

        repo = _make_repo(home)
        initial = _git(repo, "rev-parse", "HEAD")
        # A pre-squash feature commit that the squash merge leaves unreachable, then garbage-collected.
        _git(repo, "checkout", "-q", "-b", "feature")
        _write(repo, "api/extra.py", "x = 1\n")
        orphan = _commit_all(repo, "pre-squash proof commit")
        _git(repo, "checkout", "-q", "-")
        _git(repo, "branch", "-q", "-D", "feature")
        _git(repo, "reflog", "expire", "--expire=now", "--all")
        _git(repo, "gc", "-q", "--prune=now")
        self.assertNotEqual(subprocess.run(["git", "cat-file", "-e", f"{orphan}^{{commit}}"], cwd=repo,
                                           capture_output=True, check=False).returncode, 0)
        receipt = {"verified_commit": orphan, "verified_at": "2026-11-29T00:00:00Z", "exit_code": 1}
        hook = _formal("model", ["api/**"], initial if sync == "INITIAL" else sync,
                       mutation_proof={"command": "exit 1", **receipt})
        res = bootstrap_verify_harness(str(repo), hooks=[hook], sensitivity_probes=[
            {"name": "probe", "command": "true", "negative_command": "false", **receipt}])
        self.assertTrue(res["written"], res)
        _commit_all(repo, "harness")
        manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["hooks"][0]["mutation_proof"]["verified_commit"], orphan)
        self.assertEqual(manifest["sensitivity_probes"][0]["verified_commit"], orphan)
        return repo, initial, orphan

    def test_orphaned_verified_commit_stays_valid_with_reachable_sync_commit(self):
        from factonio.harness import audit_harness, check_harness

        with isolated_hermes_home(stores=True) as home:
            repo, _, _ = self._repo(home, sync="INITIAL")
            chk = check_harness(str(repo))
            self.assertTrue(chk["valid"], chk["errors"])
            self.assertEqual(chk["formal_invariants"]["unresolved_sync_commits"], [])
            audit = audit_harness(str(repo))
            self.assertEqual((audit["drifted"], audit["severity"]), (False, "clean"), audit)

    def test_unreachable_sync_commit_fails_closed(self):
        from factonio.harness import audit_harness, check_harness

        with isolated_hermes_home(stores=True) as home:
            repo, _, orphan = self._repo(home, sync="d" * 40)
            chk = check_harness(str(repo))
            self.assertFalse(chk["valid"])
            self.assertEqual(chk["formal_invariants"]["unresolved_sync_commits"], [{"name": "model", "sync_commit": "d" * 40}])
            self.assertTrue(any("does not resolve to a commit" in e for e in chk["manifest_errors"]))
            audit = audit_harness(str(repo))
            self.assertEqual((audit["drifted"], audit["drift_classification"]["classification"]), (True, "harness_gap"))
            self.assertEqual(audit["unresolved_sync_commits"], [{"name": "model", "sync_commit": "d" * 40}])
            self.assertNotIn(orphan, json.dumps(audit["unresolved_sync_commits"]))

    def test_squash_merged_and_gc_pruned_sync_commit_is_provenance_with_covered_sha256(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness, check_formal_specs_at_commit, check_harness
        from tests.test_verify_harness import _formal, _git

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            _git(repo, "checkout", "-q", "-b", "feature")
            _write(repo, "api/server.py", "def items():\n    return [1]\n")
            proof = _commit_all(repo, "covered change, re-proven here")
            digest = _spec_digest(repo, ["api/server.py"])
            bootstrap_verify_harness(str(repo), hooks=[_formal("model", ["api/**"], proof, covered_sha256=digest)])
            _commit_all(repo, "harness: covered_sha256 + sync_commit")
            _git(repo, "checkout", "-q", "main")
            _git(repo, "merge", "-q", "--squash", "feature")
            _commit_all(repo, "squash merge")
            _git(repo, "branch", "-q", "-D", "feature")
            _git(repo, "reflog", "expire", "--expire=now", "--all")
            _git(repo, "gc", "-q", "--prune=now")
            self.assertNotEqual(subprocess.run(["git", "cat-file", "-e", f"{proof}^{{commit}}"], cwd=repo,
                                               capture_output=True, check=False).returncode, 0)
            chk = check_harness(str(repo))
            self.assertTrue(chk["valid"], chk["errors"])
            self.assertEqual(chk["warnings"], [], chk["warnings"])
            self.assertEqual(chk["formal_invariants"]["unresolved_sync_commits"], [])
            entry = _model_entry(chk)
            self.assertEqual((entry["status"], entry["sync_commit"], entry["base_commit"]), ("in_sync", proof, None))
            at = check_formal_specs_at_commit(repo, "HEAD")
            self.assertEqual((at["ok"], at["unresolved_sync_commits"], at["findings"]), (True, [], []))
            audit = audit_harness(str(repo))
            self.assertEqual((audit["drifted"], audit["severity"], audit["unresolved_sync_commits"]),
                             (False, "clean", []), audit)
            # Without covered_sha256 the same orphaned sync_commit still fails closed (backward compatible).
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            del manifest["hooks"][0]["covered_sha256"]
            path.write_text(json.dumps(manifest), encoding="utf-8")
            chk = check_harness(str(repo))
            self.assertEqual(chk["formal_invariants"]["unresolved_sync_commits"], [{"name": "model", "sync_commit": proof}])
            self.assertIsNone(_model_entry(chk)["covered_sha256"])
            self.assertEqual(_model_entry(chk)["live_covered_sha256"], digest)


# Mechanical Verification keeps the failing hook's actual error: concrete excerpts (`test_mv_excerpt_`), the private
# per-run capture of failed hooks behind an opaque receipt reference (`test_mv_capture_`, end to end through real
# failing commands) and its bounded owner-only storage (`test_mv_log_`).

WS = "t-mv-evidence"
MYPY_LINE = "src/pkg.py:41: error: Incompatible return value type"
MYPY_FOOTER = "Found 1 error in 1 file (checked 300 source files)"


def _noisy(tag: str, code: int, diag: str = "") -> str:
    """A hook command printing more than 4,000 distinct characters on each stream (``diag`` first on stdout, then a
    long tail and a count footer), exiting ``code``."""
    return (f"printf 'BEGIN-{tag}-OUT\\n{diag}'; head -c 4500 /dev/zero | tr '\\0' o; "
            f"printf '\\n{MYPY_FOOTER}\\nEND-{tag}-OUT\\n'; printf 'BEGIN-{tag}-ERR\\n' >&2; "
            f"head -c 4500 /dev/zero | tr '\\0' e >&2; printf '\\nEND-{tag}-ERR\\n' >&2; exit {code}")


def _hook(name: str, command: str, *, optional: bool = False, **extra: Any) -> dict[str, Any]:
    return {"name": name, "kind": "custom", "command": command, "optional": optional, **extra}


def _feature(home: Path, hooks: list[dict[str, Any]]) -> tuple[Path, str]:
    """``(repo, head)``: an approved harness whose ``hooks`` are committed on ``main`` plus a ``feat`` branch; the
    repository is registered as ``acme/svc``."""
    repo = _harnessed_repo(home)
    manifest = repo / ".factonio" / "harness.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["hooks"] = [{**data["hooks"][0], **h} for h in hooks]
    manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _commit_all(repo, "hooks")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, "svc/core.py", "X = 1\n")
    head = _commit_all(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    _register_repo(repo)
    return repo, head


def _verify(head: str) -> dict[str, Any]:
    from factonio.orchestrator.mechanical_verify import run_mechanical_verify  # the module stub patches the package

    with mock.patch("os.cpu_count", return_value=4):
        return run_mechanical_verify("acme/svc", WS, branch="feat", head_sha=head)


def _store_dir(home: Path) -> Path:
    return home / "plugin-data" / "factonio" / "mv-failures"


def _log(home: Path, ref: str) -> dict[str, Any]:
    return json.loads((_store_dir(home) / f"{ref}.json").read_text(encoding="utf-8"))


def _failed(name: str, stdout: str = "o", stderr: str = "e", code: Optional[int] = 1) -> dict[str, Any]:
    attempt = {"exit_code": code, "timed_out": code is None, "stdout": stdout, "stderr": stderr}
    return {"name": name, "optional": False, "command": f"run {name}", "attempts": [attempt], "diagnostic": attempt}


class TestMvExcerpt(unittest.TestCase):
    """The public excerpt is the concrete diagnostic, never a count or footer, still one sanitized line."""

    def _line(self, **streams: str) -> str:
        from factonio.harness.mechanical_checks import first_output_line

        return first_output_line(streams)

    def test_mv_excerpt_concrete_tool_output_beats_summaries(self):
        cases = (
            ("mypy", {"stdout": f"{MYPY_LINE}\n{MYPY_FOOTER}\n"}, MYPY_LINE),
            ("ruff full", {"stdout": "F401 [*] `os` imported but unused\n --> x.py:1:8\n  |\nhelp: Remove it\n\n"
                                     "Found 1 error.\n[*] 1 fixable with the `--fix` option.\n"},
             "F401 [*] `os` imported but unused"),
            ("ruff concise", {"stdout": "x.py:1:8: F401 [*] `os` imported but unused\nFound 1 error.\n"},
             "x.py:1:8: F401 [*] `os` imported but unused"),
            ("pytest", {"stdout": "FAILED tests/t.py::test_b - assert 1 == 2\n=== 1 failed, 3 passed in 0.1s ===\n"},
             "FAILED tests/t.py::test_b - assert 1 == 2"),
            ("pytest collection", {"stdout": "ERROR tests/test_x.py - ModuleNotFoundError\n=== 1 error in 0.1s ===\n"},
             "ERROR tests/test_x.py - ModuleNotFoundError"),
            ("tsc pretty", {"stdout": "src/a.ts:3:1 - error TS2304: Cannot find name 'x'.\n\nFound 1 error in src/a.ts:3\n"},
             "src/a.ts:3:1 - error TS2304: Cannot find name 'x'."),
            ("clang", {"stderr": "a.c:3:1: error: unknown type name 'foo'\n    3 | foo x;\n1 error generated.\n"},
             "a.c:3:1: error: unknown type name 'foo'"),
            ("generic error:", {"stderr": "error: boom happened\n1 error generated.\n"}, "error: boom happened"),
            ("specific stdout beats a stderr footer", {"stderr": "Found 1 error.", "stdout": f"{MYPY_LINE}\nok"},
             MYPY_LINE),
            ("bottom-up among diagnostics", {"stdout": "a.py:1: error: first\nb.py:2: error: last\nFound 2 errors"},
             "b.py:2: error: last"),
        )
        for name, streams, want in cases:
            with self.subTest(name):
                self.assertEqual(self._line(**streams), want)

    def test_mv_excerpt_plain_progress_and_silence_keep_the_fallback(self):
        self.assertEqual(self._line(stderr="step 1\nstep 2\n", stdout="out"), "step 2")
        self.assertEqual(self._line(stderr=" \n", stdout="working\n  done  \n"), "done")
        self.assertEqual(self._line(stderr="", stdout=" \n"), "")

    def test_mv_excerpt_is_path_scrubbed_redacted_and_clipped(self):
        from factonio.harness.mechanical_checks import failing_hook_diagnostics

        diag = failing_hook_diagnostics({"exit_code": 1, "stdout": f"/tmp/wt-q/{MYPY_LINE}\n{MYPY_FOOTER}"},
                                        worktree_paths=("/tmp/wt-q",))
        self.assertEqual(diag["output_excerpt"], f"[worktree]/{MYPY_LINE}")
        late = "src/a.py:1: error: " + "x" * 250 + " see holdout/s1.md"
        self.assertEqual(failing_hook_diagnostics({"stdout": late})["output_excerpt"], "[redacted]")
        long = failing_hook_diagnostics({"stdout": "src/a.py:1: error: " + "y" * 400})["output_excerpt"]
        self.assertEqual((len(long), "\n" in long), (200, False))

    def test_mv_excerpt_selects_from_the_complete_output_not_its_tail(self):
        from factonio.harness.failure_log import with_full_streams
        from factonio.harness.mechanical_checks import hook_evidence

        full = f"{MYPY_LINE}\n" + "o" * 5000 + f"\n{MYPY_FOOTER}\n"
        result = {"name": "mypy", "kind": "static_check", "optional": False, "ok": False, "exit_code": 1,
                  "stdout": "..." + full[-4000:], "stderr": ""}
        chk = {"hook_results": {"results": [result]}}
        self.assertEqual(hook_evidence(chk)[1][0]["output_excerpt"], MYPY_FOOTER)
        failed = [{**_failed("mypy", stdout=full, stderr=""), "optional": False}]
        self.assertEqual(hook_evidence(with_full_streams(chk, failed))[1][0]["output_excerpt"], MYPY_LINE)
        self.assertEqual(chk["hook_results"]["results"][0]["stdout"], "..." + full[-4000:], "input left unchanged")


class TestMvCapture(unittest.TestCase):
    """Real failing commands through Mechanical Verification: one owner log per run, an opaque public reference."""

    def test_mv_capture_parallel_failures_keep_complete_streams_behind_an_opaque_ref(self):
        hooks = [_hook("r1", _noisy("r1", 1, f"{MYPY_LINE}\\n")), _hook("r2", _noisy("r2", 3)),
                 _hook("opt", _noisy("opt", 2), optional=True), _hook("ok", "printf PASSMARK; printf PASSMARK >&2"),
                 _hook("slow", "printf 'SLOW-OUT\\n'; sleep 5", timeout=1)]
        with isolated_hermes_home() as home:
            _, head = _feature(home, hooks)
            res = _verify(head)
            receipt, stored = res["receipt"], _trail_rows("mechanical_verify", WS)[0]["evidence"]
            ref = receipt["failure_log_ref"]
            self.assertRegex(ref, r"^[0-9a-f]{32}$")
            self.assertEqual((res["status"], stored["failure_log_ref"]), ("fail", ref))
            self.assertIn(f"Required hook 'r1' exited 1: {MYPY_LINE}", " ".join(res["public_errors"]))
            self.assertEqual(receipt["optional_hook_results"][0]["name"], "opt")
            self.assertNotIn("output_excerpt", receipt["optional_hook_results"][0])
            log = _log(home, ref)
            self.assertEqual((log["head_sha"], log["failure_log_ref"]), (head, ref))
            self.assertEqual([h["name"] for h in log["hooks"]], ["r1", "r2", "opt", "slow"])
            for entry, (tag, code) in zip(log["hooks"][:3], (("r1", 1), ("r2", 3), ("opt", 2)), strict=True):
                self._assert_complete(entry, tag, code, next(h for h in hooks if h["name"] == tag))
            slow = log["hooks"][3]
            self.assertEqual((slow["exit_code"], slow["timed_out"], slow["stdout"]), (None, True, "SLOW-OUT\n"))
            self._assert_public_is_private(home, res, stored)

    def _assert_complete(self, entry: dict[str, Any], tag: str, code: int, hook: dict[str, Any]) -> None:
        self.assertEqual((entry["command"], entry["exit_code"], entry["timed_out"], entry["optional"]),
                         (hook["command"], code, False, tag == "opt"))
        for stream, mark in (("stdout", "OUT"), ("stderr", "ERR")):
            self.assertTrue(entry[stream].startswith(f"BEGIN-{tag}-{mark}\n"), entry[stream][:40])
            self.assertTrue(entry[stream].endswith(f"END-{tag}-{mark}\n"), entry[stream][-40:])
            self.assertGreater(len(entry[stream]), 4500)

    def _assert_public_is_private(self, home: Path, res: dict[str, Any], stored: dict[str, Any]) -> None:
        for blob in (json.dumps(res), json.dumps(stored)):
            for leak in ("BEGIN-", "END-r", "PASSMARK", "o" * 50, "e" * 50, "mv-failures", "head -c", str(home)):
                self.assertNotIn(leak, blob)

    def test_mv_capture_optional_only_failure_passes_and_reuse_creates_no_log(self):
        with isolated_hermes_home() as home:
            _, head = _feature(home, [_hook("ok", "true"), _hook("opt", _noisy("opt", 2), optional=True)])
            first = _verify(head)
            ref = first["receipt"]["failure_log_ref"]
            self.assertEqual(first["status"], "pass", first["reasons"])
            self.assertEqual([h["name"] for h in _log(home, ref)["hooks"]], ["opt"])
            again = _verify(head)
            self.assertEqual((again["reused"], again["receipt"]["failure_log_ref"]), (True, ref))
            self.assertEqual(sorted(p.name for p in _store_dir(home).iterdir() if p.suffix == ".json"), [f"{ref}.json"])

    def test_mv_capture_passing_run_omits_the_field(self):
        with isolated_hermes_home() as home:
            _, head = _feature(home, [_hook("ok", "printf fine")])
            res = _verify(head)
            self.assertEqual(res["status"], "pass", res["reasons"])
            self.assertNotIn("failure_log_ref", res["receipt"])
            self.assertFalse(_store_dir(home).exists())

    def test_mv_capture_unusable_storage_keeps_the_failure_and_discloses_nothing(self):
        with isolated_hermes_home() as home:
            _, head = _feature(home, [_hook("r1", _noisy("r1", 1, f"{MYPY_LINE}\\n"))])
            _store_dir(home).parent.mkdir(parents=True, exist_ok=True)
            _store_dir(home).write_text("not a directory", encoding="utf-8")
            res = _verify(head)
            self.assertEqual((res["status"], res["receipt"]["failure_log_ref"]), ("fail", "unavailable"))
            self.assertIn(f"Required hook 'r1' exited 1: {MYPY_LINE}", " ".join(res["public_errors"]))
            self.assertNotIn("mv-failures", json.dumps(res))
            self.assertEqual(_store_dir(home).read_text(encoding="utf-8"), "not a directory")

    def test_mv_capture_every_runner_hands_over_the_complete_streams(self):
        from factonio.adapters.runners.devcontainer import DevcontainerEnvSession, _Container
        from factonio.adapters.runners.mise import MiseEnvSession
        from factonio.foundation.git_cli import capture_full_streams
        from factonio.harness.runtime import run_command_default

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            fake = root / "fake-cli"  # drops the runner's own arguments and runs the `sh -c` command on the host
            fake.write_text('#!/bin/sh\nwhile [ $# -gt 0 ] && [ "$1" != sh ]; do shift; done\nexec "$@"\n')
            fake.chmod(0o700)
            container = _Container(str(fake), "docker", root, root / "devcontainer.json", "s1")
            command = "head -c 6000 /dev/zero | tr '\\0' a; printf Z; exit 4"
            runners = {"host": lambda: run_command_default(command, root, 30),
                       "mise": lambda: MiseEnvSession(str(fake), (), {}).run(command, cwd=root, timeout=30).to_dict(),
                       "devcontainer": lambda: DevcontainerEnvSession(container, "/w").run(
                           command, cwd=root, timeout=30).to_dict()}
            for name, run in runners.items():
                with self.subTest(name), capture_full_streams() as streams:
                    res = run()
                    self.assertEqual((res["exit_code"], res["stdout"]), (4, "..." + ("a" * 6000 + "Z")[-4000:]))
                    self.assertEqual(streams, [("a" * 6000 + "Z", "")])


class TestMvLog(unittest.TestCase):
    """The owner-only store: never overwritten, newest `MAX_FAILURE_LOGS` kept, unsafe locations refused."""

    def _publish(self, head: str = "c" * 40, **kw: Any) -> str:
        from factonio.harness.failure_log import publish_failure_log

        return publish_failure_log(head, [_failed("lint", **kw)])

    def test_mv_log_repeated_runs_at_one_head_never_overwrite(self):
        with isolated_hermes_home() as home:
            first, second = self._publish(stdout="one"), self._publish(stdout="two")
            self.assertNotEqual(first, second)
            self.assertEqual((_log(home, first)["hooks"][0]["stdout"], _log(home, second)["hooks"][0]["stdout"]),
                             ("one", "two"))

    def test_mv_log_keeps_the_newest_runs_and_only_touches_its_own_files(self):
        from factonio.harness.failure_log import MAX_FAILURE_LOGS

        with isolated_hermes_home() as home:
            refs = []
            for i in range(MAX_FAILURE_LOGS + 3):
                refs.append(self._publish(stdout=f"run-{i}"))
                os.utime(_store_dir(home) / f"{refs[-1]}.json", (1_000_000 + i, 1_000_000 + i))
                if i == 0:
                    (_store_dir(home) / "notes.txt").write_text("mine", encoding="utf-8")
            kept = sorted(p.name for p in _store_dir(home).iterdir() if p.name.endswith(".json"))
            self.assertEqual(kept, sorted(f"{r}.json" for r in refs[3:]))
            self.assertEqual(_log(home, refs[3])["hooks"][0]["stdout"], "run-3", "history is never rewritten")
            self.assertTrue((_store_dir(home) / "notes.txt").exists())

    def test_mv_log_is_private_to_the_owner(self):
        old = os.umask(0)  # the modes are explicit, never left to the umask
        try:
            with isolated_hermes_home(fresh=True) as home:
                ref = self._publish()
                self._assert_owner_only(home, ref)
        finally:
            os.umask(old)

    def _assert_owner_only(self, home: Path, ref: str) -> None:
        modes = [stat.S_IMODE(os.lstat(p).st_mode) for p in (_store_dir(home), _store_dir(home) / f"{ref}.json",
                                                             _store_dir(home) / ".lock")]
        self.assertEqual(modes, [0o700, 0o600, 0o600])
        self.assertEqual([p.name for p in _store_dir(home).iterdir() if p.name.endswith(".tmp")], [])

    def test_mv_log_unsafe_storage_is_unavailable_without_fallback(self):
        from factonio.harness.failure_log import failure_log_fields

        for name, unsafe in (("symlinked", self._symlinked), ("group-writable", self._group_writable),
                             ("foreign lock", self._lock_symlink)):
            with self.subTest(name), isolated_hermes_home(fresh=True) as home, tempfile.TemporaryDirectory() as elsewhere:
                unsafe(home, Path(elsewhere))
                self.assertEqual(failure_log_fields("c" * 40, [_failed("lint")]), {"failure_log_ref": "unavailable"})
                self.assertEqual(os.listdir(elsewhere), [] if name != "foreign lock" else ["x"])

    def _symlinked(self, home: Path, elsewhere: Path) -> None:
        _store_dir(home).parent.mkdir(parents=True)
        _store_dir(home).symlink_to(elsewhere, target_is_directory=True)

    def _group_writable(self, home: Path, elsewhere: Path) -> None:
        _store_dir(home).mkdir(parents=True)
        _store_dir(home).chmod(0o770)

    def _lock_symlink(self, home: Path, elsewhere: Path) -> None:
        _store_dir(home).mkdir(parents=True, mode=0o700)
        (elsewhere / "x").write_text("x", encoding="utf-8")
        (_store_dir(home) / ".lock").symlink_to(elsewhere / "x")

    def test_mv_log_fields_omit_unavailable_and_crash_leftovers(self):
        from factonio.harness.failure_log import failure_log_fields

        with isolated_hermes_home() as home:
            self.assertEqual(failure_log_fields("c" * 40, []), {})
            self.assertEqual(failure_log_fields("c" * 40, None), {"failure_log_ref": "unavailable"})
            self.assertFalse(_store_dir(home).exists())
            _store_dir(home).mkdir(parents=True, mode=0o700)
            (_store_dir(home) / f".{'d' * 32}.json.tmp").write_text("{", encoding="utf-8")
            ref = failure_log_fields("c" * 40, [_failed("lint")])["failure_log_ref"]
            self.assertEqual(sorted(os.listdir(_store_dir(home))), sorted([".lock", f"{ref}.json"]))

    def test_mv_log_malformed_refs_are_ignored_on_projection(self):
        from factonio.verification.formal import is_failure_log_ref
        from tests._mechanical_verify import _receipt

        good = "0123456789abcdef" * 2
        for value in (good, "unavailable"):
            self.assertTrue(is_failure_log_ref(value))
            self.assertEqual(_receipt(failure_log_ref=value)["failure_log_ref"], value)
        for bad in (None, "", "UNAVAILABLE", good.upper(), good + "0", good + "\n", "../" + good, f"/x/{good}.json",
                    1, ["unavailable"]):
            with self.subTest(bad=bad):
                self.assertFalse(is_failure_log_ref(bad))
                self.assertNotIn("failure_log_ref", _receipt(failure_log_ref=bad))

    def test_mv_log_reference_round_trips_and_legacy_receipts_stay_usable(self):
        from factonio.orchestrator.mechanical_verify import mv_receipt
        from factonio.verification.formal import validate_mechanical_verify_receipt
        from tests._mechanical_verify import FORMAL, HOOK_RESULTS, HOOKS, MECHANICAL_CHECKS, SHA

        t = {"target_mode": "pr", "full_repo": "acme/svc", "slug": "acme-svc", "workstream": WS, "head_sha": SHA,
             "pr": 7, "branch": None, "base_branch": "main", "local": False, "unit": None}
        fields = {"harness_present": True, "mechanical_checks": MECHANICAL_CHECKS, "formal_spec": FORMAL,
                  "required_hooks": HOOKS, "hook_results": HOOK_RESULTS,
                  "gate_loosening": {"checked": True, "loosened": False, "findings": []}}
        ci = {"status": "skipped", "ok": True, "reasons": []}
        legacy = mv_receipt(t, ci, fields)
        with_ref = mv_receipt(t, ci, {**fields, "failure_log_ref": "f" * 32})
        self.assertNotIn("failure_log_ref", legacy)
        self.assertEqual(mv_receipt(t, ci, json.loads(json.dumps(with_ref)))["failure_log_ref"], "f" * 32)
        self.assertEqual({k: v for k, v in with_ref.items() if k != "failure_log_ref"}, legacy)
        for receipt in (legacy, with_ref):
            self.assertEqual(validate_mechanical_verify_receipt(receipt, target_mode="pr", head_sha=SHA, pr_number=7,
                                                                base_branch="main"), (True, []))


if __name__ == "__main__":
    unittest.main()
