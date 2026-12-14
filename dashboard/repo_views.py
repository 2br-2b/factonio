"""Registered repository settings, explicit and effective: `GET /repos`, `GET|PATCH /repos/{slug}` and `GET /models`."""

from __future__ import annotations

import importlib
from typing import Any, Callable, Optional

from fastapi import HTTPException

from . import bootstrap, validation

_config = importlib.import_module(f"{bootstrap.PKG_NAME}.config.config")
_harness = importlib.import_module(f"{bootstrap.PKG_NAME}.harness")
_registries = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.registries")
_repos = importlib.import_module(f"{bootstrap.PKG_NAME}.repos")
_validators = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.validators")
_vocabulary = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.vocabulary")


def _safe_effective(
    resolve_default: Callable[[], str], resolve: Callable[..., str], info: Optional[dict[str, Any]],
) -> Optional[str]:
    """Effective value via a strict resolver pair, or None when a stored value or config.yaml is invalid."""
    try:
        return resolve_default() if info is None else resolve(repo=info)
    except ValueError:
        return None


def _safe_publish_policy(info: Optional[dict[str, Any]] = None) -> Optional[str]:
    """Effective publish policy, or None when a stored value is invalid.

    Never falls back to ``"auto"`` on bad config: ``None`` tells the UI the value is unknown
    instead of implying Factonio may publish on its own.
    """
    return _safe_effective(_config.resolve_default_publish_policy, _config.resolve_publish_policy, info)


def safe_overlap_rebase_policy(info: Optional[dict[str, Any]] = None) -> Optional[str]:
    """Effective Merge Gate ``overlap_rebase_policy``, or None when a stored value or config.yaml is invalid.

    Never falls back to ``"conflicts_only"`` (or any value) on bad config: ``None`` marks it unknown.
    """
    return _safe_effective(_config.resolve_default_overlap_rebase_policy, _config.resolve_overlap_rebase_policy, info)


def _safe_gate_verify_on_ci(info: Optional[dict[str, Any]] = None) -> Optional[str]:
    """Effective CI pre-gate policy, or None when a stored value is invalid (fail closed, never ``auto``)."""
    return _safe_effective(_config.resolve_default_gate_verify_on_ci, _config.resolve_gate_verify_on_ci, info)


def _safe_merge_method(info: Optional[dict[str, Any]] = None) -> Optional[str]:
    """Effective Merge Gate ``merge_method``, or None when a stored value or config.yaml is invalid (never guessed)."""
    return _safe_effective(_config.resolve_default_merge_method, _config.resolve_merge_method, info)


def _explicit_merge_method(info: dict[str, Any]) -> Optional[str]:
    value = info.get("merge_method")
    return value if isinstance(value, str) and value in _vocabulary.MERGE_METHODS else None


def _explicit_overlap_rebase_policy(info: dict[str, Any]) -> Optional[str]:
    value = info.get("overlap_rebase_policy")
    return value if isinstance(value, str) and value else None


def _safe_generated_rebuild_command(info: dict[str, Any]) -> Optional[list[str]]:
    """The repo's operator rebuild argv, or None when unset or invalid (never runnable when invalid)."""
    try:
        return _config.resolve_generated_rebuild_command(info)
    except ValueError:
        return None


def _explicit_gate_verify_on_ci(info: dict[str, Any]) -> Optional[str]:
    value = info.get("gate_verify_on_ci")
    return value if isinstance(value, str) and value in _vocabulary.GATE_VERIFY_ON_CI_POLICIES else None


def repo_defaults(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "merge_policy": settings.get("default_merge_policy") or "ask",
        "merge_method": _safe_merge_method(),
        "publish_policy": _safe_publish_policy(),
        "max_retries": _config.resolve_default_max_retries(),
        "design_provider": settings.get("design_provider") or "hermes",
        "design_approval": settings.get("design_approval") or "ask",
        "default_rigor": settings.get("default_rigor") or "standard",
        "overlap_rebase_policy": safe_overlap_rebase_policy(),
        "gate_verify_on_ci": _safe_gate_verify_on_ci(),
    }


def _safe_rigor(repo_slug: Optional[str] = None) -> Optional[str]:
    """Effective rigor, or None when a stored value is invalid (surfaced instead of raising a 500)."""
    try:
        return _config.resolve_rigor(repo_slug=repo_slug)
    except ValueError:
        return None


def _safe_forge(info: dict[str, Any]) -> Optional[str]:
    """The entry's forge id (legacy entries resolve to ``local`` / ``github``); ``None`` when the stored one is invalid."""
    try:
        return str(_registries.resolve_repo_forge_id(info))
    except ValueError:
        return None


