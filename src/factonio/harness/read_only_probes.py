"""Read-only probes: `read_only` feature commands must leave the repository untouched."""

from __future__ import annotations

import os
import secrets
import stat
import time
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping, Optional

from ..foundation.ports import EnvRunnerError, EnvSession
from .approval import enforce_harness_approval
from .runtime import cache_root_scope, discover_harness, minimal_subprocess_env, runner_session_scope
from .runtime_parts.git_repo import STRICT_STAT_CONFIG, git_common_dir, git_dir, is_git_repo_path
from .runtime_parts.env_sessions import cache_env_vars, owned_session_failure, session_command
from .runtime_parts.cache_env import effective_cache_env_opt_outs, effective_stack_metadata, without_opt_outs
from .runtime_parts.setup_approval import execution_approval_kwargs
from .runtime_parts.fs_primitives import facade, git_meta_snapshot, path_fingerprint
from .schema import DEFAULT_HOOK_TIMEOUT, MAX_SCAN_FILES, any_match, could_prefix_match, str_feature_map, str_list


def watched_files(root: Path, globs: list[str]) -> tuple[set[str], bool]:
    """Live paths matching ``watch_paths`` (one `os.walk(followlinks=False)` pruned to reachable directories);
    the flag is True past `_MAX_LIVE_SCAN` entries or when any reachable directory cannot be listed (fail closed)."""
    found: set[str] = set()
    if not globs:
        return found, False
    seen = 0
    walk_errors: list[OSError] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=walk_errors.append, followlinks=False):
        sub = os.path.relpath(dirpath, root).replace(os.sep, "/")
        prefix = "" if sub == "." else f"{sub}/"
        seen += len(dirnames) + len(filenames)
        if seen > facade()._MAX_LIVE_SCAN:
            return found, True
        found.update(prefix + n for n in [*dirnames, *filenames] if any_match(globs, prefix + n))
        dirnames[:] = [d for d in dirnames if d != ".git" and not os.path.islink(os.path.join(dirpath, d))
                       and could_prefix_match(globs, prefix + d)]
    return found, bool(walk_errors)


def read_only_probe_files(root: Path) -> tuple[list[str], bool]:
    """Every path of the non-git tree ``root`` (no `SKIP_DIRS` pruning, dangling symlinks kept); the flag is True
    when a directory is unreadable or the walk exceeds `MAX_SCAN_FILES` (fail closed)."""
    found: list[str] = []
    walk_errors: list[OSError] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=walk_errors.append, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        sub = os.path.relpath(dirpath, root).replace(os.sep, "/")
        prefix = "" if sub == "." else f"{sub}/"
        found.extend(prefix + n for n in [*dirnames, *filenames])
        if len(found) > MAX_SCAN_FILES:
            return sorted(found)[:MAX_SCAN_FILES], True
    return sorted(found), bool(walk_errors)


GIT_STATE_UNREADABLE = "git state could not be read; the checkout is unverifiable"
GIT_LISTING_CAPPED = (f"more than {MAX_SCAN_FILES} modified, untracked or hidden-flag paths; unlisted files are "
                      "unverifiable")
GIT_RACY_CAPPED = (f"more than {MAX_SCAN_FILES} tracked files changed within the last second; same-second rewrites "
                   "are unverifiable")
NON_GIT_INVENTORY_CAPPED = (f"repository inventory exceeded {MAX_SCAN_FILES} files or could not be listed; unlisted "
                            "files are unverifiable")
