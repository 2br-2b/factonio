"""Foundation-layer explicit adapter registries (zero I/O, no runtime plugin loaders).

Forge Adapters, Env Runners, Report Parsers, Formal Backends and the checked-in Stack Packs are registered in code,
once, by ``adapters.register_builtin_adapters()`` on package import; there is no entry-point, ``pluggy`` or
drop-in-directory discovery. A duplicate id is a programming error and raises.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Any, Generic, Iterable, Optional, TypeVar

from .journey_contract import JourneyContract, validate_journeys
from .ports import (
    MAX_QUARANTINE_HORIZON_DAYS as MAX_QUARANTINE_HORIZON_DAYS, MAX_QUARANTINED_TESTS, EnvRunner, EnvRunnerConfig,
    FormalBackend, FormalBackendConfig, ForgeAdapter, QuarantinedTest, ReportConfig, ReportParser,
    ReportThreshold, RequiredEvent, StackDepTree as StackDepTree, StackHookDefault, StackPack as StackPack,
    StackToolkitEntry as StackToolkitEntry, is_report_bound,
)
from .validators import (
    TOOLKIT_TOOL_RE, is_local_only_entry, validate_cache_env, validate_dep_tree, validate_manifest_cache_env,
    validate_regenerable_dirs, validate_runner_rel_path,
)
# `harness_profiles` (Pure Core, one consumer) reaches Foundation only through this module, so the Stable
# Dependencies check keeps it at a single efferent component: it imports these names from here.
from .vocabulary import (
    CAPABILITY_CATEGORIES, FORGE_IDS, HOOK_KINDS, QUINT_RUN_COMMAND as QUINT_RUN_COMMAND, RESERVED_HOOK_KINDS, scrub_public,
)

T = TypeVar("T")

ADAPTER_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
# Stack pack ids may use `_` (the built-in `js_ts`).
STACK_PACK_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# Only the two public SaaS hosts identify a forge; any other host is ambiguous (GHES or self-managed GitLab).
KNOWN_FORGE_HOSTS: dict[str, str] = {"github.com": "github", "gitlab.com": "gitlab"}


class UnknownAdapterError(KeyError):
    """No adapter is registered under the requested id."""


class Registry(Generic[T]):
    """An insertion-ordered ``id -> adapter`` map that refuses invalid and duplicate ids."""

    def __init__(self, kind: str, id_re: re.Pattern[str] = ADAPTER_ID_RE) -> None:
        self.kind = kind
        self.id_re = id_re
        self._items: dict[str, T] = {}

    def register(self, item_id: str, adapter: T) -> T:
        if not isinstance(item_id, str) or self.id_re.fullmatch(item_id) is None:
            raise ValueError(f"{self.kind} adapter id must match {self.id_re.pattern}; got {item_id!r}")
        if item_id in self._items:
            raise ValueError(f"duplicate {self.kind} adapter id {item_id!r}")
        self._items[item_id] = adapter
        return adapter

    def register_once(self, item_id: str, adapter: T) -> T:
        """`register`, but a re-registration of the same adapter class (module re-import) returns the existing
        adapter; a different class, or an unequal value record (a dataclass), under a taken id still raises."""
        existing = self._items.get(item_id) if isinstance(item_id, str) else None
        if existing is None:
            return self.register(item_id, adapter)
        if type(existing) is not type(adapter) or (dataclasses.is_dataclass(existing) and existing != adapter):
            raise ValueError(
                f"conflicting {self.kind} adapter for id {item_id!r}: {type(existing).__name__} is registered, "
                f"got {type(adapter).__name__}"
            )
        return existing

    def get(self, item_id: str) -> T:
        try:
            return self._items[item_id]
        except (KeyError, TypeError):
            known = ", ".join(self._items) or "none"
            raise UnknownAdapterError(f"unknown {self.kind} adapter {item_id!r} (registered: {known})") from None

    def has(self, item_id: Any) -> bool:
        return isinstance(item_id, str) and item_id in self._items

    def ids(self) -> tuple[str, ...]:
        return tuple(self._items)

    def items(self) -> tuple[tuple[str, T], ...]:
        return tuple(self._items.items())


FORGE_REGISTRY: Registry[ForgeAdapter] = Registry("forge")
STACK_PACK_REGISTRY: Registry[StackPack] = Registry("stack_pack", id_re=STACK_PACK_ID_RE)
ENV_RUNNER_REGISTRY: Registry[EnvRunner] = Registry("env_runner")
REPORT_PARSER_REGISTRY: Registry[ReportParser] = Registry("report_parser", id_re=STACK_PACK_ID_RE)
FORMAL_BACKEND_REGISTRY: Registry[FormalBackend] = Registry("formal_backend")

REPORT_CONFIG_KEYS: tuple[str, ...] = (
    "parser", "path", "thresholds", "required_attributes", "required_events", "quarantined_tests", "journeys")
QUARANTINED_TEST_KEYS: frozenset[str] = frozenset({"test", "owner", "expires_at", "reason"})
MAX_REQUIRED_ATTRIBUTES = 32
MAX_REQUIRED_EVENTS = 16
MAX_REQUIRED_ATTRIBUTE_CHARS = 128
DEFAULT_FORMAL_BACKEND = "quint"
_REPORT_SUFFIX_RE = re.compile(r"(?:\.[a-z0-9]+){1,3}")
# Metrics on a 0..100 scale: a bound above 100 can never fail (min) or never pass (max), so it is a typo.
_PERCENT_METRIC_RE = re.compile(r"score|percent|(?:^|_)line_coverage$")

_HOOK_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")
_CAPABILITY_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_MANIFEST_RE = re.compile(r"\*\.[A-Za-z0-9_.-]{1,64}|[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_MAX_TEXT = 512


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _is_line(value: Any) -> bool:
    """A non-empty, single-line, printable string of at most `_MAX_TEXT` characters with no surrounding space."""
    return isinstance(value, str) and 0 < len(value) <= _MAX_TEXT and value.isprintable() and value == value.strip()


def _require_tokens(values: Any, pattern: re.Pattern[str], what: str) -> None:
    ok = isinstance(values, tuple) and all(isinstance(v, str) and pattern.fullmatch(v) for v in values)
    _require(ok, f"{what} must be a tuple of strings matching {pattern.pattern}")
    _require(len(set(values)) == len(values), f"{what} must not repeat an entry")


def _validate_stack_hook(hook: Any, pack_id: str) -> None:
    what = f"stack pack {pack_id!r} default hook"
    _require(isinstance(hook, StackHookDefault), f"{what} must be a StackHookDefault")
    _require(isinstance(hook.name, str) and _HOOK_NAME_RE.fullmatch(hook.name) is not None,
             f"{what} name must match {_HOOK_NAME_RE.pattern}")
    _require(hook.kind in HOOK_KINDS, f"{what} kind must be one of {', '.join(HOOK_KINDS)}")
    _require(_is_line(hook.command) and _is_line(hook.description), f"{what} command and description must be "
             f"non-empty single-line strings of at most {_MAX_TEXT} characters")
    _require(hook.category in CAPABILITY_CATEGORIES, f"{what} category must be one of {', '.join(CAPABILITY_CATEGORIES)}")
    _require(isinstance(hook.capability, str) and _CAPABILITY_RE.fullmatch(hook.capability) is not None,
             f"{what} capability must match {_CAPABILITY_RE.pattern}")
    _require(hook.optional is True, f"{what} must be optional (init never runs repository tools)")


def validate_stack_pack(pack: Any) -> StackPack:
    """``pack`` unchanged when it is a well-formed `StackPack`, else ``ValueError``: a `STACK_PACK_ID_RE` id, a
    single-line label, unique token / manifest-name tuples, `default_hooks` exactly on ``optional_hooks`` stacks
    (unique names, known kinds and capability categories, always optional), a safe ``cache_env``, a
    ``slotted_cache_env`` tuple of distinct ``cache_env`` names, valid ``regenerable_dirs``, an optional
    single-line ``mutation_template``, valid ``dep_cache`` trees and a valid ``toolkit`` (`_validate_pack_toolkit`)."""
    _require(isinstance(pack, StackPack), "stack pack must be a StackPack")
    _require(isinstance(pack.id, str) and STACK_PACK_ID_RE.fullmatch(pack.id) is not None,
             f"stack pack id must match {STACK_PACK_ID_RE.pattern}")
    _require(_is_line(pack.label), f"stack pack {pack.id!r} label must be a non-empty single-line string")
    _require_tokens(pack.stack_tokens, STACK_PACK_ID_RE, f"stack pack {pack.id!r} stack_tokens")
    _require_tokens(pack.manifests, _MANIFEST_RE, f"stack pack {pack.id!r} manifests")
    hooks = pack.default_hooks
    _require(isinstance(hooks, tuple), f"stack pack {pack.id!r} default_hooks must be a tuple")
    for hook in hooks:
        _validate_stack_hook(hook, pack.id)
    _require(len({h.name for h in hooks}) == len(hooks), f"stack pack {pack.id!r} repeats a default hook name")
    _require(pack.optional_hooks is (len(hooks) > 0),
             f"stack pack {pack.id!r} declares default_hooks exactly when optional_hooks is true")
    validate_cache_env(pack.cache_env, f"stack pack {pack.id!r} cache_env")
    slotted = pack.slotted_cache_env
    _require(isinstance(slotted, tuple) and all(isinstance(k, str) and k in pack.cache_env for k in slotted)
             and len(set(slotted)) == len(slotted),
             f"stack pack {pack.id!r} slotted_cache_env must be a tuple of distinct cache_env names")
    _require(isinstance(pack.regenerable_dirs, tuple), f"stack pack {pack.id!r} regenerable_dirs must be a tuple")
    validate_regenerable_dirs(list(pack.regenerable_dirs), f"stack pack {pack.id!r} regenerable_dirs")
    _require(pack.mutation_template is None or _is_line(pack.mutation_template),
             f"stack pack {pack.id!r} mutation_template must be null or a non-empty single-line string")
    _validate_pack_dep_trees(pack)
    _validate_pack_toolkit(pack)
    return pack


def _validate_pack_toolkit(pack: StackPack) -> None:
    """Every ``toolkit`` entry is a `StackToolkitEntry` with a `TOOLKIT_TOOL_RE` ``tool``, a non-reserved
    `HOOK_KINDS` ``kind`` and a ``None`` or hook-name ``hook``; no non-null ``hook`` and no (tool, kind) pair repeats."""
    entries = pack.toolkit
    what = f"stack pack {pack.id!r} toolkit"
    _require(isinstance(entries, tuple) and all(isinstance(e, StackToolkitEntry) for e in entries),
             f"{what} must be a tuple of StackToolkitEntry records")
    for entry in entries:
        _require(isinstance(entry.tool, str) and TOOLKIT_TOOL_RE.fullmatch(entry.tool) is not None,
                 f"{what} tool must match {TOOLKIT_TOOL_RE.pattern}")
        _require(isinstance(entry.kind, str) and entry.kind in HOOK_KINDS and entry.kind not in RESERVED_HOOK_KINDS,
                 f"{what} kind must be a non-reserved hook kind")
        _require(entry.hook is None or (isinstance(entry.hook, str) and _HOOK_NAME_RE.fullmatch(entry.hook) is not None),
                 f"{what} hook must be null or match {_HOOK_NAME_RE.pattern}")
    hooks = [e.hook for e in entries if e.hook is not None]
    _require(len(set(hooks)) == len(hooks), f"{what} repeats a hook name")
    _require(len({(e.tool, e.kind) for e in entries}) == len(entries), f"{what} repeats a (tool, kind) pair")


def _pack_probes(tree: StackDepTree) -> list[list[str]]:
    return [list(tree.probe)] if tree.probe else []


def _validate_pack_dep_trees(pack: StackPack) -> None:
    """Every default ``dep_cache`` tree is a `StackDepTree` that `validate_dep_tree` accepts as is (its ``probe``,
    when not empty, as the one probe), with a distinct installer and a ``dir`` the pack's own ``regenerable_dirs``
    names."""
    trees = pack.dep_cache
    what = f"stack pack {pack.id!r} dep_cache"
    _require(isinstance(trees, tuple) and all(isinstance(t, StackDepTree) for t in trees),
             f"{what} must be a tuple of StackDepTree records")
    for tree in trees:
        _require(isinstance(tree.installer, tuple) and isinstance(tree.lockfiles, tuple)
                 and isinstance(tree.probe, tuple), f"{what} installer, lockfiles and probe must be tuples")
        validate_dep_tree({"installer": list(tree.installer), "dir": tree.dir, "lockfiles": list(tree.lockfiles),
                           "probes": _pack_probes(tree)}, what)
        _require(tree.dir in pack.regenerable_dirs, f"{what} dir {tree.dir!r} must be one of its regenerable_dirs")
    _require(len({t.installer for t in trees}) == len(trees), f"{what} repeats an installer")


def token_stack_ids(tokens: Iterable[str]) -> list[str]:
    """The registered pack ids (registration order) a manifest ``stack`` token list selects: every pack but
    ``generic`` sharing a ``stack_tokens`` entry, else ``["generic"]`` (`profiles.detect_stack_profiles` without
    repository files)."""
    wanted = set(tokens)
    matched = [pid for pid, pack in STACK_PACK_REGISTRY.items() if pid != "generic" and wanted & set(pack.stack_tokens)]
    return matched or ["generic"]


def pack_dep_trees(stack_ids: Iterable[str]) -> list[dict[str, Any]]:
    """The default ``dep_cache`` trees of the registered packs ``stack_ids`` (stack order, first installer wins),
    as `validate_dep_tree` mappings."""
    out: dict[tuple[str, ...], dict[str, Any]] = {}
    for pack in (STACK_PACK_REGISTRY.get(s) for s in dict.fromkeys(stack_ids)):
        for tree in pack.dep_cache:
            out.setdefault(tree.installer, {"installer": list(tree.installer), "dir": tree.dir,
                                            "lockfiles": list(tree.lockfiles), "probes": _pack_probes(tree)})
    return list(out.values())


def merge_stack_pack_metadata(stack_ids: Iterable[str], manifest: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """Effective ``{cache_env, slotted_cache_env, regenerable_dirs}`` of the registered packs ``stack_ids`` plus a
    Harness ``manifest``.

    Pack ``cache_env`` defaults merge in stack order (the first pack declaring a name wins) and every manifest
    ``cache_env`` entry overrides them (a ``null`` entry drops that name); ``slotted_cache_env`` is the sorted union
    of the packs' slotted names still in the merged ``cache_env``; ``regenerable_dirs`` is the sorted union of the
    manifest's and the packs'.
    A manifest key that is present is validated even when ``null``; an unregistered stack id raises."""
    manifest = manifest or {}
    cache_env: dict[str, str] = {}
    slotted: set[str] = set()
    dirs: set[str] = set()
    for pack in (STACK_PACK_REGISTRY.get(s) for s in dict.fromkeys(stack_ids)):
        for key, template in pack.cache_env.items():
            cache_env.setdefault(key, template)
        slotted.update(pack.slotted_cache_env)
        dirs.update(pack.regenerable_dirs)
    if "cache_env" in manifest:
        for key, value in validate_manifest_cache_env(manifest["cache_env"]).items():
            if value is None:
                cache_env.pop(key, None)
            else:
                cache_env[key] = value
    if "regenerable_dirs" in manifest:
        dirs.update(validate_regenerable_dirs(manifest["regenerable_dirs"]))
    return {"cache_env": cache_env, "slotted_cache_env": sorted(slotted & cache_env.keys()),
            "regenerable_dirs": sorted(dirs)}


def manifest_cache_env_opt_outs(manifest: Optional[Mapping[str, Any]]) -> frozenset[str]:
    """The names a Harness ``manifest`` sets to ``null`` in its ``cache_env`` (``ValueError`` on an invalid
    declaration, fail closed): `merge_stack_pack_metadata` drops them, and every subprocess runs with them unset."""
    if not manifest or "cache_env" not in manifest:
        return frozenset()
    return frozenset(k for k, v in validate_manifest_cache_env(manifest["cache_env"]).items() if v is None)


def resolve_repo_forge_id(entry: Mapping[str, Any]) -> str:
    """The forge id of a registry entry: its explicit ``forge`` (one of `FORGE_IDS`, else ``ValueError``), or for a
    legacy entry without one, ``local`` when it is local-only (``local_only`` / ``local/`` owner) else ``github``."""
    forge = entry.get("forge") if isinstance(entry, Mapping) else None
    if forge is None:
        return "local" if is_local_only_entry(entry) else "github"
    if not isinstance(forge, str) or forge not in FORGE_IDS:
        raise ValueError(f"forge must be one of {', '.join(FORGE_IDS)}; got {forge!r}")
    return forge


def infer_forge_from_url_host(host: Any) -> Optional[str]:
    """``github`` for ``github.com``, ``gitlab`` for ``gitlab.com`` (with or without a ``:port``); ``None`` for any
    other host so callers fail closed on ambiguous self-hosted URLs instead of guessing."""
    return KNOWN_FORGE_HOSTS.get(host.rsplit(":", 1)[0]) if isinstance(host, str) else None


def validate_runtime_config(value: Any) -> EnvRunnerConfig:
    """The `EnvRunnerConfig` of a Harness ``runtime`` object, validated by its registered `EnvRunner`.

    ``RuntimeError`` when no runner is registered (the package ``__init__`` never ran); ``ValueError`` on a
    non-mapping, a missing / unregistered ``runner`` or a runner returning a config for another runner id."""
    ids = ENV_RUNNER_REGISTRY.ids()
    if not ids:
        raise RuntimeError("no env_runner adapter is registered; import the factonio package first")
    if not isinstance(value, Mapping):
        raise ValueError("runtime must be a mapping with a 'runner' key")
    runner_id = value.get("runner")
    if not isinstance(runner_id, str) or not ENV_RUNNER_REGISTRY.has(runner_id):
        raise ValueError(f"runtime.runner must be one of {', '.join(ids)}")
    config = ENV_RUNNER_REGISTRY.get(runner_id).validate_config(value)
    _require(isinstance(config, EnvRunnerConfig) and config.runner == runner_id,
             f"env_runner adapter {runner_id!r} returned a config for another runner")
    return config


def _report_bound(threshold: ReportThreshold, value: Any, what: str) -> Optional[float]:
    """``value`` as an effective bound of ``threshold``: ``None`` or a finite non-negative ``float``, at most 100 on a
    percentage metric, else ``ValueError``."""
    _require(is_report_bound(value), f"{what} must be null or a finite non-negative number")
    if value is None:
        return None
    _require(value <= 100 or _PERCENT_METRIC_RE.search(threshold.metric) is None, f"{what} must be at most 100")
    return float(value)


def validate_report_parser(parser: Any) -> ReportParser:
    """``parser`` unchanged when its metadata is well formed, else ``ValueError``: a `STACK_PACK_ID_RE` id, unique
    lowercase ``.ext`` suffixes and known hook kinds (at least one each), a positive integer ``max_bytes`` and
    uniquely keyed `ReportThreshold` records whose defaults are valid bounds; an optional
    ``supports_required_attributes`` / ``supports_required_events`` / ``supports_quarantined_tests`` /
    ``supports_journeys`` must be a ``bool``."""
    _require(isinstance(parser, ReportParser), "report parser must implement ports.ReportParser")
    pid = parser.id
    _require(isinstance(pid, str) and STACK_PACK_ID_RE.fullmatch(pid) is not None,
             f"report parser id must match {STACK_PACK_ID_RE.pattern}")
    _require_tokens(parser.suffixes, _REPORT_SUFFIX_RE, f"report parser {pid!r} suffixes")
    kinds = parser.hook_kinds
    _require(isinstance(kinds, tuple) and all(k in HOOK_KINDS for k in kinds) and len(set(kinds)) == len(kinds),
             f"report parser {pid!r} hook_kinds must be a tuple of distinct hook kinds")
    _require(len(parser.suffixes) > 0 and len(kinds) > 0, f"report parser {pid!r} needs a suffix and a hook kind")
    _require(type(parser.max_bytes) is int and parser.max_bytes > 0,
             f"report parser {pid!r} max_bytes must be a positive integer")
    thresholds = parser.thresholds
    _require(isinstance(thresholds, tuple) and all(isinstance(t, ReportThreshold) for t in thresholds)
             and len({t.key for t in thresholds}) == len(thresholds),
             f"report parser {pid!r} thresholds must be a tuple of uniquely keyed ReportThreshold")
    for threshold in thresholds:
        _report_bound(threshold, threshold.default, f"report parser {pid!r} threshold {threshold.key} default")
    for flag in ("supports_required_attributes", "supports_required_events", "supports_quarantined_tests",
                 "supports_journeys"):
        _require(not hasattr(parser, flag) or type(getattr(parser, flag)) is bool,
                 f"report parser {pid!r} {flag} must be a boolean")
    return parser


def _effective_thresholds(parser: ReportParser, raw: Any) -> dict[str, Optional[float]]:
    """Every published bound, ``raw`` over the default, except an unbounded ``opt_in`` one (absent from the canonical
    ``report``, so adding an ``opt_in`` threshold to a parser keeps existing approval digests byte-identical)."""
    published = {t.key: t for t in parser.thresholds}
    _require(isinstance(raw, Mapping) and all(k in published for k in raw),
             f"report.thresholds must be a mapping with keys among {', '.join(published) or 'none'}")
    bounds = {key: _report_bound(t, raw.get(key, t.default), f"report.thresholds.{key}") for key, t in published.items()}
    return {key: bound for key, bound in bounds.items() if bound is not None or not published[key].opt_in}


def _is_attribute_key(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_REQUIRED_ATTRIBUTE_CHARS and value.isprintable()


def _required_attributes(parser: ReportParser, value: Mapping[str, Any]) -> tuple[str, ...]:
    """The sorted ``required_attributes`` of a ``report`` object (``()`` when absent): only a parser whose
    ``supports_required_attributes`` is ``True`` takes them, as a list of 1 to `MAX_REQUIRED_ATTRIBUTES` distinct,
    non-empty, printable strings of at most `MAX_REQUIRED_ATTRIBUTE_CHARS` characters."""
    if "required_attributes" not in value:
        return ()
    _require(getattr(parser, "supports_required_attributes", False) is True,
             f"report parser {parser.id!r} does not support required_attributes")
    keys = value["required_attributes"]
    _require(isinstance(keys, list) and 0 < len(keys) <= MAX_REQUIRED_ATTRIBUTES
             and all(_is_attribute_key(k) for k in keys) and len(set(keys)) == len(keys),
             f"report.required_attributes must be a list of 1 to {MAX_REQUIRED_ATTRIBUTES} distinct non-empty "
             f"printable strings of at most {MAX_REQUIRED_ATTRIBUTE_CHARS} characters")
    return tuple(sorted(keys))


def _required_event(index: int, entry: Any) -> RequiredEvent:
    what = f"report.required_events[{index}]"
    _require(isinstance(entry, Mapping) and all(k in ("name", "attributes") for k in entry)
             and _is_attribute_key(entry.get("name")),
             f"{what} must be an object with a non-empty printable name of at most {MAX_REQUIRED_ATTRIBUTE_CHARS} "
             f"characters and optional attributes")
    keys = entry.get("attributes", [])
    _require(isinstance(keys, list) and len(keys) <= MAX_REQUIRED_ATTRIBUTES and all(map(_is_attribute_key, keys)),
             f"{what}.attributes must be a list of at most {MAX_REQUIRED_ATTRIBUTES} non-empty printable strings of "
             f"at most {MAX_REQUIRED_ATTRIBUTE_CHARS} characters")
    return RequiredEvent(entry["name"], tuple(sorted(set(keys))))


def _required_events(parser: ReportParser, value: Mapping[str, Any]) -> tuple[RequiredEvent, ...]:
    """The ``required_events`` of a ``report`` object sorted by name (``()`` when absent): only a parser whose
    ``supports_required_events`` is ``True`` takes them, as a list of 1 to `MAX_REQUIRED_EVENTS` objects with a
    unique `_is_attribute_key` ``name`` and optional ``attributes`` (at most `MAX_REQUIRED_ATTRIBUTES` such keys,
    deduplicated and sorted)."""
    if "required_events" not in value:
        return ()
    _require(getattr(parser, "supports_required_events", False) is True,
             f"report parser {parser.id!r} does not support required_events")
    entries = value["required_events"]
    _require(isinstance(entries, list) and 0 < len(entries) <= MAX_REQUIRED_EVENTS,
             f"report.required_events must be a list of 1 to {MAX_REQUIRED_EVENTS} event objects")
    events = [_required_event(i, entry) for i, entry in enumerate(entries)]
    _require(len({event.name for event in events}) == len(events), "report.required_events names must be unique")
    return tuple(sorted(events, key=lambda event: event.name))


def _quarantined_test(index: int, entry: Any) -> QuarantinedTest:
    what = f"report.quarantined_tests[{index}]"
    _require(isinstance(entry, Mapping) and set(entry) == QUARANTINED_TEST_KEYS,
             f"{what} must be an object with exactly the keys {', '.join(sorted(QUARANTINED_TEST_KEYS))}")
    try:
        return QuarantinedTest(entry["test"], entry["owner"], entry["expires_at"], entry["reason"])
    except ValueError as exc:
        raise ValueError(f"{what}: {exc}") from None


def _quarantined_tests(parser: ReportParser, value: Mapping[str, Any]) -> tuple[QuarantinedTest, ...]:
    """The ``quarantined_tests`` of a ``report`` object sorted by test id (``()`` when absent): only a parser whose
    ``supports_quarantined_tests`` is ``True`` takes them, as a list of 1 to `ports.MAX_QUARANTINED_TESTS`
    `ports.QuarantinedTest` objects with unique ``test`` ids."""
    if "quarantined_tests" not in value:
        return ()
    _require(getattr(parser, "supports_quarantined_tests", False) is True,
             f"report parser {parser.id!r} does not support quarantined_tests")
    entries = value["quarantined_tests"]
    _require(isinstance(entries, list) and 0 < len(entries) <= MAX_QUARANTINED_TESTS,
             f"report.quarantined_tests must be a list of 1 to {MAX_QUARANTINED_TESTS} quarantine objects")
    tests = [_quarantined_test(i, entry) for i, entry in enumerate(entries)]
    _require(len({q.test for q in tests}) == len(tests), "report.quarantined_tests test ids must be unique")
    return tuple(sorted(tests, key=lambda q: q.test))


def _journeys(parser: ReportParser, value: Mapping[str, Any]) -> tuple[JourneyContract, ...]:
    """The ``journeys`` of a ``report`` object (`journey_contract.validate_journeys`): required by a parser whose
    ``supports_journeys`` is ``True`` and rejected by every other one."""
    supports = getattr(parser, "supports_journeys", False) is True
    if not supports:
        _require("journeys" not in value, f"report parser {parser.id!r} does not support journeys")
        return ()
    _require("journeys" in value, f"report parser {parser.id!r} requires journeys")
    return validate_journeys(value["journeys"])


def validate_report_config(value: Any, *, hook_kind: str) -> ReportConfig:
    """The `ReportConfig` of a Harness hook ``report`` object on a ``hook_kind`` hook, with every threshold the
    parser publishes filled from its default unless given (an explicit ``null`` unbounds it).

    ``RuntimeError`` when no parser is registered (the package ``__init__`` never ran); ``ValueError`` on a
    non-mapping, a key other than ``parser`` / ``path`` / ``thresholds`` / ``required_attributes`` /
    ``required_events`` / ``quarantined_tests`` / ``journeys``, an unregistered
    parser, a hook kind the parser does not support, a path `validators.validate_runner_rel_path` rejects (``.git`` /
    ``.factonio`` included) or without the parser's suffix, an unknown threshold, an invalid bound or invalid
    ``required_attributes`` (`_required_attributes`), ``required_events`` (`_required_events`) or
    ``quarantined_tests`` (`_quarantined_tests`) or ``journeys`` (`_journeys`)."""
    ids = REPORT_PARSER_REGISTRY.ids()
    if not ids:
        raise RuntimeError("no report_parser adapter is registered; import the factonio package first")
    _require(isinstance(value, Mapping) and all(k in REPORT_CONFIG_KEYS for k in value),
             "report must be a mapping with parser, path and optional thresholds / required_attributes / "
             "required_events / quarantined_tests / journeys keys")
    parser_id = value.get("parser")
    _require(isinstance(parser_id, str) and REPORT_PARSER_REGISTRY.has(parser_id),
             f"report.parser must be one of {', '.join(ids)}")
    parser = validate_report_parser(REPORT_PARSER_REGISTRY.get(parser_id))
    _require(hook_kind in parser.hook_kinds,
             f"report parser {parser_id!r} supports only {', '.join(parser.hook_kinds)} hooks")
    path = validate_runner_rel_path(value.get("path"), "report.path", allowed_suffixes=parser.suffixes)
    return ReportConfig(parser_id, path, _effective_thresholds(parser, value.get("thresholds", {})),
                        _required_attributes(parser, value), _required_events(parser, value),
                        _quarantined_tests(parser, value), _journeys(parser, value))


def validate_formal_config(value: Any) -> FormalBackendConfig:
    """The `FormalBackendConfig` of a formal trace config, validated by the `FormalBackend` its optional ``backend``
    key names (`DEFAULT_FORMAL_BACKEND` when omitted), which receives the config without that key.

    ``RuntimeError`` when no backend is registered; ``ValueError`` on a non-mapping, an unregistered or non-string
    ``backend``, an invalid config or a backend returning a config for another backend id."""
    ids = FORMAL_BACKEND_REGISTRY.ids()
    if not ids:
        raise RuntimeError("no formal_backend adapter is registered; import the factonio package first")
    _require(isinstance(value, Mapping), "formal trace config must be a mapping")
    raw = dict(value)
    backend_id = raw.pop("backend", DEFAULT_FORMAL_BACKEND)
    _require(isinstance(backend_id, str) and FORMAL_BACKEND_REGISTRY.has(backend_id),
             f"formal trace config backend must be one of {', '.join(ids)}; got {scrub_public(backend_id)!r}")
    config = FORMAL_BACKEND_REGISTRY.get(backend_id).validate_config(raw)
    _require(isinstance(config, FormalBackendConfig) and config.backend == backend_id,
             f"formal_backend adapter {backend_id!r} returned a config for another backend")
    return config
