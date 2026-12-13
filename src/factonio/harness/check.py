"""`harness check`: validate the playbook and manifest, optionally running Doctor, hooks and read-only probes."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from ..foundation.ports import EnvRunnerError, EnvSession, ReportConfig
from .approval import HarnessApprovalError, require_harness_approved, resolve_approval_key
from .journey_acceptance import accept_journey_loosening
from .read_only_probes import read_only_commands, run_read_only_probes
from .reports import evaluate_evidence_file, report_config
from .loosening import (
    accepted_head,
    audit_formal_invariants,
    detect_harness_gate_loosening,
    frozen_contract_gate,
    merge_gate,
    pre_execution_frozen_contract,
)
from .runtime import (
    ProgressCallback,
    audit_base,
    cache_root_path,
    cache_root_scope,
    discover_harness,
    effective_pack_dep_trees,
    effective_stack_metadata,
    execution_approval_kwargs,
    facade,
    find_dead_globs,
    get_root_hermes_home_path,
    head_commit,
    invariant_files,
    is_git_repo_path,
    is_real_file_under,
    is_v3_plus_manifest,
    resolve_repo,
    run_harness_hooks,
    run_setup_steps,
    runner_session_scope,
    SETUP_MUTATION_ERROR as SETUP_MUTATION_ERROR,
    setup_mutation,
    setup_state_snapshot,
    snapshot_cache_env,
    verify_md_hook_errors,
)
from .schema import (
    DEFAULT_SETUP_TIMEOUT,
    EXTRA_SECTIONS,
    FORMAL_STATUS_RANK,
    HARNESS_DIR_NAME,
    HARNESS_JSON_NAME,
    VERIFY_MD_NAME,
    fmt_cmd,
    formal_spec_hooks,
    normalize_setup_receipt,
    normalize_setup_steps,
    str_feature_map,
    validate_hooks,
    validate_manifest,
    watched_file_warnings,
)


def check_sections(info: dict[str, Any], errors: list[str], warnings: list[str]) -> None:
    if not info["present"]:
        errors.append(f"Missing {HARNESS_DIR_NAME}/{VERIFY_MD_NAME}; run `hermes factonio harness init <repo>`.")
        return
    for section in info["missing_sections"]:
        errors.append(f"verify.md is missing required `## {section}` section")
    for section in EXTRA_SECTIONS:
        if section not in info["sections"]:
            warnings.append(f"verify.md has no `## {section}` section")


def check_run_doctor(root: Path, info: dict[str, Any], errors: list[str], warnings: list[str],
                     approval: Optional[dict[str, Any]] = None, session: Optional[EnvSession] = None
                     ) -> dict[str, Any]:
    cmds = info["phases"].get("doctor") or []
    doctor = facade()._run_doctor(root, cmds, approval=approval, runner_session=session)
    if not cmds:
        warnings.append("Doctor section declares no commands")
    for r in doctor["results"]:
        if not r["ok"]:
            errors.append(f"Doctor command failed: `{fmt_cmd(r['command'])}` (exit {r['exit_code']})")
    return doctor


def check_run_hooks(root: Path, info: dict[str, Any], md_hook_errors: list[str], errors: list[str],
                     warnings: list[str], base_ref: Optional[str] = None,
                     progress_cb: Optional[ProgressCallback] = None,
                     parallel_hooks: bool = False,
                     approval: Optional[dict[str, Any]] = None, session: Optional[EnvSession] = None,
                     cache_root: Optional[str] = None) -> Optional[dict[str, Any]]:
    hooks_res = None
    try:
        hooks_res = run_harness_hooks(root, hooks=info["hooks"], base_ref=base_ref, progress_cb=progress_cb,
                                      parallel_hooks=parallel_hooks, approval=approval,
                                      runner_session=session, cache_root=cache_root, **snapshot_cache_env(info["manifest"]))
        warnings.extend(hooks_res["warnings"])
        for name in hooks_res["failed_required"]:
            errors.append(f"Required hook {name!r} failed")
    except ValueError as exc:
        if not md_hook_errors:
            errors.append(str(exc))
    return hooks_res


def check_manifest(root: Path, info: dict[str, Any], errors: list[str],
                    warnings: list[str]) -> tuple[list[str], dict[str, Any]]:
    """Manifest schema errors and the `find_dead_globs` verdict on the discovered harness's feature_map globs."""
    manifest_errors: list[str] = []
    globs = find_dead_globs(root, None)
    if info["manifest_error"]:
        # Blocking: a corrupt harness.json must never fall back to running verify.md's commands.
        manifest_errors = [info["manifest_error"]]
        errors.append(info["manifest_error"])
    elif info["manifest"] is not None:
        manifest_errors = validate_manifest(info["manifest"])
        manifest_errors += [] if manifest_errors else journey_probe_errors(root, info["hooks"])
        errors.extend(manifest_errors)
        globs = find_dead_globs(root, info["manifest"])
        warnings.extend(globs["warnings"])
        for d in globs["dead"]:
            errors.append(f"feature_map `{d['feature']}` glob `{d['glob']}` matches no files")
    elif info["present"]:
        warnings.append(f"No {HARNESS_DIR_NAME}/{HARNESS_JSON_NAME}; using hand-authored verify.md only")
    return manifest_errors, globs


