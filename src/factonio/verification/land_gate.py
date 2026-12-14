"""Pure Core: the publish / land-gate authorization decisions (zero I/O; stdlib and `foundation.validators` only).

`land_authorization` / `publish_authorization` are the complete fail-closed decision tables every production shell
obeys: `repos.publish_merge` (``merge_pr`` / ``land_change``) and `repos.publish_change` (``publish_pr``) gather the
facts (`pr_gate_facts` / `forge_gate_facts`, `verify_facts`, `approval_status`) and refuse with the decided check;
`entrypoints.agent_tools_policy` routes the ``merge_policy`` / ``publish_policy`` consent through `needs_approval`.
`.factonio/formal/publish_merge.qnt` models both tables and `tools/formal_trace_check.py --spec publish-merge`
replays their real transitions against the model. An out-of-vocabulary fact refuses; an unknown policy or rigor falls
back to the stricter check (an exact-head human approval, passing Panel consensus) rather than refusing outright.
The `*_refusal` helpers render the shells' refusal messages. `specialist_reviewer_state` / `specialist_gate` decide
the one ``specialist_state`` fact both tables take; `repos.specialist_gate` alone gathers their evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any, Mapping, Optional

from ..foundation.validators import is_full_sha
from ..foundation.vocabulary import INACTIVE_CARD_STATUSES, SPECIALIST_PHASE

CI_STATUSES = ("green", "pending", "failing", "error")
HEAD_STATUSES = ("exact", "stale")
VERIFY_STATES = ("pass", "countersigned", "untracked", "missing", "pending", "reject", "inconclusive", "stale_head")
# `countersigned`: a reject / inconclusive failing set covered by an owner countersign pinned to the exact head.
# `untracked`: a legacy Change with no Verify cards and no active ``spawn_verify`` round; nothing was verified, so it
# lands only at ``standard`` rigor.
LANDABLE_VERIFY_STATES = frozenset({"pass", "countersigned", "untracked"})
PANEL_CONSENSUS = ("pass", "reject", "inconclusive", "pending", "none")
APPROVALS = ("none", "exact_head", "stale_head")
# Decision codes in evaluation order; ``ok`` is the only allowing one.
# The required specialist review of the newest Verify round (`specialist_gate`); only the first three clear a gate.
SPECIALIST_STATES = ("not_applicable", "pass", "countersigned", "blocked")
SPECIALIST_CLEAR_STATES = frozenset(SPECIALIST_STATES[:3])
LAND_CHECKS = ("head_mismatch", "merge_gate", "conflict", "verify_state", "panel_consensus", "specialist_review",
               "merge_policy", "ok")
# Rules ordered before the Verify facts: their refusal stands whatever those facts are, so a shell may skip reading
# them (`UNREAD_VERIFY` stands in, fail-closed).
GATE_CHECKS = frozenset(LAND_CHECKS[:LAND_CHECKS.index("verify_state")])
UNREAD_VERIFY: Mapping[str, str] = {"verify_state": "missing", "rigor": "standard", "panel_consensus": "none",
                                    "specialist_state": "blocked"}
PUBLISH_CHECKS = ("head_drift", "local_verification", "specialist_review", "publish_policy", "ok")


@dataclass(frozen=True)
class GateDecision:
    """``allowed`` only with ``check == "ok"``; otherwise ``check`` is the first refusing rule (`LAND_CHECKS` /
    `PUBLISH_CHECKS`) and ``reason`` says why without echoing out-of-vocabulary input."""

    allowed: bool
    check: str
    reason: str


def _label(value: Any, vocabulary: tuple[str, ...]) -> str:
    return value if isinstance(value, str) and value in vocabulary else "unknown"


def _refuse(check: str, reason: str) -> GateDecision:
    return GateDecision(False, check, reason)


def needs_approval(policy: Any) -> bool:
    """Whether ``policy`` requires an exact-head human approval: every policy but ``auto`` (unknown ones too)."""
    return policy != "auto"


def _approval_refusal(policy: Any, approval: Any, what: str) -> Optional[str]:
    """Why ``policy`` forbids ``what`` without a human approval of the exact head."""
    if not needs_approval(policy) or approval == "exact_head":
        return None
    if approval == "stale_head":
        return f"the human approval to {what} names another head; approve the exact head again"
    return f"{_label(policy, ('ask',))} policy requires an explicit human approval to {what} at the exact head"


def _specialist_refusal(specialist_state: Any) -> Optional[GateDecision]:
    if isinstance(specialist_state, str) and specialist_state in SPECIALIST_CLEAR_STATES:
        return None
    return _refuse("specialist_review",
                   f"the required specialist review is {_label(specialist_state, SPECIALIST_STATES)}")


def land_authorization(
    *, ci_status: Any, conflict: Any, head_status: Any, verify_state: Any, rigor: Any, panel_consensus: Any,
    specialist_state: Any, merge_policy: Any, approval: Any,
) -> GateDecision:
    """Whether a Change may land: the live head equal to the verified one, a green Merge Gate (``ci_status``) without
    conflicts or rebase-required drift, a passing (or exact-head countersigned) Verify verdict or an ``untracked``
    legacy Change at ``standard`` rigor only, ``pass`` Panel consensus for any rigor but ``standard`` unless an
    exact-head owner countersign covers it, a clear required specialist review (`SPECIALIST_CLEAR_STATES`), and under
    any ``merge_policy`` but ``auto`` an exact-head human approval. The first failing rule (`LAND_CHECKS` order)
    refuses."""
    if head_status != "exact":
        return _refuse("head_mismatch", "the live head differs from the verified head")
    if ci_status != "green":
        return _refuse("merge_gate", f"the Merge Gate is {_label(ci_status, CI_STATUSES)}, not green")
    if conflict is not False:
        return _refuse("conflict", "the Change conflicts with (or must be rebased onto) its base")
    if not isinstance(verify_state, str) or verify_state not in LANDABLE_VERIFY_STATES:
        return _refuse("verify_state", f"the Verify verdict is {_label(verify_state, VERIFY_STATES)}")
    if rigor != "standard" and verify_state == "untracked":
        return _refuse("panel_consensus", "a high-rigor Change needs pass Verification Panel consensus; it has no "
                                          "tracked Verification round")
    if rigor != "standard" and panel_consensus != "pass" and verify_state != "countersigned":
        return _refuse("panel_consensus", "a high-rigor Change needs pass Verification Panel consensus; it is "
                                          f"{_label(panel_consensus, PANEL_CONSENSUS)}")
    specialist = _specialist_refusal(specialist_state)
    if specialist is not None:
        return specialist
    why = _approval_refusal(merge_policy, approval, "land")
    if why is not None:
        return _refuse("merge_policy", why)
    return GateDecision(True, "ok", "every land-gate rule passes")


def publish_authorization(*, head_status: Any, local_verified: Any, specialist_state: Any, publish_policy: Any,
                          approval: Any) -> GateDecision:
    """Whether a verified local branch may be pushed and its Change opened: the branch still at the verified head,
    passing local verification of that exact head, a clear required specialist review, and under any
    ``publish_policy`` but ``auto`` an exact-head human publish approval. The first failing rule (`PUBLISH_CHECKS`
    order) refuses."""
    if head_status != "exact":
        return _refuse("head_drift", "the local branch moved off the verified head")
    if local_verified is not True:
        return _refuse("local_verification", "the exact head is not locally verified")
    specialist = _specialist_refusal(specialist_state)
    if specialist is not None:
        return specialist
    why = _approval_refusal(publish_policy, approval, "publish")
    if why is not None:
        return _refuse("publish_policy", why)
    return GateDecision(True, "ok", "every publish-gate rule passes")


# --- Facts the shells gather for `land_authorization` / `publish_authorization` -----------------------------------


def approval_status(approved_head_sha: Any, head_sha: Any) -> str:
    """The human approval fact: ``none`` without one, ``exact_head`` when it names exactly ``head_sha`` (the live head
    being landed, or the commit being pushed; never a merely patch-continuous verified head), else ``stale_head``."""
    if approved_head_sha is None:
        return "none"
    exact = is_full_sha(approved_head_sha) and is_full_sha(head_sha) and approved_head_sha.lower() == head_sha.lower()
    return "exact_head" if exact else "stale_head"


def merge_gate_facts(gate: Mapping[str, Any]) -> dict[str, Any]:
    """``ci_status`` / ``conflict`` of an inspected Merge Gate (its ``blocker_categories``): ``conflict`` when
    conflicts block it; ``pending`` when only pending CI blocks it, ``green`` when nothing but conflicts does (or it
    is ``ready_to_merge`` without categories), else ``failing``."""
    categories = gate.get("blocker_categories")
    blocking = {c for c, items in categories.items() if items} if isinstance(categories, Mapping) else set()
    conflict = "conflicts" in blocking
    others = blocking - {"conflicts"}
    if others == {"ci_pending"}:
        ci_status = "pending"
    elif not others and (conflict or gate.get("ready_to_merge") is True):
        ci_status = "green"
    else:
        ci_status = "failing"
    return {"ci_status": ci_status, "conflict": conflict}


def pr_gate_facts(gate: Mapping[str, Any], *, expected_head_sha: Optional[str],
                  allow_patch_continuity: bool) -> dict[str, Any]:
    """`merge_gate_facts` of a GitHub PR gate plus ``head_status``: ``exact`` when no head is pinned, the live head is
    ``expected_head_sha``, or ``allow_patch_continuity`` and the gate proved ``patch_continuity``."""
    continuity = gate.get("patch_continuity")
    exact = not expected_head_sha or gate.get("head_sha") == expected_head_sha or (
        allow_patch_continuity and isinstance(continuity, dict) and bool(continuity.get("continuous")))
    return {"head_status": "exact" if exact else "stale", **merge_gate_facts(gate)}


def forge_gate_facts(gate: Mapping[str, Any], sha: str, *, landed: bool) -> dict[str, Any]:
    """`merge_gate_facts` of a Forge Adapter Change plus ``head_status`` (``exact`` only at exactly ``sha``); a
    ``landed`` exact head is already merged into its base, so no Merge Gate is left to pass (the shell only finishes
    its interrupted release)."""
    gate_facts = {"ci_status": "green", "conflict": False} if landed else merge_gate_facts(gate)
    return {"head_status": "exact" if gate.get("head_sha") == sha else "stale", **gate_facts}


def verify_facts(outcome: VerifyOutcome, *, countersigned: bool) -> dict[str, str]:
    """The Verify facts of ``outcome``: ``untracked`` for an `VerifyOutcome.untracked` Change (nothing verified),
    ``pass`` for any other outcome without a refusal; ``countersigned`` when an exact-head owner
    countersign covers its failing set; the failing verdict / ``reject`` / ``inconclusive`` consensus of a
    countersignable one; else ``missing`` (no landable verdict is proven).
    A Verification Panel round is ``high`` rigor with its consensus."""
    if outcome.refusal is None:
        state = "untracked" if outcome.untracked else "pass"
    elif not outcome.countersignable:
        state = "missing"
    elif countersigned:
        state = "countersigned"
    elif outcome.panel_id is not None:
        consensus = outcome.panel_consensus
        state = consensus if consensus in ("reject", "inconclusive") else "missing"
    else:
        state = "reject" if "reject" in outcome.verdicts.values() else "inconclusive"
    panel = outcome.panel_round
    return {"verify_state": state, "rigor": "standard" if panel is None else "high",
            "panel_consensus": "none" if panel is None else panel}


# --- Required specialist review (`specialist_state`) ---------------------------------------------------------------

SPECIALIST_VERDICTS = ("pass", "reject", "inconclusive")
SPECIALIST_FAILING = frozenset({"reject", "inconclusive"})
# The next action for each blocking required reviewer state.
SPECIALIST_ACTIONS: Mapping[str, str] = {
    "missing": "run a full Verify of this exact head",
    "stale": "run a fresh full Verify of this exact head and base",
    "not_started": "run a fresh full Verify (its Card never started)",
    "pending": "wait for its Card to complete",
    "crashed": "run a fresh full Verify (its Card ended without a completed run)",
    "malformed": "run a fresh full Verify (its Card completed without a valid specialist result)",
    "reject": "address its findings and re-verify",
    "inconclusive": "supply the missing evidence and re-verify",
}
_RESULT_KEYS = ("verdict", "reviewer_id", "head_sha", "reason", "findings")


def _same_sha(a: Any, b: Any) -> bool:
    return is_full_sha(a) and is_full_sha(b) and str(a).lower() == str(b).lower()


def _malformed_result(meta: Mapping[str, Any], reviewer_id: str, head_sha: Any) -> bool:
    """Whether completion ``meta`` is not exactly this reviewer's result for ``head_sha``: a missing key, another
    reviewer or head, an unknown verdict, a blank ``reason`` or ``findings`` that is not a list of strings."""
    if any(k not in meta for k in _RESULT_KEYS):
        return True
    reason, findings = meta["reason"], meta["findings"]
    return (meta["reviewer_id"] != reviewer_id or not _same_sha(meta["head_sha"], head_sha)
            or meta["verdict"] not in SPECIALIST_VERDICTS or not isinstance(reason, str) or not reason.strip()
            or not isinstance(findings, list) or not all(isinstance(f, str) for f in findings))


def specialist_reviewer_state(entry: Mapping[str, Any], card: Optional[Mapping[str, Any]], *, role: str,
                              policy_revision: Optional[str], head_sha: Any,
                              round_identity: Mapping[str, Any]) -> str:
    """One rostered reviewer's state on a round recorded for ``head_sha`` under ``policy_revision``: ``not_started``
    without a Card id, ``missing`` when its Card is gone, ``pending`` while active, ``crashed`` when it ended without
    a completed run, ``malformed`` when the roster names another ``role``, the Card is not this reviewer's specialist
    Card (phase or header stamp), its trusted ``identity`` (Repository, Change or branch, base, head, Workstream and
    the one round rostering it) is not exactly the round's non-empty ``round_identity`` or its completion is not this
    reviewer's result at ``head_sha``, else its verdict. ``card`` is ``None`` (gone) or ``{status, phase, stamp,
    identity, outcome, metadata}`` (its latest run). Titles are never read."""
    if not entry.get("card_id"):
        return "not_started"
    if card is None:
        return "missing"
    if card.get("status") not in INACTIVE_CARD_STATUSES:
        return "pending"
    if card.get("status") != "done" or card.get("outcome") != "completed":
        return "crashed"
    stamp = {"reviewer_id": entry.get("id"), "role": role, "policy_revision": policy_revision,
             "brief_sha256": entry.get("brief_sha256")}
    meta = card.get("metadata")
    if entry.get("role") != role or not isinstance(meta, Mapping) or card.get("phase") != SPECIALIST_PHASE \
            or card.get("stamp") != stamp or not round_identity or card.get("identity") != round_identity \
            or _malformed_result(meta, str(entry.get("id")), head_sha):
        return "malformed"
    return str(meta["verdict"])


@dataclass(frozen=True)
class SpecialistDecision:
    """The specialist review of one target: ``state`` (`SPECIALIST_STATES`), a ``reason`` naming each blocking
    required reviewer, its state and next action, every policy reviewer's ``(id, role, state)`` in ``reviewers``
    and the failing required (``reject`` / ``inconclusive``) ids an owner countersign could cover when
    ``countersignable``."""

    state: str
    reason: str
    reviewers: tuple[tuple[str, str, str], ...] = ()
    failing: tuple[str, ...] = ()
    countersignable: bool = False


def _round_staleness(round_: Mapping[str, Any], policy_revision: Optional[str], *, live_head: Any,
                     target_base: Any) -> Optional[str]:
    if round_.get("policy_revision") != policy_revision:
        return "the required policy revision changed since this round"
    if not _same_sha(round_.get("head_sha"), live_head):
        return f"its head {round_.get('head_sha') or 'none'} is not the live head {live_head or 'unknown'}"
    base = round_.get("base_branch")
    if not isinstance(base, str) or not base or base != target_base:
        return f"its base {base or 'none'} is not the target base {target_base or 'unknown'}"
    return None


def _blocked(rows: tuple[tuple[str, str, str], ...], why: str, **kw: Any) -> SpecialistDecision:
    blockers = "; ".join(f"{rid} is {st}: {SPECIALIST_ACTIONS[st]}" for rid, role, st in rows
                         if role == "required" and st != "pass")
    return SpecialistDecision("blocked", f"{why}: {blockers}" if blockers else why, rows, **kw)


def specialist_gate(*, evidence_error: Optional[str], policy_revision: Optional[str],
                    reviewers: tuple[tuple[str, str], ...], round_: Optional[Mapping[str, Any]], live_head: Any,
                    target_base: Any, reviewer_states: Mapping[str, str], countersigned: bool) -> SpecialistDecision:
    """The one specialist decision for publication, every landing path and status, over the current policy
    (``reviewers``: ``(id, role)``) and only the newest Verify round of the target (``round_``: ``{policy_revision,
    head_sha, base_branch}``, ``None`` without one). Each reviewer is ``missing`` without a round or roster entry,
    ``stale`` on a round not bound to the current required revision, the live head and the target base (patch
    continuity never helps; a null base never matches), else its ``reviewer_states`` entry. ``not_applicable`` while
    no reviewer is required and that round recorded none; ``pass`` when every required reviewer passed;
    ``countersigned`` when every one completed and an owner countersign covers exactly the failing set; else
    ``blocked``: any ``evidence_error`` (an invalid policy, an unreadable store or a malformed roster), no round, a
    stale round even after the last required reviewer was removed, or any other required state. Advisory reviewers
    never change the state."""
    if evidence_error is not None:
        return SpecialistDecision("blocked", f"specialist review evidence is unusable: {evidence_error}")
    stale = None if round_ is None else _round_staleness(round_, policy_revision, live_head=live_head,
                                                          target_base=target_base)
    rows = tuple((rid, role, "missing" if round_ is None else "stale" if stale is not None
                  else reviewer_states.get(rid, "missing")) for rid, role in reviewers)
    if policy_revision is None and (round_ is None or round_.get("policy_revision") is None):
        return SpecialistDecision("not_applicable", "no specialist reviewer is required", rows)
    if round_ is None:
        return _blocked(rows, "no tracked Verify round for this target")
    if stale is not None:
        return _blocked(rows, f"the newest Verify round is stale ({stale}); run a fresh full Verify")
    required = [(rid, st) for rid, role, st in rows if role == "required"]
    if all(st == "pass" for _, st in required):
        return SpecialistDecision("pass", "every required specialist reviewer passed", rows)
    failing = tuple(rid for rid, st in required if st in SPECIALIST_FAILING)
    complete = all(st == "pass" or st in SPECIALIST_FAILING for _, st in required)
    if complete and countersigned:
        return SpecialistDecision("countersigned", "an owner countersign covers the failing required reviewers",
                                  rows, failing, True)
    return _blocked(rows, "required specialist review blocks", failing=failing, countersignable=complete)


# --- Refusals the live shells render from a decision ---------------------------------------------------------------

_REFUSED: Mapping[str, Any] = {"ok": False, "merged": False, "queued": False, "refused": True}
VERIFY_CHECKS = frozenset({"verify_state", "panel_consensus"})


def stacked_refusal(gate: Mapping[str, Any], pr_number: int, allow_stacked_merge: bool) -> Optional[dict[str, Any]]:
    """The refusal result of a stacked GitHub PR without ``allow_stacked_merge`` (a topology rule checked before
    `land_authorization`); ``None`` otherwise."""
    if not gate.get("is_stacked") or allow_stacked_merge:
        return None
    return {**_REFUSED, "error": (
        f"PR #{int(pr_number)} is stacked on {gate.get('base_branch')!r} "
        f"(default branch {gate.get('default_branch')!r}); merge the stack bottom-up and restack, "
        "or pass allow_stacked_merge=True to merge into the parent branch deliberately"), "gate": gate}


def merge_refusal(
    decision: GateDecision, gate: Mapping[str, Any], pr_number: int, *, expected_head_sha: Optional[str],
    allow_patch_continuity: bool, verify_refusal: Optional[str] = None, specialist_reason: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """The refusal result of a GitHub PR for a `land_authorization` ``decision`` (``None`` when it allows): the head
    mismatch (with the unproven ``patch_continuity``), the failing Merge Gate's blockers, ``verify_refusal`` (``check:
    verify_state``), ``specialist_reason`` (``check: specialist_review``) or the merge policy (``check:
    merge_policy``)."""
    if decision.allowed:
        return None
    if decision.check == "head_mismatch":
        continuity = gate.get("patch_continuity")
        detail = ""
        if allow_patch_continuity and isinstance(continuity, dict):
            detail = f" (patch continuity not proven: {continuity.get('reason') or continuity.get('error')})"
        return {**_REFUSED, "error": f"HEAD mismatch: expected {expected_head_sha}, live PR is at "
                                     f"{gate.get('head_sha')}{detail}", "gate": gate, "patch_continuity": continuity}
    if decision.check in ("merge_gate", "conflict"):
        return {**_REFUSED, "error": "PR failed merge gate: " + "; ".join(gate.get("blockers") or []), "gate": gate}
    if decision.check in VERIFY_CHECKS:
        return {**_REFUSED, "check": "verify_state", "gate": gate,
                "error": f"PR #{int(pr_number)} failed the Verify gate: {verify_refusal or decision.reason}"}
    why = (specialist_reason or decision.reason) if decision.check == "specialist_review" else decision.reason
    return {**_REFUSED, "check": decision.check, "gate": gate, "error": f"PR #{int(pr_number)}: {why}"}


def base_refusal(gate: Mapping[str, Any], expected_base_branch: Optional[str]) -> Optional[str]:
    """Why a landing approved onto ``expected_base_branch`` may not land onto the gate's base (``None``: it may)."""
    if expected_base_branch is None or gate.get("base_branch") == expected_base_branch:
        return None
    return (f"Destination mismatch: landing was approved onto {expected_base_branch!r}, but the change now lands onto "
            f"{gate.get('base_branch')!r}; request a new approval")


