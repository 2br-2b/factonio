"""Clean-room tests for `hermes factonio update|edit` CLI and the `factonio_update_repo` agent tool."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _make_repo, harness_cli

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


class _FakeCtx:
    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any) -> None:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}


def _register(home: Path, spec: str = "acme/sample") -> dict:
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    (local / ".git").mkdir(parents=True, exist_ok=True)
    return add_repo(spec, local_path=str(local), clone=False, inspect_remote=False)


def _store(home: Path) -> dict:
    return json.loads((home / "plugin-data" / "factonio" / "repos.json").read_text(encoding="utf-8"))


class TestUpdateCli(unittest.TestCase):
    @staticmethod
    def _cli():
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

    def test_update_and_edit_alias(self):
        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()

            code, out, _ = run("update", "acme/sample", "--merge-policy", "ask", "--max-retries", "5")
            self.assertEqual(code, 0)
            self.assertIn("Updated acme/sample", out)
            stored = _store(home)["acme-sample"]
            self.assertEqual((stored["merge_policy"], stored["max_retries"]), ("ask", 5))
            self.assertNotIn("max_fix_rounds", stored)

            code, out, _ = run(
                "edit", "acme-sample", "--default-branch", "develop",
                "--design-provider", "hermes", "--design-approval", "auto", "--json",
            )
            self.assertEqual(code, 0)
            res = json.loads(out)
            self.assertTrue(res["ok"])
            self.assertEqual(res["updated_fields"], ["default_branch", "design_approval", "design_provider"])
            self.assertEqual(res["repo"]["merge_policy"], "ask")

            code, out, _ = run("--json", "update", "acme/sample", "--design-provider", "inherit", "--design-approval", "inherit")
            self.assertEqual(code, 0)
            res = json.loads(out)
            self.assertNotIn("design_provider", res["repo"])
            self.assertNotIn("design_approval", _store(home)["acme-sample"])

            code, out, _ = run("list")
            self.assertEqual(code, 0)
            self.assertIn("branch=develop", out)
            self.assertIn("merge=ask", out)
            self.assertIn("max_retries=5", out)

    def test_update_errors_exit_nonzero(self):
        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()
            before = _store(home)

            code, _, err = run("update", "acme/sample")
            self.assertEqual(code, 1)
            self.assertIn("Error:", err)

            code, out, _ = run("update", "acme/sample", "--json")
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])

            code, out, _ = run("--json", "update", "nope/missing", "--merge-policy", "ask")
            self.assertEqual(code, 1)
            self.assertIn("not registered", json.loads(out)["error"])

            code, _, err = run("update", "acme/sample", "--max-retries", "0")
            self.assertEqual(code, 1)
            self.assertIn("max_retries", err)

            for argv in (("update", "acme/sample", "--max-fix-rounds", "4"), ("add", "acme/sample", "--max-fix-rounds", "4")):
                with self.subTest(argv=argv), mock.patch("factonio.repos._run_gh") as gh:
                    code, _, err = run(*argv)
                    self.assertEqual(code, 2)
                    self.assertIn("unrecognized arguments: --max-fix-rounds", err)
                    gh.assert_not_called()

            code, _, err = run("update", "acme/sample", "--default-branch", "a..b")
            self.assertEqual(code, 1)

            code, _, _ = run("update", "acme/sample", "--merge-policy", "always")
            self.assertNotEqual(code, 0)

            self.assertEqual(_store(home), before)

    def test_usage_mentions_update(self):
        with isolated_hermes_home():
            run = self._cli()
            code, out, _ = run()
            self.assertEqual(code, 0)
            self.assertIn("update", out)

    def test_worker_profile_cli_refuses_owner_only_fields_and_owner_commands(self):
        sha = "a" * 40
        with isolated_hermes_home() as home, mock.patch.dict("os.environ", {"HERMES_KANBAN_TASK": "t_worker"}):
            _register(home)
            run = self._cli()
            before = _store(home)
            for argv in (("update", "acme/sample", "--merge-policy", "auto"),
                         ("update", "acme/sample", "--publish-policy", "auto", "--max-retries", "4"),
                         ("update", "acme/sample", "--clear-generated-rebuild-command"),
                         ("update", "acme/sample", "--default-rigor", "inherit"),
                         ("add", "acme/sample", "--no-clone", "--gate-verify-on-ci", "never"),
                         ("add", "acme/sample", "--no-clone", "--merge-policy", "auto"),
                         ("land-change", "acme/sample", "7", "--expected-head-sha", sha),
                         ("publish-change", "acme/sample", "feat", "--expected-head-sha", sha, "--title", "t"),
                         ("countersign", "acme/sample", "7", "--expected-head-sha", sha, "--card", "t_1", "--why", "ok",
                          "--confirm"),
                         ("countersign", "acme/sample", "7", "--revoke", "d_1", "--why", "ok", "--confirm")):
                with self.subTest(argv=argv), mock.patch("factonio.repos._run_gh") as gh, \
                        mock.patch("factonio.repos._run_git") as git:
                    code, out, _ = run("--json", *argv)
                    self.assertEqual(code, 1, out)
                    self.assertRegex(json.loads(out)["error"], "Owner-only|owner-only")
                    gh.assert_not_called()
                    git.assert_not_called()
            self.assertEqual(_store(home), before)
            code, out, _ = run("update", "acme/sample", "--max-retries", "4", "--default-branch", "develop")
            self.assertEqual(code, 0, out)
            self.assertEqual(_store(home)["acme-sample"]["max_retries"], 4)

    def test_owner_land_change_cli_forwards_every_flag_and_exit_code(self):
        sha = "B" * 40
        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()
            merged = {"ok": True, "merged": True, "queued": False, "head_sha": sha.lower(), "method": "rebase"}
            with mock.patch("factonio.entrypoints.commands.land_change", return_value=merged) as merge:
                code, out, _ = run("land-change", "acme/sample", "7", "--expected-head-sha", sha, "--method", "rebase",
                                   "--keep-branch", "--allow-patch-continuity", "--allow-stacked-merge", "--fetch",
                                   "--workstream", "ten", "--card-id", "t_1")
            self.assertEqual(code, 0, out)
            self.assertIn("Landed acme/sample#7", out)
            merge.assert_called_once_with(
                "acme/sample", "7", expected_head_sha=sha.lower(), method="rebase", delete_branch=False,
                allow_patch_continuity=True, allow_stacked_merge=True, fetch=True, workstream="ten", card_id="t_1",
                actor="cli",
            )
            refused = {"ok": False, "merged": False, "queued": False, "refused": True, "error": "PR failed merge gate"}
            with mock.patch("factonio.entrypoints.commands.land_change", return_value=refused):
                code, out, _ = run("land-change", "acme/sample", "7", "--expected-head-sha", sha, "--json")
            self.assertEqual((code, json.loads(out)["refused"]), (1, True))
            with mock.patch("factonio.entrypoints.commands.land_change") as merge:
                code, out, _ = run("--json", "land-change", "acme/sample", "7", "--expected-head-sha", "abc123")
                merge.assert_not_called()
            self.assertEqual(code, 1)
            self.assertIn("expected_head_sha", json.loads(out)["error"])

    def test_owner_countersign_cli_requires_confirmation_rationale_and_a_failing_set(self):
        sha = "A" * 40
        with isolated_hermes_home() as home:
            _register(home)
            run = self._cli()
            base = ("countersign", "acme/sample", "7", "--expected-head-sha", sha)
            for argv, needle in (((*base, "--card", "t_1", "--why", "ok"), "--confirm"),
                                 ((*base, "--card", "t_1", "--why", "   ", "--confirm"), "--why"),
                                 ((*base, "--why", "ok", "--confirm"), "--card"),
                                 (("countersign", "acme/sample", "7", "--card", "t_1", "--why", "ok", "--confirm"),
                                  "--expected-head-sha"),
                                 ((*base, "--revoke", "d_1", "--why", "ok", "--confirm"), "--revoke")):
                with self.subTest(argv=argv), mock.patch("factonio.entrypoints.commands.countersign_change") as cs, \
                        mock.patch("factonio.entrypoints.commands.revoke_countersign") as revoke:
                    code, out, _ = run("--json", *argv)
                    cs.assert_not_called()
                    revoke.assert_not_called()
                self.assertEqual(code, 1, out)
                self.assertIn(needle, json.loads(out)["error"])
            row = {"id": "d_1", "evidence": {"repo": "acme/sample", "change_id": 7, "head_sha": sha.lower()}}
            done = {"ok": True, "countersign": row, "reconciled": None}
            with mock.patch("factonio.entrypoints.commands.countersign_change", return_value=done) as cs:
                code, out, _ = run(*base, "--card", "t_2", "--card", "t_1", "--panel", "vp_1", "--why", "risk ok",
                                   "--confirm", "--workstream", "ws")
            self.assertEqual((code, "Countersigned acme/sample#7" in out), (0, True), out)
            cs.assert_called_once_with("acme/sample", "7", expected_head_sha=sha, verify_card_ids=["t_2", "t_1"],
                                       panel_id="vp_1", why="risk ok", actor="cli", workstream="ws")
            from factonio.repos.countersign import CountersignConflictError

            conflict = CountersignConflictError("mismatch", {"verify_card_ids": ["t_9"], "panel_id": None})
            with mock.patch("factonio.entrypoints.commands.countersign_change", side_effect=conflict):
                code, out, _ = run("--json", *base, "--card", "t_1", "--why", "ok", "--confirm")
            self.assertEqual(code, 1)
            self.assertIn("['t_9']", json.loads(out)["error"])
            revoked = {"ok": True, "revoked": {"id": "d_2", "supersedes_id": "d_1"}}
            with mock.patch("factonio.entrypoints.commands.revoke_countersign", return_value=revoked) as revoke:
                code, out, _ = run("countersign", "acme/sample", "7", "--revoke", "d_1", "--why", "no", "--confirm")
            self.assertEqual((code, "Revoked countersign d_1" in out), (0, True), out)
            revoke.assert_called_once_with("acme/sample", "7", "d_1", why="no", actor="cli")


class TestUpdateRepoTool(unittest.TestCase):
    def _tools(self) -> dict[str, dict[str, Any]]:
        from factonio.entrypoints.agent_tools import register_tools

        ctx = _FakeCtx()
        register_tools(ctx)
        return ctx.tools

    def test_tool_schema(self):
        from factonio.repos import AGENT_EDITABLE_REPO_FIELDS, EDITABLE_REPO_FIELDS, OWNER_ONLY_REPO_FIELDS

        self.assertEqual(set(AGENT_EDITABLE_REPO_FIELDS) | OWNER_ONLY_REPO_FIELDS, set(EDITABLE_REPO_FIELDS))
        self.assertFalse(set(AGENT_EDITABLE_REPO_FIELDS) & OWNER_ONLY_REPO_FIELDS)
        self.assertIn("specialist_reviewers", OWNER_ONLY_REPO_FIELDS)
        tools = self._tools()
        schema = tools["factonio_update_repo"]["schema"]
        props = schema["parameters"]["properties"]
        self.assertEqual(schema["parameters"]["required"], ["repo"])
        self.assertEqual(set(props), {"repo", *AGENT_EDITABLE_REPO_FIELDS})
        add_props = tools["factonio_add_repo"]["schema"]["parameters"]["properties"]
        self.assertFalse(OWNER_ONLY_REPO_FIELDS & set(add_props))
        self.assertEqual(props["merge_method"]["enum"], ["squash", "merge", "rebase", "inherit"])
        self.assertEqual(add_props["merge_method"]["enum"], ["squash", "merge", "rebase"])
        self.assertIn("inherit", props["design_provider"]["enum"])

    def test_tool_updates_only_supplied_fields_and_clears(self):
        with isolated_hermes_home() as home:
            _register(home)
            handler = self._tools()["factonio_update_repo"]["handler"]

            res = json.loads(handler({"repo": "acme/sample", "max_retries": 4, "design_provider": "off"}))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["updated_fields"], ["design_provider", "max_retries"])
            stored = _store(home)["acme-sample"]
            self.assertEqual(stored["merge_policy"], "ask")
            self.assertEqual(stored["design_provider"], "off")

            res = json.loads(handler({"repo": "acme-sample", "design_provider": None, "default_branch": "develop",
                                      "merge_method": "rebase", "max_retries": 2}))
            self.assertTrue(res["ok"], res)
            stored = _store(home)["acme-sample"]
            self.assertNotIn("design_provider", stored)
            self.assertEqual((stored["default_branch"], stored["merge_method"]), ("develop", "rebase"))

    def test_agent_tools_refuse_every_owner_only_field_with_zero_writes(self):
        from factonio.repos import OWNER_ONLY_REPO_FIELDS

        with isolated_hermes_home() as home:
            _register(home)
            tools = self._tools()
            update, add = tools["factonio_update_repo"]["handler"], tools["factonio_add_repo"]["handler"]
            before = _store(home)
            for field in sorted(OWNER_ONLY_REPO_FIELDS):
                for value in ("auto", None, ["make"]):
                    with self.subTest(field=field, value=value), mock.patch("factonio.repos._run_gh") as gh:
                        for handler, args in ((update, {"repo": "acme/sample"}),
                                              (add, {"repo": "acme/sample", "clone": True})):
                            res = json.loads(handler({**args, field: value, "max_retries": 4}))
                            self.assertFalse(res["ok"])
                            self.assertIn(f"Owner-only field(s) {field}", res["error"])
                            self.assertIn("hermes factonio add|update", res["error"])
                        gh.assert_not_called()
            self.assertEqual(_store(home), before)

    def test_agent_tools_reject_retired_max_fix_rounds_with_zero_writes(self):
        from factonio.repos import AGENT_EDITABLE_REPO_FIELDS, OWNER_ONLY_REPO_FIELDS

        self.assertEqual(AGENT_EDITABLE_REPO_FIELDS, ("merge_method", "max_retries", "default_branch", "design_provider"))
        self.assertFalse(OWNER_ONLY_REPO_FIELDS & set(AGENT_EDITABLE_REPO_FIELDS))
        with isolated_hermes_home() as home:
            _register(home)
            tools = self._tools()
            for name in ("factonio_update_repo", "factonio_add_repo"):
                self.assertNotIn("max_fix_rounds", tools[name]["schema"]["parameters"]["properties"])
            before = _store(home)
            for name, args in (("factonio_update_repo", {"repo": "acme/sample"}),
                               ("factonio_add_repo", {"repo": "acme/sample", "clone": True})):
                for extra in ({"max_fix_rounds": 4}, {"max_fix_rounds": 4, "max_retries": 4}):
                    with self.subTest(tool=name, extra=extra), mock.patch("factonio.repos._run_gh") as gh:
                        res = json.loads(tools[name]["handler"]({**args, **extra}))
                        self.assertEqual(res, {"ok": False, "error": "max_fix_rounds is no longer accepted: pass max_retries."})
                        gh.assert_not_called()
            self.assertEqual(_store(home), before)

    def test_tool_errors(self):
        with isolated_hermes_home() as home:
            _register(home)
            handler = self._tools()["factonio_update_repo"]["handler"]
            before = _store(home)
            for args in (
                {"repo": "acme/sample"},
                {"repo": "nope/missing", "merge_policy": "ask"},
                {"repo": "acme/sample", "max_retries": 0},
                {"repo": "acme/sample", "max_fix_rounds": 4},
                {"repo": "acme/sample", "path": "/tmp/evil"},
                {"repo": "acme/sample", "merge_policy": "always"},
            ):
                with self.subTest(args=args):
                    res = json.loads(handler(args))
                    self.assertFalse(res["ok"])
                    self.assertTrue(res["error"])
            self.assertEqual(_store(home), before)


_BAD_REBUILD_COMMANDS: tuple[Any, ...] = (
    "", [], "bun run build", ["bun", ""], ["  "], [" -rf"], ["bun", "a\nb"], ["bun\x00"], [True], [3], True, {},
    ["bun", None], ("bun",), ["bun", "\x7f"], ["/path/build "], [" bun", "run"], [" bun ", "run"],
)


class TestGeneratedRebuildCommandConfig(unittest.TestCase):
    """`generated_rebuild_command` registry, CLI, agent tool, and Dashboard API validation and persistence."""

    def test_strict_validator_domains(self):
        from factonio.config.config import resolve_generated_rebuild_command, strict_generated_rebuild_command

        for good in (["bun", "run", " a b "], ["/path/my build", " y", "x "], ["make"]):
            with self.subTest(good=good):
                self.assertEqual(strict_generated_rebuild_command(list(good), source="x"), good)
        for spaced in (["/path/build "], [" bun", "run"]):
            with self.subTest(spaced=spaced), self.assertRaisesRegex(ValueError, "leading or trailing whitespace"):
                strict_generated_rebuild_command(spaced, source="x")
        for bad in _BAD_REBUILD_COMMANDS:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                strict_generated_rebuild_command(bad, source="x")
        self.assertIsNone(resolve_generated_rebuild_command({"slug": "s"}))
        self.assertIsNone(resolve_generated_rebuild_command(None))
        self.assertEqual(resolve_generated_rebuild_command({"generated_rebuild_command": ["make"]}), ["make"])
        for stored in (None, "", [], "make"):
            with self.subTest(stored=stored), self.assertRaisesRegex(ValueError, "repos.s.generated_rebuild_command"):
                resolve_generated_rebuild_command({"slug": "s", "generated_rebuild_command": stored})

    def test_registry_add_update_clear_and_atomic_rejection(self):
        from unittest import mock

        from factonio.repos import add_repo, update_repo

        with isolated_hermes_home() as home:
            _register(home)
            before = _store(home)
            for bad in _BAD_REBUILD_COMMANDS:
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    update_repo("acme/sample", generated_rebuild_command=bad)
                with self.subTest(add=bad), mock.patch("factonio.repos._run_gh") as gh, self.assertRaises(ValueError):
                    add_repo("acme/sample", generated_rebuild_command=bad, clone=True)
                gh.assert_not_called()
            with self.assertRaises(ValueError):
                update_repo("acme/sample", generated_rebuild_command=["make"], max_retries=0)
            self.assertEqual(_store(home), before)

            res = update_repo("acme/sample", generated_rebuild_command=["bun", "run", "build:desktop"])
            self.assertEqual(res["updated_fields"], ["generated_rebuild_command"])
            self.assertEqual(_store(home)["acme-sample"]["generated_rebuild_command"], ["bun", "run", "build:desktop"])
            update_repo("acme/sample", merge_policy="ask")
            self.assertEqual(_store(home)["acme-sample"]["generated_rebuild_command"], ["bun", "run", "build:desktop"])
            update_repo("acme/sample", generated_rebuild_command=None)
            self.assertNotIn("generated_rebuild_command", _store(home)["acme-sample"])

            local = home / "dev" / "sample"
            add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False,
                     generated_rebuild_command=["make", "gen"])
            self.assertEqual(_store(home)["acme-sample"]["generated_rebuild_command"], ["make", "gen"])
            add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False)
            self.assertEqual(_store(home)["acme-sample"]["generated_rebuild_command"], ["make", "gen"])

    def test_cli_add_update_clear_list_and_errors(self):
        with isolated_hermes_home() as home:
            _register(home)
            run = TestUpdateCli()._cli()
            code, out, _ = run("update", "acme/sample", "--generated-rebuild-command", "bun run 'build:desktop x'")
            self.assertEqual(code, 0, out)
            self.assertIn("Generated rebuild: bun run 'build:desktop x'", out)
            self.assertEqual(_store(home)["acme-sample"]["generated_rebuild_command"],
                             ["bun", "run", "build:desktop x"])
            code, out, _ = run("list")
            self.assertIn("generated_rebuild=on]", out)

            before = _store(home)
            for bad in ("", "   ", "'unbalanced", "-rf /", "bun 'a\nb'", "'/path/build '", "' bun' run"):
                with self.subTest(bad=bad):
                    code, _, err = run("update", "acme/sample", "--generated-rebuild-command", bad)
                    self.assertEqual(code, 1, bad)
                    self.assertIn("Error:", err)
            code, _, _ = run("update", "acme/sample", "--generated-rebuild-command", "make",
                             "--clear-generated-rebuild-command")
            self.assertNotEqual(code, 0)
            self.assertEqual(_store(home), before)

            code, out, _ = run("update", "acme/sample", "--clear-generated-rebuild-command")
            self.assertEqual(code, 0)
            self.assertIn("Generated rebuild: none", out)
            self.assertNotIn("generated_rebuild_command", _store(home)["acme-sample"])

    def test_cli_add_persists_command(self):
        from unittest import mock

        with isolated_hermes_home() as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            run = TestUpdateCli()._cli()
            info = {"repo": "acme/sample", "url": "u", "default_branch": "main", "required_checks": [],
                    "has_required_checks": False}
            with mock.patch("factonio.repos.inspect_github_repo", return_value=info):
                code, out, _ = run("add", "acme/sample", "--path", str(local), "--no-clone",
                                   "--generated-rebuild-command", "npm run gen")
                self.assertEqual(code, 0, out)
                self.assertIn("Generated rebuild: npm run gen", out)
                code, _, err = run("add", "acme/sample", "--path", str(local), "--no-clone",
                                   "--generated-rebuild-command", "")
                self.assertEqual(code, 1)
                self.assertIn("generated-rebuild-command", err)
                for spaced in ("'/path/build '", "' bun' run"):
                    with self.subTest(spaced=spaced):
                        code, _, err = run("add", "acme/sample", "--path", str(local), "--no-clone",
                                           "--generated-rebuild-command", spaced)
                        self.assertEqual(code, 1)
                        self.assertIn("leading or trailing whitespace", err)
            self.assertEqual(_store(home)["acme-sample"]["generated_rebuild_command"], ["npm", "run", "gen"])

    def test_dashboard_serializes_validates_and_is_atomic(self):
        from fastapi import HTTPException

        from factonio.config.config import load_settings, save_settings
        from dashboard import plugin_api

        with isolated_hermes_home() as home:
            _register(home)
            repo = plugin_api._serialize_repo("acme-sample", _store(home)["acme-sample"], load_settings())
            self.assertIsNone(repo["generated_rebuild_command"])
            res = plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "generated_rebuild_command": ["make", "gen"]},
                                        profile=None)
            self.assertEqual(res["repo"]["generated_rebuild_command"], ["make", "gen"])
            before = _store(home)
            for bad in ("make gen", [], [""], ["-x"], [1], ["a\nb"], ["/path/build "], [" bun", "run"]):
                with self.subTest(bad=bad), self.assertRaises(HTTPException) as ctx:
                    plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "generated_rebuild_command": bad,
                                                                  "merge_policy": "ask"}, profile=None)
                self.assertEqual(ctx.exception.status_code, 422)
            self.assertEqual(_store(home), before)
            repos = _store(home)
            repos["acme-sample"]["generated_rebuild_command"] = "make gen"
            save_settings({"repos": repos})
            repo = plugin_api._serialize_repo("acme-sample", _store(home)["acme-sample"], load_settings())
            self.assertIsNone(repo["generated_rebuild_command"])
            plugin_api.patch_repo("acme-sample", payload={"confirmed": True, "generated_rebuild_command": None}, profile=None)
            self.assertNotIn("generated_rebuild_command", _store(home)["acme-sample"])

    def test_dashboard_get_single_repo_route(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api

        with isolated_hermes_home() as home:
            _register(home)
            app = FastAPI()
            app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
            client = TestClient(app)
            base = "/api/plugins/factonio/repos"
            self.assertEqual(client.patch(f"{base}/acme-sample", json={"confirmed": True, "generated_rebuild_command": ["make", "gen"]})
                             .status_code, 200)
            listed = {r["slug"]: r for r in client.get(base).json()["repos"]}
            resp = client.get(f"{base}/acme-sample")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["repo"]["generated_rebuild_command"], ["make", "gen"])
            self.assertEqual(body["repo"], listed["acme-sample"])
            missing = client.get(f"{base}/nope-missing")
            self.assertEqual(missing.status_code, 404)
            self.assertIn("nope-missing", missing.json()["detail"])


_BAD_OPT_INS = (None, True, 1, "", "  ", "inherit", "default", "yes", "o n")


class TestRepoOptIns(unittest.TestCase):
    """Owner-only per-Repository `o11y_check` / `flag_audit` (`off` / `on`, default `off`, no global level)."""

    @staticmethod
    def _update_rows() -> list[tuple[str, list[str]]]:
        from factonio import trail

        rows = [r for r in trail.query_decisions(limit=500) if r["decision"] == "update_repo"]
        return [(r["actor"], r["evidence"]["updated_fields"]) for r in reversed(rows)]

    def test_registry_validates_before_side_effects_normalizes_and_keeps_values(self):
        from factonio.repos import _CLEARABLE_REPO_FIELDS, add_repo, update_repo

        self.assertFalse({"o11y_check", "flag_audit"} & _CLEARABLE_REPO_FIELDS)
        with isolated_hermes_home() as home:
            _register(home)
            self.assertNotIn("o11y_check", _store(home)["acme-sample"])
            before = _store(home)
            for field in ("o11y_check", "flag_audit"):
                for bad in _BAD_OPT_INS:
                    with self.subTest(field=field, bad=bad), mock.patch("factonio.repos._run_gh") as gh:
                        with self.assertRaisesRegex(ValueError, rf"^{field} must be one of off, on; got "):
                            update_repo("acme/sample", **{field: bad})
                        with self.assertRaisesRegex(ValueError, rf"^{field} must be one of off, on; got "):
                            add_repo("acme/sample", clone=True, **{field: bad})
                        gh.assert_not_called()
            self.assertEqual((_store(home), self._update_rows()), (before, []))

            res = update_repo("acme/sample", o11y_check=" ON ", actor="cli")
            self.assertEqual(res["updated_fields"], ["o11y_check"])
            self.assertEqual(self._update_rows(), [("cli", ["o11y_check"])])
            local = str(home / "dev" / "sample")
            add_repo("acme/sample", local_path=local, clone=False, inspect_remote=False, flag_audit="On")
            add_repo("acme/sample", local_path=local, clone=False, inspect_remote=False)
            stored = _store(home)["acme-sample"]
            self.assertEqual((stored["o11y_check"], stored["flag_audit"]), ("on", "on"))
            update_repo("acme/sample", o11y_check="off", flag_audit="off")
            stored = _store(home)["acme-sample"]
            self.assertEqual((stored["o11y_check"], stored["flag_audit"]), ("off", "off"))

    def test_owner_cli_add_update_persist_print_and_reject_unknown_values(self):
        with isolated_hermes_home() as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            run = TestUpdateCli()._cli()
            info = {"repo": "acme/sample", "url": "u", "default_branch": "main", "required_checks": [],
                    "has_required_checks": False}
            with mock.patch("factonio.repos.inspect_github_repo", return_value=info):
                code, out, _ = run("add", "acme/sample", "--path", str(local), "--no-clone")
                self.assertEqual(code, 0, out)
                self.assertIn("  O11y check: off | Flag audit: off\n", out)
                self.assertFalse({"o11y_check", "flag_audit"} & set(_store(home)["acme-sample"]))
                code, out, _ = run("add", "acme/sample", "--path", str(local), "--no-clone", "--flag-audit", "on")
                self.assertEqual(code, 0, out)
                self.assertIn("  O11y check: off | Flag audit: on\n", out)
            code, out, _ = run("update", "acme/sample", "--o11y-check", "on")
            self.assertEqual(code, 0, out)
            self.assertIn("Updated acme/sample (slug: acme-sample): o11y_check", out)
            self.assertIn("  O11y check: on | Flag audit: on\n", out)
            code, out, _ = run("--json", "edit", "acme-sample", "--flag-audit", "off")
            self.assertEqual((code, json.loads(out)["updated_fields"]), (0, ["flag_audit"]))
            self.assertEqual({k: _store(home)["acme-sample"][k] for k in ("o11y_check", "flag_audit")},
                             {"o11y_check": "on", "flag_audit": "off"})
            before = _store(home)
            for argv in (("update", "acme/sample", "--o11y-check", "inherit"), ("update", "acme/sample", "--flag-audit", "ON"),
                         ("add", "acme/sample", "--no-clone", "--o11y-check", "yes")):
                with self.subTest(argv=argv), mock.patch("factonio.repos._run_gh") as gh:
                    code, _, err = run(*argv)
                    self.assertEqual(code, 2)
                    self.assertIn("invalid choice", err)
                    gh.assert_not_called()
            self.assertEqual(_store(home), before)

    def test_worker_cli_refuses_only_the_passed_opt_ins_with_zero_writes(self):
        with isolated_hermes_home() as home, mock.patch.dict("os.environ", {"HERMES_KANBAN_TASK": "t_worker"}):
            _register(home)
            run = TestUpdateCli()._cli()
            before = _store(home)
            for argv, named in (
                (("update", "acme/sample", "--o11y-check", "on", "--flag-audit", "off"), "flag_audit, o11y_check"),
                (("update", "acme/sample", "--flag-audit", "on", "--max-retries", "4"), "flag_audit"),
                (("add", "acme/sample", "--no-clone", "--o11y-check", "off"), "o11y_check"),
            ):
                with self.subTest(argv=argv), mock.patch("factonio.repos._run_gh") as gh:
                    code, out, _ = run("--json", *argv)
                    self.assertEqual(code, 1, out)
                    self.assertTrue(json.loads(out)["error"].startswith(
                        f"Owner-only field(s) {named} cannot be set by an agent or from the factonio worker profile: "))
                    gh.assert_not_called()
            self.assertEqual((_store(home), self._update_rows()), (before, []))

    def test_agent_update_tool_schema_hides_and_description_names_opt_ins(self):
        tools = TestUpdateRepoTool()._tools()
        schema = tools["factonio_update_repo"]["schema"]
        self.assertFalse({"o11y_check", "flag_audit"} & set(schema["parameters"]["properties"]))
        self.assertIn("generated_rebuild_command, o11y_check, flag_audit) are refused", schema["description"])

    def test_dashboard_patch_normalizes_rejects_with_zero_write_and_v1_serves_effective_values(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api

        with isolated_hermes_home() as home:
            _register(home)
            (home / "config.yaml").write_text(json.dumps({"plugins": {"entries": {"factonio": {"settings": {
                "default_o11y_check": "on", "default_flag_audit": "on"}}}}}), encoding="utf-8")
            app = FastAPI()
            app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
            client, base = TestClient(app), "/api/plugins/factonio/repos"
            listed = client.get(base).json()["repos"][0]
            self.assertEqual((listed["o11y_check"], listed["flag_audit"]), ("off", "off"))
            before = _store(home)
            for field in ("o11y_check", "flag_audit"):
                for bad in _BAD_OPT_INS:
                    with self.subTest(field=field, bad=bad):
                        resp = client.patch(f"{base}/acme-sample", json={"confirmed": True, field: bad})
                        self.assertEqual(resp.status_code, 422, resp.text)
                        self.assertEqual(resp.json()["detail"], f"{field} must be one of off, on; got {bad!r}")
            resp = client.patch(f"{base}/acme-sample", json={"o11y_check": "on"})
            self.assertEqual(resp.status_code, 422)
            self.assertEqual((_store(home), self._update_rows()), (before, []))
            resp = client.patch(f"{base}/acme-sample", json={"confirmed": True, "o11y_check": " ON "})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual((resp.json()["repo"]["o11y_check"], resp.json()["repo"]["flag_audit"]), ("on", "off"))
            self.assertEqual(_store(home)["acme-sample"]["o11y_check"], "on")
            self.assertEqual(self._update_rows(), [("human", ["o11y_check"])])
            repos = _store(home)
            repos["acme-sample"]["flag_audit"] = "maybe"
            (home / "plugin-data" / "factonio" / "repos.json").write_text(json.dumps(repos), encoding="utf-8")
            detail = client.get(f"{base}/acme-sample").json()["repo"]
            self.assertEqual((detail["o11y_check"], detail["flag_audit"]), ("on", "off"))


class TestAuditOptInResolution(unittest.TestCase):
    """`harness audit` reads `o11y_check` / `flag_audit` from the entry registered at exactly the audited root."""

    PHASE_2 = ("o11y_check", "flag_audit")

    @staticmethod
    def _repo(home: Path) -> Path:
        from tests._harness_fixtures import _write

        repo = _make_repo(home / "dev", "sample")
        _write(repo, "requirements.txt", "opentelemetry-sdk==1.39.1\nopenfeature-sdk==0.8\n")
        _commit_all(repo, "signals")
        return repo

    def _audit(self, target: str) -> tuple[int, dict[str, Any], str]:
        run = harness_cli()
        code, out, _ = run("--json", "harness", "audit", target)
        text_code, text, _ = run("harness", "audit", target)
        self.assertEqual(code, text_code)
        return code, json.loads(out), text

    def _statuses(self, report: dict[str, Any]) -> dict[str, tuple[str, list[str]]]:
        return {c["category"]: (c["status"], c["actions"]) for c in report["categories"] if c["category"] in self.PHASE_2}

    def test_canonical_path_match_for_every_spelling_and_off_elsewhere(self):
        from factonio.config.config import registered_repo_for_path
        from factonio.repos import add_repo

        on = {"o11y_check": ("gap", ["adopt", "scaffold", "waive"]), "flag_audit": ("gap", ["scaffold", "waive"])}
        off = dict.fromkeys(self.PHASE_2, ("not_applicable", []))
        with isolated_hermes_home() as home:
            repo = self._repo(home)
            code, unregistered, text = self._audit(str(repo))
            self.assertEqual((unregistered["gap_report"]["opt_ins"], self._statuses(unregistered["gap_report"])),
                             (dict.fromkeys(self.PHASE_2, "off"), off))
            self.assertFalse({"o11y_check", "flag_audit"} & set(text.split()))
            add_repo("acme/sample", local_path=str(repo), clone=False, inspect_remote=False, o11y_check="on",
                     flag_audit="on")
            os.symlink(repo, home / "link")
            for target in ("acme-sample", "acme/sample", str(repo), str(home / "link")):
                with self.subTest(target=target):
                    on_code, res, on_text = self._audit(target)
                    self.assertEqual((res["gap_report"]["opt_ins"], self._statuses(res["gap_report"])),
                                     (dict.fromkeys(self.PHASE_2, "on"), on))
                    self.assertIn("  gap: o11y_check (actions: adopt, scaffold, waive)\n", on_text)
                    self.assertIn("  gap: flag_audit (actions: scaffold, waive)\n", on_text)
                    keep = ("severity", "drifted", "drift_classification", "warnings", "manifest_errors")
                    self.assertEqual((on_code, {k: res[k] for k in keep}), (code, {k: unregistered[k] for k in keep}))
            self.assertEqual(registered_repo_for_path(home / "link")["slug"], "acme-sample")
            (repo / ".git" / "info").mkdir(exist_ok=True)
            (repo / ".git" / "info" / "exclude").write_text(".worktrees/\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(repo / ".worktrees" / "t_x")],
                           check=True, capture_output=True)
            store = home / "plugin-data" / "factonio" / "repos.json"
            for label, target in (("worktree", repo / ".worktrees" / "t_x"), ("subdirectory", repo / "svc")):
                with self.subTest(label):
                    self.assertIsNone(registered_repo_for_path(target))
                    self.assertEqual(self._statuses(self._audit(str(target))[1]["gap_report"]), off)
            entries = json.loads(store.read_text(encoding="utf-8"))
            for label, body in (("ambiguous", json.dumps({**entries, "dup": {**entries["acme-sample"], "slug": "dup",
                                                                              "path": str(home / "link")}})),
                                ("corrupt", "{not json"), ("not an object", "[]")):
                with self.subTest(label):
                    store.write_text(body, encoding="utf-8")
                    self.assertIsNone(registered_repo_for_path(repo))
                    code, res, text = self._audit(str(repo))
                    self.assertEqual((res["gap_report"]["opt_ins"], self._statuses(res["gap_report"])),
                                     (dict.fromkeys(self.PHASE_2, "off"), off))
                    self.assertFalse({"o11y_check", "flag_audit"} & set(text.split()))
            self.assertIsNone(registered_repo_for_path("bad\x00path"))
            status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True,
                                    capture_output=True, text=True).stdout
            self.assertEqual(status, "")

    def test_off_keeps_a_committed_required_hook_gated(self):
        from factonio.repos import add_repo
        from tests._harness_fixtures import approve_test_repo
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo = self._repo(home)
            res = bootstrap_verify_harness(str(repo), hooks=[{"name": "obs", "kind": "o11y_check", "command": "true"}])
            self.assertTrue(res["written"], res)
            _commit_all(repo, "harness")
            approve_test_repo(repo)
            add_repo("acme/sample", local_path=str(repo), clone=False, inspect_remote=False)
            _, report, text = self._audit("acme/sample")
            self.assertEqual(self._statuses(report["gap_report"]),
                             {"o11y_check": ("gated", []), "flag_audit": ("not_applicable", [])})
            self.assertNotIn("flag_audit", text.split())


class TestInitOptInOpportunities(unittest.TestCase):
    """`harness init` (and `factonio_bootstrap_verify` `action=init`) advertises both opt-ins; it never writes them."""

    HEADER = "  Opt-in checks (owner-only, per Repository, default off):\n"
    SIGNALS = (["opentelemetry-python"], ["openfeature", "flags.json (flagd)"])

    def _repo(self, home: Path, signals: bool = True) -> Path:
        from tests._harness_fixtures import _write

        repo = _make_repo(home / "dev", "sample")
        if signals:
            _write(repo, "requirements.txt", "opentelemetry-sdk==1.39.1\nopenfeature-sdk==0.8\n")
            _write(repo, "flags.json", json.dumps({"flags": {"beta": {"state": "ENABLED", "defaultVariant": "off",
                                                                       "variants": {"on": True, "off": False}}}}))
            _commit_all(repo, "signals")
        return repo

    def _init(self, target: str, *extra: str) -> tuple[dict[str, Any], str]:
        run = harness_cli()
        code, out, _ = run("harness", "init", target, "--dry-run", "--json", *extra)
        self.assertEqual(code, 0, out)
        text_code, text, _ = run("harness", "init", target, "--dry-run", *extra)
        self.assertEqual(text_code, 0, text)
        return json.loads(out), text

    def _block(self, text: str) -> list[str]:
        lines = text.splitlines(keepends=True)
        start = next(i for i, line in enumerate(lines) if line.startswith("  Stack: "))
        self.assertEqual(lines[start + 1], self.HEADER)
        return [line.rstrip("\n") for line in lines[start + 2:start + 4]]

    def test_unregistered_registered_off_and_on(self):
        from factonio.repos import add_repo, update_repo

        with isolated_hermes_home() as home:
            repo = self._repo(home)
            res, text = self._init(str(repo))
            self.assertEqual([(e["category"], e["title"], e["setting"], e["detected"], e["signals"], e["command"])
                              for e in res["opt_in_opportunities"]],
                             [("o11y_check", "O11y Tracing", "off", True, self.SIGNALS[0], None),
                              ("flag_audit", "Feature Flags", "off", True, self.SIGNALS[1], None)])
            register = " | enable: register the Repository first (hermes factonio add)"
            self.assertEqual(self._block(text), [
                f"    O11y Tracing (o11y_check): off | detected: opentelemetry-python{register}",
                f"    Feature Flags (flag_audit): off | detected: openfeature, flags.json (flagd){register}"])
            add_repo("acme/sample", local_path=str(repo), clone=False, inspect_remote=False)
            res, text = self._init("acme/sample")
            commands = ["hermes factonio update acme-sample --o11y-check on",
                        "hermes factonio update acme-sample --flag-audit on"]
            self.assertEqual([e["command"] for e in res["opt_in_opportunities"]], commands)
            self.assertEqual(self._block(text), [
                f"    O11y Tracing (o11y_check): off | detected: opentelemetry-python | enable: {commands[0]}"
                " (or Dashboard Repo Policy Settings)",
                f"    Feature Flags (flag_audit): off | detected: openfeature, flags.json (flagd) | enable: {commands[1]}"
                " (or Dashboard Repo Policy Settings)"])
            update_repo("acme/sample", o11y_check="on")
            res, text = self._init(str(repo))
            self.assertEqual([(e["setting"], e["command"]) for e in res["opt_in_opportunities"]],
                             [("on", None), ("off", commands[1])])
            self.assertEqual(self._block(text)[0], "    O11y Tracing (o11y_check): on | detected: opentelemetry-python")
            self.assertEqual(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True,
                                            capture_output=True, text=True).stdout, "")

    def test_undetected_real_and_refused_init_and_agent_tool(self):
        from factonio.entrypoints.agent_tools import register_tools

        with isolated_hermes_home() as home:
            repo = self._repo(home, signals=False)
            ctx = _FakeCtx()
            register_tools(ctx)
            dry = json.loads(ctx.tools["factonio_bootstrap_verify"]["handler"](
                {"action": "init", "repo": str(repo), "dry_run": True}))
            self.assertEqual([(e["detected"], e["signals"]) for e in dry["opt_in_opportunities"]], [(False, [])] * 2)
            run = harness_cli()
            code, text, _ = run("harness", "init", str(repo))
            self.assertEqual(code, 0, text)
            self.assertIn("Wrote ", text)
            self.assertEqual(self._block(text), [
                "    O11y Tracing (o11y_check): off | detected: none | enable: register the Repository first"
                " (hermes factonio add)",
                "    Feature Flags (flag_audit): off | detected: none | enable: register the Repository first"
                " (hermes factonio add)"])
            for name in ("harness.json", "verify.md"):
                written = (repo / ".factonio" / name).read_text(encoding="utf-8")
                self.assertFalse({"opt_in", "Opt-in", "O11y Tracing", "Feature Flags"} & set(written.split()), name)
                self.assertNotIn("opt_in_opportunities", written)
            code, out, _ = run("harness", "init", str(repo), "--json")
            refused = json.loads(out)
            self.assertTrue(refused["refused"])
            self.assertNotIn("opt_in_opportunities", refused)
            code, text, _ = run("harness", "init", str(repo))
            self.assertNotIn("Opt-in checks", text)
            code, out, _ = run("harness", "init", str(repo), "--force", "--json")
            self.assertTrue(json.loads(out)["written"])
            self.assertEqual([e["category"] for e in json.loads(out)["opt_in_opportunities"]], ["o11y_check", "flag_audit"])


class TestHarnessApprovalSurfaces(unittest.TestCase):
    """Owner-only `harness approve` CLI and the hardened `factonio_bootstrap_verify` agent tool."""

    def _repo(self, home: Path) -> tuple[Path, Path]:
        from factonio.harness import bootstrap_verify_harness

        marks = home / "marks"
        marks.mkdir()
        repo = _make_repo(home)
        bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture",
                                                    "command": f"touch {marks}/hook"}])
        _commit_all(repo, "harness")
        return repo, marks

    def test_cli_approve_prints_commands_and_digest_revokes_and_refuses_workers(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo, marks = self._repo(home)
            store = home / "plugin-data" / "factonio" / "harness_approvals.json"
            with mock.patch.dict("os.environ", {"HERMES_KANBAN_TASK": "t_worker"}):
                code, out, err = run("harness", "approve", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["ok"], store.exists()), (1, False, False))
            self.assertIn("owner-only", json.loads(out)["error"])
            code, out, _ = run("harness", "approve", str(repo))
            self.assertEqual(code, 0, out)
            self.assertIn("APPROVED:", out)
            self.assertIn(f"hooks: touch {marks}/hook", out)
            digest = json.loads(store.read_text(encoding="utf-8"))["approvals"][f"path:{repo.resolve()}"]["digest"]
            self.assertIn(f"sha256: {digest}", out)
            code, out, _ = run("harness", "approve", str(repo), "--ref", "HEAD", "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["action"], payload["digest"], payload["ref"]), (0, "approve", digest, "HEAD"))
            self.assertEqual(run("harness", "check", str(repo), "--run-hooks")[0], 0)
            code, out, _ = run("harness", "approve", str(repo), "--revoke")
            self.assertEqual(code, 0)
            self.assertIn("REVOKED:", out)
            code, out, _ = run("harness", "check", str(repo), "--run-hooks", "--json")
            self.assertEqual(code, 1)
            self.assertIn("not approved by the owner", " ".join(json.loads(out)["errors"]))

    def test_bootstrap_tool_drops_arbitrary_command_actions_and_model_supplied_proofs(self):
        from factonio.entrypoints.agent_tools import register_tools

        with isolated_hermes_home() as home:
            repo, marks = self._repo(home)
            ctx = _FakeCtx()
            register_tools(ctx)
            tool = ctx.tools["factonio_bootstrap_verify"]
            props = tool["schema"]["parameters"]["properties"]
            self.assertEqual([k for k in ("cmd", "negative_cmd", "test_files") if k in props], [])
            self.assertNotIn("prove-red", props["action"]["enum"])
            for action, extra in (("prove-red", {"base_ref": "HEAD", "cmd": f"touch {marks}/red"}),
                                  ("prove-sensitivity", {"cmd": f"touch {marks}/a", "negative_cmd": "false"})):
                res = json.loads(tool["handler"]({"action": action, "repo": str(repo), **extra}))
                self.assertFalse(res["ok"])
                self.assertIn(f"`hermes factonio harness {action} <repo> ...` from the terminal", res["error"])
            fresh = home / "fresh"
            fresh.mkdir()
            hooks = [{"name": "x", "kind": "custom", "command": f"touch {marks}/init"}]
            probes = [{"name": "p", "command": f"touch {marks}/probe", "negative_command": "false"}]
            for args in ({"hooks": hooks}, {"sensitivity_probes": probes}):
                res = json.loads(tool["handler"]({"action": "init", "repo": str(fresh), "prove": True, **args}))
                self.assertFalse(res["ok"])
                self.assertIn("refuses prove=true with model-supplied hooks or sensitivity_probes", res["error"])
            res = json.loads(tool["handler"]({"action": "check", "repo": str(repo), "run_hooks": True}))
            self.assertFalse(res["ok"])
            self.assertEqual((list(marks.iterdir()), list(fresh.iterdir())), ([], []))
            self.assertFalse((home / "plugin-data" / "factonio" / "harness_approvals.json").exists())


class TestHumanCliPrinters(unittest.TestCase):
    """Characterization pins for the human (non-`--json`) `init`, `doctor` and `issues` output."""

    def _run(self, target: str, result: dict[str, Any], *argv: str) -> tuple[int, str, mock.MagicMock]:
        run = TestUpdateCli._cli()
        with isolated_hermes_home(), mock.patch(f"factonio.entrypoints.commands.{target}", return_value=result) as stub:
            code, out, _ = run(*argv)
        return code, out, stub

    def test_init_created_linked_with_warnings_worker_changes_and_pending_root_config(self):
        res = {
            "created": True, "profile": "factonio", "profile_dir": "/h/profiles/factonio",
            "plugin_link": {"action": "created", "target": "/src/factonio"},
            "warnings": ["checkout looks ephemeral", "second"],
            "worker_config": {"changed": ["model", "toolsets"]},
            "root_config": {"pending": {"kanban.max_workers": {"current": None, "recommended": 4},
                                        "kanban.mode": {"current": "a", "recommended": "b"}}, "applied": []},
        }
        code, out, stub = self._run("init_factonio_profile", res, "init", "--workers", "3", "--force-link")
        self.assertEqual(code, 0)
        self.assertEqual(stub.call_args.kwargs, {"apply_root_config": False, "force_soul": False,
                                                 "max_concurrent_workers": 3, "force_plugin_link": True})
        self.assertEqual(out.splitlines(), [
            "Created dedicated profile 'factonio' at /h/profiles/factonio",
            "  Plugin link: created -> /src/factonio",
            "  Warning: checkout looks ephemeral",
            "  Warning: second",
            "  Worker config updated: model, toolsets",
            "  Recommended root config.yaml updates (re-run with --apply-config to apply):",
            "    kanban.max_workers: None -> 4",
            "    kanban.mode: 'a' -> 'b'",
        ])

    def test_init_updated_unlinked_root_config_applied_or_absent(self):
        base = {"created": False, "profile": "factonio", "profile_dir": "/p",
                "plugin_link": {"action": "skipped", "target": None}, "worker_config": {"changed": []}}
        head = ["Updated dedicated profile 'factonio' at /p", "  Plugin link: skipped -> (not linked)"]
        cases = (({"pending": {"k": {"current": 1, "recommended": 2}}, "applied": ["k", "j"]},
                  head + ["  Applied root config: k, j"]),
                 ({"pending": {}, "applied": []}, head))
        for root_config, expected in cases:
            with self.subTest(root_config=root_config):
                code, out, _ = self._run("init_factonio_profile", {**base, "warnings": None,
                                                                   "root_config": root_config}, "init")
                self.assertEqual((code, out.splitlines()), (0, expected))

    def test_doctor_prints_every_check_status_and_warnings(self):
        checks = [{"name": "git", "ok": True, "detail": "git 2.47"}, {"name": "gh auth", "ok": False, "detail": "no"}]
        code, out, _ = self._run("run_doctor", {"ok": False, "checks": checks, "warnings": ["w1", "w2"]}, "doctor")
        self.assertEqual(code, 1)
        self.assertEqual(out, "  [OK  ] git: git 2.47\n  [FAIL] gh auth: no\n\nWarnings:\n  - w1\n  - w2\n")
        code, out, _ = self._run("run_doctor", {"ok": True, "checks": checks[:1], "warnings": []}, "doctor")
        self.assertEqual((code, out), (0, "  [OK  ] git: git 2.47\n"))

    def test_issues_prints_every_triage_line(self):
        stop = {"number": 7, "disposition": "stop_the_line", "stop_the_line": True, "title": "CI 'red'",
                "next_action": "fix main first",
                "dedup": {"linked_prs": [{"number": 9, "head_sha": "a" * 40}, {"number": 10, "head_sha": None}],
                          "duplicate_of": [{"number": 3, "reason": "same title"}]},
                "environment": {"matched_features": [{"id": "desktop-ui"}, {"id": "cli"}]},
                "untrusted_issue": {"injection_signals": ["ignore previous", "curl|sh"]}}
        plain = {"number": 8, "disposition": "ready", "stop_the_line": False, "title": "feat",
                 "next_action": "build", "dedup": {"linked_prs": [], "duplicate_of": []}, "environment": None,
                 "untrusted_issue": {"injection_signals": []}}
        res = {"repo": "acme/sample", "issues": [stop, plain], "issues_truncated": True, "pr_dedup_truncated": True,
               "trail_decision_id": "d_123",
               "summary": {"total": 2, "counts": {"stop_the_line": 1, "skipped": 0, "ready": 1},
                           "stop_the_line_outside_filter": [7, 11]}}
        code, out, stub = self._run("triage_repo_issues", res, "issues", "acme/sample", "--label", "bug")
        self.assertEqual(code, 0)
        self.assertEqual(stub.call_args.args, ("acme/sample",))
        self.assertEqual(stub.call_args.kwargs["labels"], ["bug"])
        self.assertEqual(out.splitlines(), [
            "Issue intake for acme/sample (read-only): 2 issue(s): stop_the_line=1, ready=1",
            "  #7 stop_the_line [STOP THE LINE] (untrusted title: \"CI 'red'\")",
            "      next: fix main first",
            "      linked PR #9 head=aaaaaaaaaaaa",
            "      linked PR #10 head=?",
            "      duplicate of #3 (same title)",
            "      .factonio/ features: desktop-ui, cli",
            "      untrusted-text signals (ignored): ignore previous, curl|sh",
            "  #8 ready (untrusted title: 'feat')",
            "      next: build",
            "Stop-the-line issues outside --label filter (included): #7, #11",
            "WARNING: open issues exceeded the enumeration safety cap; automation is blocked for every issue.",
            "WARNING: open pull requests exceeded the enumeration safety cap; automation is blocked for every issue.",
            "Logged issue_intake_triage to trail.db (d_123).",
        ])

    def test_issues_empty_counts_and_custom_pr_dedup_reason(self):
        res = {"repo": "acme/sample", "issues": [], "pr_dedup_truncated": True, "pr_dedup_reason": "PR listing failed",
               "summary": {"total": 0, "counts": {"ready": 0}}}
        code, out, _ = self._run("triage_repo_issues", res, "issues", "acme/sample")
        self.assertEqual((code, out.splitlines()), (0, [
            "Issue intake for acme/sample (read-only): 0 issue(s)",
            "WARNING: PR listing failed; automation is blocked for every issue.",
        ]))

    def test_harness_env_and_setup_print_quoted_exports_and_the_setup_receipt(self):
        env = {"ok": True, "repo": "acme/svc", "approval_key": "repo:acme-svc", "cache_root": "/c",
               "env": {"A_DIR": "/c/a", "B_DIR": "/c/it's here"}, "omitted": {}, "warnings": ["w"]}
        code, out, stub = self._run("harness_env", env, "harness", "env", "/wt")
        self.assertEqual((code, stub.call_args.args), (0, ("/wt",)))
        self.assertEqual(out, "export A_DIR='/c/a'\nexport B_DIR='/c/it'\"'\"'s here'\n")
        receipt = {"ran": True, "status": "fail", "ok": False, "exit_code": 2, "timed_out": True, "duration_s": 1.5}
        res = {"ok": False, "repo": "acme/svc", "approval_key": "repo:acme-svc", "setup": receipt,
               "label": "setup_steps[0]", "error": "boom", "warnings": ["w"], "stdout": "o", "stderr": ""}
        code, out, stub = self._run("harness_setup", res, "harness", "setup", "/wt", "--timeout", "30")
        self.assertEqual((code, stub.call_args.kwargs), (1, {"timeout": 30}))
        self.assertEqual(out.splitlines(), [
            "FAIL: acme/svc setup fail (repo:acme-svc; exit 2, timed out; 1.5s)",
            "  Error: setup_steps[0]: boom", "  Warning: w", "  stdout:", "o"])
        ok = {**res, "ok": True, "setup": {**receipt, "status": "pass", "ok": True, "exit_code": 0, "timed_out": False},
              "error": None, "warnings": []}
        code, out, stub = self._run("harness_setup", ok, "harness", "setup", "/wt")
        self.assertEqual((code, stub.call_args.kwargs, out), (0, {"timeout": None},
                                                               "OK: acme/svc setup pass (repo:acme-svc; exit 0; 1.5s)\n"))
        _, _, stub = self._run("prove_red_before_green", {"repo": "r"}, "harness", "prove-red", "/r", "--base", "b",
                               "--cmd", "true")
        self.assertEqual(stub.call_args.kwargs["timeout"], 120)  # hook actions keep the hook default

    def test_harness_audit_prints_advisory_stateful_core_gaps_without_failing(self):
        gap = {"path": "src/job_fsm.py", "stack": "python", "rationale": "r",
               "signals": [{"signal": "path_token", "line": None}, {"signal": "transition_fn", "line": 4}]}
        res = {"ok": True, "repo": "acme/svc", "severity": "clean", "drifted": False, "base_commit": "b" * 40,
               "recommendations": ["Advisory (non-blocking): 1 likely stateful-core file(s)"],
               "stateful_core": {"gaps": [gap], "covered": [], "waived": []}}
        code, out, _ = self._run("audit_harness", res, "harness", "audit", "/r")
        self.assertEqual((code, out.splitlines()), (0, [
            "CLEAN: acme/svc harness drift (base=bbbbbbbbbbbb)",
            "  stateful_core_gaps: src/job_fsm.py (python): path_token, transition_fn",
            "  -> Advisory (non-blocking): 1 likely stateful-core file(s)",
        ]))
        for block in ({"gaps": []}, None):
            code, out, _ = self._run("audit_harness", {**res, "recommendations": [], "stateful_core": block},
                                     "harness", "audit", "/r")
            self.assertEqual((code, out), (0, "CLEAN: acme/svc harness drift (base=bbbbbbbbbbbb)\n"))


class TestHarnessFormalStarterCli(unittest.TestCase):
    """`harness formal-starter`: WROTE / WOULD WRITE / REFUSED / Error output, exit codes and zero-write refusals."""

    def test_writes_once_then_refuses_and_rejects_bad_input_without_writing(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            code, out, err = run("harness", "--help")
            self.assertIn("formal-starter", out)
            for argv in (("--stack", "java"), ("--stack", "go", "--name", "module"), ("--stack", "go", "--name", "Job"),
                         ("--stack", "go", "--force"), ()):
                code, out, err = run("harness", "formal-starter", str(repo), *argv)
                self.assertEqual((code, out), (1, ""), argv)
                self.assertTrue(err.startswith("Error: "), err)
                code, out, _ = run("harness", "formal-starter", str(repo), *argv, "--json")
                self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "js_ts", "--dry-run")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WOULD WRITE: "), out)
            self.assertIn("module state_machine {", out)
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "js_ts", "--name", "job", "--dry-run",
                               "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["action"], payload["written"], payload["dry_run"]),
                             (0, "formal-starter", False, True))
            self.assertEqual([f["role"] for f in payload["files"]], ["model", "trace_config", "emitter"])
            self.assertTrue(all(f["content"] for f in payload["files"]))
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "js_ts", "--name", "job", "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"], payload["written"], payload["run_emitter"]),
                             (0, True, True, "node .factonio/formal/job_trace_emitter.mjs"))
            self.assertEqual(sorted(payload), sorted(["action", "ok", "written", "dry_run", "repo", "repo_path", "stack",
                                                      "backend", "name", "files", "run_emitter", "next_steps"]))
            self.assertEqual(payload["backend"], "quint")
            self.assertEqual(_git_status(repo), [f"?? {f['path']}" for f in payload["files"]])
            before = {f["path"]: (repo / f["path"]).read_bytes() for f in payload["files"]}
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "js_ts", "--name", "job")
            self.assertEqual(code, 1)
            self.assertTrue(out.startswith("REFUSED: "), out)
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "python", "--name", "job", "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"], payload["written"], payload["refused"], payload["existing"]),
                             (1, False, False, True, [".factonio/formal/job.qnt", ".factonio/formal/job_trace.json"]))
            self.assertEqual({p: (repo / p).read_bytes() for p in before}, before)
            self.assertFalse((repo / ".factonio/formal/job_trace_emitter.py").exists())
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "rust", "--name", "other")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WROTE: "), out)
            self.assertIn('run emitter: rustc --edition 2021 -o "${TMPDIR:-/tmp}/other_trace_emitter"', out)

    def test_backend_tlc_writes_the_tla_kit_and_other_starters_reject_backend(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            code, _, err = run("harness", "formal-starter", str(repo), "--stack", "go", "--backend", "apalache")
            self.assertEqual(code, 2)
            self.assertIn("invalid choice: 'apalache'", err)
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "go", "--backend", "tlc", "--dry-run")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WOULD WRITE: ") and " go tlc formal starter `state_machine` (3 files)\n" in out,
                            out)
            self.assertIn("---- MODULE state_machine ----", out)
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "go", "--name", "job", "--backend",
                               "tlc", "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"], payload["written"], payload["backend"]), (0, True, True, "tlc"))
            self.assertEqual([f["path"] for f in payload["files"]], [
                ".factonio/formal/job.tla", ".factonio/formal/job_tla_trace.json", ".factonio/formal/job_trace_emitter.go"])
            self.assertIn(f"Model-check: hermes factonio harness verify-model {payload['repo_path']} --config "
                          ".factonio/formal/job_tla_trace.json", payload["next_steps"])
            self.assertEqual(_git_status(repo), [f"?? {f['path']}" for f in payload["files"]])
            code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "go", "--name", "job", "--backend",
                               "tlc")
            self.assertEqual(code, 1)
            self.assertTrue(out.startswith("REFUSED: "), out)
            code, out, _ = run("harness", "o11y-starter", str(repo), "--stack", "go", "--backend", "tlc")
            self.assertEqual(code, 1)
            self.assertIn("--backend is not supported", out)
            code, out, err = run("harness", "flag-starter", str(repo), "--backend", "quint")
            self.assertEqual((code, out), (1, ""))
            self.assertIn("--backend is not supported", err)
            self.assertEqual(_git_status(repo), [f"?? {f['path']}" for f in payload["files"]])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unwritable_formal_dir_is_a_json_error_with_nothing_written(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            formal = repo / ".factonio" / "formal"
            formal.mkdir(parents=True)
            formal.chmod(0o500)
            try:
                code, out, _ = run("harness", "formal-starter", str(repo), "--stack", "go", "--name", "job", "--json")
            finally:
                formal.chmod(0o700)
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"]), (1, False))
            self.assertIn("could not write the kit (nothing kept)", payload["error"])
            self.assertEqual(list(formal.iterdir()), [])


class TestHarnessVerifyModelCli(unittest.TestCase):
    """`harness verify-model`: argument checks, PASS / FAIL output and exit codes over `verify_formal_model`."""

    RESULT = {"ok": True, "repo": "acme/svc", "spec": ".factonio/formal/job.tla", "module": "job", "backend": "tlc",
              "formal_backend": "tlc", "model_check_ok": True,
              "steps": [{"name": "sany", "ok": True, "exit_code": 0, "timed_out": False, "unrunnable": False},
                        {"name": "tlc", "ok": True, "exit_code": 0, "timed_out": False, "unrunnable": False}],
              "exit_code": 0, "timed_out": False, "unrunnable": False, "stdout": "", "stderr": "", "errors": []}

    def _run(self, result: Any, *argv: str) -> tuple[int, str, str, mock.MagicMock]:
        run = harness_cli()
        kwargs = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
        with isolated_hermes_home(), mock.patch("factonio.entrypoints.commands.verify_formal_model", **kwargs) as stub:
            code, out, err = run("harness", "verify-model", "/r", *argv)
        return code, out, err, stub

    def test_passes_config_spec_and_timeout_and_exits_by_ok(self):
        code, out, _, stub = self._run(self.RESULT, "--config", "c.json", "--spec", "s/job.tla", "--timeout", "30")
        self.assertEqual((code, out), (0, "PASS: acme/svc tlc model check of .factonio/formal/job.tla (steps: sany ok, "
                                          "tlc ok; exit 0)\n"))
        self.assertEqual(stub.call_args.args, ("/r",))
        self.assertEqual(stub.call_args.kwargs, {"config_path": "c.json", "spec_path": "s/job.tla", "timeout": 30})
        _, _, _, stub = self._run(self.RESULT, "--config", "c.json")
        self.assertEqual(stub.call_args.kwargs, {"config_path": "c.json", "spec_path": None, "timeout": 120})
        failed = {**self.RESULT, "ok": False, "model_check_ok": False, "exit_code": 12,
                  "steps": [self.RESULT["steps"][0], {**self.RESULT["steps"][1], "ok": False, "exit_code": 12}],
                  "errors": ["tlc tlc failed (exit 12)"]}
        code, out, _, _ = self._run(failed, "--config", "c.json")
        self.assertEqual((code, out.splitlines()), (1, [
            "FAIL: acme/svc tlc model check of .factonio/formal/job.tla (steps: sany ok, tlc FAILED; exit 12)",
            "  Error: tlc tlc failed (exit 12)"]))
        unrunnable = {**self.RESULT, "ok": False, "unrunnable": True, "steps": [], "exit_code": None,
                      "errors": ["tlc could not run: $FACTONIO_TLA2TOOLS_JAR must be an absolute path"]}
        code, out, _, _ = self._run(unrunnable, "--config", "c.json", "--json")
        payload = json.loads(out)
        self.assertEqual((code, payload["action"], payload["ok"], payload["unrunnable"]), (1, "verify-model", False, True))
        code, out, _, _ = self._run(unrunnable, "--config", "c.json")
        self.assertTrue(out.startswith("FAIL (unrunnable): acme/svc tlc model check of "), out)

    def test_missing_config_a_trace_or_an_invalid_config_exits_2(self):
        for argv, why in (((), "requires --config"), (("--config", "c.json", "--trace", "t.jsonl"), "verify-trace")):
            code, out, err, stub = self._run(self.RESULT, *argv)
            self.assertEqual((code, out, stub.called), (2, "", False), argv)
            self.assertTrue(err.startswith("Error: harness verify-model ") and why in err, err)
            code, out, err, stub = self._run(self.RESULT, *argv, "--json")
            self.assertEqual((code, json.loads(out)["ok"], err, stub.called), (2, False, "", False), argv)
            self.assertIn(why, json.loads(out)["error"])
        for why in ("trace config c.json is unreadable", "spec_path must be a normalized repository-relative path",
                    "timeout must be a positive integer"):
            code, out, err, _ = self._run(ValueError(why), "--config", "c.json")
            self.assertEqual((code, out, err), (2, "", f"Error: {why}\n"))
            code, out, _, _ = self._run(ValueError(why), "--config", "c.json", "--json")
            self.assertEqual((code, json.loads(out)), (2, {"ok": False, "error": why}))

    def test_invalid_spec_path_or_timeout_exits_2_without_running_a_backend(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            self.assertEqual(run("harness", "formal-starter", str(repo), "--stack", "js_ts", "--backend", "tlc",
                                 "--name", "job")[0], 0)
            config = ".factonio/formal/job_tla_trace.json"
            for argv, why in ((("--spec", "../job.tla"), "spec"), (("--spec", "/abs/job.tla"), "spec"),
                              (("--timeout", "0"), "timeout"), (("--timeout", "-5"), "timeout"),
                              (("--config", "missing.json"), "missing.json")):
                for mode in ((), ("--json",)):
                    with mock.patch("factonio.harness.prove.FORMAL_BACKEND_REGISTRY") as backends:
                        code, out, err = run("harness", "verify-model", str(repo), "--config", config, *argv, *mode)
                    self.assertEqual((code, backends.get.called), (2, False), (argv, mode, out, err))
                    message = json.loads(out)["error"] if mode else err
                    self.assertIn(why, message, (argv, mode))

    def test_verify_trace_keeps_exit_1_on_invalid_args(self):
        code, out, err = harness_cli()("harness", "verify-trace", "/r", "--config", "c.json")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("requires --config", err)


class TestHarnessO11yStarterCli(unittest.TestCase):
    """`harness o11y-starter`: WROTE / WOULD WRITE / REFUSED output, JSON fields, exit codes and zero-write refusals."""

    def test_writes_once_then_refuses_and_refuses_bad_arguments_without_writing(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            self.assertIn("o11y-starter", run("harness", "--help")[1])
            for argv, why in (((), "requires --stack python|js_ts|go|rust; got None"),
                              (("--stack", "java"), "got 'java'"), (("--stack", "go", "--force"), "--force"),
                              (("--stack", "go", "--name", "job"), "--name is not supported")):
                code, out, err = run("harness", "o11y-starter", str(repo), *argv)
                self.assertEqual((code, err), (1, ""), argv)
                self.assertTrue(out.startswith(f"REFUSED: {repo} o11y starter: harness o11y-starter "), out)
                self.assertTrue(out.endswith(" (nothing written)\n") and why in out, out)
                code, out, _ = run("harness", "o11y-starter", str(repo), *argv, "--json")
                payload = json.loads(out)
                self.assertEqual((code, payload["ok"], payload["refused"], payload["written"]), (1, False, True, False))
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "o11y-starter", str(repo), "--stack", "go", "--dry-run")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WOULD WRITE: svc go o11y starter (1 file)\n"
                                           "  capture: .factonio/o11y/otlp_capture.go\n"
                                           "  run demo: go run .factonio/o11y/otlp_capture.go\n"), out)
            self.assertIn('  suggested hook: {"name": "o11y-traces", "kind": "o11y_check", ', out)
            self.assertIn("\n--- .factonio/o11y/otlp_capture.go ---\n// Factonio o11y starter", out)
            code, out, _ = run("harness", "o11y-starter", str(repo), "--stack", "go", "--dry-run", "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["action"], payload["written"], payload["dry_run"]),
                             (0, "o11y-starter", False, True))
            self.assertTrue(payload["files"][0]["content"].startswith("// Factonio o11y starter"))
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "o11y-starter", str(repo), "--stack", "python", "--json")
            payload = json.loads(out)
            self.assertEqual(sorted(payload), sorted(["action", "ok", "written", "dry_run", "repo", "repo_path", "stack",
                                                      "files", "run_demo", "next_steps", "suggested_hook"]))
            self.assertEqual((code, payload["ok"], payload["written"], payload["files"], payload["run_demo"]),
                             (0, True, True, [{"path": ".factonio/o11y/otlp_capture.py", "role": "capture"}],
                              "python3 .factonio/o11y/otlp_capture.py"))
            self.assertEqual(payload["suggested_hook"]["report"], {
                "parser": "otel_traces", "path": "build/factonio/o11y/spans.json", "required_attributes": ["service.name"]})
            self.assertEqual(_git_status(repo), ["?? .factonio/o11y/otlp_capture.py"])
            before = (repo / ".factonio/o11y/otlp_capture.py").read_bytes()
            code, out, _ = run("harness", "o11y-starter", str(repo), "--stack", "python")
            self.assertEqual((code, out), (1, "REFUSED: svc o11y starter: would overwrite existing path(s): "
                                              ".factonio/o11y/otlp_capture.py (nothing written)\n"))
            self.assertEqual((repo / ".factonio/o11y/otlp_capture.py").read_bytes(), before)
            code, out, _ = run("harness", "o11y-starter", str(repo), "--stack", "rust")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WROTE: svc rust o11y starter (1 file)\n"), out)
            self.assertIn('run demo: rustc --edition 2021 -o "${TMPDIR:-/tmp}/otlp_capture"', out)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unwritable_o11y_dir_is_a_json_error_with_nothing_written(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            starter = repo / ".factonio" / "o11y"
            starter.mkdir(parents=True)
            starter.chmod(0o500)
            try:
                code, out, _ = run("harness", "o11y-starter", str(repo), "--stack", "go", "--json")
            finally:
                starter.chmod(0o700)
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertIn("could not write the capture (nothing kept)", json.loads(out)["error"])
            self.assertEqual(list(starter.iterdir()), [])


class TestHarnessFlagStarterCli(unittest.TestCase):
    """`harness flag-starter`: WROTE / WOULD WRITE / REFUSED output, JSON fields, exit codes and zero-write refusals."""

    def test_writes_once_then_refuses_and_rejects_unsupported_flags_without_writing(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            self.assertIn("flag-starter", run("harness", "--help")[1])
            for argv in (("--force",), ("--stack", "python"), ("--name", "x")):
                code, out, err = run("harness", "flag-starter", str(repo), *argv)
                self.assertEqual((code, out), (1, ""), argv)
                self.assertEqual(err, f"Error: harness flag-starter writes two fixed files and never overwrites; "
                                      f"{argv[0]} is not supported\n")
                code, out, _ = run("harness", "flag-starter", str(repo), *argv, "--json")
                self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "flag-starter", str(repo), "--dry-run")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WOULD WRITE: svc flag starter (2 files)\n"
                                           "  script: .factonio/flag_audit_check.py\n"
                                           "  registry: .factonio/flags.json\n"
                                           "  run audit: python3 .factonio/flag_audit_check.py\n"), out)
            self.assertIn('  hook: {"name": "flag-audit", "kind": "flag_audit", ', out)
            self.assertIn("\n--- .factonio/flag_audit_check.py ---\n#!/usr/bin/env python3\n", out)
            self.assertTrue(out.endswith('\n--- .factonio/flags.json ---\n'
                                         '{"schema_version": 1, "flags": [], "lookup_patterns": []}\n'), out[-200:])
            code, out, _ = run("harness", "flag-starter", str(repo), "--dry-run", "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["action"], payload["written"], payload["dry_run"]),
                             (0, "flag-starter", False, True))
            self.assertEqual([f["role"] for f in payload["files"]], ["script", "registry"])
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "flag-starter", str(repo), "--json")
            payload = json.loads(out)
            self.assertEqual(list(payload), ["action", "ok", "written", "dry_run", "repo", "repo_path", "files",
                                             "run_audit", "hook", "next_steps"])
            self.assertEqual((code, payload["ok"], payload["written"], payload["files"], payload["run_audit"]),
                             (0, True, True, [{"path": ".factonio/flag_audit_check.py", "role": "script"},
                                              {"path": ".factonio/flags.json", "role": "registry"}],
                              "python3 .factonio/flag_audit_check.py"))
            self.assertEqual(payload["hook"]["report"], {"parser": "flag_audit", "path": "build/factonio/flag-audit.json"})
            self.assertEqual(_git_status(repo), ["?? .factonio/flag_audit_check.py", "?? .factonio/flags.json"])
            before = (repo / ".factonio/flags.json").read_bytes()
            code, out, _ = run("harness", "flag-starter", str(repo))
            self.assertEqual((code, out), (1, "REFUSED: svc flag starter: would overwrite existing path(s): "
                                              ".factonio/flag_audit_check.py, .factonio/flags.json (nothing written)\n"))
            code, out, _ = run("harness", "flag-starter", str(repo), "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["refused"], payload["existing"]),
                             (1, True, [".factonio/flag_audit_check.py", ".factonio/flags.json"]))
            self.assertEqual((repo / ".factonio/flags.json").read_bytes(), before)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unwritable_factonio_dir_is_an_error_with_nothing_written(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            starter = repo / ".factonio"
            starter.mkdir()
            starter.chmod(0o500)
            try:
                code, out, _ = run("harness", "flag-starter", str(repo), "--json")
            finally:
                starter.chmod(0o700)
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertIn("could not write the kit (nothing kept)", json.loads(out)["error"])
            self.assertEqual(list(starter.iterdir()), [])


class TestHarnessArchStarterCli(unittest.TestCase):
    """`harness arch-starter`: WROTE / WOULD WRITE / REFUSED output, JSON fields, exit codes and zero-write refusals."""

    def test_writes_once_then_refuses_and_rejects_unsupported_flags_without_writing(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            self.assertIn("arch-starter", run("harness", "--help")[1])
            for argv, why in (((), "requires --stack go|rust; got None"),
                              (("--stack", "python"), "requires --stack go|rust; got 'python'"),
                              (("--stack", "go", "--force"), "never overwrites existing files; --force is not supported"),
                              (("--stack", "go", "--name", "x"), "writes two fixed files; --name is not supported"),
                              (("--stack", "go", "--backend", "tlc"), "writes two fixed files; --backend is not supported")):
                code, out, err = run("harness", "arch-starter", str(repo), *argv)
                self.assertEqual((code, out, err), (1, f"REFUSED: {repo} architecture starter: harness arch-starter "
                                                       f"{why} (nothing written)\n", ""), argv)
                code, out, _ = run("harness", "arch-starter", str(repo), *argv, "--json")
                self.assertEqual((code, json.loads(out)["refused"], json.loads(out)["ok"]), (1, True, False))
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "arch-starter", str(repo), "--stack", "go", "--dry-run")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WOULD WRITE: svc go architecture starter (2 files)\n"
                                           "  script: .factonio/architecture_graph_check.py\n"
                                           "  baseline: .factonio/architecture_graph_baseline.json\n"
                                           "  run check: python3 .factonio/architecture_graph_check.py --source go\n"
                                           "  next: Declare layers"), out)
            self.assertIn('  suggested hook: {"name": "architecture-go", "kind": "architecture", ', out)
            self.assertIn("\n--- .factonio/architecture_graph_check.py ---\n#!/usr/bin/env python3\n", out)
            self.assertIn('\n--- .factonio/architecture_graph_baseline.json ---\n{\n  "allow_ignored_go_files": false,', out)
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "arch-starter", str(repo), "--stack", "rust", "--json")
            payload = json.loads(out)
            self.assertEqual(list(payload), ["action", "ok", "written", "dry_run", "repo", "repo_path", "stack", "files",
                                             "run_check", "next_steps", "suggested_hook"])
            self.assertEqual((code, payload["action"], payload["ok"], payload["written"], payload["files"]),
                             (0, "arch-starter", True, True,
                              [{"path": ".factonio/architecture_graph_check.py", "role": "script"},
                               {"path": ".factonio/architecture_graph_baseline.json", "role": "baseline"}]))
            self.assertEqual(payload["suggested_hook"]["report"],
                             {"parser": "sarif", "path": "build/factonio/architecture-rust.sarif"})
            self.assertEqual((repo / ".factonio/architecture_graph_check.py").read_bytes(),
                             (PLUGIN_ROOT / "src/factonio/harness/templates/architecture_graph_check.py").read_bytes())
            self.assertEqual(json.loads((repo / ".factonio/architecture_graph_baseline.json").read_text("utf-8"))["source"],
                             "rust")
            self.assertEqual(_git_status(repo), ["?? .factonio/architecture_graph_baseline.json",
                                                 "?? .factonio/architecture_graph_check.py"])
            code, out, _ = run("harness", "arch-starter", str(repo), "--stack", "go")
            self.assertEqual((code, out), (1, "REFUSED: svc architecture starter: would overwrite existing path(s): "
                                              ".factonio/architecture_graph_check.py, "
                                              ".factonio/architecture_graph_baseline.json (nothing written)\n"))
            self.assertEqual(json.loads((repo / ".factonio/architecture_graph_baseline.json").read_text("utf-8"))["source"],
                             "rust")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unwritable_factonio_dir_is_an_error_with_nothing_written(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            starter = repo / ".factonio"
            starter.mkdir()
            starter.chmod(0o500)
            try:
                code, out, _ = run("harness", "arch-starter", str(repo), "--stack", "go", "--json")
            finally:
                starter.chmod(0o700)
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertIn("harness arch-starter could not write the kit (nothing kept)", json.loads(out)["error"])
            self.assertEqual(list(starter.iterdir()), [])


class TestHarnessStructureStarterCli(unittest.TestCase):
    """`harness structure-starter`: default generic stack, WROTE / WOULD WRITE / REFUSED output, JSON fields and
    zero-write refusals."""

    def test_writes_once_then_refuses_and_rejects_unsupported_flags_without_writing(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            self.assertIn("structure-starter", run("harness", "--help")[1])
            for flags, why in (((("--force",)), "never overwrites existing files; --force is not supported"),
                               (("--name", "x"), "writes fixed files; --name is not supported"),
                               (("--backend", "tlc"), "writes fixed files; --backend is not supported"),
                               (("--stack", "java"), "requires --stack python|js_ts|go|rust|generic; got 'java'")):
                code, out, err = run("harness", "structure-starter", str(repo), *flags)
                self.assertEqual((code, out, err), (1, f"REFUSED: {repo} structure starter: harness structure-starter "
                                                       f"{why} (nothing written)\n", ""), flags)
                code, out, _ = run("harness", "structure-starter", str(repo), *flags, "--json")
                self.assertEqual((code, json.loads(out)["refused"], json.loads(out)["ok"]), (1, True, False))
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "structure-starter", str(repo), "--dry-run")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("WOULD WRITE: svc generic structure starter (2 files)\n"
                                           "  script: .factonio/structure_check.py\n"
                                           "  config: .factonio/structure.json\n"
                                           "  run check: python3 .factonio/structure_check.py\n"
                                           "  next: Tune include"), out)
            self.assertEqual(out.count("  suggested hook: "), 1)
            self.assertIn('\n--- .factonio/structure.json ---\n{\n  "schema_version": 1,', out)
            self.assertFalse((repo / ".factonio").exists())
            code, out, _ = run("harness", "structure-starter", str(repo), "--stack", "rust", "--json")
            payload = json.loads(out)
            self.assertEqual(list(payload), ["action", "ok", "written", "dry_run", "repo", "repo_path", "stack", "files",
                                             "run_check", "next_steps", "suggested_hooks"])
            self.assertEqual((code, payload["action"], payload["ok"], payload["written"], payload["files"]),
                             (0, "structure-starter", True, True,
                              [{"path": ".factonio/structure_check.py", "role": "script"},
                               {"path": ".factonio/structure.json", "role": "config"},
                               {"path": ".factonio/clippy-structure/clippy.toml", "role": "recipe"}]))
            self.assertEqual([h["name"] for h in payload["suggested_hooks"]], ["structure", "structure-rust"])
            templates = PLUGIN_ROOT / "src/factonio/harness/templates"
            self.assertEqual((repo / ".factonio/structure_check.py").read_bytes(),
                             (templates / "structure_check.py").read_bytes())
            self.assertEqual((repo / ".factonio/clippy-structure/clippy.toml").read_bytes(),
                             (templates / "clippy-structure.toml").read_bytes())
            self.assertEqual(_git_status(repo), ["?? .factonio/clippy-structure/clippy.toml",
                                                 "?? .factonio/structure.json", "?? .factonio/structure_check.py"])
            code, out, _ = run("harness", "structure-starter", str(repo), "--stack", "python")
            self.assertEqual((code, out), (1, "REFUSED: svc structure starter: would overwrite existing path(s): "
                                              ".factonio/structure_check.py, .factonio/structure.json (nothing "
                                              "written)\n"))
            self.assertFalse((repo / ".factonio/ruff-structure.toml").exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unwritable_recipe_dir_rolls_back_every_file(self):
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            recipe = repo / ".factonio/clippy-structure"
            recipe.mkdir(parents=True)
            recipe.chmod(0o500)
            try:
                code, out, _ = run("harness", "structure-starter", str(repo), "--stack", "rust", "--json")
            finally:
                recipe.chmod(0o700)
            self.assertEqual((code, json.loads(out)["ok"]), (1, False))
            self.assertIn("harness structure-starter could not write the kit (nothing kept)", json.loads(out)["error"])
            self.assertEqual(sorted(p.name for p in (repo / ".factonio").iterdir()), ["clippy-structure"])
            self.assertEqual(list(recipe.iterdir()), [])


class TestCaptureHarnessStaticServer(unittest.TestCase):
    """The README capture harness serves repo files with constant Content-Types and rejects escapes."""

    def test_serves_repo_files_with_static_types_and_rejects_escapes(self):
        import http.client
        import http.server
        import importlib.util
        import threading

        spec = importlib.util.spec_from_file_location("capture_readme_media_server", PLUGIN_ROOT / "tools" / "capture_readme_media.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), mod.HarnessHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path: str) -> tuple[int, str | None, bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            self.addCleanup(conn.close)
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.getheader("Content-Type"), resp.read()

        svg = get("/docs/images/architecture.svg?v=1")
        self.assertEqual(svg, (200, "image/svg+xml", (PLUGIN_ROOT / "docs" / "images" / "architecture.svg").read_bytes()))
        self.assertEqual(mod._file_content_type("/r/x.JS"), "application/javascript; charset=utf-8")
        self.assertEqual(get("/__harness/react.js")[:2], (200, "application/javascript; charset=utf-8"))
        self.assertEqual(get("/LICENSE")[:2], (200, "application/octet-stream"))
        for bad in ("/", "/desktop", "/../etc/passwd", "/desktop/../../etc/passwd", "/desktop\\plugin.js", "/missing.js"):
            self.assertEqual(get(bad)[0], 404, bad)



def _rail_layout_rows(search: str = "") -> list[dict[str, Any]]:
    """Header geometry the capture harness's `rail-layout.html` measures in headless Chromium."""
    import html
    import importlib.util
    import re

    spec = importlib.util.spec_from_file_location("capture_readme_media_layout", PLUGIN_ROOT / "tools" / "capture_readme_media.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
        chrome = mod.find_chrome()
    except FileNotFoundError as exc:
        raise unittest.SkipTest(str(exc)) from exc
    httpd, base = mod._start_capture_server()
    try:
        proc = subprocess.run([chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--window-size=1200,1600",
                               "--virtual-time-budget=20000", "--dump-dom", f"{base}/__harness/rail-layout.html{search}"],
                              capture_output=True, text=True, timeout=120)
    finally:
        httpd.shutdown()
        httpd.server_close()
    found = re.search(r'<pre id="qa-layout">(.*?)</pre>', proc.stdout, re.S)
    assert found is not None and found.group(1), f"rail-layout.html measured nothing ({proc.returncode}):\n{proc.stderr[-2000:]}"
    rows: list[dict[str, Any]] = json.loads(html.unescape(found.group(1)))
    return rows


class TestRailHeaderLayoutInChromium(unittest.TestCase):
    """The rail's Workstream headers, laid out by a real browser in the approved Unit cards shape: a title row (chevron,
    the full title wrapping, never ellipsized, then the menu) over one status row (status · reason under the title text,
    x/y at the row's end), collapsed and expanded."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = _rail_layout_rows()

    def test_sweep_covers_both_disclosure_states_fonts_and_narrow_to_wide_panes(self):
        seen = {(r["font"], r["pane"], r["expanded"]) for r in self.rows}
        self.assertEqual(seen, {(f, p, e) for f in ("host", "Arial") for p in (260, 280, 320, 344, 480, 560) for e in ("true", "false")})
        self.assertEqual(len(self.rows), 2 * 6 * 2 * 7)

    def test_status_row_sits_under_the_title_text_with_the_count_at_its_end(self):
        for r in self.rows:
            with self.subTest(font=r["font"], pane=r["pane"], ws=r["ws"], expanded=r["expanded"]):
                head, name, badge, count, menu = r["head"], r["name"], r["badge"], r["count"], r["menu"]
                self.assertLessEqual(head["bottom"], badge["top"])  # its own row under the title row
                self.assertLessEqual(badge["bottom"] - badge["top"], 18)  # one 11px line, never a 20px pill
                self.assertEqual(badge["left"], name["left"])
                self.assertLessEqual(name["right"], menu["left"])
                self.assertEqual(menu["top"], head["top"])  # the menu ends the title row
                self.assertLessEqual(menu["right"], r["rail"]["right"])  # never pushed out of the pane
                if count:  # at the row's end; a narrow pane in a wide font wraps it whole onto its own line under the words
                    same = (count["top"], count["bottom"]) == (badge["top"], badge["bottom"]) and badge["right"] < count["left"]
                    self.assertTrue(same or (r["pane"] < 320 and count["top"] >= badge["bottom"]), (badge, count))
                    self.assertLessEqual(count["right"], menu["right"])

    def test_every_menu_and_count_share_one_right_edge(self):
        edges: dict[tuple[str, str, int, str], set[float]] = {}
        for r in self.rows:
            for slot in ("menu", "count"):
                if r[slot]:
                    edges.setdefault((slot, r["font"], r["pane"], r["expanded"]), set()).add(r[slot]["right"])
        self.assertEqual({k: v for k, v in edges.items() if len(v) != 1}, {})
        self.assertEqual({k[0] for k in edges}, {"menu", "count"})

    def test_the_status_slots_never_move_between_collapsed_and_expanded(self):
        slots = {}
        for r in self.rows:
            slots.setdefault((r["font"], r["pane"], r["ws"]), set()).add(json.dumps([{k: v for k, v in (b or {}).items() if k in ("left", "right")}
                                                                                  for b in (r["name"], r["badge"], r["count"], r["menu"])]))
        self.assertEqual({k: len(v) for k, v in slots.items() if len(v) != 1}, {})

    def test_titles_keep_their_full_name_and_wrap_rather_than_clip(self):
        for r in self.rows:
            with self.subTest(font=r["font"], pane=r["pane"], ws=r["ws"], expanded=r["expanded"]):
                self.assertEqual((r["whiteSpace"], r["textOverflow"], r["title"]), ("normal", "clip", None))
                self.assertLessEqual(r["scrollWidth"], r["clientWidth"])
        wrapped = {(r["font"], r["pane"]) for r in self.rows if r["ws"] == "run-long" and r["name"]["bottom"] - r["name"]["top"] > 20}
        self.assertLessEqual({(f, p) for f in ("host", "Arial") for p in (260, 280, 320, 344)}, wrapped)  # wide panes may fit it

    def test_each_status_reads_its_words_after_one_leading_glyph_and_only_collapsed_running_work_spins_open_children_do(self):
        spin, x, dot = ([[g, "true", True]] for g in ("spinner", "x", "dot"))
        want = {"run-short": spin, "run-badge": spin, "run-nounits": spin, "run-long": spin, "wait-badge": [], "attn-long": x, "done-badge": dot}
        words = {"in_progress": "In progress", "waiting": "Waiting · Between units", "attention": "Attention", "done": "Done"}
        self.assertEqual({(r["ws"], r["expanded"], json.dumps(r["spinners"]), r["badgeText"], r["nameText"] == r["toggleText"]) for r in self.rows},
                         {(r["ws"], r["expanded"], json.dumps([] if want[r["ws"]] == spin and r["expanded"] == "true" else want[r["ws"]]), words[r["status"]], True) for r in self.rows})

    def test_a_served_status_never_squeezes_the_title(self):
        # Same title, any status: the title row is identical, so a reason or a spinner never takes width from it.
        names: dict[tuple[str, int, str], set[str]] = {}
        for r in self.rows:
            if r["ws"] in ("run-badge", "wait-badge", "done-badge"):
                names.setdefault((r["font"], r["pane"], r["expanded"]), set()).add(json.dumps(r["name"] | {"top": 0, "bottom": 0}))
        self.assertEqual({k: len(v) for k, v in names.items() if len(v) != 1}, {})


def _focus_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("capture_readme_media_focus", PLUGIN_ROOT / "tools" / "capture_readme_media_focus.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# A stand-in browser for `--remote-debugging-pipe`: answers one CDP command read on fd 3 with a reply on fd 4, or
# (`FAKE_CHROME_FAIL` set) reports a startup error on stderr and exits 3 before reading anything.
_FAKE_BROWSER = """import json, os, signal, sys, time
if os.environ.get("FAKE_CHROME_HELPER") and os.fork() == 0:  # a helper that ignores SIGTERM and keeps writing the profile
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.close(3)
    os.close(4)
    prof = os.path.join([a.split("=", 1)[1] for a in sys.argv if a.startswith("--user-data-dir=")][0], "Default")
    os.makedirs(prof, exist_ok=True)
    with open(os.environ["FAKE_CHROME_HELPER"], "w") as f:
        f.write(str(os.getpid()))
    for n in range(10**9):
        open(os.path.join(prof, str(n % 50)), "w").close()
        time.sleep(0.001)
if os.environ.get("FAKE_CHROME_FAIL"):
    sys.stderr.write("fake-chrome: error while loading shared libraries: libnss3.so\\n")
    sys.exit(3)
buf = b""
while b"\\0" not in buf:
    buf += os.read(3, 4096)
msg = json.loads(buf.split(b"\\0", 1)[0])
os.write(4, json.dumps({"id": msg["id"], "result": {"product": "Fake/1"}}).encode() + b"\\0")
os.read(3, 1)
"""


class TestCdpPipeLaunch(unittest.TestCase):
    """The focus probe hands its DevTools pipe to the browser on fds 3 / 4 without any shell's descriptor syntax: it
    starts under Ubuntu's dash as `/bin/sh` with high descriptors open, and a browser that dies at startup surfaces
    its exit status and stderr instead of a bare broken pipe."""

    def setUp(self) -> None:
        import shutil
        import tempfile

        self.mod = _focus_module()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.browser = Path(tmp.name) / "fake-chrome"
        self.browser.write_text(f"#!{sys.executable}\n{_FAKE_BROWSER}", encoding="utf-8")
        self.browser.chmod(0o755)
        # Ubuntu's /bin/sh is dash, which rejects multi-digit descriptors (`3<&10`): any shell launch runs under dash
        # here when it is installed (CI's Ubuntu always has it), whatever this host's /bin/sh is.
        dash = shutil.which("dash")
        real = subprocess.Popen

        def popen(args: Any, *a: Any, **kw: Any) -> Any:
            if dash and isinstance(args, list) and args and args[0] in ("/bin/sh", "sh"):
                args = [dash, *args[1:]]
            return real(args, *a, **kw)

        patcher = mock.patch.object(self.mod.subprocess, "Popen", popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Hold 40 descriptors so the probe's own pipes land on two-digit numbers.
        held = [os.pipe() for _ in range(20)]
        self.addCleanup(lambda: [os.close(fd) for pair in held for fd in pair])

    def test_the_browser_gets_the_pipe_on_fds_3_and_4_under_dash(self):
        page = self.mod.CdpPipe(str(self.browser), 800, 600)
        try:
            self.assertEqual(page.send("Browser.getVersion", page=False), {"product": "Fake/1"})
        finally:
            page.close()

    def test_a_browser_that_dies_at_startup_reports_its_exit_status_and_stderr(self):
        with mock.patch.dict(os.environ, {"FAKE_CHROME_FAIL": "1"}):
            page = self.mod.CdpPipe(str(self.browser), 800, 600)
        try:
            with self.assertRaises(RuntimeError) as raised:
                page.send("Browser.getVersion", page=False)
        finally:
            page.close()
        self.assertIn("exit status 3", str(raised.exception))
        self.assertIn("libnss3.so", str(raised.exception))

    @staticmethod
    def _kill_group(group: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, 9)

    def _helper_run(self, fail: bool) -> tuple[Path, int]:
        pid_file = self.browser.parent / "helper.pid"
        with mock.patch.dict(os.environ, {"FAKE_CHROME_HELPER": str(pid_file), **({"FAKE_CHROME_FAIL": "1"} if fail else {})}):
            page = self.mod.CdpPipe(str(self.browser), 800, 600)
        profile = Path(page._profile)
        try:
            for _ in range(200):
                if pid_file.exists() and pid_file.read_text():
                    break
                time.sleep(0.02)
            if fail:
                self.assertRaises(RuntimeError, page.send, "Browser.getVersion", page=False)
            else:
                page.send("Browser.getVersion", page=False)
        finally:
            page.close()
        return profile, int(pid_file.read_text())

    def test_close_kills_every_helper_and_removes_the_profile_it_was_writing(self):
        for fail in (False, True):  # a normal run and a browser that dies at startup leaving its helper behind
            with self.subTest(fail=fail), mock.patch.object(self.mod, "GROUP_EXIT_TIMEOUT_S", 1.0):
                profile, helper = self._helper_run(fail)
                self.assertFalse(profile.exists())
                with self.assertRaises(ProcessLookupError):
                    os.kill(helper, 0)

    def test_close_surfaces_a_process_group_that_outlives_sigkill_and_keeps_its_profile(self):
        pid_file = self.browser.parent / "helper.pid"
        with mock.patch.dict(os.environ, {"FAKE_CHROME_HELPER": str(pid_file)}):
            page = self.mod.CdpPipe(str(self.browser), 800, 600)
        group, profile = page._proc.pid, Path(page._profile)
        self.addCleanup(self._kill_group, group)
        page.send("Browser.getVersion", page=False)
        real = os.killpg
        with mock.patch.object(self.mod.os, "killpg", lambda pg, sig: real(pg, sig) if sig == 0 else None), \
                mock.patch.object(self.mod, "GROUP_EXIT_TIMEOUT_S", 0.2), self.assertRaisesRegex(RuntimeError, "outlived SIGKILL"):
            page.close()
        self.assertTrue(profile.is_dir())  # never deleted under a live writer
        real(group, 9)
        page.close()  # retrying once the group is gone reaps it and removes the profile
        self.assertFalse(profile.exists())


class TestFocusProbeCli(unittest.TestCase):
    """`capture_readme_media_focus.main` in process: the renderers it probes, its JSON report on stdout and `--out`, and
    its exit status (0 all pass, 1 any renderer fails, 2 no browser, argparse's 2 for an unknown renderer)."""

    def setUp(self) -> None:
        self.mod = _focus_module()
        self.probed: list[tuple[str, str]] = []
        self.verdicts = {"shim": True, "real": True}

        def probe(react: str, chrome: str) -> dict[str, Any]:
            self.probed.append((react, chrome))
            return {"browser": "Fake/1", "journeys": {}, "controls": {}, "pass": self.verdicts[react]}

        for target, value in ((self.mod, ("probe", probe)), (self.mod.media, ("find_chrome", lambda: "/opt/chrome"))):
            patcher = mock.patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.mod.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_both_renderers_pass_prints_and_writes_one_report_and_exits_0(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "nested" / "focus.json"
            code, out, err = self.run_main("--out", str(dest))
            written = json.loads(dest.read_text(encoding="utf-8"))
        self.assertEqual((code, err, self.probed), (0, "", [("shim", "/opt/chrome"), ("real", "/opt/chrome")]))
        self.assertEqual(json.loads(out), written)
        self.assertEqual((written["pass"], written["scenes"], written["panes"], sorted(written["renderers"])),
                         (True, list(self.mod.JOURNEY_SCENES), list(self.mod.PANES), ["real", "shim"]))

    def test_one_failing_renderer_fails_the_report_and_exits_1(self):
        self.verdicts["real"] = False
        code, out, _ = self.run_main()
        report = json.loads(out)
        self.assertEqual((code, report["pass"], report["renderers"]["shim"]["pass"], report["renderers"]["real"]["pass"]), (1, False, True, False))

    def test_a_single_renderer_probes_only_it(self):
        self.verdicts["shim"] = False
        code, out, _ = self.run_main("--react", "shim")
        self.assertEqual((code, [r for r, _ in self.probed], sorted(json.loads(out)["renderers"])), (1, ["shim"], ["shim"]))

    def test_no_browser_exits_2_with_the_reason_and_probes_nothing(self):
        with mock.patch.object(self.mod.media, "find_chrome", side_effect=FileNotFoundError("no Chrome/Chromium found")):
            code, out, err = self.run_main()
        self.assertEqual((code, out, err, self.probed), (2, "", "Error: no Chrome/Chromium found\n", []))

    def test_an_unknown_renderer_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as raised:
            self.run_main("--react", "preact")
        self.assertEqual((raised.exception.code, self.probed), (2, []))


class TestKeyboardFocusInChromium(unittest.TestCase):
    """Native CDP key events drive `desktop/plugin.js` through the capture shim and the host's real React reconciler:
    the rail's keyboard-only verification flow keeps one visible focus, and both renderers settle the focus controls
    (kept, removed, re-keyed, re-parented, blurred, effect-moved, disabled) the same expected way."""

    @classmethod
    def setUpClass(cls) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("capture_readme_media_focus", PLUGIN_ROOT / "tools" / "capture_readme_media_focus.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        try:
            chrome = mod.media.find_chrome()
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc)) from exc
        cls.mod = mod
        cls.reports = {react: mod.probe(react, chrome) for react in ("shim", "real")}

    def test_every_journey_step_keeps_a_visible_focus_in_both_renderers(self):
        for react, report in self.reports.items():
            self.assertEqual(set(report["journeys"]), {f"{s}@{p}" for s in self.mod.JOURNEY_SCENES for p in self.mod.PANES})
            for journey, steps in report["journeys"].items():
                self.assertEqual(len(steps), 7)
                for step in steps:
                    with self.subTest(react=react, journey=journey, step=step["step"]):
                        self.assertTrue(step["ok"], step)

    def test_real_react_keeps_the_very_same_disclosure_node_focused(self):
        for journey, steps in self.reports["real"]["journeys"].items():
            for step in (steps[i] for i in (1, 2, 3, 4)):  # every Enter / Space and the refresh, never Tab / Escape
                with self.subTest(journey=journey, step=step["step"]):
                    self.assertTrue(step["focus"]["same_node"], step)

    def test_both_renderers_settle_every_focus_control_as_expected(self):
        expected = {**{c: e for c, (_, e) in self.mod.CONTROL_CASES.items()}, **self.mod.RERENDER_CASES}
        for react, report in self.reports.items():
            with self.subTest(react=react):
                self.assertEqual({c: r["observed"] for c, r in report["controls"].items()}, expected)


class TestRailOneColumnGeometryInChromium(unittest.TestCase):
    """AI Verification open in the real `desktop/plugin.js`, measured by Chromium while the pane is resized: one column
    at every width (no two-column switch at 560px, even with a vertical scrollbar), its detail and lanes under its row,
    rows before detail in Tab order; nothing clips or scrolls sideways, dark and light, at several viewports."""

    PANES = (260, 280, 320, 480, 559, 560, 561, 600)
    # A short viewport scrolls the rail vertically (its scrollbar narrows the content box); a tall one does not.
    VIEWPORTS = ((1000, 560), (1340, 1560), (1600, 1000))

    @classmethod
    def setUpClass(cls) -> None:
        mod = _focus_module()
        try:
            chrome = mod.media.find_chrome()
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc)) from exc
        httpd, base = mod.media._start_capture_server(mod.media.harness_handler("shim"))
        page = mod.CdpPipe(chrome, 1400, 1600)
        try:
            page.open_page()
            cls.rows = [r for theme in ("dark", "light") for vp in cls.VIEWPORTS for r in mod.run_geometry(page, base, theme, vp, cls.PANES)]
        finally:
            page.close()
            httpd.shutdown()
            httpd.server_close()

    def test_every_theme_viewport_and_pane_was_measured_and_the_short_viewport_scrolls(self):
        self.assertEqual({(r["theme"], tuple(r["viewport"]), r["pane"]) for r in self.rows},
                         {(t, v, p) for t in ("dark", "light") for v in self.VIEWPORTS for p in self.PANES})
        self.assertTrue(all(r["scroll_y"] for r in self.rows if r["viewport"] == [1000, 560] and r["pane"] >= 559))

    def test_the_rail_is_exactly_the_pane_and_nothing_clips_or_scrolls_sideways(self):
        for r in self.rows:
            with self.subTest(theme=r["theme"], viewport=r["viewport"], pane=r["pane"]):
                self.assertEqual((r["rail"]["w"], r["scroll_x"], r["clipped"], r["expanded"]), (r["pane"], False, [], "true"))

    def test_at_every_width_the_detail_opens_under_its_row_in_one_column(self):
        for r in self.rows:
            with self.subTest(theme=r["theme"], viewport=r["viewport"], pane=r["pane"]):
                self.assertEqual((r["wide"], r["layout"], r["peek_in_row"], r["lane_rows"]), (None, None, True, 4))
                self.assertGreaterEqual(r["peek"]["y"], r["row"]["b"] - 0.5)
                order = r["order"]
                self.assertEqual(order[order.index("stage:ai_verification") + 1:order.index("stage:merge_gate")], ["open-dashboard"])  # the stage's icon, then its detail


