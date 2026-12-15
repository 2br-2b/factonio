"""Repository registry, Workstream, Verification Panel, Arena and status agent tools (`ToolSpec` + handler)."""

from __future__ import annotations

from typing import Any

from ..arena.arena import ARENA_TARGETS, evaluate_arena, spawn_arena
from ..config.config import (
    DESIGN_PROVIDERS,
    in_worker_context,
    GATE_VERIFY_ON_CI_POLICIES,
    check_cross_model_warning,
    list_repos,
    resolve_all_phase_models,
    MERGE_METHODS,
    resolve_design_provider,
    strict_merge_method,
)
from ..harness import HOOK_KINDS
from ..orchestrator import (
    WORKSTREAM_MODES,
    evaluate_verification_panel,
    spawn_design_card,
    spawn_verification_pair,
    start_workstream,
    workstream_status,
)
from ..orchestrator.workstream_done import mark_workstream_done
from ..repos import AGENT_EDITABLE_REPO_FIELDS, add_repo, owner_only_fields_error, update_repo
from ..foundation.vocabulary import FORGE_IDS
from .agent_tools_common import (
    ALLOW_CLOSED_SCHEMA,
    GATE_VERIFY_ON_CI_HELP,
    MAX_RETRIES_HELP,
    MERGE_METHOD_HELP,
    MODEL_ENTRY_SCHEMA,
    passthrough,
    present,
    strict_bool,
    strict_int,
    ToolSpec,
    UNIT_SCHEMA,
)


def _refuse_owner_only_fields(args: dict[str, Any]) -> None:
    """Agents never set the safety/policy fields in ``OWNER_ONLY_REPO_FIELDS`` (even to ``null``), nor the retired
    ``max_fix_rounds`` spelling of ``max_retries``."""
    error = owner_only_fields_error(args)
    if error:
        raise ValueError(error)
    if "max_fix_rounds" in args:
        raise ValueError("max_fix_rounds is no longer accepted: pass max_retries.")


def _tool_add_repo(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    _refuse_owner_only_fields(args)
    # An omitted merge_method / Retry limit inherits; a present one (even null) is forwarded raw so add_repo fails
    # closed on null or invalid values. An explicit merge_method must be a concrete value (null /
    # "inherit" clear only on update), checked here before add_repo touches gh or disk.
    policy_kwargs = {k: args[k] for k in ("merge_method", "max_retries") if k in args}
    if "merge_method" in policy_kwargs:
        strict_merge_method(policy_kwargs["merge_method"], source="merge_method")
    if "forge" in args and args["forge"] is None:
        raise ValueError("forge must be one of github, gitlab, local when given; omit it to infer the forge")
    forge_kwargs = {k: args[k] for k in ("host", "local_only", "forge") if args.get(k) is not None}
    return add_repo(
        args.get("repo"),
        local_path=args.get("local_path"),
        clone=bool(args.get("clone", True)),
        **policy_kwargs,
        **forge_kwargs,
    )


ADD_REPO_TOOL = ToolSpec(
    name="factonio_add_repo",
    description=(
        "Register a repository (`owner/repo`, `group/subgroup/repo` or URL) on its forge (`github`, `gitlab` or "
        "`local`) with Factonio, clone it locally if missing, anchor a Hermes Project for deterministic worktrees, "
        "and inspect required CI checks. Self-hosted hosts (`host`, optionally `host:port`) need an explicit `forge`; "
        "local-only Git repositories use `local_only` (or forge='local')."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {
                "type": "string",
                "description": (
                    "Repository as 'owner/repo', 'group/subgroup/.../repo' (GitLab), a forge URL, or 'local/<name>' "
                    "for a local-only Git repository. Omit with local_path + local_only=true to derive local/<dir name>."
                ),
            },
            "local_path": {
                "type": "string",
                "description": "Local checkout path override (required for a local-only repository).",
            },
            "host": {
                "type": "string",
                "description": (
                    "Self-hosted forge host, optionally with ':port' (e.g. 'github.example.com', "
                    "'gitlab.internal:8443'); must match a URL's host and needs an explicit forge. Omit for "
                    "github.com / gitlab.com."
                ),
            },
            "forge": {
                "type": "string",
                "enum": list(FORGE_IDS),
                "description": (
                    "Forge: 'github', 'gitlab' or 'local'. Inferred from github.com / gitlab.com URLs, local-only "
                    "specs and bare 'owner/repo' (github); required for a self-hosted URL or host."
                ),
            },
            "local_only": {
                "type": "boolean",
                "description": (
                    "Register an existing local Git checkout on the local forge: never calls gh / glab, forces "
                    "publish_policy 'ask', and lands verified branches locally (land_change) instead of remote "
                    "changes."
                ),
            },
            "merge_method": {
                "type": "string", "enum": list(MERGE_METHODS), "description": MERGE_METHOD_HELP + " Omit to inherit.",
            },
            "max_retries": {"type": "integer", "minimum": 1, "description": MAX_RETRIES_HELP},
            "clone": {"type": "boolean", "default": True, "description": "Clone via gh / glab if not present locally."},
        },
    },
    handler=_tool_add_repo,
)


