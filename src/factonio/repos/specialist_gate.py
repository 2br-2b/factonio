"""Thin shell (read-only): the one evidence reader of the required specialist review of a target.

`specialist_review` reads the current policy (registry), the target's Verify rounds, publication links and owner
``countersign_specialist`` rows (`trail.db`, one read snapshot) and the rostered Cards (`kanban.db`), then calls the
pure `verification.land_gate.specialist_gate` (again with ``countersigned`` only when an active owner countersign
covers exactly the failing set, `trail.countersign.specialist_countersign_covers`). Each Card is bound to the one
round rostering it through its trusted
header (Repository, Change or branch, base, head, Workstream); a gate also binds the review to the round its
built-in checks judged. Publication (`publish_change`), every landing path
(`publish_merge`) and `hermes factonio specialists status` call this function and nothing else decides it. Strictly
read-only: an unreadable store, an invalid policy or a malformed roster is a ``blocked`` review, never "no policy".
The `/v2` projection reads a merged target's review through `landed_review`, pinned to its landing's record.
Every landing path also reads here, through the same publication links, whether Factonio's stores still hold the
Change's Verification (`land_store_refusal`) and the deferred Merge Gate criteria of the Behavior Checks bound to the
landed target (`deferral_gate`).
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from ..config.config import get_repo
from ..config.config.specialists import brief_sha256, parse_roster, required_policy_revision, stored_policy, validate_policy
from ..foundation.store_kanban import chunked_in_query, load_runs_by_task, open_kanban_ro, resolve_kanban_db_path, select_list, table_columns
from ..foundation.vocabulary import MECHANICAL_VERIFY_DECISION, VERIFY_PHASES
from ..foundation.validators import FULL_SHA_LOWER_PATTERN, validate_branch_field, validate_full_sha, validate_pr_number
from ..trail.audit import ACTIVE_DV_SQL, evidence_rowids
from ..trail.countersign import (
    SPECIALIST_COUNTERSIGN_DECISION,
    build_specialist_countersign_evidence,
    covering_specialist_countersign_id,
)
from ..trail.gate_snapshots import read_gate_snapshot
from ..trail.store import (
    decode_evidence, query_trail_ro, read_trail_snapshot, resolve_db_path, row_to_dict, trail_db_exists,
)
from .forge import entry_checkout, repo_forge_id
from .git_ops import verify_commit
from ..verification.land_gate import (
    SPECIALIST_ACTIONS,
    SPECIALIST_VERDICTS,
    SpecialistDecision,
    specialist_gate,
    specialist_reviewer_state,
)
# The `deferred_criteria` core through the `panel` facade, which already applies its supersession rule.
from ..verification.panel import (
    card_targets, deferral_ci_status, deferred_kinds, local_target_from_body, parse_json_dict,
)
from ..verification.deferred_criteria import store_loss_refusal
from ..verification.panel_parts.stamps import (
    BEHAVIOR_TASK_KEYS, CODE_TASK_KEYS, REPO_LINE_RE, card_header_block, classify_phase, parse_specialist_stamp,
)

Target = Mapping[str, Any]  # {"pr_number": int} or {"branch": str}
_UNBOUND: Any = object()  # `specialists status`: no built-in round to bind to
_OWN: Any = object()  # no lent connection: the reader opens (and closes) its own
_WORKSTREAM_RE = re.compile(r"^- Workstream: `([^`\n]+)`$", re.MULTILINE)
_PR_LINE_RE = re.compile(r"^- Pull Request: `([^`\n]+)#([1-9][0-9]*)`$", re.MULTILINE)
_HEAD_LINE_RE = re.compile(r"^- Expected HEAD SHA: `(" + FULL_SHA_LOWER_PATTERN + r")`$", re.MULTILINE)
_CARD_COLUMNS = ("id", "title", "status", "skills", "body")
_ROUND_SQL = ACTIVE_DV_SQL.format(decisions="?, ?, ?", where="AND d.repo_slug IN (?, ?, ?)")


class SpecialistStoreUnavailableError(RuntimeError):
    """The registry, `trail.db` or `kanban.db` holding a specialist review's evidence could not be read (raised by
    `specialist_review` only with ``raise_unavailable``; otherwise that review is ``blocked``)."""


def _policy(entry: Optional[Mapping[str, Any]]) -> tuple[Optional[str], list[dict[str, Any]], Optional[str]]:
    """``(error, reviewers, required revision)`` of the stored policy (an invalid one is an error, never empty)."""
    try:
        reviewers = validate_policy(stored_policy(entry))
    except ValueError as exc:
        return f"the stored specialist reviewer policy is invalid: {exc}", [], None
    return None, [dict(r) for r in reviewers], required_policy_revision(reviewers)


def _trail_rows(entry: Mapping[str, Any], conn: Any = _OWN) -> list[dict[str, Any]]:
    """Every active ``spawn_verify``, ``publish_change`` and ``countersign_specialist`` row of the Repository, newest
    first, from one snapshot (``[]`` without a `trail.db`; read errors propagate). A lent ``conn`` (inside the
    caller's read snapshot; ``None``: no `trail.db`) serves the read and is never closed."""
    if conn is not _OWN:
        return [] if conn is None else _query_rows(conn, entry)
    path = resolve_db_path(None)
    if not trail_db_exists(path):
        return []
    with closing(query_trail_ro(path)) as own, read_trail_snapshot(own):
        return _query_rows(own, entry)


def _query_rows(conn: sqlite3.Connection, entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    try:
        cursor = conn.execute(_ROUND_SQL, ["spawn_verify", "publish_change", SPECIALIST_COUNTERSIGN_DECISION,
                                           *repo_spellings(entry)])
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


def target_rounds(rows: list[dict[str, Any]], target: Target) -> list[dict[str, Any]]:
    """The target's active ``spawn_verify`` rows among ``rows`` (`_trail_rows`), newest first: a local branch's own
    rows; a numbered Change's rows plus the rows of a branch a ``published`` ``publish_change`` row links to it at
    the same head and base."""
    return [row for row, _ in RepoRounds(rows).rounds_of(target)]


def repo_spellings(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    """The ``repo_slug`` values a Repository's rows may carry (its slug, ``owner/repo`` and that lowercased)."""
    repo = str(entry.get("repo") or "")
    return str(entry.get("slug") or ""), repo, repo.lower()


@dataclass(frozen=True)
class RosterIndex:
    """Every target a ``spawn_verify`` row of any Workstream recorded a specialist roster for (``(repo_slug,
    ("pr", n) | ("branch", b))``) and every ``published`` ``publish_change`` link (``(repo_slug, n, branch)``), from
    `roster_index`. A superset of the targets `target_rounds` can find a roster for (superseded rows and any head or
    base count), so a target outside it has none."""

    rostered: frozenset[tuple[str, tuple[str, Any]]] = frozenset()
    links: frozenset[tuple[str, Any, str]] = frozenset()

    def of(self, spellings: Sequence[str]) -> tuple[frozenset[Any], frozenset[Any]]:
        """The entries of the Repository spelled ``spellings`` (`repo_spellings`): empty when it has no roster."""
        keys = set(spellings) - {""}
        rostered = frozenset(r for r in self.rostered if r[0] in keys)
        return rostered, frozenset(link for link in self.links if link[0] in keys) if rostered else frozenset()

    def covers(self, spellings: Sequence[str], target: Target) -> bool:
        """Whether the Repository spelled ``spellings`` may hold a roster of ``target``: its own rounds or, for a
        Change, a rostered branch a published link names (`_round_matches`)."""
        rostered, links = self.of(spellings)
        own = {t for _, t in rostered}
        if "branch" in target:
            return ("branch", target["branch"]) in own
        number = target["pr_number"]
        return ("pr", number) in own or any(n == number and ("branch", b) in own for _, n, b in links)

    def merged(self, newer: RosterIndex) -> RosterIndex:
        return RosterIndex(self.rostered | newer.rostered, self.links | newer.links)


_SCALAR = (int, float)  # a ``pr_number`` / ``change_id`` `_round_matches` may find equal to a Change number


def index_rosters(rows: Iterable[tuple[str, Any, Any, Mapping[str, Any]]]) -> RosterIndex:
    """The `RosterIndex` of ``(repo_slug, decision, result, evidence)`` rows (pure). Any non-null ``specialists``
    value counts (a malformed roster blocks a review too)."""
    rostered: set[tuple[str, tuple[str, Any]]] = set()
    links: set[tuple[str, Any, str]] = set()
    for repo, decision, result, ev in rows:
        pr, branch = ev.get("pr_number"), ev.get("branch")
        if decision == "spawn_verify" and ev.get("specialists") is not None:
            if isinstance(pr, _SCALAR):
                rostered.add((repo, ("pr", pr)))
            elif pr is None and isinstance(branch, str):
                rostered.add((repo, ("branch", branch)))
        elif decision == "publish_change" and result == "published" and isinstance(branch, str) \
                and isinstance(ev.get("change_id"), _SCALAR):
            links.add((repo, ev["change_id"], branch))
    return RosterIndex(frozenset(rostered), frozenset(links))


# Only a row that may carry a roster or a published link (`index_rosters` checks each exactly).
_INDEX_SQL = ("SELECT repo_slug, decision, result, evidence_json FROM decisions WHERE rowid > ? AND rowid <= ? AND "
              "(decision = 'spawn_verify' AND instr(evidence_json, '\"specialists\"') > 0 OR "
              "decision = 'publish_change' AND result = 'published')")


def roster_index(conn: Optional[sqlite3.Connection], *, after: int = 0, upto: int) -> RosterIndex:
    """The `RosterIndex` of every Repository's `trail.db` rows ``after < rowid <= upto``, in one read over the
    caller's lent connection inside its read snapshot (``None`` or no ``decisions`` table: empty); read errors
    propagate. ``decisions`` is append-only, so an index of the rows up to ``after`` plus this one is the whole."""
    if conn is None:
        return RosterIndex()
    try:
        rows = conn.execute(_INDEX_SQL, (after, upto)).fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc) == "no such table: decisions":
            return RosterIndex()
        raise
    return index_rosters((str(r[0] or ""), r[1], r[2], decode_evidence(r[3])) for r in rows)


def _hashable(value: Any) -> bool:
    try:
        hash(value)
    except TypeError:
        return False
    return True


def _index_by_round(index: dict[str, list[Any]], countersign: Mapping[str, Any]) -> None:
    """File ``countersign`` under its ``evidence.round_id`` in ``index``; one without a string round id is skipped."""
    ev = countersign.get("evidence")
    if isinstance(ev, Mapping) and isinstance(rid := ev.get("round_id"), str):
        index.setdefault(rid, []).append(countersign)


class RepoRounds:
    """One pass over a Repository's active rows (`_trail_rows`): its rounds by Change number and by local branch, its
    ``published`` links by Change and its owner countersign rows; each round's roster is parsed at most once. A batch
    looks every target up here, so it scans the Repository's rows once however many targets it decides."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.countersigns: list[dict[str, Any]] = []  # `_ROUND_SQL` reads only unsuperseded rows
        self._countersigns_by_round: dict[str, list[dict[str, Any]]] = {}
        self._rounds: list[int] = []
        self._by_pr: dict[Any, list[int]] = {}
        self._by_branch: dict[str, list[int]] = {}
        self._links: dict[Any, dict[str, list[tuple[str, str]]]] = {}
        self._rosters: dict[int, Any] = {}
        self._owners: Optional[dict[str, set[str]]] = None
        for at, row in enumerate(rows):
            ev = row["evidence"]
            pr, branch = ev.get("pr_number"), ev.get("branch")
            if row["decision"] == "spawn_verify":
                self._rounds.append(at)
                if pr is None and isinstance(branch, str):
                    self._by_branch.setdefault(branch, []).append(at)
                elif pr is not None and _hashable(pr):
                    self._by_pr.setdefault(pr, []).append(at)
            elif row["decision"] == "publish_change" and row.get("result") == "published" \
                    and isinstance(branch, str) and _hashable(ev.get("change_id")):
                self._links.setdefault(ev.get("change_id"), {}).setdefault(branch, []).append(
                    (str(ev.get("head_sha") or "").lower(), str(ev.get("base_branch") or "")))
            elif row["decision"] == SPECIALIST_COUNTERSIGN_DECISION:
                cs = {**row, "is_superseded": False}
                self.countersigns.append(cs)
                _index_by_round(self._countersigns_by_round, cs)

    def countersigns_for(self, rounds: Sequence[tuple[dict[str, Any], Any]]) -> list[dict[str, Any]]:
        """Active countersign rows whose ``evidence.round_id`` names one of ``rounds``, in repository order."""
        return [cs for row, _ in rounds for cs in self._countersigns_by_round.get(str(row["id"]), ())]

    def _roster(self, at: int) -> Any:
        if at not in self._rosters:
            self._rosters[at] = parse_roster(self.rows[at]["evidence"].get("specialists"))
        return self._rosters[at]

    def rounds_of(self, target: Target) -> list[tuple[dict[str, Any], Any]]:
        """``[(round row, parsed roster)]`` of ``target`` (the rows `target_rounds` finds), newest first."""
        links: Mapping[str, list[tuple[str, str]]] = {}
        if "branch" in target:
            found = self._by_branch.get(target["branch"], []) if _hashable(target["branch"]) else []
        else:
            number = target["pr_number"]
            own = self._by_pr.get(number, []) if _hashable(number) else []
            links = self._links.get(number, {}) if _hashable(number) else {}
            found = sorted({*own, *(at for branch in links for at in self._by_branch.get(branch, []))})
        return [(self.rows[at], self._roster(at)) for at in found
                if _round_matches(self.rows[at]["evidence"], target, links)]

    def owners(self) -> dict[str, set[str]]:
        """Card id -> the ids of every active ``spawn_verify`` round of the Repository whose roster names it."""
        if self._owners is None:
            self._owners = round_owners([(self.rows[at], self._roster(at)) for at in self._rounds])
        return self._owners


def round_owners(rounds: Iterable[tuple[Mapping[str, Any], Any]]) -> dict[str, set[str]]:
    """Card id -> the ids of the ``rounds`` (``[(round row, parsed roster)]``) whose roster names it."""
    owners: dict[str, set[str]] = {}
    for row, roster in rounds:
        for r in (roster or {}).get("reviewers", []):
            if r["card_id"]:
                owners.setdefault(str(r["card_id"]), set()).add(str(row["id"]))
    return owners


def card_identity(body: Any, round_id: Optional[str]) -> Optional[dict[str, Any]]:
    """The identity a specialist Card's trusted header binds it to (``None`` when any part is missing, repeated or
    inconsistent): Repository, Workstream, ``target`` (``("change", number, None, head)`` or ``("branch", branch,
    base, head)``) and ``round_id``, the one round rostering it."""
    text = card_header_block(body)

    def one(rx: re.Pattern[str]) -> Any:
        found = rx.findall(text)
        return found[0] if len(found) == 1 else None

    repo, workstream, pr, head = one(REPO_LINE_RE), one(_WORKSTREAM_RE), one(_PR_LINE_RE), one(_HEAD_LINE_RE)
    local = local_target_from_body(body)
    if repo is None or workstream is None or (pr is None) == (local is None):
        return None
    if local is not None:
        target: tuple[Any, ...] = ("branch", local["branch"], local["base_branch"], local["head_sha"])
    elif pr[0].lower() != repo.lower() or head is None:
        return None
    else:
        target = ("change", int(pr[1]), None, head)
    return {"repo": repo.lower(), "workstream": workstream, "target": target, "round_id": round_id}


def round_identity(repo: str, row: Mapping[str, Any], roster: Mapping[str, Any]) -> dict[str, Any]:
    """The identity every Card a round rosters must carry (`card_identity`)."""
    ev = row["evidence"]
    head = str(ev.get("head_sha") or "").lower()
    pr = ev.get("pr_number")
    target = ("change", pr, None, head) if pr is not None else ("branch", ev.get("branch"), roster["base_branch"], head)
    return {"repo": repo.lower(), "workstream": row.get("workstream"), "target": target, "round_id": str(row["id"])}


def _read_cards(card_ids: list[str], owners: Mapping[str, set[str]], conn: Any = _OWN) -> dict[str, dict[str, Any]]:
    """``{card_id: {status, phase, stamp, identity, outcome, metadata}}`` of the rostered Cards still on the board
    (latest run only); read errors propagate. A lent ``conn`` (``None``: no `kanban.db`) is never closed."""
    if not card_ids or conn is None:
        return {}
    if conn is _OWN:
        own = open_kanban_ro(resolve_kanban_db_path(), strict=True)
        if own is None:
            return {}
        with closing(own):
            tasks, runs = _card_rows(own, card_ids)
    else:
        tasks, runs = _card_rows(conn, card_ids)
    return _cards_of(tasks, runs, owners)


def _cards_of(tasks: list[dict[str, Any]], runs: Mapping[str, Any], owners: Mapping[str, set[str]]
              ) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for task in tasks:
        owner = owners.get(str(task["id"])) or set()
        out[str(task["id"])] = card_facts(task, runs.get(task["id"]) or [],
                                          round_id=next(iter(owner)) if len(owner) == 1 else None)
    return out


def _card_rows(conn: sqlite3.Connection, card_ids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    available = table_columns(conn, "tasks", strict=True)
    tasks = [dict(r) for r in chunked_in_query(
        conn, f"SELECT {select_list(_CARD_COLUMNS, available)} FROM tasks WHERE id IN ({{placeholders}})", card_ids)]
    return tasks, load_runs_by_task(conn, [t["id"] for t in tasks])


def card_facts(task: Mapping[str, Any], runs: Sequence[Mapping[str, Any]], *, round_id: Optional[str]) -> dict[str, Any]:
    """The facts `land_gate.specialist_reviewer_state` reads from one Card: its status, skill-decided phase, trusted
    header stamp and identity (``round_id``: the one round rostering it, ``None`` when reused or unrostered) and
    latest run's outcome and metadata. The title is never read."""
    last = runs[-1] if runs else {}
    return {"status": task.get("status"), "phase": classify_phase({"skills": task.get("skills")}),
            "stamp": parse_specialist_stamp(task.get("body")), "identity": card_identity(task.get("body"), round_id),
            "outcome": last.get("outcome"), "metadata": parse_json_dict(last.get("metadata"))}


def _round_view(row: Mapping[str, Any], roster: Mapping[str, Any], index: Optional[int] = None) -> dict[str, Any]:
    """One round of a target; ``index`` is its 1-based position among the target's rounds, oldest first."""
    ev = row["evidence"]
    return {"id": row["id"], "index": index, "ts": row.get("ts"), "head_sha": ev.get("head_sha"), "base_branch": roster["base_branch"],
            "policy_revision": roster["policy_revision"], "pr_number": ev.get("pr_number"), "branch": ev.get("branch"),
            "workstream": row.get("workstream"), "rostered": bool(roster["reviewers"])}


def _reviewer_row(entry: Mapping[str, Any], card: Optional[Mapping[str, Any]], *, role: str,
                  revision: Optional[str], head: Any, identity: Mapping[str, Any]) -> dict[str, Any]:
    state = specialist_reviewer_state(entry, card, role=role, policy_revision=revision, head_sha=head,
                                      round_identity=identity)
    meta = ((card or {}).get("metadata") or {}) if state in SPECIALIST_VERDICTS else {}
    return {"id": entry.get("id"), "name": entry.get("name"), "role": role, "state": state,
            "verdict": meta.get("verdict"),
            "reason": meta.get("reason"), "findings": meta.get("findings") or [], "model": entry.get("model"),
            "card_id": entry.get("card_id"), "head_sha": meta.get("head_sha"), "brief_sha256": entry.get("brief_sha256")}


def _history(repo: str, rounds: list[tuple[dict[str, Any], dict[str, Any], int]],
             cards: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rounds of the target with each rostered reviewer's result as reviewed (its own identity, head, revision and
    brief digest), so a late advisory result or a Verdict of a removed reviewer stays visible under its round."""
    return [{**_round_view(row, roster, index), "reviewers": [
        _reviewer_row(r, cards.get(str(r.get("card_id"))), role=str(r["role"]), revision=roster["policy_revision"],
                      head=row["evidence"].get("head_sha"), identity=round_identity(repo, row, roster))
        for r in roster["reviewers"]]}
        for row, roster, index in rounds]


Gathered = tuple[Optional[str], bool, list[tuple[dict[str, Any], Any]], dict[str, Any], list[dict[str, Any]]]
_TRAIL_UNREADABLE = "trail.db could not be read"
# Private `specialist_reviews` key (never served): the recorded rounds an active owner countersign covers.
SIGNED_ROUNDS = "_signed_round_ids"
_KANBAN_UNREADABLE = "kanban.db could not be read"


def _card_ids(rounds: list[tuple[dict[str, Any], Any]]) -> list[str]:
    return sorted({str(r["card_id"]) for _, roster in rounds if roster for r in roster["reviewers"] if r["card_id"]})


def _gathered(index: RepoRounds, rounds: list[tuple[dict[str, Any], Any]], cards: dict[str, Any]) -> Gathered:
    if rounds and rounds[0][1] is None:
        return "the newest Verify round's specialist roster is malformed", False, rounds, cards, []
    return None, False, rounds, cards, index.countersigns_for(rounds)


def _gather(entry: Mapping[str, Any], target: Target) -> Gathered:
    """``(evidence error, whether a store was unreadable, [(round row, parsed roster)] newest first, rostered Cards,
    active countersign rows)``."""
    try:
        index = RepoRounds(_trail_rows(entry))
        rounds = index.rounds_of(target)
    except (sqlite3.Error, OSError, ValueError):
        return _TRAIL_UNREADABLE, True, [], {}, []
    try:
        cards = _read_cards(_card_ids(rounds), index.owners())
    except (sqlite3.Error, OSError):
        return _KANBAN_UNREADABLE, True, rounds, {}, []
    return _gathered(index, rounds, cards)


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


def _round_drift(target: Target, newest: Optional[tuple[dict[str, Any], Any]], verify_round_id: Any) -> Optional[str]:
    """Why the deciding specialist round is not the round the built-in checks judged (``verify_round_id``; ``None``:
    none, so only a local-first round a published Change links to may decide), else ``None``."""
    if newest is None:
        return None
    rid = str(newest[0]["id"])
    keyed = "branch" in target or newest[0]["evidence"].get("pr_number") is not None
    if rid == verify_round_id or verify_round_id is None and not keyed:
        return None
    return f"the newest specialist round {rid} is not the Verify round the built-in checks judged " \
           f"({verify_round_id or 'none'}); retry once the rounds settle"


def specialist_review(repo_spec: str, target: Target, *, live_head: Any, target_base: Any,
                      verify_round_id: Any = _UNBOUND, raise_unavailable: bool = False) -> dict[str, Any]:
    """The required specialist review of ``target`` at ``live_head`` against ``target_base``: ``state``
    (`land_gate.SPECIALIST_STATES`), ``reason``, ``policy_revision``, the deciding ``round`` (the target's newest,
    never an older passing one), ``countersignable``, ``failing_reviewer_ids``, ``countersign_id``, every current
    policy reviewer's row and, in ``history``, the earlier rounds plus the deciding one while any of its recorded
    reviewers is not shown fresh in ``reviewers`` (stale or removed). A gate passes ``verify_round_id``, the
    `VerifyOutcome.round_id` its built-in checks judged: a different deciding round blocks while a review applies.
    With ``raise_unavailable``, an unreadable store raises `SpecialistStoreUnavailableError` instead. Strictly
    read-only."""
    entry, error, reviewers, revision = _repo_policy(repo_spec)
    gathered: Gathered = (error, entry is None, [], {}, [])  # `_repo_policy` returns no entry only when unreadable
    if error is None and entry is not None:
        gathered = _gather(entry, target)
    if gathered[1] and raise_unavailable:
        raise SpecialistStoreUnavailableError(f"specialist review evidence is unavailable: {gathered[0]}")
    return _assemble(entry or {"repo": repo_spec}, target, reviewers, revision, gathered, live_head=live_head,
                     target_base=target_base, verify_round_id=verify_round_id)


def specialist_reviews(requests: Mapping[str, Mapping[str, Any]], registry: Mapping[str, Any], *, trail_conn: Any,
                       kanban_conn: Any) -> dict[str, dict[str, Any]]:
    """`specialist_review` (no built-in round binding) of each request ``{repo, target, live_head, target_base}``
    over an already read ``registry`` and lent `trail.db` / `kanban.db` connections inside the caller's read
    snapshots (``None``: that store is absent): one row read per Repository and one Card read for every request,
    so every review of a read describes one store state. An unreadable store blocks the reviews it feeds. A request
    with ``landed`` gets the read-only `landed_review` of its merged target instead."""
    plans = {}
    for key, req in requests.items():
        entry = get_repo(str(req["repo"]), dict(registry)) or {"repo": str(req["repo"]), "slug": ""}
        plans[key] = (entry, *_policy(entry))
    landed = [plans[k][0] for k, req in requests.items() if req.get("landed")]
    rows_by_repo = _repo_trail_rows([p[0] for p in plans.values() if p[1] is None or p[0] in landed], trail_conn)
    indexes = {repo: RepoRounds(rows) for repo, rows in rows_by_repo.items() if rows is not None}
    landings = _repo_trail_rows(landed, trail_conn, read=_landing_rows)
    rounds = {key: index.rounds_of(requests[key]["target"]) for key, (entry, error, _, _) in plans.items()
              if (error is None or requests[key].get("landed")) and (index := indexes.get(_repo_key(entry))) is not None}
    for key in rounds.keys() & {k for k, req in requests.items() if req.get("landed")}:  # the landing before Cards
        rounds[key] = _pinned_rounds(rounds[key], _landing(requests[key]["target"], landings[_repo_key(plans[key][0])]))
    tasks, runs, cards_error = _lent_cards(kanban_conn, sorted({i for r in rounds.values() for i in _card_ids(r)}))
    by_id = {str(t["id"]): t for t in tasks}
    out = {}
    for key, (entry, error, reviewers, revision) in plans.items():
        req = requests[key]
        lent = (indexes.get(_repo_key(entry)), rounds.get(key, []), by_id, runs, cards_error)
        if req.get("landed"):  # a landed review reads neither the current policy nor the newest round's roster
            recorded = _recorded_evidence(*lent, owners=round_owners(lent[1]))
            out[key] = landed_review(entry, req["target"], recorded, landings[_repo_key(entry)])
            if recorded[0] is None and (index := lent[0]) is not None:
                if signed := signed_rounds(entry, req["target"],
                                           (*recorded[:4], index.countersigns_for(recorded[2]))):
                    out[key][SIGNED_ROUNDS] = signed
            continue
        gathered: Gathered = (error, False, [], {}, [])
        if error is None:
            gathered = _request_gathered(*lent)
        out[key] = _assemble(entry, req["target"], reviewers, revision, gathered,
                             live_head=req["live_head"], target_base=req["target_base"])
        if signed := signed_rounds(entry, req["target"], gathered):
            out[key][SIGNED_ROUNDS] = signed
    return out


def _repo_key(entry: Mapping[str, Any]) -> str:
    return str(entry.get("repo") or "").lower()


def _repo_trail_rows(entries: Sequence[Mapping[str, Any]], trail_conn: Any,
                     read: Optional[Callable[..., list[dict[str, Any]]]] = None,
                     ) -> dict[str, Optional[list[dict[str, Any]]]]:
    """One ``read`` (default `_trail_rows`) per Repository of ``entries`` (``None``: that read failed)."""
    rows_by_repo: dict[str, Optional[list[dict[str, Any]]]] = {}
    for entry in entries:
        if _repo_key(entry) not in rows_by_repo:
            try:
                rows_by_repo[_repo_key(entry)] = (read or _trail_rows)(entry, trail_conn)
            except (sqlite3.Error, OSError, ValueError):
                rows_by_repo[_repo_key(entry)] = None
    return rows_by_repo


_LANDED_SQL = ACTIVE_DV_SQL.format(decisions="?", where="AND d.result = 'merged' AND d.repo_slug IN (?, ?, ?)")
LANDED_REASON = "the Change landed on this review; results that arrive later are shown read-only"
NOT_RECORDED_REASON = "the landing recorded no specialist review; none is inferred"
UNAVAILABLE_REASON = ("the landing's recorded specialist round is missing, superseded or malformed; no other round is "
                      "shown in its place")


def _landing_rows(entry: Mapping[str, Any], conn: Optional[sqlite3.Connection]) -> list[dict[str, Any]]:
    """Every active merged ``land_change`` row of the Repository on the lent ``conn``, newest first."""
    if conn is None:
        return []
    try:
        cursor = conn.execute(_LANDED_SQL, ["land_change", *repo_spellings(entry)])
    except sqlite3.OperationalError as exc:
        if str(exc) == "no such table: decisions":
            return []
        raise
    return [row_to_dict(r) for r in cursor]


def _landed_round(rounds: list[tuple[dict[str, Any], Any]], recorded: Mapping[str, Any]) -> Optional[int]:
    """Position (newest first) of the rostered round the landing's ``recorded`` review names, else ``None``."""
    for i, (row, roster) in enumerate(rounds):
        if str(row["id"]) == recorded.get("round_id") and roster is not None:
            return i
    return None


def _landing(target: Target, landings: Optional[list[dict[str, Any]]]) -> Mapping[str, Any]:
    """The evidence of ``target``'s newest merged ``land_change`` row among ``landings`` (``{}``: none)."""
    key = target.get("pr_number", target.get("branch"))
    return next((r["evidence"] for r in landings or () if r["evidence"].get("change_id") == key
                 and type(r["evidence"].get("change_id")) is type(key)), {})


def _pinned_rounds(rounds: list[tuple[dict[str, Any], Any]], landing: Mapping[str, Any]
                   ) -> list[tuple[dict[str, Any], Any]]:
    """The rounds a ``landing`` may read, newest first: its recorded round and the target's earlier rounds; none when
    it recorded no review or its recorded round is missing, superseded or malformed."""
    recorded = landing.get("specialist_review")
    at = _landed_round(rounds, recorded) if isinstance(recorded, Mapping) else None
    return [] if at is None else rounds[at:]


def landed_review(entry: Mapping[str, Any], target: Target, gathered: Gathered,
                  landings: Optional[list[dict[str, Any]]]) -> dict[str, Any]:
    """The read-only review of a merged ``target`` from its newest merged ``land_change`` row among ``landings``
    (``None``: unreadable): the round, revision, state and countersign that row recorded, that round's reviewers as
    reviewed (a result arriving after landing included; its Cards bound only by the rounds `_pinned_rounds` keeps)
    and the earlier rounds in ``history``. A landing that recorded no review is ``not_recorded``: no round is inferred
    from its head, the current policy or a later round. A recorded round that is missing, superseded or malformed is
    ``blocked``, never replaced by another round. Never a live head; never countersignable."""
    error, _, rounds, cards, _ = gathered
    error = error or (_TRAIL_UNREADABLE if landings is None else None)
    review: dict[str, Any] = {"state": "not_applicable", "reason": "no specialist reviewer is required",
                              "policy_revision": None, "round": None, "countersignable": False,
                              "failing_reviewer_ids": [], "countersign_id": None, "reviewers": [], "history": []}
    if error is not None:
        return {**review, "state": "blocked", "reason": f"specialist review evidence is unusable: {error}"}
    landing = _landing(target, landings)
    recorded = landing.get("specialist_review")
    if not isinstance(recorded, Mapping):
        return {**review, "state": "not_recorded", "reason": NOT_RECORDED_REASON}
    at = _landed_round(rounds, recorded)
    if at is None:
        return {**review, "state": "blocked", "reason": UNAVAILABLE_REASON}
    state = recorded.get("state")
    review.update(state=state if isinstance(state, str) else "blocked", reason=LANDED_REASON,
                  policy_revision=recorded.get("policy_revision"),
                  countersign_id=landing.get("specialist_countersign_decision_id"))
    repo = str(entry.get("repo") or "")
    indexed = [(row, roster, len(rounds) - i) for i, (row, roster) in enumerate(rounds)]
    row, roster, index = indexed[at]
    shown, decision = _recorded_decision(repo, indexed[at], cards)
    return {**review, "round": _round_view(row, roster, index), "failing_reviewer_ids": list(decision.failing),
            "reviewers": [{**r, "action": None} for r in shown["reviewers"]],
            "history": _history(repo, [r for r in indexed[at + 1:] if r[1] is not None], cards)}


def _recorded_decision(repo: str, indexed: tuple[dict[str, Any], dict[str, Any], int], cards: Mapping[str, Any]
                       ) -> tuple[dict[str, Any], SpecialistDecision]:
    """One recorded round's reviewers as reviewed (`_history`) and the gate's decision over its own roster, revision,
    head and base (never the current policy)."""
    shown = _history(repo, [indexed], cards)[0]
    return shown, specialist_gate(
        evidence_error=None, policy_revision=shown["policy_revision"],
        reviewers=tuple((r["id"], r["role"]) for r in shown["reviewers"]), round_=shown,
        live_head=shown["head_sha"], target_base=shown["base_branch"],
        reviewer_states={r["id"]: r["state"] for r in shown["reviewers"]}, countersigned=False)


def signed_rounds(entry: Mapping[str, Any], target: Target, gathered: Gathered) -> list[str]:
    """Ids of the target's recorded rounds whose own failing required set an active owner countersign covers at that
    round's head and base (`countersign_expectation` of `_recorded_decision`; a revoked countersign is inactive)."""
    error, _, rounds, cards, countersigns = gathered
    if error is not None or not countersigns:
        return []
    by_round: dict[str, list[Mapping[str, Any]]] = {}
    for cs in countersigns:
        _index_by_round(by_round, cs)
    repo, out = str(entry.get("repo") or ""), []
    for i, (row, roster) in enumerate(rounds):
        bucket = by_round.get(rid := str(row["id"]))
        if roster is None or not bucket:
            continue
        shown, decision = _recorded_decision(repo, (row, roster, len(rounds) - i), cards)
        recorded = {"countersignable": decision.countersignable, "round": shown, "reviewers": shown["reviewers"],
                    "failing_reviewer_ids": list(decision.failing), "policy_revision": shown["policy_revision"]}
        expected = countersign_expectation(entry, target, recorded, live_head=shown["head_sha"],
                                           target_base=shown["base_branch"])
        if expected is not None and covering_specialist_countersign_id(bucket, expected) is not None:
            out.append(rid)
    return out


def _lent_cards(kanban_conn: Any, wanted: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any], Optional[str]]:
    """The ``wanted`` Cards and their runs from the lent `kanban.db` (none when nothing is wanted or it is absent),
    plus the read error, if any."""
    if not wanted or kanban_conn is None:
        return [], {}, None
    try:
        return (*_card_rows(kanban_conn, wanted), None)
    except (sqlite3.Error, OSError):
        return [], {}, _KANBAN_UNREADABLE


