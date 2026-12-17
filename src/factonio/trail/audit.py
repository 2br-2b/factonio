"""`trail --audit`: deterministic, read-only pre-handoff evidence audit over active decisions.

Also the read-only `trail.db` Change readers below `decisions`: merged / published Changes and Mechanical
Verification receipt lookups (`decisions` re-exports them)."""

from __future__ import annotations

import bisect
import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Mapping
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional, Sequence, Union

from ..foundation.validators import (
    OWNER_REPO_RE,
    parse_forge_repo_spec,
    require_clean_str,
    validate_default_branch,
    validate_full_sha,
    validate_pr_number,
    validate_repo_path,
    validate_unit_slug,
)
from ..foundation.vocabulary import (
    ARTIFACT_KEYS as ARTIFACT_KEYS,
    AUDIT_FINDING_KINDS,
    CLOSE_CHANGE_REASONS,
    MECHANICAL_VERIFY_DECISIONS,
    GATE_LOOSENING_TOKENS,
    canonical_or_legacy,
    contains_holdout_reference,
    norm_token_text,
)
from .store import (
    facade,
    filter_sql,
    query_trail_ro,
    read_trail_snapshot,
    resolve_db_path,
    resolve_repo_slug,
    row_to_dict,
    row_workstream,
    trail_db_exists,
    workstream_column,
)

_HIGH_STAKES_PHASES = frozenset({"verify", "escape", "retro", "merge", "publish"})
_OVERRIDE_DECISION_TOKENS = ("override", "countersign")
_ESCALATION_RESULTS = frozenset(
    {"blocked", "escalated", "needs_input", "reject", "inconclusive", "conflict", "proof_failed", "fail"}
)
_RESOLVING_RESULTS = frozenset({
    "pass", "merged", "resolved", "adopted", "continuous", "ready", "published", "superseded", "abandoned", "archived",
})
# A `fail` row (e.g. a blocking Mechanical Verification receipt) is closed only by a later row that passed, merged or published
# the exact same target in the same workstream and repo: never by an unrelated PR or branch logged in the workstream.
_FAIL_RESOLVING_RESULTS = frozenset({"pass", "merged", "published"})
# Dispatch rows only *describe* work (a card title may be "fix the gate_loosening detector"), and
# rejection/refusal rows quote the defect they blocked; neither enacts a loosening, so their prose is
# not scanned. They are flagged only when evidence carries a truthy override key. A failing or pending
# Mechanical Verification `mechanical_verify` receipt *blocked* the PR (possibly for gate_loosening), so it is one too.
_NON_ENACTING_DECISIONS = frozenset({"start", "spawn_design", "spawn_implement", "spawn_build", "spawn_verify"})
# `evidence.decision_kind` of a `POST /v2/trail/decisions` note / correction: it records, never enacts. Honoured only
# when the stored decision code is that same kind, so a mislabelled override row is still audited.
_NON_ENACTING_KINDS = frozenset({"note", "correction"})
_BASE_KEYS = ("ts", "workstream", "repo_slug", "phase", "card_id", "actor", "decision", "result")


class _Resolver(NamedTuple):
    ts: Any
    seq: Any
    scope: tuple[str, Optional[str]]
    pr_number: Optional[int]
    repo_slug: str
    result: str
    target: Optional[tuple[str, Any]]
    base_branch: Optional[str]
    archived_cards: frozenset[str]
    archived_prs: frozenset[int]


_ResolverIndex = dict[str, list[_Resolver]]  # audit workstream -> its active resolvers in (ts, seq) order


class _OrderedResolvers(list[_Resolver]):
    """One workstream's resolvers whose ``ts`` are all ``str`` or all real numbers (``kind``): SQLite's ``ORDER BY
    ts, rowid`` is then also Python's ``(ts, seq)`` order, so the later rows are one bisected suffix."""
    kind: Optional[str] = None


def _ts_kind(ts: Any) -> Optional[str]:
    return "str" if type(ts) is str else "num" if type(ts) in (int, float) and ts == ts else None


def _ordered(resolvers: list[_Resolver]) -> list[_Resolver]:
    out = _OrderedResolvers(resolvers)
    kinds = {_ts_kind(r.ts) for r in resolvers}
    out.kind = kinds.pop() if len(kinds) == 1 else None
    return out


def phase_family(phase: Any) -> str:
    """``verify-diff`` / ``verify:blackbox`` / ``verify_panel`` all belong to ``verify``."""
    text = str(phase or "").strip().lower()
    return text if text.isalpha() else re.split(r"[-:_./ ]", text, maxsplit=1)[0]


_NORM_LOOSENING_TOKENS = tuple((token, norm_token_text(token)) for token in GATE_LOOSENING_TOKENS)
# `norm_token_text(text)` lowercases and turns each maximal ``[\s-]+`` run into ``_``, so a normalized token
# (letter words joined by single ``_``) occurs in it exactly when its words occur in ``text.lower()`` joined by a
# literal ``_`` or one separator run: one search over the lowercased text, without rewriting it.
_LOOSENING_RES = tuple(
    (token, re.compile(r"(?:_|[\s\-]+)".join(map(re.escape, norm.split("_"))))) for token, norm in _NORM_LOOSENING_TOKENS
)
# One word every match of each token contains (its longest): a text without any of them matches no token.
_LOOSENING_ANCHORS = tuple(sorted({max(norm.split("_"), key=len) for _, norm in _NORM_LOOSENING_TOKENS}))
_ANCHOR_RE = re.compile("|".join(map(re.escape, _LOOSENING_ANCHORS)))
_LOOSENING_NORMS = frozenset(norm for _, norm in _NORM_LOOSENING_TOKENS)
# Matches wherever any `_LOOSENING_RES` pattern does.
_ANY_LOOSENING_RE = re.compile("|".join(pattern.pattern for _, pattern in _LOOSENING_RES))


def _is_nullish(value: Any) -> bool:
    return value is None or (isinstance(value, (str, list, dict, tuple)) and len(value) == 0)


