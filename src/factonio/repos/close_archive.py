"""Atomic, fail-closed Change close/supersede (``close_change`` rows) and workstream archive (``archive_workstream``).

Pure planning (``plan_workstream_archive``, ``plan_pr_close_scope``, ``_validate_close_pr_inputs``) decides
the scope; the shell pre-reads ``kanban.db`` strictly read-only, calls ``gh`` through the package facade
seam, and archives cards through Hermes's ``kanban_db.archive_task``, refusing if any scoped card is
``running``. An absent ``kanban.db`` is never created.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote

from ..config.config import get_repo
from ..metrics import card_targets, classify_phase
from ..foundation.store_kanban import (
    KANBAN_WORKSTREAM_COLUMN,
    WORKSTREAM_SELECT,
    chunked_in_query,
    open_kanban_ro,
    resolve_kanban_db_path,
    select_list,
    table_columns,
)
from ..foundation.validators import (
    normalize_repo, validate_default_branch, validate_full_sha, validate_workstream_slug,
)
from ..foundation.vocabulary import CLOSE_CHANGE_REASONS, PAUSE_HOLD_KEY_PREFIX, WORKER_PROFILE, scrub_loosening_hints
from ..foundation.ports import CloseChangeReq, CloseChangeResult
from .forge import FORGE_ERRORS, entry_checkout, inspect_forge_change, is_github, repo_forge, repo_identity
from .git_ops import gh_api_args, gh_call_kwargs, gh_repo_arg, is_local_only_repo, local_only_error, repo_host
from .worktree_housekeeping import prune_owned_worktree_metadata  # direct edge keeps the engine below `worktrees` (SDP)
from .worktree_ownership import WorktreeCleanup, empty_cleanup, note_error
from .worktrees import housekeep_branch, sweep_archived_cards

# Patch seams (`factonio.repos._run_gh`, `_require_clean_str`) resolve through the package facade at call time.
_facade = sys.modules[__package__]

TaskRuns = Sequence[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]]

_TASK_COLUMNS = ("id", "title", "assignee", "status", "workstream", "skills", "body", "result", "created_at",
                 "workspace_path", "branch_name")
_DB_ERRORS = (sqlite3.Error, OSError, RuntimeError)


# --- pure core ---------------------------------------------------------------------------------------------


def _card_id(task: Mapping[str, Any]) -> str:
    return str(task.get("id") or "")


def _card_workstream(task: Mapping[str, Any]) -> str:
    workstream = task.get("workstream")
    return workstream.strip() if isinstance(workstream, str) else ""


def _is_worker_card(task: Mapping[str, Any]) -> bool:
    return task.get("assignee") == WORKER_PROFILE and bool(_card_id(task))


def _is_live_worker_card(task: Mapping[str, Any]) -> bool:
    return _is_worker_card(task) and task.get("status") != "archived"


def _partition(tasks: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    """``(running_card_ids, archivable_card_ids)`` of the non-archived ``tasks``, each sorted."""
    running = {_card_id(t) for t in tasks if t.get("status") == "running"}
    archivable = {_card_id(t) for t in tasks if t.get("status") not in ("running", "archived")} - running
    return sorted(running), sorted(archivable)


def plan_workstream_archive(workstream: str, tasks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Pure: archive plan for ``workstream`` over Kanban task rows (only its ``WORKER_PROFILE`` cards count).

    Any ``running`` card refuses the whole archive; all cards already ``archived`` is idempotent success.
    """
    scoped = [
        t for t in tasks
        if t.get("assignee") == WORKER_PROFILE and _card_workstream(t) == workstream and _card_id(t)
    ]
    running, archivable = _partition(scoped)
    total = len({_card_id(t) for t in scoped})
    return {
        "workstream": workstream,
        "total_cards": total,
        "running_card_ids": running,
        "archivable_card_ids": archivable,
        "not_found": total == 0,
        "refused": bool(running),
        "already_archived": total > 0 and not running and not archivable,
    }


def _targets_pr(task: Mapping[str, Any], runs: Sequence[Mapping[str, Any]], repo: str, number: int) -> bool:
    pr, _local = card_targets(dict(task), [dict(r) for r in runs])
    return pr is not None and bool(pr) and str(pr.get("repo") or "").lower() == repo and pr.get("number") == number


def _created_at(task: Mapping[str, Any]) -> float:
    ts = task.get("created_at")
    return float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts == ts else 0.0


def _newest_card(tasks: Sequence[Mapping[str, Any]]) -> Optional[str]:
    impls = [t for t in tasks if classify_phase(dict(t)) == "build"]
    pool = impls or list(tasks)
    if not pool:
        return None
    return _card_id(max(pool, key=lambda t: (_created_at(t), _card_id(t)))) or None


def _resolve_scope_workstream(matches: Sequence[Mapping[str, Any]], workstream: Optional[str]) -> tuple[Optional[str], str]:
    """``(workstream, error)``: an explicit workstream wins; a blank one is inferred only when unambiguous."""
    if workstream:
        return workstream, ""
    workstreams = sorted({_card_workstream(t) for t in matches if _card_workstream(t)})
    if len(workstreams) > 1:
        return None, f"cards in {len(workstreams)} workstreams target this PR; pass workstream explicitly"
    return (workstreams[0] if workstreams else None), ""