def _recorded_evidence(index: Optional[RepoRounds], rounds: list[tuple[dict[str, Any], Any]],
                       tasks: Mapping[str, dict[str, Any]], runs: Mapping[str, Any], cards_error: Optional[str],
                       *, owners: Optional[Mapping[str, set[str]]] = None) -> Gathered:
    """A request's evidence from its Repository's `RepoRounds` (``None``: unreadable) and the Card read (``tasks``
    by id; its error blocks only a request whose rounds roster Cards, as `_gather` reads Cards only then): every
    round as recorded, with no check of the newest one's roster and no countersign rows. ``owners`` binds Cards to
    rounds (default: every round of the Repository, `RepoRounds.owners`)."""
    if index is None:
        return (_TRAIL_UNREADABLE, True, [], {}, [])
    ids = _card_ids(rounds)
    if cards_error and ids:
        return (cards_error, True, rounds, {}, [])
    return None, False, rounds, _cards_of([tasks[i] for i in ids if i in tasks], runs,
                                          index.owners() if owners is None else owners), []


def _request_gathered(index: Optional[RepoRounds], rounds: list[tuple[dict[str, Any], Any]],
                      tasks: Mapping[str, dict[str, Any]], runs: Mapping[str, Any], cards_error: Optional[str]
                      ) -> Gathered:
    """One valid-policy live request's `_recorded_evidence` checked like `_gather`."""
    recorded = _recorded_evidence(index, rounds, tasks, runs, cards_error)
    return recorded if recorded[0] is not None or index is None else _gathered(index, rounds, recorded[3])


