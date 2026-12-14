"""Read-only store watermark of the `/v2` read models and its opaque change-feed cursor codec.

The watermark is the newest non-heartbeat `kanban.db` ``task_events`` id (``k``), the newest `trail.db` ``decisions``
rowid (``t``), ``os.stat`` fingerprints (``f``) of `pr-gates/`, `repos.json`, `harness_approvals.json` and the root
`config.yaml`, and the lineage (``l``) of both databases. Every store is opened ``mode=ro``; nothing is created,
migrated, locked for writing or spawned.

Lineage: per database, ``<store>i`` digests the file's ``(st_dev, st_ino)`` and ``<store>a`` anchors the row at the
watermark's own maximum (the ``k`` event / ``t`` decision). Both are stable across appends, WAL writes and checkpoints;
a same-path recreation changes the inode or, when the OS reuses the inode, no longer holds that exact row.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .. import trail
from ..config.config import get_root_hermes_home_path, repos_store_path
from ..foundation.store_kanban import (
    KANBAN_WORKSTREAM_COLUMN,
    chunked_in_query,
    open_kanban_ro,
    resolve_kanban_db_path,
    sqlite_idle,
)
from ..harness.approval import APPROVALS_FILE
from ..trail.store import query_trail_ro, trail_db_exists

CURSOR_VERSION = 1
CURSOR_MAX_CHARS = 512
# Fingerprinted sources: `harness_approvals.json`, root `config.yaml`, `pr-gates/`, `repos.json`.
FINGERPRINT_KEYS: tuple[str, ...] = ("a", "c", "g", "r")
# Lineage of `kanban.db` (``k*``) and `trail.db` (``t*``): ``a`` = anchor row digest, ``i`` = file identity digest.
LINEAGE_KEYS: tuple[str, ...] = ("ka", "ki", "ta", "ti")
ABSENT = "0"
_CURSOR_RE = re.compile(r"[A-Za-z0-9_-]+")
_DIGEST_RE = re.compile(r"[0-9a-f]{16}")
_MAX_ID = 2**63 - 1
STORE_UNAVAILABLE = "a Factonio store (kanban.db, trail.db or a plugin-data file) is unreadable or corrupt"


class StoreChangedError(sqlite3.OperationalError):
    """An idle store read ``immutable=1`` changed before its reads finished: the result may mix revisions (retry)."""


class StoreUnavailableError(RuntimeError):
    """A store exists but cannot be read (never reported as empty); the message never names a host path."""


@dataclass(frozen=True)
class Watermark:
    k: int
    t: int
    f: tuple[tuple[str, str], ...]  # sorted (FINGERPRINT_KEYS, digest-or-ABSENT) pairs
    lin: tuple[tuple[str, str], ...] = tuple((key, ABSENT) for key in LINEAGE_KEYS)  # sorted (LINEAGE_KEYS, ...) pairs

    def fingerprints(self) -> dict[str, str]:
        return dict(self.f)

    def lineage(self) -> dict[str, str]:
        return dict(self.lin)

    def token(self) -> str:
        """A compact version string that changes whenever any watermark component changes."""
        digest = hashlib.sha256(json.dumps([self.f, self.lin]).encode("utf-8")).hexdigest()[:12]
        return f"{self.k}.{self.t}.{digest}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _stat_line(name: str, st: os.stat_result) -> str:
    return f"{name}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"


def _file_fingerprint(path: Path) -> str:
    try:
        return _digest(_stat_line("", os.stat(path)))
    except (FileNotFoundError, NotADirectoryError):
        return ABSENT


def _dir_fingerprint(path: Path) -> str:
    try:
        it = os.scandir(path)
    except (FileNotFoundError, NotADirectoryError):
        return ABSENT
    lines = []
    with it:
        for entry in it:
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue  # a transient entry (an `atomic_write_json` temp file) renamed away mid-scan
            lines.append(_stat_line(entry.name, st))
    return _digest("\n".join(sorted(lines)))


def _plugin_data_dir() -> Path:
    return repos_store_path().parent


def read_fingerprints() -> tuple[tuple[str, str], ...]:
    """``os.stat``-only fingerprints of the file-backed sources (``ABSENT`` when missing; ``OSError`` otherwise)."""
    return (
        ("a", _file_fingerprint(_plugin_data_dir() / APPROVALS_FILE)),
        ("c", _file_fingerprint(get_root_hermes_home_path() / "config.yaml")),
        ("g", _dir_fingerprint(trail.gate_snapshots_dir())),
        ("r", _file_fingerprint(repos_store_path())),
    )


def _file_token(path: Path) -> Optional[tuple[int, int, int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


@contextlib.contextmanager
def _guarded_ro(path: Path, opener: Any) -> Iterator[Optional[sqlite3.Connection]]:
    """``opener(path, immutable)``: ``mode=ro``, plus ``immutable=1`` while the store is `sqlite_idle` so a GET leaves
    no ``-wal`` / ``-shm`` behind. An immutable reader takes no lock, so when the file changed under it (a
    checkpoint, a recreation) before the reads finished, `StoreChangedError` discards everything read."""
    before = _file_token(path)
    immutable = before is not None and sqlite_idle(path)
    conn = opener(path, immutable)
    try:
        yield conn
    finally:
        if conn is not None:
            conn.close()
    if immutable and conn is not None and _file_token(path) != before:
        raise StoreChangedError(f"{path.name} changed during an immutable read")


def open_kanban() -> contextlib.AbstractContextManager[Optional[sqlite3.Connection]]:
    """The active `kanban.db` opened ``mode=ro`` (`_guarded_ro`; ``None`` when absent; ``sqlite3.Error`` when
    unusable or changed under the read)."""
    return _guarded_ro(resolve_kanban_db_path(),
                       lambda p, immutable: open_kanban_ro(p, strict=True, immutable=immutable))


def open_trail() -> contextlib.AbstractContextManager[Optional[sqlite3.Connection]]:
    """`trail.db` opened ``mode=ro`` (`_guarded_ro`; ``None`` when absent; ``OSError`` / ``sqlite3.Error`` when
    unusable or changed under the read)."""
    return _guarded_ro(trail.trail_db_path(),
                       lambda p, immutable: query_trail_ro(p, immutable=immutable) if trail_db_exists(p) else None)


def host_roots(registry: Mapping[str, Any]) -> tuple[str, ...]:
    """Absolute host prefixes no served text may contain: the active and root `HERMES_HOME` and every registered
    checkout ``path``, each as given (``~`` expanded) and resolved, without a trailing separator."""
    raw: list[Any] = [os.environ.get("HERMES_HOME"), str(get_root_hermes_home_path())]
    raw += [entry.get("path") for entry in registry.values() if isinstance(entry, Mapping)]
    roots: set[str] = set()
    for value in raw:
        if isinstance(value, str) and value.strip():
            path = os.path.expanduser(value.strip())
            roots.update(r for p in (path, os.path.realpath(path)) if len(r := p.rstrip("/\\")) > 1)
    return tuple(sorted(roots))


def has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def kanban_max_event_id(conn: Optional[sqlite3.Connection]) -> int:
    """Newest non-heartbeat ``task_events`` id (``0`` for an absent store or table)."""
    if conn is None or not has_table(conn, "task_events"):
        return 0
    row = conn.execute("SELECT id FROM task_events WHERE kind != 'heartbeat' ORDER BY id DESC LIMIT 1").fetchone()
    return int(row[0]) if row is not None else 0


def trail_max_rowid(conn: Optional[sqlite3.Connection]) -> int:
    if conn is None or not has_table(conn, "decisions"):
        return 0
    return int(conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM decisions").fetchone()[0])


def _file_identity(path: Path) -> str:
    """Digest of ``(st_dev, st_ino)``: unchanged by writes, changed by a same-path recreation on a fresh inode."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ABSENT
    return _digest(f"{st.st_dev}:{st.st_ino}")


