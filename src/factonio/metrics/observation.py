"""Pure worker observation rules. Opaque IDs are transient; only request and admission digests survive."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from typing import Any, Mapping, Optional, Union

from ..foundation.validators import no_duplicate_keys
from ..foundation.vocabulary import WORKER_PROFILE, contains_holdout_reference
from ..verification.panel import classify_phase, parse_json_list

RETENTION_DAYS = 30
RETENTION_S = RETENTION_DAYS * 86_400
PHASES = {"define", "design", "build", "verify-code", "verify-behavior", "verify-formal", "verify-specialist"}
MAX_CALL_SECONDS = 86_400.0
MAX_OUTPUT_TOKENS = 10_000_000
MIN_EPOCH_S, MAX_EPOCH_S = 946_684_800.0, 4_102_444_800.0  # 2000-01-01 .. 2100-01-01 UTC
MAX_SAFE_INT = 2**53 - 1
MAX_OPAQUE_ID = 512
UNKNOWN, MIXED = "unknown", "mixed"
FORMAL_SKILL, FORMAL_PHASE = "factonio:verify-formal", "verify-formal"
KANBAN_SOURCE = "kanban"

_IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_PROVIDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_MODEL_RE = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_-]{0,79}/)?[A-Za-z0-9][A-Za-z0-9_+-]*(?:\.[0-9][A-Za-z0-9_+-]*)*")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_SECRET_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:sk|pk|rk)[-_]|gh[pousr]_|github_pat_|xox[abposr]-|glpat-|AKIA|AIza|eyJ|"
    r"(?i:bearer|secret|token|passw|api[-_]?key)|[A-Za-z0-9]{32,}")


def safe_ident(value: Any) -> Optional[str]:
    """``value`` when it is a bounded public identifier (letters, digits, ``_.-``; no path, URL or control text)."""
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value) or ".." in value:
        return None
    return None if _SECRET_RE.search(value) or contains_holdout_reference(value) else value


def opaque_id(value: Any) -> Optional[str]:
    """A request or session id that is only compared or digested, never stored: a printable string of 1..512
    characters (Hermes composes request ids from the session, task and turn)."""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_OPAQUE_ID or not value.strip() or not value.isprintable():
        return None
    return value


def safe_label(value: Any, *, provider: bool = False) -> Optional[str]:
    """A provider or model label: bounded, at most one ``/`` segment separator, never a path, URL, secret-like or
    Information Barrier string; ``None`` otherwise (never coerced)."""
    pattern = _PROVIDER_RE if provider else _MODEL_RE
    if not isinstance(value, str) or len(value) > 161 or not pattern.fullmatch(value):
        return None
    if max(map(len, value.split("/"))) > 80 or not any(c.isalpha() for c in value):
        return None
    if _SECRET_RE.search(value) or contains_holdout_reference(value):
        return None
    return value


def _positive_int_text(value: Any) -> Optional[int]:
    if not isinstance(value, str) or len(value) > 16 or not value.isascii() or not value.isdigit() or value.startswith("0"):
        return None
    number = int(value)
    return number if number <= MAX_SAFE_INT else None


def finite_number(value: Any) -> Optional[float]:
    """A finite real number (never a boolean or numeric string); an int beyond float range is rejected, not raised."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):  # 10**400, or an int/float subclass with a hostile __float__
        return None
    return number if math.isfinite(number) else None


def _epoch(value: Any) -> Optional[float]:
    number = finite_number(value)
    return number if number is not None and MIN_EPOCH_S <= number <= MAX_EPOCH_S else None


def _count(value: Any, limit: int = MAX_SAFE_INT) -> Optional[int]:
    """A non-negative integral count (never a boolean, float or string)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= limit:
        return None
    return value


# --- worker binding and call facts ------------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkerBinding:
    """The exact board, Card, run and Workstream a ``factonio`` Kanban worker process is bound to."""

    board: str
    task_id: str
    run_id: int
    workstream: str


def worker_binding(env: Mapping[str, str], ctx_profile: Optional[str],
                   env_workstream: Optional[str]) -> Optional[WorkerBinding]:
    """The process's `WorkerBinding`, or ``None`` outside a dedicated ``factonio`` Kanban worker (``env_workstream``
    is the worker's Workstream as `store_kanban.resolve_env_workstream` reads it)."""
    if env.get("HERMES_PROFILE") != WORKER_PROFILE or ctx_profile not in (None, WORKER_PROFILE):
        return None
    if env.get("HERMES_SESSION_SOURCE") != KANBAN_SOURCE:
        return None
    board = safe_ident(env.get("HERMES_KANBAN_BOARD"))
    task_id = safe_ident(env.get("HERMES_KANBAN_TASK"))
    workstream = safe_ident(env_workstream)
    run_id = _positive_int_text(env.get("HERMES_KANBAN_RUN_ID"))
    if board is None or task_id is None or workstream is None or run_id is None:
        return None
    return WorkerBinding(board, task_id, run_id, workstream)


