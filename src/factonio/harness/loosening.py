"""Gate-loosening detection: stale `formal_spec` hooks, frozen baselines and weakened hooks / probes.

This module is the facade of `loosening_parts/` (`gate_rules`: the per-field loosening rules; `committed_state`: the
committed git views and `formal_spec` freshness) and re-exports every public name they define.
"""

from __future__ import annotations

import heapq
import itertools
import json
import os
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from ..foundation.registries import STACK_PACK_REGISTRY, token_stack_ids
from ..foundation.vocabulary import DEPRECATED_HOOK_KINDS, is_v3_plus_manifest
from .gaps import gap_report, profile_signals
from .markdown import effective_hooks_and_phases, split_sections
from .profiles import storage_advisories
from ..foundation.validators import validate_dep_cache
from .runtime import (
    changed_files, discover_harness, effective_pack_dep_trees, effective_stack_metadata, facade as facade,
    head_commit, is_git_repo_path, is_real_file_under, list_repo_files, read_confined_file, resolve_commit,
    UNREADABLE_HARNESS_ERROR,
)
from .schema import (
    HARNESS_DIR_NAME, HARNESS_JSON_NAME, SKIP_DIRS, V4_SCHEMA_VERSION, VERIFY_MD_NAME, formal_spec_hooks,
    frozen_baseline_globs, gap_waiver_label, is_str_list, pruned_path_filter, str_list, unchecked_gate,
    validate_gap_waivers, validate_ref, watched_file_matches,
)
from .stateful_core import (
    EXCLUDED_DIRS, MAX_STATEFUL_READ_BYTES, MAX_STATEFUL_SCAN_FILES, STATEFUL_GAP, stateful_core_report,
    stateful_stack,
)
from .storage import storage_commands, storage_repo_facts, warm_cache_facts
from .loosening_parts.gate_rules import (
    canonical_runtime, canonical_setup, dep_tree_loosening, gate_code_health_hook_findings, gate_doctor_findings,
    journey_pinned_paths, gate_flake_runs_findings, gate_resource_claim_findings, gate_formal_hook_findings, gate_hook_command_findings, gate_journey_findings,
    gate_mutation_hook_findings,
    gate_report_hook_findings, gate_required_hook_findings, gate_runtime_findings, gate_sensitivity_probe_findings,
    gate_setup_command_findings, gate_visual_hook_findings, gate_watched_files_findings,
    changed_only_narrowing as changed_only_narrowing, code_health_loosening as code_health_loosening,
    formal_loosening as formal_loosening, gate_kind_hook_findings as gate_kind_hook_findings,
    mutation_loosening as mutation_loosening, mutation_proof_loosening as mutation_proof_loosening,
    new_threshold_overrides as new_threshold_overrides, probe_names as probe_names, probes_by_name as probes_by_name,
    threshold_loosening as threshold_loosening, visual_hook_loosening as visual_hook_loosening,
)
from .loosening_parts.committed_state import (
    committed_renames, committed_text, committed_tree, formal_spec_findings_at, frozen_baseline_changes,
    audit_formal_invariants as audit_formal_invariants, cat_file_blobs as cat_file_blobs,
    changed_status as changed_status, committed_blob_mismatches as committed_blob_mismatches,
    committed_covered_digest as committed_covered_digest, covered_inventory as covered_inventory,
    covered_worktree_changes as covered_worktree_changes, digest_findings_at as digest_findings_at,
    existed_at as existed_at, git_blob_oid as git_blob_oid, hidden_changes as hidden_changes,
    hidden_worktree_paths as hidden_worktree_paths, index_entries as index_entries,
    live_covered_digest as live_covered_digest, live_covered_entry as live_covered_entry,
    live_inventory as live_inventory, live_regular_oid as live_regular_oid, live_symlinks as live_symlinks,
    live_walk_exposes as live_walk_exposes, merge_baseline_changes as merge_baseline_changes,
    merge_gate as merge_gate, parse_committed_renames as parse_committed_renames, pinned_input_drift,
    stale_formal_spec_message as stale_formal_spec_message, symlink_breaks_contract as symlink_breaks_contract,
    worktree_differs as worktree_differs,
)


