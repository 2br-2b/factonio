"""Formal verification: the pure-core `formal_verification` contracts (JSONL boundary traces, trace config, Quint
replay generation, formal drift classification, earned fast path), `tools/formal_trace_check.py` and its negative
controls, the `formal_spec` `trace_config` hook metadata and `harness verify-trace`,
`spawn_verification_pair(fast_path=...)`, the `panel-consensus-formal` model of
`verification.aggregate_panel_verdicts`, the `fast-path-formal` model of
`formal_verification.evaluate_verification_fast_path` (isolated from CI's panel-scoped
`$FACTONIO_FORMAL_TRACE_JSONL`), the `publish_merge.qnt` model of `verification.land_gate` (`--spec publish-merge`),
and both hooks' manifest wiring and squash-safe `covered_sha256` freshness. CI's `harness` job runs
both live `formal_spec` hooks on every PR."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as futures_wait
from pathlib import Path
from typing import Any
from unittest import mock

from tests import test_verify_harness
from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import approve_test_repo
from tests.test_verify_harness import (
    _commit_all,
    _copy_tracked_checkout,
    _formal,
    _git,
    _make_repo,
    _write,
)

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.verification import formal as fv

TOOL = PLUGIN_ROOT / "tools" / "formal_trace_check.py"
FORMAL = PLUGIN_ROOT / ".factonio" / "formal"
PANEL_CONFIG_REL = ".factonio/formal/panel_consensus_trace.json"
FAST_PATH_CONFIG_REL = ".factonio/formal/fast_path_trace.json"
HAS_NPX = shutil.which("npx") is not None


def _load_tool() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("_formal_trace_check", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_formal_trace_check"] = module
    spec.loader.exec_module(module)
    return module


tool = _load_tool()


def _panel_config() -> dict[str, Any]:
    return json.loads((PLUGIN_ROOT / PANEL_CONFIG_REL).read_text(encoding="utf-8"))


def _line(**record: Any) -> str:
    return json.dumps(record)


def _rec(seq: int, event: str = "init", state: Any = None, **extra: Any) -> dict[str, Any]:
    return {"seq": seq, "event": event, "state": {} if state is None else state, **extra}


def _jsonl(*records: Any) -> str:
    return "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records)


# `tools/formal_trace_check.py` plus the production modules its `_load` imports, `adapters/` included (the checkout is
# never the cwd).
_FIXTURE_FILES = ("tools/formal_trace_check.py", *(f"src/factonio/foundation/{m}.py" for m in (
    "vocabulary", "validators", "store_kanban", "kanban_subscribe", "journey_contract", "ports", "registries",
    "git_cli")),
    "src/factonio/verification/panel.py", "src/factonio/verification/formal.py",
    *(f"src/factonio/verification/{m}.py" for m in (
        "formal_parts/__init__", "formal_parts/contracts", "panel_parts/__init__", "panel_parts/stamps",
        "panel_parts/consensus", "panel_parts/refs", "land_gate", "deferred_criteria")))


def _formal_fixture(root: Path) -> Path:
    """Copy the trace checker, its import closure and `.factonio/formal/` into ``root / "fixture"`` (no git)."""
    fixture = root / "fixture"
    for rel in _FIXTURE_FILES:
        (fixture / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PLUGIN_ROOT / rel, fixture / rel)
    for pkg in ("trail", "adapters", "config/config"):
        shutil.copytree(PLUGIN_ROOT / "src/factonio" / pkg, fixture / "src/factonio" / pkg, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(FORMAL, fixture / ".factonio" / "formal")
    return fixture


def _run_tool(*argv: str, env: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    """Run `tools/formal_trace_check.py` in-process from a temp copy of `.factonio/formal/` (``--json`` receipt)."""
    out, err = io.StringIO(), io.StringIO()
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="factonio-formal-run-") as tmp:
        shutil.copytree(FORMAL, Path(tmp) / ".factonio" / "formal")
        try:
            os.chdir(tmp)
            with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                try:
                    code = tool.main([*argv, "--json"])
                except SystemExit as exc:  # argparse usage errors
                    code = int(exc.code or 0)
        finally:
            os.chdir(cwd)
    try:
        payload = json.loads(out.getvalue())
    except ValueError:
        payload = {"raw": out.getvalue(), "stderr": err.getvalue()}
    return code, payload


ARTIFACTS = ("fast_path.qnt", "fast_path_broken.qnt", "fast_path_trace.json", "fast_path_invalid_trace.jsonl")
# The env a CI step exports for the panel hook; it must never leak into the fast-path replay.
CLEAN_ENV = {"FACTONIO_FORMAL_TRACE_JSONL": "", "FACTONIO_FAST_PATH_TRACE_JSONL": "",
             "FACTONIO_PUBLISH_MERGE_TRACE_JSONL": ""}
PUBLISH_MERGE_CONFIG_REL = ".factonio/formal/publish_merge_trace.json"
FINAL_MODES = {
    "earned_fast_path_skips_exploratory_checks": ("fast_path", False),
    "holdout_keeps_diff_fast_path_requires_exploratory_checks": ("fast_path", True),
    "subflag_bad_and_high_rigor_escalate_to_full": ("full", True),
    "duplicate_hook_clears_rungs_and_escalates": ("full", True),
    "high_risk_file_escalates_even_when_glob_covered": ("full", True),
}


def _fast_path_config() -> dict[str, Any]:
    return fv.validate_trace_config(json.loads((PLUGIN_ROOT / FAST_PATH_CONFIG_REL).read_text(encoding="utf-8")))


def _records() -> list[dict[str, Any]]:
    return [json.loads(line) for line in tool.emit_fast_path_traces().splitlines()]


def _harness_manifest() -> dict[str, Any]:
    return json.loads((PLUGIN_ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))


@functools.cache
def _live_audit() -> dict[str, Any]:
    from factonio.harness import audit_harness

    with isolated_hermes_home(stores=True):
        return audit_harness(str(PLUGIN_ROOT), record_trail=False)


def _assert_covered_digest_fresh(case: unittest.TestCase, name: str, facade: str) -> None:
    """``name`` declares a `covered_sha256` (mirrored in `verify.md`) equal to the digest of its covered ``facade`` and
    every file of the ``<facade stem>_parts/`` package beside it (the `covers` globs), so its
    freshness never resolves the provenance-only `sync_commit` (squash merges cannot orphan it), at HEAD and live."""
    from factonio.harness import check_formal_specs_at_commit, validate_hooks
    from factonio.harness.markdown import parse_md_hooks
    from factonio.harness.schema import covered_content_digest

    hook = {h["name"]: h for h in validate_hooks(_harness_manifest()["hooks"])}[name]
    declared = hook["covered_sha256"]
    case.assertRegex(declared, r"^[0-9a-f]{64}$")
    case.assertRegex(hook["sync_commit"], r"^[0-9a-f]{40}$")
    case.assertEqual(hook["sync_commit"], hook["mutation_proof"]["verified_commit"])
    md_hook = {h["name"]: h for h in parse_md_hooks(
        (PLUGIN_ROOT / ".factonio" / "verify.md").read_text(encoding="utf-8"))}[name]
    case.assertEqual((md_hook["covers"], md_hook["sync_commit"], md_hook["covered_sha256"]),
                     (hook["covers"], hook["sync_commit"], declared))
    parts = facade.removesuffix(".py") + "_parts"
    case.assertEqual(hook["covers"], [facade, f"{parts}/**"])
    covered = [facade, *(p.relative_to(PLUGIN_ROOT).as_posix() for p in (PLUGIN_ROOT / parts).glob("*.py"))]
    case.assertGreater(len(covered), 2, covered)
    entries = []
    for rel in covered:
        path = PLUGIN_ROOT / rel
        case.assertTrue(path.is_file() and not path.is_symlink(), rel)
        mode = "100755" if os.stat(path).st_mode & 0o100 else "100644"
        entries.append((rel, mode, hashlib.sha256(path.read_bytes()).hexdigest()))
    case.assertEqual(covered_content_digest(entries), declared)
    at_head = check_formal_specs_at_commit(PLUGIN_ROOT, "HEAD")
    case.assertIn(name, at_head["formal_specs"])
    case.assertEqual((at_head["ok"], at_head["findings"], at_head["stale_formal_specs"],
                      at_head["unresolved_sync_commits"]), (True, [], [], []), at_head)
    audit = _live_audit()
    formal = audit["formal_invariants"]
    case.assertEqual((formal["unresolved_sync_commits"], formal["stale_formal_specs"], audit["unresolved_sync_commits"],
                      audit["stale_formal_specs"]), ([], [], [], []), formal)
    entry = {i["name"]: i for i in formal["invariants"]}[name]
    case.assertEqual((entry["status"], entry["sync_source"], entry["covered_sha256"], entry["live_covered_sha256"],
                      entry["changed_files"]), ("in_sync", "covered_sha256", declared, declared, []), entry)


# The Quint (`npx`) cases are independent `tools/formal_trace_check.py` subprocesses: `setUpModule` starts them all on a
# bounded pool while the in-process tests run (`load_tests` orders the consuming classes last). Each job gets its own
# TMPDIR and the import-time env (never a test's patched HOME / HERMES_HOME, whose mutation would race a worker's
# `os.environ` read). One warm-up run goes first so a cold npx cache installs Quint once instead of racing
# concurrent installs into the same `_npx` dir.
_BASE_ENV = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
_QUINT_WORKERS = 4
_QUINT_LOCK = threading.Lock()
_QUINT: dict[str, Any] = {}

ToolRun = tuple[int, dict[str, Any], list[str]]


def _quint_leftovers(tmp: str) -> list[str]:
    return [n for n in os.listdir(tmp) if n.startswith("factonio-quint-")]


def _tool_proc(root: Path, *argv: str, env: dict[str, str], cwd: Path, tmp: str = "",
               bytecode: bool = False) -> ToolRun:
    """Run `tools/formal_trace_check.py ... --json` as a subprocess; returns (exit, receipt, leftover quint dirs)."""
    tmp = tmp or tempfile.mkdtemp(prefix="job-", dir=root)
    full = {**_BASE_ENV, **env, "TMPDIR": tmp}
    if not bytecode:
        full["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run([sys.executable, "tools/formal_trace_check.py", *argv, "--json"], cwd=cwd, env=full,
                          capture_output=True, text=True, check=False, timeout=600)
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        payload = {"raw": proc.stdout, "stderr": proc.stderr}
    return proc.returncode, payload, _quint_leftovers(tmp)


def _quint_inputs(root: Path) -> dict[str, Path]:
    inputs = root / "inputs"
    inputs.mkdir()
    files = {"panel": (inputs / "panel_trace.jsonl", tool.emit_panel_traces()),
             "fast_path": (inputs / "fast_path.jsonl", tool.emit_fast_path_traces()),
             "out_of_order": (inputs / "bad.jsonl", _jsonl(_rec(1), _rec(3)))}
    for path, text in files.values():
        path.write_text(text, encoding="utf-8")
    return {name: path for name, (path, _) in files.items()}


def _fast_path_jobs(inputs: dict[str, Path]) -> dict[str, tuple[tuple[str, ...], dict[str, str]]]:
    """name -> (argv after ``--config <fast-path config>``, env overrides)."""
    replay = ("--self-trace-fast-path", "--skip-model-check")
    return {
        "fp_model": (("--self-trace-fast-path",), {**CLEAN_ENV, "FACTONIO_FORMAL_TRACE_JSONL": str(inputs["panel"])}),
        "fp_override": (replay, {**CLEAN_ENV, "FACTONIO_FAST_PATH_TRACE_JSONL": str(inputs["fast_path"])}),
        "fp_override_panel": (replay, {**CLEAN_ENV, "FACTONIO_FAST_PATH_TRACE_JSONL": str(inputs["panel"])}),
        "fp_broken": (("--spec", ".factonio/formal/fast_path_broken.qnt", "--module", "fast_path_broken"), CLEAN_ENV),
        "fp_nonvacuity": (("--invariant", "never_skips_exploratory_checks"), CLEAN_ENV),
    }


def _publish_merge_jobs() -> dict[str, tuple[str, ...]]:
    """name -> full argv of the `publish_merge.qnt` jobs (the preset, the broken model and non-vacuity probes)."""
    cfg, broken = ("--config", PUBLISH_MERGE_CONFIG_REL), (
        "--spec", ".factonio/formal/publish_merge_broken.qnt", "--module", "publish_merge_broken",
        "--self-trace-publish-merge")
    return {
        "pm_preset": ("--spec", "publish-merge"),
        "pm_broken": (*cfg, *broken),
        "pm_broken_replay": (*cfg, *broken, "--skip-model-check"),
        "pm_never_lands": (*cfg, "--invariant", "never_lands"),
        "pm_never_publishes": (*cfg, "--invariant", "never_publishes"),
        "pm_never_lands_untracked": (*cfg, "--invariant", "never_lands_untracked"),
        "pm_never_lands_with_specialist_pass": (*cfg, "--invariant", "never_lands_with_specialist_pass"),
    }


def _panel_emit_and_replay(root: Path, env: dict[str, str], fixture: Path) -> tuple[ToolRun, ToolRun, str]:
    tmp = tempfile.mkdtemp(prefix="job-", dir=root)
    out = str(Path(tmp) / "panel_trace.jsonl")
    emitted = _tool_proc(root, "--emit-panel-trace", out, env=env, cwd=fixture, tmp=tmp)
    replay = _tool_proc(root, "--config", PANEL_CONFIG_REL, "--skip-model-check", cwd=fixture, tmp=tmp,
                        env={**env, "FACTONIO_FORMAL_TRACE_JSONL": out})
    return emitted, replay, out


def _cold_checkout(root: Path) -> dict[str, Any]:
    """Snapshot the cold clone (main thread: `_git` inherits `os.environ`) before its replay job runs."""
    clone = _copy_tracked_checkout(PLUGIN_ROOT, root / "cold" / "factonio")
    status = ["git", "--no-optional-locks", "status", "--porcelain", "--ignored"]
    return {"clone": clone, "status": status, "tree": _tree(clone),
            "status_before": subprocess.run(status, cwd=clone, capture_output=True, text=True, check=True).stdout}


def _tree(clone: Path) -> set[str]:
    return {str(p.relative_to(clone)) for p in clone.rglob("*") if ".git" not in p.relative_to(clone).parts}


def _submit_panel_jobs(pool: ThreadPoolExecutor, gated: Any, root: Path, inputs: dict[str, Path],
                       fixture: Path) -> dict[str, Any]:
    run = functools.partial(_tool_proc, root, cwd=fixture)
    env = {"FACTONIO_FORMAL_TRACE_JSONL": ""}
    jobs = {
        "panel_broken": pool.submit(gated, run, "--config", PANEL_CONFIG_REL, "--spec",
                                    ".factonio/formal/panel_consensus_broken.qnt", "--module",
                                    "panel_consensus_broken", env=env),
        "panel_invalid": pool.submit(gated, run, "--config", PANEL_CONFIG_REL, "--skip-model-check", "--trace",
                                     ".factonio/formal/panel_consensus_invalid_trace.jsonl", env=env),
        "panel_out_of_order": pool.submit(gated, run, "--config", PANEL_CONFIG_REL, "--skip-model-check",
                                          env={**env, "FACTONIO_FORMAL_TRACE_JSONL": str(inputs["out_of_order"])}),
        "panel_emit_replay": pool.submit(gated, _panel_emit_and_replay, root, env, fixture),
    }
    try:
        cold = _cold_checkout(root)
    except unittest.SkipTest as exc:  # not a git checkout: only the cold-checkout test skips
        return {**jobs, "cold": exc}
    jobs["panel_cold"] = pool.submit(gated, run, "--config", PANEL_CONFIG_REL, "--self-trace-panel", env=env,
                                     cwd=cold["clone"], tmp=tempfile.mkdtemp(prefix="job-", dir=root), bytecode=True)
    return {**jobs, "cold": cold}


def _start_quint_jobs() -> dict[str, Any]:
    with _QUINT_LOCK:
        if _QUINT:
            return _QUINT
        root = Path(tempfile.mkdtemp(prefix="factonio-formal-jobs-"))
        pool = ThreadPoolExecutor(max_workers=_QUINT_WORKERS, thread_name_prefix="quint")
        _QUINT.update(root=root, pool=pool)
        inputs, fixture = _quint_inputs(root), _formal_fixture(root)
        warm = pool.submit(_tool_proc, root, "--config", FAST_PATH_CONFIG_REL, "--skip-model-check", "--trace",
                           ".factonio/formal/fast_path_invalid_trace.jsonl", env=CLEAN_ENV, cwd=fixture)

        def gated(fn: Any, *args: Any, **kwargs: Any) -> Any:
            warm.result()
            return fn(*args, **kwargs)

        _QUINT.update(gated=gated, fp_invalid=warm)
        for name, (argv, env) in _fast_path_jobs(inputs).items():
            _QUINT[name] = pool.submit(gated, _tool_proc, root, "--config", FAST_PATH_CONFIG_REL, *argv, env=env,
                                       cwd=fixture)
        _QUINT.update(_submit_panel_jobs(pool, gated, root, inputs, fixture))
        pm_env = {**CLEAN_ENV, "FACTONIO_FORMAL_TRACE_JSONL": str(inputs["panel"])}
        for name, argv in _publish_merge_jobs().items():
            _QUINT[name] = pool.submit(gated, _tool_proc, root, *argv, env=pm_env, cwd=fixture)
        return _QUINT


def _quint(name: str) -> Any:
    return _start_quint_jobs()[name].result()


def _quint_consumers() -> tuple[type[unittest.TestCase], ...]:
    return (TestFastPathQuint, TestFormalTraceCheckTool, TestVerifyFormalTrace, TestPublishMergeQuint)


def _flatten(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    return [t for s in suite for t in (_flatten(s) if isinstance(s, unittest.TestSuite) else [s])]


_EAGER_QUINT = False


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: Any) -> unittest.TestSuite:
    """Quint-consuming classes run last, so the pool `setUpModule` starts overlaps every in-process test."""
    global _EAGER_QUINT
    quint = _quint_consumers()
    cases = _flatten(tests)
    last = [t for t in cases if isinstance(t, quint)]
    _EAGER_QUINT = HAS_NPX and bool(last)
    return unittest.TestSuite([*(t for t in cases if not isinstance(t, quint)), *last])


def setUpModule() -> None:
    if _EAGER_QUINT:
        _start_quint_jobs()


def tearDownModule() -> None:
    with _QUINT_LOCK:
        if _QUINT:
            _QUINT["pool"].shutdown(wait=True, cancel_futures=True)
            shutil.rmtree(_QUINT["root"], ignore_errors=True)
            _QUINT.clear()


class TestTraceParser(unittest.TestCase):
    def test_real_panel_traces_parse_against_the_committed_config(self):
        cfg = fv.validate_trace_config(_panel_config())
        parsed = fv.parse_and_validate_trace(tool.emit_panel_traces(), allowed_events=cfg["event_actions"],
                                             state_vars=cfg["state_vars"])
        self.assertEqual((parsed["schema_version"], parsed["trace_count"], parsed["record_count"]), (1, 5, 19))
        self.assertEqual(list(parsed["traces"]), [name for name, _ in tool.PANEL_SCENARIOS])
        for records in parsed["traces"].values():
            self.assertEqual([r["seq"] for r in records], list(range(1, len(records) + 1)))
            self.assertEqual(records[0]["event"], "init")

    def test_interleaved_trace_ids_keep_per_trace_sequences(self):
        raw = _jsonl(_rec(1, trace_id="a"), _rec(1, trace_id="b"), _rec(2, "step", trace_id="a", ts="t1"),
                     "", "   ", _rec(2, "step", trace_id="b"))
        parsed = fv.parse_and_validate_trace(raw)
        self.assertEqual((parsed["trace_count"], parsed["record_count"]), (2, 4))
        self.assertEqual(parsed["traces"]["a"][1], {"seq": 2, "trace_id": "a", "event": "step", "args": {},
                                                    "state": {}, "ts": "t1"})
        self.assertEqual(fv.parse_and_validate_trace(_jsonl(_rec(1)))["traces"]["default"][0]["trace_id"], "default")

    def test_fail_closed_on_every_malformed_record(self):
        big = "x" * (fv.TRACE_MAX_LINE_BYTES + 1)
        bad = {
            "empty": "",
            "blank": " \n\n\t\n",
            "invalid json": "{nope}\n",
            "array line": "[1, 2]\n",
            "scalar line": "3\n",
            "unknown key": _jsonl({**_rec(1), "extra": 1}),
            "missing state": _jsonl({"seq": 1, "event": "init"}),
            "missing seq": _jsonl({"event": "init", "state": {}}),
            "bool seq": _jsonl({**_rec(1), "seq": True}),
            "zero seq": _jsonl(_rec(0)),
            "string seq": _jsonl({**_rec(1), "seq": "1"}),
            "float seq": _jsonl({**_rec(1), "seq": 1.0}),
            "gap": _jsonl(_rec(1), _rec(3, "step")),
            "repeat": _jsonl(_rec(1), _rec(1, "step")),
            "starts at 2": _jsonl(_rec(2)),
            "unsafe event": _jsonl(_rec(1, "add-lane")),
            "digit event": _jsonl(_rec(1, "1init")),
            "reserved event": _jsonl(_rec(1, "module")),
            "non-str event": _jsonl(_rec(1, 5)),
            "unsafe trace_id": _jsonl(_rec(1, trace_id="a b")),
            "path trace_id": _jsonl(_rec(1, trace_id="../x")),
            "state not object": _jsonl(_rec(1, state=[1])),
            "unsafe state key": _jsonl(_rec(1, state={"bad key": 1})),
            "args not object": _jsonl({**_rec(1), "args": [1]}),
            "unsafe args key": _jsonl({**_rec(1), "args": {"a.b": 1}}),
            "nan": '{"seq": 1, "event": "init", "state": {"x": NaN}}\n',
            "infinity": '{"seq": 1, "event": "init", "state": {"x": -Infinity}}\n',
            "overflow float": '{"seq": 1, "event": "init", "state": {"x": 1e999}}\n',
            "control char": _jsonl(_rec(1, state={"x": "a\u0007b"})),
            "nested control char": _jsonl(_rec(1, state={"x": [{"y": "a\nb"}]})),
            "c1 char": _jsonl(_rec(1, state={"x": "a\u0085b"})),
            "ts not str": _jsonl({**_rec(1), "ts": 5}),
            "ts too long": _jsonl({**_rec(1), "ts": "t" * 65}),
            "oversized line": _jsonl(_rec(1, state={"x": big})),
            "too deep": _jsonl(_rec(1, state={"x": [[[[[[[[[[1]]]]]]]]]]})),
            "too many records": _jsonl(*[_rec(i, "step" if i > 1 else "init")
                                         for i in range(1, fv.TRACE_MAX_RECORDS + 2)]),
        }
        for label, raw in bad.items():
            with self.assertRaises(ValueError, msg=label):
                fv.parse_and_validate_trace(raw)
        with self.assertRaises(ValueError):
            fv.parse_and_validate_trace(None)
        self.assertEqual(fv.parse_and_validate_trace(_jsonl(*[_rec(i, "step" if i > 1 else "init") for i in
                                                              range(1, fv.TRACE_MAX_RECORDS + 1)]))["record_count"],
                         fv.TRACE_MAX_RECORDS)

    def test_allowed_events_and_state_vars_pin_the_vocabulary(self):
        events = {"init": [], "add": ["x", "y"]}
        ok = _jsonl(_rec(1, state={"n": 0}), {**_rec(2, "add", {"n": 1}), "args": {"y": 2, "x": 1}})
        self.assertEqual(fv.parse_and_validate_trace(ok, allowed_events=events, state_vars=["n"])["record_count"], 2)
        for raw in (
            _jsonl(_rec(1), _rec(2, "remove")),
            _jsonl(_rec(1), {**_rec(2, "add"), "args": {"x": 1}}),
            _jsonl(_rec(1), {**_rec(2, "add"), "args": {"x": 1, "y": 2, "z": 3}}),
            _jsonl(_rec(1), _rec(2, "add")),
            _jsonl(_rec(1, state={"m": 0})),
        ):
            with self.assertRaises(ValueError, msg=raw):
                fv.parse_and_validate_trace(raw, allowed_events=events, state_vars=["n"])


class TestTraceConfig(unittest.TestCase):
    def test_committed_config_normalizes_with_defaults(self):
        cfg = fv.validate_trace_config(_panel_config())
        self.assertEqual((cfg["spec_path"], cfg["module"], cfg["invariants"], cfg["set_vars"]),
                         (".factonio/formal/panel_consensus.qnt", "panel_consensus", ["safety_inv"], ["known_vendors"]))
        self.assertEqual((cfg["max_samples"], cfg["max_steps"], cfg["seed"]), (500, 8, 42))
        minimal = {k: v for k, v in _panel_config().items() if k not in ("max_samples", "max_steps", "seed", "set_vars")}
        cfg = fv.validate_trace_config(minimal)
        self.assertEqual((cfg["max_samples"], cfg["max_steps"], cfg["seed"], cfg["set_vars"]),
                         (fv.DEFAULT_MAX_SAMPLES, fv.DEFAULT_MAX_STEPS, fv.DEFAULT_SEED, []))
        self.assertEqual(fv.validate_trace_config({**_panel_config(), "seed": 0})["seed"], 0)

    def test_fail_closed_config(self):
        base = _panel_config()
        bad_paths = ("/abs/m.qnt", "m.qnt/", "./m.qnt", "a//m.qnt", "a\\m.qnt", "a/../m.qnt", "a/*.qnt", "m?.qnt",
                     "a/[m].qnt", "{a,b}.qnt", " m.qnt", "m.qnt ", "a b/m.qnt", "m.tla", "a/m-x.qnt", "a/1m.qnt",
                     ".qnt", "a/\u0007m.qnt", 5, None)
        cases: list[Any] = [{**base, "spec_path": p} for p in bad_paths]
        cases += [
            [], "x", None,
            {**base, "schema_version": 2}, {**base, "schema_version": True}, {**base, "schema_version": "1"},
            {**base, "extra": 1}, {k: v for k, v in base.items() if k != "module"},
            {**base, "module": "bad-module"}, {**base, "module": "module"}, {**base, "stutter_action": ""},
            {**base, "invariants": []}, {**base, "invariants": ["a", "a"]}, {**base, "invariants": "safety_inv"},
            {**base, "state_vars": []}, {**base, "state_vars": ["x y"]},
            {**base, "set_vars": ["not_a_state_var"]}, {**base, "set_vars": "known_vendors"},
            {**base, "event_actions": {"add_lane": []}}, {**base, "event_actions": {"init": ["x"]}},
            {**base, "event_actions": {"init": [], "bad-event": []}}, {**base, "event_actions": []},
            {**base, "event_actions": {"init": [], "add": ["x", "x"]}},
            {**base, "max_samples": 0}, {**base, "max_steps": True}, {**base, "max_steps": 2.0},
            {**base, "seed": -1}, {**base, "max_samples": "500"},
        ]
        for raw in cases:
            with self.assertRaises(ValueError, msg=raw):
                fv.validate_trace_config(raw)


class TestQuintReplay(unittest.TestCase):
    def test_quint_literal(self):
        cases = [(True, "true"), (False, "false"), (0, "0"), (-3, "-3"), (42, "42"), ("openai", '"openai"'),
                 ("", '""')]
        for value, lit in cases:
            self.assertEqual(fv.quint_literal(value), lit)
        self.assertEqual(fv.quint_literal([3, 1, 2]), "List(3, 1, 2)")
        self.assertEqual(fv.quint_literal(["b", "a", "b"], as_set=True), 'Set("a", "b")')
        self.assertEqual(fv.quint_literal([], as_set=True), "Set()")
        self.assertEqual(fv.quint_literal([]), "List()")
        for bad in (None, 1.5, {"a": 1}, [[1]], [1, "a"], [True, 1], 'say "hi"', "a\\b", "a\nb", "\u0085"):
            with self.assertRaises(ValueError, msg=bad):
                fv.quint_literal(bad)
        with self.assertRaises(ValueError):
            fv.quint_literal("openai", as_set=True)

    def test_generated_replay_asserts_state_and_invariants_after_every_step(self):
        cfg = _panel_config()
        parsed = fv.parse_and_validate_trace(tool.emit_panel_traces())
        module = fv.generate_quint_trace_replay(parsed, cfg)
        self.assertEqual(module, fv.generate_quint_trace_replay(parsed, cfg))
        self.assertTrue(module.startswith("// Generated by factonio formal_verification (trace schema v1)"))
        self.assertIn('module _factonio_trace_replay {\n  import panel_consensus.* from "./panel_consensus"', module)
        self.assertEqual(module.count("run trace_"), 5)
        self.assertIn("// trace_id: two_vendor_pass\n  run trace_1_Test = init\n", module)
        self.assertIn('.then(add_lane("openai", "done", "pass"))', module)
        self.assertIn('.then(resolve_pending_lane("pass"))', module)
        self.assertIn('assert(known_vendors == Set("anthropic", "openai"))', module)
        self.assertEqual(module.count("assert(safety_inv)"), 19)
        self.assertEqual(module.count(", stutter })"), 19)
        named = fv.generate_quint_trace_replay(parsed, cfg, replay_module="other_replay")
        self.assertIn("module other_replay {", named)

    def test_replay_generation_fails_closed(self):
        cfg = _panel_config()
        no_init = fv.parse_and_validate_trace(_jsonl(_rec(1, "add_lane", args={"vendor": "a", "status": "done",
                                                                                "bucket": "pass"})))
        late_init = fv.parse_and_validate_trace(_jsonl(_rec(1), _rec(2)))
        bad_args = fv.parse_and_validate_trace(_jsonl(_rec(1), _rec(2, "add_lane", args={"vendor": "a"})))
        unknown_event = fv.parse_and_validate_trace(_jsonl(_rec(1), _rec(2, "teleport")))
        unknown_state = fv.parse_and_validate_trace(_jsonl(_rec(1, state={"ghost": 1})))
        float_state = fv.parse_and_validate_trace(_jsonl(_rec(1, state={"lane_count": 1.5})))
        for parsed in (no_init, late_init, bad_args, unknown_event, unknown_state, float_state, {"traces": {}}, {}):
            with self.assertRaises(ValueError, msg=parsed):
                fv.generate_quint_trace_replay(parsed, cfg)
        ok = fv.parse_and_validate_trace(_jsonl(_rec(1)))
        for name in ("bad-name", "", "1x"):
            with self.assertRaises(ValueError):
                fv.generate_quint_trace_replay(ok, cfg, replay_module=name)
        with self.assertRaises(ValueError):
            fv.generate_quint_trace_replay(ok, {**cfg, "spec_path": "../x.qnt"})

    def test_quint_argv_is_pinned_and_typescript_only(self):
        base = ["npx", "--yes", "@informalsystems/quint@0.35.0"]
        self.assertEqual(fv.quint_argv("parse", "m.qnt"), [*base, "parse", "m.qnt"])
        self.assertEqual(fv.quint_argv("typecheck", "m.qnt"), [*base, "typecheck", "m.qnt"])
        self.assertEqual(fv.quint_argv("run", "m.qnt", invariants=["a", "b"], max_samples=7, max_steps=3, seed=9),
                         [*base, "run", "--backend", "typescript", "--max-samples", "7", "--max-steps", "3", "--seed",
                          "9", "--invariant", "a and b", "m.qnt"])
        self.assertEqual(fv.quint_argv("test", "r.qnt"), [*base, "test", "--backend", "typescript", "--seed", "1",
                                                          "r.qnt"])
        for bad in (("run", ()), ("run", ("x; rm",)), ("verify", ("a",))):
            with self.assertRaises(ValueError):
                fv.quint_argv(bad[0], "m.qnt", invariants=bad[1])


def _drift(file: str, cls: str, **extra: Any) -> dict[str, Any]:
    return {"file": file, "classification": cls, "summary": f"{cls} in {file}", **extra}


PROVEN = {"model_updated_from_code": True, "model_check_passed": True, "reproved_mutation_ok": True,
          "trace_validation_passed": True}


class TestFormalDriftClassifier(unittest.TestCase):
    def test_separates_model_drift_from_product_bugs(self):
        changes = [
            _drift("verification.py", "no_effect"),
            _drift("verification.py", "model_drifted"),
            _drift("verification.py", "intentional_promise_change", evidence="spec.md: 3 vendors now required"),
            _drift("verification.py", "bug_candidate", replayed_against_code=True),
            _drift("vocabulary.py", "bug_candidate"),
        ]
        res = fv.classify_formal_drift(changes, **PROVEN)
        self.assertEqual(res["counts"], {"no_effect": 1, "model_drifted": 1, "intentional_promise_change": 1,
                                         "bug_candidate": 2})
        self.assertEqual([i["classification"] for i in res["model_drift_items"]],
                         ["model_drifted", "intentional_promise_change"])
        self.assertEqual([(b["file"], b["confirmed_product_bug"]) for b in res["bug_candidate_items"]],
                         [("verification.py", True), ("vocabulary.py", False)])
        self.assertEqual(res["unreplayed_bug_candidates"], ["vocabulary.py"])
        self.assertTrue(res["model_update_required"])
        self.assertFalse(res["can_advance_sync_commit"])
        self.assertTrue(any("product bugs" in r for r in res["blocking_reasons"]))
        self.assertTrue(any("replay" in r for r in res["blocking_reasons"]))

    def test_sync_commit_advances_only_after_every_proof(self):
        drift = [_drift("verification.py", "model_drifted")]
        self.assertTrue(fv.classify_formal_drift(drift, **PROVEN)["can_advance_sync_commit"])
        self.assertTrue(fv.classify_formal_drift([_drift("a.py", "no_effect")], **{**PROVEN,
                        "model_updated_from_code": False})["can_advance_sync_commit"])
        self.assertTrue(fv.classify_formal_drift([], **PROVEN)["can_advance_sync_commit"])
        for flag in PROVEN:
            for falsy in (False, None, 1, "true"):
                res = fv.classify_formal_drift(drift, **{**PROVEN, flag: falsy})
                self.assertFalse(res["can_advance_sync_commit"], (flag, falsy))
                self.assertTrue(res["blocking_reasons"])
        self.assertFalse(fv.classify_formal_drift(drift)["can_advance_sync_commit"])

    def test_items_are_validated_fail_closed(self):
        bad = [
            _drift("a.py", "intentional_promise_change"),
            _drift("a.py", "intentional_promise_change", evidence="   "),
            _drift("a.py", "unknown"),
            _drift("", "no_effect"),
            {**_drift("a.py", "no_effect"), "summary": ""},
            {**_drift("a.py", "no_effect"), "extra": 1},
            _drift("a.py", "bug_candidate", replayed_against_code="yes"),
            _drift("a.py", "model_drifted", evidence=5),
            "a.py",
        ]
        for item in bad:
            with self.assertRaises(ValueError, msg=item):
                fv.classify_formal_drift([item])
        for changes in ("a.py", {"file": "a.py"}, None, 5):
            with self.assertRaises(ValueError):
                fv.classify_formal_drift(changes)


def _eligible(**over: Any) -> dict[str, Any]:
    hooks = [{"name": "arch", "kind": "architecture", "optional": False},
             {"name": "props", "kind": "property_test", "optional": False},
             {"name": "lint", "kind": "static_check", "optional": False},
             {"name": "visual", "kind": "visual_diff", "optional": True}]
    return {
        "enabled": True, "rigor": "standard", "changed_files": ["validators.py", "formal_verification.py"],
        "pure_core_globs": ["validators.py", "vocabulary.py", "formal_verification.py"], "required_hooks": hooks,
        "hook_results": [{"name": n, "ok": True} for n in ("arch", "props", "lint")],
        "mechanical_checks_result": {**dict.fromkeys(fv.MECHANICAL_CHECKS_FLAGS, True), "detail": "7 hooks"},
        "holdout_scenarios": [], "has_ui": False,
        "formal_specs_in_sync": True, **over,
    }


def _ok_results(*names: str) -> list[dict[str, Any]]:
    return [{"name": n, "ok": True} for n in names]


_ARCH = {"name": "arch", "kind": "architecture", "optional": False}
_PROPS = {"name": "props", "kind": "property_test", "optional": False}
# Each entry reproduces a fast-path bypass: (a) conflicting, (b) missing name, (c) duplicate, (d) malformed.
_BAD_HOOK_EVIDENCE: dict[str, dict[str, Any]] = {
    "conflicting results": {"hook_results": [*_ok_results("arch", "props", "lint"), {"name": "lint", "ok": False}]},
    "failing unlisted result": {"hook_results": [*_ok_results("arch", "props", "lint"),
                                                 {"name": "extra", "ok": False}]},
    "result name missing": {"hook_results": [*_ok_results("arch", "props", "lint"), {"ok": True}]},
    "result name None": {"hook_results": [*_ok_results("arch", "props", "lint"), {"name": None, "ok": True}]},
    "result name empty": {"hook_results": [*_ok_results("arch", "props", "lint"), {"name": " ", "ok": True}]},
    "result name padded": {"hook_results": [*_ok_results("arch", "props"), {"name": "lint ", "ok": True}]},
    "hook name missing": {"required_hooks": [_ARCH, _PROPS, {"kind": "static_check"}]},
    "hook name None": {"required_hooks": [_ARCH, _PROPS, {"name": None, "kind": "static_check"}]},
    "hook name empty": {"required_hooks": [_ARCH, _PROPS, {"name": "", "kind": "static_check"}]},
    "duplicate results": {"hook_results": [*_ok_results("arch", "props", "lint"), {"name": "arch", "ok": True}]},
    "duplicate hooks": {"required_hooks": [_ARCH, _PROPS, {"name": "arch", "kind": "static_check"}]},
    "non-mapping hook": {"required_hooks": [_ARCH, _PROPS, "lint"]},
    "bad kind": {"required_hooks": [_ARCH, _PROPS, {"name": "lint", "kind": "lint"}]},
    "missing kind": {"required_hooks": [_ARCH, _PROPS, {"name": "lint"}]},
    "int optional": {"required_hooks": [_ARCH, _PROPS, {"name": "lint", "kind": "static_check", "optional": 1}]},
    "None optional": {"required_hooks": [_ARCH, _PROPS, {"name": "lint", "kind": "static_check",
                                                         "optional": None}]},
    "str optional": {"required_hooks": [_ARCH, _PROPS, {"name": "lint", "kind": "static_check",
                                                        "optional": "true"}]},
    "non-mapping result": {"hook_results": [*_ok_results("arch", "props", "lint"), "lint"]},
    "missing ok": {"hook_results": [*_ok_results("arch", "props", "lint"), {"name": "other"}]},
    "None ok": {"hook_results": [*_ok_results("arch", "props"), {"name": "lint", "ok": None}]},
    "hooks not a list": {"required_hooks": {"arch": _ARCH}},
    "results not a list": {"hook_results": None},
}


class TestEarnedFastPath(unittest.TestCase):
    def test_covered_pure_core_change_earns_the_fast_path(self):
        res = fv.evaluate_verification_fast_path(**_eligible())
        self.assertEqual((res["diff_mode"], res["mechanical_checks_required"], res["exploratory_checks_required"]),
                         ("fast_path", True, False))
        self.assertEqual((res["diff_escalation_reasons"], res["blackbox_escalation_reasons"]), ([], []))
        self.assertEqual(res["covered_pure_core_files"], ["validators.py", "formal_verification.py"])
        self.assertEqual((res["uncovered_files"], res["high_risk_files"]), ([], []))
        self.assertEqual(res["active_rungs"], ["architecture", "property_test", "static_check"])
        self.assertTrue(res["fast_path_enabled"])
        self.assertIn(res["diff_mode"], fv.VERIFICATION_MODES)

    def test_every_diff_escalation_forces_full_diff_and_exploratory_checks(self):
        triggers = {
            "disabled": {"enabled": False},
            "truthy enabled": {"enabled": 1},
            "high rigor": {"rigor": "high"},
            "unknown rigor": {"rigor": "fast"},
            "ui": {"has_ui": True},
            "ui unknown": {"has_ui": None},
            "stale formal": {"formal_specs_in_sync": False},
            "unchecked formal": {"formal_specs_in_sync": None},
            "no files": {"changed_files": []},
            "files not a list": {"changed_files": "validators.py"},
            "non-canonical file": {"changed_files": ["./validators.py"]},
            "absolute file": {"changed_files": ["/validators.py"]},
            "traversal": {"changed_files": ["a/../validators.py"]},
            "uncovered": {"changed_files": ["validators.py", "harness.py"]},
            "no globs": {"pure_core_globs": []},
            "harness file": {"changed_files": [".factonio/harness.json"],
                             "pure_core_globs": [".factonio/**"]},
            "workflow": {"changed_files": [".github/workflows/ci.yml"], "pure_core_globs": ["**"]},
            "deps": {"changed_files": ["pyproject.toml"], "pure_core_globs": ["*.toml"]},
            "schema": {"changed_files": ["db/user_schema.py"], "pure_core_globs": ["db/**"]},
            "auth": {"changed_files": ["core/auth.py"], "pure_core_globs": ["core/**"]},
            "api": {"changed_files": ["commands.py"], "pure_core_globs": ["*.py"]},
            "ui file": {"changed_files": ["pkg/view.tsx"], "pure_core_globs": ["pkg/**"]},
            "required hook failed": {"hook_results": [{"name": "arch", "ok": True}, {"name": "props", "ok": True},
                                                      {"name": "lint", "ok": False}]},
            "required hook missing": {"hook_results": [{"name": "arch", "ok": True}, {"name": "props", "ok": True}]},
            "no architecture": {"required_hooks": [{"name": "props", "kind": "property_test"}],
                                "hook_results": [{"name": "props", "ok": True}]},
            "no property rung": {"required_hooks": [{"name": "arch", "kind": "architecture"}],
                                 "hook_results": [{"name": "arch", "ok": True}]},
            "optional rung only": {"required_hooks": [{"name": "arch", "kind": "architecture"},
                                                      {"name": "props", "kind": "property_test", "optional": True}]},
            "truthy ok": {"hook_results": [{"name": n, "ok": 1} for n in ("arch", "props", "lint")]},
            "layer a missing": {"mechanical_checks_result": None},
            "layer a not run": {"mechanical_checks_result": {"ran": False, "ok": True}},
            "layer a failed": {"mechanical_checks_result": {"ran": True, "ok": False}},
            "layer a sub-flag": {"mechanical_checks_result": {"ran": True, "ok": True, "hooks_ok": False}},
            "legacy layer a sub-flag": {"mechanical_checks_result": {"ran": True, "ok": True, "repo_clean": False}},
        }
        for label, over in triggers.items():
            res = fv.evaluate_verification_fast_path(**_eligible(**over))
            self.assertEqual(res["diff_mode"], "full", label)
            self.assertTrue(res["diff_escalation_reasons"], label)
            self.assertTrue(res["mechanical_checks_required"], label)
            self.assertTrue(res["exploratory_checks_required"], label)

    def test_blackbox_escalation_requires_exploratory_checks_but_keeps_the_diff_fast_path(self):
        for scenarios in (None, [{"executable": False}], [{"executable": True}], [{"executable": True}, {}],
                          [{"executable": "yes"}], "x"):
            res = fv.evaluate_verification_fast_path(**_eligible(holdout_scenarios=scenarios))
            self.assertEqual(res["diff_mode"], "fast_path", scenarios)
            self.assertTrue(res["exploratory_checks_required"], scenarios)
            self.assertTrue(res["blackbox_escalation_reasons"], scenarios)
        self.assertFalse(fv.evaluate_verification_fast_path(**_eligible(holdout_scenarios=[]))[
            "exploratory_checks_required"])

    def test_malformed_duplicate_or_conflicting_hook_evidence_escalates(self):
        for label, over in _BAD_HOOK_EVIDENCE.items():
            res = fv.evaluate_verification_fast_path(**_eligible(**over))
            self.assertEqual(res["diff_mode"], "full", label)
            self.assertIs(res["exploratory_checks_required"], True, label)
            self.assertTrue(res["diff_escalation_reasons"], label)
            self.assertEqual(res["active_rungs"], [], label)
        res = fv.evaluate_verification_fast_path(**_eligible(**_BAD_HOOK_EVIDENCE["conflicting results"]))
        self.assertIn("1 hook result(s) failed: lint", res["diff_escalation_reasons"])
        self.assertIn("duplicate hook result name(s): lint", res["diff_escalation_reasons"])

    def test_malformed_holdout_scenario_or_mechanical_checks_escalates(self):
        for scenarios in ([["executable"]], [None], [{}, "scenario-02"]):
            res = fv.evaluate_verification_fast_path(**_eligible(holdout_scenarios=scenarios))
            self.assertEqual(res["blackbox_escalation_reasons"], ["malformed holdout scenario entry"], scenarios)
            self.assertIs(res["exploratory_checks_required"], True, scenarios)
        for scenarios in ([{"executable": 1}], [{"executable": None}], [{}]):
            res = fv.evaluate_verification_fast_path(**_eligible(holdout_scenarios=scenarios))
            self.assertEqual(res["blackbox_escalation_reasons"], ["1 holdout scenario(s) require Exploratory Checks"], scenarios)
            self.assertIs(res["exploratory_checks_required"], True, scenarios)
        for mechanical_checks in ({"ran": 1, "ok": True}, {"ran": True, "ok": "yes"}, {"ran": True, "ok": True, "x": None},
                        [("ran", True)]):
            res = fv.evaluate_verification_fast_path(**_eligible(mechanical_checks_result=mechanical_checks))
            self.assertEqual((res["diff_mode"], res["exploratory_checks_required"]), ("full", True), mechanical_checks)

    def test_defaults_run_full_verification(self):
        res = fv.evaluate_verification_fast_path()
        self.assertEqual((res["diff_mode"], res["mechanical_checks_required"], res["exploratory_checks_required"],
                          res["fast_path_enabled"]), ("full", True, True, False))

    def test_high_risk_categories_and_glob_semantics(self):
        expect = {
            ".factonio/harness.json": ["harness"], ".github/workflows/ci.yml": ["dependencies_workflows"],
            "web/package.json": ["dependencies_workflows"], "requirements-dev.txt": ["dependencies_workflows"],
            "Dockerfile.ci": ["dependencies_workflows"], "db/migrations/0001.sql": ["db_schema"],
            "store_kanban.py": ["db_schema"], "trail/store.py": ["db_schema"], "src/factonio/trail/store.py": ["db_schema"],
            "eval_skills.py": ["auth_security"],
            "lib/jwt_utils.py": ["auth_security"], "commands.py": ["public_api"], "svc/api/items.py": ["public_api"],
            "dashboard/plugin_api.py": ["public_api"], "desktop/plugin.js": ["ui_visual"],
            "docs/images/a.png": ["ui_visual"], "validators.py": [], "formal_verification.py": [],
            "verification.py": [], "trail/render.py": [],
        }
        for path, cats in expect.items():
            self.assertEqual(fv.high_risk_categories(path), cats, path)
        backend = {
            "desktop/src-tauri/src/supervisor/tests/notify_wake.rs": [], "src-tauri/src/main.rs": [],
            "a/b/src-tauri/build.ts": [], "src-tauri/index.html": [], "desktop/backend.rs": [],
            "desktop/sub/foo.rs": [], "desktop/sub/main.go": [], "desktop/helper.py": [],
            "desktop/native/foo.c": [], "desktop/native/foo.cc": [], "desktop/native/foo.cpp": [],
            "desktop/native/foo.h": [], "desktop/native/foo.hpp": [],
            "desktop/src-tauri/Cargo.toml": ["dependencies_workflows"],
            "desktop/src-tauri/src/auth.rs": ["auth_security"], "desktop/auth_bridge.go": ["auth_security"],
        }
        visual = ["desktop/plugin.js", "src/desktop/index.tsx", "src/desktop/pure/cards.ts", "src/desktop/tool.py",
                  "desktop/src/main.ts", "desktop/index.html", "desktop/sub/style.css", "foo.tsx", "bar.jsx",
                  "a.css", "b.scss", "c.html", "d.svg", "e.vue", "f.svelte", "img.png", "docs/images/shot.png",
                  "web/main.rs.html", "tauri-src/x.tsx"]
        for path, cats in backend.items():
            self.assertEqual(fv.high_risk_categories(path), cats, path)
        for path in visual:
            self.assertEqual(fv.high_risk_categories(path), ["ui_visual"], path)
        jvm = ["pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
               "gradle.lockfile", "app/build.gradle.kts", "core/pom.xml", "app/gradle.lockfile",
               "gradle/libs.versions.toml", "gradle/wrapper/gradle-wrapper.properties"]
        for path in jvm:
            self.assertEqual(fv.high_risk_categories(path), ["dependencies_workflows"], path)
            res = fv.evaluate_verification_fast_path(**_eligible(changed_files=[path], pure_core_globs=["**"]))
            self.assertEqual((res["diff_mode"], res["high_risk_files"]), ("full", [{"file": path, "categories": ["dependencies_workflows"]}]), path)
        for path in ("src/main/kotlin/Build.kt", "docs/gradle.md"):
            self.assertEqual(fv.high_risk_categories(path), [], path)
        api_tests = ["ktlint-rule-engine-core/src/test/kotlin/com/pinterest/ktlint/rule/engine/api/ASTNodeExtensionTest.kt",
                     "app/src/androidTest/java/x/api/FooTest.kt", "app/src/jvmTest/kotlin/api/A.kt",
                     "app/src/it/java/api/AIT.java", "web/src/api/__tests__/a.ts", "pkg/api/handler_test.go",
                     "api/test_routes.py", "web/api/client.test.ts"]
        for path in api_tests:
            self.assertEqual(fv.high_risk_categories(path), [], path)
        res = fv.evaluate_verification_fast_path(**_eligible(changed_files=api_tests, pure_core_globs=["**"]))
        self.assertEqual(res["high_risk_files"], [])
        api_prod = ["svc/api/items.py", "src/main/kotlin/com/x/api/Api.kt", "pkg/api/handler.go", "commands.py",
                    "src/factonio/entrypoints/agent_tools.py", "dashboard/plugin_api.py", "app/cli.py",
                    "docs/api/spec/openapi.yaml", "app/api/openapi.spec.yaml", "src/testing/api/x.py", "contest/api/x.py"]
        for path in api_prod:
            self.assertEqual(fv.high_risk_categories(path), ["public_api"], path)
        self.assertEqual(fv.high_risk_categories("src/desktop/api/host.ts"), ["public_api", "ui_visual"])
        self.assertEqual(fv.high_risk_categories("tests/test_auth.py"), ["auth_security"])
        self.assertEqual(fv.high_risk_categories("app/src/test/kotlin/db/schema_test.kt"), ["db_schema"])
        self.assertEqual(fv.high_risk_categories("app/src/test/kotlin/api/auth_test.kt"), ["auth_security"])
        self.assertTrue(fv.glob_match("a/b/c.py", "**/*.py"))
        self.assertTrue(fv.glob_match("c.py", "**/*.py"))
        self.assertFalse(fv.glob_match("a/c.py", "*.py"))
        self.assertTrue(fv.glob_match("a/c.py", "*.py", basename_fallback=True))
        self.assertFalse(fv.glob_match("tests/validators.py", "validators.py"))
        self.assertTrue(fv.glob_match("pkg/x.py", "pkg/**"))
        self.assertFalse(fv.glob_match("pkgx/x.py", "pkg/**"))


@unittest.skipUnless(HAS_NPX, "npx (Node 22) is required to run Quint")
class TestFormalTraceCheckTool(unittest.TestCase):
    def test_model_and_real_traces_pass_in_a_cold_checkout_without_writing_it(self):
        cold = _start_quint_jobs()["cold"]
        if isinstance(cold, unittest.SkipTest):
            raise cold
        clone, status, before = cold["clone"], cold["status"], cold["tree"]
        self.assertEqual([p for p in before if p.endswith(".pyc") or "__pycache__" in p], [])
        self.assertEqual(cold["status_before"], "")
        code, res, leftovers = _quint("panel_cold")
        self.assertEqual(code, 0, res)
        self.assertEqual((res["ok"], res["backend"], res["module"]), (True, "typescript", "panel_consensus"))
        self.assertEqual(res["formal_backend"], "quint")
        self.assertEqual((res["model_check"]["ran"], res["model_check"]["ok"], res["model_check"]["invariants"]),
                         (True, True, ["safety_inv"]))
        tv = res["trace_validation"]
        self.assertEqual((tv["ran"], tv["ok"], tv["trace_count"], tv["record_count"]), (True, True, 5, 19))
        self.assertEqual([s["name"] for s in res["steps"]], ["parse", "typecheck", "run", "test"])
        self.assertEqual(subprocess.run(status, cwd=clone, capture_output=True, text=True, check=True).stdout, "")
        self.assertEqual(_tree(clone) - before, set())
        self.assertEqual(list(clone.rglob("*.pyc")) + list(clone.rglob("__pycache__")), [])
        self.assertEqual(leftovers, [], "the factonio-quint-* temp dir is removed")

    def test_negative_controls_exit_one(self):
        code, res, leftovers = _quint("panel_broken")
        self.assertEqual(code, 1, res)
        self.assertEqual((res["model_check"]["ok"], res["model_check"]["exit_code"]), (False, 1))
        self.assertTrue(any("Invariant violated" in e for e in res["errors"]), res["errors"])
        self.assertEqual(leftovers, [])
        code, res, leftovers = _quint("panel_invalid")
        self.assertEqual(code, 1, res)
        self.assertFalse(res["model_check"]["ran"])
        self.assertEqual((res["trace_validation"]["ok"], res["trace_validation"]["exit_code"]), (False, 1))
        self.assertEqual(leftovers, [])
        out_of_order = _start_quint_jobs()["root"] / "inputs" / "bad.jsonl"
        code, res, leftovers = _quint("panel_out_of_order")
        self.assertEqual(code, 1, res)
        self.assertTrue(any("out of order" in e for e in res["errors"]), res["errors"])
        self.assertEqual(res["trace_validation"]["trace_path"], str(out_of_order))
        self.assertEqual(leftovers, [])

    def test_emitted_trace_file_replays_and_matches_the_real_code(self):
        (code, res, _), replay, out = _quint("panel_emit_replay")
        self.assertEqual((code, res["trace_count"], res["record_count"]), (0, 5, 19), res)
        self.assertEqual(Path(out).read_text(encoding="utf-8"), tool.emit_panel_traces())
        code, res, _ = replay
        self.assertEqual(code, 0, res)
        self.assertEqual(res["trace_validation"]["trace_path"], out)


class TestFormalTraceCheckUsage(unittest.TestCase):
    def test_usage_and_unrunnable_errors_exit_two(self):
        env = {"FACTONIO_FORMAL_TRACE_JSONL": "", "FACTONIO_FORMAL_TRACE_CONFIG": ""}
        for argv in ((), ("--config", "missing.json"), ("--config", PANEL_CONFIG_REL, "--skip-model-check"),
                     ("--config", PANEL_CONFIG_REL, "--trace", "x.jsonl", "--self-trace-panel"),
                     ("--config", PANEL_CONFIG_REL, "--module", "bad-module"),
                     ("--config", PANEL_CONFIG_REL, "--spec", "../escape.qnt"),
                     ("--config", PANEL_CONFIG_REL, "--spec", ".factonio/formal/missing.qnt"),
                     ("--config", PANEL_CONFIG_REL, "--max-steps", "0"), ("--config", str(PLUGIN_ROOT / PANEL_CONFIG_REL)),
                     ("--config", f"../{PANEL_CONFIG_REL}"),
                     ("--config", PANEL_CONFIG_REL, "--skip-model-check", "--trace", "/etc/hostname"),
                     ("--config", PANEL_CONFIG_REL, "--skip-model-check", "--trace", "../x.jsonl")):
            code, res = _run_tool(*argv, env=env)
            self.assertEqual(code, 2, (argv, res))
        with tempfile.TemporaryDirectory() as empty:
            code, res = _run_tool("--config", PANEL_CONFIG_REL, env={**env, "PATH": empty})
        self.assertEqual(code, 2, res)
        self.assertEqual(res["steps"][0]["exit_code"], 127)

    def test_a_non_executable_npx_keeps_the_legacy_exit_126_receipt(self):
        with tempfile.TemporaryDirectory(prefix="factonio-npx-denied-") as tmp:
            root, bindir = Path(tmp), Path(tmp) / "bin"
            bindir.mkdir()
            (bindir / "npx").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (bindir / "npx").chmod(0o644)
            env = {**CLEAN_ENV, "FACTONIO_FORMAL_TRACE_CONFIG": "", "PATH": str(bindir)}
            code, res, leftovers = _tool_proc(root, "--config", PANEL_CONFIG_REL, env=env, cwd=_formal_fixture(root))
        self.assertEqual(code, 2, res)
        self.assertEqual([(s["name"], s["exit_code"], s["ok"]) for s in res["steps"]], [("parse", 126, False)])
        self.assertEqual(len(res["errors"]), 1, res)
        self.assertTrue(res["errors"][0].startswith("quint parse failed (exit 126): "), res["errors"])
        self.assertIn("Permission denied", res["errors"][0])
        self.assertEqual((res["model_check"]["ran"], res["trace_validation"]["ran"]), (False, False))
        self.assertEqual(leftovers, [])

    def test_a_nul_byte_in_a_spec_source_is_a_clean_usage_error(self):
        with tempfile.TemporaryDirectory(prefix="factonio-formal-nul-") as tmp:
            shutil.copytree(FORMAL, Path(tmp) / ".factonio" / "formal")
            (Path(tmp) / ".factonio" / "formal" / "nul.qnt").write_text("module nul {\0}\n", encoding="utf-8")
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                with mock.patch.object(tool._load("adapters.formal.quint"), "run_process_captured") as run, \
                        contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    code = tool.main(["--config", PANEL_CONFIG_REL, "--json"])
            finally:
                os.chdir(cwd)
        run.assert_not_called()
        self.assertEqual((code, err.getvalue()), (2, ""))
        res = json.loads(out.getvalue())
        self.assertEqual(res["ok"], False)
        self.assertEqual(res["errors"], ["formal sources must be a mapping of valid names to NUL-free strings"])

    def test_bad_trace_files_fail_after_the_syntax_steps_and_an_unrunnable_quint_wins(self):
        ok = {"exit_code": 0, "timed_out": False, "stdout": "", "stderr": ""}
        with tempfile.TemporaryDirectory(prefix="factonio-bad-trace-") as tmp:
            bad, missing = Path(tmp) / "bad.jsonl", Path(tmp) / "missing.jsonl"
            bad.write_text("{not json\n", encoding="utf-8")
            for trace in (bad, missing):
                env = {"FACTONIO_FORMAL_TRACE_JSONL": str(trace), "FACTONIO_FORMAL_TRACE_CONFIG": ""}
                with mock.patch.object(tool._load("adapters.formal.quint"), "run_process_captured",
                                       return_value=ok) as run:
                    code, res = _run_tool("--config", PANEL_CONFIG_REL, "--skip-model-check", env=env)
                self.assertEqual(code, 1, res)
                self.assertEqual([(s["name"], s["ok"]) for s in res["steps"]], [("parse", True), ("typecheck", True)])
                self.assertEqual([c.args[0][3] for c in run.call_args_list], ["parse", "typecheck"])
                self.assertEqual(len(res["errors"]), 1, res)
                self.assertTrue(res["errors"][0].startswith(f"invalid trace {trace}: "), res["errors"])
                tv = res["trace_validation"]
                self.assertEqual((tv["ran"], tv["ok"], tv["exit_code"], tv["trace_path"]), (True, False, None, str(trace)))
                with tempfile.TemporaryDirectory() as empty:
                    code, res = _run_tool("--config", PANEL_CONFIG_REL, env={**env, "PATH": empty})
                self.assertEqual(code, 2, res)
                self.assertEqual([(s["name"], s["exit_code"], s["ok"]) for s in res["steps"]], [("parse", 127, False)])
                self.assertEqual((res["trace_validation"]["ran"], res["model_check"]["ran"]), (False, False))
                self.assertTrue(res["errors"][0].startswith("quint parse failed (exit 127)"), res["errors"])

    def test_trace_check_reads_only_regular_traces_in_process(self):
        tool._load("adapters").register_builtin_adapters()
        config = tool._load("foundation.registries").validate_formal_config(_panel_config())
        args = tool.build_parser().parse_args(["--skip-model-check"])
        with tempfile.TemporaryDirectory(prefix="factonio-trace-check-") as tmp:
            root = Path(tmp)
            shutil.copytree(FORMAL, root / ".factonio" / "formal")
            (root / "t.jsonl").write_text(tool.emit_panel_traces(), encoding="utf-8")
            (root / "bad.jsonl").write_text(_jsonl(_rec(1), _rec(3)), encoding="utf-8")
            (root / "link.jsonl").symlink_to(root / "t.jsonl")
            outside = root / "outside.jsonl"
            outside.write_text(tool.emit_panel_traces(), encoding="utf-8")
            cwd = os.getcwd()
            ok = {"exit_code": 0, "timed_out": False, "stdout": "", "stderr": ""}
            try:
                os.chdir(root)
                with mock.patch.object(tool._load("adapters.formal.quint"), "run_process_captured", return_value=ok) as run:
                    results = {path: tool._verify(config, args, path)[0]["trace_validation"]["ok"]
                               for path in ("t.jsonl", "link.jsonl", "missing.jsonl", "bad.jsonl", str(outside))}
                    with self.assertRaises(tool.UsageError):
                        tool._verify(config, args, "../t.jsonl")
            finally:
                os.chdir(cwd)
            self.assertEqual(results, {"t.jsonl": True, "link.jsonl": False, "missing.jsonl": False,
                                       "bad.jsonl": False, str(outside): True})
            # Legacy order: parse/typecheck always run first; only readable valid traces reach `test`.
            self.assertEqual([c.args[0][3] for c in run.call_args_list],
                             ["parse", "typecheck", "test"] + ["parse", "typecheck"] * 3 + ["parse", "typecheck", "test"])
            outside.unlink()
            outside.symlink_to(root / "t.jsonl")
            with self.assertRaises(OSError):
                tool._trace_text(str(outside))

    def test_the_config_backend_dispatches_through_the_registry(self):
        quint = {"exit_code": 0, "timed_out": False, "stdout": "", "stderr": ""}
        with tempfile.TemporaryDirectory(prefix="factonio-formal-backend-") as tmp:
            formal = Path(tmp) / ".factonio" / "formal"
            shutil.copytree(FORMAL, formal)
            for name, backend in (("explicit.json", "quint"), ("unknown.json", "apalache"), ("blank.json", "")):
                (formal / name).write_text(json.dumps({**_panel_config(), "backend": backend}), encoding="utf-8")
            receipts, cwd = {}, os.getcwd()
            try:
                os.chdir(tmp)
                with mock.patch.object(tool._load("adapters.formal.quint"), "run_process_captured", return_value=quint) as run:
                    for name in ("panel_consensus_trace.json", "explicit.json", "unknown.json", "blank.json"):
                        with contextlib.redirect_stdout(io.StringIO()) as out:
                            code = tool.main(["--config", f".factonio/formal/{name}", "--self-trace-panel", "--json"])
                        receipts[name] = (code, json.loads(out.getvalue()))
            finally:
                os.chdir(cwd)
        implicit, explicit = receipts["panel_consensus_trace.json"], receipts["explicit.json"]
        self.assertEqual(implicit, explicit)
        self.assertEqual((implicit[0], implicit[1]["formal_backend"], implicit[1]["backend"]), (0, "quint", "typescript"))
        self.assertEqual(run.call_count, 8)
        for name in ("unknown.json", "blank.json"):
            code, res = receipts[name]
            self.assertEqual(code, 2, res)
            self.assertIn("backend must be one of quint", res["errors"][0])

    def test_symlinked_config_spec_or_sibling_qnt_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="factonio-formal-link-") as tmp:
            outside = Path(tmp) / "outside"
            shutil.copytree(FORMAL, outside)
            for name, link in (("evil.qnt", "outside/panel_consensus.qnt"),
                               ("panel_consensus_trace.json", "outside/panel_consensus_trace.json")):
                repo = Path(tmp) / name.replace(".", "-")
                shutil.copytree(FORMAL, repo / ".factonio" / "formal")
                (repo / ".factonio" / "formal" / name).unlink(missing_ok=True)
                (repo / ".factonio" / "formal" / name).symlink_to(Path(tmp) / link)
                cwd = os.getcwd()
                try:
                    os.chdir(repo)
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        code = tool.main(["--config", PANEL_CONFIG_REL, "--json"])
                finally:
                    os.chdir(cwd)
                self.assertEqual(code, 2, out.getvalue())
                self.assertIn("symlink", out.getvalue())

    def test_emitted_states_are_real_aggregate_panel_verdicts_results(self):
        from factonio.verification.panel import aggregate_panel_verdicts

        records = [json.loads(line) for line in tool.emit_panel_traces().splitlines()]
        self.assertEqual(records[0]["state"]["consensus"], aggregate_panel_verdicts([])["consensus"])
        final = {r["trace_id"]: r["state"] for r in records}
        self.assertEqual({k: (v["consensus"], v["merge_allowed"]) for k, v in final.items()}, {
            "two_vendor_pass": ("pass", True),
            "single_vendor_degenerate": ("inconclusive", False),
            "reject_dominates_disagreement": ("reject", False),
            "inconclusive_blocks_merge": ("inconclusive", False),
            "incomplete_pass_stays_pending": ("pass", True),
        })
        pending = [r for r in records if r["trace_id"] == "incomplete_pass_stays_pending"]
        self.assertEqual(pending[2]["state"]["consensus"], "pending")
        self.assertTrue(final["reject_dominates_disagreement"]["has_disagreement"])
        lanes = [{"phase": "verify-diff", "task_id": "t_lane1", "vendor": "openai", "status": "done", "verdict": "pass"},
                 {"phase": "verify-diff", "task_id": "t_lane2", "vendor": "anthropic", "status": "done",
                  "verdict": "pass"}]
        self.assertEqual(final["two_vendor_pass"], tool._panel_state(aggregate_panel_verdicts(lanes)))


TRACE_CFG = ".factonio/formal/m_trace.json"


class TestTraceConfigHookMetadata(unittest.TestCase):
    def test_trace_config_validation_is_fail_closed(self):
        from factonio.harness import FORMAL_SPEC_OPTIONAL_META_KEYS, validate_hooks

        self.assertEqual(FORMAL_SPEC_OPTIONAL_META_KEYS, ("trace_config",))
        hook = validate_hooks([_formal("m", ["api/**"], "ab" * 20, trace_config=TRACE_CFG)])[0]
        self.assertEqual(hook["trace_config"], TRACE_CFG)
        self.assertNotIn("trace_config", validate_hooks([_formal("m", ["api/**"], "ab" * 20)])[0])
        for bad in (None, "", "/abs.json", "a/", "./a.json", "a//b.json", "a/../b.json", "a*.json", "a\\b.json",
                    " a.json", "a\nb.json", "a`b.json", 5, ["a.json"]):
            with self.assertRaises(ValueError, msg=bad):
                validate_hooks([_formal("m", ["api/**"], "ab" * 20, trace_config=bad)])
        for kind in ("static_check", "architecture", "code_health", "property_test", "mutation", "visual_diff",
                     "custom"):
            with self.assertRaisesRegex(ValueError, "only allowed on `formal_spec` hooks", msg=kind):
                validate_hooks([{"name": "x", "kind": kind, "command": "true", "trace_config": TRACE_CFG}])

    def test_verify_md_round_trip_and_hook_env(self):
        from factonio.harness import bootstrap_verify_harness, discover_harness, run_harness_hooks

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            sha = _git(repo, "rev-parse", "HEAD")
            hook = {**_formal("m", ["api/**"], sha, trace_config=TRACE_CFG),
                    "command": 'printf "%s|%s" "$FACTONIO_FORMAL_TRACE_CONFIG" "${FACTONIO_CHANGED_ONLY:-unset}"'}
            bootstrap_verify_harness(str(repo), hooks=[hook])
            md = (repo / ".factonio" / "verify.md").read_text(encoding="utf-8")
            self.assertIn(f"trace_config: `{TRACE_CFG}`", md)
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(json.dumps({k: v for k, v in manifest.items() if k != "hooks"}), encoding="utf-8")
            md_hook = discover_harness(repo)["hooks"][0]
            self.assertEqual(md_hook["trace_config"], TRACE_CFG)
            approve_test_repo(repo)
            res = run_harness_hooks(repo, hooks=[hook])
            self.assertEqual(res["results"][0]["stdout"], f"{TRACE_CFG}|unset")

    def test_changing_or_removing_a_committed_trace_config_is_gate_loosening(self):
        from factonio.harness import bootstrap_verify_harness, detect_harness_gate_loosening

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            sha = _git(repo, "rev-parse", "HEAD")
            committed_hook = _formal("m", ["api/**"], sha, trace_config=TRACE_CFG)
            bootstrap_verify_harness(str(repo), hooks=[committed_hook])
            _commit_all(repo, "harness")
            path = repo / ".factonio" / "harness.json"
            committed = json.loads(path.read_text(encoding="utf-8"))

            def live(hook: dict[str, Any]) -> dict[str, Any]:
                path.write_text(json.dumps({**committed, "hooks": [hook]}), encoding="utf-8")
                return detect_harness_gate_loosening(repo)

            self.assertEqual(live(committed_hook)["loosened_formal_hooks"], [])
            self.assertEqual(live({**committed_hook, "covers": ["api/**", "svc/**"]})["loosened_formal_hooks"], [])
            for hook, why in (
                ({**committed_hook, "trace_config": "other.json"}, "changes its committed `trace_config`"),
                ({k: v for k, v in committed_hook.items() if k != "trace_config"}, "removes its committed `trace_config`"),
                ({**committed_hook, "covers": ["svc/**"]}, "drops covers glob(s) `api/**`"),
                ({**committed_hook, "kind": "custom"}, "changes its kind from `formal_spec` to 'custom'"),
            ):
                res = live(hook)
                self.assertEqual(res["loosened_formal_hooks"], ["m"], hook)
                self.assertTrue(any(why in f for f in res["findings"]), (why, res["findings"]))


def _formal_repo(home: Path) -> Path:
    repo = _make_repo(home)
    for name in ("panel_consensus.qnt", "panel_consensus_trace.json", "panel_consensus_invalid_trace.jsonl"):
        _write(repo, f".factonio/formal/{name}", (FORMAL / name).read_text(encoding="utf-8"))
    _write(repo, "traces/real.jsonl", tool.emit_panel_traces())
    _commit_all(repo, "formal model")
    return repo


def _moduleless_backend(ports: types.ModuleType) -> Any:
    """A registered `FormalBackend` whose config is only ``{"spec_path": "<x>.fk"}`` (no Quint ``module``)."""

    class Moduleless:
        id, engine, spec_suffix = "moduleless", "fake-engine", ".fk"

        def validate_config(self, raw: Any) -> Any:
            return ports.FormalBackendConfig(self.id, {"spec_path": raw["spec_path"]})

        def verify(self, request: Any) -> Any:
            step = ports.FormalStep("check", 0, True, False, False, "", "")
            return ports.FormalVerifyResult(True, self.id, self.engine, (step,), None, True, 1, 1, (), False)

    return Moduleless()


class TestVerifyFormalTrace(unittest.TestCase):
    def test_a_registered_backend_without_a_module_option_runs_on_every_surface(self):
        from factonio.foundation import ports, registries
        from factonio.harness import verify_formal_trace

        config = {"backend": "moduleless", "spec_path": ".factonio/formal/m.fk"}
        with isolated_hermes_home(stores=True) as home:
            repo = _formal_repo(home)
            _write(repo, ".factonio/formal/m.fk", "ok\n")
            _write(repo, ".factonio/formal/moduleless.json", json.dumps(config))
            with mock.patch.dict(registries.FORMAL_BACKEND_REGISTRY._items, moduleless=_moduleless_backend(ports)):
                res = verify_formal_trace(str(repo), config_path=".factonio/formal/moduleless.json",
                                          trace_path="traces/real.jsonl")
        self.assertEqual((res["ok"], res["module"], res["formal_backend"], res["backend"], res["errors"]),
                         (True, None, "moduleless", "fake-engine", []), res)
        tool._load("adapters").register_builtin_adapters()
        cli_registry = tool._load("foundation.registries").FORMAL_BACKEND_REGISTRY
        with tempfile.TemporaryDirectory(prefix="factonio-moduleless-") as tmp:
            formal = Path(tmp) / ".factonio" / "formal"
            formal.mkdir(parents=True)
            (formal / "m.fk").write_text("ok\n", encoding="utf-8")
            (formal / "moduleless.json").write_text(json.dumps(config), encoding="utf-8")
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                with mock.patch.dict(cli_registry._items, moduleless=_moduleless_backend(tool._load("foundation.ports"))), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    code = tool.main(["--config", ".factonio/formal/moduleless.json", "--self-trace-panel", "--json"])
            finally:
                os.chdir(cwd)
        receipt = json.loads(out.getvalue())
        self.assertEqual((code, receipt["ok"], receipt["module"], receipt["model_check"]["invariants"],
                          receipt["formal_backend"]), (0, True, None, [], "moduleless"), receipt)

    def test_invalid_inputs_fail_closed_without_running_quint(self):
        from factonio.harness import verify_formal_trace

        with isolated_hermes_home(stores=True) as home:
            repo = _formal_repo(home)
            _write(repo, "traces/bad.jsonl", _jsonl(_rec(1), _rec(1, "add_lane")))
            with mock.patch("factonio.adapters.formal.quint.run_process_captured") as run:
                res = verify_formal_trace(str(repo), config_path=PANEL_CONFIG_REL, trace_path="traces/bad.jsonl")
                missing = verify_formal_trace(str(repo), config_path=PANEL_CONFIG_REL, trace_path="traces/none.jsonl")
                no_spec = verify_formal_trace(str(repo), config_path=PANEL_CONFIG_REL, trace_path="traces/real.jsonl",
                                              spec_path=".factonio/formal/absent.qnt")
            run.assert_not_called()
            self.assertEqual((res["ok"], res["exit_code"], res["trace_count"]), (False, None, 0))
            self.assertTrue(res["errors"][0].startswith("invalid trace:"), res["errors"])
            self.assertFalse(missing["ok"])
            self.assertFalse(no_spec["ok"])
            outside = home / "outside.jsonl"
            outside.write_text(tool.emit_panel_traces(), encoding="utf-8")
            (repo / "traces" / "link.jsonl").symlink_to(outside)
            (repo / ".factonio" / "formal" / "evil.qnt").symlink_to(outside)
            with mock.patch("factonio.adapters.formal.quint.run_process_captured") as run:
                linked = verify_formal_trace(str(repo), config_path=PANEL_CONFIG_REL, trace_path="traces/link.jsonl")
                sibling = verify_formal_trace(str(repo), config_path=PANEL_CONFIG_REL, trace_path="traces/real.jsonl")
            run.assert_not_called()
            for res in (linked, sibling):
                self.assertFalse(res["ok"])
                self.assertIn("symlink", res["errors"][0])
            for trace in (str(repo / "traces/real.jsonl"), "../outside.jsonl", "traces/../traces/real.jsonl"):
                with self.assertRaisesRegex(ValueError, "trace_path", msg=trace):
                    verify_formal_trace(str(repo), config_path=PANEL_CONFIG_REL, trace_path=trace)
            (repo / ".factonio" / "formal" / "evil.qnt").unlink()
            _write(repo, ".factonio/formal/explicit.json", json.dumps({**_panel_config(), "backend": "quint"}))
            _write(repo, ".factonio/formal/unknown.json", json.dumps({**_panel_config(), "backend": "apalache"}))
            replayed = {"exit_code": 0, "timed_out": False, "stdout": "ok", "stderr": ""}
            with mock.patch("factonio.adapters.formal.quint.run_process_captured", return_value=replayed) as run:
                runs = [verify_formal_trace(str(repo), config_path=cfg, trace_path="traces/real.jsonl")
                        for cfg in (PANEL_CONFIG_REL, ".factonio/formal/explicit.json")]
            self.assertEqual(runs[0], runs[1])
            self.assertEqual((runs[0]["ok"], runs[0]["formal_backend"], runs[0]["backend"], runs[0]["record_count"]),
                             (True, "quint", "typescript", 19), runs[0])
            self.assertEqual([c.args[0][3] for c in run.call_args_list], ["test", "test"])
            with self.assertRaisesRegex(ValueError, "backend must be one of quint"):
                verify_formal_trace(str(repo), config_path=".factonio/formal/unknown.json", trace_path="traces/real.jsonl")
            for kwargs in ({"config_path": "/abs.json"}, {"config_path": "missing.json"},
                           {"config_path": PANEL_CONFIG_REL, "spec_path": "../x.qnt"}, {"config_path": PANEL_CONFIG_REL,
                                                                                  "timeout": 0}):
                with self.assertRaises(ValueError, msg=kwargs):
                    verify_formal_trace(str(repo), trace_path="traces/real.jsonl", **kwargs)

    @unittest.skipUnless(HAS_NPX, "npx (Node 22) is required to run Quint")
    def test_real_trace_passes_and_forbidden_trace_fails_on_every_surface(self):
        from factonio.entrypoints.agent_tools import _tool_bootstrap_verify
        from factonio.harness import verify_formal_trace

        with isolated_hermes_home(stores=True) as home:
            repo = _formal_repo(home)
            before = _git(repo, "status", "--porcelain")
            # Runs alone first: it installs Quint into this isolated HOME's npx cache, which later runs then share.
            ok = verify_formal_trace(str(repo), config_path=PANEL_CONFIG_REL, trace_path="traces/real.jsonl")
            self.assertEqual((ok["ok"], ok["exit_code"], ok["trace_count"], ok["record_count"], ok["backend"]),
                             (True, 0, 5, 19, "typescript"), ok)
            self.assertEqual(ok["formal_backend"], "quint")
            jobs = _start_quint_jobs()
            bad_job = jobs["pool"].submit(verify_formal_trace, str(repo), config_path=PANEL_CONFIG_REL,
                                          trace_path=".factonio/formal/panel_consensus_invalid_trace.jsonl")
            tool_job = jobs["pool"].submit(_tool_bootstrap_verify, {
                "action": "verify-trace", "repo": str(repo), "config_path": PANEL_CONFIG_REL,
                "trace_path": "traces/real.jsonl"})
            try:
                run = test_verify_harness.TestSurfaces()._cli()
                code, out, _ = run("harness", "verify-trace", str(repo), "--config", PANEL_CONFIG_REL, "--trace",
                                   "traces/real.jsonl", "--json")
                self.assertEqual((code, json.loads(out)["action"], json.loads(out)["ok"]), (0, "verify-trace", True))
                code, out, _ = run("harness", "verify-trace", str(repo), "--config", PANEL_CONFIG_REL, "--trace",
                                   ".factonio/formal/panel_consensus_invalid_trace.jsonl")
                self.assertEqual(code, 1)
                self.assertIn("FAIL", out)
                code, _, _ = run("harness", "verify-trace", str(repo), "--config", PANEL_CONFIG_REL)
                self.assertNotEqual(code, 0)
                with self.assertRaisesRegex(ValueError, "requires config_path and trace_path"):
                    _tool_bootstrap_verify({"action": "verify-trace", "repo": str(repo)})
            finally:
                futures_wait([bad_job, tool_job])  # never tear the isolated home down under a running replay
            res = tool_job.result()
            self.assertEqual((res["action"], res["ok"]), ("verify-trace", True))
            bad = bad_job.result()
            self.assertEqual((bad["ok"], bad["exit_code"], bad["unrunnable"]), (False, 1, False), bad)
            self.assertIn("QNT508", bad["stdout"] + bad["stderr"])
            self.assertEqual(_git(repo, "status", "--porcelain"), before)


SHA = "ab" * 20


class TestSpawnVerificationFastPath(unittest.TestCase):
    """A caller ``fast_path`` drives the card modes only without a real Mechanical Verification receipt (gate stubbed ``skipped``)."""

    def setUp(self) -> None:
        from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub

        start_legacy_gate_stub()
        self.addCleanup(stop_legacy_gate_stub)

    def _spawn(self, home: Path, *, register: bool = True, pr: int = 5,
               **kwargs: Any) -> tuple[dict[str, Any], Any, Any]:
        from factonio.orchestrator import spawn_verification_pair
        from tests._repo_fixtures import _get_task, _register

        if register:
            _register(home)
        kwargs.setdefault("pr_gate_fn", lambda repo, pr, **kw: {"ok": True, "head_sha": SHA, "base_branch": "main"})
        res = spawn_verification_pair("acme/svc", "t-fast", pr, head_sha=SHA, **kwargs)
        bb_id = res["verify_behavior_task_id"]
        return res, _get_task(res["verify_code_task_id"]), _get_task(bb_id) if bb_id else None

    def test_default_is_byte_identical_full_verification(self):
        with isolated_hermes_home(stores=True) as home:
            res, diff, bb = self._spawn(home)
            self.assertNotIn("verification_mode", res)
            self.assertNotIn("## Verification Mode", diff.body)
            self.assertNotIn("## Behavior Check Execution", bb.body)
            res_none, diff_none, bb_none = self._spawn(home, register=False, fast_path=None)
            self.assertNotIn("verification_mode", res_none)
            self.assertEqual((diff.body, bb.body), (diff_none.body, bb_none.body))

    def test_fast_path_stamps_modes_without_leaking_blackbox_reasons(self):
        with isolated_hermes_home(stores=True) as home:
            evidence = _eligible(holdout_scenarios=[{"executable": False, "name": "secret-scenario"}])
            res, diff, bb = self._spawn(home, fast_path=evidence)
            mode = res["verification_mode"]
            self.assertEqual((mode["diff_mode"], mode["exploratory_checks_required"]), ("fast_path", True))
            self.assertIn("## Verification Mode\n- Diff mode: `fast_path`", diff.body)
            self.assertIn("Gate-Integrity + Intent", diff.body)
            for reason in mode["blackbox_escalation_reasons"]:
                self.assertNotIn(reason, diff.body)
                self.assertIn(reason, bb.body)
            self.assertNotIn("secret-scenario", diff.body + bb.body)
            self.assertNotIn("Exploratory Checks", diff.body)
            self.assertIn("## Behavior Check Execution\n- Mechanical Checks (Repository Harness Drive & deterministic hooks): "
                          "required\n- Exploratory Checks (prose / exploratory scenarios): required", bb.body)

    def test_escalation_and_rigor_override(self):
        with isolated_hermes_home(stores=True) as home:
            res, diff, bb = self._spawn(home, fast_path={**_eligible(), "rigor": "standard",
                                                         "changed_files": ["commands.py"]})
            self.assertEqual(res["verification_mode"]["diff_mode"], "full")
            self.assertIn("- Diff mode: `full` (run the full Code Check)", diff.body)
            self.assertIn("Escalation: 1 high-risk file(s) touched (public_api)", diff.body)
            self.assertIn("Exploratory Checks (prose / exploratory scenarios): required", bb.body)
        with isolated_hermes_home(stores=True) as home:
            # A Mechanical Checks receipt naming holdout earns Exploratory Checks skipped, but never the deterministic single card.
            leaky = {**dict.fromkeys(fv.MECHANICAL_CHECKS_FLAGS, True), "detail": "holdout/s1.md"}
            res, _, bb = self._spawn(home, fast_path=_eligible(mechanical_checks_result=leaky))
            self.assertEqual(res["verification_mode"]["exploratory_checks_required"], False)
            self.assertEqual(res["blackbox_mode"], "full")
            self.assertIn("Exploratory Checks (prose / exploratory scenarios): skipped", bb.body)
        with isolated_hermes_home(stores=True) as home:
            from factonio.orchestrator import spawn_verification_pair
            from tests._repo_fixtures import _register

            _register(home)
            for bad in ({"unknown": 1}, ["enabled"]):
                with self.assertRaises(ValueError):
                    spawn_verification_pair("acme/svc", "t-bad", 5, head_sha=SHA, fast_path=bad)


    def test_earned_fast_path_and_docs_only_rounds_still_spawn_every_specialist(self):
        from tests._repo_fixtures import _register, _set_repo_field, _task_count
        from tests.test_verify_panel import SPECIALISTS

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            _set_repo_field("acme-svc", specialist_reviewers=SPECIALISTS)
            for pr, changed in ((5, ["validators.py"]), (6, ["docs/guide.md"])):
                with self.subTest(changed=changed):
                    evidence = _eligible(changed_files=changed, pure_core_globs=[*changed])
                    res, _, bb = self._spawn(home, register=False, pr=pr, fast_path=evidence)
                    self.assertEqual((res["blackbox_mode"], bb), ("mechanical_only", None))
                    self.assertEqual(res["spawned_cards"], [res["verify_code_task_id"]])
                    self.assertEqual([r["id"] for r in res["specialists"]["reviewers"]], ["black-box", "maint"])
                    self.assertEqual(len(res["specialist_cards"]), 2)
            self.assertEqual(_task_count(), 6)

    def test_malformed_or_conflicting_hook_evidence_never_stamps_the_fast_path(self):
        # One isolated home (a fresh Kanban DB costs ~2s); each case spawns its own PR's cards.
        with isolated_hermes_home(stores=True) as home:
            for pr, (label, over) in enumerate(_BAD_HOOK_EVIDENCE.items(), start=100):
                with self.subTest(label):
                    res, diff, bb = self._spawn(home, register=pr == 100, pr=pr, fast_path=_eligible(**over))
                    mode = res["verification_mode"]
                    self.assertEqual((mode["diff_mode"], mode["exploratory_checks_required"]), ("full", True))
                    self.assertTrue(mode["diff_escalation_reasons"])
                    self.assertIn("- Diff mode: `full` (run the full Code Check)", diff.body)
                    self.assertNotIn("`fast_path`", diff.body)
                    self.assertIn("Exploratory Checks (prose / exploratory scenarios): required", bb.body)
                    self.assertNotIn("Exploratory Checks (prose / exploratory scenarios): skipped", bb.body)


class TestPanelConsensusManifestWiring(unittest.TestCase):
    def test_required_formal_hook_probe_and_ci_wiring(self):
        from factonio.harness import validate_hooks, validate_sensitivity_probes

        manifest = _harness_manifest()
        hook = {h["name"]: h for h in validate_hooks(manifest["hooks"])}["panel-consensus-formal"]
        self.assertEqual((hook["kind"], hook["optional"], hook["covers"], hook["trace_config"]),
                         ("formal_spec", False, ["src/factonio/verification/panel.py", "src/factonio/verification/panel_parts/**"],
                          PANEL_CONFIG_REL))
        self.assertIn("tools/formal_trace_check.py", hook["command"])
        self.assertIn("panel_consensus_broken.qnt", json.dumps(hook["mutation_proof"]["command"]))
        probes = {p["name"]: p for p in validate_sensitivity_probes(manifest["sensitivity_probes"])}
        probe = probes["panel-consensus-trace-sensitivity"]
        self.assertIn("--self-trace-panel", probe["command"])
        self.assertIn("panel_consensus_invalid_trace.jsonl", probe["negative_command"])
        md = (PLUGIN_ROOT / ".factonio" / "verify.md").read_text(encoding="utf-8")
        self.assertIn("**panel-consensus-formal** (`formal_spec`, required)", md)
        self.assertIn(f"trace_config: `{PANEL_CONFIG_REL}`", md)
        paths = [p for f in manifest["feature_map"] for p in f["paths"]]
        for path in ("src/factonio/verification/formal.py", "tools/formal_trace_check.py"):
            self.assertIn(path, paths)
        feature = {f["id"]: f for f in manifest["feature_map"]}["formal-verification"]
        for name in ("panel_consensus.qnt", "panel_consensus_broken.qnt", "panel_consensus_trace.json",
                     "panel_consensus_invalid_trace.jsonl"):
            self.assertTrue((FORMAL / name).is_file(), name)
            self.assertIn(name, " ".join(feature["scenarios"]))
        ci = (PLUGIN_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        for needle in ("--emit-panel-trace", "$RUNNER_TEMP/factonio-formal", 'FACTONIO_FORMAL_TRACE_JSONL="$FORMAL_DIR/'
                       "panel_trace.jsonl\"", "panel_consensus_broken.qnt", "panel_consensus_invalid_trace.jsonl"):
            self.assertIn(needle, ci)

    def test_verification_py_is_in_sync_with_the_formal_model(self):
        _assert_covered_digest_fresh(self, "panel-consensus-formal", "src/factonio/verification/panel.py")


class TestFastPathTraceEmission(unittest.TestCase):
    def test_emitted_traces_match_the_config_schema(self):
        cfg = _fast_path_config()
        parsed = fv.parse_and_validate_trace(tool.emit_fast_path_traces(), allowed_events=cfg["event_actions"],
                                             state_vars=cfg["state_vars"])
        self.assertEqual((parsed["trace_count"], parsed["record_count"]), (5, 47))
        self.assertEqual(list(parsed["traces"]), [name for name, _ in tool.FAST_PATH_SCENARIOS])
        for records in parsed["traces"].values():
            self.assertEqual(records[0]["event"], "init")
            self.assertEqual(set(records[-1]["state"]), set(cfg["state_vars"]))
        self.assertEqual((cfg["module"], cfg["set_vars"], cfg["invariants"]), ("fast_path", ["active_rungs"],
                                                                                ["safety_inv"]))
        self.assertNotIn("passed_rungs", cfg["state_vars"])
        self.assertIn("run trace_5_Test = init", fv.generate_quint_trace_replay(parsed, cfg))

    def test_final_states_cover_escalation_and_earned_fast_path(self):
        final = {r["trace_id"]: r["state"] for r in _records()}
        self.assertEqual({k: (v["diff_mode"], v["exploratory_checks_required"]) for k, v in final.items()}, FINAL_MODES)
        self.assertTrue(all(v["mechanical_checks_required"] for v in final.values()))
        dup = final["duplicate_hook_clears_rungs_and_escalates"]
        self.assertEqual((dup["active_rungs"], dup["hook_evidence_ok"], dup["missing_required_hook_count"]),
                         ([], False, 1))
        events = {(r["event"], json.dumps(r.get("args", {}), sort_keys=True)) for r in _records()}
        for needle in ('"outcome": "fail"', '"outcome": "missing"', '"outcome": "duplicate"', '"status": "not_clean"',
                       '"status": "subflag_bad"', '"scope": "high_risk"', '"scope": "uncovered"', '"level": "bogus"'):
            self.assertTrue(any(needle in args for _, args in events), needle)

    def test_missing_canonical_flag_subcase_escalates_like_a_bad_subflag(self):
        trace = [r for r in _records() if r["trace_id"] == "subflag_bad_and_high_rigor_escalate_to_full"]
        bad = [r for r in trace if r["event"] == "set_mechanical_checks" and r["args"] == {"status": "subflag_bad"}]
        self.assertEqual([(r["state"]["diff_mode"], r["state"]["exploratory_checks_required"]) for r in bad],
                         [("full", True), ("full", True)])
        self.assertEqual(set(tool.FAST_PATH_MECHANICAL_CHECKS["passed"]), set(fv.MECHANICAL_CHECKS_FLAGS))
        self.assertEqual(set(tool.FAST_PATH_MECHANICAL_CHECKS["passed"]) - set(tool.FAST_PATH_MECHANICAL_CHECKS["flag_missing"]), {"read_only_probes_ok"})

    def test_states_are_the_real_evaluate_verification_fast_path_outputs(self):
        records = {r["trace_id"]: r for r in _records() if r["seq"] == 7}
        earned = records["earned_fast_path_skips_exploratory_checks"]["state"]
        real = fv.evaluate_verification_fast_path(
            enabled=True, rigor="standard", changed_files=["validators.py", "formal_verification.py"],
            pure_core_globs=["validators.py", "vocabulary.py", "formal_verification.py"],
            required_hooks=[{"name": "h1", "kind": "architecture", "optional": False},
                            {"name": "h2", "kind": "property_test", "optional": False}],
            hook_results=[{"name": "h1", "ok": True}, {"name": "h2", "ok": True}],
            mechanical_checks_result=dict.fromkeys(fv.MECHANICAL_CHECKS_FLAGS, True),
            holdout_scenarios=[])
        self.assertEqual({k: earned[k] for k in ("fast_path_enabled", "diff_mode", "mechanical_checks_required",
                                                 "exploratory_checks_required", "active_rungs")},
                         {k: real[k] for k in ("fast_path_enabled", "diff_mode", "mechanical_checks_required",
                                               "exploratory_checks_required", "active_rungs")})
        init = _records()[0]["state"]
        default = fv.evaluate_verification_fast_path()
        self.assertEqual((init["diff_mode"], init["fast_path_enabled"], init["exploratory_checks_required"]),
                         (default["diff_mode"], default["fast_path_enabled"], default["exploratory_checks_required"]))

    def test_forged_trace_differs_from_real_code_only_in_the_claimed_outputs(self):
        forged = [json.loads(line) for line in (FORMAL / "fast_path_invalid_trace.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual(len(forged), 7)
        last = forged[-1]["state"]
        self.assertEqual((last["mechanical_checks_status"], last["diff_mode"], last["exploratory_checks_required"]),
                         ("subflag_bad", "fast_path", False))
        cfg = _fast_path_config()
        fv.parse_and_validate_trace("\n".join(json.dumps(r) for r in forged), allowed_events=cfg["event_actions"],
                                    state_vars=cfg["state_vars"])


class TestFastPathCliContract(unittest.TestCase):
    def _source(self, *argv: str, env: dict[str, str]) -> Any:
        with mock.patch.dict(os.environ, env):
            return tool._trace_source(tool.build_parser().parse_args(list(argv)))

    def test_ci_panel_trace_env_never_hijacks_the_fast_path_replay(self):
        panel = {**CLEAN_ENV, "FACTONIO_FORMAL_TRACE_JSONL": "/ci/panel_trace.jsonl"}
        self.assertEqual(self._source("--self-trace-fast-path", env=panel), "<self-trace-fast-path>")
        own = {**panel, "FACTONIO_FAST_PATH_TRACE_JSONL": "/ci/fast_path.jsonl"}
        self.assertEqual(self._source("--self-trace-fast-path", env=own), "/ci/fast_path.jsonl")
        self.assertEqual(self._source("--self-trace-panel", env=own), "/ci/panel_trace.jsonl")
        self.assertEqual(self._source("--trace", "t.jsonl", env=own), "t.jsonl")
        self.assertEqual(self._source(env=own), "/ci/panel_trace.jsonl")
        self.assertEqual(self._source("--self-trace-panel", env=CLEAN_ENV), "<self-trace-panel>")
        self.assertIsNone(self._source(env=CLEAN_ENV))

    def test_trace_sources_are_mutually_exclusive(self):
        for argv in (("--trace", "x.jsonl", "--self-trace-fast-path"), ("--self-trace-panel", "--self-trace-fast-path"),
                     ("--trace", "x.jsonl", "--self-trace-panel", "--self-trace-fast-path")):
            code, res = _run_tool("--config", FAST_PATH_CONFIG_REL, *argv, env=CLEAN_ENV)
            self.assertEqual(code, 2, (argv, res))
            self.assertIn("mutually exclusive", res["errors"][0])

    def test_emit_fast_path_trace_writes_the_real_traces(self):
        with tempfile.TemporaryDirectory(prefix="factonio-fast-path-") as tmp:
            out = Path(tmp) / "fast_path.jsonl"
            code, res = _run_tool("--emit-fast-path-trace", str(out), env=CLEAN_ENV)
            self.assertEqual((code, res["ok"], res["trace_count"], res["record_count"], res["module"]),
                             (0, True, 5, 47, "formal_verification.evaluate_verification_fast_path"), res)
            self.assertEqual(out.read_text(encoding="utf-8"), tool.emit_fast_path_traces())
            both = Path(tmp) / "panel.jsonl"
            code, _ = _run_tool("--emit-panel-trace", str(both), "--emit-fast-path-trace", str(out), env=CLEAN_ENV)
            self.assertEqual(code, 0)
            self.assertEqual(both.read_text(encoding="utf-8"), tool.emit_panel_traces())


@unittest.skipUnless(HAS_NPX, "npx (Node 22) is required to run Quint")
class TestFastPathQuint(unittest.TestCase):
    def test_model_check_and_real_traces_pass_under_the_ci_panel_env(self):
        code, res, _ = _quint("fp_model")
        self.assertEqual(code, 0, res)
        self.assertEqual((res["module"], res["model_check"]["ok"], res["model_check"]["invariants"]),
                         ("fast_path", True, ["safety_inv"]))
        tv = res["trace_validation"]
        self.assertEqual((tv["ok"], tv["trace_path"], tv["trace_count"], tv["record_count"]),
                         (True, "<self-trace-fast-path>", 5, 47))
        self.assertEqual([s["name"] for s in res["steps"]], ["parse", "typecheck", "run", "test"])

    def test_fast_path_env_override_is_replayed(self):
        inputs = _start_quint_jobs()["root"] / "inputs"
        code, res, _ = _quint("fp_override")
        self.assertEqual((code, res["trace_validation"]["trace_path"]), (0, str(inputs / "fast_path.jsonl")), res)
        code, res, _ = _quint("fp_override_panel")
        self.assertEqual(code, 1, res)
        self.assertTrue(any("unknown state key(s)" in e for e in res["errors"]), res["errors"])

    def test_negative_controls_and_non_vacuity_exit_one(self):
        code, res, _ = _quint("fp_broken")
        self.assertEqual((code, res["model_check"]["exit_code"]), (1, 1), res)
        self.assertTrue(any("Invariant violated" in e for e in res["errors"]), res["errors"])
        code, res, _ = _quint("fp_invalid")
        self.assertEqual((code, res["trace_validation"]["exit_code"]), (1, 1), res)
        self.assertTrue(any("QNT508" in e for e in res["errors"]), res["errors"])
        # The simulation genuinely reaches an earned Layer-B skip, so `safety_inv` is not vacuous.
        code, res, _ = _quint("fp_nonvacuity")
        self.assertEqual((code, res["model_check"]["exit_code"]), (1, 1), res)


class TestFastPathManifestWiring(unittest.TestCase):
    def test_required_hook_probe_and_artifacts(self):
        from factonio.harness import validate_hooks, validate_sensitivity_probes

        manifest = _harness_manifest()
        hook = {h["name"]: h for h in validate_hooks(manifest["hooks"])}["fast-path-formal"]
        self.assertEqual((hook["kind"], hook["optional"], hook["covers"], hook["trace_config"], hook["timeout"]),
                         ("formal_spec", False, ["src/factonio/verification/formal.py", "src/factonio/verification/formal_parts/**"],
                          FAST_PATH_CONFIG_REL, 600))
        self.assertEqual(hook["command"], f"python3 tools/formal_trace_check.py --config {FAST_PATH_CONFIG_REL} "
                                          "--self-trace-fast-path --json")
        self.assertIn("--max-steps 12", hook["bounds"])
        proof = hook["mutation_proof"]
        self.assertIn("fast_path_broken.qnt", proof["command"])
        self.assertEqual(proof["exit_code"], 1)
        probe = {p["name"]: p for p in validate_sensitivity_probes(manifest["sensitivity_probes"])}[
            "fast-path-trace-sensitivity"]
        self.assertIn("--self-trace-fast-path", probe["command"])
        self.assertIn("fast_path_invalid_trace.jsonl", probe["negative_command"])
        self.assertEqual(probe["exit_code"], 1)
        md = (PLUGIN_ROOT / ".factonio" / "verify.md").read_text(encoding="utf-8")
        self.assertIn("**fast-path-formal** (`formal_spec`, required)", md)
        self.assertIn(f"trace_config: `{FAST_PATH_CONFIG_REL}`", md)
        feature = {f["id"]: f for f in manifest["feature_map"]}["formal-verification"]
        self.assertIn(hook["command"], feature["commands"])
        self.assertIn(hook["command"], manifest["phases"]["drive"])
        for name in ARTIFACTS:
            self.assertTrue((FORMAL / name).is_file(), name)
            self.assertIn(name, " ".join(feature["scenarios"]))

    def test_formal_verification_py_is_in_sync_with_the_model(self):
        _assert_covered_digest_fresh(self, "fast-path-formal", "src/factonio/verification/formal.py")


# Per trace: the (land_check, publish_check) of every state the real `verification.land_gate` decided.
PUBLISH_MERGE_CHECKS = {
    "ask_policies_need_exact_head_approvals": [
        ("merge_gate", "local_verification"), ("verify_state", "local_verification"), ("merge_policy", "publish_policy"),
        ("ok", "publish_policy"), ("merge_policy", "ok"), ("ok", "ok")],
    "stale_or_unknown_approvals_never_authorize": [
        ("merge_gate", "local_verification"), ("verify_state", "local_verification"), ("merge_policy", "publish_policy"),
        ("merge_policy", "publish_policy"), ("merge_policy", "publish_policy"), ("ok", "ok"), ("ok", "ok")],
    "gate_conflict_and_stale_head_refuse": [
        ("merge_gate", "local_verification"), ("merge_gate", "local_verification"), ("merge_gate", "ok"),
        ("head_mismatch", "head_drift"), ("merge_gate", "ok"), ("merge_gate", "ok"), ("merge_gate", "ok"),
        ("conflict", "ok"), ("ok", "ok"), ("head_mismatch", "head_drift"), ("ok", "ok")],
    "non_pass_verdicts_refuse_unless_countersigned": [
        ("merge_gate", "local_verification"), ("merge_gate", "local_verification"), ("verify_state", "local_verification"),
        ("verify_state", "local_verification"), ("verify_state", "ok"), ("verify_state", "ok"), ("verify_state", "ok"),
        ("ok", "local_verification"), ("ok", "ok")],
    "high_rigor_needs_panel_pass": [
        ("merge_gate", "local_verification"), ("merge_gate", "local_verification"), ("verify_state", "local_verification"),
        ("ok", "ok"), ("panel_consensus", "ok"), ("panel_consensus", "ok"), ("panel_consensus", "ok"), ("ok", "ok"),
        ("panel_consensus", "ok"), ("ok", "ok"), ("ok", "ok")],
    "untracked_lands_only_at_standard_rigor_with_approval": [
        ("merge_gate", "local_verification"), ("verify_state", "local_verification"),
        ("verify_state", "local_verification"), ("ok", "local_verification"), ("merge_policy", "local_verification"),
        ("merge_policy", "local_verification"), ("ok", "local_verification"), ("panel_consensus", "local_verification"),
        ("panel_consensus", "local_verification"), ("panel_consensus", "local_verification"),
        ("ok", "local_verification"), ("verify_state", "local_verification")],
    "blocked_specialist_review_refuses_both_gates": [
        ("merge_gate", "local_verification"), ("merge_gate", "local_verification"), ("verify_state", "local_verification"),
        ("ok", "ok"), ("specialist_review", "specialist_review"), ("specialist_review", "specialist_review"),
        ("ok", "ok"), ("ok", "ok"), ("verify_state", "local_verification"), ("verify_state", "local_verification"),
        ("specialist_review", "specialist_review"), ("specialist_review", "specialist_review"),
        ("specialist_review", "specialist_review"), ("merge_policy", "publish_policy")],
}


class TestPublishMergeTraces(unittest.TestCase):
    """`tools/formal_trace_check.py`'s `publish_merge.qnt` emitter, `--spec publish-merge` preset and flags."""

    def test_emitted_states_are_real_land_gate_decisions(self):
        from factonio.verification import land_gate

        cfg = fv.validate_trace_config(json.loads((PLUGIN_ROOT / PUBLISH_MERGE_CONFIG_REL).read_text(encoding="utf-8")))
        text = tool.emit_publish_merge_traces()
        parsed = fv.parse_and_validate_trace(text, allowed_events=cfg["event_actions"], state_vars=cfg["state_vars"])
        self.assertEqual((parsed["trace_count"], parsed["record_count"]), (7, 70))
        records = [json.loads(line) for line in text.splitlines()]
        checks: dict[str, list[tuple[str, str]]] = {}
        for record in records:
            state = record["state"]
            self.assertEqual(sorted(state), sorted(cfg["state_vars"]))
            checks.setdefault(record["trace_id"], []).append((state["land_check"], state["publish_check"]))
            self.assertEqual(tool._publish_merge_state(land_gate, {k: state[k] for k in tool._PUBLISH_MERGE_INIT}),
                             state)
            self.assertEqual((state["land_allowed"], state["publish_allowed"]),
                             (state["land_check"] == "ok", state["publish_check"] == "ok"))
        self.assertEqual(checks, PUBLISH_MERGE_CHECKS)
        self.assertEqual(records[0]["state"], {**tool._PUBLISH_MERGE_INIT, "land_allowed": False,
                                               "land_check": "merge_gate", "publish_allowed": False,
                                               "publish_check": "local_verification"})

    def test_spec_preset_expands_unless_overridden(self):
        def expanded(*argv: str) -> tuple[Any, ...]:
            args = tool.build_parser().parse_args(list(argv))
            tool._apply_preset(args)
            return args.config, args.spec, args.self_trace_publish_merge, args.trace

        self.assertEqual(expanded("--spec", "publish-merge"), (PUBLISH_MERGE_CONFIG_REL, None, True, None))
        self.assertEqual(expanded("--spec", "publish-merge", "--config", "x.json", "--trace", "t.jsonl"),
                         ("x.json", None, False, "t.jsonl"))
        self.assertEqual(expanded("--spec", "publish-merge", "--config", "x.json"), ("x.json", None, False, None))
        self.assertEqual(expanded("--spec", "publish-merge", "--self-trace-publish-merge"),
                         (PUBLISH_MERGE_CONFIG_REL, None, True, None))
        self.assertEqual(expanded("--spec", ".factonio/formal/publish_merge.qnt"),
                         (None, ".factonio/formal/publish_merge.qnt", False, None))

    def test_trace_sources_are_exclusive_and_env_overridable(self):
        code, res = _run_tool("--config", PUBLISH_MERGE_CONFIG_REL, "--self-trace-publish-merge",
                              "--self-trace-fast-path", env=CLEAN_ENV)
        self.assertEqual(code, 2, res)
        self.assertIn("--self-trace-publish-merge are mutually exclusive", res["errors"][0])
        args = tool.build_parser().parse_args(["--self-trace-publish-merge"])
        with mock.patch.dict(os.environ, {**CLEAN_ENV, "FACTONIO_FORMAL_TRACE_JSONL": "/x/panel.jsonl"}):
            self.assertEqual(tool._trace_source(args), "<self-trace-publish-merge>")
        with mock.patch.dict(os.environ, {"FACTONIO_PUBLISH_MERGE_TRACE_JSONL": "/x/pm.jsonl"}):
            self.assertEqual(tool._trace_source(args), "/x/pm.jsonl")

    def test_emit_writes_the_real_traces(self):
        with tempfile.TemporaryDirectory(prefix="factonio-pm-emit-") as tmp, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            path = Path(tmp) / "pm.jsonl"
            self.assertEqual(tool.main(["--emit-publish-merge-trace", str(path), "--json"]), 0)
            self.assertEqual(path.read_text(encoding="utf-8"), tool.emit_publish_merge_traces())
        receipt = json.loads(out.getvalue())
        self.assertEqual((receipt["module"], receipt["trace_count"], receipt["record_count"]),
                         ("verification.land_gate", 7, 70))


