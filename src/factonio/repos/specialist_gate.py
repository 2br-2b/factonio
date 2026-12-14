"""Thin shell (read-only): the one evidence reader of the required specialist review of a target.

`specialist_review` reads the current policy (registry), the target's Verify rounds and publication links
(`trail.db`, one read snapshot) and the rostered Cards (`kanban.db`), then calls the pure
`verification.land_gate.specialist_gate` once. Publication (`publish_change`), every landing path
(`publish_merge`) and `hermes factonio specialists status` call this function and nothing else decides it. Strictly
read-only: an unreadable store, an invalid policy or a malformed roster is a ``blocked`` review, never "no policy".
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any, Mapping, Optional, Sequence

from ..config.config import get_repo
from ..config.config.specialists import brief_sha256, parse_roster, required_policy_revision, stored_policy, validate_policy
from ..foundation.store_kanban import load_runs_by_task, open_kanban_ro, resolve_kanban_db_path, select_list, table_columns
from ..foundation.validators import validate_branch_field, validate_full_sha, validate_pr_number
from ..trail.audit import ACTIVE_DV_SQL
from ..trail.gate_snapshots import read_gate_snapshot
from ..trail.store import query_trail_ro, read_trail_snapshot, resolve_db_path, row_to_dict, trail_db_exists
from .forge import entry_checkout
from .git_ops import verify_commit
from ..verification.land_gate import (
    SPECIALIST_ACTIONS,
    SPECIALIST_VERDICTS,
    specialist_gate,
    specialist_reviewer_state,
)
from ..verification.panel_parts.refs import parse_json_dict
from ..verification.panel_parts.stamps import classify_phase, parse_specialist_stamp

Target = Mapping[str, Any]  # {"pr_number": int} or {"branch": str}
_CARD_COLUMNS = ("id", "title", "status", "skills", "body")
_ROUND_SQL = ACTIVE_DV_SQL.format(decisions="?, ?", where="AND d.repo_slug IN (?, ?, ?)")


def _policy(entry: Optional[Mapping[str, Any]]) -> tuple[Optional[str], list[dict[str, Any]], Optional[str]]:
    """``(error, reviewers, required revision)`` of the stored policy (an invalid one is an error, never empty)."""
    try:
        reviewers = validate_policy(stored_policy(entry))
    except ValueError as exc:
        return f"the stored specialist reviewer policy is invalid: {exc}", [], None
    return None, [dict(r) for r in reviewers], required_policy_revision(reviewers)


def _trail_rows(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every active ``spawn_verify`` and ``publish_change`` row of the Repository, newest first, from one snapshot
    (``[]`` without a `trail.db`; read errors propagate)."""
    path = resolve_db_path(None)
    if not trail_db_exists(path):
        return []
    repo = str(entry.get("repo") or "")
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        try:
            cursor = conn.execute(_ROUND_SQL, ["spawn_verify", "publish_change", str(entry.get("slug") or ""), repo,
                                               repo.lower()])
        except sqlite3.OperationalError as exc:
            # A `trail.db` whose schema is not created yet holds no round; any other error is unreadable.
            if str(exc) == "no such table: decisions":
                return []
            raise
        return [row_to_dict(r) for r in cursor]


def _published_branches(rows: list[dict[str, Any]], pr_number: int) -> dict[str, list[tuple[str, str]]]:
    """Branch -> every ``(head_sha, base_branch)`` a ``published`` ``publish_change`` row links to Change
    ``pr_number`` (the only proof that a local-first round belongs to that Change)."""
    links: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        ev = row["evidence"]
        if row["decision"] == "publish_change" and row.get("result") == "published" \
                and ev.get("change_id") == pr_number and isinstance(ev.get("branch"), str):
            links.setdefault(ev["branch"], []).append((str(ev.get("head_sha") or "").lower(),
                                                       str(ev.get("base_branch") or "")))
    return links


def _round_matches(ev: Mapping[str, Any], target: Target, links: Mapping[str, list[tuple[str, str]]]) -> bool:
    if "branch" in target:
        return ev.get("pr_number") is None and ev.get("branch") == target["branch"]
    if ev.get("pr_number") == target["pr_number"]:
        return True
    branch = ev.get("branch")
    linked = links.get(branch, []) if ev.get("pr_number") is None and isinstance(branch, str) else []
    return (str(ev.get("head_sha") or "").lower(), str(ev.get("base_branch") or "")) in linked


def target_rounds(entry: Mapping[str, Any], target: Target) -> list[dict[str, Any]]:
    """The target's active ``spawn_verify`` rows, newest first: a local branch's own rows; a numbered Change's rows
    plus the rows of a branch a ``published`` ``publish_change`` row links to it at the same head and base."""
    rows = _trail_rows(entry)
    links = _published_branches(rows, target["pr_number"]) if "pr_number" in target else {}
    return [r for r in rows if r["decision"] == "spawn_verify" and _round_matches(r["evidence"], target, links)]


