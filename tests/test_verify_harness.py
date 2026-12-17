"""Clean-room tests for the repo-local verification harness core and its wiring.

Detection, bootstrap, discover/check/hooks, the read-only drift audit, CLI/tool/blueprint surfaces, Black-Box and
Implementation contract injection, the `harness/` facade, and a fast dogfood check of this repository's committed
harness. Gate loosening, schema migration, `formal_spec` drift, read-only probes, proofs, `visual_diff` and frozen baselines
live in `tests/test_harness_gates_and_baselines.py`; shared fixtures live in `tests/_harness_fixtures.py`.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import importlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import (
    HAND_VERIFY_MD,
    TemplateRepoTestCase,
    _commit_all,
    _copy_tracked_checkout,
    _FakeCtx,
    _formal,
    _git,
    _index_fingerprint,
    _make_repo,
    _write,
    approval_stubbed,
    harness_cli,
)

# Re-exported: sibling suites import these fixtures (and `TestSurfaces`) from this module.
__all__ = ["_FakeCtx", "_commit_all", "_copy_tracked_checkout", "_formal", "_git", "_index_fingerprint", "_make_repo",
           "_write", "harness_cli"]

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


# AI Verification-focused suite: the Mechanical Verification gate is stubbed to `skipped` (covered in tests/test_mechanical_verify_gate.py).
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub

setUpModule, tearDownModule = approval_stubbed(start_legacy_gate_stub), stop_legacy_gate_stub


class TestDetectRepoProfile(unittest.TestCase):
    def test_python_routes_cli_and_workflow(self):
        from factonio.harness import detect_repo_profile

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            profile = detect_repo_profile(repo)
            self.assertIn("python", profile["stack"])
            self.assertIn("github-actions", profile["stack"])
            self.assertIn("pyproject.toml", profile["manifests"])
            self.assertEqual(profile["routes"], ["GET /items", "POST /items/{item_id}"])
            self.assertEqual(profile["route_sources"]["GET /items"], "api/server.py")
            self.assertEqual(profile["cli_commands"], ["serve", "svc", "sync"])
            self.assertEqual(profile["workflows"], [".github/workflows/ci.yml"])
            self.assertIn("python3 -m unittest discover -s tests -q", profile["commands"]["test"])

    def test_ci_drive_uses_verification_allowlist(self):
        from factonio.harness import _is_ci_verification_command, _phases_for, detect_repo_profile

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            _write(
                repo,
                ".github/workflows/ci.yml",
                "jobs:\n"
                "  t:\n"
                "    steps:\n"
                "      - run: git status\n"
                "      - run: export FOO=1\n"
                "      - run: uv sync --frozen\n"
                "      - run: pip install -e .\n"
                "      - run: python -m pip install ruff\n"
                "      - run: npm ci\n"
                "      - run: apt-get update\n"
                "      - run: dnf install -y ffmpeg\n"
                "      - run: python3 -W error -m compileall -q .\n"
                "      - run: uvx ruff check --select E9,F .\n"
                "      - run: node --check desktop/plugin.js\n"
                "      - run: python3 tools/check_repo_integrity.py\n"
                "      - run: npm run test:ci\n",
            )
            profile = detect_repo_profile(repo)
            drive = _phases_for(profile)["drive"]
            for expected in (
                "python3 -W error -m compileall -q .",
                "uvx ruff check --select E9,F .",
                "node --check desktop/plugin.js",
                "python3 tools/check_repo_integrity.py",
                "npm run test:ci",
            ):
                self.assertIn(expected, drive)
            for excluded in (
                "git status",
                "export FOO=1",
                "uv sync --frozen",
                "pip install -e .",
                "python -m pip install ruff",
                "npm ci",
                "apt-get update",
                "dnf install -y ffmpeg",
            ):
                self.assertNotIn(excluded, drive)
                self.assertFalse(_is_ci_verification_command(excluded))
            self.assertFalse(_is_ci_verification_command("uv run pip install requests"))
            self.assertTrue(_is_ci_verification_command("cargo test --workspace"))
            self.assertTrue(_is_ci_verification_command("go test ./..."))

    def test_node_rust_go_make_flask_express_detection(self):
        from factonio.harness import detect_repo_profile

        with isolated_hermes_home(stores=True) as home:
            repo = home / "poly"
            _write(repo, "package.json", json.dumps({
                "name": "@acme/tool", "bin": {"acme": "bin/acme.js"},
                "scripts": {"build": "tsc", "test": "jest", "start": "node server.js"},
            }))
            _write(repo, "server.js", "app.get('/health', h)\nrouter.delete(\"/users/:id\", h)\n")
            _write(repo, "Cargo.toml", '[package]\nname = "rtool"\n\n[[bin]]\nname = "rbin"\n')
            _write(repo, "go.mod", "module example.com/x\n")
            _write(repo, "main.go", 'http.HandleFunc("/ping", ping)\nmux.HandleFunc("POST /jobs", jobs)\n')
            _write(repo, "Makefile", "build:\n\tgo build\ntest:\n\tgo test\n")
            _write(repo, "web/app.py", "@app.route('/login', methods=['GET', 'POST'])\ndef login():\n    pass\n")
            _write(repo, "node_modules/dep/index.js", "app.get('/ignored', h)\n")
            profile = detect_repo_profile(repo)  # not a git repo: bounded walk fallback
            for lang in ("node", "rust", "go", "make"):
                self.assertIn(lang, profile["stack"])
            self.assertEqual(
                profile["routes"],
                ["ANY /ping", "DELETE /users/:id", "GET /health", "GET /login", "POST /jobs", "POST /login"],
            )
            self.assertEqual(profile["cli_commands"], ["acme", "rbin"])
            self.assertIn("npm run build", profile["commands"]["build"])
            self.assertIn("make test", profile["commands"]["test"])
            self.assertIn("cargo test", profile["commands"]["test"])

    def test_node_package_manager_setup_and_scripts(self):
        from factonio.harness import detect_repo_profile

        scripts = {"build": "tsc", "test": "vitest", "lint": "eslint .", "start": "node s.js", "dev": "vite"}
        cases = [
            ({"pnpm-lock.yaml": "", "yarn.lock": "", "package-lock.json": "{}"}, {},
             "pnpm install --frozen-lockfile", ["pnpm run build"], ["pnpm test"], ["pnpm run lint"],
             ["pnpm run start", "pnpm run dev"]),
            ({"yarn.lock": "", "bun.lockb": ""}, {}, "yarn install --frozen-lockfile", ["yarn build"], ["yarn test"],
             ["yarn lint"], ["yarn start", "yarn dev"]),
            ({"bun.lock": "", "package-lock.json": "{}"}, {}, "bun install --frozen-lockfile", ["bun run build"],
             ["bun test"], ["bun run lint"], ["bun run start", "bun run dev"]),
            ({"package-lock.json": "{}"}, {"packageManager": "pnpm@9"}, "npm ci", ["npm run build"], ["npm test"],
             ["npm run lint"], ["npm start", "npm run dev"]),
            ({}, {"packageManager": "yarn@4.1.0+sha256.abc"}, "yarn install", ["yarn build"], ["yarn test"],
             ["yarn lint"], ["yarn start", "yarn dev"]),
            ({}, {"packageManager": "bun@1.1"}, "bun install", ["bun run build"], ["bun test"], ["bun run lint"],
             ["bun run start", "bun run dev"]),
            ({}, {"packageManager": "deno@2"}, "npm install", ["npm run build"], ["npm test"], ["npm run lint"],
             ["npm start", "npm run dev"]),
            ({}, {"packageManager": 3}, "npm install", ["npm run build"], ["npm test"], ["npm run lint"],
             ["npm start", "npm run dev"]),
        ]
        with isolated_hermes_home(stores=True) as home:
            for i, (lockfiles, extra, setup, build, test, lint, start) in enumerate(cases):
                with self.subTest(case=i):
                    repo = home / f"node{i}"
                    _write(repo, "package.json", json.dumps({"name": "n", "scripts": scripts, **extra}))
                    for name, text in lockfiles.items():
                        _write(repo, name, text)
                    commands = detect_repo_profile(repo)["commands"]
                    self.assertEqual(commands, {"setup": [setup], "build": build, "test": test, "lint": lint,
                                                "start": start})

    def test_python_setup_from_lockfiles_and_pipfile(self):
        from factonio.harness import detect_repo_profile

        cases = [
            ({"pyproject.toml": "[project]\nname='p'\n", "uv.lock": "", "poetry.lock": ""}, "uv sync"),
            ({"pyproject.toml": "[project]\nname='p'\n", "poetry.lock": "", "Pipfile": ""}, "poetry install"),
            ({"pyproject.toml": "[project]\nname='p'\n", "Pipfile.lock": "{}"}, "pipenv install"),
            ({"pyproject.toml": "[project]\nname='p'\n"}, "python3 -m pip install -e ."),
        ]
        with isolated_hermes_home(stores=True) as home:
            for i, (files, setup) in enumerate(cases):
                with self.subTest(setup=setup):
                    repo = home / f"py{i}"
                    for name, text in files.items():
                        _write(repo, name, text)
                    self.assertEqual(detect_repo_profile(repo)["commands"]["setup"], [setup])
            pip = home / "pipenv-only"
            _write(pip, "Pipfile", "[packages]\n")
            _write(pip, "app/main.py", "x = 1\n")
            profile = detect_repo_profile(pip)
            self.assertIn("python", profile["stack"])
            self.assertEqual(profile["manifests"], ["Pipfile"])
            self.assertEqual(profile["commands"]["setup"], ["pipenv install"])
            self.assertEqual(profile["stack_profiles"], ["python"])

    def test_ci_setup_commands_never_drive(self):
        from factonio.harness import _is_ci_verification_command

        for cmd in ("pnpm install --frozen-lockfile", "yarn install", "bun install", "poetry install --no-root",
                    "pipenv install --dev", "npm ci", "npm install", "uv sync", "pip install -e .",
                    "uv run pnpm install", "npx yarn install"):
            with self.subTest(cmd=cmd):
                self.assertFalse(_is_ci_verification_command(cmd))
        for cmd in ("pnpm test", "yarn test", "bun test", "pnpm run lint", "uv run poetry check"):
            with self.subTest(cmd=cmd):
                self.assertTrue(_is_ci_verification_command(cmd))

    def test_monorepo_workspaces_manifests_and_feature_map(self):
        from factonio.harness import detect_repo_profile
        from factonio.harness.detect import build_feature_map

        with isolated_hermes_home(stores=True) as home:
            repo = home / "mono"
            repo.mkdir()
            _git(repo, "init", "-q")
            _write(repo, "package.json", json.dumps({"name": "root", "private": True,
                                                     "workspaces": {"packages": ["libs/*", "!libs/skip"]}}))
            _write(repo, "pnpm-workspace.yaml", "packages:\n  - 'packages/*'\n  - apps/**\n  - '!apps/old'\n"
                                                "  - ../outside\ncatalog:\n  react: ^18\n")
            _write(repo, "pnpm-lock.yaml", "")
            for pkg in ("packages/ui", "packages/api", "apps/web", "apps/old", "libs/core", "libs/skip"):
                _write(repo, f"{pkg}/package.json", json.dumps({"name": pkg}))
                _write(repo, f"{pkg}/src/index.ts", "export const x = 1\n")
            _write(repo, "packages/notapkg/src/index.ts", "export {}\n")
            _write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/*", "/etc"]\nexclude = ["crates/gone"]\n')
            for crate in ("crates/core", "crates/gone"):
                _write(repo, f"{crate}/Cargo.toml", f'[package]\nname = "{crate.split("/")[-1]}"\n')
                _write(repo, f"{crate}/src/lib.rs", "pub fn f() {}\n")
            _write(repo, "go.work", "go 1.22\n\nuse (\n\t./services/svc // main\n\t../escape\n)\nuse ./services/none\n")
            _write(repo, "services/svc/go.mod", "module example.com/svc\n")
            _write(repo, "services/svc/main.go", "package main\n")
            _write(repo, "scripts/build.py", "print(1)\n")
            _commit_all(repo, "mono")
            before = _git(repo, "status", "--porcelain")
            profile = detect_repo_profile(repo)
            self.assertEqual(profile, detect_repo_profile(repo))
            self.assertEqual(before, _git(repo, "status", "--porcelain"))
            self.assertEqual(profile["workspaces"], ["apps/web", "crates/core", "libs/core", "packages/api",
                                                     "packages/ui", "services/svc"])
            self.assertEqual(profile["manifests"], [
                "pnpm-workspace.yaml", "package.json", "Cargo.toml", "go.work", "apps/web/package.json",
                "packages/api/package.json", "packages/ui/package.json", "libs/core/package.json",
                "crates/core/Cargo.toml", "services/svc/go.mod"])
            for lang in ("node", "rust", "go"):
                self.assertIn(lang, profile["stack"])
            self.assertEqual(profile["commands"]["setup"], ["pnpm install --frozen-lockfile"])
            self.assertIn("go test ./...", profile["commands"]["test"])
            self.assertIn("go.work", profile["entrypoints"])
            self.assertEqual((set(profile["stack_profiles"]), profile["secondary_stacks"]), ({"js_ts", "go", "rust"}, ["python"]))
            features = {f["id"]: f["paths"] for f in build_feature_map(profile)}
            self.assertEqual(features, {
                "apps": ["apps/**"], "apps-web": ["apps/web/**"], "crates": ["crates/**"],
                "crates-core": ["crates/core/**"], "libs": ["libs/**"], "libs-core": ["libs/core/**"],
                "packages": ["packages/**"], "packages-api": ["packages/api/**"], "packages-ui": ["packages/ui/**"],
                "scripts": ["scripts/**"], "services-svc": ["services/svc/**"]})

    def test_feature_map_keeps_manifest_only_workspaces_and_rejects_non_string_yaml(self):
        from factonio.harness import detect_repo_profile
        from factonio.harness.detect import build_feature_map

        with isolated_hermes_home(stores=True) as home:
            repo = home / "data-mono"
            _write(repo, "pnpm-workspace.yaml",
                   "packages:\n  - 'packages/*'\n  - 123\n  - true\n  - null\n  - \"apps/a,b\"\n"
                   "  - \"packages/skip\" garbage\n")
            for pkg in ("packages/web", "packages/data", "packages/skip", "apps/a,b", "123", "true", "null"):
                _write(repo, f"{pkg}/package.json", json.dumps({"name": pkg.replace("/", "-")}))
            _write(repo, "packages/web/main.ts", "export const x = 1\n")
            _write(repo, "packages/data/fixtures.json", "{}\n")
            profile = detect_repo_profile(repo)
            self.assertEqual(profile["workspaces"], ["apps/a,b", "packages/data", "packages/skip", "packages/web"])
            features = {f["id"]: f for f in build_feature_map(profile)}
            self.assertEqual({fid: f["paths"] for fid, f in features.items()}, {
                "apps-a-b": ["apps/a,b/**"], "packages-data": ["packages/data/**"],
                "packages-skip": ["packages/skip/**"], "packages-web": ["packages/web/**"]})
            self.assertEqual(features["packages-data"]["surface"], "Module")
            self.assertEqual(build_feature_map(profile), build_feature_map(profile))

    def test_workspace_discovery_without_root_package_json_or_go_mod(self):
        from factonio.harness import detect_repo_profile

        with isolated_hermes_home(stores=True) as home:
            repo = home / "bare"
            _write(repo, "pnpm-workspace.yaml", "packages: ['pkgs/*']\n")
            _write(repo, "pkgs/a/package.json", "{}")
            _write(repo, "go.work", "use (\n  ./mod\n")
            _write(repo, "mod/go.mod", "module m\n")
            profile = detect_repo_profile(repo)
            self.assertEqual(profile["workspaces"], ["pkgs/a"])
            self.assertEqual(profile["manifests"], ["pnpm-workspace.yaml", "go.work", "pkgs/a/package.json"])
            self.assertEqual(profile["commands"]["setup"], [])
            self.assertEqual(profile["commands"]["build"], ["go build ./..."])
            self.assertEqual(profile["commands"]["test"], ["go test ./..."])
            self.assertEqual(profile["stack"][:2], ["node", "go"])

    def test_scaffolded_js_property_hook_uses_detected_manager(self):
        from factonio import harness

        with isolated_hermes_home(stores=True) as home:
            repo = home / "pnpm-app"
            repo.mkdir()
            _git(repo, "init", "-q")
            _write(repo, "package.json", json.dumps({"name": "a", "scripts": {"test": "vitest"},
                                                     "devDependencies": {"fast-check": "3"}}))
            _write(repo, "pnpm-lock.yaml", "")
            _write(repo, "src/index.ts", "export {}\n")
            _commit_all(repo, "init")
            res = harness.bootstrap_verify_harness(str(repo), dry_run=True)
            hooks = {h["name"]: h for h in res["manifest"]["hooks"]}
            self.assertEqual(hooks["property-tests-js"]["command"], "pnpm test")
            self.assertTrue(hooks["property-tests-js"]["optional"])

    def test_git_probes_use_no_optional_locks(self):
        from factonio import harness

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            harness.bootstrap_verify_harness(str(repo))
            calls: list[list[str]] = []
            real_run = subprocess.run

            def spy(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "git":
                    calls.append(list(cmd))
                return real_run(cmd, *a, **kw)

            with mock.patch.object(harness.subprocess, "run", side_effect=spy):
                harness.detect_repo_profile(repo)
                harness.audit_harness(str(repo))
                harness.check_harness(str(repo))
            self.assertTrue(calls)
            for cmd in calls:
                self.assertEqual(cmd[1], "--no-optional-locks", cmd)


class TestBootstrap(unittest.TestCase):
    def test_init_refuse_force_dry_run_and_trail(self):
        from factonio import harness
        from factonio.trail import query_decisions

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            head = _git(repo, "rev-parse", "HEAD")
            hooks = [
                {"name": "integrity", "kind": "static_check", "command": "true"},
                {"name": "screens", "kind": "visual_diff", "command": "false", "optional": True},
            ]

            dry = harness.bootstrap_verify_harness(str(repo), dry_run=True, hooks=hooks)
            self.assertTrue(dry["ok"])
            self.assertFalse(dry["written"])
            self.assertFalse((repo / ".factonio").exists())
            self.assertIn("## Launch", dry["verify_md_content"])

            res = harness.bootstrap_verify_harness(str(repo), hooks=hooks, workstream="t-h", card_id="t_card")
            self.assertTrue(res["written"])
            md = (repo / ".factonio" / "verify.md").read_text(encoding="utf-8")
            for section in ("Launch", "Doctor", "Drive", "Evidence", "Cleanup", "Feature Map", "Hooks"):
                self.assertIn(f"\n## {section}\n", md)
            self.assertLess(md.index("## Launch"), md.index("## Doctor"))
            self.assertLess(md.index("## Evidence"), md.index("## Cleanup"))
            self.assertIn("**integrity** (`static_check`, required): `true`", md)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 4)
            self.assertEqual(manifest["base_commit"], head)
            self.assertEqual(set(manifest["phases"]), {"launch", "doctor", "drive", "evidence", "cleanup"})
            self.assertEqual(manifest["discovered_surfaces"]["routes"], ["GET /items", "POST /items/{item_id}"])
            ids = {f["id"]: f for f in manifest["feature_map"]}
            self.assertEqual(ids["api"]["paths"], ["api/**"])
            self.assertEqual(ids["api"]["surface"], "HTTP API")
            self.assertEqual(ids["svc"]["surface"], "CLI")
            self.assertEqual([h["name"] for h in manifest["hooks"]], ["integrity", "screens"])

            rows = query_decisions(phase="harness")
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                (rows[0]["decision"], rows[0]["result"], rows[0]["workstream"], rows[0]["card_id"]),
                ("bootstrap_verify", "written", "t-h", "t_card"),
            )

            (repo / ".factonio" / "verify.md").write_text("# custom\n", encoding="utf-8")
            refused = harness.bootstrap_verify_harness(str(repo))
            self.assertFalse(refused["ok"])
            self.assertTrue(refused["refused"])
            self.assertEqual((repo / ".factonio" / "verify.md").read_text(encoding="utf-8"), "# custom\n")
            self.assertEqual(len(query_decisions(phase="harness")), 1)

            forced = harness.bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(forced["written"] and forced["overwritten"] and forced["preserved_hooks"])
            self.assertIn("## Doctor", (repo / ".factonio" / "verify.md").read_text(encoding="utf-8"))
            again = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            self.assertEqual([h["name"] for h in again["hooks"]], ["integrity", "screens"])
            self.assertEqual(query_decisions(phase="harness")[0]["result"], "overwritten")
            self.assertEqual(list((repo / ".factonio").glob("*.tmp")), [])

    def test_invalid_hooks_and_unknown_repo_raise(self):
        from factonio import harness

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            for bad in (
                [{"name": "x", "kind": "nope", "command": "true"}],
                [{"name": "", "kind": "custom", "command": "true"}],
                [{"name": "x", "kind": "custom", "command": ""}],
                [{"name": "x", "kind": "custom", "command": "a"}, {"name": "x", "kind": "custom", "command": "b"}],
                [{"name": "x", "kind": "custom", "command": "true", "optional": "yes"}],
                "not-a-list",
            ):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    harness.bootstrap_verify_harness(str(repo), hooks=bad)  # type: ignore[arg-type]  # deliberately invalid shapes
            self.assertFalse((repo / ".factonio").exists())
            with self.assertRaises(ValueError):
                harness.bootstrap_verify_harness(str(home / "missing-repo"))

    def test_registered_repo_slug_resolves_to_checkout(self):
        from factonio import harness
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False)
            res = harness.bootstrap_verify_harness("acme/svc")
            self.assertTrue(res["written"])
            self.assertEqual(res["repo"], "acme/svc")
            self.assertEqual(harness.show_harness("acme-svc")["manifest"]["repo"], "acme/svc")


class TestDiscoverCheckHooks(unittest.TestCase):
    HAND_MD = HAND_VERIFY_MD

    def test_verify_md_only_harness_is_supported(self):
        from factonio.harness import check_harness, discover_harness, show_harness

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            _write(repo, ".factonio/verify.md", self.HAND_MD)
            info = discover_harness(repo)
            self.assertTrue(info["present"])
            self.assertEqual(info["mode"], "verify_md_only")
            self.assertIsNone(info["harness_json"])
            self.assertEqual(info["missing_sections"], [])
            self.assertEqual([(h["name"], h["kind"], h["optional"]) for h in info["hooks"]],
                             [("lint", "static_check", False), ("pixels", "visual_diff", True)])
            self.assertEqual(info["phases"]["doctor"], ["true"])

            chk = check_harness(str(repo), run_doctor=True, run_hooks=True)
            self.assertTrue(chk["ok"], chk["errors"])
            self.assertTrue(any("harness.json" in w for w in chk["warnings"]))
            self.assertTrue(any("pixels" in w for w in chk["warnings"]))
            self.assertTrue(chk["doctor"]["ok"])
            self.assertEqual(show_harness(str(repo))["verify_md_content"], self.HAND_MD)

    def test_check_reports_missing_sections_schema_and_dead_globs(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            missing = check_harness(str(repo))
            self.assertFalse(missing["ok"])
            self.assertFalse(missing["present"])

            bootstrap_verify_harness(str(repo))
            self.assertTrue(check_harness(str(repo))["ok"])

            md_path = repo / ".factonio" / "verify.md"
            md_path.write_text(md_path.read_text(encoding="utf-8").replace("## Cleanup", "## Teardown"), encoding="utf-8")
            hj = repo / ".factonio" / "harness.json"
            manifest = json.loads(hj.read_text(encoding="utf-8"))
            manifest["schema_version"] = 5
            manifest["feature_map"].append({"id": "ghost", "paths": ["ghost/**"]})
            hj.write_text(json.dumps(manifest), encoding="utf-8")
            chk = check_harness(str(repo))
            self.assertFalse(chk["ok"])
            self.assertEqual(chk["missing_sections"], ["Cleanup"])
            self.assertTrue(any("schema_version" in e for e in chk["errors"]))
            self.assertEqual(chk["dead_globs"], [{"feature": "ghost", "glob": "ghost/**"}])

            hj.write_text("{not json", encoding="utf-8")
            self.assertTrue(any("not valid JSON" in e for e in check_harness(str(repo))["errors"]))

    def test_doctor_and_hook_failures(self):
        from factonio.harness import bootstrap_verify_harness, check_harness, run_harness_hooks

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[
                {"name": "ok", "kind": "static_check", "command": "echo fine"},
                {"name": "soft", "kind": "visual_diff", "command": "exit 3", "optional": True},
                {"name": "hard", "kind": "custom", "command": ["sh", "-c", "echo boom >&2; exit 2"]},
            ])
            res = run_harness_hooks(repo)
            self.assertFalse(res["ok"])
            self.assertEqual(res["failed_required"], ["hard"])
            by_name = {r["name"]: r for r in res["results"]}
            self.assertEqual((by_name["ok"]["exit_code"], by_name["ok"]["stdout"].strip()), (0, "fine"))
            self.assertEqual(by_name["soft"]["exit_code"], 3)
            self.assertIn("boom", by_name["hard"]["stderr"])
            self.assertEqual(len(res["warnings"]), 1)

            only_visual = run_harness_hooks(repo, kinds=["visual_diff"])
            self.assertTrue(only_visual["ok"])
            self.assertEqual(only_visual["ran"], 1)
            with self.assertRaises(ValueError):
                run_harness_hooks(repo, kinds=["bogus"])

            slow = run_harness_hooks(repo, hooks=[{"name": "slow", "kind": "custom", "command": "sleep 5"}], timeout=1)
            self.assertFalse(slow["ok"])
            self.assertTrue(slow["results"][0]["timed_out"])
            optional_slow = run_harness_hooks(
                repo, hooks=[{"name": "slow", "kind": "custom", "command": "sleep 5", "optional": True, "timeout": 1}]
            )
            self.assertTrue(optional_slow["ok"])

            chk = check_harness(str(repo), run_hooks=True)
            self.assertFalse(chk["ok"])
            self.assertTrue(any("'hard'" in e for e in chk["errors"]))

            hj = repo / ".factonio" / "harness.json"
            manifest = json.loads(hj.read_text(encoding="utf-8"))
            manifest["hooks"] = []
            manifest["phases"]["doctor"] = ["true", "exit 7"]
            hj.write_text(json.dumps(manifest), encoding="utf-8")
            doc = check_harness(str(repo), run_doctor=True)
            self.assertFalse(doc["ok"])
            self.assertEqual([r["exit_code"] for r in doc["doctor"]["results"]], [0, 7])


class TestAudit(TemplateRepoTestCase):
    def test_missing_and_clean(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness

        with isolated_hermes_home(stores=True) as home:
            repo = self.template.clone(home)
            missing = audit_harness(str(repo))
            self.assertEqual((missing["severity"], missing["drifted"]), ("missing", True))
            self.assertTrue(missing["recommendations"])

            bootstrap_verify_harness(str(repo))
            _commit_all(repo, "add harness")
            clean = audit_harness(str(repo))
            self.assertEqual((clean["severity"], clean["drifted"]), ("clean", False), clean)
            self.assertEqual(clean["base_source"], "harness.json base_commit")

    def test_drift_detection_is_read_only(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness

        with isolated_hermes_home(stores=True) as home:
            repo = self.template.clone(home)
            bootstrap_verify_harness(str(repo))
            _commit_all(repo, "add harness")

            _write(repo, "api/server.py", (
                "from fastapi import APIRouter\nrouter = APIRouter()\n\n"
                "@router.get(\"/items\")\ndef items():\n    return []\n\n"
                "@router.delete(\"/items/{item_id}\")\ndef drop(item_id):\n    return {}\n"
            ))
            _write(repo, "svc/cli.py", (
                "import argparse\n\ndef main():\n    sub = argparse.ArgumentParser().add_subparsers()\n"
                "    sub.add_parser('serve')\n    sub.add_parser('export')\n"
            ))
            _write(repo, "worker/jobs.py", "def run():\n    pass\n")
            _commit_all(repo, "drift")
            _write(repo, "loose.py", "x = 1\n")  # uncommitted, untracked root file

            before_status = _git(repo, "status", "--porcelain")  # refreshes the index before fingerprinting
            before_head = _git(repo, "rev-parse", "HEAD")
            before_index = _index_fingerprint(repo)
            res = audit_harness(str(repo))
            self.assertEqual(_index_fingerprint(repo), before_index)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), before_head)
            self.assertEqual(_git(repo, "status", "--porcelain"), before_status)

            self.assertTrue(res["drifted"])
            self.assertEqual(res["severity"], "stale")
            self.assertEqual(res["uncovered_changed_files"], ["loose.py", "worker/jobs.py"])
            self.assertEqual(sorted(res["stale_features"]), ["api", "svc"])
            self.assertEqual(res["new_routes"], ["DELETE /items/{item_id}"])
            self.assertEqual(res["removed_routes"], ["POST /items/{item_id}"])
            self.assertEqual(res["new_cli_commands"], ["export"])
            self.assertEqual(res["removed_cli_commands"], ["sync"])
            self.assertEqual(res["orphaned_globs"], [])
            self.assertTrue(res["recommendations"])
            self.assertNotIn(".factonio/harness.json", res["changed_files"])

    def test_orphaned_globs_and_explicit_base(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness

        with isolated_hermes_home(stores=True) as home:
            repo = self.template.clone(home)
            first = _git(repo, "rev-parse", "HEAD")
            bootstrap_verify_harness(str(repo))
            _commit_all(repo, "add harness")
            _git(repo, "rm", "-q", "-r", "api")
            _commit_all(repo, "drop api")
            res = audit_harness(str(repo))
            self.assertEqual(res["orphaned_globs"], ["api/**"])
            self.assertEqual(res["removed_routes"], ["GET /items", "POST /items/{item_id}"])
            self.assertIn("api", res["stale_features"])

            head = _git(repo, "rev-parse", "HEAD")
            at_head = audit_harness(str(repo), base_ref=head)
            self.assertEqual(at_head["changed_files"], [])
            self.assertEqual(at_head["base_source"], "base_ref")
            self.assertEqual(audit_harness(str(repo), base_ref=first)["base_commit"], first)
            for bad in ("--output=x", "no-such-ref"):
                with self.assertRaises(ValueError):
                    audit_harness(str(repo), base_ref=bad)

    def test_covered_feature_edit_is_advisory_not_drifted(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness

        with isolated_hermes_home(stores=True) as home:
            repo = self.template.clone(home)
            bootstrap_verify_harness(str(repo))
            _commit_all(repo, "add harness")
            _write(repo, "svc/logic.py", "def compute(x):\n    return x + 1\n")
            _commit_all(repo, "edit covered file")

            res = audit_harness(str(repo))
            self.assertEqual(res["stale_features"], ["svc"])
            self.assertFalse(res["drifted"])
            self.assertEqual(res["severity"], "clean")
            self.assertEqual(res["drift_classification"]["classification"], "clean")


class TestSurfaces(unittest.TestCase):
    def _cli(self):
        # Kept as a method: sibling suites call `TestSurfaces()._cli()`.
        return harness_cli()

    def test_cli_subcommands(self):
        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            run = self._cli()

            code, out, _ = run("harness", "init", str(repo), "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn("Would write", out)
            self.assertFalse((repo / ".factonio").exists())

            code, out, _ = run("harness", "init", str(repo), "--json")
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["written"])
            code, out, _ = run("harness", "init", str(repo))
            self.assertEqual(code, 1)
            self.assertIn("Refused", out)
            code, _, _ = run("harness", "init", str(repo), "--force")
            self.assertEqual(code, 0)

            code, out, _ = run("harness", "check", str(repo), "--run-doctor", "--json")
            self.assertEqual(code, 0, out)
            self.assertTrue(json.loads(out)["doctor"]["ok"])
            code, out, _ = run("harness", "show", str(repo))
            self.assertEqual(code, 0)
            self.assertIn("## Feature Map", out)

            _commit_all(repo, "harness")
            code, out, _ = run("harness", "audit", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["severity"]), (0, "clean"))
            _write(repo, "newmod/x.py", "y = 2\n")
            code, out, _ = run("harness", "audit", str(repo))
            self.assertEqual(code, 1)
            self.assertIn("STALE", out)
            self.assertIn("newmod/x.py", out)
            code, out, _ = run("harness", "audit", str(repo), "--base", "nope", "--json")
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])

    def test_tool_handler_and_schema(self):
        from factonio.entrypoints.agent_tools import register_tools

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            ctx = _FakeCtx()
            register_tools(ctx)
            tool = ctx.tools["factonio_bootstrap_verify"]
            props = tool["schema"]["parameters"]["properties"]
            self.assertEqual(props["action"]["enum"], ["init", "check", "show", "audit", "verify-trace", "run-mechanical-checks", "migrate"])
            for key in ("repo", "force", "dry_run", "hooks", "base_ref", "run_doctor", "run_hooks"):
                self.assertIn(key, props)
            handler = tool["handler"]

            res = json.loads(handler({"repo": str(repo), "hooks": [{"name": "i", "kind": "static_check", "command": "true"}]}))
            self.assertEqual((res["action"], res["written"]), ("init", True))
            self.assertFalse(json.loads(handler({"repo": str(repo)}))["ok"])
            self.assertTrue(json.loads(handler({"action": "check", "repo": str(repo), "run_hooks": True}))["ok"])
            self.assertTrue(json.loads(handler({"action": "show", "repo": str(repo)}))["present"])
            self.assertEqual(json.loads(handler({"action": "audit", "repo": str(repo)}))["severity"], "clean")
            bad = json.loads(handler({"action": "explode", "repo": str(repo)}))
            self.assertFalse(bad["ok"])
            self.assertIn("action", bad["error"])

    def test_harness_audit_blueprint_registered(self):
        import factonio

        with isolated_hermes_home(stores=True):
            ctx = _FakeCtx()
            factonio.register(ctx)
            self.assertIn("harness-audit", ctx.blueprints)
            self.assertIn("retro", ctx.blueprints)
            bp = ctx.blueprints["harness-audit"]
            self.assertIn("hermes factonio harness audit", bp["prompt_template"])
            self.assertIn("factonio_bootstrap_verify", ctx.tools)
            self.assertTrue(100 < len(factonio.ORCHESTRATOR_PROMPT_SECTION) < 3000)


class TestFixRound1Regressions(unittest.TestCase):
    """Bootstrap ID uniqueness, type-safe manifest validation, and the `valid` response contract."""

    MALFORMED: list[tuple[str, Any]] = [
        ("phases.doctor=17", lambda m: m["phases"].__setitem__("doctor", 17)),
        ("feature_map[0].id=['bad']", lambda m: m["feature_map"][0].__setitem__("id", ["bad"])),
        ("feature_map[0].paths=17", lambda m: m["feature_map"][0].__setitem__("paths", 17)),
        ("phases non-dict", lambda m: m.__setitem__("phases", ["launch"])),
        ("feature_map non-list", lambda m: m.__setitem__("feature_map", {"id": "x"})),
        ("hooks non-list", lambda m: m.__setitem__("hooks", {"name": "x"})),
        ("discovered_surfaces non-dict", lambda m: m.__setitem__("discovered_surfaces", 17)),
        ("discovered_surfaces.routes=17", lambda m: m["discovered_surfaces"].__setitem__("routes", 17)),
        ("phases.drive non-string item", lambda m: m["phases"].__setitem__("drive", ["true", 5])),
        ("feature_map[0].commands=17", lambda m: m["feature_map"][0].__setitem__("commands", 17)),
    ]

    def _bootstrap_check(self, files: dict[str, str]) -> tuple[list[str], dict[str, Any]]:
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home(stores=True) as home:
            repo = home / "collide"
            repo.mkdir()
            _git(repo, "init", "-q")
            for rel, text in files.items():
                _write(repo, rel, text)
            _commit_all(repo, "initial")
            res = bootstrap_verify_harness(str(repo))
            ids = [f["id"] for f in res["manifest"]["feature_map"]]
            return ids, check_harness(str(repo))

    def test_bootstrap_root_files_and_root_dir_get_unique_ids(self):
        ids, chk = self._bootstrap_check({"root.py": "a = 1\n", "root/x.py": "b = 2\n"})
        self.assertEqual(ids, ["root", "root-2"])
        self.assertEqual((chk["ok"], chk["valid"]), (True, True), chk["errors"])

    def test_bootstrap_colliding_directory_slugs_get_unique_ids(self):
        ids, chk = self._bootstrap_check({"api-v1/a.py": "a = 1\n", "api_v1/b.py": "b = 2\n", "main.py": "m = 0\n"})
        self.assertEqual(ids, ["root", "api-v1", "api-v1-2"])
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual((chk["ok"], chk["valid"]), (True, True), chk["errors"])

    def test_malformed_manifest_types_return_structured_errors(self):
        from factonio.harness import audit_harness, bootstrap_verify_harness, check_harness, show_harness

        run = harness_cli()
        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[{"name": "ok", "kind": "static_check", "command": "true"}])
            _commit_all(repo, "harness")
            hj = repo / ".factonio" / "harness.json"
            pristine = json.loads(hj.read_text(encoding="utf-8"))
            for label, mutate in self.MALFORMED:
                with self.subTest(label):
                    manifest = json.loads(json.dumps(pristine))
                    mutate(manifest)
                    hj.write_text(json.dumps(manifest), encoding="utf-8")

                    chk = check_harness(str(repo), run_doctor=True, run_hooks=True)
                    self.assertEqual((chk["ok"], chk["valid"]), (False, False))
                    self.assertTrue(chk["errors"])
                    self.assertTrue(all(isinstance(e, str) and e for e in chk["errors"]))

                    code, out, err = run("harness", "check", str(repo), "--run-doctor", "--run-hooks", "--json")
                    self.assertNotEqual(code, 0)
                    self.assertNotIn("Traceback", out + err)
                    payload = json.loads(out)
                    self.assertEqual((payload["ok"], payload["valid"]), (False, False))
                    self.assertTrue(payload["errors"])

                    self.assertTrue(show_harness(str(repo))["present"])
                    audit = audit_harness(str(repo))
                    self.assertEqual((audit["severity"], audit["drifted"]), ("stale", True))
                    self.assertTrue(audit["manifest_errors"])
                    self.assertEqual(audit["drift_classification"]["classification"], "harness_gap")
                    self.assertEqual(chk["manifest_errors"], [e for e in chk["errors"] if e in chk["manifest_errors"]])
                    from factonio.harness import classify_harness_drift
                    self.assertEqual(classify_harness_drift(audit, chk)["classification"], "harness_gap")
                    for action in ("show", "audit"):
                        _, out, err = run("harness", action, str(repo), "--json")
                        self.assertNotIn("Traceback", out + err)
                        json.loads(out)

    def test_check_response_contract_includes_valid(self):
        from factonio.entrypoints.agent_tools import register_tools
        from factonio.harness import bootstrap_verify_harness, check_harness

        run = harness_cli()
        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            ctx = _FakeCtx()
            register_tools(ctx)
            handler = ctx.tools["factonio_bootstrap_verify"]["handler"]

            missing = check_harness(str(repo))
            self.assertEqual((missing["ok"], missing["valid"]), (False, False))
            code, out, _ = run("harness", "check", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["ok"], json.loads(out)["valid"]), (1, False, False))

            bootstrap_verify_harness(str(repo))
            chk = check_harness(str(repo), run_doctor=True)
            self.assertEqual((chk["ok"], chk["valid"]), (True, True), chk["errors"])
            code, out, _ = run("harness", "check", str(repo), "--run-doctor", "--run-hooks", "--json")
            self.assertEqual((code, json.loads(out)["ok"], json.loads(out)["valid"]), (0, True, True))
            tool = json.loads(handler({"action": "check", "repo": str(repo)}))
            self.assertEqual((tool["ok"], tool["valid"]), (True, True))

            hj = repo / ".factonio" / "harness.json"
            manifest = json.loads(hj.read_text(encoding="utf-8"))
            manifest["schema_version"] = 99
            hj.write_text(json.dumps(manifest), encoding="utf-8")
            chk = check_harness(str(repo))
            self.assertEqual((chk["ok"], chk["valid"]), (False, False))
            code, out, _ = run("harness", "check", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["ok"], json.loads(out)["valid"]), (1, False, False))


@unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-only")
class TestTimeoutKillsDescendants(unittest.TestCase):
    """A timed-out compound shell command must not leave descendants that write after return."""

    def _compound(self, work: Path) -> tuple[str, Path, Path]:
        pidfile, marker = work / "child.pid", work / "late.txt"
        script = (
            "import os, pathlib, time; "
            f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); "
            "time.sleep(2); "
            f"pathlib.Path({str(marker)!r}).write_text('late side effect')"
        )
        return f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}; :", pidfile, marker

    def _assert_group_dead(self, res: dict[str, Any], elapsed: float, pidfile: Path, marker: Path) -> None:
        self.assertTrue(res["timed_out"])
        self.assertFalse(res["ok"])
        self.assertIsNone(res["exit_code"])
        self.assertLess(elapsed, 4.0)
        self.assertFalse(marker.exists(), "marker written before return")
        child_pid = int(pidfile.read_text())
        time.sleep(2.5)
        self.assertFalse(marker.exists(), "descendant wrote a late side effect after timeout")
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_hook_timeout_kills_shell_descendants(self):
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home(stores=True) as home:
            command, pidfile, marker = self._compound(home)
            started = time.monotonic()
            res = run_harness_hooks(home, hooks=[{"name": "slow", "kind": "custom", "command": command}], timeout=1)
            elapsed = time.monotonic() - started
            self.assertFalse(res["ok"])
            self._assert_group_dead(res["results"][0], elapsed, pidfile, marker)

    def test_doctor_timeout_kills_shell_descendants(self):
        from factonio import harness

        with isolated_hermes_home(stores=True) as home:
            command, pidfile, marker = self._compound(home)
            started = time.monotonic()
            doc = harness._run_doctor(home, [command], timeout=1)
            elapsed = time.monotonic() - started
            self.assertFalse(doc["ok"])
            self._assert_group_dead(doc["results"][0], elapsed, pidfile, marker)

    def test_argv_timeout_and_normal_output_still_work(self):
        from factonio.harness import _run_command

        with isolated_hermes_home(stores=True) as home:
            res = _run_command([sys.executable, "-c", "import time; time.sleep(5)"], home, 1)
            self.assertTrue(res["timed_out"])
            self.assertIn("Timed out after 1s", res["stderr"])
            ok = _run_command("echo hi; echo err >&2; exit 3", home, 10)
            self.assertEqual((ok["exit_code"], ok["stdout"].strip(), ok["stderr"].strip(), ok["timed_out"]),
                             (3, "hi", "err", False))
            missing = _run_command(["/nonexistent/factonio-binary"], home, 5)
            self.assertEqual((missing["exit_code"], missing["ok"]), (127, False))


class TestTestDirsExcludedFromSurfaces(unittest.TestCase):
    def test_test_directory_fixtures_never_become_routes_or_cli_commands(self):
        from factonio.harness import _TEST_DIRS, bootstrap_verify_harness, check_harness, detect_repo_profile

        self.assertEqual(_TEST_DIRS, frozenset({"tests", "test", "spec", "__tests__"}))
        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            _write(repo, "tests/test_fixture.py", (
                "@router.get('/login')\ndef login():\n    pass\n\n"
                "@app.route('/legacy', methods=['POST'])\ndef legacy():\n    pass\n\n"
                "sub.add_parser('export')\n"
            ))
            _write(repo, "test/test_cli.py", "@cli.command('ghost')\ndef ghost():\n    pass\n")
            _write(repo, "spec/api.spec.js", "app.get('/spec-only', h)\n")
            _write(repo, "__tests__/server.test.ts", "router.post('/jest-only', h)\n")
            _write(repo, "lib/tests_helpers.py", "@router.get('/real')\ndef real():\n    pass\n")
            _commit_all(repo, "fixtures")

            profile = detect_repo_profile(repo)
            self.assertEqual(profile["routes"], ["GET /items", "GET /real", "POST /items/{item_id}"])
            self.assertEqual(profile["cli_commands"], ["serve", "svc", "sync"])
            for rel in ("tests/test_fixture.py", "test/test_cli.py", "spec/api.spec.js", "__tests__/server.test.ts"):
                self.assertIn(rel, profile["source_files"])

            res = bootstrap_verify_harness(str(repo))
            surfaces = res["manifest"]["discovered_surfaces"]
            self.assertEqual(surfaces["routes"], profile["routes"])
            self.assertEqual(surfaces["cli_commands"], profile["cli_commands"])
            by_glob = {f["paths"][0]: f for f in res["manifest"]["feature_map"]}
            for glob in ("tests/**", "test/**", "spec/**", "__tests__/**"):
                self.assertEqual(by_glob[glob]["surface"], "Tests")
                self.assertEqual(by_glob[glob]["scenarios"], [])
            self.assertEqual(by_glob["lib/**"]["surface"], "HTTP API")
            self.assertTrue(check_harness(str(repo))["valid"])


class TestRepoDogfoodHarness(unittest.TestCase):
    """The committed `.factonio/` harness for this repository stays valid, complete, and drift-free."""

    REQUIRED_HOOKS = ("compileall", "ruff-static", "mypy-core", "desktop-syntax", "repo-integrity", "skill-bloat")
    FORMAL_SPECS = ("panel-consensus-formal", "fast-path-formal", "publish-merge-formal")

    def _manifest(self) -> dict[str, Any]:
        path = PLUGIN_ROOT / ".factonio" / "harness.json"
        self.assertTrue(path.is_file(), "omnim-ai/factonio must commit .factonio/harness.json")
        self.assertTrue((PLUGIN_ROOT / ".factonio" / "verify.md").is_file())
        return json.loads(path.read_text(encoding="utf-8"))

    def test_manifest_shape_hooks_and_drive_wrapper(self):
        from factonio.harness import REQUIRED_SECTIONS, discover_harness

        manifest = self._manifest()
        self.assertEqual(manifest["schema_version"], 4)
        self.assertIsNone(manifest["base_commit"])
        self.assertEqual(manifest["repo"], "omnim-ai/factonio")
        hooks = {h["name"]: h for h in manifest["hooks"]}
        for name in self.REQUIRED_HOOKS:
            self.assertEqual(hooks[name]["kind"], "static_check")
            self.assertFalse(hooks[name]["optional"])
            self.assertNotIn("covers", hooks[name])
        self.assertEqual(hooks["skill-bloat"]["command"], "python3 tools/eval_skills.py bloat skills --fail-on-over-budget")
        self.assertEqual(hooks["architecture-invariants"],
                         {"name": "architecture-invariants", "kind": "architecture",
                          "command": "python3 -m unittest tests/test_architecture_invariants.py -v", "optional": False})
        probe = {f["id"]: f for f in manifest["feature_map"]}["cli-readonly"]
        self.assertIs(probe["read_only"], True)
        for needle in ("status --json", "harness audit . --base HEAD --json", "trail --recall --repo omnim-ai/factonio --json"):
            self.assertEqual(sum(needle in c and 'HERMES_HOME="$d"' in c and "mktemp -d" in c for c in probe["commands"]), 1,
                             needle)
        md = (PLUGIN_ROOT / ".factonio" / "verify.md").read_text(encoding="utf-8")
        self.assertIn("schema_version 4", md)
        self.assertNotIn("(`invariant`,", md)
        self.assertIn("| `cli-readonly` | Read-only CLI queries (read-only) |", md)
        drive = "\n".join(manifest["phases"]["drive"])
        for needle in ("env -u HERMES_DELEGATED_CHILD_CONTEXT PYTHONPATH=src", "python3 -m unittest discover -s tests"):
            self.assertIn(needle, drive)

        info = discover_harness(PLUGIN_ROOT)
        self.assertEqual(info["mode"], "full")
        self.assertEqual(info["missing_sections"], [])
        for section in (*REQUIRED_SECTIONS, "Feature Map", "Hooks"):
            self.assertIn(section, info["sections"])

    def test_feature_map_and_surfaces_match_live_repository(self):
        from factonio.harness import _any_match, detect_repo_profile

        manifest = self._manifest()
        profile = detect_repo_profile(PLUGIN_ROOT)
        surfaces = manifest["discovered_surfaces"]
        self.assertEqual(surfaces["routes"], profile["routes"])
        self.assertEqual(surfaces["cli_commands"], profile["cli_commands"])
        for src in [*profile["route_sources"].values(), *profile["cli_sources"].values()]:
            self.assertFalse(src.startswith(("tests/", "test/", "spec/", "__tests__/")), src)
        self.assertIn("PATCH /repos/{slug}", surfaces["routes"])
        self.assertIn("harness", surfaces["cli_commands"])

        globs = [g for feat in manifest["feature_map"] for g in feat["paths"]]
        uncovered = [rel for rel in profile["source_files"] if not _any_match(globs, rel)]
        self.assertEqual(uncovered, [])
        for rel in ("plugin.yaml", "dashboard/manifest.json", "skills/verify-behavior/SKILL.md", "AGENTS.md"):
            self.assertTrue(_any_match(globs, rel), rel)
        surfaces_by_id = {f["id"]: f["surface"] for f in manifest["feature_map"]}
        self.assertEqual(surfaces_by_id["dashboard-api"], "HTTP API")
        self.assertEqual(surfaces_by_id["cli"], "CLI")
        self.assertEqual(surfaces_by_id["desktop-ui"], "Desktop UI")
        self.assertEqual(surfaces_by_id["tests"], "Tests")

    def test_read_only_check_and_clean_audit_on_a_snapshot(self):
        """Fast dogfood: the committed harness validates (doctor and hooks not run here; CI's
        `harness check --run-hooks` runs every hook), formal specs are in sync, and the drift audit is clean
        without writing to the checkout."""
        from factonio.harness import audit_harness, check_harness

        with isolated_hermes_home(stores=True) as home:
            repo = _copy_tracked_checkout(PLUGIN_ROOT, home / "dogfood" / "factonio")
            _git(repo, "status", "--porcelain")  # refresh the stat cache before fingerprinting
            before = (_index_fingerprint(repo), _git(repo, "status", "--porcelain", "--untracked-files=all"),
                      _git(repo, "rev-parse", "HEAD"))

            chk = check_harness(str(repo), run_doctor=False, run_hooks=False)
            self.assertTrue(chk["valid"], chk["errors"])
            self.assertTrue(chk["ok"])
            self.assertEqual((chk["errors"], chk["manifest_errors"], chk["dead_globs"], chk["warnings"]), ([], [], [], []))
            self.assertEqual((chk["doctor"], chk["hook_results"]), (None, None))
            self.assertFalse(chk["gate_loosening"]["loosened"], chk["gate_loosening"])
            declared = {h["name"]: h for h in chk["hooks"]}
            for name in (*self.REQUIRED_HOOKS, "architecture-invariants", *self.FORMAL_SPECS):
                self.assertIn(name, declared)
                self.assertFalse(declared[name].get("optional"), name)
            formal = chk["formal_invariants"]
            self.assertTrue(formal["checked"])
            self.assertEqual((formal["errors"], formal["dead_cover_globs"], formal["unresolved_sync_commits"],
                              formal["stale_formal_specs"]), ([], [], [], []))
            self.assertEqual({i["name"]: i["status"] for i in formal["invariants"]}, dict.fromkeys(self.FORMAL_SPECS, "in_sync"))

            audit = audit_harness(str(repo))
            self.assertEqual((audit["severity"], audit["drifted"]), ("clean", False), audit)
            self.assertEqual(audit["base_source"], "last commit touching .factonio/")
            for key in ("uncovered_changed_files", "orphaned_globs", "new_routes", "removed_routes",
                        "new_cli_commands", "removed_cli_commands", "stale_invariants", "dead_cover_globs",
                        "unresolved_sync_commits", "visual_baseline_changes"):
                self.assertEqual(audit[key], [], key)

            after = (_index_fingerprint(repo), _git(repo, "status", "--porcelain", "--untracked-files=all"),
                     _git(repo, "rev-parse", "HEAD"))
            self.assertEqual(after, before)


def _fenced_block_after(text: str, marker: str) -> str:
    """Return the body of the first ```bash fenced block that follows ``marker``."""
    start = text.index(marker)
    open_at = text.index("```bash\n", start) + len("```bash\n")
    close_at = text.index("```", open_at)
    return "\n".join(line.strip() for line in text[open_at:close_at].splitlines())