@unittest.skipUnless(HAS_NPX, "npx (Node 22) is required to run Quint")
class TestPublishMergeQuint(unittest.TestCase):
    def test_preset_model_checks_and_replays_the_real_traces(self):
        code, res, leftovers = _quint("pm_preset")
        self.assertEqual(code, 0, res)
        self.assertEqual((res["spec"], res["module"], res["model_check"]["ok"], res["model_check"]["invariants"]),
                         (".factonio/formal/publish_merge.qnt", "publish_merge", True, ["safety_inv"]))
        tv = res["trace_validation"]
        self.assertEqual((tv["ok"], tv["trace_path"], tv["trace_count"], tv["record_count"]),
                         (True, "<self-trace-publish-merge>", 7, 70))
        self.assertEqual([s["name"] for s in res["steps"]], ["parse", "typecheck", "run", "test"])
        self.assertEqual(leftovers, [])

    def test_broken_model_fails_the_model_check_and_the_real_trace_replay(self):
        code, res, _ = _quint("pm_broken")
        self.assertEqual((code, res["model_check"]["exit_code"]), (1, 1), res)
        self.assertTrue(any("Invariant violated" in e for e in res["errors"]), res["errors"])
        code, res, _ = _quint("pm_broken_replay")
        self.assertEqual((code, res["trace_validation"]["exit_code"]), (1, 1), res)
        # The stale-head approvals of traces 2 and 6 fail the broken model's replay.
        self.assertTrue(any("QNT508" in e and "--match=trace_2_Test" in e and "--match=trace_6_Test" in e
                            for e in res["errors"]), res["errors"])

    def test_simulation_reaches_allowed_landings_and_publishes(self):
        for name in ("pm_never_lands", "pm_never_publishes", "pm_never_lands_untracked",
                     "pm_never_lands_with_specialist_pass"):
            code, res, _ = _quint(name)
            self.assertEqual((code, res["model_check"]["exit_code"]), (1, 1), (name, res))


