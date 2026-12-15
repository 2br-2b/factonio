"""GitLab (gitlab.com and self-managed, optionally ``host:port``) Forge Adapter over the ``glab`` CLI.

Supports nested subgroup paths (``group/subgroup/.../repo``, URL-encoded for ``glab api projects/<id>``).
Translation only: every call goes through `git_cli.run_glab` (``GITLAB_HOST`` routing, never a shell) and every
result is normalized into `ports` shapes; policy, trail rows and the Information Barrier stay in the core.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import quote, urlencode

from ...foundation.git_cli import run_glab
from ...foundation.ports import (
    ChangeCheck,
    ChangeCreatedError,
    ChangeId,
    ChangeState,
    ChangeSummary,
    CloseChangeReq,
    CloseChangeResult,
    CreateChangeReq,
    DoctorCheck,
    ForgeCardSnippets,
    ForgeError,
    IssueSummary,
    LandReq,
    LandResult,
    RepoIdentity,
    RepoMetadata,
    ReviewThread,
)
from ...foundation.registries import infer_forge_from_url_host
from ...foundation.validators import (
    has_local_owner,
    is_network_remote_url,
    parse_forge_repo_spec,
    require_clean_str,
    validate_branch_field,
    validate_change_id,
    validate_full_sha,
)
from ...foundation.vocabulary import duration_or_none
from .common import (
    close_outcome,
    command_error,
    dict_field,
    json_list,
    json_object,
    list_field,
    land_refusal,
    require_ok,
    shell_command,
    text_field,
    validated_close,
    validated_land,
)

DEFAULT_GITLAB_HOST = "gitlab.com"
PAGE_SIZE = 100
MAX_PAGES = 50
_MR_STATES = {"opened": "open", "merged": "merged", "closed": "closed", "locked": "closed"}
_LISTED_MR_STATES = {"opened": "open", "merged": "merged", "closed": "closed"}
# `detailed_merge_status` values with a definite answer; every other value (checking, ci_must_pass, ...) is unknown.
_MERGE_STATUSES = {"mergeable": True, "conflict": False, "need_rebase": False, "broken_status": False}
_JOB_STATUSES = {"success": "pass", "failed": "fail", "canceled": "fail", "skipped": "skipped"}
# Aggregate `head_pipeline.status`es that are green; any other (failed, running, manual, ...) blocks the change.
_GREEN_PIPELINE_STATUSES = ("success", "skipped")
# Project `merge_method`s whose merge endpoint lands a linear history with no merge commit (`rebase_merge`,
# "semi-linear", still adds a merge commit, so it cannot honour a `rebase` landing).
_LINEAR_MERGE_METHODS = ("ff",)
_MR_URL_RE = re.compile(r"https?://\S+/-/merge_requests/\d+")


def _is_head(value: Any, head_sha: str) -> bool:
    """Whether ``value`` is a full commit SHA equal (case-insensitively) to the validated lowercase ``head_sha``."""
    try:
        return validate_full_sha(value, "sha") == head_sha
    except ValueError:
        return False


def check_from_job(job: Mapping[str, Any], head_sha: str) -> ChangeCheck:
    """One pipeline job as a `ChangeCheck`; an allowed-to-fail job's failure is ``skipped``, never ``fail``, and a
    manual job is ``pending`` (it blocks the pipeline) unless it is explicitly allowed to fail. A job whose
    ``commit.id`` is present but is not ``head_sha`` is evidence for another commit, so it is ``pending``."""
    optional = job.get("allow_failure") is True
    status = _JOB_STATUSES.get(text_field(job, "status"), "pending")
    if optional and (status == "fail" or text_field(job, "status") == "manual"):
        status = "skipped"
    commit_id = dict_field(job, "commit").get("id")
    if commit_id is not None and not _is_head(commit_id, head_sha):
        status = "pending"
    return ChangeCheck(name=text_field(job, "name"), status=status, url=text_field(job, "web_url") or None,
                       optional=optional, duration_s=duration_or_none(job.get("duration")), raw=text_field(job, "status"))


def pipeline_check(pipeline: Mapping[str, Any], checks: tuple[ChangeCheck, ...]) -> Optional[ChangeCheck]:
    """A synthetic ``pipeline`` check when the aggregate ``head_pipeline.status`` blocks (failed, canceled, running,
    manual, ...) but no job check already carries that state, e.g. a failed bridge / downstream trigger job."""
    raw = text_field(pipeline, "status")
    if not raw or raw in _GREEN_PIPELINE_STATUSES:
        return None
    status = "fail" if _JOB_STATUSES.get(raw) == "fail" else "pending"
    if any(c.status in (status, "fail") for c in checks):
        return None
    return ChangeCheck(name="pipeline", status=status, url=text_field(pipeline, "web_url") or None, raw=raw)


def had_previous_passing_pipeline(pipelines: list[Any], head_sha: str) -> bool:
    """Whether a merge request pipeline for a commit other than the lowercase ``head_sha`` succeeded (a flake
    signal); malformed rows are never evidence."""
    for row in pipelines:
        if not isinstance(row, dict) or row.get("status") != "success":
            continue
        try:
            sha = validate_full_sha(row.get("sha"), "sha")
        except ValueError:
            continue
        if sha != head_sha:
            return True
    return False


def threads_from_discussion(discussion: Mapping[str, Any]) -> list[ReviewThread]:
    """The discussion's first unresolved resolvable note as a `ReviewThread` (``[]`` when it is resolved)."""
    for note in list_field(discussion, "notes"):
        if isinstance(note, dict) and note.get("resolvable") is True and note.get("resolved") is not True:
            author = dict_field(note, "author")
            position = dict_field(note, "position")
            note_id = note.get("id")
            return [ReviewThread(
                thread_id=text_field(discussion, "id"), author=text_field(author, "username"),
                body=text_field(note, "body"), path=text_field(position, "new_path") or None,
                is_review_bot=author.get("bot") is True,
                comment_id=note_id if isinstance(note_id, int) and not isinstance(note_id, bool) else None,
            )]
    return []


