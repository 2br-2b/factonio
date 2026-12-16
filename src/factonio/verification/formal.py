"""Pure-core formal verification contracts.

Zero I/O and deterministic: the polyglot JSONL boundary trace schema (`parse_and_validate_trace`), the declarative
trace config (`validate_trace_config`), Quint trace-replay generation (`quint_literal`,
`generate_quint_trace_replay`, `quint_argv`), the formal drift maintenance classifier (`classify_formal_drift`) and
the earned fast-path / fail-closed escalation evaluator (`evaluate_verification_fast_path`), and the Mechanical Verification
Mechanical Verification contracts (`evaluate_ci_pre_gate`, `build_mechanical_verify_evidence`,
`validate_mechanical_verify_receipt`, `derive_fast_path_from_receipt`). The shells
(`tools/formal_trace_check.py`, `harness/`, `orchestrator.py`) run Quint and stamp cards; they hold no rules.

This module keeps every rule that reads `foundation.vocabulary` and is the facade of `formal_parts/` (`contracts`: the
stdlib-only trace, drift, scoping and receipt-field helpers), re-exporting every public name it defines.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional, Sequence

from ..foundation.vocabulary import (
    CHECKOUT_ROOT_KINDS, GATE_VERIFY_ON_CI_POLICIES, HOOK_KINDS, MECHANICAL_VERIFY_STATUSES, QUINT_BACKEND,
    QUINT_PACKAGE, RIGOR_LEVELS, duration_or_none as _duration_or_none, timeout_or_none as _timeout_or_none,
    FAILURE_LOG_UNAVAILABLE, contains_holdout_reference, is_public_hook_name, is_utf8_text,
    mechanical_check_failed_flags, scrub_public,
)
from .formal_parts.contracts import (
    bad_timing as _bad_timing, blackbox_reasons as _blackbox_reasons, canonical_changed_file, canonical_qnt_path,
    changed_file_reasons as _file_reasons, check_list, check_value, choice as _choice, ci_counts as _ci_counts,
    ci_gate_reasons as _ci_gate_reasons, ci_head_reasons, classify_formal_drift as classify_formal_drift,
    DEFAULT_MAX_SAMPLES, DEFAULT_MAX_STEPS, DEFAULT_SEED, DEFAULT_TRACE_ID as DEFAULT_TRACE_ID,
    duplicate_names as _duplicate_names, error_list_reasons as _error_list_reasons,
    failed_sub_checks_reasons as _failed_sub_checks_reasons, FAST_PATH_RUNG_KINDS,
    FORMAL_DRIFT_CLASSES as FORMAL_DRIFT_CLASSES, formal_reasons as _formal_reasons, full_sha as _full_sha,
    generate_quint_trace_replay as generate_quint_trace_replay, glob_match as glob_match,
    has_control_chars as _has_control_chars, high_risk_categories as high_risk_categories,
    HIGH_RISK_EXCLUDES as HIGH_RISK_EXCLUDES, HIGH_RISK_PATTERNS as HIGH_RISK_PATTERNS,
    HOOK_DIAGNOSTICS as _HOOK_DIAGNOSTICS, is_identifier,
    LEGACY_MECHANICAL_CHECKS_FLAGS as _LEGACY_MECHANICAL_CHECKS_FLAGS, list_or_empty as _list_or_empty,
    mapping as _mapping, MECHANICAL_CHECKS_FLAGS, mechanical_checks_key as _mechanical_checks_key,
    MECHANICAL_VERIFY_SCHEMA_VERSION, MECHANICAL_VERIFY_TARGET_MODES, nonempty_str as _nonempty_str,
    nonneg_count as _count, norm_gate_loosening as _norm_gate_loosening, opaque_scenarios as _opaque_scenarios,
    parse_and_validate_trace as parse_and_validate_trace, probe_flag_ok as _probe_flag_ok, project as _project,
    quint_literal as quint_literal, QUINT_RESERVED, receipt_ci_errors as _receipt_ci_errors,
    receipt_mechanical_checks as _receipt_mechanical_checks, receipt_target_errors as _receipt_target_errors,
    str_list as _str_list, strict_bool as _strict_bool, sub_status_reasons as _sub_status_reasons,
    TIMED_SUB_GATES as _TIMED_SUB_GATES, TRACE_CONFIG_KEYS as TRACE_CONFIG_KEYS,
    TRACE_MAX_LINE_BYTES as TRACE_MAX_LINE_BYTES, TRACE_MAX_RECORDS as TRACE_MAX_RECORDS,
    TRACE_RECORD_KEYS as TRACE_RECORD_KEYS, TRACE_REQUIRED_KEYS as TRACE_REQUIRED_KEYS,
    TRACE_SCHEMA_VERSION as TRACE_SCHEMA_VERSION, validate_trace_config as validate_trace_config,
    VERIFICATION_MODES as VERIFICATION_MODES,
)

# Test-visible private aliases of names the parts define publicly.
_QUINT_RESERVED = QUINT_RESERVED
_canonical_changed_file = canonical_changed_file
_canonical_qnt_path = canonical_qnt_path
_check_list = check_list
_check_value = check_value
_ci_head_reasons = ci_head_reasons


# ---------------------------------------------------------------------------
# Quint argv
# ---------------------------------------------------------------------------

QUINT_NPX_ARGV: tuple[str, ...] = ("npx", "--yes", QUINT_PACKAGE)


def quint_argv(subcommand: str, target: str, *, invariants: Sequence[str] = (), max_samples: int = DEFAULT_MAX_SAMPLES,
               max_steps: int = DEFAULT_MAX_STEPS, seed: int = DEFAULT_SEED) -> list[str]:
    """The pinned `npx --yes @informalsystems/quint@0.35.0` argv (``--backend typescript``: no Java, no download)."""
    base = [*QUINT_NPX_ARGV, subcommand]
    if subcommand in ("parse", "typecheck"):
        return [*base, target]
    if subcommand == "run":
        if not invariants or not all(is_identifier(i) for i in invariants):
            raise ValueError("quint run needs at least one identifier invariant")
        return [*base, "--backend", QUINT_BACKEND, "--max-samples", str(max_samples), "--max-steps",
                str(max_steps), "--seed", str(seed), "--invariant", " and ".join(invariants), target]
    if subcommand == "test":
        return [*base, "--backend", QUINT_BACKEND, "--seed", "1", target]
    raise ValueError(f"unsupported quint subcommand {subcommand!r}")


# ---------------------------------------------------------------------------
# Earned fast path & fail-closed escalation
# ---------------------------------------------------------------------------

def _valid_required_hook(hook: Any) -> bool:
    return (isinstance(hook, Mapping) and is_public_hook_name(hook.get("name")) and hook.get("kind") in HOOK_KINDS
            and isinstance(hook.get("optional", False), bool))


def _valid_hook_result(result: Any) -> bool:
    """A public, path-free ``name``, a bool ``ok``, when ``kind`` is given a known hook kind, and every present
    failing-hook diagnostic well typed."""
    return (isinstance(result, Mapping) and is_public_hook_name(result.get("name"))
            and isinstance(result.get("ok"), bool) and ("kind" not in result or result["kind"] in HOOK_KINDS)
            and all(valid(result[k]) for k, valid in _HOOK_DIAGNOSTICS.items() if k in result))


def _hook_evidence_reasons(required_hooks: Any, hook_results: Any) -> list[str]:
    """Fail closed on malformed, duplicate or contradictory hook evidence: a failing result is never outvoted."""
    if not isinstance(required_hooks, (list, tuple)) or not isinstance(hook_results, (list, tuple)):
        return ["required_hooks and hook_results must be lists"]
    reasons = []
    if not all(_valid_required_hook(h) for h in required_hooks):
        reasons.append("malformed required hook entry (needs a canonical `name`, a known `kind` and a bool "
                       "`optional`)")
    if not all(_valid_hook_result(r) for r in hook_results):
        reasons.append("malformed hook result entry (needs a canonical `name` and a bool `ok`)")
    if reasons:
        return reasons
    for label, entries in (("required hook", required_hooks), ("hook result", hook_results)):
        dups = _duplicate_names(entries)
        if dups:
            reasons.append(f"duplicate {label} name(s): {', '.join(dups)}")
    failed = sorted({r["name"] for r in hook_results if r["ok"] is False})
    if failed:
        reasons.append(f"{len(failed)} hook result(s) failed: {', '.join(failed)}")
    return reasons


def _hook_reasons(required_hooks: Sequence[Mapping[str, Any]],
                  hook_results: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    reasons = _hook_evidence_reasons(required_hooks, hook_results)
    if reasons:
        return reasons, []
    passed = {r["name"] for r in hook_results if r["ok"] is True}
    required = [h for h in required_hooks if h.get("optional", False) is False]
    failing = sorted(h["name"] for h in required if h["name"] not in passed)
    rungs = sorted({h["kind"] for h in required if h["name"] in passed})
    if failing:
        reasons.append(f"{len(failing)} required hook(s) without a passing result: {', '.join(failing)}")
    if "architecture" not in rungs:
        reasons.append("no passing required `architecture` hook")
    if not FAST_PATH_RUNG_KINDS & set(rungs):
        reasons.append("no passing required property_test / mutation / formal_spec hook")
    return reasons, rungs


def _mechanical_checks_reasons(mechanical_checks_result: Optional[Mapping[str, Any]]) -> list[str]:
    """Mechanical Checks earn the fast path only when EVERY canonical `MECHANICAL_CHECKS_FLAGS` flag is present and
    exactly ``True`` (a missing flag fails closed, listed as failed) and no other sub-check failed."""
    if not isinstance(mechanical_checks_result, Mapping):
        return ["Mechanical Checks have not run"]
    if mechanical_checks_result.get("ran") is not True or mechanical_checks_result.get("ok") is not True:
        return ["Mechanical Checks did not run cleanly"]
    failing = sorted({*mechanical_check_failed_flags(mechanical_checks_result),
                      *(str(k) for k, v in mechanical_checks_result.items() if v is False or v is None),
                      *(k for k in MECHANICAL_CHECKS_FLAGS if mechanical_checks_result.get(k) is not True)})
    return [f"Mechanical Checks sub-check(s) failed: {', '.join(failing)}"] if failing else []


def _gate_reasons(enabled: Any, rigor: Any, has_ui: Any, formal_specs_in_sync: Any) -> list[str]:
    reasons = []
    if enabled is not True:
        reasons.append("fast path is not enabled")
    if rigor not in RIGOR_LEVELS:
        reasons.append(f"unknown rigor {rigor!r} requires full verification")
    elif rigor != "standard":
        reasons.append(f"rigor {rigor!r} requires full verification")
    if has_ui is not False:
        reasons.append("UI change requires full verification")
    if formal_specs_in_sync is not True:
        reasons.append("formal_spec hooks are stale or unchecked")
    return reasons


def evaluate_verification_fast_path(
    *,
    enabled: bool = False,
    rigor: str = "standard",
    changed_files: Sequence[str] = (),
    pure_core_globs: Sequence[str] = (),
    required_hooks: Sequence[Mapping[str, Any]] = (),
    hook_results: Sequence[Mapping[str, Any]] = (),
    mechanical_checks_result: Optional[Mapping[str, Any]] = None,
    holdout_scenarios: Optional[Sequence[Mapping[str, Any]]] = None,
    has_ui: bool = False,
    formal_specs_in_sync: bool = True,
) -> dict[str, Any]:
    """Earned fast path: `verify-diff` runs ``fast_path`` (Gate-Integrity + Intent) only when no escalation
    reason applies; Mechanical Checks always run and Exploratory Checks are skipped only when neither the Diff nor the
    Black-Box side escalates. Every unknown or malformed input escalates (fail closed)."""
    diff_reasons = _gate_reasons(enabled, rigor, has_ui, formal_specs_in_sync)
    file_reasons, files = _file_reasons(changed_files, pure_core_globs)
    hook_reasons, rungs = _hook_reasons(required_hooks, hook_results)
    diff_reasons += file_reasons + hook_reasons + _mechanical_checks_reasons(mechanical_checks_result)
    bb_reasons = _blackbox_reasons(holdout_scenarios)
    return {
        "fast_path_enabled": enabled is True,
        "diff_mode": "full" if diff_reasons else "fast_path",
        "mechanical_checks_required": True,
        "exploratory_checks_required": bool(diff_reasons or bb_reasons),
        "diff_escalation_reasons": diff_reasons,
        "blackbox_escalation_reasons": bb_reasons,
        "covered_pure_core_files": files["covered"],
        "uncovered_files": files["uncovered"],
        "high_risk_files": files["high_risk"],
        "active_rungs": rungs,
    }


# ---------------------------------------------------------------------------
# Mechanical Verification: CI pre-gate, barrier-safe receipt, validation, earned fast path
# ---------------------------------------------------------------------------

def ci_pre_gate_required(*, policy: str, rigor: str, target_mode: str) -> bool:
    """Whether green remote CI is required before AI Verification; ``ValueError`` on an unknown input (fail closed)."""
    _choice(policy, GATE_VERIFY_ON_CI_POLICIES, "gate_verify_on_ci")
    _choice(rigor, RIGOR_LEVELS, "rigor")
    _choice(target_mode, MECHANICAL_VERIFY_TARGET_MODES, "target_mode")
    return target_mode == "pr" and (policy == "always" or (policy == "auto" and rigor == "high"))


def evaluate_ci_pre_gate(*, policy: str, rigor: str, target_mode: str,
                         pr_gate_result: Optional[Mapping[str, Any]] = None,
                         expected_head_sha: Optional[str] = None) -> dict[str, Any]:
    """Remote GitHub CI pre-gate before AI Verification (``gate_verify_on_ci``).

    Local targets, ``never``, and ``auto`` + ``standard`` are ``skipped`` (``ok``). ``always`` and ``auto`` + ``high``
    on a PR require a ``factonio_pr_gate`` result for the exact head: a query failure, SHA mismatch, truncated
    contexts, failed check or failing rollup is ``fail``; pending checks, running review automation or a pending
    rollup is ``pending``; otherwise ``pass``. ``ValueError`` on an unknown policy, rigor or target mode.
    """
    required = ci_pre_gate_required(policy=policy, rigor=rigor, target_mode=target_mode)
    fail, waiting = _ci_gate_reasons(pr_gate_result, expected_head_sha) if required else ([], [])
    status = "skipped" if not required else "fail" if fail else "pending" if waiting else "pass"
    return {"policy": policy, "required": required, "status": status, "ok": status in ("pass", "skipped"),
            **_ci_counts(pr_gate_result), "reasons": fail + waiting}


def _status_or(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and value in MECHANICAL_VERIFY_STATUSES else fallback


def _norm_mechanical_checks(raw: Any) -> dict[str, Any]:
    """Canonical Mechanical Checks projection. Failing sub-checks outside `MECHANICAL_CHECKS_FLAGS` (e.g. legacy ``scripts_ok`` /
    ``repo_clean`` or custom ``*_ok`` flags) are judged on the RAW input and kept in ``failed_sub_checks`` so
    projection never drops them. A historical receipt's ``cqs_ok`` feeds ``read_only_probes_ok`` via `_probe_flag_ok`."""
    src = _mapping(raw)
    flags = {k: _strict_bool(src.get(k)) for k in MECHANICAL_CHECKS_FLAGS}
    flags["read_only_probes_ok"] = _probe_flag_ok(src)
    extra = [k for k in mechanical_check_failed_flags(src) if k not in MECHANICAL_CHECKS_FLAGS]
    status = "fail" if extra else _status_or(src.get("status"), "pass" if all(flags.values()) else "fail")
    return {"status": status, **flags, "failed_sub_checks": extra}


