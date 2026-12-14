"""`harness init --prove`, red-before-green, probe sensitivity, formal model check and trace replay proofs, plus the
non-clobbering `harness formal-starter` / `harness o11y-starter` / `harness flag-starter` / `harness arch-starter` /
`harness structure-starter` writers.

This module is the facade of `prove_parts/` (`proof_runs`, `bootstrap_steps`, `red_green`) and re-exports every public
name they define. The starter writers and everything reading a name callers patch on this module
(`STARTER_TEMPLATE_DIR`, `_write_new`, `_starter_blockers`, `validate_manifest`, `FORMAL_BACKEND_REGISTRY`, ...) stay
here.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import stat
from pathlib import Path
from typing import Any, Callable, Optional

from .profiles import (
    ARCHITECTURE_BASELINE, ARCHITECTURE_CHECK, ARCHITECTURE_TEST, STACK_STARTERS, classify_hook_references, plan_python_architecture, plan_starter,
    python_source_paths, scaffold_hooks_for_profile, static_storage_advisories,
    validate_starter_name as validate_starter_template_name,
)
from ..config.config import registered_repo_for_path
from ..foundation.ports import EnvRunnerError, FormalVerifyRequest
from ..foundation.registries import FORMAL_BACKEND_REGISTRY
from ..foundation.validators import effective_opt_ins
from .detect import DOCTOR_TOOL_CHECKS, detect_repo_profile
from .formal_starter import (
    DEFAULT_STARTER_BACKEND, DEFAULT_STARTER_NAME, STARTER_DIR, formal_starter_next_steps, formal_starter_run_command,
    formal_starter_template_names, render_formal_starter, validate_starter_name,
)
from .arch_starter import ARCH_STARTER_DIR, arch_starter_template_names, render_arch_starter
from .structure_starter import (
    DEFAULT_STRUCTURE_STACK, STRUCTURE_STARTER_DIR, render_structure_starter, structure_starter_template_names,
)
from .flags import (
    FLAG_STARTER_DIR, FLAG_STARTER_FILES, flag_starter_hook, flag_starter_next_steps, flag_starter_run_command,
    render_flag_starter,
)
from .o11y_starter import (
    STARTER_DIR as O11Y_STARTER_DIR, o11y_starter_next_steps, o11y_starter_run_command, o11y_starter_template_name,
    render_o11y_starter, suggested_o11y_hook,
)
from .gaps import opt_in_opportunities
from .storage import storage_commands, storage_repo_facts
from .loosening import committed_text
from .mechanical_verify import create_private_checkout, remove_private_checkout, symbolic_full_name
from .work_root import WORK_ROOT_WARNING
from .runtime import (
    CONTAINER_RUNNER, discover_harness, facade, git_common_dir, harness_paths, head_commit, list_repo_files,
    open_runner_session, resolve_repo, runtime_runner, session_command, walk_files,
)
from .schema import (
    DEFAULT_HOOK_TIMEOUT, HARNESS_DIR_NAME, HARNESS_JSON_NAME, normalize_setup_receipt, validate_command,
    validate_hooks, validate_manifest, validate_repo_file_path, validate_sensitivity_probes, validate_timeout,
)
from .prove_parts.proof_runs import (
    confined_text, formal_sources, load_trace_config, unproven, mutation_proof_error as mutation_proof_error,
    proof_extra_commands as proof_extra_commands, prove_evidence_survives as prove_evidence_survives,
    prove_probe_sensitivity as prove_probe_sensitivity, prove_sensitivity_pair as prove_sensitivity_pair,
    record_mutation_receipts as record_mutation_receipts, record_sensitivity_receipts as record_sensitivity_receipts,
    run_harness_proof as run_harness_proof, run_mutation_proofs as run_mutation_proofs,
    run_sensitivity_probes as run_sensitivity_probes, sensitivity_verdict as sensitivity_verdict,
)
from .prove_parts.bootstrap_steps import (
    apply_carried_fields, bootstrap_dry_run, bootstrap_manifest, bootstrap_probes, prior_hooks, prior_setup_fields,
    proof_failed_result, refused, require_real_harness_paths, write_harness_with_rollback, written_result,
    dry_run_proof_manifest as dry_run_proof_manifest, migrate_approval_reminder as migrate_approval_reminder,
    migrate_harness as migrate_harness, prior_sensitivity_probes as prior_sensitivity_probes,
    toolkit_for_stack as toolkit_for_stack, write_harness as write_harness,
)
from .prove_parts.red_green import (
    red_head_unapproved, red_runtime_loosened, red_setup_plan, red_setup_unapproved, resolve_red_base,
    run_base_in_clone, validate_test_files, overlay_test_files as overlay_test_files,
    red_failure_error as red_failure_error, run_red_setup as run_red_setup,
)


ARCHITECTURE_TEMPLATE = Path(__file__).resolve().parent / "templates" / "python_architecture_invariants.py"


STARTER_TEMPLATE_DIR = ARCHITECTURE_TEMPLATE.parent


MAX_STARTER_TEMPLATE_BYTES = 64 * 1024


def read_starter_template(name: str) -> str:
    """The UTF-8 text of the shipped starter template ``name``: a regular, non-symlink file of at most
    `MAX_STARTER_TEMPLATE_BYTES` under `STARTER_TEMPLATE_DIR`; ``ValueError`` otherwise."""
    path = STARTER_TEMPLATE_DIR / validate_starter_template_name(name)
    error = f"starter template {name} must be a regular, non-symlink file of at most {MAX_STARTER_TEMPLATE_BYTES} bytes"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise ValueError(error) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(error)
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_STARTER_TEMPLATE_BYTES + 1)
    if len(data) > MAX_STARTER_TEMPLATE_BYTES:
        raise ValueError(error)
    return data.decode("utf-8")


def starter_texts_for(stacks: list[str]) -> dict[str, str]:
    """Every `STACK_STARTERS` template of the matched ``stacks``, by name (`read_starter_template`)."""
    names = dict.fromkeys(name for stack in stacks for name in STACK_STARTERS.get(stack, ()))
    return {name: read_starter_template(name) for name in names}


def python_architecture_inputs(repo_path: Path) -> tuple[dict[str, str], str]:
    """``(sources, checker template)`` for `plan_python_architecture`: the template's own filesystem walk defines
    the scanned sources, so the baseline uses the same walk."""
    walked = python_source_paths(walk_files(repo_path)[0])
    sources = {rel: (repo_path / rel).read_text(encoding="utf-8", errors="replace") for rel in walked}
    return sources, facade()._ARCHITECTURE_TEMPLATE.read_text(encoding="utf-8")


def declared_starters(repo_path: Path, hooks: list[dict[str, Any]], *, missing_only: bool) -> dict[str, str]:
    """The planned Stack Pack starter files (and the Python architecture checker + baseline) the declared ``hooks``
    reference (`classify_hook_references`), only the absent ones when ``missing_only``. ``ValueError`` names every
    other referenced `.factonio/` path missing from ``repo_path``, before anything is written."""
    names, architecture, other = classify_hook_references(hooks, (ARCHITECTURE_CHECK, ARCHITECTURE_BASELINE))
    dangling = [ref for ref in other if not os.path.exists(repo_path / ref)]
    if dangling:
        raise ValueError(f"declared hooks reference .factonio/ files that do not exist and no Stack Pack starter "
                         f"provides (create them first, e.g. with their `harness *-starter` command): "
                         f"{', '.join(dangling)}")
    planned: dict[str, str] = {}
    texts = {name: read_starter_template(name) for name in names}
    for name in names:
        plan_starter(planned, texts, name)
    if architecture:
        plan_python_architecture(planned, *python_architecture_inputs(repo_path))
    if missing_only:
        return {rel: text for rel, text in planned.items() if not os.path.lexists(repo_path / rel)}
    return planned


def scaffold_hooks(repo_path: Path, profile: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Ratcheted hooks + planned `.factonio/` files for a fresh repository (`harness_profiles`). No repo command
    runs here: external native hooks are scaffolded ``optional`` for the repo owner to promote."""
    files = list_repo_files(repo_path)[0]
    sources: dict[str, str] = {}
    template: Optional[str] = None
    if "python" in profile["stack_profiles"] and ARCHITECTURE_TEST not in files:
        sources, template = python_architecture_inputs(repo_path)
    hooks, planned = scaffold_hooks_for_profile(profile, files=files, python_sources=sources, template_text=template,
                                                starter_texts=starter_texts_for(profile["stack_profiles"]))
    return validate_hooks(hooks), planned


