"""Repository registration: validation, `gh` inspection, Hermes Project anchoring, and registry CRUD."""

from __future__ import annotations

import contextlib
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..config.config import (
    DESIGN_APPROVAL_POLICIES,
    DESIGN_PROVIDERS,
    get_repo,
    in_worker_context,
    list_repos,
    load_settings,
    resolve_phase_model,
    repos_store_lock,
    resolve_publish_policy,
    save_settings,
)
from ..config.config import specialists as _specialists
from ..foundation.ports import ForgeError, RepoIdentity
from ..foundation.store_kanban import require_reasoning_effort_support
from ..foundation.registries import FORGE_REGISTRY, infer_forge_from_url_host, resolve_repo_forge_id
from ..foundation.validators import (
    LOCAL_REPO_OWNER,
    derive_local_repo_name,
    DEFAULT_GITLAB_HOST,
    parse_forge_repo_spec,
    has_local_owner,
    is_local_repo_name,
    is_network_remote_url,
    normalize_repo,
    validate_default_branch,
    validate_retry_limit,
)
from ..foundation.vocabulary import FORGE_IDS
from .git_ops import gh_call_kwargs, gh_repo_arg, is_local_only_repo
from .repo_origin import (
    forge_name as _forge_name, git_origin_url as _git_origin_url, parse_github_origin,
    refuse_malformed_network_origin as _refuse_malformed_network_origin, same_repo as _same_repo,
    stored_host as _stored_host,
)
from .repo_checkout import (
    assert_checkout_unclaimed as _assert_checkout_unclaimed, canonical_path as _canonical_path,
    choose_default_checkout_path as choose_default_checkout_path, local_checkout as _local_checkout,
    other_checkout_paths as _other_registered_paths, resolve_checkout as _resolve_checkout,
    saved_checkout as _saved_checkout,
)
from .repo_github import (
    extract_required_checks as extract_required_checks, fetch_required_checks,
    inspect_github_repo as inspect_github_repo, web_url as _web_url,
)
from .repo_fields import (
    AGENT_EDITABLE_REPO_FIELDS as AGENT_EDITABLE_REPO_FIELDS, CLEARABLE_REPO_FIELDS, EDITABLE_REPO_FIELDS,
    OWNER_ONLY_REPO_FIELDS as OWNER_ONLY_REPO_FIELDS, default_max_retries as _default_max_retries,
    existing_max_retries as _existing_max_retries, owner_only_fields_error as owner_only_fields_error,
    validate_design_override as _validate_design_override, validate_editable_fields as _validate_editable_fields,
    validate_gate_verify_on_ci_override as validate_gate_verify_on_ci_override,
    validate_generated_rebuild_command_override as validate_generated_rebuild_command_override,
    validate_merge_method_override as validate_merge_method_override, validate_merge_policy as _validate_merge_policy,
    validate_overlap_rebase_policy_override as validate_overlap_rebase_policy_override, validate_publish_policy,
)
# Public names importable from this module before the split.
from ..config.config import (
    MERGE_POLICIES as MERGE_POLICIES, PUBLISH_POLICIES as PUBLISH_POLICIES, RIGOR_LEVELS as RIGOR_LEVELS,
    resolve_default_max_retries as resolve_default_max_retries, strict_gate_verify_on_ci as strict_gate_verify_on_ci,
    strict_generated_rebuild_command as strict_generated_rebuild_command, strict_merge_method as strict_merge_method,
    strict_overlap_rebase_policy as strict_overlap_rebase_policy,
)
from ..foundation.validators import DEFAULT_GITHUB_HOST as DEFAULT_GITHUB_HOST, validate_opt_in as validate_opt_in
from ..foundation.vocabulary import REPO_OPT_IN_FIELDS as REPO_OPT_IN_FIELDS
from .git_ops import gh_api_args as gh_api_args

_parse_github_origin = parse_github_origin
_fetch_required_checks = fetch_required_checks

# Patch seams (`factonio.repos._run_gh`, ...) resolve through the package facade at call time.
_facade = sys.modules[__package__]


class RepoNotFoundError(LookupError):
    """Raised when a repository slug or `owner/repo` is not registered with Factonio."""


_UNSET: Any = object()


def _ensure_hermes_project(slug: str, full_repo: str, local_path: Path) -> Optional[str]:
    """Create or reuse the Hermes Project anchoring worktrees to `local_path`."""
    try:
        from hermes_cli import projects_db as pdb

        with pdb.connect_closing() as conn:
            existing = pdb.find_by_primary_path(conn, str(local_path))
            if existing is not None:
                return existing.slug
            by_slug = pdb.get_project(conn, slug)
            if by_slug is not None:
                return by_slug.slug
            pdb.create_project(
                conn,
                name=full_repo,
                slug=slug,
                primary_path=str(local_path),
                description=f"Factonio repository {full_repo}",
            )
            return slug
    except Exception:
        return None


