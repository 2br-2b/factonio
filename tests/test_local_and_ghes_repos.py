"""Local-only Git repositories and GitHub Enterprise Server (GHES) hosts.

Covers the pure host / repo-spec validators, `git_cli.run_gh` ``GH_HOST`` routing, local-only registration and
its fail-closed refusal of every remote-forge operation, an offline Build -> Mechanical Verification -> AI Verification local-branch
flow, and GHES ``host`` persistence and propagation across `gh` calls.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import ANY
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub
from tests._repo_fixtures import _cli, _commit, _get_task, _git, _git_env, _set_repo_field, _tools, seed_local_verification

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

GHE = "ghe.example.com"


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def _store(home: Path) -> dict[str, Any]:
    path = home / "plugin-data" / "factonio" / "repos.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("repos", data) if isinstance(data, dict) else {}


def _local_git(home: Path, name: str = "app", branch: str = "trunk", origin: str | None = None) -> Path:
    repo = home / "work" / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", branch)
    if origin is not None:
        _git(repo, "remote", "add", "origin", origin)
    with _git_env():
        _commit(repo, {"README.md": "hello\n"}, "init")
    return repo


class _NoGh:
    """`gh` seam that records every call; any call is a test failure for local-only repositories."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        raise AssertionError(f"unexpected gh call: {args}")


class _GitSpy:
    """Wraps the real `_run_git` seam and records argv so pushes and fetches can be asserted absent."""

    def __init__(self) -> None:
        from factonio.repos import git_ops

        self.real = git_ops.run_git_default
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return self.real(args, **kw)

    def any(self, verb: str) -> bool:
        return any(verb in call for call in self.calls)


class TestValidateGithubHost(unittest.TestCase):
    def test_accepts_lowercase_fqdns(self):
        from factonio.foundation.validators import validate_github_host

        for host in ("github.com", "ghe.example.com", "a.b", "git-hub.corp-1.example.io", "x" * 63 + ".com"):
            with self.subTest(host=host):
                self.assertEqual(validate_github_host(host), host)

    def test_rejects_everything_else(self):
        from factonio.foundation.validators import validate_github_host

        bad = (
            None, 1, b"ghe.example.com", "", " ", "localhost", "https://ghe.example.com", "ghe.example.com/x",
            "ghe.example.com:8443", "user@ghe.example.com", "GHE.example.com", " ghe.example.com", "ghe.example.com ",
            "ghe..example.com", ".ghe.example.com", "ghe.example.com.", "-ghe.example.com", "ghe-.example.com",
            "ghe.example.com\n", "ghe\x00.com", "ghe_x.example.com", "x" * 64 + ".com", ("a" * 50 + ".") * 5 + "com",
            "holdout.example.com", "ghé.example.com",
        )
        for host in bad:
            with self.subTest(host=host), self.assertRaises(ValueError):
                validate_github_host(host)

    def test_field_name_in_message(self):
        from factonio.foundation.validators import validate_github_host

        with self.assertRaisesRegex(ValueError, "^--host must"):
            validate_github_host("bad host", "--host")


