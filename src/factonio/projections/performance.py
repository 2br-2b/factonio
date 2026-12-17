"""`GET /v2/insights?performance=1`: worker-run and Mechanical Verification series (pure core, zero I/O).

Every finished worker attempt is one observation per eligible metric, dated by its run end: wall ``run_seconds``
always, and the call metrics only from its complete observed `observation.RunSummary` (never pooled across runs).
Every successful Mechanical Verification receipt is one ``mechanical_seconds`` observation (local Mechanical Checks
wall time) and, when Formal hooks ran, one ``formal_seconds`` observation (their complete measured sum). An eligible
observation without valid evidence is a gap (``value`` ``None``): it marks the population ``partial`` and is never a
number. Window statistics come from the samples themselves, never from bucket medians.

Every reduction over stored numbers is total: a non-finite or overflowing result is a gap (``None``), never an
exception, and a stored row that defeats validation drops only itself.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple, Optional

from ..foundation.validators import validate_repo_path
from ..foundation.vocabulary import WORKER_PROFILE, duration_or_none, parse_iso
from ..metrics.observation import (
    MAX_EPOCH_S,
    MIN_EPOCH_S,
    PHASES,
    UNKNOWN,
    RunContext,
    RunSummary,
    WorkerBinding,
    admission_record,
    finite_number,
    observed_phase,
    run_context,
    safe_ident,
)
from ..verification.formal import validate_mechanical_verify_receipt
from ..verification.formal_parts.contracts import receipt_mechanical_checks

HOUR_MS = 3_600_000
CALL_METRICS: tuple[tuple[str, str], ...] = (
    ("step_seconds", "seconds"), ("output_tokens_per_call", "tokens"), ("call_seconds", "seconds"),
    ("calls_per_run", "calls"),
)
WORKER_METRICS: tuple[tuple[str, str], ...] = (*CALL_METRICS, ("run_seconds", "seconds"))
VERIFY_METRICS: tuple[tuple[str, str], ...] = (("mechanical_seconds", "seconds"), ("formal_seconds", "seconds"))
METRICS: tuple[tuple[str, str], ...] = (*WORKER_METRICS, *VERIFY_METRICS)
_CALL_IDS = frozenset(m for m, _ in CALL_METRICS)
FORMAL_KIND = "formal_spec"
SNAPSHOT_VERSION = "p1"
_FORMAL_TOLERANCE_S = 0.0005 + 1e-9  # the receipt rounds its Formal total to milliseconds


class Observation(NamedTuple):
    """One dated observation of ``metric``: ``value`` ``None`` is an eligible gap; ``identity`` (a run or decision
    identity) only enters the snapshot digest, never a response."""

    metric: str
    ts_ms: int
    value: Optional[float]
    identity: str


class WorkerRun(NamedTuple):
    """One finished worker attempt read from `task_runs`; ``context`` is its board-proven `RunContext` (``None`` when
    the board holds no valid admission for it, e.g. a run that predates observation)."""

    identity: str
    workstream: Optional[str]
    phase: str
    started_s: float
    ended_s: float
    context: Optional[RunContext]


# --- statistics -------------------------------------------------------------------------------------------------


def median(values: Sequence[float]) -> Optional[float]:
    """The median of finite ``values`` (``None`` for none); the middle pair is averaged as halves, so the result
    stays finite even for values near the float maximum."""
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else ordered[mid - 1] / 2 + ordered[mid] / 2


def p90(values: Sequence[float]) -> Optional[float]:
    """Nearest-rank P90: the sorted value at index ``ceil(0.9 * n) - 1`` (``None`` for no values)."""
    if not values:
        return None
    return sorted(values)[math.ceil(0.9 * len(values)) - 1]


def _stat(value: Optional[float]) -> Optional[float]:
    number = finite_number(value)
    return None if number is None else round(number, 3)


def stats(values: Sequence[float]) -> tuple[int, Optional[float], Optional[float]]:
    """``(count, median, P90)``; the median averages the middle pair; null statistics for no values."""
    if not values:
        return 0, None, None
    return len(values), _stat(median(values)), _stat(p90(values))


def population_state(population: Sequence[Observation], unavailable: bool) -> str:
    """``unavailable`` (source unreadable), ``empty`` (nothing eligible), ``partial`` (some eligible observation has
    no valid evidence) or ``ok``."""
    if unavailable:
        return "unavailable"
    if not population:
        return "empty"
    return "partial" if any(o.value is None for o in population) else "ok"


# --- worker runs ------------------------------------------------------------------------------------------------


def _epoch_s(value: Any) -> Optional[float]:
    """A real epoch in the observation range, else ``None`` (an absurd stored timestamp is invalid, never a crash)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not MIN_EPOCH_S <= value <= MAX_EPOCH_S:
        return None
    return float(value)