def _resolve_add_repo_options(
    existing: dict[str, Any],
    settings: dict[str, Any],
    *,
    merge_policy: Optional[str],
    publish_policy: Any,
    max_retries: Any,
) -> tuple[str, str, Any]:
    """``max_retries`` is the already-validated explicit Retry limit, or ``_UNSET`` to inherit."""
    if merge_policy is not None:
        policy = _validate_merge_policy(merge_policy)
    elif existing.get("merge_policy"):
        policy = str(existing["merge_policy"])
    else:
        policy = _validate_merge_policy(settings.get("default_merge_policy") or "ask")

    # Omitted inherits (missing key -> global default); an explicit value, including None, must be
    # valid, and a persisted null/"" fails closed here.
    if publish_policy is _UNSET:
        publish = resolve_publish_policy(repo=existing)
    else:
        publish = validate_publish_policy(publish_policy)

    if max_retries is not _UNSET:
        rounds: Any = max_retries
    else:
        rounds = _existing_max_retries(existing)
        if rounds is None:
            rounds = _default_max_retries()
    return policy, publish, rounds


def _resolve_design_updates(design_provider: Any, design_approval: Any) -> dict[str, Optional[str]]:
    design_updates: dict[str, Optional[str]] = {}
    if design_provider is not _UNSET:
        design_updates["design_provider"] = _validate_design_override(
            "design_provider", design_provider, DESIGN_PROVIDERS
        )
    if design_approval is not _UNSET:
        design_updates["design_approval"] = _validate_design_override(
            "design_approval", design_approval, DESIGN_APPROVAL_POLICIES
        )
    return design_updates


def _stored_forge(entry: Any) -> Optional[str]:
    try:
        return resolve_repo_forge_id(entry)
    except ValueError:
        return None


def _assert_registry_identity(
    repos: dict[str, Any], slug: str, full_repo: str, host: Optional[str] = None, local_only: bool = False,
    forge: Optional[str] = None,
) -> None:
    """Fail closed unless ``slug`` is free or held by ``full_repo`` on the same forge, and no other key holds it.

    ``normalize_repo`` is many-to-one (``a-b/c`` and ``a/b-c`` share ``a-b-c``; long slugs truncate at 64), so a
    matching key never proves identity: the stored ``repo`` must, and an unidentifiable occupant is refused. The
    same ``owner/repo`` on another forge (local-only, github.com or a GitHub Enterprise host) is a different
    repository.
    """
    if slug in repos:
        entry = repos[slug]
        stored = entry.get("repo") if isinstance(entry, dict) else None
        if not _same_repo(stored, full_repo):
            shown = stored.strip() if isinstance(stored, str) and stored.strip() else "an unidentifiable entry"
            raise ValueError(
                f"Registry slug {slug!r} is already registered to {shown!r}; refusing to register {full_repo}"
            )
        stored_local, stored_forge = is_local_only_repo(entry), _stored_forge(entry)
        forge = forge or ("local" if local_only else "github")
        if stored_local != local_only or _stored_host(entry) != host or stored_forge != forge:
            raise ValueError(
                f"Registry slug {slug!r} is already registered to {full_repo} on "
                f"{_forge_name(_stored_host(entry), stored_local, stored_forge)}; refusing to register it on "
                f"{_forge_name(host, local_only, forge)}"
            )
    for other_slug, entry in repos.items():
        if other_slug != slug and isinstance(entry, dict) and _same_repo(entry.get("repo"), full_repo):
            raise ValueError(f"Repository {full_repo} is already registered under slug {other_slug!r}")


def _ensure_local_clone(full_repo: str, checkout: Path, clone: bool, host: Optional[str] = None) -> bool:
    """Clone `full_repo` into `checkout` when requested and missing; returns whether it cloned."""
    if not clone or (checkout / ".git").exists():
        return False
    checkout.parent.mkdir(parents=True, exist_ok=True)
    target = gh_repo_arg(full_repo, host)
    proc = _facade._run_gh(["repo", "clone", target, str(checkout)], **gh_call_kwargs(host, timeout=120))
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"gh repo clone {target} failed: {err}")
    return True


def _offline_remote_info(full_repo: str, host: Optional[str] = None) -> dict[str, Any]:
    return {
        "repo": full_repo,
        "url": _web_url(full_repo, host),
        "default_branch": "main",
        "required_checks": [],
        "has_required_checks": False,
    }


def _refresh_inherited_options(
    existing: dict[str, Any],
    options: tuple[str, str, Any],
    *,
    merge_policy: Optional[str],
    publish_policy: Any,
    max_retries: Any,
) -> tuple[str, str, Any]:
    """Re-apply inherited (non-explicit) options from the freshly re-read registry entry."""
    policy, publish, rounds = options
    if merge_policy is None and existing.get("merge_policy"):
        policy = str(existing["merge_policy"])
    if publish_policy is _UNSET and "publish_policy" in existing:
        publish = resolve_publish_policy(repo=existing)
    inherited = _existing_max_retries(existing) if max_retries is _UNSET else None
    if inherited is not None:
        rounds = inherited
    return policy, publish, rounds


