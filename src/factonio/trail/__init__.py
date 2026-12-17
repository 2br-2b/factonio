"""Append-only SQLite decision trail (`<root HERMES_HOME>/plugin-data/factonio/trail.db`).

`trail.db` is Factonio's own SQLite home: `schema_meta` versions the store so metrics
tables live here without touching Hermes's `kanban.db`. The `decisions` table is
append-only, enforced by SQLite triggers; a correction is a new row whose
`supersedes_id` points at the row it replaces. Schema v2 adds the equally append-only
`metric_snapshots` time series, so factory KPIs survive `kanban.db` archival or reset.

This package is the public facade over `store` (schema, migration, locking, retry budget),
`decisions`, `audit`, `snapshots`, `recall`, `render`, `live_progress` (atomic live Mechanical Verification progress
snapshots outside `trail.db`) and `gate_snapshots` (atomic remote Merge Gate snapshots outside `trail.db`). It is
also the single home of every
patchable seam: the submodules look `_connect`, `_open`, `_open_trail_ro`, `log_decision`,
`trail_db_path`, `audit_trail_evidence` and the `_BUSY_TIMEOUT_MS` / `_DURABLE_DEADLINE_S` /
`_RETRY_ATTEMPTS` tunables up here at call time, so `mock.patch("factonio.trail.<name>")` reaches them.
"""

from __future__ import annotations

# Names the monolithic `trail.py` had at module scope; kept so `factonio.trail.<name>` stays importable.
import json as json
import logging as logging
import os as os
import random as random
import re as re
import sqlite3 as sqlite3
import stat as stat
import threading as threading
import time as time
import uuid as uuid
from collections import Counter as Counter
from contextlib import closing as closing, contextmanager as contextmanager
from contextvars import ContextVar as ContextVar
from dataclasses import dataclass as dataclass
from datetime import datetime as datetime, timedelta as timedelta, timezone as timezone
from pathlib import Path as Path
from typing import (
    Any as Any,
    Callable as Callable,
    Iterable as Iterable,
    Iterator as Iterator,
    Mapping as Mapping,
    Optional as Optional,
    TypeVar as TypeVar,
    Union as Union,
)

