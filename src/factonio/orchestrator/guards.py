"""Read-only Workstream closure projection and Unit Retry budget guards (kanban.db + trail.db)."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping, Optional

from ..config.config import PLUGIN_ID, get_root_hermes_home_path, list_repos
from ..metrics import define_planned_units, load_card_parents, merged_prs_from_trail, workstream_modes_from_trail
from ..foundation.store_kanban import open_kanban_ro, query_workstream_cards, resolve_kanban_db_path
from ..foundation.vocabulary import MECHANICAL_VERIFY_DECISIONS
from ..trail import (
    contains_holdout_reference, query_decisions_in_append_order, workstream_closure_marks_from_trail,
)
from ..foundation.validators import safe_workstream_dirname
from ..harness import resolve_holdout_scope, walk_scenarios
from ..metrics.workstream_closure import workstream_closure
from ..verification.panel import (
    card_targets,
    parse_workstream_mode,
)
from ..verification.findings_ledger import (
    build_findings_ledger, has_build_card, open_non_code_only, render_findings_ledger, unfinished_verify_cards,
)
from .common import facade


# ---------------------------------------------------------------------------
# Read-only Workstream closure and Unit Retry guards (no new state: kanban.db + trail.db projections)
# ---------------------------------------------------------------------------


def closure_cards(tasks: list[dict[str, Any]], runs_by_task: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Raw workstream cards plus the ``pr`` target `workstream_closure` matches against merged PRs."""
    return [{**task, "pr": card_targets(task, list(runs_by_task.get(task["id"]) or []))[0]} for task in tasks]


def card_pr_keys(cards: list[dict[str, Any]]) -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    for card in cards:
        pr = card.get("pr") or {}
        repo, number = pr.get("repo"), pr.get("number")
        if isinstance(repo, str) and repo.strip() and type(number) is int and number > 0:
            keys.add((repo.strip().lower(), number))
    return keys


def registry_repo_aliases() -> dict[str, str]:
    """Lowercase slug / ``owner/repo`` -> canonical ``owner/repo``; ``{}`` when the registry is unreadable."""
    try:
        repos = list_repos()
    except (OSError, ValueError, TypeError):
        return {}
    aliases: dict[str, str] = {}
    for slug, info in repos.items():
        full = info.get("repo") if isinstance(info, Mapping) else None
        if isinstance(full, str) and full.strip() and not contains_holdout_reference(full):
            aliases.update({str(slug).lower(): full, full.lower(): full})
    return aliases


def workstream_mode(workstream: str, cards: list[dict[str, Any]], runs_by_task: Mapping[str, Any],
                    trail_db: Optional[Path]) -> tuple[Optional[str], Optional[str]]:
    """``(mode, stamped report_path)``: the newest ``start_workstream`` row wins over the card stamp."""
    stamped = next((m for m in (parse_workstream_mode(c, list(runs_by_task.get(c["id"]) or [])) for c in cards) if m),
                   None) or {}
    trail_mode = (workstream_modes_from_trail([workstream], db_path=trail_db).get(workstream) or {}).get("mode")
    return trail_mode or stamped.get("mode"), stamped.get("report_path")


def _run_dir(workstream: str) -> Path:
    """The Workstream's run directory, never created (unlike `run_data_dir`)."""
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / "runs" / safe_workstream_dirname(workstream)


def report_file_exists(workstream: str, stamped_path: Optional[str]) -> bool:
    """Read-only: is the investigation report a regular file? (never creates the run directory)"""
    path = stamped_path or str(_run_dir(workstream) / "investigation.md")
    if contains_holdout_reference(path):
        return False
    try:
        return Path(path).is_file()
    except (OSError, ValueError):
        return False


def closure_snapshot(workstream: str, board: Optional[str], trail_db: Optional[Path]
                     ) -> tuple[dict[str, Any], list[dict[str, Any]], Mapping[str, Any]]:
    """``(closure status, workstream tasks, runs_by_task)`` strictly read-only; ``ok: False`` on an unreadable DB."""
    db_path = resolve_kanban_db_path(board)
    status, tasks, runs = query_workstream_cards(db_path, workstream=workstream)
    if status == "unreadable":
        return {"ok": False, "workstream": workstream, "closed": False, "closed_reason": None,
                "error": f"kanban.db at {db_path} is unreadable; workstream closure cannot be determined"}, [], {}
    cards = closure_cards(tasks, runs)
    mode, report_path = workstream_mode(workstream, cards, runs, trail_db)
    merged = merged_prs_from_trail(
        [workstream], card_prs_by_workstream={workstream: card_pr_keys(cards)}, repo_aliases=registry_repo_aliases(),
        db_path=trail_db,
    ).get(workstream, [])
    report_exists = mode == "investigate" and report_file_exists(workstream, report_path)
    closure = workstream_closure(mode, cards, merged, planned_units=define_planned_units((tasks, runs), mode),
                                 marks=workstream_closure_marks_from_trail([workstream], db_path=trail_db).get(workstream),
                                 report_exists=report_exists)
    return {"ok": True, "workstream": workstream, "mode": mode, **closure, "closed_reason": closure["reason"],
            "merged_prs": merged, "report_exists": report_exists}, tasks, runs


