"""Foundation-layer read-only access to Hermes's `kanban.db` (stdlib + `vocabulary`; Hermes imports stay lazy).

`resolve_kanban_db_path` and `open_kanban_ro` are the only way Factonio locates and opens the
board: the connection is always ``mode=ro`` on a ``file:`` URI built by ``Path.as_uri()``, so
paths containing ``?`` or ``#`` can never be misparsed as URI query/fragment parts.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sqlite3
import stat
import threading
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from collections.abc import Mapping
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence, Union

from .kanban_subscribe import auto_subscribe_task as auto_subscribe_task  # re-export for callers
from .kanban_subscribe import resolve_calling_session_id as resolve_calling_session_id  # re-export for callers
from .vocabulary import INACTIVE_CARD_STATUSES as INACTIVE_CARD_STATUSES  # re-export for callers
from .vocabulary import (
    PAUSE_HOLD_KEY_PREFIX,
    REASONING_EFFORT_LEVELS,
    WORKER_PROFILE,
    StateUnknown,
    canonical_or_legacy,
    contains_holdout_reference,
)

PathLike = Union[str, Path]
# Hermes Agent's external `kanban.db` contract: its `tasks` column (and `create_task` kwarg / `HERMES_TENANT` env var)
# is still spelled `tenant`. Factonio names it Workstream everywhere else; only this module translates.
KANBAN_WORKSTREAM_COLUMN = "tenant"
WORKSTREAM_SELECT = f"{KANBAN_WORKSTREAM_COLUMN} AS workstream"
DEFAULT_CHUNK_SIZE = 500  # well under SQLite's historical 999 SQLITE_MAX_VARIABLE_NUMBER


def sqlite_idle(path: Path) -> bool:
    """Neither ``-wal`` nor ``-shm`` sits next to the resolved SQLite ``path`` (idle and fully checkpointed): only then
    may a reader open it ``immutable=1``, which takes no lock and never creates either sidecar, so its caller must fail
    closed when the file changes under the read."""
    real = path.resolve()
    return not any(os.path.lexists(f"{real}{suffix}") for suffix in ("-wal", "-shm"))


class StoreChangedError(sqlite3.OperationalError):
    """An idle store read ``immutable=1`` changed before its reads finished: the result may mix revisions (retry)."""


def _file_token(path: Path) -> Optional[tuple[int, int, int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


@contextmanager
def guarded_ro(path: Path, opener: Callable[[Path, bool], Optional[sqlite3.Connection]]
               ) -> Iterator[Optional[sqlite3.Connection]]:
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


def get_hermes_home_path() -> Path:
    """Resolve the active HERMES_HOME path via Hermes core."""
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home())


def get_root_hermes_home_path() -> Path:
    """Resolve the root (default) HERMES_HOME even when running inside a named profile."""
    active = get_hermes_home_path()
    if active.parent.name == "profiles":
        return active.parent.parent
    return active


def current_board() -> str:
    """Hermes's current board slug (``get_current_board``), else its documented ``default`` board."""
    try:
        from hermes_cli.kanban_db import get_current_board

        return str(get_current_board())
    except Exception:  # Hermes absent or older
        return "default"


def resolve_kanban_db_path(board: Optional[str] = None) -> Path:
    """Hermes's active `kanban.db`: Hermes ``kanban_db_path(board=)`` (which honors ``HERMES_KANBAN_DB``
    and boards), else ``HERMES_KANBAN_DB``, else ``<root HERMES_HOME>/kanban.db``."""
    try:
        from hermes_cli.kanban_db import kanban_db_path

        return Path(kanban_db_path(board=board))
    except Exception:
        pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
        if pinned:
            return Path(pinned)
        return get_root_hermes_home_path() / "kanban.db"


def open_kanban_ro(db_path: PathLike, *, timeout: float = 3.0, strict: bool = False,
                   immutable: bool = False) -> Optional[sqlite3.Connection]:
    """Read-only ``sqlite3.Row`` connection, or ``None`` when the database is absent.

    Lenient (default): anything that is not a regular file reads as absent. ``strict=True`` treats only
    a genuinely missing path as absent and raises ``sqlite3.OperationalError`` for an unstattable path,
    a dangling symlink, a non-regular file, or an open failure, so callers can fail closed.
    ``immutable`` adds ``immutable=1`` (see `sqlite_idle`).
    """
    path = Path(db_path)
    if strict:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise sqlite3.OperationalError(f"cannot stat {path}: {exc}") from None
        try:
            st = os.stat(path)
        except OSError as exc:
            raise sqlite3.OperationalError(f"cannot stat {path}: {exc}") from None
        if not stat.S_ISREG(st.st_mode):
            raise sqlite3.OperationalError(f"{path} is not a regular file")
    elif not path.is_file():
        return None
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(f"{uri}&immutable=1" if immutable else uri, uri=True, timeout=timeout)
    except sqlite3.Error as exc:
        if strict:
            raise sqlite3.OperationalError(f"cannot open {path}: {exc}") from None
        raise
    conn.row_factory = sqlite3.Row
    return conn


def read_task_row(db_path: PathLike, card_id: str, columns: str) -> Optional[dict[str, Any]]:
    """``columns`` (a trusted SELECT list) of one ``tasks`` row, read-only and strict (`open_kanban_ro`); ``None``
    when the database file or the row is absent."""
    conn = open_kanban_ro(db_path, strict=True)
    if conn is None:
        return None
    with closing(conn):
        row = conn.execute(f"SELECT {columns} FROM tasks WHERE id = ?", (card_id,)).fetchone()
    return dict(row) if row is not None else None