def _mr_summary(mr: Mapping[str, Any]) -> ChangeSummary:
    return ChangeSummary(
        change_id=validate_change_id(mr.get("iid"), forge="gitlab"), head_branch=text_field(mr, "source_branch"),
        base_branch=text_field(mr, "target_branch"), head_sha=text_field(mr, "sha").lower(),
        title=text_field(mr, "title"), draft=mr.get("draft") is True or mr.get("work_in_progress") is True,
        url=text_field(mr, "web_url") or None,
    )


def _listed_mr(mr: Mapping[str, Any]) -> ChangeSummary:
    """`_mr_summary` plus state and provenance, fail closed: an unknown state (``locked``: a merge in flight) reads
    ``open``; ``head_sha`` is ``""`` unless ``sha`` / ``diff_refs.head_sha`` name one full SHA; and the MR is
    cross-repository unless its source and target project ids are the same positive integer."""
    heads = {v for v in (mr.get("sha"), dict_field(mr, "diff_refs").get("head_sha")) if v is not None}
    head = heads.pop() if len(heads) == 1 else None
    try:
        sha = validate_full_sha(head, "sha")
    except ValueError:
        sha = ""
    return replace(_mr_summary(mr), head_sha=sha, state=_LISTED_MR_STATES.get(text_field(mr, "state"), "open"),
                   is_cross_repository=_mr_cross_project(mr))


def _mr_cross_project(mr: Mapping[str, Any]) -> bool:
    """Fail closed: cross-project (a fork) unless source and target project ids are the same positive integer."""
    ids = [mr.get(key) for key in ("source_project_id", "target_project_id")]
    return not (all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids) and ids[0] == ids[1])


def _source_branch_path(mr: Mapping[str, Any], iid: int) -> str:
    """``projects/<source_project_id>/repository/branches/<source_branch>``: the MR's source branch lives in the
    *source* project (a fork for cross-project MRs), never in the target project; read before anything mutates."""
    project = mr.get("source_project_id")
    branch = text_field(mr, "source_branch")
    if not isinstance(project, int) or isinstance(project, bool) or project <= 0 or not branch:
        raise ForgeError(f"!{iid} has no valid source_project_id / source_branch; refusing to delete its branch")
    return f"projects/{project}/repository/branches/{quote(branch, safe='')}"


