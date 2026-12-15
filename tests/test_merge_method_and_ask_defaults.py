"""Per-Repository `merge_method` (strict, clearable, fail-closed `merge_pr`) and safe `ask` global defaults,
with backward compatibility for Repositories that already persist an explicit `auto`."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import _set_repo_field, _store

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

REPO = "acme/sample"
SHA = "a" * 40
CORRUPT_CONFIGS = ("plugins: [\n", "plugins: 3\n", "plugins:\n  entries:\n    factonio:\n      settings: x\n")
BAD_METHODS: tuple[Any, ...] = (None, "", "  ", "default", "inherit", "octopus", 1, True, ["squash"], {"m": "merge"})
FLAGS = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}


@contextlib.contextmanager
def _no_worker_env() -> Iterator[None]:
    saved = {k: os.environ.pop(k, None) for k in ("HERMES_TENANT", "HERMES_KANBAN_TASK")}
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def _register(home: Path, spec: str = REPO, *, checkout: bool = True, **kw: Any) -> dict[str, Any]:
    """Register ``spec`` at a stub checkout; ``checkout=False`` then drops its ``.git`` (no local checkout)."""
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    (local / ".git").mkdir(parents=True, exist_ok=True)
    res = add_repo(spec, local_path=str(local), clone=False, inspect_remote=False, **kw)
    if not checkout:
        (local / ".git").rmdir()
    return res


def _pr_node(number: int = 21) -> dict[str, Any]:
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
    ctx = [{"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    return {
        "number": number, "url": f"https://github.com/{REPO}/pull/{number}", "title": "PR", "state": "OPEN",
        "isDraft": False, "headRefName": "feat/a", "headRefOid": SHA, "baseRefName": "main",
        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
        "reviewThreads": {**page, "nodes": []},
        "commits": {"nodes": [{"commit": {"oid": SHA, "statusCheckRollup": {
            "state": "SUCCESS", "contexts": {**page, "nodes": ctx},
        }}}]},
    }


class FakeGh:
    """`factonio.repos._run_gh` stand-in: green PR #21 on main, merge, and a MERGED readback."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:2] == ["api", "graphql"]:
            out: Any = {"data": {"repository": {"pullRequest": _pr_node(), "defaultBranchRef": {"name": "main"}}}}
        elif args[:2] == ["pr", "view"]:
            out = {"state": "MERGED", "mergedAt": "2026-12-01T12:00:00Z", "baseRefName": "main"}
        elif args[:2] == ["pr", "merge"]:
            out = ""
        else:
            raise AssertionError(f"unexpected gh call {args}")
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(out) if out != "" else "", "")

    def merge_flags(self) -> list[str]:
        return [a for c in self.calls if c[:2] == ["pr", "merge"] for a in c if a in FLAGS.values()]


class _Ctx:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}
        self.cli: dict[str, Any] = {}

    def register_tool(self, **kw: Any) -> None:
        self.tools[kw["name"]] = kw

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"setup_fn": setup_fn, "handler_fn": handler_fn}


def _tool(name: str):
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _Ctx()
    register_tools(ctx)
    handler = ctx.tools[name]["handler"]
    return lambda args: json.loads(handler(args))


def _cli(*argv: str) -> tuple[int, str, str]:
    from factonio.entrypoints.commands import register_cli

    ctx = _Ctx()
    register_cli(ctx, PLUGIN_ROOT)
    parser = argparse.ArgumentParser(prog="hermes factonio")
    ctx.cli["factonio"]["setup_fn"](parser)
    out, err, code = io.StringIO(), io.StringIO(), 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            ctx.cli["factonio"]["handler_fn"](parser.parse_args(list(argv)))
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


def _api_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location("factonio_test_merge_method_api", PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/factonio")
    return TestClient(app)


def _merge_rows() -> list[dict[str, Any]]:
    from factonio import trail

    return list(reversed([r for r in trail.query_decisions(limit=500) if r["decision"] == "land_change"]))


class TestConfigResolution(unittest.TestCase):
    def test_vocabulary_and_defaults(self):
        from factonio.config import config
        from factonio.foundation import vocabulary

        self.assertEqual(vocabulary.MERGE_METHODS, ("squash", "merge", "rebase"))
        self.assertIs(config.MERGE_METHODS, vocabulary.MERGE_METHODS)
        self.assertEqual(
            {k: config.DEFAULT_SETTINGS[k] for k in ("default_merge_policy", "default_merge_method", "default_publish_policy")},
            {"default_merge_policy": "ask", "default_merge_method": "squash", "default_publish_policy": "ask"},
        )

    def test_strict_merge_method(self):
        from factonio.config.config import strict_merge_method

        for raw, want in (("squash", "squash"), (" MERGE ", "merge"), ("Rebase", "rebase")):
            self.assertEqual(strict_merge_method(raw, source="x"), want)
        for bad in BAD_METHODS:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^x must be one of squash, merge, rebase"):
                strict_merge_method(bad, source="x")

    def test_global_default_fails_closed(self):
        from factonio.config.config import resolve_default_merge_method, save_settings

        with isolated_hermes_home() as home:
            self.assertEqual(resolve_default_merge_method(), "squash")
            self.assertFalse((home / "config.yaml").exists())
            save_settings({"default_merge_method": "rebase"})
            self.assertEqual(resolve_default_merge_method(), "rebase")
            for bad in (None, "", "default", "inherit", "octopus", 1):
                with self.subTest(bad=bad):
                    save_settings({"default_merge_method": bad})
                    with self.assertRaisesRegex(ValueError, "settings.default_merge_method"):
                        resolve_default_merge_method()
            for corrupt in CORRUPT_CONFIGS:
                with self.subTest(corrupt=corrupt):
                    (home / "config.yaml").write_text(corrupt, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "unreadable or malformed"):
                        resolve_default_merge_method()

    def test_resolution_precedence(self):
        from factonio.config.config import resolve_merge_method, save_settings

        with isolated_hermes_home() as home:
            self.assertEqual(resolve_merge_method(), "squash")
            self.assertEqual(resolve_merge_method(repo={"slug": "legacy"}), "squash")
            save_settings({"default_merge_method": "merge"})
            self.assertEqual(resolve_merge_method(repo={"slug": "legacy"}), "merge")
            self.assertEqual(resolve_merge_method(repo={"merge_method": "rebase"}), "rebase")
            self.assertEqual(resolve_merge_method(repo={"merge_method": "rebase"}, override="squash"), "squash")
            _register(home, merge_method="rebase")
            self.assertEqual(resolve_merge_method(repo_slug=REPO), "rebase")
            self.assertEqual(resolve_merge_method(repo_slug="unknown/repo"), "merge")
            for bad in (None, "", "default"):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, r"repos\.acme-sample\.merge_method"):
                    resolve_merge_method(repo={"slug": "acme-sample", "merge_method": bad})
            with self.assertRaisesRegex(ValueError, "^method must be one of"):
                resolve_merge_method(repo={"merge_method": "rebase"}, override="")


class TestRegistryMergeMethod(unittest.TestCase):
    def test_editable_and_clearable(self):
        from factonio import repos
        from factonio.repos import registry

        self.assertIn("merge_method", repos.EDITABLE_REPO_FIELDS)
        self.assertIn("merge_method", registry.CLEARABLE_REPO_FIELDS)
        self.assertNotIn("merge_method", repos.__all__)

    def test_add_validates_before_side_effects_and_readd_preserves(self):
        with isolated_hermes_home() as home:
            for bad in ("", "default", "octopus", 1):
                with self.subTest(bad=bad), mock.patch("factonio.repos._run_gh") as gh:
                    with self.assertRaisesRegex(ValueError, "merge_method"):
                        _register(home, merge_method=bad)
                    gh.assert_not_called()
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

            self.assertNotIn("merge_method", _register(home)["repo"])
            self.assertEqual(_register(home, merge_method="Rebase")["repo"]["merge_method"], "rebase")
            self.assertEqual(_register(home)["repo"]["merge_method"], "rebase")
            before = _store(home)
            with self.assertRaises(ValueError):
                _register(home, merge_method="")
            self.assertEqual(_store(home), before)

    def test_update_sets_clears_and_fails_closed(self):
        from factonio.repos import update_repo

        with isolated_hermes_home() as home:
            _register(home)
            res = update_repo(REPO, merge_method="merge")
            self.assertEqual((res["updated_fields"], _store(home)["acme-sample"]["merge_method"]), (["merge_method"], "merge"))
            for clear in (None, "inherit", " INHERIT "):
                with self.subTest(clear=clear):
                    update_repo(REPO, merge_method="rebase")
                    update_repo(REPO, merge_method=clear)
                    self.assertNotIn("merge_method", _store(home)["acme-sample"])
            update_repo(REPO, merge_method="merge")
            before = _store(home)
            for bad in ("", "  ", "default", "octopus", 1, True, ["merge"]):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "merge_method"):
                    update_repo(REPO, merge_method=bad)
            self.assertEqual(_store(home), before)


