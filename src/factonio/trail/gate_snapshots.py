"""Remote Merge Gate snapshots: one atomic, barrier-scrubbed JSON file per numbered Change, outside every checkout.

`<root HERMES_HOME>/plugin-data/factonio/pr-gates/<sha256>.json`, keyed by the canonical ``(repo_slug, change_id)``
(`gate_snapshot_key`), so same-number Changes in distinct repositories never share a file. Every remote gate
inspection (`repos.inspect_pr_gate` / `repos.pr_gate.inspect_forge_gate`) replaces the file atomically through
`capture_gate_snapshot` (never for the local forge); `read_gate_snapshots_for_targets` is strictly read-only (never
``mkdir``) and fails closed on a missing directory, symlinks, special files, malformed or barrier-tainted JSON and a
file not named by its own key.

Pure core (zero I/O): `gate_snapshot_key`, `public_check_name`, `classify_gate_error`, `resolve_has_required_checks`,
`readiness_confirmed`, `build_gate_snapshot`, `normalize_gate_snapshot`, `gate_snapshot_ttl_s`, `is_gate_snapshot_due` and
`public_gate_snapshot`. Shell: `write_gate_snapshot`, `read_gate_snapshot`, `read_gate_snapshots_for_targets` and
`capture_gate_snapshot`. Snapshots hold only public check names (``Check name withheld`` when a name carries a
barrier marker, a control character or a host path), statuses, counts, durations, forge enums and ISO timestamps:
never per-check URLs, logs or raw error text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Mapping
from typing import Any, Iterable, Optional

from ..config.config import PLUGIN_ID, get_root_hermes_home_path
from ..foundation.validators import is_full_sha
from ..foundation.vocabulary import (
    HOST_PATH_RE,
    contains_holdout_reference,
    duration_or_none,
    forge_display_name,
    format_change_ref,
    is_host_path_value,
    is_utf8_text,
    scrub_public,
)
from .live_progress import (
    atomic_write_json,
    canonical_repo_key,
    iso_utc,
    parse_iso_utc,
    read_regular_json,
    real_dir,
)

logger = logging.getLogger(__name__)

GATE_SNAPSHOT_SCHEMA_VERSION = 1
PR_GATES_DIRNAME = "pr-gates"
MAX_GATE_CHECKS = 200
MAX_APPROVAL_GATES = 50
PENDING_TTL_S = 25
TERMINAL_TTL_S = 180
WITHHELD_CHECK_NAME = "Check name withheld"
GATE_FORGES: tuple[str, ...] = ("github", "gitlab")
GATE_ERROR_KINDS: tuple[str, ...] = ("unreachable", "auth", "not_found", "query_error")
GATE_SOURCES: tuple[str, ...] = (
    "change_gate", "mechanical_verify", "land_change", "background_refresh", "manual_refresh",
)
GATE_CHECK_STATUSES: tuple[str, ...] = ("pass", "fail", "running", "queued", "skipped")
CHANGE_STATES: tuple[str, ...] = ("open", "merged", "closed")  # `ports.CHANGE_STATES`, lowercase
_PENDING_CHECK_STATUSES = ("running", "queued")
_MAX_NAME_CHARS = 200
_MAX_TEXT_CHARS = 500
_SNAPSHOT_NAME_RE = re.compile(r"[0-9a-f]{64}\.json")
_FORGE_ENUM_RE = re.compile(r"[A-Z][A-Z_]{0,39}")
_CATEGORY_RE = re.compile(r"[a-z][a-z_]{0,39}")
_ERROR_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("not_found", ("not found", "could not resolve", "http 404", "404 not found")),
    ("auth", ("http 401", "http 403", "bad credentials", "not logged", "auth login", "authentication",
              "unauthorized", "forbidden", "resource not accessible")),
    ("unreachable", ("timeout", "timed out", "connection", "network", "unreachable", "no such host", "dial tcp",
                     "http 5", "bad gateway", "service unavailable", "eof", "tls", "rate limit", "no such file",
                     "temporarily")),
)
_BEHIND_KNOWN_STATES = frozenset({"CLEAN", "BLOCKED", "HAS_HOOKS", "UNSTABLE", "DIRTY", "DRAFT"})
_REVIEW_APPROVAL = {"APPROVED": True, "CHANGES_REQUESTED": False, "REVIEW_REQUIRED": False}
_MERGEABLE = {"MERGEABLE": True, "CONFLICTING": False}


# ---------------------------------------------------------------------------------------------------------------
# Pure core
# ---------------------------------------------------------------------------------------------------------------


class _Invalid(ValueError):
    """A snapshot field failed validation (the whole snapshot fails closed)."""


def _req(condition: bool) -> None:
    if not condition:
        raise _Invalid


def gate_snapshot_key(repo_slug: Any, change_id: Any) -> Optional[str]:
    """SHA-256 file key of ``json([canonical_repo_key(repo_slug), change_id])``; ``None`` for an unusable target."""
    slug = canonical_repo_key(repo_slug)
    if not slug or type(change_id) is not int or change_id < 1:
        return None
    return hashlib.sha256(json.dumps([slug, change_id]).encode("utf-8")).hexdigest()


def _clean_text(value: Any) -> bool:
    return (is_utf8_text(value) and bool(value.strip()) and value == value.strip() and len(value) <= _MAX_TEXT_CHARS
            and value.isprintable() and not contains_holdout_reference(value))


def public_check_name(name: Any) -> str:
    """``name`` (whitespace-trimmed) when it is short, printable and free of barrier markers and host paths, else
    `WITHHELD_CHECK_NAME` (the check stays listed, so counts and rows stay paired)."""
    if not is_utf8_text(name) or not name.strip() or len(name) > _MAX_NAME_CHARS or not name.isprintable():
        return WITHHELD_CHECK_NAME
    if contains_holdout_reference(name) or HOST_PATH_RE.search(name):
        return WITHHELD_CHECK_NAME
    return name.strip()


def classify_gate_error(message: Any) -> str:
    """The closed `GATE_ERROR_KINDS` class of a gate error message (``query_error`` when nothing matches)."""
    text = str(message or "").lower()
    return next((kind for kind, markers in _ERROR_MARKERS if any(m in text for m in markers)), "query_error")


def resolve_has_required_checks(entry_value: Any, head_rollup_state: Any) -> Optional[bool]:
    """``True`` when the repository requires checks or the head rollup still expects some, ``False`` only when the
    registry says none are required, else ``None`` (unknown)."""
    if entry_value is True or head_rollup_state in ("EXPECTED", "PENDING"):
        return True
    return False if entry_value is False else None


def _opt_bool(value: Any) -> Optional[bool]:
    _req(value is None or isinstance(value, bool))
    return value


def _strict_bool(value: Any) -> bool:
    _req(isinstance(value, bool))
    return bool(value)


def _opt_match(value: Any, pattern: re.Pattern[str]) -> Optional[str]:
    _req(value is None or (isinstance(value, str) and pattern.fullmatch(value) is not None))
    return value


def _opt_text(value: Any) -> Optional[str]:
    _req(value is None or _clean_text(value))
    return value


def _opt_url(value: Any) -> Optional[str]:
    _req(value is None or (_clean_text(value) and value.startswith(("https://", "http://")) and " " not in value))
    return value


def _opt_iso(value: Any) -> Optional[str]:
    _req(value is None or parse_iso_utc(value) is not None)
    return value


def _opt_count(value: Any) -> Optional[int]:
    _req(value is None or (type(value) is int and value >= 0))
    return value


def public_check_url(value: Any) -> Optional[str]:
    """A forge check run link when it is a clean ``https://`` URL without whitespace or an embedded host path, else
    ``None`` (the check row stays; only the link is dropped)."""
    ok = (_clean_text(value) and value.startswith("https://") and len(value) > len("https://")
          and not any(c.isspace() for c in value) and not is_host_path_value(value))
    return value if ok else None


def _norm_check(raw: Any) -> dict[str, Any]:
    _req(isinstance(raw, Mapping) and raw.get("status") in GATE_CHECK_STATUSES)
    duration = raw.get("duration_s")
    _req(duration is None or duration_or_none(duration) is not None)
    return {"name": public_check_name(raw.get("name")), "status": raw["status"],
            "optional": _strict_bool(raw.get("optional", False)), "duration_s": duration_or_none(duration),
            "url": public_check_url(raw.get("url"))}


def _norm_ci(raw: Any) -> dict[str, Any]:
    _req(isinstance(raw, Mapping) and isinstance(raw.get("checks"), list))
    raw_checks = raw["checks"]
    checks = [_norm_check(c) for c in raw_checks[:MAX_GATE_CHECKS]]
    statuses = [c["status"] for c in checks]
    return {
        "checks_passed": statuses.count("pass"), "checks_failed": statuses.count("fail"),
        "checks_pending": sum(statuses.count(s) for s in _PENDING_CHECK_STATUSES),
        "checks_skipped": statuses.count("skipped"),
        "checks_truncated": _strict_bool(raw.get("checks_truncated", False)) or len(raw_checks) > MAX_GATE_CHECKS,
        "head_rollup_state": _opt_match(raw.get("head_rollup_state"), _FORGE_ENUM_RE), "checks": checks,
    }


def _norm_reviews(raw: Any) -> dict[str, Any]:
    _req(isinstance(raw, Mapping) and isinstance(raw.get("approval_gates", []), list))
    gates = raw.get("approval_gates", [])
    return {
        "approved": _opt_bool(raw.get("approved")),
        "review_decision": _opt_match(raw.get("review_decision"), _FORGE_ENUM_RE),
        "unresolved_threads": _opt_count(raw.get("unresolved_threads")),
        "threads_truncated": _strict_bool(raw.get("threads_truncated", False)),
        "approval_gates": [public_check_name(g) for g in gates[:MAX_APPROVAL_GATES]],
        "clear_confirmed": _strict_bool(raw.get("clear_confirmed", False)),
    }


def _norm_branch(raw: Any) -> dict[str, Any]:
    _req(isinstance(raw, Mapping))
    return {
        "mergeable": _opt_bool(raw.get("mergeable")),
        "merge_state_status": _opt_match(raw.get("merge_state_status"), _FORGE_ENUM_RE),
        "conflicts": _opt_bool(raw.get("conflicts")), "behind": _opt_bool(raw.get("behind")),
        "draft": _strict_bool(raw.get("draft", False)),
    }


def _norm_identity(raw: Mapping[str, Any]) -> dict[str, Any]:
    forge, change_id, slug = raw.get("forge"), raw.get("change_id"), raw.get("repo_slug")
    _req(forge in GATE_FORGES and gate_snapshot_key(slug, change_id) is not None and slug == canonical_repo_key(slug))
    _req(_clean_text(raw.get("repo")) and raw.get("source") in GATE_SOURCES)
    _req(parse_iso_utc(raw.get("checked_at")) is not None and raw.get("state") in (None, *CHANGE_STATES))
    head = raw.get("head_sha")
    _req(head is None or is_full_sha(head))
    return {
        "repo": raw["repo"], "repo_slug": slug, "forge": forge, "forge_label": forge_display_name(forge),
        "change_id": change_id, "change_ref": format_change_ref(forge, change_id), "url": _opt_url(raw.get("url")),
        "state": raw.get("state"), "head_sha": head.lower() if head else None,
        "base_branch": _opt_text(raw.get("base_branch")), "checked_at": raw["checked_at"],
        "last_ok_at": _opt_iso(raw.get("last_ok_at")),
        "source": raw["source"],
    }


def readiness_confirmed(has_required_checks: Optional[bool], ci: Mapping[str, Any], reviews: Mapping[str, Any],
                        branch: Mapping[str, Any]) -> bool:
    """Whether normalized ``ci`` / ``reviews`` / ``branch`` facts confirm merge readiness: the forge says mergeable,
    the Change is no draft, every counted check settled green and untruncated (``0`` counted only when
    ``has_required_checks is False``), and review clearance is confirmed. Any unknown (``None``) fact is ``False``."""
    counted = ci["checks_passed"] + ci["checks_failed"]
    ci_ok = (ci["checks_failed"] == 0 and ci["checks_pending"] == 0 and ci["checks_truncated"] is False
             and (counted > 0 or has_required_checks is False))
    reviews_ok = (reviews["clear_confirmed"] is True and reviews["approved"] is not False
                  and reviews["unresolved_threads"] == 0 and reviews["threads_truncated"] is False
                  and not reviews["approval_gates"])
    branch_ok = branch["mergeable"] is True and branch["conflicts"] is not True and branch["draft"] is False
    return ci_ok and reviews_ok and branch_ok


def _normalize(raw: Any) -> dict[str, Any]:
    _req(isinstance(raw, Mapping) and type(raw.get("schema_version")) is int)
    _req(raw["schema_version"] == GATE_SNAPSHOT_SCHEMA_VERSION)
    ok, error_kind = _strict_bool(raw.get("ok")), raw.get("error_kind")
    _req(error_kind is None if ok else error_kind in GATE_ERROR_KINDS)
    ci = _norm_ci(raw.get("ci"))
    claimed = _strict_bool(raw.get("ready_to_merge"))
    _req(ok or not (ci["checks"] or claimed))
    has_required = _opt_bool(raw.get("has_required_checks"))
    reviews, branch = _norm_reviews(raw.get("reviews")), _norm_branch(raw.get("branch"))
    return {
        "schema_version": GATE_SNAPSHOT_SCHEMA_VERSION, **_norm_identity(raw), "ok": ok, "error_kind": error_kind,
        "has_required_checks": has_required, "ci": ci, "reviews": reviews, "branch": branch,
        "blocker_category": _opt_match(raw.get("blocker_category"), _CATEGORY_RE),
        "ready_to_merge": claimed and readiness_confirmed(has_required, ci, reviews, branch),
    }


def normalize_gate_snapshot(raw: Any) -> Optional[dict[str, Any]]:
    """The canonical snapshot (counts recomputed from its own ``ci.checks``; ``ready_to_merge`` only when the gate
    claims it and `readiness_confirmed` agrees), or ``None`` on any malformed or
    barrier-tainted identity / enum / timestamp field (fail closed); tainted check names become
    `WITHHELD_CHECK_NAME`."""
    try:
        return _normalize(raw)
    except _Invalid:
        return None


def _enum_or_none(value: Any) -> Optional[str]:
    text = str(value or "").upper()
    return text if _FORGE_ENUM_RE.fullmatch(text) else None


def _reviews(gate: Mapping[str, Any], forge: str) -> dict[str, Any]:
    decision = _enum_or_none(gate.get("review_decision"))
    approved = _REVIEW_APPROVAL.get(decision or "")
    threads, raw_gates = gate.get("unresolved_threads"), gate.get("approval_gates")
    unresolved = len(threads) if isinstance(threads, list) else None
    truncated = gate.get("threads_truncated") is True
    approval_gates = [public_check_name(g) for g in raw_gates] if isinstance(raw_gates, list) else []
    authoritative = approved is True or (forge == "github" and decision is None)
    return {"approved": approved, "review_decision": decision, "unresolved_threads": unresolved,
            "threads_truncated": truncated, "approval_gates": approval_gates,
            "clear_confirmed": unresolved == 0 and not truncated and not approval_gates and authoritative}


def _behind(merge_state: Optional[str], trunk_drift: Any) -> Optional[bool]:
    if isinstance(trunk_drift, Mapping) and trunk_drift.get("ok") and trunk_drift.get("rebase_required"):
        return True
    if merge_state == "BEHIND":
        return True
    return False if merge_state in _BEHIND_KNOWN_STATES else None


def _branch(gate: Mapping[str, Any]) -> dict[str, Any]:
    mergeable = _MERGEABLE.get(_enum_or_none(gate.get("mergeable")) or "")
    merge_state = _enum_or_none(gate.get("merge_state_status"))
    conflicts = True if mergeable is False or merge_state == "DIRTY" else (False if mergeable is True else None)
    return {"mergeable": mergeable, "merge_state_status": merge_state, "conflicts": conflicts,
            "behind": _behind(merge_state, gate.get("trunk_drift")), "draft": gate.get("is_draft") is True}


def _ok_fields(gate: Mapping[str, Any], forge: str) -> dict[str, Any]:
    details, state, head = gate.get("check_details"), str(gate.get("state") or "").lower(), gate.get("head_sha")
    base, category = gate.get("base_branch"), gate.get("blocker_category")
    return {
        "state": state if state in CHANGE_STATES else None, "head_sha": head if is_full_sha(head) else None,
        "base_branch": base if _clean_text(base) else None, "error_kind": None,
        "ci": {"checks": details if isinstance(details, list) else [],
               "checks_truncated": gate.get("contexts_truncated") is True,
               "head_rollup_state": _enum_or_none(gate.get("head_rollup_state"))},
        "reviews": _reviews(gate, forge), "branch": _branch(gate),
        "blocker_category": category if isinstance(category, str) and _CATEGORY_RE.fullmatch(category) else None,
        "ready_to_merge": gate.get("ready_to_merge") is True,
    }


def _error_fields(gate: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "state": None, "head_sha": None, "base_branch": None, "error_kind": classify_gate_error(gate.get("error")),
        "ci": {"checks": [], "checks_truncated": False, "head_rollup_state": None},
        "reviews": {"approved": None, "review_decision": None, "unresolved_threads": None,
                    "threads_truncated": False, "approval_gates": [], "clear_confirmed": False},
        "branch": {"mergeable": None, "merge_state_status": None, "conflicts": None, "behind": None, "draft": False},
        "blocker_category": None, "ready_to_merge": False,
    }


def build_gate_snapshot(
    gate: Mapping[str, Any], *, repo_slug: str, forge: str, change_id: int, url: Optional[str],
    entry_has_required_checks: Any, source: str, checked_at: str, previous: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """The normalized snapshot of one `inspect_pr_gate` / `inspect_forge_gate` result (``None`` when it does not
    normalize). A failed gate (``ok: False``) clears every check and keeps ``previous``'s ``last_ok_at`` and
    lifecycle ``state`` (one file per Change: a forge outage never erases its last confirmed state)."""
    ok = gate.get("ok") is True
    rollup = _enum_or_none(gate.get("head_rollup_state")) if ok else None
    repo = gate.get("repo")
    kept = (previous or {}).get("state")
    fields = _ok_fields(gate, forge) if ok else {**_error_fields(gate), "state": kept if kept in CHANGE_STATES else None}
    return normalize_gate_snapshot({
        "schema_version": GATE_SNAPSHOT_SCHEMA_VERSION, "repo": repo, "repo_slug": canonical_repo_key(repo_slug),
        "forge": forge, "change_id": change_id, "url": url if _clean_text(url) else None, "ok": ok,
        "has_required_checks": resolve_has_required_checks(entry_has_required_checks, rollup),
        "checked_at": checked_at, "last_ok_at": checked_at if ok else (previous or {}).get("last_ok_at"),
        "source": source, **fields,
    })


def gate_snapshot_ttl_s(snapshot: Mapping[str, Any], head_sha: Optional[str] = None) -> int:
    """`TERMINAL_TTL_S` for a healthy snapshot with no pending checks (some counted, or none required) on the
    expected ``head_sha``; `PENDING_TTL_S` for an error, pending / running checks, a fail-closed empty state or a head
    mismatch."""
    raw_ci = snapshot.get("ci")
    ci: Mapping[str, Any] = raw_ci if isinstance(raw_ci, Mapping) else {}
    counted = int(ci.get("checks_passed") or 0) + int(ci.get("checks_failed") or 0)
    same_head = head_sha is None or snapshot.get("head_sha") == str(head_sha).lower()
    settled = counted > 0 or snapshot.get("has_required_checks") is False
    terminal = snapshot.get("ok") is True and ci.get("checks_pending") == 0 and same_head and settled
    return TERMINAL_TTL_S if terminal else PENDING_TTL_S


def is_gate_snapshot_due(snapshot: Optional[Mapping[str, Any]], now: datetime, *,
                         head_sha: Optional[str] = None) -> bool:
    """Whether ``snapshot`` needs a refresh at ``now``: missing, unparsable, future-dated or older than its TTL."""
    if snapshot is None:
        return True
    checked = parse_iso_utc(snapshot.get("checked_at"))
    if checked is None:
        return True
    age = (now - checked).total_seconds()
    return age < 0 or age >= gate_snapshot_ttl_s(snapshot, head_sha)


def public_gate_snapshot(snapshot: Any) -> Optional[dict[str, Any]]:
    """The `scrub_public`-cleaned normalized snapshot, or ``None`` when it does not normalize or still carries a
    barrier reference anywhere."""
    return _public_normalized(normalize_gate_snapshot(snapshot))


def _public_normalized(clean: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """`public_gate_snapshot` of an already normalized snapshot (`normalize_gate_snapshot` is idempotent)."""
    if clean is None:
        return None
    public = scrub_public(clean)
    return None if contains_holdout_reference(json.dumps(public, sort_keys=True, ensure_ascii=False)) else public


# ---------------------------------------------------------------------------------------------------------------
# Shell: atomic file I/O
# ---------------------------------------------------------------------------------------------------------------


def gate_snapshots_dir() -> Path:
    """``<root HERMES_HOME>/plugin-data/factonio/pr-gates`` (never created by a read)."""
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / PR_GATES_DIRNAME


def write_gate_snapshot(snapshot: Mapping[str, Any]) -> Path:
    """Atomically replace ``snapshot``'s file; ``ValueError`` when it does not normalize, ``OSError`` on I/O."""
    clean = normalize_gate_snapshot(snapshot)
    key = gate_snapshot_key(clean["repo_slug"], clean["change_id"]) if clean is not None else None
    if clean is None or key is None:
        raise ValueError("Merge Gate snapshot is malformed or barrier-tainted")
    return atomic_write_json(gate_snapshots_dir(), f"{key}.json", clean, prefix=".gate-")


