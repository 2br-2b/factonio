"""Owner ``countersign_rejection`` / ``countersign_specialist`` rows: strict evidence builders, pure coverage
predicates, read-only finders.

A countersign accepts the risk of one rejected / inconclusive verification round, pinned to an exact (repo, Change,
head SHA, failing Code / Behavior Check card ids and / or Verification Panel id). Only the owner surfaces (``cli`` /
``human``) write it, as a system decision: the name is in `RESERVED_SYSTEM_DECISIONS`, so no agent or
``POST /trail/decisions`` can log or supersede one. A ``countersign_specialist`` accepts the failing required
specialist reviewers of one round instead (`build_specialist_countersign_evidence`); neither kind covers the other.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from ..foundation.validators import (
    is_full_sha,
    require_clean_str,
    validate_change_id,
    validate_default_branch,
    validate_full_sha,
    validate_repo_path,
)
from ..foundation.vocabulary import MECHANICAL_VERIFY_DECISIONS, contains_holdout_reference
from .audit import evidence_object, evidence_rowids
from .store import enrich, query_trail_ro, read_trail_snapshot, resolve_db_path, resolve_repo_slug, trail_db_exists

COUNTERSIGN_DECISION = "countersign_rejection"
COUNTERSIGN_ACTORS = ("cli", "human")
COUNTERSIGN_SCHEMA_VERSION = 1
COUNTERSIGN_FORGES = ("github", "gitlab", "local")
COUNTERSIGN_VERDICTS = ("reject", "inconclusive")
COUNTERSIGN_LIVE_STATES = ("open", "merged")
MAX_COUNTERSIGN_WHY_CHARS = 4000
MAX_COUNTERSIGN_CARD_IDS = 20
# Kanban card / panel ids (``t_8e9fe4d8``, ``vp_abc``): the public governing-trail safe-id grammar.
_COUNTERSIGN_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


def validate_countersign_id(value: Any, field: str) -> str:
    """A Kanban card or panel id, unchanged; ``ValueError`` for anything else (never stripped or coerced)."""
    if not isinstance(value, str) or not _COUNTERSIGN_ID_RE.fullmatch(value) or contains_holdout_reference(value):
        raise ValueError(f"{field} must match {_COUNTERSIGN_ID_RE.pattern} with no Information Barrier reference")
    return value


def validate_countersign_why(value: Any) -> str:
    """The owner rationale, unchanged: a non-blank UTF-8 string of at most `MAX_COUNTERSIGN_WHY_CHARS`."""
    require_clean_str(value, "why", non_empty=True)
    if len(value) > MAX_COUNTERSIGN_WHY_CHARS:
        raise ValueError(f"why must be at most {MAX_COUNTERSIGN_WHY_CHARS} characters")
    return str(value)


def _card_ids(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("verify_card_ids must be a list of card ids")
    ids = [validate_countersign_id(v, "verify_card_ids[]") for v in value]
    if len(set(ids)) != len(ids):
        raise ValueError("verify_card_ids must not repeat a card id")
    if len(ids) > MAX_COUNTERSIGN_CARD_IDS:
        raise ValueError(f"verify_card_ids must name at most {MAX_COUNTERSIGN_CARD_IDS} cards")
    return sorted(ids)


def _choice(value: Any, allowed: tuple[str, ...], field: str, *, optional: bool = False) -> Optional[str]:
    if value is None and optional:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{field} must be one of {', '.join(allowed)}; got {value!r}")
    return value


def _verdicts(value: Any, card_ids: list[str]) -> dict[str, str]:
    if not isinstance(value, Mapping) or sorted(value) != card_ids:
        raise ValueError("verdicts must map exactly the verify_card_ids to their verdicts")
    return {card: str(_choice(value[card], COUNTERSIGN_VERDICTS, f"verdicts[{card}]")) for card in card_ids}


def build_countersign_evidence(
    *,
    repo: Any,
    forge: Any,
    change_id: Any,
    head_sha: Any,
    base_branch: Any,
    verify_card_ids: Any,
    panel_id: Any,
    verdicts: Any,
    panel_consensus: Any,
    live_state: Any,
) -> dict[str, Any]:
    """The ``countersign_rejection`` evidence object; ``ValueError`` on any wrong type or grammar (never coerced).

    ``verify_card_ids`` (sorted, unique, at most `MAX_COUNTERSIGN_CARD_IDS`) and ``panel_id`` together name a
    non-empty failing set; ``verdicts`` maps exactly those cards, and ``panel_consensus`` is set iff ``panel_id`` is.
    """
    forge_name = str(_choice(forge, COUNTERSIGN_FORGES, "forge"))
    cards = _card_ids(verify_card_ids)
    panel = None if panel_id is None else validate_countersign_id(panel_id, "panel_id")
    if not cards and panel is None:
        raise ValueError("a countersign must name at least one verify card id or a panel id")
    consensus = _choice(panel_consensus, COUNTERSIGN_VERDICTS, "panel_consensus", optional=panel is None)
    if panel is None and consensus is not None:
        raise ValueError("panel_consensus requires a panel_id")
    return {
        "schema_version": COUNTERSIGN_SCHEMA_VERSION,
        "repo": validate_repo_path(repo),
        "forge": forge_name,
        "change_id": validate_change_id(change_id, forge=forge_name),
        "head_sha": validate_full_sha(head_sha, "head_sha"),
        "base_branch": None if base_branch is None else validate_default_branch(base_branch),
        "verify_card_ids": cards,
        "panel_id": panel,
        "verdicts": _verdicts(verdicts, cards),
        "panel_consensus": consensus,
        "live_state": _choice(live_state, COUNTERSIGN_LIVE_STATES, "live_state", optional=True),
    }


def _same_change(stored: Any, wanted: Any) -> bool:
    """Same Change id and type: a positive number (never a bool) or an exact local branch name."""
    if isinstance(stored, bool) or isinstance(wanted, bool) or type(stored) is not type(wanted):
        return False
    return isinstance(stored, (int, str)) and bool(stored) and stored == wanted


def _same_repo(stored: Any, wanted: Any) -> bool:
    """Case-insensitive equality of two valid ``group/.../repo`` paths (never a lossy slug comparison)."""
    try:
        return validate_repo_path(stored).lower() == validate_repo_path(wanted).lower()
    except ValueError:
        return False


def _is_active_countersign(row: Mapping[str, Any]) -> bool:
    return (
        row.get("decision") == COUNTERSIGN_DECISION
        and row.get("result") == "countersigned"
        and row.get("is_superseded") is False
        and row.get("actor") in COUNTERSIGN_ACTORS
    )


def _failing_set(failing_card_ids: Iterable[Any], panel_id: Any) -> Optional[tuple[set[str], Optional[str]]]:
    """``(card ids, panel id)`` of a non-empty, well-typed failing set, else ``None``."""
    cards = list(failing_card_ids) if isinstance(failing_card_ids, (list, tuple, set, frozenset)) else None
    if cards is None or not all(isinstance(c, str) and c for c in cards):
        return None
    if panel_id is not None and not (isinstance(panel_id, str) and panel_id):
        return None
    return (set(cards), panel_id) if cards or panel_id is not None else None


def _supported_schema(ev: Mapping[str, Any]) -> bool:
    """Stored evidence carries exact ``int`` `COUNTERSIGN_SCHEMA_VERSION`; the public governing-row projection
    (``public_governing_row``) drops the key, so absence is accepted but any explicit other value is not."""
    if "schema_version" not in ev:
        return True
    version = ev["schema_version"]
    return type(version) is int and version == COUNTERSIGN_SCHEMA_VERSION


def countersign_covers(
    countersign: Mapping[str, Any],
    *,
    repo: Any,
    change_id: Any,
    head_sha: Any,
    failing_card_ids: Iterable[Any],
    panel_id: Any,
) -> bool:
    """Whether one enriched ``countersign_rejection`` trail row (`find_countersigns`, a governing-trail row or its
    `public_governing_row` projection) covers a target's current failing set. Pure and fail-closed:

    the row is an unsuperseded ``countersigned`` row by ``cli`` / ``human``; its evidence names the same repo
    (case-insensitive) and Change id, the same full ``head_sha``, a card-id superset of ``failing_card_ids`` and,
    when the target has a failing panel, that exact ``panel_id``; and the failing set is non-empty.
    """
    if not isinstance(countersign, Mapping) or not _is_active_countersign(countersign):
        return False
    ev = countersign.get("evidence")
    failing = _failing_set(failing_card_ids, panel_id)
    if not isinstance(ev, Mapping) or failing is None or not _supported_schema(ev):
        return False
    named = ev.get("verify_card_ids")
    if not isinstance(named, list) or not is_full_sha(ev.get("head_sha")) or not is_full_sha(head_sha):
        return False
    cards, panel = failing
    return (
        _same_repo(ev.get("repo"), repo)
        and _same_change(ev.get("change_id"), change_id)
        and str(ev["head_sha"]).lower() == str(head_sha).lower()
        and cards <= {c for c in named if isinstance(c, str)}
        and (panel is None or ev.get("panel_id") == panel)
    )


# --- Specialist countersign (`countersign_specialist`) ---------------------------------------------------------------

SPECIALIST_COUNTERSIGN_DECISION = "countersign_specialist"
SPECIALIST_COUNTERSIGN_SCHEMA_VERSION = 1
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_SPECIALIST_REVIEWER_KEYS = ("id", "card_id", "verdict", "brief_sha256")
_SPECIALIST_EVIDENCE_FIELDS = ("repo", "forge", "change_id", "base_branch", "head_sha", "policy_revision", "round_id",
                               "reviewers")


def _sha256_hex(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase 64-character SHA-256 hex digest")
    return value


def _typed_change_id(change_id: Any, forge: str) -> int | str:
    """A numbered Change (``int``, never on the local forge) or a branch name (``str``, on any forge)."""
    if isinstance(change_id, str):
        return validate_change_id(change_id, forge="local")
    if forge == "local":
        raise ValueError("change_id must be a branch name on the local forge")
    return validate_change_id(change_id, forge=forge)


def _specialist_reviewers(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, (list, tuple)) or not value or len(value) > MAX_COUNTERSIGN_CARD_IDS:
        raise ValueError(f"reviewers must list 1 to {MAX_COUNTERSIGN_CARD_IDS} failing required reviewers")
    rows = []
    for row in value:
        if not isinstance(row, Mapping) or set(row) != set(_SPECIALIST_REVIEWER_KEYS):
            raise ValueError(f"each reviewer must have exactly {', '.join(_SPECIALIST_REVIEWER_KEYS)}")
        rows.append({"id": validate_countersign_id(row["id"], "reviewers[].id"), "card_id": validate_countersign_id(row["card_id"], "reviewers[].card_id"),
                     "verdict": str(_choice(row["verdict"], COUNTERSIGN_VERDICTS, "reviewers[].verdict")),
                     "brief_sha256": _sha256_hex(row["brief_sha256"], "reviewers[].brief_sha256")})
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("reviewers must not repeat a reviewer id")
    return sorted(rows, key=lambda r: r["id"])


def build_specialist_countersign_evidence(
    *, repo: Any, forge: Any, change_id: Any, base_branch: Any, head_sha: Any, policy_revision: Any, round_id: Any,
    reviewers: Any,
) -> dict[str, Any]:
    """The ``countersign_specialist`` evidence object; ``ValueError`` on any wrong type or grammar (never coerced).

    ``change_id`` is typed: an ``int`` names a numbered Change, a ``str`` a branch (so a branch countersign never
    names the Change opened from it). ``reviewers`` are exactly the failing required reviewers
    (``{id, card_id, verdict, brief_sha256}``, unique ids, ``reject`` / ``inconclusive``), stored sorted by id.
    """
    forge_name = str(_choice(forge, COUNTERSIGN_FORGES, "forge"))
    return {
        "schema_version": SPECIALIST_COUNTERSIGN_SCHEMA_VERSION,
        "repo": validate_repo_path(repo),
        "forge": forge_name,
        "change_id": _typed_change_id(change_id, forge_name),
        "base_branch": validate_default_branch(base_branch),
        "head_sha": validate_full_sha(head_sha, "head_sha").lower(),
        "policy_revision": _sha256_hex(policy_revision, "policy_revision"),
        "round_id": validate_countersign_id(round_id, "round_id"),
        "reviewers": _specialist_reviewers(reviewers),
    }


def _specialist_key(ev: Any) -> Optional[tuple[Any, ...]]:
    """The exact identity of specialist countersign evidence (repo case-insensitive, reviewers as a set), or
    ``None`` when it is not valid evidence of the current schema."""
    if not isinstance(ev, Mapping) or set(ev) != {"schema_version", *_SPECIALIST_EVIDENCE_FIELDS} \
            or type(ev["schema_version"]) is not int or ev["schema_version"] != SPECIALIST_COUNTERSIGN_SCHEMA_VERSION:
        return None
    try:
        built = build_specialist_countersign_evidence(**{k: ev[k] for k in _SPECIALIST_EVIDENCE_FIELDS})
    except (ValueError, TypeError):
        return None
    reviewers = frozenset(tuple(r[k] for k in _SPECIALIST_REVIEWER_KEYS) for r in built["reviewers"])
    return (built["repo"].lower(), built["forge"], built["change_id"], built["base_branch"], built["head_sha"],
            built["policy_revision"], built["round_id"], reviewers)


def specialist_countersign_covers(countersign: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    """Whether one enriched trail row is an active owner ``countersign_specialist`` whose evidence equals
    ``expected`` (`build_specialist_countersign_evidence` of the target's current failing set) on every field: the
    same repo (case-insensitive), forge, typed Change or branch, base, head, required revision, round and exactly
    the failing reviewers with their Card ids, Verdicts and brief digests. Pure and fail-closed."""
    if not isinstance(countersign, Mapping) or countersign.get("decision") != SPECIALIST_COUNTERSIGN_DECISION \
            or countersign.get("result") != "countersigned" or countersign.get("is_superseded") is not False \
            or countersign.get("actor") not in COUNTERSIGN_ACTORS:
        return False
    stored, wanted = _specialist_key(countersign.get("evidence")), _specialist_key(expected)
    return stored is not None and stored == wanted


def covering_specialist_countersign_id(rows: Iterable[Mapping[str, Any]], expected: Mapping[str, Any]) -> Optional[str]:
    """Id of the first (newest-first ``rows``) row that `specialist_countersign_covers` ``expected``."""
    return next((str(r["id"]) for r in rows if specialist_countersign_covers(r, expected)), None)


_SPECIALIST_USED_SQL = ("SELECT * FROM decisions WHERE (decision = 'land_change' AND result = 'merged') "
                        "OR (decision = 'publish_change' AND result = 'published')")


def specialist_countersign_used(conn: sqlite3.Connection, decision_id: str) -> bool:
    """Whether an unsuperseded merged ``land_change`` or published ``publish_change`` row on the caller's ``conn``
    cites ``decision_id`` as its ``specialist_countersign_decision_id``."""
    return any(r.get("is_superseded") is False and r["evidence"].get("specialist_countersign_decision_id") == decision_id
               for r in enrich(conn, conn.execute(_SPECIALIST_USED_SQL).fetchall()))


_FIND_SQL = "SELECT * FROM decisions WHERE decision = ? ORDER BY ts DESC, rowid DESC"
_MERGED_LANDINGS_SQL = (
    "SELECT * FROM decisions WHERE decision = 'land_change' AND result = 'merged' ORDER BY ts DESC, rowid DESC"
)


def _change_rows(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...], repo: Any, change_id: Any
) -> list[dict[str, Any]]:
    """Enriched rows of ``sql`` on ``conn`` whose evidence names ``repo`` (case-insensitive) and ``change_id``."""
    rows = enrich(conn, conn.execute(sql, params).fetchall())
    return [r for r in rows
            if _same_repo(r["evidence"].get("repo"), repo) and _same_change(r["evidence"].get("change_id"), change_id)]


def specialist_countersign_rows(conn: sqlite3.Connection, repo: Any, change_id: Any) -> list[dict[str, Any]]:
    """Every enriched ``countersign_specialist`` row of (``repo``, typed ``change_id``) on the caller's ``conn`` (e.g.
    inside the write transaction that would otherwise append one), newest first."""
    return _change_rows(conn, _FIND_SQL, (SPECIALIST_COUNTERSIGN_DECISION,), repo, change_id)


def covering_countersign_id(
    conn: sqlite3.Connection, *, repo: Any, change_id: Any, head_sha: Any, failing_card_ids: Iterable[Any],
    panel_id: Any,
) -> Optional[str]:
    """Id of the newest active countersign that `countersign_covers` the target, read on the caller's ``conn`` (e.g.
    inside the write transaction that would otherwise append one)."""
    for row in _change_rows(conn, _FIND_SQL, (COUNTERSIGN_DECISION,), repo, change_id):
        if countersign_covers(row, repo=repo, change_id=change_id, head_sha=head_sha, failing_card_ids=failing_card_ids,
                              panel_id=panel_id):
            return str(row["id"])
    return None


def merged_landing(conn: sqlite3.Connection, repo: Any, change_id: Any) -> Optional[dict[str, Any]]:
    """The newest unsuperseded merged ``land_change`` row of (``repo``, ``change_id``) on the caller's ``conn``."""
    rows = _change_rows(conn, _MERGED_LANDINGS_SQL, (), repo, change_id)
    return next((r for r in rows if r.get("is_superseded") is False), None)