def plan_pr_close_scope(
    repo: str,
    pr_number: int,
    task_runs: TaskRuns,
    *,
    workstream: Optional[str],
    archive_workstream: bool,
    card_id: Optional[str] = None,
) -> dict[str, Any]:
    """Pure: which non-archived ``WORKER_PROFILE`` cards closing ``repo#pr_number`` archives.

    Identity: every ``WORKER_PROFILE`` card targeting the PR (``card_targets``, repo case-insensitive),
    archived ones included, so a retry after an earlier close still resolves the same workstream. It is
    restricted to an explicit ``workstream``; a blank workstream is inferred only when exactly one workstream
    matches (several refuse). Mutation: only live (non-archived) cards — the live PR cards, or with
    ``archive_workstream`` every live card of the resolved workstream (no resolvable workstream refuses).
    Any ``running`` card in that live scope refuses.
    """
    target = repo.strip().lower()
    matches = [t for t, runs in task_runs if _is_worker_card(t) and _targets_pr(t, runs, target, pr_number)]
    if workstream:
        matches = [t for t in matches if _card_workstream(t) == workstream]
    resolved, error = _resolve_scope_workstream(matches, workstream)
    if not error and archive_workstream and not resolved:
        error = "archive_workstream needs a workstream: pass one or close a PR whose cards name exactly one workstream"
    if archive_workstream and resolved:
        scoped = [t for t, _runs in task_runs if _is_live_worker_card(t) and _card_workstream(t) == resolved]
    else:
        scoped = [t for t in matches if _is_live_worker_card(t)]
    running, archivable = _partition(scoped) if not error else ([], [])
    return {
        "workstream": resolved,
        "card_id": card_id or _newest_card(matches),
        "matched_card_ids": sorted({_card_id(t) for t in matches}),
        "running_card_ids": running,
        "archivable_card_ids": archivable,
        "archivable_card_workstreams": {_card_id(t): _card_workstream(t) for t in scoped if _card_id(t) in archivable},
        "refused": bool(error or running),
        "error": error or (f"running card(s) in scope: {', '.join(running)}" if running else ""),
    }


def _strict_pr(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be a positive integer; got {value!r}")
    return value


def _strict_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean; got {type(value).__name__}")
    return value


def _clean_optional(value: Any, field: str) -> Optional[str]:
    if value is None:
        return None
    _facade._require_clean_str(value, field, non_empty=True)
    return str(value).strip()


def _validate_superseded_by(reason: str, superseded_by_pr: Any, pr_number: int) -> Optional[int]:
    if superseded_by_pr is None:
        return None
    if reason == "abandoned":
        raise ValueError("superseded_by_pr is only valid with reason 'superseded'")
    number = _strict_pr(superseded_by_pr, "superseded_by_pr")
    if number == pr_number:
        raise ValueError("superseded_by_pr must differ from pr_number")
    return number


def _validate_close_pr_inputs(
    repo_spec: Any,
    pr_number: Any,
    *,
    reason: Any,
    superseded_by_pr: Any,
    delete_branch: Any,
    archive_workstream: Any,
    workstream: Any,
    card_id: Any,
    why: Any,
    actor: Any,
) -> dict[str, Any]:
    """Pure: strictly validated ``close_pr`` inputs (``ValueError`` on any bad value, never coerced)."""
    _facade._require_clean_str(repo_spec, "repo", non_empty=True)
    number = _strict_pr(pr_number, "pr_number")
    if not isinstance(reason, str) or reason not in CLOSE_CHANGE_REASONS:
        raise ValueError(f"reason must be one of {', '.join(CLOSE_CHANGE_REASONS)}; got {reason!r}")
    return {
        "repo_spec": str(repo_spec).strip(),
        "pr_number": number,
        "reason": reason,
        "superseded_by_pr": _validate_superseded_by(reason, superseded_by_pr, number),
        "delete_branch": _strict_bool(delete_branch, "delete_branch"),
        "archive_workstream": _strict_bool(archive_workstream, "archive_workstream"),
        "workstream": validate_workstream_slug(workstream) if workstream is not None else None,
        "card_id": _clean_optional(card_id, "card_id"),
        "why": _clean_optional(why, "why"),
        "actor": _clean_optional(actor, "actor") or "orchestrator",
    }


# --- read-only kanban.db access -------------------------------------------------------------------------


def _db_path(db_path: Optional[Path], board: Optional[str]) -> Path:
    return Path(db_path) if db_path is not None else resolve_kanban_db_path(board)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    # Unlike `table_columns`, this raises on a corrupt file instead of reading it as empty.
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _read_worker_cards(db_path: Path, *, workstream: Optional[str]) -> Optional[list[tuple[dict[str, Any], list[dict[str, Any]]]]]:
    """Strict read-only ``(task, runs)`` pairs of ``WORKER_PROFILE`` cards; ``None`` when ``kanban.db`` is absent.

    Raises ``sqlite3.Error`` / ``OSError`` for an unreadable, non-regular or corrupt board.
    """
    conn = open_kanban_ro(db_path, strict=True)
    if conn is None:
        return None
    with closing(conn):
        if not _has_table(conn, "tasks"):
            return []
        cols = select_list(_TASK_COLUMNS, table_columns(conn, "tasks"))
        where, params = "assignee = ?", [WORKER_PROFILE]
        if workstream is not None:
            where, params = where + f" AND {KANBAN_WORKSTREAM_COLUMN} = ?", [*params, workstream]
        tasks = [dict(r) for r in conn.execute(f"SELECT {cols} FROM tasks WHERE {where}", params).fetchall()]
        runs: dict[str, list[dict[str, Any]]] = {}
        if tasks and _has_table(conn, "task_runs"):
            for r in chunked_in_query(
                conn, "SELECT task_id, metadata FROM task_runs WHERE task_id IN ({placeholders}) ORDER BY id ASC",
                [t["id"] for t in tasks],
            ):
                runs.setdefault(str(r["task_id"]), []).append(dict(r))
    return [(t, runs.get(str(t["id"]), [])) for t in tasks]


# --- archive shell -----------------------------------------------------------------------------------


def owned_scope_rows(rows: Sequence[Mapping[str, Any]], card_workstreams: Mapping[str, str]) -> list[Mapping[str, Any]]:
    """Pure: the re-selected rows still owned by the workstream each card had at preflight (drifted cards drop)."""
    return [r for r in rows if _card_id(r) in card_workstreams and _card_workstream(r) == card_workstreams[_card_id(r)]]


def _scope_rows(
    conn: sqlite3.Connection, workstream: Optional[str], card_workstreams: Optional[Mapping[str, str]],
) -> list[Mapping[str, Any]]:
    if card_workstreams is None:
        return conn.execute(
            f"SELECT id, status FROM tasks WHERE {KANBAN_WORKSTREAM_COLUMN} = ? AND assignee = ?", (workstream, WORKER_PROFILE)
        ).fetchall()
    rows = chunked_in_query(
        conn, f"SELECT id, status, {WORKSTREAM_SELECT} FROM tasks WHERE assignee = ? AND id IN ({{placeholders}})",
        list(card_workstreams), prefix_params=(WORKER_PROFILE,),
    )
    return owned_scope_rows([dict(r) for r in rows], card_workstreams)


def _committed_archived(conn: sqlite3.Connection, card_id: str) -> bool:
    """Whether ``card_id`` is durably ``archived``; a secondary DB error reads as not archived."""
    try:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (card_id,)).fetchone()
    except _DB_ERRORS:
        return False
    return row is not None and row["status"] == "archived"


