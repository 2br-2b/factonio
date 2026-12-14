"""Owner-only countersign of a rejected / inconclusive verification round (``countersign_rejection`` rows).

Thin shell over the pure core (`trail.countersign`, `publish_merge.verify_state_outcome`): it reads ``kanban.db`` /
``trail.db`` read-only and the live Change through its Forge Adapter, then makes one system write whose idempotency
key check, covering-countersign lookup and append share one ``trail.db`` write transaction. A countersign of a Change
the forge already reports merged at the countersigned head also settles it with one reconciled ``land_change`` row
(at most once, and only while that countersign is still active: checked and appended in its own write transaction).
A revocation checks its target is active and unlanded in the write transaction that appends it.

`countersign_specialists` records the separate owner ``countersign_specialist`` for exactly the failing required
specialist reviewers of one round, read through the one evidence reader (`specialist_gate.specialist_review`).
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from typing import Any, Callable, Mapping, Optional, Sequence, TypeVar

from ..config.config import get_repo, in_worker_context
from ..config.config.specialists import ID_RE as REVIEWER_ID_RE, MAX_REVIEWERS
from ..foundation.ports import RepoIdentity
from ..foundation.registries import FORGE_REGISTRY
from ..foundation.validators import (
    validate_change_id,
    validate_default_branch,
    validate_full_sha,
    validate_idempotency_key,
    validate_repo_path,
    validate_workstream_slug,
)
from ..trail import IdempotencyConflictError, log_decision_once
from ..trail.countersign import (
    COUNTERSIGN_ACTORS,
    COUNTERSIGN_DECISION,
    MAX_COUNTERSIGN_CARD_IDS,
    SPECIALIST_COUNTERSIGN_DECISION,
    build_countersign_evidence,
    countersign_covers,
    countersign_landed,
    countersign_row,
    covering_countersign_id,
    covering_specialist_countersign_id,
    find_countersigns,
    specialist_countersign_rows,
    specialist_countersign_used,
    validate_countersign_id,
    validate_countersign_why,
)
from ..trail.store import query_trail_ro, resolve_db_path, trail_db_exists
from .forge import FORGE_ERRORS, entry_checkout, repo_forge, repo_forge_id, repo_identity
from .publish_merge import VerifyOutcome, local_verify_outcome, record_land, verify_state_outcome
from .registry import RepoNotFoundError
from .specialist_gate import SpecialistStoreUnavailableError, countersign_expectation, specialist_review

_T = TypeVar("_T")
_REVISION_RE = re.compile(r"\A[0-9a-f]{64}\Z")
# The caller's request inside the evidence: an idempotency key's fingerprint never covers the round's verdicts or the
# forge's mutable ``live_state``, so the same request replays across an ``open`` -> ``merged`` transition.
_REQUEST_EVIDENCE_KEYS = ("schema_version", "repo", "forge", "change_id", "head_sha", "verify_card_ids", "panel_id")

COUNTERSIGN_OWNER_ONLY_ERROR = (
    "Countersigning a rejected verification round is owner-only: run `hermes factonio countersign` or the Desktop "
    "action outside the factonio worker profile and outside any Kanban worker run (HERMES_KANBAN_TASK)."
)


class CountersignOwnerOnlyError(PermissionError):
    """A worker origin tried to write or revoke a countersign (HTTP ``403``); nothing was read or written."""


class CountersignConflictError(ValueError):
    """The request does not match the Change's live state or failing set (HTTP ``409``); nothing was written.
    ``expected`` names the round's actual failing ``verify_card_ids`` and ``panel_id``."""

    def __init__(self, message: str, expected: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.expected = dict(expected or {"verify_card_ids": [], "panel_id": None})


class CountersignForgeError(RuntimeError):
    """The live Change could not be read from its forge (HTTP ``502``); nothing was written."""


class CountersignUnavailableError(RuntimeError):
    """`trail.db` could not be read or written (HTTP ``503``)."""


def _require_owner() -> None:
    if in_worker_context():
        raise CountersignOwnerOnlyError(COUNTERSIGN_OWNER_ONLY_ERROR)


def _registered(repo: Any) -> dict[str, Any]:
    entry = get_repo(repo) if isinstance(repo, str) else None
    if not entry or not entry.get("repo"):
        raise RepoNotFoundError(f"Repository {repo!r} is not registered with Factonio")
    return entry


def _requested_cards(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("verify_card_ids must be a list of card ids")
    cards = [validate_countersign_id(v, "verify_card_ids[]") for v in value]
    if len(set(cards)) != len(cards) or len(cards) > MAX_COUNTERSIGN_CARD_IDS:
        raise ValueError(f"verify_card_ids must name at most {MAX_COUNTERSIGN_CARD_IDS} distinct card ids")
    return sorted(cards)


def _require_actor(actor: Any) -> str:
    if actor not in COUNTERSIGN_ACTORS:
        raise ValueError(f"actor must be one of {', '.join(COUNTERSIGN_ACTORS)}")
    return str(actor)


def _expected(outcome: VerifyOutcome) -> dict[str, Any]:
    return {"verify_card_ids": outcome.failing_card_ids, "panel_id": outcome.panel_id}


def _failing_set_conflict(outcome: VerifyOutcome, cards: list[str], panel_id: Optional[str], sha: str) -> None:
    """``CountersignConflictError`` unless the round's countersignable failing set is exactly the request at ``sha``."""
    expected = _expected(outcome)
    if outcome.refusal is None:
        raise CountersignConflictError("Verification passed or has no state: there is no rejection to countersign",
                                       expected)
    if outcome.hold is not None:
        raise CountersignConflictError(outcome.hold, expected)
    if not outcome.countersignable:
        raise CountersignConflictError(f"Only a rejected or inconclusive verdict can be countersigned: {outcome.refusal}",
                                       expected)
    if outcome.round_head_sha is not None and outcome.round_head_sha != sha:
        raise CountersignConflictError(
            f"The verification round ran at {outcome.round_head_sha}, not the expected head {sha}", expected)
    if (cards, panel_id) != (outcome.failing_card_ids, outcome.panel_id):
        raise CountersignConflictError(
            f"The countersign must name exactly the failing set: verify_card_ids {outcome.failing_card_ids}, "
            f"panel_id {outcome.panel_id!r}", expected)


def _live_change(entry: Mapping[str, Any], cid: Any) -> Any:
    base = entry.get("default_branch") if repo_forge_id(entry) == "local" else None
    try:
        return repo_forge(entry).inspect_change(repo_identity(entry), cid, checkout=entry_checkout(entry),
                                                base_branch=str(base) if base else None)
    except FORGE_ERRORS as exc:
        raise CountersignForgeError(f"Could not read Change {cid} from its forge: {exc}") from exc


def _live_state(state: Any, sha: str, forge: str, expected: dict[str, Any]) -> str:
    """``open`` / ``merged`` when the live Change sits at exactly ``sha`` (a local branch must still be open)."""
    live = str(getattr(state, "state", "") or "").lower()
    head = str(getattr(state, "head_sha", "") or "").lower()
    allowed = ("open",) if forge == "local" else ("open", "merged")
    if live not in allowed:
        raise CountersignConflictError(f"The Change is {live or 'in an unknown state'}; only an open "
                                       f"{'branch' if forge == 'local' else 'or merged Change'} can be countersigned",
                                       expected)
    if head != sha:
        raise CountersignConflictError(f"The live Change head is {head or 'unknown'}, not the expected head {sha}",
                                       expected)
    return live


def _outcome(entry: Mapping[str, Any], forge: str, cid: Any, sha: str, state: Any,
             workstream: Optional[str]) -> VerifyOutcome:
    full_repo = str(entry["repo"])
    if forge == "local":
        return local_verify_outcome(full_repo, str(cid), sha, getattr(state, "base_branch", None), workstream)
    return verify_state_outcome(full_repo, int(cid), head_sha=sha, cwd=entry_checkout(entry),
                                base_branch=getattr(state, "base_branch", None))


def _workstream(requested: Optional[str], outcome: VerifyOutcome) -> str:
    """The covered cards' Workstream: the explicit one must be one of them; several need an explicit choice."""
    if requested is not None:
        if outcome.workstreams and requested not in outcome.workstreams:
            raise ValueError(f"workstream must be one of the failing cards' workstreams: {list(outcome.workstreams)}")
        return requested
    if len(outcome.workstreams) > 1:
        raise ValueError(f"The failing cards span several workstreams {list(outcome.workstreams)}; pass workstream")
    return outcome.workstreams[0] if outcome.workstreams else ""


def _rows(full_repo: str, cid: Any) -> list[dict[str, Any]]:
    rows = find_countersigns(full_repo, cid)
    if rows is None:
        raise CountersignUnavailableError("trail.db is unreadable: existing countersigns cannot be checked")
    return rows


def _read_trail(read: Callable[[sqlite3.Connection], _T], absent: _T, what: str) -> _T:
    """``read`` on a read-only `trail.db` (``absent`` when there is none yet); `CountersignUnavailableError` when it
    exists but cannot be read (a directory, dangling symlink, unreadable or corrupt file)."""
    path = resolve_db_path(None)
    try:
        if not trail_db_exists(path):
            return absent
        with closing(query_trail_ro(path)) as conn:
            return read(conn)
    except (sqlite3.Error, OSError) as exc:
        raise CountersignUnavailableError(f"trail.db is unavailable: {what}") from exc


def _require_trail_storage() -> None:
    _read_trail(lambda conn: conn.execute("SELECT 1 FROM decisions LIMIT 1").fetchall(), [],
                "the verification state and existing countersigns cannot be read")


def _no_existing(conn: sqlite3.Connection) -> None:
    return None


def _write(decision_kwargs: dict[str, Any], expected: dict[str, Any],
           existing: Callable[[sqlite3.Connection], Optional[str]] = _no_existing,
           request_evidence: Optional[Mapping[str, Any]] = None,
           decision: str = COUNTERSIGN_DECISION) -> tuple[dict[str, Any], str]:
    """``(row, "written" | "replayed" | "existing")`` of one `log_decision_once` write transaction (``existing``
    may also raise `CountersignConflictError` to refuse the append inside it)."""
    try:
        return log_decision_once(decision, existing=existing, request_evidence=request_evidence,
                                 **decision_kwargs)
    except IdempotencyConflictError as exc:
        raise CountersignConflictError(str(exc), expected) from exc
    except (sqlite3.Error, OSError) as exc:
        raise CountersignUnavailableError("trail.db is unwritable: the countersign was not recorded") from exc


def _reconcile(entry: Mapping[str, Any], cid: Any, sha: str, state: Any, row: Mapping[str, Any],
               actor: str, covers: Callable[[Mapping[str, Any]], bool], expected: dict[str, Any]) -> dict[str, Any]:
    """The one reconciled merged ``land_change`` row for an out-of-band merge (an existing merged row is reused),
    written only while ``row`` is still an active countersign that ``covers`` the failing set."""
    def still_active(conn: sqlite3.Connection) -> None:
        current = countersign_row(conn, str(row["id"]))
        if current is None or not covers(current):
            raise CountersignConflictError(
                f"Countersign {row['id']} was revoked or no longer covers the failing set: record a fresh active "
                "countersign to settle the merge", expected)

    res = {"merged": True, "repo": entry["repo"], "head_sha": sha, "url": getattr(state, "url", None)}
    unwritten = CountersignUnavailableError(f"Countersign {row['id']} is recorded, but its reconciled land_change row "
                                            "could not be written; re-run the countersign to settle the merge")
    try:
        landed = record_land(
            str(entry["slug"]), cid, res, expected_head_sha=sha, method=None, delete_branch=False,
            allow_patch_continuity=False, allow_stacked_merge=False, workstream=row.get("workstream") or None,
            card_id=row.get("card_id") or None, actor=actor, countersign_decision_id=str(row["id"]), reconciled=True,
            reconcile_guard=still_active,
        )
    except (sqlite3.Error, OSError) as exc:
        raise unwritten from exc
    if landed is None:
        raise unwritten
    return {"merged": True, "land_change_id": landed["id"]}


def _base_branch(state: Any) -> Optional[str]:
    try:
        return validate_default_branch(getattr(state, "base_branch", None))
    except ValueError:
        return None


def countersign_change(
    repo: Any, change_id: Any, *, expected_head_sha: Any, verify_card_ids: Sequence[Any] = (), panel_id: Any = None,
    why: Any, actor: Any, workstream: Any = None, idempotency_key: Any = None,
) -> dict[str, Any]:
    """Record one owner ``countersign_rejection`` pinned to (repo, Change, ``expected_head_sha``, failing set).

    Guards in order: owner-only (`CountersignOwnerOnlyError`, before any read), a registered repo
    (`RepoNotFoundError`), strict inputs (``ValueError``), then the round's exact rejected / inconclusive failing set
    and the live Change (`CountersignConflictError` naming the expected set; `CountersignForgeError` when the forge
    read fails). A replayed ``idempotency_key`` returns ``replayed``; an already covering countersign returns
    ``already_countersigned``; neither writes. A Change the forge reports merged at that head is settled by one
    reconciled ``land_change`` row (``reconciled``), at most once.
    """
    _require_owner()
    entry = _registered(repo)
    forge = repo_forge_id(entry)
    cid = validate_change_id(change_id, forge=forge)
    sha = validate_full_sha(expected_head_sha, "expected_head_sha").lower()
    cards = _requested_cards(verify_card_ids)
    panel = None if panel_id is None else validate_countersign_id(panel_id, "panel_id")
    if not cards and panel is None:
        raise ValueError("Name the failing verify card ids and / or the failing panel id to countersign")
    why_text = validate_countersign_why(why)
    who = _require_actor(actor)
    requested_ws = None if workstream is None else validate_workstream_slug(workstream)
    key = None if idempotency_key is None else validate_idempotency_key(idempotency_key)
    full_repo = validate_repo_path(entry["repo"])

    _require_trail_storage()
    state = _live_change(entry, cid)
    outcome = _outcome(entry, forge, cid, sha, state, requested_ws)
    _failing_set_conflict(outcome, cards, panel, sha)
    live = _live_state(state, sha, forge, _expected(outcome))
    ws = _workstream(requested_ws, outcome)
    evidence = build_countersign_evidence(
        repo=full_repo, forge=forge, change_id=cid, head_sha=sha, base_branch=_base_branch(state),
        verify_card_ids=cards, panel_id=panel, verdicts=dict(outcome.verdicts),
        panel_consensus=outcome.panel_consensus, live_state=live)
    row, status = _write(
        {"workstream": ws, "repo_slug": str(entry.get("slug") or ""), "phase": "merge",
         "card_id": cards[0] if cards else "", "actor": who, "why": why_text, "evidence": evidence,
         "result": "countersigned", "idempotency_key": key},
        _expected(outcome),
        existing=lambda conn: covering_countersign_id(conn, repo=full_repo, change_id=cid, head_sha=sha,
                                                      failing_card_ids=cards, panel_id=panel),
        request_evidence={k: evidence[k] for k in _REQUEST_EVIDENCE_KEYS})
    reconciled = None
    if live == "merged":
        reconciled = _reconcile(entry, cid, sha, state, row, who, lambda r: countersign_covers(
            r, repo=full_repo, change_id=cid, head_sha=sha, failing_card_ids=cards, panel_id=panel), _expected(outcome))
    flag = {"replayed": "replayed", "existing": "already_countersigned"}.get(status)
    return {"ok": True, "countersign": row, "reconciled": reconciled, **({flag: True} if flag else {})}


def revoke_countersign(repo: Any, change_id: Any, decision_id: Any, *, why: Any, actor: Any,
                       idempotency_key: Any = None) -> dict[str, Any]:
    """Supersede one active countersign of (repo, Change) with a ``revoked`` row (same owner-only guard first).

    `CountersignConflictError` for an unknown, already revoked or already landed countersign; nothing is written.
    The active / unlanded checks share the append's write transaction; a replayed ``idempotency_key`` returns it.
    """
    _require_owner()
    entry = _registered(repo)
    if _is_specialist_countersign(decision_id):
        return _revoke_specialist(entry, change_id, str(decision_id), why=why, actor=actor,
                                  idempotency_key=idempotency_key)
    cid = validate_change_id(change_id, forge=repo_forge_id(entry))
    target_id = validate_countersign_id(decision_id, "revoke")
    why_text = validate_countersign_why(why)
    who = _require_actor(actor)
    key = None if idempotency_key is None else validate_idempotency_key(idempotency_key)
    full_repo = validate_repo_path(entry["repo"])
    target = next((r for r in _rows(full_repo, cid) if r["id"] == target_id), None)
    if target is None or target.get("result") != "countersigned":
        raise CountersignConflictError(f"{target_id} is not a countersign of {full_repo} Change {cid}")

    def revocable(conn: sqlite3.Connection) -> None:
        current = countersign_row(conn, target_id)
        if current is None or current.get("is_superseded") is not False:
            raise CountersignConflictError(f"Countersign {target_id} is already revoked or superseded")
        if countersign_landed(conn, full_repo, cid, target_id):
            raise CountersignConflictError(f"Countersign {target_id} already landed Change {cid}; it cannot be revoked")

    row, status = _write({"workstream": target.get("workstream") or "", "repo_slug": str(entry.get("slug") or ""),
                          "phase": "merge", "card_id": target.get("card_id") or "", "actor": who, "why": why_text,
                          "evidence": target["evidence"], "result": "revoked", "supersedes_id": target_id,
                          "idempotency_key": key}, {"verify_card_ids": [], "panel_id": None}, existing=revocable)
    return {"ok": True, "revoked": row, **({"replayed": True} if status == "replayed" else {})}


# --- Specialist countersign (`countersign_specialist`) ---------------------------------------------------------------


def _specialist_target(change_id: Any, forge: str) -> tuple[Any, dict[str, Any]]:
    """``(change id, gate target)``: a positive number (``int`` or canonical digits) is a numbered Change on a
    numbered forge; anything else is a branch (always on the local forge, where every Change is a branch)."""
    if forge != "local" and (isinstance(change_id, int) or isinstance(change_id, str) and change_id.isdigit()):
        number = validate_change_id(change_id, forge=forge)
        return number, {"pr_number": number}
    branch = validate_change_id(change_id, forge="local")
    return branch, {"branch": branch}


def _specialist_ids(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("specialist_reviewer_ids must be a non-empty list of reviewer ids")
    ids = [v for v in value if isinstance(v, str) and REVIEWER_ID_RE.fullmatch(v)]
    if len(ids) != len(value) or len(set(ids)) != len(ids) or len(ids) > MAX_REVIEWERS:
        raise ValueError(f"specialist_reviewer_ids must name 1 to {MAX_REVIEWERS} distinct ids matching "
                         f"{REVIEWER_ID_RE.pattern}")
    return sorted(ids)


def _revision(value: Any) -> str:
    if not isinstance(value, str) or not _REVISION_RE.fullmatch(value):
        raise ValueError("policy_revision must be the lowercase 64-character required_policy_revision")
    return value


def _live_branch(entry: Mapping[str, Any], branch: str, base: Optional[str]) -> Any:
    """The branch as a local Change of the registered checkout (``open`` while not merged into ``base``)."""
    identity = RepoIdentity(forge="local", host=None, path=str(entry.get("repo") or ""),
                            slug=str(entry.get("slug") or ""), local_only=True)
    try:
        return FORGE_REGISTRY.get("local").inspect_change(
            identity, branch, checkout=entry_checkout(entry),
            base_branch=base or str(entry.get("default_branch") or "main"))
    except FORGE_ERRORS as exc:
        raise CountersignForgeError(f"Could not read branch {branch!r} from the registered checkout: {exc}") from exc


def _specialist_live(state: Any, sha: str, base: Optional[str], expected: dict[str, Any]) -> None:
    """`CountersignConflictError` unless the live Change or branch is open (never merged) at exactly ``sha`` and,
    when ``base`` is given, on that base."""
    live = str(getattr(state, "state", "") or "").lower()
    head = str(getattr(state, "head_sha", "") or "").lower()
    if live != "open":
        raise CountersignConflictError("Only an open Change or an unlanded branch can be countersigned; it is "
                                       f"{live or 'in an unknown state'}", expected)
    if head != sha:
        raise CountersignConflictError(f"The live head is {head or 'unknown'}, not the expected head {sha}", expected)
    if base is not None and base != getattr(state, "base_branch", None):
        raise CountersignConflictError(f"The live base is {getattr(state, 'base_branch', None)!r}, not {base!r}",
                                       expected)


def _specialist_conflict(review: Mapping[str, Any], ids: list[str], revision: str, expected: dict[str, Any]) -> None:
    """`CountersignConflictError` unless every required reviewer completed, at least one rejected or was
    inconclusive, and the request names exactly that failing set under the current required revision."""
    if review["state"] in ("pass", "not_applicable"):
        raise CountersignConflictError(f"The required specialist review is {review['state']}: there is no failing "
                                       "reviewer to countersign", expected)
    if not review["countersignable"]:
        raise CountersignConflictError("Only completed required specialist reviews with a reject / inconclusive "
                                       f"verdict can be countersigned: {review['reason']}", expected)
    if revision != review["policy_revision"]:
        raise CountersignConflictError(f"The required policy revision is {review['policy_revision']}, not "
                                       f"{revision}", expected)
    if ids != sorted(review["failing_reviewer_ids"]):
        raise CountersignConflictError("The countersign must name exactly the failing required reviewers "
                                       f"{sorted(review['failing_reviewer_ids'])}", expected)


def countersign_specialists(
    repo: Any, change_id: Any, *, expected_head_sha: Any, specialist_reviewer_ids: Any, policy_revision: Any,
    why: Any, actor: Any, base_branch: Any = None, idempotency_key: Any = None,
) -> dict[str, Any]:
    """Record one owner ``countersign_specialist`` for exactly the failing required specialist reviewers of the
    newest Verify round of an open Change or an unlanded branch at ``expected_head_sha``.

    Guards in order: owner-only (`CountersignOwnerOnlyError`, before any read), a registered repo
    (`RepoNotFoundError`), strict inputs (``ValueError``), the live Change or branch (open, at that head, on
    ``base_branch`` when given; `CountersignForgeError` when unreadable), then the one specialist review
    (`specialist_gate.specialist_review`; `CountersignUnavailableError` when one of its stores is unreadable, before
    any conflict): every required reviewer completed, at least one ``reject`` /
    ``inconclusive``, the same required revision and exactly that failing set (`CountersignConflictError` naming the
    expected set). It covers only that target: a branch countersign never covers the Change opened from it, and it
    is neither publish approval nor a built-in countersign. A replayed ``idempotency_key`` returns ``replayed``; an
    already covering countersign returns ``already_countersigned``; neither writes.
    """
    _require_owner()
    entry = _registered(repo)
    cid, target = _specialist_target(change_id, repo_forge_id(entry))
    sha = validate_full_sha(expected_head_sha, "expected_head_sha").lower()
    ids = _specialist_ids(specialist_reviewer_ids)
    revision = _revision(policy_revision)
    base = None if base_branch is None else validate_default_branch(base_branch)
    why_text = validate_countersign_why(why)
    who = _require_actor(actor)
    key = None if idempotency_key is None else validate_idempotency_key(idempotency_key)
    full_repo = validate_repo_path(entry["repo"])

    _require_trail_storage()
    state = _live_change(entry, cid) if "pr_number" in target else _live_branch(entry, str(cid), base)
    live_head, live_base = str(getattr(state, "head_sha", "") or "").lower(), getattr(state, "base_branch", None)
    try:
        review = specialist_review(full_repo, target, live_head=live_head, target_base=live_base,
                                   raise_unavailable=True)
    except SpecialistStoreUnavailableError as exc:
        raise CountersignUnavailableError(str(exc)) from exc
    expected = {"specialist_reviewer_ids": list(review["failing_reviewer_ids"]),
                "policy_revision": review["policy_revision"], "head_sha": live_head or None, "base_branch": live_base}
    _specialist_live(state, sha, base, expected)
    _specialist_conflict(review, ids, revision, expected)
    evidence = countersign_expectation(entry, target, review, live_head=sha, target_base=live_base)
    if evidence is None:
        raise CountersignConflictError("The failing specialist reviews carry no usable countersign evidence", expected)
    row, status = _write(
        {"workstream": str((review["round"] or {}).get("workstream") or ""), "repo_slug": str(entry.get("slug") or ""),
         "phase": "merge", "card_id": evidence["reviewers"][0]["card_id"], "actor": who, "why": why_text,
         "evidence": evidence, "result": "countersigned", "idempotency_key": key},
        expected, existing=lambda conn: covering_specialist_countersign_id(
            specialist_countersign_rows(conn, full_repo, cid), evidence),
        decision=SPECIALIST_COUNTERSIGN_DECISION)
    flag = {"replayed": "replayed", "existing": "already_countersigned"}.get(status)
    return {"ok": True, "countersign": row, **({flag: True} if flag else {})}


def _is_specialist_countersign(decision_id: Any) -> bool:
    """Whether ``decision_id`` names a ``countersign_specialist`` row (read-only)."""
    if not isinstance(decision_id, str):
        return False
    return _read_trail(lambda conn: countersign_row(conn, decision_id, SPECIALIST_COUNTERSIGN_DECISION) is not None,
                       False, "the countersign to revoke cannot be read")


def _revoke_specialist(entry: Mapping[str, Any], change_id: Any, target_id: str, *, why: Any, actor: Any,
                       idempotency_key: Any) -> dict[str, Any]:
    """Supersede one active, unused ``countersign_specialist`` of (repo, Change or branch) with a ``revoked`` row;
    the active / unused checks share the append's write transaction."""
    cid, _target = _specialist_target(change_id, repo_forge_id(entry))
    why_text = validate_countersign_why(why)
    who = _require_actor(actor)
    key = None if idempotency_key is None else validate_idempotency_key(idempotency_key)
    full_repo = validate_repo_path(entry["repo"])
    rows = find_countersigns(full_repo, cid, decision=SPECIALIST_COUNTERSIGN_DECISION)
    if rows is None:
        raise CountersignUnavailableError("trail.db is unreadable: existing countersigns cannot be checked")
    target = next((r for r in rows if r["id"] == target_id), None)
    if target is None or target.get("result") != "countersigned":
        raise CountersignConflictError(f"{target_id} is not a specialist countersign of {full_repo} {cid}", {})

    def revocable(conn: sqlite3.Connection) -> None:
        current = countersign_row(conn, target_id, SPECIALIST_COUNTERSIGN_DECISION)
        if current is None or current.get("is_superseded") is not False:
            raise CountersignConflictError(f"Countersign {target_id} is already revoked or superseded", {})
        if specialist_countersign_used(conn, target_id):
            raise CountersignConflictError(f"Countersign {target_id} was already used to publish or land; it "
                                           "cannot be revoked", {})

    row, status = _write({"workstream": target.get("workstream") or "", "repo_slug": str(entry.get("slug") or ""),
                          "phase": "merge", "card_id": target.get("card_id") or "", "actor": who, "why": why_text,
                          "evidence": target["evidence"], "result": "revoked", "supersedes_id": target_id,
                          "idempotency_key": key}, {}, existing=revocable, decision=SPECIALIST_COUNTERSIGN_DECISION)
    return {"ok": True, "revoked": row, **({"replayed": True} if status == "replayed" else {})}
