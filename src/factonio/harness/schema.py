"""Pure-core harness schema: constants, glob matching and hook / probe / manifest validation (no I/O).

This module is the facade of the stdlib-only `schema_parts/` (`constants`, `glob_fields`, `hook_rules`, `run_text`) and
re-exports every public name they define. It keeps every validator that reads a Foundation registry, validator or
vocabulary name (a part importing anything would be less stable than this facade) and every name callers patch on
this module (`cache_env_subpaths`).
"""

from __future__ import annotations

import copy
import json as json
import posixpath
import re as re
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

from ..foundation.registries import (
    merge_stack_pack_metadata, token_stack_ids, validate_report_config, validate_runtime_config,
)
from ..foundation.validators import (
    CACHE_DIR_PLACEHOLDER, TOOLKIT_TOOL_RE as TOOLKIT_TOOL_RE, validate_cache_env, validate_dep_cache,
    validate_container_abs_path, validate_full_sha, validate_manifest_cache_env, validate_regenerable_dirs,
    validate_resource_claims, validate_unit_slug,
)
from ..foundation.vocabulary import (
    DEPRECATED_HOOK_KINDS, GAP_IDS, HOLDOUT_REDACTED, HOOK_KINDS as HOOK_KINDS, V4_ONLY_HOOK_KINDS, is_utf8_text,
    is_v3_plus_manifest as is_v3_plus_manifest, redact_holdout_text, scrub_public,
)
from .dep_policy import normalize_dep_cache_receipt, unpruned_trees
from .schema_parts.constants import (
    EXPLICIT_NULL_META, FLAKE_META_KEYS, FORMAL_SPEC_META_KEYS, HOOK_META_KEYS, LEGACY_V1_SCHEMA_VERSION,
    LEGACY_V2_SCHEMA_VERSION, MAX_HOOK_TIMEOUT, META_OWNERS, MIGRATE_HINT, PHASE_KEYS, SCHEMA_MIGRATION_HINT,
    SCHEMA_V2_RETIRED_ERROR, SUPPORTED_HARNESS_SCHEMA_VERSIONS, V1_MIGRATION_HINT, V3_MANIFEST_KEYS,
    V3_ONLY_HOOK_KEYS, V3_ONLY_MANIFEST_KEYS, V4_MANIFEST_KEYS, V4_ONLY_MANIFEST_KEYS, V4_SCHEMA_VERSION, as_dict,
    deprecated_kind_error, reject_unknown_hook_keys, schema_version_errors, str_list, validate_flake_runs_meta,
    validate_timeout, CODE_HEALTH_META_KEYS as CODE_HEALTH_META_KEYS, DEFAULT_HOOK_TIMEOUT as DEFAULT_HOOK_TIMEOUT,
    EXTRA_SECTIONS as EXTRA_SECTIONS, FLAKE_RUN_KINDS as FLAKE_RUN_KINDS,
    FORMAL_SPEC_DIGEST_META_KEYS as FORMAL_SPEC_DIGEST_META_KEYS,
    FORMAL_SPEC_OPTIONAL_META_KEYS as FORMAL_SPEC_OPTIONAL_META_KEYS, HARNESS_JSON_NAME as HARNESS_JSON_NAME,
    HARNESS_SCHEMA_VERSION as HARNESS_SCHEMA_VERSION, HOOK_KEYS as HOOK_KEYS, ID_RE as ID_RE,
    LANG_BY_EXT as LANG_BY_EXT, MAX_DEPTH as MAX_DEPTH, MAX_FILE_BYTES as MAX_FILE_BYTES,
    MAX_FLAKE_RUNS as MAX_FLAKE_RUNS, MAX_OUTPUT_CHARS as MAX_OUTPUT_CHARS, MAX_SCAN_FILES as MAX_SCAN_FILES,
    MAX_WARNED_GLOBS as MAX_WARNED_GLOBS, MIN_FLAKE_RUNS as MIN_FLAKE_RUNS, MUTATION_META_KEYS as MUTATION_META_KEYS,
    REQUIRED_SECTIONS as REQUIRED_SECTIONS, SCAN_EXTS as SCAN_EXTS, SOURCE_EXTS as SOURCE_EXTS,
    SUPPORTED_RUNTIME_RUNNERS as SUPPORTED_RUNTIME_RUNNERS, TEST_DIRS as TEST_DIRS, VERIFY_MD_NAME as VERIFY_MD_NAME,
    VISUAL_META_KEYS as VISUAL_META_KEYS, pruned_path_filter as pruned_path_filter,
    resolve_dead_globs as resolve_dead_globs, safe_ref as safe_ref, slug_id as slug_id, unique_id as unique_id,
    unverified_globs_warning as unverified_globs_warning, valid_flake_runs as valid_flake_runs,
    validate_ref as validate_ref,
)
from .schema_parts.glob_fields import (
    feature_map_errors, gap_waiver_paths, glob_closure, glob_step, is_str_list, merge_stars, nfa_glob_match,
    receipt_duration, repo_glob_list, star_count, surfaces_errors, tokens_regex, validate_code_health_meta,
    validate_mutation_meta, validate_repo_file_path, validate_setup_cwd, validate_setup_timeout, validate_visual_meta,
    validate_watched_files, HARNESS_DIR_NAME as HARNESS_DIR_NAME, INVARIANT_SKIP_DIRS as INVARIANT_SKIP_DIRS,
    MAX_GAP_WAIVER_PATHS as MAX_GAP_WAIVER_PATHS, MAX_GLOB_WILDCARDS as MAX_GLOB_WILDCARDS,
    MAX_SETUP_TIMEOUT as MAX_SETUP_TIMEOUT, MAX_WATCHED_FILES as MAX_WATCHED_FILES,
    PATH_FORBIDDEN_CHARS as PATH_FORBIDDEN_CHARS, SKIP_DIRS as SKIP_DIRS, any_match as any_match,
    concrete_prefix_match as concrete_prefix_match, could_prefix_match as could_prefix_match,
    feature_read_only_probe_errors as feature_read_only_probe_errors, finite_number as finite_number,
    formal_spec_hooks as formal_spec_hooks, frozen_baseline_globs as frozen_baseline_globs, glob_list as glob_list,
    glob_matches as glob_matches, glob_to_regex as glob_to_regex, glob_tokens as glob_tokens,
    positive_int as positive_int, protected_top_dir_globs as protected_top_dir_globs,
    unnormalized_repo_glob as unnormalized_repo_glob, valid_max_diff as valid_max_diff,
    valid_percent as valid_percent, valid_positive_number as valid_positive_number,
    validate_bool_meta as validate_bool_meta, validate_glob_pattern as validate_glob_pattern,
    watched_file_matches as watched_file_matches,
)
from .schema_parts.hook_rules import (
    COVERED_SHA256_RE, GAP_WAIVER_KEYS, MAX_GAP_WAIVERS, MAX_GAP_WAIVER_REASON_CHARS, MAX_SETUP_STEPS,
    MUTATION_PROOF_KEYS, SETUP_STEP_KEYS, TOOLKIT_LIST_KEYS, claim_journeys, claim_report_path, hook_flag,
    journey_hook_errors, parse_hooks_input,
    parse_hooks_list, validate_bounds, validate_command, validate_hook_command, validate_mutation_command,
    COVERED_FILE_MODES as COVERED_FILE_MODES, DEFAULT_SETUP_TIMEOUT as DEFAULT_SETUP_TIMEOUT,
    SETUP_STATUSES as SETUP_STATUSES, covered_content_digest as covered_content_digest,
    covered_digest_fresh as covered_digest_fresh, covered_file_mode as covered_file_mode, fmt_cmd as fmt_cmd,
    gap_waiver_label as gap_waiver_label, md_json_argv as md_json_argv, str_feature_map as str_feature_map,
)
from .schema_parts.run_text import (
    BAD_SCENARIO_ENTRIES_ERROR, CONTAINER_CACHE_PREFIX, CONTAINER_CACHE_ROOT_RE, ENV_EXIT_CODES,
    MAX_SHOWN_MUTATION_PATHS, PUBLIC_EXCERPT_CHARS, SCENARIO_DIR_PLACEHOLDER, SENSITIVITY_PROBE_KEYS,
    carried_pack_ids, is_ignored_scenario_dir, replace_longest_first, scope, scrub_worktree_paths,
    FORMAL_STATUS_RANK as FORMAL_STATUS_RANK, GATE_LIST_KEYS as GATE_LIST_KEYS,
    IGNORED_SCENARIO_SUBDIRS as IGNORED_SCENARIO_SUBDIRS, WORKTREE_PLACEHOLDER as WORKTREE_PLACEHOLDER,
    unchecked_gate as unchecked_gate, watched_file_warnings as watched_file_warnings,
)


