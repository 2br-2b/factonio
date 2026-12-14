"""Zero-I/O mutation-hardening tests for the polyglot `harness_profiles` / `harness/schema` surface
(Tier-2 stacks, split-folder subprojects, multiline CI / GitLab / justfile parsing, route and CLI discovery).

Split from `tests/test_mutation_hardening_core.py` (whose LOC is ratcheted) and listed next to it for
`harness_profiles.py` in `.factonio/mutation_manifest.json`: the `mutation-core` hook reruns this module once per
injected mutant, so it stays pure in-memory (stdlib `unittest` + `factonio` pure modules only).
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from factonio.harness import profiles as hp
from factonio.harness import markdown as hm
from factonio.harness import schema as hs
from tests.test_mutation_hardening_core import _STARTER_TEXTS, _empty_caps, _which_none


class TestHarnessProfilesStackOrderHardening(unittest.TestCase):
    def test_stack_profile_order_and_generic_fallback(self) -> None:
        self.assertEqual([p.id for p in hp.STACK_PROFILES],
                         ["python", "js_ts", "go", "rust", "jvm", "dotnet", "ruby", "php", "elixir", "cpp", "generic"])
        self.assertEqual(hp.detect_stack_profiles(["make"], {"README.md"}), ["generic"])


class TestHarnessProfilesRustStarterHardening(unittest.TestCase):
    """`_rust_hooks` (split from `tests/test_mutation_hardening_core.py`, whose LOC is ratcheted)."""

    TEXTS = {"crap_check.py": "C", "clippy.toml": "K", "deny.toml": "D"}

    def test_rust_hooks(self) -> None:
        entries = [{"name": "rust-workspace", "configured": True, "installed": True},
                   {"name": "proptest", "configured": True, "installed": False}]
        hooks, planned = hp._rust_hooks({"capabilities": {"architecture_linters": entries,
                                                          "property_frameworks": entries}}, self.TEXTS)
        self.assertEqual([(h["name"], h["command"]) for h in hooks[-2:]],
                         [("architecture-rust", "cargo check --workspace"), ("property-tests-rust", "cargo test")])
        self.assertEqual([h["name"] for h in hooks[:4]], ["lint-rust", "tests-rust", "deps-rust", "code-health-rust"])
        self.assertEqual([h["description"].endswith("on this repository.") for h in hooks],
                         [False, False, False, False, True, False])
        self.assertEqual(planned, {f".factonio/{n}": t for n, t in self.TEXTS.items()})
        self.assertEqual(hooks[2]["command"], "cargo deny --config .factonio/deny.toml check bans licenses sources")
        cov, out = "build/factonio/coverage-rust.info", "build/factonio"
        self.assertEqual([hooks[i]["command"] for i in (0, 1, 3)], [
            f"mkdir -p {out} && cargo clippy --workspace --all-targets --message-format=json -- -D warnings"
            f" > {out}/clippy.json; status=$?; clippy-sarif < {out}/clippy.json > {out}/clippy.sarif && exit $status",
            f"mkdir -p {out} && rm -f {cov} && cargo llvm-cov --workspace --lcov --output-path {out}/lcov.info"
            f" && cp {out}/lcov.info {cov}",
            f'mkdir -p {out} && CLIPPY_CONF_DIR="$PWD/.factonio" cargo clippy --workspace --all-targets'
            f" --message-format=json -- -A clippy::all -W clippy::cognitive_complexity > {out}/complexity-rust.json"
            f" && clippy-sarif < {out}/complexity-rust.json > {out}/complexity-rust.sarif && test -f {cov}"
            f" && python3 .factonio/crap_check.py --complexity {out}/complexity-rust.sarif --lcov {cov}"
            f" --out {out}/code-health-rust.json"])
        self.assertEqual({k: v for k, v in hooks[1].items() if k in ("exclusive", "report")},
                         {"exclusive": True, "report": {"parser": "lcov", "path": "build/factonio/lcov.info"}})
        self.assertEqual({k: v for k, v in hooks[3].items() if k not in ("name", "kind", "command", "description")},
                         {"optional": True, "max_crap": 10, "changed_only": True,
                          "report": {"parser": "code_health", "path": "build/factonio/code-health-rust.json"}})

    def test_rust_hooks_adopt_cargo_deny_and_note_ready_tools(self) -> None:
        def ready(*names: str) -> list[dict[str, Any]]:
            return [{"name": n, "configured": True, "installed": True} for n in names]
        caps = {"typecheckers": ready("cargo-clippy"), "linters": ready("clippy-sarif"),
                "test_runners": ready("cargo-llvm-cov"), "architecture_linters": ready("cargo-deny")}
        texts = {"crap_check.py": "C", "clippy.toml": "K"}
        hooks, planned = hp._rust_hooks({"capabilities": caps}, texts)
        self.assertEqual(planned, {".factonio/crap_check.py": "C", ".factonio/clippy.toml": "K"})
        self.assertEqual(hooks[2]["command"], "cargo deny check bans licenses sources")
        self.assertEqual([h["description"].endswith("on this repository.") for h in hooks],
                         [True, True, True, True, False, False])
        self.assertTrue(all(h["optional"] for h in hooks))
        unready = {"configured": False, "installed": True}
        for name, category, notes in (("clippy-sarif", "linters", [False, True, True, False]),
                                      ("cargo-clippy", "typecheckers", [False, True, True, False]),
                                      ("cargo-llvm-cov", "test_runners", [True, False, True, False])):
            with self.subTest(unready=name):
                partial = {**caps, category: [{"name": name, **unready}]}
                got = [h["description"].endswith("on this repository.") for h in hp._rust_hooks(
                    {"capabilities": partial}, texts)[0][:4]]
                self.assertEqual(got, notes)
        unconfigured_deny = {**caps, "architecture_linters": [{"name": "cargo-deny", **unready}]}
        with self.assertRaisesRegex(ValueError, "templates/deny.toml is required"):
            hp._rust_hooks({"capabilities": unconfigured_deny}, texts)
        for missing in texts:
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, f"templates/{missing} is required"):
                hp._rust_hooks({"capabilities": caps}, {n: t for n, t in texts.items() if n != missing})


class TestHarnessProfilesTier2Hardening(unittest.TestCase):
    def test_vendor_dirs_mirror_non_hidden_skip_dirs(self) -> None:
        self.assertEqual(hp._VENDOR_DIRS, {d for d in hs.SKIP_DIRS if not d.startswith(".")})
        self.assertEqual(hp.OPTIONAL_HOOK_STACKS, ("jvm", "dotnet", "ruby", "php", "elixir", "cpp"))
        self.assertEqual(hp.LOCKFILES, {"pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "package-lock.json",
                                        "uv.lock", "poetry.lock", "Pipfile.lock", "Cargo.lock", "go.sum",
                                        "Gemfile.lock", "composer.lock", "mix.lock", "packages.lock.json", "gradle.lockfile"})

    def test_manifest_names(self) -> None:
        files = {"pom.xml", "a/pom.xml", "a/b/c.txt", ".hidden/x", "tests/pom.xml", "spec/a", "node_modules/p.json",
                 "-x/y", "vendor/z", "b/Cargo.toml", "b/.env"}
        self.assertEqual(hp.manifest_names(files),
                         {"": {"pom.xml"}, "a": {"pom.xml"}, "b": {"Cargo.toml", ".env"}})
        self.assertEqual(hp.manifest_names(set()), {"": set()})
        self.assertFalse(hp._is_project_dir(""))
        for name in (".git", "-r", "tests", "__tests__", "build", "target"):
            self.assertFalse(hp._is_project_dir(name), name)
        self.assertTrue(hp._is_project_dir("api"))

    def test_matched_manifests(self) -> None:
        dotnet = next(p for p in hp.STACK_PROFILES if p.id == "dotnet")
        ruby = next(p for p in hp.STACK_PROFILES if p.id == "ruby")
        self.assertEqual(hp.matched_manifests(dotnet, {"b.csproj", "a.sln", ".sln", "x.fsproj", "x.cs", "sln"}),
                         ["a.sln", "b.csproj", "x.fsproj"])
        self.assertEqual(hp.matched_manifests(ruby, {"Gemfile", "g.gemspec", "Gemfile.bak"}), ["Gemfile", "g.gemspec"])
        python = hp.STACK_PROFILES[0]
        self.assertEqual(hp.matched_manifests(python, {"uv.lock", "x.toml"}), ["uv.lock"])
        self.assertEqual(hp.matched_manifests(hp.STACK_PROFILES[-1], {"a"}), [])

    def test_detect_stack_profiles_tier2_and_subdirs(self) -> None:
        cases: list[tuple[set[str], list[str]]] = [
            ({"pom.xml"}, ["jvm"]), ({"gradlew"}, ["jvm"]), ({"build.gradle.kts"}, ["jvm"]),
            ({"App.sln"}, ["dotnet"]), ({"src/App.csproj"}, ["dotnet"]), ({"a/b/App.csproj"}, ["generic"]),
            ({"x.gemspec"}, ["ruby"]), ({"composer.lock"}, ["php"]), ({"mix.exs"}, ["elixir"]),
            ({"CMakeLists.txt", "meson.build"}, ["cpp"]), ({"backend/uv.lock", "frontend/pnpm-lock.yaml"},
                                                            ["python", "js_ts"]),
            ({"tests/package.json", ".tools/go.mod", "vendor/Cargo.toml"}, ["generic"]),
        ]
        for files, expected in cases:
            with self.subTest(files=files):
                self.assertEqual(hp.detect_stack_profiles([], files), expected)
        self.assertEqual(hp.detect_stack_profiles(["jvm", "cpp", "elixir", "php", "dotnet"], set()),
                         ["jvm", "dotnet", "php", "elixir", "cpp"])

    def test_tier2_capabilities(self) -> None:
        manifests = {"pom_xml": "<artifactId>SpotBugs-maven</artifactId> checkstyle jqwik PITEST ktlint",
                     "dotnet_proj": '<PackageReference Include="FsCheck" />',
                     "dotnet_tools": '{"tools": {"dotnet-stryker": {}}}', "gemfile": "gem 'rubocop'",
                     "composer_json": {"require-dev": {"phpstan/phpstan": "^1", "vimeo/psalm": "5"},
                                       "require": {"infection/infection": "1"}},
                     "mix_exs": "{:credo, \"~> 1.7\"}, {:dialyxir, \"~> 1.4\"}"}
        out = hp.detect_capabilities(set(), manifests=manifests, stack_profiles=list(hp.OPTIONAL_HOOK_STACKS),
                                     which=_which_none)
        names = {c: [e["name"] for e in entries] for c, entries in out.items()}
        self.assertEqual(names["code_health_tools"], ["checkstyle", "credo", "ktlint", "rubocop", "spotbugs"])
        self.assertEqual(names["typecheckers"], ["dialyzer", "phpstan", "psalm"])
        self.assertEqual(names["property_frameworks"], ["fscheck", "jqwik"])
        self.assertEqual(names["mutation_tools"], ["infection", "pitest", "stryker-net"])
        self.assertTrue(all(not e["installed"] for entries in out.values() for e in entries))
        none = hp.detect_capabilities(set(), manifests={"pom_xml": "x", "mix_exs": "credo"},
                                      stack_profiles=list(hp.OPTIONAL_HOOK_STACKS), which=_which_none)
        self.assertEqual(none, _empty_caps())
        files = {".clang-tidy", "cppcheck.cfg", ".editorconfig", "phpstan.neon", ".rubocop.yml", ".credo.exs"}
        local = hp.detect_capabilities(files, manifests={}, stack_profiles=list(hp.OPTIONAL_HOOK_STACKS), which=_which_none,
                                       local_installs=["vendor/bin/infection"])
        self.assertEqual([e["name"] for e in local["code_health_tools"]],
                         ["clang-tidy", "cppcheck", "credo", "dotnet-format", "rubocop"])
        self.assertEqual([(e["name"], e["configured"], e["installed"]) for e in local["mutation_tools"]],
                         [("infection", False, True)])
        self.assertIn("vendor/bin/phpstan", hp.LOCAL_INSTALL_PATHS)
        self.assertFalse(hp._mentions(("a",), "x")({}))
        self.assertTrue(hp._mentions(("a", "b"), "x")({"b": "aXa"}))

    def test_dependency_names_composer(self) -> None:
        self.assertEqual(hp.dependency_names({"composer_json": {"require": {"PHP": "^8"},
                                                                 "require-dev": {"Vimeo/Psalm": "5"}}}),
                         {"php", "vimeo/psalm"})
        self.assertEqual(hp.dependency_names({"composer_json": {"require": ["x"]}}), {"x"})

    def test_jvm_gradle_runner(self) -> None:
        cases: list[tuple[set[str], Any]] = [
            ({"pom.xml", "build.gradle", "gradlew"}, None), ({"pom.xml", "mvnw"}, None), (set(), None),
            ({"gradlew"}, "./gradlew"), ({"build.gradle.kts", "gradlew"}, "./gradlew"), ({"build.gradle"}, "gradle"),
            ({"build.gradle.kts"}, "gradle"), ({"settings.gradle"}, "gradle"), ({"settings.gradle.kts"}, "gradle"),
            ({"settings.gradle", "a/pom.xml"}, "gradle"), ({"a/build.gradle.kts"}, "gradle"),
            ({"a/gradlew"}, "gradle"), ({"a/build.gradle", "b/pom.xml"}, None), ({"a/pom.xml"}, None),
            ({"a/b/build.gradle", "README.md"}, None), ({"tests/build.gradle", ".x/build.gradle"}, None),
            ({"gradle/libs.versions.toml"}, None), ({"a/build.gradle.kts.bak", "a/x"}, None),
        ]
        for files, expected in cases:
            with self.subTest(files=files):
                self.assertEqual(hp.jvm_gradle_runner(files), expected)
        self.assertEqual(hp.GRADLE_MARKERS, {"build.gradle", "build.gradle.kts", "settings.gradle",
                                             "settings.gradle.kts", "gradlew"})
        self.assertEqual(hp._GRADLE_TASKS, {"spotbugs": "spotbugsMain", "checkstyle": "checkstyleMain", "jqwik": "test",
                                            "pitest": "pitest", "detekt": "detekt", "ktlint-gradle": "ktlintCheck",
                                            "spotless": "spotlessCheck", "konsist": "test", "archunit": "test",
                                            "kotest-property": "test", "maven-surefire": "test", "gradle-test": "test"})
        self.assertIsNone(hp.CapabilitySpec("c", "n", "s").gradle_task)

    def _jvm_caps(self, files: set[str], text: str, *, key: str = "gradle_build",
                  which: Any = _which_none) -> dict[str, dict[str, Any]]:
        out = hp.detect_capabilities(files, manifests={key: text}, stack_profiles=["jvm"], which=which)
        return {e["name"]: e for entries in out.values() for e in entries}

    def test_jvm_capabilities_resolve_per_build_tool(self) -> None:
        text = ("io.gitlab.arturbosch.detekt org.jlleitschuh.gradle.ktlint com.diffplug.SPOTLESS Konsist ArchUnit "
                "io.kotest:kotest-property info.solidsoft.pitest checkstyle spotbugs jqwik")
        expected = {"detekt": "./gradlew detekt", "ktlint-gradle": "./gradlew ktlintCheck",
                    "spotless": "./gradlew spotlessCheck", "konsist": "./gradlew test", "archunit": "./gradlew test",
                    "kotest-property": "./gradlew test", "pitest": "./gradlew pitest",
                    "checkstyle": "./gradlew checkstyleMain", "spotbugs": "./gradlew spotbugsMain",
                    "jqwik": "./gradlew test", "ktlint": "ktlint", "gradle-test": "./gradlew test"}
        caps = self._jvm_caps({"build.gradle.kts", "gradlew"}, text)
        self.assertEqual({n: e["command"] for n, e in caps.items()}, expected)
        self.assertTrue(all(e["configured"] for e in caps.values()))
        self.assertEqual({n for n, e in caps.items() if e["installed"]}, set(expected) - {"ktlint"})
        bare = self._jvm_caps({"build.gradle"}, text)
        self.assertEqual(bare["pitest"]["command"], "gradle pitest")
        self.assertEqual({n for n, e in bare.items() if e["installed"]}, set())
        on_path = self._jvm_caps({"build.gradle"}, text, which=lambda b: "/bin/gradle" if b == "gradle" else None)
        self.assertEqual({n for n, e in on_path.items() if e["installed"]}, set(expected) - {"ktlint"})
        maven = self._jvm_caps({"pom.xml", "build.gradle", "gradlew"}, text, key="pom_xml")
        self.assertEqual({n: e["command"] for n, e in maven.items()},
                         {"detekt": "detekt --report sarif:build/reports/detekt/detekt.sarif",
                          "spotless": "mvn -B spotless:check", "konsist": "mvn -B test", "archunit": "mvn -B test",
                          "kotest-property": "mvn -B test", "pitest": "mvn -B org.pitest:pitest-maven:mutationCoverage",
                          "checkstyle": "mvn -B checkstyle:check", "spotbugs": "mvn -B spotbugs:check",
                          "jqwik": "mvn -B test", "ktlint": "ktlint", "ktlint-gradle": None,
                          "maven-surefire": "mvn -B test", "gradle-test": "gradle test"})
        self.assertTrue(all(not e["installed"] for e in maven.values()))
        self.assertTrue(maven["ktlint-gradle"]["configured"])
        mvn = self._jvm_caps({"pom.xml", "gradlew"}, "pitest", key="pom_xml", which=lambda b: f"/bin/{b}")
        self.assertEqual((mvn["pitest"]["installed"], mvn["spotless"]["installed"]), (True, True))
        self.assertNotIn("ktlint-gradle", mvn)
        self.assertEqual(self._jvm_caps({"pom.xml"}, "org.jlleitschuh.gradle.ktlint", key="gradle_build")
                         ["ktlint-gradle"]["command"], None)
        pom_only = self._jvm_caps({"pom.xml"}, "org.jlleitschuh.gradle.ktlint", key="pom_xml")["ktlint-gradle"]
        self.assertEqual((pom_only["configured"], pom_only["command"]), (True, None))
        self.assertEqual(self._jvm_caps({"build.gradle"}, "org.jlleitschuh.gradle.ktlint", key="pom_xml")
                         ["ktlint-gradle"]["command"], "gradle ktlintCheck")

    def test_jvm_capabilities_from_catalog_and_config_files(self) -> None:
        catalog = 'detekt = { id = "io.gitlab.arturbosch.detekt" }\nkp = "io.kotest:kotest-property:5"\n'
        caps = self._jvm_caps({"settings.gradle.kts"}, catalog, key="gradle_catalog")
        self.assertEqual(sorted(caps), ["detekt", "gradle-test", "kotest-property"])
        configs = self._jvm_caps({"build.gradle", "config/detekt/detekt.yml", "detekt.yml"}, "")
        self.assertEqual((sorted(configs), configs["detekt"]["paths"]),
                         (["detekt", "gradle-test"], ["config/detekt/detekt.yml", "detekt.yml"]))
        java = self._jvm_caps({"build.gradle.kts", "gradlew"}, "plugins { java; checkstyle }\n")
        self.assertEqual(sorted(java), ["checkstyle", "gradle-test"])
        self.assertEqual(sorted(self._jvm_caps({"build.gradle"}, "x")), ["gradle-test"])

    def test_jvm_build_probes_require_a_token_boundary(self) -> None:
        declared = ['id("checkstyle")', "apply plugin: 'checkstyle'", "plugins { java; checkstyle }",
                    "<artifactId>maven-checkstyle-plugin</artifactId>", "<artifactId>checkstyle</artifactId>",
                    "checkstyle {", "configFile = file('checkstyle.xml')", "config/checkstyle/checkstyle.xml",
                    "tasks.checkstyleMain", 'checkstyle = "10.12"', "CHECKSTYLE", "checkstyle_x", "checkstyle"]
        embedded = ["runtimeOnly(projects.ktlintCliReporterCheckstyle)", "myCheckstyle()", "ktlintcheckstylereporter",
                    "checkstyles", "checkstyle2", "Checkstyle9", "x9checkstyle", "Xcheckstyle"]
        probe = hp._declares(("a", "b"), "checkstyle")
        for text in declared:
            with self.subTest(text=text):
                self.assertTrue(probe({"a": None, "b": text}))
                self.assertIn("checkstyle", self._jvm_caps({"build.gradle.kts", "gradlew"}, text))
        for text in embedded:
            with self.subTest(text=text):
                self.assertFalse(probe({"a": text, "b": text}))
                self.assertNotIn("checkstyle", self._jvm_caps({"build.gradle.kts", "gradlew"}, text))
        self.assertFalse(probe({}))
        self.assertTrue(hp._declares(("a",), "a.b")({"a": "A.B"}))
        self.assertFalse(hp._declares(("a",), "a.b")({"a": "aXb"}))
        jvm = {s.name: s for s in hp.CAPABILITY_SPECS if s.stack == "jvm"}
        for name, hit, miss in (
                ("spotbugs", "SpotBugs-maven", "fooSpotbugs"),
                ("detekt", "detektPlugins(libs.x)", "notdetekt"),
                ("ktlint", "ktlint {", "ktlintx"),
                ("jqwik", "net.jqwik:jqwik:1", "jqwiks"),
                ("pitest", "info.solidsoft.pitest", "pitest2"),
                ("ktlint-gradle", "org.jlleitschuh.gradle.ktlint",
                 "xorg.jlleitschuh.gradle.ktlint"),
                ("spotless", "com.diffplug.SPOTLESS", "spotlessy"),
                ("konsist", "Konsist", "konsistent"),
                ("archunit", "ArchUnit", "archunits"),
                ("kotest-property", "io.kotest:kotest-property:5.9", "kotest-property2")):
            with self.subTest(name=name):
                self.assertTrue(jvm[name].probe({"gradle_catalog": hit}))
                self.assertFalse(jvm[name].probe({"pom_xml": miss, "gradle_build": miss, "gradle_catalog": miss}))
        for text in ("aFsCheckb", "xdotnet-strykery", "notrubocop", "xdialyxirx", "a:credob"):
            with self.subTest(text=text):
                manifests = {"dotnet_proj": text, "dotnet_tools": text, "gemfile": text, "mix_exs": text}
                out = hp.detect_capabilities(set(), manifests=manifests, stack_profiles=list(hp.OPTIONAL_HOOK_STACKS),
                                             which=_which_none)
                self.assertEqual(sum(len(v) for v in out.values()), 1)


class TestHarnessProfilesStackCommandsHardening(unittest.TestCase):
    def test_tier2_commands(self) -> None:
        cases: list[tuple[str, set[str], dict[str, list[str]]]] = [
            ("jvm", {"pom.xml"}, {"setup": [], "build": ["mvn -B -DskipTests package"], "test": ["mvn -B test"],
                                  "lint": []}),
            ("jvm", {"pom.xml", "mvnw"}, {"setup": [], "build": ["./mvnw -B -DskipTests package"],
                                          "test": ["./mvnw -B test"], "lint": []}),
            ("jvm", {"build.gradle", "gradlew"}, {"setup": [], "build": ["./gradlew assemble"],
                                                  "test": ["./gradlew test"], "lint": []}),
            ("jvm", {"build.gradle.kts"}, {"setup": [], "build": ["gradle assemble"], "test": ["gradle test"],
                                           "lint": []}),
            ("dotnet", {"a.sln"}, {"setup": ["dotnet restore"], "build": ["dotnet build"], "test": ["dotnet test"],
                                   "lint": ["dotnet format --verify-no-changes"]}),
            ("ruby", {"Gemfile"}, {"setup": ["bundle install"], "build": [], "test": ["bundle exec rake test"],
                                   "lint": []}),
            ("ruby", {"x.gemspec", ".rspec", ".rubocop.yml"},
             {"setup": [], "build": [], "test": ["bundle exec rspec"], "lint": ["bundle exec rubocop"]}),
            ("php", {"composer.json"}, {"setup": ["composer install"], "build": [], "test": [], "lint": []}),
            ("php", {"composer.json", "phpunit.xml.dist"},
             {"setup": ["composer install"], "build": [], "test": ["vendor/bin/phpunit"], "lint": []}),
            ("elixir", {"mix.exs"}, {"setup": ["mix deps.get"], "build": ["mix compile"], "test": ["mix test"],
                                     "lint": ["mix format --check-formatted"]}),
            ("cpp", {"CMakeLists.txt", "meson.build"},
             {"setup": ["cmake -S . -B build"], "build": ["cmake --build build"], "test": ["ctest --test-dir build --output-on-failure"], "lint": []}),
            ("cpp", {"meson.build"}, {"setup": ["meson setup build"], "build": ["meson compile -C build"],
                                      "test": ["meson test -C build"], "lint": []}),
            ("go", {"go.mod"}, {"setup": [], "build": ["go build ./..."], "test": ["go test ./..."], "lint": []}),
            ("rust", {"Cargo.toml"}, {"setup": [], "build": ["cargo build"], "test": ["cargo test"], "lint": []}),
        ]
        for stack, names, expected in cases:
            with self.subTest(stack=stack, names=names):
                self.assertEqual(hp.stack_commands(stack, names), expected)
        for stack, names in (("jvm", {"Gemfile"}), ("generic", {"x"}), ("nope", {"pom.xml"}), ("ruby", set())):
            with self.subTest(stack=stack):
                self.assertEqual(hp.stack_commands(stack, names), {})

    def test_python_and_node_commands(self) -> None:
        self.assertEqual(hp.stack_commands("python", {"uv.lock"}),
                         {"setup": ["uv sync"], "build": ["python3 -W error -m compileall -q ."], "test": [],
                          "lint": []})
        self.assertEqual(hp.stack_commands("python", {"requirements.txt", "conftest.py"})["test"], ["python3 -m pytest -q"])
        self.assertEqual(hp.stack_commands("python", {"setup.cfg", "pytest.ini"})["setup"], [])
        pyproject = {"project": {"dependencies": ["pytest>=8"]}}
        self.assertEqual(hp.stack_commands("python", {"pyproject.toml"}, {"pyproject.toml": pyproject})["test"],
                         ["python3 -m pytest -q"])
        self.assertEqual(hp.stack_commands("js_ts", {"yarn.lock"}),
                         {"setup": ["yarn install --frozen-lockfile"], "build": [], "test": [], "lint": []})
        pkg = {"scripts": {"test": "vitest", "lint": "eslint"}, "packageManager": "pnpm@9"}
        self.assertEqual(hp.stack_commands("js_ts", {"package.json"}, {"package.json": pkg}),
                         {"setup": ["pnpm install"], "build": [], "test": ["pnpm test"], "lint": ["pnpm run lint"]})
        self.assertEqual(hp.stack_commands("js_ts", {"package.json"}, {"package.json": {"scripts": ["build"]}})["build"],
                         [])

    def test_declared_tier2_tools_and_test_dirs(self) -> None:
        self.assertEqual(hp.TEST_DIR_MARKERS, ("tests/", "spec/"))
        self.assertEqual(hp.STACK_DOC_NAMES, ("package.json", "pyproject.toml", "Gemfile", "composer.json", "mix.exs"))
        files = {"tests/a.py", "spec/x", "a/tests/b", "atests/x", "a/spec", "b/spec/c/d"}
        self.assertEqual(hp.dir_markers(files, ""), {"tests/", "spec/"})
        self.assertEqual(hp.dir_markers(files, "a"), {"tests/"})
        self.assertEqual(hp.dir_markers(files, "b"), {"spec/"})
        self.assertEqual(hp.dir_markers(files, "c"), set())
        self.assertEqual(hp._doc_text({"a": "x", "b": 3}, "a"), "x")
        self.assertEqual(hp._doc_text({"a": "x", "b": 3}, "b"), "")
        ruby = [
            ({"Gemfile"}, "gem 'rspec-rails'\n  gem \"RuboCop\", require: false\n", "bundle exec rspec",
             ["bundle exec rubocop"]),
            ({"Gemfile"}, "gem('rspec')\n", "bundle exec rspec", []),
            ({"Gemfile", "spec/"}, None, "bundle exec rspec", []),
            ({"Gemfile"}, "gem 'rake'\n# gem 'rspec'\nx gem 'rspec'\ngem 'rspecx'\ngem 'rubocops'\n",
             "bundle exec rake test", []),
            ({"Gemfile"}, 7, "bundle exec rake test", []),
        ]
        for names, gemfile, test, lint in ruby:
            with self.subTest(gemfile=gemfile):
                out = hp.stack_commands("ruby", names, {"Gemfile": gemfile})
                self.assertEqual((out["test"], out["lint"]), ([test], lint))
        php = [
            ({}, {"require-dev": {"phpstan/phpstan": "^1", "phpunit/phpunit": "^10"}}, ["vendor/bin/phpunit"],
             ["vendor/bin/phpstan analyse"]),
            ({}, {"require": {"PHPUnit/PHPUnit": "^10"}}, ["vendor/bin/phpunit"], []),
            ({"phpstan.neon"}, None, [], ["vendor/bin/phpstan analyse"]),
            ({"phpstan.neon.dist"}, ["x"], [], ["vendor/bin/phpstan analyse"]),
            ({"phpstan.dist.neon"}, {}, [], ["vendor/bin/phpstan analyse"]),
            ({"phpstan.yml"}, {"require": {"phpstan/extension": "1"}}, [], []),
        ]
        for extra, composer, test, lint in php:
            with self.subTest(composer=composer, extra=extra):
                out = hp.stack_commands("php", {"composer.json", *extra}, {"composer.json": composer})
                self.assertEqual((out["test"], out["lint"]), (test, lint))
        mix = "defp deps, do: [{:credo, \"~> 1.7\"}]"
        for names, text, lint in (({"mix.exs"}, mix, ["mix format --check-formatted", "mix credo"]),
                                  ({"mix.exs", ".credo.exs"}, None, ["mix format --check-formatted", "mix credo"]),
                                  ({"mix.exs"}, "credo", ["mix format --check-formatted"])):
            with self.subTest(mix=text):
                self.assertEqual(hp.stack_commands("elixir", names, {"mix.exs": text})["lint"], lint)
        self.assertEqual(hp.stack_commands("python", {"pyproject.toml", "tests/"})["test"],
                         ["python3 -m unittest discover -s tests -q"])
        self.assertEqual(hp.stack_commands("python", {"requirements.txt", "conftest.py", "tests/"})["test"], ["python3 -m pytest -q"])
        self.assertEqual(hp.stack_commands("python", {"pyproject.toml", "spec/"})["test"], [])

    def test_posix_quote_and_safe_subdir(self) -> None:
        self.assertEqual(hp.posix_quote("apps/web-1.2_x@y+z"), "apps/web-1.2_x@y+z")
        self.assertEqual(hp.posix_quote("my app"), "'my app'")
        self.assertEqual(hp.posix_quote("it's"), "'it'\"'\"'s'")
        self.assertEqual(hp.posix_quote("$(echo ok)"), "'$(echo ok)'")
        self.assertEqual(hp.posix_quote(""), "''")
        for ok in ("backend", "apps/web", "my app"):
            self.assertEqual(hp._safe_subdir(ok), ok)
        for bad in ("", " a", "a/", "./a", "../a", "a/../b", "/abs", "a\\b", "a\nb", "a*", ".hidden", "a/.git", "-rf",
                    "a/-x", "tests", "tests/x", "x/node_modules", "vendor", None, 3):
            self.assertIsNone(hp._safe_subdir(bad), bad)
        self.assertEqual(hp._safe_subdir("pkgs/tests"), "pkgs/tests")

    def test_dir_names(self) -> None:
        files = {"a/b/x", "a/b/y/z", "a/bc/q", "a/b"}
        self.assertEqual(hp._dir_names(files, "a/b"), {"x"})
        self.assertEqual(hp._dir_names(files, "zz"), set())


class TestHarnessProfilesSubdirPolyglotHardening(unittest.TestCase):
    def test_split_folder_repository(self) -> None:
        files = {"README.md", "backend/uv.lock", "backend/pyproject.toml", "backend/app.py", "frontend/pnpm-lock.yaml",
                 "frontend/package.json", "api/go.mod", "docs/index.md", "tests/package.json", ".github/go.mod"}
        docs = {"frontend/package.json": {"scripts": {"build": "vite", "test": "vitest"}},
                "backend/pyproject.toml": {"dependency-groups": {"dev": ["pytest"]}}}
        out = hp.detect_subdir_polyglot(files, (), docs)
        self.assertEqual([e["dir"] for e in out], ["api", "backend", "frontend"])
        self.assertEqual(out[0], {"dir": "api", "stack_profiles": ["go"], "manifests": ["api/go.mod"],
                                  "commands": {"setup": [], "build": ["cd api && go build ./..."],
                                               "test": ["cd api && go test ./..."], "lint": []}})
        self.assertEqual(out[1]["commands"], {"setup": ["cd backend && uv sync"],
                                              "build": ["cd backend && python3 -W error -m compileall -q ."],
                                              "test": ["cd backend && python3 -m pytest -q"], "lint": []})
        self.assertEqual(out[1]["manifests"], ["backend/pyproject.toml", "backend/uv.lock"])
        self.assertEqual(out[2]["commands"]["setup"], ["cd frontend && pnpm install --frozen-lockfile"])
        self.assertEqual(out[2]["commands"]["build"], ["cd frontend && pnpm run build"])

    def test_subproject_test_dir_and_stack_docs(self) -> None:
        files = {"pyproject.toml", "api/pyproject.toml", "api/tests/test_a.py", "rb/Gemfile", "rb/Gemfile.lock"}
        out = hp.detect_subdir_polyglot(files, (), {"rb/Gemfile": "gem 'rspec'\n"})
        self.assertEqual([e["dir"] for e in out], ["rb"])
        self.assertEqual(out[0]["commands"]["test"], ["cd rb && bundle exec rspec"])
        out = hp.detect_subdir_polyglot(files | {"api/uv.lock"})
        self.assertEqual(out[0]["commands"]["test"], ["cd api && python3 -m unittest discover -s tests -q"])
        self.assertEqual(out[0]["manifests"], ["api/pyproject.toml", "api/uv.lock"])

    def test_root_stack_needs_own_lockfile(self) -> None:
        root = {"package.json", "pnpm-lock.yaml"}
        self.assertEqual(hp.detect_subdir_polyglot(root | {"web/package.json"}), [])
        out = hp.detect_subdir_polyglot(root | {"web/package.json", "web/yarn.lock"})
        self.assertEqual([(e["dir"], e["commands"]["setup"]) for e in out],
                         [("web", ["cd web && yarn install --frozen-lockfile"])])
        self.assertEqual(hp.detect_subdir_polyglot({"docs/notes.md", "pyproject.toml"}), [])
        self.assertEqual([e["dir"] for e in hp.detect_subdir_polyglot({"pyproject.toml", "ui/package.json"})], ["ui"])

    def test_workspaces_and_unsafe_names(self) -> None:
        files = {"package.json", "services/api/go.mod", "services/api/main.go", "my app/mix.exs", "x\ny/go.mod"}
        out = hp.detect_subdir_polyglot(files, ["services/api", "../escape", "services/api", "-x", None])
        self.assertEqual([e["dir"] for e in out], ["my app", "services/api"])
        self.assertEqual(out[0]["commands"]["test"], ["cd 'my app' && mix test"])
        self.assertEqual(out[1]["commands"]["build"], ["cd services/api && go build ./..."])
        self.assertEqual(hp.detect_subdir_polyglot(files, ["services"]), out[:1])

    def test_cap(self) -> None:
        files = {f"d{i:02d}/go.mod" for i in range(hp.MAX_POLYGLOT_DIRS + 3)}
        out = hp.detect_subdir_polyglot(files)
        self.assertEqual(len(out), hp.MAX_POLYGLOT_DIRS)
        self.assertEqual(out[-1]["dir"], f"d{hp.MAX_POLYGLOT_DIRS - 1:02d}")


class TestHarnessProfilesCiParsersHardening(unittest.TestCase):
    def test_helpers(self) -> None:
        self.assertEqual(hp._ci_lines(None), [])
        self.assertEqual(len(hp._ci_lines("x\n" * (hp.MAX_CI_LINES + 5))), hp.MAX_CI_LINES)
        self.assertEqual(hp._shell_commands(["make \\", "  a", "", "# c", "set -e", "echo x", "pytest \\"]),
                         ["make a"])
        skipped = ["set -e", "set -u", "set -x", "set -eu", "set -eux", "set -o pipefail", "set -euo pipefail",
                   "set -euxo pipefail", "set -e -o pipefail", "set\t-x", "echo", "echo x 'y z'", "echo\tx"]
        self.assertEqual(hp._shell_commands(["make a", *skipped, "make b"]), ["make a", "make b"])
        kept = ["uv sync", "uv sync --frozen", "pip install -e .", "pip3 install x", "python -m pip install x",
                "python3 -m pip install -U pip", "npm ci", "npm install", "pnpm install --frozen-lockfile",
                "yarn install", "bundle install", "composer install", "go mod download", "cargo fetch",
                "dotnet restore", "mix deps.get", "poetry install", "mvn dependency:resolve", "gradle dependencies",
                "pytest -q", "go test ./...", "ruff check .", "rubocop"]
        self.assertEqual(hp._shell_commands([*kept, "make"]), [*kept, "make"])
        stops = ["set -n", "set -v", "set --", "set", "set -e -n", "set -en", "set -o noexec", "set -o pipefailx",
                 "set -eo", "set -o", "set -ef", "set +e", "sets -e", "set -e x", "echoes x", "false", "true", ":",
                 "printf x", "export A=1", "shopt -s globstar", "ulimit -n 1", "unknown_guard_cmd", "setup.sh",
                 "uv syncx", "uv", "pip", "pip installer", "npm cix", "pnpm installx", "python -m pipx install",
                 "go mod downloads", "cargo fetchx", "mix deps.getx", "mix depsxget", "yarn installx",
                 "composer installx", "dotnet restored", "makes", "xpytest", "A=1 pytest", "pytest=1 cd x",
                 "pytest=1", "pytest-x", "pytest:y", "pytest/y", 'py""test -q', "'pytest' -q", "\\cd x"]
        for stop in stops:
            with self.subTest(stop=stop):
                self.assertEqual(hp._shell_commands(["make a", stop, "make b"]), ["make a"])
        jl = hp._joined_lines
        self.assertEqual(jl(["a \\", " b ", "c"]), ["a b", "c"])
        self.assertEqual(jl(["  a\t\\", "\tb \\", "c", "# d \\", "e"]), ["a\tb c", "# d \\", "e"])
        self.assertEqual(jl(["\u00a0a \t", " \tb\u00a0"]), ["\u00a0a", "b\u00a0"])
        for unsafe in ("a\\", "a \\\\", "a\\ \\", "\\", " \\", "a # c \\", "'a \\", "\"a \\", "a 'b \\"):
            with self.subTest(unsafe=unsafe):
                self.assertEqual(jl(["x", unsafe, "b", "c"]), ["x"])
        self.assertEqual(jl(["x", "a \\"]), ["x"])
        self.assertEqual(jl(["a \\", "b\\", "c"]), [])
        self.assertTrue(hp._safe_continuation("a 'b c' "))
        self.assertFalse(hp._safe_continuation(""))

    def test_detekt_is_a_verification_command(self) -> None:
        self.assertEqual(hp._shell_commands(["make a", "detekt --config d.yml", "detekt", "detektx", "make b"]),
                         ["make a", "detekt --config d.yml", "detekt"])
        for bad in ("detektx", "detekt-cli", "detekt:1", "xdetekt"):
            with self.subTest(bad=bad):
                self.assertIsNone(hp.CI_VERIFY_RE.match(bad))
        self.assertIsNotNone(hp.CI_VERIFY_RE.match("DETEKT\t--all-rules"))

    def test_shell_working_directory(self) -> None:
        sc = hp._shell_commands
        self.assertEqual(sc(["cd backend", "make verify", "cd api/", "pytest", "# c", "echo x"]),
                         ["cd backend && make verify", "cd backend/api && pytest"])
        self.assertEqual(sc(["make"], "x y"), ["cd 'x y' && make"])
        self.assertEqual(sc(["make iffy", "make cdk deploy", "make abcd x", "make format-cd x", "make -k 'a b' \"c d\" x=1 #c"]),
                         ["make iffy", "make cdk deploy", "make abcd x", "make format-cd x", "make -k 'a b' \"c d\" x=1 #c"])
        stops = ["cd ..", "cd", "cd -", "cd ~/x", "cd /abs", "cd $DIR", "cd 'my dir'", "cd .git",
                 "cd backend # c", "cd backend && make", "pushd x", "popd", "(cd x; make)", "{ make; }", "if x; then",
                 "for x in a; do", "while true; do", "until x; do", "case x in", "select x in a", "function f",
                 "make && cd x", "echo `cd x`", "x;cd y", "a|cd b", "$(cd x)", "x\tcd",
                 "cat <<EOF", "cat > f <<-'E'", "x <<< y", "echo $((1<<2))", "echo \"a", "echo 'a",
                 "verify_later() {", "f ()", "}", ")", "x ${{ y }}", "x${{ y }}", "echo $HOME", "a > f", "a < f",
                 "a 2>&1", "a &", "a || b", "a | b", "a;", "x `y`", "'('", *[f"{word} x" for word in (
                     "if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done", "case", "esac",
                     "select", "function", "trap", "eval", "exec", "alias", "source", ".", "exit", "return", "env")],
                 "then", "fi", "exit"]
        for stop in stops:
            with self.subTest(stop=stop):
                self.assertEqual(sc(["make a", stop, "make b"]), ["make a"])
                self.assertEqual(sc(["cd backend", stop, "make b"]), [])
        self.assertEqual(sc(["cd backend", "cd ../x", "make"]), [])
        self.assertEqual(sc(["cd tests", "make"]), [])
        self.assertEqual(sc(["cd backend", "cd tests", "make"]), ["cd backend/tests && make"])
        self.assertEqual(sc(["cd backend", "make"], "web"), ["cd web/backend && make"])

    def test_scoped_directory_and_command_body(self) -> None:
        for cwd, target, expected in (("", "backend", "backend"), ("backend", "api", "backend/api"),
                                      ("", "backend/", "backend"), ("", "/", None), ("", "..", None), ("a", "..", None),
                                      ("", "$X", None), ("", "-", None), ("", "node_modules", None), ("", ".git", None),
                                      ("", "a*", None), ("", "a b", None), ("", "", None), ("a", "-x", None)):
            with self.subTest(cwd=cwd, target=target):
                self.assertEqual(hp.scoped_directory(cwd, target), expected)
        for command, expected in (("make", "make"), ("cd backend && make test", "make test"),
                                  ("cd backend\t&&\tmake test", "make test"), ("cd ../x && make", None),
                                  ("cd $X && make", None), ("cd a &&make", "cd a &&make"), ("cd a && ", "cd a && "),
                                  ("cd a && b\nc", "b\nc"), (" cd a && b", " cd a && b")):
            with self.subTest(command=command):
                self.assertEqual(hp.scoped_command_body(command), expected)

    def test_yaml_loader_and_bounds(self) -> None:
        loader = hp._yaml_loader()
        self.assertEqual((loader.__self__.typ, loader.__self__.pure), (["safe"], True))
        with mock.patch.dict(sys.modules, {"ruamel.yaml": None}):
            self.assertIsNone(hp._yaml_loader())
        load = hp._load_yaml_mapping
        self.assertEqual(load("a: 1\nb: [x, y]\n"), {"a": 1, "b": ["x", "y"]})
        for bad in (None, 1, b"a: 1", "", "x", "- a", "a: [", "a: 1\na: 2\n", "a: !!python/name:os.system x",
                    "a: " + "[" * 3000 + "]" * 3000):
            with self.subTest(bad=bad if not isinstance(bad, str) else bad[:20]):
                self.assertIsNone(load(bad))
        chars = "a: " + "x" * (hp.MAX_CI_CHARS - 3)
        self.assertEqual(len(load(chars)["a"]), hp.MAX_CI_CHARS - 3)
        self.assertIsNone(load(chars + "x"))
        lines = "#\n" * (hp.MAX_CI_LINES - 1) + "a: 1"
        self.assertEqual(load(lines), {"a": 1})
        self.assertIsNone(load("#\n" + lines))
        with mock.patch.object(hp, "_yaml_loader", return_value=None):
            self.assertIsNone(load("a: 1"))
        with mock.patch.object(hp, "MAX_CI_EXPANDED", 6):
            self.assertIsNone(load("a: b"))
        bomb = "a: &a [x, x, x, x, x, x, x, x]\n" + "".join(
            f"{n}: &{n} [{', '.join([f'*{p}'] * 8)}]\n" for p, n in zip("abcdefgh", "bcdefghi", strict=True))
        self.assertIsNone(load(bomb + "t:\n  script: *i\n"))
        self.assertEqual(hp.extract_gitlab_ci_commands(bomb + "t:\n  script: make a\n"), [])

    def test_expanded_size(self) -> None:
        cases = (({"a": "b"}, 7), ([1, 2], 5), ("abc", 4), (None, 1), ({}, 1), ([["x"]], 6))
        for doc, size in cases:
            with self.subTest(doc=doc):
                with mock.patch.object(hp, "MAX_CI_EXPANDED", size):
                    self.assertTrue(hp._expanded_size_ok(doc))
                with mock.patch.object(hp, "MAX_CI_EXPANDED", size - 1):
                    self.assertFalse(hp._expanded_size_ok(doc))
        loop: list[Any] = []
        loop.append(loop)
        self.assertFalse(hp._expanded_size_ok(loop))
        self.assertTrue(hp._expanded_size_ok("x" * (hp.MAX_CI_EXPANDED - 1)))

    def test_gha_scope(self) -> None:
        for settings, cwd, expected in (
                ({}, "", ""), ({}, "a", "a"), ({"shell": "bash"}, "a", "a"), ({"shell": "sh"}, "", ""),
                ({"shell": "pwsh"}, "a", None), ({"shell": "python"}, "", None), ({"shell": "bash -e {0}"}, "", None),
                ({}, None, None), ("x", "", None), (None, "", None), ({"working-directory": "web/"}, "a", "web"),
                ({"working-directory": "../x"}, "", None), ({"working-directory": 1}, "", None),
                ({"working-directory": "${{ matrix.d }}"}, "", None), ({"working-directory": "web"}, None, None),
                ({"working-directory": "web", "shell": "cmd"}, "", None), ({"shell": ["bash"]}, "", None),
                ({"shell": {"name": "bash"}}, "", None), ({"working-directory": ["web"]}, "", None),
                ({"working-directory": {"d": "web"}}, "", None)):
            with self.subTest(settings=settings, cwd=cwd):
                self.assertEqual(hp._gha_scope(settings, cwd), expected)
        for node, expected in (({}, {}), ({"defaults": None}, None), ({"defaults": {}}, {}),
                               ({"defaults": {"run": 1}}, 1), ({"defaults": {"run": {"shell": "sh"}}}, {"shell": "sh"})):
            self.assertEqual(hp._defaults_run(node), expected)
        self.assertEqual(hp._ci_commands([("", "make a"), (None, "make b"), ("x", 1), ("x", "make c\nmake a"),
                                          ("", "make a")]), ["make a", "cd x && make c", "cd x && make a"])
        self.assertEqual(hp._script_lines(" a \n\tb\n"), [" a ", "\tb"])
        self.assertEqual(hp._script_lines("a\n\n"), ["a", ""])
        for sep in ("\r", "\x00", "\x0b", "\x0c", "\x1f", "\x7f", "\x85", "\u2028", "\u2029"):
            with self.subTest(sep=sep):
                self.assertEqual(hp._script_lines(f"make a\nmake b{sep}c"), [])
                self.assertEqual(hp._ci_commands([("", f"make a\nmake b{sep}c")]), [])
        self.assertEqual(hp._script_lines("a\u00a0b\x20c"), ["a\u00a0b c"])
        out = ["a"]
        hp._extend_unique(out, ["b", "a", "b", "c"])
        self.assertEqual(out, ["a", "b", "c"])

    def test_workflow_run_commands(self) -> None:
        text = (
            "on: push\ndefaults:\n  run:\n    working-directory: backend\njobs:\n  t:\n    steps:\n"
            "      - run: echo hi\n      - run: \"pytest -q\"\n      - name: m\n        run: |\n          set -e\n"
            "          npm run lint \\\n            --fix\n\n          python3 -m unittest\n"
            "      - run: >-\n          cargo\n          test\n\n          go vet ./...\n      - run: ${{ x }}\n"
            "      - run: |+ # c\n          tsc --noEmit\n      - uses: a/b@v1\n        with:\n"
            "          working-directory: x\n      - run: make root\n        working-directory: web\n"
            "      - run: python3 tools/x.py\n        shell: python\n      - run: make wrapped\n          plain\n"
            "      - run: [make list]\n      - 1\n"
            "  u:\n    defaults:\n      run:\n        working-directory: ${{ matrix.dir }}\n    steps:\n"
            "      - run: make skipped\n      - run: make api\n        working-directory: api\n"
            "  v: 1\n  w:\n    steps: make x\n  x:\n    defaults:\n      run:\n        shell: bash\n    steps:\n"
            "      - run: make x\nsteps:\n  - run: make top\n"
        )
        self.assertEqual(hp.extract_workflow_run_commands(text), [
            "cd backend && pytest -q", "cd backend && npm run lint --fix", "cd backend && python3 -m unittest",
            "cd backend && cargo test", "cd backend && go vet ./...", "cd backend && tsc --noEmit", "cd web && make root",
            "cd backend && make wrapped plain", "cd backend && make x"])
        self.assertEqual(hp.extract_workflow_run_commands("jobs:\n  t:\n    steps:\n      - run: make test\n"),
                         ["make test"])
        for bad in (None, "jobs: [\n", "jobs: 1\n", "jobs:\n  t: 1\n", "defaults: 1\njobs:\n  t:\n    steps:\n"
                    "      - run: make test\n", "jobs:\n  t:\n    defaults: {run: {shell: pwsh}}\n    steps:\n"
                    "      - run: make test\n"):
            with self.subTest(bad=bad):
                self.assertEqual(hp.extract_workflow_run_commands(bad), [])

    def test_gitlab_ci_commands(self) -> None:
        text = (
            "stages: [test]\nvariables:\n  script: make var\nbefore_script:\n  - bundle install\ntest:\n  script:\n"
            "    - bundle exec rspec\n    # note\n    - \"mix test\"\n    - |\n      cmake --build build\n      ctest\n"
            "  after_script:\n    - curl x\nlint:\n  script: vendor/bin/phpstan analyse\nflow:\n"
            "  script: [make lint, \"go test\"]\nblk:\n  script: >\n    dotnet\n    test\nodd:\n  script:\n"
            "  - cargo clippy\n  variables: {}\nc:\n  script: # comment\n    - ruff check .\n.tmpl:\n"
            "  script: make hidden\n1:\n  script: make one\nnested:\n  script: [[make n1, [make n2]], make n3]\n"
            "nulled:\n  script:\n    - make null\n    -\nwrapped:\n  script:\n    - make w\n      --strict\n"
            "none:\n  stage: x\nend:\n  script:\n    - make a\nz: 1\n"
        )
        self.assertEqual(hp.extract_gitlab_ci_commands(text),
                         ["bundle exec rspec", "mix test", "cmake --build build", "ctest", "vendor/bin/phpstan analyse",
                          "make lint", "go test", "dotnet test", "cargo clippy", "ruff check .", "make n1", "make n2",
                          "make n3", "make w --strict", "make a"])
        self.assertEqual(hp.extract_gitlab_ci_commands("before_script:\n  - make\nafter_script: make\n"), [])
        self.assertEqual(hp.extract_gitlab_ci_commands("before_script:\n  - bundle install\nt:\n  script: make test\n"),
                         ["make test"])
        self.assertEqual(hp.extract_gitlab_ci_commands("before_script:\nt:\n  script: make test\n"), ["make test"])
        for before in ("before_script:\n  - cd backend\n", "d:\n  before_script: pushd x\n",
                       "d:\n  before_script:\n    - |\n      echo\n      cd x\n", "default:\n  before_script: [cd a]\n",
                       ".tmpl:\n  before_script: popd\n", "before_script: 1\n", "d:\n  before_script: [echo, 2]\n",
                       "before_script: [make]\n", "include: ci.yml\n", "before_script: '. ci/enter.sh'\n"):
            with self.subTest(before=before):
                self.assertEqual(hp.extract_gitlab_ci_commands(before + "t:\n  script: make test\n"), [])
                self.assertEqual(hp.extract_gitlab_ci_commands("t:\n  script: make test\n" + before), [])
        self.assertEqual(hp.extract_gitlab_ci_commands("t:\n  script:\n    - cd backend\n    - make verify\n"),
                         ["cd backend && make verify"])
        for bad in (None, "t:\n  script: [unclosed\n", "- t\n", "t:\n  script: make\nt:\n  script: make b\n"):
            with self.subTest(bad=bad):
                self.assertEqual(hp.extract_gitlab_ci_commands(bad), [])

    def test_gitlab_before_script_safe(self) -> None:
        safe = hp._gitlab_before_script_safe
        for ok in (None, "", [], "set -eu", "echo hi", "pip install -r requirements.txt", ["# note", "", "  echo a  "],
                   [["bundle install"], "npm ci"]):
            self.assertTrue(safe(ok), ok)
        for bad in (1, ["echo", 2], "cd backend", ". ci/enter.sh", "source x", 'c""d backend', "make",
                    "pip install x; cd a", '"echo" hi', "echo 'open", "pip install \\\n  x", "echo \\ x",
                    "echo a\rcd b", "echo\u2028cd b", "set -n", "true", "set -eu\ncd b"):
            self.assertFalse(safe(bad), bad)
        gl = hp.extract_gitlab_ci_commands
        self.assertEqual(gl("a:\n  extends: .t\n  script: make a\nb:\n  script: make b\n"), ["make b"])
        self.assertEqual(gl("a:\n  script: make a\n  before_script: [echo]\ndefault: {before_script: [uv sync]}\n"),
                         ["make a"])

    def test_script_text(self) -> None:
        st = hp._script_text
        self.assertEqual(st("a\nb"), "a\nb")
        self.assertEqual(st(["a", ["b", ["c"]], "", "d"]), "a\nb\nc\n\nd")
        self.assertEqual(st([]), "")
        for bad in (None, 1, {"a": "b"}, ["a", None], [["a", 1]], ("a",)):
            self.assertIsNone(st(bad), bad)
        deep: Any = "x"
        for _ in range(hp._MAX_SCRIPT_DEPTH):
            deep = [deep]
        self.assertEqual(st(deep), "x")
        self.assertIsNone(st([deep]))

    def test_justfile_targets(self) -> None:
        text = ("set shell := [\"bash\", \"-c\"]\nalias t := test\nexport FOO := \"1\"\nv := \"1\"\nx:=\"y\"\n# c\n"
                "build:\n    cargo build\ntest filter=\"\": build\n    cargo test\n_helper:\n    echo\n[private]\n\n"
                "secret:\n  echo\n@lint:\n    clippy\n[group('ci')]\ncheck: lint\nbuild:\n  again\n  indented:\n")
        self.assertEqual(hp.extract_justfile_targets(text), ["build", "test", "lint", "check"])
        self.assertEqual(hp.extract_justfile_targets(None), [])
        self.assertEqual(hp.extract_justfile_targets("a:\n"), ["a"])
        self.assertEqual(hp._just_recipe("mod foo:"), None)
        self.assertEqual(hp._just_recipe("import: x"), None)
        self.assertEqual(hp._just_recipe("9x:"), None)
        self.assertEqual(hp._just_recipe("a-b_c arg:"), "a-b_c")

    def test_file_routes(self) -> None:
        files = ["app/api/users/[id]/route.ts", "src/app/(marketing)/about/route.js", "apps/web/app/@modal/x/route.mjs",
                 "pages/api/index.ts", "pages/api/v1/users/[id].ts", "pages/api/_util.ts", "pages/index.tsx",
                 "src/routes/(app)/items/[id]/+server.js", "src/routes/x/+page.svelte", "tests/app/a/route.ts",
                 "app/_private/route.ts", "app/x/route.py", "README", "src/routes/a/+server.py", "pages/api/x.cjs",
                 "web/src/routes/+server.ts", "app/b/route.test.ts", "spec/pages/api/s.ts", "app/c/route.cjs",
                 "pages/api/readme.md", "src/lib/+server.ts", "lib/routes/+server.ts", "pages/x/api/y.ts"]
        self.assertEqual(hp.discover_file_routes(files), {
            "ANY /api/users/[id]": "app/api/users/[id]/route.ts", "ANY /c": "app/c/route.cjs",
            "ANY /x": "apps/web/app/@modal/x/route.mjs", "ANY /api": "pages/api/index.ts",
            "ANY /api/v1/users/[id]": "pages/api/v1/users/[id].ts", "ANY /api/x": "pages/api/x.cjs",
            "ANY /about": "src/app/(marketing)/about/route.js", "ANY /items/[id]": "src/routes/(app)/items/[id]/+server.js",
            "ANY /": "web/src/routes/+server.ts"})
        self.assertEqual(hp.discover_file_routes(["app/route.ts", "src/routes/+server.ts"]), {"ANY /": "app/route.ts"})
        self.assertEqual(hp._url(["(g)", "@s", "a", "(b"]), "/a/(b")
        self.assertIsNone(hp._next_pages_route(["pages", "api"], "api", "ts"))
        self.assertIsNone(hp._svelte_route(["src", "routes"], "+server", "ts"))


class TestHarnessProfilesTier2ScaffoldHardening(unittest.TestCase):
    def test_tier2_hooks(self) -> None:
        self.assertEqual(hp._optional_stack_hooks({}, ["python", "generic"]), [])
        hooks = hp._optional_stack_hooks({}, list(hp.OPTIONAL_HOOK_STACKS))
        self.assertEqual([h["name"] for h in hooks],
                         ["lint-jvm", "property-tests-jvm", "tests-jvm", "format-dotnet", "property-tests-dotnet", "tests-dotnet",
                          "lint-ruby", "tests-ruby", "typecheck-php", "tests-php", "lint-elixir", "typecheck-elixir",
                          "tests-elixir", "lint-cpp", "tests-cpp"])
        self.assertTrue(all(h["optional"] for h in hooks))
        self.assertEqual(hooks[0]["command"], "mvn -B checkstyle:check")
        caps = {"code_health_tools": [{"name": "checkstyle", "configured": True, "installed": True, "command": "c1"},
                                      {"name": "rubocop", "configured": False, "installed": True, "command": "r1"},
                                      {"name": "cppcheck", "configured": True, "installed": False, "command": None}]}
        hooks = {h["name"]: h for h in hp._optional_stack_hooks({"capabilities": caps}, ["jvm", "ruby", "cpp"])}
        self.assertEqual(hooks["lint-jvm"]["command"], "c1")
        self.assertIn("make it required", hooks["lint-jvm"]["description"])
        self.assertEqual(hooks["lint-ruby"]["command"], "bundle exec rubocop")
        self.assertNotIn("make it required", hooks["lint-ruby"]["description"])
        self.assertEqual(hooks["lint-cpp"]["command"], "cppcheck --error-exitcode=1 --quiet .")

    def test_lint_jvm_prefers_a_configured_alternative_linter(self) -> None:
        self.assertEqual(hp._CAPABILITY_ALTERNATIVES, {"checkstyle": ("detekt", "ktlint-gradle", "spotless"),
                                                       "maven-surefire": ("gradle-test",), "rspec": ("minitest",)})
        specs = {s.name: s for s in hp.CAPABILITY_SPECS}
        for bound, alternatives in hp._CAPABILITY_ALTERNATIVES.items():
            for alt in alternatives:
                with self.subTest(alt=alt):
                    self.assertEqual((specs[alt].category, specs[alt].stack),
                                     (specs[bound].category, specs[bound].stack))

        def lint(entries: list[dict[str, Any]], files: tuple[str, ...] = ()) -> dict[str, Any]:
            profile = {"capabilities": {"code_health_tools": entries}}
            return hp._optional_stack_hooks(profile, ["jvm"], files)[0]

        def cap(name: str, command: Any = None, configured: bool = True, installed: bool = False) -> dict[str, Any]:
            return {"name": name, "configured": configured, "installed": installed,
                    "command": command if command is not None else (f"run-{name}" if configured else None)}

        detekt, ktg, spotless = cap("detekt"), cap("ktlint-gradle"), cap("spotless")
        self.assertEqual(lint([spotless, ktg, detekt])["command"], "run-detekt")
        self.assertEqual(lint([spotless, ktg])["command"], "run-ktlint-gradle")
        self.assertEqual(lint([spotless])["command"], "run-spotless")
        self.assertEqual(lint([cap("checkstyle"), detekt, spotless])["command"], "run-checkstyle")
        self.assertEqual(lint([cap("checkstyle", configured=False), detekt])["command"], "run-detekt")
        self.assertEqual(lint([cap("checkstyle", "unconfigured", configured=False), cap("detekt", configured=False),
                               cap("spotbugs")], ("gradlew",))["command"], "./gradlew checkstyleMain")
        self.assertEqual(lint([cap("detekt", configured=False, command="d")])["command"], "mvn -B checkstyle:check")
        no_command = {"name": "ktlint-gradle", "configured": True, "installed": True, "command": None}
        empty = {"name": "detekt", "configured": True, "installed": True, "command": ""}
        hook = lint([empty, no_command, spotless])
        self.assertEqual(hook["command"], "run-spotless")
        self.assertNotIn("make it required", hook["description"])
        hook = lint([empty, no_command], ("pom.xml",))
        self.assertEqual((hook["command"], hook["optional"]), ("mvn -B checkstyle:check", True))
        self.assertNotIn("make it required", hook["description"])
        ready = lint([cap("checkstyle", configured=False, installed=True), cap("detekt", installed=True)])
        self.assertEqual((ready["command"], ready["optional"]), ("run-detekt", True))
        self.assertIn("make it required", ready["description"])
        self.assertTrue(ready["description"].startswith(
            "JVM / Kotlin lint: detekt, ktlint-gradle or Spotless when configured, else Checkstyle."))
        not_ready = lint([cap("checkstyle", configured=False, installed=True), cap("detekt")])
        self.assertNotIn("make it required", not_ready["description"])
        property_hook = hp._optional_stack_hooks({"capabilities": {"code_health_tools": [detekt]}}, ["jvm"])[1]
        self.assertEqual(property_hook["command"], "mvn -B test")

    def test_scaffold_tier2(self) -> None:
        hooks, planned = hp.scaffold_hooks_for_profile({"stack_profiles": ["php"]})
        self.assertEqual([h["name"] for h in hooks],
                         ["architecture", "property-tests", "typecheck-php", "tests-php", "code-health", "mutation"])
        self.assertEqual(planned, {})
        self.assertTrue(all(h["optional"] for h in hooks))
        self.assertEqual(hooks[-1]["command"], "vendor/bin/infection")
        go = hp.scaffold_hooks_for_profile({"stack_profiles": ["go", "elixir"]},
                                           starter_texts={n: "# t\n" for n in hp.GO_STARTERS})[0]
        self.assertEqual([h["name"] for h in go][:8], ["go-vet", "lint-go", "architecture-go", "tests-go",
                                                       "code-health-go", "property-tests-go", "lint-elixir",
                                                       "typecheck-elixir"])
        for stack, command in (("jvm", "mvn -B org.pitest:pitest-maven:mutationCoverage"),
                               ("dotnet", "dotnet stryker"), ("ruby", hp._placeholder("mutation"))):
            self.assertEqual(hp.scaffold_hooks_for_profile({"stack_profiles": [stack]})[0][-1]["command"], command)

    def test_gradle_fallback_hooks(self) -> None:
        jvm = {"stack_profiles": ["jvm"]}
        for files, runner in (({"build.gradle.kts", "gradlew"}, "./gradlew"), ({"settings.gradle"}, "gradle"),
                              ({"svc/build.gradle"}, "gradle")):
            with self.subTest(files=files):
                hooks = {h["name"]: h for h in hp.scaffold_hooks_for_profile(jvm, files=files)[0]}
                self.assertEqual({n: (hooks[n]["command"], hooks[n]["optional"])
                                  for n in ("lint-jvm", "property-tests-jvm", "mutation")},
                                 {"lint-jvm": (f"{runner} checkstyleMain", True),
                                  "property-tests-jvm": (f"{runner} test", True),
                                  "mutation": (f"{runner} pitest", True)})
        maven = {h["name"]: h["command"] for h in hp.scaffold_hooks_for_profile(
            jvm, files={"pom.xml", "build.gradle", "gradlew"})[0]}
        self.assertEqual((maven["lint-jvm"], maven["property-tests-jvm"], maven["mutation"]),
                         ("mvn -B checkstyle:check", "mvn -B test", "mvn -B org.pitest:pitest-maven:mutationCoverage"))
        caps = {"code_health_tools": [{"name": "checkstyle", "configured": True, "installed": True, "command": "c1"},
                                      {"name": "rubocop", "configured": False, "installed": True, "command": "r1"}],
                "mutation_tools": [{"name": "pitest", "stack": "jvm", "configured": True, "installed": False,
                                    "command": "p1"}]}
        profile = {"stack_profiles": ["jvm", "ruby"], "capabilities": caps}
        hooks = {h["name"]: h["command"] for h in hp.scaffold_hooks_for_profile(profile, files={"gradlew"})[0]}
        self.assertEqual((hooks["lint-jvm"], hooks["property-tests-jvm"], hooks["lint-ruby"], hooks["mutation"]),
                         ("c1", "./gradlew test", "bundle exec rubocop", "p1"))
        ruby = hp.scaffold_hooks_for_profile({"stack_profiles": ["ruby"]}, files={"gradlew"})[0]
        self.assertEqual(ruby[-1]["command"], hp._placeholder("mutation"))
        self.assertEqual(hp._optional_stack_hooks(jvm, ["jvm"])[0]["command"], "mvn -B checkstyle:check")


class TestHarnessProfilesGoStarterHardening(unittest.TestCase):
    """WS-3 Go starter hooks: exact commands, gated reports, planned `.factonio/` starters and promotion notes."""

    def test_go_starter_hook_commands_reports_and_planned_files(self) -> None:
        out = "mkdir -p build/factonio && golangci-lint run "
        base = '--new-from-rev="${FACTONIO_BASE_REF:-HEAD}" --output.sarif.path=build/factonio/'
        starter = ".factonio/golangci.yml"
        always = {".factonio/golangci-complexity.yml", ".factonio/crap_check.py"}
        cases = {(): (f"--config {starter} ", f"--config {starter} ", always | {starter}),
                 ("golangci-lint",): ("", f"--config {starter} ", always | {starter}),
                 ("depguard",): (f"--config {starter} ", "", always | {starter}),
                 ("golangci-lint", "depguard"): ("", "", always)}
        for configured, (lint_cfg, arch_cfg, files) in cases.items():
            with self.subTest(configured=configured):
                hooks, planned = hp._go_hooks(
                    {"capabilities": {"linters": [{"name": "golangci-lint", "configured": "golangci-lint" in configured}],
                                      "architecture_linters": [{"name": "depguard",
                                                                "configured": "depguard" in configured}]}},
                    _STARTER_TEXTS)
                by = {h["name"]: h for h in hooks}
                self.assertEqual(planned, {p: _STARTER_TEXTS[p.removeprefix(".factonio/")] for p in files})
                self.assertEqual(by["lint-go"]["command"], f"{out}{lint_cfg}{base}golangci.sarif ./...")
                self.assertEqual(by["architecture-go"]["command"],
                                 f"{out}{arch_cfg}--enable-only depguard {base}depguard.sarif ./...")
        self.assertEqual(by["tests-go"]["command"],
                         "mkdir -p build/factonio && rm -f build/factonio/coverage-go.info && gotestsum --junitfile "
                         "build/factonio/junit.xml -- -coverprofile=build/factonio/coverage.out ./... && gcov2lcov "
                         "-infile=build/factonio/coverage.out -outfile=build/factonio/lcov.info && cp "
                         "build/factonio/lcov.info build/factonio/coverage-go.info")
        self.assertEqual(by["code-health-go"]["command"],
                         f"{out}--config .factonio/golangci-complexity.yml --issues-exit-code=0 "
                         "--output.sarif.path=build/factonio/complexity-go.sarif ./... && test -f build/factonio/coverage-go.info "
                         "&& python3 .factonio/crap_check.py --complexity build/factonio/complexity-go.sarif "
                         "--lcov build/factonio/coverage-go.info "
                         "--out build/factonio/code-health-go.json")
        reports = {n: (h["kind"], h.get("report")) for n, h in by.items() if n not in ("go-vet", "property-tests-go")}
        self.assertEqual(reports,
                         {"lint-go": ("static_check", {"parser": "sarif", "path": "build/factonio/golangci.sarif"}),
                          "architecture-go": ("architecture",
                                              {"parser": "sarif", "path": "build/factonio/depguard.sarif"}),
                          "tests-go": ("custom", {"parser": "lcov", "path": "build/factonio/lcov.info"}),
                          "code-health-go": ("code_health",
                                             {"parser": "code_health", "path": "build/factonio/code-health-go.json"})})
        self.assertEqual((by["tests-go"]["exclusive"], by["code-health-go"]["max_crap"],
                          by["code-health-go"]["changed_only"]), (True, 10, True))
        self.assertNotIn("max_clone_percent", by["code-health-go"])
        self.assertNotIn("exclusive", by["lint-go"])
        with mock.patch.object(hp, "_starter_report", return_value=None):
            self.assertFalse(any("report" in h for h in hp._go_hooks({}, _STARTER_TEXTS)[0]))
        for missing in ("golangci.yml", "golangci-complexity.yml", "crap_check.py"):
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, f"templates/{missing} is required"):
                hp._go_hooks({}, {k: v for k, v in _STARTER_TEXTS.items() if k != missing})

    def test_go_promotion_notes_need_every_binary_the_hook_runs(self) -> None:
        def notes(*installed: str) -> list[bool]:
            entries = [{"name": n, "configured": False, "installed": True} for n in installed]
            hooks = hp._go_hooks({"capabilities": {"linters": entries, "test_runners": entries}}, _STARTER_TEXTS)[0]
            return [h["description"].endswith("on this repository.") for h in hooks]

        self.assertEqual(notes(), [False] * 6)
        self.assertEqual(notes("golangci-lint"), [False, True, True, False, True, False])
        self.assertEqual(notes("gotestsum"), [False] * 6)
        self.assertEqual(notes("gotestsum", "gcov2lcov"), [False, False, False, True, False, False])


class TestHarnessSchemaTier2LanguagesHardening(unittest.TestCase):
    def test_lang_by_ext_and_scan_exts(self) -> None:
        expected = {".java": "jvm", ".kt": "jvm", ".kts": "jvm", ".cs": "dotnet", ".fs": "dotnet", ".php": "php",
                    ".ex": "elixir", ".exs": "elixir", ".c": "cpp", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp",
                    ".h": "cpp", ".hpp": "cpp", ".rb": "ruby", ".py": "python"}
        for ext, lang in expected.items():
            self.assertEqual(hs.LANG_BY_EXT[ext], lang, ext)
        self.assertTrue({".java", ".kt", ".kts"} <= hs.SCAN_EXTS)
        self.assertFalse({".cs", ".php", ".c"} & hs.SCAN_EXTS)
        self.assertTrue(hs.SCAN_EXTS <= hs.SOURCE_EXTS)
        self.assertTrue(set(hs.LANG_BY_EXT) <= hs.SOURCE_EXTS)



class TestHarnessSchemaGlobHardening(unittest.TestCase):
    """`glob_tokens` / `glob_to_regex` / `glob_matches`: collapsed star runs, newline-safe and never exponential."""

    def test_star_runs_collapse_to_one_equivalent_token(self) -> None:
        cases = {"***": ("**",), "****/": ("**",), "**/**/a": ("**/", "a"), "**/**": ("**",), "a**/*": ("a", "**/", "*"),
                 "**/*.p": ("**/", "*", ".", "p"), "*?*": ("*", "?", "*"), " ./d/ ": ("d", "/", "**"), "": (),
                 "**/": ("**",), "?/": ("?", "/", "**"), "a/**/b/": ("a", "/", "**/", "b", "/", "**")}
        for glob, tokens in cases.items():
            self.assertEqual(hs.glob_tokens(glob), tokens, glob)
        self.assertEqual(hs._merge_stars("*", "*"), "*")
        self.assertEqual(hs._merge_stars("**/", "**/"), "**/")
        for prev, tok in (("**/", "*"), ("*", "**/"), ("a", "*"), ("*", "a"), ("?", "*")):
            self.assertIsNone(hs._merge_stars(prev, tok), (prev, tok))
        for prev, tok in (("*", "**"), ("**", "*"), ("**", "**/"), ("**/", "**"), ("**", "**")):
            self.assertEqual(hs._merge_stars(prev, tok), "**", (prev, tok))

    def test_regex_is_dotall_and_capped(self) -> None:
        rx = hs.glob_to_regex("src/*.py")
        self.assertEqual(rx.flags & hs.re.DOTALL, hs.re.DOTALL)
        self.assertTrue(rx.fullmatch("src/a\nb.py"))
        self.assertEqual(hs.glob_to_regex("*a" * 8).pattern.count("[^/]*"), 8)
        with self.assertRaisesRegex(ValueError, "more than 8 wildcards"):
            hs.glob_to_regex("*a" * 9)
        self.assertEqual(hs._star_count(("*", "a", "**", "?", "**/")), 3)

    def test_newline_paths_match_consistently(self) -> None:
        for glob, path in (("snap/*.png", "snap/a\n.png"), ("snap/**", "snap/x\n/y"), ("**/*.png", "a\nb/c.png"),
                           ("*a*a*a*b", "\naa\nab"), ("a?b", "a\nb")):
            self.assertTrue(hs.glob_matches(glob, path), (glob, path))
            self.assertTrue(hs._nfa_glob_match(hs.glob_tokens(glob), path), (glob, path))
        self.assertFalse(hs.glob_matches("a?b", "a/b"))

    def test_nfa_agrees_with_the_regex_and_is_linear(self) -> None:
        import itertools
        import time

        alphabet = ("a", "/", "*", "?", "**", "**/")
        globs = ["".join(p) for n in range(4) for p in itertools.product(alphabet, repeat=n)]
        paths = ["".join(p) for n in range(5) for p in itertools.product("a/\nb", repeat=n)]
        for glob in globs:
            tokens = hs.glob_tokens(glob)
            rx = hs._tokens_regex(tokens)
            for path in paths:
                self.assertEqual(hs._nfa_glob_match(tokens, path), rx.fullmatch(path) is not None, (glob, path))
        start = time.monotonic()
        self.assertFalse(hs.glob_matches("*a" * 40 + "b", "a" * 4000))
        self.assertTrue(hs.glob_matches("**/" * 30 + "*a" * 30, "x/" * 50 + "a" * 30))
        self.assertLess(time.monotonic() - start, 10)

    def test_nfa_states(self) -> None:
        tokens = ("**/", "a")
        self.assertEqual(hs._glob_closure(tokens, {0}), {0, 1})
        self.assertEqual(hs._glob_closure(tokens, {~0}), {~0})
        self.assertEqual(hs._glob_closure(("*", "**", "x"), {0}), {0, 1, 2})
        self.assertEqual(hs._glob_step(tokens, {0, 1}, "b"), {~0})
        self.assertEqual(hs._glob_step(tokens, {~0}, "/"), {~0, 1})
        self.assertEqual(hs._glob_step(tokens, {1}, "a"), {2})
        self.assertEqual(hs._glob_step(("*",), {0}, "/"), set())
        self.assertEqual(hs._glob_step(("*",), {0, 1}, "x"), {0, 1})
        self.assertEqual(hs._glob_step(("**",), {0}, "/"), {0, 1})
        self.assertEqual(hs._glob_step(("?",), {0}, "/"), set())
        self.assertEqual(hs._glob_step(("?", "a"), {0}, "x"), {1})
        self.assertEqual(hs._glob_step(("*",), {0}, "*"), {0, 1})
        self.assertEqual(hs._glob_step(("a",), {0}, "*"), set())
        self.assertFalse(hs._nfa_glob_match(("a",), ""))
        self.assertTrue(hs._nfa_glob_match((), ""))
        self.assertFalse(hs._nfa_glob_match((), "a"))
        self.assertTrue(hs.glob_matches("*a*b*c", "xaybzc"))  # 3 star runs: the linear path
        self.assertFalse(hs.glob_matches("*a*b*c", "xay/bzc"))

class TestHarnessSchemaPrunedPathHardening(unittest.TestCase):
    def test_pruned_path_filter_skip_dirs_single_segment_and_nested_regenerable_dirs(self) -> None:
        pruned = hs.pruned_path_filter({"node_modules"}, iter(["out", "gen/proto"]))
        cases = {"node_modules/a.js": True, "pkg/node_modules/a.js": True, "node_modules": False, "out/x": True,
                 "a/out/x": True, "out": False, "outer/x": False, "gen/proto/x.py": True, "gen/proto/": True,
                 "gen/proto": False, "gen/protos/x": False, "sub/gen/proto/x": False, "gen/x": False, "a/b/c.py": False}
        for rel, want in cases.items():
            with self.subTest(rel=rel):
                self.assertIs(pruned(rel), want)
        self.assertFalse(hs.pruned_path_filter(())("a/b/c"))
        self.assertTrue(hs.pruned_path_filter((), ["a/b"])("a/b/c"))


class TestHarnessSchemaReportHardening(unittest.TestCase):
    REPORT = {"parser": "sarif", "path": "a.sarif"}
    CANONICAL = {"parser": "sarif", "path": "a.sarif", "thresholds": {
        "max_error_count": 0.0, "max_note_count": None, "max_total_count": None, "max_warning_count": None}}

    def _hook(self, name: str = "h", **extra: Any) -> dict[str, Any]:
        return {"name": name, "kind": "static_check", "command": "x", **extra}

    def test_report_is_kept_canonical_only_when_declared(self) -> None:
        self.assertEqual(hs.validate_hooks([self._hook()]), [self._hook(optional=False)])
        self.assertEqual(hs.validate_hooks([self._hook(report=self.REPORT)])[0]["report"], self.CANONICAL)

    def test_validate_hook_report_messages(self) -> None:
        self.assertEqual(hs.validate_hook_report(self.REPORT, "static_check", "L"), self.CANONICAL)
        for value in (None, [], "x", 1):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    hs.validate_hook_report(value, "static_check", "L")
                self.assertEqual(str(ctx.exception), "L.report must be an object with parser, path and optional thresholds")
        with self.assertRaises(ValueError) as ctx:
            hs.validate_hook_report(self.REPORT, "mutation", "L")
        self.assertTrue(str(ctx.exception).startswith("L.report is invalid: report parser 'sarif' supports only "))

    def test_report_paths_are_unique_case_insensitively(self) -> None:
        owners: dict[str, str] = {}
        hs._claim_report_path({"name": "a"}, owners)
        self.assertEqual(owners, {})
        hs._claim_report_path({"name": "a", "report": {"path": "Dir/A.sarif"}}, owners)
        self.assertEqual(owners, {"dir/a.sarif": "a"})
        hs._claim_report_path({"name": "b", "report": {"path": "b.sarif"}}, owners)
        with self.assertRaises(ValueError) as ctx:
            hs._claim_report_path({"name": "c", "report": {"path": "dir/a.SARIF"}}, owners)
        self.assertEqual(str(ctx.exception), "hooks 'a' and 'c' share report.path 'dir/a.SARIF'")
        hooks = [self._hook("a", report=self.REPORT), self._hook("b"), self._hook("c", report={**self.REPORT,
                                                                                               "path": "c.sarif"})]
        self.assertEqual([h["name"] for h in hs.validate_hooks(hooks)], ["a", "b", "c"])
        with self.assertRaises(ValueError):
            hs.validate_hooks([*hooks, self._hook("d", report=self.REPORT)])

    def test_hook_report_version_errors(self) -> None:
        hooks = [self._hook(), self._hook("r", report={}), "junk", {"report": None}]
        want = [f"L[1].report requires a schema_version 3 harness.json ({hs.MIGRATE_HINT})",
                f"L[3].report requires a schema_version 3 harness.json ({hs.MIGRATE_HINT})"]
        for manifest in (None, [3], {}, {"schema_version": 2}, {"schema_version": 3.0}, {"schema_version": 5}):
            with self.subTest(manifest=manifest):
                self.assertEqual(hs.hook_report_version_errors(manifest, hooks, "L"), want)
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 3}, hooks, "L"), [])
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 4}, hooks, "L"), [])
        self.assertEqual(hs.hook_report_version_errors(None, {"hooks": hooks}), [])
        self.assertTrue(hs.hook_report_version_errors(None, hooks)[0].startswith("hooks[1].report"))
        v2 = {"schema_version": 2, "runtime": {"runner": "host"}, "hooks": hooks}
        self.assertEqual(hs.version_key_errors(v2), [f"harness.json `runtime` requires schema_version 3 "
                                                     f"({hs.MIGRATE_HINT})", *(f"harness.json hooks{w[1:]}"
                                                                              for w in want)])
        self.assertEqual(hs.hook_report_version_errors(None, json.dumps(hooks), "L"), want)
        self.assertEqual(hs.hook_report_version_errors(None, "{bad", "L"), [])
        self.assertEqual(hs.hook_report_version_errors(None, None, "L"), [])

    def test_exclusive_is_a_strict_boolean_kept_only_when_true(self) -> None:
        self.assertEqual(hs.validate_hooks([self._hook(exclusive=True)]), [self._hook(optional=False, exclusive=True)])
        self.assertEqual(hs.validate_hooks([self._hook(exclusive=False)]), [self._hook(optional=False)])
        for value in (None, 0, 1, "true", []):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    hs.validate_hooks([self._hook(), self._hook("e", exclusive=value)])
                self.assertEqual(str(ctx.exception), "hooks[1].exclusive must be a boolean")

    def test_exclusive_is_a_schema_v3_only_hook_key(self) -> None:
        self.assertEqual(hs.V3_ONLY_HOOK_KEYS, ("report", "exclusive", "resources"))
        hooks = [self._hook(exclusive=False), self._hook("r", report={}, exclusive=True), {"exclusive": None}]
        want = [f"L[{idx}].{key} requires a schema_version 3 harness.json ({hs.MIGRATE_HINT})"
                for idx, key in ((0, "exclusive"), (1, "report"), (1, "exclusive"), (2, "exclusive"))]
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 2}, hooks, "L"), want)
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 3}, hooks, "L"), [])

    def test_unknown_hook_keys_are_rejected_with_the_allowed_list(self) -> None:
        self.assertEqual(hs.HOOK_KEYS, ("name", "kind", "command", "optional", "timeout", "description", "report",
                                        "exclusive", "resources", *hs.HOOK_META_KEYS))
        with self.assertRaises(ValueError) as ctx:
            hs.validate_hooks([self._hook(), self._hook("u", zeta=1, alpha=None)])
        self.assertEqual(str(ctx.exception), f"hooks[1] (u) has unknown key(s) 'alpha', 'zeta'; allowed: "
                                             f"{', '.join(hs.HOOK_KEYS)} (this Factonio version does not support them)")
        self.assertEqual(hs.validate_hooks([self._hook(description="d", timeout=3)])[0],
                         self._hook(description="d", timeout=3, optional=False))


if __name__ == "__main__":
    unittest.main()


_PHASES = {k: ["true"] for k in hs.PHASE_KEYS}


def _v2(**kw: Any) -> dict[str, Any]:
    return {"schema_version": 2, "phases": {k: list(v) for k, v in _PHASES.items()},
            "feature_map": [{"id": "a", "paths": ["x"]}], **kw}


def _v3(**kw: Any) -> dict[str, Any]:
    return {**_v2(), "schema_version": 3, **kw}


class TestSchemaVersions(unittest.TestCase):
    def test_constants(self) -> None:
        self.assertEqual((hs.HARNESS_SCHEMA_VERSION, hs.SUPPORTED_HARNESS_SCHEMA_VERSIONS), (4, (3, 4)))
        self.assertEqual(hs.SUPPORTED_RUNTIME_RUNNERS, ("host", "mise", "devcontainer"))
        self.assertEqual(hs.V3_ONLY_MANIFEST_KEYS,
                         {"runtime", "setup_steps", "watched_files", "cache_env", "regenerable_dirs", "dep_cache"})
        self.assertTrue(hs.V3_ONLY_MANIFEST_KEYS < hs.V3_MANIFEST_KEYS)
        self.assertNotIn("setup_command", hs.V3_MANIFEST_KEYS)

    def test_v3_validates_while_v1_retired_v2_and_unknown_versions_fail_closed(self) -> None:
        retired = ("harness.json schema_version 2 is retired (schema_version must be 3 or 4): "
                   "run `hermes factonio harness migrate <repo>`")
        self.assertEqual(hs.validate_manifest(_v2(setup_command=["make"])), [retired])
        self.assertEqual(hs.validate_manifest(_v2(setup_command=["make"]), allow_legacy_v2=True), [])
        full = _v3(runtime={"runner": "host"}, setup_steps=[{"cwd": ".", "argv": ["make", "deps"]}],
                   watched_files=["Makefile", "ci/**"], cache_env={"UV_CACHE_DIR": "{cache_dir}/uv"},
                   regenerable_dirs=["build"], setup_timeout=30, pure_core_globs=["core/**"])
        self.assertEqual(hs.validate_manifest(full), [])
        for bad in (1, 5, "3", 3.0, True, None):
            self.assertTrue(hs.validate_manifest({**full, "schema_version": bad}), bad)
            self.assertEqual(hs.version_key_errors({**full, "schema_version": bad}), [])

    def test_v3_only_keys_on_v2_are_rejected(self) -> None:
        values = {"runtime": {"runner": "host"}, "setup_steps": [{"cwd": ".", "argv": ["x"]}],
                  "watched_files": ["a"], "cache_env": {}, "regenerable_dirs": []}
        for key, value in values.items():
            self.assertEqual(hs.validate_manifest(_v2(**{key: value}), allow_legacy_v2=True), [
                f"harness.json `{key}` requires schema_version 3 (run `hermes factonio harness migrate <repo>`)"])

    def test_setup_command_and_unknown_keys_are_rejected_on_v3(self) -> None:
        self.assertEqual(hs.version_key_errors(_v3(setup_command=["x"])), [
            "harness.json `setup_command` is not allowed in schema_version 3; declare `setup_steps`"])
        self.assertEqual(hs.version_key_errors(_v3(targets=[], extra=1)), [
            "harness.json has unknown top-level key(s) ['extra', 'targets'] for schema_version 3"])
        self.assertEqual(hs.version_key_errors(_v2(targets=[])), [])


class TestV3FieldValidation(unittest.TestCase):
    def assert_invalid(self, key: str, value: Any, needle: str) -> None:
        errors = hs.validate_manifest(_v3(**{key: value}))
        self.assertEqual(len(errors), 1, (key, value, errors))
        self.assertIn(needle, errors[0])

    def test_runtime_accepts_exactly_the_registered_runners(self) -> None:
        from factonio.foundation.registries import ENV_RUNNER_REGISTRY

        self.assertEqual(hs.SUPPORTED_RUNTIME_RUNNERS, tuple(ENV_RUNNER_REGISTRY.ids()))
        mise = {"runner": "mise", "config_file": "mise.toml", "tools": ["python@3.12", "node@22"]}
        dev = {"runner": "devcontainer", "config_path": ".devcontainer/ci.json", "workspace_folder": "/workspaces/r"}
        for good in ({"runner": "host"}, {"runner": "mise"}, mise, {"runner": "devcontainer"}, dev):
            out = hs.validate_runtime(good)
            self.assertEqual((out, type(out), type(out.get("tools", []))), (good, dict, list))
            self.assertIsNot(out, good)
            self.assertEqual(hs.validate_manifest(_v3(runtime=good)), [])

    def test_runtime_fails_closed(self) -> None:
        cases = (
            (None, "runtime must be a mapping with a 'runner' key"), ("host", "runtime must be a mapping"),
            ({}, "runtime.runner must be one of host, mise, devcontainer"),
            ({"runner": "docker"}, "runtime.runner must be one of"), ({"runner": "nix"}, "runtime.runner must be one"),
            ({"runner": None}, "runtime.runner"), ({"runner": ["host"]}, "runtime.runner"), ({"runner": "HOST"}, "one of"),
            ({"runner": "host", "image": "x"}, "allows only runner; got 1 unknown key(s)"),
            ({"runner": "host", "tools": ["a@1"]}, "allows only runner"),
            ({"runner": "mise", "tools": []}, "runtime.tools must be a list of 1 to"),
            ({"runner": "mise", "tools": "python@3"}, "runtime.tools must be a list"),
            ({"runner": "mise", "tools": ["python"]}, "tool spec"),
            ({"runner": "mise", "tools": ["a@1", "a@1"]}, "must not repeat"),
            ({"runner": "mise", "config_file": "../x.toml"}, "runtime.config_file must be a normalized"),
            ({"runner": "mise", "config_file": ".factonio/m.toml"}, "must not name .git or .factonio"),
            ({"runner": "mise", "image": "x"}, "allows only config_file, runner, tools"),
            ({"runner": "devcontainer", "config_path": "a.yaml"}, "runtime.config_path must end with .json"),
            ({"runner": "devcontainer", "config_path": 3}, "runtime.config_path must be a normalized"),
            ({"runner": "devcontainer", "workspace_folder": "rel"}, "runtime.workspace_folder must be a normalized"),
            ({"runner": "devcontainer", "workspace_folder": "/"}, "runtime.workspace_folder"),
            ({"runner": "devcontainer", "image": "x"}, "allows only config_path, runner, workspace_folder"),
        )
        for bad, needle in cases:
            with self.assertRaises(ValueError, msg=bad) as ctx:
                hs.validate_runtime(bad)
            self.assertIn(needle, str(ctx.exception), bad)
            self.assert_invalid("runtime", bad, needle)

    def test_setup_steps(self) -> None:
        steps = [{"cwd": ".", "argv": ["  Npm", "ci "]}, {"cwd": "web/app", "argv": ["make", "x y"]}]
        self.assertEqual(hs.validate_setup_steps(steps), steps)
        self.assertIsNot(hs.validate_setup_steps(steps)[0], steps[0])
        self.assertEqual(hs.validate_setup_steps([]), [])
        self.assertEqual(len(hs.validate_setup_steps([{"cwd": ".", "argv": ["x"]}] * 32)), 32)
        for bad in (None, {}, "make deps", [["make"]], [{"argv": ["x"]}], [{"cwd": ".", "argv": "make deps"}],
                    [{"cwd": ".", "argv": ["x"], "shell": True}], [{"cwd": ".", "argv": ["x"]}] * 33):
            self.assertRaises(ValueError, hs.validate_setup_steps, bad)
        for cwd in ("", "/abs", "../up", "a/../b", "a/", "./a", ".git", ".git/hooks", ".factonio", ".factonio/x",
                    "a*", "a\\b", None, 1, "a\nb"):
            with self.assertRaisesRegex(ValueError, r"setup_steps\[0\]\.cwd must be '\.' or a normalized"):
                hs.validate_setup_steps([{"cwd": cwd, "argv": ["x"]}])
        for argv in ([], [""], ["  "], ["a", 1], ["a\x00"], ["\ud800"], [None]):
            with self.assertRaisesRegex(ValueError, r"setup_steps\[0\]\.argv"):
                hs.validate_setup_steps([{"cwd": ".", "argv": argv}])
        self.assert_invalid("setup_steps", None, "setup_steps must be a list of at most 32 {cwd, argv} objects")

    def test_watched_files(self) -> None:
        self.assertEqual(hs.validate_watched_files([" Makefile", "ci/**", "docs/"]), ["Makefile", "ci/**", "docs/"])
        for bad in ([], None, ["../x"], ["/abs"], ["a\\b"], [""], [1], "Makefile"):
            self.assertRaises(ValueError, hs.validate_watched_files, bad)
        for bad in ([".factonio/harness.json"], [".git/config"]):
            self.assert_invalid("watched_files", bad, "must not name .git or .factonio")
        self.assertRaisesRegex(ValueError, "at most 256", hs.validate_watched_files, [f"f{i}" for i in range(257)])
        self.assertEqual(len(hs.validate_watched_files([f"f{i}" for i in range(256)])), 256)

    def test_cache_env_and_regenerable_dirs_use_the_foundation_validators(self) -> None:
        self.assert_invalid("cache_env", {"PATH": "{cache_dir}"}, "blocked environment variable")
        self.assert_invalid("cache_env", {"UV_CACHE_DIR": "/tmp/x"}, "cache_env.UV_CACHE_DIR value must be")
        self.assert_invalid("cache_env", None, "cache_env must be a mapping")
        self.assert_invalid("regenerable_dirs", [".git"], "must not name .git or .factonio")
        self.assert_invalid("regenerable_dirs", None, "regenerable_dirs must be a list")


class TestPureHelpers(unittest.TestCase):
    def test_normalize_setup_steps(self) -> None:
        self.assertEqual(hs.normalize_setup_steps({}), [])
        self.assertEqual(hs.normalize_setup_steps({"setup_command": ["uv", "sync"]}),
                         [{"cwd": ".", "argv": ["uv", "sync"]}])
        steps = [{"cwd": "a", "argv": ["b"]}]
        self.assertEqual(hs.normalize_setup_steps({"setup_steps": steps, "setup_command": ["ignored"]}), steps)
        self.assertRaises(ValueError, hs.normalize_setup_steps, {"setup_command": "uv sync"})
        self.assertRaises(ValueError, hs.normalize_setup_steps, {"setup_steps": None})

    def test_migrate_manifest(self) -> None:
        hooks = [{"name": "h", "kind": "static_check", "command": "x", "optional": False}]
        probes = [{"name": "p", "command": "a", "negative_command": "b", "exit_code": 1}]
        v2 = _v2(hooks=hooks, sensitivity_probes=probes, setup_command=["uv", "sync"], setup_timeout=9, repo="r")
        out = hs.migrate_manifest(v2)
        self.assertEqual(list(out), ["schema_version", "phases", "feature_map", "hooks", "sensitivity_probes",
                                     "setup_steps", "setup_timeout", "repo", "runtime"])
        self.assertEqual(out["runtime"], {"runner": "host"})
        self.assertEqual(out["schema_version"], 4)
        self.assertEqual(out["setup_steps"], [{"cwd": ".", "argv": ["uv", "sync"]}])
        self.assertEqual((out["hooks"], out["sensitivity_probes"]), (hooks, probes))
        self.assertEqual(hs.validate_manifest(out), [])
        out["hooks"][0]["command"] = "edited"
        out["setup_steps"][0]["argv"].append("x")
        self.assertEqual((v2["hooks"][0]["command"], v2["setup_command"]), ("x", ["uv", "sync"]))
        self.assertEqual(hs.migrate_manifest(_v2()), _v3(runtime={"runner": "host"}, schema_version=4))
        self.assertEqual(hs.migrate_manifest(_v3(watched_files=["a"])), _v3(watched_files=["a"], schema_version=4))
        with self.assertRaisesRegex(ValueError, "cannot migrate an invalid harness.json: harness.json schema_version"):
            hs.migrate_manifest({**_v2(), "schema_version": 1})
        with self.assertRaisesRegex(ValueError, r"does not allow top-level key\(s\) \['targets'\]"):
            hs.migrate_manifest(_v2(targets=[]))

    def test_watched_file_matches(self) -> None:
        paths = ["Makefile", "ci/a.yml", "ci/b/c.yml", "src/x.py"]
        self.assertEqual(hs.watched_file_matches(["ci/**", "Makefile", "ci/**", 3, " ", ["x"]], paths),
                         ["Makefile", "ci/a.yml", "ci/b/c.yml"])
        self.assertEqual(hs.watched_file_matches([], paths), [])
        self.assertEqual(hs.watched_file_matches(["nope"], paths), [])

    def test_watched_file_warnings(self) -> None:
        warnings: list[str] = []
        self.assertEqual(hs.watched_file_warnings({"watched_file_changes": []}, warnings), [])
        self.assertEqual(warnings, [])
        many = [f"f{i}" for i in range(22)]
        self.assertEqual(hs.watched_file_warnings({"watched_file_changes": many}, warnings), many)
        self.assertTrue(warnings[0].startswith("watched_files changed vs the base (review for indirect gate "
                                               "loosening; non-blocking): f0, f1,"))
        self.assertTrue(warnings[0].endswith("f19 (+2 more)"), warnings[0])

    def test_verify_md_schema_line(self) -> None:
        self.assertIn("- Schema: `.factonio/harness.json` (schema_version 4)\n", hm.render_verify_md({}))
        self.assertIn("(schema_version 2)\n", hm.render_verify_md({"schema_version": 2}))
        text = ("# Hand\n\nprose (schema_version 2) stays\n- Schema: `.factonio/harness.json` (schema_version 2)\n"
                "- Schema: `.factonio/harness.json` (schema_version 2)\r\nmore\n")
        out = hm.update_verify_md_schema_line(text, 3)
        self.assertEqual(out, text.replace("json` (schema_version 2)\n-", "json` (schema_version 3)\n-", 1))
        self.assertEqual(hm.update_verify_md_schema_line("no header\n", 3), "no header\n")
        crlf = "a\r\n- Schema: `.factonio/harness.json` (schema_version 2)\r\nb (schema_version 2)\r\n"
        self.assertEqual(hm.update_verify_md_schema_line(crlf, 3), crlf.replace("json` (schema_version 2)", "json` (schema_version 3)"))
        self.assertEqual(hm.update_verify_md_schema_line(crlf.replace(")\r\n", ") \r\n", 1), 3),
                         crlf.replace(")\r\n", ") \r\n", 1))

    def test_cache_env_subpaths(self) -> None:
        self.assertEqual(hs.cache_env_subpaths({"A_DIR": "{cache_dir}", "B_DIR": "{cache_dir}/x/y"}),
                         {"A_DIR": "", "B_DIR": "x/y"})
        self.assertEqual(hs.cache_env_subpaths({}), {})
        self.assertRaises(ValueError, hs.cache_env_subpaths, {"A_DIR": "{cache_dir}/../x"})

    def test_resolve_container_cache_env_is_confined_to_a_container_cache_root(self) -> None:
        root = "/tmp/factonio-cache-0a1b/3"
        self.assertEqual(hs.resolve_container_cache_env({"A_DIR": "{cache_dir}", "B_DIR": "{cache_dir}/x/y"}, root),
                         {"A_DIR": root, "B_DIR": root + "/x/y"})
        self.assertEqual(hs.resolve_container_cache_env({"A_DIR": "{cache_dir}/z"}, "/tmp/factonio-cache-q"),
                         {"A_DIR": "/tmp/factonio-cache-q/z"})
        self.assertEqual(hs.resolve_container_cache_env({}, "/tmp/factonio-cache-z"), {})
        self.assertEqual(hs.CONTAINER_CACHE_PREFIX, "/tmp/factonio-cache-")
        for bad_dir in ("/tmp/other", "/tmp/factonio-cache-", "/var/factonio-cache-x", "/tmp", "/tmp/factonio-cache-_x",
                        "/x/tmp/factonio-cache-a", "/tmp/factonio-cache-" + "a" * 65):
            with self.subTest(bad_dir=bad_dir), self.assertRaisesRegex(
                    ValueError, "container cache dir must be at or under /tmp/factonio-cache-<id>"):
                hs.resolve_container_cache_env({"A_DIR": "{cache_dir}"}, bad_dir)
        for bad_dir in ("tmp/factonio-cache-x", "/tmp/factonio-cache-x/../y", "/tmp/factonio-cache-x/", None, "/"):
            with self.subTest(bad_dir=bad_dir), self.assertRaisesRegex(ValueError, "container cache dir"):
                hs.resolve_container_cache_env({"A_DIR": "{cache_dir}"}, bad_dir)
        for bad_env in ({"A_DIR": "{cache_dir}/../x"}, {"PATH": "{cache_dir}"}, {"A_DIR": "/abs"}, ["A_DIR"]):
            with self.subTest(bad_env=bad_env), self.assertRaises(ValueError):
                hs.resolve_container_cache_env(bad_env, root)
        with mock.patch.object(hs, "cache_env_subpaths", return_value={"A_DIR": "../escape"}), \
                self.assertRaisesRegex(ValueError, "cache_env A_DIR resolves outside the container cache directory"):
            hs.resolve_container_cache_env({}, root)
        with mock.patch.object(hs, "cache_env_subpaths", return_value={"A_DIR": "../3x"}), \
                self.assertRaisesRegex(ValueError, "resolves outside"):
            hs.resolve_container_cache_env({}, root)


class TestHarnessProfilesGradleSettingsHardening(unittest.TestCase):
    def test_include_forms_and_module_paths(self) -> None:
        parse = hp.parse_gradle_settings_includes
        self.assertEqual(parse('rootProject.name = "r"\ninclude(":app", ":lib:core")\n'), ["app", "lib/core"])
        self.assertEqual(parse("include ':app', ':lib:core'"), ["app", "lib/core"])
        self.assertEqual(parse('include(":x")\n\tinclude \t":y"\n  include (\'z\')'), ["x", "y", "z"])
        self.assertEqual(parse('include(\n  ":a",\n  ":b", // c\n)\ninclude ":c"'), ["a", "b", "c"])
        self.assertEqual(parse("include ':a', \t\n  ':b'\ninclude ':c'\n':d'"), ["a", "b", "c"])
        self.assertEqual(parse("include ':a'\n  ':b'"), ["a"])
        self.assertEqual(parse("include ':a',\n\n':b'"), ["a"])
        self.assertEqual(parse("include ':a', ':b'"), ["a", "b"])
        self.assertEqual(parse('include(":a", ":a", "b")'), ["a", "b"])
        self.assertEqual(parse('include(":a"\ninclude(":b")\ninclude(":c")'), [])
        self.assertEqual(parse('include(":a")\ninclude(":b"'), ["a"])
        self.assertEqual(parse('x include(":a")\nincludeBuild("b")\nincludeFlat("c")\ninclude\n(":d")'), [])

    def test_non_literal_and_unsafe_arguments_are_dropped(self) -> None:
        bad = ['"$x"', '"${b}/x"', 'listOf(":l", ":m")', 'p', '":a\\\\b"', '"../x"', '":."', '":.."', '"::a"',
               '"a::b"', '"a:"', '":"', '""', '"a*"', '"a?"', '"[a]"', '"/abs"', '"a b"', '":a\'"', "':a\"'",
               '":a" + ":b"']
        for arg in bad:
            with self.subTest(arg=arg):
                self.assertEqual(hp.parse_gradle_settings_includes(f"include({arg}, \":ok\")"), ["ok"])
        self.assertEqual(hp.parse_gradle_settings_includes('include("a:b", \':c\', " :d ")'), ["a/b", "c"])
        self.assertEqual(hp._gradle_module_dir("  ':x:y'  "), "x/y")
        self.assertEqual(hp._gradle_module_dir("'x\""), None)
        for token in ("'", '"', '":a', "':a\"", ":a"):
            self.assertIsNone(hp._gradle_module_dir(token))
        self.assertEqual(hp.parse_gradle_settings_includes('include(":a, ":ok")'), [])

    def test_comments_quotes_and_bounds(self) -> None:
        parse = hp.parse_gradle_settings_includes
        self.assertEqual(parse('/* include(":h")\n */include(":a")\n/* open\ninclude(":lost")'), ["a"])
        self.assertEqual(parse('/*\n*/ include ":a",\n/* c */ ":b"'), ["a", "b"])
        self.assertEqual(parse('x // include(":no")\n  include(":y") // ":z")'), ["y"])
        self.assertEqual(parse('include(":a//b", ":c/*d*/")\ninclude(":e")'), ["e"])
        self.assertEqual(parse("include(\":it's\", ':q\"x', \":ok\")"), ["ok"])
        self.assertEqual(parse('val s = "\ninclude(\":a\")'), ["a"])
        self.assertEqual(hp._strip_gradle_comments('a/*x\ny*/b//c\nd'), "a\nb\nd")
        self.assertEqual(hp._strip_gradle_comments('"/*" \'//\' /'), '"/*" \'//\' /')
        self.assertEqual(hp._strip_gradle_comments("x // c"), "x ")
        for bad in (None, 7, [":a"], b'include(":a")'):
            self.assertEqual(parse(bad), [])
        pad = "\n" * (hp.MAX_WORKSPACE_LINES - 1)
        self.assertEqual(parse(pad + 'include(":a")\ninclude(":b")'), ["a"])
        self.assertEqual(len(parse("".join(f'include(":m{i}")\n' for i in range(hp.MAX_WORKSPACE_PATTERNS + 5)))),
                         hp.MAX_WORKSPACE_PATTERNS)

    def test_nested_expressions_split_only_top_level_commas(self) -> None:
        parse = hp.parse_gradle_settings_includes
        self.assertEqual(parse("include moduleNames(':a', ':phantom', ':c')"), [])
        self.assertEqual(parse("include ':a', moduleNames(':p', ':q'), [':r', ':s'], {':t'}, ':c'"), ["a", "c"])
        self.assertEqual(parse('include(":a", listOf(":p", ":q"), mapOf(":r" to ":s"), ":c")'), ["a", "c"])
        self.assertEqual(parse("include names(\n':p',\n':q')\ninclude ':ok'"), ["ok"])
        self.assertEqual(parse('include(f(":p"]), ":ok")\ninclude ":z")\ninclude ":y"'), ["y"])
        self.assertEqual(parse("include ':a', ':b'])\ninclude ':c'"), ["a", "c"])
        self.assertEqual(parse("include names(':p'\ninclude ':lost'"), [])

    def test_triple_quoted_strings_hide_includes(self) -> None:
        parse = hp.parse_gradle_settings_includes
        self.assertEqual(parse('val example = """\ninclude(":phantom")\n"""\ninclude(":ok")'), ["ok"])
        self.assertEqual(parse("def s = \'\'\'\ninclude \':phantom\'\n\'\'\'\ninclude \':ok\'"), ["ok"])
        self.assertEqual(parse('include(":a")\nval s = """\ninclude(":phantom")\ninclude(":b")'), ["a"])
        self.assertEqual(parse("include(':a')\ndef s = \'\'\'\ninclude ':phantom'"), ["a"])
        self.assertEqual(parse('include("""x""", """\n""", ":ok")'), ["ok"])
        self.assertEqual(parse('val s = """ // x\n/* """\ninclude(":ok") // """'), ["ok"])
        self.assertEqual(hp._strip_gradle_comments('a"""x\ny"""b\'\'\'\'\'\'c'), 'a"""\n"""b\'\'\'\'\'\'c')
        self.assertEqual(hp._strip_gradle_comments('a """x\ny'), "a ")

    def test_escaped_quotes_stay_inside_ordinary_strings(self) -> None:
        parse = hp.parse_gradle_settings_includes
        self.assertEqual(parse('include(":bad\\"", ":ok")'), ["ok"])
        self.assertEqual(parse("include ':bad\\'', ':ok'"), ["ok"])
        self.assertEqual(parse('val message = "\\"/*"\ninclude(":ok")'), ["ok"])
        self.assertEqual(parse("def m = '\\'//'\ninclude ':ok'"), ["ok"])
        self.assertEqual(parse('include("\\\\", ":ok")\nval s = "\\\\" /* x */\ninclude(":b")'), ["ok", "b"])
        self.assertEqual(parse('val s = "a\\\ninclude(":ok")'), ["ok"])
        self.assertEqual(parse('val s = "a\nval t = ""/*\ninclude(":x")\n*/\ninclude(":ok")'), ["ok"])
        self.assertEqual(parse("include ':a', 'x,\n'', ':ok'"), ["a", "ok"])
        self.assertEqual(hp._strip_gradle_comments('"\\"/*" /* c */x'), '"\\"/*" x')
        self.assertEqual(hp._quote_after('"', False, "\\"), ('"', True))
        self.assertEqual(hp._quote_after('"', True, '"'), ('"', False))
        self.assertEqual(hp._quote_after('"', False, '"'), ("", False))

    def test_nested_block_comments_hide_includes(self) -> None:
        parse = hp.parse_gradle_settings_includes
        self.assertEqual(parse('/* outer\n/* inner */\ninclude(":phantom")\n*/\ninclude(":ok")'), ["ok"])
        self.assertEqual(parse('/* a /* b /* c */ */ include(":p") */include(":ok")'), ["ok"])
        self.assertEqual(parse('/**/include(":a")\n/*/ include(":p") */include(":b")'), ["a", "b"])
        self.assertEqual(parse('include(":a")\n/* a /* b */\ninclude(":lost")'), ["a"])
        self.assertEqual(hp._strip_gradle_comments("a/*\n/*\n*/\n*/b"), "a\n\n\nb")
        self.assertEqual(hp._gradle_skip_end("x/* /* */ */", 1, "/*", "*/"), 10)
        self.assertEqual(hp._gradle_skip_end("/* /* */", 0, "/*", "*/"), -1)

    def test_projectdir_remapping_drops_module_or_fails_closed(self) -> None:
        parse = hp.parse_gradle_settings_includes
        inc = 'include(":app", ":ok", ":app:sub", ":apple")\n'
        for remap in ('project(":app").projectDir = file("c")', "project(':app').projectDir = file('c')",
                      'project ( ":app" ) . setProjectDir(file("c"))', 'settings.project(":app").projectDir = x'):
            with self.subTest(remap=remap):
                self.assertEqual(parse(inc + remap), ["ok", "apple"])
        for dynamic in ('rootProject.children.forEach { it.projectDir = file("o/${it.name}") }',
                        'findProject(":app")?.projectDir = file("c")', 'project(name).projectDir = x',
                        'project("$n").projectDir = x', 'project(":a\\"b").projectDir = x',
                        'project(":").projectDir = x', 'project(":app") { projectDir = x }',
                        'myproject(":app").projectDir = x', '$project(":app").projectDir = x'):
            with self.subTest(dynamic=dynamic):
                self.assertEqual(parse(inc + dynamic), [])
        self.assertEqual(parse('// project(":app").projectDir = file("c")\ninclude(":app")'), ["app"])
        self.assertEqual(parse('/* x.projectDir */ include(":app")\nval s = "a.projectDir" + \'.setProjectDir\''),
                         ["app"])
        self.assertEqual(parse(inc + 'project(":app").projectDirs = x\nval projectDirectory = 1'),
                         ["app", "ok", "app/sub", "apple"])
        self.assertEqual(hp._mask_gradle_strings('a"b\\"c"d\'e\nf'), 'a"    "d\' \nf')
        self.assertEqual(hp._mask_gradle_strings('""x"\\\n""y'), '""x" \n""y')
        self.assertEqual(hp._gradle_remapped_dirs('project(":a:b").projectDir = x'), {"a/b"})

    def test_gradle_lockfile_is_own_build_signal_only_with_settings(self) -> None:
        root = {"settings.gradle.kts", "build.gradle.kts"}
        module = {"app/build.gradle.kts", "app/gradle.lockfile"}
        self.assertEqual(hp.detect_subdir_polyglot(root | module, ["app"]), [])
        for settings in ("settings.gradle", "settings.gradle.kts"):
            with self.subTest(settings=settings):
                out = hp.detect_subdir_polyglot(root | module | {f"app/{settings}"})
                self.assertEqual([(e["dir"], e["commands"]["test"]) for e in out], [("app", ["cd app && gradle test"])])
        out = hp.detect_subdir_polyglot(root | {"app/pom.xml", "app/yarn.lock", "app/package.json"})
        self.assertEqual([e["dir"] for e in out], ["app"])
        self.assertEqual([e["dir"] for e in hp.detect_subdir_polyglot({"package.json"} | module)], ["app"])