def _row_digest(row: Optional[Iterable[Any]]) -> str:
    return ABSENT if row is None else _digest(json.dumps(list(row), default=repr))


def kanban_anchor(conn: Optional[sqlite3.Connection], event_id: int) -> str:
    """Digest of the whole ``task_events`` row ``event_id`` (``ABSENT`` for ``0`` or a missing row)."""
    if conn is None or event_id == 0 or not has_table(conn, "task_events"):
        return ABSENT
    return _row_digest(conn.execute("SELECT id, task_id, run_id, kind, payload, created_at FROM task_events "
                                    "WHERE id = ?", (event_id,)).fetchone())


def trail_anchor(conn: Optional[sqlite3.Connection], rowid: int) -> str:
    """Digest of the ``decisions`` row ``rowid`` (``ABSENT`` for ``0`` or a missing row)."""
    if conn is None or rowid == 0 or not has_table(conn, "decisions"):
        return ABSENT
    return _row_digest(conn.execute("SELECT rowid, id, ts FROM decisions WHERE rowid = ?", (rowid,)).fetchone())


def _anchors(conn: Optional[sqlite3.Connection], table: str, sql: str, keys: Iterable[int]) -> dict[int, str]:
    """``{key: anchor}`` for every key in one chunked read (``ABSENT`` for ``0``, a missing row or no ``table``)."""
    wanted = set(keys)
    out = dict.fromkeys(wanted, ABSENT)
    present = sorted(k for k in wanted if k != 0)
    if conn is not None and present and has_table(conn, table):
        for row in chunked_in_query(conn, sql, present):
            out[int(row[0])] = _row_digest(row)
    return out