# Every `_git_ro` (`--no-optional-locks`) call of a git snapshot. Stat checks are pinned strict (ctime, exec bit, no
# fsmonitor or untracked cache) so an in-place rewrite that restores the mtime still shows up in `git status`.
# `git status` compares clean-filter / `ident` / eol / encoding-normalized content, so `diff-files` (no index refresh,
# no content comparison) also lists every tracked path whose stat data changed; `raw_content_dirty` keeps those whose
# raw bytes differ from both the index blob and git's checkout of it: raw bytes are covered either way.
_GIT_STATE_PROBES: tuple[tuple[str, ...], ...] = (
    (*STRICT_STAT_CONFIG, "-c", "core.untrackedCache=false", "status", "--porcelain=v1", "-z",
     "--untracked-files=all", "--no-renames", "--ignore-submodules=none"),
    (*STRICT_STAT_CONFIG, "diff-files", "--raw", "--no-abbrev", "-z", "--ignore-submodules=none"),
    ("ls-files", "-v", "-z", "--full-name"),
    ("rev-parse", "--verify", "-q", "HEAD^{commit}"),
    ("rev-parse", "--symbolic-full-name", "HEAD"),
    ("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)"),
    ("rev-parse", "--git-path", "index"),
    ("rev-parse", "--show-toplevel"),
)


def _tagged_paths(listing: str, width: int) -> Optional[list[tuple[str, str]]]:
    """``(tag, path)`` of each ``-z`` record ``<tag of width chars> <path>``, or None when one is malformed."""
    out: list[tuple[str, str]] = []
    for rec in listing.split("\0"):
        if not rec:
            continue
        if len(rec) <= width + 1 or rec[width] != " ":
            return None
        out.append((rec[:width], rec[width + 1:]))
    return out


def git_listed_paths(status: str, content_dirty: Iterable[str], flags: str) -> Optional[list[str]]:
    """Paths a git snapshot hashes: every path in the ``git status --porcelain=v1 -z --no-renames`` listing ``status``,
    every ``content_dirty`` path (`raw_content_dirty`), plus every `ls-files -v -z` ``flags`` entry tagged other than
    ``H`` (``assume-unchanged``, ``skip-worktree``: hidden from both). None (fail closed) when a listing is
    malformed."""
    entries, hidden = _tagged_paths(status, 2), _tagged_paths(flags, 1)
    if entries is None or hidden is None:
        return None
    return sorted({path for _, path in entries} | set(content_dirty) | {path for tag, path in hidden if tag != "H"})


_REGULAR_MODES = ("100644", "100755")


def diff_files_records(raw: str) -> Optional[list[tuple[str, str]]]:
    """``(index_oid, path)`` of each `diff-files --raw --no-abbrev -z` record, the oid empty unless both modes are the
    same regular-file mode and `hash-object --stdin-paths` can read the path back verbatim (no newline or carriage
    return, no leading quote); None (fail closed) when the listing is malformed."""
    fields = raw.split("\0")
    if fields[-1] != "" or len(fields) % 2 == 0:
        return None
    out: list[tuple[str, str]] = []
    for meta, path in zip(fields[0:-1:2], fields[1:-1:2], strict=True):
        parts = meta.split(" ")
        if len(parts) != 5 or not parts[0].startswith(":") or not path:
            return None
        old_mode, new_mode, old_oid = parts[0][1:], parts[1], parts[2]
        plain = (old_mode == new_mode and old_mode in _REGULAR_MODES and "\n" not in path and "\r" not in path
                 and not path.startswith('"'))
        out.append((old_oid if plain else "", path))
    return out


_FILTER_BATCH, _FILTER_BATCH_BYTES = 512, 32 << 20


