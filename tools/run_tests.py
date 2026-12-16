#!/usr/bin/env python3
"""Parallel clean-room unittest runner for Factonio.

Pure stdlib (Python 3.12+). Runs each ``tests/test_*.py`` module in its own subprocess across a
bounded worker pool, scheduling the slowest targets first so wall-clock time approaches the
critical-path target instead of the serial sum. The oversized modules in ``_EXPAND_MODULES`` are
split into one ``tests.<mod>.<TestCase>`` target per class (via ``unittest.TestLoader`` in one
clean-room subprocess), falling back to the whole module whenever the split cannot be proven to
cover exactly the same tests; with ``--shard`` any such fallback is an error (exit 2) instead, so every
shard partitions the identical target list. ``--shard I/N`` balances the measured seconds of ``tools/test_durations.json``
over the N shards (greedy longest-first); refresh it from the CI shard logs' ``-v`` lines when they drift.

Always sets ``PYTHONDONTWRITEBYTECODE=1``, unsets ``HERMES_DELEGATED_CHILD_CONTEXT``, gives every
target a private ``TMPDIR`` (removed afterwards), and puts the checkout's ``src/`` directory on
``PYTHONPATH`` so ``import factonio`` resolves to ``src/factonio/`` from any git worktree or checkout
directory name without mutating the repository tree. Before a parallel multi-target run it installs the pinned ``npx``
packages once, serially, so concurrent workers never race a cold ``~/.npm/_npx`` install.

With ``--coverage-dir DIR``, every worker runs under ``coverage run --parallel-mode`` writing into
``DIR`` (outside the checkout), then combines the shards and exports ``DIR/coverage.json`` for
``tools/code_health_check.py``.

Discovery defaults to everyday tests. Use ``--full`` for load and subprocess journey probes;
explicit dotted modules, classes and methods always run as requested.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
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
from typing import Optional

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
    "tests.test_journey_dogfood",
    "tests.test_projection_store",
    "tests.test_mechanical_checks",
    "tests.test_mechanical_verify_gate",
    "tests.test_harness_gates_and_baselines",
    "tests.test_verify_harness",
    "tests.test_watchdog_metrics_api",
})

# Keep proposal, strict-bound, codec and restart checks in everyday discovery.
_FULL_ONLY = frozenset({
    "tests.test_journey_dogfood.TestColdSidebarSlowReads",
    "tests.test_journey_dogfood.TestColdSidebarProbe",
    "tests.test_journey_dogfood.TestHistorySidebarProbe",
    "tests.test_journey_dogfood.TestHistorySyntheticHomes",
    "tests.test_journey_dogfood.TestHistoryCalibrationScale",
    "tests.test_journey_dogfood.TestHistory1xScale",
    "tests.test_journey_dogfood.TestHistory2xScale",
    "tests.test_projection_store.TestStoreControls",
})

# Measured seconds per target (median of CI `-v` shard logs, under coverage on 4-core runners). Targets
# missing from it are estimated: a class target pro-rates its module's entry by test count, anything else
# weighs its file size at _BYTES_PER_SECOND (about the median CI ratio).
DURATIONS_FILE = Path(__file__).resolve().with_name("test_durations.json")
_BYTES_PER_SECOND = 3000
_EXPAND_TIMEOUT_S = 120

# Pinned packages tests run via `npx --yes`. Concurrent cold installs of one package race on the same
# ~/.npm/_npx/<hash> directory (npm ENOTEMPTY), so main() installs each once before workers start.
_NPX_PACKAGES: tuple[str, ...] = ("@informalsystems/quint@0.35.0", "jscpd@4.0.5")
_NPX_WARM_TIMEOUT_S = 600

# Runs inside the clean-room subprocess: argv = [out_json_path, json_module_list]. A module maps to
# its per-class targets, or to a reason string (run whole) when it defines load_tests, has no classes,
# fails to import/load, or its class counts do not sum to loadTestsFromModule's count.
_EXPAND_SCRIPT = """
import importlib, json, sys, unittest
loader = unittest.TestLoader()
def expand(name):
    mod = importlib.import_module(name)
    if callable(getattr(mod, "load_tests", None)):
        return "defines load_tests"
    full = loader.loadTestsFromModule(mod).countTestCases()
    seen, out = set(), []
    for attr in dir(mod):
        obj = getattr(mod, attr)
        if isinstance(obj, type) and issubclass(obj, unittest.TestCase) and obj not in seen:
            seen.add(obj)
            cnt = loader.loadTestsFromTestCase(obj).countTestCases()
            target = name + "." + attr
            if target == "tests.test_desktop_plugin.TestCaptureStaticTargets":
                # Only one method launches Chromium; preserve the static checks.
                out.extend([target + "." + method, 1] for method in loader.getTestCaseNames(obj))
            elif cnt > 0:
                out.append([target, cnt])
    if full <= 0 or not out:
        return "no tests in TestCase classes"
    if sum(c for _, c in out) != full:
        return f"class tests {sum(c for _, c in out)} != module tests {full}"
    return out