def validate_hook_kind(raw: dict[str, Any], idx: int) -> str:
    raw_kind = str(raw.get("kind") or "custom")
    kind = raw_kind.strip()
    if kind in DEPRECATED_HOOK_KINDS:
        raise ValueError(deprecated_kind_error(f"hooks[{idx}]", kind))
    # Gate selectors compare the raw kind, so a padded kind would validate yet silently skip its gate.
    if kind not in HOOK_KINDS or raw_kind != kind:
        raise ValueError(f"hooks[{idx}].kind must be one of {', '.join(HOOK_KINDS)}; got {kind!r}")
    return kind


def _validate_single_hook(raw: Any, idx: int, seen: set[str]) -> dict[str, Any]:
    """One normalized hook entry; ``seen`` holds the names of the entries validated before it."""
    if not isinstance(raw, dict):
        raise ValueError(f"hooks[{idx}] must be an object")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError(f"hooks[{idx}].name is required")
    if name in seen:
        raise ValueError(f"duplicate hook name {name!r}")
    kind = validate_hook_kind(raw, idx)
    command = validate_hook_command(raw.get("command"), idx)
    hook: dict[str, Any] = {"name": name, "kind": kind, "command": command,
                            "optional": hook_flag(raw, idx, "optional")}
    if raw.get("timeout") is not None:
        try:
            hook["timeout"] = validate_timeout(raw["timeout"])
        except ValueError:
            raise ValueError(f"hooks[{idx}].timeout must be an integer from 1 to {MAX_HOOK_TIMEOUT} (seconds)") from None
    if raw.get("description"):
        hook["description"] = str(raw["description"])
    if hook_flag(raw, idx, "exclusive"):  # an explicit `false` normalizes away: such hooks stay byte-identical
        hook["exclusive"] = True
    if "resources" in raw:
        hook["resources"] = validate_resource_claims(raw["resources"], f"hooks[{idx}] ({name}).resources")
    reject_unknown_hook_keys(raw, f"hooks[{idx}] ({name})")
    hook.update(validate_hook_metadata(raw, kind, f"hooks[{idx}] ({name})"))
    if "report" in raw:
        hook["report"] = validate_hook_report(raw["report"], kind, f"hooks[{idx}] ({name})")
    return hook


def validate_hook_report(value: Any, kind: str, label: str) -> dict[str, Any]:
    """The canonical ``report`` of a ``kind`` hook (`registries.validate_report_config`, defaults filled); an explicit
    ``null``, a non-object or any invalid config raises ``ValueError``."""
    if not isinstance(value, dict):
        raise ValueError(f"{label}.report must be an object with parser, path and optional thresholds")
    try:
        report = validate_report_config(value, hook_kind=kind).to_dict()
        for journey in report.get("journeys", []):
            for glob in journey["fixtures"]:
                validate_glob_pattern(glob, f"journey {journey['id']!r} fixtures glob")
        return report
    except ValueError as exc:
        raise ValueError(f"{label}.report is invalid: {exc}") from None