class TestParseRepoSpec(unittest.TestCase):
    def test_default_host_forms_match_normalize_repo(self):
        from factonio.foundation.validators import normalize_repo, parse_repo_spec

        for spec in ("acme/app", "https://github.com/acme/app", "https://github.com/acme/app.git",
                     "git@github.com:acme/app.git", "ssh://git@github.com/acme/app", "http://github.com/acme/app/"):
            with self.subTest(spec=spec):
                self.assertEqual(parse_repo_spec(spec), (*normalize_repo("acme/app"), None))
        self.assertEqual(parse_repo_spec("acme/app", host="github.com"), ("acme/app", "acme-app", None))

    def test_ghes_url_forms_return_the_host(self):
        from factonio.foundation.validators import parse_repo_spec

        for spec in (f"https://{GHE}/acme/app", f"https://{GHE}/acme/app.git", f"http://{GHE}/acme/app/",
                     f"git@{GHE}:acme/app.git", f"ssh://git@{GHE}/acme/app", "https://GHE.Example.COM/acme/app"):
            with self.subTest(spec=spec):
                self.assertEqual(parse_repo_spec(spec), ("acme/app", "acme-app", GHE))
        self.assertEqual(parse_repo_spec("acme/app", host=GHE), ("acme/app", "acme-app", GHE))
        with self.assertRaises(ValueError):
            parse_repo_spec(" acme/app ", host=GHE)
        self.assertEqual(parse_repo_spec(f"https://{GHE}/acme/app", host=GHE)[2], GHE)

    def test_fails_closed(self):
        from factonio.foundation.validators import parse_repo_spec

        for spec, host in (
            (f"https://{GHE}/acme/app", "github.com"), ("https://github.com/acme/app", GHE),
            (f"https://{GHE}/acme/app", "other.example.com"), ("https://ghe.example.com:8443/acme/app", None),
            ("https://user@ghe.example.com/acme/app", None), ("https://localhost/acme/app", None),
            ("https://ghe..example.com/acme/app", None), ("acme/app", "Bad Host"), ("acme/app", "localhost"),
            ("", None), ("acme", None), ("acme/app/extra", None), ("../app", None), ("acme/..", None),
            (f"https://{GHE}/acme/..", None), (f"ftp://{GHE}/acme/app", None), (None, None), (f"https://{GHE}/acme", None),
        ):
            with self.subTest(spec=spec, host=host), self.assertRaises(ValueError):
                parse_repo_spec(spec, host=host)  # type: ignore[arg-type]

    def test_normalize_repo_still_rejects_foreign_hosts(self):
        from factonio.foundation.validators import normalize_repo

        for spec in (f"https://{GHE}/acme/app", "https://gitlab.com/acme/app", "https://github.com.evil/acme/app"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                normalize_repo(spec)


class TestLocalRepoNames(unittest.TestCase):
    def test_is_local_repo_name(self):
        from factonio.foundation.validators import is_local_repo_name

        for name in ("local/app", "LOCAL/app", "Local/my.app_1"):
            self.assertTrue(is_local_repo_name(name), name)
        for name in ("acme/app", "local", "local/", "localx/app", "local/a/b", "local/a b", None, 3, "xlocal/app",
                     "local/..", "local/.", "local/---"):
            self.assertFalse(is_local_repo_name(name), name)

    def test_derive_local_repo_name(self):
        from factonio.foundation.validators import derive_local_repo_name

        self.assertEqual(derive_local_repo_name("app"), ("local/app", "local-app"))
        self.assertEqual(derive_local_repo_name("My App!"), ("local/My-App", "local-my-app"))
        self.assertEqual(derive_local_repo_name("..proj.."), ("local/proj", "local-proj"))
        for bad in ("", "...", "---", "!!", "__", None, "holdout"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                derive_local_repo_name(bad)


class TestRunGhHost(unittest.TestCase):
    def _env_for(self, host: Any) -> Any:
        from factonio.foundation.git_cli import run_gh

        seen: dict[str, Any] = {}

        def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            seen.update(argv=argv, **kw)
            return _proc()

        run_gh(["pr", "view", "1"], runner=runner, host=host)
        self.assertEqual(seen["argv"], ["gh", "pr", "view", "1"])
        return seen.get("env", "<absent>")

    def test_default_hosts_inherit_the_environment(self):
        for host in (None, "", "github.com", "GitHub.com"):
            with self.subTest(host=host):
                self.assertEqual(self._env_for(host), "<absent>")

    def test_enterprise_host_sets_gh_host(self):
        env = self._env_for(GHE)
        self.assertEqual(env["GH_HOST"], GHE)
        self.assertIn("PATH", env)


class TestGitOpsHelpers(unittest.TestCase):
    def test_pure_helpers(self):
        from factonio.repos.git_ops import gh_api_args, gh_call_kwargs, gh_repo_arg, is_local_only_repo, repo_host

        self.assertIsNone(repo_host(None))
        self.assertIsNone(repo_host({"repo": "acme/app"}))
        self.assertIsNone(repo_host({"host": "github.com"}))
        self.assertEqual(repo_host({"host": GHE}), GHE)
        for bad in ("", "GHE.example.com", "bad host", 7):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                repo_host({"host": bad})
        self.assertTrue(is_local_only_repo({"local_only": True, "repo": "acme/app"}))
        self.assertTrue(is_local_only_repo({"repo": "local/app"}))
        for entry in (None, {}, {"repo": "acme/app"}, {"local_only": "true", "repo": "acme/app"}, {"local_only": 1}):
            self.assertFalse(is_local_only_repo(entry), entry)
        self.assertEqual(gh_repo_arg("acme/app", None), "acme/app")
        self.assertEqual(gh_repo_arg("acme/app", GHE), f"{GHE}/acme/app")
        self.assertEqual(gh_api_args(["api", "graphql", "-f", "x"], None), ["api", "graphql", "-f", "x"])
        self.assertEqual(gh_api_args(["api", "graphql"], GHE), ["api", "--hostname", GHE, "graphql"])
        self.assertEqual(gh_api_args(["pr", "view"], GHE), ["pr", "view"])
        self.assertEqual(gh_api_args([], GHE), [])
        self.assertEqual(gh_call_kwargs(None, timeout=60), {"timeout": 60})
        self.assertEqual(gh_call_kwargs(GHE, timeout=60), {"timeout": 60, "host": GHE})
        self.assertEqual(gh_call_kwargs(None), {})


class TestManagedWorktreesExclusion(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="factonio-wt-exclude-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "empty.gitconfig").write_text("", encoding="utf-8")
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "empty.gitconfig")})
        for ctx in (_git_env(), env):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)
        self.repo = _local_git(self.root, branch="main")
        self.exclude = self.repo / ".git" / "info" / "exclude"

    def _status(self) -> str:
        return _git(self.repo, "status", "--porcelain=v1", "--untracked-files=all")

    def test_appends_once_to_info_exclude_and_never_touches_gitignore(self) -> None:
        from factonio.repos import ensure_worktrees_excluded

        self.exclude.write_bytes(b"*.log")
        (self.repo / ".worktrees" / "t_abc").mkdir(parents=True)
        (self.repo / ".worktrees" / "t_abc" / "x.py").write_text("x\n", encoding="utf-8")
        self.assertEqual(self._status(), "?? .worktrees/t_abc/x.py")
        first = ensure_worktrees_excluded(self.repo)
        self.assertEqual((first["ok"], first["changed"], first["excluded"], first["exclude_path"]),
                         (True, True, True, str(self.exclude.resolve())))
        self.assertEqual(self.exclude.read_bytes(), b"*.log\n/.worktrees/\n")
        self.assertEqual(self._status(), "")
        for _ in range(2):
            again = ensure_worktrees_excluded(str(self.repo))
            self.assertEqual((again["ok"], again["changed"], again["excluded"]), (True, False, True))
        self.assertEqual(self.exclude.read_bytes(), b"*.log\n/.worktrees/\n")
        self.assertFalse((self.repo / ".gitignore").exists())

    def test_missing_info_dir_and_newline_terminated_file(self) -> None:
        from factonio.repos import ensure_worktrees_excluded

        shutil.rmtree(self.exclude.parent)
        self.assertEqual(ensure_worktrees_excluded(self.repo)["changed"], True)
        self.assertEqual(self.exclude.read_bytes(), b"/.worktrees/\n")
        other = _local_git(self.root, name="other", branch="main")
        (other / ".git" / "info" / "exclude").write_bytes(b"# keep\n")
        self.assertEqual(ensure_worktrees_excluded(other)["excluded"], True)
        self.assertEqual((other / ".git" / "info" / "exclude").read_bytes(), b"# keep\n/.worktrees/\n")

    def test_already_ignored_by_tracked_gitignore_writes_nothing(self) -> None:
        from factonio.repos import ensure_worktrees_excluded

        _commit(self.repo, {".gitignore": ".worktrees/\n"}, "ignore worktrees")
        before = (self.exclude.read_bytes(), (self.repo / ".gitignore").read_bytes())
        res = ensure_worktrees_excluded(self.repo)
        self.assertEqual((res["ok"], res["changed"], res["excluded"]), (True, False, True))
        self.assertEqual((self.exclude.read_bytes(), (self.repo / ".gitignore").read_bytes()), before)

    def test_a_negating_gitignore_wins_and_is_reported_not_excluded(self) -> None:
        from factonio.repos import ensure_worktrees_excluded

        _commit(self.repo, {".gitignore": "!/.worktrees/\n"}, "unignore worktrees")
        res = ensure_worktrees_excluded(self.repo)
        self.assertEqual((res["ok"], res["changed"], res["excluded"]), (True, True, False))
        written = self.exclude.read_bytes()
        self.assertTrue(written.endswith(b"\n/.worktrees/\n"))
        again = ensure_worktrees_excluded(self.repo)
        self.assertEqual((again["ok"], again["changed"], again["excluded"]), (True, False, False))
        self.assertEqual(self.exclude.read_bytes(), written)
        self.assertEqual((self.repo / ".gitignore").read_text(encoding="utf-8"), "!/.worktrees/\n")
        self.exclude.write_bytes(b"/.worktrees/x\r\n /.worktrees/\r\n")
        self.assertEqual(ensure_worktrees_excluded(self.repo)["changed"], True)
        self.exclude.write_bytes(b"/.worktrees/\r\n")
        self.assertEqual(ensure_worktrees_excluded(self.repo)["changed"], False)
        self.assertEqual(self.exclude.read_bytes(), b"/.worktrees/\r\n")

    def test_linked_worktree_writes_the_shared_common_dir(self) -> None:
        from factonio.repos import ensure_worktrees_excluded

        linked = self.root / "linked"
        _git(self.repo, "worktree", "add", "-q", "-b", "side", str(linked))
        res = ensure_worktrees_excluded(linked)
        self.assertEqual((res["ok"], res["changed"], res["excluded"], res["exclude_path"]),
                         (True, True, True, str(self.exclude.resolve())))
        self.assertTrue(self.exclude.read_bytes().endswith(b"/.worktrees/\n"))
        self.assertFalse((linked / ".gitignore").exists())
        self.assertEqual(ensure_worktrees_excluded(self.repo)["changed"], False)

    def test_failures_return_not_ok_and_never_raise(self) -> None:
        from factonio.repos import ensure_worktrees_excluded

        plain = self.root / "plain"
        plain.mkdir()
        for path in (plain, self.root / "missing", "bad\0path"):
            with self.subTest(path=path):
                res = ensure_worktrees_excluded(path)
                self.assertEqual((res["ok"], res["changed"], res["excluded"]), (False, False, False))
                self.assertTrue(res["reason"])
        self.assertEqual(list(plain.iterdir()), [])
        self.exclude.unlink()
        self.exclude.mkdir()
        res = ensure_worktrees_excluded(self.repo)
        self.assertEqual((res["ok"], res["changed"], res["excluded"], res["exclude_path"]),
                         (False, False, False, str(self.exclude.resolve())))
        self.exclude.rmdir()
        with mock.patch("factonio.repos._run_git", side_effect=subprocess.TimeoutExpired(["git"], 30)):
            res = ensure_worktrees_excluded(self.repo)
        self.assertEqual((res["ok"], res["changed"], res["excluded"]), (False, False, False))
        self.assertIn("timed out", res["reason"])
        self.assertFalse(self.exclude.exists())

    def test_default_branch_sync_tolerates_only_untracked_worktrees(self) -> None:
        from factonio.repos.git_ops import sync_local_default_branch

        origin = self.root / "origin.git"
        _git(self.root, "init", "-q", "--bare", "-b", "main", str(origin))
        _git(self.repo, "remote", "add", "origin", str(origin))
        _git(self.repo, "push", "-q", "origin", "main")
        clone = self.root / "clone"
        _git(self.root, "clone", "-q", str(origin), str(clone))
        tip = _commit(clone, {"new.txt": "n\n"}, "advance")
        _git(clone, "push", "-q", "origin", "main")
        (self.repo / ".worktrees" / "t_abc").mkdir(parents=True)
        (self.repo / ".worktrees" / "t_abc" / "x").write_text("x\n", encoding="utf-8")
        for rel in (".worktreesx", "sub/.worktrees/f"):
            with self.subTest(rel=rel):
                (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / rel).write_text("x\n", encoding="utf-8")
                self.assertEqual(sync_local_default_branch(self.repo, "main"),
                                 (False, "skipped: working tree on 'main' is dirty"))
                (self.repo / rel).unlink()
        shutil.rmtree(self.repo / "sub")
        synced, note = sync_local_default_branch(self.repo, "main")
        self.assertEqual((synced, note), (True, "fast-forwarded checked-out 'main' to origin/main"))
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), tip)
        self.assertEqual((self.repo / ".worktrees" / "t_abc" / "x").read_text(encoding="utf-8"), "x\n")

    def test_default_branch_sync_never_overwrites_an_ignored_managed_file(self) -> None:
        from factonio.repos import ensure_worktrees_excluded
        from factonio.repos.git_ops import sync_local_default_branch

        origin = self.root / "origin.git"
        _git(self.root, "init", "-q", "--bare", "-b", "main", str(origin))
        _git(self.repo, "remote", "add", "origin", str(origin))
        _git(self.repo, "push", "-q", "origin", "main")
        self.assertTrue(ensure_worktrees_excluded(self.repo)["excluded"])
        clone = self.root / "clone"
        _git(self.root, "clone", "-q", str(origin), str(clone))
        safe = _commit(clone, {"new.txt": "n\n"}, "advance")
        _git(clone, "push", "-q", "origin", "main")
        local = self.repo / ".worktrees" / "keep.txt"
        local.parent.mkdir()
        local.write_text("mine\n", encoding="utf-8")
        (self.repo / ".worktrees" / "t_abc").mkdir()
        (self.repo / ".worktrees" / "t_abc" / "x").write_text("x\n", encoding="utf-8")
        self.assertEqual(sync_local_default_branch(self.repo, "main"),
                         (True, "fast-forwarded checked-out 'main' to origin/main"))
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), safe)
        _commit(clone, {".worktrees/keep.txt": "theirs\n"}, "track a colliding managed file")
        _git(clone, "push", "-q", "origin", "main")
        synced, note = sync_local_default_branch(self.repo, "main")
        self.assertFalse(synced)
        self.assertTrue(note.startswith("skipped: "), note)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), safe)
        self.assertEqual(local.read_text(encoding="utf-8"), "mine\n")


