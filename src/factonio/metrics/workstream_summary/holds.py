"""Unit holds: the Mechanical Verification checks (desktop `resolveUnitMechanicalVerification`) and the live
Merge Gate hold (desktop `ci.ts` `resolveUnitMergeGate` + `workstreams.ts` `gateStatus`). Zero I/O.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Optional, Sequence

from ...foundation.ports import CHANGE_STATES
from ...foundation.validators import FULL_SHA_RE
from ...foundation.vocabulary import canonical_or_legacy
from .core import (
    Card,
    is_str_in,
    latest_card,
    list_or_empty,
    norm_phase,
    num_or_zero,
    positive_int,
    repo_key,
    ts_seconds,
)


# --- Mechanical Verification hold (desktop `resolveUnitMechanicalVerification`) -------------------------------

_CHECK_STATUSES = frozenset({"pass", "fail", "pending", "skipped"})


def _check_status(value: Any, default: str, live: bool = False) -> str:
    if live and is_str_in(value, ("queued", "running")):
        return str(value)
    return str(value) if is_str_in(value, _CHECK_STATUSES) else default


def _gate_matches(gate: Mapping[str, Any], unit: Mapping[str, Any]) -> bool:
    want = repo_key(unit.get("repo"))
    if want and repo_key(gate.get("repo_slug") or gate.get("repo")) != want:
        return False
    if unit.get("kind") == "pr":
        number = positive_int(unit.get("number"))
        return gate.get("target_mode") == "pr" and number is not None and gate.get("pr_number") == number
    branch = gate.get("branch")
    return unit.get("kind") == "local" and gate.get("target_mode") == "local" and branch == unit.get("branch")


def _harness_status(mc: Any) -> Any:
    """Desktop `mechanicalChecksStatus`: failed sub-checks or a non-``True`` historical ``cqs_ok`` fail closed."""
    if not isinstance(mc, Mapping):
        return mc if isinstance(mc, str) else None
    failed = mc.get("failed_sub_checks", [])
    cqs_failed = "cqs_ok" in mc and mc["cqs_ok"] is not True
    return mc.get("status") if isinstance(failed, list) and not failed and not cqs_failed else "fail"


def _gate_status(gate: Mapping[str, Any], live: bool) -> str:
    if live:
        return "running"
    harness = _harness_status(canonical_or_legacy(gate, "mechanical_checks", "local_layer_a"))
    status = _check_status(gate.get("status"), "pending")
    if gate.get("harness_present") is False:
        if status not in ("pass", "skipped"):
            return status
        ci = gate.get("ci_gate")
        ci_state = _check_status(ci.get("status") if isinstance(ci, Mapping) else None, "pending")
        return "fail" if harness == "fail" else ci_state if ci_state in ("fail", "pending") else "skipped"
    bound = _check_status(harness, "pending")
    return bound if status == "pass" and bound in ("fail", "pending") else status


def receipt_status(gate: Mapping[str, Any]) -> str:
    """One receipt's Mechanical Verification status (``running`` for a live run in progress)."""
    return _gate_status(gate, gate.get("live") is True and gate.get("status") == "running")


def receipt_checks(gate: Mapping[str, Any]) -> dict[str, Any]:
    """``{status, blocked, live, receipt}`` of one chosen Mechanical Verification receipt."""
    live = gate.get("live") is True and gate.get("status") == "running"
    status = _gate_status(gate, live)
    return {"status": status, "blocked": status in ("fail", "pending"), "live": live, "receipt": gate}


def round_checks(receipts: Sequence[Any]) -> Optional[dict[str, Any]]:
    """The `unit_checks` shape of the current round's governing receipt (`evidence.attribute`), ``None`` without one."""
    gate = receipts[-1].governing if receipts else None
    return None if gate is None else receipt_checks(gate)


def unit_checks(unit: Mapping[str, Any], gates: Any) -> Optional[dict[str, Any]]:
    """``{status, blocked, live, receipt}`` of the Unit's Mechanical Verification (``receipt``: the one repo-scoped
    receipt it was decided from), else ``None`` (no receipt, or its newest Build started after the receipt: a Retry
    whose checks have not run yet)."""
    gate = next((g for g in list_or_empty(gates) if isinstance(g, Mapping) and _gate_matches(g, unit)), None)
    if gate is None:
        return None
    build = latest_card(c for c in unit["cards"] if norm_phase(c) == "build")
    gate_at = ts_seconds(gate.get("ts"))
    if build is not None and gate_at is not None and num_or_zero(build.get("created_at")) > gate_at:
        return None
    return receipt_checks(gate)


