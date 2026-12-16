"""Host-wide resource slots shared by every managed hook run, stored in
``<root HERMES_HOME>/plugin-data/factonio/resources.db``: the queue (one ``requests`` row per hook and resource, FIFO by
``id``) and the resources in use (one ``slots`` row per held label). Every writer first deletes the rows of processes
that are gone (`_reap`), so a crashed, cancelled or killed holder frees its slots and its queue place. A claim the host
can't meet right now (unconfigured, over capacity, invalid settings) waits with a message and never blocks the feasible
requests behind it; capacity is re-read on every poll. Commands run outside `run_harness_hooks` never take a slot.

Lowering capacity never takes a slot away: a hook on a removed slot keeps it, and no new slot is handed out while as
many slots are held as the resource now has (`_try_take`). The owner may instead stop the hooks on removed slots
(`stop_outside`): each holder's watcher then ends its own hook's processes, found by the hold id in their environment
(`HOLD_ENV`), and the runner puts the hook back in the queue at its old place (`Held.requeue`) to run it again. A wait that can never end because the holds form a cycle, for example a hook whose command runs another
managed hook that needs the slot it holds, is detected (`deadlock_victim`) and the newest waiter in the cycle gives up
with `ResourceDeadlock`.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from ...config.config import PLUGIN_ID, get_root_hermes_home_path, resolve_host_resources
from ...foundation.sqlite_store import ensure_schema, immediate, open_ro, open_rw, table_columns

DB_NAME = "resources.db"
RESOURCE_ENV_PREFIX = "FACTONIO_RESOURCE_"
# Comma-separated hold ids of every managed hook a process runs inside, outermost first: how a nested hold finds the
# holds it runs within, and how a stop finds a hook's processes.
HOLD_ENV = "FACTONIO_HOLD_IDS"
POLL_INTERVAL_S = 0.5
STOP_GRACE_S = 5.0
# Polls in a row that must find the same cycle before its victim gives up, so a hold mid-release is never blamed.
DEADLOCK_CONFIRM_POLLS = 2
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
    queued_at REAL NOT NULL, acquired_at REAL, hold TEXT NOT NULL DEFAULT '', within TEXT NOT NULL DEFAULT '',
    stop TEXT);
CREATE INDEX IF NOT EXISTS requests_by_resource ON requests (resource, id);
CREATE TABLE IF NOT EXISTS slots (
    resource TEXT NOT NULL, label TEXT NOT NULL, request_id INTEGER NOT NULL, PRIMARY KEY (resource, label));
"""


class ResourceDeadlock(RuntimeError):
    """The hook's wait could never end: it closes a cycle of holds, and it gave up so the others can run."""


class Held(dict[str, tuple[str, ...]]):
    """``{name: labels}`` held by one `hold_resources`, plus its hold id, the holds it runs within (``chain``) and the
    owner's stop reason once one arrives. `requeue` gives the slots back and waits for them again."""

    def __init__(self, hold_id: str, chain: tuple[str, ...]) -> None:
        super().__init__()
        self.hold_id = hold_id
        self.chain = chain
        self.stopped: Optional[str] = None
        self._requeue: Optional[Callable[[], None]] = None

    def requeue(self) -> None:
        """After an owner stop: release every slot, keep each request's place in its queue (its id), and block until
        the slots are held again; ``stopped`` is cleared."""
        if self._requeue is None:
            raise RuntimeError("requeue outside hold_resources")
        self._requeue()


def resources_db_path() -> Path:
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / DB_NAME


def resource_env(held: Mapping[str, tuple[str, ...]]) -> dict[str, str]:
    env = {RESOURCE_ENV_PREFIX + name.upper(): ",".join(labels) for name, labels in held.items()}
    if isinstance(held, Held):
        env[HOLD_ENV] = ",".join((*held.chain, held.hold_id))
    return env


def _chain_from_env() -> tuple[str, ...]:
    return tuple(h for h in os.environ.get(HOLD_ENV, "").split(",") if h)


def _slots_word(n: int) -> str:
    return f"{n} slot" if n == 1 else f"{n} slots"


