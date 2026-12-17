"""Phase-based workstream orchestration, holdout isolation, and Kanban DAG creation.

Public facade for the ``orchestrator/`` subpackage. Every public name, legacy re-export and legacy test
seam of the former monolithic ``orchestrator.py`` is importable from here. Submodules resolve the
patchable seams (``run_mechanical_verify``, ``acceptance_file_path``, ``get_repo``,
``_format_impl_verification_contract``, ``_format_harness_section``, ``_closure_snapshot``, ``_mv_log``,
``render_recall_markdown``, ``load_panel_lanes``, ``summarize_panel``, ``expected_panel_lane_ids``,
``discover_harness``, ``auto_subscribe_task``, ``logger``) on this module at call time through
``common.facade()``, so ``mock.patch("factonio.orchestrator.get_repo", ...)`` reaches every submodule caller.
"""

from __future__ import annotations

# Legacy stdlib/typing names the former ``orchestrator.py`` exposed as module attributes.
import inspect as inspect
import json as json
import logging as logging
import os as os
import re as re
import shlex as shlex
import stat as stat
import time as time
import unicodedata as unicodedata
import uuid as uuid
from pathlib import Path as Path
from typing import Any as Any
from typing import Callable as Callable
from typing import Mapping as Mapping
from typing import Optional as Optional

from ..config.config import (
    PLUGIN_ID,
    WORKER_PROFILE,
    WORKSTREAM_MODES,
    acceptance_file_path,
    design_dir_path,
    get_repo,
    get_root_hermes_home_path,
    holdout_dir_path,
    investigation_report_path,
    kanban_spawn_lock,
    list_repos,
    load_settings,
    repro_dir_path,
    resolve_default_gate_verify_on_ci,
    resolve_default_merge_method,
    resolve_default_publish_policy,
    resolve_design_provider,
    resolve_gate_verify_on_ci,
    resolve_phase_model,
    resolve_publish_policy,
    resolve_repo_max_retries,
    resolve_rigor,
    resolve_verify_panel,
    run_data_dir,
    spec_file_path,
)
from ..verification.formal import (
    build_mechanical_verify_evidence,
    ci_pre_gate_required,
    derive_fast_path_from_receipt,
    evaluate_ci_pre_gate,
    evaluate_verification_fast_path,
    mechanical_verify_blocking_reasons,
    validate_mechanical_verify_receipt,
)
from ..foundation.git_cli import run_git
from ..harness import (
    DEFAULT_HOOK_TIMEOUT,
    HARNESS_DIR_NAME,
    HOOK_KINDS,
    REQUIRED_SECTIONS,
    VERIFY_MD_NAME,
    discover_harness,
    normalize_setup_receipt,
    resolve_holdout_scope,
    run_mechanical_verify_local,
)
from ..metrics import capture_metrics_snapshot, merged_prs_from_trail, thread_cards, workstream_modes_from_trail
from ..projections.workstreams import needs_you_total as needs_you_total  # seam: the pause owner actions' count
from ..foundation.store_kanban import (
    auto_subscribe_task,
    find_idempotent_task,
    query_workstream_cards,
    resolve_calling_session_id,
    resolve_kanban_db_path,
)
from ..summaries import enqueue_best_effort, stable_unit_key, unit_entity_key
from ..trail import (
    LiveCheckTracker,
    contains_holdout_reference,
    find_mechanical_verify_receipt,
    log_decision,
    query_decisions,
    recall_decisions,
    record_transition,
    render_recall_markdown,
    scrub_public,
)
from ..foundation.validators import (
    is_full_sha,
    make_workstream,
    require_clean_str,
    safe_workstream_dirname,
    stamp_token,
    validate_branch_field,
    validate_default_branch,
    validate_full_sha,
    validate_git_ref_name,
    validate_pr_number,
    validate_unit_slug,
)
from ..verification.panel import (
    BEHAVIOR_CHECK_MODE_FULL,
    BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY,
    aggregate_panel_verdicts,
    card_targets,
    check_unit_retry_budget,
    evaluate_workstream_closure,
    expected_panel_lane_ids,
    load_panel_lanes,
    parse_unit_slug,
    parse_workstream_mode,
    summarize_panel,
    summarize_unit_retries,
    valid_mechanical_checks_receipt,
)
from ..foundation.vocabulary import MECHANICAL_VERIFY_DECISION, canonical_glossary_phase
from . import common, contracts, guards, panel, mechanical_verify, start, verify_cards
from .build import spawn_build_card
from .common import (
    BENCHMARK_MEASUREMENT_MANTRAS,
    BENCHMARK_PRE_OPT_QUESTIONS,
    local_only_delivery_section,
    logger,
    mode_contract_section,
    verification_gap_section,
)
from .contracts import IMPL_PREFLIGHT_COMMANDS, FormalContractEntry
from .design import spawn_design_card
from .guards import workstream_closure_status
from .panel import detail_pause_fields, evaluate_verification_panel, listed_paused, pause_fields, workstream_status
from .pause_actions import pause_workstream
from .pause_resume import resume_workstream
from .mechanical_verify import run_mechanical_verify
from .start import RECALL_SECTION_MAX_CHARS, start_workstream
from .verify import spawn_verification_pair

run_mechanical_verification = run_mechanical_verify