# --- Live Merge Gate hold (desktop `ci.ts` `resolveUnitMergeGate` + `workstreams.ts` `gateStatus`) ------------

_REMOTE_FORGES = frozenset({"github", "gitlab"})
_ISO_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
_CHECK_ROWS = frozenset({"fail", "running", "queued", "pass", "skipped"})
_CI_CLEAR = frozenset({"pass", "none"})


def _full_sha(value: Any) -> Optional[str]:
    return value.lower() if isinstance(value, str) and FULL_SHA_RE.fullmatch(value.lower()) else None


def _iso_seconds(value: Any) -> Optional[float]:
    """Desktop `trailMs(isoOrNull(v))` in seconds: an ISO-8601 date-time string only."""
    return ts_seconds(value) if isinstance(value, str) and _ISO_DATE_TIME.match(value) else None


def unit_head(cards: Sequence[Card]) -> Optional[str]:
    """Desktop `unitHeadSha`: the newest card (by creation, later wins ties) carrying a full head SHA on its PR."""
    best: Optional[tuple[float, str]] = None
    for card in cards:
        pr = card.get("pr")
        sha = _full_sha(pr.get("head_sha")) if isinstance(pr, Mapping) else None
        at = num_or_zero(card.get("created_at"))
        if sha and (best is None or at >= best[0]):
            best = (at, sha)
    return best[1] if best else None


def _build_at(cards: Sequence[Card]) -> Optional[float]:
    """Desktop `latestBuildAt`: the newest Build card's start (else creation), epoch seconds.
    shortcut: only numeric timestamps count (served cards never carry string epochs); widen if the wire changes."""
    starts = (c.get("started_at") if c.get("started_at") is not None else c.get("created_at")
              for c in cards if norm_phase(c) == "build")
    return max((float(t) for t in starts if isinstance(t, (int, float)) and not isinstance(t, bool)
                and math.isfinite(t)), default=None)


def _error_fits_head(snap: Mapping[str, Any], head: Optional[str]) -> bool:
    if snap.get("head_sha") is None:
        return True
    sha = _full_sha(snap.get("head_sha"))
    return sha is not None and (head is None or sha == head)


def _snapshot_at(raw: Any, number: int, repo: str, head: Optional[str]) -> Optional[float]:
    """A usable snapshot's ``checked_at`` (epoch seconds), else ``None`` (desktop `snapshotFor` + `errorFitsHead`)."""
    if not isinstance(raw, Mapping) or raw.get("forge") not in _REMOTE_FORGES:
        return None
    same = type(raw.get("change_id")) is int and raw.get("change_id") == number
    same = same and repo_key(raw.get("repo_slug") or raw.get("repo")) == repo_key(repo)
    fits = raw.get("ok") is True or _error_fits_head(raw, head)
    return _iso_seconds(raw.get("checked_at")) if same and fits else None


def _pick_snapshot(snapshots: Any, number: int, repo: str, head: Optional[str]) -> Optional[Mapping[str, Any]]:
    """Desktop `pickSnapshot`: the newest matching snapshot by ``checked_at`` (the first wins ties)."""
    best: Optional[tuple[float, Mapping[str, Any]]] = None
    for raw in list_or_empty(snapshots):
        at = _snapshot_at(raw, number, repo, head)
        if at is not None and (best is None or at > best[0]):
            best = (at, raw)
    return best[1] if best else None


def _unit_forge(cards: Sequence[Card]) -> Optional[str]:
    for card in cards:
        change = card.get("change")
        forge = change.get("forge") if isinstance(change, Mapping) else None
        if forge in ("github", "gitlab", "local"):
            return str(forge)
    return None


def _outdated(snap: Mapping[str, Any], head: Optional[str], build_at: Optional[float]) -> bool:
    """Desktop `isSnapshotOutdated`: no full head on either side, a head mismatch, or checked before the Build."""
    snap_head = _full_sha(snap.get("head_sha"))
    if not snap_head or not head or snap_head != head:
        return True
    checked = ts_seconds(snap.get("checked_at"))
    return build_at is not None and (checked is None or build_at > checked)


