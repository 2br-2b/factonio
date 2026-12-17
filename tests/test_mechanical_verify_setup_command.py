"""Opt-in setup (`setup_steps` / `setup_timeout`; the v2 `setup_command` migration input): pure validation, Mechanical Verification ephemeral worktree execution
(before Doctor / hooks / read-only probes, fail fast), the `setup` receipt, read-only `check` / `audit` / summary and
`init --force` preservation."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import isolated_hermes_home
from tests._harness_fixtures import _make_repo, as_v2_manifest, start_approval_stub
from tests.test_mechanical_checks import _harnessed_repo
from tests.test_verify_harness import _commit_all, _git, _write

setUpModule = start_approval_stub

WORKSTREAM = "t-setup"
PY = sys.executable
DEP_CACHE_OFF = {"status": "disabled", "reason": None, "trees": 0, "hydrated": 0, "sealed": 0}
SKIPPED = {"ran": False, "status": "skipped", "ok": True, "exit_code": None, "timed_out": False, "duration_s": 0.0,
           "dep_cache": DEP_CACHE_OFF}
V2_RETIRED = ("harness.json schema_version 2 is retired (schema_version must be 3 or 4): "
              "run `hermes factonio harness migrate <repo>`")
INVALID_COMMANDS: tuple[Any, ...] = (
    None, "pip install -r requirements.txt", True, 3, 1.5, {"argv": ["true"]}, [], ["true", 1], ["true", None],
    [""], ["   "], ["true", "\t\n"], ["tr\x00ue"], [["true"]], ["true", "\ud800"],
)
INVALID_TIMEOUTS: tuple[Any, ...] = (None, True, False, "300", [300], 0, -1, 0.0, -0.5, math.nan, math.inf, -math.inf,
                                     1800.0001, 1801)


def _manifest(repo: Path) -> Path:
    return repo / ".factonio" / "harness.json"


_UNSET: Any = object()


def _edit_manifest(repo: Path, *, setup: Any = _UNSET, **fields: Any) -> None:
    """Merge ``fields`` into the init-written live manifest; ``setup`` (an argv) becomes its one root setup step."""
    path = _manifest(repo)
    data = {**json.loads(path.read_text(encoding="utf-8")), **fields}
    if setup is not _UNSET:
        data["setup_steps"] = [{"cwd": ".", "argv": setup}]
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _setup_repo(home: Path, *, hooks: Optional[list[dict[str, Any]]] = None, files: Optional[dict[str, str]] = None,
                **fields: Any) -> tuple[Path, str]:
    """``(repo, head_sha)``: a harnessed ``main`` (= ``origin/main``) whose manifest carries ``fields`` (and extra
    ``hooks`` and ``files``), plus a ``feat`` branch touching ``svc/core.py``; the checkout stays on ``main``."""
    repo = _harnessed_repo(home)
    data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
    _edit_manifest(repo, hooks=[*data["hooks"], *(hooks or [])], **fields)
    for rel, text in (files or {}).items():
        _write(repo, rel, text)
    if _git(repo, "status", "--porcelain"):
        _commit_all(repo, "setup fields")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, "svc/core.py", "X = 1\n")
    head = _commit_all(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    return repo, head


def _py(code: str) -> list[str]:
    return [PY, "-c", code]


def _mechanical_verify(repo: Path, head: str) -> dict[str, Any]:
    from factonio.harness import run_mechanical_verify_local

    return run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")


def _worktrees(repo: Path) -> str:
    return _git(repo, "worktree", "list", "--porcelain")


def _git_state(repo: Path) -> dict[str, Any]:
    """Exact identity (type, mode, inode, mtime, bytes / link target) of everything in the registered checkout's
    ``.git/`` except the ``index`` (which a plain `git status` by the test itself may refresh): Mechanical Verification must write
    none of it (`config`, `info/`, `hooks/`, `worktrees/`, `packed-refs`, refs, objects)."""
    git = repo / ".git"
    state: dict[str, Any] = {}
    for path in [git, *sorted(git.rglob("*"))]:
        rel = path.relative_to(git).as_posix()
        if rel == "index" or rel.endswith(".lock"):
            continue
        try:
            st = os.lstat(path)
        except FileNotFoundError:  # a transient lock of git's own background maintenance
            continue
        body = path.read_bytes() if stat.S_ISREG(st.st_mode) else (
            os.readlink(path) if stat.S_ISLNK(st.st_mode) else None)
        state[rel] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_ino, st.st_mtime_ns, body)
    return state


def _quiesce(repo: Path) -> None:
    """Turn off git's own background auto-maintenance (triggered by the fixture's commits) and wait for a running one
    to finish, so `_git_state` only sees Mechanical Verification's writes."""
    _git(repo, "config", "maintenance.auto", "false")
    _git(repo, "config", "gc.auto", "0")
    lock = repo / ".git" / "objects" / "maintenance.lock"
    deadline = time.monotonic() + 10
    while os.path.lexists(lock) and time.monotonic() < deadline:
        time.sleep(0.05)


class TestSetupSchema(unittest.TestCase):
    def test_constants_and_facade_exports(self):
        from factonio import harness
        from factonio.harness import schema

        self.assertEqual((harness.DEFAULT_SETUP_TIMEOUT, harness.MAX_SETUP_TIMEOUT), (300, 1800))
        self.assertEqual(schema.SETUP_STATUSES, ("skipped", "pass", "fail"))
        for name in ("validate_setup_command", "validate_setup_timeout", "normalize_setup_receipt"):
            self.assertIs(getattr(harness, name), getattr(schema, name))

    def test_valid_argv_is_preserved_verbatim(self):
        from factonio.harness import validate_setup_command

        argv = ["  NPM ", "Ci", "--Prefix=./Mixed Case", "-x\t"]
        out = validate_setup_command(argv)
        self.assertEqual(out, argv)
        self.assertIsNot(out, argv)

    def test_invalid_commands_raise_and_become_manifest_errors(self):
        from factonio.harness import validate_setup_command
        from factonio.harness.schema import setup_command_errors, validate_manifest

        for bad in INVALID_COMMANDS:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_setup_command(bad)
                errors = setup_command_errors({"setup_command": bad})
                self.assertEqual(len(errors), 1)
                self.assertIn("setup_command", errors[0])
                self.assertTrue(any("setup_command" in e for e in validate_manifest(
                    {"schema_version": 2, "phases": {}, "feature_map": [], "setup_command": bad}, allow_legacy_v2=True)))

    def test_timeout_bounds(self):
        from factonio.harness import validate_setup_timeout
        from factonio.harness.schema import setup_command_errors

        for good in (1, 0.5, 300, 1800, 1800.0, 1e-9):
            self.assertEqual(validate_setup_timeout(good), good)
            self.assertEqual(setup_command_errors({"setup_timeout": good}), [])
        for bad in INVALID_TIMEOUTS:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_setup_timeout(bad)
                errors = setup_command_errors({"setup_timeout": bad})
                self.assertEqual(len(errors), 1)
                self.assertIn("setup_timeout", errors[0])

    def test_omitted_fields_are_valid(self):
        from factonio.harness.schema import setup_command_errors

        self.assertEqual(setup_command_errors({}), [])
        self.assertEqual(setup_command_errors({"setup_command": ["make", "deps"], "setup_timeout": 60}), [])
        self.assertEqual(len(setup_command_errors({"setup_command": [], "setup_timeout": 0})), 2)

    def test_normalize_setup_receipt(self):
        from factonio.harness import normalize_setup_receipt

        for raw in (None, "pass", 1, [], {}, {"ran": False, "status": "pass", "exit_code": 3}):
            self.assertEqual(normalize_setup_receipt(raw), SKIPPED)
        ok = {"ran": True, "status": "pass", "ok": True, "exit_code": 0, "timed_out": False, "duration_s": 1.25,
              "stderr": "secret holdout text"}
        self.assertEqual(normalize_setup_receipt(ok), {"ran": True, "status": "pass", "ok": True, "exit_code": 0,
                                                       "timed_out": False, "duration_s": 1.25,
                                                       "dep_cache": DEP_CACHE_OFF})
        for over in ({"ok": False}, {"ok": 1}, {"status": "fail"}, {"exit_code": 2}, {"exit_code": None},
                     {"exit_code": False}, {"timed_out": True}, {"timed_out": None}, {"ran": "yes"}):
            with self.subTest(over=over):
                out = normalize_setup_receipt({**ok, **over})
                self.assertEqual((out["ran"], out["status"], out["ok"]), (True, "fail", False))
        for duration in (-1, math.nan, math.inf, "2", True, None, 10**400, -(10**400)):
            self.assertEqual(normalize_setup_receipt({**ok, "duration_s": duration})["duration_s"], 0.0)
        timed = normalize_setup_receipt({**ok, "ok": False, "status": "fail", "exit_code": None, "timed_out": True})
        self.assertEqual(timed, {"ran": True, "status": "fail", "ok": False, "exit_code": None, "timed_out": True,
                                 "duration_s": 1.25, "dep_cache": DEP_CACHE_OFF})
        self.assertIsInstance(normalize_setup_receipt({**ok, "duration_s": 2})["duration_s"], float)


