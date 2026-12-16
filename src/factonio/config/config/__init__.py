"""Factonio settings, phase model slots, and per-repository configuration."""

from __future__ import annotations

import contextlib
import copy
import os
import tempfile
import threading
from functools import partial
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

try:  # POSIX cross-process advisory locking; absent on Windows.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback (in-process lock only)
    _fcntl = None  # type: ignore[assignment]

from ...foundation.store_kanban import get_hermes_home_path as get_hermes_home_path  # re-export
from ...foundation.store_kanban import get_root_hermes_home_path as get_root_hermes_home_path  # re-export
from ...foundation.store_kanban import normalize_reasoning_effort as normalize_reasoning_effort  # re-export
from ...foundation.validators import compact_host_resources, is_local_only_entry, normalize_repo, validate_host_resources
from ...foundation.validators import single_line as single_line  # re-export
from ...foundation.vocabulary import (  # re-exports: canonical vocabularies live in `vocabulary`
    DESIGN_APPROVAL_POLICIES as DESIGN_APPROVAL_POLICIES,
    DESIGN_PROVIDERS as DESIGN_PROVIDERS,
    GATE_VERIFY_ON_CI_POLICIES as GATE_VERIFY_ON_CI_POLICIES,
    LEGACY_DESIGN_PROVIDERS as LEGACY_DESIGN_PROVIDERS,
    MERGE_METHODS as MERGE_METHODS,
    MERGE_POLICIES as MERGE_POLICIES,
    OPT_IN_PHASES as OPT_IN_PHASES,
    OVERLAP_REBASE_POLICIES as OVERLAP_REBASE_POLICIES,
    PHASES as PHASES,
    PLUGIN_ID as PLUGIN_ID,
    PUBLISH_POLICIES as PUBLISH_POLICIES,
    REASONING_EFFORT_LEVELS as REASONING_EFFORT_LEVELS,
    RIGOR_LEVELS as RIGOR_LEVELS,
    ROUTER_PROVIDERS,
    VENDOR_ALIASES,
    WORKER_PROFILE as WORKER_PROFILE,
    WORKSTREAM_MODES as WORKSTREAM_MODES,
    normalize_phase,
    normalize_verify_subphase_keys,
)
from .models import (
    EFFORT_KEY,
    aux_phase_override,
    bare_model_name,
    detect_claude_design_support as detect_claude_design_support,
    effort_is_set,
    infer_model_vendor as infer_model_vendor,
    model_label,
    normalize_aux_slot,
    ConfigReads,
    read_aux_slot_from_yaml,
    read_once,
    repo_phase_override,
    resolve_effort_chain,
)
from .panel import (
    coerce_panel_list,
    normalize_panel_entry as normalize_panel_entry,
    read_aux_panel,
    validate_verify_panel as validate_verify_panel,
)
from .policies import (
    VERIFY_PANEL_AUX_KEY as VERIFY_PANEL_AUX_KEY,
    merge_policy_or_ask,
    normalize_rigor,
    resolve_generated_rebuild_command as resolve_generated_rebuild_command,
    strict_gate_verify_on_ci as strict_gate_verify_on_ci,
    strict_generated_rebuild_command as strict_generated_rebuild_command,
    strict_merge_method as strict_merge_method,
    strict_overlap_rebase_policy as strict_overlap_rebase_policy,
    strict_publish_policy,
)
from .settings import (
    AUX_TASK_SPECS as AUX_TASK_SPECS,
    DEFAULT_INITIAL_PROGRESS_MINUTES as DEFAULT_INITIAL_PROGRESS_MINUTES,
    DEFAULT_SETTINGS as DEFAULT_SETTINGS,
    DEFAULT_STALE_HEARTBEAT_MINUTES as DEFAULT_STALE_HEARTBEAT_MINUTES,
    PHASE_STALE_HEARTBEAT_MINUTES as PHASE_STALE_HEARTBEAT_MINUTES,
    UNSET,
    acceptance_file_path as acceptance_file_path,
    design_dir_path as design_dir_path,
    holdout_dir_path as holdout_dir_path,
    investigation_report_path as investigation_report_path,
    read_plugin_settings_strict as read_plugin_settings_strict,
    registered_entry,
    repos_store_file,
    repos_store_lock_path,
    repos_store_path as repos_store_path,
    repro_dir_path as repro_dir_path,
    resolve_initial_progress_minutes as resolve_initial_progress_minutes,
    resolve_stale_heartbeat_minutes as resolve_stale_heartbeat_minutes,
    run_data_dir as run_data_dir,
    settings_target,
    spec_file_path as spec_file_path,
    strict_positive_int,
    write_settings,
)
from .workers import (
    WORKER_ENV_MARKERS as WORKER_ENV_MARKERS,
    environ_marks_worker as environ_marks_worker,
    is_worker_profile as is_worker_profile,
    parse_environ,
    proc_ppid,
)

# Vendor families / router providers live in `vocabulary`; legacy private aliases kept for callers.
_VENDOR_ALIASES = VENDOR_ALIASES
_ROUTER_PROVIDERS = ROUTER_PROVIDERS


