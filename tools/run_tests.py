#!/usr/bin/env python3
"""Parallel clean-room unittest runner for Factonio.

Pure stdlib (Python 3.12+). Runs each ``tests/test_*.py`` module in its own subprocess across a
bounded worker pool, scheduling the slowest targets first so wall-clock time approaches the
critical-path target instead of the serial sum. The oversized modules in ``_EXPAND_MODULES`` are
split into one ``tests.<mod>.<TestCase>`` target per class (via ``unittest.TestLoader`` in one
clean-room subprocess), falling back to the whole module whenever the split cannot be proven to
cover exactly the same tests.

Always sets ``PYTHONDONTWRITEBYTECODE=1``, unsets ``HERMES_DELEGATED_CHILD_CONTEXT``, gives every
target a private ``TMPDIR`` (removed afterwards), and puts the checkout's ``src/`` directory on
``PYTHONPATH`` so ``import factonio`` resolves to ``src/factonio/`` from any git worktree or checkout
directory name without mutating the repository tree. Before a parallel multi-target run it installs the pinned ``npx``
packages once, serially, so concurrent workers never race a cold ``~/.npm/_npx`` install.

With ``--coverage-dir DIR``, every worker runs under ``coverage run --parallel-mode`` writing into
``DIR`` (outside the checkout), then combines the shards and exports ``DIR/coverage.json`` for
``tools/code_health_check.py``.

When the root ``HERMES_HOME``'s ``plugin-data/factonio`` exists (POSIX only), warm-up and the suite hold the Harness
host hook lock shared, so an ``exclusive`` hook (the journey probe) never overlaps a test run on the same host.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Iterator, Optional

_RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+", re.MULTILINE)
_MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
# Python 3.12+ `python -m unittest <module>` exits 5 ("NO TESTS RAN") for a module without tests.
_NO_TESTS_EXIT = 5
_FAILURE_LINE_RE = re.compile(r"^(?:FAILED|ERROR|Traceback)\b", re.MULTILINE)

# Longest-running modules start at t=0 so tail latency stays bounded on 4-core CI runners.
_PRIORITY_MODULES: tuple[str, ...] = (
    "tests.test_harness_gates_and_baselines",
    "tests.test_mechanical_checks",
    "tests.test_mechanical_verify_gate",
    "tests.test_formal_verification",
    "tests.test_verify_harness",
    "tests.test_arena",
    "tests.test_code_health_and_profiles",
    "tests.test_recall_and_principles",
    "tests.test_watchdog_metrics_api",
    "tests.test_generated_drift_restack",
)
_PRIORITY_RANK: dict[str, int] = {name: idx for idx, name in enumerate(_PRIORITY_MODULES)}

# Modules large enough to dominate a worker or CI shard on their own; split per TestCase class.
_EXPAND_MODULES: frozenset[str] = frozenset({
    "tests.test_mechanical_checks",
    "tests.test_mechanical_verify_gate",
    "tests.test_harness_gates_and_baselines",
    "tests.test_verify_harness",
    "tests.test_watchdog_metrics_api",
})

# Heaviest targets first, in descending order of mean measured seconds (4 workers pinned to 4 CPUs), so
# the snake split of --shard I/N spreads them evenly; the rest follow by estimated weight in order_targets.
_PRIORITY_TARGETS: tuple[str, ...] = (
    "tests.test_journey_dogfood",
    "tests.test_worktree_audit",
    "tests.test_formal_verification",
    "tests.test_trail",
    "tests.test_arena",
    "tests.test_code_health_and_profiles",
    "tests.test_generated_drift_restack",
    "tests.test_metrics_history",
    "tests.test_recall_and_principles",
    "tests.test_pr_gate_and_git",
    "tests.test_mutation_and_sensitivity",
    "tests.test_publish_pr",
    "tests.test_issue_intake",
    "tests.test_mutation_hardening",
    "tests.test_harness_gates_and_baselines.TestFrozenBaselinesAreRegularFiles",
    "tests.test_harness_gates_and_baselines.TestVisualDiffByteIdenticalCommandAndMaxDiff",
    "tests.test_mechanical_checks.TestMechanicalChecksMetricsTargetMatching",
    "tests.test_summary_triggers",
    "tests.test_mechanical_verify_setup_command",
    "tests.test_orchestrator_unit_guards",
    "tests.test_mechanical_verify_gate.TestSpawnGate",
    "tests.test_mechanical_verify_gate.TestRunMechanicalVerify",
    "tests.test_mechanical_verify_gate.TestRunMechanicalVerifyLocal",
)
_PRIORITY_TARGET_RANK: dict[str, int] = {name: idx for idx, name in enumerate(_PRIORITY_TARGETS)}
_EXPAND_TIMEOUT_S = 120

# Pinned packages tests run via `npx --yes`. Concurrent cold installs of one package race on the same
# ~/.npm/_npx/<hash> directory (npm ENOTEMPTY), so main() installs each once before workers start.
_NPX_PACKAGES: tuple[str, ...] = ("@informalsystems/quint@0.35.0", "jscpd@4.0.5")
_NPX_WARM_TIMEOUT_S = 600

# Runs inside the clean-room subprocess: argv = [out_json_path, json_module_list]. A module maps to
# its per-class targets, or to null (run whole) when it defines load_tests, has no classes, fails to
# import/load, or its class counts do not sum to loadTestsFromModule's count.
_EXPAND_SCRIPT = """
import importlib, json, sys, unittest
loader = unittest.TestLoader()
def expand(name):
    mod = importlib.import_module(name)
    if callable(getattr(mod, "load_tests", None)):
        return None
    full = loader.loadTestsFromModule(mod).countTestCases()
    seen, out = set(), []
    for attr in dir(mod):
        obj = getattr(mod, attr)
        if isinstance(obj, type) and issubclass(obj, unittest.TestCase) and obj not in seen:
            seen.add(obj)
            cnt = loader.loadTestsFromTestCase(obj).countTestCases()
            if cnt > 0:
                out.append([name + "." + attr, cnt])
    if full <= 0 or not out or sum(c for _, c in out) != full:
        return None
    return out