def _load_gate_file(directory: Path, key: str) -> Optional[dict[str, Any]]:
    name = f"{key}.json"
    if not _SNAPSHOT_NAME_RE.fullmatch(name):
        return None
    clean = normalize_gate_snapshot(read_regular_json(directory / name))
    if clean is None or gate_snapshot_key(clean["repo_slug"], clean["change_id"]) != key:
        return None
    return clean


def read_gate_snapshot(repo_slug: Any, change_id: Any) -> Optional[dict[str, Any]]:
    """The stored normalized snapshot of ``(repo_slug, change_id)``, else ``None`` (strictly read-only)."""
    key, directory = gate_snapshot_key(repo_slug, change_id), gate_snapshots_dir()
    if key is None or not real_dir(directory):
        return None
    return _load_gate_file(directory, key)


def read_gate_snapshots_for_targets(targets: Iterable[Any]) -> list[dict[str, Any]]:
    """Public snapshots of every ``{repo_slug, change_id}`` target that has a valid file, one per key, in target order.

    Strictly read-only: opens only the exact ``<key>.json`` files (``O_NOFOLLOW | O_NONBLOCK`` + ``S_ISREG``), never
    creates the directory, and skips corrupt, symlinked, special, misnamed or barrier-tainted files without raising."""
    directory = gate_snapshots_dir()
    if not real_dir(directory):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for target in targets:
        raw: Mapping[str, Any] = target if isinstance(target, Mapping) else {}
        key = gate_snapshot_key(raw.get("repo_slug"), raw.get("change_id"))
        if key is None or key in seen:
            continue
        seen.add(key)
        public = _public_normalized(_load_gate_file(directory, key))
        if public is not None:
            out.append(public)
    return out


