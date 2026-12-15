"""Plugin settings defaults, run-data paths, heartbeat thresholds and settings / repos.json file helpers."""

from __future__ import annotations

import contextlib
import copy
import os
import stat
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping, Optional

from ...foundation.store_kanban import get_root_hermes_home_path
from ...foundation.validators import safe_workstream_dirname
from ...foundation.vocabulary import PLUGIN_ID


AUX_TASK_SPECS: tuple[dict[str, str], ...] = (
    {
        "key": "factonio_define",
        "phase": "define",
        "display_name": "Factonio: Define",
        "description": "Repository exploration, Specification, Acceptance Contract and Unit DAG authoring, bug root-cause diagnosis, and hidden Holdouts.",
    },
    {
        "key": "factonio_design",
        "phase": "design",
        "display_name": "Factonio: Design",
        "description": "Optional UI/UX Design Phase before Build: supervises interactive Claude Design (/design) or generates pure-Hermes HTML/CSS prototypes.",
    },
    {
        "key": "factonio_build",
        "phase": "build",
        "display_name": "Factonio: Build",
        "description": "Scoped code and tests for one Unit, PR creation, and bounded Retries inside an isolated Worktree.",
    },
    {
        "key": "factonio_verify",
        "phase": "verify",
        "display_name": "Factonio: Verify",
        "description": "Independent Code Check and Behavior Check for each Unit (pick a different model/provider from Build).",
    },
    {
        "key": "factonio_watchdog",
        "phase": "watchdog",
        "display_name": "Factonio: Watchdog",
        "description": "Optional low-cost Watchdog model for ambiguous stall triage when deterministic tick checks flag a stuck Card.",
    },
    {
        "key": "factonio_summary",
        "phase": "summary",
        "display_name": "Factonio: Summary",
        "description": "Optional, off until configured: low-cost model for human-readable Workstream, Unit and Card names and plain-English attention summaries.",
    },
    {
        "key": "factonio_evidence",
        "phase": "evidence",
        "display_name": "Factonio: Evidence",
        "description": "Optional, off until configured: low-cost model that drafts evidence rows for a flagged Ledger decision from its Trail, card and session (read-only; nothing is recorded until you save).",
    },
)

DEFAULT_SETTINGS: dict[str, Any] = {
    "repos_root": "~/dev",
    "max_concurrent_workers": 4,
    "default_merge_policy": "ask",
    "default_merge_method": "squash",
    "default_publish_policy": "ask",
    "default_max_retries": 3,
    "design_provider": "hermes",
    "design_approval": "ask",
    "watchdog_interval_minutes": 5,
    "stale_heartbeat_minutes": 20,
    "initial_progress_minutes": 10,
    "blocked_reminder_minutes": 45,
    "default_rigor": "standard",
    "default_gate_verify_on_ci": "auto",
    "default_overlap_rebase_policy": "strict",
    "verify_panel": [],
    "repos": {},
}

DEFAULT_STALE_HEARTBEAT_MINUTES = 20
# First-tick silent-start check: a freshly started card should show a real side effect quickly.
DEFAULT_INITIAL_PROGRESS_MINUTES = 10

# Per-phase stale thresholds: verification cards are short-lived, design cards legitimately idle longer.
PHASE_STALE_HEARTBEAT_MINUTES: dict[str, int] = {
    "verify-code": 10,
    "verify-behavior": 15,
    "define": 20,
    "build": 25,
    "design": 30,
}
# Historical card phase -> canonical GLOSSARY.md `PHASE_STALE_HEARTBEAT_MINUTES` key.
_STALE_PHASE_ALIASES: dict[str, str] = {"implement": "build", "verify-diff": "verify-code", "verify-blackbox": "verify-behavior"}
_STALE_LEGACY_KEYS: dict[str, str] = {canon: legacy for legacy, canon in _STALE_PHASE_ALIASES.items()}