class TestLocalPublishPolicy(unittest.TestCase):
    def test_local_only_is_always_ask(self):
        from factonio.config.config import resolve_publish_policy, save_settings

        with isolated_hermes_home(stores=True):
            save_settings({"default_publish_policy": "auto"})
            entry = {"slug": "local-app", "local_only": True, "publish_policy": "auto"}
            self.assertEqual(resolve_publish_policy(repo=entry), "ask")
            self.assertEqual(resolve_publish_policy(repo={"local_only": True}), "ask")
            self.assertEqual(resolve_publish_policy(repo=entry, override="ask"), "ask")
            for bad in ("auto", " AUTO ", "always"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    resolve_publish_policy(repo=entry, override=bad)
            self.assertEqual(resolve_publish_policy(repo={"local_only": "yes", "publish_policy": "auto"}), "auto")
            # The `local/` name alone is local-only, exactly as `is_local_only_repo` classifies it (no split-brain).
            self.assertEqual(resolve_publish_policy(repo={"repo": "Local/app", "publish_policy": "auto"}), "ask")
            with self.assertRaises(ValueError):
                resolve_publish_policy(repo={"repo": "local/app"}, override="auto")


class TestLocalRegistration(unittest.TestCase):
    def test_register_named_derived_and_flagged(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home, "app", branch="trunk")
            other = _local_git(home, "My Tool", branch="main")
            third = _local_git(home, "third", branch="dev")
            gh = _NoGh()
            with mock.patch("factonio.repos._run_gh", gh), mock.patch("factonio.repos.inspect_github_repo", gh):
                named = add_repo("local/app", local_path=str(repo))["repo"]
                derived = add_repo(None, local_path=str(other))["repo"]
                flagged = add_repo(local_only=True, local_path=str(third), publish_policy="ask")["repo"]
                again = add_repo("local/app", local_path=str(repo), merge_policy="auto")
            self.assertEqual(gh.calls, [])
            self.assertFalse(again["cloned"])
            self.assertEqual((named["repo"], named["slug"], named["default_branch"]), ("local/app", "local-app", "trunk"))
            self.assertEqual((derived["repo"], derived["slug"]), ("local/My-Tool", "local-my-tool"))
            self.assertEqual((flagged["repo"], flagged["default_branch"]), ("local/third", "dev"))
            stored = _store(home)
            for slug in ("local-app", "local-my-tool", "local-third"):
                entry = stored[slug]
                self.assertIs(entry["local_only"], True)
                self.assertIsNone(entry["url"])
                self.assertEqual(entry["publish_policy"], "ask")
                self.assertNotIn("host", entry)
                self.assertEqual((entry["required_checks"], entry["has_required_checks"]), ([], False))
            self.assertEqual(stored["local-app"]["merge_policy"], "auto")
            self.assertEqual(stored["local-app"]["path"], str(repo.resolve()))

    def test_global_auto_default_never_applies(self):
        from factonio.config.config import save_settings
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            save_settings({"default_publish_policy": "auto"})
            repo = _local_git(home)
            self.assertEqual(add_repo("local/app", local_path=str(repo))["repo"]["publish_policy"], "ask")

    def test_fails_closed_with_zero_writes(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home)
            plain = home / "plain"
            plain.mkdir()
            cases = (
                dict(repo_spec="local/app", local_path=str(repo), publish_policy="auto"),
                dict(repo_spec="local/app", local_path=str(repo), host=GHE),
                dict(repo_spec=None, local_path=str(repo), local_only=True, host="github.com"),
                dict(repo_spec="local/app"),
                dict(repo_spec=None, local_only=True),
                dict(repo_spec="local/app", local_path=str(plain)),
                dict(repo_spec="local/app", local_path=str(home / "missing")),
                dict(repo_spec="acme/app", local_path=str(repo), local_only=True),
                dict(repo_spec=None, local_path=str(repo), local_only="yes"),
                dict(repo_spec=7, local_path=str(repo)),
                dict(repo_spec=None),
                dict(repo_spec="local/..", local_path=str(repo)),
                dict(repo_spec="local/.", local_path=str(repo)),
                dict(repo_spec="local/---", local_path=str(repo)),
                dict(repo_spec="local/..", local_path=str(repo), local_only=True),
                dict(repo_spec="LOCAL/---", local_path=str(repo), local_only=True),
                dict(repo_spec="local/---"),
            )
            gh = _NoGh()
            with mock.patch("factonio.repos._run_gh", gh), mock.patch("factonio.repos.inspect_github_repo", gh):
                for kwargs in cases:
                    with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                        add_repo(**kwargs)
            self.assertEqual(gh.calls, [])
            self.assertEqual(_store(home), {})
            self.assertFalse((plain / ".git").exists())

    def test_update_refuses_auto_before_any_write(self):
        from factonio.repos import add_repo, update_repo

        with isolated_hermes_home(stores=True) as home:
            add_repo("local/app", local_path=str(_local_git(home)))
            before = _store(home)
            for value in ("auto", " AUTO "):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    update_repo("local-app", publish_policy=value)
            for branch in (" main", "main ", "\u00a0main"):
                with self.subTest(branch=branch), self.assertRaisesRegex(ValueError, "whitespace"):
                    update_repo("local-app", default_branch=branch)
            self.assertEqual(_store(home), before)
            _set_repo_field("local-app", local_only=None)
            with self.assertRaises(ValueError):  # the `local/` name alone still forbids auto
                update_repo("local/app", publish_policy="auto", merge_policy="auto")
            self.assertEqual(update_repo("local-app", publish_policy="ask", default_branch="dev")["updated_fields"],
                             ["default_branch", "publish_policy"])

    def test_cli_and_tool(self):
        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home)
            other = _local_git(home, "svc")
            run = _cli()
            with mock.patch("factonio.repos._run_gh", _NoGh()):
                code, out, err = run("add", "--local", "--path", str(repo))
                self.assertEqual(code, 0, err)
                self.assertIn("Registered local/app", out)
                self.assertIn("Forge: local (local-only, no remote)", out)
                code, _, _ = run("add", "local/app", "--path", str(repo), "--publish-policy", "auto")
                self.assertNotEqual(code, 0)
                code, _, _ = run("add", "--local", "--path", str(repo), "--host", GHE)
                self.assertNotEqual(code, 0)
                handler = _tools()["factonio_add_repo"]["handler"]
                res = json.loads(handler({"local_only": True, "local_path": str(other)}))
                self.assertEqual((res["repo"]["repo"], res["repo"]["local_only"]), ("local/svc", True))
                bad = json.loads(handler({"repo": "local/svc", "local_path": str(other), "publish_policy": "auto"}))
                self.assertIn("error", bad)
                null_forge = json.loads(handler({"repo": "grp/sub/app", "forge": None, "clone": False}))
                self.assertIn("omit it to infer the forge", null_forge["error"])
            schema = _tools()["factonio_add_repo"]["schema"]["parameters"]
            self.assertNotIn("repo", schema.get("required", []))
            self.assertEqual(schema["properties"]["local_only"]["type"], "boolean")
            self.assertEqual(schema["properties"]["host"]["type"], "string")

    def test_path_only_refuses_a_malformed_network_origin_instead_of_downgrading(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            bare = home / "mirror.git"
            _git(home, "init", "-q", "--bare", str(bare))
            ok = {"none": None, "fs": str(bare), "gh": "https://github.com/acme/ok"}
            for name, origin in ok.items():
                entry = add_repo(None, local_path=str(_local_git(home, name, origin=origin)), clone=False,
                                 inspect_remote=False)["repo"]
                self.assertEqual((entry["repo"], entry["local_only"]), (f"local/{name}", True))
            before = _store(home)
            run = _cli()
            for i, origin in enumerate(("https://github.com/not-a-repository", "git@github.com:solo",
                                        "https://gitlab.com/acme/app", "https://user:tok@github.com/x")):
                checkout = _local_git(home, f"bad{i}", origin=origin)
                with self.subTest(origin=origin):
                    with self.assertRaisesRegex(ValueError, "network origin"):
                        add_repo(None, local_path=str(checkout), clone=False, inspect_remote=False)
                    code, out, err = run("add", "--path", str(checkout), "--no-clone")
                    self.assertNotEqual(code, 0, out)
                    self.assertNotIn("tok", out + err)
                    self.assertEqual(_store(home), before)
            explicit = add_repo(None, local_only=True, local_path=str(home / "work" / "bad0"))["repo"]
            self.assertEqual(explicit["repo"], "local/bad0")


class TestForgeIdentitySeparation(unittest.TestCase):
    def test_padded_repo_specs_fail_closed_on_every_registration_entrypoint(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home)
            gh, git = _NoGh(), mock.MagicMock(side_effect=AssertionError("unexpected git call"))
            run, handler = _cli(), _tools()["factonio_add_repo"]["handler"]
            specs = ("org/repo\n", "\norg/repo", "https://github.com/org/repo\n", "local/demo\n", " org/repo",
                     "org/repo ", "org/repo\r", "\tlocal/demo")
            with mock.patch("factonio.repos._run_gh", gh), mock.patch("factonio.repos.inspect_github_repo", gh), \
                    mock.patch("factonio.repos._run_git_ro", git):
                for spec in specs:
                    with self.subTest(spec=spec):
                        with self.assertRaises(ValueError):
                            add_repo(spec, local_path=str(repo), clone=False, inspect_remote=False)
                        code, _, _ = run("add", spec, "--path", str(repo), "--no-clone", "--json")
                        self.assertNotEqual(code, 0)
                        res = json.loads(handler({"repo": spec, "local_path": str(repo), "clone": False}))
                        self.assertIn("error", res)
            self.assertEqual((gh.calls, git.call_count, _store(home)), ([], 0, {}))

    def test_remote_local_owner_never_overwrites_or_registers(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home)
            gh = _NoGh()
            with mock.patch("factonio.repos._run_gh", gh), mock.patch("factonio.repos.inspect_github_repo", gh):
                add_repo("local/app", local_path=str(repo))
                before = _store(home)
                for spec, kwargs in (
                    ("https://github.com/local/app", dict(publish_policy="auto")),
                    ("https://github.com/Local/app", {}),
                    (f"https://{GHE}/local/app", {}),
                    (f"git@{GHE}:local/other.git", {}),
                    ("local/app", dict(host=GHE)),
                ):
                    with self.subTest(spec=spec, kwargs=kwargs), self.assertRaises(ValueError):
                        add_repo(spec, local_path=str(repo), clone=False, inspect_remote=False, **kwargs)
            self.assertEqual(gh.calls, [])
            self.assertEqual(_store(home), before)
            self.assertIs(before["local-app"]["local_only"], True)

    def test_registry_identity_separates_local_github_and_ghes(self):
        from factonio.repos.registry import _assert_registry_identity

        repos = {
            "local-app": {"repo": "local/app", "local_only": True},
            "acme-app": {"repo": "acme/app"},
            "acme-svc": {"repo": "acme/svc", "host": GHE},
            "acme-flag": {"repo": "acme/flag", "local_only": True},
        }
        _assert_registry_identity(repos, "local-app", "local/app", None, True)
        _assert_registry_identity(repos, "acme-app", "acme/app", None, False)
        _assert_registry_identity(repos, "acme-svc", "acme/svc", GHE, False)
        _assert_registry_identity(repos, "acme-flag", "acme/flag", None, True)
        for slug, full, host, local, msg in (
            ("local-app", "local/app", None, False, "on local-only; refusing to register it on github.com"),
            ("acme-app", "acme/app", None, True, "on github.com; refusing to register it on local-only"),
            ("acme-svc", "acme/svc", None, True, f"on {GHE}; refusing to register it on local-only"),
            ("acme-flag", "acme/flag", None, False, "on local-only; refusing to register it on github.com"),
        ):
            with self.subTest(slug=slug, local=local), self.assertRaisesRegex(ValueError, msg):
                _assert_registry_identity(repos, slug, full, host, local)


class TestLocalOnlyRemoteOpsFailClosed(unittest.TestCase):
    def test_every_forge_operation_refuses_with_zero_gh_and_push(self):
        from factonio.repos.issues import triage_repo_issues
        from factonio.orchestrator import spawn_verification_pair
        from factonio.repos import (
            add_repo, close_pr, inspect_pr_gate, inspect_stack_gate, merge_pr, publish_pr, restack_pr, restack_stack,
        )

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home)
            with _git_env():
                _git(repo, "checkout", "-q", "-b", "feat/x")
                sha = _commit(repo, {"x.txt": "x\n"}, "feat")
                _git(repo, "checkout", "-q", "trunk")
            add_repo("local/app", local_path=str(repo))
            gh, spy = _NoGh(), _GitSpy()
            with mock.patch("factonio.repos._run_gh", gh), mock.patch("factonio.repos.issues._run_gh", gh), \
                    mock.patch("factonio.repos._run_git", spy):
                gate = inspect_pr_gate("local-app", 1)
                self.assertEqual((gate["ok"], gate["local_only"]), (False, True))
                self.assertIn("local-only", gate["error"])
                self.assertFalse(inspect_stack_gate("local-app", [1, 2])["ok"])
                self.assertFalse(merge_pr("local-app", 1, expected_head_sha=sha)["merged"])
                pub = publish_pr("local-app", "feat/x", expected_head_sha=sha, title="T")
                self.assertEqual((pub["ok"], pub["refused"], pub["pushed"]), (False, True, False))
                self.assertIn("local-only", pub["error"])
                closed = close_pr("local-app", 1)
                self.assertEqual((closed["ok"], closed.get("pr_closed")), (False, False))
                self.assertIn("local-only", closed["error"])
                self.assertFalse(restack_pr("local-app", 1)["ok"])
                stack = restack_stack("local-app", from_branch="feat/x")
                self.assertEqual((stack["ok"], stack["local_only"]), (False, True))
                for spec in ("local-app", "local/unregistered"):
                    with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, "local-only"):
                        triage_repo_issues(spec, record_trail=False)
                unreg = (inspect_pr_gate("local/unreg", 1), close_pr("local/unreg", 1),
                         restack_stack("local/unreg", from_branch="feat"))
                for res in unreg:
                    with self.subTest(res=res):
                        self.assertFalse(res["ok"])
                        self.assertIn("local/unreg", res["error"])
                        self.assertIn("local-only", res["error"])
                with self.assertRaisesRegex(ValueError, "branch \\+ head_sha"):
                    spawn_verification_pair("local-app", "t-local", 3, head_sha=sha)
            self.assertEqual(gh.calls, [])
            self.assertFalse(spy.any("push") or spy.any("fetch"))

    def test_worktree_audit_skips_pr_lookup(self):
        from factonio.repos import add_repo, audit_worktrees

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home)
            add_repo("local/app", local_path=str(repo))
            gh = _NoGh()
            with mock.patch("factonio.repos._run_gh", gh):
                res = audit_worktrees("local-app")
            self.assertEqual(gh.calls, [])
            self.assertIn("local-only", res["repos"][0]["pr_error"])