def wait_message(name: str, needed: int, labels: Optional[tuple[str, ...]], config_ok: bool, ahead: int,
                 free: int, retiring: int = 0) -> str:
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
    if retiring:
        return prefix + f"{retiring} removed {'slot is' if retiring == 1 else 'slots are'} still in use; it frees up as those hooks end"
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
    """Writable connection to a private (``0600``) store whose schema is set up once per process under the shared guard."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
    conn = open_rw(path, busy_ms=BUSY_TIMEOUT_MS)
    try:
        ensure_schema(conn, path, SCHEMA_SQL, ready=_INITIALIZED, thread_lock=_INIT_LOCK,
                      deadline=time.monotonic() + BUSY_TIMEOUT_MS / 1000, on_timeout=sqlite3.OperationalError)
        _upgrade(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _upgrade(conn: sqlite3.Connection) -> None:
    """Rebuild a store from before hold ids. Its rows only describe running processes, so nothing durable is lost."""
    if "hold" in table_columns(conn, "requests"):
        return
    with immediate(conn):
        if "hold" not in table_columns(conn, "requests"):
            conn.execute("DROP TABLE IF EXISTS slots")
            conn.execute("DROP TABLE IF EXISTS requests")
            for statement in filter(str.strip, SCHEMA_SQL.split(";")):
                conn.execute(statement)


def _delete_requests(conn: sqlite3.Connection, ids: list[int]) -> None:
    conn.executemany("DELETE FROM slots WHERE request_id = ?", [(i,) for i in ids])
    conn.executemany("DELETE FROM requests WHERE id = ?", [(i,) for i in ids])


def _reap(conn: sqlite3.Connection) -> None:
    _delete_requests(conn, [r["id"] for r in conn.execute("SELECT id, pid, proc_token FROM requests").fetchall()
                            if not _alive(r["pid"], r["proc_token"])])


def _enqueue(conn: sqlite3.Connection, name: str, needed: int, holder: Mapping[str, Any], held: Held) -> int:
    pid = os.getpid()
    card = (os.environ.get("HERMES_KANBAN_TASK") or "").strip() or None
    with immediate(conn):
        cur = conn.execute(
            "INSERT INTO requests (resource, needed, pid, proc_token, card_id, hook, repo, queued_at, hold, within) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, needed, pid, process_token(pid), card, str(holder["hook"]), str(holder["repo"]), time.time(),
             held.hold_id, ",".join(held.chain)))
        return int(cur.lastrowid or 0)


class _Attempt:
    """One poll's outcome: the labels taken, or why not, and the cycle this request would close, if any."""

    def __init__(self, held: Optional[tuple[str, ...]] = None, ahead: int = 0, free: int = 0, retiring: int = 0,
                 deadlock: Optional[str] = None) -> None:
        self.held, self.ahead, self.free, self.retiring, self.deadlock = held, ahead, free, retiring, deadlock


def _try_take(conn: sqlite3.Connection, request_id: int, name: str, needed: int, capacities: Optional[Capacities]
              ) -> _Attempt:
    """The slots when this request heads its resource's queue and enough are free, else why it waits. Only a request
    that fits the current capacity holds a queue place, so an unmeetable claim never blocks the requests behind it.
    A slot is free only while fewer slots are held than the resource has, counting holds on removed slots."""
    labels = None if capacities is None else capacities.get(name)
    with immediate(conn):
        _reap(conn)
        if labels is None or needed > len(labels):
            return _Attempt()
        ahead = conn.execute("SELECT COUNT(*) FROM requests WHERE resource = ? AND acquired_at IS NULL AND id < ? "
                             "AND needed <= ?", (name, request_id, len(labels))).fetchone()[0]
        taken = {r["label"] for r in conn.execute("SELECT label FROM slots WHERE resource = ?", (name,))}
        free = [label for label in labels if label not in taken][:max(0, len(labels) - len(taken))]
        if ahead or len(free) < needed:
            rows = [dict(r) for r in conn.execute(_ROWS_SQL)]
            victim = deadlock_victim(rows, capacities or {})
            return _Attempt(None, int(ahead), len(free), len(taken - set(labels)),
                            victim[1] if victim is not None and victim[0] == request_id else None)
        conn.executemany("INSERT INTO slots (resource, label, request_id) VALUES (?, ?, ?)",
                         [(name, label, request_id) for label in free[:needed]])
        conn.execute("UPDATE requests SET acquired_at = ? WHERE id = ?", (time.time(), request_id))
        return _Attempt(tuple(free[:needed]))


_ROWS_SQL = "SELECT r.*, s.label FROM requests r LEFT JOIN slots s ON s.request_id = r.id ORDER BY r.id, s.label"


class _Group:
    """One `hold_resources` call in the deadlock model: what it holds, what it waits for, which holds it runs inside."""

    def __init__(self, row: Mapping[str, Any]) -> None:
        self.held: Counter[str] = Counter()
        self.wait: Optional[Mapping[str, Any]] = None
        self.within = frozenset(h for h in str(row["within"] or "").split(",") if h)
        self.hook, self.repo, self.first = row["hook"], row["repo"], int(row["id"])