result = {}
for name in json.loads(sys.argv[2]):
    try:
        result[name] = expand(name)
    except Exception:
        result[name] = None
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(result, fh)
"""


@dataclass(frozen=True)
class ModuleResult:
    module: str
    returncode: int
    tests_ran: int
    duration_s: float
    output: str


def default_workers() -> int:
    """Bounded default worker count: one per reported CPU, capped at 4 (1 when unknown) so a local run leaves room
    for concurrent Harness hooks; ``-j`` overrides it."""
    return max(1, min(os.cpu_count() or 1, 4))


def parse_ran_count(output: str) -> int:
    """Extract the module's unittest count from the final `Ran N tests in ...` line."""
    matches = list(_RAN_RE.finditer(output))
    return int(matches[-1].group(1)) if matches else 0


def effective_returncode(returncode: int, output: str) -> int:
    """Map unittest's exit 5 for a genuinely empty module to 0; every other status passes through.

    Exit 5 only counts as success when the output's final ``Ran`` line reports 0 tests, a
    ``NO TESTS RAN`` line follows it, and no ``FAILED`` / ``ERROR`` / ``Traceback`` line appears, so a
    crash or ``SystemExit(5)`` (no ``Ran`` summary) still fails closed.
    """
    if returncode != _NO_TESTS_EXIT or _FAILURE_LINE_RE.search(output):
        return returncode
    matches = list(_RAN_RE.finditer(output))
    if not matches or int(matches[-1].group(1)) != 0:
        return returncode
    tail = [line.strip() for line in output[matches[-1].end():].splitlines()]
    return 0 if "NO TESTS RAN" in tail else returncode


