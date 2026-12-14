"""Repo-local verification harness: `<repo>/.factonio/verify.md` + `.factonio/harness.json`.

Pure stdlib + the `git` CLI. Detects a repository's stack and black-box surfaces
(HTTP routes, CLI commands), bootstraps a versioned Launch / Doctor / Drive /
Evidence / Cleanup playbook, validates and shows it, runs optional repo-defined
hooks, proves a freshly generated harness (`prove`, including `formal_spec` mutation proofs), detects loosened
gates (including regenerated or tampered frozen `visual_diff` baselines), fails closed on stale `formal_spec`
hooks (`covers` / `sync_commit`), verifies `read_only` feature commands (read-only probes), proves red-before-green against a
base ref, classifies drift (`doc_drift` / `harness_gap` / `product_regression`), and audits drift read-only
(every git probe uses `--no-optional-locks`).

This package is the public facade over `schema` and `markdown` (pure core: constants, validation, glob
matching, playbook rendering / parsing), `runtime` (git / filesystem / subprocess primitives), `detect`, `read_only_probes`,
`loosening`, `check`, `mechanical_checks`, `mechanical_verify`, `prove`, `audit`, `approval` (owner approval of the
auto-executed `.factonio/` commands, pinned by a SHA-256 digest), `stateful_core` (pure core of the advisory
stateful-core `formal_spec` gap detection), `gaps` (pure core of the advisory audit `gap_report`), `flags` (pure feature-flag signal core), `reports` (the opt-in host-only hook report gate) and
`dep_policy` / `dep_snapshot` (lockfile-keyed copy-on-write `dep_cache` snapshots of setup dependency trees);
`runtime_parts/`, `loosening_parts/` and `prove_parts/` hold the helpers behind the `runtime`, `loosening` and `prove`
facades. It
is also the single home of every patchable seam: the
submodules look `_git_ro`, `_run_command`, `_run_doctor`, `_toolchain_prober`, `_phases_for`,
`_ARCHITECTURE_TEMPLATE`, `_MAX_LIVE_SCAN`, `run_git`, `shutil` and `subprocess` up here at
call time (`runtime.facade()`), so `mock.patch("factonio.harness.<name>")` reaches them.
"""

from __future__ import annotations

# Names the monolithic `harness.py` had at module scope and tests patch (`harness.shutil.rmtree`, ...).
import shutil as shutil
import subprocess as subprocess

