"""`hermes factonio harness`: argument builder, action runners and human-readable printers."""

from __future__ import annotations

import json
import shlex
import sys
from typing import Any, Callable, Optional

from ..harness import (
    ARCH_STARTER_STACKS,
    DEFAULT_HOOK_TIMEOUT,
    DEFAULT_STARTER_BACKEND,
    DEFAULT_STARTER_NAME,
    FORMAL_STARTER_BACKENDS,
    O11Y_STARTER_STACKS,
    STORAGE_ADVISORY_TEXT,
    prove_probe_sensitivity,
    run_mechanical_checks,
    scaffold_arch_starter,
    scaffold_structure_starter,
    scaffold_flag_starter,
    scaffold_formal_starter,
    scaffold_o11y_starter,
    verify_formal_trace,
)
from ..foundation.journey_contract import format_ms
from ..harness.structure_starter import STRUCTURE_STARTER_STACKS


def _print_visual_baseline_changes(res: dict[str, Any]) -> None:
    for change in res.get("visual_baseline_changes") or []:
        print(f"  visual_baseline_changes: {change['name']}: {', '.join(change.get('changed_files') or [])}")


def _print_stateful_core_gaps(res: dict[str, Any]) -> None:
    for gap in (res.get("stateful_core") or {}).get("gaps") or []:
        print(f"  stateful_core_gaps: {gap['path']} ({gap['stack']}): " + ", ".join(s["signal"] for s in gap["signals"]))


def _print_gap_report(res: dict[str, Any]) -> None:
    report = res.get("gap_report")
    if not report:
        return
    n = report["summary"]
    print(f"  gap_report: {n['gap']} gap(s), {n['optional_only']} optional-only, {n['waived']} waived, "
          f"{n['gated']} gated, {n['planned']} planned (advisory, non-blocking)")
    for cat in report["categories"]:
        _print_gap_category(cat)
    for entry in report["toolkit"]:
        if entry["action"] is not None:
            have = {"adopt": entry["adopted"], "migrate": entry["non_canonical"]}.get(entry["action"]) or []
            print(f"  toolkit: {entry['stack']} {entry['category']} {entry['action']}: "
                  f"{', '.join(have) or '-'} -> {', '.join(entry['canonical'])}")
    planned = [c["category"] for c in report["categories"] if c["status"] == "planned"]
    if planned:
        print(f"  planned: {', '.join(planned)} (Phase 2 seams)")


def _print_gap_category(cat: dict[str, Any]) -> None:
    actions = f"(actions: {', '.join(cat['actions']) or '-'})"
    if cat["status"] == "gap":
        print(f"  gap: {cat['category']} {actions}")
    elif cat["status"] == "optional_only":
        print(f"  optional_only: {cat['category']} [{', '.join(cat['optional_hooks'])}] {actions}")
    elif cat["status"] == "waived" and cat["waivers"]:
        print(f"  waived: {cat['category']} [{', '.join(w['label'] for w in cat['waivers'])}]: "
              + "; ".join(str(w["reason"]) for w in cat["waivers"]))


def _print_storage_advisories(codes: Any) -> None:
    for code in codes or []:
        print(f"  advisory: {code} ({STORAGE_ADVISORY_TEXT.get(code, '')})")


