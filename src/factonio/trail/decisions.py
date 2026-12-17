"""Append-only `decisions`: logging, filtered queries, summaries, and the `/trail` payload contract."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import sqlite3
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path
from collections.abc import Iterable, Mapping
from typing import Any, Callable, Iterator, Optional

from ..config.config import WORKSTREAM_MODES
from ..foundation.validators import (
    decision_request_fingerprint,
    is_full_sha,
    validate_decision_id,
    validate_idempotency_key,
)
from ..foundation.vocabulary import (
    BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY,
    BEHAVIOR_CHECK_MODES_MECHANICAL_ONLY,
    HOLDOUT_REDACTED,
    JOURNEY_ACCEPTANCE_DECISION,
    MECHANICAL_VERIFY_DECISIONS,
    TRAIL_SIGNALS,
    WORKSTREAM_BOARD_DECISION,
    WORKSTREAM_PAUSE_DECISIONS,
    canonical_or_legacy,
    contains_holdout_reference,
    scrub_public,
)
from .audit import (
    ACTIVE_DV_SQL,
    GateKey,
    active_receipt_rows,
    audit_trail_evidence,
    audit_trail_on_conn,
    extract_merged_pr,
    find_active_spawn_verify as find_active_spawn_verify,
    find_mechanical_verify_receipt as find_mechanical_verify_receipt,
    merged_prs_from_trail as merged_prs_from_trail,
    published_changes_from_trail as published_changes_from_trail,
    read_rows_ro,
    wanted_workstreams,
)
from .live_progress import gate_target, public_gate, repo_key
from .store import (
    DEFAULT_LIMIT,
    clamp_limit,
    enrich,
    facade,
    filter_sql,
    now_iso,
    query_trail_ro,
    read_trail_snapshot,
    require_board_history,
    resolve_db_path,
    resolve_repo_slug,
    trail_db_exists,
    row_to_dict,
    row_workstream,
    with_retry,
    workstream_column,
)

_extract_merged_pr = extract_merged_pr  # legacy private name

logger = logging.getLogger("factonio.trail")

_SEARCH_COLUMNS = ("decision", "why", "result", "card_id", "workstream", "repo_slug", "evidence_json")
MAX_QUERY_CHARS = 200

# Decisions only Factonio itself records: user- and agent-facing logging surfaces may never forge them.
RESERVED_SYSTEM_DECISIONS: frozenset[str] = frozenset({
    *MECHANICAL_VERIFY_DECISIONS, "phase_3a", "spawn_verify", "verify_panel",
    "verify_panel_consensus", "land_change", "publish_change", "change_gate", "restack_change", "close_change",
    # Retired system decision names stay reserved so no note can forge or supersede a historical system row.
    "merge_pr", "publish_pr", "pr_gate", "restack_pr", "close_pr", "close_workstream",
    "archive_workstream", "start_workstream", "escaped_regression", "spawn_implement", "spawn_build", "spawn_design",
    "skip_design", "spawn_arena", "spawn_arena_judge", "evaluate_arena", "harness_approval", "harness_audit", "harness_migrate",
    "bootstrap_verify", "update_repo", "issue_intake_triage", "issue_intake_verify_fix", "skill_eval",
    # Owner-only: written by the countersign CLI / Desktop action (`trail.countersign`), never by an agent tool.
    "countersign_rejection", "countersign_specialist",
    # Owner-only: `repos.registry.write_specialist_policy` (`specialists set|remove`, `PATCH /repos/{slug}`), the
    # `retry-decision` CLI / approval-gated `factonio_record_retry_decision`; the Retry-limit Card spawns.
    "update_specialist_policy", "retry_limit_decision", "spawn_assessment", "spawn_amendment",
    # Owner-only: written by `hermes factonio harness approve --accept-journey-loosening`, never by an agent tool.
    JOURNEY_ACCEPTANCE_DECISION,
    # Written only by the role-drift guard in the worker's `pre_tool_call` hook (`entrypoints.agent_tools`).
    "role_drift",
    # Bound to a Card's current block by run id (`projections.interventions`): only Factonio's own request tool and
    # the read-only blocker re-check write them, so no note can forge or supersede an owner-facing intervention.
    "intervention_request", "blocker_recheck",
    # Owner-only: written by `hermes factonio pause` / `resume` (`orchestrator.pause`); the newest decides the pause.
    *WORKSTREAM_PAUSE_DECISIONS,
    # Written only by the Card creation point for a Workstream's first Card (`orchestrator.pause.record_board`).
    WORKSTREAM_BOARD_DECISION,
})


def validate_user_decision(decision: str) -> str:
    """``decision`` unchanged unless it names a `RESERVED_SYSTEM_DECISIONS` entry (case-insensitively, ignoring
    surrounding whitespace), which raises ``ValueError``; human/agent decisions (``pivot``, ``note``, ...) pass."""
    if not isinstance(decision, str):
        raise ValueError(f"decision must be a string; got {type(decision).__name__}")
    if decision.strip().lower() in RESERVED_SYSTEM_DECISIONS:
        raise ValueError(f"decision {decision.strip()!r} is reserved for Factonio's own system transitions")
    return decision


class IdempotencyConflictError(ValueError):
    """An ``idempotency_key`` already committed for a different decision request (HTTP ``409``)."""


class DecisionNotFoundError(LookupError, ValueError):
    """A ``supersedes_id`` that names no existing decision (a ``ValueError`` too, for older callers)."""


def _check_supersedes_target(conn: sqlite3.Connection, sup: str, *, reject_reserved: bool) -> None:
    """``DecisionNotFoundError`` unless ``sup`` names an existing row; ``ValueError`` when (``reject_reserved``) it
    is a reserved system decision."""
    row = conn.execute("SELECT decision FROM decisions WHERE id = ?", (sup,)).fetchone()
    if row is None:
        raise DecisionNotFoundError(f"supersedes_id {sup!r} does not reference an existing decision")
    if reject_reserved and str(row[0] or "").strip().lower() in RESERVED_SYSTEM_DECISIONS:
        raise ValueError(f"supersedes_id {sup!r} references a reserved system decision and cannot be superseded")


def log_decision(
    decision: str, *, workstream: Optional[str] = None, repo_slug: Optional[str] = None, phase: Optional[str] = None,
    card_id: Optional[str] = None, actor: Optional[str] = None, why: Optional[str] = None,
    evidence: Optional[Mapping[str, Any]] = None, result: Optional[str] = None, supersedes_id: Optional[str] = None,
    db_path: Optional[Path] = None, reject_reserved: bool = False, idempotency_key: Optional[str] = None,
) -> dict[str, Any]:
    """Append one decision row and return it (enriched like `query_decisions`).

    Raises ``ValueError`` for an empty decision, non-object evidence, a ``supersedes_id`` that does not
    reference an existing row (`DecisionNotFoundError`), or (``reject_reserved``: user- and agent-facing surfaces) a
    reserved system decision either logged or targeted by ``supersedes_id``. Every free-text field (including
    ``repo_slug`` and ``phase``) and the evidence pass through `scrub_public` before they are persisted. With an
    ``idempotency_key`` see `log_decision_idempotent` (a replay returns the stored row). A Workstream's row appends
    only to an existing `trail.db` with the complete schema (only Workstream start's `bootstrap_store` creates one for
    a Workstream): a missing or damaged store is `TrailUnavailable` (``state_unknown``). A row with no Workstream (a
    Repository-level owner write such as the specialist policy) creates a missing store, as before pause existed.
    """
    row, _ = _append_decision(
        decision, workstream=workstream, repo_slug=repo_slug, phase=phase, card_id=card_id, actor=actor, why=why,
        evidence=evidence, result=result, supersedes_id=supersedes_id, db_path=db_path,
        reject_reserved=reject_reserved, idempotency_key=idempotency_key,
    )
    return row


def log_decision_idempotent(decision: str, **kwargs: Any) -> tuple[dict[str, Any], bool]:
    """`log_decision` returning ``(row, replayed)``.

    A committed ``idempotency_key`` with the same request fingerprint returns the stored row with
    ``replayed=True`` and writes nothing; a different fingerprint raises `IdempotencyConflictError`. Rejected
    requests (``ValueError``, `DecisionNotFoundError`) never record the key.
    """
    row, status = _append_decision(decision, **kwargs)
    return row, status == "replayed"


def new_decision_id() -> str:
    """A fresh decision row id, for a caller that must name its row before it is appended (``row_id``)."""
    return f"d_{uuid.uuid4().hex[:12]}"


def log_decision_once(
    decision: str, *, existing: Callable[[sqlite3.Connection], Optional[str]],
    request_evidence: Optional[Mapping[str, Any]] = None, **kwargs: Any,
) -> tuple[dict[str, Any], str]:
    """`log_decision_idempotent` that appends at most one row per ``existing`` identity: ``(row, status)``.

    In the same ``BEGIN IMMEDIATE`` transaction as the append: a committed ``idempotency_key`` replays
    (``"replayed"``); else ``existing(conn)`` names an already recorded row id, which is returned (``"existing"``)
    and the key, if any, is bound to it; else the row is appended (``"written"``) with the ``repo_slug`` and
    ``evidence`` an optional ``late()`` returns then (what ``existing`` observed), else the given ones. The key's
    request fingerprint covers ``request_evidence`` (default: the evidence), so mutable observations can stay out of
    it. An exception from ``existing`` or ``late`` writes nothing.
    ``row_id`` (a fresh `new_decision_id`) is the id a written row gets.
    """
    return _append_decision(decision, existing=existing, request_evidence=request_evidence, **kwargs)


Chain = Callable[[list[dict[str, Any]]], Optional[str]]
Late = Callable[[], Mapping[str, Any]]


def log_decision_superseding(decision: str, *, chain: Chain, card_id: str, **kwargs: Any) -> dict[str, Any]:
    """`log_decision` of one replacement chain: ``supersedes_id`` is ``chain(rows)``, where ``rows`` are the
    unsuperseded ``decision`` rows of ``card_id`` (newest first, shaped like `query_decisions`), read in the same
    ``BEGIN IMMEDIATE`` transaction as the append. Concurrent writers (threads or processes) therefore serialize and
    every new row supersedes the one before it: the chain never forks. An exception from ``chain`` writes nothing."""
    row, _ = _append_decision(decision, card_id=card_id, chain=chain, **kwargs)
    return row


def _chain_head(conn: sqlite3.Connection, values: tuple[Any, ...], chain: Chain) -> tuple[Any, ...]:
    rows = conn.execute(
        "SELECT * FROM decisions d WHERE decision = ? AND card_id = ? AND id != ? AND NOT EXISTS (SELECT 1 FROM "
        "decisions s WHERE s.supersedes_id = d.id) ORDER BY ts DESC, rowid DESC",  # id: a `with_retry` rerun's own row
        (values[7], values[5], values[0])).fetchall()
    return (*values[:-1], chain(enrich(conn, rows)))


def _public(value: Any) -> str:
    return str(scrub_public(str(value or "").strip()))


def _decision_evidence(evidence: Optional[Mapping[str, Any]]) -> Any:
    """``evidence`` as plain JSON values (non-JSON scalars such as paths become strings)."""
    if evidence is None:
        return {}
    if not isinstance(evidence, Mapping):
        raise ValueError("evidence must be a JSON object (mapping)")
    return json.loads(json.dumps(dict(evidence), default=str))


def _evidence_json(plain: Any) -> str:
    # Round-trip first so non-JSON values (paths, ...) are scrubbed in the exact text form they are stored in.
    return json.dumps(scrub_public(plain), sort_keys=True)


def _late_values(values: tuple[Any, ...], fields: Mapping[str, Any]) -> tuple[Any, ...]:
    """``values`` with the ``repo_slug`` and ``evidence`` a `log_decision_once` ``late`` callable decided."""
    return (*values[:3], _public(resolve_repo_slug(fields.get("repo_slug"))), *values[4:9],
            _evidence_json(_decision_evidence(fields.get("evidence"))), *values[10:])


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _append_decision(
    decision: str, *, workstream: Optional[str] = None, repo_slug: Optional[str] = None, phase: Optional[str] = None,
    card_id: Optional[str] = None, actor: Optional[str] = None, why: Optional[str] = None,
    evidence: Optional[Mapping[str, Any]] = None, result: Optional[str] = None, supersedes_id: Optional[str] = None,
    db_path: Optional[Path] = None, reject_reserved: bool = False, idempotency_key: Optional[str] = None,
    existing: Optional[Callable[[sqlite3.Connection], Optional[str]]] = None,
    request_evidence: Optional[Mapping[str, Any]] = None, chain: Optional[Chain] = None, late: Optional[Late] = None,
    row_id: Optional[str] = None,
) -> tuple[dict[str, Any], str]:
    text = str(decision or "").strip()
    if not text:
        raise ValueError("decision must be a non-empty string")
    if reject_reserved:
        validate_user_decision(text)
    plain_evidence = _decision_evidence(evidence)
    evidence_json = _evidence_json(plain_evidence)
    sup = str(supersedes_id).strip() if supersedes_id else None
    repo = resolve_repo_slug(repo_slug)
    idem: Optional[tuple[str, str]] = None
    if idempotency_key is not None:
        key = validate_idempotency_key(idempotency_key)
        request_hash = decision_request_fingerprint(
            decision=text, actor=str(actor or "").strip() or "orchestrator", phase=phase, why=why,
            workstream=workstream, repo_slug=repo, card_id=card_id, result=result, supersedes_id=sup,
            evidence=plain_evidence if request_evidence is None else _decision_evidence(request_evidence),
        )
        idem = (_sha256(key), request_hash)
    if sup is not None and not trail_db_exists(resolve_db_path(db_path)):
        raise DecisionNotFoundError(f"supersedes_id {sup!r} does not reference an existing decision")
    row_id = new_decision_id() if row_id is None else validate_decision_id(row_id, "row_id")
    values = (
        row_id, now_iso(), _public(workstream), _public(repo), _public(phase), _public(card_id),
        _public(actor) or "orchestrator", _public(text), _public(why), evidence_json, _public(result), sup,
    )

    def _append() -> tuple[dict[str, Any], str]:
        with closing(facade()._connect(db_path, retry=False, create=not values[2])) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row_values = values if chain is None else _chain_head(conn, values, chain)
                stored_id, status = _append_in_transaction(conn, row_values, idem, reject_reserved=reject_reserved,
                                                           existing=existing, late=late)
                stored = conn.execute("SELECT * FROM decisions WHERE id = ?", (stored_id,)).fetchone()
                row = enrich(conn, [stored])[0]
                # A replay wrote nothing: release the write lock without a commit.
                if status == "replayed":
                    conn.rollback()
                else:
                    conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return row, status

    row, status = with_retry(_append, workstream=workstream or None)
    if status == "written":
        _notify_written(row)
    return row, status


# Observers of every committed new decision row (e.g. the live OTLP exporter), notified after the commit with a deep
# copy of the enriched row; replays and existing rows never notify, and an observer failure never affects the trail.
WrittenListener = Callable[[dict[str, Any]], None]
_WRITTEN_LISTENERS: list[WrittenListener] = []


def add_written_listener(listener: WrittenListener) -> None:
    """Register ``listener`` once for every decision row actually written (status ``written``)."""
    if listener not in _WRITTEN_LISTENERS:
        _WRITTEN_LISTENERS.append(listener)


def _notify_written(row: Mapping[str, Any]) -> None:
    for listener in list(_WRITTEN_LISTENERS):
        try:
            listener(copy.deepcopy(dict(row)))
        except Exception as exc:
            logger.debug("trail written listener %r failed: %s", listener, exc)


_APPEND_SQL = (
    "INSERT INTO decisions(id, ts, workstream, repo_slug, phase, card_id, actor, decision, why, evidence_json, result,"
    " supersedes_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _append_in_transaction(
    conn: sqlite3.Connection, values: tuple[Any, ...], idem: Optional[tuple[str, str]], *, reject_reserved: bool,
    existing: Optional[Callable[[sqlite3.Connection], Optional[str]]] = None,
    late: Optional[Late] = None,
) -> tuple[str, str]:
    """Inside one write transaction: ``(row id, "written" | "replayed" | "existing")`` (nothing appended unless
    ``"written"``; an ``"existing"`` row gets the idempotency key bound)."""
    row_id, sup = values[0], values[-1]
    if idem is not None:
        known = conn.execute(
            "SELECT request_hash, decision_id FROM decision_idempotency WHERE key_hash = ?", (idem[0],)
        ).fetchone()
        if known is not None:
            if known[0] != idem[1]:
                raise IdempotencyConflictError("idempotency_key was already used for a different decision request")
            # A `with_retry` rerun after a commit that landed before a transient error finds its own row: not a replay.
            return str(known[1]), "written" if known[1] == row_id else "replayed"
    if sup is not None:
        _check_supersedes_target(conn, sup, reject_reserved=reject_reserved)
    if reject_reserved and values[2]:  # a user or agent note never stands in for a Workstream's lost history
        require_board_history(conn, str(values[2]))
    # Idempotent under retry: a commit that landed before a transient error is not duplicated.
    if conn.execute("SELECT 1 FROM decisions WHERE id = ?", (row_id,)).fetchone() is not None:
        return str(row_id), "written"
    found = existing(conn) if existing is not None else None
    if found is None:
        conn.execute(_APPEND_SQL, values if late is None else _late_values(values, late()))
    if idem is not None:
        conn.execute(
            "INSERT INTO decision_idempotency(key_hash, request_hash, decision_id, created_at) VALUES (?, ?, ?, ?)",
            (idem[0], idem[1], found or row_id, values[1]),
        )
    return (str(found), "existing") if found is not None else (str(row_id), "written")


def record_transition(decision: str, **kwargs: Any) -> Optional[dict[str, Any]]:
    """Best-effort automatic transition logging: a trail failure never breaks the factory."""
    try:
        return facade().log_decision(decision, **kwargs)
    except Exception as exc:
        logger.warning("factonio trail: failed to record %s: %s", decision, exc)
        return None


def _validate_trail_filters(
    actor: Optional[str], q: Optional[str], signal: Optional[str], include_superseded: Optional[bool]
) -> None:
    """Fail closed on malformed additive filters (``ValueError``; the API maps it to ``422``)."""
    for name, value in (("actor", actor), ("q", q)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be a string; got {type(value).__name__}")
    if q is not None and len(q) > MAX_QUERY_CHARS:
        raise ValueError(f"q must be at most {MAX_QUERY_CHARS} characters")
    if signal is not None and signal not in TRAIL_SIGNALS:
        raise ValueError(f"signal must be one of {', '.join(TRAIL_SIGNALS)}; got {signal!r}")
    if include_superseded is not None and not isinstance(include_superseded, bool):
        raise ValueError(f"include_superseded must be a boolean; got {type(include_superseded).__name__}")


def _public_texts(value: Any) -> Iterator[str]:
    """Every decoded key and scalar of a scrubbed value, as plain text (no JSON escaping)."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            yield str(k)
            yield from _public_texts(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _public_texts(v)
    elif value is not None:
        yield str(value)


def _public_workstream_names(names: Optional[Mapping[str, Any]]) -> dict[str, str]:
    """``{workstream: case-folded name}`` of ``extra_workstream_names`` entries whose workstream and name are clean strings."""
    if not isinstance(names, Mapping):
        return {}
    return {
        workstream: name.casefold()
        for workstream, name in names.items()
        if isinstance(workstream, str) and isinstance(name, str) and name.strip()
        and not contains_holdout_reference(workstream) and not contains_holdout_reference(name)
    }


def _public_match(row: sqlite3.Row, needle: str, workstream_names: Optional[Mapping[str, str]] = None) -> bool:
    """Case-folded ``needle`` occurs in the row's decoded public (scrubbed) text or in its workstream's extra name
    (``workstream_names`` from `_public_workstream_names`); redacted content never matches."""
    if workstream_names and needle in workstream_names.get(str(row_workstream(row) or ""), ""):
        return True
    for col in _SEARCH_COLUMNS:
        raw = row_workstream(row) if col == "workstream" else row[col]
        if col == "evidence_json":
            try:
                value: Any = json.loads(raw or "{}")
            except ValueError:
                value = {}
        else:
            value = str(raw or "")
        if any(needle in text.casefold() for text in _public_texts(scrub_public(value))):
            return True
    return False


def _finding_ids(audit: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Audit-flagged row ids: ``(evidence findings, unclosed escalations)``.

    Unclosed escalations stay separate because a routine poll's ``blocked`` is a wait, not an escalation.
    """
    evidence: set[str] = set()
    escalations: set[str] = set()
    for f in audit.get("findings") or []:
        if f.get("decision_id"):
            (escalations if f.get("kind") == "unclosed_escalation" else evidence).add(str(f["decision_id"]))
    return sorted(evidence), sorted(escalations)


def _attention_ids_on_conn(conn: sqlite3.Connection, scope: Mapping[str, Any], path: Path) -> tuple[list[str], list[str]]:
    """`_finding_ids` of the audit over ``scope`` (``workstream`` / ``repo`` / ``phase`` / ``card_id``): on the
    caller's ``conn`` and snapshot, unless the `audit_trail_evidence` facade seam is patched (then the seam is called)."""
    keys = {k: scope.get(k) for k in ("workstream", "repo", "phase", "card_id")}
    seam = facade().audit_trail_evidence
    if seam is audit_trail_evidence:
        return _finding_ids(audit_trail_on_conn(conn, **keys))
    return _finding_ids(seam(**keys, db_path=path))


def _where(
    conn: sqlite3.Connection, f: Mapping[str, Any], ids: Optional[tuple[list[str], list[str]]], alias: str = ""
) -> tuple[str, list[Any]]:
    return filter_sql(
        workstream=f.get("workstream"), repo=f.get("repo"), phase=f.get("phase"), card_id=f.get("card_id"),
        since=f.get("since"), alias=alias, actor=f.get("actor"), q=f.get("q"), signal=f.get("signal"),
        include_superseded=f.get("include_superseded"), attention_ids=ids,
        workstream_col=workstream_column(conn, "decisions"),
    )


def _needle(q: Any) -> str:
    return q.strip().casefold() if isinstance(q, str) else ""


def _query_decisions_on_conn(
    conn: sqlite3.Connection, f: Mapping[str, Any], ids: Optional[tuple[list[str], list[str]]], cap: int
) -> list[dict[str, Any]]:
    """Newest-first enriched rows matching filters ``f`` (at most ``cap``) on the caller's ``conn``."""
    where_sql, params = _where(conn, f, ids)
    needle = _needle(f.get("q"))
    if not needle:
        rows = conn.execute(
            f"SELECT * FROM decisions{where_sql} ORDER BY ts DESC, rowid DESC LIMIT ?", [*params, cap]
        ).fetchall()
        return enrich(conn, rows)
    names = _public_workstream_names(f.get("extra_workstream_names"))
    rows = []
    for row in conn.execute(f"SELECT * FROM decisions{where_sql} ORDER BY ts DESC, rowid DESC", params):
        if _public_match(row, needle, names):
            rows.append(row)
            if len(rows) >= cap:
                break
    return enrich(conn, rows)


def _summarize_trail_on_conn(
    conn: sqlite3.Connection, f: Mapping[str, Any], ids: Optional[tuple[list[str], list[str]]]
) -> dict[str, Any]:
    """Unclipped aggregate counts over every row matching filters ``f`` on the caller's ``conn``."""
    where_sql, params = _where(conn, f, ids, alias="d")
    rows = conn.execute(
        f"""
        SELECT d.*,
               EXISTS(SELECT 1 FROM decisions s WHERE s.supersedes_id = d.id) AS superseded
          FROM decisions d{where_sql}
        """,
        params,
    ).fetchall()
    needle = _needle(f.get("q"))
    if needle:
        names = _public_workstream_names(f.get("extra_workstream_names"))
        rows = [r for r in rows if _public_match(r, needle, names)]
    if not rows:
        return _empty_summary()
    superseded = sum(1 for r in rows if r["superseded"])
    return {
        "total": len(rows),
        "active": len(rows) - superseded,
        "superseded": superseded,
        "by_phase": dict(sorted(Counter(r["phase"] or "unknown" for r in rows).items())),
        "by_actor": dict(sorted(Counter(r["actor"] or "unknown" for r in rows).items())),
        "by_workstream": dict(sorted(Counter(row_workstream(r) or "unknown" for r in rows).items())),
        "latest_ts": max(r["ts"] for r in rows),
    }


def _attention_scope_ids(
    conn: sqlite3.Connection, f: Mapping[str, Any], path: Path
) -> Optional[tuple[list[str], list[str]]]:
    return _attention_ids_on_conn(conn, f, path) if f.get("signal") == "attention" else None


def query_decisions(
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    phase: Optional[str] = None,
    card_id: Optional[str] = None,
    limit: Any = DEFAULT_LIMIT,
    since: Optional[str] = None,
    db_path: Optional[Path] = None,
    actor: Optional[str] = None,
    q: Optional[str] = None,
    signal: Optional[str] = None,
    include_superseded: Optional[bool] = None,
    extra_workstream_names: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Return matching decisions newest-first, each with `evidence`, `superseded_by`, `is_superseded`.

    Read-only (``mode=ro``): one connection and one read snapshot cover the rows, their supersession map and the
    ``signal=attention`` audit ids. ``actor`` matches exactly; ``q`` is a case-insensitive substring of the
    row's public (holdout-scrubbed) text or of its workstream's ``extra_workstream_names`` entry (e.g. a human
    workstream name); ``signal`` is ``all`` / ``key`` (routine ticks folded away) /
    ``attention`` (active audit findings, escapes and failures); ``include_superseded=False`` keeps
    only active rows. Raises ``ValueError`` for malformed filters.
    """
    _validate_trail_filters(actor, q, signal, include_superseded)
    path = resolve_db_path(db_path)
    if not trail_db_exists(path):
        return []
    f = {"workstream": workstream, "repo": repo, "phase": phase, "card_id": card_id, "since": since, "actor": actor,
         "q": q, "signal": signal, "include_superseded": include_superseded,
         "extra_workstream_names": extra_workstream_names}
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        return _query_decisions_on_conn(conn, f, _attention_scope_ids(conn, f, path), clamp_limit(limit))


def query_decisions_safe(
    *,
    workstream: Optional[str] = None,
    phase: Optional[str] = None,
    limit: Any = DEFAULT_LIMIT,
    db_path: Optional[Path] = None,
    include_superseded: Optional[bool] = None,
    query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None,
) -> Optional[list[dict[str, Any]]]:
    """`query_decisions` (or ``query_fn``) that fails closed: ``None`` when `trail.db` is unreadable or a
    filter is rejected (``sqlite3.Error`` / ``OSError`` / ``ValueError``), so callers never see a raise."""
    fn = query_fn or facade().query_decisions
    try:
        return fn(workstream=workstream, phase=phase, limit=limit, db_path=db_path, include_superseded=include_superseded)
    except (sqlite3.Error, OSError, ValueError):
        return None


def query_decisions_by_name(
    decision: str,
    *,
    workstream: Optional[str] = None,
    phase: Optional[str] = None,
    since: Optional[str] = None,
    include_superseded: Optional[bool] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Every ``decision``-named row (exact name), newest first and never windowed: no ``LIMIT``, so a governing
    lookup cannot lose its row behind newer unrelated rows. ``workstream`` / ``phase`` / ``since`` /
    ``include_superseded`` filter like `query_decisions`.

    Read-only (``mode=ro``) over one connection and one read snapshot; an absent `trail.db` yields ``[]`` and is
    never created. Raises ``ValueError`` for a blank / non-string ``decision`` or a non-bool ``include_superseded``.
    """
    if not isinstance(decision, str) or not decision.strip():
        raise ValueError("decision must be a non-empty string")
    _validate_trail_filters(None, None, None, include_superseded)
    path = resolve_db_path(db_path)
    if not trail_db_exists(path):
        return []
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        where_sql, params = filter_sql(
            workstream=workstream, repo=None, phase=phase, card_id=None, since=since,
            include_superseded=include_superseded, workstream_col=workstream_column(conn, "decisions"),
        )
        clause = f"{where_sql} AND decision = ?" if where_sql else " WHERE decision = ?"
        rows = conn.execute(
            f"SELECT * FROM decisions{clause} ORDER BY ts DESC, rowid DESC", [*params, decision]
        ).fetchall()
        return enrich(conn, rows)


def query_decisions_by_name_safe(
    decision: str,
    *,
    workstream: Optional[str] = None,
    phase: Optional[str] = None,
    since: Optional[str] = None,
    include_superseded: Optional[bool] = None,
    db_path: Optional[Path] = None,
) -> Optional[list[dict[str, Any]]]:
    """`query_decisions_by_name` that fails closed: ``None`` when `trail.db` is unreadable or an argument is
    rejected (``sqlite3.Error`` / ``OSError`` / ``ValueError``), so pure-core callers never see a raise."""
    try:
        return facade().query_decisions_by_name(
            decision, workstream=workstream, phase=phase, since=since, include_superseded=include_superseded,
            db_path=db_path,
        )
    except (sqlite3.Error, OSError, ValueError):
        return None


def query_decisions_in_append_order(decisions: tuple[str, ...], *, workstream: str,
                                    db_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Every ``workstream`` row named in ``decisions`` (superseded too, never windowed) in Decision Trail append order
    (``rowid``, oldest first, whatever its ``ts``), read-only like `query_decisions_by_name`; ``ValueError`` for an
    empty ``decisions`` or a blank / non-string name."""
    if not decisions or not all(isinstance(d, str) and d.strip() for d in decisions):
        raise ValueError("decisions must be non-empty strings")
    path = resolve_db_path(db_path)
    if not trail_db_exists(path):
        return []
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        where_sql, params = filter_sql(
            workstream=workstream, repo=None, phase=None, card_id=None, since=None, include_superseded=True,
            workstream_col=workstream_column(conn, "decisions"),
        )
        names = f"decision IN ({','.join('?' for _ in decisions)})"
        clause = f"{where_sql} AND {names}" if where_sql else f" WHERE {names}"
        rows = conn.execute(f"SELECT * FROM decisions{clause} ORDER BY rowid", [*params, *decisions]).fetchall()
        return enrich(conn, rows)


def get_decision(decision_id: str, *, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """One decision by id (enriched like `query_decisions`), or ``None`` when absent. Read-only."""
    key = str(decision_id or "").strip()
    path = resolve_db_path(db_path)
    if not key or not path.is_file():
        return None
    with closing(query_trail_ro(path)) as conn:
        row = conn.execute("SELECT * FROM decisions WHERE id = ?", (key,)).fetchone()
        return enrich(conn, [row])[0] if row is not None else None


def _empty_summary() -> dict[str, Any]:
    return {
        "total": 0,
        "active": 0,
        "superseded": 0,
        "by_phase": {},
        "by_actor": {},
        "by_workstream": {},
        "latest_ts": None,
    }


def summarize_trail(
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    phase: Optional[str] = None,
    card_id: Optional[str] = None,
    since: Optional[str] = None,
    db_path: Optional[Path] = None,
    actor: Optional[str] = None,
    q: Optional[str] = None,
    signal: Optional[str] = None,
    include_superseded: Optional[bool] = None,
    extra_workstream_names: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Aggregate counts over every matching decision (not truncated by any display limit). Read-only, over one
    connection and one read snapshot.

    ``q`` / ``extra_workstream_names`` match exactly like `query_decisions`.
    """
    _validate_trail_filters(actor, q, signal, include_superseded)
    path = resolve_db_path(db_path)
    if not trail_db_exists(path):
        return _empty_summary()
    f = {"workstream": workstream, "repo": repo, "phase": phase, "card_id": card_id, "since": since, "actor": actor,
         "q": q, "signal": signal, "include_superseded": include_superseded,
         "extra_workstream_names": extra_workstream_names}
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        return _summarize_trail_on_conn(conn, f, _attention_scope_ids(conn, f, path))


def _payload_on_one_snapshot(f: Mapping[str, Any], cap: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``(decisions, summary)`` paired from one read-only connection and one read snapshot of `trail.db`, with
    the ``signal=attention`` audit ids computed once for both."""
    path = resolve_db_path(f.get("db_path"))
    if not trail_db_exists(path):
        return [], _empty_summary()
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        ids = _attention_scope_ids(conn, f, path)
        return _query_decisions_on_conn(conn, f, ids, cap), _summarize_trail_on_conn(conn, f, ids)


def trail_payload(
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    phase: Optional[str] = None,
    card_id: Optional[str] = None,
    limit: Any = DEFAULT_LIMIT,
    db_path: Optional[Path] = None,
    actor: Optional[str] = None,
    q: Optional[str] = None,
    signal: Optional[str] = None,
    include_superseded: Optional[bool] = None,
    extra_workstream_names: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """The `{decisions, summary, filters}` contract shared by the REST API and `--json` CLI.

    ``decisions`` and ``summary`` come from one read-only connection and one read snapshot, so a concurrent
    append can never tear the pair (patched `query_decisions` / `summarize_trail` facade seams are called instead).
    ``filters`` keeps the legacy keys exactly; ``actor`` / ``q`` / ``signal`` / ``include_superseded``
    appear in it only when passed (not ``None``). ``extra_workstream_names`` (``{workstream: name}``) lets ``q``
    also match a workstream's human name; it is never echoed in ``filters``.
    """
    _validate_trail_filters(actor, q, signal, include_superseded)
    clamped = clamp_limit(limit)
    filters: dict[str, Any] = {
        "workstream": workstream or None,
        "repo": repo or None,
        "phase": phase or None,
        "card_id": card_id or None,
        "limit": clamped,
    }
    extra = {"actor": actor, "q": q, "signal": signal, "include_superseded": include_superseded}
    filters.update({k: v for k, v in extra.items() if v is not None})
    query: dict[str, Any] = {"workstream": workstream, "repo": repo, "phase": phase, "card_id": card_id, "db_path": db_path,
                             **extra}
    if extra_workstream_names is not None:
        query["extra_workstream_names"] = extra_workstream_names
    seams = facade()
    if seams.query_decisions is query_decisions and seams.summarize_trail is summarize_trail:
        decisions, summary = _payload_on_one_snapshot(query, clamped)
    else:
        decisions, summary = seams.query_decisions(limit=clamped, **query), seams.summarize_trail(**query)
    return {"decisions": decisions, "summary": summary, "filters": filters}


def _evidence_mode(ev: Mapping[str, Any]) -> Optional[str]:
    raw = ev["mode"] if "mode" in ev else ev.get("kind")
    mode = raw.strip().lower() if isinstance(raw, str) else ""
    return mode if mode in WORKSTREAM_MODES else None


def workstream_modes_from_trail(workstreams: Iterable[str], *, db_path: Optional[Path] = None,
                                conn: Optional[sqlite3.Connection] = None) -> dict[str, dict[str, Any]]:
    """``{workstream: {mode, read_only}}`` from each workstream's newest valid ``start_workstream`` row.

    Strictly read-only: an absent, non-regular or unreadable `trail.db` yields ``{}`` and is never
    created or migrated. The row's evidence ``mode`` (historical rows: ``kind``) must be a known
    Workstream Mode, else the row is skipped; a present ``mode`` never falls back to ``kind``. A borrowed ``conn``
    is read as is (never closed) and its ``sqlite3.Error`` propagates.
    """
    wanted = sorted({str(t) for t in workstreams if t})
    rows = read_rows_ro(
        resolve_db_path(db_path),
        "SELECT {ws} AS workstream, evidence_json FROM decisions WHERE decision = 'start_workstream' "
        f"AND {{ws}} IN ({','.join('?' for _ in wanted)}) ORDER BY ts DESC, rowid DESC",
        wanted, conn,
    ) if wanted else None
    modes: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        workstream = str(row["workstream"])
        if workstream in modes:
            continue
        try:
            ev = json.loads(row["evidence_json"] or "{}")
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        mode = _evidence_mode(ev)
        if mode is not None:
            modes[workstream] = {"mode": mode, "read_only": bool(ev.get("read_only")) or mode == "investigate"}
    return modes


def workstream_repos_from_trail(
    workstreams: Iterable[str], *, db_path: Optional[Path] = None, fail_closed: bool = False,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, str]:
    """``{workstream: repo_slug}`` from each workstream's newest ``start_workstream`` row with a public, non-empty slug.

    Strictly read-only: an absent or unreadable `trail.db` yields ``{}``; barrier-tainted (or already redacted)
    slugs are skipped, or with ``fail_closed`` a tainted newest non-empty slug maps to ``HOLDOUT_REDACTED`` so no
    older row stands in for it.
    """
    wanted = wanted_workstreams(workstreams)
    if not wanted:
        return {}
    return _newest_repo_slugs(read_rows_ro(resolve_db_path(db_path), _start_repos_sql(wanted), wanted, conn),
                             fail_closed)


def workstream_repos_on_conn(
    conn: sqlite3.Connection, workstreams: Iterable[str], *, fail_closed: bool = False, any_decision: bool = False
) -> dict[str, str]:
    """`workstream_repos_from_trail` on an open read-only ``conn`` holding a ``decisions`` table; ``sqlite3.Error``
    (a missing column, a corrupt page) propagates instead of reading as ``{}``, even for no ``workstreams``.
    ``any_decision`` falls back to the newest slug of any decision when no ``start_workstream`` row has one."""
    wanted = wanted_workstreams(workstreams)
    sql = (_any_repos_sql if any_decision else _start_repos_sql)(wanted).format(ws=workstream_column(conn, "decisions"))
    return _newest_repo_slugs(conn.execute(sql, wanted).fetchall(), fail_closed)


def _any_repos_sql(wanted: list[str]) -> str:
    return ("SELECT {ws} AS workstream, repo_slug FROM decisions "
            f"WHERE {{ws}} IN ({','.join('?' for _ in wanted)}) "
            "ORDER BY decision = 'start_workstream' DESC, ts DESC, rowid DESC")


def _start_repos_sql(wanted: list[str]) -> str:
    return ("SELECT {ws} AS workstream, repo_slug FROM decisions WHERE decision = 'start_workstream' "
            f"AND {{ws}} IN ({','.join('?' for _ in wanted)}) ORDER BY ts DESC, rowid DESC")


def _newest_repo_slugs(rows: Optional[Iterable[Any]], fail_closed: bool) -> dict[str, str]:
    repos: dict[str, str] = {}
    for row in rows or []:
        workstream, slug = str(row["workstream"]), str(row["repo_slug"] or "").strip()
        if workstream in repos or not slug:
            continue
        if slug != HOLDOUT_REDACTED and not contains_holdout_reference(slug):
            repos[workstream] = slug
        elif fail_closed:
            repos[workstream] = HOLDOUT_REDACTED
    return repos


# Every panel / design / publish / merge decision the workstream summary reads: the exact `spawn_verify` /
# `verify_panel_consensus` / `countersign_rejection` names, merged `land_change` (or historical read-only `merge_pr`)
# rows, published `publish_change` (or historical `publish_pr`) rows, plus a case-insensitive ``design`` superset of
# the design approval / revision names (consumers re-filter).
# ``{ws}`` is the `decisions` Workstream column (`workstream_column`, so a pre-v4 store reads as is).
_GOVERNING_SQL = (
    "SELECT * FROM decisions WHERE {ws} IN ({workstreams}) "
    "AND (decision IN ('spawn_verify', 'verify_panel_consensus', 'countersign_rejection') "
    "OR (decision IN ('land_change', 'merge_pr') AND result = 'merged') "
    "OR (decision IN ('publish_change', 'publish_pr') AND result = 'published') "
    "OR decision LIKE '%design%') ORDER BY ts DESC, rowid DESC"
)
_GOVERNING_CHUNK = 500  # workstreams per statement, well under SQLite's bound-variable limit


def _governing_rows(conn: sqlite3.Connection, workstreams: list[str]) -> list[dict[str, Any]]:
    """Enriched governing rows of ``workstreams`` (chunked ``IN``, newest first per workstream) in one read
    transaction, so the rows and their supersession map come from one committed WAL revision."""
    with read_trail_snapshot(conn):
        col = workstream_column(conn, "decisions")
        rows: list[sqlite3.Row] = []
        for start in range(0, len(workstreams), _GOVERNING_CHUNK):
            chunk = workstreams[start:start + _GOVERNING_CHUNK]
            sql = _GOVERNING_SQL.format(ws=col, workstreams=",".join("?" for _ in chunk))
            rows += conn.execute(sql, chunk).fetchall()
        return enrich(conn, rows)


def governing_decisions_from_trail(
    workstreams: Iterable[str], *, db_path: Optional[Path] = None, conn: Optional[sqlite3.Connection] = None
) -> dict[str, Optional[list[dict[str, Any]]]]:
    """``{workstream: rows}``: every panel, design, ``countersign_rejection`` and merged ``land_change`` decision of
    each workstream, newest first, never windowed.

    Rows are enriched like `query_decisions`, so supersession counts any later row whatever its decision.
    One read-only connection and read transaction for all workstreams: an absent `trail.db` yields ``[]`` per
    workstream and is never created (or migrated); an unreadable, non-regular or corrupt one yields ``None`` per
    workstream (trail unknown). A borrowed ``conn`` is read as is (never closed; its ``sqlite3.Error`` propagates).
    """
    wanted = wanted_workstreams(workstreams)
    if not wanted:
        return {}
    out: dict[str, Optional[list[dict[str, Any]]]] = {t: [] for t in wanted}
    if conn is not None:
        return _governing_by_workstream(out, _governing_rows(conn, wanted))
    try:
        path = resolve_db_path(db_path)
        if not trail_db_exists(path):
            return out
        with closing(query_trail_ro(path)) as conn:
            items = _governing_rows(conn, wanted)
    except (sqlite3.Error, OSError):
        return dict.fromkeys(wanted)
    return _governing_by_workstream(out, items)


def _governing_by_workstream(out: dict[str, Optional[list[dict[str, Any]]]], items: list[dict[str, Any]]
                             ) -> dict[str, Optional[list[dict[str, Any]]]]:
    for item in items:
        rows = out.get(item["workstream"])
        if rows is not None:
            rows.append(item)
    return out


def mechanical_verify_from_trail(
    workstreams: Iterable[str], *, db_path: Optional[Path] = None, conn: Optional[sqlite3.Connection] = None,
    keep: Optional[Callable[[str, Mapping[str, Any], Any], bool]] = None,
) -> dict[str, list[dict[str, Any]]]:
    """``{workstream: [gate summary, ...]}``: the newest active Mechanical Verification receipt per repository and target
    (``keep``: instead each active one ``keep(workstream, evidence, ts)`` admits, oldest first by ``ts`` then trail
    order, each with its own earned fast path; no other receipt is summarized).

    Same-number PRs (or same-name branches) in distinct repositories keep separate receipts and fast-path
    spawns, keyed by the canonical ``owner-repo`` slug (``repo_slug`` on each summary).

    Summaries are path-free and strictly typed (statuses, counts and booleans; no files, errors or scenario
    names) and `scrub_public`-cleaned; barrier-tainted workstreams are omitted and tainted values redacted.
    Strictly read-only (``mode=ro``): an absent or unreadable `trail.db` yields ``{}`` and is never created.
    """
    path = resolve_db_path(db_path)
    wanted, rows = active_receipt_rows(workstreams, path, conn)
    if not wanted or not rows:
        return {} if not wanted or rows is None else {t: [] for t in wanted}
    spawns = _fast_path_spawns(path, wanted, conn)
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in wanted}
    seen: set[GateKey] = set()
    for row in rows:
        workstream = str(row_workstream(row))
        if workstream not in out:
            continue
        # Dedupe before scrubbing; `seen` grows only on acceptance, so a newer rejected receipt falls through.
        repo = repo_key(row["repo_slug"])
        ev = row_to_dict(row)["evidence"]
        if (workstream, repo, gate_target(ev)) in seen if keep is None else not keep(workstream, ev, row["ts"]):
            continue
        gate = public_gate(row, ev)
        if gate is None:
            continue
        key = (workstream, repo, gate[0])
        seen.add(key)
        if _earned_fast_path(gate[1], spawns.get(key)):
            gate[1]["blackbox_mode"] = BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY
        out[workstream].append(gate[1])
    return out if keep is None else {t: v[::-1] for t, v in out.items()}


def _fast_path_spawns(path: Path, workstreams: list[str],
                      conn: Optional[sqlite3.Connection] = None) -> dict[GateKey, dict[str, Any]]:
    """``{(workstream, repo_key, target): newest active spawn_verify}`` (``ts``, ``blackbox_mode``, ``head_sha``, id)."""
    rows = read_rows_ro(
        path,
        ACTIVE_DV_SQL.format(decisions="?", where=f"AND d.{{ws}} IN ({','.join('?' for _ in workstreams)})"),
        ["spawn_verify", *workstreams], conn,
    )
    out: dict[GateKey, dict[str, Any]] = {}
    for row in rows or []:
        ev = row_to_dict(row)["evidence"]
        pr, branch = ev.get("pr_number"), ev.get("branch")
        mode = "pr" if type(pr) is int and pr > 0 else "local" if isinstance(branch, str) and branch.strip() else None
        target = gate_target({**ev, "target_mode": mode})
        key = (str(row_workstream(row)), repo_key(row["repo_slug"]), target) if target is not None else None
        if key is None or key in out:
            continue
        out[key] = {"ts": str(row["ts"]), "blackbox_mode": ev.get("blackbox_mode"), "head_sha": ev.get("head_sha"),
                    "mechanical_verify_decision_id": canonical_or_legacy(
                        ev, "mechanical_verify_decision_id", "phase_3a_decision_id")}
    return out


def _earned_fast_path(gate: Mapping[str, Any], spawn: Optional[Mapping[str, Any]]) -> bool:
    """A passing receipt whose newest ``spawn_verify`` ran Mechanical Checks only and is pinned to
    it: by the receipt's decision id, or by the same full head SHA at or after the receipt. An unpinned
    spawn (no id and a missing, empty or partial SHA) is never a fast path (fail closed)."""
    if gate["status"] != "pass" or spawn is None or spawn["blackbox_mode"] not in BEHAVIOR_CHECK_MODES_MECHANICAL_ONLY:
        return False
    if spawn["mechanical_verify_decision_id"] is not None:
        return bool(spawn["mechanical_verify_decision_id"] == gate["decision_id"])
    sha = spawn["head_sha"]
    return is_full_sha(sha) and str(sha).lower() == gate["head_sha"] and spawn["ts"] >= gate["ts"]


def receipt_history_from_trail(workstreams: Iterable[str], *, conn: Optional[sqlite3.Connection],
                               keep: Callable[[str, Mapping[str, Any], Any], bool]) -> dict[str, list[dict[str, Any]]]:
    """Active public receipts `keep(ws, ev, ts)` admits on lent ``conn``, oldest first (read-only)."""
    has = conn is not None and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()
    return mechanical_verify_from_trail(workstreams, conn=conn, keep=keep) if has else {}
