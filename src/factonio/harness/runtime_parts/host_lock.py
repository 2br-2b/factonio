"""The host-wide hook lock: an ``exclusive`` hook runs alone among scheduled hook runs sharing one root
``HERMES_HOME``, while other hooks share the host with each other.

A reader/writer `fcntl.flock` on ``hooks.lock`` with a ``hooks.turnstile`` taken first in both modes, so a waiting
exclusive hook holds off hooks that arrive after it (writer preference, no timer). `flock` (not POSIX record locks)
conflicts between two open file descriptions inside one process, so two concurrent runs in one process serialize too.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from ...foundation.store_kanban import get_root_hermes_home_path


HOST_LOCK_ENV = "FACTONIO_HOST_HOOK_LOCK"


LOCK_UNAVAILABLE_PREFIX = "hook did not run: host hook lock unavailable: "


class HostLockUnavailable(Exception):
    """The host hook lock could not be opened or locked (the hook must not run); ``host``: the attempt's facts."""

    host: dict[str, Any] = {}


def host_lock_dir() -> Path:
    """``<root HERMES_HOME>/plugin-data/factonio/host-locks``: outside ``work/``, so no sweep ever unlinks a held lock."""
    return get_root_hermes_home_path() / "plugin-data" / "factonio" / "host-locks"


def _open_lock_file(path: Path) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def _load_1m() -> Optional[float]:
    try:
        return os.getloadavg()[0]
    except OSError:  # the platform has no load average
        return None


def _acquire(directory: Path, exclusive: bool) -> int:
    """The descriptor of ``hooks.lock`` held shared or exclusive; ``HostLockUnavailable`` on any `OSError`."""
    lock_fd: Optional[int] = None
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_fd = _open_lock_file(directory / "hooks.lock")
        turnstile = _open_lock_file(directory / "hooks.turnstile")
        try:
            fcntl.flock(turnstile, fcntl.LOCK_EX)
            fcntl.flock(lock_fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        finally:
            os.close(turnstile)  # closing the last descriptor releases the turnstile
        return lock_fd
    except OSError as exc:
        if lock_fd is not None:
            os.close(lock_fd)
        raise HostLockUnavailable(f"{type(exc).__name__}: {exc.strerror or exc}") from exc


def held_lock_env(directory: Optional[Path] = None) -> dict[str, str]:
    """The variable a hook's command inherits while its run holds the host lock: the lock file's realpath."""
    return {HOST_LOCK_ENV: os.path.realpath((directory or host_lock_dir()) / "hooks.lock")}


def _facts(lock: str, waited: float) -> dict[str, Any]:
    return {"lock": lock, "lock_wait_s": round(max(0.0, time.monotonic() - waited), 3), "started_at": time.time(),
            "load_1m": [_load_1m()], "cpus": os.cpu_count()}


def _close(facts: dict[str, Any]) -> dict[str, Any]:
    facts["ended_at"] = time.time()
    facts["load_1m"].append(_load_1m())
    return facts


def requires_host_lock(key: Any, manifest: Any, hooks: list[dict[str, Any]]) -> bool:
    """Only the host can opt a registered Repository out, never a checkout name or remote.

    Mechanical carries the approval key into throwaway checkouts. Even a filtered-out exclusive
    hook keeps the whole Repository scheduled; explicit hook overrides cannot bypass this either.
    """
    if not isinstance(key, str) or not key.startswith("repo:") or not key[5:]:
        return True
    policy = host_lock_dir().parent / "unscheduled-hooks"
    try:
        if policy.is_symlink() or not policy.is_file() or key not in policy.read_text(encoding="utf-8").splitlines():
            return True
    except (OSError, UnicodeError):
        return True
    declared = manifest.get("hooks") if isinstance(manifest, dict) else None
    return not isinstance(declared, list) or any(
        not isinstance(h, dict) or h.get("exclusive", False) is not False for h in (*declared, *hooks))


@contextlib.contextmanager
def unscheduled_hook() -> Iterator[dict[str, Any]]:
    """Record host measurements without touching the scheduler or claiming a lock."""
    facts = _facts("none", time.monotonic())
    facts["lock_wait_s"] = 0.0
    try:
        yield facts
    finally:
        _close(facts)


@contextlib.contextmanager
def host_hook_lock(exclusive: bool) -> Iterator[dict[str, Any]]:
    """Hold the host hook lock (exclusive or shared) for the body; yields the hook's ``host`` facts: ``lock``
    (``exclusive`` / ``shared`` / ``inherited``), ``lock_wait_s``, ``started_at`` / ``ended_at`` (epoch seconds
    bracketing the hold; ``ended_at`` set on release), ``load_1m`` ``[at start, at end]`` and ``cpus``.

    A run nested in a hook that already holds this same lock (`HOST_LOCK_ENV` names its realpath) never waits on it
    again and reports ``inherited``. `HostLockUnavailable` (nothing yielded; its ``host`` holds the facts of the
    failed attempt) when the lock cannot be opened or locked.
    """
    directory = host_lock_dir()
    inherited = os.environ.get(HOST_LOCK_ENV) == held_lock_env(directory)[HOST_LOCK_ENV]
    mode = "inherited" if inherited else "exclusive" if exclusive else "shared"
    waited = time.monotonic()
    try:
        lock_fd = None if inherited else _acquire(directory, exclusive)
    except HostLockUnavailable as exc:
        exc.host = _close(_facts(mode, waited))
        raise
    facts = _facts(mode, waited)
    try:
        yield facts
    finally:
        _close(facts)
        if lock_fd is not None:
            os.close(lock_fd)