def _tool_update_repo(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    updates = {k: v for k, v in args.items() if k != "repo"}
    _refuse_owner_only_fields(updates)
    unknown = sorted(set(updates) - set(AGENT_EDITABLE_REPO_FIELDS))
    if unknown:
        raise ValueError(
            f"Unknown or immutable field(s): {', '.join(unknown)}. "
            f"Editable fields: {', '.join(AGENT_EDITABLE_REPO_FIELDS)}"
        )
    return update_repo(str(args["repo"]), actor="orchestrator", **updates)


UPDATE_REPO_TOOL = ToolSpec(
    name="factonio_update_repo",
    description=(
        "Update settings of an already-registered Factonio Repository. Only fields you pass are changed: "
        "merge_method, max_retries, default_branch, design_provider. Pass 'inherit' (or null) "
        "for merge_method/design_provider to clear the per-Repository override and use the global default. The "
        "owner-only policy fields (merge_policy, publish_policy, design_approval, default_rigor, overlap_rebase_policy, "
        "gate_verify_on_ci, generated_rebuild_command, o11y_check, flag_audit) are refused: the owner sets them with `hermes factonio update` "
        "or the Dashboard. specialist_reviewers is refused too: the owner uses `hermes factonio specialists set|remove`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "description": "Registered Repository slug or 'owner/repo'."},
            "merge_method": {
                "type": "string",
                "enum": [*MERGE_METHODS, "inherit"],
                "description": MERGE_METHOD_HELP + " 'inherit' (or null) clears it.",
            },
            "max_retries": {"type": "integer", "minimum": 1, "description": MAX_RETRIES_HELP},
            "default_branch": {"type": "string", "description": "Base branch for PRs and worktrees."},
            "design_provider": {
                "type": "string",
                "enum": [*DESIGN_PROVIDERS, "inherit"],
                "description": "Design Phase provider override; 'inherit' clears it.",
            },
        },
        "required": ["repo"],
    },
    handler=_tool_update_repo,
)


def _tool_start(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    if "kind" in args:
        raise ValueError("kind is no longer accepted: pass mode.")
    return start_workstream(
        str(args["repo"]),
        str(args["request"]),
        mode=args.get("mode", "feature"),
        title=args.get("title"),
        issue_number=args.get("issue_number"),
        skip_define=bool(args.get("skip_define", False)),
        escaped_from=args.get("escaped_from"),
        session_id=kwargs.get("session_id"),
        **passthrough(args, "unit"),
    )


START_TOOL = ToolSpec(
    name="factonio_start",
    description=(
        "Start a Factonio software factory Workstream on a registered GitHub Repository. Creates the initial "
        "Define Card (or a direct Build Card for quick Workstreams) on the dedicated `factonio` "
        "worker profile with the configured Phase model. Workstream Modes: feature, bug, quick, refactor "
        "(behavior-preservation pins), perf (baseline, target, workload and reproducible before/after benchmark), "
        "investigate (read-only root-cause report at `report_path`; cannot skip_define, no source edits or PRs)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "description": "Registered Repository slug or 'owner/repo'."},
            "request": {"type": "string", "description": "Full problem statement, goal, or issue context."},
            "mode": {"type": "string", "enum": list(WORKSTREAM_MODES), "default": "feature"},
            "title": {"type": "string", "description": "Short Workstream title."},
            "issue_number": {"type": "integer", "description": "Optional GitHub issue number."},
            "skip_define": {"type": "boolean", "default": False, "description": "Skip the Define Phase."},
            "escaped_from": {"type": "string", "description": "Prior verified Card id when recording an Escaped Regression."},
            "unit": {**UNIT_SCHEMA, "description": "Optional Unit slug for a direct Build Card (mode='quick' or "
                     "skip_define=true only); stamped as `- Unit:` and recorded in trail.db."},
        },
        "required": ["repo", "request"],
    },
    handler=_tool_start,
)


