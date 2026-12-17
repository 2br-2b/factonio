"""Confirmation-gated control actions: workstream archive, Done, pause and resume, harness audit / approval, panel and
arena evaluation."""

from __future__ import annotations

import importlib
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import HTTPException

from . import bootstrap, validation

_arena = importlib.import_module(f"{bootstrap.PKG_NAME}.arena.arena")
_config = importlib.import_module(f"{bootstrap.PKG_NAME}.config.config")
_harness = importlib.import_module(f"{bootstrap.PKG_NAME}.harness")
_orchestrator = importlib.import_module(f"{bootstrap.PKG_NAME}.orchestrator")
_pause_owner = importlib.import_module(f"{bootstrap.PKG_NAME}.orchestrator.pause_owner")
_projection_actions = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.actions")
_projection_ledger = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.ledger")
_repos = importlib.import_module(f"{bootstrap.PKG_NAME}.repos")
_store_kanban = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.store_kanban")
_vocabulary = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.vocabulary")
_workstream_pause = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.workstream_pause")
_workstream_done = importlib.import_module(f"{bootstrap.PKG_NAME}.orchestrator.workstream_done")


def _archive_status(res: dict[str, Any]) -> int:
    if res.get("db_error"):
        return 503
    if res.get("not_found"):
        return 404
    if res.get("refused"):
        return 409
    return 200 if res.get("ok") else 422


def archive_workstream(workstream: str, payload: Any) -> Any:
    workstream = validation.validate_workstream_slug(workstream)
    body = validation.require_json_object(payload)
    validation.reject_unknown_keys(body, ("confirmed", "why", "repo"))
    validation.require_confirmed(body)
    why = validation.require_clean_str(body, "why", max_len=500)
    repo = validation.require_clean_str(body, "repo")
    res = _repos.archive_workstream(workstream, why=why, repo_spec=repo, actor="human", db_path=validation.kanban_db())
    code = _archive_status(res)
    if code == 200:
        return validation.scrub_public(res)
    if code == 409:
        error = res.get("error")
        detail: Any = {
            "ok": False, "archived": False, "refused": True,
            "running_card_ids": res.get("running_card_ids") or [], "error": error, "code": "conflict",
            "message": error if isinstance(error, str) and error.strip() else "The workstream has running cards.",
        }
    elif code == 503:
        # The store error can name host paths (a directory or dangling-symlink kanban.db); never echo it.
        detail = "kanban.db unreadable"
    else:
        detail = res.get("error") or "archive failed"
    raise HTTPException(status_code=code, detail=validation.scrub_public(detail))


def mark_workstream_done(workstream: str, payload: Any) -> Any:
    """`POST /workstreams/{workstream}/done`: the owner's manual Done (`orchestrator.workstream_done`, actor human)."""
    workstream = validation.validate_workstream_slug(workstream)
    body = validation.require_json_object(payload)
    validation.reject_unknown_keys(body, ("confirmed", "why", "idempotency_key"))
    validation.require_confirmed(body)
    why = validation.require_clean_str(body, "why", max_len=_workstream_done.WHY_MAX_CHARS)
    key = validation.require_clean_str(body, "idempotency_key")
    res = _workstream_done.mark_workstream_done(workstream, why=why, actor="human", idempotency_key=key)
    code = _archive_status(res)
    if code == 200:
        return validation.scrub_public({k: res[k] for k in ("ok", "done", "already_done", "decision_id")})
    if code == 409:
        detail: Any = {"ok": False, "code": "conflict", "refused": True, "error": res.get("error"),
                       "message": res.get("error"), "live_card_ids": res.get("live_card_ids") or [],
                       "open_unit_keys": res.get("open_unit_keys") or []}
    else:
        detail = "a Factonio store is unreadable" if code == 503 else res.get("error") or "Done failed"
    raise HTTPException(status_code=code, detail=validation.scrub_public(detail))


