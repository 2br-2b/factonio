"""Thread Cards over `kanban.db` (read-only): card rows, runs, parents, verdict/attention counts, and the
additive workstream (mode, report, fix-round budget, merged PRs) and `/arena` summary enrichment.

Patchable seams (``list_repos``, ``resolve_default_max_retries``, ``get_root_hermes_home_path``,
``list_arena_summaries``, ``workstream_modes_from_trail``, ``workstream_repos_from_trail``, ``merged_prs_from_trail``,
``published_changes_from_trail``,
``mechanical_verify_from_trail``, ``governing_decisions_from_trail``,
``read_live_check_progress``, ``_open_ro``, ``_table_columns``, ``logger``) are looked up on the `metrics` facade at call time, so
``mock.patch("factonio.metrics.<name>")`` reaches them.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

from ..config.config import infer_model_vendor
from ..foundation.store_kanban import (
    KANBAN_WORKSTREAM_COLUMN,
    WORKSTREAM_SELECT,
    chunked_in_query,
    load_runs_by_task,
    open_kanban_ro,
    query_workstream_cards,
    query_workstreams_cards,
    read_snapshot,
)
from ..trail import merge_live_gates, workstream_closure_marks_from_trail
from ..trail.store import query_trail_ro, read_trail_snapshot, resolve_db_path, trail_db_exists
from ..foundation.validators import is_full_sha
from ..verification.panel_parts.stamps import card_header_block
from .workstream_closure import workstream_closure
from ..verification.panel import (
    card_verdict,
    classify_phase,
    parse_arena_tag,
    parse_json_dict,
    parse_panel_tag,
    parse_unit_slug,
    summarize_unit_retries,
    text_or_none,
)
from ..foundation.vocabulary import INCONCLUSIVE_VERDICTS, PLUGIN_ID, REJECT_VERDICTS, VERIFY_PHASES, WORKER_PROFILE
from .card_memo import (CardMemo, decode_run_metadata, decoded_metadata, header_once, known_cards, remember_cards,
                        targets_once, with_units, workstream_mode_once)
from .card_summaries import WorkstreamKeys, enrich_with_summaries, latest_run_starts
from .workstream_summary import (
    barrier_str,
    card_unit_key,
    empty_session,
    is_superseded_block,
    is_superseded_verdict,
    key_is_merged,
    order_workstreams,
    positive_int,
    public_governing_row,
    session_counts,
    summarize_workstream,
    workstream_unresolved_attention,
)
from .card_repos import (
    WorkstreamSnapshot,
    change_gate_targets,
    collect_card_prs_by_workstream,
    investigation_report_exists,
    lent_trail_conn,
    open_gate_targets as open_gate_targets,
    promote_published_cards as promote_published_cards,
    promote_published_groups,
    registered_repo_aliases,
    registry_snapshot,
    repo_inference_cards,
    resolve_card_max_retries,
    resolve_workstream_repo,
)
from .card_scope import (
    arena_summaries,
    empty_counts,
    held_workstream_keys,
    scope_running_count as scope_running_count,
    scope_workstream_ids as scope_workstream_ids,
    session_scope,
    status_tally,
    StatusShare,
    verdict_counts,
    verdict_tally,
)


def _facade() -> ModuleType:
    """The `metrics` package facade: patchable seams resolve there at call time."""
    return sys.modules[__name__.rpartition(".")[0]]


# Run outcomes that are not failures: a clean latest run clears any stale error.
_CLEAN_OUTCOMES = frozenset({"completed", "review_requested", "changes_requested", "scheduled", "approved"})


# Legacy private names (older callers and tests); the rules live in the `workstream_summary` pure core.
_barrier_str = barrier_str
_positive_int = positive_int
_card_unit_key = card_unit_key
_key_is_merged = key_is_merged
_is_superseded_block = is_superseded_block
_is_superseded_verdict = is_superseded_verdict
_resolve_repo_max_retries = resolve_card_max_retries


def _unresolved_attention_count(
    cards: Iterable[Mapping[str, Any]], *, merged_prs_by_workstream: Optional[Mapping[str, Sequence[Any]]] = None,
    governing_by_workstream: Optional[Mapping[str, Optional[Sequence[Mapping[str, Any]]]]] = None,
    coverage_by_workstream: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> int:
    """Unit and Framing Cards (`raises_attention`) that are blocked, in triage, or carry an unresolved reject /
    inconclusive (each counted once).

    Cards are grouped by ``workstream or ""``; ``cards`` are already non-archived (filtered in SQL). A
    non-``needs_input`` block or triage card superseded inside its unit is resolved, every card of a
    PR unit confirmed merged in ``merged_prs_by_workstream`` (`GET /cards` ``merged_prs``) is settled, and a verdict
    an owner countersign in ``governing_by_workstream`` (`GET /cards` ``governing_trail``) covers is resolved; that
    coverage is decided over ``coverage_by_workstream`` (the complete live workstream) when given, never a page.
    """
    return sum(_unresolved_attention_by_workstream(
        cards, merged_prs_by_workstream=merged_prs_by_workstream, governing_by_workstream=governing_by_workstream,
        coverage_by_workstream=coverage_by_workstream).values())


def _unresolved_attention_by_workstream(
    cards: Iterable[Mapping[str, Any]], *, merged_prs_by_workstream: Optional[Mapping[str, Sequence[Any]]] = None,
    governing_by_workstream: Optional[Mapping[str, Optional[Sequence[Mapping[str, Any]]]]] = None,
    coverage_by_workstream: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> dict[str, int]:
    """`_unresolved_attention_count` per ``workstream or ""`` group (each group decided on its own inputs only)."""
    by_workstream: dict[str, list[Mapping[str, Any]]] = {}
    for card in cards:
        by_workstream.setdefault(str(card.get("workstream") or ""), []).append(card)
    merged = merged_prs_by_workstream or {}
    governing, coverage = governing_by_workstream or {}, coverage_by_workstream or {}
    return {t: workstream_unresolved_attention(group, merged.get(t) or (), governing.get(t), coverage.get(t))
            for t, group in by_workstream.items()}


def _active_duration_seconds(runs: list[dict[str, Any]], now_ts: float) -> Optional[int]:
    """Sum of run durations, including live elapsed time for an in-flight run."""
    total = 0.0
    seen = False
    for run in runs:
        started = run.get("started_at")
        if started is None:
            continue
        try:
            start_f = float(started)
            ended = run.get("ended_at")
            end_f = float(ended) if ended is not None else now_ts
        except (TypeError, ValueError):
            continue
        seen = True
        total += max(0.0, end_f - start_f)
    return int(total) if seen else None


def _card_summary(task: dict[str, Any], status: str, runs: list[dict[str, Any]]) -> Optional[str]:
    for run in reversed(runs):
        text = text_or_none(run.get("summary"))
        if text:
            return text
    if status not in ("blocked", "triage"):
        return text_or_none(task.get("result"))
    return None


def _card_last_error(task: dict[str, Any], status: str, runs: list[dict[str, Any]]) -> Optional[str]:
    if runs:
        last = runs[-1]
        if last.get("outcome") in _CLEAN_OUTCOMES:
            return None
        err = text_or_none(last.get("error"))
        if err:
            return err
    if status != "done":
        return text_or_none(task.get("last_failure_error"))
    return None


_UNIT_FIELDS = (
    "card_ids", "card_count", "run_count", "executions", "retries", "max_retries", "retries_remaining",
    "budget_exhausted",
)


def _workstream_snapshot(
    db_path: Optional[Path], workstream: str, assignee: str, conn: Optional[sqlite3.Connection] = None,
    memo: Optional[CardMemo] = None,
) -> WorkstreamSnapshot:
    """``(rows with "pr" and "local_target", runs_by_task)`` for every card of ``workstream`` (archived included,
    never paginated); both `card_targets` halves are kept so repo inference sees unpublished local Builds.

    A supplied ``conn`` is reused. ``None`` when `kanban.db` is missing or unreadable (fail closed).
    """
    if db_path is None:
        return None
    status, tasks, runs = query_workstream_cards(
        db_path, workstream=workstream, assignee=assignee, open_ro=_facade()._open_ro, conn=conn
    )
    if status != "ok":
        return None
    decode_run_metadata(runs, memo)
    return [_snapshot_row(t, runs.get(t["id"], []), memo) for t in tasks], runs


def _load_snapshots(
    conn: Optional[sqlite3.Connection], db_path: Optional[Path], workstream_ids: list[str], assignee: str,
    strict: bool = False, memo: Optional[CardMemo] = None,
) -> dict[str, WorkstreamSnapshot]:
    """Every workstream's full snapshot over the request's one connection (``None`` each when it is unusable;
    ``strict`` raises ``sqlite3.DatabaseError`` instead)."""
    if conn is None or db_path is None or not workstream_ids:
        return {t: None for t in workstream_ids}
    if len(workstream_ids) == 1:
        out = {workstream_ids[0]: _workstream_snapshot(db_path, workstream_ids[0], assignee, conn=conn,
                                                       memo=memo)}
    else:
        status, tasks, runs = query_workstreams_cards(db_path, workstreams=workstream_ids, assignee=assignee,
                                                      conn=conn, known=known_cards(memo))
        decode_run_metadata(runs, memo)
        out = {t: ([_snapshot_row(r, runs.get(r["id"], []), memo) for r in tasks.get(t, [])], runs)
               if status == "ok" else None for t in workstream_ids}
    if strict and any(snap is None for snap in out.values()):
        raise sqlite3.DatabaseError("kanban.db workstream snapshot unreadable")
    return out


def _open_ro_safe(db_path: Optional[Path]) -> Optional[sqlite3.Connection]:
    """The request's one read-only `kanban.db` connection, or ``None`` (fail closed, never a raise).

    The default opener runs strict and is probed once, so a missing, ``chmod 000``, directory, dangling-symlink or
    corrupt database reads as absent; a patched ``factonio.metrics._open_ro`` seam is called as-is.
    """
    if db_path is None:
        return None
    opener = _facade()._open_ro
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = open_kanban_ro(db_path, strict=True) if opener is open_kanban_ro else opener(db_path)
        if conn is not None:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except (sqlite3.Error, OSError):
        if conn is not None:
            conn.close()
        return None


def _header_or_body(task: dict[str, Any], memo: Optional[CardMemo]) -> Any:
    """The card's memoized header (stamp parsers cut it to itself), else its body."""
    header = header_once(task, memo)
    return task.get("body") if header is None else header