def _is_non_enacting(decision: str, result: str) -> bool:
    return (
        decision in _NON_ENACTING_DECISIONS
        or result == "refused"
        or (decision == "verify_panel_consensus" and result == "reject")
        or (decision in MECHANICAL_VERIFY_DECISIONS and result in ("fail", "pending"))
    )


def _truthy_flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "none", "null")
    return bool(value)


def _override_keys(evidence: Mapping[str, Any]) -> list[str]:
    """Gate-loosening tokens named by a truthy top-level evidence *key* (an explicit override)."""
    keys = set()
    for k, v in evidence.items():
        norm = norm_token_text(str(k))
        if norm in _LOOSENING_NORMS and norm not in keys and _truthy_flag(v):
            keys.add(norm)
    return [t for t, norm in _NORM_LOOSENING_TOKENS if norm in keys]


def _evidence_pr_number(evidence: Any) -> Optional[int]:
    """Positive numbered ``change_id`` / ``pr_number`` from ``evidence`` or ``evidence["gate"]``; ``None`` otherwise."""
    if not isinstance(evidence, Mapping):
        return None
    raw_gate = evidence.get("gate")
    gate: Mapping[str, Any] = raw_gate if isinstance(raw_gate, Mapping) else {}
    for value in (evidence.get("change_id"), evidence.get("pr_number"), gate.get("change_id"), gate.get("pr_number")):
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, str):
            # Evidence is arbitrary logged JSON: accept only short ASCII decimals so
            # Unicode digits ('²') or overlong strings can never raise inside int().
            text = value.strip()
            if not (text.isascii() and text.isdigit() and len(text) <= 18):
                continue
            try:
                number = int(text)
            except ValueError:
                continue
            if number > 0:
                return number
    return None


_ARCHIVING_RESULTS: Mapping[str, tuple[str, ...]] = {
    "archive_workstream": ("archived",),
    "close_change": CLOSE_CHANGE_REASONS,
    "close_pr": CLOSE_CHANGE_REASONS,  # historical read-only pre-rename name
}
# A partial-archive ``error`` / ``refused`` row resolves only the cards it lists as durably archived, never its PRs.
_PARTIAL_ARCHIVE_RESULTS = ("error", "refused")


def _archived_scope(decision: Any, result: Any, evidence: Any) -> tuple[frozenset[str], frozenset[int]]:
    """Cards / numbered Changes an ``archive_workstream`` / ``close_change`` row explicitly lists in its evidence.

    A successful row covers its listed cards and PRs; a partial-archive ``error`` / ``refused`` row only its
    listed cards.
    """
    decision_s, result_l = str(decision or "").strip(), str(result or "").strip().lower()
    partial = decision_s in _ARCHIVING_RESULTS and result_l in _PARTIAL_ARCHIVE_RESULTS
    if not (partial or result_l in _ARCHIVING_RESULTS.get(decision_s, ())) or not isinstance(evidence, Mapping):
        return frozenset(), frozenset()
    cards, prs = evidence.get("archived_card_ids"), canonical_or_legacy(evidence, "change_ids", "pr_numbers")
    return (
        frozenset(c for c in cards if isinstance(c, str) and c.strip()) if isinstance(cards, list) else frozenset(),
        frozenset(
            n for n in prs if isinstance(n, int) and not isinstance(n, bool) and n > 0
        ) if isinstance(prs, list) and not partial else frozenset(),
    )


def _target_identity(evidence: Any) -> Optional[tuple[str, Any]]:
    """Exact target of a row: ``("pr", n)`` for a non-bool positive int ``change_id`` / ``pr_number``, else
    ``("branch", name)`` for a ``branch`` (or a local branch ``change_id``)."""
    if not isinstance(evidence, Mapping):
        return None
    for key in ("change_id", "pr_number"):
        number = evidence.get(key)
        if type(number) is int and number > 0:
            return ("pr", number)
    branch = evidence.get("branch")
    if not (isinstance(branch, str) and branch.strip()):
        branch = evidence.get("change_id")
    if isinstance(branch, str) and branch.strip():
        return ("branch", branch)
    return None


def _base_branch(evidence: Any) -> Optional[str]:
    value = evidence.get("base_branch") if isinstance(evidence, Mapping) else None
    return value if isinstance(value, str) and value.strip() else None


def _resolver(raw: sqlite3.Row, row: Optional[dict[str, Any]] = None) -> _Resolver:
    evidence = (row_to_dict(raw) if row is None else row)["evidence"]
    cards, prs = _archived_scope(raw["decision"], raw["result"], evidence)
    return _Resolver(
        raw["ts"], raw["_seq"], _audit_scope(raw), _evidence_pr_number(evidence), str(raw["repo_slug"] or ""),
        str(raw["result"] or "").strip().lower(), _target_identity(evidence), _base_branch(evidence), cards, prs,
    )


def _audit_scope(row: Any) -> tuple[str, Optional[str]]:
    """``(workstream, card_id)``; a row without a card is scoped to its whole workstream (``card_id=None``)."""
    return (str(row_workstream(row) or ""), str(row["card_id"] or "") or None)


def _empty_audit(filters: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "clean": True,
        "inspected": 0,
        "active_inspected": 0,
        "counts": {kind: 0 for kind in AUDIT_FINDING_KINDS},
        "findings": [],
        "filters": filters,
    }


# A finding's row head, built only when a finding is (most rows have none).
_Head = Callable[[], dict[str, Any]]


def _row_head(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"decision_id": row["id"], **{k: row[k] for k in _BASE_KEYS}}


def _finding(kind: str, head: _Head, message: str, **extra: Any) -> dict[str, Any]:
    return {"kind": kind, **head(), "message": message, **extra}


def _missing_evidence_finding(
    row: dict[str, Any], evidence: Mapping[str, Any], head: _Head
) -> Optional[dict[str, Any]]:
    gaps = []
    if not str(row["why"] or "").strip():
        gaps.append("blank why")
    if not evidence or all(_is_nullish(v) for v in evidence.values()):
        gaps.append("empty evidence")
    if not gaps:
        return None
    return _finding("missing_evidence", head, "Decision has " + " and ".join(gaps) + ".", gaps=gaps)


