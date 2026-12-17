"""Canonical decision / result / stage / status / inbox-kind / phase taxonomy served by `GET /v2/meta/taxonomy`
(pure, zero I/O).

The single source of every trail code's label, category and importance: legacy (pre-rename) codes are aliases that
resolve to exactly one canonical entry, and unknown codes get a humanized label instead of an error.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any, NamedTuple, Optional

from ..foundation.vocabulary import ARTIFACT_KEYS, CARD_PHASES, TRAIL_PHASES

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("human", "Human"), ("gate", "Gate"), ("lifecycle", "Lifecycle"), ("verification", "Verification"),
    ("audit", "Audit"), ("system", "System"),
)
IMPORTANCES: tuple[str, ...] = ("routine", "key", "attention")
TONES: tuple[str, ...] = ("ok", "bad", "warn", "info", "muted")
HUMAN_ACTORS = frozenset({"human", "cli"})
OVERRIDE_PREFIX = "override_"
# `evidence.decision_kind` of rows written by `POST /v2/trail/decisions`: notes and corrections never demand attention.
NON_ENACTING_KINDS = frozenset({"note", "correction"})
OVERRIDE_KIND = "override"


class DecisionType(NamedTuple):
    code: str
    label: str
    category: str
    importance: str
    aliases: tuple[str, ...] = ()


DECISION_TYPES: tuple[DecisionType, ...] = (
    DecisionType("change_gate", "Merge Gate check", "gate", "routine", ("pr_gate",)),
    DecisionType("land_change", "Change landed", "gate", "key", ("merge_pr",)),
    DecisionType("publish_change", "Change published", "gate", "key", ("publish_pr",)),
    DecisionType("restack_change", "Change restacked", "gate", "routine", ("restack_pr",)),
    DecisionType("close_change", "Change closed", "gate", "key", ("close_pr",)),
    DecisionType("bootstrap_verify", "Bootstrap verify", "verification", "routine"),
    DecisionType("mechanical_verify", "Mechanical Verification", "verification", "key", ("deterministic_verify",)),
    DecisionType("verify_panel", "Verification panel", "verification", "key"),
    DecisionType("verify_panel_consensus", "Panel consensus", "verification", "key"),
    DecisionType("evaluate_arena", "Arena evaluated", "verification", "key"),
    DecisionType("issue_intake_verify_fix", "Issue fix verified", "verification", "key"),
    DecisionType("skill_eval", "Skill evaluation", "verification", "routine"),
    DecisionType("start_workstream", "Workstream started", "lifecycle", "key"),
    DecisionType("workstream_board", "Workstream board recorded", "lifecycle", "routine"),
    DecisionType("workstream_completed", "Workstream completed", "lifecycle", "key"),
    DecisionType("close_workstream", "Workstream closed", "lifecycle", "key"),
    DecisionType("archive_workstream", "Workstream archived", "lifecycle", "key"),
    DecisionType("pause_workstream", "Workstream paused", "lifecycle", "key"),
    DecisionType("resume_workstream", "Workstream resumed", "lifecycle", "key"),
    DecisionType("spawn_build", "Build spawned", "lifecycle", "routine", ("spawn_implement",)),
    DecisionType("spawn_verify", "Verification spawned", "lifecycle", "routine"),
    DecisionType("spawn_design", "Design spawned", "lifecycle", "routine"),
    DecisionType("skip_design", "Design skipped", "lifecycle", "routine"),
    DecisionType("spawn_arena", "Arena spawned", "lifecycle", "routine"),
    DecisionType("spawn_arena_judge", "Arena judge spawned", "lifecycle", "routine"),
    DecisionType("issue_intake_triage", "Issue triaged", "lifecycle", "routine"),
    DecisionType("approve_design", "Design approved", "human", "key", ("design_approved",)),
    DecisionType("request_design_revision", "Design revision requested", "human", "key",
                 ("design_revision_requested",)),
    DecisionType("countersign_rejection", "Rejection countersigned", "human", "attention"),
    DecisionType("journey_contract_acceptance", "Journey loosening accepted", "human", "attention"),
    DecisionType("harness_approval", "Harness approval", "human", "key"),
    DecisionType("update_repo", "Repository settings updated", "human", "key"),
    DecisionType("note", "Note", "human", "routine"),
    DecisionType("correction", "Correction", "human", "key"),
    DecisionType("accept_risk", "Risk accepted", "human", "attention"),
    DecisionType("override_gate", "Gate override", "human", "attention"),
    DecisionType("escaped_regression", "Escaped regression", "audit", "attention"),
    DecisionType("harness_audit", "Harness audit", "audit", "routine"),
    DecisionType("harness_migrate", "Harness migrated", "system", "routine"),
    DecisionType("intervention_request", "Intervention requested", "system", "routine"),
    DecisionType("blocker_recheck", "Blocker re-checked", "system", "routine"),
)

RESULTS: tuple[tuple[str, str], ...] = (
    ("pass", "ok"), ("merged", "ok"), ("approved", "ok"), ("ready", "ok"), ("published", "ok"), ("clean", "ok"),
    ("decided", "ok"), ("synthesized", "ok"), ("verified_fix", "ok"),
    ("reject", "bad"), ("fail", "bad"), ("blocked", "bad"), ("refused", "bad"), ("error", "bad"),
    ("stalled", "bad"), ("dead_worker", "bad"), ("stop_the_line", "bad"), ("fix_incomplete", "bad"),
    ("no_winner", "bad"), ("proof_failed", "bad"), ("product_regression", "bad"), ("conflict", "bad"),
    ("changes_requested", "bad"),
    ("inconclusive", "warn"), ("escalated", "warn"), ("needs_input", "warn"), ("pending", "warn"),
    ("pivot", "warn"), ("escape", "warn"), ("flaky", "warn"), ("not_reproduced", "warn"), ("tie", "warn"),
    ("harness_gap", "warn"), ("doc_drift", "warn"), ("revoked", "warn"), ("abandoned", "warn"),
    ("spawned", "info"), ("recorded", "info"), ("paused", "info"), ("resumed", "info"), ("queued", "info"), ("countersigned", "info"),
    ("actionable", "info"), ("no_action", "info"), ("superseded", "info"), ("archived", "info"),
    ("skipped", "muted"),
)

STAGES: tuple[tuple[str, str], ...] = (
    ("define_design", "Define/Design"), ("build", "Build"), ("mechanical_verification", "Mechanical Verification"),
    ("ai_verification", "AI Verification"), ("merge_gate", "Merge Gate"),
)
WORKSTREAM_STATUSES: tuple[tuple[str, str], ...] = (
    ("needs_you", "Needs you"), ("attention", "Attention"), ("in_progress", "In progress"), ("waiting", "Waiting"),
    ("done", "Done"),
)
# The phases `POST /v2/trail/decisions` accepts (`TRAIL_PHASES`), Title Case labelled.
PHASES: tuple[tuple[str, str], ...] = tuple((code, code.title()) for code in TRAIL_PHASES)
_CARD_PHASE_WORDS = {"define": "Define", "design": "Design", "build": "Build", "verify-code": "Code Check",
                     "verify-behavior": "Behavior Check", "verify-formal": "Formal Check",
                     "verify-specialist": "Specialist review", "assess": "Retry assessment"}
CARD_PHASES_LABELS: tuple[tuple[str, str], ...] = tuple((code, _CARD_PHASE_WORDS[code]) for code in CARD_PHASES)
INBOX_KINDS: tuple[tuple[str, str], ...] = (
    ("land_change", "Land change"), ("approve_design", "Approve design"), ("approve_harness", "Approve harness"),
    ("reply_blocked", "Blocked card"), ("review_rejection", "Rejected"),
    ("publish_change", "Publish change"), ("audit_finding", "Audit finding"),
    ("specialist_rejection", "Specialist rejection"),
)
MERGE_STATES: tuple[tuple[str, str], ...] = (  # a unit's served ``merge_state`` (`workstream_units.merge_state`)
    ("not_started", "Not started"), ("checking", "Checking"), ("held", "Held"), ("ready", "Ready to merge"),
    ("merged", "Merged"),
)
INBOX_LANES: tuple[tuple[str, str], ...] = (  # `GET /v2/inbox` item ``lane``, in inbox order
    ("needs_you", "Needs you"), ("handled", "Being handled"), ("maintenance", "Maintenance"),
)
INTERVENTION_TYPES: tuple[tuple[str, str], ...] = (  # `GET /v2/inbox` item ``intervention.type``
    ("decision", "Decision"), ("blocker", "Blocker"), ("gate", "Gate"), ("message", "Message"),
)


def _index(types: tuple[DecisionType, ...]) -> dict[str, DecisionType]:
    """Every canonical code and alias -> its entry; ``ValueError`` when any code is claimed twice."""
    index: dict[str, DecisionType] = {}
    for entry in types:
        for code in (entry.code, *entry.aliases):
            if code in index:
                raise ValueError(f"decision code {code!r} is claimed by both {index[code].code!r} and {entry.code!r}")
            index[code] = entry
    return index


_BY_CODE = _index(DECISION_TYPES)
_RESULT_TONE = dict(RESULTS)


class Classification(NamedTuple):
    canonical_code: str
    label: str
    category: str
    importance: str


def humanize(code: str) -> str:
    """``snake_case`` -> ``Sentence case`` (``""`` -> ``Unknown``)."""
    text = " ".join(code.replace("_", " ").split())
    return text[:1].upper() + text[1:] if text else "Unknown"


def _key(code: Any) -> str:
    if not isinstance(code, str):
        raise TypeError(f"code must be a string; got {type(code).__name__}")
    return code.strip().lower()


def canonical_code(code: str) -> str:
    """The canonical code of ``code`` (an alias resolves to its entry; unknown codes are only normalized)."""
    key = _key(code)
    entry = _BY_CODE.get(key)
    return entry.code if entry is not None else key


def classify(code: str, actor: Optional[str] = None, evidence: Optional[Mapping[str, Any]] = None) -> Classification:
    """``(canonical_code, label, category, importance)`` of one trail row.

    Unknown ``override_*`` codes are human attention rows; other unknown codes are ``human`` / ``key`` when written by
    a human or the CLI, else ``system`` / ``routine``. ``evidence.decision_kind`` (written by `POST /v2/trail/decisions`)
    makes an ``override`` a human attention row and keeps a ``note`` / ``correction`` below attention.
    """
    key = _key(code)
    entry = _BY_CODE.get(key)
    if entry is not None:
        canonical, label, category, importance = entry.code, entry.label, entry.category, entry.importance
    elif key.startswith(OVERRIDE_PREFIX):
        canonical, label, category, importance = key, humanize(key), "human", "attention"
    else:
        human = isinstance(actor, str) and actor.strip().lower() in HUMAN_ACTORS
        canonical, label = key, humanize(key)
        category, importance = ("human", "key") if human else ("system", "routine")
    kind = evidence.get("decision_kind") if isinstance(evidence, Mapping) else None
    if kind == OVERRIDE_KIND:
        category, importance = "human", "attention"
    elif isinstance(kind, str) and kind in NON_ENACTING_KINDS:
        category, importance = "human", "key" if importance == "attention" else importance
    return Classification(canonical, label, category, importance)


def classify_result(code: Any) -> tuple[str, str]:
    """``(label, tone)`` of a trail ``result`` (unknown -> humanized and ``muted``; empty -> ``No result``)."""
    key = code.strip().lower() if isinstance(code, str) else ""
    if not key:
        return "No result", "muted"
    return humanize(key), _RESULT_TONE.get(key, "muted")


def _labelled(pairs: tuple[tuple[str, str], ...]) -> list[dict[str, str]]:
    return [{"code": code, "label": label} for code, label in pairs]


def _payload_body() -> dict[str, Any]:
    return {
        "decision_types": [
            {"code": t.code, "label": t.label, "category": t.category, "importance": t.importance,
             "aliases": list(t.aliases)}
            for t in DECISION_TYPES
        ],
        "results": [{"code": code, "label": humanize(code), "tone": tone} for code, tone in RESULTS],
        "categories": _labelled(CATEGORIES),
        "stages": _labelled(STAGES),
        "workstream_statuses": _labelled(WORKSTREAM_STATUSES),
        "inbox_kinds": _labelled(INBOX_KINDS),
        "inbox_lanes": _labelled(INBOX_LANES),
        "merge_states": _labelled(MERGE_STATES),
        "intervention_types": _labelled(INTERVENTION_TYPES),
        "phases": _labelled(PHASES),
        "card_phases": _labelled(CARD_PHASES_LABELS),
        "evidence_keys": list(ARTIFACT_KEYS),  # the evidence keys that name a verifiable artifact (close a finding)
    }


def taxonomy_payload() -> dict[str, Any]:
    """The `GET /v2/meta/taxonomy` body; ``version`` is a content digest, so it changes only with the taxonomy."""
    body = _payload_body()
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"version": digest[:16], **body}
