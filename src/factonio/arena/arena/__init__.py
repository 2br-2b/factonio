"""Opt-in `/arena` mode: competing Definition or Design candidates plus a cross-vendor judge.

`spawn_arena` fans one isolated candidate card out per member of a multi-vendor model panel
(reusing `config.resolve_verify_panel`), each writing only inside its own
`runs/<workstream>/arena/<arena_id>/candidates/<slot>/` directory, and a dependent judge card that
hand-grafts the canonical `spec.md` (+ `holdout/`) or `design/` from every candidate.
`evaluate_arena` reports progress from a read-only `kanban.db` connection plus on-disk artifacts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from ...config.config import PLUGIN_ID, WORKER_PROFILE, get_repo, kanban_spawn_lock, single_line, spec_file_path
from ...foundation.store_kanban import (
    auto_subscribe_task,
    create_workstream_task,
    open_board,
    preflight_card_creation,
    require_known_state,
    resolve_calling_session_id,
    resolve_kanban_db_path,
    state_unknown_boundary,
)
from ...trail import record_transition
from ...foundation.validators import ARENA_ID_RE as ARENA_ID_RE  # public re-export
from ...foundation.validators import make_workstream, stamp_token, validate_workstream_slug
from ...foundation.vocabulary import ARENA_TARGETS as ARENA_TARGETS  # public re-export
from .cards import (
    MANIFEST_JUDGE_KEYS,
    candidate_body,
    create_judge_card,
    prepare_candidate_slots,
    subscribe_arena_tasks,
)
from .judges import resolve_judge, validate_spawn_arena
from .manifests import (
    DONE,
    FAILED,
    GONE,
    MANIFEST_NAME as MANIFEST_NAME,
    arena_canonical,
    arena_dir_path,
    arena_status,
    candidate_state,
    canonical_artifact_path,
    created_ns as created_ns,
    file_info,
    find_manifest,
    judge_state,
    load_manifest,
    manifest_candidates,
    optional_arena_id,
    optional_workstream,
    read_tasks,
)
from .public import (
    MANIFEST_ERRORS,
    candidate_task_ids,
    discover_public_manifests,
    public_manifest_ok,
    public_summary,
    read_arena_tasks,
    scrub,
)

_created_ns = created_ns  # legacy private name


logger = logging.getLogger("factonio.arena")


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    _write_bytes_atomic(path, text.encode("utf-8"))


def _sha256(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _canonical_baseline(path: Path) -> dict[str, Any]:
    """Pre-arena state of the canonical artifact, so a stale pre-existing file never reads as synthesized."""
    try:
        st = path.stat()
    except OSError:
        return {"existed": False, "size": None, "mtime_ns": None, "sha256": None}
    if not path.is_file():
        return {"existed": False, "size": None, "mtime_ns": None, "sha256": None}
    return {"existed": True, "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns), "sha256": _sha256(path)}


def _commit_arena_spawn(
    conn: Any,
    *,
    spec: dict[str, Any],
    candidates: list[dict[str, Any]],
    workstream: str,
    arena_id: str,
    arena_dir: Path,
    manifest_path: Path,
    short_title: str,
    parents: list[str],
    auto_judge: bool,
    session_id: Optional[str],
    board: Optional[str],
    manifest_extra: dict[str, Any],
) -> dict[str, Any]:
    """Create every candidate card, the optional judge card, and the manifest inside one transaction."""
    canon_target = spec["target"]
    repo = spec["repo"]
    judge = spec["judge"]
    repo_path = str(repo["path"])
    canonical_spec = spec_file_path(workstream)
    for cand in candidates:
        body = candidate_body(
            target=canon_target,
            arena_id=arena_id,
            cand=cand,
            full_repo=str(repo["repo"]),
            repo_path=repo_path,
            workstream=workstream,
            arena_dir=arena_dir,
            request=spec["request"],
            canonical_spec=canonical_spec,
        )
        vendor_tag = stamp_token(cand["vendor"], "unknown")
        cand["task_id"] = create_workstream_task(
            conn,
            title=f"[{canon_target}] [arena:{vendor_tag}] {short_title}"[:120],
            body=body,
            assignee=WORKER_PROFILE,
            created_by=PLUGIN_ID,
            workspace_kind="dir",
            workspace_path=repo_path,
            project_id="",
            workstream=workstream,
            parents=list(parents),
            idempotency_key=f"arena:{arena_id}:{cand['slot']}",
            skills=[f"factonio:{canon_target}"],
            model_override=cand["model"],
            provider_override=cand.get("provider") or None,
            reasoning_effort=cand["reasoning_effort"],
            goal_mode=True,
            session_id=session_id,
            board=board,
            completion_contract="local-only",
        )
    judge_task_id: Optional[str] = None
    if auto_judge:
        judge_task_id = create_judge_card(
            conn,
            target=canon_target,
            arena_id=arena_id,
            judge=judge,
            candidates=candidates,
            repo=repo,
            workstream=workstream,
            manifest_path=manifest_path,
            request=spec["request"],
            short_title=short_title,
            session_id=session_id,
            board=board,
        )
    judge_info = {k: judge[k] for k in MANIFEST_JUDGE_KEYS}
    judge_info["task_id"] = judge_task_id
    panel = spec["panel"]
    manifest = {
        "arena_id": arena_id,
        "workstream": workstream,
        "repo": str(repo["repo"]),
        "repo_slug": spec["slug"],
        "target": canon_target,
        "title": short_title,
        "request": spec["request"],
        "created_at": manifest_extra["created_at_ns"] // 1_000_000_000,
        "created_at_ns": manifest_extra["created_at_ns"],
        "panel_source": panel["source"],
        "vendors": list(panel["vendors"]),
        "strict_cross_vendor": manifest_extra["strict_cross_vendor"],
        "parents": list(parents),
        "candidates": candidates,
        "judge": judge_info,
        "canonical": manifest_extra["canonical"],
        "canonical_baseline": manifest_extra["canonical_baseline"],
        "advisories": manifest_extra["advisories"],
    }
    _write_json_atomic(manifest_path, manifest)
    return judge_info


# Observers of newly created Arena cards (e.g. the opt-in `factonio_summary` hooks). Each receives
# ``{"repo_slug", "workstream", "new_workstream", "target", "title", "request", "cards": [(task_id, role), ...]}``
# after the cards are committed; an observer failure never affects the Arena.
SpawnListener = Callable[[dict[str, Any]], None]  # also the `add_evaluate_listener` observer type
_SPAWN_LISTENERS: list[SpawnListener] = []


def add_spawn_listener(listener: SpawnListener) -> None:
    """Register ``listener`` once for every committed Arena candidate / judge card spawn."""
    if listener not in _SPAWN_LISTENERS:
        _SPAWN_LISTENERS.append(listener)


def _notify_spawned(event: dict[str, Any]) -> None:
    _notify(_SPAWN_LISTENERS, event)


def _notify(listeners: list[SpawnListener], event: dict[str, Any]) -> None:
    for listener in list(listeners):
        try:
            listener(event)
        except Exception as exc:
            logger.debug("arena listener %r failed: %s", listener, exc)


# Observers of every `evaluate_arena` outcome (e.g. the opt-in `factonio_summary` hooks). Each receives the
# path-free, holdout-scrubbed Dashboard projection (`public_summary`) plus ``repo_slug``; read-only
# Dashboard polling (`evaluate_arena_public`) never notifies, and an observer failure never affects the Arena.
_EVALUATE_LISTENERS: list[SpawnListener] = []


def add_evaluate_listener(listener: SpawnListener) -> None:
    """Register ``listener`` once for every `evaluate_arena` result."""
    if listener not in _EVALUATE_LISTENERS:
        _EVALUATE_LISTENERS.append(listener)


def _notify_evaluated(
    manifest: dict[str, Any], tasks: dict[str, dict[str, Any]], judge_rows: list[dict[str, Any]], db_error: Optional[str]
) -> None:
    if not _EVALUATE_LISTENERS:
        return
    try:
        state = _evaluate_manifest_state(manifest, tasks, judge_rows, db_error, include_paths=False)
        event = {**public_summary(manifest, state), "repo_slug": scrub(manifest.get("repo_slug"))}
    except MANIFEST_ERRORS as exc:
        logger.debug("arena evaluate listeners skipped: %s", exc)
        return
    _notify(_EVALUATE_LISTENERS, event)


def spawn_arena(
    repo_spec: str,
    workstream: Optional[str],
    request: str,
    *,
    target: str = "define",
    title: Optional[str] = None,
    candidate_models: Optional[list[Any]] = None,
    judge_model: Any = None,
    auto_judge: bool = True,
    strict_cross_vendor: bool = False,
    parents: Optional[list[str]] = None,
    session_id: Optional[str] = None,
    board: Optional[str] = None,
) -> dict[str, Any]:
    """Fan out competing ``define`` or ``design`` candidates across vendors plus a dependent judge.

    Fails closed with ``ValueError`` before any directory or card is created when ``target`` is
    unknown, the repo is unregistered, the candidate panel has fewer than 2 members across 2
    distinct known vendor families, or ``strict_cross_vendor`` and the judge is not provably from
    another vendor family. ``workstream`` may be empty to derive a new workstream.
    """
    workstream = optional_workstream(workstream)
    spec = validate_spawn_arena(
        repo_spec,
        target=target,
        request=request,
        candidate_models=candidate_models,
        judge_model=judge_model,
        strict_cross_vendor=strict_cross_vendor,
    )
    canon_target, request_text, repo, slug = spec["target"], spec["request"], spec["repo"], spec["slug"]
    panel, judge = spec["panel"], spec["judge"]

    short_title = single_line(title or request_text.splitlines()[0])[:72].strip() or "arena"
    workstream_arg = workstream
    workstream = workstream or validate_workstream_slug(make_workstream(slug, label=short_title))
    require_known_state(workstream, board)  # unknown state: refused before any preparation
    arena_id = f"ar_{uuid.uuid4().hex[:10]}"
    arena_dir = arena_dir_path(workstream, arena_id)
    manifest_path = arena_dir / MANIFEST_NAME
    full_repo = str(repo["repo"])

    created_at_ns = time.time_ns()
    canonical = arena_canonical(workstream, canon_target)
    canonical_baseline = _canonical_baseline(canonical_artifact_path(workstream, canon_target))

    advisories = list(panel.get("advisories") or [])
    if judge.get("advisory"):
        advisories.append(judge["advisory"])

    from hermes_cli.kanban_db_connect import write_txn

    effective_session_id = resolve_calling_session_id(session_id)
    candidates: list[dict[str, Any]] = []
    committed = False
    try:
        candidates = prepare_candidate_slots(panel["entries"], arena_dir, canon_target)
        # One lock hold and one outer transaction: the Card creation point refuses a paused Workstream there, and a
        # failure on any card, or on the manifest write, rolls back every card, so no partial arena is ever seen.
        with kanban_spawn_lock(resolve_kanban_db_path(board)), open_board(board) as conn:
            with write_txn(conn):
                judge_info = _commit_arena_spawn(
                    conn,
                    spec=spec,
                    candidates=candidates,
                    workstream=workstream,
                    arena_id=arena_id,
                    arena_dir=arena_dir,
                    manifest_path=manifest_path,
                    short_title=short_title,
                    parents=list(parents or []),
                    auto_judge=auto_judge,
                    session_id=effective_session_id,
                    board=board,
                    manifest_extra={
                        "created_at_ns": created_at_ns,
                        "strict_cross_vendor": bool(strict_cross_vendor),
                        "canonical": canonical,
                        "canonical_baseline": canonical_baseline,
                        "advisories": advisories,
                    },
                )
            committed = True
            judge_task_id = judge_info["task_id"]
            # Notify subscriptions open their own (non-nestable) write transaction, so they run
            # after the cards are committed; a failed subscription only reports subscribed=false.
            all_subscribed = subscribe_arena_tasks(
                conn,
                [c["task_id"] for c in candidates] + ([judge_task_id] if judge_task_id else []),
                effective_session_id,
            )
    except BaseException:
        if not committed:
            shutil.rmtree(arena_dir, ignore_errors=True)
        raise

    record_transition(
        "spawn_arena",
        workstream=workstream,
        repo_slug=slug,
        phase=canon_target,
        card_id=judge_task_id or candidates[0]["task_id"],
        why=f"Arena {arena_id} ({canon_target}) across {', '.join(panel['vendors'])}: {short_title}",
        evidence={
            "arena_id": arena_id,
            "target": canon_target,
            "candidates": [{k: c.get(k) for k in ("slot", "vendor", "model", "task_id")} for c in candidates],
            "candidate_task_ids": [c["task_id"] for c in candidates],
            "judge_task_id": judge_task_id,
            "judge_vendor": judge.get("vendor"),
            "judge_model": judge.get("label"),
            "judge_cross_vendor": judge["cross_vendor"],
            "strict_cross_vendor": bool(strict_cross_vendor),
            "panel_source": panel["source"],
        },
        result="spawned",
    )
    _notify_spawned({
        "repo_slug": slug, "workstream": workstream, "new_workstream": not str(workstream_arg or "").strip(),
        "target": canon_target, "title": short_title, "request": request_text,
        "cards": [(c["task_id"], f"arena candidate ({c.get('vendor') or 'unknown'})") for c in candidates]
        + ([(judge_task_id, "arena judge")] if judge_task_id else []),
    })

    return {
        "ok": True,
        "arena_id": arena_id,
        "workstream": workstream,
        "repo": full_repo,
        "repo_slug": slug,
        "target": canon_target,
        "arena_dir": str(arena_dir),
        "manifest_path": str(manifest_path),
        "candidates": candidates,
        "candidate_task_ids": [c["task_id"] for c in candidates],
        "judge": judge_info,
        "judge_task_id": judge_task_id,
        "canonical": canonical,
        "vendors": list(panel["vendors"]),
        "panel_source": panel["source"],
        "advisories": advisories,
        "subscribed": bool(all_subscribed),
    }


def _canonical_changed(path: Path, manifest: dict[str, Any]) -> bool:
    """True when the canonical artifact was written after the arena was spawned."""
    raw = manifest.get("canonical_baseline")
    baseline: dict[str, Any] = raw if isinstance(raw, dict) else {}
    try:
        mtime_ns = int(path.stat().st_mtime_ns)
    except OSError:
        return False
    digest = _sha256(path)
    if digest is None:
        # An unreadable canonical artifact cannot prove it was synthesized; fail closed.
        return False
    if baseline and not baseline.get("existed"):
        return True
    if baseline.get("sha256") and digest != baseline["sha256"]:
        return True
    return mtime_ns > max(int(baseline.get("mtime_ns") or 0), created_ns(manifest))


def _evaluate_manifest_state(
    manifest: dict[str, Any],
    tasks_by_id: dict[str, dict[str, Any]],
    judge_rows: list[dict[str, Any]],
    db_error: Optional[str],
    *,
    include_paths: bool,
) -> dict[str, Any]:
    """Pure arena status/synthesis calculation shared by `evaluate_arena` and `list_arena_summaries`.

    With ``include_paths=False`` the result carries no filesystem path, holdout file count, or
    path-bearing advisory, so it is safe for Dashboard payloads.
    """
    target = str(manifest.get("target") or "define")
    arena_workstream = str(manifest.get("workstream") or "")
    cand_meta = manifest_candidates(manifest)
    advisories: list[str] = [db_error] if db_error else []

    candidates: list[dict[str, Any]] = [
        candidate_state(c, tasks_by_id, target, advisories, include_paths=include_paths) for c in cand_meta
    ]

    raw_judge = manifest.get("judge")
    manifest_judge: dict[str, Any] = raw_judge if isinstance(raw_judge, dict) else {}
    judge_row: Optional[dict[str, Any]] = next((r for r in judge_rows if r["id"] == manifest_judge.get("task_id")), None)
    judge_row = judge_row or (judge_rows[-1] if judge_rows else None)

    all_present = bool(cand_meta) and all(c["status"] not in GONE for c in candidates)
    any_failed = any(c["status"] in FAILED for c in candidates)

    judge_out = judge_state(judge_row, manifest_judge, advisories)

    canonical_path = canonical_artifact_path(arena_workstream, target)
    canonical_info = file_info(canonical_path)
    canonical_exists = bool(canonical_info["exists"] and canonical_info["size_bytes"] > 0)
    canonical_fresh = canonical_exists and _canonical_changed(canonical_path, manifest)
    canonical_where = f" {canonical_info['path']}" if include_paths else ""

    ready = bool(candidates) and all(c["artifact_ready"] for c in candidates)
    judge_done = bool(judge_out and judge_out["status"] == DONE)
    synthesized = bool(ready and all_present and not any_failed and not db_error and judge_done and canonical_fresh)
    if judge_done and not synthesized:
        if not (ready and all_present and not any_failed):
            advisories.append("Judge is done but not every candidate finished with a non-empty artifact; the synthesis is not trusted.")
        if not canonical_exists:
            advisories.append(f"Judge is done but the canonical artifact{canonical_where} is missing or empty.")
        elif not canonical_fresh:
            advisories.append(
                f"Judge is done but the canonical artifact{canonical_where} is unchanged since before the arena was spawned."
            )

    judge_failed = bool(judge_out and judge_out["status"] in FAILED)
    if judge_out is not None and judge_failed:
        advisories.append(
            f"Judge card {judge_out['task_id']} ended in terminal state '{judge_out['status']}'; "
            "re-run or replace it before synthesis."
        )

    status = arena_status(
        candidates,
        judge_out,
        synthesized=synthesized,
        all_present=all_present,
        db_error=db_error,
        any_failed=any_failed,
        judge_failed=judge_failed,
        judge_done=judge_done,
        ready=ready,
    )

    state: dict[str, Any] = {
        "status": status,
        "candidates": candidates,
        "judge": judge_out,
        "ready_for_synthesis": ready,
        "synthesized": synthesized,
        "canonical_artifact_exists": canonical_exists,
        "advisories": advisories,
    }
    if include_paths:
        state["canonical_artifact"] = canonical_info
    return state


def _spawn_judge_card_txn(
    manifest: dict[str, Any],
    manifest_path: Path,
    *,
    aid: str,
    target: str,
    judge: dict[str, Any],
    cand_meta: list[dict[str, Any]],
    repo: dict[str, Any],
    arena_workstream: str,
    effective_strict: bool,
    session_id: Optional[str],
    board: Optional[str],
) -> tuple[Any, Any, bool, Optional[dict[str, Any]]]:
    from hermes_cli.kanban_db_connect import write_txn

    effective_session_id = resolve_calling_session_id(session_id)
    judge_key = f"arena:{aid}:judge"
    try:
        prior_manifest: Optional[bytes] = manifest_path.read_bytes()
    except OSError:
        prior_manifest = None
    updated_manifest: Optional[dict[str, Any]] = None
    committed = False
    try:
        with kanban_spawn_lock(resolve_kanban_db_path(board)), open_board(board) as conn:
            # The manifest write happens inside the judge card's transaction so a failed write
            # rolls the card back: kanban.db and manifest.json must never diverge.
            with write_txn(conn):
                existing = conn.execute(
                    "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived' LIMIT 1", (judge_key,)
                ).fetchone()
                judge_id = create_judge_card(
                    conn,
                    target=target,
                    arena_id=aid,
                    judge=judge,
                    candidates=cand_meta,
                    repo=repo,
                    workstream=arena_workstream,
                    manifest_path=manifest_path,
                    request=str(manifest.get("request") or manifest.get("title") or "").strip(),
                    short_title=str(manifest.get("title") or "arena"),
                    session_id=effective_session_id,
                    board=board,
                )
                row = conn.execute("SELECT status, model_override FROM tasks WHERE id = ?", (judge_id,)).fetchone()
                if existing is None:
                    updated_manifest = {
                        **manifest,
                        "judge": {
                            **{k: judge[k] for k in MANIFEST_JUDGE_KEYS},
                            "task_id": judge_id,
                        },
                        "strict_cross_vendor": effective_strict,
                    }
                    _write_json_atomic(manifest_path, updated_manifest)
            committed = True
            created = existing is None
            if created:
                auto_subscribe_task(conn, judge_id, session_id=effective_session_id)
    except BaseException:
        if not committed and updated_manifest is not None and prior_manifest is not None:
            try:
                if manifest_path.read_bytes() != prior_manifest:
                    _write_bytes_atomic(manifest_path, prior_manifest)
            except OSError:
                pass
        raise
    return judge_id, row, created, updated_manifest


def _maybe_spawn_deferred_judge(
    manifest: dict[str, Any],
    manifest_path: Path,
    *,
    aid: str,
    target: str,
    cand_meta: list[dict[str, Any]],
    ids: list[str],
    judge_model: Any,
    strict_cross_vendor: bool,
    session_id: Optional[str],
    board: Optional[str],
) -> dict[str, Any]:
    """Create the on-demand judge card unless one already exists; ``{error}`` if the repo is gone."""
    arena_workstream = str(manifest.get("workstream") or "")
    raw_judge = manifest.get("judge")
    manifest_judge: dict[str, Any] = raw_judge if isinstance(raw_judge, dict) else {}
    repo = get_repo(str(manifest.get("repo_slug") or manifest.get("repo") or ""))
    if repo is None:
        return {"error": f"Repository {manifest.get('repo')!r} is no longer registered."}
    effective_strict = bool(strict_cross_vendor) or bool(manifest.get("strict_cross_vendor"))
    vendors = {str(c["vendor"]) for c in cand_meta if c.get("vendor")}
    judge = resolve_judge(
        repo_slug=str(repo["slug"]),
        target=target,
        judge_model=judge_model if judge_model not in (None, "", {}) else None,
        candidate_vendors=vendors,
        strict_cross_vendor=effective_strict,
        has_unknown_candidate=any(not c.get("vendor") for c in cand_meta),
        saved_judge=manifest_judge,
    )
    judge_id, row, created, updated_manifest = _spawn_judge_card_txn(
        manifest,
        manifest_path,
        aid=aid,
        target=target,
        judge=judge,
        cand_meta=cand_meta,
        repo=repo,
        arena_workstream=arena_workstream,
        effective_strict=effective_strict,
        session_id=session_id,
        board=board,
    )
    judge_rows = [{"id": judge_id, "status": str(row[0]) if row else "unknown", "model_override": row[1] if row else None}]
    if not (created and updated_manifest is not None):
        return {
            "manifest": manifest,
            "judge_rows": judge_rows,
            "spawned": False,
            "advisories": [f"Judge card {judge_id} already exists; not spawning another."],
        }
    record_transition(
        "spawn_arena_judge",
        workstream=arena_workstream,
        repo_slug=str(repo["slug"]),
        phase=target,
        card_id=judge_id,
        why=f"Arena {aid} judge spawned on demand",
        evidence={
            "arena_id": aid,
            "judge_task_id": judge_id,
            "candidate_task_ids": ids,
            "judge_vendor": judge.get("vendor"),
            "judge_model": judge.get("label"),
            "judge_source": judge.get("source"),
            "judge_cross_vendor": judge["cross_vendor"],
            "strict_cross_vendor": effective_strict,
        },
        result="spawned",
    )
    _notify_spawned({
        "repo_slug": str(repo["slug"]), "workstream": arena_workstream, "new_workstream": False, "target": target,
        "title": str(manifest.get("title") or "arena"), "request": str(manifest.get("request") or ""),
        "cards": [(judge_id, "arena judge")],
    })
    return {
        "manifest": updated_manifest,
        "judge_rows": judge_rows,
        "spawned": True,
        "advisories": [judge["advisory"]] if judge.get("advisory") else [],
    }


def _require_judge_creatable(spawn_judge: bool, workstream: str, board: Optional[str]) -> None:
    """When a judge is asked for, the manifest's Workstream passes the Card creation gate (paused: refused; unknown
    state: ``state_unknown``) before any availability or existing-judge shortcut."""
    if spawn_judge:
        with state_unknown_boundary(workstream), kanban_spawn_lock(resolve_kanban_db_path(board)):
            preflight_card_creation(validate_workstream_slug(workstream), board)


def evaluate_arena(
    *,
    arena_id: Optional[str] = None,
    workstream: Optional[str] = None,
    spawn_judge: bool = False,
    judge_model: Any = None,
    strict_cross_vendor: bool = False,
    session_id: Optional[str] = None,
    board: Optional[str] = None,
    notify: bool = True,
) -> dict[str, Any]:
    """Report an arena's progress from read-only `kanban.db` plus on-disk candidate artifacts.

    With ``spawn_judge`` (and no live judge card yet) it also creates the dependent judge card,
    which is the only `kanban.db` / manifest write this function performs. With ``notify`` (default) the
    outcome is passed to every `add_evaluate_listener` observer.
    """
    aid = optional_arena_id(arena_id)
    manifest_path, error = find_manifest(aid, optional_workstream(workstream))
    if manifest_path is None:
        return {"ok": False, "error": error, "arena_id": aid}
    manifest = load_manifest(manifest_path)
    if manifest is None:
        return {"ok": False, "error": f"Arena manifest unreadable: {manifest_path}", "arena_id": aid}
    if not isinstance(manifest.get("candidates", []), (list, type(None))):
        error = f"Arena manifest malformed (candidates must be a list): {manifest_path}"
        return {"ok": False, "error": error, "arena_id": aid}

    aid = str(manifest["arena_id"])
    target = str(manifest.get("target") or "define")
    arena_workstream = str(manifest.get("workstream") or "")
    _require_judge_creatable(spawn_judge, arena_workstream, board)
    cand_meta = manifest_candidates(manifest)
    ids = [str(c["task_id"]) for c in cand_meta if c.get("task_id")]
    db_path = resolve_kanban_db_path(board)
    tasks, judge_rows, db_error = read_tasks(db_path, ids, aid)
    state = _evaluate_manifest_state(manifest, tasks, judge_rows, db_error, include_paths=True)
    extra_advisories: list[str] = []
    statuses = [c["status"] for c in state["candidates"]]
    all_present = bool(cand_meta) and all(s not in GONE for s in statuses)
    any_failed = any(s in FAILED for s in statuses)

    spawned_judge = False
    if spawn_judge and state["judge"] is None:
        if db_error or not all_present or any_failed:
            extra_advisories.append(
                "Judge not spawned: every candidate card must exist in kanban.db and none may be archived, failed or cancelled."
            )
        else:
            spawn = _maybe_spawn_deferred_judge(
                manifest,
                manifest_path,
                aid=aid,
                target=target,
                cand_meta=cand_meta,
                ids=ids,
                judge_model=judge_model,
                strict_cross_vendor=strict_cross_vendor,
                session_id=session_id,
                board=board,
            )
            if spawn.get("error"):
                return {"ok": False, "error": spawn["error"], "arena_id": aid}
            manifest = spawn["manifest"]
            spawned_judge = spawn["spawned"]
            extra_advisories.extend(spawn["advisories"])
            judge_rows = spawn["judge_rows"]
            state = _evaluate_manifest_state(manifest, tasks, judge_rows, db_error, include_paths=True)
    elif spawn_judge:
        extra_advisories.append(f"Judge card {state['judge']['task_id']} already exists; not spawning another.")
    if notify:
        _notify_evaluated(manifest, tasks, judge_rows, db_error)

    return {
        "ok": True,
        "arena_id": aid,
        "workstream": arena_workstream,
        "repo": manifest.get("repo"),
        "target": target,
        "status": state["status"],
        "candidates": state["candidates"],
        "judge": state["judge"],
        "ready_for_synthesis": state["ready_for_synthesis"],
        "synthesized": state["synthesized"],
        "canonical_artifact_exists": state["canonical_artifact_exists"],
        "canonical_artifact": state["canonical_artifact"],
        "spawned_judge": spawned_judge,
        "manifest_path": str(manifest_path),
        "advisories": state["advisories"] + extra_advisories,
    }


def list_arena_summaries(
    *, workstreams: Iterable[str], db_path: Optional[Path] = None, board: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> list[dict[str, Any]]:
    """Dashboard-safe summaries of every arena of ``workstreams``, newest first.

    Strictly read-only: never creates directories, `kanban.db`, or manifests, and reads `kanban.db`
    with a single ``mode=ro`` query (over a borrowed ``conn`` when given: never closed, its ``sqlite3.Error``
    propagates). Corrupt or unreadable manifests are skipped. Summaries never carry filesystem paths, holdout
    counts, or any string that references holdout.
    """
    found = discover_public_manifests(workstreams)
    if not found:
        return []
    arena_ids = [m["arena_id"] for m in found]
    ids = candidate_task_ids(found)
    kanban = Path(db_path) if db_path is not None else resolve_kanban_db_path(board)
    tasks, judges, db_error = read_arena_tasks(kanban, ids, arena_ids, conn)

    summaries: list[dict[str, Any]] = []
    for manifest in found:
        aid = str(manifest["arena_id"])
        try:
            state = _evaluate_manifest_state(manifest, tasks, judges.get(aid, []), db_error, include_paths=False)
            summaries.append(public_summary(manifest, state))
        except MANIFEST_ERRORS:
            continue
    return summaries


def evaluate_arena_public(
    *, arena_id: Optional[str] = None, workstream: Optional[str] = None, board: Optional[str] = None
) -> dict[str, Any]:
    """`evaluate_arena` with ``spawn_judge=False`` (never writes), projected like `list_arena_summaries`.

    Returns ``{ok: True, arena: <public summary>}``, or ``{ok: False, error}`` with a path-free error
    when the arena is absent, unreadable, or its manifest identity does not match its directory.
    """
    not_found = {"ok": False, "error": "No readable arena found for the given selector."}
    try:
        res = evaluate_arena(arena_id=arena_id, workstream=workstream, spawn_judge=False, board=board, notify=False)
        if not res.get("ok") or not res.get("manifest_path"):
            return not_found
        path = Path(str(res["manifest_path"]))
        manifest = load_manifest(path)
        if manifest is None or not public_manifest_ok(manifest, path.parent.parent.parent.name, path.parent.name):
            return not_found
        aid = str(manifest["arena_id"])
        ids = candidate_task_ids([manifest])
        tasks, judges, db_error = read_arena_tasks(resolve_kanban_db_path(board), ids, [aid])
        state = _evaluate_manifest_state(manifest, tasks, judges.get(aid, []), db_error, include_paths=False)
        return {"ok": True, "arena": public_summary(manifest, state)}
    except MANIFEST_ERRORS:
        return not_found
