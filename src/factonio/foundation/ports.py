"""Foundation-layer ports: the `ForgeAdapter`, `EnvRunner`, `ReportParser` and `FormalBackend` protocols, the
declarative `StackPack` record and their normalized, immutable data shapes.

Stdlib only and zero I/O. Core modules depend on this port (and `registries`), never on a concrete
``adapters.forges.*`` module; adapters translate one forge CLI (``gh``, ``glab``, ``git``) into these shapes and
make no policy decisions. A Change is a GitHub pull request, a GitLab merge request or a local branch; its
``change_id`` is a positive ``int`` on numbered forges and the branch name on ``local``.
"""

from __future__ import annotations

import math
import re
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Collection, Literal, Mapping, Optional, Protocol, Sequence, Union, runtime_checkable

from .journey_contract import JourneyContract, JourneyEvidence

ChangeId = Union[int, str]

# Normalized vocabularies every adapter maps its forge's states onto.
CHANGE_STATES: tuple[str, ...] = ("open", "merged", "closed")
CHECK_STATUSES: tuple[str, ...] = ("pass", "fail", "pending", "skipped")


class ForgeError(RuntimeError):
    """A forge command failed or returned something unusable (exit code, invalid JSON, readback mismatch)."""


class ChangeCreatedError(ForgeError):
    """The forge created the Change, but reading it back failed: callers must still report it as created."""

    def __init__(self, message: str, *, url: Optional[str] = None) -> None:
        super().__init__(message)
        self.url = url


def _require_member(value: str, allowed: tuple[str, ...], what: str) -> None:
    if value not in allowed:
        raise ValueError(f"{what} must be one of {', '.join(allowed)}; got {value!r}")


@dataclass(frozen=True)
class RepoIdentity:
    """A repository on one forge; ``host`` is ``None`` on the forge's default host (and always on ``local``)."""

    forge: str
    host: Optional[str]
    path: str
    slug: str
    local_only: bool = False


@dataclass(frozen=True)
class ChangeCheck:
    """One CI check; ``optional`` checks never block (e.g. GitLab ``allow_failure``); adapters set ``duration_s`` only
    to a finite non-negative wall time (`vocabulary.duration_or_none`) and ``raw`` to the forge's verbatim conclusion /
    state (``status`` normalizes it, e.g. GitHub NEUTRAL is ``pass``)."""

    name: str
    status: str
    url: Optional[str] = None
    optional: bool = False
    duration_s: Optional[float] = None
    raw: Optional[str] = None

    def __post_init__(self) -> None:
        _require_member(self.status, CHECK_STATUSES, "check status")


@dataclass(frozen=True)
class ReviewThread:
    """One unresolved review thread / resolvable discussion."""

    thread_id: str
    author: str
    body: str
    path: Optional[str] = None
    is_review_bot: bool = False
    comment_id: Optional[int] = None


@dataclass(frozen=True)
class ChangeState:
    """Live, read-only state of one Change. ``mergeable`` / ``approved`` are ``None`` when the forge cannot tell;
    ``had_previous_passing_ci`` is whether an earlier commit of the Change had passing CI (a flake signal).
    ``is_cross_repository`` is ``None`` when the forge cannot tell; callers treat that as a fork."""

    forge: str
    change_id: ChangeId
    state: str
    head_sha: str
    head_branch: str
    base_branch: str
    draft: bool = False
    mergeable: Optional[bool] = None
    approved: Optional[bool] = None
    checks: tuple[ChangeCheck, ...] = ()
    review_threads: tuple[ReviewThread, ...] = ()
    url: Optional[str] = None
    had_previous_passing_ci: bool = False
    is_cross_repository: Optional[bool] = None

    def __post_init__(self) -> None:
        _require_member(self.state, CHANGE_STATES, "change state")

    @property
    def is_open(self) -> bool:
        return self.state == "open"


@dataclass(frozen=True)
class CreateChangeReq:
    repo: RepoIdentity
    head_branch: str
    base_branch: str
    head_sha: str
    title: str
    body: str = ""
    draft: bool = False
    checkout: Optional[Path] = None


@dataclass(frozen=True)
class ChangeSummary:
    """One listed Change. ``is_cross_repository`` is ``None`` when the forge cannot tell; callers treat that as a fork."""

    change_id: ChangeId
    head_branch: str
    base_branch: str
    head_sha: str
    title: str = ""
    draft: bool = False
    url: Optional[str] = None
    state: str = "open"
    is_cross_repository: Optional[bool] = None

    def __post_init__(self) -> None:
        _require_member(self.state, CHANGE_STATES, "change state")


@dataclass(frozen=True)
class LandReq:
    """Land ``change_id`` only while its head is exactly ``expected_head_sha`` (``method``: merge / squash / rebase;
    the local forge also lands ``fast-forward``)."""

    repo: RepoIdentity
    change_id: ChangeId
    expected_head_sha: str
    method: str
    base_branch: Optional[str] = None
    delete_branch: bool = False
    commit_title: Optional[str] = None
    checkout: Optional[Path] = None