def validate_hooks(hooks: Any) -> list[dict[str, Any]]:
    """Validate and normalize hook declarations; raises ``ValueError`` on any invalid entry, a report path that
    two hooks share or a journey contract on an optional hook or declared twice (`claim_journeys`)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    report_paths: dict[str, str] = {}
    journey_ids: dict[str, str] = {}
    for idx, raw in enumerate(parse_hooks_input(hooks)):
        hook = _validate_single_hook(raw, idx, seen)
        seen.add(hook["name"])
        claim_report_path(hook, report_paths)
        claim_journeys(hook, idx, journey_ids)
        out.append(hook)
    return out


def hook_report_version_errors(manifest: Any, hooks: Any, label: str = "hooks") -> list[str]:
    """One error per `V3_ONLY_HOOK_KEYS` / `FLAKE_META_KEYS` key a hook of ``hooks`` declares unless ``manifest`` is a
    schema-v3+ harness.json (a v2, unsupported or absent manifest never runs a report gate, schedules an exclusive
    hook nor repeats a flaky one), then the `reserved_kind_version_errors` and the `journey_hook_errors` (journey
    contracts need schema v4)."""
    report_errors = [] if is_v3_plus_manifest(manifest) else [
        f"{label}[{idx}].{key} requires a schema_version 3 harness.json ({MIGRATE_HINT})"
        for idx, hook in enumerate(parse_hooks_list(hooks)) if isinstance(hook, dict)
        for key in (*V3_ONLY_HOOK_KEYS, *FLAKE_META_KEYS) if key in hook]
    version = manifest.get("schema_version") if isinstance(manifest, Mapping) else None
    v4 = type(version) is int and version == V4_SCHEMA_VERSION
    return (report_errors + reserved_kind_version_errors(manifest, hooks, label)
            + journey_hook_errors(parse_hooks_list(hooks), v4, label))


def reserved_kind_version_errors(manifest: Any, hooks: Any, label: str = "hooks") -> list[str]:
    """One error per hook of ``hooks`` whose ``kind`` is a `V4_ONLY_HOOK_KINDS` kind unless ``manifest`` is a
    schema-v4 harness.json (a v2/v3, unsupported or absent manifest, i.e. a verify.md-only Harness, never runs one)."""
    version = manifest.get("schema_version") if isinstance(manifest, Mapping) else None
    if type(version) is int and version == V4_SCHEMA_VERSION:
        return []
    return [f"{label}[{idx}].kind {hook['kind']!r} requires a schema_version 4 harness.json"
            for idx, hook in enumerate(parse_hooks_list(hooks))
            if isinstance(hook, dict) and isinstance(hook.get("kind"), str) and hook["kind"] in V4_ONLY_HOOK_KINDS]


def validate_mutation_proof(value: Any, label: str) -> dict[str, Any]:
    """`{command, verified_commit?, verified_at?, exit_code?}`: the command must fail when the model is mutated."""
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object with a `command`; got {value!r}")
    unknown = sorted(str(k) for k in value if k not in MUTATION_PROOF_KEYS)
    if unknown:
        raise ValueError(f"{label} has unknown key(s) {unknown!r}; allowed: {', '.join(MUTATION_PROOF_KEYS)}")
    if "command" not in value:
        raise ValueError(f"{label}.command is required")
    proof: dict[str, Any] = {"command": validate_mutation_command(value["command"], f"{label}.command")}
    if "verified_commit" in value:
        proof["verified_commit"] = validate_full_sha(value["verified_commit"], f"{label}.verified_commit")
    if "verified_at" in value:
        stamp = value["verified_at"]
        if not isinstance(stamp, str) or not stamp.strip():
            raise ValueError(f"{label}.verified_at must be a non-empty string; got {stamp!r}")
        proof["verified_at"] = stamp.strip()
    if "exit_code" in value:
        code = value["exit_code"]
        if isinstance(code, bool) or not isinstance(code, int) or code == 0:
            raise ValueError(f"{label}.exit_code must be a nonzero integer (the mutated model must fail); got {code!r}")
        proof["exit_code"] = code
    return proof


def validate_formal_spec_meta(present: dict[str, Any], label: str) -> dict[str, Any]:
    missing = [k for k in FORMAL_SPEC_META_KEYS if k not in present]
    if missing:
        raise ValueError(f"{label}: `formal_spec` hooks require {', '.join(FORMAL_SPEC_META_KEYS)}; missing "
                         f"{', '.join(missing)}")
    meta = {
        "covers": repo_glob_list(present["covers"], f"{label}.covers"),
        "sync_commit": validate_full_sha(present["sync_commit"], f"{label}.sync_commit"),
        "bounds": validate_bounds(present["bounds"], f"{label}.bounds"),
        "mutation_proof": validate_mutation_proof(present["mutation_proof"], f"{label}.mutation_proof"),
    }
    if "trace_config" in present:
        meta["trace_config"] = validate_repo_file_path(present["trace_config"], f"{label}.trace_config")
    if "covered_sha256" in present:
        digest = present["covered_sha256"]
        if not isinstance(digest, str) or not COVERED_SHA256_RE.fullmatch(digest):
            raise ValueError(f"{label}.covered_sha256 must be 64 lowercase hex characters (the covered-content "
                             f"digest); got {digest!r}")
        meta["covered_sha256"] = digest
    return meta


def validate_hook_metadata(raw: dict[str, Any], kind: str, label: str) -> dict[str, Any]:
    """Normalize the kind-specific metadata of one hook; ``ValueError`` on misuse."""
    present = {k: raw[k] for k in HOOK_META_KEYS if raw.get(k) is not None or (k in EXPLICIT_NULL_META and k in raw)}
    for key in present:
        if kind not in META_OWNERS[key]:
            owners = " / ".join(f"`{k}`" for k in META_OWNERS[key])
            raise ValueError(f"{label}.{key} is only allowed on {owners} hooks; got kind {kind!r}")
    if kind == "formal_spec":
        return validate_formal_spec_meta(present, label)
    if kind == "code_health":
        return validate_code_health_meta(present, label)
    if kind == "mutation":
        return validate_mutation_meta(present, label)
    return {**validate_visual_meta(present, label), **validate_flake_runs_meta(present, label)}


def _validate_argv(value: Any, label: str) -> list[str]:
    """A non-empty argv kept verbatim (never stripped or lowercased): run with ``shell=False``, so it is never
    parsed as shell grammar."""
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be a non-empty list of strings (an argv); got {value!r}")
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise ValueError(f"{label}[{idx}] must be a non-blank string without NUL bytes; got {item!r}")
        if not is_utf8_text(item):
            raise ValueError(f"{label}[{idx}] must be valid UTF-8 text (no lone surrogates); got {item!r}")
    return list(value)


def validate_setup_command(value: Any) -> list[str]:
    """The schema-v2 opt-in Mechanical Verification ``setup_command`` argv (`_validate_argv`)."""
    return _validate_argv(value, "setup_command")


def setup_command_errors(manifest: dict[str, Any]) -> list[str]:
    """Schema errors of the optional top-level ``setup_command`` / ``setup_timeout`` (an explicit null fails)."""
    errors: list[str] = []
    for key, validate in (("setup_command", validate_setup_command), ("setup_timeout", validate_setup_timeout)):
        if key in manifest:
            try:
                validate(manifest[key])
            except ValueError as exc:
                errors.append(f"harness.json {exc}")
    return errors


def validate_setup_steps(value: Any) -> list[dict[str, Any]]:
    """The schema-v3 ``setup_steps``: 0..`MAX_SETUP_STEPS` objects of exactly ``{cwd, argv}`` (an argv list, never a
    shell string), returned in order with fresh copies; ``[]`` declares no setup, like an omitted key."""
    if not isinstance(value, list) or len(value) > MAX_SETUP_STEPS:
        raise ValueError(f"setup_steps must be a list of at most {MAX_SETUP_STEPS} {{cwd, argv}} objects; "
                         f"got {value!r}")
    steps: list[dict[str, Any]] = []
    for idx, step in enumerate(value):
        label = f"setup_steps[{idx}]"
        if not isinstance(step, dict) or set(step) != SETUP_STEP_KEYS:
            raise ValueError(f"{label} must be an object with exactly `cwd` and `argv` (an argv list, never a shell "
                             f"string); got {step!r}")
        steps.append({"cwd": validate_setup_cwd(step["cwd"], f"{label}.cwd"),
                      "argv": _validate_argv(step["argv"], f"{label}.argv")})
    return steps


def validate_runtime(value: Any) -> dict[str, Any]:
    """The canonical ``runtime`` object of a registered runner (`registries.validate_runtime_config`): an unknown
    runner, unknown key, wrong type or invalid runner option (``null`` / non-object included) fails closed."""
    return validate_runtime_config(value).to_dict()


def _toolkit_tools(value: Any, label: str) -> list[str]:
    if (not isinstance(value, list) or not value
            or not all(isinstance(t, str) and TOOLKIT_TOOL_RE.fullmatch(t) for t in value)):
        raise ValueError(f"{label} must be a non-empty list of tool ids matching ^[a-z0-9][a-z0-9_.-]{{0,63}}$; "
                         f"got {value!r}")
    if value != sorted(set(value)):
        raise ValueError(f"{label} must be strictly ascending (sorted, no duplicates); got {value!r}")
    return list(value)


def validate_toolkit(value: Any, stack_ids: Collection[str]) -> dict[str, dict[str, list[str]]]:
    """The schema-v4 ``toolkit`` (non-gating metadata): a non-empty object keyed by effective Stack Pack ids
    (``stack_ids``), each ``{adopted?, recommended?}`` (at least one) of non-empty, strictly ascending tool-id lists,
    with no tool both adopted and recommended for one stack; ``ValueError`` (``toolkit ...``) otherwise."""
    if not isinstance(value, dict) or not value:
        raise ValueError(f"toolkit must be a non-empty object keyed by Stack Pack id; got {value!r}")
    out: dict[str, dict[str, list[str]]] = {}
    for stack, entry in value.items():
        label = f"toolkit[{stack!r}]"
        if not isinstance(stack, str) or stack not in stack_ids:
            raise ValueError(f"{label} is not an effective Stack Pack id of `stack` (one of {sorted(stack_ids)!r})")
        if not isinstance(entry, dict) or not entry or not set(entry) <= set(TOOLKIT_LIST_KEYS):
            raise ValueError(f"{label} must be an object with only `adopted` and/or `recommended` (at least one); "
                             f"got {entry!r}")
        lists = {key: _toolkit_tools(entry[key], f"{label}.{key}") for key in TOOLKIT_LIST_KEYS if key in entry}
        both = sorted(set(lists.get("adopted", ())) & set(lists.get("recommended", ())))
        if both:
            raise ValueError(f"{label} lists tool(s) {both!r} as both adopted and recommended")
        out[stack] = lists
    return out


def _gap_waiver_reason(value: Any, label: str) -> str:
    if (not is_utf8_text(value) or not 1 <= len(value) <= MAX_GAP_WAIVER_REASON_CHARS or value != value.strip()
            or not value.isprintable()):
        raise ValueError(f"{label}.reason must be 1 to {MAX_GAP_WAIVER_REASON_CHARS} printable characters without "
                         "leading/trailing whitespace or control/format characters")
    return value


def _validate_gap_waiver(raw: Any, idx: int, stack_ids: Collection[str]) -> dict[str, Any]:
    label = f"gap_waivers[{idx}]"
    if not isinstance(raw, dict) or not {"gap", "reason"} <= set(raw) or not set(raw) <= set(GAP_WAIVER_KEYS):
        raise ValueError(f"{label} must be an object with `gap` and `reason` and optional `stack` / `paths` only")
    if not isinstance(raw["gap"], str) or raw["gap"] not in GAP_IDS:
        raise ValueError(f"{label}.gap must be one of {', '.join(GAP_IDS)}")
    waiver: dict[str, Any] = {"gap": raw["gap"], "reason": _gap_waiver_reason(raw["reason"], label)}
    if "stack" in raw:
        if not isinstance(raw["stack"], str) or raw["stack"] not in stack_ids:
            raise ValueError(f"{label}.stack must be an effective Stack Pack id of `stack` "
                             f"(one of {sorted(stack_ids)!r})")
        waiver["stack"] = raw["stack"]
    if "paths" in raw:
        waiver["paths"] = gap_waiver_paths(raw["paths"], label)
    return waiver


def validate_gap_waivers(value: Any, stack_ids: Collection[str]) -> list[dict[str, Any]]:
    """The schema-v4 ``gap_waivers``: 1..`MAX_GAP_WAIVERS` ``{gap, reason, stack?, paths?}`` objects with unique
    (``gap``, ``stack``) identities, where an all-stacks waiver (no ``stack``) excludes any stack-scoped waiver of the
    same ``gap``; ``ValueError`` (``gap_waivers ...``) otherwise. Errors never echo ``reason`` text."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_GAP_WAIVERS:
        raise ValueError(f"gap_waivers must be a list of 1 to {MAX_GAP_WAIVERS} waiver objects")
    waivers = [_validate_gap_waiver(raw, idx, stack_ids) for idx, raw in enumerate(value)]
    seen: set[tuple[str, Optional[str]]] = set()
    for idx, waiver in enumerate(waivers):
        identity = (waiver["gap"], waiver.get("stack"))
        if identity in seen:
            raise ValueError(f"gap_waivers[{idx}] duplicates the (gap, stack) identity {identity!r}")
        seen.add(identity)
    for gap in sorted({gap for gap, stack in seen if stack is None}):
        if any(g == gap and stack is not None for g, stack in seen):
            raise ValueError(f"gap_waivers has an all-stacks waiver for {gap!r}, which excludes stack-scoped "
                             f"waivers of the same gap")
    return waivers