class TestBlackboxIsolationRecipe(unittest.TestCase):
    """The verify-blackbox HERMES_HOME recipe must isolate Kanban paths even with an inherited home."""

    SENTINEL = "/sentinel-existing-home"
    PROBE = 'printf "%s\\n%s\\n%s\\n" "$HERMES_HOME" "$HERMES_KANBAN_DB" "$HERMES_KANBAN_WORKSPACES_ROOT"'

    def _recipe(self) -> str:
        text = (PLUGIN_ROOT / "skills" / "verify-behavior" / "SKILL.md").read_text(encoding="utf-8")
        return _fenced_block_after(text, "Pin an isolated Hermes home")

    def test_recipe_resolves_kanban_paths_inside_new_home(self):
        recipe = self._recipe()
        for shell in ("bash", "sh"):
            if not shutil.which(shell):
                self.fail(f"{shell} is required to execute the documented recipe")
            with self.subTest(shell=shell), isolated_hermes_home(stores=True) as scratch:
                tmpdir = scratch / "tmp"
                checkout = scratch / "checkout"
                tmpdir.mkdir()
                checkout.mkdir()
                env = {
                    **os.environ,
                    "TMPDIR": str(tmpdir),
                    "HERMES_HOME": self.SENTINEL,
                    "HERMES_KANBAN_DB": f"{self.SENTINEL}/kanban.db",
                    "HERMES_KANBAN_WORKSPACES_ROOT": f"{self.SENTINEL}/kanban/workspaces",
                }
                proc = subprocess.run(
                    [shell, "-c", f"set -e\n{recipe}\n{self.PROBE}"],
                    cwd=str(checkout), env=env, capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                home, db, ws_root = proc.stdout.splitlines()
                self.assertNotEqual(home, self.SENTINEL)
                self.assertTrue(Path(home).is_dir(), home)
                self.assertTrue(Path(home).resolve().is_relative_to(tmpdir.resolve()), home)
                self.assertEqual(db, f"{home}/kanban.db")
                self.assertEqual(ws_root, f"{home}/kanban/workspaces")
                for value in (db, ws_root):
                    self.assertFalse(value.startswith(self.SENTINEL), value)


class TestCommittedHarnessCliCommands(unittest.TestCase):
    """Every committed `hermes factonio ...` Launch/Drive command must parse with the real CLI parser."""

    READ_ONLY = ("models", "list")

    def _hermes_commands(self) -> list[tuple[str, list[str]]]:
        manifest = json.loads((PLUGIN_ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        verify_md = (PLUGIN_ROOT / ".factonio" / "verify.md").read_text(encoding="utf-8")
        lines = [
            *(("harness.json", c) for phase in ("launch", "drive") for c in manifest["phases"][phase]),
            *(("verify.md", c) for marker in ("## Launch", "## Drive")
              for c in _fenced_block_after(verify_md, marker).splitlines()),
        ]
        found = []
        for source, line in lines:
            tokens = shlex.split(line)
            while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
                tokens.pop(0)
            if tokens[:2] == ["hermes", "factonio"]:
                found.append((source, tokens[2:]))
        return found

    def _cli(self):
        from factonio.entrypoints.commands import register_cli

        ctx = _FakeCtx()
        register_cli(ctx, PLUGIN_ROOT)
        entry = ctx.cli["factonio"]
        parser = argparse.ArgumentParser(prog="hermes factonio")
        entry["setup_fn"](parser)
        return parser, entry["handler_fn"]

    def test_every_committed_hermes_factonio_command_parses(self):
        parser, _ = self._cli()
        commands = self._hermes_commands()
        subcommands = {next((t for t in argv if not t.startswith("-")), None) for _, argv in commands}
        self.assertTrue({"harness", *self.READ_ONLY} <= subcommands, subcommands)
        for source, argv in commands:
            with self.subTest(source=source, argv=argv):
                err = io.StringIO()
                try:
                    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                        parser.parse_args(argv)
                except SystemExit as exc:
                    if exc.code not in (0, None):
                        self.fail(f"{source}: `hermes factonio {shlex.join(argv)}` exits {exc.code}: {err.getvalue()}")

    def test_read_only_drive_commands_exit_zero_with_json(self):
        parser, handler = self._cli()
        drive = [argv for source, argv in self._hermes_commands()
                 if source == "harness.json" and set(self.READ_ONLY) & set(argv)]
        self.assertEqual(len(drive), len(self.READ_ONLY), drive)
        for argv in drive:
            with self.subTest(argv=argv), isolated_hermes_home(stores=True):
                out, err, code = io.StringIO(), io.StringIO(), 0
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        handler(parser.parse_args(argv))
                    except SystemExit as exc:
                        code = 0 if exc.code is None else exc.code
                self.assertEqual(code, 0, err.getvalue())
                json.loads(out.getvalue())


class TestParallelHooks(unittest.TestCase):
    """Opt-in concurrent hooks (`parallel_hooks` / `--parallel-hooks` / `FACTONIO_PARALLEL_HOOKS`)."""

    HOOKS = [
        {"name": "slow-hard", "kind": "custom", "command": "slow-hard"},
        {"name": "soft", "kind": "visual_diff", "command": "soft", "optional": True},
        {"name": "fast-ok", "kind": "static_check", "command": "fast-ok"},
        {"name": "hard", "kind": "custom", "command": "hard"},
    ]
    # Later manifest hooks finish first, so completion order is the reverse of manifest order.
    DELAYS = {"slow-hard": 0.3, "soft": 0.2, "fast-ok": 0.1, "hard": 0.0}
    EXIT = {"slow-hard": 2, "soft": 3, "fast-ok": 0, "hard": 1}

    def _fake_runner(self, barrier: Any = None):
        import threading

        lock = threading.Lock()
        state = {"active": 0, "peak": 0, "finished": []}

        def fake(command: Any, cwd: Path, timeout: int, env: Any = None) -> dict[str, Any]:
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            try:
                if barrier is not None:
                    barrier.wait()
                time.sleep(self.DELAYS.get(command, 0.05))
            finally:
                with lock:
                    state["active"] -= 1
                    state["finished"].append(command)
            code = self.EXIT.get(command, 0)
            return {"command": command, "ok": code == 0, "exit_code": code, "timed_out": False,
                    "stdout": command, "stderr": ""}

        return fake, state

    def _run(self, fake: Any, *, cpus: int | None = 8, env: str | None = None, **kwargs: Any) -> dict[str, Any]:
        from factonio.harness import run_harness_hooks

        environ = {k: v for k, v in os.environ.items() if k != "FACTONIO_PARALLEL_HOOKS"}
        if env is not None:
            environ["FACTONIO_PARALLEL_HOOKS"] = env
        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.harness._run_command", fake), \
                mock.patch.dict(os.environ, environ, clear=True), mock.patch("os.cpu_count", return_value=cpus):
            return run_harness_hooks(home, hooks=[dict(h) for h in self.HOOKS], **kwargs)

    def _assert_manifest_ordered(self, res: dict[str, Any]) -> None:
        self.assertEqual([r["name"] for r in res["results"]], ["slow-hard", "soft", "fast-ok", "hard"])
        self.assertEqual([r["stdout"] for r in res["results"]], ["slow-hard", "soft", "fast-ok", "hard"])
        self.assertEqual(res["failed_required"], ["slow-hard", "hard"])
        self.assertEqual(res["warnings"], ["Optional hook 'soft' (visual_diff) failed: exit 3"])
        self.assertEqual((res["ok"], res["ran"], res["passed"]), (False, 4, 1))

    def test_default_is_sequential(self):
        fake, state = self._fake_runner()
        res = self._run(fake)
        self.assertEqual(state["peak"], 1)
        self.assertEqual(state["finished"], ["slow-hard", "soft", "fast-ok", "hard"])
        self._assert_manifest_ordered(res)

    def test_parallel_hooks_overlap_and_keep_manifest_order(self):
        import threading

        # Every hook must be in flight at once to pass the barrier: a sequential run would time out.
        fake, state = self._fake_runner(threading.Barrier(len(self.HOOKS), timeout=10))
        parallel = self._run(fake, parallel_hooks=True)
        self.assertEqual(state["peak"], len(self.HOOKS))
        self.assertEqual(state["finished"], ["hard", "fast-ok", "soft", "slow-hard"])
        self._assert_manifest_ordered(parallel)
        seq_fake, _ = self._fake_runner()

        def untimed(res: dict[str, Any]) -> dict[str, Any]:
            return {**res, "results": [{k: v for k, v in r.items() if k not in ("duration_s", "host")} for r in res["results"]]}

        self.assertEqual(untimed(parallel), untimed(self._run(seq_fake)))
        from factonio.harness.runtime import DEFAULT_HOOK_TIMEOUT

        for entry in parallel["results"]:
            self.assertGreaterEqual(entry["duration_s"], self.DELAYS[entry["name"]])
            self.assertEqual(entry["timeout_s"], DEFAULT_HOOK_TIMEOUT)

    def test_parallel_progress_events_are_complete_and_serialized(self):
        import threading

        lock = threading.Lock()
        state = {"inside": 0, "overlap": False}
        events: list[dict[str, Any]] = []

        def progress(event: dict[str, Any]) -> None:
            with lock:
                state["inside"] += 1
                state["overlap"] = state["overlap"] or state["inside"] > 1
            time.sleep(0.01)
            events.append(event)
            with lock:
                state["inside"] -= 1

        fake, _ = self._fake_runner(threading.Barrier(len(self.HOOKS), timeout=10))
        self._assert_manifest_ordered(self._run(fake, parallel_hooks=True, progress_cb=progress))
        self.assertFalse(state["overlap"])
        self.assertEqual(events[0]["event"], "hooks_planned")
        self.assertEqual([h["name"] for h in events[0]["hooks"]], [h["name"] for h in self.HOOKS])
        names = [h["name"] for h in self.HOOKS]
        for kind in ("hook_started", "hook_finished"):
            self.assertCountEqual([e["name"] for e in events if e["event"] == kind], names)
        finished = {e["name"]: e["ok"] for e in events if e["event"] == "hook_finished"}
        self.assertEqual(finished, {n: self.EXIT[n] == 0 for n in names})

    def test_parallel_progress_callback_failure_is_advisory(self):
        def boom(event: dict[str, Any]) -> None:
            raise RuntimeError("display down")

        fake, _ = self._fake_runner()
        self._assert_manifest_ordered(self._run(fake, parallel_hooks=True, progress_cb=boom))

    def test_parallel_pool_is_bounded_by_cpu_count(self):
        fake, state = self._fake_runner()
        self._assert_manifest_ordered(self._run(fake, cpus=2, parallel_hooks=True))
        self.assertEqual(state["peak"], 2)
        fake, state = self._fake_runner()
        self._run(fake, cpus=None, parallel_hooks=True)  # os.cpu_count() may return None
        self.assertEqual(state["peak"], 1)

    def test_env_opt_in(self):
        import threading

        for value in ("1", "true", " YES "):
            with self.subTest(value=value):
                fake, state = self._fake_runner(threading.Barrier(len(self.HOOKS), timeout=10))
                self._assert_manifest_ordered(self._run(fake, env=value))
                self.assertEqual(state["peak"], len(self.HOOKS))
        for value in ("0", "", "no", "on"):
            with self.subTest(value=value):
                fake, state = self._fake_runner()
                self._run(fake, env=value)
                self.assertEqual(state["peak"], 1)

    def test_resolve_parallel_hooks(self):
        from factonio.harness.runtime import resolve_parallel_hooks

        self.assertFalse(resolve_parallel_hooks())
        self.assertTrue(resolve_parallel_hooks(True))
        self.assertTrue(resolve_parallel_hooks(True, "0"))
        for value, want in (("1", True), ("true", True), ("Yes\n", True), ("0", False), ("false", False),
                            ("", False), (None, False), ("2", False), ("y", False)):
            with self.subTest(value=value):
                self.assertIs(resolve_parallel_hooks(False, value), want)

    def test_summarize_hook_results(self):
        from factonio.harness.runtime import summarize_hook_results

        self.assertEqual(summarize_hook_results([]), {"ok": True, "ran": 0, "passed": 0, "failed_required": [],
                                                      "warnings": [], "results": []})
        entries = [
            {"name": "t", "kind": "custom", "optional": True, "ok": False, "timed_out": True, "exit_code": None},
            {"name": "p", "kind": "custom", "optional": False, "ok": True, "timed_out": False, "exit_code": 0},
            {"name": "r", "kind": "mutation", "optional": False, "ok": False, "timed_out": True, "exit_code": None},
        ]
        res = summarize_hook_results(entries)
        self.assertEqual(res["warnings"], ["Optional hook 't' (custom) failed: timed out"])
        self.assertEqual((res["ok"], res["ran"], res["passed"], res["failed_required"]), (False, 3, 1, ["r"]))
        self.assertIs(res["results"], entries)

    def test_check_harness_forwards_parallel_hooks(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[{"name": "ok", "kind": "static_check", "command": "true"}])
            for flag in (False, True):
                with self.subTest(parallel_hooks=flag), \
                        mock.patch("factonio.harness.check.run_harness_hooks",
                                   return_value={"warnings": [], "failed_required": []}) as run:
                    check_harness(str(repo), run_hooks=True, parallel_hooks=flag)
                    self.assertIs(run.call_args.kwargs["parallel_hooks"], flag)
            real = check_harness(str(repo), run_hooks=True, parallel_hooks=True)
            self.assertEqual(real["hook_results"]["ran"], 1, real["errors"])

    def test_facade_exports_parallel_helpers(self):
        from factonio import harness
        from factonio.harness import resolve_parallel_hooks, summarize_hook_results

        self.assertIs(resolve_parallel_hooks, harness.runtime.resolve_parallel_hooks)
        self.assertIs(summarize_hook_results, harness.runtime.summarize_hook_results)
        self.assertLessEqual({"resolve_parallel_hooks", "summarize_hook_results", "run_harness_hooks"},
                             set(harness.__all__))

    def test_hook_cache_env(self):
        from factonio.harness.runtime import hook_cache_env

        env = hook_cache_env({"PATH": "/bin"}, "/c/0")
        self.assertEqual(env, {"PATH": "/bin", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": "/c/0/pycache",
                               "MYPY_CACHE_DIR": "/c/0/mypy", "RUFF_CACHE_DIR": "/c/0/ruff"})
        mine = {"MYPY_CACHE_DIR": "/mine", "PYTHONDONTWRITEBYTECODE": ""}
        self.assertEqual({k: hook_cache_env(mine, "/c")[k] for k in mine}, mine)

    def test_hooks_leave_no_bytecode_or_caches_in_the_checkout(self):
        from factonio.harness import run_harness_hooks
        from factonio.harness.runtime import snapshot_tree

        probe = 'printf "%s|%s|%s" "$PYTHONPYCACHEPREFIX" "$MYPY_CACHE_DIR" "$RUFF_CACHE_DIR"'
        write_caches = (f'{shlex.quote(sys.executable)} -c "import os; d = os.environ[\'MYPY_CACHE_DIR\']; '
                        "os.makedirs(d); open(os.path.join(d, 'cache.db'), 'w').close()\"")
        hooks = [{"name": f"compile-{i}", "kind": "static_check",
                  "command": f"{shlex.quote(sys.executable)} -W error -m compileall -q ."} for i in range(3)]
        hooks += [{"name": "probe", "kind": "custom", "command": probe},
                  {"name": "caches", "kind": "custom", "command": write_caches}]
        for parallel in (False, True):
            with self.subTest(parallel_hooks=parallel), isolated_hermes_home(stores=True) as home:
                repo = _make_repo(home)
                before = snapshot_tree(repo)
                env = {k: v for k, v in os.environ.items()
                       if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "MYPY_CACHE_DIR",
                                    "RUFF_CACHE_DIR", "FACTONIO_PARALLEL_HOOKS")}
                with mock.patch.dict(os.environ, env, clear=True):
                    res = run_harness_hooks(repo, hooks=[dict(h) for h in hooks], parallel_hooks=parallel)
                self.assertEqual((res["ok"], res["passed"]), (True, 5), res["results"])
                self.assertEqual(snapshot_tree(repo), before)
                dirs = res["results"][3]["stdout"].split("|")
                self.assertEqual(len({str(Path(d).parent) for d in dirs}), 1, dirs)
                self.assertFalse(str(Path(dirs[0]).parent).startswith(str(repo)))
                self.assertFalse(os.path.lexists(Path(dirs[0]).parent.parent), "hook caches must be removed")

    def test_tool_forwards_parallel_hooks(self):
        from factonio.entrypoints.agent_tools import register_tools

        with isolated_hermes_home(stores=True) as home:
            ctx = _FakeCtx()
            register_tools(ctx)
            tool = ctx.tools["factonio_bootstrap_verify"]
            self.assertEqual(tool["schema"]["parameters"]["properties"]["parallel_hooks"]["type"], "boolean")
            for args, want in (({"parallel_hooks": True}, True), ({}, False)):
                with self.subTest(args=args), mock.patch("factonio.entrypoints.agent_tools.check_harness",
                                                         return_value={"ok": True}) as chk:
                    tool["handler"]({"action": "check", "repo": str(home), "run_hooks": True, **args})
                    self.assertIs(chk.call_args.kwargs["parallel_hooks"], want)

    def test_cli_parallel_hooks_flag_is_parsed_and_forwarded(self):
        run = TestSurfaces()._cli()
        for argv, want in ((("--parallel-hooks",), True), ((), False)):
            with self.subTest(argv=argv), isolated_hermes_home(stores=True) as home, \
                    mock.patch("factonio.entrypoints.commands.check_harness", return_value={"ok": True}) as chk:
                code, _, err = run("harness", "check", str(home), "--run-hooks", *argv, "--json")
                self.assertEqual(code, 0, err)
                self.assertIs(chk.call_args.kwargs["parallel_hooks"], want)
                self.assertTrue(chk.call_args.kwargs["run_hooks"])


class TestVerificationHarnessInjection(unittest.TestCase):
    def test_harness_playbook_only_reaches_blackbox_card(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio.harness import bootstrap_verify_harness
        from factonio.orchestrator import _format_harness_section, spawn_verification_pair
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            repo = _make_repo(home)
            add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False)
            workstream = "acme-svc-h1"

            plain = spawn_verification_pair("acme/svc", workstream, pr_number=1, session_id="s")
            self.assertEqual((plain["harness_present"], plain["harness_path"]), (False, None))
            self.assertEqual(_format_harness_section(repo), "")
            with connect_closing() as conn:
                bb_plain = kb.get_task(conn, plain["verify_behavior_task_id"])
            assert bb_plain is not None
            self.assertNotIn("Repo Verification Harness", bb_plain.body or "")

            bootstrap_verify_harness("acme/svc", hooks=[
                {"name": "pixels", "kind": "visual_diff", "command": "true", "optional": True},
            ])
            ver = spawn_verification_pair("acme/svc", workstream, pr_number=2, session_id="s")
            self.assertTrue(ver["harness_present"])
            self.assertEqual(ver["harness_path"], str(repo / ".factonio" / "verify.md"))
            with connect_closing() as conn:
                diff_task = kb.get_task(conn, ver["verify_code_task_id"])
                bb_task = kb.get_task(conn, ver["verify_behavior_task_id"])
            assert diff_task is not None and bb_task is not None
            bb_body = bb_task.body or ""
            self.assertIn("## Repo Verification Harness", bb_body)
            self.assertIn(str(repo / ".factonio" / "verify.md"), bb_body)
            self.assertIn(str(repo / ".factonio" / "harness.json"), bb_body)
            self.assertIn("Launch -> Doctor -> Drive -> Evidence -> Cleanup", bb_body)
            self.assertIn("`pixels` (visual_diff, optional)", bb_body)
            self.assertIn("NEVER run `git diff`", bb_body)
            self.assertNotIn(".factonio", diff_task.body or "")
            self.assertNotIn("Repo Verification Harness", diff_task.body or "")


class TestImplementationVerificationContract(unittest.TestCase):
    """Implementation cards get the holdout-free `## Repo Verification Contract`; Diff Check gets neither section."""

    def _task(self, task_id: str):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            task = kb.get_task(conn, task_id)
        assert task is not None
        return task

    @staticmethod
    def _formal_repo(home: Path) -> Path:
        from factonio.harness import bootstrap_verify_harness
        from factonio.repos import add_repo

        repo = _make_repo(home)
        add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False)
        _write(repo, ".factonio/formal/model.qnt", "module model {}\n")
        _write(repo, ".factonio/formal/extra.tla", "---- MODULE extra ----\n====\n")
        _write(repo, ".factonio/formal/notes.txt", "not a model\n")
        _write(repo, ".factonio/formal/trace.json", json.dumps({"spec_path": ".factonio/formal/model.qnt"}))
        bootstrap_verify_harness("acme/svc", hooks=[
            {"name": "unit", "kind": "static_check", "command": "true", "optional": False},
            {"name": "pixels", "kind": "visual_diff", "command": "true", "optional": True},
            {"name": "consensus-formal", "kind": "formal_spec", "command": "true", "optional": False,
             "covers": ["svc/*.py", "api/server.py"], "sync_commit": "a" * 40, "bounds": "<= 3 lanes",
             "mutation_proof": {"command": "false", "verified_commit": "a" * 40,
                                "verified_at": "2026-11-29T00:00:00Z", "exit_code": 1},
             "trace_config": ".factonio/formal/trace.json"},
        ])
        return repo

    def test_contract_reaches_implementation_cards_only_when_harness_present(self):
        from factonio.orchestrator import spawn_build_card, spawn_verification_pair, start_workstream
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            bare = home / "bare"
            bare.mkdir()
            (bare / ".git").mkdir()
            add_repo("acme/bare", local_path=str(bare), clone=False, inspect_remote=False)
            plain = spawn_build_card("acme/bare", "acme-bare-c1", "Unit", "Do it.", session_id="s")
            self.assertEqual((plain["harness_present"], plain["harness_path"]), (False, None))
            self.assertNotIn("Repo Verification Contract", self._task(plain["task_id"]).body or "")
            quick = start_workstream("acme/bare", "Fix typo", mode="quick", session_id="s")
            self.assertNotIn("Repo Verification Contract", self._task(quick["task_id"]).body or "")

            repo = self._formal_repo(home)
            impl = spawn_build_card("acme/svc", "acme-svc-c1", "Unit", "Do it.", session_id="s")
            self.assertTrue(impl["harness_present"])
            self.assertEqual(impl["harness_path"], str(repo / ".factonio" / "verify.md"))
            body = self._task(impl["task_id"]).body or ""
            contract = body[body.index("## Repo Verification Contract"):body.index("## Information Barrier")]
            for needle in (
                str(repo / ".factonio" / "verify.md"), str(repo / ".factonio" / "harness.json"),
                "`unit` (static_check, required)", "`pixels` (visual_diff, optional)",
                "`consensus-formal` (formal_spec, required)",
                "- Formal spec `consensus-formal` covers `svc/*.py`, `api/server.py`; model "
                "`.factonio/formal/model.qnt`; trace config `.factonio/formal/trace.json`",
                "- Formal models: `.factonio/formal/extra.tla`",
                "hermes factonio harness check . --json",
                "hermes factonio harness audit . --json",
            ):
                self.assertIn(needle, contract)
            self.assertNotIn("notes.txt", contract)
            self.assertNotIn("holdout", contract.lower())
            self.assertNotIn("Repo Verification Harness", body)

            direct = start_workstream("acme/svc", "Fix the CLI", skip_define=True, session_id="s")
            direct_body = self._task(direct["task_id"]).body or ""
            self.assertIn("## Repo Verification Contract", direct_body)
            self.assertIsNone(direct["acceptance_path"])
            defined = start_workstream("acme/svc", "Add a feature", mode="feature", session_id="s")
            self.assertNotIn("Repo Verification Contract", self._task(defined["task_id"]).body or "")

            ver = spawn_verification_pair("acme/svc", "acme-svc-c1", pr_number=4, session_id="s")
            diff_body = self._task(ver["verify_code_task_id"]).body or ""
            self.assertNotIn("Repo Verification Contract", diff_body)
            self.assertNotIn("Repo Verification Harness", diff_body)
            self.assertNotIn("Repo Verification Contract", self._task(ver["verify_behavior_task_id"]).body or "")

    def test_contract_trail_evidence_records_harness_presence(self):
        from factonio.orchestrator import spawn_build_card
        from factonio.trail import query_decisions

        with isolated_hermes_home(stores=True) as home:
            self._formal_repo(home)
            impl = spawn_build_card("acme/svc", "acme-svc-c2", "Unit", "Do it.", session_id="s")
            rows = [r for r in query_decisions(workstream="acme-svc-c2") if r["decision"] == "spawn_build"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["card_id"], impl["task_id"])
            self.assertIs(rows[0]["evidence"]["harness_present"], True)

    def test_render_drops_holdout_and_malformed_values_fail_closed(self):
        from factonio.orchestrator import _render_impl_verification_contract

        info = {
            "present": True,
            "verify_md": "/r/.factonio/verify.md",
            "harness_json": "/r/.factonio/harness.json",
            "hooks": [
                {"name": "ok", "kind": "static_check"},
                {"name": "holdout-runner", "kind": "custom"},
                {"name": "x`y", "kind": "custom"},
                {"name": "multi\nline", "kind": "custom"},
                {"name": 7, "kind": "custom"},
                {"name": "zw\u200bholdout", "kind": "custom"},
                "not-a-hook",
            ],
        }
        entries = [
            ("f1", ["holdout/**", "src/*.py"], "../holdout/trace.json", "holdout/spec.qnt"),
            ("holdout-formal", ["a.py"], None, None),
            ("f2", ["runs/t/hold out/x"], None, None),
        ]
        out = _render_impl_verification_contract(info, entries, [".factonio/formal/holdout.qnt", ".factonio/formal/m.qnt"])
        self.assertIn("## Repo Verification Contract", out)
        self.assertIn("`ok` (static_check, required)", out)
        self.assertIn("- Formal spec `f1` covers `src/*.py`\n", out)
        self.assertIn("- Formal models: `.factonio/formal/m.qnt`", out)
        self.assertNotIn("holdout", out.lower())
        self.assertNotIn("x`y", out)
        self.assertNotIn("multi", out)
        self.assertNotIn("f2", out)
        self.assertEqual(_render_impl_verification_contract({**info, "present": False}, [], []), "")
        self.assertEqual(_render_impl_verification_contract({**info, "verify_md": "/runs/t/holdout/verify.md"}, [], []), "")

    def test_formal_discovery_is_contained_and_read_only(self):
        from factonio.orchestrator import _discover_formal_contract_paths, _format_impl_verification_contract

        with isolated_hermes_home(stores=True) as home:
            root = home / "repo"
            outside = home / "outside"
            outside.mkdir()
            (outside / "trace.json").write_text(json.dumps({"spec_path": "leak.qnt"}), encoding="utf-8")
            (outside / "secret.qnt").write_text("module s {}\n", encoding="utf-8")
            fdir = root / ".factonio" / "formal"
            fdir.mkdir(parents=True)
            (fdir / "real.qnt").write_text("module r {}\n", encoding="utf-8")
            (fdir / "link.qnt").symlink_to(outside / "secret.qnt")
            (fdir / "trace_link.json").symlink_to(outside / "trace.json")
            (fdir / "big.json").write_text(json.dumps({"spec_path": "x" * 70000}), encoding="utf-8")
            (fdir / "bad.json").write_text("{not json", encoding="utf-8")
            hooks = [
                {"name": "a", "kind": "formal_spec", "covers": ["x.py"], "trace_config": ".factonio/formal/trace_link.json"},
                {"name": "b", "kind": "formal_spec", "covers": "x.py", "trace_config": "../outside/trace.json"},
                {"name": "c", "kind": "formal_spec", "covers": ["y.py"], "trace_config": ".factonio/formal/big.json"},
                {"name": "d", "kind": "formal_spec", "covers": ["z.py"], "trace_config": ".factonio/formal/bad.json"},
                {"name": "e", "kind": "static_check", "covers": ["w.py"]},
            ]
            before = sorted(p.name for p in fdir.iterdir())
            entries, extra = _discover_formal_contract_paths(root, hooks)
            self.assertEqual(entries, [
                ("a", ["x.py"], ".factonio/formal/trace_link.json", None),
                ("b", [], "../outside/trace.json", None),
                ("c", ["y.py"], ".factonio/formal/big.json", None),
                ("d", ["z.py"], ".factonio/formal/bad.json", None),
            ])
            self.assertEqual(extra, [".factonio/formal/real.qnt"])
            self.assertEqual(sorted(p.name for p in fdir.iterdir()), before)

            linked = home / "linked"
            (linked / ".factonio").mkdir(parents=True)
            (linked / ".factonio" / "formal").symlink_to(fdir)
            self.assertEqual(_discover_formal_contract_paths(linked, [])[1], [])
            self.assertEqual(_format_impl_verification_contract(home / "missing"), "")
            with mock.patch("factonio.orchestrator.discover_harness", side_effect=OSError("boom")):
                self.assertEqual(_format_impl_verification_contract(root), "")

    def _add_hooks(self, repo: Path, *hooks: dict[str, Any]) -> None:
        """Append raw hooks to the manifest; `ensure_ascii` writes lone surrogates as JSON ``\\ud800`` escapes."""
        path = repo / ".factonio" / "harness.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["hooks"].extend(hooks)
        path.write_text(json.dumps(manifest, ensure_ascii=True), encoding="utf-8")

    def _contract(self, task_id: str) -> str:
        body = self._task(task_id).body or ""
        start = body.index("## Repo Verification Contract")
        end = body.index("trace replay all pass.", start)
        return body[start:end]

    def test_contract_token_rejects_every_unicode_control_format_and_separator_class(self):
        from factonio.orchestrator import _contract_relpath, _contract_token

        for bad in ("a\ud800", "a\udfff", "a\u2066b\u2069", "a\u202eb", "a\u00adb", "a\ue000", "a\U000e0001",
                    "a\u0378", "a\u2028b", "a\u2029b", "a\x00b", "a\x85", "a`b", "\ufeffa", " ", ""):
            with self.subTest(value=ascii(bad)):
                self.assertIsNone(_contract_token(bad))
        for good in ("unit", "svc/*.py", "héllo wörld", "模型", "a-b_c.d"):
            self.assertEqual(_contract_token(good), good)
        for bad in ("../../etc/passwd", "/etc/shadow", "a/../b", "./a", "a//b", "a/", "a\\b", "..", "C:\\x"):
            with self.subTest(path=bad):
                self.assertIsNone(_contract_relpath(bad))
        self.assertEqual(_contract_relpath(".factonio/formal/model.qnt"), ".factonio/formal/model.qnt")

    def test_surrogate_and_bidi_hook_names_drop_cleanly_on_impl_and_quick_cards(self):
        from factonio.orchestrator import spawn_build_card, start_workstream

        with isolated_hermes_home(stores=True) as home:
            repo = self._formal_repo(home)
            self._add_hooks(
                repo,
                {"name": "sur\ud800rogate", "kind": "static_check", "command": "true"},
                {"name": "bidi\u2066evil\u2069", "kind": "static_check", "command": "true"},
                {"name": "kind-bad", "kind": "custom\udfff", "command": "true"},
                {"name": "f-sur", "kind": "formal_spec", "command": "true", "covers": ["s\ud800.py", "ok.py"],
                 "trace_config": ".factonio/formal/\ud800.json"},
                {"name": "f-bidi", "kind": "formal_spec", "command": "true", "covers": ["b.py"],
                 "trace_config": ".factonio/formal/\u202etrace.json"},
            )
            impl = spawn_build_card("acme/svc", "acme-svc-u1", "Unit", "Do it.", session_id="s")
            self.assertEqual(impl["harness_path"], str(repo / ".factonio" / "verify.md"))
            quick = start_workstream("acme/svc", "Fix typo", mode="quick", session_id="s")
            for task_id in (impl["task_id"], quick["task_id"]):
                contract = self._contract(task_id)
                self.assertIn("`unit` (static_check, required)", contract)
                self.assertIn("- Formal spec `f-sur` covers `ok.py`\n", contract)
                self.assertIn("- Formal spec `f-bidi` covers `b.py`\n", contract)
                self.assertIn("; trace config `.factonio/formal/trace.json`", contract)
                for needle in ("rogate", "bidi\u2066", "evil", "kind-bad", "\u2066", "\u202e"):
                    self.assertNotIn(needle, contract)
                self.assertFalse(any(0xD800 <= ord(ch) <= 0xDFFF for ch in contract))

    def test_nul_and_surrogate_trace_config_drop_only_that_trace(self):
        from factonio.orchestrator import _discover_formal_contract_paths, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            repo = self._formal_repo(home)
            nul = {"name": "f-nul", "kind": "formal_spec", "command": "true", "covers": ["n.py"],
                   "trace_config": ".factonio/formal/trace.json\x00x"}
            sur = {"name": "f-sur", "kind": "formal_spec", "command": "true", "covers": ["s.py"],
                   "trace_config": ".factonio/formal/\ud800.json"}
            entries, _ = _discover_formal_contract_paths(repo, [nul, sur])
            self.assertEqual([e[3] for e in entries], [None, None])
            self._add_hooks(repo, nul, sur)
            impl = spawn_build_card("acme/svc", "acme-svc-u2", "Unit", "Do it.", session_id="s")
            self.assertEqual((impl["harness_present"], impl["harness_path"]),
                             (True, str(repo / ".factonio" / "verify.md")))
            contract = self._contract(impl["task_id"])
            for needle in (
                str(repo / ".factonio" / "verify.md"), str(repo / ".factonio" / "harness.json"),
                "`unit` (static_check, required)", "`f-nul` (formal_spec, required)",
                "- Formal spec `consensus-formal` covers `svc/*.py`, `api/server.py`; model "
                "`.factonio/formal/model.qnt`; trace config `.factonio/formal/trace.json`",
                "- Formal spec `f-nul` covers `n.py`\n", "- Formal spec `f-sur` covers `s.py`\n",
            ):
                self.assertIn(needle, contract)
            self.assertNotIn("\x00", contract)

    def test_escaping_or_absolute_trace_spec_path_is_omitted(self):
        from factonio.orchestrator import _discover_formal_contract_paths, spawn_build_card

        with isolated_hermes_home(stores=True) as home:
            repo = self._formal_repo(home)
            hooks = []
            for i, spec in enumerate(("../../etc/passwd", "/etc/shadow", ".factonio/../../x.qnt", "a\\b.qnt")):
                _write(repo, f".factonio/formal/evil{i}.json", json.dumps({"spec_path": spec}))
                hooks.append({"name": f"evil{i}", "kind": "formal_spec", "command": "true", "covers": ["e.py"],
                              "trace_config": f".factonio/formal/evil{i}.json"})
            hooks.append({"name": "abs-trace", "kind": "formal_spec", "command": "true", "covers": ["e.py"],
                          "trace_config": str(repo / ".factonio" / "formal" / "trace.json")})
            entries, _ = _discover_formal_contract_paths(repo, hooks)
            self.assertEqual([e[3] for e in entries], [None] * 5)
            self._add_hooks(repo, *hooks)
            contract = self._contract(
                spawn_build_card("acme/svc", "acme-svc-u3", "Unit", "Do it.", session_id="s")["task_id"]
            )
            for i in range(4):
                self.assertIn(f"- Formal spec `evil{i}` covers `e.py`; trace config `.factonio/formal/evil{i}.json`\n",
                              contract)
            self.assertIn("- Formal spec `abs-trace` covers `e.py`\n", contract)
            for needle in ("passwd", "shadow", "x.qnt", "a\\b"):
                self.assertNotIn(needle, contract)


_BB_VALID_HOOKS: list[dict[str, Any]] = [
    {"name": "unit", "kind": "static_check", "command": "true"},
    {"name": "pixels", "kind": "visual_diff", "command": "true", "optional": True},
    {"name": "no-kind", "command": "true"},
    {"name": "none-kind", "kind": None, "command": "true"},
    {"name": "holdout-runner", "kind": "custom", "command": "true"},
]


_BB_DECLARED_LINE = (
    "- Declared hooks: `unit` (static_check, required), `pixels` (visual_diff, optional), "
    "`no-kind` (custom, required), `none-kind` (custom, required), `holdout-runner` (custom, required)\n"
)


_BAD_TOKENS: list[Any] = [
    "sur\ud800rogate", "lo\udfffw", "bidi\u2066evil\u2069", "rtl\u202eevil", "zw\u200bsp", "\ufeffbom",
    "new\nline", "nul\x00byte", "nel\x85c1", "ls\u2028sep", "ps\u2029sep", "bt`inject", "", "   ",
    "o" * 1025, 123, 0, False, True, [], {}, ["x"], {"a": 1},
]


def _bad_hooks() -> list[dict[str, Any]]:
    hooks = [{"name": bad, "kind": "static_check", "command": "true"} for bad in _BAD_TOKENS]
    hooks += [{"name": f"badkind{i}", "kind": bad, "command": "true"} for i, bad in enumerate(_BAD_TOKENS)]
    return hooks


def _set_manifest_hooks(repo: Path, hooks: list[dict[str, Any]]) -> None:
    """Replace the manifest hooks; `ensure_ascii` writes lone surrogates as JSON ``\\ud800`` escapes."""
    path = repo / ".factonio" / "harness.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["hooks"] = hooks
    path.write_text(json.dumps(manifest, ensure_ascii=True), encoding="utf-8")


def _task_body(task_id: str) -> str:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        task = kb.get_task(conn, task_id)
    assert task is not None
    return task.body or ""


def _assert_inline_clean(case: unittest.TestCase, text: str) -> None:
    case.assertFalse(any(0xD800 <= ord(ch) <= 0xDFFF for ch in text))
    for needle in ("rogate", "evil", "zw\u200b", "\ufeff", "bom", "new\nline", "\x00", "\x85", "\u2028", "\u2029",
                   "inject", "o" * 1025, "`123`", "`0`", "`False`", "`True`", "`[]`", "`{}`", "badkind"):
        case.assertNotIn(needle, text)


class TestBlackboxHarnessHookSanitization(unittest.TestCase):
    """Black-Box `## Repo Verification Harness` hook metadata is inline-safe and fail-closed in every mode."""

    TWO_VENDORS = ["anthropic/claude-opus-4-6", "openai/gpt-5"]

    def _repo(self, home: Path, hooks: list[dict[str, Any]]) -> tuple[Path, str]:
        from factonio.harness import bootstrap_verify_harness
        from factonio.repos import add_repo

        repo = _make_repo(home)
        add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False)
        bootstrap_verify_harness("acme/svc", hooks=[{"name": "unit", "kind": "static_check", "command": "true"}])
        _set_manifest_hooks(repo, hooks)
        _git(repo, "checkout", "-q", "-b", "feat/x")
        return repo, _commit_all(repo, "harness")

    def _spawn_all_modes(self, sha: str) -> list[tuple[str, dict[str, Any]]]:
        from factonio.orchestrator import spawn_verification_pair

        local = {"branch": "feat/x", "base_branch": "main", "head_sha": sha}
        high = {"rigor": "high", "panel_models": self.TWO_VENDORS}
        return [
            ("standard-pr", spawn_verification_pair("acme/svc", "acme-svc-bb1", 1, session_id="s")),
            ("standard-local", spawn_verification_pair("acme/svc", "acme-svc-bb2", session_id="s", **local)),
            ("high-pr", spawn_verification_pair("acme/svc", "acme-svc-bb3", 2, session_id="s", **high)),
            ("high-local", spawn_verification_pair("acme/svc", "acme-svc-bb4", session_id="s", **local, **high)),
        ]

    @staticmethod
    def _lanes(res: dict[str, Any]) -> list[tuple[str, str]]:
        lanes = (res.get("panel") or {}).get("lanes") or [res]
        return [(lane["verify_code_task_id"], lane["verify_behavior_task_id"]) for lane in lanes]

    def test_malformed_hooks_drop_and_valid_siblings_keep_exact_format_in_all_modes(self):
        from factonio.orchestrator import _format_harness_section

        with isolated_hermes_home(stores=True) as home:
            repo, sha = self._repo(home, [*_BB_VALID_HOOKS[:2], *_bad_hooks(), *_BB_VALID_HOOKS[2:]])
            section = _format_harness_section(repo)
            self.assertIn(_BB_DECLARED_LINE, section)
            _assert_inline_clean(self, section)
            for mode, res in self._spawn_all_modes(sha):
                lanes = self._lanes(res)
                self.assertEqual(len(lanes), 2 if mode.startswith("high") else 1, mode)
                for diff_id, bb_id in lanes:
                    with self.subTest(mode=mode, card=bb_id):
                        bb_body, diff_body = _task_body(bb_id), _task_body(diff_id)
                        self.assertIn("## Repo Verification Harness", bb_body)
                        self.assertIn(_BB_DECLARED_LINE, bb_body)
                        self.assertEqual(bb_body.count("- Declared hooks:"), 1)
                        _assert_inline_clean(self, bb_body)
                        self.assertNotIn("Repo Verification Harness", diff_body)
                        self.assertNotIn(".factonio", diff_body)

    def test_all_malformed_hooks_keep_section_but_omit_declared_hooks_in_all_modes(self):
        from factonio.orchestrator import _format_harness_section

        with isolated_hermes_home(stores=True) as home:
            repo, sha = self._repo(home, _bad_hooks())
            section = _format_harness_section(repo)
            self.assertIn("## Repo Verification Harness", section)
            self.assertNotIn("- Declared hooks:", section)
            for mode, res in self._spawn_all_modes(sha):
                self.assertTrue(res["harness_present"], mode)
                for _diff_id, bb_id in self._lanes(res):
                    with self.subTest(mode=mode, card=bb_id):
                        bb_body = _task_body(bb_id)
                        self.assertIn("## Repo Verification Harness", bb_body)
                        self.assertIn(str(repo / ".factonio" / "verify.md"), bb_body)
                        self.assertNotIn("- Declared hooks:", bb_body)
                        _assert_inline_clean(self, bb_body)

    def test_harness_section_validates_paths_and_skips_non_dict_hooks(self):
        from factonio.orchestrator import _format_harness_section

        info = {"present": True, "verify_md": "/r/holdout/.factonio/verify.md", "harness_json": "/r/.factonio/h.json",
                "hooks": ["not-a-hook", 7, None, ["x"], {"name": "ok", "kind": "custom"}]}
        with mock.patch("factonio.orchestrator.discover_harness", return_value=info):
            section = _format_harness_section("/r")
            self.assertIn("- Playbook: `/r/holdout/.factonio/verify.md` (`.factonio/verify.md`)\n", section)
            self.assertIn("- Manifest: `/r/.factonio/h.json` (`.factonio/harness.json`)\n", section)
            self.assertIn("- Declared hooks: `ok` (custom, required)\n", section)
        for bad in ("/r/a`b/h.json", "/r/\ud800/h.json", "/r/\u202e/h.json", 5, ""):
            with self.subTest(manifest=ascii(bad)), mock.patch(
                "factonio.orchestrator.discover_harness", return_value={**info, "harness_json": bad}
            ):
                section = _format_harness_section("/r")
                self.assertIn("## Repo Verification Harness", section)
                self.assertNotIn("- Manifest:", section)
            with self.subTest(playbook=ascii(bad)), mock.patch(
                "factonio.orchestrator.discover_harness", return_value={**info, "verify_md": bad}
            ):
                self.assertEqual(_format_harness_section("/r"), "")

    def test_hooks_line_token_classes_and_holdout_policy(self):
        from factonio.orchestrator import _contract_hooks_line, _safe_inline_token

        for bad in _BAD_TOKENS:
            with self.subTest(value=ascii(bad)):
                self.assertIsNone(_safe_inline_token(bad))
        self.assertEqual(_safe_inline_token("o" * 1024), "o" * 1024)
        self.assertEqual(_safe_inline_token("holdout/x"), "holdout/x")
        hooks: list[Any] = ["str", 1, None, {"name": "holdout-a"}, {"name": "b", "kind": None}]
        self.assertEqual(_contract_hooks_line(hooks), "- Declared hooks: `b` (custom, required)")
        self.assertEqual(_contract_hooks_line(hooks, forbid_holdout=False),
                         "- Declared hooks: `holdout-a` (custom, required), `b` (custom, required)")
        self.assertIsNone(_contract_hooks_line(_bad_hooks(), forbid_holdout=False))
        self.assertIsNone(_contract_hooks_line([]))