def _sort_key(root: Path, module: str) -> tuple[int, int, str]:
    rank = _PRIORITY_RANK.get(module, len(_PRIORITY_MODULES))
    rel = Path(*module.split(".")).with_suffix(".py")
    try:
        size = (root / rel).stat().st_size
    except OSError:
        size = 0
    return (rank, -size, module)


def parse_shard(spec: str) -> tuple[int, int]:
    """Parse a 1-based ``I/N`` shard spec; raise ValueError on malformed or out-of-range values."""
    parts = spec.strip().split("/")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid --shard value {spec!r}; expected I/N (e.g. 1/4)")
    index, count = int(parts[0]), int(parts[1])
    if count < 1 or not (1 <= index <= count):
        raise ValueError(f"Invalid --shard value {spec!r}; require 1 <= I <= N")
    return index, count


def shard_modules(modules: list[str], index: int, count: int) -> list[str]:
    """Deterministically assign heaviest-first ``modules`` to shard ``index`` of ``count`` (snake order)."""
    target = index - 1
    selected: list[str] = []
    for pos, mod in enumerate(modules):
        row, col = divmod(pos, count)
        bucket = col if row % 2 == 0 else (count - 1 - col)
        if bucket == target:
            selected.append(mod)
    return selected


def discover_modules(root: Path, requested: Optional[list[str]] = None) -> list[str]:
    """Return validated unittest module names ordered heaviest-first."""
    if requested:
        bad = [m for m in requested if not _MODULE_RE.fullmatch(m)]
        if bad:
            raise ValueError(f"Invalid test module name(s): {', '.join(bad)}")
        modules = list(dict.fromkeys(requested))
    else:
        tests_dir = root / "tests"
        if not tests_dir.is_dir():
            return []
        modules = [f"tests.{p.stem}" for p in sorted(tests_dir.glob("test_*.py")) if p.is_file()]
    return sorted(modules, key=lambda m: _sort_key(root, m))


def order_targets(targets: list[str], sizes: dict[str, int], test_counts: dict[str, int]) -> list[str]:
    """Order de-duplicated ``targets`` heaviest-first: known-slow priority targets, then by weight.

    An unexpanded module weighs its file size (``sizes[module]``); an expanded class target weighs its
    module's size pro-rated by its share of that module's tests, so classes and modules compare in one
    unit. Ties break on the target name, keeping the order (and every ``--shard`` split) deterministic.
    """
    unique = list(dict.fromkeys(targets))
    totals: dict[str, int] = {}
    for target in unique:
        if target in test_counts:
            module = target.rsplit(".", 1)[0]
            totals[module] = totals.get(module, 0) + test_counts[target]

    def weight(target: str) -> int:
        if target not in test_counts:
            return sizes.get(target, 0)
        module = target.rsplit(".", 1)[0]
        return sizes.get(module, 0) * test_counts[target] // max(totals[module], 1)

    fallback = len(_PRIORITY_TARGETS)
    return sorted(unique, key=lambda t: (_PRIORITY_TARGET_RANK.get(t, fallback), -weight(t), t))


def coverage_data_file(coverage_dir: Path, target: str) -> Path:
    """Collision-free ``.coverage.*`` data file for one worker target.

    Module targets keep the historical ``.coverage.<pkg>_<mod>`` name. Class targets (3+ parts) join
    the extra parts with ``--`` (never part of a dotted identifier) and append an 8-char SHA-256 of the
    full target, so ``tests.test_a.B`` can never collide with a module named ``tests.test_a_B``.
    """
    parts = target.split(".")
    if len(parts) < 3:
        return coverage_dir / f".coverage.{'_'.join(parts)}"
    sha8 = hashlib.sha256(target.encode("utf-8")).hexdigest()[:8]
    return coverage_dir / f".coverage.{parts[0]}_{parts[1]}--{'--'.join(parts[2:])}-{sha8}"