class TestAskDefaultsAndBackwardCompat(unittest.TestCase):
    def test_new_repositories_default_to_ask(self):
        with isolated_hermes_home() as home:
            r = _register(home)["repo"]
            self.assertEqual((r["merge_policy"], r["publish_policy"]), ("ask", "ask"))

    def test_global_override_still_applies(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            save_settings({"default_merge_policy": "auto", "default_publish_policy": "auto"})
            r = _register(home)["repo"]
            self.assertEqual((r["merge_policy"], r["publish_policy"]), ("auto", "auto"))

    def test_persisted_explicit_auto_is_unaffected(self):
        from factonio.config.config import resolve_publish_policy
        from factonio.orchestrator import workstream_status

        with isolated_hermes_home() as home:
            _register(home, merge_policy="auto", publish_policy="auto")
            r = _register(home)["repo"]
            self.assertEqual((r["merge_policy"], r["publish_policy"]), ("auto", "auto"))
            stored = _store(home)["acme-sample"]
            self.assertEqual((stored["merge_policy"], stored["publish_policy"]), ("auto", "auto"))
            self.assertEqual(resolve_publish_policy(repo_slug=REPO), "auto")
            status = workstream_status(workstream="none")
            self.assertEqual((status["settings_merge_policy"], status["settings_publish_policy"]), ("ask", "ask"))
            self.assertEqual(status["settings_merge_method"], "squash")

            code, text, _ = _cli("list")
            self.assertEqual(code, 0)
            self.assertIn("merge=auto", text)
            self.assertIn("publish=auto", text)

    def test_legacy_entry_without_keys_inherits_ask(self):
        from factonio.config.config import list_repos, save_repos_store

        with isolated_hermes_home() as home:
            _register(home)
            repos = list_repos()
            for key in ("merge_policy", "publish_policy"):
                repos["acme-sample"].pop(key)
            save_repos_store(repos)
            code, text, _ = _cli("list")
            self.assertEqual(code, 0)
            self.assertIn("merge=ask", text)
            self.assertIn("publish=ask", text)
            body = _api_client().get("/api/plugins/factonio/repos").json()
            self.assertEqual((body["repos"][0]["merge_policy"], body["repos"][0]["publish_policy"]), ("ask", "ask"))


class TestMergePrMethod(unittest.TestCase):
    def setUp(self) -> None:
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home(stores=True))
        stack.enter_context(_no_worker_env())
        _register(self.home, checkout=False)  # formal_spec gate: TestMergePrHardening + test_pr_gate_and_git

    def _merge(self, **kw: Any) -> tuple[dict[str, Any], FakeGh]:
        from factonio.repos import merge_pr

        gh = FakeGh()
        with mock.patch("factonio.repos._run_gh", gh):
            res = merge_pr(REPO, 21, expected_head_sha=SHA, **kw)
        return res, gh

    def test_omitted_method_resolves_repo_then_settings_then_squash(self):
        from factonio.config.config import save_settings
        from factonio.repos import update_repo

        res, gh = self._merge()
        self.assertEqual((res["merged"], res["method"], gh.merge_flags()), (True, "squash", ["--squash"]))
        save_settings({"default_merge_method": "merge"})
        res, gh = self._merge(method=None)
        self.assertEqual((res["method"], gh.merge_flags()), ("merge", ["--merge"]))
        update_repo(REPO, merge_method="rebase")
        res, gh = self._merge()
        self.assertEqual((res["method"], gh.merge_flags()), ("rebase", ["--rebase"]))
        res, gh = self._merge(method="squash")
        self.assertEqual((res["method"], gh.merge_flags()), ("squash", ["--squash"]))
        self.assertEqual([r["evidence"]["method"] for r in _merge_rows()], ["squash", "merge", "rebase", "squash"])

    def test_invalid_explicit_method_fails_closed_without_gh(self):
        for bad in ("", "default", "inherit", "octopus; rm -rf", 1):
            with self.subTest(bad=bad):
                res, gh = self._merge(method=bad)
                self.assertEqual((res["ok"], res["merged"], res["queued"]), (False, False, False))
                self.assertIn("method must be one of squash, merge, rebase", res["error"])
                self.assertEqual(gh.calls, [])
                row = _merge_rows()[-1]
                self.assertEqual(row["result"], "refused")
                self.assertIsNone(row["evidence"]["method"])
                self.assertNotIn("octopus", json.dumps(row["evidence"]))

    def test_corrupt_stored_or_global_method_fails_closed_without_gh(self):
        from factonio.config.config import save_settings

        for bad in (None, "", "octopus"):
            with self.subTest(stored=bad):
                _set_repo_field("acme-sample", merge_method=bad)
                res, gh = self._merge()
                self.assertEqual((res["ok"], res["merged"], gh.calls), (False, False, []))
                self.assertIn("repos.acme-sample.merge_method", res["error"])
        _set_repo_field("acme-sample", merge_method="merge")
        res, gh = self._merge()
        self.assertEqual(gh.merge_flags(), ["--merge"], "a valid stored method bypasses the global default")
        from factonio.repos import update_repo

        update_repo(REPO, merge_method=None)
        save_settings({"default_merge_method": "fast-forward"})
        res, gh = self._merge()
        self.assertEqual((res["ok"], gh.calls), (False, []))
        self.assertIn("settings.default_merge_method", res["error"])
        (self.home / "config.yaml").write_text(CORRUPT_CONFIGS[0], encoding="utf-8")
        res, gh = self._merge()
        self.assertEqual((res["ok"], gh.calls), (False, []))
        self.assertIsNone(_merge_rows()[-1]["evidence"]["method"])

    def test_merge_tool_passes_method_raw(self):
        from factonio.repos import update_repo

        update_repo(REPO, merge_method="rebase", merge_policy="auto")
        schema = _Ctx()
        from factonio.entrypoints.agent_tools import register_tools

        register_tools(schema)
        method_schema = schema.tools["factonio_land_change"]["schema"]["parameters"]["properties"]["method"]
        self.assertNotIn("default", method_schema)
        self.assertEqual(method_schema["enum"], ["squash", "merge", "rebase", "fast-forward"])
        tool = _tool("factonio_land_change")
        for args, want in (({}, ["--rebase"]), ({"method": None}, ["--rebase"]), ({"method": "merge"}, ["--merge"])):
            with self.subTest(args=args):
                gh = FakeGh()
                with mock.patch("factonio.repos._run_gh", gh):
                    out = tool({"repo": REPO, "change_id": 21, "expected_head_sha": SHA, **args})
                self.assertTrue(out["merged"], out)
                self.assertEqual(gh.merge_flags(), want)
        for bad in ("", 0, "octopus", "fast-forward"):  # fast-forward lands only a local-forge branch
            with self.subTest(bad=bad):
                gh = FakeGh()
                with mock.patch("factonio.repos._run_gh", gh):
                    out = tool({"repo": REPO, "change_id": 21, "expected_head_sha": SHA, "method": bad})
                self.assertEqual((out["ok"], out["merged"], gh.calls), (False, False, []))


def _verify_card(kind: str, workstream: str = "t-m", panel: str = "") -> str:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        return kb.create_task(conn, title=f"[verify:{kind}] {REPO}#21", body=f"- Repository: `{REPO}`\n{panel}",
                              assignee="factonio", tenant=workstream, skills=[f"factonio:verify-{kind}"])


def _spawn_row(workstream: str = "t-m", repo_slug: str = "acme-sample", **evidence: Any) -> None:
    from factonio import trail

    trail.log_decision("spawn_verify", workstream=workstream, repo_slug=repo_slug, phase="verify", why="spawned",
                       evidence={"pr_number": 21, **evidence}, result="spawned")


SPELLINGS = ("https://github.com/acme/sample", "acme/sample.git", "git@github.com:acme/sample.git", "ACME/Sample")


