"""Exact-SHA publishing (``publish_change`` rows): push a verified local branch by SHA and open its Change with
live readback, routed per forge (GitHub ``gh``; GitLab through the Forge Adapter)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from ..config.config import get_repo, single_line
from ..foundation.git_cli import git_err
from ..foundation.ports import ChangeCreatedError, CreateChangeReq
from ..foundation.validators import (
    normalize_repo,
    validate_branch_field,
    validate_default_branch,
    validate_full_sha,
    validate_git_ref_name,
    validate_repo_path,
)
from ..foundation.vocabulary import contains_holdout_reference
from .git_ops import (
    gh_call_kwargs,
    gh_repo_arg,
    is_configured_remote,
    is_local_only_repo,
    local_only_error,
    repo_host,
    validate_remote,
    verify_commit,
)
from .forge import FORGE_ERRORS, entry_checkout, is_github, repo_forge, repo_forge_id, repo_identity
from .pr_gate import comment_id
from .pause_gate import forge_pause_refusal
from .publish_verify import local_round_id, local_verification_refusal
from .specialist_gate import review_applies, specialist_review, specialist_row_evidence
from ..verification.land_gate import approval_status, publish_authorization


# Patch seams (`factonio.repos._run_gh`, ...) resolve through the package facade at call time.
_facade = sys.modules[__package__]



_PR_URL_RE = re.compile(r"https://\S+/pull/(\d+)\b")
_PUBLISH_EVIDENCE_KEYS = (
    "repo", "branch", "base_branch", "head_sha", "expected_head_sha", "change_id", "url", "draft", "worktree_cleanup",
)


def _echo(value: Any) -> Optional[str]:
    """Bounded echo of caller input into results/trail evidence before it is validated."""
    # Lone surrogates are replaced and NULs dropped so a refusal can still be written to trail.db.
    if not isinstance(value, str):
        return None
    return value[:200].encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


def _trail_safe(value: Any) -> str:
    """Untruncated UTF-8-safe, NUL-free form of a trail context field; non-strings become ``""``."""
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


def _validate_git_ref_name(cwd: Path, name: str, field: str) -> None:
    """Refuse anything git would not accept as a plain branch name (via the ``_run_git`` seam)."""
    validate_git_ref_name(cwd, name, field, run_git=_facade._run_git)


def _record_publish(result: dict[str, Any], *, outcome: str, reason: str, repo_slug: str,
                    workstream: Optional[str], card_id: Optional[str], actor: Optional[str]) -> None:
    from ..trail import record_transition

    evidence: dict[str, Any] = {k: result.get(k) for k in _PUBLISH_EVIDENCE_KEYS}
    evidence.update(specialist_row_evidence(result.get("specialist_review")))
    # The `gate` artifact keeps every row (refusals included) auditable as a high-stakes decision.
    evidence["gate"] = {
        "check": reason,
        "pushed": bool(result.get("pushed")),
        "created": bool(result.get("created")),
        "published": bool(result.get("published")),
    }
    if outcome == "published":
        why = f"Published change {result.get('change_id')} at verified HEAD {result.get('head_sha')}"
    else:
        why = str(result.get("error") or f"publish {outcome}")
    # Sanitized independently of preflight so the row lands even when these fields were the bad input.
    record_transition(
        "publish_change",
        workstream=_trail_safe(workstream),
        repo_slug=repo_slug,
        phase="publish",
        card_id=_trail_safe(card_id),
        actor=_trail_safe(actor).strip() or "orchestrator",
        why=why[:500],
        evidence=evidence,
        result=outcome,
    )


_Finish = Callable[..., dict[str, Any]]


def _publish_preflight(
    result: dict[str, Any],
    repo_spec: str,
    branch: str,
    *,
    expected_head_sha: str,
    title: str,
    body: Optional[str],
    body_file: Optional[str],
    base_branch: Optional[str],
    draft: bool,
    remote: str,
    workstream: Optional[str],
    card_id: Optional[str],
    actor: Optional[str],
) -> tuple[str, str, str, str, str, Optional[str]]:
    for field, value, optional in (
        ("repo", repo_spec, False), ("branch", branch, False), ("expected_head_sha", expected_head_sha, False),
        ("title", title, False), ("body", body, True), ("body_file", body_file, True),
        ("base_branch", base_branch, True), ("remote", remote, False),
        ("workstream", workstream, True), ("card_id", card_id, True),
    ):
        _facade._require_clean_str(value, field, optional=optional)
    _facade._require_clean_str(actor, "actor", optional=True, non_empty=True)
    spec = repo_spec.strip()
    if not spec:
        raise ValueError("repo must be a registered slug or 'owner/repo'")
    if not isinstance(draft, bool):
        raise ValueError(f"draft must be a boolean; got {type(draft).__name__}")
    clean_branch = validate_branch_field(branch, "branch")
    result["branch"] = clean_branch
    clean_remote = validate_remote(remote)
    sha = validate_full_sha(expected_head_sha)
    result["expected_head_sha"] = sha
    clean_title = single_line(title) if isinstance(title, str) else ""
    if not clean_title:
        raise ValueError("title must be a non-empty single line")
    if body is not None and body_file is not None:
        raise ValueError("pass either body or body_file, not both")
    clean_base = validate_branch_field(base_branch, "base_branch") if base_branch is not None else None
    return spec, clean_branch, clean_remote, sha, clean_title, clean_base


_BODY_FILE_MAX_BYTES = 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _body_file_parts(body_file: str) -> list[str]:
    """The relative path components of a ``body_file`` confined to the checkout; ``ValueError`` for an absolute
    path, an empty / ``.`` / ``..`` component, a dotfile or dot-directory (``.env``, ``.ssh``, ``.git``) or a
    barrier-tainted path."""
    parts = body_file.split("/")
    if os.path.isabs(body_file) or "\\" in body_file or contains_holdout_reference(body_file):
        raise ValueError("body_file must be a relative, barrier-clean path inside the repository checkout")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise ValueError("body_file must not contain empty, '.', '..' or hidden (dot-prefixed) path components")
    return parts


def read_confined_body_file(cwd: Path, body_file: str) -> str:
    """UTF-8 text of the regular file ``body_file`` below ``cwd``, opened component by component relative to each
    parent descriptor with ``O_NOFOLLOW`` (a symlink at any component, a FIFO or a directory is refused)."""
    parts = _body_file_parts(body_file)
    walk = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
    fds = [os.open(os.path.realpath(cwd), walk)]
    try:
        for name in parts[:-1]:
            fds.append(os.open(name, walk, dir_fd=fds[-1]))
        fds.append(os.open(parts[-1], os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=fds[-1]))
        if not stat.S_ISREG(os.fstat(fds[-1]).st_mode):
            raise ValueError("body_file is not a regular file")
        fh = os.fdopen(fds[-1], "rb")
        fds.pop()  # ownership moved to ``fh`` only once it exists
    finally:
        for fd in fds:
            os.close(fd)
    with fh:
        data = fh.read(_BODY_FILE_MAX_BYTES + 1)
    if len(data) > _BODY_FILE_MAX_BYTES:
        raise ValueError(f"body_file is larger than {_BODY_FILE_MAX_BYTES} bytes")
    return data.decode("utf-8")


def _publish_body_text(
    finish: _Finish, body: Optional[str], body_file: Optional[str], cwd: Path,
) -> tuple[str, Optional[dict[str, Any]]]:
    """The PR body: inline ``body``, or (CLI ``--body-file``) a regular non-symlink, non-hidden file confined to the
    registered checkout ``cwd`` (a relative path below it)."""
    if body_file is not None:
        if not (isinstance(body_file, str) and body_file.strip()):
            return "", finish("refused", "invalid_input", f"body_file must be a non-empty path; got {_echo(body_file)!r}")
        try:
            body_text = read_confined_body_file(cwd, body_file)
        except (OSError, ValueError) as exc:
            return "", finish("refused", "body_file_unreadable",
                              f"cannot read body_file {_echo(body_file)!r} inside the repository checkout: {exc}")
    else:
        body_text = body or ""
    try:
        _facade._require_clean_str(body_text, "body_file content" if body_file is not None else "body")
    except ValueError as exc:
        return "", finish("refused", "invalid_input", str(exc))
    return body_text, None


def _publish_barrier_refusal(finish: _Finish, title: str, body_text: str) -> Optional[dict[str, Any]]:
    """Refuse a PR title or body that references Holdouts before anything is pushed or created."""
    if contains_holdout_reference(title) or contains_holdout_reference(body_text):
        return finish("refused", "information_barrier",
                      "PR title or body references hidden verification scenarios (Information Barrier); refusing to "
                      "publish")
    return None


def _publish_authorization_refusal(
    finish: _Finish, result: dict[str, Any], *, full_repo: str, branch: str, sha: str, target_base: str,
    workstream: Optional[str], consent: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """Refuse unless `publish_authorization` allows: the exact ``(repo, branch, head_sha)`` passed local verification
    against ``target_base`` and the ``consent`` facts (publish policy and approval) authorize the publish."""
    refusal, status = local_verification_refusal(full_repo, branch, sha, target_base, workstream)
    result["verification"] = {k: status.get(k) for k in ("verified", "mode", "consensus", "reason", "panel_id",
                                                          "base_branch")}
    review = specialist_review(full_repo, {"branch": branch}, live_head=result.get("head_sha"), target_base=target_base,
                               verify_round_id=local_round_id(status, branch=branch, workstream=workstream))
    if review_applies(review):
        result["specialist_review"] = review
    decision = publish_authorization(head_status="exact" if result.get("head_sha") == sha else "stale",
                                     local_verified=refusal is None, specialist_state=review["state"], **consent)
    if decision.allowed:
        return None
    if decision.check == "local_verification" and refusal is not None:
        return finish("refused", "local_verification", refusal)
    if decision.check == "specialist_review":
        return finish("refused", "specialist_review", f"Specialist review blocks publishing: {review['reason']}")
    return finish("refused", decision.check, decision.reason)


def _apply_normalized_repo(result: dict[str, Any], spec: str, repo_slug: str) -> str:
    try:
        result["repo"], repo_slug = normalize_repo(spec)
    except ValueError:
        pass
    return repo_slug


def _publish_target_base(
    finish: _Finish,
    result: dict[str, Any],
    entry: dict[str, Any],
    cwd: Path,
    clean_branch: str,
    clean_base: Optional[str],
) -> tuple[str, Optional[dict[str, Any]]]:
    try:
        target_base = clean_base or validate_default_branch(str(entry.get("default_branch") or "main"))
    except ValueError as exc:
        return "", finish("refused", "invalid_input", str(exc))
    result["base_branch"] = target_base
    try:
        _facade._require_clean_str(target_base, "base_branch")
        _validate_git_ref_name(cwd, clean_branch, "branch")
        _validate_git_ref_name(cwd, target_base, "base_branch")
    except ValueError as exc:
        return "", finish("refused", "invalid_input", str(exc))
    except (OSError, subprocess.SubprocessError) as exc:
        return "", finish("refused", "git_unavailable", f"cannot validate branch names: {exc}")
    if clean_branch == target_base:
        return "", finish(
            "refused", "branch_is_base",
            f"Refusing to publish {clean_branch!r}: it is the target base branch; publish a feature branch",
        )
    return target_base, None


def _publish_check_local(
    finish: _Finish, result: dict[str, Any], cwd: Path, clean_branch: str, clean_remote: str, sha: str,
    consent: dict[str, Any],
) -> Optional[dict[str, Any]]:
    try:
        local_head = verify_commit(cwd, f"refs/heads/{clean_branch}")
    except (OSError, subprocess.SubprocessError) as exc:
        return finish("refused", "git_unavailable", f"cannot inspect local branch: {exc}")
    if not local_head:
        return finish("refused", "missing_branch", f"Local branch refs/heads/{clean_branch} does not exist in {cwd}")
    result["head_sha"] = local_head.lower()
    # Neither local verification nor the specialist review is read yet (fail closed): only a head drift, ordered
    # first, decides here.
    head_status = "exact" if local_head.lower() == sha else "stale"
    if publish_authorization(head_status=head_status, local_verified=False, specialist_state="blocked",
                             **consent).check == "head_drift":
        return finish(
            "refused", "head_drift",
            f"HEAD drift: refs/heads/{clean_branch} is at {local_head}, expected verified {sha}",
        )

    try:
        configured = is_configured_remote(cwd, clean_remote)
    except (OSError, subprocess.SubprocessError) as exc:
        return finish("refused", "git_unavailable", f"cannot list git remotes: {exc}")
    if not configured:
        return finish(
            "refused", "unknown_remote",
            f"remote {clean_remote!r} is not a configured git remote in {cwd}; refusing to push",
        )
    return None


def _publish_push(
    finish: _Finish, cwd: Path, clean_remote: str, sha: str, clean_branch: str,
) -> Optional[dict[str, Any]]:
    # Git matches a push source against local ref names (git-rev-parse(1) rules) before object ids, so a ref named
    # like the SHA would push its own tip instead of the approved commit.
    shadows = [f"refs/{sha}", f"refs/tags/{sha}", f"refs/heads/{sha}", f"refs/remotes/{sha}"]
    try:
        refs = _facade._run_git(["for-each-ref", "--format=%(refname)", *shadows], cwd=cwd, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return finish("refused", "git_unavailable", f"cannot list local refs: {exc}")
    if refs.returncode != 0:
        return finish("refused", "git_unavailable", git_err(refs, "for-each-ref"))
    if refs.stdout.strip():
        return finish("refused", "ambiguous_ref",
                      f"A local ref is named after {sha}; git push would send its tip, not the verified commit")
    try:
        push = _facade._run_git(["push", clean_remote, f"{sha}:refs/heads/{clean_branch}"], cwd=cwd, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return finish("error", "push_failed", f"git push failed: {exc}")
    if push.returncode != 0:
        return finish("error", "push_failed", git_err(push, "push"))
    return None


def _publish_create(
    finish: _Finish,
    body_text: str,
    *,
    full_repo: str,
    target_base: str,
    clean_branch: str,
    clean_title: str,
    draft: bool,
    host: Optional[str] = None,
) -> tuple[Any, Optional[dict[str, Any]]]:
    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = _facade.tempfile.mkstemp(prefix="factonio-pr-body-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body_text)
        args = [
            "pr", "create", "--repo", gh_repo_arg(full_repo, host), "--base", target_base, "--head", clean_branch,
            "--title", clean_title, "--body-file", tmp_path,
        ]
        if draft:
            args.append("--draft")
        created = _facade._run_gh(args, **gh_call_kwargs(host, timeout=60))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # ValueError covers UnicodeError on the body write; preflight should already have refused it.
        return None, finish("error", "create_failed", f"gh pr create failed: {exc}")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
    return created, None


def _publish_readback(full_repo: str, pr_ref: str, host: Optional[str] = None) -> tuple[Any, str]:
    live: Any = None
    detail = "invalid JSON"
    try:
        view = _facade._run_gh(
            ["pr", "view", pr_ref, "--repo", gh_repo_arg(full_repo, host),
             "--json", "number,url,headRefOid,baseRefName,state,isDraft"],
            **gh_call_kwargs(host, timeout=30),
        )
        if view.returncode == 0:
            live = json.loads(view.stdout or "")
        else:
            detail = (view.stderr or view.stdout or f"exit {view.returncode}").strip()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        detail = str(exc)
    return live, detail


def _apply_live_pr(result: dict[str, Any], live: dict[str, Any]) -> tuple[str, str]:
    number = comment_id(live.get("number"))
    result["change_id"] = number if number and number > 0 else None
    result["url"] = str(live.get("url") or "") or None
    result["state"] = live.get("state")
    result["draft"] = bool(live.get("isDraft"))
    live_head = str(live.get("headRefOid") or "").lower()
    live_base = str(live.get("baseRefName") or "")
    return live_head, live_base


def _publish_finisher(
    result: dict[str, Any], slug: list[str], *,
    workstream: Optional[str], card_id: Optional[str], actor: Optional[str],
) -> _Finish:
    """Build the trail-recording ``finish``; ``slug[0]`` is read at call time so later re-resolution applies."""
    def finish(outcome: str, reason: str, error: Optional[str] = None) -> dict[str, Any]:
        if error:
            result["error"] = error
        result["refused"] = outcome == "refused"
        if outcome == "refused":
            result["check"] = reason
        _record_publish(result, outcome=outcome, reason=reason, repo_slug=slug[0],
                        workstream=workstream, card_id=card_id, actor=actor)
        return result
    return finish


def _paused_refusal(result: dict[str, Any], paused: dict[str, Any], slug: list[str], *, card_id: Optional[str],
                    actor: Optional[str]) -> dict[str, Any]:
    """A publish refused by the pause gate (`forge_pause_refusal`), recorded against the paused Workstream. A
    ``state_unknown`` refusal records nothing: a row would become the Workstream's Trail history and read as known."""
    result["workstream"] = paused["workstream"]
    if "blocked_by" not in paused:
        finish = _publish_finisher(result, slug, workstream=paused["workstream"], card_id=card_id, actor=actor)
        return finish("refused", "workstream_paused", paused["error"])
    result.update(blocked_by=paused["blocked_by"], check=paused["blocked_by"], refused=True, error=paused["error"])
    return result


