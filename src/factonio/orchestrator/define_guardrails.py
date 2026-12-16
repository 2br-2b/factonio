"""Define Card guardrails: identify the worker's Define Card, refuse its tool calls while a checkout it can see holds
a modified tracked file or it can see a copy of a registered Repository without `.git` (role drift), and check its
declared outputs before `kanban_complete`.

Core: `define_card_from_row`, `define_handoff_failures`, `handoff_message`, `copy_matches` and the `role_drift_*`
formatters are pure. Shell: `load_define_card` reads the Card row once per process (read-only),
`registered_root_files` reads each registered Repository's root files once per process, `read_handoff_state` reads
the declared output paths and `role_drift_findings` walks the Card's directories and runs read-only `git status`.
"""

from __future__ import annotations

import functools
import os
import re
import stat
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from ..config.config import list_repos
from ..foundation import git_cli
from ..foundation.git_cli import clean_git_env, parse_status_z, run_git_ro
from ..foundation.store_kanban import (
    get_hermes_home_path,
    get_root_hermes_home_path,
    open_kanban_ro,
    resolve_kanban_db_path,
    task_workstream,
)
from ..foundation.vocabulary import contains_holdout_reference
from ..verification.panel import classify_phase, parse_arena_tag, parse_workstream_mode
from ..verification.panel_parts.stamps import card_header_block, parse_json_list
from ..verification.use_cases import USE_CASE_SHAPE, has_use_cases

SPEC_MODES: tuple[str, ...] = ("feature", "bug", "refactor", "perf")
INVESTIGATE_MODE = "investigate"
DEFINE_SKILL = "factonio:define"
# Header labels written by `orchestrator.start.build_define_card` / `build_investigate_card`.
SPEC_LABEL = "Specification output path"
ACCEPTANCE_LABEL = "Acceptance Contract output path"
SCENARIO_LABEL = "Hidden Holdout directory"
REPORT_LABEL = "Investigation report path"
_OUTPUT_LINE_RE = re.compile(
    rf"^- ({SPEC_LABEL}|{ACCEPTANCE_LABEL}|{SCENARIO_LABEL}|{REPORT_LABEL}): `([^`\n]+)`[ \t]*$", re.MULTILINE)
_TASK_DAG_HEADING_RE = re.compile(r"^##[ \t]+Task DAG\b.*$", re.MULTILINE)
_SECTION_END_RE = re.compile(r"^#{1,2}[ \t]", re.MULTILINE)
_UNIT_LINE_RE = re.compile(r"^\s*(\d+\.|[-*])\s+`[a-z0-9][a-z0-9-]*`", re.MULTILINE)
_SAFE_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]{1,10}")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
HANDOFF_PREFIX = "BLOCKED: kanban_complete define handoff:"
ROLE_DRIFT_PREFIX = "BLOCKED: role_drift:"
ROLE_DRIFT_SCRATCH_DEPTH = 3
ROLE_DRIFT_MAX_FILES = 10
# A registered Repository with fewer root files has no copy check: one to three generic names (README.md, LICENSE,
# package.json) say little about where a directory came from.
ROLE_DRIFT_COPY_MIN_ROOT_FILES = 4
_ROOT_FILE_MODES = (b"100644", b"100755")
_WALK_SKIP_DIRS = frozenset({"node_modules"})
_CARD_LOAD_LOCK = threading.Lock()
_ROOTS_LOAD_LOCK = threading.Lock()
# One checkout that reports modified tracked files: ``(checkout path, sorted paths relative to it)``.
DriftFinding = tuple[Path, tuple[str, ...]]
# One directory with no ``.git`` entry holding every root file of a Repository: ``(directory, sorted slugs)``.
CopyFinding = tuple[Path, tuple[str, ...]]
# ``((slugs sharing one registered path), root file names)`` for each registered path with enough root files.
RepositoryRoots = tuple[tuple[tuple[str, ...], frozenset[str]], ...]