def _resolve_local_identity(spec: str, local_path: Optional[str], host: Optional[str]) -> tuple[str, str]:
    """``(local/<name>, slug)`` for a local-only registration; fail closed on a host, missing path or foreign name."""
    if host is not None:
        raise ValueError("host applies only to GitHub / GitHub Enterprise repositories, not to a local-only repository")
    if not local_path:
        raise ValueError("a local-only repository needs local_path (an existing Git checkout)")
    name = spec or derive_local_repo_name(_canonical_path(local_path).name)[0]
    if not is_local_repo_name(name):
        raise ValueError(
            f"a local-only repository is named '{LOCAL_REPO_OWNER}/<name>' with a letter or digit in <name>; "
            f"got {name!r}"
        )
    return normalize_repo(f"{LOCAL_REPO_OWNER}/{name.split('/', 1)[1]}")


def _validated_forge(forge: Any) -> Optional[str]:
    if forge is None or (isinstance(forge, str) and forge in FORGE_IDS):
        return forge
    raise ValueError(f"forge must be one of {', '.join(FORGE_IDS)}; got {forge!r}")


def infer_add_forge(spec: str, host: Optional[str]) -> str:
    """The forge of a remote registration without an explicit ``forge``: ``github`` for a bare path, the known
    forge of a ``github.com`` / ``gitlab.com`` host or URL; any other ``host`` or URL host fails closed (ambiguous)."""
    if host is not None and infer_forge_from_url_host(host) is None:
        raise ValueError(f"host {host!r} needs an explicit forge (github or gitlab); refusing to guess")
    url_host = parse_forge_repo_spec(spec, default_host=None, host=host)[2]
    if url_host is None:
        return "github"
    inferred = infer_forge_from_url_host(url_host)
    if inferred is None:
        raise ValueError(
            f"cannot infer the forge of self-hosted {url_host!r}; pass an explicit forge (--forge / forge=): "
            "github for GitHub Enterprise, or gitlab"
        )
    return inferred


def _refuse_known_host_conflict(spec: str, host: Optional[str], forge: str) -> None:
    """Fail closed when an explicit remote ``forge`` contradicts the known forge of the URL host or ``host``
    (``github.com`` is GitHub, ``gitlab.com`` is GitLab); self-hosted hosts carry no known forge."""
    known = infer_forge_from_url_host(parse_forge_repo_spec(spec, default_host=None, host=host)[2])
    if known is not None and known != forge:
        raise ValueError(f"forge {forge!r} contradicts the {known} host of {spec or host!r}; pass forge={known!r}")


def resolve_add_identity(
    repo_spec: Any, *, host: Optional[str] = None, local_only: Any = False, local_path: Optional[str] = None,
    forge: Any = None,
) -> tuple[str, str, Optional[str], bool, str]:
    """``(full_repo, slug, host, local_only, forge)`` for `add_repo` (pure apart from resolving ``local_path``).

    Local-only (forge ``local``) when ``forge="local"``, ``local_only=True``, ``repo_spec`` is ``local/<name>``, or
    ``repo_spec`` is omitted with a ``local_path``. Otherwise the forge is explicit or inferred (`infer_add_forge`);
    ``github`` parses ``owner/repo`` and ``gitlab`` a ``group/.../repo`` path through the forge's adapter
    (`ForgeAdapter.parse_spec`), each with an optional self-hosted ``host[:port]`` (GitHub Enterprise / GitLab). ``host`` is ``None`` on the forge's default host.
    """
    if repo_spec is not None and not isinstance(repo_spec, str):
        raise ValueError(f"repo must be a string; got {type(repo_spec).__name__}")
    if not isinstance(local_only, bool):
        raise ValueError(f"local_only must be a boolean; got {local_only!r}")
    forge = _validated_forge(forge)
    spec = repo_spec or ""
    if not (local_only or spec or forge) and local_path:
        _refuse_malformed_network_origin(_canonical_path(local_path))
    is_local = local_only or forge == "local" or is_local_repo_name(spec) or (not spec and local_path)
    if is_local:
        if forge not in (None, "local"):
            raise ValueError(f"a local-only repository is on the local forge, not {forge!r}")
        full_repo, slug = _resolve_local_identity(spec, local_path, host)
        return full_repo, slug, None, True, "local"
    if forge is None:
        forge = infer_add_forge(spec, host)
    else:
        _refuse_known_host_conflict(spec, host, forge)
    if forge == "github":
        ident = FORGE_REGISTRY.get("github").parse_spec(spec, host=host)
        full_repo, slug, resolved_host = ident.path, ident.slug, ident.host
    else:
        full_repo, slug, resolved_host = parse_forge_repo_spec(spec, default_host=DEFAULT_GITLAB_HOST, host=host)
    if has_local_owner(full_repo):
        raise ValueError(
            f"the '{LOCAL_REPO_OWNER}/' owner is reserved for local-only repositories; refusing remote {spec!r}"
        )
    return full_repo, slug, resolved_host, False, forge