def _admissions(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[Any, Any], Mapping[str, Any]]:
    """The newest ``owner_admitted`` row per ``(task_id, run_id)``."""
    newest: dict[tuple[Any, Any], Mapping[str, Any]] = {}
    for row in rows:
        pair = (row.get("task_id"), row.get("run_id"))
        if pair not in newest or (row.get("id") or 0) > (newest[pair].get("id") or 0):
            newest[pair] = row
    return newest


def _context(board: str, generation: Optional[str], task: Mapping[str, Any], run: Mapping[str, Any],
             admission: Optional[Mapping[str, Any]]) -> Optional[RunContext]:
    """The run's board-proven `RunContext` (`observation.run_context`), else ``None`` (fail closed)."""
    workstream, run_id = safe_ident(task.get("workstream")), run.get("id")
    if generation is None or workstream is None or type(run_id) is not int or run_id <= 0 or safe_ident(task["id"]) is None:
        return None
    binding = WorkerBinding(board, task["id"], run_id, workstream)
    return run_context(binding, task, run, admission_record(board, task["id"], run_id, admission), generation)


def worker_runs(tasks: Iterable[Mapping[str, Any]], runs_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
                admission_rows: Iterable[Mapping[str, Any]], *, board: str,
                generation: Optional[str]) -> list[WorkerRun]:
    """Every finished attempt (valid start and end) of a Factonio worker Card whose skills name a worker Phase."""
    admissions = _admissions(admission_rows)
    out = []
    for task in tasks:
        phase = observed_phase(task.get("skills"))
        if task.get("assignee") != WORKER_PROFILE or phase not in PHASES:
            continue
        for run in runs_by_task.get(task["id"], ()):
            started, ended = _epoch_s(run.get("started_at")), _epoch_s(run.get("ended_at"))
            if started is None or ended is None or ended < started or run.get("profile") not in (WORKER_PROFILE, None):
                continue
            ctx = _context(board, generation, task, run, admissions.get((task["id"], run.get("id"))))
            ws = task.get("workstream")
            out.append(WorkerRun(f"{task['id']}#{run.get('id')}", ws if isinstance(ws, str) and ws else None, phase,
                                 started, ended, ctx))
    return out


def _per_call(total: float, calls: int) -> Optional[float]:
    try:
        return finite_number(total / calls)
    except OverflowError:  # an integer total too large for a float
        return None


def call_values(wall_s: float, summary: Optional[RunSummary]) -> dict[str, Optional[float]]:
    """The run's call metrics from its own summary: none without a complete call count (detected loss, unclassified
    evidence or a conflict invalidates every count-dependent value); a per-call mean needs that measurement on
    every counted call."""
    if summary is None or not summary.complete or summary.calls <= 0:
        return dict.fromkeys(_CALL_IDS)
    calls = summary.calls
    return {
        "step_seconds": _per_call(wall_s, calls),
        "output_tokens_per_call": _per_call(summary.output_sum, calls) if summary.output_calls == calls else None,
        "call_seconds": _per_call(summary.duration_sum, calls) if summary.duration_calls == calls else None,
        "calls_per_run": finite_number(calls),
    }


def run_observations(run: WorkerRun, summary: Optional[RunSummary]) -> list[Observation]:
    wall = run.ended_s - run.started_s
    ts = int(run.ended_s * 1000)  # `worker_runs` keeps only epochs in the observation range
    values = {**call_values(wall, summary), "run_seconds": finite_number(wall)}
    return [Observation(metric, ts, values[metric], run.identity) for metric, _ in WORKER_METRICS]


def run_route(summary: Optional[RunSummary]) -> str:
    """The run's observed provider (`observation` ``unknown`` / ``mixed`` labels kept as such)."""
    return summary.route if summary is not None else UNKNOWN


