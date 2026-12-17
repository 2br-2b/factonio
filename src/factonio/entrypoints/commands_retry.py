"""`hermes factonio retry-decision`: the owner records one Retry-limit decision on a Unit's done assessment Card."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config.config import in_worker_context
from ..orchestrator.retry_limit import record_retry_decision
from ..verification.retry_assessment import OUTCOMES
from .commands_common import emit_error_and_exit, emit_json


def build_retry_decision_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository (slug or owner/name).")
    p.add_argument("--workstream", required=True, help="The Workstream of the Unit.")
    p.add_argument("--unit", default=None, help="The Unit slug (omit for the Workstream's implicit Unit).")
    p.add_argument("--assessment", required=True, metavar="CARD_ID",
                   help="The Unit's newest assessment Card, done with a valid outcome.")
    p.add_argument("--choice", required=True, choices=OUTCOMES, help="The owner's one decision.")
    p.add_argument("--why", required=True, help="The owner's reason (recorded on the Decision Trail).")
    p.add_argument("--confirm", action="store_true", help="Record the decision (without it nothing is recorded).")
    return p


def handle_retry_decision(args: Any, as_json: bool, plugin_dir: Path) -> None:
    if in_worker_context():
        emit_error_and_exit("`hermes factonio retry-decision` is owner-only: run it outside the factonio worker profile "
                            "and outside any Kanban worker run (HERMES_KANBAN_TASK).", as_json)
    if not args.confirm:
        emit_error_and_exit("retry-decision needs --confirm (the owner's explicit decision); nothing was recorded",
                            as_json)
    try:
        res = record_retry_decision(args.repo, args.workstream, args.unit, args.assessment, args.choice, args.why,
                                    actor="cli")
    except (PermissionError, ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        print(f"Recorded Retry-limit decision {res['decision_id']}: {res['choice']} on assessment "
              f"{res['assessment_card_id']}.")
