"""`harness init` with declared hooks (explicit `hooks=[...]` or the prior harness's preserved hooks) plans and writes
the Stack Pack starter `.factonio/` support files those hooks reference, and fails closed on a dangling `.factonio/`
reference instead of writing a harness that points at a missing file."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _FakeCtx, _commit_all, _git, _write, harness_cli, start_approval_stub

setUpModule = start_approval_stub

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

TEMPLATES = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates"
OUT = "build/factonio"

# The JS/TS starter hooks exactly as a fresh `harness init` scaffolds them for a repository with no adopted configs.
CODE_HEALTH_JS = {
    "name": "code-health-js", "kind": "code_health", "optional": True,
    "command": (f"mkdir -p {OUT} && npx --no-install oxlint -c .factonio/oxlint-complexity.json -f sarif > "
                f"{OUT}/complexity-js.sarif && test -f {OUT}/coverage-js.info && python3 .factonio/crap_check.py "
                f"--complexity {OUT}/complexity-js.sarif --lcov {OUT}/coverage-js.info --out {OUT}/code-health-js.json"),
}
ARCHITECTURE_JS = {
    "name": "architecture-js", "kind": "architecture", "optional": True,
    "command": (f"mkdir -p {OUT} && npx --no-install depcruise --config .factonio/dependency-cruiser.cjs --ignore-known "
                f".factonio/dependency-cruiser-known-violations.json --output-type json src > {OUT}/depcruise.json && "
                f"python3 .factonio/depcruise_to_sarif.py {OUT}/depcruise.json {OUT}/architecture-js.sarif && "
                "python3 .factonio/baseline_ratchet.py .factonio/dependency-cruiser-known-violations.json"),
}
DECLARED = [CODE_HEALTH_JS, ARCHITECTURE_JS]
# Referenced by the two declared hooks; `oxlintrc.json` belongs to the undeclared `lint-js` hook.
REFERENCED = sorted(f".factonio/{n}" for n in (
    "baseline_ratchet.py", "crap_check.py", "depcruise_to_sarif.py", "dependency-cruiser-known-violations.json",
    "dependency-cruiser.cjs", "oxlint-complexity.json"))
JS_REPO = {"package.json": json.dumps({"name": "web"}) + "\n", "src/index.ts": "export const x = 1;\n"}
PY_REPO = {"pyproject.toml": "[project]\nname = \"svc\"\n", "pkg/__init__.py": "", "pkg/a.py": "from . import b\n",
           "pkg/b.py": "from . import a\n"}
ARCHITECTURE_PY = {"name": "architecture", "kind": "architecture",
                   "command": (f"mkdir -p {OUT} && python3 .factonio/architecture_check.py --sarif "
                               f"{OUT}/architecture-python.sarif")}


def _repo(root: Path, files: dict[str, str], name: str = "web") -> Path:
    repo = root / name
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel, text in files.items():
        _write(repo, rel, text)
    _commit_all(repo, "initial")
    return repo


def _init_tool(**args: Any) -> dict[str, Any]:
    """`factonio_bootstrap_verify(action="init", ...)` through the registered agent tool."""
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _FakeCtx()
    register_tools(ctx)
    return json.loads(ctx.tools["factonio_bootstrap_verify"]["handler"]({"action": "init", **args}))


def _cli_init(repo: Path, *flags: str) -> tuple[int, dict[str, Any]]:
    code, out, _ = harness_cli()("harness", "init", str(repo), *flags, "--json")
    return code, json.loads(out)


def _template(rel: str) -> bytes:
    return (TEMPLATES / rel.removeprefix(".factonio/")).read_bytes()


class TestDeclaredHooksScaffoldStarters(unittest.TestCase):
    def test_explicit_hooks_dry_run_then_write_exactly_the_referenced_starters(self):
        with isolated_hermes_home() as home:
            repo = _repo(home, JS_REPO)
            dry = _init_tool(repo=str(repo), hooks=DECLARED, dry_run=True)
            self.assertTrue(dry["ok"], dry.get("error"))
            self.assertEqual(dry["scaffolded_files"], REFERENCED)
            self.assertFalse((repo / ".factonio").exists(), "dry_run must write nothing")

            res = _init_tool(repo=str(repo), hooks=DECLARED)
            self.assertTrue(res["ok"] and res["written"], res.get("error"))
            self.assertEqual(res["scaffolded_files"], REFERENCED)
            for rel in REFERENCED:
                self.assertEqual((repo / rel).read_bytes(), _template(rel), rel)
            self.assertFalse((repo / ".factonio" / "oxlintrc.json").exists(), "undeclared starter was written")

    def test_explicit_hooks_never_clobber_an_existing_starter_without_force(self):
        with isolated_hermes_home() as home:
            repo = _repo(home, {**JS_REPO, ".factonio/crap_check.py": "mine\n"})
            res = _init_tool(repo=str(repo), hooks=DECLARED)
            self.assertEqual((res["ok"], res["refused"]), (False, True), res.get("scaffolded_files"))
            self.assertIn(str(repo / ".factonio" / "crap_check.py"), res["existing"])
            self.assertEqual((repo / ".factonio" / "crap_check.py").read_text(encoding="utf-8"), "mine\n")
            self.assertFalse((repo / ".factonio" / "harness.json").exists())

            forced = _init_tool(repo=str(repo), hooks=DECLARED, force=True)
            self.assertTrue(forced["ok"] and forced["written"], forced.get("error"))
            self.assertEqual((repo / ".factonio" / "crap_check.py").read_bytes(), _template(".factonio/crap_check.py"))

    def test_preserved_hooks_with_force_restore_only_missing_starters(self):
        with isolated_hermes_home() as home:
            repo = _repo(home, JS_REPO)
            self.assertTrue(_init_tool(repo=str(repo), hooks=DECLARED)["written"])
            missing = [".factonio/baseline_ratchet.py", ".factonio/crap_check.py"]
            for rel in missing:
                (repo / rel).unlink(missing_ok=True)
            _write(repo, ".factonio/dependency-cruiser.cjs", "// owner rules\n")

            code, dry = _cli_init(repo, "--force", "--dry-run")
            self.assertEqual(code, 0, dry)
            self.assertTrue(dry["preserved_hooks"])
            self.assertEqual(dry["scaffolded_files"], missing)
            self.assertFalse(any((repo / rel).exists() for rel in missing), "dry_run must write nothing")

            code, res = _cli_init(repo, "--force")
            self.assertEqual(code, 0, res)
            self.assertEqual(res["scaffolded_files"], missing)
            for rel in missing:
                self.assertEqual((repo / rel).read_bytes(), _template(rel), rel)
            self.assertEqual((repo / ".factonio" / "dependency-cruiser.cjs").read_text(encoding="utf-8"),
                             "// owner rules\n", "a preserved hook's existing support file was clobbered")

    def test_python_architecture_hook_plans_checker_and_baseline(self):
        with isolated_hermes_home() as home:
            repo = _repo(home, PY_REPO, name="svc")
            dry = _init_tool(repo=str(repo), hooks=[ARCHITECTURE_PY], dry_run=True)
            self.assertTrue(dry["ok"], dry.get("error"))
            self.assertEqual(dry["scaffolded_files"],
                             [".factonio/architecture_baseline.json", ".factonio/architecture_check.py"])

    def test_dangling_factonio_reference_fails_closed(self):
        dangling = [{"name": "custom-gate", "kind": "custom", "command": "python3 .factonio/custom_gate.py --strict"}]
        with isolated_hermes_home() as home:
            repo = _repo(home, JS_REPO)
            for dry_run in (True, False):
                res = _init_tool(repo=str(repo), hooks=dangling, dry_run=dry_run)
                self.assertFalse(res["ok"], f"dry_run={dry_run}: dangling hook accepted")
                self.assertIn(".factonio/custom_gate.py", res["error"])
                self.assertFalse((repo / ".factonio").exists(), "a refused init wrote files")

            _write(repo, ".factonio/custom_gate.py", "print('ok')\n")
            res = _init_tool(repo=str(repo), hooks=dangling)
            self.assertTrue(res["ok"] and res["written"], res.get("error"))
            self.assertEqual(res["scaffolded_files"], [])
            (repo / ".factonio" / "custom_gate.py").unlink()
            before = (repo / ".factonio" / "harness.json").read_bytes()
            code, res = _cli_init(repo, "--force")
            self.assertEqual(code, 1, res.get("error"))
            self.assertIn(".factonio/custom_gate.py", res["error"])
            self.assertEqual((repo / ".factonio" / "harness.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
