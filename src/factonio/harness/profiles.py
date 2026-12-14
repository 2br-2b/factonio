"""Pure decision core for stack-agnostic harness scaffolding (Pure Core layer, zero I/O imports).

`harness/` (the I/O shell) pre-scans the repository and injects ``which``; this module only decides:
which stack profiles match, which verification capabilities are configured / installed, which ratcheted
schema-v2 hooks to scaffold, and the Python architecture baseline (ADP cycles, Pure Core I/O imports and
SDP violations) that lets a legacy repo pass `harness init --prove` while any NEW violation fails.

This module is the facade of the stdlib-only `profiles_parts/` (`manifest_scan`, `manifest_deps`, `arch_baseline`,
`scaffold_rows`) and re-exports every public name they define. It keeps everything reading `STACK_PACK_REGISTRY`
or another Foundation registry (a part importing anything would be less stable than this facade) and every name
callers patch on this module (`_yaml_loader`, `MAX_CI_EXPANDED`, `_starter_report`, `_go_hooks`, ...).
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Optional

from ..foundation.registries import (
    CAPABILITY_CATEGORIES, HOOK_KINDS, QUINT_RUN_COMMAND, REPORT_PARSER_REGISTRY, STACK_PACK_REGISTRY, StackPack,
    merge_stack_pack_metadata as merge_stack_pack_metadata, token_stack_ids, validate_report_config,
)
from .profiles_parts.manifest_scan import (
    MAX_SCRIPT_DEPTH, ci_commands, clean_patterns, defaults_run, extend_unique, gha_scope, gha_steps,
    gitlab_before_script_safe, gitlab_context_safe, gitlab_scripts, go_path, gradle_module_dir, gradle_remapped_dirs,
    gradle_skip_end, joined_lines, mask_gradle_strings, partition_patterns, posix_quote, quote_after,
    requires_go_module, safe_continuation, safe_subdir, sanitize_pattern, script_lines, script_text, shell_commands,
    strip_go_comment, strip_gradle_comments, yaml_block_items, yaml_comment_only, yaml_flow_items, yaml_quoted,
    yaml_scalar, CI_VERIFY_RE as CI_VERIFY_RE, MAX_PATTERN_LEN as MAX_PATTERN_LEN,
    MAX_PATTERN_WILDCARDS as MAX_PATTERN_WILDCARDS, MAX_WORKSPACE_LINES as MAX_WORKSPACE_LINES,
    MAX_WORKSPACE_PATTERNS as MAX_WORKSPACE_PATTERNS, go_direct_requires as go_direct_requires,
    parse_cargo_workspaces as parse_cargo_workspaces, parse_go_work_uses as parse_go_work_uses,
    parse_gradle_settings_includes as parse_gradle_settings_includes,
    parse_package_json_workspaces as parse_package_json_workspaces,
    parse_pnpm_workspace_yaml as parse_pnpm_workspace_yaml, scoped_command_body as scoped_command_body,
    scoped_directory as scoped_directory,
)
from .profiles_parts.manifest_deps import (
    Commands, LOCKFILES, MAVEN, STACK_COMMANDS, VENDOR_DIRS, cap_entry, cargo_declares, cargo_uses_kani,
    declares_dependency, dependency_names, dig, doc_text, has_key, is_project_dir, jvm_gradle_runner, manifest_names,
    next_pages_route, node_dependency_tables, python_dependency_tables, strings, svelte_route, url, uses_bun,
    CARGO_TARGET_ENV as CARGO_TARGET_ENV, GO_CACHE_ENV as GO_CACHE_ENV, GRADLE_MARKERS as GRADLE_MARKERS,
    LARGE_NPM_LOCKFILE_PACKAGES as LARGE_NPM_LOCKFILE_PACKAGES, MEMORY_FS_TYPES as MEMORY_FS_TYPES,
    NODE_LOCKFILES as NODE_LOCKFILES, NODE_MANAGERS as NODE_MANAGERS, PLAYWRIGHT_CACHE_ENV as PLAYWRIGHT_CACHE_ENV,
    PYTHON_SETUP_LOCKFILES as PYTHON_SETUP_LOCKFILES, SCCACHE_ENV as SCCACHE_ENV,
    STATIC_STORAGE_ADVISORIES as STATIC_STORAGE_ADVISORIES, STORAGE_ADVISORY_CODES as STORAGE_ADVISORY_CODES,
    STORAGE_ADVISORY_TEXT as STORAGE_ADVISORY_TEXT, UV_CACHE_ENV as UV_CACHE_ENV,
    cargo_config_sets_wrapper as cargo_config_sets_wrapper, cargo_dependency_names as cargo_dependency_names,
    cargo_target_dir_mode as cargo_target_dir_mode, dep_cache_plan_state as dep_cache_plan_state,
    detect_node_package_manager as detect_node_package_manager,
    detect_python_setup_command as detect_python_setup_command, discover_file_routes as discover_file_routes,
    lockfile_package_count as lockfile_package_count, memory_backed_mount as memory_backed_mount,
    node_script_command as node_script_command, node_setup_command as node_setup_command,
    python_source_paths as python_source_paths, runs_npm_install as runs_npm_install,
    sets_rustc_wrapper as sets_rustc_wrapper, static_storage_advisories as static_storage_advisories,
    storage_advisories as storage_advisories, uses_playwright as uses_playwright,
    uv_install_steps as uv_install_steps,
)
from .profiles_parts.arch_baseline import (
    ARCHITECTURE_CHECK, ARCHITECTURE_COMMAND, ARCHITECTURE_SARIF, ARCHITECTURE_TEST, cycles, from_targets, imports,
    is_pure_core, module_of, plan_python_architecture, resolve, ARCHITECTURE_BASELINE as ARCHITECTURE_BASELINE,
    compute_python_architecture_baseline as compute_python_architecture_baseline,
    DEFAULT_IO_IMPORTS as DEFAULT_IO_IMPORTS, PURE_CORE_NAMES as PURE_CORE_NAMES, sdp_violations as sdp_violations,
)
from .profiles_parts.scaffold_rows import (
    CAPABILITY_ALTERNATIVES, CODE_HEALTH_DEFAULTS, COMMAND_KINDS, CapabilitySpec, GOLANGCI_CONFIGS, GRADLE_SETTINGS,
    JSCPD, JVM_BUILD, KNOWN_VIOLATIONS, MAX_CI_LINES, MAX_POLYGLOT_DIRS, MUTATION_CHECK, MUTATION_DEFAULTS,
    MUTATION_MANIFEST, NODE_TEST_COMMANDS, NON_TOOLKIT_CAPABILITY_CATEGORIES, REPORT_DIR, RUST_COVERAGE,
    RUST_WORKSPACE_HINT, STACK_DOC_NAMES, cap_ready, capability, ci_lines, declares, dir_markers, dir_names,
    glob_match, has_text, just_recipe, mentions, node_installs, path_matches, pep503, placeholder, plan_starter,
    validate_starter_name, classify_hook_references as classify_hook_references, GO_STARTERS as GO_STARTERS, JS_STARTERS as JS_STARTERS,
    MAX_WORKSPACE_PACKAGES as MAX_WORKSPACE_PACKAGES, PYTHON_STARTERS as PYTHON_STARTERS,
    RESERVED_STARTER_NAMES as RESERVED_STARTER_NAMES, RUST_STARTERS as RUST_STARTERS,
    STACK_STARTERS as STACK_STARTERS, STARTER_NAME_RE as STARTER_NAME_RE, TEST_DIR_MARKERS as TEST_DIR_MARKERS,
    discover_workspace_packages as discover_workspace_packages, extract_justfile_targets as extract_justfile_targets,
)


# Stack profiles are the checked-in `StackPack` records in `STACK_PACK_REGISTRY` (registration order).
StackProfile = StackPack


def stack_packs() -> tuple[StackPack, ...]:
    """Every registered `StackPack` in registration order; fails closed when none is registered yet."""
    packs = tuple(pack for _, pack in STACK_PACK_REGISTRY.items())
    if not packs:
        raise RuntimeError("STACK_PACK_REGISTRY is empty: adapters.register_builtin_adapters() has not run")
    return packs


def optional_hook_stacks() -> tuple[str, ...]:
    """Ids of the stacks whose pack scaffolds always-optional native `default_hooks`."""
    return tuple(p.id for p in stack_packs() if p.optional_hooks)


def __getattr__(name: str) -> Any:
    """Registry-derived legacy constants, computed on access so they always reflect `STACK_PACK_REGISTRY`."""
    if name == "STACK_PROFILES":
        return stack_packs()
    if name == "OPTIONAL_HOOK_STACKS":
        return optional_hook_stacks()
    if name == "_OPTIONAL_STACK_HOOKS":
        return _optional_stack_hook_rows()
    if name == "_MUTATION_TEMPLATES":
        return _mutation_templates()
    if name in _LEGACY_PRIVATE_NAMES:
        return _LEGACY_PRIVATE_NAMES[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


CAPABILITY_SPECS: tuple[CapabilitySpec, ...] = (
    CapabilitySpec("typecheckers", "mypy", "python", "mypy", "uvx mypy", ("mypy.ini", ".mypy.ini"), ("mypy",),
                   has_key("pyproject", "tool", "mypy")),
    CapabilitySpec("typecheckers", "pyright", "python", "pyright", "npx --yes pyright", ("pyrightconfig.json",),
                   ("pyright",), has_key("pyproject", "tool", "pyright")),
    CapabilitySpec("typecheckers", "tsc", "js_ts", "tsc", "npx --no-install tsc --noEmit", ("tsconfig.json",),
                   ("typescript",), installs=node_installs("typescript", "tsc")),
    CapabilitySpec("typecheckers", "go-vet", "go", "go", "go vet ./...", ("go.mod", "go.work")),
    CapabilitySpec("typecheckers", "cargo-clippy", "rust", "cargo", "cargo clippy --all-targets -- -D warnings",
                   ("clippy.toml", ".clippy.toml"), probe=has_key("cargo_toml", "lints", "clippy")),
    CapabilitySpec("typecheckers", "cargo-check", "rust", "cargo", "cargo check --all-targets", ("Cargo.toml",)),
    CapabilitySpec("db_schemas", "sql-migrations", "any", patterns=("migrations/*.sql", "db/migrations/", "sql/")),
    CapabilitySpec("db_schemas", "prisma", "any", "prisma", "npx --no-install prisma validate",
                   ("prisma/schema.prisma",), ("prisma", "@prisma/client"), installs=node_installs("prisma", "prisma")),
    CapabilitySpec("db_schemas", "alembic", "python", "alembic", "alembic check", ("alembic.ini", "alembic/"),
                   ("alembic",)),
    CapabilitySpec("db_schemas", "supabase", "any", "supabase", "supabase db lint", ("supabase/migrations/",)),
    CapabilitySpec("architecture_linters", "python-ast-invariants", "python", "python3", None,
                   (ARCHITECTURE_TEST, ARCHITECTURE_CHECK)),
    CapabilitySpec("architecture_linters", "import-linter", "python", "lint-imports", "lint-imports",
                   (".importlinter",), ("import-linter",), has_key("pyproject", "tool", "importlinter")),
    CapabilitySpec("architecture_linters", "dependency-cruiser", "js_ts", "depcruise", None,
                   (".dependency-cruiser.js", ".dependency-cruiser.cjs", ".dependency-cruiser.mjs",
                    ".dependency-cruiser.json"), ("dependency-cruiser",),
                   installs=node_installs("dependency-cruiser", "depcruise")),
    CapabilitySpec("architecture_linters", "depguard", "go", "golangci-lint", "golangci-lint run --new-from-rev=HEAD",
                   probe=has_text("golangci", "depguard")),
    CapabilitySpec("architecture_linters", "rust-workspace", "rust", "cargo", "cargo check --workspace",
                   probe=has_key("cargo_toml", "workspace")),
    CapabilitySpec("architecture_linters", "go-arch-lint", "go", "go-arch-lint", "go-arch-lint check",
                   (".go-arch-lint.yml", ".go-arch-lint.yaml")),
    # No config file: cargo-modules' acyclic check is only ever listed as installed, never adopted.
    CapabilitySpec("architecture_linters", "cargo-modules", "rust", "cargo-modules",
                   "cargo modules dependencies --lib --acyclic"),
    CapabilitySpec("property_frameworks", "hypothesis", "python", "uv", None, deps=("hypothesis",)),
    CapabilitySpec("property_frameworks", "fast-check", "js_ts", None, "npm test", deps=("fast-check",),
                   installs=node_installs("fast-check")),
    CapabilitySpec("property_frameworks", "proptest", "rust", "cargo", "cargo test", deps=("proptest",)),
    CapabilitySpec("property_frameworks", "go-fuzz", "go", "go", "go test -run '^Fuzz' ./...",
                   probe=lambda m: bool(m.get("go_fuzz"))),
    CapabilitySpec("property_frameworks", "rapid", "go", "go", "go test ./...", probe=has_text("go_mod", "pgregory.net/rapid")),
    CapabilitySpec("code_health_tools", "jscpd", "any", "jscpd", f"{JSCPD} --silent .", (".jscpd.json",), ("jscpd",),
                   installs=node_installs("jscpd", "jscpd")),
    CapabilitySpec("code_health_tools", "python-code-health", "python", "python3", "python3 tools/code_health_check.py",
                   ("tools/code_health_check.py",)),
    CapabilitySpec("formal_verifiers", "quint", "any", "quint", QUINT_RUN_COMMAND, ("*.qnt",), ("@informalsystems/quint",),
                   installs=node_installs("@informalsystems/quint", "quint")),
    CapabilitySpec("formal_verifiers", "tlc", "any", "tlc", "tlc", ("*.tla",)),
    CapabilitySpec("formal_verifiers", "kani", "rust", "cargo-kani", "env RUSTC_WRAPPER= cargo kani",
                   probe=cargo_uses_kani),
    CapabilitySpec("formal_verifiers", "lean4", "any", "lake", "lake build",
                   ("lakefile.lean", "lakefile.toml", "lean-toolchain")),
    CapabilitySpec("formal_verifiers", "cbmc", "any", "cbmc", "cbmc --unwinding-assertions",
                   (".cbmc.json", "cbmc.json", "proofs/cbmc/", "cbmc/")),
    CapabilitySpec("mutation_tools", "python-mutation-check", "python", "python3", f"python3 {MUTATION_CHECK}",
                   (MUTATION_CHECK,)),
    CapabilitySpec("mutation_tools", "mutmut", "python", "mutmut", "mutmut run", (".mutmut.toml",), ("mutmut",),
                   has_key("pyproject", "tool", "mutmut")),
    CapabilitySpec("mutation_tools", "stryker", "js_ts", "stryker", "npx --no-install stryker run",
                   tuple(f"stryker.{c}.{e}" for c in ("conf", "config") for e in ("js", "mjs", "cjs", "json")),
                   ("@stryker-mutator/core",), installs=node_installs("@stryker-mutator/core", "stryker")),
    CapabilitySpec("mutation_tools", "gremlins", "go", "gremlins", "gremlins unleash", (".gremlins.yaml", ".gremlins.yml")),
    CapabilitySpec("mutation_tools", "cargo-mutants", "rust", "cargo-mutants", "cargo mutants --in-place",
                   (".cargo/mutants.toml", "mutants.toml")),
    CapabilitySpec("linters", "ruff", "python", "ruff", "uvx ruff check .", ("ruff.toml", ".ruff.toml"), ("ruff",),
                   has_key("pyproject", "tool", "ruff")),
    CapabilitySpec("linters", "oxlint", "js_ts", "oxlint", "npx --no-install oxlint", (".oxlintrc.json",), ("oxlint",),
                   installs=node_installs("oxlint", "oxlint")),
    CapabilitySpec("linters", "golangci-lint", "go", "golangci-lint", "golangci-lint run", GOLANGCI_CONFIGS),
    CapabilitySpec("linters", "clippy-sarif", "rust", "clippy-sarif"),
    CapabilitySpec("typecheckers", "tsrs", "js_ts", "tsrs", "npx --no-install tsrs --noEmit", deps=("tsrs",),
                   installs=node_installs("tsrs", "tsrs")),
    CapabilitySpec("test_runners", "pytest", "python", "pytest", "python3 -m pytest",
                   ("pytest.ini", "conftest.py", "tests/conftest.py"), ("pytest",), has_key("pyproject", "tool", "pytest")),
    CapabilitySpec("test_runners", "coverage-py", "python", "coverage", patterns=(".coveragerc",),
                   deps=("coverage", "pytest-cov"), probe=has_key("pyproject", "tool", "coverage")),
    CapabilitySpec("test_runners", "vitest", "js_ts", "vitest",
                   patterns=("vitest.config.ts", "vitest.config.mts", "vitest.config.js", "vitest.config.mjs"),
                   deps=("vitest",), installs=node_installs("vitest", "vitest")),
    CapabilitySpec("test_runners", "bun-test", "js_ts", "bun", patterns=("bunfig.toml",),
                   probe=lambda m: "bun test" in str(dig(m.get("package_json"), "scripts", "test") or "")),
    CapabilitySpec("test_runners", "gotestsum", "go", "gotestsum"),
    CapabilitySpec("test_runners", "gcov2lcov", "go", "gcov2lcov"),
    CapabilitySpec("test_runners", "cargo-llvm-cov", "rust", "cargo-llvm-cov"),
    CapabilitySpec("architecture_linters", "cargo-deny", "rust", "cargo-deny", "cargo deny check",
                   ("deny.toml", ".deny.toml", ".cargo/deny.toml", ".config/deny.toml")),
    CapabilitySpec("code_health_tools", "gocyclo", "go", "golangci-lint", probe=has_text("golangci", "gocyclo")),
    # Optional-hook stacks: same categories; every hook scaffolded from them stays optional.
    CapabilitySpec("code_health_tools", "spotbugs", "jvm", "mvn", f"{MAVEN} spotbugs:check",
                   ("spotbugs-exclude.xml",), probe=declares(JVM_BUILD, "spotbugs"), gradle_task="spotbugsMain"),
    CapabilitySpec("code_health_tools", "checkstyle", "jvm", "mvn", f"{MAVEN} checkstyle:check",
                   ("checkstyle.xml", "config/checkstyle/checkstyle.xml"), probe=declares(JVM_BUILD, "checkstyle"),
                   gradle_task="checkstyleMain"),
    CapabilitySpec("code_health_tools", "ktlint", "jvm", "ktlint", "ktlint", probe=declares(JVM_BUILD, "ktlint")),
    CapabilitySpec("property_frameworks", "jqwik", "jvm", "mvn", f"{MAVEN} test", probe=declares(JVM_BUILD, "jqwik"),
                   gradle_task="test"),
    CapabilitySpec("mutation_tools", "pitest", "jvm", "mvn", f"{MAVEN} org.pitest:pitest-maven:mutationCoverage",
                   probe=declares(JVM_BUILD, "pitest"), gradle_task="pitest"),
    CapabilitySpec("code_health_tools", "detekt", "jvm", "detekt",
                   "detekt --report sarif:build/reports/detekt/detekt.sarif", ("detekt.yml", "config/detekt/detekt.yml"),
                   probe=declares(JVM_BUILD, "detekt"), gradle_task="detekt"),
    CapabilitySpec("code_health_tools", "ktlint-gradle", "jvm",
                   probe=declares(JVM_BUILD, "org.jlleitschuh.gradle.ktlint"),
                   gradle_task="ktlintCheck"),
    CapabilitySpec("code_health_tools", "spotless", "jvm", "mvn", f"{MAVEN} spotless:check",
                   probe=declares(JVM_BUILD, "spotless"), gradle_task="spotlessCheck"),
    CapabilitySpec("architecture_linters", "konsist", "jvm", "mvn", f"{MAVEN} test",
                   probe=declares(JVM_BUILD, "konsist"), gradle_task="test"),
    CapabilitySpec("architecture_linters", "archunit", "jvm", "mvn", f"{MAVEN} test",
                   probe=declares(JVM_BUILD, "archunit"), gradle_task="test"),
    CapabilitySpec("architecture_linters", "netarchtest", "dotnet", "dotnet", "dotnet test",
                   probe=declares(("dotnet_proj",), "NetArchTest.Rules")),
    CapabilitySpec("architecture_linters", "archunitnet", "dotnet", "dotnet", "dotnet test",
                   probe=declares(("dotnet_proj",), "TngTech.ArchUnitNET")),
    CapabilitySpec("architecture_linters", "deptrac", "php", "deptrac", "vendor/bin/deptrac analyse",
                   ("deptrac.yaml", "deptrac.yml", "depfile.yaml"),
                   ("qossmic/deptrac", "qossmic/deptrac-shim", "deptrac/deptrac"), installs=("vendor/bin/deptrac",)),
    CapabilitySpec("architecture_linters", "phpat", "php", "phpstan", "vendor/bin/phpstan analyse", deps=("phpat/phpat",),
                   installs=("vendor/bin/phpstan",)),
    CapabilitySpec("architecture_linters", "packwerk", "ruby", "packwerk", "bundle exec packwerk check",
                   ("packwerk.yml",), probe=mentions(("gemfile",), "packwerk")),
    CapabilitySpec("architecture_linters", "boundary", "elixir", "mix", "mix compile --warnings-as-errors",
                   probe=declares(("mix_exs",), ":boundary")),
    CapabilitySpec("property_frameworks", "kotest-property", "jvm", "mvn", f"{MAVEN} test",
                   probe=declares(JVM_BUILD, "kotest-property"), gradle_task="test"),
    CapabilitySpec("code_health_tools", "dotnet-format", "dotnet", "dotnet", "dotnet format --verify-no-changes",
                   (".editorconfig",)),
    CapabilitySpec("property_frameworks", "fscheck", "dotnet", "dotnet", "dotnet test",
                   probe=mentions(("dotnet_proj",), "fscheck")),
    CapabilitySpec("mutation_tools", "stryker-net", "dotnet", "dotnet-stryker", "dotnet stryker",
                   ("stryker-config.json",), probe=mentions(("dotnet_tools",), "dotnet-stryker")),
    CapabilitySpec("code_health_tools", "rubocop", "ruby", "rubocop", "bundle exec rubocop", (".rubocop.yml",),
                   probe=mentions(("gemfile",), "rubocop")),
    CapabilitySpec("typecheckers", "phpstan", "php", "phpstan", "vendor/bin/phpstan analyse",
                   ("phpstan.neon", "phpstan.neon.dist", "phpstan.dist.neon"), ("phpstan/phpstan",),
                   installs=("vendor/bin/phpstan",)),
    CapabilitySpec("typecheckers", "psalm", "php", "psalm", "vendor/bin/psalm", ("psalm.xml", "psalm.xml.dist"),
                   ("vimeo/psalm",), installs=("vendor/bin/psalm",)),
    CapabilitySpec("mutation_tools", "infection", "php", "infection", "vendor/bin/infection",
                   ("infection.json", "infection.json5", "infection.json.dist", "infection.json5.dist"),
                   ("infection/infection",), installs=("vendor/bin/infection",)),
    CapabilitySpec("typecheckers", "dialyzer", "elixir", "mix", "mix dialyzer", probe=mentions(("mix_exs",), "dialyxir")),
    CapabilitySpec("code_health_tools", "credo", "elixir", "mix", "mix credo --strict", (".credo.exs",),
                   probe=mentions(("mix_exs",), ":credo")),
    CapabilitySpec("code_health_tools", "clang-tidy", "cpp", "clang-tidy", "run-clang-tidy -p build", (".clang-tidy",)),
    CapabilitySpec("code_health_tools", "cppcheck", "cpp", "cppcheck", "cppcheck --error-exitcode=1 --quiet .",
                   (".cppcheck", "cppcheck.cfg")),
    CapabilitySpec("test_runners", "maven-surefire", "jvm", "mvn", f"{MAVEN} test", ("pom.xml",), gradle_task="test"),
    CapabilitySpec("test_runners", "gradle-test", "jvm", "gradle", "gradle test",
                   ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"), gradle_task="test"),
    CapabilitySpec("test_runners", "dotnet-test", "dotnet", "dotnet", "dotnet test",
                   probe=declares(("dotnet_proj",), "Microsoft.NET.Test.Sdk")),
    CapabilitySpec("test_runners", "phpunit", "php", "phpunit", "vendor/bin/phpunit", ("phpunit.xml", "phpunit.xml.dist"),
                   ("phpunit/phpunit",), installs=("vendor/bin/phpunit",)),
    CapabilitySpec("test_runners", "rspec", "ruby", "rspec", "bundle exec rspec", (".rspec", "spec/spec_helper.rb"),
                   probe=mentions(("gemfile",), "rspec")),
    CapabilitySpec("test_runners", "minitest", "ruby", "rake", "bundle exec rake test", ("test/test_helper.rb",),
                   probe=mentions(("gemfile",), "minitest")),
    CapabilitySpec("test_runners", "exunit", "elixir", "mix", "mix test", ("test/test_helper.exs",)),
    CapabilitySpec("test_runners", "ctest", "cpp", "ctest", "ctest --test-dir build --output-on-failure",
                   ("CMakeLists.txt",)),
    CapabilitySpec("tracing_sdks", "opentelemetry-python", "python", probe=declares_dependency(
        python_dependency_tables, "opentelemetry-api", "opentelemetry-sdk", "opentelemetry-distro", normalize=pep503)),
    CapabilitySpec("tracing_sdks", "opentelemetry-js", "js_ts", probe=declares_dependency(
        node_dependency_tables, "@opentelemetry/api", "@opentelemetry/sdk-node", "@opentelemetry/sdk-trace-base",
        "@opentelemetry/sdk-trace-node", "@opentelemetry/sdk-trace-web")),
    CapabilitySpec("tracing_sdks", "opentelemetry-go", "go", probe=requires_go_module("go.opentelemetry.io/otel")),
    CapabilitySpec("tracing_sdks", "opentelemetry-rust", "rust",
                   probe=cargo_declares("opentelemetry", "opentelemetry_sdk", "tracing-opentelemetry")),
)


LOCAL_INSTALL_PATHS: tuple[str, ...] = tuple(sorted({p for spec in CAPABILITY_SPECS for p in spec.installs}))


_GRADLE_TASKS: dict[str, str] = {spec.name: spec.gradle_task for spec in CAPABILITY_SPECS if spec.gradle_task}


def matched_manifests(profile: StackPack, names: Iterable[str]) -> list[str]:
    """Sorted ``names`` that are a manifest of ``profile`` (``*.ext`` patterns match by suffix)."""
    exact = {m for m in profile.manifests if not m.startswith("*")}
    suffixes = tuple(m[1:] for m in profile.manifests if m.startswith("*"))
    return sorted(n for n in names if n in exact or (n.endswith(suffixes) and n not in suffixes))


def detect_stack_profiles(stack: Iterable[str], file_set: set[str]) -> list[str]:
    """Matched profile ids in `stack_packs` order, or ``["generic"]`` when none match: a stack token, a root
    manifest (``*.sln`` style patterns included) or one in a 1-level project subdirectory (`manifest_names`)."""
    tokens = set(stack)
    names = set().union(*manifest_names(file_set).values())
    matched = [
        p.id for p in stack_packs()
        if p.id != "generic" and (tokens & set(p.stack_tokens) or matched_manifests(p, names))
    ]
    return matched or ["generic"]


def detect_capabilities(
    file_set: set[str],
    *,
    manifests: Mapping[str, Any],
    stack_profiles: list[str],
    which: Callable[[str], Optional[str]],
    local_installs: Iterable[str] = (),
) -> dict[str, list[dict[str, Any]]]:
    """Verification capabilities for the matched stacks (``stack: any`` always applies), sorted by name.

    Only an entry that is configured in the repository or installed on ``PATH`` is listed. ``manifests`` holds
    pre-loaded ``pyproject`` / ``package_json`` / ``cargo_toml`` dicts and ``go_mod`` / ``golangci`` /
    ``requirements`` texts plus ``go_fuzz`` (Go test files declaring ``func Fuzz``); ``local_installs`` lists
    the `LOCAL_INSTALL_PATHS` present in the repository."""
    deps = dependency_names(manifests)
    local = set(local_installs)
    runner = jvm_gradle_runner(file_set)
    out: dict[str, list[dict[str, Any]]] = {c: [] for c in CAPABILITY_CATEGORIES}
    for spec in CAPABILITY_SPECS:
        if spec.stack != "any" and spec.stack not in stack_profiles:
            continue
        entry = capability(spec, file_set, manifests, deps, which, local, runner)
        if entry is not None:
            out[spec.category].append(entry)
    return {c: sorted(entries, key=lambda e: e["name"]) for c, entries in out.items()}


def stack_commands(stack_id: str, names: Iterable[str], docs: Optional[Mapping[str, Any]] = None) -> Commands:
    """``{setup, build, test, lint}`` commands of one stack profile for a directory holding ``names`` (plus its
    `dir_markers`; ``docs``: its pre-read `STACK_DOC_NAMES` by file name), or ``{}`` when no manifest of it is there."""
    profile = next((p for p in stack_packs() if p.id == stack_id), None)
    name_set = set(names)
    if profile is None or stack_id not in STACK_COMMANDS or not matched_manifests(profile, name_set):
        return {}
    raw = STACK_COMMANDS[stack_id](name_set, docs or {})
    return {kind: list(raw.get(kind) or []) for kind in COMMAND_KINDS}


def _subdir_entry(directory: str, names: set[str], root_stacks: set[str],
                  manifests: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    stacks = [p for p in stack_packs() if p.id != "generic" and matched_manifests(p, names)]
    # A Gradle module's `gradle.lockfile` belongs to the root build unless the directory is its own build.
    locks = names & LOCKFILES if names & GRADLE_SETTINGS else names & LOCKFILES - {"gradle.lockfile"}
    if not stacks or not ({p.id for p in stacks} - root_stacks or locks):
        return None
    docs = {name: manifests.get(f"{directory}/{name}") for name in STACK_DOC_NAMES}
    scoped: Commands = {kind: [] for kind in COMMAND_KINDS}
    for profile in stacks:
        for kind, commands in stack_commands(profile.id, names, docs).items():
            scoped[kind] += [f"cd {posix_quote(directory)} && {cmd}" for cmd in commands]
    found = sorted({f"{directory}/{m}" for p in stacks for m in matched_manifests(p, names)})
    return {"dir": directory, "stack_profiles": [p.id for p in stacks], "manifests": found, "commands": scoped}


def detect_subdir_polyglot(file_set: Iterable[str], workspaces: Iterable[str] = (),
                           subdir_manifests: Optional[Mapping[str, Any]] = None) -> list[dict[str, Any]]:
    """Split-folder subprojects (``backend/uv.lock`` + ``frontend/pnpm-lock.yaml``): every safe 1-level
    project directory or discovered workspace whose manifests / lockfiles add a stack absent at the root, or
    that carries its own lockfile, with ``cd <dir> && <cmd>`` scoped commands. Sorted by directory, capped at
    `MAX_POLYGLOT_DIRS`; unsafe directory names are skipped (fail closed)."""
    files = set(file_set)
    by_dir = manifest_names(files)
    root_names = by_dir.pop("")
    root_stacks = {p.id for p in stack_packs() if matched_manifests(p, root_names)}
    for ws in workspaces:
        safe = safe_subdir(ws)
        if safe is not None and safe not in by_dir:
            by_dir[safe] = dir_names(files, safe)
    out: list[dict[str, Any]] = []
    for directory in sorted(d for d in by_dir if safe_subdir(d) is not None):
        names = by_dir[directory] | dir_markers(files, directory)
        entry = _subdir_entry(directory, names, root_stacks, subdir_manifests or {})
        if entry is not None:
            out.append(entry)
    return out[:MAX_POLYGLOT_DIRS]


# ---------------------------------------------------------------------------
# Bounded CI command extraction (GitHub Actions `run:`, GitLab `script:` via a safe YAML load, justfile recipes)
# ---------------------------------------------------------------------------

MAX_CI_CHARS = 131_072


# Decoded size cap (every node counts 1 plus its length), so YAML aliases cannot amplify the bounded input.
MAX_CI_EXPANDED = 4 * MAX_CI_CHARS


def _yaml_loader() -> Optional[Callable[[str], Any]]:
    """The pure-Python ruamel safe loader the Hermes runtime ships, or None when it is not installed. Never its C
    loader: libyaml overflows the C stack on deeply nested input, where the pure loader raises RecursionError."""
    try:
        from ruamel.yaml import YAML
    except ImportError:
        return None
    return YAML(typ="safe", pure=True).load


def _expanded_size_ok(doc: Any) -> bool:
    """``doc`` decodes (aliases counted at every use) to at most `MAX_CI_EXPANDED`; iterative, so neither deep
    nesting nor a self-referencing alias can exhaust the stack."""
    stack, size = [doc], 0
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            node = [*node.keys(), *node.values()]
        size += 1 + (len(node) if isinstance(node, (list, str)) else 0)
        if size > MAX_CI_EXPANDED:
            return False
        if isinstance(node, list):
            stack.extend(node)
    return True


def _load_yaml_mapping(text: Any) -> Optional[dict[Any, Any]]:
    """The YAML mapping ``text`` decodes to, or None (fail closed) when it is not a string within `MAX_CI_CHARS` /
    `MAX_CI_LINES`, no YAML loader is installed, or it does not load as one bounded mapping."""
    if not isinstance(text, str) or len(text) > MAX_CI_CHARS or len(text.splitlines()) > MAX_CI_LINES:
        return None
    load = _yaml_loader()
    if load is None:
        return None
    try:
        doc = load(text)
    except Exception:  # untrusted text: any loader failure (YAMLError, RecursionError, ...) fails closed
        return None
    return doc if isinstance(doc, dict) and _expanded_size_ok(doc) else None


def extract_workflow_run_commands(text: Any) -> list[str]:
    """Unique GitHub Actions step ``run:`` commands in order from the safely loaded workflow (every YAML scalar style
    decoded by the loader), each scoped to its step / job / workflow ``working-directory``. A step whose scope is
    unsafe or whose ``shell`` is not ``bash`` / ``sh`` is skipped; unloadable or oversized YAML yields nothing."""
    doc = _load_yaml_mapping(text)
    return [] if doc is None else ci_commands(gha_steps(doc))


def extract_gitlab_ci_commands(text: Any) -> list[str]:
    """Unique ``.gitlab-ci.yml`` job ``script:`` commands in order from the safely loaded file (strings or nested
    string lists, every YAML scalar style decoded by the loader). Hidden ``.templates``, jobs with ``extends:`` and
    ``before_script:`` / ``after_script:`` are never extracted; an ``include:``, a ``before_script:`` outside the
    `_gitlab_before_script_safe` allowlist, or unloadable or oversized YAML yields nothing (fail closed)."""
    doc = _load_yaml_mapping(text)
    return ci_commands(gitlab_scripts(doc)) if doc is not None and gitlab_context_safe(doc) else []


# ---------------------------------------------------------------------------
# Toolkit metadata (schema-v4 `toolkit`, read by `harness init`)
# ---------------------------------------------------------------------------

def manifest_stack(stack: Iterable[str], stack_profiles: Iterable[str]) -> list[str]:
    """``stack`` plus the first ``stack_tokens`` entry of each matched non-generic pack in ``stack_profiles`` that
    ``stack`` does not select (a manifest-only match such as a lone ``tsconfig.json`` or ``uv.lock``), so the
    written manifest's ``stack`` selects every matched pack and its ``toolkit`` validates."""
    tokens = list(stack)
    selected = set(token_stack_ids(tokens))
    packs = (STACK_PACK_REGISTRY.get(s) for s in dict.fromkeys(stack_profiles) if s not in selected)
    return tokens + [pack.stack_tokens[0] for pack in packs if pack.stack_tokens]


