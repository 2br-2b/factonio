"""Mechanical Verification failure evidence comes from what actually ran and failed, never from the final status
alone: a flaky hook's failing attempt carries the diagnostic, a hook refused before its command (cache
configuration, host lock, preexisting report) leaves no private log and no ``failure_log_ref``, and a command that ran
without its output captured stays ``unavailable`` (`factonio.harness.failure_log`)."""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

DIAG = "x.py:1: error: actual failure"
FLAKY = f"if [ -f flag ]; then printf 'all good\\n'; exit 0; else touch flag; printf '{DIAG}\\n'; exit 1; fi"


def _store(home: Path) -> Path:
    return home / "plugin-data" / "factonio" / "mv-failures"


def _run_in(root: Path, hook: dict[str, Any], *, scheduled: bool = False, timeout: int = 10) -> dict[str, Any]:
    """One real hook run in ``root`` (the result `run_harness_hooks` reports for it)."""
    from factonio.harness.runtime import _execute_hook

    return _execute_hook({"kind": "custom", "optional": False, **hook}, root, timeout, None,
                         (str(root / "cache" / hook["name"]), None), None, scheduled=scheduled)


def _run(root: Path, hook: dict[str, Any], **kw: Any) -> tuple[dict[str, Any], Any]:
    """``(entry, failed)``: `_run_in` under an open collector, then `failed_hook_runs` of its result."""
    from factonio.harness.failure_log import collect_hook_runs, failed_hook_runs

    with collect_hook_runs() as runs:
        entry = _run_in(root, hook, **kw)
    return entry, failed_hook_runs(runs, {"hook_results": {"results": [entry]}})


def _fields(failed: Any) -> dict[str, str]:
    from factonio.harness.failure_log import failure_log_fields

    return failure_log_fields("b" * 40, failed)


@contextlib.contextmanager
def _workdir() -> Iterator[tuple[Path, Path]]:
    with isolated_hermes_home() as home, tempfile.TemporaryDirectory() as tmp:
        yield home, Path(tmp)


class TestFlakyDiagnostic(unittest.TestCase):
    def test_fail_then_pass_keeps_the_failing_attempts_diagnostic(self):
        from factonio.harness.failure_log import with_full_streams
        from factonio.harness.mechanical_checks import hook_evidence
        from factonio.harness.mechanical_verify import failing_hook_error

        with _workdir() as (home, root):
            entry, failed = _run(root, {"name": "flake", "command": FLAKY, "flake_runs": 2})
            self.assertEqual((entry["ok"], entry["exit_code"], entry["stdout"]), (False, 0, "all good\n"))
            result = hook_evidence(with_full_streams({"hook_results": {"results": [entry]}}, failed))[1][0]
            self.assertEqual(result["output_excerpt"], DIAG)
            self.assertIn(f": {DIAG}", failing_hook_error(result) or "")
            log = json.loads((_store(home) / f"{_fields(failed)['failure_log_ref']}.json").read_text())
            hook = log["hooks"][0]
            self.assertEqual((hook["exit_code"], hook["stdout"]), (1, f"{DIAG}\n"))
            self.assertEqual([(a["exit_code"], a["stdout"]) for a in hook["attempts"]],
                             [(1, f"{DIAG}\n"), (0, "all good\n")])
            self.assertEqual(set(hook["attempts"][0]), {"exit_code", "timed_out", "stdout", "stderr"})


class TestRefusedHooks(unittest.TestCase):
    def _assert_no_log(self, home: Path, root: Path, entry: dict[str, Any], failed: Any) -> None:
        self.assertIs(entry["ok"], False)
        self.assertEqual((failed, _fields(failed)), ([], {}))
        self.assertFalse((root / "RAN").exists(), "the command never ran")
        self.assertFalse(_store(home).exists())

    def test_cache_configuration_refusal(self):
        with _workdir() as (home, root), mock.patch("factonio.harness.runtime.hook_cache_vars",
                                                   side_effect=ValueError("bad cache configuration")):
            self._assert_no_log(home, root, *_run(root, {"name": "cache", "command": "touch RAN; exit 1"}))

    def test_host_lock_refusal(self):
        from factonio.harness.runtime_parts.host_lock import HostLockUnavailable

        with _workdir() as (home, root), mock.patch("factonio.harness.runtime.host_hook_lock",
                                                   side_effect=HostLockUnavailable("busy")):
            self._assert_no_log(home, root, *_run(root, {"name": "lock", "command": "touch RAN; exit 1"},
                                                  scheduled=True))

    def test_preexisting_report_refusal_on_every_attempt(self):
        hook = {"name": "rep", "command": "touch RAN; exit 1", "flake_runs": 2,
                "report": {"parser": "sarif", "path": "out.sarif"}}
        with _workdir() as (home, root):
            (root / "out.sarif").write_text("{}", encoding="utf-8")
            self._assert_no_log(home, root, *_run(root, hook))

    def test_a_refused_hook_beside_an_executed_failure_logs_only_the_executed_one(self):
        from factonio.harness.failure_log import collect_hook_runs, failed_hook_runs

        with _workdir() as (_, root), collect_hook_runs() as runs:
            (root / "out.sarif").write_text("{}", encoding="utf-8")
            entries = [_run_in(root, {"name": "rep", "command": "exit 1",
                                      "report": {"parser": "sarif", "path": "out.sarif"}}),
                       _run_in(root, {"name": "real", "command": "printf boom >&2; exit 2"})]
            failed = failed_hook_runs(runs, {"hook_results": {"results": entries}})
        self.assertEqual([(r["name"], r["diagnostic"]["exit_code"], r["diagnostic"]["stderr"]) for r in failed],
                         [("real", 2, "boom")])


class TestExecutedButUncaptured(unittest.TestCase):
    def test_a_real_failure_without_captured_output_is_unavailable(self):
        with _workdir() as (home, root), mock.patch("factonio.harness.failure_log.capture_full_streams",
                                                   lambda: contextlib.nullcontext([])):
            entry, failed = _run(root, {"name": "real", "command": "touch RAN; exit 1"})
            self.assertTrue((root / "RAN").exists())
            self.assertEqual((entry["exit_code"], failed, _fields(failed)), (1, None, {"failure_log_ref": "unavailable"}))
            self.assertFalse(_store(home).exists())

    def test_a_timed_out_command_ran_and_failed(self):
        with _workdir() as (_, root):
            entry, failed = _run(root, {"name": "slow", "command": "printf SLOW; sleep 5"}, timeout=1)
        self.assertIs(entry["ok"], False)
        self.assertEqual([(r["diagnostic"]["timed_out"], r["diagnostic"]["stdout"]) for r in failed or []],
                         [(True, "SLOW")])


if __name__ == "__main__":
    unittest.main()
