"""Bounded, thread-safe, process-local memo for `/v2` projections, keyed by a store watermark version (no disk I/O;
`store` may `seed` it with persisted entries under their stored versions).

Concurrent misses on one exact ``(key, version)`` are coalesced (singleflight): one thread computes, the others wait
for its value or its exception; an exception is never stored."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Hashable, Iterable, Mapping
from types import TracebackType
from typing import Any, Callable, Generic, Optional, TypeVar

MAX_ENTRIES = 512
_T = TypeVar("_T")
_N = TypeVar("_N", bound=Hashable)
_LOCK = threading.Lock()
_ENTRIES: OrderedDict[Hashable, tuple[Hashable, Any]] = OrderedDict()
_ABSENT = object()  # a claimed name the computation left out: neither stored nor served


class _Flight:
    """One in-progress computation of an exact ``(key, version)``, owned by the thread that registered it."""

    __slots__ = ("owner", "done", "value", "error")

    def __init__(self) -> None:
        self.owner = threading.get_ident()
        self.done = threading.Event()
        self.value: Any = _ABSENT
        self.error: Optional[BaseException] = None


_FLIGHTS: dict[tuple[Hashable, Hashable], _Flight] = {}


class Batch(Generic[_N]):
    """One coalesced batch read: ``with Batch() as batch: batch.claim({name: (key, version)}, compute)``, then
    ``batch.values`` is ``{name: value}`` (a name the computation left out is absent).

    `claim` serves hits, registers a flight for every name with neither a hit nor a flight, and calls ``compute`` once
    with those names (plus any whose flight this thread already owns: a re-entrant call computes directly instead of
    waiting on itself). Leaving the block stores the computed values and wakes their waiters, then waits for the
    names other threads are computing and re-raises a failed one's exception. An exception leaving the block (from
    ``compute``, or from a read snapshot opened inside it that turned out torn) stores nothing and reaches every
    waiter instead: values are published only after everything inside the block finished cleanly."""

    def __init__(self) -> None:
        self.values: dict[_N, Any] = {}
        self._keys: dict[_N, tuple[Hashable, Hashable]] = {}
        self._mine: list[tuple[_N, _Flight]] = []
        self._waits: list[tuple[_N, _Flight]] = []
        self._computed: dict[_N, Any] = {}

    def __enter__(self) -> Batch[_N]:
        return self

    def claim(self, entries: Mapping[_N, tuple[Hashable, Hashable]],
              compute: Callable[[list[_N]], Mapping[_N, Any]]) -> None:
        """Claim ``entries`` (once per batch) and compute this thread's share inside the caller's block."""
        own: list[_N] = []
        with _LOCK:
            for name, (key, version) in entries.items():
                self._keys[name] = (key, version)
                hit = _ENTRIES.get(key)
                if hit is not None and hit[0] == version:
                    _ENTRIES.move_to_end(key)
                    self.values[name] = hit[1]
                    continue
                flight = _FLIGHTS.get((key, version))
                if flight is None:
                    flight = _FLIGHTS[(key, version)] = _Flight()
                    self._mine.append((name, flight))
                if flight.owner == threading.get_ident():
                    own.append(name)
                else:
                    self._waits.append((name, flight))
        if own:
            values = compute(own)
            self._computed = {name: values[name] for name in own if name in values}

    def __exit__(self, exc_type: Optional[type[BaseException]], exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> None:
        computed = {} if exc is not None else self._computed
        with _LOCK:
            for name, value in computed.items():
                _store(*self._keys[name], value)
            for name, flight in self._mine:
                del _FLIGHTS[self._keys[name]]
                flight.value, flight.error = computed.get(name, _ABSENT), exc
                flight.done.set()
        if exc is None:
            self.values.update(computed)
            self._await_others()

    def _await_others(self) -> None:
        for name, flight in self._waits:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            if flight.value is not _ABSENT:
                self.values[name] = flight.value


def _store(key: Hashable, version: Hashable, value: Any) -> None:
    """``value`` as the newest entry (the caller holds `_LOCK`); least recently used beyond `MAX_ENTRIES` go."""
    _ENTRIES[key] = (version, value)
    _ENTRIES.move_to_end(key)
    while len(_ENTRIES) > MAX_ENTRIES:
        _ENTRIES.popitem(last=False)


def get_or_compute(key: Hashable, version: Hashable, fn: Callable[[], _T]) -> _T:
    """The value memoized for ``key`` at ``version``, else ``fn()`` stored as the newest entry; concurrent callers
    of the same ``(key, version)`` share one ``fn()`` run and its value or exception (`Batch`)."""
    with Batch[Hashable]() as batch:
        batch.claim({key: (key, version)}, lambda _own: {key: fn()})
    value: _T = batch.values[key]
    return value


_INFLIGHT: dict[Hashable, _Flight] = {}


def coalesce(key: Hashable, fn: Callable[[], _T]) -> _T:
    """``fn()``, shared with every concurrent caller of the same ``key`` while it runs (its value or exception);
    nothing is stored: a call after it finished runs ``fn()`` again. ``key`` must pin every input of ``fn``."""
    with _LOCK:
        flight = _INFLIGHT.get(key)
        leader = flight is None
        if flight is None:
            flight = _INFLIGHT[key] = _Flight()
    if not leader:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        shared: _T = flight.value
        return shared
    try:
        value = flight.value = fn()
        return value
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _LOCK:
            del _INFLIGHT[key]
        flight.done.set()


def peek(key: Hashable, version: Hashable) -> Any:
    """The value memoized for ``key`` at exactly ``version``, else ``None`` (never computes, waits or reorders)."""
    with _LOCK:
        hit = _ENTRIES.get(key)
    return hit[1] if hit is not None and hit[0] == version else None


def seed(items: Iterable[tuple[Hashable, Hashable, Any]]) -> int:
    """Store each ``(key, version, value)`` whose key holds nothing yet, as the least recently used entries (a
    persisted entry never displaces one this process computed); the number stored."""
    stored = 0
    with _LOCK:
        for key, version, value in items:
            if key not in _ENTRIES and len(_ENTRIES) < MAX_ENTRIES:
                _ENTRIES[key] = (version, value)
                _ENTRIES.move_to_end(key, last=False)
                stored += 1
    return stored


def clear() -> None:
    with _LOCK:
        _ENTRIES.clear()


def size() -> int:
    with _LOCK:
        return len(_ENTRIES)