@dataclass(frozen=True)
class LandResult:
    ok: bool
    change_id: ChangeId
    method: str
    merged: bool
    landed_sha: Optional[str] = None
    url: Optional[str] = None
    error: Optional[str] = None
    refused: bool = field(init=False)
    state: str = field(init=False)

    def __post_init__(self) -> None:
        refused = not self.ok and not self.merged
        state = "MERGED" if self.merged else ("REFUSED" if refused else "QUEUED")
        object.__setattr__(self, "refused", refused)
        object.__setattr__(self, "state", state)


@dataclass(frozen=True)
class CloseChangeReq:
    repo: RepoIdentity
    change_id: ChangeId
    reason: str
    comment: Optional[str] = None
    delete_branch: bool = False
    expected_head_sha: Optional[str] = None
    checkout: Optional[Path] = None


@dataclass(frozen=True)
class CloseChangeResult:
    """``head_*`` describe the Change as last read back; ``is_cross_repository`` ``None`` (unknown) is a fork."""
    ok: bool
    change_id: ChangeId
    closed: bool
    already_closed: bool = False
    head_sha: Optional[str] = None
    error: Optional[str] = None
    head_branch: Optional[str] = None
    is_cross_repository: Optional[bool] = None


@dataclass(frozen=True)
class RepoMetadata:
    default_branch: str
    visibility: Optional[str] = None
    url: Optional[str] = None
    has_required_checks: Optional[bool] = None
    merge_method: Optional[str] = None


@dataclass(frozen=True)
class IssueSummary:
    number: int
    title: str
    body: str = ""
    labels: tuple[str, ...] = ()
    url: Optional[str] = None


@dataclass(frozen=True)
class ForgeCardSnippets:
    """Shell-quoted, copy-pasteable commands for Build / Verify Card bodies; empty when the forge has none."""

    view_diff: str = ""
    checkout: str = ""
    create_change: str = ""


@dataclass(frozen=True)
class DoctorCheck:
    """One ``hermes factonio doctor`` probe: run ``tool`` with ``args``; ``required`` failures fail the doctor."""

    name: str
    tool: str
    args: tuple[str, ...] = field(default_factory=tuple)
    required: bool = True
    hint: str = ""


@runtime_checkable
class ForgeAdapter(Protocol):
    id: str
    workflow_globs: tuple[str, ...]
    default_host: Optional[str]

    def parse_spec(self, spec: str, *, host: Optional[str] = None) -> RepoIdentity: ...

    def repo_url(self, repo: RepoIdentity) -> Optional[str]: ...

    def change_url(self, repo: RepoIdentity, change_id: ChangeId) -> Optional[str]: ...

    def issue_url(self, repo: RepoIdentity, number: int) -> Optional[str]: ...

    def parse_origin_url(self, url: str) -> Optional[RepoIdentity]: ...

    def inspect_repo(self, repo: RepoIdentity, *, checkout: Optional[Path] = None) -> RepoMetadata: ...

    def clone_repo(self, repo: RepoIdentity, dest: Path) -> None: ...

    def inspect_change(
        self, repo: RepoIdentity, change_id: ChangeId, *, checkout: Optional[Path] = None,
        base_branch: Optional[str] = None,
    ) -> ChangeState: ...

    def create_change(self, req: CreateChangeReq) -> ChangeSummary: ...

    def land_change(self, req: LandReq) -> LandResult: ...

    def close_change(self, req: CloseChangeReq) -> CloseChangeResult: ...

    def retarget_change(self, repo: RepoIdentity, change_id: ChangeId, base_branch: str) -> None: ...

    def list_open_changes(
        self, repo: RepoIdentity, *, checkout: Optional[Path] = None, base_branch: Optional[str] = None,
    ) -> tuple[ChangeSummary, ...]: ...

    def list_changes(self, repo: RepoIdentity, *, checkout: Optional[Path] = None) -> tuple[ChangeSummary, ...]:
        """Every Change in any state (open, merged, closed) with its ``state`` and ``is_cross_repository``."""
        ...

    def fetch_change_refspec(self, repo: RepoIdentity, change_id: ChangeId) -> Optional[str]: ...

    def list_open_issues(self, repo: RepoIdentity, *, limit: int = 100) -> tuple[IssueSummary, ...]: ...

    def card_snippets(
        self, repo: RepoIdentity, *, change_id: Optional[ChangeId] = None, branch: Optional[str] = None,
        base_branch: Optional[str] = None,
    ) -> ForgeCardSnippets: ...

    def doctor_checks(self) -> tuple[DoctorCheck, ...]: ...



