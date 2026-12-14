"""Pure gate-loosening rules: each compares one hook, probe or manifest field of the committed (base) harness
with the live one and names what was weakened.
"""

from __future__ import annotations

import functools
import json
from typing import Any, Callable, Iterable, Mapping, Optional, TypeGuard

from ..reports import declared_journeys, journey_loosening, pinned_paths, report_loosening
from ..schema import (
    any_match, frozen_baseline_globs, normalize_setup_steps, positive_int, str_list, valid_flake_runs, valid_max_diff,
    valid_percent, valid_positive_number, validate_runtime,
)


# A committed `visual_diff` command must stay byte-identical: proving that an edited shell command keeps its
# threshold is undecidable, so every edit is gate loosening. Threshold tightening is declared instead through
# the hook's numeric `max_diff` field, which may only stay equal or go down.


def _max_diff_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any], live_visual: bool) -> Optional[str]:
    """The way ``live_hook``'s `max_diff` weakens the committed ``base_hook`` one (None when it does not)."""
    base_max, live_max = base_hook.get("max_diff"), live_hook.get("max_diff") if live_visual else None
    has_base, has_live = "max_diff" in base_hook, live_visual and "max_diff" in live_hook
    if has_live and not valid_max_diff(live_max):
        return f"sets `max_diff` to {live_max!r} (must be a finite non-negative number)"
    if has_base and not has_live:
        return f"removes its committed `max_diff` ({base_max!r})"
    if has_live and not has_base:
        # The value reaches the committed command as FACTONIO_MAX_DIFF and may override a stricter default.
        return (f"adds `max_diff` ({live_max!r}) to a committed hook that had none "
                "(cannot prove it tightens the committed bar)")
    if not has_base:
        return None
    if not valid_max_diff(base_max):
        return f"replaces a committed non-numeric `max_diff` ({base_max!r}) with {live_max!r}"
    if valid_max_diff(live_max) and live_max > base_max:
        return f"raises `max_diff` from {base_max!r} to {live_max!r}"
    return None


def _frozen_baseline_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any], live_visual: bool) -> Optional[str]:
    """The way ``live_hook`` unfreezes the committed ``base_hook`` baseline globs (None when it does not)."""
    base_frozen = frozen_baseline_globs(base_hook)
    if not base_frozen:
        return None
    live_frozen = frozen_baseline_globs(live_hook) if live_visual else []
    if not live_frozen:
        return "no longer freezes its baseline (`frozen_baseline`/`baseline_paths` removed)"
    dropped = [g for g in base_frozen if g not in live_frozen]
    return "drops frozen baseline glob(s) " + ", ".join(f"`{g}`" for g in dropped) if dropped else None


def visual_hook_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any]) -> list[str]:
    """Ways ``live_hook`` weakens the committed `visual_diff` ``base_hook`` (empty when it does not)."""
    reasons: list[str] = []
    if base_hook.get("command") != live_hook.get("command"):
        reasons.append("edits its committed command (the command and any threshold inside it must stay "
                       "byte-identical; tighten through the numeric `max_diff` field instead)")
    live_visual = live_hook.get("kind") == "visual_diff"
    for reason in (_max_diff_loosening(base_hook, live_hook, live_visual),
                   _frozen_baseline_loosening(base_hook, live_hook, live_visual)):
        if reason:
            reasons.append(reason)
    return reasons


def _starts_with(argv: list[str], prefix: list[str]) -> bool:
    return argv[:len(prefix)] == prefix


def dep_tree_loosening(base: list[dict[str, Any]], tree: dict[str, Any]) -> list[str]:
    """How the live ``tree`` weakens the committed ``base`` trees of its ``dir``: a new tree (no committed tree whose
    installer it equals, extends or shortens), a shortened installer prefix, or a removed lockfile or probe."""
    where = f"`dep_cache` tree `{tree['dir']}`"
    peers = [b for b in base if b["dir"] == tree["dir"] and (_starts_with(tree["installer"], b["installer"])
                                                            or _starts_with(b["installer"], tree["installer"]))]
    if not peers:
        return [f"adds {where}"]
    out = [f"shortens the installer of {where}"] if any(len(tree["installer"]) < len(p["installer"])
                                                         for p in peers) else []
    for peer in peers:
        out += [f"removes lockfile `{f}` from {where}" for f in peer["lockfiles"] if f not in tree["lockfiles"]]
        if any(q not in tree["probes"] for q in peer["probes"]):
            out.append(f"removes a probe from {where}")
    return list(dict.fromkeys(out))