def gate_refusal(decision: GateDecision, gate: Mapping[str, Any], sha: str, allow_stacked_merge: bool, *,
                 landed: bool = False) -> Optional[str]:
    """Why a Forge Adapter Change's inspected ``gate`` forbids landing it at exactly ``sha`` before its Verify state is
    read (``None``: it allows): a failed inspection, then ``decision``'s head mismatch, a stacked Change without
    ``allow_stacked_merge`` (unless already ``landed``), then its Merge Gate / conflict refusal."""
    if not gate.get("ok"):
        return str(gate.get("error") or "Merge Gate inspection failed")
    if decision.check == "head_mismatch":
        return f"HEAD mismatch: expected {sha}, live change is at {gate.get('head_sha')}"
    if gate.get("is_stacked") and not allow_stacked_merge and not landed:
        return (f"Change {gate['change_id']} is stacked on {gate.get('base_branch')!r} (default branch "
                f"{gate.get('default_branch')!r}); land the stack bottom-up, or pass allow_stacked_merge=True")
    if decision.check in ("merge_gate", "conflict"):
        return "Change failed the Merge Gate: " + "; ".join(gate.get("blockers") or [])
    return None


def decision_refusal(decision: GateDecision, verify_refusal: Optional[str],
                     specialist_reason: Optional[str] = None) -> Optional[str]:
    """Why ``decision`` refuses (``None``: it allows): ``verify_refusal`` for a Verify / Panel refusal,
    ``specialist_reason`` for a specialist review refusal, else the decision's own reason."""
    if decision.allowed:
        return None
    if decision.check == "specialist_review":
        return specialist_reason or decision.reason
    return (verify_refusal or decision.reason) if decision.check in VERIFY_CHECKS else decision.reason