def countersign_row(conn: sqlite3.Connection, decision_id: str,
                    decision: str = COUNTERSIGN_DECISION) -> Optional[dict[str, Any]]:
    """The enriched ``decision`` (default ``countersign_rejection``) row ``decision_id`` (active or not) on the
    caller's ``conn``."""
    rows = conn.execute("SELECT * FROM decisions WHERE id = ? AND decision = ?",
                        (decision_id, decision)).fetchall()
    return enrich(conn, rows)[0] if rows else None


def countersign_landed(conn: sqlite3.Connection, repo: Any, change_id: Any, decision_id: str) -> bool:
    """Whether any unsuperseded merged ``land_change`` row of (``repo``, ``change_id``) cites ``decision_id``."""
    return any(r.get("is_superseded") is False and r["evidence"].get("countersign_decision_id") == decision_id
               for r in _change_rows(conn, _MERGED_LANDINGS_SQL, (), repo, change_id))


def find_countersigns(repo: Any, change_id: Any, *, db_path: Optional[Path] = None,
                      decision: str = COUNTERSIGN_DECISION) -> Optional[list[dict[str, Any]]]:
    """Every ``decision`` (default ``countersign_rejection``) row (active, revoked or superseded) whose evidence names
    ``repo`` (case-insensitive) and ``change_id``, enriched with ``is_superseded`` and newest first; never windowed.

    Strictly read-only (``mode=ro``): an absent `trail.db` yields ``[]`` and is never created; an unreadable,
    non-regular or corrupt one yields ``None`` (unknown: callers fail closed). ``ValueError`` on a malformed repo
    path or a Change id that is neither a positive number nor a local branch name.
    """
    wanted_repo = validate_repo_path(repo)
    wanted_change = validate_change_id(change_id, forge="local" if isinstance(change_id, str) else "github")
    try:
        path = resolve_db_path(db_path)
        if not trail_db_exists(path):
            return []
        with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
            return _change_rows(conn, _FIND_SQL, (decision,), wanted_repo, wanted_change)
    except (sqlite3.Error, OSError):
        return None


