"""Define Card guardrails: identify the worker's Define Card and check its declared outputs before `kanban_complete`.

Core: `define_card_from_row`, `define_handoff_failures` and `handoff_message` are pure. Shell: `load_define_card`
reads the Card row once per process (read-only) and `read_handoff_state` reads the declared output paths.
"""

from __future__ import annotations

import functools
import os
import re
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from ..foundation.store_kanban import get_hermes_home_path, open_kanban_ro, resolve_kanban_db_path, task_workstream
from ..foundation.vocabulary import contains_holdout_reference
from ..verification.panel import classify_phase, parse_arena_tag, parse_workstream_mode
from ..verification.panel_parts.stamps import card_header_block

SPEC_MODES: tuple[str, ...] = ("feature", "bug", "refactor", "perf")
INVESTIGATE_MODE = "investigate"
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
HANDOFF_PREFIX = "BLOCKED: kanban_complete define handoff:"


@dataclass(frozen=True)
class DefineCard:
    card_id: str
    workstream: str
    mode: str
    arena: bool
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
    acceptance_ok: bool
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
        workspace=Path(workspace) if isinstance(workspace, str) and workspace.strip() else None,
        scratch=scratch_root / card_id,
        spec_path=outputs.get(SPEC_LABEL),
        acceptance_path=outputs.get(ACCEPTANCE_LABEL),
        scenario_dir=outputs.get(SCENARIO_LABEL),
        report_path=outputs.get(REPORT_LABEL),
    )


def load_define_card(card_id: str) -> Optional[DefineCard]:
    """The worker's Define Card, read once per process from ``kanban.db`` (read-only). ``None`` when the database
    file or the row is absent or the Card is not a Define Card; any other error propagates (not cached)."""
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
    failures: list[str] = []
    spec = state.spec_text
    if spec is None:
        failures.append("spec_missing: spec.md is missing or empty at the Specification output path.")
    else:
        if not _has_task_dag(spec):
            failures.append("spec_task_dag_missing: spec.md has no `## Task DAG` section with a Unit line.")
        if _references_scenarios(spec, card.scenario_dir, state.scenario_entries):
            failures.append("spec_references_hidden_scenarios: spec.md names the hidden scenario directory or one of "
                            "its files; describe the behaviour instead.")
    if not state.acceptance_ok:
        failures.append("acceptance_missing: acceptance.md is missing or empty at the Acceptance Contract output path.")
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


def _read_spec(path: Optional[Path]) -> Optional[str]:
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
        spec_text=_read_spec(card.spec_path),
        acceptance_ok=_nonempty_readable(card.acceptance_path),
        report_ok=_nonempty_readable(card.report_path),
        scenario_entries=_scan_scenarios(card.scenario_dir),
    )
