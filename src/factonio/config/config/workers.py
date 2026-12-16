"""Worker-context detection: profile names, worker env markers and process ancestry."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping, Optional

from ...foundation.store_kanban import get_hermes_home_path, get_root_hermes_home_path
from ...foundation.vocabulary import WORKER_PROFILE


def ctx_profile_name(ctx: Any) -> Optional[str]:
    """``ctx.profile_name``: a ``@property`` string on Hermes's ``PluginContext``, a method on older / mock contexts."""
    try:
        value = getattr(ctx, "profile_name", None)
        value = value() if callable(value) else value
    except Exception:
        return None
    return value.strip() if isinstance(value, str) else None


def _current_profile_name() -> Optional[str]:
    try:
        from hermes_cli.profiles import current_profile_name

        name = current_profile_name("")
    except Exception:
        return None
    return name.strip() if isinstance(name, str) else None


def _home_is_worker_profile() -> bool:
    try:
        home = get_hermes_home_path().resolve()
        return home == (get_root_hermes_home_path() / "profiles" / WORKER_PROFILE).resolve()
    except Exception:
        return False


def is_worker_profile(ctx: Any = None) -> bool:
    """``True`` inside the dedicated ``factonio`` worker profile or any Kanban worker run.

    Any one signal suffices: a non-empty ``HERMES_KANBAN_TASK``, ``ctx.profile_name``, ``HERMES_PROFILE``,
    Hermes's ``current_profile_name``, or an active ``HERMES_HOME`` of ``<root>/profiles/factonio``.
    """
    if (os.environ.get("HERMES_KANBAN_TASK") or "").strip():
        return True
    names = (ctx_profile_name(ctx), (os.environ.get("HERMES_PROFILE") or "").strip(), _current_profile_name())
    return WORKER_PROFILE in names or _home_is_worker_profile()


WORKER_ENV_MARKERS = ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE")


def _env_text(env: Mapping[str, str], key: str) -> str:
    value = env.get(key)
    return value.strip() if isinstance(value, str) else ""


def environ_marks_worker(env: Mapping[str, str]) -> bool:
    """Pure: ``env`` carries a Kanban worker marker, ``HERMES_PROFILE=factonio`` or a ``.../profiles/factonio`` home."""
    if any(_env_text(env, key) for key in WORKER_ENV_MARKERS) or _env_text(env, "HERMES_PROFILE") == WORKER_PROFILE:
        return True
    home = _env_text(env, "HERMES_HOME")
    return bool(home) and Path(os.path.normpath(home)).parts[-2:] == ("profiles", WORKER_PROFILE)


def parse_environ(raw: bytes) -> dict[str, str]:
    pairs = (entry.partition(b"=") for entry in raw.split(b"\0") if entry)
    return {os.fsdecode(k): os.fsdecode(v) for k, sep, v in pairs if sep}


def proc_ppid(proc_root: Path, pid: int) -> Optional[int]:
    """``ppid`` field of ``<proc_root>/<pid>/stat`` (after the parenthesised ``comm``); ``None`` when unreadable."""
    try:
        fields = (proc_root / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
        return int(fields[1])
    except (OSError, IndexError, ValueError):
        return None