@dataclass(frozen=True)
class RoleDrift:
    modified: tuple[DriftFinding, ...] = ()
    copies: tuple[CopyFinding, ...] = ()  # sorted by directory

    def __bool__(self) -> bool:
        return bool(self.modified or self.copies)


@dataclass(frozen=True)
class DefineCard:
    card_id: str
    workstream: str
    mode: str
    arena: bool
    factory: bool  # carries `DEFINE_SKILL`; a Card read as Define from its `[define]` title alone does not
    workspace: Optional[Path]
    scratch: Path
    spec_path: Optional[Path]
    acceptance_path: Optional[Path]
    scenario_dir: Optional[Path]
    report_path: Optional[Path]


@dataclass(frozen=True)
class HandoffState:
    """What the declared outputs hold. ``scenario_entries`` are ``(relative posix path, kind)`` with kind ``dir``,
    ``file`` (non-empty regular), ``empty`` (empty regular) or ``other`` (symlink, device, fifo, socket)."""

    spec_text: Optional[str]
    acceptance_text: Optional[str]
    report_ok: bool
    scenario_entries: tuple[tuple[str, str], ...]


def declared_outputs(body: Any) -> dict[str, Optional[Path]]:
    """``{label: absolute path or None}`` for each output label in the Card header (``None`` when a label is
    relative, carries a control character, or is declared twice with different values)."""
    found: dict[str, Optional[Path]] = {}
    for m in _OUTPUT_LINE_RE.finditer(card_header_block(body)):
        label, raw = m.group(1), m.group(2).strip()
        usable = os.path.isabs(raw) and not any(ord(c) < 32 or ord(c) == 127 for c in raw)
        path = Path(raw) if usable else None
        found[label] = path if label not in found or found[label] == path else None
    return found


def define_card_from_row(row: Mapping[str, Any], *, scratch_root: Path) -> Optional[DefineCard]:
    """The `DefineCard` of a Kanban row, or ``None`` when the row is not a Define Card."""
    if classify_phase(dict(row)) != "define":
        return None
    card_id = str(row["id"])
    mode_info = parse_workstream_mode(row)
    outputs = declared_outputs(row.get("body"))
    workspace = row.get("workspace_path")
    return DefineCard(
        card_id=card_id,
        workstream=task_workstream(row),
        mode=str(mode_info["mode"]) if mode_info else "",
        arena=parse_arena_tag(row.get("body")) is not None,
        factory=DEFINE_SKILL in {s.lower() for s in parse_json_list(row.get("skills"))},
        workspace=Path(workspace) if isinstance(workspace, str) and workspace.strip() else None,
        scratch=scratch_root / card_id,
        spec_path=outputs.get(SPEC_LABEL),
        acceptance_path=outputs.get(ACCEPTANCE_LABEL),
        scenario_dir=outputs.get(SCENARIO_LABEL),
        report_path=outputs.get(REPORT_LABEL),
    )


def load_define_card(card_id: str) -> Optional[DefineCard]:
    """The worker's Define Card, read once per process from ``kanban.db`` (read-only). ``None`` when the database
    file or the row is absent or the Card is not a Define Card; any other error propagates (not cached). Lookups are
    serialised so concurrent first calls (parallel tool calls, delegated children) read the row once."""
    with _CARD_LOAD_LOCK:
        return _cached_define_card(str(resolve_kanban_db_path()), str(get_hermes_home_path()), card_id)


@functools.lru_cache(maxsize=64)
def _cached_define_card(db_path: str, hermes_home: str, card_id: str) -> Optional[DefineCard]:
    conn = open_kanban_ro(db_path, strict=True)
    if conn is None:
        return None
    with closing(conn):
        row = conn.execute(
            "SELECT id, title, body, skills, tenant AS workstream, workspace_path FROM tasks WHERE id = ?", (card_id,),
        ).fetchone()
    if row is None:
        return None
    return define_card_from_row(dict(row), scratch_root=Path(hermes_home) / "cache" / "scratch")


clear_define_card_cache = _cached_define_card.cache_clear


# --- pure handoff checks ----------------------------------------------------------------------------------------


