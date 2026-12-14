"""Registry-free building blocks the profile facade composes: the `CapabilitySpec` row type and its dependency
probes, workspace-package globbing, polyglot markers and justfile targets, starter names and template sets,
code-health / mutation defaults and the small stack and command constants of the detectors.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Callable, Iterable, Mapping, Optional


JSCPD = "npx --yes jscpd@4.0.5"


KNOWN_VIOLATIONS = ".dependency-cruiser-known-violations.json"


CODE_HEALTH_DEFAULTS: dict[str, Any] = {"max_crap": 10, "max_clone_percent": 5, "changed_only": True}


MUTATION_DEFAULTS: dict[str, Any] = {"min_kill_rate": 80, "max_mutants": 50, "changed_only": True}


MUTATION_CHECK = "tools/mutation_check.py"


MUTATION_MANIFEST = ".factonio/mutation_manifest.json"


@dataclass(frozen=True)
class CapabilitySpec:
    """One detectable tool: configured when a path pattern, a declared dependency or ``probe`` matches;
    installed when ``binary`` is on ``PATH`` or a repo-local ``installs`` path (``node_modules/...``,
    ``vendor/bin/...``) exists. A package runner such as ``npx`` never counts as the tool itself. In a Gradle
    repository (`jvm_gradle_runner`) a spec with a ``gradle_task`` runs ``<runner> <gradle_task>`` instead."""

    category: str
    name: str
    stack: str
    binary: Optional[str] = None
    command: Optional[str] = None
    patterns: tuple[str, ...] = ()
    deps: tuple[str, ...] = ()
    probe: Optional[Callable[[Mapping[str, Any]], bool]] = None
    installs: tuple[str, ...] = ()
    gradle_task: Optional[str] = None


def node_installs(package: str, binary: Optional[str] = None) -> tuple[str, ...]:
    return ((f"node_modules/.bin/{binary}",) if binary else ()) + (f"node_modules/{package}/package.json",)


def has_text(key: str, needle: str) -> Callable[[Mapping[str, Any]], bool]:
    return lambda m: needle in str(m.get(key) or "")


def mentions(keys: tuple[str, ...], needle: str) -> Callable[[Mapping[str, Any]], bool]:
    """Case-insensitive ``needle`` in any of the pre-read manifest texts ``keys`` (build files, Gemfile, mix.exs)."""
    return lambda m: any(needle in str(m.get(k) or "").lower() for k in keys)


def declares(keys: tuple[str, ...], needle: str) -> Callable[[Mapping[str, Any]], bool]:
    """Case-insensitive ``needle`` as a token in any of ``keys``: no letter/digit before it and no lowercase
    letter/digit after it, so ``checkstyleMain`` matches but ``projects.ktlintCliReporterCheckstyle`` does not."""
    rx = re.compile(rf"(?<![A-Za-z0-9])(?i:{re.escape(needle)})(?![a-z0-9])")
    return lambda m: any(rx.search(str(m.get(k) or "")) for k in keys)


def pep503(name: str) -> str:
    """PEP 503 normalized Python distribution name: ``OpenTelemetry_SDK`` and ``opentelemetry.sdk`` are equal."""
    return re.sub(r"[-_.]+", "-", name).lower()


JVM_BUILD = ("pom_xml", "gradle_build", "gradle_catalog")


# golangci-lint config files, in the order `harness/detect` reads the first one for the capability probes.
GOLANGCI_CONFIGS: tuple[str, ...] = (".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json")


def path_matches(rel: str, pattern: str) -> bool:
    """``dir/`` is a prefix, ``a*b`` a prefix + suffix (any depth), anything else an exact repo path."""
    head, star, tail = pattern.partition("*")
    if star:
        return rel.startswith(head) and rel.endswith(tail) and len(rel) >= len(head) + len(tail)
    return rel == pattern or (pattern.endswith("/") and rel.startswith(pattern))


def capability(spec: CapabilitySpec, file_set: set[str], manifests: Mapping[str, Any], deps: set[str],
                which: Callable[[str], Optional[str]], local: set[str],
                runner: Optional[str] = None) -> Optional[dict[str, Any]]:
    paths = sorted(f for f in file_set if any(path_matches(f, p) for p in spec.patterns))[:20]
    configured = bool(paths) or bool(deps & set(spec.deps)) or bool(spec.probe and spec.probe(manifests))
    command = spec.command
    if runner and spec.gradle_task:
        # A Gradle task exists only once its plugin is configured: the runner alone never lists the tool.
        command = f"{runner} {spec.gradle_task}"
        installed = configured and ("gradlew" in file_set or which("gradle") is not None)
    else:
        installed = bool(local & set(spec.installs)) or (bool(spec.binary) and which(spec.binary or "") is not None)
    if not configured and not installed:
        return None
    return {"name": spec.name, "stack": spec.stack, "configured": configured, "installed": installed,
            "command": command, "paths": paths}


NODE_TEST_COMMANDS: tuple[str, ...] = ("pnpm test", "yarn test", "bun test", "npm test")


MAX_WORKSPACE_PACKAGES = 200


def glob_match(parts: list[str], pattern: list[str]) -> bool:
    """Segment-wise glob (``**`` = zero or more segments) as a set-of-positions scan: no backtracking."""
    reach = {0}
    for seg in pattern:
        if seg == "**":
            reach = set(range(min(reach), len(parts) + 1))
        else:
            reach = {i + 1 for i in reach if i < len(parts) and fnmatchcase(parts[i], seg)}
        if not reach:
            return False
    return len(parts) in reach


def _matches_any(directory: str, patterns: Iterable[str], literal: bool) -> bool:
    parts = directory.split("/")
    return any(directory == p if literal else glob_match(parts, p.split("/")) for p in patterns)


def discover_workspace_packages(
    file_set: Iterable[str], manifest_name: str, includes: Iterable[str], excludes: Iterable[str] = (), *,
    literal: bool = False, max_packages: int = MAX_WORKSPACE_PACKAGES,
) -> list[str]:
    """Sorted nested directories holding ``manifest_name`` in the inventory that match an include pattern and no
    exclude pattern (exact paths when ``literal``), capped at ``max_packages``."""
    suffix = "/" + manifest_name
    includes, excludes = list(includes), list(excludes)
    candidates = sorted({rel[: -len(suffix)] for rel in file_set if rel.endswith(suffix)})
    found = [d for d in candidates
             if _matches_any(d, includes, literal) and not _matches_any(d, excludes, literal)]
    return found[:max(0, max_packages)]


COMMAND_KINDS: tuple[str, ...] = ("setup", "build", "test", "lint")


MAX_POLYGLOT_DIRS = 50


GRADLE_SETTINGS: frozenset[str] = frozenset({"settings.gradle", "settings.gradle.kts"})


TEST_DIR_MARKERS: tuple[str, ...] = ("tests/", "spec/")


def dir_markers(file_set: Iterable[str], directory: str) -> set[str]:
    """`TEST_DIR_MARKERS` (``tests/``, ``spec/``) that hold a file under ``directory`` (``""``: the root)."""
    prefix = f"{directory}/" if directory else ""
    return {m for m in TEST_DIR_MARKERS if any(rel.startswith(prefix + m) for rel in file_set)}


STACK_DOC_NAMES: tuple[str, ...] = ("package.json", "pyproject.toml", "Gemfile", "composer.json", "mix.exs")


def dir_names(file_set: Iterable[str], directory: str) -> set[str]:
    prefix = directory + "/"
    return {rel[len(prefix):] for rel in file_set if rel.startswith(prefix) and "/" not in rel[len(prefix):]}


MAX_CI_LINES = 2000


_JUST_RECIPE_RE = re.compile(r"@?([A-Za-z_][A-Za-z0-9_-]*)(?:[ \t]+[^:\n]*)?:(?!=)")


_JUST_KEYWORDS = frozenset({"alias", "set", "export", "import", "mod"})


def ci_lines(text: Any) -> list[str]:
    return text.splitlines()[:MAX_CI_LINES] if isinstance(text, str) else []


def just_recipe(line: str) -> Optional[str]:
    match = _JUST_RECIPE_RE.match(line)
    name = match.group(1) if match else None
    return None if name is None or name.startswith("_") or name in _JUST_KEYWORDS else name


def extract_justfile_targets(text: Any) -> list[str]:
    """Public ``justfile`` recipe names in order: no assignments (``:=``), ``alias`` / ``set`` / ``export``
    lines, ``_private`` recipes or recipes marked ``[private]``."""
    out: list[str] = []
    private = False
    for line in ci_lines(text):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0] in " \t":
            continue
        if stripped.startswith("["):
            private = private or "private" in stripped
            continue
        name, hidden, private = just_recipe(line), private, False
        if name is not None and not hidden and name not in out:
            out.append(name)
    return out


NON_TOOLKIT_CAPABILITY_CATEGORIES: frozenset[str] = frozenset({"tracing_sdks"})


# Starter templates (`harness/templates/<name>`) each Top-4 stack builder may plan as `.factonio/<name>`.
PYTHON_STARTERS: tuple[str, ...] = ("crap_check.py",)


JS_STARTERS: tuple[str, ...] = ("crap_check.py", "baseline_ratchet.py", "oxlintrc.json", "oxlint-complexity.json",
                                 "dependency-cruiser.cjs", "dependency-cruiser-known-violations.json",
                                 "depcruise_to_sarif.py")


GO_STARTERS: tuple[str, ...] = ("crap_check.py", "golangci.yml", "golangci-complexity.yml")


RUST_STARTERS: tuple[str, ...] = ("crap_check.py", "clippy.toml", "deny.toml")


# `gate_report` deletes the registered `tests-rust` lcov report; `code-health-rust` reads this fresh copy instead.
RUST_COVERAGE = "build/factonio/coverage-rust.info"


# Appended to the `deps-rust` description in a Cargo workspace (`rust-workspace` configured).
RUST_WORKSPACE_HINT = (" Cargo workspace: ban member-crate edges with the commented workspace recipe"
                       " (`deny = [{ crate, wrappers }]`) in the deny.toml starter.")


STACK_STARTERS: dict[str, tuple[str, ...]] = {
    "python": PYTHON_STARTERS, "js_ts": JS_STARTERS, "go": GO_STARTERS, "rust": RUST_STARTERS,
}


STARTER_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")


RESERVED_STARTER_NAMES: frozenset[str] = frozenset({
    "harness.json", "verify.md", "architecture_check.py", "architecture_baseline.json", "mutation_manifest.json",
})


def validate_starter_name(name: Any) -> str:
    """``name`` when it is a flat `STARTER_NAME_RE` file name that is not a `RESERVED_STARTER_NAMES` harness file."""
    if not isinstance(name, str) or not STARTER_NAME_RE.fullmatch(name) or name in RESERVED_STARTER_NAMES:
        raise ValueError(f"starter template name {name!r} must be a flat file name matching "
                         f"^{STARTER_NAME_RE.pattern}$ and not a reserved harness file")
    return name


def plan_starter(planned: dict[str, str], starter_texts: Mapping[str, str], name: str) -> str:
    """Plan the starter ``name`` as ``.factonio/<name>`` with its template text; a missing template fails closed."""
    if validate_starter_name(name) not in starter_texts:
        raise ValueError(f"src/factonio/harness/templates/{name} is required to scaffold this starter")
    path = f".factonio/{name}"
    planned[path] = starter_texts[name]
    return path


# A `.factonio/` path in a hook command: no path character before it, extended over path characters.
FACTONIO_REF_RE = re.compile(r"(?<![A-Za-z0-9_./-])\.factonio/[A-Za-z0-9_./-]+")


HARNESS_FILE_REFS: frozenset[str] = frozenset({".factonio/harness.json", ".factonio/verify.md"})


def classify_hook_references(hooks: Iterable[Mapping[str, Any]],
                             architecture_paths: Iterable[str]) -> tuple[list[str], bool, list[str]]:
    """``(starter names, python architecture, other refs)`` for the `.factonio/` paths (`FACTONIO_REF_RE`) in the
    ``command`` of ``hooks``: the referenced `STACK_STARTERS` names of any stack, whether one of the Python
    architecture checker / baseline ``architecture_paths`` is referenced, and every remaining reference except the
    harness files themselves."""
    architecture_refs = frozenset(architecture_paths)
    known = {f".factonio/{name}": name for names in STACK_STARTERS.values() for name in names}
    starters: set[str] = set()
    other: set[str] = set()
    architecture = False
    for hook in hooks:
        command = hook.get("command")
        for part in [command] if isinstance(command, str) else command if isinstance(command, list) else []:
            for ref in FACTONIO_REF_RE.findall(part if isinstance(part, str) else ""):
                if ref in known:
                    starters.add(known[ref])
                elif ref in architecture_refs:
                    architecture = True
                elif ref not in HARNESS_FILE_REFS:
                    other.add(ref)
    return sorted(starters), architecture, sorted(other)


# Starter report directory; every starter command that writes a report creates it first (`mkdir -p`).
REPORT_DIR = "build/factonio"


def cap_ready(cap: Mapping[str, Any]) -> bool:
    return bool(cap.get("configured") and cap.get("installed"))


def placeholder(kind: str) -> str:
    return f"sh -c 'echo \"factonio: declare a real {kind} check for this repository\" >&2; exit 1'"


# A pack hook's bound capability -> same-category alternatives, in preference order, used when it is not configured.
CAPABILITY_ALTERNATIVES: dict[str, tuple[str, ...]] = {"checkstyle": ("detekt", "ktlint-gradle", "spotless"),
                                                         "maven-surefire": ("gradle-test",), "rspec": ("minitest",)}