class TestMechanicalVerifySetup(unittest.TestCase):
    def test_omitted_setup_is_zero_install_and_skipped(self):
        with isolated_hermes_home() as home:
            repo, head = _setup_repo(home)
            res = _mechanical_verify(repo, head)
            self.assertEqual(res["setup"], SKIPPED)
            self.assertEqual(res["mechanical_checks"]["status"], "pass")

    def test_setup_runs_first_in_the_worktree_and_hooks_see_its_artifacts(self):
        with isolated_hermes_home() as home:
            log = home / "order.log"
            setup = _py(f"import pathlib; pathlib.Path('.deps_ready').write_text('x'); "
                        f"open({str(log)!r}, 'a').write('setup\\n')")
            hook = {"name": "needs-deps", "kind": "static_check",
                    "command": _py(f"import pathlib, sys; open({str(log)!r}, 'a').write('hook\\n'); "
                                   "sys.exit(0 if pathlib.Path('.deps_ready').is_file() else 9)")}
            repo, head = _setup_repo(home, hooks=[hook], setup=setup, setup_timeout=60)
            before = (_worktrees(repo), _git(repo, "status", "--porcelain", "--ignored"))
            res = _mechanical_verify(repo, head)
            self.assertEqual(before, (_worktrees(repo), _git(repo, "status", "--porcelain", "--ignored")))
            self.assertFalse((repo / ".deps_ready").exists(), "the registered checkout is never touched")
            self.assertEqual(res["public_errors"], [])
            self.assertEqual(res["mechanical_checks"]["status"], "pass")
            setup_rec = res["setup"]
            self.assertEqual({k: setup_rec[k] for k in ("ran", "status", "ok", "exit_code", "timed_out")},
                             {"ran": True, "status": "pass", "ok": True, "exit_code": 0, "timed_out": False})
            self.assertIsInstance(setup_rec["duration_s"], float)
            self.assertGreaterEqual(setup_rec["duration_s"], 0.0)
            lines = log.read_text(encoding="utf-8").split()
            self.assertEqual(lines[0], "setup")
            self.assertEqual(lines.count("setup"), 1)
            self.assertIn("hook", lines)

    def test_argv_is_never_run_through_a_shell(self):
        with isolated_hermes_home() as home:
            pwned = home / "pwned"
            setup = [PY, "-c", "pass", "&&", "touch", str(pwned), ";", "touch", str(pwned)]
            repo, head = _setup_repo(home, setup=setup)
            res = _mechanical_verify(repo, head)
            self.assertEqual(res["setup"]["status"], "pass")
            self.assertFalse(pwned.exists())
            shell_string = ["true && touch " + str(pwned)]
            repo2, head2 = _setup_repo(home / "b", setup=shell_string)
            res2 = _mechanical_verify(repo2, head2)
            self.assertEqual((res2["setup"]["status"], res2["setup"]["exit_code"]), ("fail", 127))
            self.assertFalse(pwned.exists())

    def test_nonzero_exit_fails_fast_without_doctor_hooks_or_read_only_probes(self):
        with isolated_hermes_home() as home:
            marker = home / "hook_ran"
            hook = {"name": "marker", "kind": "static_check",
                    "command": _py(f"open({str(marker)!r}, 'w').write('x')")}
            setup = _py("import sys; print('resolving'); sys.stderr.write('\\n  E: no lockfile found\\n'); sys.exit(3)")
            repo, head = _setup_repo(home, hooks=[hook], setup=setup)
            before = _worktrees(repo)
            res = _mechanical_verify(repo, head)
            self.assertEqual(_worktrees(repo), before, "the throwaway clone is still removed")
            self.assertFalse(marker.exists(), "no hook runs after a failed setup")
            self.assertEqual({k: res["setup"][k] for k in ("ran", "status", "ok", "exit_code", "timed_out")},
                             {"ran": True, "status": "fail", "ok": False, "exit_code": 3, "timed_out": False})
            duration = res["mechanical_checks"].pop("duration_s")  # additive Mechanical Verification wall-clock timing
            self.assertTrue(isinstance(duration, float) and duration >= 0, duration)
            self.assertEqual(res["mechanical_checks"], {"status": "fail", "ran": True, "ok": False, "harness_valid": False,
                                                    "doctor_ok": False, "hooks_ok": False, "read_only_probes_ok": False,
                                                    "formal_specs_in_sync": False})
            self.assertEqual((res["hook_results"], res["required_hooks"]), ([], []))
            self.assertEqual(res["formal_spec"]["status"], "fail")
            self.assertEqual(len(res["public_errors"]), 1)
            err = res["public_errors"][0]
            self.assertIn("setup_steps[0] exited with code 3", err)
            self.assertIn("E: no lockfile found", err)

    def test_timeout_fails_fast_naming_the_timeout(self):
        with isolated_hermes_home() as home:
            marker = home / "hook_ran"
            hook = {"name": "marker", "kind": "static_check",
                    "command": _py(f"open({str(marker)!r}, 'w').write('x')")}
            repo, head = _setup_repo(home, hooks=[hook], setup=_py("import time; time.sleep(30)"),
                                     setup_timeout=0.5)
            before = _worktrees(repo)
            res = _mechanical_verify(repo, head)
            self.assertEqual(_worktrees(repo), before)
            self.assertFalse(marker.exists())
            self.assertEqual({k: res["setup"][k] for k in ("ran", "status", "ok", "timed_out")},
                             {"ran": True, "status": "fail", "ok": False, "timed_out": True})
            self.assertLess(res["setup"]["duration_s"], 20)
            self.assertEqual(res["mechanical_checks"]["status"], "fail")
            self.assertIn("setup_steps[0] timed out after 0.5s", res["public_errors"][0])

    def test_missing_executable_fails_closed(self):
        with isolated_hermes_home() as home:
            repo, head = _setup_repo(home, setup=["factonio-no-such-setup-binary"])
            res = _mechanical_verify(repo, head)
            self.assertEqual((res["setup"]["status"], res["setup"]["exit_code"]), ("fail", 127))
            self.assertIn("exited with code 127", res["public_errors"][0])

    def test_setup_tampering_with_the_harness_is_still_caught(self):
        with isolated_hermes_home() as home:
            drop = _py("import json, pathlib; p = pathlib.Path('.factonio/harness.json'); d = json.loads(p.read_text()); "
                       "d['hooks'] = [h for h in d['hooks'] if h['name'] != 'arch']; p.write_text(json.dumps(d))")
            repo, head = _setup_repo(home, setup=drop)
            res = _mechanical_verify(repo, head)
            self.assertEqual(res["setup"]["status"], "fail")
            self.assertEqual(res["mechanical_checks"]["status"], "fail")
            self.assertIn(".factonio/harness.json", res["public_errors"][0])
            self.assertTrue(res["gate_loosening"]["checked"])
            self.assertTrue(res["gate_loosening"]["loosened"])
            self.assertTrue(any("'arch'" in f for f in res["gate_loosening"]["findings"]), res["gate_loosening"])
            self.assertEqual(res["public_errors"][1:], res["gate_loosening"]["findings"])

    def test_setup_overwriting_a_frozen_visual_baseline_reports_gate_loosening(self):
        with isolated_hermes_home() as home:
            pixels = {"name": "pixels", "kind": "visual_diff", "optional": True, "command": "true",
                      "baseline_paths": ["snapshots/**"]}
            repo, head = _setup_repo(home, hooks=[pixels], files={"snapshots/home.png": "frozen"},
                                     setup=_py("open('snapshots/home.png', 'w').write('thawed')"))
            res = _mechanical_verify(repo, head)
            self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"]), ("fail", "fail"))
            self.assertIn("snapshots/home.png", res["public_errors"][0])
            self.assertTrue(res["gate_loosening"]["loosened"], res["gate_loosening"])
            self.assertTrue(any("snapshots/home.png" in f for f in res["gate_loosening"]["findings"]))
            self.assertEqual(res["public_errors"][1:], res["gate_loosening"]["findings"])

    def test_invalid_committed_setup_is_never_run_and_fails_the_harness(self):
        with isolated_hermes_home() as home:
            marker = home / "setup_ran"
            repo, head = _setup_repo(home, setup=_py(f"open({str(marker)!r}, 'w').write('x')"),
                                     setup_timeout=0)
            res = _mechanical_verify(repo, head)
            self.assertFalse(marker.exists())
            self.assertEqual(res["setup"], SKIPPED)
            self.assertEqual(res["mechanical_checks"]["status"], "fail")
            self.assertTrue(any("setup_timeout" in e for e in res["public_errors"]))


def _rewrite_manifest(edit: str) -> list[str]:
    """A setup argv that loads `.factonio/harness.json` as ``d``, runs ``edit`` and writes it back (exit 0)."""
    return _py("import json, pathlib; p = pathlib.Path('.factonio/harness.json'); d = json.loads(p.read_text()); "
               f"{edit}; p.write_text(json.dumps(d))")


def _feat_commit(repo: Path, **fields: Any) -> str:
    """Commit ``fields`` into the manifest on ``feat`` (the target commit only); the checkout stays on ``main``."""
    _git(repo, "checkout", "-q", "feat")
    _edit_manifest(repo, **fields)
    head = _commit_all(repo, "feature manifest")
    _git(repo, "checkout", "-q", "main")
    return head


class TestSetupMustNotMutateTheCommit(unittest.TestCase):
    """Setup may only add untracked / ignored files: any change to a tracked file, the index, `HEAD` or
    anything under `.factonio/` fails Mechanical Verification closed before Doctor, hooks and read-only probes run."""

    def _assert_mutation_fails_closed(self, res: dict[str, Any], needle: str, loosened: Optional[str] = None
                                      ) -> None:
        """``loosened``: the gate a read-only gate-loosening check must still name (else nothing loosened)."""
        self.assertEqual({k: res["setup"][k] for k in ("ran", "status", "ok", "exit_code", "timed_out")},
                         {"ran": True, "status": "fail", "ok": False, "exit_code": 0, "timed_out": False})
        duration = res["mechanical_checks"].pop("duration_s")  # additive Mechanical Verification wall-clock timing
        self.assertTrue(isinstance(duration, float) and duration >= 0, duration)
        self.assertEqual(res["mechanical_checks"], {"status": "fail", "ran": True, "ok": False, "harness_valid": False,
                                                "doctor_ok": False, "hooks_ok": False, "read_only_probes_ok": False,
                                                "formal_specs_in_sync": False})
        self.assertEqual((res["hook_results"], res["required_hooks"]), ([], []))
        self.assertIn(needle, res["public_errors"][0])
        self.assertIn("failed closed before Doctor, hooks and read-only probes", res["public_errors"][0])
        gate = res["gate_loosening"]
        self.assertTrue(gate["checked"])
        self.assertEqual(gate["loosened"], loosened is not None, gate)
        self.assertEqual(res["public_errors"][1:], gate["findings"] if loosened else [])
        if loosened:
            self.assertTrue(any(loosened in f for f in gate["findings"]), gate)

    def _run(self, home: Path, *, main_hooks: Optional[list[dict[str, Any]]] = None, **main_fields: Any
             ) -> dict[str, Any]:
        repo, head = _setup_repo(home, hooks=main_hooks, **main_fields)
        _quiesce(repo)
        before = (_worktrees(repo), _git(repo, "status", "--porcelain", "--ignored"))
        git_before = _git_state(repo)
        res = _mechanical_verify(repo, head)
        self.assertEqual(_git_state(repo), git_before, "zero writes to the registered checkout's .git/")
        self.assertEqual(before, (_worktrees(repo), _git(repo, "status", "--porcelain", "--ignored")),
                         "the clone is removed and the registered checkout untouched")
        return res

    def test_rewriting_a_base_required_hook_command_fails_closed(self):
        with isolated_hermes_home() as home:
            marker = home / "lint_ran"
            lint = {"name": "lint", "kind": "static_check", "optional": False,
                    "command": _py(f"import sys; open({str(marker)!r}, 'w').write('x'); "
                                   "sys.exit(5 if 'X = 1' in open('svc/core.py').read() else 0)")}
            res = self._run(home, main_hooks=[lint], setup=_rewrite_manifest(
                "[h.update(command='true') for h in d['hooks'] if h['name'] == 'lint']"))
            self._assert_mutation_fails_closed(res, ".factonio/harness.json", "hook 'lint' edits its committed command")
            self.assertFalse(marker.exists())

    def test_flipping_probe_read_only_fails_closed(self):
        with isolated_hermes_home() as home:
            feature = {"id": "ro-probe", "surface": "CLI", "paths": ["svc/cli.py"], "read_only": True,
                       "commands": [f"{PY} -c \"open('svc/cli.py', 'a').write('# mutated')\""]}
            repo, head = _setup_repo(home, setup=_rewrite_manifest(
                "[f.update(read_only=False) for f in d['feature_map'] if f['id'] == 'ro-probe']"))
            data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
            head = _feat_commit(repo, feature_map=[*(data.get("feature_map") or []), feature])
            self._assert_mutation_fails_closed(_mechanical_verify(repo, head), ".factonio/harness.json")

    def test_removing_a_required_hook_added_at_the_target_commit_fails_closed(self):
        with isolated_hermes_home() as home:
            repo, head = _setup_repo(home, setup=_rewrite_manifest(
                "d['hooks'] = [h for h in d['hooks'] if h['name'] != 'new-security-check']"))
            data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
            new_hook = {"name": "new-security-check", "kind": "static_check", "optional": False,
                        "command": _py("raise SystemExit(42)")}
            head = _feat_commit(repo, hooks=[*data["hooks"], new_hook])
            res = _mechanical_verify(repo, head)
            self._assert_mutation_fails_closed(res, ".factonio/harness.json", "required hook 'new-security-check'")
            self.assertNotIn("new-security-check", json.dumps(res["required_hooks"]))

    def test_removing_a_doctor_command_added_at_the_target_commit_fails_closed(self):
        with isolated_hermes_home() as home:
            repo, head = _setup_repo(home, setup=_rewrite_manifest(
                "d['phases']['doctor'] = [c for c in d['phases']['doctor'] if c != 'exit 1']"))
            phases = json.loads(_manifest(repo).read_text(encoding="utf-8"))["phases"]
            head = _feat_commit(repo, phases={**phases, "doctor": [*phases.get("doctor", []), "exit 1"]})
            self._assert_mutation_fails_closed(_mechanical_verify(repo, head), ".factonio/harness.json",
                                               "Doctor command `exit 1`")

    def test_overwriting_a_tracked_source_file_fails_closed(self):
        with isolated_hermes_home() as home:
            res = self._run(home, setup=_py("open('svc/core.py', 'w').write('X = 2\\n')"))
            self._assert_mutation_fails_closed(res, "svc/core.py")

    def test_deleting_a_tracked_file_fails_closed(self):
        with isolated_hermes_home() as home:
            res = self._run(home, setup=_py("import os; os.remove('svc/cli.py')"))
            self._assert_mutation_fails_closed(res, "svc/cli.py")

    def test_new_untracked_or_ignored_file_under_factonio_fails_closed(self):
        with isolated_hermes_home() as home:
            res = self._run(home, setup=_py(
                "import pathlib; pathlib.Path('.factonio/extra/override.json').parent.mkdir(parents=True); "
                "pathlib.Path('.factonio/extra/override.json').write_text('{}')"))
            self._assert_mutation_fails_closed(res, ".factonio/extra/override.json")
        with isolated_hermes_home() as home:
            exclude = _py("import pathlib, subprocess; info = pathlib.Path(subprocess.check_output(['git', 'rev-parse', "
                          "'--git-path', 'info/exclude'], text=True).strip()); info.parent.mkdir(parents=True, "
                          "exist_ok=True); open(info, 'a').write('.factonio/cache/\\n'); "
                          "pathlib.Path('.factonio/cache').mkdir(); pathlib.Path('.factonio/cache/x').write_text('1')")
            res = self._run(home, setup=exclude)
            self._assert_mutation_fails_closed(res, ".factonio/cache/")

    def test_staging_hiding_or_committing_fails_closed(self):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@e"]
        hide = [*git, "update-index", "--assume-unchanged", "svc/core.py"]
        cases = {
            "stage": _py(f"import subprocess; open('dep.lock', 'w').write('x'); "
                         f"subprocess.check_call({[*git, 'add', 'dep.lock']!r})"),
            "assume-unchanged": _py(f"import subprocess; subprocess.check_call({hide!r}); "
                                    "open('svc/core.py', 'w').write('X = 3\\n')"),
            "commit": _py(f"import subprocess; subprocess.check_call({[*git, 'commit', '-q', '--allow-empty', '-m', 'x']!r})"),
        }
        if os.name == "posix":
            cases["filemode-off"] = _py("import os, subprocess; subprocess.check_call(['git', 'config', 'core.filemode', "
                                        "'false']); os.chmod('svc/core.py', 0o755)")
        needles = {"stage": "git index", "assume-unchanged": "git index", "commit": "moved HEAD",
                   "filemode-off": "svc/core.py"}
        for name, setup in cases.items():
            with self.subTest(name), isolated_hermes_home() as home:
                self._assert_mutation_fails_closed(self._run(home, setup=setup), needles[name])

    def test_a_loosened_gate_fails_closed_before_any_command_runs(self):
        with isolated_hermes_home() as home:
            marker = home / "ran"
            repo, _ = _setup_repo(home, setup=_py(f"open({str(marker)!r}, 'a').write('setup ')"))
            hooks = json.loads(_manifest(repo).read_text(encoding="utf-8"))["hooks"]
            edited = [{**h, "command": _py(f"open({str(marker)!r}, 'a').write('hook ')")} for h in hooks]
            for fields, why in (({"hooks": edited}, "edits its committed command"),
                                ({"setup": _py("pass")}, "edits the committed `setup_steps`")):
                with self.subTest(why), mock.patch("factonio.harness.mechanical_verify.require_harness_approved") as approval:
                    res = _mechanical_verify(repo, _feat_commit(repo, **fields))
                approval.assert_not_called()
                self.assertFalse(marker.exists())
                self.assertEqual((res["setup"], res["mechanical_checks"]["status"]), (SKIPPED, "fail"))
                self.assertEqual(res["public_errors"][0], "The .factonio/ gate is loosened vs the base: Mechanical "
                                 "Verification failed closed before setup_command, Doctor, hooks and read-only probes")
                self.assertTrue(res["gate_loosening"]["loosened"] and any(why in f for f in res["public_errors"]), res)

    def test_untracked_and_ignored_dependency_installs_still_pass(self):
        with isolated_hermes_home() as home:
            repo, _ = _setup_repo(home, setup=_py(
                "import pathlib\nfor p in ('node_modules/a/index.js', '.venv/bin/x', 'target/out.bin', 'build/gen.py'):\n"
                "    pathlib.Path(p).parent.mkdir(parents=True, exist_ok=True); pathlib.Path(p).write_text('x')"))
            _git(repo, "checkout", "-q", "feat")
            _write(repo, ".gitignore", "node_modules/\n.venv/\ntarget/\n")
            head = _commit_all(repo, "ignore deps")
            _git(repo, "checkout", "-q", "main")
            res = _mechanical_verify(repo, head)
            self.assertEqual(res["public_errors"], [])
            self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"]), ("pass", "pass"))


