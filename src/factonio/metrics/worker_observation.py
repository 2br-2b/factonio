"""Best-effort worker observation. Hooks stamp transient turn evidence in order without I/O.
Only the bounded writer proves board ownership and windows, including on loss-only recovery.
"""

from __future__ import annotations

import atexit
import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional, Union

from ..config.config.workers import ctx_profile_name
from ..foundation.store_kanban import board_generation, query_run_attribution, resolve_env_workstream, resolve_kanban_db_path
from .observation import (
    CallFact,
    LossLedger,
    LostEvent,
    MainLineage,
    Marker,
    Rotation,
    RunContext,
    TurnMarker,
    WorkerBinding,
    admission_record,
    as_lost,
    eligible,
    opaque_id,
    call_or_lost,
    rotation,
    run_context,
    turn_marker,
    worker_binding,
)
from .observation_store import record_calls

logger = logging.getLogger(__name__)

BINDING_MAX = 8  # a worker process normally has exactly one
QUEUE_MAX = 256
BATCH_MAX = 64
PENDING_MAX = 256
POLL_S = 0.2
IDLE_EXIT_S = 5.0
FLUSH_TIMEOUT_S = 2.0

class Captured(NamedTuple):
    lineage: MainLineage
    event: Optional[Union[CallFact, LostEvent]]


Payload = Union[CallFact, LostEvent, Marker, Captured]
Item = tuple[WorkerBinding, Payload]
_TRANSIENT = object()  # the board could not be read: neither proof nor disproof of the run