def stack_keeping_carried_packs(stack: list[str], prior_stack: Any, carried: Mapping[str, Any]) -> list[str]:
    """``stack`` plus each ``prior_stack`` token (prior order, deduplicated) selecting a Stack Pack that the carried
    ``toolkit`` / ``gap_waivers`` reference but ``stack`` no longer selects, so a regenerated manifest keeps them
    valid. ``generic`` is only the fallback when no concrete pack matches, so carried metadata needing it keeps the
    whole ``prior_stack`` when that also resolves to ``generic``, including an empty or omitted (``None``) one; a
    malformed ``prior_stack`` is never coerced. Never raises on malformed ``carried`` values."""
    missing = carried_pack_ids(carried) - set(token_stack_ids(stack))
    prior = list(dict.fromkeys(str_list(prior_stack)))
    prior_well_formed = prior_stack is None or is_str_list(prior_stack)
    if "generic" in missing and prior_well_formed and token_stack_ids(prior) == ["generic"]:
        return prior
    return [*stack, *(token for token in prior if token not in stack and missing & set(token_stack_ids([token])))]


V3_FIELD_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "runtime": validate_runtime, "setup_steps": validate_setup_steps, "watched_files": validate_watched_files,
    "cache_env": validate_manifest_cache_env, "regenerable_dirs": validate_regenerable_dirs,
    "dep_cache": validate_dep_cache,
}