def canonical_runtime(manifest: Any) -> Any:
    """A manifest's ``runtime`` as its canonical object (`validate_runtime`): the implicit ``{"runner": "host"}``
    when it declares none (a v2 manifest included, so migrating to an explicit host runtime is no loosening), and
    its raw value when invalid (still compared, never treated as host)."""
    if not isinstance(manifest, dict) or "runtime" not in manifest:
        return {"runner": "host"}
    raw = manifest["runtime"]
    try:
        return validate_runtime(raw)
    except ValueError:
        return ("invalid", json.dumps(raw, sort_keys=True, default=repr))


def canonical_setup(manifest: Any) -> Any:
    """A manifest's setup as canonical ``[{cwd, argv}]`` steps (`normalize_setup_steps`: a v2 ``setup_command``
    equals the same argv as one root v3 step, so migrating is no loosening), `_ABSENT` when it declares none or an
    empty ``setup_steps: []`` (no setup runs either way), and its raw values when they are invalid (still compared,
    never treated as absent)."""
    data = manifest if isinstance(manifest, dict) else {}
    if "setup_steps" not in data and "setup_command" not in data:
        return _ABSENT
    try:
        return normalize_setup_steps(data) or _ABSENT
    except ValueError:
        return ("invalid", json.dumps([data.get("setup_command"), data.get("setup_steps")], sort_keys=True,
                                      default=repr))


def gate_required_hook_findings(result: dict[str, Any], baseline_hooks: list[Any],
                                 live_by_name: dict[str, Any], short: str) -> None:
    seen: set[str] = set()
    for hook in baseline_hooks:
        name = str(hook.get("name") or "").strip()
        if not name or name in seen or hook.get("optional", False) is not False:
            continue
        seen.add(name)
        current = live_by_name.get(name)
        if current is None:
            result["removed_required_hooks"].append(name)
            result["findings"].append(f"Gate loosening: required hook {name!r} (required at {short}) was removed")
        elif current.get("optional", False) is not False:
            result["downgraded_hooks"].append(name)
            result["findings"].append(
                f"Gate loosening: required hook {name!r} was downgraded to optional (required at {short})"
            )


def gate_doctor_findings(result: dict[str, Any], baseline_doctor: list[str], live_doctor: list[str],
                          short: str) -> None:
    live_doctor_set = {c.strip() for c in live_doctor}
    for cmd in baseline_doctor:
        if cmd.strip() not in live_doctor_set and cmd not in result["removed_doctor_commands"]:
            result["removed_doctor_commands"].append(cmd)
            result["findings"].append(f"Gate loosening: Doctor command `{cmd}` (present at {short}) was removed")


def gate_visual_hook_findings(result: dict[str, Any], baseline_hooks: list[Any],
                               live_by_name: dict[str, Any], short: str) -> None:
    for hook in baseline_hooks:
        name = str(hook.get("name") or "").strip()
        if not name or hook.get("kind") != "visual_diff":
            continue
        current = live_by_name.get(name)
        reasons = visual_hook_loosening(hook, current) if current is not None else []
        if reasons and name not in result["loosened_visual_hooks"]:
            result["loosened_visual_hooks"].append(name)
            result["findings"].extend(
                f"Gate loosening: visual_diff hook {name!r} {why} (vs {short})" for why in reasons
            )


def _renamed_cover(glob: str, live_covers: set[str], renames: Optional[Mapping[str, str]],
                   old_present: Optional[Callable[[str], bool]]) -> bool:
    """Whether the literal `covers` path ``glob`` was renamed in a commit to a path the live covers match, and is
    gone from the working tree. Glob patterns, missing rename data and a recreated old path never qualify."""
    if renames is None or old_present is None or any(ch in glob for ch in "*?[]"):
        return False
    new = renames.get(glob)
    return new is not None and not old_present(glob) and any_match(live_covers, new)


