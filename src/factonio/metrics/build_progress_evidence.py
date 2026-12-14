"""Read-only evidence shell of ``build_progress``: one `kanban.db` read for the running Build Cards, then bounded local
git reads in each Card's worktree (``--no-optional-locks``, never a fetch); `metrics.build_progress` decides.

Only the status read path (`orchestrator.panel.workstream_status`) imports this module, so the Dashboard and `/v2`
read models never run its git probes.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from ..config.config import get_repo, list_repos
from ..foundation.git_cli import parse_status_z, run_git_ro
from ..foundation.registries import resolve_repo_forge_id
from ..foundation.store_kanban import chunked_in_query, open_kanban_ro
from ..foundation.validators import is_full_sha, validate_default_branch
from .build_progress import BuildEvidence, base_ref, build_progress, card_stamps, start_reference

_GIT_TIMEOUT_S = 5


class _Unreadable(Exception):
    """One evidence step could not be read; ``args[0]`` is its `UNKNOWN_REASONS` code."""


def _git(ws: Path, args: list[str], *, input_bytes: Optional[bytes] = None) -> bytes:
    proc = run_git_ro(args, cwd=ws, timeout=_GIT_TIMEOUT_S, text=False, capture_errors=True, input_text=input_bytes)
    if proc.returncode != 0:
        raise _Unreadable("git_failed")
    return proc.stdout or b""


def _git_text(ws: Path, args: list[str]) -> str:
    return _git(ws, args).decode("utf-8", "replace").strip()


def _workspace(task: Mapping[str, Any]) -> Path:
    path = task.get("workspace_path")
    ws = Path(path) if task.get("workspace_kind") == "worktree" and isinstance(path, str) and path else None
    if ws is None or not ws.is_dir():
        raise _Unreadable("workspace_unavailable")
    try:
        inside = _git_text(ws, ["rev-parse", "--is-inside-work-tree"])
    except _Unreadable:
        raise _Unreadable("workspace_unavailable") from None
    if inside != "true":
        raise _Unreadable("workspace_unavailable")
    return ws


def _base(task: Mapping[str, Any], repos: dict[str, dict[str, Any]]) -> tuple[str, str]:
    """``(base branch, base ref)`` from the Card header and the registered Repository."""
    repo, stamped_base = card_stamps(task.get("body"))
    entry = get_repo(repo or "", repos)
    if entry is None:
        raise _Unreadable("repository_unregistered")
    try:
        forge = resolve_repo_forge_id(entry)
        base = validate_default_branch(stamped_base or entry.get("default_branch"))
    except ValueError:
        raise _Unreadable("base_unresolved") from None
    return base, base_ref(forge, base)


def _diff_id(ws: Path, base_sha: str, commit: str) -> str:
    """Content id of the branch's own diff (merge-base to ``commit``): stable under rebase and squash, and
    whitespace-sensitive (``--verbatim``; ``--stable`` strips whitespace, so ``"a b"`` -> ``"ab"`` would not count).
    Zero context (patch-id already drops line numbers) keeps unrelated upstream edits and shifts out of the id; plumbing
    ``diff-tree`` with explicit options keeps user diff settings out of it."""
    merge_base = _git_text(ws, ["merge-base", base_sha, commit])
    diff = _git(ws, ["diff-tree", "-r", "-p", "--unified=0", "--full-index", "--no-renames", "--no-ext-diff",
                     "--no-textconv", "--no-color", "--diff-algorithm=myers", "--indent-heuristic",
                     "--src-prefix=a/", "--dst-prefix=b/", "--no-relative", merge_base, commit])
    if not diff:
        return "empty"
    out = _git(ws, ["patch-id", "--verbatim"], input_bytes=diff).decode("ascii", "replace").split()
    return out[0] if out else "empty"


def _reflog_entries(ws: Path) -> list[tuple[str, str, int]]:
    """``(old, new, epoch)`` of the worktree's HEAD history, oldest first (missing history: empty)."""
    log = Path(_git_text(ws, ["rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"]))
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:  # no readable HEAD history: no start reference (rule 3), never `unknown`
        return []
    entries = []
    for line in text.splitlines():
        fields = line.split("\t", 1)[0].split()
        if len(fields) >= 4 and is_full_sha(fields[1]) and fields[-2].isdigit():
            entries.append((fields[0], fields[1], int(fields[-2])))
    return entries


def _worktree_evidence(task: Mapping[str, Any], run: Mapping[str, Any], repos: dict[str, dict[str, Any]]) -> dict[str, Any]:
    ws = _workspace(task)
    base, base_ref = _base(task, repos)
    base_sha = _verified_base(ws, base_ref)  # one base commit for every probe, even if the ref moves mid-read
    head = _git_text(ws, ["rev-parse", "--verify", "HEAD"])
    count = _git_text(ws, ["rev-list", "--count", f"{base_sha}..{head}"])
    status = _git(ws, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]).decode("utf-8", "surrogateescape")
    kind, start = start_reference(_reflog_entries(ws), int(run["started_at"]), run.get("prior_started_at"))
    diff_id = _diff_id(ws, base_sha, head)
    return {
        "head": head, "base": base, "commits_beyond_base": int(count), "uncommitted_paths": len(parse_status_z(status)),
        "start_reference": kind, "diff_id": diff_id,
        "branch_changed_since_start": None if start is None else _diff_id(ws, base_sha, start) != diff_id,
    }