from .schema import (
    CODE_HEALTH_META_KEYS as CODE_HEALTH_META_KEYS,
    DEFAULT_HOOK_TIMEOUT as DEFAULT_HOOK_TIMEOUT,
    EXTRA_SECTIONS as EXTRA_SECTIONS,
    FORMAL_SPEC_META_KEYS as FORMAL_SPEC_META_KEYS,
    FORMAL_SPEC_OPTIONAL_META_KEYS as FORMAL_SPEC_OPTIONAL_META_KEYS,
    HARNESS_DIR_NAME as HARNESS_DIR_NAME,
    HARNESS_JSON_NAME as HARNESS_JSON_NAME,
    HARNESS_SCHEMA_VERSION as HARNESS_SCHEMA_VERSION,
    HOOK_KINDS as HOOK_KINDS,
    HOOK_META_KEYS as HOOK_META_KEYS,
    MAX_DEPTH as MAX_DEPTH,
    MAX_FILE_BYTES as MAX_FILE_BYTES,
    MAX_OUTPUT_CHARS as MAX_OUTPUT_CHARS,
    MAX_SCAN_FILES as MAX_SCAN_FILES,
    MUTATION_META_KEYS as MUTATION_META_KEYS,
    MUTATION_PROOF_KEYS as MUTATION_PROOF_KEYS,
    PHASE_KEYS as PHASE_KEYS,
    REQUIRED_SECTIONS as REQUIRED_SECTIONS,
    SCAN_EXTS as SCAN_EXTS,
    SCHEMA_MIGRATION_HINT as SCHEMA_MIGRATION_HINT,
    SENSITIVITY_PROBE_KEYS as SENSITIVITY_PROBE_KEYS,
    SKIP_DIRS as SKIP_DIRS,
    SOURCE_EXTS as SOURCE_EXTS,
    SUPPORTED_HARNESS_SCHEMA_VERSIONS as SUPPORTED_HARNESS_SCHEMA_VERSIONS,
    SUPPORTED_RUNTIME_RUNNERS as SUPPORTED_RUNTIME_RUNNERS,
    V3_MANIFEST_KEYS as V3_MANIFEST_KEYS,
    V3_ONLY_MANIFEST_KEYS as V3_ONLY_MANIFEST_KEYS,
    VERIFY_MD_NAME as VERIFY_MD_NAME,
    VISUAL_META_KEYS as VISUAL_META_KEYS,
    DEFAULT_SETUP_TIMEOUT as DEFAULT_SETUP_TIMEOUT,
    MAX_SETUP_TIMEOUT as MAX_SETUP_TIMEOUT,
    glob_matches as glob_matches,
    migrate_manifest as migrate_manifest,
    normalize_setup_receipt as normalize_setup_receipt,
    normalize_setup_steps as normalize_setup_steps,
    validate_runtime as validate_runtime,
    validate_setup_steps as validate_setup_steps,
    validate_watched_files as validate_watched_files,
    watched_file_matches as watched_file_matches,
    validate_hooks as validate_hooks,
    validate_sensitivity_probes as validate_sensitivity_probes,
    validate_setup_command as validate_setup_command,
    validate_setup_timeout as validate_setup_timeout,
)
from .markdown import (
    effective_hooks_and_phases as effective_hooks_and_phases,
    render_verify_md as render_verify_md,
    split_sections as split_sections,
)
from .runtime import (
    discover_harness as discover_harness,
    harness_env as harness_env,
    harness_resources as harness_resources,
    harness_run_hooks as harness_run_hooks,
    harness_setup as harness_setup,
    resolve_cache_env as resolve_cache_env,
    resolve_parallel_hooks as resolve_parallel_hooks,
    run_harness_hooks as run_harness_hooks,
    run_setup_steps as run_setup_steps,
    show_harness as show_harness,
    summarize_harness_readonly as summarize_harness_readonly,
    summarize_hook_results as summarize_hook_results,
)
from .detect import (
    detect_repo_profile as detect_repo_profile,
)
from .profiles import (
    STORAGE_ADVISORY_TEXT as STORAGE_ADVISORY_TEXT,
)
from .read_only_probes import (
    run_read_only_probes as run_read_only_probes,
)
from .loosening import (
    check_formal_specs_at_commit as check_formal_specs_at_commit,
    detect_harness_gate_loosening as detect_harness_gate_loosening,
)
from .check import (
    check_harness as check_harness,
    list_journeys as list_journeys,
)
from .mechanical_checks import (
    MECHANICAL_CHECKS_MAX_ENTRIES as MECHANICAL_CHECKS_MAX_ENTRIES,
    remove_temp_dir as remove_temp_dir,
    resolve_holdout_scope as resolve_holdout_scope,
    run_mechanical_checks as run_mechanical_checks,
)
from .mechanical_verify import (
    run_mechanical_verify_local as run_mechanical_verify_local,
)
from .prove import (
    bootstrap_verify_harness as bootstrap_verify_harness,
    migrate_harness as migrate_harness,
    prove_probe_sensitivity as prove_probe_sensitivity,
    prove_red_before_green as prove_red_before_green,
    scaffold_arch_starter as scaffold_arch_starter,
    scaffold_structure_starter as scaffold_structure_starter,
    scaffold_formal_starter as scaffold_formal_starter,
    scaffold_flag_starter as scaffold_flag_starter,
    scaffold_o11y_starter as scaffold_o11y_starter,
    verify_formal_model as verify_formal_model,
    verify_formal_trace as verify_formal_trace,
)
from .audit import (
    audit_harness as audit_harness,
    classify_harness_drift as classify_harness_drift,
)
from .loosening import audit_stateful_core as audit_stateful_core
from .gaps import gap_report as gap_report
from .approval import (
    HarnessApprovalError as HarnessApprovalError,
    approve_harness as approve_harness,
    compute_harness_command_digest as compute_harness_command_digest,
    enforce_harness_approval as enforce_harness_approval,
    evaluate_approval_match as evaluate_approval_match,
    extract_harness_commands as extract_harness_commands,
    get_harness_approval_status as get_harness_approval_status,
    read_harness_at_ref as read_harness_at_ref,
    require_harness_approved as require_harness_approved,
    resolve_approval_key as resolve_approval_key,
)
from .reports import (
    canonical_report as canonical_report,
    evaluate_report as evaluate_report,
    report_loosening as report_loosening,
)
from .storage import (
    storage_diagnostics as storage_diagnostics,
)
from .formal_starter import (
    DEFAULT_STARTER_BACKEND as DEFAULT_STARTER_BACKEND,
    DEFAULT_STARTER_NAME as DEFAULT_STARTER_NAME,
    EMITTER_EXT as EMITTER_EXT,
    FORMAL_STARTER_BACKENDS as FORMAL_STARTER_BACKENDS,
    FORMAL_STARTER_STACKS as FORMAL_STARTER_STACKS,
    render_formal_starter as render_formal_starter,
)
from .o11y_starter import (
    O11Y_STARTER_STACKS as O11Y_STARTER_STACKS,
)
from .arch_starter import (
    ARCH_STARTER_STACKS as ARCH_STARTER_STACKS,
)
from .dep_snapshot import (
    setup_with_dep_cache as setup_with_dep_cache,
)
from .runtime import (
    CACHE_SLOTS as CACHE_SLOTS,
    INUSE_LOCK as INUSE_LOCK,
    cache_root_path as cache_root_path,
    effective_stack_metadata as effective_stack_metadata,
    fchmod_nofollow as fchmod_nofollow,
    SUBPROCESS_ENV_ALLOWLIST as SUBPROCESS_ENV_ALLOWLIST,
    minimal_subprocess_env as minimal_subprocess_env,
    run_git as run_git,
)

