"""Read-only `harness audit`: drift classification (`doc_drift` / `harness_gap` / `product_regression`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from .detect import detect_repo_profile
from .loosening import (
    audit_formal_invariants,
    audit_gap_report,
    audit_stateful_core,
    detect_harness_gate_loosening,
    frozen_baseline_changes,
    merge_baseline_changes,
    merge_gate,
)
from .runtime import (
    audit_base,
    changed_files,
    discover_harness,
    effective_stack_metadata,
    find_dead_globs,
    frozen_baseline_base,
    head_commit,
    invariant_files,
    is_git_repo_path,
    registered_opt_ins,
    resolve_repo,
    verify_md_hook_errors,
)
from .schema import (
    ENV_EXIT_CODES,
    HARNESS_DIR_NAME,
    HARNESS_JSON_NAME,
    SOURCE_EXTS,
    VERIFY_MD_NAME,
    any_match,
    as_dict,
    fmt_cmd,
    frozen_baseline_globs,
    is_str_list,
    str_list,
    unchecked_gate,
    validate_manifest,
    watched_file_warnings,
)


def audit_harness(
    repo_spec: str,
    *,
    base_ref: Optional[str] = None,
    record_trail: bool = True,
    workstream: Optional[str] = None,
    card_id: Optional[str] = None,
    actor: str = "orchestrator",
) -> dict[str, Any]:
    """Read-only drift audit; with ``record_trail`` append one ``harness_audit`` row to ``trail.db``.

    The checkout itself is never written. Invalid input (``ValueError``) records nothing.
    """
    audit = audit_harness_impl(repo_spec, base_ref=base_ref)
    if record_trail:
        record_harness_audit(audit, base_ref=base_ref, workstream=workstream, card_id=card_id, actor=actor)
    return audit


def record_harness_audit(
    audit: dict[str, Any], *, base_ref: Optional[str],
    workstream: Optional[str], card_id: Optional[str], actor: Optional[str],
) -> None:
    from ..trail import best_effort, record_transition

    classification = audit.get("drift_classification") or {}
    evidence = {
        "drifted": bool(audit.get("drifted")),
        "severity": audit.get("severity"),
        "drift_classification": classification.get("classification") if isinstance(classification, dict) else None,
        "base_ref": base_ref,
        "base_commit": audit.get("base_commit"),
        "head_commit": audit.get("head_commit"),
        "stale_invariants": len(audit.get("stale_invariants") or []),
        "manifest_errors": len(audit.get("manifest_errors") or []),
    }
    # Best-effort budget: a held trail.db lock skips the row instead of stalling a read-only audit.
    # record_transition maps a registered ``owner/repo`` to its slug and keeps anything else verbatim.
    with best_effort():
        record_transition(
            "harness_audit",
            workstream=workstream or "",
            repo_slug=str(audit.get("repo") or ""),
            phase="harness",
            card_id=card_id or "",
            actor=actor or "orchestrator",
            why=f"Harness audit: severity {audit.get('severity')}",
            evidence=evidence,
            result=str(audit.get("severity") or ""),
        )


def audit_harness_impl(repo_spec: str, *, base_ref: Optional[str] = None) -> dict[str, Any]:
    """Strictly read-only drift audit of the repo harness against the live repository."""
    target = resolve_repo(repo_spec)
    root: Path = target["path"]
    info = discover_harness(root)
    result: dict[str, Any] = {
        "ok": True,
        "repo": target["repo"],
        "repo_path": str(root),
        "present": info["present"],
        "mode": info["mode"],
        "base_ref": base_ref,
        "base_commit": None,
        "base_source": None,
        "head_commit": None,
        "changed_files": [],
        "uncovered_changed_files": [],
        "stale_features": [],
        "stale_feature_details": [],
        "orphaned_globs": [],
        "orphaned_glob_details": [],
        "scan_truncated": False,
        "unverified_globs": [],
        "new_routes": [],
        "removed_routes": [],
        "new_cli_commands": [],
        "removed_cli_commands": [],
        "stale_invariants": [],
        "stale_formal_specs": [],
        "dead_cover_globs": [],
        "unresolved_sync_commits": [],
        "visual_baseline_changes": [],
        "warnings": [],
        "manifest_errors": [],
        "recommendations": [],
        "gate_loosening": unchecked_gate(base_ref),
        "watched_file_changes": [],
    }
    profile = detect_repo_profile(root, ignore_invalid_harness_metadata=True)
    if not info["present"]:
        return audit_missing_harness(result, root, base_ref, target["repo"], info, profile)

    manifest = _readable_manifest(info)
    result["manifest_errors"] = _collect_manifest_errors(info, manifest)
    result["warnings"].extend(result["manifest_errors"])
    is_git = is_git_repo_path(root)
    base_sha, base_source = audit_resolve_base(result, root, base_ref, manifest, is_git)
    result["base_commit"] = base_sha
    result["base_source"] = base_source

    changed = changed_files(root, base_sha, regenerable_dirs=audit_regenerable_dirs(manifest)) if is_git else []
    result["changed_files"] = changed
    audit_feature_drift(result, manifest, changed)

    globs = find_dead_globs(root, manifest)
    result["orphaned_glob_details"] = globs["dead"]
    result["orphaned_globs"] = sorted({d["glob"] for d in globs["dead"]})
    result["scan_truncated"] = globs["scan_truncated"]
    result["unverified_globs"] = globs["unverified"]
    result["warnings"].extend(globs["warnings"])

    audit_surface_drift(result, manifest, profile)

    formal = audit_formal_invariants(
        root, info["hooks"], files=invariant_files(root), harness_base=base_sha, harness_base_source=base_source,
        is_git=is_git,
    )
    result["formal_invariants"] = formal
    for key in ("stale_invariants", "stale_formal_specs", "dead_cover_globs", "unresolved_sync_commits"):
        result[key] = formal[key]
    if formal["manifest_errors"]:
        result["manifest_errors"].extend(formal["manifest_errors"])
        result["warnings"].extend(formal["manifest_errors"])

    recs: list[str] = result["recommendations"]
    audit_doc_recommendations(result, recs)
    doc_drifted = any(
        result[k]
        for k in (
            "uncovered_changed_files", "orphaned_globs",
            "new_routes", "removed_routes", "new_cli_commands", "removed_cli_commands",
            "stale_invariants", "dead_cover_globs",
        )
    )
    if doc_drifted:
        recs.append(
            f"Refresh with `hermes factonio harness init {target['repo']} --force` (hooks are preserved) "
            "or edit .factonio/ by hand, then commit it so the audit baseline moves forward."
        )
    return _finalize_audit_result(result, root, info, target["repo"], base_ref, base_sha, is_git, doc_drifted, profile)


def audit_regenerable_dirs(manifest: Optional[dict[str, Any]]) -> list[str]:
    """The effective schema-v3 ``regenerable_dirs`` whose untracked files are drift noise (``[]`` for v2 or an
    invalid declaration, which `validate_manifest` reports)."""
    try:
        return list(effective_stack_metadata(manifest)["regenerable_dirs"])
    except ValueError:
        return []


def _collect_manifest_errors(info: dict[str, Any], manifest: Optional[dict[str, Any]]) -> list[str]:
    """Schema errors of the discovered ``harness.json`` (or its load error) plus malformed `verify.md` hooks."""
    errors: list[str] = []
    if info["manifest_error"]:
        errors = [info["manifest_error"]]
    elif manifest is not None:
        errors = validate_manifest(manifest)
    errors.extend(verify_md_hook_errors(info))
    return errors


def _finalize_audit_result(result: dict[str, Any], root: Path, info: dict[str, Any], target_repo: str,
                           base_ref: Optional[str], base_sha: Optional[str], is_git: bool,
                           doc_drifted: bool, profile: Mapping[str, Any]) -> dict[str, Any]:
    """Add the gate-loosening, frozen-baseline and manifest verdicts, then the severity and drift classification."""
    recs: list[str] = result["recommendations"]
    gate = audit_gate(root, base_ref, base_sha, is_git, result["head_commit"])
    result["gate_loosening"] = gate
    result["watched_file_changes"] = watched_file_warnings(gate, result["warnings"])
    if gate["loosened"]:
        result["warnings"].extend(gate["findings"])
        recs.append(GATE_LOOSENING_RECOMMENDATION)
    recs.extend(gap_waiver_recommendation(gate))
    if is_git:
        frozen = {str(h.get("name")): frozen_baseline_globs(h) for h in info["hooks"] if frozen_baseline_globs(h)}
        result["visual_baseline_changes"] = merge_baseline_changes(
            list(gate.get("visual_baseline_changes") or []),
            frozen_baseline_changes(root, frozen, frozen_baseline_base(root, base_ref, base_sha)),
        )
    if result["visual_baseline_changes"]:
        recs.append(FROZEN_BASELINE_RECOMMENDATION)
    if result["manifest_errors"]:
        recs.append(
            f"Repair the malformed {HARNESS_DIR_NAME}/ manifest or hooks ({len(result['manifest_errors'])} "
            f"error(s)); `hermes factonio harness check {target_repo}` lists them."
        )
    drifted = (
        doc_drifted or gate["loosened"] or bool(result["manifest_errors"]) or bool(result["visual_baseline_changes"])
    )
    result["drifted"] = drifted
    result["severity"] = "stale" if drifted else "clean"
    classification = classify_harness_drift(result)
    result["drift_classification"] = classification
    if classification["classification"] != "clean":
        recs.append(f"Drift classification `{classification['classification']}`: {classification['recommended_action']}")
    result["stateful_core"] = audit_stateful_core(root, info["hooks"], _readable_manifest(info), gate)
    recs.extend(stateful_core_recommendation(result["stateful_core"]))
    result["gap_report"] = audit_gap_report(root, info, gate, profile, result, opt_ins=registered_opt_ins(root))
    return result


def _readable_manifest(info: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The discovered ``harness.json`` object, or ``None`` when it failed to load."""
    return info["manifest"] if not info["manifest_error"] else None