def workstream_closure_status(
    workstream: str,
    *,
    board: Optional[str] = None,
    trail_db: Optional[Path] = None,
) -> dict[str, Any]:
    """Read-only `Workstream` closure: ``{ok, workstream, mode, closed, reason, closed_reason, units_total,
    merged_units, active_cards, merged_prs, report_exists}``.

    Projects `query_workstream_cards` + `workstream_modes_from_trail` + `merged_prs_from_trail` through
    `workstream_closure` (the rule `/v2` status uses); never creates `kanban.db`, `trail.db` or run directories. An unreadable
    `kanban.db` fails closed (``ok: False``, ``closed: False``, ``error``).
    """
    return facade()._closure_snapshot(workstream, board, trail_db)[0]


def guard_closed_workstream(workstream: str, board: Optional[str], allow: bool
                            ) -> tuple[bool, list[dict[str, Any]], Mapping[str, Any]]:
    """Refuse (``ValueError``) to spawn onto a closed or undeterminable workstream unless ``allow``.

    Returns ``(override_used, workstream tasks, runs_by_task)``.
    """
    closure, tasks, runs = facade()._closure_snapshot(workstream, board, None)
    if not closure["ok"]:
        raise ValueError(f"Refusing to spawn onto workstream {workstream!r}: {closure['error']}.")
    if closure["closed"] and not allow:
        raise ValueError(
            f"Workstream {workstream!r} is closed ({closure['reason']}). Start a new workstream "
            "(factonio_start(..., escaped_from=<card id>) for a regression) or pass allow_closed_workstream=True."
        )
    return bool(closure["closed"]), tasks, runs


def unit_label(unit: Optional[str]) -> str:
    return f"Unit {unit!r}" if unit is not None else "The implicit Unit (no `- Unit:` stamp)"


def mechanical_receipts(workstream: str) -> list[dict[str, Any]]:
    """The Workstream's Mechanical Verification receipts in Decision Trail append order (oldest first, whatever their
    ``ts``); ``ValueError`` when `trail.db` is unreadable."""
    try:
        return query_decisions_in_append_order(MECHANICAL_VERIFY_DECISIONS, workstream=workstream)
    except (sqlite3.Error, OSError, ValueError):
        raise ValueError("trail.db is unreadable; the Retry's findings ledger cannot be assembled.") from None


def linked_cards(board: Optional[str], tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``tasks`` with their Kanban ``parents``, so a Verify Card keeps the round of the Build it was linked to."""
    try:
        conn = open_kanban_ro(resolve_kanban_db_path(board), strict=True)
        if conn is None:
            raise sqlite3.OperationalError("the database is missing")
        with closing(conn):
            parents = load_card_parents(conn, [t["id"] for t in tasks], strict=True)
    except sqlite3.Error as exc:
        raise ValueError(f"kanban.db is unreadable ({exc}); the Retry's findings ledger cannot be assembled.") from None
    return [{**t, "parents": parents.get(str(t["id"]), [])} for t in tasks]


def restricted_scenario_names(workstream: str) -> Optional[list[str]]:
    """Basenames of the Workstream's hidden scenario files, from a read-only listing (`walk_scenarios`; no scenario
    is read or executed): ``[]`` without the directory, ``None`` when it cannot be listed completely."""
    root = _run_dir(workstream) / "holdout"
    if not os.path.lexists(root):
        return []
    try:
        top = resolve_holdout_scope(root)["scoped_dir"]
        files, errors = walk_scenarios(top) if top is not None else ([], ["unlisted"])
    except (OSError, ValueError):
        return None
    return None if errors else sorted({f.rsplit("/", 1)[-1] for f in files})


def retry_findings_ledger(workstream: str, board: Optional[str], unit: Optional[str], tasks: list[dict[str, Any]],
                          runs: Mapping[str, Any], *, retry_number: int, max_retries: Optional[int]) -> str:
    """The generated ``## Findings Ledger`` of a Retry Build Card, read-only; ``""`` for the Unit's first Build.

    A Retry is any Build after an earlier Build Card of the Unit (archived or not), whatever Retry budget that Card's runs
    spent. Refuses (``ValueError``) while any Verify Card of the Unit is unfinished, so a Retry starts from complete
    rounds.
    """
    if not has_build_card(tasks, unit):
        return ""
    unfinished = unfinished_verify_cards(tasks, unit)
    if unfinished:
        raise ValueError(
            f"{unit_label(unit)}: a Retry needs every Verify Card of the Unit finished; still unfinished: "
            f"{', '.join(unfinished)}."
        )
    ledger = build_findings_ledger(linked_cards(board, tasks), runs, mechanical_receipts(workstream), unit=unit,
                                   restricted_names=restricted_scenario_names(workstream))
    return render_findings_ledger(ledger, retry_number=retry_number, max_retries=max_retries)


def guard_non_code_only(workstream: str, board: Optional[str], unit: Optional[str], tasks: list[dict[str, Any]],
                        runs: Mapping[str, Any]) -> None:
    """Refuse (``ValueError``) a Retry Build while the Unit's complete ledger holds open non-code findings and no open
    ``code`` finding: a Build cannot fix them, so they never spend a Retry. Runs before the Retry limit, so the refusal
    spawns no assessment either; with an unfinished Verify Card the later guards refuse instead."""
    if not has_build_card(tasks, unit) or unfinished_verify_cards(tasks, unit):
        return
    ids = open_non_code_only(build_findings_ledger(linked_cards(board, tasks), runs, mechanical_receipts(workstream),
                                                   unit=unit))
    if ids:
        raise ValueError(
            f"{unit_label(unit)}: open findings {', '.join(ids)} are scenario or verification findings and no code "
            "finding is open; they go to a scenario fix or a verification fix, never a Build Retry. No Build Card "
            "was created."
        )