from . import (
    schema as _schema,
    markdown as _markdown,
    runtime as _runtime,
    detect as _detect,
    read_only_probes as _read_only_probes,
    loosening as _loosening,
    mechanical_checks as _mechanical_checks,
    prove as _prove,
)

# Patchable seams and legacy private names (tests and older callers reach them through `harness`).
_ARCHITECTURE_TEMPLATE = _prove.ARCHITECTURE_TEMPLATE
_GATE_LIST_KEYS = _schema.GATE_LIST_KEYS
_HOOK_LINE_RE = _markdown.HOOK_LINE_RE
_MAX_LIVE_SCAN = _schema.MAX_LIVE_SCAN
_TEST_DIRS = _schema.TEST_DIRS
_any_match = _schema.any_match
_changed_files = _runtime.changed_files
_committed_blob_mismatches = _loosening.committed_blob_mismatches
_concrete_prefix_match = _schema.concrete_prefix_match
_could_prefix_match = _schema.could_prefix_match
_feature_map_errors = _schema.feature_map_errors
_frozen_baseline_changes = _loosening.frozen_baseline_changes
_git_blob_oid = _loosening.git_blob_oid
_git_ro = _runtime.git_ro_default
_is_ci_verification_command = _detect.is_ci_verification_command
_list_repo_files = _runtime.list_repo_files
_live_symlinks = _loosening.live_symlinks
_live_walk_exposes = _loosening.live_walk_exposes
_merge_gate = _loosening.merge_gate
_mutation_loosening = _loosening.mutation_loosening
_parse_md_hooks = _markdown.parse_md_hooks
_phases_for = _detect.phases_for
_read_only_probe_files = _read_only_probes.read_only_probe_files
_remove_temp_dir = _mechanical_checks.remove_temp_dir
_run_command = _runtime.run_command_default
_run_doctor = _runtime.run_doctor_default
_snapshot_probe_state = _read_only_probes.snapshot_probe_state
_snapshot_tree = _runtime.snapshot_tree
_toolchain_prober = _prove.toolchain_prober
_unchecked_gate = _schema.unchecked_gate
_visual_hook_loosening = _loosening.visual_hook_loosening
_walk_files = _runtime.walk_files