def _weak_evidence_finding(
    decision_l: str, family: str, evidence: Mapping[str, Any], head: _Head
) -> Optional[dict[str, Any]]:
    override = any(tok in decision_l for tok in _OVERRIDE_DECISION_TOKENS)
    if not (family in _HIGH_STAKES_PHASES or override):
        return None
    if any(not _is_nullish(evidence.get(k)) for k in ARTIFACT_KEYS):
        return None
    why_stakes = "override/countersign decision" if override else f"high-stakes phase '{family}'"
    return _finding(
        "weak_evidence",
        head,
        f"{why_stakes.capitalize()} cites no verifiable artifact "
        f"(expected one of: {', '.join(ARTIFACT_KEYS)}).",
    )


def _same_target(row: dict[str, Any], evidence: Any, r: _Resolver) -> bool:
    """Whether ``r`` resolves exactly the ``fail`` row's target (same repo, PR or branch + base branch)."""
    if r.result not in _FAIL_RESOLVING_RESULTS or r.repo_slug != str(row["repo_slug"] or ""):
        return False
    target = _target_identity(evidence)
    if target is None:
        # No target to match: only a later row on the very same card closes it.
        card = _audit_scope(row)[1]
        return card is not None and r.scope[1] == card
    if r.target != target:
        return False
    if target[0] == "pr":
        return True
    base = _base_branch(evidence)
    return base is None or r.base_branch is None or r.base_branch == base


def _scope_resolves(row: dict[str, Any], evidence: Any, r: _Resolver) -> bool:
    scope = _audit_scope(row)
    if r.result in _PARTIAL_ARCHIVE_RESULTS:
        return scope[1] is not None and scope[1] in r.archived_cards
    pr_number = _evidence_pr_number(evidence)
    return (
        scope[1] is None
        or r.scope[1] == scope[1]
        or scope[1] in r.archived_cards
        # A PR outlives its cards: a later merge/rebase card resolving (or an archive listing) the same PR closes it.
        or (pr_number is not None and (r.pr_number == pr_number or pr_number in r.archived_prs))
    )


def _escalation_closed(raw: sqlite3.Row, row: dict[str, Any], evidence: Any, resolvers: _ResolverIndex) -> bool:
    matches = _same_target if str(row["result"] or "").strip().lower() == "fail" else _scope_resolves
    candidates: Sequence[_Resolver] = resolvers.get(_audit_scope(row)[0], ())
    after = (raw["ts"], raw["_seq"])
    kind = getattr(candidates, "kind", None)
    if kind is not None and kind == _ts_kind(after[0]) and type(after[1]) is int:
        # Only the suffix past `after` can pass `(r.ts, r.seq) > after`; same rows, same order, same calls.
        candidates = candidates[bisect.bisect_right(candidates, after, key=lambda r: (r.ts, r.seq)):]
    return any(
        (r.ts, r.seq) > after and matches(row, evidence, r)
        for r in candidates
    )


def _is_escalation(family: str, result_l: str) -> bool:
    """A row `_unclosed_escalation_finding` checks against later resolvers (an escape row or escalation result)."""
    return (family == "escape" or result_l in _ESCALATION_RESULTS) and result_l not in _RESOLVING_RESULTS


def _unclosed_escalation_finding(
    raw: sqlite3.Row,
    row: dict[str, Any],
    evidence: Any,
    family: str,
    result_l: str,
    resolvers: _ResolverIndex,
    head: _Head,
) -> Optional[dict[str, Any]]:
    if not _is_escalation(family, result_l):
        return None
    if _escalation_closed(raw, row, evidence, resolvers):
        return None
    scope = _audit_scope(row)
    what = "escape row" if family == "escape" else f"result '{result_l}'"
    return _finding(
        "unclosed_escalation",
        head,
        f"Unresolved {what}: no later {'/'.join(sorted(_RESOLVING_RESULTS))} row for "
        f"{'card ' + scope[1] if scope[1] else 'workstream ' + (scope[0] or '(none)')}.",
    )


def _receipt_gate_check_exempt(evidence: Mapping[str, Any], decision_l: str, result_l: str) -> bool:
    """A Mechanical Verification receipt's structured ``gate_loosening`` check result is not an override when it found no
    loosening, or when the receipt failed / is pending (it *blocked* the PR). A boolean or scalar value, or a
    passing receipt whose check reports anything but ``loosened: False``, is still audited as a loosening."""
    check = evidence.get("gate_loosening")
    return (
        decision_l.strip() in MECHANICAL_VERIFY_DECISIONS
        and isinstance(check, dict)
        and (check.get("loosened") is False or result_l in ("fail", "pending"))
    )


def _gate_loosening_tokens(row: dict[str, Any], evidence: Mapping[str, Any], decision_l: str, result_l: str,
                           raw_evidence: Optional[str] = None) -> list[str]:
    """``raw_evidence``: the lowercased `evidence_json` text ``evidence`` decodes from, only when it is ASCII without
    a ``\\u`` escape. Then every token match in the serialized evidence lies inside one JSON string (or the
    ``value`` wrapper key) whose letters, ``_``, ``-`` and spaces appear verbatim in it: no token matches when
    none of their anchor words occurs in ``decision`` / ``why`` / ``result`` or that text."""
    if _receipt_gate_check_exempt(evidence, decision_l, result_l):
        evidence = {k: v for k, v in evidence.items() if k != "gate_loosening"}
        # Only the exempt top-level key is removed. Repeated/nested spellings retain the conservative slow path;
        # its value stays in the prefilter so this cannot hide another token in the serialized asserted evidence.
        if raw_evidence is not None and raw_evidence.count('"gate_loosening"') == 1:
            raw_evidence = raw_evidence.replace('"gate_loosening"', '""')
    if _is_non_enacting(decision_l.strip(), result_l):
        return _override_keys(evidence)
    if raw_evidence is not None:
        text = f"{str(row['decision'] or '')} {str(row['why'] or '')} {str(row['result'] or '')}\n".lower() + raw_evidence
        if _ANCHOR_RE.search(text) is None or _ANY_LOOSENING_RE.search(text) is None:
            return []
    # False/None evidence values record that a gate was *not* loosened; leave them out.
    asserted = {k: v for k, v in evidence.items() if v is not None and v is not False}
    text = " ".join(
        [str(row["decision"] or ""), str(row["why"] or ""), str(row["result"] or ""),
         json.dumps(asserted, sort_keys=True, default=str)]
    )
    lowered = text.lower()
    if _ANY_LOOSENING_RE.search(lowered) is None:
        return []
    return [token for token, pattern in _LOOSENING_RES if pattern.search(lowered)]


