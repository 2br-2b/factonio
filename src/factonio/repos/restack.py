"""Stacked Changes (GitHub PRs / GitLab MRs): true-base patch-ids and clean-worktree restacks of one Change or a
whole stack (``restack_change`` rows); GitLab reads, retargets and lists children through its Forge Adapter."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from ..config.config import get_repo, resolve_generated_rebuild_command
from ..foundation.git_cli import git_err
from ..foundation.validators import is_full_sha, normalize_repo, validate_default_branch, validate_full_sha, validate_pr_number
from .generated import (
    ConflictReport,
    amend_rebuilt_tip,
    classify_restack_overlap,
    recover_generated_conflicts,
    restack_continuity,
    run_git_lossy,
    run_guarded_rebuild,
)
from .git_ops import (
    compute_patch_id,
    display_paths,
    fetch_branch,
    fetch_refspec,
    gh_call_kwargs,
    gh_repo_arg,
    is_local_only_repo,
    local_only_error,
    repo_host,
    validate_git_ref,
    validate_remote,
    verify_commit,
)
from .forge import FORGE_ERRORS, fetch_change_head, inspect_forge_change, is_github, repo_forge, repo_identity
from .pause_gate import forge_pause_refusal
from .pr_gate import fetch_head_branch_quietly, inspect_pr_gate
from .registry import registered_checkout

# Patch seams (`factonio.repos._run_gh`, ...) resolve through the package facade at call time.
_facade = sys.modules[__package__]


def inspect_pr_patch_id(
    repo_spec: str,
    pr_number: int,
    *,
    base_ref: Optional[str] = None,
    remote: str = "origin",
    fetch: bool = False,
) -> dict[str, Any]:
    """Stable patch-id of a live PR measured against its true base (``<remote>/<baseRefName>``)."""
    gate = inspect_pr_gate(repo_spec, pr_number, check_trunk_drift=False, record_trail=False)
    if not gate.get("ok"):
        return {**gate, "patch_id": None}
    out: dict[str, Any] = {
        "ok": False,
        "repo": gate["repo"],
        "pr_number": gate["pr_number"],
        "base_branch": gate.get("base_branch"),
        "default_branch": gate.get("default_branch"),
        "is_stacked": gate.get("is_stacked"),
        "head_sha": gate.get("head_sha"),
        "base_ref": None,
        "merge_base": None,
        "patch_id": None,
    }
    try:
        remote = validate_remote(remote)
        entry, cwd = registered_checkout(repo_spec)
        if cwd is None:
            return {**out, "error": "local checkout not registered or missing"}
        base_branch = validate_default_branch(gate.get("base_branch") or gate.get("default_branch") or "main")
        head = validate_full_sha(gate.get("head_sha"), "head_sha")
        if fetch:
            _fetch_patch_id_refs(cwd, remote, base_branch, head, gate.get("head_branch"), entry, pr_number)
        resolved_base = validate_git_ref(base_ref, "base_ref") if base_ref else f"{remote}/{base_branch}"
        if not verify_commit(cwd, head):
            return {**out, "base_ref": resolved_base, "error": f"PR head {head} is not available locally (try fetch=True)"}
        mb = _facade._run_git(["merge-base", resolved_base, head], cwd=cwd)
        if mb.returncode != 0 or not mb.stdout.strip():
            return {**out, "base_ref": resolved_base, "error": git_err(mb, "merge-base")}
        patch_id = compute_patch_id(cwd, head, base_ref=resolved_base)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return {**out, "error": str(exc)}
    return {**out, "ok": True, "base_ref": resolved_base, "merge_base": mb.stdout.strip(), "patch_id": patch_id}


def _fetch_patch_id_refs(
    cwd: Path, remote: str, base_branch: str, head: str, head_branch: Optional[str], entry: Optional[dict[str, Any]],
    pr_number: int,
) -> None:
    fetch_branch(cwd, remote, base_branch)
    if verify_commit(cwd, head):
        return
    fetch_head_branch_quietly(cwd, remote, head_branch)
    # A fork's source branch may share a target branch name: fetching it succeeds without the exact head.
    if not verify_commit(cwd, head):
        fetch_change_head(cwd, remote, entry, int(pr_number))


def _forge_entry(full_repo: str) -> Optional[dict[str, Any]]:
    """The registered entry of a non-GitHub forge (its Changes route through the Forge Adapter), else ``None``."""
    entry = get_repo(full_repo)
    return entry if entry is not None and not is_github(entry) else None


def _forge_change_view(entry: dict[str, Any], number: int) -> Optional[dict[str, Any]]:
    """`_gh_pr_view`'s ``gh``-shaped fields of a merge request read through its Forge Adapter."""
    try:
        state = inspect_forge_change(entry, number)
    except FORGE_ERRORS:
        return None
    return {"headRefOid": state.head_sha, "headRefName": state.head_branch, "baseRefName": state.base_branch,
            "state": state.state.upper(), "number": state.change_id}