class TestFormalCoversCommittedRename(unittest.TestCase):
    """A literal `covers` path renamed in a committed `git diff -M` is no dropped glob; every other shape is."""

    def test_parse_committed_renames_is_fail_closed(self):
        from factonio.harness.loosening import parse_committed_renames as parse

        self.assertEqual(parse("R100\0a.py\0b.py\0R087\0c d\0e\nf\0"), {"a.py": "b.py", "c d": "e\nf"})
        self.assertEqual(parse("M\0x\0C075\0e\0f\0A\0g\0D\0h\0R100\0a\0b\0T\0i\0"), {"a": "b"})
        for bad in ("R100\0a\0b", "R100\0a\0", "R100\0a", "R100\0\0b\0", "R100\0a\0\0", "R\0a\0b\0",
                    "R1000\0a\0b\0", "r100\0a\0b\0", "Z\0a\0", "\0", "M\0\0", "C075\0a\0", " R100\0a\0b\0",
                    "R100\0a\0b\0R100\0a\0c\0", "R100\0a\0b\0M\0x"):
            self.assertEqual(parse(bad), {}, repr(bad))
        self.assertEqual(parse(""), {})

    def test_formal_loosening_accepts_only_a_proven_literal_rename(self):
        from factonio.harness.loosening import formal_loosening

        base = {"kind": "formal_spec", "covers": [" api/server.py ", "svc/**"]}
        live = {"kind": "formal_spec", "covers": ["pkg/**", "svc/**"]}
        moved = {"api/server.py": "pkg/server.py"}
        drops = ["drops covers glob(s) ` api/server.py `"]

        def gone(_: str) -> bool:
            return False

        self.assertEqual(formal_loosening(base, live, renames=moved, old_present=gone), [])
        self.assertEqual(formal_loosening(base, {**live, "covers": ["pkg/server.py", "svc/**"]}, renames=moved,
                                          old_present=gone), [])
        for kwargs in ({}, {"renames": moved}, {"old_present": gone},
                       {"renames": moved, "old_present": lambda p: p == "api/server.py"},
                       {"renames": {"api/server.py": "lib/server.py"}, "old_present": gone},
                       {"renames": {"api/other.py": "pkg/server.py"}, "old_present": gone}):
            self.assertEqual(formal_loosening(base, live, **kwargs), drops, kwargs)
        for glob in ("api/*.py", "api/serve?.py", "api/[s]erver.py", "api/server.py]"):
            self.assertEqual(formal_loosening({**base, "covers": [glob]}, live, renames={glob: "pkg/server.py"},
                                              old_present=gone), [f"drops covers glob(s) `{glob}`"], glob)
        self.assertEqual(formal_loosening(base, {"kind": "custom"}, renames=moved, old_present=gone),
                         ["changes its kind from `formal_spec` to 'custom'"])

    def _repo(self, home: Path, covers: list[str]) -> tuple[Path, str]:
        from factonio.harness import bootstrap_verify_harness

        repo = _make_repo(home)
        bootstrap_verify_harness(str(repo), hooks=[_formal("m", covers, _git(repo, "rev-parse", "HEAD"))])
        return repo, _commit_all(repo, "harness")

    def _covers(self, repo: Path, covers: list[str]) -> None:
        path = repo / ".factonio" / "harness.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["hooks"] = [{**h, "covers": covers} if h["name"] == "m" else h for h in manifest["hooks"]]
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def _gate(self, repo: Path, base: str | None) -> dict[str, Any]:
        from factonio.harness import detect_harness_gate_loosening

        return detect_harness_gate_loosening(repo, base)

    def _assert_drops(self, res: dict[str, Any], glob: str = "api/server.py") -> None:
        self.assertEqual(res["loosened_formal_hooks"], ["m"], res["findings"])
        self.assertIn(f"drops covers glob(s) `{glob}`", " ".join(res["findings"]))

    def _rename(self, live_covers: list[str], *, commit: bool = True) -> tuple[Path, str]:
        home = Path(self.enterContext(isolated_hermes_home(stores=True)))
        repo, base = self._repo(home, ["api/server.py"])
        (repo / "pkg").mkdir()
        _git(repo, "mv", "api/server.py", "pkg/server.py")
        self._covers(repo, live_covers)
        if commit:
            _commit_all(repo, "move")
        return repo, base

    def test_committed_rename_with_live_covers_matching_new_is_not_loosening(self):
        for covers in (["pkg/server.py"], ["pkg/**"]):
            repo, base = self._rename(covers)
            res = self._gate(repo, base)
            self.assertEqual(res["loosened_formal_hooks"], [], res["findings"])
            self.assertFalse(any("formal_spec" in f for f in res["findings"]), res["findings"])

    def test_every_other_shape_still_drops_the_cover(self):
        repo, base = self._rename(["svc/**"])
        self._assert_drops(self._gate(repo, base))
        repo, base = self._rename(["pkg/server.py"], commit=False)
        self._assert_drops(self._gate(repo, base))
        self._assert_drops(self._gate(repo, None))
        for recreate in ("file", "symlink"):
            repo, base = self._rename(["pkg/server.py"])
            old = repo / "api" / "server.py"
            if recreate == "file":
                old.write_text("x = 1\n", encoding="utf-8")
            else:
                old.symlink_to("missing-target")
            self._assert_drops(self._gate(repo, base))

    def test_deleted_copied_and_glob_covers_fail_closed(self):
        home = Path(self.enterContext(isolated_hermes_home(stores=True)))
        repo, base = self._repo(home / "deleted", ["api/server.py"])
        _git(repo, "rm", "-q", "api/server.py")
        _write(repo, "pkg/server.py", "UNRELATED = [1, 2, 3]\n" * 20)
        self._covers(repo, ["pkg/server.py"])
        _commit_all(repo, "delete")
        self._assert_drops(self._gate(repo, base))
        repo, base = self._repo(home / "copied", ["api/server.py"])
        shutil.copy(repo / "api" / "server.py", repo / "pkg.py")
        self._covers(repo, ["pkg.py"])
        _commit_all(repo, "copy")
        self._assert_drops(self._gate(repo, base))
        repo, base = self._repo(home / "glob", ["api/**"])
        _git(repo, "mv", "api", "pkg")
        self._covers(repo, ["pkg/**"])
        _commit_all(repo, "move")
        self._assert_drops(self._gate(repo, base), "api/**")

    def test_rename_probe_failure_and_default_head_fail_closed(self):
        import factonio.harness as harness

        repo, base = self._rename(["pkg/server.py"])
        real = harness._git_ro
        calls: list[list[str]] = []

        def failing(root: Path, args: list[str], **kw: Any) -> Any:
            calls.append(args)
            if "--diff-filter=R" in args:
                return subprocess.CompletedProcess(args, 128, stdout="R100\0api/server.py\0pkg/server.py\0")
            return real(root, args, **kw)

        with mock.patch.object(harness, "_git_ro", failing):
            self._assert_drops(self._gate(repo, base))
            self.assertIn(["diff", "-M", "--diff-filter=R", "--name-status", "-z", "--no-relative", base, "HEAD"],
                          calls)
            calls.clear()
            res = self._gate(repo, None)
        self.assertEqual(res["loosened_formal_hooks"], [], res["findings"])
        self.assertFalse(any("--diff-filter=R" in c for c in calls), calls)


if __name__ == "__main__":
    unittest.main()