class TestNonStringFormalSpecNames(unittest.TestCase):
    """A schema-invalid non-string `formal_spec` name is never coerced into a rendered name."""

    _NAMES: list[Any] = [123, True, ["x"], {"a": 1}, None]

    def _repo(self, home: Path) -> Path:
        repo = TestImplementationVerificationContract._formal_repo(home)
        _write(repo, ".factonio/formal/trace2.json", json.dumps({"spec_path": ".factonio/formal/extra.tla"}))
        return repo

    def _hooks(self) -> list[dict[str, Any]]:
        return [{"name": n, "kind": "formal_spec", "command": "true", "covers": ["src/*.py"],
                 "trace_config": ".factonio/formal/trace2.json"} for n in self._NAMES]

    def test_discovery_rejects_non_string_names_without_masking_models(self):
        from factonio.orchestrator import _discover_formal_contract_paths

        with isolated_hermes_home(stores=True) as home:
            repo = self._repo(home)
            entries, extra = _discover_formal_contract_paths(repo, self._hooks())
            self.assertEqual([e[0] for e in entries], [""] * len(self._NAMES))
            self.assertEqual({e[3] for e in entries}, {".factonio/formal/extra.tla"})
            self.assertEqual(extra, [".factonio/formal/extra.tla", ".factonio/formal/model.qnt"])
            named = [{"name": "real", "kind": "formal_spec", "covers": ["a.py"],
                      "trace_config": ".factonio/formal/trace2.json"}, *self._hooks()]
            self.assertEqual(_discover_formal_contract_paths(repo, named)[1], [".factonio/formal/model.qnt"])

    def test_impl_and_quick_cards_never_render_coerced_formal_names(self):
        from factonio.orchestrator import spawn_build_card, start_workstream

        with isolated_hermes_home(stores=True) as home:
            repo = self._repo(home)
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["hooks"].extend(self._hooks())
            path.write_text(json.dumps(manifest), encoding="utf-8")
            impl = spawn_build_card("acme/svc", "acme-svc-fn1", "Unit", "Do it.", session_id="s")
            quick = start_workstream("acme/svc", "Fix typo", mode="quick", session_id="s")
            direct = start_workstream("acme/svc", "Fix the CLI", skip_define=True, session_id="s")
            for task_id in (impl["task_id"], quick["task_id"], direct["task_id"]):
                body = _task_body(task_id)
                contract = body[body.index("## Repo Verification Contract"):body.index("trace replay all pass.")]
                self.assertIn("- Formal spec `consensus-formal` covers `svc/*.py`, `api/server.py`", contract)
                self.assertIn("- Formal models: `.factonio/formal/extra.tla`\n", contract)
                self.assertEqual(contract.count("- Formal spec "), 1)
                for needle in ("`123`", "`True`", "['x']", "{'a': 1}", "`None`", "src/*.py"):
                    self.assertNotIn(needle, contract)