class Observer:
    """The process-wide bounded queue, its single on-demand writer thread and the per-run loss bookkeeping."""

    def __init__(self, *, write: Callable[..., Any] = record_calls,
                 attribution: Optional[Callable[[WorkerBinding], Any]] = None,
                 clock: Callable[[], float] = time.time, idle_exit_s: float = IDLE_EXIT_S) -> None:
        self.queue: queue.Queue[Item] = queue.Queue(QUEUE_MAX)
        self.lock = threading.Lock()
        # Guarded by ``lock`` (hooks and the writer both use them; nothing under it does I/O).
        self.lineages: dict[WorkerBinding, MainLineage] = {}
        self.generations: dict[WorkerBinding, Optional[str]] = {}
        self.contexts: dict[WorkerBinding, RunContext] = {}
        self.pending: dict[WorkerBinding, LossLedger] = {}  # provisional until board revalidation
        self.owed: dict[str, tuple[RunContext, LossLedger]] = {}  # the proven run's own loss, by run key
        self.thread: Optional[threading.Thread] = None
        self.stopping = False
        self.write, self.clock, self.idle_exit_s = write, clock, idle_exit_s
        self.attribution = attribution or _board_attribution
        self.exit_registered = False

    # --- hook side (no I/O, never blocks) ---

    def offer(self, item: Item) -> None:
        binding, payload = item
        with self.lock:
            if self.stopping or (binding not in self.lineages and len(self.lineages) >= BINDING_MAX):
                return
            captured = self._capture(binding, payload)
            if captured is None:
                if self.lineages[binding].overflow:
                    self._ensure_writer()
                return
            try:
                self.queue.put_nowait((binding, captured))
            except queue.Full:
                if captured.event is not None:
                    self._lose_locked(binding, as_lost(captured.event))
            self._ensure_writer()

    def _capture(self, binding: WorkerBinding, payload: Payload) -> Optional[Captured]:
        if isinstance(payload, Captured):
            return payload
        lineage = self.lineages.setdefault(binding, MainLineage())
        if isinstance(payload, (TurnMarker, Rotation)):
            lineage.note(payload)
            return None
        if not eligible(payload, self.clock()):
            return None
        return Captured(lineage, lineage.capture(payload))

    def _lose_locked(self, binding: WorkerBinding, event: LostEvent) -> None:
        lineage = self.lineages[binding]
        if lineage.root is not None and event.origin != lineage.root:
            return
        if eligible(event, self.clock(), self.contexts.get(binding)):
            self.pending.setdefault(binding, LossLedger(PENDING_MAX)).add(event)

    def _ensure_writer(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            return
        if not self.exit_registered:
            atexit.register(self.flush)
            self.exit_registered = True
        thread = threading.Thread(target=self._run, name="factonio-observation-writer", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            return  # thread limit or interpreter shutdown: never join an unstarted thread
        self.thread = thread

    # --- writer side ---

    def _take(self) -> list[Item]:
        try:
            batch = [self.queue.get(timeout=POLL_S)]
        except queue.Empty:
            return []
        while len(batch) < BATCH_MAX:
            try:
                batch.append(self.queue.get_nowait())
            except queue.Empty:
                break
        return batch

    def _should_exit(self, idle_since: float) -> bool:
        with self.lock:
            if not self.queue.empty() or (not self.stopping and time.monotonic() - idle_since < self.idle_exit_s):
                return False
            self.thread = None
            return True

    def _run(self) -> None:
        idle_since = time.monotonic()
        while True:
            batch = self._take()
            if batch:
                self._safe(self.drain, batch)
                idle_since = time.monotonic()
                continue
            # Idle (and before exiting): retry pending and owed loss without waiting for later traffic.
            self._safe(self._settle)
            if self._should_exit(idle_since):
                return

    def _safe(self, step: Callable[..., None], *args: Any) -> None:
        try:
            step(*args)
        except Exception:  # an observer bug must never kill the writer or reach the agent loop
            logger.debug("factonio observation batch skipped")

    def drain(self, batch: list[Item]) -> None:
        groups: dict[WorkerBinding, list[Captured]] = {}
        with self.lock:
            for binding, payload in batch:
                captured = self._capture(binding, payload)
                if captured is not None:
                    groups.setdefault(binding, []).append(captured)
        for binding, events in groups.items():
            self._write_group(binding, events)
        self._settle()

    def _context(self, binding: WorkerBinding) -> Any:
        """Keep unproven candidates only on the same board file. Never settle against a cached open run."""
        try:
            task, run, event, generation = self.attribution(binding)
            admission = admission_record(binding.board, binding.task_id, binding.run_id, event)
            ctx = run_context(binding, task, run, admission, generation)
        except Exception:  # SQLite contention, or malformed board metadata
            ctx = admission = None
            try:
                generation = board_generation(_worker_board(binding))
            except OSError:
                generation = self.generations.get(binding)
        with self.lock:
            old = self.contexts.get(binding)
            previous = self.generations.setdefault(binding, generation)
            if previous != generation or (old and ctx and old.key != ctx.key):
                self.lineages[binding] = MainLineage()
                self.pending.pop(binding, None)
                self.contexts.pop(binding, None)
                self.generations[binding] = generation
            if ctx is None or admission is None or ctx.phase == "other":
                return _TRANSIENT
            self.lineages.setdefault(binding, MainLineage()).admit(admission.session_id)
            self.contexts[binding] = ctx
        return ctx

    def _write_group(self, binding: WorkerBinding, batch: list[Captured]) -> None:
        ctx = self._context(binding)
        now = self.clock()
        with self.lock:
            lineage = self.lineages[binding]
            events = [c.event for c in batch if c.lineage is lineage and c.event is not None]
            if ctx is _TRANSIENT:
                for event in events:
                    self._lose_locked(binding, as_lost(event))
                return
        facts: list[CallFact] = []
        own = LossLedger(PENDING_MAX)
        for event in events:
            if event.origin == lineage.root and eligible(event, now, ctx):
                if isinstance(event, CallFact):
                    facts.append(event)
                else:
                    own.add(event)
        self._commit_group(lineage, ctx, facts, own)

    def _commit_group(self, lineage: MainLineage, ctx: RunContext, facts: list[CallFact], own: LossLedger) -> None:
        # An unresolved callback alone cannot establish that this worker made any primary requests.
        if not lineage.observed and not facts and not own.events:
            lineage.gaps += own.uncertain(self.clock())
            return
        if facts or own:
            lineage.observed = True
            own.unclassified += lineage.gaps
            lineage.gaps = 0
            self._record(ctx, facts, own)

    def _record(self, ctx: RunContext, facts: list[CallFact], own: LossLedger) -> None:
        try:
            now = self.clock()
            self.write(ctx, facts, now=now, lost=own.counted(), unclassified=own.uncertain(now))
        except Exception:  # never retry measurements, only the proven debt
            with self.lock:
                ledger = self.owed.setdefault(ctx.key, (ctx, LossLedger(PENDING_MAX)))[1]
                for fact in facts:
                    ledger.add(as_lost(fact))
                ledger.merge(own)
                # Reserve one slot per active binding. A prolonged outage can also retain up to
                # BINDING_MAX displaced generations, never at the expense of a still-live run.
                active = {current.key for current in self.contexts.values()}
                displaced = [key for key in self.owed if key not in active]
                if len(displaced) > BINDING_MAX:
                    del self.owed[displaced[0]]

    def _settle(self) -> None:
        with self.lock:
            waiting = set(self.pending) | {b for b, line in self.lineages.items() if line.overflow}
            waiting.update(c.binding for c, _ in self.owed.values())
        for binding in waiting:
            ctx = self._context(binding)
            if ctx is _TRANSIENT:
                continue
            with self.lock:
                lineage = self.lineages[binding]
                pending = self.pending.pop(binding, LossLedger(PENDING_MAX))
                pending.unclassified += lineage.take_overflow()
                due = [self.owed.pop(key) for key, (c, _) in list(self.owed.items())
                       if c.binding == binding]
            for old, ledger in due:
                if old.key == ctx.key:
                    pending.merge(ledger)
                else:  # a replaced board cannot change an already proven debt's destination
                    self._record(old, [], ledger)
            own = pending.classify(lineage, ctx, self.clock())
            self._commit_group(lineage, ctx, [], own)

    def flush(self, timeout: float = FLUSH_TIMEOUT_S) -> None:
        """Close intake and give outstanding evidence one bounded final opportunity, including after idle exit."""
        with self.lock:
            self.stopping = True
            if self.pending or self.owed or not self.queue.empty() or any(line.overflow for line in self.lineages.values()):
                self._ensure_writer()
            thread = self.thread
        if thread is not None:
            thread.join(timeout)


def _worker_board(binding: WorkerBinding) -> Path:
    # Passing an explicit slug to Hermes bypasses its worker-only DB pin, even for the default board.
    return resolve_kanban_db_path(None if os.environ.get("HERMES_KANBAN_DB") else binding.board)


def _board_attribution(binding: WorkerBinding) -> Any:
    return query_run_attribution(_worker_board(binding), binding.task_id, binding.run_id)


OBSERVER = Observer()

_PARSERS: dict[str, Callable[[Any], Optional[Payload]]] = {
    "pre_llm_call": turn_marker,
    "post_compaction": rotation,
    "post_api_request": call_or_lost,
}


class ObservationHooks:
    """The observer callbacks (``pre_llm_call``, ``post_compaction``, ``post_api_request``) of one plugin context;
    inert until all three are registered (`activate`)."""

    def __init__(self, ctx: Any, observer: Optional[Observer] = None) -> None:
        self.profile, self.observer, self.active = ctx_profile_name(ctx), observer, False

    def activate(self) -> None:
        self.active = True

    def callback(self, hook: str) -> Callable[..., None]:
        parse = _PARSERS[hook]

        def _observe(**kwargs: Any) -> None:
            try:
                if not self.active:
                    return None
                binding = worker_binding(os.environ, self.profile, resolve_env_workstream())
                if binding is None:
                    return None
                payload = parse(kwargs)
                if payload is None and hook == "post_compaction" and (new := opaque_id(kwargs.get("session_id"))):
                    payload = Rotation("", new)
                if payload is not None:
                    (self.observer or OBSERVER).offer((binding, payload))
            except Exception:  # never fail, delay or redirect the model loop
                pass
            return None

        _observe.__name__ = f"factonio_observe_{hook}"
        return _observe