def _admitted_checkout(
    finish: _Finish, result: dict[str, Any], spec: str, slug: list[str], *, workstream: Optional[str], branch: str,
    card_id: Optional[str], actor: Optional[str],
) -> tuple[Any, Optional[Path], str, Optional[dict[str, Any]]]:
    """`_resolve_publish_checkout`, then the pause gate (`forge_pause_refusal`) on the resolved Repository."""
    entry, cwd, full_repo, stop = _resolve_publish_checkout(finish, result, spec, slug)
    if stop is None and cwd is not None:
        paused = forge_pause_refusal(workstream, full_repo, branch, "publishing")
        if paused is not None:
            stop = _paused_refusal(result, paused, slug, card_id=card_id, actor=actor)
    return entry, cwd, full_repo, stop


def _resolve_publish_checkout(
    finish: _Finish, result: dict[str, Any], spec: str, slug: list[str],
) -> tuple[Any, Optional[Path], str, Optional[dict[str, Any]]]:
    entry = get_repo(spec)
    cwd = entry_checkout(entry)
    if entry is None:
        slug[0] = _apply_normalized_repo(result, spec, slug[0])
        return None, None, "", finish("refused", "unregistered_repo", f"Repository {spec!r} is not registered with Factonio")
    slug[0] = str(entry.get("slug") or "")
    full_repo = str(entry.get("repo") or "")
    try:
        validate_repo_path(full_repo)
    except ValueError:
        return None, None, "", finish(
            "refused", "unregistered_repo", f"Registered entry for {spec!r} has no valid owner/repo"
        )
    result["repo"] = full_repo
    if is_local_only_repo(entry):
        return None, None, "", finish("refused", "local_only", local_only_error(entry, "publish (git push + PR)"))
    try:
        repo_forge_id(entry)
        repo_host(entry)
    except ValueError as exc:
        return None, None, "", finish("refused", "invalid_input", str(exc))
    if cwd is None:
        return None, None, "", finish(
            "refused", "missing_checkout", f"Local checkout for {full_repo} is not registered or missing"
        )
    return entry, cwd, full_repo, None


