"""Read-only inputs of a new Code Check / Behavior Check Card: its lane's ``## Prior Findings`` and the Retry-round
public-surface rule (kanban.db reads only; the rules live in `verification.findings_ledger`)."""

from __future__ import annotations

from typing import Any, Callable, Optional

from ..foundation.store_kanban import query_workstream_cards, resolve_kanban_db_path
from ..verification.findings_ledger import (
    VERIFY_LANES, build_card_count, build_findings_ledger, completed_verdict_lanes, parse_prior_findings_stamp,
    prior_findings, prior_findings_stamp, recorded_findings, render_prior_findings, surface_rule_section,
    verdict_report_section,
)
from .guards import linked_cards, restricted_scenario_names, unit_label


def verify_round_inputs(workstream: str, board: Optional[str], unit: Optional[str]) -> dict[str, Any]:
    """``{"code" | "behavior": open prior entries (each with its ``recorded`` finding) or None, "builds": n}`` for ``unit`` (``None``: the implicit Unit).

    A lane gets a list (possibly empty) only when the Unit already has a completed Verdict of that lane; ``None``
    means its Cards carry no Prior Findings. An unreadable `kanban.db` or parent-link table refuses (``ValueError``)
    before any Verify Card or `spawn_verify` row exists.
    """
    status, tasks, runs = query_workstream_cards(resolve_kanban_db_path(board), workstream=workstream)
    if status == "unreadable":
        raise ValueError(f"{unit_label(unit)}: kanban.db is unreadable; the Verify Cards' Prior Findings cannot be "
                         "assembled.")
    lanes = completed_verdict_lanes(tasks, runs, unit=unit) & set(VERIFY_LANES)
    out: dict[str, Any] = {"code": None, "behavior": None, "builds": build_card_count(tasks, unit)}
    if lanes:
        cards = linked_cards(board, tasks)
        ledger = build_findings_ledger(cards, runs, [], unit=unit, restricted_names=restricted_scenario_names(workstream))
        recorded = recorded_findings(cards, runs, unit=unit)
        out.update({lane: prior_findings(ledger, lane, recorded) for lane in lanes})
    return out


def lane_additions(inputs: dict[str, Any], lane: str) -> tuple[str, str]:
    """``(header stamp line, trailing sections)`` a ``lane`` Card adds: the Prior findings stamp and section when the
    lane has earlier Verdicts, plus (Code Check, Retry round) the public-surface rule."""
    entries = inputs.get(lane)
    stamp, sections = ("", "") if entries is None else (prior_findings_stamp(entries), render_prior_findings(entries))
    if lane == "code" and inputs.get("builds", 0) > 1:
        sections += surface_rule_section(inputs["builds"])
    return stamp, sections


def lane_body(inputs: dict[str, Any], lane: str, header_body: Callable[[str], str], tail: str) -> str:
    """A ``lane`` Verify Card body: ``header_body(prior stamp line)`` + ``tail``, then the `## Verdict Report` and the
    lane's additions (`lane_additions`); the stamp must parse back (`require_prior_stamp`)."""
    stamp, sections = lane_additions(inputs, lane)
    body = header_body(stamp) + tail + verdict_report_section(lane) + sections
    require_prior_stamp(body, inputs, lane)
    return body


def require_prior_stamp(body: str, inputs: dict[str, Any], lane: str) -> None:
    """A generated Card body must parse back to exactly the ids, kinds and severities it lists, before any Card
    exists."""
    entries = inputs.get(lane)
    expected = None if entries is None else {e["id"]: (e["kind"], e["severity"]) for e in entries}
    if parse_prior_findings_stamp(body) != expected:
        raise ValueError("Generated Verification card body: the Prior findings stamp does not parse back.")