# -- `harness/` package: facade parity, call-time seam resolution and alternate package roots ----------

SUBMODULES = ("schema", "markdown", "runtime", "detect", "read_only_probes", "loosening", "check", "mechanical_checks", "mechanical_verify", "prove",
              "audit", "approval", "reports", "work_root", "dep_policy", "dep_snapshot", "storage", "journey_receipt", "journey_acceptance",
              "stateful_core", "formal_starter", "gaps", "flags", "o11y_starter", "arch_starter", "structure_starter", "journey_eval", "failure_log", "checked_directory")


PUBLIC = (
    "CODE_HEALTH_META_KEYS", "DEFAULT_HOOK_TIMEOUT", "EXTRA_SECTIONS", "FORMAL_SPEC_META_KEYS",
    "FORMAL_SPEC_OPTIONAL_META_KEYS", "HARNESS_DIR_NAME", "HARNESS_JSON_NAME", "HARNESS_SCHEMA_VERSION", "HOOK_KINDS",
    "HOOK_META_KEYS", "MECHANICAL_CHECKS_MAX_ENTRIES", "MAX_DEPTH", "MAX_FILE_BYTES", "MAX_OUTPUT_CHARS", "MAX_SCAN_FILES",
    "MUTATION_META_KEYS", "MUTATION_PROOF_KEYS", "PHASE_KEYS", "REQUIRED_SECTIONS", "SCAN_EXTS",
    "SCHEMA_MIGRATION_HINT", "SENSITIVITY_PROBE_KEYS", "SKIP_DIRS", "SOURCE_EXTS", "VERIFY_MD_NAME",
    "VISUAL_META_KEYS", "audit_harness", "audit_stateful_core", "gap_report", "bootstrap_verify_harness", "check_formal_specs_at_commit", "check_harness",
    "classify_harness_drift", "detect_harness_gate_loosening", "detect_repo_profile", "discover_harness",
    "effective_hooks_and_phases", "glob_matches", "prove_probe_sensitivity", "prove_red_before_green",
    "render_verify_md", "resolve_holdout_scope", "resolve_parallel_hooks", "run_mechanical_checks", "walk_scenarios", "run_read_only_probes",
    "run_harness_hooks", "run_mechanical_verify_local", "show_harness", "split_sections", "summarize_harness_readonly",
    "summarize_hook_results", "validate_hooks", "validate_sensitivity_probes",
    "verify_formal_trace", "verify_formal_model", "DEFAULT_SETUP_TIMEOUT", "MAX_SETUP_TIMEOUT", "normalize_setup_receipt",
    "validate_setup_command", "validate_setup_timeout", "SUPPORTED_HARNESS_SCHEMA_VERSIONS", "SUPPORTED_RUNTIME_RUNNERS", "V3_MANIFEST_KEYS", "V3_ONLY_MANIFEST_KEYS", "migrate_harness", "migrate_manifest", "normalize_setup_steps", "resolve_cache_env", "run_setup_steps", "setup_with_dep_cache", "storage_diagnostics", "validate_runtime", "validate_setup_steps", "validate_watched_files", "watched_file_matches", "canonical_report", "evaluate_report", "report_loosening", "harness_env", "harness_setup", "list_journeys", "CACHE_SLOTS", "INUSE_LOCK", "cache_root_path", "effective_stack_metadata", "fchmod_nofollow", "remove_temp_dir", "DEFAULT_STARTER_NAME", "DEFAULT_STARTER_BACKEND", "EMITTER_EXT", "FORMAL_STARTER_STACKS", "FORMAL_STARTER_BACKENDS", "render_formal_starter", "scaffold_formal_starter", "O11Y_STARTER_STACKS", "scaffold_o11y_starter", "scaffold_flag_starter", "ARCH_STARTER_STACKS", "scaffold_arch_starter", "scaffold_structure_starter",
)


