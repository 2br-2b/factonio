"""Build Card spawning (including stacked Units)."""

from __future__ import annotations

import re
import shlex
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional

from ..config.config import (
    PLUGIN_ID,
    WORKER_PROFILE,
    kanban_spawn_lock,
    resolve_publish_policy,
    resolve_repo_max_retries,
    spec_file_path,
)
from ..harness import HARNESS_DIR_NAME, VERIFY_MD_NAME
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
from ..foundation.registries import resolve_repo_forge_id
from ..trail import record_transition
from ..foundation.vocabulary import contains_holdout_reference
from ..foundation.validators import (
    validate_branch_field,
    validate_default_branch,
    validate_pr_number,
    validate_workstream_slug,
)
from .common import (
    completion_contract_for_repo,
    enqueue_unit_name,
    facade,
    forge_publication_section,
    has_design_artifacts,
    local_only_delivery_section,
    optional_unit,
    phase_model_kwargs,
    require_supplied_unit_stamp,
    require_unit_stamp,
    strict_flag,
    unit_field,
    unit_line,
)
from ..verification.retry_assessment import retry_decision_stamp_line
from .contracts import format_impl_repro_section, validate_explicit_repro_file, validate_repro_test_path
from .guards import guard_closed_workstream, guard_non_code_only, retry_findings_ledger
from .retry_limit import guard_retry_limit
from .verify_cards import ref_check_cwd, validate_local_branch

_LEADING_BUILD_TAGS_RE = re.compile(r"^(?:\s*\[build\])+\s*", re.IGNORECASE)


def stack_sections(
    *, full_repo: str, target_base: str, default_branch: str, stack_parent_pr: Optional[int], publish_policy: str,
    forge: str = "github",
) -> tuple[str, str]:
    """``(header lines, ## Stacked Change section)`` of a stacked Implementation card."""
    stack_lines = f"- Target base branch: `{target_base}`\n"
    if stack_parent_pr is not None:
        stack_lines += f"- Stack parent Change: `{full_repo}#{stack_parent_pr}`\n"
    if publish_policy == "ask":
        return stack_lines, (
            f"\n## Stacked Change\n"
            f"This unit stacks on `{target_base}`, not `{default_branch}`. Rebase onto and diff against "
            f"`{target_base}` locally and report `base_branch: {target_base}`; the orchestrator opens the Change "
            f"against `{target_base}` with `factonio_publish_change` after approval.\n"
        )
    q = shlex.quote
    create = (f"glab mr create --target-branch {q(target_base)}" if forge == "gitlab"
              else f"gh pr create --base {q(target_base)}")
    return stack_lines, (
        f"\n## Stacked Change\n"
        f"This unit stacks on `{target_base}`, not `{default_branch}`. Run `git fetch origin {q(target_base)}`, "
        f"rebase onto and diff against `{q(f'origin/{target_base}...HEAD')}`, and open the Change with "
        f"`{create}`. After the parent lands, the orchestrator restacks this Change "
        f"with `factonio_restack_change`.\n"
    )


def branch_plan(
    *, target_base: str, default_branch: str, stack_parent_pr: Optional[int], seed_branch: Optional[str],
) -> tuple[bool, Optional[str]]:
    """``(is_stacked, seed_source)``: whether the Change stacks, and which branch tip seeds its worktree branch.

    ``seed_branch`` (a previous attempt's branch for a Retry continuation) only changes the seed source, never
    ``is_stacked`` or the target base; seeding a Retry from its own target base would drop the prior commits.
    """
    if seed_branch is not None and seed_branch == target_base:
        raise ValueError(f"seed_branch must differ from the target base branch {target_base!r}")
    is_stacked = bool(stack_parent_pr is not None or target_base != default_branch)
    if seed_branch is not None:
        return is_stacked, seed_branch
    return is_stacked, (target_base if target_base != default_branch else None)


