"""Workstream pause on the board: the one state read, the Card creation gate, the hold Card and the status snapshot.

The Decision Trail decides whether a Workstream is paused (`verification.pause.pause_state`), with the pause's hold
Card marking a resume that recorded its row but has not finished. `read_state` is the single state read: it fails
closed (`StateUnknown`) when the Trail or the board is missing, unreadable or corrupt, when the Workstream has Cards
but no Trail row, or when an open hold Card has no pause behind it. `card_refusal` is the
pause check of the single Card creation point (`store_kanban.create_workstream_task`, under `kanban_spawn_lock`).
One unassigned, ``blocked`` hold Card per pause (``[pause] <workstream>``), on the board the pause entry records,
parents the queued Cards the owner's pause linked, so Hermes's dependency gate keeps them unstarted until the owner's
resume completes it. No hook runs any of this: only the owner's `pause` / `resume` (`orchestrator.pause_actions`)
write the board, through public `hermes_cli.kanban_db` functions.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from ..config.config import PLUGIN_ID, WORKER_PROFILE, kanban_spawn_lock
from ..foundation.store_kanban import (
    KANBAN_WORKSTREAM_COLUMN,
    BoardUnavailable,
    WorkstreamOnOtherBoard,
    CardStateUnknown,
    board_file,
    check_card_creation,
    create_workstream_task,
    created_in_this_hold,
    load_runs_by_task,
    open_board_ro,
    open_kanban_ro,
    resolve_kanban_db_path,
)
from ..foundation.store_kanban import board_health, guarded_ro
from ..foundation.validators import is_full_sha
from ..foundation.vocabulary import PAUSE_HOLD_KEY_PREFIX as HOLD_KEY_PREFIX
from ..foundation.vocabulary import RESUME_CARD_KEY_PREFIX, RESUME_WORKSTREAM_DECISION, WORKSTREAM_BOARD_DECISION
from ..foundation.vocabulary import StateUnknown
from ..metrics.kpi import card_expected_head
from ..trail import log_decision_once, query_decisions_by_name
from ..trail.pause import (decision_row, histories_on, latest_on, origin_board_on, origin_on, pause_row, require_writable,
                           rows_by_id_on)
from ..trail.store import (
    bootstrap_store,
    discard_bootstrap,
    parse_iso,
    query_trail_ro,
    read_trail_snapshot,
    resolve_db_path,
    store_errors,
    store_problem,
    trail_db_exists,
)
from ..verification.panel import card_targets, parse_json_dict
from ..verification.pause import (
    FORGE_DECISIONS,
    TERMINAL_STATUSES,
    VERIFY_CARD_PHASES,
    card_phase,
    forge_operations,
    forge_window_start,
    hold_pause,
    is_hold,
    listed_state,
    open_hold_pauses,
    open_holds,
    pause_refusal,
    released_pauses,
    resumed_pause_id,
    review_href,
    settled_state,
)
from .pause_owner import listed_holds

_COLS = (f"id, title, status, assignee, body, skills, idempotency_key, branch_name, workspace_path, created_at, "
         f"started_at, completed_at, result, {KANBAN_WORKSTREAM_COLUMN} AS workstream")


def board_lock(board: Optional[str]) -> Any:
    """`kanban_spawn_lock` of ``board``: every pause decision and Card creation reads and writes under it."""
    return kanban_spawn_lock(resolve_kanban_db_path(board))


# --- board reads ---------------------------------------------------------------------------------------------------


def workstream_tasks(conn: sqlite3.Connection, workstream: str) -> list[dict[str, Any]]:
    rows = conn.execute(f"SELECT {_COLS} FROM tasks WHERE {KANBAN_WORKSTREAM_COLUMN} = ? AND status != 'archived' "
                        "ORDER BY created_at ASC, rowid ASC", (workstream,)).fetchall()
    return [dict(r) for r in rows]


def _every_card_id(conn: sqlite3.Connection, workstream: str) -> list[str]:
    """Every Card of ``workstream`` in any status, archived ones included: the Workstream's history exists on the
    board whether or not its Cards are still live."""
    with board_errors(workstream):
        rows = conn.execute(f"SELECT id FROM tasks WHERE {KANBAN_WORKSTREAM_COLUMN} = ?", (workstream,)).fetchall()
    return [str(r[0]) for r in rows]


def work_cards(tasks: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [t for t in tasks if not is_hold(t)]


def holdable(tasks: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [t for t in work_cards(tasks) if t["status"] not in TERMINAL_STATUSES and t["status"] != "running"]


def pause_holds(tasks: Iterable[Mapping[str, Any]], pause_id: str) -> list[str]:
    """The open hold Cards of pause ``pause_id``."""
    return [str(t["id"]) for t in tasks if is_hold(t) and t["status"] not in TERMINAL_STATUSES
            and hold_pause(t) == pause_id]


def released_hold_pauses(conn: sqlite3.Connection, workstream: str) -> set[str]:
    """The pause decision id of every hold Card the owner's resume completed (`release_holds`: ``done`` with
    `HOLD_RELEASED_RESULT`, archived later or not). A hold archived or completed any other way, or a missing one,
    releases no resume."""
    rows = conn.execute(f"SELECT idempotency_key, assignee, result, completed_at FROM tasks WHERE "
                        f"{KANBAN_WORKSTREAM_COLUMN} = ? AND idempotency_key LIKE ?",
                        (workstream, f"{HOLD_KEY_PREFIX}%")).fetchall()
    return released_pauses(dict(r) for r in rows)


def held_ids(conn: sqlite3.Connection, tasks: list[dict[str, Any]]) -> list[str]:
    """The live work Cards linked under an open hold Card, in creation order."""
    from hermes_cli import kanban_db

    linked = {str(c) for hold in open_holds(tasks) for c in kanban_db.child_ids(conn, hold)}
    return [str(t["id"]) for t in holdable(tasks) if str(t["id"]) in linked]


def is_verify_card(task: Mapping[str, Any]) -> bool:
    return card_phase(task) in VERIFY_CARD_PHASES


def unfinished_verify_cards(tasks: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Every Verify Card of the Workstream that is neither ``done`` nor ``archived``, in creation order."""
    return [t for t in work_cards(tasks) if t["status"] not in TERMINAL_STATUSES and is_verify_card(t)]


