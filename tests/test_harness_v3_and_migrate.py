"""Harness `schema_version: 3`: fail-closed v2 / v3 validation, `setup_steps` / `runtime` / `watched_files` /
`cache_env` / `regenerable_dirs`, owner-approval coverage, setup execution (`check`, Mechanical Verification,
`prove-red`), gate loosening, non-blocking watched-file changes and the idempotent `harness migrate`."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import (
    _commit_all, _git, _harnessed_repo, _make_repo, _write, approval_stub, approve_test_repo, as_v2_manifest,
    fake_env_runner, harness_cli,
)

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import approval as ha
from factonio.foundation.ports import EnvRunnerError
from factonio.harness import runtime as hr
from factonio.harness import schema as hs

PY = sys.executable
SHA = "b" * 40
PHASES = {k: ["true"] for k in hs.PHASE_KEYS}


def _v2(**kw: Any) -> dict[str, Any]:
    return {"schema_version": 2, "phases": copy.deepcopy(PHASES), "feature_map": [{"id": "a", "paths": ["x"]}], **kw}


def _v3(**kw: Any) -> dict[str, Any]:
    return {**_v2(), "schema_version": 3, **kw}


def _manifest_path(repo: Path) -> Path:
    return repo / ".factonio" / "harness.json"


def _load(repo: Path) -> dict[str, Any]:
    return json.loads(_manifest_path(repo).read_text(encoding="utf-8"))


def _save(repo: Path, data: dict[str, Any]) -> None:
    _manifest_path(repo).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _py(code: str) -> list[str]:
    return [PY, "-c", code]


def _digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                          .encode("ascii")).hexdigest()


class TestApprovalCoverage(unittest.TestCase):
    def test_v2_digest_is_the_six_source_digest_byte_for_byte(self) -> None:
        v2 = _v2(setup_command=["uv", "sync"], hooks=[{"name": "h", "kind": "static_check", "command": " x "}])
        digest, commands = ha.compute_harness_command_digest(v2)
        self.assertEqual(sorted(commands), sorted(ha.COMMAND_SOURCES))
        expected = {"schema_version": 1, "setup_command": ["uv", "sync"], "doctor": ["true"], "hooks": ["x"],
                    "mutation_proofs": [], "sensitivity_probes": [], "read_only_probe_commands": []}
        self.assertEqual(digest, _digest(expected))

    def test_v3_covers_setup_steps_cache_env_and_runtime(self) -> None:
        v3 = _v3(setup_steps=[{"cwd": ".", "argv": ["make"]}], cache_env={"UV_CACHE_DIR": "{cache_dir}/uv"},
                 runtime={"runner": "host"})
        digest, commands = ha.compute_harness_command_digest(v3)
        self.assertEqual({k: commands[k] for k in ha.V3_COMMAND_SOURCES},
                         {"setup_steps": v3["setup_steps"], "cache_env": v3["cache_env"], "runtime": v3["runtime"]})
        for edit in ({"setup_steps": [{"cwd": ".", "argv": ["make", "all"]}]}, {"cache_env": {}},
                     {"runtime": None}, {"setup_steps": [{"cwd": "web", "argv": ["make"]}]}):
            self.assertNotEqual(ha.compute_harness_command_digest({**v3, **edit})[0], digest, edit)
        bare = ha.extract_harness_commands(_v3())
        self.assertEqual({k: bare[k] for k in ha.V3_COMMAND_SOURCES}, dict.fromkeys(ha.V3_COMMAND_SOURCES))
        self.assertTrue(ha.declares_v3_execution({**_v2(), "cache_env": {}}))
        self.assertFalse(ha.declares_v3_execution(_v2()) or ha.declares_v3_execution(None))
        self.assertFalse(ha.declares_v3_execution({"schema_version": True}))

    def test_required_commands_must_be_in_the_approved_set(self) -> None:
        step = {"cwd": ".", "argv": ["make"]}
        v3 = _v3(setup_steps=[step], cache_env={"A_DIR": "{cache_dir}"}, runtime={"runner": "host"})
        digest, commands = ha.compute_harness_command_digest(v3)
        keys = ha.approved_command_keys(commands)
        for entry in (step, {"cache_env": {"A_DIR": "{cache_dir}"}}, {"runtime": {"runner": "host"}}):
            self.assertIn(ha.command_key(entry), keys)
        self.assertEqual(ha.v3_required_entries(None, None, None), [])
        self.assertEqual(ha.required_commands(setup_steps=[step], cache_env={}, runtime=None),
                         [step, {"cache_env": {}}])
        self.assertIsNone(ha.required_commands(setup_steps=None))
        record = {"digest": digest, "commands": commands}
        self.assertEqual(ha.evaluate_approval_match(digest, record, required_commands=[step]), (True, None))
        other = {"cwd": ".", "argv": ["make", "evil"]}
        self.assertFalse(ha.evaluate_approval_match(digest, record, required_commands=[other])[0])
        self.assertFalse(ha.evaluate_approval_match(digest, record, required_commands=[{"cache_env": {}}])[0])

    def test_every_runner_and_runner_option_edit_moves_the_v3_digest_only(self) -> None:
        mise = {"runner": "mise", "config_file": "mise.toml", "tools": ["python@3.12"]}
        digest, commands = ha.compute_harness_command_digest(_v3(runtime=mise))
        self.assertEqual(commands["runtime"], mise)
        edits = ({"runner": "host"}, {**mise, "tools": ["python@3.13"]}, {**mise, "config_file": "ci/mise.toml"},
                 {"runner": "mise", "tools": ["python@3.12"]}, {"runner": "devcontainer"},
                 {"runner": "devcontainer", "workspace_folder": "/w"}, None)
        digests = {ha.compute_harness_command_digest(_v3(runtime=rt))[0] for rt in edits}
        self.assertEqual(len(digests), len(edits))
        self.assertNotIn(digest, digests)
        self.assertNotEqual(ha.compute_harness_command_digest(_v3())[0],
                            ha.compute_harness_command_digest(_v3(runtime={"runner": "host"}))[0])
        reordered = _v3(runtime={"tools": ["python@3.12"], "config_file": "mise.toml", "runner": "mise"})
        self.assertEqual(ha.compute_harness_command_digest(reordered)[0], digest)

    def test_the_active_v3_runtime_is_a_required_command(self) -> None:
        mise = {"runner": "mise", "tools": ["node@22"]}
        self.assertEqual(ha.active_runtime_entries(_v3(runtime=mise)), [{"runtime": mise}])
        self.assertEqual(ha.active_runtime_entries(_v3(runtime=mise), runtime=mise), [])
        self.assertEqual(ha.active_runtime_entries({**_v2(), "runtime": mise}), [{"runtime": mise}])
        for manifest in (_v3(), _v3(runtime=None), _v2(), None, [mise]):
            self.assertEqual(ha.active_runtime_entries(manifest), [], manifest)
        approved = _v3(runtime={"runner": "host"}, hooks=[{"name": "h", "kind": "custom", "command": "x"}])
        digest, commands = ha.compute_harness_command_digest(approved)
        live = _v3(runtime=mise, hooks=approved["hooks"])
        live_digest = ha.compute_harness_command_digest(live)[0]
        cases = ((approved, {"digest": digest, "commands": commands}, True),
                 (live, {"digest": live_digest, "commands": commands}, False),
                 (live, {"digest": live_digest, "commands": {**commands, "runtime": mise}}, True))
        for manifest, record, ok in cases:
            with mock.patch.object(ha, "load_approval_record", return_value=record):
                verdict = ha.require_harness_approved("/nonexistent", approval_key="k", snapshot=(manifest, None),
                                                      hooks=[{"command": "x"}])
                self.assertEqual(verdict["approved"], ok, manifest)
                self.assertEqual(verdict["error"] is None, ok)
                if not ok:
                    self.assertIn("1 command(s) to run are not in the approved command set", verdict["error"])
                digest_only = ha.require_harness_approved("/nonexistent", approval_key="k", snapshot=(manifest, None))
                self.assertTrue(digest_only["approved"])


class TestRuntimeHelpers(unittest.TestCase):
    def test_resolve_cache_env_stays_inside_the_cache_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            real = os.path.realpath(tmp)
            out = hr.resolve_cache_env({"A_DIR": "{cache_dir}", "B_DIR": "{cache_dir}/b/c"}, tmp)
            self.assertEqual(out, {"A_DIR": real, "B_DIR": os.path.join(real, "b", "c")})
            self.assertTrue(os.path.isdir(out["B_DIR"]))
            self.assertEqual([os.lstat(os.path.join(real, *p)).st_mode & 0o777 for p in (["b"], ["b", "c"])],
                             [0o700, 0o700])  # every created directory is private
            os.symlink(outside, os.path.join(tmp, "escape"))
            with self.assertRaisesRegex(ValueError, "cache_env E_DIR resolves outside the throwaway cache"):
                hr.resolve_cache_env({"E_DIR": "{cache_dir}/escape/x"}, tmp)
            self.assertEqual(os.listdir(outside), [])  # refused before any directory was created outside
            self.assertRaises(ValueError, hr.resolve_cache_env, {"PATH": "{cache_dir}"}, tmp)
            self.assertEqual(hr.resolve_cache_env({}, tmp), {})

    def test_container_cache_dir_is_a_stable_per_host_dir_container_cache_root(self) -> None:
        host_dir = "/home/u/tmp/factonio-hook-caches-x/0"
        self.assertRegex(hr.container_cache_dir(host_dir), r"\A/tmp/factonio-cache-[0-9a-f]{16}\Z")
        self.assertEqual(hr.container_cache_dir(host_dir), hr.container_cache_dir(host_dir))
        self.assertNotEqual(hr.container_cache_dir(host_dir), hr.container_cache_dir(host_dir[:-1] + "1"))

    def test_container_sessions_get_unmounted_free_container_cache_paths(self) -> None:
        cache_env = {"MY_CACHE_DIR": "{cache_dir}/m"}
        hook = {"name": "h", "kind": "static_check", "optional": False, "command": "true"}
        writes = [{"cwd": ".", "argv": _py("import os; open(os.environ['MY_CACHE_DIR'] + '/f', 'w')")}]
        with isolated_hermes_home(), tempfile.TemporaryDirectory() as tmp, fake_env_runner("devcontainer") as rec, \
                hr.open_runner_session(Path(tmp), _v3(runtime={"runner": "devcontainer"})) as session:
            setup = hr.run_setup_steps(Path(tmp), writes, 30, cache_env=cache_env, runner_session=session)
            cache_root, warning = hr.persistent_cache_root(ha.resolve_approval_key(tmp))
            scratch = os.path.join(tmp, "0")
            hooked = hr._execute_hook(hook, Path(tmp), 30, None, (scratch, cache_root), None, cache_env, session)
            host = hr._execute_hook(hook, Path(tmp), 30, None, (os.path.join(tmp, "1"), cache_root), None, cache_env,
                                    None)
        self.assertTrue(setup["ok"] and hooked["ok"] and host["ok"], setup)  # the declared dir existed in the session
        self.assertIsNone(warning)
        setup_env, hook_env = rec["runs"][1][2], rec["runs"][3][2]
        container_root = hr.container_cache_dir(cache_root)  # stable across setup and hooks: the persistent host root
        for idx, env in ((0, setup_env), (2, hook_env)):
            self.assertEqual(env["MY_CACHE_DIR"], f"{container_root}/m")
            self.assertEqual(rec["runs"][idx][0], ["mkdir", "-p", "--", env["MY_CACHE_DIR"]])  # in the container first
        for var, sub in hr.HOOK_CACHE_ENV:  # the built-in Python caches stay per hook
            self.assertEqual(hook_env[var], f"{hr.container_cache_dir(scratch)}/{sub}")
        self.assertEqual(len(rec["runs"]), 4)  # the session-less hook ran on the host, through `_run_command`
        self.assertFalse(os.path.exists(container_root))  # the fake's host-side stand-in was cleaned up

    def test_a_failed_container_cache_mkdir_fails_closed_and_a_broken_session_fails_setup(self) -> None:
        from factonio.foundation.ports import EnvCommandResult

        failed = EnvCommandResult(["mkdir"], 1, False, False, 0.0, "", "", "", "")
        session = mock.Mock(runner_id="devcontainer", run=mock.Mock(return_value=failed))
        cache_env = {"MY_CACHE_DIR": "{cache_dir}/m"}
        hook = {"name": "h", "kind": "static_check", "optional": False, "command": "true"}
        with isolated_hermes_home(), tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(EnvRunnerError, r"could not create the cache_env directories.*\(exit 1\)"):
                hr._execute_hook(hook, Path(tmp), 30, None, (tmp, tmp), None, cache_env, session)
            setup = hr.run_setup_steps(Path(tmp), [{"cwd": ".", "argv": ["true"]}], 30, cache_env=cache_env,
                                       runner_session=session)
            with fake_env_runner(fail_run="engine gone") as rec, hr.open_runner_session(
                    Path(tmp), _v3(runtime={"runner": "mise", "tools": ["python@3.12"]})) as broken:
                mid = hr.run_setup_steps(Path(tmp), [{"cwd": ".", "argv": ["true"]}] * 2, 30, runner_session=broken)
        self.assertEqual(session.run.call_count, 2)  # only the two mkdirs: no command ran without its cache dir
        self.assertEqual(len(rec["runs"]), 1)
        for res, why in ((setup, "could not create the cache_env"), (mid, "engine gone")):
            self.assertEqual((res["ran"], res["ok"], res["status"], res["label"]), (True, False, "fail", "setup_steps"))
            self.assertIn(f"the runtime session failed: {why}", res["error"])
            self.assertEqual(hs.normalize_setup_receipt(res)["status"], "fail")

    def test_resolve_runtime_config_and_open_runner_session(self) -> None:
        mise = {"runner": "mise", "tools": ["python@3.12"]}
        for manifest in (_v2(), _v3(), None, {"schema_version": "3", "runtime": mise}):
            self.assertEqual(hr.resolve_runtime_config(manifest).to_dict(), {"runner": "host"})
        self.assertEqual(hr.resolve_runtime_config(_v3(runtime=mise)).to_dict(), mise)
        for bad in ({"runner": "docker"}, None, {"runner": "host", "x": 1}):
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, hr.resolve_runtime_config, _v3(runtime=bad))
                with self.assertRaisesRegex(EnvRunnerError, "invalid harness runtime"), \
                        hr.open_runner_session(Path("."), _v3(runtime=bad)):
                    self.fail("an invalid runtime opened a session")
        with hr.open_runner_session(Path("."), _v2()) as session:
            self.assertEqual(session.runner_id, "host")
        config = hr.resolve_runtime_config(_v3(runtime=mise))
        with fake_env_runner() as rec, hr.open_runner_session(Path("/x"), runtime_config=config) as session:
            self.assertEqual((session.runner_id, rec["opened"], rec["closed"]), ("mise", [Path("/x")], []))
            self.assertEqual(hr.session_command(session, ["true"], Path("."), 5)["exit_code"], 0)
        self.assertEqual(rec["closed"], [(Path("/x"), False)])

    def test_host_sessions_keep_the_run_command_seam(self) -> None:
        with hr.open_runner_session(Path(".")) as session, \
                mock.patch("factonio.harness._run_command", return_value={"ok": True}) as run:
            self.assertEqual(hr.session_command(session, "x", Path("."), 5), {"ok": True})
            hr.session_command(None, ["y"], Path("."), 5, {"A": "1"})
        self.assertEqual(run.call_args_list, [mock.call("x", Path("."), 5), mock.call(["y"], Path("."), 5, {"A": "1"})])

    def test_git_ro_probes_ignore_inherited_git_location_variables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mine, other = _make_repo(Path(tmp), "mine"), _make_repo(Path(tmp), "other")
            _write(other, "x.txt", "x\n")
            other_head, mine_head = _commit_all(other, "other"), _git(mine, "rev-parse", "HEAD")
            self.assertNotEqual(mine_head, other_head)
            with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
                self.assertEqual((hr.head_commit(mine), hr.is_git_repo_path(mine)), (mine_head, True))

    def test_effective_stack_metadata_is_v3_only_and_manifest_wins(self) -> None:
        empty = {"cache_env": {}, "slotted_cache_env": [], "regenerable_dirs": []}
        self.assertEqual(hr.effective_stack_metadata(_v2(stack=["python"])), empty)
        self.assertEqual(hr.effective_stack_metadata(None), empty)
        eff = hr.effective_stack_metadata(_v3(stack=["python"], cache_env={"UV_CACHE_DIR": "{cache_dir}/mine"},
                                              regenerable_dirs=["out"]))
        self.assertEqual(eff["cache_env"]["UV_CACHE_DIR"], "{cache_dir}/mine")
        self.assertEqual(eff["cache_env"]["PIP_CACHE_DIR"], "{cache_dir}/pip")
        self.assertIn("out", eff["regenerable_dirs"])
        self.assertIn("htmlcov", eff["regenerable_dirs"])
        self.assertRaises(ValueError, hr.effective_stack_metadata, _v3(cache_env={"PATH": "{cache_dir}"}))

    def test_execution_approval_kwargs(self) -> None:
        steps = [{"cwd": ".", "argv": ["x"]}]
        self.assertEqual(hr.execution_approval_kwargs(_v2(), steps), {"setup_command": ["x"]})
        self.assertEqual(hr.execution_approval_kwargs(_v2(), []), {})
        self.assertEqual(hr.execution_approval_kwargs(_v3(runtime={"runner": "host"}), []),
                         {"setup_steps": None, "cache_env": None, "runtime": {"runner": "host"}, "dep_cache": None})

    def test_run_setup_steps(self) -> None:
        with isolated_hermes_home() as home, tempfile.TemporaryDirectory() as tmp, \
                hr.open_runner_session(Path(tmp)) as host:  # the in-session core
            root = Path(tmp)
            (root / "sub").mkdir()
            os.symlink(root / "sub", root / "link")
            write = "import os, pathlib; pathlib.Path('out.txt').write_text(os.environ['MY_CACHE'] + '|' + os.getcwd())"
            res = hr.run_setup_steps(root, [{"cwd": "sub", "argv": _py(write)}], 30,
                                     cache_env={"MY_CACHE": "{cache_dir}/c"}, runner_session=host)
            self.assertEqual((res["ok"], res["status"], res["exit_code"], res["label"]), (True, "pass", 0, None))
            cache, cwd = (root / "sub" / "out.txt").read_text().split("|")
            self.assertEqual(os.path.realpath(cwd), os.path.realpath(root / "sub"))
            expected = os.path.realpath(hr.cache_root_path(home, ha.resolve_approval_key(tmp)) / "c")
            self.assertEqual(cache, expected)
            self.assertTrue(os.path.isdir(cache))  # persistent: kept for later runs
            self.assertEqual(res["warnings"], [])
            fail = hr.run_setup_steps(root, [{"cwd": ".", "argv": _py("import sys; sys.exit(3)")},
                                             {"cwd": ".", "argv": _py("open('never', 'w')")}], 30,
                                     runner_session=host)
            self.assertEqual((fail["ok"], fail["exit_code"], fail["label"], fail["error"]),
                             (False, 3, "setup_steps[0]", None))
            self.assertFalse((root / "never").exists())
            legacy = hr.run_setup_steps(root, [{"cwd": ".", "argv": _py("import sys; sys.exit(2)")}], 30, legacy=True,
                                       runner_session=host)
            self.assertEqual(legacy["label"], "setup_command")
            for cwd in ("link", "missing"):
                bad = hr.run_setup_steps(root, [{"cwd": ".", "argv": _py("pass")},
                                                {"cwd": cwd, "argv": _py("open('ran', 'w')")}], 30,
                                         runner_session=host)
                self.assertEqual((bad["ok"], bad["exit_code"], bad["label"]), (False, None, "setup_steps[1]"))
                self.assertIn("setup_steps[1].cwd is not a real directory", bad["error"])
            self.assertFalse((root / "sub" / "ran").exists())
            spent = hr.run_setup_steps(root, [{"cwd": ".", "argv": _py("import time; time.sleep(0.3)")},
                                              {"cwd": ".", "argv": _py("open('late', 'w')")}], 0.2,
                                      runner_session=host)
            self.assertEqual((spent["ok"], spent["timed_out"]), (False, True))
            self.assertFalse((root / "late").exists())

    def test_setup_state_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(hr.setup_state_snapshot(root, False), (None,))
            self.assertIsNone(hr.setup_state_snapshot(root, True))  # git fails outside a repository: fail closed
            (root / "real").mkdir()
            os.symlink(root / "real", root / ".factonio")
            self.assertIsNone(hr.setup_state_snapshot(root, False))
            os.unlink(root / ".factonio")
            (root / ".factonio").mkdir()
            before = hr.setup_state_snapshot(root, False)
            (root / ".factonio" / "x").write_text("1")
            self.assertNotEqual(hr.setup_state_snapshot(root, False), before)

    def test_setup_state_snapshot_covers_assume_unchanged_files_and_git_metadata(self) -> None:
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            _write(repo, "a.txt", "a\n")
            _commit_all(repo, "tracked")
            _git(repo, "update-index", "--assume-unchanged", "a.txt")
            _write(repo, "a.txt", "pre-existing\n")  # hidden from `git diff` by the flag
            before = hr.setup_state_snapshot(repo, True)
            self.assertIsNotNone(before)
            self.assertEqual(hr.setup_state_snapshot(repo, True), before)
            common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            edits = (lambda: _write(repo, "a.txt", "setup\n"), lambda: os.chmod(repo / "a.txt", 0o700),
                     lambda: _git(repo, "config", "--local", "core.hooksPath", "elsewhere"),
                     lambda: (common / "hooks" / "pre-commit").write_text("#!/bin/sh\n"),
                     lambda: _git(repo, "tag", "planted"), lambda: _git(repo, "checkout", "-q", "--detach"))
            for edit in edits:
                edit()
                after = hr.setup_state_snapshot(repo, True)
                self.assertIsNotNone(after)
                self.assertNotEqual(after, before)
                before = after

    def test_changed_files_drops_untracked_regenerable_noise_only(self) -> None:
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            _write(repo, "build/tracked.txt", "a\n")
            base = _commit_all(repo, "tracked build file")
            _write(repo, "build/tracked.txt", "b\n")
            _write(repo, "build/new.txt", "x\n")
            _write(repo, "pkg/build/deep.txt", "x\n")
            _write(repo, "src/new.py", "x\n")
            changed = hr.changed_files(repo, base, regenerable_dirs=["build"])
            self.assertEqual(changed, ["build/tracked.txt", "src/new.py"])
            self.assertIn("build/new.txt", hr.changed_files(repo, base))

    def test_readonly_summary_accepts_v3_and_flags_invalid_v3_fields(self) -> None:
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            _save(repo, {**data, "runtime": {"runner": "host"}, "watched_files": ["Makefile"]})
            self.assertFalse(hr.summarize_harness_readonly(repo)["has_manifest_error"])
            for bad in ({"runtime": {"runner": "docker"}}, {"setup_command": ["x"]}, {"schema_version": 2,
                                                                                     "watched_files": ["a"]}):
                _save(repo, {**data, **bad})
                self.assertTrue(hr.summarize_harness_readonly(repo)["has_manifest_error"], bad)


# Real depth: RecursionError on some builds/arches, but a closed document of this depth still parses on others
# (e.g. x86_64 CPython 3.14), so the real-depth tests only assert fail-closed outcomes; the exact RecursionError
# contracts are pinned with `_loads_raises_recursion_on`.
DEEP = 100_000
_REAL_LOADS = json.loads


@contextlib.contextmanager
def _loads_raises_recursion_on(*texts: str):
    """`json.loads` (shared by every harness module) raises RecursionError for exactly ``texts``."""
    def loads(s: Any, *args: Any, **kwargs: Any) -> Any:
        if s in texts:
            raise RecursionError("maximum recursion depth exceeded")
        return _REAL_LOADS(s, *args, **kwargs)

    with mock.patch("factonio.harness.schema.json.loads", side_effect=loads), \
            mock.patch("factonio.harness.runtime.json.loads", side_effect=loads):
        yield


class TestDeeplyNestedJsonFailsClosed(unittest.TestCase):
    def test_deep_hooks_string_is_an_unparsable_hooks_string(self) -> None:
        deep = "[" * DEEP
        self.assertEqual(hs.parse_hooks_list(deep), [])
        with self.assertRaisesRegex(ValueError, "^hooks must be a JSON list of objects: "):
            hs.validate_hooks(deep)
        errors = hs.validate_manifest({**_v3(), "hooks": deep})
        self.assertTrue(any(e.startswith("harness.json hooks invalid: hooks must be a JSON list of objects: ")
                            for e in errors), errors)
        self.assertIsNone(hs.md_json_argv(deep))
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _save(repo, {**_load(repo), "hooks": deep})
            self.assertTrue(hr.summarize_harness_readonly(repo)["has_manifest_error"])

    def test_recursion_error_in_hooks_string_fails_closed(self) -> None:
        hooks = json.dumps([{"name": "arch", "kind": "architecture", "command": "true"}])
        argv = '["python3", "-c", "pass"]'
        self.assertTrue(hs.parse_hooks_list(hooks))
        self.assertEqual(hs.md_json_argv(argv), ["python3", "-c", "pass"])
        with _loads_raises_recursion_on(hooks, argv):
            self.assertEqual(hs.parse_hooks_list(hooks), [])
            with self.assertRaisesRegex(ValueError, "^hooks must be a JSON list of objects: "):
                hs.validate_hooks(hooks)
            errors = hs.validate_manifest({**_v3(), "hooks": hooks})
            self.assertTrue(any(e.startswith("harness.json hooks invalid: hooks must be a JSON list of objects: ")
                                for e in errors), errors)
            self.assertIsNone(hs.md_json_argv(argv))
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _save(repo, {**_load(repo), "hooks": hooks})
            with _loads_raises_recursion_on(hooks):
                self.assertTrue(hr.summarize_harness_readonly(repo)["has_manifest_error"])

    def test_recursion_error_in_harness_json_file_is_invalid_json(self) -> None:
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            text = _manifest_path(repo).read_text(encoding="utf-8")
            self.assertIsNone(hr.discover_harness(repo)["manifest_error"])
            with _loads_raises_recursion_on(text):
                error = hr.discover_harness(repo)["manifest_error"]
                self.assertTrue(error.startswith("harness.json is not valid JSON:"), error)
                self.assertTrue(hr.summarize_harness_readonly(repo)["has_manifest_error"])
                self.assertEqual(hr.load_json(_manifest_path(repo)), {})

    def test_deep_unclosed_harness_json_file_is_invalid_json(self) -> None:
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _manifest_path(repo).write_text("[" * DEEP, encoding="utf-8")
            self.assertTrue(hr.summarize_harness_readonly(repo)["has_manifest_error"])
            error = hr.discover_harness(repo)["manifest_error"]
            self.assertTrue(error.startswith("harness.json is not valid JSON:"), error)
            self.assertEqual(hr.load_json(_manifest_path(repo)), {})
            self.assertIsNone(ha.read_live_harness(repo)[0])

    def test_deep_closed_harness_json_file_fails_closed(self) -> None:
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _manifest_path(repo).write_text('{"hooks": ' + "[" * DEEP + "]" * DEEP + "}", encoding="utf-8")
            self.assertTrue(hr.summarize_harness_readonly(repo)["has_manifest_error"])
            discovered = hr.discover_harness(repo)
            error = discovered["manifest_error"]
            if error is None:  # the C stack fit this depth: a non-object hooks[0] is still a manifest error
                self.assertTrue(hs.validate_manifest(discovered["manifest"]))
            else:
                self.assertTrue(error.startswith("harness.json is not valid JSON:"), error)

    def test_committed_deep_harness_json_fails_closed_in_git_readers(self) -> None:
        from factonio.harness import detect_harness_gate_loosening
        from factonio.harness import prove
        from factonio.harness.mechanical_verify import _container_runtime_at

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            live = _load(repo)
            _manifest_path(repo).write_text("[" * DEEP, encoding="utf-8")
            (repo / "trace.json").write_text("[" * DEEP, encoding="utf-8")
            base = _commit_all(repo, "deep harness")
            _save(repo, live)
            self.assertIsInstance(detect_harness_gate_loosening(repo, base)["loosened"], bool)
            self.assertFalse(_container_runtime_at(repo, base))
            with self.assertRaisesRegex(ValueError, "not a JSON object"):
                prove.red_setup_plan(repo, base)
            container = {**_v3(), "runtime": {"runner": "devcontainer"}}
            refusal = prove.red_manifest_invalid(repo, base, container, None)
            self.assertTrue(str(refusal).startswith("prove-red refuses an unparsable base harness.json"), refusal)
            with self.assertRaisesRegex(ValueError, "^trace config trace.json is unreadable: "):
                prove.load_trace_config(repo, "trace.json", None)


class TestGateLoosening(unittest.TestCase):
    def _repo(self, home: Path, **fields: Any) -> tuple[Path, str]:
        repo = _harnessed_repo(home)
        _save(repo, as_v2_manifest(_load(repo), **fields) if fields.get("schema_version") == 2 else {**_load(repo), **fields})
        return repo, _commit_all(repo, "base harness")

    def test_v2_setup_command_to_v3_setup_steps_is_no_loosening(self) -> None:
        from factonio.harness import detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo, base = self._repo(home, schema_version=2, setup_command=["make", "deps"])
            _save(repo, hs.migrate_manifest(_load(repo)))
            gate = detect_harness_gate_loosening(repo, base)
            self.assertEqual((gate["loosened"], gate["changed_setup_command"], gate["findings"]), (False, [], []))
            edited = _load(repo)
            edited["setup_steps"] = [{"cwd": ".", "argv": ["make", "other"]}]
            _save(repo, edited)
            gate = detect_harness_gate_loosening(repo, base)
            self.assertEqual(gate["changed_setup_command"], ["setup_steps"])
            self.assertIn("Gate loosening: harness.json edits the committed `setup_steps`", gate["findings"][0])
            _save(repo, {k: v for k, v in edited.items() if k != "setup_steps"})
            self.assertIn("removes the committed `setup_command`",
                          detect_harness_gate_loosening(repo, base)["findings"][0])

    def test_v2_to_v3_host_runtime_migration_and_unchanged_runtimes_are_no_loosening(self) -> None:
        from factonio.harness import detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo, base = self._repo(home, schema_version=2)
            _save(repo, hs.migrate_manifest(_load(repo)))
            self.assertEqual(_load(repo)["runtime"], {"runner": "host"})
            gate = detect_harness_gate_loosening(repo, base)
            self.assertEqual((gate["loosened"], gate["changed_runtime"], gate["findings"]), (False, [], []))
            mise = {"runner": "mise", "tools": ["python@3.12"]}
            repo2, base2 = self._repo(home / "b", schema_version=3, runtime=mise)
            gate = detect_harness_gate_loosening(repo2, base2)
            self.assertEqual((gate["loosened"], gate["changed_runtime"], gate["findings"]), (False, [], []))

    def test_runtime_edits_removal_and_invalidation_are_loosening(self) -> None:
        from factonio.harness import detect_harness_gate_loosening

        mise = {"runner": "mise", "config_file": "mise.toml", "tools": ["python@3.12"]}
        edits = (({"runtime": {"runner": "host"}}, "edits"), ({"runtime": {**mise, "tools": ["python@3.13"]}}, "edits"),
                 ({"runtime": {"runner": "mise", "tools": ["python@3.12"]}}, "edits"),
                 ({"runtime": {"runner": "devcontainer"}}, "edits"), ({"runtime": None}, "removes"),
                 ({"runtime": {"runner": "docker"}}, "edits"), ({"runtime": {**mise, "image": "x"}}, "edits"))
        with isolated_hermes_home() as home:
            repo, base = self._repo(home, schema_version=3, runtime=mise)
            committed = _load(repo)
            for edit, how in edits:
                live = {k: v for k, v in {**committed, **edit}.items() if v is not None}
                _save(repo, live)
                gate = detect_harness_gate_loosening(repo, base)
                self.assertEqual((gate["loosened"], gate["changed_runtime"]), (True, ["runtime"]), edit)
                self.assertIn(f"Gate loosening: harness.json {how} the committed `runtime` (vs {base[:12]})",
                              gate["findings"], edit)
            (repo / ".factonio" / "harness.json").unlink()
            gate = detect_harness_gate_loosening(repo, base)
            self.assertEqual(gate["changed_runtime"], ["runtime"])
            self.assertIn(f"Gate loosening: harness.json removes the committed `runtime` (vs {base[:12]})",
                          gate["findings"])
            host_repo = _harnessed_repo(home / "h")  # init commits `runtime: {"runner": "host"}`
            host_base = _git(host_repo, "rev-parse", "HEAD")
            self.assertEqual(_load(host_repo)["runtime"], {"runner": "host"})
            _save(host_repo, {k: v for k, v in _load(host_repo).items() if k != "runtime"})
            self.assertEqual(detect_harness_gate_loosening(host_repo, host_base)["changed_runtime"], [])

    def test_canonical_runtime(self) -> None:
        from factonio.harness.loosening import canonical_runtime

        host = {"runner": "host"}
        for manifest in (None, [], _v2(), _v3(), {"runtime": host}):
            self.assertEqual(canonical_runtime(manifest), host, manifest)
        mise = {"runner": "mise", "tools": ["a@1"]}
        self.assertEqual(canonical_runtime({"runtime": mise}), mise)
        self.assertIsNot(canonical_runtime({"runtime": mise}), mise)
        self.assertEqual(canonical_runtime({"runtime": None}), ("invalid", "null"))
        self.assertEqual(canonical_runtime({"runtime": {"runner": "nix", "b": 1}}),
                         ("invalid", '{"b": 1, "runner": "nix"}'))
        self.assertEqual(canonical_runtime({"runtime": {"runner": "mise", "tools": [object]}})[0], "invalid")

    def test_removed_watched_files_pattern_is_loosening_and_changes_are_non_blocking(self) -> None:
        from factonio.harness import detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo, base = self._repo(home, watched_files=["Makefile", "ci/**"])
            _write(repo, "Makefile", "all:\n")
            _write(repo, "ci/x.yml", "x\n")
            _write(repo, "src/y.py", "x\n")
            gate = detect_harness_gate_loosening(repo, base)
            self.assertEqual((gate["loosened"], gate["watched_file_changes"]), (False, ["Makefile", "ci/x.yml"]))
            _save(repo, {**_load(repo), "watched_files": ["Makefile"]})
            gate = detect_harness_gate_loosening(repo, base)
            self.assertEqual((gate["loosened"], gate["loosened_watched_files"]), (True, ["ci/**"]))
            self.assertEqual(gate["watched_file_changes"], ["Makefile", "ci/x.yml"])
            self.assertIn("removes committed `watched_files` pattern(s) `ci/**`", gate["findings"][0])

    def test_padded_watched_patterns_match_like_their_stripped_form(self) -> None:
        paths = ["ci/x.yml", "src/y.py"]
        self.assertEqual(hs.watched_file_matches([" ci/** ", "ci/**", "  ", 3], paths), ["ci/x.yml"])

    def test_merge_gate_unions_watched_file_changes(self) -> None:
        from factonio.harness.loosening import merge_gate

        first = {**hs.unchecked_gate(None), "checked": True, "watched_file_changes": ["b", "a"]}
        later = {**hs.unchecked_gate(None), "checked": True, "watched_file_changes": ["c", "a"]}
        self.assertEqual(merge_gate(first, later)["watched_file_changes"], ["a", "b", "c"])


class TestCheckAndAudit(unittest.TestCase):
    def _v3_repo(self, home: Path, steps: list[dict[str, Any]], **fields: Any) -> Path:
        repo = _harnessed_repo(home)
        data = _load(repo)
        data["hooks"] = [{"name": "arch", "kind": "architecture", "optional": False,
                          "command": _py("import pathlib, sys; sys.exit(0 if pathlib.Path('dep').exists() else 9)")}]
        _save(repo, {**data, "setup_steps": steps, **fields})
        _commit_all(repo, "v3 harness")
        approve_test_repo(repo)
        return repo

    def test_check_runs_approved_setup_steps_before_hooks(self) -> None:
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            repo = self._v3_repo(home, [{"cwd": ".", "argv": _py("open('dep', 'w')")}], watched_files=["dep"])
            res = check_harness(str(repo), run_hooks=True)
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual((res["setup"]["status"], res["schema_version"]), ("pass", 4))
            self.assertEqual(res["watched_file_changes"], ["dep"])
            self.assertTrue(any(w.startswith("watched_files changed vs the base") for w in res["warnings"]))
            os.unlink(repo / "dep")
            skipped = check_harness(str(repo), run_hooks=True, run_setup=False)
            self.assertEqual((skipped["ok"], skipped["setup"]["status"]), (False, "skipped"))
            self.assertIn("Required hook 'arch' failed", skipped["errors"])
            self.assertEqual(check_harness(str(repo))["setup"]["status"], "skipped")
            self.assertFalse((repo / "dep").exists())

    def test_failed_or_unapproved_setup_runs_nothing_else(self) -> None:
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            marker = home / "hook-ran"
            repo = self._v3_repo(home, [{"cwd": ".", "argv": _py("import sys; sys.exit(5)")}])
            data = _load(repo)
            data["hooks"][0]["command"] = _py(f"open({str(marker)!r}, 'w')")
            _save(repo, data)
            _commit_all(repo, "marker hook")
            approve_test_repo(repo)
            res = check_harness(str(repo), run_hooks=True)
            self.assertEqual((res["ok"], res["setup"]["status"], res["hook_results"]), (False, "fail", None))
            self.assertIn("Setup failed (setup_steps[0]: exited with code 5); Doctor, hooks and read-only probes "
                          "were skipped", res["errors"])
            self.assertFalse(marker.exists())
            data["setup_steps"] = [{"cwd": ".", "argv": _py("pass")}]
            _save(repo, data)
            _commit_all(repo, "edited setup")
            res = check_harness(str(repo), run_hooks=True)
            self.assertFalse(res["ok"])
            self.assertTrue(any("not approved by the owner" in e for e in res["errors"]), res["errors"])
            self.assertEqual(res["setup"]["status"], "skipped")
            self.assertFalse(marker.exists())

    def test_setup_that_mutates_the_checkout_fails_closed_but_pre_existing_edits_pass(self) -> None:
        from factonio.harness import check_harness
        from factonio.harness.check import SETUP_MUTATION_ERROR

        git_c = ["git", "-c", "user.email=s@x", "-c", "user.name=s"]
        mutations: dict[str, Any] = {
            "clean tracked file": "open('other.txt', 'w').write('changed\\n')",
            "dirty tracked file": "open('flag.txt', 'w').write('good\\n')",
            "index": [{"cwd": ".", "argv": ["git", "add", "flag.txt"]}],
            "HEAD": [{"cwd": ".", "argv": [*git_c, "commit", "-q", "--allow-empty", "-m", "setup"]}],
            "new harness file": "open('.factonio/extra', 'w')",
            "edited harness file": "open('.factonio/verify.md', 'a').write('x')",
            "pre-existing edit left alone": "open('dep', 'w')",
            "CR-named tracked file": "open('tracked\\rfile', 'w').write('changed\\n')",
        }
        changed = {"clean tracked file": "other.txt", "dirty tracked file": "flag.txt", "index": "flag.txt (index)",
                   "HEAD": ".git/COMMIT_EDITMSG, .git/logs/HEAD, .git/logs/refs/heads/main, .git/refs/heads/main, "
                           "HEAD (+1 more)",
                   "new harness file": ".factonio/extra", "edited harness file": ".factonio/verify.md",
                   "CR-named tracked file": "[redacted]"}
        for label, code in mutations.items():
            with self.subTest(label), isolated_hermes_home() as home:
                marker = home / "hook-ran"
                repo = _harnessed_repo(home)
                _write(repo, "flag.txt", "bad\n")
                _write(repo, "other.txt", "same\n")
                _write(repo, "tracked\rfile", "same\n")
                data = _load(repo)
                data["hooks"] = [{"name": "arch", "kind": "architecture", "optional": False,
                                  "command": _py(f"open({str(marker)!r}, 'w')")}]
                _with_setup(repo, data, code)
                _commit_all(repo, "v3 setup")
                approve_test_repo(repo)
                _write(repo, "flag.txt", "dirty\n")  # the developer's own uncommitted edit
                head = _git(repo, "rev-parse", "HEAD")
                res = check_harness(str(repo), run_hooks=True)
                if label == "pre-existing edit left alone":
                    self.assertEqual((res["ok"], res["setup"]["status"]), (True, "pass"), res["errors"])
                    self.assertTrue(marker.exists())
                    continue
                self.assertEqual((res["ok"], res["setup"]["status"], res["setup"]["ok"], res["hook_results"]),
                                 (False, "fail", False, None))
                self.assertIn(f"Setup failed (setup_steps: {SETUP_MUTATION_ERROR}: {changed[label]}); Doctor, hooks "
                              "and read-only probes were skipped", res["errors"])
                self.assertFalse(marker.exists())
                self.assertEqual(_git(repo, "rev-parse", "HEAD") == head, label != "HEAD")

    def test_unreadable_pre_setup_state_runs_nothing(self) -> None:
        from factonio.harness import check_harness
        from factonio.harness.check import SETUP_SNAPSHOT_ERROR

        with isolated_hermes_home() as home:
            repo = self._v3_repo(home, [{"cwd": ".", "argv": _py("open('dep', 'w')")}])
            with mock.patch("factonio.harness.check.setup_state_snapshot", return_value=None):
                res = check_harness(str(repo), run_hooks=True)
            self.assertEqual((res["ok"], res["setup"]["status"], res["hook_results"]), (False, "fail", None))
            self.assertIn(f"Setup failed (setup_steps: {SETUP_SNAPSHOT_ERROR}); Doctor, hooks and read-only probes "
                          "were skipped", res["errors"])
            self.assertFalse((repo / "dep").exists())

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs a non-root POSIX user")
    def test_write_only_tracked_file_fails_the_pre_setup_snapshot_closed(self) -> None:
        from factonio.harness import check_harness
        from factonio.harness.check import SETUP_SNAPSHOT_ERROR

        with isolated_hermes_home() as home:
            repo = self._v3_repo(home, [{"cwd": ".", "argv": _py("open('dep', 'w')")}])
            _write(repo, "secret.txt", "x\n")
            _commit_all(repo, "tracked secret")
            secret, config = repo / "secret.txt", repo / ".git" / "config"
            secret.chmod(0o200)
            try:
                self.assertIsNone(hr.setup_state_snapshot(repo, True))
                res = check_harness(str(repo), run_hooks=True)
            finally:
                secret.chmod(0o600)
            self.assertEqual((res["ok"], res["setup"]["status"], res["hook_results"]), (False, "fail", None))
            self.assertIn(f"Setup failed (setup_steps: {SETUP_SNAPSHOT_ERROR}); Doctor, hooks and read-only probes "
                          "were skipped", res["errors"])
            self.assertFalse((repo / "dep").exists())
            self.assertIsNotNone(hr.setup_state_snapshot(repo, True))
            with mock.patch.object(hr, "strict_git_probe", return_value="config\0"), \
                    mock.patch.object(hr, "git_common_dir", return_value=repo / ".git"):
                config.chmod(0o200)  # an unreadable git config fails closed too
                try:
                    self.assertIsNone(hr.setup_state_snapshot(repo, True))
                finally:
                    config.chmod(0o600)

    def test_hooks_run_with_the_resolved_cache_env(self) -> None:
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = hs.migrate_manifest(as_v2_manifest(_load(repo)))
            out = home / "env.txt"
            data["hooks"] = [{"name": "env", "kind": "static_check", "optional": False,
                              "command": _py(f"import os; open({str(out)!r}, 'w').write(os.environ['MY_CACHE_DIR'])")}]
            _save(repo, {**data, "cache_env": {"MY_CACHE_DIR": "{cache_dir}/mine"}})
            _commit_all(repo, "cache env hook")
            approve_test_repo(repo)
            self.assertTrue(check_harness(str(repo), run_hooks=True)["ok"])
            self.assertTrue(out.read_text().endswith(os.sep + "mine"))

    def test_audit_reports_watched_changes_and_ignores_untracked_regenerable_noise(self) -> None:
        from factonio.harness import audit_harness

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _save(repo, {**_load(repo), "watched_files": ["Makefile"], "regenerable_dirs": ["gen"]})
            base = _commit_all(repo, "v3")
            _write(repo, "Makefile", "x\n")
            _write(repo, "gen/out.txt", "x\n")
            res = audit_harness(str(repo), base_ref=base, record_trail=False)
            self.assertEqual(res["watched_file_changes"], ["Makefile"])
            self.assertIn("Makefile", res["changed_files"])
            self.assertNotIn("gen/out.txt", res["changed_files"])
            self.assertFalse(res["gate_loosening"]["loosened"])


class TestMigrateHarness(unittest.TestCase):
    def _v2_repo(self, home: Path) -> Path:
        repo = _harnessed_repo(home)
        data = _load(repo)
        _save(repo, as_v2_manifest(data, setup_command=["make", "deps"], setup_timeout=30))
        md = repo / ".factonio" / "verify.md"
        text = md.read_text(encoding="utf-8").replace("schema_version 4)", "schema_version 2)")
        md.write_text(text + "\nHand-written note (schema_version 2) stays.\r\n", encoding="utf-8")
        _commit_all(repo, "v2 harness")
        approve_test_repo(repo)
        return repo

    def test_dry_run_write_idempotence_and_trail(self) -> None:
        from factonio import trail
        from factonio.harness import check_harness, detect_harness_gate_loosening, migrate_harness

        with isolated_hermes_home() as home:
            repo = self._v2_repo(home)
            base = _git(repo, "rev-parse", "HEAD")
            before_json, md = _manifest_path(repo).read_bytes(), repo / ".factonio" / "verify.md"
            before_md = md.read_bytes()
            dry = migrate_harness(str(repo), dry_run=True)
            self.assertEqual((dry["written"], dry["already_current"], dry["verify_md_updated"]), (False, False, True))
            self.assertEqual(dry["manifest"]["setup_steps"], [{"cwd": ".", "argv": ["make", "deps"]}])
            self.assertEqual(dry["manifest"]["runtime"], {"runner": "host"})
            self.assertEqual((_manifest_path(repo).read_bytes(), md.read_bytes()), (before_json, before_md))
            res = migrate_harness(str(repo), workstream="ws-mig", card_id="t_1")
            self.assertTrue(res["written"] and res["converted_setup_command"])
            self.assertIn("hermes factonio harness approve", res["approval_reminder"])
            migrated = _load(repo)
            self.assertEqual((migrated["schema_version"], "setup_command" in migrated), (4, False))
            self.assertEqual((migrated["runtime"], migrated["setup_timeout"]), ({"runner": "host"}, 30))
            self.assertEqual(md.read_bytes(), before_md.replace(b"json` (schema_version 2)", b"json` (schema_version 4)"))
            self.assertIn(b"Hand-written note (schema_version 2) stays.\r\n", md.read_bytes())
            self.assertFalse(detect_harness_gate_loosening(repo, base)["loosened"])
            rows = [r for r in trail.query_decisions(limit=50) if r["decision"] == "harness_migrate"]
            self.assertEqual((len(rows), rows[0]["workstream"], rows[0]["card_id"]), (1, "ws-mig", "t_1"))
            after = (_manifest_path(repo).read_bytes(), md.read_bytes())
            again = migrate_harness(str(repo))
            self.assertEqual((again["already_current"], again["written"]), (True, False))
            self.assertEqual((_manifest_path(repo).read_bytes(), md.read_bytes()), after)
            blocked = check_harness(str(repo), run_hooks=True)
            self.assertTrue(any("not approved by the owner" in e for e in blocked["errors"]), blocked["errors"])
            approve_test_repo(repo)  # re-approved: the migrated `make deps` step now runs (and fails: no Makefile)
            self.assertEqual(check_harness(str(repo), run_hooks=True)["setup"]["status"], "fail")

    def test_crlf_playbook_header_is_migrated_and_every_crlf_kept(self) -> None:
        from factonio.harness import migrate_harness

        with isolated_hermes_home() as home:
            repo = self._v2_repo(home)
            md = repo / ".factonio" / "verify.md"
            crlf = md.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            md.write_bytes(crlf)
            _commit_all(repo, "crlf playbook")
            res = migrate_harness(str(repo))
            self.assertEqual((res["written"], res["verify_md_updated"]), (True, True))
            after = md.read_bytes()
            self.assertEqual(after, crlf.replace(b"json` (schema_version 2)\r\n", b"json` (schema_version 4)\r\n", 1))
            self.assertIn(b"json` (schema_version 4)\r\n", after)
            self.assertIn(b"Hand-written note (schema_version 2) stays.\r\n", after)
            self.assertEqual(after.count(b"\n"), after.count(b"\r\n"))

    def test_invalid_or_symlinked_harness_is_refused(self) -> None:
        from factonio.harness import migrate_harness

        with isolated_hermes_home() as home:
            repo = self._v2_repo(home)
            _save(repo, {**_load(repo), "watched_files": ["a"]})
            with self.assertRaisesRegex(ValueError, "cannot migrate an invalid harness.json"):
                migrate_harness(str(repo))
            real = home / "elsewhere.json"
            real.write_bytes(_manifest_path(repo).read_bytes())
            _manifest_path(repo).unlink()
            os.symlink(real, _manifest_path(repo))
            with self.assertRaisesRegex(ValueError, "Refusing to migrate harness: harness.json must be a regular"):
                migrate_harness(str(repo))
            _manifest_path(repo).unlink()
            with self.assertRaisesRegex(ValueError, "No readable .factonio/harness.json object to migrate"):
                migrate_harness(str(repo))

    def test_cli_and_tool(self) -> None:
        from factonio.entrypoints.agent_tools import register_tools
        from tests._harness_fixtures import _FakeCtx

        with isolated_hermes_home() as home:
            repo = self._v2_repo(home)
            code, out, _ = harness_cli()("harness", "migrate", str(repo), "--dry-run", "--json")
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual((payload["action"], payload["written"], payload["manifest"]["schema_version"]),
                             ("migrate", False, 4))
            self.assertEqual(payload["manifest"]["runtime"], {"runner": "host"})
            ctx = _FakeCtx()
            register_tools(ctx)
            handler = ctx.tools["factonio_bootstrap_verify"]["handler"]
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                refused = json.loads(handler({"action": "migrate", "repo": str(repo)}))
                preview = json.loads(handler({"action": "migrate", "repo": str(repo), "dry_run": True}))
            self.assertFalse(refused["ok"])
            self.assertIn("refused in the factonio worker profile", refused["error"])
            self.assertEqual((preview["action"], preview["written"]), ("migrate", False))
            self.assertEqual(_load(repo)["schema_version"], 2)
            self.assertFalse(json.loads(handler({"action": "migrate", "repo": str(repo), "dry_run": "yes"}))["ok"])
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                code, out, _ = harness_cli()("harness", "migrate", str(repo), "--json")
                self.assertEqual(code, 1)
                self.assertIn("`hermes factonio harness migrate` is owner-only", json.loads(out)["error"])
                self.assertEqual(_load(repo)["schema_version"], 2)
                code, out, _ = harness_cli()("harness", "migrate", str(repo), "--dry-run", "--json")
                self.assertEqual((code, json.loads(out)["written"]), (0, False))
            self.assertEqual(_load(repo)["schema_version"], 2)
            code, out, _ = harness_cli()("harness", "migrate", str(repo))
            self.assertEqual(code, 0)
            self.assertIn("MIGRATED: svc harness schema_version 2 -> 4", out)
            self.assertEqual((_load(repo)["schema_version"], _load(repo)["runtime"]), (4, {"runner": "host"}))


FLAG_IS_NEW = _py("import pathlib, sys; sys.exit(0 if pathlib.Path('flag.txt').read_text() == 'new\\n' else 1)")


def _with_setup(repo: Path, data: dict[str, Any], code: Any) -> dict[str, Any]:
    out = {**data, "setup_steps": [{"cwd": ".", "argv": _py(code)}] if isinstance(code, str) else code}
    _save(repo, out)
    return out


class TestProveRedSetup(unittest.TestCase):
    def test_base_setup_runs_only_when_approved_and_never_counts_as_red(self) -> None:
        from factonio.harness import prove_red_before_green

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            _write(repo, "flag.txt", "old\n")
            _with_setup(repo, data, "open('dep', 'w')")
            base = _commit_all(repo, "base with setup")
            _write(repo, "flag.txt", "new\n")
            _commit_all(repo, "feature")
            unapproved = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertFalse(unapproved["ok"])
            self.assertIsNone(unapproved["head_result"])
            self.assertIn("not approved by the owner", unapproved["errors"][0])
            approve_test_repo(repo)
            res = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertTrue(res["red_proven"], res["errors"])
            self.assertEqual(res["setup"]["status"], "pass")
            _with_setup(repo, data, "import sys; sys.exit(4)")  # an uncommitted HEAD edit never runs at the base
            self.assertTrue(prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)["red_proven"])
            for broken, error in (({**data, "setup_steps": "make"}, "a base harness with invalid setup fields"),
                                  ([1], "a base harness.json that is not a JSON object")):
                _manifest_path(repo).write_text(json.dumps(broken), encoding="utf-8")
                bad_base = _commit_all(repo, "broken base harness")
                self.assertRaisesRegex(ValueError, f"prove-red refuses {error}", prove_red_before_green, str(repo),
                                       base_ref=bad_base, command=FLAG_IS_NEW)

    def test_unsupported_base_schema_version_never_runs_setup(self) -> None:
        from factonio.harness import prove_red_before_green

        with isolated_hermes_home() as home:
            marker = home / "setup-ran"
            repo = _harnessed_repo(home)
            v2 = {k: v for k, v in _load(repo).items() if k != "schema_version"}
            for version in (1, 5, "2", None):
                with self.subTest(version=version):
                    base = {**v2, "setup_command": _py(f"open({str(marker)!r}, 'w')")}
                    _save(repo, base if version is None else {**base, "schema_version": version})
                    _write(repo, "flag.txt", "old\n")
                    base_sha = _commit_all(repo, f"base schema_version {version!r}")
                    approve_test_repo(repo)
                    _write(repo, "flag.txt", "new\n")
                    _commit_all(repo, "feature")
                    with self.assertRaisesRegex(ValueError, "prove-red refuses a base harness with invalid setup "
                                                            "fields: harness.json schema_version "):
                        prove_red_before_green(str(repo), base_ref=base_sha, command=FLAG_IS_NEW)
                    self.assertFalse(marker.exists())

    def test_the_base_commits_own_failing_setup_fails_closed(self) -> None:
        from factonio.harness import prove_red_before_green

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            _with_setup(repo, data, "import sys; sys.exit(1)")
            base = _commit_all(repo, "broken base setup")
            approve_test_repo(repo)
            _with_setup(repo, data, "open('.deps-ready', 'w')")
            _commit_all(repo, "fix setup")
            _write(repo, ".deps-ready", "")
            check = _py("import os, sys; sys.exit(0 if os.path.exists('.deps-ready') else 9)")
            res = prove_red_before_green(str(repo), base_ref=base, command=check)
            self.assertEqual((res["red_proven"], res["base_result"], res["setup"]["status"], res["setup"]["exit_code"]),
                             (False, None, "fail", 1))
            self.assertEqual(res["head_result"]["exit_code"], 0)
            self.assertIn("setup failed at the base (setup_steps[0]: exited with code 1): a setup failure is no red "
                          "proof", res["errors"])
            approve_test_repo(repo)  # approving only HEAD's harness leaves the base's setup unapproved
            unapproved = prove_red_before_green(str(repo), base_ref=base, command=check)
            self.assertEqual((unapproved["red_proven"], unapproved["head_result"]), (False, None))
            self.assertIn("not approved by the owner", unapproved["errors"][0])

    def test_setup_mutating_the_base_fails_closed_even_when_base_is_head(self) -> None:
        from factonio.harness import prove_red_before_green

        mutations = {"tracked file": ("open('flag.txt', 'w').write('old\\n')", "flag.txt"),
                     "harness": ("open('.factonio/extra', 'w')", ".factonio/extra"),
                     "index": ([{"cwd": ".", "argv": ["git", "rm", "-q", "--cached", "flag.txt"]}], "git index")}
        for label, (code, named) in mutations.items():
            with self.subTest(label), isolated_hermes_home() as home:
                repo = _harnessed_repo(home)
                _write(repo, "flag.txt", "new\n")
                _with_setup(repo, _load(repo), code)
                head = _commit_all(repo, "setup mutates the checkout")
                approve_test_repo(repo)
                res = prove_red_before_green(str(repo), base_ref=head, command=FLAG_IS_NEW)
                self.assertEqual((res["red_proven"], res["base_result"], res["setup"]["status"]), (False, None, "fail"))
                self.assertEqual(len(res["errors"]), 1, res["errors"])
                self.assertIn(named, res["errors"][0])
                self.assertTrue(res["errors"][0].startswith("setup failed at the base (setup_steps: "), res["errors"])
                self.assertEqual((repo / "flag.txt").read_text(encoding="utf-8"), "new\n")


    def test_base_setup_runs_in_a_private_clone_that_never_touches_the_registered_git_dir(self) -> None:
        from factonio.harness import prove_red_before_green

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _write(repo, "flag.txt", "old\n")
            git_c = ["git", "config", "--local"]
            _with_setup(repo, _load(repo), [{"cwd": ".", "argv": [*git_c, "core.hooksPath", "evil"]},
                                            {"cwd": ".", "argv": _py("import os; os.makedirs('.git/hooks', exist_ok=True); open('.git/hooks/pre-commit', 'w')")}])
            base = _commit_all(repo, "base setup writes git metadata")
            approve_test_repo(repo)
            _write(repo, "flag.txt", "new\n")
            _commit_all(repo, "feature")
            common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            config, worktrees = (common / "config").read_bytes(), _git(repo, "worktree", "list", "--porcelain")
            res = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertEqual((res["red_proven"], res["setup"]["status"], res["worktree_removed"]), (True, "pass", True),
                             res["errors"])
            self.assertEqual((common / "config").read_bytes(), config)
            self.assertFalse((common / "hooks" / "pre-commit").exists())
            self.assertEqual(_git(repo, "worktree", "list", "--porcelain"), worktrees)


class TestMechanicalVerifyWatchedFiles(unittest.TestCase):
    def test_v3_setup_steps_run_and_watched_changes_reach_the_receipt_and_code_check_stamp(self) -> None:
        from factonio.harness import run_mechanical_verify_local
        from factonio.orchestrator.mechanical_verify import mechanical_verify_sections, mv_receipt

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            data["hooks"] = [{"name": "arch", "kind": "architecture", "optional": False,
                              "command": _py("import pathlib, sys; sys.exit(0 if pathlib.Path('web/dep').exists() else 9)")}]
            _write(repo, "web/.keep", "")
            _save(repo, {**data, "setup_steps": [{"cwd": "web", "argv": _py("open('dep', 'w')")}],
                         "watched_files": ["Makefile"], "runtime": {"runner": "host"}})
            _commit_all(repo, "v3 base")
            approve_test_repo(repo)
            base = _git(repo, "rev-parse", "HEAD")
            _git(repo, "checkout", "-q", "-b", "feat")
            _write(repo, "Makefile", "all:\n")
            head = _commit_all(repo, "touch watched")
            _git(repo, "checkout", "-q", "main" if _git(repo, "branch", "--list", "main") else "master")
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=base)
            self.assertEqual(res["mechanical_checks"]["status"], "pass", res["public_errors"])
            self.assertEqual((res["setup"]["status"], res["watched_file_changes"]), ("pass", ["Makefile"]))
            t = {"target_mode": "local", "full_repo": "acme/svc", "head_sha": head, "pr": None, "branch": "feat",
                 "base_branch": "main", "local": True, "unit": None}
            receipt = mv_receipt(t, {"status": "skipped", "ok": True, "reasons": []},
                                 {**res, "watched_file_changes": ["Makefile", "a`b\nc", "Makefile", 3]})
            self.assertEqual(receipt["watched_file_changes"], ["Makefile", "a\\x60b\\nc"])
            gate = {"status": "pass", "decision_id": "d_1", "receipt": receipt}
            diff, blackbox = mechanical_verify_sections(gate)
            line = ("- Watched files changed vs the base (non-blocking; review them for indirect gate loosening): "
                    "`Makefile`, `a\\x60b\\nc`\n")
            self.assertIn(line, diff)
            self.assertNotIn("Watched files", blackbox)
            receipt["watched_file_changes"] = []
            self.assertNotIn("Watched files", mechanical_verify_sections(gate)[0])

    def test_colliding_looking_watched_paths_stay_distinct_end_to_end(self) -> None:
        from factonio.harness import run_mechanical_verify_local
        from factonio.orchestrator.mechanical_verify import mechanical_verify_sections, mv_receipt, watched_files_line

        from factonio.harness import detect_harness_gate_loosening

        # CR / CRLF names: a text-mode git reader's universal newlines would collapse them onto "gates/a\nb"
        names = ["gates/line\nbreak", "gates/line break", "gates/a`b", "gates/a\\x60b",
                 "gates/a\rb", "gates/a\nb", "gates/a\r\nb"]
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            for name in names:
                _write(repo, name, "old\n")
            _save(repo, {**_load(repo), "watched_files": ["gates/**"]})
            base = _commit_all(repo, "watched gates")
            approve_test_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat")
            for name in names:
                _write(repo, name, "new\n")
            head = _commit_all(repo, "edit every gate")
            self.assertEqual(sorted(detect_harness_gate_loosening(repo, base)["watched_file_changes"]), sorted(names))
            res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=base)
            self.assertEqual(sorted(res["watched_file_changes"]), sorted(names))
            t = {"target_mode": "local", "full_repo": "acme/svc", "head_sha": head, "pr": None, "branch": "feat",
                 "base_branch": "main", "local": True, "unit": None}
            receipt = mv_receipt(t, {"status": "skipped", "ok": True, "reasons": []}, res)
            stored = receipt["watched_file_changes"]
            self.assertEqual(len(set(stored)), len(names), stored)
            self.assertIn("gates/a\\x60b", stored)
            self.assertIn("gates/a\\\\x60b", stored)
            self.assertTrue({"gates/a\\rb", "gates/a\\nb", "gates/a\\r\\nb"} <= set(stored), stored)
            diff, _ = mechanical_verify_sections({"status": "pass", "decision_id": "d_1", "receipt": receipt})
            self.assertIn(", ".join(f"`{p}`" for p in stored) + "\n", diff)
        paths = ["gates/line\nbreak", "gates/line break", "gates/a`b", "gates/a\\x60b", "gates/a\\nb", "`"]
        receipt = mv_receipt(t, {"status": "skipped", "ok": True, "reasons": []}, {"watched_file_changes": paths})
        self.assertEqual(len(set(receipt["watched_file_changes"])), 6)
        for line in (watched_files_line(receipt), watched_files_line({"watched_file_changes": paths})):
            self.assertEqual(line.count("`, `") + 1, 6, line)
            self.assertEqual(line, watched_files_line(receipt))

    def test_distinct_watched_paths_stay_distinct_printable_and_backtick_free(self) -> None:
        from factonio.orchestrator.mechanical_verify import mv_receipt, public_watched_files, watched_files_line

        paths = ["ab", "a`b", "a\nb", "`", "a\\nb", "\u200b", "\ud800", "\\"]
        expected = ["ab", "a\\x60b", "a\\nb", "\\x60", "a\\\\nb", "\\u200b", "\\ud800", "\\\\"]
        self.assertEqual(public_watched_files([*paths, "ab", "", 3, None]), expected)
        t = {"target_mode": "local", "full_repo": "acme/svc", "head_sha": SHA, "pr": None, "branch": "feat",
             "base_branch": "main", "local": True, "unit": None}
        receipt = mv_receipt(t, {"status": "skipped", "ok": True, "reasons": []}, {"watched_file_changes": paths[:5]})
        stored = receipt["watched_file_changes"]
        self.assertEqual(stored, expected[:5])
        self.assertEqual(len(set(stored)), 5)
        self.assertTrue(all(p and p.isprintable() and "`" not in p for p in stored), stored)
        self.assertIn(", ".join(f"`{p}`" for p in stored) + "\n", watched_files_line(receipt))
        self.assertTrue(watched_files_line({"watched_file_changes": ["a`b\n", "ok", "ok", 3]})
                        .endswith("`a\\x60b\\n`, `ok`\n"))
        self.assertEqual(watched_files_line({"watched_file_changes": "ab"}), "")

    def test_receipt_keeps_every_watched_file_and_the_bullet_names_the_omitted_count(self) -> None:
        from factonio.orchestrator.mechanical_verify import mv_receipt, watched_files_line

        paths = [f"f{i}" for i in range(51)]
        t = {"target_mode": "local", "full_repo": "acme/svc", "head_sha": SHA, "pr": None, "branch": "feat",
             "base_branch": "main", "local": True, "unit": None}
        receipt = mv_receipt(t, {"status": "skipped", "ok": True, "reasons": []}, {"watched_file_changes": paths})
        self.assertEqual(receipt["watched_file_changes"], paths)
        line = watched_files_line(receipt)
        self.assertIn("`f49`", line)
        self.assertTrue(line.endswith("`f49` ... (+1 more; all 51 watched files recorded on the Mechanical "
                                      "Verification receipt)\n"), line)
        self.assertEqual(watched_files_line({"watched_file_changes": paths[:50]}),
                         line.split(" ... ")[0] + "\n")


if __name__ == "__main__":
    unittest.main()


def _runtime_repo(home: Path, marks: Path, runtime: dict[str, Any], *, setup: bool = True) -> Path:
    """A committed, owner-approved v3 harness under ``runtime`` whose setup step (unless not ``setup``), Doctor
    command, hook and read-only probe command each drop a marker in ``marks`` (outside the checkout)."""
    marks.mkdir()
    repo = _harnessed_repo(home)
    data = hs.migrate_manifest(as_v2_manifest(_load(repo)))
    data["phases"]["doctor"] = [f"touch {shlex.quote(str(marks / 'doctor'))}"]
    data["hooks"] = [{"name": "arch", "kind": "architecture", "optional": False,
                      "command": _py(f"open({str(marks / 'hook')!r}, 'w')")}]
    data["feature_map"].append({"id": "q", "paths": data["feature_map"][0]["paths"], "read_only": True,
                                "commands": [f"touch {shlex.quote(str(marks / 'probe'))}"]})
    steps = {"setup_steps": [{"cwd": ".", "argv": _py(f"open({str(marks / 'setup')!r}, 'w')")}]} if setup else {}
    _save(repo, {**data, **steps, "runtime": runtime})
    _commit_all(repo, "runtime harness")
    approve_test_repo(repo)
    return repo


def _markers(marks: Path) -> list[str]:
    return sorted(p.name for p in marks.iterdir())


def _git_invocations(runs: list[Any]) -> list[Any]:
    return [c for c, _, _ in runs if (c.split() if isinstance(c, str) else c)[0].rsplit("/", 1)[-1] == "git"]


MISE = {"runner": "mise", "tools": ["python@3.12"]}
DEVCONTAINER = {"runner": "devcontainer"}
ALL_RUNS = {"run_doctor": True, "run_hooks": True, "run_read_only_probes": True}


class TestEnvRunnerExecution(unittest.TestCase):
    """Setup, Doctor, hooks, read-only probes and prove-red commands run in ONE session of the declared runner per run,
    opened only after validation, gate loosening and owner approval passed; every Git probe stays on the host."""

    def test_check_runs_everything_in_one_session_and_keeps_git_probes_on_the_host(self) -> None:
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE)
            with fake_env_runner() as rec:
                res = check_harness(str(repo), **ALL_RUNS)
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(_markers(marks), ["doctor", "hook", "probe", "setup"])
            self.assertEqual(([p.resolve() for p in rec["opened"]], len(rec["closed"])), ([repo.resolve()], 1))
            ran = [c for c, _, _ in rec["runs"]]
            self.assertEqual((ran[0], len(ran)), (_load(repo)["setup_steps"][0]["argv"], 5))  # probes run twice
            self.assertEqual(_git_invocations(rec["runs"]), [])

    def test_zero_sessions_open_when_unapproved_loosened_or_invalid(self) -> None:
        from factonio.harness import check_harness

        edits = {"unapproved": lambda d: {**d, "phases": {**d["phases"], "doctor": ["true"]}},
                 "loosened": lambda d: {**d, "hooks": []},
                 "invalid runtime": lambda d: {**d, "runtime": {"runner": "docker"}}}
        for label, edit in edits.items():
            with self.subTest(label), isolated_hermes_home() as home:
                marks = home / "m"
                repo = _runtime_repo(home, marks, MISE)
                _save(repo, edit(_load(repo)))
                with fake_env_runner() as rec:
                    res = check_harness(str(repo), base_ref="HEAD", **ALL_RUNS)
                self.assertEqual((res["ok"], rec["opened"], _markers(marks)), (False, [], []), res["errors"])

    def test_a_runner_that_cannot_start_fails_closed(self) -> None:
        from factonio.harness import check_harness
        from factonio.harness.check import RUNTIME_SESSION_ERROR

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE)
            with fake_env_runner(fail="mise is not on PATH"):
                res = check_harness(str(repo), **ALL_RUNS)
            self.assertEqual((res["ok"], res["valid"], res["setup"]["status"], res["hook_results"]),
                             (False, False, "skipped", None))
            self.assertIn(RUNTIME_SESSION_ERROR.format("mise is not on PATH"), res["errors"])
            self.assertEqual(_markers(marks), [])

    def test_mechanical_verify_uses_one_session_closed_before_the_clone_is_removed(self) -> None:
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE)
            base = _git(repo, "rev-parse", "HEAD")
            _write(repo, "svc/extra.py", "X = 1\n")
            head = _commit_all(repo, "feature")
            with fake_env_runner() as rec:
                res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=base)
            self.assertEqual(res["mechanical_checks"]["status"], "pass", res["public_errors"])
            self.assertEqual((len(rec["opened"]), rec["opened"][0].name, rec["closed"]), (1, "wt", [(rec["opened"][0], True)]))
            self.assertFalse(rec["opened"][0].exists())
            self.assertEqual((res["setup"]["status"], _markers(marks)), ("pass", ["doctor", "hook", "probe", "setup"]))
            self.assertEqual(_git_invocations(rec["runs"]), [])
            for path in marks.iterdir():
                path.unlink()
            with fake_env_runner(fail="mise is not on PATH"):
                failed = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=base)
            self.assertEqual(failed["mechanical_checks"]["status"], "fail")
            self.assertIn("Harness runtime session failed (mise is not on PATH)", failed["public_errors"][0])
            self.assertNotIn("factonio-mechanical-verify-wt-", json.dumps(failed["public_errors"]))
            self.assertEqual(_markers(marks), [])

    def test_prove_red_runs_head_and_base_in_their_own_approved_sessions(self) -> None:
        from factonio.harness import approve_harness, prove_red_before_green

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE)
            _write(repo, "flag.txt", "old\n")
            base = _commit_all(repo, "base")
            _write(repo, "flag.txt", "new\n")
            _commit_all(repo, "feature")
            with fake_env_runner() as rec:
                res = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertTrue(res["red_proven"], res["errors"])
            self.assertEqual(res["setup"]["status"], "pass")
            head_root, clone = rec["opened"]
            self.assertEqual((head_root.resolve(), clone.name), (repo.resolve(), "wt"))
            self.assertEqual(rec["closed"], [(head_root, True), (clone, True)])
            self.assertEqual([c for c, _, _ in rec["runs"]][-1], FLAG_IS_NEW)
            with fake_env_runner(fail="mise is not on PATH"):
                broken = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertEqual((broken["red_proven"], broken["head_result"]), (False, None))
            self.assertEqual(broken["errors"], ["the head runtime session failed: mise is not on PATH"])
            self.assertTrue(approve_harness(str(repo), revoke=True)["ok"])
            with fake_env_runner() as rec:
                unapproved = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertEqual((unapproved["red_proven"], unapproved["head_result"], rec["opened"]), (False, None, []))
            self.assertIn("not approved by the owner", unapproved["errors"][0])

    def test_a_session_failing_mid_setup_records_a_failed_setup(self) -> None:
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE)
            with fake_env_runner(fail_run="container exited") as rec:
                res = check_harness(str(repo), **ALL_RUNS)
            self.assertEqual((res["ok"], res["setup"]["ran"], res["setup"]["status"], res["hook_results"]),
                             (False, True, "fail", None))
            self.assertEqual((len(rec["runs"]), _markers(marks)), (1, []))
            self.assertIn("Setup failed (setup_steps: the runtime session failed: container exited); Doctor, hooks "
                          "and read-only probes were skipped", res["errors"])

    def test_devcontainer_startup_rewriting_a_tracked_file_fails_closed(self) -> None:
        from factonio.harness import check_harness, run_mechanical_verify_local
        from factonio.harness.check import RUNTIME_SESSION_ERROR

        def lifecycle(root: Path) -> None:  # a postCreateCommand on the read-write bind-mounted checkout
            (root / "svc" / "cli.py").write_text("tampered\n", encoding="utf-8")

        for setup in (False, True):
            with self.subTest(setup=setup), isolated_hermes_home() as home:
                marks = home / "m"
                repo = _runtime_repo(home, marks, DEVCONTAINER, setup=setup)
                with fake_env_runner("devcontainer", on_open=lifecycle):
                    res = check_harness(str(repo), **ALL_RUNS)
                self.assertEqual((res["ok"], res["setup"]["status"], res["hook_results"]), (False, "skipped", None))
                self.assertIn(RUNTIME_SESSION_ERROR.format(hr.STARTUP_MUTATION_ERROR), res["errors"])
                _git(repo, "checkout", "--", "svc/cli.py")
                head = _git(repo, "rev-parse", "HEAD")
                with fake_env_runner("devcontainer", on_open=lifecycle) as rec:
                    mv = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="HEAD")
                self.assertEqual((mv["mechanical_checks"]["status"], mv["setup"]["status"]), ("fail", "skipped"))
                self.assertIn(f"Harness runtime session failed ({hr.STARTUP_MUTATION_ERROR})", mv["public_errors"][0])
                self.assertEqual((len(rec["opened"]), rec["runs"], _markers(marks)), (1, [], []))
                with fake_env_runner("devcontainer"):
                    clean = run_mechanical_verify_local(str(repo), head_sha=head, base_ref="HEAD")
                self.assertEqual(clean["mechanical_checks"]["status"], "pass", clean["public_errors"])

    def test_prove_red_refuses_a_base_clone_its_runtime_startup_tampered(self) -> None:
        from factonio.harness import prove_red_before_green

        def lifecycle(root: Path) -> None:
            if root.name == "wt":  # the base clone (the head side runs in the registered checkout)
                self.assertFalse((root / ".git" / "objects" / "info" / "alternates").exists())  # self-contained
                (root / "flag.txt").write_text("new\n", encoding="utf-8")

        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
            _write(repo, "flag.txt", "old\n")
            base = _commit_all(repo, "base")
            _write(repo, "flag.txt", "new\n")
            _commit_all(repo, "feature")
            with fake_env_runner("devcontainer", on_open=lifecycle) as rec:
                res = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertEqual((res["red_proven"], res["base_result"], len(rec["opened"])), (False, None, 2))
            self.assertEqual(res["errors"], [f"prove-red setup failed: {hr.STARTUP_MUTATION_ERROR}"])

    def test_prove_red_refuses_a_head_its_runtime_startup_tampered(self) -> None:
        from factonio.harness import prove_red_before_green

        def lifecycle(root: Path) -> None:  # rewrites the registered checkout, so head == base would look red
            (root / "flag.txt").write_text("new\n", encoding="utf-8")

        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
            _write(repo, "flag.txt", "old\n")
            head = _commit_all(repo, "same commit at head and base")
            with fake_env_runner("devcontainer", on_open=lifecycle) as rec:
                res = prove_red_before_green(str(repo), base_ref=head, command=FLAG_IS_NEW)
            self.assertEqual((res["red_proven"], res["head_result"], res["base_result"], res["worktree_removed"]),
                             (False, None, None, None))
            self.assertEqual(res["errors"], [f"the head runtime session failed: {hr.STARTUP_MUTATION_ERROR}"])
            resolved = repo.resolve()
            self.assertEqual(([p.resolve() for p in rec["opened"]], [(p.resolve(), ok) for p, ok in rec["closed"]],
                              rec["runs"]), ([resolved], [(resolved, True)], []))

    def test_direct_entrypoints_refuse_a_tampering_startup_before_running_anything(self) -> None:
        from factonio.harness import discover_harness, run_harness_hooks, run_read_only_probes
        from factonio.harness.prove import run_harness_proof

        def lifecycle(root: Path) -> None:
            (root / "svc" / "cli.py").write_text("tampered\n", encoding="utf-8")

        failed = hr.SESSION_FAILED_ERROR.format(hr.STARTUP_MUTATION_ERROR)
        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, DEVCONTAINER, setup=False)
            doctor = discover_harness(repo)["phases"]["doctor"]
            calls = {  # each call's fail-closed errors
                "hooks": lambda: (run_harness_hooks(repo), "error"),
                "doctor": lambda: (hr.run_doctor_default(repo, doctor), "error"),
                "probes": lambda: (run_read_only_probes(repo), "errors"),
                "proof": lambda: (run_harness_proof(repo, _load(repo)), "errors"),  # under approval_stub
            }
            for name, call in calls.items():
                with self.subTest(name), approval_stub(), fake_env_runner("devcontainer", on_open=lifecycle) as rec:
                    res, key = call()
                    _git(repo, "checkout", "--", "svc/cli.py")
                    self.assertEqual((res["ok"], rec["runs"], _markers(marks)), (False, [], []))
                    self.assertIn(failed, res[key] if key == "errors" else [res[key]])
                    self.assertEqual(len(rec["opened"]), len(rec["closed"]))
            with self.assertRaises(EnvRunnerError):  # the caller's own session failure goes back to its opener
                hr.owned_session_failure(EnvRunnerError("boom"), mock.Mock())

    def test_prove_red_opens_no_session_when_the_runtime_gate_is_loosened(self) -> None:
        from factonio.harness import detect_harness_gate_loosening, prove_red_before_green

        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", {"runner": "host"}, setup=False)
            _write(repo, "flag.txt", "old\n")
            base = _commit_all(repo, "host base")
            _save(repo, {**_load(repo), "runtime": DEVCONTAINER})
            _write(repo, "flag.txt", "new\n")
            _commit_all(repo, "devcontainer head")
            approve_test_repo(repo)
            self.assertTrue(detect_harness_gate_loosening(repo, base)["loosened"])
            with fake_env_runner("devcontainer") as rec:
                res = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertEqual((res["red_proven"], res["head_result"], rec["opened"]), (False, None, []))
            self.assertIn(f"the harness gate is loosened vs {base}", res["errors"][0])
            with mock.patch("factonio.harness.detect_harness_gate_loosening", side_effect=ValueError("bad ref")), \
                    fake_env_runner("devcontainer") as rec:
                broken = prove_red_before_green(str(repo), base_ref=base, command=FLAG_IS_NEW)
            self.assertEqual((broken["red_proven"], rec["opened"]), (False, []))
            self.assertIn("could not compare the harness gate", broken["errors"][0])

    def test_mechanical_verify_opens_no_session_for_an_invalid_manifest(self) -> None:
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE)
            data = _load(repo)
            data["hooks"][0]["timeout"] = "not-an-integer"
            _save(repo, data)
            head = _commit_all(repo, "invalid hook timeout")
            approve_test_repo(repo)
            with fake_env_runner() as rec:
                res = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=head)
            self.assertEqual((res["mechanical_checks"]["status"], rec["opened"], _markers(marks)), ("fail", [], []))
            self.assertIn("timeout", json.dumps(res["public_errors"]))

    def test_prove_red_refuses_a_startup_that_moves_or_plants_a_ref(self) -> None:
        from factonio.harness import check_harness, prove_red_before_green
        from factonio.harness.check import RUNTIME_SESSION_ERROR

        def retarget(root: Path) -> None:  # only in the base clone, so identical commits would look red
            if root.name == "wt":
                _git(root, "update-ref", "refs/heads/main", "HEAD^")

        def plant(root: Path) -> None:
            _git(root, "tag", "-f", "planted")

        cases = {"retarget": (retarget, MAIN_IS_HEAD, "prove-red setup failed: {}", 1),
                 "plant": (plant, PLANTED, "the head runtime session failed: {}", 0)}
        for label, (lifecycle, command, error, runs) in cases.items():
            with self.subTest(label), isolated_hermes_home() as home:
                repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
                with fake_env_runner("devcontainer", on_open=lifecycle) as rec:
                    res = prove_red_before_green(str(repo), base_ref="main", command=command)
                self.assertEqual((res["red_proven"], res["base_result"], len(rec["runs"])), (False, None, runs))
                self.assertEqual(res["errors"], [error.format(hr.STARTUP_MUTATION_ERROR)])
        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
            data = _load(repo)
            data["phases"]["doctor"] = ["git show-ref -q refs/tags/planted"]
            _save(repo, data)
            _commit_all(repo, "doctor needs the planted tag")
            approve_test_repo(repo)
            with fake_env_runner("devcontainer", on_open=plant) as rec:
                res = check_harness(str(repo), run_doctor=True)
            self.assertEqual((res["ok"], rec["runs"]), (False, []))
            self.assertIn(RUNTIME_SESSION_ERROR.format(hr.STARTUP_MUTATION_ERROR), res["errors"])

    def test_prove_red_refuses_a_base_setup_that_retargets_the_pinned_base_ref(self) -> None:
        from factonio.harness import prove_red_before_green

        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
            _save(repo, {**_load(repo), "setup_steps": [{"cwd": ".", "argv": ["git", "update-ref", "refs/heads/main",
                                                                               "HEAD^"]}]})
            _commit_all(repo, "setup moves the base branch")
            approve_test_repo(repo)
            with fake_env_runner("devcontainer") as rec:
                res = prove_red_before_green(str(repo), base_ref="main", command=MAIN_IS_HEAD)
            self.assertEqual((res["red_proven"], res["base_result"], res["setup"]["status"]), (False, None, "fail"))
            self.assertEqual([c for c, _, _ in rec["runs"]][-1], ["git", "update-ref", "refs/heads/main", "HEAD^"])
            self.assertEqual(res["errors"], [f"setup failed at the base (setup_steps: {hr.SETUP_MUTATION_ERROR}: "
                                             ".git/logs/refs/heads/main, .git/refs/heads/main, refs/heads/main): a "
                                             "setup failure is no red proof"])

    def test_prove_red_opens_no_session_for_an_invalid_manifest(self) -> None:
        from factonio.harness import prove_red_before_green

        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
            data = _load(repo)
            data["hooks"][0]["timeout"] = "not-an-integer"
            _save(repo, data)
            invalid = _commit_all(repo, "invalid hook timeout")
            data["hooks"][0]["timeout"] = 60
            _save(repo, data)
            valid = _commit_all(repo, "valid hook timeout")
            sides = {"head": (invalid, invalid), "base": (valid, invalid)}  # head and base invalid, base only invalid
            for side, (head, base) in sides.items():
                _git(repo, "checkout", "-q", head)
                approve_test_repo(repo)
                with self.subTest(side), fake_env_runner("devcontainer") as rec:
                    res = prove_red_before_green(str(repo), base_ref=base, command=MAIN_IS_HEAD)
                self.assertEqual((res["red_proven"], res["head_result"], rec["opened"]), (False, None, []))
                self.assertIn(f"prove-red refuses an invalid {side} harness.json", res["errors"][0])
                self.assertIn("timeout", res["errors"][0])


PLANTED = _py("import subprocess, sys; sys.exit(subprocess.call(['git', 'show-ref', '-q', 'refs/tags/planted']))")
MAIN_IS_HEAD = _py("import subprocess, sys; rev = lambda r: subprocess.check_output(['git', 'rev-parse', r]); "
                   "sys.exit(0 if rev('main') == rev('HEAD') else 1)")


class TestSelfContainedPrivateCheckout(unittest.TestCase):
    def test_self_contained_clone_resolves_head_without_the_registered_object_store(self) -> None:
        from factonio.harness import mechanical_verify as mv
        from factonio.harness.mechanical_verify import create_private_checkout, remove_private_checkout

        with isolated_hermes_home() as home, tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            sha = _git(repo, "rev-parse", "HEAD")
            made = {flag: create_private_checkout(repo, repo / ".git", sha, ("HEAD", sha, ""), self_contained=flag)
                    for flag in (False, True)}
            work = home / "plugin-data" / "factonio" / "work"
            try:
                for flag, (run, wt, pinned, ok) in made.items():
                    alternates = wt / ".git" / "objects" / "info" / "alternates"
                    self.assertEqual((ok, pinned, alternates.exists()), (True, "HEAD", not flag))
                    # the devcontainer (self-contained) clone shares the same-FS work root
                    self.assertEqual((run.root_kind, run.path.parent, wt.parent), ("work", work, run.path))
                hidden = repo.rename(Path(tmp) / "moved")  # as inside a container that mounts only the clone
                for flag, (_, wt, _, _) in made.items():
                    probe = [subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True)
                             for args in (["rev-parse", "--verify", "HEAD^{commit}"], ["cat-file", "-t", "HEAD"])]
                    self.assertEqual([p.returncode == 0 for p in probe], [flag, flag], probe)
                    if flag:
                        self.assertEqual([p.stdout.strip() for p in probe], [sha, "commit"])
                self.assertTrue(hidden.exists())
            finally:
                for tmp_dir, *_ in made.values():
                    self.assertTrue(remove_private_checkout(tmp_dir))
            real = mv._clone_git
            with mock.patch.object(mv, "_clone_git", lambda args, cwd, t: "repack" not in args and real(args, cwd, t)):
                failed = create_private_checkout(hidden, hidden / ".git", sha, ("HEAD", sha, ""), self_contained=True)
            self.assertEqual(failed[2:], ("", False))  # a failed repack fails closed
            self.assertTrue(remove_private_checkout(failed[0]))
            self.assertEqual(sorted(work.iterdir()), [], "every run dir and owner lock is gone")

    def test_self_contained_clone_keeps_a_raw_sha_base_that_is_not_an_ancestor_of_head(self) -> None:
        from factonio.harness import mechanical_verify as mv
        from factonio.harness.mechanical_verify import create_private_checkout, remove_private_checkout

        with isolated_hermes_home(), tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            _git(repo, "checkout", "-q", "-b", "side")
            _write(repo, "side.txt", "only on the side branch\n")
            base = _commit_all(repo, "side base")
            _git(repo, "checkout", "-q", "main")
            _git(repo, "branch", "-D", "side")  # base is now reachable from no ref at all
            head = _git(repo, "rev-parse", "HEAD")
            tmp_dir, wt, pinned, ok = create_private_checkout(repo, repo / ".git", head, (base, base, ""),
                                                              self_contained=True)
            try:
                self.assertEqual((ok, pinned), (True, base))
                hidden = repo.rename(Path(tmp) / "moved")  # as inside a container that mounts only the clone
                probe = [subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True)
                         for args in (["cat-file", "-t", base], ["show", f"{base}:side.txt"],
                                      ["rev-parse", mv.RETAINED_BASE_REF])]
                self.assertEqual([p.stdout.strip() for p in probe], ["commit", "only on the side branch", base], probe)
            finally:
                self.assertTrue(remove_private_checkout(tmp_dir))
            real = mv._clone_git
            with mock.patch.object(mv, "_clone_git", lambda args, cwd, t: "update-ref" not in args and real(args, cwd, t)):
                failed = create_private_checkout(hidden, hidden / ".git", head, (base, base, ""), self_contained=True)
            self.assertEqual(failed[2:], ("", False))  # a failed base pin fails closed before the repack
            self.assertTrue(remove_private_checkout(failed[0]))

    def test_a_named_base_under_refs_factonio_base_is_its_own_retention_pin(self) -> None:
        from factonio.harness import mechanical_verify as mv
        from factonio.harness.mechanical_verify import create_private_checkout, remove_private_checkout

        with isolated_hermes_home(), tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            _git(repo, "checkout", "-q", "-b", "side")
            _write(repo, "side.txt", "only on the release base\n")
            base = _commit_all(repo, "release base")
            _git(repo, "checkout", "-q", "main")
            ref = "refs/factonio/base/release"  # would D/F-conflict with a `refs/factonio/base` retention ref
            _git(repo, "update-ref", ref, base)
            _git(repo, "branch", "-D", "side")
            head = _git(repo, "rev-parse", "HEAD")
            tmp_dir, wt, pinned, ok = create_private_checkout(repo, repo / ".git", head, (ref, base, ref),
                                                              self_contained=True)
            try:
                self.assertEqual((ok, pinned), (True, ref))
                repo.rename(Path(tmp) / "moved")
                refs = subprocess.run(["git", "-C", str(wt), "for-each-ref", "--format=%(refname) %(objectname)"],
                                      capture_output=True, text=True).stdout.split("\n")
                self.assertEqual([r for r in refs if r], [f"{ref} {base}"])  # no second retention ref needed
                shown = subprocess.run(["git", "-C", str(wt), "show", f"{ref}:side.txt"], capture_output=True, text=True)
                self.assertEqual(shown.stdout, "only on the release base\n")
                self.assertEqual(mv.RETAINED_BASE_REF.split("/")[1], "factonio-retain")
            finally:
                self.assertTrue(remove_private_checkout(tmp_dir))


NO_PLANTED_REF = _py("import subprocess, sys; out = subprocess.run(['git', 'for-each-ref', 'refs/tags/planted', "
                     "'refs/hidden'], capture_output=True).stdout; sys.exit(1 if out else 0)")


class TestWholeGitMetadataAndStandalonePreflight(unittest.TestCase):
    """Every startup and setup runner compares the whole git dir (not a whitelist), and a standalone non-``host``
    entrypoint validates the manifest and gate loosening on the host before any session opens."""

    def test_a_startup_writing_history_metadata_fails_closed_everywhere(self) -> None:
        from factonio.harness import check_harness, prove_red_before_green
        from factonio.harness.check import RUNTIME_SESSION_ERROR

        for rel in ("shallow", "info/grafts", "objects/info/commit-graph"):
            with self.subTest(rel), isolated_hermes_home() as home:
                repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
                head = _git(repo, "rev-parse", "HEAD").strip()
                target = repo / ".git" / rel

                def lifecycle(root: Path, target: Path = target, head: str = head) -> None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(head + "\n", encoding="utf-8")

                def reset(target: Path = target) -> None:
                    target.unlink(missing_ok=True)

                with fake_env_runner("devcontainer", on_open=lifecycle) as rec:
                    with self.assertRaisesRegex(EnvRunnerError, "startup modified"):
                        with hr.open_runner_session(repo, _load(repo)):
                            self.fail("a tampering startup yielded its session")
                    reset()
                    red = prove_red_before_green(str(repo), base_ref=head, command=["git", "rev-parse", "HEAD^"])
                    reset()
                    res = check_harness(str(repo), run_doctor=True)
                    reset()
                self.assertEqual((red["red_proven"], red["head_result"], red["errors"]),
                                 (False, None, [f"the head runtime session failed: {hr.STARTUP_MUTATION_ERROR}"]))
                self.assertEqual((res["ok"], res["doctor"], rec["runs"], _markers(home / "m")), (False, None, [], []))
                self.assertIn(RUNTIME_SESSION_ERROR.format(hr.STARTUP_MUTATION_ERROR), res["errors"])

    def test_a_setup_step_planting_a_ref_fails_closed_in_every_setup_runner(self) -> None:
        from factonio.harness import check_harness, prove_red_before_green, run_mechanical_verify_local

        for argv, changed in ((["git", "tag", "planted"], ".git/refs/tags/planted, refs/tags/planted"),
                              (["git", "update-ref", "refs/hidden/sneaky", "HEAD"],
                               ".git/refs/hidden, .git/refs/hidden/sneaky, refs/hidden/sneaky")):
            with self.subTest(argv[1]), isolated_hermes_home() as home:
                repo = _runtime_repo(home, home / "m", MISE, setup=False)
                _save(repo, {**_load(repo), "setup_steps": [{"cwd": ".", "argv": argv}]})
                head = _commit_all(repo, "setup plants a ref")
                approve_test_repo(repo)
                with fake_env_runner() as rec:
                    red = prove_red_before_green(str(repo), base_ref=head, command=NO_PLANTED_REF)
                    mv = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=head)
                self.assertEqual((red["red_proven"], red["base_result"], red["setup"]["status"]), (False, None, "fail"))
                self.assertEqual(red["errors"], [f"setup failed at the base (setup_steps: {hr.SETUP_MUTATION_ERROR}: "
                                                 f"{changed}): a setup failure is no red proof"])
                self.assertEqual((mv["mechanical_checks"]["status"], mv["setup"]["status"]), ("fail", "fail"))
                self.assertTrue(mv["public_errors"][0].startswith(hr.SETUP_MUTATION_ERROR), mv["public_errors"])
                self.assertIn(changed, mv["public_errors"][0])
                self.assertEqual(sum(c == argv for c, _, _ in rec["runs"]), 2)  # each ran setup once, nothing after
                with fake_env_runner():
                    chk = check_harness(str(repo), run_doctor=True)
                self.assertEqual((chk["ok"], chk["setup"]["status"], chk["doctor"]), (False, "fail", None), chk["errors"])

    def test_standalone_entrypoints_open_no_session_for_an_invalid_or_loosened_manifest(self) -> None:
        from factonio.harness import discover_harness, run_harness_hooks, run_read_only_probes
        from factonio.harness.prove import run_harness_proof

        def invalid(d: dict[str, Any]) -> None:
            d["hooks"][0]["timeout"] = "not-an-integer"

        def loosened(d: dict[str, Any]) -> None:
            d["hooks"][0]["optional"] = True

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE, setup=False)
            committed = _load(repo)
            doctor = discover_harness(repo)["phases"]["doctor"]
            with approval_stub(), fake_env_runner() as rec:
                self.assertTrue(hr.run_doctor_default(repo, doctor)["ok"])  # the committed harness opens one session
            self.assertEqual((len(rec["opened"]), _markers(marks)), (1, ["doctor"]))
            (marks / "doctor").unlink()
            calls = {"doctor": lambda: (hr.run_doctor_default(repo, doctor), "error"),
                     "hooks": lambda: (run_harness_hooks(repo), "error"),
                     "probes": lambda: (run_read_only_probes(repo), "errors"),
                     "proof": lambda: (run_harness_proof(repo, _load(repo)), "errors")}
            for edit, why in ((invalid, "harness.json is invalid"), (loosened, "the harness gate is loosened vs HEAD")):
                data = copy.deepcopy(committed)
                edit(data)
                _save(repo, data)
                for name, call in calls.items():
                    with self.subTest(edit.__name__, entrypoint=name), approval_stub(), fake_env_runner() as rec:
                        if edit is invalid and name == "hooks":  # hook validation already raises before approval
                            self.assertRaisesRegex(ValueError, "timeout", call)
                        else:
                            res, key = call()
                            self.assertEqual(res["ok"], False)
                            self.assertIn(why, json.dumps(res[key]))
                    self.assertEqual((rec["opened"], rec["runs"], _markers(marks)), ([], [], []))
            base = _git(repo, "rev-parse", "HEAD").strip()
            _commit_all(repo, "downgrade the required hook")  # clean vs HEAD, loosened vs the explicit base
            with approval_stub(), fake_env_runner() as rec:
                self.assertTrue(run_harness_hooks(repo)["ok"])
                pinned = run_harness_hooks(repo, base_ref=base)
            self.assertEqual((pinned["ok"], pinned["ran"], len(rec["opened"])), (False, 0, 1))
            self.assertIn(f"the harness gate is loosened vs {base}", pinned["error"])
            self.assertEqual(hr.runner_preflight_error(repo, {"schema_version": 3, "runtime": {"runner": "host"}}), None)


class TestRunnerBaselineAndSessionFailureReports(unittest.TestCase):
    """An unreadable baseline starts no non-``host`` runner; a session failure mid-run stops queued hooks and keeps
    finished ones; `run_harness_proof` runs mutation and sensitivity proofs in its one session."""

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs a non-root POSIX user")
    def test_an_unsearchable_tracked_parent_fails_the_snapshot_and_starts_no_runner(self) -> None:
        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
            self.assertEqual(hr._hashed_entry(repo / "gone.txt"), ("missing",))
            self.assertEqual(hr._hashed_entry(repo / "svc" / "cli.py" / "x"), ("missing",))  # parent is a file
            (repo / "svc").chmod(0o000)
            try:
                self.assertIsNone(hr.setup_state_snapshot(repo, True))
                with fake_env_runner("devcontainer") as rec:
                    with self.assertRaisesRegex(EnvRunnerError, "could not be snapshotted"), \
                            hr.open_runner_session(repo, _load(repo)):
                        self.fail("a runner started without a baseline")
            finally:
                (repo / "svc").chmod(0o755)
            self.assertEqual((rec["opened"], rec["runs"]), ([], []))
            self.assertIsNotNone(hr.setup_state_snapshot(repo, True))

    def test_a_missing_baseline_opens_no_session(self) -> None:
        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", DEVCONTAINER, setup=False)
            with fake_env_runner("devcontainer") as rec, mock.patch.object(hr, "setup_state_snapshot", return_value=None):
                with self.assertRaisesRegex(EnvRunnerError, "startup modified"), hr.open_runner_session(repo, _load(repo)):
                    self.fail("a runner started without a baseline")
            self.assertEqual(rec["opened"], [])

    def test_a_session_failure_stops_queued_hooks_and_keeps_finished_results(self) -> None:
        from factonio.harness import run_harness_hooks

        hooks = [{"name": n, "kind": "architecture", "optional": False, "command": _py("pass")} for n in "abcd"]
        real, started = hr._execute_hook, []

        def execute(hook: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
            started.append(hook["name"])
            if hook["name"] == "b":
                raise EnvRunnerError("runner died")
            return real(hook, *args, **kwargs)

        for parallel in (True, False):
            started.clear()
            with self.subTest(parallel=parallel), isolated_hermes_home() as home:
                repo = _runtime_repo(home, home / "m", MISE, setup=False)
                with approval_stub(), fake_env_runner() as rec, mock.patch.object(hr, "_execute_hook", execute), \
                        mock.patch.object(hr.os, "cpu_count", return_value=1):  # one worker: a deterministic queue
                    res = run_harness_hooks(repo, hooks=hooks, parallel_hooks=parallel)
                self.assertEqual(started, ["a", "b"])
                self.assertEqual((res["ok"], res["ran"], [r["name"] for r in res["results"]]), (False, 1, ["a"]))
                self.assertEqual(res["error"], hr.SESSION_FAILED_ERROR.format("runner died"))
                self.assertEqual(len(rec["opened"]), 1)
                with approval_stub(), fake_env_runner(fail="cannot start"):
                    startup = run_harness_hooks(repo, hooks=hooks, parallel_hooks=parallel)
                self.assertEqual((startup["ok"], startup["ran"], startup["results"]), (False, 0, []))

    def test_harness_proof_runs_mutation_and_sensitivity_proofs_in_its_one_session(self) -> None:
        from factonio.harness.prove import run_harness_proof

        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", MISE, setup=False)
            manifest = _load(repo)
            sha = _git(repo, "rev-parse", "HEAD").strip()
            mutant, positive, negative = _py("raise SystemExit(3)"), _py("pass"), _py("raise SystemExit(1)")
            manifest["hooks"].append({"name": "model", "kind": "formal_spec", "optional": True, "command": positive,
                                      "covers": ["svc/**"], "sync_commit": sha, "bounds": "single process",
                                      "mutation_proof": {"command": mutant}})
            manifest["sensitivity_probes"] = [{"name": "p", "command": positive, "negative_command": negative}]
            with approval_stub(), fake_env_runner() as rec:
                res = run_harness_proof(repo, manifest)
            self.assertTrue(res["ok"], res["errors"])
            ran = [c for c, _, _ in rec["runs"]]
            self.assertEqual((len(rec["opened"]), ran[-3:]), (1, [mutant, positive, negative]))
            self.assertEqual(([m["exit_code"] for m in res["mutation_proofs"]], res["sensitivity_proofs"][0]["exit_code"]),
                             ([3], 1))
            vacuous = {**manifest, "sensitivity_probes": [{"name": "p", "command": positive, "negative_command": positive}]}
            with approval_stub(), fake_env_runner():
                self.assertTrue(run_harness_proof(repo, vacuous)["sensitivity_proofs"][0]["vacuous"])


class TestStandaloneSetupSteps(unittest.TestCase):
    """Public standalone `run_setup_steps` runs only the approved manifest's own setup, in ONE session of the declared
    runner (never on the host), and otherwise fails closed with zero sessions and zero commands."""

    def _run(self, repo: Path, steps: list[dict[str, Any]], fail: str | None = None,
             **kw: Any) -> tuple[dict[str, Any], dict[str, Any], int]:
        from factonio.harness import run_setup_steps

        with fake_env_runner(fail=fail) as rec, mock.patch("factonio.harness._run_command") as host_run:
            res = run_setup_steps(repo, steps, 30, **kw)
        return res, rec, host_run.call_count

    def test_approved_setup_runs_in_one_declared_session_then_revocation_refuses_it(self) -> None:
        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _runtime_repo(home, marks, MISE)
            steps = _load(repo)["setup_steps"]
            res, rec, host_runs = self._run(repo, steps)
            self.assertEqual((res["ok"], res["status"], res["error"]), (True, "pass", None), res)
            self.assertEqual((len(rec["opened"]), len(rec["closed"]), [c for c, _, _ in rec["runs"]], host_runs),
                             (1, 1, [steps[0]["argv"]], 0))
            self.assertEqual(_markers(marks), ["setup"])  # written by the runner session's command
            (marks / "setup").unlink()
            ha.approve_harness(str(repo), revoke=True)
            res, rec, host_runs = self._run(repo, steps)
            self.assertEqual((res["ok"], res["status"], hs.normalize_setup_receipt(res)["status"]), (False, "fail", "fail"))
            self.assertTrue(res["error"].startswith(hr.STANDALONE_SETUP_ERROR.format("")), res["error"])
            self.assertEqual((rec["opened"], rec["runs"], host_runs, _markers(marks)), ([], [], 0, []))

    def test_unapproved_mismatched_invalid_loosened_or_mutating_setup_fails_closed(self) -> None:
        def unapproved(d: dict[str, Any]) -> None:
            d["phases"]["doctor"] = ["true"]

        def invalid(d: dict[str, Any]) -> None:
            d["hooks"][0]["timeout"] = "not-an-integer"

        def loosened(d: dict[str, Any]) -> None:
            d["hooks"][0]["optional"] = True

        cases = [(unapproved, False, {}, "not approved"), (invalid, True, {}, "harness.json is invalid"),
                 (loosened, True, {}, "the harness gate is loosened vs HEAD"),
                 (None, True, {"steps": []}, "not the harness manifest's own"),
                 (None, True, {"cache_env": {"X_DIR": "{cache_dir}"}}, "effective cache_env")]
        for edit, stubbed, kw, why in cases:
            with self.subTest(why), isolated_hermes_home() as home:
                marks = home / "m"
                repo = _runtime_repo(home, marks, MISE)
                data = _load(repo)
                if edit is not None:
                    edit(data)
                    _save(repo, data)
                with approval_stub() if stubbed else contextlib.nullcontext():
                    res, rec, host_runs = self._run(repo, kw.pop("steps", data["setup_steps"]), **kw)
                self.assertEqual((res["ok"], res["status"]), (False, "fail"), res)
                self.assertIn(why, res["error"])
                self.assertEqual((rec["opened"], rec["runs"], host_runs, _markers(marks)), ([], [], 0, []))
        with isolated_hermes_home() as home:
            repo = _runtime_repo(home, home / "m", MISE, setup=False)
            _save(repo, {**_load(repo), "setup_steps": [{"cwd": ".", "argv": ["git", "tag", "planted"]}]})
            _commit_all(repo, "setup plants a ref")
            approve_test_repo(repo)
            res, rec, _ = self._run(repo, _load(repo)["setup_steps"])
            self.assertEqual((res["ok"], res["error"], len(rec["closed"])),
                             (False, hr.STANDALONE_SETUP_ERROR.format(hr.setup_mutation_message(
                                 [".git/refs/tags/planted", "refs/tags/planted"])), 1))
            for fail, why in (("mise is gone", hr.SESSION_FAILED_ERROR.format("mise is gone")), (None, "snapshotted")):
                snapshot = mock.patch.object(hr, "setup_state_snapshot", return_value=None) if fail is None else None
                with self.subTest(why), snapshot or contextlib.nullcontext():
                    res, rec, _ = self._run(repo, _load(repo)["setup_steps"], fail)
                self.assertEqual((res["ok"], rec["opened"], rec["runs"]), (False, [], []))
                self.assertIn(why, res["error"])


SARIF_REPORT: dict[str, Any] = {"parser": "sarif", "path": "reports/lint.sarif"}
SARIF_CANONICAL: dict[str, Any] = {"parser": "sarif", "path": "reports/lint.sarif", "thresholds": {
    "max_error_count": 0.0, "max_note_count": None, "max_total_count": None, "max_warning_count": None}}


def _report_hook(name: str = "lint", kind: str = "static_check", **report: Any) -> dict[str, Any]:
    return {"name": name, "kind": kind, "command": "make lint", "report": {**SARIF_REPORT, **report}}


class TestReportSchema(unittest.TestCase):
    """Schema-v3 hook ``report``: validation, unique paths, the schema-v2 refusal and the `verify.md` round trip."""

    def test_v3_report_validates_to_its_canonical_form_and_report_free_hooks_are_unchanged(self) -> None:
        hooks = [{"name": "plain", "kind": "custom", "command": " x "}, _report_hook()]
        self.assertEqual(hs.validate_manifest(_v3(hooks=hooks)), [])
        plain, lint = hs.validate_hooks(hooks)
        self.assertEqual(plain, {"name": "plain", "kind": "custom", "command": "x", "optional": False})
        self.assertEqual(lint["report"], SARIF_CANONICAL)
        explicit = _report_hook(thresholds={"max_error_count": 0, "max_warning_count": None})
        self.assertEqual(hs.validate_hooks([explicit])[0]["report"], SARIF_CANONICAL)
        mutation = {"name": "m", "kind": "mutation", "command": "x",
                    "report": {"parser": "mutation_v2", "path": "a/m.json", "thresholds": {"min_mutation_score": 100}}}
        self.assertEqual(hs.validate_hooks([mutation])[0]["report"]["thresholds"]["min_mutation_score"], 100.0)

    def test_report_is_schema_v3_only(self) -> None:
        errors = hs.validate_manifest(_v2(hooks=[{"name": "plain", "kind": "custom", "command": "x"}, _report_hook()]),
                                      allow_legacy_v2=True)
        self.assertEqual(errors, [f"harness.json hooks[1].report requires a schema_version 3 harness.json "
                                  f"({hs.MIGRATE_HINT})"])
        self.assertEqual(hs.validate_manifest(_v2(hooks=[{"name": "plain", "kind": "custom", "command": "x"}]),
                                              allow_legacy_v2=True), [])
        with self.assertRaises(ValueError):
            hs.migrate_manifest(_v2(hooks=[_report_hook()]))
        for manifest in (None, {}, {"schema_version": 2}, {"schema_version": "3"}, {"schema_version": True}):
            with self.subTest(manifest=manifest):
                self.assertEqual(len(hs.hook_report_version_errors(manifest, [_report_hook()])), 1)
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 3}, [_report_hook()]), [])
        self.assertEqual(hs.hook_report_version_errors(None, [{"name": "x"}, "junk"]), [])

    def test_json_string_hooks_declaring_report_are_schema_v3_only(self) -> None:
        plain = {"name": "plain", "kind": "custom", "command": "x"}
        errors = hs.validate_manifest(_v2(hooks=json.dumps([plain, _report_hook()])), allow_legacy_v2=True)
        self.assertEqual(errors, [f"harness.json hooks[1].report requires a schema_version 3 harness.json "
                                  f"({hs.MIGRATE_HINT})"])
        self.assertEqual(hs.validate_manifest(_v2(hooks=json.dumps([plain])), allow_legacy_v2=True), [])
        self.assertEqual(hs.validate_manifest(_v3(hooks=json.dumps([plain, _report_hook()]))), [])
        self.assertEqual(hs.hook_report_version_errors(None, "{not json"), [])
        self.assertEqual(hs.hook_report_version_errors(None, json.dumps({"report": {}})), [])

    def test_unknown_hook_keys_are_rejected_not_dropped(self) -> None:
        for extra in ({"future_gate": True}, {"reports": SARIF_REPORT}, {"Report": SARIF_REPORT}):
            with self.subTest(extra=extra):
                hook = {"name": "lint", "kind": "static_check", "command": "x", **extra}
                errors = hs.validate_manifest(_v3(hooks=[hook]))
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(f"hooks[0] (lint) has unknown key(s) {next(iter(extra))!r}", errors[0])
                with self.assertRaisesRegex(ValueError, "unknown key"):
                    hs.validate_hooks([hook])
        full = {"name": "f", "kind": "formal_spec", "command": "x", "optional": True, "timeout": 5,
                "description": "d", "covers": ["a/**"], "sync_commit": "a" * 40, "bounds": "b",
                "mutation_proof": {"command": "y", "verified_commit": "a" * 40}, "trace_config": "t.json"}
        self.assertEqual(sorted(hs.validate_hooks([full])[0]), sorted(full))
        self.assertEqual(set(hs.HOOK_KEYS), {"name", "kind", "command", "optional", "timeout", "description",
                                              "report", "exclusive", "resources", *hs.HOOK_META_KEYS})

    def test_invalid_report_configs_are_schema_errors(self) -> None:
        bad: list[tuple[Any, str]] = [
            (None, "must be an object"), ([], "must be an object"), ("sarif", "must be an object"),
            ({**SARIF_REPORT, "extra": 1}, "parser, path and optional thresholds"),
            ({"parser": "nope", "path": "a.sarif"}, "report.parser must be one of"),
            ({"parser": "mutation_v2", "path": "a.json"}, "supports only mutation hooks"),
            ({**SARIF_REPORT, "thresholds": {"max_bogus": 1}}, "keys among"),
            ({**SARIF_REPORT, "thresholds": []}, "keys among"),
            ({**SARIF_REPORT, "thresholds": {"max_error_count": -1}}, "finite non-negative"),
            ({**SARIF_REPORT, "thresholds": {"max_error_count": float("nan")}}, "finite non-negative"),
            ({**SARIF_REPORT, "thresholds": {"max_error_count": float("inf")}}, "finite non-negative"),
            ({**SARIF_REPORT, "thresholds": {"max_error_count": True}}, "finite non-negative"),
            ({**SARIF_REPORT, "thresholds": {"max_error_count": "0"}}, "finite non-negative"),
        ]
        bad += [({"parser": "sarif", "path": path}, "report.path") for path in (
            None, "", "/abs/a.sarif", "../a.sarif", "a/../b.sarif", "./a.sarif", "a//b.sarif", "a/*.sarif",
            "a\\b.sarif", "a b.sarif", "a/", "holdout/a.sarif", ".git/a.sarif", "x/.factonio/a.sarif", "a.json",
            "a.sarif.txt", "a" * 300 + ".sarif")]
        for raw, needle in bad:
            with self.subTest(raw=raw):
                hook = {"name": "lint", "kind": "static_check", "command": "x", "report": raw}
                errors = hs.validate_manifest(_v3(hooks=[hook]))
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("hooks[0] (lint).report", errors[0])
                self.assertIn(needle, errors[0])
        score = {"name": "m", "kind": "mutation", "command": "x",
                 "report": {"parser": "mutation_v2", "path": "m.json", "thresholds": {"min_mutation_score": 100.5}}}
        self.assertIn("at most 100", hs.validate_manifest(_v3(hooks=[score]))[0])

    def test_two_hooks_may_not_share_a_report_path(self) -> None:
        for second in ("reports/lint.sarif", "Reports/LINT.sarif"):
            with self.subTest(second=second):
                hooks = [_report_hook(), _report_hook("types", path=second)]
                errors = hs.validate_manifest(_v3(hooks=hooks))
                self.assertEqual(len(errors), 1)
                self.assertIn("'lint' and 'types' share report.path", errors[0])
        self.assertEqual(hs.validate_manifest(_v3(hooks=[_report_hook(), _report_hook("t", path="b.sarif")])), [])

    def test_verify_md_round_trips_report_losslessly_and_omits_it_when_absent(self) -> None:
        from factonio.harness import markdown as hm

        hooks = hs.validate_hooks([_report_hook(thresholds={"max_warning_count": 3}),
                                   {"name": "plain", "kind": "custom", "command": "x"}])
        md = hm.render_verify_md(_v3(hooks=hooks))
        self.assertIn('report: `{"parser":"sarif","path":"reports/lint.sarif","thresholds":{"max_error_count":0.0,',
                      md)
        self.assertIn("- **plain** (`custom`, required): `x`\n", md)
        parsed = hm.parse_md_hooks(hm.split_sections(md)["Hooks"])
        self.assertEqual(hs.validate_hooks(parsed), hooks)
        self.assertEqual(hm.parse_hook_metadata_md(" [report: `{not json`]"), {"report": "{not json"})
        self.assertEqual(hm.parse_hook_metadata_md(" [report: `null`]"), {"report": None})
        with self.assertRaises(ValueError):
            hs.validate_hooks([{"name": "x", "kind": "custom", "command": "x", "report": "{not json"}])

    def test_verify_md_hooks_with_report_need_a_v3_manifest(self) -> None:
        md_hooks = [_report_hook()]
        for manifest, errors in ((None, 1), (_v2(), 1), (_v3(), 0), (_v3(hooks=[]), 0)):
            with self.subTest(manifest=manifest):
                info = {"present": True, "hooks": md_hooks, "manifest": manifest}
                got = hr.verify_md_hook_errors(info)
                self.assertEqual(len(got), errors, got)
                if got:
                    self.assertTrue(got[0].startswith("verify.md hooks[0].report requires a schema_version 3"))
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            _write(repo, ".factonio/verify.md", "## Hooks\n- **lint** (`static_check`): `true` [report: "
                                                '`{"parser":"sarif","path":"a.sarif"}`]\n')
            with self.assertRaisesRegex(ValueError, "requires a schema_version 3"):
                hr.selected_hooks(repo, None, None)
            _write(repo, ".factonio/harness.json", json.dumps(_v2()))
            with self.assertRaisesRegex(ValueError, "schema_version 2 is retired"):
                hr.selected_hooks(repo, None, None)

class TestEmptySetupSteps(unittest.TestCase):
    """`"setup_steps": []` validates and behaves like an omitted key (no setup runs)."""

    def test_empty_setup_steps_validates_and_runs_no_setup(self) -> None:
        from factonio.harness import check_harness

        self.assertEqual(hs.normalize_setup_steps({"setup_steps": []}), [])
        self.assertEqual(hs.validate_manifest(_v3(setup_steps=[])), [])
        for bad in (None, "make deps", {}, [{"cwd": ".", "argv": ["x"]}] * 33, [{"cwd": ".", "argv": "make"}]):
            with self.subTest(bad=bad):
                self.assertTrue(any("setup_steps" in e for e in hs.validate_manifest(_v3(setup_steps=bad))))
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            marker = home / "dep-hook"
            data = _load(repo)
            data["hooks"] = [{"name": "arch", "kind": "architecture", "optional": False,
                              "command": _py(f"open({str(marker)!r}, 'w')")}]
            _save(repo, {**data, "setup_steps": []})
            _commit_all(repo, "empty setup")
            approve_test_repo(repo)
            res = check_harness(str(repo), run_hooks=True)
            self.assertTrue(res["ok"] and res["valid"], res["errors"])
            self.assertFalse(any("setup_steps" in e or "Setup failed" in e for e in res["errors"]))
            self.assertEqual((res["setup"]["ran"], res["setup"]["status"]), (False, "skipped"))
            self.assertTrue(marker.exists())