def _local_remote_info(full_repo: str, checkout: Path) -> dict[str, Any]:
    """Offline registration facts for a local-only checkout: no URL, no required checks, branch from ``HEAD``."""
    head = _facade._run_git_ro(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=checkout)
    try:
        branch = validate_default_branch(head.stdout.strip()) if head.returncode == 0 else "main"
    except ValueError:
        branch = "main"
    return {"repo": full_repo, "url": None, "default_branch": branch, "required_checks": [], "has_required_checks": False}


def _forge_remote_info(ident: RepoIdentity, checkout: Path, inspect_remote: bool) -> dict[str, Any]:
    """Registration facts from a non-GitHub Forge Adapter (`ForgeAdapter.inspect_repo`), or offline ones."""
    adapter = FORGE_REGISTRY.get(ident.forge)
    if not inspect_remote:
        return {"repo": ident.path, "url": adapter.repo_url(ident), "default_branch": "main", "required_checks": [],
                "has_required_checks": False}
    meta = adapter.inspect_repo(ident, checkout=checkout if checkout.exists() else None)
    return {"repo": ident.path, "url": meta.url or adapter.repo_url(ident), "default_branch": meta.default_branch,
            "required_checks": [], "has_required_checks": bool(meta.has_required_checks)}


def _prepare_forge_checkout(
    ident: RepoIdentity, local_path: Optional[str], settings: dict[str, Any], repos: dict[str, Any], *,
    clone: bool, inspect_remote: bool,
) -> tuple[Path, bool, dict[str, Any]]:
    """`_prepare_checkout` for a GitLab repository: its adapter parses ``origin`` and clones (never ``gh``)."""
    saved = _saved_checkout(repos.get(ident.slug), _other_registered_paths(repos, ident.slug))
    if local_path:
        checkout = _canonical_path(local_path)
    elif saved is not None:
        checkout = saved
    else:
        checkout = _canonical_path(str(settings.get("repos_root") or "~/dev")).joinpath(*ident.path.split("/"))
    _assert_checkout_unclaimed(checkout, repos, ident.slug)
    adapter = FORGE_REGISTRY.get(ident.forge)
    cloned = False
    if (checkout / ".git").exists():
        url = _git_origin_url(checkout)
        origin = adapter.parse_origin_url(url) if url else None
        if url is not None and is_network_remote_url(url) and (
            origin is None or origin.path.lower() != ident.path.lower() or origin.host != ident.host
        ):
            raise ValueError(f"Checkout path {checkout} has an origin remote that is not {ident.path} on {ident.forge}")
    try:
        if clone and not (checkout / ".git").exists():
            checkout.parent.mkdir(parents=True, exist_ok=True)
            adapter.clone_repo(ident, checkout)
            cloned = True
        return checkout, cloned, _forge_remote_info(ident, checkout, inspect_remote)
    except (ForgeError, OSError) as exc:  # fail closed before any registry write, as a clean refusal
        raise ValueError(f"cannot register {ident.path} on {ident.forge}: {exc}") from None


def _prepare_checkout(
    full_repo: str, slug: str, local_path: Optional[str], settings: dict[str, Any], repos: dict[str, Any], *,
    host: Optional[str], local_only: bool, clone: bool, inspect_remote: bool, forge: str = "github",
) -> tuple[Path, bool, dict[str, Any]]:
    """``(checkout, cloned, remote_info)``; a local-only repository never touches ``gh`` or the network."""
    if local_only:
        checkout = _local_checkout(local_path, repos, slug)
        return checkout, False, _local_remote_info(full_repo, checkout)
    if forge != "github":
        ident = RepoIdentity(forge=forge, host=host, path=full_repo, slug=slug)
        return _prepare_forge_checkout(ident, local_path, settings, repos, clone=clone, inspect_remote=inspect_remote)
    checkout = _resolve_checkout(full_repo, local_path, settings, repos, slug, host)
    cloned = _ensure_local_clone(full_repo, checkout, clone, host)
    if inspect_remote:
        remote_info = _facade.inspect_github_repo(full_repo, **gh_call_kwargs(host))
    else:
        remote_info = _offline_remote_info(full_repo, host)
    return checkout, cloned, remote_info


def _local_publish_policy(local_only: bool, publish_policy: Any, publish: str) -> str:
    """A local-only repository always persists ``ask``; an explicit ``auto`` fails closed before any write."""
    if not local_only:
        return publish
    if publish_policy is not _UNSET and publish == "auto":
        raise ValueError("publish_policy 'auto' is not allowed on a local-only repository (no remote to publish to)")
    return "ask"