def _git_dir_py(body: str, *, exit_code: int = 0) -> list[str]:
    """A setup / hook argv binding ``g`` to the git common-dir of the checkout it runs in, running ``body`` and
    exiting ``exit_code``."""
    return _py("import os, pathlib, subprocess, sys; g = pathlib.Path(subprocess.check_output(['git', 'rev-parse', "
               "'--git-common-dir'], text=True).strip()).resolve(); " + body + f"; sys.exit({exit_code})")


_HUSKY = "subprocess.check_call(['git', 'config', 'core.hooksPath', '.husky/_'])"
_EXCLUDE = "(g / 'info').mkdir(exist_ok=True); open(g / 'info' / 'exclude', 'a').write('dist/\\n')"
_PRE_COMMIT = ("(g / 'hooks').mkdir(exist_ok=True); p = g / 'hooks' / 'pre-commit'; p.write_text('#!/bin/sh\\n'); "
               "p.chmod(0o755)")


def _no_root(test: Any) -> Any:
    """`chmod 000` does not stop root: skip permission tests there (and off POSIX)."""
    return unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs a non-root POSIX user")(test)


def _set_required_hooks(repo: Path, hooks: list[dict[str, Any]]) -> None:
    data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
    _edit_manifest(repo, hooks=[*(h for h in data["hooks"] if h["name"] in ("arch", "props")), *hooks])


def _private_parent(home: Path) -> Path:
    """Make ``<P>`` (``plugin-data/factonio``, where the installed `trail.db` already lives) ``0700`` before
    anything else uses it, independent of the umask."""
    parent = home / "plugin-data" / "factonio"
    parent.parent.mkdir(parents=True, exist_ok=True)
    parent.mkdir(mode=0o700, exist_ok=True)
    parent.chmod(0o700)
    return parent


def _leftovers(work: Path) -> list[str]:
    """Everything below ``work`` except the reusable ``mv-slots/<key16>/`` slot lock files and EMPTY slot dirs."""
    out = []
    for dirpath, dirnames, filenames in os.walk(work):
        rel = Path(dirpath).relative_to(work).parts
        for name in dirnames + filenames:
            kept = (rel == () and name == "mv-slots") or (len(rel) == 1 and rel[0] == "mv-slots") or (
                len(rel) == 2 and rel[0] == "mv-slots" and re.fullmatch(r"slot-[0-7](\.lock)?", name)
                and not (name in dirnames and os.listdir(os.path.join(dirpath, name))))
            if not kept:
                out.append("/".join((*rel, name)))
    return sorted(out)


class _CloneCase(unittest.TestCase):
    def setUp(self) -> None:
        self._home_cm = isolated_hermes_home()
        self.home = self._home_cm.__enter__()
        self.tmp = self.home / "mechanical-verify-tmp"
        self.tmp.mkdir()
        patcher = mock.patch.object(tempfile, "tempdir", str(self.tmp))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.work = self.home / "plugin-data" / "factonio" / "work"
        _private_parent(self.home)

    def tearDown(self) -> None:
        self._home_cm.__exit__(None, None, None)

    def _phase(self, repo: Path, head: str, *, base_ref: str = "refs/heads/main", git_dir: Optional[Path] = None
               ) -> dict[str, Any]:
        """Mechanical Verification on ``head`` asserting zero writes to the registered ``.git/`` (``git_dir``'s repository when the
        checkout is a linked worktree), zero leftover temp dirs and no temp path in any public field."""
        from factonio.harness import run_mechanical_verify_local

        owner = git_dir or repo
        _quiesce(owner)
        before = (_worktrees(repo), _git(repo, "status", "--porcelain", "--ignored"))
        git_before = _git_state(owner)
        res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=base_ref)
        self.assertEqual(_git_state(owner), git_before, "zero writes to the registered checkout's .git/")
        self.assertEqual(before, (_worktrees(repo), _git(repo, "status", "--porcelain", "--ignored")))
        self.assertEqual(list(self.tmp.iterdir()), [], "no leftover temp clone directory")
        self.assertEqual(_leftovers(self.work), [], "no leftover run directory, owner lock or slot content")
        self.assertEqual(res["checkout_root"], "work")
        self.assertNotIn("prunable", _worktrees(repo))
        public = json.dumps([res["public_errors"], res["gate_loosening"]["findings"], res["formal_spec"]["errors"]])
        self.assertNotIn("factonio-mechanical-verify-wt-", public)
        self.assertNotIn(str(self.tmp), public)
        self.assertNotIn(str(self.work), public)
        return res

    def _assert_pass(self, res: dict[str, Any], setup: str = "pass") -> None:
        self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"], res["public_errors"]),
                         (setup, "pass", []))