def retry_continuation_section(seed_branch: str, target_base: str, repro_base: str) -> str:
    """``## Retry Continuation`` section of a Build card seeded from a previous attempt's branch.

    ``repro_base`` is the forge-aware ref ``prove-red`` runs against (``origin/<target_base>`` on a hosted forge).
    """
    return (
        f"\n## Retry Continuation\n"
        f"This Retry continues the same Change: the worktree branch starts at the tip of `{seed_branch}`, and its "
        f"commits stay with the fix on top, never a second Change for this Unit. The Change is rebased onto and "
        f"diffed against `{target_base}`; a linked regression test proves red against `{repro_base}` (`prove-red`); "
        f"`pr_title` / `pr_body` describe the full Change against `{target_base}`, never only the Retry delta; and "
        f"completion reports the new `head_sha`.\n"
    )


def validate_seed_branch(
    repo: Mapping[str, Any], seed_branch: str, *, base_branch: Optional[str], stack_parent_pr: Optional[int],
) -> str:
    """A ``seed_branch`` that may continue a Retry of ``repo``; ``ValueError`` before any side effect otherwise.

    Only ``publish_policy: ask`` repos qualify, and the name must be a literal branch git accepts
    (`validate_local_branch`): a revision expression such as ``main^0`` or ``feat/child~1`` would otherwise resolve
    past the target-base guard or drop the previous attempt's tip.
    """
    if resolve_publish_policy(repo=repo) != "ask":
        raise ValueError("seed_branch is only supported for publish_policy 'ask' (local-only Retries)")
    name = validate_local_branch(seed_branch, "seed_branch", ref_check_cwd(repo))
    default_branch = str(repo.get("default_branch") or "main")
    branch_plan(target_base=base_branch or default_branch, default_branch=default_branch,
                stack_parent_pr=stack_parent_pr, seed_branch=name)
    return name


