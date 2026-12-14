"""Host-wide resource slots shared by every managed hook run, stored in
``<root HERMES_HOME>/plugin-data/factonio/resources.db``: the queue (one ``requests`` row per hook and resource, FIFO by
``id``) and the resources in use (one ``slots`` row per held label). Every writer first deletes the rows of processes
that are gone (`_reap`), so a crashed, cancelled or killed holder frees its slots and its queue place. A claim the host
can't meet right now (unconfigured, over capacity, invalid settings) waits with a message and never blocks the feasible
requests behind it; capacity is re-read on every poll. Commands run outside `run_harness_hooks` never take a slot.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from ...config.config import PLUGIN_ID, get_root_hermes_home_path, resolve_host_resources
from ...foundation.sqlite_store import immediate, init_guard, open_ro

DB_NAME = "resources.db"
RESOURCE_ENV_PREFIX = "FACTONIO_RESOURCE_"
POLL_INTERVAL_S = 0.5
BUSY_TIMEOUT_MS = 10_000
Capacities = dict[str, tuple[str, ...]]
CapacityFn = Callable[[], Capacities]
WaitCallback = Callable[[dict[str, Any]], None]
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, resource TEXT NOT NULL, needed INTEGER NOT NULL CHECK (needed >= 1),
    pid INTEGER NOT NULL, proc_token TEXT, card_id TEXT, hook TEXT NOT NULL, repo TEXT NOT NULL,
    queued_at REAL NOT NULL, acquired_at REAL);
CREATE INDEX IF NOT EXISTS requests_by_resource ON requests (resource, id);
CREATE TABLE IF NOT EXISTS slots (
    resource TEXT NOT NULL, label TEXT NOT NULL, request_id INTEGER NOT NULL, PRIMARY KEY (resource, label));
"""


def resources_db_path() -> Path:
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / DB_NAME


def resource_env(held: Mapping[str, tuple[str, ...]]) -> dict[str, str]:
    return {RESOURCE_ENV_PREFIX + name.upper(): ",".join(labels) for name, labels in held.items()}


def _slots_word(n: int) -> str:
    return f"{n} slot" if n == 1 else f"{n} slots"


def wait_message(name: str, needed: int, labels: Optional[tuple[str, ...]], config_ok: bool, ahead: int,
                 free: int) -> str:
    """Why a hook is not running yet and, for a claim the host can't meet, which setting the owner changes."""
    prefix = f"Waiting for {name} resource: "
    if not config_ok:
        return prefix + "this host's settings.resources is invalid; fix the root config.yaml"
    if labels is None:
        return prefix + f"this host doesn't configure it; add settings.resources.{name}"
    if needed > len(labels):
        return prefix + f"needs {_slots_word(needed)} but this host has {len(labels)}; raise settings.resources.{name}"
    if ahead:
        return prefix + f"{ahead} ahead in the queue"
    if free == 0:
        return prefix + f"all {_slots_word(len(labels))} in use"
    return prefix + f"{free} of {_slots_word(len(labels))} free, needs {needed}"


def process_token(pid: int) -> Optional[str]:
    """``pid``'s kernel start time (``/proc/<pid>/stat`` field 22), so a reused pid never inherits a slot; ``None``
    without ``/proc`` or for a gone pid."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    fields = stat.rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 else None


def _alive(pid: int, token: Optional[str]) -> bool:
    if token is not None:
        return process_token(pid) == token
    # Without /proc only the pid is known. Kept local rather than importing `metrics.card_activity.is_pid_alive`:
    # that import makes this module less stable than `harness.runtime`, which the SDP ratchet forbids.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # unknowable counts as alive: never steal a live holder's slot
    return True


def _connect(path: Path) -> sqlite3.Connection:
    """Writable connection; the WAL switch and schema run once per process and file, under `init_guard`. An empty
    file (just created, or deleted and recreated while this process runs) is set up again."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
    conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        key = str(path.resolve())
        if key not in _INITIALIZED or path.stat().st_size == 0:
            with init_guard(path, _INIT_LOCK, time.monotonic() + BUSY_TIMEOUT_MS / 1000, sqlite3.OperationalError):
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA_SQL)
            _INITIALIZED.add(key)
    except (OSError, sqlite3.Error):
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def _delete_requests(conn: sqlite3.Connection, ids: list[int]) -> None:
    conn.executemany("DELETE FROM slots WHERE request_id = ?", [(i,) for i in ids])
    conn.executemany("DELETE FROM requests WHERE id = ?", [(i,) for i in ids])


def _reap(conn: sqlite3.Connection) -> None:
    _delete_requests(conn, [r["id"] for r in conn.execute("SELECT id, pid, proc_token FROM requests").fetchall()
                            if not _alive(r["pid"], r["proc_token"])])