result = {}
for name in json.loads(sys.argv[2]):
    try:
        result[name] = expand(name)
    except Exception as exc:
        result[name] = f"{type(exc).__name__}: {exc}"[:300]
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


def shard_modules(targets: list[str], index: int, count: int, seconds: Optional[dict[str, float]] = None) -> list[str]:
    """Targets of 1-based shard ``index`` of ``count``: a greedy longest-first split by ``seconds``.

    Each target of heaviest-first ``targets`` goes to the shard with the least assigned seconds, ties
    broken by fewer targets, then the lower shard, so the split is deterministic and without weights
    (or with equal ones) reduces to round-robin. The shard keeps the input order.
    """
    weights = seconds or {}
    loads = [(0.0, 0)] * count
    selected: list[str] = []
    for target in targets:
        bucket = min(range(count), key=lambda b: (loads[b], b))
        loads[bucket] = (loads[bucket][0] + weights.get(target, 0.0), loads[bucket][1] + 1)
        if bucket == index - 1:
            selected.append(target)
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


def load_durations(path: Path = DURATIONS_FILE) -> dict[str, float]:
    """Read the ``{"seconds": {target: seconds}}`` timing table; raise ValueError on any malformed entry."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Unreadable test duration table {path}: {exc}") from exc
    table = raw.get("seconds") if isinstance(raw, dict) else None
    if not isinstance(table, dict):
        raise ValueError(f"Test duration table {path} needs a 'seconds' object")
    seconds: dict[str, float] = {}
    for name, secs in table.items():
        try:
            value = float(secs) if type(secs) in (int, float) else math.nan
        except OverflowError:
            value = math.nan
        if not (_MODULE_RE.fullmatch(name) and math.isfinite(value) and value >= 0):
            raise ValueError(f"Invalid test duration entry in {path}: {name!r}")
        seconds[name] = value
    return seconds


def estimate_seconds(
    targets: list[str], sizes: dict[str, int], test_counts: dict[str, int], table: dict[str, float],
) -> dict[str, float]:
    """Seconds per target: its ``table`` entry, else its module's entry (or file size at ``_BYTES_PER_SECOND``),
    pro-rated for a class target ``test_counts`` lists by its share of that module's listed tests."""
    totals: dict[str, int] = {}
    for target in dict.fromkeys(targets):
        if target in test_counts:
            module = target.rsplit(".", 1)[0]
            totals[module] = totals.get(module, 0) + test_counts[target]

    def seconds(target: str) -> float:
        if target in table:
            return table[target]
        module = target.rsplit(".", 1)[0] if target in test_counts else target
        whole = table.get(module, sizes.get(module, 0) / _BYTES_PER_SECOND)
        return whole * test_counts[target] / max(totals[module], 1) if target in test_counts else whole

    return {target: seconds(target) for target in targets}


def order_targets(targets: list[str], seconds: dict[str, float]) -> list[str]:
    """De-duplicated ``targets`` heaviest-first by ``seconds`` (missing: 0), ties broken on the name, so the
    order (and every ``--shard`` split) is deterministic."""
    return sorted(dict.fromkeys(targets), key=lambda t: (-seconds.get(t, 0.0), t))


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


def _load_expansion(root: Path, modules: list[str], python_exe: str) -> tuple[object, str]:
    """Run the TestLoader script once in a clean-room subprocess: ``(payload, "")``, or ``(None, reason)`` on failure."""
    with tempfile.TemporaryDirectory(prefix="factonio-test-expand-") as tmp:
        out_path = Path(tmp) / "expansion.json"
        try:
            proc = subprocess.run(
                [python_exe, "-c", _EXPAND_SCRIPT, str(out_path), json.dumps(modules)],
                cwd=str(root), env=_build_env(root), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_EXPAND_TIMEOUT_S, check=False,
            )
            if proc.returncode != 0:
                return None, f"loader exited {proc.returncode}"
            return json.loads(out_path.read_text(encoding="utf-8")), ""
        except subprocess.TimeoutExpired:
            return None, f"loader timed out after {_EXPAND_TIMEOUT_S}s"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return None, f"loader failed: {type(exc).__name__}"