TOOLCHAIN_PROBE_TIMEOUT = 20


def toolchain_prober(repo_path: Path) -> tuple[Callable[[list[str]], bool], list[str]]:
    """``(runs, failed)``: ``runs(argv)`` runs a read-only toolchain version check (``cargo --version``) once per
    argv and reports exit 0; ``failed`` collects every check that did not."""
    verdicts: dict[tuple[str, ...], bool] = {}
    failed: list[str] = []

    def runs(argv: list[str]) -> bool:
        key = tuple(argv)
        if key not in verdicts:
            verdicts[key] = bool(facade()._run_command(argv, repo_path, TOOLCHAIN_PROBE_TIMEOUT)["ok"])
            if not verdicts[key]:
                failed.append(" ".join(argv))
        return verdicts[key]

    return runs, failed


def runnable_doctor(phases: dict[str, Any], runs: Callable[[list[str]], bool]) -> dict[str, Any]:
    """A fresh scaffold's phases without stack toolchain checks (`DOCTOR_TOOL_CHECKS`) that cannot run here (a
    rustup ``cargo`` shim with no default toolchain), so ``init --prove`` never fails on a missing external tool."""
    tool_checks = set(DOCTOR_TOOL_CHECKS.values())
    doctor = [c for c in phases["doctor"] if c not in tool_checks or runs(shlex.split(c))]
    return {**phases, "doctor": doctor}


