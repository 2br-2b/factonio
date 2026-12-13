"""Pure git helpers: patch-ids, patch continuity, trunk drift, default-branch sync, stacked-branch seeding.

Also owns the default `git` / `gh` seam implementations the package facade binds as
``factonio.repos._run_git`` / ``_run_git_ro`` / ``_run_gh``."""

from __future__ import annotations

import fnmatch
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from ..foundation.git_cli import (
    MANAGED_WORKTREES_DIR,
    clean_git_env,
    dirty_status_entries,
    git_err,
    run_gh,
    run_git,
)
from ..foundation.validators import (
    DEFAULT_GITHUB_HOST,
    DEFAULT_GITLAB_HOST,
    FULL_SHA_RE,
    is_local_only_entry,
    validate_default_branch,
    validate_forge_host,
)

# Patch seams (`factonio.repos._run_gh`, ...) resolve through the package facade at call time.
_facade = sys.modules[__package__]

LOCAL_ONLY_ERROR = (
    "{repo} is a local-only repository (no GitHub remote): {op} is unavailable; verify a local branch with "
    "branch + head_sha instead"
)


def run_gh_default(
    args: list[str], *, cwd: Optional[Path] = None, timeout: int = 30, host: Optional[str] = None
) -> subprocess.CompletedProcess[str]:
    """Default `gh` runner, bound as the facade seam ``factonio.repos._run_gh``."""
    return run_gh(args, cwd=cwd, timeout=timeout, host=host)


# One local-only predicate shared with `config.resolve_publish_policy`, so the two can never diverge.
is_local_only_repo = is_local_only_entry


def repo_host(entry: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The registry entry's validated self-hosted forge host (optionally ``host:port``: GitHub Enterprise or a
    self-managed GitLab), or ``None`` on its forge's default host (``github.com`` / ``gitlab.com``) or no host.

    A present but malformed ``host`` raises ``ValueError`` (fail closed) instead of falling back to a default host.
    """
    raw = entry.get("host") if isinstance(entry, Mapping) else None
    if raw is None:
        return None
    host = validate_forge_host(raw, "repos.host")
    default = DEFAULT_GITLAB_HOST if isinstance(entry, Mapping) and entry.get("forge") == "gitlab" else DEFAULT_GITHUB_HOST
    return None if host == default else host


def local_only_error(entry: Mapping[str, Any], op: str) -> str:
    return LOCAL_ONLY_ERROR.format(repo=entry.get("repo") or entry.get("slug") or "repository", op=op)


def gh_repo_arg(full_repo: str, host: Optional[str]) -> str:
    """``--repo`` / ``gh repo`` argument: ``HOST/OWNER/REPO`` on GitHub Enterprise, else ``OWNER/REPO``."""
    return f"{host}/{full_repo}" if host else full_repo


def gh_api_args(args: list[str], host: Optional[str]) -> list[str]:
    """``gh api`` argv with ``--hostname <host>`` on GitHub Enterprise (unchanged for github.com)."""
    if not host or not args or args[0] != "api":
        return list(args)
    return ["api", "--hostname", host, *args[1:]]


def gh_call_kwargs(host: Optional[str], **kwargs: Any) -> dict[str, Any]:
    """``_run_gh`` keyword arguments; ``host`` is omitted when ``None`` so fixed-signature seams keep working."""
    return {**kwargs, "host": host} if host is not None else dict(kwargs)


def run_git_default(
    args: list[str],
    *,
    cwd: Path,
    input_text: Optional[str] = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    """Default `git` runner, bound as the facade seam ``factonio.repos._run_git``. Every call targets its explicit
    ``cwd``, so an inherited ``GIT_DIR`` / ``GIT_WORK_TREE`` (e.g. from a Git hook) never redirects it."""
    return run_git(args, cwd=cwd, input_text=input_text, timeout=timeout, env=clean_git_env())


def run_git_ro_default(args: list[str], *, cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    """Read-only git probe: never refresh/rewrite the index or take optional locks."""
    return _facade._run_git(["--no-optional-locks", *args], cwd=cwd, timeout=timeout)


def validate_git_ref(value: Any, field: str = "ref") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty git revision; got {value!r}")
    ref = value.strip()
    if ref.startswith("-"):
        raise ValueError(f"{field} must not start with '-'; got {value!r}")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in ref):
        raise ValueError(f"{field} must not contain whitespace or control characters; got {value!r}")
    return ref


def validate_remote(value: Any) -> str:
    remote = validate_git_ref(value, "remote")
    if any(ch in remote for ch in "/\\:") or ".." in remote:
        raise ValueError(f"remote must be a plain remote name; got {value!r}")
    return remote


def is_configured_remote(cwd: Path, remote: str) -> bool:
    """True only when ``remote`` is a named remote in ``cwd``'s git config (not a path or URL)."""
    # Exact line membership: a configured name containing spaces must not tokenize into others.
    proc = _facade._run_git(["remote"], cwd=cwd)
    if proc.returncode != 0 or remote not in (proc.stdout or "").splitlines():
        return False
    return _facade._run_git(["remote", "get-url", "--", remote], cwd=cwd).returncode == 0