def started_cards(tasks: Iterable[Mapping[str, Any]], pause_id: str) -> list[dict[str, Any]]:
    """``{card_id, phase}`` of the unfinished Verify Cards keyed to a resume of ``pause_id``. Each resume run archives
    every earlier one before it creates its own, so these are the running resume's Cards."""
    prefix = f"{RESUME_CARD_KEY_PREFIX}{pause_id}:"
    return [{"card_id": str(t["id"]), "phase": card_phase(t)} for t in unfinished_verify_cards(tasks)
            if str(t.get("idempotency_key") or "").startswith(prefix)]


def row_board(row: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The board (real path of its `kanban.db`) a pause row recorded, ``None`` when it names none."""
    evidence = row.get("evidence") if row is not None else None
    board = evidence.get("board") if isinstance(evidence, Mapping) else None
    return board if isinstance(board, str) and board else None


def on_pause_board(conn: sqlite3.Connection, row: Mapping[str, Any]) -> bool:
    """Whether ``conn`` is the board pause ``row`` holds: holds are created and released only there."""
    board = row_board(row)
    return board is None or board == board_file(conn)


def block_reason(conn: sqlite3.Connection, task_id: str) -> str:
    from hermes_cli import kanban_db

    blocks = [e for e in kanban_db.list_events(conn, task_id) if e.kind == "blocked"]
    return str((blocks[-1].payload or {}).get("reason") or "") if blocks else ""


# --- the one state read and the creation gate -----------------------------------------------------------------------


@contextmanager
def board_errors(workstream: str) -> Iterator[None]:
    """A board (`kanban.db`) failure inside as ``state_unknown``; the Trail store raises its own (`TrailUnavailable`)."""
    try:
        yield
    except StateUnknown as exc:
        if exc.workstream is None:
            exc.workstream = workstream
        raise
    except (sqlite3.Error, OSError) as exc:
        raise CardStateUnknown(f"the board kanban.db is {store_problem(exc)} ({exc})", workstream) from None


def _read_board(conn: sqlite3.Connection, workstream: str) -> list[dict[str, Any]]:
    with board_errors(workstream):
        return workstream_tasks(conn, workstream)


def read_state(conn: sqlite3.Connection, workstream: str) -> dict[str, Any]:
    """``{paused, decision, board}`` of ``workstream`` from its newest pause / resume row, checked against board
    ``conn``; `StateUnknown` when it cannot be established. Cards this very spawn created under its lock hold are not
    the Workstream's history. While a resume that recorded its row has not finished (`pause_state`), ``decision`` is
    the pause it resumes and ``resuming`` its resume row. ``board`` is the board the Workstream lives on
    (`recorded_board`), ``None`` for a Workstream the Trail has never seen."""
    tasks = _read_board(conn, workstream)
    row, known, origin_board, has_origin = pause_row(workstream)
    if not known and set(_every_card_id(conn, workstream)) - created_in_this_hold():
        raise CardStateUnknown(f"workstream {workstream!r} has Cards but no Decision Trail entries", workstream)
    board = recorded_board(row, origin_board, has_origin)
    resumed = resumed_pause_id(row) if row is not None else None
    holds = _holds_of(conn, row, tasks) if row is not None and resumed else (set(), set())
    state = settled_state(workstream, row, holds, partial(decision_row, workstream=workstream), open_holds(tasks))
    if "unknown" in state:
        raise CardStateUnknown(state["unknown"], workstream)
    return {**state, "board": board}


def recorded_board(row: Optional[Mapping[str, Any]], origin_board: Optional[str], has_origin: bool) -> Optional[str]:
    """The board a Workstream's Cards live on (owner decision d_26a3bed82418): the one its newest pause / resume row
    recorded, else its origin row's (its start entry, or the board its first Card recorded, `record_board`); ``None``
    while no row names one, so its first Card may be on any board. shortcut: a start entry that predates recorded
    boards means the board Factonio uses when none is named; upgrade when every live start entry records its board."""
    board = row_board(row) or origin_board
    if board is None and has_origin:
        board = os.path.realpath(resolve_kanban_db_path(None))
    return board


def record_board(conn: sqlite3.Connection, workstream: str) -> None:
    """The creation point's origin recorder, run after the gate passed and before the Card commits. A Workstream
    whose Trail names no board yet (no origin or pause row; Arena, Build, Design or Verify creating its first Card)
    records ``conn``'s board in a `WORKSTREAM_BOARD_DECISION` row, once, through the Trail-side compare-and-set
    `claimed_board`: two boards that both passed the gate before either recorded race there, and the loser raises
    `WorkstreamOnOtherBoard`, which rolls its Card back. Any other Card, a start's included, is checked against the
    board the Trail names now; Workstream start then claims its board through the same compare-and-set when it
    appends its own entry (`start_board_claim`)."""
    row, _, origin_board, has_origin = pause_row(workstream)
    if has_origin or row_board(row) is not None or workstream in getattr(_STARTING, "names", ()):
        require_own_board(conn, workstream, {"board": recorded_board(row, origin_board, has_origin)})
        return
    here = board_file(conn)
    log_decision_once(WORKSTREAM_BOARD_DECISION, existing=lambda trail: claimed_board(trail, workstream, here),
                      workstream=workstream, phase="start", why="Board of the Workstream's first Card",
                      evidence={"board": here}, result="recorded")


def claimed_board(trail_conn: sqlite3.Connection, workstream: str, here: Optional[str]) -> Optional[str]:
    """The compare-and-set of a Workstream's board, run inside the Trail append's own ``BEGIN IMMEDIATE`` transaction
    (`log_decision_once`'s ``existing``): `WorkstreamOnOtherBoard` naming both boards when the Trail already records
    a board other than ``here`` (nothing is appended and the caller's Card rolls back), else the id of the origin or
    pause row that already records the Workstream (``None`` when there is none)."""
    row = latest_on(trail_conn, [workstream]).get(workstream)
    origin_board, has_origin = origin_board_on(trail_conn, workstream)
    board = recorded_board(row, origin_board, has_origin)
    if board is not None and board != here:
        raise WorkstreamOnOtherBoard(workstream, board, here)
    found = origin_on(trail_conn, workstream) or row
    return str(found["id"]) if found is not None else None


def start_board_claim(conn: sqlite3.Connection, workstream: str) -> Callable[[sqlite3.Connection], None]:
    """The ``existing`` of Workstream start's own entry: `claimed_board` for ``conn``'s board, appending the entry
    whenever the claim holds (a start always records its entry)."""
    here = board_file(conn)

    def claim(trail_conn: sqlite3.Connection) -> None:
        claimed_board(trail_conn, workstream, here)

    return claim


def resume_decision_id(workstream: str, pause_id: str) -> Optional[str]:
    """The id of the running resume of pause ``pause_id``: the Workstream's newest pause / resume row when it is the
    ``resume_workstream`` row of that pause, else ``None``. Every Card that resume creates is linked to it."""
    row, _, _, _ = pause_row(workstream)
    return str(row["id"]) if row is not None and resumed_pause_id(row) == str(pause_id) else None


def require_own_board(conn: sqlite3.Connection, workstream: str, state: Mapping[str, Any],
                      action: str = "creating a Card") -> None:
    """`WorkstreamOnOtherBoard` unless ``conn`` is the board the Workstream lives on (any board for a new Workstream)."""
    here = board_file(conn)
    if state.get("board") is not None and here != state["board"]:
        raise WorkstreamOnOtherBoard(workstream, str(state["board"]), here, action)


def _holds_of(conn: sqlite3.Connection, row: Mapping[str, Any], tasks: list[dict[str, Any]]
              ) -> tuple[set[str], set[str]]:
    """``(open_hold_pauses, released_hold_pauses)`` on the board resume ``row`` recorded (``conn`` itself, or
    read-only when another)."""
    workstream = str(row["workstream"])
    with _pause_board(conn, row) as held_on, board_errors(workstream):
        return (open_hold_pauses(tasks if held_on is conn else _read_board(held_on, workstream)),
                released_hold_pauses(held_on, workstream))


def card_refusal(conn: sqlite3.Connection, workstream: str, resume_of: Optional[str],
                 card: Optional[Mapping[str, Any]] = None) -> Optional[str]:
    """The pause gate of the single Card creation point, run under `kanban_spawn_lock` on every board: refuses while
    the Workstream is paused, except a Verification Card of the owner's running resume of that very pause
    (``resume_of``, `resume_card_refusal`); raises `WorkstreamOnOtherBoard` on a board the Workstream does not live on, and
    `StateUnknown` when the state cannot be established or the Trail takes no write."""
    state = read_state(conn, workstream)
    require_writable(workstream)  # the Card's Trail rows must be recordable: a read-only or locked Trail is unknown
    require_own_board(conn, workstream, state)  # one board per Workstream, paused or not
    row = state["decision"]
    if state["paused"]:
        if resume_of is not None and str(resume_of) == str(row["id"]):
            return resume_card_refusal(conn, workstream, state, card or {})
        return pause_refusal(workstream, row["id"], "creating a Card")
    if resume_of is not None:
        return f"the resume {resume_of} of workstream {workstream!r} is no longer running: the workstream is not paused"
    return None


def forge_refusal(workstream: str, action: str) -> Optional[str]:
    """The forge gate of publish, land and restack (`register_forge_gate`): the refusal naming the pause decision
    while ``workstream`` is paused, else ``None``; `StateUnknown` by the creation gate's own state read. Reads only:
    it never holds, creates or records anything."""
    with board_errors(workstream), open_board_ro() as conn:
        state = read_state(conn, workstream)
    return pause_refusal(workstream, state["decision"]["id"], action) if state["paused"] else None


def resume_card_refusal(conn: sqlite3.Connection, workstream: str, state: Mapping[str, Any],
                        card: Mapping[str, Any]) -> Optional[str]:
    """Why a Card the owner's resume of the paused ``state`` asks for is refused, ``None`` when it may exist: the
    resume must have recorded its row and still hold the pause open, on the pause's own board, and the Card must be a
    Verification Card created under that pause's open hold Card."""
    row = state["decision"]
    if state.get("resuming") is None:
        return f"no resume of pause {row['id']} of workstream {workstream!r} is running"
    if not on_pause_board(conn, row):
        raise WorkstreamOnOtherBoard(workstream, str(row_board(row)), board_file(conn), "a resume's Card")
    if card_phase(card) not in VERIFY_CARD_PHASES:
        return f"the resume of pause {row['id']} creates only Verification Cards"
    holds = {str(t["id"]) for t in workstream_tasks(conn, workstream)
             if open_hold_pauses([t]) == {str(row["id"])}}
    if not holds & set(card.get("parents") or ()):
        return f"a Card of the resume of pause {row['id']} is created only as a child of that pause's open hold Card"
    return None


_STARTING = threading.local()  # ``names``: Workstreams whose start this thread runs; start claims its own board


@contextmanager
def _starting(workstream: str) -> Iterator[None]:
    names = _STARTING.__dict__.setdefault("names", [])
    names.append(workstream)
    try:
        yield
    finally:
        names.remove(workstream)


@contextmanager
def start_bootstrap(conn: sqlite3.Connection, workstream: str) -> Iterator[None]:
    """Workstream start's state check around its first Card and Trail entry, and the only creator of `trail.db`:
    raises `CardCreationRefused` (paused) or `StateUnknown` unless start may record its entry and create its Card on
    ``conn``. On a fresh install (no `trail.db`, and no Factonio Card or Card of ``workstream`` on the board in any
    status) it creates the empty store first and, when the start then fails before recording a row, removes it again
    (`discard_bootstrap`): a failed start leaves no store behind. A missing Trail beside such Cards is lost state."""
    with store_errors(workstream):
        present = trail_db_exists(resolve_db_path(None))
    if present:
        check_card_creation(conn, workstream)
        with _starting(workstream):
            yield
        return
    with board_errors(workstream):
        lost = conn.execute(f"SELECT 1 FROM tasks WHERE created_by = ? OR assignee = ? OR {KANBAN_WORKSTREAM_COLUMN} = ? "
                            "LIMIT 1", (PLUGIN_ID, WORKER_PROFILE, workstream)).fetchone()
    if lost:
        raise CardStateUnknown("the Decision Trail trail.db is missing while the board holds Factonio Cards, so "
                               "pause state is lost; refusing to start a Workstream", workstream)
    with store_errors(workstream):
        try:
            identity = bootstrap_store()
        except FileExistsError:
            raise CardStateUnknown("the Decision Trail trail.db appeared while this start was creating it; run the "
                                   "start again", workstream) from None
    try:
        check_card_creation(conn, workstream)
        with _starting(workstream):
            yield
    except BaseException:
        discard_bootstrap(identity)
        raise


# --- the hold Card ---------------------------------------------------------------------------------------------------


def _hold_key(conn: sqlite3.Connection, decision_id: str) -> str:
    """The idempotency key of the next hold Card of one pause: Hermes replays a finished Card for a reused key, so a
    hold someone closed during the pause is replaced under a numbered key."""
    base = f"{HOLD_KEY_PREFIX}{decision_id}"
    used = conn.execute("SELECT COUNT(*) FROM tasks WHERE idempotency_key = ? OR idempotency_key LIKE ?",
                        (base, f"{base}:%")).fetchone()[0]
    return base if not used else f"{base}:{used}"


def ensure_hold(conn: sqlite3.Connection, workstream: str, decision_id: str) -> str:
    """The Workstream's open hold Card on ``conn``, created (blocked, unassigned) when it is missing or closed."""
    existing = open_holds(workstream_tasks(conn, workstream))
    if existing:
        return existing[0]
    return str(create_workstream_task(
        conn, workstream=workstream, title=f"[pause] {workstream}"[:120], created_by=PLUGIN_ID, initial_status="blocked",
        idempotency_key=_hold_key(conn, decision_id), workspace_kind="scratch", pause_hold=True,
        body=(f"Factonio holds the queued Cards of Workstream `{workstream}` while it is paused (decision "
              f"`{decision_id}`). Do not complete or archive this Card: run `hermes factonio resume {workstream}`."),
    ))


def hold_cards(conn: sqlite3.Connection, workstream: str, decision_id: str) -> dict[str, str]:
    """Link every holdable Card (never a running one) under the open hold Card, creating it if needed; returns each
    Card Hermes refused to link with its error (one the dispatcher started meanwhile cannot be linked). Whether a
    Card may stay unlinked is decided at the re-read (`unheld_cards`), never here."""
    from hermes_cli import kanban_db

    hold_id = ensure_hold(conn, workstream, decision_id)
    linked = set(kanban_db.child_ids(conn, hold_id))
    refused: dict[str, str] = {}
    for task in holdable(workstream_tasks(conn, workstream)):
        if task["id"] not in linked:
            try:
                kanban_db.link_tasks(conn, hold_id, str(task["id"]))
            except ValueError as exc:
                refused[str(task["id"])] = str(exc)
    return refused


def unheld_cards(held: Iterable[str], tasks: list[dict[str, Any]]) -> list[str]:
    """The Cards of ``tasks`` that are neither running nor finished and not among ``held``: after a hold, any such
    Card could start once the pause is recorded."""
    covered = set(held)
    return [str(t["id"]) for t in holdable(tasks) if str(t["id"]) not in covered]


def undo_hold(conn: sqlite3.Connection, holds: Iterable[str]) -> None:
    """Unlink every Card under each of ``holds`` (Hermes re-gates them), then archive the hold Card; raises
    ``RuntimeError`` unless the board then shows each hold archived with no Card under it."""
    from hermes_cli import kanban_db

    for hold_id in holds:
        for child in kanban_db.child_ids(conn, hold_id):
            kanban_db.unlink_tasks(conn, hold_id, child)
        kanban_db.archive_task(conn, hold_id)
        task = kanban_db.get_task(conn, hold_id)
        left = kanban_db.child_ids(conn, hold_id)
        if task is None or task.status != "archived" or left:
            raise RuntimeError(f"hold Card {hold_id} is {task.status if task else 'missing'} with "
                               f"{len(left)} Card(s) still under it")


def undo_first_hold(conn: sqlite3.Connection, workstream: str, decision_id: str, hold: Optional[str],
                     cause: Optional[StateUnknown]) -> None:
    """The one rollback of a first pause that recorded no row: undo its hold Card (``hold``, else the open hold
    Cards keyed to ``decision_id``), check the board shows it undone, then raise ``cause`` (``state_unknown``, naming
    the store that failed). When the undo fails, `StateUnknown` names the hold left open: with no pause row, every
    state read fails closed on it until the owner archives it."""
    holds: list[str] = [hold] if hold else []
    try:
        if not holds:
            holds = [str(t["id"]) for t in workstream_tasks(conn, workstream) if open_hold_pauses([t]) == {decision_id}]
        undo_hold(conn, holds)
    except Exception as exc:
        named = ", ".join(holds) or f"keyed to pause {decision_id}"
        raise CardStateUnknown(f"{cause or 'the pause was not recorded'}, and undoing the hold failed ({exc}): hold "
                               f"Card {named} stays open with no pause recorded; the owner must archive it",
                               workstream) from None
    if cause is not None:
        if cause.workstream is None:
            cause.workstream = workstream
        raise cause


# --- read-only status ------------------------------------------------------------------------------------------------


def _local_head(workspace: Any) -> Optional[str]:
    from ..repos.git_ops import verify_commit

    if not isinstance(workspace, str) or not Path(workspace).is_dir():
        return None
    try:
        return verify_commit(Path(workspace), "HEAD")
    except Exception:
        return None


def running_cards(conn: sqlite3.Connection, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every running work Card with its phase and the branch and head it works on: its workspace first, else the
    target the orchestrator stamped on the Card (a Verify Card's local target or ``- Expected HEAD SHA:``) or its
    run handoffs recorded."""
    running = [t for t in work_cards(tasks) if t["status"] == "running"]
    runs = load_runs_by_task(conn, [str(t["id"]) for t in running]) if running else {}
    out = []
    for t in running:
        stamped = recorded_target(t, list(runs.get(str(t["id"])) or []))
        out.append({"card_id": t["id"], "phase": card_phase(t), "title": t["title"],
                    "branch": t.get("branch_name") or stamped["branch"],
                    "head_sha": _local_head(t.get("workspace_path")) or stamped["head_sha"]})
    return out


def recorded_target(task: Mapping[str, Any], runs: list[dict[str, Any]]) -> dict[str, Any]:
    """``{branch, head_sha}`` a Card's trusted stamps or run handoffs record (``None`` each when they record none)."""
    pr, local = card_targets(dict(task), runs)
    handoff = next((m for m in (parse_json_dict(r.get("metadata")) for r in reversed(runs)) if m.get("head_sha")), {})
    head = (local or {}).get("head_sha") or card_expected_head(task) or handoff.get("head_sha")
    return {"branch": (local or {}).get("branch") or (handoff.get("branch") if isinstance(handoff.get("branch"), str)
                                                       else None),
            "head_sha": str(head).lower() if is_full_sha(head) else None, "pr_number": (pr or {}).get("number")}


def forge_rows(workstream: str, active_pause: Optional[str]) -> list[dict[str, Any]]:
    """Every forge write the Trail records as sent for ``workstream`` since its latest finished resume
    (`forge_window_start`; all of them when it never finished one), whether or not a Card is running now: what a
    pause cannot recall. ``active_pause``: the pause in force (`read_state`), ``None`` when not paused. Dry runs and
    refused or failed attempts sent nothing and are left out."""
    resumes = query_decisions_by_name(RESUME_WORKSTREAM_DECISION, workstream=workstream)
    since = forge_window_start(resumes, active_pause)
    rows = [r for name in FORGE_DECISIONS for r in query_decisions_by_name(name, workstream=workstream)]
    return forge_operations(rows, since)


@contextmanager
def _pause_board(conn: sqlite3.Connection, row: Mapping[str, Any]) -> Iterator[sqlite3.Connection]:
    """``conn`` when it is the pause's board, else a read-only connection to the board the pause recorded."""
    if on_pause_board(conn, row):
        yield conn
        return
    try:
        other = open_kanban_ro(str(row_board(row)), strict=True)
    except sqlite3.Error as exc:
        raise BoardUnavailable(f"the board that holds the pause is unreadable ({exc})") from None
    if other is None:
        raise BoardUnavailable("the board that holds the pause is missing")
    with closing(other):
        other.row_factory = sqlite3.Row
        yield other


def pause_snapshot(workstream: str, *, board: Optional[str] = None) -> Optional[dict[str, Any]]:
    """The summary of `governed_pause_snapshot`."""
    return governed_pause_snapshot(workstream, board=board)[0]


def governed_pause_snapshot(workstream: str, *, board: Optional[str] = None
                            ) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """``(summary, governing board)`` of a paused Workstream, ``(None, None)`` when it is not paused. The summary:
    ``decision_id``, ``paused_at_ms``, ``actor``, ``why``, ``running``, ``held``, ``forge_operations``,
    ``review_href`` (no ``pending_decisions``), its Cards read on the governing board: the real path of the board the
    pause recorded, whichever board the caller names, where the caller counts the pending decisions too. Reads only;
    `StateUnknown` when the state cannot be established, by the same store checks as pause, resume and Card creation
    (a store that refuses writes is unknown too)."""
    with board_errors(workstream), open_board_ro(board) as conn:
        require_writable(workstream)
        state = read_state(conn, workstream)
        row = state["decision"]
        if not state["paused"]:
            return None, None
        with _pause_board(conn, row) as held_on:
            tasks = _read_board(held_on, workstream)
            held = held_ids(held_on, tasks)
            running = running_cards(held_on, tasks)
        governing = row_board(row) or board_file(conn)
        with store_errors(workstream):
            forge = forge_rows(workstream, str(row["id"]))  # read now: a send reported after the pause is listed too
    return {"decision_id": row["id"], "paused_at_ms": int(parse_iso(str(row["ts"])).timestamp() * 1000),
            "actor": row.get("actor"), "why": row.get("why"), "running": running, "held": held,
            "forge_operations": forge, "review_href": review_href(workstream)}, governing


def listed_states(workstreams: Sequence[str], *, board: Optional[str] = None) -> dict[str, Optional[bool]]:
    """`governed_pause_snapshot`'s answer (`listed_state`) for every row of a `/v2` list page, never per Workstream: the
    store checks once, one chunked hold Card query on this board and each other board a row's pause recorded, and one
    Trail snapshot (the rows and the pauses resumes name), read `guarded_ro`. A failed check or read raises."""
    names, path = list(workstreams), resolve_kanban_db_path(board)
    board_health(path)
    require_writable()
    here, holds = listed_holds(path, names)
    if holds is None:
        raise BoardUnavailable(f"the board {path.name} is missing or unreadable")
    with guarded_ro(resolve_db_path(None), lambda p, immutable: query_trail_ro(p, immutable=immutable)) as trail_conn, \
            read_trail_snapshot(trail_conn):
        if trail_conn is None:
            return dict.fromkeys(names)
        histories, known = histories_on(trail_conn, names)
        heads = {ws: rows[0] for ws, rows in histories.items() if rows}
        pauses = rows_by_id_on(trail_conn, {str(resumed_pause_id(r)) for r in heads.values() if resumed_pause_id(r)})
    on = {ws: row_board(r) or here for ws, r in heads.items()}
    held = {b: holds if b == here else listed_holds(Path(str(b)), names)[1] for b in {*on.values(), here}}
    held_on = {ws: None if (h := held[on.get(ws, here)]) is None else h.get(ws, []) for ws in names}
    return {ws: listed_state(ws, heads.get(ws), ws in known, holds.get(ws, []), held_on[ws], pauses.get) for ws in names}