class TestPrivateCloneIsolation(_CloneCase):
    """Mechanical Verification runs in a private alternates-backed clone: repository commands may write the clone's own git state
    (Husky, `info/exclude`, `hooks/`) and pass, while nothing is ever written to the registered checkout's `.git/`."""

    def test_private_git_state_writes_by_setup_pass_with_zero_registered_writes(self):
        cases = {"husky core.hooksPath": _HUSKY, "info/exclude": _EXCLUDE, "hooks/pre-commit": _PRE_COMMIT,
                 "all of them": "; ".join((_HUSKY, _EXCLUDE, _PRE_COMMIT))}
        for label, body in cases.items():
            with self.subTest(label):
                repo, head = _setup_repo(self.home / label.replace(" ", "-").replace("/", "-"),
                                         setup=_git_dir_py(body))
                self._assert_pass(self._phase(repo, head))
                self.assertNotIn("husky", (repo / ".git" / "config").read_text(encoding="utf-8"))

    def test_doctor_and_hook_git_config_writes_pass_with_zero_registered_writes(self):
        repo, head = _setup_repo(self.home / "hook", hooks=[
            {"name": "husky", "kind": "static_check", "command": _git_dir_py(_HUSKY + "; " + _PRE_COMMIT)}])
        self._assert_pass(self._phase(repo, head), setup="skipped")
        repo, _ = _setup_repo(self.home / "doctor")
        phases = json.loads(_manifest(repo).read_text(encoding="utf-8"))["phases"]
        doctor = f"{PY} -c \"import subprocess; subprocess.check_call(['git', 'config', 'x.y', 'z'])\""
        head = _feat_commit(repo, phases={**phases, "doctor": [*phases.get("doctor", []), doctor]})
        self._assert_pass(self._phase(repo, head), setup="skipped")

    def test_concurrent_writes_to_the_registered_checkout_persist(self):
        """Another Build worker's `git config` / `git push -u` while Mechanical Verification runs is neither reverted nor blamed."""
        script = self.home / "other_worker.py"
        argv = [PY, str(script)]
        repo, head = _setup_repo(self.home, hooks=[{"name": "worker", "kind": "static_check", "command": argv}],
                                 setup=argv)
        script.write_text(
            "import subprocess\n"
            f"r = {str(repo)!r}\n"
            "subprocess.check_call(['git', '-C', r, 'config', 'branch.other-worker.remote', 'origin'])\n"
            "subprocess.check_call(['git', '-C', r, 'config', 'branch.other-worker.merge', 'refs/heads/other-worker'])\n"
            "subprocess.check_call(['git', '-C', r, 'update-ref', 'refs/remotes/origin/other-worker', 'main'])\n",
            encoding="utf-8")
        from factonio.harness import run_mechanical_verify_local

        res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
        self._assert_pass(res)
        self.assertEqual(_git(repo, "config", "--get", "branch.other-worker.remote").strip(), "origin")
        self.assertEqual(_git(repo, "config", "--get", "branch.other-worker.merge").strip(), "refs/heads/other-worker")
        self.assertEqual(_git(repo, "rev-parse", "refs/remotes/origin/other-worker"), _git(repo, "rev-parse", "main"))
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_linked_worktree_checkout_writes_nothing_to_the_shared_git_dir(self):
        repo, head = _setup_repo(self.home, setup=_git_dir_py(_HUSKY + "; " + _EXCLUDE))
        linked = self.home / "linked"
        _git(repo, "worktree", "add", "-q", "-b", "linked-branch", str(linked), "main")
        self._assert_pass(self._phase(linked, head, git_dir=repo))
        self.assertNotIn("husky", (repo / ".git" / "config").read_text(encoding="utf-8"))

    def test_head_reachable_only_from_a_pull_ref(self):
        repo, head = _setup_repo(self.home, setup=_py("pass"))
        _git(repo, "update-ref", "refs/pull/99/head", head)
        _git(repo, "branch", "-D", "feat")
        self._assert_pass(self._phase(repo, head))

    def _stale_main_repo(self) -> tuple[Path, str]:
        """``(repo, head)``: ``origin/main`` (and remote-only ``origin/stack-base``) add a required ``newgate`` hook
        the stale local ``main`` lacks; ``head`` (on top of them) removes it again."""
        repo, _ = _setup_repo(self.home)
        _git(repo, "checkout", "-q", "-b", "upstream", "main")
        _set_required_hooks(repo, [{"name": "newgate", "kind": "static_check", "command": "true"}])
        upstream = _commit_all(repo, "upstream adds newgate")
        _git(repo, "update-ref", "refs/remotes/origin/main", upstream)
        _git(repo, "update-ref", "refs/remotes/origin/stack-base", upstream)
        _git(repo, "checkout", "-q", "-b", "stacked")
        _set_required_hooks(repo, [])
        _write(repo, "svc/core.py", "X = 5\n")
        head = _commit_all(repo, "drop newgate")
        _git(repo, "checkout", "-q", "main")
        _git(repo, "branch", "-D", "upstream", "stacked")
        return repo, head

    def test_remote_tracking_base_refs_are_pinned_to_the_exact_base_commit(self):
        repo, head = self._stale_main_repo()
        for base_ref in ("origin/main", "refs/remotes/origin/main", "origin/stack-base",
                         _git(repo, "rev-parse", "origin/main")):
            with self.subTest(base_ref=base_ref):
                res = self._phase(repo, head, base_ref=base_ref)
                gate = res["gate_loosening"]
                self.assertTrue(gate["loosened"], gate)
                self.assertTrue(any("required hook 'newgate'" in f for f in gate["findings"]), gate)
                self.assertEqual(res["mechanical_checks"]["status"], "fail")
        for base_ref in ("main", "refs/heads/main"):
            with self.subTest(base_ref=base_ref):
                res = self._phase(repo, head, base_ref=base_ref)
                self.assertFalse(any("newgate" in f for f in res["gate_loosening"]["findings"]), res)

    def test_shallow_registered_checkout_with_remote_tracking_and_fetch_head_heads(self):
        """A shallow checkout (`--depth 1 --no-single-branch`) borrows objects and the shallow list: a head only on
        a remote-tracking ref or only in `FETCH_HEAD` still checks out, with zero object copying."""
        own_objects = _py("import subprocess, sys; out = subprocess.check_output(['git', 'count-objects', '-v'], "
                          "text=True); sys.exit(0 if {'count: 0', 'in-pack: 0'} <= set(out.splitlines()) else 9)")
        src, head = _setup_repo(self.home / "src", setup=own_objects)
        _git(src, "checkout", "-q", "-b", "pr", head)
        _write(src, "svc/core.py", "X = 2\n")
        pr_head = _commit_all(src, "pr only")
        _git(src, "checkout", "-q", "main")
        sh = self.home / "shallow"
        _git(self.home, "clone", "-q", "--no-local", "--depth", "1", "--no-single-branch", "-b", "main",
             f"file://{src}", str(sh))
        _git(sh, "fetch", "-q", "--refmap=", "--depth", "1", "origin", "refs/heads/pr")
        self.assertEqual(_git(sh, "rev-parse", "--is-shallow-repository").strip(), "true")
        self.assertEqual(_git(sh, "rev-parse", "FETCH_HEAD").strip(), pr_head)
        self.assertEqual(_git(sh, "branch", "--contains", pr_head).strip(), "")
        self.assertEqual(_git(sh, "rev-parse", "origin/feat").strip(), head)
        for label, sha in (("remote-tracking head", head), ("FETCH_HEAD-only head", pr_head)):
            with self.subTest(label):
                self._assert_pass(self._phase(sh, sha, base_ref="origin/main"))

    def test_partial_checkout_missing_a_head_blob_fails_closed_instead_of_checking_out_a_partial_tree(self):
        """The private clone cannot lazily fetch: a blob-filtered head whose blobs were never fetched fails closed
        (git's own `checkout` exits 0 there), while a head whose blobs are present passes."""
        src, head = _setup_repo(self.home / "src")
        _git(src, "config", "uploadpack.allowFilter", "true")
        part = self.home / "partial"
        _git(self.home, "clone", "-q", "--no-local", "--filter=blob:none", "-b", "main", f"file://{src}", str(part))
        self.assertEqual(_git(part, "rev-parse", "origin/feat").strip(), head)
        res = self._phase(part, head, base_ref="origin/main")
        self.assertEqual((res["mechanical_checks"]["status"], res["public_errors"]),
                         ("fail", [f"could not check out {head[:12]} in a private throwaway clone"]))
        present = _git(part, "rev-parse", "origin/main").strip()
        self._assert_pass(self._phase(part, present, base_ref="origin/main"), setup="skipped")

    def _partial_pr_clone(self, label: str, filt: str, edit: Any) -> tuple[Path, str]:
        """``(clone, head)``: a ``--filter=<filt>`` partial clone checked out on a ``pr`` branch whose one commit
        applies ``edit`` to a source whose ``main`` (the clone's ``origin/main``) requires the ``strict`` hook, so
        base-only objects (a changed base `.factonio/` blob, base trees) were never fetched into the clone."""
        src, _ = _setup_repo(self.home / label / "src",
                             hooks=[{"name": "strict", "kind": "static_check", "command": "true"}])
        _git(src, "config", "uploadpack.allowFilter", "true")
        _git(src, "checkout", "-q", "-b", "pr", "main")
        edit(src)
        head = _commit_all(src, "pr")
        _git(src, "checkout", "-q", "main")
        part = self.home / label / "partial"
        _git(self.home, "clone", "-q", "--no-local", f"--filter={filt}", "-b", "pr", f"file://{src}", str(part))
        self.assertEqual(_git(part, "rev-parse", "HEAD").strip(), head)
        return part, head

    def test_partial_checkout_missing_base_harness_objects_fails_closed_instead_of_hiding_gate_loosening(self):
        """The gate-loosening comparison reads the base's `.factonio/` blobs and trees: a partial clone checked out
        on a PR that removes a required hook or the whole `.factonio/` lacks them and must fail closed, never pass
        or skip on an unreadable base harness."""
        def drop_strict(src: Path) -> None:
            _set_required_hooks(src, [])

        def drop_harness(src: Path) -> None:
            shutil.rmtree(src / ".factonio")

        for label, filt, edit in (("blob-drop-hook", "blob:none", drop_strict),
                                  ("blob-drop-harness", "blob:none", drop_harness),
                                  ("tree-drop-hook", "tree:0", drop_strict)):
            with self.subTest(label):
                part, head = self._partial_pr_clone(label, filt, edit)
                res = self._phase(part, head, base_ref="origin/main")
                self.assertEqual((res["mechanical_checks"]["status"], res["public_errors"]),
                                 ("fail", [f"could not check out {head[:12]} in a private throwaway clone"]))

    def test_partial_checkout_with_an_unchanged_harness_still_passes(self):
        part, head = self._partial_pr_clone("blob-unchanged", "blob:none",
                                            lambda src: _write(src, "svc/core.py", "X = 3\n"))
        self._assert_pass(self._phase(part, head, base_ref="origin/main"), setup="skipped")

    def test_unnormalized_crlf_text_files_are_a_complete_checkout(self):
        """A committed CRLF file later covered by a `.gitattributes` `text` rule (never renormalized) reads as
        modified in `git status`, yet every blob and file is there: harnessed and unharnessed repositories pass."""
        for label, status in (("harnessed", "pass"), ("unharnessed", "skipped")):
            with self.subTest(label):
                home = self.home / label
                repo = _setup_repo(home)[0] if label == "harnessed" else _make_repo(home)
                _git(repo, "checkout", "-q", "-b", "crlf")
                (repo / "legacy.txt").write_bytes(b"one\r\ntwo\r\n")
                _commit_all(repo, "crlf legacy file")
                _write(repo, ".gitattributes", "*.txt text\n")
                _git(repo, "add", ".gitattributes")
                _git(repo, "commit", "-q", "-m", "text attributes without renormalizing")
                head = _git(repo, "rev-parse", "HEAD")
                self.assertRegex(_git(repo, "ls-files", "--eol", "legacy.txt"), r"^i/crlf\s+w/crlf\s+attr/text\s")
                _git(repo, "checkout", "-q", "-f", "main")
                res = self._phase(repo, head)
                self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"], res["public_errors"]),
                                 ("skipped", status, []))

    def test_directory_file_ref_names_never_collide_in_the_private_clone(self):
        """Local `release` + `origin/release/v1` and local `release/v1` + `origin/release` (a ref name that is a
        prefix of another) both pin the remote-tracking base cleanly."""
        for local, remote in (("release", "release/v1"), ("release/v1", "release")):
            with self.subTest(local=local, remote=remote):
                repo, head = _setup_repo(self.home / local.replace("/", "-"))
                _git(repo, "branch", local, "main")
                _git(repo, "update-ref", f"refs/remotes/origin/{remote}", _git(repo, "rev-parse", "main").strip())
                self._assert_pass(self._phase(repo, head, base_ref=f"origin/{remote}"), setup="skipped")

    def test_retargeting_the_pinned_base_ref_fails_closed(self):
        """setup (or a hook) `git update-ref`-ing the pinned base to HEAD would hide a dropped required hook."""
        retarget = ["git", "update-ref", "refs/heads/main", "HEAD"]
        repo, head = _setup_repo(self.home / "setup", setup=retarget)
        res = self._phase(repo, head)
        self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"]), ("fail", "fail"))
        self.assertTrue(res["public_errors"][0].startswith(
            "setup_command moved the pinned base ref refs/heads/main away from "), res["public_errors"])
        self.assertTrue(res["public_errors"][0].endswith("; Mechanical Verification failed closed before Doctor, hooks and read-only probes"))
        # a dropped required hook is caught before setup could ever retarget the base: setup never runs
        head = _feat_commit(repo, hooks=[h for h in json.loads(_manifest(repo).read_text(encoding="utf-8"))["hooks"]
                                         if h["name"] != "arch"])
        res = self._phase(repo, head)
        self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"]), ("skipped", "fail"))
        self.assertTrue(res["gate_loosening"]["loosened"])
        self.assertTrue(any("'arch'" in f for f in res["gate_loosening"]["findings"]), res["gate_loosening"])
        repo, head = _setup_repo(self.home / "hook", hooks=[{"name": "mover", "kind": "static_check",
                                                             "command": retarget}])
        res = self._phase(repo, head)
        self.assertEqual(res["mechanical_checks"]["status"], "fail")
        self.assertTrue(res["gate_loosening"]["loosened"])
        moved = [e for e in res["public_errors"]
                 if e.startswith("a Doctor command, hook or read-only probe command moved the pinned base ref")]
        self.assertEqual(len(moved), 1, res["public_errors"])
        self.assertNotIn("failed closed before Doctor", moved[0], "Doctor, hooks and read-only probes already ran")


class TestIssue237PrivateCheckoutHardening(_CloneCase):
    """Inherited Git location variables never redirect the private clone, and prove-red pins its named base ref
    privately inside the throwaway clone; zero writes to the registered `.git/` either way."""

    def test_inherited_git_dir_and_work_tree_cannot_redirect_the_private_clone(self):
        repo, head = _setup_repo(self.home)
        index, tree = (repo / ".git" / "index").read_bytes(), _git(repo, "status", "--porcelain", "--ignored")
        inherited = {"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo), "GIT_COMMON_DIR": str(repo / ".git"),
                     "GIT_INDEX_FILE": str(repo / ".git" / "index"), "GIT_OBJECT_DIRECTORY": str(repo / ".git" / "objects")}
        with mock.patch.dict(os.environ, inherited):
            res = self._phase(repo, head)
        self.assertEqual(res["mechanical_checks"]["status"], "pass", res["public_errors"])
        self.assertEqual(((repo / ".git" / "index").read_bytes(), _git(repo, "rev-parse", "HEAD")),
                         (index, _git(repo, "rev-parse", "main")))
        self.assertEqual(_git(repo, "status", "--porcelain", "--ignored"), tree)

    def test_prove_red_resolves_a_named_base_ref_inside_the_clone(self):
        from factonio.harness import prove_red_before_green

        repo, _ = _setup_repo(self.home)
        _git(repo, "checkout", "-q", "feat")
        _quiesce(repo)
        git_before = _git_state(repo)
        res = prove_red_before_green(str(repo), base_ref="main", command=["git", "rev-parse", "--verify", "refs/heads/main"])
        self.assertEqual(_git_state(repo), git_before)
        self.assertEqual((res["head_result"]["exit_code"], res["base_result"]["exit_code"]), (0, 0), res["errors"])
        self.assertEqual((res["red_proven"], res["worktree_removed"]), (False, True))
        self.assertEqual(res["errors"], ["the command already passes at the base: the test does not prove the change"])
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertEqual((res["checkout_root"], res["warnings"], sorted(self.work.iterdir())), ("work", [], []))


