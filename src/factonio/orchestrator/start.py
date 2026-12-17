"""Workstream start: Define / Investigate / direct Build Cards and start summaries."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from ..config.config import (
    PLUGIN_ID,
    WORKER_PROFILE,
    WORKSTREAM_MODES,
    holdout_dir_path,
    kanban_spawn_lock,
    investigation_report_path,
    repro_dir_path,
    resolve_publish_policy,
    resolve_repo_max_retries,
    spec_file_path,
)
from ..foundation.store_kanban import (
    board_file,
    create_workstream_task,
    open_board,
    resolve_calling_session_id,
    resolve_kanban_db_path,
)
from ..summaries import enqueue_best_effort
from .. import trail
from ..trail import contains_holdout_reference, recall_decisions, record_transition
from ..foundation.validators import make_workstream, validate_workstream_slug
from .contracts import format_journey_section
from .pause import board_errors, start_board_claim, start_bootstrap
from .common import (
    completion_contract_for_repo,
    enqueue_unit_name,
    facade,
    forge_publication_section,
    local_only_delivery_section,
    mode_contract_section,
    optional_unit,
    phase_model_kwargs,
    require_supplied_unit_stamp,
    require_unit_stamp,
    unit_field,
    unit_line,
    verification_gap_section,
)


RECALL_SECTION_MAX_CHARS = 2000


def definition_recall(repo_ids: list[str], request: str, workstream: str) -> tuple[str, int]:
    """Best-effort read-only recall block for a Definition card; ``("", 0)`` on no match or error.

    ``repo_ids`` carries every identifier of the registered repository (``owner/repo`` and slug), since
    decisions may have been logged under either.
    """
    try:
        recall = recall_decisions(repo=repo_ids, query=request, exclude_workstream=workstream, limit=8)
        if not recall.get("ok") or not recall.get("items"):
            return "", 0
        section = facade().render_recall_markdown(recall, max_chars=RECALL_SECTION_MAX_CHARS)
        if contains_holdout_reference(section):  # information barrier: fail closed, never inject
            facade().logger.warning("factonio recall dropped for %s: holdout reference survived redaction", workstream)
            return "", 0
        return section, len(recall["items"])
    except Exception as exc:  # recall is advisory: it must never block starting a workstream
        facade().logger.warning("factonio recall skipped for %s: %s", workstream, exc)
        return "", 0


def build_direct_impl_card(ctx: dict[str, Any], *, publish_policy: str) -> tuple[str, str]:
    """``(title, body)`` of a direct (``skip_define`` / ``quick``) Build card."""
    repo = ctx["repo"]
    body = (
        f"## Factonio Build Card\n"
        f"- Repository: `{ctx['full_repo']}` (`{ctx['repo_path']}`)\n"
        f"- Workstream: `{ctx['workstream']}`\n"
        f"{unit_line(ctx.get('unit'))}"
        f"- Merge policy: `{repo.get('merge_policy', 'ask')}`\n"
        f"- Publish policy: `{publish_policy}`\n"
        f"- Max retries: `{resolve_repo_max_retries(repo) or 3}`\n"
        f"{ctx['issue_line']}{ctx['escape_line']}\n"
        f"## Task\n{ctx['request'].strip()}\n\n"
        f"## Instructions\n"
    )
    if publish_policy == "ask":
        body += (
            "Follow the preloaded `factonio:build` skill, except that publication is replaced by the "
            "Local-Only Delivery rules below.\n\n"
            + local_only_delivery_section(str(repo.get("default_branch") or "main"))
        )
    else:
        body += (
            f"Follow the preloaded `factonio:build` skill. Deliver the scoped change from this worktree as one PR "
            f"against `{repo.get('default_branch', 'main')}` whose repository tests pass at its head, and record "
            f"`pr_number`, `published_pr`, `head_sha`, and `repo` in completion metadata.\n\n"
            + forge_publication_section(repo, str(repo.get("default_branch") or "main"))
        )
    if ctx["mode_section"]:
        body += "\n" + ctx["mode_section"]
    contract_section = facade()._format_impl_verification_contract(ctx["repo_path"])
    if contract_section:
        body += "\n" + contract_section
    return f"{ctx['escape_prefix']}[build] {ctx['short_title']}", body


def mode_lines(mode: str) -> str:
    """Canonical ``- Workstream Mode:`` field plus the ``- Mode:`` stamp; `verification.parse_workstream_mode` reads both."""
    return f"- Workstream Mode: `{mode}`\n- Mode: `{mode}`\n"


def build_investigate_card(ctx: dict[str, Any], *, mode: str, report_path: Optional[Path]) -> tuple[str, str]:
    body = (
        f"## Factonio Define Card (read-only investigation)\n"
        f"- Repository: `{ctx['full_repo']}` (`{ctx['repo_path']}`)\n"
        f"- Workstream: `{ctx['workstream']}`\n"
        f"{mode_lines(mode)}"
        f"- Investigation report path: `{report_path}`\n"
        f"{ctx['issue_line']}{ctx['escape_line']}\n"
        f"## Request\n{ctx['request'].strip()}\n\n"
        f"## Instructions\n"
        f"Follow the preloaded `factonio:define` skill (§1c investigate contract). Inspect the repository at "
        f"`{ctx['repo_path']}` read-only, reproduce and root-cause the problem, and write the report to "
        f"`{report_path}`. Complete the card with `report_path` and `root_cause` in metadata.\n\n"
        + ctx["mode_section"]
    )
    if ctx["escaped_from"]:
        body += (
            "\n" + verification_gap_section(str(ctx["escaped_from"]))
            + f"In investigate mode, write this analysis into `{report_path}` instead of `spec.md`.\n"
        )
    return f"{ctx['escape_prefix']}[define] [investigate] {ctx['short_title']}", body


DEFINE_MODE_LABELS = {
    "bug": "bug diagnosis",
    "refactor": "behavior-preserving refactor",
    "perf": "performance optimization",
}


PROSE_SCENARIO_INSTRUCTION = (
    "Hidden scenarios are prose `.md` files only, never executable scripts (`.py`, `.js`, `.mjs`, `.cjs`, `.sh`); "
    "nothing under the holdout directory is ever executed.\n"
)


def acceptance_instructions(acceptance_path: Path) -> str:
    return (
        f"Also write `{acceptance_path}`: the public Acceptance Contract Behavior Check reads instead of "
        f"`spec.md`. It contains ONLY the Goals & Acceptance Criteria, the Non-goals, and the public Verification "
        f"commands / runnable contracts (zero Technical approach, zero `holdout/` references).\n"
    )


def build_define_card(
    ctx: dict[str, Any],
    *,
    mode: str,
    spec_path: Path,
    holdout_dir: Path,
    report_path: Optional[Path],
    acceptance_path: Optional[Path],
    repro_dir: Optional[Path] = None,
) -> tuple[str, str]:
    """``(title, body)`` of a Define card (read-only ``investigate`` or spec-writing)."""
    if acceptance_path is None:
        return build_investigate_card(ctx, mode=mode, report_path=report_path)
    body = (
        f"## Factonio Define Card ({DEFINE_MODE_LABELS.get(mode, 'feature definition')})\n"
        f"- Repository: `{ctx['full_repo']}` (`{ctx['repo_path']}`)\n"
        f"- Workstream: `{ctx['workstream']}`\n"
        f"{mode_lines(mode)}"
        f"- Specification output path: `{spec_path}`\n"
        f"- Acceptance Contract output path: `{acceptance_path}`\n"
        f"- Hidden Holdout directory: `{holdout_dir}`\n"
        + (f"- Regression test artifact directory: `{repro_dir}`\n" if repro_dir is not None else "")
        + f"{ctx['issue_line']}{ctx['escape_line']}\n"
        f"## Request\n{ctx['request'].strip()}\n\n"
        f"## Instructions\n"
        f"Follow the preloaded `factonio:define` skill. From the repository at `{ctx['repo_path']}`, "
        f"write `{spec_path}` (goals and acceptance criteria, non-goals, technical approach, verification commands, "
        f"and a task DAG whose unit count matches the reported `planned_units`), "
        f"and write hidden black-box verification scenarios under `{holdout_dir}` (never referenced inside `spec.md`).\n"
        f"A multi-unit Task DAG (>1 unit) puts each unit's scenarios in `{holdout_dir}/<unit-slug>/` (matching "
        f"`units[].slug`) so Behavior Check scopes to that unit; a single-unit DAG keeps them flat.\n"
        + PROSE_SCENARIO_INSTRUCTION
        + acceptance_instructions(acceptance_path)
    )
    if ctx["mode_section"]:
        body += "\n" + ctx["mode_section"]
    if ctx["escaped_from"]:
        body += "\n" + verification_gap_section(str(ctx["escaped_from"]))
    return f"{ctx['escape_prefix']}[define] {ctx['short_title']}", body


def direct_unit(unit: Any, go_direct: bool) -> Optional[str]:
    if unit is not None and not go_direct:
        raise ValueError("unit applies only to direct Build workstreams (mode='quick' or skip_define=True)")
    return optional_unit(unit)


def enqueue_start_summaries(ctx: Mapping[str, Any], task_id: str, card_title: str, *, phase: str,
                            go_direct: bool) -> None:
    """Opt-in names for a new workstream, its first card and (direct Build only) its delivery unit."""
    slug, workstream, request = str(ctx["repo"]["slug"]), str(ctx["workstream"]), str(ctx["request"])
    enqueue_best_effort("workstream_name", workstream,
                        {"title": ctx["short_title"], "request": request, "repository": ctx["full_repo"]},
                        repo_slug=slug)
    enqueue_best_effort("card_name", task_id, {"title": card_title, "phase": phase, "request": request},
                        repo_slug=slug)
    if go_direct:
        enqueue_unit_name(slug, workstream, unit=ctx.get("unit"), card_id=task_id, title=card_title, work=request)


def start_card_plan(repo: Mapping[str, Any], workstream: str, request: str, canon_mode: str, *, short_title: str,
                    go_direct: bool, read_only: bool, escaped_from: Optional[str], issue_number: Optional[int],
                    unit: Optional[str], publish_policy: str) -> dict[str, Any]:
    """The first Card of a start (title, body, skill, completion contract) and its run paths. It creates the
    Workstream's run directories, so start calls it only once the state check passed."""
    slug, full_repo, repo_path = str(repo["slug"]), str(repo["repo"]), str(repo["path"])
    spec_path = spec_file_path(workstream)
    holdout_dir = holdout_dir_path(workstream)
    report_path = investigation_report_path(workstream) if read_only else None
    repro_dir = repro_dir_path(workstream) if canon_mode == "bug" and not go_direct else None
    # The bug contract is Definition-only: a direct Implementation card has no `[define]` to author the test.
    mode_section = "" if go_direct and canon_mode == "bug" else mode_contract_section(
        canon_mode, report_path=report_path, repro_dir=repro_dir
    )
    acceptance_path = facade().acceptance_file_path(workstream) if not (go_direct or read_only) else None
    ctx = {
        "repo": repo,
        "full_repo": full_repo,
        "repo_path": repo_path,
        "workstream": workstream,
        "short_title": short_title,
        "request": request,
        "mode_section": mode_section,
        "escape_prefix": "[escape] " if escaped_from else "",
        "escape_line": f"\nEscaped from: {escaped_from}\n" if escaped_from else "",
        "issue_line": f"- GitHub Issue: {full_repo}#{int(issue_number)}\n" if issue_number is not None else "",
        "escaped_from": escaped_from,
        "unit": unit,
    }
    recall_count = 0
    if go_direct:
        card_title, card_body = build_direct_impl_card(ctx, publish_policy=publish_policy)
        require_unit_stamp(card_body, unit, "Generated Build card body")
        skill_name, contract = "factonio:build", completion_contract_for_repo(dict(repo))
    else:
        card_title, card_body = build_define_card(
            ctx, mode=canon_mode, spec_path=spec_path, holdout_dir=holdout_dir,
            report_path=report_path, acceptance_path=acceptance_path, repro_dir=repro_dir,
        )
        journey_section = format_journey_section(repo_path)
        if journey_section:
            card_body += "\n" + journey_section
        recall_section, recall_count = definition_recall([full_repo, slug], request, workstream)
        if recall_section:
            card_body += "\n" + recall_section
        skill_name, contract = "factonio:define", "local-only"
    return {"ctx": ctx, "title": card_title, "body": card_body, "skill": skill_name, "contract": contract,
            "recall_count": recall_count, "spec_path": spec_path, "holdout_dir": holdout_dir,
            "report_path": report_path, "acceptance_path": acceptance_path, "repro_dir": repro_dir}