def _owner_pause_action(workstream: str, payload: Any, action: Callable[..., dict[str, Any]],
                        public: Callable[[Any], dict[str, Any]], verb: str) -> Any:
    """`POST /workstreams/{workstream}/pause` and `/resume` (the orchestrator's owner actions, actor ``human``): ``403`` in a
    worker context, ``422`` for a bad slug or body (``confirmed: true``, optional ``why``), ``404`` for an unknown
    Workstream and ``409`` with ``blocked_by`` (``state_unknown``, ``other_board`` or ``resume_incomplete``, the
    last carrying the full resume result) when it is refused; a repeat is a ``200``."""
    if _config.in_worker_context():
        raise validation.forbidden(f"Workstream {verb} is owner-only: it cannot run from a worker.")
    workstream = validation.validate_workstream_slug(workstream)
    body = validation.require_json_object(payload)
    validation.reject_unknown_keys(body, ("confirmed", "why"))
    validation.require_confirmed(body)
    why = validation.require_clean_str(body, "why", max_len=_pause_owner.WHY_MAX_CHARS, multiline=True)
    try:
        res = action(workstream, why=why, actor="human")
    except _store_kanban.WorkstreamOnOtherBoard as exc:
        res = {"ok": False, "workstream": workstream, "blocked_by": exc.blocked_by, "error": str(exc),
               "workstream_board": exc.recorded, "board": exc.here}
    except _vocabulary.StateUnknown as exc:
        res = {"ok": False, "workstream": workstream, "blocked_by": exc.blocked_by, "error": str(exc)}
    code, blocked_by = _workstream_pause.refusal_status(res)
    if code == 200:
        return served_pause(public(res))
    error = str(res.get("error") or f"The {verb} was refused.")
    if blocked_by == "other_board":
        error = _workstream_pause.other_board_error(workstream, verb, _pause_owner.board_label(res.get("workstream_board")),
                                                    _pause_owner.board_label(res.get("board")))
    detail: dict[str, Any] = {"ok": False, "workstream": workstream, "code": "not_found" if code == 404 else "conflict",
                              "blocked_by": blocked_by, "error": error, "message": error}
    if blocked_by == "resume_incomplete":
        detail = {**public(res), **detail}
    raise HTTPException(status_code=code, detail=served_pause(detail))


def served_pause(body: Any) -> Any:
    """Every pause / resume response body, success or refusal, and the `/v2` detail's ``pause`` summary: terminal
    controls stripped, every Hermes home and registered checkout path (and any other host path) redacted, then
    barrier-scrubbed. Running Card titles, the pause's why, warnings and store refusals never say where they live."""
    try:
        registry = _config.list_repos()
    except ValueError:
        registry = {}
    return validation.scrub_public(_projection_ledger.redact_host_paths(body, _watermark.host_roots(registry)))


def pause_workstream(workstream: str, payload: Any) -> Any:
    return _owner_pause_action(workstream, payload, _orchestrator.pause_workstream, _public_pause, "pause")


def resume_workstream(workstream: str, payload: Any) -> Any:
    return _owner_pause_action(workstream, payload, _orchestrator.resume_workstream, _public_resume, "resume")


def _public_pause(res: Any) -> dict[str, Any]:
    return bootstrap.schemas.PauseResponse.model_validate(_workstream_pause.pause_result(res)).model_dump(mode="json")


def _public_resume(res: Any) -> dict[str, Any]:
    return bootstrap.schemas.ResumeResponse.model_validate(_workstream_pause.resume_result(res)).model_dump(mode="json")