def chunked_in_query(
    conn: sqlite3.Connection,
    sql_template: str,
    ids: Iterable[Any],
    *,
    prefix_params: Sequence[Any] = (),
    suffix_params: Sequence[Any] = (),
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[Any]:
    """Run ``sql_template`` (with one ``{placeholders}`` slot) per chunk of ``ids`` and concatenate rows.

    Bound parameters are ``prefix_params + chunk + suffix_params``. Rows for one id never straddle
    chunks, so per-id ``ORDER BY`` ordering inside the template is preserved.
    """
    values = list(ids)
    if chunk_size < 1:
        raise ValueError(f"chunk_size must be >= 1; got {chunk_size!r}")
    rows: list[Any] = []
    for start in range(0, len(values), chunk_size):
        chunk = values[start:start + chunk_size]
        sql = sql_template.format(placeholders=",".join("?" for _ in chunk))
        rows.extend(conn.execute(sql, [*prefix_params, *chunk, *suffix_params]).fetchall())
    return rows


@contextmanager
def read_snapshot(conn: Optional[sqlite3.Connection]) -> Iterator[None]:
    """Hold one deferred read transaction on ``conn`` so every read inside sees one committed WAL revision.

    Always rolled back on exit (reads only); a ``None`` connection or one already inside a transaction is a no-op.
    """
    if conn is None or conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def table_columns(conn: sqlite3.Connection, table: str, *, strict: bool = False) -> set[str]:
    """Column names of ``table`` (empty when it does not exist). An unreadable or corrupt database also reads as
    empty, unless ``strict`` propagates its `sqlite3.Error` (callers that must fail closed)."""
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        if strict:
            raise
        return set()


def select_list(wanted: tuple[str, ...], available: set[str]) -> str:
    """``wanted`` columns of ``available`` (``NULL AS <c>`` when absent); ``workstream`` reads Hermes's `tasks.tenant`."""
    return ", ".join(_select_column(c, available) for c in wanted)


def _select_column(name: str, available: set[str]) -> str:
    if name == "workstream" and "workstream" not in available:
        return WORKSTREAM_SELECT if KANBAN_WORKSTREAM_COLUMN in available else "NULL AS workstream"
    return name if name in available else f"NULL AS {name}"


def resolve_env_workstream() -> Optional[str]:
    """The worker's Workstream from Hermes's ``HERMES_TENANT`` env var (the only reader), else ``None``."""
    return os.environ.get("HERMES_TENANT") or None


def normalize_reasoning_effort(value: object) -> Optional[str]:
    """Strict ``reasoning_effort``: ``None``/blank -> ``None`` (unset); a level string -> its ``.strip().lower()``.

    Anything else (unknown strings, bools, numbers, lists, mappings) raises ``ValueError`` naming the accepted levels;
    the offending value is never echoed.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"reasoning_effort must be a string (got {type(value).__name__}); "
                         f"accepted levels: {', '.join(REASONING_EFFORT_LEVELS)}")
    level = value.strip().lower()
    if not level:
        return None
    if level not in REASONING_EFFORT_LEVELS:
        raise ValueError(f"reasoning_effort is not a known level; accepted levels: {', '.join(REASONING_EFFORT_LEVELS)}")
    return level


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # uninspectable callable: support is unprovable, so fail closed
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def require_reasoning_effort_support(efforts: Iterable[Any]) -> None:
    """Raise ``ValueError`` (before any Card exists) when an effort is set but Hermes's ``create_task`` cannot take it.

    Multi-Card spawns call this up front so an old Hermes never leaves a partial set of Cards behind.
    """
    if all(normalize_reasoning_effort(effort) is None for effort in efforts):
        return
    from hermes_cli import kanban_db as kb

    if not _accepts_kwarg(kb.create_task, "reasoning_effort"):
        raise ValueError(
            "the installed Hermes kanban_db.create_task does not accept reasoning_effort; "
            "upgrade Hermes or unset reasoning_effort"
        )


class CardCreationRefused(ValueError):
    """`create_workstream_task` refused before any Card exists: no `kanban_spawn_lock` held for the board, or the
    Workstream is paused. An unknown state is `CardStateUnknown` instead."""


class CardStateUnknown(StateUnknown):
    """``state_unknown`` refusing a Card: the board, the Decision Trail or the Workstream's history cannot be
    established. Nothing was created or decided. Like every `StateUnknown`, it is not a ``ValueError``."""


class BoardUnavailable(CardStateUnknown):
    """``state_unknown``: `kanban.db` is missing or not a regular file."""


class WorkstreamOnOtherBoard(CardCreationRefused):
    """``other_board``: the Workstream's Cards live on the board its start or pause entry recorded (owner decision
    d_26a3bed82418), and this is another board; the error names both. Nothing was created or decided."""

    blocked_by = "other_board"

    def __init__(self, workstream: str, recorded: str, here: Optional[str], action: str = "creating a Card") -> None:
        super().__init__(f"Workstream {workstream!r} lives on board {recorded}, which its start or pause entry "
                         f"recorded: {action} on board {here or '?'} is refused; use board {recorded}.")
        self.workstream: Optional[str] = workstream
        self.recorded, self.here = recorded, here


# ``(conn, workstream, resume_of, card {title, skills, body, parents}) -> refusal or None``: the pause gate, installed
# once by the package (`register_card_gate`; Foundation cannot import the Trail it reads). It raises `StateUnknown`
# when the state cannot be established, and `WorkstreamOnOtherBoard` on a board the Workstream does not live on.
CardGate = Callable[[Any, str, Optional[str], Mapping[str, Any]], Optional[str]]
_CARD_GATE: list[CardGate] = []
# ``(conn, workstream)``: records, before the Card's board transaction commits, the board of a Workstream whose
# Trail names none yet (`register_card_gate`), so the gate reads the board the Workstream's first Card is on.
CardOrigin = Callable[[Any, str], None]
_CARD_ORIGIN: list[CardOrigin] = []
_SPAWN_LOCKS = threading.local()
_OPEN_BOARDS = threading.local()
_CREATED = threading.local()  # Cards this thread created under its current `kanban_spawn_lock` holds
_OWNER_ACTIONS = threading.local()  # ``(workstream, pause decision id)`` of each owner pause / resume this thread runs


def register_card_gate(gate: CardGate, origin: CardOrigin) -> None:
    """Install the pause gate every `create_workstream_task` consults and the recorder of a Workstream's board it
    runs inside the Card's transaction; a re-registration replaces both."""
    _CARD_GATE[:] = [gate]
    _CARD_ORIGIN[:] = [origin]