def toolkit_metadata(profile: Mapping[str, Any]) -> dict[str, dict[str, list[str]]]:
    """The schema-v4 ``toolkit`` of a detected ``profile``: for each stack in ``stack_profiles`` whose pack declares
    a ``toolkit``, ``adopted`` = its configured capabilities (canonical or not) and ``recommended`` = its canonical
    pack tools not adopted; empty lists and stacks are omitted. `NON_TOOLKIT_CAPABILITY_CATEGORIES` (application
    libraries, not verification tools) are never adopted."""
    caps = [e for category, entries in (profile.get("capabilities") or {}).items()
            if category not in NON_TOOLKIT_CAPABILITY_CATEGORIES for e in entries]
    out: dict[str, dict[str, list[str]]] = {}
    for stack_id in profile.get("stack_profiles") or ():
        pack = STACK_PACK_REGISTRY.get(stack_id)
        if not pack.toolkit:
            continue
        adopted = sorted({str(e["name"]) for e in caps if e.get("stack") == stack_id and e.get("configured")})
        recommended = sorted({t.tool for t in pack.toolkit} - set(adopted))
        entry = {key: tools for key, tools in (("adopted", adopted), ("recommended", recommended)) if tools}
        if entry:
            out[stack_id] = entry
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# Hook scaffolding
# ---------------------------------------------------------------------------