def _assemble(entry: Mapping[str, Any], target: Target, reviewers: list[dict[str, Any]], revision: Optional[str],
              gathered: Gathered, *, live_head: Any, target_base: Any, verify_round_id: Any = _UNBOUND
              ) -> dict[str, Any]:
    """The review object of the gathered evidence (pure; `specialist_review`)."""
    error, _, rounds, cards, countersigns = gathered
    repo = str(entry.get("repo") or "")
    newest = rounds[0] if rounds and rounds[0][1] is not None else None
    if error is None and verify_round_id is not _UNBOUND and (
            revision is not None or newest is not None and newest[1]["policy_revision"] is not None):
        error = _round_drift(target, newest, verify_round_id)
    roster = {r["id"]: r for r in newest[1]["reviewers"]} if newest else {}
    head = newest[0]["evidence"].get("head_sha") if newest else None
    identity = round_identity(repo, *newest) if newest else {}
    rows = {r["id"]: _reviewer_row(roster[r["id"]], cards.get(str(roster[r["id"]].get("card_id"))), role=r["role"],
                                   revision=revision, head=head, identity=identity)
            for r in reviewers if r["id"] in roster}
    newest_view = _round_view(newest[0], newest[1], len(rounds)) if newest else None
    facts = {"evidence_error": error, "policy_revision": revision,
             "reviewers": tuple((r["id"], r["role"]) for r in reviewers),
             "round_": newest_view, "live_head": live_head, "target_base": target_base,
             "reviewer_states": {rid: row["state"] for rid, row in rows.items()}}
    decision = specialist_gate(**facts, countersigned=False)
    by_id = {r["id"]: r for r in reviewers}
    out_rows = []
    for rid, role, state in decision.reviewers:
        row = rows.get(rid) or {"verdict": None, "reason": None, "findings": [], "model": None, "card_id": None,
                                "head_sha": None}
        shown = state in SPECIALIST_VERDICTS  # a shown verdict keeps the brief digest it reviewed
        if not shown:
            row = {**row, "verdict": None, "reason": None, "findings": []}
        out_rows.append({**row, "id": rid, "name": by_id[rid]["name"], "role": role, "state": state,
                         "brief_sha256": row["brief_sha256"] if shown else brief_sha256(by_id[rid]["brief"]),
                         "action": SPECIALIST_ACTIONS.get(state) if role == "required" and state != "pass" else None})
    fresh = {r["id"] for r in out_rows if r["state"] != "stale"}
    keep_newest = newest is not None and any(r["id"] not in fresh for r in newest[1]["reviewers"])
    indexed = [(r, ro, len(rounds) - i) for i, (r, ro) in enumerate(rounds)]
    review = {"state": decision.state, "reason": decision.reason, "policy_revision": revision,
              "round": newest_view, "countersignable": decision.countersignable,
              "failing_reviewer_ids": list(decision.failing), "countersign_id": None, "reviewers": out_rows,
              "history": _history(repo, [(r, ro, i) for r, ro, i in indexed[0 if keep_newest else 1:]
                                         if ro is not None], cards)}
    expected = countersign_expectation(entry, target, review, live_head=live_head, target_base=target_base)
    covering = covering_specialist_countersign_id(countersigns, expected) if expected is not None else None
    if covering is not None:
        signed = specialist_gate(**facts, countersigned=True)
        review.update(state=signed.state, reason=signed.reason, countersign_id=covering)
    return review