class TestHarnessProfilesPackageManagerHardening(unittest.TestCase):
    def test_node_lockfile_precedence(self) -> None:
        self.assertEqual(hp.NODE_LOCKFILES, (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"),
                                             ("bun.lockb", "bun"), ("package-lock.json", "npm")))
        names = [name for name, _ in hp.NODE_LOCKFILES]
        for i, (name, manager) in enumerate(hp.NODE_LOCKFILES):
            with self.subTest(name=name):
                files = set(names[i:])
                self.assertEqual(hp.detect_node_package_manager(files, {"packageManager": "yarn@4"}), (manager, True))
                self.assertEqual(hp.detect_node_package_manager({name}, None), (manager, True))

    def test_node_package_manager_field(self) -> None:
        cases: list[tuple[Any, tuple[str, bool]]] = [
            ({"packageManager": "pnpm@9.1.0+sha512.abc"}, ("pnpm", False)),
            ({"packageManager": " Yarn@4.1.0 "}, ("yarn", False)),
            ({"packageManager": "bun+sha1.x"}, ("bun", False)),
            ({"packageManager": "npm"}, ("npm", False)),
            ({"packageManager": "deno@1"}, ("npm", False)),
            ({"packageManager": "@pnpm/x"}, ("npm", False)),
            ({"packageManager": "pnpmx@1"}, ("npm", False)),
            ({"packageManager": ""}, ("npm", False)),
            ({"packageManager": 7}, ("npm", False)),
            ({"packageManager": ["pnpm"]}, ("npm", False)),
            ({}, ("npm", False)),
            (["packageManager"], ("npm", False)),
            (None, ("npm", False)),
        ]
        for pkg, expected in cases:
            with self.subTest(pkg=pkg):
                self.assertEqual(hp.detect_node_package_manager({"package.json", "bun.lock.bak"}, pkg), expected)
        self.assertEqual(hp.NODE_MANAGERS, frozenset({"pnpm", "yarn", "bun", "npm"}))

    def test_node_commands(self) -> None:
        setup = {(m, locked): hp.node_setup_command(m, locked) for m in ("pnpm", "yarn", "bun", "npm")
                 for locked in (True, False)}
        self.assertEqual(setup, {
            ("pnpm", True): "pnpm install --frozen-lockfile", ("pnpm", False): "pnpm install",
            ("yarn", True): "yarn install --frozen-lockfile", ("yarn", False): "yarn install",
            ("bun", True): "bun install --frozen-lockfile", ("bun", False): "bun install",
            ("npm", True): "npm ci", ("npm", False): "npm install",
        })
        expected = {
            "pnpm": ["pnpm test", "pnpm run build", "pnpm run lint", "pnpm run start", "pnpm run dev"],
            "yarn": ["yarn test", "yarn build", "yarn lint", "yarn start", "yarn dev"],
            "bun": ["bun test", "bun run build", "bun run lint", "bun run start", "bun run dev"],
            "npm": ["npm test", "npm run build", "npm run lint", "npm start", "npm run dev"],
        }
        for manager, cmds in expected.items():
            with self.subTest(manager=manager):
                self.assertEqual([hp.node_script_command(manager, s) for s in ("test", "build", "lint", "start", "dev")],
                                 cmds)
        self.assertEqual(hp.NODE_TEST_COMMANDS, ("pnpm test", "yarn test", "bun test", "npm test"))

    def test_python_setup_precedence(self) -> None:
        names = ["uv.lock", "poetry.lock", "Pipfile.lock", "Pipfile", "pyproject.toml"]
        expected = ["uv sync", "poetry install", "pipenv install", "pipenv install", "python3 -m pip install -e ."]
        for i, cmd in enumerate(expected):
            with self.subTest(name=names[i]):
                self.assertEqual(hp.detect_python_setup_command(set(names[i:])), cmd)
                self.assertEqual(hp.detect_python_setup_command({names[i]}), cmd)
        self.assertIsNone(hp.detect_python_setup_command(set()))
        self.assertIsNone(hp.detect_python_setup_command({"setup.py", "requirements.txt", "uv.lock.bak"}))

    def test_js_hooks(self) -> None:
        dc = {"name": "dependency-cruiser", "configured": True, "installed": True, "paths": [".dependency-cruiser.cjs"]}
        fc = {"name": "fast-check", "configured": True, "installed": True}
        profile = {"capabilities": {"architecture_linters": [dc], "property_frameworks": [fc]},
                   "commands": {"test": ["npm test"]}}
        (*_, arch, prop), planned = hp._js_hooks(profile, {hp.KNOWN_VIOLATIONS, "src/a.js"}, _STARTER_TEXTS)
        mk, raw = "mkdir -p build/factonio && ", "build/factonio/depcruise.json"
        conv = f" && python3 .factonio/depcruise_to_sarif.py {raw} build/factonio/architecture-js.sarif"
        self.assertEqual(arch["command"], f"{mk}npx --no-install depcruise --config .dependency-cruiser.cjs "
                         f"--ignore-known .dependency-cruiser-known-violations.json --output-type json src > {raw}"
                         f"{conv} && python3 .factonio/baseline_ratchet.py .dependency-cruiser-known-violations.json")
        self.assertEqual(sorted(planned), [".factonio/baseline_ratchet.py", ".factonio/crap_check.py",
                                           ".factonio/depcruise_to_sarif.py", ".factonio/oxlint-complexity.json",
                                           ".factonio/oxlintrc.json"])
        self.assertTrue(arch["description"].endswith("on this repository."))
        self.assertTrue(prop["description"].endswith("on this repository."))
        (*_, arch2, prop2), planned2 = hp._js_hooks({}, {"lib/a.js", "x/src/b.js"}, _STARTER_TEXTS)
        self.assertEqual(arch2["command"], f"{mk}npx --no-install depcruise --config .factonio/dependency-cruiser.cjs "
                         f"--ignore-known .factonio/dependency-cruiser-known-violations.json --output-type json . > "
                         f"{raw}{conv} && python3 .factonio/baseline_ratchet.py "
                         ".factonio/dependency-cruiser-known-violations.json")
        self.assertEqual(planned2, {f".factonio/{n}": f"<{n}>" for n in hp.JS_STARTERS})
        self.assertEqual(arch2["description"], "dependency-cruiser rules (ratcheted by the known-violations baseline).")
        self.assertEqual(prop2["description"], "fast-check properties run by the package test script.")
        no_rules = {"capabilities": {"architecture_linters": [dict(dc, paths=[])], "property_frameworks": [fc]},
                    "commands": {"test": ["npm run test"]}}
        (*_, arch3, prop3), _ = hp._js_hooks(no_rules, set(), _STARTER_TEXTS)
        self.assertIn("--config .factonio/dependency-cruiser.cjs", arch3["command"])
        self.assertFalse(arch3["description"].endswith("on this repository."))
        self.assertFalse(prop3["description"].endswith("on this repository."))
        # Adopted rules without a root known-violations file: today's command, no ratchet and no ratchet starter.
        (*_, arch4, _p), planned4 = hp._js_hooks(profile, {"src/a.js"}, _STARTER_TEXTS)
        self.assertEqual(arch4["command"], f"{mk}npx --no-install depcruise --config .dependency-cruiser.cjs "
                         f"--output-type json src > {raw}{conv}")
        self.assertNotIn(".factonio/baseline_ratchet.py", planned4)
        with self.assertRaisesRegex(ValueError, "templates/oxlintrc.json is required"):
            hp._js_hooks({}, set(), {})

    def test_js_starter_hooks_adopt_oxlint_and_pick_the_test_runner(self) -> None:
        def js(caps: dict[str, Any], setup: tuple[str, ...] = ()) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
            profile = {"capabilities": caps, "commands": {"setup": list(setup)}}
            hooks, planned = hp._js_hooks(profile, {"src/a.ts"}, _STARTER_TEXTS)
            return {h["name"]: h for h in hooks}, planned

        out, mkdir = "build/factonio", "mkdir -p build/factonio && "
        clear, copy = f"{mkdir}rm -f {out}/coverage-js.info && ", f" && cp {out}/coverage/lcov.info {out}/coverage-js.info"
        vitest = (f"{clear}npx --no-install vitest run --coverage.enabled --coverage.reporter=lcov "
                  f"--coverage.reportsDirectory={out}/coverage --reporter=default --reporter=junit "
                  f"--outputFile.junit={out}/junit.xml{copy}")
        bun = (f"{clear}bun test --coverage --coverage-reporter=lcov --coverage-dir={out}/coverage "
               f"--reporter=junit --reporter-outfile={out}/junit.xml{copy}")
        fresh, planned = js({})
        self.assertEqual(list(fresh), ["lint-js", "typecheck-js", "tests-js", "code-health-js", "architecture-js",
                                       "property-tests-js"])
        self.assertTrue(all(h["optional"] for h in fresh.values()))
        self.assertEqual(fresh["lint-js"]["command"], f"{mkdir}npx --no-install oxlint -c .factonio/oxlintrc.json "
                         f"--type-aware --type-check -f sarif > {out}/oxlint.sarif")
        self.assertEqual(fresh["lint-js"]["report"], {"parser": "sarif", "path": f"{out}/oxlint.sarif"})
        self.assertEqual(fresh["typecheck-js"]["command"], "npx --no-install tsrs --noEmit")
        self.assertNotIn("report", fresh["typecheck-js"])
        self.assertEqual(fresh["tests-js"]["command"], vitest)
        self.assertIs(fresh["tests-js"]["exclusive"], True)
        self.assertEqual(fresh["tests-js"]["report"], {"parser": "lcov", "path": f"{out}/coverage/lcov.info"})
        self.assertEqual(fresh["code-health-js"]["command"], f"{mkdir}npx --no-install oxlint -c "
                         f".factonio/oxlint-complexity.json -f sarif > {out}/complexity-js.sarif && test -f "
                         f"{out}/coverage-js.info && python3 .factonio/crap_check.py --complexity "
                         f"{out}/complexity-js.sarif --lcov {out}/coverage-js.info --out {out}/code-health-js.json")
        self.assertEqual({k: fresh["code-health-js"].get(k) for k in ("max_crap", "changed_only", "report")},
                         {"max_crap": 10, "changed_only": True,
                          "report": {"parser": "code_health", "path": f"{out}/code-health-js.json"}})
        self.assertNotIn("max_clone_percent", fresh["code-health-js"])
        self.assertIn(".factonio/oxlintrc.json", planned)
        ox = {"name": "oxlint", "configured": True, "installed": True}
        adopted, planned = js({"linters": [ox], "typecheckers": [{"name": "tsc", "configured": True}]})
        self.assertEqual(adopted["lint-js"]["command"], f"{mkdir}npx --no-install oxlint --type-aware --type-check "
                         f"-f sarif > {out}/oxlint.sarif")
        self.assertTrue(adopted["lint-js"]["description"].endswith("on this repository."))
        self.assertEqual(adopted["typecheck-js"]["command"], "npx --no-install tsrs --noEmit")
        self.assertNotIn(".factonio/oxlintrc.json", planned)
        self.assertIn(".factonio/oxlint-complexity.json", planned)
        self.assertIn(".factonio/crap_check.py", planned)
        bun_test = {"name": "bun-test", "configured": True, "installed": True}
        for caps, setup, cmd in (({}, ("bun install --frozen-lockfile",), bun), ({"test_runners": [bun_test]}, (), bun),
                                 ({}, ("uv sync", "bun install"), bun), ({}, ("npm ci",), vitest),
                                 ({}, ("pnpm install",), vitest), ({"test_runners": [dict(bun_test, configured=False)]},
                                                                   ("yarn install", "bun install"), vitest)):
            with self.subTest(caps=caps, setup=setup):
                self.assertEqual(js(caps, setup)[0]["tests-js"]["command"], cmd)

    def test_js_hooks_use_detected_test_command(self) -> None:
        caps = {"property_frameworks": [{"name": "fast-check", "configured": True, "installed": True}]}
        for tests, cmd, ready in ((["cargo test", "pnpm test"], "pnpm test", True), (["yarn test"], "yarn test", True),
                                  (["bun test", "npm test"], "bun test", True), (["npm test"], "npm test", True),
                                  (["make test"], "npm test", False), ([], "npm test", False)):
            with self.subTest(tests=tests):
                prop = hp._js_hooks({"capabilities": caps, "commands": {"test": tests}}, set(), _STARTER_TEXTS)[0][-1]
                self.assertEqual(prop["command"], cmd)
                self.assertEqual(prop["description"].endswith("on this repository."), ready)
        self.assertEqual(hp._js_hooks({}, set(), _STARTER_TEXTS)[0][-1]["command"], "npm test")

    def test_stack_profile_manifests(self) -> None:
        for name, profile in (("Pipfile", "python"), ("pnpm-workspace.yaml", "js_ts"), ("go.work", "go")):
            with self.subTest(name=name):
                self.assertEqual(hp.detect_stack_profiles([], {name}), [profile])
        vet = hp.detect_capabilities({"go.work"}, manifests={}, stack_profiles=["go"], which=_which_none)
        self.assertEqual([e["paths"] for e in vet["typecheckers"]], [["go.work"]])