def _starter_report(parser: str, path: str, kind: str) -> Optional[dict[str, str]]:
    """A starter hook's ``report`` object, only when ``parser`` is registered in this process; a registered parser
    rejecting ``path`` or ``kind`` raises instead of silently dropping the report."""
    if not REPORT_PARSER_REGISTRY.has(parser):
        return None
    report = {"parser": parser, "path": path}
    validate_report_config(report, hook_kind=kind)
    return report


def _hook(name: str, kind: str, command: str, ready: bool, description: str, **meta: Any) -> dict[str, Any]:
    if kind not in HOOK_KINDS:
        raise ValueError(f"unknown hook kind {kind!r}")
    return {"name": name, "kind": kind, "command": command, "optional": not ready, "description": description,
            **meta}


def _native(name: str, kind: str, command: str, configured: bool, description: str) -> dict[str, Any]:
    """An external native hook: always scaffolded ``optional`` (init never runs repo tools such as `npm test`);
    the repo owner promotes it to required once it passes (or is baselined) on this repository."""
    note = " Configured and installed here: make it required once it passes on this repository." if configured else ""
    return _hook(name, kind, command, False, description + note)


def _code_health_hook() -> dict[str, Any]:
    return _hook("code-health", "code_health",
                 f"{JSCPD} --min-lines 10 --min-tokens 70 --threshold 5 --silent --reporters console --gitignore .",
                 False, "DRY clone check template (wire in a CRAP / complexity checker to make it required).",
                 **CODE_HEALTH_DEFAULTS)