@dataclass(frozen=True)
class CallFact:
    """One completed model request, whitelisted: ``request_id`` and ``session_id`` stay in process memory (digested
    or compared, never stored)."""

    request_id: str
    session_id: str
    started_at: float
    ended_at: float
    duration: Optional[float]
    output_tokens: Optional[int]
    output_ambiguous: bool
    provider: str
    model: str
    turn_id: Optional[str] = None
    origin: Optional[str] = None


@dataclass(frozen=True)
class LostEvent:
    """A completed request that never became a stored call: its session, turn and request id (compared or digested
    only) and, when valid, its timing. It counts as loss only once `loss_applies` classifies it as the run's own."""

    session_id: str
    turn_id: Optional[str]
    request_id: Optional[str] = None
    started_at: Optional[float] = None
    ended_at: Optional[float] = None
    origin: Optional[str] = None


def lost_event(kwargs: Mapping[str, Any]) -> Optional[LostEvent]:
    """An invalid ``post_api_request`` event reduced to its session, turn, request id and valid timing (so a late reply
    stays outside its run whatever else is malformed). A missing session can only signal a gap."""
    session_id = opaque_id(kwargs.get("session_id"))
    if session_id is None:
        if kwargs.get("session_id") is not None or opaque_id(kwargs.get("turn_id")) is None:
            return None
        return LostEvent("", opaque_id(kwargs.get("turn_id")), None,
                         _epoch(kwargs.get("started_at")), _epoch(kwargs.get("ended_at")))
    return LostEvent(session_id, opaque_id(kwargs.get("turn_id")), opaque_id(kwargs.get("api_request_id")),
                     _epoch(kwargs.get("started_at")), _epoch(kwargs.get("ended_at")))


@dataclass(frozen=True)
class TurnMarker:
    """A ``pre_llm_call``: the turn ``turn_id`` started in ``session_id`` (both opaque, compared only)."""

    session_id: str
    turn_id: str


@dataclass(frozen=True)
class Rotation:
    """A committed ``post_compaction`` that moved the transcript from ``old_session_id`` to ``session_id``."""

    old_session_id: str
    session_id: str


def turn_marker(kwargs: Mapping[str, Any]) -> Optional[TurnMarker]:
    session_id, turn_id = opaque_id(kwargs.get("session_id")), opaque_id(kwargs.get("turn_id"))
    if kwargs.get("parent_session_id") not in (None, ""):
        return None
    return None if session_id is None or turn_id is None else TurnMarker(session_id, turn_id)


def rotation(kwargs: Mapping[str, Any]) -> Optional[Rotation]:
    """The rotation of a ``post_compaction``; ``None`` for an in-place compaction (``old_session_id`` empty)."""
    old, new = opaque_id(kwargs.get("old_session_id")), opaque_id(kwargs.get("session_id"))
    return None if old is None or new is None or old == new else Rotation(old, new)


Marker = Union[TurnMarker, Rotation]


def as_lost(payload: Union[CallFact, LostEvent]) -> LostEvent:
    """What survives of a call that could not be stored (a full queue, an unreadable board, a failed write)."""
    if isinstance(payload, LostEvent):
        return payload
    return LostEvent(payload.session_id, payload.turn_id, payload.request_id, payload.started_at, payload.ended_at,
                     payload.origin)


