"""The opt-in hook report gate (`harness/reports.py`): host-only post-hook gating in `run_harness_hooks` (every
``error_code``, symlink confinement, stale / idempotent cleanup), the pure `evaluate_report` thresholds, the
`verify.md` ``report`` span and `report_loosening` wired into `harness check` / `harness audit --base`. Schema-v3
validation lives in `tests/test_harness_v3_and_migrate.py`, approval in `tests/test_harness_approval.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _make_repo, _write, harness_cli, start_approval_stub

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import markdown as hm

setUpModule = start_approval_stub


def _rewrite_manifest(checkout: Path, /, **changes: Any) -> dict[str, Any]:
    path = checkout / ".factonio" / "harness.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(changes)
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def _sarif(*levels: str, message: str = "boom") -> str:
    results = [{"level": level, "ruleId": "R", "message": {"text": f"{message} {i}"}} for i, level in enumerate(levels)]
    return json.dumps({"version": "2.1.0", "runs": [{"results": results}]})


def _v3_repo(home: Path) -> Path:
    """`_make_repo` with a schema-v3 `.factonio/harness.json` (no hooks): explicit ``report`` hooks may run on it."""
    repo = _make_repo(home)
    _write(repo, ".factonio/harness.json", json.dumps({"schema_version": 3, "hooks": []}))
    return repo


def _v4_root(root: Path, *, git: bool = True) -> Path:
    """A minimal schema-v4 `.factonio/harness.json` (no hooks) in a committed `_make_repo` or, without ``git``, in a
    plain directory: explicit ``journey_perf`` hooks may run on it."""
    phases = {key: [] for key in ("launch", "doctor", "drive", "evidence", "cleanup")}
    repo = _make_repo(root) if git else root / "plain"
    _write(repo, ".factonio/harness.json", json.dumps({"schema_version": 4, "phases": phases, "feature_map": [],
                                                       "hooks": []}))
    if git:
        _commit_all(repo, "v4 harness")
    return repo


def _quarantine(test: str, expires_at: str) -> dict[str, str]:
    return {"test": test, "owner": "team-core", "expires_at": expires_at, "reason": "flaky on CI"}


def _write_hook(rel: str, text: str, *, exit_code: int = 0, sleep: float = 0) -> list[str]:
    """An argv hook that writes ``text`` to ``rel`` (parents created), optionally sleeps, then exits ``exit_code``."""
    code = (f"import os, sys, time; p = {rel!r}; os.makedirs(os.path.dirname(p) or '.', exist_ok=True); "
            f"open(p, 'w').write({text!r}); time.sleep({sleep}); sys.exit({exit_code})")
    return [sys.executable, "-c", code]


class TestReportHookGate(unittest.TestCase):
    """Host-only post-hook report gating in `run_harness_hooks` (`harness/reports.py`)."""

    REPORT = {"parser": "sarif", "path": "out/lint.sarif"}

    def _hook(self, command: Any, **report: Any) -> dict[str, Any]:
        return {"name": "lint", "kind": "static_check", "command": command, "report": {**self.REPORT, **report}}

    def _run(self, repo: Path, *hooks: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
        from factonio.harness import run_harness_hooks

        return run_harness_hooks(repo, hooks=list(hooks), timeout=timeout)

    def test_passing_report_passes_and_is_removed_so_reruns_are_idempotent(self):
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            hook = self._hook(_write_hook("out/lint.sarif", _sarif("warning", "note")))
            for _ in range(2):
                res = self._run(repo, hook)
                self.assertTrue(res["ok"], res)
                report = res["results"][0]["report"]
                self.assertEqual(sorted(report), ["error_code", "errors", "finding_count", "findings", "metrics", "ok",
                                                  "parser", "path", "thresholds", "violations"])
                self.assertEqual((report["ok"], report["error_code"], report["violations"], report["errors"]),
                                 (True, None, [], []))
                self.assertEqual((report["metrics"]["warning_count"], report["finding_count"]), (1, 2))
                self.assertEqual(report["thresholds"]["max_error_count"], 0.0)
                self.assertFalse((repo / "out" / "lint.sarif").exists())

    def test_threshold_violation_fails_and_a_passing_report_never_overrides_a_failing_exit(self):
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            bad = self._run(repo, self._hook(_write_hook("out/lint.sarif", _sarif("error", "error"))))
            entry = bad["results"][0]
            self.assertEqual((bad["ok"], entry["ok"], entry["exit_code"], entry["report"]["ok"]), (False, False, 0, False))
            self.assertEqual(entry["report"]["violations"], ["error_count 2 exceeds max_error_count 0"])
            self.assertEqual(bad["failed_required"], ["lint"])
            self.assertEqual(bad["warnings"], ["Required hook 'lint' (static_check) failed: report thresholds not met: "
                                               "error_count 2 exceeds max_error_count 0"])
            loose = self._run(repo, self._hook(_write_hook("out/lint.sarif", _sarif("error")),
                                               thresholds={"max_error_count": None}))
            self.assertTrue(loose["ok"], loose)
            failing = self._run(repo, self._hook(_write_hook("out/lint.sarif", _sarif(), exit_code=3)))
            entry = failing["results"][0]
            self.assertEqual((failing["ok"], entry["ok"], entry["exit_code"], entry["report"]["ok"]),
                             (False, False, 3, True))
            self.assertEqual(failing["warnings"], ["Required hook 'lint' (static_check) failed: exit 3"])

    def test_stale_report_skips_the_command_and_keeps_the_file(self):
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            _write(repo, "out/lint.sarif", "stale bytes")
            marker = home / "ran"
            hook = self._hook([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"])
            res = self._run(repo, {**hook, "optional": True})
            entry = res["results"][0]
            self.assertTrue(res["ok"])
            self.assertEqual((entry["ok"], entry["exit_code"], entry["report"]["error_code"]), (False, None, "stale"))
            self.assertFalse(marker.exists())
            self.assertEqual((repo / "out" / "lint.sarif").read_text(encoding="utf-8"), "stale bytes")
            self.assertIn("report stale", res["warnings"][0])
            os.unlink(repo / "out" / "lint.sarif")
            os.symlink(home / "elsewhere.sarif", repo / "out" / "lint.sarif")  # a dangling link is an entry too
            self.assertEqual(self._run(repo, hook)["results"][0]["report"]["error_code"], "stale")
            self.assertTrue(os.path.islink(repo / "out" / "lint.sarif"))
            self.assertFalse(marker.exists())

    def test_missing_invalid_too_large_and_timed_out_reports_fail_closed(self):
        from factonio.foundation.registries import REPORT_PARSER_REGISTRY

        cap = REPORT_PARSER_REGISTRY.get("sarif").max_bytes
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            big = [sys.executable, "-c", f"import os; os.makedirs('out', exist_ok=True); "
                                         f"f = open('out/lint.sarif', 'wb'); f.truncate({cap + 1})"]
            cases = (("missing", [sys.executable, "-c", "pass"], 60),
                     ("invalid", _write_hook("out/lint.sarif", "{not json"), 60),
                     ("too_large", big, 60),
                     ("not_run", _write_hook("out/lint.sarif", _sarif(), sleep=30), 1))
            for code, command, timeout in cases:
                with self.subTest(code=code):
                    entry = self._run(repo, self._hook(command), timeout=timeout)["results"][0]
                    self.assertEqual((entry["ok"], entry["report"]["ok"], entry["report"]["error_code"]),
                                     (False, False, code))
                    self.assertEqual(len(entry["report"]["errors"]), 1)
                    self.assertEqual((entry["report"]["metrics"], entry["report"]["findings"]), ({}, []))
                    self.assertFalse(os.path.lexists(repo / "out" / "lint.sarif"))

    def test_symlinked_leaf_or_parent_and_non_regular_reports_are_unreadable(self):
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            outside = home / "outside"
            outside.mkdir()
            (outside / "lint.sarif").write_text(_sarif(), encoding="utf-8")
            parent = [sys.executable, "-c", f"import os; os.symlink({str(outside)!r}, 'out')"]
            directory = [sys.executable, "-c", "import os; os.makedirs('out/lint.sarif')"]
            fifo = [sys.executable, "-c", "import os; os.makedirs('out'); os.mkfifo('out/lint.sarif')"]
            for name, command in (("parent", parent), ("directory", directory), ("fifo", fifo)):
                with self.subTest(name=name):
                    entry = self._run(repo, self._hook(command))["results"][0]
                    self.assertEqual((entry["ok"], entry["report"]["error_code"]), (False, "unreadable"))
                    self.assertEqual((outside / "lint.sarif").read_text(encoding="utf-8"), _sarif())
                    self.assertTrue(os.path.lexists(repo / "out"))  # parent links, dirs and FIFOs are never removed
                    pre = self._run(repo, self._hook(_write_hook("out/lint.sarif", _sarif())))["results"][0]
                    self.assertIn(pre["report"]["error_code"], ("stale", "unreadable"))
                    self.assertIsNone(pre["exit_code"])
                    out = repo / "out"
                    if out.is_symlink():
                        out.unlink()
                    else:
                        shutil.rmtree(out)
            self.assertEqual(sorted(p.name for p in outside.iterdir()), ["lint.sarif"])

    def test_explicit_report_hooks_need_a_schema_v3_harness_json(self):
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home() as home:
            marker = home / "ran"
            hook = self._hook([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"])
            for name, path, text in (("v2", "harness.json", json.dumps({"schema_version": 2, "hooks": []})),
                                     ("verify_md", "verify.md", "# Verification Playbook\n"),
                                     ("json_string", "harness.json", json.dumps({"schema_version": 2}))):
                with self.subTest(name=name):
                    repo = _make_repo(home, name)
                    _write(repo, f".factonio/{path}", text)
                    hooks: Any = json.dumps([hook]) if name == "json_string" else [hook]
                    with self.assertRaisesRegex(ValueError, r"hooks\[0\]\.report requires a schema_version 3"):
                        run_harness_hooks(repo, hooks=hooks)
                    self.assertFalse(marker.exists())
                    plain = {k: v for k, v in hook.items() if k != "report"}
                    self.assertTrue(run_harness_hooks(repo, hooks=[plain])["ok"])
                    marker.unlink()

    def test_hook_created_leaf_symlink_is_unlinked_without_touching_its_target(self):
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            target = home / "outside.sarif"
            target.write_bytes(_sarif("error").encode())
            before = target.read_bytes()
            marker = home / "ran"
            link = [sys.executable, "-c", f"import os; os.makedirs('out', exist_ok=True); open({str(marker)!r}, 'a')"
                                          f".write('x'); os.symlink({str(target)!r}, 'out/lint.sarif')"]
            for run in (1, 2):
                with self.subTest(run=run):
                    res = self._run(repo, self._hook(link))
                    entry = res["results"][0]
                    self.assertFalse(res["ok"])
                    self.assertEqual((entry["exit_code"], entry["report"]["error_code"]), (0, "unreadable"))
                    self.assertEqual(target.read_bytes(), before)
                    self.assertFalse(os.path.lexists(repo / "out" / "lint.sarif"))
                    self.assertTrue((repo / "out").is_dir())
                    self.assertEqual(marker.read_text(encoding="utf-8"), "x" * run)  # the rerun ran: never stale

    def test_undefined_metric_fails_a_bound_and_null_unbounds_it(self):
        empty = json.dumps({"schemaVersion": "2", "files": {}})
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            hook = {"name": "mut", "kind": "mutation", "command": _write_hook("out/m.json", empty),
                    "report": {"parser": "mutation_v2", "path": "out/m.json"}}
            entry = self._run(repo, hook)["results"][0]
            self.assertEqual(entry["report"]["metrics"]["mutation_score"], None)
            self.assertEqual(entry["report"]["violations"],
                             ["mutation_score is undefined (null) but min_mutation_score is 80"])
            unbounded = {**hook, "report": {**hook["report"], "thresholds": {"min_mutation_score": None}}}
            self.assertTrue(self._run(repo, unbounded)["ok"])

    def test_findings_are_capped_scrubbed_and_hooks_without_report_are_unchanged(self):
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            plain = {"name": "plain", "kind": "custom", "command": "echo fine"}
            res = self._run(repo, plain, self._hook(_write_hook("out/lint.sarif", _sarif(
                *["warning"] * 25, message="see holdout/s1.md\nnext"))))
            plain_entry, entry = res["results"]
            self.assertNotIn("report", plain_entry)
            self.assertEqual(sorted(plain_entry), sorted(["name", "kind", "optional", "command", "exit_code", "ok",
                                                          "timed_out", "duration_s", "stdout", "stderr",
                                                          "stdout_sha256", "stderr_sha256", "timeout_s", "host"]))
            report = entry["report"]
            self.assertEqual((report["finding_count"], len(report["findings"])), (25, 20))
            for finding in report["findings"]:
                self.assertNotIn("holdout", json.dumps(finding).lower())
                self.assertNotIn("\n", finding["message"])

    def test_junit_report_gates_a_property_test_hook_and_a_dtd_fails_closed(self):
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            rel = "out/junit.xml"
            hook = {"name": "props", "kind": "property_test", "report": {"parser": "junit", "path": rel}}
            cases = (("<testcase name='a'/><testcase name='b'><skipped/></testcase>", True, None, []),
                     ("<testcase classname='m' name='a'><failure message='no'/></testcase>", False, None,
                      ["failures 1 exceeds max_failures 0"]),
                     ("", False, None, ["tests 0 is below min_tests 1"]))
            for body, ok, code, violations in cases:
                with self.subTest(body=body):
                    xml = f'<testsuites failures="0" tests="9"><testsuite>{body}</testsuite></testsuites>'
                    report = self._run(repo, {**hook, "command": _write_hook(rel, xml)})["results"][0]["report"]
                    self.assertEqual((report["ok"], report["error_code"], report["violations"]), (ok, code, violations))
            dtd = '<!DOCTYPE testsuite [<!ENTITY e SYSTEM "file:///etc/passwd">]><testsuite>&e;</testsuite>'
            res = self._run(repo, {**hook, "command": _write_hook(rel, dtd)})
            self.assertEqual((res["ok"], res["results"][0]["report"]["error_code"]), (False, "invalid"))
            self.assertFalse((repo / rel).exists())

    def test_junit_quarantine_hands_active_ids_to_the_hook_on_the_host_utc_day_and_exit_stays_authoritative(self):
        from datetime import datetime, timedelta, timezone
        from unittest import mock

        from factonio.harness import runtime

        now = datetime(2027, 1, 1, 23, 30, tzinfo=timezone.utc)

        class _Clock(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> Any:  # local time is already 2027-01-02: only a UTC read gets Jan 1
                return now.astimezone(tz) if tz is not None else now.astimezone(timezone(timedelta(hours=2)))

        rel, seen = "out/junit.xml", "out/quarantine.env"
        xml = "<testsuite><testcase name='a'/></testsuite>"
        code = (f"import os, sys; os.makedirs('out', exist_ok=True); open({seen!r}, 'w').write(os.environ.get("
                f"'FACTONIO_QUARANTINED_TESTS', '<unset>')); open({rel!r}, 'w').write({xml!r}); "
                "sys.exit(int(sys.argv[1]))")

        def hook(*entries: dict[str, str], exit_code: int = 0) -> dict[str, Any]:
            report: dict[str, Any] = {"parser": "junit", "path": rel}
            if entries:
                report["quarantined_tests"] = list(entries)
            return {"name": "props", "kind": "property_test", "command": [sys.executable, "-c", code, str(exit_code)],
                    "report": report}

        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {"FACTONIO_QUARANTINED_TESTS": '["leak"]',
                                                                          "SOURCE_DATE_EPOCH": "0"}):
            repo = _v3_repo(home)
            active = (_quarantine("pkg.B", "2027-04-01"), _quarantine('pkg.A, "b" [x]', "2027-01-01"))
            with mock.patch.object(runtime, "datetime", _Clock):
                res = self._run(repo, hook(*active))
                entry, report = res["results"][0], res["results"][0]["report"]
                self.assertEqual(json.loads((repo / seen).read_text()), ['pkg.A, "b" [x]', "pkg.B"])
                self.assertEqual((res["ok"], entry["ok"], report["ok"], report["violations"]), (True, True, True, []))
                self.assertEqual((report["as_of"], report["quarantined_tests"]),
                                 ("2027-01-01", ['pkg.A, "b" [x]', "pkg.B"]))
                failing = self._run(repo, hook(*active, exit_code=1))
                self.assertEqual((failing["ok"], failing["results"][0]["ok"], failing["results"][0]["report"]["ok"]),
                                 (False, False, True))
                stale = (_quarantine("pkg.C", "2026-12-31"), _quarantine("pkg.D", "2027-04-02"),
                         _quarantine("pkg.E", "9999-12-31"))
                res = self._run(repo, hook(active[0], *stale))
                report = res["results"][0]["report"]
                self.assertEqual(json.loads((repo / seen).read_text()), ["pkg.B"])
                self.assertEqual((res["ok"], report["ok"], report["quarantined_tests"]),
                                 (False, False, ["pkg.B", "pkg.C", "pkg.D", "pkg.E"]))
                self.assertEqual([v.split(":")[0] for v in report["violations"]],
                                 ["expired_quarantine", "quarantine_horizon_exceeded", "quarantine_horizon_exceeded"])
                bare = self._run(repo, hook())
                self.assertEqual((repo / seen).read_text(), "<unset>")
                self.assertTrue(bare["ok"])
                self.assertNotIn("as_of", bare["results"][0]["report"])
                self.assertNotIn("quarantined_tests", bare["results"][0]["report"])
            today = datetime.now(timezone.utc).date()
            res = self._run(repo, hook(_quarantine("pkg.F", (today + timedelta(days=1)).isoformat())))
            self.assertEqual((res["ok"], res["results"][0]["report"]["as_of"]), (True, today.isoformat()))
            self.assertEqual(json.loads((repo / seen).read_text()), ["pkg.F"])

    def test_devcontainer_forwards_the_quarantine_payload_as_json_data_not_as_a_path(self):
        from factonio.adapters.runners.devcontainer import container_env
        from factonio.harness.runtime import hook_env

        ids = ["pkg.test_path[foo/../bar]", 'pkg.A, "b" [x y]', "../up", "/abs/../x", "pkg.u[\u00e9]"]
        payload = hook_env({"kind": "property_test"}, None, ids)["FACTONIO_QUARANTINED_TESTS"]
        self.assertEqual(container_env({"FACTONIO_QUARANTINED_TESTS": payload}), {"FACTONIO_QUARANTINED_TESTS": payload})
        self.assertEqual(json.loads(container_env({"FACTONIO_QUARANTINED_TESTS": payload})["FACTONIO_QUARANTINED_TESTS"]),
                         ids)
        self.assertEqual(container_env({"FACTONIO_QUARANTINED_TESTS": "[]"}), {"FACTONIO_QUARANTINED_TESTS": "[]"})
        rejected = ['["a\\u0000b"]', '["a\\nb"]', '["a\\rb"]', '["a\\u007fb"]', '["a"]\n', '["a\x00"]', "[1]",
                    '"pkg.A"', '{"a": "b"}', "pkg.A", "", '["a"', "null", '[["a"]]', '["a", null]']
        for value in rejected:
            with self.subTest(value=value):
                self.assertEqual(container_env({"FACTONIO_QUARANTINED_TESTS": value, "CI": "1"}), {"CI": "1"})
        for key in ("FACTONIO_REPORT", "FACTONIO_QUARANTINED_TESTSX", "XFACTONIO_QUARANTINED_TESTS", "CI"):
            with self.subTest(key=key):
                self.assertEqual(container_env({key: '["pkg.test_path[foo/../bar]"]'}), {})
                self.assertEqual(container_env({key: "a/../b"}), {})

    def _journey_hook(self, *, durations: str = "[5.0] * 5", head: str = "os.environ['FACTONIO_HEAD_SHA']",
                      exit_code: int = 0) -> dict[str, Any]:
        """A ``journey_perf`` hook whose probe echoes its contracts from `FACTONIO_JOURNEY_CONTRACTS`, records both
        journey variables in ``out/env.json`` and writes ``durations`` as successful samples bound to ``head``."""
        from tests.test_journey_contracts import hook as journey_hook, journey, report

        code = ("import json, os, sys; os.makedirs('out', exist_ok=True); env = {k: os.environ.get(k) for k in "
                "('FACTONIO_JOURNEY_CONTRACTS', 'FACTONIO_HEAD_SHA')}; json.dump(env, open('out/env.json', 'w')); "
                "c = json.loads(env['FACTONIO_JOURNEY_CONTRACTS']); "
                "j = [{'id': x['id'], 'scope': x['scope'], 'phase': x['phase'], 'cache': x['cache'], "
                "'concurrency': x['concurrency'], 'warmup': x['samples']['warmup'], "
                "'workload_scale': x['workload']['scale'], 'samples': [{'outcome': 'success', 'duration_ms': d, "
                f"'signal': x['end_boundary']['signal']}} for d in {durations}]}} for x in c]; "
                f"json.dump({{'schema_version': 1, 'head_sha': {head}, 'journeys': j}}, "
                f"open('out/journeys.json', 'w')); sys.exit({exit_code})")
        return journey_hook(command=[sys.executable, "-c", code],
                            report=report(journey(), journey(id="app.warm"), path="out/journeys.json"))

    def test_journey_hook_gets_its_contracts_and_head_and_is_judged_on_them(self):
        from unittest import mock

        from factonio.foundation.registries import validate_report_config

        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {"FACTONIO_HEAD_SHA": "f" * 40,
                                                                          "FACTONIO_JOURNEY_CONTRACTS": "[]"}):
            repo = _v4_root(home)
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                                  check=True).stdout.strip()
            hook = self._journey_hook()
            res = self._run(repo, hook)
            entry, report = res["results"][0], res["results"][0]["report"]
            self.assertEqual((res["ok"], entry["ok"], report["ok"], report["violations"], report["error_code"]),
                             (True, True, True, [], None))
            env = json.loads((repo / "out" / "env.json").read_text())
            canonical = validate_report_config(hook["report"], hook_kind="custom").to_dict()["journeys"]
            self.assertEqual((env["FACTONIO_HEAD_SHA"], json.loads(env["FACTONIO_JOURNEY_CONTRACTS"])), (head, canonical))
            self.assertEqual(env["FACTONIO_JOURNEY_CONTRACTS"],
                             json.dumps(canonical, sort_keys=True, separators=(",", ":")))
            journeys = report["journeys"]
            self.assertEqual((journeys["head_sha"], journeys["claim"], journeys["target_misses"], "ok" in journeys),
                             (head, "ci_reproducibility", [], False))
            self.assertEqual([(j["id"], j["hook"], j["verdict"], j["value_ms"]) for j in journeys["journeys"]],
                             [("app.cold-open", "journeys", "met", 5.0), ("app.warm", "journeys", "met", 5.0)])
            self.assertFalse((repo / "out" / "journeys.json").exists())
            missed = self._run(repo, self._journey_hook(durations="[2000.0] * 5"))
            report = missed["results"][0]["report"]
            self.assertEqual((missed["ok"], report["ok"], report["journeys"]["target_misses"]),
                             (False, False, ["app.cold-open", "app.warm"]))
            self.assertEqual([v.split(":")[0] for v in report["violations"]], ["target_missed"] * 2)
            stale = self._run(repo, self._journey_hook(head="'d' * 40"))["results"][0]["report"]
            self.assertEqual([[v["code"] for v in j["violations"]] for j in stale["journeys"]["journeys"]],
                             [["stale_evidence"]] * 2)
            failing = self._run(repo, self._journey_hook(exit_code=2))
            self.assertEqual((failing["ok"], failing["results"][0]["report"]["ok"]), (False, True))

    def test_unevaluable_journey_evidence_fails_every_journey_as_invalid(self):
        with isolated_hermes_home() as home:
            repo = _v4_root(home)
            for why, hook in (("malformed", self._journey_hook(head="'not-a-sha'")),
                              ("missing", {**self._journey_hook(), "command": [sys.executable, "-c", "pass"]})):
                with self.subTest(why):
                    report = self._run(repo, hook)["results"][0]["report"]
                    self.assertEqual((report["ok"], report["error_code"]),
                                     (False, "invalid" if why == "malformed" else "missing"))
                    journeys = report["journeys"]["journeys"]
                    self.assertEqual([[v["code"] for v in j["violations"]] for j in journeys], [["invalid_evidence"]] * 2)
                    self.assertEqual(journeys[0]["violations"][0]["message"], f"invalid_evidence: {report['errors'][0]}")
            _write(repo, "out/journeys.json", "{}")
            (repo / "out" / "env.json").unlink()
            report = self._run(repo, self._journey_hook())["results"][0]["report"]
            self.assertEqual((report["error_code"], (repo / "out" / "env.json").exists()), ("stale", False))
            self.assertEqual([j["verdict"] for j in report["journeys"]["journeys"]], ["failed"] * 2)
            self.assertTrue((repo / "out" / "journeys.json").exists(), "a pre-existing report is left in place")

    def test_a_journey_hook_outside_a_git_checkout_is_stale_without_a_head(self):
        with isolated_hermes_home() as home:
            root = _v4_root(home, git=False)
            hook = self._journey_hook(head="'a' * 40")
            report = self._run(root, hook)["results"][0]["report"]
            env = json.loads((root / "out" / "env.json").read_text())
            self.assertIsNone(env["FACTONIO_HEAD_SHA"])
            self.assertEqual((report["ok"], report["journeys"]["head_sha"]), (False, None))
            self.assertEqual([[v["code"] for v in j["violations"]] for j in report["journeys"]["journeys"]],
                             [["stale_evidence"]] * 2)

    def test_journey_variables_reach_every_runner_as_data(self):
        from factonio.adapters.runners.devcontainer import container_env
        from factonio.foundation.registries import validate_report_config
        from factonio.harness.runtime import hook_env, journey_env
        from tests.test_journey_contracts import journey, report

        config = validate_report_config(report(journey(trigger="opens /../ sidebar \u00e9")), hook_kind="custom")
        env = journey_env(config, "a" * 40)
        self.assertEqual(sorted(env), ["FACTONIO_HEAD_SHA", "FACTONIO_JOURNEY_CONTRACTS"])
        self.assertEqual(json.loads(env["FACTONIO_JOURNEY_CONTRACTS"]), [config.journeys[0].to_dict()])
        self.assertTrue(env["FACTONIO_JOURNEY_CONTRACTS"].isascii())
        self.assertEqual(journey_env(config, None).keys(), {"FACTONIO_JOURNEY_CONTRACTS"})
        full = hook_env({"kind": "custom"}, None, journeys=env)
        self.assertEqual({k: full[k] for k in env}, env)
        self.assertEqual({k: container_env(full)[k] for k in env}, env)
        for value in ("[1]", '{"a": 1}', "[", "", '[{"a": 1}, null]', '[{"a": "x\\u0000"}]\n'):
            with self.subTest(value=value):
                self.assertEqual(container_env({"FACTONIO_JOURNEY_CONTRACTS": value, "CI": "1"}), {"CI": "1"})

    def test_otel_traces_report_gates_an_o11y_check_hook_with_required_attributes(self):
        from tests.test_report_parser_contracts import CHILD_SPAN, ROOT_SPAN, otel, otel_span

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            _write(repo, ".factonio/harness.json", json.dumps({"schema_version": 4, "hooks": []}))
            rel = "build/o11y/spans.jsonl"
            report = {"parser": "otel_traces", "path": rel, "required_attributes": ["service.name", "http.route"]}
            hook = {"name": "traces", "kind": "o11y_check", "report": report}
            lost = otel_span("0" * 15 + "3", parentSpanId="f" * 16, status={"code": 2})
            cases = ((otel(ROOT_SPAN, CHILD_SPAN, resource=("service.name", "http.route")), True, []),
                     (otel(ROOT_SPAN, CHILD_SPAN), False, ["required attribute `http.route` is missing on 1 of 2 spans"]),
                     (otel(ROOT_SPAN, lost, resource=("service.name", "http.route")), False,
                      ["error_spans 1 exceeds max_error_spans 0", "orphan_spans 1 exceeds max_orphan_spans 0"]),
                     ({"resourceSpans": []}, False, ["spans 0 is below min_spans 1"]))
            for doc, ok, violations in cases:
                with self.subTest(violations=violations):
                    res = self._run(repo, {**hook, "command": _write_hook(rel, json.dumps(doc) + "\n")})
                    got = res["results"][0]["report"]
                    self.assertEqual((res["ok"], got["ok"], got["error_code"], got["violations"]), (ok, ok, None,
                                                                                                violations))
            res = self._run(repo, {**hook, "command": _write_hook(rel, json.dumps(otel(ROOT_SPAN))[:-2])})
            self.assertEqual((res["ok"], res["results"][0]["report"]["error_code"]), (False, "invalid"))
            self.assertFalse((repo / rel).exists())

    def test_coverage_reports_gate_min_line_coverage_and_a_truncated_lcov_fails_closed(self):
        lcov = "TN:\nSF:src/a.py\nDA:1,1\nDA:2,1\nDA:3,1\nDA:4,0\nLF:4\nLH:4\nend_of_record\n"
        cov = json.dumps({"meta": {"format": 3}, "files": {"src/a.py": {"executed_lines": [1, 2, 3],
                                                                          "missing_lines": [4]}},
                          "totals": {"percent_covered": 100}})
        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            for parser, rel, text in (("lcov", "out/c.info", lcov), ("coverage_py", "out/c.json", cov)):
                cases = (({}, True, None, []), ({"min_line_coverage": 75}, True, None, []),
                         ({"min_line_coverage": 80}, False, None, ["line_coverage 75 is below min_line_coverage 80"]))
                for thresholds, ok, code, violations in cases:
                    with self.subTest(parser=parser, thresholds=thresholds):
                        hook = {"name": "cov", "kind": "code_health", "command": _write_hook(rel, text),
                                "report": {"parser": parser, "path": rel, "thresholds": thresholds}}
                        report = self._run(repo, hook)["results"][0]["report"]
                        self.assertEqual((report["ok"], report["error_code"], report["violations"]),
                                         (ok, code, violations))
                        self.assertEqual(report["metrics"]["line_coverage"], 75.0)
                        self.assertNotIn("src/a.py", json.dumps(report))  # per-file line sets stay off the wire
            truncated = {"name": "cov", "kind": "custom", "command": _write_hook("out/c.lcov", lcov[:-15]),
                         "report": {"parser": "lcov", "path": "out/c.lcov"}}
            res = self._run(repo, truncated)
            self.assertEqual((res["ok"], res["results"][0]["report"]["error_code"]), (False, "invalid"))
            self.assertFalse((repo / "out/c.lcov").exists())

    def test_mechanical_verification_receipt_records_no_report_blob(self):
        from factonio.harness.mechanical_checks import hook_evidence, optional_hook_evidence

        with isolated_hermes_home() as home:
            repo = _v3_repo(home)
            res = self._run(repo, self._hook(_write_hook("out/lint.sarif", _sarif("error"))),
                            {**self._hook(_write_hook("out/o.sarif", _sarif())), "name": "opt", "optional": True,
                             "report": {"parser": "sarif", "path": "out/o.sarif"}})
            chk = {"hooks": [], "hook_results": res}
            _, results = hook_evidence(chk, timings=True)
            self.assertEqual([sorted(r) for r in results], [["duration_s", "exit_code", "host", "kind", "name", "ok", "output_excerpt",
                                                             "report_error_code", "report_violations", "timed_out",
                                                             "timeout_s"]])
            self.assertEqual((results[0]["ok"], results[0]["report_error_code"]), (False, None))
            self.assertEqual(results[0]["report_violations"], res["results"][0]["report"]["violations"][:5])
            self.assertEqual([sorted(r) for r in optional_hook_evidence(chk)],
                             [["duration_s", "kind", "name", "ok", "timeout_s"]])


def _lcov(*records: tuple[str, dict[int, int]]) -> str:
    return "".join(f"SF:{path}\n" + "".join(f"DA:{n},{hits}\n" for n, hits in lines.items()) + "end_of_record\n"
                   for path, lines in records)


class TestChangedLineCoverageGate(unittest.TestCase):
    """A bounded ``min_changed_line_coverage`` gates the report's lines changed since ``merge-base(base, HEAD)``."""

    def _repo(self, home: Path, *, harness: bool = True) -> tuple[Path, str]:
        repo = _v3_repo(home) if harness else _make_repo(home)
        _write(repo, "src/a.py", "a = 1\nb = 2\nc = 3\nd = 4\n")
        _write(repo, "README.md", "# svc\n")
        return repo, _commit_all(repo, "base")

    def _report(self, repo: Path, text: str, base: str | None, bound: float | None = 80,
                parser: str = "lcov") -> dict[str, Any]:
        from factonio.harness import run_harness_hooks

        rel = "out/c.info" if parser == "lcov" else "out/c.json"
        hook = {"name": "cov", "kind": "custom", "command": _write_hook(rel, text),
                "report": {"parser": parser, "path": rel, "thresholds": {"min_changed_line_coverage": bound}}}
        report: dict[str, Any] = run_harness_hooks(repo, hooks=[hook], base_ref=base)["results"][0]["report"]
        self.assertFalse(os.path.lexists(repo / rel))
        return report

    @staticmethod
    def _changed(report: dict[str, Any]) -> tuple[Any, ...]:
        m = report["metrics"]
        return m["changed_line_coverage"], m["changed_coverable_line_count"], m["changed_covered_line_count"]

    def test_covered_uncovered_docs_only_and_untracked_changes(self):
        with isolated_hermes_home() as home:
            repo, base = self._repo(home)
            _write(repo, "src/a.py", "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n")
            _commit_all(repo, "head commit")  # committed and uncommitted changes since the merge-base both count
            _write(repo, "src/a.py", "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\ng = 7\n")
            unchanged_miss = {1: 1, 2: 0, 3: 1, 4: 1}
            covered = self._report(repo, _lcov(("src/a.py", {**unchanged_miss, 5: 1, 6: 2, 7: 1})), base)
            self.assertEqual((covered["ok"], covered["error_code"], self._changed(covered)), (True, None, (100.0, 3, 3)))
            self.assertEqual(covered["metrics"]["line_coverage"], 100.0 * 6 / 7)
            uncovered = self._report(repo, _lcov(("src/a.py", {**unchanged_miss, 5: 1, 6: 0, 7: 0})), base)
            self.assertEqual((uncovered["ok"], self._changed(uncovered)), (False, (100.0 / 3, 3, 1)))
            self.assertEqual(uncovered["violations"],
                             [f"changed_line_coverage {100.0 / 3:.15g} is below min_changed_line_coverage 80"])
            self.assertEqual([(f["rule"], f["level"], f["path"], f["line"]) for f in uncovered["findings"]],
                             [("uncovered_changed_line", "warning", "src/a.py", 6),
                              ("uncovered_changed_line", "warning", "src/a.py", 7)])
            self.assertEqual(uncovered["finding_count"], 2)
            absolute = self._report(repo, _lcov((f"{os.path.realpath(repo)}/src/a.py", {5: 1, 6: 1, 7: 1})), base)
            self.assertEqual((absolute["ok"], self._changed(absolute)), (True, (100.0, 3, 3)))
            _commit_all(repo, "more")
            self.assertEqual(self._changed(self._report(repo, _lcov(("src/a.py", {6: 0, 7: 1})), "HEAD")),
                             (100.0, 0, 0))  # no base: diff vs HEAD (nothing uncommitted)
            docs = self._report(repo, _lcov(("src/a.py", {1: 0, 2: 0})), base=None)
            self.assertEqual((docs["ok"], self._changed(docs)), (True, (100.0, 0, 0)))
            _write(repo, "README.md", "# svc\n\nmore docs\n")
            docs = self._report(repo, json.dumps({"meta": {"format": 3}, "files": {"src/a.py": {
                "executed_lines": [], "missing_lines": [1, 2, 3]}}}), base=None, parser="coverage_py")
            self.assertEqual((docs["ok"], self._changed(docs), docs["findings"]), (True, (100.0, 0, 0), []))
            _write(repo, "src/new.py", "x = 1\ny = 2\nz = 3\n")
            new = self._report(repo, _lcov(("src/new.py", {1: 1, 3: 0}), ("src/a.py", {1: 0})), base=None)
            self.assertEqual((new["ok"], self._changed(new)), (False, (50.0, 2, 1)))
            self.assertEqual([(f["path"], f["line"]) for f in new["findings"]], [("src/new.py", 3)])

    def test_repo_diff_settings_cannot_change_the_gated_source_lines(self):
        from factonio.harness.reports import changed_lines

        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            _write(repo, "src/a.py", "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n")
            base = _commit_all(repo, "five lines")
            _write(repo, "src/a.py", "a = 10\nb = 2\nc = 3\nd = 4\ne = 50\n")
            _write(repo, ".gitattributes", "src/a.py diff=reviewprobe\n")
            for key, value in (("diff.interHunkContext", "10"), ("diff.reviewprobe.textconv", "wc -l")):
                subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
            self.assertEqual(changed_lines(repo, base, {"src/a.py"})["src/a.py"], frozenset({1, 5}))
            unchanged_miss = {2: 0, 3: 0, 4: 0}
            covered = self._report(repo, _lcov(("src/a.py", {1: 1, **unchanged_miss, 5: 1})), base)
            self.assertEqual((covered["ok"], self._changed(covered)), (True, (100.0, 2, 2)))
            half = self._report(repo, _lcov(("src/a.py", {1: 1, **unchanged_miss, 5: 0})), base)
            self.assertEqual((half["ok"], self._changed(half)), (False, (50.0, 2, 1)))

    def test_committed_binary_diff_attribute_cannot_vacuously_pass_changed_lines(self):
        from factonio.harness.reports import changed_lines

        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            _write(repo, "source.py", "value = 1\n")
            _write(repo, ".gitattributes", "source.py -diff\n")
            base = _commit_all(repo, "binary-attributed source")
            _write(repo, "source.py", "value = 2\n")
            self.assertEqual(changed_lines(repo, base, {"source.py"})["source.py"], frozenset({1}))
            uncovered = self._report(repo, _lcov(("source.py", {1: 0})), base, bound=100)
            self.assertEqual((uncovered["ok"], self._changed(uncovered)), (False, (0.0, 1, 0)))

    def test_bad_base_is_diff_unavailable_and_unmappable_or_corrupt_reports_are_invalid(self):
        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            good = _lcov(("src/a.py", {1: 1}))
            bad_base = self._report(repo, good, "no-such-ref")
            self.assertEqual((bad_base["ok"], bad_base["error_code"], bad_base["metrics"]),
                             (False, "diff_unavailable", {}))
            self.assertIn("no-such-ref", bad_base["errors"][0])
            unbounded = self._report(repo, good, "no-such-ref", bound=None)  # no bound: no diff is ever computed
            self.assertEqual((unbounded["ok"], self._changed(unbounded)), (True, (None, None, None)))
            for text in (_lcov(("/elsewhere/src/a.py", {1: 1}), ("../a.py", {1: 1}), (".git/x", {1: 1})),
                         good[:-4]):
                with self.subTest(text=text):
                    report = self._report(repo, text, None)
                    self.assertEqual((report["ok"], report["error_code"]), (False, "invalid"))

    def test_check_run_hooks_base_gates_changed_lines_from_the_cli(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo, _ = self._repo(home, harness=False)
            hook = {"name": "cov", "kind": "custom", "command": "mkdir -p out && cp cov.fixture out/c.info",
                    "report": {"parser": "lcov", "path": "out/c.info",
                               "thresholds": {"min_changed_line_coverage": 75}}}
            self.assertTrue(bootstrap_verify_harness(str(repo), hooks=[hook])["ok"])
            base = _commit_all(repo, "coverage harness")
            _write(repo, "src/a.py", "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n")
            run = harness_cli()
            for hits, code, pct in (({5: 1, 6: 1}, 0, 100.0), ({5: 1, 6: 0}, 1, 50.0)):
                with self.subTest(hits=hits):
                    _write(repo, "cov.fixture", _lcov(("src/a.py", {1: 0, **hits})))
                    rc, out, _ = run("harness", "check", str(repo), "--run-hooks", "--base", base, "--json")
                    res = json.loads(out)
                    self.assertEqual(rc, code, out)
                    report = res["hook_results"]["results"][0]["report"]
                    self.assertEqual(report["metrics"]["changed_line_coverage"], pct)


class TestEvaluateReport(unittest.TestCase):
    """Pure `reports.evaluate_report` / `report_text` and the report reasons `summarize_hook_results` names."""

    def _config(self, **thresholds: Any) -> Any:
        from factonio.foundation.registries import validate_report_config

        return validate_report_config({"parser": "mutation_v2", "path": "m.json", "thresholds": thresholds},
                                      hook_kind="mutation")

    def _summary(self, parser: str = "mutation_v2", findings: tuple[Any, ...] = (), count: int = 0,
                 **metrics: Any) -> Any:
        from factonio.foundation.ports import ReportSummary

        return ReportSummary(parser, {"mutation_score": 90.0, "pending_count": 0.0, "survived_count": 2.0,
                                      "no_coverage_count": 0.0, **metrics}, findings, max(count, len(findings)))

    def test_directions_null_bounds_and_undefined_metrics(self):
        from factonio.harness.reports import evaluate_report

        ok = evaluate_report(self._config(), self._summary())
        self.assertEqual((ok["ok"], ok["violations"], ok["finding_count"], ok["findings"]), (True, [], 0, []))
        self.assertEqual(list(ok["metrics"]), sorted(ok["metrics"]))
        self.assertEqual(ok["thresholds"], {"max_no_coverage_count": None, "max_pending_count": 0.0,
                                            "max_survived_count": None, "min_mutation_score": 80.0})
        cases = (({"min_mutation_score": 90.5}, {}, ["mutation_score 90 is below min_mutation_score 90.5"]),
                 ({"min_mutation_score": 90}, {}, []),
                 ({"max_survived_count": 1}, {}, ["survived_count 2 exceeds max_survived_count 1"]),
                 ({"max_survived_count": 2}, {}, []),
                 ({}, {"mutation_score": None}, ["mutation_score is undefined (null) but min_mutation_score is 80"]),
                 ({"min_mutation_score": None}, {"mutation_score": None}, []),
                 ({"max_pending_count": None}, {"pending_count": 7.0}, []))
        for thresholds, metrics, want in cases:
            with self.subTest(thresholds=thresholds, metrics=metrics):
                res = evaluate_report(self._config(**thresholds), self._summary(**metrics))
                self.assertEqual((res["ok"], res["violations"]), (not want, want))

    def test_foreign_parser_unpublished_threshold_and_missing_metric_fail_closed(self):
        from factonio.harness.reports import evaluate_report
        from factonio.foundation.ports import ReportConfig, ReportSummary

        self.assertEqual(evaluate_report(self._config(), self._summary(parser="sarif"))["violations"],
                         ["report was parsed by 'sarif', not 'mutation_v2'"])
        odd = ReportConfig("mutation_v2", "m.json", {"max_bogus": 1.0, "max_other": None})
        self.assertEqual(evaluate_report(odd, self._summary())["violations"],
                         ["max_bogus 1 is not a threshold its parser publishes"])
        missing = ReportSummary("mutation_v2", {}, (), 0)
        self.assertEqual(evaluate_report(self._config(), missing)["violations"],
                         ["pending_count is undefined (null) but max_pending_count is 0",
                          "mutation_score is undefined (null) but min_mutation_score is 80"])

    def test_required_attributes_name_each_key_missing_on_some_spans_and_fail_closed_without_data(self):
        from factonio.foundation.ports import ReportSummary
        from factonio.foundation.registries import validate_report_config
        from factonio.harness.reports import evaluate_report

        raw = {"parser": "otel_traces", "path": "s.json", "thresholds": {"min_spans": 0}}
        config = validate_report_config({**raw, "required_attributes": ["service.name", "a", "b"]},
                                        hook_kind="o11y_check")
        metrics = {"spans": 4, "traces": 1, "error_spans": 0, "orphan_spans": 0, "duration_ms": 1.0,
                   "p95_duration_ms": 1.0}

        def run(presence: Any, **extra: Any) -> tuple[bool, list[str]]:
            res = evaluate_report(config, ReportSummary("otel_traces", {**metrics, **extra}, (), 0,
                                                        attribute_presence=presence))
            return res["ok"], res["violations"]

        self.assertEqual(run({"service.name": 4, "a": 4, "b": 4, "c": 0}), (True, []))
        self.assertEqual(run({"service.name": 3, "b": 4}), (False, [
            "required attribute `a` is missing on 4 of 4 spans",
            "required attribute `service.name` is missing on 1 of 4 spans"]))
        self.assertEqual(run({}, spans=0), (True, []))
        no_data = "report parser 'otel_traces' reports no span attributes"
        self.assertEqual(run(None), (False, [no_data]))
        self.assertEqual(run({"a": 4}, spans=None), (False, ["spans is undefined (null) but min_spans is 0", no_data]))
        bare = validate_report_config(raw, hook_kind="o11y_check")
        self.assertTrue(evaluate_report(bare, ReportSummary("otel_traces", metrics, (), 0))["ok"])

    def test_required_events_name_each_absent_event_and_attribute_gap_and_fail_closed_without_data(self):
        from factonio.foundation.ports import EventPresence, ReportSummary
        from factonio.foundation.registries import validate_report_config
        from factonio.harness.reports import evaluate_report

        raw = {"parser": "otel_traces", "path": "s.json"}
        config = validate_report_config({**raw, "required_events": [
            {"name": "feature_flag.evaluation", "attributes": ["feature_flag.key", "feature_flag.result.variant"]},
            {"name": "exception"}]}, hook_kind="o11y_check")
        metrics = {"spans": 4, "traces": 1, "error_spans": 0, "orphan_spans": 0, "duration_ms": 1.0,
                   "p95_duration_ms": 1.0}

        def run(presence: Any, attributes: Any = None) -> tuple[bool, list[str]]:
            res = evaluate_report(config, ReportSummary("otel_traces", metrics, (), 0, attribute_presence=attributes,
                                                        event_presence=presence))
            return res["ok"], res["violations"]

        flag = EventPresence(3, {"feature_flag.key": 3, "feature_flag.result.variant": 3, "x": 0})
        self.assertEqual(run({"feature_flag.evaluation": flag, "exception": EventPresence(1, {})}), (True, []))
        self.assertEqual(run({"feature_flag.evaluation": EventPresence(3, {"feature_flag.key": 1})}), (False, [
            "required span event `exception` is absent from the report",
            "required span event `feature_flag.evaluation` attribute `feature_flag.key` is missing on 2 of 3 events",
            "required span event `feature_flag.evaluation` attribute `feature_flag.result.variant` is missing on 3 of 3 "
            "events"]))
        self.assertEqual(run({}), (False, ["required span event `exception` is absent from the report",
                                           "required span event `feature_flag.evaluation` is absent from the report"]))
        self.assertEqual(run(None, {"a": 4}), (False, ["report parser 'otel_traces' reports no span events"]))
        bare = validate_report_config(raw, hook_kind="o11y_check")
        self.assertTrue(evaluate_report(bare, ReportSummary("otel_traces", metrics, (), 0))["ok"])

    def test_code_health_dry_is_unbounded_unless_max_dry_failed_is_declared(self):
        from factonio.foundation.registries import REPORT_PARSER_REGISTRY, validate_report_config
        from factonio.harness.reports import evaluate_report

        base = {"checked": [], "violations": [], "exempt": [], "errors": [], "ok": True}
        reports = {"clones": {**base, "dry": {"ran": True, "ok": False}}, "clean": {**base, "dry": {"ran": True,
                                                                                                   "ok": True}},
                   "no_dry": base}
        undefined = ["dry_failed is undefined (null) but max_dry_failed is 0"]
        cases = (({}, "clones", []), ({}, "no_dry", []), ({"max_dry_failed": None}, "clones", []),
                 ({"max_dry_failed": 0}, "clones", ["dry_failed 1 exceeds max_dry_failed 0"]),
                 ({"max_dry_failed": 0}, "clean", []), ({"max_dry_failed": 0}, "no_dry", undefined),
                 ({"max_dry_failed": 1}, "clones", []))
        for thresholds, name, want in cases:
            with self.subTest(thresholds=thresholds, report=name):
                config = validate_report_config({"parser": "code_health", "path": "r.json", "thresholds": thresholds},
                                                hook_kind="code_health")
                summary = REPORT_PARSER_REGISTRY.get("code_health").parse(json.dumps(reports[name]).encode())
                res = evaluate_report(config, summary)
                self.assertEqual((res["ok"], res["violations"]), (not want, want))
        minimal = validate_report_config({"parser": "code_health", "path": "r.json"}, hook_kind="code_health")
        self.assertIsNone(minimal.thresholds["max_dry_failed"])

    def test_junit_thresholds_validate_and_gate_recomputed_counts(self):
        from factonio.foundation.registries import REPORT_PARSER_REGISTRY, validate_report_config
        from factonio.harness.reports import evaluate_report

        def config(kind: str = "property_test", **raw: Any) -> Any:
            return validate_report_config({"parser": "junit", "path": "out/j.xml", **raw}, hook_kind=kind)

        self.assertEqual(dict(config("custom").thresholds), {"max_failures": 0.0, "max_errors": 0.0, "min_tests": 1.0})
        bad = ({"path": "out/j.json"}, {"path": "out/j.XML"}, {"thresholds": {"max_failures": -1}},
               {"thresholds": {"max_errors": True}}, {"thresholds": {"min_tests": float("inf")}},
               {"thresholds": {"max_skipped": 0}}, {"thresholds": {"max_tests": 1}})
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                config(**raw)
        for kind in ("static_check", "mutation", "code_health", "architecture"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "supports only property_test, custom"):
                config(kind)
        xml = (b"<testsuite tests='0' failures='0' errors='0'><testcase name='a'><failure/></testcase>"
               b"<testcase name='b'><error/></testcase><testcase name='c'><error/></testcase></testsuite>")
        summary = REPORT_PARSER_REGISTRY.get("junit").parse(xml)
        cases = (({}, ["failures 1 exceeds max_failures 0", "errors 2 exceeds max_errors 0"]),
                 ({"max_failures": 1, "max_errors": 2}, []),
                 ({"max_failures": None, "max_errors": None, "min_tests": 4}, ["tests 3 is below min_tests 4"]),
                 ({"max_failures": None, "max_errors": None, "min_tests": 3}, []))
        for thresholds, want in cases:
            with self.subTest(thresholds=thresholds):
                res = evaluate_report(config(thresholds=thresholds), summary)
                self.assertEqual((res["ok"], sorted(res["violations"])), (not want, sorted(want)))

    def test_min_line_coverage_gates_recomputed_coverage_and_fails_closed_when_undefined(self):
        from factonio.foundation.registries import REPORT_PARSER_REGISTRY, validate_report_config
        from factonio.harness.reports import evaluate_report

        lcov = REPORT_PARSER_REGISTRY.get("lcov")
        half = lcov.parse(b"SF:a\nDA:1,1\nDA:2,0\nLF:2\nLH:2\nend_of_record\n")
        empty = lcov.parse(b"SF:a\nend_of_record\n")
        cases = ((None, half, []), (50, half, []), (50.5, half, ["line_coverage 50 is below min_line_coverage 50.5"]),
                 (None, empty, []), (0, empty, ["line_coverage is undefined (null) but min_line_coverage is 0"]))
        for bound, summary, want in cases:
            with self.subTest(bound=bound, summary=dict(summary.metrics)):
                config = validate_report_config({"parser": "lcov", "path": "c.info", "thresholds": {
                    "min_line_coverage": bound}}, hook_kind="property_test")
                res = evaluate_report(config, summary)
                self.assertEqual((res["ok"], res["violations"]), (not want, want))
                self.assertEqual(res["thresholds"], {"min_changed_line_coverage": None,
                                                     "min_line_coverage": None if bound is None else float(bound)})

    def test_quarantined_tests_need_a_utc_day_and_fail_expired_or_over_horizon_entries(self):
        from datetime import date, datetime

        from factonio.foundation.ports import ReportSummary
        from factonio.foundation.registries import validate_report_config
        from factonio.harness.reports import active_quarantined_tests, evaluate_report, quarantine_state

        day = date(2027, 1, 1)
        raw = {"parser": "junit", "path": "j.xml", "quarantined_tests": [
            _quarantine("t.today", "2027-01-01"), _quarantine("t.edge", "2027-04-01"),
            _quarantine("t.old", "2026-12-31"), _quarantine("t.far", "2027-04-02"), _quarantine("t.max", "9999-12-31")]}
        config = validate_report_config(raw, hook_kind="property_test")
        summary = ReportSummary("junit", {"tests": 1, "passed": 1, "failures": 0, "errors": 0, "skipped": 0}, (), 0)
        for bad in (None, "2027-01-01", datetime(2027, 1, 1), 20270101):
            with self.subTest(as_of=bad), self.assertRaisesRegex(ValueError, "needs the host UTC as_of date"):
                evaluate_report(config, summary, bad)  # type: ignore[arg-type]  # fail-closed probe
            with self.subTest(as_of=bad), self.assertRaises(ValueError):
                active_quarantined_tests(config, bad)  # type: ignore[arg-type]  # fail-closed probe
        res = evaluate_report(config, summary, day)
        self.assertEqual((res["ok"], res["as_of"], res["quarantined_tests"]),
                         (False, "2027-01-01", ["t.edge", "t.far", "t.max", "t.old", "t.today"]))
        self.assertEqual(res["violations"], [
            "quarantine_horizon_exceeded: quarantined test `t.far` expires on 2027-04-02, more than 90 days after "
            "2027-01-01",
            "quarantine_horizon_exceeded: quarantined test `t.max` expires on 9999-12-31, more than 90 days after "
            "2027-01-01",
            "expired_quarantine: quarantined test `t.old` expired on 2026-12-31 (as of 2027-01-01)"])
        self.assertEqual(active_quarantined_tests(config, day), ["t.edge", "t.today"])
        self.assertEqual([quarantine_state(date(2027, 1, 1), d) for d in (date(2026, 10, 3), date(2026, 10, 2),
                                                                         date(2027, 1, 1), date(2027, 1, 2))],
                         [None, "quarantine_horizon_exceeded", None, "expired_quarantine"])
        clean = validate_report_config({**raw, "quarantined_tests": raw["quarantined_tests"][:2]}, hook_kind="custom")
        self.assertEqual(evaluate_report(clean, summary, day)["violations"], [])
        bare = validate_report_config({"parser": "junit", "path": "j.xml"}, hook_kind="custom")
        self.assertEqual(list(evaluate_report(bare, summary, day)),
                         ["ok", "violations", "metrics", "thresholds", "finding_count", "findings"])

    def test_findings_are_rescrubbed_single_lined_capped_and_counted(self):
        from factonio.harness.reports import MAX_REPORT_TEXT, evaluate_report, report_text
        from factonio.foundation.ports import ReportFinding

        findings = tuple(ReportFinding("rule\nx", "warning", "a holdout/s.md leak", "p\tq", 3) for _ in range(20))
        res = evaluate_report(self._config(), self._summary(findings=findings, count=99))
        self.assertEqual((res["finding_count"], len(res["findings"])), (99, 20))
        self.assertEqual(res["findings"][0], {"rule": "rule x", "level": "warning", "message": "[redacted]",
                                              "path": "p q", "line": 3})
        long = report_text("x" * 500)
        self.assertEqual((len(long), long[-1]), (MAX_REPORT_TEXT, "\u2026"))
        self.assertEqual(report_text("y" * MAX_REPORT_TEXT), "y" * MAX_REPORT_TEXT)

    def test_summarize_names_each_report_failure(self):
        from factonio.harness.runtime import summarize_hook_results

        def entry(name: str, optional: bool, exit_code: Any, report: dict[str, Any]) -> dict[str, Any]:
            return {"name": name, "kind": "custom", "optional": optional, "ok": False, "timed_out": exit_code is None
                    and report.get("error_code") == "not_run", "exit_code": exit_code, "report": report}

        many = [f"v{i}" for i in range(5)]
        res = summarize_hook_results([
            entry("a", False, 0, {"ok": False, "error_code": None, "violations": many}),
            entry("b", True, 0, {"ok": False, "error_code": "missing", "errors": ["no file"], "path": "b.json"}),
            entry("c", False, None, {"ok": False, "error_code": "stale", "errors": [], "path": "c.json"}),
            entry("d", True, None, {"ok": False, "error_code": "not_run", "errors": ["timed out"]}),
            entry("e", False, 2, {"ok": False, "error_code": "invalid", "errors": ["bad"]}),
            entry("f", False, 0, {"ok": False, "error_code": "diff_unavailable", "errors": ["no merge-base"]}),
        ])
        self.assertEqual(res["failed_required"], ["a", "c", "e", "f"])
        self.assertEqual(res["warnings"], [
            "Required hook 'a' (custom) failed: report thresholds not met: v0; v1; v2 (+2 more)",
            "Optional hook 'b' (custom) failed: report missing (no file)",
            "Required hook 'c' (custom) failed: report stale (c.json)",
            "Optional hook 'd' (custom) failed: timed out; report not_run (timed out)",
            "Required hook 'e' (custom) failed: exit 2; report invalid (bad)",
            "Required hook 'f' (custom) failed: report diff_unavailable (no merge-base)",
        ])
        from factonio.harness.reports import REPORT_ERROR_CODES

        self.assertEqual(REPORT_ERROR_CODES, ("missing", "stale", "unreadable", "too_large", "invalid", "not_run",
                                              "diff_unavailable"))



SARIF = {"parser": "sarif", "path": "out/lint.sarif"}
MUTATION = {"parser": "mutation_v2", "path": "out/mutation.json"}
HEALTH = {"parser": "code_health", "path": "out/health.json"}
JUNIT = {"parser": "junit", "path": "out/junit.xml"}
LCOV = {"parser": "lcov", "path": "out/cov.info"}
COVERAGE_PY = {"parser": "coverage_py", "path": "out/cov.json"}
FLAGS = {"parser": "flag_audit", "path": "build/factonio/flag-audit.json"}
FLAG_THRESHOLDS = ("max_undeclared", "max_stale", "max_missing_owner", "max_missing_default")
OTEL = {"parser": "otel_traces", "path": "out/spans.json", "required_attributes": ["service.name", "http.route"]}
FLAG_EVENT = {"name": "feature_flag.evaluation", "attributes": ["feature_flag.key", "feature_flag.result.variant"]}
OTEL_EVENTS = {"parser": "otel_traces", "path": "out/spans.json", "required_events": [FLAG_EVENT, {"name": "exception"}]}


def _rh(report: Any = None, *, name: str = "lint", kind: str = "static_check", **extra: Any) -> dict[str, Any]:
    hook = {"name": name, "kind": kind, "command": "true", **extra}
    return hook if report is None else {**hook, "report": report}


class TestReportGateLoosening(unittest.TestCase):
    """`reports.report_loosening` and its `harness check` / `harness audit --base` wiring (`loosened_report_hooks`)."""

    def _reasons(self, base: dict[str, Any], live: dict[str, Any]) -> list[str]:
        from factonio.harness.reports import report_loosening

        found = report_loosening([base], [live])
        self.assertTrue(all(f["name"] == base["name"] for f in found))
        return [f["reason"] for f in found]

    def test_weakening_a_committed_report_is_a_finding(self):
        mut, health = dict(kind="mutation", name="mut"), dict(kind="code_health", name="health")
        props, o11y = dict(kind="property_test", name="props"), dict(kind="o11y_check", name="traces")
        cases = [
            (_rh(SARIF), _rh(), ["removes its committed `report`"]),
            (_rh(SARIF), _rh({**SARIF, "parser": "sarif", "path": "out/b.sarif"}),
             ["changes its committed report `path` from 'out/lint.sarif' to 'out/b.sarif'"]),
            (_rh({**SARIF, "path": "a.sarif"}, kind="code_health"),
             _rh({"parser": "code_health", "path": "a.json"}, kind="code_health"),
             ["changes its committed report `parser` from 'sarif' to 'code_health'",
              "changes its committed report `path` from 'a.sarif' to 'a.json'"]),
            (_rh(SARIF), _rh({**SARIF, "thresholds": {"max_error_count": 1}}),
             ["loosens its committed report threshold `max_error_count` from 0 to 1"]),
            (_rh(SARIF), _rh({**SARIF, "thresholds": {"max_error_count": None}}),
             ["unbounds its committed report threshold `max_error_count` (was 0)"]),
            (_rh({**SARIF, "thresholds": {"max_warning_count": 2}}), _rh(SARIF),
             ["unbounds its committed report threshold `max_warning_count` (was 2)"]),
            (_rh(MUTATION, **mut), _rh({**MUTATION, "thresholds": {"min_mutation_score": 79.5}}, **mut),
             ["loosens its committed report threshold `min_mutation_score` from 80 to 79.5"]),
            (_rh({**MUTATION, "thresholds": {"min_mutation_score": 90}}, **mut), _rh(MUTATION, **mut),
             ["loosens its committed report threshold `min_mutation_score` from 90 to 80"]),
            (_rh(MUTATION, **mut), _rh({**MUTATION, "thresholds": {"min_mutation_score": None,
                                                                   "max_pending_count": 3}}, **mut),
             ["loosens its committed report threshold `max_pending_count` from 0 to 3",
              "unbounds its committed report threshold `min_mutation_score` (was 80)"]),
            (_rh({**HEALTH, "thresholds": {"max_dry_failed": 0}}, **health), _rh(HEALTH, **health),
             ["unbounds its committed report threshold `max_dry_failed` (was 0)"]),
            (_rh({**HEALTH, "thresholds": {"max_dry_failed": 0}}, **health),
             _rh({**HEALTH, "thresholds": {"max_dry_failed": 1}}, **health),
             ["loosens its committed report threshold `max_dry_failed` from 0 to 1"]),
            (_rh(JUNIT, **props), _rh(**props), ["removes its committed `report`"]),
            (_rh(JUNIT, **props), _rh({**JUNIT, "path": "out/other.xml"}, **props),
             ["changes its committed report `path` from 'out/junit.xml' to 'out/other.xml'"]),
            (_rh(JUNIT, kind="custom"), _rh({**SARIF, "path": "out/junit.sarif"}, kind="custom"),
             ["changes its committed report `parser` from 'junit' to 'sarif'",
              "changes its committed report `path` from 'out/junit.xml' to 'out/junit.sarif'"]),
            (_rh(JUNIT, **props), _rh({**JUNIT, "thresholds": {"max_failures": 2, "max_errors": None}}, **props),
             ["unbounds its committed report threshold `max_errors` (was 0)",
              "loosens its committed report threshold `max_failures` from 0 to 2"]),
            (_rh(JUNIT, **props), _rh({**JUNIT, "thresholds": {"max_errors": 1, "min_tests": 0}}, **props),
             ["loosens its committed report threshold `max_errors` from 0 to 1",
              "loosens its committed report threshold `min_tests` from 1 to 0"]),
            (_rh({**JUNIT, "thresholds": {"min_tests": 50}}, **props), _rh({**JUNIT, "thresholds": {"min_tests": None}},
                                                                          **props),
             ["unbounds its committed report threshold `min_tests` (was 50)"]),
            (_rh(LCOV, **health), _rh(**health), ["removes its committed `report`"]),
            (_rh(LCOV, **health), _rh({**LCOV, "path": "out/cov.lcov"}, **health),
             ["changes its committed report `path` from 'out/cov.info' to 'out/cov.lcov'"]),
            (_rh(COVERAGE_PY, **health), _rh({**HEALTH, "path": "out/cov.json"}, **health),
             ["changes its committed report `parser` from 'coverage_py' to 'code_health'"]),
            (_rh({**LCOV, "thresholds": {"min_line_coverage": 90}}, **props),
             _rh({**LCOV, "thresholds": {"min_line_coverage": 89.9}}, **props),
             ["loosens its committed report threshold `min_line_coverage` from 90 to 89.9"]),
            (_rh({**COVERAGE_PY, "thresholds": {"min_line_coverage": 80}}, **health), _rh(COVERAGE_PY, **health),
             ["unbounds its committed report threshold `min_line_coverage` (was 80)"]),
            (_rh({**COVERAGE_PY, "thresholds": {"min_line_coverage": 80}}, kind="custom"),
             _rh({**COVERAGE_PY, "thresholds": {"min_line_coverage": None}}, kind="custom"),
             ["unbounds its committed report threshold `min_line_coverage` (was 80)"]),
            (_rh({**LCOV, "thresholds": {"min_line_coverage": 80}}, **health),
             _rh({**LCOV, "thresholds": {"min_line_coverage": 101}}, **health),
             ["replaces its committed `report` with an invalid one"]),
            (_rh({**LCOV, "thresholds": {"min_changed_line_coverage": 80}}, **health),
             _rh({**LCOV, "thresholds": {"min_changed_line_coverage": 79}}, **health),
             ["loosens its committed report threshold `min_changed_line_coverage` from 80 to 79"]),
            (_rh({**COVERAGE_PY, "thresholds": {"min_changed_line_coverage": 80}}, **props), _rh(COVERAGE_PY, **props),
             ["unbounds its committed report threshold `min_changed_line_coverage` (was 80)"]),
            (_rh({**LCOV, "thresholds": {"min_changed_line_coverage": 80, "min_line_coverage": 50}}, kind="custom"),
             _rh({**LCOV, "thresholds": {"min_changed_line_coverage": None, "min_line_coverage": 50}}, kind="custom"),
             ["unbounds its committed report threshold `min_changed_line_coverage` (was 80)"]),
            (_rh({**COVERAGE_PY, "thresholds": {"min_changed_line_coverage": 80}}, **health),
             _rh({**COVERAGE_PY, "thresholds": {"min_changed_line_coverage": 100.5}}, **health),
             ["replaces its committed `report` with an invalid one"]),
            (_rh(SARIF), _rh({**SARIF, "thresholds": {"max_bogus": 0}}),
             ["replaces its committed `report` with an invalid one"]),
            (_rh(SARIF), _rh(SARIF, kind="mutation"), ["replaces its committed `report` with an invalid one"]),
            (_rh({"parser": "junit", "path": "x"}), _rh(SARIF), ["changes its committed (invalid) `report`"]),
            (_rh({**SARIF, "thresholds": {"max_error_count": True}}), _rh({**SARIF, "thresholds": {"max_error_count": 1}}),
             ["changes its committed (invalid) `report`"]),  # type-sensitive: True is not 1
            (_rh({**SARIF, "thresholds": {"max_error_count": False}}),
             _rh({**SARIF, "thresholds": {"max_error_count": 0.0}}), ["changes its committed (invalid) `report`"]),
            (_rh([SARIF]), _rh([{**SARIF, "path": "b.sarif"}]), ["changes its committed (invalid) `report`"]),
            (_rh([SARIF]), _rh([SARIF, SARIF]), ["changes its committed (invalid) `report`"]),
            (_rh(OTEL, **o11y), _rh({**OTEL, "required_attributes": ["http.route"]}, **o11y),
             ["drops its committed report required attribute `service.name`"]),
            (_rh(OTEL, **o11y), _rh({**OTEL, "required_attributes": ["db.system", "service.name"]}, **o11y),
             ["drops its committed report required attribute `http.route`"]),
            (_rh(OTEL, **o11y), _rh({k: v for k, v in OTEL.items() if k != "required_attributes"}, **o11y),
             ["drops its committed report required attribute `http.route`",
              "drops its committed report required attribute `service.name`"]),
            (_rh(OTEL, **o11y), _rh({**OTEL, "required_attributes": [], "thresholds": {"min_spans": 2}}, **o11y),
             ["replaces its committed `report` with an invalid one"]),
            (_rh(OTEL, **o11y), _rh({**OTEL, "thresholds": {"min_spans": 0, "max_error_spans": None,
                                                           "max_orphan_spans": 2}}, **o11y),
             ["unbounds its committed report threshold `max_error_spans` (was 0)",
              "loosens its committed report threshold `max_orphan_spans` from 0 to 2",
              "loosens its committed report threshold `min_spans` from 1 to 0"]),
            (_rh({**OTEL, "thresholds": {"max_p95_duration_ms": 50, "max_duration_ms": 100}}, **o11y),
             _rh({**OTEL, "required_attributes": ["http.route"], "thresholds": {"max_p95_duration_ms": 51}}, **o11y),
             ["unbounds its committed report threshold `max_duration_ms` (was 100)",
              "loosens its committed report threshold `max_p95_duration_ms` from 50 to 51",
              "drops its committed report required attribute `service.name`"]),
            (_rh(OTEL, **o11y), _rh({**OTEL, "path": "out/spans.jsonl", "required_attributes": ["a"]}, **o11y),
             ["changes its committed report `path` from 'out/spans.json' to 'out/spans.jsonl'"]),
            (_rh(OTEL, **o11y), _rh({**OTEL, "required_attributes": ["http.route", "service.name"]}, kind="custom",
                                   name="traces"),
             ["replaces its committed `report` with an invalid one"]),
            (_rh(OTEL_EVENTS, **o11y), _rh({**OTEL_EVENTS, "required_events": [FLAG_EVENT]}, **o11y),
             ["drops its committed report required event `exception`"]),
            (_rh(OTEL_EVENTS, **o11y), _rh({k: v for k, v in OTEL_EVENTS.items() if k != "required_events"}, **o11y),
             ["drops its committed report required event `exception`",
              "drops its committed report required event `feature_flag.evaluation`"]),
            (_rh(OTEL_EVENTS, **o11y),
             _rh({**OTEL_EVENTS, "required_events": [{"name": "exception", "attributes": ["exception.type"]},
                                                     {**FLAG_EVENT, "attributes": ["feature_flag.result.variant"]}]},
                 **o11y),
             ["drops its committed report required event `feature_flag.evaluation` attribute `feature_flag.key`"]),
            (_rh(OTEL_EVENTS, **o11y), _rh({**OTEL_EVENTS, "required_events": [{"name": "exception"}, {
                "name": "feature_flag.evaluation"}], "thresholds": {"min_spans": 0}}, **o11y),
             ["loosens its committed report threshold `min_spans` from 1 to 0",
              "drops its committed report required event `feature_flag.evaluation` attribute `feature_flag.key`",
              "drops its committed report required event `feature_flag.evaluation` attribute "
              "`feature_flag.result.variant`"]),
            (_rh({**OTEL, **OTEL_EVENTS}, **o11y), _rh({**OTEL, "required_attributes": ["http.route"]}, **o11y),
             ["drops its committed report required attribute `service.name`",
              "drops its committed report required event `exception`",
              "drops its committed report required event `feature_flag.evaluation`"]),
            (_rh(OTEL_EVENTS, **o11y), _rh({**OTEL_EVENTS, "required_events": []}, **o11y),
             ["replaces its committed `report` with an invalid one"]),
        ]
        for base, live, want in cases:
            with self.subTest(base=base.get("report"), live=live.get("report")):
                self.assertEqual(self._reasons(base, live), want)

    def test_adding_tightening_or_keeping_a_report_is_no_finding(self):
        mut, health = dict(kind="mutation", name="mut"), dict(kind="code_health", name="health")
        props, o11y = dict(kind="property_test", name="props"), dict(kind="o11y_check", name="traces")
        cases = [
            (_rh(HEALTH, **health), _rh(HEALTH, **health)),
            (_rh(HEALTH, **health), _rh({**HEALTH, "thresholds": {"max_dry_failed": None}}, **health)),
            (_rh(HEALTH, **health), _rh({**HEALTH, "thresholds": {"max_dry_failed": 0}}, **health)),
            (_rh({**HEALTH, "thresholds": {"max_dry_failed": 0}}, **health),
             _rh({**HEALTH, "thresholds": {"max_dry_failed": 0.0}}, **health)),
            (_rh(), _rh(SARIF)),
            (_rh(SARIF), _rh(SARIF)),
            (_rh(**props), _rh(JUNIT, **props)), (_rh(JUNIT, **props), _rh(JUNIT, **props)),
            (_rh(JUNIT, **props), _rh({**JUNIT, "thresholds": {"max_failures": 0.0, "min_tests": 25}}, **props)),
            (_rh({**JUNIT, "thresholds": {"max_errors": 3, "min_tests": None}}, **props),
             _rh({**JUNIT, "thresholds": {"max_errors": 1, "min_tests": 0}}, **props)),
            (_rh(**health), _rh(LCOV, **health)), (_rh(COVERAGE_PY, **props), _rh(COVERAGE_PY, **props)),
            (_rh(LCOV, **health), _rh({**LCOV, "thresholds": {"min_line_coverage": 70}}, **health)),
            (_rh({**COVERAGE_PY, "thresholds": {"min_line_coverage": 70}}, **props),
             _rh({**COVERAGE_PY, "thresholds": {"min_line_coverage": 100}}, **props)),
            (_rh(LCOV, **health), _rh({**LCOV, "thresholds": {"min_changed_line_coverage": 0}}, **health)),
            (_rh({**COVERAGE_PY, "thresholds": {"min_changed_line_coverage": 80}}, **props),
             _rh({**COVERAGE_PY, "thresholds": {"min_changed_line_coverage": 95}}, **props)),
            (_rh(SARIF), _rh({**SARIF, "thresholds": {"max_error_count": 0, "max_warning_count": 4}})),
            (_rh({**SARIF, "thresholds": {"max_warning_count": 4}}), _rh({**SARIF, "thresholds": {
                "max_warning_count": 1}})),
            (_rh(MUTATION, **mut), _rh({**MUTATION, "thresholds": {"min_mutation_score": 95}}, **mut)),
            (_rh({**MUTATION, "thresholds": {"min_mutation_score": None}}, **mut), _rh(MUTATION, **mut)),
            (_rh({"parser": "junit", "path": "x"}), _rh({"parser": "junit", "path": "x"})),
            (_rh({**SARIF, "thresholds": {"max_error_count": True}}),
             _rh({**SARIF, "thresholds": {"max_error_count": True}})),
            (_rh([SARIF]), _rh([SARIF])),
            (_rh(OTEL, **o11y), _rh({**OTEL, "required_attributes": ["http.route", "service.name"]}, **o11y)),
            (_rh(OTEL, **o11y), _rh({**OTEL, "required_attributes": ["a", "service.name", "http.route"],
                                     "thresholds": {"min_spans": 5, "max_p95_duration_ms": 10}}, **o11y)),
            (_rh({k: v for k, v in OTEL.items() if k != "required_attributes"}, **o11y), _rh(OTEL, **o11y)),
            (_rh(**o11y), _rh(OTEL, **o11y)),
            (_rh(OTEL_EVENTS, **o11y), _rh({**OTEL_EVENTS, "required_events": [*reversed(OTEL_EVENTS["required_events"]),
                                                                           {"name": "db.query"}]}, **o11y)),
            (_rh(OTEL_EVENTS, **o11y), _rh({**OTEL_EVENTS, "required_events": [
                {"name": "exception", "attributes": ["exception.type"]},
                {**FLAG_EVENT, "attributes": [*FLAG_EVENT["attributes"], "feature_flag.key", "x"]}]}, **o11y)),
            (_rh(OTEL, **o11y), _rh({**OTEL, **OTEL_EVENTS}, **o11y)),
            (_rh(**o11y), _rh(OTEL_EVENTS, **o11y)),
        ]
        for base, live in cases:
            with self.subTest(base=base.get("report"), live=live.get("report")):
                self.assertEqual(self._reasons(base, live), [])
        from factonio.harness.reports import report_loosening

        self.assertEqual(report_loosening([_rh(SARIF)], [_rh(SARIF, name="other")]), [])  # removal: required-hook
        self.assertEqual(report_loosening([_rh(SARIF), "junk", {"name": " "}], [{"name": "lint"}, None]),
                         [{"name": "lint", "reason": "removes its committed `report`"}])

    def test_new_or_extended_quarantines_loosen_even_on_a_hook_committed_without_a_report(self):
        props = dict(kind="property_test", name="props")
        a, b = _quarantine("pkg.A", "2027-02-01"), _quarantine("pkg.B", "2027-03-01")
        quarantined = {**JUNIT, "quarantined_tests": [a, b]}
        new_a = "quarantines test `pkg.A` (until 2027-02-01) that its committed report does not quarantine"
        new_b = "quarantines test `pkg.B` (until 2027-03-01) that its committed report does not quarantine"
        cases = [
            (_rh(JUNIT, **props), _rh(quarantined, **props), [new_a, new_b]),
            (_rh(**props), _rh(quarantined, **props), [new_a, new_b]),
            (_rh(**props), _rh({**JUNIT, "quarantined_tests": [a, a]}, **props),
             ["adds a `report` declaring (invalid) `quarantined_tests`"]),
            (_rh({**JUNIT, "quarantined_tests": [a]}, **props),
             _rh({**JUNIT, "quarantined_tests": [{**a, "expires_at": "2027-02-02"}, b]}, **props),
             ["extends its committed quarantine of test `pkg.A` from 2027-02-01 to 2027-02-02", new_b]),
            (_rh({**JUNIT, "quarantined_tests": [a]}, **props),
             _rh({**JUNIT, "path": "out/other.xml", "quarantined_tests": [a, b]}, **props),
             [new_b, "changes its committed report `path` from 'out/junit.xml' to 'out/other.xml'"]),
        ]
        for base, live, reasons in cases:
            with self.subTest(base=base.get("report"), live=live.get("report")):
                self.assertEqual(self._reasons(base, live), reasons)
        tightened = [
            (_rh(quarantined, **props), _rh({**JUNIT, "quarantined_tests": [b]}, **props)),
            (_rh(quarantined, **props), _rh(JUNIT, **props)),
            (_rh(quarantined, **props), _rh({**JUNIT, "quarantined_tests": [{**a, "expires_at": "2027-01-31"}, b]},
                                            **props)),
            (_rh(quarantined, **props), _rh({**JUNIT, "quarantined_tests": [{**b, "owner": "x"}, a]}, **props)),
            (_rh(**props), _rh({**JUNIT, "path": "x"}, **props)),
        ]
        for base, live in tightened:
            with self.subTest(base=base.get("report"), live=live.get("report")):
                self.assertEqual(self._reasons(base, live), [])

    def test_check_and_audit_flag_a_loosened_committed_report(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[_rh(SARIF), _rh(name="types", kind="custom")])
            base = _commit_all(repo, "harness with a report")
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["hooks"][0]["report"]["thresholds"]["max_error_count"], 0.0)
            self.assertTrue(check_harness(str(repo), base_ref=base)["valid"])
            manifest["hooks"][1]["report"] = {"parser": "sarif", "path": "out/types.sarif"}
            manifest["hooks"][0]["report"]["thresholds"]["max_warning_count"] = 1
            _rewrite_manifest(repo, **manifest)
            tightened = check_harness(str(repo), base_ref=base)
            self.assertEqual((tightened["valid"], tightened["gate_loosening"]["loosened_report_hooks"]), (True, []))
            manifest["hooks"][0]["report"]["thresholds"]["max_error_count"] = 5
            del manifest["hooks"][1]["report"]
            _rewrite_manifest(repo, **manifest)
            for res in (check_harness(str(repo), base_ref=base), audit_harness(str(repo), base_ref=base)):
                gate = res["gate_loosening"]
                self.assertEqual((gate["loosened"], gate["loosened_report_hooks"]), (True, ["lint"]))
                self.assertEqual(gate["findings"], [
                    f"Gate loosening: hook 'lint' loosens its committed report threshold `max_error_count` from 0 to 5 "
                    f"(vs {base[:12]})"])
            del manifest["hooks"][0]["report"]
            _rewrite_manifest(repo, **manifest)
            chk = check_harness(str(repo), base_ref=base, run_hooks=True)
            self.assertFalse(chk["valid"])
            self.assertIsNone(chk["hook_results"])
            self.assertIn(f"Gate loosening: hook 'lint' removes its committed `report` (vs {base[:12]})", chk["errors"])

    def test_flag_audit_thresholds_parser_path_and_kind_are_loosening_pinned(self):
        fa = dict(kind="flag_audit", name="flags")
        for key in FLAG_THRESHOLDS:
            with self.subTest(key=key):
                self.assertEqual(self._reasons(_rh(FLAGS, **fa), _rh({**FLAGS, "thresholds": {key: 1}}, **fa)),
                                 [f"loosens its committed report threshold `{key}` from 0 to 1"])
                self.assertEqual(self._reasons(_rh(FLAGS, **fa), _rh({**FLAGS, "thresholds": {key: None}}, **fa)),
                                 [f"unbounds its committed report threshold `{key}` (was 0)"])
                self.assertEqual(self._reasons(_rh({**FLAGS, "thresholds": {key: 2}}, **fa),
                                               _rh({**FLAGS, "thresholds": {key: 0}}, **fa)), [])
        bounded = _rh({**FLAGS, "thresholds": {"max_untested_branches": 3}}, **fa)
        self.assertEqual(self._reasons(bounded, _rh({**FLAGS, "thresholds": {"max_untested_branches": 4}}, **fa)),
                         ["loosens its committed report threshold `max_untested_branches` from 3 to 4"])
        self.assertEqual(self._reasons(bounded, _rh(FLAGS, **fa)),
                         ["unbounds its committed report threshold `max_untested_branches` (was 3)"])
        for live in (_rh({**FLAGS, "thresholds": {"max_untested_branches": 0}}, **fa), _rh(FLAGS, **fa), bounded):
            with self.subTest(live=live["report"]):
                self.assertEqual(self._reasons(_rh(FLAGS, **fa), live), [])
        self.assertEqual(self._reasons(bounded, _rh({**FLAGS, "thresholds": {"max_untested_branches": 1}}, **fa)), [])
        cases = [
            (_rh(**fa), ["removes its committed `report`"]),
            (_rh({**FLAGS, "path": "out/flags.json"}, **fa),
             ["changes its committed report `path` from 'build/factonio/flag-audit.json' to 'out/flags.json'"]),
            (_rh({**HEALTH, "path": FLAGS["path"]}, kind="code_health", name="flags"),
             ["changes its committed report `parser` from 'flag_audit' to 'code_health'"]),
            (_rh(FLAGS, kind="custom", name="flags"), ["replaces its committed `report` with an invalid one"]),
            (_rh({**FLAGS, "thresholds": {"max_bogus": 0}}, **fa), ["replaces its committed `report` with an invalid one"]),
        ]
        for live, want in cases:
            with self.subTest(live=live):
                self.assertEqual(self._reasons(_rh(FLAGS, **fa), live), want)

    def test_opt_in_flag_audit_bounds_keep_existing_canonical_reports_and_pin_loosening(self):
        from factonio.harness.reports import canonical_report

        fa = dict(kind="flag_audit", name="flags")
        base_thresholds = {"max_missing_default": 0.0, "max_missing_owner": 0.0, "max_stale": 0.0,
                           "max_undeclared": 0.0, "max_untested_branches": None}
        for report in (FLAGS, {**FLAGS, "thresholds": {"max_dynamic": None, "max_unreferenced": None}}):
            with self.subTest(report=report):
                self.assertEqual(json.dumps(canonical_report(_rh(report, **fa)), sort_keys=True),
                                 json.dumps({**FLAGS, "thresholds": base_thresholds}, sort_keys=True))
        self.assertEqual(canonical_report(_rh({**FLAGS, "thresholds": {"max_dynamic": 0}}, **fa))["thresholds"],
                         {**base_thresholds, "max_dynamic": 0.0})
        for key in ("max_dynamic", "max_unreferenced"):
            committed = _rh({**FLAGS, "thresholds": {key: 2}}, **fa)
            with self.subTest(key=key):
                for live in (_rh(FLAGS, **fa), _rh({**FLAGS, "thresholds": {key: None}}, **fa)):
                    self.assertEqual(self._reasons(committed, live),
                                     [f"unbounds its committed report threshold `{key}` (was 2)"])
                self.assertEqual(self._reasons(committed, _rh({**FLAGS, "thresholds": {key: 3}}, **fa)),
                                 [f"loosens its committed report threshold `{key}` from 2 to 3"])
                for live in (_rh({**FLAGS, "thresholds": {key: 0}}, **fa), committed):
                    self.assertEqual(self._reasons(committed, live), [])
                self.assertEqual(self._reasons(_rh(FLAGS, **fa), committed), [])

    def test_opt_in_flag_audit_bounds_keep_the_pinned_approval_digest(self):
        from factonio.harness import compute_harness_command_digest

        manifest = {"schema_version": 4, "hooks": [_rh(FLAGS, kind="flag_audit", name="flags")]}
        # Pinned before `max_dynamic` / `max_unreferenced` existed: an existing flag_audit hook keeps its approval.
        pinned = "e9084c160e24775dc0a0d5455309bb9b836e7691bc9ce8009f08be1e26f979ba"
        self.assertEqual(compute_harness_command_digest(manifest)[0], pinned)
        unset = {**manifest, "hooks": [_rh({**FLAGS, "thresholds": {"max_dynamic": None}}, kind="flag_audit",
                                           name="flags")]}
        self.assertEqual(compute_harness_command_digest(unset)[0], pinned)
        bounded = {**manifest, "hooks": [_rh({**FLAGS, "thresholds": {"max_dynamic": 0}}, kind="flag_audit",
                                             name="flags")]}
        self.assertNotEqual(compute_harness_command_digest(bounded)[0], pinned)

    def test_check_flags_a_loosened_committed_flag_audit_report_in_a_schema_v4_harness(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[_rh(FLAGS, kind="flag_audit", name="flags")])
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 4)
            hook = manifest["hooks"][0]
            base = _commit_all(repo, "flag_audit report hook")
            self.assertTrue(check_harness(str(repo), base_ref=base)["valid"])
            for live in ({**hook, "report": {**FLAGS, "thresholds": {"max_stale": 2}}}, {**hook, "kind": "custom"}):
                _rewrite_manifest(repo, hooks=[live])
                res = check_harness(str(repo), base_ref=base)
                with self.subTest(live=live):
                    self.assertFalse(res["valid"])
                    if live["kind"] == "custom":
                        self.assertIn("report parser 'flag_audit' supports only flag_audit hooks",
                                      " ".join(res["errors"]))
                        continue
                    for out in (res, audit_harness(str(repo), base_ref=base)):
                        self.assertEqual(out["gate_loosening"]["findings"], [
                            "Gate loosening: hook 'flags' loosens its committed report threshold `max_stale` from 0 "
                            f"to 2 (vs {base[:12]})"])

    def test_check_and_audit_flag_a_removed_explicit_max_dry_failed(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[_rh(HEALTH, name="health", kind="code_health")])
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            manifest["hooks"][0]["report"] = {**HEALTH, "thresholds": {"max_dry_failed": 0}}
            _rewrite_manifest(repo, **manifest)
            base = _commit_all(repo, "explicit max_dry_failed")
            for live, want in ((HEALTH, "unbounds its committed report threshold `max_dry_failed` (was 0)"),
                               ({**HEALTH, "thresholds": {"max_dry_failed": 1}},
                                "loosens its committed report threshold `max_dry_failed` from 0 to 1")):
                manifest["hooks"][0]["report"] = live
                _rewrite_manifest(repo, **manifest)
                with self.subTest(live=live):
                    for res in (check_harness(str(repo), base_ref=base), audit_harness(str(repo), base_ref=base)):
                        self.assertEqual(res["gate_loosening"]["findings"],
                                         [f"Gate loosening: hook 'health' {want} (vs {base[:12]})"])

    def test_v4_check_accepts_an_otel_traces_o11y_hook_and_flags_dropped_required_attributes_and_events(self):
        from tests._harness_fixtures import _harnessed_repo

        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 4)
            manifest["hooks"].append(_rh({**OTEL, **OTEL_EVENTS}, name="traces", kind="o11y_check"))
            _rewrite_manifest(repo, **manifest)
            base = _commit_all(repo, "o11y hook")
            code, out, err = run("harness", "check", str(repo), "--base", base, "--json")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(json.loads(out)["gate_loosening"]["loosened_report_hooks"], [])
            manifest["hooks"][-1]["report"]["required_attributes"] = ["http.route"]
            manifest["hooks"][-1]["report"]["required_events"] = [{"name": "feature_flag.evaluation"}]
            _rewrite_manifest(repo, **manifest)
            code, out, err = run("harness", "check", str(repo), "--base", base)
            self.assertEqual(code, 1)
            for why in ("drops its committed report required attribute `service.name`",
                        "drops its committed report required event `exception`",
                        "drops its committed report required event `feature_flag.evaluation` attribute "
                        "`feature_flag.key`"):
                self.assertIn(f"Error: Gate loosening: hook 'traces' {why} (vs {base[:12]})", out + err)
            manifest["hooks"][-1]["kind"] = "custom"
            _rewrite_manifest(repo, **manifest)
            code, out, err = run("harness", "check", str(repo))
            self.assertEqual(code, 1)
            self.assertIn("report parser 'otel_traces' supports only o11y_check hooks", out + err)

    def test_json_string_hooks_flag_a_loosened_report_like_list_hooks(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[_rh(SARIF)])
            hooks = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))["hooks"]
            _rewrite_manifest(repo, hooks=json.dumps(hooks))
            base = _commit_all(repo, "JSON-string hooks with a report")
            self.assertTrue(check_harness(str(repo), base_ref=base)["valid"])
            hooks[0]["report"]["thresholds"]["max_error_count"] = 100
            _rewrite_manifest(repo, hooks=json.dumps(hooks))
            for res in (check_harness(str(repo), base_ref=base), audit_harness(str(repo), base_ref=base)):
                self.assertEqual(res["gate_loosening"]["loosened_report_hooks"], ["lint"])


