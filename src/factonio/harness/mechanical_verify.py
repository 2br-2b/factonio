"""Mechanical Verification local runner: the zero-LLM Mechanical Verification on a throwaway private alternates-backed clone of an exact
commit."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..foundation.git_cli import clean_git_env
from ..foundation.ports import EnvRunnerError, EnvSession
from ..foundation.validators import validate_full_sha
from ..foundation.vocabulary import HOLDOUT_REDACTED, contains_holdout_reference
from .journey_acceptance import accept_journey_loosening, accepted_digests
from .journey_receipt import journey_receipt_fields
from .approval import HarnessApprovalError, require_harness_approved, resolve_approval_key
from .failure_log import collect_hook_runs, failed_hook_runs, failure_log_fields, with_full_streams
from .read_only_probes import read_only_commands
from .mechanical_checks import (
    classify_scenarios,
    first_output_line,
    harness_flags,
    hook_evidence,
    host_suffix,
    optional_hook_evidence,
    public_error,
    public_gate as _gate,
    remove_temp_dir,
    resolve_holdout_scope,
    supported_kwargs,
)
from .loosening import accepted_head, committed_text, existed_at
from .runtime import (
    CONTAINER_RUNNER,
    ProgressCallback,
    cache_root_scope,
    discover_harness,
    effective_stack_metadata,
    execution_approval_kwargs,
    facade,
    git_common_dir,
    open_runner_session,
    path_is_file,
    resolve_commit,
    resolve_repo,
    run_setup_steps,
    private_clone_setup_error,
    private_clone_snapshot,
    runtime_runner,
    snapshot_cache_env,
    strict_git_probe,
)
from .schema import (
    DEFAULT_HOOK_TIMEOUT,
    DEFAULT_SETUP_TIMEOUT,
    HARNESS_DIR_NAME,
    HARNESS_JSON_NAME,
    VERIFY_MD_NAME,
    format_setup_failure_error,
    normalize_setup_receipt,
    normalize_setup_steps,
    optional_unit_slug,
    safe_ref,
    sanitize_mutation_paths,
    scrub_worktree_paths,
    str_feature_map,
    validate_manifest,
    validate_setup_timeout,
    validate_timeout,
)
from .work_root import (
    WORK_ROOT_WARNING,
    RunDir,
    private_run_dir,
    release_run_dir,
    slot_run_dir,
    work_root_spellings,
)

_SKIPPED_MECHANICAL_CHECKS: dict[str, Any] = {"status": "skipped", "ran": False, "ok": True}
_HARNESS_FLAG_KEYS = ("harness_valid", "doctor_ok", "hooks_ok", "read_only_probes_ok", "formal_specs_in_sync")
_INDEX_LISTING = ["ls-files", "-v", "-z"]
_SETUP_PROBES: tuple[tuple[str, ...], ...] = (
    ("diff", "--name-only", "-z", "HEAD", "--"),
    ("diff", "--cached", "--name-only", "-z", "HEAD", "--"),
    ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored", "--", HARNESS_DIR_NAME),
)
_FAILED_CLOSED = "Mechanical Verification failed closed before Doctor, hooks and read-only probes"
_UNCOMPARABLE_BEFORE_RUN = f"before anything ran (broken git metadata or an unreadable {HARNESS_DIR_NAME}/)"
_GATE_LOOSENED_BEFORE_RUN = (f"The {HARNESS_DIR_NAME}/ gate is loosened vs the base: Mechanical Verification failed "
                             "closed before setup_command, Doctor, hooks and read-only probes")
_NO_HOOKS = ("-c", "core.hooksPath=/dev/null")
PathSpellings = tuple[str, ...]
_Progress = tuple[Optional[ProgressCallback], Optional[str], Optional[Mapping[str, Any]]]  # + approval key, acceptance
MAX_SUBMODULE_SCAN = 50
MAX_LFS_SCAN_FILES = 4000
MAX_LFS_POINTER_PATHS = 20
_GITLINK_MODE = "160000"
_REGULAR_MODES = frozenset({"100644", "100755"})
_LFS_MIN_BYTES, _LFS_MAX_BYTES = 40, 1024
_LFS_VERSION_LINE = "version https://git-lfs.github.com/spec/v1"
_LFS_OID_PREFIX = "oid sha256:"
_LOWER_HEX = frozenset("0123456789abcdef")
_ADVISORY_LISTS = ("submodule_paths", "uninitialized_submodules", "lfs_pointer_paths", "hints")


def _git_toplevel(root: Path) -> bool:
    """True when ``root`` is itself the top of a git work tree (not merely nested inside one)."""
    proc = facade()._git_ro(root, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    try:
        return Path(proc.stdout.strip()).resolve() == root.resolve()
    except OSError:
        return False


def _commit_available(root: Path, sha: str) -> bool:
    return facade()._git_ro(root, ["cat-file", "-e", f"{sha}^{{commit}}"]).returncode == 0


def _scenarios(holdout_dir: Any, *, unit: Optional[str] = None
               ) -> tuple[Optional[list[dict[str, Any]]], tuple[str, ...]]:
    """``(scenarios, hidden)`` from a read-only listing (nothing is executed): an absent directory has no
    scenarios (``[]``); an invalid directory, an unresolvable ``unit`` scope (`resolve_holdout_scope`) or a walk error
    is unclassified (``None``, so Behavior Check is required) and never fails Mechanical Verification itself."""
    if holdout_dir is None or not os.path.lexists(os.path.expanduser(str(holdout_dir))):
        return [], ()
    hidden = tuple(dict.fromkeys([str(holdout_dir), str(Path(holdout_dir).expanduser())]))
    try:
        scope = resolve_holdout_scope(holdout_dir, unit=unit)
    except ValueError:
        return None, hidden
    top: Optional[Path] = scope["scoped_dir"]
    hidden = tuple(dict.fromkeys([*hidden, str(scope["root"]), *([str(top)] if top else [])]))
    if top is None:
        return None, hidden
    scenarios, errors = classify_scenarios(top)
    return (None if errors else scenarios), hidden


def _unpinned_result(root: Path, scenarios: Optional[list[dict[str, Any]]], why: str) -> dict[str, Any]:
    """No exact commit to check out: ``skipped`` when there is no harness to run, else ``fail``."""
    harness_present = bool(discover_harness(root).get("present"))
    result = _base_result(harness_present=False, scenarios=scenarios)
    if harness_present:
        result["mechanical_checks"] = {**_SKIPPED_MECHANICAL_CHECKS, "status": "fail", "ok": False}
        result["public_errors"] = [why]
        result["harness_present"] = True
        result["formal_spec"] = {"status": "fail", "in_sync": False, "checked": False, "errors": []}
    return result


def _pin_failure(root: Path, scenarios: Optional[list[dict[str, Any]]], why: str) -> dict[str, Any]:
    """A real git checkout whose exact commit could not be checked out: always ``fail``, harness or not."""
    result = _base_result(harness_present=bool(discover_harness(root).get("present")), scenarios=scenarios)
    result["mechanical_checks"] = {**_SKIPPED_MECHANICAL_CHECKS, "status": "fail", "ok": False}
    result["public_errors"] = [why]
    result["formal_spec"] = {"status": "fail", "in_sync": False, "checked": False, "errors": []}
    return result


def _base_result(*, harness_present: bool, scenarios: Optional[list[dict[str, Any]]]) -> dict[str, Any]:
    return {
        "ran": False,
        "harness_present": harness_present,
        "mechanical_checks": dict(_SKIPPED_MECHANICAL_CHECKS),
        "formal_spec": {"status": "skipped", "in_sync": True, "checked": False, "hook_count": 0, "stale_count": 0,
                        "errors": []},
        "gate_loosening": {"checked": False, "loosened": False, "findings": []},
        "required_hooks": [],
        "hook_results": [],
        "scenarios": None if scenarios is None else [dict(s) for s in scenarios],
        "changed_files": [],
        "pure_core_globs": [],
        "public_errors": [],
        "setup": normalize_setup_receipt(None),
        "watched_file_changes": [],
        "git_advisories": _unchecked_advisories(),
        "warnings": [],
    }


def _stage_entries(stage_z_stdout: str) -> list[tuple[str, str]]:
    """``(mode, path)`` of every ``git ls-files --stage -z`` entry (``<mode> <oid> <stage>\\t<path>``)."""
    entries: list[tuple[str, str]] = []
    for entry in stage_z_stdout.split("\0"):
        meta, sep, path = entry.partition("\t")
        if sep and path:
            entries.append((meta.split(" ", 1)[0], path))
    return entries


def parse_gitlink_paths(stage_z_stdout: str) -> list[str]:
    """Sorted, deduplicated repo-relative paths whose ``git ls-files --stage -z`` mode is a gitlink (``160000``)."""
    return sorted({path for mode, path in _stage_entries(stage_z_stdout) if mode == _GITLINK_MODE})


def _is_lfs_oid_line(line: str) -> bool:
    digest = line[len(_LFS_OID_PREFIX):]
    return line.startswith(_LFS_OID_PREFIX) and len(digest) == 64 and set(digest) <= _LOWER_HEX


def is_lfs_pointer_bytes(data: bytes) -> bool:
    """True iff ``data`` is an unsmudged Git LFS pointer: 40..1024 bytes of strict UTF-8 whose first line is the
    LFS spec version line and a later line is ``oid sha256:<64 lowercase hex>``."""
    if not isinstance(data, (bytes, bytearray)) or not _LFS_MIN_BYTES <= len(data) <= _LFS_MAX_BYTES:
        return False
    try:
        lines = bytes(data).decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return False
    return lines[0] == _LFS_VERSION_LINE and any(_is_lfs_oid_line(line) for line in lines[1:])


def _sorted_strs(values: Any) -> list[str]:
    return sorted({v for v in values or () if isinstance(v, str) and v})


def _pointer_count(count: Any, paths: list[str]) -> int:
    """``count`` when it is a plain ``int`` above ``len(paths)`` (pointers beyond the kept paths), else ``len(paths)``."""
    return count if type(count) is int and count > len(paths) else len(paths)


def _preview(paths: list[str], limit: int = 5) -> str:
    more = f", +{len(paths) - limit} more" if len(paths) > limit else ""
    return ", ".join(paths[:limit]) + more


def format_git_advisory_hints(advisories: Mapping[str, Any]) -> list[str]:
    """Actionable remediation hints for uninitialized submodules and unsmudged Git LFS pointers (``[]`` when the
    clone was not inspected or neither edge was found)."""
    if advisories.get("checked") is not True:
        return []
    hints: list[str] = []
    uninit = _sorted_strs(advisories.get("uninitialized_submodules"))
    if uninit:
        hints.append(f"Git submodules are not initialized in the offline Mechanical Verification clone ({_preview(uninit)}): "
                     "Mechanical Verification never fetches submodules, so vendor what the failing check needs or make the check "
                     "and setup_command tolerate empty submodule directories.")
    lfs = _sorted_strs(advisories.get("lfs_pointer_paths"))
    if lfs:
        count = _pointer_count(advisories.get("lfs_pointer_count"), lfs)
        at_least = "at least " if advisories.get("lfs_scan_truncated") is True else ""
        hints.append(f"{at_least}{count} tracked file(s) are unsmudged Git LFS pointers in the offline Mechanical Verification clone "
                     f"({_preview(lfs)}): Mechanical Verification never runs git lfs pull, so keep files the failing check reads "
                     "out of LFS or make the check and setup_command skip LFS assets.")
    return hints


def build_git_advisories(*, checked: bool, has_gitmodules: bool, submodule_paths: Sequence[str],
                         uninitialized_submodules: Sequence[str], lfs_pointer_paths: Sequence[str],
                         lfs_pointer_count: int, lfs_scan_truncated: bool) -> dict[str, Any]:
    """The fixed-key ``git_advisories`` summary (deterministic: sorted, deduplicated, at most
    `MAX_LFS_POINTER_PATHS` pointer paths) with its remediation ``hints``."""
    subs = _sorted_strs(submodule_paths)
    lfs = _sorted_strs(lfs_pointer_paths)
    count = _pointer_count(lfs_pointer_count, lfs)
    advisories: dict[str, Any] = {
        "checked": checked is True,
        "submodules_present": has_gitmodules is True or bool(subs),
        "submodule_paths": subs,
        "uninitialized_submodules": _sorted_strs(uninitialized_submodules),
        "lfs_pointers_detected": count > 0,
        "lfs_pointer_paths": lfs[:MAX_LFS_POINTER_PATHS],
        "lfs_pointer_count": count,
        "lfs_scan_truncated": lfs_scan_truncated is True,
    }
    advisories["hints"] = format_git_advisory_hints(advisories)
    return advisories


def _unchecked_advisories() -> dict[str, Any]:
    return build_git_advisories(checked=False, has_gitmodules=False, submodule_paths=(), uninitialized_submodules=(),
                                lfs_pointer_paths=(), lfs_pointer_count=0, lfs_scan_truncated=False)


def _submodule_uninitialized(path: str) -> bool:
    """True unless ``path`` is a real (non-symlink) directory with at least one entry; never follows a symlink."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return True
        with os.scandir(path) as it:
            return next(it, None) is None
    except OSError:
        return True


