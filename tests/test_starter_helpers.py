"""Standalone starter helpers shipped as templates: `crap_check.py` (SARIF complexity + coverage CRAP into a
`code_health` report), `baseline_ratchet.py` (shrink-only JSON-array baseline), `depcruise_to_sarif.py`
(dependency-cruiser JSON into SARIF), `flag_audit_check.py` (feature-flag lifecycle scan into a `flag_audit` report)
and `structure_check.py` (git-relative file-LOC ratchet) over real temp git repos, plus the pure
`harness/structure_starter.py` core, its native-linter recipes and the `prove.scaffold_structure_starter` shell."""

from __future__ import annotations

import ast
import contextlib
import datetime
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import warnings
import urllib.parse
from pathlib import Path
from typing import Any, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT
from tests._harness_fixtures import _commit_all, _git, _write

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.adapters.reports.code_health import CodeHealthReportParser
from factonio.adapters.reports.flag_audit import FlagAuditReportParser
from factonio.adapters.reports.sarif import SarifReportParser
from factonio.harness import profiles as hp
from factonio.harness import prove
from factonio.harness import structure_starter as ss
from factonio.harness.schema import validate_hooks
from factonio.harness.reports import check_preexisting_report, gate_report, report_config

TEMPLATES = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates"
ENV_KEYS = ("FACTONIO_BASE_REF", "FACTONIO_MAX_CRAP", "FACTONIO_CHANGED_ONLY")


