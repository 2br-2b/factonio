"""Factonio dashboard API routes mounted at `/api/plugins/factonio/`.

Every route is declared here; the v1 route bodies live in sibling `dashboard/` modules, which this file imports as
one per-checkout package (`_dashboard_root`) however it was loaded itself.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.machinery
import importlib.util
import json
import os as os  # facade: tests patch plugin_api.os (same stdlib module report.py uses)
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _dashboard_root() -> str:
    """A package rooted at this checkout (path-keyed name, created once), so `dashboard/*.py` load as
    ``<root>.dashboard.<module>`` and import each other relatively whether this file was imported as
    `dashboard.plugin_api`, through a file spec, or by the Hermes plugin host."""
    name = "factonio_dashboard_" + hashlib.sha256(str(_PLUGIN_ROOT).encode("utf-8")).hexdigest()[:16]
    if name not in sys.modules:
        spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
        spec.submodule_search_locations = [str(_PLUGIN_ROOT)]
        sys.modules[name] = importlib.util.module_from_spec(spec)
    return name


_DASHBOARD = _dashboard_root()
_bootstrap = importlib.import_module(f"{_DASHBOARD}.dashboard.bootstrap")
_PKG_NAME = _bootstrap.PKG_NAME
_bind_package = _bootstrap.bind_package
_schemas = _bootstrap.schemas
_config = importlib.import_module(f"{_PKG_NAME}.config.config")
_metrics = importlib.import_module(f"{_PKG_NAME}.metrics")
_profile_setup = importlib.import_module(f"{_PKG_NAME}.setup.profile_setup")
_projection_events = importlib.import_module(f"{_PKG_NAME}.projections.events")
_projection_inbox = importlib.import_module(f"{_PKG_NAME}.projections.inbox")
_projection_intervention_reads = importlib.import_module(f"{_PKG_NAME}.projections.intervention_reads")
_projection_interventions = importlib.import_module(f"{_PKG_NAME}.projections.interventions")
_projection_ledger = importlib.import_module(f"{_PKG_NAME}.projections.ledger")
_projection_repos = importlib.import_module(f"{_PKG_NAME}.projections.repos")
_projection_insights = importlib.import_module(f"{_PKG_NAME}.projections.insights")
_projection_memo = importlib.import_module(f"{_PKG_NAME}.projections.memo")
_projection_taxonomy = importlib.import_module(f"{_PKG_NAME}.projections.taxonomy")
_projection_watermark = importlib.import_module(f"{_PKG_NAME}.projections.watermark")
_projection_workstreams = importlib.import_module(f"{_PKG_NAME}.projections.workstreams")
_projection_workstream_pause = importlib.import_module(f"{_PKG_NAME}.projections.workstream_pause")
_projection_status_shares = importlib.import_module(f"{_PKG_NAME}.projections.status_shares")
_repos = importlib.import_module(f"{_PKG_NAME}.repos")
_trail = importlib.import_module(f"{_PKG_NAME}.trail")
_validators = importlib.import_module(f"{_PKG_NAME}.foundation.validators")
_validation = importlib.import_module(f"{_DASHBOARD}.dashboard.validation")
_repo_views = importlib.import_module(f"{_DASHBOARD}.dashboard.repo_views")
_v1_reads = importlib.import_module(f"{_DASHBOARD}.dashboard.v1_reads")
_report = importlib.import_module(f"{_DASHBOARD}.dashboard.report")
_control_actions = importlib.import_module(f"{_DASHBOARD}.dashboard.control_actions")
_change_actions = importlib.import_module(f"{_DASHBOARD}.dashboard.change_actions")
_v2_writes = importlib.import_module(f"{_DASHBOARD}.dashboard.v2_writes")
_evidence_drafter = importlib.import_module(f"{_DASHBOARD}.dashboard.evidence_drafter")

# The Hermes core modules every sidebar read resolves lazily (`resolve_kanban_db_path`, the worker-profile check),
# imported once with the router so a cold first request never imports (or compiles) them under the import lock that
# serializes concurrent readers; absent Hermes keeps the readers' own fallbacks.
for _hermes_module in ("hermes_cli.kanban_db", "hermes_cli.profiles"):
    with contextlib.suppress(ImportError):
        importlib.import_module(_hermes_module)

# Names tests (and older callers) reach on this module.
_orchestrator = importlib.import_module(f"{_PKG_NAME}.orchestrator")
_summaries = importlib.import_module(f"{_PKG_NAME}.summaries")
_kanban_db = _validation.kanban_db
_serialize_repo = _repo_views.serialize_repo
_repo_defaults = _repo_views.repo_defaults
_safe_overlap_rebase_policy = _repo_views.safe_overlap_rebase_policy
_kick_summary_drainer = _v1_reads.kick_summary_drainer
_kick_gate_refresh = _v1_reads.kick_gate_refresh
_HUMAN_DECISION_FIELDS = _change_actions.HUMAN_DECISION_FIELDS
_PUBLISH_FIELDS = _change_actions.PUBLISH_FIELDS
_LAND_FIELDS = _change_actions.LAND_FIELDS
_REFRESH_GATE_FIELDS = _change_actions.REFRESH_GATE_FIELDS
_COUNTERSIGN_FIELDS = _change_actions.COUNTERSIGN_FIELDS
_PANEL_EVALUATE_FIELDS = _control_actions.PANEL_EVALUATE_FIELDS
PANEL_ID_RE = _control_actions.PANEL_ID_RE
_V2_DECISION_FIELDS = _v2_writes.V2_DECISION_FIELDS

router = APIRouter()
Range = Literal["1d", "3d", "7d", "30d", "90d", "all"]


# Capability manifest advertised by `GET /status`: capability -> (METHOD, route path). Clients gate features on these
# identifiers (an open enum) instead of probing routes; append new ones, never rename one a client may use.
_CAPABILITY_ROUTES: dict[str, tuple[str, str]] = {
    "arena_evaluate": ("POST", "/arenas/evaluate"),
    "countersign": ("POST", "/countersign"),
    "harness_approve": ("POST", "/repos/{slug}/harness/approve"),
    "harness_audit": ("POST", "/repos/{slug}/harness/audit"),
    "land_change": ("POST", "/land-change"),
    "metrics_history": ("GET", "/metrics/history"),
    "panel_evaluate": ("POST", "/panels/evaluate"),
    "publish_change": ("POST", "/publish-change"),
    "record_decision": ("POST", "/trail/decisions"),
    "refresh_gate": ("POST", "/changes/{slug}/{change_id}/refresh-gate"),
    "repo_settings": ("PATCH", "/repos/{slug}"),
    "trail_audit": ("GET", "/trail/audit"),
    "workstream_archive": ("POST", "/workstreams/{workstream}/archive"),
    "workstream_done": ("POST", "/workstreams/{workstream}/done"),
    "workstream_pause": ("POST", "/workstreams/{workstream}/pause"),
    "workstream_resume": ("POST", "/workstreams/{workstream}/resume"),
    "workstream_report": ("GET", "/workstreams/{workstream}/report"),
    "v2_events": ("GET", "/v2/events"),
    "v2_evidence_draft": ("POST", "/v2/trail/evidence-draft"),
    "v2_inbox": ("GET", "/v2/inbox"),
    "v2_insights": ("GET", "/v2/insights"),
    "v2_insights_performance": ("GET", "/v2/insights"),
    "v2_interventions": ("GET", "/v2/inbox/{item_id}"),
    "v2_recheck_blocker": ("POST", "/v2/inbox/{item_id}/recheck"),
    "v2_meta_taxonomy": ("GET", "/v2/meta/taxonomy"),
    "v2_policy": ("GET", "/v2/policy"),
    "v2_refresh": ("POST", "/v2/refresh"),
    "v2_repos": ("GET", "/v2/repos"),
    "v2_trail": ("GET", "/v2/trail"),
    "v2_trail_decisions": ("POST", "/v2/trail/decisions"),
    "v2_workstreams": ("GET", "/v2/workstreams"),
    "specialist_reviewers": ("PATCH", "/repos/{slug}"),
}


@router.get("/status")
def status(profile: Optional[str] = Query(None)):
    """High-level status pill and readiness summary, validated through `schemas.StatusResponse`."""
    attention, mark = _status_attention()  # first: joins the cold sidebar read whose shares `counts` reuses
    counts, repos = _status_counts(mark)
    models = _config.resolve_all_phase_models()
    warning = _config.check_cross_model_warning()
    payload = {
        "ok": True,
        "repos_count": len(repos),
        "counts": counts,
        "models": models,
        "cross_model_warning": warning,
        "api_version": _schemas.API_VERSION,
        "capabilities": sorted(_CAPABILITY_ROUTES),
        "attention": attention,
    }
    return _schemas.StatusResponse.model_validate(payload).model_dump(mode="json")


def _status_counts(mark: Any = None) -> tuple[dict[str, int], dict[str, Any]]:
    """``(counts, registered repos)``: `metrics.status_counts` memoized by the `kanban.db` / `trail.db` / `repos.json`
    watermark (``mark``, the same request's attention read, else read now), read first so a stored value is never
    older than its version. Any store read error (nested `trail.db`, `repos.json` and snapshot reads included) or an
    unreadable watermark falls back to the unmemoized, fail-soft read (never memoized)."""
    try:
        mark = _projection_watermark.read_watermark() if mark is None else mark
    except _projection_watermark.StoreUnavailableError:
        repos = _validation.registered_repos()
        return _metrics.status_counts(_kanban_db(), repos=repos), repos
    repos, db = _validation.registered_repos(), _kanban_db()
    key = ("status_counts", os.path.realpath(db), os.path.realpath(_trail.trail_db_path()))
    version = _projection_status_shares.status_version(mark)
    shares = _projection_status_shares.status_shares(mark)  # decided by a read of this exact store state, if any
    def compute() -> dict[str, int]:
        counts = _metrics.status_counts_or_raise(db, repos=repos, shares=shares)
        if shares is not None and _projection_status_shares.status_version(_projection_watermark.read_watermark()) != version:
            raise _projection_watermark.StoreChangedError("status shares changed during the counts read")
        return counts

    try:
        counts = _projection_memo.get_or_compute(key, version, compute)
    except (sqlite3.Error, OSError, _projection_watermark.StoreUnavailableError):
        return _metrics.status_counts(db, repos=repos), repos
    return dict(counts), repos


def _status_attention() -> tuple[Optional[dict[str, Any]], Any]:
    """``(attention, watermark)``: the `GET /v2/inbox?scope=global` ``summary`` (same memoized snapshot, validated and
    scrubbed the same way) and the watermark of that read, or ``(None, None)`` while a store it reads is unreadable:
    ``/status`` itself stays up, and never reports a false zero."""
    try:
        read, body = _inbox_read(None)
    except _projection_watermark.StoreUnavailableError:
        return None, None
    return _v2_public(_schemas.AttentionSummaryV2, body["summary"]), read.mark


@router.get("/repos")
def repos(profile: Optional[str] = Query(None)):
    """Registered repositories with explicit/effective settings plus global defaults."""
    return _repo_views.list_repos()


@router.get("/repos/{slug}")
def repo_detail(slug: str, profile: Optional[str] = Query(None)):
    """One registered repository with explicit/effective settings (same shape as a `GET /repos` item)."""
    return _repo_views.repo_detail(slug)


@router.patch("/repos/{slug}")
def patch_repo(
    slug: str,
    payload: Any = Body(...),
    profile: Optional[str] = Query(None),
):
    """Update editable parameters of a registered repository (explicit human confirmation, actor human)."""
    return _repo_views.patch_repo(slug, payload)


@router.get("/models")
def models(repo: Optional[str] = Query(None), profile: Optional[str] = Query(None)):
    """Resolved per-phase provider and model matrix (HTTP 503 when ``repo`` is given and repos.json is corrupt)."""
    return _repo_views.models(repo)


@router.get("/metrics")
def metrics(
    range: Range = Query("30d"),
    workstream: Optional[str] = Query(None),
    profile: Optional[str] = Query(None),
    tenant: Optional[str] = Query(None, include_in_schema=False),
):
    """Phase durations, Code Check vs Behavior Check pass rates, rework, and escape rate."""
    _validation.reject_retired_tenant(tenant)
    try:
        return _metrics.compute_metrics(_kanban_db(), range_key=range, workstream=workstream)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/metrics/history")
def metrics_history(
    repo: Optional[str] = Query(None),
    workstream: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    profile: Optional[str] = Query(None),
    tenant: Optional[str] = Query(None, include_in_schema=False),
):
    """Long-term `trail.db` metric snapshots, oldest -> newest: `{snapshots, summary, filters}`."""
    _validation.reject_retired_tenant(tenant)
    try:
        return _trail.metrics_history_payload(workstream=workstream, repo=repo, source=source, since=since, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (sqlite3.Error, OSError) as exc:
        raise HTTPException(status_code=503, detail="trail.db metric history unavailable") from exc


@router.get("/cards")
def cards(
    session_id: Optional[str] = Query(None),
    workstream: Optional[str] = Query(None),
    limit: Optional[int] = Query(None, ge=1, le=2000),
    ungrouped: bool = Query(False),
    profile: Optional[str] = Query(None),
    tenant: Optional[str] = Query(None, include_in_schema=False),
):
    """Kanban cards for the focused chat session or workstream.

    A ``workstream`` (and / or ``session_id``) scope returns every live card of its workstreams unless ``limit`` is
    given; ``ungrouped=true`` with a ``session_id`` returns that session's workstream-less cards. Only the unscoped
    view keeps the newest 100 by default.

    ``workstreams[workstream].mechanical_verifications`` (read-only Mechanical Verification summaries: completed receipts with
    timings, merged with active live Mechanical Verification progress), ``workstreams[workstream].governing_trail``
    (unwindowed panel / design / merged-PR `trail.db` rows, projected to an allowlisted public shape; ``null`` when
    unreadable) and ``workstreams[workstream].change_gates`` (stored remote Merge Gate snapshots) are re-scrubbed here, and the opt-in `summaries.db` fields
    are re-checked against the barrier (tainted values are dropped); the whole payload then goes through the public
    serializer. Due `pending` summaries kick the background drainer without blocking; nothing is ever enqueued here.
    An explicit ``workstream`` fetch (an expanded workstream) also kicks the bounded background Merge Gate refresher for
    its open, unmerged remote Changes whose snapshot is missing or stale; the response never waits on the forge.
    """
    return _v1_reads.cards(session_id, workstream, limit, ungrouped, tenant)


@router.get("/workstreams")
def workstreams(
    session_id: Optional[str] = Query(None),
    profile: Optional[str] = Query(None),
    tenant: Optional[str] = Query(None, include_in_schema=False),
):
    """Workstream-first collapsed summaries of every workstream of the focused chat session (no card payloads).

    ``{session_id, workstreams: [...], counts}``; a missing or blank ``session_id`` fails closed to the empty
    payload. Opt-in names, ``fallback_name`` topics and attention subtitles are re-checked against the barrier
    (tainted: ``null``), path keys never leave, and the whole payload goes through the public serializer. The
    retired ``tenant`` query parameter fails closed (422).
    """
    return _v1_reads.workstreams(session_id, tenant)


@router.get("/trail")
def trail(
    workstream: Optional[str] = Query(None),
    repo: Optional[str] = Query(None),
    phase: Optional[str] = Query(None),
    card_id: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    actor: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    signal: Optional[str] = Query(None),
    include_superseded: Optional[bool] = Query(None),
    profile: Optional[str] = Query(None),
    tenant: Optional[str] = Query(None, include_in_schema=False),
):
    """Append-only decision trail from `trail.db` (read-only): `{decisions, summary, filters, workstream_names}`.

    ``q`` also matches a workstream's human name from `summaries.db` (``workstream_names``, keyed by workstream).
    """
    return _v1_reads.trail(workstream, repo, phase, card_id, limit, actor, q, signal, include_superseded, tenant)


@router.get("/trail/audit")
def trail_audit(
    workstream: Optional[str] = Query(None),
    repo: Optional[str] = Query(None),
    phase: Optional[str] = Query(None),
    card_id: Optional[str] = Query(None),
    profile: Optional[str] = Query(None),
    tenant: Optional[str] = Query(None, include_in_schema=False),
):
    """Read-only `trail --audit` findings (`mode=ro`); `503` when `trail.db` is unreadable."""
    return _v1_reads.trail_audit(workstream, repo, phase, card_id, tenant)


@router.get("/trail/{decision_id}")
def trail_decision(decision_id: str, profile: Optional[str] = Query(None)):
    """One decision by id, `{decision}`, so lineage links can reach rows outside a `/trail` window."""
    return _v1_reads.trail_decision(decision_id)


@router.post("/trail/decisions", status_code=201)
def log_human_decision(
    request: Request, response: Response, payload: Any = Body(None), profile: Optional[str] = Query(None)
):
    """Append one human decision/note (`actor` is always `human`); corrections supersede, never mutate.

    An optional idempotency key makes retries safe: the same key and request replay the stored row (`200`,
    ``replayed: true``); the same key with a different request is a `409`.
    """
    return _change_actions.log_human_decision(request, response, payload)


@router.get("/workstreams/{workstream}/report")
def workstream_report(workstream: str, profile: Optional[str] = Query(None)):
    """`<runs>/<workstream>/investigation.md` as bounded, holdout-scrubbed text; never a path, never a write."""
    return _report.workstream_report(workstream)


@router.post("/workstreams/{workstream}/archive")
def archive_workstream_route(workstream: str, payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Archive every Factonio card of ``workstream`` (explicit human confirmation; refuses while any card runs)."""
    return _control_actions.archive_workstream(workstream, payload)


@router.post("/workstreams/{workstream}/pause")
def pause_workstream_route(workstream: str, payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Pause ``workstream`` at its next transition (owner-only, ``{confirmed: true, why?}``, actor human; a repeat is
    ``already_paused``): `orchestrator.pause_workstream`. ``409`` ``state_unknown`` / ``other_board`` when refused."""
    return _control_actions.pause_workstream(workstream, payload)


@router.post("/workstreams/{workstream}/resume")
def resume_workstream_route(workstream: str, payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Resume a paused ``workstream`` from its live state (owner-only, ``{confirmed: true, why?}``, actor human; a
    repeat is ``already_resumed``): `orchestrator.resume_workstream`. ``409`` ``state_unknown`` / ``other_board``,
    or ``resume_incomplete`` with the full resume result when it could not finish (still paused)."""
    return _control_actions.resume_workstream(workstream, payload)


@router.post("/workstreams/{workstream}/done")
def mark_workstream_done_route(workstream: str, payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Mark ``workstream`` Done (explicit human confirmation; refuses while a card is live or a started unit's Change
    is neither merged nor closed; a repeat is ``already_done``)."""
    return _control_actions.mark_workstream_done(workstream, payload)


@router.post("/repos/{slug}/harness/audit")
def audit_repo_harness(slug: str, payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Read-only `.factonio/` drift audit of a registered checkout, logged as `harness_audit` (actor human)."""
    return _control_actions.audit_repo_harness(slug, payload)


@router.get("/repos/{slug}/harness/approval")
def get_repo_harness_approval(slug: str, profile: Optional[str] = Query(None)):
    """Read-only: the live `.factonio/` command digest and command list vs the owner-approved digest."""
    return _control_actions.get_repo_harness_approval(slug)


@router.post("/repos/{slug}/harness/approve")
def approve_repo_harness(slug: str, payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Approve the exact live command digest (``expected_digest`` must match it) or ``revoke`` the approval;
    explicit human confirmation, recorded with actor ``human``. Owner-only: refused (403) from a worker origin."""
    return _control_actions.approve_repo_harness(slug, payload)


@router.post("/publish-change")
def publish_change_route(payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Publish a locally verified branch at its exact verified SHA (explicit human confirmation)."""
    return _change_actions.publish_change(payload)


@router.post("/changes/{slug}/{change_id}/refresh-gate")
def refresh_change_gate_route(slug: str, change_id: str, payload: Any = Body(None),
                              profile: Optional[str] = Query(None)):
    """Bounded, deduplicated live Merge Gate refresh of one numbered remote Change (GitHub PR / GitLab MR).

    Optional JSON body ``{expected_head_sha?, workstream?, confirmed?: true}``. ``200`` ``{ok: true, snapshot,
    head_sha_matches}`` on success; ``502`` ``{ok: false, error, snapshot, head_sha_matches}`` (the error snapshot,
    or the last stored one) when the forge query fails or times out; ``422`` for an invalid ``change_id`` / body or a
    local-forge / local-only repository; ``404`` for an unregistered ``slug``; ``503`` when ``repos.json`` is
    unreadable. Barrier-scrubbed and never echoes raw forge output.
    """
    return _change_actions.refresh_change_gate(slug, change_id, payload)


@router.post("/land-change")
def land_change_route(payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Land a verified Change (PR / MR number, or a local branch) at its exact HEAD SHA through the Merge Gate
    (explicit human confirmation, actor human)."""
    return _change_actions.land_change(payload)


@router.post("/countersign", status_code=201)
def countersign_route(
    request: Request, response: Response, payload: Any = Body(None), profile: Optional[str] = Query(None)
):
    """Owner countersign of a rejected / inconclusive verification round (``actor`` is always ``human``), or a
    ``revoke`` of one. ``201`` ``{ok, countersign, reconciled}`` / ``{ok, revoked}``; ``200`` with ``replayed`` or
    ``already_countersigned``; ``403`` from a worker origin (checked first); ``422`` invalid input; ``404``
    unregistered repo; ``409`` ``{ok: false, error, code: "conflict", message, expected: {verify_card_ids, panel_id}}``
    state conflict; ``502``
    forge read failure; ``503`` `trail.db` / `repos.json` unavailable. Nothing is written on any error."""
    return _change_actions.countersign(request, response, payload)


@router.post("/panels/evaluate")
def evaluate_panel(payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Re-aggregate a verification panel from read-only `kanban.db`; logs a terminal consensus once."""
    return _control_actions.evaluate_panel(payload)


@router.post("/arenas/evaluate")
def evaluate_arena_route(payload: Any = Body(None), profile: Optional[str] = Query(None)):
    """Read-only arena progress (never spawns a judge), as a path-free public arena summary."""
    return _control_actions.evaluate_arena(payload)


@router.get("/doctor")
def doctor(profile: Optional[str] = Query(None)):
    """Environment and profile readiness report."""
    return _profile_setup.run_doctor(_PLUGIN_ROOT)


# --- /v2 read models ------------------------------------------------------------------------------------------
_V2_IGNORED_PARAMS = ("profile",)


_EVENTS_WAIT_MAX_S = 25


_EVENTS_POLL_S = 0.5


_WAIT_RE = re.compile(r"0|[1-9][0-9]?")


def _v2_error(status: int, code: str, message: str, headers: Optional[dict[str, str]] = None) -> HTTPException:
    """The `/v2` error envelope ``{"detail": {"code", "message"}}`` (validated through `schemas.V2Error`)."""
    body = _schemas.V2Error.model_validate({"detail": {"code": code, "message": _validation.scrub_public(message)}})
    return HTTPException(status_code=status, detail=body.model_dump(mode="json")["detail"], headers=headers)


def _v2_query(request: Request, allowed: tuple[str, ...]) -> dict[str, str]:
    """The single-valued ``allowed`` query parameters; any other (or repeated) parameter is a ``422``. Raw names and
    values are never echoed back."""
    params = request.query_params
    known = (*allowed, *_V2_IGNORED_PARAMS)
    if any(key not in known for key in params.keys()):
        raise _v2_error(422, "invalid_request", f"Unknown query parameter; allowed: {', '.join(allowed) or 'none'}.")
    if any(len(params.getlist(key)) > 1 for key in params.keys()):
        raise _v2_error(422, "invalid_request", "Each query parameter may be sent at most once.")
    return {key: params[key] for key in params.keys() if key in allowed}


def _v2_public(model: Any, payload: Any) -> dict[str, Any]:
    """``payload`` validated through ``model``, barrier-scrubbed, then re-validated (a redaction never breaks shape)."""
    scrubbed = _validation.scrub_public(model.model_validate(payload).model_dump(mode="json"))
    return dict(model.model_validate(scrubbed).model_dump(mode="json"))


@router.get("/v2/meta/taxonomy")
def v2_meta_taxonomy(request: Request):
    """Canonical decision types (with legacy aliases), results, categories, stages, statuses, inbox kinds and the
    phases `POST /v2/trail/decisions` accepts."""
    _v2_query(request, ())
    return _v2_public(_schemas.TaxonomyResponse, _projection_taxonomy.taxonomy_payload())


def _events_wait(raw: Optional[str]) -> int:
    if raw is None:
        return 0
    if not _WAIT_RE.fullmatch(raw) or int(raw) > _EVENTS_WAIT_MAX_S:
        raise _v2_error(422, "invalid_request", f"wait must be an integer number of seconds 0..{_EVENTS_WAIT_MAX_S}.")
    return int(raw)


# One list member: unquoted text and whole quoted strings, so a comma inside a quoted entity tag never splits it.
_ETAG_MEMBER_RE = re.compile(r'(?:[^,"]|"[^"]*"?)+')


def _if_none_match(request: Request) -> tuple[set[str], bool]:
    """``(entity tags, wildcard)`` of ``If-None-Match``: tags (weak or strong) unquoted; ``wildcard`` iff a member is
    the bare ``*`` (RFC 9110 13.1.2), never a quoted ``"*"``."""
    tags, wildcard = set(), False
    for raw in request.headers.getlist("if-none-match"):
        for part in _ETAG_MEMBER_RE.findall(raw):
            tag = part.strip()
            wildcard |= tag == "*"
            tag = tag.removeprefix("W/")
            tags.add(tag[1:-1] if len(tag) >= 2 and tag[0] == tag[-1] == '"' else tag)
    return tags, wildcard


@router.get("/v2/events")
def v2_events(request: Request):
    """Change feed ``{cursor, reset, events[]}`` after ``since``; ``wait=0..25`` long-polls (watermark re-read every
    0.5 s); ``ETag: "<cursor>"`` and ``If-None-Match`` -> ``304`` when nothing changed."""
    query = _v2_query(request, ("since", "wait"))
    since = None
    if "since" in query:
        try:
            since = _projection_watermark.decode_cursor(query["since"])
        except ValueError:
            raise _v2_error(422, "invalid_request", "since must be a cursor returned by GET /v2/events.") from None
    deadline = time.monotonic() + _events_wait(query.get("wait"))
    tags, wildcard = _if_none_match(request)
    while True:
        try:
            events, cursor, reset = _projection_events.changes_since(since)
        except _projection_watermark.StoreUnavailableError as exc:
            raise _v2_error(503, "store_unavailable", str(exc)) from None
        matched = wildcard or cursor in tags
        changed = (bool(events) or reset) if since is not None else not matched
        remaining = deadline - time.monotonic()
        if changed or remaining <= 0:
            break
        time.sleep(min(_EVENTS_POLL_S, remaining))
    headers = {"ETag": f'"{cursor}"', "Cache-Control": "no-store"}
    if not events and not reset and matched:
        return Response(status_code=304, headers=headers)
    body = _v2_public(_schemas.EventsResponse, {"cursor": cursor, "reset": reset, "events": events})
    return JSONResponse(body, headers=headers)


def _v2_store(load: Callable[[], Any]) -> Any:
    """``load()``, or a ``503 store_unavailable`` (path-free) when a store it reads is unreadable or corrupt."""
    try:
        return load()
    except _projection_watermark.StoreUnavailableError as exc:
        raise _v2_error(503, "store_unavailable", str(exc)) from None


@router.get("/v2/repos")
def v2_repos(request: Request):
    """Registered repositories (policy fields with their inheritance source, phase models, harness trust) plus the
    global defaults; ``503`` when `config.yaml` or `repos.json` is corrupt (never an empty registry)."""
    _v2_query(request, ())
    return _v2_public(_schemas.ReposResponse, _projection_repos.list_view(_v2_store(_projection_repos.load_repos)))


def _v2_repo(request: Request, slug: str) -> dict[str, Any]:
    _v2_query(request, ())
    repo = _projection_repos.find_repo(_v2_store(_projection_repos.load_repos), slug)
    if repo is None:
        raise _v2_error(404, "not_found", "Repository is not registered.")
    return repo


@router.get("/v2/repos/{slug}")
def v2_repo(slug: str, request: Request):
    """One registered repository (a `GET /v2/repos` item plus its full ``specialist_policy``); ``404`` when not
    registered."""
    return _v2_public(_schemas.RepoDetailV2, _v2_repo(request, slug))


@router.get("/v2/repos/{slug}/harness")
def v2_repo_harness(slug: str, request: Request):
    """Read-only harness trust of one repository: live vs approved digest, command diff, approve / revoke actions."""
    return _v2_public(_schemas.RepoHarnessV2, _v2_repo(request, slug)["harness"])


@router.get("/v2/policy")
def v2_policy(request: Request):
    """Global defaults, phase models, Verification Panel, precedence, watchdog and a spawn-free Doctor summary
    (memoized 60 s); ``503`` when `config.yaml` or `repos.json` is corrupt."""
    _v2_query(request, ())
    return _v2_public(_schemas.PolicyResponse, _v2_store(lambda: _projection_repos.load_policy(_PLUGIN_ROOT)))


def _v2_registry() -> dict[str, dict[str, Any]]:
    """`config.list_repos`, or ``503 store_unavailable`` when ``repos.json`` is corrupt."""
    try:
        return _config.list_repos()
    except ValueError:
        raise _v2_error(503, "store_unavailable", _validation.REGISTRY_UNAVAILABLE) from None


@router.get("/v2/trail")
def v2_trail(request: Request):
    """Keyset decision ledger ``{items, next_cursor, has_more, total_count, facets}``, newest first (``ts DESC, id
    DESC``): ``limit`` 1..200, ``before=<next_cursor>``, ``preset``, ``since`` / ``until``, ``repo``, ``repo_scope``,
    ``workstream``, ``q``, ``unit`` (with ``workstream``: its rows by card or ``evidence.unit``). Page, count and
    facets come from one `trail.db` read snapshot."""
    params = _v2_query(request, _projection_ledger.QUERY_PARAMS)
    try:
        query = _projection_ledger.parse_query(params)
    except ValueError as exc:
        raise _v2_error(422, "invalid_request", str(exc)) from None
    if query.unit is not None and (ws := query.workstream) is not None:
        views = _v2_store(lambda: _projection_workstreams.load_views(only=ws))
        card_ids = _projection_workstreams.unit_card_ids(views[0][0], query.unit) if views else frozenset()
        query = _projection_ledger.with_unit_cards(query, card_ids)
    registered = _v2_registry()
    try:
        body = _projection_ledger.load_ledger(query, registered)
    except _projection_watermark.StoreUnavailableError as exc:
        raise _v2_error(503, "store_unavailable", str(exc)) from None
    body["evidence_draft"] = {"model_configured": _config.resolve_explicit_evidence_model() is not None}
    return _v2_public(_schemas.LedgerResponse, body)


_V2_ERROR_CODES = {403: "forbidden", 404: "not_found", 409: "conflict", 422: "invalid_request", 503: "store_unavailable"}


_OVERRIDE_OWNER_ONLY = "Overrides are owner-only: they cannot be recorded from a Factonio worker."


@contextlib.contextmanager
def _as_v2_error() -> Iterator[None]:
    """Re-raise a shared (v1) request validator's `HTTPException` in the `/v2` error envelope."""
    try:
        yield
    except HTTPException as exc:
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            raise
        status = exc.status_code if exc.status_code in _V2_ERROR_CODES else 422
        raise _v2_error(status, _V2_ERROR_CODES[status], str(exc.detail)) from None


def _v2_reject_override_target(supersedes_id: str) -> None:
    """``409 conflict`` when a correction targets an override row; ``404`` when it targets no row; ``503`` when
    `trail.db` exists but is unreadable."""
    try:
        is_override = _projection_ledger.load_override_target(supersedes_id)
    except _projection_watermark.StoreUnavailableError:
        raise _v2_error(503, "store_unavailable", "trail.db is unreadable: the decision was not recorded.") from None
    if is_override is None:
        raise _v2_error(404, "not_found", "supersedes_id does not reference an existing decision.")
    if is_override:
        raise _v2_error(409, "conflict", "A correction may not supersede an override; record a new override instead.")


async def _v2_json_body(request: Request) -> Any:
    """The request body parsed inside the `/v2` error boundary: ``None`` when empty, the raw bytes when it is not
    declared JSON (then rejected as not an object), else the JSON value; malformed JSON or invalid UTF-8 is a
    ``422 invalid_request`` envelope (never FastAPI's list-shaped 422 or a 400)."""
    raw = await request.body()
    if not raw or not _v2_writes.is_json_media_type(request.headers.get("content-type")):
        return raw or None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _v2_error(422, "invalid_request", "Request body must be valid UTF-8 JSON.") from None


@router.post("/v2/trail/decisions", status_code=201)
def v2_trail_decision(request: Request, response: Response, payload: Any = Depends(_v2_json_body)):
    """Append one human ``note`` / ``correction`` (superseding ``supersedes_id``) / owner-only ``override``; the kind is
    stored as ``evidence.decision_kind``. ``Idempotency-Key`` / ``idempotency_key`` replay like `POST /trail/decisions`
    (``200`` + ``replayed: true``; ``409`` for another request). ``201 {ok, decision: LedgerItem, replayed}``."""
    _v2_query(request, ())
    with _as_v2_error():
        body = _validation.require_json_object(payload)
        if body.get("kind") == "override" and _config.is_worker_profile():
            raise _v2_error(403, "forbidden", _OVERRIDE_OWNER_ONLY)
        decision, fields, key = _v2_writes.v2_decision_request(request, body)
    registered = _v2_registry()
    if decision == "correction":
        _v2_reject_override_target(str(fields["supersedes_id"]))
    try:
        row, replayed = _trail.log_decision_idempotent(
            decision, actor="human", reject_reserved=True, idempotency_key=key, **fields,
        )
    except _trail.IdempotencyConflictError:
        raise _v2_error(409, "conflict", "idempotency_key was already used for a different decision.") from None
    except _trail.DecisionNotFoundError:
        raise _v2_error(404, "not_found", "supersedes_id does not reference an existing decision.") from None
    except ValueError as exc:
        raise _v2_error(422, "invalid_request", str(exc)) from None
    except (sqlite3.Error, OSError):
        raise _v2_error(503, "store_unavailable", "trail.db is unavailable: the decision was not recorded.") from None
    try:
        item = _projection_ledger.load_item(str(row["id"]), registered)
    except _projection_watermark.StoreUnavailableError as exc:
        raise _v2_error(503, "store_unavailable", str(exc)) from None
    if item is None:
        raise _v2_error(503, "store_unavailable", "trail.db is unavailable: the recorded decision cannot be read.")
    response.status_code = 200 if replayed else 201
    return _v2_public(_schemas.TrailDecisionResponseV2, {"ok": True, "decision": item, "replayed": replayed})


@router.post("/v2/trail/evidence-draft")
def v2_trail_evidence_draft(request: Request, payload: Any = Depends(_v2_json_body)):
    """Read-only draft of the evidence a correction of one flagged decision could cite: ``{decision_id}`` only.
    Never writes a store and is not idempotency-keyed. ``200`` (``drafted`` / ``partial`` / ``nothing_found``);
    ``404`` unknown id; ``409`` not flagged or superseded; ``422`` bad body; ``429`` (``Retry-After``) while the
    evidence model drafts another decision; ``503`` store unavailable."""
    _v2_query(request, ())
    with _as_v2_error():
        decision_id = _v2_writes.evidence_draft_decision_id(_validation.require_json_object(payload))
    registered = _v2_registry()
    try:
        body = _evidence_drafter.draft(decision_id, registered)
    except _evidence_drafter.DraftNotFound:
        raise _v2_error(404, "not_found", "No decision has that id.") from None
    except _evidence_drafter.DraftConflict:
        raise _v2_error(409, "conflict", "The decision is not flagged, or a later decision supersedes it.") from None
    except _evidence_drafter.DraftBusy:
        raise _v2_error(429, "busy", "Another evidence draft is in progress. Try again in a few seconds.",
                        {"Retry-After": str(_evidence_drafter.RETRY_AFTER_S)}) from None
    except _projection_watermark.StoreUnavailableError as exc:
        raise _v2_error(503, "store_unavailable", str(exc)) from None
    return _v2_public(_schemas.EvidenceDraftResponse, body)


_V2_REFRESH_FIELDS = ("workstream",)


def _v2_refresh_workstream(payload: Any) -> Optional[str]:
    """The optional ``workstream`` of a strictly validated `POST /v2/refresh` JSON object body (an empty body or
    ``null`` is not one)."""
    with _as_v2_error():
        body = _validation.require_json_object(payload)
        if any(k not in _V2_REFRESH_FIELDS for k in body):
            raise _validation.unprocessable(f"Unknown field; allowed: {', '.join(_V2_REFRESH_FIELDS)}.")
        return _validation.validate_workstream_slug(body["workstream"]) if "workstream" in body else None


@router.post("/v2/refresh", status_code=202)
def v2_refresh(request: Request, payload: Any = Depends(_v2_json_body)):
    """Kick the summary drainer and the TTL-throttled Merge Gate refresher: with ``workstream``, for its open,
    unmerged remote Changes (v1 `GET /cards?workstream=` semantics); without, for the countersign Changes whose
    lifecycle is unknown or due (`inbox.countersign_refresh_targets`; skipped while a store is unreadable). Never waits
    on the forge and never writes a store itself; ``404`` when the workstream has no live card, ``503`` when a store
    is unreadable. ``202 {summaries_kicked, gate_refresh_kicked}``."""
    _v2_query(request, ())
    workstream = _v2_refresh_workstream(payload)
    if workstream is not None:
        found = _v2_store(lambda: _projection_workstreams.load_views(only=workstream))
        if not found:
            raise _v2_error(404, "not_found", "No live workstream with that name.")
        gate_kicked = _repos.kick_gate_refresh_if_due(found[0][1]["gate_targets"]) is not None
    else:
        try:
            targets = _projection_inbox.countersign_refresh_targets(_projection_workstreams.load_views())
        except _projection_watermark.StoreUnavailableError:
            targets = []
        gate_kicked = bool(targets) and _repos.kick_gate_refresh_if_due(targets) is not None
    return _v2_public(_schemas.V2RefreshResponse,
                      {"summaries_kicked": _kick_summary_drainer(), "gate_refresh_kicked": gate_kicked})


@router.get("/v2/insights")
def v2_insights(request: Request):
    """Bucket series, the KPI tiles folded from it and phase durations for ``range=24h|7d|30d|all`` (default
    ``30d``; ``24h`` hourly, optionally the UTC ``day=YYYY-MM-DD``), optionally only the workstreams of one registered
    ``repo`` slug. ``performance=1`` adds the worker and Mechanical Verification ``performance`` series, narrowed by
    the optional worker ``phase`` / ``route`` choices; without it the legacy shape is unchanged."""
    query = _v2_query(request, _projection_insights.QUERY_PARAMS)
    now_ms = int(time.time() * 1000)
    try:
        parsed = _projection_insights.parse_query(query, now_ms)
    except ValueError as exc:
        raise _v2_error(422, "invalid_request", str(exc)) from None
    try:
        payload = _v2_store(lambda: _projection_insights.insights(parsed.range_key, parsed.repo, now_ms, query=parsed))
    except _projection_insights.UnknownRepoError:
        raise _v2_error(422, "invalid_request", "repo must be a registered repository slug.") from None
    except _projection_insights.InvalidSelectionError as exc:
        raise _v2_error(422, "invalid_request", str(exc)) from None
    model = _schemas.InsightsPerformanceResponse if parsed.performance else _schemas.InsightsResponse
    return _v2_public(model, payload)


def _v2_openapi(model: Any) -> dict[int | str, dict[str, Any]]:
    """OpenAPI ``responses`` of a `/v2` read: ``model`` on 200 and the `V2Error` envelope (documentation only: the
    route still validates its own body through `_v2_public`)."""
    return {200: {"model": model}, **{code: {"model": _schemas.V2Error} for code in (404, 422, 503)}}


def _v2_attention_view(view: Any, roots: tuple[str, ...]) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(detail with unit needs and status lines, inbox refs)`` of one `workstreams.project_view` pair."""
    refs = _projection_inbox.workstream_refs(view, roots)
    return _projection_workstreams.with_attention(view[0], refs["units"], refs["framing_items"]), refs


@router.get("/v2/workstreams", responses=_v2_openapi(_schemas.WorkstreamListResponse))
def v2_workstreams(request: Request):
    """Keyset page of workstream summaries (no cards, no rounds): ``scope=global|session`` (+ ``session_id``),
    ``limit`` 1..200, ``before`` cursor, ``status`` (5-state) and ``repo`` (registered slug) filters; with
    ``scope=global``, ``focus_session`` marks each summary ``in_session``. Each serves ``paused`` (``null``: unknown);
    a paused one shows ``Paused`` as its status label."""
    query = _v2_query(request, _projection_workstreams.LIST_PARAMS)
    registry = _v2_registry()
    try:
        parsed = _projection_workstreams.parse_list_query(query, registry)
    except ValueError as exc:
        raise _v2_error(422, "invalid_request", str(exc)) from None
    read = _v2_store(lambda: _projection_workstreams.load_scope(parsed.session_id, focus_session=parsed.focus_session,
                                                                unreadable_trail_absent=True))
    roots = _projection_workstreams.host_roots(registry)

    def rows() -> dict[str, Any]:
        summaries = []
        for view in read.views:
            detail, refs = _v2_attention_view(view, roots)
            member = None if read.focus is None else detail["workstream"] in read.focus.names
            summaries.append(_projection_workstreams.summary_of(detail, refs["needs"], refs["framing_need"], member))
        return _projection_workstreams.page_summaries(summaries, parsed)

    # Equal view versions name the very same memoized views: one page build serves them all.
    unpaused = rows() if read.focus is not None else \
        _projection_memo.get_or_compute(("v2_workstreams_rows", parsed, roots), read.versions, rows)
    # Read per request for the page's rows only, outside every memo: the pause state follows store health, which no
    # view version keys.
    paused = _orchestrator.listed_paused([s["workstream"] for s in unpaused["workstreams"]])

    def page() -> dict[str, Any]:
        listed = [_projection_workstream_pause.with_pause(s, paused.get(s["workstream"])) for s in unpaused["workstreams"]]
        return _v2_public(_schemas.WorkstreamListResponse, {**unpaused, "workstreams": listed})

    if read.focus is not None:
        return page()
    # Equal view versions and pause states name the very same page: one rendered body serves them all.
    return Response(_projection_memo.get_or_compute(("v2_workstreams_page", parsed, roots, tuple(paused.items())),
                                                    read.versions, lambda: JSONResponse(page()).body),
                    media_type="application/json")


@router.get("/v2/inbox")
def v2_inbox(request: Request):
    """Every attention item in scope (``scope=global|session`` + ``session_id``), needs-you first, with its summary
    (``summary`` equals ``GET /status`` ``attention`` for the global scope); with ``scope=global``,
    ``focus_session`` marks each item ``in_session``; ``503`` when a store is unreadable."""
    query = _v2_query(request, _projection_inbox.QUERY_PARAMS)
    try:
        scope, session_id = _projection_workstreams.parse_scope(query)
        focus = _projection_workstreams.parse_focus(query, scope)
    except ValueError as exc:
        raise _v2_error(422, "invalid_request", str(exc)) from None
    return _v2_public(_schemas.InboxResponse, _v2_store(lambda: _load_inbox(session_id, focus)))


def _load_inbox(session_id: Optional[str], focus_session: Optional[str] = None) -> dict[str, Any]:
    return _inbox_read(session_id, focus_session)[1]


def _inbox_read(session_id: Optional[str], focus_session: Optional[str] = None) -> tuple[Any, dict[str, Any]]:
    """``(read, inbox)``: the global (``session_id`` ``None``, optionally marking ``focus_session``'s items) or
    chat-session inbox from one global `workstreams.load_scope` read (memoized views, running counts, workstream-less
    replies and every audit finding, all from one `trail.db` snapshot; a session is its focus) and the harness snapshot.
    `watermark.StoreUnavailableError` (never an empty body) when `kanban.db`, `trail.db`, `config.yaml` or
    `repos.json` is unreadable or corrupt."""
    read = _projection_workstreams.load_scope(None, focus_session=session_id or focus_session)
    roots = _projection_workstreams.host_roots(_projection_repos.read_registry())
    repos_version, repos = _projection_repos.load_repos_versioned()
    try:
        rest = None if session_id is not None or read.focus is not None else \
            json.dumps([read.flagged, read.running_count, read.loose_replies], sort_keys=True)
    except (TypeError, ValueError):
        rest = None
    if rest is None:
        return read, _projection_inbox.scope_inbox(read, session_id is not None, repos, roots)
    # Equal view versions, open audit rows, running count, loose replies and repos version are every input of the
    # pure `scope_inbox`: one global build serves them all (callers never mutate the shared body).
    return read, _projection_memo.get_or_compute(("v2_inbox_global", roots), (read.versions, rest, repos_version),
                                                 lambda: _projection_inbox.scope_inbox(read, False, repos, roots))


@router.get("/v2/inbox/{item_id}")
def v2_inbox_item(item_id: str, request: Request):
    """One served inbox item plus its full worker message (with ``truncated`` / ``withheld_lines``), the bound
    request's attempts and evidence, the card's runs, the current block's comments, earlier blocks and ``meta``,
    read on demand (never by `GET /v2/inbox`). ``prior`` is a page of the newest 20 earlier blocks with
    ``prior_total`` and ``prior_next``; ``?prior_before=<prior_next>`` serves the next older page. Each served block has
    its newest 20 decisions, ``decisions_total`` and ``decisions_next``; ``?decisions_before=<decisions_next>`` (with
    the same ``prior_before``) pages that block to older ones. ``404`` for an unknown or closed item, ``422`` for a
    malformed id, an unknown query parameter or a cursor off a current page boundary, ``503`` when a store is
    unreadable."""
    query = _v2_query(request, ("decisions_before", "prior_before"))
    before, after = query.get("decisions_before"), query.get("prior_before")
    if not _projection_inbox.is_item_id(item_id):
        raise _v2_error(422, "invalid_request", "item_id must be an inbox item id returned by GET /v2/inbox.")
    registry = _v2_store(_projection_repos.read_registry)
    roots = _projection_workstreams.host_roots(registry)
    try:
        if before is not None:
            _projection_interventions.decode_decisions_cursor(before)
        if after is not None:
            _projection_interventions.decode_prior_cursor(after)
        body = _v2_store(lambda: _projection_intervention_reads.load_detail(
            item_id, lambda: _load_inbox(None)["items"], registry, roots, before, after))
    except _projection_interventions.CursorError as exc:
        raise _v2_error(422, "invalid_request", f"{exc}.") from None
    if body is None:
        raise _v2_error(404, "not_found", "No open inbox item has that id.")
    return _v2_public(_schemas.InterventionDetailResponse, body)


@router.post("/v2/inbox/{item_id}/recheck")
def v2_inbox_recheck(item_id: str, request: Request, payload: Any = Depends(_v2_json_body)):
    """Re-check the condition a guard reported on one ``blocker`` item: a read-only ``git status`` of each reported
    checkout of its registered Repository, then one ``blocker_recheck`` Trail row; nothing else changes (no unblock,
    resume, edit or clean). Within 10 s of the last re-check of the same report it returns that one with
    ``throttled: true`` and writes nothing; concurrent calls write at most one row. ``{ok, check, checked_ms,
    throttled}``; ``403`` worker context, ``404`` unknown or closed item, ``409 not_recheckable``, ``422`` malformed
    id or any body key but ``confirmed``, ``503`` unreadable store."""
    _v2_query(request, ())
    if not _projection_inbox.is_item_id(item_id):
        raise _v2_error(422, "invalid_request", "item_id must be an inbox item id returned by GET /v2/inbox.")
    registry = _v2_store(_projection_repos.read_registry)

    def load_item(wanted: str) -> Optional[dict[str, Any]]:
        return next((i for i in _load_inbox(None)["items"] if i.get("id") == wanted), None)

    try:
        with _as_v2_error():
            body = _v2_store(lambda: _control_actions.recheck_blocker(item_id, payload, load_item, registry))
    except _control_actions.RecheckRefused as exc:
        raise _v2_error(exc.status, exc.code, exc.message) from None
    return _v2_public(_schemas.InterventionRecheckResponse, body)


@router.get("/v2/workstreams/{workstream}", responses=_v2_openapi(_schemas.WorkstreamDetailResponse))
def v2_workstream_detail(workstream: str, request: Request):
    """One workstream's summary fields plus every unit's stage flow, checks, Merge Gate, rounds, panel, countersign
    and `ActionV2` list, its arenas and design actions, ``paused`` and the ``pause`` summary (``null`` unless paused);
    ``404`` when it has no live card."""
    _v2_query(request, ())
    try:
        _validators.validate_workstream_slug(workstream)
    except ValueError as exc:
        raise _v2_error(422, "invalid_request", str(exc)) from None
    found = _v2_store(lambda: _projection_workstreams.load_scope(only=workstream, unreadable_trail_absent=True).views)
    if not found:
        raise _v2_error(404, "not_found", "No live workstream with that name.")
    roots = _projection_workstreams.host_roots(_v2_registry())
    detail = _v2_attention_view(found[0], roots)[0]
    pause = _orchestrator.detail_pause_fields(workstream)  # owner status's answer, per request
    return _v2_public(_schemas.WorkstreamDetailResponse, _projection_workstream_pause.with_pause(
        detail, pause.get("paused"), _control_actions.served_pause(pause.get("pause"))))
