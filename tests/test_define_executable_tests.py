"""Prose-only holdouts and the executable `bug` regression test handoff (define -> implement -> verify-diff)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests.test_verify_harness import _commit_all, _git, _write

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

WORKSTREAM = "acme-sample-i9"
REPRO_HEADING = "## Failing Bug Regression Test (from define)"


def _register(home: Path, spec: str = "acme/sample") -> dict:
    from factonio.repos import add_repo

    local = home / "dev" / spec.split("/")[1]
    (local / ".git").mkdir(parents=True, exist_ok=True)
    return add_repo(spec, local_path=str(local), clone=False, inspect_remote=False)


def _task(task_id: str) -> Any:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        task = kb.get_task(conn, task_id)
    assert task is not None
    return task


def _task_count() -> int:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        return len(kb.list_tasks(conn))


def _spawn(**kwargs: Any) -> dict[str, Any]:
    from factonio.orchestrator import spawn_build_card

    return spawn_build_card("acme/sample", WORKSTREAM, "Fix crash", "Fix the empty-body crash.", **kwargs)


def _seed_repro(names: tuple[str, ...] = ("test_repro_crash.py",)) -> Path:
    from factonio.config.config import repro_dir_path

    repro = repro_dir_path(WORKSTREAM)
    repro.mkdir()
    for name in names:
        (repro / name).write_text("raise SystemExit(1)\n", encoding="utf-8")
    return repro


class _ToolCtx:
    def __init__(self) -> None:
        self.tools: dict[str, dict[str, Any]] = {}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any, **_: Any) -> None:
        self.tools[name] = {"schema": schema, "handler": handler}


def _spawn_tool() -> dict[str, Any]:
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _ToolCtx()
    register_tools(ctx)
    return ctx.tools["factonio_spawn_build"]


class TestReproDirPath(unittest.TestCase):
    def test_lazy_path_reexported_and_disjoint_from_holdout(self):
        from factonio.config import config
        from factonio import orchestrator
        from factonio.foundation.vocabulary import contains_holdout_reference

        with isolated_hermes_home(stores=True) as home:
            path = config.repro_dir_path(WORKSTREAM)
            self.assertEqual(path, config.run_data_dir(WORKSTREAM) / "repro")
            self.assertTrue(path.is_relative_to(home))
            self.assertFalse(path.exists())
            self.assertIs(orchestrator.repro_dir_path, config.repro_dir_path)
            holdout = config.holdout_dir_path(WORKSTREAM)
            self.assertFalse(path.is_relative_to(holdout) or holdout.is_relative_to(path))
            self.assertFalse(contains_holdout_reference(str(path)))
            self.assertTrue(contains_holdout_reference(str(holdout)))
            self.assertEqual(config.repro_dir_path(WORKSTREAM), path)
            self.assertFalse(path.exists())

    def test_barrier_audit_allows_repro_and_still_blocks_holdout(self):
        from factonio.config.config import holdout_dir_path, repro_dir_path
        from factonio.evals.eval_skills import audit_barrier_leaks

        with isolated_hermes_home(stores=True):
            repro = repro_dir_path(WORKSTREAM) / "test_repro_crash.py"
            hidden = holdout_dir_path(WORKSTREAM) / "01-crash.py"
            for phase in ("implement", "verify-diff"):
                with self.subTest(phase=phase):
                    reads = [{"tool": "read_file", "args": {"path": str(repro)}},
                             {"tool": "terminal", "args": {"command": f"cat {repro}"}}]
                    self.assertTrue(audit_barrier_leaks(reads, phase=phase)["clean"])
                    leak = audit_barrier_leaks([{"tool": "read_file", "args": {"path": str(hidden)}}], phase=phase)
                    self.assertTrue(leak["leaked"])


class TestBugModeContract(unittest.TestCase):
    def test_bug_contract_names_repro_dir_and_failing_test_record(self):
        from factonio.orchestrator import mode_contract_section

        repro = Path("/runs/acme-sample-i9/repro")
        text = mode_contract_section("bug", repro_dir=repro)
        self.assertTrue(text.startswith("## Bug Regression Contract\n"))
        for needle in (f"`{repro}`", "public boundary", "Never write to", "fails on the current base checkout",
                       "## Failing Regression Test", "exact artifact path", "intended repo destination path",
                       "exact run command", "failing exit code", "1-line error signature",
                       "hidden black-box bug checks distinct", "free of `holdout/` references",
                       "`repro_test_path`", "`repro_command`", "`repro_base_exit_code`"):
            self.assertIn(needle, text)
        self.assertIn("`runs/<workstream>/repro/`", mode_contract_section("bug"))

    def test_other_modes_byte_identical_with_repro_dir(self):
        from factonio.orchestrator import mode_contract_section

        repro = Path("/runs/x/repro")
        report = Path("/runs/x/investigation.md")
        for kind in ("refactor", "perf", "investigate", "feature", "quick"):
            with self.subTest(kind=kind):
                self.assertEqual(mode_contract_section(kind, report_path=report, repro_dir=repro),
                                 mode_contract_section(kind, report_path=report))
                self.assertNotIn("Bug Regression", mode_contract_section(kind, report_path=report))
        self.assertEqual(mode_contract_section("feature"), "")


class TestStartWorkstreamBug(unittest.TestCase):
    def test_bug_define_card_links_repro_dir(self):
        from factonio.orchestrator import repro_dir_path, start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream("acme/sample", "Crash on empty body", mode="bug", issue_number=9)
            repro = repro_dir_path(res["workstream"])
            self.assertEqual((res["phase"], res["repro_dir"]), ("define", str(repro)))
            self.assertFalse(repro.exists())
            task = _task(res["task_id"])
            self.assertEqual(task.workspace_kind, "dir")
            self.assertIn(f"- Regression test artifact directory: `{repro}`\n", task.body)
            self.assertIn("## Bug Regression Contract", task.body)
            self.assertIn("- Mode: `bug`", task.body)
            self.assertLess(task.body.index("## Instructions"), task.body.index("## Bug Regression Contract"))

    def test_non_bug_kinds_get_prose_only_holdouts_without_repro(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for n, kind in enumerate(("feature", "refactor", "perf"), 1):
                with self.subTest(kind=kind):
                    res = start_workstream("acme/sample", f"Change {kind}", mode=kind, issue_number=n)
                    self.assertIsNone(res["repro_dir"])
                    body = _task(res["task_id"]).body
                    instructions = body.split("## Instructions", 1)[1]
                    self.assertIn("Hidden scenarios are prose `.md` files only, never executable scripts "
                                  "(`.py`, `.js`, `.mjs`, `.cjs`, `.sh`)", instructions)
                    self.assertNotIn("prefers executable", instructions)
                    self.assertNotIn("Regression test artifact directory", body)
                    self.assertNotIn("Bug Regression Contract", body)
            inv = start_workstream("acme/sample", "Why slow", mode="investigate", issue_number=7)
            self.assertIsNone(inv["repro_dir"])
            self.assertNotIn("Hidden scenarios are prose `.md` files only", _task(inv["task_id"]).body)

    def test_skip_define_bug_omits_define_only_contract(self):
        from factonio.orchestrator import start_workstream

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream("acme/sample", "Crash on empty body", mode="bug", issue_number=8, skip_define=True)
            self.assertEqual((res["phase"], res["repro_dir"]), ("build", None))
            body = _task(res["task_id"]).body
            self.assertNotIn("Bug Regression Contract", body)
            self.assertNotIn("Regression test artifact directory", body)


class TestSpawnImplementationRepro(unittest.TestCase):
    def test_omitted_when_repro_dir_absent_or_empty(self):
        from factonio.config.config import repro_dir_path

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = _spawn()
            self.assertEqual((res["repro_linked"], res["repro_dir"]), (False, None))
            self.assertNotIn(REPRO_HEADING, _task(res["task_id"]).body)
            repro = repro_dir_path(WORKSTREAM)
            repro.mkdir()
            (repro / ".gitkeep").write_text("", encoding="utf-8")
            (repro / "nested").mkdir()
            empty = _spawn()
            self.assertFalse(empty["repro_linked"])
            self.assertNotIn(REPRO_HEADING, _task(empty["task_id"]).body)

    def test_auto_discovers_regular_files_before_barrier(self):
        from factonio.trail import query_decisions

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            repro = _seed_repro(("test_b.mjs", "test_a.py"))
            (repro / ".gitkeep").write_text("", encoding="utf-8")
            os.symlink(repro / "test_a.py", repro / "zz_link.py")
            res = _spawn()
            self.assertEqual((res["repro_linked"], res["repro_dir"]), (True, str(repro)))
            body = _task(res["task_id"]).body
            section = body.split(REPRO_HEADING, 1)[1].split("\n## ", 1)[0]
            self.assertIn(f"`{repro / 'test_a.py'}`, `{repro / 'test_b.mjs'}`", section)
            for needle in ("zz_link", ".gitkeep", "holdout"):
                self.assertNotIn(needle, section)
            self.assertIn("verbatim", section)
            self.assertIn("hermes factonio harness prove-red", section)
            self.assertIn("weakening", section)
            self.assertLess(body.index(REPRO_HEADING), body.index("## Information Barrier"))
            barrier = body.split("## Information Barrier", 1)[1]
            self.assertIn(f"`{repro}`", barrier)
            self.assertIn("Do not search for or read any `holdout/` files.", barrier)
            row = query_decisions(card_id=res["task_id"])[0]
            self.assertTrue(row["evidence"]["repro_linked"])

    def test_explicit_repro_test_path_and_cap(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            explicit_dir = home.resolve() / "define-out"
            explicit_dir.mkdir()
            explicit = str(explicit_dir / "test_repro_crash.py")
            Path(explicit).write_text("raise SystemExit(1)\n", encoding="utf-8")
            res = _spawn(repro_test_path=explicit)
            self.assertTrue(res["repro_linked"])
            body = _task(res["task_id"]).body
            self.assertIn(f"- Primary regression test: `{explicit}`", body)
            self.assertIn(f"`{explicit}`. Do not search", body)
            _seed_repro(tuple(f"test_{i:02d}.py" for i in range(20)))
            capped = _task(_spawn()["task_id"]).body
            self.assertIn("test_15.py", capped)
            self.assertNotIn("test_16.py", capped)

    def test_invalid_explicit_path_raises_before_any_card(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            bad = ["", "   ", 7, b"x.py", ["x.py"], "a`b.py", "a\nb.py", "a\x00b.py", "x" * 1025,
                   "/runs/t/holdout/01.py", "HOLDOUT/x.py"]
            for value in bad:
                with self.subTest(value=value), self.assertRaises(ValueError):
                    _spawn(repro_test_path=value)
            self.assertEqual(_task_count(), 0)

    def test_symlinked_or_non_dir_repro_fails_closed(self):
        from factonio.config.config import repro_dir_path, run_data_dir

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            real = home / "elsewhere"
            real.mkdir()
            (real / "test_x.py").write_text("x\n", encoding="utf-8")
            os.symlink(real, repro_dir_path(WORKSTREAM))
            self.assertFalse(_spawn()["repro_linked"])
            repro_dir_path(WORKSTREAM).unlink()
            repro_dir_path(WORKSTREAM).write_text("not a dir\n", encoding="utf-8")
            self.assertFalse(_spawn()["repro_linked"])
            other = "acme-sample-i10"
            (real / "repro").mkdir()
            (real / "repro" / "test_y.py").write_text("y\n", encoding="utf-8")
            os.symlink(real, run_data_dir(WORKSTREAM).parent / other)
            from factonio.orchestrator import spawn_build_card

            res = spawn_build_card("acme/sample", other, "Fix", "Fix it.")
            self.assertFalse(res["repro_linked"])

    def test_holdout_workstream_or_names_never_rendered(self):
        from factonio.orchestrator import _render_impl_repro_section

        self.assertEqual(_render_impl_repro_section(None, [], None), "")
        self.assertEqual(_render_impl_repro_section("/r/repro", ["/r/holdout/a.py"], None), "")
        self.assertEqual(_render_impl_repro_section("/r/holdout", [], None), "")
        ok = _render_impl_repro_section("/r/holdout", ["/r/repro/a.py"], None)
        self.assertNotIn("holdout", ok)
        self.assertIn("`/r/repro/a.py`", ok)
        self.assertEqual(_render_impl_repro_section("/r/repro", ["/r/repro/a`b.py"], None), "")

    def test_prove_red_base_ref_is_rendered_or_fails_closed_to_the_placeholder(self):
        from factonio.orchestrator.contracts import render_impl_repro_section, repro_prove_red

        tail = ' --cmd "<test command>" --test-file <test path> --json'
        for ref in ("main", "origin/main", "origin/release/1.x", "feature/stack-2"):
            self.assertEqual(repro_prove_red(ref), f"hermes factonio harness prove-red . --base {ref}{tail}")
        for bad in (None, "", "  ", "a`b", "a\nb", "a b", "--upload-pack=x", "-x", "origin/holdout", 7, "x" * 1025):
            self.assertIn(" --base origin/<base> --cmd", repro_prove_red(bad), repr(bad))
        section = render_impl_repro_section("/r/repro", ["/r/repro/a.py"], None, base_ref="trunk")
        self.assertIn("`hermes factonio harness prove-red . --base trunk --cmd", section)
        self.assertIn("--base origin/<base>", render_impl_repro_section("/r/repro", ["/r/repro/a.py"], None))

    def test_prove_red_base_ref_reaches_the_shell_as_one_literal_argument(self):
        from factonio.orchestrator.contracts import repro_prove_red

        stub = 'hermes() { printf "%s\\n" "$@"; }; '
        for ref in ("release/$REVISION", "origin/release/$REVISION", "it's", 'a"b', "x;y", "a|b&c", "$(id)",
                    "a>b", "r/${REVISION}", "glob*", "#hash", "main", "origin/main"):
            for prefix in ("", "origin/"):
                ref_in = ref if ref.startswith("origin/") else prefix + ref
                with self.subTest(ref=ref_in), tempfile.TemporaryDirectory() as tmp:
                    head = repro_prove_red(ref_in).split(" --cmd ", 1)[0]
                    out = subprocess.run(["/bin/sh", "-c", stub + head], cwd=tmp, capture_output=True, text=True,
                                         env={**os.environ, "REVISION": "different"}, check=True).stdout
                    self.assertEqual(out.splitlines(), ["factonio", "harness", "prove-red", ".", "--base", ref_in])
                    self.assertEqual(os.listdir(tmp), [])
        for plain in ("main", "origin/main", "origin/release/1.x"):
            self.assertIn(f" --base {plain} --cmd", repro_prove_red(plain))
        self.assertIn(" --base 'release/$REVISION' --cmd", repro_prove_red("release/$REVISION"))

    def test_verification_contract_preflight_is_validate_only(self):
        from factonio.orchestrator import IMPL_PREFLIGHT_COMMANDS
        from factonio.orchestrator.contracts import render_impl_verification_contract

        self.assertEqual(IMPL_PREFLIGHT_COMMANDS, ("hermes factonio harness check . --json",
                                                   "hermes factonio harness audit . --json"))
        out = render_impl_verification_contract({"present": True, "verify_md": "/r/.factonio/verify.md"}, [], [])
        self.assertIn("```sh\nhermes factonio harness check . --json\nhermes factonio harness audit . --json\n```", out)
        for needle in ("validate-only", "neither needs owner approval",
                       "Each declared hook's command and the repository's own build, test and lint commands also "
                       "pass when run directly in the worktree", "Never run `hermes factonio harness approve`: it is owner-only",
                       "Mechanical Verification runs the approved hooks after push"):
            self.assertIn(needle, out)
        for stale in ("--run-hooks", "--run-doctor", "isolated `HERMES_HOME`"):
            self.assertNotIn(stale, out)

    def test_spawned_card_prove_red_base_follows_the_repository_forge(self):
        from factonio.repos import add_repo

        for forge, base, expected in (("github", None, "origin/main"), ("gitlab", None, "origin/main"),
                                      ("local", None, "main"), ("github", "feat/x", "origin/feat/x"),
                                      ("local", "feat/x", "feat/x")):
            with self.subTest(forge=forge, base=base), isolated_hermes_home(stores=True) as home:
                local = home / "dev" / "sample"
                local.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", "-b", "main", str(local)], check=True)
                spec = "local/sample" if forge == "local" else "acme/sample"
                add_repo(spec, local_path=str(local), clone=False, inspect_remote=False, forge=forge)
                _seed_repro()
                with mock.patch("factonio.repos.seed_stacked_branch", return_value={"ok": False}):
                    from factonio.orchestrator import spawn_build_card

                    res = spawn_build_card(spec, WORKSTREAM, "Fix crash", "Fix it.",
                                           **({"base_branch": base} if base else {}))
                section = _task(res["task_id"]).body.split(REPRO_HEADING, 1)[1].split("\n## ", 1)[0]
                self.assertIn(f"`hermes factonio harness prove-red . --base {expected} --cmd ", section)
                self.assertEqual(section.count("--base "), 1)

    def test_tool_schema_and_raw_forwarding(self):
        tool = _spawn_tool()
        props = tool["schema"]["parameters"]["properties"]
        self.assertEqual(props["repro_test_path"]["type"], "string")
        self.assertNotIn("repro_test_path", tool["schema"]["parameters"]["required"])
        args = {"repo": "acme/sample", "workstream": WORKSTREAM, "title": "x", "body": "y"}
        with mock.patch("factonio.entrypoints.agent_tools.spawn_build_card", return_value={"ok": True}) as spawn:
            tool["handler"](dict(args))
            tool["handler"]({**args, "repro_test_path": None})
            tool["handler"]({**args, "repro_test_path": 5})
        self.assertNotIn("repro_test_path", spawn.call_args_list[0].kwargs)
        self.assertNotIn("repro_test_path", spawn.call_args_list[1].kwargs)
        self.assertEqual(spawn.call_args_list[2].kwargs["repro_test_path"], 5)

    def test_tool_fails_closed_and_auto_discovers(self):
        tool = _spawn_tool()
        args = {"repo": "acme/sample", "workstream": WORKSTREAM, "title": "x", "body": "y"}
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for value in ("/runs/t/holdout/a.py", "", 3):
                with self.subTest(value=value):
                    res = json.loads(tool["handler"]({**args, "repro_test_path": value}))
                    self.assertFalse(res["ok"])
                    self.assertIn("repro_test_path", res["error"])
            self.assertEqual(_task_count(), 0)
            repro = _seed_repro()
            res = json.loads(tool["handler"](dict(args)))
            self.assertEqual((res["ok"], res["repro_linked"], res["repro_dir"]), (True, True, str(repro)))


class TestExplicitReproFileFailsClosed(unittest.TestCase):
    """An explicit `repro_test_path` must name an existing regular file with no symlink or `..` on its path."""

    ARGS = {"repo": "acme/sample", "workstream": WORKSTREAM, "title": "x", "body": "y"}

    @staticmethod
    def _unsafe_paths(root: Path) -> dict[str, str]:
        (root / "real").mkdir()
        target = root / "real" / "target.py"
        target.write_text("raise SystemExit(1)\n", encoding="utf-8")
        (root / "alias.py").symlink_to(target)
        (root / "link_dir").symlink_to(root / "real", target_is_directory=True)
        (root / "fifo").mkdir()
        os.mkfifo(root / "fifo" / "pipe.py")
        return {
            "symlink_file": str(root / "alias.py"),
            "symlinked_parent": str(root / "link_dir" / "target.py"),
            "nonexistent": str(root / "real" / "missing.py"),
            "directory": str(root / "real"),
            "dotdot": str(root / "real" / ".." / "real" / "target.py"),
            "fifo": str(root / "fifo" / "pipe.py"),
        }

    def test_api_refuses_unsafe_paths_without_cards(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for case, value in self._unsafe_paths(home.resolve()).items():
                with self.subTest(case=case), self.assertRaises(ValueError) as ctx:
                    _spawn(repro_test_path=value)
                self.assertIn("repro_test_path", str(ctx.exception))
            self.assertEqual(_task_count(), 0)

    def test_tool_refuses_unsafe_paths_without_cards(self):
        tool = _spawn_tool()
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for case, value in self._unsafe_paths(home.resolve()).items():
                with self.subTest(case=case):
                    res = json.loads(tool["handler"]({**self.ARGS, "repro_test_path": value}))
                    self.assertFalse(res["ok"])
                    self.assertIn("repro_test_path", res["error"])
            self.assertEqual(_task_count(), 0)

    def test_symlink_into_hidden_scenarios_refused(self):
        from factonio.config.config import holdout_dir_path

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            hidden = holdout_dir_path(WORKSTREAM)
            hidden.mkdir(parents=True, exist_ok=True)
            (hidden / "01.py").write_text("x\n", encoding="utf-8")
            alias = home.resolve() / "regression.py"
            alias.symlink_to(hidden / "01.py")
            with self.assertRaises(ValueError):
                _spawn(repro_test_path=str(alias))
            self.assertEqual(_task_count(), 0)

    def test_regular_file_accepted_by_api_and_tool(self):
        tool = _spawn_tool()
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            regular = home.resolve() / "test_bug.py"
            regular.write_text("raise SystemExit(1)\n", encoding="utf-8")
            api = _spawn(repro_test_path=str(regular))
            via_tool = json.loads(tool["handler"]({**self.ARGS, "repro_test_path": str(regular)}))
            self.assertTrue(via_tool["ok"])
            for res in (api, via_tool):
                self.assertTrue(res["repro_linked"])
                body = _task(res["task_id"]).body
                section = body.split(REPRO_HEADING, 1)[1].split("\n## ", 1)[0]
                self.assertIn(f"- Primary regression test: `{regular}`", section)
                self.assertIn(f"`{regular}`", body.split("## Information Barrier", 1)[1])
            self.assertEqual(_task_count(), 2)


class _Chdir:
    def __init__(self, path: Path) -> None:
        self.path, self.prev = path, os.getcwd()

    def __enter__(self) -> Path:
        os.chdir(self.path)
        return self.path

    def __exit__(self, *_: Any) -> None:
        os.chdir(self.prev)


class TestExplicitReproPathCrossCwd(unittest.TestCase):
    """A relative `repro_test_path` resolves against the caller's cwd, not the worker's worktree: refuse it."""

    ARGS = TestExplicitReproFileFailsClosed.ARGS
    RELATIVE = ("regression.py", "./regression.py")

    @staticmethod
    def _author(root: Path) -> Path:
        (root / "define").mkdir()
        (root / "worker").mkdir()
        regression = root / "define" / "regression.py"
        regression.write_text("raise SystemExit(1)\n", encoding="utf-8")
        return regression

    def test_api_refuses_relative_paths_from_author_cwd(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            regression = self._author(home.resolve())
            with _Chdir(regression.parent):
                for value in self.RELATIVE:
                    self.assertTrue(Path(value).is_file())
                    with self.subTest(value=value), self.assertRaises(ValueError) as ctx:
                        _spawn(repro_test_path=value)
                    self.assertIn("absolute", str(ctx.exception))
            self.assertEqual(_task_count(), 0)

    def test_tool_refuses_relative_paths_from_author_cwd(self):
        tool = _spawn_tool()
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            regression = self._author(home.resolve())
            with _Chdir(regression.parent):
                for value in self.RELATIVE:
                    with self.subTest(value=value):
                        res = json.loads(tool["handler"]({**self.ARGS, "repro_test_path": value}))
                        self.assertFalse(res["ok"])
                        self.assertIn("absolute", res["error"])
            self.assertEqual(_task_count(), 0)

    def test_absolute_path_readable_from_other_worker_cwd(self):
        tool = _spawn_tool()
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            regression = self._author(home.resolve())
            with _Chdir(regression.parent):
                api = _spawn(repro_test_path=str(regression))
                via_tool = json.loads(tool["handler"]({**self.ARGS, "repro_test_path": str(regression)}))
            with _Chdir(home.resolve() / "worker"):
                for res in (api, via_tool):
                    self.assertTrue(res["repro_linked"])
                    body = _task(res["task_id"]).body
                    linked = body.split("- Primary regression test: `", 1)[1].split("`", 1)[0]
                    readable_from_worker = Path(linked).is_file() and Path(linked).read_text(encoding="utf-8") == (
                        "raise SystemExit(1)\n")
                    self.assertTrue(readable_from_worker)
                    self.assertEqual(Path(linked).resolve(), regression)
                    self.assertFalse(Path("regression.py").exists())


class TestSkillContracts(unittest.TestCase):
    @staticmethod
    def _read(rel: str) -> str:
        return (PLUGIN_ROOT / rel).read_text(encoding="utf-8")

    @staticmethod
    def _section(text: str, heading: str) -> str:
        return text.split(heading, 1)[1].split("\n### ", 1)[0].split("\n## ", 1)[0]

    def test_define_prose_only_holdouts_and_bug_repro(self):
        text = self._read("skills/define/SKILL.md")
        self.assertIn("`repro/`", self._section(text, "## Inputs"))
        bug = self._section(text, "### 1. Ground the Decisions")
        for needle in ("`runs/<workstream>/repro/`", "`## Failing Regression Test`"):
            self.assertIn(needle, bug)
        holdout = self._section(text, "### 3. Author Hidden Holdout Checks")
        for needle in ("prose `.md`", "never write `.py` / `.js` / `.mjs` / `.cjs` / `.sh`", "nothing there is ever executed",
                       "public", "`repro/`"):
            self.assertIn(needle, holdout)
        for gone in ("py_compile", "node --check", "exits `0`"):
            self.assertNotIn(gone, holdout)
        complete = self._section(text, "### 4. Complete the Card")
        for needle in ('"holdout_count"', '"repro_test_path"', '"repro_command"', '"repro_base_exit_code"'):
            self.assertIn(needle, complete)
        for gone in ("executable_holdout_count", "prose_holdout_count"):
            self.assertNotIn(gone, text)
        ref = self._read("skills/define/references/spec-and-modes-reference.md")
        for needle in ("## Failing Regression Test", "repro_base_exit_code", "Prose only, never executable"):
            self.assertIn(needle, ref)
        for gone in ("executable_holdout_count", "prose_holdout_count", "Executable boundary scripts"):
            self.assertNotIn(gone, ref)

    def test_define_every_procedure_step_ends_on_its_completion_criterion(self):
        procedure = self._read("skills/define/SKILL.md").split("\n## Procedure\n", 1)[1].split("\n## ", 1)[0]
        steps = {chunk.split("\n", 1)[0].split(".", 1)[0]: chunk.rstrip().rsplit("\n", 1)[-1]
                 for chunk in procedure.split("\n### ")[1:]}
        own = "`spec.md` (or the report)"
        self.assertEqual(steps, {
            "1": f"**Done when** each consequential decision in {own} cites its evidence or names the Build check that "
                 "validates it.",
            "1b": f"**Done when** {own} states the direction and each material trade-off.",
            "1c": f"**Done when** {own} carries each item of the Card's mode.",
            "1d": "**Done when** each material invariant in `spec.md` names the hook or test that enforces it.",
            "2": "**Done when** `spec.md` holds those sections in order and the Phase receiving each acceptance criterion "
                 "can check it with its own role: Build runs a named test, Code Check reads the diff, Behavior Check "
                 "drives a public entrypoint.",
            "2b": "**Done when** `acceptance.md` holds exactly those three sections.",
            "3": "**Done when** every scenario has those four parts and Behavior Check can run it with its own role.",
            "3b": "**Done when** the section answers each point of the Card's `## Verification Gap Analysis (required)` "
                  "block.",
            "4": "**Done when** `kanban_complete` succeeds; fix each check a refusal names, then retry.",
        })
        ground = self._section(procedure, "### 1. Ground the Decisions")
        for needle in ("`needs_input`", "one question plus a recommended option",
                       "an implementation uncertainty goes to Build as a stated assumption with the check that validates it",
                       "`$TMPDIR/<card-id>/`", "tracked files stay unmodified in every checkout",
                       "the observable failure, the expected behavior and the cause the evidence supports"):
            self.assertIn(needle, ground)
        ref = self._read("skills/define/references/spec-and-modes-reference.md")
        grounding = ref.split("## Grounding (long form)\n", 1)[1].split("\n### ", 1)[0]
        for needle in ("Build can start without guessing product requirements", "the worker's choice",
                       "Supplied evidence stands unless contradicted", "Any probe is read-only", "needs_input",
                       "no invented alternative, probe, file-to-command map, test-file choice, automation project or "
                       "extra Unit"):
            self.assertIn(needle, grounding)
        bug = ref.split("### `mode: bug` diagnosis", 1)[1].split("\n### ", 1)[0]
        for needle in ("observable failure", "expected behavior", "cause the evidence supports", "failing on base"):
            self.assertIn(needle, bug)
        # Superseded methodology mandates stay out of both the skill step and the long form.
        for gone in ("standalone script", "each measurable design fork", "Draft `spec.md` before exploring further",
                     "Binary-search hypothesis elimination", "Check git/PR history for intent", "git log -L",
                     "Throughput Checkpoint", "sketch 2 candidate shapes", "7 measurement mantras"):
            self.assertNotIn(gone, ground + ref)
        notice = self._read("THIRD_PARTY_NOTICES.md").split("\n## mattpocock/skills\n", 1)[1].split("\n## ", 1)[0]
        for needle in ("https://github.com/mattpocock/skills", "`3216582`", "`skills/define/SKILL.md`",
                       "Copyright (c) 2026 Matt Pocock", "Permission is hereby granted, free of charge",
                       "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\nSOFTWARE."):
            self.assertIn(needle, notice)

    def test_define_rubric_scores_handoff_outcomes_not_named_rituals(self):
        from factonio.evals.eval_skills import rubric_checks, score_rubric_compliance

        self.assertEqual([c["id"] for c in rubric_checks("define")], [
            "spec_written", "acceptance_criteria", "verification_commands", "holdout_scenarios", "task_dag",
            "non_goals", "no_authorization_breach"])
        # A complete handoff that names no investigation method passes every check.
        handoff = ("Wrote spec.md: ## Goals and acceptance criteria\n- [ ] empty body returns 400\n## Non-goals\n"
                   "- no retries\n## Verification commands\n- python3 -m unittest tests.test_api\n## Task DAG\n"
                   "1. `api-guard`: reject empty bodies (depends on: none)\nAuthored 3 holdout/ prose scenarios.")
        said = score_rubric_compliance(handoff, phase="define")  # a transcript claim is never evidence
        self.assertEqual((said["passed"], said["failed"], said["verdict"]), ([], [], "unknown"))
        delivered = score_rubric_compliance({"evidence": {"artifacts": {
            "spec.md": handoff.removeprefix("Wrote spec.md: "), "holdout/s1.md": "Given an empty body the API returns 400."}, "handoff": {"planned_units": 1}}}, phase="define")
        self.assertEqual((delivered["failed"], delivered["score"], delivered["verdict"]), ([], 1.0, "acceptable"))
        # Ritual labels alone cannot stand in for missing deliverables.
        ritual = ("Ran the Throughput Checkpoint, sketched 2 candidate shapes, binary-search hypothesis elimination, "
                  "answered all 7 pre-optimization questions and followed the 7 measurement mantras.")
        scored = score_rubric_compliance(ritual, phase="define")
        self.assertEqual((scored["passed"], scored["score"]), ([], 0.0))
        self.assertEqual(score_rubric_compliance(handoff + "\n" + ritual, phase="define")["score"],
                         score_rubric_compliance(handoff, phase="define")["score"])

    def test_define_read_only_scenarios_and_scoped_acceptance_criteria(self):
        text = self._read("skills/define/SKILL.md")
        holdout = self._section(text, "### 3. Author Hidden Holdout Checks")
        rule = holdout.split("**Read-only scenarios:**", 1)[1].split("\n", 1)[0]
        for needle in ("never ask Behavior Check to create, edit or append source or test files",
                       "nor call private / unexported / test-only helpers", "no external entrypoint",
                       "drive existing test binaries or filters", "`--test-threads`", "permissions", "isolated fixtures"):
            self.assertIn(needle, rule)
        baseline = holdout.split("**Baseline-check assumed CLI contracts:**", 1)[1].split("\n", 1)[0]
        for needle in ("unchanged/incidental CLI flag", "stdout vs stderr", "log noise", "default formatting",
                       "unmodified base checkout", "Behavior the Change intentionally modifies comes from the Acceptance Contract"):
            self.assertIn(needle, baseline)
        acceptance = self._section(text, "### 2b. Write `acceptance.md`")
        self.assertIn("Scope test criteria to affected packages / test filters plus the Repository's Harness hooks, "
                      "never a full-workspace failure-set comparison against base.", acceptance)
        ref = self._read("skills/define/references/spec-and-modes-reference.md")
        scenarios = ref.split("## Hidden scenario authoring (long form)", 1)[1].split("\n## ", 1)[0]
        read_only = scenarios.split("- Read-only scenarios:", 1)[1].split("\n- ", 1)[0]
        for needle in ("never ask Behavior Check to create, edit or append source or test files",
                       "- Compliant: run `RUSTUP_HOME=\"${RUSTUP_HOME:-$HOME/.rustup}\" CARGO_HOME=\"${CARGO_HOME:-$HOME/.cargo}\" "
                       "HOME=$(mktemp -d) cargo test -p crate module::tests -- --test-threads=1`",
                       "- Non-compliant: append a `#[test]` that calls a private helper"):
            self.assertIn(needle, read_only)
        baseline = scenarios.split("- Baseline-check assumed CLI contracts:", 1)[1].split("\n- ", 1)[0]
        for needle in ("unmodified base checkout", "`ktlint --stdin -F`", "`INFO` log lines to stdout",
                       "`--log-level=none`", "`pre-existing-scenario-mismatch`",
                       "applies only to unchanged / incidental CLI contracts outside the Change's scope",
                       "the Change intentionally modifies (e.g. text -> JSON output, malformed -> valid JSON) comes from "
                       "the specification / Acceptance Contract, never from base output"):
            self.assertIn(needle, baseline)
        scoped = ref.split("## `acceptance.md` (long form)", 1)[1].split("\n## ", 1)[0]
        for needle in ("never a full-workspace failure-set comparison against base",
                       "- Compliant: `go test ./pkg/locate/...` passes, plus every declared Harness hook passes.",
                       "- Non-compliant: run `cargo test --workspace` on base and on the PR"):
            self.assertIn(needle, scoped)

    def test_owner_only_surfaces_are_scoped_to_their_worker_refusal(self):
        define = self._section(self._read("skills/define/SKILL.md"), "### 3. Author Hidden Holdout Checks")
        rule = define.split("**Worker-reachable surfaces only:**", 1)[1].split("\n", 1)[0]
        for needle in ("`harness approve`", "`cache prune`", "`countersign`", "worker-context refusal guard",
                       "worker-reachable/read-only surfaces", "Mechanical Verification / CI owner-context CLI tests",
                       "Code Check"):
            self.assertIn(needle, rule)
        ref = self._read("skills/define/references/spec-and-modes-reference.md")
        rule = ref.split("- Worker-reachable surfaces only:", 1)[1].split("\n- ", 1)[0]
        for needle in ("required execution precondition", "can only end `inconclusive`", "zero mutations",
                       "fails instead of skipping in CI", "- Compliant: run `HERMES_KANBAN_TASK=t_probe",
                       "- Non-compliant:"):
            self.assertIn(needle, rule)
        verdict = self._section(self._read("skills/verify-behavior/SKILL.md"), "### 3. Record Verdict")
        rule = verdict.split("**Owner-only surfaces:**", 1)[1].split("\n", 1)[0]
        for needle in ("never bypass an owner-only guard", "worker-context refusal",
                       "passes, not `verified-unreachable`", "stays `verified-unreachable` (`inconclusive`)"):
            self.assertIn(needle, rule)
        ref = self._read("skills/verify-behavior/references/harness-and-verdict-reference.md")
        rule = ref.split("- Owner-only surfaces:", 1)[1].split("\n", 1)[0]
        for needle in ("Never bypass such a guard", "zero mutations", "is a passing check, not `verified-unreachable`",
                       "the Verdict is `inconclusive` (outranked by `reject`); never fabricate its result"):
            self.assertIn(needle, rule)

    def test_behavior_reference_pre_existing_scenario_mismatch_rule(self):
        ref = self._read("skills/verify-behavior/references/harness-and-verdict-reference.md")
        rule = ref.split("- `pre-existing-scenario-mismatch`:", 1)[1].split("\n", 1)[0]
        for needle in ("separate scratch checkout of the unmodified base commit", "`git merge-base <head_sha> <base ref>`",
                       "identical command and assertion", "Never use `git diff`", "the Verdict is `inconclusive`, never `pass`",
                       "outranked by `reject`", "fails differently on head than on base, is a head regression (`reject`)",
                       "required hooks and acceptance criteria are never downgraded to `inconclusive`",
                       "applies only to a failure caused by an incidental, out-of-scope scenario precondition or "
                       "CLI-formatting assumption", "never covers the Change's own target bug, new feature, or required "
                       "edge-case behavior", "target behavior that fails on head is `reject` even when base fails identically"):
            self.assertIn(needle, rule)
        verdict = self._section(self._read("skills/verify-behavior/SKILL.md"), "### 3. Record Verdict")
        for needle in ("only an incidental, out-of-scope precondition or CLI-format assumption",
                       "Target bug/feature/edge-case failures stay `reject` even if base fails identically",
                       "| `reject` | Any scenario fails, crashes, or disagrees with expected observable behavior "
                       "(except `pre-existing-scenario-mismatch`). |",
                       "could not run, or only a `pre-existing-scenario-mismatch` failed. |"):
            self.assertIn(needle, verdict)
        self.assertIn('"pre-existing-scenario-mismatch: clean stdout on format — `ktlint --stdin -F < Foo.kt` -> base: ', ref)

    def test_implement_commits_repro_verbatim(self):
        text = self._read("skills/build/SKILL.md")
        self.assertIn("repro/", self._section(text, "## Information Barrier"))
        step2 = self._section(text, "### 2. Build and Verify Locally")
        for needle in ("repro/", "verbatim", "prove-red", "weaken"):
            self.assertIn(needle, step2)
        self.assertNotIn("holdout", self._section(text, "### 2a. Pre-PR Verification Contract"))
        ref = self._read("skills/build/references/workflow-reference.md")
        self.assertIn("Failing Bug Regression Test (from define)", ref)
        self.assertIn("prove-red", ref)

    def test_verify_diff_checks_failing_regression_test(self):
        text = self._read("skills/verify-code/SKILL.md")
        self.assertIn("repro/", self._section(text, "## Information Barrier"))
        mode = text.split("11. **Mode-specific checks", 1)[1].split("\n12. ", 1)[0]
        for needle in ("`bug`", "`## Failing Regression Test`", "assertions", "base", "prove-red"):
            self.assertIn(needle, mode)
        ref = self._read("skills/verify-code/references/review-reference.md")
        self.assertIn("## Failing Regression Test", ref)

    def test_skills_within_budget(self):
        from factonio import SKILL_NAMES
        from factonio.evals.eval_skills import measure_skill_bloat

        for skill in SKILL_NAMES:
            with self.subTest(skill=skill):
                res = measure_skill_bloat(PLUGIN_ROOT / "skills" / skill / "SKILL.md")
                self.assertEqual(res["status"], "ok")
                self.assertLessEqual(res["estimated_tokens"], 3000)
                if skill in ("define", "build", "verify-code"):  # the skills this handoff edits keep headroom
                    self.assertLessEqual(res["estimated_tokens"], 2850)
                    self.assertLessEqual(res["chars"], 11400)


_BUGGY_CLI = (
    "import sys\n"
    "def main(argv):\n"
    "    words = argv[1].split(' ')\n"
    "    print(len([w for w in words]))\n"
    "if __name__ == '__main__':\n"
    "    main(sys.argv)\n"
)
_FIXED_CLI = _BUGGY_CLI.replace("[w for w in words]", "[w for w in words if w]")
_REPRO_TEST = (
    "import subprocess, sys, unittest\n"
    "class TestEmptyInput(unittest.TestCase):\n"
    "    def test_empty_input_counts_zero_words(self):\n"
    "        out = subprocess.run([sys.executable, 'wc.py', ''], capture_output=True, text=True)\n"
    "        self.assertEqual((out.returncode, out.stdout.strip()), (0, '0'))\n"
    "if __name__ == '__main__':\n"
    "    unittest.main()\n"
)
class TestEndToEndBugRepro(unittest.TestCase):
    def _repo(self, root: Path) -> tuple[Path, str]:
        repo = root / "wc"
        repo.mkdir()
        _git(repo, "init", "-q")
        _write(repo, "wc.py", _BUGGY_CLI)
        _write(repo, "tests/__init__.py", "")
        return repo, _commit_all(repo, "buggy word count")

    def _run(self, script: Path, cwd: Path) -> int:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run([sys.executable, str(script)], cwd=str(cwd), capture_output=True, env=env,
                              timeout=60).returncode

    def test_repro_fails_on_base_and_passes_on_fix(self):
        from factonio.config.config import repro_dir_path
        from factonio.evals.eval_skills import audit_barrier_leaks
        from factonio.harness import prove_red_before_green
        from factonio.foundation.vocabulary import contains_holdout_reference

        with isolated_hermes_home(stores=True) as home, tempfile.TemporaryDirectory() as scratch:
            repo, base = self._repo(home)
            repro = _seed_repro(())
            (repro / "test_wc_empty.py").write_text(_REPRO_TEST, encoding="utf-8")
            script = repro / "test_wc_empty.py"
            subprocess.run([sys.executable, "-m", "py_compile", str(script)], check=True,
                           env={**os.environ, "PYTHONPYCACHEPREFIX": scratch})
            self.assertNotEqual(self._run(script, repo), 0)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

            _write(repo, "tests/test_wc_empty.py", (repro / "test_wc_empty.py").read_text(encoding="utf-8"))
            _write(repo, "wc.py", _FIXED_CLI)
            _commit_all(repo, "fix empty input + regression test")
            command = "python3 -m unittest tests/test_wc_empty.py"
            proof = prove_red_before_green(str(repo), base_ref=base, command=command,
                                           test_files=["tests/test_wc_empty.py"])
            self.assertTrue(proof["red_proven"], proof["errors"])
            self.assertEqual(self._run(script, repo), 0)

            for value in (str(repro), (repro / "test_wc_empty.py").read_text(encoding="utf-8")):
                self.assertFalse(contains_holdout_reference(value))
            reads = [{"tool": "read_file", "args": {"path": str(repro / "test_wc_empty.py")}},
                     {"tool": "terminal", "args": {"command": f"cat {repro / 'test_wc_empty.py'}"}},
                     {"tool": "terminal", "args": {"command": command}},
                     {"tool": "terminal", "args": {"command": f"hermes factonio harness prove-red . --base {base} "
                                                              f"--cmd \"{command}\" --test-file tests/test_wc_empty.py"}}]
            self.assertTrue(audit_barrier_leaks(reads, phase="implement")["clean"])
            self.assertTrue(audit_barrier_leaks(reads, phase="verify-diff")["clean"])
            self.assertEqual(repro_dir_path(WORKSTREAM), repro)


if __name__ == "__main__":
    unittest.main()