def _parse_expansion(payload: object, module: str) -> Optional[list[tuple[str, int]]]:
    entries = payload.get(module) if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries:
        return None
    parsed: list[tuple[str, int]] = []
    for entry in entries:
        ok_shape = isinstance(entry, list) and len(entry) == 2
        name, cnt = (entry[0], entry[1]) if ok_shape else (None, None)
        if not (isinstance(name, str) and name.startswith(module + ".") and _MODULE_RE.fullmatch(name)):
            return None
        if type(cnt) is not int or cnt <= 0:
            return None
        parsed.append((name, cnt))
    return parsed


def _load_expansion(root: Path, modules: list[str], python_exe: str) -> object:
    """Run the TestLoader script once in a clean-room subprocess; ``None`` on any failure."""
    with tempfile.TemporaryDirectory(prefix="factonio-test-expand-") as tmp:
        out_path = Path(tmp) / "expansion.json"
        try:
            proc = subprocess.run(
                [python_exe, "-c", _EXPAND_SCRIPT, str(out_path), json.dumps(modules)],
                cwd=str(root), env=_build_env(root), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_EXPAND_TIMEOUT_S, check=False,
            )
            if proc.returncode != 0:
                return None
            return json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, subprocess.SubprocessError):
            return None


def expand_targets(
    root: Path, modules: list[str], *, python_exe: str = sys.executable,
) -> tuple[list[str], dict[str, int]]:
    """Split ``_EXPAND_MODULES`` members of ``modules`` into per-class targets.

    Returns ``(targets, test_counts)`` where ``test_counts`` maps each class target to its test count.
    Any module whose split cannot be proven exact stays a single module target (fail closed).
    """
    candidates = [m for m in modules if m in _EXPAND_MODULES]
    payload = _load_expansion(root, candidates, python_exe) if candidates else None
    targets: list[str] = []
    counts: dict[str, int] = {}
    for module in modules:
        expansion = _parse_expansion(payload, module) if module in _EXPAND_MODULES else None
        if expansion is None:
            targets.append(module)
            continue
        for name, cnt in expansion:
            targets.append(name)
            counts[name] = cnt
    return targets, counts


def _module_sizes(root: Path, modules: list[str]) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for module in modules:
        try:
            sizes[module] = (root / Path(*module.split(".")).with_suffix(".py")).stat().st_size
        except OSError:
            sizes[module] = 0
    return sizes