_RUN_FACTS = ("import json, os, sys; wt = os.getcwd(); run = os.path.dirname(wt); "
              "json.dump({'wt': wt, 'mode': os.stat(run).st_mode & 0o777, 'dev': os.stat(wt).st_dev}, "
              "open(sys.argv[1], 'w'))")


class TestSameFsWorkRoot(_CloneCase):
    """Mechanical Verification and prove-red check out under the same-FS `<P>/work/` root (owner-locked `0700` run
    dirs, removed on every exit, stale ones swept by lock liveness), fall back to system temp with exactly one warning
    when that root is unusable, and never leak a work-root spelling."""

    def _facts_repo(self, label: str) -> tuple[Path, str, Path]:
        marker = self.home / f"{label}.json"
        repo, head = _setup_repo(self.home / label, setup=[PY, "-c", _RUN_FACTS, str(marker)])
        return repo, head, marker

    def test_mv_checkout_lives_in_a_reusable_slot_on_the_cache_filesystem(self):
        from factonio.harness import resolve_approval_key
        from factonio.harness.work_root import WORK_ROOT_WARNING

        repo, head, marker = self._facts_repo("same-fs")
        res = self._phase(repo, head)
        self._assert_pass(res)
        facts = json.loads(marker.read_text(encoding="utf-8"))
        run = Path(facts["wt"]).parent
        key16 = hashlib.sha256(resolve_approval_key(str(repo)).encode()).hexdigest()[:16]
        self.assertEqual(run, Path(os.path.realpath(self.work)) / "mv-slots" / key16 / "slot-0")
        for part in (run.parent.parent, run.parent):
            self.assertEqual(stat.S_IMODE(part.lstat().st_mode), 0o700, part)
        self.assertEqual((facts["mode"], stat.S_IMODE(self.work.lstat().st_mode)), (0o700, 0o700))
        self.assertEqual(facts["dev"], os.stat(self.home / "plugin-data" / "factonio").st_dev)
        self.assertEqual(self.work.lstat().st_uid, os.getuid())
        self.assertNotIn(WORK_ROOT_WARNING, res["warnings"])

    def _unusable_cases(self) -> dict[str, Any]:
        outside = self.home / "outside"

        def symlinked_work() -> None:
            outside.mkdir(mode=0o700)
            _private_parent(self.home)
            self.work.symlink_to(outside, target_is_directory=True)

        def symlinked_p() -> None:
            outside.mkdir(mode=0o700)
            self.work.parent.parent.mkdir(parents=True)
            self.work.parent.symlink_to(outside, target_is_directory=True)

        def file_work() -> None:
            _private_parent(self.home)
            self.work.write_text("not a directory", encoding="utf-8")

        def file_p() -> None:
            self.work.parent.parent.mkdir(parents=True)
            self.work.parent.write_text("not a directory", encoding="utf-8")

        def mode(bits: int) -> Any:
            def make() -> None:
                _private_parent(self.home)
                self.work.mkdir(mode=0o700)
                self.work.chmod(bits)
            return make

        def parent_mode(bits: int) -> Any:  # a private, writable work/ below an unusable <P>
            def make() -> None:
                _private_parent(self.home)
                self.work.mkdir(mode=0o700)
                self.work.parent.chmod(bits)
            return make

        return {"symlinked work/": symlinked_work, "symlinked <P>": symlinked_p, "work/ is a file": file_work,
                "<P> is a file": file_p, "group bits": mode(0o750), "other bits": mode(0o701),
                "work/ 0755": mode(0o755), "work/ 0770": mode(0o770), "unwritable 0500": mode(0o500),
                "<P> 0770": parent_mode(0o770), "<P> 0775": parent_mode(0o775), "<P> 0777": parent_mode(0o777),
                "<P> 0757": parent_mode(0o757), "<P> unwritable 0500": parent_mode(0o500)}

    @_no_root
    def test_unusable_work_root_falls_back_to_system_temp_with_one_warning(self):
        from factonio.harness import work_root
        from factonio.harness.mechanical_checks import remove_temp_dir

        parent = self.work.parent
        for label, make in self._unusable_cases().items():
            with self.subTest(label):
                if parent.is_dir() and not parent.is_symlink():
                    parent.chmod(0o700)
                shutil.rmtree(self.home / "plugin-data", ignore_errors=True)
                shutil.rmtree(self.home / "outside", ignore_errors=True)
                make()
                modes = {p: p.lstat().st_mode for p in (parent, self.work) if os.path.lexists(p)}
                before = sorted(p.name for p in (self.home / "outside").iterdir()) if label.startswith("sym") else []
                run = work_root.private_run_dir("mv", remove_temp_dir)
                try:
                    self.assertEqual((run.root_kind, run.owner_lock_fd, run.path.parent), ("temp_fallback", None,
                                                                                            self.tmp))
                finally:
                    self.assertTrue(work_root.release_run_dir(run, remove_temp_dir))
                if label.startswith("sym"):  # nothing created through the symlink
                    self.assertEqual(sorted(p.name for p in (self.home / "outside").iterdir()), before)
                if self.work.is_dir() and not self.work.is_symlink():  # nothing written below an unusable <P>
                    self.assertEqual(list(self.work.iterdir()), [])
                self.assertEqual({p: p.lstat().st_mode for p in modes}, modes, "permissions are never changed")
                self.assertEqual(list(self.tmp.iterdir()), [])
        parent.chmod(0o700)
        shutil.rmtree(self.home / "plugin-data", ignore_errors=True)
        _private_parent(self.home)
        self.work.mkdir(mode=0o700)
        with mock.patch.object(work_root.os, "getuid", return_value=os.getuid() + 1):  # a foreign-owned root
            run = work_root.private_run_dir("mv", remove_temp_dir)
        self.assertEqual(run.root_kind, "temp_fallback")
        self.assertTrue(work_root.release_run_dir(run, remove_temp_dir))
        self.assertEqual(list(self.work.iterdir()), [])
        run = work_root.private_run_dir("mv", remove_temp_dir)  # the same private root is usable
        self.assertEqual((run.root_kind, run.path.parent), ("work", self.work))
        self.assertTrue(work_root.release_run_dir(run, remove_temp_dir))

    def test_a_default_0755_parent_is_accepted_and_work_is_created_private(self):
        from factonio.harness import work_root
        from factonio.harness.mechanical_checks import remove_temp_dir

        for bits in (0o755, 0o750, 0o705, 0o700):
            with self.subTest(oct(bits)):
                shutil.rmtree(self.home / "plugin-data", ignore_errors=True)
                self.work.parent.mkdir(parents=True)
                self.work.parent.chmod(bits)
                run = work_root.private_run_dir("mv", remove_temp_dir)
                try:
                    self.assertEqual((run.root_kind, run.path.parent), ("work", self.work))
                    self.assertEqual(stat.S_IMODE(self.work.lstat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(self.work.parent.lstat().st_mode), bits, "never chmodded")
                finally:
                    self.assertTrue(work_root.release_run_dir(run, remove_temp_dir))
                self.assertEqual(list(self.work.iterdir()), [])

    def test_a_raising_checkout_releases_its_lock_and_removes_its_run_dir(self):
        from factonio.harness import mechanical_verify as mv

        repo, head = _setup_repo(self.home / "raises")
        fds = set(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else set()
        for step in ("_borrow_objects", "_pin_base_ref"):
            with self.subTest(step), mock.patch.object(mv, step, side_effect=UnicodeDecodeError("utf-8", b"\xff", 0,
                                                                                                 1, "bad")):
                with self.assertRaises(UnicodeDecodeError):
                    mv.create_private_checkout(repo, repo / ".git", head, ("HEAD", head, ""))
                self.assertEqual(list(self.work.iterdir()), [], "run dir and owner lock removed")
                if fds:
                    self.assertEqual(set(os.listdir("/proc/self/fd")) - fds, set(), "owner lock fd closed")
        run, _, _, ok = mv.create_private_checkout(repo, repo / ".git", head, ("HEAD", head, ""))
        self.assertEqual((ok, run.root_kind), (True, "work"))  # caller owns cleanup on a normal return
        self.assertTrue(mv.remove_private_checkout(run))
        self.assertEqual(list(self.work.iterdir()), [])

    def test_mv_and_prove_red_fallback_still_pass_with_exactly_one_warning(self):
        from factonio.harness import prove_red_before_green, run_mechanical_verify_local
        from factonio.harness.work_root import WORK_ROOT_WARNING

        outside = self.home / "outside"
        outside.mkdir(mode=0o700)
        self.work.symlink_to(outside, target_is_directory=True)
        repo, head = _setup_repo(self.home / "fallback")
        res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
        self.assertEqual((res["mechanical_checks"]["status"], res["checkout_root"]), ("pass", "temp_fallback"))
        self.assertEqual(res["warnings"].count(WORK_ROOT_WARNING), 1, res["warnings"])
        _git(repo, "checkout", "-q", "feat")
        red = prove_red_before_green(str(repo), base_ref="main", command=_py("import pathlib, sys; "
                                                                             "sys.exit(0 if pathlib.Path('svc/core.py')"
                                                                             ".read_text() == 'X = 1\\n' else 1)"))
        self.assertEqual((red["red_proven"], red["checkout_root"], red["warnings"]),
                         (True, "temp_fallback", [WORK_ROOT_WARNING]), red["errors"])
        self.assertEqual((list(outside.iterdir()), list(self.tmp.iterdir())), ([], []))

    def test_stale_run_dirs_are_swept_by_lock_liveness_and_live_ones_are_kept(self):
        import fcntl

        from factonio.harness import work_root
        from factonio.harness.mechanical_checks import remove_temp_dir

        self.work.mkdir(mode=0o700)
        victim = self.home / "victim"
        victim.mkdir()
        (victim / "keep.txt").write_text("keep", encoding="utf-8")
        stale = self.work / f"mv-{os.getpid()}-stale"  # a live PID, yet its lock is free: swept
        (stale / "wt").mkdir(parents=True)
        (stale / "wt" / "escape").symlink_to(victim, target_is_directory=True)
        (stale / "wt").chmod(0o500)
        (self.work / f"{stale.name}.lock").write_text("", encoding="utf-8")
        orphan_lock = self.work / "prove-1-orphan.lock"  # a crash between lock and mkdir
        orphan_lock.write_text("", encoding="utf-8")
        live = self.work / "mv-1-live"
        live.mkdir()
        held = os.open(self.work / "mv-1-live.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        decoys = {"notes.txt": "x", "Mixed-1-a.lock": "x"}
        for name, text in decoys.items():
            (self.work / name).write_text(text, encoding="utf-8")
        (self.work / "mv-2-link.lock").symlink_to(victim / "keep.txt")
        (self.work / "mv-2-link").symlink_to(victim, target_is_directory=True)

        run = work_root.private_run_dir("mv", remove_temp_dir)
        try:
            names = {p.name for p in self.work.iterdir()}
            self.assertNotIn(stale.name, names)
            self.assertNotIn(f"{stale.name}.lock", names)
            self.assertNotIn(orphan_lock.name, names)
            self.assertTrue({"mv-1-live", "mv-1-live.lock", "mv-2-link", "mv-2-link.lock", *decoys} <= names, names)
            self.assertEqual((victim / "keep.txt").read_text(encoding="utf-8"), "keep")
            self.assertEqual((run.root_kind, run.path.parent), ("work", self.work))
            self.assertEqual(stat.S_IMODE(run.path.lstat().st_mode), 0o700)
            lock = Path(f"{run.path}.lock")
            self.assertEqual(stat.S_IMODE(lock.lstat().st_mode), 0o600)
            probe = os.open(lock, os.O_RDONLY)
            try:  # its owner lock is held while the run lives, so a concurrent sweep leaves it alone
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertNotIn(run.path.name, work_root.sweep_stale(self.work, remove_temp_dir))
            finally:
                os.close(probe)
        finally:
            self.assertTrue(work_root.release_run_dir(run, remove_temp_dir))
        self.assertFalse(os.path.lexists(run.path) or os.path.lexists(f"{run.path}.lock"))
        fcntl.flock(held, fcntl.LOCK_UN)  # the live owner ends: the next sweep takes it
        self.assertEqual(work_root.sweep_stale(self.work, remove_temp_dir), ["mv-1-live"])

    def test_run_dir_and_lock_are_removed_when_the_run_raises(self):
        from factonio.harness import mechanical_verify as mv

        repo, head = _setup_repo(self.home / "boom")
        with mock.patch.object(mv, "_run_in_worktree", side_effect=RuntimeError("boom")), \
                self.assertRaises(RuntimeError):
            mv.run_mechanical_verify_local(str(repo), head_sha=head, base_ref="refs/heads/main")
        self.assertEqual(_leftovers(self.work), [])
        self.assertEqual([p.name for p in self.work.iterdir()], ["mv-slots"], "the emptied slot is reused")

    def test_every_work_root_spelling_is_scrubbed(self):
        from factonio.harness import mechanical_verify as mv
        from factonio.harness import work_root

        with mock.patch.object(work_root, "work_root_path", return_value=Path("/var/h/plugin-data/factonio/work")):
            spellings = work_root.work_root_spellings()
        self.assertTrue({"/var/h/plugin-data/factonio/work", "/private/var/h/plugin-data/factonio/work"}
                        <= set(spellings), spellings)
        with mock.patch.object(work_root, "work_root_path",
                               return_value=Path("/private/var/h/plugin-data/factonio/work")):
            self.assertIn("/var/h/plugin-data/factonio/work", work_root.work_root_spellings())
        work = str(self.work)
        paths = mv._worktree_paths(work_root.RunDir(self.work / "mv-1-x", None, "work"), self.work / "mv-1-x" / "wt")
        result = {"public_errors": [f"see {work}/mv-9-other.lock", f"in {os.path.realpath(work)}"],
                  "gate_loosening": {"findings": [f"{work}/y"]}, "formal_spec": {"errors": [work]},
                  "git_advisories": {k: [] for k in mv._ADVISORY_LISTS}}
        out = json.dumps(mv._scrub_worktree_paths(result, paths, ()))
        self.assertNotIn(work, out)
        self.assertNotIn(os.path.realpath(work), out)
        self.assertIn("[worktree]", out)

    def test_setup_output_naming_the_work_root_is_scrubbed(self):
        repo, head = _setup_repo(self.home / "leak", setup=_py(
            "import os, sys; print(os.path.realpath(os.path.join(os.getcwd(), *['..'] * 4)), file=sys.stderr); "
            "sys.exit(4)"))
        res = self._phase(repo, head)
        self.assertTrue(res["public_errors"][0].endswith("(first output line: [worktree])"), res["public_errors"])


class TestExcerptOnlyRedaction(_CloneCase):
    """Only the first-output-line excerpt (or one unsafe path) is redacted; the diagnostic itself survives."""

    PREFIX = "setup_steps[0] exited with code 4; Mechanical Verification failed fast before Doctor, hooks and read-only probes"

    def _setup_error(self, label: str, code: str) -> dict[str, Any]:
        repo, head = _setup_repo(self.home / label, setup=_py(code))
        res = self._phase(repo, head)
        self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"]), ("fail", "fail"))
        return res

    def test_barrier_sensitive_stderr_keeps_the_exit_code(self):
        res = self._setup_error("bar", "import sys; print('missing holdout/scenario-07.md', file=sys.stderr); "
                                       "sys.exit(4)")
        self.assertEqual(res["public_errors"][0], f"{self.PREFIX} (first output line: [redacted])")
        self.assertEqual(res["setup"]["exit_code"], 4)

    def test_cwd_only_stderr_is_scrubbed_not_redacted(self):
        res = self._setup_error("cwd", "import os, sys; print(os.getcwd(), file=sys.stderr); sys.exit(4)")
        self.assertEqual(res["public_errors"][0], f"{self.PREFIX} (first output line: [worktree])")

    def test_barrier_sensitive_factonio_filename_is_redacted_per_path(self):
        res = self._setup_error("path", "import pathlib; pathlib.Path('.factonio/holdout-notes.md').write_text('x'); "
                                        "pathlib.Path('.factonio/extra.json').write_text('{}')")
        err = res["public_errors"][0]
        self.assertTrue(err.startswith("setup_command modified tracked files or .factonio/"), err)
        self.assertIn(".factonio/extra.json", err)
        self.assertIn("[redacted]", err)
        self.assertNotIn("holdout", err)
        self.assertIn("failed closed before Doctor, hooks and read-only probes", err)

class TestUnreadableHarness(_CloneCase):
    """`chmod 000` on `.factonio/`, its files or the worktree never raises: setup keeps its exit code and gate
    loosening fails closed with barrier-safe findings; read-only surfaces fail closed too."""

    SETUP_CASES: tuple[tuple[str, str], ...] = (
        ("chmod 000 .factonio", "os.chmod('.factonio', 0)"),
        ("chmod 400 .factonio", "os.chmod('.factonio', 0o400)"),
        ("chmod 000 harness.json", "os.chmod('.factonio/harness.json', 0)"),
        ("chmod 000 verify.md", "os.chmod('.factonio/verify.md', 0)"),
        ("chmod 000 worktree", "os.chmod('.', 0)"),
        ("chmod 000 .git", "os.chmod('.git', 0)"),
    )

    @_no_root
    def test_setup_making_the_harness_unreadable_fails_closed(self):
        for label, body in self.SETUP_CASES:
            for code in (0, 3):
                with self.subTest(label, exit_code=code):
                    repo, head = _setup_repo(self.home / f"{label.replace(' ', '-')}-{code}",
                                             setup=_py(f"import os, sys; {body}; sys.exit({code})"))
                    res = self._phase(repo, head)
                    self.assertEqual({k: res["setup"][k] for k in ("ran", "status", "ok", "exit_code")},
                                     {"ran": True, "status": "fail", "ok": False, "exit_code": code})
                    self.assertEqual(res["mechanical_checks"]["status"], "fail")
                    self.assertTrue(res["gate_loosening"]["loosened"], res["gate_loosening"])
                    self.assertTrue(res["gate_loosening"]["findings"])

    @_no_root
    def test_hook_making_the_harness_unreadable_or_breaking_git_fails_closed(self):
        cases = (("chmod 000 .factonio", "os.chmod('.factonio', 0)"),
                 ("chmod 000 harness.json", "os.chmod('.factonio/harness.json', 0)"),
                 ("chmod 000 worktree", "os.chmod('.', 0)"),
                 ("delete .git", "import shutil; shutil.rmtree('.git') if os.path.isdir('.git') else os.remove('.git')"))
        for label, body in cases:
            for code in (0, 5):
                with self.subTest(label, exit_code=code):
                    hook = {"name": "breaker", "kind": "static_check",
                            "command": _py(f"import os, sys; {body}; sys.exit({code})")}
                    repo, head = _setup_repo(self.home / f"{label.replace(' ', '-')}-{code}", hooks=[hook])
                    res = self._phase(repo, head)
                    self.assertEqual(res["mechanical_checks"]["status"], "fail")
                    self.assertTrue(res["gate_loosening"]["loosened"], res["gate_loosening"])

    @_no_root
    def test_hook_making_a_first_harness_unreadable_fails_closed(self):
        """The base has no `.factonio/` yet (a first-harness PR): an unreadable live harness still fails closed."""
        cases = (("chmod 000 .factonio", "os.chmod('.factonio', 0)"),
                 ("chmod 400 .factonio", "os.chmod('.factonio', 0o400)"),
                 ("chmod 000 harness.json", "os.chmod('.factonio/harness.json', 0)"),
                 ("chmod 000 verify.md", "os.chmod('.factonio/verify.md', 0)"), ("control", "pass"))
        for label, body in cases:
            with self.subTest(label):
                repo, _ = _setup_repo(self.home / label.replace(" ", "-").replace(".", ""))
                hooks = json.loads(_manifest(repo).read_text(encoding="utf-8"))["hooks"]
                head = _feat_commit(repo, hooks=[*hooks, {"name": "breaker", "kind": "static_check",
                                                          "command": _py(f"import os; {body}")}])
                _git(repo, "rm", "-rq", ".factonio")
                _commit_all(repo, "no harness at the base")
                res = self._phase(repo, head)
                gate = res["gate_loosening"]
                if label == "control":
                    self.assertEqual((res["mechanical_checks"]["status"], gate["loosened"]), ("pass", False), res)
                    continue
                self.assertEqual((res["mechanical_checks"]["status"], res["mechanical_checks"]["ok"]), ("fail", False))
                self.assertEqual((gate["checked"], gate["loosened"]), (True, True), gate)
                self.assertTrue(any(f.startswith("Gate loosening: .factonio/") for f in gate["findings"]), gate)

    def test_os_error_while_comparing_after_setup_is_a_fixed_finding(self):
        repo, head = _setup_repo(self.home, setup=_py("open('svc/core.py', 'w').write('X = 9\\n')"))
        from factonio.harness import detect_harness_gate_loosening as real

        boom = OSError(13, "Permission denied", str(self.tmp / "factonio-mechanical-verify-wt-secret" / "wt"))
        with mock.patch("factonio.harness.detect_harness_gate_loosening", side_effect=boom):
            res = self._phase(repo, head)
        self.assertEqual((res["setup"]["ran"], res["gate_loosening"]["findings"]), (False, [
            "Gate loosening: could not compare .factonio/ against refs/heads/main before anything ran (broken git "
            "metadata or an unreadable .factonio/)"]))
        calls: list[int] = []

        def first_call_only(*args: Any, **kwargs: Any) -> Any:  # the pre-run gate passes, the post-setup ones raise
            calls.append(1)
            if len(calls) > 1:
                raise boom
            return real(*args, **kwargs)

        with mock.patch("factonio.harness.detect_harness_gate_loosening", side_effect=first_call_only):
            res = self._phase(repo, head)
        gate = res["gate_loosening"]
        self.assertTrue(gate["loosened"])
        self.assertEqual(gate["findings"], [
            "Gate loosening: could not compare .factonio/ against refs/heads/main after setup_command broke git "
            "metadata or made .factonio/ unreadable",
            f"Gate loosening: could not compare .factonio/ against {head} after setup_command broke git metadata "
            "or made .factonio/ unreadable"])

    def test_os_error_in_the_post_execution_recheck_fails_closed(self):
        from factonio.harness import check as harness_check, check_harness
        from factonio.harness.check import POST_EXECUTION_GATE_ERROR

        repo, _ = _setup_repo(self.home)
        real = harness_check.detect_harness_gate_loosening
        calls = iter([real, OSError(13, "denied", str(repo))])

        def flaky(root: Any, base_ref: Any = None) -> dict[str, Any]:
            step = next(calls)
            if isinstance(step, OSError):
                raise step
            return step(root, base_ref)

        with mock.patch("factonio.harness.check.detect_harness_gate_loosening", side_effect=flaky):
            chk = check_harness(str(repo), run_hooks=True, base_ref="HEAD")
        self.assertFalse(chk["valid"])
        self.assertTrue(chk["gate_loosening"]["loosened"])
        self.assertIn(POST_EXECUTION_GATE_ERROR, chk["errors"])
        self.assertNotIn(str(repo), POST_EXECUTION_GATE_ERROR)

    @_no_root
    def test_read_only_surfaces_fail_closed_on_an_unreadable_harness(self):
        from factonio.harness import audit_harness, check_harness, discover_harness, summarize_harness_readonly

        for label, target, mode in ((".factonio 000", ".factonio", 0), (".factonio 400", ".factonio", 0o400),
                                    ("harness.json 000", ".factonio/harness.json", 0),
                                    ("verify.md 000", ".factonio/verify.md", 0)):
            with self.subTest(label):
                repo, _ = _setup_repo(self.home / label.replace(" ", "-").replace(".", ""))
                path = repo / target
                original = stat.S_IMODE(os.lstat(path).st_mode)
                os.chmod(path, mode)
                try:
                    info = discover_harness(repo)
                    chk = check_harness(str(repo))
                    audit = audit_harness(str(repo), record_trail=False)
                    summary = summarize_harness_readonly(repo)
                finally:
                    os.chmod(path, original)
                self.assertTrue(info["unreadable"])
                self.assertTrue(info["manifest_error"].startswith(".factonio/"), info["manifest_error"])
                self.assertFalse(chk["valid"])
                self.assertTrue(chk["errors"] and all(str(repo) not in e for e in chk["errors"]), chk["errors"])
                self.assertTrue(audit["drifted"])
                self.assertTrue(audit["gate_loosening"]["loosened"], audit["gate_loosening"])
                self.assertIn(info["manifest_error"], audit["manifest_errors"])
                self.assertTrue(all(str(repo) not in e for e in audit["manifest_errors"] + audit["warnings"]))
                self.assertTrue(summary["has_manifest_error"])
                self.assertFalse(discover_harness(repo)["unreadable"])


class TestUnreadableFormalAndSubdirs(_CloneCase):
    """Python 3.11 raises `PermissionError` from `Path.exists()` / `is_file()` under an unreadable directory, where
    3.12+ returns False: `formal_spec` re-checks, `list_repo_files` and audits must never crash on either."""

    def _formal_repo(self, label: str, *extra: dict[str, Any], files: Optional[dict[str, str]] = None
                     ) -> tuple[Path, str]:
        from tests._harness_fixtures import _formal

        repo, _ = _setup_repo(self.home / label, files=files)
        sync = _git(repo, "rev-parse", "main").strip()
        hooks = json.loads(_manifest(repo).read_text(encoding="utf-8"))["hooks"]
        return repo, _feat_commit(repo, hooks=[*hooks, _formal("model", ["spec/**"], sync), *extra])

    @_no_root
    def test_hook_making_factonio_unreadable_with_a_formal_spec_fails_closed(self):
        for label, body in (("control", "pass"), ("factonio", "os.chmod('.factonio', 0)"),
                            ("subdir", "os.chmod('.factonio/formal', 0)"),
                            ("subdir 400", "os.chmod('.factonio/formal', 0o400)"), ("root", "os.chmod('.', 0)")):
            with self.subTest(label):
                breaker = {"name": "breaker", "kind": "static_check", "command": _py(f"import os; {body}")}
                repo, head = self._formal_repo(label.replace(" ", "-"), breaker, files={
                    ".factonio/formal/model.qnt": "module m {}\n", "spec/model.md": "x\n"})
                res = self._phase(repo, head)
                if label == "control":  # the formal_spec is in sync before any hook runs
                    self.assertEqual((res["mechanical_checks"]["status"], res["formal_spec"]["in_sync"]), ("pass", True),
                                     res)
                    continue
                self.assertEqual((res["mechanical_checks"]["status"], res["mechanical_checks"]["ok"]), ("fail", False))
                self.assertTrue(res["gate_loosening"]["loosened"], res["gate_loosening"])

    @_no_root
    def test_read_only_surfaces_survive_unreadable_subdirectories(self):
        from factonio.harness import audit_harness, check_harness, detect_repo_profile, summarize_harness_readonly

        for label, target, mode in (("factonio subdir", ".factonio/formal", 0), ("factonio subdir 400",
                                                                                ".factonio/formal", 0o400),
                                    ("empty factonio subdir 400", ".factonio/empty", 0o400), ("covered dir", "spec", 0)):
            with self.subTest(label):
                repo, _ = self._formal_repo(label.replace(" ", "-"), files={
                    ".factonio/formal/model.qnt": "module m {}\n", "spec/model.md": "x\n"})
                _git(repo, "checkout", "-q", "feat")
                self.assertTrue(check_harness(str(repo))["valid"], "in sync before the chmod")
                path = repo / target
                path.mkdir(exist_ok=True)
                os.chmod(path, mode)
                try:
                    chk = check_harness(str(repo))
                    audit = audit_harness(str(repo), record_trail=False)
                    summary = summarize_harness_readonly(repo)
                    profile = detect_repo_profile(repo)
                finally:
                    os.chmod(path, 0o755)
                self.assertTrue(isinstance(profile, dict))
                self.assertTrue(all(str(repo) not in e for e in chk["errors"] + audit["warnings"]), chk["errors"])
                self.assertFalse(chk["valid"])
                self.assertTrue(audit["drifted"])
                if label != "covered dir":  # a cover glob matching only unreadable files is merely dead
                    self.assertIn(".factonio/ harness files are unreadable (permission or I/O error, a symlink or a non-regular file)",
                                  chk["errors"])
                    self.assertTrue(summary["has_manifest_error"])
                    self.assertTrue(audit["gate_loosening"]["loosened"], audit["gate_loosening"])


class TestReceipt(unittest.TestCase):
    def test_checkout_root_is_optional_and_enum_checked(self):
        from factonio.foundation.vocabulary import CHECKOUT_ROOT_KINDS
        from factonio.verification.formal import validate_mechanical_verify_receipt
        from tests._mechanical_verify import SHA, _receipt

        def valid(r: dict[str, Any]) -> tuple[bool, list[str]]:
            return validate_mechanical_verify_receipt(r, target_mode="pr", head_sha=SHA, pr_number=7)

        self.assertNotIn("checkout_root", _receipt())  # legacy receipts stay unchanged and valid
        for kind in CHECKOUT_ROOT_KINDS:
            with self.subTest(kind=kind):
                r = _receipt(checkout_root=kind)
                self.assertEqual((r["checkout_root"], valid(r)), (kind, (True, [])))
        for bad in ("elsewhere", "", None, 1, ["work"], "WORK"):
            with self.subTest(bad=bad):
                self.assertNotIn("checkout_root", _receipt(checkout_root=bad))
                r = {**_receipt(), "checkout_root": bad}
                self.assertEqual(valid(r), (False, ["receipt checkout_root must be one of work, temp_fallback"]))

    def _verify(self, home: Path, **fields: Any) -> dict[str, Any]:
        from factonio.orchestrator import run_mechanical_verify
        from factonio.repos import add_repo

        repo, head = _setup_repo(home, **fields)
        add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False, publish_policy="ask")
        _git(repo, "branch", "-f", "feat", head)
        return run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head)

    def test_receipt_records_skipped_pass_and_fail(self):
        with isolated_hermes_home() as home:
            _private_parent(home)
            res = self._verify(home / "a")
            self.assertEqual((res["status"], res["receipt"]["setup"]), ("pass", SKIPPED))
            self.assertEqual(res["receipt"]["checkout_root"], "work")
        with isolated_hermes_home() as home:
            res = self._verify(home / "b", setup=_py("pass"))
            self.assertEqual(res["status"], "pass")
            self.assertEqual((res["receipt"]["setup"]["status"], res["receipt"]["setup"]["exit_code"]), ("pass", 0))
        with isolated_hermes_home() as home:
            res = self._verify(home / "c", setup=_py("raise SystemExit(4)"))
            self.assertEqual(res["status"], "fail")
            setup = res["receipt"]["setup"]
            self.assertEqual(sorted(setup), sorted(SKIPPED))
            self.assertEqual((setup["status"], setup["ok"], setup["exit_code"]), ("fail", False, 4))
            self.assertTrue(any("setup_steps[0] exited with code 4" in e for e in res["receipt"]["public_errors"]))

    def test_fallback_warning_is_public_exactly_once_on_fresh_reused_and_cli_results(self):
        from factonio.foundation.vocabulary import WORK_ROOT_WARNING
        from factonio.orchestrator import run_mechanical_verify
        from factonio.orchestrator.mechanical_verify import checkout_root_warnings
        from tests._repo_fixtures import _cli

        cli = ("verify", "acme/svc", "--workstream", WORKSTREAM, "--branch", "feat", "--mechanical-only")
        for parent_bits, kind, warnings in ((0o775, "temp_fallback", [WORK_ROOT_WARNING]), (0o755, "work", [])):
            with self.subTest(kind=kind), isolated_hermes_home(stores=True) as home:
                parent = home / "plugin-data" / "factonio"  # 0755 is the default other writers create first
                parent.mkdir(parents=True, exist_ok=True)
                parent.chmod(parent_bits)
                res = self._verify(home / "a")
                head = res["head_sha"]
                self.assertEqual((res["status"], res["reused"], res["receipt"]["checkout_root"]), ("pass", False, kind))
                self.assertEqual((res["warnings"], res["public_errors"], res["receipt"]["public_errors"]),
                                 (warnings, [], []))
                again = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
                self.assertEqual((again["reused"], again["status"], again["warnings"]), (True, "pass", warnings))
                code, out, _ = _cli()(*cli, "--head-sha", head, "--json")
                payload = json.loads(out)
                self.assertEqual((code, payload["warnings"], payload["public_errors"], payload["blocked_by"] if
                                  "blocked_by" in payload else None), (0, warnings, [], None))
                self.assertEqual(payload["mechanical_verify_receipt"]["checkout_root"], kind)
                code, out, _ = _cli()(*cli, "--head-sha", head)
                self.assertEqual((code, out.count(f"warning: {WORK_ROOT_WARNING}")), (0, len(warnings)), out)
        self.assertEqual(checkout_root_warnings({}), [])  # a legacy receipt without checkout_root
        self.assertEqual(checkout_root_warnings({"checkout_root": "work"}), [])


_DROP_GIT = "import os, shutil, sys; shutil.rmtree('.git') if os.path.isdir('.git') else os.remove('.git'); "
_DROP_ARCH = ("import json, pathlib; p = pathlib.Path('.factonio/harness.json'); d = json.loads(p.read_text()); "
              "d['hooks'] = [h for h in d['hooks'] if h['name'] != 'arch']; p.write_text(json.dumps(d)); ")


class TestSetupBreakingGitMetadata(unittest.TestCase):
    """A `setup_command` that deletes or re-initialises the worktree's `.git` (exit 0 or not) never crashes Mechanical Verification:
    setup stays failed with its exit code, gate loosening fails closed, and the temp worktree path never leaks."""

    CASES: tuple[tuple[str, list[str], int], ...] = (
        ("delete .git, exit 0", _py(_DROP_GIT), 0),
        ("delete .git and a required hook, exit 0", _py(_DROP_GIT + _DROP_ARCH), 0),
        ("rm -f .git && git init, exit 0",
         _py(_DROP_GIT + "import subprocess; subprocess.run(['git', 'init', '-q'], check=True)"), 0),
        ("delete .git, exit 2", _py(_DROP_GIT + "sys.exit(2)"), 2),
    )

    def _assert_failed_closed(self, setup: dict[str, Any], gate: dict[str, Any], errors: list[str], code: int
                              ) -> None:
        self.assertEqual({k: setup[k] for k in ("ran", "status", "ok", "exit_code", "timed_out")},
                         {"ran": True, "status": "fail", "ok": False, "exit_code": code, "timed_out": False})
        self.assertTrue(gate["loosened"], gate)
        self.assertTrue(any("after setup_command broke git metadata" in f for f in gate["findings"]), gate)
        self.assertTrue(errors and all("factonio-mechanical-verify-wt-" not in e for e in errors), errors)

    def test_mechanical_verify_local_fails_closed_without_leaking_the_worktree(self):
        for label, argv, code in self.CASES:
            with self.subTest(label), isolated_hermes_home() as home:
                repo, head = _setup_repo(home, setup=argv)
                before = _worktrees(repo)
                res = _mechanical_verify(repo, head)
                self.assertEqual(_worktrees(repo), before)
                self.assertEqual(res["mechanical_checks"]["status"], "fail")
                self._assert_failed_closed(res["setup"], res["gate_loosening"], res["public_errors"], code)

    def test_mechanical_verify_records_the_failed_setup(self):
        from factonio.orchestrator import run_mechanical_verify
        from factonio.repos import add_repo

        for label, argv, code in self.CASES:
            with self.subTest(label), isolated_hermes_home() as home:
                repo, head = _setup_repo(home, setup=argv)
                add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False, publish_policy="ask")
                _git(repo, "branch", "-f", "feat", head)
                res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
                self.assertEqual(res["status"], "fail")
                receipt = res["receipt"]
                self._assert_failed_closed(receipt["setup"], receipt["gate_loosening"], receipt["public_errors"],
                                           code)


