"""Specialist reviewer policy: fail-closed validation, normalization, digests, model selection and roster types.

Pure helpers with no I/O and no decisions about gates: the registry entry key `POLICY_KEY` holds the owner's list,
`specialist_policy_view` turns whatever is stored into one read view (an invalid policy is reported, never read as
empty), and `required_policy_revision` / `policy_digest` are the two digests every later reader binds to.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any, Optional, TypedDict

from ...foundation.vocabulary import REASONING_EFFORT_LEVELS, contains_holdout_reference

POLICY_KEY = "specialist_reviewers"
ROLES: tuple[str, ...] = ("required", "advisory")
VERDICTS: tuple[str, ...] = ("pass", "reject", "inconclusive")
MODEL_SELECTIONS: tuple[str, ...] = ("inherit", "chosen")
MAX_REVIEWERS = 8
MAX_NAME_CHARS = 80
MAX_BRIEF_CHARS = 8000
REVISION_SCHEMA_VERSION = 1
ROSTER_SCHEMA_VERSION = 1
ID_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")
# Provider and model ids: one token (no whitespace, backticks or control characters), so a stamp can carry them.
_MODEL_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}")
_REVIEWER_KEYS = frozenset({"id", "name", "role", "brief", "model"})
_MODEL_KEYS = frozenset({"provider", "model", "reasoning_effort"})
_BRIEF_CONTROLS_ALLOWED = frozenset("\n\t")


class SpecialistModel(TypedDict):
    provider: Optional[str]
    model: str
    reasoning_effort: Optional[str]


class SpecialistReviewer(TypedDict):
    """One stored policy entry (normalized: every key present, ``model`` ``None`` = inherit Code Check)."""

    id: str
    name: str
    role: str
    brief: str
    model: Optional[SpecialistModel]


class RosterReviewer(TypedDict):
    """One reviewer a Verify round recorded when it spawned (``spawn_verify`` evidence ``specialists.reviewers[]``)."""

    id: str
    name: str
    role: str
    brief_sha256: str
    model_selection: str
    model: dict[str, Any]
    card_id: Optional[str]
    start_error: Optional[str]


class Roster(TypedDict):
    """The additive ``spawn_verify`` evidence key ``specialists`` (absent when the policy is empty)."""

    schema_version: int
    policy_revision: Optional[str]
    base_branch: str
    reviewers: list[RosterReviewer]


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _has_control(text: str, allowed: frozenset[str] = frozenset()) -> bool:
    """A control character (outside ``allowed``) or a Unicode line / paragraph separator."""
    return any(unicodedata.category(c) in ("Cc", "Zl", "Zp") and c not in allowed for c in text)


def _clean_text(value: Any, label: str, *, max_chars: int, allowed: frozenset[str] = frozenset()) -> str:
    """``value`` itself when it is a non-blank string of at most ``max_chars`` with no disallowed control character
    and no hidden-scenario reference; ``ValueError`` naming ``label`` (never the value) otherwise."""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if not value.strip():
        raise ValueError(f"{label} must not be empty")
    if len(value) > max_chars:
        raise ValueError(f"{label} must be at most {max_chars} characters")
    if _has_control(value, allowed):
        raise ValueError(f"{label} must not contain control characters")
    if contains_holdout_reference(value):
        raise ValueError(f"{label} must not reference hidden verification scenarios")
    return value


def _optional_token(value: Any, label: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or _MODEL_TOKEN_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a single model token (letters, digits and . _ : / @ + -)")
    if contains_holdout_reference(value):
        raise ValueError(f"{label} must not reference hidden verification scenarios")
    return value


def validate_model(raw: Any, label: str) -> Optional[SpecialistModel]:
    """``None`` (inherit the Code Check model) or a chosen ``{provider, model, reasoning_effort}``."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be null (inherit the Code Check model) or an object")
    unknown = sorted(str(k) for k in raw if k not in _MODEL_KEYS)
    if unknown:
        raise ValueError(f"{label} has unknown field(s); allowed: {', '.join(sorted(_MODEL_KEYS))}")
    model = _optional_token(raw.get("model"), f"{label}.model")
    if model is None:
        raise ValueError(f"{label}.model is required for a chosen model")
    effort = raw.get("reasoning_effort")
    if effort is not None and (not isinstance(effort, str) or effort not in REASONING_EFFORT_LEVELS):
        raise ValueError(f"{label}.reasoning_effort must be one of {', '.join(REASONING_EFFORT_LEVELS)} or null")
    return {"provider": _optional_token(raw.get("provider"), f"{label}.provider"), "model": model,
            "reasoning_effort": effort}