class TestForgeRouting(unittest.TestCase):
    """Explicit ``forge`` registration, forge-neutral cards and doctor, and exact-HEAD local landing."""

    def test_registration_persists_forge_and_fails_closed_on_ambiguity(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            offline = dict(clone=False, inspect_remote=False)
            gh = add_repo("acme/app", local_path=str(_local_git(home, "gh")), **offline)["repo"]
            local = add_repo("local/app", local_path=str(_local_git(home, "loc")))["repo"]
            nested = add_repo("https://gitlab.internal:8443/grp/sub/app.git", forge="gitlab",
                              local_path=str(_local_git(home, "gl")), **offline)["repo"]
            saas = add_repo("https://gitlab.com/grp/svc", local_path=str(_local_git(home, "gls")), **offline)["repo"]
            self.assertEqual((gh["forge"], local["forge"], saas["forge"], saas.get("host")),
                             ("github", "local", "gitlab", None))
            self.assertEqual({k: nested.get(k) for k in ("repo", "slug", "host", "forge", "url")}, {
                "repo": "grp/sub/app", "slug": "grp-sub-app", "host": "gitlab.internal:8443", "forge": "gitlab",
                "url": "https://gitlab.internal:8443/grp/sub/app"})
            self.assertEqual(_store(home)["grp-sub-app"]["forge"], "gitlab")
            before = _store(home)
            for spec, kw, pattern in (
                ("https://git.example.com/a/b", {}, "cannot infer the forge"),
                ("a/b", {"host": "git.example.com"}, "explicit forge"),
                ("a/b", {"forge": "bitbucket"}, "forge must be one of"),
                ("local/x", {"forge": "gitlab"}, "local forge"),
                ("grp/sub/app", {"forge": "github"}, "repo must be a .* path"),
                ("https://github.com/acme/app", {"forge": "gitlab"}, "contradicts the github host"),
                ("https://gitlab.com/acme/app", {"forge": "github"}, "contradicts the gitlab host"),
                ("git@gitlab.com:grp/sub/app.git", {"forge": "github"}, "contradicts the gitlab host"),
                ("acme/app", {"forge": "gitlab", "host": "github.com"}, "contradicts the github host"),
                ("acme/app", {"forge": "github", "host": "gitlab.com"}, "contradicts the gitlab host"),
            ):
                with self.subTest(spec=spec, kw=kw), self.assertRaisesRegex(ValueError, pattern), \
                        mock.patch("factonio.repos._run_gh", _NoGh()), \
                        mock.patch("factonio.adapters.forges.gitlab.run_glab", side_effect=AssertionError("glab")):
                    add_repo(spec, **kw)  # refused before any clone, forge call, project or registry write
            with mock.patch("factonio.adapters.forges.gitlab.run_glab", return_value=_proc("", 1, "glab: boom")), \
                    self.assertRaisesRegex(ValueError, "cannot register grp/x on gitlab: .*boom"):
                add_repo("https://gitlab.com/grp/x", local_path=str(_local_git(home, "glx")), clone=False)
            self.assertEqual(_store(home), before)

    def test_completion_contract_and_doctor_plan_are_forge_aware(self):
        from factonio.orchestrator.common import completion_contract_for_repo
        from factonio.setup.profile_setup import doctor_forge_plan

        auto = {"repo": "acme/app", "publish_policy": "auto", "ci_contract": "github", "has_required_checks": True}
        self.assertEqual(completion_contract_for_repo(auto), "acme/app")
        for extra in ({"forge": "gitlab"}, {"host": GHE}, {"forge": "local"}, {"host": 7}):
            with self.subTest(extra=extra):
                self.assertEqual(completion_contract_for_repo({**auto, **extra}), "local-only")
        self.assertEqual(doctor_forge_plan(set()), ("github",))
        self.assertEqual(doctor_forge_plan({"local"}), ())
        self.assertEqual(doctor_forge_plan({"gitlab", "local"}), ("gitlab",))
        self.assertEqual(doctor_forge_plan({"local", "gitlab", "github"}), ("github", "gitlab"))

    def test_code_check_diff_uses_the_forge_cli(self):
        from factonio.orchestrator.verify_cards import diff_forge_kwargs

        gl = {"repo": "grp/sub/app", "slug": "grp-sub-app", "forge": "gitlab", "host": "gitlab.internal:8443"}
        self.assertIn("glab mr diff 5 --repo grp/sub/app", diff_forge_kwargs(gl, 5)["diff_command"])
        self.assertIn("GITLAB_HOST=gitlab.internal:8443", diff_forge_kwargs(gl, 5)["diff_command"])
        self.assertEqual(diff_forge_kwargs({"repo": "local/app", "slug": "local-app", "local_only": True}, 5),
                         {"local_only": True, "diff_command": None})

    def test_nested_gitlab_landing_honours_rejected_verify_cards_and_records_forge_errors(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.foundation.ports import ForgeError
        from factonio.repos import add_repo, land_change
        from tests._repo_fixtures import _complete, _trail_rows

        sha = "a" * 40
        gate = {"ok": True, "forge": "gitlab", "repo": "grp/sub/app", "change_id": 3, "head_sha": sha,
                "base_branch": "main", "default_branch": "main", "ready_to_merge": True, "url": None}
        with isolated_hermes_home(stores=True) as home:
            add_repo("https://gitlab.com/grp/sub/app", local_path=str(_local_git(home, "gl")), clone=False,
                     inspect_remote=False)
            with mock.patch("factonio.repos.publish_merge.inspect_forge_gate", return_value=gate) as gates, \
                    mock.patch.object(GitLabForgeAdapter, "land_change", side_effect=ForgeError("network down")) as lands:
                errored = land_change("grp-sub-app", 3, expected_head_sha=sha, fetch=True, check_trunk_drift=False)
                self.assertEqual({k: gates.call_args.kwargs[k] for k in ("fetch", "check_trunk_drift")},
                                 {"fetch": True, "check_trunk_drift": False})
                with connect_closing() as conn:
                    ids = [kb.create_task(conn, title=f"[verify:{kind}] grp/sub/app#3", assignee="factonio",
                                          body="- Pull Request: `grp/sub/app#3`\n", skills=[f"factonio:verify-{kind}"])
                           for kind in ("code", "behavior")]
                _complete(ids[0], "reject", head_sha=sha)
                _complete(ids[1], "pass", head_sha=sha)
                rejected = land_change("grp-sub-app", 3, expected_head_sha=sha)
            self.assertEqual(lands.call_count, 1)  # the rejected Verify card never reaches the adapter
            self.assertEqual({k: errored[k] for k in ("ok", "merged", "refused", "error")},
                             {"ok": False, "merged": False, "refused": False, "error": "land failed: network down"})
            self.assertEqual((rejected["merged"], rejected["refused"]), (False, True))
            self.assertIn(f"Verify card {ids[0]} is done with verdict reject", rejected["error"])
            rows = _trail_rows("land_change")
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["evidence"]["change_id"] for r in rows}, {3})

    def test_gitlab_gate_applies_the_overlap_rebase_policy(self):
        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.foundation.ports import ChangeState
        from factonio.repos import add_repo, get_repo
        from factonio.repos.pr_gate import inspect_forge_gate

        live = ChangeState(forge="gitlab", change_id=3, state="open", head_sha="a" * 40, head_branch="f",
                           base_branch="main", mergeable=True, approved=True)
        drift = {"ok": True, "policy": "overlap_rebase_required", "rebase_required": True, "overlapping_files": ["a.py"],
                 "generated_attr_checked": True}
        with isolated_hermes_home(stores=True) as home:
            add_repo("https://gitlab.com/grp/sub/app", local_path=str(_local_git(home, "gl")), clone=False,
                     inspect_remote=False)
            outcomes = {}
            for policy in ("strict", "conflicts_only"):
                _set_repo_field("grp-sub-app", overlap_rebase_policy=policy)
                with mock.patch.object(GitLabForgeAdapter, "inspect_change", return_value=live), \
                        mock.patch("factonio.repos.pr_gate._local_gates", return_value=(dict(drift), None, None)):
                    gate = inspect_forge_gate("grp-sub-app", get_repo("grp-sub-app"), 3, verified_head_sha=None,
                                              check_trunk_drift=True, fetch=False, remote="origin", merge_pinned=False)
                outcomes[policy] = (gate["ready_to_merge"], gate["trunk_drift"]["overlap_waived"])
            self.assertEqual(outcomes, {"strict": (False, False), "conflicts_only": (True, True)})

    def test_gitlab_fork_mr_head_is_fetched_through_the_forge_refspec_and_lands_pinned(self):
        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.orchestrator.mechanical_verify import fetch_pr_commit
        from factonio.foundation.ports import ChangeState, LandResult
        from factonio.repos import add_repo, get_repo, inspect_change_gate, land_change
        from factonio.repos.forge import change_head_refspec

        with isolated_hermes_home(stores=True) as home:
            remote, checkout = home / "remote.git", home / "work" / "gl"
            seed = _local_git(home, "seed", branch="main")
            _git(home, "init", "--bare", "-q", str(remote))
            _git(seed, "push", "-q", str(remote), "main")
            _git(home, "clone", "--no-local", "-q", str(remote), str(checkout))
            with _git_env():
                sha = _commit(seed, {"fork.txt": "fork\n"}, "MR head")
            _git(seed, "push", "-q", str(remote), f"{sha}:refs/merge-requests/7/head")  # no source branch on remote

            def head_available(drop: bool = False) -> bool:
                if drop:  # forget the fetched MR head again, so the next path must fetch it itself
                    _git(checkout, "update-ref", "-d", "refs/factonio/change/7/head")
                    _git(checkout, "reflog", "expire", "--expire=now", "--all")
                    _git(checkout, "gc", "-q", "--prune=now")
                return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=checkout).returncode == 0

            add_repo("https://gitlab.com/grp/sub/app", local_path=str(checkout), clone=False, inspect_remote=False)
            entry = get_repo("grp-sub-app")
            self.assertEqual(change_head_refspec(entry, 7), "+refs/merge-requests/7/head:refs/factonio/change/7/head")
            live = ChangeState(forge="gitlab", change_id=7, state="open", head_sha=sha, head_branch="fork-feature",
                               base_branch="main", mergeable=True, approved=True)
            landed = LandResult(ok=True, change_id=7, method="squash", merged=True, landed_sha="c" * 40)
            fetched = []
            with mock.patch.object(GitLabForgeAdapter, "inspect_change", return_value=live), \
                    mock.patch.object(GitLabForgeAdapter, "land_change", return_value=landed) as lands:
                self.assertFalse(head_available())
                gate = inspect_change_gate("grp-sub-app", 7, fetch=True, verified_head_sha=sha, record_trail=False)
                fetched.append(head_available())
                self.assertFalse(head_available(drop=True))
                out = land_change("grp-sub-app", 7, expected_head_sha=sha, fetch=True, record_trail=False)
            fetched.append(head_available())
            self.assertFalse(head_available(drop=True))
            fetch_pr_commit(str(checkout), change_head_refspec(entry, 7), sha, "main")  # Mechanical Verification
            fetched.append(head_available())
            self.assertEqual(fetched, [True, True, True])
            self.assertTrue(gate["ready_to_merge"], gate["blockers"])
            self.assertEqual((out["merged"], out["refused"], lands.call_count), (True, False, 1), out)
            self.assertEqual(lands.call_args.args[0].expected_head_sha, sha)

    def test_patch_id_fetches_fork_mr_head_when_its_source_branch_collides_with_a_target_branch(self):
        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.foundation.ports import ChangeState
        from factonio.repos import add_repo, inspect_pr_patch_id

        with isolated_hermes_home(stores=True) as home:
            remote, checkout = home / "remote.git", home / "work" / "gl"
            seed = _local_git(home, "seed", branch="main")
            _git(home, "init", "--bare", "-q", str(remote))
            _git(seed, "push", "-q", str(remote), "main")
            _git(home, "clone", "--no-local", "-q", str(remote), str(checkout))
            with _git_env():
                sha = _commit(seed, {"fork.txt": "fork\n"}, "MR head")
            _git(seed, "push", "-q", str(remote), f"{sha}:refs/merge-requests/7/head")
            add_repo("https://gitlab.com/grp/sub/app", local_path=str(checkout), clone=False, inspect_remote=False)
            live = ChangeState(forge="gitlab", change_id=7, state="open", head_sha=sha, head_branch="main",
                               base_branch="main", mergeable=True, approved=True)
            with mock.patch.object(GitLabForgeAdapter, "inspect_change", return_value=live):
                out = inspect_pr_patch_id("grp-sub-app", 7, fetch=True)
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["head_sha"], sha)
            self.assertTrue(out["patch_id"])

    def _gitlab_publish_fixture(self, home: Path) -> tuple[Path, Path, str]:
        from factonio.repos import add_repo

        remote = home / "remote.git"
        _git(home, "init", "--bare", "-q", "-b", "main", str(remote))
        checkout = _local_git(home, "gl", branch="main", origin="https://gitlab.com/grp/sub/app.git")
        _git(checkout, "remote", "add", "pushme", str(remote))
        with _git_env():
            _git(checkout, "checkout", "-q", "-b", "feat/x")
            sha = _commit(checkout, {"x.txt": "x\n"}, "feat")
            _git(checkout, "checkout", "-q", "main")
        add_repo("https://gitlab.com/grp/sub/app", local_path=str(checkout), clone=False, inspect_remote=False,
                 default_branch="main")
        seed_local_verification("grp/sub/app", "feat/x", sha, "main")
        return checkout, remote, sha

    def test_gitlab_publish_reports_a_created_mr_whose_readback_failed(self):
        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.foundation.ports import ChangeCreatedError
        from factonio.repos import publish_pr
        from tests._repo_fixtures import _trail_rows

        url = "https://gitlab.com/grp/sub/app/-/merge_requests/4"
        with isolated_hermes_home(stores=True) as home:
            _checkout, remote, sha = self._gitlab_publish_fixture(home)
            failure = ChangeCreatedError("glab mr create succeeded, but glab api failed: 503", url=url)
            with mock.patch.object(GitLabForgeAdapter, "create_change", side_effect=failure) as create:
                pub = publish_pr("grp-sub-app", "feat/x", expected_head_sha=sha, title="T", body="B\n",
                                 remote="pushme")
            create.assert_called_once()
            self.assertEqual({k: pub[k] for k in ("ok", "pushed", "created", "published", "refused", "url")},
                             {"ok": False, "pushed": True, "created": True, "published": False, "refused": False,
                              "url": url})
            self.assertEqual(pub["error"], f"change created, but its readback failed: {failure}")
            self.assertEqual(_git(remote, "rev-parse", "refs/heads/feat/x").strip(), sha)
            (row,) = _trail_rows("publish_change")
            self.assertEqual(row["result"], "error")
            self.assertEqual(row["evidence"]["gate"],
                             {"check": "readback_failed", "pushed": True, "created": True, "published": False})

    def test_malformed_stored_forge_refuses_publish_before_any_push(self):
        from factonio.repos import publish_pr
        from tests._repo_fixtures import _set_repo_field, _trail_rows

        with isolated_hermes_home(stores=True) as home:
            _checkout, remote, sha = self._gitlab_publish_fixture(home)
            _set_repo_field("grp-sub-app", forge="bitbucket")
            with mock.patch("factonio.repos.publish_change._publish_push") as push:
                pub = publish_pr("grp-sub-app", "feat/x", expected_head_sha=sha, title="T", remote="pushme")
            push.assert_not_called()
            self.assertEqual((pub["ok"], pub["refused"], pub["pushed"], pub["check"]),
                             (False, True, False, "invalid_input"))
            self.assertIn("forge must be one of", pub["error"])
            self.assertEqual(_git(remote, "for-each-ref").strip(), "")
            (row,) = _trail_rows("publish_change")
            self.assertEqual(row["result"], "refused")

    def test_gate_fetch_falls_back_to_the_mr_head_ref_when_the_head_branch_fetch_times_out(self):
        from factonio.config.config import get_repo
        from factonio.repos import add_repo, pr_gate
        from factonio.repos.git_ops import verify_commit

        with isolated_hermes_home(stores=True) as home:
            remote, checkout = home / "remote.git", home / "work" / "gl"
            seed = _local_git(home, "seed", branch="main")
            _git(home, "init", "--bare", "-q", str(remote))
            _git(seed, "push", "-q", str(remote), "main")
            _git(home, "clone", "--no-local", "-q", str(remote), str(checkout))
            with _git_env():
                sha = _commit(seed, {"fork.txt": "fork\n"}, "MR head")
            _git(seed, "push", "-q", str(remote), f"{sha}:refs/merge-requests/7/head")
            add_repo("https://gitlab.com/grp/sub/app", local_path=str(checkout), clone=False, inspect_remote=False)
            self.assertFalse(verify_commit(checkout, sha))
            timeout = subprocess.TimeoutExpired(["git", "fetch"], 1)
            with mock.patch.object(pr_gate, "fetch_head_branch_quietly", side_effect=timeout) as branch_fetch:
                pr_gate._fetch_gate_refs(checkout, head_sha=sha, head_branch="feat/slow", base_branch="main",
                                         entry=get_repo("grp-sub-app"), change_id=7, remote="origin")
            branch_fetch.assert_called_once()
            self.assertTrue(verify_commit(checkout, sha))

    def test_local_landing_fails_closed_when_its_trail_row_cannot_be_recorded(self):
        import sqlite3
        from contextlib import closing

        from factonio import trail
        from factonio.repos import add_repo, land_change

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home, branch="main")
            with _git_env():
                _git(repo, "checkout", "-q", "-b", "feat/x")
                sha = _commit(repo, {"x.txt": "x\n"}, "feat")
                _git(repo, "checkout", "-q", "main")
            add_repo("local/app", local_path=str(repo))
            seed_local_verification("local/app", "feat/x", sha, "main")
            main = _git(repo, "rev-parse", "main").strip()
            self.assertTrue(trail.trail_writable())
            with closing(sqlite3.connect(trail.trail_db_path())) as holder:
                holder.execute("BEGIN IMMEDIATE")  # another writer holds trail.db's write lock
                self.assertFalse(trail.trail_writable())
                with _git_env():
                    locked = land_change("local-app", "feat/x", expected_head_sha=sha, delete_branch=False)
                holder.rollback()
            self.assertEqual((locked["ok"], locked["merged"], locked["refused"], locked["trail_recorded"]),
                             (False, False, True, False), locked)
            self.assertIn("trail.db is not writable", locked["error"])
            self.assertEqual(_git(repo, "rev-parse", "main").strip(), main)  # refused before any Git update
            with _git_env(), mock.patch("factonio.repos.publish_merge.record_gate_row", return_value=None):
                landed = land_change("local-app", "feat/x", expected_head_sha=sha, delete_branch=False)
            self.assertEqual((landed["ok"], landed["merged"], landed["trail_recorded"]), (False, True, False), landed)
            self.assertEqual(landed["error"], "local git update succeeded, but its land_change trail row could not "
                                              "be recorded: settlement is pending; do not land it again")
            self.assertEqual(_git(repo, "rev-parse", "main").strip(), landed["landed_sha"])
            self.assertNotEqual(landed["landed_sha"], main)

    def test_local_forge_lands_the_exact_verified_head_and_keeps_provenance(self):
        from factonio.repos import add_repo, land_change
        from tests._repo_fixtures import _trail_rows

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home, branch="main")
            with _git_env():
                _git(repo, "checkout", "-q", "-b", "feat/x")
                sha = _commit(repo, {"x.txt": "x\n"}, "feat")
                _git(repo, "checkout", "-q", "main")
            add_repo("local/app", local_path=str(repo))
            gh = _NoGh()
            with mock.patch("factonio.repos._run_gh", gh):
                drift = land_change("local-app", "feat/x", expected_head_sha="b" * 40)
                unverified = land_change("local-app", "feat/x", expected_head_sha=sha)
                seed_local_verification("local/app", "feat/x", sha, "main")
                with _git_env():
                    landed = land_change("local-app", "feat/x", expected_head_sha=sha, delete_branch=False,
                                         workstream="t-pub")
            self.assertEqual((drift["merged"], drift["refused"]), (False, True))
            self.assertIn("HEAD mismatch", drift["error"])
            self.assertIn("Not locally verified", unverified["error"])
            self.assertTrue(landed["merged"], landed)
            main = _git(repo, "rev-parse", "refs/heads/main").strip()
            self.assertEqual(landed["landed_sha"], main)
            self.assertEqual(_git(repo, "show", "main:x.txt").strip(), "x")
            self.assertEqual(_git(repo, "rev-parse", "refs/heads/feat/x").strip(), sha)  # kept branch
            self.assertEqual(gh.calls, [])
            rows = _trail_rows("land_change")
            self.assertEqual([r["result"] for r in rows], ["merged", "refused", "refused"])
            ev = rows[0]["evidence"]
            self.assertEqual({k: ev[k] for k in ("change_id", "head_sha", "base_branch", "landed_sha", "method",
                                                 "delete_branch", "merged", "url")},
                             {"change_id": "feat/x", "head_sha": sha, "base_branch": "main", "landed_sha": main,
                              "method": "squash", "delete_branch": False, "merged": True, "url": None})

    def test_landed_local_branches_project_into_workstream_settlement_whether_kept_or_deleted(self):
        from factonio.repos import add_repo, land_change
        from factonio.trail import merged_prs_from_trail

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home, branch="main")
            shas = {}
            with _git_env():
                for branch, name in (("feat/kept", "k.txt"), ("feat/gone", "g.txt")):
                    _git(repo, "checkout", "-q", "-b", branch, "main")
                    shas[branch] = _commit(repo, {name: "x\n"}, branch)
                _git(repo, "checkout", "-q", "main")
            add_repo("local/app", local_path=str(repo))
            for branch, delete in (("feat/kept", False), ("feat/gone", True)):
                seed_local_verification("local/app", branch, shas[branch], "main")
                with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()):
                    out = land_change("local-app", branch, expected_head_sha=shas[branch], delete_branch=delete,
                                      workstream="t-pub")
                self.assertTrue(out["merged"], out)
            land_change("local-app", "feat/kept", expected_head_sha="b" * 40, workstream="t-pub")  # refused row
            self.assertEqual(merged_prs_from_trail(["t-pub", "other"]), {
                "t-pub": [{"repo": "local/app", "number": None, "change_id": b, "head_sha": shas[b],
                           "base_branch": "main", "ts": ANY} for b in ("feat/gone", "feat/kept")],
                "other": [],
            })


