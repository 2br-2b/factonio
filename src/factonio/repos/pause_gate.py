"""The pause check of the forge writes (#476): publish, land and restack refuse while their Workstream is paused,
and refuse ``state_unknown`` while its state cannot be established.

The Workstream is the caller's explicit one, else every Workstream whose Build Card recorded the target (its branch
or Change) and, for a Change number, every Workstream a ``publish_change`` Trail row that created that Change names or
whose Build Card recorded that row's branch (a local-first Build records only its branch). Each is checked through
the creation gate's own state read (`store_kanban.forge_gate_refusal`). Reads only: nothing here records, holds or
creates anything.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any, Mapping, Optional

from ..config.config import get_repo
from ..foundation.store_kanban import (
    KANBAN_WORKSTREAM_COLUMN,
    CardStateUnknown,
    forge_gate_refusal,
    load_runs_by_task,
    open_board_ro,
    task_workstream,
)
from ..foundation.vocabulary import WORKER_PROFILE, StateUnknown
from ..trail.audit import ACTIVE_DV_SQL
from ..trail.store import query_trail_ro, read_trail_snapshot, resolve_db_path, row_to_dict, trail_health
from ..verification.panel import card_targets, parse_json_dict
from ..verification.pause import build_handoff, build_target, card_phase


def _records(task: Mapping[str, Any], runs: list[dict[str, Any]], repo: Optional[str], change: Any) -> bool:
    """Whether a Build Card recorded ``change`` (a branch name, or a Change number) of ``repo``: in its trusted stamp
    or handoff, or as its worktree branch. A Build that recorded no repository matches any, and one whose recorded
    target cannot be parsed matches too (its Workstream is then checked: fail closed)."""
    handoff = build_handoff([parse_json_dict(r.get("metadata")) for r in runs])
    try:
        pr, local = card_targets(dict(task), runs)
        target = build_target(pr, local, handoff)
    except (TypeError, ValueError):
        return True
    recorded = {str(r).lower() for r in (target["repo"], handoff.get("repo"), (pr or {}).get("repo")) if r}
    if repo is not None and recorded and repo.lower() not in recorded:
        return False
    if isinstance(change, str):
        return change in {target["branch"], handoff.get("branch"), task.get("branch_name")}
    return change in {target["pr_number"], (pr or {}).get("number"), handoff.get("pr_number")}


def _publish_rows(repo: str) -> list[dict[str, Any]]:
    """Every active ``publish_change`` row of ``repo`` (any spelling its rows carry); `CardStateUnknown` when
    `trail.db` is missing or unhealthy (`trail_health`: a row there may link the Change). Never creates it."""
    entry = get_repo(repo)
    spellings = sorted({str((entry or {}).get("slug") or ""), repo, repo.lower()} - {""})
    path = resolve_db_path(None)
    problem = trail_health(path, write_probe=False)
    if problem is not None:
        raise CardStateUnknown(f"the Decision Trail {path.name} is {problem}")
    sql = ACTIVE_DV_SQL.format(decisions="?", where=f"AND d.repo_slug IN ({', '.join('?' * len(spellings))})")
    with closing(query_trail_ro(path)) as conn, read_trail_snapshot(conn):
        return [row_to_dict(r) for r in conn.execute(sql, ["publish_change", *spellings])]


def _published(repo: Optional[str], change: Any) -> tuple[set[str], set[str]]:
    """``(Workstreams, branches)`` named by every active ``publish_change`` row of ``repo`` that created Change number
    ``change``; `CardStateUnknown` when the Repository registry or `trail.db` cannot be read (a row there may link it).
    """
    if isinstance(change, bool) or not isinstance(change, int) or not repo:
        return set(), set()
    try:
        rows = _publish_rows(repo)
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise CardStateUnknown(f"the Decision Trail publish records are unreadable ({exc})") from None
    links = [r["evidence"] | {"workstream": r["workstream"]} for r in rows
             if isinstance(r["evidence"], dict) and r["evidence"].get("change_id") == change]
    return ({str(e["workstream"]) for e in links if e["workstream"]},
            {e["branch"] for e in links if isinstance(e.get("branch"), str)})


def recording_workstreams(repo: Optional[str], change: Any) -> list[str]:
    """Every Workstream whose Build Card (any status) recorded ``change`` of ``repo``, or, for a Change number, that
    a ``publish_change`` row creating it names or whose Build recorded that row's branch (`_published`), sorted;
    `CardStateUnknown` when the board or the Trail is missing, unreadable or corrupt (a record there may name it)."""
    named, branches = _published(repo, change)
    try:
        with open_board_ro() as conn:
            rows = conn.execute(f"SELECT * FROM tasks WHERE assignee = ? AND COALESCE({KANBAN_WORKSTREAM_COLUMN}, '') "
                                "!= ''", (WORKER_PROFILE,)).fetchall()
            builds = [dict(r) for r in rows if card_phase(dict(r)) == "build"]
            runs = load_runs_by_task(conn, [b["id"] for b in builds]) if builds else {}
    except (sqlite3.Error, OSError) as exc:
        raise CardStateUnknown(f"the board kanban.db is unreadable ({exc})") from None
    targets = [change, *sorted(branches)]
    return sorted(named | {task_workstream(b) for b in builds
                           if any(_records(b, list(runs.get(b["id"]) or []), repo, t) for t in targets)})


def forge_pause_refusal(workstream: Optional[str], repo: Optional[str], change: Any, action: str
                        ) -> Optional[dict[str, Any]]:
    """``{workstream, error}`` (plus ``blocked_by: state_unknown`` when the state cannot be established) when
    ``action`` on ``change`` of ``repo`` is refused because its Workstream is paused, else ``None``."""
    named = workstream.strip() if isinstance(workstream, str) and workstream.strip() else None
    try:
        for name in [named] if named else recording_workstreams(repo, change):
            refusal = forge_gate_refusal(name, action)
            if refusal is not None:
                return {"workstream": name, "error": refusal}
    except StateUnknown as exc:
        return {"workstream": exc.workstream or named, "error": str(exc), "blocked_by": exc.blocked_by}
    return None