def expand_targets(
    root: Path, modules: list[str], *, python_exe: str = sys.executable, strict: bool = False,
    split: Optional[frozenset[str]] = None,
) -> tuple[list[str], dict[str, int]]:
    """Split ``_EXPAND_MODULES`` members of ``modules`` into per-class targets.

    Returns ``(targets, test_counts)`` where ``test_counts`` maps each class target to its test count.
    Any module whose split cannot be proven exact stays a single module target (fail closed); with
    ``strict`` (shard mode) it raises ValueError naming the module and why instead, since another
    shard's run may have split it and the shards would then partition different lists.
    """
    split = _EXPAND_MODULES if split is None else split
    candidates = [m for m in modules if m in split]
    payload, load_error = _load_expansion(root, candidates, python_exe) if candidates else (None, "")
    targets: list[str] = []
    counts: dict[str, int] = {}
    for module in modules:
        expansion = _parse_expansion(payload, module) if module in split else None
        if expansion is None:
            if strict and module in split:
                raw = payload.get(module) if isinstance(payload, dict) else None
                why = load_error or (raw if isinstance(raw, str) else "malformed loader output")
                raise ValueError(f"--shard: cannot split {module} into class targets ({why}); "
                                 "refusing to shard a target list other shards may not share")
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
    parser.add_argument("modules", nargs="*", help="Dotted unittest targets (default: everyday discovery).")
    parser.add_argument("--full", action="store_true", help="Include load and subprocess journey probes.")
    parser.add_argument("-j", "--workers", type=int, default=default_workers(), help="Parallel worker count.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent, help="Repository root.")
    parser.add_argument("--affected-base", metavar="REF", help="Skip disjoint browser/backend probes since the merge "
                        "base with REF (everyday discovery only; unknown changes run all everyday tests).")
    parser.add_argument("--shard", type=str, default=None, help="Run 1-based shard I/N (e.g. 1/4).")
    parser.add_argument("--coverage-dir", type=Path, default=None, help="Directory for parallel coverage + coverage.json.")
    parser.add_argument("--coverage-shard", type=Path, default=None, help="Write combined shard .coverage here (skip JSON).")
    parser.add_argument("--combine-coverage-dir", type=Path, default=None, help="Combine shard files in DIR to JSON and exit.")
    parser.add_argument("--coverage-json", type=Path, default=None, help="Output JSON path for --combine-coverage-dir.")
    parser.add_argument("--failfast", action="store_true", help="Stop starting new modules after the first failure.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print each module as it finishes.")
    return parser


def _changed_paths(root: Path, base: str) -> list[str]:
    """Include local changes and untracked files. Missing history must never narrow a run."""
    if not base or base.startswith("-"):
        return []
    paths: list[str] = []
    for cmd in (["diff", "--name-only", "--no-renames", "-z", "--merge-base", base, "--"],
                ["ls-files", "--others", "--exclude-standard", "-z"]):
        try:
            out = subprocess.run(["git", *cmd], cwd=root, capture_output=True, check=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return []
        paths.extend(os.fsdecode(path) for path in out.stdout.split(b"\0") if path)
    return paths


_BROWSER_TESTS = frozenset({
    "tests.test_cli_and_tools.TestRailHeaderLayoutInChromium",
    "tests.test_cli_and_tools.TestKeyboardFocusInChromium",
    "tests.test_cli_and_tools.TestRailOneColumnGeometryInChromium",
    "tests.test_cli_and_tools.TestRailClocksAndGateEvidenceInChromium",
    "tests.test_desktop_plugin.TestCaptureStaticTargets.test_intervention_scenes_render_their_cards_with_an_empty_qa_overflow_in_chromium",
})
_BACKEND_TESTS = frozenset({"tests.test_v2_unit_rail.TestRailBackendProbe"})


def _unaffected(paths: list[str]) -> frozenset[str]:
    # Chromium uses fixture responses, not the Python domain. The backend probe never loads the bundle.
    skip = _BROWSER_TESTS | _BACKEND_TESTS
    for path in paths:
        if ".." in path.split("/"):
            return frozenset()
        if path == "README.md" or (path.startswith("docs/") and path.endswith(".md")):
            continue
        if path.startswith("src/factonio/") and path.endswith(".py"):
            skip -= _BACKEND_TESTS
        elif path == "desktop/plugin.js" or path.startswith("src/desktop/"):
            skip -= _BROWSER_TESTS
        else:
            return frozenset()
    return skip if paths else frozenset()


def _affected_targets(root: Path, targets: list[str], base: str) -> list[str]:
    skip = _unaffected(_changed_paths(root, base))
    if not skip:
        return targets
    split = frozenset(".".join(t.split(".")[:2]) for t in skip)
    expanded, _ = expand_targets(root, targets, split=split)
    return [t for t in expanded if t not in skip]


def _resolve_target_modules(args: argparse.Namespace) -> list[str]:
    shard = parse_shard(args.shard) if args.shard is not None else None
    modules = discover_modules(args.root, args.modules or None)
    targets, counts = expand_targets(args.root, modules, strict=shard is not None)
    seconds = estimate_seconds(targets, _module_sizes(args.root, modules), counts, load_durations(DURATIONS_FILE))
    everyday = not args.modules and not args.full
    if everyday:
        targets = [target for target in targets if target not in _FULL_ONLY]
    ordered = order_targets(targets, seconds)
    selected = shard_modules(ordered, *shard, seconds) if shard is not None else ordered
    # Filter *after* sharding so a missing base or failed optional split never moves tests between shards.
    if everyday and args.affected_base:
        return _affected_targets(args.root, selected, args.affected_base)
    return selected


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