V4_FIELD_VALIDATORS: dict[str, Callable[[Any, Collection[str]], Any]] = {
    "toolkit": validate_toolkit, "gap_waivers": validate_gap_waivers,
}


def _v3_plus_key_errors(manifest: Mapping[str, Any], version: int) -> list[str]:
    """Key errors of a schema v3 or v4 manifest against its version's allowlist (`V3_MANIFEST_KEYS` /
    `V4_MANIFEST_KEYS`); a v3 manifest declaring a `V4_ONLY_MANIFEST_KEYS` key is told to migrate."""
    errors: list[str] = []
    v4 = version == V4_SCHEMA_VERSION
    if "setup_command" in manifest:
        errors.append(f"harness.json `setup_command` is not allowed in schema_version {version}; declare `setup_steps`")
    allowed = V4_MANIFEST_KEYS if v4 else V3_MANIFEST_KEYS
    v4_keys = [] if v4 else sorted(V4_ONLY_MANIFEST_KEYS.intersection(manifest))
    errors += [f"harness.json `{key}` requires schema_version 4 ({MIGRATE_HINT})" for key in v4_keys]
    unknown = sorted(str(k) for k in manifest if k not in allowed and k != "setup_command" and k not in v4_keys)
    if unknown:
        errors.append(f"harness.json has unknown top-level key(s) {unknown!r} for schema_version {version}")
    for key in sorted(V3_ONLY_MANIFEST_KEYS.intersection(manifest)):
        try:
            V3_FIELD_VALIDATORS[key](manifest[key])
        except ValueError as exc:
            errors.append(f"harness.json {exc}")
    if v4:
        stack_ids = token_stack_ids(str_list(manifest.get("stack")))
        for key in sorted(V4_ONLY_MANIFEST_KEYS.intersection(manifest)):
            try:
                V4_FIELD_VALIDATORS[key](manifest[key], stack_ids)
            except ValueError as exc:
                errors.append(f"harness.json {exc}")
    return errors if errors else dep_cache_tree_errors(manifest)


def dep_cache_tree_errors(manifest: Mapping[str, Any]) -> list[str]:
    """Errors of a valid v3 manifest's declared ``dep_cache`` trees that its effective ``regenerable_dirs`` (Stack
    Pack defaults of its ``stack`` plus its own) does not prune below the step each installer matches."""
    dep_cache = validate_dep_cache(manifest.get("dep_cache"))
    if not dep_cache or "trees" not in dep_cache:
        return []
    regenerable = merge_stack_pack_metadata(token_stack_ids(str_list(manifest.get("stack"))), manifest)[
        "regenerable_dirs"]
    steps = validate_setup_steps(manifest.get("setup_steps", []))
    return [f"harness.json dep_cache tree {rel!r} is not pruned by the effective regenerable_dirs"
            for rel in unpruned_trees(dep_cache, steps, regenerable)]