def _sync_checked_out_branch(repo_path: Path, branch: str) -> tuple[bool, str]:
    status = _facade._run_git(["status", "--porcelain=v1", "-z"], cwd=repo_path)
    if status.returncode != 0:
        return False, "skipped: " + git_err(status, "status")
    if dirty_status_entries(status.stdout):
        return False, f"skipped: working tree on '{branch}' is dirty"
    fetch = _facade._run_git(["fetch", "--", "origin", branch], cwd=repo_path, timeout=120)
    if fetch.returncode != 0:
        return False, "skipped: " + git_err(fetch, "fetch")
    # Ignored .worktrees/ files are hidden from status; never let the fast-forward clobber a colliding one.
    ff = _facade._run_git(["merge", "--ff-only", "--no-overwrite-ignore", "--end-of-options", f"origin/{branch}"],
                          cwd=repo_path, timeout=60)
    if ff.returncode != 0:
        return False, "skipped: " + git_err(ff, "merge --ff-only")
    return True, f"fast-forwarded checked-out '{branch}' to origin/{branch}"


def _sync_via_refspec(repo_path: Path, branch: str, current: str) -> tuple[bool, str]:
    fetch = _facade._run_git(["fetch", "--", "origin", branch], cwd=repo_path, timeout=120)
    if fetch.returncode != 0:
        return False, "skipped: " + git_err(fetch, "fetch")
    upd = _facade._run_git(["fetch", "--", "origin", f"{branch}:{branch}"], cwd=repo_path, timeout=120)
    if upd.returncode != 0:
        return False, "skipped: " + git_err(upd, "fetch (fast-forward refspec)")
    return True, f"fast-forwarded local '{branch}' to origin/{branch} (checkout on '{current}' untouched)"


def sync_local_default_branch(repo_path: Path, branch: str) -> tuple[bool, str]:
    """Fast-forward the local `branch` to `origin/<branch>` without disturbing any checkout.

    - Checked out on `branch` with a clean tree: `git fetch` + `git merge --ff-only`.
    - Checked out on `branch` with a dirty tree: skipped.
    - Any other branch / detached HEAD: strict fast-forward refspec `origin <branch>:<branch>`
      (git refuses non-fast-forwards and branches checked out in any worktree).
    Never raises: returns ``(synced, note)``.
    """
    try:
        branch = validate_default_branch(branch)
        repo_path = Path(repo_path)
        head = _facade._run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_path)
        if head.returncode != 0:
            return False, "skipped: " + git_err(head, "rev-parse")
        current = head.stdout.strip()
        if current == branch:
            return _sync_checked_out_branch(repo_path, branch)
        return _sync_via_refspec(repo_path, branch, current)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return False, f"skipped: {exc}"


def _worktrees_ignored(repo_path: Path) -> bool:
    """True iff git ignores the managed ``.worktrees/`` dir; `RuntimeError` when git cannot answer."""
    probe = _facade._run_git(["check-ignore", "-q", "--no-index", "--", f"{MANAGED_WORKTREES_DIR}/"], cwd=repo_path)
    if probe.returncode not in (0, 1):
        raise RuntimeError(git_err(probe, "check-ignore"))
    return probe.returncode == 0