_RECEIPT_DECISIONS_SQL = f"decision IN ({','.join('?' for _ in MECHANICAL_VERIFY_DECISIONS)})"
_RECEIPTS_SQL = f"SELECT * FROM decisions WHERE {_RECEIPT_DECISIONS_SQL} ORDER BY ts DESC, rowid DESC"
_RECEIPT_EVIDENCE_SQL = f"SELECT rowid, evidence_json FROM decisions WHERE {_RECEIPT_DECISIONS_SQL}"
_ROWS_BY_ROWID_SQL = ("SELECT * FROM decisions WHERE rowid IN (SELECT value FROM json_each(?)) "
                      "ORDER BY ts DESC, rowid DESC")


def _names_target(ev: Any, repo: str, change_id: Any, head_sha: str) -> bool:
    """Whether receipt evidence names (repo, Change, head): a numbered Change by ``pr_number``, a branch by name."""
    if not isinstance(ev, Mapping) or not _same_repo(ev.get("repo"), repo) \
            or str(ev.get("head_sha") or "").lower() != head_sha:
        return False
    return _same_change(ev.get("branch" if isinstance(change_id, str) else "pr_number"), change_id)


def latest_mechanical_verify_receipts(
    repo: Any, change_id: Any, head_sha: Any, *, db_path: Optional[Path] = None,
    only: Optional[Callable[[Mapping[str, Any]], bool]] = None,
) -> Optional[list[dict[str, Any]]]:
    """The newest Mechanical Verification receipt row (active or superseded, enriched) per (workstream, unit) whose
    evidence names exactly ``repo`` (case-insensitive), ``change_id`` and ``head_sha``; whether each passes is for
    `formal.validate_mechanical_verify_receipt`. A row whose ``evidence_json`` is not a strict UTF-8 JSON object
    names no Change: it is skipped, so it neither counts nor hides an older readable receipt nor blocks another
    Change. ``only`` restricts the candidates first (a newer row it rejects never hides an older one it keeps).
    Strictly read-only: an absent `trail.db` or one without its ``decisions`` table yet yields ``[]``, an
    unreadable one ``None`` (callers fail closed). ``ValueError`` on a malformed repo, Change id or head SHA."""
    wanted_repo = validate_repo_path(repo)
    wanted_change = validate_change_id(change_id, forge="local" if isinstance(change_id, str) else "github")
    sha = validate_full_sha(head_sha, "head_sha").lower()
    try:
        path = resolve_db_path(db_path)
        if not trail_db_exists(path):
            return []
        with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
            named = evidence_rowids(conn, _RECEIPT_EVIDENCE_SQL, MECHANICAL_VERIFY_DECISIONS,
                                    lambda ev: _names_target(ev, wanted_repo, wanted_change, sha)
                                    and (only is None or (ev is not None and only(ev))))
            rows = enrich(conn, conn.execute(_ROWS_BY_ROWID_SQL, (json.dumps(named),)).fetchall()) if named else []
    except sqlite3.OperationalError as exc:
        # A `trail.db` whose schema is not created yet holds no receipt; any other error is unreadable.
        return [] if str(exc) == "no such table: decisions" else None
    except (sqlite3.Error, OSError):
        return None
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if _names_target(row["evidence"], wanted_repo, wanted_change, sha):
            latest.setdefault(json.dumps([row.get("workstream"), row["evidence"].get("unit")], default=str), row)
    return list(latest.values())