def version_key_errors(manifest: Mapping[str, Any]) -> list[str]:
    """Schema-version-dependent key errors: a v2 manifest may declare no `V3_ONLY_MANIFEST_KEYS` /
    `V4_ONLY_MANIFEST_KEYS`; a v3 / v4 manifest no ``setup_command`` nor any key outside `V3_MANIFEST_KEYS` /
    `V4_MANIFEST_KEYS`, and its fields must validate (an explicit ``null`` fails); a hook may declare a v3-only key or
    a reserved kind only in the schema version that allows it (`hook_report_version_errors`). ``[]`` for a
    ``schema_version`` other than 2 (migration input), 3 or 4 (`schema_version_errors` reports it)."""
    version = manifest.get("schema_version")
    if type(version) is not int or version not in (LEGACY_V2_SCHEMA_VERSION, *SUPPORTED_HARNESS_SCHEMA_VERSIONS):
        return []
    hook_errors = [f"harness.json {err}" for err in hook_report_version_errors(manifest, manifest.get("hooks"))]
    if is_v3_plus_manifest(manifest):
        return _v3_plus_key_errors(manifest, version) + hook_errors
    return [f"harness.json `{key}` requires schema_version 3 ({MIGRATE_HINT})"
            for key in sorted(V3_ONLY_MANIFEST_KEYS.intersection(manifest))] + [
        f"harness.json `{key}` requires schema_version 4 ({MIGRATE_HINT})"
        for key in sorted(V4_ONLY_MANIFEST_KEYS.intersection(manifest))] + hook_errors