class TestMergePrHardening(unittest.TestCase):
    """Strict inputs, an always-pinned `gh pr merge`, and fail-closed Verify / Panel state for the PR."""

    setUp = TestMergePrMethod.setUp
    _merge = TestMergePrMethod._merge

    def _refused(self, res: dict[str, Any], gh: FakeGh, needle: str) -> None:
        self.assertEqual((res["ok"], res["merged"], res.get("refused")), (False, False, True), res)
        self.assertIn(needle, res["error"])
        self.assertFalse([c for c in gh.calls if c[:2] == ["pr", "merge"]], gh.calls)

    def test_strict_pr_number_and_expected_head_sha(self):
        from factonio.repos import merge_pr

        for bad in (True, 0, -3, "21", 21.0, None):
            with self.subTest(pr_number=bad), self.assertRaises(ValueError):
                merge_pr(REPO, bad, expected_head_sha=SHA)
        for bad in ("", "  ", SHA[:12], f" {SHA}", f"{SHA}\n", "g" * 40, "HEAD"):
            with self.subTest(expected_head_sha=bad):
                gh = FakeGh()
                with mock.patch("factonio.repos._run_gh", gh):
                    res = merge_pr(REPO, 21, expected_head_sha=bad)
                self.assertEqual((res["refused"], res["check"], gh.calls), (True, "expected_head_sha", []))
                self.assertIsNone(_merge_rows()[-1]["evidence"]["expected_head_sha"])
        gh = FakeGh()
        with mock.patch("factonio.repos._run_gh", gh):
            self.assertTrue(merge_pr(REPO, 21, expected_head_sha=SHA.upper())["merged"])  # case-insensitive full SHA
        tool = _tool("factonio_land_change")
        with mock.patch("factonio.repos._run_gh", FakeGh()), \
                mock.patch("factonio.entrypoints.agent_tools.effective_tool_policy", return_value="auto"):
            self.assertIn("boolean", tool({"repo": REPO, "change_id": True, "expected_head_sha": SHA})["error"])

    def test_gh_merge_is_always_pinned_to_the_live_full_head(self):
        from factonio.repos.publish_merge import _run_gh_merge

        res, gh = self._merge()
        merge = next(c for c in gh.calls if c[:2] == ["pr", "merge"])
        self.assertEqual(merge[merge.index("--match-head-commit") + 1], SHA)
        for head in (None, "", SHA[:7], "z" * 40):
            with self.subTest(head=head), mock.patch("factonio.repos._run_gh") as run_gh, \
                    self.assertRaisesRegex(ValueError, "live head_sha"):
                _run_gh_merge({"repo": REPO, "head_sha": head}, 21, "squash", True)
            run_gh.assert_not_called()

    def test_failing_pending_or_incomplete_verification_refuses_the_merge(self):
        from tests._repo_fixtures import _complete

        code, behavior = _verify_card("code"), _verify_card("behavior")
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "Verification is pending")
        _complete(code, "pass")
        _complete(behavior, "reject")
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, f"Verify card {behavior} is done with verdict reject")
        retry_code, retry_behavior = _verify_card("code"), _verify_card("behavior")
        _complete(retry_code, "pass")
        _complete(retry_behavior, "pass")
        _spawn_row(verify_code_task_id=retry_code, verify_behavior_task_id="t_gone", blackbox_mode="full")
        res, gh = self._merge()  # workstream inferred from the PR's cards
        self._refused(res, gh, "the behavior check card t_gone was not found")
        _spawn_row(verify_code_task_id=retry_code, verify_behavior_task_id=retry_behavior)
        res, _ = self._merge(workstream="t-m")
        self.assertTrue(res["merged"], res)
        _spawn_row(verify_code_task_id=retry_code, blackbox_mode="mechanical_only")
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"])
        self.assertEqual([r["result"] for r in _merge_rows()], ["refused", "refused", "refused", "merged", "merged"])

    def test_panel_consensus_must_pass_over_its_recorded_roster(self):
        from tests._repo_fixtures import _complete

        lanes = []
        for vendor in ("openai", "anthropic"):
            stamp = f"- Verification panel: `vp_abc123` (rigor=`high`, vendor=`{vendor}`, model=`m`)\n"
            lanes.append({"vendor": vendor, "verify_code_task_id": _verify_card("code", panel=stamp),
                          "verify_behavior_task_id": _verify_card("behavior", panel=stamp)})
        _spawn_row(panel_id="vp_abc123", panel_lanes=[*lanes, {"verify_code_task_id": "t_lost"}])
        for lane in lanes:
            _complete(lane["verify_code_task_id"], "pass")
            _complete(lane["verify_behavior_task_id"], "pass")
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "Verification panel vp_abc123 consensus is inconclusive")
        _spawn_row(panel_id="vp_abc123", panel_lanes=lanes)
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"])
        _spawn_row(panel_id="vp_def456", panel_lanes=[])
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "no recorded lane roster")

    def _merge_as(self, spec: str) -> tuple[dict[str, Any], FakeGh]:
        from factonio.repos import merge_pr

        gh = FakeGh()
        with mock.patch("factonio.repos._run_gh", gh):
            return merge_pr(spec, 21, expected_head_sha=SHA), gh

    def _passing_then_incomplete_round(self, repo_slug: str = "acme-sample") -> None:
        from tests._repo_fixtures import _complete

        code, behavior = _verify_card("code"), _verify_card("behavior")
        _complete(code, "pass")
        _complete(behavior, "pass")
        _spawn_row(repo_slug=repo_slug, verify_code_task_id=code, verify_behavior_task_id=behavior)
        _spawn_row(repo_slug=repo_slug, verify_code_task_id=code, verify_behavior_task_id="t_gone")

    def test_unrelated_trail_volume_never_evicts_the_authoritative_round(self):
        from factonio import trail

        self._passing_then_incomplete_round()
        for i in range(1005):
            trail.log_decision("note", workstream="t-m", repo_slug="acme-sample", phase="verify", why=f"n{i}",
                               evidence={"pr_number": 21 + i % 2})
        res, gh = self._merge()
        self._refused(res, gh, "the behavior check card t_gone was not found")
        self.assertEqual(res["check"], "verify_state")

    def test_every_repo_spelling_reaches_the_same_verify_state(self):
        self._passing_then_incomplete_round()
        for spec in SPELLINGS:
            with self.subTest(spec=spec):
                res, gh = self._merge_as(spec)
                self._refused(res, gh, "the behavior check card t_gone was not found")
                self.assertEqual((res["check"], res["gate"]["repo"]), ("verify_state", REPO))
        _spawn_row(panel_id="vp_url001", panel_lanes=[{"verify_code_task_id": "t_lost"}])
        for spec in SPELLINGS:
            with self.subTest(panel=spec):
                self._refused(*self._merge_as(spec), "Verification panel vp_url001 consensus is")

    def test_unregistered_repo_spellings_match_the_spawned_slug(self):
        self._passing_then_incomplete_round(repo_slug="org-plain")
        for spec in ("org/plain", "https://github.com/org/plain", "org/plain.git"):
            with self.subTest(spec=spec):
                res, gh = self._merge_as(spec)  # the acme/sample cards never satisfy an org/plain round
                self._refused(res, gh, "Verification is incomplete: the code check card")
                self.assertEqual(res["gate"]["repo"], "org/plain")

    def test_every_repo_spelling_runs_the_pinned_formal_spec_gate(self):
        from factonio.repos import pr_gate

        (self.home / "dev" / "sample" / ".git").mkdir()
        with mock.patch.object(pr_gate, "verify_commit", return_value=None), \
                mock.patch.object(pr_gate, "check_formal_specs_at_commit", return_value={"formal_specs": ["f"]}), \
                mock.patch.object(pr_gate, "_fetch_gate_refs") as fetch:
            for spec in (REPO, *SPELLINGS):
                with self.subTest(spec=spec):
                    res, gh = self._merge_as(spec)
                    self.assertEqual((res["merged"], res.get("refused")), (False, True), res)
                    self.assertIn("required formal_spec hooks cannot be verified", json.dumps(res))
                    self.assertFalse([c for c in gh.calls if c[:2] == ["pr", "merge"]])
        self.assertEqual(fetch.call_count, 1 + len(SPELLINGS))

    def test_an_unreadable_registered_checkout_refuses_a_pinned_merge(self):
        from factonio.repos import pr_gate

        git_dir = self.home / "dev" / "sample" / ".git"
        for make, remove in ((git_dir.mkdir, git_dir.rmdir),
                             (lambda: git_dir.write_text("gitdir: /nonexistent\n"), git_dir.unlink)):
            make()
            with self.subTest(dir=git_dir.is_dir()), mock.patch.object(pr_gate, "_fetch_gate_refs"):
                res, gh = self._merge_as(REPO)
                self.assertEqual((res["merged"], res.get("refused")), (False, True), res)
                self.assertTrue(res["gate"]["formal_spec_gate"]["blocking"], res)
                self.assertFalse([c for c in gh.calls if c[:2] == ["pr", "merge"]])
            remove()
        res, _gh = self._merge_as(REPO)  # no checkout at all: remote-only, the gate is GitHub's
        self.assertTrue(res["merged"], res)

    def test_unreadable_verification_state_fails_closed(self):
        board = Path(os.environ["HERMES_KANBAN_DB"])
        board.unlink()
        board.mkdir()
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "kanban.db is unreadable or corrupt")

    def test_a_non_regular_trail_db_never_falls_back_to_older_passing_cards(self):
        from factonio import trail
        from tests._repo_fixtures import _complete

        _complete(_verify_card("code"), "pass")
        _complete(_verify_card("behavior"), "pass")
        db = trail.trail_db_path()
        db.unlink(missing_ok=True)
        for make in (db.mkdir, lambda: db.symlink_to(db.with_name("missing-trail.db"))):
            make()
            with self.subTest(kind="dir" if db.is_dir() else "dangling"):
                with self.assertRaises(OSError):
                    trail.find_active_spawn_verify(REPO, 21)
                res, gh = self._merge(workstream="t-m")
                self._refused(res, gh, "trail.db is unreadable or corrupt")
                self.assertEqual(res["check"], "verify_state")
            db.rmdir() if db.is_dir() else db.unlink()

    def test_legacy_cards_without_a_roster_need_both_a_code_and_a_behavior_pass(self):
        from tests._repo_fixtures import _complete

        _complete(_verify_card("behavior"), "pass")
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "no Code Check card was found")
        self.assertEqual(res["check"], "verify_state")
        code = _verify_card("code")
        _complete(code, "pass")
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"])

    def test_a_sole_legacy_code_check_pass_refuses(self):
        from tests._repo_fixtures import _complete

        _complete(_verify_card("code"), "pass")
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "no Behavior Check card was found")
        self.assertEqual(res["check"], "verify_state")

    def test_a_same_second_legacy_reject_is_never_hidden_by_task_id_order(self):
        from hermes_cli.kanban_db_connect import connect_closing
        from tests._repo_fixtures import _complete

        def card(kind: str, verdict: str, task_id: str, created_at: int) -> None:
            with connect_closing() as conn:
                conn.execute("INSERT INTO tasks (id,title,assignee,status,tenant,skills,created_at) "
                             "VALUES (?,?,'factonio','running','t-m',?,?)",
                             (task_id, f"[verify:{kind}] {REPO}#21", json.dumps([f"factonio:verify-{kind}"]),
                              created_at))
                conn.commit()
            _complete(task_id, verdict)
            with connect_closing() as conn:
                conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (created_at, task_id))
                conn.commit()

        card("code", "pass", "t_ffffffff", 2000000000)
        card("behavior", "pass", "t_dddddddd", 2000000000)
        card("code", "reject", "t_00000000", 2000000000)
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "Verify card t_00000000 is done with verdict reject")
        self.assertEqual(res["check"], "verify_state")
        card("code", "pass", "t_11111111", 2000000001)  # a strictly newer passing re-run decides
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"])

    def test_a_newer_archived_or_cancelled_legacy_check_is_never_hidden_by_an_older_pass(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from tests._repo_fixtures import _complete

        _complete(_verify_card("code"), "pass")
        _complete(_verify_card("behavior"), "pass")
        newer = _verify_card("code")
        with connect_closing() as conn:
            conn.execute("UPDATE tasks SET created_at = created_at + 10 WHERE id = ?", (newer,))
            conn.commit()
            self.assertTrue(kb.archive_task(conn, newer))
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, f"Verify card {newer} is archived")
        self.assertEqual(res["check"], "verify_state")

    def test_a_corrupt_kanban_db_refuses_while_an_empty_board_is_no_state(self):
        board = Path(os.environ["HERMES_KANBAN_DB"])
        board.write_bytes(b"definitely not sqlite" * 64)
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "kanban.db is unreadable or corrupt")
        self.assertEqual(res["check"], "verify_state")
        board.unlink()
        import sqlite3

        with contextlib.closing(sqlite3.connect(board)) as conn:
            conn.execute("CREATE TABLE other (x)")
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"], "a readable board without tasks is no state")

    def _round_for(self, head: str) -> None:
        from tests._repo_fixtures import _complete

        code, behavior = _verify_card("code"), _verify_card("behavior")
        _complete(code, "pass")
        _complete(behavior, "pass")
        _spawn_row(verify_code_task_id=code, verify_behavior_task_id=behavior, head_sha=head)

    def test_an_active_round_binds_its_verdict_to_the_live_pr_head(self):
        from factonio.repos import pr_gate, publish_verify

        self._round_for(SHA.upper())
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"], "verified head == live head")
        self._round_for("b" * 40)
        for allow in (False, True):  # a different patch, or no checkout able to prove continuity
            with self.subTest(allow=allow):
                res, gh = self._merge(workstream="t-m", allow_patch_continuity=allow)
                self._refused(res, gh, f"recorded for head {'b' * 40} but the live PR head is {SHA}")
                self.assertEqual(res["check"], "verify_state")
        (self.home / "dev" / "sample" / ".git").mkdir()  # a checkout to prove continuity in (formal gate stubbed)
        for continuous, merged in ((True, True), (False, False)):
            proof = {"ok": True, "continuous": continuous, "reason": "patch-id mismatch"}
            with self.subTest(continuous=continuous), \
                    mock.patch.object(pr_gate, "_local_formal_spec_gate", return_value=None), \
                    mock.patch.object(publish_verify, "verify_patch_continuity", return_value=proof) as prove:
                res, _ = self._merge(workstream="t-m", allow_patch_continuity=True)
                self.assertEqual(res["merged"], merged, res)
                self.assertEqual(prove.call_args.args[1:], ("b" * 40, SHA))
                self.assertEqual(prove.call_args.kwargs, {"base_ref": "origin/main"})

    def test_legacy_cards_bind_a_recorded_head_and_unstamped_cards_still_pass(self):
        from tests._repo_fixtures import _complete

        code = _verify_card("code", panel=f"- Expected HEAD SHA: `{'b' * 40}`\n")
        _complete(code, "pass")
        _complete(_verify_card("behavior"), "pass")
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, f"Verify card {code}: the verdict was recorded for head {'b' * 40}")
        order = {code: 1.0}
        newest_first = mock.patch("factonio.repos.publish_verify._created_at",
                                  side_effect=lambda t: order.get(str(t.get("id")), 0.0))
        rerun = _verify_card("code")
        _complete(rerun, "pass", head_sha="c" * 40)  # a head recorded only in the run metadata binds too
        order[rerun] = 2.0
        with newest_first:
            self._refused(*self._merge(workstream="t-m"), f"Verify card {rerun}: the verdict was recorded for head")
        fresh = _verify_card("code")
        _complete(fresh, "pass")
        order[fresh] = 3.0
        with newest_first:
            self.assertTrue(self._merge(workstream="t-m")[0]["merged"], "an unstamped newest pass still merges")

    def test_legacy_head_stamps_bind_only_from_the_card_header_and_fail_closed(self):
        from tests._repo_fixtures import _complete

        stale, order = "b" * 40, {}
        _complete(_verify_card("behavior"), "pass")

        def stamp(code_body: str) -> str:  # each stamped Code Check is the newest one
            code = _verify_card("code", panel=code_body)
            _complete(code, "pass")
            order[code] = float(len(order) + 1)
            return code

        newest_last = mock.patch("factonio.repos.publish_verify._created_at",
                                 side_effect=lambda t: order.get(str(t.get("id")), 0.0))
        newest_last.start()
        self.addCleanup(newest_last.stop)

        for header, notes, merged in ((SHA, stale, True), (stale, SHA, False)):
            with self.subTest(header=header[:1], notes=notes[:1]):  # free-text stamps never bind or conflict
                code = stamp(f"- Expected HEAD SHA: `{header}`\n## Notes\n- Expected HEAD SHA: `{notes}`\n")
                res, gh = self._merge(workstream="t-m")
                if merged:
                    self.assertTrue(res["merged"], res)
                else:
                    self._refused(res, gh, f"Verify card {code}: the verdict was recorded for head {stale}")
        for bad in (f"`{SHA}`\n- Expected HEAD SHA: `{stale}`", "not-a-sha", "", f"`{SHA[:12]}`"):
            with self.subTest(bad=bad):  # conflicting or malformed header stamps refuse, never pass unbound
                code = stamp(f"- Expected HEAD SHA: {bad}\n")
                res, gh = self._merge(workstream="t-m")
                self._refused(res, gh, f"Verify card {code}: ambiguous or malformed Expected HEAD SHA stamp in card header")
                self.assertEqual(res["check"], "verify_state")
        stamp(f"- Expected HEAD SHA: `{SHA.upper()}`\n- Expected HEAD SHA: {SHA}\n")
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"], "identical header stamps bind their one SHA")
        stamp("## Unit\n- Expected HEAD SHA: `" + stale + "`\n")  # no header and no run head: unstamped passes
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"])

    def test_the_header_reader_mirrors_the_verification_card_header(self):
        from factonio.verification import panel as verification
        from factonio.repos import publish_merge

        for body in ("- A\n## Notes\n- B", "## Unit\n- A", "## Panel\n- A\n  ##\n- B", "- A\r\n##\r\n- B",
                     "- A\r## Request\r- B", "#- A\n##x\n- B", None, 7, "", "\t## brief\n- A"):
            with self.subTest(body=body):
                self.assertEqual(publish_merge._card_header(body), verification._card_header_block(body))

    def test_a_legacy_head_is_read_only_from_the_run_that_supplied_the_verdict(self):
        from factonio.repos import publish_verify
        from tests._repo_fixtures import _complete

        old_head = "b" * 40
        code = _verify_card("code")
        _complete(code, "reject", head_sha=old_head)
        _complete(_verify_card("behavior"), "pass")
        real_read = publish_verify._read_verify_cards

        def rerun(meta: dict[str, Any]) -> Any:
            def read() -> Any:
                cards = real_read()
                for task, runs in cards or []:
                    if task["id"] == code:
                        runs.append({"metadata": json.dumps(meta), "outcome": "completed"})
                return cards
            return mock.patch.object(publish_verify, "_read_verify_cards", side_effect=read)

        with rerun({"verdict": "pass"}):  # run #2 passes without a head: run #1's old head never binds it
            self.assertTrue(self._merge(workstream="t-m")[0]["merged"])
        with rerun({"verdict": "pass", "head_sha": old_head}):
            self._refused(*self._merge(workstream="t-m"), f"Verify card {code}: the verdict was recorded for head {old_head}")

    def test_a_pinned_merge_refuses_a_missing_pr_head_without_local_formal_hooks(self):
        from tests._repo_fixtures import _git_env, _make_origin

        (self.home / "git").mkdir()
        with _git_env():
            _, local, _seed = _make_origin(self.home / "git")
            _set_repo_field("acme-sample", path=str(local))  # a real checkout whose HEAD has no formal hooks
            res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "required formal_spec hooks cannot be verified at PR head")

    def test_the_active_panel_row_alone_supplies_the_roster(self):
        from factonio import trail
        from factonio.repos.publish_merge import verify_state_refusal

        lanes = self._panel("vp_big001", {"openai": "pass", "google": "pass"})
        _spawn_row(panel_id="vp_big001", panel_lanes=lanes)
        for i in range(505):
            trail.log_decision("note", workstream="t-m", repo_slug="acme-sample", phase="verify", why=f"n{i}")
        self.assertIsNone(verify_state_refusal(REPO, 21))
        self.assertTrue(self._merge(workstream="t-m")[0]["merged"])
        _spawn_row(panel_id="vp_big001", panel_lanes=[*lanes, {"verify_code_task_id": "t_lost"}])
        _spawn_row(panel_id="vp_big001", panel_lanes=lanes)
        newest = next(r for r in trail.query_decisions(limit=1000) if r["decision"] == "spawn_verify")
        trail.log_decision("note", why="internal correction", supersedes_id=newest["id"])
        res, gh = self._merge(workstream="t-m")
        self._refused(res, gh, "Verification panel vp_big001 consensus is")
        self.assertEqual(res["check"], "verify_state")

    def _panel(self, panel_id: str, verdicts: dict[str, str]) -> list[dict[str, Any]]:
        from tests._repo_fixtures import _complete

        lanes = []
        for vendor, verdict in verdicts.items():
            stamp = f"- Verification panel: `{panel_id}` (rigor=`high`, vendor=`{vendor}`, model=`m`)\n"
            lane = {"vendor": vendor, "verify_code_task_id": _verify_card("code", panel=stamp),
                    "verify_behavior_task_id": _verify_card("behavior", panel=stamp)}
            _complete(lane["verify_code_task_id"], verdict)
            _complete(lane["verify_behavior_task_id"], "pass")
            lanes.append(lane)
        return lanes

    def test_a_mismatched_caller_workstream_never_hides_verify_or_panel_state(self):
        from tests._repo_fixtures import _complete

        code, behavior = _verify_card("code"), _verify_card("behavior")
        self._refused(*self._merge(workstream="t-other"), "Verification is pending")
        _complete(code, "pass")
        _complete(behavior, "reject")
        self._refused(*self._merge(workstream="t-other"), f"Verify card {behavior} is done with verdict reject")
        _spawn_row(panel_id="vp_rej001", panel_lanes=self._panel("vp_rej001", {"openai": "reject", "google": "pass"}))
        self._refused(*self._merge(workstream="t-other"), "Verification panel vp_rej001 consensus is")

    def test_panel_cards_without_an_active_roster_fail_closed(self):
        from factonio import trail

        lanes = self._panel("vp_miss01", {"openai": "reject", "google": "pass"})
        self._refused(*self._merge(workstream="t-m"), "vp_miss01 have no active spawn_verify roster")
        _spawn_row(panel_id="vp_miss01", panel_lanes=lanes)
        row = next(r for r in trail.query_decisions() if r["decision"] == "spawn_verify")
        trail.log_decision("note", why="internal correction", supersedes_id=row["id"])
        self._refused(*self._merge(workstream="t-m"), "vp_miss01 have no active spawn_verify roster")
        self.assertEqual({r["result"] for r in _merge_rows()}, {"refused"})

    def test_only_an_active_rounds_rejected_verdicts_carry_a_countersignable_failing_set(self):
        from factonio.repos.publish_merge import verify_state_outcome, verify_state_refusal
        from tests._repo_fixtures import _complete

        def outcome() -> Any:
            out = verify_state_outcome(REPO, 21, head_sha=SHA)
            self.assertEqual(out.refusal, verify_state_refusal(REPO, 21, head_sha=SHA))
            return out

        self.assertEqual((outcome().refusal, outcome().countersignable), (None, False))
        code, behavior = _verify_card("code"), _verify_card("behavior")
        self.assertFalse(outcome().countersignable, "pending cards")
        _complete(code, "reject")
        _complete(behavior, "inconclusive")
        self.assertFalse(outcome().countersignable, "legacy cards without an active round")
        _spawn_row(verify_code_task_id=code, verify_behavior_task_id=behavior, head_sha=SHA.upper())
        out = outcome()
        self.assertEqual(out.refusal, f"Verify card {code} is done with verdict reject")
        self.assertEqual((dict(out.verdicts), out.panel_id, out.round_head_sha, out.workstreams),
                         ({code: "reject", behavior: "inconclusive"}, None, SHA, ("t-m",)))
        _spawn_row(verify_code_task_id=code, blackbox_mode="mechanical_only")
        self.assertFalse(outcome().countersignable, "no Mechanical Checks receipt replaces the Behavior Check")
        _spawn_row(verify_code_task_id=code, blackbox_mode="mechanical_only",
                   mechanical_checks_receipt={"ran": True, "ok": True, "hooks_ok": True})
        self.assertEqual((dict(outcome().verdicts), outcome().round_head_sha), ({code: "reject"}, None))
        _spawn_row(verify_code_task_id=code, verify_behavior_task_id="t_gone")
        self.assertFalse(outcome().countersignable, "a missing card")
        _spawn_row(panel_id="vp_rej001", panel_lanes=self._panel("vp_rej001", {"openai": "reject", "google": "pass"}))
        self.assertEqual((outcome().panel_id, outcome().panel_consensus, outcome().failing_card_ids),
                         ("vp_rej001", "reject", []))