def _gh_pr_view(full_repo: str, pr_number: int, fields: str, host: Optional[str] = None) -> Optional[dict[str, Any]]:
    entry = _forge_entry(full_repo)
    if entry is not None:
        return _forge_change_view(entry, int(pr_number))
    try:
        proc = _facade._run_gh(
            ["pr", "view", str(int(pr_number)), "--repo", gh_repo_arg(full_repo, host), "--json", fields],
            **gh_call_kwargs(host),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _verify_or_fetch_commit(cwd: Path, ref: str, fetch_fn: Callable[[], Any]) -> Optional[str]:
    sha = verify_commit(cwd, ref)
    if not sha and fetch_fn():
        sha = verify_commit(cwd, ref)
    return sha


def _resolve_explicit_old_base(cwd: Path, remote: str, old_base_sha: str) -> tuple[Optional[str], str]:
    ref = validate_full_sha(old_base_sha, "old_base_sha")
    sha = _verify_or_fetch_commit(cwd, ref, lambda: fetch_refspec(cwd, remote, ref))
    if not sha:
        raise RuntimeError(f"old_base_sha {ref!r} is not available locally")
    return sha, "old_base_sha"


def _resolve_parent_pr_base(
    cwd: Path, full_repo: str, remote: str, parent_pr: int, host: Optional[str] = None,
) -> Optional[tuple[Optional[str], str]]:
    parent = _gh_pr_view(full_repo, parent_pr, "headRefOid,headRefName,baseRefName,state", host) or {}
    oid = str(parent.get("headRefOid") or "").lower()
    sha = is_full_sha(oid) and _verify_or_fetch_commit(
        cwd, oid, lambda: fetch_change_head(cwd, remote, get_repo(full_repo), parent_pr)
    )
    return (sha, f"parent_pr #{int(parent_pr)}") if sha else None


def _resolve_old_branch_base(
    cwd: Path, remote: str, old_base_branch: Optional[str], target_base: str
) -> Optional[tuple[Optional[str], str]]:
    if not old_base_branch or old_base_branch == target_base:
        return None
    fetch_branch(cwd, remote, old_base_branch)
    sha = verify_commit(cwd, f"refs/remotes/{remote}/{old_base_branch}")
    return (sha, f"{remote}/{old_base_branch}") if sha else None


def _resolve_old_base(
    cwd: Path,
    full_repo: str,
    *,
    remote: str,
    old_base_sha: Optional[str],
    parent_pr: Optional[int],
    old_base_branch: Optional[str],
    target_base: str,
    host: Optional[str] = None,
) -> tuple[Optional[str], str]:
    """Commit the PR's own commits were stacked on: explicit sha -> parent PR head -> old base branch."""
    if old_base_sha:
        return _resolve_explicit_old_base(cwd, remote, old_base_sha)
    from_parent = (
        _resolve_parent_pr_base(cwd, full_repo, remote, parent_pr, host) if parent_pr is not None else None
    )
    return (
        from_parent
        or _resolve_old_branch_base(cwd, remote, old_base_branch, target_base)
        or (None, "none")
    )


def _record_restack(result: dict[str, Any], *, repo_slug: str, workstream: Optional[str],
                    card_id: Optional[str], actor: Optional[str]) -> None:
    from ..trail import record_transition

    if result.get("refused"):
        outcome = "refused"
    elif result.get("conflict"):
        outcome = "conflict"
    elif not result.get("ok"):
        outcome = "error"
    else:
        outcome = "continuous" if result.get("verdict_continuous") else "reverify_required"
    why = result.get("error") or (
        f"PR #{result.get('pr_number')} restacked onto {result.get('target_base')}: "
        + ("patch-id unchanged" if result.get("verdict_continuous") else "patch-id changed; re-verify")
    )
    keys = (
        "head_branch", "old_head_sha", "new_head_sha", "old_base_branch", "target_base",
        "old_base_commit", "old_base_source", "rebase_mode", "before_patch_id", "after_patch_id",
        "verdict_continuous", "reverify_required", "conflict", "conflict_files", "pushed", "retargeted", "dry_run",
        "generated_conflict_files", "generated_only_conflict", "generated_overlapping_files",
        "generated_overlap_checked", "generated_rebuilt",
    )
    record_transition(
        "restack_change",
        workstream=workstream or "",
        repo_slug=repo_slug,
        phase="gate",
        card_id=card_id or "",
        actor=actor,
        why=str(why)[:500],
        evidence={"change_id": result.get("pr_number"), **{k: result.get(k) for k in keys}},
        result=outcome,
    )


def _validate_restack_args(
    pr_number: int,
    parent_pr: Optional[int],
    remote: str,
    new_base: Optional[str],
    verified_head_sha: Optional[str],
    old_base_sha: Optional[str],
) -> tuple[int, Optional[int], str, Optional[str], Optional[str], Optional[str]]:
    pr_number = validate_pr_number(pr_number)
    if parent_pr is not None:
        parent_pr = validate_pr_number(parent_pr, "parent_pr")
    remote = validate_remote(remote)
    if new_base is not None:
        new_base = validate_default_branch(new_base)
    if verified_head_sha is not None:
        verified_head_sha = validate_full_sha(verified_head_sha, "verified_head_sha")
    if old_base_sha is not None:
        old_base_sha = validate_full_sha(old_base_sha, "old_base_sha")
    return pr_number, parent_pr, remote, new_base, verified_head_sha, old_base_sha


def _fetch_restack_refs(
    cwd: Path, remote: str, *, target_base: str, target_ref: str, head_branch: str, old_head: str, pr_number: int,
    entry: Optional[dict[str, Any]],
) -> Optional[str]:
    if not fetch_branch(cwd, remote, target_base) and not verify_commit(cwd, f"refs/remotes/{target_ref}"):
        return f"cannot fetch {remote} {target_base}"
    if not verify_commit(cwd, old_head):
        if not fetch_branch(cwd, remote, head_branch) or not verify_commit(cwd, old_head):
            fetch_change_head(cwd, remote, entry, pr_number)
    if not verify_commit(cwd, old_head):
        return f"PR head {old_head} is not available locally after fetch"
    return None


def _rebase_failure(
    wt: Path, rebased: Any, target_ref: str, rebuild_cmd: Optional[list[str]], result: dict[str, Any]
) -> Optional[dict[str, Any]]:
    """``None`` when a generated-only conflict was rebuilt and the rebase completed; else the aborted failure."""
    report = ConflictReport()
    reason = recover_generated_conflicts(wt, target_ref, rebuild_cmd, report)
    result.update(
        generated_conflict_files=display_paths(report.generated), generated_only_conflict=report.generated_only,
    )
    if reason is None:
        result["generated_rebuilt"] = True
        return None
    run_git_lossy(wt, ["rebase", "--abort"], timeout=60)
    output = (rebased.stderr or rebased.stdout or "").strip()
    conflict = bool(report.conflicts) or "conflict" in output.lower()
    detail = reason if report.conflicts else (output.splitlines() or ["unknown"])[-1]
    return {
        "conflict": conflict,
        "conflict_files": display_paths(report.conflicts),
        "error": ("rebase conflict: " if conflict else "rebase failed: ") + detail,
    }


def _tip_is_target(wt: Path, target_ref: str) -> Optional[bool]:
    """Whether the rebase dropped every PR commit (``HEAD == target_ref``); ``None`` when either is unresolvable."""
    head, target = verify_commit(wt, "HEAD"), verify_commit(wt, target_ref)
    if not head or not target:
        return None
    return head == target


def _rebuild_at_tip(
    wt: Path, target_ref: str, rebuild_cmd: Optional[list[str]], generated_overlap: set[bytes], result: dict[str, Any]
) -> Optional[str]:
    """Re-run the operator rebuild at the rebased tip when generated files overlapped; amend if output changed.

    The tip is never rebuilt when no PR commit survived the rebase: amending would rewrite ``target_ref`` itself.
    """
    if not rebuild_cmd or result["noop"] or not (generated_overlap or result["generated_rebuilt"]):
        return None
    at_target = _tip_is_target(wt, target_ref)
    if at_target is not False:
        result["generated_rebuilt"] = False
        return None if at_target else "generated rebuild at the rebased tip failed closed: cannot resolve HEAD or the target base"
    error, changed = run_guarded_rebuild(wt, target_ref, rebuild_cmd, generated_overlap)
    if error is None and changed:
        error = amend_rebuilt_tip(wt)
        result["generated_rebuilt"] = error is None
    if error is None:
        return None
    result["generated_rebuilt"] = False
    return f"generated rebuild at the rebased tip failed closed: {error}"


def _rebase_in_worktree(
    wt: Path, result: dict[str, Any], *, old_head: str, old_base_commit: Optional[str], target_ref: str,
    rebuild_cmd: Optional[list[str]], generated_overlap: set[bytes],
) -> Optional[dict[str, Any]]:
    """Rebase (recovering generated-only conflicts), rebuild at the tip; failure updates or ``None``."""
    rebase_args = ["-c", "rebase.updateRefs=false", "-c", "rebase.autoStash=false", "rebase", "--no-autosquash"]
    if old_base_commit:
        result["rebase_mode"] = "onto"
        rebase_args += ["--onto", target_ref, old_base_commit]
    else:
        result["rebase_mode"] = "plain"
        rebase_args.append(target_ref)
    rebased = run_git_lossy(wt, rebase_args)
    if rebased.returncode != 0:
        failure = _rebase_failure(wt, rebased, target_ref, rebuild_cmd, result)
        if failure is not None:
            return failure
    result["noop"] = verify_commit(wt, "HEAD") == old_head
    tip_error = _rebuild_at_tip(wt, target_ref, rebuild_cmd, generated_overlap, result)
    return {"error": tip_error} if tip_error else None


def _restack_publish(
    finish: Callable[..., dict[str, Any]],
    result: dict[str, Any],
    wt: Path,
    *,
    head_branch: str,
    old_head: str,
    new_head: str,
    remote: str,
    push: bool,
    retarget: bool,
    dry_run: bool,
    pr_number: int,
    full_repo: str,
    old_base_branch: Any,
    target_base: str,
    host: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if not dry_run and push and not result["noop"]:
        pushed = _facade._run_git(
            ["push", f"--force-with-lease=refs/heads/{head_branch}:{old_head}", remote,
             f"{new_head}:refs/heads/{head_branch}"],
            cwd=wt, timeout=180,
        )
        if pushed.returncode != 0:
            return finish(error=git_err(pushed, "push --force-with-lease"))
        result["pushed"] = True
    if not dry_run and retarget and old_base_branch != target_base:
        forge_entry = _forge_entry(full_repo)
        if forge_entry is not None:
            try:
                repo_forge(forge_entry).retarget_change(repo_identity(forge_entry), pr_number, target_base)
            except FORGE_ERRORS as exc:
                return finish(error=f"retarget to {target_base} failed: {exc}")
            result["retargeted"] = True
            return None
        edit = _facade._run_gh(
            ["pr", "edit", str(pr_number), "--repo", gh_repo_arg(full_repo, host), "--base", target_base],
            **gh_call_kwargs(host, timeout=60),
        )
        if edit.returncode != 0:
            detail = (edit.stderr or edit.stdout or f"gh exit {edit.returncode}").strip()
            return finish(error=f"gh pr edit --base {target_base} failed: {detail}")
        result["retargeted"] = True
    return None


def _restack_in_worktree(
    finish: Callable[..., dict[str, Any]],
    result: dict[str, Any],
    cwd: Path,
    wt: Path,
    *,
    old_head: str,
    old_base_commit: Optional[str],
    target_ref: str,
    head_branch: str,
    remote: str,
    push: bool,
    retarget: bool,
    dry_run: bool,
    pr_number: int,
    full_repo: str,
    old_base_branch: Any,
    target_base: str,
    rebuild_cmd: Optional[list[str]] = None,
    host: Optional[str] = None,
) -> dict[str, Any]:
    added = _facade._run_git(["worktree", "add", "--detach", str(wt), old_head], cwd=cwd, timeout=120)
    if added.returncode != 0:
        return finish(error=git_err(added, "worktree add"))
    generated_overlap, overlap_checked = classify_restack_overlap(wt, target_ref, old_head, old_base_commit)
    result.update(
        generated_overlapping_files=display_paths(generated_overlap), generated_overlap_checked=overlap_checked,
    )
    failure = _rebase_in_worktree(
        wt, result, old_head=old_head, old_base_commit=old_base_commit, target_ref=target_ref,
        rebuild_cmd=rebuild_cmd, generated_overlap=generated_overlap,
    )
    if failure is not None:
        return finish(**failure)
    new_head = verify_commit(wt, "HEAD")
    if not new_head:
        return finish(error="cannot resolve rebased HEAD")
    result["new_head_sha"] = new_head
    try:
        result["after_patch_id"] = compute_patch_id(wt, new_head, base_ref=target_ref)
    except (ValueError, RuntimeError) as exc:
        result["after_patch_note"] = str(exc)
    continuous = restack_continuity(
        result["before_patch_id"], result["after_patch_id"], generated_rebuilt=bool(result["generated_rebuilt"]),
        generated_overlap=bool(generated_overlap), overlap_checked=overlap_checked,
    )
    result.update(verdict_continuous=continuous, reverify_required=not continuous)

    stop = _restack_publish(
        finish, result, wt, head_branch=head_branch, old_head=old_head, new_head=new_head, remote=remote,
        push=push, retarget=retarget, dry_run=dry_run, pr_number=pr_number, full_repo=full_repo,
        old_base_branch=old_base_branch, target_base=target_base, host=host,
    )
    if stop is not None:
        return stop
    return finish(ok=True)


def _initial_restack_result(gate: dict[str, Any], full_repo: str, pr_number: int, dry_run: bool) -> dict[str, Any]:
    return {
        "ok": False,
        "repo": full_repo,
        "pr_number": pr_number,
        "head_branch": gate.get("head_branch"),
        "old_head_sha": gate.get("head_sha"),
        "new_head_sha": None,
        "old_base_branch": gate.get("base_branch"),
        "target_base": None,
        "old_base_commit": None,
        "old_base_source": None,
        "rebase_mode": None,
        "before_patch_id": None,
        "after_patch_id": None,
        "verdict_continuous": False,
        "reverify_required": True,
        "conflict": False,
        "conflict_files": [],
        "pushed": False,
        "retargeted": False,
        "dry_run": bool(dry_run),
        "noop": False,
        "generated_conflict_files": [],
        "generated_only_conflict": False,
        "generated_overlapping_files": [],
        "generated_overlap_checked": False,
        "generated_rebuilt": False,
    }


def _validate_restack_gate(
    gate: dict[str, Any], cwd: Optional[Path], pr_number: int, new_base: Optional[str]
) -> tuple[Optional[str], Optional[Path], tuple[str, str, str]]:
    """Refusal message (or None), checkout, and validated ``(head_branch, old_head, target_base)``."""
    unset = ("", "", "")
    if not gate.get("ok"):
        return str(gate.get("error") or "PR gate inspection failed"), None, unset
    if str(gate.get("state") or "").upper() != "OPEN":
        return f"PR #{pr_number} is {gate.get('state')}; only OPEN PRs can be restacked", None, unset
    if cwd is None:
        return "local checkout not registered or missing", None, unset
    try:
        head_branch = validate_default_branch(str(gate.get("head_branch") or ""))
        old_head = validate_full_sha(gate.get("head_sha"), "head_sha")
        target_base = validate_default_branch(new_base or gate.get("default_branch") or "main")
    except ValueError as exc:
        return str(exc), None, unset
    return None, cwd, (head_branch, old_head, target_base)


def _record_before_patch_id(result: dict[str, Any], cwd: Path, head: str, before_ref: str) -> None:
    try:
        result["before_patch_id"] = compute_patch_id(cwd, head, base_ref=before_ref)
    except (ValueError, RuntimeError) as exc:
        result["before_patch_note"] = str(exc)


def _cleanup_restack_worktree(cwd: Path, tmp_root: Path, wt: Path) -> None:
    if wt.exists():
        _facade._run_git(["worktree", "remove", "--force", str(wt)], cwd=cwd, timeout=120)
    shutil.rmtree(tmp_root, ignore_errors=True)
    _facade._run_git(["worktree", "prune"], cwd=cwd)


def _pause_names(repo_spec: str) -> tuple[str, str]:
    """``(full repo, Trail slug)`` of ``repo_spec`` for the pause gate; never raises."""
    entry = get_repo(repo_spec)
    try:
        return (str(entry["repo"]), str(entry.get("slug") or "")) if entry else normalize_repo(repo_spec)
    except ValueError:  # an unparseable spec: no Build Card can have recorded it, and the forge read refuses it
        return str(repo_spec), str(repo_spec)


def _pause_refused(result: dict[str, Any], paused: dict[str, Any], *, slug: str, card_id: Optional[str],
                   actor: Optional[str]) -> dict[str, Any]:
    """``result`` refused by the pause gate (`forge_pause_refusal`), with its refused ``restack_change`` row against
    the paused Workstream. A ``state_unknown`` refusal records nothing: that row would become the Workstream's Trail
    history, which its next state read would count as known."""
    result.update(ok=False, refused=True, error=paused["error"], workstream=paused["workstream"])
    if "blocked_by" in paused:
        result["blocked_by"] = paused["blocked_by"]
    else:
        _record_restack(result, repo_slug=slug, workstream=paused["workstream"], card_id=card_id, actor=actor)
    return result


def _paused_restack(repo_spec: str, pr_number: int, dry_run: bool, *, workstream: Optional[str],
                    card_id: Optional[str], actor: Optional[str]) -> Optional[dict[str, Any]]:
    """A restack refused by the pause gate before any Git or forge call (`_pause_refused`); ``None`` when the
    restack may proceed."""
    full_repo, slug = _pause_names(repo_spec)
    paused = forge_pause_refusal(workstream, full_repo, pr_number, "restacking")
    if paused is None:
        return None
    return _pause_refused(_initial_restack_result({}, full_repo, pr_number, dry_run), paused, slug=slug,
                          card_id=card_id, actor=actor)


def _paused_stack(repo_spec: str, out: dict[str, Any], targets: list[Any], kwargs: dict[str, Any]
                  ) -> Optional[dict[str, Any]]:
    """A stack restack refused by the pause gate (`_pause_refused`) for the explicit ``workstream``, else for each
    Workstream whose Build Card recorded one of ``targets`` (the parent Change, the from-branch); ``None`` when it
    may proceed. Each child restack is checked again for its own Workstream (`restack_pr`)."""
    full_repo, slug = _pause_names(repo_spec)
    workstream = kwargs.get("workstream")
    for target in [None] if isinstance(workstream, str) and workstream.strip() else targets:
        paused = forge_pause_refusal(workstream, full_repo, target, "restacking")
        if paused is not None:
            result = {**out, "pr_number": out.get("parent_pr"), "dry_run": bool(kwargs.get("dry_run"))}
            return _pause_refused(result, paused, slug=slug, card_id=kwargs.get("card_id"), actor=kwargs.get("actor"))
    return None


def restack_pr(
    repo_spec: str,
    pr_number: int,
    *,
    new_base: Optional[str] = None,
    old_base_sha: Optional[str] = None,
    parent_pr: Optional[int] = None,
    verified_head_sha: Optional[str] = None,
    remote: str = "origin",
    push: bool = True,
    retarget: bool = True,
    dry_run: bool = False,
    workstream: Optional[str] = None,
    card_id: Optional[str] = None,
    actor: Optional[str] = None,
) -> dict[str, Any]:
    """Rebase an open PR onto ``new_base`` in a throwaway linked worktree and report verdict continuity.

    The registered checkout is never checked out or modified: the rebase runs in a temporary
    ``git worktree add --detach`` that is always removed. With a known old base commit
    (``old_base_sha`` -> ``parent_pr`` head -> ``<remote>/<old base>``) the rebase is
    ``--onto <remote>/<new_base> <old_base>``, which replays only the PR's own commits even when the
    parent was squash-merged and its branch deleted. ``verdict_continuous`` is true when the stable
    patch-id before (vs. the old base) equals the patch-id after (vs. the new base), and no
    ``linguist-generated`` file (per ``<remote>/<new_base>``'s ``.gitattributes``) overlapped or was rebuilt.

    A conflict aborts cleanly unless every conflicting file is generated and the operator configured a
    ``generated_rebuild_command`` for the repo; then the command rebuilds them under fail-closed guards
    (see `repos.generated`) and the rebase continues, always forcing re-verification.

    While the Workstream (``workstream``, else each one that recorded or published the Change:
    `recording_workstreams`) is paused, or its state is unknown, it refuses before any Git or forge call
    (``refused: True``; ``blocked_by: state_unknown`` when unknown).
    """
    pr_number, parent_pr, remote, new_base, verified_head_sha, old_base_sha = _validate_restack_args(
        pr_number, parent_pr, remote, new_base, verified_head_sha, old_base_sha,
    )
    paused = _paused_restack(repo_spec, pr_number, dry_run, workstream=workstream, card_id=card_id, actor=actor)
    if paused is not None:
        return paused

    gate = inspect_pr_gate(repo_spec, pr_number, check_trunk_drift=False, record_trail=False)
    entry, cwd = registered_checkout(repo_spec)
    full_repo = str(gate.get("repo") or (entry or {}).get("repo") or normalize_repo(repo_spec)[0])
    repo_slug = str((entry or {}).get("slug") or normalize_repo(full_repo)[1])
    result = _initial_restack_result(gate, full_repo, pr_number, dry_run)

    def finish(**updates: Any) -> dict[str, Any]:
        result.update(updates)
        _record_restack(result, repo_slug=repo_slug, workstream=workstream, card_id=card_id, actor=actor)
        return result

    gate_error, checkout, (head_branch, old_head, target_base) = _validate_restack_gate(
        gate, cwd, pr_number, new_base
    )
    if gate_error is not None or checkout is None:
        return finish(error=gate_error)
    try:
        rebuild_cmd = resolve_generated_rebuild_command(entry)
        host = repo_host(entry)
    except ValueError as exc:
        return finish(error=str(exc))
    cwd = checkout
    old_base_branch = gate.get("base_branch")
    result["target_base"] = target_base
    target_ref = f"{remote}/{target_base}"

    fetch_error = _fetch_restack_refs(
        cwd, remote, target_base=target_base, target_ref=target_ref, head_branch=head_branch,
        old_head=old_head, pr_number=pr_number, entry=entry,
    )
    if fetch_error is not None:
        return finish(error=fetch_error)

    try:
        old_base_commit, source = _resolve_old_base(
            cwd, full_repo, remote=remote, old_base_sha=old_base_sha, parent_pr=parent_pr,
            old_base_branch=str(old_base_branch) if old_base_branch else None, target_base=target_base, host=host,
        )
    except (ValueError, RuntimeError) as exc:
        return finish(error=str(exc))
    result.update(old_base_commit=old_base_commit, old_base_source=source)

    before_ref = old_base_commit or (f"{remote}/{old_base_branch}" if old_base_branch else target_ref)
    _record_before_patch_id(result, cwd, verified_head_sha or old_head, before_ref)

    tmp_root = Path(_facade.tempfile.mkdtemp(prefix="factonio-restack-"))
    wt = tmp_root / "wt"
    result["temp_worktree"] = str(wt)
    try:
        return _restack_in_worktree(
            finish, result, cwd, wt, old_head=old_head, old_base_commit=old_base_commit, target_ref=target_ref,
            head_branch=head_branch, remote=remote, push=push, retarget=retarget, dry_run=dry_run,
            pr_number=pr_number, full_repo=full_repo, old_base_branch=old_base_branch, target_base=target_base,
            rebuild_cmd=rebuild_cmd, host=host,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return finish(error=str(exc))
    finally:
        _cleanup_restack_worktree(cwd, tmp_root, wt)


def _list_open_child_prs(
    full_repo: str, from_branch: str, host: Optional[str] = None,
) -> tuple[Optional[str], list[int]]:
    """Open PR numbers targeting ``from_branch``, or an error message."""
    entry = _forge_entry(full_repo)
    if entry is not None:
        try:
            changes = repo_forge(entry).list_open_changes(repo_identity(entry), base_branch=from_branch)
        except FORGE_ERRORS as exc:
            return f"listing open changes failed: {str(exc)[:200]}", []
        return None, sorted(int(c.change_id) for c in changes if isinstance(c.change_id, int))
    proc = _facade._run_gh([
        "pr", "list", "--repo", gh_repo_arg(full_repo, host), "--base", from_branch, "--state", "open",
        "--json", "number,headRefName,headRefOid,baseRefName", "--limit", "100",
    ], **gh_call_kwargs(host))
    if proc.returncode != 0:
        return f"gh pr list failed: {(proc.stderr or proc.stdout or '').strip()[:200]}", []
    try:
        children = json.loads(proc.stdout or "[]")
    except ValueError:
        return "gh pr list returned invalid JSON", []
    return None, sorted(int(c["number"]) for c in children if isinstance(c, dict) and c.get("number"))


def _apply_parent_stack_defaults(parent: dict[str, Any], out: dict[str, Any], kwargs: dict[str, Any]) -> None:
    """Default ``from_branch`` / ``new_base`` / ``old_base_sha`` from the parent PR (mutates ``out`` and ``kwargs``)."""
    from_branch = out["from_branch"] or (str(parent.get("headRefName") or "") or None)
    new_base = out["new_base"] or (str(parent.get("baseRefName") or "") or None)
    if parent.get("headRefOid") and not kwargs.get("old_base_sha"):
        kwargs["old_base_sha"] = str(parent["headRefOid"])
    out.update(from_branch=from_branch, new_base=new_base, parent_head_sha=parent.get("headRefOid"))


def _read_stack_parent(repo_spec: str, full_repo: str, parent_pr: int, host: Optional[str], out: dict[str, Any],
                       kwargs: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Read the parent PR and apply its stack defaults (`_apply_parent_stack_defaults`); the error, or the pause
    refusal of the head branch it names when no ``from_branch`` was given (`_paused_stack`), else ``None``."""
    given = out["from_branch"]
    parent = _gh_pr_view(full_repo, parent_pr, "headRefOid,headRefName,baseRefName,state", host)
    if parent is None:
        return {**out, "error": f"cannot read parent PR #{parent_pr}"}
    _apply_parent_stack_defaults(parent, out, kwargs)
    derived = out["from_branch"]
    return _paused_stack(repo_spec, out, [derived], kwargs) if derived and derived != given else None


def _validated_stack_args(parent_pr: Optional[int], from_branch: Optional[str],
                          new_base: Optional[str]) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """`restack_stack`'s optional arguments, each validated when given."""
    return (None if parent_pr is None else validate_pr_number(parent_pr, "parent_pr"),
            None if from_branch is None else validate_default_branch(from_branch),
            None if new_base is None else validate_default_branch(new_base))


def restack_stack(
    repo_spec: str,
    *,
    parent_pr: Optional[int] = None,
    from_branch: Optional[str] = None,
    new_base: Optional[str] = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Restack every open PR targeting ``from_branch`` (default: the parent PR's head branch).

    With ``parent_pr``, the parent's head commit becomes each child's ``old_base_sha`` and the
    parent's base branch is the default ``new_base`` (where the parent landed).

    While the Workstream (``workstream``, else each one whose Build Card recorded ``parent_pr`` or ``from_branch``)
    is paused, or its state is unknown, it refuses before any forge call, as `restack_pr` does.
    """
    parent_pr, from_branch, new_base = _validated_stack_args(parent_pr, from_branch, new_base)
    entry = get_repo(repo_spec)
    full_repo = str(entry["repo"]) if entry else normalize_repo(repo_spec)[0]
    out: dict[str, Any] = {
        "ok": False, "repo": full_repo, "parent_pr": parent_pr, "from_branch": from_branch,
        "new_base": new_base, "results": [],
    }
    identity = entry or {"repo": full_repo}
    if is_local_only_repo(identity):
        return {**out, "local_only": True, "error": local_only_error(identity, "restack")}
    paused = _paused_stack(repo_spec, out, [t for t in (parent_pr, from_branch) if t is not None], kwargs)
    if paused is not None:
        return paused
    host = repo_host(entry)
    if parent_pr is not None:
        stop = _read_stack_parent(repo_spec, full_repo, parent_pr, host, out, kwargs)
        if stop is not None:
            return stop
    from_branch, new_base = out["from_branch"], out["new_base"]
    if not from_branch:
        raise ValueError("restack_stack needs parent_pr or from_branch")
    list_error, numbers = _list_open_child_prs(full_repo, from_branch, host)
    if list_error is not None:
        return {**out, "error": list_error}
    results = [
        restack_pr(repo_spec, n, new_base=new_base, parent_pr=parent_pr, **kwargs) for n in numbers
    ]
    return {**out, "ok": all(r.get("ok") for r in results), "results": results}