def load_settings(*, use_root: bool = False) -> dict[str, Any]:
    """Load Factonio settings merged with defaults.

    When running inside the dedicated ``factonio`` worker profile, callers can pass
    ``use_root=True`` (or fall back automatically) so workers see the orchestrator's
    registered repositories and defaults stored in the root profile's config.yaml.
    """
    from hermes_cli.config import load_config_readonly

    raw_settings: dict[str, Any] = {}
    if use_root:
        root_cfg_path = get_root_hermes_home_path() / "config.yaml"
        raw_settings = _read_plugin_settings_from_file(root_cfg_path)
    else:
        try:
            cfg = load_config_readonly() or {}
            entry = ((cfg.get("plugins") or {}).get("entries") or {}).get(PLUGIN_ID) or {}
            settings = entry.get("settings")
            if isinstance(settings, dict):
                raw_settings = copy.deepcopy(settings)
        except Exception:
            raw_settings = {}
        if not raw_settings:
            root_cfg_path = get_root_hermes_home_path() / "config.yaml"
            raw_settings = _read_plugin_settings_from_file(root_cfg_path)

    merged = copy.deepcopy(DEFAULT_SETTINGS)
    for key, value in raw_settings.items():
        if key == "repos" and isinstance(value, dict):
            merged["repos"] = copy.deepcopy(value)
        elif value is not None:
            merged[key] = value
    return merged


def _read_plugin_settings_from_file(config_path: Path) -> dict[str, Any]:
    return read_plugin_settings_strict(config_path) or {}


def resolve_default_max_retries() -> Optional[int]:
    """Global Retry limit from the root config.yaml (read-only), fail closed.

    ``settings.default_max_retries`` wins over the historical persisted ``default_max_fix_rounds``; an explicitly
    present key is authoritative (an invalid value never falls back to the other alias). An absent file
    or both keys omitted yields the documented default; a corrupt or unreadable file, or an explicit
    invalid value (``null``, bool, non-int, ``<= 0``), yields ``None``.
    """
    raw = read_plugin_settings_strict()
    if raw is None:
        return None
    for key in ("default_max_retries", "default_max_fix_rounds"):
        if key in raw:
            return strict_positive_int(raw[key])
    return int(DEFAULT_SETTINGS["default_max_retries"])


def resolve_repo_max_retries(repo: Optional[Mapping[str, Any]], *, default_max: Any = UNSET) -> Optional[int]:
    """Per-repo Retry limit: ``repo.max_retries`` > historical ``repo.max_fix_rounds`` > ``default_max`` (else the global).

    A present key is authoritative: ``null`` / bool / non-int / ``<= 0`` fails closed to ``None``.
    """
    if isinstance(repo, Mapping):
        for key in ("max_retries", "max_fix_rounds"):
            if key in repo:
                return strict_positive_int(repo[key])
    fallback = resolve_default_max_retries() if default_max is UNSET else default_max
    return strict_positive_int(fallback)


def _read_repos_store() -> dict[str, dict[str, Any]]:
    """The durable ``repos.json`` registry (``{}`` when absent). An existing but unreadable, non-JSON or non-object
    store raises ``ValueError`` (fail closed) so a read-modify-write can never replace it with an empty registry."""
    import json

    path = repos_store_file()
    if not os.path.lexists(path):
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"repository registry {path.name} is unreadable or not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"repository registry {path.name} must contain a JSON object")
    return dict(data)


_REPOS_STORE_THREAD_LOCK = threading.RLock()
_REPOS_STORE_LOCK_STATE = threading.local()


@contextlib.contextmanager
def repos_store_lock() -> Iterator[None]:
    """Serialize repository-store read-modify-write transactions.

    Acquires an in-process re-entrant lock plus an exclusive ``fcntl.flock`` on a sibling
    ``repos.json.lock`` file so writers in other threads *and* other processes are
    serialized. Re-entrant within the same thread: nested acquisitions reuse the outer
    lock (the lockfile is opened once per outermost acquisition so each holder has its
    own open file description, which is what makes ``flock`` exclude across processes).
    """
    with _REPOS_STORE_THREAD_LOCK:
        depth = getattr(_REPOS_STORE_LOCK_STATE, "depth", 0)
        if depth > 0:
            _REPOS_STORE_LOCK_STATE.depth = depth + 1
            try:
                yield
            finally:
                _REPOS_STORE_LOCK_STATE.depth -= 1
            return

        lock_path = repos_store_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            _REPOS_STORE_LOCK_STATE.depth = 1
            try:
                yield
            finally:
                _REPOS_STORE_LOCK_STATE.depth = 0
                if _fcntl is not None:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
        finally:
            os.close(fd)


