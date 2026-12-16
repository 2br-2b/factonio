"""Stack Pack conformance suite: the shared `tests/contracts/stack_pack_contract.py` contract run against every
checked-in ``adapters/stacks/*.yaml`` pack, plus the explicit loader, its strict stdlib grammar, the
`STACK_PACK_REGISTRY` and the zero-I/O registry-derived `harness_profiles` surface."""

from __future__ import annotations

import ast
import dataclasses
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT
from tests.contracts.stack_pack_contract import PACK_DIR, StackPackContract, yaml_loaders

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import profiles as hp  # noqa: E402
from factonio.adapters import stacks  # noqa: E402
from factonio.foundation.ports import StackDepTree, StackHookDefault, StackPack, StackToolkitEntry  # noqa: E402
from factonio.adapters import reports as _reports  # noqa: E402,F401  (registers the Report Parsers)
from factonio.foundation.registries import REPORT_PARSER_REGISTRY, STACK_PACK_REGISTRY, Registry  # noqa: E402
from factonio.foundation.vocabulary import RESERVED_HOOK_KINDS  # noqa: E402
from factonio.harness.flags import FEATURE_FLAG_SDKS, FeatureFlagSdk  # noqa: E402
from factonio.harness.formal_starter import FORMAL_STARTER_STACKS  # noqa: E402
from factonio.harness.o11y_starter import O11Y_STARTER_STACKS  # noqa: E402

BUILTIN_IDS = ("python", "js_ts", "go", "rust", "jvm", "dotnet", "ruby", "php", "elixir", "cpp", "generic")
TOP4 = ("python", "js_ts", "go", "rust")
TOOLKIT_ENTRY: dict[str, Any] = {"tool": "ruff", "kind": "static_check", "hook": "lint-x"}
BAD_TOOLKIT_ENTRIES: list[Any] = [
    None, "ruff", {"tool": "ruff", "kind": "static_check"}, TOOLKIT_ENTRY | {"extra": 1},
    *(TOOLKIT_ENTRY | {"tool": t} for t in ("", "Ruff", "-ruff", ".ruff", "x" * 65, "ru ff", "ruff/x", "ruﬀ", 1, None)),
    *(TOOLKIT_ENTRY | {"kind": k} for k in ("lint", "invariant", "", None)),  # both Phase 2 kinds are delivered
    *(TOOLKIT_ENTRY | {"hook": h} for h in ("", "Lint", "1lint", "lint_x", "x" * 65, 1, False)),
]
# Toolkit table of the WS-3 spec: (tool, kind, hook); `None` = metadata only until its stack starter lands.
CANONICAL_TOOLKITS: dict[str, tuple[tuple[str, str, Optional[str]], ...]] = {
    "python": (("ruff", "static_check", "lint-python"), ("mypy", "static_check", "typecheck-python"),
               ("pytest", "custom", "tests-python"), ("coverage-py", "custom", None),
               ("ruff", "code_health", "code-health-python"),
               ("python-ast-invariants", "architecture", "architecture"), ("import-linter", "architecture", None),
               ("hypothesis", "property_test", "property-tests"), ("mutmut", "mutation", "mutation")),
    "js_ts": (("oxlint", "static_check", "lint-js"), ("tsrs", "static_check", "typecheck-js"),
              ("vitest", "custom", "tests-js"), ("bun-test", "custom", None), ("oxlint", "code_health", "code-health-js"),
              ("dependency-cruiser", "architecture", "architecture-js"),
              ("fast-check", "property_test", "property-tests-js"), ("stryker", "mutation", "mutation")),
    "go": (("golangci-lint", "static_check", "lint-go"), ("go-vet", "static_check", "go-vet"),
           ("depguard", "architecture", "architecture-go"), ("gocyclo", "code_health", "code-health-go"),
           ("gotestsum", "custom", "tests-go"),
           ("gcov2lcov", "custom", None), ("go-fuzz", "property_test", "property-tests-go"),
           ("gremlins", "mutation", "mutation")),
    "rust": (("cargo-clippy", "static_check", "lint-rust"), ("clippy-sarif", "static_check", None),
             ("cargo-clippy", "code_health", "code-health-rust"), ("cargo-llvm-cov", "custom", "tests-rust"),
             ("cargo-deny", "architecture", "deps-rust"), ("rust-workspace", "architecture", "architecture-rust"),
             ("proptest", "property_test", "property-tests-rust"), ("cargo-mutants", "mutation", "mutation")),
}
# Adopt-first architecture linters: stack and each piece of Repository evidence (files, manifests) configuring it.
_COMPOSER = "composer_json"
ARCH_LINTER_EVIDENCE: dict[str, tuple[str, list[tuple[set[str], dict[str, Any]]]]] = {
    "go-arch-lint": ("go", [({".go-arch-lint.yml"}, {}), ({".go-arch-lint.yaml"}, {})]),
    "cargo-modules": ("rust", []),  # no config file: PATH-only, never adopted
    "archunit": ("jvm", [(set(), {"pom_xml": "<artifactId>archunit-junit5</artifactId>"})]),
    "konsist": ("jvm", [(set(), {"gradle_build": 'testImplementation("com.lemonappdev:konsist:0.17.3")'})]),
    "netarchtest": ("dotnet", [(set(), {"dotnet_proj": '<PackageReference Include="NetArchTest.Rules" />'})]),
    "archunitnet": ("dotnet", [(set(), {"dotnet_proj": '<PackageReference Include="TngTech.ArchUnitNET.xUnit" />'})]),
    "deptrac": ("php", [({"deptrac.yaml"}, {}), ({"deptrac.yml"}, {}), ({"depfile.yaml"}, {}),
                        *((set(), {_COMPOSER: {"require-dev": {pkg: "*"}}})
                          for pkg in ("qossmic/deptrac", "qossmic/deptrac-shim", "deptrac/deptrac"))]),
    "phpat": ("php", [(set(), {_COMPOSER: {"require-dev": {"phpat/phpat": "^0.11"}}})]),
    "packwerk": ("ruby", [({"packwerk.yml"}, {}), (set(), {"gemfile": 'gem "packwerk"'})]),
    "boundary": ("elixir", [(set(), {"mix_exs": "{:boundary, \"~> 0.10\", runtime: false}"})]),
}
# Scaffolded hooks no Stack Pack toolkit lists: the generic jscpd fallback.
GENERIC_HOOK_NAMES = frozenset({"code-health"})
# Stand-in text for every `STACK_STARTERS` template, as `prove.scaffold_hooks` passes the shipped ones.
STARTER_TEXTS = {n: f"# {n}\n" for names in hp.STACK_STARTERS.values() for n in names}


def _contract_case(pack_file: str) -> type[unittest.TestCase]:
    name = f"TestStackPackContract_{Path(pack_file).stem}"
    return type(name, (StackPackContract, unittest.TestCase), {"pack_file": pack_file, "__module__": __name__})


for _file in stacks.BUILTIN_STACK_PACK_FILES:
    _case = _contract_case(_file)
    globals()[_case.__name__] = _case


