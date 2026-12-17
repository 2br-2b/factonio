"""Retry limit (Thin Shell): the Build guard at the Retry limit, the one assessment Card it spawns and the owner's
recorded ``retry_limit_decision``. Every decision is `verification.retry_assessment`'s; this module gathers rows."""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping, Optional

from ..config.config import PLUGIN_ID, WORKER_PROFILE, in_worker_context, resolve_repo_max_retries, spec_file_path
from ..foundation.registries import resolve_repo_forge_id
from ..foundation.store_kanban import (
    create_workstream_task, find_idempotent_task, open_board, query_workstream_cards, read_task_row,
    resolve_calling_session_id, resolve_kanban_db_path,
)
from ..foundation.validators import validate_workstream_slug
from ..foundation.vocabulary import ASSESS_PHASE
from ..trail import log_decision_once, query_decisions_in_append_order, record_transition
from ..verification.findings_ledger import (
    build_findings_ledger, newest_round_has_evidence, render_findings_ledger, unfinished_verify_cards, unit_builds,
)
from ..verification.panel import (
    card_targets, check_unit_retry_budget, classify_phase_from_card, summarize_unit_retries,
)
from ..verification.retry_assessment import (
    ASSESS_SKILL, OUTCOMES, RETRY_LIMIT_DECISION, assessment_awaiting, assessment_idempotency_key,
    assessment_metadata, bound_decision, can_assess, change_diff_command, decision_binding_failures,
    ledger_open_code_ids,
    newest_assessment, parse_amendment_stamp, render_assessment_card, render_fix_inventory, retry_allowance,
    retry_choice_failures,
)
from .common import facade, optional_unit, phase_model_kwargs, require_unit_stamp, unit_field, unit_line
from .guards import linked_cards, mechanical_receipts, restricted_scenario_names, unit_label

OWNER_SURFACES = ("`hermes factonio retry-decision <repo> --workstream W [--unit U] --assessment <card_id> --choice "
                  "<choice> --why <text> --confirm` or the approval-gated `factonio_record_retry_decision` tool")


class RetryLimitReached(ValueError):
    """A Build refused at the Unit's Retry limit; ``retry_limit`` is the tool's structured refusal."""

    def __init__(self, message: str, retry_limit: dict[str, Any]) -> None:
        super().__init__(message)
        self.retry_limit = retry_limit


def retry_decision_rows(workstream: str) -> list[dict[str, Any]]:
    """The Workstream's ``retry_limit_decision`` rows in Decision Trail append order; ``ValueError`` if unreadable."""
    try:
        return query_decisions_in_append_order((RETRY_LIMIT_DECISION,), workstream=workstream)
    except (sqlite3.Error, OSError, ValueError):
        raise ValueError("trail.db is unreadable; the Unit's Retry-limit decision cannot be read.") from None


def _amendment_done(tasks: list[dict[str, Any]], decision: Optional[Mapping[str, Any]]) -> bool:
    return decision is not None and any(
        str(t.get("status") or "").strip().lower() == "done" and parse_amendment_stamp(t.get("body")) == decision["id"]
        for t in tasks)


def _fix_inventory(decision: Mapping[str, Any], runs: Mapping[str, Any]) -> str:
    if decision["choice"] != "complete_fix":
        return ""
    meta = assessment_metadata(runs.get(decision["assessment_card_id"]))
    return render_fix_inventory(meta.get("inventory") or [], decision["why"])


