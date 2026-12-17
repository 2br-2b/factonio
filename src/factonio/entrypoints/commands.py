"""CLI subcommand registration (`hermes factonio ...`) as a declarative `CommandSpec` registry."""

from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..config.config import in_worker_context, strict_overlap_rebase_policy
from ..harness import (
    approve_harness,
    audit_harness,
    bootstrap_verify_harness,
    check_harness,
    harness_env,
    harness_setup,
    list_journeys,
    migrate_harness,
    prove_red_before_green,
    show_harness,
    verify_formal_model,
)
from ..repos.issues import triage_repo_issues
from ..repos.journey_acceptance import accept_journey_loosening_change
from ..setup.profile_setup import init_factonio_profile, run_doctor
from ..repos import (
    CountersignConflictError,
    CountersignForgeError,
    CountersignOwnerOnlyError,
    CountersignUnavailableError,
    RepoNotFoundError,
    add_repo,
    countersign_change,
    countersign_specialists,
    land_change,
    owner_only_fields_error,
    publish_pr,
    revoke_countersign,
    update_repo,
)
from ..runtime.otlp_sinks import save_telemetry, send_lines, telemetry_status, telemetry_updates
from ..trail import render_trail_markdown, trail_payload
from ..foundation.validators import validate_full_sha
from ..foundation.vocabulary import REPO_OPT_IN_FIELDS, StateUnknown
from .commands_admin import (
    build_arena_parser,
    build_cache_parser,
    build_eval_parser,
    build_init_parser,
    build_issues_parser,
    build_metrics_parser,
    build_telemetry_parser,
    build_trail_parser,
    collect_trail_export,
    emit_rendered,
    handle_arena,
    handle_cache,
    handle_eval,
    handle_metrics,
    handle_trail_audit,
    handle_trail_recall,
    NOT_EXPORT_FLAGS,
    print_doctor,
    print_init,
    print_issue_triage,
    print_telemetry,
    print_trail_export,
    render_trail_summary_text,
    TELEMETRY_WRITE_FLAGS,
    TRAIL_ACTIONS,
)
from .commands_common import (
    add_json_flag,
    cli_trail_context,
    emit_error_and_exit,
    emit_json,
    exit_unless,
    merge_method_label,
    publish_policy_label,
    usage_error_exit,
)
from .commands_harness import (
    build_harness_parser,
    hook_timeout,
    print_harness,
    run_harness_arch_starter,
    run_harness_flag_starter,
    run_harness_formal_starter,
    run_harness_o11y_starter,
    run_harness_prove_sensitivity,
    run_harness_run_mechanical_checks,
    run_harness_structure_starter,
    run_harness_verify_trace,
)
from .commands_repos import (
    build_add_parser,
    build_models_parser,
    build_panel_parser,
    build_remove_parser,
    build_update_parser,
    handle_list,
    handle_models,
    handle_panel,
    handle_remove,
    max_retries_label,
    opt_ins_line,
    rebuild_command_kwargs,
    rebuild_command_label,
    retry_limit_kwargs,
    UPDATE_FIELDS,
)
from .commands_retry import build_retry_decision_parser, handle_retry_decision
from .commands_specialists import build_specialists_parser, handle_specialists
from .commands_workstreams import (
    build_archive_parser,
    build_change_gate_parser,
    build_close_change_parser,
    build_countersign_parser,
    build_done_parser,
    build_land_change_parser,
    build_pause_resume_parser,
    build_publish_change_parser,
    build_restack_parser,
    build_start_parser,
    build_status_parser,
    build_verify_parser,
    build_worktrees_parser,
    countersign_preflight,
    handle_archive,
    handle_change_gate,
    handle_close_change,
    handle_done,
    handle_pause,
    handle_restack,
    handle_resume,
    handle_start,
    handle_status,
    handle_verify,
    handle_worktrees,
    print_audit,
    print_countersign,
    print_land,
    print_pr_gate_signals,
    print_prune,
    print_publish,
    print_restack_one,
)


# --- Per-command parser builders and handlers -----------------------------------------------------------
# Each builder calls the subparser factory with a literal command name: `harness/detect.py` discovers CLI surfaces by
# scanning this file for those literals, and multi-action commands keep a positional `action` (no nested subparsers).


