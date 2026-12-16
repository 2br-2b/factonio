"""Harness runtime primitives: read-only git, filesystem walks, discovery, hook execution and tree snapshots.

Patchable seams (`_git_ro`, `_run_command`, `_run_doctor`, `_MAX_LIVE_SCAN`, `run_git`, `shutil`, `subprocess`, ...)
are read from the `harness` package facade at call time (`facade()`), so `mock.patch("factonio.harness.<name>")`
reaches every module of the package.

This module is the facade of `runtime_parts/` (filesystem primitives, harness-file reads, git probes, hook-run
bookkeeping, cache directories, env-runner sessions and setup approval) and re-exports every public name they define.
It keeps the setup, hook and session orchestration that reads the names callers patch on this module (`CACHE_SLOTS`,
`persistent_cache_root`, `setup_state_snapshot`, `_execute_hook`, `changed_files`, `_harness_dir_bad`, ...).
"""

from __future__ import annotations

import contextlib
import fcntl
import json as json
import logging
import os
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterator, Mapping, Optional, Sequence

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11: TOML manifests are skipped
    tomllib = None  # type: ignore[assignment]


from ..foundation.git_cli import (
    SUBPROCESS_ENV_ALLOWLIST as SUBPROCESS_ENV_ALLOWLIST, minimal_subprocess_env as minimal_subprocess_env,
    run_git as run_git, run_git_ro, run_process_captured,
)
from ..foundation.ports import EnvRunnerConfig, EnvRunnerError, EnvSession
from ..foundation.registries import ENV_RUNNER_REGISTRY
from ..config.config import get_root_hermes_home_path, resolve_host_resources
from .approval import HarnessApprovalError, enforce_harness_approval, resolve_approval_key
from .reports import (
    JourneyRun, active_quarantined_tests, check_preexisting_report, gate_report, report_config,
    with_unevaluated_journeys,
)
from .schema import (
    DEFAULT_HOOK_TIMEOUT, DEFAULT_SETUP_TIMEOUT, HARNESS_DIR_NAME, INVARIANT_SKIP_DIRS, MAX_DEPTH, MAX_OUTPUT_CHARS,
    MAX_SCAN_FILES, SKIP_DIRS, VERIFY_MD_NAME, cache_env_subpaths, is_v3_plus_manifest as is_v3_plus_manifest,
    normalize_setup_receipt, normalize_setup_steps as normalize_setup_steps, pruned_path_filter,
    resolve_container_cache_env as resolve_container_cache_env, resolve_dead_globs, validate_ref,
    validate_setup_timeout,
)
from .runtime_parts.fs_primitives import (
    LIVE_STATE_PROBES, NOFOLLOW, PRIVATE_CLONE_GIT_STATE, facade, git_meta_snapshot, hashed_entry, is_real_dir_under,
    line_safe_path, path_exists, path_is_file, snapshot_tree, TreeSnapshot as TreeSnapshot,
    atomic_write as atomic_write, fchmod_nofollow as fchmod_nofollow, is_real_file_under as is_real_file_under,
    lstat_entry as lstat_entry, make_tree_writable as make_tree_writable, path_fingerprint as path_fingerprint,
    raise_walk_error as raise_walk_error, read_confined_file as read_confined_file, remove_path as remove_path,
    restore_entry as restore_entry, restore_tree as restore_tree,
)
from .runtime_parts.harness_files import (
    SETUP_ENV_DEFAULTS, SETUP_MUTATION_ERROR, discover_harness_dir, read_harness_file, read_text, selected_hooks,
    setup_mutation_message, setup_state_changes, tail, UNREADABLE_HARNESS_ERROR as UNREADABLE_HARNESS_ERROR,
    UNREADABLE_MANIFEST_ERROR as UNREADABLE_MANIFEST_ERROR, discovered_probes as discovered_probes,
    harness_dir_bad as harness_dir_bad, harness_paths as harness_paths, load_json as load_json,
    summarize_harness_readonly as summarize_harness_readonly,
)
from .runtime_parts.git_repo import (
    changed_files, dead_globs, git_common_dir, git_dir, is_git_repo_path, location_free_env, resolve_commit,
    resolve_repo, strict_git_probe, verify_unmatched_globs_git, GITHUB_REMOTE_RE as GITHUB_REMOTE_RE,
    STRICT_STAT_CONFIG as STRICT_STAT_CONFIG, audit_base as audit_base, frozen_baseline_base as frozen_baseline_base,
    head_commit as head_commit, origin_full_repo as origin_full_repo, registered_opt_ins as registered_opt_ins,
    verify_md_hook_errors as verify_md_hook_errors,
)
from .runtime_parts.hook_runs import (
    CHANGED_FILES_FILE_NAME, MAX_PARALLEL_HOOKS, PARALLEL_HOOKS_ENV, ProgressCallback, hook_cache_env, hook_env,
    hook_public, journey_env, hook_schedule, resolve_parallel_hooks, run_flake_attempts, serialized_progress,
    summarize_hook_results, CHANGED_FILES_FILE_ENV as CHANGED_FILES_FILE_ENV, HOOK_CACHE_ENV as HOOK_CACHE_ENV,
    HOOK_ENV_VARS as HOOK_ENV_VARS, attempt_outcome as attempt_outcome,
)
from .runtime_parts.cache_env import (
    CACHE_ROOT_WARNING, DepCacheRequest, cache_root_path, effective_cache_env_opt_outs, effective_pack_dep_trees,
    effective_stack_metadata, hold_inuse_lock, owned_dir_chain, owned_private_dir, parallel_unsafe_cache_env_keys,
    resolve_cache_env, revalidate_cache_root, slotted_keys, without_opt_outs, INUSE_LOCK as INUSE_LOCK,
    snapshot_cache_env as snapshot_cache_env,
)
from .runtime_parts.env_sessions import (
    CONTAINER_RUNNER, PREFLIGHT_ERROR, SESSION_FAILED_ERROR, STARTUP_MUTATION_ERROR, active_runtime, cache_env_vars,
    container_cache_dir, is_container_session, owned_session_failure, resolve_runtime_config, runner_preflight_error,
    runtime_runner, session_command, setup_step, CONTAINER_MKDIR_TIMEOUT_S as CONTAINER_MKDIR_TIMEOUT_S,
    HOST_RUNTIME as HOST_RUNTIME, session_cache_env as session_cache_env,
)
from .runtime_parts.resource_slots import ResourceDeadlock, hold_resources, resource_env, resource_status
from .runtime_parts.setup_approval import (
    execution_approval_kwargs, owned_label, owned_worktree, refused_setup, standalone_setup_refusal,
    STANDALONE_SETUP_ERROR as STANDALONE_SETUP_ERROR,
)


