"""Declarative `CommandSpec` (CLI) and `ToolSpec` (agent tools) registries: completeness, `--json` parity, patch seams."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import sys
import unittest
from dataclasses import FrozenInstanceError
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

CLI_COMMANDS = [
    "init", "add", "update", "remove", "list", "models", "panel", "specialists", "start", "status", "verify", "change-gate",
    "restack-change", "publish-change", "land-change", "countersign", "retry-decision", "close-change", "archive", "done", "pause",
    "resume", "worktrees", "cache", "trail", "metrics", "harness", "issues", "eval", "doctor", "arena",
    "telemetry",
]


class _FakeCtx:
    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any) -> None:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}


def _provides_tools() -> list[str]:
    text = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
    block = text.split("provides_tools:", 1)[1]
    names = []
    for line in block.splitlines()[1:]:
        m = re.match(r"\s+-\s+(\S+)\s*$", line)
        if not m:
            break
        names.append(m.group(1))
    return names


def _cli() -> tuple[argparse.ArgumentParser, Any]:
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

    return parser, run


class TestCommandSpecRegistry(unittest.TestCase):
    def test_registry_lists_thirty_two_commands_with_literal_add_parser_calls(self):
        from factonio.entrypoints import commands

        names = [spec.name for spec in commands.COMMAND_SPECS]
        self.assertEqual(names, CLI_COMMANDS)
        self.assertEqual(len(set(names)), 32)
        update = next(s for s in commands.COMMAND_SPECS if s.name == "update")
        self.assertEqual(update.aliases, ("edit",))
        with self.assertRaises(FrozenInstanceError):
            update.name = "changed"  # frozen dataclass
        # harness.py discovers CLI surfaces by scanning commands.py for literal .add_parser("<name>") calls.
        source = (PLUGIN_ROOT / "src/factonio/entrypoints/commands.py").read_text(encoding="utf-8")
        found = re.findall(r"\.add_parser\(\s*[rbuf]?[\"']([^\"']+)[\"']", source)
        self.assertEqual(sorted(found), sorted(CLI_COMMANDS))

    def test_multi_action_commands_keep_positional_action(self):
        parser, _ = _cli()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        for name in ("arena", "eval", "harness", "issues"):
            sp = sub.choices[name]
            self.assertFalse(any(isinstance(a, argparse._SubParsersAction) for a in sp._actions), name)
        for name in ("arena", "eval", "harness"):
            positional = [a.dest for a in sub.choices[name]._actions if not a.option_strings]
            self.assertIn("action", positional, name)

    def test_every_subcommand_accepts_json_before_and_after(self):
        parser, _ = _cli()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        for name in CLI_COMMANDS:
            opts = [s for a in sub.choices[name]._actions for s in a.option_strings]
            self.assertIn("--json", opts, name)
        samples = {
            "list": [], "models": [], "doctor": [], "init": [], "remove": ["acme/x"], "add": ["acme/x"],
            "change-gate": ["acme/x", "7"], "status": [], "trail": [], "close-change": ["acme/x", "7"], "archive": ["ws-1"],
        }
        for name, rest in samples.items():
            with self.subTest(name=name):
                self.assertTrue(parser.parse_args([name, *rest, "--json"]).json)
                self.assertTrue(parser.parse_args(["--json", name, *rest]).json)
                self.assertFalse(getattr(parser.parse_args([name, *rest]), "json", False))

    def test_list_and_models_json_before_and_after_subcommand_match(self):
        with isolated_hermes_home():
            _, run = _cli()
            for name in ("list", "models"):
                after = run(name, "--json")
                before = run("--json", name)
                self.assertEqual(after[0], 0, after)
                self.assertEqual(after, before)
                self.assertIsInstance(json.loads(after[1]), dict)
            self.assertEqual(json.loads(run("list", "--json")[1]), {"repos": {}})

    def test_remove_and_pr_gate_errors_honor_trailing_json(self):
        with isolated_hermes_home():
            _, run = _cli()
            code, out, _ = run("remove", "acme/missing", "--json")
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])
            code, out, _ = run("change-gate", "acme/x", "--json")
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out), {"ok": False, "error": "pass a change_id or --stack 12,13,14"})
            code, out, _ = run("change-gate", "acme/x")
            self.assertEqual((code, out), (1, "Error: pass a change_id or --stack 12,13,14\n"))

    def test_no_subcommand_prints_usage(self):
        _, run = _cli()
        code, out, _ = run()
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("Usage: hermes factonio {init|add|update|"))


class TestToolSpecRegistry(unittest.TestCase):
    def test_registry_matches_plugin_yaml_provides_tools(self):
        from factonio.entrypoints import agent_tools
        from factonio.entrypoints.agent_tools import register_tools

        expected = _provides_tools()
        self.assertEqual(len(expected), 20)
        self.assertEqual(sorted(s.name for s in agent_tools.TOOL_SPECS), sorted(expected))
        ctx = _FakeCtx()
        register_tools(ctx)
        self.assertEqual(sorted(ctx.tools), sorted(expected))
        for spec in agent_tools.TOOL_SPECS:
            entry = ctx.tools[spec.name]
            self.assertEqual(entry["toolset"], "factonio")
            self.assertEqual(list(entry["schema"]), ["name", "description", "parameters"])
            self.assertEqual(entry["schema"]["name"], spec.name)
            self.assertEqual(entry["schema"]["parameters"]["type"], "object")

    def test_shared_wrapper_turns_exceptions_into_json_errors(self):
        from factonio.entrypoints.agent_tools import register_tools

        ctx = _FakeCtx()
        register_tools(ctx)
        res = json.loads(ctx.tools["factonio_bootstrap_verify"]["handler"]({"repo": "x", "action": "bogus"}))
        self.assertEqual(res, {"ok": False, "error": "action must be one of init, check, show, audit, verify-trace, run-mechanical-checks, migrate; got 'bogus'"})
        res = json.loads(ctx.tools["factonio_add_repo"]["handler"]({}))
        self.assertFalse(res["ok"])

    def test_module_level_patch_seams_resolve_at_call_time(self):
        from factonio.entrypoints.agent_tools import register_tools

        ctx = _FakeCtx()
        register_tools(ctx)  # registered BEFORE patching: handlers must still see the patched names
        tools = {name: entry["handler"] for name, entry in ctx.tools.items()}
        cases = [
            ("inspect_change_gate", "factonio_change_gate", {"repo": "acme/x", "change_id": 3}),
            ("inspect_stack_gate", "factonio_change_gate", {"repo": "acme/x", "stack_change_ids": [3, 4]}),
            ("land_change", "factonio_land_change", {"repo": "acme/x", "change_id": 3}),
            ("publish_pr", "factonio_publish_change", {"repo": "acme/x", "branch": "b"}),
            ("restack_pr", "factonio_restack_change", {"repo": "acme/x", "change_id": 3}),
            ("restack_stack", "factonio_restack_change", {"repo": "acme/x", "parent_change_id": 2}),
        ]
        auto = mock.patch("factonio.entrypoints.agent_tools.effective_tool_policy", return_value="auto")  # merge/publish gate
        for attr, tool, args in cases:
            with self.subTest(attr=attr), isolated_hermes_home(), auto, \
                    mock.patch(f"factonio.entrypoints.agent_tools.{attr}", return_value={"ok": True, "seam": attr}) as fake:
                self.assertEqual(json.loads(tools[tool](args)), {"ok": True, "seam": attr})
                self.assertEqual(fake.call_count, 1)


if __name__ == "__main__":
    unittest.main()