@dataclass(frozen=True)
class StackHookDefault:
    """One always-``optional`` fallback hook a `StackPack` scaffolds; a configured ``capability`` of ``category``
    replaces ``command``."""

    name: str
    kind: str
    command: str
    category: str
    capability: str
    description: str
    optional: bool = True


@dataclass(frozen=True)
class StackDepTree:
    """One default `dep_cache` tree of a `StackPack`: the setup ``installer`` argv prefix whose step fills ``dir``
    (relative to that step's ``cwd``), keyed by the content of its ``lockfiles`` and the first stdout line of its
    toolchain ``probe`` argv (``()``: none), so an in-place toolchain upgrade misses."""

    installer: tuple[str, ...]
    dir: str
    lockfiles: tuple[str, ...]
    probe: tuple[str, ...] = ()


@dataclass(frozen=True)
class StackToolkitEntry:
    """One canonical tool of a `StackPack` ``toolkit``: a capability ``tool`` id filling a hook ``kind``, and the
    starter ``hook`` name that scaffolds it (``None``: metadata only)."""

    tool: str
    kind: str
    hook: Optional[str]


@dataclass(frozen=True)
class StackPack:
    """Declarative metadata of one built-in stack (validated by `registries.validate_stack_pack`): detection
    tokens and manifests (``*.ext`` matches by suffix), fallback hooks (only on ``optional_hooks`` stacks), safe
    ``cache_env`` templates (frozen into a read-only mapping), the ``slotted_cache_env`` subset of its names each
    concurrent process gets its own ``slot-<n>`` of, ``regenerable_dirs`` pruned from discovery, an optional
    fallback ``mutation_template``, its default ``dep_cache`` trees and its canonical ``toolkit``."""

    id: str
    label: str
    stack_tokens: tuple[str, ...] = ()
    manifests: tuple[str, ...] = ()
    optional_hooks: bool = False
    default_hooks: tuple[StackHookDefault, ...] = ()
    cache_env: Mapping[str, str] = field(default_factory=dict, hash=False)  # MappingProxyType is unhashable
    slotted_cache_env: tuple[str, ...] = ()
    regenerable_dirs: tuple[str, ...] = ()
    mutation_template: Optional[str] = None
    dep_cache: tuple[StackDepTree, ...] = ()
    toolkit: tuple[StackToolkitEntry, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "cache_env", MappingProxyType(dict(self.cache_env)))


class EnvRunnerError(RuntimeError):
    """An `EnvRunner` cannot open a session or run a command safely (missing tool, unsafe or malformed config)."""


_MAX_OPTION_DEPTH = 32


def _check_depth(depth: int) -> int:
    """``depth + 1``, else ``ValueError`` once nested options pass `_MAX_OPTION_DEPTH` (never ``RecursionError``)."""
    if depth >= _MAX_OPTION_DEPTH:
        raise ValueError("formal options exceed maximum nesting depth")
    return depth + 1


