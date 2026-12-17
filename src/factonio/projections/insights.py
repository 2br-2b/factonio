"""`GET /v2/insights`: one bucket series (daily, or hourly for ``24h``) and the KPI tiles folded from it (Humble
Object), plus the opt-in ``performance`` series (`projections/performance.py`) over the same buckets.

Pure core (zero I/O): `card_facts` turns loaded cards and runs into dated facts with the existing `metrics.kpi` rules
(verdicts, `[escape]` cards, Unit retries, active phase durations); `bucket_edges`, `fold_buckets`, `fold_tiles`
and `project` bucket them and fold every tile from that one bucket list, never from a second query.
Thin shell: `load_snapshot` reads `kanban.db`, `trail.db` and the strict `repos.read_registry` read-only once per watermark (memoized);
`insights` filters by repository and projects. With ``performance``, `load_paired` reads the quality inputs, the
board's finished worker runs and raw `trail.db` receipt rows in the same per-store transactions; receipts and
observation summaries are scoped to the requested repository before they are parsed or reduced, and the request
retries boundedly while the store watermark moves.
"""

from __future__ import annotations

import bisect
import math
import re
import sqlite3
from datetime import date
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple, Optional

from ..foundation.store_kanban import (
    WORKSTREAM_SELECT,
    board_generation,
    chunked_in_query,
    current_board,
    read_snapshot,
    resolve_kanban_db_path,
)
from ..foundation.vocabulary import MECHANICAL_VERIFY_DECISIONS, VERIFY_PHASES, WORKER_PROFILE
from ..metrics.card_repos import observation_run_keys, observation_workstream_repos, resolve_workstream_repo
from ..metrics.observation import RunSummary, finite_number, summary_matches
from ..metrics.observation_store import read_run_summaries
from ..metrics.kpi import metric_runs, metric_tasks, percentile, phase_active_seconds, unit_executions, verdict_key
from .. import trail
from ..trail.decisions import workstream_repos_on_conn
from ..verification.panel import card_targets, card_verdict, classify_phase, parse_unit_slug
from . import memo, performance
from .repos import read_registry
from .watermark import STORE_UNAVAILABLE, StoreUnavailableError, has_table, open_kanban, open_trail, read_watermark

RANGES: tuple[str, ...] = ("7d", "30d", "all")  # whole-day buckets
HOURLY_RANGE = "24h"
QUERY_RANGES: tuple[str, ...] = (HOURLY_RANGE, *RANGES)
DEFAULT_RANGE = "30d"
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
MAX_ALL_BUCKETS = 60
PHASES: tuple[tuple[str, str], ...] = (
    ("define", "Define"), ("design", "Design"), ("build", "Build"), ("verify-code", "Code Check"),
    ("verify-behavior", "Behavior Check"),
)
_PHASE_KEYS = frozenset(p for p, _ in PHASES)


class Fact(NamedTuple):
    """One dated observation: ``kind`` is ``code`` / ``behavior`` (``value`` 1.0 pass, 0.0 reject or inconclusive),
    ``escape``, ``unit`` (``value`` = executions), ``started`` (a workstream's earliest live card), ``first`` (a
    workstream's earliest card, any status) or ``phase:<phase>`` (``value`` = active seconds)."""

    kind: str
    ts_ms: int
    workstream: Optional[str]
    value: float


class UnknownRepoError(ValueError):
    """The ``repo`` filter names no registered repository slug."""


# --- pure core ------------------------------------------------------------------------------------------------


def _ms(value: Any) -> Optional[int]:
    """Epoch seconds -> integer milliseconds; ``None`` for a missing, boolean, non-numeric, non-finite or
    overflowing value."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or finite_number(value * 1000) is None:
        return None
    return int(value * 1000)


def _workstream(task: Mapping[str, Any]) -> Optional[str]:
    value = task.get("workstream")
    return value if isinstance(value, str) and value else None


def _unit_facts(builds: Sequence[dict[str, Any]], runs_by_task: Mapping[str, list[dict[str, Any]]]) -> list[Fact]:
    """One ``unit`` fact per executed Build Unit (`kpi.unit_executions`), dated by its earliest counted Build card
    (a cancelled card that never ran is not counted, as in `verification.panel.summarize_unit_retries`)."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for task in builds:
        slug = parse_unit_slug(task.get("body"))
        key = (str(task.get("workstream") or ""), slug) if slug is not None else ("#card", str(task["id"]))
        groups.setdefault(key, []).append(task)
    out = []
    for group in groups.values():
        dated = [ms for ms in (_ms(t.get("created_at")) for t in group
                               if str(t.get("status") or "").lower() != "cancelled" or runs_by_task.get(t["id"]))
                 if ms is not None]
        for executions in unit_executions(group, runs_by_task) if dated else []:
            out.append(Fact("unit", min(dated), _workstream(group[0]), float(executions)))
    return out