def ensure_worktrees_excluded(repo_path: str | Path) -> dict[str, Any]:
    """Idempotently make git ignore the managed top-level ``.worktrees/`` via the shared ``info/exclude``.

    Already ignored (by any source) or the exact line already present: no write. Otherwise appends
    ``/.worktrees/`` to ``<git-common-dir>/info/exclude`` (never ``.gitignore``) and re-probes, so a winning
    ``.gitignore`` negation reports ``excluded: False``. Never raises: git, OS and timeout failures return
    ``{"ok": False, "excluded": False, "reason": ...}``."""
    out: dict[str, Any] = {"ok": False, "changed": False, "excluded": False, "exclude_path": None}
    try:
        cwd = Path(repo_path).expanduser()
        common = _facade._run_git(["rev-parse", "--git-common-dir"], cwd=cwd)
        if common.returncode != 0 or not common.stdout.strip():
            return {**out, "reason": git_err(common, "rev-parse --git-common-dir")}
        common_dir = Path(common.stdout.strip("\r\n"))
        exclude = (common_dir if common_dir.is_absolute() else cwd / common_dir).resolve() / "info" / "exclude"
        out["exclude_path"] = str(exclude)
        if _worktrees_ignored(cwd):
            return {**out, "ok": True, "excluded": True, "reason": f"{MANAGED_WORKTREES_DIR}/ already ignored"}
        line = f"/{MANAGED_WORKTREES_DIR}/".encode()
        existing = exclude.read_bytes() if exclude.exists() else b""
        if line in (raw.rstrip(b"\r") for raw in existing.split(b"\n")):
            verb = "found"
        else:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            lead = b"\n" if existing and not existing.endswith(b"\n") else b""
            with exclude.open("ab") as fh:
                fh.write(lead + line + b"\n")
            out["changed"], verb = True, "appended"
        excluded = _worktrees_ignored(cwd)
        reason = f"{verb} /{MANAGED_WORKTREES_DIR}/ in {exclude}"
        return {**out, "ok": True, "excluded": excluded,
                "reason": reason if excluded else f"{reason}, but git still does not ignore it"}
    except (RuntimeError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return {**out, "reason": str(exc)}


def compute_patch_id(repo_path: str | Path, rev: str, *, base_ref: Optional[str] = None) -> Optional[str]:
    """Return the stable `git patch-id` of a commit, range, or merge-base diff (None if empty).

    - ``base_ref`` given: ``git diff <base_ref>...<rev>`` (all PR commits since the merge-base).
    - ``rev`` contains ``..``: ``git diff <rev>``.
    - Otherwise: ``git show --format= --patch <rev>``.
    Raises ``ValueError`` for unsafe refs and ``RuntimeError`` on git failures.
    """
    cwd = Path(repo_path)
    rev = validate_git_ref(rev, "rev")
    if base_ref is not None:
        base = validate_git_ref(base_ref, "base_ref")
        diff_args = ["diff", f"{base}...{rev}"]
    elif ".." in rev:
        diff_args = ["diff", rev]
    else:
        diff_args = ["show", "--format=", "--patch", rev]
    diff = _facade._run_git([*diff_args, "--"], cwd=cwd, timeout=120)
    if diff.returncode != 0:
        raise RuntimeError(git_err(diff, diff_args[0]))
    if not diff.stdout.strip():
        return None
    pid = _facade._run_git(["patch-id", "--stable"], cwd=cwd, input_text=diff.stdout, timeout=120)
    if pid.returncode != 0:
        raise RuntimeError(git_err(pid, "patch-id"))
    tokens = pid.stdout.split()
    return tokens[0] if tokens else None


def _resolve_commit(cwd: Path, rev: str) -> str:
    proc = _facade._run_git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], cwd=cwd)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"git rev-parse: unknown commit {rev!r}")
    return proc.stdout.strip()


