"""Exact-HEAD Change landing (``land_change`` rows) with live readback, snapshot and trail rows, routed per forge
(GitHub ``gh``; GitLab / local through the Forge Adapter), and the facade of its siblings: exact-SHA publishing
(`publish_change`), the read-only Verify / Panel state (`publish_verify`) and the pure land-gate decisions
(`verification.land_gate`)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Optional

from ..config.config import get_repo, resolve_land_method, resolve_merge_method
from ..metrics import capture_metrics_snapshot
from ..foundation.ports import LandReq
from ..foundation.store_kanban import (
    KANBAN_WORKSTREAM_COLUMN,
    chunked_in_query,
    open_kanban_ro,
    query_local_build_title,
    query_local_verify_cards,
    resolve_kanban_db_path,
    select_list,
    table_columns,
    task_workstream,
)
from ..trail import log_decision_once, trail_writable
from ..trail.countersign import merged_landing
from ..foundation.validators import (
    is_full_sha,
    normalize_repo,
    validate_change_id,
    validate_default_branch,
    validate_full_sha,
    validate_pr_number,
)
from ..foundation.vocabulary import LAND_METHODS, scrub_loosening_hints
from .git_ops import (
    gh_call_kwargs,
    gh_repo_arg,
    repo_host,
    sync_local_default_branch,
)
from .forge import FORGE_ERRORS, entry_checkout, repo_forge, repo_forge_id, repo_identity
from .pause_gate import forge_pause_refusal
from .pr_gate import (
    enqueue_gate_hold,
    inspect_forge_gate,
    inspect_pr_gate,
    record_change_gate,
    record_gate_row,
    split_conclusions,
)
from .specialist_gate import (
    deferral_gate, land_store_health, land_store_refusal, review_applies, specialist_review,
    specialist_row_evidence,
)
from .worktrees import WorktreeCleanup, guarded_cleanup, housekeep_branch, release_local_cleanup
from ..verification.deferred_criteria import store_loss_refusal
from ..verification.land_gate import VerifyOutcome as VerifyOutcome
from ..verification.land_gate import (
    GATE_CHECKS,
    UNREAD_VERIFY,
    approval_status,
    base_refusal,
    decision_refusal,
    forge_gate_facts,
    gate_refusal,
    held_refusal,
    land_authorization,
    merge_refusal,
    pr_gate_facts,
    stacked_refusal,
    verify_facts,
)
from .publish_change import publish_pr as publish_pr
from .publish_change import read_confined_body_file
from .publish_verify import (
    CardRuns as CardRuns,
    HeadBinding as HeadBinding,
    TaskRuns as TaskRuns,
    card_header,
    countersign_acceptance as countersign_acceptance,
    head_binding,
    infer_merge_trail_context as infer_merge_trail_context,
    journey_receipt_refusal,
    local_verification_refusal as local_verification_refusal,
    local_verify_outcome as local_verify_outcome,
    verify_gate,
    verify_state_outcome as verify_state_outcome,
    verify_state_refusal as verify_state_refusal,
)

# Patch seams (`factonio.repos._run_gh`, ...) resolve through the package facade at call time.
_facade = sys.modules[__package__]
# Former private names of this module, still imported by callers and tests.
_card_header = card_header
_read_confined_body_file = read_confined_body_file



def _resolve_merge_method_or_refuse(repo_spec: str, method: Any) -> str | dict[str, Any]:
    """The resolved merge method, or a refusal result when ``method`` or a stored method is invalid.

    Precedence: explicit ``method`` -> ``repo.merge_method`` -> ``settings.default_merge_method`` -> ``"squash"``.
    """
    try:
        return resolve_merge_method(repo_slug=repo_spec, override=method)
    except ValueError as exc:
        return {"ok": False, "merged": False, "queued": False, "refused": True, "error": str(exc)}


def record_land(
    repo_spec: str, change_id: Any, res: dict[str, Any], *,
    expected_head_sha: Optional[str], method: Optional[str], delete_branch: bool, allow_patch_continuity: bool,
    allow_stacked_merge: bool, workstream: Optional[str], card_id: Optional[str], actor: Optional[str],
    countersign_decision_id: Optional[str] = None, reconciled: bool = False,
    reconcile_guard: Optional[Callable[[sqlite3.Connection], None]] = None,
) -> Optional[dict[str, Any]]:
    """One durable ``land_change`` row (merged / queued / refused) for a change number or a local branch: the
    landed exact head, the ``landed_sha`` it produced, the method and whether the branch was deleted (kept
    branches stay traceable through this row). A landing accepted through an owner countersign adds
    ``countersigned`` / ``countersign_decision_id``; an out-of-band merge settled by one also adds ``reconciled``.
    Returns the row, or ``None`` when it could not be recorded; a ``reconciled`` row is `_record_reconciled_land`,
    whose ``reconcile_guard`` runs (and may raise) inside its write transaction."""
    if res.get("merged"):
        result = "merged"
    elif res.get("queued"):
        result = "queued"
    else:
        result = "refused"
    label = f"Change {change_id}" if isinstance(change_id, str) else f"Change #{int(change_id)}"
    gate = res.get("gate")
    if not isinstance(gate, dict):
        gate = {}
    if result == "refused" and gate.get("is_stacked") and not allow_stacked_merge:
        why = f"Refused stacked {label} on {gate.get('base_branch')!r}: merge the stack bottom-up and restack"
    else:
        why = str(res.get("error") or f"{label} {result}")
    used_method = res.get("method") or method
    evidence = {
        "change_id": change_id if isinstance(change_id, str) else int(change_id),
        "repo": res.get("repo") or gate.get("repo") or _canonical_repo(repo_spec),
        "head_sha": res.get("head_sha") or gate.get("head_sha"),
        "expected_head_sha": expected_head_sha,
        "landed_sha": res.get("landed_sha"),
        # An unresolved (invalid) method records None; never echo caller text into evidence.
        "method": used_method if used_method in LAND_METHODS else None,
        "delete_branch": bool(delete_branch),
        "merged": bool(res.get("merged")),
        "url": res.get("url"),
        # A local branch's destination settles its delivery unit (`trail.merged_prs_from_trail`).
        **({"base_branch": res.get("base_branch") or gate.get("base_branch")} if isinstance(change_id, str) else {}),
        # Overrides are logged only when used so trail audits can flag them.
        **({"allow_stacked_merge": True} if allow_stacked_merge else {}),
        **({"allow_patch_continuity": True} if allow_patch_continuity else {}),
        **({"countersigned": True, "countersign_decision_id": countersign_decision_id}
           if countersign_decision_id else {}),
        **({"reconciled": True} if reconciled else {}),
        **({"worktree_cleanup": res["worktree_cleanup"]} if "worktree_cleanup" in res else {}),
        **specialist_row_evidence(res.get("specialist_review")),
    }
    context: dict[str, Any] = {"result": result, "workstream": workstream, "card_id": card_id, "actor": actor}
    if reconciled:
        return _record_reconciled_land(repo_spec, change_id, scrub_loosening_hints(why, f"{label} {result}")[:500],
                                       evidence, guard=reconcile_guard, **context)
    row = record_gate_row("land_change", phase="merge", repo_spec=repo_spec, why=why, fallback=f"{label} {result}",
                          evidence=evidence, **context)
    if result == "refused" and not isinstance(change_id, str):
        target = {**gate, "repo": gate.get("repo") or _canonical_repo(repo_spec), "pr_number": int(change_id)}
        enqueue_gate_hold(repo_spec, target, decision="land_change", result=result, reason=why)
    return row


def _record_reconciled_land(
    repo_spec: str, change_id: Any, why: str, evidence: dict[str, Any], *, result: str, workstream: Optional[str],
    card_id: Optional[str], actor: Optional[str], guard: Optional[Callable[[sqlite3.Connection], None]] = None,
) -> dict[str, Any]:
    """The one merged ``land_change`` row settling an out-of-band merge: ``guard`` runs, the existing merged row of
    (repo, Change) is looked up and the new one appended in a single write transaction, so concurrent reconciliations
    converge on one row. Never best-effort: ``sqlite3.Error`` / ``OSError`` and ``guard``'s errors propagate."""
    def existing(conn: sqlite3.Connection) -> Optional[str]:
        if guard is not None:
            guard(conn)
        return (merged_landing(conn, evidence["repo"], change_id) or {}).get("id")

    row, _ = log_decision_once(
        "land_change", existing=existing,
        repo_slug=str(repo_spec or ""), phase="merge", why=why, evidence=evidence, result=result,
        workstream=workstream or "", card_id=card_id or "", actor=actor or "orchestrator",
    )
    return row