def guard_retry_limit(workstream: str, board: Optional[str], repo: Mapping[str, Any], unit: Optional[str],
                      tasks: list[dict[str, Any]], runs: Mapping[str, Any]) -> dict[str, Any]:
    """Allow another Build of ``unit`` or raise `RetryLimitReached` (spawning the one assessment Card at the limit).

    Returns ``{entry, decision_id, fix_inventory}``: the Unit's retry entry, the governing decision the Build is
    stamped with (``None`` under the plain budget) and the ``## Fix Inventory`` a ``complete_fix`` Build carries.
    Must run under `kanban_spawn_lock`.
    """
    limit = resolve_repo_max_retries(repo)
    entry = summarize_unit_retries(tasks, runs, max_retries=limit, implicit_unit=True)["by_unit"].get(unit)
    builds = unit_builds(tasks, unit)
    decision = bound_decision(retry_decision_rows(workstream), repo=repo, workstream=workstream, unit=unit,
                              tasks=tasks, runs=runs) if builds else None
    verdict = retry_allowance(builds, limit, decision, _amendment_done(tasks, decision),
                              budget=check_unit_retry_budget(entry, limit), runs=runs)
    if verdict["allowed"]:
        return {"entry": entry, "decision_id": verdict["decision_id"],
                "fix_inventory": _fix_inventory(decision, runs) if decision else ""}
    payload = {"unit": unit, "retries_used": (entry or {}).get("retries") or 0, "max_retries": limit,
               "assessment_task_id": None, "decision_id": verdict["decision_id"], "awaiting": verdict["awaiting"]}
    if verdict["limit"]:
        payload.update(_assessment_state(workstream, board, repo, unit, tasks, runs, builds, payload))
    raise RetryLimitReached(_refusal_message(unit, verdict["reason"], payload), payload)


def _refusal_message(unit: Optional[str], reason: str, payload: Mapping[str, Any]) -> str:
    awaiting = payload["awaiting"]
    nxt = {
        "verify": "finish verifying the Unit's newest Build first; then the Retry limit spawns one assessment Card",
        "assessment": f"the assessment Card {payload['assessment_task_id']} decides the outcome first",
        "owner_decision": f"the owner records a Retry-limit decision on assessment {payload['assessment_task_id']} "
                          f"with {OWNER_SURFACES}; nothing proceeds without it",
        "amendment": "a Build waits for the done amendment Card of the owner's decision",
        "none": "no Build follows this decision",
    }[awaiting]
    return (f"{unit_label(unit)}: {reason} (retries used: {payload['retries_used']}, max_retries: "
            f"{payload['max_retries']}). No Build Card was created: {nxt}.")


def _assessment_state(workstream: str, board: Optional[str], repo: Mapping[str, Any], unit: Optional[str],
                      tasks: list[dict[str, Any]], runs: Mapping[str, Any], builds: list[dict[str, Any]],
                      payload: Mapping[str, Any]) -> dict[str, Any]:
    """``{awaiting, assessment_task_id}`` at the limit: ``verify`` with nothing to assess yet, else the one Card."""
    linked, receipts = linked_cards(board, tasks), mechanical_receipts(workstream)
    newest = builds[-1] if builds else None
    if newest is None or not can_assess(newest, has_evidence=newest_round_has_evidence(linked, runs, receipts, unit=unit),
                                        unfinished=unfinished_verify_cards(tasks, unit)):
        return {"awaiting": "verify"}
    key = assessment_idempotency_key(workstream, unit, str(newest["id"]))
    card_id = find_idempotent_task(resolve_kanban_db_path(board), key)
    if card_id is None:
        ledger = render_findings_ledger(
            build_findings_ledger(linked, runs, receipts, unit=unit,
                                  restricted_names=restricted_scenario_names(workstream)),
            retry_number=int(payload["retries_used"]), max_retries=payload["max_retries"])
        card_id = _spawn_assessment(workstream, board, repo, unit, builds, runs, ledger, key, payload)
    status = next((t.get("status") for t in tasks if str(t.get("id")) == card_id), None)
    return {"awaiting": assessment_awaiting(status), "assessment_task_id": card_id}