def _parser_init(sub: Any) -> Any:
    p = sub.add_parser("init", help="Create or update the dedicated headless `factonio` worker profile.")
    return build_init_parser(p)


def _handle_init(args: Any, as_json: bool, plugin_dir: Path) -> None:
    res = init_factonio_profile(
        plugin_dir,
        apply_root_config=bool(args.apply_config),
        force_soul=bool(args.force),
        max_concurrent_workers=args.workers,
        force_plugin_link=bool(args.force_link),
    )
    if as_json:
        emit_json(res)
    else:
        print_init(res)


def _parser_add(sub: Any) -> Any:
    p = sub.add_parser("add", help="Register a GitHub, GitLab or local Repository with Factonio.")
    return build_add_parser(p)


def _refuse_owner_only_in_worker(fields: Any, as_json: bool) -> None:
    """Worker-profile CLI runs never set ``OWNER_ONLY_REPO_FIELDS``; the owner CLI keeps every field."""
    error = owner_only_fields_error(fields) if in_worker_context() else None
    if error:
        emit_error_and_exit(error, as_json)


def _refuse_in_worker(command: str, as_json: bool) -> None:
    if in_worker_context():
        emit_error_and_exit(
            f"`hermes factonio {command}` is owner-only: run it outside the factonio worker profile and outside any "
            "Kanban worker run (HERMES_KANBAN_TASK).", as_json,
        )


def _handle_add(args: Any, as_json: bool, plugin_dir: Path) -> None:
    policy_kwargs = {
        k: getattr(args, k)
        for k in ("publish_policy", "overlap_rebase_policy", "gate_verify_on_ci", "merge_method", *REPO_OPT_IN_FIELDS)
        if getattr(args, k, None) is not None
    }
    policy_kwargs.update(retry_limit_kwargs(args))
    try:
        if "overlap_rebase_policy" in policy_kwargs:
            strict_overlap_rebase_policy(policy_kwargs["overlap_rebase_policy"], source="overlap_rebase_policy")
        policy_kwargs.update(rebuild_command_kwargs(args))
        _refuse_owner_only_in_worker([*policy_kwargs, *(["merge_policy"] if args.merge_policy is not None else [])],
                                     as_json)
        res = add_repo(
            args.repo,
            local_path=args.local_path,
            merge_policy=args.merge_policy,
            clone=not bool(args.no_clone),
            host=args.host,
            local_only=bool(args.local_only),
            forge=args.forge,
            **policy_kwargs,
        )
    except ValueError as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
        return
    r = res["repo"]
    print(f"Registered {r['repo']} (slug: {r['slug']})")
    print(f"  Forge: {r.get('forge') or 'github'}" + (f" ({r['host']})" if r.get("host") else "")
          + (" (local-only, no remote)" if r.get("local_only") else ""))
    print(f"  Path: {r['path']} (project: {r['project_slug']})")
    print(f"  Default branch: {r['default_branch']} | Required checks: {len(r['required_checks'])}")
    print(
        f"  Merge policy: {r['merge_policy']} | Merge method: {merge_method_label(r)}"
        f" | Publish policy: {publish_policy_label(r)} | Max retries: {max_retries_label(r)}"
    )
    print(f"  CI pre-gate: {r.get('gate_verify_on_ci') or 'inherit'}")
    print(f"  Generated rebuild: {rebuild_command_label(r)}")
    print(opt_ins_line(r))


def _parser_update(sub: Any) -> Any:
    p = sub.add_parser(
        "update",
        aliases=["edit"],
        help="Update configuration parameters for a registered Repository.",
    )
    return build_update_parser(p)