def merge_pr(
    repo_spec: str,
    pr_number: int,
    *,
    expected_head_sha: Optional[str] = None,
    method: Optional[str] = None,
    delete_branch: bool = True,
    workstream: Optional[str] = None,
    allow_patch_continuity: bool = False,
    allow_stacked_merge: bool = False,
    check_trunk_drift: bool = True,
    fetch: bool = False,
    record_trail: bool = True,
    card_id: Optional[str] = None,
    actor: str = "orchestrator",
    merge_policy: str = "auto",
    approved_head_sha: Optional[str] = None,
) -> dict[str, Any]:
    """Merge a verified GitHub PR; with ``record_trail`` append one ``land_change`` row (merged/queued/refused).

    The internal gate inspection never records its own ``change_gate`` row. See ``_merge_pr``. ``merge_policy`` /
    ``approved_head_sha`` are the consent facts `verification.land_gate.land_authorization` decides on (the owner
    CLI / Dashboard call is itself the approval: ``auto``; the policy-gated agent tool passes ``ask`` and the head
    its one-shot human approval names).
    A blank ``workstream`` is inferred read-only from ``kanban.db`` (see ``_resolve_merge_trail_context``)
    for both the trail row and the merge metrics snapshot. An omitted ``method`` resolves through
    ``resolve_merge_method``; an invalid one refuses with zero ``gh`` calls.
    """
    if not isinstance(pr_number, int):
        raise ValueError(f"pr_number must be a positive integer; got {pr_number!r}")
    pr_number = validate_pr_number(pr_number)
    workstream, card_id = _resolve_merge_trail_context(repo_spec, pr_number, workstream=workstream, card_id=card_id)
    outcome = _validate_expected_head_or_refuse(expected_head_sha)
    if isinstance(outcome, str) or outcome is None:
        expected_head_sha = outcome
        outcome = _resolve_merge_method_or_refuse(repo_spec, method)
    resolved = outcome if isinstance(outcome, str) else None
    health = land_store_health()
    record_trail = record_trail and health["trail.db"] is None  # a refusal never creates a lost trail.db
    lost = store_loss_refusal(health)
    if lost is not None and not isinstance(outcome, dict):
        outcome = {"ok": False, "merged": False, "queued": False, "refused": True, "check": "verify_state",
                   "blocked_by": "state_unknown", "error": f"PR #{pr_number} failed the Verify gate: {lost}"}
    res = outcome if isinstance(outcome, dict) else _merge_pr(
        repo_spec, pr_number, expected_head_sha=expected_head_sha, method=resolved, delete_branch=delete_branch,
        workstream=workstream, allow_patch_continuity=allow_patch_continuity, allow_stacked_merge=allow_stacked_merge,
        check_trunk_drift=check_trunk_drift, fetch=fetch, merge_policy=merge_policy,
        approved_head_sha=approved_head_sha,
    )
    if record_trail:
        record_land(
            repo_spec, pr_number, res, expected_head_sha=expected_head_sha if res.get("check") != "expected_head_sha"
            else None, method=resolved, delete_branch=bool(delete_branch),
            allow_patch_continuity=bool(allow_patch_continuity), allow_stacked_merge=bool(allow_stacked_merge),
            workstream=workstream, card_id=card_id, actor=actor,
            countersign_decision_id=res.get("countersign_decision_id"),
        )
    return res