class TestAdapters(unittest.TestCase):
    def test_add_and_update_tools(self):
        add, update = _tool("factonio_add_repo"), _tool("factonio_update_repo")
        with isolated_hermes_home() as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            args = {"repo": REPO, "local_path": str(local), "clone": False}
            for bad in (None, "inherit", "", "octopus"):
                with self.subTest(bad=bad), mock.patch("factonio.repos._run_gh") as gh:
                    out = add({**args, "merge_method": bad})
                    self.assertFalse(out["ok"], out)
                    self.assertIn("merge_method", out["error"])
                    gh.assert_not_called()
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())
            with mock.patch("factonio.repos._run_gh", return_value=subprocess.CompletedProcess([], 1, "", "")):
                self.assertTrue(add({**args, "merge_method": "merge"})["ok"])
            self.assertEqual(_store(home)["acme-sample"]["merge_method"], "merge")

            self.assertTrue(update({"repo": REPO, "merge_method": "rebase"})["ok"])
            self.assertEqual(_store(home)["acme-sample"]["merge_method"], "rebase")
            self.assertTrue(update({"repo": REPO, "merge_method": "inherit"})["ok"])
            self.assertNotIn("merge_method", _store(home)["acme-sample"])
            before = _store(home)
            self.assertFalse(update({"repo": REPO, "merge_method": "default"})["ok"])
            self.assertEqual(_store(home), before)

    def test_cli_add_update_list_and_status(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            code, text, _ = _cli("add", REPO, "--path", str(local), "--no-clone", "--merge-method", "merge")
            self.assertEqual(code, 0)
            self.assertIn("Merge policy: ask | Merge method: merge | Publish policy: ask", text)
            self.assertEqual(_store(home)["acme-sample"]["merge_method"], "merge")

            code, text, _ = _cli("update", REPO, "--merge-method", "inherit")
            self.assertEqual(code, 0)
            self.assertIn("Merge method: squash", text)
            self.assertNotIn("merge_method", _store(home)["acme-sample"])
            code, text, _ = _cli("update", REPO, "--merge-method", "rebase")
            self.assertEqual(code, 0)
            with self.assertRaises(SystemExit):
                _cli_parse_only("update", REPO, "--merge-method", "default")

            code, text, _ = _cli("--json", "list")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["repos"]["acme-sample"]["effective_merge_method"], "rebase")
            code, text, _ = _cli("list")
            self.assertIn("merge_method=rebase", text)

            _set_repo_field("acme-sample", merge_method="octopus")
            code, text, err = _cli("--json", "list")
            payload = json.loads(text)
            self.assertEqual((code, payload["ok"]), (1, False))
            self.assertIsNone(payload["repos"]["acme-sample"]["effective_merge_method"])
            self.assertTrue(any("repos.acme-sample.merge_method" in e for e in payload["errors"]))
            code, text, err = _cli("list")
            self.assertEqual(code, 1)
            self.assertIn("merge_method=invalid", text)

            _set_repo_field("acme-sample", merge_method="rebase")
            save_settings({"default_merge_method": None})
            code, text, _ = _cli("status")
            self.assertEqual(code, 0)
            self.assertIn("Warning: settings.default_merge_method must be one of", text)
            code, text, _ = _cli("--json", "status")
            self.assertIsNone(json.loads(text)["settings_merge_method"])
            self.assertEqual(_cli("--json", "list")[0], 1, "an invalid global default also fails list closed")

    def test_dashboard_get_and_patch(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            _register(home)
            client = _api_client()
            base = "/api/plugins/factonio/repos"
            body = client.get(base).json()
            self.assertEqual((body["defaults"]["merge_method"], body["defaults"]["merge_policy"]), ("squash", "ask"))
            item = body["repos"][0]
            self.assertEqual((item["merge_method"], item["effective_merge_method"]), (None, "squash"))

            r = client.patch(f"{base}/acme-sample", json={"confirmed": True, "merge_method": "rebase"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["repo"]["merge_method"], r.json()["repo"]["effective_merge_method"]),
                             ("rebase", "rebase"))
            one = client.get(f"{base}/acme-sample").json()["repo"]
            self.assertEqual((one["merge_method"], one["effective_merge_method"]), ("rebase", "rebase"))
            before = _store(home)
            for bad in ("", "default", "octopus", 1, True, ["merge"]):
                with self.subTest(bad=bad):
                    r = client.patch(f"{base}/acme-sample", json={"confirmed": True, "merge_method": bad})
                    self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(_store(home), before)
            r = client.patch(f"{base}/acme-sample", json={"confirmed": True, "merge_method": None})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["repo"]["effective_merge_method"], "squash")
            self.assertNotIn("merge_method", _store(home)["acme-sample"])

            save_settings({"default_merge_method": "octopus"})
            body = client.get(base).json()
            self.assertIsNone(body["defaults"]["merge_method"])
            self.assertIsNone(body["repos"][0]["effective_merge_method"])


