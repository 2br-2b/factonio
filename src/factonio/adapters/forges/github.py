"""GitHub (github.com and GitHub Enterprise, optionally ``host:port``) Forge Adapter over the ``gh`` CLI.

Translation only: every call goes through `git_cli.run_gh` (``GH_HOST`` routing, never a shell), and every result
is normalized into `ports` shapes. Merge Gate policy, trail rows and the Information Barrier stay in the core.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional

from ...foundation.git_cli import run_gh
from ...foundation.ports import (
    ChangeCheck,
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
    DEFAULT_GITHUB_HOST,
    has_local_owner,
    is_network_remote_url,
    parse_forge_repo_spec,
    require_clean_str,
    validate_branch_field,
    validate_change_id,
    validate_full_sha,
)
from .common import (
    close_outcome,
    command_error,
    dict_field,
    json_list,
    json_object,
    json_output,
    list_field,
    land_refusal,
    require_ok,
    shell_command,
    text_field,
    validated_close,
    validated_land,
)

_PR_URL_RE = re.compile(r"/pull/([1-9][0-9]*)$")
_THREADS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$name){"
    "pullRequest(number:$number){reviewThreads(first:100,after:$cursor){pageInfo{hasNextPage endCursor} "
    "nodes{id isResolved path comments(first:1){nodes{databaseId body author{login __typename}}}}}}}}"
)
_VIEW_FIELDS = "number,state,isDraft,headRefOid,headRefName,baseRefName,mergeable,reviewDecision,statusCheckRollup,url"
_SUMMARY_FIELDS = "number,headRefName,baseRefName,headRefOid,title,url,isDraft"
_STATES = {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}
_MERGEABLE = {"MERGEABLE": True, "CONFLICTING": False}
_REVIEW_DECISIONS = {"APPROVED": True, "CHANGES_REQUESTED": False, "REVIEW_REQUIRED": False}
_RUN_CONCLUSIONS = {"SUCCESS": "pass", "NEUTRAL": "pass", "SKIPPED": "skipped"}
_CONTEXT_STATES = {"SUCCESS": "pass", "FAILURE": "fail", "ERROR": "fail"}
MAX_THREAD_PAGES = 50
MAX_LIST = 1000


def check_from_rollup(item: Mapping[str, Any]) -> ChangeCheck:
    """One ``statusCheckRollup`` entry (``CheckRun`` or ``StatusContext``) as a normalized `ChangeCheck`."""
    if item.get("__typename") == "StatusContext":
        status = _CONTEXT_STATES.get(text_field(item, "state").upper(), "pending")
        return ChangeCheck(name=text_field(item, "context"), status=status, url=text_field(item, "targetUrl") or None,
                           raw=text_field(item, "state"))
    if text_field(item, "status").upper() != "COMPLETED":
        status = "pending"
    else:
        status = _RUN_CONCLUSIONS.get(text_field(item, "conclusion").upper(), "fail")
    return ChangeCheck(name=text_field(item, "name"), status=status, url=text_field(item, "detailsUrl") or None,
                       raw=text_field(item, "conclusion"))


def thread_from_node(node: Mapping[str, Any]) -> ReviewThread:
    comments = dict_field(node, "comments")
    first = next((c for c in list_field(comments, "nodes") if isinstance(c, dict)), {})
    author = dict_field(first, "author")
    login = text_field(author, "login")
    comment_id = first.get("databaseId")
    return ReviewThread(
        thread_id=text_field(node, "id"), author=login, body=text_field(first, "body"),
        path=text_field(node, "path") or None,
        is_review_bot=author.get("__typename") == "Bot" or login.endswith("[bot]"),
        comment_id=comment_id if isinstance(comment_id, int) and not isinstance(comment_id, bool) else None,
    )


def _head_sha(value: Any, what: str) -> str:
    try:
        return validate_full_sha(value, what)
    except ValueError as exc:
        raise ForgeError(str(exc)) from None


def _summary(data: Mapping[str, Any]) -> ChangeSummary:
    return ChangeSummary(
        change_id=validate_change_id(data.get("number")), head_branch=text_field(data, "headRefName"),
        base_branch=text_field(data, "baseRefName"), head_sha=text_field(data, "headRefOid").lower(),
        title=text_field(data, "title"), draft=data.get("isDraft") is True, url=text_field(data, "url") or None,
    )


def _listed(data: Mapping[str, Any]) -> ChangeSummary:
    """`_summary` plus state and provenance; an unknown state reads ``open`` and a non-boolean
    ``isCrossRepository`` stays unknown (``None``), so neither can make a Change look finished or same-repository."""
    cross = data.get("isCrossRepository")
    return replace(_summary(data), state=_STATES.get(text_field(data, "state"), "open"),
                   is_cross_repository=cross if isinstance(cross, bool) else None)


class GitHubForgeAdapter:
    id = "github"
    default_host: Optional[str] = DEFAULT_GITHUB_HOST
    workflow_globs: tuple[str, ...] = (".github/workflows/*.yml", ".github/workflows/*.yaml")

    # --- identity & URLs -----------------------------------------------------------------------------------
    def parse_spec(self, spec: str, *, host: Optional[str] = None) -> RepoIdentity:
        path, slug, resolved = parse_forge_repo_spec(spec, default_host=self.default_host, host=host, max_segments=2)
        if has_local_owner(path):
            raise ValueError(f"{path!r} is a local repository; register it on the local forge")
        return RepoIdentity(forge=self.id, host=resolved, path=path, slug=slug)

    def repo_url(self, repo: RepoIdentity) -> Optional[str]:
        return f"https://{repo.host or self.default_host}/{repo.path}"

    def change_url(self, repo: RepoIdentity, change_id: ChangeId) -> Optional[str]:
        return f"{self.repo_url(repo)}/pull/{validate_change_id(change_id)}"

    def issue_url(self, repo: RepoIdentity, number: int) -> Optional[str]:
        return f"{self.repo_url(repo)}/issues/{validate_change_id(number, field='issue')}"

    def parse_origin_url(self, url: str) -> Optional[RepoIdentity]:
        if not is_network_remote_url(url):
            return None
        try:
            ident = self.parse_spec(url.strip())
        except ValueError:
            return None
        other = infer_forge_from_url_host(ident.host)
        return None if other not in (None, self.id) else ident

    # --- gh plumbing -----------------------------------------------------------------------------------------
    @staticmethod
    def _repo_arg(repo: RepoIdentity) -> str:
        return f"{repo.host}/{repo.path}" if repo.host else repo.path

    def _gh(self, repo: RepoIdentity, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess:
        # A spawn failure or timeout becomes a failed result, so merge / close still read the outcome back.
        return run_gh(args, host=repo.host, timeout=timeout, capture_errors=True)

    def _pr_view(self, repo: RepoIdentity, ref: str, fields: str) -> dict[str, Any]:
        args = ["pr", "view", ref, "--repo", self._repo_arg(repo), "--json", fields]
        return json_object(self._gh(repo, args), "gh pr view")

    # --- repository ----------------------------------------------------------------------------------------
    def inspect_repo(self, repo: RepoIdentity, *, checkout: Optional[Path] = None) -> RepoMetadata:
        args = ["repo", "view", self._repo_arg(repo), "--json", "defaultBranchRef,visibility,url"]
        data = json_object(self._gh(repo, args), "gh repo view")
        ref = dict_field(data, "defaultBranchRef")
        branch = text_field(ref, "name")
        if not branch:
            raise ForgeError(f"gh repo view returned no default branch for {repo.path}")
        return RepoMetadata(
            default_branch=branch, visibility=text_field(data, "visibility").lower() or None,
            url=text_field(data, "url") or None, has_required_checks=self._has_required_checks(repo, branch),
        )

    def _has_required_checks(self, repo: RepoIdentity, branch: str) -> Optional[bool]:
        """Whether a ruleset requires status checks on ``branch``, reading every page; ``None`` when the rules
        cannot all be read."""
        args = ["api", "--paginate", "--slurp", f"repos/{repo.path}/rules/branches/{branch}"]
        try:
            pages = json_output(self._gh(repo, args), "gh api rules")
        except ForgeError:
            return None
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            return None
        return any(isinstance(rule, dict) and rule.get("type") == "required_status_checks"
                   for page in pages for rule in page)

    def clone_repo(self, repo: RepoIdentity, dest: Path) -> None:
        require_ok(self._gh(repo, ["repo", "clone", self._repo_arg(repo), str(dest)], timeout=600), "gh repo clone")

    # --- changes -------------------------------------------------------------------------------------------
    def inspect_change(
        self, repo: RepoIdentity, change_id: ChangeId, *, checkout: Optional[Path] = None,
        base_branch: Optional[str] = None,
    ) -> ChangeState:
        number = validate_change_id(change_id)
        data = self._pr_view(repo, str(number), _VIEW_FIELDS)
        state = _STATES.get(text_field(data, "state"))
        if state is None:
            raise ForgeError(f"gh pr view returned an unknown state {data.get('state')!r}")
        return ChangeState(
            forge=self.id, change_id=number, state=state, head_sha=_head_sha(data.get("headRefOid"), "headRefOid"),
            head_branch=text_field(data, "headRefName"), base_branch=text_field(data, "baseRefName"),
            draft=data.get("isDraft") is True, mergeable=_MERGEABLE.get(text_field(data, "mergeable")),
            approved=_REVIEW_DECISIONS.get(text_field(data, "reviewDecision")),
            checks=tuple(check_from_rollup(i) for i in list_field(data, "statusCheckRollup") if isinstance(i, dict)),
            review_threads=self._review_threads(repo, int(number)),
            url=text_field(data, "url") or self.change_url(repo, number),
        )

    def _review_threads(self, repo: RepoIdentity, number: int) -> tuple[ReviewThread, ...]:
        owner, name = repo.path.split("/", 1)
        threads: list[ReviewThread] = []
        cursor: Optional[str] = None
        for _ in range(MAX_THREAD_PAGES):
            args = ["api", "graphql", "-f", f"query={_THREADS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                    "-F", f"number={number}", *(["-f", f"cursor={cursor}"] if cursor else [])]
            conn = self._threads_page(repo, args)
            threads += [thread_from_node(n) for n in list_field(conn, "nodes")
                        if isinstance(n, dict) and n.get("isResolved") is False]
            info = dict_field(conn, "pageInfo")
            cursor = text_field(info, "endCursor") if info.get("hasNextPage") is True else None
            if not cursor:
                return tuple(threads)
        raise ForgeError(f"review threads of #{number} exceed {MAX_THREAD_PAGES} pages")

    def _threads_page(self, repo: RepoIdentity, args: list[str]) -> dict[str, Any]:
        payload = json_object(self._gh(repo, args), "gh api graphql")
        if payload.get("errors"):
            raise ForgeError(f"gh api graphql returned errors: {payload['errors']!r}")
        node: Any = payload
        for key in ("data", "repository", "pullRequest", "reviewThreads"):
            node = node.get(key) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            raise ForgeError("gh api graphql returned no pull request review threads")
        return node

    def create_change(self, req: CreateChangeReq) -> ChangeSummary:
        head = validate_branch_field(req.head_branch, "head_branch")
        base = validate_branch_field(req.base_branch, "base_branch")
        sha = validate_full_sha(req.head_sha, "head_sha")
        require_clean_str(req.title, "title", non_empty=True)
        require_clean_str(req.body, "body")
        args = ["pr", "create", "--repo", self._repo_arg(req.repo), "--base", base, "--head", head,
                "--title", req.title, "--body", req.body, *(["--draft"] if req.draft else [])]
        created = _PR_URL_RE.search(require_ok(self._gh(req.repo, args, timeout=60), "gh pr create").strip())
        if created is None:
            raise ForgeError("gh pr create printed no pull request URL to read back")
        summary = _summary(self._pr_view(req.repo, created.group(1), _SUMMARY_FIELDS))
        if summary.head_sha != sha or summary.base_branch != base:
            raise ForgeError(f"gh pr create readback mismatch: head {summary.head_sha} on {summary.base_branch!r}, "
                             f"expected {sha} on {base!r}")
        return summary

    def land_change(self, req: LandReq) -> LandResult:
        try:
            number, sha = validated_land(req, self.id)
            url = self.change_url(req.repo, number)
            return self._land(req, int(number), sha, url)
        except (ValueError, ForgeError) as exc:
            return land_refusal(req, req.change_id, str(exc))

    def _land(self, req: LandReq, number: int, sha: str, url: Optional[str]) -> LandResult:
        before = self._pr_view(req.repo, str(number), "state,headRefOid")
        if before.get("state") != "OPEN":
            return land_refusal(req, number, f"#{number} is {text_field(before, 'state').lower()}, not open", url)
        if text_field(before, "headRefOid").lower() != sha:
            return land_refusal(req, number, f"HEAD drift: #{number} is at {before.get('headRefOid')}, not {sha}", url)
        args = ["pr", "merge", str(number), "--repo", self._repo_arg(req.repo), f"--{req.method}",
                "--match-head-commit", sha, *(["--delete-branch"] if req.delete_branch else []),
                *(["--subject", req.commit_title] if req.commit_title else [])]
        proc = self._gh(req.repo, args, timeout=120)
        failure = command_error(proc, "gh pr merge") if proc.returncode != 0 else None
        try:
            after = self._pr_view(req.repo, str(number), "state,mergeCommit,headRefOid")
        except ForgeError as exc:
            prefix = f"{failure}; " if failure else ""
            return land_refusal(req, number, f"{prefix}merge state unverified, check #{number} before retrying: {exc}",
                                url)
        if after.get("state") != "MERGED":
            return land_refusal(req, number, failure or f"gh pr merge readback: #{number} is not merged", url)
        if text_field(after, "headRefOid").lower() != sha:
            return land_refusal(req, number, f"#{number} was merged at {after.get('headRefOid')}, not the requested "
                                             f"{sha}", url)
        # `gh pr merge` merges before it deletes the branch, so a failed command can still have merged.
        commit = dict_field(after, "mergeCommit")
        return LandResult(ok=True, change_id=number, method=req.method, merged=True,
                          landed_sha=text_field(commit, "oid").lower() or None, url=url,
                          error=None if failure is None else f"merged, but {failure}")

    def close_change(self, req: CloseChangeReq) -> CloseChangeResult:
        try:
            number, sha = validated_close(req, self.id)
            return self._close(req, int(number), sha)
        except (ValueError, ForgeError) as exc:
            return CloseChangeResult(ok=False, change_id=req.change_id, closed=False, error=str(exc))

    def _close(self, req: CloseChangeReq, number: int, sha: Optional[str]) -> CloseChangeResult:
        data = self._pr_view(req.repo, str(number), "state,headRefOid")
        head = text_field(data, "headRefOid").lower() or None
        state = data.get("state")
        if state != "OPEN":
            ok = state == "CLOSED"
            error = None if ok else f"#{number} is {text_field(data, 'state').lower()}; nothing to close"
            return CloseChangeResult(ok=ok, change_id=number, closed=False, already_closed=ok, head_sha=head,
                                     error=error)
        if sha is not None and head != sha:
            return CloseChangeResult(ok=False, change_id=number, closed=False, head_sha=head,
                                     error=f"HEAD drift: #{number} is at {head}, not {sha}")
        args = ["pr", "close", str(number), "--repo", self._repo_arg(req.repo),
                *(["--comment", req.comment] if req.comment else []), *(["--delete-branch"] if req.delete_branch else [])]
        proc = self._gh(req.repo, args, timeout=60)
        failure = command_error(proc, "gh pr close") if proc.returncode != 0 else None
        # `gh pr close` closes before it deletes the branch, so read the state back even after a failure.
        try:
            closed = self._pr_view(req.repo, str(number), "state").get("state") == "CLOSED"
        except ForgeError as exc:
            prefix = f"{failure}; " if failure else ""
            return CloseChangeResult(ok=False, change_id=number, closed=False, head_sha=head,
                                     error=f"{prefix}close state unverified, check #{number}: {exc}")
        return close_outcome(number, closed, head, failure, f"gh pr close readback: #{number} is not closed")

    def retarget_change(self, repo: RepoIdentity, change_id: ChangeId, base_branch: str) -> None:
        number = str(validate_change_id(change_id))
        base = validate_branch_field(base_branch, "base_branch")
        require_ok(self._gh(repo, ["pr", "edit", number, "--repo", self._repo_arg(repo), "--base", base]), "gh pr edit")
        if self._pr_view(repo, number, "baseRefName").get("baseRefName") != base:
            raise ForgeError(f"gh pr edit readback: #{number} does not target {base!r}")

    def list_open_changes(
        self, repo: RepoIdentity, *, checkout: Optional[Path] = None, base_branch: Optional[str] = None,
    ) -> tuple[ChangeSummary, ...]:
        base = None if base_branch is None else validate_branch_field(base_branch, "base_branch")
        args = ["pr", "list", "--repo", self._repo_arg(repo), "--state", "open", "--limit", str(MAX_LIST + 1),
                "--json", _SUMMARY_FIELDS, *(["--base", base] if base is not None else [])]
        rows = tuple(_summary(row) for row in json_list(self._gh(repo, args), "gh pr list"))
        if len(rows) > MAX_LIST:
            raise ForgeError(f"gh pr list found more than {MAX_LIST} open pull requests; refusing a partial list")
        return rows if base is None else tuple(r for r in rows if r.base_branch == base)

    def list_changes(self, repo: RepoIdentity, *, checkout: Optional[Path] = None) -> tuple[ChangeSummary, ...]:
        args = ["pr", "list", "--repo", self._repo_arg(repo), "--state", "all", "--limit", str(MAX_LIST + 1),
                "--json", f"{_SUMMARY_FIELDS},state,isCrossRepository"]
        rows = tuple(_listed(row) for row in json_list(self._gh(repo, args), "gh pr list"))
        if len(rows) > MAX_LIST:
            raise ForgeError(f"gh pr list found more than {MAX_LIST} pull requests; refusing a partial list")
        return rows

    def fetch_change_refspec(self, repo: RepoIdentity, change_id: ChangeId) -> Optional[str]:
        number = validate_change_id(change_id)
        return f"+refs/pull/{number}/head:refs/factonio/change/{number}/head"

    def list_open_issues(self, repo: RepoIdentity, *, limit: int = 100) -> tuple[IssueSummary, ...]:
        count = validate_change_id(limit, field="limit")
        args = ["issue", "list", "--repo", self._repo_arg(repo), "--state", "open", "--limit", str(count),
                "--json", "number,title,body,labels,url"]
        return tuple(
            IssueSummary(
                number=int(validate_change_id(row.get("number"), field="issue")), title=text_field(row, "title"),
                body=text_field(row, "body"), url=text_field(row, "url") or None,
                labels=tuple(text_field(lb, "name") for lb in list_field(row, "labels") if isinstance(lb, dict)),
            )
            for row in json_list(self._gh(repo, args), "gh issue list")
        )

    # --- operator surfaces ---------------------------------------------------------------------------------
    def card_snippets(
        self, repo: RepoIdentity, *, change_id: Optional[ChangeId] = None, branch: Optional[str] = None,
        base_branch: Optional[str] = None,
    ) -> ForgeCardSnippets:
        env = {"GH_HOST": repo.host or "github.com"}
        arg = self._repo_arg(repo)
        number = None if change_id is None else str(validate_change_id(change_id))
        create = ""
        if branch is not None and base_branch is not None:
            create = shell_command("gh", ["pr", "create", "--repo", arg, "--base",
                                          validate_branch_field(base_branch, "base_branch"), "--head",
                                          validate_branch_field(branch, "branch"), "--fill"], env)
        return ForgeCardSnippets(
            view_diff=shell_command("gh", ["pr", "diff", number, "--repo", arg], env) if number else "",
            checkout=shell_command("gh", ["pr", "checkout", number, "--repo", arg], env) if number else "",
            create_change=create,
        )

    def doctor_checks(self) -> tuple[DoctorCheck, ...]:
        return (
            DoctorCheck(name="gh", tool="gh", args=("--version",), hint="Install the GitHub CLI: https://cli.github.com"),
            DoctorCheck(name="gh-auth", tool="gh", args=("auth", "status"), hint="Run `gh auth login`."),
        )