_SPAWN_THREAD_LOCKS: dict[str, threading.Lock] = {}
_SPAWN_THREAD_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def kanban_spawn_lock(kanban_db: Path) -> Iterator[None]:
    """Serialize guarded card spawns on one board across threads and processes (not re-entrant).

    An in-process lock per board plus an exclusive ``fcntl.flock`` on the sibling
    ``<kanban.db>.factonio-spawn.lock``; never creates or opens ``kanban.db`` itself.
    """
    lock_path = kanban_db.with_name(kanban_db.name + ".factonio-spawn.lock")
    key = str(lock_path)
    with _SPAWN_THREAD_LOCKS_GUARD:
        thread_lock = _SPAWN_THREAD_LOCKS.setdefault(key, threading.Lock())
    with thread_lock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(key, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing the only descriptor releases the flock


def save_repos_store(repos: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Persist registered repositories to durable plugin-data/factonio/repos.json.

    Writes go to a unique temporary file in the same directory (fsynced) which then
    atomically replaces ``repos.json``; the whole write runs under ``repos_store_lock()``
    (re-entrant, so callers already holding the lock for a read-modify-write are fine).
    """
    import json

    payload = json.dumps(dict(repos), indent=2, sort_keys=True)
    with repos_store_lock():
        path = repos_store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=".repos.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
        return _read_repos_store()


_SETTINGS_THREAD_LOCK = threading.RLock()
_SETTINGS_LOCK_STATE = threading.local()


@contextlib.contextmanager
def settings_lock(config_path: Optional[Path] = None) -> Iterator[None]:
    """Serialize ``config.yaml`` read-modify-write transactions, like ``repos_store_lock()``.

    In-process re-entrant lock plus an exclusive ``fcntl.flock`` on the sibling
    ``<config.yaml>.lock`` of the resolved target, so other threads and processes are excluded.
    Re-entrant per thread and per lockfile: nested holders of the same lock reuse the outer flock.
    """
    lock_path = settings_target(config_path)
    lock_path = lock_path.with_name(lock_path.name + ".lock")
    key = str(lock_path)
    with _SETTINGS_THREAD_LOCK:
        held: dict[str, int] = getattr(_SETTINGS_LOCK_STATE, "held", None) or {}
        _SETTINGS_LOCK_STATE.held = held
        if held.get(key, 0) > 0:
            held[key] += 1
            try:
                yield
            finally:
                held[key] -= 1
            return

        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(key, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            held[key] = 1
            try:
                yield
            finally:
                held.pop(key, None)
                if _fcntl is not None:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
        finally:
            os.close(fd)


def save_settings(updates: Mapping[str, Any], *, config_path: Optional[Path] = None) -> dict[str, Any]:
    """Persist Factonio settings into config.yaml (and durable repos.json for `repos`).

    The read-modify-write runs under ``settings_lock()`` and lands via an atomic, fsynced
    ``os.replace`` so concurrent writers never lose updates or leave a torn ``config.yaml``.
    """
    remaining = dict(updates)
    if "repos" in remaining and isinstance(remaining["repos"], Mapping) and config_path is None:
        save_repos_store(remaining.pop("repos"))
        if not remaining:
            return load_settings(use_root=True)

    with settings_lock(config_path):
        write_settings(settings_target(config_path), remaining)
    return load_settings(use_root=config_path is None)


def list_repos() -> dict[str, dict[str, Any]]:
    """Return registered repositories keyed by slug (config.yaml merged with plugin-data/repos.json).

    Always reads the root profile's settings so worker profiles see the same canonical
    store as the orchestrator. Returned dicts are deep copies, safe for callers to mutate.
    """
    from_cfg = load_settings(use_root=True).get("repos")
    merged: dict[str, dict[str, Any]] = copy.deepcopy(dict(from_cfg)) if isinstance(from_cfg, dict) else {}
    merged.update(copy.deepcopy(_read_repos_store()))
    return merged


def get_repo(slug_or_full: str, repos: Optional[dict[str, dict[str, Any]]] = None) -> Optional[dict[str, Any]]:
    """Find a registered repository by slug, owner/repo name, or any spelling `normalize_repo` canonicalizes to it
    (a GitHub URL or a ``.git`` suffix), so every caller resolves one canonical entry (in ``repos``, a `list_repos`
    result already read by the caller, else a fresh read)."""
    needle = (slug_or_full or "").strip().lower()
    if not needle:
        return None
    repos = list_repos() if repos is None else repos
    entry = registered_entry(repos, needle)
    if entry is not None:
        return entry
    try:
        canonical = normalize_repo(needle)[0]
    except ValueError:
        return None
    return registered_entry(repos, canonical) if canonical != needle else None


def registered_repo_for_path(path: str | os.PathLike[str]) -> Optional[dict[str, Any]]:
    """The one registered entry whose checkout ``path`` canonicalizes (`os.path.realpath`) to ``path`` resolved, with
    its ``slug``. ``None`` when no entry or more than one (ambiguous) matches, or the registry is unreadable: a
    worktree or a subdirectory of a checkout never maps to the checkout's entry."""
    try:
        target = str(Path(path).resolve())
        matches = [{"slug": slug, **info} for slug, info in list_repos().items()
                   if isinstance(info, dict) and isinstance(info.get("path"), str) and info["path"].strip()
                   and os.path.realpath(os.path.expanduser(info["path"])) == target]
    except (OSError, RuntimeError, ValueError):  # unreadable registry, NUL byte or symlink loop: unregistered
        return None
    return matches[0] if len(matches) == 1 else None


def _profile_default_model(profile_name: str = WORKER_PROFILE) -> tuple[str, str]:
    """Read (provider, model) from a named profile's config.yaml, falling back to root."""
    from hermes_yaml import safe_load

    candidates = [
        get_root_hermes_home_path() / "profiles" / profile_name / "config.yaml",
        get_root_hermes_home_path() / "config.yaml",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = safe_load(path.read_text(encoding="utf-8")) or {}
            model_cfg = data.get("model") if isinstance(data, dict) else None
            if isinstance(model_cfg, dict):
                provider = str(model_cfg.get("provider") or "").strip()
                model = str(model_cfg.get("default") or model_cfg.get("model") or "").strip()
                if model:
                    return provider, model
            elif isinstance(model_cfg, str) and model_cfg.strip():
                return "", model_cfg.strip()
        except Exception:
            continue
    return "", ""


def profile_default_model(profile_name: str = WORKER_PROFILE) -> tuple[str, str]:
    """``(provider, model)`` a phase falls back to without a repo or auxiliary override (``""`` when unset)."""
    return _profile_default_model(profile_name)


def _read_aux_slot(task_key: str, reads: Optional[ConfigReads] = None) -> tuple[str, str, Any]:
    """Configured ``(provider, model, raw reasoning_effort)`` of ``auxiliary.<task_key>``.

    The active config slot wins when it sets any of the three, else the root YAML slot.
    """
    try:
        from hermes_cli.config import load_config_readonly

        aux = (read_once(reads, ("active_config",), load_config_readonly) or {}).get("auxiliary")
        slot = aux.get(task_key) if isinstance(aux, dict) else None
        found = normalize_aux_slot(slot) if isinstance(slot, dict) else ("", "", None)
        if found[0] or found[1] or effort_is_set(found[2]):
            return found
    except Exception:
        pass
    return read_aux_slot_from_yaml(task_key, reads)


def _repo_models_map(repo_slug: str, reads: Optional[ConfigReads] = None) -> tuple[str, Optional[Mapping[str, Any]]]:
    repo = get_repo(repo_slug, read_once(reads, ("repos",), list_repos) if reads is not None else None)
    models_map = repo.get("models") if repo is not None else None
    if repo is None or not isinstance(models_map, dict):
        return repo_slug, None
    return str(repo.get("slug") or repo_slug), models_map


def resolve_phase_model(
    phase: str,
    *,
    repo_slug: Optional[str] = None,
    subphase: Optional[str] = None,
    reads: Optional[ConfigReads] = None,
) -> dict[str, Any]:
    """Resolve effective provider, model and ``reasoning_effort`` for a Factonio phase (``implement`` reads as ``build``).

    Model resolution order:
    1. Per-repo override (``repos.<slug>.models.<subphase>`` (canonical ``verify_code`` / ``verify_behavior``
       before legacy ``verify_diff`` / ``verify_blackbox``) then ``<phase>`` (``build`` before ``implement``))
    2. Hermes auxiliary task slot (``auxiliary.factonio_<phase>``, ``factonio_build`` before
       ``factonio_implement``) when not ``auto``
    3. Fallback to the ``factonio`` worker profile default model (then root profile); an opt-in phase
       (`OPT_IN_PHASES`, i.e. ``summary``) never falls back and resolves to ``source: "off"`` instead

    ``reasoning_effort`` walks the same layers independently of the model (only mapping repo entries carry it):
    the first layer that sets it decides; an invalid value stops the chain as ``null`` / ``invalid`` + a warning.
    Unknown phases and unknown subphases raise ``ValueError``. A ``reads`` batch dict (`read_once`) shares each
    repository, auxiliary-slot and profile config read across one caller's resolutions.
    """
    canon_phase = normalize_phase(phase)
    subphase_keys = normalize_verify_subphase_keys(subphase) if subphase is not None else ()
    phase_keys = ("build", "implement") if canon_phase == "build" else (canon_phase,)
    aux_keys = ("factonio_build", "factonio_implement") if canon_phase == "build" else (f"factonio_{canon_phase}",)

    effort_layers: list[tuple[str, str, Any]] = []
    found = None
    if repo_slug:
        slug = repo_slug
        resolved_slug, models_map = read_once(reads, ("repo", slug), lambda: _repo_models_map(slug, reads))
        if models_map is not None:
            repo_keys = (*subphase_keys, *phase_keys)
            found = repo_phase_override(resolved_slug, models_map, repo_keys, canon_phase)
            for key in repo_keys:
                entry = models_map.get(key)
                if isinstance(entry, Mapping):
                    effort_layers.append((f"repo:{resolved_slug}.models.{key}",
                                          f"repos.{resolved_slug}.models.{key}.{EFFORT_KEY}", entry.get(EFFORT_KEY)))
    if reads is None:
        slots = [(key, _read_aux_slot(key)) for key in aux_keys]
    else:
        slots = [(key, read_once(reads, ("aux", key), partial(_read_aux_slot, key, reads))) for key in aux_keys]
    effort_layers += [(f"auxiliary.{key}", f"auxiliary.{key}.{EFFORT_KEY}", slot[2]) for key, slot in slots]
    effort = resolve_effort_chain(effort_layers)

    found = found or aux_phase_override(canon_phase, slots)
    if found is not None:
        return {**found, **effort}
    if canon_phase in OPT_IN_PHASES:
        return {"phase": canon_phase, "provider": None, "model": None, "source": "off", **effort}

    default_provider, default_model = read_once(reads, ("profile",), lambda: _profile_default_model(WORKER_PROFILE))
    return {
        "phase": canon_phase,
        "provider": default_provider or None,
        "model": default_model or None,
        "source": f"profile:{WORKER_PROFILE}" if default_model else "unset",
        **effort,
    }


def resolve_all_phase_models(*, repo_slug: Optional[str] = None, reads: Optional[ConfigReads] = None
                             ) -> dict[str, dict[str, Any]]:
    """Return resolved model metadata for every Factonio phase, reading each config file once (a caller's
    ``reads`` batch spans several calls, e.g. every registered repository)."""
    reads = {} if reads is None else reads
    return {phase: resolve_phase_model(phase, repo_slug=repo_slug, reads=reads) for phase in PHASES}


def resolve_explicit_summary_model(repo_slug: Optional[str] = None) -> Optional[dict[str, Any]]:
    """The opt-in ``summary`` model when explicitly configured (``repo:`` or ``auxiliary.``), else ``None``."""
    try:
        info = resolve_phase_model("summary", repo_slug=repo_slug)
    except Exception:
        return None
    source = str(info.get("source") or "")
    if info.get("model") and source.startswith(("repo:", "auxiliary.")):
        return info
    return None


EVIDENCE_TASK = "factonio_evidence"


def resolve_explicit_evidence_model() -> Optional[dict[str, Any]]:
    """The opt-in ``auxiliary.factonio_evidence`` model when explicitly configured, else ``None`` (zero model calls).

    Only the auxiliary slot counts: there is no per-repository override and no worker-profile fallback."""
    try:
        provider, model, _effort = _read_aux_slot(EVIDENCE_TASK)
    except Exception:
        return None
    if not model:
        return None
    return {"phase": "evidence", "provider": provider or None, "model": model, "source": f"auxiliary.{EVIDENCE_TASK}"}


def _resolve_design_effective(configured: str) -> tuple[str, str, Optional[str]]:
    """(effective, reason, claude_bin); probes `claude` only for an explicit ``claude-design``."""
    if configured == "off":
        return "off", "The Design Phase is disabled by design_provider=off.", None
    if configured == "claude-design":
        claude_bin = detect_claude_design_support()["claude_bin"]
        reason = (
            "Claude Code CLI found on PATH."
            if claude_bin
            else "design_provider=claude-design requires the `claude` CLI on PATH."
        )
        return "claude-design", reason, claude_bin
    if configured in LEGACY_DESIGN_PROVIDERS:
        return "hermes", "Legacy design_provider=auto resolves to pure-Hermes prototyping (hermes).", None
    return "hermes", "Configured to use pure-Hermes prototyping.", None


def resolve_design_provider(
    *,
    repo_slug: Optional[str] = None,
    override: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve the effective Design provider and approval policy."""
    settings = load_settings(use_root=True)
    repo = get_repo(repo_slug) if repo_slug else None

    configured = (
        override
        or (repo.get("design_provider") if isinstance(repo, dict) else None)
        or settings.get("design_provider")
        or "hermes"
    )
    configured = str(configured).strip().lower()
    if configured not in DESIGN_PROVIDERS + LEGACY_DESIGN_PROVIDERS:
        raise ValueError(
            f"Unsupported design_provider {configured!r} (expected one of {', '.join(DESIGN_PROVIDERS)})"
        )

    approval = (
        (repo.get("design_approval") if isinstance(repo, dict) else None)
        or settings.get("design_approval")
        or "ask"
    )
    approval = str(approval).strip().lower()
    if approval not in DESIGN_APPROVAL_POLICIES:
        approval = "ask"

    effective, reason, claude_bin = _resolve_design_effective(configured)
    return {
        "configured": configured,
        "effective": effective,
        "approval": approval,
        "claude_available": bool(claude_bin),
        "claude_bin": claude_bin,
        "reason": reason,
    }


def check_cross_model_warning(*, repo_slug: Optional[str] = None) -> Optional[str]:
    """Return a non-blocking warning when Verification is not independent of Implementation.

    Warns on the exact same model (including the same model reached through a multi-vendor
    router such as ``nous`` or ``openrouter``), and on different models from the same
    vendor/model family, since same-family reviewers share blind spots. A single multi-vendor
    router provider (e.g. ``nous``, ``openrouter``, ``vertex``, ``bedrock``) satisfies
    cross-vendor independence when Implementation and Verification pick models from different
    vendor families (e.g. ``anthropic/...`` vs ``openai/...`` or ``google/...``).
    """
    impl = resolve_phase_model("build", repo_slug=repo_slug)
    verify = resolve_phase_model("verify", repo_slug=repo_slug)
    if not impl.get("model") or not verify.get("model"):
        return None
    same_exact = (impl.get("provider") or "", impl["model"]) == (verify.get("provider") or "", verify["model"])
    if same_exact or bare_model_name(str(impl["model"])) == bare_model_name(str(verify["model"])):
        label = model_label(impl) if same_exact else f"{model_label(impl)} vs {model_label(verify)}"
        return (
            f"Verify uses the same model as Build ({label}). "
            "Configure `factonio_verify` in `hermes model` (Auxiliary Models) with a model from a "
            "different vendor family for cross-model independence (multi-vendor routers such as "
            "`nous`, `openrouter`, `vertex`, or `bedrock` can supply both on a single provider)."
        )
    impl_vendor = infer_model_vendor(impl.get("provider"), impl.get("model"))
    verify_vendor = infer_model_vendor(verify.get("provider"), verify.get("model"))
    if impl_vendor and impl_vendor == verify_vendor:
        return (
            f"Verify ({model_label(verify)}) and Build ({model_label(impl)}) use the same "
            f"vendor/model family ({impl_vendor}). Configure `factonio_verify` in `hermes model` (Auxiliary Models) "
            "with a model from a different vendor family for cross-model independence (multi-vendor routers such as "
            "`nous`, `openrouter`, `vertex`, or `bedrock` can supply both on a single provider)."
        )
    return None


def resolve_rigor(*, repo_slug: Optional[str] = None, override: Optional[str] = None) -> str:
    """Resolve the effective verification rigor.

    Precedence: explicit ``override`` -> ``repos.<slug>.default_rigor`` -> plugin
    ``settings.default_rigor`` -> ``"standard"``. An invalid value at any level raises
    ``ValueError`` instead of silently degrading to a weaker rigor.
    """
    explicit = normalize_rigor(override, source="rigor")
    if explicit:
        return explicit
    if repo_slug:
        repo = get_repo(repo_slug)
        if isinstance(repo, dict):
            field = f"repos.{repo.get('slug') or repo_slug}.default_rigor"
            per_repo = normalize_rigor(repo.get("default_rigor"), source=field)
            if per_repo:
                return per_repo
    settings = read_plugin_settings_strict()
    if settings is None:
        raise ValueError("config.yaml is unreadable or invalid: cannot resolve settings.default_rigor (refusing to "
                         "fall back to 'standard')")
    configured = normalize_rigor(settings.get("default_rigor"), source="settings.default_rigor")
    return configured or "standard"


def resolve_default_publish_policy() -> str:
    """Global ``settings.default_publish_policy`` from the root config.yaml, or ``"ask"`` when absent.

    Reads the raw plugin settings because ``load_settings`` drops ``None`` values: an explicit
    ``default_publish_policy: null`` (or ``""``) must fail closed, not fall back to the default.
    """
    raw = _read_plugin_settings_from_file(get_root_hermes_home_path() / "config.yaml")
    if "default_publish_policy" in raw:
        return strict_publish_policy(raw["default_publish_policy"], source="settings.default_publish_policy")
    return str(DEFAULT_SETTINGS["default_publish_policy"])


def resolve_publish_policy(
    *,
    repo_slug: Optional[str] = None,
    repo: Optional[Mapping[str, Any]] = None,
    override: Optional[str] = None,
) -> str:
    """Resolve whether Factonio may push branches and open PRs on its own (``"auto"``) or must stop
    at a verified local branch and wait for an explicit publish (``"ask"``).

    Precedence: explicit ``override`` -> ``repo["publish_policy"]`` (``repo`` or the entry
    registered as ``repo_slug``) -> plugin ``settings.default_publish_policy`` -> ``"ask"``. Only
    entries that omit the ``publish_policy`` key (legacy records) inherit the global default; a
    present-but-invalid value at any level (including ``null`` and ``""``) raises ``ValueError``
    rather than silently falling back to publishing. ``override=None`` means "not given". A
    ``local_only`` (or ``local/<name>``) repository is always ``"ask"``: an ``"auto"`` override on it raises ``ValueError``.
    """
    entry: Any = repo
    if entry is None and repo_slug:
        entry = get_repo(repo_slug)
    if is_local_only_entry(entry):
        if override is not None and strict_publish_policy(override, source="publish_policy") == "auto":
            raise ValueError("publish_policy 'auto' is not allowed on a local-only repository (no remote to publish to)")
        return "ask"
    if override is not None:
        return strict_publish_policy(override, source="publish_policy")
    if isinstance(entry, Mapping) and "publish_policy" in entry:
        field = f"repos.{entry.get('slug') or repo_slug or '?'}.publish_policy"
        return strict_publish_policy(entry["publish_policy"], source=field)
    return resolve_default_publish_policy()


def _ancestor_environs(proc_root: Path = Path("/proc"), max_depth: int = 32) -> list[dict[str, str]]:
    """Thin shell: the initial environments of up to ``max_depth`` ancestor processes, nearest first.

    Unreadable ``environ`` files are skipped; the walk stops at an unreadable ``stat``, ``ppid`` 0 or a cycle.
    Non-Linux hosts have no ``/proc`` and yield ``[]``.
    """
    environs: list[dict[str, str]] = []
    pid, seen = os.getpid(), set[int]()
    for _ in range(max_depth):
        ppid = proc_ppid(proc_root, pid)
        if ppid is None or ppid <= 0 or ppid in seen:
            break
        seen.add(ppid)
        try:
            environs.append(parse_environ((proc_root / str(ppid) / "environ").read_bytes()))
        except OSError:
            pass
        pid = ppid
    return environs


def in_worker_context(ctx: Any = None) -> bool:
    """Owner-only gates: `is_worker_profile`, a worker-marked current env, or a worker-marked ancestor process.

    The ancestry probe catches a worker that strips its own env and redirects ``HERMES_HOME`` before calling an
    owner-only command; role and tool selection keep the cheaper `is_worker_profile`.
    """
    return (is_worker_profile(ctx) or environ_marks_worker(os.environ)
            or any(environ_marks_worker(env) for env in _ancestor_environs()))


def resolve_default_merge_policy() -> str:
    """Global ``settings.default_merge_policy`` from the root config.yaml, failing closed to ``"ask"``.

    ``"auto"`` only when a readable config explicitly says ``"auto"``; an absent key, a corrupt or unreadable
    file, or any other value is ``"ask"``.
    """
    try:
        raw = read_plugin_settings_strict()
    except Exception:
        return "ask"
    return merge_policy_or_ask(raw.get("default_merge_policy")) if isinstance(raw, dict) else "ask"


def resolve_merge_policy(
    *,
    repo_slug: Optional[str] = None,
    repo: Optional[Mapping[str, Any]] = None,
    override: Optional[str] = None,
) -> str:
    """Effective Merge Gate policy, failing closed to ``"ask"``.

    Precedence: ``override`` (when given) -> ``repo["merge_policy"]`` (``repo`` or the entry registered as
    ``repo_slug``) -> ``resolve_default_merge_policy()`` for legacy entries without the key. No repository,
    an unregistered ``repo_slug``, a store error, or any value other than an explicit ``"auto"`` is ``"ask"``.
    """
    if override is not None:
        return merge_policy_or_ask(override)
    try:
        entry: Any = repo if repo is not None else (get_repo(repo_slug) if repo_slug else None)
    except Exception:
        return "ask"
    if not isinstance(entry, Mapping):
        return "ask"
    if "merge_policy" in entry:
        return merge_policy_or_ask(entry["merge_policy"])
    return resolve_default_merge_policy()


def resolve_default_gate_verify_on_ci() -> str:
    """Global ``settings.default_gate_verify_on_ci`` from the root config.yaml (read-only), fail closed.

    An absent file or omitted key yields ``"auto"``; a corrupt or unreadable config, or an explicit ``null``,
    ``""`` or unknown value, raises ``ValueError`` rather than silently weakening the CI pre-gate.
    """
    raw = read_plugin_settings_strict()
    if raw is None:
        raise ValueError("settings.default_gate_verify_on_ci: root config.yaml is unreadable or malformed")
    if "default_gate_verify_on_ci" in raw:
        return strict_gate_verify_on_ci(raw["default_gate_verify_on_ci"], source="settings.default_gate_verify_on_ci")
    return str(DEFAULT_SETTINGS["default_gate_verify_on_ci"])


def resolve_gate_verify_on_ci(
    *,
    repo_slug: Optional[str] = None,
    repo: Optional[Mapping[str, Any]] = None,
    override: Optional[str] = None,
) -> str:
    """Resolve the remote CI pre-gate policy applied before AI Verification.

    Precedence: explicit ``override`` -> ``repo["gate_verify_on_ci"]`` (``repo`` or the entry registered as
    ``repo_slug``) -> `resolve_default_gate_verify_on_ci`. Only an entry that omits the key inherits; a
    persisted ``null``, ``""`` or unknown value raises ``ValueError``. ``override=None`` means "not given".
    """
    if override is not None:
        return strict_gate_verify_on_ci(override, source="gate_verify_on_ci")
    entry: Any = repo
    if entry is None and repo_slug:
        entry = get_repo(repo_slug)
    if isinstance(entry, Mapping) and "gate_verify_on_ci" in entry:
        field = f"repos.{entry.get('slug') or repo_slug or '?'}.gate_verify_on_ci"
        return strict_gate_verify_on_ci(entry["gate_verify_on_ci"], source=field)
    return resolve_default_gate_verify_on_ci()


def resolve_default_overlap_rebase_policy() -> str:
    """Global ``settings.default_overlap_rebase_policy`` from the root config.yaml (read-only), fail closed.

    An absent file or omitted key yields ``"strict"``; a corrupt or unreadable config, or an explicit ``null``,
    ``""`` or unknown value, raises ``ValueError`` rather than silently waiving trunk-overlap rebases.
    """
    raw = read_plugin_settings_strict()
    if raw is None:
        raise ValueError("settings.default_overlap_rebase_policy: root config.yaml is unreadable or malformed")
    if "default_overlap_rebase_policy" in raw:
        return strict_overlap_rebase_policy(
            raw["default_overlap_rebase_policy"], source="settings.default_overlap_rebase_policy"
        )
    return str(DEFAULT_SETTINGS["default_overlap_rebase_policy"])


def resolve_host_resources() -> dict[str, tuple[str, ...]]:
    """Owner-set ``settings.resources`` from the root config.yaml (read-only): ``{name: slot labels}``, ``{}`` when
    absent. A corrupt or unreadable config or an invalid value raises ``ValueError``; a Repository never sets this."""
    raw = read_plugin_settings_strict()
    if raw is None:
        raise ValueError("settings.resources: root config.yaml is unreadable or malformed")
    return validate_host_resources(raw.get("resources"))


def save_host_resources(raw: Any) -> dict[str, tuple[str, ...]]:
    """Validate the owner's ``settings.resources`` (`validate_host_resources`) and persist its compact form; an invalid
    value raises ``ValueError`` and writes nothing. Returns ``{name: slot labels}``."""
    return save_resource_settings({"resources": raw})


def save_resource_settings(updates: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """Persist ``resources`` (as `save_host_resources`) and/or ``tab`` (``settings.resources_tab``, whether the Desktop
    shows the Resources tab: a bool) in one write. Anything invalid raises ``ValueError`` and writes nothing. Returns
    ``{name: slot labels}`` of the saved ``resources`` (``{}`` when only ``tab`` is given)."""
    write: dict[str, Any] = {}
    resources: dict[str, tuple[str, ...]] = {}
    if "resources" in updates:
        resources = validate_host_resources(updates["resources"])
        write["resources"] = compact_host_resources(resources)
    if "tab" in updates:
        if not isinstance(updates["tab"], bool):
            raise ValueError(f"settings.resources_tab must be true or false; got {updates['tab']!r}")
        write["resources_tab"] = updates["tab"]
    save_settings(write)
    return resources


def resolve_overlap_rebase_policy(
    *,
    repo_slug: Optional[str] = None,
    repo: Optional[Mapping[str, Any]] = None,
    override: Optional[str] = None,
) -> str:
    """Resolve the Merge Gate trunk-overlap policy (``"strict"`` or ``"conflicts_only"``).

    Precedence: explicit ``override`` -> ``repo["overlap_rebase_policy"]`` (``repo`` or the entry registered as
    ``repo_slug``) -> `resolve_default_overlap_rebase_policy`. Only an entry that omits the key inherits; a
    persisted ``null``, ``""`` or unknown value raises ``ValueError``. ``override=None`` means "not given".
    """
    if override is not None:
        return strict_overlap_rebase_policy(override, source="overlap_rebase_policy")
    entry: Any = repo
    if entry is None and repo_slug:
        entry = get_repo(repo_slug)
    if isinstance(entry, Mapping) and "overlap_rebase_policy" in entry:
        field = f"repos.{entry.get('slug') or repo_slug or '?'}.overlap_rebase_policy"
        return strict_overlap_rebase_policy(entry["overlap_rebase_policy"], source=field)
    return resolve_default_overlap_rebase_policy()


def resolve_default_merge_method() -> str:
    """Global ``settings.default_merge_method`` from the root config.yaml (read-only), fail closed.

    An absent file or omitted key yields ``"squash"``; a corrupt or unreadable config, or an explicit ``null``,
    ``""`` or unknown value, raises ``ValueError`` rather than guessing a merge strategy.
    """
    raw = read_plugin_settings_strict()
    if raw is None:
        raise ValueError("settings.default_merge_method: root config.yaml is unreadable or malformed")
    if "default_merge_method" in raw:
        return strict_merge_method(raw["default_merge_method"], source="settings.default_merge_method")
    return str(DEFAULT_SETTINGS["default_merge_method"])


def resolve_merge_method(
    *,
    repo_slug: Optional[str] = None,
    repo: Optional[Mapping[str, Any]] = None,
    override: Any = None,
) -> str:
    """Resolve the ``gh pr merge`` strategy (``"squash"``, ``"merge"`` or ``"rebase"``).

    Precedence: explicit ``override`` -> ``repo["merge_method"]`` (``repo`` or the entry registered as
    ``repo_slug``) -> `resolve_default_merge_method` -> ``"squash"``. Only an entry that omits the key inherits;
    a persisted ``null``, ``""`` or unknown value raises ``ValueError``. ``override=None`` means "not given".
    """
    if override is not None:
        return strict_merge_method(override, source="method")
    entry: Any = repo
    if entry is None and repo_slug:
        entry = get_repo(repo_slug)
    if isinstance(entry, Mapping) and "merge_method" in entry:
        field = f"repos.{entry.get('slug') or repo_slug or '?'}.merge_method"
        return strict_merge_method(entry["merge_method"], source=field)
    return resolve_default_merge_method()


def resolve_land_method(
    *,
    forge: str,
    repo_slug: Optional[str] = None,
    repo: Optional[Mapping[str, Any]] = None,
    override: Any = None,
) -> str:
    """Resolve a ``land_change`` method: `resolve_merge_method`, except that a ``local`` forge also accepts an
    explicit ``override`` of ``"fast-forward"`` (``git merge --ff-only``). Remote forges keep only
    ``MERGE_METHODS``, so ``"fast-forward"`` raises ``ValueError`` there.

    shortcut: a persisted ``merge_method`` stays one of ``MERGE_METHODS``; allow ``"fast-forward"`` there only when
    per-repo local landing defaults are requested."""
    if forge == "local" and isinstance(override, str) and override.strip().lower() == "fast-forward":
        return "fast-forward"
    return resolve_merge_method(repo_slug=repo_slug, repo=repo, override=override)


_normalize_panel_entry = normalize_panel_entry


def resolve_verify_panel(
    *,
    repo_slug: Optional[str] = None,
    override: Optional[list[Any]] = None,
) -> dict[str, Any]:
    """Resolve and validate the high-rigor verification panel.

    Precedence (first non-empty wins): explicit ``override`` -> ``repos.<slug>.models.verify_panel``
    -> ``auxiliary.factonio_verify_panel`` -> plugin ``settings.verify_panel``.
    """
    explicit = coerce_panel_list(override)
    if explicit:
        return validate_verify_panel(explicit, source="override")
    if repo_slug:
        repo = get_repo(repo_slug)
        models_map = repo.get("models") if isinstance(repo, dict) else None
        if isinstance(models_map, Mapping):
            per_repo = coerce_panel_list(models_map.get("verify_panel"))
            if per_repo:
                slug = str((repo or {}).get("slug") or repo_slug)
                return validate_verify_panel(per_repo, source=f"repo:{slug}.models.verify_panel")
    aux = read_aux_panel()
    if aux:
        return validate_verify_panel(aux, source=f"auxiliary.{VERIFY_PANEL_AUX_KEY}")
    configured = coerce_panel_list(load_settings(use_root=True).get("verify_panel"))
    return validate_verify_panel(configured or [], source="settings.verify_panel" if configured else "unset")