def baseline_gates(root: Path, sha: str, *, strict: bool = False) -> Optional[dict[str, Any]]:
    """The effective hooks + Doctor commands committed at ``sha``, or None when no harness is committed there.

    Uses discovery's per-field fallback, so a committed harness.json without `hooks` (or `phases`) still
    inherits the required gates declared in the committed verify.md. The committed manifest is read raw (never
    schema-validated), so a v1 base (`schema_version: 1`, `invariant` hooks) is compared like any other.
    ``strict`` raises `OSError` for a committed harness file that cannot be read (`committed_text`)."""
    json_text = committed_text(root, sha, f"{HARNESS_DIR_NAME}/{HARNESS_JSON_NAME}", strict=strict)
    manifest: Optional[dict[str, Any]] = None
    if json_text is not None:
        try:
            loaded = json.loads(json_text)
        except (ValueError, RecursionError):
            loaded = None
        if isinstance(loaded, dict):
            manifest = loaded
    md_text = committed_text(root, sha, f"{HARNESS_DIR_NAME}/{VERIFY_MD_NAME}", strict=strict)
    md_sections = split_sections(md_text) if md_text is not None else None
    if manifest is None and md_sections is None:
        return None
    hooks, phases = effective_hooks_and_phases(manifest, md_sections)
    return {
        "source": HARNESS_JSON_NAME if manifest is not None else VERIFY_MD_NAME,
        "hooks": hooks,
        "doctor": list(phases.get("doctor") or []),
        "sensitivity_probes": (manifest or {}).get("sensitivity_probes"),
        "setup_steps": canonical_setup(manifest),
        "setup_key": "setup_steps" if "setup_steps" in (manifest or {}) else "setup_command",
        "watched_files": str_list((manifest or {}).get("watched_files")),
        "runtime": canonical_runtime(manifest),
        "dep_cache": canonical_dep_cache(manifest),
        "gap_waivers": canonical_gap_waivers(manifest),
    }


def accepted_head(root: Path, gate: Mapping[str, Any]) -> Optional[str]:
    """``root``'s live ``HEAD`` while every journey ``probe`` / ``fixtures`` path pinned by the harness at the gate's
    base, at ``HEAD`` or live is exactly as committed at ``HEAD`` (`pinned_input_drift`), else ``None`` (also when that
    cannot be read): an owner's journey acceptance never covers what a Doctor command or hook rewrote."""
    head, base = head_commit(root), gate.get("base_commit")
    if not head or not isinstance(base, str):
        return None
    try:
        pins = journey_pinned_paths(discover_harness(root)["hooks"],
                                    *((baseline_gates(root, sha) or {}).get("hooks") or [] for sha in (base, head)))
        return None if pinned_input_drift(root, head, pins) else head
    except (ValueError, OSError):
        return None


def canonical_dep_cache(manifest: Any) -> Any:
    """A schema-v3+ manifest's effective ``dep_cache`` trees (declared, else its Stack Packs' defaults), ``None`` when
    disabled (absent, ``null`` or not schema v3+), and its raw value when invalid (still compared)."""
    if not isinstance(manifest, dict) or not is_v3_plus_manifest(manifest) or manifest.get("dep_cache") is None:
        return None
    raw = manifest["dep_cache"]
    try:
        dep = validate_dep_cache(raw) or {}
        return dep["trees"] if "trees" in dep else effective_pack_dep_trees(manifest)
    except ValueError:
        return ("invalid", json.dumps(raw, sort_keys=True, default=repr))