class TestBuiltinStackPackLoader(unittest.TestCase):
    def test_explicit_file_tuple_covers_exactly_the_checked_in_packs_in_registry_order(self) -> None:
        self.assertEqual(stacks.BUILTIN_STACK_PACK_FILES, tuple(f"{i}.yaml" for i in BUILTIN_IDS))
        self.assertEqual(sorted(p.name for p in PACK_DIR.iterdir() if p.suffix in (".yaml", ".yml")),
                         sorted(stacks.BUILTIN_STACK_PACK_FILES))
        self.assertEqual(STACK_PACK_REGISTRY.ids(), BUILTIN_IDS)
        self.assertEqual(len(set(STACK_PACK_REGISTRY.ids())), len(BUILTIN_IDS))

    def test_loader_never_globs_or_discovers_plugins(self) -> None:
        source = (PACK_DIR / "__init__.py").read_text(encoding="utf-8")
        for banned in ("glob(", "iterdir(", "listdir(", "scandir(", "entry_points", "pluggy", "import_module"):
            self.assertNotIn(banned, source)

    def test_registration_is_idempotent_and_conflicting_packs_raise(self) -> None:
        before = STACK_PACK_REGISTRY.items()
        stacks.register_builtin_stack_packs()
        self.assertEqual(STACK_PACK_REGISTRY.items(), before)
        changed = dataclasses.replace(STACK_PACK_REGISTRY.get("go"), label="Golang")
        with self.assertRaisesRegex(ValueError, "conflicting stack_pack adapter for id 'go'"):
            STACK_PACK_REGISTRY.register_once("go", changed)

    def test_every_installed_loader_and_the_stdlib_parser_load_the_same_packs(self) -> None:
        expected = stacks.load_builtin_stack_packs(stacks.parse_stack_pack_yaml)
        self.assertEqual(expected, tuple(p for _, p in STACK_PACK_REGISTRY.items()))
        for name, load in yaml_loaders().items():
            with self.subTest(loader=name):
                self.assertEqual(stacks.load_builtin_stack_packs(load), expected)

    def test_bare_python_s_imports_the_packs_with_the_stdlib_parser(self) -> None:
        code = ("import sys, types, importlib; pkg = types.ModuleType('_sp'); pkg.__path__ = [sys.argv[1]]; "
                "sys.modules['_sp'] = pkg; s = importlib.import_module('_sp.adapters.stacks'); "
                "packs = s.load_builtin_stack_packs(); print(s._yaml_loader() is s.parse_stack_pack_yaml, len(packs)); "
                "print(repr([(p.id, dict(p.cache_env), p.slotted_cache_env) for p in packs]))")
        proc = subprocess.run([sys.executable, "-S", "-I", "-c", code, str(PLUGIN_ROOT / "src" / "factonio")], capture_output=True,
                              text=True, timeout=60, check=False)
        flag, packs = proc.stdout.strip().split("\n")
        self.assertEqual((proc.returncode, flag), (0, "True 11"), proc.stderr)
        self.assertEqual(ast.literal_eval(packs), [(p.id, dict(p.cache_env), p.slotted_cache_env)
                                                   for _, p in STACK_PACK_REGISTRY.items()])

    def test_yaml_loader_falls_back_in_order_to_the_stdlib_parser(self) -> None:
        def ruamel_yaml() -> Any:
            mod = mock.Mock()
            mod.YAML.return_value.load = "ruamel-load"
            return mod

        ruamel = {"ruamel": mock.Mock(), "ruamel.yaml": ruamel_yaml()}
        pyyaml = {"yaml": mock.Mock(safe_load="pyyaml-load")}
        hermes = {"hermes_yaml": mock.Mock(safe_load="hermes-load")}
        missing = {"ruamel": None, "ruamel.yaml": None, "yaml": None, "hermes_yaml": None}
        cases = [
            (missing | ruamel | pyyaml | hermes, "ruamel-load"),
            (missing | pyyaml | hermes, "pyyaml-load"),
            (missing | hermes, "hermes-load"),
            (missing, stacks.parse_stack_pack_yaml),
        ]
        for modules, expected in cases:
            with self.subTest(expected=expected), mock.patch.dict(sys.modules, modules):
                self.assertEqual(stacks._yaml_loader(), expected)
        with mock.patch.dict(sys.modules, missing | ruamel):
            stacks._yaml_loader()
            sys.modules["ruamel.yaml"].YAML.assert_called_with(typ="safe", pure=True)

    def test_jvm_pack_regenerates_kotlin_and_keeps_its_default_hook_bindings(self) -> None:
        jvm = STACK_PACK_REGISTRY.get("jvm")
        self.assertEqual(jvm.regenerable_dirs, ("target", "build", ".gradle", ".kotlin"))
        self.assertEqual([(h.name, h.kind, h.category, h.capability, h.command) for h in jvm.default_hooks],
                         [("lint-jvm", "static_check", "code_health_tools", "checkstyle", "mvn -B checkstyle:check"),
                          ("property-tests-jvm", "property_test", "property_frameworks", "jqwik", "mvn -B test"),
                          ("tests-jvm", "custom", "test_runners", "maven-surefire", "mvn -B test")])

    def test_cache_defaults_and_slotted_cache_env_per_pack(self) -> None:
        packs = dict(STACK_PACK_REGISTRY.items())
        self.assertEqual({i: p.slotted_cache_env for i, p in packs.items() if p.slotted_cache_env},
                         {"js_ts": ("NPM_CONFIG_CACHE",), "python": ("MYPY_CACHE_DIR",)})
        self.assertEqual(dict(packs["js_ts"].cache_env), {
            "NPM_CONFIG_CACHE": "{cache_dir}/npm", "YARN_CACHE_FOLDER": "{cache_dir}/yarn",
            "PNPM_STORE_DIR": "{cache_dir}/pnpm-store", "BUN_INSTALL_CACHE_DIR": "{cache_dir}/bun",
            "TURBO_CACHE_DIR": "{cache_dir}/turbo", "NX_CACHE_DIRECTORY": "{cache_dir}/nx",
            "COREPACK_HOME": "{cache_dir}/corepack"})
        self.assertEqual(dict(packs["rust"].cache_env), {"CARGO_TARGET_DIR": "{cache_dir}/cargo-target",
                                                         "SCCACHE_DIR": "{cache_dir}/sccache"})
        self.assertEqual(dict(packs["jvm"].cache_env), {"GRADLE_USER_HOME": "{cache_dir}/gradle"})
        self.assertFalse(any("PLAYWRIGHT_BROWSERS_PATH" in p.cache_env or any("MAVEN" in k for k in p.cache_env)
                             for p in packs.values()))
        from factonio.foundation.validators import validate_manifest_cache_env

        opt_in = {"PLAYWRIGHT_BROWSERS_PATH": "{cache_dir}/ms-playwright"}  # a manifest may still declare it
        self.assertEqual(validate_manifest_cache_env(opt_in), opt_in)

    def test_slotted_cache_env_must_be_distinct_names_of_the_packs_own_cache_env(self) -> None:
        from factonio.foundation.registries import validate_stack_pack

        js = STACK_PACK_REGISTRY.get("js_ts")
        for bad in (("PIP_CACHE_DIR",), ("NPM_CONFIG_CACHE", "NPM_CONFIG_CACHE"), ["NPM_CONFIG_CACHE"], (1,),
                    (["NPM_CONFIG_CACHE"],), None, "NPM_CONFIG_CACHE"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "slotted_cache_env must be"):
                validate_stack_pack(dataclasses.replace(js, slotted_cache_env=bad))
        both = ("NPM_CONFIG_CACHE", "YARN_CACHE_FOLDER")
        self.assertEqual(validate_stack_pack(dataclasses.replace(js, slotted_cache_env=both)).slotted_cache_env, both)

    def test_merge_unions_the_matched_packs_slotted_names_minus_null_opt_outs(self) -> None:
        self.assertEqual(hp.merge_stack_pack_metadata(["rust", "js_ts", "python"], {})["slotted_cache_env"],
                         ["MYPY_CACHE_DIR", "NPM_CONFIG_CACHE"])
        self.assertEqual(hp.merge_stack_pack_metadata(["python"], {})["slotted_cache_env"], ["MYPY_CACHE_DIR"])
        self.assertEqual(hp.merge_stack_pack_metadata(["js_ts"], {"cache_env": {"NPM_CONFIG_CACHE": None}})[
            "slotted_cache_env"], [])
        self.assertEqual(hp.merge_stack_pack_metadata(["js_ts", "python"], {"cache_env": {"MYPY_CACHE_DIR": None}})[
            "slotted_cache_env"], ["NPM_CONFIG_CACHE"])
        self.assertEqual(hp.merge_stack_pack_metadata(["python"], {"cache_env": {
            "NPM_CONFIG_CACHE": "{cache_dir}/npm"}})["slotted_cache_env"], ["MYPY_CACHE_DIR"])
        self.assertEqual(hp.merge_stack_pack_metadata(["js_ts"], {"cache_env": {
            "MYPY_CACHE_DIR": "{cache_dir}/mypy"}})["slotted_cache_env"], ["NPM_CONFIG_CACHE"])

    def test_document_shape_fails_closed(self) -> None:
        good = stacks.parse_stack_pack_yaml((PACK_DIR / "jvm.yaml").read_text(encoding="utf-8"))
        hook = dict(good["default_hooks"][0])
        bad_docs: list[Any] = [
            None, [], {k: v for k, v in good.items() if k != "label"}, good | {"extra": 1},
            good | {"stack_tokens": "jvm"}, good | {"cache_env": []}, good | {"default_hooks": [hook | {"x": 1}]},
            good | {"default_hooks": [hook | {"optional": False}]}, good | {"default_hooks": [hook | {"kind": "lint"}]},
            good | {"cache_env": {"PATH": "{cache_dir}"}}, good | {"cache_env": {"A_DIR": None}},
            good | {"regenerable_dirs": [".factonio"]},
            good | {"optional_hooks": False}, good | {"default_hooks": [hook, hook]}, good | {"id": "Java"},
            {k: v for k, v in good.items() if k != "slotted_cache_env"}, good | {"slotted_cache_env": None},
            good | {"slotted_cache_env": "GRADLE_USER_HOME"}, good | {"slotted_cache_env": ["MAVEN_HOME"]},
            good | {"slotted_cache_env": ["GRADLE_USER_HOME", "GRADLE_USER_HOME"]},
            good | {"slotted_cache_env": [["GRADLE_USER_HOME"]]},
            {k: v for k, v in good.items() if k != "dep_cache"}, good | {"dep_cache": None},
            good | {"dep_cache": [{"installer": ["gradle"], "dir": "build"}]},
            good | {"dep_cache": [{"installer": ["gradle"], "dir": "build", "lockfiles": ["a"]}]},
            good | {"dep_cache": [{"installer": ["gradle"], "dir": "build", "lockfiles": ["a"], "probes": []}]},
            good | {"dep_cache": [{"installer": "gradle", "dir": "build", "lockfiles": ["a"], "probe": []}]},
            good | {"dep_cache": [{"installer": ["gradle"], "dir": "deps", "lockfiles": ["a"], "probe": []}]},
            good | {"dep_cache": [{"installer": ["gradle"], "dir": "vendor", "lockfiles": ["a"], "probe": []}]},
            good | {"dep_cache": [{"installer": ["gradle"], "dir": "build", "lockfiles": ["a"], "probe": "java"}]},
            good | {"dep_cache": [{"installer": ["gradle"], "dir": "build", "lockfiles": ["a"], "probe": [" "]}]},
            {k: v for k, v in good.items() if k != "toolkit"}, good | {"toolkit": None}, good | {"toolkit": "ruff"},
            *(good | {"toolkit": [entry]} for entry in BAD_TOOLKIT_ENTRIES),
            good | {"toolkit": [TOOLKIT_ENTRY, TOOLKIT_ENTRY | {"tool": "mypy"}]},
            good | {"toolkit": [TOOLKIT_ENTRY, TOOLKIT_ENTRY | {"hook": None}]},
        ]
        for doc in bad_docs:
            with self.subTest(doc=doc), self.assertRaises(ValueError):
                stacks.stack_pack_from_document(doc, "jvm.yaml")
        self.assertEqual(stacks.stack_pack_from_document(good, "jvm.yaml"), STACK_PACK_REGISTRY.get("jvm"))
        build = good | {"dep_cache": [{"installer": ["gradle", "x"], "dir": "build", "lockfiles": ["g.lock"],
                                       "probe": ["java", "-version"]}]}
        self.assertEqual(stacks.stack_pack_from_document(build, "jvm.yaml").dep_cache,
                         (StackDepTree(("gradle", "x"), "build", ("g.lock",), ("java", "-version")),))
        # One tool may fill two kinds, and several entries may be metadata only (`hook: null`); the promoted
        # `flag_audit` kind is a valid toolkit kind.
        toolkit = [TOOLKIT_ENTRY, TOOLKIT_ENTRY | {"kind": "code_health", "hook": "health-x"},
                   {"tool": "a.b_c-9", "kind": "custom", "hook": None}, {"tool": "x" * 64, "kind": "formal_spec", "hook": None},
                   {"tool": "flag-audit", "kind": "flag_audit", "hook": "flags-x"}]
        self.assertEqual(stacks.stack_pack_from_document(good | {"toolkit": toolkit}, "jvm.yaml").toolkit, (
            StackToolkitEntry("ruff", "static_check", "lint-x"), StackToolkitEntry("ruff", "code_health", "health-x"),
            StackToolkitEntry("a.b_c-9", "custom", None), StackToolkitEntry("x" * 64, "formal_spec", None),
            StackToolkitEntry("flag-audit", "flag_audit", "flags-x")))

    def test_dep_cache_defaults_exclude_pnpm_and_follow_the_parser_grammar(self) -> None:
        packs = dict(STACK_PACK_REGISTRY.items())
        self.assertEqual({i for i, p in packs.items() if p.dep_cache}, {"go", "js_ts", "php"})
        self.assertFalse(any(t.installer[0] == "pnpm" for t in packs["js_ts"].dep_cache))
        # no pack caches a virtualenv or `uv` tree: `.venv` embeds the interpreter and checkout paths
        self.assertEqual(packs["python"].dep_cache, ())
        self.assertFalse(any(t.installer[0] == "uv" or "venv" in t.dir.lower() or t.dir == "__pypackages__"
                             for p in packs.values() for t in p.dep_cache))
        self.assertEqual({t.installer for t in packs["js_ts"].dep_cache},
                         {("npm", "ci"), ("yarn", "install", "--frozen-lockfile"), ("yarn", "install", "--immutable"),
                          ("bun", "install", "--frozen-lockfile")})
        # the manifest and the toolchain version key a default tree too (a lockfile mismatch, a native-addon ABI)
        self.assertEqual({(t.dir, t.lockfiles, t.probe) for t in packs["js_ts"].dep_cache},
                         {("node_modules", ("package-lock.json", "package.json"), ("node", "--version")),
                          ("node_modules", ("yarn.lock", "package.json"), ("node", "--version")),
                          ("node_modules", ("bun.lock", "package.json"), ("bun", "--version"))})
        php = StackDepTree(("composer", "install"), "vendor", ("composer.lock", "composer.json"),
                           ("php", "-r", "echo PHP_VERSION;"))
        self.assertEqual(packs["php"].dep_cache, (php,))
        doc = stacks.parse_stack_pack_yaml((PACK_DIR / "php.yaml").read_text(encoding="utf-8"))
        self.assertEqual(doc["dep_cache"], [{"installer": ["composer", "install"], "dir": "vendor",
                                             "lockfiles": ["composer.lock", "composer.json"],
                                             "probe": ["php", "-r", "echo PHP_VERSION;"]}])
        self.assertEqual(packs["go"].regenerable_dirs, ("vendor",))
        self.assertEqual(packs["go"].dep_cache, (StackDepTree(("go", "mod", "vendor"), "vendor", ("go.sum", "go.mod"),
                                                              ("go", "env", "GOVERSION")),))

    def test_file_id_mismatch_and_oversized_files_fail_closed(self) -> None:
        go = (PACK_DIR / "go.yaml").read_text(encoding="utf-8")
        with mock.patch.object(Path, "read_bytes", return_value=go.encode()):
            with self.assertRaisesRegex(ValueError, "declares id 'go'; expected 'rust'"):
                stacks.load_stack_pack(PACK_DIR / "rust.yaml", stacks.parse_stack_pack_yaml)
        with mock.patch.object(Path, "read_bytes", return_value=b"#" * (stacks.MAX_PACK_BYTES + 1)):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                stacks.load_stack_pack(PACK_DIR / "go.yaml", stacks.parse_stack_pack_yaml)


