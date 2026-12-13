"""Read-only git views of committed harness state: committed trees, blobs and texts, frozen-baseline
changes (live symlinks and blob mismatches included), renames, the merge gate and `formal_spec` freshness (`covers`
inventories and digests, `sync_commit` staleness, uncommitted covered changes).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from ...foundation.git_cli import run_git_ro
from ..runtime_parts.git_repo import changed_files, location_free_env, resolve_commit
from ..runtime_parts.fs_primitives import facade, is_real_file_under
from ..schema import (
    COVERED_FILE_MODES, FORMAL_SPEC_META_KEYS, GATE_LIST_KEYS, any_match, concrete_prefix_match, could_prefix_match,
    covered_content_digest, covered_digest_fresh, covered_file_mode, formal_spec_hooks, glob_matches, safe_ref,
    unnormalized_repo_glob, validate_formal_spec_meta,
)


def merge_gate(gate: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """Union of two gate-loosening results for the same base (e.g. before and after hooks ran)."""
    if not later.get("checked"):
        return gate
    merged = dict(gate) if gate.get("checked") else dict(later)
    for key in (*GATE_LIST_KEYS, "findings"):
        # `loosened_journeys` entries are `{hook, journey, reason}` objects: deduplicate them by canonical JSON.
        items = [*(gate.get(key) or []), *(later.get(key) or [])]
        merged[key] = list({(json.dumps(i, sort_keys=True), 1) if isinstance(i, dict) else (i, 0): i
                            for i in items}.values())
    merged["watched_file_changes"] = sorted({*(gate.get("watched_file_changes") or []),
                                             *(later.get("watched_file_changes") or [])})
    merged["visual_baseline_changes"] = merge_baseline_changes(
        list(gate.get("visual_baseline_changes") or []), list(later.get("visual_baseline_changes") or [])
    )
    merged["loosened"] = bool(merged["findings"])
    return merged


def audit_formal_invariants(
    root: Path,
    hooks: Iterable[Any],
    *,
    files: list[str],
    harness_base: Optional[str],
    harness_base_source: Optional[str],
    is_git: bool,
) -> dict[str, Any]:
    """Read-only `formal_spec` drift: dead `covers` globs, unresolved `sync_commit`s, and specs whose covered files
    changed since `sync_commit` (or the harness base when omitted). Dead covers, unresolved `sync_commit`s and stale
    required specs are blocking ``errors``; a stale optional spec is a ``warnings`` entry. Every git probe is
    `_git_ro`. ``stale_invariants`` mirrors ``stale_formal_specs`` for wire compatibility."""
    stale: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        "checked": False,
        "invariants": [],
        "dead_cover_globs": [],
        "unresolved_sync_commits": [],
        "stale_invariants": stale,
        "stale_formal_specs": stale,
        "errors": [],
        "warnings": [],
        "manifest_errors": [],
    }
    invariants = formal_spec_hooks(hooks)
    if not invariants:
        return result
    result["checked"] = True
    changed_cache: dict[str, list[str]] = {}
    hidden_probe: dict[str, Optional[list[str]]] = {}
    cover_globs = [c.strip() for h in invariants for c in h["covers"]]
    for hook in invariants:
        _audit_one_formal_hook(root, hook, cover_globs, files, harness_base, harness_base_source, is_git,
                               changed_cache, hidden_probe, result)
    return result


def _audit_one_formal_hook(root: Path, hook: dict[str, Any], cover_globs: list[str], files: list[str],
                           harness_base: Optional[str], harness_base_source: Optional[str], is_git: bool,
                           changed_cache: dict[str, list[str]], hidden_probe: dict[str, Optional[list[str]]],
                           result: dict[str, Any]) -> None:
    """Record one `formal_spec` hook's entry, dead `covers` globs and freshness in ``result``. A declared
    `covered_sha256` alone decides freshness (its `sync_commit` is provenance only and never resolved)."""
    name = str(hook.get("name") or "").strip()
    covers = [c.strip() for c in hook["covers"]]
    raw_sync = hook.get("sync_commit")
    declared = raw_sync.strip() if isinstance(raw_sync, str) and raw_sync.strip() else None
    covered = covered_inventory(root, covers, files, is_git, hidden_probe)
    entry: dict[str, Any] = {
        "name": name, "covers": covers, "sync_commit": declared, "sync_source": None, "base_commit": None,
        "changed_files": [], "optional": bool(hook.get("optional", False)), "status": "unchecked",
        "covered_sha256": hook.get("covered_sha256"),
        "live_covered_sha256": None if covered is None else live_covered_digest(root, covered),
    }
    result["invariants"].append(entry)
    for glob in covers:
        if not any(glob_matches(glob, f) for f in files):
            result["dead_cover_globs"].append({"hook": name, "glob": glob})
            result["errors"].append(f"formal_spec {name!r} covers glob `{glob}` matches no files")
    if entry["covered_sha256"] is not None:
        _digest_freshness(result, entry, covered or [])
        return
    sha = _formal_entry_base(root, entry, harness_base, harness_base_source, is_git, result)
    if sha is None:
        return
    if sha not in changed_cache:
        changed_cache[sha] = covered_worktree_changes(root, sha, cover_globs, files, hidden_probe, result)
    hits = [p for p in changed_cache[sha] if any_match(covers, p)]
    entry["changed_files"] = hits
    entry["status"] = "stale" if hits else "in_sync"
    if hits:
        _record_stale(result, entry)


def _digest_freshness(result: dict[str, Any], entry: dict[str, Any], covered: list[str]) -> None:
    fresh = covered_digest_fresh(entry["covered_sha256"], entry["live_covered_sha256"])
    entry.update(sync_source="covered_sha256", status="in_sync" if fresh else "stale",
                 changed_files=[] if fresh else covered)
    if not fresh:
        _record_stale(result, entry)


def covered_inventory(root: Path, covers: list[str], files: list[str], is_git: bool,
                      cache: dict[str, Optional[list[str]]]) -> Optional[list[str]]:
    """The live paths ``covers`` matches (`live_inventory`, listed once per audit in ``cache``)."""
    if "inventory" not in cache:
        cache["inventory"] = live_inventory(root, files, is_git)
    inventory = cache["inventory"]
    return None if inventory is None else [p for p in inventory if any_match(covers, p)]


def _record_stale(result: dict[str, Any], entry: dict[str, Any]) -> None:
    result["stale_formal_specs"].append({k: entry[k] for k in ("name", "sync_commit", "sync_source", "covers",
                                                               "changed_files", "optional")})
    stale_formal_spec_message(result, entry)


def live_inventory(root: Path, files: list[str], is_git: bool) -> Optional[list[str]]:
    """Every tracked + untracked non-ignored path present on disk (`lexists`, so a dangling symlink counts) for
    `covered_sha256`; a non-git tree uses ``files``. None when `git ls-files` fails (digests fail closed)."""
    if not is_git:
        return sorted(files)
    proc = facade()._git_ro(root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], timeout=60)
    if proc.returncode != 0:
        return None
    return sorted({rel for rel in proc.stdout.split("\0") if rel and os.path.lexists(root / rel)})


def live_covered_digest(root: Path, covered: list[str]) -> Optional[str]:
    """`covered_content_digest` of the live ``covered`` paths; None (fail closed) when any one is reached through a
    symlinked directory, is not a regular file or symlink, or cannot be read."""
    entries: list[tuple[str, str, str]] = []
    for rel in covered:
        entry = live_covered_entry(root, rel)
        if entry is None:
            return None
        entries.append(entry)
    return covered_content_digest(entries)


def live_covered_entry(root: Path, rel: str) -> Optional[tuple[str, str, str]]:
    if not is_real_file_under(root, rel, leaf=lambda mode: covered_file_mode(mode) is not None):
        return None
    path = root / rel
    try:
        if covered_file_mode(os.lstat(path).st_mode) == "120000":
            return rel, "120000", hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
        # O_NOFOLLOW / O_NONBLOCK: a path swapped for a symlink or FIFO after `lstat` never blocks or escapes.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            mode = covered_file_mode(os.fstat(fh.fileno()).st_mode)
            return None if mode is None else (rel, mode, hashlib.sha256(fh.read()).hexdigest())
    except OSError:
        return None


def _formal_entry_base(root: Path, entry: dict[str, Any], harness_base: Optional[str],
                       harness_base_source: Optional[str], is_git: bool, result: dict[str, Any]) -> Optional[str]:
    """The commit ``entry`` is compared against: its resolved `sync_commit`, else the harness base; None when it
    cannot be checked (an unresolved `sync_commit` is recorded as a blocking error)."""
    declared = entry["sync_commit"]
    if declared is not None:
        ref = safe_ref(declared)
        sha = resolve_commit(root, ref) if is_git and ref else None
        if not sha:
            entry["status"] = "unresolved"
            result["unresolved_sync_commits"].append({"name": entry["name"], "sync_commit": declared})
            msg = f"formal_spec {entry['name']!r} sync_commit `{declared}` does not resolve to a commit"
            result["errors"].append(msg)
            result["manifest_errors"].append(msg)
            return None
        entry.update(sync_source="sync_commit", base_commit=sha)
        return sha
    if is_git and harness_base:
        entry.update(sync_commit=harness_base, sync_source=harness_base_source, base_commit=harness_base)
        return harness_base
    return None


def covered_worktree_changes(
    root: Path, sha: str, covers: list[str], files: list[str], probe: dict[str, Optional[list[str]]],
    result: dict[str, Any],
) -> list[str]:
    """Files changed since ``sha`` plus covered hidden-flag paths whose working tree differs. Exec-bit edits count
    even under `core.filemode=false`. When the `diff`, `status` or `ls-files -v` probe fails, every inventoried
    file counts as changed so required specs fail closed."""
    failed: list[str] = []
    changed = changed_files(root, sha, include_harness_dir=True, trust_filemode=True, failed=failed)
    if failed:
        result["warnings"].append(f"{' and '.join(failed)} failed; every covered file is treated as changed")
        changed = [*changed, *files]
    if "hidden" not in probe:
        probe["hidden"] = hidden_worktree_paths(root)
        if probe["hidden"] is None:
            result["warnings"].append("git ls-files -v failed; every covered file is treated as changed "
                                      "(assume-unchanged / skip-worktree edits are unverifiable)")
    hidden = probe["hidden"]
    extra = files if hidden is None else hidden_changes(root, sha, hidden, covers)
    return sorted({*changed, *extra})


def hidden_worktree_paths(root: Path) -> Optional[list[str]]:
    """Tracked paths whose working-tree edits `git status` hides: any `ls-files -v` tag other than `H` (lowercase
    = `assume-unchanged`, `S` = `skip-worktree`); None when the probe fails."""
    proc = facade()._git_ro(root, ["ls-files", "-v", "-z"], timeout=60)
    if proc.returncode != 0:
        return None
    return [rec[2:] for rec in proc.stdout.split("\0") if len(rec) > 2 and rec[0] != "H"]


def worktree_differs(root: Path, sha: str, rel: str) -> bool:
    """True unless ``rel``'s working-tree state (missing / symlink / bytes / exec bit) provably equals its blob at ``sha``;
    any unreadable path or symlinked ancestor fails closed as changed."""
    path = root / rel
    proc = facade()._git_ro(root, ["ls-tree", "-z", sha, "--", rel])
    if proc.returncode != 0:
        return True
    entry = next((r for r in proc.stdout.split("\0") if r.partition("\t")[2] == rel), None)
    if entry is None:
        return os.path.lexists(path)
    mode, _, oid = entry.partition("\t")[0].split(" ")
    blob = run_git_ro(["cat-file", "blob", oid], cwd=root, text=False, timeout=60, capture_errors=True)
    if blob.returncode != 0:
        return True
    try:
        if mode == "120000":
            return not is_real_file_under(root, rel, leaf=stat.S_ISLNK) \
                or os.fsencode(os.readlink(path)) != blob.stdout
        if mode in ("100644", "100755"):
            return not is_real_file_under(root, rel) or path.read_bytes() != blob.stdout \
                or bool(os.lstat(path).st_mode & stat.S_IXUSR) != (mode == "100755")
    except OSError:
        return True
    return True


def hidden_changes(root: Path, sha: str, hidden: list[str], covers: list[str]) -> list[str]:
    """Covered `assume-unchanged` / `skip-worktree` paths whose working tree differs from ``sha`` (fail closed)."""
    return [rel for rel in hidden if any_match(covers, rel) and worktree_differs(root, sha, rel)]


def stale_formal_spec_message(result: dict[str, Any], entry: dict[str, Any]) -> None:
    files = ", ".join(entry["changed_files"][:5])
    if entry["sync_source"] == "covered_sha256":
        live = entry["live_covered_sha256"]
        msg = (f"Stale {'optional' if entry['optional'] else 'required'} formal_spec {entry['name']!r}: covered "
               f"file(s) no longer match covered_sha256 {str(entry['covered_sha256'])[:12]}: {files}; "
               + (f"re-prove it and set covered_sha256 to {live}" if live else
                  "a covered path is unlistable, unreadable or not a regular file or symlink"))
        result["warnings" if entry["optional"] else "errors"].append(msg)
        return
    since = str(entry["sync_commit"] or "")[:12]
    if entry["optional"]:
        result["warnings"].append(
            f"Stale optional formal_spec {entry['name']!r}: covered file(s) changed since sync_commit {since}: {files}"
        )
    else:
        result["errors"].append(
            f"Stale required formal_spec {entry['name']!r}: covered file(s) changed since sync_commit {since}: "
            f"{files}; re-prove it and bump sync_commit"
        )


def changed_status(root: Path, base_sha: Optional[str]) -> dict[str, str]:
    """path -> `A`/`M`/`D`/`T` for commits ``base_sha..HEAD`` plus the working tree (read-only probes)."""
    committed = _committed_status(root, base_sha)
    return _merge_status(committed, _worktree_status(root))


def _committed_status(root: Path, base_sha: Optional[str]) -> dict[str, str]:
    """path -> status letter for commits ``base_sha..HEAD`` (empty without a base or when the diff fails)."""
    out: dict[str, str] = {}
    if not base_sha:
        return out
    proc = facade()._git_ro(root, ["diff", "--name-status", "-z", "--no-renames", base_sha, "HEAD"], timeout=60)
    if proc.returncode == 0:
        parts = proc.stdout.split("\0")
        for status, path in zip(parts[0::2], parts[1::2], strict=False):
            if path:
                out[path] = status[:1]
    return out


def _worktree_status(root: Path) -> dict[str, str]:
    """path -> `A`/`D`/`M` for staged, unstaged and untracked working-tree changes."""
    proc = facade()._git_ro(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"], timeout=60)
    worktree: dict[str, str] = {}
    if proc.returncode != 0:
        return worktree
    for rec in proc.stdout.split("\0"):
        if len(rec) <= 3:
            continue
        xy, path = rec[:2], rec[3:]
        status = "A" if xy == "??" or "A" in xy else ("D" if "D" in xy else "M")
        prior = worktree.get(path)
        # A staged deletion plus an untracked/re-added file at the same path replaces an existing file.
        worktree[path] = status if prior is None or prior == status else "M"
    return worktree


def _merge_status(committed: dict[str, str], worktree: dict[str, str]) -> dict[str, str]:
    """Fold working-tree statuses into the committed ones (``committed`` is updated in place and returned)."""
    out = committed
    for path, status in worktree.items():
        prior = out.get(path)
        if prior == "A" and status == "D":
            out.pop(path)  # added after the base and deleted again: no net change to a frozen baseline
        elif prior == "A" or prior is None:
            out[path] = prior or status
        else:
            out[path] = "M" if status == "A" else status
    return out


def existed_at(root: Path, ref: str, path: str) -> bool:
    return facade()._git_ro(root, ["cat-file", "-e", f"{ref}:{path}"]).returncode == 0


def git_blob_oid(data: bytes, oid_len: int) -> str:
    algo = hashlib.sha256 if oid_len == 64 else hashlib.sha1
    return algo(b"blob %d\0" % len(data) + data).hexdigest()


def committed_tree(root: Path, ref: str) -> Optional[dict[str, tuple[str, str]]]:
    """Every committed blob at ``ref`` (path -> ``(mode, oid)``), or None when the tree cannot be read."""
    proc = facade()._git_ro(root, ["ls-tree", "-r", "-z", "--full-tree", ref], timeout=60)
    if proc.returncode != 0:
        return None
    tree: dict[str, tuple[str, str]] = {}
    for rec in proc.stdout.split("\0"):
        meta, sep, rel = rec.partition("\t")
        fields = meta.split(" ")
        if sep and len(fields) == 3 and fields[1] == "blob":
            tree[rel] = (fields[0], fields[2])
    return tree


def committed_covered_digest(root: Path, ref: str, covers: list[str]) -> tuple[Optional[str], list[str]]:
    """``(covered_content_digest, covered paths)`` of the committed tree at ``ref`` (`ls-tree` + one
    `cat-file --batch`, read-only); the digest is None (fail closed) when the tree or a blob cannot be read or a
    covered entry is not a regular-file or symlink blob (e.g. a submodule)."""
    proc = facade()._git_ro(root, ["ls-tree", "-r", "-z", "--full-tree", ref], timeout=60)
    if proc.returncode != 0:
        return None, []
    rows: list[tuple[str, str, str, str]] = []
    for rec in proc.stdout.split("\0"):
        meta, sep, rel = rec.partition("\t")
        fields = meta.split(" ")
        if sep and len(fields) == 3 and any_match(covers, rel):
            rows.append((rel, fields[0], fields[1], fields[2]))
    covered = sorted(rel for rel, *_ in rows)
    if any(kind != "blob" or mode not in COVERED_FILE_MODES for _, mode, kind, _ in rows):
        return None, covered
    blobs = cat_file_blobs(root, [oid for *_, oid in rows])
    if blobs is None:
        return None, covered
    return covered_content_digest((rel, mode, hashlib.sha256(blobs[oid]).hexdigest())
                                  for rel, mode, _, oid in rows), covered


def cat_file_blobs(root: Path, oids: list[str]) -> Optional[dict[str, bytes]]:
    """oid -> content of every blob in ``oids`` via one `git cat-file --batch`; None when any is missing, not a
    blob, or the output does not parse exactly."""
    unique = list(dict.fromkeys(oids))
    if not unique:
        return {}
    proc = facade().run_git(["--no-optional-locks", "cat-file", "--batch"], cwd=root, text=False, timeout=60,
                            input_text="".join(f"{oid}\n" for oid in unique).encode(), capture_errors=True,
                            env=location_free_env())
    if proc.returncode != 0:
        return None
    data: bytes = proc.stdout
    out: dict[str, bytes] = {}
    pos = 0
    for oid in unique:
        nl = data.find(b"\n", pos)
        header = data[pos:nl].split(b" ") if nl >= 0 else []
        if len(header) != 3 or header[0] != oid.encode() or header[1] != b"blob" or not header[2].isdigit():
            return None
        end = nl + 1 + int(header[2])
        if data[end:end + 1] != b"\n":
            return None
        out[oid] = data[nl + 1:end]
        pos = end + 1
    return out if pos == len(data) else None


def live_regular_oid(root: Path, rel: str, oid_len: int) -> Optional[str]:
    """Git blob hash of the live file at ``rel`` when every ancestor is a real directory and the leaf a real
    regular file (`lstat`, never following a symlink); None otherwise."""
    cur = root
    parts = rel.split("/")
    try:
        for n, comp in enumerate(parts):
            cur = cur / comp
            mode = os.lstat(cur).st_mode
            if not (stat.S_ISREG(mode) if n == len(parts) - 1 else stat.S_ISDIR(mode)):
                return None
        return git_blob_oid(cur.read_bytes(), oid_len)
    except OSError:
        return None


def live_walk_exposes(base: Path, vprefix: str, globs: list[str]) -> bool:
    """Whether the live tree below the directory ``base`` (read by a checker as ``vprefix``) exposes a path
    matching ``globs``: a file (or file symlink) matching them, or a nested symlink that matches or could lead
    to a match below it. Ordinary directories are only descended into, never matched themselves (an empty
    `cache.png/` is no baseline). Fails closed past `_MAX_LIVE_SCAN` entries."""
    seen = 0
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        sub = os.path.relpath(dirpath, base).replace(os.sep, "/")
        prefix = vprefix if sub == "." else f"{vprefix}/{sub}"
        seen += len(dirnames) + len(filenames)
        if seen > facade()._MAX_LIVE_SCAN:
            return True
        for name in dirnames:
            rel = f"{prefix}/{name}"
            if os.path.islink(os.path.join(dirpath, name)) and (any_match(globs, rel)
                                                                 or could_prefix_match(globs, rel)):
                return True
        for name in filenames:
            rel = f"{prefix}/{name}"
            full = os.path.join(dirpath, name)
            # a file link to a regular file exposes nothing below it (directory links are in ``dirnames``)
            if any_match(globs, rel) or (os.path.islink(full) and not os.path.isfile(full)
                                          and could_prefix_match(globs, rel)):
                return True
    return False


def symlink_breaks_contract(root: Path, real_root: str, rel: str, globs: list[str]) -> bool:
    """Whether the symlink at ``rel`` puts a frozen baseline behind a link: it matches ``globs``, sits at a
    concrete glob directory prefix, or (under a `**` prefix) is a live directory link escaping the repository
    or exposing a path matching ``globs``. Unrelated links stay clean."""
    if any_match(globs, rel) or concrete_prefix_match(globs, rel):
        return True
    if not (could_prefix_match(globs, rel) and os.path.isdir(root / rel)):
        return False
    target = os.path.realpath(root / rel)
    return os.path.commonpath([real_root, target]) != real_root or live_walk_exposes(root / rel, rel, globs)


def live_symlinks(root: Path, globs: list[str]) -> Optional[set[str]]:
    """Every live symlink where a baseline could sit or be reached: one `os.walk` that never follows links,
    skips `.git` and prunes real directories no glob reaches below. None past `_MAX_LIVE_SCAN` (fail closed)."""
    found: set[str] = set()
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        sub = os.path.relpath(dirpath, root).replace(os.sep, "/")
        prefix = "" if sub == "." else f"{sub}/"
        seen += len(dirnames) + len(filenames)
        if seen > facade()._MAX_LIVE_SCAN:
            return None
        keep = []
        for name in dirnames:
            rel = prefix + name
            if os.path.islink(os.path.join(dirpath, name)):
                found.add(rel)
            elif name != ".git" and could_prefix_match(globs, rel):
                keep.append(name)
        dirnames[:] = keep
        found.update(prefix + n for n in filenames if os.path.islink(os.path.join(dirpath, n)))
    return found


def committed_blob_mismatches(root: Path, ref: str, globs: list[str]) -> set[str]:
    """Frozen baselines at ``ref`` that are no longer exactly the committed regular files. Frozen baselines
    must be regular tracked files, never symlinks or reached through one, so this is a fail-closed contract:
    - a glob that is not a normalized repo-relative path (`unnormalized_repo_glob`) is reported itself;
    - every committed regular file (`100644`/`100755`) matching ``globs`` must keep its mode and oid in the
      live index (`ls-files --stage`, read-only; unmerged fails closed) and, when ``HEAD`` moved past ``ref``,
      in the ``HEAD`` tree, and must be a real regular file under real directories on disk whose bytes hash
      to the committed blob (immune to `assume-unchanged`/`skip-worktree`; Git-filtered content fails closed);
    - every symlink at ``ref``, at ``HEAD``, in the live index or on disk (`live_symlinks`) is checked by the
      same rule (`symlink_breaks_contract`), so a link added by the PR, staged, or created by a hook counts
      exactly like a committed one, including for a frozen hook new since ``ref``."""
    bad: set[str] = {g for g in globs if unnormalized_repo_glob(g)}
    globs = [g for g in globs if g not in bad]
    tree = committed_tree(root, ref) if globs else None
    if tree is None:
        return bad
    index = index_entries(root)
    head_sha = facade()._git_ro(root, ["rev-parse", "--verify", "-q", "HEAD^{commit}"]).stdout.strip()
    ref_sha = facade()._git_ro(root, ["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"]).stdout.strip()
    check_head = bool(head_sha) and head_sha != ref_sha
    head = committed_tree(root, "HEAD") if check_head else None
    links = {rel for entries in (tree, head or {}, index or {}) for rel, e in entries.items() if e[0] == "120000"}
    live = live_symlinks(root, globs)
    if live is None:
        bad.add(f"(more than {facade()._MAX_LIVE_SCAN} live entries to scan for symlinks)")
    real_root = os.path.realpath(root)
    bad.update(rel for rel in links | (live or set()) if symlink_breaks_contract(root, real_root, rel, globs))
    baselines = {rel: e for rel, e in tree.items() if e[0] in ("100644", "100755") and any_match(globs, rel)}
    for rel, entry in baselines.items():
        pinned = index is not None and index.get(rel) == entry \
            and (not check_head or (head is not None and head.get(rel) == entry))
        if not pinned or live_regular_oid(root, rel, len(entry[1])) != entry[1]:
            bad.add(rel)
    return bad


def pinned_input_drift(root: Path, ref: str, globs: list[str]) -> bool:
    """Whether the live files matching the journey-pinned ``globs`` may differ from commit ``ref``: any
    `committed_blob_mismatches` (staged, unstaged, hidden, missing or symlinked), a flipped exec bit, or any live
    entry matching them (untracked or ignored included) that ``ref`` lacks. An unreadable probe or a live tree past
    `_MAX_LIVE_SCAN` entries counts as drift (fail closed)."""
    if not globs:
        return False
    tree = committed_tree(root, ref)
    live = _live_matches(root, globs)
    if tree is None or live is None or committed_blob_mismatches(root, ref, globs) or live - set(tree):
        return True
    try:
        return any(bool(os.lstat(root / rel).st_mode & stat.S_IXUSR) != (mode == "100755")
                   for rel, (mode, _) in tree.items() if mode in ("100644", "100755") and any_match(globs, rel))
    except OSError:
        return True


def _live_matches(root: Path, globs: list[str]) -> Optional[set[str]]:
    """Every live non-directory entry (a directory symlink included) matching ``globs``, outside `.git`; one
    `os.walk` that never follows links and prunes directories no glob reaches below. None past `_MAX_LIVE_SCAN`."""
    found: set[str] = set()
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        sub = os.path.relpath(dirpath, root).replace(os.sep, "/")
        prefix = "" if sub == "." else f"{sub}/"
        seen += len(dirnames) + len(filenames)
        if seen > facade()._MAX_LIVE_SCAN:
            return None
        links = [n for n in dirnames if os.path.islink(os.path.join(dirpath, n))]
        found.update(prefix + n for n in [*filenames, *links] if any_match(globs, prefix + n))
        dirnames[:] = [n for n in dirnames if n != ".git" and n not in links and could_prefix_match(globs, prefix + n)]
    return found


def index_entries(root: Path) -> Optional[dict[str, tuple[str, str]]]:
    """Live index entries (path -> ``(mode, oid)``) read with `ls-files --stage` (no refresh, no lock); a path
    with unmerged stages maps to `("unmerged", "")`; None when the index cannot be read."""
    proc = facade()._git_ro(root, ["ls-files", "--stage", "-z"], timeout=60)
    if proc.returncode != 0:
        return None
    out: dict[str, tuple[str, str]] = {}
    for rec in proc.stdout.split("\0"):
        meta, sep, rel = rec.partition("\t")
        fields = meta.split(" ")
        if not sep or len(fields) != 3:
            continue
        out[rel] = (fields[0], fields[1]) if fields[2] == "0" and rel not in out else ("unmerged", "")
    return out


def frozen_baseline_changes(root: Path, frozen: dict[str, list[str]], base_sha: Optional[str]) -> list[dict[str, Any]]:
    """Existing frozen baseline files modified or deleted since ``base_sha`` (committed or in the working tree).
    Baseline files absent from ``base_sha`` (``HEAD`` when no base) are new surfaces, not tampering."""
    if not frozen:
        return []
    status = changed_status(root, base_sha)
    ref = base_sha or "HEAD"
    out: list[dict[str, Any]] = []
    for name, globs in frozen.items():
        hits = sorted({
            *(p for p, st in status.items()
              if any_match(globs, p) and (st != "A" or existed_at(root, ref, p))),
            *committed_blob_mismatches(root, ref, globs),
        })
        if hits:
            out.append({"name": name, "baseline_paths": globs, "changed_files": hits})
    return out


def merge_baseline_changes(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for group in groups:
        for item in group:
            cur = merged.setdefault(item["name"], {**item, "changed_files": []})
            cur["changed_files"] = sorted({*cur["changed_files"], *item["changed_files"]})
    return list(merged.values())


def committed_text(root: Path, sha: str, rel: str, *, strict: bool = False) -> Optional[str]:
    """``rel`` as committed at ``sha``, or None when it is not there. ``strict`` returns None only when
    ``git ls-tree`` proves the path absent: a listed path (or an unreadable tree) whose ``git show`` fails (missing
    promisor object, corrupt pack, I/O error) raises `OSError` instead of reading as absent."""
    proc = facade()._git_ro(root, ["show", f"{sha}:{rel}"])
    if proc.returncode == 0:
        return str(proc.stdout)
    if not strict:
        return None
    listed = facade()._git_ro(root, ["ls-tree", "-z", sha, "--", rel])
    if listed.returncode == 0 and not listed.stdout:
        return None
    raise OSError(f"cannot read {rel} at {sha[:12]}: git show failed for a path the commit lists")


_DIFF_STATUS_RE = re.compile(r"[RC][0-9]{1,3}|[ADMTUXB]")


def parse_committed_renames(stdout: str) -> dict[str, str]:
    """old -> new for every `R<score>` record of a `git diff --name-status -z` stream; ``{}`` when the stream is
    malformed or truncated (fail closed). Other records (one path, two for `C<score>`) are skipped."""
    *tokens, tail = stdout.split("\0")
    if tail:
        return {}
    renames: dict[str, str] = {}
    records = iter(tokens)
    for status in records:
        paths = _diff_record_paths(status, records)
        if paths is None or (status[0] == "R" and paths[0] in renames):
            return {}
        if status[0] == "R":
            renames[paths[0]] = paths[1]
    return renames


def _diff_record_paths(status: str, records: Iterator[str]) -> Optional[list[str]]:
    """The non-empty path(s) following a valid ``status`` token (consumed from ``records``), else None."""
    if not _DIFF_STATUS_RE.fullmatch(status):
        return None
    width = 2 if status[0] in "RC" else 1
    paths = list(itertools.islice(records, width))
    return paths if len(paths) == width and all(paths) else None


def committed_renames(root: Path, base_sha: str) -> dict[str, str]:
    """old -> new for files renamed in commits ``base_sha..HEAD`` (read-only; ``{}`` when the diff fails)."""
    proc = facade()._git_ro(root, ["diff", "-M", "--diff-filter=R", "--name-status", "-z", "--no-relative",
                                   base_sha, "HEAD"], timeout=60)
    return parse_committed_renames(proc.stdout) if proc.returncode == 0 else {}


def formal_spec_findings_at(root: Path, head: str, hook: dict[str, Any],
                             tree: Optional[dict[str, tuple[str, str]]], out: dict[str, Any]) -> None:
    name = str(hook.get("name") or "").strip()
    label = f"formal_spec {name!r}"
    present = {k: hook[k] for k in (*FORMAL_SPEC_META_KEYS, "covered_sha256") if hook.get(k) is not None}
    try:
        meta = validate_formal_spec_meta(present, label)
    except ValueError as exc:
        out["findings"].append(f"{label} at {head[:12]} has invalid metadata: {exc}")
        return
    covers, sync = meta["covers"], meta["sync_commit"]
    if tree is None:
        out["findings"].append(f"{label}: cannot read the tree at {head[:12]}")
        return
    for glob in covers:
        if not any(glob_matches(glob, rel) for rel in tree):
            out["dead_cover_globs"].append({"hook": name, "glob": glob})
            out["findings"].append(f"{label} covers glob `{glob}` matches no file at {head[:12]}")
    if "covered_sha256" in meta:
        digest_findings_at(root, head, name, meta, out)
        return
    sync_sha = resolve_commit(root, sync)
    if not sync_sha:
        out["unresolved_sync_commits"].append({"name": name, "sync_commit": sync})
        out["findings"].append(f"{label} sync_commit `{sync}` does not resolve to a commit")
        return
    proc = facade()._git_ro(root, ["diff", "--name-only", "-z", "--no-renames", sync_sha, head], timeout=60)
    if proc.returncode != 0:
        out["findings"].append(f"{label}: cannot diff {sync_sha[:12]}..{head[:12]}")
        return
    hits = sorted(p for p in proc.stdout.split("\0") if p and any_match(covers, p))
    if hits:
        out["stale_formal_specs"].append({"name": name, "sync_commit": sync_sha, "covers": covers,
                                          "changed_files": hits})
        out["findings"].append(f"Stale required {label}: covered file(s) changed since sync_commit "
                               f"{sync_sha[:12]}: {', '.join(hits[:5])}")


def digest_findings_at(root: Path, head: str, name: str, meta: dict[str, Any], out: dict[str, Any]) -> None:
    """A `covered_sha256` spec at ``head``: stale unless the committed covered tree hashes to it (`sync_commit` is
    provenance only and never resolved)."""
    declared, covers = meta["covered_sha256"], meta["covers"]
    live, covered = committed_covered_digest(root, head, covers)
    if covered_digest_fresh(declared, live):
        return
    out["stale_formal_specs"].append({"name": name, "sync_commit": meta["sync_commit"], "covers": covers,
                                      "changed_files": covered, "covered_sha256": declared,
                                      "live_covered_sha256": live})
    out["findings"].append(
        f"Stale required formal_spec {name!r}: covered file(s) at {head[:12]} no longer match covered_sha256 "
        f"{declared[:12]}: {', '.join(covered[:5])}; "
        + (f"re-prove it and set covered_sha256 to {live}" if live else
           "a covered path is unreadable or not a regular file or symlink"))
