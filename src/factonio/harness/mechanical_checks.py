"""Mechanical Checks: the deterministic Repository checks plus a read-only, barrier-safe hidden scenario inventory."""

from __future__ import annotations

import inspect
import math
import os
import re
import stat
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..foundation.ports import EnvSession
from ..foundation.vocabulary import redact_holdout_text
from .approval import resolve_approval_key
from .check import check_harness
from .failure_log import collect_hook_runs, failed_hook_runs, with_full_streams
from .journey_acceptance import ACCEPTED_KEY, valid_acceptance
from .runtime_parts.fs_primitives import facade, make_tree_writable
from .runtime_parts.git_repo import resolve_repo
from .schema import (
    BAD_SCENARIO_ENTRIES_ERROR,
    DEFAULT_HOOK_TIMEOUT,
    is_ignored_scenario_dir,
    optional_unit_slug,
    resolve_unit_scenario_scope,
    sanitize_public_excerpt,
    validate_timeout,
)


MECHANICAL_CHECKS_MAX_ENTRIES = 200


def supported_kwargs(checker: Any, **wanted: Any) -> dict[str, Any]:
    """The ``wanted`` keyword arguments ``checker`` accepts (all of them with ``**kwargs``; none when it cannot be
    inspected), so fixed-signature `check_harness` doubles keep working unchanged."""
    try:
        params = list(inspect.signature(checker).parameters.values())
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return dict(wanted)
    names = {p.name for p in params}
    return {k: v for k, v in wanted.items() if k in names}


def parallel_hooks_kwargs(checker: Any) -> dict[str, Any]:
    """``{"parallel_hooks": True}`` when ``checker`` takes ``parallel_hooks`` (or ``**kwargs``), else ``{}``."""
    return supported_kwargs(checker, parallel_hooks=True)


def validate_scenario_dir(holdout_dir: Any) -> Path:
    """The resolved scenario directory; ``ValueError`` (never naming the path) unless it is a real directory."""
    if isinstance(holdout_dir, bool) or not isinstance(holdout_dir, (str, os.PathLike)) or not str(holdout_dir).strip():
        raise ValueError("run-mechanical-checks requires a non-empty scenario directory path")
    raw = Path(holdout_dir).expanduser()
    if raw.is_symlink() or not raw.is_dir():
        raise ValueError("the scenario directory must be an existing real directory (not a symlink or a file)")
    return raw.resolve()


def scenario_entry_kind(path: str) -> str:
    """``dir``, ``file`` (a regular file the OS lets us read, prose included) or ``bad``."""
    try:
        mode = os.lstat(path).st_mode
        if stat.S_ISDIR(mode):
            return "dir"
        if not stat.S_ISREG(mode):
            return "bad"
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            os.read(fd, 1)
        finally:
            os.close(fd)
    except OSError:
        return "bad"
    return "file"


def _listable_entry_kind(path: str) -> str:
    """`scenario_entry_kind`, except a directory that cannot be opened and listed (symlinks never followed) is ``bad``."""
    kind = scenario_entry_kind(path)
    if kind != "dir":
        return kind
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.listdir(fd)
        finally:
            os.close(fd)
    except OSError:
        return "bad"
    return "dir"


def _immediate_kinds(root: Path) -> Optional[dict[str, str]]:
    """`_listable_entry_kind` of every immediate entry of ``root`` (no symlink followed); ``None`` if unlistable."""
    try:
        names = os.listdir(root)
    except OSError:
        return None
    return {n: _listable_entry_kind(os.path.join(root, n)) for n in sorted(names)}


def _unit_dir(root: Path, scope: dict[str, Any]) -> dict[str, Any]:
    """``scoped_dir`` for a resolved scope; a unit directory resolving outside ``root`` fails closed."""
    if scope["mode"] in ("all", "flat"):
        return {**scope, "scoped_dir": root}
    candidate = (root / scope["subdir"]).resolve() if scope["mode"] == "unit" else None
    if candidate is not None and candidate.is_relative_to(root) and candidate != root:
        return {**scope, "scoped_dir": candidate}
    errors = scope["errors"] or [f"1 {BAD_SCENARIO_ENTRIES_ERROR}"]
    return {**scope, "mode": "missing" if scope["mode"] == "missing" else "bad", "subdir": None,
            "scoped_dir": None, "errors": errors}


