"""Workstream and Change commands (`start`, `status`, `verify`, `change-gate`, `restack-change`,
`publish-change`, `land-change`, `countersign`, `close-change`, `archive`, `done`, `worktrees`): argument builders,
handlers and printers."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

from ..repos.worktrees import SIZE_NOTE, human_size
from ..orchestrator import (
    WORKSTREAM_MODES,
    pause_workstream,
    resume_workstream,
    spawn_verification_pair,
    start_workstream,
    workstream_status,
)
from ..orchestrator.workstream_done import mark_workstream_done
from ..repos import (
    RepoNotFoundError,
    archive_workstream,
    audit_worktrees,
    close_pr,
    inspect_change_gate,
    inspect_stack_gate,
    prune_safe_worktrees,
    strip_regenerable_worktrees,
    restack_pr,
    restack_stack,
)
from ..foundation.vocabulary import CLOSE_CHANGE_REASONS, LAND_METHODS, canonical_glossary_phase
from .commands_common import (
    bound,
    cli_trail_context,
    emit_error_and_exit,
    emit_json,
    exit_unless,
    GATE_CI_HELP,
    target_badge,
)


def print_audit(res: dict[str, Any]) -> None:
    for repo in res["repos"]:
        base = repo.get("base_ref") or "?"
        print(f"{repo.get('repo') or repo.get('slug')} ({repo['path']}) base={base}")
        if repo.get("error"):
            print(f"  Error: {repo['error']}")
            continue
        if repo.get("pr_error"):
            print(f"  Note: PR lookup skipped ({repo['pr_error']})")
        if not repo["worktrees"]:
            print("  (no linked worktrees)")
        for wt in repo["worktrees"]:
            age = "?" if wt.get("age_days") is None else f"{wt['age_days']}d"
            card = wt.get("active_card") or "-"
            size = ("" if wt.get("size_exact", True) else ">=") + wt["size_human"]
            print(
                f"  {wt['bucket']:<16} {size:>12} {age:>7}  {wt.get('branch') or '(detached)'}"
                f"  merged={wt['merged']} dirty={wt['dirty']} remote={wt['remote']} pr={wt['pr']} card={card}"
            )
            print(f"    {wt['path']}" + (f"  [{wt['hold_reason']}]" if wt.get("hold_reason") else ""))
    s = res["summary"]
    counts = " ".join(f"{k}={v}" for k, v in s["by_bucket"].items())
    total = ("" if s.get("size_exact", True) else ">=") + s["total_human"]
    print(f"\n{s['count']} worktrees, {total} total; {counts}")
    print(f"Note: {SIZE_NOTE}; '>=' marks a lower bound (measurement capped per worktree).")
    if s["by_bucket"].get("safe"):
        print(f"Reclaimable with --prune-safe: {bound(s.get('safe_exact', True))}{s['safe_human']}")


def print_prune(res: dict[str, Any]) -> None:
    for item in res["removed"]:
        print(f"Removed {item['path']} ({bound(item['size_exact'])}{item['size_human']}, {item['method']})")
        dropped = item.get("dropped_scratch") or []
        if dropped:
            print(f"        dropped untracked scratch: {', '.join(dropped)}")
    for item in res["held"]:
        print(f"Held    {item['path']} [{item['bucket']}: {item['hold_reason']}]")
    for item in res["errors"]:
        print(f"Error   {item['path']}: {item['error']}")
    print(f"\nReclaimed {bound(res['reclaimed_exact'])}{res['reclaimed_human']} from {len(res['removed'])} "
          f"worktree(s); held {len(res['held'])}.")


def print_restack_one(r: dict[str, Any]) -> None:
    if r.get("conflict"):
        verdict = "CONFLICT"
    elif not r.get("ok"):
        verdict = "ERROR"
    else:
        verdict = "CONTINUOUS" if r.get("verdict_continuous") else "REVERIFY"
    old = str(r.get("old_head_sha") or "?")[:10]
    new = str(r.get("new_head_sha") or "-")[:10]
    print(
        f"{verdict}: {r.get('repo')}#{r.get('pr_number')} {r.get('old_base_branch')} -> {r.get('target_base')}"
        f" head {old} -> {new} ({r.get('rebase_mode') or 'n/a'}, old base via {r.get('old_base_source') or 'n/a'})"
    )
    print(f"  patch-id before={r.get('before_patch_id')} after={r.get('after_patch_id')}")
    print(f"  pushed={r.get('pushed')} retargeted={r.get('retargeted')} dry_run={r.get('dry_run')}")
    if r.get("conflict_files"):
        print(f"  Conflicting files: {', '.join(r['conflict_files'])}")
    _print_restack_generated(r)
    if r.get("error"):
        print(f"  Error: {r['error']}")


def _print_restack_generated(r: dict[str, Any]) -> None:
    conflicts, overlap = r.get("generated_conflict_files") or [], r.get("generated_overlapping_files") or []
    if conflicts:
        kind = "generated-only" if r.get("generated_only_conflict") else "mixed"
        print(f"  Generated conflict ({kind}): {', '.join(conflicts)}")
    if overlap:
        print(f"  Generated overlap (re-verify): {', '.join(overlap)}")
    if r.get("generated_rebuilt"):
        print("  Generated files rebuilt with generated_rebuild_command (re-verify required)")


def _print_stack_gate(stack: dict) -> None:
    if not stack.get("ok"):
        print(f"Error: {stack.get('error')}")
        return
    verdict = "READY" if stack.get("ready_to_merge") else "BLOCKED"
    category = stack.get("highest_blocker_category")
    if category and not stack.get("ready_to_merge"):
        verdict = f"BLOCKED ({category})"
    order = " -> ".join(f"#{n}" for n in stack.get("order") or [])
    print(f"{verdict}: {stack.get('repo')} stack {order}")
    run = ", ".join(f"#{n}" for n in stack.get("contiguous_ready_run") or []) or "none"
    ceiling = (stack.get("ceiling") or {}).get("pr_number")
    frontier = (stack.get("lowest_pending_frontier") or {}).get("pr_number")
    print(f"  Ready run: {run}; ceiling: {f'#{ceiling}' if ceiling else 'none'}; pending frontier: "
          f"{f'#{frontier}' if frontier else 'none'}")
    for warning in stack.get("warnings") or []:
        print(f"  Warning: {warning}")
    for key, entries in (stack.get("categories_summary") or {}).items():
        for entry in entries:
            print(f"  {key} #{entry['pr_number']}: {'; '.join(entry['blockers'])}")
    action = stack.get("next_action") or {}
    target = f" on #{action['pr_number']}" if action.get("pr_number") else ""
    print(f"  Next action: {action.get('action')}{target}")


def build_start_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository slug or 'owner/repo'.")
    p.add_argument("request", help="Full problem statement, goal, or issue context.")
    p.add_argument("--mode", choices=list(WORKSTREAM_MODES), default="feature", help="Workstream Mode.")
    p.add_argument("--title", default=None, help="Short Workstream title.")
    p.add_argument("--issue", dest="issue_number", type=int, default=None, help="GitHub issue number.")
    p.add_argument(
        "--skip-define",
        action="store_true",
        help="Skip Define and open a Build Card (rejected for --mode investigate).",
    )
    p.add_argument("--escaped-from", default=None, help="Verify Card id the Escaped Regression escaped from.")
    p.add_argument(
        "--unit",
        default=None,
        help="Unit slug stamped on the direct Build Card (only with --mode quick or --skip-define).",
    )
    return p


def handle_start(args: Any, as_json: bool, plugin_dir: Path) -> None:
    try:
        res = start_workstream(
            args.repo,
            args.request,
            mode=args.mode,
            title=args.title,
            issue_number=args.issue_number,
            skip_define=bool(args.skip_define),
            escaped_from=args.escaped_from,
            **({"unit": args.unit} if args.unit is not None else {}),
        )
    except ValueError as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
        return
    print(f"Started {res['mode']} workstream {res['workstream']} on {res['repo']}")
    print(f"  Card: {res['task_id']} ({res['phase']}, skill {res['skill']})")
    if res.get("unit"):
        print(f"  Unit: {res['unit']}")
    if res.get("read_only"):
        print(f"  Read-only investigation report: {res['report_path']}")
    elif res["phase"] == "define":
        print(f"  Spec: {res['spec_path']}")


def build_status_parser(p: Any) -> Any:
    p.add_argument("--workstream", default=None, help="Filter by Workstream.")
    return p


def _settings_lines(res: dict[str, Any]) -> list[str]:
    lines = [f"Warning: {res['settings_publish_policy_error']}"] if res.get("settings_publish_policy_error") else []
    if res.get("settings_gate_verify_on_ci_error"):
        lines.append(f"Warning: {res['settings_gate_verify_on_ci_error']}")
    else:
        lines.append(f"CI pre-gate (default_gate_verify_on_ci): {res.get('settings_gate_verify_on_ci')}")
    if res.get("settings_merge_method_error"):
        lines.append(f"Warning: {res['settings_merge_method_error']}")
    else:
        lines.append(f"Merge method (default_merge_method): {res.get('settings_merge_method')}")
    return lines


def _count(value: Any) -> Any:
    """A served count, or ``unknown`` when the server could not read it (``None``); never shown as zero."""
    return "unknown" if value is None else value


def _pause_lines(res: dict[str, Any]) -> list[str]:
    pause = res.get("pause")
    if pause:
        return [f"Paused (decision {pause['decision_id']}): {len(pause['running'])} running, "
                f"{len(pause['held'])} held, {_count(pause['pending_decisions'])} waiting for your decision. Resume: hermes "
                f"factonio resume {res['workstream']}"]
    return [f"Warning: {res['pause_error']}"] if res.get("pause_error") else []


def _card_line(card: dict[str, Any]) -> str:
    badge = target_badge(card)
    target = f" [{badge}]" if badge else ""
    if card.get("build_progress"):
        target += f" [{card['build_progress']['label']}]"
    finding = card.get("watchdog_finding")
    if finding:
        target += f" [watchdog: {finding['kind']}]"
    return (f"  {card['id']} | {card['status']:<7} | {canonical_glossary_phase(str(card['phase'])):<15} | "
            f"{card['title']}{target}")


def _panel_line(panel_summary: dict[str, Any]) -> str:
    badge = target_badge(panel_summary)
    return (f"  Panel {panel_summary['panel_id']}: {panel_summary['consensus']}"
            f" ({panel_summary['completed_count']}/{panel_summary['lane_count']} lanes done)"
            + (f" [{badge}]" if badge else ""))


def _print_status(res: dict[str, Any]) -> None:
    c = res["counts"]
    print(f"Factonio Cards: running={c['running']} ready={c['ready']} blocked={c['blocked']} triage={c['triage']} done={c['done']}")
    lines = [*_settings_lines(res), *_pause_lines(res), *(_card_line(card) for card in res["cards"][:20]),
             *(_panel_line(panel) for panel in res.get("panels") or [])]
    for line in lines:
        print(line)


def handle_status(args: Any, as_json: bool, plugin_dir: Path) -> None:
    res = workstream_status(workstream=args.workstream)
    if as_json:
        emit_json(res)
    else:
        _print_status(res)


def build_verify_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository slug or 'owner/repo'.")
    p.add_argument("--workstream", required=True, help="Workstream.")
    p.add_argument("--change", dest="pr_number", type=int, default=None,
                   help="Change number: GitHub PR / GitLab MR (change target).")
    p.add_argument("--branch", default=None, help="Unpublished local branch (local target; needs --head-sha).")
    p.add_argument("--head-sha", default=None, help="Expected full head commit SHA.")
    p.add_argument("--base-branch", default=None, help="Local target only: base branch (default: the Repository default).")
    p.add_argument("--mechanical-only", action="store_true", help="Run the Mechanical Verification only; spawn no Cards.")
    p.add_argument("--rigor", choices=["standard", "high"], default=None, help="Verify Rigor override.")
    p.add_argument("--gate-verify-on-ci", choices=["auto", "always", "never"], default=None, help=GATE_CI_HELP)
    ui = p.add_mutually_exclusive_group()
    ui.add_argument("--has-ui", dest="has_ui", action="store_const", const=True, default=None,
                    help="The change touches UI: always full Verify (Code Check + Behavior Check).")
    ui.add_argument("--no-ui", dest="has_ui", action="store_const", const=False,
                    help="The change touches no UI: a passing pure-core Mechanical Verification receipt may earn the fast path.")
    p.add_argument("--impl-card-id", default=None, help="Parent Build Card id.")
    p.add_argument("--run-hint", default=None, help="Build/run/preview hint for the Behavior Check Card.")
    p.add_argument("--unit", default=None,
                   help="Unit slug: scope the Mechanical Verification and the Behavior Check Card to holdout/<unit>/ and stamp "
                   "`- Unit:`.")
    return p


def _print_verify(res: dict[str, Any]) -> None:
    target = f"PR #{res.get('pr_number')}" if res.get("pr_number") is not None else f"branch {res.get('branch')}"
    sha = (res.get("head_sha") or "")[:12] or "unpinned"
    print(f"Mechanical Verification: {res.get('mechanical_verify_status')} for {res.get('repo')} {target} at {sha}"
          f" (receipt {res.get('mechanical_verify_decision_id') or 'none'}, CI pre-gate {res.get('gate_verify_on_ci')})")
    if res.get("unit"):
        print(f"  unit: {res['unit']}")
    for reason in res.get("mechanical_verify_reasons") or res.get("reasons") or []:
        print(f"  - {reason}")
    for err in res.get("public_errors") or []:
        print(f"  ! {err}")
    for warning in res.get("warnings") or []:
        print(f"  warning: {warning}")
    mode = res.get("verification_mode")
    if isinstance(mode, dict) and not res.get("blocked_by"):
        print(f"Verification: diff_mode={mode.get('diff_mode')} blackbox_mode={res.get('blackbox_mode')}")
    if res.get("blocked_by"):
        print("Blocked: no Verify Cards were spawned.")
    elif res.get("spawned_cards"):
        print("Spawned: " + ", ".join(res["spawned_cards"]))
    for reviewer in (res.get("specialists") or {}).get("reviewers") or []:
        print(f"Specialist {reviewer['id']} ({reviewer['role']}): {reviewer['card_id'] or 'not started'}")


def handle_verify(args: Any, as_json: bool, plugin_dir: Path) -> None:
    try:
        res = spawn_verification_pair(
            args.repo, args.workstream, args.pr_number, branch=args.branch, base_branch=args.base_branch,
            head_sha=args.head_sha, impl_card_id=args.impl_card_id, run_hint=args.run_hint, rigor=args.rigor,
            gate_verify_on_ci=args.gate_verify_on_ci, mechanical_only=bool(args.mechanical_only),
            has_ui=args.has_ui, unit=getattr(args, "unit", None),
        )
    except ValueError as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        _print_verify(res)
    exit_unless(res.get("ok"))


def build_change_gate_parser(p: Any) -> Any:
    p.add_argument("repo", help="Repository slug or 'owner/repo'.")
    p.add_argument("change_id", nargs="?", default=None,
                   help="Change id: PR / MR number, or the branch on a local-forge Repository (or --stack).")
    p.add_argument(
        "--stack",
        default=None,
        help="Comma-separated stacked change numbers (e.g. 12,13,14) gated bottom-to-top in blocker-category order.",
    )
    p.add_argument("--verified-sha", default=None, help="HEAD the verdicts were given on (patch continuity).")
    p.add_argument("--fetch", action="store_true", help="Fetch base/head into the registered checkout first.")
    return p


def _handle_stack_gate(args: Any, as_json: bool) -> None:
    try:
        numbers = [int(tok) for tok in str(args.stack).replace(" ", "").split(",") if tok]
        stack = inspect_stack_gate(args.repo, numbers, fetch=bool(args.fetch), **cli_trail_context())
    except ValueError as exc:
        stack = {"ok": False, "error": str(exc), "ready_to_merge": False}
    if as_json:
        emit_json(stack)
    else:
        _print_stack_gate(stack)
    exit_unless(stack.get("ready_to_merge"))


def _pr_gate_verdict(res: dict[str, Any]) -> str:
    if res["ready_to_merge"]:
        return "READY"
    category = res.get("blocker_category")
    return f"BLOCKED ({category})" if category else "BLOCKED"


def _overlap_waived_suffix(drift: dict[str, Any]) -> str:
    return " overlap_waived=True" if drift.get("overlap_waived") else ""


def _generated_overlap_note(drift: dict[str, Any]) -> Optional[str]:
    generated = drift.get("generated_overlapping_files") or []
    if generated:
        only = "generated only" if drift.get("generated_only_overlap") else "mixed with hand-authored files"
        return f"  Generated overlap ({only}; rebuild after rebase): " + ", ".join(str(f) for f in generated[:10])
    if drift.get("has_overlap") and drift.get("generated_attr_checked") is False:
        return "  Generated overlap: linguist-generated lookup failed; overlap is not waived"
    return None


def print_pr_gate_signals(res: dict[str, Any]) -> None:
    if res.get("approval_gates"):
        print(f"  Approval gates: {', '.join(res['approval_gates'])}")
    if res.get("review_automation_running"):
        print(f"  Review automation running: {', '.join(res.get('pending_review_automations') or [])}")
    if res.get("checks", {}).get("failed") and res.get("had_previous_passing_ci"):
        print("  Flake signal: an earlier commit on this PR had passing CI (rerun failed jobs once)")
    drift = res.get("trunk_drift")
    if isinstance(drift, dict):
        print(
            f"  Trunk drift: policy={drift.get('policy')} rebase_required={bool(drift.get('rebase_required'))}"
            f" ahead={drift.get('trunk_commits_ahead')}" + _overlap_waived_suffix(drift)
        )
        note = _generated_overlap_note(drift)
        if note:
            print(note)
    cont = res.get("patch_continuity")
    if isinstance(cont, dict):
        print(f"  Patch continuity: continuous={bool(cont.get('continuous'))} ({cont.get('reason') or cont.get('error')})")


def _print_pr_gate(res: dict[str, Any]) -> None:
    if not res.get("ok"):
        print(f"Error: {res.get('error')}")
        sys.exit(1)
    print(f"{_pr_gate_verdict(res)}: {res['repo']}#{res['change_id']} ({res['state']}, head={str(res['head_sha'])[:10]})")
    print(f"  Checks: passed={len(res['checks']['passed'])} failed={len(res['checks']['failed'])} pending={len(res['checks']['pending'])}")
    print(
        f"  Review: decision={res.get('review_decision') or 'NONE'} "
        f"unresolved_threads={len(res.get('unresolved_threads') or [])}"
    )
    print_pr_gate_signals(res)
    for b in res["blockers"]:
        print(f"  Blocker: {b}")


def handle_change_gate(args: Any, as_json: bool, plugin_dir: Path) -> None:
    if getattr(args, "stack", None):
        _handle_stack_gate(args, as_json)
        return
    if args.change_id is None:
        emit_error_and_exit("pass a change_id or --stack 12,13,14", as_json, stream=sys.stdout)
    try:
        res = inspect_change_gate(
            args.repo, args.change_id, verified_head_sha=args.verified_sha, fetch=bool(args.fetch),
            **cli_trail_context(),
        )
    except (RepoNotFoundError, ValueError) as exc:
        emit_error_and_exit(exc, as_json, stream=sys.stdout)
    if as_json:
        emit_json(res)
    else:
        _print_pr_gate(res)
    exit_unless(res.get("ready_to_merge"))


def build_restack_parser(p: Any) -> Any:
    p.add_argument("repo", help="Repository slug or 'owner/repo'.")
    p.add_argument("change_id", type=int, nargs="?", default=None,
                   help="Child change number (omit to restack all children).")
    p.add_argument("--parent-change", dest="parent_change", type=int, default=None,
                   help="Parent change number whose head was the old base.")
    p.add_argument("--from-branch", default=None, help="Restack all open Changes targeting this branch.")
    p.add_argument("--new-base", default=None, help="New base branch (default: parent's base or the Repository default).")
    p.add_argument("--old-base-sha", default=None, help="Commit the Change was stacked on (overrides --parent-change).")
    p.add_argument("--verified-sha", default=None, help="HEAD the existing verdict was given on.")
    p.add_argument("--no-push", action="store_true", help="Do not push the rebased head.")
    p.add_argument("--no-retarget", action="store_true", help="Do not retarget the Change base on its forge.")
    p.add_argument("--dry-run", action="store_true", help="Rebase and compare patch-ids only; no push/retarget.")
    return p


def _run_restack(args: Any) -> dict[str, Any]:
    common = {
        "new_base": args.new_base,
        "old_base_sha": args.old_base_sha,
        "verified_head_sha": args.verified_sha,
        "push": not args.no_push,
        "retarget": not args.no_retarget,
        "dry_run": bool(args.dry_run),
        "actor": "cli",
    }
    if args.change_id is not None:
        return restack_pr(args.repo, args.change_id, parent_pr=args.parent_change, **common)
    if args.parent_change is None and not args.from_branch:
        raise ValueError("pass a change_id, --parent-change, or --from-branch")
    return restack_stack(args.repo, parent_pr=args.parent_change, from_branch=args.from_branch, **common)


def _print_restack(res: dict[str, Any]) -> None:
    if "results" not in res:
        print_restack_one(res)
        return
    print(f"Restack children of {res.get('from_branch')} -> {res.get('new_base') or '(default)'}: {len(res['results'])} change(s)")
    if res.get("error"):
        print(f"  Error: {res['error']}")
    for item in res["results"]:
        print_restack_one(item)


def handle_restack(args: Any, as_json: bool, plugin_dir: Path) -> None:
    try:
        res = _run_restack(args)
    except (RepoNotFoundError, ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        _print_restack(res)
    exit_unless(res.get("ok"))


def build_publish_change_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository slug or 'owner/repo'.")
    p.add_argument("branch", help="Local feature branch to publish.")
    p.add_argument("--expected-head-sha", required=True, help="Full commit SHA local verification passed on.")
    p.add_argument("--title", required=True, help="Single-line Change title.")
    body_group = p.add_mutually_exclusive_group()
    body_group.add_argument("--body", default=None, help="Change body text.")
    body_group.add_argument("--body-file", default=None,
                            help="UTF-8 Change body file, relative to the registered repository checkout (a regular, "
                                 "non-hidden, non-symlink file inside it).")
    p.add_argument("--base", dest="base_branch", default=None, help="Change base branch (default: the Repository default).")
    p.add_argument("--draft", action="store_true", help="Open the Change as a draft.")
    p.add_argument("--remote", default="origin", help="Git remote to push to (default: origin).")
    p.add_argument("--workstream", default=None, help="Workstream for the Decision Trail.")
    p.add_argument("--card-id", default=None, help="Kanban Card id for the Decision Trail.")
    return p


def print_publish(res: dict[str, Any]) -> None:
    if res.get("published"):
        state = "draft " if res.get("draft") else ""
        print(f"Published {state}change {res['repo']}#{res['change_id']}: {res['url'] or '(no URL)'}")
        print(f"  {res['branch']} -> {res['base_branch']} at {res['head_sha']}")
        return
    label = "Refused" if res.get("refused") else "Error"
    print(f"{label}: {res.get('error')}", file=sys.stderr)
    print(f"  pushed={bool(res.get('pushed'))} created={bool(res.get('created'))}", file=sys.stderr)


def build_land_change_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository slug or 'owner/repo'.")
    p.add_argument("change_id", help="Change id: PR / MR number, or the branch on a local-forge Repository.")
    p.add_argument("--expected-head-sha", required=True, help="Full commit SHA the Code Check and Behavior Check passed on.")
    p.add_argument("--method", choices=list(LAND_METHODS), default=None,
                   help="Merge method (default: the Repository's merge_method, then settings.default_merge_method); "
                        "fast-forward (ff-only) lands only a local-forge branch.")
    p.add_argument("--keep-branch", action="store_true", help="Keep the head branch after landing.")
    p.add_argument("--allow-patch-continuity", action="store_true",
                   help="Accept a live head whose `git patch-id --stable` matches the verified patch.")
    p.add_argument("--allow-stacked-merge", action="store_true", help="Land a stacked Change into its parent branch.")
    p.add_argument("--fetch", action="store_true", help="Fetch base/head into the registered checkout first.")
    p.add_argument("--workstream", default=None, help="Workstream for the Decision Trail.")
    p.add_argument("--card-id", default=None, help="Kanban Card id for the Decision Trail.")
    return p


def print_land(res: dict[str, Any], repo: str, change_id: Any) -> None:
    if res.get("merged") or res.get("queued"):
        state = "Landed" if res.get("merged") else "Queued"
        print(f"{state} {repo}#{change_id} at {res.get('head_sha')} ({res.get('method')})")
        return
    print(f"Refused: {res.get('error')}", file=sys.stderr)


def build_countersign_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository slug or 'owner/repo'.")
    p.add_argument("change_id", help="Change id: PR / MR number, or the branch on a local-forge Repository (with "
                                     "--specialist, also an unpublished branch on any forge).")
    p.add_argument("--expected-head-sha", default=None, help="Full commit SHA the rejected round ran on.")
    p.add_argument("--card", dest="cards", action="append", default=[],
                   help="A rejected / inconclusive Code Check or Behavior Check card id (repeat for each).")
    p.add_argument("--panel", default=None, help="The rejecting / inconclusive Verification Panel id.")
    p.add_argument("--specialist", dest="specialists", action="append", default=[],
                   help="A failing required specialist reviewer id (repeat for each; excludes --card / --panel).")
    p.add_argument("--policy-revision", default=None,
                   help="With --specialist: the required_policy_revision the failing round was reviewed under.")
    p.add_argument("--base-branch", default=None, help="With --specialist: the expected target base branch.")
    p.add_argument("--revoke", default=None, metavar="DECISION_ID", help="Revoke this active countersign instead.")
    p.add_argument("--why", default=None, help="Required owner rationale recorded in the Decision Trail.")
    p.add_argument("--confirm", action="store_true", help="Required: confirm you accept the rejected round's risk.")
    p.add_argument("--workstream", default=None, help="Workstream of the failing cards (needed when they span several).")
    return p


def countersign_preflight(args: Any) -> Optional[str]:
    if not args.confirm:
        return "countersign needs --confirm (an explicit owner acceptance of the rejected round)"
    if not isinstance(args.why, str) or not args.why.strip():
        return "countersign needs a non-empty --why rationale"
    if args.revoke is not None:
        if args.cards or args.panel is not None or args.expected_head_sha is not None or _specialist_args(args):
            return ("--revoke takes only --why and --confirm (no --card, --panel, --specialist, --policy-revision, "
                    "--base-branch or --expected-head-sha)")
        return None
    if args.expected_head_sha is None:
        return "countersign needs --expected-head-sha"
    if _specialist_args(args):
        if args.cards or args.panel is not None:
            return "--specialist excludes --card and --panel (a specialist countersign never covers a built-in check)"
        if not args.specialists or args.policy_revision is None:
            return "a specialist countersign needs the failing --specialist id(s) and --policy-revision"
        return None
    if not args.cards and args.panel is None:
        return "countersign needs the failing --card id(s) and / or the failing --panel id"
    return None


def _specialist_args(args: Any) -> bool:
    return bool(args.specialists) or args.policy_revision is not None or args.base_branch is not None


def print_countersign(res: dict[str, Any]) -> None:
    if res.get("revoked"):
        row = res["revoked"]
        print(f"Revoked countersign {row.get('supersedes_id')} ({row.get('id')})")
        return
    row = res["countersign"]
    ev = row.get("evidence") or {}
    how = " (already countersigned)" if res.get("already_countersigned") else ""
    print(f"Countersigned {ev.get('repo')}#{ev.get('change_id')} at {ev.get('head_sha')}: {row.get('id')}{how}")
    if res.get("reconciled"):
        print(f"  Reconciled the out-of-band merge: land_change {res['reconciled'].get('land_change_id')}")


def build_close_change_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository slug or 'owner/repo'.")
    p.add_argument("change_id", type=int, help="Change number to close.")
    p.add_argument("--reason", choices=CLOSE_CHANGE_REASONS, default="abandoned",
                   help="Why the Change closes (default: abandoned).")
    p.add_argument("--superseded-by", dest="superseded_by", type=int, default=None,
                   help="Replacement change number (only with --reason superseded).")
    p.add_argument("--delete-branch", action="store_true", help="Delete the Change's head branch when closing it.")
    p.add_argument("--archive-workstream", action="store_true",
                   help="Archive every Card of the Change's Workstream, not only the Cards targeting this Change.")
    p.add_argument("--workstream", default=None, help="Workstream (default: inferred from kanban.db).")
    p.add_argument("--card-id", default=None, help="Kanban Card id for the Decision Trail.")
    p.add_argument("--why", default=None, help="Rationale recorded in the Decision Trail.")
    return p


def _print_close_change(res: dict[str, Any]) -> None:
    if res.get("ok"):
        how = "already closed" if res.get("pr_already_closed") else "closed"
        print(f"Change {res['repo']}#{res['pr_number']} {how} ({res['reason']}); archived {res['archived_count']} Card(s)")
        return
    label = "Refused" if res.get("refused") else "Error"
    print(f"{label}: {res.get('error')}", file=sys.stderr)
    if res.get("running_card_ids"):
        print(f"  running: {', '.join(res['running_card_ids'])}", file=sys.stderr)


def handle_close_change(args: Any, as_json: bool, plugin_dir: Path) -> None:
    res = close_pr(
        args.repo,
        args.change_id,
        reason=args.reason,
        superseded_by_pr=args.superseded_by,
        delete_branch=bool(args.delete_branch),
        archive_workstream=bool(args.archive_workstream),
        workstream=args.workstream,
        card_id=args.card_id,
        why=args.why,
        actor="cli",
    )
    if as_json:
        emit_json(res)
    else:
        _print_close_change(res)
    exit_unless(res.get("ok"))


def build_archive_parser(p: Any) -> Any:
    p.add_argument("workstream", help="Workstream to archive.")
    p.add_argument("--repo", default=None, help="Repository slug or 'owner/repo' for the Decision Trail.")
    p.add_argument("--why", default=None, help="Rationale recorded in the Decision Trail.")
    return p


def _print_archive(res: dict[str, Any]) -> None:
    if res.get("ok"):
        if res.get("already_archived"):
            print(f"Workstream {res['workstream']} is already archived.")
        else:
            print(f"Archived {res['archived_count']} Card(s) in Workstream {res['workstream']}.")
        return
    label = "Refused" if res.get("refused") else "Error"
    print(f"{label}: {res.get('error')}", file=sys.stderr)


def handle_archive(args: Any, as_json: bool, plugin_dir: Path) -> None:
    res = archive_workstream(args.workstream, why=args.why, repo_spec=args.repo, actor="cli")
    if as_json:
        emit_json(res)
    else:
        _print_archive(res)
    exit_unless(res.get("ok"))


def build_done_parser(p: Any) -> Any:
    p.add_argument("workstream", help="Workstream to mark Done.")
    p.add_argument("--why", default=None, help="Rationale recorded in the Decision Trail.")
    return p


def handle_done(args: Any, as_json: bool, plugin_dir: Path) -> None:
    res = mark_workstream_done(args.workstream, why=args.why, actor="cli")
    if as_json:
        emit_json(res)
    elif res.get("ok"):
        print(f"Workstream {res['workstream']} is {'already ' if res['already_done'] else 'marked '}Done.")
    else:
        print(f"{'Refused' if res.get('refused') else 'Error'}: {res.get('error')}", file=sys.stderr)
    exit_unless(res.get("ok"))


def build_worktrees_parser(p: Any) -> Any:
    p.add_argument("repo", nargs="?", default=None, help="Repository slug, 'owner/repo', or local path (default: all registered).")
    p.add_argument("--base", default=None, help="Base ref for merged detection (default: origin/<default_branch>).")
    p.add_argument(
        "--prune-safe",
        action="store_true",
        help="Remove ONLY worktrees in the 'safe' bucket; held/review worktrees are never touched.",
    )
    p.add_argument(
        "--strip-regenerable",
        action="store_true",
        help="Remove only regenerable ignored entries (node_modules/, __pycache__/, ...) from linked worktrees that "
        "are not the registered checkout, not locked and not owned by an active Kanban card.",
    )
    p.add_argument("--dry-run", action="store_true", help="--strip-regenerable: list what would be removed.")
    return p


def _worktrees_mode(args: Any) -> str:
    """``audit`` / ``prune`` / ``strip``; `ValueError` for a combination that could surprise (fail closed)."""
    prune, strip = bool(getattr(args, "prune_safe", False)), bool(getattr(args, "strip_regenerable", False))
    if prune and strip:
        raise ValueError("--strip-regenerable cannot be combined with --prune-safe")
    if getattr(args, "dry_run", False) and not strip:
        raise ValueError("--dry-run only applies to --strip-regenerable")
    return "strip" if strip else ("prune" if prune else "audit")


def handle_worktrees(args: Any, as_json: bool, plugin_dir: Path) -> None:
    try:
        mode = _worktrees_mode(args)
        if mode == "strip":
            res = strip_regenerable_worktrees(args.repo, dry_run=bool(args.dry_run))
        else:
            res = (prune_safe_worktrees if mode == "prune" else audit_worktrees)(args.repo, base_ref=args.base)
    except (RepoNotFoundError, ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        {"strip": _print_strip, "prune": print_prune, "audit": print_audit}[mode](res)
    exit_unless(res.get("ok"))


def _print_strip(res: dict[str, Any]) -> None:
    verb = "Would strip" if res["dry_run"] else "Stripped"
    for item in res["stripped"]:
        print(f"{verb:<11} {item['path']}: {item['entry']} ({human_size(item['bytes'])})")
    for item in res["skipped"]:
        print(f"Skipped     {item['path']} [{item['reason']}]")
    for item in res["errors"]:
        print(f"Error       {item['path']}: {item.get('entry') or ''} {item['error']}")
    for err in res["kanban_errors"]:
        print(f"Kanban      {err}")
    print(f"\n{'Reclaimable' if res['dry_run'] else 'Reclaimed'}: {res['reclaimed_human']} ({SIZE_NOTE})")


# --- owner pause / resume ---------------------------------------------------------------------------------------


def build_pause_resume_parser(p: Any, workstream_help: str) -> Any:
    """The owner pause / resume arguments: one Workstream and an optional recorded rationale."""
    p.add_argument("workstream", help=workstream_help)
    p.add_argument("--why", default=None, help="Optional rationale recorded in the Decision Trail.")
    return p


def _ids(items: Any) -> str:
    return ", ".join(str(i.get("card_id") if isinstance(i, dict) else i) for i in items or []) or "none"


def _print_pause(res: dict[str, Any]) -> None:
    head = "already paused" if res.get("already_paused") else "paused"
    print(f"Workstream {res['workstream']} {head} (decision {res['decision_id']}).")
    print(f"  still running: {_ids(res.get('running'))}")
    print(f"  held: {_ids(res.get('held'))}")
    print(f"  waiting for your decision: {_count(res.get('pending_decisions'))}")
    sent = res.get("forge_operations") or []
    print(f"  already sent to the forge: {len(sent)}")
    for op in sent:
        print(f"    {op.get('kind')} {op.get('url') or ''} (card {op.get('card_id') or '-'})".rstrip())
    if sent:
        print("  Factonio cannot recall what was already sent.")
    print(f"  Not held: a Card Hermes restarts after its worker crashes, or one a running worker creates directly "
          f"with Hermes; run `hermes factonio pause {res['workstream']}` again to hold them.")
    print("  Known limit: a Hermes `unblock_task` run outside Factonio on a Card that was running at the pause can let "
          "it start while paused (Factonio adds no claim-time hook); let `resume` unblock it.")


def _print_resume(res: dict[str, Any]) -> None:
    head = "was already resumed; nothing else was started" if res.get("already_resumed") else "resumed"
    print(f"Workstream {res['workstream']} {head} (decision {res.get('decision_id') or '-'}). No approval was given.")
    print(f"  released: {_ids(res.get('released'))}")
    print(f"  not run (out of date): {_ids(res.get('invalidated'))}")
    print(f"  started: {_ids(res.get('started'))}")
    print(f"  unblocked: {_ids(res.get('unblocked'))}")
    print(f"  waiting for your decision: {_count(res.get('pending_decisions'))}")
    for step in res.get("next_steps") or []:
        print(f"  next: {step}")
    for warning in res.get("warnings") or []:
        print(f"  warning: after the release, {warning.get('read')} failed: {warning.get('error')}")


def _emit(res: dict[str, Any], as_json: bool, printer: Any) -> None:
    if as_json:
        emit_json(res)
    elif res.get("ok"):
        printer(res)
    else:
        print(f"Refused: {res.get('error')}", file=sys.stderr)
    exit_unless(res.get("ok"))


def handle_pause(args: Any, as_json: bool, plugin_dir: Path) -> None:
    _emit(pause_workstream(args.workstream, why=args.why, actor="cli"), as_json, _print_pause)


def handle_resume(args: Any, as_json: bool, plugin_dir: Path) -> None:
    _emit(resume_workstream(args.workstream, why=args.why, actor="cli"), as_json, _print_resume)