def _card_fact(task: dict[str, Any], runs: list[dict[str, Any]]) -> list[Fact]:
    """The verdict, escape and phase-duration facts of one card."""
    ws, status, phase = _workstream(task), str(task.get("status") or ""), classify_phase(task)
    created, completed = _ms(task.get("created_at")), _ms(task.get("completed_at"))
    out = []
    if created is not None and str(task.get("title") or "").lower().startswith("[escape]"):
        out.append(Fact("escape", created, ws, 1.0))
    # A not-yet-done Verify card can already carry a verdict (blocked -> inconclusive, changes requested -> reject).
    verdict_at = next((ms for ms in (completed, _ms(runs[-1].get("ended_at")) if runs else None, created)
                       if ms is not None), None)
    if phase in VERIFY_PHASES and verdict_at is not None:
        key = verdict_key(card_verdict(phase, status, runs))
        if key is not None:
            out.append(Fact("code" if phase == "verify-code" else "behavior", verdict_at, ws, float(key == "pass")))
    at = completed if completed is not None else created
    if phase in _PHASE_KEYS and status == "done" and at is not None:
        seconds = phase_active_seconds(task, runs)
        if seconds > 0 and math.isfinite(seconds):
            out.append(Fact(f"phase:{phase}", at, ws, seconds))
    return out


def card_facts(tasks: Iterable[dict[str, Any]], runs_by_task: Mapping[str, list[dict[str, Any]]]) -> list[Fact]:
    """Every fact of ``tasks`` (chronological Factonio cards, archived included) and their ``runs_by_task``."""
    facts: list[Fact] = []
    first: dict[Optional[str], int] = {}
    started: dict[str, int] = {}
    builds = []
    for task in tasks:
        ws, created = _workstream(task), _ms(task.get("created_at"))
        if created is not None:
            first[ws] = min(first.get(ws, created), created)
            if ws is not None and task.get("status") != "archived":
                started[ws] = min(started.get(ws, created), created)
        if classify_phase(task) == "build":
            builds.append(task)
        facts += _card_fact(task, runs_by_task.get(task["id"], []))
    facts += _unit_facts(builds, runs_by_task)
    facts += [Fact("started", ms, ws, 1.0) for ws, ms in started.items()]
    facts += [Fact("first", ms, ws, 0.0) for ws, ms in first.items()]
    return facts


def for_repo(facts: Iterable[Fact], workstream_repos: Mapping[str, Optional[str]], repo: str) -> list[Fact]:
    """``facts`` whose workstream resolves to ``repo`` (``owner/repo``, case-insensitive)."""
    want = repo.lower()
    return [f for f in facts if f.workstream is not None
            and (workstream_repos.get(f.workstream) or "").lower() == want]