# ``(workstream, action) -> refusal or None``: the pause check of a forge write (publish, land, restack), installed
# once by the package beside the Card gate and reading the same state; it raises `StateUnknown` when it cannot.
ForgeGate = Callable[[str, str], Optional[str]]
_FORGE_GATE: list[ForgeGate] = []


def register_forge_gate(gate: ForgeGate) -> None:
    _FORGE_GATE[:] = [gate]


def forge_gate_refusal(workstream: str, action: str) -> Optional[str]:
    """The registered forge gate's refusal of ``action`` for ``workstream`` (naming its pause decision), or ``None``;
    `CardStateUnknown` when no gate is registered or the state cannot be established (any gate error counts)."""
    if not _FORGE_GATE:
        raise CardStateUnknown("no pause gate is registered, so the pause state cannot be checked", workstream)
    try:
        return _FORGE_GATE[0](workstream, action)
    except StateUnknown:
        raise
    except Exception as exc:
        raise CardStateUnknown(f"the pause state of workstream {workstream!r} cannot be read ({exc})", workstream) from None


def _thread_list(store: threading.local) -> list[Any]:
    held: Optional[list[Any]] = getattr(store, "items", None)
    if held is None:
        held = store.items = []
    return held


@contextmanager
def mark_spawn_lock_held(kanban_db: PathLike) -> Iterator[None]:
    """Record that this thread holds `kanban_spawn_lock` for ``kanban_db`` (only that lock calls this)."""
    key = os.path.realpath(kanban_db)
    _thread_list(_SPAWN_LOCKS).append(key)
    created = len(_thread_list(_CREATED))
    try:
        yield
    finally:
        _thread_list(_SPAWN_LOCKS).remove(key)
        del _thread_list(_CREATED)[created:]


@contextmanager
def owner_action(workstream: str, decision_id: str) -> Iterator[None]:
    """Mark this thread as running the owner's pause or resume of ``workstream`` under pause ``decision_id``: only
    inside it may a Card use that pause's hold (``pause_hold``) or resume (``resume_of``) exemption."""
    _thread_list(_OWNER_ACTIONS).append(item := (workstream, str(decision_id)))
    try:
        yield
    finally:
        _thread_list(_OWNER_ACTIONS).remove(item)


def created_in_this_hold() -> frozenset[str]:
    """The Cards this thread created under the `kanban_spawn_lock` hold it is in: one spawn's own earlier Cards,
    which are not a Workstream's history."""
    return frozenset(_thread_list(_CREATED))


_BOARD_TABLES = ("tasks", "task_links", "task_events", "task_runs", "task_comments")
_BOARD_TASK_COLUMNS = ("id", "title", "status", "assignee", "created_by", "idempotency_key", KANBAN_WORKSTREAM_COLUMN)
_RW = os.R_OK | os.W_OK


class StoreProblem(sqlite3.OperationalError):
    """A store that `store_health` found unusable; ``problem`` is its verdict (``"corrupt (…)"``, …)."""

    def __init__(self, name: str, problem: str) -> None:
        super().__init__(f"{name} is {problem}")
        self.problem = problem


def sqlite_problem(exc: BaseException) -> str:
    """``missing``, ``uninitialized``, ``corrupt`` or ``unreadable`` (permissions, read-only, a lock that did not
    clear), with `StoreProblem`'s own detail: what a store failure says about a SQLite file."""
    if isinstance(exc, StoreProblem):
        return exc.problem
    if isinstance(exc, FileNotFoundError):
        return "missing"
    text = str(exc).lower()
    if "is not initialized" in text:
        return "uninitialized"
    return "corrupt" if "not a database" in text or "malformed" in text else "unreadable"