def _verified_base(ws: Path, base_ref: str) -> str:
    """The base ref's commit; ``base_unresolved`` when git answers that the base ref does not exist (exit 1); any
    other failure is ``git_failed``."""
    proc = run_git_ro(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{base_ref}^{{commit}}"], cwd=ws,
                      timeout=_GIT_TIMEOUT_S, capture_errors=True)
    if proc.returncode == 1:
        raise _Unreadable("base_unresolved")
    sha = (proc.stdout or "").strip()
    if proc.returncode != 0 or not is_full_sha(sha):
        raise _Unreadable("git_failed")
    return sha


def _milestone(events: Iterable[Mapping[str, Any]], assignee: Any, started_at: int) -> Optional[int]:
    """Epoch of the newest ``commented`` event of the run by the Card's assignee (only kind, time and author read)."""
    if not assignee:
        return None
    times = [e["created_at"] for e in events if isinstance(e["created_at"], int) and e["created_at"] >= started_at
             and _event_author(e["payload"]) == assignee]
    return max(times, default=None)


def _event_author(payload: Any) -> Any:
    try:
        decoded = json.loads(payload or "{}")
    except (TypeError, ValueError):
        return None
    return decoded.get("author") if isinstance(decoded, dict) else None


def card_evidence(task: Mapping[str, Any], run: Optional[Mapping[str, Any]], events: list[Mapping[str, Any]],
                  repos: dict[str, dict[str, Any]]) -> BuildEvidence:
    """Gather one running Build Card's evidence; an unreadable step names itself in ``unreadable``."""
    card_id = str(task["id"])
    if run is None or run.get("ended_at") is not None or not isinstance(run.get("started_at"), int):
        return BuildEvidence(card_id=card_id)
    run_id, started_at = int(run["id"]), int(run["started_at"])
    milestone_at = _milestone(events, task.get("assignee"), started_at)
    try:
        values = _worktree_evidence(task, run, repos)
    except (_Unreadable, ValueError) as exc:
        reason = exc.args[0] if isinstance(exc, _Unreadable) else "git_failed"
        return BuildEvidence(card_id=card_id, run_id=run_id, unreadable=reason, milestone_at=milestone_at)
    return BuildEvidence(card_id=card_id, run_id=run_id, milestone_at=milestone_at, **values)


def _read_store(db_path: Path, ids: list[str]) -> Optional[tuple[list[Any], dict[Any, Any], dict[str, list[Any]]]]:
    conn = open_kanban_ro(db_path)
    if conn is None:
        return None
    with closing(conn):
        tasks = [dict(t) for t in chunked_in_query(
            conn, "SELECT id, assignee, workspace_kind, workspace_path, current_run_id, body FROM tasks "
                  "WHERE id IN ({placeholders})", ids)]
        run_ids = [t["current_run_id"] for t in tasks if t["current_run_id"] is not None]
        runs = {r["id"]: dict(r) for r in chunked_in_query(
            conn, "SELECT id, task_id, started_at, ended_at FROM task_runs WHERE id IN ({placeholders})", run_ids)}
        for prior in chunked_in_query(
            conn, "SELECT t.current_run_id AS run_id, MAX(r.started_at) AS started_at FROM task_runs r "
                  "JOIN tasks t ON t.id = r.task_id WHERE r.id < t.current_run_id AND t.id IN ({placeholders}) "
                  "GROUP BY t.id", ids):
            if prior["run_id"] in runs:
                runs[prior["run_id"]]["prior_started_at"] = prior["started_at"]
        events: dict[str, list[Any]] = {}
        for e in chunked_in_query(conn, "SELECT task_id, payload, created_at FROM task_events "
                                        "WHERE kind = 'commented' AND task_id IN ({placeholders})", ids):
            events.setdefault(e["task_id"], []).append(e)
    return tasks, runs, events


def build_progress_for_cards(db_path: Path, cards: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """``{card id: build_progress}`` for every ``running`` Build Card in ``cards``; read-only, never raises for one
    Card (its evidence is ``unknown``). An unreadable `kanban.db` gives ``{}`` (every Card then carries ``null``)."""
    ids = [str(c["id"]) for c in cards if c.get("status") == "running" and c.get("phase") == "build"]
    if not ids:
        return {}
    try:
        store = _read_store(db_path, ids)
    except sqlite3.Error:
        return {}
    if store is None:
        return {}
    tasks, runs, events = store
    repos = list_repos()
    out: dict[str, dict[str, Any]] = {}
    for task in tasks:
        run = runs.get(task["current_run_id"])
        run = run if run is not None and run["task_id"] == task["id"] else None
        out[str(task["id"])] = build_progress(card_evidence(task, run, events.get(task["id"], []), repos))
    return out