def journey_probe_errors(root: Path, hooks: Any) -> list[str]:
    """One error per journey contract of ``hooks`` whose ``probe`` is not an existing regular file reached through
    real directories (no symlink anywhere) in the checkout ``root``; ``[]`` when ``hooks`` do not validate (their
    schema errors are reported elsewhere)."""
    try:
        valid = validate_hooks(hooks)
    except ValueError:
        return []
    return [f"hook {hook['name']!r} journey {journey['id']!r} probe {journey['probe']!r} is not a regular, "
            "non-symlink file in the checkout"
            for hook in valid for journey in (hook.get("report") or {}).get("journeys", [])
            if not is_real_file_under(root, journey["probe"])]


def check_run_read_only_probes(root: Path, info: dict[str, Any], errors: list[str],
                               approval: Optional[dict[str, Any]] = None, session: Optional[EnvSession] = None,
                               cache_root: Optional[str] = None) -> dict[str, Any]:
    probes = run_read_only_probes(root, feature_map=str_feature_map(info["manifest"]), approval=approval,
                                  runner_session=session, cache_root=cache_root, **snapshot_cache_env(info["manifest"]))
    errors.extend(probes["errors"])
    return probes


def check_approval(root: Path, info: dict[str, Any], runs: tuple[bool, bool, bool],
                   approval_key: str, steps: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """One owner-approval verdict covering every Doctor command, hook and read-only probe command ``runs`` would
    execute, plus the schema-v3 ``setup_steps`` (``steps``) and the ``cache_env`` / ``runtime`` they run under."""
    run_doctor, run_hooks, run_read_only_probes = runs
    try:
        return require_harness_approved(
            root, approval_key=approval_key, snapshot=(info["manifest"], info.get("verify_md_text")),
            doctor_commands=(info["phases"].get("doctor") or []) if run_doctor else None,
            hooks=info["hooks"] if run_hooks else None,
            read_only_probe_commands=read_only_commands(str_feature_map(info["manifest"])) if run_read_only_probes else None,
            **execution_approval_kwargs(info["manifest"], steps or []),
        )
    except HarnessApprovalError as exc:
        return {"approved": False, "approval_key": approval_key, "error": str(exc)}


def check_setup_plan(info: dict[str, Any], run_setup: bool) -> list[dict[str, Any]]:
    """The schema-v3 ``setup_steps`` `check_harness` runs before Doctor, hooks and read-only probes (``[]`` without
    ``run_setup``, e.g. when Mechanical Verification already ran them; a v2 ``setup_command`` runs only there)."""
    manifest = info["manifest"]
    return normalize_setup_steps(manifest) if run_setup and is_v3_plus_manifest(manifest) else []


SETUP_SNAPSHOT_ERROR = (f"could not snapshot the checkout (git metadata, tracked files or {HARNESS_DIR_NAME}/) "
                        "before setup, so setup did not run")
# (is_git, the pre-session `setup_state_snapshot` or None when unreadable)
SessionBaseline = tuple[bool, Optional[tuple[Any, ...]]]


def session_baseline(root: Path, steps: list[dict[str, Any]]) -> Optional[SessionBaseline]:
    """The host-side `setup_state_snapshot` setup is compared against, taken BEFORE the runtime session opens (so a
    devcontainer lifecycle command cannot rewrite tracked files into it), when setup runs; else ``None``."""
    if not steps:
        return None
    is_git = is_git_repo_path(root)
    return is_git, setup_state_snapshot(root, is_git)


def check_run_setup(root: Path, info: dict[str, Any], steps: list[dict[str, Any]], errors: list[str],
                    session: Optional[EnvSession] = None, baseline: Optional[SessionBaseline] = None,
                    approval: Optional[dict[str, Any]] = None, cache_root: Optional[str] = None
                    ) -> Optional[dict[str, Any]]:
    """Run ``steps`` (approved, before anything else, in ``session``) under the manifest's ``setup_timeout`` and
    effective ``cache_env``; a failure, or a setup that changed the host-side `setup_state_snapshot` ``baseline``
    taken before the session opened (pre-existing edits it left alone are fine), is an error and nothing else runs.
    An unreadable (or missing) snapshot runs nothing."""
    if not steps:
        return None
    manifest = info["manifest"]
    is_git, before = baseline or (False, None)
    if before is None:
        res: dict[str, Any] = {"ran": True, "ok": False, "status": "fail", "exit_code": None, "timed_out": False,
                               "label": "setup_steps", "error": SETUP_SNAPSHOT_ERROR}
    else:
        res = run_setup_steps(root, steps, manifest.get("setup_timeout", DEFAULT_SETUP_TIMEOUT),
                              runner_session=session, approval=approval, cache_root=cache_root,
                              **snapshot_cache_env(manifest))
    mutation = setup_mutation(root, is_git, before) if res["ok"] and before is not None else None
    if mutation is not None:
        res = {**res, "ok": False, "status": "fail", "label": "setup_steps", "error": mutation}
    if not res["ok"]:
        why = res["error"] or ("timed out" if res["timed_out"] else f"exited with code {res['exit_code']}")
        errors.append(f"Setup failed ({res['label']}: {why}); Doctor, hooks and read-only probes were skipped")
    return res


RUNTIME_SESSION_ERROR = "Harness runtime session failed ({}); Doctor, hooks and read-only probes did not complete"


def check_execute(root: Path, info: dict[str, Any], runs: tuple[bool, bool, bool], steps: list[dict[str, Any]],
                  opts: dict[str, Any], errors: list[str], warnings: list[str],
                  runner_session: Optional[EnvSession] = None) -> dict[str, Any]:
    """``{setup, doctor, hooks, probes}`` of the approved setup, Doctor, hooks and read-only probes, all in ONE
    session of the manifest's runtime (``runner_session``, else one opened here and closed before returning) with
    ONE ``cache_env`` root (the caller's ``opts["cache_root"]``, else a `cache_root_scope` of its own whose fallback
    warning is reported once). A runner that cannot start or fails mid-run is a fail-closed error; nothing opens
    when nothing runs."""
    out: dict[str, Any] = dict.fromkeys(("setup", "doctor", "hooks", "probes"))
    if not any(runs):
        return out
    run_doctor, run_hooks, run_probes = runs
    baseline = session_baseline(root, steps)
    effective = effective_stack_metadata(info["manifest"])
    try:  # a non-host startup that tampered with the checkout raises before anything runs (`open_runner_session`)
        with cache_root_scope(root, effective["cache_env"], None, opts["approval"], opts["cache_root"],
                              slotted=effective["slotted_cache_env"]) as (
                cache_root, cache_warnings), \
                runner_session_scope(root, info["manifest"], runner_session, preflighted=True) as session:
            warnings.extend(cache_warnings)
            out["setup"] = check_run_setup(root, info, steps, errors, session, baseline, opts["approval"], cache_root)
            if out["setup"] is not None and not out["setup"]["ok"]:
                return out
            if run_doctor:
                out["doctor"] = check_run_doctor(root, info, errors, warnings, opts["approval"], session)
            if run_hooks:
                out["hooks"] = check_run_hooks(root, info, opts["md_hook_errors"], errors, warnings, opts["base_ref"],
                                               opts["progress_cb"], opts["parallel_hooks"], opts["approval"], session,
                                               cache_root)
            if run_probes:
                out["probes"] = check_run_read_only_probes(root, info, errors, opts["approval"], session, cache_root)
    except EnvRunnerError as exc:
        errors.append(RUNTIME_SESSION_ERROR.format(exc))
    return out


def execution_blocker(manifest_errors: list[str], gate: dict[str, Any]) -> Optional[str]:
    """Why no repository command may run (checked before owner approval), or None: a malformed or corrupt
    harness.json, or a gate loosened vs the base (a loosened gate executes zero commands)."""
    if manifest_errors:
        return "harness.json is malformed"
    return "the harness gate is loosened vs the base" if gate["loosened"] else None


def check_harness(
    repo_spec: str, *, run_doctor: bool = False, run_hooks: bool = False, base_ref: Optional[str] = None,
    run_read_only_probes: bool = False, progress_cb: Optional[ProgressCallback] = None, parallel_hooks: bool = False,
    approval_key: Optional[str] = None, run_setup: bool = True, runner_session: Optional[EnvSession] = None,
    cache_root: Optional[str] = None, accepted_journey_loosening: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Validate presence, required sections, manifest schema (v2 / v3), live globs, `formal_spec` staleness and
    gate loosening vs ``base_ref`` (default ``HEAD``; journey loosening the owner accepted exactly, per
    `accepted_gate` of ``accepted_journey_loosening``, does not block); optionally run Doctor/hooks (concurrently with
    ``parallel_hooks``) and the read-only probes, preceded (``run_setup``) by the schema-v3 ``setup_steps``. Edits to
    ``watched_files`` vs the base are reported as non-blocking ``watched_file_changes`` + a warning.
    ``progress_cb`` receives `run_harness_hooks`'s best-effort
    per-hook progress events. Execution needs the owner's approval of the live command digest for
    ``approval_key`` (default: ``repo_spec``'s key); without it nothing runs and the check fails. Validation, gate
    loosening, formal specs, approval and every Git probe stay on the host; setup, Doctor, hooks and read-only
    probes run in ONE session of the manifest's runtime (the caller's ``runner_session``, else one opened only once
    all of those passed, `check_execute`), sharing ONE ``cache_env`` root (the caller's ``cache_root``, else one
    opened by `check_execute`)."""
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    gate = accepted_gate(root, detect_harness_gate_loosening(root, base_ref), accepted_journey_loosening)
    info = discover_harness(root)
    errors: list[str] = []
    warnings: list[str] = []
    check_sections(info, errors, warnings)
    manifest_errors, globs = check_manifest(root, info, errors, warnings)
    md_hook_errors = verify_md_hook_errors(info)
    errors.extend(md_hook_errors)
    harness_base = formal_base(root, info)
    formal = check_formal_invariants(root, info, harness_base)
    errors.extend(formal["errors"])
    warnings.extend(formal["warnings"])

    schema_invalid = bool(manifest_errors)
    skipped = execution_blocker(manifest_errors, gate)
    if skipped and (run_doctor or run_hooks or run_read_only_probes):
        warnings.append(f"Skipped Doctor commands, hooks and read-only probes: {skipped}")
        run_doctor = run_hooks = run_read_only_probes = False
    # Unresolved sync_commits and malformed verify.md hooks are harness gaps too, but they must not mask a real
    # hook failure.
    manifest_errors = manifest_errors + md_hook_errors + formal["manifest_errors"]
    approval = None
    steps: list[dict[str, Any]] = []
    if run_doctor or run_hooks or run_read_only_probes:
        steps = check_setup_plan(info, run_setup)
        approval = check_approval(root, info, (run_doctor, run_hooks, run_read_only_probes),
                                  approval_key or resolve_approval_key(repo_spec), steps)
        if not approval["approved"]:
            errors.append(approval["error"])
            run_doctor = run_hooks = run_read_only_probes = False
            steps = []
    executes = run_doctor or run_hooks or run_read_only_probes
    pre_sha, pre_frozen = pre_execution_frozen_contract(root, gate, info["hooks"]) if executes else (None, {})
    ran = check_execute(root, info, (run_doctor, run_hooks, run_read_only_probes), steps,
                        {"approval": approval, "md_hook_errors": md_hook_errors, "base_ref": base_ref,
                         "progress_cb": progress_cb, "parallel_hooks": parallel_hooks, "cache_root": cache_root},
                        errors, warnings, runner_session)
    if executes:
        formal = recheck_formal_invariants(root, info, harness_base, formal, errors, warnings)
        gate = accepted_gate(root, recheck_gate(root, base_ref, gate, pre_sha, pre_frozen), accepted_journey_loosening)
    if gate["loosened"]:
        errors.extend(gate["findings"])
    watched = watched_file_warnings(gate, warnings)

    valid = bool(info["present"]) and not errors
    return {
        "ok": valid,
        "valid": valid,
        "repo": target["repo"],
        "repo_path": str(root),
        "present": info["present"],
        "mode": info["mode"],
        "verify_md": info["verify_md"],
        "harness_json": info["harness_json"],
        "schema_version": (info["manifest"] or {}).get("schema_version"),
        "sections": info["sections"],
        "missing_sections": info["missing_sections"],
        "dead_globs": globs["dead"],
        "scan_truncated": globs["scan_truncated"],
        "unverified_globs": globs["unverified"],
        "manifest_errors": manifest_errors,
        "hooks": info["hooks"],
        "errors": errors,
        "warnings": warnings,
        "doctor": ran["doctor"],
        "hook_results": ran["hooks"],
        "read_only_probes_results": ran["probes"],
        "gate_loosening": gate,
        "watched_file_changes": watched,
        "setup": normalize_setup_receipt(ran["setup"]),
        "formal_invariants": formal,
        "visual_baseline_changes": list(gate.get("visual_baseline_changes") or []),
        "storage": check_storage(root, info["manifest"], approval_key or resolve_approval_key(repo_spec),
                                 schema_invalid),
    }


def list_journeys(repo_spec: str, evidence: Optional[str] = None) -> dict[str, Any]:
    """`harness journeys`: every journey contract the Harness declares (``[{hook, ...canonical contract}]`` sorted
    by id), read-only: it runs no command and needs no owner approval. ``ok`` is ``False`` with the ``errors`` and
    no journeys when the Harness is missing or invalid (`check_sections`, `check_manifest`, verify.md hooks).
    With ``evidence`` the result is `_evidence_evaluation` instead."""
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    info = discover_harness(root)
    errors: list[str] = []
    check_sections(info, errors, [])
    check_manifest(root, info, errors, [])
    errors += verify_md_hook_errors(info)
    configs: list[tuple[str, ReportConfig]] = []
    if not errors:
        configs = [(hook["name"], config) for hook in validate_hooks(info["hooks"])
                   for config in (report_config(hook),) if config is not None and config.journeys]
    journeys = sorted(({"hook": name, **journey.to_dict()} for name, config in configs for journey in config.journeys),
                      key=lambda j: j["id"])
    result = {"ok": not errors, "repo": target["repo"], "repo_path": str(root), "journeys": journeys,
              "errors": errors}
    return result if evidence is None or errors else {**result, **_evidence_evaluation(root, configs, evidence)}


def _evidence_evaluation(root: Path, configs: list[tuple[str, ReportConfig]], evidence: str) -> dict[str, Any]:
    """`harness journeys --evidence`: `reports.evaluate_evidence_file` on the host UTC day and the checkout ``HEAD``,
    running nothing; an error when no journey is contracted. ``errors`` lists every violation message."""
    if not configs:
        error = "no journey contract is declared in the Harness, so there is nothing to evaluate the evidence against"
        return {"ok": False, "evidence": evidence, "error": error, "errors": [error], "journeys": []}
    result = evaluate_evidence_file(configs, evidence, datetime.now(timezone.utc).date(), head_commit(root))
    return {**result, "evidence": evidence,
            "errors": [v["message"] for j in result["journeys"] for v in j["violations"]]}


def check_storage(root: Path, manifest: Any, approval_key: str, schema_invalid: bool) -> dict[str, Any]:
    """The advisory `storage.storage_diagnostics` of ``approval_key``'s ``{cache_dir}``, the manifest's effective
    ``cache_env`` (empty when invalid) and its effective Stack Pack metadata and default ``dep_cache`` trees (``None``
    when ``schema_invalid`` or invalid): never feeds ``ok``, ``errors`` or ``warnings``."""
    try:
        effective: Optional[dict[str, Any]] = effective_stack_metadata(manifest)
    except ValueError:
        effective = None
    cache_env = effective["cache_env"] if effective is not None else {}
    try:
        warm = None if schema_invalid or effective is None else {**effective,
                                                                 "pack_trees": effective_pack_dep_trees(manifest)}
    except ValueError:
        warm = None
    cache_dir = cache_root_path(get_root_hermes_home_path(), approval_key)
    return facade().storage_diagnostics(root, manifest, cache_dir, cache_env, warm)


POST_EXECUTION_FORMAL_ERROR = "formal_spec post-execution re-check failed: repository files became unreadable"
POST_EXECUTION_GATE_ERROR = (f"Gate loosening: could not re-check {HARNESS_DIR_NAME}/ against the base after Doctor, "
                             "hooks or read-only probes ran (git metadata or harness files became unreadable)")


def accepted_gate(root: Path, gate: dict[str, Any], accepted: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """`accept_journey_loosening` of ``gate`` bound to ``root``'s `accepted_head` (read only when there is an
    acceptance), so execution that moved ``HEAD`` off the accepted head or changed a pinned journey ``probe`` /
    ``fixtures`` file re-loosens the gate."""
    return accept_journey_loosening(gate, accepted, head_sha=accepted_head(root, gate) if accepted else None)


def recheck_gate(root: Path, base_ref: Optional[str], gate: dict[str, Any], pre_sha: Optional[str],
                 pre_frozen: dict[str, list[str]]) -> dict[str, Any]:
    """A Doctor command or hook may regenerate a frozen baseline while it runs: re-check after execution, both against
    the live harness and against the contract fixed before anything ran (execution may also unfreeze, remove or
    rewrite the hook, or move HEAD). Execution that broke git metadata or `.factonio/` permissions fails closed with a
    path-free finding instead of raising."""
    try:
        gate = merge_gate(gate, detect_harness_gate_loosening(root, base_ref))
        if pre_frozen and pre_sha:
            gate = merge_gate(gate, frozen_contract_gate(root, pre_sha, pre_frozen, base_ref))
    except (ValueError, OSError):
        findings = list(dict.fromkeys([*(gate.get("findings") or []), POST_EXECUTION_GATE_ERROR]))
        return {**gate, "checked": True, "loosened": True, "findings": findings}
    return gate


def formal_base(root: Path, info: dict[str, Any]) -> Optional[tuple[bool, Optional[str], Optional[str]]]:
    """``(is_git, harness_base, base_source)`` for auditing ``info``'s `formal_spec` hooks, None when it has none."""
    if not info["present"] or not formal_spec_hooks(info["hooks"]):
        return None
    is_git = is_git_repo_path(root)
    base_sha, base_source = audit_base(root, None, info["manifest"]) if is_git else (None, None)
    return is_git, base_sha, base_source


def check_formal_invariants(root: Path, info: dict[str, Any],
                             base: Optional[tuple[bool, Optional[str], Optional[str]]]) -> dict[str, Any]:
    """`audit_formal_invariants` for `check_harness`: dead covers, unresolved and stale `formal_spec` hooks of
    ``info`` against the harness ``base`` from `formal_base`."""
    if base is None:
        return audit_formal_invariants(root, [], files=[], harness_base=None, harness_base_source=None, is_git=False)
    is_git, base_sha, base_source = base
    return audit_formal_invariants(
        root, info["hooks"], files=invariant_files(root), harness_base=base_sha, harness_base_source=base_source,
        is_git=is_git,
    )


def merge_formal(pre: dict[str, Any], post: dict[str, Any]) -> dict[str, Any]:
    """Union of the pre- and post-execution `formal_spec` audits; each spec keeps its worst status."""
    if not post["checked"]:
        return pre
    merged = dict(post) if not pre["checked"] else dict(pre)
    for key in ("errors", "warnings", "manifest_errors"):
        merged[key] = list(dict.fromkeys([*pre[key], *post[key]]))
    for key in ("dead_cover_globs", "unresolved_sync_commits", "stale_formal_specs"):
        seen: dict[str, Any] = {}
        for item in [*pre[key], *post[key]]:
            seen.setdefault(json.dumps(item, sort_keys=True), item)
        merged[key] = list(seen.values())
    merged["stale_invariants"] = merged["stale_formal_specs"]
    worst: dict[str, dict[str, Any]] = {}
    for entry in [*pre["invariants"], *post["invariants"]]:
        cur = worst.get(entry["name"])
        if cur is None or FORMAL_STATUS_RANK.get(entry["status"], 0) > FORMAL_STATUS_RANK.get(cur["status"], 0):
            worst[entry["name"]] = entry
    merged["invariants"] = list(worst.values())
    merged["checked"] = True
    return merged


def recheck_formal_invariants(root: Path, info: dict[str, Any],
                               base: Optional[tuple[bool, Optional[str], Optional[str]]], formal: dict[str, Any],
                               errors: list[str], warnings: list[str]) -> dict[str, Any]:
    """Re-audit the pre-execution `formal_spec` contract after Doctor/hooks/read-only probes ran (they may edit covered files);
    execution that made repository files unreadable fails closed with a fixed, path-free error."""
    try:
        post = check_formal_invariants(root, info, base)
    except OSError:
        formal = {**formal, "errors": list(dict.fromkeys([*formal["errors"], POST_EXECUTION_FORMAL_ERROR]))}
        errors.extend(e for e in [POST_EXECUTION_FORMAL_ERROR] if e not in errors)
        return formal
    errors.extend(e for e in post["errors"] if e not in errors)
    warnings.extend(w for w in post["warnings"] if w not in warnings)
    return merge_formal(formal, post)