def gate_snapshot_tokens(targets: Iterable[Any]) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Freshness token of every file `read_gate_snapshots_for_targets` would open for ``targets``: sorted
    ``(key, (ino, size, mtime_ns))`` (``lstat``; ``(0,)`` absent, unstatable or without a real directory, exactly
    when the reader serves nothing). ``os.stat`` only: never opens or creates anything."""
    directory = gate_snapshots_dir()
    keys = sorted({k for t in targets if isinstance(t, Mapping)
                   and (k := gate_snapshot_key(t.get("repo_slug"), t.get("change_id"))) is not None})
    if not real_dir(directory):
        return tuple((key, (0,)) for key in keys)
    out: list[tuple[str, tuple[int, ...]]] = []
    for key in keys:
        try:
            st = os.stat(directory / f"{key}.json", follow_symlinks=False)
        except OSError:
            out.append((key, (0,)))
        else:
            out.append((key, (st.st_ino, st.st_size, st.st_mtime_ns)))
    return tuple(out)


def capture_gate_snapshot(
    gate: Any, *, repo_slug: Any, forge: Any, change_id: Any, url: Optional[str] = None,
    entry_has_required_checks: Any = None, source: str = "change_gate", now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Best-effort: build and atomically persist the snapshot of one remote gate result. Never raises and never alters
    ``gate``; ``None`` for the local forge, an unusable target or a failed write."""
    if forge not in GATE_FORGES or not isinstance(gate, Mapping) or gate_snapshot_key(repo_slug, change_id) is None:
        return None
    try:
        snapshot = build_gate_snapshot(
            gate, repo_slug=str(repo_slug), forge=str(forge), change_id=int(change_id), url=url,
            entry_has_required_checks=entry_has_required_checks, source=source,
            checked_at=iso_utc(now or datetime.now(timezone.utc)), previous=read_gate_snapshot(repo_slug, change_id),
        )
        if snapshot is None:
            return None
        write_gate_snapshot(snapshot)
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("factonio gate snapshot: capture skipped: %s", exc)
        return None
    return snapshot
