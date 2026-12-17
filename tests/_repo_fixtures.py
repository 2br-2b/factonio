"""Shared git / GitHub fixtures for the Repository, PR gate, publish and stacked-PR test suites.

Thin builders only: fake `gh` stand-ins, real-git temp repositories under an isolated home, and Kanban / trail
readers. Every caller wraps them in `tests._env.isolated_hermes_home()`.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT

HEAD_SHA = "a" * 40
SHA = "ab" * 20
SHA256 = "cd" * 32
TWO_VENDORS = ["anthropic/claude-opus-4-6", "openai/gpt-5"]


def auto_policy_gate() -> Any:
    """Run `factonio_land_change` / `factonio_publish_change` handlers as under an explicit `auto` policy (no `ask` escalation
    token needed), for tests that exercise the domain behind the tool; the worker-profile refusal still applies."""
    return mock.patch("factonio.entrypoints.agent_tools.effective_tool_policy", return_value="auto")


# ---------------------------------------------------------------------------
# Fake `gh`
# ---------------------------------------------------------------------------


def _proc(stdout: str = "", rc: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["gh"], returncode=rc, stdout=stdout, stderr=stderr)


def _check(name: str, conclusion: Optional[str] = "SUCCESS", status: str = "COMPLETED") -> dict:
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}


def _status(context: str, state: str = "SUCCESS") -> dict:
    return {"__typename": "StatusContext", "context": context, "state": state}


def _conn(nodes: list) -> dict:
    return {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}


def _thread(tid: str, *, resolved: bool = False, body: str = "Please fix", line: Optional[int] = 10,
            original_line: Optional[int] = None, path: str = "src/app.py") -> dict:
    return {
        "id": tid,
        "isResolved": resolved,
        "path": path,
        "line": line,
        "originalLine": original_line,
        "comments": {"nodes": [{"author": {"login": "reviewer"}, "body": body, "createdAt": "2026-11-20T10:00:00Z"}]},
    }


def _page(nodes: list, cursor: Optional[str] = None) -> dict:
    return {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "nodes": nodes}


def _pr(*, thread_pages: Optional[list[dict]] = None, context_pages: Optional[list[dict]] = None,
        rollup_state: Optional[str] = "SUCCESS", **fields: Any) -> dict:
    """Return a PR fixture: base fields + paged threads/contexts consumed by `FakeGh`."""
    pr = {
        "number": 12,
        "url": "https://github.com/acme/sample/pull/12",
        "title": "Add retries",
        "state": "OPEN",
        "isDraft": False,
        "headRefName": "feat/retries",
        "headRefOid": HEAD_SHA,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
    }
    pr.update(fields)
    return {
        "pr": pr,
        "thread_pages": thread_pages if thread_pages is not None else [_page([])],
        "context_pages": context_pages if context_pages is not None else [_page([_check("ci")])],
        "rollup_state": rollup_state,
    }


class FakeGh:
    """Stand-in for `factonio.repos._run_gh` that serves paginated GraphQL and merge/readback calls."""

    def __init__(self, fixture: dict, *, merge_rc: int = 0, readback: Any = None) -> None:
        self.fixture = fixture
        self.merge_rc = merge_rc
        self.readback = readback
        self.calls: list[list[str]] = []

    @staticmethod
    def _fields(args: list[str]) -> dict[str, str]:
        out = {}
        for i, a in enumerate(args):
            if a in ("-f", "-F") and i + 1 < len(args):
                k, _, v = args[i + 1].partition("=")
                out[k] = v
        return out

    def _pager(self, pages: list[dict], cursor: Optional[str]) -> dict:
        if not cursor:
            return pages[0]
        idx = int(cursor.rsplit("-", 1)[1])
        return pages[idx]

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:2] == ["api", "graphql"]:
            f = self._fields(args)
            assert f["owner"] == "acme" and f["name"] == "sample", f
            assert "reviewThreads" in f["query"] and "statusCheckRollup" in f["query"]
            fx = self.fixture
            pr = dict(fx["pr"])
            pr["reviewThreads"] = self._pager(fx["thread_pages"], f.get("threadsCursor"))
            rollup = None
            if fx["rollup_state"] is not None or fx["context_pages"]:
                rollup = {"state": fx["rollup_state"], "contexts": self._pager(fx["context_pages"], f.get("contextsCursor"))}
            pr["commits"] = {"nodes": [{"commit": {"oid": pr["headRefOid"], "statusCheckRollup": rollup}}]}
            return _proc(json.dumps({"data": {"repository": {"pullRequest": pr}}}))
        if args[:2] == ["pr", "merge"]:
            return _proc("", rc=self.merge_rc, stderr="merge failed" if self.merge_rc else "")
        if args[:2] == ["pr", "view"]:
            if isinstance(self.readback, subprocess.CompletedProcess):
                return self.readback
            return _proc(json.dumps(self.readback))
        raise AssertionError(f"unexpected gh call {args}")


def _pr_node(
    number: int = 12,
    *,
    head_branch: str = "feat/x",
    head_sha: str = HEAD_SHA,
    base_branch: str = "main",
    contexts: Optional[list] = None,
    rollup_state: Optional[str] = "SUCCESS",
    threads: Optional[list] = None,
    history: Optional[list] = None,
    **fields: Any,
) -> dict:
    """A complete single-page GraphQL `pullRequest` node, served per PR number by `Gh`."""
    node = {
        "number": number,
        "url": f"https://github.com/acme/sample/pull/{number}",
        "title": f"PR {number}",
        "state": "OPEN",
        "isDraft": False,
        "headRefName": head_branch,
        "headRefOid": head_sha,
        "baseRefName": base_branch,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "reviewThreads": _conn(threads or []),
        "commits": {"nodes": [{"commit": {"oid": head_sha, "statusCheckRollup": {
            "state": rollup_state,
            "contexts": _conn(contexts if contexts is not None else [_check("ci")]),
        }}}]},
    }
    if history is not None:
        node["commitHistory"] = {"nodes": [
            {"commit": {"oid": oid, "statusCheckRollup": ({"state": st} if st else None)}} for oid, st in history
        ]}
    node.update(fields)
    return node


class Gh:
    """Fake `gh`: GraphQL gate per PR number (or a scripted response list), merge and readback."""

    def __init__(self, prs: Optional[dict[int, dict]] = None, *, script: Optional[list] = None,
                 views: Optional[dict[int, dict]] = None) -> None:
        self.prs = prs or {}
        self.script = list(script or [])
        self.views = views or {}
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:2] == ["api", "graphql"]:
            if self.script:
                item = self.script.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item
            number = next(int(a.split("=", 1)[1]) for a in args if a.startswith("number="))
            if number not in self.prs:
                return _proc(json.dumps({"data": {"repository": {"pullRequest": None}}}))
            repo = {"pullRequest": self.prs[number], "defaultBranchRef": {"name": "main"}}
            return _proc(json.dumps({"data": {"repository": repo}}))
        if args[:2] == ["pr", "merge"]:
            return _proc("")
        if args[:2] == ["pr", "view"]:
            return _proc(json.dumps(self.views[int(args[2])]))
        raise AssertionError(f"unexpected gh call {args}")

    def graphql_calls(self) -> int:
        return sum(1 for c in self.calls if c[:2] == ["api", "graphql"])


class PublishGh:
    """Fake `gh` for `pr create` / `pr view`; snapshots the --body-file content during the call."""

    def __init__(self, *, head: Optional[str] = None, base: str = "main", number: int = 42,
                 create_rc: int = 0, view_rc: int = 0, view_stdout: Optional[str] = None) -> None:
        self.head = head
        self.base = base
        self.number = number
        self.create_rc = create_rc
        self.view_rc = view_rc
        self.view_stdout = view_stdout
        self.calls: list[list[str]] = []
        self.body_path: Optional[str] = None
        self.body_text: Optional[str] = None
        self.draft = False

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:2] == ["pr", "create"]:
            self.body_path = args[args.index("--body-file") + 1]
            self.body_text = Path(self.body_path).read_text(encoding="utf-8")
            self.draft = "--draft" in args
            if self.create_rc:
                return _proc("", rc=self.create_rc, stderr="a pull request already exists")
            return _proc(f"https://github.com/acme/sample/pull/{self.number}\n")
        if args[:2] == ["pr", "view"]:
            if self.view_rc:
                return _proc("", rc=self.view_rc, stderr="not found")
            if self.view_stdout is not None:
                return _proc(self.view_stdout)
            return _proc(json.dumps({
                "number": self.number,
                "url": f"https://github.com/acme/sample/pull/{self.number}",
                "headRefOid": self.head,
                "baseRefName": self.base,
                "state": "OPEN",
                "isDraft": self.draft,
            }))
        raise AssertionError(f"unexpected gh call {args}")


# ---------------------------------------------------------------------------
# Real-git fixtures
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def _git_env() -> contextlib.AbstractContextManager:
    return mock.patch.dict(os.environ, {
        "GIT_AUTHOR_NAME": "Factonio Test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Factonio Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
    })


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_origin(home: Path) -> tuple[Path, Path, Path]:
    """Bare origin + operator clone (registered) + upstream clone (simulates GitHub merges)."""
    origin = home / "origin.git"
    _git(home, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = home / "seed"
    _git(home, "clone", "-q", str(origin), str(seed))
    _git(seed, "symbolic-ref", "HEAD", "refs/heads/main")
    _commit(seed, {"a.txt": "a\n", "b.txt": "b\n"}, "init")
    _git(seed, "push", "-q", "origin", "main")
    local = home / "dev" / "sample"
    local.parent.mkdir(parents=True, exist_ok=True)
    _git(home, "clone", "-q", str(origin), str(local))
    return origin, local, seed


class Repo:
    """Bare origin + upstream `seed` clone + registered operator clone with a pushed `feat/x` branch."""

    def __init__(self, home: Path) -> None:
        self.origin = home / "origin.git"
        _git(home, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.seed = home / "seed"
        _git(home, "clone", "-q", str(self.origin), str(self.seed))
        _git(self.seed, "symbolic-ref", "HEAD", "refs/heads/main")
        _commit(self.seed, {"a.txt": "a\n", "b.txt": "b\n", ".github/workflows/ci.yml": "on: push\n"}, "init")
        _git(self.seed, "push", "-q", "origin", "main")
        _git(self.seed, "checkout", "-q", "-b", "feat/x")
        self.head = _commit(self.seed, {"a.txt": "a\nfeature\n"}, "feature")
        _git(self.seed, "push", "-q", "origin", "feat/x")
        _git(self.seed, "checkout", "-q", "main")
        self.local = home / "dev" / "sample"
        self.local.parent.mkdir(parents=True, exist_ok=True)
        _git(home, "clone", "-q", str(self.origin), str(self.local))

    def trunk(self, files: dict[str, str]) -> None:
        _git(self.seed, "checkout", "-q", "main")
        _commit(self.seed, files, "trunk")
        _git(self.seed, "push", "-q", "origin", "main")

    def register(self) -> None:
        from factonio.repos import add_repo

        add_repo("acme/sample", local_path=str(self.local), clone=False, inspect_remote=False)


class PublishFixture:
    """Bare `origin` + registered operator clone `local` with an unpublished `feat/x` branch, locally verified against
    ``verified_base`` (``None``: never verified)."""

    def __init__(self, home: Path, verified_base: Optional[str] = "main") -> None:
        self.origin = home / "origin.git"
        _git(home, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = home / "seed"
        _git(home, "clone", "-q", str(self.origin), str(seed))
        _git(seed, "symbolic-ref", "HEAD", "refs/heads/main")
        self.base_sha = _commit(seed, {"README": "hello\n"}, "init")
        _git(seed, "push", "-q", "origin", "main")
        self.local = home / "dev" / "sample"
        self.local.parent.mkdir(parents=True, exist_ok=True)
        _git(home, "clone", "-q", str(self.origin), str(self.local))
        _git(self.local, "checkout", "-q", "-b", "feat/x")
        self.sha = _commit(self.local, {"x.txt": "x\n"}, "feat x")
        _git(self.local, "checkout", "-q", "main")

        from factonio.repos import add_repo

        add_repo("acme/sample", local_path=str(self.local), clone=False, inspect_remote=False)
        if verified_base is not None:
            self.verify(verified_base)

    def verify(self, base: str = "main", *, branch: str = "feat/x", sha: Optional[str] = None) -> list[str]:
        """Record a passing local verification (done Code + Behavior Check cards) for ``branch`` at ``sha``."""
        return seed_local_verification("acme/sample", branch, sha or self.sha, base)

    def origin_ref(self, branch: str) -> Optional[str]:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=str(self.origin), capture_output=True, text=True, check=False,
        )
        return proc.stdout.strip() or None


# ---------------------------------------------------------------------------
# Registry, Kanban and trail helpers
# ---------------------------------------------------------------------------


def _register(home: Path, spec: str = "acme/svc", *, git_repo: bool = False, **kw: Any) -> Path:
    """Register `spec` with a stub (or, with ``git_repo``, a real) checkout under ``home/dev``; return its path."""
    from factonio.repos import add_repo

    if git_repo:
        from tests._harness_fixtures import _make_repo

        local = _make_repo(home / "dev", spec.split("/")[1])
    else:
        local = home / "dev" / spec.split("/")[1]
        (local / ".git").mkdir(parents=True, exist_ok=True)
    add_repo(spec, local_path=str(local), clone=False, inspect_remote=False, **kw)
    return local


def _store(home: Path) -> dict[str, Any]:
    return json.loads((home / "plugin-data" / "factonio" / "repos.json").read_text(encoding="utf-8"))


def _set_repo_field(slug: str, **fields: Any) -> None:
    """Write raw (unvalidated) fields into a registered Repository, bypassing `update_repo`."""
    from factonio.config.config import list_repos, save_repos_store

    repos = list_repos()
    repos[slug].update(fields)
    save_repos_store(repos)


def _get_task(task_id: str):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        task = kb.get_task(conn, task_id)
    assert task is not None
    return task


def _complete(task_id: str, verdict: Optional[str], **meta: Any) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    metadata = dict(meta) if verdict is None else {"verdict": verdict, **meta}
    with connect_closing() as conn:
        assert kb.complete_task(conn, task_id, summary=f"verdict {verdict}", metadata=metadata), task_id


def known_workstream(workstream: str) -> None:
    """Give ``workstream`` the Trail entry its start records before its first Card: Cards of a Workstream without one
    leave its pause state unknown, so publish, land and restack refuse it."""
    from factonio import trail

    if not trail.query_decisions(workstream=workstream, limit=1):
        trail.record_transition("start_workstream", workstream=workstream, phase="build", why="seed", result="spawned",
                                evidence={"request": "seeded test Workstream"})


def seed_local_verification(repo: str, branch: str, sha: str, base: str = "main", *, verdict: str = "pass",
                            workstream: str = "t-pub") -> list[str]:
    """Done Code Check + Behavior Check cards stamped for the unpublished ``repo@branch`` at ``sha`` (``verdict``), in a
    `known_workstream`."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    known_workstream(workstream)
    body = f"- Repository: `{repo}`\n- Local branch target: `{branch}` (base=`{base}`, head=`{sha}`)\n"
    with connect_closing() as conn:
        ids = [kb.create_task(conn, title=f"[verify:{kind}] {repo}@{branch}", body=body, assignee="factonio",
                              tenant=workstream, skills=[f"factonio:verify-{kind}"]) for kind in ("code", "behavior")]
    for task_id in ids:
        _complete(task_id, verdict)
    return ids


def _task_count() -> int:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])


def _trail_rows(decision: str, workstream: Optional[str] = None) -> list[dict[str, Any]]:
    from factonio.trail import query_decisions

    return [r for r in query_decisions(workstream=workstream, limit=500) if r["decision"] == decision]


# ---------------------------------------------------------------------------
# In-process CLI / Agent Tools
# ---------------------------------------------------------------------------


class _FakeCtx:
    """Strict plugin context: any registration hook beyond CLI commands and tools raises `AttributeError`."""

    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any) -> None:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}


def _tools() -> dict[str, dict[str, Any]]:
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _FakeCtx()
    register_tools(ctx)
    return ctx.tools


def _cli() -> Callable[..., tuple[int, str, str]]:
    """The registered `hermes factonio` CLI run in-process: ``run(*argv) -> (exit_code, stdout, stderr)``."""
    from factonio.entrypoints.commands import register_cli

    ctx = _FakeCtx()
    register_cli(ctx, PLUGIN_ROOT)
    entry = ctx.cli["factonio"]
    parser = argparse.ArgumentParser(prog="hermes factonio")
    entry["setup_fn"](parser)

    def run(*argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                entry["handler_fn"](parser.parse_args(list(argv)))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    return run