def resolve_holdout_scope(holdout_dir: str | Path, *, unit: Optional[str] = None) -> dict[str, Any]:
    """``{root, scoped_dir, unit, mode, subdir, errors}`` for one run over ``holdout_dir`` (`resolve_unit_scenario_scope`).

    ``unit`` is validated before the disk is touched; only the immediate entries are inspected and no symlink is
    followed. ``scoped_dir`` is the directory to run (``root`` itself, or ``root/<unit>``), or ``None`` when the run
    must fail closed with the barrier-safe ``errors``. Read-only. ``ValueError`` on an invalid unit or directory.
    """
    clean = optional_unit_slug(unit)
    root = validate_scenario_dir(holdout_dir)
    if clean is None:
        return {"root": root, **_unit_dir(root, resolve_unit_scenario_scope(None, ()))}
    kinds = _immediate_kinds(root)
    bad = 1 if kinds is None else sum(1 for k in kinds.values() if k == "bad")
    kinds = kinds or {}
    scope = resolve_unit_scenario_scope(clean, [n for n, k in kinds.items() if k == "dir"],
                                        unit_entry_kind=kinds.get(clean), top_bad_count=bad)
    return {"root": root, **_unit_dir(root, scope)}


def walk_scenarios(top: Path) -> tuple[list[str], list[str]]:
    """Sorted relative POSIX paths of the regular files under ``top`` (no symlinks followed, at most
    `MECHANICAL_CHECKS_MAX_ENTRIES` entries) and barrier-safe errors for symlinks, special or unreadable entries."""
    files: list[str] = []
    errors: list[str] = []
    walk_errors: list[OSError] = []
    seen = 0
    for dirpath, dirnames, filenames in os.walk(top, onerror=walk_errors.append, followlinks=False):
        dirnames.sort()
        sub = os.path.relpath(dirpath, top).replace(os.sep, "/")
        prefix = "" if sub == "." else f"{sub}/"
        seen += len(dirnames) + len(filenames)
        if seen > MECHANICAL_CHECKS_MAX_ENTRIES:
            return files, [*errors, f"scenario directory exceeds {MECHANICAL_CHECKS_MAX_ENTRIES} entries"]
        kinds = {n: scenario_entry_kind(os.path.join(dirpath, n)) for n in [*dirnames, *filenames]}
        bad = sum(1 for kind in kinds.values() if kind == "bad")
        if bad:
            errors.append(f"{bad} {BAD_SCENARIO_ENTRIES_ERROR}")
        # `kinds` was checked first, so a symlink named like a cache directory still fails closed above.
        dirnames[:] = [d for d in dirnames if kinds[d] == "dir" and not is_ignored_scenario_dir(d)]
        files.extend(prefix + n for n in sorted(filenames) if kinds[n] == "file")
    if walk_errors:
        errors.append(f"{len(walk_errors)} scenario directory(ies) could not be listed")
    return sorted(files), errors