def _mutation_templates() -> dict[str, str]:
    """Stack -> fallback pack `mutation_template` when no mutation tool is configured (always scaffolded optional)."""
    return {p.id: p.mutation_template for p in stack_packs() if p.mutation_template}


def _mutation_hook(profile: Mapping[str, Any], files: set[str]) -> dict[str, Any]:
    """An optional `mutation` hook for the first configured mutation tool of the matched stacks (else the first
    stack's template): fresh init never runs an external mutator (decision d_4faa683498c2)."""
    stacks = list(profile.get("stack_profiles") or [])
    tools = [e for e in (profile.get("capabilities") or {}).get("mutation_tools") or [] if e.get("configured")]
    tools = [e for s in stacks for e in tools if e.get("stack") == s]
    meta = dict(MUTATION_DEFAULTS)
    if tools:
        command, ready = str(tools[0]["command"]), cap_ready(tools[0])
        if tools[0]["name"] == "python-mutation-check" and MUTATION_MANIFEST in files:
            meta["manifest_path"] = MUTATION_MANIFEST
    else:
        templates = _mutation_templates()
        runner = jvm_gradle_runner(files)
        if runner:
            templates["jvm"] = f"{runner} {_GRADLE_TASKS['pitest']}"
        command = next((templates[s] for s in stacks if s in templates), placeholder("mutation"))
        ready = False
    return _native("mutation", "mutation", command, ready,
                   "Differential mutation testing of changed code (kill-rate floor vs FACTONIO_BASE_REF).") | meta


