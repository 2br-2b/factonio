"""Read-only SQLite metrics and Thread Cards queries over Hermes kanban.db.

Public facade for the ``metrics/`` subpackage: `kpi` (factory KPIs, Mechanical Checks tallies, `metric_snapshots`
capture) and `cards` (Thread Cards and their workstream / arena enrichment). Every public name, re-export and
legacy private alias of the former monolithic ``metrics.py`` is importable from here, and this module is the
single home of every patchable seam: the submodules look ``record_metric_snapshot``, ``compute_metrics``,
``default_kanban_db_path``, ``query_decisions``, ``query_decisions_by_name``, ``summarize_trail``, ``summarize_metric_snapshots``,
``best_effort``, ``list_repos``, ``resolve_default_max_retries``, ``get_root_hermes_home_path``,
``list_arena_summaries``, ``workstream_modes_from_trail``, ``workstream_repos_from_trail``, ``mechanical_verify_from_trail``,
``merged_prs_from_trail``, ``published_changes_from_trail``, ``governing_decisions_from_trail``, ``read_gate_snapshots_for_targets``, ``read_summary_details``, ``_open_ro``, ``_table_columns`` and ``logger`` up here at call time, so
``mock.patch("factonio.metrics.<name>")`` reaches every caller.
"""

from __future__ import annotations

# Legacy stdlib/typing names the former ``metrics.py`` exposed as module attributes.
import logging as logging
import sqlite3 as sqlite3
import statistics as statistics
import time as time
from contextlib import closing as closing, nullcontext as nullcontext
from datetime import datetime as datetime, timezone as timezone
from pathlib import Path as Path
from typing import (
    Any as Any,
    Iterable as Iterable,
    Mapping as Mapping,
    Optional as Optional,
    Sequence as Sequence,
)

from ..arena.arena import list_arena_summaries
from ..config.config import (
    PLUGIN_ID,
    WORKER_PROFILE,
    get_root_hermes_home_path,
    list_repos,
    resolve_default_max_retries,
)
from ..foundation.store_kanban import chunked_in_query, open_kanban_ro, resolve_kanban_db_path, table_columns
from ..summaries import read_ready_details
from ..trail import (
    BEST_EFFORT_BUDGET_S,
    best_effort,
    contains_holdout_reference,
    governing_decisions_from_trail,
    mechanical_verify_from_trail,
    merged_prs_from_trail,
    published_changes_from_trail,
    query_decisions,
    query_decisions_by_name,
    read_gate_snapshots_for_targets,
    read_live_check_progress,
    record_metric_snapshot,
    summarize_metric_snapshots,
    summarize_trail,
    workstream_modes_from_trail,
    workstream_repos_from_trail,
)
from ..foundation.validators import OWNER_REPO_RE, SLUG_RE, is_full_sha, safe_workstream_dirname
from ..verification.panel import (  # public re-exports: verification projections moved out of metrics
    BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY,
    aggregate_panel_verdicts,
    card_targets,
    card_verdict,
    classify_phase,
    expected_panel_lane_ids,
    extract_local_target,
    load_panel_lanes,
    load_runs_by_task,
    local_branch_verification_status,
    local_target_from_metadata,
    panel_lane,
    parse_arena_tag,
    parse_panel_tag,
    parse_workstream_mode,
    summarize_panel,
    text_or_none,
    valid_mechanical_checks_receipt,
)
from ..foundation.vocabulary import INCONCLUSIVE_VERDICTS, REJECT_VERDICTS, VERIFY_PHASES

from .card_summaries import summary_read_set as summary_read_set
from .card_scope import StatusShare as StatusShare
from .cards import change_gate_targets, session_workstreams, status_counts, thread_cards
from .cards import define_planned_units as define_planned_units
from .cards import load_card_parents as load_card_parents
from .cards import open_gate_targets as open_gate_targets
from .cards import scope_loose_held_cards as scope_loose_held_cards
from .cards import scope_running_count as scope_running_count
from .cards import scope_workstream_ids as scope_workstream_ids
from .cards import status_counts_or_raise as status_counts_or_raise
from .kpi import (
    RANGE_SECONDS,
    capture_metrics_snapshot,
    card_expected_head,
    compute_metrics,
    default_kanban_db_path,
)

logger = logging.getLogger("factonio.metrics")

# Legacy private names (imported by older callers and tests); `_open_ro` / `_table_columns` are seams.
_card_targets = card_targets
_card_verdict = card_verdict
_extract_local_target = extract_local_target
_local_target_from_metadata = local_target_from_metadata
_panel_lane = panel_lane
_text_or_none = text_or_none
_open_ro = open_kanban_ro
read_summary_details = read_ready_details
_table_columns = table_columns
_card_expected_head = card_expected_head
_REJECT_VERDICTS = REJECT_VERDICTS
_INCONCLUSIVE_VERDICTS = INCONCLUSIVE_VERDICTS
_VERIFY_PHASES = VERIFY_PHASES

__all__ = [
    "BEST_EFFORT_BUDGET_S",
    "BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY",
    "INCONCLUSIVE_VERDICTS",
    "OWNER_REPO_RE",
    "PLUGIN_ID",
    "RANGE_SECONDS",
    "REJECT_VERDICTS",
    "SLUG_RE",
    "VERIFY_PHASES",
    "WORKER_PROFILE",
    "aggregate_panel_verdicts",
    "best_effort",
    "capture_metrics_snapshot",
    "card_expected_head",
    "card_targets",
    "card_verdict",
    "change_gate_targets",
    "chunked_in_query",
    "classify_phase",
    "compute_metrics",
    "contains_holdout_reference",
    "default_kanban_db_path",
    "mechanical_verify_from_trail",
    "expected_panel_lane_ids",
    "extract_local_target",
    "get_root_hermes_home_path",
    "governing_decisions_from_trail",
    "is_full_sha",
    "list_arena_summaries",
    "list_repos",
    "load_panel_lanes",
    "load_runs_by_task",
    "local_branch_verification_status",
    "local_target_from_metadata",
    "logger",
    "merged_prs_from_trail",
    "published_changes_from_trail",
    "open_kanban_ro",
    "panel_lane",
    "parse_arena_tag",
    "parse_panel_tag",
    "parse_workstream_mode",
    "query_decisions",
    "query_decisions_by_name",
    "read_gate_snapshots_for_targets",
    "read_live_check_progress",
    "record_metric_snapshot",
    "resolve_default_max_retries",
    "resolve_kanban_db_path",
    "safe_workstream_dirname",
    "session_workstreams",
    "status_counts",
    "summarize_metric_snapshots",
    "summarize_panel",
    "summarize_trail",
    "table_columns",
    "text_or_none",
    "thread_cards",
    "valid_mechanical_checks_receipt",
    "workstream_modes_from_trail",
    "workstream_repos_from_trail",
]