def _spawn_assessment(workstream: str, board: Optional[str], repo: Mapping[str, Any], unit: Optional[str],
                      builds: list[dict[str, Any]], runs: Mapping[str, Any], ledger: str, key: str,
                      payload: Mapping[str, Any]) -> str:
    slug, newest = str(repo["slug"]), builds[-1]
    pr, local = card_targets(newest, list(runs.get(newest["id"]) or []))
    header = {
        "full_repo": repo["repo"], "repo_path": repo["path"], "workstream": workstream, "unit_line": unit_line(unit),
        "retries_used": payload["retries_used"], "max_retries": payload["max_retries"],
        "spec_path": spec_file_path(workstream),
        "diff_command": change_diff_command(pr, local, forge=resolve_repo_forge_id(repo), repo_path=str(repo["path"]),
                                            default_branch=str(repo.get("default_branch") or "main")),
    }
    body = render_assessment_card(header=header, builds=[(str(b["id"]), str(b.get("title") or "")) for b in builds],
                                  ledger=ledger)
    require_unit_stamp(body, unit, "Generated assessment Card body")
    title = f"[assess] Retry limit: {unit or workstream}"[:120]
    model = phase_model_kwargs("define", slug)
    session_id = resolve_calling_session_id(None)
    with open_board(board) as conn:
        task_id = create_workstream_task(
            conn, title=title, body=body, assignee=WORKER_PROFILE, created_by=PLUGIN_ID, workspace_kind="scratch",
            project_id="", workstream=workstream, idempotency_key=key, skills=[ASSESS_SKILL],
            model_override=model["model_override"], provider_override=model["provider_override"],
            reasoning_effort=model["reasoning_effort"], goal_mode=False, session_id=session_id, board=board,
            completion_contract="local-only",
        )
        facade().auto_subscribe_task(conn, task_id, session_id=session_id)
    record_transition("spawn_assessment", workstream=workstream, repo_slug=slug, phase="build", card_id=task_id,
                      why=f"Retry limit reached at {payload['retries_used']} of {payload['max_retries']} retries",
                      evidence={"idempotency_key": key, "newest_build_id": str(newest["id"]),
                                "retries_used": payload["retries_used"], "max_retries": payload["max_retries"],
                                **unit_field(unit)},
                      result="spawned")
    return task_id


# --- Owner decision -----------------------------------------------------------------------------------------------


def load_assessment_card(card_id: str) -> Optional[dict[str, Any]]:
    """The Card ``card_id`` (read-only) when it is an assessment Card, else ``None`` (also with no `kanban.db`)."""
    card = read_task_row(resolve_kanban_db_path(None), card_id, "id, title, body, skills")
    return card if card is not None and classify_phase_from_card(card) == ASSESS_PHASE else None


def _decision_inputs(workstream: Any, unit: Any, assessment_card_id: Any, choice: Any, why: Any
                     ) -> tuple[Optional[str], str, str]:
    validate_workstream_slug(workstream)
    clean_unit = optional_unit(unit)
    if choice not in OUTCOMES:
        raise ValueError(f"choice must be exactly one of {', '.join(OUTCOMES)}")
    if not isinstance(why, str) or not why.strip():
        raise ValueError("why must be a non-blank string")
    if not isinstance(assessment_card_id, str) or not assessment_card_id.strip():
        raise ValueError("assessment_card_id must be a non-blank Card id")
    return clean_unit, assessment_card_id.strip(), why.strip()


def _require_decidable(tasks: list[dict[str, Any]], runs: Mapping[str, Any], unit: Optional[str], card_id: str,
                       choice: str) -> None:
    """``ValueError`` unless ``card_id`` is the Unit's newest assessment Card, ``done``, with a valid outcome that
    backs ``choice`` (`retry_choice_failures`)."""
    card = newest_assessment(tasks, unit)
    if card is None or str(card["id"]) != card_id:
        newest = card["id"] if card else "none"
        raise ValueError(f"{card_id} is not the newest assessment Card of {unit_label(unit)} (newest: {newest})")
    if str(card.get("status") or "").strip().lower() != "done":
        raise ValueError(f"assessment Card {card_id} is not done (status {card.get('status')!r})")
    failures = retry_choice_failures(assessment_metadata(runs.get(card["id"])), ledger_open_code_ids(card.get("body")),
                                     choice)
    if failures:
        raise ValueError(f"assessment Card {card_id} holds no valid outcome for {choice}: {'; '.join(failures)}")