def _groups(rows: list[dict[str, Any]]) -> dict[str, _Group]:
    groups: dict[str, _Group] = {}
    for r in rows:
        g = groups.setdefault(r["hold"] or f"request:{r['id']}", _Group(r))
        if r["acquired_at"] is None:
            g.wait = r
        elif r["label"] is not None:
            g.held[r["resource"]] += 1
    return groups


def _could_take(key: str, groups: Mapping[str, _Group], done: set[str], held: Counter[str],
                capacities: Capacities) -> bool:
    wait = groups[key].wait
    if wait is None:
        return True
    labels = capacities.get(wait["resource"])
    if labels is None or wait["needed"] > len(labels):
        return True  # the owner unblocks it by raising capacity: a wait, not a cycle
    ahead = any(k not in done and g.wait is not None and g.wait["resource"] == wait["resource"]
                and g.wait["id"] < wait["id"] and g.wait["needed"] <= len(labels) for k, g in groups.items())
    return not ahead and len(labels) - held[wait["resource"]] >= wait["needed"]


def _stuck(groups: Mapping[str, _Group], capacities: Capacities) -> set[str]:
    """Holds that can never finish, replaying the queue as if every hold that can finish did: a hold finishes once
    its wait can be met and every hold running inside its hook has finished."""
    held: Counter[str] = sum((g.held for g in groups.values()), Counter())
    done: set[str] = set()
    progress = True
    while progress:
        progress = False
        for key, g in groups.items():
            if key in done or any(key in o.within and k not in done for k, o in groups.items()):
                continue
            if _could_take(key, groups, done, held, capacities):
                done.add(key)
                held.subtract(g.held)
                progress = True
    return set(groups) - done


def deadlock_victim(rows: list[dict[str, Any]], capacities: Capacities) -> Optional[tuple[int, str]]:
    """``(request id, message)`` of the newest waiting request whose giving up breaks a cycle of holds, or ``None``
    when every hold can still finish. ``rows`` are the live `_ROWS_SQL` rows."""
    groups = _groups(rows)
    stuck = _stuck(groups, capacities)
    waiting = sorted(((g.wait["id"], k) for k, g in groups.items() if k in stuck and g.wait is not None), reverse=True)
    for request_id, key in waiting:
        if len(_stuck({k: g for k, g in groups.items() if k != key}, capacities)) < len(stuck) - 1:
            return request_id, _cycle_message(groups, stuck)
    return None


def _cycle_message(groups: Mapping[str, _Group], stuck: set[str]) -> str:
    def part(g: _Group) -> str:
        holds = ", ".join(sorted(g.held)) or "nothing"
        waits = f" and waits for {g.wait['resource']}" if g.wait is not None else " and runs a hook that waits"
        return f"{g.hook} ({g.repo}) holds {holds}{waits}"
    return ("Shared resources would deadlock: " + "; ".join(part(groups[k]) for k in sorted(stuck, key=lambda k: groups[k].first))
            + ". This hook gave up so the others can run.")


def _wait_for(conn: sqlite3.Connection, request_id: int, name: str, needed: int, capacities_fn: CapacityFn,
              on_wait: Optional[WaitCallback]) -> tuple[str, ...]:
    last: Optional[str] = None
    cycles = 0
    while True:
        try:
            capacities: Optional[Capacities] = capacities_fn()
        except ValueError:
            capacities = None
        labels = None if capacities is None else capacities.get(name)
        attempt = _try_take(conn, request_id, name, needed, capacities)
        if attempt.held is not None:
            return attempt.held
        cycles = cycles + 1 if attempt.deadlock is not None else 0
        if attempt.deadlock is not None and cycles >= DEADLOCK_CONFIRM_POLLS:
            raise ResourceDeadlock(attempt.deadlock)
        message = wait_message(name, needed, labels, capacities is not None, attempt.ahead, attempt.free,
                               attempt.retiring)
        if message != last and on_wait is not None:
            on_wait({"resource": name, "needed": needed, "message": message})
        last = message
        time.sleep(POLL_INTERVAL_S)