class GitLabForgeAdapter:
    id = "gitlab"
    default_host: Optional[str] = DEFAULT_GITLAB_HOST
    workflow_globs: tuple[str, ...] = (".gitlab-ci.yml",)

    # --- identity & URLs -----------------------------------------------------------------------------------
    def parse_spec(self, spec: str, *, host: Optional[str] = None) -> RepoIdentity:
        path, slug, resolved = parse_forge_repo_spec(spec, default_host=self.default_host, host=host)
        if has_local_owner(path):
            raise ValueError(f"{path!r} is a local repository; register it on the local forge")
        return RepoIdentity(forge=self.id, host=resolved, path=path, slug=slug)

    def repo_url(self, repo: RepoIdentity) -> Optional[str]:
        return f"https://{repo.host or self.default_host}/{repo.path}"

    def change_url(self, repo: RepoIdentity, change_id: ChangeId) -> Optional[str]:
        return f"{self.repo_url(repo)}/-/merge_requests/{validate_change_id(change_id, forge=self.id)}"

    def issue_url(self, repo: RepoIdentity, number: int) -> Optional[str]:
        return f"{self.repo_url(repo)}/-/issues/{validate_change_id(number, forge=self.id, field='issue')}"

    def parse_origin_url(self, url: str) -> Optional[RepoIdentity]:
        if not is_network_remote_url(url):
            return None
        try:
            ident = self.parse_spec(url.strip())
        except ValueError:
            return None
        return None if infer_forge_from_url_host(ident.host) not in (None, self.id) else ident

    # --- glab plumbing ---------------------------------------------------------------------------------------
    def _glab(self, repo: RepoIdentity, args: list[str], *, timeout: float = 30,
              input_text: Optional[str] = None) -> subprocess.CompletedProcess:
        # A spawn failure or timeout becomes a failed result, so merge / close still read the outcome back.
        return run_glab(args, host=repo.host, input_text=input_text, timeout=timeout, capture_errors=True)

    @staticmethod
    def _project(repo: RepoIdentity) -> str:
        return f"projects/{quote(repo.path, safe='')}"

    def _api(self, repo: RepoIdentity, path: str, *fields: str, method: str = "GET",
             project: Optional[str] = None) -> subprocess.CompletedProcess:
        endpoint = f"{project or self._project(repo)}{path}"
        return self._glab(repo, ["api", "--method", method, endpoint, *fields], timeout=60)

    def _paged(self, repo: RepoIdentity, path: str, query: Mapping[str, str], *, limit: int = 0,
               project: Optional[str] = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            params = urlencode({**query, "per_page": str(PAGE_SIZE), "page": str(page)})
            batch = json_list(self._api(repo, f"{path}?{params}", project=project), f"glab api {path}")
            rows += batch
            if len(batch) < PAGE_SIZE or (limit and len(rows) >= limit):
                return rows[:limit] if limit else rows
        raise ForgeError(f"glab api {path} exceeds {MAX_PAGES} pages")

    def _mr(self, repo: RepoIdentity, iid: int) -> dict[str, Any]:
        return json_object(self._api(repo, f"/merge_requests/{iid}"), "glab api merge_requests")

    def _iid(self, change_id: ChangeId) -> int:
        return int(validate_change_id(change_id, forge=self.id))

    # --- repository ----------------------------------------------------------------------------------------
    def inspect_repo(self, repo: RepoIdentity, *, checkout: Optional[Path] = None) -> RepoMetadata:
        data = json_object(self._api(repo, ""), "glab api projects")
        branch = text_field(data, "default_branch")
        if not branch:
            raise ForgeError(f"glab api returned no default branch for {repo.path}")
        gated = data.get("only_allow_merge_if_pipeline_succeeds")
        return RepoMetadata(
            default_branch=branch, visibility=text_field(data, "visibility") or None,
            url=text_field(data, "web_url") or None, has_required_checks=gated if isinstance(gated, bool) else None,
            merge_method=text_field(data, "merge_method") or None,
        )

    def clone_repo(self, repo: RepoIdentity, dest: Path) -> None:
        require_ok(self._glab(repo, ["repo", "clone", repo.path, str(dest)], timeout=600), "glab repo clone")

    # --- changes -------------------------------------------------------------------------------------------
    def inspect_change(
        self, repo: RepoIdentity, change_id: ChangeId, *, checkout: Optional[Path] = None,
        base_branch: Optional[str] = None,
    ) -> ChangeState:
        iid = self._iid(change_id)
        mr = self._mr(repo, iid)
        state = _MR_STATES.get(text_field(mr, "state"))
        if state is None:
            raise ForgeError(f"glab api returned an unknown merge request state {mr.get('state')!r}")
        try:
            head_sha = validate_full_sha(mr.get("sha"), "sha")
        except ValueError as exc:
            raise ForgeError(str(exc)) from None
        summary = _mr_summary(mr)
        return ChangeState(
            forge=self.id, change_id=iid, state=state, head_sha=head_sha, head_branch=summary.head_branch,
            base_branch=summary.base_branch, draft=summary.draft,
            mergeable=_MERGE_STATUSES.get(text_field(mr, "detailed_merge_status")),
            approved=self._approved(repo, iid), checks=self._pipeline_checks(repo, mr.get("head_pipeline"), head_sha),
            review_threads=tuple(t for d in self._paged(repo, f"/merge_requests/{iid}/discussions", {})
                                 for t in threads_from_discussion(d)),
            url=summary.url or self.change_url(repo, iid),
            had_previous_passing_ci=self._had_previous_passing_ci(repo, iid, head_sha),
            is_cross_repository=_mr_cross_project(mr),
        )

    def _had_previous_passing_ci(self, repo: RepoIdentity, iid: int, head_sha: str) -> bool:
        """The advisory flake signal; an unreadable pipelines list degrades to ``False`` instead of failing."""
        try:
            return had_previous_passing_pipeline(self._paged(repo, f"/merge_requests/{iid}/pipelines", {}), head_sha)
        except ForgeError:
            return False

    def _pipeline_checks(self, repo: RepoIdentity, pipeline: Any, head_sha: str) -> tuple[ChangeCheck, ...]:
        pipeline_id = pipeline.get("id") if isinstance(pipeline, dict) else None
        if not isinstance(pipeline_id, int) or isinstance(pipeline_id, bool):
            return ()
        if not _is_head(pipeline.get("sha"), head_sha):
            # A head_pipeline not proven to run on the MR head (stale, missing or malformed sha) is never evidence
            # for it: its jobs are not read and the change stays blocked until a pipeline for head_sha exists.
            return (ChangeCheck(name="pipeline", status="pending", url=text_field(pipeline, "web_url") or None),)
        project = self._pipeline_project(repo, pipeline.get("project_id"))
        jobs = self._paged(repo, f"/pipelines/{pipeline_id}/jobs", {}, project=project)
        checks = tuple(check_from_job(job, head_sha) for job in jobs)
        aggregate = pipeline_check(pipeline, checks)
        return checks if aggregate is None else (*checks, aggregate)

    def _pipeline_project(self, repo: RepoIdentity, project_id: Any) -> str:
        """The project owning ``head_pipeline`` (a fork MR's pipeline runs in the fork): ``project_id`` when given,
        else the target project; anything but a positive integer is refused rather than guessed."""
        if project_id is None:
            return self._project(repo)
        if type(project_id) is not int or project_id <= 0:
            raise ForgeError(f"glab api returned an invalid head_pipeline.project_id {project_id!r}")
        return f"projects/{project_id}"

    def _approved(self, repo: RepoIdentity, iid: int) -> Optional[bool]:
        data = json_object(self._api(repo, f"/merge_requests/{iid}/approvals"), "glab api approvals")
        approved = data.get("approved")
        return approved if isinstance(approved, bool) else None

    def create_change(self, req: CreateChangeReq) -> ChangeSummary:
        head = validate_branch_field(req.head_branch, "head_branch")
        base = validate_branch_field(req.base_branch, "base_branch")
        sha = validate_full_sha(req.head_sha, "head_sha")
        require_clean_str(req.title, "title", non_empty=True)
        require_clean_str(req.body, "body")
        args = ["mr", "create", "--repo", req.repo.path, "--source-branch", head, "--target-branch", base,
                "--title", req.title, "--description-file", "-", "--yes", *(["--draft"] if req.draft else [])]
        # The body travels on stdin, never in argv (readable by every local process).
        out = require_ok(self._glab(req.repo, args, timeout=60, input_text=req.body), "glab mr create")
        try:
            return self._created_mr(req.repo, head, base, sha)
        except (ForgeError, ValueError) as exc:
            url = _MR_URL_RE.search(out)
            raise ChangeCreatedError(f"glab mr create succeeded, but {exc}",
                                     url=url.group(0) if url else None) from exc

    def _created_mr(self, repo: RepoIdentity, head: str, base: str, sha: str) -> ChangeSummary:
        rows = self._paged(repo, "/merge_requests", {"state": "opened", "source_branch": head, "target_branch": base})
        if len(rows) != 1:
            raise ForgeError(f"glab mr create readback found {len(rows)} open merge requests for {head!r} -> {base!r}")
        summary = _mr_summary(rows[0])
        if summary.head_sha != sha:
            raise ForgeError(f"glab mr create readback mismatch: head {summary.head_sha}, expected {sha}")
        return summary

    def land_change(self, req: LandReq) -> LandResult:
        try:
            iid, sha = validated_land(req, self.id)
            return self._land(req, int(iid), sha, self.change_url(req.repo, iid))
        except (ValueError, ForgeError) as exc:
            return land_refusal(req, req.change_id, str(exc))

    def _land_precheck(self, req: LandReq, iid: int, sha: str) -> Optional[str]:
        mr = self._mr(req.repo, iid)
        if mr.get("state") != "opened":
            return f"!{iid} is {text_field(mr, 'state') or 'unknown'}, not open"
        if text_field(mr, "sha").lower() != sha:
            return f"HEAD drift: !{iid} is at {mr.get('sha')}, not {sha}"
        if req.method == "rebase":
            merge_method = self.inspect_repo(req.repo).merge_method
            if merge_method not in _LINEAR_MERGE_METHODS:
                return (f"project merge method {merge_method!r} cannot land a rebase; configure fast-forward "
                        "merges, or land with merge / squash")
        return None

    def _land(self, req: LandReq, iid: int, sha: str, url: Optional[str]) -> LandResult:
        refusal = self._land_precheck(req, iid, sha)
        if refusal:
            return land_refusal(req, iid, refusal, url)
        squash = req.method == "squash"
        message_key = "squash_commit_message" if squash else "merge_commit_message"
        fields = ["-f", f"sha={sha}", "-F", f"squash={str(squash).lower()}",
                  "-F", f"should_remove_source_branch={str(req.delete_branch).lower()}",
                  *(["-f", f"{message_key}={req.commit_title}"] if req.commit_title else [])]
        proc = self._api(req.repo, f"/merge_requests/{iid}/merge", *fields, method="PUT")
        failure = command_error(proc, "glab api merge") if proc.returncode != 0 else None
        # A failed or timed-out merge request can still have merged, so always read the state back.
        try:
            after = self._mr(req.repo, iid)
        except ForgeError as exc:
            prefix = f"{failure}; " if failure else ""
            return land_refusal(req, iid, f"{prefix}merge state unverified, check !{iid} before retrying: {exc}", url)
        if after.get("state") != "merged":
            return land_refusal(req, iid, failure or f"glab api merge readback: !{iid} is not merged", url)
        if text_field(after, "sha").lower() != sha:
            return land_refusal(req, iid, f"!{iid} was merged at {after.get('sha')}, not the requested {sha}", url)
        landed = text_field(after, "merge_commit_sha") or text_field(after, "squash_commit_sha") or sha
        return LandResult(ok=True, change_id=iid, method=req.method, merged=True, landed_sha=landed.lower(), url=url,
                          error=None if failure is None else f"merged, but {failure}")

    def close_change(self, req: CloseChangeReq) -> CloseChangeResult:
        try:
            iid, sha = validated_close(req, self.id)
            return self._close(req, int(iid), sha)
        except (ValueError, ForgeError) as exc:
            return CloseChangeResult(ok=False, change_id=req.change_id, closed=False, error=str(exc))

    def _close(self, req: CloseChangeReq, iid: int, sha: Optional[str]) -> CloseChangeResult:
        mr = self._mr(req.repo, iid)
        head = text_field(mr, "sha").lower() or None
        if mr.get("state") == "closed":
            failure = self._closed_branch_refusal(req.repo, mr, iid) if req.delete_branch else None
            return CloseChangeResult(ok=True, change_id=iid, closed=False, already_closed=True, head_sha=head,
                                     error=None if failure is None else f"already closed, but {failure}",
                                     head_branch=text_field(mr, "source_branch") or None,
                                     is_cross_repository=_mr_cross_project(mr))
        if mr.get("state") != "opened":
            return CloseChangeResult(ok=False, change_id=iid, closed=False, head_sha=head,
                                     error=f"!{iid} is {text_field(mr, 'state') or 'unknown'}; nothing to close")
        if sha is not None and head != sha:
            return CloseChangeResult(ok=False, change_id=iid, closed=False, head_sha=head,
                                     error=f"HEAD drift: !{iid} is at {head}, not {sha}")
        source_branch = _source_branch_path(mr, iid) if req.delete_branch else None
        if req.comment:
            require_ok(self._api(req.repo, f"/merge_requests/{iid}/notes", "-f", f"body={req.comment}",
                                 method="POST"), "glab api notes")
        proc = self._api(req.repo, f"/merge_requests/{iid}", "-f", "state_event=close", method="PUT")
        failure = command_error(proc, "glab api close") if proc.returncode != 0 else None
        if failure is None and source_branch is not None:
            failure = self._delete_branch(req.repo, source_branch)
        return self._close_readback(req, iid, head, failure)

    def _closed_branch_refusal(self, repo: RepoIdentity, mr: Mapping[str, Any], iid: int) -> Optional[str]:
        """An already-closed MR's branch is never deleted: GitLab's branch DELETE has no expected-SHA pin, so it
        could remove a recreated replacement. ``None`` only when the branch is already gone (``HTTP 404``)."""
        try:
            branch_path = _source_branch_path(mr, iid)
        except ForgeError as exc:
            return str(exc)
        proc = self._glab(repo, ["api", "--method", "GET", branch_path], timeout=30)
        branch = text_field(mr, "source_branch")
        if proc.returncode == 0:
            return (f"cannot safely delete branch {branch!r} on an already-closed MR without an atomic head-SHA "
                    "pin; delete it manually or retry with delete_branch=False")
        failure = command_error(proc, "glab api branch")
        return None if "HTTP 404" in failure else f"cannot confirm branch {branch!r} is gone: {failure}"

    def _delete_branch(self, repo: RepoIdentity, branch_path: str) -> Optional[str]:
        """``None`` once the branch is gone (an already-deleted one, ``HTTP 404``, counts), else the failure."""
        proc = self._glab(repo, ["api", "--method", "DELETE", branch_path], timeout=60)
        failure = command_error(proc, "glab api branch") if proc.returncode != 0 else None
        return None if failure is None or "HTTP 404" in failure else failure

    def _close_readback(self, req: CloseChangeReq, iid: int, head: Optional[str],
                        failure: Optional[str]) -> CloseChangeResult:
        """A failed or timed-out close request can still have closed, so the outcome is the read-back state, with
        the read-back head identity (the MR may have moved since ``head`` was read)."""
        try:
            mr = self._mr(req.repo, iid)
        except ForgeError as exc:
            prefix = f"{failure}; " if failure else ""
            return CloseChangeResult(ok=False, change_id=iid, closed=False, head_sha=head,
                                     error=f"{prefix}close state unverified, check !{iid}: {exc}")
        outcome = close_outcome(iid, mr.get("state") == "closed", text_field(mr, "sha").lower() or None, failure,
                                f"glab api close readback: !{iid} is not closed")
        return replace(outcome, head_branch=text_field(mr, "source_branch") or None,
                       is_cross_repository=_mr_cross_project(mr))

    def retarget_change(self, repo: RepoIdentity, change_id: ChangeId, base_branch: str) -> None:
        iid = self._iid(change_id)
        base = validate_branch_field(base_branch, "base_branch")
        require_ok(self._api(repo, f"/merge_requests/{iid}", "-f", f"target_branch={base}", method="PUT"),
                   "glab api retarget")
        if self._mr(repo, iid).get("target_branch") != base:
            raise ForgeError(f"glab api retarget readback: !{iid} does not target {base!r}")

    def list_open_changes(
        self, repo: RepoIdentity, *, checkout: Optional[Path] = None, base_branch: Optional[str] = None,
    ) -> tuple[ChangeSummary, ...]:
        query = {"state": "opened"}
        if base_branch is not None:
            query["target_branch"] = validate_branch_field(base_branch, "base_branch")
        return tuple(_mr_summary(mr) for mr in self._paged(repo, "/merge_requests", query))

    def list_changes(self, repo: RepoIdentity, *, checkout: Optional[Path] = None) -> tuple[ChangeSummary, ...]:
        return tuple(_listed_mr(mr) for mr in self._paged(repo, "/merge_requests", {"state": "all"}))

    def fetch_change_refspec(self, repo: RepoIdentity, change_id: ChangeId) -> Optional[str]:
        iid = self._iid(change_id)
        return f"+refs/merge-requests/{iid}/head:refs/factonio/change/{iid}/head"

    def list_open_issues(self, repo: RepoIdentity, *, limit: int = 100) -> tuple[IssueSummary, ...]:
        count = int(validate_change_id(limit, forge=self.id, field="limit"))
        return tuple(
            IssueSummary(
                number=int(validate_change_id(row.get("iid"), forge=self.id, field="issue")),
                title=text_field(row, "title"), body=text_field(row, "description"),
                labels=tuple(lb for lb in list_field(row, "labels") if isinstance(lb, str)),
                url=text_field(row, "web_url") or None,
            )
            for row in self._paged(repo, "/issues", {"state": "opened"}, limit=count)
        )

    # --- operator surfaces ---------------------------------------------------------------------------------
    def card_snippets(
        self, repo: RepoIdentity, *, change_id: Optional[ChangeId] = None, branch: Optional[str] = None,
        base_branch: Optional[str] = None,
    ) -> ForgeCardSnippets:
        env = {"GITLAB_HOST": repo.host or DEFAULT_GITLAB_HOST}
        iid = None if change_id is None else str(self._iid(change_id))
        create = ""
        if branch is not None and base_branch is not None:
            create = shell_command("glab", ["mr", "create", "--repo", repo.path, "--source-branch",
                                            validate_branch_field(branch, "branch"), "--target-branch",
                                            validate_branch_field(base_branch, "base_branch"), "--fill", "--yes"], env)
        return ForgeCardSnippets(
            view_diff=shell_command("glab", ["mr", "diff", iid, "--repo", repo.path], env) if iid else "",
            checkout=shell_command("glab", ["mr", "checkout", iid, "--repo", repo.path], env) if iid else "",
            create_change=create,
        )

    def doctor_checks(self) -> tuple[DoctorCheck, ...]:
        return (
            DoctorCheck(name="glab", tool="glab", args=("--version",), hint="Install the GitLab CLI: https://gitlab.com/gitlab-org/cli"),
            DoctorCheck(name="glab-auth", tool="glab", args=("auth", "status"), hint="Run `glab auth login`."),
        )