_WARM: dict[str, Any] = {"setup_steps_count": 2, "dep_cache_plan": "disabled", "dep_cache_default_plan": 1,
                         "uv_steps": 1, "uv_steps_unpinned": 1, "go_module": True, "cargo_manifest": True,
                         "cargo_wrapper": False, "cow_clone": "supported"}


class TestHarnessProfilesAdvisoryHardening(unittest.TestCase):
    """`storage_advisories` / `memory_backed_mount` boundaries (behavior lives in `test_storage_diagnostics.py`). Named
    to sort before the slow CI-parser class, so `mutation-core`'s fail-fast runs kill these mutants early."""

    def test_each_fact_flips_exactly_its_own_code(self) -> None:
        self.assertEqual(hp.storage_advisories({}), [])
        self.assertEqual(hp.storage_advisories(None), [])
        self.assertEqual(hp.storage_advisories({"checkout_fs_matches_cache": False}), ["cross_fs_checkout_cache"])
        self.assertEqual(hp.storage_advisories({"checkout_fs_matches_cache": None}), [])
        self.assertEqual(hp.storage_advisories({"work_root_fs_matches_cache": False}), ["work_root_fallback"])
        self.assertEqual(hp.storage_advisories({"work_root_fs_matches_cache": None, "work_root_unusable": True}),
                         ["work_root_fallback"])
        self.assertEqual(hp.storage_advisories({"work_root_fs_matches_cache": True, "work_root_unusable": False}), [])
        for verdict, codes in (("unsupported", ["cow_unavailable"]), ("cross_device", ["cow_unavailable"]),
                               ("supported", []), ("unknown", [])):
            self.assertEqual(hp.storage_advisories({"cow_clone": verdict}), codes, verdict)

    def test_large_npm_needs_size_and_an_npm_install(self) -> None:
        for facts, codes in (
            ({"js_lockfile_packages": 1000, "npm_install": True}, ["large_npm_repo_consider_pnpm_or_bun"]),
            ({"js_lockfile_packages": 999, "npm_install": True}, []),
            ({"js_lockfile_packages": 5000, "npm_install": False}, []),
            ({"js_lockfile_packages": True, "npm_install": True}, []),
            ({"js_lockfile_packages": None, "js_lockfile_over_cap": True, "npm_install": True},
             ["large_npm_repo_consider_pnpm_or_bun"]),
            ({"js_lockfile_packages": 10, "js_lockfile_over_cap": False, "npm_install": True}, []),
            ({"js_lockfile_over_cap": True, "npm_install": 1}, []),
        ):
            self.assertEqual(hp.storage_advisories(facts), codes, facts)

    def test_playwright_needs_use_and_no_opt_in(self) -> None:
        self.assertEqual(hp.storage_advisories({"playwright": True}), ["playwright_browsers_cache_opt_in"])
        self.assertEqual(hp.storage_advisories({"playwright": True, "playwright_cache_configured": True}), [])
        self.assertEqual(hp.storage_advisories({"playwright": 1}), [])
        self.assertEqual(hp.storage_advisories({"playwright_cache_configured": False}), [])

    def test_codes_keep_their_canonical_order_and_static_is_a_filter(self) -> None:
        every = {"checkout_fs_matches_cache": False, "work_root_fs_matches_cache": False, "cow_clone": "unsupported",
                 "js_lockfile_packages": 2000, "npm_install": True, "playwright": True}
        self.assertEqual(hp.storage_advisories(every), list(hp.STORAGE_ADVISORY_CODES[:5]))
        self.assertEqual(hp.static_storage_advisories(every),
                         ["large_npm_repo_consider_pnpm_or_bun", "playwright_browsers_cache_opt_in"])
        self.assertEqual(hp.static_storage_advisories({"checkout_fs_matches_cache": False}), [])
        self.assertEqual(hp.STORAGE_ADVISORY_CODES[5:], (
            "setup_without_cache_env", "dep_cache_opt_in", "dep_cache_unmatched", "uv_cache_opt_in",
            "uv_link_mode_clone", "go_cache_opt_in", "cargo_target_dir_opt_in", "sccache_not_wired"))
        self.assertEqual(set(hp.STORAGE_ADVISORY_TEXT), set(hp.STORAGE_ADVISORY_CODES))
        self.assertTrue(all(t and "\n" not in t for t in hp.STORAGE_ADVISORY_TEXT.values()))
        warm = {**every, **_WARM, "cow_clone": "supported", "effective_cache_env_keys": []}
        expected = [c for c in hp.STORAGE_ADVISORY_CODES
                    if c not in ("cow_unavailable", "dep_cache_unmatched", "sccache_not_wired")]
        self.assertEqual(hp.storage_advisories(warm), expected)
        self.assertEqual(hp.static_storage_advisories(warm), hp.static_storage_advisories(every))
        wired = {**_WARM, "effective_cache_env_keys": ["SCCACHE_DIR"], "dep_cache_plan": "unmatched"}
        self.assertEqual(hp.storage_advisories(wired), [
            "dep_cache_unmatched", "uv_cache_opt_in", "uv_link_mode_clone", "go_cache_opt_in",
            "cargo_target_dir_opt_in", "sccache_not_wired"])

    def test_each_warm_cache_trigger_and_its_negatives(self) -> None:
        def adv(**kw: Any) -> list[str]:
            return hp.storage_advisories(kw)

        full = ["CARGO_TARGET_DIR", "GOCACHE", "GOMODCACHE", "SCCACHE_DIR", "UV_CACHE_DIR"]
        self.assertEqual(adv(setup_steps_count=1, effective_cache_env_keys=[]), ["setup_without_cache_env"])
        self.assertEqual(adv(setup_steps_count=0, effective_cache_env_keys=[]), [])
        self.assertEqual(adv(setup_steps_count=1, effective_cache_env_keys=["X"]), [])
        self.assertEqual(adv(setup_steps_count=1, effective_cache_env_keys=None), [])
        self.assertEqual(adv(setup_steps_count=1), [])
        self.assertEqual(adv(setup_steps_count=True, effective_cache_env_keys=[]), [])
        self.assertEqual(adv(setup_steps_count=1, effective_cache_env_keys=[1]), [])
        self.assertEqual(adv(setup_steps_count=1, effective_cache_env_keys=("A",)), [])
        for cow, codes in (("supported", ["dep_cache_opt_in"]), ("unknown", ["dep_cache_opt_in"]),
                           ("unsupported", ["cow_unavailable"]), ("cross_device", ["cow_unavailable"]), (None, [])):
            self.assertEqual(adv(dep_cache_plan="disabled", dep_cache_default_plan=1, cow_clone=cow), codes, cow)
        self.assertEqual(adv(dep_cache_plan="disabled", dep_cache_default_plan=0, cow_clone="supported"), [])
        self.assertEqual(adv(dep_cache_plan="disabled", dep_cache_default_plan=True, cow_clone="supported"), [])
        self.assertEqual(adv(dep_cache_plan="planned", dep_cache_default_plan=1, cow_clone="unknown"), [])
        self.assertEqual(adv(dep_cache_plan="unmatched"), ["dep_cache_unmatched"])
        self.assertEqual(adv(dep_cache_plan=None, dep_cache_default_plan=1, cow_clone="unknown"), [])
        self.assertEqual(adv(uv_steps=1, effective_cache_env_keys=["A"]), ["uv_cache_opt_in"])
        self.assertEqual(adv(uv_steps=1, effective_cache_env_keys=["UV_CACHE_DIR"]), [])
        self.assertEqual(adv(uv_steps=0, effective_cache_env_keys=["A"]), [])
        self.assertEqual(adv(uv_steps=1), [])
        self.assertEqual(adv(uv_steps_unpinned=1, cow_clone="supported"), ["uv_link_mode_clone"])
        self.assertEqual(adv(uv_steps_unpinned=0, cow_clone="supported"), [])
        self.assertEqual(adv(uv_steps_unpinned=1, cow_clone="unknown"), [])
        for keys, codes in ((["GOCACHE"], ["go_cache_opt_in"]), (["GOMODCACHE"], ["go_cache_opt_in"]),
                            (["GOCACHE", "GOMODCACHE"], []), (None, [])):
            self.assertEqual(adv(go_module=True, effective_cache_env_keys=keys), codes, keys)
        self.assertEqual(adv(go_module=1, effective_cache_env_keys=[]), [])
        self.assertEqual(adv(cargo_manifest=True, effective_cache_env_keys=["A"]), ["cargo_target_dir_opt_in"])
        self.assertEqual(adv(cargo_manifest=True, effective_cache_env_keys=None), [])
        self.assertEqual(adv(cargo_manifest=1, effective_cache_env_keys=["A"]), [])
        for wrapper, codes in ((False, ["sccache_not_wired"]), (True, []), (None, []), (0, [])):
            self.assertEqual(adv(cargo_manifest=True, effective_cache_env_keys=full, cargo_wrapper=wrapper), codes)
        self.assertEqual(adv(cargo_manifest=False, effective_cache_env_keys=full, cargo_wrapper=False), [])
        self.assertEqual(adv(cargo_manifest=True, effective_cache_env_keys=full[:3], cargo_wrapper=False), [])

    def test_warm_cache_fact_helpers(self) -> None:
        steps = [{"cwd": ".", "argv": ["uv", "sync", "--frozen"]},
                 {"cwd": ".", "argv": ["uv", "pip", "install", "-r", "r.txt", "--link-mode=clone"]},
                 {"cwd": ".", "argv": ["uv", "sync", "--link-mode", "copy"]}, {"cwd": ".", "argv": ["uv", "run", "x"]},
                 {"cwd": ".", "argv": ["uv"]}, {"cwd": ".", "argv": ["pip", "sync"]}, {"argv": "uv sync"}, "uv"]
        self.assertEqual(hp.uv_install_steps(steps), (3, 1))
        self.assertEqual(hp.uv_install_steps([{"argv": ["uv", "sync", "--link-modes"]}]), (1, 1))
        self.assertEqual(hp.uv_install_steps([]), (0, 0))
        self.assertTrue(hp.sets_rustc_wrapper(["cargo build", "env RUSTC_WRAPPER=sccache cargo test"]))
        self.assertTrue(hp.sets_rustc_wrapper(["RUSTC_WORKSPACE_WRAPPER=sccache cargo test"]))
        self.assertFalse(hp.sets_rustc_wrapper(["cargo build", "echo RUSTC_WRAPPER", "sccache cargo"]))
        self.assertFalse(hp.sets_rustc_wrapper([]))
        for config, wired in (({"build": {"rustc-wrapper": "sccache"}}, True),
                              ({"build": {"rustc-workspace-wrapper": "sccache"}}, True),
                              ({"build": {"rustc-wrapper": ""}}, False), ({"build": {"rustc-wrapper": 1}}, False),
                              ({"build": {"jobs": 4}}, False), ({"build": "x"}, False),
                              ({"env": {"RUSTC_WRAPPER": "sccache"}}, False), (None, False), ([], False)):
            self.assertIs(hp.cargo_config_sets_wrapper(config), wired, config)
        self.assertEqual(hp.cargo_target_dir_mode({"CARGO_TARGET_DIR": "x"}, ["CARGO_TARGET_DIR"]), "slotted")
        self.assertEqual(hp.cargo_target_dir_mode({"CARGO_TARGET_DIR": "x"}, []), "shared")
        self.assertEqual(hp.cargo_target_dir_mode({"SCCACHE_DIR": "x"}, ["SCCACHE_DIR"]), "unset")
        self.assertEqual(hp.dep_cache_plan_state(False, [object()]), "disabled")
        self.assertEqual(hp.dep_cache_plan_state(True, [object()]), "planned")
        self.assertEqual(hp.dep_cache_plan_state(True, []), "unmatched")
        self.assertEqual(hp.dep_cache_plan_state(True, object()), "unmatched")

    def test_npm_playwright_and_lockfile_detectors(self) -> None:
        self.assertTrue(hp.runs_npm_install(["npm ci"]))
        self.assertTrue(hp.runs_npm_install(["cd web && npm install --no-audit"]))
        self.assertFalse(hp.runs_npm_install(["pnpm install", "npm run build", "npm cit"]))
        self.assertTrue(hp.uses_playwright({"dependencies": {"playwright": "1"}}, []))
        self.assertTrue(hp.uses_playwright({}, ["npx playwright install chromium"]))
        self.assertFalse(hp.uses_playwright({"devDependencies": {"playwright-core": "1"}}, ["playwright test"]))
        self.assertEqual(hp.lockfile_package_count({"packages": {"": {}, "node_modules/a": {}}}), 2)
        self.assertIsNone(hp.lockfile_package_count({"packages": []}))
        self.assertIsNone(hp.lockfile_package_count([]))

    def test_mountinfo_boundaries(self) -> None:
        five = "1 2 3 4 /tmp - tmpfs t rw\n"
        self.assertIs(hp.memory_backed_mount(five, "/tmp/a"), True)
        self.assertIsNone(hp.memory_backed_mount("1 2 3 /tmp - tmpfs t rw\n", "/tmp"))
        self.assertIsNone(hp.memory_backed_mount("1 2 3 4 /tmp tmpfs t rw\n", "/tmp"))
        self.assertIsNone(hp.memory_backed_mount("1 2 3 4 /tmp - \n", "/tmp"))
        root = "1 0 0:1 / / rw - btrfs d rw\n"
        self.assertIs(hp.memory_backed_mount(root + five, "/tmp"), True)
        self.assertIs(hp.memory_backed_mount(five + root, "/tmp"), True)  # longer wins regardless of order
        self.assertIs(hp.memory_backed_mount(root + five, "/tmpx"), False)
        self.assertIs(hp.memory_backed_mount(five + "9 1 0:9 / /tmp rw - ext4 d rw\n", "/tmp"), False)
        self.assertIs(hp.memory_backed_mount("1 0 0:1 / / rw - ramfs d rw\n", "/x"), True)
        self.assertIsNone(hp.memory_backed_mount(five, "/var"))