def _cli_parse_only(*argv: str) -> None:
    from factonio.entrypoints.commands import register_cli

    ctx = _Ctx()
    register_cli(ctx, PLUGIN_ROOT)
    parser = argparse.ArgumentParser(prog="hermes factonio")
    ctx.cli["factonio"]["setup_fn"](parser)
    with contextlib.redirect_stderr(io.StringIO()):
        parser.parse_args(list(argv))


class TestPolicyGate(unittest.TestCase):
    """`pre_tool_call` enforcement of merge_policy / publish_policy: ask; only `post_approval_response` with a human
    approval arms a one-shot authorization bound to every argument of the exact call."""

    def setUp(self) -> None:
        from factonio.entrypoints import agent_tools

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home(stores=True))
        stack.enter_context(_no_worker_env())
        stack.enter_context(mock.patch.object(agent_tools, "_PENDING_ESCALATIONS", {}))
        stack.enter_context(mock.patch.object(agent_tools, "_AUTHORIZED_ESCALATIONS", []))
        _register(self.home, checkout=False)  # formal_spec gate: TestMergePrHardening + test_pr_gate_and_git
        self.gate = agent_tools
        self.hook = agent_tools.make_pre_tool_call_hook(None)
        self.merge_args = {"repo": REPO, "change_id": 21, "expected_head_sha": SHA}
        self.publish_args = {"repo": REPO, "branch": "feat/a", "expected_head_sha": SHA, "title": "Add a"}

    def _session(self, *, off: bool = False, yolo: bool = False, human: bool = True) -> contextlib.ExitStack:
        stack = contextlib.ExitStack()
        for name, value in (("_approvals_off", off), ("_yolo_active", yolo), ("_interactive_human", human)):
            stack.enter_context(mock.patch.object(self.gate, name, return_value=value))
        return stack

    def _merge_tool(self, args: dict[str, Any]) -> tuple[dict[str, Any], FakeGh]:
        gh = FakeGh()
        with mock.patch("factonio.repos._run_gh", gh):
            return _tool("factonio_land_change")(args), gh

    def _approve(self, tool: str, args: dict[str, Any], choice: Any = "once", **extra: Any) -> dict[str, Any]:
        """Ask the hook, then answer its prompt through the registered `post_approval_response` hook."""
        with self._session():
            out = self.hook(tool_name=tool, args=args)
        self.assertEqual(out["action"], "approve", out)
        self.gate.post_approval_response(pattern_key=f"plugin_rule:{out['rule_key']}", choice=choice, **extra)
        return out

    def _refused_before_domain(self, tool: str, args: dict[str, Any]) -> None:
        domain = "land_change" if tool == "factonio_land_change" else "publish_pr"
        gh = FakeGh()
        with mock.patch(f"factonio.entrypoints.agent_tools.{domain}") as spy, mock.patch("factonio.repos._run_gh", gh):
            res = _tool(tool)(args)
        self.assertEqual((res["ok"], gh.calls, spy.call_count), (False, [], 0), res)
        self.assertIn("refused", res["error"])

    def test_pure_decision_table(self):
        decide = self.gate.decide_policy_gate
        base = {"is_worker": False, "policy": "ask", "approvals_off": False, "yolo": False, "interactive_human": True}
        self.assertEqual(decide(**base), "approve")
        self.assertEqual(decide(**{**base, "policy": "auto", "interactive_human": False}), "allow")
        for key, value in (("is_worker", True), ("approvals_off", True), ("yolo", True), ("interactive_human", False),
                           ("policy", "bogus")):
            with self.subTest(key=key):
                want = "approve" if key == "policy" else "block"
                self.assertEqual(decide(**{**base, key: value}), want)
        self.assertEqual(decide(**{**base, "is_worker": True, "policy": "auto"}), "block")

    def test_every_repo_spelling_binds_the_same_policy_and_escalation(self):
        from factonio.repos import update_repo

        want = self.gate.escalation_key("factonio_land_change", self.merge_args)
        self.assertIsNotNone(want)
        update_repo(REPO, merge_policy="auto")
        for spec in SPELLINGS:
            with self.subTest(spec=spec):
                self.assertEqual(self.gate.effective_tool_policy("factonio_land_change", spec), "auto")
                key = self.gate.escalation_key("factonio_land_change", {**self.merge_args, "repo": spec})
                self.assertEqual(key, want)

    def test_other_tools_fast_return_none_without_any_policy_work(self):
        with mock.patch.object(self.gate, "is_worker_profile", side_effect=AssertionError("not fast")):
            for name in ("terminal", "factonio_change_gate", "factonio_add_repo", ""):
                self.assertIsNone(self.hook(tool_name=name, args={"repo": REPO}, task_id="t", session_id="s"))

    def test_worker_profile_always_blocks_hook_and_handler(self):
        from factonio.repos import update_repo

        update_repo(REPO, merge_policy="auto", publish_policy="auto")
        merge, gh = _tool("factonio_land_change"), FakeGh()  # an owner-registered handler still refuses in a worker
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}), self._session():
            for tool, args in (("factonio_land_change", self.merge_args), ("factonio_publish_change", self.publish_args)):
                with self.subTest(tool=tool):
                    out = self.hook(tool_name=tool, args=args)
                    self.assertEqual(out["action"], "block")
                    self.assertIn("worker", out["message"])
            with mock.patch("factonio.repos._run_gh", gh):
                res = merge(self.merge_args)
        self.assertEqual((res["ok"], gh.calls), (False, []))
        self.assertIn("owner-only", res["error"])

    def test_auto_policy_runs_ungated_and_unknown_or_broken_policy_is_ask(self):
        from factonio.repos import update_repo

        update_repo(REPO, merge_policy="auto")
        self.assertIsNone(self.hook(tool_name="factonio_land_change", args=self.merge_args))
        res, gh = self._merge_tool(self.merge_args)
        self.assertTrue(res["merged"], res)
        effective = self.gate.effective_tool_policy
        (self.home / "config.yaml").write_text(
            "plugins:\n  entries:\n    factonio:\n      settings:\n        default_merge_policy: auto\n"
            "        default_publish_policy: auto\n", encoding="utf-8")
        for tool in ("factonio_land_change", "factonio_publish_change"):
            for repo in ("nope/missing", None, "", 7):
                with self.subTest(tool=tool, repo=repo):
                    self.assertEqual(effective(tool, repo), "ask")
        _set_repo_field("acme-sample", publish_policy="sometimes", merge_policy=None)
        self.assertEqual((effective("factonio_publish_change", REPO), effective("factonio_land_change", REPO)), ("ask", "ask"))

    def test_ask_blocks_when_no_human_can_approve(self):
        for session in ({"off": True}, {"yolo": True}, {"human": False}):
            for tool, args, surface in (("factonio_land_change", self.merge_args, "hermes factonio land-change"),
                                        ("factonio_publish_change", self.publish_args, "hermes factonio publish-change")):
                with self.subTest(session=session, tool=tool), self._session(**session):
                    out = self.hook(tool_name=tool, args=args)
                    self.assertEqual(out["action"], "block")
                    self.assertIn(surface, out["message"])
                    self.assertIn("Dashboard", out["message"])
        res, gh = self._merge_tool(self.merge_args)
        self.assertEqual((res["ok"], gh.calls), (False, []))

    def test_pending_prompt_is_not_authorizing_until_a_human_approves(self):
        with self._session():
            out = self.hook(tool_name="factonio_land_change", args={**self.merge_args, "repo": "acme-sample",
                                                                 "expected_head_sha": SHA.upper()})
        self.assertEqual(out["action"], "approve")
        self.assertRegex(out["rule_key"], rf"^factonio_land_change:acme-sample:21@{SHA}:[0-9a-f]{{16}}:[0-9a-f]{{24}}$")
        for part in ("acme-sample", "#21", SHA, "squash", "delete_branch=True", "allow_patch_continuity=False",
                     "allow_stacked_merge=False", "fetch=False"):
            self.assertIn(part, out["message"])
        self._refused_before_domain("factonio_land_change", self.merge_args)  # asked, not yet answered
        self.gate.post_approval_response(pattern_key=f"plugin_rule:{out['rule_key']}", choice="session")
        res, _ = self._merge_tool(self.merge_args)  # owner/repo spelling + lowercase SHA bind to the same key
        self.assertTrue(res["merged"], res)
        res, gh = self._merge_tool(self.merge_args)  # one-shot
        self.assertEqual((res["ok"], gh.calls), (False, []))
        self.assertIn("one-shot", res["error"])

    def test_every_non_approving_outcome_arms_nothing_and_resolves_once(self):
        outcomes: tuple[dict[str, Any], ...] = (
            {"choice": "deny"}, {"choice": "timeout"}, {"choice": "cancelled"}, {"choice": "notify_failed"},
            {"choice": "smart_approve", "decided_by": "aux_llm"}, {"choice": "once", "decided_by": " AUX_LLM "},
            {"choice": "ONCE"}, {"choice": ""}, {"choice": None}, {"choice": ["once"]},
        )
        for extra in outcomes:
            for tool, args in (("factonio_land_change", self.merge_args), ("factonio_publish_change", self.publish_args)):
                with self.subTest(extra=extra, tool=tool):
                    out = self._approve(tool, args, **extra)
                    self._refused_before_domain(tool, args)
                    self.gate.post_approval_response(pattern_key=f"plugin_rule:{out['rule_key']}", choice="once")
                    self._refused_before_domain(tool, args)  # a resolved prompt never re-resolves
        self.assertEqual((self.gate._PENDING_ESCALATIONS, self.gate._AUTHORIZED_ESCALATIONS), ({}, []))
        self.gate.post_approval_response(pattern_key="plugin_rule:unknown", choice="once")
        self.gate.post_approval_response(pattern_key=None, choice="once")
        self.assertEqual(self.gate._AUTHORIZED_ESCALATIONS, [])

    def test_expired_prompts_and_authorizations_fail_closed_and_pending_is_bounded(self):
        now = [1000.0]
        with mock.patch.object(self.gate, "_clock", side_effect=lambda: now[0]):
            with self._session():
                out = self.hook(tool_name="factonio_land_change", args=self.merge_args)
            now[0] += 600.5
            self.gate.post_approval_response(pattern_key=f"plugin_rule:{out['rule_key']}", choice="once")
            self._refused_before_domain("factonio_land_change", self.merge_args)
            self._approve("factonio_land_change", self.merge_args)
            now[0] += 600.5
            self._refused_before_domain("factonio_land_change", self.merge_args)
            with self._session():
                for number in range(1, 80):
                    self.hook(tool_name="factonio_land_change", args={**self.merge_args, "change_id": number})
        self.assertEqual(len(self.gate._PENDING_ESCALATIONS), 32)

    def test_changed_merge_arguments_are_refused_before_merge_pr(self):
        self._approve("factonio_land_change", self.merge_args)
        for tampered in ({"delete_branch": False}, {"allow_patch_continuity": True}, {"allow_stacked_merge": True},
                         {"fetch": True}, {"method": "rebase"}, {"change_id": 22}, {"expected_head_sha": "b" * 40},
                         {"repo": "acme/other"}, {"expected_head_sha": None}, {"delete_branch": None},
                         {"delete_branch": "true"}, {"fetch": 0}):
            with self.subTest(tampered=tampered):
                self._refused_before_domain("factonio_land_change", {**self.merge_args, **tampered})
        flagged = {**self.merge_args, "delete_branch": False, "fetch": True}
        self._approve("factonio_land_change", flagged)
        with mock.patch("factonio.entrypoints.agent_tools.land_change", return_value={"ok": True, "merged": True}) as fake:
            self.assertTrue(_tool("factonio_land_change")(flagged)["merged"])
        self.assertEqual(fake.call_args.kwargs["delete_branch"], False)
        self.assertEqual(fake.call_args.kwargs["fetch"], True)
        res, _ = self._merge_tool(self.merge_args)  # the first approval was left untouched by the refusals
        self.assertTrue(res["merged"], res)
        self._refused_before_domain("factonio_land_change", flagged)

    def test_changed_publish_arguments_are_refused_before_publish_pr(self):
        publish = _tool("factonio_publish_change")
        out = self._approve("factonio_publish_change", self.publish_args)
        self.assertRegex(out["rule_key"], rf"^factonio_publish_change:acme-sample:feat/a@{SHA}:[0-9a-f]{{16}}:[0-9a-f]{{24}}$")
        for part in ("'Add a'", "base_branch main", "draft=False", "remote origin", "body: 0 chars"):
            self.assertIn(part, out["message"])
        for tampered in ({"title": "Other"}, {"branch": "feat/b"}, {"body": "x"}, {"base_branch": "dev"},
                         {"draft": True}, {"remote": "fork"}, {"body_file": "/tmp/body.md"}, {"draft": "false"}):
            with self.subTest(tampered=tampered):
                self._refused_before_domain("factonio_publish_change", {**self.publish_args, **tampered})
        explicit = {**self.publish_args, "base_branch": "main", "body": None, "draft": False, "remote": "origin"}
        with mock.patch("factonio.entrypoints.agent_tools.publish_pr", return_value={"ok": True, "published": True}) as fake:
            self.assertTrue(publish(explicit)["published"])  # explicit defaults normalize to the approved call
            self.assertFalse(publish(self.publish_args)["ok"])
        self.assertEqual(fake.call_count, 1)

    def test_auto_policy_still_rejects_non_boolean_flags_before_the_domain_call(self):
        from factonio.repos import update_repo

        update_repo(REPO, merge_policy="auto", publish_policy="auto")
        # publish_pr's own strict `draft` refusal (with its refused trail row) is pinned in tests/test_publish_pr.py.
        for name in ("delete_branch", "allow_patch_continuity", "allow_stacked_merge", "fetch"):
            for bad in ("false", "true", 0, None):
                with self.subTest(flag=name, bad=bad), mock.patch("factonio.entrypoints.agent_tools.land_change") as spy:
                    res = _tool("factonio_land_change")({**self.merge_args, name: bad})
                    self.assertEqual((res["ok"], spy.call_count), (False, 0), res)
                    self.assertIn(f"{name} must be a boolean", res["error"])
        with mock.patch("factonio.entrypoints.agent_tools.land_change", return_value={"ok": True}) as fake:
            _tool("factonio_land_change")(self.merge_args)
            _tool("factonio_land_change")({**self.merge_args, "delete_branch": False, "fetch": False})
        defaults, explicit = (c.kwargs for c in fake.call_args_list)
        self.assertEqual({k: defaults[k] for k in ("delete_branch", "allow_patch_continuity", "allow_stacked_merge", "fetch")},
                         {"delete_branch": True, "allow_patch_continuity": False, "allow_stacked_merge": False, "fetch": False})
        self.assertEqual((explicit["delete_branch"], explicit["fetch"]), (False, False))
        with mock.patch("factonio.entrypoints.agent_tools.publish_pr", return_value={"ok": True}) as fake:
            _tool("factonio_publish_change")(self.publish_args)
            _tool("factonio_publish_change")({**self.publish_args, "draft": False})
        self.assertEqual([c.kwargs["draft"] for c in fake.call_args_list], [False, False])

    def test_approved_merge_runs_the_clearance_time_method_after_a_repo_method_change(self):
        from factonio.repos import update_repo

        update_repo(REPO, merge_method="rebase")
        self._approve("factonio_land_change", self.merge_args)
        real_consume = self.gate.consume_authorized_escalation

        def consume_then_owner_edits(key: Any) -> bool:
            ok = real_consume(key)
            update_repo(REPO, merge_method="merge")  # the owner changes merge_method right after clearance
            return ok

        with mock.patch.object(self.gate, "consume_authorized_escalation", side_effect=consume_then_owner_edits):
            res, gh = self._merge_tool(self.merge_args)
        self.assertTrue(res["merged"], res)
        self.assertEqual(gh.merge_flags(), ["--rebase"])

    def test_approved_publish_runs_the_clearance_time_base_after_a_default_branch_change(self):
        from factonio.repos import update_repo

        self._approve("factonio_publish_change", self.publish_args)  # base_branch omitted: resolved to main
        real_consume = self.gate.consume_authorized_escalation

        def consume_then_owner_edits(key: Any) -> bool:
            ok = real_consume(key)
            update_repo(REPO, default_branch="release")
            return ok

        with mock.patch.object(self.gate, "consume_authorized_escalation", side_effect=consume_then_owner_edits), \
                mock.patch("factonio.entrypoints.agent_tools.publish_pr", return_value={"ok": True, "published": True}) as fake:
            self.assertTrue(_tool("factonio_publish_change")(self.publish_args)["published"])
        self.assertEqual(fake.call_args.kwargs["base_branch"], "main")

    def test_land_prompt_labels_a_numeric_local_branch_as_a_branch_and_a_forge_number_as_a_change(self):
        flags = (True, False, False, False)
        local = self.gate._approval_message(("factonio_land_change", "local-app", "123", "a" * 40, "merge", *flags, "main"))
        forge = self.gate._approval_message(("factonio_land_change", REPO, "123", "a" * 40, "squash", *flags, None))
        self.assertIn("Land change branch 123 in local-app onto branch main", local)
        self.assertNotIn("#123", local)
        self.assertIn(f"Land change #123 in {REPO} at head", forge)

    def test_local_landing_approval_binds_and_enforces_its_destination_branch(self):
        from factonio.repos import add_repo, update_repo
        from tests._repo_fixtures import _commit, _git, _git_env, seed_local_verification
        from tests.test_local_and_ghes_repos import _local_git

        checkout = _local_git(self.home, "loc", branch="main")
        with _git_env():
            _git(checkout, "branch", "release")
            _git(checkout, "checkout", "-qb", "feature/x")
            sha = _commit(checkout, {"new.txt": "feature\n"}, "feature")
            _git(checkout, "checkout", "-q", "main")
        add_repo("local/app", local_path=str(checkout))
        seed_local_verification("local/app", "feature/x", sha, "release")
        args = {"repo": "local-app", "change_id": "feature/x", "expected_head_sha": sha, "delete_branch": False}
        release = _git(checkout, "rev-parse", "release").strip()

        prompt = self._approve("factonio_land_change", args)["message"]
        self.assertIn("onto branch main", prompt)
        before = self.gate.escalation_key("factonio_land_change", args)
        update_repo("local-app", default_branch="release")  # redirect after consent: the approval no longer matches
        self.assertNotEqual(self.gate.escalation_key("factonio_land_change", args), before)
        self._refused_before_domain("factonio_land_change", args)

        self._approve("factonio_land_change", args)  # approved onto release, then redirected after clearance
        real_consume = self.gate.consume_authorized_escalation

        def consume_then_redirect(key: Any) -> bool:
            ok = real_consume(key)
            update_repo("local-app", default_branch="main")
            return ok

        with mock.patch.object(self.gate, "consume_authorized_escalation", side_effect=consume_then_redirect):
            res = _tool("factonio_land_change")(args)
        self.assertEqual((res["merged"], res["refused"]), (False, True), res)
        self.assertIn("Destination mismatch", res["error"])
        self.assertEqual(_git(checkout, "rev-parse", "release").strip(), release)

    def test_e2e_hermes_denial_timeout_or_cancel_leaves_handlers_closed(self):
        for answer in ("deny", "timeout", "cancelled"):
            for tool, args in (("factonio_land_change", self.merge_args), ("factonio_publish_change", self.publish_args)):
                with self.subTest(answer=answer, tool=tool), self._hermes_gate(answer) as prompt:
                    from hermes_cli.plugins import _dispatch_pre_tool_call_hooks

                    block, _ = _dispatch_pre_tool_call_hooks(tool, args)
                    self.assertIsNotNone(block)
                    self.assertEqual(prompt.call_count, 1)
                    self._refused_before_domain(tool, args)
        self.assertEqual(self.gate._AUTHORIZED_ESCALATIONS, [])

    def test_e2e_session_or_always_answers_are_never_reused_from_the_hermes_cache(self):
        from hermes_cli.plugins import _dispatch_pre_tool_call_hooks

        squash = {**self.merge_args, "method": "squash"}
        for answer in ("session", "always"):
            with self.subTest(answer=answer), self._hermes_gate(answer) as prompt:
                self.assertEqual(_dispatch_pre_tool_call_hooks("factonio_land_change", squash)[0], None)
                res, _ = self._merge_tool(squash)
                self.assertTrue(res["merged"], res)
                for again in ({**squash, "method": "rebase"}, squash):
                    self.assertEqual(_dispatch_pre_tool_call_hooks("factonio_land_change", again)[0], None)
                self.assertEqual(prompt.call_count, 3)
                publish_calls = (self.publish_args, {**self.publish_args, "title": "Other"},
                                 {**self.publish_args, "base_branch": "dev"}, {**self.publish_args, "draft": True},
                                 {**self.publish_args, "body": "more"}, self.publish_args)
                for args in publish_calls:
                    self.assertEqual(_dispatch_pre_tool_call_hooks("factonio_publish_change", args)[0], None)
                self.assertEqual(prompt.call_count, 3 + len(publish_calls))

    @contextlib.contextmanager
    def _hermes_gate(self, answer: str) -> Iterator[mock.MagicMock]:
        """Hermes's real `pre_tool_call` dispatch, `request_tool_approval`, session/permanent approval cache and
        `post_approval_response` firing, with only the human's CLI answer and Factonio's hook wiring stubbed."""
        from tools import approval

        hooks = {"pre_tool_call": self.hook, "post_approval_response": self.gate.post_approval_response}

        def invoke(event: str, **kw: Any) -> list[Any]:
            return [hooks[event](**kw)] if event in hooks else []

        with contextlib.ExitStack() as stack:
            stack.enter_context(self._session())
            stack.enter_context(mock.patch("hermes_cli.lifecycle.invoke_hook", side_effect=invoke))
            stack.enter_context(mock.patch.object(approval, "_yolo_active", return_value=False))
            stack.enter_context(mock.patch.object(approval.approval_context, "_get_approval_mode",
                                                  return_value="manual"))
            stack.enter_context(mock.patch.object(approval, "get_current_session_key", return_value="policy-e2e"))
            stack.enter_context(mock.patch.object(approval, "_presence", return_value=(None, True, False, False)))
            yield stack.enter_context(mock.patch.object(approval, "prompt_dangerous_approval", return_value=answer))

    def test_authorizations_are_consumed_once_across_threads(self):
        import threading

        self._approve("factonio_land_change", self.merge_args)
        key = self.gate.escalation_key("factonio_land_change", self.merge_args)
        wins: list[bool] = []
        threads = [threading.Thread(target=lambda: wins.append(self.gate.consume_authorized_escalation(key)))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(wins), [False] * 7 + [True])

    def test_missing_binding_inputs_block_the_hook(self):
        with self._session():
            for args in ({"repo": REPO, "change_id": 21}, {**self.merge_args, "expected_head_sha": "abc123"},
                         {**self.merge_args, "change_id": True}, {**self.merge_args, "method": "octopus"},
                         {**self.merge_args, "repo": "nope/missing"}, {**self.merge_args, "delete_branch": "yes"},
                         {**self.merge_args, "fetch": None}, None):
                with self.subTest(args=args):
                    self.assertEqual(self.hook(tool_name="factonio_land_change", args=args)["action"], "block")
            for bad in ({"title": " padded"}, {"title": "two\nlines"}, {"branch": ""}, {"title": None},
                        {"body_file": "/tmp/b.md"}, {"body": 3}, {"draft": 1}, {"base_branch": ""}, {"remote": None}):
                with self.subTest(bad=bad):
                    out = self.hook(tool_name="factonio_publish_change", args={**self.publish_args, **bad})
                    self.assertEqual(out["action"], "block")
        self.assertEqual(self.gate._PENDING_ESCALATIONS, {})

    def test_hook_fails_closed_on_internal_error(self):
        with mock.patch.object(self.gate, "policy_gate_directive", side_effect=RuntimeError("boom")):
            out = self.hook(tool_name="factonio_land_change", args=self.merge_args)
        self.assertEqual(out["action"], "block")

    def test_session_probes_use_public_hermes_signals_and_fail_closed(self):
        gate = self.gate
        for approvals, off in (({"mode": False}, True), ({"mode": "off"}, True), ({"mode": "manual"}, False),
                               ({"mode": "Smart"}, False), ({}, False), ({"mode": "bogus"}, True), ("x", True)):
            with self.subTest(approvals=approvals), \
                    mock.patch("hermes_cli.config.load_config_readonly", return_value={"approvals": approvals}):
                self.assertIs(gate._approvals_off(), off)
        with mock.patch("hermes_cli.config.load_config_readonly", side_effect=OSError("unreadable")):
            self.assertTrue(gate._approvals_off())
        clean = {k: "" for k in ("HERMES_YOLO_MODE", "HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK",
                                 "HERMES_CRON_SESSION", "HERMES_SINGLE_QUERY_SESSION", "HERMES_SESSION_PLATFORM")}
        with mock.patch.dict(os.environ, clean):
            self.assertFalse(gate._yolo_active())
            self.assertFalse(gate._interactive_human())
            with mock.patch("tools.approval.is_current_session_yolo_enabled", return_value=True):
                self.assertTrue(gate._yolo_active())
            with mock.patch("tools.approval.is_current_session_yolo_enabled", side_effect=RuntimeError):
                self.assertTrue(gate._yolo_active())
            for env, human in (({"HERMES_YOLO_MODE": "1"}, None), ({"HERMES_INTERACTIVE": "1"}, True),
                               ({"HERMES_INTERACTIVE": "1", "HERMES_CRON_SESSION": "1"}, False),
                               ({"HERMES_EXEC_ASK": "1", "HERMES_SESSION_PLATFORM": "webhook"}, False),
                               ({"HERMES_SESSION_PLATFORM": "telegram"}, True)):
                with self.subTest(env=env), mock.patch.dict(os.environ, env):
                    if human is None:
                        self.assertTrue(gate._yolo_active())
                    else:
                        self.assertIs(gate._interactive_human(), human)
            with mock.patch.dict(os.environ, {"HERMES_INTERACTIVE": "1"}), \
                    mock.patch("gateway.session_finite.finite_turn_required", return_value=True):
                self.assertFalse(gate._interactive_human())