def _python_hooks(profile: Mapping[str, Any], files: set[str], sources: Mapping[str, str],
                  template: Optional[str],
                  starter_texts: Mapping[str, str] = {}) -> tuple[list[dict[str, Any]], dict[str, str]]:
    planned: dict[str, str] = {}
    if ARCHITECTURE_TEST in files:
        arch = _hook("architecture", "architecture", f"python3 -m unittest {ARCHITECTURE_TEST} -v", True,
                     "Repository architecture invariants test.")
    else:
        if template is None:
            raise ValueError("src/factonio/harness/templates/python_architecture_invariants.py is required to scaffold a Python harness")
        plan_python_architecture(planned, sources, template)
        arch = _hook("architecture", "architecture", ARCHITECTURE_COMMAND, True,
                     "Ratcheted ADP (no new cycles) + Pure Core (no new I/O imports) + optional layers / forbidden "
                     "edges vs architecture_baseline.json, which may only shrink vs FACTONIO_BASE_REF (SARIF report).")
        report = _starter_report("sarif", ARCHITECTURE_SARIF, "architecture")
        if report:
            arch["report"] = report
    hypothesis = cap_entry(profile, "property_frameworks", "hypothesis")
    prop_files = sorted(f for f in files if f == "tests/property_tests.py"
                        or (f.startswith("tests/test_") and "propert" in f and f.endswith(".py")))
    if prop_files and cap_ready(hypothesis):
        prop = _native("property-tests", "property_test",
                       f"uv run --with hypothesis python3 -m unittest {' '.join(prop_files)} -v", True,
                       "Hypothesis property tests.")
    else:
        prop = _hook("property-tests", "property_test",
                     "uv run --with hypothesis python3 -m unittest discover -s tests -p 'test_*propert*.py'", False,
                     "Hypothesis property-test template (add tests/test_*properties*.py).")
    return [arch, prop, *_python_starter_hooks(profile, planned, starter_texts)], planned


