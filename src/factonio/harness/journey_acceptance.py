"""Owner acceptance of one Change's journey-contract loosening (Unit ``journey-owner-acceptance``). Pure and
deterministic: callers do the git reads, the `trail.db` lookup and the write.

An owner accepts the exact journey findings (`journey_findings_digest`) of one (repo, base SHA, head SHA) with
``hermes factonio harness approve --accept-journey-loosening``. Mechanical Verification then treats that loosening as
accepted only when every loosening finding is one of those journey findings and the digest matches exactly
(`accept_journey_loosening`); any other finding, another digest, base or head keeps the gate loosened.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, TypeGuard

from ..foundation.validators import is_full_sha, validate_repo_path, validate_runner_rel_path
from ..foundation.vocabulary import JOURNEY_ACCEPTANCE_SCHEMA_VERSION, redact_holdout_text

ACCEPTED_KEY = "accepted_journey_loosening"
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_DECISION_ID_RE = re.compile(r"d_[0-9a-f]{12}")
_ENTRY_KEYS = ("hook", "journey", "reason")


def journey_finding_text(entry: Mapping[str, Any], short: str) -> str:
    """The `gate_loosening.findings` line of one ``loosened_journeys`` entry compared against base ``short``."""
    return (f"Gate loosening: journey {entry['journey']!r} of hook {entry['hook']!r} {entry['reason']} "
            f"(vs {short})")


def _entries(raw: Any) -> Optional[list[tuple[str, str, str]]]:
    """Sorted, distinct, barrier-normalized ``(hook, journey, reason)`` triples, ``None`` for a malformed list."""
    if not isinstance(raw, (list, tuple)):
        return None
    out: set[tuple[str, str, str]] = set()
    for entry in raw:
        if not isinstance(entry, Mapping) or not all(isinstance(entry.get(k), str) and entry[k] for k in _ENTRY_KEYS):
            return None
        hook, journey, reason = (redact_holdout_text(entry[k]) for k in _ENTRY_KEYS)
        out.add((hook, journey, reason))
    return sorted(out)


def journey_findings_digest(entries: Sequence[Mapping[str, Any]]) -> str:
    """SHA-256 of the canonical ``loosened_journeys`` entries (distinct, sorted, barrier-normalized like the public
    Mechanical Verification projection, so the raw and the scrubbed gate digest alike). ``ValueError`` when malformed
    or empty."""
    triples = _entries(entries)
    if not triples:
        raise ValueError("loosened_journeys must be a non-empty list of {hook, journey, reason} strings")
    payload = json.dumps({"schema_version": JOURNEY_ACCEPTANCE_SCHEMA_VERSION, "journey_findings": triples},
                         ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def accepted_digests(candidates: Iterable[Any], *, base_sha: str, head_sha: str) -> Optional[dict[str, Any]]:
    """``{"base_sha", "head_sha", "digests": {findings_digest: decision_id}}`` of the
    `trail.loosening_acceptance.acceptance_candidate` entries bound to exactly ``base_sha`` and ``head_sha``
    (case-insensitive), ``None`` when none is."""
    base, head = str(base_sha).lower(), str(head_sha).lower()
    digests = {c["findings_digest"]: c["decision_id"] for c in candidates
               if isinstance(c, Mapping) and c.get("base_sha") == base and c.get("head_sha") == head
               and isinstance(c.get("findings_digest"), str) and isinstance(c.get("decision_id"), str)}
    return {"base_sha": base, "head_sha": head, "digests": digests} if is_full_sha(base) and digests else None


def accept_journey_loosening(gate: Mapping[str, Any], accepted: Optional[Mapping[str, Any]], *,
                             head_sha: Optional[str]) -> dict[str, Any]:
    """``gate`` (a raw `detect_harness_gate_loosening` result or its public projection) with ``loosened: False`` and
    `ACCEPTED_KEY` ``{decision_id, findings_digest}`` when the compared checkout's ``HEAD`` ``head_sha`` is the accepted
    head, every finding is exactly one of its ``loosened_journeys`` against the accepted base and their digest is
    accepted (`accepted_digests`); otherwise (a moved or unknown ``HEAD`` included) unchanged apart from any stale
    `ACCEPTED_KEY`. The findings themselves are always kept."""
    out = {k: v for k, v in gate.items() if k != ACCEPTED_KEY}
    if not accepted or out.get("loosened") is not True or out.get("checked") is not True:
        return out
    if not is_full_sha(head_sha) or str(head_sha).lower() != accepted.get("head_sha"):
        return out
    base = accepted["base_sha"]
    if str(out.get("base_commit") or "").lower() != base:
        return out
    entries = _entries(out.get("loosened_journeys"))
    findings = out.get("findings")
    if not entries or not isinstance(findings, list) or not all(isinstance(f, str) for f in findings):
        return out
    expected = {redact_holdout_text(journey_finding_text(dict(zip(_ENTRY_KEYS, e, strict=True)), base[:12]))
                for e in entries}
    if {redact_holdout_text(f) for f in findings} != expected:
        return out  # mixed or unmatched findings: never accepted
    digest = journey_findings_digest(out["loosened_journeys"])
    decision = accepted["digests"].get(digest)
    if decision is None:
        return out
    return {**out, "loosened": False, ACCEPTED_KEY: {"decision_id": decision, "findings_digest": digest}}


PathMatcher = Callable[[Sequence[str], str], bool]


def upgrade_path_violations(changed: Iterable[str], pinned: Sequence[str], match: PathMatcher) -> list[str]:
    """Every changed path outside `.factonio/` and the journeys' pinned ``probe`` / ``fixtures`` globs, sorted: a
    Change touching any of them is a product Change, which may never accept its own yardstick change."""
    return sorted({p for p in changed
                   if not (p == ".factonio" or p.startswith(".factonio/") or match(pinned, p))})


MAX_LISTED_PATHS = 5


def _listed(paths: Sequence[str]) -> str:
    more = f" (+{len(paths) - MAX_LISTED_PATHS} more)" if len(paths) > MAX_LISTED_PATHS else ""
    return ", ".join(paths[:MAX_LISTED_PATHS]) + more


def validate_allowed_paths(paths: Optional[Sequence[Any]]) -> list[str]:
    """The owner's ``--allow-path`` values, sorted and distinct: each an exact normalized repository-relative file path
    (`validate_runner_rel_path`: no glob, ``.`` / ``..`` segment, absolute path or trailing ``/``); ``ValueError``
    otherwise."""
    if paths is None:
        return []
    if not isinstance(paths, (list, tuple)):
        raise ValueError("--allow-path values must be a list of repository-relative file paths")
    return sorted({validate_runner_rel_path(p, "--allow-path") for p in paths})


def companion_path_errors(outside: Sequence[str], allowed: Sequence[str]) -> Optional[str]:
    """Why the owner-named ``allowed`` companion files do not cover the Change's ``outside`` paths
    (`upgrade_path_violations`) exactly, ``None`` when they do. Every outside path must be named, and every named
    path must be one of them, so a directory, an unchanged file or a yardstick path never widens the acceptance."""
    unnamed = sorted(set(outside) - set(allowed))
    if unnamed:
        return (f"the Change also changes files outside .factonio/ and its journeys' probe / fixtures "
                f"({_listed(unnamed)}): a product Change can never accept its own yardstick change")
    extra = sorted(set(allowed) - set(outside))
    if extra:
        return (f"--allow-path names no file this Change changes outside .factonio/ and its journeys' probe / "
                f"fixtures ({_listed(extra)}): name each changed companion file exactly")
    return None


def build_acceptance_evidence(*, repo: str, base_sha: str, head_sha: str, loosened_journeys: Sequence[Mapping[str, Any]],
                              approval_digest: str, allowed_paths: Sequence[str] = ()) -> dict[str, Any]:
    """The reserved acceptance row's evidence, plus the owner-named ``allowed_paths`` companion files when any;
    ``ValueError`` on any malformed field (never coerced)."""
    for name, sha in (("base_sha", base_sha), ("head_sha", head_sha)):
        if not is_full_sha(sha):
            raise ValueError(f"{name} must be a full commit SHA")
    if not (isinstance(approval_digest, str) and _DIGEST_RE.fullmatch(approval_digest)):
        raise ValueError("approval_digest must be a 64-character lowercase hex SHA-256 digest")
    entries = _entries(loosened_journeys) or []
    allowed = {"allowed_paths": validate_allowed_paths(allowed_paths)} if allowed_paths else {}
    return {
        "schema_version": JOURNEY_ACCEPTANCE_SCHEMA_VERSION, "repo": validate_repo_path(repo), "base_sha": base_sha.lower(),
        "head_sha": head_sha.lower(), "findings_digest": journey_findings_digest(loosened_journeys),
        "loosened_journeys": [dict(zip(_ENTRY_KEYS, e, strict=True)) for e in entries],
        "approval_digest": approval_digest, **allowed,
    }


def valid_acceptance(value: Any) -> TypeGuard[Mapping[str, str]]:
    """A recorded `ACCEPTED_KEY` value: exactly ``{decision_id, findings_digest}`` of the right grammar."""
    return (isinstance(value, Mapping) and set(value) == {"decision_id", "findings_digest"}
            and isinstance(value["decision_id"], str) and _DECISION_ID_RE.fullmatch(value["decision_id"]) is not None
            and isinstance(value["findings_digest"], str) and _DIGEST_RE.fullmatch(value["findings_digest"]) is not None)


UNACCEPTED_FINDINGS_ERROR = "gate loosening findings are recorded without a matching owner journey acceptance"


def with_journey_acceptance(receipt: dict[str, Any], fields: Mapping[str, Any]) -> dict[str, Any]:
    """``receipt`` plus `ACCEPTED_KEY` (from ``fields``, else its ``gate_loosening``) when its gate is not loosened yet
    still lists findings; such findings without a valid acceptance fail the receipt closed. Any other receipt is
    unchanged, so receipts without accepted loosening keep their legacy bytes."""
    gate = receipt.get("gate_loosening")
    if not isinstance(gate, Mapping) or gate.get("loosened") is not False or not gate.get("findings"):
        return receipt
    raw_gate = fields.get("gate_loosening")
    accepted = fields.get(ACCEPTED_KEY, raw_gate.get(ACCEPTED_KEY) if isinstance(raw_gate, Mapping) else None)
    if valid_acceptance(accepted):
        receipt[ACCEPTED_KEY] = {"decision_id": accepted["decision_id"], "findings_digest": accepted["findings_digest"]}
    else:
        receipt.update(public_errors=[*receipt.get("public_errors", []), UNACCEPTED_FINDINGS_ERROR], status="fail",
                       ok=False)
    return receipt


def acceptance_stamp_line(receipt: Mapping[str, Any]) -> str:
    """The Code Check stamp bullet of a receipt carrying an owner acceptance (``""`` otherwise)."""
    accepted = receipt.get(ACCEPTED_KEY)
    if not valid_acceptance(accepted):
        return ""
    return (f"- Owner-accepted journey loosening: decision `{accepted['decision_id']}` (findings digest "
            f"`{accepted['findings_digest'][:12]}`); every accepted finding stays listed in the receipt's "
            "`gate_loosening.findings`\n")