def _enqueue(conn: sqlite3.Connection, name: str, needed: int, holder: Mapping[str, Any]) -> int:
    pid = os.getpid()
    card = (os.environ.get("HERMES_KANBAN_TASK") or "").strip() or None
    with immediate(conn):
        cur = conn.execute(
            "INSERT INTO requests (resource, needed, pid, proc_token, card_id, hook, repo, queued_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (name, needed, pid, process_token(pid), card, str(holder["hook"]), str(holder["repo"]), time.time()))
        return int(cur.lastrowid or 0)


def _try_take(conn: sqlite3.Connection, request_id: int, name: str, needed: int,
              labels: Optional[tuple[str, ...]]) -> tuple[Optional[tuple[str, ...]], int, int]:
    """``(labels now held, 0, 0)`` when this request heads its resource's queue and enough slots are free, else
    ``(None, feasible requests ahead, free slots)``. Only a request that fits the current capacity holds a queue
    place, so an unmeetable claim never blocks the requests behind it."""
    with immediate(conn):
        _reap(conn)
        if labels is None or needed > len(labels):
            return None, 0, 0
        ahead = conn.execute("SELECT COUNT(*) FROM requests WHERE resource = ? AND acquired_at IS NULL AND id < ? "
                             "AND needed <= ?", (name, request_id, len(labels))).fetchone()[0]
        taken = {r["label"] for r in conn.execute("SELECT label FROM slots WHERE resource = ?", (name,))}
        free = [label for label in labels if label not in taken]
        if ahead or len(free) < needed:
            return None, int(ahead), len(free)
        conn.executemany("INSERT INTO slots (resource, label, request_id) VALUES (?, ?, ?)",
                         [(name, label, request_id) for label in free[:needed]])
        conn.execute("UPDATE requests SET acquired_at = ? WHERE id = ?", (time.time(), request_id))
        return tuple(free[:needed]), 0, 0


def _wait_for(conn: sqlite3.Connection, request_id: int, name: str, needed: int, capacities_fn: CapacityFn,
              on_wait: Optional[WaitCallback]) -> tuple[str, ...]:
    last: Optional[str] = None
    while True:
        try:
            labels, config_ok = capacities_fn().get(name), True
        except ValueError:
            labels, config_ok = None, False
        held, ahead, free = _try_take(conn, request_id, name, needed, labels)
        if held is not None:
            return held
        message = wait_message(name, needed, labels, config_ok, ahead, free)
        if message != last and on_wait is not None:
            on_wait({"resource": name, "needed": needed, "message": message})
        last = message
        time.sleep(POLL_INTERVAL_S)


@contextlib.contextmanager
def hold_resources(claims: Mapping[str, int], holder: Mapping[str, Any], on_wait: Optional[WaitCallback] = None, *,
                   capacities_fn: CapacityFn = resolve_host_resources) -> Iterator[Capacities]:
    """Hold every ``claims`` slot (FIFO per resource, resources in sorted order) until exit: ``{name: labels}``.
    Blocks while a claim can't be met, calling ``on_wait`` with each new reason; never raises for capacity."""
    with closing(_connect(resources_db_path())) as conn:
        ids: list[int] = []
        try:
            held: Capacities = {}
            for name, needed in sorted(claims.items()):
                ids.append(_enqueue(conn, name, needed, holder))
                held[name] = _wait_for(conn, ids[-1], name, needed, capacities_fn, on_wait)
            yield held
        finally:
            with immediate(conn):
                _delete_requests(conn, ids)


def _live_rows() -> list[sqlite3.Row]:
    path = resources_db_path()
    if not path.is_file():
        return []
    with closing(open_ro(path, timeout_s=BUSY_TIMEOUT_MS / 1000)) as conn:
        rows = conn.execute("SELECT r.*, s.label FROM requests r LEFT JOIN slots s ON s.request_id = r.id "
                            "ORDER BY r.id, s.label").fetchall()
    return [r for r in rows if _alive(r["pid"], r["proc_token"])]


def resource_status(capacities: Mapping[str, tuple[str, ...]]) -> dict[str, Any]:
    """Read-only view per configured resource: ``{capacity, labels, held: [...], queued: [...]}`` (dead rows hidden)."""
    rows = _live_rows()
    out: dict[str, Any] = {}
    for name, labels in sorted(capacities.items()):
        mine = [r for r in rows if r["resource"] == name]
        out[name] = {
            "capacity": len(labels), "labels": list(labels),
            "held": [{"label": r["label"], "hook": r["hook"], "repo": r["repo"], "card_id": r["card_id"],
                      "since": r["acquired_at"]} for r in mine if r["label"] is not None],
            "queued": [{"hook": r["hook"], "repo": r["repo"], "card_id": r["card_id"], "needed": r["needed"],
                        "since": r["queued_at"]} for r in mine if r["acquired_at"] is None],
        }
    return out


def waiting_card_ids() -> frozenset[str]:
    """Kanban Card ids whose worker is queued for a slot right now (read-only, live processes only)."""
    return frozenset(r["card_id"] for r in _live_rows() if r["acquired_at"] is None and r["card_id"])
