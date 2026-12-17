"""Design Card spawning."""

from __future__ import annotations

from typing import Any, Optional

from ..config.config import (
    PLUGIN_ID,
    WORKER_PROFILE,
    design_dir_path,
    kanban_spawn_lock,
    resolve_design_provider,
    spec_file_path,
)
from ..foundation.store_kanban import (
    create_workstream_task,
    find_idempotent_task,
    open_board,
    preflight_card_creation,
    resolve_calling_session_id,
    resolve_kanban_db_path,
    state_unknown_boundary,
)
from ..summaries import enqueue_best_effort
from ..trail import record_transition
from ..foundation.validators import validate_workstream_slug
from .common import facade, phase_model_kwargs, strict_flag
from .guards import guard_closed_workstream


def _provider_instruction(provider: str, design_dir: Any) -> str:
    """The provider-specific handoff: only the external Claude Design Session needs a brief file."""
    if provider == "claude-design":
        return (f"Hand the external Claude Design Session its brief in `{design_dir}/.design-brief.md` and record "
                f"the `claude.ai/artifact/<id>` link. ")
    return "This Card is the brief: write no separate brief file. "


def spawn_design_card(
    repo_spec: str,
    workstream: str,
    *,
    title: Optional[str] = None,
    brief: Optional[str] = None,
    provider: Optional[str] = None,
    parents: Optional[list[str]] = None,
    session_id: Optional[str] = None,
    board: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    allow_closed_workstream: bool = False,
) -> dict[str, Any]:
    """Create a Design card (pure-Hermes prototyping by default, or opt-in Claude Design `/design`).

    A closed workstream (`workstream_closure_status`) is refused before any card or directory exists unless
    ``allow_closed_workstream=True`` (recorded as ``closed_workstream_override`` in trail.db). The guard and card
    creation run under `kanban_spawn_lock`; replaying an existing non-archived ``idempotency_key`` returns that card.
    """
    validate_workstream_slug(workstream)
    allow_closed = strict_flag(allow_closed_workstream, "allow_closed_workstream")
    repo = facade().get_repo(repo_spec)
    if repo is None:
        raise ValueError(f"Repository {repo_spec!r} is not registered with Factonio.")
    with state_unknown_boundary(workstream), kanban_spawn_lock(resolve_kanban_db_path(board)):
        return spawn_design_locked(repo, workstream, title=title, brief=brief, provider=provider, parents=parents,
                                   session_id=session_id, board=board, idempotency_key=idempotency_key,
                                   allow_closed=allow_closed)


def spawn_design_locked(repo: dict[str, Any], workstream: str, *, title: Optional[str], brief: Optional[str],
                        provider: Optional[str], parents: Optional[list[str]], session_id: Optional[str],
                        board: Optional[str], idempotency_key: Optional[str], allow_closed: bool) -> dict[str, Any]:
    """`spawn_design_card` under `kanban_spawn_lock`: an idempotent replay skips the closed-workstream refusal."""
    preflight_card_creation(workstream, board)  # paused or unknown state: refused before skip_design is recorded
    replay = find_idempotent_task(resolve_kanban_db_path(board), idempotency_key) is not None
    closed_override = False if replay else guard_closed_workstream(workstream, board, allow_closed)[0]

    slug = str(repo["slug"])
    full_repo = str(repo["repo"])
    repo_path = str(repo["path"])
    spec_path = spec_file_path(workstream)
    design_dir = design_dir_path(workstream)
    design_info = resolve_design_provider(repo_slug=slug, override=provider)

    if design_info["effective"] == "off":
        record_transition(
            "skip_design",
            workstream=workstream,
            repo_slug=slug,
            phase="design",
            why=str(design_info["reason"]),
            evidence={"design_provider": design_info["configured"]},
            result="skipped",
        )
        return {
            "ok": False,
            "skipped": True,
            "phase": "design",
            "workstream": workstream,
            "repo": full_repo,
            "design_provider": design_info,
            "reason": design_info["reason"],
        }

    if design_info["configured"] == "claude-design" and not design_info["claude_available"]:
        raise ValueError(
            f"{design_info['reason']} Install `claude` on PATH, or set `design_provider` to `hermes`."
        )

    model_info = phase_model_kwargs("design", slug)
    short_title = (title or f"UI/UX design for {workstream}").strip()[:108]
    brief_block = f"\n## Design Brief\n{brief.strip()}\n" if (brief and brief.strip()) else ""

    body = (
        f"## Factonio Design Card\n"
        f"- Repository: `{full_repo}` (`{repo_path}`)\n"
        f"- Workstream: `{workstream}`\n"
        f"- Specification: `{spec_path}`\n"
        f"- Design output directory: `{design_dir}`\n"
        f"- Design provider: `{design_info['effective']}` (configured: `{design_info['configured']}`)\n"
        f"- Approval policy: `{design_info['approval']}`\n"
        f"{brief_block}\n"
        f"## Information Barrier\n"
        f"Read only the repository and `{spec_path}`. Do not search for or read any `holdout/` files.\n\n"
        f"## Instructions\n"
        f"Follow the preloaded `factonio:design` skill using provider `{design_info['effective']}`. "
        f"Deliver the smallest faithful design the owner can approve and Build can implement without guessing a "
        f"material UX decision; scale it to visual impact and uncertainty. "
        f"Write a concise binding `{design_dir}/DESIGN.md` (user path or `Flow unchanged`, changed interactions, "
        f"meaningful states, responsive and accessibility behavior, design system fit, owner constraints and "
        f"measurements, Acceptance Criteria -> Behavior Map, Non-Goals) plus self-contained static HTML previews "
        f"under `{design_dir}`, then inspect rendered screenshots (desktop and narrow for responsive UI) and report "
        f"checked and not-checked states before completing. "
        f"Block with `needs_input` on a material product or UX ambiguity. "
        f"{_provider_instruction(design_info['effective'], design_dir)}"
        f"Do not edit repository production code or open a PR from this card.\n"
    )

    card_title = f"[design] {short_title}"[:120]
    effective_session_id = resolve_calling_session_id(session_id)
    with open_board(board) as conn:
        task_id = create_workstream_task(
            conn,
            title=card_title,
            body=body,
            assignee=WORKER_PROFILE,
            created_by=PLUGIN_ID,
            workspace_kind="dir",
            workspace_path=repo_path,
            project_id="",
            workstream=workstream,
            parents=parents or [],
            idempotency_key=idempotency_key,
            skills=["factonio:design"],
            model_override=model_info["model_override"],
            provider_override=model_info["provider_override"],
            reasoning_effort=model_info["reasoning_effort"],
            goal_mode=True,
            session_id=effective_session_id,
            board=board,
            completion_contract="local-only",
        )
        subscribed = facade().auto_subscribe_task(conn, task_id, session_id=effective_session_id)

    record_transition(
        "spawn_design",
        workstream=workstream,
        repo_slug=slug,
        phase="design",
        card_id=task_id,
        why=short_title,
        evidence={
            "design_provider": design_info["effective"],
            "approval": design_info["approval"],
            "parents": list(parents or []),
            **({"closed_workstream_override": True} if closed_override else {}),
        },
        result="spawned",
    )
    enqueue_best_effort("card_name", task_id, {"title": card_title, "phase": "design", "brief": brief or ""},
                        repo_slug=slug)

    return {
        "ok": True,
        "task_id": task_id,
        "phase": "design",
        "skill": "factonio:design",
        "workstream": workstream,
        "repo": full_repo,
        "design_dir": str(design_dir),
        "design_provider": design_info,
        "model": model_info["resolved"],
        "subscribed": subscribed,
    }