class TestCompletionBarrierGate(unittest.TestCase):
    """`pre_tool_call` keeps a Factonio worker's `kanban_complete` summary/result barrier-clean, so the Dashboard/API
    never scrub it to `[redacted]`; structured metadata, non-workers and every other tool pass untouched."""

    LEAKS = ("see holdout/s1.md", "Hold-Out scenarios", "4 HOLD_OUTS passed", "\uff48\uff4f\uff4c\uff44\uff4f\uff55\uff54",
             "hold\u200bout", "hold\x1b[31mout", "h o l d o u t / s1.md", "hold\x00out")

    def setUp(self) -> None:
        from factonio.entrypoints import agent_tools

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(isolated_hermes_home())
        stack.enter_context(_no_worker_env())
        stack.enter_context(mock.patch.dict(os.environ, {"HERMES_PROFILE": ""}))
        self.gate = agent_tools
        self.hook = agent_tools.make_pre_tool_call_hook(None)
        self.clean = {"summary": "4 hidden verification scenarios passed", "result": "ok",
                      "metadata": {"holdout_count": 4}}

    def test_fields_flag_only_offending_summary_and_result_strings(self):
        from factonio.foundation.vocabulary import contains_holdout_reference

        fields = self.gate.completion_barrier_fields
        for leak in self.LEAKS:
            with self.subTest(leak=leak):
                self.assertTrue(contains_holdout_reference(leak))
                self.assertEqual(fields({"summary": leak, "result": "ok"}), ("summary",))
                self.assertEqual(fields({"summary": "ok", "result": leak}), ("result",))
                self.assertEqual(fields({"result": leak, "summary": leak}), ("summary", "result"))
        for args in (self.clean, {"summary": "hold out for owner review"}, {"summary": None, "result": 3}, {}, None,
                     "holdout/s1.md", ["summary"], {"metadata": {"note": "holdout/s1.md"}, "title": "holdout"}):
            with self.subTest(args=args):
                self.assertEqual(fields(args), ())

    def test_decision_blocks_workers_only_with_a_barrier_clean_actionable_message(self):
        from factonio.foundation.vocabulary import contains_holdout_reference

        decide = self.gate.decide_completion_barrier_gate
        leak = {"summary": "holdout/s1.md passed", "result": "HOLDOUT ok", "metadata": {"holdout_count": 4}}
        self.assertIsNone(decide(is_worker=False, args=leak))
        self.assertIsNone(decide(is_worker=True, args=self.clean))
        for args, named in ((leak, "summary, result"), ({"summary": "holdouts"}, "summary"),
                            ({"result": "hold-out"}, "result")):
            with self.subTest(named=named):
                out = decide(is_worker=True, args=args)
                assert out is not None
                self.assertEqual(out["action"], "block")
                msg = out["message"]
                self.assertIn(f"kanban_complete {named} mentions", msg)
                for phrase in ("[redacted]", "hidden verification scenarios", "prose verification scenarios", "retry"):
                    self.assertIn(phrase, msg)
                self.assertNotIn("s1.md", msg)
                self.assertFalse(contains_holdout_reference(msg))

    def test_worker_signals_gate_the_hook_and_non_workers_pass(self):
        import types

        leak = {"summary": "holdout/s1.md passed"}
        self.assertIsNone(self.hook(tool_name="kanban_complete", args=leak))
        for label, ctx, env in (("kanban run", None, {"HERMES_KANBAN_TASK": "t_w"}),
                                ("ctx profile", types.SimpleNamespace(profile_name="factonio"), {}),
                                ("env profile", None, {"HERMES_PROFILE": "factonio"})):
            with self.subTest(label), mock.patch.dict(os.environ, env):
                hook = self.gate.make_pre_tool_call_hook(ctx)
                self.assertEqual(hook(tool_name="kanban_complete", args=leak)["action"], "block")
                self.assertIsNone(hook(tool_name="kanban_complete", args=self.clean))
                self.assertIsNone(hook(tool_name="kanban_complete", args={"summary": "hold out for owner review"}))

    def test_other_tools_skip_the_completion_gate_and_policy_gate_is_unchanged(self):
        with mock.patch.object(self.gate, "is_worker_profile", side_effect=AssertionError("not fast")), \
                mock.patch.object(self.gate, "contains_holdout_reference", side_effect=AssertionError("not fast")):
            for name in ("terminal", "factonio_change_gate", "factonio_add_repo", ""):
                self.assertIsNone(self.hook(tool_name=name, args={"summary": "holdout/s1.md"}))
                self.assertIsNone(self.gate.completion_barrier_directive(None, name, {"summary": "holdout"}))
        with mock.patch.object(self.gate, "policy_gate_directive", return_value={"action": "approve"}) as policy, \
                mock.patch.object(self.gate, "completion_barrier_directive") as barrier:
            self.assertEqual(self.hook(tool_name="factonio_land_change", args={}), {"action": "approve"})
        self.assertEqual((policy.call_count, barrier.call_count), (1, 0))

    def test_completion_gate_fails_closed_with_a_scrubbed_message(self):
        from factonio.foundation.vocabulary import contains_holdout_reference

        for target in ("completion_barrier_directive", "is_worker_profile"):
            with self.subTest(target=target), \
                    mock.patch.object(self.gate, target, side_effect=RuntimeError("read holdout/s1.md failed")):
                out = self.hook(tool_name="kanban_complete", args=self.clean)
            self.assertEqual(out["action"], "block")
            self.assertIn("completion barrier gate failed closed: [redacted]", out["message"])
            self.assertFalse(contains_holdout_reference(out["message"]))

    def test_e2e_hermes_dispatch_blocks_then_allows_a_rephrased_retry(self):
        from hermes_cli.plugins import _dispatch_pre_tool_call_hooks

        def invoke(event: str, **kw: Any) -> list[Any]:
            return [self.hook(**kw)] if event == "pre_tool_call" else []

        with mock.patch("hermes_cli.lifecycle.invoke_hook", side_effect=invoke), \
                mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_w"}):
            block, _ = _dispatch_pre_tool_call_hooks("kanban_complete", {"summary": "all holdouts passed"})
            self.assertIsNotNone(block)
            self.assertIn("[redacted]", str(block))
            self.assertEqual(_dispatch_pre_tool_call_hooks("kanban_complete", self.clean)[0], None)


if __name__ == "__main__":
    unittest.main()