def countersign_expectation(entry: Mapping[str, Any], target: Target, review: Mapping[str, Any], *, live_head: Any,
                            target_base: Any) -> Optional[dict[str, Any]]:
    """The ``countersign_specialist`` evidence that covers ``review``'s failing set for ``target`` at ``live_head``
    against ``target_base`` (`trail.countersign.build_specialist_countersign_evidence`): ``None`` unless the review is
    countersignable and every fact is valid. A branch target stays a branch (``str``), so its countersign never
    covers the Change opened from it."""
    round_ = review.get("round")
    if not review.get("countersignable") or not round_ or not review.get("failing_reviewer_ids"):
        return None
    failing = set(review["failing_reviewer_ids"])
    try:
        return build_specialist_countersign_evidence(
            repo=entry.get("repo"), forge=repo_forge_id(entry),
            change_id=target["pr_number"] if "pr_number" in target else target["branch"], base_branch=target_base,
            head_sha=live_head, policy_revision=review.get("policy_revision"), round_id=round_.get("id"),
            reviewers=[{"id": r["id"], "card_id": r["card_id"], "verdict": r["state"],
                        "brief_sha256": r["brief_sha256"]} for r in review["reviewers"] if r["id"] in failing])
    except (ValueError, TypeError, KeyError):
        return None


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
        base = base or str(entry.get("default_branch") or "main")
        if clean == base:
            raise ValueError(f"--branch {clean!r} must differ from the base branch {base!r}")
        checkout = entry_checkout(entry)
        if head is None and checkout is not None:
            try:
                head = verify_commit(checkout, f"refs/heads/{clean}")
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError(f"could not read refs/heads/{clean}: {type(exc).__name__}") from None
        target: dict[str, Any] = {"branch": clean}
    else:
        snapshot = read_gate_snapshot(entry.get("slug"), validate_pr_number(change)) or {}
        head, base = head or snapshot.get("head_sha"), base or snapshot.get("base_branch")
        target = {"pr_number": validate_pr_number(change)}
    review = specialist_review(str(entry.get("repo") or repo_spec), target, live_head=head, target_base=base)
    return {"ok": True, "repo": str(entry.get("slug") or repo_spec), "target": target, "head_sha": head,
            "base_branch": base, "specialist_review": review}