@contextlib.contextmanager
def hold_resources(claims: Mapping[str, int], holder: Mapping[str, Any], on_wait: Optional[WaitCallback] = None, *,
                   capacities_fn: CapacityFn = resolve_host_resources) -> Iterator[Held]:
    """Hold every ``claims`` slot (FIFO per resource, resources in sorted order) until exit: ``{name: labels}``.
    Blocks while a claim can't be met, calling ``on_wait`` with each new reason; never raises for capacity."""
    held = Held(uuid.uuid4().hex, _chain_from_env())
    ordered = sorted(claims.items())
    with closing(_connect(resources_db_path())) as conn:
        ids: list[int] = []
        watch: list[_StopWatch] = []

        def requeue() -> None:
            watch.pop().close()
            with immediate(conn):
                conn.executemany("DELETE FROM slots WHERE request_id = ?", [(i,) for i in ids])
                conn.executemany("UPDATE requests SET acquired_at = NULL, stop = NULL WHERE id = ?", [(i,) for i in ids])
            held.clear()
            held.stopped = None
            for (name, needed), request_id in zip(ordered, ids, strict=True):
                held[name] = _wait_for(conn, request_id, name, needed, capacities_fn, on_wait)
            watch.append(_StopWatch(held))

        try:
            for name, needed in ordered:
                ids.append(_enqueue(conn, name, needed, holder, held))
                held[name] = _wait_for(conn, ids[-1], name, needed, capacities_fn, on_wait)
            held._requeue = requeue
            watch.append(_StopWatch(held))
            yield held
        finally:
            for w in watch:
                w.close()
            held._requeue = None
            with immediate(conn):
                _delete_requests(conn, ids)


def _marked_pids(hold_id: str) -> list[int]:
    """Processes of this user whose environment names ``hold_id`` in `HOLD_ENV`: the hook's command and everything it
    started. Empty without ``/proc``."""
    out: list[int] = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            environ = (entry / "environ").read_bytes()
        except OSError:
            continue
        for var in environ.split(b"\0"):
            if var.startswith(HOLD_ENV.encode() + b"=") and hold_id.encode() in var.split(b"=", 1)[1].split(b","):
                out.append(int(entry.name))
                break
    return [pid for pid in out if pid != os.getpid()]


def _end_hook_processes(hold_id: str, done: threading.Event) -> None:
    """Until the hook's run returns (``done``): SIGTERM its processes, and SIGKILL them once `STOP_GRACE_S` has passed.
    It keeps looking because a process the hook starts after the stop arrived must end too."""
    deadline = time.monotonic() + STOP_GRACE_S
    while not done.is_set():
        sig = signal.SIGTERM if time.monotonic() < deadline else signal.SIGKILL
        for pid in _marked_pids(hold_id):
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        done.wait(0.2)


class _StopWatch:
    """While the hook runs, poll for the owner's stop (`stop_outside`); on one, record why and end the hook's
    processes. The holder ends only its own hook, never another process."""

    def __init__(self, held: Held) -> None:
        self._held = held
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="factonio-resource-stop", daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        path = resources_db_path()
        while not self._done.wait(POLL_INTERVAL_S):
            try:
                with closing(open_ro(path, timeout_s=BUSY_TIMEOUT_MS / 1000)) as conn:
                    row = conn.execute("SELECT stop FROM requests WHERE hold = ? AND stop IS NOT NULL LIMIT 1",
                                       (self._held.hold_id,)).fetchone()
            except sqlite3.Error:
                continue  # a locked or briefly missing store: the next poll reads it
            if row is not None:
                self._held.stopped = str(row["stop"])
                _end_hook_processes(self._held.hold_id, self._done)
                return

    def close(self) -> None:
        self._done.set()
        self._thread.join(POLL_INTERVAL_S + BUSY_TIMEOUT_MS / 1000 + 1)


def stop_outside(capacities: Capacities, reason: str) -> int:
    """Ask every live hook holding a slot outside ``capacities`` (a removed slot, or a removed resource) to stop with
    ``reason``; its holder ends it (`_stop_watcher`). Returns how many hooks were asked."""
    path = resources_db_path()
    if not path.is_file():
        return 0
    with closing(_connect(path)) as conn, immediate(conn):
        _reap(conn)
        holds = {r["hold"] for r in conn.execute(
            "SELECT r.hold, s.resource, s.label FROM slots s JOIN requests r ON r.id = s.request_id").fetchall()
            if r["label"] not in capacities.get(r["resource"], ())}
        conn.executemany("UPDATE requests SET stop = ? WHERE hold = ? AND stop IS NULL", [(reason, h) for h in holds])
        return len(holds)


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
            "retiring": sorted({r["label"] for r in mine if r["label"] is not None and r["label"] not in labels}),
            "held": [{"label": r["label"], "hook": r["hook"], "repo": r["repo"], "card_id": r["card_id"],
                      "since": r["acquired_at"]} for r in mine if r["label"] is not None],
            "queued": [{"hook": r["hook"], "repo": r["repo"], "card_id": r["card_id"], "needed": r["needed"],
                        "since": r["queued_at"]} for r in mine if r["acquired_at"] is None],
        }
    return out


def waiting_card_ids() -> frozenset[str]:
    """Kanban Card ids whose worker is queued for a slot right now (read-only, live processes only)."""
    return frozenset(r["card_id"] for r in _live_rows() if r["acquired_at"] is None and r["card_id"])