def _gate_loosening_finding(
    raw: sqlite3.Row, row: dict[str, Any], evidence: Mapping[str, Any], decision_l: str, result_l: str,
    head: _Head,
) -> Optional[dict[str, Any]]:
    raw_json = raw["evidence_json"]
    raw_evidence = raw_json.lower() if type(raw_json) is str and raw_json.isascii() and "\\u" not in raw_json else None
    tokens = _gate_loosening_tokens(row, evidence, decision_l, result_l, raw_evidence)
    if not tokens:
        return None
    return _finding(
        "gate_loosening",
        head,
        f"Gate-loosening signal ({', '.join(tokens)}): confirm spec.md authorization and a countersign.",
        tokens=tokens,
    )


def is_non_enacting_kind(decision: Any, evidence: Any) -> bool:
    """A `note` / `correction` row of `POST /v2/trail/decisions`: its ``evidence.decision_kind`` names its own code."""
    kind = evidence.get("decision_kind") if isinstance(evidence, Mapping) else None
    return isinstance(kind, str) and kind in _NON_ENACTING_KINDS and str(decision or "").strip().lower() == kind


def _row_findings(raw: sqlite3.Row, resolvers: _ResolverIndex, row: Optional[dict[str, Any]] = None
                  ) -> list[dict[str, Any]]:
    """Every finding for one active row, in `AUDIT_FINDING_KINDS` check order (none for a non-enacting kind)."""
    row = row_to_dict(raw) if row is None else row
    evidence = row["evidence"]
    if is_non_enacting_kind(row["decision"], evidence):
        return []
    decision_l = str(row["decision"] or "").lower()
    result_l = str(row["result"] or "").strip().lower()
    family = phase_family(row["phase"])
    head = partial(_row_head, row)
    candidates = [
        _missing_evidence_finding(row, evidence, head),
        _weak_evidence_finding(decision_l, family, evidence, head),
        _unclosed_escalation_finding(raw, row, evidence, family, result_l, resolvers, head),
        _gate_loosening_finding(raw, row, evidence, decision_l, result_l, head),
    ]
    return [f for f in candidates if f is not None]