def _thaw(value: Any, depth: int = 0) -> Any:
    """A plain JSON-shaped copy: mappings become ``dict`` and tuples / lists become ``list``, recursively."""
    if isinstance(value, Mapping):
        depth = _check_depth(depth)
        return {k: _thaw(v, depth) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        depth = _check_depth(depth)
        return [_thaw(v, depth) for v in value]
    return value


def _keyed_options(ident: Any, options: Any, what: str, key: str) -> Mapping[str, Any]:
    """``options`` frozen into a read-only mapping for a ``{key: ident, **options}`` config object, else
    ``ValueError``: ``ident`` is a non-empty string and ``options`` a mapping that never repeats ``key``."""
    if not isinstance(ident, str) or not ident:
        raise ValueError(f"{what} {key} must be a non-empty string")
    if not isinstance(options, Mapping) or key in options:
        raise ValueError(f"{what} options must be a mapping without a {key!r} key")
    return MappingProxyType(dict(options))


def _deep_freeze(value: Any, depth: int = 0) -> Any:
    """A detached read-only copy: mappings become ``MappingProxyType`` and lists / tuples ``tuple``, recursively."""
    if isinstance(value, Mapping):
        depth = _check_depth(depth)
        return MappingProxyType({k: _deep_freeze(v, depth) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        depth = _check_depth(depth)
        return tuple(_deep_freeze(v, depth) for v in value)
    return value


@dataclass(frozen=True)
class EnvRunnerConfig:
    """A validated Harness ``runtime``: the registered ``runner`` id plus its runner-specific ``options`` (frozen
    into a read-only mapping; ``options`` never repeats ``runner``)."""

    runner: str
    options: Mapping[str, Any] = field(default_factory=dict, hash=False)  # MappingProxyType is unhashable

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", _keyed_options(self.runner, self.options, "runtime", "runner"))

    def to_dict(self) -> dict[str, Any]:
        """The canonical ``runtime`` object: ``{"runner": ..., **options}`` as plain, mutable JSON values."""
        return {"runner": self.runner, **_thaw(self.options)}


@dataclass(frozen=True)
class EnvCommandResult:
    """One command run by an `EnvSession`; the digests cover the raw output bytes, ``stdout`` / ``stderr`` are
    decoded tails."""

    command: Any
    exit_code: Optional[int]
    ok: bool
    timed_out: bool
    duration_s: float
    stdout: str
    stderr: str
    stdout_sha256: str
    stderr_sha256: str

    def __post_init__(self) -> None:
        if isinstance(self.command, list):
            object.__setattr__(self, "command", tuple(self.command))

    def to_dict(self) -> dict[str, Any]:
        """The Harness command-result dict (an argv ``command`` as a ``list``)."""
        return {
            "command": list(self.command) if isinstance(self.command, tuple) else self.command,
            "exit_code": self.exit_code,
            "ok": self.ok,
            "timed_out": self.timed_out,
            "duration_s": self.duration_s,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_sha256": self.stdout_sha256,
            "stderr_sha256": self.stderr_sha256,
        }


@runtime_checkable
class EnvSession(Protocol):
    """An open execution environment: a shell-string ``command`` runs via ``sh -c``, an argv never through a shell.
    Every ``unset_env`` name is unset in the command, including values the runtime itself would set."""

    runner_id: str

    def run(
        self, command: Union[str, Sequence[str]], *, cwd: Path, timeout: Union[int, float],
        env: Optional[Mapping[str, str]] = None, unset_env: Collection[str] = (),
    ) -> EnvCommandResult: ...


@runtime_checkable
class EnvRunner(Protocol):
    """One registered runtime (``host``, ``mise``, ``devcontainer``): ``validate_config`` raises ``ValueError`` on
    an invalid ``runtime`` object; ``open_session`` raises `EnvRunnerError` and releases every resource it opened."""

    id: str

    def validate_config(self, raw: Mapping[str, Any]) -> EnvRunnerConfig: ...

    def open_session(self, repo_root: Path, config: EnvRunnerConfig) -> AbstractContextManager[EnvSession]: ...


REPORT_THRESHOLD_DIRECTIONS: tuple[str, ...] = ("max", "min")
MAX_REPORT_FINDINGS = 20


class ReportParseError(ValueError):
    """A report is malformed, of an unsupported version, over the parser's byte cap or holds a non-finite number."""


def is_finite_number(value: Any) -> bool:
    """An ``int`` or ``float`` (never a ``bool``) that is neither ``NaN``, infinite nor too large for a float."""
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def is_report_bound(value: Any) -> bool:
    """``None`` (unbounded / undefined) or a finite non-negative number: a report threshold or metric value."""
    return value is None or (is_finite_number(value) and value >= 0)


def _require_text(value: Any, what: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string")


def _require_tuple_of(value: Any, kind: type, what: str) -> None:
    if not isinstance(value, tuple) or not all(isinstance(item, kind) for item in value):
        raise ValueError(f"{what} must be a tuple of {kind.__name__}")


def _require_bools(owner: Any, names: tuple[str, ...], what: str) -> None:
    bad = [name for name in names if type(getattr(owner, name)) is not bool]
    if bad:
        raise ValueError(f"{what} {', '.join(bad)} must be booleans")


def _frozen_bounds(values: Any, what: str) -> Mapping[str, Optional[float]]:
    """``values`` as a read-only ``{non-empty str: is_report_bound}`` mapping, else ``ValueError``."""
    if not isinstance(values, Mapping):
        raise ValueError(f"{what} must be a mapping")
    for key, value in values.items():
        _require_text(key, f"{what} key")
        if not is_report_bound(value):
            raise ValueError(f"{what} {key!r} must be null or a finite non-negative number")
    return MappingProxyType(dict(values))


@dataclass(frozen=True)
class ReportThreshold:
    """One bound a `ReportParser` publishes: ``key`` is ``<direction>_<metric>``; a ``max`` bound fails a metric above
    it, a ``min`` bound one below it; ``default`` (``None``: unbounded) applies when a config omits ``key``. An
    ``opt_in`` bound (``default`` must be ``None``) is effective only when a config sets it to a number, so adding one
    leaves existing canonical ``report`` objects (and approval digests) unchanged."""

    key: str
    metric: str
    direction: Literal["max", "min"]
    default: Optional[float] = None
    opt_in: bool = False

    def __post_init__(self) -> None:
        _require_member(self.direction, REPORT_THRESHOLD_DIRECTIONS, "report threshold direction")
        _require_text(self.metric, "report threshold metric")
        if self.key != f"{self.direction}_{self.metric}":
            raise ValueError(f"report threshold key must be '{self.direction}_{self.metric}'")
        if not is_report_bound(self.default):
            raise ValueError(f"report threshold {self.key} default must be null or a finite non-negative number")
        if type(self.opt_in) is not bool:
            raise ValueError(f"report threshold {self.key} opt_in must be a boolean")
        if self.opt_in and self.default is not None:
            raise ValueError(f"report threshold {self.key} opt_in requires a null default")


@dataclass(frozen=True)
class ReportFinding:
    """One actionable report item; the parser scrubs, single-lines and caps its text."""

    rule: str
    level: str
    message: str
    path: Optional[str] = None
    line: Optional[int] = None

    def __post_init__(self) -> None:
        texts = (self.rule, self.level, self.message, "" if self.path is None else self.path)
        if not all(isinstance(text, str) for text in texts):
            raise ValueError("report finding rule, level, message and path must be strings")
        if self.line is not None and (type(self.line) is not int or self.line < 1):
            raise ValueError("report finding line must be null or a positive integer")


def _is_line_set(value: Any) -> bool:
    return type(value) is frozenset and all(type(line) is int and line > 0 for line in value)


@dataclass(frozen=True)
class FileLineCoverage:
    """One file's instrumented lines: ``covered`` were hit at least once, ``missed`` never; disjoint sets of positive
    line numbers."""

    covered: frozenset[int]
    missed: frozenset[int]

    def __post_init__(self) -> None:
        if not (_is_line_set(self.covered) and _is_line_set(self.missed)):
            raise ValueError("file line coverage covered and missed must be frozensets of positive integers")
        if self.covered & self.missed:
            raise ValueError("file line coverage covered and missed must be disjoint")


def _frozen_line_coverage(values: Any) -> Optional[Mapping[str, FileLineCoverage]]:
    """``None``, or ``values`` as a read-only ``{non-empty NUL-free str: FileLineCoverage}`` mapping."""
    if values is None:
        return None
    ok = isinstance(values, Mapping) and all(
        isinstance(k, str) and k and "\0" not in k and isinstance(v, FileLineCoverage) for k, v in values.items())
    if not ok:
        raise ValueError("report line_coverage must map non-empty NUL-free paths to FileLineCoverage")
    return MappingProxyType(dict(values))


def _frozen_attribute_presence(values: Any) -> Optional[Mapping[str, int]]:
    """``None``, or ``values`` as a read-only ``{non-empty str: non-negative int}`` mapping (never a ``bool``)."""
    if values is None:
        return None
    ok = isinstance(values, Mapping) and all(
        isinstance(k, str) and k and type(v) is int and v >= 0 for k, v in values.items())
    if not ok:
        raise ValueError("report attribute_presence must map non-empty keys to non-negative integers")
    return MappingProxyType(dict(values))


@dataclass(frozen=True)
class EventPresence:
    """One span event name's tally in a report: ``count`` (positive) occurrences and the read-only ``attributes``
    (event attribute key -> number of those occurrences carrying it, each ``0..count``)."""

    count: int
    attributes: Mapping[str, int] = field(hash=False)  # MappingProxyType is unhashable

    def __post_init__(self) -> None:
        if type(self.count) is not int or self.count < 1:
            raise ValueError("event presence count must be a positive integer")
        ok = isinstance(self.attributes, Mapping) and all(
            isinstance(k, str) and k and type(v) is int and 0 <= v <= self.count for k, v in self.attributes.items())
        if not ok:
            raise ValueError("event presence attributes must map non-empty keys to integers from 0 to count")
        object.__setattr__(self, "attributes", MappingProxyType(dict(self.attributes)))


def _frozen_event_presence(values: Any) -> Optional[Mapping[str, EventPresence]]:
    """``None``, or ``values`` as a read-only ``{non-empty str: EventPresence}`` mapping."""
    if values is None:
        return None
    ok = isinstance(values, Mapping) and all(
        isinstance(k, str) and k and isinstance(v, EventPresence) for k, v in values.items())
    if not ok:
        raise ValueError("report event_presence must map non-empty event names to EventPresence")
    return MappingProxyType(dict(values))


_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ReportSummary:
    """A parsed report: read-only ``metrics`` (``None`` when undefined, e.g. a score over zero mutants), at most
    `MAX_REPORT_FINDINGS` ``findings`` and ``finding_count``, the true number of actionable items; a coverage parser
    also sets the read-only per-file ``line_coverage`` and an attribute-aware parser the read-only
    ``attribute_presence`` (attribute key -> number of items carrying it) and ``event_presence`` (span event name ->
    `EventPresence`); all three are ``None`` for every other parser, as is ``journey_evidence`` (the raw samples of
    a ``journey_perf`` report, never a verdict). ``findings_digest`` is the lowercase hex
    order-independent multiset hash of every actionable item before truncation (``None`` when the parser computes
    none), so two reports with the same capped ``findings`` still differ when any later item does."""

    parser: str
    metrics: Mapping[str, Optional[float]] = field(hash=False)  # MappingProxyType is unhashable
    findings: tuple[ReportFinding, ...]
    finding_count: int
    line_coverage: Optional[Mapping[str, FileLineCoverage]] = field(default=None, hash=False)
    attribute_presence: Optional[Mapping[str, int]] = field(default=None, hash=False)
    event_presence: Optional[Mapping[str, EventPresence]] = field(default=None, hash=False)
    findings_digest: Optional[str] = None
    journey_evidence: Optional[JourneyEvidence] = None

    def __post_init__(self) -> None:
        _require_text(self.parser, "report parser")
        if self.journey_evidence is not None and not isinstance(self.journey_evidence, JourneyEvidence):
            raise ValueError("report journey_evidence must be None or JourneyEvidence")
        if self.findings_digest is not None and (
                not isinstance(self.findings_digest, str) or _SHA256_HEX_RE.fullmatch(self.findings_digest) is None):
            raise ValueError("report findings_digest must be None or a 64-character lowercase hex string")
        object.__setattr__(self, "metrics", _frozen_bounds(self.metrics, "report metric"))
        _require_tuple_of(self.findings, ReportFinding, "report findings")
        if len(self.findings) > MAX_REPORT_FINDINGS:
            raise ValueError(f"a report summary holds at most {MAX_REPORT_FINDINGS} findings")
        if type(self.finding_count) is not int or self.finding_count < len(self.findings):
            raise ValueError("report finding_count must be an integer of at least the number of findings")
        object.__setattr__(self, "line_coverage", _frozen_line_coverage(self.line_coverage))
        object.__setattr__(self, "attribute_presence", _frozen_attribute_presence(self.attribute_presence))
        object.__setattr__(self, "event_presence", _frozen_event_presence(self.event_presence))


def _require_sorted_keys(values: tuple[str, ...], what: str) -> None:
    _require_tuple_of(values, str, what)
    if list(values) != sorted(set(values)) or "" in values:
        raise ValueError(f"{what} must be sorted, distinct and non-empty")


@dataclass(frozen=True)
class RequiredEvent:
    """One ``required_events`` entry: a span event ``name`` the report must contain and the sorted, distinct
    ``attributes`` every occurrence of it must carry."""

    name: str
    attributes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.name, "report required event name")
        _require_sorted_keys(self.attributes, "report required event attributes")


MAX_QUARANTINED_TESTS = 64
# The JSON array of active quarantined test ids handed to a hook's command (see `harness.runtime.hook_env`).
QUARANTINED_TESTS_ENV = "FACTONIO_QUARANTINED_TESTS"
# A journey_perf hook's canonical contracts (JSON array) and the checkout HEAD its evidence must measure.
JOURNEY_CONTRACTS_ENV = "FACTONIO_JOURNEY_CONTRACTS"
HEAD_SHA_ENV = "FACTONIO_HEAD_SHA"
MAX_QUARANTINE_HORIZON_DAYS = 90
_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _is_single_line(value: Any, max_chars: int) -> bool:
    """A printable (no control character, NUL or line break) string of ``1..max_chars`` characters with no
    surrounding whitespace."""
    return isinstance(value, str) and 0 < len(value) <= max_chars and value.isprintable() and value == value.strip()


def parse_iso_date(value: Any) -> Optional[date]:
    """The calendar `date` of an exact ``YYYY-MM-DD`` string (ASCII digits, a real calendar day), else ``None``."""
    if not isinstance(value, str) or _ISO_DATE_RE.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class QuarantinedTest:
    """One owner-approved ``quarantined_tests`` entry of a ``junit`` report: the exact canonical ``test`` id (no
    ``classname.name`` fallback), its ``owner``, the UTC ``expires_at`` day (``YYYY-MM-DD``) and the ``reason``."""

    test: str
    owner: str
    expires_at: str
    reason: str

    def __post_init__(self) -> None:
        for name, limit in (("test", 256), ("owner", 128), ("reason", 256)):
            if not _is_single_line(getattr(self, name), limit):
                raise ValueError(f"quarantined test {name} must be a printable single-line string of 1 to {limit} "
                                 "characters without surrounding whitespace")
        if parse_iso_date(self.expires_at) is None:
            raise ValueError("quarantined test expires_at must be a calendar date YYYY-MM-DD")

    def expires_on(self) -> date:
        """``expires_at`` as a `date` (the last UTC day the quarantine is active)."""
        return date.fromisoformat(self.expires_at)


@dataclass(frozen=True)
class ReportConfig:
    """A validated hook ``report`` (build it with `registries.validate_report_config`): the parser id, the
    repository-relative report path, the effective, read-only thresholds (parser defaults filled in; ``None``
    unbounds one), the sorted, distinct ``required_attributes`` and the ``required_events`` sorted by distinct name
    (both empty unless declared), the ``quarantined_tests`` sorted by distinct ``test`` id (``junit`` only) and the
    ``journeys`` contracts sorted by distinct id (``journey_perf`` only)."""

    parser: str
    path: str
    thresholds: Mapping[str, Optional[float]] = field(default_factory=dict, hash=False)
    required_attributes: tuple[str, ...] = ()
    required_events: tuple[RequiredEvent, ...] = ()
    quarantined_tests: tuple[QuarantinedTest, ...] = ()
    journeys: tuple[JourneyContract, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.parser, "report parser")
        _require_text(self.path, "report path")
        object.__setattr__(self, "thresholds", _frozen_bounds(self.thresholds, "report threshold"))
        _require_sorted_keys(self.required_attributes, "report required_attributes")
        _require_tuple_of(self.required_events, RequiredEvent, "report required_events")
        names = [event.name for event in self.required_events]
        if names != sorted(set(names)):
            raise ValueError("report required_events must be sorted by distinct name")
        _require_tuple_of(self.quarantined_tests, QuarantinedTest, "report quarantined_tests")
        tests = [entry.test for entry in self.quarantined_tests]
        if tests != sorted(set(tests)) or len(tests) > MAX_QUARANTINED_TESTS:
            raise ValueError(f"report quarantined_tests must be at most {MAX_QUARANTINED_TESTS} entries sorted by "
                             "distinct test")
        _require_tuple_of(self.journeys, JourneyContract, "report journeys")
        if [j.id for j in self.journeys] != sorted({j.id for j in self.journeys}):
            raise ValueError("report journeys must be sorted by distinct id")

    def to_dict(self) -> dict[str, Any]:
        """The canonical ``report`` object with key-sorted thresholds, as plain mutable JSON values;
        ``required_attributes`` and ``required_events`` (``[{"attributes": [...], "name": ...}]``) appear only when
        declared, as do ``quarantined_tests`` (``[{"expires_at", "owner", "reason", "test"}]``) and ``journeys``
        (`JourneyContract.to_dict`), so every other report keeps its canonical bytes."""
        out: dict[str, Any] = {"parser": self.parser, "path": self.path,
                               "thresholds": dict(sorted(self.thresholds.items()))}
        if self.required_attributes:
            out["required_attributes"] = list(self.required_attributes)
        if self.required_events:
            out["required_events"] = [{"attributes": list(event.attributes), "name": event.name}
                                      for event in self.required_events]
        if self.quarantined_tests:
            out["quarantined_tests"] = [{"expires_at": q.expires_at, "owner": q.owner, "reason": q.reason,
                                         "test": q.test} for q in self.quarantined_tests]
        if self.journeys:
            out["journeys"] = [journey.to_dict() for journey in self.journeys]
        return out


@runtime_checkable
class ReportParser(Protocol):
    """One registered report format: ``parse`` is pure (no files, processes or network), rejects input over
    ``max_bytes`` and raises `ReportParseError` on anything malformed; ``suffixes`` and ``hook_kinds`` bound where a
    config may point it, ``thresholds`` are the bounds it publishes."""

    id: str
    suffixes: tuple[str, ...]
    hook_kinds: tuple[str, ...]
    max_bytes: int
    thresholds: tuple[ReportThreshold, ...]

    def parse(self, data: bytes) -> ReportSummary: ...


class FormalBackendError(RuntimeError):
    """A `FormalBackend` was handed a request it must not run (a foreign or unvalidated config)."""


def _is_file_name(value: Any) -> bool:
    return isinstance(value, str) and value not in ("", ".", "..") and not any(c in value for c in "/\\\0")


def _is_env_name(value: Any) -> bool:
    return isinstance(value, str) and value != "" and "=" not in value and "\0" not in value


def _frozen_strings(values: Any, what: str, key_ok: Callable[[Any], bool]) -> Mapping[str, str]:
    """``values`` as a read-only ``{key_ok key: NUL-free str}`` mapping, else ``ValueError``."""
    ok = isinstance(values, Mapping) and all(key_ok(k) and isinstance(v, str) and "\0" not in v
                                             for k, v in values.items())
    if not ok:
        raise ValueError(f"{what} must be a mapping of valid names to NUL-free strings")
    return MappingProxyType(dict(values))


@dataclass(frozen=True)
class FormalBackendConfig:
    """A validated formal trace config: the registered ``backend`` id plus its backend-specific ``options`` (deep-
    frozen: nested mappings are read-only and lists become tuples; ``options`` never repeats ``backend``)."""

    backend: str
    options: Mapping[str, Any] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        options = _keyed_options(self.backend, self.options, "formal", "backend")
        object.__setattr__(self, "options", _deep_freeze(options))

    def to_dict(self) -> dict[str, Any]:
        """The canonical trace config: ``{"backend": ..., **options}`` as plain, mutable JSON values."""
        return {"backend": self.backend, **_thaw(self.options)}


@dataclass(frozen=True)
class FormalVerifyRequest:
    """One verification run: the validated ``config``; the spec and sibling ``sources`` as ``{file name: text}``
    (single path segments the backend stages in its own temp dir); the JSONL ``trace_text`` to replay (``None``: no
    replay); which checks run; the positive per-step ``timeout`` in seconds; the child ``env`` (``None``: the
    backend's default)."""

    config: FormalBackendConfig
    sources: Mapping[str, str] = field(hash=False)
    trace_text: Optional[str]
    model_check: bool
    syntax_check: bool
    timeout: float
    env: Optional[Mapping[str, str]] = field(default=None, hash=False)

    def __post_init__(self) -> None:
        if not isinstance(self.config, FormalBackendConfig):
            raise ValueError("formal request config must be a FormalBackendConfig")
        object.__setattr__(self, "sources", _frozen_strings(self.sources, "formal sources", _is_file_name))
        if self.trace_text is not None and not isinstance(self.trace_text, str):
            raise ValueError("formal request trace_text must be null or a string")
        _require_bools(self, ("model_check", "syntax_check"), "formal request")
        if not is_finite_number(self.timeout) or self.timeout <= 0:
            raise ValueError("formal request timeout must be a finite positive number")
        if self.env is not None:
            object.__setattr__(self, "env", _frozen_strings(self.env, "formal env", _is_env_name))


@dataclass(frozen=True)
class FormalStep:
    """One spawned tool step (Quint ``parse`` / ``typecheck`` / ``run`` / ``test``, TLC ``sany`` / ``tlc`` /
    ``replay``); ``ok`` requires exit code 0, no timeout and a runnable tool; ``stdout`` / ``stderr`` are tails."""

    name: str
    exit_code: Optional[int]
    ok: bool
    timed_out: bool
    unrunnable: bool
    stdout: str
    stderr: str

    def __post_init__(self) -> None:
        _require_text(self.name, "formal step name")
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise ValueError("formal step exit_code must be null or an integer")
        _require_bools(self, ("ok", "timed_out", "unrunnable"), "formal step")
        if not isinstance(self.stdout, str) or not isinstance(self.stderr, str):
            raise ValueError("formal step stdout and stderr must be strings")
        if self.ok and (self.exit_code != 0 or self.timed_out or self.unrunnable):
            raise ValueError("a formal step is ok only with exit code 0, no timeout and a runnable tool")


@dataclass(frozen=True)
class FormalVerifyResult:
    """The outcome of `FormalBackend.verify`: ``ok`` only when every step passed, no check failed (``None``: not
    run), nothing errored and every tool ran; ``unrunnable`` marks a missing tool or jar, or a timeout."""

    ok: bool
    backend: str
    engine: str
    steps: tuple[FormalStep, ...]
    model_check_ok: Optional[bool]
    trace_ok: Optional[bool]
    trace_count: int
    record_count: int
    errors: tuple[str, ...]
    unrunnable: bool

    def __post_init__(self) -> None:
        _require_text(self.backend, "formal result backend")
        _require_text(self.engine, "formal result engine")
        _require_bools(self, ("ok", "unrunnable"), "formal result")
        if not all(flag is None or type(flag) is bool for flag in (self.model_check_ok, self.trace_ok)):
            raise ValueError("formal result model_check_ok and trace_ok must be null or booleans")
        _require_tuple_of(self.steps, FormalStep, "formal result steps")
        _require_tuple_of(self.errors, str, "formal result errors")
        if not all(type(n) is int and n >= 0 for n in (self.trace_count, self.record_count)):
            raise ValueError("formal result trace_count and record_count must be non-negative integers")
        if self.ok and (self.unrunnable or self.errors or False in (self.model_check_ok, self.trace_ok)
                        or not all(step.ok for step in self.steps)):
            raise ValueError("a passing formal result has no error, unrunnable tool, failed check or failed step")
        if not self.unrunnable and any(step.timed_out or step.unrunnable for step in self.steps):
            raise ValueError("a formal result with a timed-out or unrunnable step must be unrunnable")


@runtime_checkable
class FormalBackend(Protocol):
    """One registered formal backend (``quint`` by default, ``tlc``) for ``spec_suffix`` models run by ``engine``:
    ``validate_config`` takes a trace config without its ``backend`` key and raises ``ValueError`` when invalid;
    ``verify`` raises `FormalBackendError` on a foreign or unvalidated config, reports every other failure (an
    unrunnable tool included) in its `FormalVerifyResult`, stages files only in a temp dir it removes and spawns
    argv lists only through `git_cli.run_process_captured`."""

    id: str
    engine: str
    spec_suffix: str

    def validate_config(self, raw: Mapping[str, Any]) -> FormalBackendConfig: ...

    def verify(self, request: FormalVerifyRequest) -> FormalVerifyResult: ...