def _timing(kwargs: Mapping[str, Any]) -> Optional[tuple[float, float, Optional[float]]]:
    start, end = _epoch(kwargs.get("started_at")), _epoch(kwargs.get("ended_at"))
    if start is None or end is None or not 0 <= end - start <= MAX_CALL_SECONDS:
        return None
    if kwargs.get("api_duration") is None:
        return start, end, None  # completed, not timed: never infer a measurement from wall clocks
    duration = finite_number(kwargs["api_duration"])
    if duration is None or not 0 <= duration <= MAX_CALL_SECONDS or abs(end - start - duration) > 1e-3:
        return None
    return start, end, duration


_ABSENT = object()


def _output(usage: Any) -> Optional[tuple[Optional[int], bool]]:
    """``(output_tokens, ambiguous)``: absent usage is unknown (never zero); a reported zero is ambiguous (a
    normalization default is indistinguishable from a measured zero); anything malformed rejects the event."""
    if usage is None:
        return None, False
    if not isinstance(usage, Mapping):
        return None
    raw = usage.get("output_tokens", _ABSENT)
    if raw is _ABSENT or raw is None:
        return None, False
    tokens = _count(raw, MAX_OUTPUT_TOKENS)
    if tokens is None:
        return None
    return (None, True) if tokens == 0 else (tokens, False)


def call_fact(kwargs: Mapping[str, Any]) -> Optional[CallFact]:
    """The validated `CallFact` of a ``post_api_request`` payload, or ``None`` for an invalid event."""
    request_id, session_id = opaque_id(kwargs.get("api_request_id")), opaque_id(kwargs.get("session_id"))
    timing, output = _timing(kwargs), _output(kwargs.get("usage"))
    if request_id is None or session_id is None or timing is None or output is None:
        return None
    provider = safe_label(kwargs.get("provider"), provider=True) or UNKNOWN
    model = safe_label(kwargs.get("model")) or UNKNOWN
    return CallFact(request_id, session_id, *timing, output[0], output[1], provider, model,
                    opaque_id(kwargs.get("turn_id")))


def call_or_lost(kwargs: Mapping[str, Any]) -> Optional[Union[CallFact, LostEvent]]:
    """Total classification of a ``post_api_request``: its `CallFact`, else (invalid, or any validation error) its
    `LostEvent`, so a malformed primary-loop event is always loss and never silently dropped."""
    try:
        fact = call_fact(kwargs)
    except Exception:
        fact = None
    if fact is not None:
        return fact
    try:
        return lost_event(kwargs)
    except Exception:
        return None


# --- board attribution ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Admission:
    """A run's validated ``owner_admitted`` event: its row identity and payload digest enter `run_key`; the admitted
    ``session_id`` is compared in memory only, never stored."""

    event_id: int
    created_at: float
    digest: str
    session_id: str


def admission_request_id(board: str, task_id: str, run_id: int) -> str:
    return "kanban:" + json.dumps([board, task_id, run_id], separators=(",", ":"))


def admission_record(board: str, task_id: str, run_id: int, row: Optional[Mapping[str, Any]]) -> Optional[Admission]:
    """The `Admission` of an ``owner_admitted`` row (``id``, ``created_at``, ``payload``) binding exactly this
    board/Card/run to a session, or ``None`` (readers recompute `run_key` from the same row)."""
    if row is None or not isinstance(row.get("payload"), str):
        return None
    event_id, created_at, payload = _count(row.get("id")), _epoch(row.get("created_at")), row["payload"]
    try:
        data = json.loads(payload, object_pairs_hook=no_duplicate_keys)
    except (ValueError, RecursionError):
        return None
    if not event_id or created_at is None or not isinstance(data, dict):
        return None
    session_id = opaque_id(data.get("session_id"))
    if session_id is None or data.get("request_id") != admission_request_id(board, task_id, run_id):
        return None
    return Admission(event_id, created_at, hashlib.sha256(payload.encode("utf-8")).hexdigest(), session_id)


