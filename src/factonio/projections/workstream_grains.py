"""Grain freshness of memoized `/v2` workstream views (`workstreams.load_scope`): what each view read beyond its key
(gate snapshot files, `summaries.db` rows), the state it read them at, and the memo version derived from both; plus
their persistence (`store`): a restarted process seeds both under the exact versions a live process would hold."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Hashable, Mapping, NamedTuple, Optional, Sequence

from .. import summaries, trail
from ..arena.arena.manifests import runs_root, safe_workstream
from . import memo, store
from .store_codec import Entry, Header
from .watermark import read_fingerprints

WorkstreamView = tuple[dict[str, Any], dict[str, Any]]  # (detail payload, `attention_facts` + ``closed``)


def stat_token(path: Path) -> str:
    """``os.stat`` token of a SQLite file and its WAL; an empty WAL (a reader just opened it) reads as absent. The
    ctime moves on a permission change too, so a store that became unreadable never matches its earlier token."""
    parts = []
    for p in (path, Path(f"{path}-wal")):
        try:
            st = os.stat(p)
        except (FileNotFoundError, NotADirectoryError):
            st = None
        parts.append(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}" if st is not None and st.st_size
                     else "0")
    return "|".join(parts)


ReadSet = tuple[tuple[Mapping[str, Any], ...], frozenset[tuple[str, str]]]  # (gate targets, summary keys) read


class _Grain(NamedTuple):
    """What one memoized view read beyond its key (`ReadSet`) and the state it read them at."""

    base: Hashable  # the memo version without any gate / summary state
    version: Hashable  # the memo version the view was stored under
    reads: ReadSet
    token: Hashable  # `_read_tokens` of ``reads`` as projected; `_UNSURE` when a write may have raced the projection
    grain: Hashable  # the global (``pr-gates/``, `summaries.db`) `_grain_token` it was last validated at


_UNSURE = object()
GRAINS: dict[str, _Grain] = {}
_RACES = [0]  # bumped per projection a gate / summary write raced: a fresh version never repeats a raced one's
_GRAINS_LOCK = threading.Lock()


def _grain_token() -> tuple[str, str]:
    """``(pr-gates/ fingerprint, summaries.db stat token)``: moves on any gate snapshot or summary write."""
    return dict(read_fingerprints())["g"], stat_token(summaries.summaries_db_path())


def _read_tokens(sets: Mapping[str, ReadSet]) -> dict[str, Hashable]:
    """Each `ReadSet`'s gate file stats and summary row digests, read in one batched pass."""
    rows = summaries.read_set_tokens({k for _, keys in sets.values() for k in keys})
    return {n: (trail.gate_snapshot_tokens(gates), tuple(sorted((k, rows[k]) for k in keys)))
            for n, (gates, keys) in sets.items()}


def grain_versions(bases: Mapping[str, Hashable], grain: Hashable) -> dict[str, Hashable]:
    """The memo version of each workstream: the version its last projection was stored under while that projection's
    read set is unchanged (re-checked in one batched pass only for those last validated at another ``grain``), else
    a fresh one, so an unrelated gate / summary write keeps every other workstream cached. A raced projection
    (`_UNSURE`) is never reused and bumps `_RACES`, so a later fresh version never repeats its key even once the
    read state (and the ``pr-gates/`` listing in ``grain``) is back to the one it was selected at."""
    with _GRAINS_LOCK:
        known = {n: g for n in bases if (g := GRAINS.get(n)) is not None and g.base == bases[n]}
        races = _RACES[0]
    now = _read_tokens({n: g.reads for n, g in known.items() if g.grain != grain and g.token is not _UNSURE})
    out: dict[str, Hashable] = {}
    for name, base in bases.items():
        g = known.get(name)
        if g is None or g.token is _UNSURE or (g.grain != grain and now[name] != g.token):
            out[name] = (base, now.get(name, grain), races)
            continue
        out[name] = g.version
        with _GRAINS_LOCK:
            if g.grain != grain and GRAINS.get(name) is g:
                GRAINS[name] = g._replace(grain=grain)
    return out


def project_grained(own: list[str], bases: Mapping[str, Hashable], versions: Mapping[str, Hashable],
                     grain: Hashable, project: Callable[[list[str], dict[str, ReadSet]], dict[str, WorkstreamView]]
                     ) -> dict[str, WorkstreamView]:
    """``project(own)``, recording each name's `_Grain`. Its token is read before the projection when the name's
    previous read set predicts this one, else after it; either only holds when ``grain`` did not move meanwhile."""
    with _GRAINS_LOCK:
        predicted = {n: g.reads for n in own if (g := GRAINS.get(n)) is not None}
    before, reads = _read_tokens(predicted), dict[str, ReadSet]()
    views = project(own, reads)
    after = _read_tokens({n: r for n, r in reads.items() if r != predicted.get(n)})
    steady = _grain_token() == grain
    with _GRAINS_LOCK:
        for name, read in reads.items():
            token = (before[name] if read == predicted.get(name) else after[name]) if steady else _UNSURE
            GRAINS.pop(name, None)
            GRAINS[name] = _Grain(bases[name], versions[name], read, token, grain)
        while len(GRAINS) > memo.MAX_ENTRIES:
            del GRAINS[next(iter(GRAINS))]
        _RACES[0] += not steady
    return views