def gate_dep_cache_findings(result: dict[str, Any], baseline: dict[str, Any], live_manifest: Any, short: str) -> None:
    """A snapshot replaces a setup step's run, so newly enabling ``dep_cache``, adding a tree, removing a lockfile or
    probe, or shortening an ``installer`` prefix is flagged; disabling it or tightening a tree is not."""
    base, live = baseline.get("dep_cache"), canonical_dep_cache(live_manifest)
    if live is None or base == live:
        return
    if isinstance(base, tuple) or isinstance(live, tuple):
        reasons = ["edits the committed `dep_cache`"]
    elif base is None:
        reasons = ["enables `dep_cache`"]
    else:
        reasons = [r for tree in live for r in dep_tree_loosening(base, tree)]
    if reasons:
        result["changed_dep_cache"].append("dep_cache")
        result["findings"].extend(f"Gate loosening: harness.json {why} (vs {short})" for why in reasons)


def canonical_gap_waivers(manifest: Any) -> Any:
    """A manifest's ``gap_waivers`` as ``{gap, stack?, paths?}`` entries sorted by (``gap``, ``stack``) identity
    (``reason`` dropped: owner approval covers it), ``[]`` when absent, and ``("invalid", json)`` when the value is not
    a valid waiver list for the manifest's effective Stack Packs or a present ``stack`` (``null`` included) is malformed
    (read from any schema version), so an unknown ``stack`` is never echoed as a waiver label."""
    if not isinstance(manifest, dict) or "gap_waivers" not in manifest:
        return []
    raw = manifest["gap_waivers"]
    stack = manifest.get("stack")
    try:
        if "stack" in manifest and not is_str_list(stack):
            raise ValueError("stack is malformed")
        waivers = validate_gap_waivers(raw, token_stack_ids(str_list(stack)))
    except ValueError:
        return ("invalid", json.dumps(raw, sort_keys=True, default=repr))
    entries = [{k: w[k] for k in ("gap", "stack", "paths") if k in w} for w in waivers]
    return sorted(entries, key=lambda w: (w["gap"], w.get("stack") or ""))


def gap_waiver_loosening(base: Any, live: Any) -> list[tuple[str, str]]:
    """``(label, reason)`` for every way the canonical ``live`` waivers (`canonical_gap_waivers`) loosen the committed
    ``base`` ones. Each live waiver is compared with its covering base waiver (same (``gap``, ``stack``), else the
    all-stacks one of its ``gap``): none is an add; dropped or extra ``paths`` globs vs a covering ``paths`` is a widen
    (a base waiver without ``paths`` covers every path). Removing waivers or globs, narrowing to a stack and ``reason``
    edits are free; an invalid list on either side is an edit unless ``live`` waives nothing. Never echoes ``reason``
    or ``paths``."""
    if base == live or live == []:
        return []
    if isinstance(base, tuple) or isinstance(live, tuple):
        return [("gap_waivers", "edits the committed gap_waivers")]
    committed = {(w["gap"], w.get("stack")): w for w in base}
    out: list[tuple[str, str]] = []
    for waiver in live:
        label = gap_waiver_label(waiver)
        cover = committed.get((waiver["gap"], waiver.get("stack"))) or committed.get((waiver["gap"], None))
        if cover is None:
            out.append((label, f"adds gap waiver '{label}'"))
        elif "paths" in cover and ("paths" not in waiver or not set(waiver["paths"]) <= set(cover["paths"])):
            out.append((label, f"widens the paths of gap waiver '{label}'"))
    return out


def gate_gap_waiver_findings(result: dict[str, Any], baseline: dict[str, Any], live_manifest: Any, short: str) -> None:
    """A gap waiver exempts a gate, so adding one or widening its ``paths`` is flagged (`gap_waiver_loosening`)."""
    for label, why in gap_waiver_loosening(baseline.get("gap_waivers", []), canonical_gap_waivers(live_manifest)):
        if label not in result["loosened_gap_waivers"]:
            result["loosened_gap_waivers"].append(label)
        result["findings"].append(f"Gate loosening: harness.json {why} (vs {short})")


def _is_formal_label(label: str) -> bool:
    return label == STATEFUL_GAP or label.startswith(f"{STATEFUL_GAP}@")