def _tool_spawn_design(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return spawn_design_card(
        str(args["repo"]),
        str(args["workstream"]),
        title=args.get("title"),
        brief=args.get("brief"),
        provider=args.get("provider"),
        parents=args.get("parents"),
        session_id=kwargs.get("session_id"),
        idempotency_key=args.get("idempotency_key"),
        **present(args, "allow_closed_workstream"),
    )


SPAWN_DESIGN_TOOL = ToolSpec(
    name="factonio_spawn_design",
    description=(
        "Spawn an optional Design Card for UI/UX work in an existing Factonio Workstream. "
        "Uses pure-Hermes prototyping by default, or interactive Claude Design (/design) when design_provider is explicitly claude-design, "
        "writing DESIGN.md, static HTML previews, and screenshots to the run's design/ directory without exposing holdout/."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "description": "Registered Repository slug or 'owner/repo'."},
            "workstream": {"type": "string", "description": "Workstream slug."},
            "title": {"type": "string", "description": "Short design task title."},
            "brief": {"type": "string", "description": "Outcome the owner wants, surfaces in scope and explicit owner constraints or measurements; not design methods or implementation techniques."},
            "provider": {
                "type": "string",
                "enum": list(DESIGN_PROVIDERS),
                "description": "Optional per-card override for design_provider.",
            },
            "parents": {"type": "array", "items": {"type": "string"}, "description": "Parent Card ids (e.g. the Define Card)."},
            "idempotency_key": {"type": "string", "description": "Optional retry-safe key."},
            "allow_closed_workstream": ALLOW_CLOSED_SCHEMA,
        },
        "required": ["repo", "workstream"],
    },
    handler=_tool_spawn_design,
)


def tool_spawn_verify(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    # Target fields pass through raw so spawn_verification_pair fails closed on bad input.
    return spawn_verification_pair(
        str(args["repo"]),
        str(args["workstream"]),
        args.get("change_id"),
        branch=args.get("branch"),
        base_branch=args.get("base_branch"),
        impl_card_id=args.get("impl_card_id"),
        head_sha=args.get("head_sha"),
        run_hint=args.get("run_hint"),
        rigor=args.get("rigor") or None,
        panel_models=args.get("panel_models") or None,
        session_id=kwargs.get("session_id"),
        fast_path=args.get("fast_path"),
        gate_verify_on_ci=args.get("gate_verify_on_ci"),
        mechanical_only=strict_bool(args.get("mechanical_only", False), "mechanical_only"),
        has_ui=args.get("has_ui"),
        **passthrough(args, "unit"),
    )


_HOOK_EVIDENCE_ITEMS: dict[str, Any] = {"type": "object", "properties": {"name": {"type": "string"}}}
# Passed through raw: `spawn_verification_pair` refuses unknown keys and escalates malformed values (fail closed).
_FAST_PATH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Optional earned fast-path evidence for formal_verification.evaluate_verification_fast_path (omit for full "
        "verification). The harness fields come from factonio_bootstrap_verify(action='run-mechanical-checks'). At "
        "rigor=standard, a fast_path Code Check mode with Exploratory Checks skipped (zero hidden scenarios: holdout_scenarios "
        "is []), no escalation and a clean passing mechanical_checks_result spawns only the Code Check Card "
        "(blackbox_mode: mechanical_only)."
    ),
    "properties": {
        "enabled": {"type": "boolean", "description": "Opt in to the fast path (anything but true escalates)."},
        "changed_files": {"type": "array", "items": {"type": "string"}, "description": "Repository-relative changed files."},
        "pure_core_globs": {"type": "array", "items": {"type": "string"},
                            "description": "Globs of pure-core files eligible for the fast path."},
        "required_hooks": {"type": "array", "items": {**_HOOK_EVIDENCE_ITEMS, "properties": {
            "name": {"type": "string"}, "kind": {"type": "string", "enum": list(HOOK_KINDS)},
            "optional": {"type": "boolean"}}}, "description": "Declared hooks ({name, kind, optional})."},
        "hook_results": {"type": "array", "items": {**_HOOK_EVIDENCE_ITEMS, "properties": {
            "name": {"type": "string"}, "ok": {"type": "boolean"}}}, "description": "Hook results ({name, ok})."},
        "mechanical_checks_result": {"type": "object", "description": "run-mechanical-checks mechanical_checks_result receipt (ran, ok, ...)."},
        "holdout_scenarios": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "executable": {"type": "boolean"}}},
            "description": "Opaque read-only prose inventory from run-mechanical-checks ({name, executable: false}); any "
                           "entry, or omitting it (unclassified), requires Behavior Check."},
        "has_ui": {"type": "boolean", "description": "True when the change touches UI (forces full verification)."},
        "formal_specs_in_sync": {"type": "boolean", "description": "Every formal_spec hook is in sync."},
    },
}