def validate_reviewer(raw: Any, index: int) -> SpecialistReviewer:
    label = f"{POLICY_KEY}[{index}]"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be an object")
    unknown = sorted(str(k) for k in raw if k not in _REVIEWER_KEYS)
    if unknown:
        raise ValueError(f"{label} has unknown field(s); allowed: {', '.join(sorted(_REVIEWER_KEYS))}")
    rid = raw.get("id")
    if not isinstance(rid, str) or ID_RE.fullmatch(rid) is None or contains_holdout_reference(rid):
        raise ValueError(f"{label}.id must match ^[a-z][a-z0-9-]{{0,39}}$ and not reference hidden scenarios")
    name = _clean_text(raw.get("name"), f"{label}.name", max_chars=MAX_NAME_CHARS)
    if name != name.strip():
        raise ValueError(f"{label}.name must not start or end with whitespace")
    role = raw.get("role")
    if role not in ROLES:
        raise ValueError(f"{label}.role must be one of {', '.join(ROLES)}")
    brief = _clean_text(raw.get("brief"), f"{label}.brief", max_chars=MAX_BRIEF_CHARS,
                        allowed=_BRIEF_CONTROLS_ALLOWED)
    return {"id": rid, "name": name, "role": str(role), "brief": brief,
            "model": validate_model(raw.get("model"), f"{label}.model")}


def validate_policy(raw: Any) -> list[SpecialistReviewer]:
    """The normalized reviewer list of a stored or proposed policy; ``ValueError`` on the first violation."""
    if not isinstance(raw, list):
        raise ValueError(f"{POLICY_KEY} must be a list of reviewers")
    if len(raw) > MAX_REVIEWERS:
        raise ValueError(f"{POLICY_KEY} allows at most {MAX_REVIEWERS} reviewers")
    reviewers = [validate_reviewer(item, i) for i, item in enumerate(raw)]
    seen: set[str] = set()
    for i, reviewer in enumerate(reviewers):
        if reviewer["id"] in seen:
            raise ValueError(f"{POLICY_KEY}[{i}].id duplicates an earlier reviewer id")
        seen.add(reviewer["id"])
    return reviewers


def stored_policy(entry: Optional[Mapping[str, Any]]) -> Any:
    """The raw stored policy of a registry entry: ``[]`` when the key is absent, else exactly what is stored."""
    if entry is None or POLICY_KEY not in entry:
        return []
    return entry[POLICY_KEY]


def brief_sha256(brief: str) -> str:
    return _sha256(brief)


def required_policy_revision(reviewers: list[SpecialistReviewer]) -> Optional[str]:
    """SHA-256 of ``{"v": 1, "required": [{id, brief_sha256, model}]}`` (sorted by id); ``None`` with no required
    reviewer. Names, advisory reviewers and the resolved model never move it."""
    required = sorted((r for r in reviewers if r["role"] == "required"), key=lambda r: r["id"])
    if not required:
        return None
    payload = {"v": REVISION_SCHEMA_VERSION, "required": [
        {"id": r["id"], "brief_sha256": brief_sha256(r["brief"]), "model": r["model"]} for r in required]}
    return _sha256(_canonical_json(payload))


def policy_digest(raw: Any) -> Optional[str]:
    """SHA-256 of the canonical JSON of the whole stored value (concurrent-edit detection only); ``None`` when it
    cannot be serialized canonically."""
    try:
        return _sha256(_canonical_json(raw))
    except (TypeError, ValueError):
        return None


def model_selection(reviewer: SpecialistReviewer) -> dict[str, Any]:
    chosen = reviewer["model"]
    return {"selection": "inherit"} if chosen is None else {"selection": "chosen", **chosen}


def resolve_reviewer_model(reviewer: SpecialistReviewer, code_check_model: Mapping[str, Any]) -> dict[str, Any]:
    """The model a reviewer runs on: the Repository's resolved Code Check model on ``inherit``, else its choice."""
    chosen = reviewer["model"]
    if chosen is None:
        return {"provider": code_check_model.get("provider"), "model": code_check_model.get("model"),
                "reasoning_effort": code_check_model.get("reasoning_effort"),
                "source": f"inherit:{code_check_model.get('source') or 'unset'}"}
    return {**chosen, "source": f"specialist:{reviewer['id']}"}


_HEX64_RE = re.compile(r"[0-9a-f]{64}")


def _roster_row_ok(row: Any) -> bool:
    if not isinstance(row, Mapping):
        return False
    rid, digest, card = row.get("id"), row.get("brief_sha256"), row.get("card_id")
    return (isinstance(rid, str) and ID_RE.fullmatch(rid) is not None and row.get("role") in ROLES
            and isinstance(digest, str) and _HEX64_RE.fullmatch(digest) is not None
            and (card is None or isinstance(card, str) and bool(card.strip())))