def _undeclared(card: DefineCard) -> bool:
    if card.mode == INVESTIGATE_MODE:
        return card.report_path is None
    if card.mode in SPEC_MODES:
        return None in (card.spec_path, card.acceptance_path, card.scenario_dir)
    return True


def _has_task_dag(spec: str) -> bool:
    for heading in _TASK_DAG_HEADING_RE.finditer(spec):
        rest = spec[heading.end():]
        end = _SECTION_END_RE.search(rest)
        if _UNIT_LINE_RE.search(rest[:end.start()] if end else rest):
            return True
    return False


def _references_scenarios(spec: str, scenario_dir: Path, entries: tuple[tuple[str, str], ...]) -> bool:
    needles = {str(scenario_dir)}
    for rel, kind in entries:
        if kind != "dir":
            needles.update((rel, rel.rsplit("/", 1)[-1]))
    return any(needle and needle in spec for needle in needles)


def _is_prose(rel: str, kind: str) -> bool:
    return kind in ("file", "empty") and rel.endswith(".md")


def _entry_label(rel: str, kind: str) -> str:
    """A barrier-clean label for a non-prose entry: its safe extension, ``no extension`` or ``not a regular file``."""
    if kind == "other":
        return "not a regular file"
    suffix = Path(rel).suffix
    if not suffix:
        return "no extension"
    return suffix if _SAFE_SUFFIX_RE.fullmatch(suffix) and not contains_holdout_reference(suffix) else "other extension"


def _not_prose_line(bad: list[tuple[str, str]]) -> str:
    labels = sorted({_entry_label(rel, kind) for rel, kind in bad})
    shown = ", ".join(labels[:5]) + (f", +{len(labels) - 5} more" if len(labels) > 5 else "")
    verb = "entry in the hidden scenario directory is" if len(bad) == 1 else \
        "entries in the hidden scenario directory are"
    return f"scenarios_not_prose: {len(bad)} {verb} not a prose .md file ({shown})."


def _use_cases_line(name: str) -> str:
    return (f"use_cases_missing: {name} needs `## Goals and acceptance criteria` as plain text with a `### Use cases` "
            f"heading followed by at least one complete one-line entry like `{USE_CASE_SHAPE}` (each label once, in "
            "this case and order, each value with a letter or digit). From the top of the file to the end of that "
            "section, write no code fences, HTML or entities: no ``` or ~~~, `<` or `&`.")


def _use_case_failures(name: str, text: str) -> list[str]:
    try:
        complete = has_use_cases(text)
    except ImportError as exc:  # fail closed: without the CommonMark parser no heading can be trusted
        return [f"use_cases_unverifiable: {name} cannot be checked because the Python module "
                f"`{exc.name or 'markdown_it'}` (markdown-it-py) cannot be imported in the Hermes environment."]
    return [] if complete else [_use_cases_line(name)]


def _spec_failures(scenario_dir: Path, state: HandoffState) -> list[str]:
    spec = state.spec_text
    if spec is None:
        return ["spec_missing: spec.md is missing or empty at the Specification output path."]
    failures = []
    if not _has_task_dag(spec):
        failures.append("spec_task_dag_missing: spec.md has no `## Task DAG` section with a Unit line.")
    if _references_scenarios(spec, scenario_dir, state.scenario_entries):
        failures.append("spec_references_hidden_scenarios: spec.md names the hidden scenario directory or one of "
                        "its files; describe the behaviour instead.")
    return failures + _use_case_failures("spec.md", spec)


