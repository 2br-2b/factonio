"""Pure Change gate classification: blocker categories, CI contexts, review threads, overlap drift, and forge gate tiers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional

from ..foundation.ports import ChangeCheck, ChangeState
from ..foundation.vocabulary import duration_or_none
from .gate_query import PR_GATE_MAX_PAGES, as_dict


_CHECK_PASS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_CHECK_FAIL = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE"})
_STATUS_FAIL = frozenset({"FAILURE", "ERROR"})
ROLLUP_FAIL = frozenset({"FAILURE", "ERROR"})
_THREAD_SNIPPET_MAX = 200
# Owner-approval gates are `human_approval` gates, never `ci_failed` CI failures.
_APPROVAL_GATE_CONCLUSIONS = frozenset({"ACTION_REQUIRED"})
_APPROVAL_GATE_TOKENS = ("code review gate", "owner approval", "manual approval")
_REVIEW_AUTOMATION_TOKENS = ("bugbot", "security review", "pr review automation", "review automation")
_PENDING_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"})
_KNOWN_REVIEW_BOTS = frozenset({
    "cursor", "bugbot", "cursor-bugbot", "coderabbitai", "copilot", "copilot-pull-request-reviewer",
    "greptile-apps", "sourcery-ai", "github-actions", "dependabot", "renovate", "sonarcloud", "qodo-merge-pro",
})

_PENDING_CHECKS_PREFIX = "Pending checks: "
# Merge Gate blocker categories in strict priority order; pending CI ranks after human approval.
BLOCKER_CATEGORIES: tuple[str, ...] = (
    "conflicts",
    "review_threads",
    "ci_failed",
    "human_approval",
    "ci_pending",
)
# Read-only mapping for historical `trail.db` rows written before the category rename.
_LEGACY_TIER_TO_CATEGORY: dict[Any, str] = {
    1: "conflicts", "tier_1": "conflicts",
    2: "review_threads", "tier_2": "review_threads",
    3: "ci_failed", "tier_3_failed": "ci_failed",
    4: "human_approval", "tier_4": "human_approval",
    "tier_3_pending": "ci_pending",
}


def _legacy_tier_category(value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    return _LEGACY_TIER_TO_CATEGORY.get(value)


def _count(evidence: Mapping[str, Any], key: str) -> int:
    value = evidence.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def resolve_blocker_category(evidence: Mapping[str, Any]) -> Optional[str]:
    """Canonical blocker category of a single-PR `pr_gate` evidence dict (canonical or legacy); never mutates.

    Only the raw legacy integer ``blocker_tier`` 3 resolves to ``ci_pending`` when no check failed and some
    are pending; explicit string labels keep their mapping. Missing or unknown values resolve to ``None``.
    """
    category = evidence.get("blocker_category")
    if isinstance(category, str) and category in BLOCKER_CATEGORIES:
        return category
    legacy = evidence.get("blocker_tier")
    resolved = _legacy_tier_category(legacy)
    is_raw_tier_3 = resolved is not None and legacy == 3  # str labels never == 3; bool/float resolve to None
    if is_raw_tier_3 and _count(evidence, "checks_failed") == 0 and _count(evidence, "checks_pending") > 0:
        return "ci_pending"
    return resolved


def resolve_highest_blocker_category(evidence: Mapping[str, Any]) -> Optional[str]:
    """Canonical highest blocker category of a stack `pr_gate` evidence dict (canonical or legacy); never mutates."""
    category = evidence.get("highest_blocker_category")
    if isinstance(category, str) and category in BLOCKER_CATEGORIES:
        return category
    return _legacy_tier_category(evidence.get("highest_blocker_tier"))


def had_previous_passing_ci(pr: dict[str, Any]) -> bool:
    """True iff any PR commit before the head had a ``SUCCESS`` status-check rollup (flake signal)."""
    history = pr.get("commitHistory")
    if not isinstance(history, dict):
        history = as_dict(pr.get("commits"))
    nodes = [n for n in (history.get("nodes") or []) if isinstance(n, dict)]
    head_oid = pr.get("headRefOid")
    for node in nodes[:-1]:
        commit = as_dict(node.get("commit"))
        if head_oid and commit.get("oid") == head_oid:
            continue
        rollup = as_dict(commit.get("statusCheckRollup"))
        if str(rollup.get("state") or "").upper() == "SUCCESS":
            return True
    return False


def _thread_snippet(body: Any) -> str:
    text = " ".join(str(body or "").split())
    if len(text) > _THREAD_SNIPPET_MAX:
        text = text[: _THREAD_SNIPPET_MAX - 3].rstrip() + "..."
    return text


def _is_review_bot(author: Any) -> bool:
    if not isinstance(author, dict):
        return False
    if str(author.get("__typename") or "") == "Bot":
        return True
    login = str(author.get("login") or "").strip().lower()
    if not login:
        return False
    return login.endswith("[bot]") or login.endswith("-bot") or login in _KNOWN_REVIEW_BOTS


def comment_id(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def normalize_thread(node: dict[str, Any]) -> dict[str, Any]:
    comments = as_dict(node.get("comments"))
    first = next((c for c in (comments.get("nodes") or []) if isinstance(c, dict)), None)
    author = first.get("author") if isinstance(first, dict) else None
    return {
        "id": str(node.get("id") or ""),
        "comment_id": comment_id(first.get("databaseId")) if isinstance(first, dict) else None,
        "path": node.get("path"),
        "line": node.get("line") if node.get("line") is not None else node.get("originalLine"),
        "author": author.get("login") if isinstance(author, dict) else None,
        "is_review_bot": _is_review_bot(author),
        "body": _thread_snippet(first.get("body")) if isinstance(first, dict) else "",
        "created_at": first.get("createdAt") if isinstance(first, dict) else None,
    }


def _name_matches(name: str, tokens: tuple[str, ...]) -> bool:
    lowered = name.lower()
    return any(token in lowered for token in tokens)


def _record_pending(pending: list[str], automations: list[str], name: str, label: str) -> None:
    pending.append(label)
    if _name_matches(name, _REVIEW_AUTOMATION_TOKENS):
        automations.append(name)


def _is_status_context(item: dict[str, Any]) -> bool:
    kind = item.get("__typename")
    return kind == "StatusContext" or (kind is None and "context" in item and "conclusion" not in item)


def _classify_status_context(item: dict[str, Any], buckets: tuple[list[str], ...]) -> tuple[str, Optional[str]]:
    """Bucket one commit status; ``(name, check_details status)`` (``None`` for an owner-approval gate)."""
    passed, failed, pending, approval_gates, automations = buckets
    name = str(item.get("context") or item.get("name") or "unnamed")
    state = str(item.get("state") or "").upper()
    if state == "SUCCESS":
        passed.append(name)
        return name, "pass"
    if _name_matches(name, _APPROVAL_GATE_TOKENS):
        approval_gates.append(name)
        return name, None
    if state in _STATUS_FAIL:
        failed.append(f"{name} ({state.lower()})")
        return name, "fail"
    _record_pending(pending, automations, name, name)
    return name, "queued" if state == "EXPECTED" else "running"


def _classify_check_run(item: dict[str, Any], buckets: tuple[list[str], ...]) -> tuple[str, Optional[str]]:
    """Bucket one check run; ``(name, check_details status)`` (``None`` for an owner-approval gate)."""
    passed, failed, pending, approval_gates, automations = buckets
    name = str(item.get("name") or item.get("context") or "unnamed")
    status = str(item.get("status") or "").upper()
    conclusion = str(item.get("conclusion") or "").upper()
    if conclusion in _CHECK_PASS:
        passed.append(name)
        return name, "skipped" if conclusion == "SKIPPED" else "pass"
    if conclusion in _APPROVAL_GATE_CONCLUSIONS or _name_matches(name, _APPROVAL_GATE_TOKENS):
        approval_gates.append(name)
        return name, None
    if conclusion in _CHECK_FAIL:
        failed.append(f"{name} ({conclusion.lower()})")
        return name, "fail"
    label = name if not conclusion or status in _PENDING_STATUSES else f"{name} ({conclusion.lower()})"
    _record_pending(pending, automations, name, label)
    return name, "running" if status == "IN_PROGRESS" else "queued"


def _check_duration(item: dict[str, Any]) -> Optional[float]:
    """``completedAt - startedAt`` in seconds of a finished check run, else ``None`` (missing or malformed times)."""
    try:
        started = datetime.fromisoformat(str(item["startedAt"]).replace("Z", "+00:00"))
        completed = datetime.fromisoformat(str(item["completedAt"]).replace("Z", "+00:00"))
        return duration_or_none((completed - started).total_seconds())
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def raw_conclusion(item: dict[str, Any]) -> dict[str, Any]:
    """``{name, raw}``: a check context's verbatim conclusion (a check run) or state (a commit status)."""
    if _is_status_context(item):
        return {"name": str(item.get("context") or item.get("name") or "unnamed"), "raw": item.get("state")}
    return {"name": str(item.get("name") or item.get("context") or "unnamed"), "raw": item.get("conclusion")}