def run_key(generation: str, board: str, task_id: str, task_created_at: Any, run_id: int, run_started_at: Any,
            admission: Admission, workstream: str) -> str:
    """Stable digest of one run's board lineage: the board generation (`store_kanban.board_generation`), the Card,
    the run and its admission event, so colliding IDs and timestamps on another or a replaced board never join."""
    raw = json.dumps([generation, board, workstream, task_id, task_created_at, run_id, run_started_at, admission.event_id,
                      admission.created_at, admission.digest], separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def request_digest(key: str, request_id: str) -> str:
    return hashlib.sha256(f"{key}\0{request_id}".encode("utf-8")).hexdigest()


def observed_phase(skills: Any) -> str:
    """The Card's Phase from its skills alone (historical aliases included; never a title fallback)."""
    if FORMAL_SKILL in {s.lower() for s in parse_json_list(skills)}:
        return FORMAL_PHASE
    return classify_phase({"skills": skills, "title": ""})


@dataclass(frozen=True)
class RunContext:
    key: str
    board: str
    task_id: str
    run_id: int
    workstream: str
    phase: str
    started_at: float
    ended_at: Optional[float]

    @property
    def binding(self) -> WorkerBinding:
        return WorkerBinding(self.board, self.task_id, self.run_id, self.workstream)


def _task_matches(binding: WorkerBinding, task: Mapping[str, Any]) -> bool:
    return (task.get("id") == binding.task_id and task.get("assignee") == WORKER_PROFILE
            and task.get("workstream") == binding.workstream and _epoch(task.get("created_at")) is not None)


def _run_window_valid(run: Mapping[str, Any]) -> bool:
    started = _epoch(run.get("started_at"))
    if started is None or run.get("ended_at") is None:
        return started is not None
    ended = _epoch(run.get("ended_at"))
    return ended is not None and ended >= started


def _run_matches(binding: WorkerBinding, run: Mapping[str, Any]) -> bool:
    return (_count(run.get("id")) == binding.run_id and run.get("task_id") == binding.task_id
            and run.get("profile") == WORKER_PROFILE and _run_window_valid(run))


def run_context(binding: WorkerBinding, task: Optional[Mapping[str, Any]], run: Optional[Mapping[str, Any]],
                admission: Optional[Admission], generation: Any) -> Optional[RunContext]:
    """The attributable `RunContext` when the board's Card, run and admission rows match ``binding`` exactly on a
    known board generation, else ``None`` (fail closed)."""
    if task is None or run is None or admission is None or not isinstance(generation, str) or not generation:
        return None
    if not _task_matches(binding, task) or not _run_matches(binding, run):
        return None
    if admission.created_at < run["started_at"] or (run.get("ended_at") is not None
                                                  and admission.created_at > run["ended_at"]):
        return None
    key = run_key(generation, binding.board, binding.task_id, task["created_at"], binding.run_id, run["started_at"],
                  admission, binding.workstream)
    ended = run.get("ended_at")
    return RunContext(key, binding.board, binding.task_id, binding.run_id, binding.workstream,
                      observed_phase(task.get("skills")), float(run["started_at"]),
                      None if ended is None else float(ended))


Event = Union[CallFact, LostEvent]


def evidence_time(event: Event) -> Optional[float]:
    return event.ended_at if event.ended_at is not None else event.started_at


def _in_window(first: float, last: float, end: float, now: Optional[float], ctx: Optional[RunContext]) -> bool:
    if now is not None and (last > now or call_expired(end, now)):
        return False
    if ctx is None:
        return True
    if now is not None and ctx.ended_at is not None and call_expired(ctx.ended_at + 1, now):
        return False
    return first >= ctx.started_at and (ctx.ended_at is None or last < ctx.ended_at + 1)


def loss_key_end(event: LostEvent, now: float, ctx: RunContext) -> float:
    """Without a known end, retain the digest through the latest possible completion, not just the start."""
    if event.ended_at is not None:
        return event.ended_at
    latest = min(now, ctx.ended_at + 1) if ctx.ended_at is not None else now
    return min(latest, event.started_at + MAX_CALL_SECONDS) if event.started_at is not None else latest


def _clocks(event: Event) -> tuple[float, float, float]:
    stamps = [s for s in (event.started_at, event.ended_at) if s is not None]
    return min(stamps, default=math.inf), max(stamps, default=-math.inf), evidence_time(event) or math.inf


def eligible(event: Event, now: Optional[float], ctx: Optional[RunContext] = None) -> bool:
    """Use each known clock for exclusion, even on a malformed request. Board seconds are truncated."""
    # Without either clock the request could be a replay of any pruned key in this run.
    if now is not None and ctx is not None and evidence_time(event) is None and call_expired(ctx.started_at, now):
        return False
    return _in_window(*_clocks(event), now, ctx)


# --- primary-loop lineage ---------------------------------------------------------------------------------------

MAX_TURNS = 4096
MAX_ROTATIONS = 256


class MainLineage:
    """Stamp each completion with its possible root at offer time. A later turn or rotation cannot
    authorize an earlier completion. A committed rotation carries existing turns forward, never back."""

    def __init__(self) -> None:
        self.root: Optional[str] = None
        self.turns: dict[tuple[str, str], str] = {}
        self.parents: dict[str, str] = {}
        self.uncertain_sessions: set[str] = set()
        self.overflow = 0
        self.gaps = 0
        self.observed = False

    def _origin(self, session: str) -> str:
        while session in self.parents:
            session = self.parents[session]
        return session

    def note(self, marker: Marker) -> None:
        if isinstance(marker, TurnMarker):
            pair = (marker.session_id, marker.turn_id)
            if pair not in self.turns and len(self.turns) >= MAX_TURNS:
                self._overflow(marker.session_id)
            else:
                self.turns.setdefault(pair, self._origin(marker.session_id))
        elif not marker.old_session_id:
            if len(self.uncertain_sessions) < MAX_ROTATIONS:
                self.uncertain_sessions.add(marker.session_id)
        elif marker.session_id in self.parents or self._origin(marker.old_session_id) == marker.session_id:
            return
        elif len(self.parents) >= MAX_ROTATIONS:
            self._overflow(marker.old_session_id)
        else:
            self.parents[marker.session_id] = marker.old_session_id

    def _overflow(self, session_id: str) -> None:
        if self.root is None or self._origin(session_id) == self.root:
            self.overflow += 1

    def admit(self, session_id: str) -> None:
        self.root = session_id

    def sessions(self) -> set[str]:
        if not self.root:
            return set()
        return {self.root} | {s for s in self.parents if self._origin(s) == self.root}

    def _turn_root(self, session: str, turn: Optional[str]) -> Optional[str]:
        if turn is None:
            return None
        origin = self._origin(session)
        while session:
            if self.turns.get((session, turn)) == origin:
                return origin
            session = self.parents.get(session, "")
        return None

    def is_main(self, session_id: str, turn_id: Optional[str]) -> bool:
        return self.root is not None and self._turn_root(session_id, turn_id) == self.root

    def capture(self, event: Event) -> Optional[Event]:
        """A stamped candidate, an anonymous gap tied to a possible primary, or unrelated work."""
        session, turn = event.session_id, event.turn_id
        origin = self._turn_root(session, turn)
        if origin is not None:
            return replace(event, origin=origin)
        if not turn and session:
            origin = self._origin(session)
        elif not session or session in self.uncertain_sessions:
            roots = {r for (_, t), r in self.turns.items() if t == turn}
            origin = self.root if self.root in roots else next(iter(roots), None)
        if origin is None:
            return None
        return LostEvent(session, turn, None, event.started_at, event.ended_at, origin)

    def take_overflow(self) -> int:
        count, self.overflow = self.overflow, 0
        return count


def loss_applies(lineage: MainLineage, ctx: RunContext, event: LostEvent, now: Optional[float] = None) -> bool:
    origin = event.origin or lineage._turn_root(event.session_id, event.turn_id)
    return origin is not None and origin == lineage.root and eligible(event, now, ctx)


class LossLedger:
    """Keep distinct candidates until ownership is proven. Past the bound, only coverage is uncertain.
    The envelope still excludes overflow wholly outside the final window or retention horizon."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.events: dict[tuple[Any, ...], LostEvent] = {}
        self.anonymous: list[LostEvent] = []
        self.unclassified = 0
        self.overflow = 0
        self.latest_first, self.earliest_last, self.latest_end = -math.inf, math.inf, -math.inf

    def __len__(self) -> int:
        return len(self.events) + len(self.anonymous)

    def __bool__(self) -> bool:
        return len(self) > 0 or self.unclassified > 0

    def add(self, event: LostEvent) -> None:
        key = (event.origin, event.session_id, event.turn_id, event.request_id, event.started_at, event.ended_at)
        if key in self.events:
            return
        if len(self) >= self.limit:
            self._overflow(1, *_clocks(event))
        elif event.request_id is None:
            self.anonymous.append(event)
        else:
            self.events[key] = event

    def _overflow(self, count: int, first: float, last: float, end: float) -> None:
        self.overflow += count
        self.unclassified += count
        self.latest_first = max(first, self.latest_first)
        self.earliest_last = min(last, self.earliest_last)
        self.latest_end = max(end, self.latest_end)

    def merge(self, other: LossLedger) -> None:
        for event in (*other.events.values(), *other.anonymous):
            self.add(event)
        self.unclassified += other.unclassified - other.overflow
        self._overflow(other.overflow, other.latest_first, other.earliest_last, other.latest_end)

    def classify(self, lineage: MainLineage, ctx: RunContext, now: Optional[float] = None) -> LossLedger:
        own = LossLedger(self.limit)
        for event in (*self.events.values(), *self.anonymous):
            if loss_applies(lineage, ctx, event, now):
                own.add(event)
        own.unclassified += self.unclassified - self.overflow
        if self.overflow and _in_window(self.latest_first, self.earliest_last, self.latest_end, now, ctx):
            own._overflow(self.overflow, self.latest_first, self.earliest_last, self.latest_end)
        return own

    def counted(self) -> list[LostEvent]:
        """The run's own lost calls with a request id: primary loss once the store skips the ones it holds."""
        return list(self.events.values())

    def uncertain(self, now: Optional[float] = None) -> int:
        """Unclassified coverage of the run's own evidence: what did not fit, plus events without a request id
        (which a repeat could not be told apart from) that are not past retention at ``now`` (`call_expired`)."""
        expired = self.overflow if now is not None and call_expired(self.latest_end, now) else 0
        return self.unclassified - expired + sum(eligible(e, now) for e in self.anonymous)


def call_expired(ended_at: Optional[float], now: float) -> bool:
    """Whether evidence that ended at ``ended_at`` is past retention at ``now`` (never when its end is unknown). The
    cutoff is the very ``now - RETENTION_S`` bound the store prunes and reads with, so no float rounding lets one
    side keep what the other expires."""
    return ended_at is not None and ended_at <= now - RETENTION_S


# --- per-run reduction and read validation ----------------------------------------------------------------------


@dataclass(frozen=True)
class RunSummary:
    """Compact per-run sufficient statistics (they outlive the per-call rows).

    ``duration_calls`` / ``output_calls`` count the calls carrying that measurement; ``ambiguous_output`` the calls
    whose reported zero output cannot be told from a default; ``lost`` distinct primary-loop requests completed but
    never stored (full queue, unreadable board, failed write, invalid event; `loss_applies`), so ``calls + lost`` never
    exceeds the distinct primary requests completed; ``unclassified`` evidence that could not be kept with its identity
    within the bounds (not classifiable as the run's own, or past the per-request bound so a repeat could not be told
    apart): incomplete coverage, never a primary-loss count; ``conflicts`` replays whose values disagree with the
    stored call.
    """

    key: str
    board: str
    task_id: str
    run_id: int
    workstream: str
    phase: str
    route: str
    model: str
    calls: int
    duration_calls: int
    duration_sum: float
    output_calls: int
    output_sum: int
    ambiguous_output: int
    lost: int
    unclassified: int
    conflicts: int
    first_call_ended: Optional[float]
    last_call_ended: Optional[float]

    @property
    def complete(self) -> bool:
        """No detected loss, unclassified evidence or conflict: the observed calls may still not be a census."""
        return self.lost == 0 and self.unclassified == 0 and self.conflicts == 0


def empty_summary(ctx: RunContext) -> RunSummary:
    return RunSummary(ctx.key, ctx.board, ctx.task_id, ctx.run_id, ctx.workstream, ctx.phase, UNKNOWN, UNKNOWN,
                      0, 0, 0.0, 0, 0, 0, 0, 0, 0, None, None)


def _merge_label(current: str, new: str, first: bool) -> str:
    return new if first or current == new else MIXED


def fold_call(summary: RunSummary, fact: CallFact) -> RunSummary:
    """``summary`` with one newly stored distinct call added."""
    first = summary.calls == 0
    measured = fact.output_tokens is not None
    return RunSummary(
        summary.key, summary.board, summary.task_id, summary.run_id, summary.workstream, summary.phase,
        _merge_label(summary.route, fact.provider, first), _merge_label(summary.model, fact.model, first),
        summary.calls + 1, summary.duration_calls + int(fact.duration is not None), summary.duration_sum + (fact.duration or 0),
        summary.output_calls + int(measured), summary.output_sum + (fact.output_tokens or 0),
        summary.ambiguous_output + int(fact.output_ambiguous), summary.lost, summary.unclassified, summary.conflicts,
        fact.ended_at if first else min(summary.first_call_ended or fact.ended_at, fact.ended_at),
        fact.ended_at if first else max(summary.last_call_ended or fact.ended_at, fact.ended_at),
    )


def with_anomalies(summary: RunSummary, *, lost: int = 0, unclassified: int = 0, conflicts: int = 0) -> RunSummary:
    fields = {**summary.__dict__, "lost": summary.lost + lost, "unclassified": summary.unclassified + unclassified,
              "conflicts": summary.conflicts + conflicts}
    return RunSummary(**fields)


_SUMMARY_COUNTS = ("calls", "duration_calls", "output_calls", "output_sum", "ambiguous_output", "lost", "unclassified",
                   "conflicts")


def _summary_counts_valid(row: Mapping[str, Any]) -> bool:
    if any(_count(row.get(k)) is None for k in _SUMMARY_COUNTS):
        return False
    available = row["calls"] - row["conflicts"]
    return (row["duration_calls"] <= available and row["output_calls"] + row["ambiguous_output"] <= available
            and row["output_calls"] <= row["output_sum"] <= row["output_calls"] * MAX_OUTPUT_TOKENS
            and row["duration_sum"] <= row["duration_calls"] * MAX_CALL_SECONDS)


def _summary_times_valid(row: Mapping[str, Any]) -> bool:
    first, last = row.get("first_call_ended"), row.get("last_call_ended")
    if row["calls"] == 0:
        return first is None and last is None
    first_ok, last_ok = _epoch(first), _epoch(last)
    return first_ok is not None and last_ok is not None and first_ok <= last_ok and (row["calls"] > 1 or first == last)


def _summary_labels_valid(row: Mapping[str, Any]) -> bool:
    if row["conflicts"] and (row["route"], row["model"]) != (MIXED, MIXED):
        return False
    idents = (row.get(k) for k in ("board", "task_id", "workstream"))
    return (all(safe_ident(v) is not None for v in idents) and bool(_DIGEST.fullmatch(row["key"]))
            and row["phase"] in PHASES and safe_label(row["route"], provider=True) is not None
            and safe_label(row["model"]) is not None)


def valid_summary(row: Mapping[str, Any]) -> Optional[RunSummary]:
    """A stored run summary revalidated on read, or ``None`` when any field is malformed (never coerced)."""
    try:
        duration_sum = finite_number(row.get("duration_sum"))
        if (duration_sum is None or duration_sum < 0 or _count(row.get("run_id")) in (None, 0)
                or not _summary_labels_valid(row) or not _summary_counts_valid(row) or not _summary_times_valid(row)):
            return None
        return RunSummary(**{f: row[f] for f in RunSummary.__dataclass_fields__})
    except (KeyError, TypeError):
        return None


def summary_matches(summary: RunSummary, ctx: RunContext) -> bool:
    """Whether a stored summary agrees with the board-proven run it is joined to: every identity it carries (key,
    board, Card, run, Workstream, Phase) equals ``ctx`` and its calls ended inside the run (`_in_window`: board
    clock precision only). A contradiction is not that run's evidence."""
    if (summary.key, summary.board, summary.task_id, summary.run_id, summary.workstream, summary.phase) != (
            ctx.key, ctx.board, ctx.task_id, ctx.run_id, ctx.workstream, ctx.phase):
        return False
    first, last = summary.first_call_ended, summary.last_call_ended
    if first is None or last is None:
        return summary.calls == 0 and first is None and last is None
    return _in_window(first, last, last, None, ctx)


@dataclass(frozen=True)
class CallRow:
    """One retained call: measured duration and reported output (``None`` when unreported or ambiguous)."""

    ended_at: float
    duration: Optional[float]
    output_tokens: Optional[int]
    provider: str
    model: str
    output_ambiguous: bool
    conflict: bool


def valid_call(row: Mapping[str, Any]) -> Optional[CallRow]:
    ended, duration = _epoch(row.get("ended_at")), finite_number(row.get("duration"))
    output = row.get("output_tokens")
    if ended is None or (row.get("duration") is not None and (duration is None or not 0 <= duration <= MAX_CALL_SECONDS)):
        return None
    if any(_count(row.get(k), 1) is None for k in ("output_ambiguous", "conflict")):
        return None
    if row["output_ambiguous"] and output is not None:
        return None
    if output is not None and _count(output, MAX_OUTPUT_TOKENS) in (None, 0):
        return None
    provider, model = safe_label(row.get("provider"), provider=True), safe_label(row.get("model"))
    if provider is None or model is None:
        return None
    if row["conflict"] and (duration, output, row["output_ambiguous"], provider, model) != (None, None, 0, MIXED, MIXED):
        return None
    return CallRow(ended, duration, output, provider, model, bool(row["output_ambiguous"]), bool(row["conflict"]))


def call_detail_state(summary: Optional[RunSummary], retained: int, now: float) -> str:
    """``unavailable`` (no summary), ``empty`` (no calls observed), ``expired`` (every call past retention),
    ``partial`` (some calls expired, damaged or lost) or ``ok``."""
    if summary is None:
        return "unavailable"
    if summary.calls == 0:
        return "empty" if summary.complete else "partial"
    if summary.last_call_ended is not None and call_expired(summary.last_call_ended, now):
        return "expired"
    if retained != summary.calls or not summary.complete:
        return "partial"
    return "ok"


def invalidate_call(summary: RunSummary, old: CallRow) -> RunSummary:
    remaining = summary.duration_calls - int(old.duration is not None)
    return replace(summary, conflicts=summary.conflicts + 1, route=MIXED, model=MIXED,
                   output_calls=summary.output_calls - int(old.output_tokens is not None),
                   output_sum=summary.output_sum - (old.output_tokens or 0),
                   ambiguous_output=summary.ambiguous_output - int(old.output_ambiguous),
                   duration_calls=remaining,
                   duration_sum=max(0.0, summary.duration_sum - (old.duration or 0)) if remaining else 0.0)


def _consistent(summary: RunSummary, calls: list[CallRow], now: float) -> bool:
    missing = summary.calls - len(calls)
    if missing < 0 or bool(missing) != call_expired(summary.first_call_ended, now):
        return False
    if not calls:
        return not summary.calls or call_expired(summary.last_call_ended, now)
    if summary.last_call_ended != calls[-1].ended_at or calls[-1].ended_at > now:
        return False
    if not missing and summary.first_call_ended != calls[0].ended_at:
        return False
    pairs = ((summary.route, {c.provider for c in calls}), (summary.model, {c.model for c in calls}))
    for label, labels in pairs:
        if label != MIXED and labels != {label}:
            return False
        if not missing and label == MIXED and len(labels) == 1 and MIXED not in labels:
            return False
    return _consistent_totals(summary, calls, missing)


def _consistent_totals(summary: RunSummary, calls: list[CallRow], missing: int) -> bool:
    timed = summary.duration_calls - sum(c.duration is not None for c in calls)
    reported = summary.output_calls - sum(c.output_tokens is not None for c in calls)
    ambiguous = summary.ambiguous_output - sum(c.output_ambiguous for c in calls)
    conflicts = summary.conflicts - sum(c.conflict for c in calls)
    tokens = summary.output_sum - sum(c.output_tokens or 0 for c in calls)
    seconds = math.fsum(c.duration or 0 for c in calls)
    available = missing - conflicts
    return (0 <= conflicts <= missing and 0 <= timed <= available and 0 <= ambiguous <= available
            and 0 <= reported <= available - ambiguous and reported <= tokens <= reported * MAX_OUTPUT_TOKENS
            and (seconds <= summary.duration_sum <= seconds + timed * MAX_CALL_SECONDS
                 or math.isclose(seconds, summary.duration_sum, abs_tol=1e-9)))


def checked_detail(summary: Optional[RunSummary], rows: list[Optional[CallRow]], now: float
                   ) -> tuple[str, Optional[RunSummary], list[CallRow]]:
    calls = [c for c in rows if c is not None]
    if summary is None or len(calls) != len(rows) or not _consistent(summary, calls, now):
        return "unavailable", None, []
    return call_detail_state(summary, len(calls), now), summary, calls