SPAWN_VERIFY_TOOL = ToolSpec(
    name="factonio_spawn_verify",
    description=(
        "Spawn Factonio's two isolated parallel Verify Cards for a Unit: Code Check (Specification + git diff, "
        "no Holdouts) and Behavior Check (built artifact + Holdouts, no diff), both using the Verify model. "
        "Target either change_id OR (publish_policy: ask) an unpublished local branch via branch + full head_sha "
        "(+ optional base_branch); passing both, neither, or a branch without a full SHA fails closed. "
        "rigor='high' (or the Repository's default_rigor) instead fans out one Code Check + Behavior Check pair per "
        "member of a multi-vendor Verification Panel under a shared panel_id, failing closed unless it spans >= 2 vendor "
        "families; aggregate the lanes with factonio_evaluate_panel. Optional fast_path evidence (from "
        "factonio_bootstrap_verify action=run-mechanical-checks) can earn a fast_path Code Check and, at rigor=standard with a "
        "clean passing Mechanical Checks receipt and zero Holdouts, replace the Behavior Check Card with the Mechanical Checks "
        "(blackbox_mode: mechanical_only). The zero-LLM Mechanical Verification always runs (or reuses a "
        "passing head_sha-pinned mechanical_verify receipt) first: on fail or pending it spawns zero Cards "
        "(blocked_by: mechanical_verification); on pass it derives the earned fast path from the receipt and stamps it "
        "on every Card. mechanical_only=true runs the Mechanical Verification without spawning Cards."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "description": "Registered Repository slug or 'owner/repo'."},
            "workstream": {"type": "string", "description": "Workstream slug."},
            "change_id": {
                "type": "integer",
                "description": "Change number: GitHub PR / GitLab MR (mutually exclusive with branch).",
            },
            "branch": {
                "type": "string",
                "description": "Unpublished local branch to verify (local target; requires a full head_sha).",
            },
            "base_branch": {
                "type": "string",
                "description": "Local target only: base branch to diff against (default: the Repository default branch).",
            },
            "impl_card_id": {"type": "string", "description": "Optional parent Build Card id."},
            "head_sha": {
                "type": "string",
                "description": "Expected HEAD commit SHA (PR head, or the required full 40/64-hex local branch SHA).",
            },
            "run_hint": {"type": "string", "description": "Optional build/run/preview command hint for Behavior Check."},
            "rigor": {
                "type": "string",
                "enum": ["standard", "high"],
                "description": "Verify Rigor (default: Repository default_rigor, then global, then 'standard').",
            },
            "panel_models": {
                "type": "array",
                "items": MODEL_ENTRY_SCHEMA,
                "description": "rigor=high: explicit Verification Panel members overriding the configured verify_panel.",
            },
            "fast_path": _FAST_PATH_SCHEMA,
            "mechanical_only": {
                "type": "boolean",
                "default": False,
                "description": "Run (or reuse) only the Mechanical Verification and log its receipt; spawn no Cards.",
            },
            "gate_verify_on_ci": {
                "type": "string",
                "enum": list(GATE_VERIFY_ON_CI_POLICIES),
                "description": "Override the Repository's CI pre-gate policy for this run. " + GATE_VERIFY_ON_CI_HELP,
            },
            "has_ui": {
                "type": "boolean",
                "description": "Whether the change touches UI (true forces full verification; unknown escalates).",
            },
            "unit": UNIT_SCHEMA,
        },
        "required": ["repo", "workstream"],
    },
    handler=tool_spawn_verify,
)