# Legacy private name on the facade -> (submodule, public name it aliases).
LEGACY_PRIVATE = {
    "_ARCHITECTURE_TEMPLATE": ("prove", "ARCHITECTURE_TEMPLATE"), "_GATE_LIST_KEYS": ("schema", "GATE_LIST_KEYS"),
    "_HOOK_LINE_RE": ("markdown", "HOOK_LINE_RE"),
    "_MAX_LIVE_SCAN": ("schema", "MAX_LIVE_SCAN"), "_TEST_DIRS": ("schema", "TEST_DIRS"),
    "_any_match": ("schema", "any_match"), "_changed_files": ("runtime", "changed_files"),
    "_committed_blob_mismatches": ("loosening", "committed_blob_mismatches"),
    "_concrete_prefix_match": ("schema", "concrete_prefix_match"),
    "_could_prefix_match": ("schema", "could_prefix_match"), "_read_only_probe_files": ("read_only_probes", "read_only_probe_files"),
    "_feature_map_errors": ("schema", "feature_map_errors"),
    "_frozen_baseline_changes": ("loosening", "frozen_baseline_changes"),
    "_git_blob_oid": ("loosening", "git_blob_oid"), "_git_ro": ("runtime", "git_ro_default"),
    "_is_ci_verification_command": ("detect", "is_ci_verification_command"),
    "_list_repo_files": ("runtime", "list_repo_files"), "_live_symlinks": ("loosening", "live_symlinks"),
    "_live_walk_exposes": ("loosening", "live_walk_exposes"), "_merge_gate": ("loosening", "merge_gate"),
    "_mutation_loosening": ("loosening", "mutation_loosening"), "_parse_md_hooks": ("markdown", "parse_md_hooks"),
    "_phases_for": ("detect", "phases_for"), "_remove_temp_dir": ("mechanical_checks", "remove_temp_dir"),
    "_run_command": ("runtime", "run_command_default"), "_run_doctor": ("runtime", "run_doctor_default"),
    "_snapshot_probe_state": ("read_only_probes", "snapshot_probe_state"), "_snapshot_tree": ("runtime", "snapshot_tree"),
    "_toolchain_prober": ("prove", "toolchain_prober"), "_unchecked_gate": ("schema", "unchecked_gate"),
    "_visual_hook_loosening": ("loosening", "visual_hook_loosening"), "_walk_files": ("runtime", "walk_files"),
}


