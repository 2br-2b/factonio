"""Read-only Workstream closure projection and Unit Retry budget guards (kanban.db + trail.db)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from ..config.config import PLUGIN_ID, get_root_hermes_home_path, list_repos, resolve_repo_max_retries
from ..metrics import define_planned_units, merged_prs_from_trail, workstream_modes_from_trail
from ..foundation.store_kanban import query_workstream_cards, resolve_kanban_db_path
from ..trail import contains_holdout_reference, workstream_closure_marks_from_trail
from ..foundation.validators import safe_workstream_dirname
from ..metrics.workstream_closure import workstream_closure
from ..verification.panel import (
    card_targets,
    check_unit_retry_budget,
    parse_workstream_mode,
    summarize_unit_retries,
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


def report_file_exists(workstream: str, stamped_path: Optional[str]) -> bool:
    """Read-only: is the investigation report a regular file? (never creates the run directory)"""
    path = stamped_path or str(
        get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / "runs" / safe_workstream_dirname(workstream) / "investigation.md"
    )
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


def guard_unit_retry_budget(unit: Optional[str], repo: Mapping[str, Any], tasks: list[dict[str, Any]],
                            runs: Mapping[str, Any], allow: bool) -> bool:
    """Unified `Retry` budget for another Build card on ``unit``; returns whether the override was used."""
    if unit is None:
        return False
    limit = resolve_repo_max_retries(repo)
    entry = summarize_unit_retries(tasks, runs, max_retries=limit)["by_unit"].get(unit)
    allowed, reason = check_unit_retry_budget(entry, limit)
    if allowed:
        return False
    if not allow:
        used = (entry or {}).get("retries")
        raise ValueError(
            f"Unit {unit!r}: {reason} (retries used: {used}, max_retries: {limit}). Escalate, or pass "
            "allow_retry_overflow=True to spawn another Build card (recorded in trail.db)."
        )
    return True