# --- persisted views (`store`) ------------------------------------------------------------------------------------

VIEW, FLAGGED, SHARES = "v2_workstream", "v2_flagged", "status_shares"


def has_arena(name: str) -> bool:
    """A workstream with an arena directory is never persisted nor restored: arena manifests are outside its memo
    version, so only a fresh process (an empty memo) refreshes them."""
    try:
        return (runs_root() / safe_workstream(name) / "arena").is_dir()
    except OSError:
        return True


def _races(grain: _Grain) -> int:
    version: Any = grain.version
    return int(version[2])


def _own_base(grain: _Grain) -> bool:
    """``grain`` was stored at ``(base, token, races)`` of its own base (`grain_versions`)."""
    version: Any = grain.version
    return type(version) is tuple and len(version) == 3 and version[0] == grain.base


def _grain_of(entry: Entry) -> Optional[_Grain]:
    """The `_Grain` a persisted view carries, when it has exactly the shape `persist` writes: its version is
    ``(base, token, races)`` (`grain_versions`), so the base is not stored twice."""
    grain, payload, version = entry.grain, entry.payload, entry.version
    if type(grain) is not tuple or len(grain) != 3 or type(payload) is not tuple or len(payload) != 2 \
            or not all(type(p) is dict for p in payload) or type(version) is not tuple or len(version) != 3 \
            or type(version[2]) is not int:
        return None
    base, (reads, token, at) = version[0], grain
    if type(reads) is not tuple or len(reads) != 2 or type(reads[0]) is not tuple \
            or not all(type(t) is dict for t in reads[0]) or type(reads[1]) is not frozenset \
            or not all(type(k) is tuple and len(k) == 2 and all(type(p) is str for p in k) for k in reads[1]):
        return None
    try:
        hash((base, token, at))
    except TypeError:
        return None
    return _Grain(base, entry.version, reads, token, at)


def _shares(entry: Entry) -> Optional[Mapping[str, Any]]:
    """The read-only `GET /status` shares a persisted ``status_shares`` entry holds, when it has exactly that shape."""
    key, payload = entry.key, entry.payload
    if type(key) is not tuple or len(key) != 3 or key[0] != SHARES or type(payload) is not dict \
            or not all(type(v) is tuple and len(v) == 3 and all(type(n) is int for n in v) for v in payload.values()):
        return None
    return MappingProxyType(payload)


def _seed(entries: list[Entry]) -> int:
    """Seed `memo` (and each view's `_Grain`) with the persisted ``entries``; the number left unused."""
    items: list[tuple[Hashable, Hashable, Any]] = []
    unused, races = 0, -1
    with _GRAINS_LOCK:
        for entry in entries:
            key = entry.key
            if type(key) is tuple and len(key) == 2 and key[0] == VIEW and type(key[1]) is str:
                grain = _grain_of(entry)
                if grain is None or has_arena(key[1]):
                    unused += 1
                    continue
                if key[1] not in GRAINS:
                    GRAINS[key[1]] = grain
                races = max(races, _races(grain))
            elif _shares(entry) is not None:
                items.append((key, entry.version, _shares(entry)))
                continue
            elif not (type(key) is tuple and len(key) == 3 and key[0] == FLAGGED and type(entry.payload) is list):
                unused += 1
                continue
            items.append((key, entry.version, entry.payload))
        _RACES[0] = max(_RACES[0], races + 1)  # a fresh version never repeats a persisted one
    return unused + len(items) - memo.seed(items)


def restore(head: Optional[Header]) -> None:
    """Load the persisted entries of ``head``'s home once per process (`store.load`)."""
    if head is not None:
        store.load(head, memo.MAX_ENTRIES, _seed)


def persist(head: Optional[Header], views: Mapping[str, WorkstreamView], versions: Mapping[str, Hashable],
            extra: Sequence[Entry] = ()) -> None:
    """Write each freshly computed view whose projection no write raced (and whose workstream has no arena), plus
    ``extra`` entries, after the read that computed them published cleanly."""
    if head is None:
        return
    with _GRAINS_LOCK:
        grains = {n: g for n in views if (g := GRAINS.get(n)) is not None and g.token is not _UNSURE
                  and g.version == versions.get(n)}
    entries = [Entry((VIEW, n), g.version, (g.reads, g.token, g.grain), views[n]) for n, g in grains.items()
               if _own_base(g) and not has_arena(n)]
    if entries or extra:
        store.save(head, [*entries, *extra], memo.MAX_ENTRIES)