def formal_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any], *,
                     renames: Optional[Mapping[str, str]] = None,
                     old_present: Optional[Callable[[str], bool]] = None) -> list[str]:
    """Ways ``live_hook`` weakens the committed `formal_spec` ``base_hook``: a kind change, a dropped `covers`
    glob, or a committed `trace_config` that is changed or removed. A literal `covers` path counts as kept when
    `_renamed_cover` proves a committed rename (``renames`` / ``old_present`` default to no renames)."""
    if live_hook.get("kind") != "formal_spec":
        return [f"changes its kind from `formal_spec` to {live_hook.get('kind')!r}"]
    live_covers = {c.strip() for c in str_list(live_hook.get("covers"))}
    dropped = [g for g in str_list(base_hook.get("covers"))
               if g.strip() not in live_covers and not _renamed_cover(g.strip(), live_covers, renames, old_present)]
    reasons = ["drops covers glob(s) " + ", ".join(f"`{g}`" for g in dropped)] if dropped else []
    for key in ("trace_config", "bounds"):
        if key in base_hook and live_hook.get(key) != base_hook[key]:
            how = "removes" if key not in live_hook else "changes"
            reasons.append(f"{how} its committed `{key}` ({base_hook[key]!r} -> {live_hook.get(key)!r})")
    return reasons + mutation_proof_loosening(base_hook.get("mutation_proof"), live_hook.get("mutation_proof"))


def mutation_proof_loosening(base: Any, live: Any) -> list[str]:
    """Ways a live `mutation_proof` weakens the committed one: removed, its `command` or `exit_code` changed or
    removed, or its `verified_commit` receipt removed (re-proving at a new commit and `verified_at` are free)."""
    if not isinstance(base, dict):
        return []
    if not isinstance(live, dict):
        return ["removes its committed `mutation_proof`"]
    reasons = [f"changes its committed `mutation_proof.{key}` ({base[key]!r} -> {live.get(key)!r})"
               for key in ("command", "exit_code") if key in base and live.get(key) != base[key]]
    if "verified_commit" in base and "verified_commit" not in live:
        reasons.append("removes its committed `mutation_proof.verified_commit` receipt")
    return reasons


def gate_formal_hook_findings(result: dict[str, Any], baseline_hooks: list[Any],
                               live_by_name: dict[str, Any], short: str, *,
                               renames: Optional[Mapping[str, str]] = None,
                               old_present: Optional[Callable[[str], bool]] = None) -> None:
    """A committed `formal_spec` hook may not change kind, drop a `covers` glob (a committed rename aside, see
    `formal_loosening`) or change / remove its `trace_config` (removal is a required-hook finding). Base hooks of
    other kinds, including v1 `invariant` hooks migrating to v2, are not compared."""
    loosening = functools.partial(formal_loosening, renames=renames, old_present=old_present)
    gate_kind_hook_findings(result, baseline_hooks, live_by_name, short, "formal_spec", loosening,
                             key="loosened_formal_hooks")


def code_health_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any]) -> list[str]:
    """Ways ``live_hook`` weakens the committed `code_health` ``base_hook``: a kind change, or a committed
    `max_crap` / `max_clone_percent` that is removed, invalidated or raised (equal or lower is tightening)."""
    if live_hook.get("kind") != "code_health":
        return [f"changes its kind from `code_health` to {live_hook.get('kind')!r}"]
    reasons = [*new_threshold_overrides(base_hook, live_hook, ("max_crap", "max_clone_percent")),
               *changed_only_narrowing(base_hook, live_hook)]
    for key, valid in (("max_crap", valid_positive_number), ("max_clone_percent", valid_percent)):
        base_v, live_v = base_hook.get(key), live_hook.get(key)
        if key not in base_hook:
            continue
        if key not in live_hook:
            reasons.append(f"removes its committed `{key}` ({base_v!r})")
        elif not valid(live_v) or (valid(base_v) and live_v > base_v):
            reasons.append(f"raises `{key}` from {base_v!r} to {live_v!r}")
    return reasons


def new_threshold_overrides(base_hook: dict[str, Any], live_hook: dict[str, Any], keys: Iterable[str]) -> list[str]:
    """Threshold ``keys`` the live hook adds to a committed hook that had none: the value reaches the committed
    command (``FACTONIO_*``) and may override a stricter built-in default, so it cannot be proven to tighten."""
    return [f"adds `{key}` ({live_hook[key]!r}) to a committed hook that had none (cannot prove it tightens the "
            "committed bar)" for key in keys if key in live_hook and key not in base_hook]