def audit_missing_harness(result: dict[str, Any], root: Path, base_ref: Optional[str], repo: str,
                          info: dict[str, Any], profile: Mapping[str, Any]) -> dict[str, Any]:
    """No readable `verify.md`; an unreadable `.factonio/` (``manifest_error``, relative and path-free) is also
    reported as a manifest error. A JSON-only harness's discovered hooks and manifest still drive `stateful_core`."""
    manifest_error = info["manifest_error"]
    if manifest_error:
        result["manifest_errors"].append(manifest_error)
        result["warnings"].append(manifest_error)
    gate = detect_harness_gate_loosening(root, base_ref) if is_git_repo_path(root) else unchecked_gate(base_ref)
    recs = [
        f"No {HARNESS_DIR_NAME}/{VERIFY_MD_NAME}: run `hermes factonio harness init {repo}` "
        "(or `factonio_bootstrap_verify` action=init) and commit the result."
    ]
    if gate["loosened"]:
        result["warnings"].extend(gate["findings"])
        recs.append(GATE_LOOSENING_RECOMMENDATION)
    recs.extend(gap_waiver_recommendation(gate))
    result.update(
        drifted=True,
        severity="missing",
        recommendations=recs,
        gate_loosening=gate,
        visual_baseline_changes=list(gate.get("visual_baseline_changes") or []),
    )
    result["drift_classification"] = classify_harness_drift(result)
    result["stateful_core"] = audit_stateful_core(root, info["hooks"], _readable_manifest(info), gate)
    recs.extend(stateful_core_recommendation(result["stateful_core"]))
    result["gap_report"] = audit_gap_report(root, info, gate, profile, result, opt_ins=registered_opt_ins(root))
    return result


