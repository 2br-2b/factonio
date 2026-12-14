"""Stdlib-only constants and small helpers of the harness schema: file names, schema versions and migration
hints, scan limits and source extensions, hook / metadata keys, flake-run and timeout bounds, and the id / ref /
string-list, pruned-walk and dead-glob primitives.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, TypeGuard


VERIFY_MD_NAME = "verify.md"


HARNESS_JSON_NAME = "harness.json"


HARNESS_SCHEMA_VERSION = 4


SUPPORTED_HARNESS_SCHEMA_VERSIONS: tuple[int, ...] = (3, 4)


SUPPORTED_RUNTIME_RUNNERS: tuple[str, ...] = ("host", "mise", "devcontainer")


# Top-level keys only schema v3 may declare; a v3 manifest may declare nothing outside `V3_MANIFEST_KEYS`.
V3_ONLY_MANIFEST_KEYS = frozenset({"runtime", "setup_steps", "watched_files", "cache_env", "regenerable_dirs",
                                   "dep_cache"})


V3_MANIFEST_KEYS = frozenset({
    "schema_version", "repo", "generated_at", "base_commit", "stack", "phases", "feature_map", "hooks",
    "sensitivity_probes", "discovered_surfaces", "setup_timeout", "pure_core_globs", *V3_ONLY_MANIFEST_KEYS,
})


# Top-level keys only schema v4 may declare; a v4 manifest may declare nothing outside `V4_MANIFEST_KEYS`.
V4_SCHEMA_VERSION = 4


V4_ONLY_MANIFEST_KEYS = frozenset({"toolkit", "gap_waivers"})


V4_MANIFEST_KEYS = V3_MANIFEST_KEYS | V4_ONLY_MANIFEST_KEYS


MIGRATE_HINT = "run `hermes factonio harness migrate <repo>`"


LEGACY_V1_SCHEMA_VERSION = 1


# Live schema v2 manifests fail closed; `harness migrate` (`migrate_manifest`) still reads them as input and
# gate-loosening comparison still reads a committed v2 base.
LEGACY_V2_SCHEMA_VERSION = 2


# Live schema v1 manifests and `invariant` hooks fail closed (decision d_878d99b03add); only committed base
# manifests read by gate-loosening comparison may still be v1.
SCHEMA_MIGRATION_HINT = (
    "migrate .factonio/harness.json to schema_version: 2 and replace every `invariant` hook with an explicit "
    "kind (`formal_spec` with covers/sync_commit/bounds/mutation_proof when it models covered files, otherwise "
    "`static_check`)"
)


V1_MIGRATION_HINT = f"{SCHEMA_MIGRATION_HINT}, then {MIGRATE_HINT}"


SCHEMA_V2_RETIRED_ERROR = f"harness.json schema_version 2 is retired (schema_version must be 3 or 4): {MIGRATE_HINT}"


REQUIRED_SECTIONS: tuple[str, ...] = ("Launch", "Doctor", "Drive", "Evidence", "Cleanup")


EXTRA_SECTIONS: tuple[str, ...] = ("Feature Map", "Hooks")


PHASE_KEYS: tuple[str, ...] = tuple(s.lower() for s in REQUIRED_SECTIONS)


MAX_FILE_BYTES = 256 * 1024


MAX_SCAN_FILES = 4000


MAX_DEPTH = 8


MAX_OUTPUT_CHARS = 4000


DEFAULT_HOOK_TIMEOUT = 120


MAX_HOOK_TIMEOUT = 3600


# Opt-in `flake_runs`: run a test hook 2..5 times in sequence and fail it when its outcomes diverge.
MIN_FLAKE_RUNS = 2


MAX_FLAKE_RUNS = 5


FLAKE_RUN_KINDS: tuple[str, ...] = ("property_test", "custom")


# Top-level test directories: their files feed the `tests` feature but never route/CLI discovery.
TEST_DIRS = frozenset({"tests", "test", "spec", "__tests__"})


SCAN_EXTS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".rb", ".java", ".kt", ".kts",
})


SOURCE_EXTS = SCAN_EXTS | frozenset({
    ".swift", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".cs", ".fs", ".php", ".sh",
    ".vue", ".svelte", ".scala", ".ex", ".exs", ".lua", ".dart",
})


LANG_BY_EXT = {
    ".py": "python", ".js": "node", ".mjs": "node", ".cjs": "node", ".ts": "node", ".tsx": "node",
    ".jsx": "node", ".go": "go", ".rs": "rust", ".rb": "ruby",
    ".java": "jvm", ".kt": "jvm", ".kts": "jvm", ".cs": "dotnet", ".fs": "dotnet", ".php": "php",
    ".ex": "elixir", ".exs": "elixir",
    ".c": "cpp", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".h": "cpp", ".hpp": "cpp",
}


ID_RE = re.compile(r"[^a-z0-9]+")


def validate_ref(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"base_ref must be a non-empty git revision; got {value!r}")
    ref = value.strip()
    if ref.startswith("-") or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in ref):
        raise ValueError(f"base_ref must not start with '-' or contain whitespace/control characters; got {value!r}")
    return ref


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def slug_id(value: str) -> str:
    return ID_RE.sub("-", value.lower()).strip("-") or "root"


def unique_id(base: str, taken: set[str]) -> str:
    fid, n = base, 2
    while fid in taken:
        fid, n = f"{base}-{n}", n + 1
    taken.add(fid)
    return fid


def str_list(value: Any) -> list[str]:
    """The string items of ``value`` when it is a list; ``[]`` for any other type."""
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def pruned_path_filter(skip_dirs: Iterable[str], regenerable_dirs: Iterable[str] = ()) -> Callable[[str], bool]:
    """A predicate over repo-relative paths (every ``/``-separated component before the last is a directory, so
    ``"a/b/"`` names directory ``a/b``): True when a directory component is in ``skip_dirs`` or is a single-segment
    regenerable dir (at any depth), or when the path lies under a nested regenerable dir (anchored at the root)."""
    dirs = tuple(regenerable_dirs)
    nested = tuple(d + "/" for d in dirs if "/" in d)
    names = frozenset(skip_dirs) | {d for d in dirs if "/" not in d}

    def pruned(rel: str) -> bool:
        return not names.isdisjoint(rel.split("/")[:-1]) or rel.startswith(nested)

    return pruned


MAX_WARNED_GLOBS = 5


def unverified_globs_warning(globs: Sequence[str]) -> str:
    shown = ", ".join(f"`{g}`" for g in globs[:MAX_WARNED_GLOBS])
    more = f" (+{len(globs) - MAX_WARNED_GLOBS} more)" if len(globs) > MAX_WARNED_GLOBS else ""
    return (
        f"Repository file scan truncated (MAX_SCAN_FILES={MAX_SCAN_FILES} / MAX_DEPTH={MAX_DEPTH}): skipped the dead "
        f"feature_map glob check (dead_globs / orphaned_globs) for {len(globs)} unverified glob(s): {shown}{more}"
    )


def resolve_dead_globs(
    candidates: Sequence[Mapping[str, str]], *, scan_truncated: bool, verified_complete: bool,
    matched_globs: Iterable[str] = (),
) -> dict[str, Any]:
    """Verdict on feature_map globs that matched nothing in the (possibly truncated) bounded scan.

    ``matched_globs`` were found by a complete secondary inventory and are never dead. A complete inventory
    (``not scan_truncated or verified_complete``) keeps every remaining candidate dead (fail closed); a truncated,
    unverified one reports them as ``unverified`` with a warning instead of a false-positive error.
    """
    matched = set(matched_globs)
    remaining = [dict(c) for c in candidates if c["glob"] not in matched]
    if not scan_truncated or verified_complete:
        return {"dead": remaining, "unverified": [], "scan_truncated": bool(scan_truncated), "warnings": []}
    globs = sorted({c["glob"] for c in remaining})
    return {
        "dead": [], "unverified": remaining, "scan_truncated": True,
        "warnings": [unverified_globs_warning(globs)] if globs else [],
    }


def deprecated_kind_error(label: str, kind: str) -> str:
    return f"{label}.kind {kind!r} is deprecated in schema v2: {SCHEMA_MIGRATION_HINT}"


def reject_unknown_hook_keys(raw: Mapping[Any, Any], label: str) -> None:
    """``ValueError`` naming every key of ``raw`` outside `HOOK_KEYS`: never silently drop an unsupported gate."""
    unknown = sorted(repr(key) for key in raw if key not in HOOK_KEYS)
    if unknown:
        raise ValueError(f"{label} has unknown key(s) {', '.join(unknown)}; allowed: {', '.join(HOOK_KEYS)} "
                         "(this Factonio version does not support them)")


# Per-kind hook metadata: `formal_spec` hooks require all four FORMAL_SPEC_META_KEYS; `visual_diff` hooks may
# declare frozen baselines and a declarative threshold. Each key is rejected on every other kind.
FORMAL_SPEC_META_KEYS: tuple[str, ...] = ("covers", "sync_commit", "bounds", "mutation_proof")


# Optional `formal_spec` metadata: the repo-relative trace config replayed by `harness verify-trace`.
FORMAL_SPEC_OPTIONAL_META_KEYS: tuple[str, ...] = ("trace_config",)


# Optional squash-safe `covered_content_digest` of the covered files (when set, it alone decides freshness). Unlike
# `trace_config` it is not explicit-null metadata: `null` means absent, i.e. the stricter `sync_commit` contract.
FORMAL_SPEC_DIGEST_META_KEYS: tuple[str, ...] = ("covered_sha256",)


VISUAL_META_KEYS: tuple[str, ...] = ("baseline_paths", "frozen_baseline", "max_diff")


# `code_health` hooks may declare CRAP / clone thresholds and their changed-file scope (exported as FACTONIO_*).
CODE_HEALTH_META_KEYS: tuple[str, ...] = ("max_crap", "max_clone_percent", "changed_only")


# `mutation` hooks may declare a mutant manifest, a kill-rate floor, a mutant budget and the changed-file scope.
MUTATION_META_KEYS: tuple[str, ...] = ("manifest_path", "min_kill_rate", "max_mutants", "changed_only")


# `property_test` / `custom` hooks may declare `flake_runs` (`FLAKE_RUN_KINDS`); like `report`, it is schema-v3 only.
FLAKE_META_KEYS: tuple[str, ...] = ("flake_runs",)


HOOK_META_KEYS: tuple[str, ...] = tuple(dict.fromkeys(
    (*FORMAL_SPEC_META_KEYS, *FORMAL_SPEC_OPTIONAL_META_KEYS, *FORMAL_SPEC_DIGEST_META_KEYS, *VISUAL_META_KEYS,
     *CODE_HEALTH_META_KEYS, *MUTATION_META_KEYS, *FLAKE_META_KEYS)))


# Hook keys only a schema-v3 harness.json may declare (`hook_report_version_errors`); `exclusive` is a scheduling hint
# (`runtime.hook_schedule`), outside the approval digest and gate-loosening checks; `resources` claims shared host slots
# (`resource_slots`), outside the approval digest, and lowering a committed claim is gate loosening.
V3_ONLY_HOOK_KEYS: tuple[str, ...] = ("report", "exclusive", "resources")


# Every key a hook may declare: any other key is rejected rather than silently dropped, so a gate a newer Factonio
# adds (like `report`) can never run ungated on a version that does not know it.
HOOK_KEYS: tuple[str, ...] = ("name", "kind", "command", "optional", "timeout", "description", *V3_ONLY_HOOK_KEYS,
                              *HOOK_META_KEYS)


META_OWNERS: dict[str, tuple[str, ...]] = {
    **{k: ("formal_spec",) for k in (*FORMAL_SPEC_META_KEYS, *FORMAL_SPEC_OPTIONAL_META_KEYS,
                                     *FORMAL_SPEC_DIGEST_META_KEYS)},
    **{k: ("visual_diff",) for k in VISUAL_META_KEYS},
    **{k: ("code_health",) for k in CODE_HEALTH_META_KEYS}, **{k: ("mutation",) for k in MUTATION_META_KEYS},
    "changed_only": ("code_health", "mutation"), **{k: FLAKE_RUN_KINDS for k in FLAKE_META_KEYS},
}


# Metadata whose explicit `null` reaches its validator instead of reading as absent (`flake_runs: null` fails).
EXPLICIT_NULL_META = frozenset({"max_diff", *FORMAL_SPEC_OPTIONAL_META_KEYS, *CODE_HEALTH_META_KEYS,
                                 *MUTATION_META_KEYS, *FLAKE_META_KEYS})


def valid_flake_runs(value: Any) -> TypeGuard[int]:
    """A real ``int`` (never ``bool``) in ``[MIN_FLAKE_RUNS, MAX_FLAKE_RUNS]``."""
    return type(value) is int and MIN_FLAKE_RUNS <= value <= MAX_FLAKE_RUNS


def validate_flake_runs_meta(present: dict[str, Any], label: str) -> dict[str, Any]:
    """``{"flake_runs": n}`` when declared (``{}`` otherwise); ``ValueError`` unless it is `valid_flake_runs`."""
    if "flake_runs" not in present:
        return {}
    if not valid_flake_runs(present["flake_runs"]):
        raise ValueError(f"{label}.flake_runs must be an integer from {MIN_FLAKE_RUNS} to {MAX_FLAKE_RUNS}; "
                         f"got {present['flake_runs']!r}")
    return {"flake_runs": present["flake_runs"]}


def validate_timeout(timeout: Any) -> int:
    """A real ``int`` (never ``bool``) number of seconds in ``[1, MAX_HOOK_TIMEOUT]``."""
    if type(timeout) is not int or not 1 <= timeout <= MAX_HOOK_TIMEOUT:
        raise ValueError(f"timeout must be an integer from 1 to {MAX_HOOK_TIMEOUT} (seconds); got {timeout!r}")
    return timeout


_SUPPORTED_VERSIONS_TEXT = (", ".join(str(v) for v in SUPPORTED_HARNESS_SCHEMA_VERSIONS[:-1])
                            + f" or {SUPPORTED_HARNESS_SCHEMA_VERSIONS[-1]}")


def schema_version_errors(version: Any, *, allow_legacy_v2: bool = False) -> list[str]:
    """Errors of a ``schema_version``: live versions are `SUPPORTED_HARNESS_SCHEMA_VERSIONS`; v1 is deprecated and
    v2 retired (``allow_legacy_v2`` accepts v2 for migration input only)."""
    if type(version) is int and version == LEGACY_V1_SCHEMA_VERSION:
        return [f"harness.json schema_version 1 is deprecated (schema_version must be {_SUPPORTED_VERSIONS_TEXT}): "
                f"{V1_MIGRATION_HINT}"]
    if type(version) is int and version == LEGACY_V2_SCHEMA_VERSION:
        return [] if allow_legacy_v2 else [SCHEMA_V2_RETIRED_ERROR]
    if type(version) is not int or version not in SUPPORTED_HARNESS_SCHEMA_VERSIONS:
        return [f"harness.json schema_version must be {_SUPPORTED_VERSIONS_TEXT}; got {version!r}"]
    return []


def safe_ref(value: Any) -> Optional[str]:
    try:
        return validate_ref(value)
    except ValueError:
        return None