def kanban_anchors(conn: Optional[sqlite3.Connection], event_ids: Iterable[int]) -> dict[int, str]:
    """`kanban_anchor` of each of ``event_ids``, read in one batch instead of one query per id."""
    return _anchors(conn, "task_events", "SELECT id, task_id, run_id, kind, payload, created_at FROM task_events "
                    "WHERE id IN ({placeholders})", event_ids)


def trail_anchors(conn: Optional[sqlite3.Connection], rowids: Iterable[int]) -> dict[int, str]:
    """`trail_anchor` of each of ``rowids``, read in one batch instead of one query per row."""
    return _anchors(conn, "decisions", "SELECT rowid, id, ts FROM decisions WHERE rowid IN ({placeholders})", rowids)


def store_identities() -> tuple[str, str]:
    """``(kanban.db, trail.db)`` file identity digests (`_file_identity`); read them before opening the stores."""
    return _file_identity(resolve_kanban_db_path()), _file_identity(trail.trail_db_path())


def watermark_on(kconn: Optional[sqlite3.Connection], tconn: Optional[sqlite3.Connection],
                 identities: tuple[str, str]) -> Watermark:
    """The watermark read over the caller's open stores (inside its read snapshots, so it versions exactly what
    the caller reads next) and their `store_identities`; ``sqlite3.Error`` / ``OSError`` propagate."""
    k, t = kanban_max_event_id(kconn), trail_max_rowid(tconn)
    lineage = (("ka", kanban_anchor(kconn, k)), ("ki", identities[0]), ("ta", trail_anchor(tconn, t)),
               ("ti", identities[1]))
    return Watermark(k, t, read_fingerprints(), lineage)


def read_watermark() -> Watermark:
    """The current watermark; `StoreUnavailableError` when any store exists but cannot be read."""
    try:
        identities = store_identities()
        with open_kanban() as kconn, open_trail() as tconn:
            return watermark_on(kconn, tconn, identities)
    except (sqlite3.Error, OSError) as exc:
        raise StoreUnavailableError(STORE_UNAVAILABLE) from exc


def same_lineage(since: Watermark, mark: Watermark, kconn: Optional[sqlite3.Connection],
                 tconn: Optional[sqlite3.Connection]) -> bool:
    """Whether ``since`` was read from the same `kanban.db` / `trail.db` lineage as ``mark`` (its stores at ``kconn`` /
    ``tconn``). A lineage breaks when a store's maximum went backwards, its file identity changed (a store that did not
    exist at ``since`` has no older lineage: the delta from ``0`` covers it), or the row ``since`` anchored on is
    gone or different."""
    before, after = since.lineage(), mark.lineage()
    stores = ((since.k, mark.k, "k", kanban_anchor, kconn), (since.t, mark.t, "t", trail_anchor, tconn))
    for old_max, new_max, key, anchor, conn in stores:
        old_ident = before[f"{key}i"]
        if old_max > new_max or (old_ident != ABSENT and old_ident != after[f"{key}i"]):
            return False
        if old_max > 0 and anchor(conn, old_max) != before[f"{key}a"]:
            return False
    return True


def workstream_versions(conn: Optional[sqlite3.Connection], workstreams: Iterable[str], *, until_k: int,
                        until_t: int, trail_conn: Optional[sqlite3.Connection] = None) -> dict[str, str]:
    """``{workstream: version}``: ``k<newest non-heartbeat task_events id of its cards>`` plus, given a `trail.db`
    connection, ``.t<newest decisions rowid of the workstream or superseding one of its rows>``; ``k0`` / ``t0`` when
    none. Ids above ``until_k`` / ``until_t`` (a concurrent commit past the returned cursor) are not counted."""
    maxima = workstream_maxima(conn, workstreams, until_k=until_k, until_t=until_t, trail_conn=trail_conn)
    return {n: format_version(k, t) for n, (k, t) in maxima.items()}


def format_version(k: int, t: Optional[int]) -> str:
    return f"k{k}" + (f".t{t}" if t is not None else "")


