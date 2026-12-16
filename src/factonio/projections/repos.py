"""`/v2` repositories, harness trust and effective policy read models (`GET /v2/repos*`, `GET /v2/policy`).

Pure core (zero I/O): `resolve_policy` (repo -> global -> default inheritance with an explicit ``source``),
`model_field`, `harness_view` (with its `actions` descriptors), `repo_view`, `watchdog_view` and `doctor_view`.
Thin shells: `load_repos` / `load_policy` read `config.yaml` and `repos.json` strictly (a corrupt or unreadable store
is `StoreUnavailableError`, never an empty registry), the checkouts' `.factonio/` files and the approval store by direct
file reads, memoized on an ``os.stat`` version; the Doctor summary spawns nothing and is memoized for 60 s. No view
carries a checkout path, an approval key or a host path.
"""

from __future__ import annotations

import os
import re
import shlex
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Optional

from ..config import config
from ..foundation.registries import resolve_repo_forge_id
from ..foundation.validators import is_local_only_entry, validate_opt_in
from ..foundation.vocabulary import (
    DESIGN_APPROVAL_POLICIES,
    DESIGN_PROVIDERS,
    GATE_VERIFY_ON_CI_POLICIES,
    LEGACY_DESIGN_PROVIDERS,
    MERGE_METHODS,
    MERGE_POLICIES,
    OPT_IN_DEFAULT,
    OPT_IN_PHASES,
    OVERLAP_REBASE_POLICIES,
    PUBLISH_POLICIES,
    RIGOR_LEVELS,
    is_host_path_value,
)
from ..foundation.store_kanban import query_card_heads, resolve_kanban_db_path
from ..foundation.validators import RESOURCE_NAME_HINT, RESOURCE_SLOT_HINT, validate_host_resources
from ..harness import approval
from ..harness.approval import APPROVALS_FILE
from ..harness.runtime_parts.resource_slots import resource_status, stop_outside
from ..metrics import otlp
from ..setup.profile_setup import run_doctor
from . import memo
from .actions import approve_harness_action, revoke_harness_action
from .watermark import StoreUnavailableError

PRECEDENCE: tuple[str, ...] = ("repo", "global", "default")
SOURCES: tuple[str, ...] = (*PRECEDENCE, "invalid")
DOCTOR_TTL_S = 60.0
DOCTOR_MEMO_MAX = 8
REDACTED_PATH = "<path>"
REGISTRY_IDENTITY_FIELDS: tuple[str, ...] = ("repo", "path", "slug")
SETTINGS_UNAVAILABLE = "config.yaml or the repository registry (repos.json) is unreadable or corrupt"
_TOKEN_RE = re.compile(r"\S+")
# A `file:` URI, or any URI whose path starts at a home / host directory (`vocabulary` misses ``file:///home/...``).
_URI_HOST_PATH_RE = re.compile(
    r"(?:^|[^\w+.-])(?:file:/|[A-Za-z][\w+.-]*:/*(?:/(?:home|Users|root|tmp|var|private|opt|mnt|srv|Volumes)/|~/))",
    re.IGNORECASE,
)

Value = Optional[str | int]


# --- policy inheritance (pure) -----------------------------------------------------------------------------------


def _choice(allowed: Iterable[str]) -> Callable[[Any], str]:
    options = tuple(allowed)

    def parse(value: Any) -> str:
        norm = value.strip().lower() if isinstance(value, str) else None
        if norm not in options:
            raise ValueError(f"must be one of {', '.join(options)}")
        return norm

    return parse