def mechanical_verify_rows(
    ids: Iterable[str], *, repo: str, workstreams: Iterable[str], db_path: Optional[Path] = None,
) -> Optional[tuple[dict[str, dict[str, Any]], list[str]]]:
    """``(referenced, unreadable)``: the Mechanical Verification receipt rows among ``ids`` (enriched, active or
    superseded; ``evidence`` is ``None`` when ``evidence_json`` is not a JSON object), and the ids of every receipt row
    of ``workstreams`` or of ``repo`` (its registered slug or spelling, case-insensitive) whose ``evidence_json`` is
    not a JSON object. Strictly read-only: an absent `trail.db` yields ``({}, [])``, an unreadable one ``None``."""
    wanted, scope = set(ids), {w for w in workstreams if w}
    slugs = {s.strip().lower() for s in (repo, resolve_repo_slug(repo)) if s and s.strip()}
    try:
        path = resolve_db_path(db_path)
        if not trail_db_exists(path):
            return {}, []
        with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
            raw = conn.execute(_RECEIPTS_SQL, MECHANICAL_VERIFY_DECISIONS).fetchall()
            rows = enrich(conn, raw)
    except (sqlite3.Error, OSError):
        return None
    referenced: dict[str, dict[str, Any]] = {}
    unreadable: list[str] = []
    for stored, row in zip(raw, rows, strict=True):
        evidence = evidence_object(stored["evidence_json"])
        if row["id"] in wanted:
            referenced[str(row["id"])] = {**row, "evidence": evidence}
        if evidence is None and (row.get("workstream") in scope
                                 or str(row.get("repo_slug") or "").strip().lower() in slugs):
            unreadable.append(str(row["id"]))
    return referenced, unreadable