def _worktree_bytes(top: Path, rel: str) -> Optional[bytes]:
    """Raw bytes of the regular file ``rel`` (never following a final symlink nor blocking on a FIFO), None when it
    cannot be read."""
    try:
        fd = os.open(top / rel, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            return fh.read() if stat.S_ISREG(os.fstat(fh.fileno()).st_mode) else None
    except OSError:
        return None


def _readable_regular(path: Path) -> bool:
    """Whether ``path`` is a regular file this process can open (never following a final symlink)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode)
    finally:
        os.close(fd)


def _checkout_matches(top: Path, batch: list[tuple[str, str, bytes]]) -> Optional[set[str]]:
    """Paths of ``batch`` (``(index_oid, path, raw bytes)``) whose raw bytes equal git's checkout of that blob
    (`cat-file --filters --batch`: smudge, eol, ``ident``, encoding). A fresh random object name after each request
    answers ``missing`` and delimits the replies (the reply header's size is the unfiltered one); None (fail closed:
    the git state is unreadable) when git exits non-zero or replies malformed."""
    token = secrets.token_hex(20)
    stdin = "".join(f"{oid} {path}\n{token} -\n" for oid, path, _ in batch).encode("utf-8", "surrogateescape")
    proc = facade()._git_ro(top, ["cat-file", "--filters", "--batch"], timeout=60, text=False, input_bytes=stdin)
    replies = proc.stdout.split(f"{token} missing\n".encode())
    if proc.returncode != 0 or len(replies) != len(batch) + 1 or replies[-1]:
        return None
    same: set[str] = set()
    for (oid, path, data), reply in zip(batch, replies[:-1], strict=True):
        header, _, body = reply.partition(b"\n")
        size = header.removeprefix(f"{oid} blob ".encode())
        if size == header or not size.isdigit():
            return None
        if body == data + b"\n":
            same.add(path)
    return same


def checkout_identical(top: Path, check: Iterable[tuple[str, str]]) -> Optional[set[str]]:
    """Paths of ``check`` (``(index_oid, path)``) whose raw working-tree bytes equal git's checkout of the index blob,
    compared in batches of `_FILTER_BATCH` paths or `_FILTER_BATCH_BYTES` bytes. Unreadable paths and paths
    `cat-file --batch` would mangle (leading or trailing whitespace) never match (fail closed); None when a
    `_checkout_matches` batch fails."""
    same: set[str] = set()
    batch: list[tuple[str, str, bytes]] = []
    size = 0
    for oid, path in check:
        data = None if path != path.strip(" \t") else _worktree_bytes(top, path)
        if data is None:
            continue
        batch.append((oid, path, data))
        size += len(data)
        if len(batch) >= _FILTER_BATCH or size >= _FILTER_BATCH_BYTES:
            matched = _checkout_matches(top, batch)
            if matched is None:
                return None
            same |= matched
            batch, size = [], 0
    last = _checkout_matches(top, batch) if batch else set()
    return None if last is None else same | last


def raw_content_dirty(top: Path, records: list[tuple[str, str]]) -> Optional[list[str]]:
    """`diff_files_records` paths whose raw working-tree bytes may differ from the index: every one without an oid or
    not a readable regular file (the caller fingerprints it), plus each whose `git hash-object --no-filters` blob
    differs from it and whose bytes also differ from git's checkout of it (`checkout_identical`: a clean normalized
    CRLF file); stale stat data alone is no change. None (fail closed: the git state is unreadable) when hash-object
    or cat-file exits non-zero or answers malformed."""
    check = [(oid, path) for oid, path in records if oid and _readable_regular(top / path)]
    hashable = {path for _, path in check}
    dirty = [path for _, path in records if path not in hashable]
    if not check:
        return dirty
    stdin = "".join(f"{path}\n" for _, path in check).encode("utf-8", "surrogateescape")
    proc = facade()._git_ro(top, ["hash-object", "--no-filters", "--stdin-paths"], timeout=60, input_bytes=stdin)
    hashed = proc.stdout.split("\n")
    if proc.returncode != 0 or len(hashed) != len(check) + 1 or hashed[-1]:
        return None
    differ = [(oid, path) for (oid, path), raw_oid in zip(check, hashed[:-1], strict=True) if raw_oid != oid]
    same = checkout_identical(top, differ)
    return None if same is None else [*dirty, *(path for _, path in differ if path not in same)]


def racy_paths(top: Path, tracked: Iterable[str], since: int) -> list[str]:
    """Tracked paths whose live ctime is in second ``since`` or later (or cannot be read): git compares whole-second
    ctimes, so a same-size rewrite restoring the mtime within the cached ctime second never shows up in `git status`.
    A live ctime is never older than the cached one, so every path whose cached ctime is in that window is here, and a
    write during the probe to any other path moves its ctime past the cached second (or into this list)."""
    racy: list[str] = []
    for rel in tracked:
        try:
            if os.lstat(top / rel).st_ctime_ns < since * 10**9:
                continue
        except OSError:
            pass
        racy.append(rel)
    return racy


def _git_snapshot(root: Path, state: dict[str, Any], since: int) -> dict[str, tuple[Any, ...]]:
    """Fill ``state``'s git keys from `_GIT_STATE_PROBES` and the git dirs; returns the fingerprint of every
    `git_listed_paths` and `racy_paths` path (keyed from the top level). Sets ``inventory_error`` (and hashes nothing)
    when git fails or either set is past `MAX_SCAN_FILES`."""
    procs = [facade()._git_ro(root, list(args), timeout=60) for args in _GIT_STATE_PROBES]
    status, stat_dirty, flags, head, head_ref, refs, index, top = (p.stdout for p in procs)
    records = diff_files_records(stat_dirty)
    own, common = git_dir(root), git_common_dir(root)
    index, top = index.removesuffix("\n"), top.removesuffix("\n")
    if any(p.returncode != 0 for p in procs) or records is None or own is None or common is None or not index or not top:
        state["inventory_error"] = GIT_STATE_UNREADABLE
        return {}
    content_dirty = raw_content_dirty(Path(top), records)
    listed = None if content_dirty is None else git_listed_paths(status, content_dirty, flags)
    if listed is None:
        state["inventory_error"] = GIT_STATE_UNREADABLE
        return {}
    try:
        state["git_meta"] = git_meta_snapshot((own, common))
    except OSError:
        state["inventory_error"] = GIT_STATE_UNREADABLE
        return {}
    state.update(git_status=status, head=(head, head_ref), git_refs=refs, git_index=path_fingerprint(root / index))
    if len(listed) > MAX_SCAN_FILES:
        state["inventory_error"] = GIT_LISTING_CAPPED
        return {}
    tracked = {path for _, path in _tagged_paths(flags, 1) or ()}.difference(listed)
    racy = racy_paths(Path(top), sorted(tracked), since)
    if len(racy) > MAX_SCAN_FILES:
        state["inventory_error"] = GIT_RACY_CAPPED
        return {}
    return {rel: path_fingerprint(Path(top) / rel) for rel in [*listed, *racy]}


def snapshot_probe_state(root: Path, watch_paths: list[str], is_git: bool, racy_since: Optional[int] = None
                         ) -> dict[str, Any]:
    """Read-only snapshot. Git: status, ``HEAD``, refs, the index file, the git dirs (`git_meta_snapshot`), the
    paths status lists, `diff-files` lists with changed raw bytes or flags hide (`git_listed_paths`) and the tracked files changed since second ``racy_since``
    (default: the previous second; `racy_paths`), never every tracked file. Non-git: every path of the bounded
    `read_only_probe_files` walk. Both: every ``watch_paths`` file, in ``watched`` (keyed from ``root``) apart from
    ``files`` (keyed from the git top level) so a nested ``root`` never lets one path's fingerprint replace another's."""
    state: dict[str, Any] = {"git_status": None, "git_index": None, "head": None, "git_refs": None, "git_meta": None,
                             "files": {}, "watched": {}, "truncated": False, "inventory_error": None}
    watched, state["truncated"] = watched_files(root, watch_paths)
    state["watched"] = {rel: path_fingerprint(root / rel) for rel in watched}
    if is_git:
        listed = _git_snapshot(root, state, int(time.time()) - 1 if racy_since is None else racy_since)
    else:
        inventory, capped = read_only_probe_files(root)
        state["inventory_error"] = NON_GIT_INVENTORY_CAPPED if capped else None
        listed = {rel: path_fingerprint(root / rel) for rel in inventory}
    state["files"] = listed
    state["unreadable"] = sorted({rel for key in ("files", "watched") for rel, fp in state[key].items()
                                  if fp[0] == "error"})
    return state


_STATE_LABELS = (("git_status", "git status"), ("git_index", "git index"), ("head", "HEAD"), ("git_refs", "git refs"),
                 ("git_meta", "git metadata"))


def probe_state_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    changes = [label for key, label in _STATE_LABELS if before[key] != after[key]]
    changed: set[str] = set()
    for key in ("files", "watched"):
        a, b = before[key], after[key]
        changed.update(rel for rel in {*a, *b} if a.get(rel) != b.get(rel))
    return changes + sorted(changed)


def probe_digest(res: dict[str, Any]) -> tuple[Any, ...]:
    return res["exit_code"], res["stdout_sha256"], res["stderr_sha256"]


# A `hermes` query in a home that never installed its default plugins makes Hermes's boot spawn a detached installer
# (its own session) that keeps writing under that home after the query exits, racing the probe's own cleanup.
PROBE_ENV = {"PYTHONDONTWRITEBYTECODE": "1", "HERMES_DISABLE_LAZY_INSTALLS": "1"}


def run_read_only_probe(root: Path, command: str, watch: list[str], is_git: bool, timeout: int,
                        session: Optional[EnvSession] = None, cache_vars: Optional[Mapping[str, str]] = None,
                        opt_outs: Collection[str] = ()) -> dict[str, Any]:
    """Run ``command`` twice (in ``session``, with `PROBE_ENV`, the resolved ``cache_env`` ``cache_vars`` and every
    ``opt_outs`` name unset) between host-side snapshots; a query must succeed, change nothing and answer identically."""
    env = without_opt_outs(minimal_subprocess_env({**(cache_vars or {}), **PROBE_ENV}), opt_outs)
    # One `racy_paths` second for all three snapshots, a second before the first: the filesystem clock may lag
    # `time.time()` by under a second (shortcut: a larger skew is unguarded; compare git's cached ctimes if it matters).
    since = int(time.time()) - 1
    s0 = snapshot_probe_state(root, watch, is_git, since)
    if s0["inventory_error"] == GIT_RACY_CAPPED:  # a fresh large checkout: wait until its ctime seconds are past
        time.sleep(2 - time.time() % 1)
        since = int(time.time()) - 1
        s0 = snapshot_probe_state(root, watch, is_git, since)
    r1 = session_command(session, command, root, timeout, env, opt_outs)
    s1 = snapshot_probe_state(root, watch, is_git, since)
    r2 = session_command(session, command, root, timeout, env, opt_outs)
    s2 = snapshot_probe_state(root, watch, is_git, since)
    reasons = [f"{label} {'timed out' if r['timed_out'] else 'exited ' + str(r['exit_code'])}"
               for label, r in (("run 1", r1), ("run 2", r2)) if not r["ok"]]
    changes = {"run_1": probe_state_changes(s0, s1), "run_2": probe_state_changes(s0, s2)}
    for label, changed in changes.items():
        if changed:
            reasons.append(f"{label.replace('_', ' ')} changed {', '.join(changed[:5])}")
    if any(s["truncated"] for s in (s0, s1, s2)):
        reasons.append(f"watch_paths scan exceeded {facade()._MAX_LIVE_SCAN} entries or hit an unreadable directory; "
                       "unlisted watched paths are unverifiable")
    unreadable = sorted({rel for s in (s0, s1, s2) for rel in s["unreadable"]})
    if unreadable:
        reasons.append(f"could not read {', '.join(unreadable[:5])}; unreadable paths are unverifiable")
    reasons += dict.fromkeys(s["inventory_error"] for s in (s0, s1, s2) if s["inventory_error"])
    diverged = probe_digest(r1) != probe_digest(r2)
    if diverged:
        reasons.append("the two runs returned different exit codes or output")
    return {"command": command, "ok": not reasons, "reasons": reasons, "state_changes": changes,
            "output_diverged": diverged, "runs": [r1, r2]}


def _probe_plan(feature_map: list[Any]) -> list[tuple[dict[str, Any], str]]:
    """``(feature, command)`` of every `read_only: true` feature command, in order."""
    return [(f, c) for f in feature_map if isinstance(f, dict) and f.get("read_only") is True
            for c in str_list(f.get("commands"))]


def read_only_commands(feature_map: list[Any]) -> list[str]:
    """Every command `run_read_only_probes` would run for ``feature_map``."""
    return [command for _, command in _probe_plan(feature_map)]


def run_read_only_probes(
    repo_path: str | Path, *, feature_map: Optional[list[Any]] = None, timeout: int = DEFAULT_HOOK_TIMEOUT,
    approval_key: Optional[str] = None, approval: Optional[dict[str, Any]] = None,
    runner_session: Optional[EnvSession] = None, cache_env: Optional[Mapping[str, str]] = None,
    cache_root: Optional[str] = None, cache_env_opt_outs: Optional[Collection[str]] = None,
    slotted_cache_env: Optional[Collection[str]] = None,
) -> dict[str, Any]:
    """Verify every `read_only: true` feature command is a pure query: each runs twice, must exit 0 both times,
    leave the `snapshot_probe_state` (git state, listed and `watch_paths` files) untouched, and return the same
    `(exit_code, stdout_sha256, stderr_sha256)`. ``ok`` is False on any violation. Fails closed
    (`HarnessApprovalError`, nothing run) unless the owner approved every command and the active ``runtime`` (see
    `run_harness_hooks`); commands run in ``runner_session`` or ONE session of that runtime, while every snapshot
    stays on the host. ``cache_env`` (default: the manifest's effective one) resolves below the caller's
    ``cache_root`` (shared with setup and hooks), else its own `cache_root_scope` root, whose fallback warning lands
    in ``warnings``, validated with its ``slotted_cache_env`` slots (default: the manifest's when ``cache_env`` is
    too). Every ``cache_env_opt_outs`` name (default: the manifest's) is unset in each probe."""
    root = Path(repo_path).expanduser()
    manifest = discover_harness(root)["manifest"]
    fmap = feature_map if feature_map is not None else str_feature_map(manifest)
    if cache_env is None:
        effective = effective_stack_metadata(manifest)
        cache_env = effective["cache_env"]
        slotted_cache_env = effective["slotted_cache_env"] if slotted_cache_env is None else slotted_cache_env
    if cache_env_opt_outs is None:
        cache_env_opt_outs = effective_cache_env_opt_outs(manifest)
    plan = _probe_plan(fmap)
    verdict = enforce_harness_approval(root, approval=approval, approval_key=approval_key,
                                       read_only_probe_commands=read_only_commands(fmap),
                                       **execution_approval_kwargs(manifest, []))
    is_git = is_git_repo_path(root)
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    try:
        with cache_root_scope(root, cache_env if plan else None, approval_key, verdict, cache_root,
                              slotted=slotted_cache_env) as (
                shared_root, warnings), runner_session_scope(root, manifest, runner_session) as session:
            cache_vars = cache_env_vars(session, cache_env, shared_root, root)
            for feat, command in plan:
                res = {"feature": str(feat.get("id")), **run_read_only_probe(
                    root, command, str_list(feat.get("watch_paths")), is_git, timeout, session, cache_vars,
                    cache_env_opt_outs)}
                results.append(res)
                if not res["ok"]:
                    errors.append(f"Read-only probe for feature {res['feature']!r} command `{command}` is not a pure "
                                  "query: " + "; ".join(res["reasons"]))
    except EnvRunnerError as exc:
        errors.append(owned_session_failure(exc, runner_session))
    except ValueError as exc:  # a cache_env entry resolving outside the cache root: nothing ran
        errors.append(str(exc))
    return {"ok": not errors, "ran": len(results), "passed": sum(1 for r in results if r["ok"]),
            "results": results, "errors": errors, "warnings": warnings}