def _positive_int(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("must be a positive integer")
    return value


def _rigor(value: Any) -> Optional[str]:
    """``None`` (inherit) for unset / ``inherit`` / ``default`` (`config.resolve_rigor`)."""
    if value is None or (isinstance(value, str) and value.strip().lower() in ("", "inherit", "default")):
        return None
    return _choice(RIGOR_LEVELS)(value)


def _design_provider(value: Any) -> str:
    """Legacy ``auto`` resolves to ``hermes`` (`config._resolve_design_effective`)."""
    parsed = _choice((*DESIGN_PROVIDERS, *LEGACY_DESIGN_PROVIDERS))(value)
    return "hermes" if parsed in LEGACY_DESIGN_PROVIDERS else parsed


def _falsy_inherits(parse: Callable[[Any], str]) -> Callable[[Any], Optional[str]]:
    """A falsy value inherits (`config.resolve_design_provider` reads ``repo.get(key) or settings.get(key)``)."""
    return lambda value: parse(str(value)) if value else None


@dataclass(frozen=True)
class PolicySpec:
    """One inheritable setting: its keys per level (the first present key is authoritative), built-in default,
    strict parser (``ValueError`` = invalid, ``None`` = inherit) and the effective value when invalid."""

    name: str
    repo_keys: tuple[str, ...]
    global_keys: tuple[str, ...]
    default: str | int
    parse: Callable[[Any], Any]
    when_invalid: Value = None


POLICY_SPECS: tuple[PolicySpec, ...] = (
    PolicySpec("merge_policy", ("merge_policy",), ("default_merge_policy",), "ask", _choice(MERGE_POLICIES), "ask"),
    PolicySpec("merge_method", ("merge_method",), ("default_merge_method",), "squash", _choice(MERGE_METHODS)),
    PolicySpec("publish_policy", ("publish_policy",), ("default_publish_policy",), "ask", _choice(PUBLISH_POLICIES),
               "ask"),
    PolicySpec("max_retries", ("max_retries", "max_fix_rounds"), ("default_max_retries", "default_max_fix_rounds"),
               3, _positive_int),
    PolicySpec("gate_verify_on_ci", ("gate_verify_on_ci",), ("default_gate_verify_on_ci",), "auto",
               _choice(GATE_VERIFY_ON_CI_POLICIES)),
    PolicySpec("overlap_rebase_policy", ("overlap_rebase_policy",), ("default_overlap_rebase_policy",), "strict",
               _choice(OVERLAP_REBASE_POLICIES)),
    PolicySpec("default_rigor", ("default_rigor",), ("default_rigor",), "standard", _rigor),
    PolicySpec("design_provider", ("design_provider",), ("design_provider",), "hermes",
               _falsy_inherits(_design_provider)),
    PolicySpec("design_approval", ("design_approval",), ("design_approval",), "ask",
               _falsy_inherits(_choice(DESIGN_APPROVAL_POLICIES)), "ask"),
    # Owner-only per-Repository opt-ins: no global level, so an unset repo always inherits the built-in `off`.
    PolicySpec("o11y_check", ("o11y_check",), (), OPT_IN_DEFAULT, partial(validate_opt_in, source="o11y_check"),
               OPT_IN_DEFAULT),
    PolicySpec("flag_audit", ("flag_audit",), (), OPT_IN_DEFAULT, partial(validate_opt_in, source="flag_audit"),
               OPT_IN_DEFAULT),
)
POLICY_FIELDS: tuple[str, ...] = tuple(s.name for s in POLICY_SPECS)


def _explicit(spec: PolicySpec, keys: tuple[str, ...], level: Mapping[str, Any]) -> tuple[str, Any, Any]:
    """``(state, raw, parsed)`` of one level: ``set``, ``invalid`` or ``inherit`` (absent or an inherit token)."""
    for key in keys:
        if key in level:
            raw = level[key]
            try:
                parsed = spec.parse(raw)
            except ValueError:
                return "invalid", raw, None
            return ("inherit", raw, None) if parsed is None else ("set", raw, parsed)
    return "inherit", None, None


def _wire(raw: Any) -> Value:
    """A stored value as served: text or a real integer; any other JSON type is ``None`` (its source says invalid)."""
    return raw if isinstance(raw, str) or type(raw) is int else None


def policy_field(value: Any, inherited: Value, effective: Value, source: str) -> dict[str, Any]:
    if source not in SOURCES:
        raise ValueError(f"source must be one of {', '.join(SOURCES)}; got {source!r}")
    return {"value": _wire(value), "inherited": inherited, "effective": effective, "source": source}


def resolve_global(spec: PolicySpec, settings: Mapping[str, Any]) -> dict[str, Any]:
    """The global level: ``settings`` (root `config.yaml`) over the built-in default."""
    state, raw, parsed = _explicit(spec, spec.global_keys, settings)
    if state == "set":
        return policy_field(raw, spec.default, parsed, "global")
    if state == "invalid":
        return policy_field(raw, spec.default, spec.when_invalid, "invalid")
    return policy_field(raw, spec.default, spec.default, "default")


def resolve_policy(spec: PolicySpec, entry: Mapping[str, Any], settings: Mapping[str, Any]) -> dict[str, Any]:
    """One repository setting: its explicit value, else the global level's (inheriting its ``source``). A
    local-only repository never publishes on its own (`config.resolve_publish_policy`)."""
    upper = resolve_global(spec, settings)
    state, raw, parsed = _explicit(spec, spec.repo_keys, entry)
    if state == "set":
        out = policy_field(raw, upper["effective"], parsed, "repo")
    elif state == "invalid":
        out = policy_field(raw, upper["effective"], spec.when_invalid, "invalid")
    else:
        out = policy_field(raw, upper["effective"], upper["effective"], upper["source"])
    if spec.name == "publish_policy" and is_local_only_entry(entry):
        out["effective"] = "ask"
    return out


def resolve_defaults(settings: Mapping[str, Any]) -> dict[str, Any]:
    return {spec.name: resolve_global(spec, settings) for spec in POLICY_SPECS}


# --- models (pure) -----------------------------------------------------------------------------------------------


def _model_source(source: Any) -> str:
    text = str(source or "")
    return "repo" if text.startswith("repo:") else "global" if text.startswith("auxiliary.") else "default"


def _effort(value: Any) -> Optional[str]:
    """A served reasoning effort: a known level, else ``None``."""
    return value if isinstance(value, str) and value in config.REASONING_EFFORT_LEVELS else None


def _effort_source(source: Any) -> str:
    return "invalid" if source == "invalid" else _model_source(source)


def model_field(info: Mapping[str, Any], inherited: Optional[str], own_source: str) -> dict[str, Any]:
    """``{value, inherited, effective, source, vendor, model_short, reasoning_effort, reasoning_effort_source}`` of one
    resolved phase model; ``value`` is the override stored at ``own_source`` (the level being viewed), ``None`` when
    inherited from another level. The resolver's ``reasoning_effort_warning`` may quote operator input: never served."""
    model = info.get("model") if isinstance(info.get("model"), str) and info.get("model") else None
    provider = info.get("provider") if isinstance(info.get("provider"), str) else None
    source = _model_source(info.get("source"))
    effort_source = _effort_source(info.get("reasoning_effort_source"))
    return {
        "value": model if source == own_source else None, "inherited": inherited or None, "effective": model,
        "source": source, "vendor": config.infer_model_vendor(provider, model) if model else None,
        "model_short": model.rsplit("/", 1)[-1] if model else None,
        "reasoning_effort": None if effort_source == "invalid" else _effort(info.get("reasoning_effort")),
        "reasoning_effort_source": effort_source,
    }


def repo_models(models: Mapping[str, Mapping[str, Any]], global_models: Mapping[str, Mapping[str, Any]]
                ) -> dict[str, dict[str, Any]]:
    """Per phase: a ``repo:`` override over the phase's global model (``inherited``)."""
    return {phase: model_field(info, global_models.get(phase, {}).get("model"), "repo") for phase, info in models.items()}


def phase_models(models: Mapping[str, Mapping[str, Any]], profile_model: str) -> dict[str, dict[str, Any]]:
    """Per phase at the global level: an ``auxiliary.`` slot over the worker-profile default (opt-in phases have no
    default)."""
    return {phase: model_field(info, None if phase in OPT_IN_PHASES else profile_model, "global")
            for phase, info in models.items()}


# --- host-path redaction (pure) ----------------------------------------------------------------------------------


def redact_host_paths(text: str, aliases: Iterable[str] = ()) -> str:
    """``text`` with every alias (a Hermes home or checkout location) and every whitespace token that
    `vocabulary.is_host_path_value` flags or that embeds a host-path URI (``file:///home/u``) replaced by
    `REDACTED_PATH`."""
    for alias in sorted({a.rstrip("/") for a in aliases if isinstance(a, str)}, key=len, reverse=True):
        if len(alias) > 1:
            text = text.replace(alias, REDACTED_PATH)
    return _TOKEN_RE.sub(lambda m: REDACTED_PATH if _is_host_path_token(m.group(0)) else m.group(0), text)


def _is_host_path_token(token: str) -> bool:
    return is_host_path_value(token) or _URI_HOST_PATH_RE.search(token) is not None


def public_tree(value: Any, aliases: Iterable[str]) -> Any:
    """``value`` with `redact_host_paths` applied to every string at any depth (keys and shape preserved), except
    `actions` descriptors, whose ``/v2/...`` endpoints are built from a validated slug (`actions.py`)."""
    if isinstance(value, str):
        return redact_host_paths(value, aliases)
    if isinstance(value, Mapping):
        return {k: v if k == "actions" else public_tree(v, aliases) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [public_tree(v, aliases) for v in value]
    return value


def _public(value: Any, aliases: Iterable[str]) -> Any:
    return redact_host_paths(value, aliases) if isinstance(value, str) else value


def command_text(command: Any) -> str:
    """One harness command as displayed: a shell string as is, an argv list shell-joined, anything else (a v3 setup
    step, ``cache_env``, ``runtime``, a report entry) as its canonical JSON identity."""
    if isinstance(command, str):
        return command
    if isinstance(command, list) and all(isinstance(arg, str) for arg in command):
        return shlex.join(command)
    return approval.command_key(command)


def _command_texts(commands: Iterable[Any], aliases: Iterable[str]) -> list[str]:
    unique = {approval.command_key(c): c for c in commands}
    return [redact_host_paths(command_text(c), aliases) for c in unique.values()]


# --- harness trust (pure) ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HarnessFacts:
    """What the loader read: ``checkout`` exists, `.factonio/` files ``unreadable``, ``present``, their live
    ``digest`` / ``commands`` (`compute_harness_command_digest`) and the active approval ``record``."""

    checkout: bool
    unreadable: bool = False
    present: bool = False
    digest: Optional[str] = None
    commands: Optional[dict[str, Any]] = None
    record: Optional[dict[str, Any]] = None


def _harness_state(facts: HarnessFacts) -> tuple[bool, Optional[str]]:
    """``(approved, reason)``: approved only when the live harness matches the recorded owner approval."""
    if not facts.checkout:
        return False, "the local checkout is missing"
    if facts.unreadable:
        return False, "the .factonio/ files are unreadable"
    if not facts.present or facts.digest is None:
        return False, "the checkout has no .factonio/ harness"
    return approval.evaluate_approval_match(facts.digest, facts.record or {})


def harness_actions(slug: str, *, live_digest: Optional[str], approved: bool, approved_digest: Optional[str],
                    worker: bool) -> list[dict[str, Any]]:
    """``approve_harness`` (pinning the live digest) while unapproved, ``revoke_harness`` while an approval is
    recorded; both disabled in a worker context (owner-only)."""
    reason = approval.OWNER_ONLY_ERROR if worker else None
    out = []
    try:
        if live_digest is not None and not approved:
            out.append(approve_harness_action(slug=slug, expected_digest=live_digest, disabled_reason=reason))
        if approved_digest is not None:
            out.append(revoke_harness_action(slug=slug, disabled_reason=reason))
    except ValueError:  # a slug that cannot be one URL path segment has no actionable route
        return []
    return out


def harness_view(slug: str, facts: HarnessFacts, *, worker: bool, aliases: Iterable[str] = ()) -> dict[str, Any]:
    """`GET /v2/repos/{slug}/harness`: live vs approved command digest, the command diff and its actions."""
    aliases = tuple(aliases)
    record = facts.record if isinstance(facts.record, dict) else {}
    approved, reason = _harness_state(facts)
    live_digest = facts.digest if facts.checkout and facts.present and not facts.unreadable else None
    digest = record.get("digest")
    approved_digest = digest if isinstance(digest, str) and digest else None
    live = approval.flatten_commands(facts.commands) if live_digest is not None else []
    granted = approval.flatten_commands(record.get("commands"))
    live_keys, granted_keys = ({approval.command_key(c) for c in group} for group in (live, granted))
    return {
        "present": facts.present, "approved": approved, "reason": _public(reason, aliases),
        "live_digest": live_digest, "approved_digest": approved_digest,
        "approved_at": record.get("approved_at") if isinstance(record.get("approved_at"), str) else None,
        "approved_by": record.get("actor") if isinstance(record.get("actor"), str) else None,
        "commands": _command_texts(live, aliases),
        "added_commands": _command_texts((c for c in live if approval.command_key(c) not in granted_keys), aliases),
        "removed_commands": _command_texts((c for c in granted if approval.command_key(c) not in live_keys),
                                           aliases),
        "actions": harness_actions(slug, live_digest=live_digest, approved=approved, approved_digest=approved_digest,
                                   worker=worker),
    }


# --- repository view (pure) --------------------------------------------------------------------------------------


def _forge(entry: Mapping[str, Any]) -> Optional[str]:
    try:
        return resolve_repo_forge_id(entry)
    except ValueError:
        return None


def _text(entry: Mapping[str, Any], key: str) -> Optional[str]:
    value = entry.get(key)
    return value if isinstance(value, str) and value.strip() else None


def repo_view(slug: str, entry: Mapping[str, Any], settings: Mapping[str, Any], *,
              models: dict[str, dict[str, Any]], harness: dict[str, Any], aliases: Iterable[str] = ()
              ) -> dict[str, Any]:
    """One registered repository: identity (no checkout path), every policy field with its source, per-phase models
    and harness trust."""
    aliases = tuple(aliases)
    url = _text(entry, "url")
    policy = {}
    for spec in POLICY_SPECS:
        field = resolve_policy(spec, entry, settings)
        policy[spec.name] = {**field, "value": _public(field["value"], aliases)}
    return {
        "slug": slug, "repo": _text(entry, "repo"), "forge": _forge(entry), "host": _text(entry, "host"),
        "url": url if url is not None and url.startswith(("https://", "http://")) else None,
        "default_branch": _text(entry, "default_branch") if "default_branch" in entry else "main",
        "has_required_checks": entry.get("has_required_checks") is True,
        **policy, "models": models, "harness": harness,
    }


def _minutes(value: Any) -> Optional[int]:
    """The watchdog's lenient integer reading of a minutes setting (``None`` when absent or unparsable)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def watchdog_view(settings: Mapping[str, Any]) -> dict[str, int]:
    """Integer minutes; a non-positive ``initial_progress_minutes`` disables the silent-start check (``0``)."""
    interval = _minutes(settings.get("watchdog_interval_minutes"))
    stale = _minutes(settings.get("stale_heartbeat_minutes"))
    initial = _minutes(settings.get("initial_progress_minutes"))
    defaults = config.DEFAULT_SETTINGS
    return {
        "interval_minutes": interval if interval and interval > 0 else int(defaults["watchdog_interval_minutes"]),
        "stale_heartbeat_minutes": stale if stale and stale > 0 else int(defaults["stale_heartbeat_minutes"]),
        "initial_progress_minutes": (int(defaults["initial_progress_minutes"]) if initial is None
                                     else max(initial, 0)),
    }


def doctor_view(report: Mapping[str, Any]) -> dict[str, Any]:
    """The path-free Doctor summary: check names and outcomes only (no ``detail`` text)."""
    checks = [{"name": str(c.get("name")), "ok": c.get("ok") is True}
              for c in report.get("checks") or [] if isinstance(c, Mapping)]
    return {
        "ok": report.get("ok") is True and all(c["ok"] for c in checks),
        "failing": [c["name"] for c in checks if not c["ok"]],
        "warnings_count": len(report.get("warnings") or []),
        "checks": checks,
    }


def verify_panel_view(panel: Mapping[str, Any], aliases: Iterable[str] = ()) -> dict[str, Any]:
    aliases = tuple(aliases)
    entries = [e for e in panel.get("entries") or [] if isinstance(e, Mapping)]
    return {
        "source": "default" if panel.get("source") == "unset" else "global",
        "valid": panel.get("valid") is True,
        "warning": _public(panel.get("warning"), aliases) if isinstance(panel.get("warning"), str) else None,
        "advisories": [redact_host_paths(a, aliases) for a in panel.get("advisories") or [] if isinstance(a, str)],
        "members": [{"label": redact_host_paths(str(e.get("label") or e.get("model")), aliases),
                     "vendor": e.get("vendor") if isinstance(e.get("vendor"), str) else None,
                     "model_short": str(e.get("model") or "").rsplit("/", 1)[-1] or None,
                     "reasoning_effort": _effort(e.get("reasoning_effort"))} for e in entries],
    }


# --- thin read-only shells ---------------------------------------------------------------------------------------


def _read_inputs() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """``(root settings, registry)`` read strictly; `StoreUnavailableError` (path-free) when either is corrupt."""
    settings = config.read_plugin_settings_strict()
    if settings is None:
        raise StoreUnavailableError(SETTINGS_UNAVAILABLE)
    return settings, read_registry()


def valid_registry_entry(entry: Any) -> bool:
    """A registry record is a mapping whose identity fields (``repo``, ``path``, ``slug``), when present, are strings."""
    return isinstance(entry, dict) and all(isinstance(entry[k], str) for k in REGISTRY_IDENTITY_FIELDS if k in entry)


def read_registry() -> dict[str, dict[str, Any]]:
    """The merged repository registry, sorted by slug, read strictly: an unreadable store or any malformed record
    (never silently dropped) is a path-free `StoreUnavailableError`."""
    try:
        registry = config.list_repos()
    except (OSError, ValueError):
        raise StoreUnavailableError(SETTINGS_UNAVAILABLE) from None
    if not all(valid_registry_entry(info) for info in registry.values()):
        raise StoreUnavailableError(SETTINGS_UNAVAILABLE)
    return {str(slug): dict(info) for slug, info in sorted(registry.items())}


def _stat_token(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _store_token(path: Path) -> tuple[int, int, int] | None:
    """`_stat_token` of a store every view reads: missing is ``None``; any other ``OSError`` is a path-free
    `StoreUnavailableError`."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        raise StoreUnavailableError(SETTINGS_UNAVAILABLE) from None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _checkout(entry: Mapping[str, Any]) -> Optional[Path]:
    raw = entry.get("path")
    return Path(raw).expanduser() if isinstance(raw, str) and raw.strip() else None


def _home_aliases() -> tuple[str, ...]:
    return tuple(str(p) for p in {config.get_hermes_home_path(), config.get_root_hermes_home_path()})


def _aliases(entry: Mapping[str, Any]) -> tuple[str, ...]:
    root = _checkout(entry)
    return (*_home_aliases(), *((str(root), os.path.realpath(root)) if root is not None else ()))


def _all_aliases(registry: Mapping[str, Mapping[str, Any]]) -> set[str]:
    return {*_home_aliases(), *(a for entry in registry.values() for a in _aliases(entry))}


def _version(registry: Mapping[str, Mapping[str, Any]]) -> tuple[Any, ...]:
    """Everything the views read, by ``os.stat`` only: `config.yaml`, `repos.json`, the approval store, the worker
    profile's config, each checkout's `.factonio/` files, and whether this process is a worker (action eligibility).
    An unstat-able store is `StoreUnavailableError`; an unreadable checkout is reported by its harness view."""
    home = config.get_root_hermes_home_path()
    registry_path = config.repos_store_path()
    stores = (home / "config.yaml", registry_path, registry_path.parent / APPROVALS_FILE,
              home / "profiles" / config.WORKER_PROFILE / "config.yaml")
    checkouts = []
    for slug, entry in registry.items():
        root = _checkout(entry)
        files = () if root is None else (root, root / ".factonio" / "harness.json", root / ".factonio" / "verify.md")
        checkouts.append((slug, root is not None, tuple(_stat_token(p) for p in files)))
    return tuple(_store_token(p) for p in stores), tuple(checkouts), config.in_worker_context()


def read_harness_facts(slug: str, entry: Mapping[str, Any]) -> HarnessFacts:
    """Direct file reads only (`approval.read_live_harness`): no git, no subprocess, nothing written."""
    root = _checkout(entry)
    if root is None or not root.is_dir():
        return HarnessFacts(checkout=False)
    record = approval.load_approval_record(f"repo:{slug}")
    try:
        manifest, md = approval.read_live_harness(root)
    except OSError:  # `HarnessApprovalError`: an unreadable `.factonio/` file
        return HarnessFacts(checkout=True, unreadable=True, record=record)
    if manifest is None and md is None:
        return HarnessFacts(checkout=True, record=record)
    digest, commands = approval.compute_harness_command_digest(manifest, md)
    return HarnessFacts(checkout=True, present=True, digest=digest, commands=commands, record=record)


def _models(slug: Optional[str], reads: Optional[config.ConfigReads] = None) -> dict[str, dict[str, Any]]:
    try:
        return config.resolve_all_phase_models(repo_slug=slug, reads=reads)
    except (OSError, ValueError):
        raise StoreUnavailableError(SETTINGS_UNAVAILABLE) from None


def _compute_repos(settings: dict[str, Any], registry: dict[str, dict[str, Any]], worker: bool) -> dict[str, Any]:
    reads: config.ConfigReads = {}  # one config read per batch, not per repository and phase
    global_models = _models(None, reads)
    repos = []
    for slug, entry in registry.items():
        aliases = _aliases(entry)
        harness = harness_view(slug, read_harness_facts(slug, entry), worker=worker, aliases=aliases)
        repos.append(repo_view(slug, entry, settings, models=repo_models(_models(slug, reads), global_models),
                               harness=harness, aliases=aliases))
    return public_tree({"repos": repos, "defaults": _public_defaults(settings)}, _all_aliases(registry))


def _public_defaults(settings: Mapping[str, Any]) -> dict[str, Any]:
    aliases = _home_aliases()
    return {name: {**field, "value": _public(field["value"], aliases)}
            for name, field in resolve_defaults(settings).items()}


def load_repos() -> dict[str, Any]:
    """`GET /v2/repos`: ``{repos[], defaults}`` (memoized until a read input's ``os.stat`` version changes)."""
    settings, registry = _read_inputs()
    version = _version(registry)
    return memo.get_or_compute(("v2.repos",), version, lambda: _compute_repos(settings, registry, version[-1]))


def find_repo(payload: Mapping[str, Any], slug: str) -> Optional[dict[str, Any]]:
    """The repo of a `load_repos` payload registered as ``slug`` (case-insensitive), else ``None``."""
    needle = slug.strip().lower()
    return next((r for r in payload.get("repos") or [] if str(r.get("slug")).lower() == needle), None)


_DOCTOR_LOCK = threading.Lock()
_DOCTOR: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def doctor_summary(plugin_dir: Path, *, now: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """`doctor_view` of a spawn-free `run_doctor` (PATH lookups only), memoized for `DOCTOR_TTL_S` seconds per
    ``(Hermes home, plugin_dir)`` (at most `DOCTOR_MEMO_MAX` entries, oldest evicted first)."""
    key = (str(config.get_root_hermes_home_path()), str(plugin_dir))
    started = now()
    with _DOCTOR_LOCK:
        hit = _DOCTOR.get(key)
        if hit is not None and 0 <= started - hit[0] < DOCTOR_TTL_S:
            return hit[1]
    try:
        report = run_doctor(plugin_dir, probe_commands=False)
    except (OSError, ValueError):  # e.g. an invalid `design_provider` the Doctor itself cannot resolve
        report = {"ok": False, "checks": [{"name": "doctor", "ok": False}], "warnings": []}
    value = doctor_view(report)
    with _DOCTOR_LOCK:
        _DOCTOR.pop(key, None)
        _DOCTOR[key] = (started, value)
        while len(_DOCTOR) > DOCTOR_MEMO_MAX:
            del _DOCTOR[next(iter(_DOCTOR))]
    return value


def clear_doctor_memo() -> None:
    with _DOCTOR_LOCK:
        _DOCTOR.clear()


def _compute_policy(settings: dict[str, Any]) -> dict[str, Any]:
    aliases = _home_aliases()
    try:
        panel = config.resolve_verify_panel()
    except (OSError, ValueError):
        raise StoreUnavailableError(SETTINGS_UNAVAILABLE) from None
    return {
        "defaults": _public_defaults(settings),
        "phase_models": phase_models(_models(None), config.profile_default_model()[1]),
        "verify_panel": verify_panel_view(panel, aliases),
        "precedence": list(PRECEDENCE),
        "watchdog": watchdog_view(settings),
    }


def _expand_otlp_file_path(settings: Mapping[str, Any]) -> Mapping[str, Any]:
    """The shell-side ``~`` expansion `otlp.resolve_otlp_settings` requires; an unresolvable ``~user`` stays unexpanded
    so the core fails it closed as invalid."""
    raw = settings.get("otlp_file_path") if isinstance(settings, Mapping) else None
    if not (isinstance(raw, str) and raw.strip().startswith("~")):
        return settings
    try:
        return {**settings, "otlp_file_path": str(Path(raw.strip()).expanduser())}
    except (RuntimeError, ValueError):
        return settings


def telemetry_policy(settings: Mapping[str, Any], environ: Mapping[str, str]) -> dict[str, Any]:
    """The `/v2/policy` ``telemetry`` block (`otlp.telemetry_view`) plus how many auth headers the env configures:
    a count only, never a header name or value. Path arithmetic and env reads only: nothing is created or sent."""
    default_path = config.repos_store_path().parent.joinpath(*otlp.DEFAULT_TRACES_RELPATH)
    resolved = otlp.resolve_otlp_settings(_expand_otlp_file_path(settings), default_file_path=str(default_path))
    headers, _ = otlp.parse_otlp_headers(*(environ.get(name) for name in otlp.AUTH_HEADER_ENV_VARS))
    return {**otlp.telemetry_view(resolved), "auth_headers_configured": len(headers)}


def _resource_status(settings: Mapping[str, Any]) -> tuple[dict[str, tuple[str, ...]], dict[str, Any], Optional[str]]:
    """``(capacities, live resource_status, validation error)`` for ``settings.resources``."""
    try:
        capacities = validate_host_resources(settings.get("resources"))
    except ValueError as exc:
        return {}, {}, str(exc)
    return capacities, (resource_status(capacities) if capacities else {}), None


def resources_policy(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The `/v2/policy` ``resources`` block: each owner-configured shared resource with its slot names and how many
    slots are in use / requests are queued right now (read-only `resource_status`), and whether the owner shows the
    Resources tab, plus the name and slot rules in words. An invalid ``settings.resources`` serves no items and its
    validation ``error``."""
    capacities, status, error = _resource_status(settings)
    return {"tab": settings.get("resources_tab") is True, "name_hint": RESOURCE_NAME_HINT, "slot_hint": RESOURCE_SLOT_HINT,
            "error": error, "items": [
        {"name": name, "slots": list(labels), "in_use": len(status[name]["held"]), "queued": len(status[name]["queued"]),
         "busy": sorted({h["label"] for h in status[name]["held"]})}
        for name, labels in sorted(capacities.items())]}


STOP_REASON = "the host owner removed the shared resource slot it held"


def stop_removed_slots(settings: Mapping[str, Any]) -> int:
    """Ask the hooks holding a slot ``settings.resources`` no longer has to stop (`resource_slots.stop_outside`);
    an invalid setting stops nothing. Returns how many hooks were asked."""
    capacities, _status, error = _resource_status(settings)
    return 0 if error is not None else stop_outside(capacities, STOP_REASON)


def resources_board(settings: Mapping[str, Any]) -> dict[str, Any]:
    """`GET /v2/resources`: every slot with the Card holding it and each resource's FIFO queue (oldest first). A Card
    the board no longer has keeps its id with an empty title and Workstream."""
    capacities, status, error = _resource_status(settings)
    card_ids = {e["card_id"] for s in status.values() for e in (*s["held"], *s["queued"]) if e["card_id"]}
    heads = query_card_heads(resolve_kanban_db_path(), card_ids)

    def who(e: Mapping[str, Any]) -> dict[str, Any]:
        head = heads.get(e["card_id"] or "", {})
        return {"card_id": e["card_id"], "title": head.get("title", ""), "workstream": head.get("workstream", ""),
                "hook": e["hook"], "repo": e["repo"], "since": e["since"]}

    items = []
    for name, labels in sorted(capacities.items()):
        holders = {e["label"]: who(e) for e in status[name]["held"]}
        items.append({"name": name, "slots": [{"label": label, "holder": holders.get(label)} for label in labels],
                      "retiring": [{"label": label, "holder": holders.get(label)} for label in status[name]["retiring"]],
                      "queue": [{**who(e), "needed": e["needed"]} for e in status[name]["queued"]]})
    return {"tab": settings.get("resources_tab") is True, "error": error, "items": items}


def load_policy(plugin_dir: Path) -> dict[str, Any]:
    """`GET /v2/policy`: ``{defaults, phase_models, verify_panel, precedence, watchdog, telemetry, resources, doctor}``
    (``telemetry`` and ``resources`` are outside the memo: they read the OTLP header env vars and live slot use)."""
    settings, registry = _read_inputs()
    version = _version(registry)
    policy = memo.get_or_compute(("v2.policy",), version, lambda: _compute_policy(settings))
    live = {"telemetry": telemetry_policy(settings, os.environ), "resources": resources_policy(settings),
            "doctor": doctor_summary(plugin_dir)}
    return public_tree({**policy, **live}, _all_aliases(registry))