def _lfs_pointer_at(wt_real: str, rel: str) -> bool:
    """True when the tracked regular file ``rel`` (inside ``wt_real``, no symlink anywhere on its path) is an LFS
    pointer; only files of 40..1024 bytes are opened, and at most 1025 bytes are read."""
    full = os.path.join(wt_real, rel)
    try:
        st = os.lstat(full)
        if not stat.S_ISREG(st.st_mode) or not _LFS_MIN_BYTES <= st.st_size <= _LFS_MAX_BYTES:
            return False
        if os.path.realpath(full) != os.path.normpath(full):
            return False
        fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            return stat.S_ISREG(os.fstat(fh.fileno()).st_mode) and is_lfs_pointer_bytes(fh.read(_LFS_MAX_BYTES + 1))
    except OSError:
        return False


def _detect_git_advisories(wt: Path) -> dict[str, Any]:
    """Bounded, offline, strictly read-only submodule / Git LFS inspection of the freshly checked-out throwaway
    clone ``wt`` (never `git submodule update` or `git lfs pull`); unchecked when git cannot list the index."""
    try:
        # raw bytes: text mode's universal newlines would turn a filename's "\r" into "\n"
        proc = facade()._git_ro(wt, ["ls-files", "--stage", "-z"], timeout=60, text=False)
        listing = proc.stdout.decode("utf-8") if proc.returncode == 0 else None
    except (ValueError, OSError):  # a non-UTF-8 path fails strict decoding
        return _unchecked_advisories()
    if listing is None:
        return _unchecked_advisories()
    gitlinks = parse_gitlink_paths(listing)
    files = sorted({path for mode, path in _stage_entries(listing) if mode in _REGULAR_MODES})
    wt_real = os.path.realpath(wt)
    pointers = [rel for rel in files[:MAX_LFS_SCAN_FILES] if _lfs_pointer_at(wt_real, rel)]
    return build_git_advisories(
        checked=True, has_gitmodules=path_is_file(wt / ".gitmodules"), submodule_paths=gitlinks,
        uninitialized_submodules=[p for p in gitlinks[:MAX_SUBMODULE_SCAN]
                                  if _submodule_uninitialized(os.path.join(wt_real, p))],
        lfs_pointer_paths=pointers, lfs_pointer_count=len(pointers),
        lfs_scan_truncated=len(files) > MAX_LFS_SCAN_FILES)


