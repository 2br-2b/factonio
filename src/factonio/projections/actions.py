"""`ActionV2` builders (pure, zero I/O), one ``<kind>_action`` per kind: already-decided facts in, an action dict out.

Clients render an action and POST ``{**pins, **inputs, "confirmed": true}`` to its ``endpoint`` (relative to
``/api/plugins/factonio``), plus an ``idempotency_key`` iff ``accepts_idempotency_key``; they never re-derive
eligibility. ``disabled_reason`` is non-null iff ``enabled`` is false.
"""

from __future__ import annotations

import re
from typing import Any, Optional

CONFIRMATIONS: tuple[str, ...] = ("none", "hold_or_sha", "confirm")
ACTION_KINDS: tuple[str, ...] = (
    "land_change", "publish_change", "countersign", "revoke_countersign", "approve_design", "request_design_revision",
    "approve_harness", "revoke_harness", "add_evidence", "refresh_gate", "recheck_panel", "countersign_specialists",
    "recheck_blocker",
)
WHY_MAX_LENGTH = 4000
OVERRIDE_TARGET_REASON = "An override cannot be corrected; record a new override instead."
RESERVED_TARGET_REASON = "A reserved system decision cannot be corrected; record a note instead."
# The only action endpoints whose body accepts ``idempotency_key`` (every other route rejects unknown keys).
IDEMPOTENT_ENDPOINTS: frozenset[str] = frozenset({"/trail/decisions", "/countersign", "/v2/trail/decisions"})
_PATH_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
PANEL_ID_RE = re.compile(r"\Avp_[0-9a-f]{6,32}\Z")  # what `POST /panels/evaluate` accepts as ``panel_id``
ITEM_ID_RE = re.compile(r"\A[a-z_]+-[0-9a-f]{16}\Z")  # an inbox item id (`inbox.item_id`)
RECHECK_BLOCKER_BODY: tuple[str, ...] = ("confirmed",)  # what `POST /v2/inbox/{item_id}/recheck` accepts

Pin = Any  # str | int | bool | list[str]; None-valued pins are dropped


def text_input(name: str, label: str, *, multiline: bool = False, required: bool = True,
               max_length: int = 200) -> dict[str, Any]:
    return {"name": name, "label": label, "type": "multiline" if multiline else "text", "required": required,
            "max_length": max_length}


def _why() -> dict[str, Any]:
    return text_input("why", "Why", multiline=True, max_length=WHY_MAX_LENGTH)


def _short(sha: str) -> str:
    return sha[:12]


def action(kind: str, label: str, consequence_label: str, endpoint: str, *, pins: dict[str, Pin],
           inputs: Optional[list[dict[str, Any]]] = None, confirmation: str = "confirm", method: str = "POST",
           disabled_reason: Optional[str] = None) -> dict[str, Any]:
    """One `ActionV2` dict: ``enabled`` is ``disabled_reason is None``; ``None`` pins are omitted so posting the pins
    never sends an explicit ``null``. ``ValueError`` on an unknown confirmation, a blank reason or an input that
    shadows a pin or ``confirmed``."""
    if confirmation not in CONFIRMATIONS:
        raise ValueError(f"confirmation must be one of {', '.join(CONFIRMATIONS)}; got {confirmation!r}")
    if disabled_reason is not None and not disabled_reason.strip():
        raise ValueError("disabled_reason must be a non-blank string or None")
    clean_pins = {k: v for k, v in pins.items() if v is not None}
    fields = list(inputs or [])
    shadowed = sorted({f["name"] for f in fields} & {*clean_pins, "confirmed"})
    if shadowed:
        raise ValueError(f"inputs must not shadow pins or 'confirmed': {', '.join(shadowed)}")
    return {
        "kind": kind, "label": label, "consequence_label": consequence_label, "enabled": disabled_reason is None,
        "disabled_reason": disabled_reason, "endpoint": endpoint, "method": method, "pins": clean_pins,
        "inputs": fields, "confirmation": confirmation, "accepts_idempotency_key": endpoint in IDEMPOTENT_ENDPOINTS,
    }


def _path_slug(slug: str) -> str:
    if not isinstance(slug, str) or not _PATH_SLUG_RE.fullmatch(slug) or ".." in slug:
        raise ValueError(f"repository slug {slug!r} cannot be used as one URL path segment")
    return slug