def verify_patch_continuity(
    repo_path: str | Path,
    verified_sha: str,
    head_sha: str,
    *,
    base_ref: Optional[str] = None,
    verified_base_ref: Optional[str] = None,
) -> dict[str, Any]:
    """Check whether `head_sha` carries the same patch as the verified commit (`git patch-id --stable`).

    A verdict stays valid across mechanical rebases when the stable patch-ids match.
    """
    try:
        cwd = Path(repo_path)
        verified_rev = _resolve_commit(cwd, validate_git_ref(verified_sha, "verified_sha"))
        head_rev = _resolve_commit(cwd, validate_git_ref(head_sha, "head_sha"))
        same_commit = verified_rev == head_rev
        verified_pid = compute_patch_id(cwd, verified_rev, base_ref=verified_base_ref or base_ref)
        head_pid = compute_patch_id(cwd, head_rev, base_ref=base_ref)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "continuous": False,
            "verified_sha": verified_sha,
            "head_sha": head_sha,
            "error": str(exc),
        }
    if same_commit:
        continuous, reason = True, "same commit"
    elif verified_pid is None or head_pid is None:
        continuous, reason = False, "empty diff; patch-id unavailable"
    elif verified_pid == head_pid:
        continuous, reason = True, "patch-id match (mechanical rebase)"
    else:
        continuous, reason = False, "patch-id mismatch (content changed since verification)"
    return {
        "ok": True,
        "continuous": continuous,
        "same_commit": same_commit,
        "verified_sha": verified_rev,
        "head_sha": head_rev,
        "verified_patch_id": verified_pid,
        "head_patch_id": head_pid,
        "reason": reason,
    }


# CI definition paths when the caller names no forge (`ports.ForgeAdapter.workflow_globs` otherwise).
DEFAULT_WORKFLOW_GLOBS: tuple[str, ...] = (".github/workflows/*", ".gitlab-ci.yml")
_LOCKFILE_NAMES_B = frozenset(n.encode("ascii") for n in {
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb",
    "poetry.lock", "pipfile.lock", "uv.lock", "pdm.lock", "cargo.lock", "gemfile.lock", "composer.lock",
    "go.sum", "flake.lock", "mix.lock", "pubspec.lock", "podfile.lock", "packages.lock.json", "gradle.lockfile",
})
_REBASE_REQUIRED_POLICIES = frozenset(
    {"overlap_rebase_required", "workflow_rebase_required", "generated_rebase_required"}
)
_GENERATED_ATTR_B = b"linguist-generated"


def parse_check_attr_z(stdout: bytes) -> Optional[set[bytes]]:
    """Paths `git check-attr -z linguist-generated` marks generated (``true`` any case, or bare ``set``).

    Output is NUL-terminated ``(path, attr, value)`` triplets; ``unset``, ``false``, ``unspecified`` and any
    other value are non-generated. Truncated or malformed output (wrong arity, another attribute, an empty
    path, non-bytes) returns ``None`` so callers fail closed; empty output is an empty set.
    """
    if not isinstance(stdout, bytes):
        return None
    if not stdout:
        return set()
    if not stdout.endswith(b"\0"):
        return None
    fields = stdout[:-1].split(b"\0")
    if len(fields) % 3:
        return None
    generated: set[bytes] = set()
    for i in range(0, len(fields), 3):
        path, attr, value = fields[i], fields[i + 1], fields[i + 2]
        if not path or attr != _GENERATED_ATTR_B:
            return None
        if value.lower() == b"true" or value == b"set":
            generated.add(path)
    return generated