def _create_via_forge(
    finish: _Finish, result: dict[str, Any], body_text: str, entry: dict[str, Any], *, target_base: str,
    clean_branch: str, clean_title: str, draft: bool, sha: str,
) -> dict[str, Any]:
    """Open the Change through the entry's Forge Adapter (GitLab: ``glab mr create`` + API readback of the exact
    head SHA and target branch)."""
    try:
        summary = repo_forge(entry).create_change(CreateChangeReq(
            repo=repo_identity(entry), head_branch=clean_branch, base_branch=target_base, head_sha=sha,
            title=clean_title, body=body_text, draft=draft, checkout=entry_checkout(entry),
        ))
    except ChangeCreatedError as exc:
        result.update(created=True, url=exc.url)
        return finish("error", "readback_failed", f"change created, but its readback failed: {exc}")
    except FORGE_ERRORS as exc:
        return finish("error", "create_failed", f"change creation failed: {exc}")
    result.update(created=True, change_id=summary.change_id, url=summary.url, draft=summary.draft, state="OPEN")
    if summary.head_sha != sha or summary.base_branch != target_base:
        return finish("error", "readback_mismatch",
                      f"live change does not match the verified publish (head {summary.head_sha or '?'} vs {sha}, "
                      f"base {summary.base_branch or '?'} vs {target_base})")
    return _finish_published(finish, result, entry, clean_branch, sha)