def _positive_minutes(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if minutes > 0 else None


def resolve_stale_heartbeat_minutes(
    phase: Optional[str],
    *,
    stale_heartbeat_minutes: Optional[int] = None,
    phase_overrides: Optional[Mapping[str, Any]] = None,
) -> int:
    """Return the effective stale threshold (minutes) for a card phase.

    Historical names read as their canonical keys (``implement`` -> ``build``, ``verify-diff`` -> ``verify-code``,
    ``verify-blackbox`` -> ``verify-behavior``).

    - ``phase_overrides[<canonical>]`` then ``phase_overrides[<legacy>]`` (a positive int) wins outright.
    - Otherwise the phase default applies (``DEFAULT_STALE_HEARTBEAT_MINUTES`` for unknown phases).
    - A global ``stale_heartbeat_minutes`` above the default acts as a floor; below the default it
      acts as a cap; ``None`` or exactly the default leaves phase defaults untouched.
    """
    key = str(phase or "").strip().lower()
    key = _STALE_PHASE_ALIASES.get(key, key)
    if isinstance(phase_overrides, Mapping):
        for override_key in (key, _STALE_LEGACY_KEYS.get(key, key)):
            override = _positive_minutes(phase_overrides.get(override_key))
            if override is not None:
                return override

    base = PHASE_STALE_HEARTBEAT_MINUTES.get(key, DEFAULT_STALE_HEARTBEAT_MINUTES)
    configured = _positive_minutes(stale_heartbeat_minutes)
    if configured is None or configured == DEFAULT_STALE_HEARTBEAT_MINUTES:
        return base
    if configured > DEFAULT_STALE_HEARTBEAT_MINUTES:
        return max(base, configured)
    return min(base, configured)


def resolve_initial_progress_minutes(
    phase: Optional[str],
    *,
    initial_progress_minutes: Any = None,
    stale_heartbeat_minutes: Optional[int] = None,
    phase_overrides: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Return the silent-start window (minutes) for a card phase, or ``None`` when disabled.

    An explicit ``initial_progress_minutes <= 0`` opts out. Otherwise the positive value (default
    ``DEFAULT_INITIAL_PROGRESS_MINUTES``) is capped at the phase stale threshold, so the early
    check never fires later than the full ``stale_running`` / ``no_side_effects`` check.
    """
    if initial_progress_minutes is not None and not isinstance(initial_progress_minutes, bool):
        try:
            if int(initial_progress_minutes) <= 0:
                return None
        except (TypeError, ValueError):
            pass
    window = _positive_minutes(initial_progress_minutes) or DEFAULT_INITIAL_PROGRESS_MINUTES
    threshold = resolve_stale_heartbeat_minutes(
        phase, stale_heartbeat_minutes=stale_heartbeat_minutes, phase_overrides=phase_overrides
    )
    return min(window, threshold)


def run_data_dir(workstream: str) -> Path:
    """Durable plugin-owned run directory holding `spec.md` and `holdout/`."""
    path = get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / "runs" / safe_workstream_dirname(workstream)
    path.mkdir(parents=True, exist_ok=True)
    return path


def spec_file_path(workstream: str) -> Path:
    return run_data_dir(workstream) / "spec.md"


def acceptance_file_path(workstream: str) -> Path:
    """Public acceptance contract for Black-Box cards (Goals, Acceptance Criteria, Non-goals, Verification)."""
    return run_data_dir(workstream) / "acceptance.md"


def holdout_dir_path(workstream: str) -> Path:
    path = run_data_dir(workstream) / "holdout"
    path.mkdir(parents=True, exist_ok=True)
    return path


def repro_dir_path(workstream: str) -> Path:
    """Bug-mode failing regression test artifacts (`runs/<workstream>/repro/`); never created eagerly.

    Disjoint from `holdout/`: Implementation and Diff Check may read it, Black-Box Check may not.
    """
    return run_data_dir(workstream) / "repro"


def design_dir_path(workstream: str) -> Path:
    path = run_data_dir(workstream) / "design"
    path.mkdir(parents=True, exist_ok=True)
    return path


def investigation_report_path(workstream: str) -> Path:
    """Output path of a read-only `investigate` workstream's forensic report."""
    return run_data_dir(workstream) / "investigation.md"


_YAML_PARSES: OrderedDict[tuple[str, str], Any] = OrderedDict()
_YAML_PARSES_LOCK = threading.Lock()
_YAML_PARSES_MAX = 8


_SCALARS = (str, int, float, bool, type(None))


class _NotPlainTree(Exception):
    pass


def _copy_tree(value: Any, seen: set[int]) -> Any:
    kind = type(value)
    if kind in _SCALARS:
        return value
    if (kind is not dict and kind is not list) or id(value) in seen:
        raise _NotPlainTree  # a set/date/... node, or an alias (shared or recursive): deepcopy's graph semantics
    seen.add(id(value))
    if kind is list:
        return [_copy_tree(item, seen) for item in value]
    if not all(type(key) in _SCALARS for key in value):
        raise _NotPlainTree
    return {key: _copy_tree(item, seen) for key, item in value.items()}


def _fresh(value: Any) -> Any:
    """``copy.deepcopy(value)`` of a parsed YAML value: a tree of plain dicts, lists and immutable scalars is copied
    directly (no memo walk); anything else (any alias, recursive or shared, or a non-plain node) by `copy.deepcopy`,
    so cycles and sharing are kept exactly as before."""
    try:
        return _copy_tree(value, set())
    except _NotPlainTree:
        return copy.deepcopy(value)


def load_yaml_text(path: Path, text: str) -> Any:
    """``hermes_yaml.safe_load(text)`` of the file ``path`` as a fresh deep copy, parsed once per exact ``(path,
    text)`` (a small LRU): callers still read the file every time, so an edit is a new key and never a stale value,
    while the many reads of one unchanged ``config.yaml`` per sidebar request stop re-parsing it. A parse error is
    never cached."""
    from hermes_yaml import safe_load

    key = (str(path), text)
    with _YAML_PARSES_LOCK:
        if key in _YAML_PARSES:
            _YAML_PARSES.move_to_end(key)
            return _fresh(_YAML_PARSES[key])
    value = safe_load(text)
    with _YAML_PARSES_LOCK:
        _YAML_PARSES[key] = value
        while len(_YAML_PARSES) > _YAML_PARSES_MAX:
            _YAML_PARSES.popitem(last=False)
    return _fresh(value)


def read_plugin_settings_strict(config_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Raw Factonio plugin settings from ``config_path`` (default: root ``config.yaml``), strictly read-only.

    ``{}`` when the file is absent or has no Factonio settings; ``None`` when it is present but
    unreadable, not UTF-8, not valid YAML, or a level on the ``plugins.entries.factonio.settings``
    path is not a mapping, so callers can fail closed instead of silently using defaults.
    """
    path = Path(config_path) if config_path is not None else get_root_hermes_home_path() / "config.yaml"
    if not os.path.lexists(path):
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        node: Any = load_yaml_text(path, text)
    except Exception:  # YAMLError is not public plugin API; safe constructors raise ValueError; no hermes_yaml
        return None
    if node is None:
        return {}
    for key in ("plugins", "entries", PLUGIN_ID, "settings"):
        if not isinstance(node, dict):
            return None
        node = node.get(key)
        if node is None:
            return {}
    return node if isinstance(node, dict) else None


UNSET: Any = object()


def strict_positive_int(value: Any) -> Optional[int]:
    return value if type(value) is int and value >= 1 else None


def repos_store_file() -> Path:
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / "repos.json"


def repos_store_path() -> Path:
    """Location of the ``repos.json`` registry (never created by a read)."""
    return repos_store_file()


def repos_store_lock_path() -> Path:
    return repos_store_file().with_name("repos.json.lock")


def settings_target(config_path: Optional[Path] = None) -> Path:
    """The canonical ``config.yaml`` that ``save_settings`` writes (a symlinked file is written through).

    Always fully resolved so every spelling of one file (relative, ``./`` aliases, symlinked
    parents) maps to one ``settings_lock`` key; otherwise nested holders deadlock on the flock.
    """
    target = Path(config_path) if config_path is not None else get_root_hermes_home_path() / "config.yaml"
    return target.expanduser().resolve()


def _atomic_write_text(target: Path, text: str, *, prefix: str) -> None:
    """Write ``text`` to a fsynced sibling temp file, then ``os.replace`` it onto ``target``.

    An existing target keeps its permission bits; the temp file is removed on any failure.
    """
    try:
        mode: Optional[int] = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, prefix=prefix, suffix=".tmp", delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def write_settings(target: Path, remaining: Mapping[str, Any]) -> None:
    from hermes_yaml import safe_dump, safe_load

    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if target.is_file():
        loaded = safe_load(target.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded

    plugins = data.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        plugins = {}
        data["plugins"] = plugins
    entries = plugins.setdefault("entries", {})
    if not isinstance(entries, dict):
        entries = {}
        plugins["entries"] = entries
    entry = entries.setdefault(PLUGIN_ID, {})
    if not isinstance(entry, dict):
        entry = {}
        entries[PLUGIN_ID] = entry
    settings = entry.setdefault("settings", {})
    if not isinstance(settings, dict):
        settings = {}
        entry["settings"] = settings

    for key, value in remaining.items():
        settings[key] = copy.deepcopy(value)

    _atomic_write_text(target, safe_dump(data, sort_keys=False), prefix=".config.")


def registered_entry(repos: Mapping[str, Any], needle: str) -> Optional[dict[str, Any]]:
    if needle in repos:
        entry = dict(repos[needle])
        entry.setdefault("slug", needle)
        return entry
    for slug, info in repos.items():
        if not isinstance(info, dict):
            continue
        if str(info.get("repo") or "").strip().lower() == needle:
            entry = dict(info)
            entry.setdefault("slug", slug)
            return entry
    return None