def changed_only_narrowing(base_hook: dict[str, Any], live_hook: dict[str, Any]) -> list[str]:
    """A committed whole-repository scope (`changed_only: false`) narrowed to changed files (`true` or omitted)."""
    if base_hook.get("changed_only") is False and live_hook.get("changed_only") is not False:
        return ["narrows `changed_only` from false to changed files only"]
    return []


def gate_kind_hook_findings(result: dict[str, Any], baseline_hooks: list[Any], live_by_name: dict[str, Any],
                             short: str, kind: str, loosening: Callable[[dict[str, Any], dict[str, Any]], list[str]],
                             key: Optional[str] = None) -> None:
    """Record every committed ``kind`` hook that its live counterpart weakens (``loosening`` reasons)."""
    key = key or f"loosened_{kind}_hooks"
    for hook in baseline_hooks:
        name = str(hook.get("name") or "").strip()
        current = live_by_name.get(name)
        if not name or hook.get("kind") != kind or current is None:
            continue
        reasons = loosening(hook, current)
        if reasons and name not in result[key]:
            result[key].append(name)
            result["findings"].extend(f"Gate loosening: {kind} hook {name!r} {why} (vs {short})" for why in reasons)


def gate_code_health_hook_findings(result: dict[str, Any], baseline_hooks: list[Any],
                                    live_by_name: dict[str, Any], short: str) -> None:
    gate_kind_hook_findings(result, baseline_hooks, live_by_name, short, "code_health", code_health_loosening)


def threshold_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any], key: str,
                         valid: Callable[[Any], TypeGuard[int | float]]) -> list[str]:
    """A committed floor ``key`` that the live hook removes, invalidates or lowers (equal or higher is tightening)."""
    if key not in base_hook:
        return []
    base_v, live_v = base_hook.get(key), live_hook.get(key)
    if key not in live_hook:
        return [f"removes its committed `{key}` ({base_v!r})"]
    if not valid(live_v) or (valid(base_v) and live_v < base_v):
        return [f"lowers `{key}` from {base_v!r} to {live_v!r}"]
    return []


def mutation_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any]) -> list[str]:
    """Ways ``live_hook`` weakens the committed `mutation` ``base_hook``: a kind change, a lowered / removed /
    invalidated `min_kill_rate` or `max_mutants`, a changed or removed `manifest_path`, or a committed
    `changed_only: false` narrowed to `true` / omitted (the default scope is changed-only)."""
    if live_hook.get("kind") != "mutation":
        return [f"changes its kind from `mutation` to {live_hook.get('kind')!r}"]
    reasons = threshold_loosening(base_hook, live_hook, "min_kill_rate", valid_percent)
    reasons += threshold_loosening(base_hook, live_hook, "max_mutants", positive_int)
    reasons += new_threshold_overrides(base_hook, live_hook, ("min_kill_rate", "max_mutants"))
    if "manifest_path" in base_hook and live_hook.get("manifest_path") != base_hook["manifest_path"]:
        reasons.append(f"changes its committed `manifest_path` from {base_hook['manifest_path']!r} to "
                       f"{live_hook.get('manifest_path')!r}")
    return reasons + changed_only_narrowing(base_hook, live_hook)


def gate_mutation_hook_findings(result: dict[str, Any], baseline_hooks: list[Any],
                                 live_by_name: dict[str, Any], short: str) -> None:
    gate_kind_hook_findings(result, baseline_hooks, live_by_name, short, "mutation", mutation_loosening)


def gate_report_hook_findings(result: dict[str, Any], baseline_hooks: list[Any],
                               live_by_name: dict[str, Any], short: str) -> None:
    """A committed hook ``report`` may not be removed, have its ``parser`` / ``path`` changed, be invalidated or have
    an effective threshold weakened (`reports.report_loosening`); adding one or tightening it is free."""
    for finding in report_loosening(baseline_hooks, live_by_name.values()):
        name = finding["name"]
        if name not in result["loosened_report_hooks"]:
            result["loosened_report_hooks"].append(name)
        result["findings"].append(f"Gate loosening: hook {name!r} {finding['reason']} (vs {short})")