def add_repo(
    repo_spec: Optional[str] = None,
    *,
    local_path: Optional[str] = None,
    merge_policy: Optional[str] = None,
    max_retries: Any = _UNSET,
    clone: bool = True,
    inspect_remote: bool = True,
    default_branch: Optional[str] = None,
    design_provider: Any = _UNSET,
    design_approval: Any = _UNSET,
    publish_policy: Any = _UNSET,
    gate_verify_on_ci: Any = _UNSET,
    overlap_rebase_policy: Any = _UNSET,
    generated_rebuild_command: Any = _UNSET,
    merge_method: Any = _UNSET,
    o11y_check: Any = _UNSET,
    flag_audit: Any = _UNSET,
    host: Optional[str] = None,
    local_only: bool = False,
    forge: Optional[str] = None,
) -> dict[str, Any]:
    """Register a GitHub, GitHub Enterprise, GitLab or local-only Git repository with Factonio and anchor a Hermes
    Project.

    Re-running on an already-registered repository preserves existing per-repo overrides
    (merge policy, merge method, publish policy, Retry limit, default branch, design settings, CI contract, models)
    unless explicitly overridden by the caller. An omitted ``max_retries`` inherits (a historical persisted
    ``max_fix_rounds`` still reads), while ``None`` or an invalid value fails closed before any side effect; the
    written entry carries only ``max_retries``.

    Every new entry persists an explicit ``forge`` (`resolve_add_identity`): ``host`` or a self-hosted URL needs
    an explicit ``forge`` (a GitHub Enterprise or GitLab host, optionally ``host:port``), persisted only when it is
    not the forge's default host. A ``gitlab`` repository accepts ``group/subgroup/.../repo`` paths and is
    inspected and cloned through its Forge Adapter (``glab``). A local-only repository (``forge="local"``,
    ``local_only``, ``local/<name>``, or no ``repo_spec`` with ``local_path``) needs an existing Git checkout, never
    calls a forge CLI, and persists ``local_only: true`` with ``publish_policy: ask`` (``auto`` fails closed).
    """
    full_repo, slug, host, local_only, forge = resolve_add_identity(
        repo_spec, host=host, local_only=local_only, local_path=local_path, forge=forge
    )
    settings = load_settings(use_root=True)

    current_repos = list_repos()
    _assert_registry_identity(current_repos, slug, full_repo, host, local_only, forge)
    existing: dict[str, Any] = current_repos.get(slug) or {}

    # Validate every explicit argument before any side effects (clone, project, disk writes).
    if max_retries is not _UNSET:
        max_retries = validate_retry_limit(max_retries)
    policy, publish, rounds = _resolve_add_repo_options(
        existing, settings, merge_policy=merge_policy, publish_policy=publish_policy, max_retries=max_retries
    )
    options = (policy, _local_publish_policy(local_only, publish_policy, publish), rounds)
    explicit_branch = validate_default_branch(default_branch) if default_branch is not None else None
    design_updates: dict[str, Any] = dict(_resolve_design_updates(design_provider, design_approval))
    design_updates.update(_validate_editable_fields({
        k: v for k, v in (
            ("gate_verify_on_ci", gate_verify_on_ci),
            ("overlap_rebase_policy", overlap_rebase_policy),
            ("generated_rebuild_command", generated_rebuild_command),
            ("merge_method", merge_method),
            ("o11y_check", o11y_check),
            ("flag_audit", flag_audit),
        ) if v is not _UNSET
    }))

    checkout, cloned, remote_info = _prepare_checkout(
        full_repo, slug, local_path, settings, current_repos,
        host=host, local_only=local_only, clone=clone, inspect_remote=inspect_remote, forge=forge,
    )
    project_slug = _ensure_hermes_project(slug, full_repo, checkout) if checkout.exists() else None

    # Re-read the live store under the transaction lock so concurrent writers that
    # landed during the (slow, unlocked) clone/inspect above are merged, not clobbered.
    with repos_store_lock():
        repos = list_repos()
        _assert_registry_identity(repos, slug, full_repo, host, local_only, forge)
        _assert_checkout_unclaimed(checkout, repos, slug)
        existing = repos.get(slug) or {}
        policy, publish, rounds = _refresh_inherited_options(
            existing, options, merge_policy=merge_policy, publish_policy=publish_policy, max_retries=max_retries
        )
        entry = _build_added_entry(
            existing,
            slug=slug,
            full_repo=full_repo,
            remote_info=remote_info,
            checkout=checkout,
            project_slug=project_slug,
            explicit_branch=explicit_branch,
            policy=policy,
            rounds=rounds,
            design_updates=design_updates,
            publish_policy=_local_publish_policy(local_only, _UNSET, publish),
        )
        _apply_forge_identity(entry, host=host, local_only=local_only, forge=forge)
        repos[slug] = entry
        save_settings({"repos": repos})

    return {
        "ok": True,
        "cloned": cloned,
        "repo": entry,
    }