def _load(name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(f"_starter_{name}", TEMPLATES / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


crap_check = _load("crap_check")
ratchet = _load("baseline_ratchet")

MESSAGES = {
    "ruff": ("C901", "`{name}` is too complex ({cc} > 0)"),
    "oxlint": ("eslint(complexity)", "eslint(complexity): Function has a complexity of {cc}. Maximum allowed is 0."),
    "golangci-lint": ("gocyclo", "cyclomatic complexity {cc} of func `{name}` is high (> 0)"),
    "clippy": ("clippy::cognitive_complexity", "the function has a cognitive complexity of ({cc}/0)"),
}


def _result(driver: str, uri: str, start: int, cc: int, name: str = "f", end: Optional[int] = None) -> dict[str, Any]:
    rule, message = MESSAGES[driver]
    region: dict[str, Any] = {"startLine": start, **({} if end is None else {"endLine": end})}
    return {"ruleId": rule, "message": {"text": message.format(name=name, cc=cc)},
            "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}, "region": region}}]}


def _sarif(driver: str, results: list[dict[str, Any]], version: str = "2.1.0") -> dict[str, Any]:
    return {"version": version, "runs": [{"tool": {"driver": {"name": driver}}, "results": results}]}


PY_SOURCE = """import functools


def plain(x):
    if x:
        return 1
    return 2


@functools.lru_cache(maxsize=None)
def decorated(x):
    return x


async def coro():
    return 1


class C:
    def method(self):
        def nested():
            return 1
        return nested()


TRAILER = [
    plain(0),
]
"""
PY_COVERAGE = {"executed_lines": [1, 4, 5, 6, 10, 11, 12, 15, 19, 20, 21, 22, 23], "missing_lines": [7, 16, 26]}


SOURCE = "".join(f"line {n}\n" for n in range(1, 21))  # 20 lines


@contextlib.contextmanager
def _env(**values: str) -> Iterator[None]:
    with mock.patch.dict(os.environ, values):
        for key in ENV_KEYS:
            if key not in values:
                os.environ.pop(key, None)
        yield


class _RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="factonio-starter-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _write(self.repo, "src/a.py", SOURCE)
        _write(self.repo, "README.md", "x\n")
        _commit_all(self.repo, "base")


class TestCrapCheck(_RepoCase):
    def crap(self, sarif: Any, *extra: str, env: Optional[dict[str, str]] = None) -> tuple[int, Any, str]:
        sarif_path, out = self.tmp / "c.sarif", self.tmp / "report.json"
        sarif_path.write_text(sarif if isinstance(sarif, str) else json.dumps(sarif), encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with _env(**(env or {})), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = crap_check.main(["--complexity", str(sarif_path), "--out", str(out), "--root", str(self.repo),
                                    *extra])
        report = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
        if report is not None:
            out.unlink()
        return code, report, stdout.getvalue() + stderr.getvalue()

    def assert_parses(self, report: dict[str, Any]) -> Any:
        summary = CodeHealthReportParser().parse(json.dumps(report).encode())
        self.assertEqual(summary.metrics["checked_count"], len(report["checked"]))
        self.assertEqual(summary.metrics["violation_count"], len(report["violations"]))
        self.assertEqual((summary.metrics["error_count"], summary.metrics["dry_failed"]), (0, 0))
        return summary

    def test_every_driver_reports_its_complexity_and_function_name(self) -> None:
        names = {"ruff": "alpha", "oxlint": "line 1", "golangci-lint": "alpha", "clippy": "line 1"}
        for driver, name in names.items():
            with self.subTest(driver=driver):
                other = {**_result(driver, "src/a.py", 2, 99), "ruleId": "E501"}
                code, report, out = self.crap(_sarif(driver, [_result(driver, "src/a.py", 1, 4, "alpha"), other]),
                                              "--all")
                self.assertEqual(code, 0, out)
                self.assertEqual(report["checked"], [{"path": "src/a.py", "function": name, "line": 1,
                                                      "complexity": 4, "coverage": None, "crap": 4.0,
                                                      "span_source": "heuristic"}])
                self.assertEqual({k: report[k] for k in ("base", "files", "exempt", "errors", "dry", "ok")},
                                 {"base": None, "files": ["src/a.py"], "exempt": [], "errors": [],
                                  "dry": {"ran": False, "ok": True, "files": 0}, "ok": True})
                self.assertEqual(self.assert_parses(report).metrics["worst_crap"], 4.0)
                self.assertIn("1 function(s) in 1 file(s) checked, 0 violation(s)", out)

    def test_coverage_py_json_weights_crap_by_span_coverage(self) -> None:
        cov = self.tmp / "coverage.json"
        cov.write_text(json.dumps({"files": {
            "src/a.py": {"executed_lines": [2, 3, 12], "missing_lines": [4, 5, 14]},
            str(self.tmp / "elsewhere.py"): {"executed_lines": [1], "missing_lines": []},
        }}), encoding="utf-8")
        sarif = _sarif("ruff", [_result("ruff", "src/a.py", 1, 4, "half", end=6),
                                _result("ruff", f"file://{self.repo}/src/a.py", 10, 3, "tail"),
                                _result("ruff", "src/a.py", 7, 2, "unmeasured_span"),
                                _result("ruff", "README.md", 1, 5, "unmeasured_file")])
        code, report, out = self.crap(sarif, "--coverage-json", str(cov), "--all", "--max-crap", "5")
        self.assertEqual(code, 1, out)
        rows = {e["function"]: (e["line"], e["coverage"], e["crap"]) for e in report["checked"]}
        # half: lines 1-6 -> 2/4; unmeasured_span: 7..9 -> 1.0; tail: 10..EOF (20) -> 1/2; README unmeasured.
        self.assertEqual(rows, {"half": (1, 0.5, 6.0), "unmeasured_span": (7, 1.0, 2.0), "tail": (10, 0.5, 4.12),
                                "unmeasured_file": (1, None, 5.0)})
        self.assertEqual([v["function"] for v in report["violations"]], ["half"])
        self.assertFalse(report["ok"])
        self.assertEqual(self.assert_parses(report).findings[0].path, "src/a.py")

    def test_lcov_coverage_and_paths_outside_the_root_are_ignored(self) -> None:
        lcov = self.tmp / "lcov.info"
        lcov.write_text(f"TN:\nSF:{self.repo}/src/a.py\nDA:1,3\nDA:2,0\nDA:2,1\nDA:3,0\nend_of_record\n"
                        f"SF:{self.tmp}/outside.py\nDA:1,0\nend_of_record\n", encoding="utf-8")
        sarif = _sarif("golangci-lint", [_result("golangci-lint", "src/a.py", 1, 2, "g", end=4),
                                         _result("golangci-lint", "../outside.py", 1, 50, "outside")])
        code, report, out = self.crap(sarif, "--lcov", str(lcov), "--all")
        self.assertEqual(code, 0, out)
        self.assertEqual([(e["function"], e["coverage"]) for e in report["checked"]], [("g", 0.6667)])
        self.assert_parses(report)

    def test_missing_coverage_is_null_but_malformed_coverage_exits_2(self) -> None:
        sarif = _sarif("ruff", [_result("ruff", "src/a.py", 1, 12, "big")])
        code, report, _ = self.crap(sarif, "--coverage-json", str(self.tmp / "nope.json"), "--all")
        self.assertEqual((code, report["checked"][0]["coverage"], report["checked"][0]["crap"]), (1, None, 12.0))
        bad = self.tmp / "bad"
        lcov = (b"this is not an lcov tracefile\n", b"SF:src/a.py\nDA:1,1\n", b"DA:1,1\nSF:src/a.py\nend_of_record\n",
                b"SF:src/a.py\nSF:b.py\nend_of_record\n", b"end_of_record\n", b"", b"TN:\n",
                b"SF:src/a.py\nDA:x,1\nend_of_record\n", b"SF:src/a.py\nDA:0,1\nend_of_record\n",
                b"SF:src/a.py\nDA:1,-1\nend_of_record\n", b"SF:src/a.py\nBOGUS:1\nend_of_record\n",
                b"SF:src/a.py\nend_of_record\nLH:1\n", b"SF:\nend_of_record\n", b"SF:src/a.py\x00\nend_of_record\n",
                b"SF:src/a\xff.py\nend_of_record\n")
        for flag, text in (("--coverage-json", b"{not json"), ("--coverage-json", b'{"files": []}'),
                           ("--coverage-json", b'{"files": {"a.py": {"executed_lines": ["1"], "missing_lines": []}}}'),
                           *(("--lcov", text) for text in lcov)):
            with self.subTest(flag=flag, text=text):
                bad.write_bytes(text)
                code, report, out = self.crap(sarif, flag, str(bad), "--all")
                self.assertEqual((code, report), (2, None))
                self.assertIn("crap_check: error: malformed", out)

    def test_crap_just_above_max_crap_violates_although_it_rounds_to_it(self) -> None:
        cov = self.tmp / "coverage.json"  # CC 10 at 99/100 covered lines: CRAP 10.0001, rounding to 10.0
        cov.write_text(json.dumps({"files": {"src/a.py": {"executed_lines": list(range(1, 100)),
                                                          "missing_lines": [100]}}}), encoding="utf-8")
        sarif = _sarif("ruff", [_result("ruff", "src/a.py", 1, 10, "edge", end=100)])
        code, report, out = self.crap(sarif, "--coverage-json", str(cov), "--all", "--max-crap", "10")
        self.assertEqual((code, report["ok"], len(report["violations"])), (1, False, 1), out)
        self.assertGreater(report["violations"][0]["crap"], 10)
        self.assertEqual(report["checked"], report["violations"])
        self.assertEqual(self.assert_parses(report).metrics["violation_count"], 1)

    def test_malformed_sarif_unknown_driver_and_unmatched_message_exit_2(self) -> None:
        unmatched = _result("ruff", "src/a.py", 1, 3)
        unmatched["message"]["text"] = "too complex"
        cases = {
            "not json": "{",
            "version": _sarif("ruff", [], version="2.0.0"),
            "unknown driver": _sarif("eslint", []),
            "unmatched": _sarif("ruff", [unmatched]),
            "no locations": _sarif("ruff", [{**_result("ruff", "a.py", 1, 3), "locations": []}]),
            "bool line": _sarif("ruff", [_result("ruff", "a.py", True, 3)]),
            "runs": {"version": "2.1.0", "runs": {}},
        }
        for label, sarif in cases.items():
            with self.subTest(label):
                code, report, out = self.crap(sarif, "--all")
                self.assertEqual((code, report), (2, None), out)

    def test_changed_only_scope_covers_touched_spans_and_untracked_files(self) -> None:
        _git(self.repo, "checkout", "-q", "-b", "feature")
        _write(self.repo, "src/a.py", SOURCE.replace("line 12\n", "line twelve\n"))
        _commit_all(self.repo, "touch line 12")
        _write(self.repo, "src/new.py", "def n():\n    pass\n")
        sarif = _sarif("ruff", [_result("ruff", "src/a.py", 1, 3, "head", end=5),
                                _result("ruff", "src/a.py", 10, 3, "touched"),
                                _result("ruff", "src/new.py", 1, 3, "new")])
        expected = {"touched", "new"}
        for extra, env in ((["--base", "main"], {}), ([], {"FACTONIO_BASE_REF": "main"})):
            with self.subTest(extra=extra):
                code, report, _ = self.crap(sarif, *extra, env=env)
                self.assertEqual((code, report["base"]), (0, "main"))
                self.assertEqual({e["function"] for e in report["checked"]}, expected)
                self.assertEqual(report["files"], ["src/a.py", "src/new.py"])
        code, report, _ = self.crap(sarif)  # base HEAD: only the untracked file
        self.assertEqual(({e["function"] for e in report["checked"]}, report["base"]), ({"new"}, "HEAD"))
        code, report, _ = self.crap(sarif, env={"FACTONIO_CHANGED_ONLY": "0"})
        self.assertEqual((len(report["checked"]), report["base"]), (3, None))
        code, report, out = self.crap(sarif, "--base", "no-such-ref")
        self.assertEqual((code, report), (2, None))
        self.assertIn("git merge-base", out)

    def test_max_crap_defaults_from_env_and_rejects_non_finite(self) -> None:
        sarif = _sarif("clippy", [_result("clippy", "src/a.py", 1, 11)])
        self.assertEqual(self.crap(sarif, "--all")[0], 1)
        self.assertEqual(self.crap(sarif, "--all", env={"FACTONIO_MAX_CRAP": "11"})[0], 0)
        for bad in ("nan", "inf", "-1", "x"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as raised:
                self.crap(sarif, "--all", "--max-crap", bad)
            self.assertEqual(raised.exception.code, 2)

    def test_script_runs_standalone_as_a_cli(self) -> None:
        sarif, out = self.tmp / "s.sarif", self.tmp / "o.json"
        _write(self.repo, "src/m.py", PY_SOURCE)
        sarif.write_text(json.dumps(_sarif("ruff", [_result("ruff", "src/a.py", 1, 2),
                                                    _result("ruff", "src/m.py", 4, 2)])), encoding="utf-8")
        proc = subprocess.run([sys.executable, "-I", "-S", str(TEMPLATES / "crap_check.py"), "--complexity",
                               str(sarif), "--out", str(out), "--all"], cwd=self.repo, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        checked = json.loads(out.read_text(encoding="utf-8"))["checked"]
        self.assertEqual([(e["crap"], e["span_source"]) for e in checked], [(2.0, "heuristic"), (2.0, "ast")])

    def py_crap(self, source: str, results: list[tuple[str, int, int, str]]) -> dict[str, tuple[Any, ...]]:
        _write(self.repo, "src/m.py", source)
        cov = self.tmp / "coverage.json"
        cov.write_text(json.dumps({"files": {"src/m.py": PY_COVERAGE}}), encoding="utf-8")
        sarif = _sarif("ruff", [_result("ruff", uri, line, cc, name) for uri, line, cc, name in results])
        code, report, out = self.crap(sarif, "--coverage-json", str(cov), "--all")
        self.assertEqual(code, 1 if report["violations"] else 0, out)
        self.assert_parses(report)
        self.assertTrue(all(v in report["checked"] for v in report["violations"]))
        return {e["function"]: (e["line"], e["coverage"], e["crap"], e["span_source"]) for e in report["checked"]}

    def test_python_ast_spans_end_each_function_at_its_last_line(self) -> None:
        results = [("src/m.py", 4, 10, "plain"), ("src/m.py", 10, 3, "decorated"), ("src/m.py", 15, 3, "coro"),
                   ("src/m.py", 20, 3, "method"), ("src/m.py", 21, 3, "nested")]
        # plain 4..7 -> 3/4; decorated 10..12; coro 15..16 -> 1/2; method 20..23; nested 21..22 (not to EOF 28,
        # whose uncovered module line 26 the heuristic would count).
        self.assertEqual(self.py_crap(PY_SOURCE, results), {
            "plain": (4, 0.75, 11.56, "ast"), "decorated": (10, 1.0, 3.0, "ast"), "coro": (15, 0.5, 4.12, "ast"),
            "method": (20, 1.0, 3.0, "ast"), "nested": (21, 1.0, 3.0, "ast")})
        rows = self.py_crap(PY_SOURCE, [("src/m.py", 11, 3, "decorated_def_line"), ("src/m.py", 25, 3, "blank")])
        self.assertEqual(rows, {"decorated_def_line": (11, 1.0, 3.0, "ast"), "blank": (25, 0.0, 12.0, "heuristic")})
        # A parenthesized multiline decorator spans from its opening "@" (line 4, where coverage.py measures the
        # def; ast puts the decorator on line 5): 4/5 measured lines, not the 3/4 of a span starting at line 5.
        source = "import functools\n\n\n@(\n    functools.lru_cache\n)\ndef target(x):\n    if x:\n        return 1\n" \
                 "    return 2\n"
        rows = self.py_crap(source, [("src/m.py", line, 10, f"at_{line}") for line in (4, 5, 7)])
        self.assertEqual(rows, {f"at_{line}": (line, 0.8, 10.8, "ast") for line in (4, 5, 7)})

    def test_python_spans_fall_back_to_the_heuristic(self) -> None:
        outside = self.tmp / "outside.py"
        outside.write_text(PY_SOURCE, encoding="utf-8")
        (self.repo / "src" / "link.py").symlink_to(outside)
        _write(self.repo, "src/m.txt", PY_SOURCE)
        results = [("src/m.py", 4, 10, "plain"), ("src/m.py", 21, 3, "nested"), ("src/m.txt", 21, 3, "text"),
                   ("src/link.py", 21, 3, "escaping"), ("src/missing.py", 21, 3, "missing")]
        # Unparsable: nested runs 21..EOF and counts the uncovered module line 26.
        broken = self.py_crap(PY_SOURCE.replace("\n\n\ndef plain", "\n\ndef (:\ndef plain", 1), results)
        self.assertEqual(broken, {"plain": (4, 0.8182, 10.6, "heuristic"), "nested": (21, 0.75, 3.14, "heuristic"),
                                  "text": (21, None, 3.0, "heuristic"), "escaping": (21, None, 3.0, "heuristic"),
                                  "missing": (21, None, 3.0, "heuristic")})
        rows = self.py_crap(PY_SOURCE, results)
        self.assertEqual((rows["nested"], rows["text"][3], rows["escaping"][3]),
                         ((21, 1.0, 3.0, "ast"), "heuristic", "heuristic"))
        sarif = _sarif("ruff", [_result("ruff", "src/m.py", 21, 3, "exact", end=28)])
        code, report, _ = self.crap(sarif, "--all")
        self.assertEqual((code, report["checked"][0]["span_source"]), (0, "heuristic"))


_FAKE_TOOLS = """import json, os, sys
args = sys.argv[1:]
tool = os.path.basename(sys.argv[0])
if tool == "python3" and args[:2] != ["-m", "coverage"]:
    os.execv(sys.executable, [sys.executable, *args])
def opt(prefix):
    return next(a.split("=", 1)[1] for a in args if a.startswith(prefix))
def lcov(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = "".join(f"DA:{n},0\\n" for n in range(1, 21))
    open(path, "w").write(f"TN:\\nSF:{os.getcwd()}/{SOURCE}\\n{lines}end_of_record\\n")
if tool == "gotestsum":
    open(args[args.index("--junitfile") + 1], "w").write("<testsuites/>")
    open(opt("-coverprofile="), "w").write("mode: set\\n")
elif tool == "gcov2lcov":
    lcov(opt("-outfile="))
elif tool == "python3" and args[2] == "json":
    doc = {"meta": {"format": 3}, "files": {SOURCE: {"executed_lines": [], "missing_lines": list(range(1, 21))}}}
    json.dump(doc, open(args[args.index("-o") + 1], "w"))
elif tool == "bun":
    lcov(opt("--coverage-dir=") + "/lcov.info")
elif tool == "npx" and "vitest" in args:
    lcov(opt("--coverage.reportsDirectory=") + "/lcov.info")
elif tool == "npx":
    json.dump(SARIF, sys.stdout)
elif tool == "uvx":
    json.dump(SARIF, open(args[args.index("--output-file") + 1], "w"))
elif tool != "python3":
    json.dump(SARIF, open(opt("--output.sarif.path="), "w"))
"""


class TestStarterCoverageHandoffEndToEnd(_RepoCase):
    """Each stack's tests hook then its code-health hook as generated, with fake test / coverage / complexity tools:
    report gating deletes the registered coverage report, the stack-specific copy survives for `crap_check.py`, and
    a missing copy fails closed instead of scoring with `coverage=null`."""

    def run_hook(self, hook: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "FACTONIO_CHANGED_ONLY": "0", "FACTONIO_MAX_CRAP": "10"}
        env.pop("FACTONIO_BASE_REF", None)
        return subprocess.run(["sh", "-c", hook["command"]], cwd=self.repo, env=env, capture_output=True, text=True,
                              timeout=60)

    def assert_handoff(self, driver: str, source: str, hooks: list[dict[str, Any]], planned: dict[str, str],
                       stack: str, copy: str) -> None:
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        sarif = json.dumps(_sarif(driver, [_result(driver, source, 1, 4, "Big", end=20)]))
        fake = bin_dir / "fake.py"
        fake.write_text(f"#!{sys.executable}\nimport json\nSARIF = json.loads({sarif!r})\nSOURCE = {source!r}\n"
                        f"{_FAKE_TOOLS}", encoding="utf-8")
        fake.chmod(0o755)
        for tool in ("gotestsum", "gcov2lcov", "golangci-lint", "python3", "uvx", "npx", "bun"):
            if not (bin_dir / tool).exists():
                (bin_dir / tool).symlink_to(fake)
        _write(self.repo, source, SOURCE)
        for path, text in planned.items():
            _write(self.repo, path, text)
        by = {h["name"]: h for h in hooks}
        out = self.repo / "build" / "factonio"
        tests_report = report_config(by[f"tests-{stack}"])
        assert tests_report is not None
        self.assertIsNone(check_preexisting_report(self.repo, tests_report))
        proc = self.run_hook(by[f"tests-{stack}"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.repo / tests_report.path).is_file())
        self.assertTrue(gate_report(self.repo, tests_report, timed_out=False)["ok"])
        self.assertFalse((self.repo / tests_report.path).exists())
        self.assertTrue((out / copy).is_file())
        proc = self.run_hook(by[f"code-health-{stack}"])
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        health = out / f"code-health-{stack}.json"
        report = json.loads(health.read_text(encoding="utf-8"))
        self.assertEqual([(v["path"], v["line"], v["coverage"], v["crap"]) for v in report["violations"]],
                         [(source, 1, 0.0, 20.0)])
        health.unlink()
        (out / copy).unlink()
        proc = self.run_hook(by[f"code-health-{stack}"])
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertFalse(health.exists())

    def test_go_coverage_survives_tests_go_report_cleanup_and_its_absence_fails_closed(self) -> None:
        texts = {n: (TEMPLATES / n).read_text(encoding="utf-8") for n in hp.GO_STARTERS}
        self.assert_handoff("golangci-lint", "src/a.go", *hp._go_hooks({}, texts), "go", "coverage-go.info")

    def test_python_coverage_survives_tests_python_report_cleanup_and_its_absence_fails_closed(self) -> None:
        planned: dict[str, str] = {}
        texts = {"crap_check.py": (TEMPLATES / "crap_check.py").read_text(encoding="utf-8")}
        hooks = hp._python_starter_hooks({}, planned, texts)
        self.assert_handoff("ruff", "src/a.py", hooks, planned, "python", "coverage-python.json")

    def test_js_coverage_survives_tests_js_report_cleanup_and_its_absence_fails_closed(self) -> None:
        texts = {n: (TEMPLATES / n).read_text(encoding="utf-8") for n in hp.JS_STARTERS}
        for runner, setup in (("vitest", []), ("bun", ["bun install"])):
            with self.subTest(runner=runner):
                hooks, planned = hp._js_hooks({"commands": {"setup": setup}}, {"src/a.ts"}, texts)
                self.assertIn(f"{runner} ", next(h for h in hooks if h["name"] == "tests-js")["command"])
                shutil.rmtree(self.repo / "build", ignore_errors=True)
                self.assert_handoff("oxlint", "src/a.ts", hooks, planned, "js", "coverage-js.info")


class TestCrapCheckPureCore(unittest.TestCase):
    def test_function_spans_use_end_line_else_next_start_else_eof(self) -> None:
        self.assertEqual(crap_check.function_spans([(5, 9), (1, 1), (5, None), (12, 12)], 30),
                         [(5, 9), (1, 4), (5, 11), (12, 30)])
        self.assertEqual(crap_check.function_spans([(40, None)], 10), [(40, 40)])

    def test_hunk_lines_keep_deletion_neighbours(self) -> None:
        diff = "@@ -1 +1 @@\n-a\n+b\n@@ -5,2 +5,0 @@\n@@ -9,0 +8,3 @@\n"
        self.assertEqual(crap_check.hunk_lines(diff), {1, 5, 6, 8, 9, 10})

    def test_path_normalization_is_root_relative_posix(self) -> None:
        roots = ["/r/repo", "/real/repo"]
        self.assertEqual(crap_check.normalize_path("./src/../a.py", roots), "a.py")
        self.assertEqual(crap_check.normalize_path("/real/repo/b/c.py", roots), "b/c.py")
        self.assertIsNone(crap_check.normalize_path("/r/repo", roots))
        self.assertIsNone(crap_check.normalize_path("../x.py", roots))
        self.assertEqual(crap_check.sarif_uri_path("file:///r/repo/a%20b.py"), "/r/repo/a b.py")
        self.assertEqual(crap_check.sarif_uri_path("src/a%2Bb.py"), "src/a+b.py")

    def test_coverage_parsers(self) -> None:
        self.assertEqual(crap_check.lcov_lines("SF:a\nDA:1,0\nDA:1,2\nDA:2,0,abc\nLF:2\nend_of_record\n"),
                         {"a": {1: True, 2: False}})
        tools = ("TN:\r\nSF:a\r\nTN:t\nVER:1\nFN:1,f\nFNDA:1,f\nFNF:1\nFNH:1\nFNL:0,1\nFNA:0,1,f\nDA:1,1\n\n"
                 "BRDA:1,0,0,-\nBRF:1\nBRH:0\nMCDC:1,2,t,0,0,x\nLF:1\nLH:1\nend_of_record\n\nSF:a\nDA:3,0\nend_of_record")
        self.assertEqual(crap_check.lcov_lines(tools), {"a": {1: True, 3: False}})
        for text in ("x\n", "SF:a\nDA:1,1\n", "DA:1,1\n", "SF:a\nSF:b\nend_of_record\n", "", "SF:a\x00\nend_of_record",
                     "SF:a\nend_of_record\nFNF:0\n", "SF:a\nDA:1\nend_of_record\n", "SF:a\nend_of_record\nend_of_record\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "^malformed lcov"):
                crap_check.lcov_lines(text)
        self.assertEqual(crap_check.coverage_py_lines({"files": {"a": {"executed_lines": [1],
                                                                       "missing_lines": [2]}}}),
                         {"a": {1: True, 2: False}})
        self.assertEqual(crap_check.function_coverage((1, 3), {9: False}), 1.0)
        self.assertIsNone(crap_check.function_coverage((1, 3), None))

    def test_python_function_spans_key_def_and_decorator_lines_and_drop_shared_lines(self) -> None:
        source = ("@a\n@b(\n)\nasync def f():\n    pass\nclass C:\n    @c\n    def m(self):\n        def n(): pass\n"
                  "        x = '\\d'\n        return n\n").encode()
        spans = {1: (1, 5), 2: (1, 5), 4: (1, 5), 7: (7, 11), 8: (7, 11), 9: (9, 9)}
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # the invalid escape warns but must not fail the parse
            self.assertEqual(crap_check.python_source_spans(source), spans)
        # Each decorator keys its opening "@" line too, even past comments, "(" and a matmul "@" in the expression.
        source = b"x = 1\n@(  # c\n\n    a @ b\n)\n@ \\\n  (\n  c)\ndef g():\n    pass\n"
        spans = {2: (2, 10), 4: (2, 10), 6: (2, 10), 8: (2, 10), 9: (2, 10)}
        self.assertEqual(crap_check.python_source_spans(source), spans)
        tree = ast.parse(source)
        self.assertEqual(crap_check.python_function_spans(tree), {4: (4, 10), 8: (4, 10), 9: (4, 10)})
        self.assertEqual(crap_check.decorator_at_positions(source), [(2, 0), (4, 6), (6, 0)])
        for bad in (b"(\n", b"\xff\n", b"def f():\n  pass\n pass\n"):
            with self.subTest(bad=bad):
                self.assertEqual(crap_check.decorator_at_positions(bad), [])
        for bad in (b"def (:\n", b"def f():\n    pass\0\n", b"\xff\n", b"(" * 1000 + b")" * 1000):
            with self.subTest(bad=bad[:20]):
                self.assertEqual(crap_check.python_source_spans(bad), {})
        # Valid Python never puts two defs on one line; a tree that does keeps the heuristic for that line.
        shared = ast.Module(body=[*ast.parse("def a():\n    pass\n").body, *ast.parse("def b(): pass\n").body],
                            type_ignores=[])
        self.assertEqual(crap_check.python_function_spans(shared), {})
        results = [{"path": "a.py", "function": f, "start": 1, "end": end, "complexity": 1}
                   for f, end in (("a", None), ("b", 1), ("c", 3))]
        for ast_spans in (None, {"a.py": crap_check.python_function_spans(shared)}):
            report = crap_check.build_report(results, {}, {"a.py": 9}, None, None, 10.0, ast_spans)
            self.assertEqual([e["span_source"] for e in report["checked"]], ["heuristic"] * 3)
        report = crap_check.build_report(results, {"a.py": {1: True, 2: False, 4: False}}, {"a.py": 9}, None, None, 10.0,
                                         {"a.py": {1: (1, 1)}})
        self.assertEqual([(e["coverage"], e["span_source"]) for e in report["checked"]],
                         [(1.0, "ast"), (1.0, "ast"), (0.5, "heuristic")])

    def test_violations_compare_unrounded_crap_and_the_report_never_contradicts_them(self) -> None:
        self.assertEqual(crap_check.shown_crap(4.125, 10), 4.12)
        self.assertEqual(crap_check.shown_crap(10.0001, 10), 10.0001)  # rounds down onto max_crap
        self.assertEqual(crap_check.shown_crap(9.996, 9.996), 9.996)  # rounds up past max_crap
        self.assertEqual((crap_check.shown_crap(10.004, 10), crap_check.shown_crap(10.006, 10)), (10.004, 10.01))
        result = {"path": "a.py", "function": "f", "line": 1, "end": 100, "start": 1, "complexity": 10}
        report = crap_check.build_report([result], {"a.py": {n: n < 100 for n in range(1, 101)}}, {"a.py": 100},
                                         None, None, 10.0)
        self.assertEqual((report["ok"], [v["crap"] for v in report["violations"]]), (False, [crap_check.crap(10, 0.99)]))


class TestBaselineRatchet(_RepoCase):
    BASE = [{"from": "a", "to": "b"}, {"from": "a", "to": "b"}, {"rule": "no-circular"}]

    def setUp(self) -> None:
        super().setUp()
        _write(self.repo, ".factonio/known.json", json.dumps(self.BASE))
        _commit_all(self.repo, "baseline")

    def ratchet(self, live: Any, rel: str = ".factonio/known.json", *extra: str) -> tuple[int, str]:
        if live is not None:
            _write(self.repo, rel, live if isinstance(live, str) else json.dumps(live))
        stdout, stderr = io.StringIO(), io.StringIO()
        with _env(), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = ratchet.main([rel, "--root", str(self.repo), *extra])
        return code, stdout.getvalue() + stderr.getvalue()

    def test_equal_and_shrink_pass_add_and_duplicate_increase_fail(self) -> None:
        reordered = [{"rule": "no-circular"}, {"to": "b", "from": "a"}, {"from": "a", "to": "b"}]
        cases = ((reordered, 0, "ok (3 entries)"), (self.BASE[1:], 0, "ok"), ([], 0, "ok"),
                 ([*self.BASE, {"rule": "new"}], 1, "1 added entry"),
                 ([*self.BASE, self.BASE[0], self.BASE[2]], 1, "2 added entries"))
        for live, code, message in cases:
            with self.subTest(live=live):
                result = self.ratchet(live)
                self.assertEqual(result[0], code, result[1])
                self.assertIn(message, result[1])

    def test_new_baseline_passes_and_base_ref_comes_from_env(self) -> None:
        self.assertEqual(self.ratchet([{"x": 1}], ".factonio/fresh.json")[0], 0)
        _git(self.repo, "checkout", "-q", "-b", "feature")
        _write(self.repo, ".factonio/known.json", json.dumps([*self.BASE, {"rule": "grown"}]))
        _commit_all(self.repo, "grow")
        self.assertEqual(self.ratchet(None)[0], 0)  # vs HEAD: already committed
        self.assertEqual(self.ratchet(None, ".factonio/known.json", "--base", "main")[0], 1)
        stdout = io.StringIO()
        with _env(FACTONIO_BASE_REF="main"), contextlib.redirect_stdout(stdout):
            self.assertEqual(ratchet.main([".factonio/known.json", "--root", str(self.repo)]), 1)

    def test_non_array_unreadable_symlink_and_outside_root_exit_2(self) -> None:
        (self.tmp / "outside.json").write_text("[]", encoding="utf-8")
        (self.repo / ".factonio" / "link.json").symlink_to(self.repo / ".factonio" / "known.json")
        cases = (({"a": 1}, ".factonio/known.json"), ("[NaN]", ".factonio/known.json"),
                 ("[", ".factonio/known.json"), (None, ".factonio/link.json"), (None, "../outside.json"),
                 (None, ".factonio/missing.json"), (None, ".factonio"))
        for live, rel in cases:
            with self.subTest(rel=rel, live=live):
                code, out = self.ratchet(live, rel)
                self.assertEqual(code, 2, out)
                self.assertIn("baseline_ratchet: error:", out)

    def test_non_array_at_base_and_bad_base_ref_exit_2(self) -> None:
        self.assertEqual(self.ratchet(None, ".factonio/known.json", "--base=-x")[0], 2)
        self.assertEqual(self.ratchet(None, ".factonio/known.json", "--base", "nope")[0], 2)
        _write(self.repo, ".factonio/known.json", "{}")
        _commit_all(self.repo, "object")
        self.assertEqual(self.ratchet([])[0], 2)

    def test_ratchet_additions_counts_multiset_growth(self) -> None:
        self.assertEqual(ratchet.ratchet_additions([1, 1, {"a": [1]}], [{"a": [1]}, 1, 1, 1, 2]), 2)
        self.assertEqual(ratchet.ratchet_additions([{"b": 1, "a": 2}], [{"a": 2, "b": 1}]), 0)


flag_check = _load("flag_audit_check")
REGISTRY_V1 = {"schema_version": 1, "flags": [
    {"key": "new-ui", "status": "active", "owner": "web", "default": False, "description": "d"},
    {"key": "old", "status": "permanent", "owner": "core", "default": "x", "expires_at": "2026-01-01"},
    {"key": "beta", "status": "stale", "default": None},
], "lookup_patterns": [r"isEnabled\(\"([^\"]+)\""]}
def _attr(key: str, **value: Any) -> dict[str, Any]:
    return {"key": key, "value": value}


def _evaluation(key: Any = None, value: Optional[dict[str, Any]] = None, variant: Any = None,
                **extra: dict[str, Any]) -> list[dict[str, Any]]:
    """The OTLP ``attributes`` of one ``feature_flag.evaluation`` (``None`` arguments omitted)."""
    attrs = [] if key is None else [_attr("feature_flag.key", stringValue=key)]
    attrs += [] if value is None else [{"key": "feature_flag.result.value", "value": value}]
    attrs += [] if variant is None else [_attr("feature_flag.result.variant", stringValue=variant)]
    return attrs + [{"key": k, "value": v} for k, v in extra.items()]


def _otlp_logs(*records: dict[str, Any]) -> dict[str, Any]:
    return {"resourceLogs": [{"scopeLogs": [{"logRecords": list(records)}]}]}


def _otlp_spans(*spans: dict[str, Any]) -> dict[str, Any]:
    return {"resourceSpans": [{"scopeSpans": [{"spans": list(spans)}]}]}


EVAL = "feature_flag.evaluation"


LOOKUPS = {
    "src/app.py": ('c.get_boolean_value("new-ui", False)\nc.get_string_value_details(\'old\', "x")\n'
                   'c.get_integer_value("py-ghost", 1)\nc.get_float_value_details("beta", 1.0)\n'
                   'c.get_object_value("old", {})\n'),
    "web/a.tsx": ('client.getBooleanValue("new-ui", false)\nclient.getStringValueDetails(`js-tpl`, "")\n'
                  'useNumberFlagValue(\'js-hook\', 1)\nconst f = useFlag("js-flag")\nuseObjectFlagValue("old", {})\n'),
    "web/b.cjs": 'c.getNumberValue("js-cjs", 0)\nc.getObjectValueDetails("old", {})\n',
    "cmd/main.go": ('v, _ := c.BooleanValue(context.Background(), "go-a", false, ec)\n'
                    'c.IntValueDetails(ctx, `go-b`, 1, ec)\nc.FloatValue(ctx, "new-ui", 1, ec)\n'),
    "src/lib.rs": 'c.get_bool_value("rs-a", None, None)\nc.get_struct_value_details("new-ui", None, None)\n',
    "src/custom.py": 'isEnabled("old")\nisEnabled("custom-ghost")\n',
}


class TestFlagAuditCheck(_RepoCase):
    """`.factonio/flag_audit_check.py`: registry formats, Top-4 lookups, test markers, deterministic atomic report."""

    def audit(self, registry: Any = None, *extra: str, env: Optional[dict[str, str]] = None,
              rel: str = ".factonio/flags.json") -> tuple[int, Optional[dict[str, Any]], str]:
        if registry is not None:
            _write(self.repo, rel, registry if isinstance(registry, str) else json.dumps(registry))
        out = self.repo / "build" / "factonio" / "flag-audit.json"
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stderr(stderr):
            if env is None:
                os.environ.pop("SOURCE_DATE_EPOCH", None)
            code = flag_check.main(["--root", str(self.repo), *extra])
        report = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
        return code, report, stderr.getvalue()

    def test_lookups_in_every_stack_and_custom_patterns_with_test_markers(self) -> None:
        for rel, text in LOOKUPS.items():
            _write(self.repo, rel, text)
        _write(self.repo, "tests/test_app.py", 'c.get_boolean_value("new-ui")\n# factonio-flag: new-ui=on\n'
                                               "# factonio-flag: new-ui=off\n# factonio-flag: old=on\n")
        _write(self.repo, "web/x.spec.ts", '// factonio-flag: beta=off\nuseFlag("spec-ghost")\n')
        _write(self.repo, "src/notes.py", "# factonio-flag: old=off (not a test file)\n")
        code, report, err = self.audit(REGISTRY_V1, "--as-of", "2026-12-10")
        self.assertEqual((code, err), (0, ""))
        assert report is not None
        self.maxDiff = None
        self.assertEqual(report["flags"], [
            {"key": "beta", "status": "stale", "references_count": 1, "has_default": False, "tested_on": False,
             "tested_off": True},
            {"key": "new-ui", "status": "active", "owner": "web", "references_count": 4, "has_default": True,
             "tested_on": True, "tested_off": True},
            {"key": "old", "status": "permanent", "owner": "core", "expires_at": "2026-01-01", "references_count": 5,
             "has_default": True, "tested_on": True, "tested_off": False}])
        self.assertEqual(report["undeclared_references"], [
            {"key": k, "file": f, "line": n} for k, f, n in (
                ("custom-ghost", "src/custom.py", 2), ("go-a", "cmd/main.go", 1), ("go-b", "cmd/main.go", 2),
                ("js-cjs", "web/b.cjs", 1), ("js-flag", "web/a.tsx", 4), ("js-hook", "web/a.tsx", 3),
                ("js-tpl", "web/a.tsx", 2), ("py-ghost", "src/app.py", 3), ("rs-a", "src/lib.rs", 1),
                ("spec-ghost", "web/x.spec.ts", 2))])
        self.assertEqual((report["schema_version"], report["as_of"]), (1, "2026-12-10"))
        self.assertEqual(report["dynamic_references"], [])
        summary = FlagAuditReportParser().parse(json.dumps(report).encode())
        self.assertEqual(dict(summary.metrics), {"flag_count": 3, "undeclared": 10, "stale": 2, "missing_owner": 1,
                                                 "missing_default": 1, "untested_branches": 1, "dynamic": 0,
                                                 "unreferenced": 0})

    def test_builtin_lookups_are_per_stack_and_need_a_literal_key(self) -> None:
        _write(self.repo, "a.py", 'c.getBooleanValue("js-in-py")\nc.get_bool_value("rs-in-py")\n'
                                  "c.get_boolean_value(KEY)\nc.get_boolean_value(f\"x{y}\")\n")
        _write(self.repo, "a.go", 'c.get_boolean_value("py-in-go")\nc.BooleanValue("no-ctx")\n')
        _write(self.repo, "a.rs", 'c.get_boolean_value("py-in-rs")\n')
        _write(self.repo, "a.md", 'c.get_boolean_value("md")\n')
        _write(self.repo, "a.js", 'c.get_boolean_value("py-in-js")\nusestringFlagValue("bad-case")\n')
        code, report, _ = self.audit({"schema_version": 1, "flags": []}, "--as-of", "2026-12-10")
        self.assertEqual((code, report and report["undeclared_references"]), (0, []))
        assert report is not None
        self.assertEqual(report["dynamic_references"], [{"file": "a.py", "line": 3, "expression": "KEY"},
                                                        {"file": "a.py", "line": 4, "expression": 'f"x{y}"'}])

    def test_scan_scope_skips_ignored_vendored_symlinked_oversized_and_other_files(self) -> None:
        lookup = 'c.get_boolean_value("{}")\n'
        for rel in ("node_modules/m.py", "vendor/v.py", "target/t.rs", "dist/d.js", "build/b.py", ".venv/x.py",
                    "venv/x.py", "__pycache__/x.py", "src/vendor/deep.py", "ignored.py", "a.txt"):
            _write(self.repo, rel, lookup.format(rel))
        _write(self.repo, ".gitignore", "ignored.py\n")
        _write(self.repo, "big.py", lookup.format("big") + "#" * (flag_check.MAX_FILE_BYTES + 1))
        _write(self.repo, "edge.py", lookup.format("edge").ljust(flag_check.MAX_FILE_BYTES, "#"))
        _write(self.repo, "tracked.py", lookup.format("tracked"))
        _write(self.repo, "untracked.mts", 'c.getBooleanValue("untracked")\n')
        _commit_all(self.repo, "sources")
        (self.repo / "link.py").symlink_to(self.repo / "tracked.py")
        os.mkfifo(self.repo / "fifo.py")
        code, report, err = self.audit({"schema_version": 1, "flags": []}, "--as-of", "2026-12-10")
        self.assertEqual((code, err), (0, ""))
        assert report is not None
        self.assertEqual([r["key"] for r in report["undeclared_references"]], ["edge", "tracked", "untracked"])
        shutil.rmtree(self.repo / ".git")  # outside git: a directory walk with the same skips (and no .gitignore)
        code, report, _ = self.audit(None, "--as-of", "2026-12-10")
        assert report is not None
        self.assertEqual([r["key"] for r in report["undeclared_references"]],
                         ["edge", "ignored.py", "tracked", "untracked"])

    def test_interpolated_js_templates_are_no_keys_but_static_templates_and_quotes_are(self) -> None:
        _write(self.repo, "web/t.ts", "client.getBooleanValue(`flag-${user.id}`, false)\nuseFlag(`flag-${env}`)\n"
                                      "useBooleanFlagValue(`flag-${env}`, false)\nclient.getBooleanValue(`flag-fixed`)\n"
                                      'useFlag("dq-${x}")\nuseFlag(\'sq-${x}\')\n')
        _write(self.repo, "cmd/t.go", "c.BooleanValue(ctx, `go-${raw}`, false, ec)\n")
        code, report, _ = self.audit({"schema_version": 1, "flags": []}, "--as-of", "2026-12-10")
        self.assertEqual((code, report and [(r["key"], r["file"], r["line"]) for r in report["undeclared_references"]]),
                         (0, [("dq-${x}", "web/t.ts", 5), ("flag-fixed", "web/t.ts", 4), ("go-${raw}", "cmd/t.go", 1),
                              ("sq-${x}", "web/t.ts", 6)]))
        assert report is not None
        self.assertEqual(report["dynamic_references"], [
            {"file": "web/t.ts", "line": n, "expression": e}
            for n, e in ((1, "`flag-${user.id}`"), (2, "`flag-${env}`"), (3, "`flag-${env}`"))])

    def test_python_constants_resolve_and_js_go_rust_identifier_keys_fail_closed(self) -> None:
        _write(self.repo, "src/app.py", 'NEW_UI = "new-ui"\nGHOST: str = \'py-ghost\'\n'
                                        "def f(c):\n    c.get_boolean_value(NEW_UI, False)\n"
                                        "    c.get_string_value_details(\n        GHOST, '')\n    c.get_integer_value(\"old\", 1)\n")
        _write(self.repo, "web/a.tsx", 'const BETA = "beta";\nuseFlag(BETA);\nc.getBooleanValue("new-ui", false)\n')
        _write(self.repo, "cmd/main.go", 'package main\n\nconst GoFlag = "go-flag"\n\nfunc f() {\n'
                                         '\tc.BooleanValue(ctx, GoFlag, false, ec)\n\tc.StringValue(ctx, "old", "", ec)\n}\n')
        _write(self.repo, "src/lib.rs", 'const RS_FLAG: &str = "rs-flag";\n'
                                        'fn f() { c.get_bool_value(RS_FLAG, None, None); c.get_int_value("new-ui", None, None); }\n')
        _write(self.repo, "tests/test_app.py", 'K = "new-ui"\nU = "test-ghost"\nc.get_boolean_value(K)\n'
                                               "c.get_boolean_value(U)\nc.get_boolean_value(cfg.k)\n")
        code, report, err = self.audit(REGISTRY_V1, "--as-of", "2026-12-10")
        self.assertEqual((code, err), (0, ""))
        assert report is not None
        self.assertEqual({f["key"]: f["references_count"] for f in report["flags"]}, {"beta": 0, "new-ui": 3, "old": 2})
        self.assertEqual([(r["key"], r["file"], r["line"]) for r in report["undeclared_references"]], [
            ("py-ghost", "src/app.py", 6), ("test-ghost", "tests/test_app.py", 4)])
        self.assertEqual([(r["file"], r["line"], r["expression"]) for r in report["dynamic_references"]], [
            ("cmd/main.go", 6, "GoFlag"), ("src/lib.rs", 2, "RS_FLAG"), ("web/a.tsx", 2, "BETA")])

    def test_ambiguous_reassigned_non_literal_or_unbound_names_stay_unresolved(self) -> None:
        files = {
            "a.py": ('TWICE = "a"\nTWICE = "b"\nARG = "a"\ndef g(ARG): pass\nIMP = "a"\nimport os as IMP\n'
                     'ESC = "a\\x41"\nFSTR = f"a"\nCAT = "a" "b"\nBLANK = " "\nNUM = 1\nCHAIN = OTHER = "a"\n'
                     'TRI = """a"""\nLOOP = "a"\nfor LOOP in []: pass\n'
                     + "".join(f"c.get_boolean_value({n})\n" for n in (
                         "TWICE", "ARG", "IMP", "ESC", "FSTR", "CAT", "BLANK", "NUM", "CHAIN", "TRI", "LOOP", "NOPE"))),
            "a.ts": ('const D = "a"\nfunction D() {}\nlet R = "a"\nR += "b"\nlet P = "a"\nP++\nconst Q = \'a"b\'\n'
                     'const S = "a" + x\nconst I = `a-${x}`\nlet E = "a"\n--E\n'
                     + "".join(f"useFlag({n})\n" for n in ("D", "R", "P", "Q", "S", "I", "E", "NOPE"))),
            "a.go": ('package main\nconst GV = "a"\nvar GV = 1\nconst GS = "a"\nfunc f() {\n\tx, GS := 1, 2\n'
                     '\tc.BooleanValue(ctx, GV, false, ec)\n\tc.BooleanValue(ctx, GS, false, ec)\n}\n'),
            "a.rs": ('const RL: &str = "a";\nconst RN: i32 = 1;\nfn f() { let mut RL = "b";\n'
                     "c.get_bool_value(RL, None, None); c.get_bool_value(RN, None, None); }\n"),
        }
        for rel, text in files.items():
            _write(self.repo, rel, text)
        code, report, _ = self.audit({"schema_version": 1, "flags": []}, "--as-of", "2026-12-10")
        assert report is not None
        self.assertEqual((code, report["undeclared_references"]), (0, []))
        self.assertEqual([(r["file"], r["expression"]) for r in report["dynamic_references"]], [
            ("a.go", "GV"), ("a.go", "GS"), *(("a.py", n) for n in sorted(
                ("TWICE", "ARG", "IMP", "ESC", "FSTR", "CAT", "BLANK", "NUM", "CHAIN", "TRI", "LOOP", "NOPE"),
                key=lambda n: files["a.py"].index(f"value({n})"))),
            ("a.rs", "RL"), ("a.rs", "RN"), *(("a.ts", n) for n in ("D", "R", "P", "Q", "S", "I", "E", "NOPE"))])

    def test_dynamic_references_list_non_literal_key_arguments_of_non_test_files_sorted(self) -> None:
        long = "x" * 130
        _write(self.repo, "src/b.py", "c.get_boolean_value(cfg.KEY, False)\nc.get_boolean_value(key=K)\n"
                                      "c.get_boolean_value()\nc.get_boolean_value(  )\n"
                                      f"c.get_string_value(prefix  +\tname(a, [b, c]), d)\nc.get_float_value({long})\n"
                                      "c.get_object_value(\n    keys[0]\n)\n")
        _write(self.repo, "src/a.go", "c.BooleanValue(ctx, flags.Key(), false, ec)\nc.BooleanValue(ctx)\n")
        _write(self.repo, "web/a.js", 'useFlag(`flag-${x}`)\nuseFlag("lit" + x)\nuseFlag(useFlag)\nuseFlag()\n')
        _write(self.repo, "src/c.rs", "c.get_bool_value(&key, None, None);\n")
        for rel in ("tests/a.py", "web/a.test.js", "src/a_test.go"):
            _write(self.repo, rel, "c.get_boolean_value(cfg.KEY)\nuseFlag(cfg.KEY)\nc.BooleanValue(ctx, cfg.KEY)\n")
        code, report, _ = self.audit({"schema_version": 1, "flags": []}, "--as-of", "2026-12-10")
        assert report is not None
        self.assertEqual((code, report["undeclared_references"]), (0, []))
        self.assertEqual([(r["file"], r["line"], r["expression"]) for r in report["dynamic_references"]], [
            ("src/a.go", 1, "flags.Key()"),
            ("src/b.py", 1, "cfg.KEY"), ("src/b.py", 2, "key=K"), ("src/b.py", 5, "prefix + name(a, [b, c])"),
            ("src/b.py", 6, "x" * 120), ("src/b.py", 8, "keys[0]"), ("src/c.rs", 1, "&key"),
            ("web/a.js", 1, "`flag-${x}`"), ("web/a.js", 2, '"lit" + x'), ("web/a.js", 3, "useFlag")])
        self.assertEqual(sorted(report), ["as_of", "dynamic_references", "flags", "schema_version",
                                          "undeclared_references"])
        FlagAuditReportParser().parse(json.dumps(report).encode())

    def test_key_argument_and_constant_table_pure_core(self) -> None:
        arg = flag_check.key_argument
        self.assertEqual([arg(t, 0) for t in ("a, b)", "f(a, b), c", "{a: (1, 2)}[k])", "a\nb", "a\0b", "a;b", "a]",
                                              "x[1)", "  a \t b  ", "", ")", "f(\na\n, b)", "{a;\0b}")],
                         ["a", "f(a, b)", "{a: (1, 2)}[k]", "a b", "a", "a", "a", "x[1)", "a b", "", "", "f( a , b)",
                          "{a;"])
        self.assertEqual((arg("x" * 5000, 0), arg("ab" * 3000, 2)), ("x" * 4096, "ab" * 2048))
        self.assertEqual([flag_check.plain_literal(r) for r in ('"k"', "'k'", "`k`", "`a-${x}`", '" "', '"a\\b"',
                                                                 '"a\'b"', '"a\0"', "k", '"k\'', '""')],
                         ["k", "k", "k", None, None, None, None, None, None, None, None])
        py = ('A = "a"\nB: str = "b"\nC = "c"\ndel C\nD = "d"\nclass D: pass\nE = "e"\n'
              "def f(*E): global G; nonlocal_ = 1\nG = 'g'\nH = 'h'\n[H for H in ()]\nI = 'i'\n(I := 1)\n"
              "J = 'j'\ntry: pass\nexcept Exception as J: pass\nK = 'k'\nwith x as K: pass\nL = 'l'\n"
              "match v:\n    case {**L}: pass\nM = 'm'\nfrom x import y as M\nN = 'n'\nimport N.sub\n"
              "O = 'o'\ndef O(): pass\nP = 'p'\nlambda P: 1\nQ = 'q'\ndef h():\n    nonlocal Q\n")
        self.assertEqual(flag_check.constant_table(py, "python"), {"A": "a", "B": "b"})
        self.assertEqual(flag_check.constant_table("A = 'a'\nX = (\n", "python"), {})
        self.assertEqual(flag_check.constant_table('ÉTAT = "é"\r\n\x0cB = "b"\rS = ("s"\n)\nM = ("m"\n "n")\nN = 1\n'
                                                   'T = None\nU = b"u"\n', "python"), {"ÉTAT": "é", "B": "b", "S": "s"})
        self.assertEqual(flag_check.constant_table("A = 'a'\0\n", "python"), {})
        self.assertEqual(flag_check.constant_table('A = "a"\n', "other"), {})
        with mock.patch.object(flag_check.ast, "parse", side_effect=RecursionError):
            self.assertEqual(flag_check.constant_table('A = "a"\n', "python"), {})
        for stack, text in (("js_ts", 'const BETA = "beta"\n'), ("go", 'const GoFlag = "go-flag"\n'),
                            ("rust", 'const RS_FLAG: &str = "rs-flag";\n')):
            self.assertEqual(flag_check.constant_table(text, stack), {}, stack)
        warned = 'A = "a\\d"\nB = "b"\nc.get_boolean_value(B)\n'
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(flag_check.resolve_arguments(warned, ".py"), ([("b", 3)], []))
        self.assertEqual(err.getvalue(), "")

    def test_long_arguments_classify_on_full_text_and_truncate_only_the_reported_expression(self) -> None:
        p = "K" * 120
        _write(self.repo, "a.py", f'{p} = "old"\n{p}X = "new-ui"\nc.get_boolean_value({p}X)\n'
                                  f"c.get_boolean_value({p} + suffix)\n")
        _write(self.repo, "a.js", 'useFlag(`flag,${x}`)\nuseFlag(`flag)${x}`)\nuseFlag(`${"' + "x" * 125 + '"}${x}`)\n'
                                  'useFlag("a,b)c")\nuseFlag(\'it\\\'s\', x)\n')
        _write(self.repo, "b.py", 'c.get_boolean_value("new-ui" + "-x", False)\nc.get_boolean_value("old" "x")\n')
        _write(self.repo, "c.py", 'ÉTAT = "new-ui"\nc.get_boolean_value(ÉTAT, False)\nc.get_boolean_value(\n    "new-"\n'
                                  '    "ui", False)\nc.get_boolean_value(build_key(\n    suffix), False)\n')
        code, report, _ = self.audit(REGISTRY_V1, "--as-of", "2026-12-10")
        assert report is not None
        self.assertEqual({f["key"]: f["references_count"] for f in report["flags"]}, {"beta": 0, "new-ui": 2, "old": 0})
        self.assertEqual((code, [(r["key"], r["file"]) for r in report["undeclared_references"]]), (0, [("a,b)c", "a.js")]))
        self.assertEqual([(r["file"], r["line"], r["expression"]) for r in report["dynamic_references"]], [
            ("a.js", 1, "`flag,${x}`"), ("a.js", 2, "`flag)${x}`"), ("a.js", 3, ('`${"' + "x" * 125)[:120]),
            ("a.js", 5, "'it\\'s'"), ("a.py", 4, p), ("b.py", 1, '"new-ui" + "-x"'), ("b.py", 2, '"old" "x"'),
            ("c.py", 4, '"new-" "ui"'), ("c.py", 6, "build_key( suffix)")])

    def test_nfkc_python_names_resolve_and_unsupported_literals_are_dynamic(self) -> None:
        _write(self.repo, "a.py", '\u212aEY = "new-ui"\nc.get_boolean_value(\u212aEY, False)\n')
        _write(self.repo, "b.py", 'KEY = "a"\n\u212aEY = "b"\nc.get_boolean_value(KEY)\nc.get_boolean_value(\u212aEY)\n')
        _write(self.repo, "c.js", 'useFlag("new\\x2dui")\nuseFlag(`new\nui`)\n')
        code, report, _ = self.audit(REGISTRY_V1, "--as-of", "2026-12-10")
        assert report is not None
        self.assertEqual((code, report["undeclared_references"]), (0, []))
        self.assertEqual({f["key"]: f["references_count"] for f in report["flags"]}, {"beta": 0, "new-ui": 1, "old": 0})
        self.assertEqual([(r["file"], r["line"], r["expression"]) for r in report["dynamic_references"]], [
            ("b.py", 3, "KEY"), ("b.py", 4, "\u212aEY"), ("c.js", 1, '"new\\x2dui"'), ("c.js", 2, "`new ui`")])

    def test_comments_never_break_literal_keys_or_python_constants(self) -> None:
        self.assertEqual(flag_check.blank_comments('a = "#x" # c\nb\n', "python"), 'a = "#x"    \nb\n')
        self.assertEqual(flag_check.blank_comments("x /* a\nb */ y", "rust"), "x     \n     y")
        self.assertEqual(flag_check.blank_comments("// c\n", "other"), "// c\n")
        self.assertEqual(flag_check.blank_comments("f('a;b', `x\ny`) // c", "js_ts"), "f('a;b', `x\ny`)     ")
        _write(self.repo, "c.ts", 'useFlag("old" /* key */, false)\nuseFlag("old" + x)\nuseFlag("new-ui" + "-x")\n'
                                  '// useFlag("new-ui")\nuseFlag(/* key */ "new-ui", false)\nconst KEY = "new-ui"\n'
                                  "useFlag(/* a */ KEY /* b */, false)\n")
        _write(self.repo, "c.py", 'c.get_boolean_value("old" # key\n, False)\nc.get_boolean_value(\n  # key\n'
                                  '  "new-ui", False)\nKEY = "beta"  # k\nc.get_boolean_value(KEY  # k\n)\n')
        _write(self.repo, "a.go", 'package a\n// const KEY = "old"\nfunc f() { c.BooleanValue(ctx, KEY, false, ec) }\n')
        _write(self.repo, "a.rs", '/* const KEY: &str = "old"; */\nfn f() { c.get_bool_value(KEY, None, None); }\n')
        code, report, _ = self.audit(REGISTRY_V1, "--as-of", "2026-12-10")
        assert report is not None
        self.assertEqual((code, report["undeclared_references"]), (0, []))
        self.assertEqual({f["key"]: f["references_count"] for f in report["flags"]}, {"beta": 1, "new-ui": 3, "old": 2})
        self.assertEqual([(r["file"], r["line"], r["expression"]) for r in report["dynamic_references"]], [
            ("a.go", 3, "KEY"), ("a.rs", 2, "KEY"), ("c.ts", 2, '"old" + x'), ("c.ts", 3, '"new-ui" + "-x"'),
            ("c.ts", 7, "KEY")])

    def test_symlinked_parent_directories_are_never_followed(self) -> None:
        lookup = 'c.get_boolean_value("{}")\n'
        _write(self.repo, "src/app.py", lookup.format("inside"))
        _write(self.repo, "pkg/sub/deep.py", lookup.format("deep"))
        _commit_all(self.repo, "sources")
        outside = self.tmp / "outside"
        _write(outside, "app.py", lookup.format("outside-only"))
        shutil.rmtree(self.repo / "src")
        (self.repo / "src").symlink_to(outside, target_is_directory=True)  # src/app.py stays in the git index
        code, report, err = self.audit({"schema_version": 1, "flags": []}, "--as-of", "2026-12-10")
        self.assertEqual((code, err, report and [r["key"] for r in report["undeclared_references"]]), (0, "", ["deep"]))
        root_fd = os.open(self.repo, os.O_RDONLY)
        self.addCleanup(os.close, root_fd)
        self.assertEqual([flag_check._read_beneath(root_fd, rel) for rel in ("pkg/../pkg/sub/deep.py", "src/app.py")],
                         [None, None])
        self.assertEqual(flag_check._read_beneath(root_fd, "pkg/sub/deep.py"), lookup.format("deep").encode())

    def test_report_is_byte_identical_and_read_only_towards_git(self) -> None:
        for rel, text in LOOKUPS.items():
            _write(self.repo, rel, text)
        _write(self.repo, ".factonio/flags.json", json.dumps(REGISTRY_V1))
        _commit_all(self.repo, "flags")
        git_dir = self.repo / ".git"
        before = {p: p.stat().st_mtime_ns for p in git_dir.rglob("*") if p.is_file()}
        outputs = []
        for _ in range(2):
            code, _, _ = self.audit(None, "--as-of", "2026-12-10")
            outputs.append((self.repo / "build/factonio/flag-audit.json").read_bytes())
        self.assertEqual((code, outputs[0]), (0, outputs[1]))
        self.assertEqual({p: p.stat().st_mtime_ns for p in git_dir.rglob("*") if p.is_file()}, before)
        self.assertEqual(sorted(p.name for p in (self.repo / "build/factonio").iterdir()), ["flag-audit.json"])
        self.assertEqual(outputs[0].decode(), flag_check.render_report(json.loads(outputs[0])))

    def test_as_of_comes_from_flag_then_source_date_epoch_then_utc_today(self) -> None:
        reg = {"schema_version": 1, "flags": []}
        self.assertEqual(self.audit(reg, "--as-of", "2026-02-28", env={"SOURCE_DATE_EPOCH": "0"})[1]["as_of"],
                         "2026-02-28")
        self.assertEqual(self.audit(reg, env={"SOURCE_DATE_EPOCH": "1796889600"})[1]["as_of"], "2026-12-10")
        self.assertEqual(self.audit(reg, env={"SOURCE_DATE_EPOCH": "86399"})[1]["as_of"], "1970-01-01")
        today = datetime.datetime.now(datetime.timezone.utc).date()
        self.assertIn(self.audit(reg)[1]["as_of"], {today.isoformat(), (today + datetime.timedelta(1)).isoformat()})
        for env, extra in (({}, ("--as-of", "2026-02-30")), ({}, ("--as-of", "20261210")),
                           ({"SOURCE_DATE_EPOCH": "-1"}, ()), ({"SOURCE_DATE_EPOCH": "1.5"}, ()),
                           ({"SOURCE_DATE_EPOCH": ""}, ()), ({"SOURCE_DATE_EPOCH": "9" * 12}, ())):
            with self.subTest(env=env, extra=extra):
                (self.repo / "build/factonio/flag-audit.json").unlink(missing_ok=True)
                code, report, err = self.audit(reg, *extra, env=env)
                self.assertEqual((code, report), (2, None))
                self.assertTrue(err.startswith("flag_audit_check: "), err)

    def test_invalid_registries_exit_2_and_write_nothing(self) -> None:
        flag = {"key": "a", "status": "active"}
        cases = {
            "wrong schema_version": {"schema_version": 2, "flags": []},
            "bool schema_version": {"schema_version": True, "flags": []},
            "string schema_version": {"schema_version": "1", "flags": []},
            "missing schema_version": {"flags": []},
            "flags not a list": {"schema_version": 1, "flags": {}},
            "flag not an object": {"schema_version": 1, "flags": ["a"]},
            "duplicate key": {"schema_version": 1, "flags": [flag, flag]},
            "invalid key": {"schema_version": 1, "flags": [{**flag, "key": "-a"}]},
            "blank key": {"schema_version": 1, "flags": [{**flag, "key": " "}]},
            "long key": {"schema_version": 1, "flags": [{**flag, "key": "a" * 129}]},
            "unknown status": {"schema_version": 1, "flags": [{**flag, "status": "on"}]},
            "missing status": {"schema_version": 1, "flags": [{"key": "a"}]},
            "bad date": {"schema_version": 1, "flags": [{**flag, "expires_at": "2026-02-30"}]},
            "compact date": {"schema_version": 1, "flags": [{**flag, "expires_at": "20260101"}]},
            "null date": {"schema_version": 1, "flags": [{**flag, "expires_at": None}]},
            "owner not a string": {"schema_version": 1, "flags": [{**flag, "owner": 7}]},
            "owner with NUL": {"schema_version": 1, "flags": [{**flag, "owner": "a\0"}]},
            "description not a string": {"schema_version": 1, "flags": [{**flag, "description": []}]},
            "patterns not a list": {"schema_version": 1, "flags": [], "lookup_patterns": "x(y)"},
            "invalid regex": {"schema_version": 1, "flags": [], "lookup_patterns": ["x(("]},
            "no group": {"schema_version": 1, "flags": [], "lookup_patterns": ["xy"]},
            "two groups": {"schema_version": 1, "flags": [], "lookup_patterns": ["(x)(y)"]},
            "pattern not a string": {"schema_version": 1, "flags": [], "lookup_patterns": [1]},
            "empty pattern": {"schema_version": 1, "flags": [], "lookup_patterns": [""]},
            "long pattern": {"schema_version": 1, "flags": [], "lookup_patterns": ["(x)" + "y" * 510]},
            "too many patterns": {"schema_version": 1, "flags": [], "lookup_patterns": ["(x)"] * 33},
            "not an object": [],
            "not JSON": "{",
            "NaN": '{"schema_version": 1, "flags": [], "x": NaN}',
            "duplicate JSON key": '{"schema_version": 1, "flags": [], "flags": []}',
            "empty foreign flags": {"flags": {}},
            "mixed foreign entries": {"flags": {"a": {"flagType": "boolean", "defaultValue": True},
                                                "b": {"state": "ENABLED", "variants": {}, "defaultVariant": "on"}}},
            "unknown flagType": {"flags": {"a": {"flagType": "bool", "defaultValue": True}}},
            "blank foreign key": {"flags": {" ": {"flagType": "boolean", "defaultValue": True}}},
            "foreign bad date": {"flags": {"a": {"flagType": "boolean", "defaultValue": True, "expires_at": "x"}}},
        }
        for label, registry in cases.items():
            with self.subTest(label):
                code, report, err = self.audit(registry)
                self.assertEqual((code, report), (2, None))
                self.assertTrue(err.startswith("flag_audit_check: "), err)
        for label, mutate in (("missing", lambda p: p.unlink()), ("symlink", lambda p: (
                p.rename(p.with_name("real.json")), p.symlink_to(p.with_name("real.json")))),
                              ("oversized", lambda p: p.write_text(" " * (flag_check.MAX_FILE_BYTES + 1))),
                              ("invalid UTF-8", lambda p: p.write_bytes(b'{"flags": "\xff"}'))):
            with self.subTest(label):
                path = self.repo / ".factonio" / "flags.json"
                shutil.rmtree(path.parent, ignore_errors=True)
                _write(self.repo, ".factonio/flags.json", '{"schema_version": 1, "flags": []}')
                mutate(path)
                self.assertEqual(self.audit()[:2], (2, None))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            flag_check.main(["--root", str(self.repo), "--bogus"])
        self.assertEqual(exc.exception.code, 2)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(flag_check.main(["--root", str(self.repo / "missing")]), 2)
        self.assertIn("is not a directory", err.getvalue())

    def test_openfeature_cli_and_flagd_registries_via_registry_flag(self) -> None:
        _write(self.repo, "a.py", 'c.get_boolean_value("on")\nc.get_object_value("nul")\nc.get_string_value("x")\n')
        openfeature = {"$schema": "https://example/flag-manifest.json", "flags": {
            "on": {"flagType": "boolean", "defaultValue": False, "description": "d"},
            "nul": {"flagType": "object", "defaultValue": None, "owner": "team", "expires_at": "2026-01-01"}}}
        flagd = {"$schema": "https://flagd.dev/schema/v0/flags.json", "$evaluators": {}, "flags": {
            "on": {"state": "ENABLED", "variants": {"a": True, "b": False}, "defaultVariant": "b"},
            "nul": {"state": "DISABLED", "variants": {"a": None}, "defaultVariant": "a"},
            "lost": {"state": "ENABLED", "variants": {"a": 1}, "defaultVariant": "zz"}}}
        common = {"status": "active", "references_count": 1, "tested_on": False, "tested_off": False}
        for name, registry, flags in (
                ("openfeature", openfeature, [
                    {"key": "nul", **common, "has_default": False, "owner": "team", "expires_at": "2026-01-01"},
                    {"key": "on", **common, "has_default": True}]),
                ("flagd", flagd, [{"key": "lost", **common, "references_count": 0, "has_default": False},
                                  {"key": "nul", **common, "has_default": False},
                                  {"key": "on", **common, "has_default": True}])):
            with self.subTest(name):
                code, report, err = self.audit(registry, "--registry", f"{name}.json", "--as-of", "2026-12-10",
                                               rel=f"{name}.json")
                self.assertEqual((code, err), (0, ""))
                assert report is not None
                self.assertEqual((report["flags"], report["undeclared_references"]),
                                 (flags, [{"key": "x", "file": "a.py", "line": 3}]))
                FlagAuditReportParser().parse(json.dumps(report).encode())

    def test_test_file_detection(self) -> None:
        tests = ("tests/a.py", "src/test/a.go", "web/__tests__/a.js", "spec/a.rs", "pkg/test_a.py", "a_test.py",
                 "a_test.go", "a.test.ts", "web/a.spec.jsx")
        others = ("src/a.py", "latest/a.py", "testing/a.py", "a_test.rs", "test_a.js", "a.tests.ts", "contest.py",
                  "specs/a.py", "tests.py")
        self.assertEqual([p for p in tests if not flag_check.is_test_file(p)], [])
        self.assertEqual([p for p in others if flag_check.is_test_file(p)], [])

    def test_out_creates_parents_and_a_failed_write_keeps_the_old_report(self) -> None:
        reg = {"schema_version": 1, "flags": []}
        code, _, _ = self.audit(reg, "--out", "deep/er/r.json", "--as-of", "2026-12-10")
        self.assertEqual((code, json.loads((self.repo / "deep/er/r.json").read_text())["flags"]), (0, []))
        with mock.patch.object(flag_check.os, "replace", side_effect=OSError("disk full")):
            code, _, err = self.audit(None, "--out", "deep/er/r.json", "--as-of", "2026-12-11")
        self.assertEqual((code, json.loads((self.repo / "deep/er/r.json").read_text())["as_of"]), (2, "2026-12-10"))
        self.assertIn("disk full", err)
        self.assertEqual(sorted(p.name for p in (self.repo / "deep/er").iterdir()), ["r.json"])

    def test_script_runs_standalone_and_reports_findings_with_exit_0(self) -> None:
        script = self.repo / ".factonio" / "flag_audit_check.py"
        _write(self.repo, ".factonio/flag_audit_check.py", (TEMPLATES / "flag_audit_check.py").read_text())
        _write(self.repo, ".factonio/flags.json", (TEMPLATES / "flags.json").read_text())
        _write(self.repo, "a.py", 'c.get_boolean_value("ghost")\n')
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run([sys.executable, "-I", str(script), "--as-of", "2026-12-10"], cwd=self.repo, env=env,
                              capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        report = json.loads((self.repo / "build/factonio/flag-audit.json").read_text())
        self.assertEqual(report["undeclared_references"], [{"key": "ghost", "file": "a.py", "line": 1}])
        proc = subprocess.run([sys.executable, "-I", str(script), "--registry", "nope.json"], cwd=self.repo, env=env,
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("nope.json", proc.stderr)

    def test_runtime_otlp_takes_log_records_span_events_and_dedicated_spans(self) -> None:
        obs = flag_check.Observation
        logs = _otlp_logs({"eventName": EVAL, "attributes": _evaluation("a", {"boolValue": True})},
                          {"eventName": "other", "attributes": _evaluation("ignored", {"boolValue": True})},
                          {"eventName": EVAL, "attributes": _evaluation("a", {"stringValue": "x"},
                                                                         **{"error.type": {"stringValue": "e"}})},
                          {"eventName": EVAL, "attributes": _evaluation("a", {"intValue": "-12"}, "v1")},
                          {"body": {"stringValue": "no attributes"}})
        spans = _otlp_spans(
            {"name": "work", "attributes": [_attr("feature_flag.key", stringValue="ignored")], "events": [
                {"name": EVAL, "attributes": _evaluation("b", {"doubleValue": 1.5})},
                {"name": "exception", "attributes": [{"key": "bad"}]},
                {"name": EVAL, "attributes": _evaluation("b", {"arrayValue": {"values": []}}, "blue")}]},
            {"name": EVAL, "attributes": _evaluation("c", {"intValue": 7}), "events": [
                {"name": EVAL, "attributes": _evaluation("c", {}, "red")}]},
            {"name": EVAL, "attributes": _evaluation("c", {"kvlistValue": {}}, "x", **{"error.type": {}})})
        both = {**logs, **spans}
        self.assertEqual(flag_check.evaluations_from_otlp([logs, spans], "t"), [
            obs("a", True, None), obs("a", -12, "v1"), obs("b", 1.5, None), obs("b", None, "blue"),
            obs("c", None, "red"), obs("c", 7, None)])
        self.assertEqual(flag_check.evaluations_from_otlp([both], "t"),
                         flag_check.evaluations_from_otlp([logs, spans], "t"))
        self.assertEqual(flag_check.evaluations_from_otlp([{"resourceLogs": []}, {"resourceSpans": [{}]},
                                                           _otlp_spans({"name": "x"})], "t"), [])
        for value, expected in (({"bytesValue": "AA=="}, None), ({"doubleValue": 10**400}, 10**400),
                                ({"doubleValue": 2}, 2), ({"stringValue": ""}, ""), ({"boolValue": False}, False)):
            with self.subTest(value=value):
                record = {"eventName": EVAL, "attributes": _evaluation("k", value, "v")}
                self.assertEqual(flag_check.evaluations_from_otlp([_otlp_logs(record)], "t"),
                                 [obs("k", expected, "v")])

    def test_runtime_documents_are_one_json_document_else_jsonl(self) -> None:
        parse = flag_check.parse_documents
        self.assertEqual(parse('{\n "a": 1\n}\n', "t"), [{"a": 1}])
        self.assertEqual(parse('{"a": 1}\n\n  \r\n{"b": [2]}\r\n', "t"), [{"a": 1}, {"b": [2]}])
        self.assertEqual(parse('"x\u2028y"\n"z"\n', "t"), ["x\u2028y", "z"])  # JSONL splits on line feeds only
        for text in ("", " \n\t\n", '{"a": 1, "a": 2}', '{"a": NaN}', '{"a": Infinity}', '{"a": 1}\n{"a": -Infinity}',
                     '{"a": 1}\n{"b"', '{"a": 1}\n{"b": 1, "b": 1}', "[" * 100000):
            with self.subTest(text=text[:20]), self.assertRaises(flag_check.RegistryError):
                parse(text, "t")
        with self.assertRaisesRegex(flag_check.RegistryError, "^t line 3 is not valid JSON"):
            parse('{"a": 1}\n\n{"b"\n', "t")

    def test_runtime_otlp_shapes_fail_closed(self) -> None:
        good = {"eventName": EVAL, "attributes": _evaluation("k", {"boolValue": True})}
        bad_attributes: list[Any] = [
            {}, [1], [{"key": "", "value": {}}], [{"key": 1, "value": {}}], [{"key": "k"}],
            [{"key": "k", "value": "v"}], [*_evaluation("k", {"boolValue": True}), _attr("feature_flag.key", stringValue="k")]]
        cases: list[Any] = [
            [], "x", {}, {"resource": []}, {"resourceLogs": None}, {"resourceLogs": {}}, {"resourceSpans": [1]},
            {"resourceLogs": [{"scopeLogs": {}}]}, {"resourceLogs": [{"scopeLogs": [{"logRecords": [good, 1]}]}]},
            {"resourceSpans": [{"scopeSpans": [1]}]}, {"resourceSpans": [{"scopeSpans": [{"spans": {}}]}]},
            _otlp_spans({"name": "x", "events": {}}), _otlp_spans({"name": "x", "events": [None]}),
            *(_otlp_logs({"eventName": EVAL, "attributes": a}) for a in bad_attributes),
            _otlp_spans({"name": EVAL, "attributes": [{"key": "k", "value": {}}]})]
        values = ({"boolValue": "true"}, {"boolValue": 1}, {"stringValue": 1}, {"intValue": True}, {"intValue": 1.5},
                  {"intValue": "1.0"}, {"intValue": " 1"}, {"intValue": "0x1"}, {"intValue": "1" * 4301},
                  {"doubleValue": True}, {"doubleValue": "1.5"}, {"doubleValue": 1e400}, {"doubleValue": None},
                  {"intValue": 3, "x": 1}, {"boolValue": True, "stringValue": "off"}, {"x": 1})
        attrs = [_evaluation(None, {"boolValue": True}), _evaluation(" ", {"boolValue": True}),
                 _evaluation("a\0", {"boolValue": True}), _evaluation("k"), _evaluation("k", {}),
                 _evaluation("k", {"arrayValue": {}}), [_attr("feature_flag.key", intValue=1), *_evaluation(
                     None, {"boolValue": True})], _evaluation("k", None, None, **{"feature_flag.result.variant": {
                         "intValue": 1}}), *(_evaluation("k", v, "on") for v in values)]
        cases += [_otlp_logs({"eventName": EVAL, "attributes": a}) for a in attrs]
        for i, doc in enumerate(cases):
            with self.subTest(i=i, doc=doc), self.assertRaises(flag_check.RegistryError):
                flag_check.evaluations_from_otlp([doc], "t")

    def test_runtime_eval_log_entries(self) -> None:
        obs = flag_check.Observation
        docs = [{"key": "a", "value": True}, {"key": "a", "value": 1, "variant": "v", "ts": [1]},
                {"key": "a", "variant": ""}, {"key": "a", "value": 0.5}, {"key": "a", "value": ""}]
        self.assertEqual(flag_check.evaluations_from_eval_log(docs, "e"), [
            obs("a", True, None), obs("a", 1, "v"), obs("a", None, ""), obs("a", 0.5, None), obs("a", "", None)])
        for entry in ([], "a", {"value": True}, {"key": 1, "value": True}, {"key": "", "value": True},
                      {"key": " ", "value": True}, {"key": "a\0", "value": True}, {"key": "a"}, {"key": "a", "x": 1},
                      {"key": "a", "value": None}, {"key": "a", "value": [1]}, {"key": "a", "value": {}},
                      {"key": "a", "value": float("inf")}, {"key": "a", "value": float("nan")},
                      {"key": "a", "variant": 1}, {"key": "a", "variant": None, "value": 1}):
            with self.subTest(entry=entry), self.assertRaises(flag_check.RegistryError):
                flag_check.evaluations_from_eval_log([{"key": "ok", "value": 1}, entry], "e")
        with self.assertRaisesRegex(flag_check.RegistryError, "^e entry 2: "):
            flag_check.evaluations_from_eval_log([{"key": "ok", "value": 1}, {"key": "a"}], "e")

    def test_branch_proof_rules_in_precedence_order(self) -> None:
        obs, flag = flag_check.Observation, flag_check.Flag
        flags = {"plain": flag("plain", "active", None, None, False),
                 "num": flag("num", "active", None, None, True, 1),
                 "str": flag("str", "active", None, None, True, "1"),
                 "bool": flag("bool", "active", None, None, True, False),
                 "fd": flag("fd", "active", None, None, True, "x", "dflt")}

        def proof(*observations: Any) -> dict[str, set[str]]:
            return flag_check.branch_proof([obs(*o) for o in observations], flags)
        self.assertEqual(proof(("plain", True, None), ("num", False, "on"), ("ghost", True, None)),
                         {"plain": {"on"}, "num": {"off"}})
        for word, state in (("On", "on"), (" TRUE ", "on"), ("Enabled", "on"), ("off", "off"), ("False\n", "off"),
                            ("DISABLED", "off")):
            with self.subTest(word=word):
                self.assertEqual(proof(("plain", None, word)), {"plain": {state}})
                self.assertEqual(proof(("plain", word, None)), {"plain": {state}})
                self.assertEqual(proof(("fd", "dflt", word)), {"fd": {state}})
        self.assertEqual(proof(("fd", "off", "dflt")), {"fd": {"off"}})  # the variant wins over the value
        self.assertEqual(proof(("fd", None, "dflt")), {"fd": {"off"}})
        self.assertEqual(proof(("fd", "x", "other")), {"fd": {"on"}})
        self.assertEqual(proof(("fd", "x", None)), {"fd": {"off"}})
        self.assertEqual(proof(("num", 1.0, None)), {"num": {"off"}})
        self.assertEqual(proof(("num", 2, None)), {"num": {"on"}})
        self.assertEqual(proof(("num", "1", None)), {"num": {"on"}})
        self.assertEqual(proof(("str", 1, None)), {"str": {"on"}})
        self.assertEqual(proof(("str", "1", None)), {"str": {"off"}})
        self.assertEqual(proof(("bool", 0, None)), {"bool": {"on"}})
        self.assertEqual(proof(("bool", "x", None)), {"bool": {"on"}})
        self.assertEqual(proof(("num", None, "blue")), {})  # a variant is not comparable to a value default
        self.assertEqual(proof(("num", None, "blue"), ("num", None, "blue")), {})
        self.assertEqual(proof(("num", None, "blue"), ("num", None, "red")), {"num": {"on", "off"}})
        self.assertEqual(proof(("plain", 1, None), ("plain", 1.0, None)), {})
        self.assertEqual(proof(("plain", 1, None), ("plain", "1", None)), {"plain": {"on", "off"}})
        self.assertEqual(proof(("plain", "a", None), ("plain", None, "a")), {"plain": {"on", "off"}})
        self.assertEqual(proof(("plain", "a", "v"), ("plain", "b", "v")), {})
        self.assertEqual(proof(("plain", 1, None), ("plain", True, None)), {"plain": {"on"}})
        self.assertEqual(flag_check.combine_tested({"a": {"on"}, "b": {"off"}}, {"a": {"off"}}, False),
                         {"a": {"on", "off"}, "b": {"off"}})
        self.assertEqual(flag_check.combine_tested({"a": {"on"}, "b": {"off"}}, {"a": {"off"}}, True),
                         {"a": {"off"}})

    def test_registry_defaults_and_default_variants(self) -> None:
        v1 = flag_check.parse_registry(json.dumps({"schema_version": 1, "flags": [
            {"key": k, "status": "active", **({} if d is ... else {"default": d})}
            for k, d in (("n", None), ("s", "x"), ("i", 1), ("f", 1.5), ("b", False), ("l", [1]), ("o", {}),
                         ("m", ...))]}))
        self.assertEqual({k: (f.has_default, f.default, f.default_variant) for k, f in v1.flags.items()}, {
            "n": (False, None, None), "s": (True, "x", None), "i": (True, 1, None), "f": (True, 1.5, None),
            "b": (True, False, None), "l": (True, None, None), "o": (True, None, None), "m": (False, None, None)})
        of = flag_check.parse_registry(json.dumps({"flags": {"a": {"flagType": "integer", "defaultValue": 3},
                                                             "b": {"flagType": "object", "defaultValue": {}}}}))
        self.assertEqual({k: (f.has_default, f.default, f.default_variant) for k, f in of.flags.items()},
                         {"a": (True, 3, None), "b": (True, None, None)})
        flagd = flag_check.parse_registry(json.dumps({"flags": {
            "a": {"state": "ENABLED", "variants": {"on": True, "off": False}, "defaultVariant": "off"},
            "b": {"state": "ENABLED", "variants": {"x": None}, "defaultVariant": "x"},
            "c": {"state": "ENABLED", "variants": {"x": "1"}, "defaultVariant": "zz"}}}))
        self.assertEqual({k: (f.has_default, f.default, f.default_variant) for k, f in flagd.flags.items()},
                         {"a": (True, False, "off"), "b": (False, None, "x"), "c": (False, None, "zz")})

    def _evidence(self) -> None:
        _write(self.repo, "tests/test_ui.py", "# factonio-flag: new-ui=on\n# factonio-flag: old=off\n")
        _write(self.repo, "otel/logs.json", json.dumps(_otlp_logs(
            {"eventName": EVAL, "attributes": _evaluation("new-ui", {"boolValue": False})})))
        _write(self.repo, "otel/spans.jsonl", "\n".join(json.dumps(d) for d in (
            _otlp_spans({"name": "GET /", "events": [{"name": EVAL, "attributes": _evaluation("old", {"stringValue": "y"})}]}),
            _otlp_spans({"name": EVAL, "attributes": _evaluation("ghost", {"boolValue": True})}))) + "\n")
        _write(self.repo, "evals.jsonl", '{"key": "beta", "variant": "a"}\n\n{"key": "beta", "variant": "b"}\n')

    def test_cli_runtime_proof_ors_markers_unless_required(self) -> None:
        self._evidence()
        states = {}
        args = ("--telemetry", "otel/logs.json", "--telemetry", str(self.repo / "otel/spans.jsonl"),
                "--eval-log", "evals.jsonl", "--as-of", "2026-12-10")
        for name, extra in (("markers", ()), ("runtime", args), ("required", (*args, "--require-runtime-proof"))):
            code, report, err = self.audit(REGISTRY_V1, *extra, *(() if extra else ("--as-of", "2026-12-10")))
            self.assertEqual((code, err), (0, ""), name)
            assert report is not None
            states[name] = {f["key"]: (f["tested_on"], f["tested_off"]) for f in report["flags"]}
            FlagAuditReportParser().parse(json.dumps(report).encode())
        self.assertEqual(states, {
            "markers": {"beta": (False, False), "new-ui": (True, False), "old": (False, True)},
            "runtime": {"beta": (True, True), "new-ui": (True, True), "old": (True, True)},
            "required": {"beta": (True, True), "new-ui": (False, True), "old": (True, False)}})
        outputs = []
        for _ in range(2):
            self.audit(None, *args, "--require-runtime-proof")
            outputs.append((self.repo / "build/factonio/flag-audit.json").read_bytes())
        self.assertEqual(outputs[0], outputs[1])
        script = self.repo / ".factonio" / "flag_audit_check.py"
        _write(self.repo, ".factonio/flag_audit_check.py", (TEMPLATES / "flag_audit_check.py").read_text())
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run([sys.executable, "-I", str(script), *args, "--require-runtime-proof", "--out", "s.json"],
                              cwd=self.repo, env=env, capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr, (self.repo / "s.json").read_bytes()), (0, "", outputs[0]))

    def test_cli_invalid_runtime_evidence_exits_2_and_keeps_the_report(self) -> None:
        self._evidence()
        out = self.repo / "build/factonio/flag-audit.json"
        self.assertEqual(self.audit(REGISTRY_V1, "--as-of", "2026-12-10")[0], 0)
        before = out.read_bytes()
        good = json.dumps(_otlp_logs())
        files: dict[str, Any] = {
            "blank.json": " \n\n", "empty.json": "", "nan.json": '{"resourceLogs": [], "x": NaN}',
            "inf.jsonl": '{"resourceLogs": []}\n{"resourceLogs": [], "x": Infinity}\n',
            "dup.json": '{"resourceLogs": [], "resourceLogs": []}', "latin1.json": b'{"resourceLogs": [], "x": "\xff"}',
            "neither.json": '{"resourceMetrics": []}', "bad-attrs.json": json.dumps(_otlp_spans(
                {"name": EVAL, "attributes": [{"key": "feature_flag.key"}]})),
            "no-key.json": json.dumps(_otlp_logs({"eventName": EVAL, "attributes": _evaluation(None, {"boolValue": True})})),
            "no-value.json": json.dumps(_otlp_logs({"eventName": EVAL, "attributes": _evaluation("old")})),
            "garbage.json": good + "\nnot json\n"}
        for rel, text in files.items():
            (self.repo / "ev").mkdir(exist_ok=True)
            (self.repo / "ev" / rel).write_bytes(text if isinstance(text, bytes) else text.encode())
        (self.repo / "ev/link.json").symlink_to(self.repo / "otel/logs.json")
        (self.repo / "ev/dir.json").mkdir()
        os.mkfifo(self.repo / "ev/fifo.json")
        (self.repo / "ev/big.json").write_text(good.ljust(flag_check.MAX_EVIDENCE_BYTES + 1))
        (self.repo / "ev/edge.json").write_text(good.ljust(flag_check.MAX_EVIDENCE_BYTES))
        cases = [("--telemetry", f"ev/{n}") for n in (*files, "link.json", "dir.json", "fifo.json", "big.json",
                                                         "missing.json")]
        cases += [("--eval-log", f"ev/{n}") for n in ("blank.json", "nan.json", "latin1.json", "neither.json")]
        cases += [("--eval-log", "otel/logs.json"), ("--require-runtime-proof",)]
        for case in cases:
            with self.subTest(case=case):
                code, report, err = self.audit(None, *case, "--as-of", "2026-12-11")
                self.assertEqual((code, out.read_bytes()), (2, before))
                self.assertTrue(err.startswith("flag_audit_check: ") and err.count("\n") == 1, err)
                self.assertNotIn("Traceback", err)
        self.assertEqual(self.audit(None, "--telemetry", "ev/edge.json", "--as-of", "2026-12-10")[0], 0)
        self.assertEqual(sorted(p.name for p in out.parent.iterdir()), ["flag-audit.json"])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(flag_check.main(["--root", str(self.repo / "missing"), "--require-runtime-proof"]), 2)
        self.assertIn("is not a directory", err.getvalue())

    def test_cli_numeric_tokens_stay_exact(self) -> None:
        _write(self.repo, "otel/big.json", json.dumps(_otlp_logs(
            {"eventName": EVAL, "attributes": _evaluation("new-ui", {"doubleValue": 10**400})})))
        args = ("--require-runtime-proof", "--as-of", "2026-12-10")
        for values, expected in (([2**53, 2**53 + 1], (True, True)), ([1, 1.0], (False, False)),
                                 ([10**400], (False, False)), ([10**400, 10**400 + 1], (True, True))):
            with self.subTest(values=values):
                _write(self.repo, "evals.jsonl", "".join(json.dumps({"key": "beta", "value": v}) + "\n" for v in values))
                code, report, err = self.audit(REGISTRY_V1, "--eval-log", "evals.jsonl", *args)
                self.assertEqual((code, err), (0, ""))
                assert report is not None
                beta = next(f for f in report["flags"] if f["key"] == "beta")
                self.assertEqual((beta["tested_on"], beta["tested_off"]), expected)
        code, report, err = self.audit(REGISTRY_V1, "--telemetry", "otel/big.json", *args)
        self.assertEqual((code, err), (0, ""))
        assert report is not None
        self.assertIn(("new-ui", True, False), [(f["key"], f["tested_on"], f["tested_off"]) for f in report["flags"]])

    def test_read_stops_at_the_cap_when_a_file_grows_after_fstat(self) -> None:
        path = self.repo / "grown.json"
        path.write_bytes(b"x" * 400)
        real_fstat, real_read, read = os.fstat, os.read, []

        def small_fstat(fd: int) -> Any:
            info = real_fstat(fd)
            return mock.Mock(st_mode=info.st_mode, st_size=100)

        def counting_read(fd: int, n: int) -> bytes:
            read.append(len(chunk := real_read(fd, min(n, 50))))
            return chunk
        with mock.patch.object(os, "fstat", small_fstat), mock.patch.object(os, "read", counting_read):
            self.assertIsNone(flag_check._read_regular(str(path), 200))
            self.assertEqual(sum(read), 201)
            path.write_bytes(b"x" * 200)
            self.assertEqual(flag_check._read_regular(str(path), 200), b"x" * 200)

    def test_cli_multi_member_any_value_exits_2_and_keeps_the_report(self) -> None:
        out = self.repo / "build/factonio/flag-audit.json"
        self.assertEqual(self.audit(REGISTRY_V1, "--as-of", "2026-12-10")[0], 0)
        before = out.read_bytes()
        key_attr = [{"key": "feature_flag.key", "value": {"stringValue": "beta", "boolValue": True}},
                    _attr("feature_flag.result.value", boolValue=True)]
        bad = {"bool-str": _evaluation("beta", {"boolValue": True, "stringValue": "off"}),
               "int-str": _evaluation("beta", {"intValue": 2, "stringValue": "2"}), "key": key_attr,
               "variant": _evaluation("beta", None, None, **{"feature_flag.result.variant": {
                   "stringValue": "a", "intValue": 1}}),
               "unknown": _evaluation("beta", {"boolValue": True}, None, **{"x": {"mapValue": {}}}),
               "inf": [*_evaluation("beta"), {"key": "feature_flag.result.value", "value": {"doubleValue": "INF"}}]}
        for name, attributes in bad.items():
            _write(self.repo, f"ev/{name}.json", json.dumps(_otlp_logs({"eventName": EVAL, "attributes": attributes})))
        _write(self.repo, "ev/nonfinite.json", '{"resourceLogs": [{"scopeLogs": [{"logRecords": [{"eventName": "'
               + EVAL + '", "attributes": [{"key": "feature_flag.key", "value": {"stringValue": "beta"}}, '
               '{"key": "feature_flag.result.value", "value": {"doubleValue": 1e400}}]}]}]}]}')
        for name in (*bad, "nonfinite"):
            with self.subTest(name=name):
                code, _, err = self.audit(None, "--telemetry", f"ev/{name}.json", "--as-of", "2026-12-11")
                self.assertEqual((code, out.read_bytes()), (2, before))
                self.assertTrue(err.startswith("flag_audit_check: ") and err.count("\n") == 1, err)


depcruise = _load("depcruise_to_sarif")


def _violation(rule: str, severity: str, frm: str, to: str, **extra: Any) -> dict[str, Any]:
    return {"type": "dependency", "from": frm, "to": to, "rule": {"name": rule, "severity": severity}, **extra}


DEPCRUISE = {"summary": {
    "violations": [
        _violation("not-to-unresolvable", "error", "src/b.js", "./gone"),
        _violation("no-circular", "error", "src/a.js", "src/b.js", type="cycle",
                   cycle=[{"name": "src/b.js", "dependencyTypes": ["local"]}, {"name": "src/a.js"}]),
        _violation("no-orphans", "warn", "src/lone.js", "src/lone.js", type="module"),
        _violation("layers-x", "info", "src/c.js", "src/d.js"),
        _violation("no-circular", "ignore", "src/k.js", "src/l.js", type="cycle", cycle=["src/l.js", "src/k.js"]),
    ],
    "error": 2, "warn": 1, "info": 1, "ignore": 1,
    "ruleSetUsed": {"forbidden": [{"name": "no-circular", "comment": "No cycles."}, {"name": "no-orphans"}]},
}}


class TestDepcruiseToSarif(_RepoCase):
    def convert(self, doc: Any, out: str = "build/out.sarif", *extra: str) -> tuple[int, str]:
        if doc is not None:
            _write(self.repo, "build/dc.json", doc if isinstance(doc, str) else json.dumps(doc))
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = depcruise.main(["build/dc.json", out, "--root", str(self.repo), *extra])
        return code, stdout.getvalue() + stderr.getvalue()

    def test_severities_messages_rules_and_suppressions_parse_as_sarif(self) -> None:
        sarif, errors = depcruise.to_sarif(DEPCRUISE)
        run = sarif["runs"][0]
        self.assertEqual((sarif["version"], run["tool"]["driver"]["name"], errors), ("2.1.0", "dependency-cruiser", 2))
        self.assertEqual(run["tool"]["driver"]["rules"], [
            {"id": "layers-x"}, {"id": "no-circular", "shortDescription": {"text": "No cycles."}},
            {"id": "no-orphans"}, {"id": "not-to-unresolvable"}])
        got = [(r["ruleId"], r["level"], r["message"]["text"], "suppressions" in r,
                r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]) for r in run["results"]]
        self.assertEqual(got, [
            ("layers-x", "note", "src/c.js -> src/d.js", False, "src/c.js"),
            ("no-circular", "error", "src/a.js -> src/b.js (cycle: src/a.js -> src/b.js -> src/a.js): No cycles.",
             False, "src/a.js"),
            ("no-circular", "note", "src/k.js -> src/l.js (cycle: src/k.js -> src/l.js -> src/k.js): No cycles.",
             True, "src/k.js"),
            ("no-orphans", "warning", "src/lone.js", False, "src/lone.js"),
            ("not-to-unresolvable", "error", "src/b.js -> ./gone", False, "src/b.js")])
        self.assertEqual(run["results"][2]["suppressions"][0]["status"], "accepted")
        summary = SarifReportParser().parse(depcruise.render(sarif))
        self.assertEqual({k: summary.metrics[k] for k in ("error_count", "warning_count", "note_count",
                                                          "suppressed_count")},
                         {"error_count": 2, "warning_count": 1, "note_count": 1, "suppressed_count": 1})

    def test_artifact_uris_are_percent_encoded_and_messages_keep_raw_paths(self) -> None:
        paths = ["src/a#b.js", "src/a%20b.js", "src/a?b.js", "src/a b.js", "src/é.js"]
        doc = {"summary": {"violations": [_violation("r", "error", p, p, type="module") for p in paths]}}
        report = depcruise.render(depcruise.to_sarif(doc)[0])
        results = json.loads(report)["runs"][0]["results"]
        decoded = {}
        for result in results:
            uri = result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
            split = urllib.parse.urlsplit(uri)
            self.assertEqual((split.scheme, split.netloc, split.query, split.fragment), ("", "", "", ""), uri)
            self.assertNotIn(" ", uri)
            decoded[urllib.parse.unquote(split.path)] = result["message"]["text"]
        self.assertEqual(decoded, {p: p for p in paths})
        self.assertEqual(SarifReportParser().parse(report).metrics["error_count"], len(paths))

    def test_exit_codes_mode_and_byte_identical_output(self) -> None:
        clean = {"summary": {"violations": [DEPCRUISE["summary"]["violations"][i] for i in (2, 4)]}}
        self.assertEqual(self.convert(clean)[0], 0)
        self.assertEqual(self.convert({"summary": {"violations": []}})[0], 0)
        code, out = self.convert(DEPCRUISE)
        self.assertEqual(code, 1, out)
        self.assertIn("5 result(s), 2 error(s)", out)
        path = self.repo / "build" / "out.sarif"
        first = path.read_bytes()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        reordered = {"summary": {**DEPCRUISE["summary"], "violations": DEPCRUISE["summary"]["violations"][::-1]}}
        self.assertEqual(self.convert(reordered)[0], 1)
        self.assertEqual(path.read_bytes(), first)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["dc.json", "out.sarif"])

    def test_malformed_input_and_unsafe_paths_exit_2_and_write_nothing(self) -> None:
        bad_violation = {"summary": {"violations": [_violation("r", "fatal", "a.js", "b.js")]}}
        cases: list[tuple[Any, str]] = [
            ("{", "build/out.sarif"), ('{"summary": {"violations": [NaN]}}', "build/out.sarif"),
            ('{"summary": {"violations": []}, "summary": {}}', "build/out.sarif"), ([], "build/out.sarif"),
            ({"summary": {}}, "build/out.sarif"), ({"summary": {"violations": {}}}, "build/out.sarif"),
            (bad_violation, "build/out.sarif"), ({"summary": {"violations": [_violation("r", "error", "", "b")]}},
                                                 "build/out.sarif"),
            ({"summary": {"violations": [{"from": "a.js", "rule": {"name": "r", "severity": ["error"]}}]}},
             "build/out.sarif"),
            ({"summary": {"violations": [], "ruleSetUsed": {"forbidden": [{"name": "r", "comment": 3}]}}},
             "build/out.sarif"),
            ({"summary": {"violations": []}}, "../out.sarif"), ({"summary": {"violations": []}}, "missing/out.sarif"),
            ({"summary": {"violations": []}}, "linked/out.sarif"), ({"summary": {"violations": []}}, "build/link.sarif"),
            ({"summary": {"violations": []}}, "."),
        ]
        (self.repo / "build").mkdir()
        (self.repo / "linked").symlink_to(self.repo / "build", target_is_directory=True)
        (self.repo / "build" / "link.sarif").symlink_to(self.tmp / "victim.sarif")
        for doc, out in cases:
            with self.subTest(doc=doc, out=out):
                code, text = self.convert(doc, out)
                self.assertEqual(code, 2, text)
                self.assertIn("depcruise_to_sarif: error:", text)
                self.assertFalse((self.repo / "build" / "out.sarif").exists())
                self.assertFalse((self.tmp / "out.sarif").exists() or (self.tmp / "victim.sarif").exists())
        with mock.patch.object(depcruise, "MAX_INPUT_BYTES", 10):
            self.assertEqual(self.convert({"summary": {"violations": []}})[0], 2)
        (self.repo / "build" / "dc.json").unlink()
        (self.repo / "build" / "dc.json").symlink_to(self.repo / "README.md")
        self.assertEqual(self.convert(None)[0], 2)
        (self.repo / "build" / "dc.json").unlink()
        self.assertEqual(self.convert(None)[0], 2)

    def test_script_runs_standalone_and_the_starter_config_keeps_three_active_rules(self) -> None:
        _write(self.repo, "build/dc.json", json.dumps(DEPCRUISE))
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run([sys.executable, "-I", str(TEMPLATES / "depcruise_to_sarif.py"), "build/dc.json",
                               "build/x.sarif"], cwd=self.repo, env=env, capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr), (1, ""))
        self.assertEqual(SarifReportParser().parse((self.repo / "build/x.sarif").read_bytes()).metrics["error_count"], 2)
        lines = (TEMPLATES / "dependency-cruiser.cjs").read_text(encoding="utf-8").splitlines()
        names = [line.split('"')[1] for line in lines if line.lstrip().startswith("name:")]
        self.assertEqual(names, ["no-circular", "not-to-unresolvable", "no-orphans"])  # the active rules
        commented = [line.split('"')[1] for line in lines if line.lstrip().startswith("//   name:")]
        self.assertEqual([name.split("-")[0] for name in commented], ["layers", "layers", "pure", "pure"])


structure_check = _load("structure_check")
_STRUCTURE_HOOK = {
    "name": "structure", "kind": "code_health",
    "command": "mkdir -p build/factonio && python3 .factonio/structure_check.py --sarif build/factonio/structure.sarif",
    "optional": False, "report": {"parser": "sarif", "path": "build/factonio/structure.sarif"},
    "description": "Gate file sizes: no new file over max_file_loc and no oversized file growing (see "
                   ".factonio/structure.json).",
}
# stack -> (recipe template, recipe path, native command after `mkdir -p build/factonio && `, SARIF report, limits)
_NATIVE = {
    "python": ("ruff-structure.toml", ".factonio/ruff-structure.toml",
               "uvx ruff check --config .factonio/ruff-structure.toml --output-format sarif --output-file "
               "build/factonio/structure-python.sarif .", "build/factonio/structure-python.sarif",
               "ruff PLR0912 / PLR0913 / PLR0915: at most 12 branches, 5 arguments and 50 statements per function"),
    "js_ts": ("oxlint-structure.json", ".factonio/oxlint-structure.json",
              "npx --no-install oxlint -c .factonio/oxlint-structure.json --ignore-pattern 'build/**' --ignore-pattern "
              "'dist/**' --ignore-pattern 'coverage/**' --ignore-pattern 'node_modules/**' --ignore-pattern "
              "'.factonio/**' --format sarif > build/factonio/structure-js.sarif",
              "build/factonio/structure-js.sarif", "oxlint max-params 5, max-depth 4 and max-lines-per-function 50"),
    "go": ("golangci-structure.yml", ".factonio/golangci-structure.yml",
           "golangci-lint run --config .factonio/golangci-structure.yml "
           "--output.sarif.path=build/factonio/structure-go.sarif ./...", "build/factonio/structure-go.sarif",
           "golangci-lint funlen (60 lines, 40 statements) and nestif (complexity 5)"),
    "rust": ("clippy-structure.toml", ".factonio/clippy-structure/clippy.toml",
             'CLIPPY_CONF_DIR="$PWD/.factonio/clippy-structure" cargo clippy --workspace --all-targets -- '
             "-A clippy::all -D clippy::too_many_arguments -D clippy::too_many_lines", None,
             "clippy too_many_arguments (5) and too_many_lines (50)"),
}


def _structure_templates() -> dict[str, str]:
    return {name: (TEMPLATES / name).read_text(encoding="utf-8")
            for name in ("structure_check.py", *(row[0] for row in _NATIVE.values()))}


class TestStructureStarterCore(unittest.TestCase):
    def test_stacks_templates_and_configs(self) -> None:
        self.assertEqual(ss.STRUCTURE_STARTER_STACKS, ("python", "js_ts", "go", "rust", "generic"))
        self.assertEqual(ss.structure_starter_template_names("generic"), ("structure_check.py",))
        includes = {"python": ["**/*.py"], "js_ts": ["**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx"],
                    "go": ["**/*.go"], "rust": ["**/*.rs"], "generic": ["src/**/*"]}
        for stack in ss.STRUCTURE_STARTER_STACKS:
            with self.subTest(stack=stack):
                if stack != "generic":
                    self.assertEqual(ss.structure_starter_template_names(stack),
                                     ("structure_check.py", _NATIVE[stack][0]))
                config = ss.structure_starter_config(stack)
                self.assertEqual(config, {"schema_version": 1, "max_file_loc": 500, "include": includes[stack],
                                          "exclude": [".factonio/**", ".venv/**", "build/**", "dist/**",
                                                      "node_modules/**", "target/**", "vendor/**"],
                                          "overrides": {}})
                self.assertEqual(structure_check.parse_config(config).include, tuple(includes[stack]))
        for bad in ("java", None, ["go"], "Go"):
            for fn in (ss.structure_starter_template_names, ss.structure_starter_config,
                       ss.structure_starter_suggested_hooks, ss.structure_starter_next_steps):
                with self.assertRaisesRegex(ValueError, r"^--stack must be one of python, js_ts, go, rust, "
                                                        rf"generic; got {re.escape(repr(bad))}$"):
                    fn(bad)

    def test_suggested_hooks_are_exact_and_valid_harness_hooks(self) -> None:
        self.assertEqual(ss.structure_starter_suggested_hooks("generic"), [_STRUCTURE_HOOK])
        for stack, (_, _, command, report, limits) in _NATIVE.items():
            with self.subTest(stack=stack):
                native = {"name": f"structure-{stack}", "kind": "code_health",
                          "command": f"mkdir -p build/factonio && {command}", "optional": False,
                          "description": f"Gate function structure: {limits}.",
                          **({"report": {"parser": "sarif", "path": report}} if report else {})}
                hooks = ss.structure_starter_suggested_hooks(stack)
                self.assertEqual(hooks, [_STRUCTURE_HOOK, native])
                self.assertEqual([(h["name"], h["kind"], h.get("report", {}).get("path")) for h in validate_hooks(hooks)],
                                 [("structure", "code_health", "build/factonio/structure.sarif"),
                                  (f"structure-{stack}", "code_health", report)])

    def test_next_steps_and_rendered_kit(self) -> None:
        tail = ("Ask the owner to declare the suggested_hooks in a schema-v4 .factonio/harness.json and approve them; "
                "then hermes factonio harness check . --run-hooks --base origin/main gates them.")
        head = ["Tune include, exclude, max_file_loc and overrides in .factonio/structure.json (overrides may only "
                "tighten once committed).",
                "Check file sizes: python3 .factonio/structure_check.py --base origin/main (exit 0 clean, 1 new or "
                "grown oversized file or loosened config, 2 config / read / git error); oversized files already at "
                "the merge-base are grandfathered while they do not grow."]
        self.assertEqual(ss.structure_starter_next_steps("generic"), [*head, tail])
        templates = _structure_templates()
        for stack, (name, path, command, _, _) in _NATIVE.items():
            with self.subTest(stack=stack):
                self.assertEqual(ss.structure_starter_next_steps(stack),
                                 [*head, f"Run the native structural check: mkdir -p build/factonio && {command}", tail])
                kit = ss.render_structure_starter(stack, templates)
                self.assertEqual(list(kit), ["files", "suggested_hooks", "run_check", "next_steps"])
                self.assertEqual([(f["path"], f["role"]) for f in kit["files"]],
                                 [(".factonio/structure_check.py", "script"), (".factonio/structure.json", "config"),
                                  (path, "recipe")])
                self.assertEqual((kit["files"][0]["content"], kit["files"][2]["content"]),
                                 (templates["structure_check.py"], templates[name]))
                self.assertEqual(kit["files"][1]["content"],
                                 json.dumps(ss.structure_starter_config(stack), indent=2) + "\n")
                self.assertEqual((kit["run_check"], kit["suggested_hooks"], kit["next_steps"]),
                                 ("python3 .factonio/structure_check.py", ss.structure_starter_suggested_hooks(stack),
                                  ss.structure_starter_next_steps(stack)))
        self.assertEqual(len(ss.render_structure_starter("generic", {"structure_check.py": "x"})["files"]), 2)
        for broken in ({}, {"structure_check.py": " \n"}, {"structure_check.py": "x", "ruff-structure.toml": ""},
                       {"structure_check.py": "x", "ruff-structure.toml": 3}):
            with self.assertRaisesRegex(ValueError, r"^missing structure starter template "
                                                    r"(structure_check\.py|ruff-structure\.toml)$"):
                ss.render_structure_starter("python", broken)

    def test_recipes_configure_only_the_structural_rules(self) -> None:
        import tomllib

        ruff = tomllib.loads((TEMPLATES / "ruff-structure.toml").read_text(encoding="utf-8"))
        self.assertEqual(ruff, {"lint": {"select": ["PLR0912", "PLR0913", "PLR0915"],
                                         "pylint": {"max-branches": 12, "max-args": 5, "max-statements": 50}}})
        clippy = tomllib.loads((TEMPLATES / "clippy-structure.toml").read_text(encoding="utf-8"))
        self.assertEqual(clippy, {"too-many-arguments-threshold": 5, "too-many-lines-threshold": 50})
        oxlint = json.loads((TEMPLATES / "oxlint-structure.json").read_text(encoding="utf-8"))
        self.assertEqual((sorted(oxlint), set(oxlint["categories"].values())), (["categories", "rules"], {"off"}))
        self.assertEqual(sorted(oxlint["categories"]), ["correctness", "nursery", "pedantic", "perf", "restriction",
                                                        "style", "suspicious"])
        self.assertEqual(oxlint["rules"], {"eslint/max-params": ["error", {"max": 5}],
                                           "eslint/max-depth": ["error", {"max": 4}],
                                           "eslint/max-lines-per-function": [
                                               "error", {"max": 50, "skipBlankLines": True, "skipComments": True}]})
        golangci = [line for line in (TEMPLATES / "golangci-structure.yml").read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(golangci, ['version: "2"', "run:", "  relative-path-mode: wd", "linters:", "  default: none",
                                    "  enable:", "    - funlen", "    - nestif", "  settings:", "    funlen:",
                                    "      lines: 60", "      statements: 40", "    nestif:", "      min-complexity: 5",
                                    "issues:", "  max-issues-per-linter: 0", "  max-same-issues: 0"])

    def test_ruff_recipe_runs_live_without_preview(self) -> None:
        ruff = [path] if (path := shutil.which("ruff")) else ["uvx", "--offline", "ruff"]  # never a live download
        try:
            ready = subprocess.run([*ruff, "--version"], capture_output=True, check=False, timeout=120).returncode == 0
        except FileNotFoundError:
            ready = False
        if not ready:
            self.skipTest("neither an installed nor an offline-cached ruff")
        with tempfile.TemporaryDirectory(prefix="factonio-ruff-structure-") as tmp:
            _write(Path(tmp), "m.py", "def f(a, b, c, d, e, g):\n    return a\n\n\ndef ok(a):\n    return a\n")
            proc = subprocess.run([*ruff, "check", "--no-cache", "--config",
                                   str(TEMPLATES / "ruff-structure.toml"), "--output-format", "concise", "."],
                                  cwd=tmp, capture_output=True, text=True, check=False, timeout=300)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual([line.split(" ")[1] for line in proc.stdout.splitlines() if line.startswith("m.py:")],
                         ["PLR0913"])

    @unittest.skipUnless(shutil.which("oxlint"), "oxlint is not installed")
    def test_oxlint_recipe_command_ignores_root_build_dirs_live(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factonio-oxlint-structure-") as tmp:
            _write(Path(tmp), ".factonio/oxlint-structure.json", (TEMPLATES / "oxlint-structure.json").read_text("utf-8"))
            for rel in ("build/b.js", "dist/d.js", "node_modules/x/n.js", "src/s.js"):
                _write(Path(tmp), rel, "export function f(a, b, c, d, e, g) {\n  return a + b + c + d + e + g;\n}\n")
            command = ss.structure_starter_suggested_hooks("js_ts")[1]["command"]
            command = command.replace("npx --no-install oxlint", shlex.quote(shutil.which("oxlint") or ""))
            proc = subprocess.run(["sh", "-c", command], cwd=tmp, capture_output=True, text=True, check=False,
                                  timeout=300)
            sarif = json.loads((Path(tmp) / "build/factonio/structure-js.sarif").read_text("utf-8"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual([r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
                          for r in sarif["runs"][0]["results"]], ["src/s.js"])


class TestScaffoldStructureStarter(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="factonio-structure-starter-")
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "svc"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")

    def _tree(self) -> list[str]:
        return sorted(str(p.relative_to(self.repo)) for p in self.repo.rglob("*") if ".git" not in p.parts)

    def test_writes_all_or_nothing_and_never_clobbers(self) -> None:
        dry = prove.scaffold_structure_starter(str(self.repo), stack="go", dry_run=True)
        self.assertEqual((dry["ok"], dry["written"], dry["stack"], self._tree()), (True, False, "go", []))
        self.assertEqual(dry["files"][2]["content"], (TEMPLATES / "golangci-structure.yml").read_text("utf-8"))
        res = prove.scaffold_structure_starter(str(self.repo))
        self.assertEqual((res["ok"], res["written"], res["stack"], res["suggested_hooks"]),
                         (True, True, "generic", [_STRUCTURE_HOOK]))
        self.assertEqual(self._tree(), [".factonio", ".factonio/structure.json", ".factonio/structure_check.py"])
        self.assertEqual(oct((self.repo / ".factonio/structure.json").stat().st_mode & 0o777), "0o600")
        again = prove.scaffold_structure_starter(str(self.repo), stack="python")
        self.assertEqual((again["ok"], again["refused"], again["existing"]),
                         (False, True, [".factonio/structure_check.py", ".factonio/structure.json"]))
        self.assertNotIn(".factonio/ruff-structure.toml", self._tree())

    def test_symlinked_or_dangling_targets_refuse_and_a_failed_write_rolls_back(self) -> None:
        outside = self.repo.parent / "outside"
        outside.mkdir()
        (self.repo / ".factonio").mkdir()
        (self.repo / ".factonio/clippy-structure").symlink_to(outside, target_is_directory=True)
        res = prove.scaffold_structure_starter(str(self.repo), stack="rust")
        self.assertEqual((res["refused"], res["existing"]), (True, [".factonio/clippy-structure"]))
        (self.repo / ".factonio/clippy-structure").unlink()
        (self.repo / ".factonio/ruff-structure.toml").symlink_to("nowhere")
        res = prove.scaffold_structure_starter(str(self.repo), stack="python")
        self.assertEqual((res["refused"], res["existing"]), (True, [".factonio/ruff-structure.toml"]))
        (self.repo / ".factonio/ruff-structure.toml").unlink()
        real, calls = prove._write_new, []

        def flaky(dir_fd: int, name: str, content: str, created: list[Any]) -> None:
            calls.append(name)
            if len(calls) == 3:
                raise OSError("disk full")
            real(dir_fd, name, content, created)

        with mock.patch.object(prove, "_write_new", flaky), self.assertRaisesRegex(OSError, "disk full"):
            prove.scaffold_structure_starter(str(self.repo), stack="rust")
        self.assertEqual((calls, self._tree()), (["structure_check.py", "structure.json", "clippy.toml"],
                                                 [".factonio"]))
        self.assertEqual(os.listdir(outside), [])
        with self.assertRaisesRegex(ValueError, "--stack must be one of"):
            prove.scaffold_structure_starter(str(self.repo), stack="java")


def _structure_config(**overrides: Any) -> str:
    return json.dumps({"schema_version": 1, "max_file_loc": 10, "include": ["**/*.py"], "exclude": [".factonio/**"],
                       **overrides})


class TestStructureCheck(_RepoCase):
    """`structure_check.py` over a repo whose committed `src/a.py` has 20 lines (over the limit of 10)."""

    def setUp(self) -> None:
        super().setUp()
        _write(self.repo, ".factonio/structure.json", _structure_config())
        _write(self.repo, "src/small.py", "x = 1\n")
        _commit_all(self.repo, "config")

    def check(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with _env(), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = structure_check.main(["--root", str(self.repo), *argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def report(self, *argv: str) -> dict[str, Any]:
        code, out, err = self.check("--json", *argv)
        return {"code": code, **json.loads(out)} if out else {"code": code, "err": err}

    def test_globs_overrides_and_config_validation(self) -> None:
        match = structure_check.glob_match
        self.assertEqual([match(p, "**/*.py") for p in ("a.py", "a/b/c.py", "a.pyc", "a/b.txt")],
                         [True, True, False, False])
        self.assertEqual([match(p, "src/**") for p in ("src/a", "src/a/b.rs", "src", "srcx/a")],
                         [True, True, False, False])
        self.assertEqual([match(p, "*.py") for p in ("a.py", "d/a.py")], [True, False])
        self.assertEqual([match(p, "a/[!b]?.[ch]") for p in ("a/cx.c", "a/bx.c", "a/c/.c", "a/cx.h", "a/cxy.c")],
                         [True, False, False, True, False])
        self.assertEqual([match(p, "a[.-0]b") for p in ("a.b", "a0b", "a/b")], [True, True, False])
        self.assertEqual(structure_check.compile_glob("a/**/**/b***c"), structure_check.compile_glob("a/**/b*c"))
        adversarial = [("a" * 40 + "b", "*" * 20 + "c"), ("a" * 40, "*a" * 20 + "*b"),
                       ("x/" * 30 + "y.py", "/".join(["**"] * 20) + "/y.py")]
        with mock.patch.object(structure_check, "_token_matches", wraps=structure_check._token_matches) as token:
            self.assertEqual([match(p, g) for p, g in adversarial], [False, False, True])
        # Work, not wall clock: the DP tries each (token, path char) pair at most once; backtracking is exponential.
        bound = sum(len(path) * sum(len(s) for s in structure_check.compile_glob(glob) if s != "**")
                    for path, glob in adversarial)
        self.assertTrue(0 < token.call_count <= bound, (token.call_count, bound))
        self.assertEqual([match(p, "[!]a]") for p in ("]", "a", "b")], [False, False, True])
        self.assertEqual([match(p, "[]^[]") for p in ("]", "^", "[", "a")], [True, True, True, False])
        self.assertEqual([match(p, "a/**/b/*.go") for p in ("a/b/x.go", "a/q/r/b/x.go", "a/b/c/x.go")],
                         [True, True, False])
        config = structure_check.parse_config({"schema_version": 1, "max_file_loc": 50, "include": ["**/*"],
                                               "overrides": {"src/**": 40, "src/*.py": 30, "src/a.py": 900,
                                                             "s*/b.py": 5, "src/c*.py": 70, "src/c?.py": 60}})
        limits = {p: structure_check.effective_limit(p, config)
                  for p in ("src/a.py", "src/b.py", "src/x/y.py", "lib/z.py", "src/cd.py")}
        self.assertEqual(limits, {"src/a.py": 900, "src/b.py": 30, "src/x/y.py": 40, "lib/z.py": 50,
                                  "src/cd.py": 60})
        for doc, why in (([], "config must be a JSON object"),
                         ({"schema_version": True, "max_file_loc": 1, "include": ["a"]}, "schema_version must be 1"),
                         ({"schema_version": 1.0, "max_file_loc": 1, "include": ["a"]}, "schema_version must be 1"),
                         ({"schema_version": 1, "max_file_loc": 2.0, "include": ["a"]}, "max_file_loc must be an int"),
                         ({"schema_version": 1, "max_file_loc": True, "include": ["a"]}, "max_file_loc must be an int"),
                         ({"schema_version": 1, "max_file_loc": 0, "include": ["a"]}, "max_file_loc must be an int"),
                         ({"schema_version": 1, "max_file_loc": 1, "include": []}, "include must be a non-empty list"),
                         ({"schema_version": 1, "max_file_loc": 1, "include": ["a"], "exclude": "b"},
                          "exclude must be a list"),
                         ({"schema_version": 1, "max_file_loc": 1, "include": ["a"], "extra": 1},
                          "unknown config key"),
                         ({"schema_version": 1, "max_file_loc": 1, "include": ["a"], "overrides": []},
                          "overrides must be an object"),
                         ({"schema_version": 1, "max_file_loc": 1, "include": ["a"], "overrides": {"b": False}},
                          r"overrides\['b'\] must be an int"),
                         *(({"schema_version": 1, "max_file_loc": 1, "include": [glob]}, "include entry")
                           for glob in ("", "/a", "a\\b", "a//b", "./a", "a/../b", "a/", 3, "[z-a].py", "[a--z]", "a[b", "[!]", "[]"))):
            with self.subTest(doc=doc), self.assertRaisesRegex(ValueError, why):
                structure_check.parse_config(doc)
        for text in ('{"schema_version": 1, "schema_version": 1}', '{"max_file_loc": NaN}', "{"):
            with self.assertRaises(ValueError):
                structure_check.config_from_text(text, "c")

    def test_git_relative_ratchet_grandfathers_shrinks_and_flags_growth_and_new_files(self) -> None:
        self.assertEqual(self.report("--no-base")["violations"],
                         [{"path": "src/a.py", "loc": 20, "limit": 10, "base_loc": None}])
        clean = self.report("--base", "HEAD")
        self.assertEqual((clean["code"], clean["ok"], clean["violations"], clean["checked_files"]), (0, True, [], 2))
        self.assertEqual(clean["grandfathered"], [{"path": "src/a.py", "loc": 20, "limit": 10, "base_loc": 20}])
        _write(self.repo, "src/a.py", SOURCE[:-7])  # 19 lines: shrinking stays grandfathered
        self.assertEqual(self.check("--base", "HEAD")[:2], (0, "structure_check: 2 files checked, no violations "
                                                                "(1 grandfathered)\n"))
        _write(self.repo, "src/a.py", SOURCE + "more\n")
        _write(self.repo, "src/new.py", "y\n" * 11)
        _write(self.repo, ".factonio/huge.py", "z\n" * 99)  # excluded
        _write(self.repo, "notes.txt", "n\n" * 99)  # not included
        code, out, _ = self.check("--base", "HEAD")
        self.assertEqual((code, out), (1, "src/a.py: 21 lines > limit 10 (grew from 20)\n"
                                          "src/new.py: 11 lines > limit 10 (new file)\n"))
        with _env(FACTONIO_BASE_REF="HEAD"), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(structure_check.main(["--root", str(self.repo), "--json"]), 1)
        self.assertEqual(json.loads(stdout.getvalue())["base"], _git(self.repo, "rev-parse", "HEAD"))

    def test_config_may_only_tighten_against_the_merge_base(self) -> None:
        cases = (({"max_file_loc": 11}, ["max_file_loc raised from 10 to 11",
                                         "effective limit raised for src/a.py (10 -> 11), src/small.py (10 -> 11)"]),
                 ({"include": ["src/**/*.py"]}, ["include glob '**/*.py' removed"]),
                 ({"exclude": [".factonio/**", "src/a.py"]}, ["exclude glob 'src/a.py' added"]),
                 ({"overrides": {"src/a.py": 25}}, ["new override 'src/a.py' raises its limit from 10 to 25",
                                                    "effective limit raised for src/a.py (10 -> 25)"]))
        for change, failures in cases:
            with self.subTest(change=change):
                _write(self.repo, ".factonio/structure.json", _structure_config(**change))
                got = self.report("--base", "HEAD")
                self.assertEqual((got["code"], got["ratchet_failures"]), (1, failures))
        _write(self.repo, ".factonio/structure.json", _structure_config(overrides={"src/a.py": 25, "x/*.py": 5}))
        _commit_all(self.repo, "overrides")
        for overrides, failures in (({"x/*.py": 5}, ["override 'src/a.py' removed"]),
                                    ({"src/a.py": 26, "x/*.py": 5}, ["override 'src/a.py' raised from 25 to 26",
                                                                     "effective limit raised for src/a.py (25 -> 26)"]),
                                    ({"src/a.py": 20, "x/*.py": 4, "src/*.py": 3}, [])):
            _write(self.repo, ".factonio/structure.json", _structure_config(overrides=overrides))
            self.assertEqual(self.report("--base", "HEAD")["ratchet_failures"], failures)
        self.assertEqual(self.report("--no-base")["ratchet_failures"], [])
        many = {f"m{i}.py": "x\n" for i in range(12)}
        for rel, text in many.items():
            _write(self.repo, rel, text)
        _write(self.repo, ".factonio/structure.json", _structure_config(max_file_loc=99))
        raised = self.report("--base", "HEAD")["ratchet_failures"][-1]
        self.assertTrue(raised.endswith(" and 4 more"), raised)

    def test_new_overrides_are_ratcheted_independently_of_the_current_files(self) -> None:
        _write(self.repo, ".factonio/structure.json", _structure_config(overrides={"legacy/*.py": 30}))
        _commit_all(self.repo, "legacy override")
        for overrides, failures in (
                ({"legacy/*.py": 30, "legacy/**/*.py": 30},
                 ["new override 'legacy/**/*.py' (30) exceeds the base max_file_loc 10"]),
                ({"legacy/*.py": 30, "src/core/*.py": 5}, []),
                ({"legacy/*.py": 30, "legacy/old.py": 20, "src/x.py": 10}, []),
                ({"legacy/*.py": 30, "legacy/old.txt": 11}, ["new override 'legacy/old.txt' raises its limit from 10 to 11"]),
                ({"legacy/*.py": 30, "legacy/s*/*.py": 30, "*/a.py": 20},
                 ["new override '*/a.py' (20) exceeds the base max_file_loc 10",
                  "new override 'legacy/s*/*.py' (30) exceeds the base max_file_loc 10",
                  "effective limit raised for src/a.py (10 -> 20)"])):
            with self.subTest(overrides=overrides):
                _write(self.repo, ".factonio/structure.json", _structure_config(overrides=overrides))
                got = self.report("--base", "HEAD")
                self.assertEqual((got["code"], got["ratchet_failures"]), (1 if failures else 0, failures))
        _write(self.repo, ".factonio/structure.json", _structure_config(overrides={"src/core/**/*.py": 5, "x.py": 3}))
        _commit_all(self.repo, "strict override")
        for added, failures in (
                ({"src/core/*.py": 8}, ["new override 'src/core/*.py' (8) may loosen stricter override "
                                        "'src/core/**/*.py' (5)"]),
                ({"*.py": 4}, ["new override '*.py' (4) may loosen stricter override 'x.py' (3)"]),
                ({"lib/*/x.py": 4, "src/core/*.py": 5, "src/core/a.py": 5, "y.py": 9}, [])):
            with self.subTest(added=added):
                _write(self.repo, ".factonio/structure.json",
                       _structure_config(overrides={"src/core/**/*.py": 5, "x.py": 3, **added}))
                got = self.report("--base", "HEAD")
                self.assertEqual((got["code"], got["ratchet_failures"]), (1 if failures else 0, failures))

    def test_base_trees_are_never_grandfathered_and_missing_base_blobs_fail_closed(self) -> None:
        for i in range(12):  # `git show` of this tree lists 14 lines, more than the 11-line file replacing it
            _write(self.repo, f"src/d.py/c{i}.py", "x\n")
        _commit_all(self.repo, "directory")
        shutil.rmtree(self.repo / "src/d.py")
        _write(self.repo, "src/d.py", "y\n" * 11)
        got = self.report("--base", "HEAD")
        self.assertEqual((got["code"], got["violations"]), (1, [{"path": "src/d.py", "loc": 11, "limit": 10,
                                                                   "base_loc": None}]))
        blob = _git(self.repo, "rev-parse", "HEAD:.factonio/structure.json")
        (self.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        code, out, err = self.check("--base", "HEAD")
        self.assertEqual((code, out), (2, ""))
        self.assertRegex(err, rf"^structure_check: git cat-file blob {blob} failed")
        self.assertEqual(structure_check._sarif_result("file-loc", "a\udcff b.py", "m", False)["locations"][0]
                         ["physicalLocation"]["artifactLocation"]["uri"], "a%FF%20b.py")

    def test_sarif_is_owner_only_deterministic_and_parsed_by_the_host(self) -> None:
        _write(self.repo, "src/new.py", "y\n" * 11)
        _write(self.repo, ".factonio/structure.json", _structure_config(max_file_loc=10, include=["src/**/*.py"]))
        (self.repo / "build").mkdir()
        alias = self.tmp / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        out = alias / "build" / "structure.sarif"
        self.assertEqual(self.check("--base", "HEAD", "--sarif", str(out))[0], 1)
        sarif = self.repo / "build" / "structure.sarif"
        first = sarif.read_bytes()
        self.assertEqual(sarif.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.check("--base", "HEAD", "--sarif", str(sarif))[0], 1)
        self.assertEqual(sarif.read_bytes(), first)
        results = [(r["ruleId"], r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
                    r["message"]["text"], [s["status"] for s in r.get("suppressions", [])])
                   for r in json.loads(first)["runs"][0]["results"]]
        self.assertEqual(results, [
            ("file-loc", "src/a.py", "src/a.py: 20 lines > limit 10 (grandfathered, was 20)", ["accepted"]),
            ("file-loc", "src/new.py", "src/new.py: 11 lines > limit 10 (new file)", []),
            ("structure-ratchet", ".factonio/structure.json", "include glob '**/*.py' removed", [])])
        metrics = SarifReportParser().parse(first).metrics
        self.assertEqual((metrics["error_count"], metrics["suppressed_count"]), (2, 1))

    def test_unsafe_inputs_exit_2_without_a_traceback(self) -> None:
        (self.repo / "build/sub").mkdir(parents=True)
        (self.repo / "link").symlink_to(self.repo / "build", target_is_directory=True)
        (self.repo / "cfgdir").mkdir()
        os.mkfifo(self.repo / "fifo")
        (self.repo / "dangling.json").symlink_to("missing.json")
        for argv in (["--sarif", str(self.repo / "link/sub/out.sarif")], ["--sarif", str(self.tmp / "out.sarif")],
                     ["--sarif", str(self.repo / "missing/out.sarif")], ["--sarif", str(self.repo / "link")],
                     ["--config", str(self.repo / "cfgdir")], ["--config", str(self.repo / "fifo")],
                     ["--config", str(self.repo / "dangling.json")], ["--config", str(self.repo / "nope.json")],
                     ["--base", "no-such-ref"], ["--base=-x"]):
            with self.subTest(argv=argv):
                code, out, err = self.check("--no-base" if argv[0] == "--sarif" else "--json", *argv)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.startswith("structure_check: ") and "Traceback" not in err, err)
        self.assertFalse(any(p.suffix == ".sarif" for p in self.repo.rglob("*")))
        plain = self.tmp / "plain"
        for root, change in ((self.repo, {"include": ["[z-a].py"]}), (plain, {"include": ["[z-a].py"]}),
                             (self.repo, {"exclude": ["[z-a].py"]}),
                             (self.repo, {"include": ["none/*.py"], "overrides": {"[z-a].py": 5}})):
            with self.subTest(root=root, change=change):
                _write(root, ".factonio/structure.json", _structure_config(**change))
                proc = subprocess.run([sys.executable, "-I", str(TEMPLATES / "structure_check.py"), "--no-base"],
                                      cwd=root, capture_output=True, text=True, check=False)
                self.assertEqual((proc.returncode, proc.stdout), (2, ""))
                self.assertRegex(proc.stderr, r"^structure_check: .*'\[z-a\]\.py' is not a valid glob: ")
                self.assertNotIn("Traceback", proc.stderr)
        _write(self.repo, ".factonio/structure.json", _structure_config())
        _write(self.repo, "src/z.py", "ok\n")
        (self.repo / "src/link.py").symlink_to(self.repo / "src/a.py")  # symlinks are skipped, never followed
        self.assertEqual(self.report("--no-base")["checked_files"], 3)
        for data in (b"caf\xe9\n", b"a\x00b\n"):
            (self.repo / "src/z.py").write_bytes(data)
            proc = subprocess.run([sys.executable, "-I", str(TEMPLATES / "structure_check.py"), "--no-base"],
                                  cwd=self.repo, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 2)
            self.assertRegex(proc.stderr, r"^structure_check: src/z\.py (is not valid UTF-8|contains a NUL byte)")

    def test_outside_git_a_bounded_walk_skips_dot_git_and_symlinks(self) -> None:
        plain = self.tmp / "plain"
        _write(plain, "src/big.py", "x\n" * 11)
        _write(plain, ".git/hooks/huge.py", "x\n" * 99)
        _write(plain, ".factonio/structure.json", _structure_config())
        (plain / "src/alias").symlink_to(self.repo / "src", target_is_directory=True)
        stdout = io.StringIO()
        with _env(), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(structure_check.main(["--root", str(plain), "--json"]), 1)
            self.assertEqual(structure_check.main(["--root", str(plain), "--base", "main"]), 2)
        self.assertEqual(json.loads(stdout.getvalue().split("\n}\n")[0] + "\n}")["violations"],
                         [{"path": "src/big.py", "loc": 11, "limit": 10, "base_loc": None}])

    def test_unreadable_directory_fails_closed_inside_and_outside_git(self) -> None:
        plain = self.tmp / "plain"
        for root in (plain, self.repo):  # untracked in git: git ls-files only warns and exits 0
            blocked = root / "src/blocked"
            _write(root, "src/blocked/oversized.py", "a\nb\n")
            _write(root, ".factonio/structure.json", _structure_config(max_file_loc=1, include=["src/blocked/*.py"]))
            argv = [sys.executable, "-I", str(TEMPLATES / "structure_check.py"), "--no-base", "--json"]
            proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False)
            self.assertEqual((proc.returncode, json.loads(proc.stdout)["checked_files"]), (1, 1), proc.stderr)
            blocked.chmod(0o000)
            try:
                if os.geteuid() == 0 or os.access(blocked, os.R_OK):
                    self.skipTest("permission bits do not restrict this user")
                proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False)
            finally:
                blocked.chmod(0o700)
            with self.subTest(root=root.name):
                self.assertEqual((proc.returncode, proc.stdout), (2, ""))
                self.assertRegex(proc.stderr, r"^structure_check: .*src/blocked")
                self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