__all__ = [
    "BENCHMARK_MEASUREMENT_MANTRAS",
    "BENCHMARK_PRE_OPT_QUESTIONS",
    "FormalContractEntry",
    "IMPL_PREFLIGHT_COMMANDS",
    "RECALL_SECTION_MAX_CHARS",
    "detail_pause_fields",
    "evaluate_verification_panel",
    "listed_paused",
    "local_only_delivery_section",
    "logger",
    "mode_contract_section",
    "pause_fields",
    "pause_workstream",
    "resume_workstream",
    "run_mechanical_verification",
    "run_mechanical_verify",
    "spawn_design_card",
    "spawn_build_card",
    "spawn_verification_pair",
    "start_workstream",
    "verification_gap_section",
    "workstream_closure_status",
    "workstream_status",
    # Re-exports of the former ``orchestrator.py`` imports, kept for ``from factonio.orchestrator import ...`` callers.
    "BEHAVIOR_CHECK_MODE_FULL",
    "BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY",
    "DEFAULT_HOOK_TIMEOUT",
    "MECHANICAL_VERIFY_DECISION",
    "HARNESS_DIR_NAME",
    "HOOK_KINDS",
    "LiveCheckTracker",
    "PLUGIN_ID",
    "REQUIRED_SECTIONS",
    "VERIFY_MD_NAME",
    "WORKER_PROFILE",
    "WORKSTREAM_MODES",
    "acceptance_file_path",
    "aggregate_panel_verdicts",
    "auto_subscribe_task",
    "build_mechanical_verify_evidence",
    "canonical_glossary_phase",
    "capture_metrics_snapshot",
    "card_targets",
    "check_unit_retry_budget",
    "ci_pre_gate_required",
    "contains_holdout_reference",
    "derive_fast_path_from_receipt",
    "design_dir_path",
    "discover_harness",
    "enqueue_best_effort",
    "evaluate_ci_pre_gate",
    "evaluate_verification_fast_path",
    "evaluate_workstream_closure",
    "expected_panel_lane_ids",
    "find_mechanical_verify_receipt",
    "find_idempotent_task",
    "get_repo",
    "get_root_hermes_home_path",
    "holdout_dir_path",
    "investigation_report_path",
    "is_full_sha",
    "kanban_spawn_lock",
    "list_repos",
    "load_panel_lanes",
    "load_settings",
    "log_decision",
    "make_workstream",
    "merged_prs_from_trail",
    "normalize_setup_receipt",
    "parse_unit_slug",
    "parse_workstream_mode",
    "mechanical_verify_blocking_reasons",
    "query_decisions",
    "query_workstream_cards",
    "recall_decisions",
    "record_transition",
    "render_recall_markdown",
    "repro_dir_path",
    "require_clean_str",
    "resolve_calling_session_id",
    "resolve_default_gate_verify_on_ci",
    "resolve_default_merge_method",
    "resolve_default_publish_policy",
    "resolve_design_provider",
    "resolve_gate_verify_on_ci",
    "resolve_holdout_scope",
    "resolve_kanban_db_path",
    "resolve_phase_model",
    "resolve_publish_policy",
    "resolve_repo_max_retries",
    "resolve_rigor",
    "resolve_verify_panel",
    "run_data_dir",
    "run_git",
    "run_mechanical_verify_local",
    "safe_workstream_dirname",
    "scrub_public",
    "spec_file_path",
    "stable_unit_key",
    "stamp_token",
    "summarize_panel",
    "summarize_unit_retries",
    "thread_cards",
    "unit_entity_key",
    "valid_mechanical_checks_receipt",
    "validate_branch_field",
    "validate_default_branch",
    "validate_mechanical_verify_receipt",
    "validate_full_sha",
    "validate_git_ref_name",
    "validate_pr_number",
    "validate_unit_slug",
    "workstream_modes_from_trail",
    # Stdlib/typing names the former ``orchestrator.py`` (no ``__all__``) leaked into ``import *``.
    "Any",
    "Callable",
    "Mapping",
    "Optional",
    "Path",
    "annotations",
    "inspect",
    "json",
    "logging",
    "os",
    "re",
    "shlex",
    "stat",
    "time",
    "unicodedata",
    "uuid",
]

# Patch seams: submodules resolve these private names on this module at call time.
_format_impl_verification_contract = contracts.format_impl_verification_contract
_format_harness_section = verify_cards.format_harness_section
_closure_snapshot = guards.closure_snapshot
_mv_log = mechanical_verify.mv_log

# Legacy private names of the former ``orchestrator.py`` that callers and tests still import.
_FAST_PATH_KEYS = verify_cards.FAST_PATH_KEYS
_build_define_card = start.build_define_card
_completion_contract_for_repo = common.completion_contract_for_repo
_contract_hooks_line = contracts.contract_hooks_line
_contract_relpath = contracts.contract_relpath
_contract_token = contracts.contract_token
_discover_formal_contract_paths = contracts.discover_formal_contract_paths
_enqueue_panel_attention = panel.enqueue_panel_attention
_has_acceptance_file = verify_cards.has_acceptance_file
_render_impl_repro_section = contracts.render_impl_repro_section
_render_impl_verification_contract = contracts.render_impl_verification_contract
_safe_inline_token = contracts.safe_inline_token