def _validate_expected_head_or_refuse(expected_head_sha: Any) -> Optional[str] | dict[str, Any]:
    """``None`` (not pinned), the strict full lowercase SHA, or a refusal for a blank, padded, partial or non-hex
    ``expected_head_sha`` (never stripped or coerced)."""
    if expected_head_sha is None:
        return None
    try:
        return validate_full_sha(expected_head_sha)
    except ValueError as exc:
        return {"ok": False, "merged": False, "queued": False, "refused": True, "check": "expected_head_sha",
                "error": str(exc)}


_INFER_TASK_COLUMNS = ("id", "title", "workstream", "skills", "body", "result", "created_at")


def _load_kanban_cards_for_pr_inference(db_path: Optional[Path] = None) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Read-only ``(task, runs)`` pairs for workstream-tagged cards; ``[]`` when the board is absent or unreadable."""
    try:
        conn = open_kanban_ro(db_path if db_path is not None else resolve_kanban_db_path())
        if conn is None:
            return []
        with closing(conn):
            cols = select_list(_INFER_TASK_COLUMNS, table_columns(conn, "tasks"))
            tasks = [dict(r) for r in conn.execute(
                f"SELECT {cols} FROM tasks WHERE {KANBAN_WORKSTREAM_COLUMN} IS NOT NULL AND TRIM({KANBAN_WORKSTREAM_COLUMN}) != ''"
            ).fetchall()]
            runs: dict[str, list[dict[str, Any]]] = {}
            for r in chunked_in_query(
                conn, "SELECT task_id, metadata FROM task_runs WHERE task_id IN ({placeholders}) ORDER BY id ASC",
                [t["id"] for t in tasks],
            ):
                runs.setdefault(str(r["task_id"]), []).append(dict(r))
    except (sqlite3.Error, OSError):
        return []
    return [(t, runs.get(str(t["id"]), [])) for t in tasks]


def _canonical_repo(repo_spec: str) -> Optional[str]:
    entry = get_repo(repo_spec)
    if entry and isinstance(entry.get("repo"), str) and entry["repo"].strip():
        return str(entry["repo"])
    try:
        return normalize_repo(repo_spec)[0]
    except ValueError:
        return None


def _resolve_merge_trail_context(
    repo_spec: str, pr_number: int, *, workstream: Optional[str], card_id: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Explicit ``workstream`` wins unchanged; a blank one is inferred read-only from ``kanban.db`` or left unset."""
    if isinstance(workstream, str) and workstream.strip():
        return workstream, card_id
    repo = _canonical_repo(repo_spec)
    if repo is None or isinstance(pr_number, bool) or not isinstance(pr_number, int):
        return workstream, card_id
    inferred_workstream, inferred_card = infer_merge_trail_context(repo, pr_number, _load_kanban_cards_for_pr_inference())
    if inferred_workstream is None:
        return workstream, card_id
    keep = isinstance(card_id, str) and card_id.strip()
    return inferred_workstream, card_id if keep else inferred_card


def _merge_commit_sha(commit: Any) -> Optional[str]:
    oid = commit.get("oid") if isinstance(commit, dict) else None
    return oid.lower() if isinstance(oid, str) and is_full_sha(oid) else None


def _merge_confirmed(
    repo_spec: str, gate: dict[str, Any], live: dict[str, Any], base_result: dict[str, Any], *,
    workstream: Optional[str],
) -> dict[str, Any]:
    repo_entry = get_repo(repo_spec) or get_repo(str(gate["repo"]))
    branch = (
        live.get("baseRefName")
        or gate.get("base_branch")
        or (repo_entry or {}).get("default_branch")
        or "main"
    )
    local_path = Path(str(repo_entry["path"])) if repo_entry and repo_entry.get("path") else None
    if local_path is not None and (local_path / ".git").exists():
        local_synced, local_sync_note = sync_local_default_branch(local_path, str(branch))
    else:
        local_synced, local_sync_note = False, "skipped: local checkout not registered or missing"
    snapshot = capture_metrics_snapshot(
        source="merge",
        repo_slug=str((repo_entry or {}).get("slug") or gate["repo"]),
        workstream=workstream,
        extra={"pr_number": gate["pr_number"], "head_sha": gate["head_sha"], "url": gate["url"]},
    )
    return {
        "ok": True,
        "merged": True,
        "queued": False,
        **base_result,
        "base_branch": str(branch),
        "state": live.get("state"),
        "merged_at": live.get("mergedAt"),
        "landed_sha": _merge_commit_sha(live.get("mergeCommit")),
        "local_synced": local_synced,
        "local_sync_note": local_sync_note,
        "metrics_snapshot_id": (snapshot or {}).get("id"),
    }


def _run_gh_merge(
    gate: dict[str, Any], pr_number: int, method: str, delete_branch: bool, host: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    """`gh pr merge` always pinned with ``--match-head-commit`` to the live full head SHA (``ValueError`` when the
    gate carries none: the merge is never sent unpinned)."""
    verified_sha = validate_full_sha(gate.get("head_sha"), "live head_sha")
    flag = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}[method]
    args = ["pr", "merge", str(int(pr_number)), "--repo", gh_repo_arg(str(gate["repo"]), host), flag]
    if delete_branch:
        args.append("--delete-branch")
    args.extend(["--match-head-commit", verified_sha])
    return _facade._run_gh(args, **gh_call_kwargs(host, timeout=60))