def _isolated_attr_env(home: str, objects_dir: str) -> dict[str, str]:
    """Environment for a `git check-attr` that reads no config or attribute file outside the source tree.

    Drops every inherited ``GIT_*`` variable and ``XDG_CONFIG_HOME``, points ``HOME`` at an empty directory,
    disables system/global config and system attributes, and serves objects from the real object store.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "XDG_CONFIG_HOME"}
    env.update(
        HOME=home, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
        GIT_OBJECT_DIRECTORY=objects_dir,
    )
    return env


def _resolve_attr_source(cwd: Path, ref: str) -> Optional[tuple[str, str]]:
    """``(commit_sha, absolute_objects_dir)`` for ``ref`` in the repo at ``cwd``, or ``None``."""
    sha = run_git(["--no-optional-locks", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
                  cwd=cwd, capture_errors=True)
    objs = run_git(["--no-optional-locks", "rev-parse", "--path-format=absolute", "--git-path", "objects"],
                   cwd=cwd, capture_errors=True)
    if sha.returncode != 0 or objs.returncode != 0:
        return None
    commit, objects_dir = str(sha.stdout).strip(), str(objs.stdout).rstrip("\n")
    if not FULL_SHA_RE.fullmatch(commit) or not os.path.isabs(objects_dir) or not os.path.isdir(objects_dir):
        return None
    return commit, objects_dir


def _check_attr_isolated(commit: str, objects_dir: str, stdin: bytes) -> Optional[bytes]:
    """Run `check-attr` against ``commit``'s tree in a throwaway config-less ``GIT_DIR``; stdout or ``None``.

    The temporary ``GIT_DIR`` holds only ``HEAD`` and ``refs/`` (no ``config``, no ``info/attributes``) so
    neither the registered checkout's ``.git/info/attributes`` nor its working tree, repo, global or system
    configuration can add or strip an attribute; the checkout itself is never touched.
    """
    with _facade.tempfile.TemporaryDirectory(prefix="factonio-attr-") as tmp:
        git_dir = os.path.join(tmp, "git")
        os.makedirs(os.path.join(git_dir, "refs"))
        with open(os.path.join(git_dir, "HEAD"), "w", encoding="ascii") as fh:
            fh.write("ref: refs/heads/main\n")
        proc = run_git(
            [f"--git-dir={git_dir}", "--no-optional-locks", "-c", "core.bare=true",
             "-c", f"core.attributesFile={os.devnull}", "check-attr", f"--source={commit}", "--stdin", "-z",
             "linguist-generated", "--"],
            cwd=tmp, input_text=stdin, timeout=60, text=False, capture_errors=True,
            env=_isolated_attr_env(tmp, objects_dir),
        )
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None
    return proc.stdout


def classify_generated_paths(cwd: Path, source_ref: str, paths: Iterable[bytes]) -> tuple[set[bytes], bool]:
    """Split raw byte ``paths`` by ``linguist-generated`` read strictly from ``source_ref``'s ``.gitattributes``.

    ``source_ref`` is pinned to a commit and `git check-attr --source=<sha>` runs in an isolated, config-less
    ``GIT_DIR`` (see `_check_attr_isolated`), so the working tree, a PR branch, ``.git/info/attributes`` and
    global/system ``core.attributesFile`` cannot add or strip the attribute. Returns ``(generated, checked)``;
    zero git calls for no paths, and ``(set(), False)`` whenever any step fails or the output does not cover
    exactly the requested paths.
    """
    unique = set(paths)
    if not unique:
        return set(), True
    if any(not isinstance(p, bytes) or not p or b"\0" in p for p in unique):
        return set(), False
    try:
        ref = validate_git_ref(source_ref, "source_ref")
    except ValueError:
        return set(), False
    source = _resolve_attr_source(cwd, ref)
    if source is None:
        return set(), False
    try:
        stdout = _check_attr_isolated(*source, b"".join(p + b"\0" for p in sorted(unique)))
    except OSError:
        return set(), False
    generated = parse_check_attr_z(stdout) if stdout is not None else None
    if generated is None or stdout is None or stdout.count(b"\0") != 3 * len(unique) or not generated <= unique:
        return set(), False
    return generated, True


def _is_lockfile(path: bytes) -> bool:
    return path.rsplit(b"/", 1)[-1].lower() in _LOCKFILE_NAMES_B


def diff_name_bytes(cwd: Path, rng: str) -> set[bytes]:
    """Raw byte paths changed in ``rng`` (Git paths need not be UTF-8; never fail on decoding)."""
    out = run_git(["--no-optional-locks", "diff", "--name-only", "-z", rng, "--"], cwd=cwd, timeout=60, text=False)
    if out.returncode != 0:
        detail = out.stderr.decode("utf-8", "replace").strip() or f"exit {out.returncode}"
        raise RuntimeError(f"git diff --name-only failed: {detail}")
    return {p for p in out.stdout.split(b"\0") if p}


def display_paths(paths: Iterable[bytes]) -> list[str]:
    return sorted({p.decode("utf-8", "replace") for p in paths})


def _classify_drift_policy(
    ahead: int, trunk_raw: set[bytes], overlap_raw: set[bytes], workflow_raw: set[bytes], generated_only: bool = False,
) -> str:
    if ahead == 0:
        return "clean"
    if workflow_raw:
        return "workflow_rebase_required"
    if overlap_raw and generated_only:
        return "generated_rebase_required"
    if overlap_raw:
        return "overlap_rebase_required"
    if trunk_raw and all(_is_lockfile(p) for p in trunk_raw):
        return "lockfile_only"
    return "disjoint"


def _collect_drift_inputs(
    cwd: Path, trunk_ref: str, head_ref: str, remote: str, branch: str, fetch: bool
) -> tuple[str, int, set[bytes], set[bytes]]:
    if fetch:
        proc = _facade._run_git(["fetch", "--", remote, branch], cwd=cwd, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(git_err(proc, "fetch"))
    proc = _facade._run_git(["merge-base", trunk_ref, head_ref], cwd=cwd)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(git_err(proc, "merge-base"))
    merge_base = proc.stdout.strip()
    proc = _facade._run_git(["rev-list", "--count", f"{merge_base}..{trunk_ref}"], cwd=cwd)
    if proc.returncode != 0:
        raise RuntimeError(git_err(proc, "rev-list"))
    ahead = int(proc.stdout.strip() or 0)
    trunk_raw = diff_name_bytes(cwd, f"{merge_base}..{trunk_ref}")
    pr_raw = diff_name_bytes(cwd, f"{merge_base}..{head_ref}")
    return merge_base, ahead, trunk_raw, pr_raw


def assess_trunk_drift(
    repo_path: str | Path,
    head_ref: str = "HEAD",
    *,
    base_branch: Optional[str] = None,
    default_branch: str = "main",
    remote: str = "origin",
    fetch: bool = False,
    workflow_globs: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Compare files changed on `<remote>/<base>` vs. the PR since their merge-base.

    ``base_branch`` (a stacked PR's true ``baseRefName``) takes precedence over ``default_branch``.
    ``policy`` tiers the drift: ``clean`` (trunk not ahead), ``workflow_rebase_required`` (trunk touched a
    CI definition matching ``workflow_globs``, the forge's; default `DEFAULT_WORKFLOW_GLOBS`), ``generated_rebase_required`` (every overlapping file is ``linguist-generated``
    per the trunk ref's ``.gitattributes``), ``overlap_rebase_required`` (trunk and PR touched the same file),
    ``lockfile_only`` (trunk only touched lockfiles), ``disjoint`` (anything else), or ``unavailable`` on
    error; ``rebase_required`` is True only for the ``*_rebase_required`` policies. A failed attribute lookup
    reports ``generated_attr_checked: False`` and keeps ``overlap_rebase_required``.
    """
    try:
        cwd = Path(repo_path)
        branch = validate_default_branch(base_branch or default_branch)
        remote = validate_remote(remote)
        head_ref = validate_git_ref(head_ref, "head_ref")
        trunk_ref = f"{remote}/{branch}"
        merge_base, ahead, trunk_raw, pr_raw = _collect_drift_inputs(cwd, trunk_ref, head_ref, remote, branch, fetch)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False, "has_drift": False, "has_overlap": False, "overlapping_files": [],
            "policy": "unavailable", "rebase_required": False, "workflow_files": [], "error": str(exc),
            "generated_overlapping_files": [], "non_generated_overlapping_files": [],
            "generated_only_overlap": False, "generated_attr_checked": False,
        }
    overlap_raw = trunk_raw & pr_raw
    globs = tuple(DEFAULT_WORKFLOW_GLOBS if workflow_globs is None else workflow_globs)
    workflow_raw = {p for p in trunk_raw if any(fnmatch.fnmatchcase(p.decode("utf-8", "replace"), g) for g in globs)}
    overlapping = display_paths(overlap_raw)
    gen_raw, gen_checked = classify_generated_paths(cwd, trunk_ref, overlap_raw)
    generated_only = bool(overlap_raw) and gen_checked and len(gen_raw) == len(overlap_raw)
    policy = _classify_drift_policy(ahead, trunk_raw, overlap_raw, workflow_raw, generated_only)
    return {
        "ok": True,
        "trunk_ref": trunk_ref,
        "head_ref": head_ref,
        "merge_base": merge_base,
        "trunk_commits_ahead": ahead,
        "trunk_files": display_paths(trunk_raw),
        "pr_files": display_paths(pr_raw),
        "overlapping_files": overlapping,
        "has_drift": ahead > 0,
        "has_overlap": bool(overlapping),
        "policy": policy,
        "rebase_required": policy in _REBASE_REQUIRED_POLICIES,
        "workflow_files": display_paths(workflow_raw),
        "generated_overlapping_files": display_paths(gen_raw),
        "non_generated_overlapping_files": display_paths(overlap_raw - gen_raw),
        "generated_only_overlap": generated_only,
        "generated_attr_checked": gen_checked,
    }