def serialize_repo(slug: str, info: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """Serialize one registered repository with explicit and effective settings."""
    defaults = repo_defaults(settings)
    explicit_provider = info.get("design_provider") or None
    explicit_approval = info.get("design_approval") or None
    try:
        design = _config.resolve_design_provider(repo_slug=slug)
        effective_provider = design.get("configured")
        effective_approval = design.get("approval")
        resolved_provider = design.get("effective")
    except ValueError:
        effective_provider = explicit_provider or defaults["design_provider"]
        effective_approval = explicit_approval or defaults["design_approval"]
        resolved_provider = None
    return {
        "slug": slug,
        "repo": info.get("repo"),
        "forge": _safe_forge(info),
        "host": info.get("host") if isinstance(info.get("host"), str) else None,
        "url": info.get("url"),
        "path": info.get("path"),
        "default_branch": info.get("default_branch", "main"),
        "merge_policy": info.get("merge_policy", defaults["merge_policy"]),
        "merge_method": _explicit_merge_method(info),
        "effective_merge_method": _safe_merge_method({**info, "slug": slug}),
        "publish_policy": _safe_publish_policy(info),
        "max_retries": _config.resolve_repo_max_retries(info, default_max=defaults["max_retries"]),
        "design_provider": explicit_provider,
        "design_approval": explicit_approval,
        "effective_design_provider": effective_provider,
        "effective_design_approval": effective_approval,
        "resolved_design_provider": resolved_provider,
        "default_rigor": info.get("default_rigor") or None,
        "effective_default_rigor": _safe_rigor(slug),
        "overlap_rebase_policy": _explicit_overlap_rebase_policy(info),
        "effective_overlap_rebase_policy": safe_overlap_rebase_policy({**info, "slug": slug}),
        "gate_verify_on_ci": _explicit_gate_verify_on_ci(info),
        "effective_gate_verify_on_ci": _safe_gate_verify_on_ci(info),
        "generated_rebuild_command": _safe_generated_rebuild_command(info),
        **_validators.effective_opt_ins(info),
        "has_required_checks": bool(info.get("has_required_checks")),
        "models": _config.resolve_all_phase_models(repo_slug=slug),
        "harness": _harness.summarize_harness_readonly(info.get("path")),
    }


def list_repos() -> Any:
    settings = _config.load_settings(use_root=True)
    items = []
    for slug, info in sorted(validation.registered_repos().items()):
        if not isinstance(info, dict):
            continue
        items.append(serialize_repo(slug, info, settings))
    return {"repos": items, "defaults": repo_defaults(settings)}


def repo_detail(slug: str) -> Any:
    entry = validation.registered_repo(slug)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Repository not registered: {slug}")
    settings = _config.load_settings(use_root=True)
    return {"ok": True, "repo": serialize_repo(str(entry["slug"]), entry, settings)}


_SPECIALIST_POLICY = "specialist_reviewers"
_SPECIALIST_DIGEST = "expected_specialist_policy_digest"


def _patch_specialist_policy(slug: str, body: dict[str, Any]) -> Any:
    """The owner's full ``specialist_reviewers`` list, saved on its own against the digest the editor read."""
    if any(k not in ("confirmed", _SPECIALIST_POLICY, _SPECIALIST_DIGEST) for k in body):
        # Request keys are untrusted and never echoed back.
        raise validation.unprocessable(
            f"{_SPECIALIST_POLICY} is saved on its own: send only confirmed, {_SPECIALIST_POLICY} and {_SPECIALIST_DIGEST}.")
    if _SPECIALIST_POLICY not in body or _SPECIALIST_DIGEST not in body:
        raise validation.unprocessable(f"{_SPECIALIST_POLICY} and {_SPECIALIST_DIGEST} are sent together.")
    validation.require_confirmed(body)
    if not isinstance(body[_SPECIALIST_DIGEST], str):
        raise validation.unprocessable(f"{_SPECIALIST_DIGEST} must be the policy_digest the edit was based on.")
    reviewers = body[_SPECIALIST_POLICY]
    try:
        res = _repos.write_specialist_policy(slug, lambda _current: reviewers,
                                             expected_policy_digest=body[_SPECIALIST_DIGEST], actor="human")
    except _repos.SpecialistPolicyOwnerOnlyError as exc:
        raise validation.forbidden(str(exc)) from exc
    except _repos.SpecialistPolicyConflictError as exc:
        raise HTTPException(status_code=409, detail={"ok": False, "error": str(exc), "code": "conflict",
                                                     "message": str(exc), "expected": exc.expected}) from exc
    except _repos.SpecialistPolicyUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except _repos.RepoNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise validation.unprocessable(validation.scrub_public(str(exc))) from exc
    entry = validation.registered_repo(res["repo"]) or {}
    settings = _config.load_settings(use_root=True)
    return {**res, "repo": serialize_repo(res["repo"], entry, settings)}


def patch_repo(slug: str, payload: Any) -> Any:
    if isinstance(payload, dict) and (_SPECIALIST_POLICY in payload or _SPECIALIST_DIGEST in payload):
        if _config.in_worker_context():
            raise validation.forbidden(_repos.SPECIALIST_POLICY_OWNER_ONLY_ERROR)
        return _patch_specialist_policy(slug, payload)
    body = validation.require_json_object(payload)
    unknown = sorted(str(k) for k in body if k != "confirmed" and k not in _repos.EDITABLE_REPO_FIELDS)
    if unknown:
        raise validation.unprocessable(
            f"Unknown or immutable field(s): {', '.join(unknown)}. "
            f"Editable fields: {', '.join(_repos.EDITABLE_REPO_FIELDS)}"
        )
    validation.require_confirmed(body)
    fields = {k: v for k, v in body.items() if k != "confirmed"}
    if not fields:
        raise validation.unprocessable(
            "At least one editable field must be provided: " + ", ".join(_repos.EDITABLE_REPO_FIELDS))
    try:
        res = _repos.update_repo(slug, actor="human", **fields)
    except _repos.RepoNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    entry = res["repo"]
    settings = _config.load_settings(use_root=True)
    return {"ok": True, "repo": serialize_repo(str(entry["slug"]), entry, settings)}


def models(repo: Optional[str]) -> Any:
    if repo is not None:
        validation.registered_repo(repo)
    return {
        "models": _config.resolve_all_phase_models(repo_slug=repo),
        "cross_model_warning": _config.check_cross_model_warning(repo_slug=repo),
        "verify_panel": _config.resolve_verify_panel(repo_slug=repo),
        "default_rigor": _safe_rigor(repo),
    }