class TestLocalLandingWorkstreamAndFastForward(unittest.TestCase):
    """A local landing without ``workstream`` binds the one verified Workstream (else refuses before Git), and a
    local branch lands ``fast-forward`` (ff-only) while remote forges keep refusing it."""

    def _fixture(self, home: Path, branches: tuple[str, ...] = ("feat/x",)) -> tuple[Path, dict[str, str]]:
        from factonio.repos import add_repo

        repo, shas = _local_git(home, branch="main"), {}
        with _git_env():
            for branch in branches:
                _git(repo, "checkout", "-q", "-b", branch, "main")
                shas[branch] = _commit(repo, {f"{branch.replace('/', '_')}.txt": "x\n"}, branch)
            _git(repo, "checkout", "-q", "main")
        add_repo("local/app", local_path=str(repo))
        return repo, shas

    def _land(self, branch: str, sha: str, **kw: Any) -> dict[str, Any]:
        from factonio.repos import land_change

        with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()):
            return land_change("local-app", branch, expected_head_sha=sha, delete_branch=False, **kw)

    def _main(self, repo: Path) -> str:
        return _git(repo, "rev-parse", "main").strip()

    def test_omitted_workstream_binds_the_single_verified_workstream_and_settles_it(self):
        from factonio.trail import merged_prs_from_trail
        from tests._repo_fixtures import _trail_rows

        with isolated_hermes_home(stores=True) as home:
            _repo, shas = self._fixture(home)
            seed_local_verification("local/app", "feat/x", shas["feat/x"], "main", workstream="ws-a")
            seed_local_verification("local/app", "feat/x", shas["feat/x"], "main", verdict="reject", workstream="ws-b")
            seed_local_verification("local/app", "feat/other", "c" * 40, "main", workstream="ws-c")
            out = self._land("feat/x", shas["feat/x"])
            self.assertEqual((out["ok"], out["merged"], out["workstream"]), (True, True, "ws-a"), out)
            (row,) = _trail_rows("land_change")
            self.assertEqual(row["workstream"], "ws-a")
            self.assertEqual(merged_prs_from_trail(["ws-a"])["ws-a"], [
                {"repo": "local/app", "number": None, "change_id": "feat/x", "head_sha": shas["feat/x"],
                 "base_branch": "main", "ts": ANY}])

    def test_omitted_workstream_refuses_before_git_when_ambiguous_or_split_across_workstreams(self):
        from hermes_cli.kanban_db_connect import connect_closing

        with isolated_hermes_home(stores=True) as home:
            repo, shas = self._fixture(home, ("feat/x", "feat/y", "feat/z"))
            main = self._main(repo)
            for ws in ("ws-a", "ws-b"):
                seed_local_verification("local/app", "feat/x", shas["feat/x"], "main", workstream=ws)
            ambiguous = self._land("feat/x", shas["feat/x"])
            self.assertEqual((ambiguous["merged"], ambiguous["refused"]), (False, True), ambiguous)
            self.assertIn("verified in several workstreams (ws-a, ws-b); pass workstream explicitly",
                          ambiguous["error"])
            # Code Check passed in ws-a, Behavior Check in ws-b: no single delivery unit verified it.
            _code, behavior = seed_local_verification("local/app", "feat/y", shas["feat/y"], "main", workstream="ws-a")
            with connect_closing() as conn:
                conn.execute("UPDATE tasks SET tenant = 'ws-b' WHERE id = ?", (behavior,))
            split = self._land("feat/y", shas["feat/y"])
            self.assertEqual((split["merged"], split["refused"]), (False, True), split)
            self.assertIn("not verified within any single workstream; pass workstream explicitly", split["error"])
            seed_local_verification("local/app", "feat/z", shas["feat/z"], "main", verdict="reject", workstream="ws-a")
            unverified = self._land("feat/z", shas["feat/z"])
            self.assertEqual((unverified["merged"], unverified["refused"]), (False, True), unverified)
            self.assertIn("Not locally verified", unverified["error"])
            self.assertEqual(self._main(repo), main)
            explicit = self._land("feat/x", shas["feat/x"], workstream="ws-b")
            self.assertEqual((explicit["merged"], explicit["workstream"]), (True, "ws-b"), explicit)

    def test_fast_forward_lands_linear_history_and_refuses_divergence_before_moving_the_base(self):
        from tests._repo_fixtures import _trail_rows

        with isolated_hermes_home(stores=True) as home:
            repo, shas = self._fixture(home, ("feat/x", "feat/y"))
            for branch in ("feat/x", "feat/y"):
                seed_local_verification("local/app", branch, shas[branch], "main", workstream="ws-a")
            out = self._land("feat/x", shas["feat/x"], method=" Fast-Forward ")
            self.assertEqual((out["ok"], out["merged"], out["method"]), (True, True, "fast-forward"), out)
            self.assertEqual((self._main(repo), out["landed_sha"]), (shas["feat/x"], shas["feat/x"]))
            diverged = self._land("feat/y", shas["feat/y"], method="fast-forward")  # main moved past feat/y's base
            self.assertEqual((diverged["ok"], diverged["merged"]), (False, False), diverged)
            self.assertIn("is not a fast-forward of 'main'", diverged["error"])
            self.assertEqual(self._main(repo), shas["feat/x"])
            self.assertEqual([r["evidence"]["method"] for r in _trail_rows("land_change")],
                             ["fast-forward", "fast-forward"])

    def test_remote_forges_refuse_fast_forward_before_any_forge_call(self):
        from factonio.entrypoints.agent_tools import escalation_key
        from factonio.repos import add_repo, land_change

        with isolated_hermes_home(stores=True) as home:
            _repo, shas = self._fixture(home)
            for spec in ("acme/sample", "https://gitlab.com/grp/app"):
                path = home / "dev" / spec.rsplit("/", 1)[-1]
                path.mkdir(parents=True)
                add_repo(spec, local_path=str(path), clone=False, inspect_remote=False)
            gh = _NoGh()
            with mock.patch("factonio.repos._run_gh", gh), \
                    mock.patch("factonio.repos.publish_merge.inspect_forge_gate") as gate:
                for slug in ("acme-sample", "grp-app"):
                    with self.subTest(slug=slug):
                        res = land_change(slug, 7, expected_head_sha="a" * 40, method="fast-forward")
                        self.assertEqual((res["ok"], res["merged"], res["refused"]), (False, False, True), res)
                        self.assertIn("got 'fast-forward'", res["error"])
                        args = {"repo": slug, "change_id": 7, "expected_head_sha": "a" * 40, "method": "fast-forward"}
                        self.assertIsNone(escalation_key("factonio_land_change", args))
            gate.assert_not_called()
            self.assertEqual(gh.calls, [])
            local = {"repo": "local-app", "change_id": "feat/x", "expected_head_sha": shas["feat/x"],
                     "method": "fast-forward"}
            self.assertEqual(escalation_key("factonio_land_change", local)[4], "fast-forward")

    def test_cli_and_http_land_a_local_branch_with_omitted_workstream_and_fast_forward(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio.trail import merged_prs_from_trail

        with isolated_hermes_home(stores=True) as home:
            repo, shas = self._fixture(home, ("feat/x", "feat/y", "feat/z"))
            for branch in shas:
                for ws in ("ws-a", "ws-b") if branch == "feat/z" else ("ws-a",):
                    seed_local_verification("local/app", branch, shas[branch], "main", workstream=ws)
            with _git_env(), mock.patch("factonio.repos._run_gh", _NoGh()):
                code, out, _ = _cli()("land-change", "local-app", "feat/x", "--expected-head-sha", shas["feat/x"],
                                      "--method", "fast-forward", "--keep-branch", "--json")
                post = TestClient(FastAPI(routes=plugin_api.router.routes)).post
                body = {"confirmed": True, "repo": "local-app", "expected_head_sha": shas["feat/z"],
                        "change_id": "feat/z", "delete_branch": False}
                ambiguous = post("/land-change", json=body)
                landed = post("/land-change", json={**body, "change_id": "feat/y", "method": "merge",
                                                     "expected_head_sha": shas["feat/y"]})
            self.assertEqual(code, 0, out)
            self.assertEqual({k: json.loads(out)[k] for k in ("merged", "method", "workstream")},
                             {"merged": True, "method": "fast-forward", "workstream": "ws-a"})
            self.assertEqual(ambiguous.status_code, 409, ambiguous.text)
            self.assertIn("pass workstream explicitly", ambiguous.json()["detail"]["error"])
            self.assertEqual(landed.status_code, 200, landed.text)
            self.assertEqual(landed.json()["workstream"], "ws-a")
            self.assertEqual(_git(repo, "merge-base", shas["feat/y"], "main").strip(), shas["feat/y"])
            self.assertEqual(sorted(e["change_id"] for e in merged_prs_from_trail(["ws-a"])["ws-a"]),
                             ["feat/x", "feat/y"])


class TestOfflineLocalFlow(unittest.TestCase):
    def test_build_mechanical_verify_and_verify_run_without_gh_or_network(self):
        from factonio.foundation import git_cli
        from factonio.orchestrator import run_mechanical_verify, spawn_build_card, spawn_verification_pair
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home)
            add_repo("local/app", local_path=str(repo))
            argvs: list[list[str]] = []

            def runner(argv: list[str], **kw: Any) -> Any:
                argvs.append(list(argv))
                if argv[0] == "gh":
                    raise AssertionError(f"gh called offline: {argv}")
                return subprocess.run(argv, **kw)

            with git_cli.use_runner(runner), mock.patch("factonio.repos._run_gh", _NoGh()):
                build = spawn_build_card("local-app", "t-off", "Unit 1", "Add x.txt")
                self.assertEqual((build["publish_policy"], build["completion_contract"]), ("ask", "local-only"))
                body = _get_task(build["task_id"]).body
                self.assertIn("Do NOT run `git push`", body)
                self.assertNotIn("github.com", body)
                with _git_env():
                    _git(repo, "checkout", "-q", "-b", "feat/x")
                    sha = _commit(repo, {"x.txt": "x\n"}, "feat")
                    _git(repo, "checkout", "-q", "trunk")
                gate = run_mechanical_verify("local-app", "t-off", branch="feat/x", head_sha=sha)
                self.assertTrue(gate["ok"], gate)
                self.assertEqual(gate["receipt"]["ci_gate"]["status"], "skipped")
                res = spawn_verification_pair("local-app", "t-off", branch="feat/x", head_sha=sha)
            self.assertEqual((res["target_mode"], res["base_branch"], res["head_sha"]), ("local", "trunk", sha))
            diff = _get_task(res["verify_code_task_id"]).body
            self.assertIn(f"diff refs/heads/trunk...{sha}", diff)
            self.assertIn("local-only repository (no remote)", diff)
            self.assertNotIn("fetch origin", diff)
            self.assertNotIn("origin/trunk", diff)
            self.assertNotIn("github.com", diff)
            self.assertFalse([a for a in argvs if a[0] == "gh" or "push" in a or "fetch" in a])