def workstream_maxima(conn: Optional[sqlite3.Connection], workstreams: Iterable[str], *, until_k: int,
                      until_t: int, trail_conn: Optional[sqlite3.Connection] = None
                      ) -> dict[str, tuple[int, Optional[int]]]:
    """``{workstream: (k, t)}`` behind `workstream_versions` (``t`` ``None`` without a `trail.db` connection)."""
    names = sorted(set(workstreams))
    kmax: dict[str, int] = {}
    if conn is not None and names and has_table(conn, "task_events"):
        rows = chunked_in_query(
            conn,
            f"SELECT t.{KANBAN_WORKSTREAM_COLUMN} AS ws, MAX(e.id) AS k FROM task_events e JOIN tasks t "
            f"ON t.id = e.task_id WHERE e.kind != 'heartbeat' AND e.id <= ? "
            f"AND t.{KANBAN_WORKSTREAM_COLUMN} IN ({{placeholders}}) GROUP BY t.{KANBAN_WORKSTREAM_COLUMN}",
            names, prefix_params=(until_k,),
        )
        kmax = {str(r[0]): int(r[1]) for r in rows}
    tmax: dict[str, int] = {}
    if trail_conn is not None and names and has_table(trail_conn, "decisions"):
        col = trail.workstream_column(trail_conn, "decisions")
        own = (f"SELECT {col} AS ws, MAX(rowid) AS t FROM decisions WHERE rowid <= ? AND {col} IN ({{placeholders}}) "
               f"GROUP BY {col}")
        superseding = (f"SELECT d.{col} AS ws, MAX(c.rowid) AS t FROM decisions c JOIN decisions d "
                       f"ON d.id = c.supersedes_id WHERE c.rowid <= ? AND d.{col} IN ({{placeholders}}) GROUP BY d.{col}")
        for sql in (own, superseding):
            for r in chunked_in_query(trail_conn, sql, names, prefix_params=(until_t,)):
                tmax[str(r[0])] = max(tmax.get(str(r[0]), 0), int(r[1]))
    return {n: (kmax.get(n, 0), tmax.get(n, 0) if trail_conn is not None else None) for n in names}


# --- cursor codec ---------------------------------------------------------------------------------------------


def encode_cursor(mark: Watermark) -> str:
    """Base64url (unpadded) compact JSON ``{"f", "k", "l", "t", "v"}``."""
    body = {"f": dict(mark.f), "k": mark.k, "l": dict(mark.lin), "t": mark.t, "v": CURSOR_VERSION}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("cursor JSON has duplicate keys")
    return dict(pairs)


def _strict_id(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_ID:
        raise ValueError("cursor ids must be non-negative integers")
    return value


def _digest_pairs(value: Any, keys: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict) or sorted(value) != list(keys):
        raise ValueError("cursor digest map has the wrong keys")
    for digest in value.values():
        if not isinstance(digest, str) or not (digest == ABSENT or _DIGEST_RE.fullmatch(digest)):
            raise ValueError("cursor digests must be 16 hex digits or '0'")
    return tuple(sorted(value.items()))


def decode_cursor(text: Any) -> Watermark:
    """Strict inverse of `encode_cursor`: anything that is not exactly a canonical cursor raises ``ValueError``."""
    if not isinstance(text, str) or not 0 < len(text) <= CURSOR_MAX_CHARS or not _CURSOR_RE.fullmatch(text):
        raise ValueError("cursor must be a non-empty base64url string")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (binascii.Error, UnicodeDecodeError, RecursionError, ValueError):
        raise ValueError("cursor is not base64url JSON") from None
    if not isinstance(body, dict) or sorted(body) != ["f", "k", "l", "t", "v"] or type(body["v"]) is not int \
            or body["v"] != CURSOR_VERSION:
        raise ValueError("cursor has the wrong shape or version")
    mark = Watermark(_strict_id(body["k"]), _strict_id(body["t"]), _digest_pairs(body["f"], FINGERPRINT_KEYS),
                     _digest_pairs(body["l"], LINEAGE_KEYS))
    if encode_cursor(mark) != text:
        raise ValueError("cursor is not in canonical form")
    return mark


def status_shares_key(paths: tuple[str, str]) -> tuple[str, str, str]:
    """Memo key of the per-workstream `GET /status` shares (resolved store paths)."""
    return ("status_shares", paths[0], paths[1])


def status_version(mark: Watermark) -> Hashable:
    """The `GET /status` ``counts`` memo version: `kanban.db` / `trail.db` watermark, lineage and registry."""
    return (mark.k, mark.t, mark.lin, mark.fingerprints()["r"])