from ..config.config import (
    PLUGIN_ID as PLUGIN_ID,
    WORKSTREAM_MODES as WORKSTREAM_MODES,
    get_root_hermes_home_path as get_root_hermes_home_path,
)
from ..foundation.validators import normalize_repo as normalize_repo
from ..foundation.vocabulary import (  # re-exports: barrier helpers and trail vocabularies live in `vocabulary`
    AUDIT_FINDING_KINDS as AUDIT_FINDING_KINDS,
    GATE_LOOSENING_TOKENS as GATE_LOOSENING_TOKENS,
    HOLDOUT_RE as HOLDOUT_RE,
    HOLDOUT_REDACTED as HOLDOUT_REDACTED,
    RECALL_CATEGORIES as RECALL_CATEGORIES,
    TRAIL_PHASES as TRAIL_PHASES,
    TRAIL_SIGNALS as TRAIL_SIGNALS,
    contains_holdout_reference as contains_holdout_reference,
    fold_text as fold_text,
    fold_text_plain as fold_text_plain,
    has_holdout_reference as has_holdout_reference,
    norm_token_text as norm_token_text,
    redact_holdout_text as redact_holdout_text,
    scrub_loosening_hints as scrub_loosening_hints,
    scrub_public as scrub_public,
)
from .audit import audit_trail_evidence as audit_trail_evidence
from .decisions import (
    MAX_QUERY_CHARS as MAX_QUERY_CHARS,
    DecisionNotFoundError as DecisionNotFoundError,
    IdempotencyConflictError as IdempotencyConflictError,
    RESERVED_SYSTEM_DECISIONS as RESERVED_SYSTEM_DECISIONS,
    add_written_listener as add_written_listener,
    mechanical_verify_from_trail as mechanical_verify_from_trail,
    find_active_spawn_verify as find_active_spawn_verify,
    find_mechanical_verify_receipt as find_mechanical_verify_receipt,
    get_decision as get_decision,
    governing_decisions_from_trail as governing_decisions_from_trail,
    log_decision as log_decision,
    log_decision_idempotent as log_decision_idempotent,
    log_decision_once as log_decision_once,
    logger as logger,
    merged_prs_from_trail as merged_prs_from_trail,
    new_decision_id as new_decision_id,
    published_changes_from_trail as published_changes_from_trail,
    query_decisions as query_decisions,
    query_decisions_by_name as query_decisions_by_name,
    query_decisions_by_name_safe as query_decisions_by_name_safe,
    query_decisions_in_append_order as query_decisions_in_append_order,
    query_decisions_safe as query_decisions_safe,
    receipt_history_from_trail as receipt_history_from_trail,
    record_transition as record_transition,
    summarize_trail as summarize_trail,
    trail_payload as trail_payload,
    validate_user_decision as validate_user_decision,
    workstream_modes_from_trail as workstream_modes_from_trail,
    workstream_repos_from_trail as workstream_repos_from_trail,
)
from .closure_marks import workstream_closure_marks_from_trail as workstream_closure_marks_from_trail
from .gate_snapshots import (
    MAX_GATE_CHECKS as MAX_GATE_CHECKS,
    PENDING_TTL_S as PENDING_TTL_S,
    TERMINAL_TTL_S as TERMINAL_TTL_S,
    capture_gate_snapshot as capture_gate_snapshot,
    gate_snapshot_tokens as gate_snapshot_tokens,
    gate_snapshots_dir as gate_snapshots_dir,
    is_gate_snapshot_due as is_gate_snapshot_due,
    public_gate_snapshot as public_gate_snapshot,
    read_gate_snapshot as read_gate_snapshot,
    read_gate_snapshots_for_targets as read_gate_snapshots_for_targets,
    write_gate_snapshot as write_gate_snapshot,
)
from .live_progress import (
    LiveCheckTracker as LiveCheckTracker,
    merge_live_gates as merge_live_gates,
    read_live_check_progress as read_live_check_progress,
)
from .loosening_acceptance import journey_acceptances as journey_acceptances
from .recall import (
    RECALL_DEFAULT_LIMIT as RECALL_DEFAULT_LIMIT,
    RECALL_MAX_LIMIT as RECALL_MAX_LIMIT,
    recall_decisions as recall_decisions,
)
from .render import (
    render_metric_snapshots_text as render_metric_snapshots_text,
    render_recall_markdown as render_recall_markdown,
    render_recall_text as render_recall_text,
    render_trail_audit_markdown as render_trail_audit_markdown,
    render_trail_audit_text as render_trail_audit_text,
    render_trail_markdown as render_trail_markdown,
    render_trail_text as render_trail_text,
)
from .snapshots import (
    flatten_metrics as flatten_metrics,
    metrics_history_payload as metrics_history_payload,
    query_metric_snapshots as query_metric_snapshots,
    record_metric_snapshot as record_metric_snapshot,
    resolve_since as resolve_since,
    summarize_metric_snapshots as summarize_metric_snapshots,
)
from .store import (
    BEST_EFFORT_BUDGET_S as BEST_EFFORT_BUDGET_S,
    DEFAULT_LIMIT as DEFAULT_LIMIT,
    MAX_LIMIT as MAX_LIMIT,
    SCHEMA_VERSION as SCHEMA_VERSION,
    SNAPSHOT_COLUMNS as SNAPSHOT_COLUMNS,
    SNAPSHOT_KPI_COLUMNS as SNAPSHOT_KPI_COLUMNS,
    best_effort as best_effort,
    read_trail_snapshot as read_trail_snapshot,
    trail_db_path as trail_db_path,
    trail_writable as trail_writable,
    workstream_column as workstream_column,
)

from . import store as _store

fcntl = _store.fcntl

