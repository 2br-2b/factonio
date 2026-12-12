"""Public governing-trail projection (`GET /cards` ``workstreams[ws].governing_trail``). Zero I/O.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from ...foundation.validators import FULL_SHA_RE, validate_change_id, validate_default_branch
from ...foundation.vocabulary import contains_holdout_reference
from ...trail.countersign import COUNTERSIGN_ACTORS, COUNTERSIGN_DECISION
from .core import EMPTY_COUNTS, SPAWN_LANE_KEYS


# --- Public governing-trail projection (`GET /cards` ``workstreams[ws].governing_trail``) ---------------------

# Exactly the row keys and the per-decision ``evidence`` keys the panel (`compute_panels`, Desktop `panels.ts`),
# design-approval (`design_awaiting`, `designApprovalState`) and merged-PR (`isUnitMerged`) readers use. Every value
# must also pass a strict grammar (safe ID, path-free text, non-negative count, canonical repo / PR URL); anything
# else (``why`` / ``actor`` outside ``countersign_rejection`` rows, supersession links, host paths anywhere inside a
# string) never leaves the server.
_GOVERNING_ROW_KEYS = ("id", "ts", "workstream", "repo_slug", "phase", "card_id", "decision", "result")
_SAFE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
# Any slash, backslash or tilde (``/srv/x``, ``file://``, ``~/``, ``C:\``, ``\\host``) or control character.
_UNSAFE_TEXT_RE = re.compile(r"[/\\~\x00-\x1f\x7f-\x9f\u2028\u2029]")
# A forge change URL: GitHub ``/pull/<n>`` or GitLab ``/-/merge_requests/<n>`` on any host (nested group paths).
_CHANGE_URL_RE = re.compile(
    r"\Ahttps://[a-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9_.-]+){2,}/(?:pull|-/merge_requests)/[1-9][0-9]{0,9}\Z"
)
_REPO_PATH_RE = re.compile(r"\A[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\Z")
_LANE_REF_KEYS = ("task_id", "id")


def _pub_id(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _SAFE_ID_RE.match(value) else None


def _pub_text(value: Any) -> Optional[str]:
    ok = isinstance(value, str) and value.strip() and len(value) <= 500 and not _UNSAFE_TEXT_RE.search(value)
    return value if ok else None


def _pub_count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _pub_bool(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _pub_change_id(value: Any) -> Optional[int | str]:
    """A positive change number, or a local branch name (`validate_change_id` on the ``local`` forge)."""
    if isinstance(value, int):
        return value if _pub_count(value) else None
    try:
        return validate_change_id(value, forge="local") if isinstance(value, str) and len(value) <= 200 else None
    except ValueError:
        return None


def _pub_pr_number(value: Any) -> Optional[int]:
    return value if _pub_count(value) else None


def _pub_repo(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _REPO_PATH_RE.match(value) else None


def _pub_change_url(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _CHANGE_URL_RE.match(value) else None


def _pub_branch(value: Any) -> Optional[str]:
    try:
        return validate_default_branch(value) if isinstance(value, str) and len(value) <= 200 else None
    except ValueError:
        return None


def _pub_full_sha(value: Any) -> Optional[str]:
    return value.lower() if isinstance(value, str) and FULL_SHA_RE.fullmatch(value) else None


def _pub_ids(value: Any) -> Optional[list[str]]:
    return [x for x in value if _pub_id(x)] if isinstance(value, list) else None


def _pub_keyed(lane: Any, keys: Sequence[str]) -> dict[str, str]:
    return {k: lane[k] for k in keys if _pub_id(lane.get(k))} if isinstance(lane, Mapping) else {}


def _pub_lanes(value: Any) -> Optional[list[Any]]:
    """Lane references projected to a safe scalar ID or ``{task_id, id}``; unusable lanes are dropped."""
    if not isinstance(value, list):
        return None
    refs = [_pub_id(lane) or _pub_keyed(lane, _LANE_REF_KEYS) for lane in value]
    return [r for r in refs if r]


def _pub_panel_lanes(value: Any) -> Optional[list[dict[str, str]]]:
    if not isinstance(value, list):
        return None
    lanes = [_pub_keyed(lane, SPAWN_LANE_KEYS) for lane in value]
    return [lane for lane in lanes if lane]


_PUBLISH_FIELDS: dict[str, Any] = {
    "change_id": _pub_pr_number, "repo": _pub_repo, "branch": _pub_branch, "base_branch": _pub_branch,
    "head_sha": _pub_full_sha, "url": _pub_change_url,
}
_EVIDENCE_PROJECTIONS: dict[str, dict[str, Any]] = {
    "spawn_verify": {"panel_id": _pub_id, "panel_lanes": _pub_panel_lanes, "expected_lane_ids": _pub_ids,
                     "expected_lane_count": _pub_count, "lanes": _pub_lanes},
    "verify_panel_consensus": {"panel_id": _pub_id, "lanes": _pub_lanes, "lane_fingerprint": _pub_text,
                               "expected_lane_ids": _pub_ids, "expected_lane_count": _pub_count,
                               "lane_count": _pub_count, "missing_lane_ids": _pub_ids,
                               "has_disagreement": _pub_bool, "disagreement_summary": _pub_text},
    "land_change": {"change_id": _pub_change_id, "repo": _pub_repo, "url": _pub_change_url},
    COUNTERSIGN_DECISION: {"change_id": _pub_change_id, "repo": _pub_repo, "head_sha": _pub_full_sha,
                           "verify_card_ids": _pub_ids, "panel_id": _pub_id},
    # Historical read-only pre-rename rows: numbered Changes only, never a branch string.
    "merge_pr": {"pr_number": _pub_pr_number, "change_id": _pub_pr_number, "repo": _pub_repo, "url": _pub_change_url},
    # Published numbered Changes only (`published_changes_from_trail`), never a branch-string change id.
    "publish_change": _PUBLISH_FIELDS,
    "publish_pr": {"pr_number": _pub_pr_number, **_PUBLISH_FIELDS},
}


def _public_governing_evidence(decision: Any, ev: Any) -> dict[str, Any]:
    """Decision-specific evidence allowlist; design and every other decision expose ``{}``."""
    fields = _EVIDENCE_PROJECTIONS.get(decision, {}) if isinstance(decision, str) else {}
    if not isinstance(ev, Mapping):
        return {}
    projected = {key: project(ev.get(key)) for key, project in fields.items()}
    if decision in ("merge_pr", "publish_pr") and "change_id" in ev and projected["change_id"] is None:
        # A present-but-invalid canonical key wins over the legacy one (`merged_prs_from_trail`): never expose
        # `pr_number` as a usable fallback target.
        projected["pr_number"] = None
    return {key: value for key, value in projected.items() if value is not None}


def _pub_row_value(value: Any) -> Any:
    finite = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return value if finite or value == "" or _pub_text(value) is not None else None


def public_governing_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """The allowlisted public shape of one governing `trail.db` row: `_GOVERNING_ROW_KEYS` path-free scalars,
    (``None`` when missing or unsafe), ``is_superseded`` and the decision-specific ``evidence``; a
    ``countersign_rejection`` row also carries its owner ``actor`` (``cli`` / ``human``) and path-free ``why``."""
    out = {k: _pub_row_value(row.get(k)) for k in _GOVERNING_ROW_KEYS}
    out["is_superseded"] = row.get("is_superseded") is True
    out["evidence"] = _public_governing_evidence(row.get("decision"), row.get("evidence"))
    if row.get("decision") == COUNTERSIGN_DECISION:
        actor, why = row.get("actor"), _pub_text(row.get("why"))
        out["actor"] = actor if actor in COUNTERSIGN_ACTORS else None
        out["why"] = why if why is not None and not contains_holdout_reference(why) else None
    return out


def empty_session() -> dict[str, Any]:
    return {"workstreams": [], "counts": dict(EMPTY_COUNTS)}