def review_applies(review: Optional[Mapping[str, Any]]) -> bool:
    """Whether a gate result and its trail row carry ``review``: not with no policy and no roster (an advisory-only
    roster still counts), so both gates stay exactly as before for a Repository without specialist reviewers."""
    round_ = review.get("round") if review is not None else None
    return review is not None and (review["state"] != "not_applicable" or bool(review["reviewers"])
                                   or round_ is not None and (round_["policy_revision"] is not None
                                                              or bool(round_["rostered"])))


def specialist_row_evidence(review: Any) -> dict[str, Any]:
    """The ``specialist_review`` (and, when an owner countersign decided it, ``specialist_countersign_decision_id``)
    keys a ``publish_change`` / ``land_change`` row records for ``review`` (``{}`` without one)."""
    if not isinstance(review, Mapping):
        return {}
    signed = review.get("countersign_id") if review.get("state") == "countersigned" else None
    return {"specialist_review": specialist_summary(review),
            **({"specialist_countersign_decision_id": signed} if signed else {})}


def specialist_summary(review: Mapping[str, Any]) -> dict[str, Any]:
    """The trail-row evidence of a review: its state, revision, round id and each reviewer's state and Card id."""
    return {"state": review["state"], "policy_revision": review["policy_revision"],
            "round_id": (review.get("round") or {}).get("id"),
            "reviewers": [{"id": r["id"], "role": r["role"], "state": r["state"], "card_id": r["card_id"]}
                          for r in review["reviewers"]]}