def _read_cards(card_ids: list[str]) -> dict[str, dict[str, Any]]:
    """``{card_id: {status, phase, stamp, outcome, metadata}}`` of the rostered Cards still on the board (latest run
    only); read errors propagate."""
    if not card_ids:
        return {}
    conn = open_kanban_ro(resolve_kanban_db_path(), strict=True)
    if conn is None:
        return {}
    with closing(conn):
        available = table_columns(conn, "tasks", strict=True)
        marks = ",".join("?" for _ in card_ids)
        tasks = [dict(r) for r in conn.execute(
            f"SELECT {select_list(_CARD_COLUMNS, available)} FROM tasks WHERE id IN ({marks})", card_ids)]
        runs = load_runs_by_task(conn, [t["id"] for t in tasks])
    out: dict[str, dict[str, Any]] = {}
    for task in tasks:
        out[str(task["id"])] = card_facts(task, runs.get(task["id"]) or [])
    return out


def card_facts(task: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The facts `land_gate.specialist_reviewer_state` reads from one Card: its status, skill-decided phase, trusted
    header stamp and latest run's outcome and metadata. The title is never read."""
    last = runs[-1] if runs else {}
    return {"status": task.get("status"), "phase": classify_phase({"skills": task.get("skills")}),
            "stamp": parse_specialist_stamp(task.get("body")), "outcome": last.get("outcome"),
            "metadata": parse_json_dict(last.get("metadata"))}


def _round_view(row: Mapping[str, Any], roster: Mapping[str, Any]) -> dict[str, Any]:
    ev = row["evidence"]
    return {"id": row["id"], "ts": row.get("ts"), "head_sha": ev.get("head_sha"), "base_branch": roster["base_branch"],
            "policy_revision": roster["policy_revision"], "pr_number": ev.get("pr_number"), "branch": ev.get("branch")}


def _reviewer_row(entry: Mapping[str, Any], card: Optional[Mapping[str, Any]], *, role: str,
                  revision: Optional[str], head: Any) -> dict[str, Any]:
    state = specialist_reviewer_state(entry, card, role=role, policy_revision=revision, head_sha=head)
    meta = ((card or {}).get("metadata") or {}) if state in SPECIALIST_VERDICTS else {}
    return {"id": entry.get("id"), "role": role, "state": state, "verdict": meta.get("verdict"),
            "reason": meta.get("reason"), "findings": meta.get("findings") or [], "model": entry.get("model"),
            "card_id": entry.get("card_id"), "head_sha": meta.get("head_sha")}


def _history(rounds: list[tuple[dict[str, Any], dict[str, Any]]], cards: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every earlier round of the target with each rostered reviewer's result as reviewed (its own head and
    revision), so a late advisory result stays visible under the round it reviewed."""
    return [{**_round_view(row, roster), "reviewers": [
        _reviewer_row(r, cards.get(str(r.get("card_id"))), role=str(r["role"]), revision=roster["policy_revision"],
                      head=row["evidence"].get("head_sha")) for r in roster["reviewers"]]}
        for row, roster in rounds]


def _gather(entry: Mapping[str, Any], target: Target) -> tuple[Optional[str], list[tuple[dict[str, Any], Any]],
                                                                dict[str, Any]]:
    """``(evidence error, [(round row, parsed roster)] newest first, rostered Cards)``."""
    try:
        rows = target_rounds(entry, target)
    except (sqlite3.Error, OSError, ValueError):
        return "trail.db could not be read", [], {}
    rounds = [(row, parse_roster(row["evidence"].get("specialists"))) for row in rows]
    ids = sorted({str(r["card_id"]) for _, roster in rounds if roster for r in roster["reviewers"] if r["card_id"]})
    try:
        cards = _read_cards(ids)
    except (sqlite3.Error, OSError):
        return "kanban.db could not be read", rounds, {}
    if rounds and rounds[0][1] is None:
        return "the newest Verify round's specialist roster is malformed", rounds, cards
    return None, rounds, cards


def _repo_policy(repo_spec: str) -> tuple[Optional[dict[str, Any]], Optional[str], list[dict[str, Any]],
                                          Optional[str]]:
    """``(entry, error, reviewers, required revision)``. An unreadable registry is an error. A Repository the readable
    registry does not list has no stored policy, so only its recorded rounds can require a review."""
    try:
        entry = get_repo(repo_spec)
    except ValueError:
        return None, "the Repository registry is unreadable", [], None
    entry = entry or {"repo": repo_spec, "slug": ""}
    return (entry, *_policy(entry))


def specialist_review(repo_spec: str, target: Target, *, live_head: Any, target_base: Any) -> dict[str, Any]:
    """The required specialist review of ``target`` at ``live_head`` against ``target_base``: ``state``
    (`land_gate.SPECIALIST_STATES`), ``reason``, ``policy_revision``, the deciding ``round`` (the target's newest,
    never an older passing one), ``countersignable``, ``failing_reviewer_ids``, ``countersign_id``, every current
    policy reviewer's row and the earlier rounds in ``history``. Strictly read-only."""
    entry, error, reviewers, revision = _repo_policy(repo_spec)
    rounds: list[tuple[dict[str, Any], Any]] = []
    cards: dict[str, Any] = {}
    if error is None and entry is not None:
        error, rounds, cards = _gather(entry, target)
    newest = rounds[0] if rounds and rounds[0][1] is not None else None
    roster = {r["id"]: r for r in newest[1]["reviewers"]} if newest else {}
    head = newest[0]["evidence"].get("head_sha") if newest else None
    rows = {r["id"]: _reviewer_row(roster[r["id"]], cards.get(str(roster[r["id"]].get("card_id"))), role=r["role"],
                                   revision=revision, head=head) for r in reviewers if r["id"] in roster}
    decision = specialist_gate(
        evidence_error=error, policy_revision=revision, reviewers=tuple((r["id"], r["role"]) for r in reviewers),
        round_=_round_view(*newest) if newest else None, live_head=live_head, target_base=target_base,
        reviewer_states={rid: row["state"] for rid, row in rows.items()}, countersigned=False)
    by_id = {r["id"]: r for r in reviewers}
    out_rows = []
    for rid, role, state in decision.reviewers:
        row = rows.get(rid) or {"verdict": None, "reason": None, "findings": [], "model": None, "card_id": None,
                                "head_sha": None}
        if state not in SPECIALIST_VERDICTS:
            row = {**row, "verdict": None, "reason": None, "findings": []}
        out_rows.append({**row, "id": rid, "name": by_id[rid]["name"], "role": role, "state": state,
                         "brief_sha256": brief_sha256(by_id[rid]["brief"]),
                         "action": SPECIALIST_ACTIONS.get(state) if role == "required" and state != "pass" else None})
    return {"state": decision.state, "reason": decision.reason, "policy_revision": revision,
            "round": _round_view(*newest) if newest else None, "countersignable": decision.countersignable,
            "failing_reviewer_ids": list(decision.failing), "countersign_id": None, "reviewers": out_rows,
            "history": _history([(r, ro) for r, ro in rounds[1:] if ro is not None], cards)}


def specialist_status(repo_spec: str, *, change: Optional[int] = None, branch: Optional[str] = None,
                      head_sha: Optional[str] = None, base_branch: Optional[str] = None) -> dict[str, Any]:
    """`specialist_review` for ``specialists status`` (read-only, no network): the head and base default to the local
    branch tip and the registered default branch, or to the Change's last recorded Merge Gate snapshot; an unknown
    head or base blocks a required review as ``stale``. ``ValueError`` for an unregistered Repository or a bad
    target."""
    entry = get_repo(repo_spec)
    if entry is None:
        raise ValueError(f"Repository {repo_spec!r} is not registered with Factonio")
    if (change is None) == (branch is None):
        raise ValueError("pass exactly one of --change or --branch")
    head = validate_full_sha(head_sha, "head_sha") if head_sha is not None else None
    base = validate_branch_field(base_branch, "base_branch") if base_branch is not None else None
    if branch is not None:
        clean = validate_branch_field(branch, "branch")
        checkout = entry_checkout(entry)
        head = head or (verify_commit(checkout, f"refs/heads/{clean}") if checkout is not None else None)
        base = base or str(entry.get("default_branch") or "main")
        target: dict[str, Any] = {"branch": clean}
    else:
        snapshot = read_gate_snapshot(entry.get("slug"), validate_pr_number(change)) or {}
        head, base = head or snapshot.get("head_sha"), base or snapshot.get("base_branch")
        target = {"pr_number": validate_pr_number(change)}
    review = specialist_review(str(entry.get("repo") or repo_spec), target, live_head=head, target_base=base)
    return {"ok": True, "repo": str(entry.get("slug") or repo_spec), "target": target, "head_sha": head,
            "base_branch": base, "specialist_review": review}


def review_applies(review: Optional[Mapping[str, Any]]) -> bool:
    """Whether a gate result and its trail row carry ``review``: not with no policy and no roster, so both gates stay
    exactly as before for a Repository without specialist reviewers."""
    return review is not None and (review["state"] != "not_applicable" or bool(review["reviewers"])
                                   or review.get("round") is not None and review["round"]["policy_revision"] is not None)


def specialist_summary(review: Mapping[str, Any]) -> dict[str, Any]:
    """The trail-row evidence of a review: its state, revision, round id and each reviewer's state and Card id."""
    return {"state": review["state"], "policy_revision": review["policy_revision"],
            "round_id": (review.get("round") or {}).get("id"),
            "reviewers": [{"id": r["id"], "role": r["role"], "state": r["state"], "card_id": r["card_id"]}
                          for r in review["reviewers"]]}