def symbolic_full_name(root: Path, ref: str) -> str:
    """The full ref name ``ref`` resolves to in ``root`` (e.g. ``refs/remotes/origin/main``), ``""`` for a raw SHA,
    a relative revspec or an ambiguous name (read-only)."""
    proc = facade()._git_ro(root, ["rev-parse", "--symbolic-full-name", ref])
    lines = proc.stdout.split() if proc.returncode == 0 else []
    return lines[0] if len(lines) == 1 else ""


def _clone_git(args: list[str], cwd: Path, timeout: int) -> bool:
    """Run git on the throwaway clone without inherited `git_cli.GIT_LOCATION_ENV_VARS`, so a caller's Git hook
    environment (``GIT_DIR``, ``GIT_WORK_TREE``, ...) can never redirect it to the registered checkout."""
    return facade().run_git(args, cwd=cwd, timeout=timeout, capture_errors=True, env=clean_git_env()).returncode == 0


def _pin_base_ref(wt: Path, base_ref: str, base_sha: str, base_sym: str) -> str:
    """Pin ``base_ref`` inside the throwaway clone (which starts with no refs at all) to the exact ``base_sha``
    resolved on the registered checkout. Returns the ref to compare against in the clone (``base_ref``, else the raw
    ``base_sha`` for a SHA, ``HEAD`` or relative revspec), or ``""`` when neither resolves to ``base_sha`` there."""
    if base_sym.startswith("refs/") and base_ref != "HEAD":
        if not _clone_git(["update-ref", base_sym, base_sha], wt, 60):
            return ""
    if resolve_commit(wt, base_ref) == base_sha:
        return base_ref
    return base_sha if resolve_commit(wt, base_sha) == base_sha else ""


def _object_format(root: Path) -> str:
    """The registered repository's object format (read-only), ``sha1`` when git cannot tell."""
    proc = facade()._git_ro(root, ["rev-parse", "--show-object-format"])
    return (proc.stdout.strip() if proc.returncode == 0 else "") or "sha1"