def warm_npx_cache(root: Path, env: dict[str, str]) -> None:
    """Install each ``_NPX_PACKAGES`` entry into the npx cache, one at a time (no-op without ``npx``).

    Best effort: a failed or offline install is left for the tests that need the package to report.
    """
    if shutil.which("npx", path=env.get("PATH")) is None:
        return
    for package in _NPX_PACKAGES:
        try:
            subprocess.run(
                ["npx", "--yes", package, "--version"], cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_NPX_WARM_TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue


HOST_LOCK_ENV = "FACTONIO_HOST_HOOK_LOCK"


def root_hermes_home() -> Path:
    """The root ``HERMES_HOME`` (``store_kanban.get_root_hermes_home_path`` without importing Hermes): the active
    ``HERMES_HOME`` (default ``~/.hermes``) with a terminal ``profiles/<name>`` stripped."""
    raw = os.environ.get("HERMES_HOME", "").strip()
    suffix = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
    active = Path(os.path.expanduser(os.path.expandvars(raw))) if raw else Path.home() / f".hermes{suffix}"
    return active.parent.parent if active.parent.name == "profiles" else active


def _posix_fcntl() -> Optional[ModuleType]:
    try:
        import fcntl
    except ImportError:  # non-POSIX: no flock
        return None
    return fcntl


def _acquire_shared(fcntl_mod: ModuleType, directory: Path) -> int:
    """``hooks.lock`` held shared after passing ``hooks.turnstile`` (as ``harness/runtime_parts/host_lock.py``)."""
    directory.mkdir(mode=0o700, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    lock_fd = os.open(directory / "hooks.lock", flags, 0o600)
    try:
        turnstile = os.open(directory / "hooks.turnstile", flags, 0o600)
        try:
            fcntl_mod.flock(turnstile, fcntl_mod.LOCK_EX)
            fcntl_mod.flock(lock_fd, fcntl_mod.LOCK_SH)
        finally:
            os.close(turnstile)  # admitted: a waiting exclusive hook may take the turnstile now
    except BaseException:
        os.close(lock_fd)
        raise
    return lock_fd


@contextlib.contextmanager
def host_hook_lock_shared() -> Iterator[Optional[str]]:
    """Hold the host hook lock shared for the body and expose it to children as ``FACTONIO_HOST_HOOK_LOCK``; yields
    the lock's realpath, or ``None`` when not joined (no ``<root>/plugin-data/factonio``, non-POSIX, or a lock setup
    ``OSError``). A run nested under this root's held lock inherits it without waiting again."""
    data = root_hermes_home() / "plugin-data" / "factonio"
    fcntl = _posix_fcntl()
    if fcntl is None or not data.is_dir():
        yield None
        return
    directory = data / "host-locks"
    if os.environ.get(HOST_LOCK_ENV) == os.path.realpath(directory / "hooks.lock"):
        yield os.environ[HOST_LOCK_ENV]
        return
    try:
        lock_fd = _acquire_shared(fcntl, directory)
    except OSError as exc:
        print(f"Host hook lock unavailable, running unlocked: {type(exc).__name__}: {exc.strerror or exc}",
              file=sys.stderr)
        yield None
        return
    marker = os.path.realpath(directory / "hooks.lock")
    previous = os.environ.get(HOST_LOCK_ENV)
    os.environ[HOST_LOCK_ENV] = marker
    try:
        yield marker
    finally:
        if previous is None:
            os.environ.pop(HOST_LOCK_ENV, None)
        else:
            os.environ[HOST_LOCK_ENV] = previous
        os.close(lock_fd)


def _build_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("HERMES_DELEGATED_CHILD_CONTEXT", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    src_dir = root.resolve() / "src"
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    return env


def _worker_cmd(python_exe: str, module: str, coverage_dir: Optional[Path]) -> list[str]:
    if coverage_dir is None:
        return [python_exe, "-m", "unittest", module]
    data_file = coverage_data_file(coverage_dir, module)
    return [
        python_exe, "-m", "coverage", "run", "--parallel-mode",
        f"--data-file={data_file}", "--source=.", "-m", "unittest", module,
    ]


def run_module(
    python_exe: str,
    root: Path,
    module: str,
    env: dict[str, str],
    coverage_dir: Optional[Path] = None,
) -> ModuleResult:
    """Execute one unittest module in an isolated subprocess."""
    started = time.monotonic()
    proc = subprocess.run(
        _worker_cmd(python_exe, module, coverage_dir),
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        check=False,
    )
    elapsed = round(time.monotonic() - started, 3)
    output = proc.stdout or ""
    return ModuleResult(
        module=module,
        returncode=effective_returncode(proc.returncode, output),
        tests_ran=parse_ran_count(output),
        duration_s=elapsed,
        output=output,
    )


def _run_cov_cmds(python_exe: str, root: Path, env: dict[str, str], cmds: list[list[str]]) -> tuple[bool, str]:
    for cmd in cmds:
        proc = subprocess.run(
            cmd, cwd=str(root), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", check=False,
        )
        if proc.returncode != 0:
            return False, proc.stdout or f"coverage command failed (exit {proc.returncode})"
    return True, "ok"


def _is_shard_file(path: Path, skip: Optional[Path]) -> bool:
    if not path.is_file() or (skip is not None and path.resolve() == skip):
        return False
    return path.name.startswith(".coverage.") or path.name.startswith("coverage.shard-")


def _coverage_shard_files(coverage_dir: Path, exclude: Optional[Path] = None) -> list[str]:
    skip = exclude.resolve() if exclude is not None else None
    return [str(p) for p in sorted(coverage_dir.iterdir()) if _is_shard_file(p, skip)]


def _finalize_coverage(
    python_exe: str,
    root: Path,
    coverage_dir: Path,
    env: dict[str, str],
    *,
    coverage_shard: Optional[Path] = None,
    json_out: Optional[Path] = None,
) -> tuple[bool, str]:
    target = coverage_shard or (coverage_dir / ".coverage")
    shards = _coverage_shard_files(coverage_dir, exclude=target)
    if not shards:
        return False, f"No coverage shards produced in {coverage_dir}"
    cmds: list[list[str]] = [[python_exe, "-m", "coverage", "combine", "--keep", f"--data-file={target}", *shards]]
    if coverage_shard is None:
        out_path = json_out or (coverage_dir / "coverage.json")
        cmds.append([python_exe, "-m", "coverage", "json", f"--data-file={target}", "-o", str(out_path)])
    ok, msg = _run_cov_cmds(python_exe, root, env, cmds)
    return ok, (str(target if coverage_shard is not None else (json_out or (coverage_dir / "coverage.json"))) if ok else msg)


def _format_progress(res: ModuleResult) -> str:
    tag = "ok" if res.returncode == 0 else f"FAIL (exit {res.returncode})"
    return f"[{res.duration_s:6.2f}s] {res.module} ({res.tests_ran} tests) ... {tag}"


def _run_one(
    python_exe: str,
    root: Path,
    module: str,
    env: dict[str, str],
    coverage_dir: Optional[Path],
    failfast: bool,
    stop_event: threading.Event,
    tmp_root: Optional[Path] = None,
) -> Optional[ModuleResult]:
    if failfast and stop_event.is_set():
        return None
    if tmp_root is not None:
        # A private TMPDIR per target: tests asserting "no leaked <prefix>-* dirs in gettempdir()" must
        # not observe the temp dirs of targets running concurrently in other workers.
        env = {**env, "TMPDIR": tempfile.mkdtemp(prefix="t-", dir=tmp_root)}
    res = run_module(python_exe, root, module, env, coverage_dir)
    if res.returncode != 0:
        stop_event.set()
    return res


def _run_pool(
    python_exe: str,
    root: Path,
    modules: list[str],
    env: dict[str, str],
    *,
    workers: int,
    coverage_dir: Optional[Path],
    failfast: bool,
    verbose: bool,
    tmp_root: Optional[Path] = None,
) -> list[ModuleResult]:
    stop_event = threading.Event()
    results: list[ModuleResult] = []
    with ThreadPoolExecutor(max_workers=min(workers, len(modules))) as pool:
        futures = [
            pool.submit(_run_one, python_exe, root, mod, env, coverage_dir, failfast, stop_event, tmp_root)
            for mod in modules
        ]
        for fut in as_completed(futures):
            res = fut.result()
            if res is not None:
                results.append(res)
                if verbose:
                    print(_format_progress(res), flush=True)
    return results


def _export_coverage_if_needed(
    python_exe: str,
    root: Path,
    coverage_dir: Optional[Path],
    env: dict[str, str],
    results: list[ModuleResult],
    *,
    coverage_shard: Optional[Path] = None,
) -> bool:
    if coverage_dir is None or any(r.returncode != 0 for r in results):
        return True
    cov_ok, cov_msg = _finalize_coverage(python_exe, root, coverage_dir, env, coverage_shard=coverage_shard)
    if not cov_ok:
        print(f"Coverage export failed: {cov_msg}", file=sys.stderr)
    return cov_ok


def run_suite(
    root: Path,
    modules: list[str],
    *,
    workers: int,
    python_exe: str = sys.executable,
    coverage_dir: Optional[Path] = None,
    coverage_shard: Optional[Path] = None,
    failfast: bool = False,
    verbose: bool = False,
) -> tuple[int, list[ModuleResult], float]:
    """Run ``modules`` in parallel and return ``(exit_code, results, wall_seconds)``."""
    if not modules:
        return 2, [], 0.0
    if workers < 1:
        raise ValueError("workers must be >= 1")
    if coverage_dir is not None:
        coverage_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="factonio-test-tmp-", ignore_cleanup_errors=True) as tmp_root:
        env = _build_env(root)
        results = _run_pool(
            python_exe, root, modules, env,
            workers=workers, coverage_dir=coverage_dir, failfast=failfast, verbose=verbose, tmp_root=Path(tmp_root),
        )
        cov_ok = _export_coverage_if_needed(
            python_exe, root, coverage_dir, env, results, coverage_shard=coverage_shard,
        )
    wall = round(time.monotonic() - started, 3)
    ok = cov_ok and all(r.returncode == 0 for r in results)
    return (0 if ok else 1), results, wall


def _print_summary(results: list[ModuleResult], wall_s: float, exit_code: int) -> None:
    failed = sorted((r for r in results if r.returncode != 0), key=lambda r: r.module)
    for res in failed:
        print(f"\n=== FAIL: {res.module} (exit {res.returncode}, {res.duration_s:.2f}s) ===", file=sys.stderr)
        print(res.output.rstrip(), file=sys.stderr)
    total_tests = sum(r.tests_ran for r in results)
    top_slow = sorted(results, key=lambda r: -r.duration_s)[:5]
    slow_str = ", ".join(f"{r.module.removeprefix('tests.')}={r.duration_s:.1f}s" for r in top_slow)
    print(f"\nRan {total_tests} tests across {len(results)} modules in {wall_s:.3f}s (slowest: {slow_str})")
    print("OK" if exit_code == 0 else f"FAILED ({len(failed)} module(s) failed)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Factonio unittest modules in parallel.")
    parser.add_argument("modules", nargs="*", help="Optional dotted test modules (default: all tests/test_*.py).")
    parser.add_argument("-j", "--workers", type=int, default=default_workers(), help="Parallel worker count.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent, help="Repository root.")
    parser.add_argument("--shard", type=str, default=None, help="Run 1-based shard I/N (e.g. 1/4).")
    parser.add_argument("--coverage-dir", type=Path, default=None, help="Directory for parallel coverage + coverage.json.")
    parser.add_argument("--coverage-shard", type=Path, default=None, help="Write combined shard .coverage here (skip JSON).")
    parser.add_argument("--combine-coverage-dir", type=Path, default=None, help="Combine shard files in DIR to JSON and exit.")
    parser.add_argument("--coverage-json", type=Path, default=None, help="Output JSON path for --combine-coverage-dir.")
    parser.add_argument("--failfast", action="store_true", help="Stop starting new modules after the first failure.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print each module as it finishes.")
    return parser


def _resolve_target_modules(args: argparse.Namespace) -> list[str]:
    shard = parse_shard(args.shard) if args.shard is not None else None
    modules = discover_modules(args.root, args.modules or None)
    targets, counts = expand_targets(args.root, modules)
    ordered = order_targets(targets, _module_sizes(args.root, modules), counts)
    return shard_modules(ordered, *shard) if shard is not None else ordered


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.combine_coverage_dir is not None:
        env = dict(os.environ)
        ok, msg = _finalize_coverage(sys.executable, args.root, args.combine_coverage_dir, env, json_out=args.coverage_json)
        if not ok:
            print(f"Coverage combine failed: {msg}", file=sys.stderr)
            return 1
        print(f"Combined coverage written to {msg}")
        return 0
    if args.workers < 1:
        print("--workers must be >= 1", file=sys.stderr)
        return 2
    try:
        modules = _resolve_target_modules(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not modules:
        print(f"No test modules found under {args.root / 'tests'}", file=sys.stderr)
        return 2
    with host_hook_lock_shared():
        if args.workers > 1 and len(modules) > 1:
            warm_npx_cache(args.root, dict(os.environ))
        code, results, wall = run_suite(
            args.root,
            modules,
            workers=args.workers,
            coverage_dir=args.coverage_dir,
            coverage_shard=args.coverage_shard,
            failfast=args.failfast,
            verbose=args.verbose,
        )
    _print_summary(results, wall, code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