_TOP4 = ("python", "js_ts", "go", "rust")


class TestHarnessProfilesToolkitHardening(unittest.TestCase):
    """`toolkit_metadata`, the Top-4 capability specs, the flat starter-name rule, fail-closed starter planning and
    gated starter reports."""

    def test_capabilities_top4_linters_test_runners_and_probes(self) -> None:
        manifests = {"package_json": {"scripts": {"test": "bun test --coverage"}, "devDependencies": {"tsrs": "7"}},
                     "pyproject": {"tool": {"ruff": {}, "pytest": {}, "coverage": {}}}, "golangci": "gocyclo:\n"}
        files = {"deny.toml", ".golangci.json", "vitest.config.mts"}
        out = hp.detect_capabilities(files, manifests=manifests, stack_profiles=["python", "js_ts", "go", "rust"],
                                     which=_which_none)
        names = {c: [(e["name"], e["configured"]) for e in v] for c, v in out.items()
                 if c in ("linters", "test_runners") or any(e["name"] in ("tsrs", "cargo-deny", "gocyclo") for e in v)}
        self.assertEqual(names, {
            "typecheckers": [("tsrs", True)],
            "architecture_linters": [("cargo-deny", True)], "code_health_tools": [("gocyclo", True)],
            "linters": [("golangci-lint", True), ("ruff", True)],
            "test_runners": [("bun-test", True), ("coverage-py", True), ("pytest", True), ("vitest", True)],
        })
        for package_json in ({"scripts": {"test": "vitest"}}, {"scripts": {}}, {}, None):
            with self.subTest(package_json=package_json):
                none = hp.detect_capabilities(set(), manifests={"package_json": package_json}, stack_profiles=["js_ts"],
                                              which=_which_none)
                self.assertEqual(none["test_runners"], [])

    def test_toolkit_metadata_lists_adopted_and_recommended_tools_per_top4_stack(self) -> None:
        def cap(name: str, stack: str, configured: bool = True) -> dict[str, Any]:
            return {"name": name, "stack": stack, "configured": configured, "installed": False}

        caps = {"typecheckers": [cap("tsc", "js_ts"), cap("go-vet", "go", False)],
                "linters": [cap("oxlint", "js_ts"), cap("ruff", "python")], "code_health_tools": [cap("jscpd", "any")],
                "mutation_tools": [cap("pitest", "jvm")]}
        js = sorted({e.tool for e in hp.STACK_PACK_REGISTRY.get("js_ts").toolkit} - {"oxlint"})
        go = sorted({e.tool for e in hp.STACK_PACK_REGISTRY.get("go").toolkit})
        profile = {"stack": ["go", "node", "jvm"], "stack_profiles": ["js_ts", "go", "jvm"], "capabilities": caps}
        meta = hp.toolkit_metadata(profile)
        self.assertEqual(meta, {"go": {"recommended": go}, "js_ts": {"adopted": ["oxlint", "tsc"], "recommended": js}})
        self.assertEqual(list(meta), ["go", "js_ts"])
        self.assertIn("tsrs", meta["js_ts"]["recommended"])
        everything = {"linters": [cap(e.tool, "rust") for e in hp.STACK_PACK_REGISTRY.get("rust").toolkit]}
        self.assertEqual(hp.toolkit_metadata({"stack": ["rust"], "stack_profiles": ["rust"], "capabilities": everything}),
                         {"rust": {"adopted": sorted({e.tool for e in hp.STACK_PACK_REGISTRY.get("rust").toolkit})}})
        # Every matched stack is emitted, even one only a manifest (no `stack` token) matched.
        for stack in ([], ["make"], None):
            with self.subTest(stack=stack):
                self.assertEqual(hp.toolkit_metadata({**profile, "stack": stack}), meta)
        self.assertEqual(hp.toolkit_metadata({"stack": ["jvm"], "stack_profiles": ["jvm", "generic"]}), {})
        self.assertEqual(hp.toolkit_metadata({}), {})

    def test_tracing_sdks_detection_per_top4_stack(self) -> None:
        def sdks(manifests: dict[str, Any], stacks: tuple[str, ...] = _TOP4) -> list[str]:
            out = hp.detect_capabilities(set(), manifests=manifests, stack_profiles=list(stacks), which=_which_none)
            self.assertTrue(all(e["configured"] and not e["installed"] and e["command"] is None
                                for e in out["tracing_sdks"]))
            return [e["name"] for e in out["tracing_sdks"]]

        go_mod = "module m\nrequire (\n\tgo.opentelemetry.io/otel/sdk v1.2.0\n)\n"
        cases: dict[str, tuple[dict[str, Any], list[str]]] = {
            "pyproject": ({"pyproject": {"project": {"dependencies": ["opentelemetry-sdk>=1.2"]}}},
                          ["opentelemetry-python"]),
            "poetry": ({"pyproject": {"tool": {"poetry": {"dependencies": {"opentelemetry-distro": "*"}}}}},
                       ["opentelemetry-python"]),
            "requirements": ({"requirements": "flask\nopentelemetry-api==1.0\n"}, ["opentelemetry-python"]),
            "python exporter only": ({"requirements": "opentelemetry-exporter-otlp\n"}, []),
            "python pep503 spelling": ({"requirements": "OpenTelemetry_._SDK==1\n"}, ["opentelemetry-python"]),
            "npm keeps its own identity": ({"package_json": {"dependencies": {"@opentelemetry/sdk_node": "1"}}}, []),
            "cargo package rename": ({"cargo_toml": {"dependencies": {"o": {"package": "opentelemetry"}}}},
                                     ["opentelemetry-rust"]),
            "cargo sdk key renaming another crate": ({"cargo_toml": {"dependencies": {
                "opentelemetry": {"package": "serde"}}}}, []),
            "package.json dev": ({"package_json": {"devDependencies": {"@opentelemetry/sdk-trace-web": "1"}}},
                                 ["opentelemetry-js"]),
            "package.json peer": ({"package_json": {"peerDependencies": {"@opentelemetry/api": "1"}}}, []),
            "go direct block": ({"go_mod": go_mod}, ["opentelemetry-go"]),
            "go direct line": ({"go_mod": "require go.opentelemetry.io/otel v1.2.0 // pinned\n"}, ["opentelemetry-go"]),
            "go indirect": ({"go_mod": "require go.opentelemetry.io/otel v1.2.0 // indirect\n"}, []),
            "go sibling module": ({"go_mod": "require go.opentelemetry.io/otelx v1.0.0\n"}, []),
            "go contrib": ({"go_mod": "require go.opentelemetry.io/contrib/otel v1.0.0\n"}, []),
            "go comment only": ({"go_mod": "module m\n// go.opentelemetry.io/otel v1.2.0\nrequire (\n"
                                           "\t// go.opentelemetry.io/otel v1.2.0\n)\n"}, []),
            "go quoted direct": ({"go_mod": 'require "go.opentelemetry.io/otel" v1.30.0\n'}, ["opentelemetry-go"]),
            "go quoted indirect": ({"go_mod": 'require (\n\t"go.opentelemetry.io/otel" v1.30.0 // indirect\n)\n'},
                                   []),
            "cargo deps": ({"cargo_toml": {"dependencies": {"opentelemetry": "0.2"}}}, ["opentelemetry-rust"]),
            "cargo dev": ({"cargo_toml": {"dev-dependencies": {"opentelemetry-sdk": "0.2"}}}, ["opentelemetry-rust"]),
            "cargo workspace": ({"cargo_toml": {"workspace": {"dependencies": {"tracing-opentelemetry": "0.2"}}}},
                                ["opentelemetry-rust"]),
            "cargo tracing alone": ({"cargo_toml": {"dependencies": {"tracing": "0.1"}}}, []),
            "cargo build deps": ({"cargo_toml": {"build-dependencies": {"opentelemetry": "0.2"}}}, []),
            "cargo crate named like a python sdk": ({"cargo_toml": {"dependencies": {"opentelemetry-api": "0"}}}, []),
            "composer named like a js sdk": ({"composer_json": {"require": {"@opentelemetry/api": "1"}}}, []),
            "go module named opentelemetry": ({"go_mod": "require example.com/opentelemetry v1.0.0\n"}, []),
            "everything": ({"requirements": "opentelemetry-api\n", "go_mod": go_mod,
                            "package_json": {"dependencies": {"@opentelemetry/api": "1"}},
                            "cargo_toml": {"dependencies": {"opentelemetry_sdk": "0.2"}}},
                           ["opentelemetry-go", "opentelemetry-js", "opentelemetry-python", "opentelemetry-rust"]),
        }
        for label, (manifests, want) in cases.items():
            with self.subTest(label):
                self.assertEqual(sdks(manifests), want)
        self.assertEqual(sdks(cases["everything"][0], ("go", "jvm")), ["opentelemetry-go"])

    def test_go_direct_requires(self) -> None:
        text = ("module m\nrequire a.io/x v1 // indirect\nrequire \"b.io/y\" v2\nrequire(\n\tc.io/z v3\n"
                "\td.io/w v4 //indirect\n\te.io/v v5 // indirectly pinned\n\tbad\n)\nrequire f.io/u v6 x\n"
                "require ( // grouped\n\tg.io/t v7\n)\ng.io/s v8\n")
        self.assertEqual(hp.go_direct_requires(text), ["b.io/y", "c.io/z", "e.io/v", "g.io/t"])
        self.assertEqual(hp.go_direct_requires("require (\n\ta.io/x v1\n"), ["a.io/x"])
        self.assertEqual(hp.go_direct_requires(None), [])
        self.assertEqual(hp.cargo_dependency_names({"dependencies": ["x"], "dev-dependencies": {"a-b": "1"}}), {"a_b"})
        self.assertEqual(hp.cargo_dependency_names({
            "dependencies": {"o": {"package": "o-t"}, "p": {"package": " "}, "q": {"package": 1}, "r": "1"},
            "target": {"x": {"dev-dependencies": {"s": {"package": "u"}}, "build-dependencies": {"v": "1"}}, "y": 1},
        }), {"o_t", "p", "q", "r", "u"})
        self.assertEqual(hp.cargo_dependency_names({"target": ["x"]}), set())

    def test_toolkit_metadata_never_adopts_tracing_sdks(self) -> None:
        caps = {"tracing_sdks": [{"name": "opentelemetry-python", "stack": "python", "configured": True}],
                "linters": [{"name": "ruff", "stack": "python", "configured": True}]}
        meta = hp.toolkit_metadata({"stack_profiles": ["python"], "capabilities": caps})
        self.assertEqual(meta["python"]["adopted"], ["ruff"])
        self.assertNotIn("opentelemetry-python", meta["python"]["recommended"])
        self.assertEqual(hp.NON_TOOLKIT_CAPABILITY_CATEGORIES, {"tracing_sdks"})

    def test_manifest_stack_adds_one_token_per_matched_pack_the_stack_does_not_select(self) -> None:
        self.assertEqual(hp.manifest_stack([], ["js_ts"]), ["node"])
        self.assertEqual(hp.manifest_stack(["make"], ["python", "generic"]), ["make", "python"])
        self.assertEqual(hp.manifest_stack(["go"], ["js_ts", "go", "js_ts", "rust"]), ["go", "node", "rust"])
        self.assertEqual(hp.manifest_stack(["node", "go"], ["js_ts", "go"]), ["node", "go"])
        self.assertEqual(hp.manifest_stack([], ["generic"]), [])
        self.assertEqual(hp.manifest_stack(["jvm"], []), ["jvm"])

    def test_toolkit_metadata_of_every_top4_stack_validates_as_a_v4_toolkit(self) -> None:
        from factonio.harness.schema import validate_toolkit

        tokens = {"python": "python", "js_ts": "node", "go": "go", "rust": "rust"}
        profile = {"stack": list(tokens.values()), "stack_profiles": list(_TOP4), "capabilities": {}}
        meta = hp.toolkit_metadata(profile)
        self.assertEqual(sorted(meta), sorted(_TOP4))
        self.assertEqual(validate_toolkit(meta, _TOP4), meta)


    def test_stack_starters_cover_the_top4_stacks_with_valid_flat_names(self) -> None:
        self.assertEqual(hp.STACK_STARTERS, {"python": hp.PYTHON_STARTERS, "js_ts": hp.JS_STARTERS,
                                             "go": hp.GO_STARTERS, "rust": hp.RUST_STARTERS})
        for names in hp.STACK_STARTERS.values():
            for name in names:
                self.assertEqual(hp.validate_starter_name(name), name)

    def test_starter_names_are_flat_and_never_a_reserved_harness_file(self) -> None:
        for name in ("crap_check.py", "oxlintrc.json", "golangci.yml", "a", "0.x-y_z"):
            self.assertEqual(hp.validate_starter_name(name), name)
        bad: list[Any] = ["", ".hidden", "-x", "a/b", "../x", "A.json", "x y", "x\x00", None, 1, *hp.RESERVED_STARTER_NAMES]
        for name in bad:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "starter template name"):
                hp.validate_starter_name(name)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "starter template name"):
                hp.scaffold_hooks_for_profile({"stack_profiles": ["go"]}, starter_texts={name: "x"})
        self.assertEqual(hp.RESERVED_STARTER_NAMES, {"harness.json", "verify.md", "architecture_check.py",
                                                     "architecture_baseline.json", "mutation_manifest.json"})

    def test_plan_starter_plans_a_flat_factonio_file_and_fails_closed_when_missing(self) -> None:
        planned: dict[str, str] = {}
        self.assertEqual(hp._plan_starter(planned, {"a.yml": "x: 1\n"}, "a.yml"), ".factonio/a.yml")
        self.assertEqual(planned, {".factonio/a.yml": "x: 1\n"})
        with self.assertRaisesRegex(ValueError, r"^src/factonio/harness/templates/b\.yml is required"):
            hp._plan_starter(planned, {"a.yml": "x"}, "b.yml")
        with self.assertRaisesRegex(ValueError, "starter template name"):
            hp._plan_starter(planned, {"verify.md": "x"}, "verify.md")
        self.assertEqual(planned, {".factonio/a.yml": "x: 1\n"})

    def test_starter_report_is_declared_only_for_a_registered_parser_and_fails_loudly(self) -> None:
        from factonio.foundation.registries import REPORT_PARSER_REGISTRY

        self.assertTrue(REPORT_PARSER_REGISTRY.has("sarif"))
        self.assertEqual(hp._starter_report("sarif", "build/factonio/ruff.sarif", "static_check"),
                         {"parser": "sarif", "path": "build/factonio/ruff.sarif"})
        self.assertIsNone(hp._starter_report("not-registered", "build/factonio/x.info", "custom"))
        for path, kind in (("build/factonio/ruff.txt", "static_check"), (".factonio/x.sarif", "static_check"),
                           ("build/factonio/ruff.sarif", "mutation")):
            with self.subTest(path=path, kind=kind), self.assertRaises(ValueError):
                hp._starter_report("sarif", path, kind)

    def test_python_starter_hooks_adopt_configured_tools(self) -> None:
        crap = {"crap_check.py": "C"}
        with self.assertRaisesRegex(ValueError, r"^src/factonio/harness/templates/crap_check\.py is required"):
            hp._python_hooks({}, {hp.ARCHITECTURE_TEST}, {}, None)

        def entry(name: str, installed: bool = True) -> dict[str, Any]:
            return {"name": name, "configured": True, "installed": installed}
        ready = {"capabilities": {"linters": [entry("ruff")], "typecheckers": [entry("mypy", False)],
                                  "test_runners": [entry("pytest")],
                                  "code_health_tools": [entry("python-code-health")]}}
        planned: dict[str, str] = {}
        lint, typecheck, tests, health = hp._python_starter_hooks(ready, planned, {})
        self.assertEqual(planned, {})
        self.assertEqual([h["description"].endswith("on this repository.") for h in (lint, typecheck, tests, health)],
                         [True, False, True, True])
        self.assertEqual(typecheck["command"], "uvx mypy")
        self.assertEqual(health["command"], "mkdir -p build/factonio && python3 tools/code_health_check.py --no-dry "
                         "--json > build/factonio/code-health-python.json")
        self.assertEqual((health["max_crap"], health["changed_only"], tests["exclusive"]), (10, True, True))
        self.assertNotIn("max_clone_percent", health)
        self.assertEqual([h.get("report", {}).get("parser") for h in (lint, typecheck, tests, health)],
                         ["sarif", None, "coverage_py", "code_health"])
        starter = hp._python_starter_hooks({}, planned, crap)
        self.assertEqual(planned, {".factonio/crap_check.py": "C"})
        self.assertEqual(starter[1]["command"], "uvx mypy .")
        self.assertIn("python3 .factonio/crap_check.py --complexity", starter[3]["command"])
        self.assertFalse(any(h["description"].endswith("on this repository.") for h in starter))
        with mock.patch.object(hp.REPORT_PARSER_REGISTRY, "has", return_value=False):
            unregistered = hp._python_starter_hooks({}, {}, crap)
        self.assertEqual([h for h in unregistered if "report" in h], [])
        self.assertEqual([h["command"] for h in unregistered], [h["command"] for h in starter])