def _python_starter_hooks(profile: Mapping[str, Any], planned: dict[str, str],
                          starter_texts: Mapping[str, str]) -> list[dict[str, Any]]:
    """`lint-python`, `typecheck-python`, `tests-python` and `code-health-python` (tests before the CRAP check that
    reads their coverage); the starter `code-health-python` plans `.factonio/crap_check.py`."""
    ruff, mypy = cap_entry(profile, "linters", "ruff"), cap_entry(profile, "typecheckers", "mypy")
    pytest, health = cap_entry(profile, "test_runners", "pytest"), cap_entry(profile, "code_health_tools", "python-code-health")
    out, mkdir = REPORT_DIR, f"mkdir -p {REPORT_DIR} && "
    lint = _native("lint-python", "static_check",
                   f"{mkdir}uvx ruff check --output-format sarif --output-file {out}/ruff.sarif .", cap_ready(ruff),
                   "ruff lint (SARIF).")
    typecheck = _native("typecheck-python", "static_check", "uvx mypy" if mypy.get("configured") else "uvx mypy .",
                        cap_ready(mypy), "mypy type check.")
    tests = _native("tests-python", "custom", f"{mkdir}rm -f {out}/coverage-python.json && python3 -m coverage run -m "
                    f"pytest --junitxml={out}/junit.xml && python3 -m coverage json -o {out}/coverage.json && "
                    f"cp {out}/coverage.json {out}/coverage-python.json", cap_ready(pytest),
                    "pytest under coverage.py (JUnit XML + coverage JSON).") | {"exclusive": True}
    if health.get("configured"):
        command = f"python3 tools/code_health_check.py --no-dry --json > {out}/code-health-python.json"
    else:
        crap = plan_starter(planned, starter_texts, "crap_check.py")
        command = (f"uvx ruff check --select C901 --config 'lint.mccabe.max-complexity=0' --output-format sarif "
                   f"--output-file {out}/complexity-python.sarif --exit-zero . && test -f {out}/coverage-python.json "
                   f"&& python3 {crap} --complexity {out}/complexity-python.sarif --coverage-json "
                   f"{out}/coverage-python.json --out {out}/code-health-python.json")
    code_health = _native("code-health-python", "code_health", mkdir + command, cap_ready(health),
                          "Changed-function CRAP (complexity x coverage) check.") | {"max_crap": 10,
                                                                                     "changed_only": True}
    for hook, parser, path in ((lint, "sarif", f"{out}/ruff.sarif"), (tests, "coverage_py", f"{out}/coverage.json"),
                               (code_health, "code_health", f"{out}/code-health-python.json")):
        report = _starter_report(parser, path, hook["kind"])
        if report:
            hook["report"] = report
    return [lint, typecheck, tests, code_health]


def _js_arch_hook(cruiser: Mapping[str, Any], files: set[str], planned: dict[str, str],
                  starter_texts: Mapping[str, str]) -> dict[str, Any]:
    """`architecture-js`: depcruise JSON converted by `depcruise_to_sarif.py` into the gated SARIF report (the
    converter fails on error-severity violations), then the known-violations ratchet when a baseline applies."""
    target = "src" if any(f.startswith("src/") for f in files) else "."
    # Declaring the dependency is not enough: the rules file must exist for depcruise to have anything to check.
    if cruiser.get("paths"):
        # `--ignore-known` takes an optional file operand: name it so the target directory is never consumed as one.
        known = f" --ignore-known {KNOWN_VIOLATIONS}" if KNOWN_VIOLATIONS in files else ""
        rules = f"--config {cruiser['paths'][0]}{known}"
        baseline = KNOWN_VIOLATIONS if known else None
    else:
        config = plan_starter(planned, starter_texts, "dependency-cruiser.cjs")
        baseline = plan_starter(planned, starter_texts, "dependency-cruiser-known-violations.json")
        rules = f"--config {config} --ignore-known {baseline}"
    converter = plan_starter(planned, starter_texts, "depcruise_to_sarif.py")
    raw, sarif = f"{REPORT_DIR}/depcruise.json", f"{REPORT_DIR}/architecture-js.sarif"
    command = (f"mkdir -p {REPORT_DIR} && npx --no-install depcruise {rules} --output-type json {target} > {raw} "
               f"&& python3 {converter} {raw} {sarif}")
    if baseline:
        command += f" && python3 {plan_starter(planned, starter_texts, 'baseline_ratchet.py')} {baseline}"
    arch = _native("architecture-js", "architecture", command, cap_ready(cruiser) and bool(cruiser.get("paths")),
                   "dependency-cruiser rules (ratcheted by the known-violations baseline).")
    report = _starter_report("sarif", sarif, "architecture")
    if report:
        arch["report"] = report
    return arch