def _snapshot_row(task: dict[str, Any], runs: list[dict[str, Any]], memo: Optional[CardMemo] = None
                  ) -> dict[str, Any]:
    pr, local_target = targets_once(task, runs, memo)
    return {**task, "pr": pr, "local_target": local_target}


def _unit_projection(
    snapshot: WorkstreamSnapshot,
    *,
    mode: Optional[str],
    report_exists: bool,
    max_retries: Optional[int],
    merged_prs: Sequence[Mapping[str, Any]],
    memo: Optional[CardMemo] = None,
    planned_units: Optional[int] = None,
    marks: Optional[Mapping[str, Any]] = None,
    inputs_sink: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """``{closed, closed_reason, waiting_reason, units}`` over a full workstream snapshot (`workstream_closure` of the
    trail ``marks``; its exact keyword inputs fill ``inputs_sink``); ``None`` fails closed (never ``closed``)."""
    if snapshot is None:
        return {"closed": False, "closed_reason": None, "waiting_reason": None, "units": {}}
    rows, runs = with_units(snapshot[0], memo), snapshot[1]
    inputs: dict[str, Any] = {"mode": mode, "cards": rows, "merged_prs": merged_prs, "planned_units": planned_units,
                              "marks": marks, "report_exists": report_exists}
    closure = workstream_closure(**inputs)
    if inputs_sink is not None:
        inputs_sink.update(inputs)
    by_unit = summarize_unit_retries(rows, runs, max_retries=max_retries)["by_unit"]
    return {
        "closed": closure["closed"] is True,
        "closed_reason": closure["reason"],
        "waiting_reason": closure["waiting_reason"],
        "units": {str(slug): {k: entry[k] for k in _UNIT_FIELDS} for slug, entry in by_unit.items()},
    }


def _workstream_card_mode(snapshot: WorkstreamSnapshot, page_mode: Optional[Mapping[str, Any]],
                          memo: Optional[CardMemo] = None) -> Mapping[str, Any]:
    """Card-stamped ``{mode, report_path}`` from every live card of the full workstream snapshot (never the
    ``limit`` page); only an unreadable snapshot falls back to the displayed page's stamp."""
    if snapshot is None:
        return page_mode or {}
    rows, runs = snapshot
    live_newest_first = [r for r in reversed(rows) if r.get("status") != "archived"]
    return next(iter(_stamp_card_modes(live_newest_first, runs, memo).values()), {})


def define_planned_units(snapshot: WorkstreamSnapshot, mode: Optional[str], memo: Optional[CardMemo] = None
                          ) -> Optional[int]:
    """``planned_units`` from the latest done canonical (non-Arena-candidate) ``define`` card's latest run;
    ``None`` fails closed (unreadable snapshot, ``investigate``, or an absent / non-positive-int value)."""
    if snapshot is None or mode == "investigate":
        return None
    rows, runs_by_task = snapshot
    row = next((r for r in reversed(rows) if r.get("status") == "done" and classify_phase(r) == "define"
                and (parse_arena_tag(_header_or_body(r, memo)) or {}).get("role") != "candidate"), None)
    runs = runs_by_task.get(row["id"], []) if row is not None else []
    if not runs:
        return None
    return positive_int(parse_json_dict(runs[-1].get("metadata")).get("planned_units"))


GateTargets = dict[str, list[dict[str, Any]]]
ClosureInputs = dict[str, dict[str, Any]]


def _resolve_workstreams(
    workstream_ids: list[str],
    card_modes: Mapping[str, dict[str, Any]],
    *,
    trail_db: Optional[Path] = None,
    cards: Sequence[Mapping[str, Any]] = (),
    db_path: Optional[Path] = None,
    assignee: str = WORKER_PROFILE,
    snapshots: Optional[Mapping[str, WorkstreamSnapshot]] = None,
    gate_targets: Optional[GateTargets] = None,
    trail_conn: Optional[sqlite3.Connection] = None,
    live_checks: Optional[Mapping[str, list[dict[str, Any]]]] = None,
    memo: Optional[CardMemo] = None,
    closure_inputs: Optional[ClosureInputs] = None,
) -> dict[str, dict[str, Any]]:
    """``{workstream: {mode, read_only, report_exists, repo, max_retries, merged_prs, mechanical_verifications, closed,
    closed_reason, waiting_reason, units, planned_units, governing_trail, change_gates}}``; ``change_gates`` holds the
    stored public Merge Gate snapshot of each registered remote Change on the workstream's cards (`change_gate_targets`,
    `trail.read_gate_snapshots_for_targets`), whose targets also fill the optional ``gate_targets`` sink per workstream;
    ``mechanical_verifications`` merges completed receipts with active live Mechanical Verification progress per
    ``(repo_slug, target)`` (`merge_live_gates`); ``governing_trail`` is every panel, design and merged-PR `trail.db`
    row of the workstream, unwindowed and projected to its allowlisted public shape (`public_governing_row`; ``None``:
    `trail.db` unreadable). ``closure_inputs`` receives each workstream's `_unit_projection` closure inputs.

    ``snapshots`` are the workstreams' full snapshots preloaded on the caller's connection; when omitted they are
    batch-loaded over one fresh connection. A lent ``trail_conn`` serves every `trail.db` read (`lent_trail_conn`); a lent
    ``live_checks`` (`read_live_check_progress` of these workstreams) replaces the live progress read.
    Strictly read-only (never mkdir, never creates `kanban.db` /
    `trail.db` / `repos.json` / `config.yaml`).
    """
    if snapshots is None:
        conn = _open_ro_safe(db_path) if workstream_ids else None
        with closing(conn) if conn is not None else nullcontext():
            snapshots = _load_snapshots(conn, db_path, workstream_ids, assignee)
    lent = lent_trail_conn(trail_conn)
    trail_modes = _facade().workstream_modes_from_trail(workstream_ids, db_path=trail_db, **lent)
    runs_root = _facade().get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / "runs"
    registry, default_max = registry_snapshot() if workstream_ids else ({}, None)
    repos = registry if registry is not None else {}
    trail_repos = _facade().workstream_repos_from_trail(workstream_ids, db_path=trail_db, **lent)
    newest_trail_repos = _facade().workstream_repos_from_trail(workstream_ids, db_path=trail_db, fail_closed=True,
                                                               **lent)
    # Merge correlation spans every workstream card, so closure never depends on the displayed page (`limit`).
    snapshot_rows = [row for snap in snapshots.values() if snap is not None for row in snap[0]]
    merged = _facade().merged_prs_from_trail(
        workstream_ids, card_prs_by_workstream=collect_card_prs_by_workstream([*cards, *snapshot_rows]),
        repo_aliases=registered_repo_aliases(repos), db_path=trail_db, **lent,
    )
    gates = _facade().mechanical_verify_from_trail(workstream_ids, db_path=trail_db, **lent)
    governing = _facade().governing_decisions_from_trail(workstream_ids, db_path=trail_db, **lent)
    marks = workstream_closure_marks_from_trail(workstream_ids, db_path=trail_db, **lent)
    live = _facade().read_live_check_progress(workstream_ids) if live_checks is None else live_checks
    page_by_workstream: dict[Any, list[Mapping[str, Any]]] = {}
    for c in cards:
        page_by_workstream.setdefault(c.get("workstream"), []).append(c)
    out: dict[str, dict[str, Any]] = {}
    for workstream in workstream_ids:
        snapshot = snapshots.get(workstream)
        card = _workstream_card_mode(snapshot, card_modes.get(workstream), memo)
        mode = (trail_modes.get(workstream) or {}).get("mode") or card.get("mode")
        entry: dict[str, Any] = {"mode": mode, "read_only": False, "report_exists": False}
        if mode == "investigate":
            entry["read_only"] = True
            entry["report_exists"] = investigation_report_exists(runs_root, workstream)
        repo_cards = repo_inference_cards(snapshot, page_by_workstream.get(workstream, []))
        # Fail closed before any fallback: an unreadable snapshot, `repos.json` or `trail.db` (governing ``None``).
        stores_readable = snapshot is not None and registry is not None and governing.get(workstream) is not None
        entry["repo"] = (
            resolve_workstream_repo(workstream, repo_cards, newest_trail_repos.get(workstream), repos)
            if stores_readable else None
        )
        entry["max_retries"] = resolve_card_max_retries(
            workstream, repo_cards, trail_repos.get(workstream), repos, default_max
        )
        entry["merged_prs"] = merged.get(workstream, [])
        entry["mechanical_verifications"] = merge_live_gates(gates.get(workstream, []), live.get(workstream, []))
        entry["planned_units"] = define_planned_units(snapshot, mode, memo)
        entry.update(_unit_projection(
            snapshot, mode=mode, report_exists=entry["report_exists"], max_retries=entry["max_retries"],
            merged_prs=entry["merged_prs"], memo=memo, planned_units=entry["planned_units"], marks=marks.get(workstream),
            inputs_sink=None if closure_inputs is None else closure_inputs.setdefault(workstream, {}),
        ))
        rows = governing.get(workstream, [])
        entry["governing_trail"] = None if rows is None else [public_governing_row(r) for r in rows]
        gate_cards = [*page_by_workstream.get(workstream, []), *(snapshot[0] if snapshot is not None else [])]
        targets = change_gate_targets(gate_cards, repos)
        if gate_targets is not None:
            gate_targets[workstream] = targets
        entry["change_gates"] = _facade().read_gate_snapshots_for_targets(targets)
        out[workstream] = entry
    return out


Loaded = tuple[dict[str, Any], dict[str, dict[str, Any]], list[str], dict[str, Optional[float]],
               dict[str, list[dict[str, Any]]]]


def _complete_live_cards(
    conn: Optional[sqlite3.Connection], page: Sequence[dict[str, Any]], snapshots: Mapping[str, WorkstreamSnapshot],
    assignee: str, strict: bool = False, memo: Optional[CardMemo] = None,
) -> dict[str, list[dict[str, Any]]]:
    """Every in-scope workstream's complete live Thread Cards: the page's own when it already holds every live card
    of the workstream snapshot, else one batched `_workstream_key_cards` read over the same connection (only for the
    clipped workstreams). An unreadable snapshot or read yields ``[]`` (fail closed: no countersign coverage)."""
    on_page: dict[str, list[dict[str, Any]]] = {}
    for card in page:
        on_page.setdefault(str(card.get("workstream") or ""), []).append(card)
    out: dict[str, list[dict[str, Any]]] = {}
    clipped: list[str] = []
    for workstream, snapshot in snapshots.items():
        mine = on_page.get(workstream, [])
        if snapshot is None or conn is None:
            out[workstream] = []
        elif {str(r["id"]) for r in snapshot[0] if r.get("status") != "archived"} == {str(c["id"]) for c in mine}:
            out[workstream] = mine
        else:
            clipped.append(workstream)
    if clipped and conn is not None:
        try:
            loaded: list[dict[str, Any]] = _workstream_key_cards(conn, clipped, assignee, memo)
        except sqlite3.Error:
            if strict:
                raise
            loaded = []
        for workstream in clipped:
            out[workstream] = [c for c in loaded if c.get("workstream") == workstream]
    return out


def _load_thread_cards(
    db_path: Path,
    *,
    session_id: Optional[str],
    workstream: Optional[str],
    assignee: str,
    limit: Optional[int],
    ungrouped: bool,
    trail_db: Optional[Path],
    gate_targets: Optional[GateTargets] = None,
    workstreams: Optional[Sequence[str]] = None,
    conn: Optional[sqlite3.Connection] = None,
    trail_conn: Optional[sqlite3.Connection] = None,
    live_checks: Optional[Mapping[str, list[dict[str, Any]]]] = None,
    closure_inputs: Optional[ClosureInputs] = None,
) -> Loaded:
    """``({cards, counts}, workstreams, workstream ids, run starts, complete live cards per workstream)`` read over
    ONE `kanban.db` connection and read transaction (the caller's lent ``conn`` when given: never closed, and any
    ``sqlite3.Error`` on it propagates instead of reading as empty).

    A session scope resolves ``workstreams`` for every workstream of the session, never just the displayed page.
    """
    strict = conn is not None
    conn = conn if strict else _open_ro_safe(db_path)
    memo: CardMemo = {}
    # One read transaction: the card page and the workstream snapshots see one committed `kanban.db` revision.
    with closing(conn) if conn is not None and not strict else nullcontext(), read_snapshot(conn):
        result, card_modes, run_starts, scope_workstreams = _thread_card_page(
            conn, session_id=session_id, workstream=workstream, assignee=assignee, limit=limit, ungrouped=ungrouped,
            workstreams=workstreams, strict=strict, memo=memo,
        )
        # A session-scoped query never surfaces context for a workstream outside its own cards.
        queried = {workstream} if workstream and session_id is None else set()
        workstream_ids = sorted({str(c["workstream"]) for c in result["cards"] if c.get("workstream")} | queried | scope_workstreams)
        snapshots = _load_snapshots(conn, db_path, workstream_ids, assignee, strict=strict, memo=memo)
        complete = _complete_live_cards(conn, result["cards"], snapshots, assignee, strict=strict, memo=memo)
    page_ids = {id(c) for c in result["cards"]}
    promote_published_groups(workstream_ids, trail_db, result["cards"],
                       [c for cards in complete.values() for c in cards if id(c) not in page_ids],
                       *(snap[0] for snap in snapshots.values() if snap is not None), trail_conn=trail_conn)
    metas = _resolve_workstreams(
        workstream_ids, card_modes, trail_db=trail_db, cards=result["cards"], db_path=db_path, assignee=assignee,
        snapshots=snapshots, gate_targets=gate_targets, trail_conn=trail_conn, live_checks=live_checks, memo=memo,
        closure_inputs=closure_inputs,
    )
    return result, metas, workstream_ids, run_starts, complete


def thread_cards(
    db_path: Path,
    *,
    session_id: Optional[str] = None,
    workstream: Optional[str] = None,
    assignee: str = WORKER_PROFILE,
    limit: Optional[int] = None,
    trail_db: Optional[Path] = None,
    ungrouped: bool = False,
    gate_targets: Optional[GateTargets] = None,
    workstreams: Optional[Sequence[str]] = None,
    conn: Optional[sqlite3.Connection] = None,
    trail_conn: Optional[sqlite3.Connection] = None,
    live_checks: Optional[Mapping[str, list[dict[str, Any]]]] = None,
    summary_keys: Optional[dict[str, WorkstreamKeys]] = None,
    status_shares: Optional[dict[str, StatusShare]] = None,
    closure_inputs: Optional[ClosureInputs] = None,
) -> dict[str, Any]:
    """Return Factonio Kanban cards for a chat session, one ``workstream`` (or all active cards if omitted).

    ``workstream`` (optionally ANDed with ``session_id``) returns that workstream's complete live card set and a
    ``session_id`` scope every card of every session workstream, unclipped unless ``limit`` is given; ``ungrouped``
    (with ``session_id``) returns the session's workstream-less cards. A ``workstreams`` batch (alone) returns the
    complete live card set of every listed workstream in one read. The unscoped view keeps the newest ``limit``
    (default 100). Additive read-only context: ``workstreams`` (every in-scope workstream, plus an explicitly queried
    ``workstream``), ``arenas`` (Dashboard-safe `/arena` summaries for the same workstreams, newest first) and the
    opt-in `summaries.db` names / attention summaries (`card_summaries`; never created or enqueued here). An optional
    ``gate_targets`` dict receives each in-scope workstream's complete `change_gate_targets` (every card, not the page).
    A lent open ``conn`` (`kanban.db`) / ``trail_conn`` (`trail.db`), each inside the caller's read snapshot, serves
    every store read (no other connection is opened; neither is closed) and any ``sqlite3.Error`` on them propagates.
    A lent ``live_checks`` (`read_live_check_progress`) is the live Mechanical Verification progress read. An optional
    ``summary_keys`` dict receives each workstream's `summaries.db` keys (`enrich_with_summaries` ``keys_out``), and an
    optional ``status_shares`` dict each named workstream's `GET /status` `StatusShare` (``unresolved_attention`` with
    merged PR units settled and no countersign coverage, then the verdict tallies: exactly `status_counts` on the same
    live cards and merged PRs); ``closure_inputs`` the exact `workstream_closure` inputs of each served ``closed``."""
    result, metas, workstream_ids, run_starts, complete = _load_thread_cards(
        db_path, session_id=session_id, workstream=workstream, assignee=assignee, limit=limit, ungrouped=ungrouped,
        trail_db=trail_db, gate_targets=gate_targets, workstreams=workstreams, conn=conn, trail_conn=trail_conn,
        live_checks=live_checks, closure_inputs=closure_inputs,
    )
    for card in result["cards"]:
        card["workstream_mode"] = (metas.get(str(card.get("workstream") or "")) or {}).get("mode")
    result["workstreams"] = metas
    result["counts"]["unresolved_attention"] = _unresolved_attention_count(
        result["cards"], merged_prs_by_workstream={t: entry.get("merged_prs") or () for t, entry in metas.items()},
        governing_by_workstream={t: entry.get("governing_trail") for t, entry in metas.items()},
        coverage_by_workstream=complete,
    )
    if status_shares is not None:
        unresolved = _unresolved_attention_by_workstream(
            result["cards"], merged_prs_by_workstream={t: entry.get("merged_prs") or () for t, entry in metas.items()})
        verdicts = verdict_counts(result["cards"])
        status_shares.update({t: (n, *verdicts[t]) for t, n in unresolved.items() if t})
    result["arenas"] = arena_summaries(workstream_ids, db_path, conn)
    enrich_with_summaries(result["cards"], metas, run_starts, summary_keys)
    return result


def session_workstreams(
    db_path: Path,
    *,
    session_id: Optional[str],
    assignee: str = WORKER_PROFILE,
    trail_db: Optional[Path] = None,
) -> dict[str, Any]:
    """Workstream-first collapsed summaries of every live workstream of chat ``session_id`` (`GET /workstreams`).

    ``{session_id, workstreams: [...], counts: {all, active, attention, done, unresolved_attention, total_cards}}``,
    ordered newest Workstream first by creation time: never ``cards``, never
    ``mechanical_verifications``, never ``report_path``. A blank / missing ``session_id`` fails closed to the
    empty payload; `kanban.db` is opened at most once and a missing or unreadable one reads as empty. Arena
    summaries (each row's ``fallback_name`` topic) come from the same loader as `GET /cards`.
    """
    sid = session_id.strip() if isinstance(session_id, str) else ""
    if not sid:
        return empty_session()
    result, workstreams, workstream_ids, run_starts, _complete = _load_thread_cards(
        db_path, session_id=sid, workstream=None, assignee=assignee, limit=None, ungrouped=False, trail_db=trail_db
    )
    cards = result["cards"]
    enrich_with_summaries(cards, workstreams, run_starts)
    repos = sorted({str(c["pr"]["repo"]) for c in cards if isinstance(c.get("pr"), dict) and c["pr"].get("repo")})
    by_workstream: dict[str, list[dict[str, Any]]] = {}
    for card in cards:
        workstream = card.get("workstream")
        by_workstream.setdefault(workstream if isinstance(workstream, str) and workstream.strip() else "", []).append(card)
    arenas = arena_summaries(workstream_ids, db_path)
    summaries = [
        summarize_workstream(t, group, workstreams.get(t), (workstreams.get(t) or {}).get("governing_trail", []),
                             repos=repos, arenas=arenas)
        for t, group in by_workstream.items()
    ]
    ordered = order_workstreams(summaries)
    return {"session_id": sid, "workstreams": ordered, "counts": session_counts(ordered)}


def _workstream_key_cards(conn: sqlite3.Connection, keys: list[str], assignee: str,
                          memo: Optional[CardMemo] = None) -> list[dict[str, Any]]:
    """Every live Thread Card of the ``keys`` groups (``""``: the workstream-less cards), unclipped."""
    cols, live, col = _task_columns(conn), "assignee = ? AND status != 'archived'", KANBAN_WORKSTREAM_COLUMN
    named = [k for k in keys if k]
    rows = [dict(r) for r in chunked_in_query(
        conn, f"SELECT {cols} FROM tasks WHERE {live} AND {col} IN ({{placeholders}}) ORDER BY created_at DESC",
        named, prefix_params=(assignee,),
    )]
    if "" in keys:
        rows += [dict(r) for r in conn.execute(
            f"SELECT {cols} FROM tasks WHERE {live} AND ({col} IS NULL OR {col} = '') ORDER BY created_at DESC",
            (assignee,),
        )]
    ids = [r["id"] for r in rows]
    runs = decode_run_metadata(load_runs_by_task(conn, ids), memo) if ids else {}
    parents = load_card_parents(conn, ids) if ids else {}
    cards: list[dict[str, Any]] = _build_thread_cards(rows, runs, parents, memo)["cards"]
    return cards


@contextmanager
def _strict_trail(trail_db: Optional[Path], strict: bool) -> Iterator[Optional[sqlite3.Connection]]:
    """``strict``: the open `trail.db` (one read snapshot) lent to every trail reader so its ``sqlite3.Error`` /
    ``OSError`` propagates; ``None`` when absent or not ``strict`` (each reader then degrades on its own)."""
    path = resolve_db_path(trail_db)
    if not strict or not trail_db_exists(path):
        yield None
        return
    with closing(query_trail_ro(path)) as tconn, read_trail_snapshot(tconn):
        yield tconn


def _status_unresolved(
    conn: sqlite3.Connection, db_path: Path, keys: list[str], *, assignee: str,
    repos: Optional[Mapping[str, Any]], trail_db: Optional[Path], strict: bool,
    known: Optional[Mapping[str, StatusShare]] = None, memo: Optional[CardMemo] = None,
) -> int:
    """`_unresolved_attention_count` over every live card of the attention ``keys`` groups, merged PR units settled
    from `trail.db` (read only when a named workstream needs attention). ``strict`` raises where a nested store read
    (workstream snapshots, `trail.db`, `repos.json`) would otherwise degrade. ``known``: named workstreams' shares
    already decided on this exact store state (`thread_cards` ``status_shares``); only the other keys are read.
    ``memo``: the read's `CardMemo`."""
    known = known or {}
    named = [k for k in keys if k]
    fresh = [k for k in keys if not k or k not in known]  # every group no `known` share decides
    fresh_named = [k for k in fresh if k]
    memo = {} if memo is None else memo
    cards = _workstream_key_cards(conn, fresh, assignee, memo) if fresh else []
    merged: Mapping[str, Sequence[Any]] = {}
    if named:  # the same store reads fail closed whether or not a share is reused
        snapshots = _load_snapshots(conn, db_path, fresh_named, assignee, strict=strict, memo=memo)
        snapshot_rows = [row for snap in snapshots.values() if snap is not None for row in snap[0]]
        registry = repos if repos is not None else registry_snapshot()[0]
        if registry is None and strict:
            raise OSError("repos.json is unreadable")
        with _strict_trail(trail_db, strict) as tconn:
            if fresh_named:
                promote_published_groups(fresh_named, trail_db, cards, snapshot_rows, trail_conn=tconn)
                merged = _facade().merged_prs_from_trail(
                    fresh_named, card_prs_by_workstream=collect_card_prs_by_workstream([*cards, *snapshot_rows]),
                    repo_aliases=registered_repo_aliases(registry or {}), db_path=trail_db, **lent_trail_conn(tconn),
                )
    reused = sum(int(known[k][0]) for k in named if k in known)
    return reused + _unresolved_attention_count(cards, merged_prs_by_workstream=merged)


def _status_counts_on_conn(
    conn: sqlite3.Connection, db_path: Path, *, assignee: str, repos: Optional[Mapping[str, Any]],
    trail_db: Optional[Path], strict: bool, known: Optional[Mapping[str, StatusShare]] = None,
) -> dict[str, int]:
    counts = status_tally(conn, assignee)
    if not counts["total"]:
        return counts
    memo: CardMemo = {}  # one read transaction: run metadata the verdicts decode is decoded once
    rejected, inconclusive, keys = verdict_tally(conn, assignee, known, partial(decoded_metadata, memo=memo))
    counts["rejected"], counts["inconclusive"] = rejected, inconclusive
    counts["attention"] = counts["blocked"] + counts["triage"] + rejected + inconclusive
    keys |= held_workstream_keys(conn, assignee)
    if keys:
        counts["unresolved_attention"] = _status_unresolved(
            conn, db_path, sorted(keys), assignee=assignee, repos=repos, trail_db=trail_db, strict=strict, known=known,
            memo=memo,
        )
    return counts


def status_counts(
    db_path: Path,
    *,
    assignee: str = WORKER_PROFILE,
    repos: Optional[Mapping[str, Any]] = None,
    trail_db: Optional[Path] = None,
) -> dict[str, int]:
    """Exact, unclipped `GET /status` ``counts`` (every `thread_cards` ``counts`` key) over all live cards.

    One read-only `kanban.db` connection and read snapshot: SQL ``GROUP BY status`` for the status / ``total``
    counts and a latest-run projection for ``rejected`` / ``inconclusive``. Only attention-bearing workstreams
    load their cards (and read `trail.db` merged PRs, ``repos`` registry aliases) for ``unresolved_attention``;
    no `summaries.db`, arena or live-progress I/O ever. A missing, unreadable or corrupt `kanban.db` yields zeros.
    """
    try:
        return _status_counts(db_path, assignee=assignee, repos=repos, trail_db=trail_db, strict=False)
    except sqlite3.Error:
        return empty_counts()


def status_counts_or_raise(
    db_path: Path,
    *,
    assignee: str = WORKER_PROFILE,
    repos: Optional[Mapping[str, Any]] = None,
    trail_db: Optional[Path] = None,
    shares: Optional[Mapping[str, StatusShare]] = None,
) -> dict[str, int]:
    """`status_counts`, raising ``sqlite3.Error`` / ``OSError`` wherever any store read (`kanban.db`, its workstream
    snapshots, `trail.db`, `repos.json`) would yield zeros or degraded counts, so a memo only stores complete reads.
    ``shares``: named workstreams' `StatusShare` a read of the same store state already decided (`thread_cards`
    ``status_shares``); their cards are not re-read."""
    return _status_counts(db_path, assignee=assignee, repos=repos, trail_db=trail_db, strict=True, known=shares)


def _status_counts(
    db_path: Path, *, assignee: str, repos: Optional[Mapping[str, Any]], trail_db: Optional[Path], strict: bool,
    known: Optional[Mapping[str, StatusShare]] = None,
) -> dict[str, int]:
    conn = _open_ro_safe(db_path)
    if conn is None:
        raise sqlite3.OperationalError("kanban.db is missing or unreadable")
    with closing(conn), read_snapshot(conn):
        return _status_counts_on_conn(conn, db_path, assignee=assignee, repos=repos, trail_db=trail_db, strict=strict,
                                      known=known)


def scope_loose_held_cards(conn: sqlite3.Connection, session_id: Optional[str], assignee: str = WORKER_PROFILE
                           ) -> list[dict[str, Any]]:
    """Thread Cards of every live ``blocked`` / ``triage`` workstream-less (NULL / blank workstream) card of
    ``assignee``: all of them (``session_id`` ``None``) or chat ``session_id``'s stamped and subscribed ones.
    ``sqlite3.Error`` propagates (callers fail closed)."""
    col = KANBAN_WORKSTREAM_COLUMN
    where = ["assignee = ?", "status IN ('blocked', 'triage')",
             f"({col} IS NULL OR TRIM({col}, char(9, 10, 11, 12, 13, 32)) = '')"]
    params: list[Any] = [assignee]
    if session_id is not None:
        session_scope(conn, session_id, assignee, where, params)
    rows = [dict(r) for r in conn.execute(
        f"SELECT {_task_columns(conn)} FROM tasks WHERE {' AND '.join(where)} ORDER BY created_at DESC", params)]
    ids = [r["id"] for r in rows]
    runs = decode_run_metadata(load_runs_by_task(conn, ids)) if ids else {}
    cards: list[dict[str, Any]] = _build_thread_cards(rows, runs, load_card_parents(conn, ids) if ids else {})["cards"]
    return cards


def load_card_parents(conn: sqlite3.Connection, task_ids: list[Any], *, strict: bool = False) -> dict[str, list[str]]:
    """Parent ids of ``task_ids`` from ``task_links`` (else legacy ``task_deps``); ``{}`` when neither is readable.
    ``strict`` skips only a missing ``task_links`` and raises any other read error: ``{}`` means the read succeeded."""
    for link_table in ("task_links", "task_deps"):
        try:
            parents_by_child: dict[str, list[str]] = {}
            query = f"SELECT parent_id, child_id FROM {link_table} WHERE child_id IN ({{placeholders}})"
            for edge in chunked_in_query(conn, query, task_ids):
                parents_by_child.setdefault(edge["child_id"], []).append(edge["parent_id"])
            return parents_by_child
        except sqlite3.Error as exc:
            if strict and (link_table == "task_deps" or str(exc) != "no such table: task_links"):
                raise
    return {}


def _stamp_card_modes(
    rows: list[dict[str, Any]], runs_by_task: dict[str, list[dict[str, Any]]], memo: Optional[CardMemo] = None
) -> dict[str, dict[str, Any]]:
    card_modes: dict[str, dict[str, Any]] = {}
    settled: set[str] = set()  # no later card can change these (only `investigate` stamps carry a report path)
    # Oldest first, so a workstream's root card stamps its mode before any follow-up card.
    for r in reversed(rows):
        if not r.get("workstream") or str(r["workstream"]) in settled:
            continue
        mode = workstream_mode_once(r, runs_by_task.get(r["id"], []), memo)
        if mode is not None:
            workstream_modes = card_modes.setdefault(str(r["workstream"]), {"mode": mode["mode"], "report_path": None})
            if workstream_modes["mode"] == mode["mode"] and not workstream_modes["report_path"]:
                workstream_modes["report_path"] = mode["report_path"]
            if workstream_modes["report_path"] or workstream_modes["mode"] != "investigate":
                settled.add(str(r["workstream"]))
    return card_modes


def _card_vendor(r: Mapping[str, Any], panel_vendor: Any) -> Optional[str]:
    """The Card's model vendor: the panel lane stamp, else inferred from ``(provider, model)``.

    A tainted panel stamp fails closed to ``None`` instead of falling back to the model fields.
    """
    if isinstance(panel_vendor, str) and panel_vendor.strip():
        return _barrier_str(panel_vendor.strip())
    return _barrier_str(infer_model_vendor(r.get("provider_override"), r.get("model_override")))


def _newest_run_head_sha(runs: list[dict[str, Any]]) -> Optional[str]:
    """The lowercase full ``head_sha`` of the newest run's metadata, else ``None`` (abbreviated / missing / malformed)."""
    head = parse_json_dict(runs[-1].get("metadata")).get("head_sha") if runs else None
    return str(head).lower() if is_full_sha(head) else None


def _thread_card(
    r: dict[str, Any], st: str, runs: list[dict[str, Any]], parents: list[str], now_ts: float,
    memo: Optional[CardMemo] = None,
) -> dict[str, Any]:
    created = r.get("created_at")
    completed = r.get("completed_at")
    elapsed = None
    if created:
        end = float(completed) if completed else now_ts
        elapsed = max(0, int(end - float(created)))
    phase = classify_phase(r)
    verdict = card_verdict(phase, st, runs)
    # Each stamp parser reads only `card_header_block(body)`, which is idempotent: cut the header once per card.
    header = header_once(r, memo)
    header = card_header_block(r.get("body")) if header is None else header
    panel_tag = parse_panel_tag(header) if phase in VERIFY_PHASES else None
    arena_tag = parse_arena_tag(header)
    pr_ref, local_target = targets_once(r, runs, memo)
    if pr_ref is not None:
        pr_ref = {**pr_ref, "head_sha": _newest_run_head_sha(runs)}
    panel_vendor = (panel_tag or {}).get("vendor")
    return {
        "id": r["id"],
        "title": r["title"],
        "status": st,
        "phase": phase,
        "workstream": r.get("workstream"),
        "parents": parents,
        "model": r.get("model_override"),
        "provider": r.get("provider_override"),
        "block_kind": r.get("block_kind"),
        "block_reason": r.get("result") if st in ("blocked", "triage") else None,
        "pr": pr_ref,
        "local_target": local_target,
        "runs": len(runs),
        "retries": max(0, len(runs) - 1),
        "unit": parse_unit_slug(header),
        "elapsed_seconds": elapsed,
        "created_at": created,
        "completed_at": completed,
        "started_at": r.get("started_at"),
        "session_id": r.get("session_id"),
        "active_duration_seconds": _active_duration_seconds(runs, now_ts),
        "verdict": verdict,
        "summary": _card_summary(r, st, runs),
        "last_outcome": runs[-1].get("outcome") if runs else None,
        "last_error": _card_last_error(r, st, runs),
        "panel_id": (panel_tag or {}).get("panel_id"),
        "panel_vendor": panel_vendor,
        "vendor": _card_vendor(r, panel_vendor),
        "arena_id": (arena_tag or {}).get("arena_id"),
        "arena_role": (arena_tag or {}).get("role"),
        "arena_slot": (arena_tag or {}).get("slot"),
        "arena_vendor": (arena_tag or {}).get("vendor"),
        "arena_target": (arena_tag or {}).get("target"),
    }


_UNSCOPED_LIMIT = 100


def _query_thread_task_rows(
    conn: sqlite3.Connection,
    *,
    session_id: Optional[str],
    workstream: Optional[str],
    assignee: str,
    limit: Optional[int],
    ungrouped: bool = False,
    workstreams: Optional[Sequence[str]] = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """``(newest-first card rows, scope workstreams)`` scoped to ``workstream``, the ``workstreams`` batch and / or chat
    ``session_id`` for ``assignee``.

    Archived cards (closed PRs, archived workstreams) leave every live view here, at the SQL boundary. Only the
    unscoped view is clipped by default; ``ungrouped`` needs a session and no workstream (fail closed otherwise).
    """
    where = ["assignee = ?", "status != 'archived'"]
    params: list[Any] = [assignee]
    if ungrouped and (workstream or session_id is None):
        return [], []
    if workstreams is not None:
        if workstream or session_id is not None or ungrouped:
            return [], []
        batch = sorted(set(workstreams))
        where.append(f"{KANBAN_WORKSTREAM_COLUMN} IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(batch))
        rows = conn.execute(
            f"SELECT {_task_columns(conn)} FROM tasks WHERE {' AND '.join(where)} ORDER BY created_at DESC", params
        ).fetchall()
        return [dict(r) for r in rows], batch
    if workstream:
        where.append(f"{KANBAN_WORKSTREAM_COLUMN} = ?")
        params.append(workstream)
    elif ungrouped:
        col = KANBAN_WORKSTREAM_COLUMN
        where.append(f"({col} IS NULL OR TRIM({col}, char(9, 10, 11, 12, 13, 32)) = '')")
    workstream_ids: list[str] = []
    if session_id is not None:
        # An explicit session_id always applies (ANDed with any workstream); a blank one fails closed.
        session_id = session_id.strip()
        if not session_id:
            return [], []
        workstream_ids = session_scope(conn, session_id, assignee, where, params)
    elif not workstream and limit is None:
        limit = _UNSCOPED_LIMIT

    clip = " LIMIT ?" if limit is not None else ""
    rows = conn.execute(
        f"SELECT {_task_columns(conn)} FROM tasks WHERE {' AND '.join(where)} ORDER BY created_at DESC{clip}",
        [*params, int(limit)] if limit is not None else params,
    ).fetchall()
    return [dict(r) for r in rows], ([] if workstream or ungrouped else workstream_ids)


def _task_columns(conn: sqlite3.Connection) -> str:
    """The `tasks` columns a Thread Card is built from (``last_failure_error`` only when the schema has it)."""
    task_extra = ", last_failure_error" if "last_failure_error" in _facade()._table_columns(conn, "tasks") else ""
    return (f"id, title, assignee, status, {WORKSTREAM_SELECT}, session_id, skills, model_override, provider_override, "
            f"block_kind, created_at, started_at, completed_at, result, body{task_extra}")


def _build_thread_cards(
    rows: list[dict[str, Any]],
    runs_by_task: dict[str, list[dict[str, Any]]],
    parents_by_child: dict[str, list[str]],
    memo: Optional[CardMemo] = None,
) -> dict[str, Any]:
    """``{cards, counts}`` with status, rejected/inconclusive verdict, and attention counts (each card's parses shared
    through ``memo``, else through a memo of this call)."""
    memo = {} if memo is None else memo
    counts = empty_counts()
    cards: list[dict[str, Any]] = []
    now_ts = time.time()
    for r in rows:
        st = str(r.get("status") or "")
        if st in counts:
            counts[st] += 1
        card = _thread_card(r, st, runs_by_task.get(r["id"], []), parents_by_child.get(r["id"], []), now_ts, memo)
        if card["verdict"] in REJECT_VERDICTS:
            counts["rejected"] += 1
        elif card["verdict"] in INCONCLUSIVE_VERDICTS:
            counts["inconclusive"] += 1
        cards.append(card)
    counts["attention"] = (
        counts["blocked"] + counts["triage"] + counts["rejected"] + counts["inconclusive"]
    )
    counts["total"] = len(cards)
    return {"cards": cards, "counts": counts}


Page = tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Optional[float]], set[str]]


def _thread_card_page(
    conn: Optional[sqlite3.Connection],
    *,
    session_id: Optional[str],
    workstream: Optional[str],
    assignee: str,
    limit: Optional[int],
    ungrouped: bool = False,
    workstreams: Optional[Sequence[str]] = None,
    strict: bool = False,
    memo: Optional[CardMemo] = None,
) -> Page:
    """``({cards, counts}, {workstream: card-stamped mode}, {card id: latest run start}, session workstreams)`` over the
    request's connection; empty when the database is missing or unreadable (fail closed; ``strict`` re-raises)."""
    empty: Page = ({"cards": [], "counts": empty_counts()}, {}, {}, set())
    if conn is None:
        return empty
    try:
        rows, workstream_ids = _query_thread_task_rows(
            conn, session_id=session_id, workstream=workstream, assignee=assignee, limit=limit, ungrouped=ungrouped,
            workstreams=workstreams,
        )
        task_ids = [r["id"] for r in rows]
        runs_by_task: dict[str, list[dict[str, Any]]] = {}
        parents_by_child: dict[str, list[str]] = {}
        if task_ids:
            runs_by_task = decode_run_metadata(load_runs_by_task(conn, task_ids), memo)
            parents_by_child = load_card_parents(conn, task_ids)
            remember_cards(rows, runs_by_task, memo)
        card_modes = _stamp_card_modes(rows, runs_by_task, memo)
        built = _build_thread_cards(rows, runs_by_task, parents_by_child, memo)
        return built, card_modes, latest_run_starts(runs_by_task), set(workstream_ids)
    except sqlite3.Error:
        if strict:
            raise
        return empty