# Patchable seams and legacy private names (tests and older callers reach them through `trail`).
_BUSY_TIMEOUT_MS = _store.BUSY_TIMEOUT_MS
_DURABLE_DEADLINE_S = _store.DURABLE_DEADLINE_S
_RETRY_ATTEMPTS = _store.RETRY_ATTEMPTS
_INIT_LOCK = _store.INIT_LOCK
_SCHEMA_SQL = _store.SCHEMA_SQL
_MIGRATION_V2_SQL = _store.MIGRATION_V2_SQL
_connect = _store.connect
_open = _store.open_store
_open_trail_ro = _store.open_trail_ro
_iso = _store.iso
_now_iso = _store.now_iso
_parse_iso = _store.parse_iso
_GATE_LOOSENING_TOKENS = GATE_LOOSENING_TOKENS
_norm_token_text = norm_token_text
_HOLDOUT_RE = HOLDOUT_RE
_HOLDOUT_REDACTED = HOLDOUT_REDACTED
_recall_fold = fold_text
_recall_fold_plain = fold_text_plain
_recall_has_holdout = has_holdout_reference
_recall_redact_text = redact_holdout_text

__all__ = [
    "MAX_GATE_CHECKS",
    "PENDING_TTL_S",
    "TERMINAL_TTL_S",
    "capture_gate_snapshot",
    "gate_snapshot_tokens",
    "gate_snapshots_dir",
    "is_gate_snapshot_due",
    "public_gate_snapshot",
    "read_gate_snapshot",
    "read_gate_snapshots_for_targets",
    "write_gate_snapshot",
    "AUDIT_FINDING_KINDS",
    "BEST_EFFORT_BUDGET_S",
    "DEFAULT_LIMIT",
    "DecisionNotFoundError",
    "GATE_LOOSENING_TOKENS",
    "HOLDOUT_RE",
    "HOLDOUT_REDACTED",
    "IdempotencyConflictError",
    "LiveCheckTracker",
    "MAX_LIMIT",
    "MAX_QUERY_CHARS",
    "PLUGIN_ID",
    "RECALL_CATEGORIES",
    "RECALL_DEFAULT_LIMIT",
    "RECALL_MAX_LIMIT",
    "RESERVED_SYSTEM_DECISIONS",
    "SCHEMA_VERSION",
    "SNAPSHOT_COLUMNS",
    "SNAPSHOT_KPI_COLUMNS",
    "TRAIL_PHASES",
    "TRAIL_SIGNALS",
    "WORKSTREAM_MODES",
    "audit_trail_evidence",
    "best_effort",
    "contains_holdout_reference",
    "mechanical_verify_from_trail",
    "find_active_spawn_verify",
    "find_mechanical_verify_receipt",
    "journey_acceptances",
    "flatten_metrics",
    "fold_text",
    "fold_text_plain",
    "get_decision",
    "get_root_hermes_home_path",
    "governing_decisions_from_trail",
    "has_holdout_reference",
    "log_decision",
    "log_decision_idempotent",
    "log_decision_once",
    "logger",
    "merge_live_gates",
    "merged_prs_from_trail",
    "new_decision_id",
    "published_changes_from_trail",
    "metrics_history_payload",
    "norm_token_text",
    "normalize_repo",
    "query_decisions",
    "query_decisions_by_name",
    "query_metric_snapshots",
    "read_live_check_progress",
    "read_trail_snapshot",
    "recall_decisions",
    "receipt_history_from_trail",
    "record_metric_snapshot",
    "record_transition",
    "redact_holdout_text",
    "render_metric_snapshots_text",
    "render_recall_markdown",
    "render_recall_text",
    "render_trail_audit_markdown",
    "render_trail_audit_text",
    "render_trail_markdown",
    "render_trail_text",
    "resolve_since",
    "scrub_loosening_hints",
    "scrub_public",
    "summarize_metric_snapshots",
    "summarize_trail",
    "trail_db_path",
    "trail_payload",
    "trail_writable",
    "validate_user_decision",
    "workstream_column",
    "workstream_closure_marks_from_trail",
    "workstream_modes_from_trail",
    "workstream_repos_from_trail",
]