def _registered_checkout(slug: str) -> tuple[str, str]:
    """``(registered slug, checkout path)`` of ``slug`` (404 unregistered, 409 missing local checkout)."""
    entry = validation.registered_repo(slug)
    if not isinstance(entry, dict) or not entry.get("slug"):
        raise HTTPException(status_code=404, detail=validation.scrub_public(f"Repository {slug!r} is not registered."))
    repo_slug = str(entry["slug"])
    path = entry.get("path")
    if not (isinstance(path, str) and path.strip() and Path(path).expanduser().is_dir()):
        raise HTTPException(status_code=409, detail=f"Local checkout for {repo_slug} is missing.")
    return repo_slug, path


def audit_repo_harness(slug: str, payload: Any) -> Any:
    body = validation.require_json_object(payload, optional=True)
    validation.reject_unknown_keys(body, ("base_ref",))
    base_ref = validation.require_clean_str(body, "base_ref")
    if base_ref is not None and (base_ref.startswith("-") or any(ch.isspace() for ch in base_ref)):
        raise validation.unprocessable("base_ref must not start with '-' or contain whitespace.")
    repo_slug, path = _registered_checkout(slug)
    try:
        audit = _harness.audit_harness(repo_slug, base_ref=base_ref, actor="human")
    except ValueError as exc:
        message = str(exc)
        aliases = {path, str(Path(path).expanduser()), str(Path(path).expanduser().resolve())}
        for alias in sorted(aliases, key=len, reverse=True):
            message = message.replace(alias, "<checkout>")
        raise validation.unprocessable(validation.scrub_public(message)) from exc
    out = {k: v for k, v in audit.items() if k != "repo_path"}
    return validation.scrub_public({**out, "ok": bool(out.get("ok", True)), "slug": repo_slug})


def _approval_public(res: dict[str, Any], repo_slug: str) -> dict[str, Any]:
    return validation.scrub_public({**{k: v for k, v in res.items() if k != "repo_path"}, "slug": repo_slug})


def get_repo_harness_approval(slug: str) -> Any:
    repo_slug, _ = _registered_checkout(slug)
    try:
        res = _harness.get_harness_approval_status(repo_slug)
    except ValueError as exc:
        raise validation.unprocessable(validation.scrub_public(str(exc))) from exc
    return _approval_public(res, repo_slug)


def approve_repo_harness(slug: str, payload: Any) -> Any:
    if _config.is_worker_profile():
        raise validation.forbidden(_harness.approval.OWNER_ONLY_ERROR)
    body = validation.require_json_object(payload)
    validation.reject_unknown_keys(body, ("confirmed", "expected_digest", "revoke"))
    validation.require_confirmed(body)
    revoke = validation.require_strict_bool(body, "revoke", default=False)
    digest = validation.require_clean_str(body, "expected_digest")
    if revoke == (digest is not None):
        raise validation.unprocessable(
            "Send exactly one of expected_digest (the live digest you reviewed) or revoke: true.")
    repo_slug, _ = _registered_checkout(slug)
    try:
        res = _harness.approve_harness(repo_slug, revoke=bool(revoke), expected_digest=digest, actor="human")
    except _harness.approval.HarnessOwnerOnlyError as exc:
        raise validation.forbidden(validation.scrub_public(str(exc))) from exc
    except ValueError as exc:
        raise validation.unprocessable(validation.scrub_public(str(exc))) from exc
    if res.get("refused"):
        raise HTTPException(status_code=409, detail=_approval_public(res, repo_slug))
    return _approval_public(res, repo_slug)


PANEL_ID_RE = _projection_actions.PANEL_ID_RE


PANEL_EVALUATE_FIELDS = ("panel_id", "workstream", "pr_number", "branch", "confirmed")