def gate_journey_findings(result: dict[str, Any], baseline_hooks: list[Any], live_hooks: list[Any], short: str,
                          changed_paths: Callable[[], Optional[list[str]]]) -> None:
    """Record `reports.journey_loosening` of the journeys committed in ``baseline_hooks`` as ``loosened_journeys``
    ``{hook, journey, reason}`` entries plus findings; ``changed_paths`` (the paths changed since the base, ``None``
    when that comparison failed) is only called when a journey is committed, so legacy gates run no extra git probe."""
    if not declared_journeys(baseline_hooks)[0]:
        return
    for finding in journey_loosening(baseline_hooks, live_hooks, changed_paths(), match=any_match):
        result["loosened_journeys"].append(finding)
        result["findings"].append(f"Gate loosening: journey {finding['journey']!r} of hook {finding['hook']!r} "
                                  f"{finding['reason']} (vs {short})")


def journey_pinned_paths(*hook_lists: Iterable[Any]) -> list[str]:
    """The ``probe`` / ``fixtures`` globs of every valid journey declared in any of ``hook_lists``, deduplicated."""
    return pinned_paths(*(c for hooks in hook_lists for _, c in declared_journeys(hooks)[0].values()))


def _hook_floor_findings(result: dict[str, Any], baseline_hooks: list[Any], live_by_name: dict[str, Any], short: str,
                         loosening: Callable[[dict[str, Any], dict[str, Any]], list[str]]) -> None:
    """Each committed hook still present that ``loosening`` weakens lands in ``loosened_hook_commands``: it weakens
    how the committed command runs."""
    for hook in baseline_hooks:
        name = str(hook.get("name") or "").strip() if isinstance(hook, dict) else ""
        current = live_by_name.get(name)
        if not name or current is None:
            continue
        reasons = loosening(hook, current)
        if reasons and name not in result["loosened_hook_commands"]:
            result["loosened_hook_commands"].append(name)
        result["findings"].extend(f"Gate loosening: hook {name!r} {why} (vs {short})" for why in reasons)


def gate_flake_runs_findings(result: dict[str, Any], baseline_hooks: list[Any],
                             live_by_name: dict[str, Any], short: str) -> None:
    """A committed hook ``flake_runs`` may not be removed, invalidated or lowered (`threshold_loosening`); adding or
    raising it is free."""
    _hook_floor_findings(result, baseline_hooks, live_by_name, short,
                         lambda hook, current: threshold_loosening(hook, current, "flake_runs", valid_flake_runs))


def _claim_floors(hook: dict[str, Any]) -> dict[str, Any]:
    claims = hook.get("resources")
    return {f"resources.{name}": count for name, count in claims.items()} if isinstance(claims, dict) else {}


def resource_claim_loosening(base_hook: dict[str, Any], live_hook: dict[str, Any]) -> list[str]:
    """Each committed ``resources`` claim the live hook drops or lowers: the command would run outside the shared
    host slots. Adding or raising a claim is free."""
    base, live = _claim_floors(base_hook), _claim_floors(live_hook)
    return [why for key in sorted(base) for why in threshold_loosening(base, live, key, positive_int)]


def gate_resource_claim_findings(result: dict[str, Any], baseline_hooks: list[Any],
                                 live_by_name: dict[str, Any], short: str) -> None:
    _hook_floor_findings(result, baseline_hooks, live_by_name, short, resource_claim_loosening)


def probe_names(probes: Any) -> list[str]:
    items = probes if isinstance(probes, list) else []
    names = (str(p.get("name") or "").strip() for p in items if isinstance(p, dict))
    return list(dict.fromkeys(n for n in names if n))


def probes_by_name(probes: Any) -> dict[str, dict[str, Any]]:
    items = probes if isinstance(probes, list) else []
    out: dict[str, dict[str, Any]] = {}
    for probe in items:
        name = str(probe.get("name") or "").strip() if isinstance(probe, dict) else ""
        if name:
            out.setdefault(name, probe)
    return out