def _tool_evaluate_panel(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    if "pr_number" in args:
        raise ValueError("pr_number is no longer accepted: pass change_id.")
    change_id = strict_int(args.get("change_id"), "change_id")
    return evaluate_verification_panel(
        panel_id=args.get("panel_id") or None,
        workstream=args.get("workstream") or None,
        pr_number=change_id,
        branch=args.get("branch"),
        record_trail=bool(args.get("record", True)),
    )


EVALUATE_PANEL_TOOL = ToolSpec(
    name="factonio_evaluate_panel",
    description=(
        "Aggregate a rigor='high' Verification Panel's lanes (read-only from Kanban) into a fail-closed "
        "consensus: any reject -> reject, any inconclusive -> inconclusive, unfinished lanes -> pending, pass "
        "only when every lane passed across >= 2 vendor families. Returns merge_allowed, per-Verdict lanes, "
        "disagreement_summary and aggregated findings, and records terminal consensus in the Decision Trail (trail.db)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "panel_id": {"type": "string", "description": "Panel id (vp_...) from factonio_spawn_verify."},
            "workstream": {"type": "string", "description": "Workstream (latest Verification Panel when panel_id is omitted)."},
            "change_id": {"type": "integer", "description": "Change number (latest Verification Panel when panel_id is omitted)."},
            "branch": {
                "type": "string",
                "description": "Local branch target filter (latest local-branch Verification Panel when panel_id is omitted).",
            },
            "record": {
                "type": "boolean",
                "default": True,
                "description": "Record a terminal consensus as verify_panel_consensus in trail.db.",
            },
        },
    },
    handler=_tool_evaluate_panel,
)


def _tool_spawn_arena(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return spawn_arena(
        str(args["repo"]),
        args.get("workstream") or None,
        str(args["request"]),
        target=str(args.get("target") or "define"),
        title=args.get("title"),
        candidate_models=args.get("candidate_models") or None,
        judge_model=args.get("judge_model") or None,
        auto_judge=bool(args.get("auto_judge", True)),
        strict_cross_vendor=bool(args.get("strict_cross_vendor", False)),
        parents=args.get("parents") or None,
        session_id=kwargs.get("session_id"),
    )


SPAWN_ARENA_TOOL = ToolSpec(
    name="factonio_spawn_arena",
    description=(
        "Opt-in Arena for a contested Specification or Design: fan out one isolated Define (target='define') or "
        "Design (target='design') candidate Card per model across >= 2 vendor families (fails closed, no "
        "Cards, otherwise), each writing only to runs/<workstream>/arena/<arena_id>/candidates/<slot>/, plus a "
        "dependent cross-vendor judge Card that hand-grafts the canonical spec.md or design/ and logs "
        "arena_synthesis. Track it with factonio_evaluate_arena."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "description": "Registered Repository slug or 'owner/repo'."},
            "workstream": {"type": "string", "description": "Workstream (omit to derive a new one)."},
            "request": {"type": "string", "description": "Problem statement or design brief every candidate gets."},
            "target": {"type": "string", "enum": list(ARENA_TARGETS), "default": "define"},
            "title": {"type": "string", "description": "Short arena title."},
            "candidate_models": {
                "type": "array",
                "items": MODEL_ENTRY_SCHEMA,
                "description": "Candidate models (default: the configured verify_panel).",
            },
            "judge_model": {
                **MODEL_ENTRY_SCHEMA,
                "description": "Judge model (default: the target/verify phase model, preferring a vendor no candidate uses).",
            },
            "auto_judge": {"type": "boolean", "default": True, "description": "Spawn the dependent judge Card now."},
            "strict_cross_vendor": {
                "type": "boolean",
                "default": False,
                "description": "Fail closed unless the judge's vendor family differs from every candidate's.",
            },
            "parents": {"type": "array", "items": {"type": "string"}, "description": "Parent Card ids for the candidates."},
        },
        "required": ["repo", "request"],
    },
    handler=_tool_spawn_arena,
)


