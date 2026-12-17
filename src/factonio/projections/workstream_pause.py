"""Pause and resume in the `/v2` Workstream read models and the owner's pause / resume routes (#476).

Pure core: `with_pause` serves the ``paused`` flag (``None`` when the state cannot be established) and, while paused,
``Paused`` as the sole status label in the existing status slot; `pause_result` and `resume_result` cut the owner
actions' results to the public contract; `refusal_status` maps an action's outcome to its HTTP status;
`other_board_error` words a cross-board refusal by board name, never by path. The routes read ``paused`` per
request through the owner status readers: `orchestrator.listed_paused` (one batched read per page) for a list,
`orchestrator.pause_fields` (``paused`` and the ``pause`` summary) for a detail.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

PAUSED_LABEL = "Paused"
PAUSED_TONE = "muted"
_ABSENT: Any = object()

PAUSE_RESULT_KEYS: tuple[str, ...] = ("ok", "workstream", "paused", "already_paused", "decision_id", "running", "held",
                                      "pending_decisions", "forge_operations")
RESUME_RESULT_KEYS: tuple[str, ...] = ("ok", "workstream", "paused", "already_resumed", "resume_incomplete",
                                       "decision_id", "released", "invalidated", "started", "unblocked", "incomplete",
                                       "pending_decisions", "next_steps", "warnings")


def with_pause(view: Mapping[str, Any], paused: Optional[bool], pause: Any = _ABSENT) -> dict[str, Any]:
    """``view`` (a list summary or a detail) with ``paused`` and, for a detail, ``pause`` (``None`` unless paused).
    While paused, ``Paused`` replaces the status label and tone and clears ``status_reason``, ahead of ``Needs you``
    and every other state; the 5-state ``status`` code (its filters and counts) and the served needs are unchanged."""
    out = {**view, "paused": paused}
    if pause is not _ABSENT:
        out["pause"] = pause if paused else None
    if paused:
        out.update(status_label=PAUSED_LABEL, tone=PAUSED_TONE, status_reason=None)
    return out


def pause_result(res: Mapping[str, Any]) -> dict[str, Any]:
    """The public pause result: `PAUSE_RESULT_KEYS` only (never the board path the pause recorded)."""
    return {k: res.get(k) for k in PAUSE_RESULT_KEYS}


def _warning(item: Any) -> str:
    if isinstance(item, Mapping):
        read = str(item.get("read") or "a read")
        return f"{read[:1].upper()}{read[1:]} failed after the release: {item.get('error')}"
    return str(item)


def resume_result(res: Mapping[str, Any]) -> dict[str, Any]:
    """The public resume result: `RESUME_RESULT_KEYS` only, list fields as lists and each warning (a read that
    failed after the hold completed) as one sentence."""
    out = {k: res.get(k) for k in RESUME_RESULT_KEYS}
    for key in ("released", "invalidated", "started", "unblocked", "incomplete", "next_steps"):
        out[key] = list(out[key] or [])
    out["invalidated"] = [{"card_id": i.get("card_id"), "reason": i.get("reason")} for i in res.get("invalidated") or ()]
    out["started"] = [{"card_id": i.get("card_id"), "phase": i.get("phase")} for i in res.get("started") or ()]
    out["warnings"] = [_warning(w) for w in res.get("warnings") or ()]
    return out


def refusal_status(res: Mapping[str, Any]) -> tuple[int, Optional[str]]:
    """``(HTTP status, blocked_by)`` of a pause or resume outcome: ``200`` for ``ok``; ``404`` for an unknown
    Workstream; ``409`` for ``state_unknown``, ``other_board``, an incomplete resume (``resume_incomplete``, still
    paused) or any other refusal of the state the Workstream is in."""
    if res.get("ok"):
        return 200, None
    if res.get("not_found"):
        return 404, None
    if res.get("resume_incomplete") and res.get("paused") is True:
        return 409, "resume_incomplete"
    return 409, str(res.get("blocked_by") or "") or None


def other_board_error(workstream: str, verb: str, recorded: str, here: str) -> str:
    """The public ``other_board`` refusal of a pause or resume, naming both boards as `pause_owner.board_label` does
    (never by path)."""
    return (f"Workstream {workstream!r} lives on {recorded}, which its start or pause entry recorded: the {verb} on "
            f"{here} is refused; run it on {recorded}.")