def _norm_formal_spec(raw: Any) -> dict[str, Any]:
    src = _mapping(raw)
    return {"status": _status_or(src.get("status"), "skipped" if raw is None else "fail"),
            "in_sync": _strict_bool(src.get("in_sync")), "checked": _strict_bool(src.get("checked")),
            "hook_count": _count(src.get("hook_count")), "stale_count": _count(src.get("stale_count")),
            "errors": _str_list(src.get("errors"))}


def _norm_ci_gate(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("ci_gate must be an evaluate_ci_pre_gate result object")
    policy = raw.get("policy")
    return {"policy": policy if isinstance(policy, str) and policy in GATE_VERIFY_ON_CI_POLICIES else None,
            "required": _strict_bool(raw.get("required")), "status": _status_or(raw.get("status"), "fail"),
            "ok": _strict_bool(raw.get("ok")),
            **{k: _count(raw.get(k)) for k in ("checks_passed", "checks_failed", "checks_pending")},
            "reasons": _str_list(raw.get("reasons"))}


def _public_named(entry: Any) -> Any:
    """A hook entry whose ``name`` is not a public hook name (a path, control character or unpaired surrogate) has
    it nulled, so the path never reaches the Decision Trail and the entry stays malformed (fail closed)."""
    if isinstance(entry, Mapping) and "name" in entry and not is_public_hook_name(entry["name"]):
        return {**entry, "name": None}
    return entry


def _with_duration(entry: dict[str, Any], raw: Any) -> dict[str, Any]:
    """``entry`` plus the raw mapping's valid ``duration_s``; an absent or invalid duration is omitted."""
    duration = _duration_or_none(_mapping(raw).get("duration_s"))
    return entry if duration is None else {**entry, "duration_s": duration}


def _timed_hook_result(src: Any, diagnostics: bool) -> Any:
    """One hook result kept to ``name`` / ``kind`` / ``ok`` plus valid timings and, with ``diagnostics`` on a failing
    (``ok is False``) result, its well-typed failing-hook diagnostics; a non-mapping becomes ``None``."""
    if not isinstance(src, Mapping):
        return None
    entry = _with_duration({k: src[k] for k in ("name", "kind", "ok") if k in src}, src)
    timeout = _timeout_or_none(src.get("timeout_s"))
    entry = entry if timeout is None else {**entry, "timeout_s": timeout}
    if diagnostics and src.get("ok") is False:
        entry.update((k, src[k]) for k, valid in _HOOK_DIAGNOSTICS.items() if k in src and valid(src[k]))
    return entry


def _timed_hook_results(hook_results: Any, diagnostics: bool = False) -> list[Any]:
    """Each `_timed_hook_result`; ``diagnostics`` only for required ``hook_results`` (optional hooks never carry them)."""
    if not isinstance(hook_results, (list, tuple)):
        return []
    return [_timed_hook_result(e, diagnostics) for e in hook_results]


def _timing_errors(receipt: Mapping[str, Any]) -> list[str]:
    """Optional timing keys may be absent (legacy receipts) but, when present, must be well typed."""
    hook_holders = [(f"{key}[{i}]", h) for key in ("hook_results", "optional_hook_results")
                    for i, h in enumerate(_list_or_empty(receipt.get(key)))]
    sub_gates = (_mechanical_checks_key(receipt), *_TIMED_SUB_GATES)
    holders = [("receipt", receipt), *((k, receipt.get(k)) for k in sub_gates), *hook_holders]
    errors = [f"{label} duration_s must be a finite non-negative number"
              for label, holder in holders if _bad_timing(holder, "duration_s", _duration_or_none)]
    return errors + [f"{label} timeout_s must be a positive integer"
                     for label, holder in hook_holders if _bad_timing(holder, "timeout_s", _timeout_or_none)]


_FAILURE_LOG_REF_RE = re.compile(r"[0-9a-f]{32}")


def is_failure_log_ref(value: Any) -> bool:
    """Whether ``value`` is a well-formed ``failure_log_ref``: 32 lowercase hex characters (an opaque private
    failure log name, never a path) or `FAILURE_LOG_UNAVAILABLE`."""
    return type(value) is str and (value == FAILURE_LOG_UNAVAILABLE or _FAILURE_LOG_REF_RE.fullmatch(value) is not None)


def _checkout_root_errors(receipt: Mapping[str, Any]) -> list[str]:
    """Absent ``checkout_root`` (legacy receipts) is fine; present, it must be one of `CHECKOUT_ROOT_KINDS`."""
    if "checkout_root" not in receipt:
        return []
    if receipt["checkout_root"] in CHECKOUT_ROOT_KINDS:
        return []
    return [f"receipt checkout_root must be one of {', '.join(CHECKOUT_ROOT_KINDS)}"]


def _optional_hook_errors(receipt: Mapping[str, Any]) -> list[str]:
    """Absent ``optional_hook_results`` (legacy receipts) is fine; present, it must be a list of hook results."""
    raw = receipt.get("optional_hook_results", [])
    ok = isinstance(raw, list) and all(_valid_hook_result(r) for r in raw)
    return [] if ok else ["optional_hook_results must be a list of hook results (canonical `name`, bool `ok`)"]


def _hook_entry_errors(receipt: Mapping[str, Any]) -> list[str]:
    """``required_hooks`` / ``hook_results`` must be lists of well-formed entries: a public, path-free ``name``
    (never a filesystem path) and a known ``kind``."""
    errors = []
    for key, valid in (("required_hooks", _valid_required_hook), ("hook_results", _valid_hook_result)):
        raw = receipt.get(key)
        if not isinstance(raw, list) or not all(valid(e) for e in raw):
            errors.append(f"{key} must be a list of hook entries with a public, path-free `name` and a known `kind`")
    return errors


def _clean_str(value: Any) -> bool:
    """A non-blank UTF-8 string with no control characters (NUL, escapes, line breaks) or unpaired surrogates."""
    return _nonempty_str(value) and is_utf8_text(value) and not _has_control_chars(value)


def _receipt_target(target_mode: Any, pr_number: Any, branch: Any, base_branch: Any) -> dict[str, Any]:
    mode = _choice(target_mode, MECHANICAL_VERIFY_TARGET_MODES, "target_mode")
    if mode == "pr" and (type(pr_number) is not int or pr_number < 1):
        raise ValueError(f"a pr target needs a positive integer pr_number; got {pr_number!r}")
    if mode == "local" and not (_clean_str(branch) and _clean_str(base_branch)):
        raise ValueError("a local target needs a clean non-empty branch and base_branch")
    for label, value in (("branch", branch), ("base_branch", base_branch)):
        if value is not None and not _clean_str(value):
            raise ValueError(f"{label} must be a clean non-empty string when given; got {value!r}")
    return {"target_mode": mode, "pr_number": pr_number if mode == "pr" else None, "branch": branch,
            "base_branch": base_branch}


def _receipt_identity(repo: Any, head_sha: Any, base_ref: Any) -> dict[str, Any]:
    if not _clean_str(repo):
        raise ValueError(f"repo must be a clean non-empty string; got {repo!r}")
    sha = _full_sha(head_sha)
    if sha is None:
        raise ValueError(f"head_sha must be a full 40- or 64-character hex commit SHA; got {head_sha!r}")
    if base_ref is not None and not _clean_str(base_ref):
        raise ValueError(f"base_ref must be a clean non-empty string when given; got {base_ref!r}")
    return {"repo": repo, "head_sha": sha, "base_ref": base_ref}


def _mechanical_checks_flag_failures(local: Mapping[str, Any], harness_present: Any) -> set[str]:
    """A harnessed repo needs EVERY canonical flag present and exactly ``True`` (absent counts as failed) plus no
    other failing Mechanical Checks flag. Without a harness only ``ok`` must not be ``False`` and a historical receipt's legacy
    ``scripts_ok`` / ``repo_clean`` / ``cqs_ok`` must be ``True`` when present."""
    if harness_present is True:
        missing = {k for k in MECHANICAL_CHECKS_FLAGS if k != "read_only_probes_ok" and local.get(k) is not True}
        if not _probe_flag_ok(local):
            missing.add("read_only_probes_ok")
        return missing | set(mechanical_check_failed_flags(local))
    flags = {k for k in _LEGACY_MECHANICAL_CHECKS_FLAGS if k in local and local[k] is not True}
    if local.get("ok") is False:
        flags.add("ok")
    return flags


def _mechanical_checks_receipt_reasons(local: Mapping[str, Any], harness_present: Any) -> list[str]:
    status = local.get("status")
    fail = [] if status in ("pass", "skipped") else [f"local Mechanical Checks status is {status!r}"]
    if not isinstance(harness_present, bool):
        fail.append("harness_present must be a boolean")
    if harness_present is True and status == "skipped":
        fail.append("local Mechanical Checks were skipped on a harnessed repository")
    flags = _mechanical_checks_flag_failures(local, harness_present)
    if flags:
        fail.append(f"local Mechanical Checks sub-check(s) failed: {', '.join(sorted(flags))}")
    return fail + _failed_sub_checks_reasons(local)


def mechanical_verify_blocking_reasons(receipt: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """``(fail_reasons, pending_reasons)`` of a Mechanical Verification receipt; both empty means it passes.

    A failing or pending remote CI pre-gate short-circuits the local checks (Mechanical Checks never ran). Otherwise
    Mechanical Checks, the formal spec, gate loosening and the public error list (plus a historical receipt's legacy
    ``scenario_symptom_errors``) must all be clean.
    """
    ci = _mapping(receipt.get("ci_gate"))
    fail, waiting = _sub_status_reasons(ci, "remote CI pre-gate")
    if not fail and not waiting and ci.get("ok") is not True:
        fail.append("remote CI pre-gate is not ok")
    if fail or waiting:
        return fail, waiting
    formal_fail, waiting = _formal_reasons(_mapping(receipt.get("formal_spec")))
    local = _mapping(_receipt_mechanical_checks(receipt))
    fail = _mechanical_checks_receipt_reasons(local, receipt.get("harness_present")) + formal_fail
    if _mapping(receipt.get("gate_loosening")).get("loosened") is not False:
        fail.append("gate loosening detected against the base ref")
    return fail + _hook_entry_errors(receipt) + _error_list_reasons(receipt), waiting


def _barrier_clean(value: Any) -> bool:
    try:
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return is_utf8_text(text) and not contains_holdout_reference(text)


def build_mechanical_verify_evidence(
    *,
    target_mode: str,
    repo: str,
    head_sha: str,
    ci_gate: Mapping[str, Any],
    pr_number: Optional[int] = None,
    branch: Optional[str] = None,
    base_branch: Optional[str] = None,
    base_ref: Optional[str] = None,
    harness_present: bool = False,
    mechanical_checks: Optional[Mapping[str, Any]] = None,
    formal_spec: Optional[Mapping[str, Any]] = None,
    gate_loosening: Optional[Mapping[str, Any]] = None,
    required_hooks: Sequence[Mapping[str, Any]] = (),
    hook_results: Sequence[Mapping[str, Any]] = (),
    scenarios: Sequence[Mapping[str, Any]] = (),
    changed_files: Sequence[str] = (),
    pure_core_globs: Sequence[str] = (),
    has_ui: Optional[bool] = None,
    public_errors: Sequence[Any] = (),
    duration_s: Optional[float] = None,
    optional_hook_results: Sequence[Mapping[str, Any]] = (),
    checkout_root: Optional[str] = None,
    failure_log_ref: Optional[str] = None,
) -> dict[str, Any]:
    """The canonical schema-v1 ``mechanical_verify`` receipt (the `trail.db` row's evidence).

    Inputs are normalized fail closed (non-boolean flags count as failed, scenarios become opaque
    ``scenario-NN`` labels, hook entries keep only ``name`` / ``kind`` / ``optional`` / ``ok`` plus, on a failing
    required hook result, its well-typed ``exit_code`` / ``timed_out`` / ``output_excerpt`` / ``report_error_code`` /
    ``report_violations`` diagnostics), every field is scrubbed with `scrub_public`, and the overall ``status``
    (``pass`` / ``fail`` / ``pending``) and ``ok`` are derived by `mechanical_verify_blocking_reasons`. ``ValueError`` on an invalid target, repo or SHA, a missing
    ``ci_gate``, or if any hidden-scenario reference survives serialization.

    Optional timings are additive: a finite non-negative ``duration_s`` (overall, and on the raw ``mechanical_checks`` /
    ``formal_spec`` / ``ci_gate`` / ``hook_results`` entries) and a positive integer hook ``timeout_s`` are kept;
    absent or invalid timings are omitted, so a timing-free call yields the exact legacy receipt.
    ``optional_hook_results`` (executed optional hooks: ``name`` / ``kind`` / ``ok`` plus timings) are display-only
    and kept apart from ``hook_results``, so an optional hook never gates the receipt or the fast path; the key is
    present only when at least one well-formed entry remains. ``checkout_root`` (`CHECKOUT_ROOT_KINDS`: where the
    throwaway checkout lived) is kept only when it is one of those values; absent, the legacy receipt is unchanged.
    ``failure_log_ref`` (the opaque private failure log reference, `is_failure_log_ref`) is kept only when well formed.
    """
    out: dict[str, Any] = {
        "schema_version": MECHANICAL_VERIFY_SCHEMA_VERSION,
        **_receipt_target(target_mode, pr_number, branch, base_branch),
        **_receipt_identity(repo, head_sha, base_ref),
        "harness_present": _strict_bool(harness_present),
        "mechanical_checks": _with_duration(_norm_mechanical_checks(mechanical_checks), mechanical_checks),
        "formal_spec": _with_duration(_norm_formal_spec(formal_spec), formal_spec),
        "ci_gate": _with_duration(_norm_ci_gate(ci_gate), ci_gate),
        "gate_loosening": _norm_gate_loosening(gate_loosening),
        "required_hooks": [_public_named(e) for e in _project(required_hooks, ("name", "kind", "optional"))],
        "hook_results": [_public_named(e) for e in _timed_hook_results(hook_results, diagnostics=True)],
        "scenarios": _opaque_scenarios(scenarios),
        "changed_files": list(changed_files) if isinstance(changed_files, (list, tuple)) else [],
        "pure_core_globs": _str_list(pure_core_globs),
        "has_ui": has_ui if isinstance(has_ui, bool) else None,
        "public_errors": _str_list(public_errors),
    }
    out = _with_duration(out, {"duration_s": duration_s})
    if checkout_root in CHECKOUT_ROOT_KINDS:
        out["checkout_root"] = checkout_root
    if is_failure_log_ref(failure_log_ref):
        out["failure_log_ref"] = failure_log_ref
    optional = [e for e in map(_public_named, _timed_hook_results(optional_hook_results)) if _valid_hook_result(e)]
    out = scrub_public({**out, "optional_hook_results": optional} if optional else out)
    fail, waiting = mechanical_verify_blocking_reasons(out)
    out["status"] = "fail" if fail else "pending" if waiting else "pass"
    out["ok"] = out["status"] == "pass"
    if not _barrier_clean(out):
        raise ValueError("mechanical_verify receipt still references hidden scenarios after scrubbing")
    return out


def validate_mechanical_verify_receipt(
    receipt: Any,
    *,
    target_mode: str,
    head_sha: str,
    pr_number: Optional[int] = None,
    branch: Optional[str] = None,
    base_branch: Optional[str] = None,
    require_ci_pass: bool = False,
) -> tuple[bool, list[str]]:
    """``(ok, errors)``: whether ``receipt`` is a passing schema-v1 Mechanical Verification receipt for exactly this target and
    ``head_sha``. Fails closed on any schema, SHA, target, strict-flag, formal-spec, gate-loosening, CI (when
    ``require_ci_pass``), present-but-malformed timing (``duration_s`` / hook ``timeout_s``) or
    ``optional_hook_results``, a present ``checkout_root`` outside `CHECKOUT_ROOT_KINDS`, or hidden-scenario barrier
    violation; absent timings, optional hook results and ``checkout_root`` (legacy receipts) are fine. Never raises
    on malformed values (e.g. a ``duration_s`` of ``10**400``)."""
    if not isinstance(receipt, Mapping):
        return False, ["receipt must be an object"]
    errors: list[str] = []
    if type(receipt.get("schema_version")) is not int or receipt.get("schema_version") != MECHANICAL_VERIFY_SCHEMA_VERSION:
        errors.append(f"receipt schema_version must be {MECHANICAL_VERIFY_SCHEMA_VERSION}")
    expected = _full_sha(head_sha)
    if expected is None or receipt.get("head_sha") != expected:
        errors.append("receipt head_sha does not match the target head_sha")
    errors += _receipt_target_errors(receipt, target_mode, pr_number, branch, base_branch)
    if receipt.get("status") != "pass" or receipt.get("ok") is not True:
        errors.append(f"receipt status is {receipt.get('status')!r}, not a passing gate")
    fail, waiting = mechanical_verify_blocking_reasons(receipt)
    errors += fail + waiting + _receipt_ci_errors(receipt, require_ci_pass is True) + _timing_errors(receipt)
    errors += _optional_hook_errors(receipt) + _checkout_root_errors(receipt)
    if not _barrier_clean(receipt):
        errors.append("receipt is not barrier-safe (hidden-scenario reference or unserializable value)")
    return not errors, errors


def derive_fast_path_from_receipt(receipt: Mapping[str, Any], *, rigor: str, has_ui: Optional[bool] = None,
                                  pure_core_globs: Optional[Sequence[str]] = None) -> dict[str, Any]:
    """Earned fast path straight from a Mechanical Verification receipt via `evaluate_verification_fast_path`.

    Enabled only for a harnessed, passing receipt with zero blocking reasons; ``has_ui`` and ``pure_core_globs``
    default to the receipt's own values (an unknown ``has_ui`` escalates to full verification).
    """
    if not isinstance(receipt, Mapping):
        raise ValueError("receipt must be an object")
    fail, waiting = mechanical_verify_blocking_reasons(receipt)
    passed = receipt.get("status") == "pass" and receipt.get("ok") is True and not fail and not waiting
    mechanical_checks = _receipt_mechanical_checks(receipt)
    globs = receipt.get("pure_core_globs") if pure_core_globs is None else pure_core_globs
    ui = receipt.get("has_ui") if has_ui is None else has_ui
    return evaluate_verification_fast_path(
        enabled=receipt.get("harness_present") is True and passed,
        rigor=rigor,
        changed_files=receipt.get("changed_files") or (),
        pure_core_globs=globs or (),
        required_hooks=receipt.get("required_hooks") or (),
        hook_results=receipt.get("hook_results") or (),
        mechanical_checks_result=mechanical_checks if isinstance(mechanical_checks, Mapping) else None,
        holdout_scenarios=receipt.get("scenarios"),
        has_ui=ui is not False,
        formal_specs_in_sync=_mapping(receipt.get("formal_spec")).get("in_sync") is True,
    )