class TestReportMarkdown(unittest.TestCase):
    """`verify.md` ``report: `<compact JSON>``` rendering and parsing (`harness/markdown.py`)."""

    def test_report_md_is_compact_ascii_and_backtick_free(self) -> None:
        self.assertEqual(hm.report_md({"b": 1, "a": ["\u00e9", "`"]}), '{"b":1,"a":["\\u00e9","\\u0060"]}')
        self.assertEqual(json.loads(hm.report_md({"p": "a`b"})), {"p": "a`b"})

    def test_parse_report_md(self) -> None:
        self.assertEqual(hm.parse_report_md('{"a":1}'), {"a": 1})
        self.assertEqual(hm.parse_report_md("null"), None)
        self.assertEqual(hm.parse_report_md("{bad"), "{bad")
        self.assertEqual(hm.parse_report_md("[" * 100000), "[" * 100000)

    def test_hook_metadata_renders_and_parses_report_last(self) -> None:
        report = {"parser": "sarif", "path": "a.sarif"}
        hook = {"name": "h", "kind": "static_check", "command": "x", "bounds": "b", "report": report}
        md = hm.hook_metadata_md(hook)
        self.assertEqual(md, ' [bounds: `b`; report: `{"parser":"sarif","path":"a.sarif"}`]')
        self.assertEqual(hm.parse_hook_metadata_md(md), {"bounds": "b", "report": report})
        self.assertEqual(hm.hook_metadata_md({**hook, "report": None, "bounds": None}), "")
        self.assertEqual(hm.parse_hook_metadata_md(' [bounds: `x report: `]'), {"bounds": "x report: "})


if __name__ == "__main__":
    unittest.main()