def audit_resolve_base(result: dict[str, Any], root: Path, base_ref: Optional[str],
                        manifest: Optional[dict[str, Any]], is_git: bool) -> tuple[Optional[str], Optional[str]]:
    if not is_git:
        result["warnings"].append("Not a git repository: change-based drift checks skipped")
        if base_ref:
            raise ValueError(f"base_ref {base_ref!r} given but {root} is not a git repository")
        return None, "none"
    base_sha, base_source = audit_base(root, base_ref, manifest)
    result["head_commit"] = head_commit(root)
    if base_sha is None:
        result["warnings"].append("No base commit found; only uncommitted changes are considered")
    return base_sha, base_source


def audit_feature_drift(result: dict[str, Any], manifest: Optional[dict[str, Any]], changed: list[str]) -> None:
    raw_features = (manifest or {}).get("feature_map")
    features = [f for f in raw_features if isinstance(f, dict)] if isinstance(raw_features, list) else []
    all_globs = [p for f in features for p in str_list(f.get("paths"))]
    source_changed = [p for p in changed if Path(p).suffix.lower() in SOURCE_EXTS]
    result["uncovered_changed_files"] = [p for p in source_changed if not any_match(all_globs, p)]

    for feat in features:
        hits = [p for p in changed if any_match(str_list(feat.get("paths")), p)]
        if hits:
            result["stale_features"].append(str(feat.get("id")))
            result["stale_feature_details"].append(
                {"id": str(feat.get("id")), "surface": feat.get("surface"), "changed_files": hits}
            )