def classify_contexts(
    contexts: list[Any], details: Optional[list[dict[str, Any]]] = None,
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """Split check contexts into ``(passed, failed, pending, approval_gates, pending_review_automations)``.

    Passing checks always land in ``passed``. Non-passing owner-approval checks (``ACTION_REQUIRED`` or an
    approval-token name) land only in ``approval_gates``. Pending review-automation checks stay in
    ``pending`` and are also listed in ``pending_review_automations``. ``details`` (when given) receives one
    ``{name, status: pass|fail|running|queued|skipped, optional, duration_s, url}`` row per CI check (approval gates
    excluded; ``url`` is the forge's raw ``detailsUrl`` / ``targetUrl``, filtered by the gate snapshot).
    """
    passed: list[str] = []
    failed: list[str] = []
    pending: list[str] = []
    approval_gates: list[str] = []
    automations: list[str] = []
    buckets = (passed, failed, pending, approval_gates, automations)
    for item in contexts:
        if not isinstance(item, dict):
            continue
        classify = _classify_status_context if _is_status_context(item) else _classify_check_run
        name, status = classify(item, buckets)
        if details is not None and status is not None:
            details.append({"name": name, "status": status, "optional": False, "duration_s": _check_duration(item),
                            "url": item.get("detailsUrl") or item.get("targetUrl") or None})
    return passed, failed, pending, approval_gates, automations


def _positive_id(value: Any) -> Optional[int]:
    return value if type(value) is int and value > 0 else None


def _attempt_key(item: Any) -> Optional[tuple[str, int, Optional[int]]]:
    """``(name, app id, workflow id)`` of a check run that carries a full attempt identity, else ``None``.

    A null ``workflowRun`` is its own workflow value (``None``); a missing creation id, app id or name, a missing
    ``workflowRun`` key, or a workflow run without a workflow id means no identity (never replaces, never replaced).
    """
    if not isinstance(item, dict) or _is_status_context(item) or _positive_id(item.get("databaseId")) is None:
        return None
    name, suite = item.get("name"), as_dict(item.get("checkSuite"))
    app = _positive_id(as_dict(suite.get("app")).get("databaseId"))
    if not isinstance(name, str) or not name.strip() or app is None or "workflowRun" not in suite:
        return None
    run = suite["workflowRun"]
    if run is None:
        return name, app, None
    workflow = _positive_id(as_dict(as_dict(run).get("workflow")).get("databaseId"))
    return None if workflow is None else (name, app, workflow)


def latest_check_attempts(contexts: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    """``(kept, superseded)``: only the highest-``databaseId`` attempt of each ``(name, app, workflow)`` check run counts.

    ``kept`` preserves input order (status contexts and identity-less check runs always stay); ``superseded`` holds
    one ``{name, conclusion, id}`` per dropped lower-id attempt, sorted by ``id``. Never mutates ``contexts``.
    """
    latest: dict[tuple[str, int, Optional[int]], int] = {}
    for item in contexts:
        key = _attempt_key(item)
        if key is not None:
            latest[key] = max(latest.get(key, 0), item["databaseId"])
    kept: list[Any] = []
    superseded: list[dict[str, Any]] = []
    for item in contexts:
        key = _attempt_key(item)
        if key is not None and item["databaseId"] < latest[key]:
            superseded.append({"name": key[0], "conclusion": item.get("conclusion"), "id": item["databaseId"]})
        else:
            kept.append(item)
    return kept, sorted(superseded, key=lambda s: s["id"])


def effective_rollup_state(
    raw: Optional[str], *, failed: list[str], pending: list[str], approval_gates: list[str], truncated: bool,
    superseded: list[dict[str, Any]],
) -> Optional[str]:
    """``SUCCESS`` when a failing raw rollup is explained only by superseded failing attempts, else ``raw``.

    Requires a ``FAILURE`` / ``ERROR`` raw state, at least one superseded attempt with a failing conclusion, and no
    failed or pending counted check, no truncated contexts and no approval gate.
    """
    explained = any(str(s.get("conclusion") or "").upper() in _CHECK_FAIL for s in superseded)
    clean = not failed and not pending and not truncated and not approval_gates
    return "SUCCESS" if raw in ROLLUP_FAIL and explained and clean else raw


def gate_result(gate: dict[str, Any]) -> str:
    if not gate.get("ok"):
        return "error"
    return "ready" if gate.get("ready_to_merge") else "blocked"


def only_waiting_on_ci(gate: dict[str, Any]) -> bool:
    """A healthy gate whose sole blocker is still-pending CI: a wait, not a hold that needs attention."""
    blockers = list(gate.get("blockers") or [])
    return bool(gate.get("ok")) and len(blockers) == 1 and str(blockers[0]).startswith(_PENDING_CHECKS_PREFIX)


def unverified_formal_spec_gate(head: str, reason: str) -> dict[str, Any]:
    """A blocking gate whenever the pinned PR head cannot be checked in the registered checkout (the checkout's
    own ``HEAD`` never vouches for it: the PR head may add `formal_spec` hooks), including an unreadable one."""
    finding = f"required formal_spec hooks cannot be verified at PR head {head}: {reason}"
    return {"checked": False, "ok": False, "blocking": True, "head_sha": head, "formal_specs": [],
            "stale_formal_specs": [], "dead_cover_globs": [], "unresolved_sync_commits": [], "findings": [finding]}


_OVERLAP_WAIVER_REASON = "overlap_rebase_policy=conflicts_only; GitHub reports MERGEABLE"


def evaluate_overlap_rebase_drift(
    trunk_drift: Optional[dict[str, Any]],
    *,
    overlap_rebase_policy: str,
    mergeable_u: str,
    merge_state_u: str,
) -> Optional[dict[str, Any]]:
    """Apply the Merge Gate ``overlap_rebase_policy`` to an `assess_trunk_drift` result (pure, non-mutating).

    Only ``conflicts_only`` + ``policy == "overlap_rebase_required"`` + GitHub ``MERGEABLE`` (and a merge
    state other than ``DIRTY`` / ``CONFLICTING``) waives the rebase: ``policy`` becomes ``overlap_allowed`` and
    ``rebase_required`` ``False`` while ``overlapping_files`` / ``has_overlap`` are preserved. Any other policy
    value is treated as ``strict``; ``workflow_rebase_required``, ``generated_rebase_required`` and unknown
    mergeability are never waived. Any ``generated_overlapping_files`` entry (mixed hand-authored + generated
    overlap) or a ``generated_attr_checked`` other than ``True`` also keeps the rebase; a drift dict that omits
    ``generated_attr_checked`` predates the attribute lookup and is judged on the other conditions.
    """
    if not isinstance(trunk_drift, dict):
        return trunk_drift
    effective = "conflicts_only" if overlap_rebase_policy == "conflicts_only" else "strict"
    out = dict(trunk_drift)
    github_mergeable = mergeable_u == "MERGEABLE" and merge_state_u not in {"DIRTY", "CONFLICTING"}
    no_generated_overlap = (
        not out.get("generated_overlapping_files") and out.get("generated_attr_checked", True) is True
    )
    waive = (
        effective == "conflicts_only"
        and bool(out.get("ok"))
        and out.get("policy") == "overlap_rebase_required"
        and github_mergeable
        and no_generated_overlap
    )
    if waive:
        out["policy"] = "overlap_allowed"
        out["rebase_required"] = False
    out["overlap_rebase_policy"] = effective
    out["overlap_waived"] = waive
    out["waiver_reason"] = _OVERLAP_WAIVER_REASON if waive else None
    return out


MERGEABLE_RETRY_DELAY_S = 1.5


def should_retry_mergeable(
    overlap_rebase_policy: str, trunk_drift: Optional[dict[str, Any]], mergeable_u: str,
) -> bool:
    return (
        overlap_rebase_policy == "conflicts_only"
        and mergeable_u == "UNKNOWN"
        and isinstance(trunk_drift, dict)
        and trunk_drift.get("policy") == "overlap_rebase_required"
    )


def gate_conflicts(
    categories: dict[str, list[str]], mergeable_u: str, merge_state_u: str, trunk_drift: Optional[dict[str, Any]],
) -> None:
    if mergeable_u == "CONFLICTING" or merge_state_u in {"DIRTY", "CONFLICTING"}:
        categories["conflicts"].append("PR has merge conflicts")
    if trunk_drift and trunk_drift.get("ok") and trunk_drift.get("rebase_required"):
        files = trunk_drift.get("workflow_files") or trunk_drift.get("overlapping_files") or []
        categories["conflicts"].append(
            f"Trunk drift requires rebase ({trunk_drift.get('policy')}): "
            + (", ".join(files[:10]) if files else f"{trunk_drift.get('trunk_ref')} moved")
        )


def gate_ci(
    categories: dict[str, list[str]],
    failed: list[str],
    pending: list[str],
    contexts_truncated: bool,
    *,
    merge_blocked_by_rollup: bool,
    head_rollup_state: Optional[str],
    formal_spec_gate: Optional[dict[str, Any]] = None,
) -> None:
    if formal_spec_gate and formal_spec_gate.get("blocking"):
        categories["ci_failed"].extend(f"formal_spec gate: {f}" for f in formal_spec_gate.get("findings") or [])
    if failed:
        categories["ci_failed"].append("Failed checks: " + ", ".join(failed))
    if contexts_truncated:
        categories["ci_failed"].append(f"Check contexts exceed {PR_GATE_MAX_PAGES} pages; check status is incomplete")
    if merge_blocked_by_rollup:
        categories["ci_failed"].append(f"Merge blocked with head statusCheckRollup={head_rollup_state}")
    if pending:
        categories["ci_pending"].append(_PENDING_CHECKS_PREFIX + ", ".join(pending))


def is_merge_blocked_by_gate(
    merge_state_u: str,
    failed: list[str],
    pending: list[str],
    contexts_truncated: bool,
    head_rollup_state: Optional[str],
) -> bool:
    """``BLOCKED`` with green CI: branch protection, a ruleset or a required review holds the merge."""
    return (
        merge_state_u == "BLOCKED"
        and not failed
        and not pending
        and not contexts_truncated
        and head_rollup_state not in ROLLUP_FAIL
    )


def gate_human_approval(
    categories: dict[str, list[str]],
    state: Any,
    state_u: str,
    is_draft: bool,
    review_decision_u: str,
    approval_gates: list[str],
    *,
    merge_blocked_by_gate: bool = False,
) -> None:
    if state_u != "OPEN":
        categories["human_approval"].append(f"PR state is {state}")
    if is_draft:
        categories["human_approval"].append("PR is still a draft")
    if review_decision_u in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        categories["human_approval"].append(f"Review decision is {review_decision_u}")
    if approval_gates:
        categories["human_approval"].append("Approval gate required: " + ", ".join(approval_gates))
    if merge_blocked_by_gate:
        categories["human_approval"].append("Merge blocked by branch protection, ruleset, or required review (mergeStateStatus=BLOCKED)")


FORGE_MERGEABLE = {True: "MERGEABLE", False: "CONFLICTING", None: "UNKNOWN"}
FORGE_REVIEW = {True: "APPROVED", False: "REVIEW_REQUIRED", None: None}


def forge_thread(thread: Any) -> dict[str, Any]:
    return {"id": thread.thread_id, "path": thread.path, "author": thread.author, "is_review_bot": thread.is_review_bot,
            "comment_id": thread.comment_id, "body": _thread_snippet(thread.body)}


def forge_gate_categories(state: ChangeState, trunk_drift: Optional[dict[str, Any]],
                          formal_spec_gate: Optional[dict[str, Any]]) -> dict[str, list[str]]:
    """Pure: the `BLOCKER_CATEGORIES` of a forge-neutral `ChangeState` (GitLab / local), same wording as GitHub."""
    checks = {s: [c.name for c in state.checks if c.status == s] for s in ("fail", "pending")}
    categories: dict[str, list[str]] = {cat: [] for cat in BLOCKER_CATEGORIES}
    gate_conflicts(categories, FORGE_MERGEABLE[state.mergeable], "", trunk_drift)
    if state.review_threads:
        categories["review_threads"].append(f"Unresolved review threads ({len(state.review_threads)})")
    gate_ci(categories, checks["fail"], checks["pending"], False, merge_blocked_by_rollup=False,
             head_rollup_state=None, formal_spec_gate=formal_spec_gate)
    gate_human_approval(categories, state.state.upper(), state.state.upper(), state.draft,
                         str(FORGE_REVIEW[state.approved] or ""), [])
    return categories


_FORGE_DETAIL_STATUS = {"pass": "pass", "fail": "fail", "pending": "queued", "skipped": "skipped"}


def forge_check_detail(check: ChangeCheck) -> dict[str, Any]:
    return {"name": check.name, "status": _FORGE_DETAIL_STATUS[check.status], "optional": check.optional,
            "duration_s": check.duration_s, "url": check.url}