def _handle_update(args: Any, as_json: bool, plugin_dir: Path) -> None:
    flag_map = {field: getattr(args, field, None) for field in UPDATE_FIELDS}
    kwargs = {k: v for k, v in flag_map.items() if v is not None}
    kwargs.update(retry_limit_kwargs(args))
    try:
        kwargs.update(rebuild_command_kwargs(args))
        _refuse_owner_only_in_worker(kwargs, as_json)
        res = update_repo(args.repo, actor="cli", **kwargs)
    except (RepoNotFoundError, ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
        return
    r = res["repo"]
    print(f"Updated {r.get('repo')} (slug: {r['slug']}): {', '.join(res['updated_fields'])}")
    print(
        f"  Branch: {r.get('default_branch', 'main')} | Merge policy: {r.get('merge_policy', 'ask')}"
        f" | Merge method: {merge_method_label(r)}"
        f" | Publish policy: {publish_policy_label(r)} | Max retries: {max_retries_label(r)}"
    )
    print(
        f"  Design provider: {r.get('design_provider') or 'inherit'}"
        f" | Design approval: {r.get('design_approval') or 'inherit'}"
        f" | Default rigor: {r.get('default_rigor') or 'inherit'}"
        f" | Overlap rebase: {r.get('overlap_rebase_policy') or 'inherit'}"
        f" | CI pre-gate: {r.get('gate_verify_on_ci') or 'inherit'}"
    )
    print(f"  Generated rebuild: {rebuild_command_label(r)}")
    print(opt_ins_line(r))


def _parser_remove(sub: Any) -> Any:
    p = sub.add_parser("remove", help="Unregister a Repository from Factonio (keeps local files).")
    return build_remove_parser(p)


def _parser_list(sub: Any) -> Any:
    return sub.add_parser("list", help="List registered Factonio Repositories.")


def _parser_models(sub: Any) -> Any:
    p = sub.add_parser("models", help="Show resolved provider/model per Factonio Phase.")
    return build_models_parser(p)


def _parser_panel(sub: Any) -> Any:
    p = sub.add_parser(
        "panel",
        help="Evaluate a high-rigor Verification Panel's fail-closed consensus (read-only Kanban).",
    )
    return build_panel_parser(p)


def _parser_specialists(sub: Any) -> Any:
    p = sub.add_parser(
        "specialists",
        help="Show a Repository's owner-configured specialist reviewers and their review, or (owner-only) set or "
             "remove one reviewer.",
    )
    return build_specialists_parser(p)


def _parser_start(sub: Any) -> Any:
    p = sub.add_parser(
        "start",
        help="Start a Workstream (feature, bug, quick, refactor, perf, or read-only investigate).",
    )
    return build_start_parser(p)


def _parser_status(sub: Any) -> Any:
    p = sub.add_parser("status", help="Show active Factonio Workstreams and their Kanban Cards.")
    return build_status_parser(p)


def _parser_verify(sub: Any) -> Any:
    p = sub.add_parser(
        "verify",
        help="Run the zero-LLM Mechanical Verification, then spawn the Code Check and Behavior Check Cards.",
    )
    return build_verify_parser(p)


def _parser_change_gate(sub: Any) -> Any:
    p = sub.add_parser("change-gate", help="Inspect a Change's live HEAD, review and CI status on its forge.")
    return build_change_gate_parser(p)


def _parser_restack(sub: Any) -> Any:
    p = sub.add_parser(
        "restack-change",
        help="Rebase a stacked Change (or every child of a parent) onto its new base with patch-id continuity.",
    )
    return build_restack_parser(p)


def _parser_publish_change(sub: Any) -> Any:
    p = sub.add_parser(
        "publish-change",
        help="Push a verified local branch by exact SHA and open its Change (GitHub PR / GitLab MR; fail-closed on drift).",
    )
    return build_publish_change_parser(p)


def _handle_publish_change(args: Any, as_json: bool, plugin_dir: Path) -> None:
    _refuse_in_worker("publish-change", as_json)
    res = publish_pr(
        args.repo,
        args.branch,
        expected_head_sha=args.expected_head_sha,
        title=args.title,
        body=args.body,
        body_file=args.body_file,
        base_branch=args.base_branch,
        draft=bool(args.draft),
        remote=args.remote,
        workstream=args.workstream,
        card_id=args.card_id,
        actor="cli",
    )
    if as_json:
        emit_json(res)
    else:
        print_publish(res)
    exit_unless(res.get("published"))


def _parser_land_change(sub: Any) -> Any:
    p = sub.add_parser(
        "land-change",
        help="Owner-only: land a verified Change at its exact HEAD SHA through the Merge Gate (any merge_policy).",
    )
    return build_land_change_parser(p)


def _handle_land_change(args: Any, as_json: bool, plugin_dir: Path) -> None:
    _refuse_in_worker("land-change", as_json)
    try:
        res = land_change(
            args.repo, args.change_id, expected_head_sha=validate_full_sha(args.expected_head_sha),
            method=args.method, delete_branch=not args.keep_branch,
            allow_patch_continuity=bool(args.allow_patch_continuity),
            allow_stacked_merge=bool(args.allow_stacked_merge), fetch=bool(args.fetch),
            workstream=args.workstream, card_id=args.card_id, actor="cli",
        )
    except (RepoNotFoundError, ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        print_land(res, args.repo, args.change_id)
    exit_unless(res.get("merged") or res.get("queued"))


def _parser_retry_decision(sub: Any) -> Any:
    p = sub.add_parser(
        "retry-decision",
        help="Owner-only: record the one Retry-limit decision on a Unit's done assessment Card (--confirm).",
    )
    return build_retry_decision_parser(p)


def _parser_countersign(sub: Any) -> Any:
    p = sub.add_parser(
        "countersign",
        help="Owner-only: accept a rejected / inconclusive verification round of one Change at its exact HEAD SHA "
             "(or --revoke a countersign), so land-change can land it.",
    )
    return build_countersign_parser(p)


def _handle_countersign(args: Any, as_json: bool, plugin_dir: Path) -> None:
    _refuse_in_worker("countersign", as_json)
    error = countersign_preflight(args)
    if error is not None:
        emit_error_and_exit(error, as_json)
    try:
        if args.revoke is not None:
            res = revoke_countersign(args.repo, args.change_id, args.revoke, why=args.why, actor="cli")
        elif args.specialists:
            res = countersign_specialists(
                args.repo, args.change_id, expected_head_sha=args.expected_head_sha,
                specialist_reviewer_ids=args.specialists, policy_revision=args.policy_revision,
                base_branch=args.base_branch, why=args.why, actor="cli",
            )
        else:
            res = countersign_change(
                args.repo, args.change_id, expected_head_sha=args.expected_head_sha, verify_card_ids=args.cards,
                panel_id=args.panel, why=args.why, actor="cli", workstream=args.workstream,
            )
    except CountersignConflictError as exc:
        expected = exc.expected
        if "specialist_reviewer_ids" in expected:
            emit_error_and_exit(f"{exc} (expected specialist_reviewer_ids {expected['specialist_reviewer_ids']}, "
                                f"policy_revision {expected.get('policy_revision')!r}, head_sha "
                                f"{expected.get('head_sha')!r}, base_branch {expected.get('base_branch')!r})", as_json)
        emit_error_and_exit(f"{exc} (expected verify_card_ids {expected.get('verify_card_ids')}, panel_id "
                             f"{expected.get('panel_id')!r})", as_json)
    except (CountersignOwnerOnlyError, CountersignForgeError, CountersignUnavailableError, RepoNotFoundError,
            ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        print_countersign(res)


def _parser_close_change(sub: Any) -> Any:
    p = sub.add_parser(
        "close-change",
        help="Close (abandon) or supersede a Factonio Change (PR / MR) and archive its Kanban Cards (fail-closed).",
    )
    return build_close_change_parser(p)


def _parser_archive(sub: Any) -> Any:
    p = sub.add_parser(
        "archive",
        help="Archive every Factonio Kanban Card of a Workstream (refuses while any Card is running).",
    )
    return build_archive_parser(p)


def _parser_pause(sub: Any) -> Any:
    p = sub.add_parser(
        "pause",
        help="Owner-only: pause one Workstream at its next transition (running Cards finish, nothing new starts).",
    )
    return build_pause_resume_parser(p, "Workstream to pause.")


def _parser_resume(sub: Any) -> Any:
    p = sub.add_parser(
        "resume",
        help="Owner-only: resume a paused Workstream from its current state (approves nothing).",
    )
    return build_pause_resume_parser(p, "Paused Workstream to resume.")


def _parser_done(sub: Any) -> Any:
    p = sub.add_parser(
        "done",
        help="Owner-only: mark a Workstream Done (refuses while a Card is live or a started Unit's Change is open).",
    )
    return build_done_parser(p)


def _handle_done(args: Any, as_json: bool, plugin_dir: Path) -> None:
    _refuse_in_worker("done", as_json)
    handle_done(args, as_json, plugin_dir)


def _parser_worktrees(sub: Any) -> Any:
    p = sub.add_parser(
        "worktrees",
        help="Audit git worktrees into safety buckets (read-only unless --prune-safe or --strip-regenerable).",
    )
    return build_worktrees_parser(p)


def _parser_cache(sub: Any) -> Any:
    p = sub.add_parser(
        "cache",
        help="Report (status, read-only) or prune (owner only) the persistent Repository caches and throwaway "
        "checkouts below plugin-data/factonio/.",
    )
    return build_cache_parser(p)


def _parser_trail(sub: Any) -> Any:
    p = sub.add_parser("trail", help="Show the append-only Factonio Decision Trail (trail.db).")
    return build_trail_parser(p)


def _handle_trail_export(args: Any, as_json: bool) -> None:
    # Identity, not equality: `--limit 0` == False must still be rejected.
    rejected = [flag for dest, flag in NOT_EXPORT_FLAGS
                if getattr(args, dest, None) is not None and getattr(args, dest) is not False]
    if rejected:
        usage_error_exit(f"trail export-otlp does not accept {', '.join(rejected)}", as_json)
    if args.send:
        _refuse_in_worker("trail export-otlp --send", as_json)
    try:
        exports, out, url = collect_trail_export(args)
    except (ValueError, OSError, sqlite3.Error) as exc:
        emit_error_and_exit(exc, as_json)
    send = send_lines(url, [e.line for e in exports]) if url else None
    res: dict[str, Any] = {
        "ok": not (send and send["failed"]), "workstreams": [e.summary() for e in exports],
        "spans": sum(e.spans for e in exports), "events": sum(e.events for e in exports), "out": out, "send": send,
        "requests": None if out is not None else [e.request for e in exports],
    }
    if send and send["failed"]:
        res["error"] = f"{send['failed']} of {len(exports)} OTLP request(s) failed"
    print_trail_export(res, exports, as_json)
    exit_unless(res["ok"])


def _handle_trail(args: Any, as_json: bool, plugin_dir: Path) -> None:
    action = getattr(args, "action", None)
    if action is not None and action not in TRAIL_ACTIONS:
        usage_error_exit(f"invalid trail action (choose from {', '.join(TRAIL_ACTIONS)})", as_json)
    if action == "export-otlp":
        _handle_trail_export(args, as_json)
        return
    if getattr(args, "out", None) is not None or getattr(args, "send", False):
        usage_error_exit("--out and --send require `hermes factonio trail export-otlp`", as_json)
    if getattr(args, "recall", False):
        handle_trail_recall(args, as_json)
        return
    if getattr(args, "audit", False):
        handle_trail_audit(args, as_json)
        return
    payload = trail_payload(
        workstream=args.workstream,
        repo=args.repo,
        phase=args.phase,
        card_id=args.card_id,
        limit=args.limit if args.limit is not None else 50,
    )
    emit_rendered(
        payload, as_json, args.markdown, lambda p: render_trail_markdown(p["decisions"]), render_trail_summary_text
    )


def _parser_metrics(sub: Any) -> Any:
    p = sub.add_parser(
        "metrics",
        help="Show factory KPIs, capture a long-term trail.db snapshot, or show snapshot history.",
    )
    return build_metrics_parser(p)


def _parser_harness(sub: Any) -> Any:
    p = sub.add_parser(
        "harness",
        help="Bootstrap, validate, show, list journey contracts (journeys), drift-audit, prove red-before-green, "
        "prove probe sensitivity, replay a "
        "formal JSONL trace (verify-trace) or model-check a formal spec (verify-model), run the zero-LLM "
        "Mechanical Checks, migrate schema v2/v3 to v4, print (env) or run (setup) "
        "the owner-approved cache environment and setup of a Worktree, scaffold a non-clobbering formal starter kit "
        "(formal-starter), OTLP/JSON span capture (o11y-starter) or feature-flag audit script and registry "
        "(flag-starter), Go / Rust architecture graph check and baseline (arch-starter), git-relative file-LOC "
        "check, config and native-linter structural recipe (structure-starter), or (owner only) approve the exact "
        "auto-executed command digest of a Repository's .factonio/ harness.",
    )
    return build_harness_parser(p)


def _run_harness_prove_red(args: Any) -> dict[str, Any]:
    if not args.base_ref or not getattr(args, "cmd", None):
        raise ValueError("harness prove-red requires --base <ref> and --cmd \"<command>\"")
    return prove_red_before_green(
        args.repo, base_ref=args.base_ref, command=args.cmd, test_files=getattr(args, "test_files", None),
        timeout=hook_timeout(args),
    )


def _run_harness_verify_model(args: Any) -> dict[str, Any]:
    if not getattr(args, "config_path", None):
        raise ValueError("harness verify-model requires --config <trace_config.json>")
    if getattr(args, "trace_path", None):
        raise ValueError("harness verify-model checks the model only; replay a trace with harness verify-trace")
    return verify_formal_model(args.repo, config_path=args.config_path, spec_path=getattr(args, "spec_path", None),
                               timeout=hook_timeout(args))


def _run_harness_approve(args: Any) -> dict[str, Any]:
    """``harness approve``: the owner's Harness approval, or with ``--accept-journey-loosening`` the exact acceptance of
    one head's journey-contract loosening (`repos.journey_acceptance`)."""
    accept = bool(getattr(args, "accept_journey_loosening", False))
    if getattr(args, "why", None) is not None and not accept:
        raise ValueError("--why applies only to harness approve --accept-journey-loosening")
    if getattr(args, "allow_paths", None) and not accept:
        raise ValueError("--allow-path applies only to harness approve --accept-journey-loosening")
    if not accept:
        return approve_harness(args.repo, ref=getattr(args, "ref", None), revoke=bool(getattr(args, "revoke", False)))
    if getattr(args, "revoke", False):
        raise ValueError("--accept-journey-loosening cannot be combined with --revoke")
    if getattr(args, "ref", None) is None or getattr(args, "base_ref", None) is None:
        raise ValueError("harness approve --accept-journey-loosening requires --ref <full head SHA> and --base <ref>")
    return accept_journey_loosening_change(args.repo, ref=args.ref, base_ref=args.base_ref, why=args.why,
                                           allowed_paths=getattr(args, "allow_paths", None))


def _run_harness_migrate(args: Any) -> dict[str, Any]:
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        _refuse_in_worker("harness migrate", bool(getattr(args, "json", False)))
    return migrate_harness(args.repo, dry_run=dry_run,
                           **{k: v for k, v in cli_trail_context().items() if k != "actor"})


_HARNESS_RUNNERS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "prove-red": _run_harness_prove_red,
    "prove-sensitivity": run_harness_prove_sensitivity,
    "verify-trace": run_harness_verify_trace,
    "verify-model": _run_harness_verify_model,
    "run-mechanical-checks": run_harness_run_mechanical_checks,
    "approve": _run_harness_approve,
    "migrate": _run_harness_migrate,
    "env": lambda args: harness_env(args.repo),
    "setup": lambda args: harness_setup(args.repo, timeout=getattr(args, "timeout", None)),
    "formal-starter": run_harness_formal_starter,
    "o11y-starter": run_harness_o11y_starter,
    "flag-starter": run_harness_flag_starter,
    "arch-starter": run_harness_arch_starter,
    "structure-starter": run_harness_structure_starter,
}


def _run_harness(args: Any) -> dict[str, Any]:
    action = args.action
    if getattr(args, "evidence", None) is not None and action != "journeys":
        raise ValueError(f"--evidence applies only to harness journeys, not {action}")
    if action == "init":
        return bootstrap_verify_harness(args.repo, force=bool(args.force), dry_run=bool(args.dry_run), prove=bool(args.prove))
    if action == "check":
        return check_harness(
            args.repo, run_doctor=bool(args.run_doctor), run_hooks=bool(args.run_hooks), base_ref=args.base_ref,
            run_read_only_probes=bool(getattr(args, "run_read_only_probes", False)),
            parallel_hooks=bool(getattr(args, "parallel_hooks", False)),
        )
    if action in _HARNESS_RUNNERS:
        return _HARNESS_RUNNERS[action](args)
    if action == "show":
        return show_harness(args.repo)
    if action == "journeys":
        return list_journeys(args.repo, evidence=getattr(args, "evidence", None))
    return audit_harness(args.repo, base_ref=args.base_ref, **cli_trail_context())


def _handle_harness(args: Any, as_json: bool, plugin_dir: Path) -> None:
    action = args.action
    try:
        res = _run_harness(args)
    except ValueError as exc:  # verify-model: exit 2 on invalid args/config (1 stays its fail/unrunnable exit)
        emit_error_and_exit(exc, as_json, code=2 if action == "verify-model" else 1)
    if as_json:
        emit_json(res if action == "env" else {"action": action, **res})  # env: exactly its documented keys
    else:
        print_harness(action, res)
    exit_unless(res.get("ok") and not (action == "audit" and res.get("drifted")))


def _parser_issues(sub: Any) -> Any:
    p = sub.add_parser(
        "issues",
        help="Read-only GitHub Issues intake triage (stop-the-line, allowlist, dedup, .factonio/ translation).",
    )
    return build_issues_parser(p)


def _handle_issues(args: Any, as_json: bool, plugin_dir: Path) -> None:
    try:
        res = triage_repo_issues(
            args.repo,
            issue_number=args.issue,
            labels=args.label,
            require_opt_in_label=args.require_label,
            allowed_authors=args.allow_author,
            allowed_labels=args.allow_label,
            limit=args.limit,
        )
    except (ValueError, RuntimeError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        print_issue_triage(res)


def _parser_eval(sub: Any) -> Any:
    p = sub.add_parser(
        "eval",
        help="Blind A/B skill/model eval, Information Barrier transcript audit, skill bloat or portability check (offline).",
    )
    return build_eval_parser(p)


def _parser_doctor(sub: Any) -> Any:
    return sub.add_parser("doctor", help="Verify git, gh auth, worker profile, Kanban config, and Phase models.")


def _handle_doctor(args: Any, as_json: bool, plugin_dir: Path) -> None:
    res = run_doctor(plugin_dir)
    if as_json:
        emit_json(res)
    else:
        print_doctor(res)
    exit_unless(res["ok"])


def _parser_arena(sub: Any) -> Any:
    p = sub.add_parser(
        "arena",
        help="Opt-in arena: competing cross-vendor define/design candidates plus a judge (spawn), or its progress (status).",
    )
    return build_arena_parser(p)


def _parser_telemetry(sub: Any) -> Any:
    p = sub.add_parser(
        "telemetry",
        help="Show (read-only) or set (owner only) the OTLP trace export settings in the root config.yaml.",
    )
    return build_telemetry_parser(p)


def _handle_telemetry(args: Any, as_json: bool, plugin_dir: Path) -> None:
    updated: list[str] = []
    if any(getattr(args, k, None) not in (None, False) for k in TELEMETRY_WRITE_FLAGS):
        _refuse_in_worker("telemetry --export/--endpoint/--file-path", as_json)
        try:
            updates = telemetry_updates(
                export=args.export, endpoint=args.endpoint, clear_endpoint=bool(args.clear_endpoint),
                file_path=args.file_path, clear_file_path=bool(args.clear_file_path))
            save_telemetry(updates)
        except ValueError as exc:
            emit_error_and_exit(exc, as_json)
        updated = sorted(updates)
    res = {"ok": True, "updated": updated, **telemetry_status()}
    if as_json:
        emit_json(res)
        return
    print_telemetry(res)


# --- Declarative registry ---------------------------------------------------------------------------------

CommandHandler = Callable[[argparse.Namespace, bool, Path], None]


@dataclass(frozen=True)
class CommandSpec:
    """One `hermes factonio <name>` subcommand: its parser builder and its handler."""

    name: str
    register_parser: Callable[[Any], Any]
    handler: CommandHandler
    aliases: tuple[str, ...] = ()
    json_help: str = "Output machine-readable JSON."
    adds_own_json: bool = False


COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("init", _parser_init, _handle_init),
    CommandSpec("add", _parser_add, _handle_add),
    CommandSpec("update", _parser_update, _handle_update, aliases=("edit",)),
    CommandSpec("remove", _parser_remove, handle_remove),
    CommandSpec("list", _parser_list, handle_list),
    CommandSpec("models", _parser_models, handle_models),
    CommandSpec("panel", _parser_panel, handle_panel),
    CommandSpec("specialists", _parser_specialists, handle_specialists),
    CommandSpec("start", _parser_start, handle_start),
    CommandSpec("status", _parser_status, handle_status),
    CommandSpec("verify", _parser_verify, handle_verify),
    CommandSpec("change-gate", _parser_change_gate, handle_change_gate),
    CommandSpec("restack-change", _parser_restack, handle_restack),
    CommandSpec("publish-change", _parser_publish_change, _handle_publish_change),
    CommandSpec("land-change", _parser_land_change, _handle_land_change),
    CommandSpec("countersign", _parser_countersign, _handle_countersign),
    CommandSpec("retry-decision", _parser_retry_decision, handle_retry_decision),
    CommandSpec("close-change", _parser_close_change, handle_close_change),
    CommandSpec("archive", _parser_archive, handle_archive),
    CommandSpec("done", _parser_done, _handle_done),
    CommandSpec("pause", _parser_pause, handle_pause),
    CommandSpec("resume", _parser_resume, handle_resume),
    CommandSpec("worktrees", _parser_worktrees, handle_worktrees),
    CommandSpec("cache", _parser_cache, handle_cache),
    CommandSpec("trail", _parser_trail, _handle_trail, json_help="Output the {decisions, summary, filters} JSON contract."),
    CommandSpec("metrics", _parser_metrics, handle_metrics),
    CommandSpec("harness", _parser_harness, _handle_harness),
    CommandSpec("issues", _parser_issues, _handle_issues),
    CommandSpec("eval", _parser_eval, handle_eval, adds_own_json=True),
    CommandSpec("doctor", _parser_doctor, _handle_doctor),
    CommandSpec("arena", _parser_arena, handle_arena),
    CommandSpec("telemetry", _parser_telemetry, _handle_telemetry),
)

_COMMANDS_BY_NAME: dict[str, CommandSpec] = {
    name: spec for spec in COMMAND_SPECS for name in (spec.name, *spec.aliases)
}

_USAGE = (
    "Usage: hermes factonio {init|add|update|remove|list|models|start|status|verify|panel|specialists|change-gate"
    "|publish-change"
    "|land-change|countersign|retry-decision|close-change|archive|done|pause|resume|restack-change|worktrees|cache"
    "|harness|eval|issues|trail|metrics|arena|telemetry|doctor} [--json]"
)


def setup_parser(parser: Any) -> None:
    """Build the `hermes factonio` parser: a root `--json` plus every `CommandSpec` subparser."""
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    sub = parser.add_subparsers(dest="factonio_cmd")
    for spec in COMMAND_SPECS:
        command_parser = spec.register_parser(sub)
        if not spec.adds_own_json:
            add_json_flag(command_parser, help=spec.json_help)


def handle_cli(args: Any, plugin_dir: Path) -> None:
    """Dispatch parsed `hermes factonio` args to the matching `CommandSpec` handler."""
    spec = _COMMANDS_BY_NAME.get(getattr(args, "factonio_cmd", None) or "")
    if spec is None:
        print(_USAGE)
        return
    as_json = bool(getattr(args, "json", False))
    try:
        spec.handler(args, as_json, plugin_dir)
    except StateUnknown as exc:  # every command's state_unknown refusal: ok false, blocked_by, exit 1
        emit_error_and_exit(exc, as_json)


def register_cli(ctx: Any, plugin_dir: Path) -> None:
    """Register `hermes factonio <subcommand>`."""
    ctx.register_cli_command(
        "factonio",
        help=(
            "Manage the Factonio pure-Hermes software factory "
            "(init, add, update, models, start, status, verify, panel, specialists, change-gate, publish-change, land-change, countersign, retry-decision, close-change, archive, pause, resume, restack-change, worktrees, cache, "
            "harness, "
            "eval, issues, "
            "trail, metrics, arena, telemetry, doctor)."
        ),
        setup_fn=setup_parser,
        handler_fn=lambda args: handle_cli(args, plugin_dir),
    )


# Pre-split private names, still importable from this module.
_print_prune = print_prune
_print_audit = print_audit
_print_pr_gate_signals = print_pr_gate_signals
_print_restack_one = print_restack_one