logger = logging.getLogger(__name__)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_ro_default(repo_path: Path, args: list[str], *, timeout: int = 30, text: bool = True,
                   input_bytes: Optional[bytes] = None) -> subprocess.CompletedProcess[Any]:
    """Read-only git probe: never refreshes/rewrites the index or takes optional locks; never raises. ``text=False``
    returns raw ``bytes``. Text mode decodes those bytes itself (UTF-8, ``surrogateescape``, so a path round-trips
    through `os.fsencode`) instead of subprocess's universal newlines, which would turn a filename's ``\\r`` or
    ``\\r\\n`` in a ``-z`` listing into ``\\n`` and collapse distinct paths. Inherited `GIT_LOCATION_ENV_VARS`
    (a caller's Git hook environment) are stripped, so the probe always reads ``repo_path``."""
    proc = run_git_ro(args, cwd=repo_path, input_text=input_bytes, timeout=timeout, text=False, capture_errors=True,
                      env=location_free_env())
    if not text:
        return proc
    return facade().subprocess.CompletedProcess(proc.args, proc.returncode,
                                                proc.stdout.decode("utf-8", "surrogateescape"),
                                                proc.stderr.decode("utf-8", "replace"))


def walk_files(
    repo_path: Path, skip_dirs: frozenset[str] = SKIP_DIRS, *, regenerable_dirs: Sequence[str] = (),
) -> tuple[list[str], bool]:
    """Bounded walk (`MAX_SCAN_FILES` / `MAX_DEPTH`) returning POSIX relative paths, pruning vendored / cache dirs
    and ``regenerable_dirs`` (`pruned_path_filter`)."""
    files: list[str] = []
    truncated = False
    pruned = pruned_path_filter(skip_dirs, regenerable_dirs)
    root_depth = len(repo_path.parts)
    for dirpath, dirnames, filenames in os.walk(repo_path):
        here = Path(dirpath)
        depth = len(here.parts) - root_depth
        prefix = "" if depth == 0 else here.relative_to(repo_path).as_posix() + "/"
        eligible = sorted(d for d in dirnames if not pruned(f"{prefix}{d}/") and not d.endswith(".egg-info"))
        if depth >= MAX_DEPTH:
            truncated = truncated or bool(eligible)
            eligible = []
        dirnames[:] = eligible
        for name in sorted(filenames):
            if len(files) >= MAX_SCAN_FILES:
                return files, True
            files.append(f"{prefix}{name}")
    return files, truncated


def list_repo_files(
    repo_path: Path, skip_dirs: frozenset[str] = SKIP_DIRS, *, regenerable_dirs: Sequence[str] = (),
    walk: Callable[..., tuple[list[str], bool]] = walk_files,
) -> tuple[list[str], bool]:
    """Every tracked + untracked (non-ignored) existing file of a Git repository, uncapped (never truncated), outside
    ``skip_dirs`` and ``regenerable_dirs`` (`pruned_path_filter`); a non-git tree, or a failing read-only
    ``git ls-files``, falls back to the bounded ``walk`` (default `walk_files`)."""
    if is_git_repo_path(repo_path):
        proc = facade()._git_ro(repo_path, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], timeout=60)
        if proc.returncode == 0:
            pruned = pruned_path_filter(skip_dirs, regenerable_dirs)
            listed = {rel for rel in proc.stdout.split("\0") if rel and not pruned(rel)}
            return sorted(rel for rel in listed if path_exists(repo_path / rel)), False
    return walk(repo_path, skip_dirs, regenerable_dirs=regenerable_dirs)


def find_dead_globs(root: Path, manifest: Optional[dict[str, Any]]) -> dict[str, Any]:
    """`resolve_dead_globs` verdict for ``manifest``'s feature_map: ``{dead, unverified, scan_truncated, warnings}``.

    Globs unmatched by the bounded `list_repo_files` scan are re-checked against the full git inventory only when
    that scan was truncated."""
    if not manifest or not isinstance(manifest.get("feature_map"), list):
        return resolve_dead_globs([], scan_truncated=False, verified_complete=True)
    files, truncated = list_repo_files(root)
    candidates = dead_globs(manifest, files)
    matched: set[str] = set()
    verified = not truncated
    if truncated and candidates and is_git_repo_path(root):
        matched, verified = verify_unmatched_globs_git(root, [c["glob"] for c in candidates])
    return resolve_dead_globs(candidates, scan_truncated=truncated, verified_complete=verified, matched_globs=matched)


def invariant_files(root: Path) -> list[str]:
    return list_repo_files(root, INVARIANT_SKIP_DIRS)[0]


def load_toml(path: Path) -> dict[str, Any]:
    if tomllib is None or not path_is_file(path):
        return {}
    try:
        return tomllib.loads(read_text(path))
    except Exception:
        return {}


def setup_state_snapshot(root: Path, is_git: bool, *, private_clone: bool = False) -> Optional[tuple[Any, ...]]:
    """What setup (and a runtime session's startup) must leave untouched in a live checkout that may already carry
    the developer's own edits: the exact ``.factonio/`` tree (untracked files included) and, in a git repository,
    ``HEAD`` and the ref it is attached to, every ref (`git for-each-ref`), the strict index listing (blob ids, modes
    and flags), the hashed bytes and mode of every tracked file (`git ls-files`, so an ``assume-unchanged`` or
    ``skip-worktree`` file is covered too) and the whole git dir and common git dir (`git_meta_snapshot`: shallow,
    grafts, commit-graph, config, hooks, ...; a ``private_clone`` minus `PRIVATE_CLONE_GIT_STATE`). Compared before
    vs after setup, so a pre-existing edit setup left alone passes; ``None`` (fail closed) when git or the
    filesystem cannot be read. The raw ``index`` file is left to the strict index listing: a read-only `git status`
    rewrites its stat cache without changing any entry."""
    try:
        harness = snapshot_tree(root / HARNESS_DIR_NAME)
        if not is_git:
            return (harness,)
        probes = [strict_git_probe(root, list(args)) for args in LIVE_STATE_PROBES]
        own, common = git_dir(root), git_common_dir(root)
        if None in probes or own is None or common is None:
            return None
        head, index, tracked, refs, head_ref = probes
        files = {rel: hashed_entry(root / rel) for rel in (tracked or "").split("\0") if rel}
        git_meta = {key: entry for key, entry in git_meta_snapshot((own, common)).items()
                    if not (private_clone and PRIVATE_CLONE_GIT_STATE.fullmatch(key.split(":", 1)[1]))}
    except OSError:
        return None
    return harness, head, index, files, git_meta, refs, head_ref


def setup_state_changed(root: Path, is_git: bool, before: Optional[tuple[Any, ...]]) -> bool:
    """Whether setup or a runtime session's startup (e.g. devcontainer lifecycle commands on the bind-mounted
    checkout) changed the `setup_state_snapshot` ``before`` taken just before it; an unreadable snapshot fails
    closed."""
    return before is None or setup_state_snapshot(root, is_git) != before


def git_dir_labels(root: Path) -> tuple[str, ...]:
    """The `git_meta_snapshot` index labels of ``root``: ``.git`` for an ordinary checkout, else
    ``(.git/worktrees/<name>, .git)`` for a linked worktree's own and common git dirs."""
    own, common = git_dir(root), git_common_dir(root)
    if own is None or common is None or own == common:
        return (".git",)
    return (f".git/worktrees/{own.name}", ".git")


def setup_mutation(root: Path, is_git: bool, before: tuple[Any, ...], *, private_clone: bool = False
                   ) -> Optional[str]:
    """`setup_mutation_message` of what setup changed in ``root`` since its `setup_state_snapshot` ``before`` (one
    post-setup snapshot serves both the equality test and the diff), or None when nothing changed; an unreadable
    post-setup snapshot fails closed with the bare `SETUP_MUTATION_ERROR`."""
    after = setup_state_snapshot(root, is_git, private_clone=private_clone)
    if after == before:
        return None
    if after is None:
        return SETUP_MUTATION_ERROR
    return setup_mutation_message(setup_state_changes(before, after, git_dir_labels(root) if is_git else ()))


