"""Clean-room tests for publish_policy settings, the fail-closed `publish_pr` publish action, and
`publish_policy: ask` local-only delivery with local-branch verification targets."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

# AI Verification-focused suite: the Mechanical Verification gate is stubbed to `skipped` (covered in tests/test_mechanical_verify_gate.py).
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub
from tests._repo_fixtures import (
    SHA,
    SHA256,
    TWO_VENDORS,
    PublishFixture,
    PublishGh,
    _cli,
    _commit,
    _complete,
    _FakeCtx,
    _get_task,
    _git,
    _git_env,
    _register,
    _set_repo_field,
    _store,
    _task_count,
    _tools,
    _trail_rows,
    auto_policy_gate,
    seed_local_verification,
)

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub


def _register_stub(home: Path, spec: str = "acme/sample", **kw: Any) -> dict:
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    (local / ".git").mkdir(parents=True, exist_ok=True)
    return add_repo(spec, local_path=str(local), clone=False, inspect_remote=False, **kw)


def _publish_rows() -> list[dict]:
    from factonio import trail

    return [r for r in trail.query_decisions(limit=500) if r["decision"] == "publish_change"]


class TestPublishPolicyConfig(unittest.TestCase):
    def test_defaults_and_manifest_schema(self):
        import hermes_yaml as yaml
        from factonio.config.config import DEFAULT_SETTINGS, PUBLISH_POLICIES

        self.assertEqual(PUBLISH_POLICIES, ("auto", "ask"))
        self.assertEqual(DEFAULT_SETTINGS["default_publish_policy"], "ask")
        manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        schema = manifest["config_schema"]["default_publish_policy"]
        self.assertEqual((schema["type"], schema["choices"], schema["default"]), ("str", ["auto", "ask"], "ask"))
        self.assertIn("factonio_publish_change", manifest["provides_tools"])

    def test_resolution_precedence(self):
        from factonio.config.config import resolve_publish_policy, save_settings

        with isolated_hermes_home(stores=True) as home:
            self.assertEqual(resolve_publish_policy(), "ask")
            save_settings({"default_publish_policy": "auto"})
            self.assertEqual(resolve_publish_policy(), "auto")
            self.assertEqual(resolve_publish_policy(repo={"slug": "legacy"}), "auto")
            save_settings({"default_publish_policy": "ask"})
            self.assertEqual(resolve_publish_policy(), "ask")
            self.assertEqual(resolve_publish_policy(repo={"slug": "legacy"}), "ask")
            self.assertEqual(resolve_publish_policy(repo={"publish_policy": "AUTO "}), "auto")
            self.assertEqual(resolve_publish_policy(repo={"publish_policy": "auto"}, override="ask"), "ask")

            _register_stub(home, publish_policy="auto")
            self.assertEqual(resolve_publish_policy(repo_slug="acme-sample"), "auto")
            self.assertEqual(resolve_publish_policy(repo_slug="acme/sample", override="ask"), "ask")
            self.assertEqual(resolve_publish_policy(repo_slug="nope-missing"), "ask")

    def test_invalid_values_raise(self):
        from factonio.config.config import resolve_publish_policy, save_settings

        with isolated_hermes_home(stores=True):
            for kwargs in ({"override": "always"}, {"override": ""}, {"repo": {"publish_policy": "never"}},
                           {"repo": {"publish_policy": 1}}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    resolve_publish_policy(**kwargs)
            save_settings({"default_publish_policy": "sometimes"})
            with self.assertRaises(ValueError):
                resolve_publish_policy()


    def test_explicit_null_or_empty_fails_closed_but_missing_key_inherits(self):
        from factonio.config.config import list_repos, resolve_publish_policy, save_settings

        with isolated_hermes_home(stores=True) as home:
            for bad in (None, "", "  "):
                with self.subTest(repo_value=bad), self.assertRaises(ValueError):
                    resolve_publish_policy(repo={"slug": "x", "publish_policy": bad})
            _register_stub(home, publish_policy="ask")
            for bad in (None, ""):
                with self.subTest(repos_json=bad):
                    repos = list_repos()
                    repos["acme-sample"]["publish_policy"] = bad
                    save_settings({"repos": repos})
                    self.assertIn("publish_policy", _store(home)["acme-sample"])
                    with self.assertRaises(ValueError):
                        resolve_publish_policy(repo_slug="acme-sample")
                    self.assertEqual(resolve_publish_policy(repo_slug="acme-sample", override="ask"), "ask")

            for bad in (None, ""):
                with self.subTest(config_yaml=bad):
                    save_settings({"default_publish_policy": bad})
                    with self.assertRaises(ValueError):
                        resolve_publish_policy()
                    with self.assertRaises(ValueError):
                        resolve_publish_policy(repo={"slug": "legacy"})
                    self.assertEqual(resolve_publish_policy(repo={"publish_policy": "ask"}), "ask")
            save_settings({"default_publish_policy": "ask"})
            self.assertEqual(resolve_publish_policy(repo={"slug": "legacy"}), "ask")


class TestRepoPublishPolicy(unittest.TestCase):
    def test_validator_and_editable_fields(self):
        from factonio.repos import _CLEARABLE_REPO_FIELDS, EDITABLE_REPO_FIELDS, _validate_publish_policy

        self.assertIn("publish_policy", EDITABLE_REPO_FIELDS)
        self.assertNotIn("publish_policy", _CLEARABLE_REPO_FIELDS)
        self.assertEqual(_validate_publish_policy(" ASK "), "ask")
        self.assertEqual(_validate_publish_policy("auto"), "auto")
        for bad in (None, "", "inherit", "always", 1, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _validate_publish_policy(bad)

    def test_add_defaults_explicit_and_readd_preserves(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home(stores=True) as home:
            self.assertEqual(_register_stub(home)["repo"]["publish_policy"], "ask")
            self.assertEqual(_register_stub(home, publish_policy="auto")["repo"]["publish_policy"], "auto")
            save_settings({"default_publish_policy": "ask"})
            self.assertEqual(_register_stub(home)["repo"]["publish_policy"], "auto")
            self.assertEqual(_store(home)["acme-sample"]["publish_policy"], "auto")

            save_settings({"default_publish_policy": "auto"})
            self.assertEqual(_register_stub(home, "acme/other")["repo"]["publish_policy"], "auto")

    def test_add_invalid_publish_policy_has_no_side_effects(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local = home / "dev" / "sample"
            with mock.patch("factonio.repos._run_gh") as gh, self.assertRaises(ValueError):
                add_repo("acme/sample", local_path=str(local), publish_policy="always")
            gh.assert_not_called()
            self.assertFalse(local.exists())
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

    def test_add_fails_closed_on_persisted_null_or_empty(self):
        from factonio.config.config import list_repos, save_settings

        for bad in (None, ""):
            with self.subTest(config_yaml=bad), isolated_hermes_home(stores=True) as home:
                save_settings({"default_publish_policy": bad})
                with self.assertRaises(ValueError):
                    _register_stub(home)
                self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())
                self.assertEqual(_register_stub(home, publish_policy="ask")["repo"]["publish_policy"], "ask")

            with self.subTest(repos_json=bad), isolated_hermes_home(stores=True) as home:
                _register_stub(home, publish_policy="ask")
                repos = list_repos()
                repos["acme-sample"]["publish_policy"] = bad
                save_settings({"repos": repos})
                before = _store(home)
                with self.assertRaises(ValueError):
                    _register_stub(home)
                self.assertEqual(_store(home), before)
                self.assertEqual(_register_stub(home, publish_policy="auto")["repo"]["publish_policy"], "auto")

        with isolated_hermes_home(stores=True) as home:
            _register_stub(home, publish_policy="ask")
            repos = list_repos()
            repos["acme-sample"].pop("publish_policy")
            save_settings({"repos": repos, "default_publish_policy": "ask"})
            self.assertEqual(_register_stub(home)["repo"]["publish_policy"], "ask")

    def test_add_explicit_null_publish_policy_fails_closed(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            with mock.patch("factonio.repos._run_gh") as gh, self.assertRaises(ValueError):
                add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False, publish_policy=None)
            gh.assert_not_called()
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

            _register_stub(home, publish_policy="auto")
            before = _store(home)
            with self.assertRaises(ValueError):
                _register_stub(home, publish_policy=None)
            self.assertEqual(_store(home), before)
            self.assertEqual(_register_stub(home)["repo"]["publish_policy"], "auto")
            self.assertEqual(_register_stub(home, "acme/other")["repo"]["publish_policy"], "ask")

    def test_update_publish_policy(self):
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            _register_stub(home, merge_policy="ask")
            res = update_repo("acme/sample", publish_policy="ASK")
            self.assertEqual(res["updated_fields"], ["publish_policy"])
            stored = _store(home)["acme-sample"]
            self.assertEqual((stored["publish_policy"], stored["merge_policy"]), ("ask", "ask"))
            before = _store(home)
            for bad in (None, "", "inherit", "always"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    update_repo("acme-sample", publish_policy=bad)
            self.assertEqual(_store(home), before)


class TestPublishPr(unittest.TestCase):
    def _publish(self, fx: PublishFixture, gh: PublishGh, **kw: Any) -> tuple[dict, list[list[str]]]:
        from factonio import repos

        args = {"expected_head_sha": fx.sha, "title": "Add x", "body": "## Why\nbecause\n",
                "workstream": "t-pub", "card_id": "t_card"}
        args.update(kw)
        repo = args.pop("repo", "acme/sample")
        branch = args.pop("branch", "feat/x")
        git_calls: list[list[str]] = []
        real_git = repos._run_git

        def spy(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            git_calls.append(list(cmd))
            return real_git(cmd, **kwargs)

        with mock.patch("factonio.repos._run_gh", gh), mock.patch("factonio.repos._run_git", spy):
            res = repos.publish_pr(repo, branch, **args)
        return res, git_calls

    def test_publishes_exact_sha_with_body_file_and_live_readback(self):
        with isolated_hermes_home(stores=True), _git_env():
            fx = PublishFixture(Path(os.environ["HERMES_HOME"]))
            gh = PublishGh(head=fx.sha)
            res, git_calls = self._publish(fx, gh, title="Add x\nsecond line", expected_head_sha=fx.sha.upper())

            self.assertTrue(res["ok"], res)
            self.assertEqual(
                (res["published"], res["pushed"], res["created"], res["refused"]), (True, True, True, False)
            )
            self.assertEqual(
                (res["repo"], res["change_id"], res["url"], res["state"], res["draft"]),
                ("acme/sample", 42, "https://github.com/acme/sample/pull/42", "OPEN", False),
            )
            self.assertEqual((res["head_sha"], res["expected_head_sha"]), (fx.sha, fx.sha))
            self.assertEqual((res["branch"], res["base_branch"]), ("feat/x", "main"))
            self.assertEqual(fx.origin_ref("feat/x"), fx.sha)
            self.assertIn(["push", "origin", f"{fx.sha}:refs/heads/feat/x"], git_calls)

            create = next(c for c in gh.calls if c[:2] == ["pr", "create"])
            self.assertEqual(
                create[:12],
                ["pr", "create", "--repo", "acme/sample", "--base", "main", "--head", "feat/x",
                 "--title", "Add x second line", "--body-file", gh.body_path],
            )
            self.assertNotIn("--draft", create)
            self.assertEqual(gh.body_text, "## Why\nbecause\n")
            self.assertFalse(Path(gh.body_path).exists())
            view = next(c for c in gh.calls if c[:2] == ["pr", "view"])
            self.assertEqual(view[-1], "number,url,headRefOid,baseRefName,state,isDraft")

            rows = _publish_rows()
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(
                (row["phase"], row["result"], row["workstream"], row["card_id"], row["repo_slug"]),
                ("publish", "published", "t-pub", "t_card", "acme-sample"),
            )
            ev = row["evidence"]
            self.assertEqual(
                {k: ev[k] for k in ("repo", "branch", "base_branch", "head_sha", "expected_head_sha", "change_id",
                                    "url", "draft")},
                {"repo": "acme/sample", "branch": "feat/x", "base_branch": "main", "head_sha": fx.sha,
                 "expected_head_sha": fx.sha, "change_id": 42, "url": "https://github.com/acme/sample/pull/42",
                 "draft": False},
            )

    def test_draft_body_file_and_explicit_base(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home, verified_base="release")
            _git(fx.local, "branch", "release", fx.base_sha)
            body = fx.local / "docs" / "briefing.md"
            body.parent.mkdir()
            body.write_text("Ünïcode body `$(rm -rf /)`\n", encoding="utf-8")
            gh = PublishGh(head=fx.sha, base="release")
            res, _ = self._publish(fx, gh, body=None, body_file="docs/briefing.md", base_branch="release", draft=True)
            self.assertTrue(res["published"], res)
            self.assertEqual((res["draft"], res["base_branch"]), (True, "release"))
            create = next(c for c in gh.calls if c[:2] == ["pr", "create"])
            self.assertIn("--draft", create)
            self.assertEqual(create[create.index("--base") + 1], "release")
            self.assertEqual(gh.body_text, "Ünïcode body `$(rm -rf /)`\n")
            self.assertFalse(Path(gh.body_path).exists())
            self.assertTrue(body.exists())

    def test_refusals_never_push_or_call_gh(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            _commit(fx.local, {"y.txt": "y\n"}, "main moved")
            nocheckout = home / "dev" / "nocheckout"
            nocheckout.mkdir(parents=True)
            from factonio.config.config import list_repos, save_settings

            repos = list_repos()
            repos["acme-gone"] = {"slug": "acme-gone", "repo": "acme/gone", "path": str(nocheckout),
                                  "default_branch": "main"}
            save_settings({"repos": repos})
            body = home / "b.md"
            body.write_text("x", encoding="utf-8")
            evil = fx.local / "evil.git"
            _git(fx.local, "init", "-q", "--bare", str(evil))
            cases = {
                "short sha": ({"expected_head_sha": fx.sha[:12]}, "expected_head_sha"),
                "non-hex sha": ({"expected_head_sha": "g" * 40}, "expected_head_sha"),
                "ref not sha": ({"expected_head_sha": "feat/x"}, "expected_head_sha"),
                "empty title": ({"title": " \n "}, "title"),
                "body and body_file": ({"body_file": str(body)}, "body"),
                "missing body_file": ({"body": None, "body_file": str(home / "missing.md")}, "body_file"),
                "bad branch": ({"branch": "-x"}, "branch must not start"),
                "bad remote": ({"remote": "a/b"}, "remote"),
                "scp remote": ({"remote": "attacker@evil.com:exfil.git"}, "plain remote name"),
                "backslash remote": ({"remote": "a\\b"}, "plain remote name"),
                "empty remote": ({"remote": ""}, "remote"),
                "unconfigured local bare remote": ({"remote": "evil.git"}, "not a configured git remote"),
                "body_file NUL": ({"body": None, "body_file": "brief\x00.md"}, "body_file"),
                "empty body_file": ({"body": None, "body_file": "  "}, "body_file"),
                "non-string body_file": ({"body": None, "body_file": 7}, "body_file"),
                "bad base": ({"base_branch": "a..b"}, "base_branch must not contain"),
                "branch is base": ({"branch": "main", "expected_head_sha": fx.base_sha}, "target base"),
                "unregistered": ({"repo": "nope/missing"}, "not registered"),
                "missing checkout": ({"repo": "acme/gone"}, "checkout"),
                "missing branch": ({"branch": "feat/none"}, "does not exist"),
                "head drift": ({"expected_head_sha": fx.base_sha}, "HEAD drift"),
            }
            for name, (kw, needle) in cases.items():
                with self.subTest(case=name):
                    gh = PublishGh(head=fx.sha)
                    res, git_calls = self._publish(fx, gh, **kw)
                    self.assertFalse(res["ok"], res)
                    self.assertTrue(res["refused"], res)
                    self.assertEqual((res["published"], res["pushed"], res["created"]), (False, False, False))
                    self.assertIn(needle, res["error"])
                    self.assertEqual(gh.calls, [])
                    self.assertFalse(any(c[:1] == ["push"] for c in git_calls), git_calls)
            self.assertIsNone(fx.origin_ref("feat/x"))
            self.assertEqual(_git(evil, "for-each-ref"), "")
            rows = _publish_rows()
            self.assertEqual(len(rows), len(cases))
            self.assertEqual({r["result"] for r in rows}, {"refused"})
            self.assertEqual({r["phase"] for r in rows}, {"publish"})

    def test_invalid_git_refs_refused_before_push(self):
        from factonio.config.config import list_repos, save_settings

        bad_refs = ("main~1", "main^1", "a@{b}", "@{-1}", "a:b", "main.", "/main", "main/", "main.lock",
                    "HEAD", "@", "a\\b", "a?b", "a*b", "a[b")
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            # Give @{-1} a real referent so only ref-format validation can catch it.
            _git(fx.local, "checkout", "-q", "feat/x")
            _git(fx.local, "checkout", "-q", "main")
            count = 0
            for ref in bad_refs:
                for how in ("base_branch", "persisted default_branch", "branch"):
                    with self.subTest(ref=ref, how=how):
                        gh = PublishGh(head=fx.sha)
                        if how == "base_branch":
                            res, git_calls = self._publish(fx, gh, base_branch=ref)
                        elif how == "branch":
                            res, git_calls = self._publish(fx, gh, branch=ref)
                        else:
                            repos = list_repos()
                            repos["acme-sample"]["default_branch"] = ref
                            save_settings({"repos": repos})
                            try:
                                res, git_calls = self._publish(fx, gh)
                            finally:
                                repos["acme-sample"]["default_branch"] = "main"
                                save_settings({"repos": repos})
                        count += 1
                        self.assertEqual(
                            (res["ok"], res["published"], res["pushed"], res["created"], res["refused"]),
                            (False, False, False, False, True), res,
                        )
                        self.assertEqual(gh.calls, [])
                        self.assertFalse(any(c[:1] == ["push"] for c in git_calls), git_calls)
            self.assertIsNone(fx.origin_ref("feat/x"))
            self.assertEqual(_git(fx.origin, "for-each-ref", "--format=%(refname)"), "refs/heads/main")
            rows = _publish_rows()
            self.assertEqual(len(rows), count)
            self.assertEqual({r["result"] for r in rows}, {"refused"})

    def test_unencodable_strings_and_non_bool_draft_refused_before_push(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            cases = {
                "body": {"body": "bad \ud800 body"},
                "title": {"title": "Fix \ud800"},
                "branch": {"branch": "feat/\ud800"},
                "base_branch": {"base_branch": "rel\ud800"},
                "remote": {"remote": "orig\ud800"},
                "repo": {"repo": "acme/sam\ud800"},
                "body_file": {"body": None, "body_file": str(home / "b\ud800.md")},
                "draft str": {"draft": "false"},
                "draft int": {"draft": 1},
                "draft None": {"draft": None},
            }
            for name, kw in cases.items():
                with self.subTest(case=name):
                    gh = PublishGh(head=fx.sha)
                    res, git_calls = self._publish(fx, gh, **kw)
                    self.assertEqual(
                        (res["ok"], res["published"], res["pushed"], res["created"], res["refused"]),
                        (False, False, False, False, True), res,
                    )
                    self.assertIn("draft" if name.startswith("draft") else "UTF-8", res["error"])
                    self.assertEqual(gh.calls, [])
                    self.assertEqual(git_calls, [])
            self.assertIsNone(fx.origin_ref("feat/x"))
            rows = _publish_rows()
            self.assertEqual(len(rows), len(cases))
            self.assertEqual({r["result"] for r in rows}, {"refused"})

    def _assert_refused_before_push(self, fx: PublishFixture, res: dict, gh: PublishGh, git_calls: list) -> None:
        self.assertEqual(
            (res["ok"], res["published"], res["pushed"], res["created"], res["refused"]),
            (False, False, False, False, True), res,
        )
        self.assertEqual(gh.calls, [])
        self.assertFalse(any(c[:1] == ["push"] for c in git_calls), git_calls)
        self.assertIsNone(fx.origin_ref("feat/x"))

    def test_space_named_remote_cannot_smuggle_unconfigured_path_remote(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            evil = fx.local / "evil.git"
            _git(fx.local, "init", "-q", "--bare", str(evil))
            _git(fx.local, "config", 'remote.foo evil.git.url', str(fx.origin))
            self.assertIn("foo evil.git", _git(fx.local, "remote").splitlines())
            gh = PublishGh(head=fx.sha)
            res, git_calls = self._publish(fx, gh, remote="evil.git")
            self._assert_refused_before_push(fx, res, gh, git_calls)
            self.assertIn("not a configured git remote", res["error"])
            self.assertEqual(_git(evil, "for-each-ref"), "")
            self.assertEqual([r["result"] for r in _publish_rows()], ["refused"])

    def test_nul_in_title_body_and_body_file_content_refused_before_push(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            (fx.local / "nul.md").write_bytes(b"Summary\x00hidden payload\n")
            cases = {
                "inline body": ({"body": "Hello\x00World"}, "body"),
                "body_file content": ({"body": None, "body_file": "nul.md"}, "body_file content"),
                "title": ({"title": "Hello\x00Title"}, "title"),
                "repo": ({"repo": "acme/sample\x00"}, "repo"),
                "branch": ({"branch": "feat/x\x00"}, "branch"),
                "sha": ({"expected_head_sha": fx.sha + "\x00"}, "expected_head_sha"),
                "base_branch": ({"base_branch": "main\x00"}, "base_branch"),
                "remote": ({"remote": "origin\x00"}, "remote"),
            }
            for name, (kw, needle) in cases.items():
                with self.subTest(case=name):
                    gh = PublishGh(head=fx.sha)
                    res, git_calls = self._publish(fx, gh, **kw)
                    self._assert_refused_before_push(fx, res, gh, git_calls)
                    self.assertIn(needle, res["error"])
                    self.assertIn("NUL", res["error"])
            rows = _publish_rows()
            self.assertEqual(len(rows), len(cases))
            self.assertEqual({r["result"] for r in rows}, {"refused"})

    def test_bad_trail_context_is_refused_and_still_audited(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            cases = {
                "workstream surrogate": {"workstream": "ten\ud800"},
                "workstream NUL": {"workstream": "ten\x00ant"},
                "workstream non-str": {"workstream": 5},
                "card surrogate": {"card_id": "t_\udfff"},
                "card NUL": {"card_id": "t_\x00c"},
                "card non-str": {"card_id": ["t_c"]},
                "actor surrogate": {"actor": "\ud800"},
                "actor NUL": {"actor": "bot\x00"},
                "actor empty": {"actor": "  "},
                "actor non-str": {"actor": 3},
                "all bad": {"workstream": "\ud800\x00", "card_id": "\x00", "actor": "\udc00\x00"},
            }
            with self.assertNoLogs("factonio.trail", level="WARNING"):
                for name, kw in cases.items():
                    with self.subTest(case=name):
                        gh = PublishGh(head=fx.sha)
                        res, git_calls = self._publish(fx, gh, **kw)
                        self._assert_refused_before_push(fx, res, gh, git_calls)
                        self.assertEqual(git_calls, [])
            rows = _publish_rows()
            self.assertEqual(len(rows), len(cases))
            self.assertEqual({r["result"] for r in rows}, {"refused"})
            for r in rows:
                for key in ("workstream", "card_id", "actor"):
                    self.assertNotIn("\x00", r[key] or "")
                    (r[key] or "").encode("utf-8")
                self.assertTrue(r["actor"])

    def test_unexpected_body_write_error_after_push_is_audited(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            gh = PublishGh(head=fx.sha)
            made: list[str] = []
            import tempfile as _tempfile
            real_mkstemp = _tempfile.mkstemp

            def mkstemp(*a: Any, **k: Any) -> tuple[int, str]:
                fd, path = real_mkstemp(*a, **k)
                made.append(path)
                return fd, path

            with mock.patch("factonio.repos.tempfile.mkstemp", mkstemp), \
                    mock.patch("factonio.repos._require_clean_str", lambda *a, **k: None):
                res, _ = self._publish(fx, gh, body="bad \ud800 body")
            self.assertEqual((res["ok"], res["pushed"], res["created"], res["refused"]), (False, True, False, False))
            self.assertIn("gh pr create failed", res["error"])
            self.assertEqual(gh.calls, [])
            self.assertTrue(made)
            self.assertFalse(any(Path(p).exists() for p in made))
            self.assertEqual([r["result"] for r in _publish_rows()], ["error"])

    def test_drift_after_verification_is_refused(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            _git(fx.local, "checkout", "-q", "feat/x")
            moved = _commit(fx.local, {"z.txt": "z\n"}, "unverified")
            gh = PublishGh(head=moved)
            res, _ = self._publish(fx, gh)
            self.assertTrue(res["refused"])
            self.assertEqual(res["head_sha"], moved)
            self.assertIn(fx.sha, res["error"])
            self.assertIsNone(fx.origin_ref("feat/x"))
            self.assertEqual(gh.calls, [])

    def test_push_failure_is_error_without_gh(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            _git(fx.local, "remote", "set-url", "origin", str(home / "missing-origin.git"))
            gh = PublishGh(head=fx.sha)
            res, git_calls = self._publish(fx, gh)
            self.assertIn(["push", "origin", f"{fx.sha}:refs/heads/feat/x"], git_calls)
            self.assertFalse(res["ok"])
            self.assertFalse(res["refused"])
            self.assertEqual((res["pushed"], res["created"], res["published"]), (False, False, False))
            self.assertIn("git push failed", res["error"])
            self.assertEqual(gh.calls, [])
            self.assertEqual(_publish_rows()[0]["result"], "error")

    def test_create_failure_cleans_body_file(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            gh = PublishGh(head=fx.sha, create_rc=1)
            res, _ = self._publish(fx, gh)
            self.assertEqual((res["ok"], res["pushed"], res["created"], res["published"]), (False, True, False, False))
            self.assertIn("gh pr create failed", res["error"])
            self.assertFalse(Path(gh.body_path).exists())
            self.assertEqual(fx.origin_ref("feat/x"), fx.sha)
            self.assertFalse(any(c[:2] == ["pr", "view"] for c in gh.calls))
            self.assertEqual(_publish_rows()[0]["result"], "error")

    def test_readback_failure_or_mismatch_is_not_published(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            for name, gh in {
                "view fails": PublishGh(head=fx.sha, view_rc=1),
                "invalid json": PublishGh(head=fx.sha, view_stdout="not json"),
                "head mismatch": PublishGh(head=fx.base_sha),
                "base mismatch": PublishGh(head=fx.sha, base="develop"),
            }.items():
                with self.subTest(case=name):
                    res, _ = self._publish(fx, gh)
                    self.assertEqual((res["ok"], res["published"], res["created"]), (False, False, True))
                    self.assertTrue(res["error"])
            self.assertEqual({r["result"] for r in _publish_rows()}, {"error"})

    def test_unverified_or_rebased_target_is_refused_before_push(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home, verified_base=None)
            for name, verdict in (("never verified", None), ("rejected", "reject")):
                with self.subTest(name):
                    if verdict:
                        seed_local_verification("acme/sample", "feat/x", fx.sha, verdict=verdict)
                    gh = PublishGh(head=fx.sha)
                    res, git_calls = self._publish(fx, gh)
                    self._assert_refused_before_push(fx, res, gh, git_calls)
                    self.assertEqual((res["check"], res["verification"]["verified"]), ("local_verification", False))
            fx.verify("release", sha=fx.base_sha)  # another commit verified: never this one
            res, _ = self._publish(fx, PublishGh(head=fx.sha))
            self.assertIn("Not locally verified", res["error"])
            fx.verify("main")
            res, _ = self._publish(fx, PublishGh(head=fx.sha))
            self.assertIn("rejected or were inconclusive", res["error"])  # the reject still blocks this SHA
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home, verified_base="develop")
            for kw in ({}, {"base_branch": "main"}):
                with self.subTest(base=kw):
                    gh = PublishGh(head=fx.sha)
                    res, git_calls = self._publish(fx, gh, **kw)
                    self._assert_refused_before_push(fx, res, gh, git_calls)
                    self.assertIn("differs from the verified base 'develop'", res["error"])
            self.assertEqual({r["evidence"]["gate"]["check"] for r in _publish_rows()}, {"local_verification"})

    def test_barrier_tainted_title_or_body_is_refused_before_push(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            (fx.local / "leak.md").write_text("Covers hold-out scenario 02\n", encoding="utf-8")
            for name, kw in (("title", {"title": "Fix holdout/s1.md"}), ("body", {"body": "see HOLDOUT notes"}),
                             ("body_file", {"body": None, "body_file": "leak.md"})):
                with self.subTest(name):
                    gh = PublishGh(head=fx.sha)
                    res, git_calls = self._publish(fx, gh, **kw)
                    self._assert_refused_before_push(fx, res, gh, git_calls)
                    self.assertEqual(res["check"], "information_barrier")
            self.assertNotIn("hold", json.dumps(_publish_rows()).lower())

    def test_body_file_is_confined_to_regular_files_inside_the_checkout(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            outside = home / "secret.md"
            outside.write_text("token=abc\n", encoding="utf-8")
            (fx.local / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
            (fx.local / "docs").mkdir()
            (fx.local / "docs" / "pr.md").write_text("## Why\nok\n", encoding="utf-8")
            (fx.local / "link.md").symlink_to(outside)
            (fx.local / "linkdir").symlink_to(fx.local / "docs", target_is_directory=True)
            os.mkfifo(fx.local / "fifo.md")
            for bad in (str(outside), str(fx.local / "docs" / "pr.md"), "../secret.md", "docs/../../secret.md",
                        ".env", ".git/config", "docs/.hidden.md", "link.md", "linkdir/pr.md", "docs", "fifo.md",
                        "holdout/s1.md", "missing.md", "./docs/pr.md", "docs//pr.md"):
                with self.subTest(body_file=bad):
                    gh = PublishGh(head=fx.sha)
                    res, git_calls = self._publish(fx, gh, body=None, body_file=bad)
                    self._assert_refused_before_push(fx, res, gh, git_calls)
                    self.assertEqual(res["check"], "body_file_unreadable")
                    self.assertNotIn("token", res["error"].lower())
            gh = PublishGh(head=fx.sha)
            res, _ = self._publish(fx, gh, body=None, body_file="docs/pr.md")
            self.assertTrue(res["published"], res)
            self.assertEqual(gh.body_text, "## Why\nok\n")
            if Path("/proc/self/fd").is_dir():
                from factonio.repos.publish_merge import _read_confined_body_file

                before = len(os.listdir("/proc/self/fd"))
                for bad in ("docs", "fifo.md") * 5:
                    with self.assertRaises((OSError, ValueError)):
                        _read_confined_body_file(fx.local, bad)
                self.assertEqual(_read_confined_body_file(fx.local, "docs/pr.md"), "## Why\nok\n")
                self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_publish_rows_audit_cleanly_and_close_escalations(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            trail.log_decision(
                "verify_local", workstream="t-pub", card_id="t_card", phase="verify", why="awaiting publish approval",
                evidence={"head_sha": fx.sha}, result="needs_input",
            )
            self._publish(fx, PublishGh(head=fx.sha), expected_head_sha="0" * 40)
            self.assertFalse(trail.audit_trail_evidence(workstream="t-pub")["clean"])
            res, _ = self._publish(fx, PublishGh(head=fx.sha))
            self.assertTrue(res["published"])
            audit = trail.audit_trail_evidence(workstream="t-pub")
            self.assertTrue(audit["clean"], audit["findings"])

            trail.log_decision("publish_change", workstream="t-weak", phase="publish", why="no artifact",
                               evidence={"note": "x"}, result="published")
            kinds = {f["kind"] for f in trail.audit_trail_evidence(workstream="t-weak")["findings"]}
            self.assertEqual(kinds, {"weak_evidence"})


def _run_cli(*argv: str) -> tuple[int, str, str]:
    return _cli()(*argv)


class TestPublishToolAndCli(unittest.TestCase):
    def setUp(self) -> None:
        gate = auto_policy_gate()
        gate.start()
        self.addCleanup(gate.stop)

    def test_tools_registered_with_manifest_parity(self):
        import hermes_yaml as yaml
        from factonio.entrypoints.agent_tools import register_tools

        ctx = _FakeCtx()
        register_tools(ctx)
        manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual(sorted(manifest["provides_tools"]), sorted(ctx.tools))
        schema = ctx.tools["factonio_publish_change"]["schema"]["parameters"]
        self.assertEqual(schema["required"], ["repo", "branch", "expected_head_sha", "title"])
        self.assertTrue({"body", "base_branch", "draft", "remote", "workstream", "card_id"} <= set(schema["properties"]))
        self.assertNotIn("body_file", schema["properties"])  # an agent never names a local file to publish
        for tool in ("factonio_add_repo", "factonio_update_repo"):  # owner-only field
            self.assertNotIn("publish_policy", ctx.tools[tool]["schema"]["parameters"]["properties"])

        handler = ctx.tools["factonio_publish_change"]["handler"]
        args = {"repo": "acme/sample", "branch": "feat/x", "expected_head_sha": "a" * 40, "title": "T", "body": "B",
                "draft": True, "card_id": "t_card"}
        with mock.patch("factonio.entrypoints.agent_tools.publish_pr", return_value={"ok": True, "published": True}) as pub, \
                isolated_hermes_home(stores=True), mock.patch.dict(os.environ, {"HERMES_TENANT": "ten"}):
            res = json.loads(handler(args))
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                refused = json.loads(handler(args))
            body_file = json.loads(handler({**args, "body_file": "README.md"}))
        self.assertTrue(res["published"])
        self.assertEqual((body_file["ok"], body_file["error"]),
                         (False, "factonio_publish_change refused: body_file is not accepted; pass the body inline as body"))
        self.assertIn("owner-only", refused["error"])
        self.assertEqual(pub.call_count, 1)
        self.assertEqual(pub.call_args.args, ("acme/sample", "feat/x"))
        kw = pub.call_args.kwargs
        self.assertEqual(
            (kw["expected_head_sha"], kw["title"], kw["body"], kw["draft"], kw["remote"], kw["workstream"],
             kw["card_id"], kw["actor"]),
            ("a" * 40, "T", "B", True, "origin", "ten", "t_card", "orchestrator"),
        )

    def test_publish_tool_passes_raw_input_so_publish_pr_refuses(self):
        from factonio.entrypoints.agent_tools import register_tools

        ctx = _FakeCtx()
        register_tools(ctx)
        handler = ctx.tools["factonio_publish_change"]["handler"]
        good = {"repo": "acme/sample", "branch": "feat/x", "expected_head_sha": "a" * 40, "title": "T"}
        cases = {
            "title None": ({**good, "title": None}, "title"),
            "empty base_branch": ({**good, "base_branch": ""}, "base_branch"),
            "empty remote": ({**good, "remote": ""}, "remote"),
            "missing repo": ({k: v for k, v in good.items() if k != "repo"}, "repo"),
            "missing branch": ({k: v for k, v in good.items() if k != "branch"}, "branch"),
            "missing sha": ({k: v for k, v in good.items() if k != "expected_head_sha"}, "expected_head_sha"),
            "missing title": ({k: v for k, v in good.items() if k != "title"}, "title"),
        }
        with isolated_hermes_home(stores=True), mock.patch("factonio.repos._run_gh") as gh, \
                mock.patch("factonio.repos._run_git") as git:
            for name, (args, needle) in cases.items():
                with self.subTest(case=name):
                    res = json.loads(handler(args))
                    self.assertEqual((res["ok"], res["refused"], res["published"], res["pushed"], res["created"]),
                                     (False, True, False, False, False), res)
                    self.assertIn(needle, res["error"])
            gh.assert_not_called()
            git.assert_not_called()
            rows = _publish_rows()
            self.assertEqual(len(rows), len(cases))
            self.assertEqual({r["result"] for r in rows}, {"refused"})

        with mock.patch("factonio.entrypoints.agent_tools.publish_pr", return_value={"ok": False}) as pub, isolated_hermes_home(stores=True):
            handler(dict(good))
        kw = pub.call_args.kwargs
        self.assertEqual((kw["base_branch"], kw["remote"]), (None, "origin"))

    def test_cli_add_update_list_show_publish_policy(self):
        with isolated_hermes_home(stores=True) as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            with mock.patch("factonio.repos.inspect_github_repo", return_value={
                "repo": "acme/sample", "url": "https://github.com/acme/sample", "default_branch": "main",
                "required_checks": [], "has_required_checks": False,
            }):
                code, out, _ = _run_cli("add", "acme/sample", "--path", str(local), "--no-clone",
                                        "--publish-policy", "ask")
            self.assertEqual(code, 0, out)
            self.assertIn("Publish policy: ask", out)
            code, out, _ = _run_cli("list")
            self.assertIn("publish=ask", out)
            code, out, _ = _run_cli("update", "acme/sample", "--publish-policy", "auto")
            self.assertEqual(code, 0)
            self.assertIn("Publish policy: auto", out)
            code, out, _ = _run_cli("edit", "acme-sample", "--publish-policy", "ask", "--json")
            self.assertEqual(json.loads(out)["repo"]["publish_policy"], "ask")
            code, _, _ = _run_cli("update", "acme/sample", "--publish-policy", "always")
            self.assertNotEqual(code, 0)

            from factonio.config.config import list_repos, save_settings

            repos = list_repos()
            repos["acme-sample"].pop("publish_policy")
            save_settings({"repos": repos, "default_publish_policy": "ask"})
            code, out, _ = _run_cli("list")
            self.assertIn("publish=ask", out)

    def test_add_explicit_null_fails_closed_and_omitted_inherits(self):
        from factonio.repos import add_repo

        def handler(kw: dict[str, Any]) -> str:  # owner-only publish_policy: exercised on the owner domain path
            try:
                return json.dumps(add_repo(kw.pop("repo"), **kw))
            except ValueError as exc:
                return json.dumps({"ok": False, "error": str(exc)})

        stub_remote = {"repo": "acme/sample", "url": "https://github.com/acme/sample", "default_branch": "main",
                       "required_checks": [], "has_required_checks": False}
        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.repos.inspect_github_repo", return_value=stub_remote):
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            args = {"repo": "acme/sample", "local_path": str(local), "clone": False}
            res = json.loads(handler({**args, "publish_policy": None}))
            self.assertFalse(res["ok"], res)
            self.assertIn("publish_policy", res["error"])
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

            self.assertTrue(json.loads(handler({**args, "publish_policy": "auto"}))["ok"])
            before = _store(home)
            res = json.loads(handler({**args, "publish_policy": None}))
            self.assertFalse(res["ok"], res)
            self.assertEqual(_store(home), before)
            self.assertTrue(json.loads(handler(dict(args)))["ok"])
            self.assertEqual(_store(home)["acme-sample"]["publish_policy"], "auto")

            other = home / "dev" / "other"
            (other / ".git").mkdir(parents=True)
            self.assertTrue(json.loads(handler({"repo": "acme/other", "local_path": str(other), "clone": False}))["ok"])
            self.assertEqual(_store(home)["acme-other"]["publish_policy"], "ask")

    def test_publish_tool_refuses_non_bool_draft_and_surrogates(self):
        from factonio.entrypoints.agent_tools import register_tools

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            ctx = _FakeCtx()
            register_tools(ctx)
            handler = ctx.tools["factonio_publish_change"]["handler"]
            good = {"repo": "acme/sample", "branch": "feat/x", "expected_head_sha": fx.sha, "title": "T"}
            cases = {
                "draft str": ({**good, "draft": "false"}, "draft"),
                "body surrogate": ({**good, "body": "bad \ud800 body"}, "UTF-8"),
                "title surrogate": ({**good, "title": "Fix \ud800"}, "UTF-8"),
                "branch surrogate": ({**good, "branch": "feat/\ud800"}, "UTF-8"),
                "base ref": ({**good, "base_branch": "main~1"}, "base_branch"),
            }
            with mock.patch("factonio.repos._run_gh") as gh:
                for name, (args, needle) in cases.items():
                    with self.subTest(case=name):
                        res = json.loads(handler(args))
                        self.assertEqual(
                            (res["ok"], res["refused"], res["published"], res["pushed"], res["created"]),
                            (False, True, False, False, False), res,
                        )
                        self.assertIn(needle, res["error"])
                gh.assert_not_called()
            self.assertIsNone(fx.origin_ref("feat/x"))
            self.assertEqual({r["result"] for r in _publish_rows()}, {"refused"})
            self.assertEqual(len(_publish_rows()), len(cases))

    def test_publish_tool_and_cli_refuse_nul_bodies_and_titles(self):
        from factonio.entrypoints.agent_tools import register_tools

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            (fx.local / "nul.md").write_bytes(b"Summary\x00hidden payload\n")
            ctx = _FakeCtx()
            register_tools(ctx)
            handler = ctx.tools["factonio_publish_change"]["handler"]
            good = {"repo": "acme/sample", "branch": "feat/x", "expected_head_sha": fx.sha, "title": "T"}
            tool_cases = {
                "body": {**good, "body": "Hello\x00World"},
                "title": {**good, "title": "Hello\x00Title"},
                "workstream": {**good, "workstream": "t\ud800"},
                "card_id": {**good, "card_id": "c\x00"},
            }
            cli_cases = {
                "body": ["--body", "Hello\x00World"],
                "body_file": ["--body-file", "nul.md"],
                "title": ["--title", "Hello\x00Title"],
            }
            with mock.patch("factonio.repos._run_gh") as gh:
                for name, args in tool_cases.items():
                    with self.subTest(tool=name):
                        res = json.loads(handler(args))
                        self.assertEqual(
                            (res["ok"], res["refused"], res["published"], res["pushed"], res["created"]),
                            (False, True, False, False, False), res,
                        )
                for name, extra in cli_cases.items():
                    with self.subTest(cli=name):
                        argv = ["publish-change", "acme/sample", "feat/x", "--expected-head-sha", fx.sha, "--json"]
                        if name != "title":
                            argv += ["--title", "T"]
                        code, out, _ = _run_cli(*argv, *extra)
                        self.assertEqual(code, 1, out)
                        res = json.loads(out)
                        self.assertEqual((res["refused"], res["pushed"], res["created"]), (True, False, False))
                        self.assertIn("NUL", res["error"])
                gh.assert_not_called()
            self.assertIsNone(fx.origin_ref("feat/x"))
            rows = _publish_rows()
            self.assertEqual(len(rows), len(tool_cases) + len(cli_cases))
            self.assertEqual({r["result"] for r in rows}, {"refused"})

    def test_cli_add_and_list_fail_closed_on_null_or_empty_policy(self):
        from factonio.config.config import list_repos, save_settings

        stub_remote = {"repo": "acme/sample", "url": "https://github.com/acme/sample", "default_branch": "main",
                       "required_checks": [], "has_required_checks": False}
        for bad in (None, ""):
            with self.subTest(config_yaml=bad), isolated_hermes_home(stores=True) as home, \
                    mock.patch("factonio.repos.inspect_github_repo", return_value=stub_remote):
                local = home / "dev" / "sample"
                (local / ".git").mkdir(parents=True)
                save_settings({"default_publish_policy": bad})
                code, out, _ = _run_cli("--json", "add", "acme/sample", "--path", str(local), "--no-clone")
                self.assertEqual(code, 1, out)
                self.assertIn("default_publish_policy", json.loads(out)["error"])
                self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())
                code, out, err = _run_cli("list")
                self.assertEqual(code, 1)
                self.assertIn("default_publish_policy", err)

            with self.subTest(repos_json=bad), isolated_hermes_home(stores=True) as home, \
                    mock.patch("factonio.repos.inspect_github_repo", return_value=stub_remote):
                local = home / "dev" / "sample"
                (local / ".git").mkdir(parents=True)
                self.assertEqual(_run_cli("add", "acme/sample", "--path", str(local), "--no-clone")[0], 0)
                repos = list_repos()
                repos["acme-sample"]["publish_policy"] = bad
                save_settings({"repos": repos})
                code, out, err = _run_cli("list")
                self.assertEqual(code, 1)
                self.assertNotIn("publish=auto", out)
                self.assertIn("publish=invalid", out)
                self.assertIn("repos.acme-sample.publish_policy", err)
                code, out, _ = _run_cli("--json", "list")
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(out)["ok"])
                code, out, err = _run_cli("add", "acme/sample", "--path", str(local), "--no-clone")
                self.assertEqual(code, 1, out)
                self.assertIn("publish_policy", err)
                self.assertEqual(_store(home)["acme-sample"]["publish_policy"], bad)

    def test_cli_publish_pr_exit_codes_and_json_placement(self):
        code, out, _ = _run_cli("publish-change", "--help")
        self.assertEqual(code, 0)
        self.assertIn("--expected-head-sha", out)
        code, _, err = _run_cli("publish-change", "acme/sample", "feat/x", "--expected-head-sha", "a" * 40,
                                "--title", "T", "--body", "b", "--body-file", "f")
        self.assertEqual(code, 2)
        self.assertIn("not allowed with", err)

        with isolated_hermes_home(stores=True) as home, _git_env():
            fx = PublishFixture(home)
            with mock.patch("factonio.repos._run_gh", PublishGh(head=fx.sha)):
                code, out, err = _run_cli("publish-change", "acme/sample", "feat/x", "--expected-head-sha", fx.base_sha,
                                          "--title", "T")
                self.assertEqual(code, 1)
                self.assertIn("Refused: HEAD drift", err)
                code, out, _ = _run_cli("--json", "publish-change", "acme/sample", "feat/x", "--expected-head-sha",
                                        fx.base_sha, "--title", "T")
                self.assertEqual(code, 1)
                self.assertTrue(json.loads(out)["refused"])
                self.assertIsNone(fx.origin_ref("feat/x"))

                code, out, _ = _run_cli("publish-change", "acme/sample", "feat/x", "--expected-head-sha", fx.sha,
                                        "--title", "T", "--draft", "--json", "--card-id", "t_c", "--workstream", "t-pub")
            self.assertEqual(code, 0, out)
            data = json.loads(out)
            self.assertEqual((data["published"], data["draft"], data["change_id"]), (True, True, 42))
            self.assertEqual(fx.origin_ref("feat/x"), fx.sha)
            row = [r for r in _publish_rows() if r["result"] == "published"][0]
            self.assertEqual((row["actor"], row["workstream"], row["card_id"]), ("cli", "t-pub", "t_c"))

            fx.verify(branch="feat/y")
            with mock.patch("factonio.repos._run_gh", PublishGh(head=fx.sha, number=43)):
                _git(fx.local, "branch", "feat/y", fx.sha)
                code, out, _ = _run_cli("publish-change", "acme-sample", "feat/y", "--expected-head-sha", fx.sha,
                                        "--title", "Y")
            self.assertEqual(code, 0, out)
            self.assertIn("Published change acme/sample#43", out)


# ---------------------------------------------------------------------------
# publish_policy: ask local-only delivery and local-branch verification targets
# ---------------------------------------------------------------------------


class TestCompletionContract(unittest.TestCase):
    def test_ask_forces_local_only_even_with_github_checks(self):
        from factonio.orchestrator import _completion_contract_for_repo

        base = {"repo": "acme/svc", "slug": "acme-svc"}
        with isolated_hermes_home(stores=True):
            for extra in ({"has_required_checks": True}, {"ci_contract": "github"},
                          {"ci_contract": "auto", "has_required_checks": True}):
                with self.subTest(**extra):
                    self.assertEqual(_completion_contract_for_repo({**base, **extra, "publish_policy": "ask"}), "local-only")
                    self.assertEqual(_completion_contract_for_repo({**base, **extra, "publish_policy": "auto"}), "acme/svc")
            self.assertEqual(_completion_contract_for_repo({**base, "publish_policy": "auto"}), "local-only")
            with self.assertRaisesRegex(ValueError, "publish_policy"):
                _completion_contract_for_repo({**base, "ci_contract": "github", "publish_policy": "sometimes"})

    def test_legacy_record_inherits_global_default(self):
        from factonio.config.config import save_settings
        from factonio.orchestrator import _completion_contract_for_repo

        legacy = {"repo": "acme/svc", "slug": "acme-svc", "ci_contract": "github"}
        with isolated_hermes_home(stores=True):
            self.assertEqual(_completion_contract_for_repo(legacy), "local-only")
            save_settings({"default_publish_policy": "auto"})
            self.assertEqual(_completion_contract_for_repo(legacy), "acme/svc")
            save_settings({"default_publish_policy": "ask"})
            self.assertEqual(_completion_contract_for_repo(legacy), "local-only")


class TestLocalOnlyImplementation(unittest.TestCase):
    SECTION = "## Local-Only Delivery (publish_policy: ask)"

    def _assert_local_only(self, body: str, base: str) -> None:
        self.assertIn("- Publish policy: `ask`", body)
        self.assertIn(self.SECTION, body)
        self.assertIn("Do NOT run `git push` and do NOT open a pull / merge request", body)
        self.assertIn("<= 40 lines", body)
        for key in ("`branch`", f"`base_branch` (`{base}`)", "`head_sha`", "`pr_title`", "`pr_body`"):
            self.assertIn(key, body)
        self.assertIn("factonio_publish_change", body)
        self.assertNotIn("/holdout", body)

    def test_start_workstream_direct_paths_under_ask(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="ask")
            _set_repo_field("acme-svc", ci_contract="github", has_required_checks=True)
            for kwargs in ({"mode": "bug", "skip_define": True}, {"mode": "quick"}):
                with self.subTest(**kwargs):
                    res = start_workstream("acme/svc", "Fix the widget", title=f"w {kwargs['mode']}", **kwargs)
                    self.assertEqual((res["phase"], res["publish_policy"]), ("build", "ask"))
                    self.assertEqual(res["completion_contract"], "local-only")
                    task = _get_task(res["task_id"])
                    self._assert_local_only(task.body, "main")
                    self.assertNotIn("as one PR against", task.body)
                    row = next(r for r in _trail_rows("start_workstream", res["workstream"]))
                    self.assertEqual(row["evidence"]["publish_policy"], "ask")
                    self.assertEqual(row["evidence"]["completion_contract"], "local-only")

    def test_start_workstream_auto_unchanged(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="auto")
            _set_repo_field("acme-svc", ci_contract="github")
            res = start_workstream("acme/svc", "Fix the widget", mode="quick")
            self.assertEqual((res["publish_policy"], res["completion_contract"]), ("auto", "acme/svc"))
            body = _get_task(res["task_id"]).body
            self.assertIn("- Publish policy: `auto`", body)
            self.assertIn("as one PR against `main`", body)
            self.assertNotIn(self.SECTION, body)
            define = start_workstream("acme/svc", "Add a feature", mode="feature", title="feat")
            self.assertEqual((define["phase"], define["publish_policy"]), ("define", "auto"))
            self.assertNotIn(self.SECTION, _get_task(define["task_id"]).body)

    def test_invalid_policy_fails_closed_before_any_card(self):
        from factonio.orchestrator import spawn_build_card, start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            _set_repo_field("acme-svc", publish_policy="sometimes")
            with self.assertRaisesRegex(ValueError, "publish_policy"):
                start_workstream("acme/svc", "Fix", mode="quick")
            with self.assertRaisesRegex(ValueError, "publish_policy"):
                spawn_build_card("acme/svc", "t-x", "Unit", "Do it")
            self.assertEqual(_task_count(), 0)

    def test_spawn_build_card_ask_auto_and_stacked(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="ask")
            _set_repo_field("acme-svc", has_required_checks=True)
            res = spawn_build_card("acme/svc", "t-ask", "Unit 1", "Do the thing")
            self.assertEqual((res["publish_policy"], res["completion_contract"]), ("ask", "local-only"))
            self._assert_local_only(_get_task(res["task_id"]).body, "main")
            row = _trail_rows("spawn_build", "t-ask")[0]
            self.assertEqual(row["evidence"]["publish_policy"], "ask")

            stacked = spawn_build_card("acme/svc", "t-ask", "Unit 2", "Next", base_branch="feat/base")
            body = _get_task(stacked["task_id"]).body
            self._assert_local_only(body, "feat/base")
            self.assertIn("## Stacked Change", body)
            self.assertNotIn("gh pr create --base", body)

            _set_repo_field("acme-svc", publish_policy="auto")
            auto = spawn_build_card("acme/svc", "t-auto", "Unit 1", "Do it", base_branch="feat/base")
            self.assertEqual((auto["publish_policy"], auto["completion_contract"]), ("auto", "acme/svc"))
            body = _get_task(auto["task_id"]).body
            self.assertIn("- Publish policy: `auto`", body)
            self.assertIn("gh pr create --base feat/base", body)
            self.assertNotIn(self.SECTION, body)


    def test_auto_build_cards_render_the_forge_create_command_and_ask_cards_never_do(self):
        from factonio.orchestrator import spawn_build_card, start_workstream
        from factonio.repos import add_repo
        from tests._harness_fixtures import _make_repo

        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="auto")
            for spec, name, kw in (("https://gitlab.com/grp/sub/app", "glsaas", {}),
                                   ("https://gitlab.internal:8443/grp/sub/self", "glself", {"forge": "gitlab"})):
                add_repo(spec, local_path=str(_make_repo(home / "dev", name)), clone=False, inspect_remote=False,
                         publish_policy="auto", **kw)
            _register(home, "local/loc", git_repo=True)
            current = '"$(git branch --show-current)"'
            expected = {
                "acme-svc": f"GH_HOST=github.com gh pr create --repo acme/svc --base main --head {current} --fill",
                "grp-sub-app": ("GITLAB_HOST=gitlab.com glab mr create --repo grp/sub/app --source-branch "
                                f"{current} --target-branch main --fill --yes"),
                "grp-sub-self": ("GITLAB_HOST=gitlab.internal:8443 glab mr create --repo grp/sub/self --source-branch "
                                 f"{current} --target-branch main --fill --yes"),
            }
            for slug, command in expected.items():
                with self.subTest(slug=slug):
                    _set_repo_field(slug, ci_contract="auto", has_required_checks=True)
                    built = spawn_build_card(slug, f"t-{slug}", "Unit 1", "Do it")
                    quick = start_workstream(slug, "Fix the widget", mode="quick", title=f"q {slug}")
                    for res in (built, quick):
                        body = _get_task(res["task_id"]).body
                        self.assertIn(f"```sh\n{command}\n```", body)
                        self.assertEqual(body.count("glab mr create"), int(slug != "acme-svc"))
                        self.assertNotIn(self.SECTION, body)
                    self.assertEqual(built["completion_contract"], "acme/svc" if slug == "acme-svc" else "local-only")
            for slug in ("grp-sub-app", "local-loc"):
                with self.subTest(slug=slug, policy="ask"):
                    if slug != "local-loc":
                        _set_repo_field(slug, publish_policy="ask")
                    body = _get_task(spawn_build_card(slug, f"t-ask-{slug}", "Unit 1", "Do it")["task_id"]).body
                    self._assert_local_only(body, "main")
                    for command in ("glab mr create", "gh pr create", "Change Publication"):
                        self.assertNotIn(command, body)

class TestLocalVerifyTargetValidation(unittest.TestCase):
    def test_fail_closed_inputs_create_nothing(self):
        from factonio.orchestrator import spawn_verification_pair

        bad_cases = [
            ({}, "pr_number .*or branch"),
            ({"pr_number": 3, "branch": "feat/x", "head_sha": SHA}, "not both"),
            ({"branch": "feat/x"}, "head_sha"),
            ({"branch": "feat/x", "head_sha": "abc1234"}, "head_sha"),
            ({"branch": "feat/x", "head_sha": "g" * 40}, "head_sha"),
            ({"branch": "feat/x", "head_sha": SHA + "0"}, "head_sha"),
            ({"branch": "main", "head_sha": SHA}, "must differ"),
            ({"branch": "dev", "base_branch": "dev", "head_sha": SHA}, "must differ"),
            ({"branch": "", "head_sha": SHA}, "branch"),
            ({"branch": "  ", "head_sha": SHA}, "branch"),
            ({"branch": "@", "head_sha": SHA}, "branch"),
            ({"branch": "HEAD", "head_sha": SHA}, "branch"),
            ({"branch": "main~1", "head_sha": SHA}, "branch"),
            ({"branch": "x@{-1}", "head_sha": SHA}, "branch"),
            ({"branch": "a..b", "head_sha": SHA}, "branch"),
            ({"branch": "-x", "head_sha": SHA}, "branch"),
            ({"branch": "feat x", "head_sha": SHA}, "branch"),
            ({"branch": "feat\x00x", "head_sha": SHA}, "branch"),
            ({"branch": "feat\x07x", "head_sha": SHA}, "branch"),
            ({"branch": "feat\ud800x", "head_sha": SHA}, "branch"),
            ({"branch": "feat`x", "head_sha": SHA}, "backtick"),
            ({"branch": "feat.lock", "head_sha": SHA}, "branch"),
            ({"branch": 7, "head_sha": SHA}, "branch"),
            ({"branch": "feat/x", "base_branch": "@", "head_sha": SHA}, "base_branch"),
            ({"branch": "feat/x", "base_branch": "", "head_sha": SHA}, "base_branch"),
            ({"branch": "feat/x", "base_branch": "ma\nin", "head_sha": SHA}, "base_branch"),
            ({"pr_number": 3, "base_branch": "main"}, "base_branch"),
            ({"pr_number": 0}, "pr_number"),
            ({"pr_number": True}, "pr_number"),
            ({"pr_number": "x"}, "pr_number"),
        ]
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for kwargs, pattern in bad_cases:
                with self.subTest(kwargs=kwargs):
                    with self.assertRaisesRegex(ValueError, pattern):
                        spawn_verification_pair("acme/svc", "t-bad", **kwargs)
                    with self.assertRaisesRegex(ValueError, pattern):
                        spawn_verification_pair("acme/svc", "t-bad", rigor="high", panel_models=TWO_VENDORS, **kwargs)
            self.assertEqual(_task_count(), 0)
            self.assertEqual(_trail_rows("spawn_verify"), [])

    def test_tool_passes_raw_inputs_and_schema(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            tool = _tools()["factonio_spawn_verify"]
            params = tool["schema"]["parameters"]
            self.assertEqual(params["required"], ["repo", "workstream"])
            for key in ("change_id", "branch", "base_branch", "head_sha"):
                self.assertIn(key, params["properties"])
            handler = tool["handler"]
            for args in (
                {}, {"change_id": 2, "branch": "feat/x", "head_sha": SHA}, {"branch": "feat/x"},
                {"branch": "feat/x", "head_sha": SHA[:12]}, {"branch": "main", "head_sha": SHA},
                {"branch": None, "head_sha": SHA}, {"change_id": True}, {"change_id": 2.5},
                {"branch": "feat/x", "head_sha": SHA, "base_branch": "HEAD"},
            ):
                with self.subTest(args=args):
                    out = json.loads(handler({"repo": "acme/svc", "workstream": "t-tool", **args}))
                    self.assertFalse(out["ok"], out)
            self.assertEqual(_task_count(), 0)
            ok = json.loads(handler({"repo": "acme/svc", "workstream": "t-tool", "branch": "feat/x", "head_sha": SHA.upper()}))
            self.assertTrue(ok["ok"], ok)
            self.assertEqual((ok["target_mode"], ok["branch"], ok["base_branch"]), ("local", "feat/x", "main"))
            self.assertEqual((ok["head_sha"], ok["pr_number"]), (SHA, None))
            pr = json.loads(handler({"repo": "acme/svc", "workstream": "t-tool", "change_id": 4}))
            self.assertEqual((pr["target_mode"], pr["pr_number"], pr["branch"]), ("pr", 4, None))


class TestLocalVerifyCards(unittest.TestCase):
    def test_standard_local_pair_content_barrier_and_harness(self):
        from factonio.harness import bootstrap_verify_harness
        from factonio.orchestrator import holdout_dir_path, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo = _register(home, git_repo=True)
            bootstrap_verify_harness("acme/svc")
            res = spawn_verification_pair(
                "acme/svc", "t-loc", branch="feat/x", base_branch="develop", head_sha=SHA256,
                impl_card_id=None, run_hint="python3 -m unittest",
            )
            self.assertEqual((res["target_mode"], res["pr_number"], res["rigor"]), ("local", None, "standard"))
            self.assertEqual((res["branch"], res["base_branch"], res["head_sha"]), ("feat/x", "develop", SHA256))
            self.assertTrue(res["harness_present"])
            diff, bb = _get_task(res["verify_code_task_id"]), _get_task(res["verify_behavior_task_id"])
            self.assertEqual(diff.title, "[verify:code] acme/svc@feat/x")
            self.assertEqual(bb.title, "[verify:behavior] acme/svc@feat/x")
            stamp = f"- Local branch target: `feat/x` (base=`develop`, head=`{SHA256}`)"
            holdout = str(holdout_dir_path("t-loc"))
            for task in (diff, bb):
                self.assertIn(stamp, task.body)
                self.assertIn(f"- Expected HEAD SHA: `{SHA256}`", task.body)
                self.assertNotIn("acme/svc#", task.body)
                self.assertEqual(task.workspace_kind, "scratch")

            self.assertEqual(diff.skills, ["factonio:verify-code"])
            self.assertIn(f"```sh\ngit -C {repo} rev-parse refs/heads/feat/x\n```", diff.body)
            self.assertIn(f"git -C {repo} fetch origin develop\ngit -C {repo} diff origin/develop...{SHA256}\n", diff.body)
            self.assertIn(f"git -C {repo} diff refs/heads/develop...{SHA256}\n", diff.body)
            self.assertIn("`origin/develop`", diff.body)
            self.assertIn("`refs/heads/develop`", diff.body)
            self.assertIn("skip the forge diff, `factonio_change_gate`", diff.body)
            self.assertNotIn("gh pr diff feat", diff.body)
            self.assertNotIn(holdout, diff.body)
            self.assertNotIn(".factonio", diff.body)
            self.assertIn("Do not inspect any `holdout/` directory", diff.body)

            self.assertEqual(bb.skills, ["factonio:verify-behavior"])
            self.assertIn(
                f"```sh\ngit clone --no-hardlinks {repo} app && cd app && git checkout --detach {SHA256}\n```", bb.body
            )
            self.assertIn("`git rev-parse HEAD`", bb.body)
            self.assertIn(holdout, bb.body)
            self.assertIn("## Repo Verification Harness", bb.body)
            self.assertIn(str(repo / ".factonio" / "verify.md"), bb.body)
            self.assertIn(f"fresh checkout of `{SHA256}`", bb.body)
            self.assertIn("NEVER run `git diff`", bb.body)
            self.assertIn("NEVER read implementation source code", bb.body)
            self.assertNotIn("gh pr diff", bb.body)
            self.assertIn("python3 -m unittest", bb.body)

            row = _trail_rows("spawn_verify", "t-loc")[0]
            ev = row["evidence"]
            self.assertEqual((ev["target_mode"], ev["branch"], ev["base_branch"], ev["head_sha"]),
                             ("local", "feat/x", "develop", SHA256))
            self.assertIsNone(ev["pr_number"])
            self.assertIn("feat/x", row["why"])

    def test_pr_target_unchanged(self):
        from factonio.orchestrator import spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = spawn_verification_pair("acme/svc", "t-pr", 5, head_sha=SHA)
            self.assertEqual((res["target_mode"], res["pr_number"], res["branch"], res["base_branch"]), ("pr", 5, None, None))
            diff = _get_task(res["verify_code_task_id"])
            self.assertEqual(diff.title, "[verify:code] acme/svc#5")
            self.assertIn("gh pr diff 5 --repo acme/svc", diff.body)
            self.assertNotIn("Local branch target", diff.body)

    def test_high_rigor_local_panel(self):
        from factonio.harness import bootstrap_verify_harness
        from factonio.orchestrator import holdout_dir_path, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            repo = _register(home, git_repo=True)
            bootstrap_verify_harness("acme/svc")
            with self.assertRaisesRegex(ValueError, "single vendor family"):
                spawn_verification_pair(
                    "acme/svc", "t-hl", branch="feat/x", head_sha=SHA, rigor="high",
                    panel_models=["anthropic/claude-opus-4-6", "anthropic/claude-sonnet-4-6"],
                )
            self.assertEqual(_task_count(), 0)
            res = spawn_verification_pair(
                "acme/svc", "t-hl", branch="feat/x", head_sha=SHA, rigor="high", panel_models=TWO_VENDORS,
            )
            self.assertEqual((res["rigor"], res["target_mode"], res["pr_number"]), ("high", "local", None))
            panel = res["panel"]
            self.assertEqual(panel["vendors"], ["anthropic", "openai"])
            self.assertEqual(_task_count(), 4)
            holdout = str(holdout_dir_path("t-hl"))
            for lane in panel["lanes"]:
                diff, bb = _get_task(lane["verify_code_task_id"]), _get_task(lane["verify_behavior_task_id"])
                with self.subTest(vendor=lane["vendor"]):
                    self.assertEqual(diff.title, f"[verify:code] acme/svc@feat/x [panel:{lane['vendor']}]")
                    self.assertEqual(bb.title, f"[verify:behavior] acme/svc@feat/x [panel:{lane['vendor']}]")
                    for task in (diff, bb):
                        self.assertIn(f"Verification panel: `{panel['panel_id']}`", task.body)
                        self.assertIn(f"- Local branch target: `feat/x` (base=`main`, head=`{SHA}`)", task.body)
                        self.assertIn("## Verification Panel Lane", task.body)
                    self.assertNotIn(holdout, diff.body)
                    self.assertIn(f"git -C {repo} diff origin/main...{SHA}", diff.body)
                    self.assertIn(holdout, bb.body)
                    self.assertIn("## Repo Verification Harness", bb.body)
                    self.assertIn("--no-hardlinks", bb.body)
            ev = _trail_rows("spawn_verify", "t-hl")[0]["evidence"]
            self.assertEqual((ev["panel_id"], ev["target_mode"], ev["branch"], ev["head_sha"]),
                             (panel["panel_id"], "local", "feat/x", SHA))

    def test_generated_commands_are_shell_quoted_and_execute_exactly(self):
        import re as _re
        import shlex

        from factonio.orchestrator import spawn_verification_pair
        from factonio.repos import add_repo

        fences = _re.compile(r"^```sh\n(.*?)\n```$", _re.MULTILINE | _re.DOTALL)
        with isolated_hermes_home(stores=True) as home, _git_env():
            root = home / "dir with spaces" / "it's $HOME;x"
            repo = root / "svc repo"
            repo.mkdir(parents=True)
            _git(repo, "init", "-q", "-b", "main")
            (repo / "a.txt").write_text("a\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "init")
            base = "base|touch${IFS}pwned-base"
            branch = "feat/x$(touch${IFS}pwned-sub);touch${IFS}pwned-semi"
            for name in (base, branch):
                subprocess.run(["git", "check-ref-format", "--branch", name], check=True, capture_output=True)
            _git(repo, "branch", base)
            _git(repo, "checkout", "-q", "-b", branch)
            (repo / "b.txt").write_text("b\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "feature")
            sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "remote", "add", "origin", str(repo))
            add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False)

            res = spawn_verification_pair("acme/svc", "t-sh", branch=branch, base_branch=base, head_sha=sha)
            diff_body = _get_task(res["verify_code_task_id"]).body
            bb_body = _get_task(res["verify_behavior_task_id"]).body
            diff_cmds, bb_cmds = fences.findall(diff_body), fences.findall(bb_body)
            self.assertEqual(len(diff_cmds), 3, diff_body)
            self.assertEqual(len(bb_cmds), 1, bb_body)
            q = shlex.quote
            self.assertEqual(diff_cmds[0], f"git -C {q(str(repo))} rev-parse {q('refs/heads/' + branch)}")

            scratch = home / "scratch dir"
            scratch.mkdir()

            def sh(cmd: str) -> subprocess.CompletedProcess:
                return subprocess.run(["sh", "-c", cmd], cwd=str(scratch), capture_output=True, text=True, check=False)

            proc = sh(diff_cmds[0])
            self.assertEqual((proc.returncode, proc.stdout.strip()), (0, sha), proc.stderr)
            expected_remote = subprocess.run(
                ["git", "-C", str(repo), "diff", f"refs/heads/{base}...{sha}"], capture_output=True, text=True, check=True
            ).stdout
            self.assertIn("b.txt", expected_remote)
            proc = sh(diff_cmds[1])
            self.assertEqual((proc.returncode, proc.stdout), (0, expected_remote), proc.stderr)
            self.assertEqual(_git(repo, "rev-parse", f"refs/remotes/origin/{base}"), _git(repo, "rev-parse", f"refs/heads/{base}"))
            proc = sh(diff_cmds[2])
            self.assertEqual((proc.returncode, proc.stdout), (0, expected_remote), proc.stderr)
            proc = sh(bb_cmds[0] + " && git rev-parse HEAD")
            self.assertEqual((proc.returncode, proc.stdout.strip()), (0, sha), proc.stderr)
            self.assertTrue((scratch / "app" / "b.txt").is_file())

            planted = list(home.rglob("pwned*")) + list(Path.cwd().glob("pwned*"))
            self.assertEqual(planted, [])

    def test_blackbox_checkout_command_isolates_unpushed_worktree_commit(self):
        with tempfile.TemporaryDirectory() as tmp, _git_env():
            root = Path(tmp)
            main = root / "main"
            main.mkdir()
            _git(main, "init", "-q", "-b", "main")
            (main / "a.txt").write_text("a\n", encoding="utf-8")
            _git(main, "add", "-A")
            _git(main, "commit", "-q", "-m", "init")
            wt = root / "wt"
            _git(main, "worktree", "add", "-q", "-b", "feat/local-only", str(wt))
            (wt / "b.txt").write_text("b\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-q", "-m", "feature")
            sha = _git(wt, "rev-parse", "HEAD")
            self.assertEqual(_git(main, "rev-parse", "refs/heads/feat/local-only"), sha)
            scratch = root / "scratch"
            scratch.mkdir()
            cmd = f"git clone -q --no-hardlinks {main} app && cd app && git checkout -q --detach {sha} && git rev-parse HEAD"
            proc = subprocess.run(["sh", "-c", cmd], cwd=str(scratch), capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), sha)
            self.assertTrue((scratch / "app" / "b.txt").is_file())
            self.assertEqual(_git(main, "rev-parse", "HEAD"), _git(main, "rev-parse", "refs/heads/main"))


class TestLocalTargetMetrics(unittest.TestCase):
    def test_extract_local_target(self):
        from factonio.metrics import _extract_local_target

        body = (
            "## Factonio Diff Verification Card (local branch target)\n- Repository: `acme/svc` (`/x`)\n"
            f"- Local branch target: `feat/x#12` (base=`main`, head=`{SHA}`)\n"
        )
        got = _extract_local_target({"body": body}, [])
        self.assertEqual(got, {"repo": "acme/svc", "branch": "feat/x#12", "base_branch": "main", "head_sha": SHA,
                               "source": "card"})
        meta = {"metadata": json.dumps({"branch": "feat/y", "base_branch": "main", "head_sha": SHA.upper(),
                                        "repo": "acme/svc", "pr_title": "t"})}
        got = _extract_local_target({"body": "impl"}, [meta])
        self.assertEqual((got["branch"], got["head_sha"], got["source"]), ("feat/y", SHA, "metadata"))
        self.assertEqual(_extract_local_target({"body": body}, [meta])["source"], "card")
        for bad in (
            {"branch": "feat/y", "head_sha": "abc"},
            {"branch": "feat/y"},
            {"branch": "", "head_sha": SHA},
            {"branch": "feat y", "head_sha": SHA},
            {"branch": "feat/y", "head_sha": SHA, "pr_number": 3},
            {"branch": "feat/y", "head_sha": SHA, "published_pr": "https://github.com/a/b/pull/3"},
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(_extract_local_target({"body": ""}, [{"metadata": json.dumps(bad)}]))
        self.assertIsNone(_extract_local_target({"body": "- Local branch target: `x` (base=`m`, head=`abc`)"}, []))

    def test_panel_branch_filter_consensus_trail_and_cli(self):
        from factonio import trail
        from factonio.metrics import thread_cards
        from factonio.orchestrator import evaluate_verification_panel, spawn_verification_pair, workstream_status

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            pr_panel = spawn_verification_pair("acme/svc", "t-lp", 9, rigor="high", panel_models=TWO_VENDORS)
            loc = spawn_verification_pair(
                "acme/svc", "t-lp", branch="feat/x#12", head_sha=SHA, rigor="high", panel_models=TWO_VENDORS,
            )
            other = spawn_verification_pair(
                "acme/svc", "t-lp", branch="feat/other", head_sha=SHA256, rigor="high", panel_models=TWO_VENDORS,
            )
            pid = loc["panel"]["panel_id"]
            ev = evaluate_verification_panel(workstream="t-lp", branch="feat/x#12", record_trail=False)
            self.assertTrue(ev["ok"], ev)
            self.assertEqual((ev["panel_id"], ev["consensus"], ev["pr"]), (pid, "pending", None))
            self.assertEqual(ev["local_target"]["branch"], "feat/x#12")
            self.assertEqual(ev["local_target"]["head_sha"], SHA)
            self.assertEqual(ev["other_panel_ids"], [])
            for lane in ev["lanes"]:
                self.assertIsNone(lane["pr"])
                self.assertEqual(lane["local_target"]["repo"], "acme/svc")

            by_pr = evaluate_verification_panel(workstream="t-lp", pr_number=9, record_trail=False)
            self.assertEqual(by_pr["panel_id"], pr_panel["panel"]["panel_id"])
            self.assertIsNone(by_pr["local_target"])
            missing = evaluate_verification_panel(branch="nope", record_trail=False)
            self.assertFalse(missing["ok"])
            self.assertIn("branch=nope", missing["error"])
            with self.assertRaisesRegex(ValueError, "not both"):
                evaluate_verification_panel(pr_number=9, branch="feat/x#12")
            with self.assertRaisesRegex(ValueError, "branch"):
                evaluate_verification_panel(branch="  ")

            for lane in loc["panel"]["lanes"]:
                _complete(lane["verify_code_task_id"], "pass", branch="feat/x#12", head_sha=SHA)
                _complete(lane["verify_behavior_task_id"], "pass", scenarios_run=2)
            ev = evaluate_verification_panel(branch="feat/x#12")
            self.assertEqual((ev["consensus"], ev["merge_allowed"], ev["recorded"]), ("pass", True, True))
            rows = _trail_rows("verify_panel_consensus", "t-lp")
            self.assertEqual(len(rows), 1)
            evidence = rows[0]["evidence"]
            self.assertEqual((evidence["panel_id"], evidence["branch"], evidence["base_branch"], evidence["head_sha"]),
                             (pid, "feat/x#12", "main", SHA))
            self.assertIsNone(evidence["pr_number"])
            self.assertEqual(rows[0]["repo_slug"], "acme-svc")
            audit = trail.audit_trail_evidence(workstream="t-lp")
            self.assertTrue(audit["clean"], audit["findings"])
            self.assertFalse(evaluate_verification_panel(branch="feat/x#12")["recorded"])

            for lane in other["panel"]["lanes"]:
                _complete(lane["verify_code_task_id"], "reject", findings=["bad"])
            rej = evaluate_verification_panel(branch="feat/other")
            self.assertEqual((rej["consensus"], rej["merge_allowed"]), ("reject", False))
            # A rejected local panel is a real open escalation, never weak evidence.
            findings = trail.audit_trail_evidence(workstream="t-lp")["findings"]
            self.assertEqual([(f["kind"], f["result"]) for f in findings], [("unclosed_escalation", "reject")])
            self.assertEqual(_trail_rows("verify_panel_consensus", "t-lp")[0]["evidence"]["branch"], "feat/other")

            tools = _tools()
            props = tools["factonio_evaluate_panel"]["schema"]["parameters"]["properties"]
            self.assertEqual(props["branch"]["type"], "string")
            out = json.loads(tools["factonio_evaluate_panel"]["handler"]({"branch": "feat/x#12", "record": False}))
            self.assertTrue(out["ok"], out)
            self.assertEqual((out["panel_id"], out["consensus"]), (pid, "pass"))
            self.assertFalse(json.loads(tools["factonio_evaluate_panel"]["handler"]({"branch": "zzz"}))["ok"])

            cards = {c["id"]: c for c in thread_cards(home / "kanban.db", workstream="t-lp")["cards"]}
            card = cards[loc["verify_code_task_id"]]
            self.assertIsNone(card["pr"])
            self.assertEqual((card["local_target"]["branch"], card["local_target"]["source"]), ("feat/x#12", "card"))
            self.assertIsNone(cards[pr_panel["verify_code_task_id"]]["local_target"])
            self.assertEqual(cards[pr_panel["verify_code_task_id"]]["pr"]["number"], 9)

            status = workstream_status(workstream="t-lp")
            self.assertEqual(status["settings_publish_policy"], "ask")
            panels = {p["panel_id"]: p for p in status["panels"]}
            self.assertEqual(panels[pid]["local_target"]["branch"], "feat/x#12")

            run = _cli()
            code, text, _ = run("panel", "--branch", "feat/x#12")
            self.assertEqual(code, 0)
            self.assertIn(f"PASS: Verification Panel {pid} acme/svc@feat/x#12 (merge allowed)", text)
            self.assertIn(f"Local target: feat/x#12 (base main) at {SHA}", text)
            code, text, _ = run("panel", "--branch", "feat/x#12", "--json")
            self.assertEqual((code, json.loads(text)["panel_id"]), (0, pid))
            code, _, err = run("panel", "--branch", "missing")
            self.assertEqual(code, 1)
            self.assertIn("No verification panel", err)
            code, _, err = run("panel", "--change", "9", "--branch", "feat/x#12")
            self.assertEqual(code, 1)
            self.assertIn("not both", err)

            code, text, _ = run("status", "--workstream", "t-lp")
            self.assertEqual(code, 0)
            self.assertIn("[acme/svc@feat/x#12]", text)
            self.assertIn("[acme/svc#9]", text)
            self.assertIn(f"Panel {pid}: pass (4/4 lanes done) [acme/svc@feat/x#12]", text)
            self.assertIn("Merge method (default_merge_method): squash", text)
            code, text, _ = run("--json", "status", "--workstream", "t-lp")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["settings_publish_policy"], "ask")

    def test_pr_panel_worker_metadata_never_shadows_local_branch_panel(self):
        from factonio.metrics import load_panel_lanes, thread_cards
        from factonio.orchestrator import evaluate_verification_panel, spawn_verification_pair

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            loc = spawn_verification_pair(
                "acme/svc", "t-sh2", branch="feat/x", head_sha=SHA, rigor="high", panel_models=TWO_VENDORS,
            )
            for lane in loc["panel"]["lanes"]:
                _complete(lane["verify_code_task_id"], "pass", branch="feat/x", head_sha=SHA)
                _complete(lane["verify_behavior_task_id"], "pass", scenarios_run=1)
            pr = spawn_verification_pair("acme/svc", "t-sh2", 9, head_sha=SHA, rigor="high", panel_models=TWO_VENDORS)
            leaked = pr["panel"]["lanes"][0]["verify_code_task_id"]
            _complete(leaked, "pass", branch="feat/x", head_sha=SHA)

            ev = evaluate_verification_panel(workstream="t-sh2", branch="feat/x", record_trail=False)
            self.assertTrue(ev["ok"], ev)
            self.assertEqual((ev["panel_id"], ev["consensus"], ev["pr"]), (loc["panel"]["panel_id"], "pass", None))
            self.assertEqual(ev["missing_lane_ids"], [])

            grouped = load_panel_lanes(home / "kanban.db", workstream="t-sh2")
            pr_lanes = grouped[pr["panel"]["panel_id"]]
            self.assertEqual(len(pr_lanes), 4)
            for lane in pr_lanes:
                self.assertEqual(lane["pr"]["number"], 9)
                self.assertIsNone(lane["local_target"])
            self.assertEqual(
                set(load_panel_lanes(home / "kanban.db", workstream="t-sh2", branch="feat/x")), {loc["panel"]["panel_id"]}
            )
            card = next(c for c in thread_cards(home / "kanban.db", workstream="t-sh2")["cards"] if c["id"] == leaked)
            self.assertEqual((card["pr"]["number"], card["local_target"]), (9, None))

    def test_newer_published_run_hides_stale_local_target(self):
        from factonio.metrics import _card_targets, _extract_local_target

        task = {"title": "[implement] Unit", "body": "impl", "skills": json.dumps(["factonio:implement"])}
        run1 = {"metadata": json.dumps({"branch": "feat/x", "base_branch": "main", "head_sha": SHA, "repo": "acme/svc"})}
        for run2_meta in (
            {"pr_number": 9, "repo": "acme/svc", "head_sha": SHA256},
            {"published_pr": "https://github.com/acme/svc/pull/9", "branch": "feat/x", "head_sha": SHA256},
            {"pr_url": "https://github.com/acme/svc/pull/9"},
        ):
            with self.subTest(run2=run2_meta):
                runs = [run1, {"metadata": json.dumps(run2_meta)}]
                self.assertIsNone(_extract_local_target(task, runs))
                pr, local = _card_targets(task, runs)
                self.assertEqual((pr["repo"], pr["number"]), ("acme/svc", 9))
                self.assertIsNone(local)
        pr, local = _card_targets(task, [run1])
        self.assertIsNone(pr)
        self.assertEqual((local["branch"], local["source"]), ("feat/x", "metadata"))

    def _assert_local_handoff_wins(self, home: Path, workstream: str, task_id: str, branch: str, phantom: str) -> None:
        from factonio.metrics import thread_cards
        from factonio.orchestrator import workstream_status

        _complete(task_id, None, branch=branch, base_branch="main", head_sha=SHA,
                  pr_title="Fix widget", pr_body="## Why\nx", repo="acme/svc")
        want = {"repo": "acme/svc", "branch": branch, "base_branch": "main", "head_sha": SHA, "source": "metadata",
                "pr_title": "Fix widget", "pr_body": "## Why\nx"}
        card = next(c for c in thread_cards(home / "kanban.db", workstream=workstream)["cards"] if c["id"] == task_id)
        self.assertIsNone(card["pr"])
        self.assertEqual(card["local_target"], want)
        status_card = next(c for c in workstream_status(workstream=workstream)["cards"] if c["id"] == task_id)
        self.assertIsNone(status_card["pr"])
        self.assertEqual(status_card["local_target"], want)
        code, text, err = _cli()("status", "--workstream", workstream)
        self.assertEqual(code, 0, err)
        self.assertIn(f"[acme/svc@{branch}]", text)
        self.assertNotIn(phantom, text)

    def test_structured_local_handoff_beats_issue_ref_in_body(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="ask")
            res = start_workstream("acme/svc", "Fix widget", mode="quick", issue_number=42)
            self.assertIn("- GitHub Issue: acme/svc#42", _get_task(res["task_id"]).body)
            self._assert_local_handoff_wins(home, res["workstream"], res["task_id"], "factonio/fix-42", "[acme/svc#42]")

    def test_structured_local_handoff_beats_stack_parent_pr_in_body(self):
        from factonio.orchestrator import spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="ask")
            res = spawn_build_card("acme/svc", "t-stk", "Unit 2", "Next", base_branch="feat/u1",
                                            stack_parent_pr=12)
            self.assertIn("- Stack parent Change: `acme/svc#12`", _get_task(res["task_id"]).body)
            self._assert_local_handoff_wins(home, "t-stk", res["task_id"], "factonio/u2", "[acme/svc#12]")

    def test_body_pr_ref_fallback_only_without_structured_target(self):
        from factonio.metrics import _card_targets

        task = {"title": "[implement] Unit", "body": "- GitHub Issue: acme/svc#42",
                "skills": json.dumps(["factonio:implement"])}
        local_run = {"metadata": json.dumps({"branch": "feat/x", "head_sha": SHA, "repo": "acme/svc"})}
        pr_run = {"metadata": json.dumps({"pr_number": 7, "repo": "acme/svc"})}
        pr, local = _card_targets(task, [])
        self.assertEqual((pr["number"], local), (42, None))
        pr, local = _card_targets(task, [{"metadata": json.dumps({"summary_only": True})}])
        self.assertEqual((pr["number"], local), (42, None))
        pr, local = _card_targets(task, [local_run])
        self.assertEqual((pr, local["branch"]), (None, "feat/x"))
        pr, local = _card_targets(task, [local_run, pr_run])
        self.assertEqual((pr["number"], local), (7, None))
        pr, local = _card_targets(task, [pr_run, local_run])
        self.assertEqual((pr, local["branch"]), (None, "feat/x"))

    def test_status_json_after_subcommand(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="ask")
            run = _cli()
            for argv in (("status", "--workstream", "t-js", "--json"), ("--json", "status", "--workstream", "t-js")):
                with self.subTest(argv=argv):
                    code, text, err = run(*argv)
                    self.assertEqual(code, 0, err)
                    payload = json.loads(text)
                    self.assertEqual(payload["settings_publish_policy"], "ask")
                    self.assertEqual(payload["settings_merge_policy"], "ask")
                    self.assertEqual(payload["settings_merge_method"], "squash")

    def test_implementation_handoff_local_target_and_settings_policy(self):
        from factonio.config.config import save_settings
        from factonio.metrics import thread_cards
        from factonio.orchestrator import spawn_build_card, workstream_status

        with isolated_hermes_home(stores=True) as home:
            _register(home, publish_policy="ask")
            impl = spawn_build_card("acme/svc", "t-hand", "Unit", "Do it")
            _complete(impl["task_id"], None, branch="factonio/t_1", base_branch="main", head_sha=SHA,
                      pr_title="Add x", pr_body="## Why\nx", repo="acme/svc")
            card = next(c for c in thread_cards(home / "kanban.db", workstream="t-hand")["cards"] if c["id"] == impl["task_id"])
            self.assertEqual(card["local_target"], {"repo": "acme/svc", "branch": "factonio/t_1", "base_branch": "main",
                                                    "head_sha": SHA, "source": "metadata",
                                                    "pr_title": "Add x", "pr_body": "## Why\nx"})
            self.assertIsNone(card["pr"])
            run = _cli()
            code, text, _ = run("status", "--workstream", "t-hand")
            self.assertIn("[acme/svc@factonio/t_1]", text)

            save_settings({"default_publish_policy": "ask"})
            self.assertEqual(workstream_status(workstream="t-hand")["settings_publish_policy"], "ask")
            tool = json.loads(_tools()["factonio_status"]["handler"]({"workstream": "t-hand"}))
            self.assertEqual(tool["settings_publish_policy"], "ask")
            save_settings({"default_publish_policy": "bogus"})
            status = workstream_status(workstream="t-hand")
            self.assertIsNone(status["settings_publish_policy"])
            self.assertIn("default_publish_policy", status["settings_publish_policy_error"])


class TestPublishPromotionAndGateKick(unittest.TestCase):
    """A published local branch promotes to its Change on `GET /cards` (read-only overlay, fail closed), and a
    successful `POST /publish-change` kicks a non-blocking Merge Gate refresh without changing its response."""

    def _cards(self, client: Any, ws: str) -> list[dict]:
        r = client.get(f"/api/plugins/factonio/cards?workstream={ws}")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["cards"]

    def test_promotion_fails_closed_then_promotes_every_lane_without_writing_kanban(self):
        import hashlib

        from factonio import trail
        from tests import test_publish_promote_and_trail_path_scrub as fx

        good = {"repo": fx.REPO, "branch": fx.BRANCH, "base_branch": "main", "head_sha": fx.SHA,
                "change_id": fx.CHANGE_ID, "url": f"https://github.com/{fx.REPO}/pull/{fx.CHANGE_ID}"}
        bad = [{"result": "refused"}, {"change_id": "42"}, {"change_id": True}, {"change_id": 0}, {"change_id": 4.2},
               {"head_sha": fx.OTHER_SHA}, {"head_sha": "a" * 12}, {"repo": "acme/web"}, {"repo": "../x"},
               {"branch": "feat/other"}, {"base_branch": "dev"}]
        with isolated_hermes_home(stores=True) as home:
            fx._register(home)
            fx._insert_verified_local_unit(home / "kanban.db")
            mod = fx._load_plugin_api("factonio_publish_promote_matrix")
            client = fx._client(mod)
            superseded = trail.log_decision("publish_change", workstream=fx.WS, why="x", evidence=good, result="published")
            trail.log_decision("note", workstream=fx.WS, why="retracted", supersedes_id=superseded["id"])
            for over in bad:
                ev = {k: v for k, v in {**good, **over}.items() if k != "result"}
                trail.log_decision("publish_change", workstream=fx.WS, why="bad", evidence=ev,
                                   result=over.get("result", "published"))
            digest = hashlib.sha256((home / "kanban.db").read_bytes()).hexdigest()
            with mock.patch.object(mod._repos, "kick_gate_refresh_if_due") as kick:
                cards = self._cards(client, fx.WS)
                self.assertEqual([(c["pr"], c["local_target"] is not None) for c in cards], [(None, True)] * 3)
                kick.assert_called_once_with([])
                trail.log_decision("publish_change", workstream="", why="cli", evidence=good, result="published")
                cards = self._cards(client, fx.WS)
            self.assertEqual({(c["pr"]["number"], c["pr"]["published"], c["change"]["change_id"]) for c in cards},
                             {(fx.CHANGE_ID, True, fx.CHANGE_ID)})
            self.assertTrue(all(c["local_target"]["branch"] == fx.BRANCH for c in cards))
            self.assertEqual([(t["change_id"], t["head_sha"], t["merged"]) for t in kick.call_args.args[0]],
                             [(fx.CHANGE_ID, fx.SHA, False)])
            self.assertEqual(hashlib.sha256((home / "kanban.db").read_bytes()).hexdigest(), digest)

    @staticmethod
    def _insert_round(db_path: Path, tag: str, sha: str, branch: str, offset: int) -> None:
        """A second done local Build at ``(branch, sha)`` plus passing Code / Behavior lanes stamped on that head."""
        from hermes_cli.kanban_db_connect import connect_closing
        from tests import test_publish_promote_and_trail_path_scrub as fx

        stamp = (f"- Repository: `{fx.REPO}`\n- Local branch target: `{branch}` (base=`main`, head=`{sha}`)\n"
                 "- Change: none (unpublished local branch; publish later with `factonio_publish_change`)\n")
        rows = [(f"t_{tag}_build", "build", "", {"repo": fx.REPO, "branch": branch, "base_branch": "main",
                                                  "head_sha": sha}),
                (f"t_{tag}_code", "verify-code", f"## Factonio Code Check Card\n{stamp}", {"verdict": "pass"}),
                (f"t_{tag}_beh", "verify-behavior", f"## Factonio Behavior Check Card\n{stamp}", {"verdict": "pass"})]
        base = time.time() - 1000 + offset
        with connect_closing(db_path=db_path) as conn:
            for i, (tid, skill, body, meta) in enumerate(rows):
                conn.execute(
                    "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at,"
                    " started_at, completed_at, body) VALUES (?, ?, 'factonio', 'done', ?, ?, ?, ?, ?, ?, ?)",
                    (tid, f"[{skill}] {branch}", fx.WS, fx.SESSION, json.dumps([f"factonio:{skill}"]), base + i,
                     base + i, base + i + 5, body))
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                    " VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                    (tid, base + i, base + i + 5, json.dumps(meta)))
                if i:
                    conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (rows[0][0], tid))
            conn.commit()

    def test_only_the_newest_verified_round_of_a_branch_asks_to_publish(self):
        from factonio import trail
        from tests import test_publish_promote_and_trail_path_scrub as fx

        def publish(sha: str, branch: str = fx.BRANCH, workstream: str = fx.WS) -> dict:
            ev = {"repo": fx.REPO, "branch": branch, "base_branch": "main", "head_sha": sha, "change_id": fx.CHANGE_ID,
                  "url": f"https://github.com/{fx.REPO}/pull/{fx.CHANGE_ID}"}
            return trail.log_decision("publish_change", workstream=workstream, why="p", evidence=ev, result="published")

        def view(client: Any) -> tuple[dict[str, Any], Any, list[tuple[str, str]]]:
            cards = {c["id"]: c for c in self._cards(client, fx.WS)}
            units, badge = fx._units(client)
            return cards, badge, [(u["key"], u["badge"]) for u in units]

        new = "e" * 40
        # Newest head published by a workstream-less row (the older publish superseded): old round stays local.
        with isolated_hermes_home(stores=True) as home:
            fx._register(home)
            fx._insert_verified_local_unit(home / "kanban.db")
            self._insert_round(home / "kanban.db", "r2", new, fx.BRANCH, 100)
            client = fx._client(fx._load_plugin_api("factonio_publish_newest_round"))
            self.assertEqual(view(client)[1:], ("Ready to publish", [(f"local:{fx.BRANCH}", "Ready to publish")]))
            old = publish(fx.SHA)
            trail.log_decision("note", workstream=fx.WS, why="retracted", supersedes_id=old["id"])
            publish(new, workstream="")
            cards, badge, units = view(client)
            self.assertEqual({cid: (c["pr"] or {}).get("number") for cid, c in cards.items()}, {
                "t_pub_build": None, "t_pub_code": None, "t_pub_beh": None,
                "t_r2_build": fx.CHANGE_ID, "t_r2_code": fx.CHANGE_ID, "t_r2_beh": fx.CHANGE_ID})
            self.assertTrue(all(c["local_target"]["head_sha"] in (fx.SHA, new) for c in cards.values()))
            self.assertIsNone(badge)
            self.assertEqual(units, [(f"pr:{fx.REPO}#{fx.CHANGE_ID}", "Passed"), (f"local:{fx.BRANCH}", "Passed")])
        # Reverse direction: the older head was published; the newer verified head still asks to publish.
        with isolated_hermes_home(stores=True) as home:
            fx._register(home)
            fx._insert_verified_local_unit(home / "kanban.db")
            self._insert_round(home / "kanban.db", "r2", new, fx.BRANCH, 100)
            client = fx._client(fx._load_plugin_api("factonio_publish_older_round"))
            publish(fx.SHA)
            cards, badge, units = view(client)
            self.assertEqual((cards["t_pub_build"]["pr"]["number"], cards["t_r2_build"]["pr"]), (fx.CHANGE_ID, None))
            self.assertEqual((badge, units), ("Ready to publish", [
                (f"local:{fx.BRANCH}", "Ready to publish"), (f"pr:{fx.REPO}#{fx.CHANGE_ID}", "Passed")]))
        # Independent branches: publishing the newer branch never suppresses the older one.
        with isolated_hermes_home(stores=True) as home:
            fx._register(home)
            fx._insert_verified_local_unit(home / "kanban.db")
            self._insert_round(home / "kanban.db", "r2", new, "feat/other", 100)
            client = fx._client(fx._load_plugin_api("factonio_publish_other_branch"))
            publish(new, branch="feat/other")
            _, badge, units = view(client)
            self.assertEqual((badge, units), ("Ready to publish", [
                (f"pr:{fx.REPO}#{fx.CHANGE_ID}", "Passed"), (f"local:{fx.BRANCH}", "Ready to publish")]))

    def test_publish_route_kicks_gate_refresh_and_keeps_the_response(self):
        from tests import test_publish_promote_and_trail_path_scrub as fx

        with isolated_hermes_home(stores=True) as home:
            fx._register(home)
            mod = fx._load_plugin_api("factonio_publish_route_kick")
            client = fx._client(mod)
            body = {"repo": fx.REPO, "branch": fx.BRANCH, "expected_head_sha": fx.SHA, "title": "t", "confirmed": True}
            status = {"verified": True, "mode": "standard", "base_branch": "main"}
            ok = {"ok": True, "published": True, "change_id": fx.CHANGE_ID, "head_sha": fx.SHA, "url": "u"}
            cases = [(ok, None, 1), (ok, RuntimeError("boom"), 1), ({**ok, "change_id": "7"}, None, 0),
                     ({**ok, "change_id": True}, None, 0), ({**ok, "published": False}, None, 0)]
            for res, err, calls in cases:
                with self.subTest(res=res, err=err), \
                        mock.patch.object(mod._metrics, "local_branch_verification_status", return_value=status), \
                        mock.patch.object(mod._repos, "publish_pr", return_value=dict(res)), \
                        mock.patch.object(mod._repos, "kick_gate_refresh_if_due", side_effect=err) as kick:
                    r = client.post("/api/plugins/factonio/publish-change", json=body)
                    payload = r.json() if r.status_code == 200 else r.json()["detail"]
                    self.assertEqual({k: payload[k] for k in res}, res)
                    self.assertEqual(r.status_code, 200 if res["published"] else 502)
                    self.assertEqual(kick.call_count, calls)
                    if calls:
                        self.assertEqual(kick.call_args.args[0], [{
                            "forge": "github", "repo": fx.REPO, "repo_slug": "acme-api", "change_id": fx.CHANGE_ID,
                            "head_sha": fx.SHA, "merged": False}])


if __name__ == "__main__":
    unittest.main()