def parse_roster(raw: Any) -> Optional[dict[str, Any]]:
    """The ``spawn_verify`` roster ``raw`` (``{policy_revision, base_branch, reviewers}``) when it has the exact
    Unit 2 shape: the integer schema 1, a 64-hex revision (``null`` only without a required reviewer), and reviewers
    with unique valid ids, a role, a 64-hex brief digest and a non-blank or null ``card_id``; else ``None`` (callers
    refuse it). An absent roster (``None``) is the empty roster of a policy-free round. ``base_branch`` is returned as
    recorded (``null`` is never a wildcard)."""
    if raw is None:
        return {"policy_revision": None, "base_branch": None, "reviewers": []}
    version = raw.get("schema_version") if isinstance(raw, Mapping) else None
    if type(version) is not int or version != ROSTER_SCHEMA_VERSION:  # `True` / `1.0` are not the schema 1
        return None
    revision, rows = raw.get("policy_revision"), raw.get("reviewers")
    if revision is not None and not (isinstance(revision, str) and _HEX64_RE.fullmatch(revision)):
        return None
    if not isinstance(rows, list) or not all(_roster_row_ok(r) for r in rows) \
            or len({r["id"] for r in rows}) != len(rows):
        return None
    if revision is None and any(r["role"] == "required" for r in rows):
        return None
    return {"policy_revision": revision, "base_branch": raw.get("base_branch"), "reviewers": [dict(r) for r in rows]}


def specialist_policy_view(raw: Any, code_check_model: Mapping[str, Any]) -> dict[str, Any]:
    """The read view of a stored policy (``specialists list``): ``valid`` / ``error``, both digests and every reviewer
    with its brief digest, model selection and resolved model. An invalid policy is ``valid: False`` with its
    ``error`` and no reviewers; callers must refuse it, never act on it as an empty policy."""
    digest = policy_digest(raw)
    try:
        reviewers = validate_policy(raw)
    except ValueError as exc:
        return {"valid": False, "error": str(exc), "policy_digest": digest, "required_policy_revision": None,
                "reviewers": []}
    return {
        "valid": True, "error": None, "policy_digest": digest,
        "required_policy_revision": required_policy_revision(reviewers),
        "reviewers": [{"id": r["id"], "name": r["name"], "role": r["role"], "brief": r["brief"],
                       "brief_sha256": brief_sha256(r["brief"]), "model": model_selection(r),
                       "resolved_model": resolve_reviewer_model(r, code_check_model)} for r in reviewers],
    }


_EDIT_FIELDS = frozenset({"name", "role", "brief", "model"})


def upsert_reviewer(current: list[SpecialistReviewer], rid: Any, fields: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The raw list with reviewer ``rid`` edited in place (only the given ``fields`` change; the ``id`` never does)
    or, when absent, appended (it then needs ``name``, ``role`` and ``brief``; an omitted ``model`` inherits). The
    caller validates the result with `validate_policy`."""
    unknown = sorted(str(k) for k in fields if k not in _EDIT_FIELDS)
    if unknown:
        raise ValueError(f"unknown reviewer field(s); allowed: {', '.join(sorted(_EDIT_FIELDS))}")
    out: list[dict[str, Any]] = [dict(r) for r in current]
    for reviewer in out:
        if reviewer["id"] == rid:
            if not fields:
                raise ValueError(f"nothing to change for reviewer {rid!r}: pass at least one field")
            reviewer.update(fields)
            return out
    missing = [k for k in ("name", "role", "brief") if k not in fields]
    if missing:
        raise ValueError(f"a new reviewer needs {', '.join(missing)}")
    return [*out, {"id": rid, "model": None, **fields}]


def remove_reviewer(current: list[SpecialistReviewer], rid: Any) -> list[dict[str, Any]]:
    """The raw list without reviewer ``rid``; ``ValueError`` when no reviewer has that id."""
    if all(r["id"] != rid for r in current):
        raise ValueError(f"no specialist reviewer has id {rid!r}")
    return [dict(r) for r in current if r["id"] != rid]


def _audit_row(reviewer: Optional[SpecialistReviewer]) -> Optional[dict[str, Any]]:
    if reviewer is None:
        return None
    return {"role": reviewer["role"], "brief_sha256": brief_sha256(reviewer["brief"]),
            "model": model_selection(reviewer)}


def policy_change(old: list[SpecialistReviewer], new: list[SpecialistReviewer]) -> dict[str, Any]:
    """The Decision Trail evidence of one policy write: each added, removed or edited reviewer (by ``id``) with its
    old and new role, brief digest and model selection, and the old and new ``required_policy_revision``. Brief
    text and names are never included."""
    before, after = {r["id"]: r for r in old}, {r["id"]: r for r in new}
    changed = []
    for rid in sorted(before.keys() | after.keys()):
        if before.get(rid) == after.get(rid):
            continue
        kind = "added" if rid not in before else "removed" if rid not in after else "edited"
        changed.append({"id": rid, "change": kind, "old": _audit_row(before.get(rid)),
                        "new": _audit_row(after.get(rid))})
    return {"changed_reviewers": changed, "old_required_policy_revision": required_policy_revision(old),
            "new_required_policy_revision": required_policy_revision(new)}