def _husky_like(marker: Path) -> str:
    """Husky's ``prepare``: record the ``HUSKY`` it saw, then write ``core.hooksPath`` unless ``HUSKY=0``."""
    return (f"import os, subprocess; open({str(marker)!r}, 'w').write(os.environ.get('HUSKY', '<unset>')); "
            "os.environ.get('HUSKY') == '0' or subprocess.run(['git', 'config', 'core.hooksPath', '.husky/_'], "
            "check=True)")


class TestSetupHuskyDefault(unittest.TestCase):
    def test_husky_like_setup_passes_with_the_default_and_ignores_the_host_value(self):
        from factonio.harness import check_harness

        for field in ("setup_steps", "setup_command"):
            with self.subTest(field), isolated_hermes_home() as home, mock.patch.dict(os.environ, {"HUSKY": "1"}):
                marker, hook_marker = home / "husky", home / "hook-husky"
                argv = _py(_husky_like(marker))
                hook = {"name": "husky-env", "kind": "architecture", "optional": False, "command": _py(
                    f"import os; open({str(hook_marker)!r}, 'w').write(os.environ.get('HUSKY', '<unset>'))")}
                if field == "setup_command":  # a live v2 harness is retired: nothing runs
                    repo = _harnessed_repo(home)
                    data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
                    _manifest(repo).write_text(json.dumps(as_v2_manifest(
                        data, hooks=[*data["hooks"], hook], setup_command=argv)), encoding="utf-8")
                    mv = _mechanical_verify(repo, _commit_all(repo, "live v2"))
                    self.assertEqual((mv["setup"], mv["mechanical_checks"]["status"]), (SKIPPED, "fail"))
                    self.assertFalse(marker.exists() or hook_marker.exists())
                    self.assertIn(V2_RETIRED, mv["public_errors"])
                    continue
                repo, head = _setup_repo(home, hooks=[hook], setup=argv)
                if field == "setup_steps":  # `check` runs the setup; Mechanical Verification runs it too
                    chk = check_harness(str(repo), run_hooks=True)
                    self.assertEqual((chk["ok"], chk["setup"]["status"]), (True, "pass"), chk["errors"])
                    self.assertEqual((marker.read_text(), hook_marker.read_text()), ("0", "<unset>"))
                    self.assertEqual(subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath"],
                                                    capture_output=True).returncode, 1)
                    marker.unlink()
                mv = _mechanical_verify(repo, head)
                self.assertEqual((mv["setup"]["status"], marker.read_text()), ("pass", "0"), mv["public_errors"])

    def test_explicit_env_override_wins_and_names_the_mutated_git_config(self):
        from factonio.harness import check_harness
        from factonio.harness.runtime import SETUP_MUTATION_ERROR

        with isolated_hermes_home() as home:
            marker = home / "husky"
            repo, _ = _setup_repo(home, setup_steps=[{"cwd": ".", "argv": ["env", "HUSKY=1",
                                                                            *_py(_husky_like(marker))]}])
            chk = check_harness(str(repo), run_hooks=True)
            self.assertEqual((chk["ok"], chk["setup"]["status"], chk["hook_results"], marker.read_text()),
                             (False, "fail", None, "1"))
            self.assertIn(f"Setup failed (setup_steps: {SETUP_MUTATION_ERROR}: .git/config); Doctor, hooks and "
                          "read-only probes were skipped", chk["errors"])