def bucket_edges(range_key: str, now_ms: int, first_ms: Optional[int],
                 day_ms: Optional[int] = None) -> list[tuple[int, int]]:
    """Contiguous equal-width ``[start_ms, end_ms)`` buckets ending at the end of ``now_ms``'s UTC day: 7 or 30
    daily ones, or for ``all`` at most `MAX_ALL_BUCKETS` whole-day-width ones reaching back to ``first_ms``'s day.
    ``24h`` is 24 hourly ones ending with the current UTC hour, or exactly the UTC day starting at ``day_ms``."""
    if range_key == HOURLY_RANGE:
        last = day_ms + DAY_MS if day_ms is not None else (now_ms // HOUR_MS + 1) * HOUR_MS
        return [(last - DAY_MS + i * HOUR_MS, last - DAY_MS + (i + 1) * HOUR_MS) for i in range(24)]
    end = (now_ms // DAY_MS + 1) * DAY_MS
    if range_key == "all":
        start_day = (min(first_ms, now_ms) // DAY_MS) * DAY_MS if first_ms is not None else end - DAY_MS
        days = (end - start_day) // DAY_MS
        width = -(-days // MAX_ALL_BUCKETS)
        count = -(-days // width)
    elif range_key in ("7d", "30d"):
        width, count = 1, int(range_key[:-1])
    else:
        raise ValueError(f"range must be one of {', '.join(QUERY_RANGES)}")
    start = end - count * width * DAY_MS
    return [(start + i * width * DAY_MS, start + (i + 1) * width * DAY_MS) for i in range(count)]


def _empty_bucket(start_ms: int, end_ms: int) -> dict[str, Any]:
    return {"start_ms": start_ms, "end_ms": end_ms, "code_check": {"pass": 0, "total": 0},
            "behavior_check": {"pass": 0, "total": 0}, "escapes": {"escaped": 0, "verified": 0},
            "retries": {"retries": 0, "units": 0}, "workstreams_started": 0}


def _add(bucket: dict[str, Any], fact: Fact) -> None:
    if fact.kind in ("code", "behavior"):
        tally = bucket[f"{fact.kind}_check"]
        tally["total"] += 1
        tally["pass"] += int(fact.value == 1.0)
    elif fact.kind == "escape":
        bucket["escapes"]["escaped"] += 1
    elif fact.kind == "unit":
        bucket["retries"]["units"] += 1
        bucket["retries"]["retries"] += max(0, int(fact.value) - 1)
    elif fact.kind == "started":
        bucket["workstreams_started"] += 1


def _index(edges: Sequence[tuple[int, int]], ts_ms: int) -> Optional[int]:
    """The bucket holding ``ts_ms`` (start inclusive, end exclusive), else ``None``."""
    if not edges or not edges[0][0] <= ts_ms < edges[-1][1]:
        return None
    return bisect.bisect_right([start for start, _ in edges], ts_ms) - 1


def fold_buckets(facts: Iterable[Fact], edges: Sequence[tuple[int, int]]) -> list[dict[str, Any]]:
    """The bucket series over ``edges``. Each bucket's ``escapes.verified`` is its pass count of the window's
    dominant Verify stream (Code Check unless Behavior Check has more passes over the whole window), so it stays
    additive: its window sum is the `kpi` escape denominator ``max(Code Check passes, Behavior Check passes)``,
    independent of bucket width."""
    buckets = [_empty_bucket(start, end) for start, end in edges]
    for fact in facts:
        i = _index(edges, fact.ts_ms)
        if i is not None:
            _add(buckets[i], fact)
    code, behavior = (sum(b[s]["pass"] for b in buckets) for s in ("code_check", "behavior_check"))
    stream = "code_check" if code >= behavior else "behavior_check"
    for b in buckets:
        b["escapes"]["verified"] = b[stream]["pass"]
    return buckets


TileTerm = Callable[[Sequence[Mapping[str, Any]]], int]


def _sum(section: str, field: Optional[str] = None) -> TileTerm:
    """The window total of one additive bucket field (``bucket[section][field]``, or ``bucket[section]``)."""
    return lambda buckets: sum(b[section] if field is None else b[section][field] for b in buckets)


# (key, label, window numerator, window denominator) folded from additive bucket fields; a ``None`` denominator
# marks a count tile (``1``).
TILES: tuple[tuple[str, str, TileTerm, Optional[TileTerm]], ...] = (
    ("code_check_pass_rate", "Code Check pass rate", _sum("code_check", "pass"), _sum("code_check", "total")),
    ("behavior_check_pass_rate", "Behavior Check pass rate", _sum("behavior_check", "pass"),
     _sum("behavior_check", "total")),
    ("escape_rate", "Escape rate", _sum("escapes", "escaped"), _sum("escapes", "verified")),
    ("avg_retries", "Avg retries per unit", _sum("retries", "retries"), _sum("retries", "units")),
    ("workstreams_count", "Workstreams started", _sum("workstreams_started"), None),
)


def _ratio(buckets: Sequence[Mapping[str, Any]], num: TileTerm,
           den: Optional[TileTerm]) -> tuple[int, int, Optional[float]]:
    """``(numerator, denominator, numerator / denominator or None when it is 0)`` over ``buckets``."""
    numerator = num(buckets)
    denominator = 1 if den is None else den(buckets)
    return numerator, denominator, (numerator / denominator if denominator else None)


def fold_tiles(buckets: Sequence[Mapping[str, Any]],
               previous: Optional[Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """Every tile from ``buckets`` alone: ``value = numerator / denominator`` over the window totals (``None`` when
    the denominator is 0), ``previous`` the same over the preceding window's buckets (``None`` without one) and
    ``delta = value - previous``."""
    tiles = []
    for key, label, num, den in TILES:
        numerator, denominator, value = _ratio(buckets, num, den)
        prior = _ratio(previous, num, den)[2] if previous is not None else None
        delta = value - prior if value is not None and prior is not None else None
        tiles.append({"key": key, "label": label, "value": value, "previous": prior, "delta": delta,
                      "numerator": numerator, "denominator": denominator})
    return tiles


def _median_1dp(values: Sequence[float]) -> Optional[float]:
    """The overflow-free median (`performance.median`) of finite ``values``, rounded to 0.1."""
    value = performance.median(values)
    return None if value is None else round(value, 1)


def phase_durations(facts: Iterable[Fact], start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    """Median / p90 active seconds of the done cards of each phase completed in ``[start_ms, end_ms)``."""
    samples: dict[str, list[float]] = {p: [] for p, _ in PHASES}
    for fact in facts:
        phase = fact.kind.removeprefix("phase:")
        if fact.kind.startswith("phase:") and phase in samples and start_ms <= fact.ts_ms < end_ms:
            samples[phase].append(fact.value)
    return [{"phase": p, "label": label, "count": len(samples[p]), "median_seconds": _median_1dp(samples[p]),
             "p90_seconds": percentile(samples[p], 90)} for p, label in PHASES]


def first_ms(facts: Iterable[Fact]) -> Optional[int]:
    return min((f.ts_ms for f in facts if f.kind == "first"), default=None)


def project(facts: Sequence[Fact], *, range_key: str, repo: Optional[str], now_ms: int,
            edges: Optional[Sequence[tuple[int, int]]] = None) -> dict[str, Any]:
    """The `/v2/insights` payload of already repo-filtered ``facts``; ``repo`` is echoed (a registered slug).
    ``edges`` (default `bucket_edges` of ``range_key``) are the shared buckets. Every section shares the time cut
    of `performance.Window`: no fact after ``now_ms``, and the previous window (shifted back by the full span)
    stops at ``now_ms`` shifted back by that span."""
    edges = edges or bucket_edges(range_key, now_ms, first_ms(facts))
    current = [f for f in facts if f.ts_ms <= now_ms]
    buckets = fold_buckets(current, edges)
    previous = None
    if range_key != "all":
        span = edges[-1][1] - edges[0][0]
        previous = fold_buckets([f for f in facts if f.ts_ms <= now_ms - span], [(s - span, e - span) for s, e in edges])
    return {"range": range_key, "repo": repo, "buckets": buckets, "tiles": fold_tiles(buckets, previous),
            "phase_durations": phase_durations(current, edges[0][0], edges[-1][1]), "generated_ms": now_ms}


QUERY_PARAMS: tuple[str, ...] = ("range", "repo", "performance", "day", "phase", "route")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class Query(NamedTuple):
    range_key: str
    repo: Optional[str]
    day_ms: Optional[int]
    performance: bool
    phase: Optional[str]
    route: Optional[str]


def _day_ms(raw: str, range_key: str, now_ms: int) -> int:
    if range_key != HOURLY_RANGE:
        raise ValueError("day is only valid with range=24h.")
    try:
        day = date.fromisoformat(raw) if _DAY_RE.fullmatch(raw) else None
    except ValueError:
        day = None
    ms = (day - date(1970, 1, 1)).days * DAY_MS if day is not None else -1
    if not 0 <= ms <= now_ms // DAY_MS * DAY_MS:
        raise ValueError("day must be a real, non-future UTC date (YYYY-MM-DD).")
    return ms


def parse_query(query: Mapping[str, str], now_ms: int) -> Query:
    """The validated `/v2/insights` query (single-valued, known names); ``ValueError`` (a safe message, never the
    raw input) otherwise. ``phase`` / ``route`` choices are checked against the scoped data by `insights`."""
    range_key = query.get("range", DEFAULT_RANGE)
    if range_key not in QUERY_RANGES:
        raise ValueError(f"range must be one of {', '.join(QUERY_RANGES)}.")
    performance = query.get("performance")
    if performance not in (None, "1"):
        raise ValueError("performance must be 1 when given.")
    if performance is None and ("phase" in query or "route" in query):
        raise ValueError("phase and route are only valid with performance=1.")
    day = _day_ms(query["day"], range_key, now_ms) if "day" in query else None
    return Query(range_key, query.get("repo"), day, performance == "1", query.get("phase"), query.get("route"))


class InvalidSelectionError(ValueError):
    """A ``phase`` or ``route`` that is not one of the scoped worker choices."""


def _choice(value: Optional[str], choices: Sequence[str], name: str) -> Optional[str]:
    if value is not None and value not in choices:
        raise InvalidSelectionError(f"{name} must be one of the served {name} choices.")
    return value


# --- thin shell -----------------------------------------------------------------------------------------------


def _cards_by_workstream(tasks: Sequence[dict[str, Any]],
                         runs_by_task: Mapping[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """``{workstream: cards newest first, each with its ``pr`` / ``local_target``}``."""
    by_ws: dict[str, list[dict[str, Any]]] = {}
    for task in reversed(tasks):
        ws = _workstream(task)
        if ws is not None:
            pr, local = card_targets(task, runs_by_task.get(task["id"], []))
            by_ws.setdefault(ws, []).append({**task, "pr": pr, "local_target": local})
    return by_ws


Snapshot = tuple[list[Fact], dict[str, Optional[str]], dict[str, Any]]
ReceiptRows = list[dict[str, Any]]


class PerformanceInputs(NamedTuple):
    """The board and `trail.db` side of the performance series, read in the same per-store transactions as the
    quality `Snapshot`: finished worker runs, the complete Card set and Workstream trail slugs
    `card_repos.observation_run_keys` scopes them with, every board Card's Workstream (``None``: unassigned, still a
    known Card for the receipt identity check), each Workstream's strictly attributed registered slug
    (`card_repos.observation_workstream_repos`) and every raw Mechanical Verification decision row, parsed only once
    a request has scoped it (`performance.scoped_receipts`)."""

    runs: list[performance.WorkerRun]
    cards: list[dict[str, Any]]
    card_workstreams: dict[str, Optional[str]]
    trail_repos: dict[str, str]
    run_repos: dict[str, Optional[str]]
    receipts: ReceiptRows


def _read_trail(workstreams: Iterable[str], receipts: bool) -> tuple[dict[str, str], ReceiptRows]:
    """Each workstream's newest ``start_workstream`` repo slug (and, with ``receipts``, every Mechanical
    Verification decision row, unparsed) in one read transaction, read strictly: an absent `trail.db` (or one without a
    ``decisions`` table) is empty, any read error on an existing one propagates."""
    with open_trail() as conn:
        if conn is None or not has_table(conn, "decisions"):
            return {}, []
        with read_snapshot(conn):
            repos = workstream_repos_on_conn(conn, workstreams, fail_closed=True)
            rows = conn.execute("SELECT id, ts, repo_slug, "
                                f"{trail.workstream_column(conn, 'decisions')} AS workstream, card_id, result, evidence_json "
                                "FROM decisions WHERE decision IN "
                                f"({', '.join('?' for _ in MECHANICAL_VERIFY_DECISIONS)})",
                                MECHANICAL_VERIFY_DECISIONS).fetchall() if receipts else []
    return repos, [dict(r) for r in rows]


def _admissions(conn: sqlite3.Connection, ids: list[Any]) -> list[dict[str, Any]]:
    if not ids or not has_table(conn, "task_events"):
        return []
    return [dict(r) for r in chunked_in_query(
        conn, "SELECT id, task_id, run_id, created_at, payload FROM task_events WHERE kind = 'owner_admitted' "
              "AND task_id IN ({placeholders})", ids)]


Board = tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]],
              Optional[str]]


def _read_board(with_performance: bool) -> Board:
    """``(quality tasks, every Factonio Card with performance (specialists included), their runs, their
    ``owner_admitted`` events, board generation)`` in one `kanban.db` read transaction."""
    try:
        with open_kanban() as conn:
            if conn is None or not has_table(conn, "tasks"):
                return [], [], {}, [], None
            generation = board_generation(resolve_kanban_db_path()) if with_performance else None
            with read_snapshot(conn):
                tasks = metric_tasks(conn, assignee=WORKER_PROFILE, workstream=None, cutoff=None)
                workers = [dict(r) for r in conn.execute(
                    f"SELECT id, title, status, {WORKSTREAM_SELECT}, assignee, skills, created_at, body FROM tasks "
                    "WHERE assignee = ? ORDER BY created_at ASC", (WORKER_PROFILE,))] if with_performance else []
                ids = [t["id"] for t in (workers if with_performance else tasks)]
                runs = metric_runs(conn, ids) if ids else {}
                return tasks, workers, runs, _admissions(conn, ids if with_performance else []), generation
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        raise StoreUnavailableError(STORE_UNAVAILABLE) from exc


def _read_stores(with_performance: bool) -> tuple[Snapshot, Optional[PerformanceInputs]]:
    """The quality `Snapshot` and, ``with_performance``, its `PerformanceInputs`: the registry, `kanban.db` and
    `trail.db` are each read once, so both halves come from the same per-store revisions."""
    repos = read_registry()
    tasks, workers, runs, events, generation = _read_board(with_performance)
    quality_runs = {t["id"]: runs[t["id"]] for t in tasks if t["id"] in runs}
    by_ws = _cards_by_workstream(tasks, quality_runs)
    worker_ws = _cards_by_workstream(workers, runs)
    try:
        newest, receipts = _read_trail(sorted({*by_ws, *worker_ws}), with_performance)
    except (sqlite3.Error, OSError) as exc:
        raise StoreUnavailableError(STORE_UNAVAILABLE) from exc
    workstream_repos = {ws: resolve_workstream_repo(ws, cards, newest.get(ws), repos) for ws, cards in by_ws.items()}
    quality = (card_facts(tasks, quality_runs), workstream_repos, repos)
    if not with_performance:
        return quality, None
    cards = [c for group in worker_ws.values() for c in group]
    worker = performance.worker_runs(workers, runs, events, board=current_board(), generation=generation)
    return quality, PerformanceInputs(worker, cards, {w["id"]: _workstream(w) for w in workers}, newest,
                                      observation_workstream_repos(cards, newest, repos), receipts)


def load_snapshot() -> Snapshot:
    """``(facts, {workstream: owner/repo or None}, registry)`` read-only, memoized per store watermark;
    `StoreUnavailableError` when a store exists but cannot be read."""
    mark = read_watermark()
    return memo.get_or_compute(("insights",), mark.token(), lambda: _read_stores(False)[0])


PAIRED_READ_ATTEMPTS = 3


class _TornReadError(StoreUnavailableError):
    """The store watermark moved while a paired read ran: its parts may mix revisions."""


def _checked_paired(mark: str) -> tuple[Snapshot, PerformanceInputs]:
    quality, inputs = _read_stores(True)
    if inputs is None or read_watermark().token() != mark:
        raise _TornReadError(STORE_UNAVAILABLE)
    return quality, inputs


def load_paired(mark: str) -> tuple[Snapshot, PerformanceInputs]:
    """The quality `Snapshot` and its `PerformanceInputs` from one read per store, memoized only when the store
    watermark ``mark`` held across the whole read (`_TornReadError` otherwise)."""
    return memo.get_or_compute(("insights-paired",), mark, lambda: _checked_paired(mark))


def _scoped_runs(inputs: PerformanceInputs, registry: Mapping[str, Any], repo_slug: Optional[str]
                 ) -> tuple[list[tuple[performance.WorkerRun, Optional[RunSummary]]], str]:
    """The repository's worker runs (explicit, unambiguous attribution only: never a Workstream name prefix), each
    with its own scoped observation summary, and the observation status."""
    runs = [r for r in inputs.runs if repo_slug is None
            or (r.workstream is not None and inputs.run_repos.get(r.workstream) == repo_slug)]
    contexts = [r.context for r in runs if r.context is not None]
    keys = observation_run_keys(contexts, inputs.cards, inputs.trail_repos, registry, repo_slug)
    status, summaries = read_run_summaries(keys)
    return [(r, _joined(r, keys, summaries)) for r in runs], status


def _joined(run: performance.WorkerRun, keys: set[str], summaries: Mapping[str, RunSummary]) -> Optional[RunSummary]:
    """The run's stored summary only when it agrees with the board-proven run (`summary_matches`); a contradiction
    is an evidence gap, never the run's labels or call metrics (its board wall time still counts)."""
    ctx = run.context
    summary = summaries.get(ctx.key) if ctx is not None and ctx.key in keys else None
    return summary if summary is not None and ctx is not None and summary_matches(summary, ctx) else None


def _with_performance(facts: Sequence[Fact], inputs: PerformanceInputs, registry: Mapping[str, Any], q: Query,
                      now_ms: int) -> dict[str, Any]:
    runs, status = _scoped_runs(inputs, registry, q.repo)
    labelled = [(run, summary, performance.run_route(summary)) for run, summary in runs]
    phases = sorted({run.phase for run, _, _ in labelled})
    routes = sorted({route for _, _, route in labelled})
    phase, route = _choice(q.phase, phases, "phase"), _choice(q.route, routes, "route")
    worker = [o for run, summary, label in labelled if phase in (None, run.phase) and route in (None, label)
              for o in performance.run_observations(run, summary)]
    join = performance.ReceiptJoin({slug: e.get("repo") for slug, e in registry.items()}, inputs.run_repos,
                                   inputs.card_workstreams)
    verify = [o for receipt in performance.scoped_receipts(inputs.receipts, q.repo, join)
              for o in performance.receipt_observations(receipt)]
    stamps = [int(run.ended_s * 1000) for run, _ in runs] + [o.ts_ms for o in verify]
    history = min([*stamps, *[m for m in (first_ms(facts),) if m is not None]], default=None)
    edges = bucket_edges(q.range_key, now_ms, history, q.day_ms)
    payload = project(facts, range_key=q.range_key, repo=q.repo, now_ms=now_ms, edges=edges)
    window = performance.Window(edges, now_ms, None if q.range_key == "all" else edges[-1][1] - edges[0][0])
    payload["performance"] = performance.project_performance(
        [*worker, *verify], window, calls_unavailable=status == "unavailable", scope=[q.range_key, q.day_ms, q.repo],
        phase=phase, route=route, phases=phases, routes=routes)
    return payload


def _scope(snapshot: Snapshot, repo_slug: Optional[str]) -> tuple[list[Fact], Optional[str]]:
    """The repository's quality facts and its ``owner/repo``; `UnknownRepoError` for an unregistered slug."""
    facts, workstream_repos, registry = snapshot
    if repo_slug is None:
        return facts, None
    entry = registry.get(repo_slug)
    if entry is None:
        raise UnknownRepoError("repo must be a registered repository slug")
    want = entry.get("repo") or None
    return (for_repo(facts, workstream_repos, want) if want else []), want


def _paired_insights(q: Query, now_ms: int) -> dict[str, Any]:
    """The performance payload from one revision of every watermarked store; the observation read is inside the
    check. A watermark move anywhere in the request retries it, at most `PAIRED_READ_ATTEMPTS` times, then
    `StoreUnavailableError`: never a mixed-revision response. `UnknownRepoError` / `InvalidSelectionError` take the
    same recheck: they are raised only when the revision that produced them still holds."""
    for _ in range(PAIRED_READ_ATTEMPTS):
        mark = read_watermark().token()
        try:
            quality, inputs = load_paired(mark)
        except _TornReadError:
            continue
        try:
            facts, _ = _scope(quality, q.repo)
            payload = _with_performance(facts, inputs, quality[2], q, now_ms)
        except (UnknownRepoError, InvalidSelectionError):
            if read_watermark().token() == mark:
                raise
            continue
        if read_watermark().token() == mark:
            return payload
    raise StoreUnavailableError(STORE_UNAVAILABLE)


def insights(range_key: str, repo_slug: Optional[str], now_ms: int, *, query: Optional[Query] = None) -> dict[str, Any]:
    """The `/v2/insights` payload; `UnknownRepoError` for an unregistered ``repo_slug``, `ValueError` for a bad
    ``range_key`` (`InvalidSelectionError` for an unserved ``phase`` / ``route``), `StoreUnavailableError` for an
    unreadable store. ``query`` (`parse_query`) adds the ``24h`` day and the opt-in ``performance`` object."""
    q = query or Query(range_key, repo_slug, None, False, None, None)
    if q.range_key not in QUERY_RANGES:
        raise ValueError(f"range must be one of {', '.join(QUERY_RANGES)}")
    if q.performance:
        return _paired_insights(q, now_ms)
    facts, _ = _scope(load_snapshot(), q.repo)
    edges = bucket_edges(q.range_key, now_ms, first_ms(facts), q.day_ms)
    return project(facts, range_key=q.range_key, repo=q.repo, now_ms=now_ms, edges=edges)