# --- Verify / Panel outcome ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifyOutcome:
    """The Verify / Panel decision for one Change: ``refusal`` (``None`` when it passes or there is no state) and,
    only when that refusal is solely a rejected / inconclusive verdict or panel consensus, its countersignable failing
    set: failing Code / Behavior Check ``verdicts`` (card id -> ``reject`` / ``inconclusive``) or the failing
    ``panel_id`` with its ``panel_consensus``, the round's recorded head and the failing cards' Workstreams. ``hold``
    names a Mechanical Verification failure that no countersign covers (the outcome then carries no failing set);
    ``panel_round`` is the consensus of the Verification Panel round that decided it (``None``: a standard round).
    ``untracked`` (only with no ``refusal``) marks a Change with no Verify cards and no active ``spawn_verify`` round:
    nothing refuses it, but nothing proved it either. ``round_id`` is the ``spawn_verify`` round whose built-in Cards
    decided it (``None``: no round), so the specialist review is read from that same round."""

    refusal: Optional[str]
    hold: Optional[str] = None
    verdicts: Mapping[str, str] = dataclass_field(default_factory=dict)
    panel_id: Optional[str] = None
    panel_consensus: Optional[str] = None
    round_head_sha: Optional[str] = None
    workstreams: tuple[str, ...] = ()
    panel_round: Optional[str] = None
    untracked: bool = False
    round_id: Optional[str] = None

    @property
    def failing_card_ids(self) -> list[str]:
        return sorted(self.verdicts)

    @property
    def countersignable(self) -> bool:
        return self.refusal is not None and (bool(self.verdicts) or self.panel_id is not None)


def held_refusal(outcome: VerifyOutcome) -> Optional[str]:
    """``outcome``'s refusal, followed by its Mechanical Verification ``hold`` when it has one."""
    return f"{outcome.refusal}; {outcome.hold}" if outcome.hold else outcome.refusal