def _archive_one(kanban_db: ModuleType, conn: sqlite3.Connection, card_id: str, archived: list[str]) -> None:
    """``archive_task`` one card, appending it to ``archived`` once its archive is committed.

    ``archive_task`` commits the status flip before its ready promotion and workspace cleanup, so on a
    ``sqlite3.Error`` / ``OSError`` the card is reconciled against the board before the error propagates.
    """
    try:
        done = kanban_db.archive_task(conn, card_id)
    except _DB_ERRORS:
        if _committed_archived(conn, card_id):
            archived.append(card_id)
        raise
    if done:
        archived.append(card_id)


def _archive_owned(
    kanban_db: ModuleType, conn: sqlite3.Connection, owners: Mapping[str, str], archived: list[str],
) -> list[str]:
    """Archive each still-owned card, appending to ``archived``; ``[card_id]`` of the first card found ``running``.

    Each card is rechecked live right before its ``archive_task``: one that vanished, is archived, was
    reassigned or moved to another workstream is skipped untouched (whatever its status there); a still-owned
    ``running`` one stops the loop and refuses the rest. Nothing but ``archive_task`` ever writes (no
    ``assign_task``, no direct SQL).
    """
    for card_id, owner in owners.items():
        row = conn.execute(f"SELECT status, assignee, {WORKSTREAM_SELECT} FROM tasks WHERE id = ?", (card_id,)).fetchone()
        if row is None or row["status"] == "archived" or row["assignee"] != WORKER_PROFILE:
            continue
        if _card_workstream(dict(row)) != owner:
            continue
        if row["status"] == "running":
            return [card_id]
        _archive_one(kanban_db, conn, card_id, archived)
    return []


def _archive_holds(kanban_db: ModuleType, conn: sqlite3.Connection, workstream: str) -> list[str]:
    """Archive the Workstream's open pause hold Cards (unassigned, keyed `PAUSE_HOLD_KEY_PREFIX`), returning them.
    Run only after every other Card of the Workstream is archived: archiving a hold first would release the Cards it
    holds, so a dispatcher tick could start one before its own archive."""
    rows = conn.execute(f"SELECT id FROM tasks WHERE {KANBAN_WORKSTREAM_COLUMN} = ? AND COALESCE(assignee, '') = '' "
                        "AND substr(idempotency_key, 1, ?) = ? AND status NOT IN ('done', 'archived') ORDER BY rowid",
                        (workstream, len(PAUSE_HOLD_KEY_PREFIX), PAUSE_HOLD_KEY_PREFIX)).fetchall()
    archived: list[str] = []
    for row in rows:
        _archive_one(kanban_db, conn, str(row["id"]), archived)
    return archived


def _archive_cards(
    db_path: Path, *, workstream: Optional[str], card_workstreams: Optional[Mapping[str, str]],
) -> dict[str, Any]:
    """Archive the scope through Hermes's public ``kanban_db.archive_task`` only, fail closed on ``running``.

    The scope is ``card_workstreams`` (card id -> workstream seen at preflight, ``""`` for workstream-less) or, when
    ``None``, every card of ``workstream``. It is re-selected live (dropping cards whose workstream drifted) and any
    ``running`` card refuses with zero writes. Each archivable card is then rechecked live right before its
    ``archive_task`` (status flip, ``archived`` event, ready promotion, workspace cleanup): a missing,
    archived, reassigned or moved card is skipped untouched, a still-owned card found ``running`` stops the
    loop (``refused``, earlier archives kept and reported). A ``sqlite3.Error`` / ``OSError`` mid-loop returns
    ``db_error`` with the cards durably archived so far (including one whose ``archive_task`` committed
    before failing); a retry archives the rest.

    shortcut: the recheck and ``archive_task`` are separate transactions, so a claim landing in between can
    still be archived. Closing that window (an atomic cross-card archive, or a conditional "archive only if
    not running / still owned" precondition) needs Hermes Core ``kanban_db.archive_task`` support: raw SQL
    writes to the Kanban tasks table are forbidden here and ``write_txn`` forbids nesting. The caller records reason /
    actor in ``trail.db``. Never creates an absent ``kanban.db``.
    """
    out: dict[str, Any] = {
        "archived_card_ids": [], "running_card_ids": [], "refused": False, "db_error": False, "error": "",
    }
    if not db_path.is_file():
        return out
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect_closing

    archived: list[str] = []
    with connect_closing(db_path=db_path) as conn:
        rows = [{"id": str(r["id"]), "status": r["status"]} for r in _scope_rows(conn, workstream, card_workstreams)]
        running, archivable = _partition(rows)
        owners = {c: card_workstreams[c] if card_workstreams is not None else str(workstream or "") for c in archivable}
        if not running:
            try:
                running = _archive_owned(kanban_db, conn, owners, archived)
                if not running and card_workstreams is None:
                    out["archived_hold_ids"] = _archive_holds(kanban_db, conn, str(workstream or ""))
            except _DB_ERRORS as exc:
                return {**out, "archived_card_ids": archived, "db_error": True, "error": str(exc)}
    if running:
        return {**out, "archived_card_ids": archived, "running_card_ids": running, "refused": True,
                "error": f"running card(s) in scope: {', '.join(running)}"}
    return {**out, "archived_card_ids": archived}