# --- Store loss and deferred Merge Gate criteria of a landing target (`verification.deferred_criteria`) ------------

_VERIFY_COLUMNS = ("id", "title", "status", "skills", "body", "result")
CardRuns = list[tuple[dict[str, Any], list[dict[str, Any]]]]
_TRACKED_SQL = "SELECT d.rowid, d.evidence_json FROM decisions d WHERE d.decision IN (?, ?) AND d.repo_slug IN (?, ?, ?)"


def _verify_cards() -> CardRuns:
    """Every Code / Behavior Check card (archived too) with its runs; read errors propagate. Never creates the board
    (a missing one raises: `land_store_refusal` refuses before any caller gets here)."""
    conn = open_kanban_ro(resolve_kanban_db_path(), strict=True)
    if conn is None:
        raise sqlite3.OperationalError("kanban.db is missing")
    with closing(conn):
        available = table_columns(conn, "tasks", strict=True)
        if not available:
            return []
        tasks = [t for t in (dict(r) for r in conn.execute(
            f"SELECT {select_list(_VERIFY_COLUMNS, available)} FROM tasks")) if classify_phase(t) in VERIFY_PHASES]
        runs = load_runs_by_task(conn, [t["id"] for t in tasks]) if tasks else {}
    return [(t, runs.get(t["id"]) or []) for t in tasks]


