"""Operator commands (`init`, `cache`, `trail`, `metrics`, `issues`, `eval`, `doctor`,
`arena`, `telemetry`): argument builders, handlers and printers."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from ..arena.arena import ARENA_TARGETS, evaluate_arena, spawn_arena
from ..evals.eval_skills import add_eval_arguments, run_eval_cli
from ..repos.cache_gc import SELECTORS as CACHE_SELECTORS, cache_status, prune_caches
from ..metrics import RANGE_SECONDS, capture_metrics_snapshot, compute_metrics, default_kanban_db_path
from ..repos import RepoNotFoundError
from ..runtime.otlp_sinks import WorkstreamExport, export_traces_url, export_workstreams, write_export_file
from ..trail import (
    RECALL_DEFAULT_LIMIT,
    audit_trail_evidence,
    recall_decisions,
    render_recall_markdown,
    render_recall_text,
    render_trail_audit_markdown,
    render_trail_audit_text,
    metrics_history_payload,
    render_metric_snapshots_text,
    render_trail_text,
)
from ..foundation.vocabulary import StateUnknown, canonical_glossary_phase
from .commands_common import bound, emit_error_and_exit, emit_json, exit_unless


def _rate(value: Any) -> str:
    return "-" if value is None else f"{float(value) * 100:.1f}%"


def _print_metrics(m: dict[str, Any]) -> None:
    t, v, rw, esc = m["totals"], m["verification"], m["rework"], m["escapes"]
    print(f"Factonio metrics (range={m['range']}" + (f", workstream={m['workstream']}" if m.get("workstream") else "") + ")")
    print(
        f"  Cards: total={t['cards']} done={t['done']} running={t['running']} blocked={t['blocked']}"
        f" triage={t['triage']} | workstreams={t['workstreams']}"
    )
    for label, key in (("Code Check", "code"), ("Behavior Check", "behavior")):
        b = v[key]
        mechanical_checks = f" mechanical_only={b['mechanical_only']}" if b.get("mechanical_only") else ""
        print(f"  {label}: pass={b['pass']} reject={b['reject']} inconclusive={b['inconclusive']} "
              f"pass_rate={_rate(b['pass_rate'])}{mechanical_checks}")
    print(
        f"  Rework: cards_with_rework={rw['cards_with_rework']} avg_runs={rw['avg_runs_per_build_card'] or '-'}"
        f" first_pass_rate={_rate(rw.get('first_pass_rate'))}"
    )
    print(f"  Escapes: {esc['count']}/{esc['verified_total']} escape_rate={_rate(esc['escape_rate'])}")
    for phase, info in m["phases"].items():
        med = "-" if info["median_seconds"] is None else f"{info['median_seconds']:.0f}s"
        print(f"  Phase {canonical_glossary_phase(phase):<15} count={info['count']} done={info['done']} median={med}")
    vp = m.get("verification_panels") or {}
    if vp:
        print(
            f"  Panels: total={vp['total']} pass={vp['pass']} reject={vp['reject']} inconclusive={vp['inconclusive']}"
            f" pending={vp['pending']} disagreements={vp['disagreements']}"
        )
    h = m.get("history") or {}
    print(f"  History: {h.get('snapshot_count', 0)} snapshot(s), latest={h.get('latest_ts') or '-'}")


def _print_history(payload: dict[str, Any]) -> None:
    s = payload["summary"]
    by_source = " ".join(f"{k}={v}" for k, v in s["by_source"].items()) or "-"
    print(f"Metric snapshots: total={s['total']} (showing {len(payload['snapshots'])}) sources: {by_source}")
    print(render_metric_snapshots_text(payload["snapshots"]))


def _metrics_history_or_fail(args: Any, as_json: bool) -> dict[str, Any]:
    try:
        return metrics_history_payload(
            workstream=args.workstream,
            repo=args.repo,
            source=args.source,
            since=args.since if args.since is not None else args.range_key,
            limit=args.limit,
        )
    except ValueError as exc:
        emit_error_and_exit(str(exc), as_json)
    except (sqlite3.Error, OSError) as exc:
        emit_error_and_exit(f"trail.db metric history unavailable: {exc}", as_json)


def _capture_manual_snapshot(args: Any, as_json: bool) -> dict[str, Any]:
    snapshot = capture_metrics_snapshot(
        source="manual",
        range_key=args.range_key or "all",
        repo_slug=args.repo,
        workstream=args.workstream,
        extra={"trigger": "cli"},
        lock_budget_s=None,
    )
    if snapshot is None:
        emit_error_and_exit("could not capture a metrics snapshot (trail.db unavailable; see logs)", as_json)
    return snapshot


def _emit_metrics_history(args: Any, as_json: bool, snapshot: Optional[dict[str, Any]]) -> None:
    payload = _metrics_history_or_fail(args, as_json)
    if snapshot is not None:
        payload = {"snapshot": snapshot, **payload}
    if as_json:
        emit_json(payload)
        return
    if snapshot is not None:
        print(f"Captured metric snapshot {snapshot['id']} at {snapshot['ts']}")
    _print_history(payload)


def _emit_metrics_snapshot(snapshot: dict[str, Any], as_json: bool) -> None:
    if as_json:
        emit_json({"ok": True, "snapshot": snapshot})
        return
    print(f"Captured metric snapshot {snapshot['id']} at {snapshot['ts']} (source=manual, range={snapshot['range_key']})")
    print(render_metric_snapshots_text([snapshot]))


def handle_metrics(args: Any, as_json: bool, plugin_dir: Path) -> None:
    """`hermes factonio metrics`: live KPIs, `--snapshot` capture, and/or `--history` time series."""
    if not 1 <= int(args.limit) <= 1000:
        emit_error_and_exit("--limit must be between 1 and 1000", as_json)
    snapshot = _capture_manual_snapshot(args, as_json) if args.snapshot else None
    if args.history:
        _emit_metrics_history(args, as_json, snapshot)
        return
    if snapshot is not None:
        _emit_metrics_snapshot(snapshot, as_json)
        return
    metrics = compute_metrics(default_kanban_db_path(), range_key=args.range_key or "30d", workstream=args.workstream)
    if as_json:
        emit_json(metrics)
    else:
        _print_metrics(metrics)


def _print_arena(action: str, res: dict[str, Any]) -> None:
    if action == "spawn":
        judge = res.get("judge") or {}
        print(f"Spawned arena {res['arena_id']} ({res['target']}) in workstream {res['workstream']} for {res['repo']}")
        for cand in res["candidates"]:
            print(f"  candidate {cand['slot']:<16} {cand['task_id']}  {cand['label']} [{cand.get('vendor') or 'unknown'}]")
        if res.get("judge_task_id"):
            cross = "cross-vendor" if judge.get("cross_vendor") else "NOT cross-vendor"
            print(f"  judge     {res['judge_task_id']}  {judge.get('label') or '(profile default)'} ({cross})")
        else:
            print("  judge     (not spawned; run `hermes factonio arena status --arena-id ... --spawn-judge`)")
    else:
        print(f"{str(res['status']).upper()}: arena {res['arena_id']} ({res['target']}, workstream {res['workstream']})")
        for cand in res["candidates"]:
            art = cand["artifact"]
            size = f"{art['size_bytes']}B" if art["exists"] else "missing"
            print(f"  candidate {cand['slot']:<16} {cand['task_id']}  {cand['status']:<8} artifact={size}")
        judge = res.get("judge")
        print(f"  judge     {judge['task_id']}  {judge['status']}" if judge else "  judge     (none)")
        print(
            f"  ready_for_synthesis={res['ready_for_synthesis']} synthesized={res['synthesized']}"
            f" canonical_artifact_exists={res['canonical_artifact_exists']}"
        )
    for note in res.get("advisories") or []:
        print(f"  Advisory: {note}")


def _run_arena(args: Any) -> dict[str, Any]:
    if args.action == "spawn":
        if not args.repo or not args.request:
            raise ValueError("arena spawn needs a repo and --request")
        return spawn_arena(
            args.repo,
            args.workstream,
            args.request,
            target=args.target,
            title=args.title,
            candidate_models=args.candidates,
            judge_model=args.judge_model,
            auto_judge=not args.no_judge,
            strict_cross_vendor=bool(args.strict_cross_vendor),
            parents=args.parents,
        )
    return evaluate_arena(
        arena_id=args.arena_id,
        workstream=args.workstream,
        spawn_judge=bool(args.spawn_judge),
        judge_model=args.judge_model,
        strict_cross_vendor=bool(args.strict_cross_vendor),
    )


def handle_arena(args: Any, as_json: bool, plugin_dir: Path) -> None:
    """`hermes factonio arena {spawn|status}`: exit 1 on a fail-closed spawn or an unknown arena."""
    try:
        res = _run_arena(args)
    except StateUnknown:
        raise  # rendered by `handle_cli`, like every command's state_unknown refusal
    except (ValueError, OSError) as exc:
        res = {"ok": False, "error": str(exc)}
    if as_json:
        emit_json({"action": args.action, **res})
    elif not res.get("ok"):
        print(f"Error: {res.get('error')}", file=sys.stderr)
    else:
        _print_arena(args.action, res)
    exit_unless(res.get("ok"))


def print_issue_triage(res: dict[str, Any]) -> None:
    summary = res["summary"]
    counts = ", ".join(f"{k}={v}" for k, v in summary["counts"].items() if v)
    print(f"Issue intake for {res['repo']} (read-only): {summary['total']} issue(s){': ' + counts if counts else ''}")
    for item in res["issues"]:
        flag = " [STOP THE LINE]" if item["stop_the_line"] else ""
        print(f"  #{item['number']} {item['disposition']}{flag} (untrusted title: {item['title']!r})")
        print(f"      next: {item['next_action']}")
        for pr in item["dedup"]["linked_prs"]:
            print(f"      linked PR #{pr['number']} head={str(pr.get('head_sha') or '?')[:12]}")
        for dup in item["dedup"]["duplicate_of"]:
            print(f"      duplicate of #{dup['number']} ({dup['reason']})")
        env = item.get("environment") or {}
        if env.get("matched_features"):
            print("      .factonio/ features: " + ", ".join(f["id"] for f in env["matched_features"]))
        signals = item["untrusted_issue"]["injection_signals"]
        if signals:
            print("      untrusted-text signals (ignored): " + ", ".join(signals))
    if summary.get("stop_the_line_outside_filter"):
        print("Stop-the-line issues outside --label filter (included): "
              + ", ".join(f"#{n}" for n in summary["stop_the_line_outside_filter"]))
    if res.get("issues_truncated"):
        print("WARNING: open issues exceeded the enumeration safety cap; automation is blocked for every issue.")
    if res.get("pr_dedup_truncated"):
        why = res.get("pr_dedup_reason") or "open pull requests exceeded the enumeration safety cap"
        print(f"WARNING: {why}; automation is blocked for every issue.")
    if res.get("trail_decision_id"):
        print(f"Logged issue_intake_triage to trail.db ({res['trail_decision_id']}).")


def build_init_parser(p: Any) -> Any:
    p.add_argument("--apply-config", action="store_true", help="Apply recommended root kanban config keys.")
    p.add_argument("--force", action="store_true", help="Overwrite the factonio worker SOUL.md.")
    p.add_argument("--workers", type=int, default=None, help="Set max concurrent workers (default: 4).")
    p.add_argument(
        "--force-link",
        action="store_true",
        help="Point the worker plugins/factonio link at this checkout even if it is an ephemeral worktree/workspace.",
    )
    return p


def print_init(res: dict[str, Any]) -> None:
    state = "Created" if res["created"] else "Updated"
    print(f"{state} dedicated profile '{res['profile']}' at {res['profile_dir']}")
    link = res["plugin_link"]
    print(f"  Plugin link: {link['action']} -> {link['target'] or '(not linked)'}")
    for warning in res.get("warnings") or []:
        print(f"  Warning: {warning}")
    if res["worker_config"]["changed"]:
        print(f"  Worker config updated: {', '.join(res['worker_config']['changed'])}")
    pending = res["root_config"]["pending"]
    if pending and not res["root_config"]["applied"]:
        print("  Recommended root config.yaml updates (re-run with --apply-config to apply):")
        for k, v in pending.items():
            print(f"    {k}: {v['current']!r} -> {v['recommended']!r}")
    elif res["root_config"]["applied"]:
        print(f"  Applied root config: {', '.join(res['root_config']['applied'])}")


def build_cache_parser(p: Any) -> Any:
    p.add_argument("action", choices=["status", "prune"], help="Cache action.")
    p.add_argument("repo", nargs="?", default=None,
                   help="Registered Repository slug or 'owner/repo' (default: every registered Repository).")
    p.add_argument("--deps", action="store_true", help="prune: the Repositories' dependency snapshots (deps/).")
    p.add_argument("--orphans", action="store_true",
                   help="prune: cache roots of no registered Repository and leftover .trash-* entries (global).")
    p.add_argument("--work", action="store_true",
                   help="prune: stale throwaway checkouts and mv-slots of no registered Repository (global).")
    p.add_argument("--tool-caches", action="store_true",
                   help="prune: the Repositories' cache_env tool cache directories.")
    p.add_argument("--dry-run", action="store_true", help="prune: report what would be removed; change nothing.")
    return p


def handle_cache(args: Any, as_json: bool, plugin_dir: Path) -> None:
    selectors = [s for s in CACHE_SELECTORS if getattr(args, s, False)]
    if args.action == "prune" and not selectors:
        message = "cache prune needs at least one of --deps, --orphans, --work, --tool-caches"
        print(json.dumps({"ok": False, "error": message}) if as_json else f"Error: {message}",
              file=sys.stdout if as_json else sys.stderr)
        sys.exit(2)
    try:
        res = cache_status(args.repo) if args.action == "status" else \
            prune_caches(args.repo, selectors, dry_run=bool(args.dry_run))
    except (RepoNotFoundError, ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        (_print_cache_status if args.action == "status" else _print_cache_prune)(res)
    exit_unless(res.get("ok"))


def _size_label(item: dict[str, Any]) -> str:
    return bound(item.get("exact", True)) + str(item["human"])


def _print_cache_status(res: dict[str, Any]) -> None:
    for name in ("caches", "work"):
        area = res[name]
        print(f"{name}/: " + ("usable" if area["usable"] else f"REFUSED ({area['error']})"))
    for repo in res["repos"]:
        root = repo["cache_root"]
        state = "in use" if root["in_use"] else ("usable" if root["usable"] else ("unusable" if root["exists"]
                                                                                  else "absent"))
        print(f"{repo['slug']}: cache root {root['id']} ({state})")
        for env in repo["cache_env"]:
            print(f"  {env['name']:<20} {_size_label(env):>12}  {', '.join(env['keys']) or '-'}")
        deps = repo["deps"]
        print(f"  deps: {deps['count']} snapshot(s), {deps['human']}, last used {deps['last_used'] or '-'}")
        slots = repo["busy_slots"]
        print(f"  busy slots: cache {slots['cache'] or '-'}, mv {slots['mv'] or '-'}")
    for item in res["caches"]["orphans"]:
        print(f"orphan cache root {item['name']} {_size_label(item)}" + (" [busy]" if item["busy"] else ""))
    for item in res["work"]["stale"]:
        print(f"stale work/{item['name']} {_size_label(item)}")
    print(f"Note: {res['note']}")


def _print_cache_prune(res: dict[str, Any]) -> None:
    verb = "Would remove" if res["dry_run"] else "Removed"
    for item in res["removed"]:
        print(f"{verb:<12} {item['kind']} {item['repo'] or '-'} {item['name']} ({_size_label(item)})")
    for item in res["busy"]:
        print(f"{'Busy':<12} {item['kind']} {item['repo'] or '-'} {item['name']} (kept)")
    for item in res["errors"]:
        print(f"{'Error':<12} {item['kind']} {item['repo'] or '-'} {item['name']}: {item['error']}")
    print(f"\n{'Reclaimable' if res['dry_run'] else 'Reclaimed'}: {bound(res['reclaimed_exact'])}"
          f"{res['reclaimed_human']} (logical bytes)")


_TRAIL_PHASE_HELP = (
    "Filter by Phase (define, design, build, verify, verify-code, verify-behavior, gate, merge, escape, ...); "
    "legacy implement / verify-diff / verify-blackbox rows match their canonical name."
)


def build_trail_parser(p: Any) -> Any:
    p.add_argument("--workstream", default=None, help="Filter by Workstream.")
    p.add_argument("--repo", default=None, help="Filter by Repository slug or 'owner/repo'.")
    p.add_argument("--phase", default=None, help=_TRAIL_PHASE_HELP)
    p.add_argument("--card", dest="card_id", default=None, help="Filter by Kanban Card id.")
    p.add_argument(
        "--limit", type=int, default=None, help="Max decisions to show, newest first (default: 50; --recall: 12)."
    )
    p.add_argument("--markdown", action="store_true", help="Render a Markdown table (for PRs, retros, handoffs).")
    p.add_argument(
        "--audit",
        action="store_true",
        help="Read-only pre-handoff evidence audit over every matching active decision "
        "(exit 0 when clean, 1 when findings exist).",
    )
    p.add_argument(
        "--recall",
        action="store_true",
        help="Read-only cross-workstream recall: prior escapes, superseded dead ends, rejects/blocks, "
        "and --query-relevant decisions (scope with --repo; --workstream is excluded).",
    )
    p.add_argument("--query", default=None, help="recall: free-text request to match relevant decisions.")
    # No argparse ``choices``: a choices check would consume a stray value first and mask the "unrecognized
    # arguments" error of a retired flag such as ``--tenant ws-a``; `_handle_trail` rejects any other action (exit 2).
    p.add_argument("action", nargs="?", default=None, metavar="{export-otlp}",
                   help="export-otlp: print every matching Workstream as one OTLP/JSON trace line (read-only).")
    p.add_argument("--out", default=None, metavar="PATH",
                   help="export-otlp: atomically write the JSONL to PATH (its parent must exist) instead of stdout.")
    p.add_argument("--send", action="store_true",
                   help="export-otlp: POST each line to the configured otlp_endpoint (owner only).")
    return p


def emit_rendered(data: Any, as_json: bool, markdown: bool, render_md: Callable, render_text: Callable) -> None:
    if as_json:
        emit_json(data)
    elif markdown:
        print(render_md(data), end="")
    else:
        print(render_text(data))


def handle_trail_recall(args: Any, as_json: bool) -> None:
    if getattr(args, "audit", False):
        emit_error_and_exit("--recall and --audit are mutually exclusive", as_json)
    recall = recall_decisions(
        repo=args.repo,
        query=args.query,
        exclude_workstream=args.workstream,
        limit=args.limit if args.limit is not None else RECALL_DEFAULT_LIMIT,
    )
    emit_rendered(recall, as_json, args.markdown, render_recall_markdown, render_recall_text)
    exit_unless(recall.get("ok"))


def handle_trail_audit(args: Any, as_json: bool) -> None:
    audit = audit_trail_evidence(workstream=args.workstream, repo=args.repo, phase=args.phase, card_id=args.card_id)
    emit_rendered(audit, as_json, args.markdown, render_trail_audit_markdown, render_trail_audit_text)
    exit_unless(audit.get("clean"))


def render_trail_summary_text(payload: dict[str, Any]) -> str:
    summary = payload["summary"]
    return (
        f"Decision trail: total={summary['total']} active={summary['active']} "
        f"superseded={summary['superseded']} (showing {len(payload['decisions'])})\n"
        + render_trail_text(payload["decisions"])
    )


# `trail` flags `export-otlp` rejects (exit 2): (argparse dest, flag).
NOT_EXPORT_FLAGS = (("audit", "--audit"), ("recall", "--recall"), ("query", "--query"), ("phase", "--phase"),
                     ("card_id", "--card"), ("limit", "--limit"), ("markdown", "--markdown"))


def collect_trail_export(args: Any) -> tuple[list[WorkstreamExport], Optional[str], Optional[str]]:
    """The exports, the ``--out`` path written and the ``--send`` URL; ``ValueError`` / ``OSError`` /
    ``sqlite3.Error`` before anything is written or sent (no matching Workstream, corrupt store, bad ``--out``)."""
    url = export_traces_url() if args.send else None
    exports = export_workstreams(workstream=args.workstream or None, repo=args.repo or None)
    if not exports:
        raise ValueError("no matching Workstream in trail.db or kanban.db")
    text = "".join(f"{e.line}\n" for e in exports)
    out = write_export_file(args.out, text) if args.out is not None else None
    return exports, out, url


def print_trail_export(res: dict[str, Any], exports: list[WorkstreamExport], as_json: bool) -> None:
    if as_json:
        emit_json(res)
        return
    send = res["send"]
    sent = f"Sent {send['sent']} of {len(exports)} request(s) to the OTLP endpoint." if send else ""
    if res["out"] is None:
        print("".join(f"{e.line}\n" for e in exports), end="")
        if sent:
            print(sent, file=sys.stderr)
    else:
        print(f"Exported {len(exports)} Workstream(s) ({res['spans']} spans, {res['events']} events) to "
              f"{res['out']}. {sent}".rstrip())
    if "error" in res:
        print(f"Error: {res['error']}", file=sys.stderr)


TRAIL_ACTIONS = ("export-otlp",)


def build_metrics_parser(p: Any) -> Any:
    p.add_argument(
        "--range", dest="range_key", choices=list(RANGE_SECONDS), default=None,
        help="KPI window (default 30d; --snapshot defaults to all; with --history it is the --since fallback).",
    )
    p.add_argument("--workstream", default=None, help="Filter KPIs/history by workstream; tags a --snapshot.")
    p.add_argument("--repo", default=None, help="Filter history by Repository slug or 'owner/repo'; tags a --snapshot.")
    p.add_argument("--history", action="store_true", help="Show long-term metric snapshots (oldest first).")
    p.add_argument("--snapshot", action="store_true", help="Capture a factory-wide snapshot into trail.db now.")
    p.add_argument("--source", default=None, help="history: filter by source (merge, panel_consensus, retro, manual).")
    p.add_argument("--since", default=None, help="history: 1d, 3d, 7d, 30d, 90d, all, or an ISO-8601 timestamp.")
    p.add_argument("--limit", type=int, default=100, help="history: latest N snapshots, 1..1000 (default: 100).")
    return p


def build_issues_parser(p: Any) -> Any:
    p.add_argument("repo", help="Registered Repository slug or 'owner/repo'.")
    p.add_argument("--issue", type=int, default=None, help="Triage one issue number only.")
    p.add_argument("--label", action="append", default=None, help="Only non-urgent open issues with this label (repeatable; stop-the-line issues are always included).")
    p.add_argument("--require-label", default=None, help="Opt-in label every automated issue must carry.")
    p.add_argument(
        "--allow-author", action="append", default=None, help="Login allowed regardless of association (repeatable)."
    )
    p.add_argument(
        "--allow-label", action="append", default=None, help="Maintainer label that passes the author gate (repeatable)."
    )
    p.add_argument(
        "--limit",
        type=int,
        default=30,
        help=(
            "Total issues to triage (default 30, max 100): every stop-the-line issue is always included, even "
            "beyond the limit, and the remaining slots go to the oldest non-urgent issues."
        ),
    )
    return p


def build_eval_parser(p: Any) -> Any:
    add_eval_arguments(p, json_default=argparse.SUPPRESS)
    return p


def handle_eval(args: Any, as_json: bool, plugin_dir: Path) -> None:
    code = run_eval_cli(args)
    if code:
        sys.exit(code)


def print_doctor(res: dict[str, Any]) -> None:
    for chk in res["checks"]:
        mark = "OK  " if chk["ok"] else "FAIL"
        print(f"  [{mark}] {chk['name']}: {chk['detail']}")
    if res["warnings"]:
        print("\nWarnings:")
        for w in res["warnings"]:
            print(f"  - {w}")


def build_arena_parser(p: Any) -> Any:
    p.add_argument("action", choices=["spawn", "status"], help="Arena action.")
    p.add_argument("repo", nargs="?", default=None, help="spawn: Repository slug or 'owner/repo'.")
    p.add_argument("--request", default=None, help="spawn: problem statement or design brief for every candidate.")
    p.add_argument("--target", choices=list(ARENA_TARGETS), default="define", help="spawn: define or design.")
    p.add_argument("--workstream", default=None, help="Workstream (spawn: omit to derive; status: latest arena).")
    p.add_argument("--title", default=None, help="spawn: short arena title.")
    p.add_argument(
        "--candidate",
        dest="candidates",
        action="append",
        default=None,
        help="spawn: candidate 'provider/model' (repeat; default: the configured verify_panel).",
    )
    p.add_argument("--judge-model", default=None, help="Judge 'provider/model' override.")
    p.add_argument("--no-judge", action="store_true", help="spawn: do not create the judge Card yet.")
    p.add_argument(
        "--strict-cross-vendor",
        action="store_true",
        help="Fail closed unless the judge's vendor family differs from every candidate's.",
    )
    p.add_argument("--parent", dest="parents", action="append", default=None, help="spawn: parent Card id (repeat).")
    p.add_argument("--arena-id", default=None, help="status: arena id (ar_...).")
    p.add_argument("--spawn-judge", action="store_true", help="status: create the judge Card if none exists.")
    return p


# --- telemetry -------------------------------------------------------------------------------------------------------

TELEMETRY_WRITE_FLAGS = ("export", "endpoint", "clear_endpoint", "file_path", "clear_file_path")


def build_telemetry_parser(p: Any) -> Any:
    p.add_argument("--export", default=None, metavar="off|file|http|both", help="Set otlp_export (owner only).")
    endpoint = p.add_mutually_exclusive_group()
    endpoint.add_argument("--endpoint", default=None, metavar="URL",
                          help="Set otlp_endpoint: an http(s) OTLP collector base URL (owner only).")
    endpoint.add_argument("--clear-endpoint", action="store_true", help="Unset otlp_endpoint (owner only).")
    file_path = p.add_mutually_exclusive_group()
    file_path.add_argument("--file-path", default=None, metavar="PATH",
                           help="Set otlp_file_path: an absolute JSONL file path (owner only).")
    file_path.add_argument("--clear-file-path", action="store_true",
                           help="Restore the default traces/factory-traces.jsonl file sink (owner only).")
    return p


def print_telemetry(res: dict[str, Any]) -> None:
    if res["updated"]:
        print(f"Updated {', '.join(res['updated'])}")
    export, endpoint, file = res["otlp_export"], res["otlp_endpoint"], res["otlp_file"]
    print(f"OTLP trace export: {export['effective']} ({export['source']})")
    print(f"  Endpoint: {endpoint['traces_url'] or 'not set'} ({endpoint['source']})")
    print(f"  File sink: {file['path'] or 'disabled'} ({file['source']})")
    print(f"  Active sinks: {', '.join(k for k, on in res['sinks'].items() if on) or 'none'}")
    print(f"  Auth headers: {res['auth_headers_configured']} from {' / '.join(res['auth_header_env'])}; "
          f"compression: {res['compression']}")
    for warning in res["warnings"]:
        print(f"  Warning: {warning}")