def _ci_state(snap: Mapping[str, Any]) -> str:
    """Desktop `deriveCiCell(...).state` of a pinned snapshot (skipped checks never count)."""
    raw = snap.get("ci")
    ci: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    rows = [r for r in list_or_empty(ci.get("checks")) if isinstance(r, Mapping) and is_str_in(r.get("status"), _CHECK_ROWS)]
    counted = [r["status"] for r in rows if r["status"] != "skipped"]
    truncated = ci.get("checks_truncated") is True
    if not counted and not truncated:
        return "none" if snap.get("has_required_checks") is False else "pending"
    if any(r["status"] == "fail" and r.get("optional") is not True for r in rows):
        return "fail"
    if truncated:
        return "unknown"
    if "running" in counted:
        return "running"
    return "pending" if "queued" in counted or ci.get("head_rollup_state") in ("EXPECTED", "PENDING") else "pass"


def unit_gate_hold(unit: Mapping[str, Any], snapshots: Any) -> Optional[dict[str, Any]]:
    """The status a live ``change_gates`` snapshot imposes on an open remote Change's Unit, else ``None``: an
    unreachable forge reads ``CI unavailable``, failing CI ``Blocked``, and CI running, waiting, unknown or not
    pinned to the Unit's current full head and Build ``Waiting on CI`` (desktop `gateStatus`)."""
    gate = unit_gate_snapshot(unit, snapshots)
    if gate is None or gate["snapshot"].get("state") in ("merged", "closed"):
        return None
    if gate["snapshot"].get("ok") is not True:
        return status_row("attention", "warn", "CI unavailable")
    ci = "outdated" if gate["stale"] else gate["ci"]
    if ci == "fail":
        return status_row("attention", "bad", "Blocked")
    return None if ci in _CI_CLEAR else status_row("gate_wait", "warn", "Waiting on CI")


def unit_gate_snapshot(unit: Mapping[str, Any], snapshots: Any) -> Optional[dict[str, Any]]:
    """``{snapshot, head_sha, stale, ci}`` of an open remote Change Unit's newest usable stored Merge Gate snapshot
    (the one `unit_gate_hold` reads), else ``None``: ``stale`` when it is not pinned to the Unit's current full head
    or predates its newest Build; ``ci`` is the desktop `deriveCiCell` state."""
    cards, number = unit["cards"], unit["number"]
    if unit["kind"] != "pr" or unit["merged"] or number is None or _unit_forge(cards) == "local":
        return None
    head = unit_head(cards)
    snap = _pick_snapshot(snapshots, number, unit["repo"], head)
    if snap is None:
        return None
    return {"snapshot": snap, "head_sha": head, "stale": _outdated(snap, head, _build_at(cards)),
            "ci": _ci_state(snap)}


def settled_gate_snapshot(unit: Mapping[str, Any], snapshots: Any) -> Optional[dict[str, Any]]:
    """``{snapshot, head_sha, stale: False, ci}`` of a merged remote Change Unit whose newest usable stored Merge Gate
    snapshot is ``ok`` and pinned to the Unit's full head, else ``None``. Only the merged ``merge_gate`` view reads
    it: holds, needs and actions keep `unit_gate_snapshot` (``None`` for a merged Unit)."""
    cards, number = unit["cards"], unit["number"]
    if unit["kind"] != "pr" or not unit["merged"] or number is None or _unit_forge(cards) == "local":
        return None
    head = unit_head(cards)
    snap = _pick_snapshot(snapshots, number, unit["repo"], head)
    if head is None or snap is None or snap.get("ok") is not True or _full_sha(snap.get("head_sha")) != head:
        return None
    return {"snapshot": snap, "head_sha": head, "stale": False, "ci": _ci_state(snap)}


def change_lifecycle(unit: Mapping[str, Any], snapshots: Any) -> str:
    """``open`` / ``merged`` / ``closed`` / ``unknown``: a Unit's Change as last confirmed. A landed Unit (trail
    ``merged``) is ``merged``; an unlanded local branch (or local-forge Change) is ``open``; a remote Change reads the
    newest stored Merge Gate snapshot with a non-null ``state`` at any head (an error snapshot's ``null`` state never
    demotes it), else ``unknown``."""
    if unit["merged"]:
        return "merged"
    if unit["kind"] == "local" or (unit["kind"] == "pr" and _unit_forge(unit["cards"]) == "local"):
        return "open"
    if unit["kind"] != "pr" or unit["number"] is None:
        return "unknown"
    stated = [s for s in list_or_empty(snapshots) if isinstance(s, Mapping) and s.get("state") in CHANGE_STATES]
    snap = _pick_snapshot(stated, unit["number"], unit["repo"], None)
    return str(snap["state"]) if snap is not None else "unknown"


def status_row(state: str, tone: Optional[str], badge: str) -> dict[str, Any]:
    return {"state": state, "tone": tone, "badge": badge}