def _merge_base_result(
    gate: dict[str, Any], method: str, delete_branch: bool, expected_head_sha: Optional[str]
) -> dict[str, Any]:
    base_result = {
        "repo": gate["repo"],
        "pr_number": gate["pr_number"],
        "url": gate["url"],
        "head_sha": gate["head_sha"],
        "method": method,
        "base_branch": gate.get("base_branch"),
        "is_stacked": bool(gate.get("is_stacked")),
        "delete_branch": bool(delete_branch),
    }
    if expected_head_sha and gate.get("head_sha") != expected_head_sha:
        base_result["expected_head_sha"] = expected_head_sha
        base_result["patch_continuity"] = gate.get("patch_continuity")
    return base_result


def _read_live_merge_state(
    gate: dict[str, Any], pr_number: int, host: Optional[str] = None,
) -> tuple[Any, subprocess.CompletedProcess[str]]:
    readback = _facade._run_gh([
        "pr", "view", str(int(pr_number)), "--repo", gh_repo_arg(str(gate["repo"]), host),
        "--json", "state,mergedAt,baseRefName,mergeCommit",
    ], **gh_call_kwargs(host))
    live: Any = None
    if readback.returncode == 0:
        try:
            live = json.loads(readback.stdout or "")
        except ValueError:
            live = None
    return live, readback


def _readback_merge_state(
    repo_spec: str, gate: dict[str, Any], pr_number: int, base_result: dict[str, Any], *, workstream: Optional[str],
    host: Optional[str] = None,
) -> dict[str, Any]:
    live, readback = _read_live_merge_state(gate, pr_number, host)
    if not isinstance(live, dict):
        detail = (readback.stderr or readback.stdout or "").strip() if readback.returncode != 0 else "invalid JSON"
        return {
            "ok": False,
            "merged": False,
            "queued": False,
            "error": f"gh pr merge exited 0 but live PR state readback failed: {detail}",
            "gate": gate,
        }
    live_state = str(live.get("state") or "").upper()
    if live_state == "MERGED" and live.get("mergedAt"):
        return _merge_confirmed(repo_spec, gate, live, base_result, workstream=workstream)
    if live_state == "CLOSED":
        return {
            "ok": False,
            "merged": False,
            "queued": False,
            "error": "PR is CLOSED without merging after gh pr merge",
            "gate": gate,
        }
    return {
        "ok": True,
        "merged": False,
        "queued": True,
        **base_result,
        "state": live.get("state"),
        "local_synced": False,
        "local_sync_note": "skipped: PR queued or not yet merged",
    }


def _merge_pr(
    repo_spec: str,
    pr_number: int,
    *,
    expected_head_sha: Optional[str] = None,
    method: Optional[str] = None,
    delete_branch: bool = True,
    workstream: Optional[str] = None,
    allow_patch_continuity: bool = False,
    allow_stacked_merge: bool = False,
    check_trunk_drift: bool = True,
    fetch: bool = False,
    merge_policy: str = "auto",
    approved_head_sha: Optional[str] = None,
) -> dict[str, Any]:
    """Verify PR gates, merge via `gh pr merge`, then confirm the live PR state.

    Refuses a stacked PR (base is not the default branch) unless ``allow_stacked_merge=True``: merge
    stacks bottom-up (parent first, then restack). A live head that differs from ``expected_head_sha``
    is refused unless ``allow_patch_continuity=True`` and ``git patch-id --stable`` proves the live head
    carries the identical verified patch (the merge still pins the live head with
    ``--match-head-commit``). Rebase-required trunk drift (``check_trunk_drift``) blocks like any gate.

    Local sync targets the PR's true base branch (``baseRefName``), so a stacked PR fast-forwards
    its parent branch rather than the default branch. ``delete_branch=False`` keeps the head branch.

    Refuses on stale HEAD or any gate blocker. After `gh pr merge` exits 0 the PR is read
    back: only a confirmed ``MERGED`` state reports ``merged: True`` (and fast-forwards the
    registered local default branch when safe); queued/auto-merge PRs report
    ``queued: True``; a PR closed without merging is an error. A confirmed merge also
    captures a best-effort ``source="merge"`` metrics snapshot tagged with the repo and
    ``workstream`` (``metrics_snapshot_id``, ``None`` if the capture failed).

    Every rule but the stacked topology is `verification.land_gate.land_authorization`'s decision over the gathered
    facts; the Verify state is read only when no earlier rule (`GATE_CHECKS`) already refuses.
    """
    resolved = _resolve_merge_method_or_refuse(repo_spec, method)
    if isinstance(resolved, dict):
        return resolved
    gate = inspect_pr_gate(
        repo_spec,
        pr_number,
        verified_head_sha=expected_head_sha or None,
        check_trunk_drift=check_trunk_drift,
        fetch=fetch,
        record_trail=False,
        merge_pinned=bool(expected_head_sha),
        source="land_change",
        raw_conclusions=True,
    )
    conclusions, gate = split_conclusions(gate)
    if not gate.get("ok"):
        # A local-only repository is a deliberate refusal; gh/network gate failures stay errors.
        refused = {"refused": True} if gate.get("local_only") else {}
        return {**gate, "merged": False, "queued": False, **refused}
    stacked = stacked_refusal(gate, pr_number, allow_stacked_merge)
    if stacked is not None:
        return stacked
    facts = {**pr_gate_facts(gate, expected_head_sha=expected_head_sha, allow_patch_continuity=allow_patch_continuity),
             "merge_policy": merge_policy,
             "approval": approval_status(approved_head_sha, gate.get("head_sha"))}
    gate, verify_refusal = deferral_gate(facts, gate, str(gate["repo"]), {"pr_number": int(pr_number)},
                                         forge=str(gate.get("forge") or "github"), conclusions=conclusions)
    decision = land_authorization(**facts, **UNREAD_VERIFY)
    countersign_id = None
    review: Optional[dict[str, Any]] = None
    if decision.check not in GATE_CHECKS and verify_refusal is None:
        cwd = entry_checkout(get_repo(str(gate["repo"])))
        countersign_id, outcome = verify_gate(
            str(gate["repo"]), int(pr_number), live_head=str(gate["head_sha"]),
            allow_patch_continuity=allow_patch_continuity, cwd=cwd, base_branch=gate.get("base_branch"),
        )
        verify_refusal = held_refusal(outcome)
        review = specialist_review(str(gate["repo"]), {"pr_number": int(pr_number)}, live_head=gate["head_sha"],
                                   target_base=gate.get("base_branch"), verify_round_id=outcome.round_id)
        decision = land_authorization(**facts, **verify_facts(outcome, countersigned=countersign_id is not None),
                                      specialist_state=review["state"])
    refusal = merge_refusal(decision, gate, pr_number, expected_head_sha=expected_head_sha,
                            allow_patch_continuity=allow_patch_continuity, verify_refusal=verify_refusal,
                            specialist_reason=_specialist_reason(review))
    if refusal is None and (lost := land_store_refusal(str(gate["repo"]), {"pr_number": int(pr_number)})):
        refusal = {"ok": False, "merged": False, "queued": False, "refused": True, "check": "verify_state",
                   "gate": gate, "error": f"PR #{int(pr_number)} failed the Verify gate: {lost}"}
    if refusal is not None:
        return _with_review(refusal, review)
    return _with_review(_run_merge_and_readback(repo_spec, gate, pr_number, resolved, delete_branch=delete_branch,
                                                expected_head_sha=expected_head_sha, countersign_id=countersign_id,
                                                workstream=workstream), review)