__all__ = [
    "CACHE_SLOTS",
    "INUSE_LOCK",
    "cache_root_path",
    "effective_stack_metadata",
    "fchmod_nofollow",
    "gap_report",
    "remove_temp_dir",
    "CODE_HEALTH_META_KEYS",
    "DEFAULT_HOOK_TIMEOUT",
    "DEFAULT_STARTER_BACKEND",
    "DEFAULT_STARTER_NAME",
    "EMITTER_EXT",
    "FORMAL_STARTER_BACKENDS",
    "FORMAL_STARTER_STACKS",
    "DEFAULT_SETUP_TIMEOUT",
    "EXTRA_SECTIONS",
    "FORMAL_SPEC_META_KEYS",
    "FORMAL_SPEC_OPTIONAL_META_KEYS",
    "HARNESS_DIR_NAME",
    "HARNESS_JSON_NAME",
    "HARNESS_SCHEMA_VERSION",
    "HOOK_KINDS",
    "HOOK_META_KEYS",
    "MECHANICAL_CHECKS_MAX_ENTRIES",
    "MAX_DEPTH",
    "MAX_FILE_BYTES",
    "MAX_OUTPUT_CHARS",
    "MAX_SCAN_FILES",
    "MAX_SETUP_TIMEOUT",
    "MUTATION_META_KEYS",
    "MUTATION_PROOF_KEYS",
    "PHASE_KEYS",
    "REQUIRED_SECTIONS",
    "SCAN_EXTS",
    "SCHEMA_MIGRATION_HINT",
    "SENSITIVITY_PROBE_KEYS",
    "SKIP_DIRS",
    "SOURCE_EXTS",
    "SUPPORTED_HARNESS_SCHEMA_VERSIONS",
    "SUPPORTED_RUNTIME_RUNNERS",
    "V3_MANIFEST_KEYS",
    "V3_ONLY_MANIFEST_KEYS",
    "VERIFY_MD_NAME",
    "VISUAL_META_KEYS",
    "audit_harness",
    "audit_stateful_core",
    "bootstrap_verify_harness",
    "canonical_report",
    "check_formal_specs_at_commit",
    "check_harness",
    "classify_harness_drift",
    "detect_harness_gate_loosening",
    "detect_repo_profile",
    "discover_harness",
    "effective_hooks_and_phases",
    "evaluate_report",
    "glob_matches",
    "harness_env",
    "harness_resources",
    "harness_run_hooks",
    "harness_setup",
    "list_journeys",
    "migrate_harness",
    "migrate_manifest",
    "normalize_setup_receipt",
    "normalize_setup_steps",
    "prove_probe_sensitivity",
    "prove_red_before_green",
    "render_formal_starter",
    "O11Y_STARTER_STACKS",
    "ARCH_STARTER_STACKS",
    "render_verify_md",
    "report_loosening",
    "resolve_cache_env",
    "resolve_holdout_scope",
    "resolve_parallel_hooks",
    "run_mechanical_checks",
    "run_read_only_probes",
    "run_mechanical_verify_local",
    "run_harness_hooks",
    "run_setup_steps",
    "scaffold_arch_starter",
    "scaffold_structure_starter",
    "scaffold_formal_starter",
    "scaffold_flag_starter",
    "scaffold_o11y_starter",
    "setup_with_dep_cache",
    "show_harness",
    "split_sections",
    "storage_diagnostics",
    "summarize_harness_readonly",
    "summarize_hook_results",
    "validate_hooks",
    "validate_runtime",
    "validate_sensitivity_probes",
    "validate_setup_command",
    "validate_setup_steps",
    "validate_setup_timeout",
    "validate_watched_files",
    "verify_formal_model",
    "verify_formal_trace",
    "watched_file_matches",
]
