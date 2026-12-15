"""Stack profiles & capabilities, ratcheted scaffolding, the `code_health` hook contract and
`tools/code_health_check.py`, the architecture template CLI, and the verify-blackbox executable-script allowlist."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import start_approval_stub
from tests.test_verify_harness import _commit_all, _git, _index_fingerprint, _make_repo, _write

setUpModule = start_approval_stub

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import profiles as hp  # noqa: E402

CATEGORIES = {"typecheckers", "db_schemas", "architecture_linters", "property_frameworks", "code_health_tools",
              "formal_verifiers", "mutation_tools", "linters", "test_runners", "tracing_sdks"}
LEGACY_PROFILE_KEYS = {"repo_path", "stack", "manifests", "entrypoints", "workflows", "ci_commands", "commands",
                       "routes", "route_sources", "cli_commands", "cli_sources", "source_files", "files_scanned",
                       "truncated"}


def _load_path(name: str, rel: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


code_health = _load_path("_code_health_check", "tools/code_health_check.py")
arch_template = _load_path("_architecture_template", "src/factonio/harness/templates/python_architecture_invariants.py")


def _cap(profile: dict[str, Any], category: str, name: str) -> dict[str, Any]:
    return next(e for e in profile["capabilities"][category] if e["name"] == name)


def _names(profile: dict[str, Any], category: str) -> list[str]:
    return [e["name"] for e in profile["capabilities"][category]]


@contextlib.contextmanager
def _which(found: bool) -> Iterator[None]:
    with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}" if found else None):
        yield


def _new_repo(root: Path, files: dict[str, str], name: str = "repo") -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    for rel, text in files.items():
        _write(repo, rel, text)
    _commit_all(repo, "initial")
    return repo


JS_HOOKS = ("lint-js", "typecheck-js", "tests-js", "code-health-js", "architecture-js", "property-tests-js")
# The JS/TS starters of a repository with adopted dependency-cruiser rules and no root known-violations baseline.
JS_ADOPTED_DEPCRUISE_STARTERS = ("crap_check.py", "depcruise_to_sarif.py", "oxlint-complexity.json", "oxlintrc.json")
DEPCRUISE_JSON = "build/factonio/depcruise.json"
DEPCRUISE_SARIF = f" && python3 .factonio/depcruise_to_sarif.py {DEPCRUISE_JSON} build/factonio/architecture-js.sarif"
ARCH_PY_SARIF = "build/factonio/architecture-python.sarif"
ARCH_PY_CMD = f"mkdir -p build/factonio && python3 .factonio/architecture_check.py --sarif {ARCH_PY_SARIF}"
TEMPLATES = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates"
OXLINT = next((str(p) for p in (PLUGIN_ROOT / "node_modules" / ".bin" / "oxlint",) if p.is_file()),
              shutil.which("oxlint"))
JS_FILES = {
    "package.json": json.dumps({"name": "web", "scripts": {"test": "node --test"},
                                "devDependencies": {"fast-check": "^3", "dependency-cruiser": "^16", "typescript": "^5"}}),
    "tsconfig.json": "{}", ".dependency-cruiser.js": "module.exports = {};\n", "src/index.ts": "export const x = 1;\n",
}
GO_FILES = {
    "go.mod": "module example.com/svc\n\ngo 1.22\n\nrequire pgregory.net/rapid v1.1.0\n",
    ".golangci.yml": "linters:\n  enable:\n    - depguard\n", "main.go": "package main\n\nfunc main() {}\n",
    "main_test.go": "package main\n\nimport \"testing\"\n\nfunc FuzzParse(f *testing.F) {}\n",
}
# Go starters planned when the repository's golangci config already enables depguard (`GO_FILES`, `NATIVE_REPOS`).
GO_ADOPTED_STARTERS = [".factonio/crap_check.py", ".factonio/golangci-complexity.yml"]
# `harness init`'s schema-v4 `toolkit` for the fixtures below (`generic`: no Top-4 stack, no `toolkit` key).
INIT_TOOLKITS: dict[str, Any] = {
    "js_ts": {"adopted": ["dependency-cruiser", "fast-check", "tsc"],
              "recommended": ["bun-test", "oxlint", "stryker", "tsrs", "vitest"]},
    "go": {"adopted": ["depguard", "go-fuzz", "go-vet", "golangci-lint", "rapid"],
           "recommended": ["gcov2lcov", "gocyclo", "gotestsum", "gremlins"]},
    "rust": {"adopted": ["cargo-check", "proptest", "rust-workspace"],
             "recommended": ["cargo-clippy", "cargo-deny", "cargo-llvm-cov", "cargo-mutants", "clippy-sarif"]},
}
RUST_FILES = {
    "Cargo.toml": "[workspace]\nmembers = [\"core\"]\n\n[dev-dependencies]\nproptest = \"1\"\n",
    "core/src/lib.rs": "pub fn f() {}\n",
}
RUST_STARTERS = ("clippy.toml", "crap_check.py", "deny.toml")
RUST_STARTER_PATHS = [f".factonio/{n}" for n in RUST_STARTERS]
LEGACY_PY = {
    "pyproject.toml": "[project]\nname = \"legacy\"\n",
    "pkg/__init__.py": "", "pkg/a.py": "from . import b\n", "pkg/b.py": "from . import a\n",
    "pkg/domain.py": "import subprocess\n\ndef f():\n    return subprocess\n",
    "tests/test_x.py": "import unittest\n",
}


PY_STARTER = {"pyproject.toml": "[project]\nname = \"p\"\n", "app/core.py": "x = 1\n",
              "tests/test_architecture_invariants.py": "import unittest\n"}
CRAP_TEMPLATE = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates" / "crap_check.py"
_B = "mkdir -p build/factonio && "
PY_STARTER_HOOKS: dict[str, dict[str, Any]] = {
    "lint-python": {"kind": "static_check", "optional": True, "command": _B + "uvx ruff check --output-format sarif "
                    "--output-file build/factonio/ruff.sarif .",
                    "report": {"parser": "sarif", "path": "build/factonio/ruff.sarif"}},
    "typecheck-python": {"kind": "static_check", "optional": True, "command": "uvx mypy ."},
    "tests-python": {"kind": "custom", "optional": True, "exclusive": True, "command": _B + "rm -f build/factonio/coverage-python.json "
                     "&& python3 -m coverage run -m pytest --junitxml=build/factonio/junit.xml && python3 -m coverage "
                     "json -o build/factonio/coverage.json && cp build/factonio/coverage.json "
                     "build/factonio/coverage-python.json",
                     "report": {"parser": "coverage_py", "path": "build/factonio/coverage.json"}},
    "code-health-python": {"kind": "code_health", "optional": True, "max_crap": 10, "changed_only": True,
                           "command": _B + "uvx ruff check --select C901 --config 'lint.mccabe.max-complexity=0' "
                           "--output-format sarif --output-file build/factonio/complexity-python.sarif --exit-zero . "
                           "&& test -f build/factonio/coverage-python.json && python3 .factonio/crap_check.py "
                           "--complexity build/factonio/complexity-python.sarif --coverage-json "
                           "build/factonio/coverage-python.json --out build/factonio/code-health-python.json",
                           "report": {"parser": "code_health", "path": "build/factonio/code-health-python.json"}},
}


def _python_starters(result: dict[str, Any]) -> tuple[bool, dict[str, dict[str, Any]]]:
    """The Python starter hooks of an init ``result`` without descriptions or normalized report thresholds, plus the
    hook-order facts: no jscpd ``code-health`` and ``tests-python`` before ``code-health-python``."""
    names = [h["name"] for h in result["manifest"]["hooks"]]
    hooks = {h["name"]: {k: v for k, v in h.items() if k not in ("name", "description")}
             for h in result["manifest"]["hooks"] if h["name"] in PY_STARTER_HOOKS}
    for hook in hooks.values():
        if "report" in hook:
            hook["report"] = {k: hook["report"][k] for k in ("parser", "path")}
    return "code-health" not in names and names.index("tests-python") < names.index("code-health-python"), hooks


class TestStackProfilesAndCapabilities(unittest.TestCase):
    def _profile(self, files: dict[str, str], *, found: bool = True) -> dict[str, Any]:
        from factonio.harness import detect_repo_profile

        with isolated_hermes_home() as home, _which(found):
            return detect_repo_profile(_new_repo(home, files))

    def test_python_profile_keeps_legacy_keys_and_detects_configured_tools(self):
        profile = self._profile({
            "pyproject.toml": "[project]\nname = \"p\"\ndependencies = [\"hypothesis>=6\", \"import-linter\"]\n\n"
                              "[tool.mypy]\nstrict = true\n",
            "app/core.py": "x = 1\n", "alembic.ini": "[alembic]\n", "migrations/001_init.sql": "CREATE TABLE t();\n",
            "tests/test_architecture_invariants.py": "", "spec.qnt": "module m {}\n",
        })
        self.assertTrue(LEGACY_PROFILE_KEYS <= set(profile))
        self.assertEqual(profile["stack_profiles"], ["python"])
        self.assertEqual(set(profile["capabilities"]), CATEGORIES)
        mypy = _cap(profile, "typecheckers", "mypy")
        self.assertEqual(set(mypy), {"name", "stack", "configured", "installed", "command", "paths"})
        self.assertEqual((mypy["stack"], mypy["configured"], mypy["installed"]), ("python", True, True))
        self.assertTrue(_cap(profile, "property_frameworks", "hypothesis")["configured"])
        self.assertTrue(_cap(profile, "architecture_linters", "import-linter")["configured"])
        self.assertEqual(_cap(profile, "architecture_linters", "python-ast-invariants")["paths"],
                         ["tests/test_architecture_invariants.py"])
        self.assertEqual(_cap(profile, "db_schemas", "alembic")["paths"], ["alembic.ini"])
        self.assertEqual(_cap(profile, "db_schemas", "sql-migrations")["paths"], ["migrations/001_init.sql"])
        self.assertTrue(_cap(profile, "formal_verifiers", "quint")["configured"])
        for entries in profile["capabilities"].values():
            self.assertEqual([e["name"] for e in entries], sorted(e["name"] for e in entries))
        self.assertNotIn("tsc", _names(profile, "typecheckers"))

    def test_tracing_sdks_read_every_root_requirements_file_and_stay_out_of_the_toolkit(self):
        from factonio.harness.profiles import toolkit_metadata

        profile = self._profile({"requirements-dev.txt": "opentelemetry-sdk==1.2\n", "requirements.txt": "flask\n",
                                 "app/core.py": "x = 1\n", "sub/requirements.txt": "opentelemetry-api\n"})
        self.assertEqual([(e["name"], e["configured"], e["installed"]) for e in profile["capabilities"]["tracing_sdks"]],
                         [("opentelemetry-python", True, False)])
        self.assertNotIn("opentelemetry-python", str(toolkit_metadata(profile)))
        nested = self._profile({"requirements.txt": "flask\n", "app/core.py": "x = 1\n",
                                "sub/requirements-dev.txt": "opentelemetry-api\n"})
        self.assertEqual(nested["capabilities"]["tracing_sdks"], [])

    def test_tracing_sdks_from_any_poetry_group_legacy_dev_dependencies_or_a_lone_root_requirements_file_open_an_o11y_gap(self):
        poetry = ("[tool.poetry]\nname = \"p\"\n\n[tool.poetry.dependencies]\npython = \"^3.11\"\n\n"
                  "[tool.poetry.group.observability.dependencies]\nopentelemetry-sdk = \"^1.39.1\"\n")
        legacy_poetry = ("[tool.poetry]\nname = \"p\"\n\n[tool.poetry.dependencies]\npython = \"^3.11\"\n\n"
                         "[tool.poetry.dev-dependencies]\nopentelemetry-sdk = \"^1.39.1\"\n")
        for files, manifests in (({"pyproject.toml": poetry}, ["pyproject.toml"]),
                                 ({"pyproject.toml": legacy_poetry}, ["pyproject.toml"]),
                                 ({"requirements-observability.txt": "opentelemetry-sdk>=1.20\n"},
                                  ["requirements-observability.txt"])):
            with self.subTest(files=sorted(files)):
                profile = self._profile(files)
                self.assertEqual((profile["stack"], profile["manifests"], profile["stack_profiles"]),
                                 (["python"], manifests, ["python"]))
                self.assertEqual([e["name"] for e in profile["capabilities"]["tracing_sdks"]], ["opentelemetry-python"])
                self.assertEqual(self._o11y(profile), ("gap", ["adopt", "scaffold", "waive"]))
                self.assertEqual(self._o11y(profile, "off"), ("not_applicable", []))

    @staticmethod
    def _o11y(profile: dict[str, Any], o11y_check: str = "on") -> tuple[str, list[str]]:
        from factonio.harness.gaps import gap_report

        report = gap_report(hooks=[], stacks=profile["stack_profiles"], toolkits={},
                            capabilities=profile["capabilities"], waivers=[], unhonored=[],
                            stateful_core={"gaps": [], "waived": []}, storage_advisories=[],
                            harness_present=True, manifest_schema_version=4, opt_ins={"o11y_check": o11y_check})
        o11y = next(c for c in report["categories"] if c["category"] == "o11y_check")
        return o11y["status"], o11y["actions"]

    def test_python_tracing_sdk_names_match_under_pep503_normalization(self):
        poetry = "[tool.poetry]\nname = \"p\"\n\n[tool.poetry.{}]\nOpenTelemetry.Distro = \"*\"\n"
        for files in ({"requirements.txt": "OpenTelemetry_SDK==1.39.1\n"},
                      {"pyproject.toml": "[project]\nname = \"p\"\ndependencies = [\"opentelemetry.sdk>=1.20\"]\n"},
                      {"pyproject.toml": poetry.format("dependencies").replace("OpenTelemetry.Distro", "opentelemetry_api")},
                      {"pyproject.toml": poetry.format("dev-dependencies").replace("OpenTelemetry.Distro",
                                                                                   "\"OpenTelemetry.Distro\"")},
                      {"pyproject.toml": poetry.format("group.obs.dependencies").replace("OpenTelemetry.Distro",
                                                                                         "opentelemetry__sdk")}):
            with self.subTest(files=files):
                profile = self._profile(files)
                self.assertEqual([e["name"] for e in profile["capabilities"]["tracing_sdks"]], ["opentelemetry-python"])
                self.assertEqual(self._o11y(profile), ("gap", ["adopt", "scaffold", "waive"]))
        exporter = self._profile({"requirements.txt": "OpenTelemetry_Exporter.OTLP==1\n"})
        self.assertEqual((exporter["capabilities"]["tracing_sdks"], self._o11y(exporter)), ([], ("not_applicable", [])))

    def test_rust_tracing_sdk_resolves_cargo_package_renames(self):
        cargo = "[package]\nname = \"c\"\nversion = \"0.1.0\"\n\n[{}]\n{}\n"
        cases = (("dependencies", 'otel = { package = "opentelemetry", version = "0.27" }', True),
                 ("dependencies", 'opentelemetry = { package = "serde", version = "1" }', False),
                 ("dev-dependencies", 'otel-sdk = { package = "opentelemetry_sdk", version = "0.27" }', True),
                 ('target.\'cfg(unix)\'.dependencies', 'otel = { package = "tracing-opentelemetry" }', True),
                 ("dependencies", 'opentelemetry = { package = "", version = "0.27" }', True))
        for table, line, detected in cases:
            with self.subTest(line=line):
                profile = self._profile({"Cargo.toml": cargo.format(table, line), "src/lib.rs": "\n"})
                self.assertEqual(profile["stack_profiles"], ["rust"])
                self.assertEqual([e["name"] for e in profile["capabilities"]["tracing_sdks"]],
                                 ["opentelemetry-rust"] if detected else [])
                self.assertEqual(self._o11y(profile),
                                 ("gap", ["adopt", "scaffold", "waive"]) if detected else ("not_applicable", []))

    def test_js_ts_go_and_rust_profiles(self):
        js = self._profile(JS_FILES)
        self.assertEqual(js["stack_profiles"], ["js_ts"])
        self.assertTrue(_cap(js, "typecheckers", "tsc")["configured"])
        self.assertEqual(_cap(js, "architecture_linters", "dependency-cruiser")["paths"], [".dependency-cruiser.js"])
        self.assertTrue(_cap(js, "property_frameworks", "fast-check")["configured"])
        go = self._profile(GO_FILES)
        self.assertEqual(go["stack_profiles"], ["go"])
        for category, name in (("typecheckers", "go-vet"), ("architecture_linters", "depguard"),
                               ("property_frameworks", "go-fuzz"), ("property_frameworks", "rapid")):
            self.assertTrue(_cap(go, category, name)["configured"], name)
        rust = self._profile(RUST_FILES)
        self.assertEqual(rust["stack_profiles"], ["rust"])
        for category, name in (("architecture_linters", "rust-workspace"), ("property_frameworks", "proptest"),
                               ("typecheckers", "cargo-check")):
            self.assertTrue(_cap(rust, category, name)["configured"], name)

    def test_generic_fallback_and_any_stack_capabilities(self):
        profile = self._profile({"README.md": "# x\n", "prisma/schema.prisma": "model A {}\n",
                                 "supabase/migrations/1.sql": "select 1;\n", "model.tla": "---- MODULE m ----\n"},
                                found=False)
        self.assertEqual(profile["stack_profiles"], ["generic"])
        self.assertEqual(_names(profile, "db_schemas"), ["prisma", "supabase"])
        self.assertEqual(_names(profile, "formal_verifiers"), ["tlc"])
        self.assertEqual(profile["capabilities"]["typecheckers"], [])
        self.assertFalse(any(e["installed"] for entries in profile["capabilities"].values() for e in entries))

    def test_dedicated_formal_verifiers_are_adopted_only_from_repository_evidence(self):
        from factonio.harness.profiles import toolkit_metadata

        kani = self._profile({"Cargo.toml": "[package]\nname = \"k\"\n\n[package.metadata.kani.flags]\n"
                                            "default-unwind = \"8\"\n", "src/lib.rs": "pub fn f() {}\n",
                              "lean-toolchain": "leanprover/lean4:v4.20.0\n", "proofs/cbmc/Makefile": "all:\n"},
                             found=False)
        self.assertEqual([(e["name"], e["stack"], e["configured"], e["paths"])
                          for e in kani["capabilities"]["formal_verifiers"]],
                         [("cbmc", "any", True, ["proofs/cbmc/Makefile"]), ("kani", "rust", True, []),
                          ("lean4", "any", True, ["lean-toolchain"])])
        self.assertIn("kani", toolkit_metadata(kani)["rust"]["adopted"])
        bare = self._profile(RUST_FILES)
        self.assertEqual([(e["name"], e["configured"], e["installed"]) for e in bare["capabilities"]["formal_verifiers"]
                          if e["name"] in {"kani", "lean4", "cbmc"}],
                         [("cbmc", False, True), ("kani", False, True), ("lean4", False, True)])
        self.assertNotIn("kani", toolkit_metadata(bare)["rust"].get("adopted", []))

    def test_mixed_repository_matches_profiles_in_order(self):
        profile = self._profile({**JS_FILES, **GO_FILES, "pyproject.toml": "[project]\nname = \"m\"\n"})
        self.assertEqual(profile["stack_profiles"], ["python", "js_ts", "go"])

    def test_optional_hook_stacks_scaffold_only_optional_native_hooks(self):
        from factonio.harness import profiles as hp
        from factonio.harness import detect

        self.assertEqual(hp.OPTIONAL_HOOK_STACKS, ("jvm", "dotnet", "ruby", "php", "elixir", "cpp"))
        for legacy in ("TIER2_STACKS", "_TIER2_HOOKS", "_tier2_hooks"):
            self.assertFalse(hasattr(hp, legacy), legacy)
        for legacy in ("TIER2_STACKS", "profile_tier2_manifests", "tier2_capability_manifests"):
            self.assertFalse(hasattr(detect, legacy), legacy)
        hooks, planned = hp.scaffold_hooks_for_profile({"stack_profiles": list(hp.OPTIONAL_HOOK_STACKS)})
        self.assertEqual(planned, {})
        native = [h["name"] for h in hooks if h["name"] in {s[1] for s in hp._OPTIONAL_STACK_HOOKS}]
        self.assertEqual(native, ["lint-jvm", "property-tests-jvm", "tests-jvm", "format-dotnet", "property-tests-dotnet",
                                  "tests-dotnet", "lint-ruby", "tests-ruby", "typecheck-php", "tests-php", "lint-elixir",
                                  "typecheck-elixir", "tests-elixir", "lint-cpp", "tests-cpp"])
        self.assertTrue(all(h["optional"] for h in hooks))


def _hooks(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {h["name"]: h for h in result["manifest"]["hooks"]}


class TestScaffoldedBootstrap(unittest.TestCase):
    def test_legacy_python_repo_ratchets_existing_debt_and_rejects_new_violations(self):
        from factonio.harness import bootstrap_verify_harness, check_harness, reports

        with isolated_hermes_home() as home:
            repo = _new_repo(home, LEGACY_PY)
            res = bootstrap_verify_harness(str(repo), prove=True)
            self.assertTrue(res["ok"] and res["written"], res.get("error"))
            self.assertEqual(res["scaffolded_files"], [".factonio/architecture_baseline.json",
                                                       ".factonio/architecture_check.py", ".factonio/crap_check.py"])
            hooks = _hooks(res)
            arch_report = hooks["architecture"]["report"]
            self.assertEqual((hooks["architecture"]["command"], hooks["architecture"]["optional"], arch_report["parser"],
                              arch_report["path"]), (ARCH_PY_CMD, False, "sarif", ARCH_PY_SARIF))
            self.assertTrue(hooks["property-tests"]["optional"])
            self.assertNotIn("code-health", hooks)
            self.assertEqual({k: hooks["code-health-python"].get(k) for k in ("kind", "optional", "max_crap",
                                                                           "max_clone_percent", "changed_only")},
                             {"kind": "code_health", "optional": True, "max_crap": 10, "max_clone_percent": None,
                              "changed_only": True})
            baseline = json.loads((repo / ".factonio" / "architecture_baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(baseline["cycles"], [["pkg.a", "pkg.b"]])
            self.assertEqual(baseline["pure_core_io"], {"pkg.domain": ["subprocess"]})
            self.assertEqual((repo / ".factonio" / "architecture_check.py").read_bytes(),
                             (PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates" / "python_architecture_invariants.py").read_bytes())
            _commit_all(repo, "harness")
            self.assertTrue(check_harness(str(repo), run_hooks=True)["valid"])
            with mock.patch.dict(os.environ, {"FACTONIO_BASE_REF": "HEAD"}):
                ran = subprocess.run(["sh", "-c", hooks["architecture"]["command"]], cwd=repo, capture_output=True,
                                     timeout=60)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            config = reports.report_config(hooks["architecture"])
            assert config is not None
            gated = reports.gate_report(repo, config, timed_out=False)
            self.assertTrue(gated["ok"], gated)
            self.assertEqual((gated["metrics"]["error_count"], gated["metrics"]["suppressed_count"]), (0, 2))
            self.assertFalse((repo / ARCH_PY_SARIF).exists())

            _write(repo, "pkg/c.py", "from . import d\n")
            _write(repo, "pkg/d.py", "from . import c\n")
            chk = check_harness(str(repo), run_hooks=True)
            self.assertIn("Required hook 'architecture' failed", chk["errors"])
            arch = next(r for r in chk["hook_results"]["results"] if r["name"] == "architecture")
            self.assertIn("new import cycle: pkg.c -> pkg.d", arch["stdout"])
            (repo / "pkg" / "c.py").unlink()
            (repo / "pkg" / "d.py").unlink()
            _write(repo, "pkg/domain.py", "import subprocess\nimport socket\n")
            arch = next(r for r in check_harness(str(repo), run_hooks=True)["hook_results"]["results"]
                        if r["name"] == "architecture")
            self.assertFalse(arch["ok"])
            self.assertIn("new I/O import in pure-core module pkg.domain: socket", arch["stdout"])

    def test_dry_run_writes_nothing_and_dry_run_prove_uses_a_temporary_checker(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo = _new_repo(home, LEGACY_PY)
            status = _git(repo, "status", "--porcelain", "--ignored")  # also refreshes the index stat cache
            index = _index_fingerprint(repo)
            dry = bootstrap_verify_harness(str(repo), dry_run=True)
            self.assertEqual(dry["scaffolded_files"], [".factonio/architecture_baseline.json",
                                                       ".factonio/architecture_check.py", ".factonio/crap_check.py"])
            self.assertFalse(dry["written"])
            proved = bootstrap_verify_harness(str(repo), dry_run=True, prove=True)
            self.assertTrue(proved["ok"] and proved["proof"]["ok"], proved.get("error"))
            arch = next(r for r in proved["proof"]["hooks"]["results"] if r["name"] == "architecture")
            self.assertTrue(arch["ok"])
            self.assertEqual(json.loads(proved["harness_json_content"])["hooks"][0]["command"], ARCH_PY_CMD)
            self.assertFalse((repo / ".factonio").exists())
            self.assertEqual(_index_fingerprint(repo), index)
            self.assertEqual(_git(repo, "status", "--porcelain", "--ignored"), status)

    def test_failed_proof_rolls_back_every_scaffolded_file(self):
        from factonio import harness

        with isolated_hermes_home() as home:
            repo = _new_repo(home, LEGACY_PY)
            broken = home / "broken_template.py"
            broken.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            with mock.patch.object(harness, "_ARCHITECTURE_TEMPLATE", broken):
                res = harness.bootstrap_verify_harness(str(repo), prove=True)
            self.assertFalse(res["ok"])
            self.assertTrue(res["rolled_back"])
            self.assertIn("Required hook 'architecture' failed", res["error"])
            self.assertFalse((repo / ".factonio").exists())

    def test_explicit_and_existing_hooks_are_never_replaced(self):
        from factonio.harness import bootstrap_verify_harness

        explicit = [{"name": "lint", "kind": "static_check", "command": "true"}]
        with isolated_hermes_home() as home:
            repo = _new_repo(home, LEGACY_PY)
            res = bootstrap_verify_harness(str(repo), hooks=explicit)
            self.assertEqual((list(_hooks(res)), res["scaffolded_files"]), (["lint"], []))
            self.assertFalse((repo / ".factonio" / "architecture_check.py").exists())
            forced = bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(forced["preserved_hooks"])
            self.assertEqual((list(_hooks(forced)), forced["scaffolded_files"]), (["lint"], []))

    def test_existing_architecture_test_and_symlinked_planned_file(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo = _new_repo(home, {**LEGACY_PY, "tests/test_architecture_invariants.py": "import unittest\n"})
            res = bootstrap_verify_harness(str(repo), dry_run=True)
            self.assertEqual(_hooks(res)["architecture"]["command"],
                             "python3 -m unittest tests/test_architecture_invariants.py -v")
            self.assertEqual(res["scaffolded_files"], [".factonio/crap_check.py"])
            other = _new_repo(home, LEGACY_PY, name="other")
            (other / ".factonio").mkdir()
            os.symlink(home / "elsewhere.py", other / ".factonio" / "architecture_check.py")
            with self.assertRaisesRegex(ValueError, "architecture_check.py must be a regular file"):
                bootstrap_verify_harness(str(other))
            self.assertFalse((home / "elsewhere.py").exists())

    def test_non_python_stacks_scaffold_optional_templates_and_prove(self):
        from factonio import harness

        # Doctor probes real toolchains (`cargo --version`, `go version`); only the scaffolded hooks matter here.
        no_doctor = mock.patch.object(harness, "_run_doctor", return_value={"ok": True, "ran": 0, "results": []})

        cases = {"js_ts": (JS_FILES, {*JS_HOOKS, "mutation"}),
                 "go": (GO_FILES, {"go-vet", "lint-go", "architecture-go", "tests-go", "code-health-go",
                                    "property-tests-go", "mutation"}),
                 "rust": (RUST_FILES, {"lint-rust", "tests-rust", "deps-rust", "code-health-rust", "architecture-rust",
                                       "property-tests-rust", "mutation"}),
                 "generic": ({"README.md": "# r\n"}, {"architecture", "property-tests", "code-health", "mutation"})}
        with isolated_hermes_home() as home:
            for stack, (files, names) in cases.items():
                repo = _new_repo(home, files, name=stack)
                with _which(False), no_doctor:
                    res = harness.bootstrap_verify_harness(str(repo), prove=True)
                self.assertTrue(res["ok"], (stack, res.get("error")))
                hooks = _hooks(res)
                self.assertEqual(set(hooks), names, stack)
                self.assertTrue(all(h["optional"] for h in hooks.values()), stack)
                starters = {"js_ts": [f".factonio/{n}" for n in JS_ADOPTED_DEPCRUISE_STARTERS],
                            "go": GO_ADOPTED_STARTERS, "rust": RUST_STARTER_PATHS}.get(stack, [])
                self.assertEqual(res["scaffolded_files"], starters)
                for rel in starters:  # byte-identical to the shipped template
                    self.assertEqual((repo / rel).read_bytes(), (TEMPLATES / rel.removeprefix(".factonio/")).read_bytes())
                written = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
                self.assertEqual((res["manifest"].get("toolkit"), written.get("toolkit")),
                                 ({stack: INIT_TOOLKITS[stack]} if stack in INIT_TOOLKITS else None,) * 2)

    def test_python_starter_hooks_write_crap_check_and_pass_check(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, PY_STARTER)
            dry = bootstrap_verify_harness(str(repo), dry_run=True)
            self.assertEqual(dry["scaffolded_files"], [".factonio/crap_check.py"])
            self.assertFalse((repo / ".factonio").exists())
            res = bootstrap_verify_harness(str(repo))
            self.assertTrue(res["ok"] and res["written"], res.get("error"))
            self.assertEqual(res["scaffolded_files"], [".factonio/crap_check.py"])
            self.assertEqual((repo / ".factonio" / "crap_check.py").read_bytes(), CRAP_TEMPLATE.read_bytes())
            self.assertEqual(_python_starters(res), (True, PY_STARTER_HOOKS))
            _commit_all(repo, "harness")
            self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_python_adopted_code_health_and_mypy_skip_the_crap_check_starter(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        files = {**PY_STARTER, "tools/code_health_check.py": "print(1)\n", "mypy.ini": "[mypy]\n"}
        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, files)
            res = bootstrap_verify_harness(str(repo))
            self.assertTrue(res["ok"] and res["written"], res.get("error"))
            self.assertEqual(res["scaffolded_files"], [])
            self.assertFalse((repo / ".factonio" / "crap_check.py").exists())
            adopted = dict(PY_STARTER_HOOKS)
            adopted["typecheck-python"] = {**adopted["typecheck-python"], "command": "uvx mypy"}
            adopted["code-health-python"] = {**adopted["code-health-python"], "command": (
                "mkdir -p build/factonio && python3 tools/code_health_check.py --no-dry --json "
                "> build/factonio/code-health-python.json")}
            self.assertEqual(_python_starters(res), (True, adopted))
            _commit_all(repo, "harness")
            self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_python_crap_check_starter_never_clobbers_or_follows_symlinks(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, {**PY_STARTER, ".factonio/crap_check.py": "mine\n"})
            res = bootstrap_verify_harness(str(repo))
            self.assertTrue(res["refused"] and not res["written"])
            self.assertIn(str(repo / ".factonio" / "crap_check.py"), res["existing"])
            self.assertEqual((repo / ".factonio" / "crap_check.py").read_text(encoding="utf-8"), "mine\n")
            self.assertFalse((repo / ".factonio" / "harness.json").exists())
            self.assertTrue(bootstrap_verify_harness(str(repo), force=True)["written"])
            self.assertEqual((repo / ".factonio" / "crap_check.py").read_bytes(), CRAP_TEMPLATE.read_bytes())
            linked = _new_repo(home, PY_STARTER, name="linked")
            (linked / ".factonio").mkdir()
            os.symlink(home / "elsewhere.py", linked / ".factonio" / "crap_check.py")
            with self.assertRaisesRegex(ValueError, "crap_check.py must be a regular file"):
                bootstrap_verify_harness(str(linked), force=True)
            outside = home / "outside"
            outside.mkdir()
            dir_link = _new_repo(home, PY_STARTER, name="dir_link")
            os.symlink(outside, dir_link / ".factonio")
            with self.assertRaisesRegex(ValueError, ".factonio must be a real directory"):
                bootstrap_verify_harness(str(dir_link), force=True)
            self.assertFalse((home / "elsewhere.py").exists())
            self.assertEqual(list(outside.iterdir()), [])

    def test_stack_starter_templates_load_only_as_small_regular_files(self):
        from factonio.harness import bootstrap_verify_harness, prove
        from factonio.harness import profiles as hp

        hp_templates = prove.STARTER_TEMPLATE_DIR
        with isolated_hermes_home() as home:
            tdir = home / "templates"
            tdir.mkdir()
            (tdir / "ok.yml").write_text("ok: 1\n", encoding="utf-8")
            (tdir / "max.json").write_bytes(b" " * prove.MAX_STARTER_TEMPLATE_BYTES)
            (tdir / "big.json").write_bytes(b" " * (prove.MAX_STARTER_TEMPLATE_BYTES + 1))
            (tdir / "link.yml").symlink_to(tdir / "ok.yml")
            (tdir / "dir.yml").mkdir()
            os.mkfifo(tdir / "fifo.yml")
            with mock.patch.object(prove, "STARTER_TEMPLATE_DIR", tdir):
                self.assertEqual(prove.read_starter_template("ok.yml"), "ok: 1\n")
                self.assertEqual(len(prove.read_starter_template("max.json")), prove.MAX_STARTER_TEMPLATE_BYTES)
                for name in ("big.json", "link.yml", "dir.yml", "fifo.yml", "missing.yml"):
                    with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"^starter template {name} must "
                                                                         "be a regular, non-symlink file"):
                        prove.read_starter_template(name)
                with self.assertRaisesRegex(ValueError, "starter template name"):
                    prove.read_starter_template("../ok.yml")
                starters = {"go": ("ok.yml",), "python": ("max.json", "ok.yml"), "rust": ("link.yml",)}
                with mock.patch.dict(hp.STACK_STARTERS, starters):
                    self.assertEqual(prove.starter_texts_for(["go", "python", "jvm"]),
                                     {"ok.yml": "ok: 1\n", "max.json": " " * prove.MAX_STARTER_TEMPLATE_BYTES})
                    self.assertEqual(prove.starter_texts_for(["jvm", "generic"]), {})
                    repo = _new_repo(home, RUST_FILES, name="rust")
                    with self.assertRaisesRegex(ValueError, "starter template link.yml must be a regular"):
                        bootstrap_verify_harness(str(repo))
                    self.assertFalse((repo / ".factonio").exists())
                    go_texts = {n: (hp_templates / n).read_text(encoding="utf-8") for n in hp.GO_STARTERS}
                    for name, text in go_texts.items():
                        (tdir / name).write_text(text, encoding="utf-8")
                    with mock.patch.dict(hp.STACK_STARTERS, {"go": ("ok.yml", *hp.GO_STARTERS)}), \
                            mock.patch.object(prove, "scaffold_hooks_for_profile",
                                              wraps=prove.scaffold_hooks_for_profile) as core:
                        bootstrap_verify_harness(str(_new_repo(home, GO_FILES, name="go")), dry_run=True)
                    self.assertEqual(core.call_args.kwargs["starter_texts"], {"ok.yml": "ok: 1\n", **go_texts})

    def test_init_toolkit_metadata_is_shown_on_dry_run_and_passes_check(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, {**JS_FILES, "package.json": json.dumps({"devDependencies": {"typescript": "^5"}})})
            dry = bootstrap_verify_harness(str(repo), dry_run=True)
            self.assertFalse((repo / ".factonio").exists())
            toolkit = {"js_ts": {"adopted": ["dependency-cruiser", "tsc"],
                                 "recommended": ["bun-test", "fast-check", "oxlint", "stryker", "tsrs", "vitest"]}}
            self.assertEqual(dry["manifest"]["toolkit"], toolkit)
            self.assertEqual(json.loads(dry["harness_json_content"])["toolkit"], toolkit)
            self.assertTrue(bootstrap_verify_harness(str(repo))["written"])
            _commit_all(repo, "harness")
            self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_js_starters_are_written_only_without_adopted_configs_and_never_clobbered(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        fresh = {"package.json": json.dumps({"name": "web"}), "src/index.ts": "export const x = 1;\n"}
        adopted = {**fresh, ".oxlintrc.json": "{}\n", ".dependency-cruiser.cjs": "module.exports = {};\n",
                   ".dependency-cruiser-known-violations.json": "[]\n", "bun.lock": "{}\n",
                   "tsconfig.json": "{}\n"}
        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, fresh, name="fresh")
            dry = bootstrap_verify_harness(str(repo), dry_run=True)
            self.assertFalse((repo / ".factonio").exists())
            self.assertEqual(dry["scaffolded_files"], sorted(f".factonio/{n}" for n in hp.JS_STARTERS))
            res = bootstrap_verify_harness(str(repo))
            self.assertTrue(res["written"], res.get("error"))
            for name in hp.JS_STARTERS:
                self.assertEqual((repo / ".factonio" / name).read_bytes(), (TEMPLATES / name).read_bytes(), name)
            hooks = _hooks(res)
            self.assertEqual([n for n in hooks if n in JS_HOOKS], list(JS_HOOKS))
            self.assertNotIn("code-health", hooks)
            self.assertIn("vitest run", hooks["tests-js"]["command"])
            self.assertEqual(hooks["architecture-js"]["command"], "mkdir -p build/factonio && npx --no-install "
                             "depcruise --config .factonio/dependency-cruiser.cjs --ignore-known "
                             ".factonio/dependency-cruiser-known-violations.json --output-type json src > "
                             f"{DEPCRUISE_JSON}{DEPCRUISE_SARIF} && python3 "
                             ".factonio/baseline_ratchet.py .factonio/dependency-cruiser-known-violations.json")
            js_report = hooks["architecture-js"]["report"]
            self.assertEqual((hooks["architecture-js"]["optional"], js_report["parser"], js_report["path"]),
                             (True, "sarif", "build/factonio/architecture-js.sarif"))
            _commit_all(repo, "harness")
            self.assertEqual(check_harness(str(repo))["errors"], [])

            other = _new_repo(home, adopted, name="adopted")
            before = {rel: (other / rel).read_bytes() for rel in adopted}
            res = bootstrap_verify_harness(str(other))
            self.assertTrue(res["written"], res.get("error"))
            self.assertEqual(res["scaffolded_files"], [".factonio/baseline_ratchet.py", ".factonio/crap_check.py",
                                                       ".factonio/depcruise_to_sarif.py",
                                                       ".factonio/oxlint-complexity.json"])
            self.assertEqual({rel: (other / rel).read_bytes() for rel in adopted}, before)
            hooks = _hooks(res)
            self.assertNotIn("-c .factonio/oxlintrc.json", hooks["lint-js"]["command"])
            self.assertTrue(hooks["tests-js"]["command"].startswith(
                "mkdir -p build/factonio && rm -f build/factonio/coverage-js.info && bun test --coverage"))
            self.assertEqual(hooks["typecheck-js"]["command"], "npx --no-install tsrs --noEmit")
            self.assertEqual(res["manifest"]["toolkit"]["js_ts"]["adopted"],
                             ["dependency-cruiser", "oxlint", "tsc"])
            self.assertIn("tsrs", res["manifest"]["toolkit"]["js_ts"]["recommended"])
            self.assertTrue(hooks["architecture-js"]["command"].endswith(
                f"--ignore-known .dependency-cruiser-known-violations.json --output-type json src > {DEPCRUISE_JSON}"
                f"{DEPCRUISE_SARIF} && python3 .factonio/baseline_ratchet.py .dependency-cruiser-known-violations.json"))

            clobber = _new_repo(home, fresh, name="clobber")
            (clobber / ".factonio").mkdir()
            (clobber / ".factonio" / "oxlintrc.json").write_text("mine\n", encoding="utf-8")
            res = bootstrap_verify_harness(str(clobber))
            self.assertFalse(res["ok"])
            self.assertIn(f"Harness already exists ({clobber / '.factonio' / 'oxlintrc.json'}); pass force=True",
                          res["error"])
            self.assertEqual(sorted(p.name for p in (clobber / ".factonio").iterdir()), ["oxlintrc.json"])
            self.assertEqual((clobber / ".factonio" / "oxlintrc.json").read_text(encoding="utf-8"), "mine\n")
            (clobber / ".factonio" / "oxlintrc.json").unlink()
            (clobber / ".factonio" / "crap_check.py").symlink_to(home / "outside.py")
            with self.assertRaisesRegex(ValueError, "crap_check.py must be a regular file, not a symlink"):
                bootstrap_verify_harness(str(clobber), force=True)
            self.assertFalse((home / "outside.py").exists())
            self.assertEqual(sorted(p.name for p in (clobber / ".factonio").iterdir()), ["crap_check.py"])

    @unittest.skipUnless(OXLINT, "needs a live oxlint (repo devDependency or PATH)")
    def test_live_oxlint_accepts_the_js_starter_configs(self):
        with isolated_hermes_home() as home:
            src = home / "src"
            src.mkdir()
            (src / "a.ts").write_text("export function f(x: number): number {\n  if (x > 1) { return 1; }\n"
                                      "  return x;\n}\n", encoding="utf-8")
            for name, rule in (("oxlintrc.json", None), ("oxlint-complexity.json", "eslint(complexity)")):
                with self.subTest(name=name):
                    proc = subprocess.run([str(OXLINT), "-c", str(TEMPLATES / name), "-f", "sarif", "src"], cwd=home,
                                          capture_output=True, text=True, timeout=120, check=False)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    results = json.loads(proc.stdout)["runs"][0]["results"]
                    self.assertEqual([r["ruleId"] for r in results], [rule] if rule else [])
                    if rule:
                        self.assertIn("function `f` has a complexity of 2", results[0]["message"]["text"])

    def test_init_emits_toolkit_for_a_manifest_only_top4_match(self):
        from factonio.foundation.registries import STACK_PACK_REGISTRY
        from factonio.harness import bootstrap_verify_harness, check_harness

        # A lone tsconfig.json configures `tsc`, so it is adopted (non-canonical) next to every canonical tool.
        cases = {"tsconfig.json": ("js_ts", "node", ["tsc"]), "uv.lock": ("python", "python", [])}
        with isolated_hermes_home() as home, _which(False):
            for manifest, (stack_id, token, adopted) in cases.items():
                with self.subTest(manifest=manifest):
                    repo = _new_repo(home, {manifest: "{}\n", "README.md": "# x\n"}, name=stack_id)
                    res = bootstrap_verify_harness(str(repo))
                    self.assertTrue(res["written"])
                    self.assertEqual(res["profile"]["stack_profiles"], [stack_id])
                    written = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
                    self.assertIn(token, written["stack"])
                    canonical = sorted({e.tool for e in STACK_PACK_REGISTRY.get(stack_id).toolkit})
                    expected = {"adopted": adopted, "recommended": canonical} if adopted else {"recommended": canonical}
                    self.assertEqual(written["toolkit"], {stack_id: expected})
                    _commit_all(repo, "harness")
                    self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_rust_init_writes_flat_byte_identical_starters_and_adopts_deny_toml(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        templates = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates"
        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, RUST_FILES, name="fresh")
            dry = bootstrap_verify_harness(str(repo), dry_run=True)
            self.assertFalse((repo / ".factonio").exists())
            self.assertEqual(sorted(dry["scaffolded_files"]), RUST_STARTER_PATHS)
            res = bootstrap_verify_harness(str(repo))
            self.assertTrue(res["written"])
            for rel in RUST_STARTER_PATHS:
                self.assertEqual((repo / rel).read_bytes(), (templates / Path(rel).name).read_bytes(), rel)
            hooks = _hooks(res)
            self.assertEqual(hooks["deps-rust"]["command"],
                             "cargo deny --config .factonio/deny.toml check bans licenses sources")
            self.assertEqual({n: hooks[n].get("report", {}).get("parser") for n in hooks if n.endswith("-rust")},
                             {"lint-rust": "sarif", "tests-rust": "lcov", "deps-rust": None,
                              "code-health-rust": "code_health", "architecture-rust": None,
                              "property-tests-rust": None})
            self.assertEqual((hooks["code-health-rust"]["max_crap"], hooks["code-health-rust"]["changed_only"],
                              "max_clone_percent" in hooks["code-health-rust"], hooks["tests-rust"]["exclusive"]),
                             (10, True, False, True))
            _commit_all(repo, "harness")
            self.assertEqual(check_harness(str(repo))["errors"], [])

            for deny_path in ("deny.toml", ".config/deny.toml"):  # cargo-deny also discovers `.config/deny.toml`
                with self.subTest(deny=deny_path):
                    adopted = _new_repo(home, {**RUST_FILES, deny_path: "[bans]\n"}, name=f"adopted-{deny_path}")
                    res = bootstrap_verify_harness(str(adopted))
                    self.assertEqual(sorted(res["scaffolded_files"]),
                                     [".factonio/clippy.toml", ".factonio/crap_check.py"])
                    self.assertEqual(_hooks(res)["deps-rust"]["command"], "cargo deny check bans licenses sources")
                    self.assertFalse((adopted / ".factonio" / "deny.toml").exists())
                    self.assertEqual((adopted / deny_path).read_text(encoding="utf-8"), "[bans]\n")
                    self.assertIn("cargo-deny", res["manifest"]["toolkit"]["rust"]["adopted"])

    def test_rust_coverage_copy_survives_report_gating_and_fails_closed_for_crap(self):
        """`gate_report` deletes the `tests-rust` lcov report; `code-health-rust` scores the fresh copy."""
        from factonio.harness import bootstrap_verify_harness, reports

        def run(command: str) -> int:
            return subprocess.run(["sh", "-c", command], cwd=repo, capture_output=True, timeout=60).returncode

        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, {**RUST_FILES, "core/src/lib.rs": "pub fn f(a: u8) -> u8 {\n    a\n}\n"})
            hooks = _hooks(bootstrap_verify_harness(str(repo)))
            bindir = home / "fake-rust-bin"
            bindir.mkdir()
            sarif = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "clippy"}}, "results": [{
                "ruleId": "clippy::cognitive_complexity",
                "message": {"text": "the function `f` has a cognitive complexity of (4/0)"},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": "core/src/lib.rs"},
                                                    "region": {"startLine": 1, "endLine": 3}}}]}]}]}
            (home / "complexity.sarif").write_text(json.dumps(sarif), encoding="utf-8")
            scripts = {
                "cargo": '#!/bin/sh\n[ -n "$FAKE_LLVM_COV_FAIL" ] && [ "$1" = llvm-cov ] && exit 101\n'
                         'while [ $# -gt 0 ]; do [ "$1" = --output-path ] && out=$2; shift; done\n'
                         '[ -n "$out" ] && printf "SF:core/src/lib.rs\\nDA:1,0\\nDA:2,0\\nDA:3,0\\nend_of_record\\n"'
                         ' > "$out"\nexit 0\n',
                "clippy-sarif": f"#!/bin/sh\ncat {shlex.quote(str(home / 'complexity.sarif'))}\n"}
            for name, text in scripts.items():
                (bindir / name).write_text(text, encoding="utf-8")
                (bindir / name).chmod(0o755)
            out, cov = repo / "build" / "factonio", repo / "build" / "factonio" / "coverage-rust.info"
            env = {"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}", "FACTONIO_CHANGED_ONLY": "0"}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(run(hooks["tests-rust"]["command"]), 0)
                config = reports.report_config(hooks["tests-rust"])
                assert config is not None
                gated = reports.gate_report(repo, config, timed_out=False)
                self.assertTrue(gated["ok"], gated)
                self.assertEqual(((out / "lcov.info").exists(), cov.is_file()), (False, True))
                self.assertEqual(run(hooks["code-health-rust"]["command"]), 1)
                report = json.loads((out / "code-health-rust.json").read_text(encoding="utf-8"))
                self.assertEqual([(v["function"], v["coverage"], v["crap"]) for v in report["violations"]],
                                 [("f", 0.0, 20.0)])
                (out / "code-health-rust.json").unlink()
                cov.unlink()
                self.assertNotEqual(run(hooks["code-health-rust"]["command"]), 0)  # no silent coverage=null
                self.assertFalse((out / "code-health-rust.json").exists())
                cov.write_text("stale\n", encoding="utf-8")
                with mock.patch.dict(os.environ, {"FAKE_LLVM_COV_FAIL": "1"}):
                    self.assertNotEqual(run(hooks["tests-rust"]["command"]), 0)
                self.assertFalse(cov.exists())

    def test_rust_init_refuses_clobbered_or_symlinked_starters(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, RUST_FILES, name="clobber")
            (repo / ".factonio").mkdir()
            (repo / ".factonio" / "deny.toml").write_text("mine\n", encoding="utf-8")
            res = bootstrap_verify_harness(str(repo))
            self.assertEqual((res["ok"], res["refused"], res["written"]), (False, True, False))
            self.assertEqual(res["error"], f"Harness already exists ({repo / '.factonio' / 'deny.toml'}); "
                                          "pass force=True (--force) to overwrite.")
            self.assertEqual(sorted(p.name for p in (repo / ".factonio").iterdir()), ["deny.toml"])
            self.assertEqual((repo / ".factonio" / "deny.toml").read_text(encoding="utf-8"), "mine\n")
            self.assertTrue(bootstrap_verify_harness(str(repo), force=True)["written"])
            self.assertNotEqual((repo / ".factonio" / "deny.toml").read_text(encoding="utf-8"), "mine\n")

            target = home / "outside.toml"
            target.write_text("x\n", encoding="utf-8")
            linked = _new_repo(home, RUST_FILES, name="linked")
            (linked / ".factonio").mkdir()
            os.symlink(target, linked / ".factonio" / "clippy.toml")
            for force in (False, True):
                with self.subTest(force=force), self.assertRaisesRegex(
                        ValueError, "clippy.toml must be a regular file, not a symlink or directory"):
                    bootstrap_verify_harness(str(linked), force=force)
            self.assertEqual(target.read_text(encoding="utf-8"), "x\n")
            self.assertEqual([p.name for p in (linked / ".factonio").iterdir()], ["clippy.toml"])

            outside = home / "outside_dir"
            outside.mkdir()
            dir_link = _new_repo(home, RUST_FILES, name="dirlink")
            os.symlink(outside, dir_link / ".factonio")
            with self.assertRaises(ValueError):
                bootstrap_verify_harness(str(dir_link), force=True)
            self.assertEqual(list(outside.iterdir()), [])

    def test_stray_extension_files_never_add_python_c_or_node_gates(self):
        from factonio.harness import bootstrap_verify_harness
        from factonio.harness.detect import phases_for

        strays = {"scripts/gen.py": "print(1)\n", "native/x.c": "int x;\n", "web/tool.mjs": "export {}\n",
                  ".agents/skills/s.py": "p.add_parser(\"bogus\")\n"}
        with isolated_hermes_home() as home, _which(True):
            plain = bootstrap_verify_harness(str(_new_repo(home, GO_FILES, name="plain")), dry_run=True)
            res = bootstrap_verify_harness(str(_new_repo(home, {**GO_FILES, **strays}, name="strays")), dry_run=True)
        self.assertEqual(res["scaffolded_files"], GO_ADOPTED_STARTERS)
        self.assertEqual((res["manifest"]["stack"], res["profile"]["secondary_stacks"]),
                         (["go"], ["cpp", "python", "node"]))
        self.assertEqual(res["profile"]["stack_profiles"], ["go"])
        self.assertEqual(res["manifest"]["hooks"], plain["manifest"]["hooks"])
        self.assertFalse(any(not h["optional"] for h in res["manifest"]["hooks"]))
        self.assertEqual(res["manifest"]["phases"]["doctor"], plain["manifest"]["phases"]["doctor"])
        self.assertEqual(phases_for(res["profile"])["doctor"], ["git --version", "go version"])
        self.assertEqual(res["manifest"]["cache_env"], plain["manifest"]["cache_env"])
        self.assertEqual(res["manifest"]["discovered_surfaces"]["cli_commands"], [])

    def test_configured_native_checks_stay_optional_with_a_promotion_note(self):
        from factonio import harness
        from factonio.harness import bootstrap_verify_harness

        runnable = mock.patch.object(harness, "_toolchain_prober", return_value=(lambda argv: True, []))
        with isolated_hermes_home() as home, _which(True), runnable:
            go = _hooks(bootstrap_verify_harness(str(_new_repo(home, GO_FILES, name="go")), dry_run=True))
            js_files = {**JS_FILES, "node_modules/fast-check/package.json": "{}"}
            js = _hooks(bootstrap_verify_harness(str(_new_repo(home, js_files, name="js")), dry_run=True))
            rust = _hooks(bootstrap_verify_harness(str(_new_repo(home, RUST_FILES, name="rs")), dry_run=True))
        native = [go["go-vet"], go["lint-go"], go["architecture-go"], go["tests-go"], go["code-health-go"],
                  go["property-tests-go"], js["architecture-js"],
                  js["property-tests-js"], rust["architecture-rust"], rust["property-tests-rust"]]
        self.assertTrue(all(h["optional"] for h in native))
        for hook in native:
            self.assertIn("make it required once it passes", hook["description"], hook["name"])
        self.assertEqual(go["property-tests-go"]["command"], "go test -run '^Fuzz' ./...")
        self.assertEqual(js["architecture-js"]["command"], "mkdir -p build/factonio && npx --no-install depcruise "
                         f"--config .dependency-cruiser.js --output-type json src > {DEPCRUISE_JSON}{DEPCRUISE_SARIF}")
        self.assertNotIn("code-health", go)


GO_STARTER_TEMPLATES = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates"


class TestGoStarterPack(unittest.TestCase):
    """WS-3 Go starters: flat `.factonio/` configs written only when the repository has not adopted the tool."""

    def test_go_starters_follow_the_adopted_golangci_config(self):
        from factonio.harness import bootstrap_verify_harness, check_harness

        main = {**GO_MOD, "main.go": "package main\n\nfunc main() {}\n"}
        own = ".factonio/golangci.yml"
        cases = {"fresh": (main, own, own, [own]),
                 "golangci-no-depguard": ({**main, ".golangci.yml": "linters:\n  enable:\n    - govet\n"}, None, own,
                                          [own]),
                 "golangci-with-depguard": ({**main, ".golangci.yml": "linters:\n  enable:\n    - depguard\n"}, None,
                                            None, [])}
        with isolated_hermes_home() as home, _which(False):
            for name, (files, lint_cfg, arch_cfg, extra) in cases.items():
                with self.subTest(case=name):
                    repo = _new_repo(home, files, name=name)
                    before = _tree(repo)
                    planned = sorted(GO_ADOPTED_STARTERS + extra)
                    dry = bootstrap_verify_harness(str(repo), dry_run=True)
                    self.assertEqual((dry["scaffolded_files"], os.path.lexists(repo / ".factonio")), (planned, False))
                    res = bootstrap_verify_harness(str(repo))
                    self.assertTrue(res["written"], res.get("error"))
                    self.assertEqual(res["scaffolded_files"], planned)
                    for rel in planned:
                        self.assertEqual((repo / rel).read_bytes(),
                                         (GO_STARTER_TEMPLATES / rel.removeprefix(".factonio/")).read_bytes(), rel)
                    self.assertEqual({r: v for r, v in _tree(repo).items() if not r.startswith(".factonio")}, before)
                    hooks = _hooks(res)
                    for hook, cfg in (("lint-go", lint_cfg), ("architecture-go", arch_cfg)):
                        self.assertEqual(f"--config {cfg} " in hooks[hook]["command"], cfg is not None, hook)
                        self.assertEqual("--config" in hooks[hook]["command"], cfg is not None, hook)
                    self.assertIn("--config .factonio/golangci-complexity.yml", hooks["code-health-go"]["command"])
                    _commit_all(repo, "harness")
                    self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_go_starters_refuse_clobber_and_symlinks(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home, _which(False):
            repo = _new_repo(home, {**GO_MOD, "main.go": "package main\n"})
            (repo / ".factonio").mkdir()
            (repo / ".factonio" / "golangci.yml").write_text("mine\n", encoding="utf-8")
            res = bootstrap_verify_harness(str(repo))
            mine = str(repo.resolve() / ".factonio" / "golangci.yml")
            self.assertEqual((res["ok"], res["written"], res["existing"]), (False, False, [mine]))
            self.assertEqual(res["error"], f"Harness already exists ({mine}); pass force=True (--force) to overwrite.")
            self.assertEqual(sorted(p.name for p in (repo / ".factonio").iterdir()), ["golangci.yml"])
            self.assertEqual((repo / ".factonio" / "golangci.yml").read_text(encoding="utf-8"), "mine\n")
            (repo / ".factonio" / "golangci.yml").unlink()
            (home / "target.yml").write_text("target\n", encoding="utf-8")
            os.symlink(home / "target.yml", repo / ".factonio" / "golangci-complexity.yml")
            with self.assertRaisesRegex(ValueError, "^Refusing to initialize harness: golangci-complexity.yml must be "
                                                    "a regular file, not a symlink or directory.$"):
                bootstrap_verify_harness(str(repo), force=True)
            self.assertEqual((home / "target.yml").read_text(encoding="utf-8"), "target\n")
            self.assertEqual(sorted(p.name for p in (repo / ".factonio").iterdir()), ["golangci-complexity.yml"])
            other = _new_repo(home, {**GO_MOD, "main.go": "package main\n"}, name="linked")
            (home / "elsewhere").mkdir()
            os.symlink(home / "elsewhere", other / ".factonio")
            with self.assertRaisesRegex(ValueError, "must be a real directory"):
                bootstrap_verify_harness(str(other), force=True)
            self.assertEqual(list((home / "elsewhere").iterdir()), [])

    @unittest.skipUnless(shutil.which("golangci-lint"), "golangci-lint not installed")
    def test_go_starter_configs_pass_golangci_lint_config_verify(self):
        import subprocess

        for name in ("golangci.yml", "golangci-complexity.yml"):
            with self.subTest(name=name):
                proc = subprocess.run(["golangci-lint", "config", "verify", "-c", str(GO_STARTER_TEMPLATES / name)],
                                      capture_output=True, text=True, timeout=120, check=False)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


JS_UNINSTALLED = {
    "package.json": json.dumps({"name": "web", "devDependencies": {"dependency-cruiser": "^16", "fast-check": "^3",
                                                                   "typescript": "^5", "jscpd": "^4"}}),
    "tsconfig.json": "{}", "src/index.ts": "export const x = 1;\n",
}
RUST_WORKSPACE = {"Cargo.toml": "[workspace]\nmembers = [\"core\"]\n", "core/src/lib.rs": "pub fn f() {}\n"}


@contextlib.contextmanager
def _fake_cargo(home: Path, exit_code: int) -> Iterator[None]:
    """A ``cargo`` first on ``PATH`` that exits ``exit_code`` for every command (1: a rustup proxy without a
    default toolchain)."""
    bindir = home / f"fake-cargo-{exit_code}"
    bindir.mkdir()
    script = bindir / "cargo"
    script.write_text("#!/bin/sh\n" + ("echo 'error: rustup could not choose a version of cargo to run' >&2\n"
                                       if exit_code else "") + f"exit {exit_code}\n", encoding="utf-8")
    script.chmod(0o755)
    with mock.patch.dict(os.environ, {"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"}):
        yield


def _arch_check(repo: Path) -> tuple[int, str]:
    import subprocess

    proc = subprocess.run([sys.executable, ".factonio/architecture_check.py"], cwd=repo, capture_output=True,
                          text=True, timeout=60)
    return proc.returncode, proc.stdout


GO_HIDDEN_PY = {
    "go.mod": "module example.com/fx\n\ngo 1.22\n", "cmd/tool/main.go": "package main\n\nfunc main() {}\n",
    ".agents/skills/x/s.py": "p.add_parser(\"bogus\")\n", ".config/y/h.c": "int x;\n", "scripts/gen.py": "print(1)\n",
}


class TestInitEmitsV3Fields(unittest.TestCase):
    """`harness init` writes schema-v3 `runtime` / `cache_env` / `regenerable_dirs` for the primary stacks."""

    @staticmethod
    def _manifest(repo: Path) -> dict[str, Any]:
        return json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))

    def _go_repo(self, home: Path) -> Path:
        return _new_repo(home, GO_HIDDEN_PY, name="fx")

    def test_init_emits_primary_stack_defaults_that_validate(self) -> None:
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home:
            repo = self._go_repo(home)
            res = bootstrap_verify_harness(str(repo))
            self.assertTrue(res["ok"] and res["written"], res.get("error"))
            data = self._manifest(repo)
            self.assertEqual((data["stack"], data["runtime"], res["profile"]["secondary_stacks"]),
                             (["go"], {"runner": "host"}, ["python"]))
            self.assertEqual(data["cache_env"], res["profile"]["effective_cache_env"])
            self.assertIn("GOCACHE", data["cache_env"])
            self.assertEqual(list(data)[4:8], ["stack", "runtime", "cache_env", "regenerable_dirs"])
            self.assertEqual(data["regenerable_dirs"], ["vendor"])
            self.assertEqual(data["discovered_surfaces"]["cli_commands"], ["tool"])
            self.assertTrue(check_harness(str(repo))["valid"])

    def test_hidden_go_work_module_never_adds_cli_commands_or_scenarios(self) -> None:
        from factonio.harness import bootstrap_verify_harness

        main = "package main\n\nfunc main() {}\n"
        files = {**GO_HIDDEN_PY, "go.work": "go 1.22\n\nuse (\n\t.\n\t./.tools\n\t./svc\n)\n",
                 ".tools/go.mod": "module example.com/tools\n", ".tools/cmd/secret/main.go": main,
                 "svc/go.mod": "module example.com/svc\n", "svc/cmd/svcctl/main.go": main}
        with isolated_hermes_home() as home:
            manifest = bootstrap_verify_harness(str(_new_repo(home, files)), dry_run=True)["manifest"]
        self.assertEqual(manifest["discovered_surfaces"]["cli_commands"], ["svcctl", "tool"])
        self.assertIn("svcctl", json.dumps(manifest["feature_map"]))
        self.assertNotIn("secret", json.dumps(manifest["feature_map"]))

    def test_setup_steps_empty_list_equals_omitted_in_gate_comparison(self) -> None:
        from factonio.harness import bootstrap_verify_harness, check_harness, detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo = self._go_repo(home)
            self.assertTrue(bootstrap_verify_harness(str(repo))["written"])
            omitted = self._manifest(repo)
            self.assertNotIn("setup_steps", omitted)
            path = repo / ".factonio" / "harness.json"
            base = _commit_all(repo, "harness")

            def gate(setup: Any) -> dict[str, Any]:
                path.write_text(json.dumps({**omitted, "setup_steps": setup} if setup is not None else omitted),
                                encoding="utf-8")
                return detect_harness_gate_loosening(repo, base)

            self.assertEqual((gate([])["loosened"], gate([])["findings"]), (False, []))
            self.assertTrue(check_harness(str(repo))["valid"])
            real = gate([{"cwd": ".", "argv": ["echo", "hi"]}])
            self.assertTrue(real["loosened"])
            self.assertIn("adds the committed `setup_steps`", real["findings"][0])
            self.assertTrue(gate("make deps")["loosened"])
            gate([])
            empty_base = _commit_all(repo, "empty setup")
            path.write_text(json.dumps(omitted), encoding="utf-8")
            self.assertEqual(detect_harness_gate_loosening(repo, empty_base)["findings"], [])
            path.write_text(json.dumps({**omitted, "setup_steps": [{"cwd": ".", "argv": ["echo", "hi"]}]}),
                            encoding="utf-8")
            self.assertIn("adds the committed `setup_steps`", detect_harness_gate_loosening(repo, empty_base)["findings"][0])

    def test_init_always_emits_v3_cache_env_and_regenerable_dirs(self) -> None:
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo = _new_repo(home, {**LEGACY_PY, "package.json": json.dumps({"name": "web"})})
            dry = bootstrap_verify_harness(str(repo), dry_run=True)
            manifest = dry["manifest"]
            self.assertEqual(manifest["regenerable_dirs"], dry["profile"]["effective_regenerable_dirs"])
            self.assertIn("node_modules", manifest["regenerable_dirs"])
            bare = _new_repo(home, {"Makefile": "test:\n\ttrue\n"}, name="bare")
            plain = bootstrap_verify_harness(str(bare), dry_run=True)["manifest"]
            self.assertEqual((plain["stack"], plain["runtime"]), (["make"], {"runner": "host"}))
            self.assertEqual((plain["cache_env"], plain["regenerable_dirs"]), ({}, []))

    def test_prior_declarations_win_on_force(self) -> None:
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo = self._go_repo(home)
            self.assertTrue(bootstrap_verify_harness(str(repo))["written"])
            mine = {"runtime": {"runner": "host"}, "cache_env": {"GOCACHE": "{cache_dir}/mine"},
                    "regenerable_dirs": ["out"]}
            path = repo / ".factonio" / "harness.json"
            path.write_text(json.dumps({**self._manifest(repo), **mine}), encoding="utf-8")
            res = bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(res["ok"] and res["written"], res.get("error"))
            self.assertEqual({k: self._manifest(repo)[k] for k in mine}, mine)


class TestScaffoldingRunnability(unittest.TestCase):
    """Fix round 1: only an installed, configured and runnable native check becomes a required hook."""

    @unittest.skipIf(shutil.which("depcruise"), "a global depcruise legitimately counts as installed")
    def test_declared_but_uninstalled_js_tools_stay_optional_and_init_proves(self):
        from factonio.harness import bootstrap_verify_harness, detect_repo_profile

        with isolated_hermes_home() as home:  # real shutil.which: `npx` alone never installs a tool
            for name, extra in (("bare", {}), ("rules", {".dependency-cruiser.js": "module.exports = {};\n"})):
                repo = _new_repo(home, {**JS_UNINSTALLED, **extra}, name=name)
                profile = detect_repo_profile(repo)
                for category, tool, binary in (("architecture_linters", "dependency-cruiser", "depcruise"),
                                               ("typecheckers", "tsc", "tsc"), ("property_frameworks", "fast-check", None),
                                               ("code_health_tools", "jscpd", "jscpd")):
                    cap = _cap(profile, category, tool)
                    on_path = bool(binary and shutil.which(binary))
                    self.assertEqual((cap["configured"], cap["installed"]), (True, on_path), (name, tool))
                for kw in ({"dry_run": True, "prove": True}, {"prove": True}):
                    res = bootstrap_verify_harness(str(repo), **kw)
                    self.assertTrue(res["ok"], (name, kw, res.get("error")))
                    self.assertTrue(_hooks(res)["architecture-js"]["optional"], (name, kw))
                self.assertTrue((repo / ".factonio" / "harness.json").is_file())

    def test_repo_local_node_modules_count_as_installed_only_with_a_rules_file(self):
        from factonio import harness

        runnable = mock.patch.object(harness, "_toolchain_prober", return_value=(lambda argv: True, []))
        with isolated_hermes_home() as home, _which(False), runnable:
            local = {"node_modules/.bin/depcruise": "#!/bin/sh\n", "node_modules/fast-check/package.json": "{}"}
            bare = _new_repo(home, {**JS_UNINSTALLED, **local}, name="bare")
            rules = _new_repo(home, {**JS_UNINSTALLED, **local, ".dependency-cruiser.js": "module.exports = {};\n"},
                              name="rules")
            profile = harness.detect_repo_profile(bare)
            self.assertTrue(_cap(profile, "architecture_linters", "dependency-cruiser")["installed"])
            self.assertTrue(_cap(profile, "property_frameworks", "fast-check")["installed"])
            self.assertFalse(_cap(profile, "typecheckers", "tsc")["installed"])
            bare_hook = _hooks(harness.bootstrap_verify_harness(str(bare), dry_run=True))["architecture-js"]
            rules_hook = _hooks(harness.bootstrap_verify_harness(str(rules), dry_run=True))["architecture-js"]
            self.assertTrue(bare_hook["optional"] and rules_hook["optional"])
            self.assertNotIn("make it required", bare_hook["description"])
            self.assertIn("make it required", rules_hook["description"])

    def test_cargo_proxy_without_a_toolchain_keeps_rust_hooks_optional_and_init_proves(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home, _fake_cargo(home, 1):
            repo = _new_repo(home, RUST_WORKSPACE)
            for kw in ({"dry_run": True, "prove": True}, {"prove": True}):
                res = bootstrap_verify_harness(str(repo), **kw)
                self.assertTrue(res["ok"], (kw, res.get("error")))
                self.assertTrue(_cap(res["profile"], "architecture_linters", "rust-workspace")["installed"])
                self.assertTrue(_hooks(res)["architecture-rust"]["optional"], kw)
                self.assertEqual(res["unrunnable_toolchains"], ["cargo --version"])
                self.assertNotIn("cargo --version", res["manifest"]["phases"]["doctor"])

    def test_runnable_cargo_keeps_doctor_check_and_native_hooks_optional(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home, _fake_cargo(home, 0):
            res = bootstrap_verify_harness(str(_new_repo(home, RUST_FILES)), prove=True)
            self.assertTrue(res["ok"], res.get("error"))
            hooks = _hooks(res)
            self.assertTrue(hooks["architecture-rust"]["optional"] and hooks["property-tests-rust"]["optional"])
            self.assertIn("cargo --version", res["manifest"]["phases"]["doctor"])
            self.assertEqual(res["unrunnable_toolchains"], [])
            self.assertEqual([r["name"] for r in res["proof"]["hooks"]["results"]], [])  # optional hooks never run


GO_MOD = {"go.mod": "module example.com/svc\n\ngo 1.22\n"}
# Every native command writes a marker file, so running any of them during init is observable.
MARKER = "#!/bin/sh\necho ran > \"$(dirname \"$0\")/../../RAN-$(basename \"$0\")\"\nexit 1\n"
NATIVE_REPOS = {
    "js_ts": {"package.json": json.dumps({"name": "web", "scripts": {"test": "node test.cjs"},
                                          "devDependencies": {"fast-check": "^3", "dependency-cruiser": "^16"}}),
              ".dependency-cruiser.cjs": "module.exports = {};\n", "node_modules/fast-check/package.json": "{}",
              "node_modules/.bin/depcruise": MARKER,
              "test.cjs": "require('fs').writeFileSync('test-results.json', '{}');\n"},
    "go": {**GO_MOD, ".golangci.yml": "linters:\n  enable:\n    - depguard\n", "main.go": "package main\n",
           "main_test.go": "package main\n\nfunc FuzzX() {}\n"},
    "rust": RUST_FILES,
    "generic": {"README.md": "# r\n"},
}
NATIVE_COMMANDS = ("npm", "npx", "depcruise", "go", "golangci-lint", "cargo")


def _tree(repo: Path) -> dict[str, Any]:
    from factonio import harness

    snap = harness._snapshot_tree(repo.resolve()) or {}
    return {rel: v for rel, v in snap.items() if rel != ".git" and not rel.startswith(".git/")}


class TestInitRunsNoRepoCommands(unittest.TestCase):
    """Fix round 6: external native hooks are scaffolded optional, so init never runs repo tools or copies repos."""

    def _ran(self, run: mock.MagicMock) -> list[list[str]]:
        """Native commands run, ignoring the read-only Doctor toolchain checks (`go version`, `cargo --version`)."""
        argvs = [c.args[0] if isinstance(c.args[0], list) else c.args[0].split() for c in run.call_args_list]
        return [a for a in argvs if os.path.basename(a[0]) in NATIVE_COMMANDS and a[-1] not in ("version", "--version")]

    def test_fresh_native_stacks_init_with_optional_hooks_and_zero_repo_commands(self):
        from factonio import harness

        # `GOTOOLCHAIN=local`: the Doctor `go version` check must never download a toolchain into the test home.
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {"GOTOOLCHAIN": "local"}):
            for stack, files in NATIVE_REPOS.items():
                repo = _new_repo(home, files, name=stack)
                if stack == "js_ts":
                    (repo / "node_modules" / ".bin" / "depcruise").chmod(0o755)
                before = _tree(repo)
                for kw in ({"dry_run": True}, {"dry_run": True, "prove": True}, {"prove": True}):
                    with mock.patch.object(harness, "_run_command", wraps=harness._run_command) as run:
                        res = harness.bootstrap_verify_harness(str(repo), force=True, **kw)
                    self.assertTrue(res["ok"], (stack, kw, res.get("error")))
                    self.assertEqual(self._ran(run), [], (stack, kw))
                    self.assertTrue(all(h["optional"] for h in _hooks(res).values()), (stack, kw))
                    starters = {"js_ts": [f".factonio/{n}" for n in JS_ADOPTED_DEPCRUISE_STARTERS],
                                "go": GO_ADOPTED_STARTERS, "rust": RUST_STARTER_PATHS}.get(stack, [])
                    self.assertEqual(res["scaffolded_files"], starters, (stack, kw))
                    self.assertNotIn("deferred_legacy_hooks", res)
                    after = {rel: v for rel, v in _tree(repo).items() if not rel.startswith(".factonio")}
                    self.assertEqual(after, before, (stack, kw))
                    self.assertEqual(os.path.lexists(repo / ".factonio"), not kw.get("dry_run"), (stack, kw))
                self.assertFalse(any(p.name.startswith("RAN-") or p.name == "test-results.json"
                                     for p in repo.rglob("*")), stack)

    def test_python_architecture_hook_is_the_only_required_scaffold(self):
        from factonio.harness import bootstrap_verify_harness

        files = {**LEGACY_PY, "pyproject.toml": "[project]\nname = \"legacy\"\ndependencies = [\"hypothesis\"]\n",
                 "tests/property_tests.py": "import unittest\n"}
        with isolated_hermes_home() as home, _which(True):
            res = bootstrap_verify_harness(str(_new_repo(home, files)), prove=True)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual({n for n, h in _hooks(res).items() if not h["optional"]}, {"architecture"})
        self.assertIn("make it required", _hooks(res)["property-tests"]["description"])
        self.assertEqual([r["name"] for r in res["proof"]["hooks"]["results"]], ["architecture"])

    def test_explicit_failing_required_hook_still_fails_closed(self):
        from factonio.harness import bootstrap_verify_harness

        explicit = [{"name": "lint", "kind": "static_check", "command": "sh -c 'exit 1'", "optional": False}]
        with isolated_hermes_home() as home:
            repo = _new_repo(home, GO_MOD)
            dry = bootstrap_verify_harness(str(repo), hooks=explicit, dry_run=True, prove=True)
            self.assertEqual((dry["ok"], dry["written"]), (False, False))
            res = bootstrap_verify_harness(str(repo), hooks=explicit, prove=True)
            self.assertEqual((res["ok"], res.get("rolled_back")), (False, True))
            self.assertIn("Required hook 'lint' failed", res["error"])
            self.assertFalse((repo / ".factonio").exists())

    def test_dry_run_prove_never_writes_through_a_symlinked_harness_dir(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            outside = home / "outside"
            outside.mkdir()
            repo = _new_repo(home, LEGACY_PY, name="linked")
            (repo / ".factonio").symlink_to(outside, target_is_directory=True)
            res = bootstrap_verify_harness(str(repo), dry_run=True, prove=True)
            self.assertTrue(res["ok"] and res["proof"]["ok"], res.get("error"))
            self.assertEqual(list(outside.iterdir()), [])


LOCAL_WORK = "LOCAL UNCOMMITTED WORK\n"
READ_ONLY_GIT_HOOKS = [{"name": n, "kind": "static_check", "command": c, "optional": False}
                       for n, c in (("inside", "git rev-parse --is-inside-work-tree"), ("head", "git rev-parse HEAD"),
                                    ("toplevel", "git rev-parse --show-toplevel"),
                                    ("status", "git --no-optional-locks status --porcelain"))]


class TestDryRunProveGitLayouts(unittest.TestCase):
    """Fix round 6: `dry_run=True, prove=True` runs against the checkout itself (no copy, no cloned `.git`)."""

    def _layouts(self, home: Path) -> dict[str, Path]:
        files = {"tracked.txt": "committed\n", "pkg/__init__.py": ""}
        plain = _new_repo(home, files, name="plain")
        _git(plain, "config", "core.worktree", str(plain))
        main = _new_repo(home, files, name="main")
        linked = home / "wt"
        _git(main, "worktree", "add", "-q", "-b", "feature", str(linked))
        main2 = _new_repo(home, files, name="main2")
        configured = home / "wt2"
        _git(main2, "worktree", "add", "-q", "-b", "feature", str(configured))
        _git(main2, "config", "extensions.worktreeConfig", "true")
        _git(configured, "config", "--worktree", "core.worktree", str(configured))
        symlinked = _new_repo(home, files, name="symlinked")
        (symlinked / ".git").rename(home / "external.git")
        (symlinked / ".git").symlink_to(home / "external.git", target_is_directory=True)
        real = _new_repo(home, files, name="real")
        alias = home / "alias"
        alias.symlink_to(real, target_is_directory=True)
        layouts = {"linked worktree": linked, "core.worktree": plain, "config.worktree": configured,
                   "symlinked .git": symlinked, "repo symlink": alias}
        for repo in layouts.values():
            _write(repo, "tracked.txt", LOCAL_WORK)
        return layouts

    @staticmethod
    def _git_state(repo: Path) -> Any:
        git_dirs = {Path(_git(repo, "rev-parse", "--path-format=absolute", f)) for f in ("--git-dir", "--git-common-dir")}
        files = {str(p): p.read_bytes() for d in git_dirs for p in sorted(d.rglob("*"))
                 if p.is_file() and p.name != "index"}
        return (files, _git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
                _git(repo, "--no-optional-locks", "status", "--porcelain"),
                (repo / "tracked.txt").read_text(encoding="utf-8"), _tree(repo))

    def test_read_only_git_hooks_see_the_real_checkout_in_every_layout(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            for layout, repo in self._layouts(home).items():
                before = self._git_state(repo)
                head = _git(repo, "rev-parse", "HEAD")
                res = bootstrap_verify_harness(str(repo), dry_run=True, prove=True, hooks=READ_ONLY_GIT_HOOKS)
                self.assertEqual((res["ok"], res["written"]), (True, False), (layout, res.get("error")))
                out = {r["name"]: r for r in res["proof"]["hooks"]["results"]}
                self.assertEqual({n: r["exit_code"] for n, r in out.items()},
                                 {"inside": 0, "head": 0, "toplevel": 0, "status": 0}, layout)
                self.assertEqual(out["inside"]["stdout"].strip(), "true", layout)
                self.assertEqual(out["head"]["stdout"].strip(), head, layout)
                self.assertEqual(Path(out["toplevel"]["stdout"].strip()).resolve(), repo.resolve(), layout)
                self.assertIn("tracked.txt", out["status"]["stdout"], layout)
                self.assertEqual(self._git_state(repo), before, layout)
                self.assertFalse(os.path.lexists(repo / ".factonio"), layout)

    def test_fresh_init_never_mutates_any_layout(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            for layout, repo in self._layouts(home).items():
                refs = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)")
                for kw in ({"dry_run": True}, {"dry_run": True, "prove": True}, {"prove": True}):
                    res = bootstrap_verify_harness(str(repo), force=True, **kw)
                    self.assertTrue(res["ok"], (layout, kw, res.get("error")))
                    self.assertEqual((repo / "tracked.txt").read_text(encoding="utf-8"), LOCAL_WORK, (layout, kw))
                    self.assertEqual(_git(repo, "for-each-ref", "--format=%(refname) %(objectname)"), refs,
                                     (layout, kw))
                    self.assertEqual(os.path.lexists(repo / ".factonio"), not kw.get("dry_run"), (layout, kw))


class TestPureCoreAutoDiscovery(unittest.TestCase):
    def test_core_module_added_after_init_is_checked(self):
        from factonio.harness import bootstrap_verify_harness

        files = {"pyproject.toml": "[project]\nname = \"p\"\n", "app/__init__.py": "", "app/validators.py": "X = 1\n"}
        with isolated_hermes_home() as home:
            repo = _new_repo(home, files)
            res = bootstrap_verify_harness(str(repo), prove=True)
            self.assertTrue(res["ok"], res.get("error"))
            path = repo / ".factonio" / "architecture_baseline.json"
            baseline = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((baseline["auto_discover_pure_core"], baseline["pure_core_modules"]),
                             (True, ["app.validators"]))
            _write(repo, "app/domain.py", "import socket\n")
            code, out = _arch_check(repo)
            self.assertEqual(code, 1, out)
            self.assertIn("new I/O import in pure-core module app.domain: socket", out)
            (repo / "app" / "domain.py").unlink()
            _write(repo, "app/models.py", "from dataclasses import dataclass\n")
            self.assertEqual(_arch_check(repo)[0], 0)

            path.write_text(json.dumps({**baseline, "auto_discover_pure_core": False}), encoding="utf-8")
            _write(repo, "app/domain.py", "import socket\n")
            self.assertEqual(_arch_check(repo)[0], 0)  # pinned: only app.validators is pure core
            _write(repo, "app/validators.py", "import subprocess\n")
            code, out = _arch_check(repo)
            self.assertEqual(code, 1, out)
            self.assertIn("new I/O import in pure-core module app.validators: subprocess", out)

    def test_baseline_flag_defaults(self):
        from factonio.harness.profiles import compute_python_architecture_baseline

        sources = {"core.py": "import socket\n", "util.py": "import socket\n"}
        auto = compute_python_architecture_baseline(sources)
        self.assertEqual((auto["auto_discover_pure_core"], auto["pure_core_io"]), (True, {"core": ["socket"]}))
        pinned = compute_python_architecture_baseline(sources, pure_core_modules=["util"])
        self.assertEqual((pinned["auto_discover_pure_core"], pinned["pure_core_modules"]), (False, ["util"]))
        both = compute_python_architecture_baseline(sources, pure_core_modules=["util"], auto_discover_pure_core=True)
        self.assertEqual(both["pure_core_modules"], ["core", "util"])
        self.assertEqual(arch_template.analyze(sources, ["util"], False, True), both)


def _health(**meta: Any) -> dict[str, Any]:
    return {"name": "health", "kind": "code_health", "command": "true", **meta}


class TestCodeHealthHookContract(unittest.TestCase):
    def test_metadata_validation_is_fail_closed(self):
        from factonio.harness import validate_hooks

        ok = validate_hooks([_health(max_crap=10, max_clone_percent=0, changed_only=False)])[0]
        self.assertEqual((ok["max_crap"], ok["max_clone_percent"], ok["changed_only"]), (10, 0, False))
        self.assertEqual(validate_hooks([_health(max_crap=2.5, max_clone_percent=100)])[0]["max_crap"], 2.5)
        for bad in ({"max_crap": 0}, {"max_crap": -1}, {"max_crap": True}, {"max_crap": float("nan")},
                    {"max_crap": float("inf")}, {"max_crap": "10"}, {"max_crap": None},
                    {"max_clone_percent": -0.1}, {"max_clone_percent": 100.5}, {"max_clone_percent": False},
                    {"max_clone_percent": float("inf")}, {"max_clone_percent": "5"}, {"changed_only": 1},
                    {"changed_only": "true"}, {"changed_only": None}):
            with self.assertRaises(ValueError, msg=bad):
                validate_hooks([_health(**bad)])
        for kind in ("static_check", "architecture", "visual_diff", "property_test", "custom"):
            for key in ("max_crap", "max_clone_percent", "changed_only"):
                with self.assertRaisesRegex(ValueError, "only allowed on `code_health`"):
                    validate_hooks([{**_health(), "kind": kind, key: True if key == "changed_only" else 5}])

    def test_verify_md_round_trip(self):
        from factonio.harness import effective_hooks_and_phases, render_verify_md, split_sections, validate_hooks

        hooks = validate_hooks([_health(max_crap=7.5, max_clone_percent=3, changed_only=False)])
        md = render_verify_md({"hooks": hooks})
        self.assertIn("[max_crap: `7.5`; max_clone_percent: `3`; changed_only: `false`]", md)
        parsed, _ = effective_hooks_and_phases(None, split_sections(md))
        self.assertEqual(validate_hooks(parsed), hooks)
        bad_md = md.replace("max_crap: `7.5`", "max_crap: `ten`")
        with self.assertRaises(ValueError):
            validate_hooks(effective_hooks_and_phases(None, split_sections(bad_md))[0])

    def test_thresholds_and_base_ref_reach_the_hook_environment(self):
        from factonio.harness import check_harness, run_harness_hooks

        probe = "printf '%s|%s|%s|%s' \"$FACTONIO_MAX_CRAP\" \"$FACTONIO_MAX_CLONE_PERCENT\" " \
                "\"$FACTONIO_CHANGED_ONLY\" \"${FACTONIO_BASE_REF-unset}\""
        with isolated_hermes_home() as home:
            res = run_harness_hooks(home, hooks=[{**_health(max_crap=10, max_clone_percent=5), "command": probe}],
                                    base_ref="origin/main")
            self.assertEqual(res["results"][0]["stdout"], "10|5|1|origin/main")
            env = os.environ.copy()
            env.pop("FACTONIO_BASE_REF", None)
            with mock.patch.dict(os.environ, env, clear=True):
                res = run_harness_hooks(home, hooks=[{**_health(changed_only=False), "command": probe}])
            self.assertEqual(res["results"][0]["stdout"], "||0|unset")
            with self.assertRaises(ValueError):
                run_harness_hooks(home, hooks=[_health()], base_ref="--evil")
            repo = _make_repo(home)
            from factonio.harness import bootstrap_verify_harness

            bootstrap_verify_harness(str(repo), hooks=[{**_health(max_crap=4), "command": probe}])
            base = _commit_all(repo, "harness")
            chk = check_harness(str(repo), run_hooks=True, base_ref=base)
            self.assertTrue(chk["valid"], chk["errors"])
            self.assertEqual(chk["hook_results"]["results"][0]["stdout"], f"4||1|{base}")

    def test_gate_loosening_on_raised_removed_or_rekinded_thresholds(self):
        from factonio.harness import bootstrap_verify_harness, check_harness, detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[_health(max_crap=10, max_clone_percent=5)])
            _commit_all(repo, "harness")
            path = repo / ".factonio" / "harness.json"
            committed = json.loads(path.read_text(encoding="utf-8"))

            def live(**hook: Any) -> dict[str, Any]:
                path.write_text(json.dumps({**committed, "hooks": [hook]}), encoding="utf-8")
                return detect_harness_gate_loosening(repo)

            for hook in (_health(max_crap=10, max_clone_percent=5), _health(max_crap=8, max_clone_percent=0),
                         _health(max_crap=9.5, max_clone_percent=5, changed_only=False)):
                self.assertEqual(live(**hook)["loosened_code_health_hooks"], [], hook)
            for hook, why in ((_health(max_crap=11, max_clone_percent=5), "raises `max_crap` from 10 to 11"),
                              (_health(max_crap=10, max_clone_percent=7.5), "raises `max_clone_percent` from 5 to 7.5"),
                              (_health(max_clone_percent=5), "removes its committed `max_crap` (10)"),
                              (_health(max_crap=10), "removes its committed `max_clone_percent` (5)"),
                              ({**_health(), "kind": "custom"}, "changes its kind from `code_health` to 'custom'")):
                res = live(**hook)
                self.assertEqual(res["loosened_code_health_hooks"], ["health"], hook)
                self.assertTrue(any(why in f for f in res["findings"]), (why, res["findings"]))
            live(**_health(max_crap=20, max_clone_percent=5))
            chk = check_harness(str(repo))
            self.assertFalse(chk["valid"])
            self.assertEqual(chk["gate_loosening"]["loosened_code_health_hooks"], ["health"])


SECRET_ENV = {"OPENAI_API_KEY": "sk-fake", "ANTHROPIC_API_KEY": "sk-ant-fake", "OPENROUTER_API_KEY": "or-fake",
              "GH_TOKEN": "ghp_fake", "GITHUB_TOKEN": "ghs_fake", "AWS_SECRET_ACCESS_KEY": "aws-fake",
              "AWS_ACCESS_KEY_ID": "AKIAFAKE", "HTTPS_PROXY": "http://u:p@proxy", "SSH_AUTH_SOCK": "/tmp/agent",
              "HERMES_HOME": "/fake/hermes", "HERMES_KANBAN_DB": "/fake/kanban.db", "HERMES_KANBAN_TASK": "t_fake",
              "HERMES_DELEGATED_CHILD_CONTEXT": "1", "FACTONIO_MUTANT_FILE": "x.py"}
ALLOWED_ENV = {"LC_ALL": "C.UTF-8", "LC_CTYPE": "C.UTF-8", "TZ": "UTC", "SSL_CERT_FILE": "/fake/ca.pem",
               "FACTONIO_FORMAL_TRACE_JSONL": "/ci/trace.jsonl", "FACTONIO_PARALLEL_HOOKS": "0"}
ENV_DUMP = f"{shlex.quote(sys.executable)} -c \"import json, os; print(json.dumps(dict(os.environ)))\""
LEAK_EXIT = f"{shlex.quote(sys.executable)} -c \"import os, sys; sys.exit(3 if set({sorted(SECRET_ENV)!r}) " \
            "& set(os.environ) else 0)\""


class TestMinimalSubprocessEnv(unittest.TestCase):
    """Target-repository commands inherit only `SUBPROCESS_ENV_ALLOWLIST` + `LC_*` (+ explicit extras)."""

    def assert_minimal(self, env: dict[str, str]) -> None:
        self.assertFalse(set(SECRET_ENV) & set(env), sorted(set(SECRET_ENV) & set(env)))
        self.assertLessEqual(ALLOWED_ENV.items(), env.items())
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))

    def test_pure_filter_over_an_explicit_base(self):
        from factonio.foundation.git_cli import SUBPROCESS_ENV_ALLOWLIST, minimal_subprocess_env
        from factonio.harness import SUBPROCESS_ENV_ALLOWLIST as reexported, minimal_subprocess_env as fn

        self.assertIs(reexported, SUBPROCESS_ENV_ALLOWLIST)
        self.assertIs(fn, minimal_subprocess_env)
        self.assertFalse(set(SECRET_ENV) & SUBPROCESS_ENV_ALLOWLIST)
        self.assertFalse({k for k in SUBPROCESS_ENV_ALLOWLIST if k.startswith("HERMES_")})
        base = {**SECRET_ENV, **ALLOWED_ENV, "PATH": "/bin", "LC": "x", "lc_all": "x", "Path": "y"}
        self.assertEqual(minimal_subprocess_env(base=base), {**ALLOWED_ENV, "PATH": "/bin"})
        self.assertEqual(minimal_subprocess_env({"PATH": "/x", "NEW": "1"}, base=base),
                         {**ALLOWED_ENV, "PATH": "/x", "NEW": "1"})
        self.assertEqual(minimal_subprocess_env(base={}), {})
        self.assertEqual(base["GH_TOKEN"], "ghp_fake")  # the input mapping is never mutated
        with mock.patch.dict(os.environ, {**SECRET_ENV, **ALLOWED_ENV}):
            self.assert_minimal(minimal_subprocess_env())

    def test_hooks_doctor_read_only_probes_and_default_runs_never_leak_secrets(self):
        from factonio.harness import _runtime, read_only_probes, run_read_only_probes, run_harness_hooks

        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {**SECRET_ENV, **ALLOWED_ENV}), \
                mock.patch("factonio.harness.runtime_parts.host_lock.host_lock_dir", return_value=home / "locks"):
            for hook in ({"name": "plain", "kind": "static_check", "command": ENV_DUMP},
                         {**_health(max_crap=4), "command": ENV_DUMP}):
                res = run_harness_hooks(home, hooks=[hook], base_ref="HEAD")
                env = json.loads(res["results"][0]["stdout"])
                self.assert_minimal(env)
                self.assertEqual((env["FACTONIO_BASE_REF"], env["PYTHONDONTWRITEBYTECODE"]), ("HEAD", "1"))
            self.assertEqual(json.loads(run_harness_hooks(home, hooks=[{**_health(), "command": ENV_DUMP}])
                                        ["results"][0]["stdout"])["FACTONIO_CHANGED_ONLY"], "1")
            hook_env = _runtime.hook_env({"name": "p", "kind": "static_check", "command": "true"}, None)
            self.assertIsInstance(hook_env, dict)
            self.assert_minimal(hook_env)
            doctor = _runtime.run_doctor_default(home, [ENV_DUMP])
            self.assert_minimal(json.loads(doctor["results"][0]["stdout"]))
            self.assert_minimal(json.loads(_runtime.run_command_default(ENV_DUMP, home, 30)["stdout"]))
            explicit = _runtime.run_command_default(ENV_DUMP, home, 30, {"ONLY": "1"})
            self.assertEqual(json.loads(explicit["stdout"])["ONLY"], "1")
            fmap = [{"id": "q", "read_only": True, "commands": [LEAK_EXIT]}]
            probe_res = run_read_only_probes(home, feature_map=fmap)
            self.assertTrue(probe_res["ok"], probe_res["errors"])
            self.assertEqual(probe_res["ran"], 1)
            probe = read_only_probes.run_read_only_probe(home, ENV_DUMP, [], False, 30)
            self.assertTrue(probe["ok"], probe)

    def test_proofs_inherit_the_minimal_env(self):
        from factonio.harness import prove_probe_sensitivity

        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {**SECRET_ENV, **ALLOWED_ENV}):
            res = prove_probe_sensitivity(str(home), command=LEAK_EXIT, negative_command="exit 1")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["positive_result"]["exit_code"], 0)


def _transcript(cmd: str) -> list[dict[str, Any]]:
    return [{"tool": "terminal", "args": {"command": cmd}}]


class TestBlackboxScriptAllowlist(unittest.TestCase):
    ALLOWED = ("python3 holdout/props.py", "python3 holdout/sub/props.py --seed 3",
               "uv run --with hypothesis python3 holdout/props.py",
               "uv run --with hypothesis==6.131.9 python3 holdout/props.py", "node holdout/check.mjs",
               "node holdout/check.js", "node holdout/check.cjs", "python3 $PWD/holdout/props.py",
               "python3 /home/u/.hermes/plugin-data/factonio/runs/t1/holdout/props.py")
    DENIED = ("python3 holdout/../src/app.py", "python3 src/app.py", "python3 holdout/*.py", "python3 holdout/p?.py",
              "python3 ~/holdout/p.py", "python3 holdout/p.py @args", "python3 @holdout/p.py",
              "python3 holdout/p.py ../secret", "python3 -c 'print(1)'", "python3 -m holdout.props",
              "python3 'holdout\\p.py'", "python3 holdout/p.txt", "python3 holdout", "node -e 1",
              "node --eval 1 holdout/x.mjs", "node --import x holdout/x.mjs", "node holdout/x.mjs --require=y",
              "node holdout/x.mjs -r y", "node holdout/x.ts", "node src/app.js", "python3 /tmp/holdout/p.py",
              "/runs/t/holdout/pytest", "/runs/t/holdout/echo hi", "uv run --with ../x python3 holdout/p.py")

    def test_verify_blackbox_may_execute_only_normalized_hidden_scripts(self):
        from factonio.evals.eval_skills import audit_barrier_leaks

        for cmd in self.ALLOWED:
            res = audit_barrier_leaks(_transcript(cmd), phase="verify-blackbox")
            self.assertTrue(res["clean"], (cmd, res["findings"]))
        for cmd in self.DENIED:
            self.assertFalse(audit_barrier_leaks(_transcript(cmd), phase="verify-blackbox")["clean"], cmd)

    def test_holdout_blind_phases_never_run_hidden_scripts(self):
        from factonio.evals.eval_skills import _TRUSTED_BIN_DIRS, audit_barrier_leaks

        self.assertEqual(_TRUSTED_BIN_DIRS, frozenset({"/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"}))
        for phase in ("implement", "design", "verify-diff"):
            for cmd in (*self.ALLOWED, *self.DENIED):
                res = audit_barrier_leaks(_transcript(cmd), phase=phase)
                self.assertFalse(res["clean"], (phase, cmd))
            for cmd in self.ALLOWED[:7]:
                rules = {f["rule"] for f in audit_barrier_leaks(_transcript(cmd), phase=phase)["findings"]}
                self.assertEqual(rules, {"holdout_access"}, (phase, cmd))


def _func(src: str) -> Any:
    import ast

    return code_health.functions(ast.parse(src))[0]


DISPATCH = "def f(k):\n" + "".join(
    f"    {'if' if i == 0 else 'elif'} k == {i}:\n        return {i}\n" for i in range(12)) + "    else:\n        return -1\n"
# CC 13 `match` dispatch; `{guard}` is spliced onto `case 5` (empty: genuinely flat).
MATCH_DISPATCH = "def f(k, y):\n    match k:\n" + "".join(
    f"        case {i}{{guard}}:\n            return {i}\n" if i == 5 else f"        case {i}:\n            return {i}\n"
    for i in range(11)) + "        case _:\n            return -1\n"


def _run_health_file(src: str) -> tuple[int, dict[str, Any]]:
    """Exit code and report of the public CLI on one module holding ``src`` (``--files``, max_crap 10)."""
    with isolated_hermes_home() as home:
        path = home / "m.py"
        path.write_text(src, encoding="utf-8")
        return _run_tool("--files", str(path), "--max-crap", "10")


class TestCodeHealthCheckAnalysis(unittest.TestCase):
    def test_complexity_matches_ruff_counting(self):
        src = ("def f(xs):\n    def g():\n        return 1\n    for x in xs:\n        if x and g():\n            pass\n"
               "        elif x:\n            pass\n    try:\n        pass\n    except ValueError:\n        pass\n"
               "    except OSError:\n        pass\n    else:\n        pass\n    while xs:\n        break\n"
               "    match xs:\n        case 1:\n            pass\n        case _:\n            pass\n"
               "    return [y for y in xs if y]\n")
        # 1 + nested def + for + if + elif + 2 handlers + try-else + while + 2 cases (bool ops / comprehensions: 0)
        self.assertEqual(code_health.complexity(_func(src)), 11)

    def test_flat_dispatch_is_the_only_exemption(self):
        report = code_health.analyze_source("m.py", DISPATCH, max_crap=10)
        self.assertEqual(([e["function"] for e in report["exempt"]], report["violations"]), (["f"], []))
        self.assertEqual(report["checked"][0]["complexity"], 13)
        looped = DISPATCH.replace("        return 3\n", "        for _ in k:\n            pass\n        return 3\n")
        nested = DISPATCH.replace("        return 3\n", "        if k:\n            return 3\n")
        mixed = DISPATCH + "    if k:\n        pass\n"
        boolean = DISPATCH.replace("k == 5:", "k == 5 or k == 50:")
        for src in (looped, nested, mixed.replace("    else:\n        return -1\n", "") + "    return 0\n", boolean):
            report = code_health.analyze_source("m.py", src, max_crap=10)
            self.assertEqual([v["function"] for v in report["violations"]], ["f"], src)

    def test_guarded_match_and_complex_if_tests_are_never_flat(self):
        flat_match = MATCH_DISPATCH.format(guard="")
        report = code_health.analyze_source("m.py", flat_match, max_crap=10)
        self.assertEqual(([e["function"] for e in report["exempt"]], report["violations"]), (["f"], []))
        self.assertEqual(report["checked"][0]["complexity"], 13)
        guards = (" if any(j for j in range(k))", " if k and y", " if (1 if y else 0)", " if y")
        for guard in guards:
            src = MATCH_DISPATCH.format(guard=guard)
            report = code_health.analyze_source("m.py", src, max_crap=10)
            self.assertEqual(([v["function"] for v in report["violations"]], report["exempt"]), (["f"], []), src)
            self.assertEqual(_run_health_file(src)[0], 1, src)
        for test in ("any(j for j in range(k))", "k in [j for j in range(3)]", "k == {j: j for j in y}",
                     "k == {j for j in y}", "(1 if y else 0)", "(lambda: k if y else 0)()"):
            src = DISPATCH.replace("k == 5:", f"{test}:")
            report = code_health.analyze_source("m.py", src, max_crap=10)
            self.assertEqual(([v["function"] for v in report["violations"]], report["exempt"]), (["f"], []), src)
            self.assertEqual(_run_health_file(src)[0], 1, src)
        self.assertEqual(_run_health_file(DISPATCH)[0], 0)
        self.assertEqual(_run_health_file(flat_match)[0], 0)

    def test_crap_uses_function_coverage_when_measured(self):
        src = "def f(a, b, c):\n    if a:\n        return 1\n    if b:\n        return 2\n    if c:\n        return 3\n    return 4\n"
        statements = [2, 3, 4, 5, 6, 7, 8]
        full = code_health.analyze_source("m.py", src, max_crap=10,
                                          file_cov={"executed_lines": statements, "missing_lines": []})
        self.assertEqual((full["checked"][0]["crap"], full["violations"]), (4.0, []))
        none = code_health.analyze_source("m.py", src, max_crap=10,
                                          file_cov={"executed_lines": [], "missing_lines": statements})
        self.assertEqual(none["checked"][0]["crap"], 20.0)
        self.assertEqual([v["function"] for v in none["violations"]], ["f"])
        self.assertEqual(code_health.analyze_source("m.py", src, max_crap=10)["checked"][0]["crap"], 4.0)
        untouched = code_health.analyze_source("m.py", src, max_crap=1, changed={20})
        self.assertEqual(untouched["checked"], [])

    def test_coverage_json_paths_and_diff_parsing(self):
        with isolated_hermes_home() as home:
            report = home / "coverage.json"
            report.write_text(json.dumps({"files": {"a.py": {"executed_lines": [1]},
                                                    str(home / "b" / "c.py"): {"executed_lines": [2]},
                                                    "/elsewhere/x.py": {}}}), encoding="utf-8")
            loaded = code_health.load_coverage(str(report), home)
            self.assertEqual(sorted(loaded), ["a.py", "b/c.py"])
        diff = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,0 +2,3 @@\n+a\n@@ -9 +12 @@\n-x\n+y\n"
                "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-z\n")
        self.assertEqual(code_health.hunk_lines(diff), {1, 2, 3, 4, 12})
        # A deletion-only hunk keeps both surviving neighbours of the removed lines in scope.
        self.assertEqual(code_health.hunk_lines("@@ -12 +11,0 @@\n-z\n"), {11, 12})
        self.assertEqual(code_health.hunk_lines("@@ -1 +0,0 @@\n-z\n"), {1})
        self.assertEqual(code_health.jscpd_command(["-x.py"], 5)[-2:], ["--", "-x.py"])
        self.assertEqual(code_health.jscpd_command(["a.py"], 5)[:3], ["npx", "--yes", "jscpd@4.0.5"])
        self.assertIn("--threshold", code_health.jscpd_command(["a.py"], 5))


# CC 13: six `if`s and six loops, so even the static floor (CRAP = CC) exceeds max_crap 10.
COMPLEX = "def busy(a, b, c, d, e, f):\n" + "".join(
    f"    if {v}:\n        a += 1\n    for _ in range(2):\n        b += 1\n" for v in "abcdef") + "    return a\n"


def _run_tool(*argv: str) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = code_health.main([*argv, "--json", "--no-dry"])
    return code, json.loads(out.getvalue()) if out.getvalue().strip() else {}


# CC 12 (eleven `if`s) with three plain statements to delete: first, middle and last.
CC12_LINES = (["def busy(a):", "    x = 0"] + [f"    if a > {i}:\n        a += {i}" for i in range(6)] + ["    y = 1"]
              + [f"    if a < {i}:\n        a -= {i}" for i in range(5)] + ["    return a"])
CC12 = "\n".join(CC12_LINES) + "\n"
CLEAN_G = "def g(a):\n    return a * 2\n\n\n"


class TestCodeHealthCheckCli(unittest.TestCase):
    def test_changed_functions_only_read_only_and_fail_closed(self):
        with isolated_hermes_home() as home:
            repo = _new_repo(home, {"pkg/legacy.py": COMPLEX, "tests/test_big.py": COMPLEX, "README.md": "x\n"})
            _git(repo, "branch", "-M", "main")
            self.assertEqual(_run_tool("--root", str(repo))[0], 0)  # empty diff against HEAD
            _git(repo, "checkout", "-q", "-b", "feature")
            _write(repo, "pkg/legacy.py", COMPLEX + "\n\ndef tiny():\n    return 1\n")
            _write(repo, "tests/test_big.py", COMPLEX + "\n# touched\n")
            _commit_all(repo, "touch")
            status = _git(repo, "status", "--porcelain", "--ignored")
            index = _index_fingerprint(repo)
            code, report = _run_tool("--root", str(repo), "--base", "main")
            self.assertEqual(code, 0, report)
            self.assertEqual([c["function"] for c in report["checked"]], ["tiny"])
            _write(repo, "pkg/new.py", COMPLEX)
            code, report = _run_tool("--root", str(repo), "--base", "main")
            self.assertEqual(code, 1)
            self.assertEqual([(v["path"], v["function"]) for v in report["violations"]], [("pkg/new.py", "busy")])
            self.assertEqual(_run_tool("--root", str(repo), "--all")[0], 1)
            (repo / "pkg" / "new.py").unlink()
            self.assertEqual(_index_fingerprint(repo), index)
            self.assertEqual(_git(repo, "status", "--porcelain", "--ignored"), status)
            self.assertEqual(_run_tool("--root", str(repo), "--base", "no-such-ref")[0], 2)
            with mock.patch.dict(os.environ, {"FACTONIO_BASE_REF": "--output=x"}):
                self.assertEqual(_run_tool("--root", str(repo))[0], 2)
            self.assertEqual(_run_tool("--root", str(home / "not-a-repo"))[0], 2)

    def test_deletion_only_edits_keep_the_enclosing_function_in_scope(self):
        """Fix round 6: a `+N,0` hunk (statement deleted) no longer drops the edited function from `--base`."""
        with isolated_hermes_home() as home:
            repo = _new_repo(home, {"pkg/mod.py": CLEAN_G + CC12})
            original = CLEAN_G + CC12
            deleted = {"first": "    x = 0\n", "middle": "    y = 1\n", "last": "    return a\n"}
            cases = {name: original.replace(line, "", 1) for name, line in deleted.items()}
            cases["mixed"] = original.replace("    return a * 2\n", "    a += 1\n    return a * 2\n").replace(
                "    y = 1\n", "", 1)
            for name, src in cases.items():
                self.assertNotEqual(src, original, name)
                _write(repo, "pkg/mod.py", src)
                code, report = _run_tool("--root", str(repo), "--base", "HEAD")
                self.assertEqual(code, 1, (name, report))
                self.assertEqual([v["function"] for v in report["violations"]], ["busy"], name)
                checked = sorted(e["function"] for e in report["checked"])
                self.assertEqual(checked, ["busy", "g"] if name == "mixed" else ["busy"], name)
                self.assertEqual(_run_tool("--root", str(repo), "--all")[0], 1, name)
                _git(repo, "checkout", "--", "pkg/mod.py")

    def test_unicode_quoted_and_tab_filenames_stay_in_the_changed_scope(self):
        """Git quotes such paths in ``+++ b/...`` headers; NUL-delimited names keep them in the CRAP / DRY scope."""
        for name in ("café.py", 'my "file".py', "tab\tmod.py"):
            for initial in ({}, {f"pkg/{name}": "x = 1\n"}):  # added, then modified
                with self.subTest(name=name, modified=bool(initial)), isolated_hermes_home() as home:
                    repo = _new_repo(home, {"README.md": "x\n", **initial})
                    _write(repo, f"pkg/{name}", COMPLEX)
                    _commit_all(repo, "complex")
                    changed = _run_tool("--root", str(repo), "--base", "HEAD~1")
                    whole = _run_tool("--root", str(repo), "--all")
                    for code, report in (changed, whole):
                        self.assertEqual(code, 1, report)
                        self.assertEqual([(v["path"], v["function"]) for v in report["violations"]],
                                         [(f"pkg/{name}", "busy")])
                    self.assertEqual(changed[1]["files"], [f"pkg/{name}"])

    def test_environment_configures_the_hook(self):
        with isolated_hermes_home() as home:
            repo = _new_repo(home, {"pkg/m.py": "x = 1\n"})
            _write(repo, "pkg/m.py", COMPLEX)
            env = {"FACTONIO_BASE_REF": "HEAD", "FACTONIO_MAX_CRAP": "100", "FACTONIO_CHANGED_ONLY": "1"}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(_run_tool("--root", str(repo))[0], 0)
            with mock.patch.dict(os.environ, {**env, "FACTONIO_MAX_CRAP": "5"}):
                self.assertEqual(_run_tool("--root", str(repo))[0], 1)

    def test_files_and_skip_dry_target_explicit_files_and_fail_closed(self):
        """Fix round 5: `--files` checks every function of the named files; `--skip-dry` aliases `--no-dry`."""
        with isolated_hermes_home() as home:
            _write(home, "pkg/flat.py", DISPATCH)
            _write(home, "pkg/busy.py", COMPLEX)

            def tool(*argv: str) -> tuple[int, dict[str, Any]]:
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = code_health.main([*argv, "--json"])
                return code, json.loads(out.getvalue()) if out.getvalue().strip() else {}

            code, report = tool("--root", str(home), "--files", "pkg/flat.py", "--skip-dry")
            self.assertEqual((code, report["files"], report["base"]), (0, ["pkg/flat.py"], None), report)
            self.assertEqual(([e["function"] for e in report["exempt"]], report["dry"]["ran"]), (["f"], False))
            code, report = tool("--root", str(home), "--files", str(home / "pkg" / "busy.py"), "pkg/flat.py",
                                "--skip-dry")
            self.assertEqual((code, report["files"]), (1, ["pkg/busy.py", "pkg/flat.py"]), report)
            self.assertEqual([(v["path"], v["function"]) for v in report["violations"]], [("pkg/busy.py", "busy")])
            self.assertEqual(tool("--root", str(home), "--files", "pkg/busy.py", "--skip-dry", "--max-crap", "100")[0],
                             0)
            for bad in ("pkg/missing.py", "pkg"):
                self.assertEqual(tool("--root", str(home), "--files", bad, "--skip-dry"), (2, {}), bad)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                code_health.parse_args(["--files"])
            self.assertTrue(code_health.parse_args(["--no-dry"]).no_dry)
            self.assertEqual(code_health.parse_args(["--skip-dry"]).no_dry, True)
            defaults = code_health.parse_args([])
            self.assertEqual((defaults.files, defaults.no_dry, defaults.root), (None, False, "."))
            with mock.patch.object(code_health, "dry_check", return_value={"ran": True, "ok": False, "files": 2}) as dry:
                code, report = tool("--root", str(home), "--files", "pkg/flat.py", "pkg/busy.py", "--max-crap", "100",
                                    "--max-clone-percent", "5")
            self.assertEqual((code, report["dry"]["ok"]), (1, False))
            dry.assert_called_once_with(home.resolve(), ["pkg/busy.py", "pkg/flat.py"], 5.0)

    @unittest.skipUnless(shutil.which("npx"), "the DRY clone check runs npx --yes jscpd@4.0.5")
    def test_dry_clone_check_rejects_duplicated_changed_files(self):
        block = "".join(f"def f{i}(a, b):\n    total = a + b * {i}\n    total = total - {i} + a * b\n"
                        f"    return total if total > {i} else total * 2\n\n\n" for i in range(12))
        with isolated_hermes_home() as home:
            repo = _new_repo(home, {"README.md": "x\n"})
            _write(repo, "pkg/one.py", block)
            _write(repo, "pkg/two.py", block)
            report = code_health.dry_check(repo, ["pkg/one.py", "pkg/two.py"], 5)
            self.assertTrue(report["ran"])
            self.assertFalse(report["ok"], report)
            self.assertTrue(code_health.dry_check(repo, ["pkg/one.py"], 5)["ok"])
            with contextlib.redirect_stdout(io.StringIO()):
                files = ["--root", str(repo), "--max-clone-percent", "5", "--files"]
                self.assertEqual(code_health.main([*files, "pkg/one.py", "pkg/two.py", "--json"]), 1)
                self.assertEqual(code_health.main([*files, "pkg/one.py", "--json"]), 0)
            self.assertEqual(sorted(p.name for p in repo.iterdir()), [".git", "README.md", "pkg"])


class TestArchitectureTemplateCli(unittest.TestCase):
    def test_write_baseline_check_and_json_modes(self):
        with isolated_hermes_home() as home:
            repo = _new_repo(home, LEGACY_PY)
            baseline = home / "baseline.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(arch_template.main(["--root", str(repo), "--baseline", str(baseline), "--json"]), 1)
            self.assertIn("new import cycle: pkg.a -> pkg.b", json.loads(out.getvalue())["violations"])
            self.assertEqual(arch_template.main(["--root", str(repo), "--baseline", str(baseline),
                                                 "--write-baseline"]), 0)
            from factonio.harness.profiles import compute_python_architecture_baseline

            from factonio.harness import SKIP_DIRS, _walk_files
            from factonio.harness.profiles import python_source_paths

            # The template's walk and the baseline the harness computes at init scan the same files.
            self.assertEqual(arch_template.SKIP_DIRS, SKIP_DIRS)
            self.assertEqual(arch_template.source_paths(repo), python_source_paths(_walk_files(repo)[0]))
            sources = {p: (repo / p).read_text(encoding="utf-8") for p in arch_template.source_paths(repo)}
            self.assertEqual(json.loads(baseline.read_text(encoding="utf-8")),
                             compute_python_architecture_baseline(sources))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(arch_template.main(["--root", str(repo), "--baseline", str(baseline)]), 0)
            data = json.loads(baseline.read_text(encoding="utf-8"))
            baseline.write_text(json.dumps({**data, "enforce_sdp": True, "sdp_violations": []}), encoding="utf-8")
            # `app.core` (I = 1/3: two dependents) imports `app.volatile` (I = 2/3): an instability inversion.
            _write(repo, "app/a.py", "import app.core\n")
            _write(repo, "app/b.py", "import app.core\n")
            _write(repo, "app/core.py", "import app.volatile\n")
            _write(repo, "app/volatile.py", "import app.x\nimport app.y\n")
            _write(repo, "app/x.py", "")
            _write(repo, "app/y.py", "")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = arch_template.main(["--root", str(repo), "--baseline", str(baseline)])
            self.assertEqual(code, 1)
            self.assertIn("new SDP violation: app.core -> app.volatile", out.getvalue())
            baseline.write_text("[1]", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(arch_template.main(["--root", str(repo), "--baseline", str(baseline)]), 2)
                baseline.write_text("{", encoding="utf-8")
                self.assertEqual(arch_template.main(["--root", str(repo), "--baseline", str(baseline)]), 2)


class TestVerificationSkillContracts(unittest.TestCase):
    def _skill(self, name: str) -> str:
        return (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")

    def test_define_requires_core_vs_shell_and_verification_rung(self):
        text = self._skill("define")
        for needle in ("Core vs. Shell (Humble Object)", "Deep-module guardrail", "Verification Rung",
                       "`DB/Schema constraint -> Types -> Architecture -> Code Health -> Use-Case Property Test -> "
                       "Formal Spec`", "**Prose only, never executable:**", "public CLI / HTTP / UI entrypoints"):
            self.assertIn(needle, text)
        self.assertNotIn("Executable boundary scripts", text)

    def test_verify_diff_adds_deterministic_checks_and_keeps_contracts(self):
        text = self._skill("verify-code")
        for needle in ("Deterministic Rungs First", "DB/Schema invariants", "No shadow policy in adapters",
                       "Gate & ratchet integrity", "Gate-Integrity Audit", "MUST KILL", "Certainty Ladder", "dropped"):
            self.assertIn(needle, text)

    def test_one_domain_core_guidance_rejects_client_side_mirrors(self):
        for rel, needles in (
            ("skills/define/references/api-and-client-design.md", (
                "**One Domain Core (zero client-side mirroring):**", "**Never gate mutations on display strings:**",
                "**Rollout skew is transport-only, never domain mirroring:**", "`capabilities[]`",
                "- Thin client boundary: ")),
            ("skills/define/SKILL.md", ("name the **single** backend pure decision core",
                                        "never a second domain core")),
            ("skills/build/SKILL.md", ("never port or mirror backend domain rules into frontend/UI code",
                                       "derived state and action eligibility come from the API")),
            ("skills/verify-code/SKILL.md", ("13. **No shadow policy in adapters:**",
                                             "any mutation gated on a display string, is a blocking `reject`")),
            ("skills/verify-code/references/review-reference.md", (
                "**Zero client-side domain mirroring:**", "mutation gated on a display string (badge label), is a "
                "blocking `reject`")),
            ("AGENTS.md", ("- One Domain Core: ",)),
            ("docs/ARCHITECTURE.md", ("Thin Presentation Adapter", "Pure Presentation Helpers")),
        ):
            with self.subTest(rel=rel):
                text = (PLUGIN_ROOT / rel).read_text(encoding="utf-8")
                for needle in needles:
                    self.assertIn(needle, text)

    def test_scale_cache_singleflight_bootstrap_guidance_is_pinned(self):
        for rel, heading, needles in (
            ("skills/define/references/api-and-client-design.md", "## 6. Scale and cache discipline", (
                "seeded multi-parent growing history", "**No per-row scan over another growing collection:**",
                "index the other collection once by the scope key", "**Deduplicate before expensive per-row transforms:**",
                "**Per-entity cache grain:**", "only that entity's inputs", "never a global store/directory fingerprint",
                "an unrelated write keeps every other entity warm", "**Singleflight shared read caches:**",
                "coalesces concurrent misses for one key into one computation", "exceptions are never cached",
                "**Bootstrap never blocks scoped reads:**", "never wait on it")),
            ("skills/define/references/api-and-client-design.md", "### API & Client Contract\n", (
                "- Scale: <growth axis>; <index/dedupe>; <cache key grain>; <singleflight>; <bootstrap not blocking>\n",)),
            ("skills/verify-code/references/review-reference.md", "## API and Client Contract Audit", (
                "**Scale and cache discipline:**", "no per-row scan over another growing collection (index it once by the scope key)",
                "deduplicate before expensive per-row transforms (scrubbing, parsing)",
                "per-entity cache keys hold only that entity's inputs, never a global store/directory fingerprint",
                "coalesce concurrent misses (singleflight) and never cache exceptions",
                "scoped UI reads never wait on a heavy global status/bootstrap aggregate")),
            ("skills/verify-behavior/references/harness-and-verdict-reference.md", "## API and Client Behavioral Probes", (
                "**Scale, cache grain, and bootstrap:**", "seed a realistic multi-parent growing history",
                "After one unrelated write, other cached reads stay warm",
                "N concurrent reads right after an invalidation finish in ~1x one read, not Nx", "no stampede",
                "with the global status/bootstrap aggregate slow or pending, scoped views still render their content",
                "**Growing-store complexity:**", "read latency tracks its own rows, not the total entity count",
                "never a per-row scan over another growing collection", "deduplication before expensive per-row transforms",
                "**Shared-read failures are never cached:**", "every waiting caller gets the error",
                "the next read recomputes and succeeds rather than replaying the cached error")),
            ("skills/onboard/references/onboard-reference.md", "### Scale budgets", (
                "existing `otel_traces` parser (no new report parser)", "an `o11y_check` hook runs a seeded-scale probe",
                "emits OTLP spans", '"parser": "otel_traces"', '"max_p95_duration_ms": 500', '"max_duration_ms": 2000',
                "Raising or unbounding either budget is gate loosening")),
            ("skills/define/references/spec-and-modes-reference.md", "- **`perf` (benchmark-checklist):**", (
                "Name a seeded-scale benchmark", "for API/store-backed Repositories, an `o11y_check` latency budget",
                "`max_p95_duration_ms` / `max_duration_ms`")),
        ):
            with self.subTest(rel=rel, heading=heading):
                section = (PLUGIN_ROOT / rel).read_text(encoding="utf-8").split(heading, 1)[1].split("\n## ", 1)[0]
                for needle in needles:
                    self.assertIn(needle, section)
        onboard = (PLUGIN_ROOT / "skills/onboard/references/onboard-reference.md").read_text(encoding="utf-8")
        self.assertLess(onboard.index("| `otel_traces` ("), onboard.index("### Scale budgets"))

    def test_verify_blackbox_never_executes_holdouts_and_reports_only_behavior(self):
        text = self._skill("verify-behavior")
        for needle in ("**Prose Holdouts only:**", "never execute a file from `holdout/`",
                       "Report only the observable behavioral failure, never scenario text or file names"):
            self.assertIn(needle, text)
        for gone in ("python3 <script>.py", "node <script>.mjs", "executable hidden scripts"):
            self.assertNotIn(gone, text)


if __name__ == "__main__":
    unittest.main()
