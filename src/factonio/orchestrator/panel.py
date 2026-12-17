"""High-rigor panel consensus evaluation and Workstream status."""

from __future__ import annotations

import sqlite3
from typing import Any, Callable, Mapping, Optional, Sequence

from ..config.config import (
    load_settings,
    resolve_default_gate_verify_on_ci,
    resolve_default_merge_method,
    resolve_default_publish_policy,
)
from ..metrics import capture_metrics_snapshot, thread_cards
from ..metrics.build_progress_evidence import build_progress_for_cards
from ..metrics.card_activity import default_runs_root
from ..foundation.store_kanban import StoreChangedError, resolve_kanban_db_path
from ..foundation.vocabulary import StateUnknown
from ..runtime.watchdog import status_findings
from ..summaries import enqueue_best_effort
from ..trail import query_decisions_by_name, record_transition
from .common import facade


TERMINAL_CONSENSUS = frozenset({"pass", "reject", "inconclusive"})


def lane_fingerprint(lanes: list[dict[str, Any]]) -> list[list[Any]]:
    return sorted([str(lane.get("task_id") or ""), lane.get("verdict")] for lane in lanes)


def already_recorded(panel_id: str, workstream: Optional[str], consensus: str, fingerprint: list[list[Any]]) -> Optional[str]:
    """Id of an active identical `verify_panel_consensus` row, so repeated evaluations do not spam trail.db."""
    try:
        rows = query_decisions_by_name(
            "verify_panel_consensus", workstream=workstream or None, phase="verify", include_superseded=False
        )
    except (sqlite3.Error, OSError, ValueError):
        return None
    for row in rows:
        ev = row.get("evidence") or {}
        if ev.get("panel_id") != panel_id:
            continue
        if row.get("result") == consensus and ev.get("lane_fingerprint") == fingerprint:
            return str(row.get("id"))
        return None
    return None


def enqueue_panel_attention(summary: Mapping[str, Any], *, enabled: bool) -> None:
    """Opt-in `panel_disagreement` (keyed by ``panel_id``) for a reject / inconclusive or split panel.

    ``enabled`` is the caller's ``record_trail``: read-only evaluations never write `summaries.db`.
    """
    attention = summary.get("consensus") in ("reject", "inconclusive") or bool(summary.get("has_disagreement"))
    if not (enabled and attention):
        return
    pr = summary.get("pr") or {}
    local = summary.get("local_target") or {}
    enqueue_best_effort(
        "panel_disagreement", summary.get("panel_id"),
        {"consensus": summary.get("consensus"), "reason": summary.get("reason"),
         "disagreement": summary.get("disagreement_summary"), "vendors": list(summary.get("vendors") or []),
         "pr_number": pr.get("number"), "branch": local.get("branch")},
        repo_slug=str(pr.get("repo") or local.get("repo") or ""),
    )