def seed_worktree_branch(
    repo_path: str, project_slug: str, seed_source: str, seed_branch: Optional[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(seed result, branch kwargs)``: pre-seed a fresh local branch at ``seed_source`` for the card's worktree.

    A requested ``seed_branch`` that does not seed a new branch raises ``ValueError`` (no card is created); a
    plain stacked spawn soft-fails to an unpinned branch.
    """
    from ..repos import seed_stacked_branch

    kind = "retry" if seed_branch is not None else "stack"
    candidate = f"{project_slug}/{kind}-{uuid.uuid4().hex[:8]}"
    seed = seed_stacked_branch(repo_path, seed_source, candidate)
    if seed_branch is not None and not seed.get("seeded"):
        raise ValueError(f"seed_branch {seed_branch!r} could not seed a Retry branch: {seed.get('reason')}")
    return seed, ({"branch_name": candidate} if seed.get("ok") else {})


def spawn_build_guards(workstream: str, board: Optional[str], repo: Mapping[str, Any], unit: Optional[str],
                       allow_closed: bool, idempotency_key: Optional[str]) -> tuple[dict[str, Any], bool, str, str]:
    """``(trail evidence, replay, decision stamp line, generated sections)``: closed-workstream, non-code-only
    (`guards.guard_non_code_only`), Retry-limit (`retry_limit.guard_retry_limit`) and complete-round guards, then a Retry's ``## Fix Inventory`` (under an owner's
    ``complete_fix``) and generated ``## Findings Ledger`` (``""`` for a Unit's first Build).

    Must run under `kanban_spawn_lock`. Replaying an existing non-archived ``idempotency_key`` (``replay``) skips
    every guard: ``create_task`` returns that card, so no Retry is spent and no branch is seeded.
    """
    if find_idempotent_task(resolve_kanban_db_path(board), idempotency_key) is not None:
        return {}, True, "", ""
    closed_override, tasks, runs = guard_closed_workstream(workstream, board, allow_closed)
    guard_non_code_only(workstream, board, unit, tasks, runs)
    limit = guard_retry_limit(workstream, board, repo, unit, tasks, runs)
    ledger = retry_findings_ledger(workstream, board, unit, tasks, runs,
                                   retry_number=(limit["entry"] or {}).get("executions") or 0,
                                   max_retries=resolve_repo_max_retries(repo))
    decision_id = limit["decision_id"]
    return {
        **({"retry_decision_id": decision_id} if decision_id else {}),
        **({"closed_workstream_override": True} if closed_override else {}),
    }, False, retry_decision_stamp_line(decision_id) if decision_id else "", limit["fix_inventory"] + ledger


def spawn_build_card(
    repo_spec: str,
    workstream: str,
    unit_title: str,
    unit_body: str,
    *,
    parents: Optional[list[str]] = None,
    session_id: Optional[str] = None,
    board: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    base_branch: Optional[str] = None,
    stack_parent_pr: Optional[int] = None,
    repro_test_path: Optional[str] = None,
    unit: Optional[str] = None,
    allow_closed_workstream: bool = False,
    seed_branch: Optional[str] = None,
) -> dict[str, Any]:
    """Create one scoped Build worktree card (never exposes holdout/).

    ``unit`` stamps a validated `Unit` slug and enforces the unified `Retry` budget (``resolve_repo_max_retries``;
    unstamped Builds share the Workstream's implicit Unit): a repeat Build card past the budget raises
    `retry_limit.RetryLimitReached` and spawns at most one assessment Card; only the owner's recorded
    ``retry_limit_decision`` allows Builds past it, each stamped ``- Retry decision:``. A Retry is refused while any
    Verify Card of the Unit is unfinished, and its body ends with the generated ``## Findings Ledger``
    (`verification.findings_ledger`). A closed
    workstream raises unless ``allow_closed_workstream=True``. Both guards run read-only before any card,
    directory or branch exists; used overrides are recorded in the ``spawn_build`` trail row. Guards, branch
    seeding and card creation are serialized by `kanban_spawn_lock`; replaying an existing non-archived
    ``idempotency_key`` returns that card without spending a Retry. A ``- Unit:`` line in the supplied text or the
    generated body that does not parse back to ``unit`` raises ``ValueError`` before any side effect.

    A `bug` workstream's define-authored failing regression test (``repro_test_path`` or the files in
    `repro_dir_path(workstream)`) is surfaced in a `## Failing Bug Regression Test (from define)` section.

    ``base_branch`` (default: the repo's default branch) and ``stack_parent_pr`` make it a stacked
    card: a local branch is pre-seeded at the base tip when resolvable so the dispatcher's worktree
    starts on the parent, and the body instructs the worker to open the PR with ``--base``.

    ``seed_branch`` (``publish_policy: ask`` only) continues a local Retry: the worktree branch is a fresh branch at
    the tip of that previous attempt's branch, while the target base and ``is_stacked`` stay unchanged. A
    ``seed_branch`` that is not a literal branch name (e.g. ``main^0``), references holdout, is unresolvable or equals
    the target base, or any other publish policy, raises ``ValueError`` before any card, branch or trail row exists.
    """
    validate_workstream_slug(workstream)
    clean_unit = optional_unit(unit)
    allow_closed = strict_flag(allow_closed_workstream, "allow_closed_workstream")
    if base_branch is not None:
        base_branch = validate_default_branch(base_branch)
    if stack_parent_pr is not None:
        stack_parent_pr = validate_pr_number(stack_parent_pr, "stack_parent_pr")
    explicit_repro = validate_repro_test_path(repro_test_path)
    if explicit_repro is not None:
        validate_explicit_repro_file(explicit_repro)
    if seed_branch is not None:
        seed_branch = validate_branch_field(seed_branch, "seed_branch")
        if contains_holdout_reference(seed_branch):
            raise ValueError("seed_branch must not reference an Information Barrier (holdout) path")
    require_supplied_unit_stamp(clean_unit, workstream, unit_body)

    repo = facade().get_repo(repo_spec)
    if repo is None:
        raise ValueError(f"Repository {repo_spec!r} is not registered with Factonio.")
    if seed_branch is not None:
        seed_branch = validate_seed_branch(repo, seed_branch, base_branch=base_branch, stack_parent_pr=stack_parent_pr)
    with state_unknown_boundary(workstream), kanban_spawn_lock(resolve_kanban_db_path(board)):
        return spawn_build_locked(
            repo, workstream, unit_title, unit_body, parents=parents, session_id=session_id, board=board,
            idempotency_key=idempotency_key, base_branch=base_branch, stack_parent_pr=stack_parent_pr,
            repro_test_path=repro_test_path, clean_unit=clean_unit, allow_closed=allow_closed,
            seed_branch=seed_branch,
        )


def spawn_build_locked(
    repo: dict[str, Any],
    workstream: str,
    unit_title: str,
    unit_body: str,
    *,
    parents: Optional[list[str]],
    session_id: Optional[str],
    board: Optional[str],
    idempotency_key: Optional[str],
    base_branch: Optional[str],
    stack_parent_pr: Optional[int],
    repro_test_path: Optional[str],
    clean_unit: Optional[str],
    allow_closed: bool,
    seed_branch: Optional[str] = None,
) -> dict[str, Any]:
    """`spawn_build_card` after input validation, holding `kanban_spawn_lock`."""
    from ..repos import ensure_worktrees_excluded

    preflight_card_creation(workstream, board)  # paused or unknown state: refused before any guard or branch
    overrides, replay, decision_line, ledger_section = spawn_build_guards(workstream, board, repo, clean_unit,
                                                                          allow_closed, idempotency_key)
    slug = str(repo["slug"])
    full_repo = str(repo["repo"])
    repo_path = str(repo["path"])
    project_slug = str(repo.get("project_slug") or slug)
    spec_path = spec_file_path(workstream)
    design_dir = has_design_artifacts(workstream)
    model_info = phase_model_kwargs("build", slug)
    publish_policy = resolve_publish_policy(repo=repo)
    contract = completion_contract_for_repo(repo)
    design_line = f"- Approved Design directory: `{design_dir}` (treat `DESIGN.md` and previews as binding UI acceptance)\n" if design_dir else ""
    design_barrier_note = f" and `{design_dir}`" if design_dir else ""
    default_branch = str(repo.get("default_branch") or "main")
    target_base = base_branch or default_branch
    is_stacked, seed_source = branch_plan(target_base=target_base, default_branch=default_branch,
                                          stack_parent_pr=stack_parent_pr, seed_branch=seed_branch)
    repro_base = target_base if resolve_repo_forge_id(repo) == "local" else f"origin/{target_base}"
    repro_block, repro_barrier_note, repro_dir = format_impl_repro_section(workstream, repro_test_path,
                                                                           base_ref=repro_base)

    stack_lines, stack_section = ("", "")
    if is_stacked:
        stack_lines, stack_section = stack_sections(
            full_repo=full_repo, target_base=target_base, default_branch=default_branch,
            stack_parent_pr=stack_parent_pr, publish_policy=publish_policy, forge=resolve_repo_forge_id(repo),
        )
    seed_line, retry_section = (
        (f"- Seed branch: `{seed_branch}`\n", retry_continuation_section(seed_branch, target_base, repro_base))
        if seed_branch is not None else ("", "")
    )
    if publish_policy == "ask":
        local_section = "\n" + local_only_delivery_section(target_base)
    else:
        local_section = "\n" + forge_publication_section(repo, target_base)
    contract_section = facade()._format_impl_verification_contract(repo_path)
    contract_block = f"{contract_section}\n" if contract_section else ""

    body = (
        f"## Factonio Build Card\n"
        f"- Repository: `{full_repo}` (`{repo_path}`)\n"
        f"- Workstream: `{workstream}`\n"
        f"{unit_line(clean_unit)}"
        f"{decision_line}"
        f"- Specification: `{spec_path}`\n"
        f"{design_line}"
        f"- Default branch: `{repo.get('default_branch', 'main')}`\n"
        f"{stack_lines}"
        f"{seed_line}"
        f"- Publish policy: `{publish_policy}`\n"
        f"- Max retries: `{resolve_repo_max_retries(repo) or 3}`\n\n"
        f"## Unit\n{unit_body.strip()}\n"
        f"{stack_section}{retry_section}{local_section}\n"
        f"{repro_block}"
        f"{contract_block}"
        f"## Information Barrier\n"
        f"Read only the repository, `{spec_path}`{design_barrier_note}{repro_barrier_note}. "
        f"Do not search for or read any `holdout/` files.\n"
        f"{ledger_section}"
    )
    harness_path = str(Path(repo_path) / HARNESS_DIR_NAME / VERIFY_MD_NAME) if contract_section else None
    require_unit_stamp(body, clean_unit, "Generated Build card body")

    seed: Optional[dict[str, Any]] = None
    branch_kwargs: dict[str, Any] = {}
    if seed_source is not None and not replay:
        seed, branch_kwargs = seed_worktree_branch(repo_path, project_slug, seed_source, seed_branch)
    branch_seeded = bool(branch_kwargs)
    worktrees_excluded = False if replay else bool(ensure_worktrees_excluded(repo_path).get("excluded"))

    card_title = f"[build] {_LEADING_BUILD_TAGS_RE.sub('', unit_title.strip())}"[:120]
    effective_session_id = resolve_calling_session_id(session_id)
    with open_board(board) as conn:
        task_id = create_workstream_task(
            conn,
            title=card_title,
            body=body,
            assignee=WORKER_PROFILE,
            created_by=PLUGIN_ID,
            workspace_kind="worktree",
            workspace_path=repo_path,
            project_id=project_slug,
            workstream=workstream,
            parents=parents or [],
            idempotency_key=idempotency_key,
            skills=["factonio:build"],
            model_override=model_info["model_override"],
            provider_override=model_info["provider_override"],
            reasoning_effort=model_info["reasoning_effort"],
            goal_mode=False,
            session_id=effective_session_id,
            board=board,
            completion_contract=contract,
            **branch_kwargs,
        )
        subscribed = facade().auto_subscribe_task(conn, task_id, session_id=effective_session_id)

    record_transition(
        "spawn_build",
        workstream=workstream,
        repo_slug=slug,
        phase="build",
        card_id=task_id,
        why=unit_title.strip(),
        evidence={
            "parents": list(parents or []),
            "design_linked": bool(design_dir),
            "completion_contract": contract,
            "publish_policy": publish_policy,
            "base_branch": target_base,
            "is_stacked": is_stacked,
            "stack_parent_pr": stack_parent_pr,
            "seed_branch": seed_branch,
            "branch_seeded": branch_seeded,
            "branch_name": branch_kwargs.get("branch_name"),
            "seed_reason": (seed or {}).get("reason"),
            "harness_present": bool(contract_section),
            "repro_linked": bool(repro_block),
            "worktrees_excluded": worktrees_excluded,
            **unit_field(clean_unit),
            **overrides,
        },
        result="spawned",
    )
    enqueue_best_effort("card_name", task_id, {"title": card_title, "phase": "build", "work": unit_body},
                        repo_slug=slug)
    enqueue_unit_name(slug, workstream, unit=clean_unit, card_id=task_id, title=unit_title.strip(), work=unit_body)

    return {
        "ok": True,
        "task_id": task_id,
        "phase": "build",
        "workstream": workstream,
        "repo": full_repo,
        "model": model_info["resolved"],
        "completion_contract": contract,
        "publish_policy": publish_policy,
        "subscribed": subscribed,
        "base_branch": target_base,
        "is_stacked": is_stacked,
        "stack_parent_pr": stack_parent_pr,
        "seed_branch": seed_branch,
        "branch_seeded": branch_seeded,
        "branch_name": branch_kwargs.get("branch_name"),
        "harness_present": bool(contract_section),
        "harness_path": harness_path,
        "repro_linked": bool(repro_block),
        "repro_dir": repro_dir,
        "worktrees_excluded": worktrees_excluded,
        **unit_field(clean_unit),
    }