# Seams the submodules must read from the facade at call time (never through a direct import or global).
SEAMS = ("_git_ro", "_run_command", "_run_doctor", "_toolchain_prober", "_phases_for", "_ARCHITECTURE_TEMPLATE",
         "_MAX_LIVE_SCAN", "run_git", "shutil", "subprocess")


SEAM_TARGETS = {LEGACY_PRIVATE[s][1] for s in SEAMS if s in LEGACY_PRIVATE}


def _completed(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["git"], 0, stdout, "")


class TestFacadeParity(unittest.TestCase):
    def test_public_names_and_all(self):
        from factonio import harness

        self.assertEqual(sorted(harness.__all__), sorted(PUBLIC))
        for name in PUBLIC:
            self.assertTrue(hasattr(harness, name), name)

    def test_legacy_private_names_alias_their_submodule_definitions(self):
        from factonio import harness

        self.assertEqual(len(LEGACY_PRIVATE), 32)
        for name, (sub, target) in LEGACY_PRIVATE.items():
            module = importlib.import_module(f"factonio.harness.{sub}")
            self.assertIs(getattr(harness, name), getattr(module, target), name)

    def test_reexports_are_the_source_objects(self):
        from factonio import harness; from factonio.foundation import git_cli, vocabulary

        self.assertIs(harness.HOOK_KINDS, vocabulary.HOOK_KINDS)
        self.assertIs(harness.run_git, git_cli.run_git)
        self.assertIs(harness.shutil, importlib.import_module("shutil"))
        self.assertIs(harness.subprocess, subprocess)
        self.assertEqual(sorted(p.stem for p in (PLUGIN_ROOT / "src/factonio/harness").glob("*.py")),
                         sorted((*SUBMODULES, "__init__", "profiles")))
        self.assertFalse((PLUGIN_ROOT / "harness.py").exists())

    def test_architecture_template_resolves_from_the_package(self):
        from factonio import harness

        expected = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates" / "python_architecture_invariants.py"
        self.assertEqual(harness._ARCHITECTURE_TEMPLATE, expected.resolve())
        self.assertTrue(harness._ARCHITECTURE_TEMPLATE.is_file())