def private_clone_snapshot(root: Path) -> Optional[tuple[Any, ...]]:
    """`setup_state_snapshot` of the private throwaway git clone ``root``, taken before its setup runs."""
    return setup_state_snapshot(root, True, private_clone=True)


def private_clone_setup_error(root: Path, before: Optional[tuple[Any, ...]]) -> Optional[str]:
    """`SETUP_MUTATION_ERROR` when setup changed (or left unreadable) the private clone's `private_clone_snapshot`
    ``before`` (e.g. planted a ref or wrote ``shallow`` / ``info/grafts`` / ``objects/info/commit-graph``), else None."""
    return SETUP_MUTATION_ERROR if before is None else setup_mutation(root, True, before, private_clone=True)


def discover_harness(repo_path: str | Path) -> dict[str, Any]:
    """Read-only discovery of `<repo>/.factonio/` (full harness or a hand-authored `verify.md` only). Never raises on
    an unreadable `.factonio/` (``unreadable: True`` with a relative, path-free ``manifest_error``)."""
    return discover_harness_dir(repo_path, _harness_dir_bad)


def show_harness(repo_spec: str) -> dict[str, Any]:
    """Return discovered harness metadata, parsed `harness.json`, and `verify.md` content."""
    target = resolve_repo(repo_spec)
    info = discover_harness(target["path"])
    content = read_harness_file(Path(target["path"]), VERIFY_MD_NAME) if info["verify_md"] else None
    return {
        "ok": bool(info["present"]),
        "repo": target["repo"],
        "repo_path": str(target["path"]),
        **info,
        "verify_md_content": content,
        **({} if info["present"] else {"error": f"No {HARNESS_DIR_NAME}/{VERIFY_MD_NAME} found; run `hermes factonio harness init`."}),
    }