def _snap(harness: Any = None, head: str = "c1\n", index: str = "", files: Any = None, meta: Any = None,
          refs: str = "", head_ref: str = "refs/heads/main\n") -> tuple[Any, ...]:
    return harness, head, index, files or {}, meta or {}, refs, head_ref


class TestSetupStateChanges(unittest.TestCase):
    def test_every_protected_category_is_named(self):
        from factonio.harness.runtime import setup_state_changes

        idx = "H 100644 {} 0\ta.py\0H 100644 b1 0\tb.py\0"
        before = _snap({"": ("dir",), "harness.json": ("file", b"1")}, index=idx.format("a1"),
                       files={"a.py": ("file", "x"), "gone.py": ("file", "y")},
                       meta={"0:config": ("file", "c"), "1:packed-refs": ("file", "p")},
                       refs="refs/heads/main\0c1\0\nrefs/tags/v1\0c0\0\n")
        after = _snap({"": ("dir",), "harness.json": ("file", b"2"), "new": ("file", b"")}, head="c2\n",
                      index=idx.format("a2"), files={"a.py": ("file", "z")},
                      meta={"0:config": ("file", "d"), "1:packed-refs": ("file", "p"), "1:shallow": ("file", "")},
                      refs="refs/heads/main\0c2\0\nrefs/heads/x\0c2\0\nrefs/tags/v1\0c0\0\n")
        self.assertEqual(sorted(setup_state_changes(before, after, (".git/worktrees/wt", ".git"))),
                         sorted([".factonio/harness.json", ".factonio/new", "HEAD", "a.py (index)", "a.py",
                                 "gone.py", "refs/heads/main", "refs/heads/x", ".git/worktrees/wt/config",
                                 ".git/shallow"]))
        self.assertEqual(setup_state_changes(before, after[:6] + ("refs/heads/x\n",))[:3],
                         [".factonio/harness.json", ".factonio/new", "HEAD"])
        self.assertEqual(setup_state_changes(_snap(meta={"0:hooks/pre-commit": ("file", "a")}), _snap()),
                         [".git/hooks/pre-commit"])
        self.assertEqual(setup_state_changes(before, before), [])

    def test_unparsable_or_reordered_index_is_named_git_index(self):
        from factonio.harness.runtime import setup_state_changes

        self.assertEqual(setup_state_changes(_snap(index="H 100644 a 0\ta\0"), _snap(index="garbage\0")),
                         ["git index"])
        self.assertEqual(setup_state_changes(_snap(index="H 1 a 0\ta\0H 1 b 0\tb\0"),
                                             _snap(index="H 1 b 0\tb\0H 1 a 0\ta\0")), ["git index"])

    def test_non_git_snapshot_compares_only_the_harness(self):
        from factonio.harness.runtime import setup_state_changes

        self.assertEqual(setup_state_changes((None,), ({"": ("dir",)},)), [".factonio"])
        self.assertEqual(setup_state_changes(({"": ("dir",)},), ({"": ("dir",)},)), [])

    def test_message_sorts_dedupes_caps_and_redacts_each_path(self):
        from factonio.harness.runtime import SETUP_MUTATION_ERROR, setup_mutation_message

        self.assertEqual(setup_mutation_message([]), SETUP_MUTATION_ERROR)
        self.assertEqual(setup_mutation_message(["refs/heads/x", "HEAD", "HEAD", ".git/config"]),
                         f"{SETUP_MUTATION_ERROR}: .git/config, HEAD, refs/heads/x")
        self.assertEqual(setup_mutation_message([f"f{i}" for i in range(8)]),
                         f"{SETUP_MUTATION_ERROR}: f0, f1, f2, f3, f4 (+3 more)")
        self.assertEqual(setup_mutation_message(["holdout/s1.md", "bad\rname", "bad\udcff", "src/app.ts"]),
                         f"{SETUP_MUTATION_ERROR}: [redacted], [redacted], [redacted], src/app.ts")

    def test_unreadable_post_setup_snapshot_still_fails_closed(self):
        from factonio.harness import runtime as hr

        with isolated_hermes_home() as home:
            repo, _ = _setup_repo(home)
            before = hr.setup_state_snapshot(repo, True)
            self.assertIsNotNone(before)
            self.assertIsNone(hr.setup_mutation(repo, True, before))
            with mock.patch.object(hr, "setup_state_snapshot", return_value=None):
                self.assertEqual(hr.setup_mutation(repo, True, before), hr.SETUP_MUTATION_ERROR)
            self.assertEqual(hr.private_clone_setup_error(repo, None), hr.SETUP_MUTATION_ERROR)