def _archive_outcome(path: Path, *, workstream: Optional[str], card_workstreams: Optional[Mapping[str, str]]) -> dict[str, Any]:
    """``_archive_cards``, folding a connect-time ``kanban.db`` failure into the same ``db_error`` shape."""
    try:
        return _archive_cards(path, workstream=workstream, card_workstreams=card_workstreams)
    except _DB_ERRORS as exc:
        return {"archived_card_ids": [], "running_card_ids": [], "refused": False, "db_error": True, "error": str(exc)}


# --- trail ---------------------------------------------------------------------------------------------


def _record(decision: str, *, phase: str, repo_slug: str, why: str, fallback: str, evidence: dict[str, Any],
            result: str, workstream: Optional[str], card_id: Optional[str], actor: str) -> None:
    from ..trail import best_effort, record_transition

    with best_effort():
        record_transition(
            decision, repo_slug=repo_slug, phase=phase, why=scrub_loosening_hints(why, fallback)[:500],
            evidence=evidence, result=result, workstream=workstream or "", card_id=card_id or "", actor=actor,
        )


def _echo(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return value[:200].encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


# --- implicit worktree cleanup (after the primary operation succeeded; never flips it) --------------------


def _cleanup_failed(error: Any) -> WorktreeCleanup:
    out = empty_cleanup()
    note_error(out, None, None, None, error)
    return out


def _isolated_cleanup(cleanup: Callable[[], WorktreeCleanup]) -> WorktreeCleanup:
    try:
        return cleanup()
    except Exception as exc:  # the Change is closed / the cards are archived already: report only
        return _cleanup_failed(exc)


def _with_cleanup(evidence: dict[str, Any], res: Mapping[str, Any]) -> dict[str, Any]:
    if "worktree_cleanup" in res:
        evidence["worktree_cleanup"] = res["worktree_cleanup"]
    return evidence


# --- archive_workstream ---------------------------------------------------------------------------------


def _archive_result(workstream: Any) -> dict[str, Any]:
    return {
        "ok": False, "archived": False, "already_archived": False, "not_found": False, "refused": False,
        "db_error": False, "workstream": _echo(workstream), "repo": None, "archived_count": 0, "archived_card_ids": [],
        "running_card_ids": [], "pr_numbers": [], "error": None,
    }


def _validate_archive_inputs(workstream: Any, why: Any, repo_spec: Any, actor: Any) -> tuple[str, Optional[str], Optional[str], str]:
    clean_workstream = validate_workstream_slug(workstream)
    return (
        clean_workstream,
        _clean_optional(why, "why"),
        _clean_optional(repo_spec, "repo"),
        _clean_optional(actor, "actor") or "orchestrator",
    )


def _card_targets(cards: TaskRuns) -> tuple[list[int], list[str]]:
    """``(pr_numbers, repos)`` the cards target: PR numbers, and repos named by PR or local-branch targets."""
    numbers: set[int] = set()
    repos: set[str] = set()
    for t, runs in cards:
        pr, local = card_targets(dict(t), [dict(r) for r in runs])
        if pr and isinstance(pr.get("number"), int) and not isinstance(pr.get("number"), bool):
            numbers.add(pr["number"])
        for target in (pr, local):
            repo = target.get("repo") if target else None
            if isinstance(repo, str) and repo.strip():
                repos.add(repo.strip())
    return sorted(numbers), sorted(repos)


def _canonical_repo(repo_spec: str) -> Optional[str]:
    entry = get_repo(repo_spec)
    if entry and isinstance(entry.get("repo"), str) and entry["repo"].strip():
        return str(entry["repo"])
    try:
        return normalize_repo(repo_spec)[0]
    except ValueError:
        return None


def _workstream_repo(workstream: str, repo_spec: Optional[str], repos: list[str]) -> Optional[str]:
    """Read-only: explicit repo, else the single repo the cards' PR / local targets name, else the trail start row."""
    if repo_spec:
        return _canonical_repo(repo_spec) or repo_spec
    if len(repos) == 1:
        return repos[0]
    from ..trail import workstream_repos_from_trail

    return workstream_repos_from_trail([workstream]).get(workstream)


def _record_archive(res: dict[str, Any], *, result: str, why: Optional[str], actor: str) -> None:
    count = int(res["archived_count"])
    default = (
        f"Archived {count} card(s) in workstream {res['workstream']}" if result == "archived"
        else str(res.get("error") or "archive refused")
    )
    _record(
        "archive_workstream", phase="gate", repo_slug=str(res.get("repo") or ""),
        why=f"{default}: {why}" if why else default, fallback=f"workstream {result}",
        evidence=_with_cleanup({
            "workstream": res["workstream"], "archived_card_ids": res["archived_card_ids"], "archived_count": count,
            "running_card_ids": res["running_card_ids"], "change_ids": res["pr_numbers"],
            **({"archived_hold_ids": res["archived_hold_ids"]} if res.get("archived_hold_ids") else {}),
            "gate": {"check": "no_running_cards", "archived_count": count, "running_count": len(res["running_card_ids"])},
        }, res),
        result=result, workstream=res["workstream"], card_id=None, actor=actor,
    )


def _refuse_running(res: dict[str, Any], running: list[str], *, why: Optional[str], actor: str, record_trail: bool) -> dict[str, Any]:
    res.update(refused=True, running_card_ids=running,
               error=f"Refusing to archive: running card(s) {', '.join(running)}; wait for them to finish")
    if record_trail:
        _record_archive(res, result="refused", why=why, actor=actor)
    return res


def _archive_cleanup(res: Mapping[str, Any], cards: TaskRuns, path: Path, board: Optional[str]) -> WorktreeCleanup:
    """Sweep every archived Factonio card of the workstream (newly or previously archived, so a rerun retries held
    items) in ``res["repo"]``'s checkout; cards are matched by ``workspace_path`` / ``branch_name``."""
    entry = get_repo(res["repo"]) if res.get("repo") else None
    if entry is None:
        return _cleanup_failed("the workstream's repository is unresolvable or not registered")
    done = set(res["archived_card_ids"])
    rows = [{**t, "status": "archived"} if _card_id(t) in done else dict(t) for t, _runs in cards]
    return sweep_archived_cards(entry, rows, kanban_db_path=path, board=board)


def _archive_planned(
    res: dict[str, Any], path: Path, sweep: Callable[[Mapping[str, Any]], WorktreeCleanup], *,
    why: Optional[str], actor: str, record_trail: bool,
) -> dict[str, Any]:
    outcome = _archive_outcome(path, workstream=res["workstream"], card_workstreams=None)  # a pause hold goes last
    archived = outcome["archived_card_ids"]
    res.update(archived_card_ids=archived, archived_count=len(archived))
    if outcome.get("archived_hold_ids"):
        res["archived_hold_ids"] = outcome["archived_hold_ids"]
    if outcome["db_error"]:
        res.update(db_error=True, error=f"kanban.db archive failed after {len(archived)} card(s): {outcome['error']}")
        if record_trail:
            _record_archive(res, result="error", why=why, actor=actor)
        return res
    if outcome["refused"]:
        return _refuse_running(res, outcome["running_card_ids"], why=why, actor=actor, record_trail=record_trail)
    res.update(ok=True, archived=True, already_archived=not archived)
    res["worktree_cleanup"] = _isolated_cleanup(lambda: sweep(res))
    if (archived or res.get("archived_hold_ids")) and record_trail:
        _record_archive(res, result="archived", why=why, actor=actor)
    return res


def archive_workstream(
    workstream: str,
    *,
    why: Optional[str] = None,
    repo_spec: Optional[str] = None,
    actor: str = "orchestrator",
    board: Optional[str] = None,
    db_path: Optional[Path] = None,
    record_trail: bool = True,
) -> dict[str, Any]:
    """Archive every non-archived Factonio card of ``workstream`` (fail closed on any ``running`` card).

    ``not_found`` when ``kanban.db`` is absent (never created) or holds no Factonio card for ``workstream``;
    ``db_error`` when it is unreadable or corrupt; idempotent ``already_archived`` when nothing is left.
    Archiving, running-card refusals and mid-archive ``db_error`` failures (reporting the cards archived
    so far) append one ``archive_workstream`` row (phase ``gate``). Once archived (or already archived) the
    workstream's archived cards are swept (`sweep_archived_cards`) into ``worktree_cleanup``, also in that row. A
    paused Workstream's open hold Card is archived last, once every other Card is (``archived_hold_ids``).
    """
    res = _archive_result(workstream)
    try:
        clean_workstream, clean_why, clean_repo, clean_actor = _validate_archive_inputs(workstream, why, repo_spec, actor)
    except ValueError as exc:
        return {**res, "error": str(exc)}
    res["workstream"] = clean_workstream
    path = _db_path(db_path, board)
    try:
        cards = _read_worker_cards(path, workstream=clean_workstream)
    except _DB_ERRORS as exc:
        return {**res, "db_error": True, "error": f"kanban.db is unreadable: {exc}"}
    plan = plan_workstream_archive(clean_workstream, [t for t, _runs in cards or []])
    if cards is None or plan["not_found"]:
        return {**res, "not_found": True, "error": f"No Factonio cards found for workstream {clean_workstream!r}"}
    res["pr_numbers"], repos = _card_targets(cards)
    res["repo"] = _workstream_repo(clean_workstream, clean_repo, repos)
    if plan["refused"]:
        return _refuse_running(res, plan["running_card_ids"], why=clean_why, actor=clean_actor, record_trail=record_trail)

    def sweep(done: Mapping[str, Any]) -> WorktreeCleanup:
        return _archive_cleanup(done, cards or [], path, board)

    return _archive_planned(res, path, sweep, why=clean_why, actor=clean_actor, record_trail=record_trail)


# --- close_pr -------------------------------------------------------------------------------------------


def _close_result(repo_spec: Any, pr_number: Any, reason: Any, superseded_by_pr: Any) -> dict[str, Any]:
    return {
        "ok": False, "closed": False, "pr_closed": False, "pr_already_closed": False, "refused": False,
        "db_error": False, "repo": _echo(repo_spec),
        "pr_number": pr_number if isinstance(pr_number, int) and not isinstance(pr_number, bool) else None,
        "reason": reason if reason in CLOSE_CHANGE_REASONS else None,
        "superseded_by_pr": superseded_by_pr if isinstance(superseded_by_pr, int) and not isinstance(superseded_by_pr, bool) else None,
        "url": None, "head_sha": None, "state": None, "delete_branch": False, "archive_workstream": False,
        "workstream": None, "card_id": None, "archived_card_ids": [], "archived_count": 0, "running_card_ids": [],
        "error": None,
    }


class _CloseRun:
    """One close attempt: shared result dict plus its single ``close_change`` trail row on finish."""

    def __init__(self, res: dict[str, Any], *, why: Optional[str], actor: str, record_trail: bool) -> None:
        self.res, self.why, self.actor, self.record_trail = res, why, actor, record_trail
        self.scope: dict[str, Any] = {}
        self.head: tuple[str, bool] = ("", False)  # (head branch, provably same-repository) once read back CLOSED

    def finish(self, outcome: str, check: str, error: Optional[str] = None) -> dict[str, Any]:
        res = self.res
        if error:
            res["error"] = error
        res["refused"] = outcome == "refused"
        res["ok"] = outcome in CLOSE_CHANGE_REASONS
        res["closed"] = res["ok"]
        if self.record_trail:
            self._record(outcome, check)
        return res

    def _record(self, outcome: str, check: str) -> None:
        res = self.res
        if outcome in CLOSE_CHANGE_REASONS:
            sup = f" by #{res['superseded_by_pr']}" if res.get("superseded_by_pr") else ""
            default = f"Closed change #{res['pr_number']} as {outcome}{sup}; archived {res['archived_count']} card(s)"
        else:
            default = str(res.get("error") or f"close_change {outcome}")
        evidence = {k: res.get(k) for k in (
            "repo", "reason", "url", "head_sha", "delete_branch", "archive_workstream", "archived_card_ids",
            "archived_count",
        )}
        evidence.update(change_id=res.get("pr_number"), change_closed=res.get("pr_closed"),
                        change_already_closed=res.get("pr_already_closed"))
        if res.get("superseded_by_pr"):
            evidence["superseded_by_change"] = res["superseded_by_pr"]
        evidence["gate"] = {"check": check, "state": res.get("state"), "running_card_ids": res["running_card_ids"]}
        _with_cleanup(evidence, res)
        _record(
            "close_change", phase="merge", repo_slug=str(res.get("repo") or ""),
            why=f"{default}: {self.why}" if self.why and outcome in CLOSE_CHANGE_REASONS else default,
            fallback=f"close_change {outcome}", evidence=evidence, result=outcome,
            workstream=res.get("workstream"), card_id=res.get("card_id"), actor=self.actor,
        )


def _gh_pr_view(full_repo: str, pr_number: int, host: Optional[str] = None) -> tuple[Optional[dict[str, Any]], str]:
    try:
        view = _facade._run_gh(
            ["pr", "view", str(pr_number), "--repo", gh_repo_arg(full_repo, host),
             "--json", "state,url,headRefName,headRefOid,baseRefName,isCrossRepository"],
            **gh_call_kwargs(host, timeout=30),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if view.returncode != 0:
        return None, (view.stderr or view.stdout or f"exit {view.returncode}").strip()
    try:
        live = json.loads(view.stdout or "")
    except ValueError:
        return None, "invalid JSON"
    return (live, "") if isinstance(live, dict) else (None, "invalid JSON")


def _gh_pr_close(full_repo: str, pr_number: int, delete_branch: bool, host: Optional[str] = None) -> str:
    """``""`` on success, else the failure detail."""
    args = ["pr", "close", str(pr_number), "--repo", gh_repo_arg(full_repo, host),
            *(["--delete-branch"] if delete_branch else [])]
    try:
        proc = _facade._run_gh(args, **gh_call_kwargs(host, timeout=60))
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return "" if proc.returncode == 0 else (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()


def _gh_closed_branch_refusal(full_repo: str, live: Mapping[str, Any], host: Optional[str]) -> str:
    """An already-closed PR's same-repository head branch is never deleted: GitHub's ref DELETE has no expected-SHA
    pin, so it could remove a recreated replacement. ``""`` only when the ref is already gone (``HTTP 404``) or the
    head is a fork (skipped, as ``gh pr close --delete-branch`` does), else the refusal detail."""
    cross = live.get("isCrossRepository")
    if cross is True:
        return ""
    if cross is not False:
        return "cannot tell whether its head branch belongs to a fork"
    branch = str(live.get("headRefName") or "")
    try:
        validate_default_branch(branch)
    except ValueError:
        return f"invalid head branch {branch!r}"
    if branch == live.get("baseRefName"):
        return f"head branch {branch!r} is the base branch; refusing to delete it"
    args = gh_api_args(["api", "--method", "GET", f"repos/{full_repo}/git/ref/heads/{quote(branch, safe='/')}"],
                       host)
    try:
        proc = _facade._run_gh(args, **gh_call_kwargs(host, timeout=30))
    except (OSError, subprocess.SubprocessError) as exc:
        return f"cannot confirm branch {branch!r} is gone: {exc}"
    if proc.returncode == 0:
        return (f"cannot safely delete branch {branch!r} on an already-closed PR without an atomic head-SHA pin; "
                "delete it manually or retry with delete_branch=False")
    detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    return "" if "HTTP 404" in detail else f"cannot confirm branch {branch!r} is gone: {detail}"


def _live_head(live: Mapping[str, Any]) -> tuple[str, bool]:
    return str(live.get("headRefName") or ""), live.get("isCrossRepository") is False


def _apply_live(res: dict[str, Any], live: Mapping[str, Any]) -> str:
    res["url"] = str(live.get("url") or "") or None
    res["head_sha"] = str(live.get("headRefOid") or "").lower() or None
    res["state"] = str(live.get("state") or "").upper() or None
    return res["state"] or ""


def _forge_host(
    run: _CloseRun, repo_spec: str, full_repo: str,
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """``(host, None)`` for a GitHub / GitHub Enterprise repository, or ``(None, refusal)`` with zero ``gh`` calls."""
    entry = get_repo(repo_spec)
    identity = entry or {"repo": full_repo}
    if is_local_only_repo(identity):
        return None, run.finish("refused", "local_only", local_only_error(identity, "close-change"))
    try:
        return repo_host(entry), None
    except ValueError as exc:
        return None, run.finish("refused", "invalid_input", str(exc))


def _close_live_pr(
    run: _CloseRun, full_repo: str, pr_number: int, delete_branch: bool, host: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Close the live PR (or accept it already closed); a returned dict is the finished refusal/error."""
    res = run.res
    live, detail = _gh_pr_view(full_repo, pr_number, host)
    if live is None:
        return run.finish("error", "pr_view_failed", f"cannot read PR #{pr_number}: {detail}")
    state = _apply_live(res, live)
    if state == "MERGED":
        return run.finish("refused", "pr_merged", f"PR #{pr_number} is already MERGED; refusing to close or archive it")
    if state == "CLOSED":
        res.update(pr_closed=True, pr_already_closed=True)
        failure = _gh_closed_branch_refusal(full_repo, live, host) if delete_branch else ""
        if failure:
            res["delete_branch"] = False
            return run.finish("error", "pr_close_partial", f"PR #{pr_number} is closed, but {failure}")
        run.head = _live_head(live)
        return None
    if state != "OPEN":
        return run.finish("error", "pr_state_unknown", f"PR #{pr_number} has unexpected state {state or '?'}")
    failure = _gh_pr_close(full_repo, pr_number, delete_branch, host)
    if failure:
        return run.finish("error", "pr_close_failed", f"gh pr close failed: {failure}")
    readback, detail = _gh_pr_view(full_repo, pr_number, host)
    if readback is None or _apply_live(res, readback) != "CLOSED":
        observed = detail or res.get("state") or "?"
        return run.finish("error", "readback_failed", f"gh pr close exited 0 but live state is {observed}, not CLOSED")
    res["pr_closed"] = True
    run.head = _live_head(readback)
    return None


def _close_via_forge(run: _CloseRun, entry: dict[str, Any], number: int, reason: str, delete_branch: bool,
                     ) -> Optional[dict[str, Any]]:
    """`_close_live_pr` for a GitLab merge request through its Forge Adapter (same refusals and readback)."""
    res = run.res
    try:
        state = inspect_forge_change(entry, number)
    except FORGE_ERRORS as exc:
        return run.finish("error", "pr_view_failed", f"cannot read change {number}: {exc}")
    res.update(url=state.url, head_sha=state.head_sha, state=state.state.upper())
    run.head = (state.head_branch, state.is_cross_repository is False)
    if state.state == "merged":
        return run.finish("refused", "pr_merged", f"Change {number} is already MERGED; refusing to close or archive it")
    if state.state == "closed":
        res.update(pr_closed=True, pr_already_closed=True)
        if not delete_branch:
            return None
    try:  # an already-closed change asked for delete_branch settles only once the adapter confirms its branch is gone
        out = repo_forge(entry).close_change(CloseChangeReq(
            repo=repo_identity(entry), change_id=number, reason=reason, delete_branch=delete_branch,
            expected_head_sha=state.head_sha,
        ))
    except FORGE_ERRORS as exc:
        return run.finish("error", "pr_close_failed", f"close failed: {exc}")
    return _settle_forge_close(run, number, out)


def _settle_forge_close(run: _CloseRun, number: int, out: CloseChangeResult) -> Optional[dict[str, Any]]:
    """A closed change whose later step (branch deletion) failed keeps ``pr_closed`` but errors, archiving nothing."""
    if not (out.closed or out.already_closed):
        return run.finish("error", "pr_close_failed", f"close failed: {out.error}")
    try:  # cleanup identity comes only from the CLOSED read-back, never the pre-close snapshot; unverifiable holds
        sha: Optional[str] = validate_full_sha(out.head_sha, "head_sha")
    except ValueError:
        sha = None
    run.head = (out.head_branch or "", sha is not None and out.is_cross_repository is False)
    run.res.update(pr_closed=True, pr_already_closed=out.already_closed, state="CLOSED", head_sha=sha)
    if out.error:
        run.res["delete_branch"] = False
        return run.finish("error", "pr_close_partial", f"change {number} {out.error}")
    return None


def _plan_close(run: _CloseRun, path: Path, clean: dict[str, Any], full_repo: str) -> Optional[dict[str, Any]]:
    """Strict read-only pre-check (before any ``gh`` call); a returned dict is the finished refusal."""
    res = run.res
    try:
        cards = _read_worker_cards(path, workstream=None)
    except _DB_ERRORS as exc:
        res["db_error"] = True
        return run.finish("refused", "kanban_unreadable", f"kanban.db is unreadable: {exc}")
    plan = plan_pr_close_scope(
        full_repo, clean["pr_number"], cards or [], workstream=clean["workstream"],
        archive_workstream=clean["archive_workstream"], card_id=clean["card_id"],
    )
    res.update(workstream=plan["workstream"], card_id=plan["card_id"], running_card_ids=plan["running_card_ids"])
    if plan["refused"]:
        return run.finish("refused", "no_running_cards" if plan["running_card_ids"] else "scope", plan["error"])
    run.scope = plan
    return None


def _archive_scope(run: _CloseRun, path: Path, clean: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Archive the planned cards; a returned dict is the finished refusal / error."""
    res, plan = run.res, run.scope
    ws = clean["archive_workstream"]
    if not (plan["archivable_card_ids"] or ws):
        return None
    outcome = _archive_outcome(path, workstream=plan["workstream"], card_workstreams=None if ws else plan["archivable_card_workstreams"])
    res.update(archived_card_ids=outcome["archived_card_ids"], archived_count=len(outcome["archived_card_ids"]))
    if outcome["db_error"]:
        res["db_error"] = True
        return run.finish("error", "archive_failed", f"PR closed but kanban.db archive failed after "
                          f"{res['archived_count']} card(s): {outcome['error']}")
    if outcome["refused"]:
        res["running_card_ids"] = outcome["running_card_ids"]
        return run.finish("refused", "no_running_cards", f"PR closed but {outcome['error']}; other cards left unarchived")
    return None


def _close_cleanup(run: _CloseRun, entry: Optional[Mapping[str, Any]], path: Path, board: Optional[str],
                   ) -> WorktreeCleanup:
    """Release owned worktrees on the closed Change's same-repository head branch at its exact head SHA and
    compare-and-delete the worker branch; a fork or unknown-provenance head (a same-named local branch is not
    its branch) only prunes dead owned registrations."""
    if entry is None:
        return _cleanup_failed("the repository is not registered; no local checkout to clean")
    (branch, same_repo), sha = run.head, run.res.get("head_sha")
    if same_repo and branch and sha:
        return housekeep_branch(entry, branch, sha, trigger="close", delete_branch=True, kanban_db_path=path,
                                board=board)
    checkout = entry_checkout(entry)
    if checkout is None:
        return _cleanup_failed("the repository checkout is missing")
    return prune_owned_worktree_metadata(checkout, board=board, kanban_db_path=path, out=empty_cleanup())


def close_pr(
    repo_spec: str,
    pr_number: int,
    *,
    reason: str = "abandoned",
    superseded_by_pr: Optional[int] = None,
    delete_branch: bool = False,
    archive_workstream: bool = False,
    workstream: Optional[str] = None,
    card_id: Optional[str] = None,
    why: Optional[str] = None,
    actor: str = "orchestrator",
    board: Optional[str] = None,
    db_path: Optional[Path] = None,
    record_trail: bool = True,
) -> dict[str, Any]:
    """Close (``abandoned``) or supersede a Factonio PR and archive its Kanban cards, fail closed.

    Order: validate inputs; strictly read ``kanban.db`` (a corrupt board, an unresolvable workstream for
    ``archive_workstream``, or any ``running`` card in scope refuses with zero ``gh`` calls and zero
    writes); read the live PR (``MERGED`` refuses, ``CLOSED`` is idempotent once a requested ``delete_branch`` has
    removed (or confirmed absent) its head branch, ``OPEN`` is closed via
    ``gh pr close`` and must read back ``CLOSED``); then archive the scoped cards (a mid-archive failure reports the cards archived so far). Sibling PR
    cards stay untouched unless ``archive_workstream``. Once closed and archived, owned worktrees and the worker branch
    are released (`_close_cleanup`) into ``worktree_cleanup``. Appends one ``close_change`` row (phase ``merge``).
    """
    res = _close_result(repo_spec, pr_number, reason, superseded_by_pr)
    run = _CloseRun(res, why=None, actor=_echo(actor) or "orchestrator", record_trail=bool(record_trail))
    try:
        clean = _validate_close_pr_inputs(
            repo_spec, pr_number, reason=reason, superseded_by_pr=superseded_by_pr, delete_branch=delete_branch,
            archive_workstream=archive_workstream, workstream=workstream, card_id=card_id, why=why, actor=actor,
        )
    except ValueError as exc:
        return run.finish("refused", "invalid_input", str(exc))
    run.why, run.actor = clean["why"], clean["actor"]
    res.update(delete_branch=clean["delete_branch"], archive_workstream=clean["archive_workstream"])
    full_repo = _canonical_repo(clean["repo_spec"])
    if full_repo is None:
        return run.finish("refused", "invalid_input", f"repo must be a registered slug or 'owner/repo'; got {res['repo']!r}")
    res["repo"] = full_repo
    host, stop = _forge_host(run, clean["repo_spec"], full_repo)
    if stop is not None:
        return stop
    path = _db_path(db_path, board)
    stop = _plan_close(run, path, clean, full_repo)
    if stop is not None:
        return stop
    entry = get_repo(clean["repo_spec"])
    if entry is not None and not is_github(entry):
        stop = _close_via_forge(run, entry, clean["pr_number"], clean["reason"], clean["delete_branch"])
    else:
        stop = _close_live_pr(run, full_repo, clean["pr_number"], clean["delete_branch"], host)
    if stop is not None:
        return stop
    stop = _archive_scope(run, path, clean)
    if stop is not None:
        return stop
    res["worktree_cleanup"] = _isolated_cleanup(lambda: _close_cleanup(run, entry or get_repo(full_repo), path, board))
    return run.finish(clean["reason"], "closed")