class TestRailClocksAndGateEvidenceInChromium(unittest.TestCase):
    """The real `desktop/plugin.js` under the shim and the host's real React: only the running lane ticks while queued
    lanes served stale execution anchors keep their recorded time (a genuine 0s too), folded and open; and failing
    Merge Gate evidence (CI Rejected, Reviews Changes requested, Branch Conflicts) reflows whole, never clipped or
    scrolling sideways, dark and light, from 260px past 560px in the one layout; every scene's rail, all stages open,
    never says Failed / Consensus Reject / Review rejection and spins only in running units."""

    PANES = (260, 280, 320, 480, 559, 560, 561)
    SWEEP = ("",) + tuple(f"verify-{n}" for n in ("pending", "running", "pass", "disagreement", "failure", "missing", "plain", "fastpath", "blocked", "stale", "legacy", "local"))

    @classmethod
    def setUpClass(cls) -> None:
        mod = _focus_module()
        try:
            chrome = mod.media.find_chrome()
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc)) from exc
        cls.clocks: dict[tuple[str, int], dict[str, Any]] = {}
        cls.gate: list[dict[str, Any]] = []
        cls.sweep: list[dict[str, Any]] = []
        for react in ("shim", "real"):
            httpd, base = mod.media._start_capture_server(mod.media.harness_handler(react))
            page = mod.CdpPipe(chrome, 1400, 1600)
            try:
                page.open_page()
                for pane in (320, 560):
                    cls.clocks[(react, pane)] = mod.run_clocks(page, base, pane)
                cls.gate += [{**r, "react": react} for theme in ("dark", "light")
                             for r in mod.run_geometry(page, base, theme, (1340, 1560), cls.PANES, "verify-blocked")]
                cls.sweep += [{**mod.run_sweep(page, base, s, p), "react": react} for s in cls.SWEEP for p in (260, 320, 560)]
            finally:
                page.close()
                httpd.shutdown()
                httpd.server_close()

    def test_only_the_running_lane_ticks_folded_and_open(self):
        frozen = [["t_41c5b", "17s", "false"], ["t_41d5a", "0s", "false"]]
        for (react, pane), reads in self.clocks.items():
            with self.subTest(react=react, pane=pane):
                self.assertEqual(sorted(reads), ["folded@0", "folded@2200", "open@0", "open@2200"])
                for where in ("folded", "open"):
                    before, after = reads[f"{where}@0"], reads[f"{where}@2200"]
                    done = [["t_41c5a", "2m 14s", "false"]] if where == "open" else []
                    self.assertEqual((before[:-1], after[:-1]), (done + frozen, done + frozen))
                    self.assertEqual([before[-1][0], before[-1][2], after[-1][2]], ["t_41d5b", "true", "true"])
                    self.assertNotEqual(before[-1][1], after[-1][1])

    def test_failing_gate_evidence_reflows_whole_at_every_width_and_theme(self):
        self.assertEqual({(r["react"], r["theme"], r["pane"]) for r in self.gate}, {("shim", t, p) for t in ("dark", "light") for p in self.PANES} | {("real", t, p) for t in ("dark", "light") for p in self.PANES})
        for r in self.gate:
            with self.subTest(react=r["react"], theme=r["theme"], pane=r["pane"]):
                self.assertEqual((r["rail"]["w"], r["scroll_x"], r["clipped"], r["layout"]), (r["pane"], False, [], None))
                self.assertEqual([c["text"] for c in r["gate_cells"]], ["CIRejected", "ReviewsChanges requested", "BranchConflicts"])
                self.assertEqual([c["overflow"] for c in r["gate_cells"]], [False] * 3)
                host = r["rail"]
                self.assertTrue(all(host["x"] - 0.5 <= c["box"]["x"] and c["box"]["r"] <= host["r"] + 0.5 for c in r["gate_cells"]), r["gate_cells"])

    def test_no_retired_word_and_spinners_only_in_running_units_in_every_scene(self):
        self.assertEqual(len(self.sweep), 2 * 3 * len(self.SWEEP))
        for r in self.sweep:
            with self.subTest(react=r["react"], scene=r["scene"], pane=r["pane"]):
                self.assertEqual(r["banned"], [])
                self.assertEqual([u for u in r["units"] if (u[2] > 0) != (u[1] == "running")], [])
                self.assertEqual(r["more"], "View all in dashboard\u2197" if r["scene"] == "verify-local" else None)
        self.assertTrue(any(u[1] == "running" for r in self.sweep for u in r["units"]))


def _git_status(repo: Path) -> list[str]:
    proc = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=str(repo),
                          capture_output=True, text=True, check=True)
    return proc.stdout.splitlines()


if __name__ == "__main__":
    unittest.main()