def _tool_evaluate_arena(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return evaluate_arena(
        arena_id=args.get("arena_id") or None,
        workstream=args.get("workstream") or None,
        spawn_judge=bool(args.get("spawn_judge", False)),
        judge_model=args.get("judge_model") or None,
        strict_cross_vendor=bool(args.get("strict_cross_vendor", False)),
        session_id=kwargs.get("session_id"),
    )


EVALUATE_ARENA_TOOL = ToolSpec(
    name="factonio_evaluate_arena",
    description=(
        "Read-only arena progress from kanban.db and the candidate directories: per-candidate Card status "
        "and artifact size, judge status, status, ready_for_synthesis, synthesized and "
        "canonical_artifact_exists. spawn_judge=true creates the dependent judge Card when none exists."
    ),
    parameters={
        "type": "object",
        "properties": {
            "arena_id": {"type": "string", "description": "Arena id (ar_...) from factonio_spawn_arena."},
            "workstream": {"type": "string", "description": "Workstream (latest arena when arena_id is omitted)."},
            "spawn_judge": {"type": "boolean", "default": False, "description": "Create the judge Card if missing."},
            "judge_model": {**MODEL_ENTRY_SCHEMA, "description": "spawn_judge: judge model override."},
            "strict_cross_vendor": {
                "type": "boolean",
                "default": False,
                "description": "spawn_judge: fail closed unless the judge is from a vendor family no candidate uses.",
            },
        },
    },
    handler=_tool_evaluate_arena,
)


def tool_status(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    res = workstream_status(
        workstream=args.get("workstream"),
        # An explicit workstream inspects that workstream from any chat; the session scope applies otherwise.
        session_id=None if args.get("all") or args.get("workstream") else kwargs.get("session_id"),
    )
    res["repos"] = list(list_repos().keys())
    res["models"] = resolve_all_phase_models(repo_slug=args.get("repo"))
    res["design"] = resolve_design_provider(repo_slug=args.get("repo"))
    res["cross_model_warning"] = check_cross_model_warning(repo_slug=args.get("repo"))
    return res


STATUS_TOOL = ToolSpec(
    name="factonio_status",
    description=(
        "Inspect active Factonio Workstream Cards, Phase progress, registered Repositories, "
        "and resolved per-Phase provider/model assignments."
    ),
    parameters={
        "type": "object",
        "properties": {
            "workstream": {"type": "string", "description": "Optional workstream filter."},
            "repo": {"type": "string", "description": "Optional Repository slug to inspect per-Repository model overrides."},
            "all": {"type": "boolean", "default": False, "description": "Include Cards from all sessions."},
        },
    },
    handler=tool_status,
)


def tool_mark_done(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    if in_worker_context(kwargs.get("plugin_ctx")):
        raise PermissionError("factonio_mark_done is owner-only and refused in the factonio worker profile and Kanban "
                              "worker runs; the owner runs `hermes factonio done`.")
    return mark_workstream_done(args.get("workstream"), why=args.get("why"), actor="agent")


MARK_DONE_TOOL = ToolSpec(
    name="factonio_mark_done",
    description=(
        "Mark a Workstream Done by hand (one close_workstream Decision Trail row) when no further Unit is planned. "
        "Refused while any Card is live or a started Unit's Change is neither merged nor closed; a repeat is "
        "already_done. Owner and orchestrator sessions only."
    ),
    parameters={
        "type": "object",
        "properties": {
            "workstream": {"type": "string", "description": "Workstream slug."},
            "why": {"type": "string", "description": "Optional rationale (at most 500 characters)."},
        },
        "required": ["workstream"],
    },
    handler=tool_mark_done,
)