def _specialist_reason(review: Optional[dict[str, Any]]) -> Optional[str]:
    return None if review is None else f"specialist review blocks landing: {review['reason']}"


def _with_review(res: dict[str, Any], review: Optional[dict[str, Any]]) -> dict[str, Any]:
    """``res`` with the specialist review it was decided on (recorded in its ``land_change`` row)."""
    return {**res, "specialist_review": review} if review_applies(review) else res


def _run_merge_and_readback(
    repo_spec: str, gate: dict[str, Any], pr_number: int, resolved: str, *, delete_branch: bool,
    expected_head_sha: Optional[str], countersign_id: Optional[str], workstream: Optional[str],
) -> dict[str, Any]:
    """An authorized `gh pr merge`, its live readback and (confirmed, branch-deleting merges only) the landing cleanup."""
    host = repo_host(get_repo(str(gate["repo"])))
    try:
        proc = _run_gh_merge(gate, pr_number, resolved, delete_branch, host)
    except ValueError as exc:
        return {"ok": False, "merged": False, "queued": False, "refused": True, "error": str(exc), "gate": gate}
    if proc.returncode != 0:
        return {
            "ok": False,
            "merged": False,
            "queued": False,
            "error": (proc.stderr or proc.stdout or f"gh merge exit {proc.returncode}").strip(),
            "gate": gate,
        }
    base_result = _merge_base_result(gate, resolved, delete_branch, expected_head_sha)
    if countersign_id:
        base_result.update(countersigned=True, countersign_decision_id=countersign_id)
    res = _readback_merge_state(repo_spec, gate, pr_number, base_result, workstream=workstream, host=host)
    if res.get("merged") and delete_branch:
        _land_cleanup(res, get_repo(repo_spec) or get_repo(str(gate["repo"])), gate.get("head_branch"),
                      gate["head_sha"])
    return res


def _land_cleanup(res: dict[str, Any], entry: Optional[dict[str, Any]], branch: Any, sha: Any) -> None:
    """After a confirmed, branch-deleting landing (never a queued, refused or kept-branch one): release the owned
    worktrees holding ``branch`` and compare-and-delete it at the landed ``sha`` into ``res["worktree_cleanup"]``,
    which never flips ``ok`` / ``merged``."""
    res["worktree_cleanup"] = guarded_cleanup(entry, branch, lambda: housekeep_branch(
        entry or {}, branch, sha, trigger="land", delete_branch=True))


# --- forge-neutral Change gate / land (``change_gate`` / ``land_change``) -----------------------------------
# A ``github`` repository keeps the full ``gh`` GraphQL Merge Gate and ``gh pr merge --match-head-commit`` path; a
# ``gitlab`` merge request or a ``local`` branch Change is gated and landed through its `ports.ForgeAdapter`, with the
# same fail-closed policy: exact verified head, a clean Merge Gate, passing Verify state at that SHA, and one durable
# ``land_change`` row whatever the outcome.


def inspect_change_gate(
    repo_spec: str,
    change_id: Any,
    *,
    verified_head_sha: Optional[str] = None,
    fetch: bool = False,
    record_trail: bool = True,
    workstream: Optional[str] = None,
    card_id: Optional[str] = None,
    actor: str = "orchestrator",
) -> dict[str, Any]:
    """The Merge Gate of one Change: a PR / MR number, or (``local`` forge) a branch name gated against the
    registered default branch. Invalid ids raise ``ValueError`` before any forge call; with ``record_trail`` one
    ``change_gate`` row is appended."""
    entry = get_repo(repo_spec)
    forge = repo_forge_id(entry)
    cid = validate_change_id(change_id, forge=forge)
    if forge != "local":
        return inspect_pr_gate(repo_spec, int(cid), verified_head_sha=verified_head_sha, fetch=fetch,
                               record_trail=record_trail, workstream=workstream, card_id=card_id, actor=actor)
    assert entry is not None  # a `local` forge id only resolves from a registered entry
    gate = inspect_forge_gate(repo_spec, entry, cid, verified_head_sha=verified_head_sha, check_trunk_drift=False,
                               fetch=False, remote="origin", merge_pinned=bool(verified_head_sha))
    if record_trail:
        record_change_gate(repo_spec, cid, gate, workstream=workstream, card_id=card_id, actor=actor)
    return gate