def _panel_selector(
    panel_id: Optional[str], workstream: Optional[str], pr_number: Optional[int], branch: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Validated ``(panel_id, branch)`` selector; ``ValueError`` when it is malformed or selects nothing."""
    pid = str(panel_id or "").strip() or None
    if branch is not None and (not isinstance(branch, str) or not branch.strip()):
        raise ValueError(f"branch must be a non-empty branch name; got {branch!r}")
    branch_filter = branch.strip() if isinstance(branch, str) else None
    if branch_filter is not None and pr_number is not None:
        raise ValueError("Pass either pr_number or branch to select a verification panel, not both.")
    if pid is None and not workstream and pr_number is None and branch_filter is None:
        raise ValueError("Pass panel_id, or workstream, pr_number and/or branch, to select a verification panel.")
    return pid, branch_filter


def _panel_target(workstream: Optional[str], pr_number: Optional[int], branch_filter: Optional[str]) -> str:
    return ", ".join(
        x
        for x in (
            f"workstream={workstream}" if workstream else "",
            f"pr={pr_number}" if pr_number is not None else "",
            f"branch={branch_filter}" if branch_filter is not None else "",
        )
        if x
    )


def _panel_candidates(
    board: Optional[str], pid: Optional[str], workstream: Optional[str], pr_number: Optional[int],
    branch_filter: Optional[str],
) -> list[dict[str, Any]]:
    """Every matching panel's summary, oldest first (read-only `kanban.db` lane query)."""
    grouped = facade().load_panel_lanes(
        resolve_kanban_db_path(board),
        panel_ids=[pid] if pid else None,
        workstream=workstream or None,
        pr_number=int(pr_number) if pr_number is not None else None,
        branch=branch_filter,
    )
    return sorted(
        (
            facade().summarize_panel(key, lanes, expected_lane_ids=facade().expected_panel_lane_ids(key, lanes))
            for key, lanes in grouped.items()
        ),
        key=lambda p: (p.get("created_at") or 0, p.get("seq") or 0),
    )


def _record_panel_consensus(
    summary: Mapping[str, Any], workstream: Optional[str], record_trail: bool,
) -> tuple[bool, Optional[str]]:
    """``(recorded, decision_id)``: log a terminal consensus to `trail.db` once per identical outcome."""
    if not (record_trail and summary["consensus"] in TERMINAL_CONSENSUS):
        return False, None
    fingerprint = lane_fingerprint(summary["lanes"])
    decision_id = already_recorded(summary["panel_id"], summary.get("workstream"), summary["consensus"], fingerprint)
    if decision_id is not None:
        return False, decision_id
    pr = summary.get("pr") or {}
    local = summary.get("local_target") or {}
    local_evidence = (
        {k: local.get(k) for k in ("branch", "base_branch", "head_sha")} if local else {}
    )
    row = record_transition(
        "verify_panel_consensus",
        workstream=summary.get("workstream") or workstream or "",
        repo_slug=str(pr.get("repo") or local.get("repo") or ""),
        phase="verify",
        why=(summary.get("disagreement_summary") or summary["reason"])[:500],
        evidence={
            "panel_id": summary["panel_id"],
            "pr_number": pr.get("number"),
            **local_evidence,
            "vendors": summary["vendors"],
            "lanes": [
                {k: lane.get(k) for k in ("task_id", "phase", "vendor", "model", "status", "verdict")}
                for lane in summary["lanes"]
            ],
            "lane_fingerprint": fingerprint,
            "merge_allowed": summary["merge_allowed"],
            "has_disagreement": summary["has_disagreement"],
            "disagreement_summary": summary["disagreement_summary"],
        },
        result=summary["consensus"],
    )
    if row is None:
        return False, None
    return True, str(row.get("id"))


def _panel_snapshot(
    summary: Mapping[str, Any], workstream: Optional[str], board: Optional[str], decision_id: Optional[str],
) -> Optional[str]:
    """Id of the `panel_consensus` metrics snapshot taken after a newly recorded consensus."""
    pr = summary.get("pr") or {}
    local = summary.get("local_target") or {}
    snapshot = capture_metrics_snapshot(
        resolve_kanban_db_path(board),
        source="panel_consensus",
        repo_slug=str(pr.get("repo") or local.get("repo") or ""),
        workstream=summary.get("workstream") or workstream or "",
        extra={
            "panel_id": summary["panel_id"],
            "consensus": summary["consensus"],
            "pr_number": pr.get("number"),
            "branch": local.get("branch"),
            "has_disagreement": summary["has_disagreement"],
            "decision_id": decision_id,
        },
    )
    return (snapshot or {}).get("id")


def evaluate_verification_panel(
    *,
    panel_id: Optional[str] = None,
    workstream: Optional[str] = None,
    pr_number: Optional[int] = None,
    branch: Optional[str] = None,
    board: Optional[str] = None,
    record_trail: bool = True,
) -> dict[str, Any]:
    """Aggregate a high-rigor panel's lanes from `kanban.db` (read-only) into a fail-closed consensus.

    Selects the panel by ``panel_id`` or, failing that, the most recent panel matching ``workstream``
    and/or ``pr_number`` (or a local ``branch`` target). When ``record_trail`` and the consensus is terminal (pass, reject,
    inconclusive), logs ``verify_panel_consensus`` to `trail.db` (once per identical outcome).
    """
    pid, branch_filter = _panel_selector(panel_id, workstream, pr_number, branch)
    candidates = _panel_candidates(board, pid, workstream, pr_number, branch_filter)
    if not candidates:
        target = pid or _panel_target(workstream, pr_number, branch_filter)
        return {"ok": False, "error": f"No verification panel found for {target}.", "panel_id": pid}
    summary = next((p for p in candidates if p["panel_id"] == pid), None) if pid else candidates[-1]
    if summary is None:
        return {"ok": False, "error": f"No verification panel found for {pid}.", "panel_id": pid}

    recorded, decision_id = _record_panel_consensus(summary, workstream, record_trail)
    snapshot_id = _panel_snapshot(summary, workstream, board, decision_id) if recorded else None
    enqueue_panel_attention(summary, enabled=record_trail)

    return {
        "ok": True,
        **summary,
        "other_panel_ids": [p["panel_id"] for p in candidates if p["panel_id"] != summary["panel_id"]],
        "recorded": recorded,
        "decision_id": decision_id,
        "metrics_snapshot_id": snapshot_id,
    }


def settings_value(key: str, resolve_default: Callable[[], str]) -> dict[str, Any]:
    """``{settings_<key>: value}`` for status; an invalid global value surfaces as ``settings_<key>_error``, never a default."""
    try:
        return {f"settings_{key}": resolve_default()}
    except ValueError as exc:
        return {f"settings_{key}": None, f"settings_{key}_error": str(exc)}


def pause_fields(workstream: Optional[str], board: Optional[str]) -> dict[str, Any]:
    """``paused`` and ``pause`` (`orchestrator.pause.governed_pause_snapshot` plus ``pending_decisions``, counted on
    the governing board its Cards are read on) of one named Workstream; ``paused: None`` and ``pause_error`` when its
    state is unknown (never reported as not paused)."""
    if not workstream:
        return {}
    from .pause import governed_pause_snapshot
    from .pause_owner import pending_on_board

    try:
        summary, governing = governed_pause_snapshot(workstream, board=board)
    except (StateUnknown, ValueError, sqlite3.Error, OSError) as exc:
        return {"paused": None, "pause": None, "pause_error": str(exc)}
    if summary is not None:  # an unreadable store is an unknown count, never zero
        summary["pending_decisions"] = pending_on_board(workstream, governing)
    return {"paused": summary is not None, "pause": summary}


def listed_paused(workstreams: Sequence[str], board: Optional[str] = None) -> dict[str, Optional[bool]]:
    """``{workstream: paused}`` of a `/v2` list page as `pause_fields` reads each (``None`` for every one while a store
    fails its checks), from one health-checked batch read (`pause.listed_states`) whatever the number of paused
    Workstreams: no per-Workstream read and no pause summary. Reads only; never raises."""
    names = list(dict.fromkeys(workstreams))
    listed = _listed_states(names, board)
    return {ws: None if listed is None else listed.get(ws) for ws in names}


def detail_pause_fields(workstream: str, board: Optional[str] = None) -> dict[str, Any]:
    """`pause_fields` of the `/v2` detail's Workstream: the list's read first (`listed_paused`: like every `/v2` read it
    leaves no sidecar file), and the full read with its ``pause`` summary only when that reads paused, so list, detail
    and status agree. Reads only; never raises."""
    paused = listed_paused([workstream], board)[workstream]
    return pause_fields(workstream, board) if paused else {"paused": paused, "pause": None}


def _listed_states(names: list[str], board: Optional[str]) -> Optional[dict[str, Optional[bool]]]:
    from .pause import listed_states

    for _ in range(2):  # a write landing under an idle store's immutable read is read again once
        try:
            return listed_states(names, board=board) if names else {}
        except StoreChangedError:
            continue
        except (StateUnknown, ValueError, sqlite3.Error, OSError):
            return None
    return None


def workstream_status(
    *,
    workstream: Optional[str] = None,
    session_id: Optional[str] = None,
    board: Optional[str] = None,
) -> dict[str, Any]:
    """Return current Kanban cards, phase counts, and live high-rigor panel consensus for a workstream; with a named
    ``workstream``, its read-only ``paused`` flag and ``pause`` summary too."""
    db_path = resolve_kanban_db_path(board)
    data = thread_cards(db_path, session_id=session_id, workstream=workstream)
    findings = status_findings(db_path, runs_root=default_runs_root())
    progress = build_progress_for_cards(db_path, data.get("cards", []))
    for card in data.get("cards", []):
        card["watchdog_finding"] = findings.get(str(card.get("id")))
        card["build_progress"] = progress.get(str(card.get("id")))
    panel_ids = sorted({str(c["panel_id"]) for c in data.get("cards", []) if c.get("panel_id")})
    panels: list[dict[str, Any]] = []
    if panel_ids:
        grouped = facade().load_panel_lanes(db_path, panel_ids=panel_ids)
        panels = sorted(
            (
                facade().summarize_panel(pid, lanes, expected_lane_ids=facade().expected_panel_lane_ids(pid, lanes))
                for pid, lanes in grouped.items()
            ),
            key=lambda p: (p.get("created_at") or 0, p.get("seq") or 0),
            reverse=True,
        )
    pause = pause_fields(workstream, board)
    return {
        "ok": True,
        "workstream": workstream,
        **pause,
        "settings_merge_policy": load_settings(use_root=True).get("default_merge_policy", "ask"),
        **settings_value("publish_policy", resolve_default_publish_policy),
        **settings_value("gate_verify_on_ci", resolve_default_gate_verify_on_ci),
        **settings_value("merge_method", resolve_default_merge_method),
        **data,
        "panels": panels,
    }