# --- Mechanical Verification receipts -----------------------------------------------------------------------------


class Receipt(NamedTuple):
    identity: str
    ts_ms: int
    mechanical_s: Optional[float]
    formal_s: Optional[float]
    formal_ran: bool


def _hook_kinds(receipt: Mapping[str, Any]) -> dict[Any, Any]:
    return {h.get("name"): h.get("kind") for h in receipt.get("required_hooks") or [] if isinstance(h, Mapping)}


def _executed(entry: Mapping[str, Any]) -> bool:
    """A hook result that actually ran: never ``skipped``, ``ran`` false, or a status other than ``pass``/``fail``."""
    return (entry.get("skipped") is not True and entry.get("ran", True) is True
            and entry.get("status", "pass") in ("pass", "fail"))


def _hook_passed(entry: Mapping[str, Any]) -> bool:
    return entry.get("ok") is True and entry.get("status", "pass") == "pass"


def _formal_results(receipt: Mapping[str, Any]) -> Optional[list[Mapping[str, Any]]]:
    """Every executed Formal hook result (required and optional; skipped or not-run ones are not executions),
    ``None`` when a name repeats."""
    kinds = _hook_kinds(receipt)
    entries = [*(receipt.get("hook_results") or []), *(receipt.get("optional_hook_results") or [])]
    formal = [e for e in entries if isinstance(e, Mapping) and _executed(e)
              and e.get("kind", kinds.get(e.get("name"))) == FORMAL_KIND]
    names = [e.get("name") for e in formal]
    return formal if len(set(names)) == len(names) else None


def _required_formal(receipt: Mapping[str, Any]) -> set[Any]:
    return {h.get("name") for h in receipt.get("required_hooks") or []
            if isinstance(h, Mapping) and h.get("kind") == FORMAL_KIND and h.get("optional") is False}


def formal_seconds(receipt: Mapping[str, Any]) -> tuple[bool, Optional[float]]:
    """``(Formal ran, measured sum)``: the sum needs a nonempty set of successful, timed Formal hooks covering every
    required one and matching the recorded Formal total; anything less is a gap, never zero or a partial sum."""
    formal, required = _formal_results(receipt), _required_formal(receipt)
    spec = receipt.get("formal_spec")
    spec = spec if isinstance(spec, Mapping) else {}
    ran = bool(formal) or bool(required) or formal is None
    if not formal or not required <= {e.get("name") for e in formal}:
        return ran, None
    if spec.get("status") != "pass":  # a failed, pending or skipped Formal gate is never a successful timing
        return True, None
    durations = [duration_or_none(e.get("duration_s")) if _hook_passed(e) else None for e in formal]
    total = duration_or_none(spec.get("duration_s"))
    if any(d is None for d in durations) or total is None:
        return True, None
    try:
        measured = finite_number(math.fsum(d for d in durations if d is not None))
    except OverflowError:  # finite durations whose sum overflows: only the Formal value is a gap
        measured = None
    return True, (measured if measured is not None and abs(measured - total) <= _FORMAL_TOLERANCE_S else None)


def _receipt_ok(receipt: Any) -> bool:
    """A passing receipt valid for its own recorded target (`verification.formal` rules; no live re-gating)."""
    if not isinstance(receipt, Mapping):
        return False
    mode, sha = receipt.get("target_mode"), receipt.get("head_sha")
    if not isinstance(mode, str) or not isinstance(sha, str):
        return False
    ok, _ = validate_mechanical_verify_receipt(
        receipt, target_mode=mode, head_sha=sha,
        pr_number=receipt.get("pr_number"), branch=receipt.get("branch"), base_branch=receipt.get("base_branch"))
    return ok


def _checks_passed(checks: Any) -> bool:
    """Local Mechanical Checks that explicitly ran and passed; a valid receipt may still record them as skipped
    (a non-harnessed target), pending or failed, and that wall time is never a successful timing."""
    return (isinstance(checks, Mapping) and checks.get("status") == "pass" and checks.get("ran") is True
            and checks.get("ok") is True)