def _refusal(res: dict[str, Any], error: str, *, refused: bool = True) -> dict[str, Any]:
    res.update(ok=False, merged=False, queued=False, refused=refused, error=error)
    return res


def _local_gate(full_repo: str, branch: str, sha: str, base: Optional[str],
                workstream: Optional[str]) -> tuple[Optional[str], VerifyOutcome]:
    """``(countersign id, outcome)`` of a local branch's verification at exactly ``sha`` against ``base``, refused
    first (no countersign covers it) by a stale journey receipt at ``sha`` (`journey_receipt_refusal`)."""
    journey = journey_receipt_refusal(full_repo, branch, [sha], base, entry_checkout(get_repo(full_repo)))
    if journey is not None:
        return None, VerifyOutcome(journey)
    outcome = local_verify_outcome(full_repo, branch, sha, base, workstream)
    if outcome.refusal is None:
        return None, outcome
    bind = head_binding(sha, allow_patch_continuity=False, cwd=None, base_branch=base)
    return countersign_acceptance(outcome, full_repo=full_repo, change_id=branch, live_head=sha, bind=bind), outcome


def _local_refusal(full_repo: str, branch: str, sha: str, base: Optional[str],
                   workstream: Optional[str]) -> Optional[str]:
    accepted, outcome = _local_gate(full_repo, branch, sha, base, workstream)
    return None if accepted else held_refusal(outcome)


def _verify_outcome(
    entry: dict[str, Any], gate: dict[str, Any], sha: str, workstream: Optional[str],
) -> tuple[Optional[str], VerifyOutcome]:
    """``(countersign id, outcome)`` of the Verify state at exactly ``sha``: a local branch's local verification
    against its base; a merge request's Verify / Panel state, as for a GitHub PR."""
    full_repo, base = str(entry["repo"]), gate.get("base_branch")
    if gate.get("forge") == "local":
        return _local_gate(full_repo, str(gate["change_id"]), sha, base, workstream)
    return verify_gate(full_repo, int(gate["change_id"]), live_head=sha, allow_patch_continuity=False,
                       cwd=entry_checkout(entry), base_branch=base)


def _authorization_refusal(
    res: dict[str, Any], entry: dict[str, Any], gate: dict[str, Any], sha: str, facts: dict[str, Any],
) -> Optional[str]:
    """Why `land_authorization` over the gate / consent ``facts`` and the Verify state at exactly ``sha`` refuses the
    landing (``None``: it allows); an owner countersign covering the failing set marks ``res`` ``countersigned``."""
    accepted, outcome = _verify_outcome(entry, gate, sha, res["workstream"])
    target: dict[str, Any] = {"branch": str(gate["change_id"])} if gate.get("forge") == "local" else \
        {"pr_number": int(gate["change_id"])}
    review = specialist_review(str(entry["repo"]), target, live_head=gate.get("head_sha"),
                               target_base=gate.get("base_branch"), verify_round_id=outcome.round_id)
    if review_applies(review):
        res["specialist_review"] = review
    decision = land_authorization(**facts, **verify_facts(outcome, countersigned=bool(accepted)),
                                  specialist_state=review["state"])
    if accepted and decision.allowed:
        res.update(countersigned=True, countersign_decision_id=accepted)
    if decision.check == "specialist_review":
        res["check"] = "specialist_review"
    return decision_refusal(decision, held_refusal(outcome), _specialist_reason(review))


def _bind_local_workstream(res: dict[str, Any], entry: dict[str, Any], gate: dict[str, Any], sha: str) -> Optional[str]:
    """Bind an omitted ``workstream`` on a local landing to the one Workstream whose Verify cards pass at the exact
    ``(repo, branch, head_sha)`` and base, so its ``land_change`` row settles that delivery unit. Refuses (before any
    Git update) when several Workstreams verify it, or when cards exist but no single Workstream verifies it."""
    if gate.get("forge") != "local" or res.get("workstream"):
        return None
    full_repo, branch, base = str(entry["repo"]), str(gate["change_id"]), gate.get("base_branch")
    _, tasks, _ = query_local_verify_cards(resolve_kanban_db_path(), branch=branch)
    candidates = sorted({task_workstream(t) for t in tasks} - {""})
    verified = [ws for ws in candidates if _local_refusal(full_repo, branch, sha, base, ws) is None]
    if len(verified) > 1:
        return (f"{branch!r} at {sha} is verified in several workstreams ({', '.join(verified)}); "
                "pass workstream explicitly to choose the delivery unit this landing settles")
    if verified:
        res["workstream"] = verified[0]
        return None
    if candidates:
        return _local_refusal(full_repo, branch, sha, base, None) or (
            f"{branch!r} at {sha} is not verified within any single workstream; pass workstream explicitly")
    return None


def _land_with_adapter(
    res: dict[str, Any], entry: dict[str, Any], cid: Any, sha: str, method: str, base_branch: Any,
    delete_branch: bool, local: bool,
) -> bool:
    """Land through the forge adapter into ``res``; ``False`` when the adapter raised (``res`` is then a refusal).
    A local landing commits under the Build card's pr_title and defers branch deletion to `release_local_branch`."""
    title = query_local_build_title(resolve_kanban_db_path(), repo=str(entry["repo"]), branch=str(cid)) if local else None
    try:
        landed = repo_forge(entry).land_change(LandReq(
            repo=repo_identity(entry), change_id=cid, expected_head_sha=sha, method=method,
            base_branch=base_branch, delete_branch=delete_branch and not local,
            commit_title=title, checkout=entry_checkout(entry),
        ))
    except FORGE_ERRORS as exc:
        _refusal(res, f"land failed: {exc}", refused=False)
        return False
    res.update(ok=landed.ok, merged=landed.merged, queued=landed.state == "QUEUED", refused=landed.refused,
               landed_sha=landed.landed_sha, url=landed.url or res["url"], error=landed.error)
    return True