def _apply_forge_identity(entry: dict[str, Any], *, host: Optional[str], local_only: bool, forge: str) -> None:
    """Persist the explicit ``forge``, ``host`` only off the forge's default host and ``local_only`` only for
    local-only repositories."""
    entry.pop("host", None)
    entry.pop("local_only", None)
    entry["forge"] = forge
    if local_only:
        entry["local_only"] = True
    elif host is not None:
        entry["host"] = host


def _build_added_entry(
    existing: dict[str, Any],
    *,
    slug: str,
    full_repo: str,
    remote_info: dict[str, Any],
    checkout: Path,
    project_slug: Optional[str],
    explicit_branch: Optional[str],
    policy: Any,
    rounds: Any,
    design_updates: dict[str, Any],
    publish_policy: str = "ask",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        **existing,
        "slug": slug,
        "repo": full_repo,
        "url": remote_info["url"],
        "path": str(checkout),
        "project_slug": project_slug or existing.get("project_slug") or slug,
        "default_branch": explicit_branch or existing.get("default_branch") or remote_info["default_branch"],
        "has_required_checks": bool(remote_info["has_required_checks"]),
        "required_checks": list(remote_info["required_checks"]),
        "merge_policy": policy,
        "publish_policy": publish_policy,
        "max_retries": rounds,
        "ci_contract": existing.get("ci_contract") or "auto",
    }
    entry.pop("max_fix_rounds", None)
    for field, value in design_updates.items():
        if value is None:
            entry.pop(field, None)
        else:
            entry[field] = value
    return entry


def _migrate_retry_limit_key(entry: dict[str, Any]) -> None:
    """Rewrite a historical ``max_fix_rounds`` as ``max_retries`` (a present ``max_retries`` keeps precedence)."""
    if "max_fix_rounds" in entry:
        entry.setdefault("max_retries", entry.pop("max_fix_rounds"))


def _refuse_auto_publish_on_local(entry: dict[str, Any], validated: dict[str, Any]) -> None:
    if validated.get("publish_policy") == "auto" and is_local_only_repo(entry):
        raise ValueError(
            f"publish_policy 'auto' is not allowed on local-only repository {entry.get('repo') or entry.get('slug')!r}"
        )


def update_repo(
    slug_or_full: str,
    *,
    merge_policy: Any = _UNSET,
    max_retries: Any = _UNSET,
    default_branch: Any = _UNSET,
    design_provider: Any = _UNSET,
    design_approval: Any = _UNSET,
    default_rigor: Any = _UNSET,
    publish_policy: Any = _UNSET,
    gate_verify_on_ci: Any = _UNSET,
    overlap_rebase_policy: Any = _UNSET,
    generated_rebuild_command: Any = _UNSET,
    merge_method: Any = _UNSET,
    o11y_check: Any = _UNSET,
    flag_audit: Any = _UNSET,
    actor: str = "orchestrator",
) -> dict[str, Any]:
    """Update editable parameters of a registered repository (only fields explicitly supplied).

    ``max_retries`` persists ``max_retries`` and drops any historical ``max_fix_rounds``; ``None`` or an invalid
    value raises ``ValueError`` before any write.

    All supplied values are validated before anything is written (all-or-nothing). The full
    entry (including fields that only lived in config.yaml) is persisted atomically to
    ``plugin-data/factonio/repos.json``. Passing ``None``/``""``/``"inherit"``/``"default"`` for
    ``design_provider``, ``design_approval`` or ``default_rigor`` removes the per-repo override so
    the global default applies; ``gate_verify_on_ci``, ``overlap_rebase_policy`` and ``merge_method`` clear only
    on ``None`` / ``"inherit"`` (``""`` raises); ``generated_rebuild_command`` clears only on ``None``; the
    owner-only opt-ins ``o11y_check`` / ``flag_audit`` never clear (only ``off`` / ``on``; ``None`` raises).

    Every successful write appends one immutable ``update_repo`` `trail.db` row naming the changed fields and
    ``actor`` (``human`` Dashboard, ``cli``, ``orchestrator`` agent tool); values are never recorded.
    """
    found = get_repo(slug_or_full)
    if found is None:
        raise RepoNotFoundError(f"Repository {slug_or_full!r} is not registered.")

    supplied = {
        "merge_policy": merge_policy,
        "merge_method": merge_method,
        "publish_policy": publish_policy,
        "max_retries": max_retries,
        "default_branch": default_branch,
        "design_provider": design_provider,
        "design_approval": design_approval,
        "default_rigor": default_rigor,
        "gate_verify_on_ci": gate_verify_on_ci,
        "overlap_rebase_policy": overlap_rebase_policy,
        "generated_rebuild_command": generated_rebuild_command,
        "o11y_check": o11y_check,
        "flag_audit": flag_audit,
    }
    supplied = {k: v for k, v in supplied.items() if v is not _UNSET}
    if not supplied:
        raise ValueError(
            "At least one editable field must be provided (" + ", ".join(EDITABLE_REPO_FIELDS) + ")."
        )
    validated = _validate_editable_fields(supplied)
    _refuse_auto_publish_on_local(found, validated)

    slug = str(found["slug"])
    # Serialize the whole read-modify-write: re-read the live store while holding the
    # cross-process lock and apply only the supplied fields to the fresh entry.
    with repos_store_lock():
        repos = list_repos()
        base = repos.get(slug)
        if not isinstance(base, dict):
            raise RepoNotFoundError(f"Repository {slug_or_full!r} is not registered.")
        _refuse_auto_publish_on_local(base, validated)
        entry: dict[str, Any] = dict(base)
        entry["slug"] = slug
        for field, value in validated.items():
            if field in CLEARABLE_REPO_FIELDS and value is None:
                entry.pop(field, None)
            else:
                entry[field] = value
        _migrate_retry_limit_key(entry)
        repos[slug] = entry
        save_settings({"repos": repos})

    from ..trail import record_transition

    updated = sorted(validated)
    record_transition(
        "update_repo",
        repo_slug=slug,
        phase="gate",
        actor=actor,
        why=f"Updated repository settings: {', '.join(updated)}",
        evidence={"updated_fields": updated, "repo": entry.get("repo")},
        result="updated",
    )
    return {"ok": True, "repo": entry, "updated_fields": updated}