class TestSeamsResolveAtCallTime(unittest.TestCase):
    def test_git_ro_seam_reaches_every_submodule(self):
        from factonio import harness
        from factonio.harness import read_only_probes, runtime

        sha = "a" * 40
        with mock.patch.object(harness, "_git_ro", return_value=_completed(sha)) as probe:
            self.assertEqual(runtime.head_commit(Path("/nonexistent")), sha)
            self.assertIsNone(read_only_probes.snapshot_probe_state(Path("/nonexistent"), [], True)["git_status"])
        self.assertEqual(probe.call_count, 2 + len(read_only_probes._GIT_STATE_PROBES) + 1)

    def test_run_command_seam_reaches_run_doctor(self):
        from factonio import harness

        fake = {"ok": True, "exit_code": 0}
        with mock.patch.object(harness, "_run_command", return_value=fake) as run:
            res = harness._run_doctor(Path("/nonexistent"), ["true", "false"], 5)
        self.assertEqual(res, {"ok": True, "ran": 2, "results": [fake, fake]})
        self.assertEqual(run.call_count, 2)

    def test_max_live_scan_and_shutil_seams(self):
        from factonio import harness
        from factonio.harness import read_only_probes, runtime

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a.txt", "b.txt", "c.txt"):
                (root / name).write_text("x", encoding="utf-8")
            self.assertEqual(read_only_probes.watched_files(root, ["*.txt"]), ({"a.txt", "b.txt", "c.txt"}, False))
            with mock.patch.object(harness, "_MAX_LIVE_SCAN", 1):
                self.assertTrue(read_only_probes.watched_files(root, ["*.txt"])[1])
            (root / "d").mkdir()
            fake_shutil = types.SimpleNamespace(rmtree=mock.Mock())
            with mock.patch.object(harness, "shutil", fake_shutil):
                runtime.remove_path(root / "d")
            fake_shutil.rmtree.assert_called_once_with(root / "d")
            self.assertTrue((root / "d").is_dir())

    def test_submodules_never_bind_a_seam_directly(self):
        """Every seam use inside a function body goes through `facade()`; no submodule imports a seam default."""
        offenders = []
        for sub in SUBMODULES:
            tree = ast.parse((PLUGIN_ROOT / "src/factonio/harness" / f"{sub}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    offenders += [f"{sub}: imports {a.name}" for a in node.names if a.name in SEAM_TARGETS]
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for stmt in node.body:
                        offenders += [f"{sub}.{node.name}: bare {n.id}" for n in ast.walk(stmt)
                                      if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                                      and (n.id in SEAMS or n.id in SEAM_TARGETS)]
        self.assertEqual(offenders, [])


class TestAlternatePackageRoot(unittest.TestCase):
    def test_facade_follows_the_package_it_was_imported_under(self):
        pkg_name = "_factonio_facade_probe"
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(PLUGIN_ROOT / "src" / "factonio")]
        sys.modules[pkg_name] = pkg
        try:
            alt = importlib.import_module(f"{pkg_name}.harness")
            from factonio import harness

            self.assertIsNot(alt, harness)
            self.assertIs(alt.runtime.facade(), alt)
            sha = "b" * 40
            with mock.patch.object(alt, "_git_ro", return_value=_completed(sha)):
                self.assertEqual(alt.runtime.head_commit(Path("/nonexistent")), sha)
        finally:
            for name in [m for m in sys.modules if m == pkg_name or m.startswith(pkg_name + ".")]:
                del sys.modules[name]


if __name__ == "__main__":
    unittest.main()