class _RecordingGh:
    """`gh` seam returning canned JSON and recording ``(argv, kwargs)``."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), dict(kw)))
        for key, value in self.responses.items():
            if key in " ".join(args):
                return _proc(json.dumps(value)) if not isinstance(value, subprocess.CompletedProcess) else value
        return _proc("{}")


class TestGhesRegistration(unittest.TestCase):
    def test_url_registration_persists_host_and_routes_gh(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home, "app", origin=f"git@{GHE}:acme/app.git")
            gh = _RecordingGh({"repo view": {"defaultBranchRef": {"name": "trunk"}, "url": f"https://{GHE}/acme/app"}})
            with mock.patch("factonio.repos._run_gh", gh):
                entry = add_repo(f"https://{GHE}/acme/app.git", local_path=str(repo), forge="github")["repo"]
            self.assertEqual((entry["repo"], entry["host"], entry["url"]), ("acme/app", GHE, f"https://{GHE}/acme/app"))
            self.assertEqual(entry["default_branch"], "trunk")
            self.assertEqual(_store(home)["acme-app"]["host"], GHE)
            self.assertTrue(gh.calls)
            for argv, kw in gh.calls:
                self.assertEqual(kw.get("host"), GHE, argv)
            view = next(argv for argv, _ in gh.calls if argv[:2] == ["repo", "view"])
            self.assertEqual(view[2], f"{GHE}/acme/app")
            apis = [argv for argv, _ in gh.calls if argv[0] == "api"]
            self.assertEqual(len(apis), 2)
            for argv in apis:
                self.assertEqual(argv[1:3], ["--hostname", GHE])

    def test_explicit_host_offline_and_clone(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            entry = add_repo("acme/app", host=GHE, forge="github", local_path=str(_local_git(home, "app", origin=f"https://{GHE}/acme/app")),
                             clone=False, inspect_remote=False)["repo"]
            self.assertEqual((entry["host"], entry["url"]), (GHE, f"https://{GHE}/acme/app"))
            gh = _RecordingGh()

            def clone(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                gh(args, **kw)
                Path(args[3], ".git").mkdir(parents=True)
                return _proc()

            with mock.patch("factonio.repos._run_gh", clone):
                res = add_repo(f"ssh://git@{GHE}/acme/svc", forge="github", local_path=str(home / "clones" / "svc"),
                               inspect_remote=False)
            self.assertTrue(res["cloned"])
            self.assertEqual(gh.calls[0], (["repo", "clone", f"{GHE}/acme/svc", str(home / "clones" / "svc")],
                                           {"timeout": 120, "host": GHE}))

    def test_explicit_github_registration_accepts_a_ghes_host_port(self):
        from factonio.repos import add_repo

        ghe = "ghe.internal:8443"
        for form, spec, kw in (("url", f"https://{ghe}/acme/app", {}), ("host", "acme/app", {"host": ghe})):
            with self.subTest(form=form), isolated_hermes_home(stores=True) as home:
                repo = _local_git(home, "app", origin=f"https://{ghe}/acme/app.git")
                entry = add_repo(spec, forge="github", local_path=str(repo), clone=False, inspect_remote=False, **kw)
                stored = _store(home)["acme-app"]
                self.assertEqual({k: stored.get(k) for k in ("repo", "host", "forge", "url")},
                                 {"repo": "acme/app", "host": ghe, "forge": "github", "url": f"https://{ghe}/acme/app"})
                self.assertEqual(entry["repo"]["host"], ghe)
        with isolated_hermes_home(stores=True), self.assertRaisesRegex(ValueError, "repo must be a .* path"):
            add_repo(f"https://{ghe}/grp/sub/app", forge="github", clone=False, inspect_remote=False)

    def test_github_com_is_unchanged(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home, "app", origin="https://github.com/acme/app.git")
            gh = _RecordingGh()
            with mock.patch("factonio.repos._run_gh", gh):
                entry = add_repo("https://github.com/acme/app", local_path=str(repo), host="github.com")["repo"]
            self.assertNotIn("host", entry)
            self.assertNotIn("host", _store(home)["acme-app"])
            self.assertEqual(entry["url"], "https://github.com/acme/app")
            for argv, kw in gh.calls:
                self.assertNotIn("host", kw)
                self.assertNotIn("--hostname", argv)
            self.assertIn(["repo", "view", "acme/app", "--json", "defaultBranchRef,url,isPrivate"],
                          [argv for argv, _ in gh.calls])

    def test_fails_closed_on_conflicts_and_foreign_origins(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            gh_origin = _local_git(home, "gh", origin="https://github.com/acme/app.git")
            ghe_origin = _local_git(home, "ghe", origin=f"https://{GHE}/acme/app.git")
            lookalike = _local_git(home, "evil", origin="https://github.com.evil/acme/app.git")
            gitlab = _local_git(home, "gl", origin=f"https://{GHE}.evil/acme/app.git")
            cases = (
                dict(repo_spec=f"https://{GHE}/acme/app", host="other.example.com", local_path=str(ghe_origin)),
                dict(repo_spec="acme/app", host="bad host", local_path=str(ghe_origin)),
                dict(repo_spec="acme/app", host=GHE, forge="github", local_path=str(gh_origin)),
                dict(repo_spec="acme/app", host=GHE, forge="github", local_path=str(gitlab)),
                dict(repo_spec="acme/app", local_path=str(lookalike)),
            )
            with mock.patch("factonio.repos._run_gh", _NoGh()):
                for kwargs in cases:
                    with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                        add_repo(**kwargs, clone=False, inspect_remote=False)
                self.assertEqual(_store(home), {})
                add_repo("acme/app", local_path=str(gh_origin), clone=False, inspect_remote=False)
                with self.assertRaisesRegex(ValueError, "on github.com; refusing to register it on " + GHE):
                    add_repo("acme/app", host=GHE, forge="github", local_path=str(ghe_origin), clone=False, inspect_remote=False)
            self.assertNotIn("host", _store(home)["acme-app"])

    def test_default_host_refuses_foreign_network_origins(self):
        from factonio.repos import add_repo

        foreign = ("https://github.com.evil/acme/app.git", "https://gitlab.com/acme/app.git",
                   f"git@{GHE}:acme/app.git", "git@github.com.evil:acme/app.git", "github.com.evil:acme/app.git",
                   "ssh://git@gitlab.com/acme/app", "ssh://github.com/acme/app", "https://github.com/acme",
                   "https://github.com/../app.git", "https://github.com/-acme/app.git", "https://github.com/acme/app?x")
        with isolated_hermes_home(stores=True) as home:
            good = _local_git(home, "good", origin="https://github.com/acme/app.git")
            mirror = _local_git(home, "mirror", origin=str(home / "bare.git"))
            bad = [_local_git(home, f"bad{i}", origin=url) for i, url in enumerate(foreign)]
            with mock.patch("factonio.repos._run_gh", _NoGh()):
                for repo in bad:
                    with self.subTest(fresh=repo.name), self.assertRaisesRegex(ValueError, "not a repository on github"):
                        add_repo("acme/app", local_path=str(repo), clone=False, inspect_remote=False)
                self.assertEqual(_store(home), {})
                add_repo("acme/app", local_path=str(good), clone=False, inspect_remote=False)
                before = _store(home)
                for repo in bad:
                    with self.subTest(again=repo.name), self.assertRaisesRegex(ValueError, "not a repository on github"):
                        add_repo("acme/app", local_path=str(repo), clone=False, inspect_remote=False)
                self.assertEqual(_store(home), before)
                entry = add_repo("acme/mirror", local_path=str(mirror), clone=False, inspect_remote=False)["repo"]
                code, _, _ = _cli()("add", "acme/app", "--path", str(bad[0]), "--no-clone", "--json")
            self.assertEqual(entry["path"], str(mirror.resolve()))  # filesystem-path origins stay adoptable
            self.assertNotEqual(code, 0)
            self.assertEqual(_store(home)["acme-app"]["path"], str(good.resolve()))

    def test_default_host_accepts_userinfo_and_git_origins(self):
        from factonio.repos import add_repo
        from factonio.repos.registry import _parse_github_origin

        ok = ("https://alice@github.com/acme/app.git", "https://alice:tok@GitHub.com/acme/app.git",
              "git://github.com/acme/app.git", "ssh://alice@github.com:22/acme/app", "github.com:acme/app.git")
        with isolated_hermes_home(stores=True) as home:
            repos = [_local_git(home, f"ok{i}", origin=url) for i, url in enumerate(ok)]
            with mock.patch("factonio.repos._run_gh", _NoGh()):
                for i, repo in enumerate(repos):
                    with self.subTest(origin=ok[i]):
                        entry = add_repo("acme/app", local_path=str(repo), clone=False, inspect_remote=False)["repo"]
                        self.assertEqual(entry["path"], str(repo.resolve()))
        self.assertEqual(_parse_github_origin("https://u:p@ghe.example.com/acme/app.git", host=GHE), "acme/app")
        for url, host in (("https://\u212a.example.com/acme/app.git", "k.example.com"),
                          ("git://u@github.com/acme/app", None), ("https://github.com/acme/app?x=1", None),
                          ("https://git hub.com/acme/app", None), ("https://github.com:x/acme/app", None),
                          ("https://github.com/acme/app\x00", None)):
            with self.subTest(url=url):
                self.assertIsNone(_parse_github_origin(url, host=host))

    def test_refusals_never_echo_origin_credentials(self):
        from factonio.repos import add_repo

        secret = "SENTINEL_CRED"
        cases = ((f"https://user:{secret}@gitlab.com/acme/app.git", None),
                 (f"https://user:{secret}@github.com/acme/other.git", None),
                 (f"https://user:{secret}@github.com.evil/acme/app.git", None),
                 (f"https://user:{secret}@{GHE}/acme/other.git", GHE),
                 (f"https://user:{secret}@other.example.com/acme/app.git", GHE))
        with isolated_hermes_home(stores=True) as home:
            repos = [_local_git(home, f"leak{i}", origin=url) for i, (url, _) in enumerate(cases)]
            run = _cli()
            with mock.patch("factonio.repos._run_gh", _NoGh()):
                for repo, (url, host) in zip(repos, cases, strict=True):
                    with self.subTest(origin=url):
                        with self.assertRaises(ValueError) as ctx:
                            add_repo("acme/app", host=host, local_path=str(repo), clone=False, inspect_remote=False)
                        self.assertNotIn(secret, str(ctx.exception))
                        argv = ["add", "acme/app", "--path", str(repo), "--no-clone", "--json"]
                        code, out, err = run(*argv, *(["--host", host] if host else []))
                        self.assertNotEqual(code, 0)
                        self.assertNotIn(secret, out + err)
            self.assertEqual(_store(home), {})

    def test_cli_host_flag(self):
        with isolated_hermes_home(stores=True) as home:
            repo = _local_git(home, "app", origin=f"git@{GHE}:acme/app.git")
            run = _cli()
            gh = _RecordingGh()
            with mock.patch("factonio.repos._run_gh", gh):
                code, out, err = run("add", "acme/app", "--forge", "github", "--host", GHE, "--path", str(repo), "--no-clone", "--json")
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["repo"]["host"], GHE)
                self.assertEqual({kw.get("host") for _, kw in gh.calls}, {GHE})
                code, _, _ = run("add", f"https://{GHE}/acme/app", "--host", "github.com", "--path", str(repo))
                self.assertNotEqual(code, 0)


def _ghes_entry(home: Path, *, repo_dir: Path | None = None) -> Path:
    from factonio.repos import add_repo

    path = repo_dir or _local_git(home, "app", origin=f"https://{GHE}/acme/app.git")
    add_repo("acme/app", host=GHE, forge="github", local_path=str(path), clone=False, inspect_remote=False, default_branch="trunk")
    return path


class TestGhesPropagation(unittest.TestCase):
    def _assert_all_routed(self, gh: _RecordingGh) -> None:
        self.assertTrue(gh.calls)
        for argv, kw in gh.calls:
            self.assertEqual(kw.get("host"), GHE, argv)
            if argv[0] == "api":
                self.assertEqual(argv[1:3], ["--hostname", GHE])
            if "--repo" in argv:
                self.assertEqual(argv[argv.index("--repo") + 1], f"{GHE}/acme/app")

    def test_pr_gate_and_merge(self):
        from factonio.repos import inspect_pr_gate, merge_pr

        with isolated_hermes_home(stores=True) as home:
            sha = _git(_ghes_entry(home), "rev-parse", "HEAD")  # a local head: the pinned gate never fetches
            pr = {"number": 4, "state": "OPEN", "headRefOid": sha, "headRefName": "feat", "baseRefName": "trunk",
                  "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "isDraft": False, "url": "u", "title": "t",
                  "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                  "commits": {"nodes": [{"commit": {"oid": sha, "statusCheckRollup": None}}]}}
            gh = _RecordingGh({
                "graphql": {"data": {"repository": {"pullRequest": pr}}},
                "pr view": {"state": "MERGED", "mergedAt": "now", "baseRefName": "trunk"},
            })
            with mock.patch("factonio.repos._run_gh", gh), \
                    mock.patch("factonio.repos.publish_merge.sync_local_default_branch", return_value=(False, "skip")), \
                    mock.patch("factonio.repos.pr_gate._fetch_gate_refs", side_effect=AssertionError("network fetch")):
                gate = inspect_pr_gate("acme-app", 4, check_trunk_drift=False, record_trail=False)
                self.assertTrue(gate["ok"], gate)
                merged = merge_pr("acme-app", 4, expected_head_sha=sha, check_trunk_drift=False, record_trail=False,
                                  method="squash")
            self.assertTrue(merged["merged"], merged)
            self._assert_all_routed(gh)
            self.assertIn("merge", [argv[1] for argv, _ in gh.calls if argv[0] == "pr"])

    def test_publish_close_restack_worktrees_and_issues(self):
        from factonio.repos.issues import fetch_issue, triage_repo_issues
        from factonio.repos import close_archive, close_pr, publish_pr, restack_stack
        from factonio.repos.worktrees import _list_prs_by_branch

        with isolated_hermes_home(stores=True) as home:
            origin = home / "origin.git"
            _git(home, "init", "-q", "--bare", "-b", "trunk", str(origin))
            repo = _local_git(home, "app", origin=str(origin))
            _git(repo, "push", "-q", "origin", "trunk")
            _git(repo, "remote", "set-url", "origin", f"https://{GHE}/acme/app.git")
            _git(repo, "remote", "add", "pushme", str(origin))
            with _git_env():
                _git(repo, "checkout", "-q", "-b", "feat/x")
                sha = _commit(repo, {"x.txt": "x\n"}, "feat")
                _git(repo, "checkout", "-q", "trunk")
            _ghes_entry(home, repo_dir=repo)
            gh = _RecordingGh({
                "pr create": _proc(f"https://{GHE}/acme/app/pull/9\n"),
                "number,url,headRefOid": {"number": 9, "url": "u", "headRefOid": sha, "baseRefName": "trunk",
                                          "state": "OPEN", "isDraft": False},
                "pr list": [],
                "issues/5": {"number": 5, "title": "x", "state": "open"},
                "issues?state": [],
                "graphql": {"data": {"repository": {"pullRequests": {
                    "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}},
            })
            seed_local_verification("acme/app", "feat/x", sha, "trunk")
            with mock.patch("factonio.repos._run_gh", gh), mock.patch("factonio.repos.issues._run_gh", gh):
                pub = publish_pr("acme-app", "feat/x", expected_head_sha=sha, title="T", remote="pushme")
                self.assertTrue(pub["published"], pub)
                closed = close_pr("acme-app", 9)
                self.assertNotIn("local-only", str(closed.get("error")))
                self.assertEqual(close_archive._gh_pr_view("acme/app", 9, GHE), ({}, ""))
                self.assertEqual(close_archive._gh_pr_close("acme/app", 9, True, GHE), "")
                self.assertTrue(restack_stack("acme-app", from_branch="feat/x")["ok"])
                self.assertEqual(_list_prs_by_branch("acme/app"), ({}, None))
                self.assertEqual(fetch_issue("acme/app", 5, host=GHE)["number"], 5)
                triage_repo_issues("acme-app", issue_number=5, record_trail=False)
            self._assert_all_routed(gh)
            verbs = {tuple(argv[:2]) for argv, _ in gh.calls}
            self.assertTrue({("pr", "create"), ("pr", "list"), ("api", "--hostname")} <= verbs, verbs)

    def test_verify_card_uses_host_qualified_repo(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            _ghes_entry(home)
            start_legacy_gate_stub()
            try:
                with mock.patch("factonio.repos._run_gh", _NoGh()):
                    res = spawn_verification_pair("acme-app", "t-ghe", 5, head_sha="b" * 40)
            finally:
                stop_legacy_gate_stub()
            self.assertIn(f"gh pr diff 5 --repo {GHE}/acme/app", _get_task(res["verify_code_task_id"]).body)

    def test_malformed_persisted_host_fails_closed(self):
        from factonio.repos import inspect_pr_gate, publish_pr
        from factonio.repos.worktrees import _list_prs_by_branch

        with isolated_hermes_home(stores=True) as home:
            _ghes_entry(home)
            _set_repo_field("acme-app", host="GHE.example.com:22")
            gh = _NoGh()
            with mock.patch("factonio.repos._run_gh", gh):
                with self.assertRaises(ValueError):
                    inspect_pr_gate("acme-app", 1, record_trail=False)
                pub = publish_pr("acme-app", "feat/x", expected_head_sha="c" * 40, title="T")
                self.assertEqual((pub["refused"], pub["pushed"]), (True, False))
                prs, error = _list_prs_by_branch("acme/app")
                self.assertEqual(prs, {})
                self.assertIn("repos.host must be a lowercase hostname", str(error))
            self.assertEqual(gh.calls, [])


if __name__ == "__main__":
    unittest.main()