class TestStrictStackPackGrammar(unittest.TestCase):
    def test_parser_decodes_the_supported_grammar_like_yaml(self) -> None:
        text = ('# c\n\nid: "x"\nflag: true\nunset: false\nnone: null\nempty: []\nmap: {}\nlist: ["a", "b c"]\n'
                'cache_env:\n  A_DIR: "{cache_dir}/a"\nhooks:\n  - name: "n"\n    optional: true\n  - name: "m"\n'
                'bare:\n')
        want = {"id": "x", "flag": True, "unset": False, "none": None, "empty": [], "map": {}, "list": ["a", "b c"],
                "cache_env": {"A_DIR": "{cache_dir}/a"}, "hooks": [{"name": "n", "optional": True}, {"name": "m"}],
                "bare": None}
        self.assertEqual(stacks.parse_stack_pack_yaml(text), want)
        for name, load in yaml_loaders().items():
            with self.subTest(loader=name):
                self.assertEqual(load(text), want)

    def test_parser_rejects_everything_outside_the_grammar(self) -> None:
        bad = ['id: python', 'id: "a" # c', 'id: "a\\"b"', 'id: "a"\nid: "b"', "id: 'a'", '\tid: "a"', 'id: 1',
               'list: ["a",]', 'list: [a]', '  orphan: "x"', 'cache_env:\n  - name: "x"', 'h:\n  A: "x"',
               'h:\n    name: "x"', 'cache_env:\n  A: "x"\n  A: "y"', 'h:\n  - n: "x"\n    n: "y"', 'id: "a"\r',
               'Id: "a"', 'id:  "a"', 'off: "a"', 'cache_env:\n  YES: "x"', 'id: &a "x"', 'id: "\u2028"', 'cache_env:\n   A: "x"']
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ValueError):
                stacks.parse_stack_pack_yaml(text)