def verify_commit(cwd: Path, rev: str) -> Optional[str]:
    proc = _facade._run_git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], cwd=cwd)
    sha = proc.stdout.strip() if proc.returncode == 0 else ""
    return sha or None


def remote_branch_commit(cwd: Path, remote: str, branch: str) -> Optional[str]:
    """The commit ``branch`` points to on ``remote`` right now (`git ls-remote`, read-only: no ref is updated), else
    ``None`` (unreachable remote, missing branch, ambiguous or malformed answer)."""
    try:
        ref = f"refs/heads/{validate_default_branch(branch)}"
        proc = _facade._run_git(["ls-remote", "--exit-code", remote, ref], cwd=cwd, timeout=60)
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    shas = {sha.lower() for sha, _, name in (line.partition("\t") for line in proc.stdout.splitlines()) if name == ref}
    sha = shas.pop() if len(shas) == 1 else ""
    return sha if FULL_SHA_RE.fullmatch(sha) else None


def fetch_refspec(cwd: Path, remote: str, refspec: str) -> bool:
    return _facade._run_git(["fetch", "--no-tags", "--", remote, refspec], cwd=cwd, timeout=120).returncode == 0


def fetch_branch(cwd: Path, remote: str, branch: str) -> bool:
    return fetch_refspec(cwd, remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")


def seed_stacked_branch(
    repo_path: str | Path,
    base_branch: str,
    branch_name: str,
    *,
    remote: str = "origin",
) -> dict[str, Any]:
    """Create local ``branch_name`` at the tip of ``base_branch`` without touching any checkout.

    Resolves ``refs/heads/<base_branch>`` then ``refs/remotes/<remote>/<base_branch>``. Hermes's
    worktree dispatcher checks out an existing branch as-is, so a seeded branch anchors a stacked
    card's worktree on its parent. Raises ``ValueError`` only for unsafe names; every git problem
    (not a repo, base ref missing) returns ``{"ok": False, "seeded": False, "reason": ...}``.
    """
    base = validate_default_branch(base_branch)
    branch = validate_default_branch(branch_name)
    remote = validate_remote(remote)
    out: dict[str, Any] = {
        "ok": False, "seeded": False, "branch_name": branch, "base_branch": base,
        "base_commit": None, "base_ref": None,
    }
    cwd = Path(repo_path).expanduser()
    try:
        if not (cwd / ".git").exists():
            return {**out, "reason": f"not a git repository: {cwd}"}
        probe = _facade._run_git(["rev-parse", "--is-inside-work-tree"], cwd=cwd)
        if probe.returncode != 0:
            return {**out, "reason": git_err(probe, "rev-parse")}
        fmt = _facade._run_git(["check-ref-format", "--branch", branch], cwd=cwd)
        if fmt.returncode != 0:
            return {**out, "reason": f"invalid branch name {branch!r}"}
        existing = verify_commit(cwd, f"refs/heads/{branch}")
        if existing:
            return {**out, "ok": True, "already_exists": True, "base_commit": existing,
                    "base_ref": f"refs/heads/{branch}", "reason": "branch already exists"}
        for ref in (f"refs/heads/{base}", f"refs/remotes/{remote}/{base}"):
            sha = verify_commit(cwd, ref)
            if sha:
                made = _facade._run_git(["branch", "--no-track", "--", branch, sha], cwd=cwd)
                if made.returncode != 0:
                    return {**out, "reason": git_err(made, "branch")}
                return {**out, "ok": True, "seeded": True, "base_commit": sha, "base_ref": ref}
        return {**out, "reason": f"base branch {base!r} not found locally (refs/heads or {remote}/)"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {**out, "reason": str(exc)}