def audit_trail_evidence(
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    phase: Optional[str] = None,
    card_id: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Audit every matching active decision for evidence gaps before a human handoff.

    Strictly read-only: an absent `trail.db` yields a clean empty result and is not created; an
    existing path that is not a readable regular file (directory, dangling symlink) fails closed
    with ``ok=False, clean=False`` and an ``error``.
    Superseded rows are skipped (their correction is audited instead). Findings:

    - ``missing_evidence``: blank ``why`` or empty / all-null ``evidence``.
    - ``weak_evidence``: a ``verify`` / ``escape`` / ``retro`` / ``merge`` / ``publish`` row, or an override /
      countersign decision, whose evidence names no verifiable artifact (`ARTIFACT_KEYS`).
    - ``unclosed_escalation``: an ``escape`` row or an escalating ``result`` with no later active
      resolving row in the same scope (``(workstream, card_id)``, or the workstream when no card is set).
      A row whose evidence names a numbered ``change_id`` / ``pr_number`` (or its ``gate.`` form) is also closed by
      a later resolving row in the same workstream for the same Change, whichever card logged it. A later
      ``archive_workstream`` ``archived`` row in the same workstream also closes rows whose card is listed in
      its ``evidence.archived_card_ids`` or whose Change is listed in its ``evidence.change_ids``; a partial-archive
      ``archive_workstream`` / ``close_change`` ``error`` or ``refused`` row closes only rows whose card it lists. A ``fail`` row
      is closed only by a later ``pass`` / ``merged`` / ``published`` row in the same workstream and repo for the
      exact same target (integer ``change_id`` / ``pr_number``, or ``branch`` plus matching ``base_branch``); without a
      target, only by one on the same card.
    - ``gate_loosening``: a gate-loosening token in ``decision``/``why``/``result``/``evidence``.
      Non-enacting rows (``start`` / ``spawn_*`` dispatches, ``refused`` results, rejecting
      ``verify_panel_consensus``, failing / pending ``mechanical_verify`` receipts) are flagged only for a
      truthy override key in ``evidence``. A ``mechanical_verify`` receipt's structured ``gate_loosening``
      check object is exempt only when it reports ``loosened: False`` or the receipt failed / is pending.

    A ``note`` / ``correction`` row whose ``evidence.decision_kind`` equals its decision code (`is_non_enacting_kind`)
    yields no finding; legacy rows without that key are audited as above.

    Resolution rows are looked up across every phase, so ``--phase verify`` still sees a later
    ``merged`` row. Returns ``{ok, clean, inspected, active_inspected, counts, findings, filters}``.
    """
    filters = {
        "workstream": workstream or None,
        "repo": repo or None,
        "phase": phase or None,
        "card_id": card_id or None,
    }
    path = resolve_db_path(db_path)

    def _unreadable(reason: str) -> dict[str, Any]:
        return {**_empty_audit(filters), "ok": False, "clean": False, "error": f"trail.db unreadable: {reason}"}

    # Only genuine absence is clean-empty; an existing directory, dangling symlink, special file,
    # or stat failure must fail closed so a misconfigured store is never certified clean.
    try:
        os.lstat(path)
    except FileNotFoundError:
        return _empty_audit(filters)
    except OSError as exc:
        return _unreadable(f"{path}: {exc}")
    try:
        st = os.stat(path)
    except OSError as exc:
        return _unreadable(f"{path}: {exc}")
    if not stat.S_ISREG(st.st_mode):
        return _unreadable(f"{path} is not a regular file")
    seams = facade()
    try:
        with closing(seams._open_trail_ro(path)) as conn:
            conn.execute(f"PRAGMA busy_timeout={seams._BUSY_TIMEOUT_MS}")
            return audit_trail_on_conn(conn, workstream=workstream, repo=repo, phase=phase, card_id=card_id)
    except (sqlite3.Error, OSError) as exc:
        return _unreadable(str(exc))


_RESOLVER_WHERE = (
    f" WHERE lower(trim(result)) IN ({', '.join('?' for _ in _RESOLVING_RESULTS)})"
    f" OR (trim(decision) IN ({', '.join('?' for _ in _ARCHIVING_RESULTS)})"
    f" AND lower(trim(result)) IN ({', '.join('?' for _ in _PARTIAL_ARCHIVE_RESULTS)}))"
)
_RESOLVER_PARAMS = (*sorted(_RESOLVING_RESULTS), *sorted(_ARCHIVING_RESULTS), *_PARTIAL_ARCHIVE_RESULTS)


def _active_resolvers(conn: sqlite3.Connection, superseded: set[Any],
                      built: Optional[list[_Resolver]] = None) -> _ResolverIndex:
    """Active resolving rows grouped by audit workstream (``r.scope[0]``), each list in ``(ts, seq)`` order.

    ``built``: those rows' resolvers, already in ``(ts, seq)`` order (read in the caller's snapshot)."""
    index: _ResolverIndex = {}
    if built is not None:
        for r in built:
            index.setdefault(r.scope[0], []).append(r)
        return {ws: _ordered(rs) for ws, rs in index.items()}
    for raw in conn.execute(f"SELECT rowid AS _seq, * FROM decisions{_RESOLVER_WHERE} ORDER BY ts ASC, rowid ASC",
                            _RESOLVER_PARAMS).fetchall():
        if raw["id"] not in superseded:
            r = _resolver(raw)
            index.setdefault(r.scope[0], []).append(r)
    return {ws: _ordered(rs) for ws, rs in index.items()}


def _streamed_findings(conn: sqlite3.Connection, superseded: set[Any], active: list[sqlite3.Row],
                       picked: set[int]) -> list[dict[str, Any]]:
    """Every finding of the unfiltered audit's ``active`` rows (which include every resolving row, ``picked`` by
    rowid) in one streaming pass: each row is decoded once and only what outlives it is kept — its resolver, its
    findings, or the row itself when its escalation needs the complete resolver index."""
    built: list[_Resolver] = []
    slots: list[Any] = []  # per row with findings, in row order: its findings, or `(raw, row)` until resolved
    for raw in active:
        row = row_to_dict(raw)
        if raw["_seq"] in picked:
            built.append(_resolver(raw, row))
        if _is_escalation(phase_family(row["phase"]), str(row["result"] or "").strip().lower()):
            slots.append((raw, row))
        elif found := _row_findings(raw, {}, row):  # not an escalation: the resolvers are never consulted
            slots.append(found)
    resolvers = _active_resolvers(conn, superseded, built)
    findings: list[dict[str, Any]] = []
    for slot in slots:
        findings.extend(_row_findings(slot[0], resolvers, slot[1]) if type(slot) is tuple else slot)
    return findings


def audit_trail_on_conn(
    conn: sqlite3.Connection,
    *,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    phase: Optional[str] = None,
    card_id: Optional[str] = None,
) -> dict[str, Any]:
    """`audit_trail_evidence` over the caller's open read-only ``conn``: its rows, supersession set and resolvers
    are read inside one `read_trail_snapshot` (joining the caller's snapshot when one is already open).

    Raises ``sqlite3.Error`` on an unreadable store; the path-validating wrapper maps it to ``ok=False``.
    """
    filters = {
        "workstream": workstream or None,
        "repo": repo or None,
        "phase": phase or None,
        "card_id": card_id or None,
    }
    with read_trail_snapshot(conn):
        where_sql, params = filter_sql(workstream=workstream, repo=repo, phase=phase, card_id=card_id, since=None,
                                       workstream_col=workstream_column(conn, "decisions"))
        rows = conn.execute(
            f"SELECT rowid AS _seq, * FROM decisions{where_sql} ORDER BY ts ASC, rowid ASC", params
        ).fetchall()
        superseded = {
            r[0] for r in conn.execute("SELECT supersedes_id FROM decisions WHERE supersedes_id IS NOT NULL")
        }
        picked = None if where_sql else {
            seq for (seq,) in conn.execute(f"SELECT rowid FROM decisions{_RESOLVER_WHERE}", _RESOLVER_PARAMS)}
        resolvers = _active_resolvers(conn, superseded) if picked is None else None

    active = [raw for raw in rows if raw["id"] not in superseded]
    findings: list[dict[str, Any]] = []
    if resolvers is not None:
        for raw in active:
            findings.extend(_row_findings(raw, resolvers))
    else:
        findings = _streamed_findings(conn, superseded, active, picked or set())

    counts = {kind: sum(1 for f in findings if f["kind"] == kind) for kind in AUDIT_FINDING_KINDS}
    return {
        "ok": True,
        "clean": not findings,
        "inspected": len(rows),
        "active_inspected": len(active),
        "counts": counts,
        "findings": findings,
        "filters": filters,
    }


# Change numbers are bounded to 18 digits so ``int()`` never hits the 4300-digit conversion limit; the URL is the
# forge's own (GitHub ``/pull/<n>`` or GitLab ``/-/merge_requests/<n>``, nested group paths included).
_REPO_PATH_RE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
_PR_URL_RE = re.compile(
    r"\Ahttps://[a-z0-9.:-]+/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+?)/(?:pull|-/merge_requests)/([0-9]{1,18})(?![0-9])"
)
_MERGED_PRS_SQL = (
    "SELECT d.{ws} AS workstream, d.ts, d.decision, d.repo_slug, d.evidence_json FROM decisions d "
    "WHERE d.decision IN ('land_change', 'merge_pr') AND d.result = 'merged' "
    "AND NOT EXISTS (SELECT 1 FROM decisions s WHERE s.supersedes_id = d.id) "
    "ORDER BY d.ts DESC, d.rowid DESC"
)


def wanted_workstreams(workstreams: Iterable[Any]) -> list[str]:
    return sorted({t for t in workstreams if isinstance(t, str) and t})


def read_rows_ro(path: Path, sql: str, params: list[Any],
                  conn: Optional[sqlite3.Connection] = None) -> Optional[list[sqlite3.Row]]:
    """Rows from a read-only `trail.db` (never created or migrated), or ``None`` when absent/unreadable.

    ``sql`` spells the `decisions` Workstream column ``{ws}`` (`workstream_column`, so a pre-v4 store reads as is).
    A borrowed ``conn`` (the caller's open `trail.db` and read snapshot) is read instead: never closed, and its
    ``sqlite3.Error`` propagates so the caller fails closed."""
    if conn is not None:
        return list(conn.execute(sql.format(ws=workstream_column(conn, "decisions")), params).fetchall())
    if not path.is_file():
        return None
    try:
        with closing(facade()._open_trail_ro(path)) as conn:
            return conn.execute(sql.format(ws=workstream_column(conn, "decisions")), params).fetchall()
    except (sqlite3.Error, OSError):
        return None


def _canonical_repo(raw_slug: str, url: Any, number: int, aliases: Mapping[str, str]) -> Optional[str]:
    """Repository path for a ``land_change`` row: registry alias, else an ``owner/repo`` slug, else the change URL."""
    candidate: Optional[str] = None
    if raw_slug.lower() in aliases:
        candidate = aliases[raw_slug.lower()]
    elif OWNER_REPO_RE.match(raw_slug):
        candidate = raw_slug
    elif isinstance(url, str):
        m = _PR_URL_RE.search(url)
        if m and int(m.group(2)) == number:
            candidate = aliases.get(m.group(1).lower(), m.group(1))
    if candidate is None or contains_holdout_reference(candidate) or not _REPO_PATH_RE.fullmatch(candidate):
        return None
    return candidate


def _landed_local_branch(ev: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """``{"repo", "number": None, "change_id", "head_sha", "base_branch"}`` of a merged local branch Change: its
    repository path, branch, exact landed head and destination; ``None`` unless every field is valid."""
    try:
        branch = validate_default_branch(ev.get("change_id"))
        base = validate_default_branch(ev.get("base_branch"))
        head = validate_full_sha(ev.get("head_sha")).lower()
        repo = validate_repo_path(ev.get("repo"))
    except (TypeError, ValueError):
        return None
    return {"repo": repo, "number": None, "change_id": branch, "head_sha": head, "base_branch": base}


def extract_merged_pr(row: Union[sqlite3.Row, Mapping[str, Any]], repo_aliases: Mapping[str, str]) -> Optional[dict[str, Any]]:
    """``{"repo": path | None, "number": int}`` from one merged numbered ``land_change`` row, or a merged local
    branch Change (`_landed_local_branch`, ``number`` ``None``); ``None`` when malformed.

    A historical read-only ``merge_pr`` row (pre-rename) settles only a positive integer ``change_id`` /
    ``pr_number``, never a local branch."""
    try:
        ev = json.loads(row["evidence_json"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(ev, dict):
        return None
    historical = "decision" in row.keys() and row["decision"] == "merge_pr"
    number = canonical_or_legacy(ev, "change_id", "pr_number") if historical else ev.get("change_id")
    if isinstance(number, str) and not historical:
        return _landed_local_branch(ev)
    if type(number) is not int or number < 1:
        return None
    raw_slug = str(row["repo_slug"] or "").strip()
    return {"repo": _canonical_repo(raw_slug, ev.get("url"), number, repo_aliases), "number": number}


def _card_pr_aliases(
    card_prs: Iterable[tuple[str, int]], repo_aliases: Mapping[str, str]
) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
    """``(canonical, alias)`` lowercase ``(repo, number)`` keys for the PRs on one workstream's cards."""
    canonical: set[tuple[str, int]] = set()
    alias: set[tuple[str, int]] = set()
    for item in card_prs:
        repo, number = item if isinstance(item, tuple) and len(item) == 2 else (None, None)
        if not isinstance(repo, str) or not repo.strip() or type(number) is not int or number < 1:
            continue
        key = repo.strip().lower()
        canonical.add((key, number))
        alias.add((key, number))
        alias.update((a, number) for a, full in repo_aliases.items() if full.lower() == key)
        try:
            alias.add((parse_forge_repo_spec(repo.strip(), default_host=None)[1], number))
        except ValueError:
            pass
    return canonical, alias


def _merge_pr_matches(
    row_ws: str, raw_slug: str, entry: Mapping[str, Any], workstream: str,
    canonical: set[tuple[str, int]], alias: set[tuple[str, int]],
) -> bool:
    """A merged row belongs to ``workstream`` by its own ``workstream`` or by a PR present on the workstream's cards."""
    if row_ws == workstream:
        return True
    repo, number = entry["repo"], entry["number"]
    if repo is not None:
        return (repo.lower(), number) in canonical
    return bool(raw_slug) and (raw_slug.lower(), number) in alias


def _dedupe_merged(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per ``(repo, number)``; a repo-less entry is dropped when the same number has a repo. Landed local
    branches (``number`` ``None``) follow, one per ``(repo, change_id, head_sha, base_branch)``."""
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    local: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for e in entries:
        if e["number"] is None:
            local.setdefault((e["repo"].lower(), e["change_id"], e["head_sha"], e["base_branch"]), e)
        else:
            by_key.setdefault(((e["repo"] or "").lower(), e["number"]), e)
    numbered = {n for r, n in by_key if r}
    kept = [e for (r, n), e in by_key.items() if r or n not in numbered]
    return sorted(kept, key=lambda e: ((e["repo"] or "").lower(), e["number"])) + [local[k] for k in sorted(local)]


def merged_prs_from_trail(
    workstreams: Iterable[str],
    *,
    card_prs_by_workstream: Optional[Mapping[str, Iterable[tuple[str, int]]]] = None,
    repo_aliases: Optional[Mapping[str, str]] = None,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, list[dict[str, Any]]]:
    """``{workstream: [{"repo", "number", "ts"}, ...]}`` from non-superseded ``land_change`` rows with ``result =
    'merged'`` (``ts`` the newest such row's own), then the workstream's own landed local branches (``number``
    ``None``, see `_landed_local_branch`).

    A row matches a workstream by its ``workstream`` column or by ``(repo, change_id)`` against the PRs on that
    workstream's cards (``repo_aliases`` maps lowercase slugs / ``owner/repo`` to canonical ``owner/repo``).
    Strictly read-only: an absent or unreadable `trail.db` yields ``{}``. Barrier-tainted repos become ``None``.
    """
    wanted = wanted_workstreams(workstreams)
    if not wanted:
        return {}
    rows = read_rows_ro(resolve_db_path(db_path), _MERGED_PRS_SQL, [], conn)
    if rows is None:
        return {}
    aliases = {str(k).lower(): str(v) for k, v in (repo_aliases or {}).items()}
    by_card = card_prs_by_workstream or {}
    keys = {t: _card_pr_aliases(by_card.get(t) or (), aliases) for t in wanted}
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in wanted}
    for row in rows:
        entry = extract_merged_pr(row, aliases)
        if entry is None:
            continue
        row_ws, raw_slug = str(row["workstream"] or ""), str(row["repo_slug"] or "").strip()
        for t in wanted:
            if _merge_pr_matches(row_ws, raw_slug, entry, t, *keys[t]):
                out[t].append({**entry, "ts": row["ts"]})
    return {t: _dedupe_merged(v) for t, v in out.items()}


_PUBLISHED_CHANGES_SQL = (
    "SELECT d.{ws} AS workstream, d.decision, d.evidence_json FROM decisions d "
    "WHERE d.decision IN ('publish_change', 'publish_pr') AND d.result = 'published' "
    "AND NOT EXISTS (SELECT 1 FROM decisions s WHERE s.supersedes_id = d.id) "
    "ORDER BY d.ts DESC, d.rowid DESC"
)


def _published_entry(row: Union[sqlite3.Row, Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """``{"repo", "branch", "base_branch", "head_sha", "change_id", "url"}`` of one published ``publish_change`` (or
    historical ``publish_pr``) row; ``None`` unless the change id is a positive int and repo / branch / head are valid.

    ``base_branch`` is ``None`` when absent or invalid; ``url`` is kept only when it is the forge URL of that change."""
    try:
        ev = json.loads(row["evidence_json"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(ev, dict):
        return None
    historical = row["decision"] == "publish_pr"
    number = canonical_or_legacy(ev, "change_id", "pr_number") if historical else ev.get("change_id")
    if type(number) is not int or number < 1:
        return None
    try:
        repo = validate_repo_path(ev.get("repo"))
        branch = validate_default_branch(ev.get("branch"))
        head = validate_full_sha(ev.get("head_sha")).lower()
    except (TypeError, ValueError):
        return None
    try:
        base: Optional[str] = validate_default_branch(ev.get("base_branch"))
    except (TypeError, ValueError):
        base = None
    url = ev.get("url")
    m = _PR_URL_RE.match(url) if isinstance(url, str) else None
    return {"repo": repo, "branch": branch, "base_branch": base, "head_sha": head, "change_id": number,
            "url": url if m and int(m.group(2)) == number else None}


def published_changes_from_trail(
    workstreams: Iterable[str], *, db_path: Optional[Path] = None, conn: Optional[sqlite3.Connection] = None
) -> dict[str, list[dict[str, Any]]]:
    """``{workstream: [published entry, ...]}`` (`_published_entry`) from non-superseded ``publish_change`` /
    historical ``publish_pr`` rows with ``result = 'published'``, newest first, one per ``(repo, branch, head_sha)``.

    A row belongs to a workstream by its own ``workstream`` column or, when that is blank (a CLI publish without
    ``--workstream``), to every requested workstream; consumers still require an exact target match. Strictly
    read-only: an absent or unreadable `trail.db` yields ``{}``.
    """
    wanted = wanted_workstreams(workstreams)
    if not wanted:
        return {}
    rows = read_rows_ro(resolve_db_path(db_path), _PUBLISHED_CHANGES_SQL, [], conn)
    if rows is None:
        return {}
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in wanted}
    seen: dict[str, set[tuple[str, str, str]]] = {t: set() for t in wanted}
    for row in rows:
        entry = _published_entry(row)
        if entry is None:
            continue
        row_ws = str(row["workstream"] or "").strip()
        key = (entry["repo"].lower(), entry["branch"], entry["head_sha"])
        for t in [row_ws] if row_ws else wanted:
            if t in seen and key not in seen[t]:
                seen[t].add(key)
                out[t].append(dict(entry))
    return out


# --- Mechanical Verification `mechanical_verify` receipts (read-only) ----------------------------------------

ACTIVE_DV_SQL = (
    "SELECT d.* FROM decisions d WHERE d.decision IN ({decisions}) {where} "
    "AND NOT EXISTS (SELECT 1 FROM decisions s WHERE s.supersedes_id = d.id) ORDER BY d.ts DESC, d.rowid DESC"
)
RECEIPT_DECISIONS = ",".join("?" for _ in MECHANICAL_VERIFY_DECISIONS)
_ACTIVE_RECEIPT_IDS_SQL = ACTIVE_DV_SQL.replace("SELECT d.*", "SELECT d.rowid, d.evidence_json", 1)
GateKey = tuple[str, str, tuple[str, Any]]  # (workstream, canonical repo slug, (target_mode, pr_number | branch))


def active_receipt_rows(workstreams: Iterable[Any], path: Path, conn: Optional[sqlite3.Connection] = None
                        ) -> tuple[list[str], Optional[list[sqlite3.Row]]]:
    """The barrier-clean wanted ``workstreams`` and their active receipt rows, newest first (`read_rows_ro`)."""
    wanted = [t for t in wanted_workstreams(workstreams) if not contains_holdout_reference(t)]
    sql = ACTIVE_DV_SQL.format(decisions=RECEIPT_DECISIONS, where=f"AND d.{{ws}} IN ({','.join('?' for _ in wanted)})")
    return wanted, read_rows_ro(path, sql, [*MECHANICAL_VERIFY_DECISIONS, *wanted], conn) if wanted else []


def _receipt_lookup_target(
    target_mode: Any, head_sha: Any, pr_number: Any, branch: Any, base_branch: Any, unit: Any = None
) -> dict[str, Any]:
    """Validated exact-target filter for a receipt lookup; ``ValueError`` on any malformed input.

    ``unit`` always filters: a scoped receipt matches only its own unit and ``None`` only unscoped (legacy) receipts."""
    if target_mode not in ("pr", "local"):
        raise ValueError(f"target_mode must be 'pr' or 'local'; got {target_mode!r}")
    target: dict[str, Any] = {"target_mode": target_mode, "head_sha": validate_full_sha(head_sha, "head_sha")}
    if target_mode == "pr":
        target["pr_number"] = validate_pr_number(pr_number)
    else:
        require_clean_str(branch, "branch", non_empty=True)
        target["branch"] = branch
    require_clean_str(base_branch, "base_branch", optional=True, non_empty=True)
    if base_branch is not None:
        target["base_branch"] = base_branch
    target["unit"] = None if unit is None else validate_unit_slug(unit)
    return target


def evidence_object(raw: Any) -> Optional[dict[str, Any]]:
    """Stored ``evidence_json`` (text, or bytes decoded as strict UTF-8) as a JSON object, else ``None``."""
    try:
        value = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def evidence_rowids(conn: sqlite3.Connection, sql: str, params: Sequence[Any],
                    keep: Callable[[Optional[dict[str, Any]]], bool]) -> list[int]:
    """The rowids, in ``sql`` order, of the ``(rowid, evidence_json)`` rows ``sql`` selects whose `evidence_object`
    ``keep`` accepts. Evidence is read as bytes, so a row that does not decode is judged on ``None`` instead of
    failing the whole read: only rows the evidence attributes are then read in full (and fail closed there)."""
    conn.text_factory = bytes
    try:
        stored = conn.execute(sql, params).fetchall()
    finally:
        conn.text_factory = str
    return [rowid for rowid, raw in stored if keep(evidence_object(raw))]


def find_mechanical_verify_receipt(
    *,
    workstream: str,
    repo_slug: str,
    target_mode: str,
    head_sha: str,
    pr_number: Optional[int] = None,
    branch: Optional[str] = None,
    base_branch: Optional[str] = None,
    db_path: Optional[Path] = None,
    unit: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """The newest non-superseded ``mechanical_verify`` row for exactly ``(workstream, repo, target, head_sha, unit)``.

    Its ``evidence`` is the Mechanical Verification receipt; whether it *passes* is for
    `formal_verification.validate_mechanical_verify_receipt`. Strictly read-only (``mode=ro``): an absent or
    unreadable `trail.db` yields ``None`` and is never created. ``unit`` matches strictly: a ``unit="a"`` lookup never
    returns a ``"b"`` or unscoped receipt, and ``unit=None`` only an unscoped one. ``ValueError`` on a malformed
    workstream / repo / target / unit.
    """
    require_clean_str(workstream, "workstream", non_empty=True)
    require_clean_str(repo_slug, "repo_slug", non_empty=True)
    target = _receipt_lookup_target(target_mode, head_sha, pr_number, branch, base_branch, unit)
    raw_slug = repo_slug.strip()
    params = [*MECHANICAL_VERIFY_DECISIONS, workstream.strip(), raw_slug, resolve_repo_slug(raw_slug)]
    sql = _ACTIVE_RECEIPT_IDS_SQL.format(decisions=RECEIPT_DECISIONS, where="AND d.{ws} = ? AND d.repo_slug IN (?, ?)")
    path = resolve_db_path(db_path)
    if not path.is_file():
        return None
    try:
        with closing(facade()._open_trail_ro(path)) as conn, read_trail_snapshot(conn):
            ids = evidence_rowids(conn, sql.format(ws=workstream_column(conn, "decisions")), params, lambda ev: (
                ev is not None and all(ev.get(k) == v for k, v in target.items())))
            row = conn.execute("SELECT * FROM decisions WHERE rowid = ?", ids[:1]).fetchone() if ids else None
    except (sqlite3.Error, OSError):
        return None
    return None if row is None else {**row_to_dict(row), "superseded_by": [], "is_superseded": False}


def find_active_spawn_verify(repo: str, pr_number: int, *, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """The newest non-superseded ``spawn_verify`` row for ``repo#pr_number`` across every workstream, or ``None``.

    Selected at the storage boundary (decision, repository spellings and supersession in SQL, the PR over every
    remaining row) with no display cap, so unrelated trail rows can never push the authoritative round out of view.
    Read-only (``mode=ro``): only a genuinely missing `trail.db` yields ``None``; a dangling symlink or non-regular
    file raises ``OSError`` and ``sqlite3.Error`` / ``OSError`` propagate so the caller can fail closed. ``ValueError`` on a malformed repo or PR number.
    """
    require_clean_str(repo, "repo", non_empty=True)
    pr = validate_pr_number(pr_number)
    path = resolve_db_path(db_path)
    if not trail_db_exists(path):
        return None
    raw = repo.strip()
    slugs = [raw, resolve_repo_slug(raw), parse_forge_repo_spec(raw, default_host=None)[1]]
    with closing(query_trail_ro(path)) as conn:
        cursor = conn.execute(ACTIVE_DV_SQL.format(decisions="?", where="AND d.repo_slug IN (?, ?, ?)"), ["spawn_verify", *slugs])
        for row in cursor:
            found = row_to_dict(row)
            if found["evidence"].get("pr_number") == pr:
                return {**found, "superseded_by": [], "is_superseded": False}
    return None