def store_health(path: Path, *, tables: Sequence[str], columns: Mapping[str, Sequence[str]],
                 check: Optional[Callable[[sqlite3.Connection], Optional[str]]] = None, busy_s: float,
                 write_probe: bool = True) -> Optional[str]:
    """What is wrong with the SQLite store at ``path`` (``"missing"``, ``"corrupt (…)"``, …), ``None`` when it is
    healthy: a regular, non-empty file with every ``tables`` / ``columns`` (and ``check``'s verdict) whose file,
    directory and sidecars are readable and writable and which takes a write lock within ``busy_s``. The one store
    health check of the board and the Decision Trail: it never creates, initializes, migrates, writes or changes the
    permissions of anything (``mode=rw`` open, a rolled-back ``BEGIN IMMEDIATE``). ``write_probe=False`` skips the
    lock probe, for a caller whose own open transaction holds that lock."""
    problem = _file_problem(path)
    if problem is not None:
        return problem
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=busy_s)) as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not names & set(tables):
                return "uninitialized (it holds none of its schema)"
            gaps = [f"no {t} table" for t in tables if t not in names] + [
                f"table {t} has no {c} column" for t, cols in columns.items() if t in names
                for c in sorted(set(cols) - {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')})]
            problem = f"incomplete ({'; '.join(gaps)})" if gaps else (check(conn) if check is not None else None)
            if problem is None and write_probe:
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
            return problem
    except sqlite3.Error as exc:
        return f"{sqlite_problem(exc)} ({exc})"


def _file_problem(path: Path) -> Optional[str]:
    """`store_health`'s file checks: a regular, non-empty file whose file, directory and sidecars are readable and
    writable."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"unreadable ({exc.strerror or exc})"
    if not stat.S_ISREG(st.st_mode):
        return "unreadable (not a regular file)"
    if st.st_size == 0:
        return "uninitialized (an empty file with no schema)"
    for item, mode in ((path.parent, _RW | os.X_OK), (path, _RW)):
        if not os.access(item, mode):
            return f"unreadable (read-only: {item.name} is not readable and writable)"
    for sidecar in (path.with_name(path.name + end) for end in ("-wal", "-shm", "-journal")):
        if _unwritable(sidecar):
            return f"unreadable (read-only: {sidecar.name} is not readable and writable)"
    return None


def _unwritable(sidecar: Path) -> bool:
    """Whether an existing SQLite sidecar refuses a read-write open (``O_RDWR``, never created): one that SQLite
    removes or recreates meanwhile is no problem."""
    try:
        os.close(os.open(sidecar, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def board_health(path: Path) -> None:
    """`BoardUnavailable` unless the board at ``path`` passes `store_health` (never initialized or repaired: Hermes's
    own open would create, initialize or ``chmod`` it). Its lock probe is skipped while this thread holds an open
    transaction on that board (`open_board`), which already holds the lock."""
    real = os.path.realpath(path)
    in_txn = any(c.in_transaction and board_file(c) == real for c in _thread_list(_OPEN_BOARDS))
    problem = store_health(path, tables=_BOARD_TABLES, columns={"tasks": _BOARD_TASK_COLUMNS},
                           busy_s=_board_busy_s(), write_probe=not in_txn)
    if problem == "missing":
        raise BoardUnavailable(f"the board {path.name} is missing; Factonio never creates it "
                               "(run `hermes kanban init` once on a new install)")
    if problem is not None:
        raise BoardUnavailable(f"the board {path.name} is {problem}")


def _board_busy_s() -> float:
    """Hermes's board busy timeout (``HERMES_KANBAN_BUSY_TIMEOUT_MS``, default 120 s): a lock held longer makes the
    board unreadable."""
    raw = os.environ.get("HERMES_KANBAN_BUSY_TIMEOUT_MS", "").strip()
    return int(raw) / 1000 if raw.isdigit() and int(raw) > 0 else 120.0


@contextmanager
def open_board(board: Optional[str] = None) -> Iterator[Any]:
    """Hermes's read-write connection to an existing, healthy `kanban.db` (`board_health` first, so Hermes never
    initializes, repairs or re-permissions it); raises `BoardUnavailable` instead. `create_workstream_task` accepts
    only a connection opened here."""
    from hermes_cli.kanban_db_connect import connect_closing

    path = resolve_kanban_db_path(board)
    # Known limit (issue #532): Hermes's open can create the file, so a board removed after this check and before
    # the open may be re-created empty. Closing that window needs an open-without-create path in Hermes.
    board_health(path)
    with ExitStack() as stack:
        try:
            conn = stack.enter_context(connect_closing(board=board))
        except (sqlite3.Error, OSError) as exc:
            raise BoardUnavailable(f"the board {path.name} is {sqlite_problem(exc)} ({exc})") from None
        _thread_list(_OPEN_BOARDS).append(conn)
        try:
            yield conn
        finally:
            _thread_list(_OPEN_BOARDS).remove(conn)


@contextmanager
def open_board_ro(board: Optional[str] = None) -> Iterator[sqlite3.Connection]:
    """A read-only ``sqlite3.Row`` connection to an existing board that passes `board_health` (the same check as a
    write, so a read never reports a board that refuses writes as healthy); `BoardUnavailable` otherwise."""
    path = resolve_kanban_db_path(board)
    board_health(path)
    try:
        conn = open_kanban_ro(path, strict=True)
    except sqlite3.Error as exc:
        raise BoardUnavailable(f"the board {path.name} is unreadable ({exc})") from None
    if conn is None:
        raise BoardUnavailable(f"the board {path.name} is missing")
    with closing(conn):
        conn.row_factory = sqlite3.Row
        yield conn


@contextmanager
def state_unknown_boundary(workstream: Any) -> Iterator[None]:
    """Name ``workstream`` on every `StateUnknown` raised inside that names none (a store or lock failure found
    before the Workstream was known to it), so each refusal carries ``{workstream, blocked_by, error}``."""
    try:
        yield
    except StateUnknown as exc:
        if exc.workstream is None and isinstance(workstream, str):
            exc.workstream = workstream
        raise


def board_file(conn: Any) -> Optional[str]:
    """The real path of the board file ``conn`` writes, ``None`` when it cannot be told (fails closed)."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    return next((os.path.realpath(row[2]) for row in rows if row[1] == "main" and row[2]), None)


def _require_exemption_shape(workstream: str, kwargs: Mapping[str, Any], *, pause_hold: bool,
                             resume_of: Optional[str]) -> None:
    """Both exemptions are the owner's own (`owner_action`): the hold Card of the pause the owner's pause or resume
    runs, and a child Card of the owner's resume of that pause (whose gate then checks the resume and the hold)."""
    actions = _thread_list(_OWNER_ACTIONS)
    key = str(kwargs.get("idempotency_key") or "")
    if pause_hold and (not key.startswith(PAUSE_HOLD_KEY_PREFIX) or kwargs.get("assignee")
                       or kwargs.get("initial_status") != "blocked"):
        raise CardCreationRefused("the pause hold exemption covers only an unassigned, blocked hold Card keyed "
                                  f"{PAUSE_HOLD_KEY_PREFIX}<pause decision id>")
    if pause_hold and (workstream, key[len(PAUSE_HOLD_KEY_PREFIX):].split(":", 1)[0]) not in actions:
        raise CardCreationRefused("the pause hold exemption covers only the hold Card of the owner's own pause or "
                                  "resume of that pause")
    if resume_of is not None and not list(kwargs.get("parents") or ()):
        raise CardCreationRefused("a resume's Card is created only as a child of the pause hold Card")
    if resume_of is not None and (workstream, str(resume_of)) not in actions:
        raise CardCreationRefused(f"the resume exemption covers only the owner's own resume of pause {resume_of}")


def gate_state(conn: Any, workstream: str, resume_of: Optional[str] = None,
               card: Optional[Mapping[str, Any]] = None) -> Optional[str]:
    """The registered pause gate's verdict for ``workstream`` on board ``conn``: its refusal, or ``None``. Raises
    `CardStateUnknown` when the state cannot be established (any gate error counts) and `CardCreationRefused`
    (`WorkstreamOnOtherBoard`) when the gate refuses with a structured error."""
    if not _CARD_GATE:
        raise CardStateUnknown("no pause gate is registered, so the pause state cannot be checked", workstream)
    try:
        return _CARD_GATE[0](conn, workstream, resume_of, card or {})
    except (CardStateUnknown, CardCreationRefused):
        raise
    except StateUnknown as exc:  # a store's own failure (the Trail's `TrailUnavailable`) refuses the Card as is
        raise CardStateUnknown(str(exc), workstream) from exc
    except Exception as exc:
        raise CardStateUnknown(f"the pause state of workstream {workstream!r} cannot be read ({exc})",
                               workstream) from None


def require_known_state(workstream: str, board: Optional[str] = None) -> None:
    """The creation gate's state read, without the lock and without creating a Card: `CardStateUnknown` when the
    board, the Decision Trail or the Workstream's history cannot be established. A paused Workstream passes (the
    creation gate refuses its Cards). Commands with side effects before their Cards call it first."""
    try:
        with open_board_ro(board) as conn:
            gate_state(conn, workstream)
    except CardStateUnknown as exc:
        exc.workstream = workstream
        raise


def _require_card_creation(conn: Any, workstream: str, *, resume_of: Optional[str] = None,
                          pause_hold: bool = False, card: Optional[Mapping[str, Any]] = None) -> None:
    """Raise `CardCreationRefused` (or `CardStateUnknown`) unless this thread holds `kanban_spawn_lock` for ``conn``'s board and the pause
    gate, reading the Workstream's governing pause / resume row under that lock, allows a Card. ``resume_of`` (the
    owner's resume of that pause) and ``pause_hold`` (the hold Card itself) are the two exemptions."""
    board = board_file(conn)
    if board is None or board not in _thread_list(_SPAWN_LOCKS):
        raise CardCreationRefused("a Factonio Card is created only while holding kanban_spawn_lock for its board")
    if not any(c is conn for c in _thread_list(_OPEN_BOARDS)):
        raise CardCreationRefused("a Factonio Card is created only on a board opened with open_board, which never "
                                  "creates a missing kanban.db")
    if pause_hold:
        return
    refusal = gate_state(conn, workstream, resume_of, card)
    if refusal is not None:
        raise CardCreationRefused(refusal)


def check_card_creation(conn: Any, workstream: str) -> None:
    """`create_workstream_task`'s checks without creating a Card (raises `CardCreationRefused` or
    `CardStateUnknown`)."""
    _require_card_creation(conn, workstream)


def preflight_card_creation(workstream: str, board: Optional[str] = None) -> None:
    """`create_workstream_task`'s checks under the caller's `kanban_spawn_lock` before a spawn's first side effect
    (guards that read the Trail, a seeded branch, a Trail row): `CardCreationRefused` or `CardStateUnknown`."""
    with state_unknown_boundary(workstream), open_board(board) as conn:
        check_card_creation(conn, workstream)


def create_workstream_task(
    conn: Any, *, workstream: str, reasoning_effort: Optional[str] = None, resume_of: Optional[str] = None,
    pause_hold: bool = False, **kwargs: Any
) -> str:
    """Hermes ``kanban_db.create_task`` for one Workstream (Hermes spells the kwarg ``tenant``): the only Card
    creation point in Factonio. `_require_card_creation` runs first, so a Card exists only under `kanban_spawn_lock`
    and never for a paused Workstream or one whose state is unknown. Exemptions: ``pause_hold=True`` (an unassigned,
    blocked Card keyed `PAUSE_HOLD_KEY_PREFIX`) and ``resume_of=<pause decision id>`` (a Card the owner's resume of
    that pause creates under its hold Card; ``parents`` required).

    ``reasoning_effort`` is re-normalized strictly and omitted when unset, so any Hermes version works; a set effort
    on a Hermes whose ``create_task`` cannot accept it raises ``ValueError`` before the Card is created.
    """
    from hermes_cli import kanban_db as kb

    _require_exemption_shape(workstream, kwargs, pause_hold=pause_hold, resume_of=resume_of)
    effort = normalize_reasoning_effort(reasoning_effort)
    if effort is not None:
        require_reasoning_effort_support([effort])
        kwargs["reasoning_effort"] = effort
    card = {**{k: kwargs.get(k) for k in ("title", "skills", "body")}, "parents": list(kwargs.get("parents") or ())}
    _require_card_creation(conn, workstream, resume_of=resume_of, pause_hold=pause_hold, card=card)
    if pause_hold or resume_of is not None or not _CARD_ORIGIN:  # both exemptions act on a recorded pause's board
        task_id = kb.create_task(conn, tenant=workstream, **kwargs)
    else:
        from hermes_cli.kanban_db_connect import write_txn

        # The board is recorded before the Card commits: a failed record rolls the Card back (Workstream start's
        # order), so no Card of a Workstream is ever visible without the board it lives on.
        with write_txn(conn, allow_nested=True):
            task_id = kb.create_task(conn, tenant=workstream, **kwargs)
            _CARD_ORIGIN[0](conn, workstream)
    _thread_list(_CREATED).append(str(task_id))
    return task_id


def task_workstream(task: Any) -> str:
    """A card's Workstream (canonical ``workstream``, else Hermes's raw ``tenant``), stripped; ``""`` when unset."""
    return str(canonical_or_legacy(task, "workstream", KANBAN_WORKSTREAM_COLUMN) or "").strip()


RoOpener = Callable[[PathLike], Optional[sqlite3.Connection]]
RunsByTask = dict[str, list[dict[str, Any]]]
_CARD_COLUMNS = f"rowid AS seq, id, title, status, {WORKSTREAM_SELECT}, skills, created_at, result, body"
# `_CARD_COLUMNS` row keys after ``seq``.
CARD_KEYS = ("id", "title", "status", "workstream", "skills", "created_at", "result", "body")
# ``{task id: (row with every `CARD_KEYS` key, its `load_runs_by_task` runs)}`` the caller already read in the very
# same read transaction.
KnownCards = Mapping[str, tuple[Mapping[str, Any], list[dict[str, Any]]]]


def load_runs_by_task(conn: sqlite3.Connection, task_ids: list[Any]) -> dict[str, list[dict[str, Any]]]:
    """``{task_id: [run, ...]}`` (oldest first) for ``task_ids``, chunked under SQLite's variable limit.

    Optional ``summary`` / ``error`` columns are selected only when the board schema has them.
    """
    run_cols = table_columns(conn, "task_runs")
    run_extra = "".join(f", {c}" for c in ("summary", "error") if c in run_cols)
    out: dict[str, list[dict[str, Any]]] = {}
    for r in chunked_in_query(
        conn,
        f"SELECT id, task_id, started_at, ended_at, outcome, metadata{run_extra} FROM task_runs "
        "WHERE task_id IN ({placeholders}) ORDER BY id ASC",
        task_ids,
    ):
        out.setdefault(r["task_id"], []).append(dict(r))
    return out


def _card_rows(conn: sqlite3.Connection, where: list[str], params: list[Any]) -> list[dict[str, Any]]:
    sql = f"SELECT {_CARD_COLUMNS} FROM tasks WHERE {' AND '.join(where)} ORDER BY created_at ASC, rowid ASC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def query_panel_tasks(
    db_path: Path,
    *,
    assignee: str = WORKER_PROFILE,
    workstream: Optional[str] = None,
    panel_ids: Optional[list[str]] = None,
    open_ro: Optional[RoOpener] = None,
) -> tuple[list[dict[str, Any]], RunsByTask]:
    """Read-only panel card rows plus their runs; ``([], {})`` when the DB is missing or unreadable."""
    conn = (open_ro or open_kanban_ro)(db_path)
    if conn is None:
        return [], {}
    # instr(), never LIKE: a panel id is matched literally, so `%` / `_` cannot widen the lookup.
    where = ["assignee = ?", "instr(body, ?) > 0"]
    params: list[Any] = [assignee, "Verification panel: `vp_"]
    if workstream:
        where.append(f"{KANBAN_WORKSTREAM_COLUMN} = ?")
        params.append(workstream)
    if panel_ids:
        where.append("(" + " OR ".join("instr(body, ?) > 0" for _ in panel_ids) + ")")
        params.extend(f"`{pid}`" for pid in panel_ids)
    try:
        with closing(conn):
            tasks = _card_rows(conn, where, params)
            if not tasks:
                return [], {}
            return tasks, load_runs_by_task(conn, [t["id"] for t in tasks])
    except sqlite3.Error:
        return [], {}


def query_local_verify_cards(
    db_path: Path,
    *,
    branch: str,
    workstream: Optional[str] = None,
    assignee: str = WORKER_PROFILE,
    open_ro: Optional[RoOpener] = None,
) -> tuple[str, list[dict[str, Any]], RunsByTask]:
    """Non-archived cards stamped ``- Local branch target: `<branch>```, plus their runs (read-only).

    Returns ``("ok", tasks, runs_by_task)``, ``("missing", [], {})`` when `kanban.db` is absent, or
    ``("unreadable", [], {})`` when it cannot be opened or queried (``sqlite3.Error`` / ``OSError``, e.g. mode 000).
    """
    try:
        conn = (open_ro or open_kanban_ro)(Path(db_path))
    except (sqlite3.Error, OSError):
        return "unreadable", [], {}
    if conn is None:
        return "missing", [], {}
    where = ["assignee = ?", "status != 'archived'", "instr(body, ?) > 0"]
    params: list[Any] = [assignee, f"- Local branch target: `{branch}` (base=`"]
    if workstream:
        where.append(f"{KANBAN_WORKSTREAM_COLUMN} = ?")
        params.append(workstream)
    try:
        with closing(conn):
            tasks = _card_rows(conn, where, params)
            return "ok", tasks, (load_runs_by_task(conn, [t["id"] for t in tasks]) if tasks else {})
    except sqlite3.Error:
        return "unreadable", [], {}


BUILD_TITLE_MAX_LEN = 200
_TITLE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def valid_build_title(value: Any) -> Optional[str]:
    """``value`` stripped when it is a usable commit subject (1..`BUILD_TITLE_MAX_LEN` characters, valid UTF-8, no
    control / line-separator character, no Information Barrier reference), else ``None``."""
    if not isinstance(value, str):
        return None
    title = value.strip()
    try:
        title.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if not 1 <= len(title) <= BUILD_TITLE_MAX_LEN or _TITLE_CONTROL_RE.search(title):
        return None
    return None if contains_holdout_reference(title) else title


def query_local_build_title(
    db_path: PathLike, *, repo: str, branch: str, open_ro: Optional[RoOpener] = None,
) -> Optional[str]:
    """The `valid_build_title` ``pr_title`` of the newest completed run whose metadata is ``phase: build`` for exactly
    ``repo`` and ``branch`` (read-only; the exact match is filtered in SQL before the bound, so newer runs of other
    branches never displace it). ``None`` when there is none, its title is invalid, or `kanban.db` is missing or
    unreadable."""
    try:
        conn = (open_ro or open_kanban_ro)(db_path)
        if conn is None:
            return None
        with closing(conn):
            rows = conn.execute(
                "SELECT metadata FROM task_runs WHERE outcome = 'completed' AND CASE WHEN json_valid(metadata) THEN "
                "json_extract(metadata, '$.phase') = 'build' AND json_extract(metadata, '$.repo') = ? "
                "AND json_extract(metadata, '$.branch') = ? END ORDER BY ended_at DESC, id DESC LIMIT 20",
                (repo, branch),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return None
    for row in rows:
        try:
            meta = json.loads(row[0]) if isinstance(row[0], str) else None
        except (ValueError, TypeError, RecursionError):  # corrupt or too deeply nested to decode: not a title
            continue
        if isinstance(meta, dict) and (meta.get("phase"), meta.get("repo"), meta.get("branch")) == ("build", repo, branch):
            return valid_build_title(meta.get("pr_title"))
    return None


def _open_strict(db_path: PathLike, open_ro: Optional[RoOpener]) -> tuple[str, Optional[sqlite3.Connection]]:
    """``("ok", conn)``, ``("missing", None)`` or ``("unreadable", None)`` (strict: never a raise)."""
    try:
        conn = open_ro(db_path) if open_ro is not None else open_kanban_ro(Path(db_path), strict=True)
    except (sqlite3.Error, OSError):
        return "unreadable", None
    return ("ok", conn) if conn is not None else ("missing", None)


def query_workstream_cards(
    db_path: Path,
    *,
    workstream: str,
    assignee: str = WORKER_PROFILE,
    open_ro: Optional[RoOpener] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> tuple[str, list[dict[str, Any]], RunsByTask]:
    """Every card of one ``workstream`` (chronological) plus their runs, strictly read-only.

    Returns ``("ok", tasks, runs_by_task)``, ``("missing", [], {})`` when `kanban.db` is absent (never
    created), or ``("unreadable", [], {})`` for a corrupt, directory, dangling or otherwise unopenable DB.
    A supplied ``conn`` is reused (and left open) instead of opening `kanban.db` again.
    """
    if not isinstance(workstream, str):
        raise ValueError(f"workstream must be a string; got {type(workstream).__name__}")
    status, tasks_by_workstream, runs = query_workstreams_cards(
        db_path, workstreams=[workstream], assignee=assignee, conn=conn, open_ro=open_ro
    )
    return status, tasks_by_workstream.get(workstream, []), runs


_FULL_CARD_COLUMNS = (
    f"rowid AS seq, id, title, assignee, status, {WORKSTREAM_SELECT}, session_id, skills, model_override, "
    "provider_override, block_kind, created_at, started_at, completed_at, result, body"
)


def _workstreams_rows(
    conn: sqlite3.Connection, workstreams: list[str], assignee: str, include_card_fields: bool
) -> dict[str, list[dict[str, Any]]]:
    columns = _CARD_COLUMNS
    if include_card_fields:
        extra = ", last_failure_error" if "last_failure_error" in table_columns(conn, "tasks") else ""
        columns = _FULL_CARD_COLUMNS + extra
    rows = chunked_in_query(
        conn,
        f"SELECT {columns} FROM tasks WHERE assignee = ? AND {KANBAN_WORKSTREAM_COLUMN} IN ({{placeholders}}) "
        "ORDER BY created_at ASC, rowid ASC",
        workstreams,
        prefix_params=[assignee],
    )
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in workstreams}
    for row in rows:
        out[row["workstream"]].append(dict(row))
    return out


def query_workstreams_cards(
    db_path: Path,
    *,
    workstreams: Sequence[str],
    assignee: str = WORKER_PROFILE,
    conn: Optional[sqlite3.Connection] = None,
    open_ro: Optional[RoOpener] = None,
    include_card_fields: bool = False,
    known: Optional[KnownCards] = None,
) -> tuple[str, dict[str, list[dict[str, Any]]], RunsByTask]:
    """Every card (archived included, chronological) of each of ``workstreams`` plus one runs map.

    One batch read over Hermes's ``idx_tasks_tenant`` (chunked ``IN``) and one chunked `load_runs_by_task`. A
    supplied ``conn`` is reused and never closed; otherwise `kanban.db` is opened once, strictly read-only.
    Statuses match `query_workstream_cards`: ``"ok"``, ``"missing"`` (absent DB) or ``"unreadable"`` (any open /
    query failure); a failure always yields empty tasks and runs. ``include_card_fields`` selects the full Thread
    Card column set so one read feeds both snapshots and card serialization. ``known`` (`KnownCards`, lent ``conn``
    only) supplies rows and runs already read in that transaction, so only their order is read again.
    """
    if not all(isinstance(t, str) for t in workstreams):
        raise ValueError("workstreams must be strings")
    wanted = sorted(set(workstreams))
    if conn is not None:  # ``known`` (`KnownCards`) is only ever read in the lent ``conn``'s transaction
        return _workstreams_read(conn, wanted, assignee, include_card_fields, known)
    status, own = _open_strict(db_path, open_ro)
    if own is None:
        return status, {}, {}
    with closing(own):
        return _workstreams_read(own, wanted, assignee, include_card_fields)


def _known_workstreams_rows(
    conn: sqlite3.Connection, workstreams: list[str], assignee: str, known: KnownCards
) -> dict[str, list[dict[str, Any]]]:
    """`_workstreams_rows` (``_CARD_COLUMNS``) reading only the order and the rows ``known`` lacks."""
    where = f"assignee = ? AND {KANBAN_WORKSTREAM_COLUMN} IN ({{placeholders}})"
    order = chunked_in_query(conn, f"SELECT rowid AS seq, id, {WORKSTREAM_SELECT} FROM tasks WHERE {where} "
                             "ORDER BY created_at ASC, rowid ASC", workstreams, prefix_params=[assignee])
    fetched = {r["seq"]: dict(r) for r in chunked_in_query(
        conn, f"SELECT {_CARD_COLUMNS} FROM tasks WHERE rowid IN ({{placeholders}})",
        [r["seq"] for r in order if r["id"] not in known])}
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in workstreams}
    for r in order:
        row = known.get(r["id"])
        out[r["workstream"]].append(
            fetched[r["seq"]] if row is None else {"seq": r["seq"], **{k: row[0][k] for k in CARD_KEYS}})
    return out


def _workstreams_read(
    conn: sqlite3.Connection, workstreams: list[str], assignee: str, include_card_fields: bool,
    known: Optional[KnownCards] = None,
) -> tuple[str, dict[str, list[dict[str, Any]]], RunsByTask]:
    try:
        known = known if known and not include_card_fields else {}
        if not workstreams:
            tasks: dict[str, list[dict[str, Any]]] = {}
        elif known:
            tasks = _known_workstreams_rows(conn, workstreams, assignee, known)
        else:
            tasks = _workstreams_rows(conn, workstreams, assignee, include_card_fields)
        ids = [t["id"] for rows in tasks.values() for t in rows]
        missing = [i for i in ids if i not in known]
        runs = load_runs_by_task(conn, missing) if missing else {}
        runs.update((i, known[i][1]) for i in ids if i in known and known[i][1])
        return "ok", tasks, runs
    except sqlite3.Error:
        return "unreadable", {}, {}


def find_idempotent_task(db_path: Path, idempotency_key: Any) -> Optional[str]:
    """Id of the newest non-archived task carrying ``idempotency_key`` (Hermes ``create_task``'s replay rule),
    strictly read-only; ``None`` for an empty/non-string key or a missing / unreadable DB."""
    if not isinstance(idempotency_key, str) or not idempotency_key:
        return None
    try:
        conn = open_kanban_ro(Path(db_path), strict=True)
        if conn is None:
            return None
        with closing(conn):
            row = conn.execute(
                "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived' "
                "ORDER BY created_at DESC LIMIT 1", (idempotency_key,),
            ).fetchone()
    except sqlite3.Error:
        return None
    return str(row["id"]) if row else None


RunAttribution = tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[dict[str, Any]], str]