def define_handoff_failures(card: DefineCard, state: HandoffState) -> tuple[str, ...]:
    """The failed check lines (``<check>: <detail>``, empty when the handoff is complete). Lines carry check names,
    counts and extensions only, never a path or file name."""
    if _undeclared(card):
        mode = card.mode or "unknown"
        return (f"outputs_undeclared: the Card header does not declare every output path of mode `{mode}` as one "
                f"absolute path.",)
    if card.mode == INVESTIGATE_MODE:
        return () if state.report_ok else (
            "report_missing: the investigation report is missing or empty at the Investigation report path.",)
    assert card.scenario_dir is not None  # narrowed by _undeclared
    failures = _spec_failures(card.scenario_dir, state)
    if state.acceptance_text is None:
        failures.append("acceptance_missing: acceptance.md is missing or empty at the Acceptance Contract output path.")
    else:
        failures += _use_case_failures("acceptance.md", state.acceptance_text)
    if not any(kind == "file" and rel.endswith(".md") for rel, kind in state.scenario_entries):
        failures.append("scenarios_missing: the hidden scenario directory holds no non-empty prose .md file.")
    bad = [(rel, kind) for rel, kind in state.scenario_entries if kind != "dir" and not _is_prose(rel, kind)]
    if bad:
        failures.append(_not_prose_line(bad))
    return tuple(failures)


def handoff_message(failures: tuple[str, ...]) -> str:
    lines = "\n".join(f"- {line}" for line in failures)
    return (f"{HANDOFF_PREFIX} {len(failures)} check(s) failed.\n{lines}\n"
            f"Fix each one, then call kanban_complete again.")


# --- shell: read the declared outputs ---------------------------------------------------------------------------


def _regular_stat(path: Optional[Path]) -> Optional[os.stat_result]:
    """``os.stat`` of a regular file, ``None`` when ``path`` is undeclared, missing or not a regular file."""
    if path is None:
        return None
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _nonempty_readable(path: Optional[Path]) -> bool:
    if _regular_stat(path) is None:
        return False
    assert path is not None
    with open(path, "rb") as fh:  # an unreadable output raises instead of reading as missing
        return bool(fh.read(1))


def _read_text(path: Optional[Path]) -> Optional[str]:
    if _regular_stat(path) is None:
        return None
    assert path is not None
    text = path.read_text(encoding="utf-8", errors="replace")
    return text if text else None


def _scan_scenarios(root: Optional[Path]) -> tuple[tuple[str, str], ...]:
    """Every entry under ``root`` (no symlink followed); ``()`` when ``root`` is undeclared, missing or not a
    directory. Any other `OSError` is re-raised without the path, so a refusal never names a scenario."""
    if root is None:
        return ()
    try:
        if not stat.S_ISDIR(os.stat(root).st_mode):
            return ()
        return tuple(sorted(_walk_entries(root)))
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise OSError(f"the hidden scenario directory could not be read ({exc.strerror or type(exc).__name__})") \
            from None


