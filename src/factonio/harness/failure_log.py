"""Private Mechanical Verification failure logs: the complete streams of every failed hook of one run.

`collect_hook_runs` opens a per-run collector; the runtime records each hook invocation into it (`hook_capture`
around the actual command, then `record_hook_run`), also from parallel hook threads that inherit the caller's
context. Nothing here reaches a public result, progress callback or exception. `failure_log_fields` publishes one
owner-only UTF-8 JSON file per run as ``<root HERMES_HOME>/plugin-data/factonio/mv-failures/<ref>.json`` (directory
``0700``, file ``0600``, never overwritten) and keeps the newest `MAX_FAILURE_LOGS`; the receipt carries only the
opaque ``ref`` or `FAILURE_LOG_UNAVAILABLE`.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import secrets
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ContextManager, Iterator, Mapping, Optional, Sequence

from ..config.config import PLUGIN_ID, get_root_hermes_home_path
from ..foundation.git_cli import capture_full_streams
from ..foundation.vocabulary import FAILURE_LOG_UNAVAILABLE

FAILURE_LOG_DIR = "mv-failures"
FAILURE_LOG_SCHEMA_VERSION = 1
MAX_FAILURE_LOGS = 20
_LOG_NAME = re.compile(r"[0-9a-f]{32}\.json")
_PARTIAL_NAME = re.compile(r"\.[0-9a-f]{32}\.json\.tmp")
_LOCK_NAME = ".lock"
_DIR_OPEN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class HookRuns:
    """One run's private hook records, by hook name (thread-safe: parallel hooks record concurrently)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.hooks: dict[str, dict[str, Any]] = {}

    def add(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.hooks[record["name"]] = record


_RUNS: contextvars.ContextVar[Optional[HookRuns]] = contextvars.ContextVar("factonio_hook_runs", default=None)


@contextlib.contextmanager
def collect_hook_runs() -> Iterator[HookRuns]:
    """Collect every hook invocation run in this context (and contexts copied from it) while open."""
    runs = HookRuns()
    token = _RUNS.set(runs)
    try:
        yield runs
    finally:
        _RUNS.reset(token)


def hook_capture() -> ContextManager[list[tuple[str, str]]]:
    """`capture_full_streams` while a collector is open, else an inert empty list (nothing kept)."""
    if _RUNS.get() is None:
        return contextlib.nullcontext([])
    return capture_full_streams()


def hook_attempt(res: Mapping[str, Any], report: Optional[Mapping[str, Any]],
                 invocations: Sequence[Sequence[tuple[str, str]]]) -> dict[str, Any]:
    """One attempt of a hook: whether its command actually ran (``invocations``: the `hook_capture` list of each
    command run, empty when the attempt was refused before its command), whether it passed (the command, and
    ``report`` when gated), its actual exit code (``None`` without one), timeout flag and the complete stdout / stderr
    of its last captured command (``None`` when it ran but nothing was captured)."""
    captured = invocations[-1] if invocations else ()
    out, err = captured[-1] if captured else (None, None)
    code = res.get("exit_code")
    return {"ran": bool(invocations), "ok": res.get("ok") is True and (report is None or report.get("ok") is True),
            "exit_code": code if type(code) is int else None, "timed_out": res.get("timed_out") is True,
            "stdout": out, "stderr": err}


def record_hook_run(hook: Mapping[str, Any], attempts: Sequence[dict[str, Any]]) -> None:
    """Record one finished hook and every `hook_attempt` of it in the open collector, if any."""
    runs = _RUNS.get()
    if runs is not None:
        runs.add({"name": str(hook["name"]), "optional": hook.get("optional") is True, "command": hook.get("command"),
                  "attempts": list(attempts)})


_LOGGED_KEYS = ("exit_code", "timed_out", "stdout", "stderr")


def _logged(attempt: Mapping[str, Any]) -> dict[str, Any]:
    return {key: attempt[key] for key in _LOGGED_KEYS}


def _failing_names(chk: Mapping[str, Any]) -> list[str]:
    results = (chk.get("hook_results") or {}).get("results") or []
    return [str(r["name"]) for r in results if isinstance(r, dict) and r.get("ok") is not True and r.get("name")]


def _diagnostic_attempt(attempts: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """The attempt evidencing a failed hook: its last attempt that ran and failed, else its last attempt when every
    attempt ran (a hook failed only by the diverging outcomes of its flaky attempts); ``None`` when no command ran
    and failed (refused before it: cache configuration, host lock or a preexisting report)."""
    failing = [a for a in attempts if a["ran"] and a["ok"] is not True]
    if failing:
        return failing[-1]
    return attempts[-1] if attempts and all(a["ran"] for a in attempts) else None


def failed_hook_runs(runs: HookRuns, chk: Mapping[str, Any]) -> Optional[list[dict[str, Any]]]:
    """The private records ``{name, optional, command, attempts, diagnostic}`` of every hook `check_harness`
    reports failed (required or optional) whose command actually ran and failed (`_diagnostic_attempt`), in result
    order, ``attempts`` holding only the attempts that ran; ``None`` when an attempt ran without its output captured
    (or the hook never reached the collector). Passing and never-run hooks contribute nothing."""
    failed = []
    for name in _failing_names(chk):
        record = runs.hooks.get(name)
        if record is None or any(a["ran"] and a["stdout"] is None for a in record["attempts"]):
            return None
        diagnostic = _diagnostic_attempt(record["attempts"])
        if diagnostic is not None:
            failed.append({**record, "attempts": [_logged(a) for a in record["attempts"] if a["ran"]],
                           "diagnostic": _logged(diagnostic)})
    return failed


def with_full_streams(chk: dict[str, Any], failed: Optional[Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """``chk`` with each failed hook result's ``stdout`` / ``stderr`` replaced by the complete streams of its
    diagnostic attempt (`failed_hook_runs`), so the excerpt is selected from what actually failed, in full, rather
    than from a tail or a later passing attempt (private: for selection only)."""
    full = {r["name"]: r["diagnostic"] for r in failed or ()}
    if not full:
        return chk
    hooks = chk.get("hook_results") or {}
    results = [{**r, "stdout": full[r["name"]]["stdout"], "stderr": full[r["name"]]["stderr"]}
               if isinstance(r, dict) and r.get("name") in full else r for r in hooks.get("results") or []]
    return {**chk, "hook_results": {**hooks, "results": results}}


def failure_log_dir() -> Path:
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / FAILURE_LOG_DIR


def _owned_dir_fd(parent: Optional[int], name: str | Path, forbidden_bits: int) -> int:
    """``name`` opened ``O_DIRECTORY | O_NOFOLLOW``; `OSError` unless a real directory owned by us, with owner
    ``rwx`` and none of ``forbidden_bits``."""
    fd = os.open(name, _DIR_OPEN, dir_fd=parent)
    st = os.fstat(fd)
    if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and st.st_mode & 0o700 == 0o700 \
            and not st.st_mode & forbidden_bits:
        return fd
    os.close(fd)
    raise PermissionError("unusable private failure log directory")


def _open_store() -> int:
    """The verified ``mv-failures/`` directory fd (created ``0700``); ``plugin-data/factonio/`` must have no
    group/other write bits and ``mv-failures/`` no group/other bits at all. Never falls back elsewhere."""
    store = failure_log_dir()
    os.makedirs(store.parent.parent, mode=0o700, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(store.parent, 0o700)
    parent = _owned_dir_fd(None, store.parent, 0o022)
    try:
        with contextlib.suppress(FileExistsError):
            os.mkdir(FAILURE_LOG_DIR, 0o700, dir_fd=parent)
        return _owned_dir_fd(parent, FAILURE_LOG_DIR, 0o077)
    finally:
        os.close(parent)


@contextlib.contextmanager
def _store_lock(store: int) -> Iterator[None]:
    """Hold the exclusive ``flock`` that serializes publication and pruning across writers."""
    import fcntl

    fd = os.open(_LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=store)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise PermissionError("unusable private failure log lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _owned_files(store: int, pattern: re.Pattern[str]) -> list[tuple[int, str]]:
    """``(mtime_ns, name)`` of every regular file of ours (never a symlink) in ``store`` whose name is ``pattern``."""
    out = []
    for name in os.listdir(store):
        if not pattern.fullmatch(name):
            continue
        with contextlib.suppress(OSError):
            st = os.stat(name, dir_fd=store, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                out.append((st.st_mtime_ns, name))
    return sorted(out)


def _write_new(store: int, ref: str, data: bytes) -> None:
    """Publish ``<ref>.json`` atomically (a private ``0600`` partial file, synced, then hard-linked into place, which
    never replaces an existing file); the partial file never outlives this call."""
    partial = f".{ref}.json.tmp"
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=store)
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(partial, f"{ref}.json", src_dir_fd=store, dst_dir_fd=store, follow_symlinks=False)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(partial, dir_fd=store)


def _prune(store: int, keep: int, current: str) -> None:
    """Remove the oldest of our log files beyond the newest ``keep`` (``current`` always kept); best effort."""
    older = [name for _, name in _owned_files(store, _LOG_NAME) if name != current]
    for name in older[:max(0, len(older) - (keep - 1))]:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=store)


def _payload(ref: str, head_sha: str, failed: Sequence[Mapping[str, Any]]) -> bytes:
    hooks = [{"name": r["name"], "optional": r["optional"], "command": r["command"], **r["diagnostic"],
              **({"attempts": r["attempts"]} if len(r["attempts"]) > 1 else {})} for r in failed]
    doc = {"schema_version": FAILURE_LOG_SCHEMA_VERSION, "failure_log_ref": ref, "head_sha": head_sha,
           "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "hooks": hooks}
    # A lone surrogate (e.g. from a manifest command) becomes its `\udXXX` JSON escape, so the file stays UTF-8.
    return json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8", "backslashreplace")


def publish_failure_log(head_sha: str, failed: Sequence[Mapping[str, Any]]) -> str:
    """The new log's opaque reference once written, else `FAILURE_LOG_UNAVAILABLE` (never a path or exception)."""
    ref = secrets.token_hex(16)
    try:
        data = _payload(ref, head_sha, failed)
        store = _open_store()
    except (OSError, ValueError, TypeError):
        return FAILURE_LOG_UNAVAILABLE
    try:
        with _store_lock(store):
            for _, name in _owned_files(store, _PARTIAL_NAME):  # a crashed writer's leftovers
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=store)
            _write_new(store, ref, data)
            _prune(store, MAX_FAILURE_LOGS, f"{ref}.json")
    except (OSError, ImportError):
        return FAILURE_LOG_UNAVAILABLE
    finally:
        os.close(store)
    return ref


def failure_log_fields(head_sha: str, failed: Optional[Sequence[Mapping[str, Any]]]) -> dict[str, str]:
    """``{}`` when no hook ran and failed, else ``{"failure_log_ref": ...}``: the published log's reference, or
    `FAILURE_LOG_UNAVAILABLE` when a failure was not captured (``failed`` is ``None``) or could not be stored."""
    if failed is None:
        return {"failure_log_ref": FAILURE_LOG_UNAVAILABLE}
    return {"failure_log_ref": publish_failure_log(head_sha, failed)} if failed else {}