def audit_surface_drift(result: dict[str, Any], manifest: Optional[dict[str, Any]], profile: Mapping[str, Any]) -> None:
    surfaces = (manifest or {}).get("discovered_surfaces")
    if (
        isinstance(surfaces, dict)
        and is_str_list(surfaces.get("routes") or [])
        and is_str_list(surfaces.get("cli_commands") or [])
    ):
        old_routes = set(str_list(surfaces.get("routes")))
        old_cli = set(str_list(surfaces.get("cli_commands")))
        live_routes, live_cli = set(profile["routes"]), set(profile["cli_commands"])
        result["new_routes"] = sorted(live_routes - old_routes)
        result["removed_routes"] = sorted(old_routes - live_routes)
        result["new_cli_commands"] = sorted(live_cli - old_cli)
        result["removed_cli_commands"] = sorted(old_cli - live_cli)
    else:
        result["warnings"].append("No harness.json discovered_surfaces baseline: route/CLI drift not computed")


def audit_doc_recommendations(result: dict[str, Any], recs: list[str]) -> None:
    if result["uncovered_changed_files"]:
        recs.append(
            f"Add feature_map entries covering {len(result['uncovered_changed_files'])} changed source file(s): "
            + ", ".join(result["uncovered_changed_files"][:5])
        )
    if result["stale_features"]:
        recs.append(
            "Review Drive/Feature Map scenarios for changed feature(s): " + ", ".join(result["stale_features"])
        )
    if result["orphaned_globs"]:
        recs.append("Remove or fix dead feature_map globs: " + ", ".join(result["orphaned_globs"]))
    if result["new_routes"] or result["removed_routes"]:
        recs.append(
            "Update Drive HTTP probes (new: " + (", ".join(result["new_routes"]) or "-")
            + "; removed: " + (", ".join(result["removed_routes"]) or "-") + ")"
        )
    if result["new_cli_commands"] or result["removed_cli_commands"]:
        recs.append(
            "Update Drive CLI checks (new: " + (", ".join(result["new_cli_commands"]) or "-")
            + "; removed: " + (", ".join(result["removed_cli_commands"]) or "-") + ")"
        )
    if result["stale_invariants"]:
        recs.append(
            "Re-prove formal_spec hook(s) "
            + ", ".join(i["name"] for i in result["stale_invariants"])
            + " against their changed covered files, then set `covered_sha256` to the reported `live_covered_sha256`"
            + " (squash-safe) or bump `sync_commit` to the re-proven commit."
        )
    if result["dead_cover_globs"]:
        recs.append(
            "Fix or remove dead formal_spec `covers` globs: "
            + ", ".join(f"{d['hook']}:{d['glob']}" for d in result["dead_cover_globs"])
        )
    if result["unresolved_sync_commits"]:
        recs.append(
            "Point `sync_commit` at a commit reachable in this checkout (squash merges rewrite SHAs), or declare "
            "`covered_sha256` so it is provenance only: "
            + ", ".join(u["name"] for u in result["unresolved_sync_commits"])
        )


def audit_gate(root: Path, base_ref: Optional[str], base_sha: Optional[str], is_git: bool,
                head_commit: Optional[str]) -> dict[str, Any]:
    gate = detect_harness_gate_loosening(root, base_sha) if base_sha else unchecked_gate(base_ref)
    tried = {base_sha}
    live_gate: Optional[dict[str, Any]] = None  # a `baseline_source: live` result compares no committed gates

    def committed(g: dict[str, Any]) -> bool:
        return bool(g["checked"]) and g.get("baseline_source") != "live"

    # A generated `base_commit` usually predates `.factonio/` itself: gate against the last committed harness,
    # but only then, so a pinned approved harness stays the bar for later commits that loosen it.
    for step in ("fallback", "head"):
        if committed(gate):
            break
        if gate["checked"] and live_gate is None:
            live_gate = gate
        if step == "fallback":
            nxt = frozen_baseline_base(root, base_ref, base_sha) if is_git else None
        else:
            nxt = head_commit
        if nxt and nxt not in tried:
            tried.add(nxt)
            gate = detect_harness_gate_loosening(root, nxt)
    if live_gate is not None and live_gate is not gate:
        gate = merge_gate(gate, live_gate) if gate["checked"] else live_gate
    return gate