def evaluate_panel(payload: Any) -> Any:
    body = validation.require_json_object(payload)
    validation.reject_unknown_keys(body, PANEL_EVALUATE_FIELDS)
    validation.optional_confirmed(body)
    panel_id = validation.require_clean_str(body, "panel_id")
    if panel_id is not None and not PANEL_ID_RE.fullmatch(panel_id):
        raise validation.unprocessable("panel_id must look like vp_<6-32 lowercase hex>.")
    workstream = validation.validate_workstream_slug(body["workstream"]) if "workstream" in body else None
    pr_number = validation.require_strict_pos_int(body, "pr_number")
    branch = validation.require_clean_str(body, "branch")
    if pr_number is not None and branch is not None:
        raise validation.unprocessable("Pass either pr_number or branch, not both.")
    if panel_id is None and workstream is None and pr_number is None and branch is None:
        raise validation.unprocessable("Pass panel_id, workstream, pr_number or branch to select a verification panel.")
    try:
        res = _orchestrator.evaluate_verification_panel(
            panel_id=panel_id, workstream=workstream, pr_number=pr_number, branch=branch, record_trail=True
        )
    except ValueError as exc:
        raise validation.unprocessable(validation.scrub_public(str(exc))) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=validation.scrub_public(str(res.get("error") or "No verification panel found.")))
    return validation.scrub_public(res)


def evaluate_arena(payload: Any) -> Any:
    body = validation.require_json_object(payload)
    validation.reject_unknown_keys(body, ("arena_id", "workstream"))
    arena_id = validation.require_clean_str(body, "arena_id")
    workstream = validation.validate_workstream_slug(body["workstream"]) if "workstream" in body else None
    if arena_id is not None and not _arena.ARENA_ID_RE.fullmatch(arena_id):
        raise validation.unprocessable("arena_id must look like ar_<hex>.")
    if arena_id is None and workstream is None:
        raise validation.unprocessable("Pass arena_id and/or workstream to select an arena.")
    res = _arena.evaluate_arena_public(arena_id=arena_id, workstream=workstream)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=str(res.get("error") or "No arena found."))
    return validation.scrub_public({"ok": True, **res["arena"]})


# --- `POST /v2/inbox/{item_id}/recheck`: a read-only re-check of a guard-reported blocker ---------------------------

_git_cli = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.git_cli")
_git_storage = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.git_storage")
_interventions = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.interventions")
_intervention_reads = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.intervention_reads")
_trail = importlib.import_module(f"{bootstrap.PKG_NAME}.trail")
_watermark = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.watermark")
_epoch_ms = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.workstream_units").epoch_ms
_RECHECK_GIT_TIMEOUT_S = 10
# Serializes this process's re-checks from the throttle read to the append: a concurrent loser waits here, then reads
# the winner's committed row as `throttled`, so it never runs git or waits on (and can time out on) trail.db's write
# lock. Every holder's work is bounded (git timeout, trail.db lock budget). Other processes still dedupe through the
# append's `BEGIN IMMEDIATE`.
_RECHECK_LOCK = threading.Lock()