def land_change_action(*, repo: str, change_id: Any, expected_head_sha: str, method: str, workstream: Optional[str] = None,
                disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return action(
        "land_change", f"Land #{change_id}",
        f"Merges change {change_id} of {repo} at {_short(expected_head_sha)} ({method}).", "/land-change",
        pins={"repo": repo, "change_id": change_id, "expected_head_sha": expected_head_sha, "method": method,
              "workstream": workstream},
        confirmation="hold_or_sha", disabled_reason=disabled_reason,
    )


def publish_change_action(*, repo: str, branch: str, expected_head_sha: str, title: str, base_branch: Optional[str] = None,
                   workstream: Optional[str] = None, card_id: Optional[str] = None,
                   disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return action(
        "publish_change", "Publish change",
        f"Pushes {branch} to {repo} and opens a Change at {_short(expected_head_sha)}.", "/publish-change",
        pins={"repo": repo, "branch": branch, "expected_head_sha": expected_head_sha, "title": title,
              "base_branch": base_branch, "workstream": workstream, "card_id": card_id},
        confirmation="hold_or_sha", disabled_reason=disabled_reason,
    )


def countersign_action(*, repo: str, change_id: Any, expected_head_sha: str, verify_card_ids: list[str],
                panel_id: Optional[str] = None, workstream: Optional[str] = None,
                disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return action(
        "countersign", "Countersign",
        f"Accepts the failing verification round of change {change_id} at {_short(expected_head_sha)} so it may "
        "land.", "/countersign",
        pins={"repo": repo, "change_id": change_id, "expected_head_sha": expected_head_sha,
              "verify_card_ids": list(verify_card_ids), "panel_id": panel_id, "workstream": workstream},
        inputs=[_why()], disabled_reason=disabled_reason,
    )


def countersign_specialists_action(*, repo: str, change_id: Any, expected_head_sha: str,
                                   specialist_reviewer_ids: list[str], policy_revision: str,
                                   base_branch: Optional[str] = None, disabled_reason: Optional[str] = None
                                   ) -> dict[str, Any]:
    """The owner countersign of exactly the failing required specialist reviewers of ``change_id`` (a Change number
    or a branch) at ``expected_head_sha`` under ``policy_revision`` (`POST /countersign` specialist fields)."""
    ids = list(specialist_reviewer_ids)
    target = f"branch {change_id}" if isinstance(change_id, str) else f"change {change_id}"
    return action(
        "countersign_specialists", f"Countersign {len(ids)} specialist review{'s' if len(ids) != 1 else ''}",
        f"Accepts the failing required specialist reviews ({', '.join(ids)}) of {target} at "
        f"{_short(expected_head_sha)} under required revision {policy_revision[:12]}. It covers only this {target}; "
        "it is not publish approval and never covers a built-in check.", "/countersign",
        pins={"repo": repo, "change_id": change_id, "expected_head_sha": expected_head_sha,
              "specialist_reviewer_ids": ids, "policy_revision": policy_revision, "base_branch": base_branch},
        inputs=[_why()], disabled_reason=disabled_reason,
    )


def revoke_countersign_action(*, repo: str, change_id: Any, countersign_id: str,
                       disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return action(
        "revoke_countersign", "Revoke countersign",
        f"Withdraws the countersign of change {change_id}; it can no longer land on it.", "/countersign",
        pins={"repo": repo, "change_id": change_id, "revoke": countersign_id}, inputs=[_why()],
        disabled_reason=disabled_reason,
    )


def _design_decision(kind: str, label: str, consequence: str, workstream: str, card_id: Optional[str],
                     disabled_reason: Optional[str]) -> dict[str, Any]:
    return action(
        kind, label, consequence, "/trail/decisions",
        pins={"decision": kind, "phase": "design", "workstream": workstream, "card_id": card_id},
        inputs=[_why()], disabled_reason=disabled_reason,
    )


def approve_design_action(*, workstream: str, card_id: Optional[str] = None,
                   disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return _design_decision("approve_design", "Approve design", "Records the design as approved; Build may start.",
                            workstream, card_id, disabled_reason)


def request_design_revision_action(*, workstream: str, card_id: Optional[str] = None,
                            disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return _design_decision("request_design_revision", "Request revision",
                            "Records a design revision request; the design is reworked before Build.",
                            workstream, card_id, disabled_reason)


def approve_harness_action(*, slug: str, expected_digest: str, disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return action(
        "approve_harness", "Approve harness",
        f"Approves the reviewed .factonio/ command digest {expected_digest[:12]} of {slug} for Mechanical "
        "Verification.", f"/repos/{_path_slug(slug)}/harness/approve",
        pins={"expected_digest": expected_digest}, confirmation="hold_or_sha", disabled_reason=disabled_reason,
    )


def revoke_harness_action(*, slug: str, disabled_reason: Optional[str] = None) -> dict[str, Any]:
    return action(
        "revoke_harness", "Revoke harness approval",
        f"Revokes the harness approval of {slug}; Mechanical Verification stops until it is re-approved.",
        f"/repos/{_path_slug(slug)}/harness/approve", pins={"revoke": True}, disabled_reason=disabled_reason,
    )


def refresh_gate_action(*, slug: str, change_id: int, expected_head_sha: Optional[str] = None,
                        workstream: Optional[str] = None, disabled_reason: Optional[str] = None) -> dict[str, Any]:
    """A live Merge Gate refresh of remote Change ``change_id`` of registered repository ``slug`` (idempotent)."""
    return action(
        "refresh_gate", "Refresh gate", f"Re-reads the CI and review state of change {change_id} from the forge.",
        f"/changes/{_path_slug(slug)}/{change_id}/refresh-gate",
        pins={"expected_head_sha": expected_head_sha, "workstream": workstream}, confirmation="none",
        disabled_reason=disabled_reason,
    )


def recheck_panel_action(*, panel_id: str, workstream: Optional[str] = None, disabled_reason: Optional[str] = None
                         ) -> dict[str, Any]:
    """A re-aggregation of Verification Panel ``panel_id`` from its lanes (idempotent; spawns nothing); ``ValueError``
    unless ``panel_id`` matches `PANEL_ID_RE`."""
    if not isinstance(panel_id, str) or not PANEL_ID_RE.fullmatch(panel_id):
        raise ValueError("panel_id must look like vp_<6-32 lowercase hex>")
    return action(
        "recheck_panel", "Re-evaluate panel",
        "Recomputes consensus from the lanes' current verdicts. Starts no new checks.",
        "/panels/evaluate", pins={"panel_id": panel_id, "workstream": workstream}, confirmation="none",
        disabled_reason=disabled_reason,
    )


def add_evidence_action(*, supersedes_id: str, phase: str, workstream: Optional[str] = None, repo: Optional[str] = None,
                 card_id: Optional[str] = None, target_is_override: bool = False, target_is_reserved: bool = False,
                 disabled_reason: Optional[str] = None) -> dict[str, Any]:
    """A correction of ``supersedes_id``; disabled when the target is an override (`ledger.is_override_row`) or a
    reserved system decision (`trail.RESERVED_SYSTEM_DECISIONS`), which `POST /v2/trail/decisions` refuses to
    supersede."""
    if target_is_override and disabled_reason is None:
        disabled_reason = OVERRIDE_TARGET_REASON
    if target_is_reserved and disabled_reason is None:
        disabled_reason = RESERVED_TARGET_REASON
    return action(
        "add_evidence", "Add evidence",
        "Records a correction that supersedes the flagged decision; the original row is kept.", "/v2/trail/decisions",
        pins={"kind": "correction", "phase": phase, "supersedes_id": supersedes_id, "workstream": workstream,
              "repo": repo, "card_id": card_id},
        inputs=[_why()], disabled_reason=disabled_reason,
    )


def recheck_blocker_action(*, item_id: str) -> dict[str, Any]:
    """A read-only re-check of the condition a guard reported on inbox item ``item_id`` (records one Trail row and
    changes nothing else); ``ValueError`` unless ``item_id`` has the inbox item id shape."""
    if not isinstance(item_id, str) or not ITEM_ID_RE.fullmatch(item_id):
        raise ValueError("item_id must be an inbox item id")
    return action(
        "recheck_blocker", "Check again", "Reads git status in the reported checkout. Changes nothing.",
        f"/v2/inbox/{item_id}/recheck", pins={}, confirmation="none",
    )