def receipt_fact(identity: str, ts_ms: Optional[int], result: Any, receipt: Any) -> Optional[Receipt]:
    """One successful, valid receipt decision as a `Receipt`, else ``None`` (failed, pending, malformed)."""
    if ts_ms is None or result != "pass" or not _receipt_ok(receipt):
        return None
    checks = receipt_mechanical_checks(receipt)
    mechanical = duration_or_none(checks.get("duration_s")) if _checks_passed(checks) else None
    ran, formal = formal_seconds(receipt)
    return Receipt(identity, ts_ms, mechanical, formal, ran)


def _ts_ms(value: Any) -> Optional[int]:
    if not isinstance(value, str):
        return None
    try:
        return int(parse_iso(value).timestamp() * 1000)
    except (ValueError, OverflowError):
        return None


def receipt_row(row: Mapping[str, Any]) -> Optional[tuple[Any, Any, Receipt]]:
    """``(repo_slug, receipt repo, Receipt)`` of one `trail.db` Mechanical Verification decision row (``id``, ``ts``,
    ``repo_slug``, ``result``, ``evidence_json``), else ``None``: a malformed row is never a number."""
    try:
        receipt = json.loads(row["evidence_json"]) if isinstance(row["evidence_json"], str) else None
    except (ValueError, RecursionError):
        return None
    try:
        fact = receipt_fact(f"decision:{row['id']}", _ts_ms(row["ts"]), row["result"], receipt)
    except (ArithmeticError, ValueError, TypeError, RecursionError):
        # Stored evidence is untrusted: a row that defeats validation drops only itself, never the response.
        return None
    if fact is None or not isinstance(receipt, Mapping):
        return None
    return row["repo_slug"], receipt.get("repo"), fact


class ReceiptJoin(NamedTuple):
    """What the registry and board prove about the identity a receipt row carries: each currently registered slug's
    ``owner/repo``, each Workstream's strictly attributed slug (``None``: unproven) and each board Card's Workstream."""

    repos: Mapping[str, Any]
    workstreams: Mapping[str, Optional[str]]
    cards: Mapping[str, Any]


def registered_identity(slug: Any, repo: Any, repos: Mapping[str, Any]) -> bool:
    """The measurement rule's repository half, the same in every view: ``repo`` is a well-formed repository path
    (`validate_repo_path`) equal, case-insensitively, to the one currently registered under the row's ``slug``.
    Missing, malformed, unregistered or since-unregistered attribution fails it."""
    registered = repos.get(slug) if isinstance(slug, str) else None
    try:
        validate_repo_path(repo)
    except ValueError:
        return False
    return isinstance(registered, str) and repo.lower() == registered.lower()


def receipt_identity_ok(row: Mapping[str, Any], repo: Any, join: ReceiptJoin) -> bool:
    """Whether a receipt row is a measurement: its repository identity resolves to its registered slug
    (`registered_identity`), a proven Workstream belongs to that slug and a board Card belongs to that Workstream.
    An unproven Workstream or an absent Card (an unlinked receipt) is no contradiction."""
    slug, ws, card = row.get("repo_slug"), row.get("workstream") or None, row.get("card_id") or None
    if not registered_identity(slug, repo, join.repos):
        return False
    proven = join.workstreams.get(ws) if isinstance(ws, str) else None
    if proven is not None and proven != slug:
        return False
    return not (isinstance(card, str) and card in join.cards and join.cards[card] != ws)


def scoped_receipts(rows: Iterable[Mapping[str, Any]], repo_slug: Optional[str], join: ReceiptJoin) -> list[Receipt]:
    """The valid receipts of ``rows`` (`receipt_row` shape) logged under ``repo_slug`` (every row when ``None``): a
    row logged under another slug is skipped before it is parsed or reduced, so another repository's evidence never
    reaches a scoped request. A row that is not a measurement (`receipt_identity_ok`) is a gap, never a number."""
    out = []
    for row in rows:
        if repo_slug is not None and row.get("repo_slug") != repo_slug:
            continue
        parsed = receipt_row(row)
        if parsed is None:
            continue
        fact = parsed[2]
        out.append(fact if receipt_identity_ok(row, parsed[1], join) else fact._replace(mechanical_s=None,
                                                                                         formal_s=None))
    return out