def run_command_default(command: Any, cwd: Path, timeout: int | float,
                        env: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Run a target-repository ``command`` on the host (`git_cli.run_process_captured`, the ``host`` runner's
    implementation); ``env=None`` means `minimal_subprocess_env()`, never the full parent env."""
    return run_process_captured(command, cwd, timeout, env, max_output_chars=MAX_OUTPUT_CHARS,
                                popen_mod=facade().subprocess)


@contextlib.contextmanager
def open_runner_session(repo_root: Path, manifest: Any = None, *,
                        runtime_config: Optional[EnvRunnerConfig] = None) -> Iterator[EnvSession]:
    """ONE session of the registered `EnvRunner` ``manifest`` (or ``runtime_config``) declares, closed on exit.
    `EnvRunnerError` (fail closed) when the runtime is invalid or the runner cannot start, and for a non-``host``
    runner whose startup changed (or left unreadable) the host-side `setup_state_snapshot` taken just before it
    opened (`STARTUP_MUTATION_ERROR`, raised and the session closed before any caller gets it)."""
    try:
        config = runtime_config if runtime_config is not None else resolve_runtime_config(manifest)
    except ValueError as exc:
        raise EnvRunnerError(f"invalid harness runtime: {exc}") from None
    guarded = config.runner != "host"
    is_git = guarded and is_git_repo_path(repo_root)
    before = setup_state_snapshot(repo_root, is_git) if guarded else None
    if guarded and before is None:  # no baseline: the runner must not even start
        raise EnvRunnerError(STARTUP_MUTATION_ERROR)
    with ENV_RUNNER_REGISTRY.get(config.runner).open_session(repo_root, config) as session:
        if guarded and setup_state_changed(repo_root, is_git, before):
            raise EnvRunnerError(STARTUP_MUTATION_ERROR)
        yield session


@contextlib.contextmanager
def runner_session_scope(repo_root: Path, manifest: Any, session: Optional[EnvSession], *,
                         base_ref: Optional[str] = None, preflighted: bool = False) -> Iterator[EnvSession]:
    """``session`` as is (its opener closes it), else ONE new `open_runner_session` closed on exit, opened only once
    `runner_preflight_error` passed against ``base_ref`` (`EnvRunnerError` `PREFLIGHT_ERROR` before anything opens)
    unless the caller already ran that validation and gate check (``preflighted``)."""
    if session is not None:
        yield session
        return
    why = None if preflighted else runner_preflight_error(repo_root, manifest, base_ref)
    if why is not None:
        raise EnvRunnerError(PREFLIGHT_ERROR.format(why))
    with open_runner_session(repo_root, manifest) as opened:
        yield opened


def emit_progress(progress_cb: Optional[ProgressCallback], event: dict[str, Any]) -> None:
    """Best-effort progress event: a missing or failing callback never changes a check's outcome."""
    if progress_cb is None:
        return
    try:
        progress_cb(event)
    except Exception:  # progress is advisory display state; the gate result must not depend on it
        logger.debug("factonio harness: progress callback failed", exc_info=True)


CACHE_SLOTS = 8


if TYPE_CHECKING:
    PARALLEL_UNSAFE_CACHE_ENV_KEYS: frozenset[str]
else:
    def __getattr__(name: str) -> Any:
        # Stack Packs register after this module imports, so the legacy constant is derived on access.
        if name == "PARALLEL_UNSAFE_CACHE_ENV_KEYS":
            return parallel_unsafe_cache_env_keys()
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _hold_free_slot(cache_root: str, stack: contextlib.ExitStack) -> Optional[int]:
    """The lowest ``n < CACHE_SLOTS`` whose ``slot-<n>.lock`` below ``cache_root`` this call now holds (``flock``
    ``LOCK_EX | LOCK_NB``, released by ``stack``), else ``None`` (every slot busy or unlockable)."""
    for n in range(CACHE_SLOTS):
        try:
            fd = os.open(os.path.join(cache_root, f"slot-{n}.lock"),
                         os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        stack.callback(os.close, fd)
        return n
    return None


@contextlib.contextmanager
def hook_cache_vars(session: Optional[EnvSession], cache_env: Optional[Mapping[str, str]], cache_root: Optional[str],
                    scratch_dir: str, cwd: Path, slotted: Optional[Collection[str]] = None) -> Iterator[dict[str, str]]:
    """`cache_env_vars` of one hook or setup run: each ``slotted`` entry (default:
    `parallel_unsafe_cache_env_keys`) below its ``slot-<n>`` of the lowest free slot (held until exit, so concurrent
    hooks, setup and overlapping runs never share one while sequential runs reuse ``slot-0``), else below the
    throwaway ``scratch_dir`` when every slot is busy."""
    env = dict(cache_env or {})
    keys = slotted_keys(slotted)
    unsafe = {k: v for k, v in env.items() if k in keys}
    if not unsafe or cache_root is None:
        yield cache_env_vars(session, env, cache_root, cwd)
        return
    revalidate_cache_root(cache_root)  # before any lock file is opened below it
    with contextlib.ExitStack() as stack:
        slot = _hold_free_slot(cache_root, stack)
        if slot is not None:
            yield cache_env_vars(session, {**env, **{k: f"{v}/slot-{slot}" for k, v in unsafe.items()}}, cache_root,
                                 cwd)
            return
        os.makedirs(scratch_dir, 0o700, exist_ok=True)
        shared = {k: v for k, v in env.items() if k not in unsafe}
        yield {**cache_env_vars(session, shared, cache_root, cwd), **cache_env_vars(session, unsafe, scratch_dir, cwd)}


def _cache_env_check_paths(cache_env: Optional[Mapping[str, str]],
                           slotted: Optional[Collection[str]] = None) -> list[str]:
    """The ``{cache_dir}``-relative subpaths ``cache_env`` resolves into, each ``slotted`` entry's (`hook_cache_vars`)
    ``slot-<n>`` directories included."""
    subpaths = cache_env_subpaths(cache_env or {})
    keys = slotted_keys(slotted)
    slots = [f"{rel}/slot-{n}" for key, rel in subpaths.items() if key in keys for n in range(CACHE_SLOTS)]
    return [*subpaths.values(), *slots]


def persistent_cache_root(approval_key: str, cache_env: Optional[Mapping[str, str]] = None,
                          slotted: Optional[Collection[str]] = None) -> tuple[str, Optional[str]]:
    """``(cache root, None)`` once `cache_root_path` and its ``caches/`` parent are real directories owned by the
    current uid (created ``0700``) and every existing component of each `_cache_env_check_paths` below it is too,
    else ``(fresh throwaway directory, CACHE_ROOT_WARNING)``: nothing is created or written through a symlinked,
    non-directory, foreign or unwritable component. The caller removes a throwaway directory."""
    path = cache_root_path(get_root_hermes_home_path(), approval_key)
    try:
        os.makedirs(path.parent.parent, mode=0o700, exist_ok=True)
        for part in (path.parent, path):
            owned_private_dir(part)
        for rel in _cache_env_check_paths(cache_env, slotted):
            owned_dir_chain(str(path), rel, create=False)
        os.rmdir(tempfile.mkdtemp(dir=path))  # usable: an owned 0500 root is not
    except (OSError, ValueError):  # ValueError: an invalid cache_env, refused again when it resolves
        return tempfile.mkdtemp(prefix="factonio-cache-"), CACHE_ROOT_WARNING
    return str(path), None


def cache_approval_key(root: Path, approval_key: Optional[str], approval: Optional[Mapping[str, Any]]) -> str:
    """The approval key keying the cache root: the caller's, else the verdict's, else the checkout's own."""
    held = approval.get("approval_key") if isinstance(approval, Mapping) else None
    return approval_key or (held if isinstance(held, str) and held else resolve_approval_key(root))


@contextlib.contextmanager
def cache_root_scope(root: Path, cache_env: Optional[Mapping[str, str]], approval_key: Optional[str] = None,
                     approval: Optional[Mapping[str, Any]] = None, shared: Optional[str] = None, *,
                     slotted: Optional[Collection[str]] = None,
                     dep_store: bool = False) -> Iterator[tuple[Optional[str], list[str]]]:
    """``(cache root, warnings)`` shared by everything one call runs: ``(shared, [])`` when the caller already holds
    its invocation's root (setup, hooks and read-only probes of one check share ONE root, fallback included),
    ``(None, [])`` without ``cache_env`` unless the ``dep_store`` (``dep_cache`` snapshots) lives below it, else
    `persistent_cache_root` of `cache_approval_key` (validated against every ``cache_env`` path and ``slotted`` slot
    before any consumer runs) held in use (`hold_inuse_lock`, so ``cache prune`` keeps it) until the scope exits, or a
    throwaway fallback removed when the scope exits (warned about only with a ``cache_env``)."""
    if shared is not None or not (cache_env or dep_store):
        yield shared, []
        return
    path, warning = persistent_cache_root(cache_approval_key(root, approval_key, approval), cache_env, slotted)
    inuse = None if warning is not None else hold_inuse_lock(path)
    if warning is None and inuse is None:
        path, warning = tempfile.mkdtemp(prefix="factonio-cache-"), CACHE_ROOT_WARNING
    try:
        yield path, [warning] if warning is not None and cache_env else []
    finally:
        if inuse is not None:
            os.close(inuse)
        if warning is not None:
            facade().shutil.rmtree(path, ignore_errors=True)


def run_setup_steps(root: Path, steps: Sequence[Mapping[str, Any]], timeout: int | float, *,
                    cache_env: Optional[Mapping[str, str]] = None, legacy: bool = False,
                    runner_session: Optional[EnvSession] = None, approval_key: Optional[str] = None,
                    approval: Optional[dict[str, Any]] = None, cache_root: Optional[str] = None,
                    cache_env_opt_outs: Optional[Collection[str]] = None,
                    slotted_cache_env: Optional[Collection[str]] = None) -> dict[str, Any]:
    """Run validated ``steps`` once, in order, with ``shell=False`` under one ``timeout`` wall budget, stopping at the
    first failure, in the caller's ``runner_session`` (whose opener already validated, gate-checked and approved
    them; a held ``approval`` verdict is re-checked against the live manifest's steps, raw ``cache_env`` and
    ``runtime``, else nothing runs). Standalone (no ``runner_session``) runs nothing (`STANDALONE_SETUP_ERROR`) unless ``steps`` and
    ``cache_env`` are the discovered valid manifest's own and the owner approved them with its active ``runtime``
    (``approval_key`` / ``approval`` as in `run_doctor_default`); they then run in ONE session of that runtime
    (`runner_session_scope`) and fail closed when they changed the host-side `setup_state_snapshot`.
    ``cache_env`` resolves below the persistent per-repository `cache_root_scope` root (``warnings`` names a
    throwaway fallback), or below the caller's in-session ``cache_root``. ``label`` names the failed step (``setup_command`` for a ``legacy`` v2 manifest),
    ``error`` a precondition failure (spent budget, a missing or symlinked ``cwd``) where nothing ran, and
    ``stdout`` / ``stderr`` the failed step's output tails. Every ``cache_env_opt_outs`` name (default: the
    discovered manifest's; standalone: always its own) is unset in each step (`without_opt_outs`). Setup holds a
    ``slot-<n>`` of each ``slotted_cache_env`` name exactly as a hook does (`hook_cache_vars`; standalone: always
    the manifest's own slotted names)."""
    if runner_session is None:
        return _run_standalone_setup(Path(root), steps, timeout, (cache_env, legacy), (approval_key, approval))
    manifest = discover_harness(root)["manifest"]
    if approval is not None:
        try:
            enforce_harness_approval(root, approval=approval, **execution_approval_kwargs(manifest, steps))
        except HarnessApprovalError as exc:
            return refused_setup(str(exc), legacy, time.monotonic())
    if cache_env_opt_outs is None:
        cache_env_opt_outs = effective_cache_env_opt_outs(manifest)
    return _run_setup_in_session(root, steps, timeout, cache_env, legacy, runner_session,
                                 (approval_key, approval, cache_root), opt_outs=cache_env_opt_outs,
                                 slotted=slotted_cache_env, manifest=manifest)


def _run_standalone_setup(root: Path, steps: Sequence[Mapping[str, Any]], timeout: int | float,
                          env: tuple[Optional[Mapping[str, str]], bool], approval: tuple[Optional[str], Any]
                          ) -> dict[str, Any]:
    started = time.monotonic()
    cache_env, legacy = env
    manifest = discover_harness(root)["manifest"]
    why = standalone_setup_refusal(root, manifest, steps, cache_env, approval)
    res = why if why is not None else _guarded_standalone_setup(root, manifest, steps, timeout, (legacy, approval))
    return res if not isinstance(res, str) else refused_setup(res, legacy, started)


def _guarded_standalone_setup(root: Path, manifest: dict[str, Any], steps: Sequence[Mapping[str, Any]],
                              timeout: int | float, opts: tuple[bool, tuple[Optional[str], Any]]
                              ) -> dict[str, Any] | str:
    """The setup result of approved ``steps`` run in ONE `runner_session_scope` session, else why it failed closed:
    an unreadable host-side `setup_state_snapshot`, a session failure, or a setup that changed that snapshot."""
    legacy, approval = opts
    is_git = is_git_repo_path(root)
    before = setup_state_snapshot(root, is_git)
    if before is None:
        return f"the checkout (git metadata, tracked files or {HARNESS_DIR_NAME}/) could not be snapshotted"
    try:
        with runner_session_scope(root, manifest, None) as session:
            effective = effective_stack_metadata(manifest)
            res = _run_setup_in_session(root, steps, timeout, effective["cache_env"], legacy, session, approval,
                                        opt_outs=effective_cache_env_opt_outs(manifest),
                                        slotted=effective["slotted_cache_env"], manifest=manifest)
    except EnvRunnerError as exc:
        return SESSION_FAILED_ERROR.format(exc)
    mutation = setup_mutation(root, is_git, before) if res["ok"] else None
    return mutation or res


def _run_setup_in_session(root: Path, steps: Sequence[Mapping[str, Any]], timeout: int | float,
                          cache_env: Optional[Mapping[str, str]], legacy: bool,
                          runner_session: EnvSession, approval: tuple[Any, ...], *,
                          opt_outs: Collection[str] = (), slotted: Optional[Collection[str]] = None,
                          manifest: Any = None) -> dict[str, Any]:
    """Run ``steps`` in order in ``runner_session`` (`DepCacheRequest`: a step a ``manifest`` ``dep_cache`` tree
    matches may be served from a copy-on-write snapshot instead) and return the raw setup result with its
    ``dep_cache`` receipt field."""
    started = time.monotonic()
    out: dict[str, Any] = {"ran": True, "ok": True, "status": "pass", "exit_code": 0, "timed_out": False,
                           "label": None, "error": None, "stdout": "", "stderr": ""}
    dep_store = is_v3_plus_manifest(manifest) and manifest.get("dep_cache") is not None
    with cache_root_scope(Path(root), cache_env, *approval, slotted=slotted, dep_store=dep_store) as (
            cache_root, warnings), \
            tempfile.TemporaryDirectory(prefix="factonio-setup-caches-", ignore_cleanup_errors=True) as scratch:
        out["warnings"] = warnings
        try:
            with hook_cache_vars(runner_session, cache_env, cache_root, scratch, root, slotted) as cache_vars:
                env = without_opt_outs(minimal_subprocess_env({**SETUP_ENV_DEFAULTS, **cache_vars}), opt_outs)

                def run_step(idx: int) -> tuple[dict[str, Any], Optional[str]]:
                    remaining = timeout - (time.monotonic() - started)
                    return setup_step(root, idx, steps[idx], remaining, env, runner_session, opt_outs)

                request = dep_cache_request(Path(root), steps, manifest, (runner_session, env, opt_outs),
                                            (cache_root, {k: (cache_env or {}).get(k) for k in cache_vars}),
                                            cache_approval_key(Path(root), approval[0], approval[1]),
                                            (started, timeout))
                failed, out["dep_cache"] = facade().setup_with_dep_cache(request, run_step)
        except EnvRunnerError as exc:  # the session broke once setup started: a failed (never skipped) setup
            failed = (None, {"exit_code": None, "timed_out": False}, f"the runtime session failed: {exc}")
        except ValueError as exc:  # e.g. a persistent cache entry symlinked out of the root: nothing ran
            failed = (None, {"exit_code": None, "timed_out": False}, f"setup did not run: {exc}")
        if failed is not None:
            idx, res, error = failed
            out.update(ok=False, status="fail", exit_code=res["exit_code"], timed_out=res["timed_out"] is True,
                       label="setup_command" if legacy else "setup_steps" if idx is None else f"setup_steps[{idx}]",
                       error=error, stdout=res.get("stdout") or "", stderr=res.get("stderr") or "")
    return {**out, "duration_s": round(time.monotonic() - started, 3)}


def dep_cache_request(root: Path, steps: Sequence[Mapping[str, Any]], manifest: Any,
                      run: tuple[Optional[EnvSession], dict[str, str], Collection[str]],
                      cache: tuple[Optional[str], dict[str, Optional[str]]], approval_key: str,
                      budget: tuple[float, int | float]) -> DepCacheRequest:
    """The `DepCacheRequest` of one setup run in ``run`` (``(session, step env, opt_outs)``) under ``cache``
    (``(the run's `cache_root_scope` root, its cache names' templates)``): no store unless that root is the persistent
    `cache_root_path` of ``approval_key`` (or the run resolves no ``cache_env``)."""
    session, env, opt_outs = run
    cache_root, cache_templates = cache
    persistent = cache_root_path(get_root_hermes_home_path(), approval_key)
    store = persistent / "deps" if cache_root is None or Path(cache_root) == persistent else None
    on = is_v3_plus_manifest(manifest) and manifest.get("dep_cache") is not None
    try:
        regenerable = list(effective_stack_metadata(manifest)["regenerable_dirs"]) if on else []
    except ValueError:  # an invalid manifest never reaches setup; nothing is cached either way
        on, regenerable = False, []
    runner = runtime_runner(manifest) or "invalid"

    def run_command(argv: list[str], cwd: Path, timeout: float) -> dict[str, Any]:
        return session_command(session, argv, cwd, timeout, env, opt_outs)

    return DepCacheRequest(
        root, steps, manifest["dep_cache"] if on else None, effective_pack_dep_trees(manifest) if on else [],
        regenerable, runner, active_runtime(manifest), store, approval_key, env, cache_templates, budget, run_command,
        is_container_session(session) or runner == CONTAINER_RUNNER,
        facade()._git_ro, is_real_dir_under, facade()._remove_temp_dir,
        lambda: setup_state_snapshot(root, is_git_repo_path(root)))


def harness_env(path: str | Path) -> dict[str, Any]:
    """The owner-approved effective ``cache_env`` of a registered checkout or one of its Worktrees resolved below the
    Repository's persistent ``{cache_dir}`` (`_owned_worktree`): ``{ok, repo, approval_key, cache_root, env, omitted,
    warnings}``. Slotted names and ``null`` opt-outs are only ``omitted`` (``"slotted"`` / ``"opt_out"``); an unusable
    cache root yields no ``env`` and `CACHE_ROOT_WARNING`."""
    owned = owned_worktree(path)
    manifest = owned["manifest"]
    effective = effective_stack_metadata(manifest)
    slotted = set(effective["slotted_cache_env"])
    omitted = {**dict.fromkeys(effective_cache_env_opt_outs(manifest), "opt_out"), **dict.fromkeys(slotted, "slotted")}
    out: dict[str, Any] = {"ok": True, "repo": owned_label(owned), "approval_key": owned["approval_key"],
                           "cache_root": None, "env": {}, "omitted": dict(sorted(omitted.items())), "warnings": []}
    if not effective["cache_env"]:
        return out
    cache_root, warning = persistent_cache_root(owned["approval_key"], effective["cache_env"], slotted)
    if warning is not None:
        facade().shutil.rmtree(cache_root, ignore_errors=True)
        return {**out, "warnings": [warning]}
    shared = {k: v for k, v in effective["cache_env"].items() if k not in slotted}
    return {**out, "cache_root": cache_root, "env": dict(sorted(resolve_cache_env(shared, cache_root).items()))}


def harness_setup(path: str | Path, timeout: Optional[int | float] = None) -> dict[str, Any]:
    """Run the `_owned_worktree` setup once under ``repo:<slug>`` (the standalone `run_setup_steps` path: approval
    re-check, one session of the active ``runtime``, persistent caches and slots, `setup_state_snapshot` guard) within
    ``timeout`` (default: the manifest's ``setup_timeout``): ``{ok, repo, approval_key, setup, label, error, warnings,
    stdout, stderr}`` with the fixed-key `normalize_setup_receipt` ``setup``."""
    owned = owned_worktree(path)
    manifest, steps = owned["manifest"], owned["steps"]
    res: dict[str, Any] = {}
    if steps:
        budget = validate_setup_timeout(timeout if timeout is not None
                                        else manifest.get("setup_timeout", DEFAULT_SETUP_TIMEOUT))
        res = run_setup_steps(owned["root"], steps, budget, cache_env=effective_stack_metadata(manifest)["cache_env"],
                              legacy="setup_steps" not in manifest, approval_key=owned["approval_key"])
    receipt = normalize_setup_receipt(res)
    return {"ok": receipt["ok"], "repo": owned_label(owned), "approval_key": owned["approval_key"], "setup": receipt,
            "label": res.get("label"), "error": res.get("error"), "warnings": list(res.get("warnings") or []),
            "stdout": tail(res.get("stdout")), "stderr": tail(res.get("stderr"))}


def harness_run_hooks(path: str | Path, names: Optional[Sequence[str]] = None, *, base_ref: Optional[str] = None,
                      timeout: int = DEFAULT_HOOK_TIMEOUT, parallel_hooks: bool = False) -> dict[str, Any]:
    """Run the `_owned_worktree`'s approved hooks (all, or only ``names``) through `run_harness_hooks`, so Build shares
    the resource slots, approval and caches of Mechanical Verification."""
    owned = owned_worktree(path)
    res = run_harness_hooks(owned["root"], names=names, base_ref=base_ref, timeout=timeout,
                            parallel_hooks=parallel_hooks, approval_key=owned["approval_key"])
    return {"repo": owned_label(owned), **res}


def harness_resources(path: str | Path) -> dict[str, Any]:
    """This host's resource capacity, holders and queue, and the slots the `_owned_worktree`'s hooks claim."""
    owned = owned_worktree(path)
    claims = {h["name"]: h["resources"] for h in discover_harness(owned["root"])["hooks"] if h.get("resources")}
    try:
        capacities = resolve_host_resources()
    except ValueError as exc:
        return {"ok": False, "repo": owned_label(owned), "error": str(exc), "claims": claims, "resources": {}}
    return {"ok": True, "repo": owned_label(owned), "claims": claims, "resources": resource_status(capacities)}


def _hook_command(hook: dict[str, Any], root: Path, hook_timeout: int, base_ref: Optional[str],
                  caches: tuple[str, Optional[str], Optional[Mapping[str, str]], Optional[Collection[str]]],
                  session: Optional[EnvSession], opt_outs: Collection[str] = (),
                  quarantined_tests: Optional[Sequence[str]] = None,
                  changed_files_file: Optional[str] = None,
                  journeys: Optional[Mapping[str, str]] = None,
                  resource_vars: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """The command result of ``hook`` run in ``session`` (`hook_env`, ``quarantined_tests``,
    ``changed_files_file``, `journey_env` ``journeys`` and the held `resource_env` ``resource_vars`` exported) with its own
    throwaway `hook_cache_env` below
    ``scratch_dir`` and `hook_cache_vars` of ``cache_env`` below the shared ``cache_root`` (``caches`` is
    ``(scratch_dir, cache_root, cache_env, slotted)``) and every ``opt_outs`` name unset (`without_opt_outs`); a failed hook
    that never ran when those cannot resolve."""
    scratch_dir, cache_root, cache_env, slotted = caches
    with contextlib.ExitStack() as stack:
        try:
            cache_vars = stack.enter_context(hook_cache_vars(session, cache_env, cache_root, scratch_dir, root, slotted))
        except ValueError as exc:
            return {"command": hook["command"], "exit_code": None, "ok": False, "timed_out": False, "stdout": "",
                    "stderr": f"hook did not run: {exc}"}
        scratch = container_cache_dir(scratch_dir) if is_container_session(session) else scratch_dir
        env = without_opt_outs({**hook_cache_env(hook_env(hook, base_ref, quarantined_tests, changed_files_file, journeys), scratch), **cache_vars,
                                **(resource_vars or {})}, opt_outs)
        return session_command(session, hook["command"], root, hook_timeout, env, opt_outs)


def _execute_hook(hook: dict[str, Any], root: Path, hook_timeout: int, base_ref: Optional[str],
                  cache_dirs: tuple[str, Optional[str]], progress_cb: Optional[ProgressCallback],
                  cache_env: Optional[Mapping[str, str]] = None, session: Optional[EnvSession] = None,
                  opt_outs: Collection[str] = (), slotted: Optional[Collection[str]] = None,
                  as_of: Optional[date] = None, changed_files_file: Optional[str] = None) -> dict[str, Any]:
    """`_run_hook_body`, first holding the hook's ``resources`` host slots (`resource_slots.hold_resources`): queued
    with one ``hook_waiting`` progress event per new reason, the command run with ``FACTONIO_RESOURCE_<NAME>``, the
    slots released when it ends. The wait is not part of ``duration_s``; the result carries it as ``resource_wait_s``
    next to the held ``resources`` labels. A wait that would deadlock fails the hook without running it. A hook the
    owner stops to free a removed slot goes back in the queue at its old place and runs again from the start once it
    holds its slots; ``requeued`` lists each stop's reason and ``resource_wait_s`` counts every wait."""
    body = (hook, root, hook_timeout, base_ref, cache_dirs, progress_cb, cache_env, session, opt_outs, slotted, as_of,
            changed_files_file)
    claims = hook.get("resources")
    if not claims:
        return _run_hook_body(*body)
    public = hook_public(hook, hook_timeout)
    queued = time.monotonic()
    requeued: list[str] = []
    try:
        with hold_resources(claims, {"hook": hook["name"], "repo": root.name},
                            lambda info: emit_progress(progress_cb, {"event": "hook_waiting", **public, **info})) as held:
            wait_s = time.monotonic() - queued
            entry = _run_hook_body(*body, resource_vars=resource_env(held))
            while held.stopped is not None:
                requeued.append(held.stopped)
                again = time.monotonic()
                held.requeue()
                wait_s += time.monotonic() - again
                entry = _run_hook_body(*body, resource_vars=resource_env(held))
    except ResourceDeadlock as exc:
        emit_progress(progress_cb, {"event": "hook_finished", **public, "ok": False, "duration_s": 0.0})
        return {**public, "command": hook["command"], "exit_code": None, "ok": False, "timed_out": False, "stdout": "",
                "stderr": str(exc), "duration_s": 0.0, "resources": {}, "deadlock": str(exc),
                "resource_wait_s": round(time.monotonic() - queued, 3)}
    if requeued:
        entry = {**entry, "requeued": requeued}
    return {**entry, "resources": {name: list(labels) for name, labels in held.items()},
            "resource_wait_s": round(wait_s, 3)}


def _run_hook_body(hook: dict[str, Any], root: Path, hook_timeout: int, base_ref: Optional[str],
                   cache_dirs: tuple[str, Optional[str]], progress_cb: Optional[ProgressCallback],
                   cache_env: Optional[Mapping[str, str]] = None, session: Optional[EnvSession] = None,
                   opt_outs: Collection[str] = (), slotted: Optional[Collection[str]] = None,
                   as_of: Optional[date] = None, changed_files_file: Optional[str] = None,
                   resource_vars: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """One hook's result (``changed_files_file``: `write_changed_files_file`). A hook declaring ``report`` is gated on the host around its command: an entry already at
    the report path fails it without running the command (`check_preexisting_report`); afterwards it passes only when
    the command passed and `gate_report` passed, and its result gains the ``report`` object (absent otherwise). A
    report declaring ``quarantined_tests`` hands the ids active on the host UTC day ``as_of`` to the command
    (`hook_env`) and is gated on that same day; the exit code stays authoritative. A hook declaring ``flake_runs``
    runs `run_flake_attempts` (each attempt with the full ``hook_timeout``, report re-checked and consumed every
    time); it passes only when no attempt diverged and the attempts passed, and its result gains ``flake_runs``.
    A report declaring ``journeys`` gets `journey_env` (contracts and the checkout ``HEAD`` resolved once, read-only,
    before any attempt) and is judged on that ``HEAD`` and ``as_of`` (`reports.JourneyRun`)."""
    public = hook_public(hook, hook_timeout)
    emit_progress(progress_cb, {"event": "hook_started", **public})
    config = report_config(hook)
    quarantined = active_quarantined_tests(config, as_of) if config is not None and config.quarantined_tests else None
    journey: Optional[JourneyRun] = None
    if config is not None and config.journeys:
        journey = JourneyRun(hook["name"], as_of or datetime.now(timezone.utc).date(), head_commit(root))
    journeys = None if config is None or journey is None else journey_env(config, journey.head_sha)

    def attempt() -> tuple[dict[str, Any], Optional[dict[str, Any]], Optional[str]]:
        blocked = check_preexisting_report(root, config) if config is not None else None
        res = _hook_command(hook, root, hook_timeout, base_ref, (*cache_dirs, cache_env, slotted), session,
                            opt_outs, quarantined, changed_files_file, journeys, resource_vars) if blocked is None else {
            "command": hook["command"], "exit_code": None, "ok": False, "timed_out": False, "stdout": "", "stderr": ""}
        meta: dict[str, Any] = {}
        report: Optional[dict[str, Any]] = None
        if config is not None:
            report = with_unevaluated_journeys(config, blocked, journey) if blocked is not None else gate_report(
                root, config, timed_out=res["timed_out"] is True, base_ref=base_ref, as_of=as_of, outcome_meta=meta,
                journey=journey)
        return res, report, meta.get("findings_digest")

    started = time.monotonic()
    flake: Optional[dict[str, Any]] = None
    if "flake_runs" in hook:
        res, report, flake = run_flake_attempts(attempt, int(hook["flake_runs"]))
    else:
        res, report, _ = attempt()
    duration = round(time.monotonic() - started, 3)
    entry = {"name": hook["name"], "kind": hook["kind"], "optional": hook["optional"], **res,
             "timeout_s": hook_timeout, "duration_s": duration}
    if report is not None:  # never let a passing report override a failing command
        entry.update(ok=res["ok"] is True and report["ok"] is True, report=report)
    if flake is not None:  # a flaky hook fails even when its last attempt passed
        entry.update(ok=entry["ok"] is True and not flake["flaky"], flake_runs=flake)
    emit_progress(progress_cb, {"event": "hook_finished", **public, "ok": entry["ok"] is True, "duration_s": duration})
    return entry


def _named_hooks(hooks: list[dict[str, Any]], names: Optional[Sequence[str]]) -> list[dict[str, Any]]:
    if names is None:
        return hooks
    unknown = sorted(set(names) - {h["name"] for h in hooks})
    if unknown:
        raise ValueError(f"Unknown hook name(s): {', '.join(unknown)}")
    return [h for h in hooks if h["name"] in set(names)]


def run_harness_hooks(
    repo_path: str | Path,
    *,
    hooks: Optional[list[dict[str, Any]]] = None,
    kinds: Optional[list[str]] = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
    base_ref: Optional[str] = None,
    progress_cb: Optional[ProgressCallback] = None,
    parallel_hooks: bool = False,
    approval_key: Optional[str] = None,
    approval: Optional[dict[str, Any]] = None,
    cache_env: Optional[Mapping[str, str]] = None,
    runner_session: Optional[EnvSession] = None,
    cache_root: Optional[str] = None,
    cache_env_opt_outs: Optional[Collection[str]] = None,
    slotted_cache_env: Optional[Collection[str]] = None,
    names: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """Run target-repo hooks in ``repo_path`` (only the declared ``names`` when given; an unknown name raises); ``ok`` is False only when a required hook fails or the session this
    call opened failed (its `SESSION_FAILED_ERROR` in ``error``; nothing ran after a failed startup, and after a failed
    hook no queued hook starts while those that already finished stay in the report). Fails closed
    (`HarnessApprovalError`, nothing run) unless the owner approved the live harness digest of ``approval_key``
    (default: the checkout's key), every selected hook command, explicit ``hooks`` included, and the discovered
    manifest's active ``runtime``; ``approval`` is a verdict the caller already holds (`enforce_harness_approval`).
    Hooks run in the caller's ``runner_session``, else in ONE session of that runtime opened after approval
    (`runner_session_scope`). ``base_ref``
    reaches every hook as `FACTONIO_BASE_REF` so changed-file hooks diff against the PR base, and on a non-container
    session as the read-only list `FACTONIO_CHANGED_FILES_FILE` (`write_changed_files_file`). ``parallel_hooks``
    (or `FACTONIO_PARALLEL_HOOKS=1`) runs each ``exclusive`` hook alone, then the others in a bounded thread pool
    (`hook_schedule`); the report keeps manifest order. Each hook
    gets its own throwaway bytecode / mypy / Ruff cache directory (`hook_cache_env`), removed afterwards; the
    schema-v3 ``cache_env`` templates (default: `effective_stack_metadata` of the discovered manifest when ``hooks``
    is None, else none) resolve below the caller's ``cache_root``, else ONE `cache_root_scope` root shared by every
    hook, keyed by ``approval_key`` (else ``approval``'s key, else the checkout's); its fallback warning leads
    ``warnings``. Each hook holds its own persistent slot of each ``slotted_cache_env`` cache (default: the
    discovered manifest's when ``cache_env`` is too, else `parallel_unsafe_cache_env_keys`; `hook_cache_vars`); a
    hook whose ``cache_env`` cannot resolve fails without running, the others still run.
    Every ``cache_env_opt_outs`` name (default: the discovered manifest's) is unset in each hook.

    Each result carries its effective ``timeout_s`` and monotonic wall ``duration_s``. ``progress_cb`` (optional,
    best effort; serialized under parallel runs) receives ``hooks_planned`` once, then ``hook_started`` /
    ``hook_finished`` per hook; events carry only the public ``name`` / ``kind`` / ``optional`` / ``timeout_s``
    (+ ``ok`` / ``duration_s``), never commands or output. A hook declaring ``resources`` first holds that many
    owner-configured host slots (`resource_slots`, FIFO per resource); while it can't, it stays pending and emits
    ``hook_waiting`` with a ``message`` saying why."""
    root = Path(repo_path).expanduser()
    base_ref = validate_ref(base_ref) if base_ref is not None else None
    as_of = datetime.now(timezone.utc).date()  # the one host UTC day every quarantine of this run is judged on
    manifest = discover_harness(root)["manifest"]
    if cache_env is None and hooks is None:
        effective = effective_stack_metadata(manifest)
        cache_env = effective["cache_env"]
        slotted_cache_env = effective["slotted_cache_env"] if slotted_cache_env is None else slotted_cache_env
    hook_list = _named_hooks(selected_hooks(root, hooks, kinds, manifest), names)
    opt_outs = effective_cache_env_opt_outs(manifest) if cache_env_opt_outs is None else cache_env_opt_outs
    verdict = enforce_harness_approval(root, approval=approval, approval_key=approval_key, hooks=hook_list,
                                       **execution_approval_kwargs(manifest, []))
    planned = [(hook, int(hook.get("timeout") or timeout)) for hook in hook_list]
    emit_progress(progress_cb, {"event": "hooks_planned", "hooks": [hook_public(h, t) for h, t in planned]})
    parallel = resolve_parallel_hooks(parallel_hooks, os.environ.get(PARALLEL_HOOKS_ENV)) and len(planned) > 1
    if parallel and progress_cb is not None:
        progress_cb = serialized_progress(progress_cb)
    aborted, lock = threading.Event(), threading.Lock()
    completed: dict[int, dict[str, Any]] = {}  # manifest index -> result of each hook that finished
    cache_warnings: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="factonio-hook-caches-", ignore_cleanup_errors=True) as caches, \
                cache_root_scope(root, cache_env, approval_key, verdict, cache_root, slotted=slotted_cache_env) as (
                    shared_root, cache_warnings), \
                runner_session_scope(root, manifest, runner_session, base_ref=base_ref) as session:
            changed_list = write_changed_files_file(root, manifest, base_ref, session, caches)

            def run(indexed: tuple[int, tuple[dict[str, Any], int]]) -> None:
                index, (hook, hook_timeout) = indexed
                if aborted.is_set():  # the session failed: no queued hook starts on it
                    return
                try:
                    entry = _execute_hook(hook, root, hook_timeout, base_ref,
                                          (os.path.join(caches, str(index)), shared_root), progress_cb,
                                          cache_env, session, opt_outs, slotted_cache_env, as_of, changed_list)
                except EnvRunnerError:
                    aborted.set()
                    raise
                with lock:
                    completed[index] = entry

            for batch in hook_schedule(hook_list, parallel):
                if len(batch) == 1:
                    run((batch[0], planned[batch[0]]))
                    continue
                workers = max(1, min(len(batch), os.cpu_count() or 1, MAX_PARALLEL_HOOKS))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    list(pool.map(run, [(index, planned[index]) for index in batch]))
    except EnvRunnerError as exc:
        done = summarize_hook_results([completed[i] for i in sorted(completed)], cache_warnings)
        return {**done, "ok": False, "error": owned_session_failure(exc, runner_session)}
    return summarize_hook_results([completed[i] for i in sorted(completed)], cache_warnings)


def run_doctor_default(root: Path, commands: list[str], timeout: int = DEFAULT_HOOK_TIMEOUT, *,
                       approval_key: Optional[str] = None, approval: Optional[dict[str, Any]] = None,
                       runner_session: Optional[EnvSession] = None) -> dict[str, Any]:
    """Run Doctor ``commands`` in ``root`` after the owner-approval check of `run_harness_hooks` (commands and the
    active ``runtime``), in ``runner_session`` or ONE session of that runtime (``ok`` False, ``error`` set, when that
    own session fails)."""
    manifest = discover_harness(root)["manifest"]
    enforce_harness_approval(root, approval=approval, approval_key=approval_key, doctor_commands=commands,
                             runtime=active_runtime(manifest))
    try:
        with runner_session_scope(root, manifest, runner_session) as session:
            results = [session_command(session, cmd, root, timeout) for cmd in commands]
    except EnvRunnerError as exc:
        return {"ok": False, "ran": 0, "results": [], "error": owned_session_failure(exc, runner_session)}
    return {"ok": all(r["ok"] for r in results), "ran": len(results), "results": results}


def changed_files_payload(root: Path, base_ref: str, manifest: Any) -> Optional[bytes]:
    """The newline-terminated UTF-8 `changed_files` list against ``base_ref`` (`.factonio/` and untracked
    ``regenerable_dirs`` noise excluded), or None (fail safe: the hook runs its full suite) when ``base_ref`` does not
    resolve, the regenerable dirs are invalid, a git probe failed or any path is not `line_safe_path`."""
    base_sha = resolve_commit(root, base_ref)
    if base_sha is None:
        return None
    try:
        regenerable = effective_stack_metadata(manifest)["regenerable_dirs"]
    except ValueError:
        return None
    failures: list[str] = []
    paths = changed_files(root, base_sha, include_harness_dir=False, failed=failures, regenerable_dirs=regenerable)
    if failures or not all(line_safe_path(p) for p in paths):
        return None
    return ("\n".join(paths) + ("\n" if paths else "")).encode("utf-8")


def write_changed_files_file(root: Path, manifest: Any, base_ref: Optional[str], session: Optional[EnvSession],
                             scratch_dir: str) -> Optional[str]:
    """The absolute path of a fresh ``0o400`` `changed_files_payload` file in ``scratch_dir`` (removed with it) that
    every hook of one `run_harness_hooks` run shares as `CHANGED_FILES_FILE_ENV`; None without ``base_ref``, on a
    container session (the host scratch directory is not mounted there) or when the list fails safe."""
    payload = None if base_ref is None or is_container_session(session) else changed_files_payload(
        root, base_ref, manifest)
    if payload is None:
        return None
    path = os.path.join(os.path.realpath(scratch_dir), CHANGED_FILES_FILE_NAME)
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600), "wb") as fh:
            fh.write(payload)
            os.fchmod(fh.fileno(), 0o400)
    except OSError:  # an unwritable list fails safe like an unresolvable base: the hooks run their full suite
        logger.debug("factonio harness: could not write the changed-files list", exc_info=True)
        return None
    return path


# Legacy private names the facade keeps for callers and tests.
_harness_dir_bad = harness_dir_bad
_hashed_entry = hashed_entry
