"""Retry-limit agent surfaces: the approval-gated ``factonio_record_retry_decision`` tool, its ``pre_tool_call``
gate, and the ``kanban_complete`` gate of the read-only assessment Card. Policy lives in `verification.retry_assessment`
and `orchestrator.retry_limit`; this module only binds arguments and renders directives."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Callable, Optional

from ..config.config import in_worker_context, is_worker_profile
from ..orchestrator.retry_limit import (
    OWNER_SURFACES, load_assessment_card, record_retry_decision, validate_retry_decision,
)
from ..verification.retry_assessment import OUTCOMES, assessment_handoff_failures, ledger_open_code_ids
from .agent_tools_common import completion_metadata, UNIT_SCHEMA
from .agent_tools_policy import approve_directive, decide_policy_gate, registered_entry

RECORD_RETRY_DECISION = "factonio_record_retry_decision"
_DECISION_FIELDS = ("workstream", "assessment_card_id", "choice", "why")

RECORD_RETRY_DECISION_DESCRIPTION = (
    "Record the owner's one Retry-limit decision for a Unit after its assessment Card is done: `choice` is "
    "complete_fix, different_approach, spec_conflict or verification_problem, with the owner's `why`. Always asks the "
    "human to approve exactly these arguments; refused in workers, with approvals off, under YOLO or unattended."
)
RECORD_RETRY_DECISION_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "description": "Registered Repository slug or 'owner/repo'."},
        "workstream": {"type": "string", "description": "Workstream slug."},
        "unit": {**UNIT_SCHEMA, "description": "Unit slug; omit for the Workstream's implicit Unit."},
        "assessment_card_id": {"type": "string", "description": "The Unit's newest, done assessment Card id."},
        "choice": {"type": "string", "enum": list(OUTCOMES), "description": "The owner's choice."},
        "why": {"type": "string", "description": "The owner's reason, recorded on the Decision Trail."},
    },
    "required": ["repo", "workstream", "assessment_card_id", "choice", "why"],
}


def decision_key(args: Any) -> Optional[tuple[Any, ...]]:
    """Every effect-bearing argument of one call (``None``: fail closed on a missing or non-string one)."""
    if not isinstance(args, Mapping) or ("unit" in args and not isinstance(args["unit"], str)):
        return None
    entry = registered_entry(args.get("repo"))
    values = [args.get(f) for f in _DECISION_FIELDS]
    if entry is None or not all(isinstance(v, str) and v.strip() for v in values):
        return None
    return (RECORD_RETRY_DECISION, str(entry["slug"]), values[0], values[1], args.get("unit"), *values[2:])


def _approval_message(key: tuple[Any, ...]) -> str:
    _, slug, workstream, card_id, unit, choice, why = key
    return (f"Record the owner's Retry-limit decision {choice} for {unit or 'the implicit Unit'} of Workstream "
            f"{workstream} in {slug} on assessment Card {card_id}, why: {why!r}.")


def _block_reason(is_worker: bool, decision: str) -> str:
    if is_worker:
        return "is owner-only and refused in the factonio worker profile and Kanban worker runs"
    if decision != "approve":
        return "needs a human approval but this session has approvals off, YOLO active or no interactive human"
    return "needs a registered repo and non-blank workstream, assessment_card_id, choice and why (unit a string)"


def _refusal(args: Mapping[str, Any]) -> Optional[str]:
    try:
        validate_retry_decision(args["repo"], args["workstream"], args.get("unit"), args["assessment_card_id"],
                                args["choice"], args["why"])
    except ValueError as exc:
        return str(exc)
    return None


def retry_decision_gate(ctx: Any, args: Any, *, approvals_off: bool, yolo: bool, interactive_human: bool,
                        register: Callable[[str, tuple[Any, ...]], None]) -> dict[str, Any]:
    """``pre_tool_call`` directive: ``block`` in workers, whenever no human can approve and for a decision that does
    not bind to its assessment Card (`validate_retry_decision`), else ``approve`` with a non-authorizing pending
    escalation (``register``) for exactly these arguments (the tool always asks)."""
    is_worker = is_worker_profile(ctx)
    decision = decide_policy_gate(is_worker=is_worker, policy="ask", approvals_off=approvals_off, yolo=yolo,
                                  interactive_human=interactive_human)
    key = decision_key(args)
    if decision != "approve" or key is None:
        return {"action": "block", "message": f"BLOCKED: {RECORD_RETRY_DECISION} {_block_reason(is_worker, decision)}. "
                                              f"The owner runs {OWNER_SURFACES}."}
    refusal = _refusal(args)
    if refusal is not None:
        return {"action": "block", "message": f"BLOCKED: {RECORD_RETRY_DECISION} refused, nothing was recorded: "
                                              f"{refusal}."}
    return approve_directive(key, _approval_message(key), register)


def record_approved_decision(args: dict[str, Any], consume: Callable[[tuple[Any, ...]], bool]) -> dict[str, Any]:
    """The tool handler: refuse workers, then record only what a consumed one-shot human approval names."""
    if in_worker_context():
        raise PermissionError(f"{RECORD_RETRY_DECISION} is owner-only and refused in workers; the owner runs "
                              f"{OWNER_SURFACES}.")
    key = decision_key(args)
    if key is None or not consume(key):
        raise PermissionError(f"{RECORD_RETRY_DECISION} refused: no human approval was granted for exactly these "
                              "arguments (approvals are one-shot and expire); nothing was recorded.")
    return record_retry_decision(args["repo"], args["workstream"], args.get("unit"), args["assessment_card_id"],
                                 args["choice"], args["why"], actor="human")


def assessment_handoff_directive(args: Any) -> Optional[dict[str, Any]]:
    """``pre_tool_call`` directive for ``kanban_complete`` of the worker's own assessment Card: block until its
    metadata holds a valid outcome (`retry_assessment.assessment_handoff_failures`); ``None`` for any other Card."""
    card_id = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    card = load_assessment_card(card_id) if card_id else None
    if card is None:
        return None
    failures = assessment_handoff_failures(completion_metadata(args), ledger_open_code_ids(card.get("body")))
    if not failures:
        return None
    return {"action": "block", "message": (
        "BLOCKED: kanban_complete of a Retry-limit assessment Card needs metadata with exactly one outcome, its why, "
        f"a recommendation and, for complete_fix, the full inventory: {'; '.join(failures)}. Fix the metadata and "
        "retry kanban_complete.")}