def _store_state(probe: Any) -> Optional[str]:
    """``None`` when ``probe`` reads its store, else why not (``missing`` / ``unreadable or corrupt``)."""
    try:
        return None if probe() else "missing"
    except (sqlite3.Error, OSError):
        return "unreadable or corrupt"


def _kanban_present() -> bool:
    conn = open_kanban_ro(resolve_kanban_db_path(), strict=True)
    if conn is None:
        return False
    with closing(conn):
        table_columns(conn, "tasks", strict=True)  # a corrupt file raises; a board without tasks is no state
    return True


def _trail_present() -> bool:
    path = resolve_db_path(None)
    if not trail_db_exists(path):
        return False
    with closing(query_trail_ro(path)) as conn:
        conn.execute("SELECT id FROM decisions LIMIT 1").fetchall()
    return True


def _tracked(entry: Mapping[str, Any], target: Target, links: Mapping[str, list[tuple[str, str]]]) -> bool:
    """Whether any ``spawn_verify`` / ``mechanical_verify`` row of the Repository (superseded too) binds ``target``
    (`_round_matches`); a row whose evidence is not a JSON object binds nothing (`evidence_rowids`)."""
    repo = str(entry.get("repo") or "")
    with closing(query_trail_ro(resolve_db_path(None))) as conn, read_trail_snapshot(conn):
        return bool(evidence_rowids(conn, _TRACKED_SQL, ["spawn_verify", MECHANICAL_VERIFY_DECISION,
                                                         str(entry.get("slug") or ""), repo, repo.lower()],
                                    lambda ev: ev is not None and _round_matches(ev, target, links)))