def _land_via_forge(
    repo_spec: str, entry: dict[str, Any], cid: Any, res: dict[str, Any], *, expected_head_sha: Any,
    method: Any, delete_branch: bool, allow_stacked_merge: bool, check_trunk_drift: bool, fetch: bool,
    expected_base_branch: Optional[str], merge_policy: str, approved_head_sha: Optional[str],
) -> dict[str, Any]:
    forge = res["forge"]
    try:
        if expected_head_sha is None:
            raise ValueError(f"expected_head_sha is required to land a {forge} change (exact verified HEAD)")
        sha = validate_full_sha(expected_head_sha)
        if expected_base_branch is not None:
            validate_default_branch(expected_base_branch)
        resolved = resolve_land_method(forge=forge, repo_slug=str(entry["slug"]), override=method)
    except ValueError as exc:
        return _refusal(res, str(exc))
    res.update(expected_head_sha=sha, method=resolved)
    conclusions, gate = split_conclusions(inspect_forge_gate(
        repo_spec, entry, cid, verified_head_sha=sha, check_trunk_drift=check_trunk_drift, fetch=fetch, remote="origin",
        merge_pinned=True, source="land_change", raw_conclusions=True))
    res.update(gate=gate, head_sha=gate.get("head_sha"), url=gate.get("url"), base_branch=gate.get("base_branch"))
    local = forge == "local"
    if local and str(cid) == gate.get("base_branch"):  # before the MERGED shortcut, which would skip this refusal
        return _refusal(res, f"cannot land {cid!r} onto itself")
    # A verified local branch still at ``sha`` but already merged into its base is a landing interrupted before its
    # branch was released: it skips the Merge Gate (nothing is merged again) and only finishes the release.
    landed_before = bool(local and delete_branch and gate.get("ok") and gate.get("state") == "MERGED"
                         and gate.get("head_sha") == sha)
    facts = {**forge_gate_facts(gate, sha, landed=landed_before), "merge_policy": merge_policy,
             "approval": approval_status(approved_head_sha, gate.get("head_sha"))}
    unreadable = None
    target: dict[str, Any] = {"branch": str(cid)} if local else {"pr_number": int(cid)}
    if not landed_before:  # an already-landed head is never landed again: it only finishes its release
        gate, unreadable = deferral_gate(facts, gate, str(entry["repo"]), target, forge=forge, conclusions=conclusions)
        res["gate"] = gate
    refusal = base_refusal(gate, expected_base_branch) or gate_refusal(
        land_authorization(**facts, **UNREAD_VERIFY), gate, sha, allow_stacked_merge, landed=landed_before,
    ) or _bind_local_workstream(res, entry, gate, sha) or _authorization_refusal(res, entry, gate, sha, facts) \
        or unreadable or (None if landed_before else land_store_refusal(str(entry["repo"]), target))
    if refusal is not None:
        return _refusal(res, refusal)
    if landed_before:
        res.update(ok=True, merged=True, refused=False)
    elif not _land_with_adapter(res, entry, cid, sha, resolved, gate.get("base_branch"), delete_branch, local):
        return res
    if res["merged"] and delete_branch:
        _release_landed(res, entry, cid, sha, gate)
    return res


def _release_landed(res: dict[str, Any], entry: dict[str, Any], cid: Any, sha: str, gate: dict[str, Any]) -> None:
    """Release a confirmed, branch-deleting forge landing: a local branch through `release_local_cleanup` (its
    ``release_notes`` and kept-branch warning join ``res``), a merge request's head branch through `_land_cleanup`."""
    if res["forge"] != "local":
        _land_cleanup(res, entry, gate.get("head_branch"), sha)
        return
    released: dict[str, Any] = {}

    def run() -> WorktreeCleanup:
        released["warning"], released["notes"], cleanup = release_local_cleanup(
            entry, str(cid), sha, base_branch=gate.get("base_branch"), landed_sha=res["landed_sha"])
        return cleanup

    res["worktree_cleanup"] = guarded_cleanup(entry, str(cid), run)
    warning, notes = released.get("warning"), released.get("notes")
    if notes:
        res["release_notes"] = notes
    if warning:
        res["error"] = f"{res['error']}; {warning}" if res["error"] else f"landed, but {warning}"


def _paused_land(repo_spec: str, cid: Any, paused: dict[str, Any], *, forge: str, entry: Optional[dict[str, Any]],
                 delete_branch: bool, record_trail: bool, card_id: Optional[str], actor: str) -> dict[str, Any]:
    """A landing refused by the pause gate (`forge_pause_refusal`) before any Git or forge call, with its one
    refused ``land_change`` row against the paused Workstream (never written into a missing or broken Trail, nor for
    a ``state_unknown`` refusal, whose row would become the Workstream's Trail history and read as known)."""
    res: dict[str, Any] = {
        "ok": False, "merged": False, "queued": False, "refused": True, "forge": forge, "change_id": cid,
        "repo": (entry or {}).get("repo") or _canonical_repo(repo_spec), "head_sha": None, "landed_sha": None,
        "method": None, "delete_branch": delete_branch, "url": None, "error": paused["error"],
        "workstream": paused["workstream"], "check": paused.get("blocked_by") or "workstream_paused",
        **({"blocked_by": paused["blocked_by"]} if "blocked_by" in paused else {}),
    }
    if record_trail and "blocked_by" not in paused and land_store_health()["trail.db"] is None:
        record_land(repo_spec, cid, res, expected_head_sha=None, method=None, delete_branch=delete_branch,
                    allow_patch_continuity=False, allow_stacked_merge=False, workstream=paused["workstream"],
                    card_id=card_id, actor=actor)
    return res