class RecheckRefused(Exception):
    """A re-check that must not run: ``status`` (403 / 409) and a path-free ``message``."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _modified_now(path: str, slug: str, registry: dict[str, Any]) -> Optional[tuple[bytes, ...]]:
    """The modified tracked files (raw names) of one reported checkout now, or ``None`` (unavailable): the path must literally be
    the registered ``slug``'s root or one of its listed worktrees (`intervention_reads.checkout_root`) and its git
    storage proven self-contained (`git_storage.prove_storage`) before any git process starts; git then runs inert
    and pinned to exactly that storage (`git_cli.inert_status_paths`)."""
    root = _intervention_reads.checkout_root(path, slug, registry)
    storage = _git_storage.prove_storage(os.path.normpath(path), root) if root is not None else None
    if storage is None:
        return None
    try:
        return _git_cli.inert_status_paths(*storage, timeout=_RECHECK_GIT_TIMEOUT_S)
    except (RuntimeError, OSError):
        return None


def _latest_in_trail(card_id: str, request_id: str) -> Callable[[sqlite3.Connection], Optional[str]]:
    """`trail.log_decision_once` ``existing``: inside the append's ``BEGIN IMMEDIATE``, the id of a re-check of
    ``request_id`` recorded less than the throttle window ago (a concurrent caller won), else ``None``."""
    def existing(conn: sqlite3.Connection) -> Optional[str]:
        latest = _interventions.latest_recheck(_intervention_reads.card_trail_rows(conn, card_id), request_id)
        throttled = _interventions.recheck_throttled(latest, int(time.time() * 1000))
        return str(latest["id"]) if throttled and latest is not None else None
    return existing


def recheck_blocker(item_id: str, payload: Any, load_item: Callable[[str], Optional[dict[str, Any]]],
                    registry: dict[str, Any]) -> dict[str, Any]:
    """Re-check the condition a guard reported on the served inbox item ``item_id`` (``load_item``): read
    ``git status`` of every reported checkout (each resolved to the one registered Repository the item names;
    nothing outside it is ever read) and append one ``blocker_recheck`` Trail row; nothing else is written or run.
    Concurrent calls: this process runs one re-check at a time (`_RECHECK_LOCK`) and the throttle check and the append
    share one ``BEGIN IMMEDIATE`` transaction, so within the throttle window exactly one row is written and every other
    caller returns that row with ``throttled: true`` (in this process without running git or writing).
    Checked in order: `RecheckRefused` 403 (worker context), ``HTTPException`` 422 for a body with any key but
    ``confirmed`` (``true``), then `RecheckRefused` 404 (no such open item) and 409 (not re-checkable);
    `watermark.StoreUnavailableError` when a store is unreadable."""
    if _config.in_worker_context():
        raise RecheckRefused(403, "forbidden", "A blocker re-check is owner-only: it cannot run from a worker.")
    body = validation.require_json_object(payload, optional=True)
    validation.reject_unknown_keys(body, _projection_actions.RECHECK_BLOCKER_BODY)
    validation.optional_confirmed(body)
    item = load_item(item_id)
    if item is None:
        raise RecheckRefused(404, "not_found", "No open inbox item has that id.")
    card_id, brief = item.get("card_id"), item.get("intervention") or {}
    if not isinstance(card_id, str) or not _interventions.recheckable(brief):
        raise RecheckRefused(409, "not_recheckable", "This item has no condition that can be checked again.")
    with _RECHECK_LOCK:
        return _recheck_once(card_id, item, brief, registry)


def _recheck_once(card_id: str, item: dict[str, Any], brief: dict[str, Any], registry: dict[str, Any]) -> dict[str, Any]:
    facts = _intervention_reads.load_recheck(card_id)
    target = _interventions.recheck_target(facts["event"], facts["rows"])
    if target is None:
        raise RecheckRefused(409, "not_recheckable", "This item has no condition that can be checked again.")
    request_id, paths = target
    latest = _interventions.latest_recheck(facts["rows"], request_id)
    if _interventions.recheck_throttled(latest, int(time.time() * 1000)) and latest is not None:
        return _interventions.recheck_result(latest, throttled=True)
    slug = brief["condition"]["repo"]
    check, files = _interventions.recheck_verdict([_modified_now(p, slug, registry) for p in paths])
    try:
        row, status = _trail.log_decision_once(
            _interventions.RECHECK_DECISION, existing=_latest_in_trail(card_id, request_id), actor="human",
            card_id=card_id, workstream=item.get("workstream"), result="recorded",
            why=f"Blocker re-checked: {check}.", evidence=_interventions.recheck_evidence(request_id, check, files))
    except (sqlite3.Error, OSError) as exc:
        raise _watermark.StoreUnavailableError("trail.db is unavailable: the re-check was not recorded.") from exc
    stored = _interventions.latest_recheck([{**row, "ts_ms": _epoch_ms(row.get("ts"))}], request_id)
    if stored is None:
        raise _watermark.StoreUnavailableError("trail.db is unavailable: the re-check cannot be read back.")
    return _interventions.recheck_result(stored, throttled=status != "written")