SPECIALIST_POLICY_DECISION = "update_specialist_policy"
SPECIALIST_POLICY_ACTORS: tuple[str, ...] = ("cli", "human")
SPECIALIST_POLICY_OWNER_ONLY_ERROR = (
    "Specialist reviewer policy writes are owner-only: run `hermes factonio specialists set|remove` or the Dashboard "
    "Repository settings outside the factonio worker profile and outside any Kanban worker run (HERMES_KANBAN_TASK)."
)
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


class SpecialistPolicyOwnerOnlyError(PermissionError):
    """A worker origin tried to write the specialist policy (HTTP ``403``); nothing was read or written."""


class SpecialistPolicyConflictError(ValueError):
    """``expected_policy_digest`` is not the stored policy's digest (a stale or concurrent edit, HTTP ``409``);
    ``expected`` names the current ``policy_digest``. Nothing was written."""

    def __init__(self, message: str, expected: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.expected = dict(expected)


class SpecialistPolicyUnavailableError(RuntimeError):
    """The registry or `trail.db` could not be read or written (HTTP ``503``); the registry is left unchanged."""


def _record_policy_write(slug: str, full_repo: Any, actor: str, evidence: dict[str, Any]) -> dict[str, Any]:
    from ..trail import log_decision

    ids = ", ".join(r["id"] for r in evidence["changed_reviewers"]) or "order only"
    return log_decision(SPECIALIST_POLICY_DECISION, repo_slug=slug, phase="gate", actor=actor,
                        why=f"Owner changed the specialist reviewer policy: {ids}",
                        evidence={"repo": full_repo, **evidence}, result="updated")


def _check_policy_write(actor: Any, expected_policy_digest: Any) -> None:
    if in_worker_context():
        raise SpecialistPolicyOwnerOnlyError(SPECIALIST_POLICY_OWNER_ONLY_ERROR)
    if actor not in SPECIALIST_POLICY_ACTORS:
        raise ValueError(f"actor must be one of {', '.join(SPECIALIST_POLICY_ACTORS)}")
    if expected_policy_digest is not None and not (
            isinstance(expected_policy_digest, str) and _DIGEST_RE.fullmatch(expected_policy_digest)):
        raise ValueError("expected_specialist_policy_digest must be a 64-character lowercase hex SHA-256 digest")


def _locked_registry(stack: contextlib.ExitStack) -> dict[str, Any]:
    """Take the registry lock on ``stack`` and read the registry; a storage failure leaves nothing written."""
    try:
        stack.enter_context(repos_store_lock())
    except OSError as exc:
        raise SpecialistPolicyUnavailableError("the repository registry cannot be locked: nothing was written") from exc
    try:
        return list_repos()
    except (OSError, ValueError) as exc:
        raise SpecialistPolicyUnavailableError("the repository registry is unreadable: nothing was written") from exc


def _restore(repos: dict[str, Any]) -> None:
    try:
        save_settings({"repos": repos})
    except OSError as exc:
        raise SpecialistPolicyUnavailableError(
            "the specialist policy change was not recorded and could not be rolled back: restore repos.json") from exc


def _save_recorded(repos: dict[str, Any], slug: str, entry: dict[str, Any], actor: str,
                   evidence: dict[str, Any]) -> dict[str, Any]:
    """Save ``entry`` and append its Decision Trail row; restore ``repos`` when the row cannot be written."""
    try:
        save_settings({"repos": {**repos, slug: entry}})
    except OSError as exc:  # the store is replaced atomically, so a failed save changed nothing
        raise SpecialistPolicyUnavailableError("the repository registry is unwritable: nothing was written") from exc
    try:
        return _record_policy_write(slug, entry.get("repo"), actor, evidence)
    except (sqlite3.Error, OSError) as exc:
        _restore(repos)
        raise SpecialistPolicyUnavailableError(
            "trail.db is unwritable: the specialist policy change was not recorded and was rolled back") from exc
    except BaseException as exc:  # an interrupt rolls back too, and still propagates when the rollback fails
        try:
            _restore(repos)
        except SpecialistPolicyUnavailableError:
            if isinstance(exc, Exception):
                raise
        raise


def write_specialist_policy(
    slug_or_full: Any, edit: Callable[[Optional[list[Any]]], Any], *, expected_policy_digest: Any = None,
    actor: Any,
) -> dict[str, Any]:
    """The one writer of a Repository's specialist reviewer policy (registry key ``specialist_reviewers``).

    Owner-only: a worker context raises `SpecialistPolicyOwnerOnlyError` before anything is read. Under the registry
    lock it reads the stored policy (a registry that cannot be locked, read or saved raises
    `SpecialistPolicyUnavailableError` with nothing written), computes the new list with ``edit(current)`` (``current`` is ``None`` when the stored policy is invalid),
    validates all of it (``ValueError``) and refuses a mismatching ``expected_policy_digest``
    (`SpecialistPolicyConflictError`) before writing; ``None`` skips that check only for the CLI's locked
    read-modify-write. Only that key changes, and an empty list removes it. Each change appends one
    ``update_specialist_policy`` Decision Trail row (ids, roles, brief digests, model selections and the old and new
    ``required_policy_revision``; never brief text); when that row cannot be written the registry is restored and
    `SpecialistPolicyUnavailableError` is raised. An edit that changes nothing writes nothing (``changed: False``).
    """
    _check_policy_write(actor, expected_policy_digest)
    with contextlib.ExitStack() as stack:
        repos = _locked_registry(stack)
        found = get_repo(slug_or_full, repos) if isinstance(slug_or_full, str) else None
        if found is None:
            raise RepoNotFoundError(f"Repository {slug_or_full!r} is not registered.")
        slug = str(found["slug"])
        entry = dict(repos[slug])
        stored = _specialists.stored_policy(entry)
        try:
            current: Optional[list[Any]] = _specialists.validate_policy(stored)
        except ValueError:
            current = None
        new = _specialists.validate_policy(edit(current))
        require_reasoning_effort_support(r["model"]["reasoning_effort"] for r in new if r["model"])
        digest = _specialists.policy_digest(stored)
        if expected_policy_digest is not None and expected_policy_digest != digest:
            raise SpecialistPolicyConflictError(
                "The specialist policy changed since it was read: reload it and edit again", {"policy_digest": digest})
        evidence = _specialists.policy_change(current or [], new)
        if new == stored:
            return _policy_result(slug, entry, evidence, changed=False, decision_id=None)
        evidence.update(old_policy_digest=digest, new_policy_digest=_specialists.policy_digest(new),
                        old_policy_valid=current is not None)
        if new:
            entry[_specialists.POLICY_KEY] = new
        else:
            entry.pop(_specialists.POLICY_KEY, None)
        row = _save_recorded(repos, slug, entry, str(actor), evidence)
    return _policy_result(slug, entry, evidence, changed=True, decision_id=row["id"])


def _policy_result(slug: str, entry: Mapping[str, Any], evidence: Mapping[str, Any], *, changed: bool,
                   decision_id: Optional[str]) -> dict[str, Any]:
    code_check = resolve_phase_model("verify", repo_slug=slug, subphase="verify_code")
    view = _specialists.specialist_policy_view(_specialists.stored_policy(entry), code_check)
    return {"ok": True, "repo": slug, "changed": changed, "decision_id": decision_id,
            "changed_reviewers": evidence["changed_reviewers"] if changed else [],
            "old_required_policy_revision": evidence["old_required_policy_revision"],
            "required_policy_revision": view["required_policy_revision"], "specialist_policy": view}


def remove_repo(slug_or_full: str) -> dict[str, Any]:
    """Remove a repository from Factonio's settings (does not delete local files)."""
    found = get_repo(slug_or_full)
    if found is None:
        return {"ok": False, "error": f"Repository {slug_or_full!r} is not registered."}
    slug = str(found["slug"])
    with repos_store_lock():
        repos = list_repos()
        repos.pop(slug, None)
        save_settings({"repos": repos})
    return {"ok": True, "removed": slug, "repo": found.get("repo")}


def registered_checkout(repo_spec: str) -> tuple[Optional[dict[str, Any]], Optional[Path]]:
    entry = get_repo(repo_spec)
    if entry and entry.get("path"):
        path = Path(str(entry["path"])).expanduser()
        if (path / ".git").exists():
            return entry, path
    return entry, None