def land_change(
    repo_spec: str,
    change_id: Any,
    *,
    expected_head_sha: Optional[str] = None,
    method: Optional[str] = None,
    delete_branch: bool = True,
    workstream: Optional[str] = None,
    allow_patch_continuity: bool = False,
    allow_stacked_merge: bool = False,
    check_trunk_drift: bool = True,
    fetch: bool = False,
    record_trail: bool = True,
    card_id: Optional[str] = None,
    actor: str = "orchestrator",
    expected_base_branch: Optional[str] = None,
    merge_policy: str = "auto",
    approved_head_sha: Optional[str] = None,
) -> dict[str, Any]:
    """Land one verified Change at its exact HEAD on the repository's forge and record one ``land_change`` row.

    ``github``: `merge_pr` (unchanged ``gh`` gate, ``--match-head-commit``, patch-continuity option). ``gitlab`` /
    ``local``: ``expected_head_sha`` is required and must equal the live head (no patch-continuity rebase
    allowance); the forge Merge Gate must be clean, the Verify state at that SHA must pass (local verification for
    a local branch), and the adapter lands it by ``method`` (`config.resolve_land_method`: a local branch can also
    ``fast-forward``) onto its base; a local landing without ``workstream`` binds the one verified Workstream. The trail
    row keeps ``change_id``, ``head_sha``, ``landed_sha``, ``method``, ``delete_branch`` and ``merged`` even when
    the branch is kept. An invalid ``change_id`` raises ``ValueError`` before any forge call or row.
    ``expected_base_branch`` (GitLab / local only) refuses landing onto any other destination. A local branch is
    refused before any Git update while ``trail.db`` is unwritable, and a landing whose row then fails to record
    returns ``merged`` with ``ok: False`` and ``trail_recorded: False`` (settlement pending, never re-land).
    ``merge_policy`` / ``approved_head_sha``: the consent facts of `merge_pr`, on every forge. While the Workstream
    (``workstream``, else each one that recorded or published the Change: `recording_workstreams`) is paused, or its
    state is unknown, it refuses before any Git or forge call (``check: workstream_paused`` / ``state_unknown``)."""
    entry = get_repo(repo_spec)
    forge = repo_forge_id(entry)
    cid = validate_change_id(change_id, forge=forge)
    # A lost store refuses below as unknown state (`store_loss_refusal`); otherwise the pause is checked first.
    lost_store = any(land_store_health().values())
    paused = None if lost_store else forge_pause_refusal(
        workstream, (entry or {}).get("repo") or _canonical_repo(repo_spec), cid, "landing")
    if paused is not None:
        return _paused_land(repo_spec, cid, paused, forge=forge, entry=entry, delete_branch=bool(delete_branch),
                            record_trail=record_trail, card_id=card_id, actor=actor)
    if forge == "github":
        if expected_base_branch is not None:
            raise ValueError("expected_base_branch is not supported on the github forge")
        return {**merge_pr(
            repo_spec, int(cid), expected_head_sha=expected_head_sha, method=method,
            delete_branch=delete_branch, workstream=workstream, allow_patch_continuity=allow_patch_continuity,
            allow_stacked_merge=allow_stacked_merge, check_trunk_drift=check_trunk_drift, fetch=fetch,
            record_trail=record_trail, card_id=card_id, actor=actor, merge_policy=merge_policy,
            approved_head_sha=approved_head_sha,
        ), "change_id": int(cid)}
    assert entry is not None  # a non-github forge id only resolves from a registered entry
    res: dict[str, Any] = {
        "ok": False, "merged": False, "queued": False, "refused": True, "forge": forge, "repo": entry.get("repo"),
        "change_id": cid, "head_sha": None, "landed_sha": None,
        "method": None, "delete_branch": bool(delete_branch), "url": None, "error": None, "workstream": workstream,
    }
    health = land_store_health()
    record_trail = record_trail and health["trail.db"] is None  # a refusal never creates a lost trail.db
    lost = store_loss_refusal(health)
    if lost is not None:
        _refusal(res, lost)
        res.update(check="verify_state", blocked_by="state_unknown")
    elif allow_patch_continuity:
        _refusal(res, f"allow_patch_continuity is not supported on the {forge} forge; re-verify the live head")
    elif forge == "local" and record_trail and not trail_writable():
        # A local landing settles only through its land_change row, so never move the base unrecordably.
        _refusal(res, "trail.db is not writable; refusing to land a local branch whose landing cannot be recorded")
    else:
        _land_via_forge(repo_spec, entry, cid, res, expected_head_sha=expected_head_sha, method=method,
                        delete_branch=bool(delete_branch), allow_stacked_merge=allow_stacked_merge,
                        check_trunk_drift=bool(check_trunk_drift), fetch=bool(fetch),
                        expected_base_branch=expected_base_branch, merge_policy=merge_policy,
                        approved_head_sha=approved_head_sha)
    if record_trail:
        recorded = record_land(repo_spec, cid, res, expected_head_sha=res.get("expected_head_sha"),
                               method=res.get("method"), delete_branch=bool(delete_branch),
                               allow_patch_continuity=bool(allow_patch_continuity),
                               allow_stacked_merge=bool(allow_stacked_merge),
                               workstream=res["workstream"], card_id=card_id, actor=actor,
                               countersign_decision_id=res.get("countersign_decision_id"))
        if forge == "local":
            _settle_local_record(res, recorded is not None)
    return res


def _settle_local_record(res: dict[str, Any], recorded: bool) -> None:
    """A landed local branch whose ``land_change`` row was not recorded stays ``merged`` but not ``ok``: its
    workstream cannot settle until the row exists, and landing it again must never be the remedy."""
    res["trail_recorded"] = recorded
    if res.get("merged") and not recorded:
        res.update(ok=False, error="local git update succeeded, but its land_change trail row could not be "
                                   "recorded: settlement is pending; do not land it again")