def _not_yet_decided(card_id: str) -> Any:
    def existing(conn: sqlite3.Connection) -> Optional[str]:
        row = conn.execute("SELECT id FROM decisions WHERE decision = ? AND card_id = ? LIMIT 1",
                           (RETRY_LIMIT_DECISION, card_id)).fetchone()
        if row is not None:
            raise ValueError(f"the owner already decided on assessment Card {card_id} ({row[0]}); it is decided once")
        return None
    return existing


def validate_retry_decision(repo_spec: Any, workstream: Any, unit: Any, assessment_card_id: Any, choice: Any,
                            why: Any, *, board: Optional[str] = None) -> dict[str, Any]:
    """The ``retry_limit_decision`` row the owner would record (``repo_slug``, ``why``, ``evidence``), read-only.

    ``ValueError`` unless it names the Unit's newest ``done`` assessment Card and binds exactly to the Repository,
    Workstream and Unit that Card is stamped for, with a choice its outcome backs (`decision_binding_failures`).
    """
    clean_unit, card_id, clean_why = _decision_inputs(workstream, unit, assessment_card_id, choice, why)
    repo = facade().get_repo(repo_spec)
    if repo is None:
        raise ValueError(f"Repository {repo_spec!r} is not registered with Factonio.")
    status, tasks, runs = query_workstream_cards(resolve_kanban_db_path(board), workstream=workstream)
    if status != "ok":
        raise ValueError(f"kanban.db is {status}; the assessment Card cannot be read.")
    _require_decidable(tasks, runs, clean_unit, card_id, choice)
    limit = resolve_repo_max_retries(repo)
    entry = summarize_unit_retries(tasks, runs, max_retries=limit, implicit_unit=True)["by_unit"].get(clean_unit)
    row = {"id": "pending", "decision": RETRY_LIMIT_DECISION, "repo_slug": str(repo["slug"]), "why": clean_why,
           "evidence": {"schema": 1, "workstream": workstream, "unit": clean_unit, "assessment_card_id": card_id,
                        "choice": choice, "retries_used": (entry or {}).get("retries") or 0, "max_retries": limit}}
    failures = decision_binding_failures(row, repo=repo, workstream=workstream, unit=clean_unit, tasks=tasks, runs=runs)
    if failures:
        raise ValueError(f"the decision does not bind to assessment Card {card_id}: {'; '.join(failures)}")
    return row


def record_retry_decision(repo_spec: Any, workstream: Any, unit: Any, assessment_card_id: Any, choice: Any, why: Any,
                          *, actor: str, board: Optional[str] = None) -> dict[str, Any]:
    """Record the owner's one ``retry_limit_decision`` that `validate_retry_decision` accepts.

    Owner-only (``PermissionError`` in a worker); every refusal (``ValueError``) writes nothing.
    """
    if in_worker_context():
        raise PermissionError(f"the Retry-limit decision is owner-only and refused in the factonio worker profile and "
                              f"Kanban worker runs; the owner runs {OWNER_SURFACES}.")
    pending = validate_retry_decision(repo_spec, workstream, unit, assessment_card_id, choice, why, board=board)
    evidence = pending["evidence"]
    card_id, clean_unit = evidence["assessment_card_id"], evidence["unit"]
    row, _ = log_decision_once(RETRY_LIMIT_DECISION, existing=_not_yet_decided(card_id), workstream=workstream,
                               repo_slug=pending["repo_slug"], phase="build", card_id=card_id, actor=actor,
                               why=pending["why"], evidence=evidence, result="recorded")
    return {"ok": True, "decision_id": row["id"], "choice": choice, "assessment_card_id": card_id,
            "workstream": workstream, **unit_field(clean_unit)}