def _borrow_objects(common_dir: Path, git_dir: Path) -> bool:
    """Point ``git_dir`` at the registered object store through ``objects/info/alternates`` (nothing is copied) and
    copy the registered ``shallow`` boundary list when there is one. False when the store is not a real directory or
    a write fails."""
    objects = common_dir / "objects"
    if "\n" in str(objects) or str(objects).startswith('"'):  # one unquoted path per alternates line
        return False
    try:
        if not stat.S_ISDIR(os.stat(objects).st_mode):
            return False
        (git_dir / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (git_dir / "objects" / "info" / "alternates").write_text(f"{objects}\n", encoding="utf-8")
        if path_is_file(common_dir / "shallow"):
            (git_dir / "shallow").write_bytes((common_dir / "shallow").read_bytes())
    except OSError:
        return False
    return True


def _checkout_complete(wt: Path, base_sha: str) -> bool:
    """`git checkout` exits 0 even when it could not write a file whose blob is missing (a blob-filtered partial
    registered checkout cannot lazily fetch into the private clone): every tracked file must exist, and every object
    of ``HEAD``'s tree, every tree of ``base_sha`` and every ``.factonio/`` object of ``base_sha`` must be present.
    Not `git status`, which also flags unrenormalized CRLF `text` files."""
    git = facade()._git_ro
    deleted = git(wt, ["ls-files", "--deleted", "-z"], timeout=120)
    if deleted.returncode != 0 or deleted.stdout:
        return False
    probes = (["HEAD"], ["--filter=blob:none", base_sha],
              # a tree start point: a pathspec on a `--no-walk` commit that did not itself touch `.factonio/`
              # prunes that commit and lists no object at all
              [f"{base_sha}^{{tree}}", "--", HARNESS_DIR_NAME])
    for args in probes:
        missing = git(wt, ["rev-list", "--objects", "--missing=print", "--no-walk", *args], timeout=120)
        if missing.returncode != 0 or any(line.startswith("?") for line in missing.stdout.splitlines()):
            return False
    return True


# Outside `refs/factonio/` so no requested base (e.g. ``refs/factonio/base/release``) can D/F-conflict with it.
RETAINED_BASE_REF = "refs/factonio-retain/base"


def _retain_base(wt: Path, effective: str, base_sha: str) -> bool:
    """Keep ``base_sha`` reachable through the repack: a named pin (`_pin_base_ref`) or ``HEAD``-relative revspec
    already does; a raw SHA gets `RETAINED_BASE_REF`. False when that ref cannot be written."""
    return effective != base_sha or _clone_git(["update-ref", RETAINED_BASE_REF, base_sha], wt, 60)


def _dissociate(wt: Path, base_sha: str) -> bool:
    """Copy every object the clone borrows into its own store (`git repack -a -d`, no ``--local``) and drop
    ``objects/info/alternates``, so a container that mounts only the clone still resolves ``HEAD`` and the base;
    False when the repack, the removal or the re-check (`_checkout_complete`, now without alternates) fails."""
    if not _clone_git([*_NO_HOOKS, "repack", "-a", "-d", "-q"], wt, 900):
        return False
    try:
        (wt / ".git" / "objects" / "info" / "alternates").unlink()
    except OSError:
        return False
    return _checkout_complete(wt, base_sha)


def create_private_checkout(root: Path, common_dir: Path, sha: str, base: tuple[str, str, str], *,
                            self_contained: bool = False, prefix: str = "mv",
                            slot_key: Optional[str] = None) -> tuple[RunDir, Path, str, bool]:
    """``(run_dir, checkout, effective_base_ref, ok)``, the checkout below ``run_dir`` (`private_run_dir` of
    ``prefix``, or with ``slot_key`` that Repository's reusable `slot_run_dir`: on the persistent caches' filesystem
    unless it fell back to the system temp directory): a private
    throwaway repository (`git init`, never `clone`, so no ``upload-pack`` and no auto-mapped refs) borrowing the registered checkout's objects read-only via
    ``objects/info/alternates`` (zero copying, zero writes to the registered ``.git/``, no registered hook ever runs;
    a shallow checkout's boundary is copied), detached at ``sha`` with ``base_ref`` pinned. ``self_contained`` (a
    ``devcontainer`` runtime, which mounts only the clone) keeps ``base_sha`` reachable (`_retain_base`, so a raw-SHA,
    non-ancestor base survives the repack), copies the borrowed objects in and drops the alternates (`_dissociate`,
    fail closed). The run dir is returned even when ``ok`` is False, so the caller rolls back the partial clone; when
    construction raises instead, the run dir is removed and its owner lock released before the exception propagates."""
    run = slot_run_dir(prefix, slot_key, remove_temp_dir) if slot_key else private_run_dir(prefix, remove_temp_dir)
    try:
        wt, effective = _build_checkout(run.path, root, common_dir, sha, base, self_contained)
    except BaseException:
        remove_private_checkout(run)
        raise
    return run, wt, effective, bool(effective)


def _build_checkout(tmp: Path, root: Path, common_dir: Path, sha: str, base: tuple[str, str, str],
                    self_contained: bool) -> tuple[Path, str]:
    """``(checkout, effective_base_ref)`` of `create_private_checkout` below ``tmp``; ``""`` on a failed step."""
    base_ref, base_sha, base_sym = base
    wt = tmp / "wt"
    if not (_clone_git([*_NO_HOOKS, "init", "-q", f"--object-format={_object_format(root)}", "--", str(wt)], tmp, 60)
            and _borrow_objects(common_dir, wt / ".git")
            and _clone_git([*_NO_HOOKS, "checkout", "-q", "--detach", sha], wt, 300)
            and _checkout_complete(wt, base_sha)):
        return wt, ""
    effective = _pin_base_ref(wt, base_ref, base_sha, base_sym)
    if effective and self_contained and not (_retain_base(wt, effective, base_sha) and _dissociate(wt, base_sha)):
        return wt, ""
    return wt, effective


def _container_runtime_at(root: Path, sha: str) -> bool:
    """Whether the harness.json committed at ``sha`` declares the ``devcontainer`` runtime (read-only; an unreadable
    or invalid manifest is not one, and fails closed later anyway)."""
    text = committed_text(root, sha, f"{HARNESS_DIR_NAME}/{HARNESS_JSON_NAME}")
    try:
        manifest = json.loads(text) if text is not None else None
    except (ValueError, RecursionError):
        return False
    return runtime_runner(manifest) == CONTAINER_RUNNER


def remove_private_checkout(run: RunDir) -> bool:
    """Remove the throwaway clone's run dir after restoring owner ``rwx`` on every real directory (never following a
    symlink), then release and unlink its owner lock (`release_run_dir`; a slot is emptied, then its lock released);
    no git command touches the registered checkout. True only when nothing is left."""
    return release_run_dir(run, remove_temp_dir)


def _changed_files(root: Path, base_ref: Optional[str], sha: str) -> list[str]:
    if not base_ref:
        return []
    proc = facade()._git_ro(root, ["diff", "--name-only", "-z", f"{base_ref}...{sha}", "--"], timeout=60)
    return sorted(p for p in proc.stdout.split("\0") if p) if proc.returncode == 0 else []


def _pure_core_globs(info: dict[str, Any]) -> list[str]:
    globs = (info.get("manifest") or {}).get("pure_core_globs")
    if not isinstance(globs, list):
        return []
    return [g for g in globs if isinstance(g, str) and g.strip()]


def _formal_duration(chk: dict[str, Any]) -> dict[str, Any]:
    """``{"duration_s": total}`` of the `formal_spec` hooks that ran (wall seconds), else ``{}``."""
    durations = [r["duration_s"] for r in (chk.get("hook_results") or {}).get("results") or []
                 if isinstance(r, dict) and r.get("kind") == "formal_spec" and type(r.get("duration_s")) in (int, float)]
    return {"duration_s": round(sum(durations), 3)} if durations else {}


def _formal_spec(chk: dict[str, Any], in_sync: bool, hidden: tuple[str, ...]) -> dict[str, Any]:
    formal = chk.get("formal_invariants") or {}
    count = sum(1 for h in chk.get("hooks") or [] if isinstance(h, dict) and h.get("kind") == "formal_spec")
    status = "skipped" if not count and in_sync else "pass" if in_sync else "fail"
    return {"status": status, "in_sync": in_sync, "checked": bool(formal.get("checked")), "hook_count": count,
            "stale_count": len(formal.get("stale_formal_specs") or []),
            "errors": [public_error(str(e), hidden) for e in formal.get("errors") or []], **_formal_duration(chk)}


def _removed_harness_files(work: Path, base_ref: str) -> list[str]:
    """One finding per `.factonio/` harness file committed at ``base_ref`` but missing from ``work``."""
    names = (f"{HARNESS_DIR_NAME}/{name}" for name in (VERIFY_MD_NAME, HARNESS_JSON_NAME))
    return [f"Gate loosening: {rel} committed at the base was removed"
            for rel in names if existed_at(work, base_ref, rel) and not os.path.lexists(work / rel)]


def failing_hook_error(entry: Mapping[str, Any]) -> Optional[str]:
    """The public error line of one failing ``hook_results`` entry (with its `failing_hook_diagnostics`), ``None``
    for a passing one: ``Required hook '<name>' exited <code>: <excerpt>`` (or ``timed out after <n>s``), then
    ``; report: <first violation or error_code>`` when the hook has a failing report, ending with its `host_suffix`."""
    if entry.get("ok") is not False:
        return None
    if entry.get("timed_out") is True:
        why = f"timed out after {entry.get('timeout_s')}s"
    elif entry.get("exit_code") is None:
        why = "failed without an exit code"
    else:
        why = f"exited {entry['exit_code']}"
    excerpt = entry.get("output_excerpt")
    line = f"Required hook '{entry['name']}' {why}" + (f": {excerpt}" if excerpt else "")
    report = next(iter(entry.get("report_violations") or []), None) or entry.get("report_error_code")
    return line + (f"; report: {report}" if report else "") + host_suffix(entry.get("host"))


def _raw_failure_text(chk: dict[str, Any]) -> list[str]:
    """Private raw stdout / stderr of every failing hook (never persisted: only `submodule_failure_evidence` reads it)."""
    return [str(r.get(stream) or "") for r in (chk.get("hook_results") or {}).get("results") or []
            if isinstance(r, dict) and r.get("ok") is not True for stream in ("stdout", "stderr")]


def _harness_result(work: Path, base_ref: str, public: tuple[PathSpellings, PathSpellings],
                    progress: _Progress = (None, None, None),
                    runner_session: Optional[EnvSession] = None, cache_root: Optional[str] = None) -> dict[str, Any]:
    """`check_harness` (schema, Doctor, every hook, read-only probes, formal specs, gate loosening vs ``base_ref``) in ``work``,
    approved under the registered checkout's ``approval_key`` (never the throwaway clone's path), in ``runner_session``
    with the run's shared ``cache_root``. ``public`` is ``(worktree_paths, hidden)``; the private ``_raw_failure_text``
    and ``_failed_hook_runs`` (`failure_log`) are popped before anything is published."""
    hidden = public[1]
    checker = facade().check_harness
    with collect_hook_runs() as runs:
        chk = checker(str(work), run_doctor=True, run_hooks=True, run_read_only_probes=True, base_ref=base_ref,
                      progress_cb=progress[0], **supported_kwargs(checker, parallel_hooks=True, approval_key=progress[1],
                                                                  run_setup=False, runner_session=runner_session,
                                                                  cache_root=cache_root,
                                                                  **({"accepted_journey_loosening": progress[2]}
                                                                     if progress[2] else {})))
    failed = failed_hook_runs(runs, chk)  # private: selects each excerpt from the whole output, then the failure log
    flags = harness_flags(chk)
    required, results = hook_evidence(with_full_streams(chk, failed), timings=True, worktree_paths=public[0], hidden=hidden)
    removed = _removed_harness_files(work, base_ref)
    errors = [*removed, *(public_error(str(e), hidden) for e in chk.get("errors") or []),
              *(public_error(line, hidden) for line in map(failing_hook_error, results) if line)]
    return {
        "flags": flags,
        "formal_spec": _formal_spec(chk, flags["formal_specs_in_sync"], hidden),
        "gate_loosening": _gate(chk.get("gate_loosening") or {}, removed, hidden),
        "watched_file_changes": _watched(chk.get("watched_file_changes"), hidden),
        "required_hooks": required,
        "hook_results": results,
        "optional_hook_results": optional_hook_evidence(chk),
        "public_errors": errors,
        "_raw_failure_text": _raw_failure_text(chk),
        "_hook_results": (chk.get("hook_results") or {}).get("results"),
        "_failed_hook_runs": failed,
    }


def _watched(paths: Any, hidden: tuple[str, ...]) -> list[str]:
    """Non-blocking ``watched_file_changes`` as raw Git paths (never folded, so two distinct paths never merge; the
    receipt escapes them losslessly), each redacted whole when it names a hidden scenario or a holdout."""
    return [HOLDOUT_REDACTED if any(h and h in str(p) for h in hidden) or contains_holdout_reference(p) else str(p)
            for p in paths or []]


def _absent_harness_result(work: Path, base_ref: str, hidden: tuple[str, ...]) -> dict[str, Any]:
    """No `.factonio/` file at HEAD: gate loosening vs ``base_ref`` still runs, so a harness removed since the base
    fails closed while a never-harnessed repository stays clean."""
    loosening = facade().detect_harness_gate_loosening(work, base_ref)
    gate = _gate(loosening, _removed_harness_files(work, base_ref), hidden)
    gate["checked"] = True
    return {"gate_loosening": gate, "public_errors": list(gate["findings"]) if gate["loosened"] else [],
            "watched_file_changes": _watched(loosening.get("watched_file_changes"), hidden)}


def _setup_plan(info: dict[str, Any]) -> Optional[dict[str, Any]]:
    """``{steps, timeout, cache_env, slotted_cache_env, cache_env_opt_outs, legacy}`` of the setup of a valid
    manifest (a v2 ``setup_command`` as one ``legacy`` root step, or the v3 ``setup_steps`` under their effective
    ``cache_env``), else ``None``
    (zero-install; an invalid manifest is left to fail `check_harness`)."""
    if not _valid_manifest(info):
        return None
    manifest = info["manifest"]
    steps = normalize_setup_steps(manifest)
    if not steps:
        return None
    timeout = validate_setup_timeout(manifest["setup_timeout"]) if "setup_timeout" in manifest \
        else DEFAULT_SETUP_TIMEOUT
    return {"steps": steps, "timeout": timeout, **snapshot_cache_env(manifest), "legacy": "setup_steps" not in manifest}


def _z_paths(out: str, *, status: bool) -> list[str]:
    entries = [e for e in out.split("\0") if e]
    return [e[3:] if status and len(e) > 3 and e[2] == " " else e for e in entries]


def setup_index_listing(work: Path) -> Optional[str]:
    """``work``'s strict index listing (``None`` on a git failure), taken before setup for `setup_mutation_error`."""
    return strict_git_probe(work, _INDEX_LISTING)


def setup_mutation_error(work: Path, sha: str, index_before: Optional[str],
                         public: tuple[PathSpellings, PathSpellings]) -> Optional[str]:
    """Why ``setup_command`` broke the checked-out commit, or ``None`` when it changed no tracked file, no index
    entry or flag, no ``HEAD`` and nothing under ``.factonio/`` (any git failure fails closed, and so does a checkout
    or ``.factonio/`` it made unreadable). ``public`` is ``(worktree_paths, hidden)`` for per-path sanitizing.

    shortcut: git attributes / clean filters that setup injects into the clone's own git dir (``info/attributes`` +
    ``filter.<name>.clean``) or the global config are not neutralised; a content hash of every tracked file would
    close that if setup is ever treated as hostile rather than as a careless installer."""
    if discover_harness(work).get("unreadable"):
        return f"setup_command made the worktree or {HARNESS_DIR_NAME}/ harness files unreadable"
    head = strict_git_probe(work, ["rev-parse", "--verify", "-q", "HEAD^{commit}"])
    if head is None or head.strip() != sha:
        return f"setup_command moved HEAD away from {sha[:12]}"
    if index_before is None or strict_git_probe(work, _INDEX_LISTING) != index_before:
        return "setup_command changed the git index (staged, removed or flagged tracked files)"
    changed: list[str] = []
    for args in _SETUP_PROBES:
        out = strict_git_probe(work, list(args))
        if out is None:
            return f"could not verify that setup_command left tracked files and {HARNESS_DIR_NAME}/ unchanged"
        changed += _z_paths(out, status=args[0] == "status")
    if not changed:
        return None
    paths = sanitize_mutation_paths(changed, worktree_paths=public[0], hidden=public[1])
    return (f"setup_command modified tracked files or {HARNESS_DIR_NAME}/ (setup must only add untracked or ignored "
            f"files such as dependencies): {paths}")


def _approval_failure(work: Path, info: dict[str, Any], plan: Optional[dict[str, Any]],
                      approval_key: Optional[str]) -> Optional[str]:
    """Why the owner has not approved what Mechanical Verification would run in ``work`` (setup and its schema-v3
    ``cache_env`` / ``runtime``, Doctor, every hook and read-only probe command) under the registered checkout's
    ``approval_key``, or ``None`` when approved."""
    try:
        verdict = require_harness_approved(
            work, approval_key=approval_key, **execution_approval_kwargs(info["manifest"], plan["steps"] if plan else []),
            doctor_commands=info["phases"].get("doctor") or [], hooks=info["hooks"],
            read_only_probe_commands=read_only_commands(str_feature_map(info["manifest"])))
    except HarnessApprovalError as exc:
        return str(exc)
    return None if verdict["approved"] else str(verdict["error"])


def _run_setup(work: Path, sha: str, plan: dict[str, Any], public: tuple[PathSpellings, PathSpellings],
               runner_session: Optional[EnvSession] = None, cache_root: Optional[str] = None,
               approval_key: Optional[str] = None) -> tuple[dict[str, Any], Optional[str], list[str]]:
    """``(setup receipt, public error or None, private raw stdout / stderr)``: runs the setup steps once in ``work`` (in ``runner_session``) with
    ``shell=False``, then fails closed unless the checked-out commit (tracked files, index, ``HEAD``, ``.factonio/``)
    and the clone's whole `private_clone_snapshot` (every ref, ``shallow``, ``info/grafts``, ``objects/info/``, ...;
    only its private config / hooks / ``info/exclude`` may change) are untouched. ``public`` is
    ``(worktree_paths, hidden)``; ``cache_env`` resolves below the run's shared ``cache_root`` and ``dep_cache``
    snapshots live in the registered checkout's (``approval_key``) persistent store."""
    before = private_clone_snapshot(work)
    index_before = setup_index_listing(work)
    res = run_setup_steps(work, plan["steps"], plan["timeout"], cache_env=plan["cache_env"], legacy=plan["legacy"],
                          runner_session=runner_session, cache_root=cache_root, approval_key=approval_key,
                          cache_env_opt_outs=plan["cache_env_opt_outs"], slotted_cache_env=plan["slotted_cache_env"])
    setup = normalize_setup_receipt(res)
    raw = [str(res.get("stdout") or ""), str(res.get("stderr") or "")]
    if not setup["ok"] and res["error"]:
        return setup, public_error(f"{res['error']}; {_FAILED_CLOSED}", public[1]), raw
    if not setup["ok"]:
        return setup, format_setup_failure_error(
            exit_code=setup["exit_code"], timed_out=setup["timed_out"], timeout=plan["timeout"],
            first_output_line=first_output_line(res), worktree_paths=public[0], hidden=public[1],
            label=res["label"]), raw
    mutation = setup_mutation_error(work, sha, index_before, public) or private_clone_setup_error(work, before)
    if mutation is None:
        return setup, None, []
    return normalize_setup_receipt({**setup, "status": "fail"}), f"{mutation}; {_FAILED_CLOSED}", []


def _ref_tamper_gate(work: Path, ref: str, hidden: tuple[str, ...],
                     stage: str = f"after setup_command broke git metadata or made {HARNESS_DIR_NAME}/ unreadable",
                     accepted: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Gate loosening of ``work`` against ``ref``; loosened (fail closed) when setup broke ``work``'s git metadata
    (e.g. deleted or re-initialised ``.git``) or permissions so ``ref`` can no longer be compared. The exception text
    names the temp worktree path, so it is never surfaced."""
    try:
        loosening = facade().detect_harness_gate_loosening(work, ref)
    except (ValueError, OSError):
        why = f"Gate loosening: could not compare {HARNESS_DIR_NAME}/ against {ref} {stage}"
        return {"checked": False, "loosened": True, "findings": [public_error(why, hidden)]}
    head = accepted_head(work, loosening) if accepted else None
    return _gate(accept_journey_loosening(loosening, accepted, head_sha=head), _removed_harness_files(work, ref), hidden)


def _tamper_gate(work: Path, refs: tuple[str, ...], hidden: tuple[str, ...]) -> dict[str, Any]:
    """Strictly read-only gate loosening of the setup-tampered ``work`` against each of ``refs`` (the base, and the
    target commit so setup-only removals of gates the target added are named too), merged without duplicates."""
    gates = [_ref_tamper_gate(work, ref, hidden) for ref in dict.fromkeys(refs)]
    merged = {"checked": any(g["checked"] for g in gates), "loosened": any(g["loosened"] for g in gates),
              "findings": list(dict.fromkeys(f for g in gates for f in g["findings"]))}
    journeys = {json.dumps(j, sort_keys=True): j for g in gates for j in g.get("loosened_journeys") or []}
    return {**merged, "loosened_journeys": list(journeys.values())} if journeys else merged


def _setup_failed(result: dict[str, Any], why: str, hidden: tuple[str, ...], gate: dict[str, Any]) -> dict[str, Any]:
    """Fail closed before Doctor, hooks and read-only probes, still reporting what setup loosened (read-only)."""
    result["mechanical_checks"] = {"status": "fail", "ran": True, "ok": False, **dict.fromkeys(_HARNESS_FLAG_KEYS, False)}
    result["formal_spec"] = {**result["formal_spec"], "status": "fail", "in_sync": False}
    result["gate_loosening"] = gate
    result["public_errors"] = [public_error(why, hidden), *(gate["findings"] if gate["loosened"] else [])]
    return result


def _unapproved(result: dict[str, Any], why: str, hidden: tuple[str, ...]) -> dict[str, Any]:
    """Fail closed before ``setup_command``, Doctor, hooks and read-only probes: the owner has not approved their digest."""
    result["mechanical_checks"] = {"status": "fail", "ran": True, "ok": False, **dict.fromkeys(_HARNESS_FLAG_KEYS, False)}
    result["formal_spec"] = {**result["formal_spec"], "status": "fail", "in_sync": False}
    result["public_errors"] = [public_error(why, hidden)]
    return result


def _base_moved(work: Path, base_ref: str, base_sha: str, who: str) -> Optional[str]:
    """Why ``who`` retargeted the base pinned in the clone (so gate loosening would compare against the wrong
    commit), or ``None`` while ``base_ref`` still resolves to ``base_sha``."""
    if resolve_commit(work, base_ref) == base_sha:
        return None
    return f"{who} moved the pinned base ref {base_ref} away from {base_sha[:12]}"


def _run_in_worktree(root: Path, work: Path, sha: str, refs: tuple[str, str, str],
                     scenario_info: tuple[Optional[list[dict[str, Any]]], tuple[str, ...]],
                     worktree_paths: PathSpellings, progress_cb: Optional[ProgressCallback] = None,
                     approval_key: Optional[str] = None, accepted: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """`_run_checks` plus the ``git_advisories`` of the pristine checkout (inspected before any repository command
    runs); their remediation hints are appended to ``public_errors`` only when Mechanical Verification already failed,
    the uninitialized-submodule hint only on `submodule_failure_evidence`. The private raw failure text is dropped."""
    advisories = _detect_git_advisories(work)
    result = _run_checks(root, work, sha, refs, scenario_info, worktree_paths, (progress_cb, approval_key, accepted))
    raw = result.pop("_raw_failure_text", [])
    result["git_advisories"] = advisories
    if result["mechanical_checks"]["ok"] is not True and result["public_errors"]:
        uninit = advisories["uninitialized_submodules"]
        evidence = submodule_failure_evidence(raw, result["public_errors"], uninit)
        hints = format_git_advisory_hints({**advisories, "uninitialized_submodules": uninit if evidence else []})
        result["public_errors"] = list(dict.fromkeys([*result["public_errors"], *hints]))
    return result


def _names_path(text: str, path: str) -> bool:
    """True when ``path`` occurs in ``text`` as whole path segments (``vendor/sub/x.c`` names ``vendor/sub``;
    ``vendor/subway`` or ``myvendor/sub`` do not)."""
    return re.search(rf"(?<![\w.-]){re.escape(path)}(?![\w-]|\.[\w-])", text) is not None


def submodule_failure_evidence(raw_outputs: Sequence[str], public_errors: Sequence[str],
                               uninitialized: Sequence[str]) -> bool:
    """Whether a failing hook's or setup's raw output, or an existing public error, names an uninitialized submodule
    path as a path segment (the uninitialized-submodule hint is noise for an unrelated failure)."""
    texts = [t for t in (*raw_outputs, *public_errors) if isinstance(t, str) and t]
    paths = [p.strip("/") for p in uninitialized if isinstance(p, str) and p.strip("/")]
    return any(_names_path(text, path) for text in texts for path in paths)


_RUNTIME_FAILED = "Harness runtime session failed ({}); " + _FAILED_CLOSED


def _harness_flags(work: Path, base_ref: str, result: dict[str, Any], public: tuple[PathSpellings, PathSpellings],
                   progress: _Progress, session: Optional[EnvSession] = None,
                   cache_root: Optional[str] = None) -> dict[str, bool]:
    """`_harness_result` merged into ``result``; its harness flags. ``public`` is ``(worktree_paths, hidden)``,
    ``progress`` ``(progress_cb, approval_key, accepted journey loosening)``."""
    harness = _harness_result(work, base_ref, public, progress, session, cache_root)
    flags: dict[str, bool] = harness.pop("flags")
    result.update(harness)
    return flags


def _checks_in_session(work: Path, sha: str, refs: tuple[str, str, str], plan: Optional[dict[str, Any]],
                       result: dict[str, Any], public: tuple[PathSpellings, PathSpellings],
                       progress: _Progress, session: EnvSession,
                       cache_root: Optional[str] = None) -> Optional[dict[str, bool]]:
    """Setup (when ``plan``) then `check_harness` in ``work``, both in ``session`` (whose startup `open_runner_session`
    already proved left the clone untouched): the harness flags, or ``None`` once ``result`` records a startup that
    moved the pinned base or a setup that failed closed (still reporting what they loosened, read-only on the host).
    ``public`` is ``(worktree_paths, hidden)``, ``progress`` ``(progress_cb, approval_key, acceptance)``; setup, hooks and
    probes share ``cache_root``."""
    _, base_ref, base_sha = refs
    hidden = public[1]
    why = None
    moved = _base_moved(work, base_ref, base_sha, "the harness runtime session startup")
    if moved is None and plan is not None:  # before Doctor, hooks, probes and gate loosening
        result["setup"], why, result["_raw_failure_text"] = _run_setup(work, sha, plan, public, session, cache_root,
                                                                       progress[1])
        moved = _base_moved(work, base_ref, base_sha, "setup_command")
        if why is not None or moved is not None:
            result["setup"] = normalize_setup_receipt({**result["setup"], "status": "fail"})
    if why is not None or moved is not None:
        gate = _tamper_gate(work, (base_sha if moved else base_ref, sha), hidden)
        _setup_failed(result, f"{moved}; {_FAILED_CLOSED}" if moved else str(why), hidden, gate)
        return None
    return _harness_flags(work, base_ref, result, public, progress, session, cache_root)


def _checks_in_runner(work: Path, sha: str, refs: tuple[str, str, str], plan: Optional[dict[str, Any]],
                      result: dict[str, Any], public: tuple[PathSpellings, PathSpellings],
                      progress: _Progress, manifest: Any
                      ) -> Optional[dict[str, bool]]:
    """`_checks_in_session` in ONE runner session of ``manifest``'s runtime and ONE `cache_root_scope` root keyed by
    the registered checkout's approval key, both closed before the clone is removed; a
    runner that cannot start, or whose startup tampered with the clone, fails closed (``None``) reporting the gate
    loosening of the clone as it stands against the pinned base and ``sha`` (read-only). The root's fixed fallback
    warning lands once in ``warnings`` (nested consumers share the root, so add none)."""
    try:
        effective = effective_stack_metadata(manifest)
        with cache_root_scope(work, effective["cache_env"], progress[1], slotted=effective["slotted_cache_env"]) as (
                cache_root, cache_warnings), open_runner_session(work, manifest) as session:
            result["warnings"].extend(cache_warnings)
            return _checks_in_session(work, sha, refs, plan, result, public, progress, session, cache_root)
    except EnvRunnerError as exc:
        gate = _tamper_gate(work, (refs[2], sha), public[1])
        _setup_failed(result, _RUNTIME_FAILED.format(exc), public[1], gate)
        return None


def _valid_manifest(info: dict[str, Any]) -> bool:
    """Whether ``info`` carries a present, readable, schema-valid manifest (host-side, before any runner opens)."""
    manifest = info.get("manifest")
    return bool(info.get("present") and not info.get("manifest_error") and isinstance(manifest, dict)
                and not validate_manifest(manifest))


def _run_checks(root: Path, work: Path, sha: str, refs: tuple[str, str, str],
                scenario_info: tuple[Optional[list[dict[str, Any]]], tuple[str, ...]],
                worktree_paths: PathSpellings, progress: _Progress = (None, None, None)) -> dict[str, Any]:
    """``refs`` is ``(base_ref on the registered checkout, the same base pinned in the clone, base_sha)``. Nothing
    runs in ``work`` unless the owner approved its command digest under ``progress[1]`` (the approval key); an invalid
    manifest opens no runner session (`check_harness` reports why and runs nothing). ``progress[2]`` is the owner's
    accepted journey loosening (`journey_acceptance.accepted_digests`)."""
    scenarios, hidden = scenario_info
    root_base, base_ref, base_sha = refs
    info = discover_harness(work)
    result = _base_result(harness_present=bool(info.get("present")), scenarios=scenarios)
    result.update(ran=True, changed_files=_changed_files(root, root_base, sha), pure_core_globs=_pure_core_globs(info))
    gate = _ref_tamper_gate(work, base_ref, hidden, stage=_UNCOMPARABLE_BEFORE_RUN, accepted=progress[2])
    if gate["loosened"]:  # before approval and setup_command: a loosened gate runs zero repository commands
        return _setup_failed(result, _GATE_LOOSENED_BEFORE_RUN, hidden, gate)
    plan = _setup_plan(info)
    unapproved = _approval_failure(work, info, plan, progress[1]) if info.get("mode") != "absent" else None
    if unapproved is not None:
        return _unapproved(result, unapproved, hidden)
    flags: dict[str, bool] = {}
    if info.get("mode") == "absent":
        result.update(_absent_harness_result(work, base_ref, hidden))
    elif not _valid_manifest(info):
        flags = _harness_flags(work, base_ref, result, (worktree_paths, hidden), progress)
    else:
        checked = _checks_in_runner(work, sha, refs, plan, result, (worktree_paths, hidden), progress,
                                    info["manifest"])
        if checked is None:
            return result
        flags = checked
    moved = _base_moved(work, base_ref, base_sha, "a Doctor command, hook or read-only probe command")
    if moved is not None:
        result["public_errors"].append(moved)
        result["gate_loosening"].update(loosened=True, findings=[*result["gate_loosening"]["findings"], moved])
    ok = all(flags.values()) and not result["public_errors"]
    status = "skipped" if not flags and not result["public_errors"] else "pass" if ok else "fail"
    result["mechanical_checks"] = {"status": status, "ran": True, "ok": ok, **flags}
    return result


def run_mechanical_verify_local(
    repo_spec: str,
    *,
    head_sha: Optional[str] = None,
    base_ref: Optional[str] = None,
    holdout_dir: Optional[str | Path] = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
    unit: Optional[str] = None,
    progress_cb: Optional[ProgressCallback] = None,
    accepted_journey_loosening: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Mechanical Verification local checks of exactly ``head_sha`` in a throwaway private clone of the registered checkout.

    The clone (a `git init` repository borrowing the registered git common dir's objects through
    ``objects/info/alternates`` plus its ``shallow`` list, hooks disabled, detached at ``head_sha``, ``base_ref``
    pinned to the exact base commit resolved on the registered checkout and re-verified after setup and after the
    harness ran) shares objects read-only, so nothing is ever written to the registered checkout's files or
    ``.git/`` (repository commands may freely write the clone's own git config, ``info/`` or ``hooks/``); it is
    always removed (a failed cleanup fails closed). With a `.factonio/` harness: `check_harness` with Doctor, every
    hook, read-only probes, formal specs and gate loosening against ``base_ref``; without one, only gate loosening against
    ``base_ref`` (so a harness removed since the base fails closed). In a git checkout an unset, invalid or unresolvable ``base_ref`` always fails closed,
    before any harness-presence branch, so a missing ref or failed fetch can never skip the comparison. Nothing in
    ``holdout_dir`` is ever executed: it is only listed read-only into opaque ``scenario-NN`` prose labels (``None``
    when unclassifiable, which requires Behavior Check). Returns `formal_verification.build_mechanical_verify_evidence`
    keyword fields; ``public_errors``, ``gate_loosening.findings`` and ``formal_spec.errors`` never name hidden
    scenarios or the temp clone. In a git checkout a missing ``head_sha``, an unavailable commit or a failed clone,
    checkout or base pin always fails closed. Only a non-git checkout cannot be pinned: ``skipped`` without a harness,
    else ``fail``. ``unit`` (validated first, before any repo, git or disk access) scopes the inventory to
    ``holdout_dir/<unit>/`` via `resolve_holdout_scope`.
    The harness at ``head_sha`` runs only when the owner approved its command digest under the registered
    checkout's approval key (`resolve_approval_key`); otherwise Mechanical Verification fails closed before ``setup_command``.
    ``progress_cb`` (optional, best effort) receives the public per-hook progress events of `run_harness_hooks`; a run
    that checked out the commit records its monotonic wall ``duration_s`` on ``mechanical_checks``. Journey loosening
    is accepted only by an ``accepted_journey_loosening`` owner acceptance bound to exactly this base and head commit.
    """
    clean_unit = optional_unit_slug(unit)
    validate_timeout(timeout)
    root: Path = resolve_repo(repo_spec)["path"]
    approval_key = resolve_approval_key(repo_spec)
    scenario_info = _scenarios(holdout_dir, unit=clean_unit)
    scenarios = scenario_info[0]
    is_git = _git_toplevel(root)
    if head_sha is None:
        why = "head_sha is required to pin Mechanical Verification to an exact commit"
        return (_pin_failure if is_git else _unpinned_result)(root, scenarios, why)
    sha = validate_full_sha(head_sha, "head_sha")
    if not is_git:
        return _unpinned_result(root, scenarios, "the registered checkout is not a git repository")
    if not _commit_available(root, sha):
        return _pin_failure(root, scenarios, f"commit {sha[:12]} is not available in the checkout")
    ref = safe_ref(base_ref)
    base_sha = resolve_commit(root, ref) if ref else None
    if ref is None or base_sha is None:
        why = (f"base_unresolved: base ref {base_ref or '(none)'!r} cannot be resolved in the checkout, so gate "
               f"loosening cannot be checked against the base; Mechanical Verification fails closed")
        return _pin_failure(root, scenarios, why)
    common_dir = git_common_dir(root)
    if common_dir is None:
        return _pin_failure(root, scenarios, "could not resolve the git directory of the registered checkout")
    started = time.monotonic()
    run, wt, pinned, ok = create_private_checkout(root, common_dir, sha, (ref, base_sha, symbolic_full_name(root, ref)),
                                                  self_contained=_container_runtime_at(root, sha), slot_key=approval_key)
    worktree_paths = _worktree_paths(run, wt)
    if not ok:
        why = f"could not check out {sha[:12]} in a private throwaway clone"
        failed = _pin_failure(root, scenarios, why if remove_private_checkout(run) else f"{why}; partial cleanup failed")
        return _scrub_worktree_paths(_with_checkout_root(failed, run), worktree_paths, scenario_info[1])
    try:
        result = _run_in_worktree(root, wt, sha, (ref, pinned, base_sha), scenario_info, worktree_paths,
                                  progress_cb, approval_key,
                                  accepted_digests(accepted_journey_loosening, base_sha=base_sha, head_sha=sha))
    finally:
        cleaned = remove_private_checkout(run)
    result = _with_checkout_root(result, run)
    result.update(journey_receipt_fields(result.pop("_hook_results", None), base_sha))
    result.update(failure_log_fields(sha, result.pop("_failed_hook_runs", [])))
    result["mechanical_checks"]["duration_s"] = round(time.monotonic() - started, 3)
    if not cleaned:
        result["public_errors"].append("Mechanical Verification worktree cleanup failed.")
        result["mechanical_checks"].update(status="fail", ok=False)
    return _scrub_worktree_paths(result, worktree_paths, scenario_info[1])


def _with_checkout_root(result: dict[str, Any], run: RunDir) -> dict[str, Any]:
    """``result`` with the run's ``checkout_root`` and, on the system temp fallback, `WORK_ROOT_WARNING` once."""
    result["checkout_root"] = run.root_kind
    if run.root_kind != "work" and WORK_ROOT_WARNING not in result["warnings"]:
        result["warnings"].append(WORK_ROOT_WARNING)
    return result


def _worktree_paths(run: RunDir, wt: Path) -> PathSpellings:
    """Every spelling of the throwaway clone's location and of the work root holding it (taken before any command
    could break it). A reusable slot's bare ``slot-<n>`` name is ordinary text, so only ``<key16>/slot-<n>`` is."""
    tmp = run.path
    name = f"{tmp.parent.name}/{tmp.name}" if run.slot else tmp.name
    return tuple(dict.fromkeys([str(wt), str(tmp), os.path.realpath(wt), os.path.realpath(tmp), name,
                                *work_root_spellings()]))


def _scrub_worktree_paths(result: dict[str, Any], paths: PathSpellings, hidden: tuple[str, ...]) -> dict[str, Any]:
    """No temp clone path or hidden scenario reference in ``public_errors``, ``gate_loosening.findings`` /
    ``loosened_journeys``, ``formal_spec.errors`` or the ``git_advisories`` path lists and hints."""
    advisories = result["git_advisories"]
    for holder, key in ((result, "public_errors"), (result["gate_loosening"], "findings"),
                        (result["formal_spec"], "errors"), *((advisories, k) for k in _ADVISORY_LISTS)):
        holder[key] = [public_error(scrub_worktree_paths(str(text), paths), hidden) for text in holder.get(key) or []]
    gate = result["gate_loosening"]
    if "loosened_journeys" in gate:
        gate["loosened_journeys"] = [{k: public_error(scrub_worktree_paths(str(v), paths), hidden) for k, v in j.items()}
                                     for j in gate["loosened_journeys"]]
    return result