def bootstrap_hooks(repo_path: Path, hooks: Optional[list[dict[str, Any]]], existing: list[str],
                     harness_json: Path, profile: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, dict[str, str]]:
    """``(hooks, preserved_hooks, planned files)``: explicit hooks win, then the prior harness's hooks, and only a
    fresh repository (no hooks either way) is scaffolded. Declared hooks plan the starter files they reference
    (`declared_starters`): every one for explicit hooks, only the missing ones for preserved hooks."""
    if hooks is not None:
        declared = validate_hooks(hooks)
        return declared, False, declared_starters(repo_path, declared, missing_only=False)
    prior = prior_hooks(repo_path, harness_json) if existing else []
    if prior:
        return prior, True, declared_starters(repo_path, prior, missing_only=True)
    scaffolded, planned = scaffold_hooks(repo_path, profile)
    return scaffolded, False, planned


def _require_valid_manifest(manifest: dict[str, Any]) -> None:
    invalid = validate_manifest(manifest)
    if invalid:
        raise ValueError(f"Refusing to write an invalid harness.json: {'; '.join(invalid)}")


def bootstrap_verify_harness(
    repo_spec: str,
    *,
    force: bool = False,
    hooks: Optional[list[dict[str, Any]]] = None,
    dry_run: bool = False,
    workstream: Optional[str] = None,
    card_id: Optional[str] = None,
    prove: bool = False,
    sensitivity_probes: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Generate `.factonio/verify.md` + `.factonio/harness.json` (refuses overwrite unless ``force``).

    Explicit ``hooks`` and the prior harness's hooks are kept; a fresh repository (no hooks either way) gets
    ratcheted schema-v2 hooks from `harness_profiles` plus any planned `.factonio/` files (a Python repo without
    `tests/test_architecture_invariants.py` gets `architecture_check.py` + `architecture_baseline.json`). Declared
    hooks plan the Stack Pack starter files their commands reference: explicit hooks refuse an existing one unless
    ``force``, preserved hooks restore only missing ones and never overwrite; any other referenced `.factonio/` path
    that does not exist raises ``ValueError`` before anything is written. With
    ``prove`` the generated harness must pass Doctor, every required hook, and an evidence-survival probe
    (optional hooks are not run); otherwise it fails closed and restores the prior `.factonio/` state. External
    native hooks (`npm test`, `depcruise`, `go vet`, `cargo check`, ...) are always scaffolded ``optional``, so
    a fresh init never runs them. ``dry_run`` writes nothing to the repo: with ``prove`` the planned files are
    staged in a temporary directory and the proof runs read-only against the checkout. Explicit
    ``sensitivity_probes`` (else the prior harness's) are proven too and get receipts on success. ``force`` keeps
    each prior ``stack`` token selecting a Stack Pack the carried ``toolkit`` / ``gap_waivers`` reference; an
    assembled manifest failing `validate_manifest` raises ``ValueError`` before anything is written.
    """
    target = resolve_repo(repo_spec)
    repo_path: Path = target["path"]
    hdir, verify_md, harness_json = harness_paths(repo_path)
    validate_hooks(hooks)
    validate_sensitivity_probes(sensitivity_probes)
    require_real_harness_paths(hdir, (harness_json, verify_md), dry_run=dry_run)
    existing = [str(p) for p in (verify_md, harness_json) if p.exists()]
    base = {
        "repo": target["repo"],
        "repo_path": str(repo_path),
        "harness_dir": str(hdir),
        "verify_md": str(verify_md),
        "harness_json": str(harness_json),
        "dry_run": bool(dry_run),
    }
    if existing and not force and not dry_run:
        return refused(base, existing)

    profile = detect_repo_profile(repo_path)
    runs, unrunnable = facade()._toolchain_prober(repo_path)
    hook_list, preserved_hooks, planned = bootstrap_hooks(repo_path, hooks, existing, harness_json, profile)
    planned_paths = tuple(repo_path / rel for rel in sorted(planned))
    require_real_harness_paths(hdir, (harness_json, verify_md, *planned_paths), dry_run=dry_run)
    clobbered = [str(p) for p in planned_paths if os.path.lexists(p)]
    if clobbered and not force and not dry_run:
        return refused(base, clobbered)
    probes = bootstrap_probes(sensitivity_probes, harness_json, existing)
    manifest = apply_carried_fields(bootstrap_manifest(target, repo_path, profile, hook_list, probes),
                                     prior_setup_fields(harness_json, existing), harness_json)
    if hooks is None and not preserved_hooks:
        manifest["phases"] = runnable_doctor(manifest["phases"], runs)
    _require_valid_manifest(manifest)
    registered = registered_repo_for_path(repo_path)
    result = {
        **base,
        "ok": True,
        "refused": False,
        "existing": existing,
        "would_overwrite": bool(existing),
        "overwritten": bool(existing) and not dry_run,
        "preserved_hooks": preserved_hooks,
        "scaffolded_files": sorted(planned),
        "unrunnable_toolchains": sorted(unrunnable),
        "manifest": manifest,
        "profile": {k: v for k, v in profile.items() if k != "source_files"},
        "proof": unproven(),
        "storage_advisories": static_storage_advisories(
            storage_repo_facts(repo_path, storage_commands(manifest), profile["effective_cache_env"])),
        "opt_in_opportunities": opt_in_opportunities(profile, effective_opt_ins(registered),
                                                     str((registered or {}).get("slug") or "")),
    }
    if dry_run:
        return bootstrap_dry_run(result, repo_path, manifest, planned, prove)

    proof = write_harness_with_rollback(hdir, (harness_json, verify_md), repo_path, manifest, planned, prove)
    trail = {"workstream": workstream, "card_id": card_id, "force": bool(force)}
    if proof is not None:
        result["proof"] = proof
    if proof is not None and not proof["ok"]:
        return proof_failed_result(result, target, manifest, proof, trail)
    return written_result(result, target, manifest, proof, trail)


def red_manifest_invalid(root: Path, base_sha: str, head_manifest: Any,
                         plan: Optional[dict[str, Any]]) -> Optional[str]:
    """Why the present head or committed base harness.json fails `validate_manifest` when either side would open a
    non-``host`` runner session, else None: an invalid manifest opens no session (absent or ``host``-only sides keep
    the permissive prove-red checks)."""
    base_manifest = plan["manifest"] if plan else None
    if runtime_runner(head_manifest) == "host" and runtime_runner(base_manifest) == "host":
        return None
    if plan is None:
        text = committed_text(root, base_sha, f"{HARNESS_DIR_NAME}/{HARNESS_JSON_NAME}")
        try:
            base_manifest = json.loads(text) if text is not None else None  # red_setup_plan accepted it as an object
        except (ValueError, RecursionError) as exc:
            return f"prove-red refuses an unparsable base harness.json, so no runtime session opened: {exc}"
    for side, manifest in (("head", head_manifest), ("base", base_manifest)):
        errors = validate_manifest(manifest) if isinstance(manifest, dict) else []
        if errors:
            return f"prove-red refuses an invalid {side} harness.json, so no runtime session opened: {'; '.join(errors)}"
    return None


def prove_red_before_green(
    repo_spec: str,
    *,
    base_ref: str,
    command: str | list[str],
    test_files: Optional[list[str]] = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
) -> dict[str, Any]:
    """Prove ``command`` passes on the current checkout and genuinely fails (nonzero, not 126/127, no timeout)
    in a private throwaway clone detached at ``base_ref`` (with ``test_files`` overlaid from the checkout). The base
    commit's own committed setup (a v2 ``setup_command`` or v3 ``setup_steps``) runs in that clone first, only
    once the owner approved that harness (else nothing runs); a setup failure, or a setup that mutates the base's
    tracked files / index / ``HEAD`` / harness, fails closed instead of counting as red. A non-``host`` runtime
    (the live harness's for the head run, the base commit's for setup and the base run) needs the owner's approval
    and runs the command in ONE session of that runner per side. ``base_ref`` is pinned privately in the clone (named
    base-ref probes resolve there). The clone (which shares no git config or hooks with the registered checkout) is
    always removed, after the base session closed."""
    target, root, ref, base_sha = resolve_red_base(repo_spec, base_ref)
    cmd = validate_command(command, "command")
    timeout = validate_timeout(timeout)
    rels = validate_test_files(root, test_files)
    plan = red_setup_plan(root, base_sha)
    head_manifest = discover_harness(root)["manifest"]
    result: dict[str, Any] = {
        "ok": False, "red_proven": False, "repo": target["repo"], "repo_path": str(root), "base_ref": ref,
        "base_commit": base_sha, "head_commit": head_commit(root), "command": cmd, "test_files": rels,
        "head_result": None, "base_result": None, "worktree_removed": None, "errors": [], "warnings": [],
        "checkout_root": None,
        "setup": normalize_setup_receipt(None),
    }
    unapproved = (red_manifest_invalid(root, base_sha, head_manifest, plan)
                  or red_runtime_loosened(root, ref, base_sha, head_manifest, plan)
                  or red_setup_unapproved(repo_spec, root, plan)
                  or red_head_unapproved(repo_spec, root, head_manifest))
    if unapproved is not None:
        result["errors"].append(unapproved)
        return result
    try:
        with open_runner_session(root, head_manifest) as session:
            head_res = session_command(session, cmd, root, timeout)
    except EnvRunnerError as exc:
        result["errors"].append(f"the head runtime session failed: {exc}")
        return result
    result["head_result"] = head_res
    if not head_res["ok"]:
        why = "timed out" if head_res["timed_out"] else f"exit {head_res['exit_code']}"
        result["errors"].append(f"the command does not pass on the current checkout ({why}); fix it before proving red")
        return result
    common_dir = git_common_dir(root)
    if common_dir is None:
        result["errors"].append("could not resolve the git directory of the checkout")
        return result
    # A private alternates-backed clone, never a linked worktree: base setup cannot touch the registered .git/.
    base_manifest = plan["manifest"] if plan else None
    run, wt, pinned, cloned = create_private_checkout(root, common_dir, base_sha,
                                                      (ref, base_sha, symbolic_full_name(root, ref)),
                                                      self_contained=runtime_runner(base_manifest) == CONTAINER_RUNNER,
                                                      prefix="prove")
    result["checkout_root"] = run.root_kind
    if run.root_kind != "work":
        result["warnings"].append(WORK_ROOT_WARNING)
    try:
        if not cloned:
            result["errors"].append(f"could not check out {base_sha[:12]} in a private throwaway clone")
        else:
            with open_runner_session(wt, base_manifest) as session:  # a tampering startup raises before the run
                run_base_in_clone(root, wt, (pinned, base_sha), plan, rels, cmd, timeout, result, session)
    except (OSError, ValueError, EnvRunnerError) as exc:
        result["errors"].append(f"prove-red setup failed: {exc}")
    finally:
        result["worktree_removed"] = remove_private_checkout(run)
    result["red_proven"] = result["ok"] = not result["errors"]
    return result


def verify_formal_trace(
    repo_spec: str,
    *,
    config_path: str,
    trace_path: str,
    spec_path: Optional[str] = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
) -> dict[str, Any]:
    """Replay a schema-v1 JSONL boundary trace against the repo's formal spec (`harness verify-trace`).

    ``config_path`` (``spec_path`` overrides its spec) and ``trace_path`` are normalized repo-relative paths (an
    absolute or ``..`` path raises ``ValueError``); the config, spec, sibling spec files and trace must be regular
    non-symlink files inside the repository. The config's optional ``backend`` (``quint`` when omitted) selects the
    registered `ports.FormalBackend`, which validates the trace fail-closed before replaying it in a temp dir
    (``quint``: `quint test --backend typescript`, pinned `npx --yes @informalsystems/quint@0.35.0`; ``tlc``: one TLC
    run per trace from ``$FACTONIO_TLA2TOOLS_JAR``). ``ValueError``
    on an invalid repo / config / timeout; an invalid trace or failed replay is ``ok: False``.
    """
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    timeout = validate_timeout(timeout)
    config = load_trace_config(root, config_path, spec_path)
    backend = FORMAL_BACKEND_REGISTRY.get(config.backend)
    trace_rel = validate_repo_file_path(trace_path, "trace_path")
    out: dict[str, Any] = {"ok": False, "repo": target["repo"], "spec": config.options["spec_path"],
                           "module": config.options.get("module"), "backend": backend.engine,
                           "formal_backend": config.backend, "trace_path": str(root / trace_rel),
                           "trace_count": 0, "record_count": 0, "exit_code": None, "timed_out": False,
                           "unrunnable": False, "stdout": "", "stderr": "", "errors": []}
    try:
        text = confined_text(root, trace_rel, "trace")
        sources = formal_sources(root, config.options["spec_path"], backend.spec_suffix)
    except ValueError as exc:
        out["errors"].append(f"invalid trace: {exc}")
        return out
    result = backend.verify(FormalVerifyRequest(config, sources, text, False, False, timeout))
    if not result.steps:  # rejected before any spawn: an invalid trace, or (tlc) a missing jar is unrunnable
        out.update({"unrunnable": result.unrunnable, "errors": list(result.errors)})
        return out
    step = result.steps[-1]
    out.update({"ok": result.ok, "trace_count": result.trace_count, "record_count": result.record_count,
                "exit_code": step.exit_code, "timed_out": step.timed_out, "unrunnable": result.unrunnable,
                "stdout": step.stdout, "stderr": step.stderr})
    if not result.ok:
        why = "could not run" if result.unrunnable else "rejected the trace"
        out["errors"].append(f"{config.backend} {step.name} {why} (exit {step.exit_code})")
    return out


def verify_formal_model(
    repo_spec: str,
    *,
    config_path: str,
    spec_path: Optional[str] = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
) -> dict[str, Any]:
    """Syntax-check and model-check the repo's formal spec with its trace config's backend (`harness verify-model`).

    The same config, spec and sibling rules as `verify_formal_trace`, without a trace: ``quint`` runs ``parse`` ->
    ``typecheck`` -> ``run`` (the config's invariants, bounds and seed), ``tlc`` runs SANY -> TLC (bounded
    simulation, or exhaustive with ``mode: "check"`` including ``properties``), stopping at the first failed step.
    ``ValueError`` on an invalid repo / config / timeout; a failed, timed-out or unrunnable step is ``ok: False``.
    """
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    timeout = validate_timeout(timeout)
    config = load_trace_config(root, config_path, spec_path)
    backend = FORMAL_BACKEND_REGISTRY.get(config.backend)
    out: dict[str, Any] = {"ok": False, "repo": target["repo"], "spec": config.options["spec_path"],
                           "module": config.options.get("module"), "backend": backend.engine,
                           "formal_backend": config.backend, "model_check_ok": None, "steps": [],
                           "exit_code": None, "timed_out": False, "unrunnable": False, "stdout": "", "stderr": "",
                           "errors": []}
    try:
        sources = formal_sources(root, config.options["spec_path"], backend.spec_suffix)
    except ValueError as exc:
        out["errors"].append(f"invalid spec: {exc}")
        return out
    result = backend.verify(FormalVerifyRequest(config, sources, None, True, True, timeout))
    out["steps"] = [{"name": s.name, "ok": s.ok, "exit_code": s.exit_code, "timed_out": s.timed_out,
                     "unrunnable": s.unrunnable} for s in result.steps]
    if not result.steps:  # rejected before any spawn, e.g. (tlc) a missing jar is unrunnable
        out.update({"unrunnable": result.unrunnable, "errors": list(result.errors)})
        return out
    step = result.steps[-1]
    out.update({"ok": result.ok, "model_check_ok": result.model_check_ok, "exit_code": step.exit_code,
                "timed_out": step.timed_out, "unrunnable": result.unrunnable, "stdout": step.stdout,
                "stderr": step.stderr})
    if not result.ok:
        why = "could not run" if result.unrunnable else "failed"
        out["errors"].append(f"{config.backend} {step.name} {why} (exit {step.exit_code})")
    return out


FORMAL_STARTER_TEMPLATES = Path(__file__).resolve().parent / "templates" / "formal"


def _starter_blockers(root: Path, files: list[dict[str, str]], starter_dir: str) -> tuple[list[str], str]:
    """Repo-relative paths that block writing the kit into ``starter_dir``, and why (empty when it can be written)."""
    parents = (f["path"].rpartition("/")[0] for f in files)
    for rel in dict.fromkeys((".factonio", starter_dir, *parents)):
        path = root / rel
        if os.path.islink(path) or (os.path.lexists(path) and not path.is_dir()):
            return [rel], f"{rel} is a symlink or not a directory"
    existing = [f["path"] for f in files if os.path.lexists(root / f["path"])]
    return existing, "would overwrite existing path(s)" if existing else ""


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_child_dir(parent_fd: int, name: str, created_dirs: list[tuple[int, str]]) -> int:
    """Open (creating when missing) directory ``name`` under ``parent_fd``; a symlink or non-directory raises."""
    try:
        os.mkdir(name, dir_fd=parent_fd)
        created_dirs.append((parent_fd, name))
    except FileExistsError:
        pass
    return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)


def _write_new(dir_fd: int, name: str, content: str, created_files: list[tuple[int, str]]) -> None:
    """Create ``name`` under ``dir_fd`` exclusively (a path that appeared since the check is never clobbered)."""
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    created_files.append((dir_fd, name))
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


def _rollback_starter(created_dirs: list[tuple[int, str]], created_files: list[tuple[int, str]]) -> None:
    for dir_fd, name in reversed(created_files):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=dir_fd)
    for parent_fd, name in reversed(created_dirs):
        with contextlib.suppress(OSError):  # not empty: something else wrote into it meanwhile; keep it
            os.rmdir(name, dir_fd=parent_fd)


def _write_starter_kit(root: Path, files: list[dict[str, str]], starter_dir: str) -> None:
    """Create missing dirs and every file exclusively in ``starter_dir`` (or a subdirectory of it), all relative to
    directory fds opened without following symlinks (a ``.factonio`` / ``starter_dir`` / subdirectory swapped for a
    symlink raises ``OSError``); on any failure remove what this call created."""
    dir_fds: list[int] = []
    created_dirs: list[tuple[int, str]] = []
    created_files: list[tuple[int, str]] = []
    try:
        dir_fds.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY))
        for name in starter_dir.split("/"):
            dir_fds.append(_open_child_dir(dir_fds[-1], name, created_dirs))
        starter_fd = dir_fds[-1]
        for f in files:
            *subdirs, name = f["path"].removeprefix(f"{starter_dir}/").split("/")
            fd = starter_fd
            for sub in subdirs:
                fd = _open_child_dir(fd, sub, created_dirs)
                dir_fds.append(fd)
            _write_new(fd, name, f["content"], created_files)
    except BaseException:
        _rollback_starter(created_dirs, created_files)
        raise
    finally:
        for fd in dir_fds:
            os.close(fd)


def scaffold_formal_starter(repo_spec: str, *, stack: str, name: str = DEFAULT_STARTER_NAME,
                            dry_run: bool = False, backend: str = DEFAULT_STARTER_BACKEND) -> dict[str, Any]:
    """Write (or with ``dry_run`` only render) one ``backend`` (``quint`` / ``tlc``) formal starter kit under
    ``.factonio/formal/``, all-or-nothing.

    ``ValueError`` on an unknown stack or backend, an invalid name or repo. Never overwrites: any existing target
    path (a dangling symlink included) or a symlinked / non-directory ``.factonio`` / ``.factonio/formal`` is ``ok:
    False, refused: True`` with the blocking repo-relative paths in ``existing`` and nothing written. An ``OSError`` while
    writing (e.g. a directory swapped for a symlink after the check) removes what was created and propagates. Never
    edits ``harness.json``.
    """
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    names = formal_starter_template_names(stack, backend)
    validate_starter_name(name)
    templates = {n: (FORMAL_STARTER_TEMPLATES / n).read_text(encoding="utf-8") for n in names.values()}
    files = render_formal_starter(stack, name, templates, backend)
    res: dict[str, Any] = {"ok": True, "written": False, "dry_run": bool(dry_run), "repo": target["repo"],
                           "repo_path": str(root), "stack": stack, "backend": backend, "name": name,
                           "files": [{"path": f["path"], "role": f["role"]} for f in files],
                           "run_emitter": formal_starter_run_command(stack, name),
                           "next_steps": formal_starter_next_steps(str(root), stack, name, backend)}
    return _scaffold_starter(res, root, files, STARTER_DIR, dry_run)


def _scaffold_starter(res: dict[str, Any], root: Path, files: list[dict[str, str]], starter_dir: str,
                      dry_run: bool) -> dict[str, Any]:
    """``res`` refused (nothing written) when a path blocks ``starter_dir``; else with the rendered ``files`` on
    ``dry_run``, or after writing them all-or-nothing."""
    existing, why = _starter_blockers(root, files, starter_dir)
    if existing:
        res.update({"ok": False, "refused": True, "existing": existing,
                    "error": f"{why}: {', '.join(existing)}"})
        return res
    if dry_run:
        res["files"] = files
        return res
    _write_starter_kit(root, files, starter_dir)
    res["written"] = True
    return res


O11Y_STARTER_TEMPLATES = Path(__file__).resolve().parent / "templates" / "o11y"


def scaffold_o11y_starter(repo_spec: str, *, stack: str, dry_run: bool = False) -> dict[str, Any]:
    """Write (or with ``dry_run`` only render) the ``stack`` OTLP/JSON capture under ``.factonio/o11y/``.

    ``ValueError`` on an unknown stack or repo. Never overwrites: an existing target (a dangling symlink included)
    or a symlinked / non-directory ``.factonio`` / ``.factonio/o11y`` is ``ok: False, refused: True`` with the
    blocking repo-relative paths in ``existing`` and nothing written. An ``OSError`` while writing removes what was
    created and propagates. Never edits ``harness.json``; ``suggested_hook`` is for the owner to declare.
    """
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    name = o11y_starter_template_name(stack)
    files = render_o11y_starter(stack, {name: (O11Y_STARTER_TEMPLATES / name).read_text(encoding="utf-8")})
    res: dict[str, Any] = {"ok": True, "written": False, "dry_run": bool(dry_run), "repo": target["repo"],
                           "repo_path": str(root), "stack": stack,
                           "files": [{"path": f["path"], "role": f["role"]} for f in files],
                           "run_demo": o11y_starter_run_command(stack),
                           "next_steps": o11y_starter_next_steps(str(root), stack),
                           "suggested_hook": suggested_o11y_hook(stack)}
    return _scaffold_starter(res, root, files, O11Y_STARTER_DIR, dry_run)


HARNESS_TEMPLATES = Path(__file__).resolve().parent / "templates"


def scaffold_flag_starter(repo_spec: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Write (or with ``dry_run`` only render) the feature-flag audit script and empty registry under ``.factonio/``,
    all-or-nothing.

    ``ValueError`` on an unknown repo. Never overwrites: an existing target (a dangling symlink included) or a
    symlinked / non-directory ``.factonio`` is ``ok: False, refused: True`` with the blocking repo-relative paths in
    ``existing`` and nothing written. An ``OSError`` while writing removes what was created and propagates. Never
    edits ``harness.json``; ``hook`` is for the owner to declare.
    """
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    files = render_flag_starter({name: (HARNESS_TEMPLATES / name).read_text(encoding="utf-8")
                                 for name, _ in FLAG_STARTER_FILES})
    res: dict[str, Any] = {"ok": True, "written": False, "dry_run": bool(dry_run), "repo": target["repo"],
                           "repo_path": str(root), "files": [{"path": f["path"], "role": f["role"]} for f in files],
                           "run_audit": flag_starter_run_command(), "hook": flag_starter_hook(),
                           "next_steps": flag_starter_next_steps(str(root))}
    return _scaffold_starter(res, root, files, FLAG_STARTER_DIR, dry_run)


def scaffold_arch_starter(repo_spec: str, *, stack: str, dry_run: bool = False) -> dict[str, Any]:
    """Write (or with ``dry_run`` only render) the ``stack`` (``go`` / ``rust``) architecture graph check script and
    its empty baseline under ``.factonio/``, all-or-nothing.

    ``ValueError`` on an unknown stack or repo. Never overwrites: an existing target (a dangling symlink included) or
    a symlinked / non-directory ``.factonio`` is ``ok: False, refused: True`` with the blocking repo-relative paths in
    ``existing`` and nothing written. An ``OSError`` while writing removes what was created and propagates. Never
    edits ``harness.json``; ``suggested_hook`` is for the owner to declare.
    """
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    [name] = arch_starter_template_names(stack)
    kit = render_arch_starter(stack, (HARNESS_TEMPLATES / name).read_text(encoding="utf-8"))
    files = kit["files"]
    res: dict[str, Any] = {"ok": True, "written": False, "dry_run": bool(dry_run), "repo": target["repo"],
                           "repo_path": str(root), "stack": stack,
                           "files": [{"path": f["path"], "role": f["role"]} for f in files],
                           "run_check": kit["run_check"], "next_steps": kit["next_steps"],
                           "suggested_hook": kit["suggested_hook"]}
    return _scaffold_starter(res, root, files, ARCH_STARTER_DIR, dry_run)


def scaffold_structure_starter(repo_spec: str, *, stack: str = DEFAULT_STRUCTURE_STACK,
                               dry_run: bool = False) -> dict[str, Any]:
    """Write (or with ``dry_run`` only render) the file-LOC structure check script, its ``structure.json`` config and,
    unless ``stack`` is ``generic``, the stack's native-linter structural recipe under ``.factonio/``, all-or-nothing.

    ``ValueError`` on an unknown stack or repo. Never overwrites: an existing target (a dangling symlink included) or
    a symlinked / non-directory ``.factonio`` (or recipe directory) is ``ok: False, refused: True`` with the blocking
    repo-relative paths in ``existing`` and nothing written. An ``OSError`` while writing removes what was created
    and propagates. Never edits ``harness.json``; ``suggested_hooks`` are for the owner to declare.
    """
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    kit = render_structure_starter(stack, {name: (HARNESS_TEMPLATES / name).read_text(encoding="utf-8")
                                           for name in structure_starter_template_names(stack)})
    files = kit["files"]
    res: dict[str, Any] = {"ok": True, "written": False, "dry_run": bool(dry_run), "repo": target["repo"],
                           "repo_path": str(root), "stack": stack,
                           "files": [{"path": f["path"], "role": f["role"]} for f in files],
                           "run_check": kit["run_check"], "next_steps": kit["next_steps"],
                           "suggested_hooks": kit["suggested_hooks"]}
    return _scaffold_starter(res, root, files, STRUCTURE_STARTER_DIR, dry_run)
