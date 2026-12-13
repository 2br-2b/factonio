"""Read-only lookups of the owner's ``journey_contract_acceptance`` rows (`harness approve --accept-journey-loosening`).

Only an active (not superseded) row written by the owner CLI actor with well-formed evidence counts; Mechanical
Verification, reuse and landing match it against an exact (repo, base SHA, head SHA, journey-findings digest).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

from ..foundation.validators import is_full_sha, validate_full_sha, validate_repo_path
from ..foundation.vocabulary import (
    JOURNEY_ACCEPTANCE_ACTOR, JOURNEY_ACCEPTANCE_DECISION, JOURNEY_ACCEPTANCE_SCHEMA_VERSION,
)
from .store import enrich, query_trail_ro, read_trail_snapshot, resolve_db_path, trail_db_exists

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ACCEPTANCES_SQL = "SELECT * FROM decisions WHERE decision = ? ORDER BY ts DESC, rowid DESC"


def _same_repo(stored: Any, wanted: str) -> bool:
    try:
        return validate_repo_path(stored).lower() == wanted.lower()
    except ValueError:
        return False


def acceptance_candidate(row: Any, *, repo: str, head_sha: Optional[str] = None) -> Optional[dict[str, str]]:
    """``{decision_id, base_sha, head_sha, findings_digest}`` of one enriched ``journey_contract_acceptance`` row when
    it is an active owner (``cli``) acceptance of ``repo`` (and ``head_sha`` when given) with well-formed evidence."""
    if not isinstance(row, Mapping) or row.get("decision") != JOURNEY_ACCEPTANCE_DECISION \
            or row.get("actor") != JOURNEY_ACCEPTANCE_ACTOR or row.get("is_superseded") is not False:
        return None
    ev = row.get("evidence")
    version = ev.get("schema_version") if isinstance(ev, Mapping) else None
    if not isinstance(ev, Mapping) or type(version) is not int or version != JOURNEY_ACCEPTANCE_SCHEMA_VERSION:
        return None
    base, head, digest = ev.get("base_sha"), ev.get("head_sha"), ev.get("findings_digest")
    if not (is_full_sha(base) and is_full_sha(head) and isinstance(digest, str) and _SHA256_RE.fullmatch(digest)
            and isinstance(row.get("id"), str) and _same_repo(ev.get("repo"), repo)):
        return None
    if head_sha is not None and str(head).lower() != str(head_sha).lower():
        return None
    return {"decision_id": row["id"], "base_sha": str(base).lower(), "head_sha": str(head).lower(),
            "findings_digest": digest}


def _acceptance_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return enrich(conn, conn.execute(_ACCEPTANCES_SQL, (JOURNEY_ACCEPTANCE_DECISION,)).fetchall())


def journey_acceptance_id(conn: sqlite3.Connection, *, repo: str, base_sha: str, head_sha: str,
                          findings_digest: str) -> Optional[str]:
    """Id of the newest active acceptance of exactly (repo, base, head, digest), read on the caller's ``conn`` (the
    write transaction that would otherwise append one)."""
    for row in _acceptance_rows(conn):
        c = acceptance_candidate(row, repo=repo, head_sha=head_sha)
        if c is not None and (c["base_sha"], c["findings_digest"]) == (base_sha.lower(), findings_digest):
            return c["decision_id"]
    return None


def journey_acceptances(repo: Any, head_sha: Any, *, db_path: Optional[Path] = None) -> list[dict[str, str]]:
    """Every active owner acceptance of ``repo`` at exactly ``head_sha`` (`acceptance_candidate`). Strictly read-only:
    ``[]`` when there is none, an argument is malformed, or `trail.db` is absent or unreadable (nothing is accepted)."""
    try:
        wanted_repo, head = validate_repo_path(repo), validate_full_sha(head_sha, "head_sha")
        path = resolve_db_path(db_path)
        if not trail_db_exists(path):
            return []
        with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
            rows = _acceptance_rows(conn)
    except (ValueError, sqlite3.Error, OSError):
        return []
    return [c for c in (acceptance_candidate(r, repo=wanted_repo, head_sha=head) for r in rows) if c is not None]
