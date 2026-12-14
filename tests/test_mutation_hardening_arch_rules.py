"""Zero-I/O mutation-hardening tests for the dependency-rule surface of `harness_profiles`: the adopt-first
`architecture_linters` capability rows, the Rust workspace hint on `deps-rust` and the SARIF-reporting `architecture` /
`architecture-js` starter hooks.

Listed for `src/factonio/harness/profiles.py` in `.factonio/mutation_manifest.json`: the `mutation-core` hook reruns
this module once per injected mutant, so it stays pure in-memory (stdlib `unittest` + `factonio` pure modules only).
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from factonio.harness import profiles as hp  # noqa: E402

# (name, stack, binary, command, patterns, deps, installs) of every adopt-first architecture linter row.
ARCH_LINTER_ROWS: tuple[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    ("go-arch-lint", "go", "go-arch-lint", "go-arch-lint check", (".go-arch-lint.yml", ".go-arch-lint.yaml"), (), ()),
    ("cargo-modules", "rust", "cargo-modules", "cargo modules dependencies --lib --acyclic", (), (), ()),
    ("netarchtest", "dotnet", "dotnet", "dotnet test", (), (), ()),
    ("archunitnet", "dotnet", "dotnet", "dotnet test", (), (), ()),
    ("deptrac", "php", "deptrac", "vendor/bin/deptrac analyse", ("deptrac.yaml", "deptrac.yml", "depfile.yaml"),
     ("qossmic/deptrac", "qossmic/deptrac-shim", "deptrac/deptrac"), ("vendor/bin/deptrac",)),
    ("phpat", "php", "phpstan", "vendor/bin/phpstan analyse", (), ("phpat/phpat",), ("vendor/bin/phpstan",)),
    ("packwerk", "ruby", "packwerk", "bundle exec packwerk check", ("packwerk.yml",), (), ()),
    ("boundary", "elixir", "mix", "mix compile --warnings-as-errors", (), (), ()),
)
# Probe evidence: (name, manifests that configure it, manifests that must not).
PROBES: tuple[tuple[str, dict[str, Any], dict[str, Any]], ...] = (
    ("netarchtest", {"dotnet_proj": '<PackageReference Include="netarchtest.rules" />'},
     {"dotnet_proj": '<PackageReference Include="NetArchTest.Rulesx" />', "gemfile": "NetArchTest.Rules"}),
    ("archunitnet", {"dotnet_proj": '<PackageReference Include="TngTech.ArchUnitNET" />'},
     {"dotnet_proj": '<PackageReference Include="TngTech.ArchUnitNETx" />', "mix_exs": "TngTech.ArchUnitNET"}),
    ("packwerk", {"gemfile": 'gem "Packwerk"'}, {"gemfile": 'gem "rails"', "mix_exs": "packwerk"}),
    ("boundary", {"mix_exs": "{:boundary, \"~> 0.10\"}"},
     {"mix_exs": "{:boundaryx, \"~> 1\"} boundary", "gemfile": ":boundary"}),
)


def _spec(name: str) -> hp.CapabilitySpec:
    (spec,) = (s for s in hp.CAPABILITY_SPECS if s.category == "architecture_linters" and s.name == name)
    return spec


def _which_none(_binary: str) -> Optional[str]:
    return None


class TestArchitectureLinterRowsHardening(unittest.TestCase):
    def test_rows_are_exact_and_probe_only_where_declared(self) -> None:
        for name, stack, binary, command, patterns, deps, installs in ARCH_LINTER_ROWS:
            with self.subTest(tool=name):
                spec = _spec(name)
                self.assertEqual((spec.stack, spec.binary, spec.command, spec.patterns, spec.deps, spec.installs,
                                  spec.gradle_task), (stack, binary, command, patterns, deps, installs, None))
                self.assertEqual(spec.probe is not None, name in {p[0] for p in PROBES})
        self.assertTrue({"vendor/bin/deptrac", "vendor/bin/phpstan"} <= set(hp.LOCAL_INSTALL_PATHS))

    def test_probes_match_only_their_manifest_evidence(self) -> None:
        for name, positive, negative in PROBES:
            probe = _spec(name).probe
            assert probe is not None
            with self.subTest(tool=name):
                self.assertTrue(probe(positive))
                self.assertFalse(probe(negative))
                self.assertFalse(probe({}))

    def test_detection_lists_evidence_and_local_installs_without_path_adoption(self) -> None:
        caps = hp.detect_capabilities({"deptrac.yaml", "src/App.php"}, manifests={}, stack_profiles=["php"],
                                      which=_which_none, local_installs=("vendor/bin/phpstan",))
        self.assertEqual([(e["name"], e["configured"], e["installed"], e["paths"])
                          for e in caps["architecture_linters"]],
                         [("deptrac", True, False, ["deptrac.yaml"]), ("phpat", False, True, [])])
        go = hp.detect_capabilities({".go-arch-lint.yaml"}, manifests={}, stack_profiles=["go"], which=_which_none)
        self.assertEqual([e["name"] for e in go["architecture_linters"]], ["go-arch-lint"])
        self.assertEqual(hp.toolkit_metadata({"stack_profiles": ["go"], "capabilities": go})["go"]["adopted"],
                         ["go-arch-lint"])
        rust = hp.detect_capabilities(set(), manifests={}, stack_profiles=["rust"],
                                      which=lambda b: "/bin/x" if b == "cargo-modules" else None)
        self.assertEqual(rust["architecture_linters"], [{
            "name": "cargo-modules", "stack": "rust", "configured": False, "installed": True,
            "command": "cargo modules dependencies --lib --acyclic", "paths": []}])
        self.assertNotIn("adopted", hp.toolkit_metadata({"stack_profiles": ["rust"], "capabilities": rust})["rust"])


# (name, stack, binary, command, patterns, deps, installs, gradle_task, probed) of every optional-stack test runner.
TEST_RUNNER_ROWS: tuple[tuple[Any, ...], ...] = (
    ("maven-surefire", "jvm", "mvn", "mvn -B test", ("pom.xml",), (), (), "test", False),
    ("gradle-test", "jvm", "gradle", "gradle test",
     ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"), (), (), "test", False),
    ("dotnet-test", "dotnet", "dotnet", "dotnet test", (), (), (), None, True),
    ("phpunit", "php", "phpunit", "vendor/bin/phpunit", ("phpunit.xml", "phpunit.xml.dist"), ("phpunit/phpunit",),
     ("vendor/bin/phpunit",), None, False),
    ("rspec", "ruby", "rspec", "bundle exec rspec", (".rspec", "spec/spec_helper.rb"), (), (), None, True),
    ("minitest", "ruby", "rake", "bundle exec rake test", ("test/test_helper.rb",), (), (), None, True),
    ("exunit", "elixir", "mix", "mix test", ("test/test_helper.exs",), (), (), None, False),
    ("ctest", "cpp", "ctest", "ctest --test-dir build --output-on-failure", ("CMakeLists.txt",), (), (), None, False),
)
RUNNER_PROBES: tuple[tuple[str, dict[str, Any], dict[str, Any]], ...] = (
    ("dotnet-test", {"dotnet_proj": '<PackageReference Include="Microsoft.NET.Test.Sdk" />'},
     {"dotnet_proj": '<PackageReference Include="Microsoft.NET.Test.Sdkx" />', "gemfile": "Microsoft.NET.Test.Sdk"}),
    ("rspec", {"gemfile": 'gem "RSpec-Rails"'}, {"gemfile": 'gem "rails"', "mix_exs": "rspec"}),
    ("minitest", {"gemfile": 'gem "Minitest"'}, {"gemfile": 'gem "rspec"', "mix_exs": "minitest"}),
)


def _cap(name: str, configured: bool = True, installed: bool = False, command: Optional[str] = None) -> dict[str, Any]:
    return {"name": name, "configured": configured, "installed": installed, "command": command or f"run-{name}"}


def _stack_hooks(caps: dict[str, list[dict[str, Any]]], stacks: list[str],
                 files: tuple[str, ...] = ()) -> dict[str, dict[str, Any]]:
    return {h["name"]: h for h in hp._optional_stack_hooks({"capabilities": caps}, stacks, files)}


class TestOptionalStackTestRunnersHardening(unittest.TestCase):
    def test_rows_are_exact_and_probe_only_where_declared(self) -> None:
        specs = {s.name: s for s in hp.CAPABILITY_SPECS if s.category == "test_runners"}
        for name, stack, binary, command, patterns, deps, installs, task, probed in TEST_RUNNER_ROWS:
            with self.subTest(tool=name):
                spec = specs[name]
                self.assertEqual((spec.stack, spec.binary, spec.command, spec.patterns, spec.deps, spec.installs,
                                  spec.gradle_task, spec.probe is not None),
                                 (stack, binary, command, patterns, deps, installs, task, probed))
        self.assertIn("vendor/bin/phpunit", hp.LOCAL_INSTALL_PATHS)
        for name, positive, negative in RUNNER_PROBES:
            probe = specs[name].probe
            assert probe is not None
            with self.subTest(probe=name):
                self.assertTrue(probe(positive))
                self.assertFalse(probe(negative))
                self.assertFalse(probe({}))

    def test_detection_resolves_maven_and_gradle_runners(self) -> None:
        def runners(files: set[str], which: Any = _which_none) -> dict[str, tuple[Any, ...]]:
            out = hp.detect_capabilities(files, manifests={}, stack_profiles=["jvm"], which=which)["test_runners"]
            return {e["name"]: (e["configured"], e["installed"], e["command"]) for e in out}

        self.assertEqual(runners({"pom.xml"}), {"maven-surefire": (True, False, "mvn -B test")})
        self.assertEqual(runners({"pom.xml"}, lambda b: f"/bin/{b}"),
                         {"maven-surefire": (True, True, "mvn -B test"), "gradle-test": (False, True, "gradle test")})
        self.assertEqual(runners({"build.gradle.kts", "gradlew"}), {"gradle-test": (True, True, "./gradlew test")})
        self.assertEqual(runners({"settings.gradle"}), {"gradle-test": (True, False, "gradle test")})
        self.assertEqual(runners({"svc/pom.xml"}), {})

    def test_pack_test_hooks_adopt_the_configured_runner(self) -> None:
        stacks = ["jvm", "dotnet", "php", "ruby", "elixir", "cpp"]
        fallback = {n: (h["kind"], h["command"], h["optional"]) for n, h in _stack_hooks({}, stacks).items()
                    if n.startswith("tests-")}
        self.assertEqual(fallback, {
            "tests-jvm": ("custom", "mvn -B test", True), "tests-dotnet": ("custom", "dotnet test", True),
            "tests-php": ("custom", "vendor/bin/phpunit", True), "tests-ruby": ("custom", "bundle exec rspec", True),
            "tests-elixir": ("custom", "mix test", True),
            "tests-cpp": ("custom", "ctest --test-dir build --output-on-failure", True)})
        self.assertEqual(_stack_hooks({}, ["jvm"], ("gradlew",))["tests-jvm"]["command"], "./gradlew test")
        jvm = _stack_hooks({"test_runners": [_cap("maven-surefire", False), _cap("gradle-test")]}, ["jvm"])
        self.assertEqual(jvm["tests-jvm"]["command"], "run-gradle-test")
        ruby = {"test_runners": [_cap("minitest", installed=True)]}
        tests_ruby = _stack_hooks(ruby, ["ruby"])["tests-ruby"]
        self.assertEqual((tests_ruby["command"], tests_ruby["optional"]), ("run-minitest", True))
        self.assertTrue(tests_ruby["description"].startswith("RSpec tests, else Minitest via rake test."))
        self.assertIn("make it required", tests_ruby["description"])
        both = {"test_runners": [_cap("minitest"), _cap("rspec")]}
        self.assertEqual(_stack_hooks(both, ["ruby"])["tests-ruby"]["command"], "run-rspec")


# (stack, hook, capability, fallback command, description) of every dedicated-CLI pack architecture hook.
PACK_ARCH_HOOKS: tuple[tuple[str, str, str, str, str], ...] = (
    ("ruby", "architecture-ruby", "packwerk", "bundle exec packwerk check",
     "Packwerk package boundaries from packwerk.yml."),
    ("php", "architecture-php", "deptrac", "vendor/bin/deptrac analyse", "Deptrac layer rules from deptrac.yaml."),
    ("elixir", "architecture-elixir", "boundary", "mix compile --warnings-as-errors",
     "Boundary rules enforced by the compiler."),
)
EMBEDDED = ("archunit", "konsist", "netarchtest", "archunitnet", "phpat")


class TestPackArchitectureHooksHardening(unittest.TestCase):
    def test_pack_rows_bind_dedicated_cli_linters_only(self) -> None:
        rows = [r for r in hp._optional_stack_hook_rows() if r[3] == "architecture_linters"]
        self.assertEqual(rows, [(s, n, "architecture", "architecture_linters", c, cmd, d)
                                for s, n, c, cmd, d in PACK_ARCH_HOOKS])
        self.assertFalse({r[4] for r in hp._optional_stack_hook_rows()} & set(EMBEDDED))

    def test_architecture_rows_need_a_configured_capability(self) -> None:
        stacks = [s for s, *_ in PACK_ARCH_HOOKS]
        for caps in ({}, {"architecture_linters": [_cap(c, configured=False, installed=True)
                                                   for _, _, c, _, _ in PACK_ARCH_HOOKS]}):
            with self.subTest(caps=caps):
                self.assertFalse({n for _, n, *_ in PACK_ARCH_HOOKS} & set(_stack_hooks(caps, stacks)))
        for stack, name, capability, _, description in PACK_ARCH_HOOKS:
            with self.subTest(hook=name):
                plain = _stack_hooks({"architecture_linters": [_cap(capability)]}, [stack])[name]
                self.assertEqual(plain, {"name": name, "kind": "architecture", "command": f"run-{capability}",
                                         "optional": True, "description": description})
                ready = _stack_hooks({"architecture_linters": [_cap(capability, installed=True)]}, [stack])[name]
                self.assertEqual(ready["description"], description + READY_NOTE)
                self.assertNotIn(name, _stack_hooks({"architecture_linters": [_cap(capability)]}, ["cpp"]))
        configured = {"code_health_tools": [_cap("deptrac")]}
        self.assertNotIn("architecture-php", _stack_hooks(configured, ["php"]))

    def test_embedded_linters_scaffold_no_hook_of_their_own(self) -> None:
        caps = {"architecture_linters": [_cap(n, installed=True) for n in EMBEDDED]}
        hooks, _ = hp.scaffold_hooks_for_profile({"stack_profiles": ["jvm", "dotnet", "php"], "capabilities": caps})
        self.assertEqual([h["name"] for h in hooks if h["kind"] == "architecture"], ["architecture"])
        self.assertFalse(any(n in h["name"] for h in hooks for n in EMBEDDED))


GO_TEXTS = {n: "# t\n" for n in hp.GO_STARTERS}
GO_ARCH_LINT_DESC = "go-arch-lint component rules from .go-arch-lint.yml."


class TestGoArchLintHookHardening(unittest.TestCase):
    def _names(self, *caps: dict[str, Any]) -> tuple[list[str], dict[str, dict[str, Any]]]:
        hooks, _ = hp._go_hooks({"capabilities": {"architecture_linters": list(caps)}}, GO_TEXTS)
        return [h["name"] for h in hooks], {h["name"]: h for h in hooks}

    def test_only_a_configured_go_arch_lint_adds_its_own_hook(self) -> None:
        base, base_hooks = self._names()
        self.assertEqual(base, ["go-vet", "lint-go", "architecture-go", "tests-go", "code-health-go",
                                "property-tests-go"])
        self.assertEqual(self._names(_cap("go-arch-lint", configured=False, installed=True))[0], base)
        names, hooks = self._names(_cap("go-arch-lint"))
        self.assertEqual(names, ["go-vet", "lint-go", "architecture-go", "architecture-go-arch-lint", "tests-go",
                                 "code-health-go", "property-tests-go"])
        self.assertEqual(hooks["architecture-go-arch-lint"], {
            "name": "architecture-go-arch-lint", "kind": "architecture", "command": "go-arch-lint check",
            "optional": True, "description": GO_ARCH_LINT_DESC})
        self.assertEqual(hooks["architecture-go"], base_hooks["architecture-go"])
        ready = self._names(_cap("go-arch-lint", installed=True))[1]["architecture-go-arch-lint"]
        self.assertEqual(ready["description"], GO_ARCH_LINT_DESC + READY_NOTE)
        with_depguard = self._names(_cap("depguard"), _cap("go-arch-lint"))[1]
        self.assertIn("--enable-only depguard", with_depguard["architecture-go"]["command"])
        self.assertEqual(with_depguard["architecture-go-arch-lint"]["command"], "go-arch-lint check")


class TestRustWorkspaceHintHardening(unittest.TestCase):
    TEXTS = {"crap_check.py": "C", "clippy.toml": "K", "deny.toml": "D"}
    BASE = "cargo-deny bans, licenses and sources (crate-boundary wrappers in deny.toml)."

    def _deps(self, *configured: str) -> dict[str, Any]:
        entries = [{"name": n, "configured": True, "installed": True} for n in configured]
        hooks, _ = hp._rust_hooks({"capabilities": {"architecture_linters": entries}}, self.TEXTS)
        (deps,) = (h for h in hooks if h["name"] == "deps-rust")
        return deps

    def test_workspace_appends_one_fixed_sentence_and_keeps_the_command(self) -> None:
        plain, workspace = self._deps(), self._deps("rust-workspace")
        self.assertEqual((plain["description"], workspace["description"]), (self.BASE, self.BASE + hp.RUST_WORKSPACE_HINT))
        self.assertEqual(hp.RUST_WORKSPACE_HINT,
                         " Cargo workspace: ban member-crate edges with the commented workspace recipe"
                         " (`deny = [{ crate, wrappers }]`) in the deny.toml starter.")
        self.assertEqual(workspace["command"], plain["command"])
        self.assertEqual(workspace["command"], "cargo deny --config .factonio/deny.toml check bans licenses sources")
        adopted = self._deps("rust-workspace", "cargo-deny")
        self.assertEqual(adopted["command"], "cargo deny check bans licenses sources")
        self.assertTrue(adopted["description"].startswith(self.BASE + hp.RUST_WORKSPACE_HINT + " Configured"))


PY_SARIF = "build/factonio/architecture-python.sarif"
PY_ARCH_DESC = ("Ratcheted ADP (no new cycles) + Pure Core (no new I/O imports) + optional layers / forbidden edges vs "
                "architecture_baseline.json, which may only shrink vs FACTONIO_BASE_REF (SARIF report).")
JS_TEXTS = {n: f"<{n}>" for n in hp.JS_STARTERS}
MK, RAW, JS_SARIF = "mkdir -p build/factonio && ", "build/factonio/depcruise.json", "build/factonio/architecture-js.sarif"
CONVERT = f" > {RAW} && python3 .factonio/depcruise_to_sarif.py {RAW} {JS_SARIF}"
JS_ARCH_DESC = "dependency-cruiser rules (ratcheted by the known-violations baseline)."
READY_NOTE = " Configured and installed here: make it required once it passes on this repository."


def _cruiser(**cap: Any) -> dict[str, Any]:
    return {"name": "dependency-cruiser", "configured": True, "installed": True, **cap}


class TestArchitectureSarifWiringHardening(unittest.TestCase):
    def test_python_planned_architecture_hook_is_required_and_reports_sarif(self) -> None:
        self.assertEqual((hp.ARCHITECTURE_SARIF, hp.ARCHITECTURE_COMMAND), (
            PY_SARIF, f"mkdir -p build/factonio && python3 .factonio/architecture_check.py --sarif {PY_SARIF}"))
        hooks, planned = hp._python_hooks({}, set(), {}, "T", {"crap_check.py": "C"})
        self.assertEqual(hooks[0], {"name": "architecture", "kind": "architecture", "command": hp.ARCHITECTURE_COMMAND,
                                    "optional": False, "description": PY_ARCH_DESC,
                                    "report": {"parser": "sarif", "path": PY_SARIF}})
        self.assertEqual(planned[hp.ARCHITECTURE_CHECK], "T")
        own, own_planned = hp._python_hooks({}, {hp.ARCHITECTURE_TEST}, {}, None, {"crap_check.py": "C"})
        self.assertEqual(own[0], {"name": "architecture", "kind": "architecture", "optional": False,
                                  "command": "python3 -m unittest tests/test_architecture_invariants.py -v",
                                  "description": "Repository architecture invariants test."})
        self.assertNotIn(hp.ARCHITECTURE_CHECK, own_planned)

    def test_reports_are_omitted_when_the_sarif_parser_is_unregistered(self) -> None:
        with mock.patch.object(hp.REPORT_PARSER_REGISTRY, "has", return_value=False):
            hooks, _ = hp._python_hooks({}, set(), {}, "T", {"crap_check.py": "C"})
            arch = hp._js_arch_hook({}, set(), {}, JS_TEXTS)
        self.assertNotIn("report", hooks[0])
        self.assertNotIn("report", arch)
        self.assertEqual(hooks[0]["command"], hp.ARCHITECTURE_COMMAND)

    def test_js_starters_register_the_converter(self) -> None:
        self.assertEqual(hp.JS_STARTERS, ("crap_check.py", "baseline_ratchet.py", "oxlintrc.json",
                                          "oxlint-complexity.json", "dependency-cruiser.cjs",
                                          "dependency-cruiser-known-violations.json", "depcruise_to_sarif.py"))
        self.assertIs(hp.STACK_STARTERS["js_ts"], hp.JS_STARTERS)

    def test_js_starter_branch_converts_json_to_sarif_then_ratchets(self) -> None:
        planned: dict[str, str] = {}
        arch = hp._js_arch_hook(_cruiser(paths=[]), {"lib/a.js", "x/src/b.js"}, planned, JS_TEXTS)
        known = ".factonio/dependency-cruiser-known-violations.json"
        self.assertEqual(arch, {
            "name": "architecture-js", "kind": "architecture", "optional": True, "description": JS_ARCH_DESC,
            "command": f"{MK}npx --no-install depcruise --config .factonio/dependency-cruiser.cjs --ignore-known "
                       f"{known} --output-type json .{CONVERT} && python3 .factonio/baseline_ratchet.py {known}",
            "report": {"parser": "sarif", "path": JS_SARIF}})
        self.assertEqual(planned, {f".factonio/{n}": f"<{n}>" for n in (
            "dependency-cruiser.cjs", "dependency-cruiser-known-violations.json", "depcruise_to_sarif.py",
            "baseline_ratchet.py")})
        src = hp._js_arch_hook({}, {"src/a.ts"}, {}, JS_TEXTS)
        self.assertIn(f"--output-type json src{CONVERT} && python3 ", src["command"])

    def test_js_adopted_branch_keeps_the_rules_file_and_optional_ratchet(self) -> None:
        cfg = ".dependency-cruiser.cjs"
        planned: dict[str, str] = {}
        ratcheted = hp._js_arch_hook(_cruiser(paths=[cfg, "other.cjs"]), {hp.KNOWN_VIOLATIONS, "src/a.js"}, planned,
                                     JS_TEXTS)
        self.assertEqual(ratcheted["command"], f"{MK}npx --no-install depcruise --config {cfg} --ignore-known "
                         f"{hp.KNOWN_VIOLATIONS} --output-type json src{CONVERT} && python3 "
                         f".factonio/baseline_ratchet.py {hp.KNOWN_VIOLATIONS}")
        self.assertEqual(sorted(planned), [".factonio/baseline_ratchet.py", ".factonio/depcruise_to_sarif.py"])
        self.assertEqual((ratcheted["optional"], ratcheted["description"], ratcheted["report"]),
                         (True, JS_ARCH_DESC + READY_NOTE, {"parser": "sarif", "path": JS_SARIF}))
        planned = {}
        plain = hp._js_arch_hook(_cruiser(paths=[cfg], installed=False), {"src/a.js"}, planned, JS_TEXTS)
        self.assertEqual(plain["command"], f"{MK}npx --no-install depcruise --config {cfg} --output-type json src"
                         f"{CONVERT}")
        self.assertEqual((list(planned), plain["description"]), ([".factonio/depcruise_to_sarif.py"], JS_ARCH_DESC))
        with self.assertRaisesRegex(ValueError, r"templates/depcruise_to_sarif\.py is required"):
            hp._js_arch_hook(_cruiser(paths=[cfg]), set(), {}, {})

    def test_js_hooks_place_the_architecture_hook_and_its_starters(self) -> None:
        hooks, planned = hp._js_hooks({}, {"src/a.ts"}, JS_TEXTS)
        self.assertEqual(hooks[4], hp._js_arch_hook({}, {"src/a.ts"}, {}, JS_TEXTS))
        self.assertEqual(planned, {f".factonio/{n}": f"<{n}>" for n in hp.JS_STARTERS})


# (name, stack, binary, command, patterns) of every dedicated adopt-first formal verifier row.
FORMAL_VERIFIER_ROWS: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    ("kani", "rust", "cargo-kani", "env RUSTC_WRAPPER= cargo kani", ()),
    ("lean4", "any", "lake", "lake build", ("lakefile.lean", "lakefile.toml", "lean-toolchain")),
    ("cbmc", "any", "cbmc", "cbmc --unwinding-assertions", (".cbmc.json", "cbmc.json", "proofs/cbmc/", "cbmc/")),
)
# Root `Cargo.toml` tables that are (and are not) Kani evidence.
KANI_CARGO: tuple[dict[str, Any], ...] = (
    {"package": {"metadata": {"kani": {}}}},
    {"workspace": {"metadata": {"kani": {"flags": {"default-unwind": "8"}}}}},
    {"dependencies": {"kani": "0.1"}},
    {"dev-dependencies": {"kani-verifier": "0.68"}},
    {"target": {"cfg(kani)": {"dev-dependencies": {"kani_verifier": "*"}}}},
    {"dependencies": {"verifier": {"package": "kani-verifier"}}},
    {"lints": {"rust": {"unexpected_cfgs": {"level": "warn", "check-cfg": ["cfg(fuzzing)", "cfg(kani)"]}}}},
    {"workspace": {"lints": {"rust": {"unexpected_cfgs": {"check-cfg": ["cfg(kani)"]}}}}},
)
NOT_KANI_CARGO: tuple[Any, ...] = (
    None, "kani", {}, {"package": {"name": "kani", "metadata": {"docs": {}}}},
    {"workspace": {"members": ["kani"], "metadata": {"kanix": {}}}}, {"metadata": {"kani": {}}},
    {"dependencies": {"kanix": "1", "kani_tools": "1"}},
    {"lints": {"rust": {"unexpected_cfgs": {"check-cfg": "cfg(kani)"}}}},
    {"lints": {"rust": {"unexpected_cfgs": {"check-cfg": ["cfg(kani_x)"]}}}},
    {"lints": {"clippy": {"unexpected_cfgs": {"check-cfg": ["cfg(kani)"]}}}},
    {"workspace": {"lints": {"rust": {"unexpected_cfg": {"check-cfg": ["cfg(kani)"]}}}}},
)


def _formal(files: set[str], stacks: list[str], cargo: Any = None, which: Any = _which_none) -> list[dict[str, Any]]:
    return hp.detect_capabilities(files, manifests={"cargo_toml": cargo}, stack_profiles=stacks,
                                  which=which)["formal_verifiers"]


class TestFormalVerifierRowsHardening(unittest.TestCase):
    def test_rows_are_exact_and_only_kani_probes(self) -> None:
        specs = {s.name: s for s in hp.CAPABILITY_SPECS if s.category == "formal_verifiers"}
        self.assertEqual(sorted(specs), ["cbmc", "kani", "lean4", "quint", "tlc"])
        for name, stack, binary, command, patterns in FORMAL_VERIFIER_ROWS:
            with self.subTest(tool=name):
                spec = specs[name]
                self.assertEqual((spec.stack, spec.binary, spec.command, spec.patterns, spec.deps, spec.installs,
                                  spec.gradle_task, spec.probe is not None),
                                 (stack, binary, command, patterns, (), (), None, name == "kani"))

    def test_kani_probe_reads_only_root_cargo_evidence(self) -> None:
        probe = hp._cargo_uses_kani
        for cargo in KANI_CARGO:
            with self.subTest(cargo=cargo):
                self.assertTrue(probe({"cargo_toml": cargo}))
        for cargo in NOT_KANI_CARGO:
            with self.subTest(cargo=cargo):
                self.assertFalse(probe({"cargo_toml": cargo}))
        self.assertFalse(probe({"pyproject": {"project": {"dependencies": ["kani"]}}, "package_json": {
            "dependencies": {"kani": "1"}}, "requirements": "kani-verifier\n"}))

    def test_detection_needs_repository_evidence_and_never_adopts_a_path_binary(self) -> None:
        kani = _formal(set(), ["rust"], KANI_CARGO[0])
        self.assertEqual(kani, [{"name": "kani", "stack": "rust", "configured": True, "installed": False,
                                 "command": "env RUSTC_WRAPPER= cargo kani", "paths": []}])
        self.assertEqual(hp.toolkit_metadata({"stack_profiles": ["rust"], "capabilities": {
            "formal_verifiers": kani}})["rust"]["adopted"], ["kani"])
        self.assertEqual(_formal(set(), ["python"], KANI_CARGO[0]), [])
        for pattern in FORMAL_VERIFIER_ROWS[1][4] + ("cbmc.json", ".cbmc.json", "proofs/cbmc/Makefile",
                                                      "cbmc/proofs/run.py"):
            with self.subTest(path=pattern):
                (entry,) = _formal({pattern, "README.md"}, ["generic"])
                self.assertEqual((entry["configured"], entry["installed"], entry["paths"]), (True, False, [pattern]))
        self.assertEqual(_formal({"src/cbmc.c", "lean/lean-toolchain", "proofs/cbmc", "docs/lakefile.lean"},
                                 ["generic"]), [])
        on_path = _formal({"src/lib.rs"}, ["rust"], {"package": {"name": "x"}},
                          which=lambda b: f"/bin/{b}" if b in {"cargo-kani", "lake", "cbmc"} else None)
        self.assertEqual([(e["name"], e["stack"], e["configured"], e["installed"], e["command"]) for e in on_path], [
            ("cbmc", "any", False, True, "cbmc --unwinding-assertions"),
            ("kani", "rust", False, True, "env RUSTC_WRAPPER= cargo kani"),
            ("lean4", "any", False, True, "lake build")])
        toolkit = hp.toolkit_metadata({"stack_profiles": ["rust"], "capabilities": {"formal_verifiers": on_path}})
        self.assertNotIn("kani", toolkit.get("rust", {}).get("adopted", []))

    def test_formal_verifiers_never_scaffold_a_hook(self) -> None:
        texts = {n: f"<{n}>" for n in hp.RUST_STARTERS}
        files = ("Cargo.toml", "lakefile.lean", "cbmc.json")
        for stacks in (["rust"], ["generic"]):
            with self.subTest(stacks=stacks):
                bare = hp.scaffold_hooks_for_profile({"stack_profiles": stacks, "capabilities": {}}, files=files,
                                                     starter_texts=texts)
                every = _formal(set(files), stacks, KANI_CARGO[0], which=lambda b: f"/bin/{b}")
                self.assertEqual(len(every), 5 if stacks == ["rust"] else 4)
                self.assertEqual(hp.scaffold_hooks_for_profile(
                    {"stack_profiles": stacks, "capabilities": {"formal_verifiers": every}}, files=files,
                    starter_texts=texts), bare)
                self.assertNotIn("formal_spec", {h["kind"] for h in bare[0]})


class TestClassifyHookReferencesHardening(unittest.TestCase):
    """`classify_hook_references`: which `.factonio/` paths in declared hook commands `harness init` plans or refuses."""

    ARCH = (".factonio/architecture_check.py", ".factonio/architecture_baseline.json")

    def test_partitions_starters_architecture_and_other_references(self) -> None:
        hooks: list[dict[str, Any]] = [
            {"command": "golangci-lint -c .factonio/golangci.yml && python3 .factonio/architecture_check.py "
                        "--config=.factonio/x.cjs src/.factonio/y .dependency-cruiser.json .factonio/harness.json"},
            {"command": ["python3", ".factonio/crap_check.py", 7, ".factonio/verify.md", "--in=.factonio/z.py"]},
            {"name": "no-command"},
        ]
        self.assertEqual(hp.classify_hook_references(hooks, self.ARCH),
                         (["crap_check.py", "golangci.yml"], True, [".factonio/x.cjs", ".factonio/z.py"]))

    def test_no_architecture_reference_and_baseline_alone(self) -> None:
        self.assertEqual(hp.classify_hook_references([{"command": "python3 .factonio/clippy.toml"}], self.ARCH),
                         (["clippy.toml"], False, []))
        self.assertEqual(hp.classify_hook_references([{"command": "cat .factonio/architecture_baseline.json"}],
                                                     self.ARCH), ([], True, []))


if __name__ == "__main__":
    unittest.main()