def start_workstream(
    repo_spec: str,
    request: str,
    *,
    mode: str = "feature",
    title: Optional[str] = None,
    issue_number: Optional[int] = None,
    skip_define: bool = False,
    escaped_from: Optional[str] = None,
    session_id: Optional[str] = None,
    board: Optional[str] = None,
    unit: Optional[str] = None,
) -> dict[str, Any]:
    """Start a Factonio workstream on a registered GitHub repository. Its ``start_workstream`` Trail entry commits
    before its first Card; a Trail that cannot be written refuses the start with no Card.

    ``unit`` (direct ``quick`` / ``skip_define`` Build cards only) stamps a validated `Unit` slug on the card.
    """
    from hermes_cli.kanban_db_connect import write_txn

    canon_mode = mode.strip().lower() if isinstance(mode, str) else ""
    if canon_mode not in WORKSTREAM_MODES:
        raise ValueError(f"mode must be one of {', '.join(repr(k) for k in WORKSTREAM_MODES)}, got {mode!r}")
    read_only = canon_mode == "investigate"
    if read_only and skip_define:
        raise ValueError(
            "mode='investigate' is a read-only Definition-phase workstream and cannot skip_define; "
            "use mode='bug' or 'quick' for a code change."
        )
    clean_unit = direct_unit(unit, bool(skip_define) or canon_mode == "quick")
    if skip_define or canon_mode == "quick":
        require_supplied_unit_stamp(clean_unit, request, escaped_from)

    repo = facade().get_repo(repo_spec)
    if repo is None:
        raise ValueError(
            f"Repository {repo_spec!r} is not registered with Factonio. "
            "Run `hermes factonio add owner/repo` or call `factonio_add_repo` first."
        )

    slug = str(repo["slug"])
    full_repo = str(repo["repo"])
    project_slug = str(repo.get("project_slug") or slug)
    short_title = (title or request.strip().splitlines()[0])[:72].strip()
    workstream = validate_workstream_slug(
        make_workstream(slug, issue_number=issue_number, label=short_title if issue_number is None else None))
    go_direct = skip_define or canon_mode == "quick"
    publish_policy = resolve_publish_policy(repo=repo)
    phase = "build" if go_direct else "define"
    model_info = phase_model_kwargs(phase, slug)
    effective_session_id = resolve_calling_session_id(session_id)
    with board_errors(workstream), kanban_spawn_lock(resolve_kanban_db_path(board)), \
            open_board(board) as conn, start_bootstrap(conn, workstream):
        # Run directories and the Card body come only after the state check: a refused start creates nothing.
        plan = start_card_plan(repo, workstream, request, canon_mode, short_title=short_title, go_direct=go_direct,
                               read_only=read_only, escaped_from=escaped_from, issue_number=issue_number,
                               unit=clean_unit, publish_policy=publish_policy)
        evidence = {"mode": canon_mode, "skill": plan["skill"], "issue_number": issue_number,
                    "skip_define": bool(go_direct), "read_only": read_only, "escaped_from": escaped_from,
                    "completion_contract": plan["contract"], "publish_policy": publish_policy,
                    "board": board_file(conn), **unit_field(clean_unit)}
        # The start row commits before the first Card does: the Card is created inside an open board transaction,
        # the row is written, then the Card commits. A Trail write that fails rolls the Card back, so a Workstream's
        # Cards always follow its Trail entry and a Trail missing later is lost state, never "never paused". The row
        # claims this board inside its own append transaction (`start_board_claim`): of two starts that passed the
        # gate on different boards, the loser raises `WorkstreamOnOtherBoard` and its Card rolls back.
        with write_txn(conn):
            task_id = create_workstream_task(
                conn,
                title=plan["title"],
                body=plan["body"],
                assignee=WORKER_PROFILE,
                created_by=PLUGIN_ID,
                workspace_kind="worktree" if go_direct else "dir",
                workspace_path=str(repo["path"]),
                project_id=project_slug if go_direct else "",
                workstream=workstream,
                skills=[plan["skill"]],
                model_override=model_info["model_override"],
                provider_override=model_info["provider_override"],
                reasoning_effort=model_info["reasoning_effort"],
                goal_mode=not go_direct,
                session_id=effective_session_id,
                board=board,
                completion_contract=plan["contract"],
            )
            trail.log_decision_once("start_workstream", existing=start_board_claim(conn, workstream),
                                    workstream=workstream, repo_slug=slug, phase=phase, card_id=task_id,
                                    why=short_title, evidence=evidence, result="spawned")
        subscribed = facade().auto_subscribe_task(conn, task_id, session_id=effective_session_id)
    ctx, card_title = plan["ctx"], plan["title"]
    spec_path, holdout_dir = plan["spec_path"], plan["holdout_dir"]
    report_path, acceptance_path, repro_dir = plan["report_path"], plan["acceptance_path"], plan["repro_dir"]
    skill_name, contract, recall_count = plan["skill"], plan["contract"], plan["recall_count"]

    if escaped_from:
        record_transition(
            "escaped_regression",
            workstream=workstream,
            repo_slug=slug,
            phase="escape",
            card_id=task_id,
            why=f"Regression escaped verification card {escaped_from}",
            evidence={"escaped_from": str(escaped_from), "fix_card_id": task_id},
            result="recorded",
        )
    enqueue_start_summaries(ctx, task_id, card_title, phase=phase, go_direct=go_direct)

    return {
        "ok": True,
        "task_id": task_id,
        "phase": phase,
        "skill": skill_name,
        "workstream": workstream,
        "repo": full_repo,
        "repo_slug": slug,
        "spec_path": str(spec_path),
        "holdout_dir": str(holdout_dir),
        "model": model_info["resolved"],
        "completion_contract": contract,
        "publish_policy": publish_policy,
        "subscribed": subscribed,
        "mode": canon_mode,
        "read_only": read_only,
        "report_path": str(report_path) if report_path is not None else None,
        "acceptance_path": str(acceptance_path) if acceptance_path is not None else None,
        "repro_dir": str(repro_dir) if repro_dir is not None else None,
        "recall_count": recall_count,
        **unit_field(clean_unit),
    }