def _finish_published(finish: _Finish, result: dict[str, Any], entry: dict[str, Any], branch: str,
                      sha: str) -> dict[str, Any]:
    """The confirmed publish (pushed, open Change read back at exactly ``sha``): release the clean owned worktrees
    holding ``branch`` at ``sha`` (the local branch is kept) into ``worktree_cleanup``, which never flips ``ok`` /
    ``published``, then write the one ``published`` row carrying it."""
    result.update(head_sha=sha, ok=True, published=True)
    result["worktree_cleanup"] = _facade._guarded_cleanup(entry, branch, lambda: _facade._branch_housekeeping(
        entry, branch, sha, trigger="publish", delete_branch=False))
    return finish("published", "published")


def _create_and_verify_pr(
    finish: _Finish,
    result: dict[str, Any],
    body_text: str,
    entry: dict[str, Any],
    *,
    full_repo: str,
    target_base: str,
    clean_branch: str,
    clean_title: str,
    draft: bool,
    sha: str,
    host: Optional[str] = None,
) -> dict[str, Any]:
    created, stop = _publish_create(
        finish, body_text, full_repo=full_repo, target_base=target_base, clean_branch=clean_branch,
        clean_title=clean_title, draft=draft, host=host,
    )
    if stop is not None:
        return stop
    if created.returncode != 0:
        detail = (created.stderr or created.stdout or f"exit {created.returncode}").strip()
        return finish("error", "create_failed", f"gh pr create failed: {detail}")
    result["created"] = True

    urls = _PR_URL_RE.findall(created.stdout or "")
    pr_ref = urls[-1] if urls else clean_branch
    live, detail = _publish_readback(full_repo, pr_ref, host)
    if not isinstance(live, dict):
        return finish("error", "readback_failed", f"gh pr create succeeded but live PR readback failed: {detail}")

    live_head, live_base = _apply_live_pr(result, live)
    if result["change_id"] is None or live_head != sha or live_base != target_base or result["state"] != "OPEN":
        return finish(
            "error", "readback_mismatch",
            f"live PR does not match the verified publish (head {live_head or '?'} vs {sha}, "
            f"base {live_base or '?'} vs {target_base}, state {result['state'] or '?'} vs OPEN)",
        )
    return _finish_published(finish, result, entry, clean_branch, live_head)