class TestRegistryDerivedHarnessProfiles(unittest.TestCase):
    def test_legacy_constants_are_derived_from_the_registry(self) -> None:
        packs = tuple(p for _, p in STACK_PACK_REGISTRY.items())
        self.assertEqual(hp.STACK_PROFILES, packs)
        self.assertIs(hp.StackProfile, StackPack)
        self.assertEqual(hp.OPTIONAL_HOOK_STACKS, tuple(p.id for p in packs if p.optional_hooks))
        self.assertEqual(hp._OPTIONAL_STACK_HOOKS, tuple(
            (p.id, h.name, h.kind, h.category, h.capability, h.command, h.description)
            for p in packs for h in p.default_hooks))
        self.assertEqual(hp._MUTATION_TEMPLATES, {p.id: p.mutation_template for p in packs if p.mutation_template})
        self.assertFalse(hasattr(hp, "NOT_A_STACK_CONSTANT"))

    def test_harness_profiles_fail_closed_on_an_empty_registry(self) -> None:
        with mock.patch.object(STACK_PACK_REGISTRY, "_items", {}):
            with self.assertRaisesRegex(RuntimeError, "STACK_PACK_REGISTRY is empty"):
                hp.detect_stack_profiles(["python"], set())

    def test_pure_core_reads_packs_without_io_imports(self) -> None:
        tree = ast.parse((PLUGIN_ROOT / "src/factonio/harness/profiles.py").read_text(encoding="utf-8"))
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {n.module.removeprefix("foundation.").split(".")[0] for n in ast.walk(tree)
                     if isinstance(n, ast.ImportFrom) and n.module}
        self.assertEqual(imported & {"os", "pathlib", "io", "subprocess", "yaml", "hermes_yaml", "adapters"}, set())
        self.assertIn("registries", imported)

    def test_merge_stack_pack_metadata_overrides_and_unions(self) -> None:
        merged = hp.merge_stack_pack_metadata(["rust", "python", "rust"], {
            "cache_env": {"PIP_CACHE_DIR": "{cache_dir}/mine", "X_HOME": "{cache_dir}"},
            "regenerable_dirs": ["target", "gen/out"]})
        self.assertEqual(merged["cache_env"], {"CARGO_TARGET_DIR": "{cache_dir}/cargo-target",
                                               "SCCACHE_DIR": "{cache_dir}/sccache", "PIP_CACHE_DIR": "{cache_dir}/mine", "UV_CACHE_DIR": "{cache_dir}/uv",
                                               "MYPY_CACHE_DIR": "{cache_dir}/mypy", "RUFF_CACHE_DIR": "{cache_dir}/ruff",
                                               "X_HOME": "{cache_dir}"})
        self.assertEqual(merged["regenerable_dirs"], sorted({*STACK_PACK_REGISTRY.get("python").regenerable_dirs,
                                                             "target", "gen/out"}))
        self.assertEqual(hp.merge_stack_pack_metadata([], None), {"cache_env": {}, "slotted_cache_env": [],
                                                                  "regenerable_dirs": []})
        for bad in ({"cache_env": None}, {"regenerable_dirs": None}, {"cache_env": {"GIT_DIR": "{cache_dir}"}},
                    {"regenerable_dirs": ["../x"]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hp.merge_stack_pack_metadata(["python"], bad)
        with self.assertRaises(KeyError):
            hp.merge_stack_pack_metadata(["cobol"], {})

    def test_manifest_cache_env_null_opts_out_of_a_stack_pack_default(self) -> None:
        rust = dict(STACK_PACK_REGISTRY.get("rust").cache_env)
        self.assertIn("CARGO_TARGET_DIR", rust)
        merged = hp.merge_stack_pack_metadata(["rust"], {"cache_env": {"CARGO_TARGET_DIR": None, "UNSET_DIR": None,
                                                                       "X_DIR": "{cache_dir}/x"}})
        self.assertEqual(merged["cache_env"], {**{k: v for k, v in rust.items() if k != "CARGO_TARGET_DIR"},
                                               "X_DIR": "{cache_dir}/x"})
        self.assertEqual(hp.merge_stack_pack_metadata([], {"cache_env": {"UNSET_DIR": None}})["cache_env"], {})

    def test_manifest_cache_env_allows_only_null_beyond_the_pack_contract(self) -> None:
        from factonio.foundation.validators import validate_cache_env, validate_manifest_cache_env

        ok = {"A_DIR": None, "B_DIR": "{cache_dir}/b"}
        self.assertEqual(validate_manifest_cache_env(ok), ok)
        with self.assertRaisesRegex(ValueError, r"cache_env\.A_DIR value must be"):
            validate_cache_env({"A_DIR": None})  # Stack Packs and resolution stay strict
        bad_values: list[Any] = [0, False, True, [], {}, 1.5, "", " ", "/abs", "{cache_dir}/../x", "{cache_dir}/a b"]
        bad_maps: list[Any] = [None, [], [("A_DIR", None)], {f"K{i}_DIR": None for i in range(65)},
                               *({"A_DIR": v} for v in bad_values),
                               *({k: None} for k in ("PATH", "GIT_DIR", "LD_PRELOAD", "A_TOKEN", "lower", "", 1,
                                                     "HOLDOUT_DIR"))]
        for bad in bad_maps:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_manifest_cache_env(bad)

    def test_v3_manifest_validates_null_cache_env_and_v2_keeps_its_environment(self) -> None:
        from factonio.harness import runtime as hr
        from factonio.harness import schema as hs

        phases = {k: ["true"] for k in hs.PHASE_KEYS}
        v3 = {"schema_version": 3, "phases": phases, "feature_map": [{"id": "a", "paths": ["x"]}], "stack": ["rust"],
              "cache_env": {"CARGO_TARGET_DIR": None, "SCCACHE_DIR": None, "UNSET_DIR": None}}
        self.assertEqual(hs.validate_manifest(v3), [])
        for value in (0, False, [], {}, 1.5, "{cache_dir}/.."):
            with self.subTest(value=value):
                self.assertTrue(hs.validate_manifest({**v3, "cache_env": {"CARGO_TARGET_DIR": value}}))
        self.assertEqual(hr.effective_stack_metadata(v3)["cache_env"], {})
        self.assertIn("CARGO_TARGET_DIR", hr.effective_stack_metadata({**v3, "cache_env": {}})["cache_env"])
        v2 = {**v3, "schema_version": 2}
        self.assertEqual(hr.effective_stack_metadata(v2), {"cache_env": {}, "slotted_cache_env": [],
                                                           "regenerable_dirs": []})


RECIPE_STACKS = {"Python": "python", "JS/TS": "node", "Go": "go", "Rust": "rust"}
RECIPE_REPO_FILES = {"python": {"uv.lock": ""}, "node": {"package.json": "{}\n"},
                     "go": {"go.mod": "module svc\n", ".gitignore": "vendor/\n"},
                     "rust": {"Cargo.toml": "[package]\nname = \"svc\"\n"}}
VIRTUALENV_DIRS = frozenset({".venv", "venv", "__pypackages__"})
_FENCE_RE = re.compile(r"^```(\w+)\n(.*?)^```$", re.M | re.S)
_SILENCES_RE = re.compile(r"^Silences: (`[a-z_]+`(?:, `[a-z_]+`)*)\.$", re.M)


def fast_setup_recipes() -> list[tuple[str, dict[str, Any], Optional[str], list[str]]]:
    """``(stack token, json fragment, .cargo/config.toml text or None, silenced codes)`` of every ```json block under
    `docs/configuration.md` ``### Fast setup recipes``, keyed by its ``#### <Stack> (...)`` heading; each json block
    is followed by exactly one ``Silences:`` line, and a ```toml block is the Rust ``.cargo/config.toml``."""
    text = (PLUGIN_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    section = re.split(r"^#{2,3} ", text.split("\n### Fast setup recipes\n", 1)[1], maxsplit=1, flags=re.M)[0]
    recipes = []
    for chunk in section.split("\n#### ")[1:]:
        heading, body = chunk.split("\n", 1)
        stack = RECIPE_STACKS[heading.split(" (")[0]]
        fences = _FENCE_RE.findall(body)
        tomls = [code for lang, code in fences if lang == "toml"]
        assert len(tomls) <= 1 and (not tomls or stack == "rust"), heading
        fragments = [json.loads(code) for lang, code in fences if lang == "json"]
        silences = [re.findall(r"`([a-z_]+)`", m) for m in _SILENCES_RE.findall(body)]
        assert len(fences) == len(fragments) + len(tomls) and len(fragments) == len(silences), heading
        recipes += [(stack, f, tomls[0] if tomls else None, s) for f, s in zip(fragments, silences, strict=True)]
    return recipes


class TestFastSetupRecipes(unittest.TestCase):
    """Each `docs/configuration.md` fast setup recipe, merged into a minimal schema-v4 manifest of its stack, validates
    and is warm-only; its ``Silences:`` line is exactly the warm-cache advisories the recipe clears versus the same
    setup steps (``--link-mode`` dropped) under the Stack Pack defaults or an empty ``cache_env``."""

    def test_recipes_cover_the_top_four_stacks_with_known_codes(self) -> None:
        recipes = fast_setup_recipes()
        self.assertEqual({r[0] for r in recipes}, set(RECIPE_STACKS.values()))
        self.assertEqual(len(recipes), 5)  # JS/TS: bun and pnpm
        for stack, _, _, codes in recipes:
            self.assertTrue(codes, stack)
            self.assertLessEqual(set(codes), set(hp.STORAGE_ADVISORY_CODES), stack)
            self.assertEqual(len(codes), len(set(codes)), stack)

    def test_recipes_declare_only_cache_dir_paths_and_no_virtualenv_or_pnpm_tree(self) -> None:
        from factonio.foundation.validators import validate_cache_env_key
        from factonio.harness.dep_policy import effective_trees
        from factonio.harness.runtime import effective_pack_dep_trees, effective_stack_metadata
        from factonio.harness.schema import normalize_setup_steps, validate_dep_cache

        for stack, fragment, _, _ in fast_setup_recipes():
            with self.subTest(stack=stack, fragment=fragment):
                manifest = {"schema_version": 4, "stack": [stack], **fragment}
                for key, value in fragment.get("cache_env", {}).items():
                    self.assertEqual(validate_cache_env_key(key), key)
                    self.assertTrue(isinstance(value, str) and value.startswith("{cache_dir}/"), value)
                steps = normalize_setup_steps(manifest)
                meta = effective_stack_metadata(manifest)
                config = validate_dep_cache(fragment.get("dep_cache"))
                plans = effective_trees(config, effective_pack_dep_trees(manifest), steps, meta["regenerable_dirs"])
                if not isinstance(plans, list):
                    self.fail(f"{stack} recipe plans ambiguously: {plans}")
                self.assertEqual(bool(plans), config is not None)
                for plan in plans:
                    self.assertNotEqual(steps[plan.step]["argv"][0], "pnpm")
                    self.assertFalse(VIRTUALENV_DIRS & {s.lower() for s in plan.rel.split("/")}, plan.rel)
                declared = [t["dir"] for t in (fragment.get("dep_cache") or {}).get("trees", [])]
                self.assertFalse(VIRTUALENV_DIRS & {s.lower() for d in declared for s in d.split("/")})

    def test_each_recipe_validates_in_harness_check_and_silences_exactly_its_codes(self) -> None:
        from factonio.harness import check_harness
        from factonio.harness import storage as hd
        from factonio.harness.runtime import effective_pack_dep_trees, effective_stack_metadata
        from factonio.harness.schema import validate_manifest
        from tests._env import isolated_hermes_home
        from tests._harness_fixtures import _commit_all, _harnessed_repo

        def advisories(repo: Path, manifest: dict[str, Any]) -> set[str]:
            effective = {**effective_stack_metadata(manifest), "pack_trees": effective_pack_dep_trees(manifest)}
            return set(hp.storage_advisories({**hd.warm_cache_facts(repo, manifest, effective),
                                              "cow_clone": "supported"}))

        for stack, fragment, cargo_config, codes in fast_setup_recipes():
            with self.subTest(stack=stack, fragment=fragment), isolated_hermes_home() as home:
                repo = _harnessed_repo(home)
                path = repo / ".factonio" / "harness.json"
                base = {k: v for k, v in json.loads(path.read_text()).items()
                        if k not in ("cache_env", "regenerable_dirs", "setup_steps", "dep_cache", "toolkit")}
                base.update(schema_version=4, stack=[stack])
                manifest = {**base, **fragment}
                self.assertEqual(validate_manifest(manifest), [])
                for rel, content in RECIPE_REPO_FILES[stack].items():
                    (repo / rel).write_text(content)
                naive = {**base, "setup_steps": [
                    {**s, "argv": [t for t in s["argv"] if not t.startswith("--link-mode")]}
                    for s in fragment["setup_steps"]]}
                emptied = {**naive, "cache_env": dict.fromkeys(effective_stack_metadata(naive)["cache_env"])}
                warranted = advisories(repo, naive) | advisories(repo, emptied)
                if cargo_config is not None:
                    (repo / ".cargo").mkdir()
                    (repo / ".cargo" / "config.toml").write_text(cargo_config)
                path.write_text(json.dumps(manifest, indent=2) + "\n")
                _commit_all(repo, "recipe")
                with mock.patch.object(hd, "probe_cow", return_value="supported"):
                    res = check_harness(str(repo))
                self.assertEqual((res["ok"], res["valid"], res["errors"]), (True, True, []))
                self.assertEqual(warranted - set(res["storage"]["advisories"]), set(codes))
                self.assertFalse(set(codes) & advisories(repo, manifest))

    def test_pnpm_recipe_cache_env_selects_the_shared_store(self) -> None:
        import os
        import shutil
        import tempfile

        from factonio.harness.runtime import resolve_cache_env

        pnpm = shutil.which("pnpm")
        if pnpm is None:
            self.skipTest("pnpm not installed")
        (cache_env,) = [f["cache_env"] for _, f, _, _ in fast_setup_recipes()
                        if f["setup_steps"][0]["argv"][0] == "pnpm"]
        ambient = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PNPM_", "NPM_CONFIG_"))}
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp, "cache")
            cache_dir.mkdir()
            env = {**ambient, **resolve_cache_env(cache_env, cache_dir)}
            out = subprocess.run([pnpm, "store", "path"], cwd=tmp, env=env, capture_output=True, text=True,
                                 timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            store = Path(out.stdout.strip()).resolve()
            shared = (cache_dir / "pnpm-store").resolve()
            self.assertTrue(store.is_relative_to(shared) and store != shared, (store, shared))


class TestStackPackRegistry(unittest.TestCase):
    def test_stack_pack_ids_allow_underscores_but_forge_ids_do_not(self) -> None:
        packs: Registry[StackPack] = Registry("stack_pack", id_re=STACK_PACK_REGISTRY.id_re)
        packs.register("js_ts", STACK_PACK_REGISTRY.get("js_ts"))
        forges: Registry[Any] = Registry("forge")
        with self.assertRaisesRegex(ValueError, r"forge adapter id must match \[a-z\]\[a-z0-9-\]\{0,31\}"):
            forges.register("js_ts", object())

    def test_hook_default_is_a_plain_frozen_record(self) -> None:
        hook = StackHookDefault("lint-x", "static_check", "x", "code_health_tools", "x", "X.")
        self.assertIs(hook.optional, True)
        pack = StackPack("x", "X", cache_env={"A_DIR": "{cache_dir}"})
        self.assertEqual(dict(pack.cache_env), {"A_DIR": "{cache_dir}"})
        with self.assertRaises(TypeError):
            pack.cache_env["B"] = "y"  # type: ignore[index]


class TestStackPackToolkit(unittest.TestCase):
    """The pack ``toolkit`` single source: canonical entries, the scaffold contract and `profiles.toolkit_metadata`."""

    def test_top4_packs_declare_the_canonical_toolkit_and_the_others_none(self) -> None:
        for pack_id, pack in STACK_PACK_REGISTRY.items():
            with self.subTest(pack=pack_id):
                want = CANONICAL_TOOLKITS.get(pack_id, ())
                self.assertEqual(pack.toolkit, tuple(StackToolkitEntry(*row) for row in want))

    def test_every_toolkit_tool_is_a_capability_of_its_stack(self) -> None:
        specs = {(s.stack, s.name) for s in hp.CAPABILITY_SPECS}
        for pack_id, pack in STACK_PACK_REGISTRY.items():
            for entry in pack.toolkit:
                with self.subTest(pack=pack_id, tool=entry.tool):
                    self.assertIn((pack_id, entry.tool), specs)

    def test_path_only_vitest_is_installed_but_never_adopted(self) -> None:
        def detect(which: Any, local: tuple[str, ...] = ()) -> list[dict[str, Any]]:
            return hp.detect_capabilities(set(), manifests={}, stack_profiles=["js_ts"], which=which,
                                          local_installs=local)["test_runners"]

        on_path = detect(lambda b: f"/usr/bin/{b}" if b == "vitest" else None)
        self.assertEqual([(e["name"], e["configured"], e["installed"]) for e in on_path], [("vitest", False, True)])
        self.assertEqual([(e["name"], e["installed"]) for e in detect(lambda _b: None, ("node_modules/.bin/vitest",))],
                         [("vitest", True)])
        self.assertEqual(detect(lambda _b: None), [])
        meta = hp.toolkit_metadata({"stack_profiles": ["js_ts"], "capabilities": {"test_runners": on_path}})
        self.assertNotIn("adopted", meta["js_ts"])
        self.assertIn("vitest", meta["js_ts"]["recommended"])

    def test_architecture_linters_are_configured_only_from_repository_evidence(self) -> None:
        def detect(stack: str, files: set[str], manifests: dict[str, Any], which: Any) -> dict[str, dict[str, Any]]:
            caps = hp.detect_capabilities(files, manifests=manifests, stack_profiles=[stack], which=which)
            return {e["name"]: e for e in caps["architecture_linters"]}

        specs = {s.name: s for s in hp.CAPABILITY_SPECS if s.category == "architecture_linters"}
        self.assertTrue(set(ARCH_LINTER_EVIDENCE) <= set(specs))
        for name, (stack, evidence) in ARCH_LINTER_EVIDENCE.items():
            spec = specs[name]
            self.assertEqual(spec.stack, stack, name)
            for files, manifests in evidence:
                with self.subTest(tool=name, evidence=files or manifests):
                    entry = detect(stack, files, manifests, lambda _b: None)[name]
                    self.assertEqual((entry["configured"], entry["installed"], entry["command"]),
                                     (True, False, spec.command))
                    meta = hp.toolkit_metadata({"stack_profiles": [stack], "capabilities": {
                        "architecture_linters": [entry]}})
                    self.assertEqual(meta.get(stack, {}).get("adopted"), [name] if stack in TOP4 else None)

    def test_path_only_architecture_linters_are_installed_but_never_adopted(self) -> None:
        specs = [s for s in hp.CAPABILITY_SPECS if s.category == "architecture_linters"]
        for spec in specs:
            with self.subTest(tool=spec.name):
                self.assertTrue(spec.command is None or spec.binary, "a runnable linter names its binary")
        for stack in sorted({s.stack for s in specs}):
            with self.subTest(stack=stack):
                caps = hp.detect_capabilities(set(), manifests={}, stack_profiles=[stack],
                                              which=lambda b: f"/usr/bin/{b}")
                listed = {e["name"]: (e["configured"], e["installed"]) for e in caps["architecture_linters"]}
                self.assertEqual(listed, {s.name: (False, True) for s in specs if s.stack == stack and s.binary})
                meta = hp.toolkit_metadata({"stack_profiles": [stack], "capabilities": caps})
                self.assertNotIn("adopted", meta.get(stack, {}))

    def test_scaffolded_hooks_equal_the_non_null_toolkit_hooks(self) -> None:
        from factonio.harness.prove import starter_texts_for
        from factonio.harness.schema import validate_hooks

        for stack in TOP4:
            with self.subTest(stack=stack):
                texts = starter_texts_for([stack])
                hooks, planned = hp.scaffold_hooks_for_profile({"stack_profiles": [stack]}, files=[hp.ARCHITECTURE_TEST],
                                                               starter_texts=texts)
                self.assertEqual({(h["name"], h["kind"]) for h in hooks if h["name"] not in GENERIC_HOOK_NAMES},
                                 {(e.hook, e.kind) for e in STACK_PACK_REGISTRY.get(stack).toolkit if e.hook})
                # Valid as scaffolded; validation only fills each declared report's default thresholds.
                self.assertEqual([h | {"report": {k: v for k, v in h["report"].items() if k != "thresholds"}}
                                  if "report" in h else h for h in validate_hooks(hooks)], hooks)
                # A fresh repository adopts no tool, so it plans every starter of its stack, byte-identical.
                self.assertEqual(planned, {f".factonio/{name}": texts[name] for name in hp.STACK_STARTERS[stack]})

    def test_generic_code_health_is_kept_only_without_a_stack_code_health_hook(self) -> None:
        def names(stacks: list[str]) -> list[str]:
            return [h["name"] for h in hp.scaffold_hooks_for_profile(
                {"stack_profiles": stacks}, files=[hp.ARCHITECTURE_TEST], starter_texts=STARTER_TEXTS)[0]]

        self.assertEqual(names(["generic"]), ["architecture", "property-tests", "code-health", "mutation"])
        self.assertEqual(names(["python"])[-3:], ["tests-python", "code-health-python", "mutation"])
        self.assertEqual(names(["go"])[-3:], ["code-health-go", "property-tests-go", "mutation"])
        self.assertNotIn("code-health", names(["go", "jvm"]))
        stack_health = hp._hook("code-health-go", "code_health", "true", False, "d")
        with mock.patch.object(hp, "_go_hooks", return_value=([stack_health], {})):
            self.assertEqual(names(["go"]), ["code-health-go", "mutation"])
            self.assertEqual(names(["go", "jvm"]), ["code-health-go", *(h.name for h in STACK_PACK_REGISTRY.get(
                "jvm").default_hooks), "mutation"])


# docs/stack-support.md `## Stack Support Matrix` parity: the table and fallback line vs the live registries, both ways.
MATRIX_HEADING = "## Stack Support Matrix"
MATRIX_LABELS = ("Fast Setup & CoW Caches", "Formal Trace Starters", "O11y Tracing", "Feature Flag Signals",
                 "Phase 2 seams")
PHASE_2_SEAMS = "Phase 2 seams"  # its row lists exactly the `RESERVED_HOOK_KINDS`, present only while any is reserved
O11Y_LABEL = "O11y Tracing — `o11y_check`"
FALLBACK_PREFIX = "**Adopt-First fallback:**"
TICKS_RE = re.compile(r"`([^`]+)`")


def _ticks(text: str) -> list[str]:
    return TICKS_RE.findall(text)


def parse_stack_matrix(readme: str) -> Optional[tuple[list[str], list[list[str]], str]]:
    """``(header cells, body rows, first non-blank line after the table)`` of the matrix, or ``None``."""
    parts = readme.split(f"\n{MATRIX_HEADING}\n", 1)
    if len(parts) != 2:
        return None
    lines = parts[1].split("\n## ", 1)[0].splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("|")), None)
    if start is None:
        return None
    end = next((i for i in range(start, len(lines)) if not lines[i].startswith("|")), len(lines))
    table = [[c.strip() for c in line.strip().strip("|").split("|")] for line in lines[start:end]]
    if len(table) < 3:
        return None
    return table[0], table[2:], next((line for line in lines[end:] if line.strip()), "")


def _toolkit_cell_errors(kind: str, cells: dict[str, str], packs: dict[str, StackPack],
                         parser_ids: tuple[str, ...]) -> list[str]:
    errors = []
    for col, cell in cells.items():
        got = set(_ticks(cell)) - set(parser_ids)
        want = {e.tool for e in packs[col].toolkit if e.kind == kind} if col in packs else set()
        if got != want:
            errors.append(f"{kind}/{col}: README tools {sorted(got)} != toolkit tools {sorted(want)}")
    return errors


def tracing_sdk_names(specs: tuple[hp.CapabilitySpec, ...] = hp.CAPABILITY_SPECS) -> dict[str, set[str]]:
    """Stack -> its `tracing_sdks` capability names."""
    out: dict[str, set[str]] = {}
    for spec in specs:
        if spec.category == "tracing_sdks":
            out.setdefault(spec.stack, set()).add(spec.name)
    return out


def _o11y_cell_errors(col: str, cell: str, parser_ids: tuple[str, ...], tracing: dict[str, set[str]],
                      o11y_stacks: tuple[str, ...]) -> list[str]:
    """A cell names its `tracing_sdks`, plus `otel_traces` and `--stack <col>` exactly when ``col`` has a starter."""
    ticks = _ticks(cell)
    sdks = {t for t in ticks if t not in parser_ids and not t.startswith("--stack ")}
    errors = [f"o11y tracing {col}: README SDKs {sorted(sdks)} != tracing_sdks {sorted(tracing.get(col, set()))}"
              ] if sdks != tracing.get(col, set()) else []
    starter = {col} & set(o11y_stacks)
    if (stacks := set(re.findall(r"--stack ([a-z0-9_]+)", cell))) != starter:
        errors.append(f"o11y starter {col}: --stack {sorted(stacks)} != {sorted(starter)}")
    if ("otel_traces" in ticks) != bool(starter):
        errors.append(f"o11y starter {col}: `otel_traces` must be named exactly in starter stack columns")
    return errors


def _o11y_row_errors(first: str, cells: dict[str, str], parser_ids: tuple[str, ...],
                     tracing: dict[str, set[str]], o11y_stacks: tuple[str, ...]) -> list[str]:
    errors = [] if first == O11Y_LABEL else [f"O11y Tracing label {first!r} != {O11Y_LABEL!r}"]
    for col, cell in cells.items():
        errors += _o11y_cell_errors(col, cell, parser_ids, tracing, o11y_stacks)
    if missing := sorted(set(tracing) - set(cells)):
        errors.append(f"tracing_sdks stacks without a column: {missing}")
    if missing := sorted(set(o11y_stacks) - set(cells)):
        errors.append(f"o11y starter stacks without a column: {missing}")
    return errors


def _flag_signal_row_errors(first: str, cells: dict[str, str], flag_sdks: dict[str, set[str]]) -> list[str]:
    errors = [] if _ticks(first) == ["flag_audit"] else [f"feature flag row kinds {_ticks(first)} != ['flag_audit']"]
    errors += [f"feature flag SDKs {col}: README {sorted(got)} != {sorted(flag_sdks.get(col, set()))}"
               for col, cell in cells.items() if (got := set(_ticks(cell))) != flag_sdks.get(col, set())]
    if missing := sorted(set(flag_sdks) - set(cells)):
        errors.append(f"feature flag SDK stacks without a column: {missing}")
    return errors


def _labelled_row_errors(label: str, first: str, cells: dict[str, str], formal_stacks: tuple[str, ...],
                         reserved_kinds: frozenset[str], parser_ids: tuple[str, ...],
                         tracing: dict[str, set[str]], flag_sdks: dict[str, set[str]],
                         o11y_stacks: tuple[str, ...]) -> list[str]:
    if label == PHASE_2_SEAMS and set(_ticks(first)) != set(reserved_kinds):
        return [f"Phase 2 seams {sorted(_ticks(first))} != {sorted(reserved_kinds)}"]
    if label == "O11y Tracing":
        return _o11y_row_errors(first, cells, parser_ids, tracing, o11y_stacks)
    if label == "Feature Flag Signals":
        return _flag_signal_row_errors(first, cells, flag_sdks)
    if label != "Formal Trace Starters":
        return []
    errors = [f"formal starter {col}: --stack {sorted(got)}" for col, cell in cells.items()
              if (got := set(re.findall(r"--stack ([a-z0-9_]+)", cell))) != {col} & set(formal_stacks)]
    if missing := sorted(set(formal_stacks) - set(cells)):
        errors.append(f"formal starter stacks without a column: {missing}")
    return errors


def stack_matrix_errors(readme: str, packs: dict[str, StackPack], parser_ids: tuple[str, ...],
                        formal_stacks: tuple[str, ...], reserved_kinds: frozenset[str],
                        flag_sdks: dict[str, set[str]], tracing: Optional[dict[str, set[str]]] = None,
                        o11y_stacks: tuple[str, ...] = O11Y_STARTER_STACKS) -> list[str]:
    """Every parity violation between the matrix and the given registries (``[]`` = in parity)."""
    parsed = parse_stack_matrix(readme)
    if parsed is None:
        return [f"missing {MATRIX_HEADING} table"]
    header, rows, footer = parsed
    errors: list[str] = []
    columns = [ticks[0] if len(ticks := _ticks(cell)) == 1 else cell for cell in header[1:]]
    toolkit_packs = [pack_id for pack_id, pack in packs.items() if pack.toolkit]
    if columns != toolkit_packs:
        errors.append(f"columns {columns} != packs with a toolkit {toolkit_packs}")
    kinds = {e.kind for pack in packs.values() for e in pack.toolkit}
    seen_kinds: list[str] = []
    seen_labels: list[str] = []
    for first, *rest in rows:
        if len(rest) != len(columns):
            errors.append(f"row {first!r} has {len(rest)} stack cells, header has {len(columns)}")
            continue
        cells = dict(zip(columns, rest, strict=True))
        row_kinds = sorted(set(_ticks(first)) & kinds)
        label = next((lbl for lbl in MATRIX_LABELS if first.startswith(lbl)), None)
        if label is None and len(row_kinds) == 1:
            seen_kinds.append(row_kinds[0])
            errors += _toolkit_cell_errors(row_kinds[0], cells, packs, parser_ids)
        elif label is not None and not row_kinds:
            seen_labels.append(label)
            errors += _labelled_row_errors(label, first, cells, formal_stacks, reserved_kinds, parser_ids,
                                           tracing_sdk_names() if tracing is None else tracing, flag_sdks, o11y_stacks)
        else:
            errors.append(f"unclassified row {first!r}")
    if sorted(seen_kinds) != sorted(kinds):
        errors.append(f"toolkit rows {sorted(seen_kinds)} != toolkit kinds {sorted(kinds)}")
    labels = sorted(lbl for lbl in MATRIX_LABELS if lbl != PHASE_2_SEAMS or reserved_kinds)
    if sorted(seen_labels) != labels:
        errors.append(f"labelled rows {sorted(seen_labels)} != {labels}")
    fallback = sorted(pack_id for pack_id, pack in packs.items() if not pack.toolkit)
    if not footer.startswith(FALLBACK_PREFIX) or sorted(_ticks(footer)) != fallback:
        errors.append(f"Adopt-First fallback line {footer!r} != {fallback}")
    return errors


class TestReadmeStackSupportMatrix(unittest.TestCase):
    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
    doc = (PLUGIN_ROOT / "docs" / "stack-support.md").read_text(encoding="utf-8")

    @staticmethod
    def errors(readme: str, packs: Optional[dict[str, StackPack]] = None,
               formal: tuple[str, ...] = FORMAL_STARTER_STACKS, reserved: frozenset[str] = RESERVED_HOOK_KINDS,
               tracing: Optional[dict[str, set[str]]] = None,
               sdks: tuple[FeatureFlagSdk, ...] = FEATURE_FLAG_SDKS,
               o11y: tuple[str, ...] = O11Y_STARTER_STACKS) -> list[str]:
        flag_sdks: dict[str, set[str]] = {}
        for sdk in sdks:
            flag_sdks.setdefault(sdk.stack, set()).add(sdk.name)
        return stack_matrix_errors(readme, dict(STACK_PACK_REGISTRY.items()) if packs is None else packs,
                                   REPORT_PARSER_REGISTRY.ids(), formal, reserved, flag_sdks, tracing, o11y)

    def mutated(self, old: str, new: str) -> list[str]:
        self.assertEqual(self.doc.count(old), 1, old)
        return self.errors(self.doc.replace(old, new))

    def test_delivered_readme_matches_the_live_registries(self) -> None:
        self.assertEqual(set(REPORT_PARSER_REGISTRY.ids()),
                         {"sarif", "mutation_v2", "code_health", "junit", "lcov", "coverage_py", "flag_audit",
                          "otel_traces", "cobertura", "jacoco", "journey_perf"})
        self.assertIn("| Capability | Python (`python`) | JS/TS (`js_ts`) | Go (`go`) | Rust (`rust`) |", self.doc)
        self.assertIn("](docs/stack-support.md#stack-support-matrix)", self.readme)
        self.assertIn("](../README.md)", self.doc)
        self.assertNotIn(MATRIX_HEADING, self.readme)
        self.assertEqual(self.errors(self.doc), [])

    def test_readme_keeps_the_forges_and_os_lines_the_site_reads(self) -> None:
        forges = re.findall(r"(?m)^\*\*.*\bfor any GitHub, GitLab or local Git repository\b", self.readme)
        self.assertEqual(len(forges), 1, forges)
        prereqs = self.readme.split("\n### Prerequisites\n", 1)[1].split("\n#", 1)[0]
        os_line = next((line for line in prereqs.splitlines() if re.match(r"- .*\b(?:Linux|macOS)\b", line)), "")
        self.assertIn("; Windows only via WSL2", os_line)
        self.assertIn("Native Windows is unsupported", os_line)

    def test_every_matrix_tool_is_in_a_fresh_init_toolkit(self) -> None:
        header, rows, _ = parse_stack_matrix(self.doc) or self.fail("no matrix")
        for col, stack in enumerate(_ticks(" ".join(header[1:])), start=1):
            meta = hp.toolkit_metadata({"stack_profiles": [stack], "capabilities": {}})[stack]
            tools = {t for row in rows if not row[0].startswith(MATRIX_LABELS)
                     for t in _ticks(row[col])} - set(REPORT_PARSER_REGISTRY.ids())
            with self.subTest(stack=stack):
                self.assertLessEqual(tools, set(meta.get("adopted", [])) | set(meta["recommended"]))

    def assert_fails(self, errors: list[str], expected: str) -> None:
        self.assertTrue(any(e.startswith(expected) for e in errors), errors)

    def test_readme_mutations_fail_parity(self) -> None:
        cases = {
            ("`ruff`, `mypy`", "`ruff`, `pyright`"): "static_check/python: README tools",
            ("| `cargo-deny`, `rust-workspace` |", "| `cargo-deny` |"): "architecture/rust: README tools",
            ("| `gremlins` |", "| `gremlins`, `go-mutesting` |"): "mutation/go: README tools",
            ("Mutation — `mutation`", "Mutation — `mutations`"): "unclassified row 'Mutation",
            ("Go (`go`)", "Go (`golang`)"): "columns ['python', 'js_ts', 'golang', 'rust']",
            ("`php`, `ruby`", "`php`, Ruby"): "Adopt-First fallback line",
            ("`cpp`, `dotnet`", "`cpp`, `rust`, `dotnet`"): "Adopt-First fallback line",
            ("| `--stack go` |", "| `go` |"): "formal starter go: --stack []",
            ("`opentelemetry-go`,", "`opentelemetry-golang`,"): "o11y tracing go: README SDKs",
            ("| `opentelemetry-rust`, `otel_traces`, `--stack rust` |", "| Reserved |"):
                "o11y tracing rust: README SDKs []",
            ("`opentelemetry-js`,", "`opentelemetry-js`, `opentelemetry-python`,"): "o11y tracing js_ts",
            ("`otel_traces`, `--stack go`", "`--stack go`"): "o11y starter go: `otel_traces`",
            ("`otel_traces`, `--stack rust`", "`otel_traces`"): "o11y starter rust: --stack [] != ['rust']",
            ("`--stack js_ts` | `opentelemetry-go`", "`--stack go` | `opentelemetry-go`"):
                "o11y starter js_ts: --stack ['go'] != ['js_ts']",
            ("O11y Tracing — `o11y_check`", "O11y Tracing — `o11y`"): "O11y Tracing label",
            ("O11y Tracing — `o11y_check`", "Tracing — `o11y_check`"): "unclassified row 'Tracing",
            ("`unleash`, `flagsmith` |", "`unleash` |"): "feature flag SDKs rust: README ['launchdarkly', 'openfeature', "
                                                         "'unleash'] != ['flagsmith', 'launchdarkly',",
            ("`flagsmith` |", "`flagsmith`, `growthbook` |"): "feature flag SDKs rust: README",
            ("Feature Flag Signals (`flag_audit`)", "Feature Flag Signals (`o11y_check`)"): "feature flag row kinds",
            (MATRIX_HEADING, "## Stack Matrix"): f"missing {MATRIX_HEADING} table",
        }
        for (old, new), expected in cases.items():
            with self.subTest(old=old, new=new):
                self.assert_fails(self.mutated(old, new), expected)
        self.assertEqual(self.mutated("| `hypothesis` |", "| `hypothesis` (`junit`) |"), [])  # Report Parser ids are ignored

    def test_structural_readme_mutations_fail_parity(self) -> None:
        mutation_row = next(line for line in self.doc.splitlines() if line.startswith("| Mutation"))
        flag_row = next(line for line in self.doc.splitlines() if line.startswith("| Feature Flag Signals"))
        first, python_cell, rest = flag_row.split(" | ", 2)
        table = [line for line in self.doc.split(MATRIX_HEADING, 1)[1].split("\n## ", 1)[0].splitlines()
                 if line.startswith("|")]
        dropped_column = self.doc
        for line in table:  # drop the last (Rust) column from every table line
            dropped_column = dropped_column.replace(line, line.rsplit("|", 2)[0] + "|")
        for readme, expected in (
            (self.doc.replace(mutation_row, f"{mutation_row}\n{mutation_row}"), "toolkit rows ['architecture'"),
            (self.doc.replace(f"{mutation_row}\n", ""), "toolkit rows ['architecture'"),
            (dropped_column, "columns ['python', 'js_ts', 'go'] != "),
            (self.doc.replace(mutation_row, f"{mutation_row} `mutmut` |"), "row 'Mutation"),
            (self.doc.replace(f"{flag_row}\n", ""), "labelled rows ["),
            (self.doc.replace(flag_row, " | ".join((first, f"{python_cell}, `posthog`", rest))),
             "feature flag SDKs python: README"),
        ):
            with self.subTest(expected=expected):
                self.assertNotEqual(readme, self.doc)
                self.assert_fails(self.errors(readme), expected)

    def test_registry_mutations_fail_parity(self) -> None:
        packs = dict(STACK_PACK_REGISTRY.items())
        python, go = packs["python"], packs["go"]
        renamed = tuple(dataclasses.replace(e, tool="pyright") if e.tool == "mypy" else e for e in python.toolkit)
        cases: dict[str, tuple[dict[str, StackPack], tuple[str, ...], str]] = {
            "added tool": (packs | {"python": dataclasses.replace(python, toolkit=(
                *python.toolkit, StackToolkitEntry("pyright", "static_check", None)))}, FORMAL_STARTER_STACKS,
                "static_check/python: README tools"),
            "renamed tool": (packs | {"python": dataclasses.replace(python, toolkit=renamed)}, FORMAL_STARTER_STACKS,
                             "static_check/python: README tools"),
            "removed kind": (packs | {"go": dataclasses.replace(go, toolkit=tuple(
                e for e in go.toolkit if e.kind != "mutation"))}, FORMAL_STARTER_STACKS, "mutation/go: README tools"),
            "stack lost its toolkit": (packs | {"go": dataclasses.replace(go, toolkit=())}, FORMAL_STARTER_STACKS,
                                       "columns ['python', 'js_ts', 'go', 'rust'] != "),
            "stack gained a toolkit": (packs | {"ruby": dataclasses.replace(packs["ruby"], toolkit=(
                StackToolkitEntry("rubocop", "static_check", None),))}, FORMAL_STARTER_STACKS,
                "Adopt-First fallback line"),
            "new formal starter": (packs, (*FORMAL_STARTER_STACKS, "jvm"), "formal starter stacks without a column"),
        }
        for name, (mutated, formal, expected) in cases.items():
            with self.subTest(name):
                self.assert_fails(self.errors(self.doc, mutated, formal), expected)
        sdk_cases = {
            "dropped SDK": (tuple(s for s in FEATURE_FLAG_SDKS if (s.name, s.stack) != ("growthbook", "go")),
                            "feature flag SDKs go: README"),
            "added SDK": ((*FEATURE_FLAG_SDKS, FeatureFlagSdk("growthbook", "rust", ("growthbook-rust",))),
                          "feature flag SDKs rust: README"),
            "new SDK stack": ((*FEATURE_FLAG_SDKS, FeatureFlagSdk("flagsmith", "jvm", ("flagsmith-java",))),
                              "feature flag SDK stacks without a column: ['jvm']"),
        }
        for name, (sdks, expected) in sdk_cases.items():
            with self.subTest(name):
                self.assert_fails(self.errors(self.doc, sdks=sdks), expected)

    def test_o11y_starter_stack_mutations_fail_parity(self) -> None:
        self.assertEqual(O11Y_STARTER_STACKS, ("python", "js_ts", "go", "rust"))
        for o11y, expected in (((*O11Y_STARTER_STACKS, "jvm"), "o11y starter stacks without a column: ['jvm']"),
                               (("python", "js_ts", "rust"), "o11y starter go: --stack ['go'] != []"),
                               (("python", "js_ts", "rust"), "o11y starter go: `otel_traces`")):
            with self.subTest(expected):
                self.assert_fails(self.errors(self.doc, o11y=o11y), expected)

    def test_vocabulary_and_capability_mutations_fail_parity(self) -> None:
        live = tracing_sdk_names()
        self.assertEqual(live, {"python": {"opentelemetry-python"}, "js_ts": {"opentelemetry-js"},
                                "go": {"opentelemetry-go"}, "rust": {"opentelemetry-rust"}})
        cases: dict[str, tuple[frozenset[str], dict[str, set[str]], str]] = {
            "o11y_check reserved again": (frozenset({"o11y_check"}), live, "labelled rows ["),
            "renamed sdk": (RESERVED_HOOK_KINDS, live | {"go": {"otel-go"}}, "o11y tracing go: README SDKs"),
            "added sdk": (RESERVED_HOOK_KINDS, live | {"python": {"opentelemetry-python", "openllmetry"}},
                          "o11y tracing python: README SDKs"),
            "removed sdk": (RESERVED_HOOK_KINDS, {k: v for k, v in live.items() if k != "rust"},
                            "o11y tracing rust: README SDKs ['opentelemetry-rust'] != tracing_sdks []"),
            "sdk without a column": (RESERVED_HOOK_KINDS, live | {"jvm": {"opentelemetry-java"}},
                                     "tracing_sdks stacks without a column: ['jvm']"),
        }
        for name, (reserved, tracing, expected) in cases.items():
            with self.subTest(name):
                self.assert_fails(self.errors(self.doc, reserved=reserved, tracing=tracing), expected)
        flag_row = next(line for line in self.doc.splitlines() if line.startswith("| Feature Flag Signals"))
        seams = self.doc.replace(flag_row, f"{flag_row}\n| Phase 2 seams (`o11y_check`) | Reserved | Reserved | Reserved | "
                                           "Reserved |")
        self.assertEqual(self.errors(seams, reserved=frozenset({"o11y_check"})), [])
        self.assert_fails(self.errors(seams), "Phase 2 seams ['o11y_check'] != []")

if __name__ == "__main__":
    unittest.main()