def classify_scenarios(top: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Read-only prose inventory: every scenario file as an opaque ``{"name": "scenario-NN", "executable": False}``
    (nothing is inspected beyond the directory listing and nothing is ever executed) plus barrier-safe walk errors."""
    files, errors = walk_scenarios(top)
    return [{"name": f"scenario-{idx:02d}", "executable": False} for idx, _ in enumerate(files, 1)], errors


def remove_temp_dir(tmp_dir: Path) -> bool:
    """Remove a temporary directory after restoring owner ``rwx`` on it and every real directory below it (a
    symlink or file put in its place is unlinked, never followed); True only when nothing is left."""
    try:
        if tmp_dir.is_symlink() or not tmp_dir.is_dir():
            os.unlink(tmp_dir)
        else:
            make_tree_writable(tmp_dir)
            facade().shutil.rmtree(tmp_dir)
    except OSError:
        pass
    return not os.path.lexists(tmp_dir)


def harness_flags(chk: dict[str, Any]) -> dict[str, bool]:
    formal = chk.get("formal_invariants") or {}
    in_sync = not chk.get("manifest_errors") and not any(
        formal.get(key) for key in ("stale_formal_specs", "dead_cover_globs", "unresolved_sync_commits", "errors"))
    return {
        "harness_valid": bool(chk.get("valid")),
        "doctor_ok": bool((chk.get("doctor") or {}).get("ok")),
        "hooks_ok": bool((chk.get("hook_results") or {}).get("ok")),
        "read_only_probes_ok": bool((chk.get("read_only_probes_results") or {}).get("ok")),
        "formal_specs_in_sync": bool(in_sync),
    }


def hook_evidence(chk: dict[str, Any], *, timings: bool = False, worktree_paths: Sequence[str] = (),
                  hidden: Sequence[str] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(required_hooks, hook_results)`` fast-path evidence from a `check_harness` result; with ``timings`` (the
    Mechanical Verification receipt) results also keep each hook's public ``kind`` and ``duration_s`` / ``timeout_s`` when known.
    A failing result also carries its barrier-safe `failing_hook_diagnostics` (sanitized with ``worktree_paths`` and
    ``hidden``), plus with ``timings`` its path-free ``host`` facts (`host_hook_lock`); a passing one is unchanged."""
    required = [{"name": h["name"], "kind": h["kind"], "optional": False} for h in (chk.get("hooks") or [])
                if isinstance(h, dict) and not h.get("optional", False) and h.get("name") and h.get("kind")]
    results = [{"name": r["name"], "ok": bool(r.get("ok")), **(_hook_timing(r) if timings else {}),
                **({} if r.get("ok") else {**failing_hook_diagnostics(r, worktree_paths, hidden),
                                            **({"host": dict(r["host"])} if timings and isinstance(r.get("host"), dict)
                                               else {})})}
               for r in ((chk.get("hook_results") or {}).get("results") or [])
               if isinstance(r, dict) and not r.get("optional", False) and r.get("name")]
    return required, results


MAX_REPORT_VIOLATIONS = 5


# A concrete diagnostic: a located `error` (mypy, gcc / clang, tsc pretty), a Rust or TypeScript error code, a Ruff
# concise or standalone rule line, or a pytest failing node / collection error. Ranked above any count or footer.
SPECIFIC_FAILURE_RE = re.compile(r"[^\s:]+(?::\d+)+:?\s+(?:-\s+)?(?:fatal\s+)?error\b|\berror(\[E\d+\]| TS\d+)"
                                 r"|^[^\s:]+:\d+:\d+: [A-Z]+\d+ |^[A-Z]{1,6}\d{3,4} (\[\*\] )?\S"
                                 r"|^(FAILED|ERROR) \S+(::|\.py\b)")
UNLOCATED_ERROR_RE = re.compile(r"^(?:fatal\s+)?error\b(?:\[[^\]]*\])?:\s*\S", re.IGNORECASE)
STRONG_FAILURE_RE = re.compile(r"--- FAIL:|\bFAILED\b|::error\b|\bpanic:|\bAssertionError\b|\berror(\[E\d+\]| TS\d+)"
                               r"|\(fail\)|^[✗✖×] ")
WEAK_FAILURE_RE = re.compile(r"\bFAIL\b|\berrors?\b|\bfail(ed|ures?)?\b", re.IGNORECASE)
ZERO_COUNT_RE = re.compile(r"\b0 (failed|failures?|errors?|fail)\b", re.IGNORECASE)


def _stream_lines(stream: Any) -> list[str]:
    """The stripped non-blank lines of one output stream, minus a leading ``...`` truncated partial line whenever
    another non-blank line remains."""
    text = str(stream or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[1:] if text.startswith("...") and len(lines) > 1 else lines


def first_output_line(res: Mapping[str, Any]) -> str:
    """The most relevant failure line of a hook result (raw: callers sanitize it), chosen bottom-up: the last
    `SPECIFIC_FAILURE_RE` diagnostic, else the last unlocated ``error:`` line, else the last strong failure marker
    line, else the last weak one ignoring zero counts, else the last non-blank line; each tier searches stderr before
    stdout, so a count or footer never displaces a concrete diagnostic. ``""`` when both streams are blank."""
    streams = [_stream_lines(res.get("stderr")), _stream_lines(res.get("stdout"))]
    tiers = (SPECIFIC_FAILURE_RE.search, UNLOCATED_ERROR_RE.search, STRONG_FAILURE_RE.search,
             lambda ln: WEAK_FAILURE_RE.search(ZERO_COUNT_RE.sub("", ln)), bool)
    for matches in tiers:
        for lines in streams:
            line = next((ln for ln in reversed(lines) if matches(ln)), "")
            if line:
                return line
    return ""


def failing_hook_diagnostics(result: Mapping[str, Any], worktree_paths: Sequence[str] = (),
                             hidden: Sequence[str] = ()) -> dict[str, Any]:
    """Barrier-safe diagnostics of one failing hook ``result``: ``exit_code`` (int or ``None``), ``timed_out``, the
    `sanitize_public_excerpt` of its `first_output_line` (``output_excerpt``, at most 200 chars) and, when it has a
    ``report``, its ``report_error_code`` and first `MAX_REPORT_VIOLATIONS` ``report_violations`` (each sanitized)."""
    def clean(text: Any) -> str:
        return sanitize_public_excerpt(str(text), worktree_paths=worktree_paths, hidden=hidden)

    code = result.get("exit_code")
    out: dict[str, Any] = {"exit_code": code if type(code) is int else None, "timed_out": result.get("timed_out") is True,
                           "output_excerpt": clean(first_output_line(result))}
    report = result.get("report")
    if isinstance(report, Mapping):
        error_code = report.get("error_code")
        violations = report.get("violations")
        out["report_error_code"] = None if error_code is None else clean(error_code)
        out["report_violations"] = [clean(v) for v in (violations if isinstance(violations, list) else [])
                                    [:MAX_REPORT_VIOLATIONS]]
    return out


def _one_decimal(value: Any) -> str:
    finite = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return f"{value:.1f}" if finite else "?"


def host_suffix(host: Any) -> str:
    """``; host: load 1m <start>→<end> on <cpus> CPUs, <lock> lock after <wait> s wait`` of a hook's ``host`` facts
    (`host_hook_lock`), ``""`` when it has none."""
    if not isinstance(host, Mapping):
        return ""
    load = host.get("load_1m")
    start, end = (load[0], load[-1]) if isinstance(load, list) and load else (None, None)
    cpus = host.get("cpus")
    lock = host.get("lock") if host.get("lock") in ("exclusive", "shared", "inherited") else "?"
    return (f"; host: load 1m {_one_decimal(start)}→{_one_decimal(end)} on "
            f"{cpus if type(cpus) is int else '?'} CPUs, {lock} lock after {_one_decimal(host.get('lock_wait_s'))} s wait")


def _hook_timing(result: dict[str, Any]) -> dict[str, Any]:
    """The public ``kind`` / ``duration_s`` / ``timeout_s`` of one hook result, each only when present."""
    return {k: result[k] for k in ("kind", "duration_s", "timeout_s") if result.get(k) is not None}


def optional_hook_evidence(chk: dict[str, Any]) -> list[dict[str, Any]]:
    """Timed ``{name, ok, kind, duration_s, timeout_s}`` of every executed optional hook (the Mechanical Verification receipt's
    ``optional_hook_results``): display-only, kept out of ``hook_results`` so they never gate or earn a fast path."""
    return [{"name": r["name"], "ok": bool(r.get("ok")), **_hook_timing(r)}
            for r in ((chk.get("hook_results") or {}).get("results") or [])
            if isinstance(r, dict) and r.get("optional") is True and r.get("name")]


def _path_spellings(path: Path) -> tuple[str, ...]:
    return tuple(dict.fromkeys([str(path), os.path.realpath(path)]))


def public_error(text: str, hidden: tuple[str, ...]) -> str:
    for secret in hidden:
        text = text.replace(secret, "[scenario-dir]")
    return redact_holdout_text(text)


def public_gate(gate: Mapping[str, Any], removed: Sequence[str], hidden: tuple[str, ...]) -> dict[str, Any]:
    """``gate`` (a `detect_harness_gate_loosening` result) as public ``{checked, loosened, findings}`` (fail closed:
    ``removed`` harness files or a non-``False`` ``loosened`` count as loosened), plus its scrubbed structured
    ``loosened_journeys`` only when there are some, so a journey-free result keeps its legacy bytes, and its owner
    `ACCEPTED_KEY` only while it is well formed and nothing outside the accepted journeys is loosened."""
    findings = [*removed, *(public_error(str(f), hidden) for f in gate.get("findings") or [])]
    out = {"checked": bool(gate.get("checked") or removed),
           "loosened": bool(removed) or gate.get("loosened") is not False, "findings": findings}
    journeys = [{k: public_error(str(e.get(k, "")), hidden) for k in ("hook", "journey", "reason")}
                for e in gate.get("loosened_journeys") or [] if isinstance(e, Mapping)]
    if not out["loosened"] and valid_acceptance(gate.get(ACCEPTED_KEY)):
        out[ACCEPTED_KEY] = dict(gate[ACCEPTED_KEY])
    return {**out, "loosened_journeys": journeys} if journeys else out


def _inventory(holdout_dir: Optional[str | Path], unit: Optional[str]
               ) -> tuple[Optional[list[dict[str, Any]]], tuple[str, ...]]:
    """``(holdout_scenarios, hidden)``: the read-only prose inventory, or ``None`` (unclassified, so Exploratory Checks are
    required) without a directory or when the unit scope or the walk fails. ``ValueError`` on an invalid directory."""
    if holdout_dir is None:
        return None, ()
    scope = resolve_holdout_scope(holdout_dir, unit=unit)
    top: Optional[Path] = scope["scoped_dir"]
    hidden = tuple(dict.fromkeys([str(scope["root"]), *([str(top)] if top else []),
                                  str(Path(holdout_dir).expanduser()), str(holdout_dir)]))
    if top is None:
        return None, hidden
    scenarios, errors = classify_scenarios(top)
    return (None if errors else scenarios), hidden


def run_mechanical_checks(
    repo_spec: str,
    *,
    holdout_dir: Optional[str | Path] = None,
    base_ref: Optional[str] = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
    unit: Optional[str] = None,
    runner_session: Optional[EnvSession] = None,
) -> dict[str, Any]:
    """Deterministic, zero-LLM Mechanical Checks: `check_harness` (schema, Doctor, every hook, read-only probes, formal specs,
    ``base_ref`` gate loosening). Nothing in ``holdout_dir`` is ever executed.

    The optional ``holdout_dir`` is only listed read-only (`resolve_holdout_scope` + `walk_scenarios`, scoped to
    ``holdout_dir/<unit>/`` by ``unit``) into opaque ``holdout_scenarios`` (``scenario-NN``, ``executable: false``);
    no directory, an unresolvable unit scope or a walk error leaves it ``None`` (unclassified), which always requires
    Behavior Check without failing the Repository checks. The result carries ``unit`` only when scoped.

    The receipt is barrier-safe: no path, file name or scenario prose reaches any field. ``mechanical_checks_result`` and
    ``holdout_scenarios`` / ``required_hooks`` / ``hook_results`` / ``formal_specs_in_sync`` are the
    `spawn_verification_pair(fast_path=...)` evidence. Without the owner's approval of the Repository's command
    digest nothing runs and the result fails. Repository commands run in ``runner_session`` (else ONE session of the
    manifest's runtime, opened by `check_harness` after approval); the scenario listing stays on the host.
    ``ValueError`` on an invalid timeout, unit or directory."""
    validate_timeout(timeout)
    clean_unit = optional_unit_slug(unit)
    target = resolve_repo(repo_spec)
    scenarios, hidden = _inventory(holdout_dir, clean_unit)
    with collect_hook_runs() as runs:  # each excerpt is selected from the complete output, never persisted here
        chk = check_harness(repo_spec, run_doctor=True, run_hooks=True, run_read_only_probes=True, base_ref=base_ref,
                            **supported_kwargs(check_harness, parallel_hooks=True,
                                               approval_key=resolve_approval_key(repo_spec),
                                               **({} if runner_session is None else {"runner_session": runner_session})))
    flags = harness_flags(chk)
    ok = all(flags.values())
    required_hooks, hook_results = hook_evidence(with_full_streams(chk, failed_hook_runs(runs, chk)),
                                                 worktree_paths=_path_spellings(target["path"]), hidden=hidden)
    gate = public_gate(chk.get("gate_loosening") or {}, (), hidden)
    return {
        "ok": ok,
        "ran": True,
        "repo": target["repo"],
        **{k: flags[k] for k in ("doctor_ok", "hooks_ok", "read_only_probes_ok", "formal_specs_in_sync")},
        "required_hooks": required_hooks,
        "hook_results": hook_results,
        "mechanical_checks_result": {"ran": True, "ok": ok, **flags},
        "holdout_scenarios": scenarios,
        "errors": [public_error(str(e), hidden) for e in chk.get("errors") or []],
        **({} if clean_unit is None else {"unit": clean_unit}),
        **({"gate_loosening": gate} if "loosened_journeys" in gate else {}),
    }