def publish_pr(
    repo_spec: str,
    branch: str,
    *,
    expected_head_sha: str,
    title: str,
    body: Optional[str] = None,
    body_file: Optional[str] = None,
    base_branch: Optional[str] = None,
    draft: bool = False,
    remote: str = "origin",
    workstream: Optional[str] = None,
    card_id: Optional[str] = None,
    actor: Optional[str] = "orchestrator",
    publish_policy: str = "auto",
    approved_head_sha: Optional[str] = None,
) -> dict[str, Any]:
    """Push a verified local branch by exact SHA and open its GitHub PR (explicit publish step).

    Every precondition is checked before any remote call: valid inputs, a registered repo with a
    local checkout, ``branch`` distinct from the target base, and ``refs/heads/<branch>`` resolving
    to exactly ``expected_head_sha``, which must have passed local verification
    (`verification.local_branch_verification_status`) against the target base (``check: local_verification``),
    and a title / body free of Holdout references (``information_barrier``). ``body_file`` (CLI only) is a
    relative, non-hidden, regular non-symlink file inside the registered checkout. Any failure returns
    ``ok: False`` with ``refused: True`` and nothing pushed. The push sends
    ``<expected_head_sha>:refs/heads/<branch>`` (never the moving branch name), the body travels via a temporary ``--body-file`` that is always removed, and
    success is reported only after ``gh pr view`` confirms the live PR head and base. Each call
    appends a ``publish_change`` row (``phase="publish"``) to ``trail.db``. The head drift, local verification and
    ``publish_policy`` / ``approved_head_sha`` consent rules are `verification.land_gate.publish_authorization`'s
    decision (the owner CLI / Dashboard call is itself the approval: ``auto``; the policy-gated agent tool passes
    ``ask`` and the head its one-shot human approval names; any other policy refuses with ``check: publish_policy``).
    While its Workstream (``workstream``, else each one whose Build Card recorded the branch) is paused, or its state
    is unknown, it refuses before any Git or forge call (``check: workstream_paused`` / ``state_unknown``).
    """
    result: dict[str, Any] = {
        "ok": False,
        "published": False,
        "pushed": False,
        "created": False,
        "refused": False,
        "repo": None,
        "change_id": None,
        "url": None,
        "head_sha": None,
        "expected_head_sha": _echo(expected_head_sha),
        "branch": _echo(branch),
        "base_branch": _echo(base_branch),
        "draft": draft if isinstance(draft, bool) else None,
        "state": None,
    }
    # trail.record_transition maps a registered spec to its slug and keeps unknown specs verbatim.
    slug = [(_echo(repo_spec.strip()) or "") if isinstance(repo_spec, str) else ""]
    finish = _publish_finisher(result, slug, workstream=workstream, card_id=card_id, actor=actor)

    try:
        spec, clean_branch, clean_remote, sha, clean_title, clean_base = _publish_preflight(
            result, repo_spec, branch, expected_head_sha=expected_head_sha, title=title, body=body,
            body_file=body_file, base_branch=base_branch, draft=draft, remote=remote,
            workstream=workstream, card_id=card_id, actor=actor,
        )
    except ValueError as exc:
        return finish("refused", "invalid_input", str(exc))

    entry, cwd, full_repo, stop = _admitted_checkout(finish, result, spec, slug, workstream=workstream,
                                                     branch=clean_branch, card_id=card_id, actor=actor)
    if stop is not None or cwd is None:
        return stop or result
    body_text, stop = _publish_body_text(finish, body, body_file, cwd)
    if stop is not None:
        return stop
    stop = _publish_barrier_refusal(finish, clean_title, body_text)
    if stop is not None:
        return stop
    target_base, stop = _publish_target_base(finish, result, entry, cwd, clean_branch, clean_base)
    if stop is not None:
        return stop
    consent = {"publish_policy": publish_policy, "approval": approval_status(approved_head_sha, sha)}
    stop = _publish_check_local(finish, result, cwd, clean_branch, clean_remote, sha, consent)
    if stop is not None:
        return stop
    stop = _publish_authorization_refusal(finish, result, full_repo=full_repo, branch=clean_branch, sha=sha,
                                          target_base=target_base, workstream=workstream, consent=consent)
    if stop is not None:
        return stop

    stop = _publish_push(finish, cwd, clean_remote, sha, clean_branch)
    if stop is not None:
        return stop
    result["pushed"] = True

    if not is_github(entry):
        return _create_via_forge(finish, result, body_text, entry, target_base=target_base, clean_branch=clean_branch,
                                 clean_title=clean_title, draft=draft, sha=sha)
    return _create_and_verify_pr(
        finish, result, body_text, entry, full_repo=full_repo, target_base=target_base, clean_branch=clean_branch,
        clean_title=clean_title, draft=draft, sha=sha, host=repo_host(entry),
    )