def _attributable_gap_waivers(manifest: Any) -> Optional[list[dict[str, Any]]]:
    """The `canonical_gap_waivers` of ``manifest`` (``[]`` when absent), or ``None`` for an invalid list or a
    non-empty one outside schema v4."""
    canon = canonical_gap_waivers(manifest)
    if isinstance(canon, tuple) or (canon and manifest.get("schema_version") != V4_SCHEMA_VERSION):
        return None
    return canon


def honored_gap_waivers(manifest: Any, gate: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(honored, unhonored)``: the live gap waivers honored (a valid schema-v4 list, label not in ``gate``
    ``loosened_gap_waivers``) as their validated ``{gap, reason, stack?, paths?}`` objects in canonical order, and
    the sorted unhonored labels (``gap_waivers`` for an invalid or unattributable list)."""
    canon = _attributable_gap_waivers(manifest)
    if canon is None:
        return [], ["gap_waivers"]
    loosened = str_list(gate.get("loosened_gap_waivers"))
    if "gap_waivers" in loosened:
        return [], ["gap_waivers"] if canon else []
    if not canon:
        return [], []
    live = {gap_waiver_label(w): w for w in validate_gap_waivers(manifest["gap_waivers"],
                                                                 token_stack_ids(str_list(manifest.get("stack"))))}
    honored = [live[gap_waiver_label(w)] for w in canon if gap_waiver_label(w) not in loosened]
    return honored, sorted(set(loosened))


def honored_formal_waivers(manifest: Any, gate: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """The ``formal_spec`` subset of `honored_gap_waivers`, without ``reason``; a whole-list ``gap_waivers``
    verdict counts only when the list is invalid or waives ``formal_spec``."""
    honored, unhonored = honored_gap_waivers(manifest, gate)
    if unhonored == ["gap_waivers"]:
        canon = _attributable_gap_waivers(manifest)
        formal = canon is None or any(w["gap"] == STATEFUL_GAP for w in canon)
        return [], unhonored if formal else []
    return ([{k: v for k, v in w.items() if k != "reason"} for w in honored if w["gap"] == STATEFUL_GAP],
            [label for label in unhonored if _is_formal_label(label)])


def _walk_stateful_eligible(root: Path, skip_dirs: frozenset[str], regenerable: Sequence[str]) -> Iterator[str]:
    """Every eligible (`stateful_stack`) regular, non-symlink file under the real directory ``root``, never following
    a symlink and pruning dot / excluded / ``skip_dirs`` / ``regenerable`` directories before descending."""
    pruned = pruned_path_filter(skip_dirs, regenerable)
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in EXCLUDED_DIRS
                         and not pruned(f"{prefix}{d}/"))
        files.sort()
        yield from (f"{prefix}{name}" for name in files
                    if stateful_stack(f"{prefix}{name}", regenerable_dirs=regenerable)
                    and is_real_file_under(root, f"{prefix}{name}"))


def walk_stateful_files(
    root: Path, skip_dirs: frozenset[str] = SKIP_DIRS, *, regenerable_dirs: Sequence[str] = (),
) -> tuple[list[str], bool]:
    """Non-Git fallback inventory of `audit_stateful_core`: the first `MAX_STATEFUL_SCAN_FILES` eligible regular files
    by sorted path (filtered before the cap, so ineligible entries never consume it) and whether more exist."""
    first = heapq.nsmallest(MAX_STATEFUL_SCAN_FILES + 1,
                            _walk_stateful_eligible(Path(os.path.realpath(root)), skip_dirs, regenerable_dirs))
    return first[:MAX_STATEFUL_SCAN_FILES], len(first) > MAX_STATEFUL_SCAN_FILES


def audit_stateful_core(root: Path, hooks: Sequence[Any], manifest: Any, gate: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only `stateful_core` block of ``root``: list tracked + untracked non-ignored files (non-Git:
    `walk_stateful_files`), keep the first
    `MAX_STATEFUL_SCAN_FILES` eligible regular, non-symlink ones (sorted; symlinks, symlinked parents and
    non-regular entries never count toward the cap), read at most `MAX_STATEFUL_READ_BYTES` of each (never following
    a symlink; a per-file ``OSError`` skips it) and classify them."""
    try:
        regenerable = list(effective_stack_metadata(manifest)["regenerable_dirs"])
    except ValueError:  # an invalid declaration is a manifest error the audit already reports
        regenerable = []
    files, listing_truncated = list_repo_files(root, SKIP_DIRS, regenerable_dirs=regenerable,
                                               walk=walk_stateful_files)
    real_root = Path(os.path.realpath(root))
    regular = (p for p in sorted(files) if stateful_stack(p, regenerable_dirs=regenerable)
               and is_real_file_under(real_root, p))
    texts: dict[str, str] = {}
    for rel in itertools.islice(regular, MAX_STATEFUL_SCAN_FILES):
        try:
            texts[rel] = read_confined_file(root, rel, MAX_STATEFUL_READ_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
    honored, unhonored = honored_formal_waivers(manifest, gate)
    formal = [(str(h.get("name") or "").strip(), [c.strip() for c in h["covers"]]) for h in formal_spec_hooks(hooks)]
    return stateful_core_report(
        texts, formal_hooks=formal, waivers=honored, unhonored=unhonored, scanned=len(texts),
        truncated=listing_truncated or next(regular, None) is not None, regenerable_dirs=regenerable,
    )


def audit_gap_report(root: Path, info: Mapping[str, Any], gate: Mapping[str, Any], profile: Mapping[str, Any],
                     audit: Mapping[str, Any], *, opt_ins: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """The advisory `gaps.gap_report` of an ``audit`` result, gathered read-only from its discovered harness
    ``info``, ``gate``, `detect_repo_profile` ``profile``, ``stateful_core`` block and the Repository's
    `effective_opt_ins` ``opt_ins``; it never feeds ``severity``,
    ``drifted``, ``warnings``, ``manifest_errors`` or ``recommendations``."""
    manifest = info["manifest"] if not info["manifest_error"] else None
    honored, unhonored = honored_gap_waivers(manifest, gate)
    stack = manifest.get("stack") if isinstance(manifest, dict) else None
    stacks = token_stack_ids(str_list(stack)) if is_str_list(stack) else list(profile["stack_profiles"])
    version = manifest.get("schema_version") if isinstance(manifest, dict) else None
    return gap_report(
        hooks=info["hooks"], stacks=stacks,
        toolkits={s: STACK_PACK_REGISTRY.get(s).toolkit for s in stacks if STACK_PACK_REGISTRY.has(s)},
        capabilities=profile["capabilities"], waivers=honored, unhonored=unhonored,
        stateful_core=audit["stateful_core"],
        storage_advisories=audit_storage_advisories(root, manifest, bool(audit["manifest_errors"])),
        harness_present=bool(audit["present"]), manifest_schema_version=version if type(version) is int else None,
        signals=profile_signals(profile), opt_ins=opt_ins,
    )


def audit_storage_advisories(root: Path, manifest: Any, schema_invalid: bool) -> list[str]:
    """The `profiles.storage_advisories` decidable from Repository files and ``manifest`` alone (no copy-on-write or
    filesystem probe); an invalid effective Stack Pack metadata (or ``schema_invalid``) leaves the warm-cache facts
    unknown."""
    try:
        effective: Optional[dict[str, Any]] = effective_stack_metadata(manifest)
    except ValueError:
        effective = None
    try:
        warm = None if schema_invalid or effective is None else {**effective,
                                                                 "pack_trees": effective_pack_dep_trees(manifest)}
    except ValueError:
        warm = None
    cache_env = effective["cache_env"] if effective is not None else {}
    return storage_advisories({**storage_repo_facts(root, storage_commands(manifest), cache_env),
                               **warm_cache_facts(root, manifest, warm)})


def watched_file_changes(root: Path, sha: str, baseline: dict[str, Any], live_manifest: Any) -> list[str]:
    """Non-blocking: files changed since ``sha`` (committed or in the working tree) that a committed or live
    ``watched_files`` pattern matches (they may loosen a gate indirectly, so a reviewer looks at them)."""
    live = live_manifest.get("watched_files") if isinstance(live_manifest, dict) else None
    patterns = [*(baseline.get("watched_files") or []), *str_list(live)]
    if not patterns:
        return []
    return watched_file_matches(patterns, changed_files(root, sha))


def _changed_or_none(root: Path, sha: str) -> Optional[list[str]]:
    """Every path changed since ``sha`` (`changed_files`: committed and working tree, ``--no-renames`` so both sides
    of a rename, `.factonio/` included), or ``None`` when a git probe failed."""
    failures: list[str] = []
    changed = changed_files(root, sha, include_harness_dir=True, failed=failures)
    return None if failures else changed


def detect_harness_gate_loosening(repo_path: str | Path, base_ref: Optional[str] = None) -> dict[str, Any]:
    """Strictly read-only: flag required hooks removed or downgraded to optional, dropped Doctor commands,
    committed `visual_diff` hooks whose command is edited, `max_diff` raised/removed/invalidated, or baseline
    unfrozen, committed `formal_spec` hooks whose kind changes or `covers` shrink, committed `code_health` hooks whose
    kind changes or whose `max_crap` / `max_clone_percent` is raised or removed, committed `mutation` hooks whose
    kind, `manifest_path` or `changed_only: false` scope changes or whose `min_kill_rate` / `max_mutants` is lowered
    or removed, newly added `code_health` / `mutation` threshold overrides, committed `formal_spec` `bounds` /
    `mutation_proof` edits (a literal `covers` path renamed in ``base_ref..HEAD`` is kept, only when ``base_ref``
    is given), any edited committed hook command, a committed hook `report` removed, re-pointed or with a
    weakened effective threshold, a committed hook `flake_runs` or `resources` claim removed or lowered, an added / edited / removed
    `setup_command`, an added or widened gap waiver, removed
    or edited committed `sensitivity_probes`, an unreadable or corrupt live harness, and frozen
    baseline files modified since ``base_ref`` (default ``HEAD``: working-tree edits only), comparing the live
    `.factonio/` with the harness committed at ``base_ref``. A committed schema v1 base (`invariant` hooks) is
    read as-is, so migrating it to v2 kinds is no loosening while dropped or downgraded gates still are."""
    root = Path(repo_path).expanduser()
    result = unchecked_gate(base_ref)
    ref = validate_ref(base_ref) if base_ref is not None else None
    if not is_git_repo_path(root):
        if ref is not None:
            raise ValueError(f"base_ref {ref!r} given but {root} is not a git repository")
        result["reason"] = "not a git repository"
        return result
    sha = resolve_commit(root, ref) if ref is not None else head_commit(root)
    if ref is not None and not sha:
        raise ValueError(f"base_ref {ref!r} does not resolve to a commit in {root}")
    if not sha:
        result["reason"] = "no HEAD commit"
        return result
    result["base_commit"] = sha
    baseline = baseline_gates(root, sha)
    live = discover_harness(root)
    live_hooks = live["hooks"]
    broken = bool(live.get("unreadable") or live.get("manifest_error"))
    if baseline is None:
        result["reason"] = f"no {HARNESS_DIR_NAME}/ harness committed at {sha[:12]}"
        # A first, not-yet-committed harness has no committed gates to compare, but its frozen baselines that
        # already exist at ``sha`` are still protected (`baseline_source: live`), and an unreadable or corrupt one
        # fails closed.
        if not broken and not any(frozen_baseline_globs(h) for h in live_hooks
                                  if isinstance(h, dict) and str(h.get("name") or "").strip()):
            result["watched_file_changes"] = watched_file_changes(root, sha, {}, live["manifest"])
            return result
        baseline = {"source": "live", "hooks": [], "doctor": [], "sensitivity_probes": None}
    result["checked"] = True
    result["baseline_source"] = baseline["source"]
    if broken:
        result["findings"].append(f"Gate loosening: {live.get('manifest_error') or UNREADABLE_HARNESS_ERROR}")
    committed_gate_findings(result, baseline, live, sha[:12],
                            renames=committed_renames(root, sha) if ref is not None else None,
                            old_present=lambda p: (root / p).exists() or (root / p).is_symlink())
    gate_journey_findings(result, baseline["hooks"], live_hooks, sha[:12],
                          lambda: _changed_or_none(root, sha))
    result["watched_file_changes"] = watched_file_changes(root, sha, baseline, live["manifest"])
    # A live hook may freeze more files than the committed one (or be new): its existing baselines count too.
    frozen = collect_frozen_globs(baseline["hooks"], live_hooks)
    result["visual_baseline_changes"] = frozen_baseline_changes(root, frozen, sha)
    for change in result["visual_baseline_changes"]:
        files = ", ".join(change["changed_files"][:5])
        result["findings"].append(
            f"Gate loosening: frozen baseline of visual_diff hook {change['name']!r} was modified since {sha[:12]}: "
            f"{files}"
        )
    result["loosened"] = bool(result["findings"])
    return result


def committed_gate_findings(result: dict[str, Any], baseline: dict[str, Any], live: dict[str, Any],
                             short: str, *, renames: Optional[Mapping[str, str]] = None,
                             old_present: Optional[Callable[[str], bool]] = None) -> None:
    """Every way the live harness weakens the ``baseline`` gates committed at ``short`` (recorded in ``result``);
    ``renames`` / ``old_present`` feed `formal_loosening`'s committed-rename rule."""
    live_by_name = {str(h.get("name") or "").strip(): h for h in live["hooks"]}
    hooks = baseline["hooks"]
    gate_required_hook_findings(result, hooks, live_by_name, short)
    gate_doctor_findings(result, baseline["doctor"], list(live["phases"].get("doctor") or []), short)
    gate_hook_command_findings(result, hooks, live_by_name, short)
    gate_visual_hook_findings(result, hooks, live_by_name, short)
    gate_formal_hook_findings(result, hooks, live_by_name, short, renames=renames, old_present=old_present)
    gate_code_health_hook_findings(result, hooks, live_by_name, short)
    gate_mutation_hook_findings(result, hooks, live_by_name, short)
    gate_report_hook_findings(result, hooks, live_by_name, short)
    gate_flake_runs_findings(result, hooks, live_by_name, short)
    gate_resource_claim_findings(result, hooks, live_by_name, short)
    gate_sensitivity_probe_findings(result, baseline["sensitivity_probes"],
                                     (live["manifest"] or {}).get("sensitivity_probes"), short)
    if baseline["source"] != "live":
        gate_setup_command_findings(result, baseline, live["manifest"], short)
        gate_watched_files_findings(result, baseline, live["manifest"], short)
        gate_runtime_findings(result, baseline, live["manifest"], short)
        gate_dep_cache_findings(result, baseline, live["manifest"], short)
        gate_gap_waiver_findings(result, baseline, live["manifest"], short)


def collect_frozen_globs(committed_hooks: Iterable[Any], live_hooks: Iterable[Any]) -> dict[str, list[str]]:
    """hook name -> frozen `baseline_paths` of the committed hooks unioned with the live ones."""
    frozen: dict[str, list[str]] = {}
    for hook in [*committed_hooks, *live_hooks]:
        name = str(hook.get("name") or "").strip() if isinstance(hook, dict) else ""
        globs = frozen_baseline_globs(hook) if name else []
        if globs:
            frozen[name] = list(dict.fromkeys([*frozen.get(name, []), *globs]))
    return frozen


def pre_execution_frozen_contract(root: Path, gate: dict[str, Any],
                                   live_hooks: list[Any]) -> tuple[Optional[str], dict[str, list[str]]]:
    """The base commit and effective frozen globs (committed union live) fixed before Doctor/hooks run."""
    sha = gate.get("base_commit")
    if not sha:
        return None, {}
    committed = baseline_gates(root, sha)
    return sha, collect_frozen_globs((committed or {}).get("hooks") or [], live_hooks)


def frozen_contract_gate(root: Path, sha: str, frozen: dict[str, list[str]],
                          base_ref: Optional[str]) -> dict[str, Any]:
    """Re-check the pre-execution frozen contract after Doctor/hooks ran, whatever they did to `.factonio/`: a
    frozen hook removed or unfrozen meanwhile is flagged, and its baselines are still compared with ``sha``."""
    result = {**unchecked_gate(base_ref), "checked": True, "base_commit": sha, "baseline_source": "pre-execution"}
    now = collect_frozen_globs([], discover_harness(root)["hooks"])
    for name, globs in frozen.items():
        dropped = [g for g in globs if g not in now.get(name, [])]
        if dropped:
            result["loosened_visual_hooks"].append(name)
            result["findings"].append(
                f"Gate loosening: frozen visual_diff hook {name!r} was removed or unfrozen while Doctor/hooks ran "
                f"(baseline glob(s) {', '.join(f'`{g}`' for g in dropped)} no longer frozen)"
            )
    result["visual_baseline_changes"] = frozen_baseline_changes(root, frozen, sha)
    for change in result["visual_baseline_changes"]:
        files = ", ".join(change["changed_files"][:5])
        result["findings"].append(
            f"Gate loosening: frozen baseline of visual_diff hook {change['name']!r} was modified since "
            f"{sha[:12]}: {files}"
        )
    result["loosened"] = bool(result["findings"])
    return result


def noncanonical_kind_findings(hooks: list[Any], head: str) -> list[str]:
    """Committed hooks whose `kind` is padded (e.g. ``" formal_spec "``): the exact-match gate selectors would
    silently skip them, so they block instead. Padded deprecated kinds are left to the schema deprecation path."""
    out: list[str] = []
    for hook in hooks:
        kind = hook.get("kind") if isinstance(hook, dict) else None
        if isinstance(kind, str) and kind != kind.strip() and kind.strip() not in DEPRECATED_HOOK_KINDS:
            out.append(f"hook {str(hook.get('name') or '')!r} at {head[:12]} has non-canonical kind {kind!r}")
    return out


def check_formal_specs_at_commit(repo_path: str | Path, commit_ref: str) -> dict[str, Any]:
    """Strictly read-only: whether the required `formal_spec` hooks committed at ``commit_ref`` are in sync with
    that commit (live `covers`, resolvable `sync_commit`, no covered file changed in `sync_commit..commit`).
    Reads only git objects (`_git_ro`), never the working tree or index; ``ValueError`` when the commit is unknown,
    `OSError` when a committed `.factonio/` file cannot be read (never mistaken for an absent harness)."""
    root = Path(repo_path).expanduser()
    ref = validate_ref(commit_ref)
    if not is_git_repo_path(root):
        raise ValueError(f"{root} is not a git repository")
    head = resolve_commit(root, ref)
    if not head:
        raise ValueError(f"commit {ref!r} does not resolve to a commit in {root}")
    out: dict[str, Any] = {"checked": True, "ok": True, "blocking": False, "head_sha": head, "formal_specs": [],
                           "stale_formal_specs": [], "dead_cover_globs": [], "unresolved_sync_commits": [],
                           "findings": []}
    committed = baseline_gates(root, head, strict=True) or {"hooks": []}
    out["findings"].extend(noncanonical_kind_findings(committed["hooks"], head))
    required = [h for h in committed["hooks"]
                if isinstance(h, dict) and h.get("kind") == "formal_spec" and h.get("optional") is not True]
    out["formal_specs"] = [str(h.get("name") or "") for h in required]
    tree = committed_tree(root, head) if required else None
    for hook in required:
        formal_spec_findings_at(root, head, hook, tree, out)
    out["blocking"] = bool(out["findings"])
    out["ok"] = not out["blocking"]
    return out