def _round_cards(row: Optional[Mapping[str, Any]]) -> frozenset[str]:
    """Every Code / Behavior Check card id a ``spawn_verify`` ``row`` names (standard lanes and panel roster)."""
    ev = row["evidence"] if row is not None else {}
    lanes = ev.get("panel_lanes")
    keys = (*CODE_TASK_KEYS, *BEHAVIOR_TASK_KEYS)
    return frozenset(src[k].strip() for src in (ev, *(lane for lane in (lanes if isinstance(lanes, list) else [])
                                                      if isinstance(lane, Mapping)))
                     for k in keys if isinstance(src.get(k), str) and src[k].strip())


def _bound(task: dict[str, Any], runs: list[dict[str, Any]], key: str, target: Target, head_sha: Optional[str],
           links: Mapping[str, list[tuple[str, str]]]) -> bool:
    """Whether a Verification card is bound to the landed ``target``: a local branch's card (at exactly ``head_sha``
    unless it is ``None``); a numbered Change's PR-target card, or a local-target card at a ``(head_sha, base_branch)``
    a ``published`` ``publish_change`` row links to it (`_published_branches`, the rule `target_rounds` applies)."""
    try:
        pr, local = card_targets(task, runs)
    except (TypeError, ValueError):
        return False  # malformed run metadata names no target
    if local is not None and str(local.get("repo") or "").lower() != key:
        return False
    if "branch" in target:
        return local is not None and local["branch"] == target["branch"] and head_sha in (None, local["head_sha"])
    if local is not None:
        return (local["head_sha"], local["base_branch"]) in links.get(local["branch"], [])
    return pr is not None and str(pr.get("repo") or "").lower() == key and pr.get("number") == target["pr_number"]


def land_store_health() -> dict[str, Optional[str]]:
    """`LAND_STORES` name -> ``None`` (readable) or why not; strictly read-only, never creating either store."""
    return {"kanban.db": _store_state(_kanban_present), "trail.db": _store_state(_trail_present)}


def land_store_refusal(full_repo: str, target: Target) -> Optional[str]:
    """Why landing ``target`` is refused for lost Factonio state (``None``: it is not), decided by
    `store_loss_refusal` over one read of both stores' health, of whether any Verify row binds the Change (tracked)
    and of the cards its newest active round names (the round the Verify gate decides on). Strictly read-only; a
    store that fails mid-read refuses as unreadable."""
    health = land_store_health()
    if any(health.values()):
        return store_loss_refusal(health)
    entry = get_repo(full_repo) or {"repo": full_repo, "slug": ""}
    key = full_repo.lower()
    try:
        active = _trail_rows(entry)
        links = _published_branches(active, int(target["pr_number"])) if "pr_number" in target else {}
        tracked = _tracked(entry, target, links)
        cards = _verify_cards() if tracked else []
    except (sqlite3.Error, OSError, ValueError):
        return store_loss_refusal({})
    rounds = target_rounds(active, target)
    return store_loss_refusal(
        health, tracked=tracked, named=_round_cards(rounds[0] if rounds else None),
        on_board=frozenset(str(t["id"]) for t, _ in cards),
        bound_on_board=any(_bound(t, r, key, target, None, links) for t, r in cards))


def _card_deferral(runs: list[dict[str, Any]]) -> Optional[frozenset[str]]:
    return deferred_kinds(parse_json_dict((runs[-1] if runs else {}).get("metadata")))


def bound_deferral(full_repo: str, target: Target, head_sha: str) -> Optional[frozenset[str]]:
    """The union of the ``deferred_criteria`` kinds over every non-archived Behavior Check card bound to the landed
    ``target`` at ``head_sha`` (`_bound`); ``None`` (fail closed) when a bound card's deferral is malformed. Read errors
    propagate. Strictly read-only."""
    entry = get_repo(full_repo) or {"repo": full_repo, "slug": ""}
    key = full_repo.lower()
    links = _published_branches(_trail_rows(entry), int(target["pr_number"])) if "pr_number" in target else {}
    kinds: set[str] = set()
    for task, runs in _verify_cards():
        if task.get("status") == "archived" or classify_phase(task) != "verify-behavior" \
                or not _bound(task, runs, key, target, head_sha.lower(), links):
            continue
        found = _card_deferral(runs)
        if found is None:
            return None
        kinds |= found
    return frozenset(kinds)


DEFERRAL_UNREADABLE = ("the Behavior Checks bound to this Change could not be read (kanban.db / trail.db read "
                       "failed); refusing to land")


def deferral_gate(facts: dict[str, Any], gate: dict[str, Any], full_repo: str, target: Target, *, forge: str,
                  conclusions: Any) -> tuple[dict[str, Any], Optional[str]]:
    """``(gate, unreadable refusal)``: apply the bound deferral (`bound_deferral`) to the ``ci_status`` fact
    (`deferral_ci_status` over the gate's raw ``conclusions``) before a land path's `land_authorization`; an unmet
    deferral joins the returned gate's ``blockers``, so the Merge Gate refusal names its kind. A failed read leaves
    ``facts`` unchanged and returns `DEFERRAL_UNREADABLE`, which the land path applies as its Verify refusal."""
    try:
        kinds = bound_deferral(full_repo, target, str(gate.get("head_sha") or ""))
    except (sqlite3.Error, OSError, ValueError):
        return gate, DEFERRAL_UNREADABLE
    facts["ci_status"], why = deferral_ci_status(
        facts.get("ci_status"), kinds, forge=forge, checks=gate.get("checks"), check_conclusions=conclusions,
        blocker_categories=gate.get("blocker_categories"))
    return (gate if why is None else {**gate, "blockers": [*(gate.get("blockers") or []), why]}), None