def _walk_entries(root: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    pending = [(root, "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as listing:
            for entry in listing:
                rel = f"{prefix}{entry.name}"
                if entry.is_dir(follow_symlinks=False):
                    entries.append((rel, "dir"))
                    pending.append((Path(entry.path), f"{rel}/"))
                elif entry.is_file(follow_symlinks=False):
                    entries.append((rel, "file" if entry.stat(follow_symlinks=False).st_size else "empty"))
                else:
                    entries.append((rel, "other"))
    return entries


def read_handoff_state(card: DefineCard) -> HandoffState:
    """Read the Card's declared outputs: a missing file is state, any other `OSError` propagates."""
    return HandoffState(
        spec_text=_read_text(card.spec_path),
        acceptance_text=_read_text(card.acceptance_path),
        report_ok=_nonempty_readable(card.report_path),
        scenario_entries=_scan_scenarios(card.scenario_dir),
    )


# --- pure role-drift messages ----------------------------------------------------------------------------------


def _shown(text: str) -> str:
    """``text`` with each C0/C1 control, DEL and Unicode line or paragraph separator escaped (``\\xNN``, or
    ``\\uNNNN`` above U+00FF), so a path can never split a refusal line, ``str.splitlines()`` included."""
    return _CONTROL_CHAR_RE.sub(lambda m: f"\\x{ord(m.group()):02x}" if ord(m.group()) < 0x100
                                else f"\\u{ord(m.group()):04x}", text)


def _drift_entry(checkout: Path, files: tuple[str, ...]) -> str:
    more = len(files) - ROLE_DRIFT_MAX_FILES
    shown = ", ".join(_shown(f) for f in files[:ROLE_DRIFT_MAX_FILES])
    return f"{_shown(str(checkout))}: {shown}" + (f" (+{more} more)" if more > 0 else "")


def _copy_entry(directory: Path, slugs: tuple[str, ...]) -> str:
    return f"{_shown(str(directory))}: copy of {', '.join(_shown(slug) for slug in slugs)} (no .git)"


def _entries(drift: RoleDrift) -> list[str]:
    """The refusal's entries: each checkout with modified files, then each copy."""
    return ([_drift_entry(checkout, files) for checkout, files in drift.modified]
            + [_copy_entry(directory, slugs) for directory, slugs in drift.copies])


def copy_matches(file_names: frozenset[str], roots: RepositoryRoots) -> tuple[str, ...]:
    """The sorted slugs of each Repository in ``roots`` whose root file names are all in ``file_names``."""
    return tuple(sorted(slug for slugs, names in roots if names <= file_names for slug in slugs))


def role_drift_reason(drift: RoleDrift) -> str:
    """The ``kanban_block`` reason the refusal hands the worker."""
    return "role_drift: " + "; ".join(_entries(drift))


def _role_drift_frame(drift: RoleDrift) -> tuple[str, str]:
    """The refusal's first and last line (after the prefix); with no copy, today's words."""
    total = sum(len(files) for _, files in drift.modified)
    if not drift.copies:
        return (f"this Define Card's checkouts hold {total} modified tracked file(s). Editing tracked files is Build "
                "work.", "Every tool except kanban_block stays refused while these files are modified.")
    also = f", and its checkouts hold {total} modified tracked file(s)" if total else ""
    first = (f"this Define Card can see {len(drift.copies)} copy(ies) of a registered Repository without .git{also}. "
             "git status cannot see edits in a copy, and editing the Repository is Build work.")
    last = ("Every tool except kanban_block stays refused while these copies exist"
            + (" or these files are modified" if total else "")
            + ". A later run takes the Repository's files with git clone or git worktree, never as a copy.")
    return first, last


def role_drift_message(drift: RoleDrift) -> str:
    first, last = _role_drift_frame(drift)
    lines = "\n".join(f"- {entry}" for entry in _entries(drift))
    return (f"{ROLE_DRIFT_PREFIX} {first}\n{lines}\n"
            'Stop now. Call kanban_block with kind "needs_input" and this reason:\n'
            f"{role_drift_reason(drift)}\n{last}")


def role_drift_why(drift: RoleDrift) -> str:
    """The ``why`` of the Card's ``role_drift`` Decision Trail row; with no copy, today's words."""
    if not drift.copies:
        return "A Define Card's checkout holds modified tracked files; editing them is Build work."
    also = " and its checkouts hold modified tracked files" if drift.modified else ""
    return (f"A Define Card can see a copy of a registered Repository without .git{also}; git status cannot see edits "
            "in a copy, and editing the Repository is Build work.")


def role_drift_evidence(drift: RoleDrift) -> dict[str, Any]:
    """Decision Trail ``evidence`` of a ``role_drift`` row (files capped like the refusal, ``count`` uncapped). It
    gains ``copies`` only when a copy was found; ``total`` counts modified files only."""
    evidence: dict[str, Any] = {
        "checkouts": [{"path": str(checkout), "files": list(files[:ROLE_DRIFT_MAX_FILES]), "count": len(files)}
                      for checkout, files in drift.modified],
        "total": sum(len(files) for _, files in drift.modified)}
    if drift.copies:
        evidence["copies"] = [{"path": str(directory), "repositories": list(slugs)} for directory, slugs in drift.copies]
    return evidence


# --- shell: read the registered Repositories' root files ------------------------------------------------------


def registered_root_files() -> RepositoryRoots:
    """The root files of each registered Repository with at least `ROLE_DRIFT_COPY_MIN_ROOT_FILES` of them, read once
    per process (and root Hermes home). A registration with no path or a path that does not exist is skipped, and an
    unborn ``HEAD`` has no root files. An unreadable registry raises, and so does a path that exists and cannot be read
    as a git checkout, naming the path. A raise is not cached, so a fixed registration passes at the next call."""
    with _ROOTS_LOAD_LOCK:
        return _cached_root_files(str(get_root_hermes_home_path()))


@functools.lru_cache(maxsize=8)
def _cached_root_files(root_home: str) -> RepositoryRoots:  # ``root_home`` is the cache key `list_repos` reads
    by_path: dict[str, list[str]] = {}
    for slug, entry in list_repos().items():
        path = entry.get("path") if isinstance(entry, Mapping) else None
        if path is None or isinstance(path, str) and not path.strip():
            continue
        if not isinstance(path, str):
            raise RuntimeError(f"registration {slug} has a path that is not a string")
        by_path.setdefault(path, []).append(str(slug))
    roots = []
    for path, slugs in sorted(by_path.items()):
        names = _root_file_names(Path(path))
        if names is not None and len(names) >= ROLE_DRIFT_COPY_MIN_ROOT_FILES:
            roots.append((tuple(sorted(slugs)), names))
    return tuple(roots)


clear_registered_roots_cache = _cached_root_files.cache_clear


def _root_file_names(path: Path) -> Optional[frozenset[str]]:
    """The names of the regular files (mode ``100644`` or ``100755``) at the root of ``HEAD`` in the registered
    checkout at ``path``: ``None`` when ``path`` does not exist, empty for an unborn ``HEAD``. Anything else raises."""
    if not path.is_absolute():
        raise RuntimeError(f"registered path {path} is not absolute")
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    if _registered_git(path, "rev-parse", "--verify", "-q", "HEAD", unborn_ok=True) is None:
        return frozenset()
    names = set()
    for record in (_registered_git(path, "ls-tree", "-z", "--full-tree", "HEAD") or b"").split(b"\0"):
        meta, tab, name = record.partition(b"\t")
        if tab and meta.split(b" ", 1)[0] in _ROOT_FILE_MODES:
            names.add(os.fsdecode(name))
    return frozenset(names)


def _registered_git(path: Path, *args: str, unborn_ok: bool = False) -> Optional[bytes]:
    """Read-only ``git`` pointed explicitly at the registered checkout ``path``: its stdout, ``None`` for exit 1 with
    no output when ``unborn_ok`` (an unborn ``HEAD``), and a `RuntimeError` naming ``path`` on any other failure."""
    try:  # through `git_cli`, not this module's `run_git_ro`: that name is the `git status` seam tests stub alone
        proc = git_cli.run_git_ro([f"--git-dir={path / '.git'}", f"--work-tree={path}", *args], cwd=path,
                                  env=clean_git_env(), text=False)
    except OSError as exc:
        raise RuntimeError(f"registered Repository {path} cannot be read as a git checkout: {exc}") from None
    if unborn_ok and proc.returncode == 1 and not proc.stdout.strip():
        return None
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"registered Repository {path} cannot be read as a git checkout: {detail}")
    return bytes(proc.stdout)


# --- shell: walk the Card's directories and read its checkouts -------------------------------------------------


def _walk(root: Path, roots: RepositoryRoots) -> tuple[list[Path], list[CopyFinding]]:
    """The checkouts and the copies at depth 0 to `ROLE_DRIFT_SCRATCH_DEPTH` under ``root``. A directory holding a
    ``.git`` entry (of any type, so a broken one fails `git status` closed) is a checkout. Otherwise, one whose regular
    files (no symlink followed) include every root file of a Repository in ``roots`` is a copy. The walk descends into
    neither, nor into ``node_modules``, and never follows a symlink below ``root``. A directory removed mid-walk yields
    nothing; an absent ``root`` raises `FileNotFoundError` and any other `OSError` propagates."""
    checkouts: list[Path] = []
    copies: list[CopyFinding] = []
    pending = [(root, 0)]
    while pending:
        directory, depth = pending.pop()
        try:
            with os.scandir(directory) as listing:
                entries = list(listing)
        except FileNotFoundError:
            if depth == 0:
                raise
            continue
        if any(entry.name == ".git" for entry in entries):
            checkouts.append(directory)
            continue
        slugs = copy_matches(frozenset(e.name for e in entries if e.is_file(follow_symlinks=False)), roots)
        if slugs:
            copies.append((directory, slugs))
        elif depth < ROLE_DRIFT_SCRATCH_DEPTH:
            pending.extend((Path(entry.path), depth + 1) for entry in entries
                           if entry.name not in _WALK_SKIP_DIRS and entry.is_dir(follow_symlinks=False))
    return sorted(checkouts), sorted(copies)


def scratch_walk(scratch: Path, roots: RepositoryRoots) -> tuple[list[Path], list[CopyFinding]]:
    """`_walk` of ``scratch``; a symlinked ``scratch`` is not followed and an absent one yields nothing."""
    if scratch.is_symlink():
        return [], []
    try:
        return _walk(scratch, roots)
    except FileNotFoundError:
        return [], []


def scratch_checkouts(scratch: Path) -> list[Path]:
    """The checkouts of `scratch_walk` with no Repository to match."""
    return scratch_walk(scratch, ())[0]


def workspace_walk(workspace: Path, roots: RepositoryRoots) -> tuple[list[Path], list[CopyFinding]]:
    """The workspace itself when it holds a ``.git`` entry, else `_walk` of it (opened as the Card row gives it). A
    workspace that is not absolute or does not exist raises, and so does any other `OSError`."""
    if not workspace.is_absolute():
        raise RuntimeError(f"workspace path {workspace} is not absolute")
    try:
        os.lstat(workspace / ".git")
        return [workspace], []
    except FileNotFoundError:
        pass
    try:
        return _walk(workspace, roots)
    except FileNotFoundError:
        raise RuntimeError(f"workspace {workspace} does not exist") from None


def _modified_tracked_files(checkout: Path) -> tuple[str, ...]:
    """``git status`` of ``checkout`` itself: an absolute directory holding its own ``.git`` entry (a gitfile for a
    linked worktree or submodule). Git is pointed at it explicitly, so neither parent discovery nor the checkout's
    ``core.worktree`` / ``core.bare`` can make it read another tree, and the command line overrides the checkout's
    ``core.fsmonitor`` hook and submodule ``ignore`` settings, which could hide a modification. Anything else raises
    before git runs."""
    if not checkout.is_absolute():
        raise RuntimeError(f"checkout path {checkout} is not absolute")
    try:
        os.lstat(checkout / ".git")
    except FileNotFoundError:
        raise RuntimeError(f"{checkout} is not a git checkout (no .git entry)") from None
    proc = run_git_ro(["-c", "core.fsmonitor=false", f"--git-dir={checkout / '.git'}", f"--work-tree={checkout}",
                       "status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=untracked"],
                      cwd=checkout, env=clean_git_env(), text=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"git status in {checkout} failed: {detail}")
    # Bytes, not text mode: universal newlines would report a carriage return in a file name as a newline.
    return tuple(sorted({path for _, path in parse_status_z(proc.stdout.decode("utf-8"))}))


def role_drift_findings(card: DefineCard) -> RoleDrift:
    """The Card's checkouts (`workspace_walk`, then `scratch_walk`) whose ``git status`` reports a modified or staged
    tracked file, and the copies both walks find. The registry is read first, so an unreadable registration raises
    even with nothing to walk; a non-zero git exit raises."""
    roots = registered_root_files()
    checkouts, copies = workspace_walk(card.workspace, roots) if card.workspace is not None else ([], [])
    scratch_found, scratch_copies = scratch_walk(card.scratch, roots)
    checkouts += [c for c in scratch_found if c not in checkouts]
    findings = ((checkout, _modified_tracked_files(checkout)) for checkout in checkouts)
    return RoleDrift(modified=tuple((checkout, files) for checkout, files in findings if files),
                     copies=tuple(sorted(set(copies + scratch_copies))))