def gate_sensitivity_probe_findings(result: dict[str, Any], baseline_probes: Any, live_probes: Any,
                                     short: str) -> None:
    """A committed sensitivity probe may not be removed, nor its `command` / `negative_command` edited (an edited
    negative control can be made to fail for an unrelated reason, proving nothing)."""
    live = probes_by_name(live_probes)
    for name, probe in probes_by_name(baseline_probes).items():
        current = live.get(name)
        if current is None:
            result["removed_sensitivity_probes"].append(name)
            result["findings"].append(f"Gate loosening: sensitivity probe {name!r} (committed at {short}) was removed")
            continue
        edited = [key for key in ("command", "negative_command") if _norm_cmd(current.get(key)) != _norm_cmd(probe.get(key))]
        if edited:
            result["loosened_sensitivity_probes"].append(name)
            result["findings"].extend(f"Gate loosening: sensitivity probe {name!r} edits its committed `{key}` "
                                      f"(vs {short})" for key in edited)


def _norm_cmd(command: Any) -> Any:
    """A hook / probe command compared modulo surrounding whitespace of a shell string (schema normalization)."""
    return command.strip() if isinstance(command, str) else command


def gate_hook_command_findings(result: dict[str, Any], baseline_hooks: list[Any], live_by_name: dict[str, Any],
                                short: str) -> None:
    """Every committed hook command must stay byte-identical (whatever the kind): proving that an edited command
    keeps its bar is undecidable. `visual_diff` hooks report it through `visual_hook_loosening`."""
    for hook in baseline_hooks:
        name = str(hook.get("name") or "").strip() if isinstance(hook, dict) else ""
        current = live_by_name.get(name)
        if not name or current is None or hook.get("kind") == "visual_diff" or name in result["loosened_hook_commands"]:
            continue
        if _norm_cmd(current.get("command")) != _norm_cmd(hook.get("command")):
            result["loosened_hook_commands"].append(name)
            result["findings"].append(f"Gate loosening: hook {name!r} edits its committed command (vs {short}); a "
                                      "committed hook command must stay byte-identical")


_ABSENT: Any = object()


def gate_setup_command_findings(result: dict[str, Any], baseline: dict[str, Any], live_manifest: Any,
                                 short: str) -> None:
    """The opt-in Mechanical Verification setup runs before every gate, so adding, editing or removing it is flagged;
    a v2 ``setup_command`` and the v3 ``setup_steps`` it migrates to compare canonically (`canonical_setup`)."""
    base_cmd = baseline.get("setup_steps", _ABSENT)
    live_cmd = canonical_setup(live_manifest)
    if base_cmd == live_cmd or (base_cmd is _ABSENT and live_cmd is _ABSENT):
        return
    how = "adds" if base_cmd is _ABSENT else ("removes" if live_cmd is _ABSENT else "edits")
    live_v3 = isinstance(live_manifest, dict) and "setup_steps" in live_manifest
    key = "setup_steps" if live_v3 or baseline.get("setup_key") == "setup_steps" else "setup_command"
    result["changed_setup_command"].append(key)
    result["findings"].append(f"Gate loosening: harness.json {how} the committed `{key}` (vs {short})")


def gate_runtime_findings(result: dict[str, Any], baseline: dict[str, Any], live_manifest: Any, short: str) -> None:
    """Every deterministic gate runs inside the committed ``runtime``, so changing its runner or options, removing
    it or invalidating it is flagged; an absent ``runtime`` equals ``{"runner": "host"}`` (`canonical_runtime`)."""
    if baseline["runtime"] == canonical_runtime(live_manifest):
        return
    how = "edits" if isinstance(live_manifest, dict) and "runtime" in live_manifest else "removes"
    result["changed_runtime"].append("runtime")
    result["findings"].append(f"Gate loosening: harness.json {how} the committed `runtime` (vs {short})")


def gate_watched_files_findings(result: dict[str, Any], baseline: dict[str, Any], live_manifest: Any,
                                short: str) -> None:
    """Removing a committed ``watched_files`` pattern stops surfacing edits to the files it watches."""
    live = {g.strip() for g in str_list(live_manifest.get("watched_files") if isinstance(live_manifest, dict) else None)}
    removed = [g for g in dict.fromkeys(baseline.get("watched_files") or []) if g.strip() not in live]
    if removed:
        result["loosened_watched_files"].extend(removed)
        result["findings"].append("Gate loosening: harness.json removes committed `watched_files` pattern(s) "
                                  + ", ".join(f"`{g}`" for g in removed) + f" (vs {short})")