class TestReadOnlySurfaces(unittest.TestCase):
    def test_validate_only_check_and_audit_never_run_setup_and_accept_valid_fields(self):
        from factonio.harness import audit_harness, check_harness

        with isolated_hermes_home() as home:
            marker = home / "setup_ran"
            repo, _ = _setup_repo(home, setup=_py(f"open({str(marker)!r}, 'w').write('x')"),
                                  setup_timeout=1800)
            chk = check_harness(str(repo))
            self.assertTrue(chk["valid"], chk["errors"])
            audit = audit_harness(str(repo), record_trail=False)
            self.assertEqual(audit["manifest_errors"], [])
            self.assertFalse(marker.exists())

    def test_invalid_fields_fail_check_and_drift_audit(self):
        from factonio.harness import audit_harness, check_harness, summarize_harness_readonly

        for fields in ({"setup": "make deps"}, {"setup": None}, {"setup": ["ok", " "]},
                       {"setup": ["true"], "setup_timeout": 1801}, {"setup_timeout": math.nan}):
            with self.subTest(fields=fields), isolated_hermes_home() as home:
                marker = home / "doctor_ran"
                repo, _ = _setup_repo(home)
                _edit_manifest(repo, **fields)
                data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
                data["phases"]["doctor"] = [f"{PY} -c \"open({str(marker)!r}, 'w').write('x')\""]
                _manifest(repo).write_text(json.dumps(data), encoding="utf-8")
                _commit_all(repo, "bad setup")
                chk = check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)
                self.assertFalse(chk["valid"])
                self.assertTrue(any("setup_" in e for e in chk["manifest_errors"]))
                self.assertFalse(marker.exists(), "Doctor is skipped on a malformed manifest")
                audit = audit_harness(str(repo), record_trail=False)
                self.assertTrue(audit["drifted"])
                self.assertEqual(audit["severity"], "stale")
                self.assertEqual(audit["drift_classification"]["classification"], "harness_gap")
                self.assertTrue(summarize_harness_readonly(repo)["has_manifest_error"])

    def test_valid_fields_keep_the_readonly_summary_clean(self):
        from factonio.harness import summarize_harness_readonly

        with isolated_hermes_home() as home:
            repo, _ = _setup_repo(home, setup=["make", "deps"], setup_timeout=5)
            self.assertFalse(summarize_harness_readonly(repo)["has_manifest_error"])


class TestInitForce(unittest.TestCase):
    def test_force_preserves_valid_setup_fields(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            argv = ["  Npm", "ci", "--Prefix=X "]
            repo, _ = _setup_repo(home, setup=argv, setup_timeout=42.5)
            res = bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(res["written"])
            data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
            step = [{"cwd": ".", "argv": argv}]  # regenerated as schema v4: the setup step is carried verbatim
            self.assertEqual((data["schema_version"], data["setup_steps"], data["setup_timeout"]), (4, step, 42.5))
            self.assertNotIn("setup_command", data)
            dry = bootstrap_verify_harness(str(repo), force=True, dry_run=True)
            self.assertEqual(dry["manifest"]["setup_steps"], step)

    def test_force_without_setup_adds_none(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo, _ = _setup_repo(home)
            bootstrap_verify_harness(str(repo), force=True)
            data = json.loads(_manifest(repo).read_text(encoding="utf-8"))
            self.assertNotIn("setup_command", data)
            self.assertNotIn("setup_timeout", data)

    def test_force_refuses_invalid_prior_setup_fields(self):
        from factonio.harness import bootstrap_verify_harness

        for fields in ({"setup": "npm ci"}, {"setup_timeout": None}, {"setup": ["a\x00"]}):
            with self.subTest(fields=fields), isolated_hermes_home() as home:
                repo, _ = _setup_repo(home)
                _edit_manifest(repo, **fields)
                before = _manifest(repo).read_bytes()
                with self.assertRaisesRegex(ValueError, "invalid setup fields"):
                    bootstrap_verify_harness(str(repo), force=True)
                self.assertEqual(_manifest(repo).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
