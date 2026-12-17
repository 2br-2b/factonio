"""`/v2` workstream unit actions and retry facts (pure): land / publish / countersign / revoke / refresh / recheck
eligibility and the reasons a unit cannot land. Zero I/O.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from ..metrics.workstream_summary import (
    can_publish,
    chrono_key,
    countersign_target,
    design_awaiting,
    local_target_landed,
    norm_phase,
    publish_target,
    unit_change,
    unit_head,
    unit_rounds,
)
from . import actions
from .served import served_text
from .workstream_units import Card, Policy, WorkstreamFacts, gate_green, safe_card_id, served_panel_id, specialist_hold


_PENDING_STATUSES = frozenset({"running", "ready", "todo"})


# --- actions --------------------------------------------------------------------------------------------------


def land_block_reason(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]], merge_policy: str
                      ) -> Optional[str]:
    """Why the unit cannot be landed from here, else ``None`` (verified or its failing round countersigned by the
    owner, Merge Gate green at head, policy ``ask``)."""
    if unit["state"] not in ("done", "countersigned"):
        return f"The unit is not ready to land ({unit['badge']})."
    if gate is None:
        return "No Merge Gate snapshot at the unit's head yet."
    if (state := gate["snapshot"].get("state")) in ("merged", "closed"):
        return f"The Change was {state} on the forge."
    if gate["stale"]:
        return "The Merge Gate snapshot is not pinned to the unit's current head."
    if not gate_green(gate):
        return "The Merge Gate is not green."
    if specialist_hold(unit):
        return "A required specialist review blocks landing."
    if merge_policy != "ask":
        return "merge_policy is auto: Factonio lands this change itself."
    return None


def unit_policy(unit: Mapping[str, Any], facts: WorkstreamFacts) -> Policy:
    """The `Policy` of the unit's own repository (`WorkstreamFacts.repo_policies`); the workstream repository's only
    when the unit names none or that same repository; an unresolved other repository lands nothing (no method)."""
    repo = unit.get("repo")
    want = repo.strip().lower() if isinstance(repo, str) else ""
    if want in facts.repo_policies:
        return facts.repo_policies[want]
    home = facts.meta.get("repo")
    if not want or (isinstance(home, str) and want == home.strip().lower()):
        return facts.merge_policy, facts.merge_method, facts.registered_repo
    return "ask", None, None


def _land(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]], facts: WorkstreamFacts) -> list[dict[str, Any]]:
    head = unit_head(unit["cards"])
    merge_policy, method, slug = unit_policy(unit, facts)
    if unit["kind"] != "pr" or unit["number"] is None or not head or method is None:
        return []
    return [actions.land_change_action(
        repo=slug or str(unit["repo"]), change_id=unit["number"], expected_head_sha=head, method=method,
        workstream=facts.workstream, disabled_reason=land_block_reason(unit, gate, merge_policy))]


def _publish(unit: Mapping[str, Any], cards: Sequence[Card], facts: WorkstreamFacts, panels: Any
             ) -> list[dict[str, Any]]:
    if unit["state"] != "human":
        return []
    for card in sorted(unit["cards"], key=chrono_key, reverse=True):
        target = publish_target(card)
        if target and can_publish(card, cards, panels) and not local_target_landed(card, unit.get("merged_prs", ())):
            return [actions.publish_change_action(
                repo=target[0], branch=target[1], expected_head_sha=target[2],
                title=served_text(unit["title"], 256, facts.host_roots) or target[1], workstream=facts.workstream,
                card_id=safe_card_id(card.get("id")))]
    return []


def retry_round(cards: Sequence[Card], rounds: Optional[Sequence[Sequence[Card]]] = None) -> Optional[int]:
    """The 1-based round index of a unit's automatic Build retry that is queued or running, else ``None``
    (``rounds``: the cards' `unit_rounds`, when the caller already has them)."""
    rounds = unit_rounds(cards) if rounds is None else rounds
    last = rounds[-1][0] if len(rounds) > 1 else None
    return len(rounds) if last is not None and norm_phase(last) == "build" and last.get("status") in \
        _PENDING_STATUSES else None


def max_rounds(max_retries: Any) -> Optional[int]:
    """``1 + max_retries`` when ``max_retries`` is an integer >= 0 (never a bool), else ``None``."""
    return 1 + max_retries if type(max_retries) is int and max_retries >= 0 else None


def retry_reason(round_index: int, max_retries: Any) -> str:
    total = max_rounds(max_retries)
    return f"Retry {round_index}{'' if total is None else f' of {total}'} is running"


def retry_view(cards: Sequence[Card], max_retries: Any, rounds: Optional[Sequence[Sequence[Card]]] = None
               ) -> Optional[dict[str, Optional[int]]]:
    """``{round, max_rounds}`` of the unit's queued or running Build retry (`retry_round`), else ``None``."""
    index = retry_round(cards, rounds)
    return None if index is None else {"round": index, "max_rounds": max_rounds(max_retries)}


def _change_slug(repo: str, facts: WorkstreamFacts) -> Optional[str]:
    """Registered slug of a Change's own repository (a local unit's ``repo`` is empty, so `unit_policy` of the unit
    would fall back to the workstream repository), else ``None``."""
    return unit_policy({"repo": repo}, facts)[2] if repo.strip() else None


def _countersign(unit: Mapping[str, Any], facts: WorkstreamFacts, panels: Any,
                 rounds: Optional[Sequence[Sequence[Card]]] = None) -> list[dict[str, Any]]:
    """Countersign of the unit's settled, uncountersigned failing round (`countersign_target`, whatever its badge),
    pinned to the registered slug of the target's repository (none when it is unregistered); while a Build retry is
    queued or running it pins the previous rounds and is disabled."""
    if unit["countersigned"]:
        return []
    rounds = unit_rounds(unit["cards"]) if rounds is None else rounds
    retry = retry_round(unit["cards"], rounds)
    rounds = rounds[:-1] if retry is not None else [unit["cards"]]
    target = countersign_target(unit["key"], [c for rnd in rounds for c in rnd], panels)
    slug = _change_slug(target["repo"], facts) if target is not None else None
    if target is None or slug is None:
        return []
    reason = retry_reason(retry, facts.meta.get("max_retries")) if retry is not None else None
    return [actions.countersign_action(
        repo=slug, change_id=target["change_id"], expected_head_sha=target["head_sha"],
        verify_card_ids=target["verify_card_ids"], panel_id=target["panel_id"], workstream=facts.workstream,
        disabled_reason=reason)]


def _revoke(unit: Mapping[str, Any], facts: WorkstreamFacts) -> list[dict[str, Any]]:
    """Revoke of the unit's countersign, pinned to the registered slug of the covered Change's repository (none when
    unregistered) and that Change (`unit_change`: a PR number or a branch)."""
    cid = safe_card_id(unit["countersign_id"])
    change = unit_change(str(unit["key"]), unit["cards"]) if unit["countersigned"] else None
    slug = _change_slug(change[0], facts) if change is not None else None
    if cid is None or change is None or slug is None:
        return []
    return [actions.revoke_countersign_action(repo=slug, change_id=change[1], countersign_id=cid)]


def _refresh_gate(unit: Mapping[str, Any], facts: WorkstreamFacts) -> list[dict[str, Any]]:
    """Refresh of the unit's open numbered remote Change (`WorkstreamFacts.gate_targets`: registered on GitHub /
    GitLab, not local-only, not merged), pinned to the unit's head when it has one."""
    repo = str(unit.get("repo") or "").strip().lower()
    for target in facts.gate_targets if unit["kind"] == "pr" else ():
        if target["change_id"] == unit["number"] and not target.get("merged") and repo in (
                str(target["repo"]).strip().lower(), str(target["repo_slug"]).strip().lower()):
            return [actions.refresh_gate_action(slug=str(target["repo_slug"]), change_id=unit["number"],
                                                expected_head_sha=unit_head(unit["cards"]), workstream=facts.workstream)]
    return []


def _recheck_panel(unit: Mapping[str, Any], facts: WorkstreamFacts, panels: Any) -> list[dict[str, Any]]:
    """Re-check of the panel `panel_view` serves (none when its id is not one `POST /panels/evaluate` accepts)."""
    pid = served_panel_id(unit, panels)
    if pid is None or not actions.PANEL_ID_RE.fullmatch(pid):
        return []
    return [actions.recheck_panel_action(panel_id=pid, workstream=facts.workstream)]


def unit_actions(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]], facts: WorkstreamFacts,
                 panels: Any, rounds: Optional[Sequence[Sequence[Card]]] = None) -> list[dict[str, Any]]:
    """The unit's `ActionV2` list: land, publish, countersign (disabled while a Build retry runs), revoke, refresh
    gate and re-check panel; none once merged (``rounds``: the unit's `unit_rounds`, when already computed)."""
    if unit["merged"]:
        return []
    return [*_land(unit, gate, facts), *_publish(unit, facts.cards, facts, panels),
            *_countersign(unit, facts, panels, rounds),
            *_revoke(unit, facts), *_refresh_gate(unit, facts), *_recheck_panel(unit, facts, panels)]


def design_actions(facts: WorkstreamFacts, trail_rows: Any) -> list[dict[str, Any]]:
    """Approve / request revision of every design card awaiting the owner (`design_awaiting`)."""
    out: list[dict[str, Any]] = []
    for card in sorted(facts.cards, key=chrono_key):
        if design_awaiting(card, facts.cards, trail_rows):
            cid = safe_card_id(card.get("id"))
            out += [actions.approve_design_action(workstream=facts.workstream, card_id=cid),
                    actions.request_design_revision_action(workstream=facts.workstream, card_id=cid)]
    return out