def receipt_observations(receipt: Receipt) -> list[Observation]:
    out = [Observation("mechanical_seconds", receipt.ts_ms, receipt.mechanical_s, receipt.identity)]
    if receipt.formal_ran:
        out.append(Observation("formal_seconds", receipt.ts_ms, receipt.formal_s, receipt.identity))
    return out


# --- projection ---------------------------------------------------------------------------------------------------


class Window(NamedTuple):
    """The shared buckets, the time cut (no observation after ``now_ms``) and the comparison shift (``None``: no
    comparison, e.g. all time)."""

    edges: Sequence[tuple[int, int]]
    now_ms: int
    shift_ms: Optional[int]


def _within(obs: Observation, start: int, end: int, cut: int) -> bool:
    return start <= obs.ts_ms < end and obs.ts_ms <= cut


def _current(obs: Observation, window: Window) -> bool:
    return _within(obs, window.edges[0][0], window.edges[-1][1], window.now_ms)


def _prior(obs: Observation, window: Window) -> bool:
    """A valued sample of the same elapsed portion of the previous equal span (the comparison population)."""
    shift = window.shift_ms
    return (shift is not None and obs.value is not None
            and _within(obs, window.edges[0][0] - shift, window.edges[-1][1] - shift, window.now_ms - shift))


def _point(population: list[Observation], start: int, end: int, unavailable: bool) -> dict[str, Any]:
    count, mid, p90_value = stats([o.value for o in population if o.value is not None])
    return {"start_ms": start, "end_ms": end, "state": population_state(population, unavailable), "count": count,
            "median": mid, "p90": p90_value}


def _change_pct(current: Optional[float], previous: Optional[float]) -> Optional[float]:
    """Percent change of full-precision medians, rounded for display only; ``None`` when it overflows."""
    if current is None or previous is None or previous == 0:
        return None
    pct = finite_number((current - previous) / previous * 100)
    return None if pct is None else round(pct, 1)


def series(metric: str, unit: str, observations: Sequence[Observation], window: Window,
           unavailable: bool) -> dict[str, Any]:
    """One metric's window statistics (from samples), its previous-span median and per-bucket points."""
    start, end = window.edges[0][0], window.edges[-1][1]
    own = [] if unavailable else [o for o in observations if o.metric == metric]
    current = [o for o in own if _current(o, window)]
    whole = _point(current, start, end, unavailable)
    now_median = median([o.value for o in current if o.value is not None])
    previous = median([o.value for o in own if o.value is not None and _prior(o, window)])
    points = [_point([o for o in current if s <= o.ts_ms < e], s, e, unavailable) for s, e in window.edges]
    return {"metric": metric, "unit": unit, "state": whole["state"], "count": whole["count"], "median": whole["median"],
            "p90": whole["p90"], "previous_median": _stat(previous), "change_pct": _change_pct(now_median, previous),
            "points": points}


def snapshot(scope: Sequence[Any], window: Window, observations: Iterable[Observation], states: Sequence[str]) -> str:
    """An opaque token pinning the time cut and a digest of the scoped selection and every observation a series
    reads (identities only enter the digest): unrelated writes, and samples past the time cut or outside the
    comparison, leave the digest unchanged; a late arrival, an expiry or a store state change does not."""
    start, end = window.edges[0][0], window.edges[-1][1]
    rows = sorted((o.metric, o.ts_ms, o.identity, o.value) for o in observations
                  if _current(o, window) or _prior(o, window))
    raw = json.dumps([list(scope), start, end, list(states), rows], separators=(",", ":"))
    return f"{SNAPSHOT_VERSION}.{window.now_ms}.{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"


def project_performance(observations: Sequence[Observation], window: Window, *, calls_unavailable: bool,
                        scope: Sequence[Any], phase: Optional[str], route: Optional[str], phases: Sequence[str],
                        routes: Sequence[str]) -> dict[str, Any]:
    """The ``performance`` object: worker ``observations`` already narrowed by ``phase`` / ``route``, verification
    ones by repository only; the choices are the distinct worker labels of the repository scope."""
    out = [series(metric, unit, observations, window, calls_unavailable and metric in _CALL_IDS)
           for metric, unit in METRICS]
    token = snapshot([*scope, phase, route], window, observations, [s["state"] for s in out])
    return {"snapshot": token, "phase": phase, "route": route, "phases": list(phases), "routes": list(routes),
            "series": out}
