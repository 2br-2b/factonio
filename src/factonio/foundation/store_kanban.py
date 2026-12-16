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
from contextlib import closing, contextmanager
from pathlib import Path
from collections.abc import Mapping
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence, Union

from .vocabulary import INACTIVE_CARD_STATUSES as INACTIVE_CARD_STATUSES  # re-export for callers
from .vocabulary import REASONING_EFFORT_LEVELS, WORKER_PROFILE, canonical_or_legacy, contains_holdout_reference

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


def create_workstream_task(
    conn: Any, *, workstream: str, reasoning_effort: Optional[str] = None, **kwargs: Any
) -> str:
    """Hermes ``kanban_db.create_task`` for one Workstream (Hermes spells the kwarg ``tenant``).

    ``reasoning_effort`` is re-normalized strictly and omitted when unset, so any Hermes version works; a set effort
    on a Hermes whose ``create_task`` cannot accept it raises ``ValueError`` before the Card is created.
    """
    from hermes_cli import kanban_db as kb

    effort = normalize_reasoning_effort(reasoning_effort)
    if effort is not None:
        require_reasoning_effort_support([effort])
        kwargs["reasoning_effort"] = effort
    return kb.create_task(conn, tenant=workstream, **kwargs)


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


def resolve_calling_session_id(explicit: Optional[str] = None) -> Optional[str]:
    """Resolve the active chat session id from explicit kwargs or Hermes session context."""
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    try:
        from gateway.session_context import get_session_env

        for key in ("HERMES_SESSION_CHAT_ID", "HERMES_SESSION_KEY"):
            val = (get_session_env(key, "") or "").strip()
            if val:
                return val
    except Exception:
        pass
    return None


def _auto_subscribe_enabled() -> bool:
    """``kanban.auto_subscribe_on_create`` (default ``True``; an unreadable config keeps the default)."""
    try:
        from hermes_cli.config import load_config_readonly

        kanban = load_config_readonly().get("kanban")
        return bool(kanban.get("auto_subscribe_on_create", True)) if isinstance(kanban, dict) else True
    except Exception:
        return True


def _session_delivery_metadata(env: Callable[[str, str], str], platform: str, thread_id: Optional[str],
                               chat_type: Optional[str]) -> Optional[dict[str, Any]]:
    meta: dict[str, Any] = {k: v for k, v in (
        ("thread_id", thread_id), ("chat_type", chat_type),
        ("scope_id", env("HERMES_SESSION_SCOPE_ID", "")),
        ("parent_chat_id", env("HERMES_SESSION_PARENT_CHAT_ID", "")),
    ) if v}
    if platform.lower() == "telegram" and thread_id and (chat_type or "").lower() in {"dm", "direct", "private"}:
        meta["telegram_dm_topic_reply_fallback"] = True
        if str(thread_id) not in {"", "1"}:
            meta["direct_messages_topic_id"] = str(thread_id)
        message_id = env("HERMES_SESSION_MESSAGE_ID", "")
        if message_id:
            meta["telegram_reply_to_message_id"] = str(message_id)
    return meta or None


def _session_notify_target() -> Optional[dict[str, Any]]:
    """``kanban_db_notify.add_notify_sub`` kwargs for the calling chat session, or ``None`` (CLI / cron / tests).

    Gateway sessions bind ``HERMES_SESSION_PLATFORM`` / ``CHAT_ID``; TUI / desktop sessions only inherit
    ``HERMES_SESSION_KEY`` (``platform="tui"``). ``HERMES_SESSION_ID`` is never a fallback: every CLI run sets it.
    shortcut: a TUI key that went stale after a compaction fork is not re-resolved to the live continuation
    tip (Hermes exposes no public resolver); upgrade once one is public.
    """
    from gateway.session_context import get_session_env as env
    from hermes_cli.profiles import current_profile_name

    platform, chat_id = env("HERMES_SESSION_PLATFORM", ""), env("HERMES_SESSION_CHAT_ID", "")
    if not platform or not chat_id:
        session_key = env("HERMES_SESSION_KEY", "")
        if not session_key:
            return None
        platform, chat_id = "tui", session_key
    chat_type = env("HERMES_SESSION_CHAT_TYPE", "") or None
    thread_id = env("HERMES_SESSION_THREAD_ID", "") or None
    return dict(
        platform=platform, chat_id=chat_id, chat_type=chat_type, thread_id=thread_id,
        user_id=env("HERMES_SESSION_USER_ID", "") or None,
        user_id_alt=env("HERMES_SESSION_USER_ID_ALT", "") or None,
        notifier_profile=env("HERMES_SESSION_PROFILE", "") or current_profile_name("default"),
        delivery_mode="notify+wake" if platform != "tui" else None,
        delivery_metadata=_session_delivery_metadata(env, platform, thread_id, chat_type),
    )


def _subscribe_session(conn: Any, task_id: str) -> bool:
    """Subscribe the calling chat session (idempotent on platform / chat / thread); ``False`` when there is none."""
    if not _auto_subscribe_enabled():
        return False
    target = _session_notify_target()
    if target is None:
        return False
    from hermes_cli import kanban_db_notify as kbn

    if any(sub["platform"] == target["platform"] and sub["chat_id"] == target["chat_id"]
           and (sub["thread_id"] or "") == (target["thread_id"] or "") for sub in kbn.list_notify_subs(conn, task_id)):
        return True
    kbn.add_notify_sub(conn, task_id=task_id, **target)
    return True


def auto_subscribe_task(conn: Any, task_id: str, *, session_id: Optional[str] = None) -> bool:
    """Subscribe the calling chat session to completion/block wakes (matches `kanban_create`)."""
    try:
        if _subscribe_session(conn, task_id):
            return True
    except Exception:
        pass

    # Fallback when called with an explicit session_id outside gateway ContextVars (e.g. API/tests).
    if not session_id:
        return False
    try:
        from hermes_cli import kanban_db_notify as kbn

        chat_id = str(session_id).strip()
        if not chat_id:
            return False
        if any(
            sub["platform"] == "local" and sub["chat_id"] == chat_id
            for sub in kbn.list_notify_subs(conn, task_id)
        ):
            return True
        kbn.add_notify_sub(
            conn,
            task_id=task_id,
            platform="local",
            chat_id=chat_id,
            notifier_profile="default",
            delivery_mode="notify+wake",
        )
        return True
    except Exception:
        return False