def board_generation(db_path: PathLike) -> str:
    """Identity of one board file generation: its resolved path and inode. A board moved, or replaced at the same
    path by a new file (e.g. an atomic restore), is a new generation. Raises `OSError`."""
    path = Path(db_path).resolve(strict=True)
    return json.dumps([str(path), os.stat(path).st_ino])


def query_run_attribution(db_path: PathLike, task_id: str, run_id: int, *, timeout: float = 0.1) -> RunAttribution:
    """``(task, run, admission, generation)`` of one Card run in one read transaction, strictly read-only: the task's
    ``id`` / ``assignee`` / ``workstream`` / ``skills`` / ``created_at``, the run's ``id`` / ``task_id`` / ``profile``
    / ``started_at`` / ``ended_at``, the newest ``owner_admitted`` event (``id`` / ``created_at`` / ``payload``) for
    exactly that Card and run (each ``None`` when absent) and the `board_generation` read. Raises `sqlite3.Error` /
    `OSError` when the board is missing or unreadable, or was replaced while it was read."""
    generation = board_generation(db_path)
    conn = open_kanban_ro(Path(db_path), timeout=timeout, strict=True)
    if conn is None:
        raise sqlite3.OperationalError("kanban.db is missing")
    with closing(conn), read_snapshot(conn):
        task = conn.execute(f"SELECT id, assignee, {WORKSTREAM_SELECT}, skills, created_at FROM tasks WHERE id = ?",
                            (task_id,)).fetchone()
        run = conn.execute("SELECT id, task_id, profile, started_at, ended_at FROM task_runs WHERE id = ?",
                           (run_id,)).fetchone()
        event = conn.execute("SELECT id, created_at, payload FROM task_events WHERE task_id = ? AND run_id = ? AND "
                             "kind = 'owner_admitted' ORDER BY id DESC LIMIT 1", (task_id, run_id)).fetchone()
    if board_generation(db_path) != generation:
        raise sqlite3.OperationalError("kanban.db was replaced while it was read")
    return (dict(task) if task else None, dict(run) if run else None, dict(event) if event else None, generation)