def normalize_setup_steps(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The canonical ``[{cwd, argv}]`` setup of a manifest: its v3 ``setup_steps``, or a v2 ``setup_command`` as one
    root step (``[]`` when neither is declared); ``ValueError`` when the declared value is invalid."""
    if "setup_steps" in manifest:
        return validate_setup_steps(manifest["setup_steps"])
    if "setup_command" in manifest:
        return [{"cwd": ".", "argv": validate_setup_command(manifest["setup_command"])}]
    return []


def migrate_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """A valid schema v2, v3 or v4 manifest as schema v4 (a deep copy, every key and value kept verbatim, in order):
    only ``schema_version`` becomes 4 and, for v2, ``setup_command`` becomes one root ``setup_steps`` entry and the
    implicit host runner an explicit ``runtime: {"runner": "host"}`` when absent. An invalid or v1 manifest, or a key
    v4 does not allow, raises ``ValueError`` (nothing is ever dropped silently)."""
    errors = validate_manifest(dict(manifest), allow_legacy_v2=True)
    if errors:
        raise ValueError("cannot migrate an invalid harness.json: " + "; ".join(errors))
    unknown = sorted(str(k) for k in manifest if k not in V4_MANIFEST_KEYS and k != "setup_command")
    if unknown:
        raise ValueError(f"cannot migrate harness.json: schema_version 4 does not allow top-level key(s) {unknown!r}")
    legacy = not is_v3_plus_manifest(manifest)
    out: dict[str, Any] = {}
    for key, value in manifest.items():
        if key == "setup_command":
            out["setup_steps"] = [{"cwd": ".", "argv": copy.deepcopy(value)}]
        else:
            out[key] = copy.deepcopy(value)
    out["schema_version"] = V4_SCHEMA_VERSION
    if legacy and "runtime" not in out:
        out["runtime"] = {"runner": "host"}
    return out


def normalize_setup_receipt(raw: Any) -> dict[str, Any]:
    """The barrier-safe fixed-key ``setup`` receipt (no free-form strings). Anything but a mapping with
    ``ran: False`` that did not run reads as ``skipped``; a run passes only with ``ok: True``, ``status: "pass"``,
    ``exit_code: 0`` and ``timed_out: False``, else it is ``fail``. ``dep_cache`` is the fixed-key
    `normalize_dep_cache_receipt` (``disabled`` when absent or skipped, so older receipts still validate)."""
    if not isinstance(raw, Mapping) or raw.get("ran", False) is False:
        return {"ran": False, "status": "skipped", "ok": True, "exit_code": None, "timed_out": False,
                "duration_s": 0.0, "dep_cache": normalize_dep_cache_receipt(None)}
    code = raw.get("exit_code")
    exit_code = code if type(code) is int else None
    duration = raw.get("duration_s")
    passed = (raw.get("ran") is True and raw.get("ok") is True and raw.get("status") == "pass" and exit_code == 0
              and raw.get("timed_out") is False)
    return {"ran": True, "status": "pass" if passed else "fail", "ok": passed, "exit_code": exit_code,
            "timed_out": raw.get("timed_out") is True,
            "duration_s": receipt_duration(duration), "dep_cache": normalize_dep_cache_receipt(raw.get("dep_cache"))}


def validate_probe_receipt(raw: dict[str, Any], label: str) -> dict[str, Any]:
    """The optional `verified_commit` / `verified_at` / `exit_code` receipt of a passed sensitivity proof."""
    out: dict[str, Any] = {}
    if "verified_commit" in raw:
        out["verified_commit"] = validate_full_sha(raw["verified_commit"], f"{label}.verified_commit")
    if "verified_at" in raw:
        stamp = raw["verified_at"]
        if not isinstance(stamp, str) or not stamp.strip():
            raise ValueError(f"{label}.verified_at must be a non-empty string; got {stamp!r}")
        out["verified_at"] = stamp.strip()
    if "exit_code" in raw:
        code = raw["exit_code"]
        if type(code) is not int or code == 0 or code in ENV_EXIT_CODES:
            raise ValueError(f"{label}.exit_code must be the negative control's real nonzero exit code; got {code!r}")
        out["exit_code"] = code
    return out


def validate_sensitivity_probe(raw: Any, idx: int) -> dict[str, Any]:
    label = f"sensitivity_probes[{idx}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    unknown = sorted(str(k) for k in raw if k not in SENSITIVITY_PROBE_KEYS)
    if unknown:
        raise ValueError(f"{label} has unknown key(s) {unknown!r}; allowed: {', '.join(SENSITIVITY_PROBE_KEYS)}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{label}.name must be a non-empty string")
    probe: dict[str, Any] = {
        "name": name.strip(),
        "command": validate_command(raw.get("command"), f"{label}.command"),
        "negative_command": validate_command(raw.get("negative_command"), f"{label}.negative_command"),
    }
    if "timeout" in raw:
        probe["timeout"] = validate_timeout(raw["timeout"])
    if "description" in raw:
        if not isinstance(raw["description"], str):
            raise ValueError(f"{label}.description must be a string")
        probe["description"] = raw["description"]
    return {**probe, **validate_probe_receipt(raw, label)}


def validate_sensitivity_probes(probes: Any) -> list[dict[str, Any]]:
    """Validate the optional top-level `sensitivity_probes` list (``None`` = none declared); ``ValueError`` on misuse.

    Each probe pairs a positive control ``command`` (must exit 0) with a faulted ``negative_command`` that must
    fail for real, proving the check can detect the fault it targets."""
    if probes is None:
        return []
    if not isinstance(probes, list):
        raise ValueError("sensitivity_probes must be a list of {name, command, negative_command} objects")
    out = [validate_sensitivity_probe(raw, idx) for idx, raw in enumerate(probes)]
    names = [p["name"] for p in out]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ValueError(f"duplicate sensitivity probe name(s) {dupes!r}")
    return out


def deprecated_kinds(hooks: Any) -> list[str]:
    return sorted({h["kind"].strip() for h in parse_hooks_list(hooks) if isinstance(h, dict) and isinstance(h.get("kind"), str)
                   and h["kind"].strip() in DEPRECATED_HOOK_KINDS})


def schema_deprecation_error(manifest: Any, hooks: Any = None) -> Optional[str]:
    """Migration error for a live schema v1 or retired v2 manifest or deprecated hook kinds (``hooks`` defaults to
    the manifest's own), else None."""
    if isinstance(manifest, dict):
        version = manifest.get("schema_version")
        if type(version) is int and version == LEGACY_V1_SCHEMA_VERSION:
            return f"harness.json schema_version 1 is deprecated: {V1_MIGRATION_HINT}"
        if type(version) is int and version == LEGACY_V2_SCHEMA_VERSION:
            return SCHEMA_V2_RETIRED_ERROR
    kinds = deprecated_kinds(hooks if hooks is not None else as_dict(manifest).get("hooks"))
    if kinds:
        return f"deprecated hook kind(s) {', '.join(kinds)}: {SCHEMA_MIGRATION_HINT}"
    return None


def validate_manifest(manifest: dict[str, Any], *, allow_legacy_v2: bool = False) -> list[str]:
    """Schema errors of a live manifest; ``allow_legacy_v2`` validates a retired v2 manifest as migration input
    (`migrate_manifest` only)."""
    errors: list[str] = schema_version_errors(manifest.get("schema_version"), allow_legacy_v2=allow_legacy_v2)
    phases = manifest.get("phases")
    if not isinstance(phases, dict):
        errors.append("harness.json `phases` must be an object with launch/doctor/drive/evidence/cleanup")
    else:
        for key in PHASE_KEYS:
            if not is_str_list(phases.get(key)):
                errors.append(f"harness.json `phases.{key}` must be a list of strings; got {phases.get(key)!r}")
    fmap = manifest.get("feature_map")
    if not isinstance(fmap, list):
        errors.append(f"harness.json `feature_map` must be a list; got {type(fmap).__name__}")
    else:
        errors.extend(feature_map_errors(fmap))
    return errors + manifest_metadata_errors(manifest)


def manifest_metadata_errors(manifest: dict[str, Any]) -> list[str]:
    """Schema errors of the optional manifest fields: surfaces, base_commit, stack, hooks, sensitivity_probes,
    setup_command / setup_timeout and the schema-version-dependent keys (`version_key_errors`)."""
    errors = (surfaces_errors(manifest.get("discovered_surfaces")) + setup_command_errors(manifest)
              + version_key_errors(manifest))
    base_commit = manifest.get("base_commit")
    if base_commit is not None:
        try:
            validate_full_sha(base_commit, "base_commit")
        except ValueError as exc:
            errors.append(f"harness.json `base_commit` must be a full commit SHA or null: {exc}")
    if "stack" in manifest and not is_str_list(manifest["stack"]):
        errors.append("harness.json `stack` must be a list of strings")
    try:
        validate_hooks(manifest.get("hooks", []))
    except ValueError as exc:
        errors.append(f"harness.json hooks invalid: {exc}")
    try:
        validate_sensitivity_probes(manifest.get("sensitivity_probes"))
    except ValueError as exc:
        errors.append(f"harness.json sensitivity_probes invalid: {exc}")
    return errors


MAX_LIVE_SCAN = 20000


# --- Unit-scoped scenario directories (`<scenario_dir>/<unit-slug>/`) ----------------------------------------------

def optional_unit_slug(unit: Any) -> Optional[str]:
    """``None`` stays unscoped; anything else must be a valid `validators.validate_unit_slug` (``ValueError``)."""
    return None if unit is None else validate_unit_slug(unit)


def resolve_unit_scenario_scope(
    unit: Optional[str],
    immediate_dirs: Sequence[str],
    *,
    unit_entry_kind: Optional[str] = None,
    top_bad_count: int = 0,
) -> dict[str, Any]:
    """Which scenarios a run covers: ``{unit, mode, subdir, errors}``.

    ``immediate_dirs`` are the real directories directly in the scenario directory, ``unit_entry_kind`` the
    `scenario_entry_kind` of ``<dir>/<unit>`` (``None`` when absent) and ``top_bad_count`` its symlink / special /
    unreadable entries. ``mode`` is ``all`` (no unit: every scenario), ``bad`` (fail closed), ``unit`` (only
    ``subdir``), ``flat`` (no unit directories: every scenario) or ``missing`` (unit-partitioned but no directory for
    this unit: fail closed). Errors never name a path, file or sibling unit. ``ValueError`` on an invalid unit slug.
    """
    clean = optional_unit_slug(unit)
    if clean is None:
        return scope(None, "all")
    if top_bad_count > 0 or unit_entry_kind == "bad":
        return scope(clean, "bad", error=f"{max(top_bad_count, 1)} {BAD_SCENARIO_ENTRIES_ERROR}")
    if unit_entry_kind == "dir":
        return scope(clean, "unit", subdir=clean)
    if not any(isinstance(d, str) and d and not is_ignored_scenario_dir(d) for d in immediate_dirs):
        return scope(clean, "flat")
    return scope(clean, "missing", error=(f"unit_scenarios_missing: no scenario directory for unit '{clean}' in the "
                                           f"unit-partitioned scenario directory"))


# --- Mechanical Verification public diagnostics: temp-path scrubbing and excerpt-only barrier redaction ----------------------------

def sanitize_public_excerpt(text: str, *, worktree_paths: Sequence[str] = (), hidden: Sequence[str] = (),
                            limit: int = PUBLIC_EXCERPT_CHARS) -> str:
    """A barrier-safe excerpt of ``text`` of at most ``limit`` chars: hidden scenario paths become ``[scenario-dir]``
    and temp checkout paths ``[worktree]``, and the WHOLE excerpt is redacted (``[redacted]``) when it references a
    holdout. Redaction runs on the full text before truncation, so clipping can never split a sensitive token into
    an undetected partial leak."""
    text = scrub_worktree_paths(replace_longest_first(str(text), hidden, SCENARIO_DIR_PLACEHOLDER), worktree_paths)
    folded = redact_holdout_text(text)
    if folded == HOLDOUT_REDACTED:
        return HOLDOUT_REDACTED
    return str(scrub_public(redact_holdout_text(folded[:max(0, limit)])))


def format_setup_failure_error(*, exit_code: Optional[int], timed_out: bool, timeout: int | float,
                               first_output_line: str = "", worktree_paths: Sequence[str] = (),
                               hidden: Sequence[str] = (), limit: int = PUBLIC_EXCERPT_CHARS,
                               label: str = "setup_command") -> str:
    """The public error of a setup ``label`` (``setup_command`` or ``setup_steps[N]``) that exited nonzero or timed
    out; only the first-output-line excerpt is ever redacted, so the exit-code / timeout diagnostic always survives."""
    why = f"timed out after {timeout:g}s" if timed_out else f"exited with code {exit_code}"
    text = f"{label} {why}; Mechanical Verification failed fast before Doctor, hooks and read-only probes"
    if not str(first_output_line).strip():
        return text
    excerpt = sanitize_public_excerpt(str(first_output_line).strip(), worktree_paths=worktree_paths, hidden=hidden,
                                      limit=limit)
    return f"{text} (first output line: {excerpt})"


def _public_mutation_path(path: Any, worktree_paths: Sequence[str], hidden: Sequence[str]) -> str:
    if not is_utf8_text(path) or not path.isprintable():
        return HOLDOUT_REDACTED
    return sanitize_public_excerpt(path, worktree_paths=worktree_paths, hidden=hidden)


def sanitize_mutation_paths(paths: Sequence[str], *, worktree_paths: Sequence[str] = (), hidden: Sequence[str] = (),
                            max_items: int = MAX_SHOWN_MUTATION_PATHS) -> str:
    """Up to ``max_items`` sorted unique ``paths`` (then ``(+N more)``), each sanitized on its own: an unprintable,
    non-UTF-8 or holdout-referencing path becomes ``[redacted]`` without erasing the others or the enclosing error."""
    unique = sorted({str(p) for p in paths})
    shown = ", ".join(_public_mutation_path(p, worktree_paths, hidden) for p in unique[:max(0, max_items)])
    more = len(unique) - max(0, max_items)
    return shown + (f" (+{more} more)" if more > 0 else "")


def cache_env_subpaths(cache_env: Any) -> dict[str, str]:
    """``{NAME: relative POSIX subpath}`` of validated ``cache_env`` templates (``""`` for ``{cache_dir}`` itself);
    ``ValueError`` on an invalid declaration."""
    return {key: template[len(CACHE_DIR_PLACEHOLDER) + 1:] for key, template in validate_cache_env(cache_env).items()}


def resolve_container_cache_env(cache_env: Any, container_cache_dir: Any) -> dict[str, str]:
    """``cache_env`` templates resolved (pure, nothing created) to normalized POSIX paths below
    ``container_cache_dir``, itself a normalized absolute path at or under ``/tmp/factonio-cache-<id>`` (the only
    absolute paths a container session forwards); ``ValueError`` otherwise or when a resolved path leaves it."""
    base = validate_container_abs_path(container_cache_dir, "container cache dir")
    segments = base.split("/")
    if len(segments) < 3 or segments[1] != "tmp" or not CONTAINER_CACHE_ROOT_RE.fullmatch(segments[2]):
        raise ValueError(f"container cache dir must be at or under {CONTAINER_CACHE_PREFIX}<id>")
    out: dict[str, str] = {}
    for key, rel in cache_env_subpaths(cache_env).items():
        path = posixpath.normpath(posixpath.join(base, rel)) if rel else base
        if path != base and not path.startswith(base + "/"):
            raise ValueError(f"cache_env {key} resolves outside the container cache directory")
        out[key] = path
    return out


# Legacy private names the facade keeps for callers and tests.
_claim_report_path = claim_report_path
_glob_closure = glob_closure
_glob_step = glob_step
_merge_stars = merge_stars
_nfa_glob_match = nfa_glob_match
_scope = scope
_star_count = star_count
_tokens_regex = tokens_regex
