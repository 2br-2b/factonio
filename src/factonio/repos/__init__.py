"""Repository registration (GitHub, GitLab, local), Hermes Project anchoring, and Change gate / land operations.

Public facade for the ``repos/`` subpackage. Every public name and every legacy test seam of the
former monolithic ``repos.py`` is importable from here. Submodules call the patchable seams
(``_run_gh``, ``_run_git``, ``_run_git_ro``, ``_graphql_sleep``, ``_require_clean_str``,
``inspect_github_repo``, ``audit_worktrees``, ``_dirty_inventory``, ``_guarded_cleanup``, ``_branch_housekeeping``,
``tempfile``) through this module at call time, so ``mock.patch("factonio.repos._run_gh", ...)`` reaches every
caller in every submodule.
"""

from __future__ import annotations

# Legacy stdlib/typing names the former ``repos.py`` exposed as module attributes.
import fnmatch as fnmatch
import json as json
import os as os
import re as re
import shutil as shutil
import sqlite3 as sqlite3
import subprocess as subprocess
import tempfile as tempfile  # seam: submodules resolve ``factonio.repos.tempfile`` at call time
import time as time
from contextlib import closing as closing
from pathlib import Path as Path
from typing import Any as Any
from typing import Iterable as Iterable
from typing import Optional as Optional

from ..config.config import (
    DESIGN_APPROVAL_POLICIES,
    DESIGN_PROVIDERS,
    MERGE_POLICIES,
    PUBLISH_POLICIES,
    RIGOR_LEVELS,
    get_repo,
    list_repos,
    load_settings,
    repos_store_lock,
    resolve_publish_policy,
    save_settings,
    single_line,
)
from ..foundation.git_cli import git_err, parse_status_z, run_gh, run_git
from ..metrics import capture_metrics_snapshot
from ..foundation.store_kanban import open_kanban_ro, resolve_kanban_db_path
from ..foundation.validators import (
    OWNER_REPO_RE,
    normalize_repo,
    require_clean_str,
    validate_branch_field,
    validate_default_branch,
    validate_full_sha,
    validate_git_ref_name,
    validate_pr_number,
)
from ..foundation.vocabulary import INACTIVE_CARD_STATUSES, WORKTREE_BUCKETS, scrub_loosening_hints
from . import git_ops, pr_gate, repo_fields, worktrees
from .close_archive import archive_workstream, close_pr
from .gate_refresh import kick_gate_refresh_if_due, refresh_change_gate
from .git_ops import (
    assess_trunk_drift,
    compute_patch_id,
    ensure_worktrees_excluded,
    seed_stacked_branch,
    verify_patch_continuity,
)
from .pr_gate import inspect_pr_gate, inspect_stack_gate
from .publish_change import publish_pr
from .publish_merge import inspect_change_gate, land_change, merge_pr
from .countersign import (
    COUNTERSIGN_OWNER_ONLY_ERROR,
    CountersignConflictError,
    CountersignForgeError,
    CountersignOwnerOnlyError,
    CountersignUnavailableError,
    countersign_change,
    countersign_specialists,
    revoke_countersign,
)
from .registry import (
    SPECIALIST_POLICY_OWNER_ONLY_ERROR,
    RepoNotFoundError,
    SpecialistPolicyConflictError,
    SpecialistPolicyOwnerOnlyError,
    SpecialistPolicyUnavailableError,
    add_repo,
    remove_repo,
    update_repo,
    write_specialist_policy,
)
from .repo_fields import (
    AGENT_EDITABLE_REPO_FIELDS,
    EDITABLE_REPO_FIELDS,
    OWNER_ONLY_REPO_FIELDS,
    owner_only_fields_error,
)
from .repo_github import inspect_github_repo
from .restack import inspect_pr_patch_id, restack_pr, restack_stack
from .worktrees import audit_worktrees, prune_safe_worktrees, strip_regenerable_worktrees

__all__ = [
    "COUNTERSIGN_OWNER_ONLY_ERROR",
    "CountersignConflictError",
    "CountersignForgeError",
    "CountersignOwnerOnlyError",
    "CountersignUnavailableError",
    "countersign_change",
    "countersign_specialists",
    "revoke_countersign",
    "AGENT_EDITABLE_REPO_FIELDS",
    "EDITABLE_REPO_FIELDS",
    "OWNER_ONLY_REPO_FIELDS",
    "WORKTREE_BUCKETS",
    "RepoNotFoundError",
    "SPECIALIST_POLICY_OWNER_ONLY_ERROR",
    "SpecialistPolicyConflictError",
    "SpecialistPolicyOwnerOnlyError",
    "SpecialistPolicyUnavailableError",
    "write_specialist_policy",
    "add_repo",
    "archive_workstream",
    "assess_trunk_drift",
    "audit_worktrees",
    "close_pr",
    "compute_patch_id",
    "ensure_worktrees_excluded",
    "inspect_change_gate",
    "inspect_github_repo",
    "inspect_pr_gate",
    "inspect_pr_patch_id",
    "inspect_stack_gate",
    "kick_gate_refresh_if_due",
    "land_change",
    "merge_pr",
    "normalize_repo",
    "owner_only_fields_error",
    "parse_status_z",
    "prune_safe_worktrees",
    "publish_pr",
    "refresh_change_gate",
    "remove_repo",
    "restack_pr",
    "restack_stack",
    "seed_stacked_branch",
    "strip_regenerable_worktrees",
    "update_repo",
    "verify_patch_continuity",
    # Re-exports of the former ``repos.py`` imports, kept for ``from factonio.repos import ...`` callers.
    "DESIGN_APPROVAL_POLICIES",
    "DESIGN_PROVIDERS",
    "INACTIVE_CARD_STATUSES",
    "MERGE_POLICIES",
    "OWNER_REPO_RE",
    "PUBLISH_POLICIES",
    "RIGOR_LEVELS",
    "capture_metrics_snapshot",
    "get_repo",
    "git_err",
    "list_repos",
    "load_settings",
    "open_kanban_ro",
    "repos_store_lock",
    "require_clean_str",
    "resolve_kanban_db_path",
    "resolve_publish_policy",
    "run_gh",
    "run_git",
    "save_settings",
    "scrub_loosening_hints",
    "single_line",
    "validate_branch_field",
    "validate_default_branch",
    "validate_full_sha",
    "validate_git_ref_name",
    "validate_pr_number",
]

# Patch seams: submodules resolve these names on this module at call time.
_run_gh = git_ops.run_gh_default
_run_git = git_ops.run_git_default
_run_git_ro = git_ops.run_git_ro_default
_graphql_sleep = pr_gate.graphql_sleep_default
_require_clean_str = require_clean_str
_dirty_inventory = worktrees.dirty_inventory
_guarded_cleanup = worktrees.guarded_cleanup
_branch_housekeeping = worktrees.housekeep_branch

# Legacy private names of the former ``repos.py`` that callers and tests still import.
_CLEARABLE_REPO_FIELDS = repo_fields.CLEARABLE_REPO_FIELDS
_validate_publish_policy = repo_fields.validate_publish_policy
_PR_GATE_QUERY = pr_gate.PR_GATE_QUERY
_GateQueryError = pr_gate.GateQueryError
_gate_graphql = pr_gate.gate_graphql
_parse_worktree_porcelain = worktrees.parse_worktree_porcelain