def _js_hooks(profile: Mapping[str, Any], files: set[str],
              starter_texts: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    planned: dict[str, str] = {}
    out = "build/factonio"
    mkdir = f"mkdir -p {out} && "
    oxlint = cap_entry(profile, "linters", "oxlint")
    lint_config = "" if oxlint.get("configured") else f" -c {plan_starter(planned, starter_texts, 'oxlintrc.json')}"
    lint = _native("lint-js", "static_check",
                   f"{mkdir}npx --no-install oxlint{lint_config} --type-aware --type-check -f sarif > {out}/oxlint.sarif",
                   cap_ready(oxlint), "oxlint lint and type-aware diagnostics as SARIF.")
    tsrs = cap_entry(profile, "typecheckers", "tsrs")
    typecheck = _native("typecheck-js", "static_check", "npx --no-install tsrs --noEmit", cap_ready(tsrs),
                        "TypeScript type check with tsrs.")
    if uses_bun(profile):
        runner = cap_entry(profile, "test_runners", "bun-test")
        test_cmd = (f"bun test --coverage --coverage-reporter=lcov --coverage-dir={out}/coverage "
                    f"--reporter=junit --reporter-outfile={out}/junit.xml")
    else:
        runner = cap_entry(profile, "test_runners", "vitest")
        test_cmd = (f"npx --no-install vitest run --coverage.enabled --coverage.reporter=lcov "
                    f"--coverage.reportsDirectory={out}/coverage --reporter=default --reporter=junit "
                    f"--outputFile.junit={out}/junit.xml")
    tests_js = _native("tests-js", "custom",
                       f"{mkdir}rm -f {out}/coverage-js.info && {test_cmd} && cp {out}/coverage/lcov.info "
                       f"{out}/coverage-js.info", cap_ready(runner),
                       "Tests with lcov coverage and a JUnit report (feeds code-health-js).") | {"exclusive": True}
    complexity = plan_starter(planned, starter_texts, "oxlint-complexity.json")
    crap = plan_starter(planned, starter_texts, "crap_check.py")
    health = _native("code-health-js", "code_health",
                     f"{mkdir}npx --no-install oxlint -c {complexity} -f sarif > {out}/complexity-js.sarif && "
                     f"test -f {out}/coverage-js.info && python3 {crap} --complexity {out}/complexity-js.sarif "
                     f"--lcov {out}/coverage-js.info --out {out}/code-health-js.json",
                     cap_ready(oxlint), "Changed-function CRAP from oxlint complexity and tests-js lcov coverage.") | {
        "max_crap": CODE_HEALTH_DEFAULTS["max_crap"], "changed_only": True}
    for hook, report in ((lint, _starter_report("sarif", f"{out}/oxlint.sarif", "static_check")),
                         (tests_js, _starter_report("lcov", f"{out}/coverage/lcov.info", "custom")),
                         (health, _starter_report("code_health", f"{out}/code-health-js.json", "code_health"))):
        if report:
            hook["report"] = report
    arch = _js_arch_hook(cap_entry(profile, "architecture_linters", "dependency-cruiser"), files, planned, starter_texts)
    fast_check = cap_entry(profile, "property_frameworks", "fast-check")
    tests = (profile.get("commands") or {}).get("test") or []
    test_script = next((c for c in tests if c in NODE_TEST_COMMANDS), None)
    prop = _native("property-tests-js", "property_test", test_script or "npm test",
                   cap_ready(fast_check) and bool(test_script), "fast-check properties run by the package test script.")
    return [lint, typecheck, tests_js, health, arch, prop], planned


def _go_hooks(profile: Mapping[str, Any],
              starter_texts: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    vet = cap_entry(profile, "typecheckers", "go-vet")
    golangci = cap_entry(profile, "linters", "golangci-lint")
    depguard = cap_entry(profile, "architecture_linters", "depguard")
    fuzz = cap_entry(profile, "property_frameworks", "go-fuzz")
    rapid = cap_entry(profile, "property_frameworks", "rapid")
    go_ready = cap_ready(fuzz) or cap_ready(rapid)
    lint_installed = bool(golangci.get("installed"))
    tests_installed = all(cap_entry(profile, "test_runners", n).get("installed") for n in ("gotestsum", "gcov2lcov"))
    planned: dict[str, str] = {}
    mkdir, base, out = "mkdir -p build/factonio && ", '"${FACTONIO_BASE_REF:-HEAD}"', "build/factonio"
    starter = ""
    if not (golangci.get("configured") and depguard.get("configured")):
        starter = f"--config {plan_starter(planned, starter_texts, 'golangci.yml')} "
    lint_config = "" if golangci.get("configured") else starter
    arch_config = "" if depguard.get("configured") else starter
    complexity = plan_starter(planned, starter_texts, "golangci-complexity.yml")
    crap = plan_starter(planned, starter_texts, "crap_check.py")
    lint = _native("lint-go", "static_check",
                   f"{mkdir}golangci-lint run {lint_config}--new-from-rev={base} --output.sarif.path={out}/golangci.sarif"
                   " ./...", lint_installed, "golangci-lint, new issues only (ratcheted against FACTONIO_BASE_REF).")
    arch = _native("architecture-go", "architecture",
                   f"{mkdir}golangci-lint run {arch_config}--enable-only depguard --new-from-rev={base} "
                   f"--output.sarif.path={out}/depguard.sarif ./...",
                   lint_installed, "depguard import rules, new issues only (ratcheted against FACTONIO_BASE_REF).")
    tests = _native("tests-go", "custom",
                    f"{mkdir}rm -f {out}/coverage-go.info && gotestsum --junitfile {out}/junit.xml -- "
                    f"-coverprofile={out}/coverage.out ./... && gcov2lcov -infile={out}/coverage.out "
                    f"-outfile={out}/lcov.info && cp {out}/lcov.info {out}/coverage-go.info",
                    tests_installed, "Go tests with JUnit plus lcov coverage (read by code-health-go).")
    health = _native("code-health-go", "code_health",
                     f"{mkdir}golangci-lint run --config {complexity} --issues-exit-code=0 "
                     f"--output.sarif.path={out}/complexity-go.sarif ./... && test -f {out}/coverage-go.info && "
                     f"python3 {crap} --complexity {out}/complexity-go.sarif --lcov {out}/coverage-go.info "
                     f"--out {out}/code-health-go.json",
                     lint_installed, "Changed-function CRAP from gocyclo complexity and tests-go lcov coverage.")
    for hook, parser, path in ((lint, "sarif", "golangci.sarif"), (arch, "sarif", "depguard.sarif"),
                               (tests, "lcov", "lcov.info"), (health, "code_health", "code-health-go.json")):
        report = _starter_report(parser, f"{out}/{path}", hook["kind"])
        if report:
            hook["report"] = report
    tests["exclusive"] = True
    health.update(max_crap=10, changed_only=True)
    arch_lint = cap_entry(profile, "architecture_linters", "go-arch-lint")
    go_arch = [_native("architecture-go-arch-lint", "architecture", "go-arch-lint check", cap_ready(arch_lint),
                       "go-arch-lint component rules from .go-arch-lint.yml.")] if arch_lint.get("configured") else []
    return [
        _native("go-vet", "static_check", "go vet ./...", cap_ready(vet), "go vet over every package."),
        lint, arch, *go_arch, tests, health,
        _native("property-tests-go", "property_test", "go test -run '^Fuzz' ./..." if cap_ready(fuzz) else "go test ./...",
                go_ready, "Go fuzz seed corpora / rapid properties."),
    ], planned


def _rust_hooks(profile: Mapping[str, Any],
                starter_texts: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    workspace = cap_entry(profile, "architecture_linters", "rust-workspace")
    proptest = cap_entry(profile, "property_frameworks", "proptest")
    clippy = cap_ready(cap_entry(profile, "typecheckers", "cargo-clippy")) and cap_ready(cap_entry(profile, "linters", "clippy-sarif"))
    llvm_cov = cap_entry(profile, "test_runners", "cargo-llvm-cov")
    deny = cap_entry(profile, "architecture_linters", "cargo-deny")
    planned: dict[str, str] = {}
    crap = plan_starter(planned, starter_texts, "crap_check.py")
    plan_starter(planned, starter_texts, "clippy.toml")  # read via CLIPPY_CONF_DIR by code-health-rust
    # `--config` is a top-level cargo-deny option: cargo-deny 0.22 rejects `cargo deny check --config <path>`.
    deny_config = "" if deny.get("configured") else f" --config {plan_starter(planned, starter_texts, 'deny.toml')}"
    lint = ("mkdir -p build/factonio && cargo clippy --workspace --all-targets --message-format=json -- -D warnings"
            " > build/factonio/clippy.json; status=$?;"
            " clippy-sarif < build/factonio/clippy.json > build/factonio/clippy.sarif && exit $status")
    health = ('mkdir -p build/factonio && CLIPPY_CONF_DIR="$PWD/.factonio" cargo clippy --workspace --all-targets'
              " --message-format=json -- -A clippy::all -W clippy::cognitive_complexity"
              " > build/factonio/complexity-rust.json"
              " && clippy-sarif < build/factonio/complexity-rust.json > build/factonio/complexity-rust.sarif"
              f" && test -f {RUST_COVERAGE} && python3 {crap} --complexity build/factonio/complexity-rust.sarif"
              f" --lcov {RUST_COVERAGE}"
              " --out build/factonio/code-health-rust.json")

    def gated_report(parser: str, path: str, kind: str) -> dict[str, Any]:
        report = _starter_report(parser, path, kind)
        return {"report": report} if report else {}

    hooks = [
        _native("lint-rust", "static_check", lint, clippy, "clippy lints as SARIF (warnings denied).")
        | gated_report("sarif", "build/factonio/clippy.sarif", "static_check"),
        _native("tests-rust", "custom",
                f"mkdir -p build/factonio && rm -f {RUST_COVERAGE} && cargo llvm-cov --workspace --lcov"
                f" --output-path build/factonio/lcov.info && cp build/factonio/lcov.info {RUST_COVERAGE}",
                cap_ready(llvm_cov), "Workspace tests with cargo-llvm-cov lcov coverage.")
        | {"exclusive": True} | gated_report("lcov", "build/factonio/lcov.info", "custom"),
        _native("deps-rust", "architecture", f"cargo deny{deny_config} check bans licenses sources", cap_ready(deny),
                "cargo-deny bans, licenses and sources (crate-boundary wrappers in deny.toml)."
                + (RUST_WORKSPACE_HINT if workspace.get("configured") else "")),
        _native("code-health-rust", "code_health", health, clippy and cap_ready(llvm_cov),
                "CRAP of changed functions: clippy cognitive complexity joined with tests-rust lcov coverage.")
        | {"max_crap": 10, "changed_only": True} | gated_report("code_health", "build/factonio/code-health-rust.json",
                                                         "code_health"),
        _native("architecture-rust", "architecture", "cargo check --workspace", cap_ready(workspace),
                "Cargo workspace crate boundaries compile."),
        _native("property-tests-rust", "property_test", "cargo test", cap_ready(proptest), "proptest properties."),
    ]
    return hooks, planned


def _generic_hooks() -> list[dict[str, Any]]:
    return [
        _hook("architecture", "architecture", placeholder("architecture"), False, "Template: no architecture check."),
        _hook("property-tests", "property_test", placeholder("property_test"), False, "Template: no property tests."),
    ]


def _optional_stack_hook_rows() -> tuple[tuple[str, str, str, str, str, str, str], ...]:
    """Pack `default_hooks` as ``(stack, hook, kind, capability category, capability, fallback command, description)``."""
    return tuple((p.id, h.name, h.kind, h.category, h.capability, h.command, h.description)
                 for p in stack_packs() for h in p.default_hooks)


def _optional_stack_hooks(profile: Mapping[str, Any], stacks: list[str],
                          files: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Always-optional native hooks of the matched optional-hook stacks (a configured capability's command wins,
    then a configured `_CAPABILITY_ALTERNATIVES` entry's, else the bound capability's Gradle task in a Gradle
    repository, else the pack's fallback command). An `architecture_linters` row is scaffolded only when its
    capability is configured: an unconfigured architecture tool can only fail."""
    runner = jvm_gradle_runner(files)
    hooks: list[dict[str, Any]] = []
    for stack, name, kind, category, cap_name, fallback, description in _optional_stack_hook_rows():
        if stack in stacks:
            candidates = [cap_entry(profile, category, n) for n in (cap_name, *CAPABILITY_ALTERNATIVES.get(cap_name, ()))]
            chosen = next((c for c in candidates if c.get("configured") and c.get("command")), candidates[0])
            if category == "architecture_linters" and not chosen.get("configured"):
                continue
            task = _GRADLE_TASKS.get(cap_name)
            fallback = f"{runner} {task}" if runner and task else fallback
            command = str(chosen["command"]) if chosen.get("configured") and chosen.get("command") else fallback
            hooks.append(_native(name, kind, command, cap_ready(chosen), description))
    return hooks


def scaffold_hooks_for_profile(
    profile: Mapping[str, Any],
    *,
    files: Iterable[str] = (),
    python_sources: Optional[Mapping[str, str]] = None,
    template_text: Optional[str] = None,
    starter_texts: Mapping[str, str] = {},
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """``(schema-v2 hooks, planned .factonio/ files)`` for a fresh repository's detected stacks.

    Only the Python `architecture` hook is required (the repo's own invariants test, or the stdlib checker
    ratcheted against a generated baseline); every external native hook and template (the `mutation` hook
    included) is ``optional``, so
    ``init`` never runs a repo tool and ``init --prove`` never fails on a missing tool or legacy debt.
    ``starter_texts`` maps `STACK_STARTERS` names to their template text; the generic jscpd ``code-health`` hook is
    scaffolded only when no stack hook already has kind ``code_health``."""
    for name in starter_texts:
        validate_starter_name(name)
    file_set = set(files)
    stacks = list(profile.get("stack_profiles") or ["generic"])
    hooks: list[dict[str, Any]] = []
    planned: dict[str, str] = {}
    if "python" in stacks:
        py_hooks, planned = _python_hooks(profile, file_set, python_sources or {}, template_text, starter_texts)
        hooks += py_hooks
    if "js_ts" in stacks:
        js_hooks, js_planned = _js_hooks(profile, file_set, starter_texts)
        hooks += js_hooks
        planned = {**planned, **js_planned}
    if "go" in stacks:
        go_hooks, go_planned = _go_hooks(profile, starter_texts)
        hooks += go_hooks
        planned = {**planned, **go_planned}
    if "rust" in stacks:
        rust_hooks, rust_planned = _rust_hooks(profile, starter_texts)
        hooks += rust_hooks
        planned = {**planned, **rust_planned}
    hooks = (hooks or _generic_hooks()) + _optional_stack_hooks(profile, stacks, file_set)
    if not any(h["kind"] == "code_health" for h in hooks):
        hooks.append(_code_health_hook())
    return hooks + [_mutation_hook(profile, file_set)], planned


# Private names that moved to `profiles_parts/` (renamed public there), still served on this module
# by `__getattr__` for callers and tests.
_LEGACY_PRIVATE_NAMES: dict[str, Any] = {
    "_CAPABILITY_ALTERNATIVES": CAPABILITY_ALTERNATIVES, "_MAX_SCRIPT_DEPTH": MAX_SCRIPT_DEPTH,
    "_VENDOR_DIRS": VENDOR_DIRS, "_caps": cap_entry, "_cargo_uses_kani": cargo_uses_kani, "_ci_commands": ci_commands,
    "_ci_lines": ci_lines, "_clean_patterns": clean_patterns, "_cycles": cycles, "_declares": declares,
    "_defaults_run": defaults_run, "_dig": dig, "_dir_names": dir_names, "_doc_text": doc_text,
    "_extend_unique": extend_unique, "_from_targets": from_targets, "_gha_scope": gha_scope,
    "_gitlab_before_script_safe": gitlab_before_script_safe, "_glob_match": glob_match, "_go_path": go_path,
    "_gradle_module_dir": gradle_module_dir, "_gradle_remapped_dirs": gradle_remapped_dirs,
    "_gradle_skip_end": gradle_skip_end, "_has_key": has_key, "_has_text": has_text, "_imports": imports,
    "_is_project_dir": is_project_dir, "_is_pure_core": is_pure_core, "_joined_lines": joined_lines,
    "_just_recipe": just_recipe, "_mask_gradle_strings": mask_gradle_strings, "_mentions": mentions,
    "_module_of": module_of, "_next_pages_route": next_pages_route, "_node_installs": node_installs,
    "_partition_patterns": partition_patterns, "_path_matches": path_matches, "_placeholder": placeholder,
    "_plan_starter": plan_starter, "_quote_after": quote_after, "_ready": cap_ready, "_resolve": resolve,
    "_safe_continuation": safe_continuation, "_safe_subdir": safe_subdir, "_sanitize_pattern": sanitize_pattern,
    "_script_lines": script_lines, "_script_text": script_text, "_shell_commands": shell_commands,
    "_strings": strings, "_strip_go_comment": strip_go_comment, "_strip_gradle_comments": strip_gradle_comments,
    "_svelte_route": svelte_route, "_url": url, "_yaml_block_items": yaml_block_items,
    "_yaml_comment_only": yaml_comment_only, "_yaml_flow_items": yaml_flow_items, "_yaml_quoted": yaml_quoted,
    "_yaml_scalar": yaml_scalar,
}