DRIFT_PRIORITY: tuple[str, ...] = ("product_regression", "harness_gap", "doc_drift")
DRIFT_ACTIONS: dict[str, str] = {
    "clean": "No action: the harness matches the repository and every live gate that ran passed.",
    "doc_drift": (
        "Fix `.factonio/` (refresh with `hermes factonio harness init <repo> --force` or edit the Feature Map, "
        "Drive and Hooks by hand) and commit it; restore any removed or downgraded required gate."
    ),
    "harness_gap": (
        "Fix the harness helper or environment (a malformed `.factonio/harness.json`, Doctor prerequisites, hook "
        "command paths, timeouts) so the declared gates can run; do not edit product code or weaken gates to get green."
    ),
    "product_regression": (
        "Report a product bug (e.g. a scoped `[build]` fix card); never edit `.factonio/` to paper over "
        "broken product behavior."
    ),
}
GATE_LOOSENING_RECOMMENDATION = (
    "Restore the removed or downgraded required gates in .factonio/ (hooks and Doctor commands); loosening a "
    "gate needs explicit spec authorization and a `factonio_log_decision` countersign."
)


def gap_waiver_recommendation(gate: dict[str, Any]) -> list[str]:
    """The recommendation for the added or widened gap waivers of ``gate`` (none when it has none)."""
    labels = str_list(gate.get("loosened_gap_waivers"))
    if not labels:
        return []
    if labels == ["gap_waivers"]:
        return ["`gap_waivers` in harness.json was edited vs an invalid or non-canonical committed (or live) gap waiver "
                "list: loosening a gate through a gap waiver needs explicit spec authorization and a "
                "`factonio_log_decision` countersign; restoring the committed list or removing `gap_waivers` clears "
                "the Gate Loosening finding."]
    return [f"Gap waiver(s) {', '.join(f'`{label}`' for label in labels)} were added or widened in harness.json: "
            "loosening a gate through a gap waiver needs explicit spec authorization and a `factonio_log_decision` "
            "countersign; removing the waiver clears the Gate Loosening finding."]


def stateful_core_recommendation(block: Mapping[str, Any]) -> list[str]:
    """The advisory recommendation for the ``gaps`` of a `stateful_core` block (none when it has none)."""
    gaps = [g["path"] for g in block.get("gaps") or []]
    if not gaps:
        return []
    more = f" (+{len(gaps) - 5} more)" if len(gaps) > 5 else ""
    return [f"Advisory (non-blocking): {len(gaps)} likely stateful-core file(s) have no formal_spec coverage: "
            f"{', '.join(gaps[:5])}{more}. Scaffold a model with `hermes factonio harness formal-starter <repo> "
            "--stack <stack>` and declare a `formal_spec` hook whose `covers` matches them, or record an "
            "owner-approved `formal_spec` gap waiver."]


FROZEN_BASELINE_RECOMMENDATION = (
    "Restore the modified frozen visual baselines; regenerating a frozen baseline (or loosening a visual threshold) "
    "to turn a failing visual_diff green needs explicit spec/design approval and a `factonio_log_decision` countersign."
)


def classify_audit_doc_drift(audit: dict[str, Any], reasons: dict[str, list[str]]) -> None:
    for key, label in (
        ("uncovered_changed_files", "changed source files outside every feature_map glob"),
        ("orphaned_globs", "feature_map globs matching no files"),
        ("new_routes", "new HTTP routes"),
        ("removed_routes", "removed HTTP routes"),
        ("new_cli_commands", "new CLI commands"),
        ("removed_cli_commands", "removed CLI commands"),
    ):
        items = str_list(audit.get(key))
        if items:
            reasons["doc_drift"].append(f"{len(items)} {label}: " + ", ".join(items[:5]))
    for key, label in (
        ("stale_invariants", "formal_spec hooks whose covered files changed since their sync_commit"),
        ("dead_cover_globs", "formal_spec covers globs matching no files"),
        ("visual_baseline_changes", "frozen visual_diff baselines modified"),
    ):
        entries = [i for i in audit.get(key) or [] if isinstance(i, dict)]
        if entries:
            names = sorted({str(i.get("name") or i.get("hook")) for i in entries})
            reasons["doc_drift"].append(f"{len(entries)} {label}: " + ", ".join(names[:5]))


