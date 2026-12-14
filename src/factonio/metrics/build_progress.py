"""Pure decision core of a running Build Card's ``build_progress`` evidence (zero I/O, no clock).

Maps the read-only worktree evidence the status shell gathers (`metrics.build_progress_evidence`) to one of five
states, its fixed label and caveat, sorted reason codes and a clock-free ``key``. The state reports what the worktree
holds for the open run; it never judges a stall, and heartbeats are not an input.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from ..foundation.vocabulary import scrub_public
from ..harness.journey_receipt import receipt_base_ref
from ..verification.panel_parts.stamps import card_header_block

LABELS: dict[str, tuple[str, str]] = {
    "no_changes": (
        "Active · no deliverable observed",
        "Not evidence of a stall: reproduction, benchmarks and reading leave the same state.",
    ),
    "inherited_changes_only": (
        "Active · no deliverable observed in this run (inherited work present)",
        "Not evidence of a stall: waiting on checks and reading leave the same state.",
    ),
    "changes_this_run": (
        "Active · changes observed in this run",
        "Not evidence of progress on the requested deliverable: any change in the worktree counts.",
    ),
    "changes_unattributed": (
        "Active · changes present, run attribution unavailable",
        "Changes exist, but no reliable start reference shows whether this run made them.",
    ),
    "unknown": (
        "Active · progress evidence unavailable",
        "Evidence could not be read; this is neither progress nor a stall.",
    ),
}
UNKNOWN_REASONS = frozenset({"run_unresolved", "workspace_unavailable", "repository_unregistered", "base_unresolved",
                             "git_failed"})
START_REFERENCES = frozenset({"worktree_created", "reflog"})
_STAMP_RE = {
    name: re.compile(rf"^- {label}: `([^`\n]+)`", re.MULTILINE)
    for name, label in (("repo", "Repository"), ("target", "Target base branch"), ("default", "Default branch"))
}


def card_stamps(body: Any) -> tuple[Optional[str], Optional[str]]:
    """``(Repository, base branch)`` stamped in the trusted Card header: ``- Target base branch:`` wins over
    ``- Default branch:``; free text below the header never counts."""
    header = card_header_block(body)
    found = {name: m.group(1).strip() if (m := rx.search(header)) else None for name, rx in _STAMP_RE.items()}
    return found["repo"], found["target"] or found["default"]


def start_reference(entries: list[tuple[str, str, int]], started_at: int, prior_run_started_at: Optional[int] = None,
                    ) -> tuple[Optional[str], Optional[str]]:
    """``(kind, start commit)`` from the worktree's HEAD history (``(old id, new id, epoch)``, oldest first).

    ``worktree_created``: the oldest entry creates the worktree (null old id) no earlier than the run start, and every
    earlier run of the Card started before that second (else an earlier run may have created it). Otherwise
    ``reflog``: the newest entry at or before the run start. Else ``(None, None)``.
    """
    if entries and set(entries[0][0]) == {"0"} and entries[0][2] >= started_at and (
            prior_run_started_at is None or prior_run_started_at < entries[0][2]):
        return "worktree_created", entries[0][1]
    before = [new for _old, new, ts in entries if ts <= started_at]
    return ("reflog", before[-1]) if before else (None, None)


def base_ref(forge: str, base: str) -> str:
    """The ref a Card's base resolves from in its worktree (`receipt_base_ref`: local branch on ``local``)."""
    return receipt_base_ref(forge, base)


@dataclass(frozen=True)
class BuildEvidence:
    """Plain values read for one running Build Card; ``unreadable`` names the first evidence step that failed."""

    card_id: str
    run_id: Optional[int] = None
    unreadable: Optional[str] = None
    head: Optional[str] = None
    base: Optional[str] = None
    commits_beyond_base: Optional[int] = None
    uncommitted_paths: Optional[int] = None
    start_reference: Optional[str] = None
    branch_changed_since_start: Optional[bool] = None
    diff_id: Optional[str] = None
    milestone_at: Optional[int] = None


def _unknown_reason(ev: BuildEvidence) -> Optional[str]:
    """The single ``unknown`` reason code, or ``None`` when every required input was read (rule 1)."""
    if ev.run_id is None:
        return "run_unresolved"
    if ev.unreadable is not None:
        return ev.unreadable if ev.unreadable in UNKNOWN_REASONS else "git_failed"
    if not isinstance(ev.commits_beyond_base, int) or not isinstance(ev.uncommitted_paths, int):
        return "git_failed"
    if ev.start_reference is not None and ev.branch_changed_since_start is None:
        return "git_failed"
    return None


def _attributed(ev: BuildEvidence) -> tuple[str, list[str]]:
    """Rules 2-7 for fully read evidence: ``(state, attribution reason codes)``."""
    created = ["worktree_created_by_run"] if ev.start_reference == "worktree_created" else []
    if ev.commits_beyond_base == 0 and ev.uncommitted_paths == 0:
        return "no_changes", created
    if ev.start_reference is None:
        return "changes_unattributed", ["start_reference_missing"]
    if ev.branch_changed_since_start:
        return "changes_this_run", ["branch_changed_since_start", *created]
    if ev.uncommitted_paths:
        return ("changes_this_run", created) if created else ("changes_unattributed", ["uncommitted_not_attributable"])
    return "inherited_changes_only", ["branch_unchanged_since_start", *created]


def _presence(ev: BuildEvidence) -> list[str]:
    return [
        "commits_beyond_base" if ev.commits_beyond_base else "no_commits_beyond_base",
        "uncommitted_changes" if ev.uncommitted_paths else "clean_worktree",
    ]


def progress_key(card_id: str, run_id: Optional[int], state: str, reasons: list[str], ev: BuildEvidence,
                 milestone: Optional[dict[str, Any]]) -> str:
    """``bp_`` + 16 hex of the canonical identity; ``head`` and the clock are excluded."""
    identity = [card_id, run_id, state, reasons, ev.commits_beyond_base, ev.uncommitted_paths, ev.diff_id, milestone]
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "bp_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_progress(ev: BuildEvidence) -> dict[str, Any]:
    """The public ``build_progress`` object of one running Build Card (state table: first match wins)."""
    unknown = _unknown_reason(ev)
    if unknown is not None:
        state, reasons = "unknown", [unknown]
    else:
        state, attribution = _attributed(ev)
        reasons = sorted([*_presence(ev), *attribution])
    milestone = {"kind": "worker_comment", "at": ev.milestone_at} if ev.milestone_at is not None else None
    label, caveat = LABELS[state]
    evidence = {
        "head": ev.head[:12] if ev.head else None,
        "base": ev.base,
        "commits_beyond_base": ev.commits_beyond_base,
        "uncommitted_paths": ev.uncommitted_paths,
        "start_reference": ev.start_reference if ev.start_reference in START_REFERENCES else None,
        "branch_changed_since_start": ev.branch_changed_since_start,
    }
    return scrub_public({
        "state": state,
        "label": label,
        "caveat": caveat,
        "run_id": ev.run_id,
        "reasons": reasons,
        "evidence": evidence,
        "milestone": milestone,
        "key": progress_key(ev.card_id, ev.run_id, state, reasons, ev, milestone),
    })