def _print_opt_in_opportunities(entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    print("  Opt-in checks (owner-only, per Repository, default off):")
    for e in entries:
        enable = ""
        if e["setting"] == "off":
            how = f"{e['command']} (or Dashboard Repo Policy Settings)" if e["command"] else (
                "register the Repository first (hermes factonio add)")
            enable = f" | enable: {how}"
        print(f"    {e['title']} ({e['category']}): {e['setting']} | detected: {', '.join(e['signals']) or 'none'}{enable}")


def _print_harness_init(res: dict[str, Any]) -> None:
    if res.get("refused"):
        print(f"Refused: {res['error']}")
        return
    proof = res.get("proof") or {}
    m = res["manifest"]
    if proof.get("ran") and not proof.get("ok"):
        restored = "" if res.get("dry_run") else "; restored the prior .factonio/ state"
        print(f"Proof FAILED: nothing written for {res['repo']}{restored}")
    else:
        verb = "Would write" if res.get("dry_run") else ("Overwrote" if res.get("overwritten") else "Wrote")
        print(f"{verb} {res['verify_md']} and {res['harness_json']}")
    print(
        f"  Stack: {', '.join(m['stack']) or '-'} | features={len(m['feature_map'])} hooks={len(m['hooks'])}"
        f" routes={len(m['discovered_surfaces']['routes'])} cli={len(m['discovered_surfaces']['cli_commands'])}"
    )
    _print_opt_in_opportunities(res.get("opt_in_opportunities") or [])
    if proof.get("ran"):
        doctor, hooks = proof.get("doctor") or {}, proof.get("hooks") or {}
        print(
            f"  Proof: {'OK' if proof.get('ok') else 'FAILED'} | doctor={doctor.get('ran', 0)} "
            f"hooks={hooks.get('passed', 0)}/{hooks.get('ran', 0)} evidence_survived={proof.get('evidence_survived')}"
        )
        for err in proof.get("errors") or []:
            print(f"  Error: {err}")
    _print_storage_advisories(res.get("storage_advisories"))
    if res.get("dry_run"):
        print("\n" + res["verify_md_content"])


def _print_harness_show(res: dict[str, Any]) -> None:
    if not res.get("ok"):
        print(f"Error: {res.get('error')}")
        return
    print(res.get("verify_md_content") or "")
    if res.get("harness_json"):
        print(f"(manifest: {res['harness_json']}, schema_version={(res.get('manifest') or {}).get('schema_version')})")


def _print_journey_results(evaluation: dict[str, Any], indent: str = "  ") -> None:
    """One ``journey <id>: <stat> <value> ms vs target <t> ms (<verdict>)`` line per evaluated journey, then a
    separate ``target misses:`` line when any journey missed its target."""
    for j in evaluation.get("journeys") or []:
        value = "none" if j["value_ms"] is None else format_ms(j["value_ms"])
        print(f"{indent}journey {j['id']}: {j['statistic']} {value} ms vs target {format_ms(j['target_ms'])} ms "
              f"({j['verdict']})")
    if evaluation.get("target_misses"):
        print(f"{indent}target misses: {', '.join(evaluation['target_misses'])}")


def _print_harness_journeys(res: dict[str, Any]) -> None:
    for err in res.get("errors") or []:
        print(f"  error: {err}")
    if "evidence" in res:
        _print_journey_results(res)
        return
    if res.get("ok"):
        print(f"journeys: {len(res['journeys'])}")
    for j in res.get("journeys") or []:
        bound = "<" if j["target_comparison"] == "lt" else "<="
        ceiling = (f", ceiling {format_ms(j['ceiling']['value'])} ms until {j['ceiling']['review_by']}"
                   if "ceiling" in j else "")
        print(f"  {j['id']} [{j['hook']}]: {j['statistic']} {bound} {format_ms(j['target'])} ms ({j['scope']}, "
              f"{j['phase']}, {j['cache']}, signal {j['end_boundary']['signal']}{ceiling})")


def _print_harness_check(res: dict[str, Any]) -> None:
    print(f"{'OK' if res['ok'] else 'FAIL'}: {res['repo']} harness ({res['mode']})")
    for err in res["errors"]:
        print(f"  Error: {err}")
    for warn in res["warnings"]:
        print(f"  Warning: {warn}")
    for label, block in (("Doctor", res.get("doctor")), ("Hooks", res.get("hook_results"))):
        for r in (block or {}).get("results", []):
            name = r.get("name") or r["command"]
            print(f"  {label}: [{'OK  ' if r['ok'] else 'FAIL'}] {name} (exit {r['exit_code']})")
            _print_journey_results((r.get("report") or {}).get("journeys") or {}, "    ")
    for inv in (res.get("formal_invariants") or {}).get("invariants") or []:
        since = f" since {str(inv.get('sync_commit'))[:12]}" if inv.get("sync_commit") else ""
        print(f"  formal_spec: [{inv.get('status')}] {inv.get('name')} covers {', '.join(inv.get('covers') or [])}{since}")
    for r in (res.get("read_only_probes_results") or {}).get("results") or []:
        why = "" if r["ok"] else " (" + "; ".join(r.get("reasons") or []) + ")"
        print(f"  Read-Only Probe: [{'OK  ' if r['ok'] else 'FAIL'}] {r.get('feature')}: {r.get('command')}{why}")
    _print_visual_baseline_changes(res)
    _print_storage_advisories((res.get("storage") or {}).get("advisories"))


def _print_harness_prove_red(res: dict[str, Any]) -> None:
    verdict = "RED PROVEN" if res.get("red_proven") else "NOT PROVEN"
    print(f"{verdict}: {res['repo']} `{res.get('command')}` vs base {str(res.get('base_commit') or '-')[:12]}")
    for label, key in (("HEAD", "head_result"), ("base", "base_result")):
        r = res.get(key) or {}
        if r:
            print(f"  {label}: exit {r.get('exit_code')}{' (timed out)' if r.get('timed_out') else ''}")
    if res.get("test_files"):
        print("  Overlaid test files: " + ", ".join(res["test_files"]))
    for err in res.get("errors") or []:
        print(f"  Error: {err}")


def _print_harness_prove_sensitivity(res: dict[str, Any]) -> None:
    flag = " (vacuous)" if res.get("vacuous") else " (unrunnable)" if res.get("unrunnable") else ""
    print(f"{'SENSITIVE' if res.get('sensitive') else 'NOT SENSITIVE'}{flag}: {res['repo']}")
    for label, key in (("positive", "positive_result"), ("negative", "negative_result")):
        r = res.get(key) or {}
        if r:
            print(f"  {label}: exit {r.get('exit_code')}{' (timed out)' if r.get('timed_out') else ''}")
    for err in res.get("errors") or []:
        print(f"  Error: {err}")


def _print_harness_verify_trace(res: dict[str, Any]) -> None:
    flag = " (unrunnable)" if res.get("unrunnable") else ""
    print(f"{'PASS' if res.get('ok') else 'FAIL'}{flag}: {res['repo']} trace replay of {res.get('spec')} "
          f"({res.get('trace_count', 0)} trace(s), {res.get('record_count', 0)} record(s), "
          f"exit {res.get('exit_code')})")
    for err in res.get("errors") or []:
        print(f"  Error: {err}")


def _print_harness_verify_model(res: dict[str, Any]) -> None:
    flag = " (unrunnable)" if res.get("unrunnable") else ""
    steps = ", ".join(f"{s['name']} {'ok' if s['ok'] else 'FAILED'}" for s in res.get("steps") or []) or "none"
    print(f"{'PASS' if res.get('ok') else 'FAIL'}{flag}: {res['repo']} {res.get('formal_backend')} model check of "
          f"{res.get('spec')} (steps: {steps}; exit {res.get('exit_code')})")
    for err in res.get("errors") or []:
        print(f"  Error: {err}")


def _print_harness_run_mechanical_checks(res: dict[str, Any]) -> None:
    la = res.get("mechanical_checks_result") or {}
    scenarios = res.get("holdout_scenarios")
    inventory = "unclassified" if scenarios is None else f"{len(scenarios)} prose scenario(s)"
    print(f"{'PASS' if res.get('ok') else 'FAIL'}: {res['repo']} Mechanical Checks Repository checks "
          f"(hidden scenarios: {inventory}; never executed)")
    if res.get("unit"):
        print(f"  unit: {res['unit']}")
    for key in ("harness_valid", "doctor_ok", "hooks_ok", "read_only_probes_ok", "formal_specs_in_sync"):
        print(f"  {key}: {la.get(key)}")
    for err in res.get("errors") or []:
        print(f"  Error: {err}")


def _fmt_cmd(cmd: Any) -> str:
    return shlex.join(cmd) if isinstance(cmd, list) and all(isinstance(c, str) for c in cmd) else str(cmd)


def _approval_command_lines(commands: dict[str, Any]) -> list[str]:
    lines = [f"  setup_command: {_fmt_cmd(commands['setup_command'])}"] if commands.get("setup_command") else []
    lines += [f"  setup_steps: ({step.get('cwd')}) {_fmt_cmd(step.get('argv'))}"
              for step in commands.get("setup_steps") or [] if isinstance(step, dict)]
    lines += [f"  {key}: {json.dumps(commands[key], sort_keys=True)}" for key in ("cache_env", "runtime")
              if commands.get(key) is not None]
    for source in ("doctor", "hooks", "mutation_proofs", "read_only_probe_commands"):
        lines += [f"  {source}: {_fmt_cmd(cmd)}" for cmd in commands.get(source) or []]
    for probe in commands.get("sensitivity_probes") or []:
        pair = f"{_fmt_cmd(probe.get('command'))} / {_fmt_cmd(probe.get('negative_command'))}"
        lines.append(f"  sensitivity_probes: {pair}")
    return lines


def _print_harness_approve(res: dict[str, Any]) -> None:
    if res.get("revoked"):
        print(f"REVOKED: {res['repo']} harness approval ({res['approval_key']}; previous digest "
              f"{res.get('previous_digest') or '-'})")
        return
    at = f" at {res['ref']} ({str(res.get('commit') or '')[:12]})" if res.get("ref") else ""
    print(f"APPROVED: {res['repo']} harness commands{at} ({res['approval_key']})")
    print(f"  sha256: {res['digest']}")
    for line in _approval_command_lines(res.get("commands") or {}) or ["  (no auto-executed commands)"]:
        print(line)
    accepted = res.get("journey_acceptance")
    if accepted:
        print(f"  journey loosening accepted: {accepted['decision_id']} ({accepted['status']}) base "
              f"{accepted['base_sha'][:12]} head {accepted['head_sha'][:12]} digest {accepted['findings_digest'][:12]}")
        for j in accepted["loosened_journeys"]:
            print(f"    {j['journey']} [{j['hook']}]: {j['reason']}")


_AUDIT_LIST_KEYS = (
    "uncovered_changed_files", "stale_features", "orphaned_globs",
    "new_routes", "removed_routes", "new_cli_commands", "removed_cli_commands",
)


def _print_harness_audit(res: dict[str, Any]) -> None:
    print(f"{res['severity'].upper()}: {res['repo']} harness drift (base={str(res.get('base_commit') or '-')[:12]})")
    for key in _AUDIT_LIST_KEYS:
        if res.get(key):
            print(f"  {key}: {', '.join(res[key])}")
    for inv in res.get("stale_invariants") or []:
        print(
            f"  stale_invariants: {inv['name']} ({inv.get('sync_source')} {str(inv.get('sync_commit') or '-')[:12]}): "
            + ", ".join(inv.get("changed_files") or [])
        )
    for dead in res.get("dead_cover_globs") or []:
        print(f"  dead_cover_globs: {dead['hook']}: {dead['glob']}")
    for item in res.get("unresolved_sync_commits") or []:
        print(f"  unresolved_sync_commits: {item['name']}: {item['sync_commit']}")
    _print_visual_baseline_changes(res)
    _print_stateful_core_gaps(res)
    classification = (res.get("drift_classification") or {}).get("classification")
    if classification and classification != "clean":
        print(f"  classification: {classification}")
    _print_gap_report(res)
    for warn in res.get("warnings") or []:
        print(f"  Warning: {warn}")
    for rec in res.get("recommendations") or []:
        print(f"  -> {rec}")


def _print_harness_migrate(res: dict[str, Any]) -> None:
    if res.get("already_current"):
        print(f"OK: {res['repo']} harness is already schema_version {res.get('schema_version')} (nothing written)")
        return
    verb = "WOULD MIGRATE" if res.get("dry_run") else "MIGRATED"
    print(f"{verb}: {res['repo']} harness schema_version {res.get('from_schema_version')} -> "
          f"{res.get('schema_version')}")
    if res.get("converted_setup_command"):
        print("  setup_command -> setup_steps")
    if res.get("verify_md_updated"):
        print("  verify.md schema header updated")
    if res.get("approval_reminder"):
        print(f"  -> {res['approval_reminder']}")


def _print_harness_env(res: dict[str, Any]) -> None:
    for name, value in res["env"].items():
        quoted = "'" + value.replace("'", "'\"'\"'") + "'"
        print(f"export {name}={quoted}")
    for warn in res["warnings"]:
        print(f"Warning: {warn}", file=sys.stderr)


def _print_harness_setup(res: dict[str, Any]) -> None:
    setup = res["setup"]
    print(f"{'OK' if res['ok'] else 'FAIL'}: {res['repo']} setup {setup['status']} ({res['approval_key']}; exit "
          f"{setup['exit_code']}{', timed out' if setup['timed_out'] else ''}; {setup['duration_s']}s)")
    for line in ([f"Error: {res['label']}: {res['error']}"] if res.get("error") else []) + \
            [f"Warning: {w}" for w in res["warnings"]]:
        print(f"  {line}")
    for stream in ("stdout", "stderr"):
        if not res["ok"] and res.get(stream):
            print(f"  {stream}:\n{res[stream]}")


def _print_harness_run_hooks(res: dict[str, Any]) -> None:
    print(f"{'OK' if res['ok'] else 'FAIL'}: {res['repo']} hooks")
    for r in res.get("results") or []:
        held = ", ".join(f"{k}={','.join(v)}" for k, v in (r.get("resources") or {}).items())
        extra = f"; held {held} after {r.get('resource_wait_s')}s wait" if held else ""
        print(f"  [{'OK  ' if r['ok'] else 'FAIL'}] {r['name']} (exit {r['exit_code']}; {r['duration_s']}s{extra})")
    for warn in res.get("warnings") or []:
        print(f"  Warning: {warn}")


def _print_harness_resources(res: dict[str, Any]) -> None:
    if not res["ok"]:
        print(f"FAIL: {res['repo']} resources: {res['error']}")
    for name, info in (res.get("resources") or {}).items():
        print(f"{name}: {len(info['held'])} of {info['capacity']} slots in use, {len(info['queued'])} queued")
        for h in info["held"]:
            print(f"  slot {h['label']}: {h['repo']} {h['hook']}" + (f" (card {h['card_id']})" if h["card_id"] else ""))
        for q in info["queued"]:
            print(f"  queued: {q['repo']} {q['hook']} needs {q['needed']}" + (f" (card {q['card_id']})" if q["card_id"] else ""))
    for hook, claims in (res.get("claims") or {}).items():
        print(f"claim: {hook} " + ", ".join(f"{k}={v}" for k, v in claims.items()))


def _print_harness_formal_starter(res: dict[str, Any]) -> None:
    if res.get("refused"):
        print(f"REFUSED: {res['repo']} formal starter: {res.get('error')} (nothing written)")
        return
    verb = "WOULD WRITE" if res.get("dry_run") else "WROTE"
    print(f"{verb}: {res['repo']} {res['stack']} {res.get('backend', 'quint')} formal starter `{res['name']}` "
          f"({len(res['files'])} files)")
    for item in res["files"]:
        print(f"  {item['role']}: {item['path']}")
    print(f"  run emitter: {res['run_emitter']}")
    for step in res.get("next_steps") or []:
        print(f"  next: {step}")
    for item in res["files"] if res.get("dry_run") else []:
        print(f"\n--- {item['path']} ---\n{item['content']}", end="")


def _print_harness_o11y_starter(res: dict[str, Any]) -> None:
    if res.get("refused"):
        print(f"REFUSED: {res['repo']} o11y starter: {res.get('error')} (nothing written)")
        return
    verb = "WOULD WRITE" if res.get("dry_run") else "WROTE"
    print(f"{verb}: {res['repo']} {res['stack']} o11y starter ({len(res['files'])} file)")
    for item in res["files"]:
        print(f"  {item['role']}: {item['path']}")
    print(f"  run demo: {res['run_demo']}")
    for step in res["next_steps"]:
        print(f"  next: {step}")
    print(f"  suggested hook: {json.dumps(res['suggested_hook'])}")
    for item in res["files"] if res.get("dry_run") else []:
        print(f"\n--- {item['path']} ---\n{item['content']}", end="")


def _print_harness_flag_starter(res: dict[str, Any]) -> None:
    if res.get("refused"):
        print(f"REFUSED: {res['repo']} flag starter: {res.get('error')} (nothing written)")
        return
    verb = "WOULD WRITE" if res.get("dry_run") else "WROTE"
    print(f"{verb}: {res['repo']} flag starter ({len(res['files'])} files)")
    for item in res["files"]:
        print(f"  {item['role']}: {item['path']}")
    print(f"  run audit: {res['run_audit']}")
    for step in res["next_steps"]:
        print(f"  next: {step}")
    print(f"  hook: {json.dumps(res['hook'])}")
    for item in res["files"] if res.get("dry_run") else []:
        print(f"\n--- {item['path']} ---\n{item['content']}", end="")


def _print_harness_arch_starter(res: dict[str, Any]) -> None:
    if res.get("refused"):
        print(f"REFUSED: {res['repo']} architecture starter: {res.get('error')} (nothing written)")
        return
    verb = "WOULD WRITE" if res.get("dry_run") else "WROTE"
    print(f"{verb}: {res['repo']} {res['stack']} architecture starter ({len(res['files'])} files)")
    for item in res["files"]:
        print(f"  {item['role']}: {item['path']}")
    print(f"  run check: {res['run_check']}")
    for step in res["next_steps"]:
        print(f"  next: {step}")
    print(f"  suggested hook: {json.dumps(res['suggested_hook'])}")
    for item in res["files"] if res.get("dry_run") else []:
        print(f"\n--- {item['path']} ---\n{item['content']}", end="")


def _print_harness_structure_starter(res: dict[str, Any]) -> None:
    if res.get("refused"):
        print(f"REFUSED: {res['repo']} structure starter: {res.get('error')} (nothing written)")
        return
    verb = "WOULD WRITE" if res.get("dry_run") else "WROTE"
    print(f"{verb}: {res['repo']} {res['stack']} structure starter ({len(res['files'])} files)")
    for item in res["files"]:
        print(f"  {item['role']}: {item['path']}")
    print(f"  run check: {res['run_check']}")
    for step in res["next_steps"]:
        print(f"  next: {step}")
    for hook in res["suggested_hooks"]:
        print(f"  suggested hook: {json.dumps(hook)}")
    for item in res["files"] if res.get("dry_run") else []:
        print(f"\n--- {item['path']} ---\n{item['content']}", end="")


_HARNESS_PRINTERS: dict[str, Callable[[dict[str, Any]], None]] = {
    "init": _print_harness_init,
    "show": _print_harness_show,
    "journeys": _print_harness_journeys,
    "check": _print_harness_check,
    "audit": _print_harness_audit,
    "prove-red": _print_harness_prove_red,
    "prove-sensitivity": _print_harness_prove_sensitivity,
    "verify-trace": _print_harness_verify_trace,
    "verify-model": _print_harness_verify_model,
    "run-mechanical-checks": _print_harness_run_mechanical_checks,
    "approve": _print_harness_approve,
    "migrate": _print_harness_migrate,
    "env": _print_harness_env,
    "setup": _print_harness_setup,
    "run-hooks": _print_harness_run_hooks,
    "resources": _print_harness_resources,
    "formal-starter": _print_harness_formal_starter,
    "o11y-starter": _print_harness_o11y_starter,
    "flag-starter": _print_harness_flag_starter,
    "arch-starter": _print_harness_arch_starter,
    "structure-starter": _print_harness_structure_starter,
}


def print_harness(action: str, res: dict[str, Any]) -> None:
    _HARNESS_PRINTERS.get(action, _print_harness_audit)(res)


def build_harness_parser(p: Any) -> Any:
    p.add_argument("action", choices=["init", "check", "show", "journeys", "audit", "prove-red", "prove-sensitivity",
                                      "verify-trace", "verify-model", "run-mechanical-checks", "approve", "migrate",
                                      "env", "setup", "run-hooks", "resources",
                                      "formal-starter", "o11y-starter", "flag-starter", "arch-starter",
                                      "structure-starter"],
                   help="Harness action.")
    p.add_argument("repo", help="Repository slug, 'owner/repo', or local checkout path (env / setup: the registered "
                   "checkout or one of its linked Worktrees).")
    p.add_argument("--force", action="store_true", help="init: overwrite an existing harness (hooks are kept).")
    p.add_argument("--dry-run", action="store_true",
                   help="init / migrate: print the generated or migrated harness without writing (migrate "
                        "--dry-run --json prints the full migrated manifest, including the converted setup argv).")
    p.add_argument(
        "--base",
        dest="base_ref",
        default=None,
        help="audit: git ref to compare against (default: harness base_commit); "
        "check / run-mechanical-checks: git ref whose committed harness gates must not be loosened (default: HEAD); "
        "run-hooks: base ref handed to hooks as FACTONIO_BASE_REF; "
        "prove-red: required base ref at which --cmd must fail.",
    )
    p.add_argument(
        "--prove",
        action="store_true",
        help="init: run Doctor, required hooks and an evidence-survival probe; fail closed and roll back on failure.",
    )
    p.add_argument("--run-doctor", action="store_true", help="check: also run the Doctor commands.")
    p.add_argument("--run-hooks", action="store_true", help="check: also run declared hooks.")
    p.add_argument("--hook", dest="hook_names", action="append", default=None,
                   help="run-hooks: run only this declared hook (repeatable; default: every hook).")
    p.add_argument("--parallel-hooks", action="store_true",
                   help="check / run-hooks: run hooks concurrently (bounded pool, manifest-ordered report); "
                   "also FACTONIO_PARALLEL_HOOKS=1.")
    p.add_argument("--run-read-only-probes", action="store_true",
                   help="check: run every read_only feature command twice and fail on mutation or divergence.")
    p.add_argument("--cmd", default=None, help="prove-red: command that must pass now and fail at --base; "
                   "prove-sensitivity: positive control that must exit 0.")
    p.add_argument("--negative-cmd", dest="negative_cmd", default=None,
                   help="prove-sensitivity: the same check with a fault injected; must exit with a real nonzero code.")
    p.add_argument("--test-file", dest="test_files", action="append", default=None,
                   help="prove-red: Repository-relative test file overlaid onto the base worktree (repeatable).")
    p.add_argument("--config", dest="config_path", default=None,
                   help="verify-trace / verify-model: Repository-relative formal trace config JSON (e.g. a formal_spec "
                   "trace_config).")
    p.add_argument("--trace", dest="trace_path", default=None,
                   help="verify-trace: schema-v1 JSONL boundary trace (relative paths resolve against the Repository).")
    p.add_argument("--spec", dest="spec_path", default=None,
                   help="verify-trace / verify-model: override the config's Repository-relative `.qnt` / `.tla` "
                   "spec_path.")
    p.add_argument("--holdout-dir", dest="holdout_dir", default=None,
                   help="run-mechanical-checks: optional hidden scenario directory, only listed read-only (never executed) "
                   "into an opaque prose inventory.")
    p.add_argument("--unit", default=None,
                   help="run-mechanical-checks: Unit slug; list only <holdout-dir>/<unit>/ (flat dirs whole; an unresolvable "
                   "scope leaves the inventory unclassified).")
    p.add_argument("--timeout", type=int, default=None,
                   help=f"prove-red / prove-sensitivity / verify-trace / verify-model / run-mechanical-checks / run-hooks: per-run "
                   f"timeout in seconds (default {DEFAULT_HOOK_TIMEOUT}); setup: wall budget (default: the manifest's "
                   "setup_timeout).")
    p.add_argument("--ref", default=None,
                   help="approve: approve the harness committed at this git ref (read with git show; the checkout "
                   "is never touched) instead of the working tree.")
    p.add_argument("--revoke", action="store_true", help="approve: clear the Repository's active approval.")
    p.add_argument("--accept-journey-loosening", dest="accept_journey_loosening", action="store_true",
                   help="approve (owner only): with --ref <full head SHA>, --base <ref> and --why, record one reserved "
                   "journey_contract_acceptance of exactly that head's journey-contract loosening against the base, "
                   "then approve the head's harness; refused for a head without journey loosening or one that changes "
                   "any file outside .factonio/ and its journeys' probe / fixtures.")
    p.add_argument("--why", default=None, help="approve --accept-journey-loosening: the owner's rationale (required).")
    p.add_argument("--evidence", default=None,
                   help="journeys: evaluate this journey_perf evidence file (a regular, non-symlink file of at most "
                   "16 MiB) against the contracts on the checkout HEAD and host UTC day, running nothing; exit 0 "
                   "only when every contracted journey passes.")
    p.add_argument("--stack", default=None,
                   help="formal-starter / o11y-starter (required): python, js_ts, go or rust (the emitter's or "
                   "capture's language); arch-starter (required): go or rust (the architecture graph source); "
                   "structure-starter: python, js_ts, go, rust or generic (default; the include globs and native "
                   "recipe).")
    p.add_argument("--name", default=None,
                   help="formal-starter: Quint module / file stem (default state_machine; ^[a-z][a-z0-9_]{0,47}$).")
    p.add_argument("--backend", default=None, choices=FORMAL_STARTER_BACKENDS,
                   help="formal-starter: the kit's formal backend, quint (default) or tlc (TLA+ model and trace "
                   "config).")
    return p


def hook_timeout(args: Any) -> int:
    timeout = getattr(args, "timeout", None)
    return DEFAULT_HOOK_TIMEOUT if timeout is None else timeout


def run_harness_prove_sensitivity(args: Any) -> dict[str, Any]:
    if not getattr(args, "cmd", None) or not getattr(args, "negative_cmd", None):
        raise ValueError("harness prove-sensitivity requires --cmd \"<positive>\" and --negative-cmd \"<faulted>\"")
    return prove_probe_sensitivity(args.repo, command=args.cmd, negative_command=args.negative_cmd,
                                   timeout=hook_timeout(args))


def run_harness_verify_trace(args: Any) -> dict[str, Any]:
    if not getattr(args, "config_path", None) or not getattr(args, "trace_path", None):
        raise ValueError("harness verify-trace requires --config <trace_config.json> and --trace <trace.jsonl>")
    return verify_formal_trace(args.repo, config_path=args.config_path, trace_path=args.trace_path,
                               spec_path=getattr(args, "spec_path", None),
                               timeout=hook_timeout(args))


def run_harness_run_mechanical_checks(args: Any) -> dict[str, Any]:
    return run_mechanical_checks(args.repo, holdout_dir=getattr(args, "holdout_dir", None), base_ref=args.base_ref,
                                timeout=hook_timeout(args), unit=getattr(args, "unit", None))


def run_harness_formal_starter(args: Any) -> dict[str, Any]:
    if getattr(args, "force", False):
        raise ValueError("harness formal-starter never overwrites existing files; --force is not supported")
    if not getattr(args, "stack", None):
        raise ValueError("harness formal-starter requires --stack python|js_ts|go|rust")
    name = getattr(args, "name", None)
    try:
        backend = getattr(args, "backend", None)
        return scaffold_formal_starter(args.repo, stack=args.stack,
                                       name=DEFAULT_STARTER_NAME if name is None else name,
                                       dry_run=bool(getattr(args, "dry_run", False)),
                                       backend=DEFAULT_STARTER_BACKEND if backend is None else backend)
    except OSError as exc:  # the partial kit is already rolled back
        raise ValueError(f"harness formal-starter could not write the kit (nothing kept): {exc}") from exc


def _o11y_starter_refusal(args: Any) -> Optional[str]:
    if getattr(args, "force", False):
        return "harness o11y-starter never overwrites existing files; --force is not supported"
    for flag in ("name", "backend"):
        if getattr(args, flag, None) is not None:
            return f"harness o11y-starter writes one fixed file; --{flag} is not supported"
    stack = getattr(args, "stack", None)
    if stack not in O11Y_STARTER_STACKS:
        return f"harness o11y-starter requires --stack {'|'.join(O11Y_STARTER_STACKS)}; got {stack!r}"
    return None


def run_harness_o11y_starter(args: Any) -> dict[str, Any]:
    """Unsupported or missing arguments are a ``refused`` result (``REFUSED:``, exit 1), never a write."""
    dry_run = bool(getattr(args, "dry_run", False))
    stack = getattr(args, "stack", None)
    refusal = _o11y_starter_refusal(args)
    if refusal is not None:
        return {"ok": False, "written": False, "dry_run": dry_run, "refused": True, "repo": args.repo,
                "stack": stack, "error": refusal}
    try:
        return scaffold_o11y_starter(args.repo, stack=args.stack, dry_run=dry_run)
    except OSError as exc:  # the partial write is already rolled back
        raise ValueError(f"harness o11y-starter could not write the capture (nothing kept): {exc}") from exc


def run_harness_flag_starter(args: Any) -> dict[str, Any]:
    for flag, set_ in (("--force", getattr(args, "force", False)), ("--stack", getattr(args, "stack", None) is not None),
                       ("--name", getattr(args, "name", None) is not None),
                       ("--backend", getattr(args, "backend", None) is not None)):
        if set_:
            raise ValueError(f"harness flag-starter writes two fixed files and never overwrites; {flag} is not "
                             "supported")
    try:
        return scaffold_flag_starter(args.repo, dry_run=bool(getattr(args, "dry_run", False)))
    except OSError as exc:  # the partial write is already rolled back
        raise ValueError(f"harness flag-starter could not write the kit (nothing kept): {exc}") from exc


def _arch_starter_refusal(args: Any) -> Optional[str]:
    if getattr(args, "force", False):
        return "harness arch-starter never overwrites existing files; --force is not supported"
    for flag in ("name", "backend"):
        if getattr(args, flag, None) is not None:
            return f"harness arch-starter writes two fixed files; --{flag} is not supported"
    stack = getattr(args, "stack", None)
    if stack not in ARCH_STARTER_STACKS:
        return f"harness arch-starter requires --stack {'|'.join(ARCH_STARTER_STACKS)}; got {stack!r}"
    return None


def run_harness_arch_starter(args: Any) -> dict[str, Any]:
    """Unsupported or missing arguments are a ``refused`` result (``REFUSED:``, exit 1), never a write."""
    dry_run = bool(getattr(args, "dry_run", False))
    refusal = _arch_starter_refusal(args)
    if refusal is not None:
        return {"ok": False, "written": False, "dry_run": dry_run, "refused": True, "repo": args.repo,
                "stack": getattr(args, "stack", None), "error": refusal}
    try:
        return scaffold_arch_starter(args.repo, stack=args.stack, dry_run=dry_run)
    except OSError as exc:  # the partial write is already rolled back
        raise ValueError(f"harness arch-starter could not write the kit (nothing kept): {exc}") from exc


def _structure_starter_refusal(args: Any) -> Optional[str]:
    if getattr(args, "force", False):
        return "harness structure-starter never overwrites existing files; --force is not supported"
    for flag in ("name", "backend"):
        if getattr(args, flag, None) is not None:
            return f"harness structure-starter writes fixed files; --{flag} is not supported"
    stack = getattr(args, "stack", None)
    if stack is not None and stack not in STRUCTURE_STARTER_STACKS:
        return f"harness structure-starter requires --stack {'|'.join(STRUCTURE_STARTER_STACKS)}; got {stack!r}"
    return None


def run_harness_structure_starter(args: Any) -> dict[str, Any]:
    """Unsupported arguments are a ``refused`` result (``REFUSED:``, exit 1), never a write; ``--stack`` defaults to
    ``generic``."""
    dry_run = bool(getattr(args, "dry_run", False))
    refusal = _structure_starter_refusal(args)
    if refusal is not None:
        return {"ok": False, "written": False, "dry_run": dry_run, "refused": True, "repo": args.repo,
                "stack": getattr(args, "stack", None), "error": refusal}
    try:
        return scaffold_structure_starter(args.repo, stack=args.stack or "generic", dry_run=dry_run)
    except OSError as exc:  # the partial write is already rolled back
        raise ValueError(f"harness structure-starter could not write the kit (nothing kept): {exc}") from exc