def classify_runtime_results(check: dict[str, Any], reasons: dict[str, list[str]]) -> None:
    doctor = as_dict(check.get("doctor"))
    for r in doctor.get("results") or []:
        if isinstance(r, dict) and not r.get("ok"):
            why = "timed out" if r.get("timed_out") else f"exit {r.get('exit_code')}"
            reasons["harness_gap"].append(f"Doctor command `{fmt_cmd(r.get('command'))}` failed ({why})")
    hook_results = as_dict(check.get("hook_results"))
    for r in hook_results.get("results") or []:
        if not isinstance(r, dict) or r.get("ok"):
            continue
        name = r.get("name")
        kind = "optional" if r.get("optional") else "required"
        if r.get("timed_out") or r.get("exit_code") in ENV_EXIT_CODES or r.get("exit_code") is None:
            why = "timed out" if r.get("timed_out") else f"could not run (exit {r.get('exit_code')})"
            reasons["harness_gap"].append(f"{kind.capitalize()} hook {name!r} {why}")
        elif kind == "required":
            reasons["product_regression"].append(f"Required hook {name!r} failed (exit {r.get('exit_code')})")
        # An optional hook that ran and failed is a disclosed limit, not a gate: it does not classify drift.


def classify_harness_drift(
    audit_result: Optional[dict[str, Any]], check_result: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    """Classify audit/check findings as `clean`, `doc_drift`, `harness_gap`, or `product_regression`.

    `doc_drift`: `.factonio/` no longer describes the repo (missing/stale harness, section errors, dead globs,
    stale formal invariants, loosened gates or tampered frozen baselines). `harness_gap`: the harness itself is
    broken or a gate could not run (malformed harness.json: invalid JSON, schema/`schema_version` errors or an
    unresolved `sync_commit`; Doctor failure, hook timeout or command-not-found). `product_regression`: a required hook ran and failed. Priority:
    product_regression > harness_gap > doc_drift > clean.
    """
    audit = audit_result if isinstance(audit_result, dict) else {}
    check = check_result if isinstance(check_result, dict) else {}
    reasons: dict[str, list[str]] = {k: [] for k in DRIFT_PRIORITY}

    manifest_errors: list[str] = []
    for source in (audit, check):
        manifest_errors.extend(e for e in str_list(source.get("manifest_errors")) if e not in manifest_errors)
    # check_result dicts built without `manifest_errors` still carry the `harness.json ...` error strings.
    manifest_errors.extend(
        e for e in str_list(check.get("errors")) if e.startswith(f"{HARNESS_JSON_NAME} ") and e not in manifest_errors
    )
    reasons["harness_gap"].extend(
        f"Malformed {HARNESS_DIR_NAME}/{VERIFY_MD_NAME if e.startswith(VERIFY_MD_NAME + ' ') else HARNESS_JSON_NAME}: {e}"
        for e in manifest_errors
    )

    severity = audit.get("severity")
    if severity == "missing" or (check and check.get("present") is False):
        reasons["doc_drift"].append(f"No {HARNESS_DIR_NAME}/{VERIFY_MD_NAME}: the harness is missing")
    classify_audit_doc_drift(audit, reasons)
    # A corrupt live harness.json is also a gate-loosening finding; it stays a harness gap, never doc drift.
    known = {*manifest_errors, *(f"Gate loosening: {e}" for e in manifest_errors)}
    gate_findings: list[str] = []
    for source in (audit, check):
        gate = as_dict(source.get("gate_loosening"))
        if gate.get("loosened"):
            gate_findings.extend(f for f in str_list(gate.get("findings")) if f not in gate_findings and f not in known)
    reasons["doc_drift"].extend(gate_findings)

    classify_runtime_results(check, reasons)
    runtime_prefixes = ("Doctor command failed:", "Required hook ")
    for err in str_list(check.get("errors")):
        if err.startswith(runtime_prefixes) or err in gate_findings or err in known:
            continue
        if err not in reasons["doc_drift"]:
            reasons["doc_drift"].append(err)

    classifications = [k for k in DRIFT_PRIORITY if reasons[k]]
    classification = classifications[0] if classifications else "clean"
    return {
        "classification": classification,
        "classifications": classifications,
        "reasons": [f"{k}: {msg}" for k in DRIFT_PRIORITY for msg in reasons[k]],
        "recommended_action": DRIFT_ACTIONS[classification],
    }
