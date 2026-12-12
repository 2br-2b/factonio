"""Stdlib-only Change references (`owner/repo#N`, PR / MR URLs, JSON card fields) and the Unit Retry / closure
key helpers built on them."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional


# A Change target keeps its complete repository path (`owner/repo` or a GitLab `group/subgroup/.../repo`); a
# `path#N` / `path!N` reference starts a token, so it never matches the tail of a longer path. It is only searched
# before a token's first `://`, so it never matches inside a URL's path, query or fragment either.
_PR_REF_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)[#!]([1-9][0-9]{0,17})(?![0-9])")
# Structured `published_pr` / `pr_url` values must be exactly one GitHub PR or GitLab MR URL (fullmatch).
_PR_URL_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]{0,17})"),
    re.compile(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)/-/merge_requests/([1-9][0-9]{0,17})"),
)
# Free text is scanned token by token: a whitespace-delimited token, or a markdown link `[label](target)` that
# starts one. Only a token / link target that, once its outer wrappers are stripped, is exactly one PR URL counts,
# so a PR URL embedded in another URL's path or query string never does.
_TEXT_TOKEN_RE = re.compile(r"(?<!\S)[(<{\"'`*_~]*\[[^\]\n]*\]\(([^\s()]+)\)|\S+")
_TOKEN_WRAPPERS = "()<>[]{}\"'`*_~.,;:!?"
# Necessary substrings of any `_PR_URL_RES` match and of any `_PR_REF_RE` match: text without them holds no reference.
_URL_HINTS: tuple[tuple[str, str], ...] = (("https://github.com/", "/pull/"), ("https://", "/-/merge_requests/"))
_REF_HINT_RE = re.compile(r"/[A-Za-z0-9_.-]+[#!][1-9]")


def parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _change_target(repo: str, number: int, url: Optional[str]) -> dict[str, Any]:
    """A numbered Change target; ``url`` only when the card carried a real forge URL (never synthesized here, so a
    non-GitHub target never gets a github.com link; shells resolve it through ``ForgeAdapter.change_url``)."""
    return {"repo": repo, "number": number, "change_id": number, "url": url}


def _change_url_target(text: str) -> Optional[dict[str, Any]]:
    for pattern in _PR_URL_RES:
        m = pattern.fullmatch(text)
        if m:
            return _change_target(m.group(1), int(m.group(2)), m.group(0))
    return None


def extract_pr_ref(task: dict[str, Any], runs: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    for r in reversed(runs):
        meta = parse_json_dict(r.get("metadata"))
        pr_url = meta.get("published_pr") or meta.get("pr_url")
        found = _change_url_target(pr_url) if isinstance(pr_url, str) else None
        if found:
            return found
        pr_num = positive_int(meta.get("pr_number"))
        pr_repo = meta.get("repo")
        if pr_num is not None and pr_repo:
            return _change_target(str(pr_repo), pr_num, None)
    return pr_ref_from_text(task)


def _may_hold_url(text: str) -> bool:
    return any(scheme in text and path in text for scheme, path in _URL_HINTS)


def pr_ref_from_text(task: dict[str, Any]) -> Optional[dict[str, Any]]:
    blob = f"{task.get('title') or ''}\n{task.get('body') or ''}\n{task.get('result') or ''}"
    if _may_hold_url(blob):
        for tok in _TEXT_TOKEN_RE.finditer(blob):
            found = _change_url_target((tok.group(1) or tok.group(0)).strip(_TOKEN_WRAPPERS))
            if found:
                return found
    if _REF_HINT_RE.search(blob) is None:
        return None
    for word in blob.split():
        m_ref = _PR_REF_RE.search(word.partition("://")[0])
        if m_ref:
            return _change_target(m_ref.group(1), int(m_ref.group(2)), None)
    return None


# --- Unit, Retry and Workstream closure (pure projections; no new tables) --------------------------


def positive_int(value: Any) -> Optional[int]:
    return value if type(value) is int and value >= 1 else None


def task_run_count(runs_by_task: Mapping[Any, Any], task_id: Any) -> int:
    runs = runs_by_task.get(task_id)
    return len(runs) if isinstance(runs, (list, tuple)) else 0


def retry_entry(workstream: str, unit: str, card_ids: list[Any], runs: Mapping[Any, Any], limit: Optional[int]) -> dict[str, Any]:
    run_count = sum(task_run_count(runs, tid) for tid in card_ids)
    executions = sum(max(task_run_count(runs, tid), 1) for tid in card_ids)
    retries = max(0, executions - 1)
    return {
        "workstream": workstream,
        "unit": unit,
        "card_ids": [str(tid) for tid in card_ids],
        "card_count": len(card_ids),
        "run_count": run_count,
        "executions": executions,
        "retries": retries,
        "max_retries": limit,
        "retries_remaining": max(0, limit - retries) if limit is not None else None,
        "budget_exhausted": retries >= limit if limit is not None else None,
    }


def counted_cards(tasks: Any, runs_by_task: Mapping[Any, Any]) -> list[Mapping[str, Any]]:
    """Mapping tasks with an id, minus cancelled cards that never ran (a card that ran always counts)."""
    out: list[Mapping[str, Any]] = []
    for task in tasks if isinstance(tasks, (list, tuple)) else []:
        if not isinstance(task, Mapping) or task.get("id") is None:
            continue
        if card_status(task) == "cancelled" and task_run_count(runs_by_task, task["id"]) == 0:
            continue
        out.append(task)
    return out


def check_unit_retry_budget(existing_unit_entry: Optional[Mapping[str, Any]], max_retries: Optional[int]) -> tuple[bool, str]:
    """May another Build card be spawned for a Unit? ``(allowed, reason)``, fail closed.

    No prior entry (or zero executions) is the initial Build: allowed. Otherwise the new card is retry
    number ``executions``; it needs a positive-int ``max_retries`` and ``executions <= max_retries``.
    """
    if existing_unit_entry is None:
        return True, ""
    executions = existing_unit_entry.get("executions") if isinstance(existing_unit_entry, Mapping) else None
    if type(executions) is not int or executions < 0:
        return False, "Unit retry summary is malformed (executions must be a non-negative integer)."
    if executions == 0:
        return True, ""
    limit = positive_int(max_retries)
    if limit is None:
        return False, (f"Retry budget unknown: max_retries {max_retries!r} is not a positive integer "
                       f"({executions} execution(s) so far).")
    if executions > limit:
        return False, (f"Retry budget exhausted: {executions - 1} of {limit} retries used; "
                       f"another Build would be retry {executions}.")
    return True, ""


def card_status(card: Mapping[str, Any]) -> str:
    return str(card.get("status") or "").strip().lower()


def card_pr_key(card: Mapping[str, Any]) -> Optional[tuple[str, int]]:
    pr = card.get("pr")
    number = positive_int(pr.get("number")) if isinstance(pr, Mapping) else None
    if number is None:
        return None
    repo = pr.get("repo") if isinstance(pr, Mapping) else None
    return (repo.strip().lower() if isinstance(repo, str) else "", number)


def merged_keys(merged_prs: Any) -> tuple[set[tuple[str, int]], set[int]]:
    keyed: set[tuple[str, int]] = set()
    repo_less: set[int] = set()
    for m in merged_prs if isinstance(merged_prs, (list, tuple)) else []:
        number = positive_int(m.get("number")) if isinstance(m, Mapping) else None
        if number is None:
            continue
        repo = m.get("repo")
        if repo is None:
            repo_less.add(number)
        elif isinstance(repo, str) and repo.strip():
            keyed.add((repo.strip().lower(), number))
    return keyed, repo_less


def closure(closed: bool, reason: str, *, units_total: int, merged_units: int, active: int) -> dict[str, Any]:
    return {"closed": closed, "reason": reason if closed else None, "units_total": units_total,
            "merged_units": merged_units, "active_cards": active}
