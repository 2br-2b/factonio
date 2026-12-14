"""Issue deduplication: explicit duplicates, similar titles, linked open PRs, and active Kanban workstreams."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..foundation.store_kanban import (
    KANBAN_WORKSTREAM_COLUMN, open_kanban_ro, resolve_kanban_db_path, select_list, table_columns,
)
from ..foundation.validators import make_workstream, normalize_repo
from ..foundation.vocabulary import INACTIVE_CARD_STATUSES
from .issue_text import issue_number_of, same_repo


DEFAULT_SIMILARITY_THRESHOLD = 0.6

_INACTIVE_CARD_STATUSES = INACTIVE_CARD_STATUSES

_LINK_RE = re.compile(
    r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b\s*:?\s+(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(\d+)\b",
    re.IGNORECASE,
)
_LINK_URL_RE = re.compile(
    r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b\s*:?\s+<?https?://(?:www\.)?github\.com/"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)\b",
    re.IGNORECASE,
)
_DUPLICATE_OF_RE = re.compile(r"\bduplicate\s+of\s+(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(\d+)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "when", "not", "does", "doesn", "fails", "fail", "error", "bug", "issue",
    "from", "into", "after", "before", "this", "that", "are", "was", "will", "can", "cannot", "should",
    "on", "in", "of", "to", "a", "an", "is", "it", "be", "or", "by", "at", "as",
})


def _title_tokens(title: Any) -> set[str]:
    return {t for t in _TOKEN_RE.findall(str(title or "").lower()) if len(t) >= 3 and t not in _STOPWORDS}


def _similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _default_kanban_db() -> Optional[Path]:
    try:
        return resolve_kanban_db_path()
    except Exception:
        return None


def issue_workstream(repo_slug: str, issue_number: int) -> str:
    return make_workstream(repo_slug, issue_number=int(issue_number))


def _active_workstream_cards(kanban_db_path: Optional[Path], workstream: str) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Active cards for `workstream`. Only a genuinely absent kanban.db is an empty result; any other failure
    (unresolvable path, directory, dangling symlink, unreadable or corrupt file, missing `tasks` schema)
    returns an error so callers fail closed instead of treating the issue as unclaimed."""
    if kanban_db_path is None:
        return [], "cannot resolve the Kanban database path"
    path = Path(kanban_db_path)
    try:
        conn = open_kanban_ro(path, strict=True)
    except sqlite3.Error as exc:
        return [], str(exc)
    if conn is None:
        return [], None
    try:
        with closing(conn):
            cols = table_columns(conn, "tasks", strict=True)
            if not {"id", "status", KANBAN_WORKSTREAM_COLUMN} <= cols:
                return [], f"{path} has no Kanban tasks table"
            select = select_list(("id", "status", "title", "workstream", "assignee"), cols)
            marks = ", ".join("?" for _ in _INACTIVE_CARD_STATUSES)
            rows = conn.execute(
                f"SELECT {select} FROM tasks WHERE {KANBAN_WORKSTREAM_COLUMN} = ? AND status NOT IN ({marks}) ORDER BY id",
                (workstream, *_INACTIVE_CARD_STATUSES),
            ).fetchall()
            return [dict(r) for r in rows], None
    except sqlite3.Error as exc:
        return [], f"cannot query {path}: {exc}"


_ISSUE_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/\d+", re.IGNORECASE)


def _closing_ref_repo(ref: Mapping[str, Any]) -> Optional[str]:
    """`owner/name` of a `closingIssuesReferences` entry, or None when the reference does not say."""
    repo = ref.get("repository")
    if isinstance(repo, Mapping):
        nwo = str(repo.get("nameWithOwner") or "").strip()
        if nwo:
            return nwo
        owner = repo.get("owner")
        login = str((owner.get("login") if isinstance(owner, Mapping) else owner) or "").strip()
        name = str(repo.get("name") or "").strip()
        if login and name:
            return f"{login}/{name}"
    m = _ISSUE_URL_RE.search(str(ref.get("url") or ""))
    return m.group(1) if m else None


def _pr_links_issue(pr: Mapping[str, Any], number: int, full_repo: Optional[str]) -> Optional[str]:
    for ref in pr.get("closingIssuesReferences") or []:
        if not isinstance(ref, Mapping) or isinstance(ref.get("number"), bool) or ref.get("number") is None:
            continue
        try:
            ref_number = int(ref["number"])
        except (TypeError, ValueError):
            continue
        if ref_number == number and same_repo(_closing_ref_repo(ref), full_repo):
            return "closing_reference"
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    for regex in (_LINK_RE, _LINK_URL_RE):
        for m in regex.finditer(text):
            if int(m.group(2)) == number and same_repo(m.group(1), full_repo):
                return "closing_keyword"
    return None


def _collect_linked_prs(
    open_prs: Sequence[Mapping[str, Any]], number: int, full_repo: Optional[str]
) -> list[dict[str, Any]]:
    linked: list[dict[str, Any]] = []
    for pr in open_prs:
        how = _pr_links_issue(pr, number, full_repo)
        if how:
            linked.append({
                "number": pr.get("number"),
                "url": pr.get("url"),
                "head_sha": pr.get("headRefOid") or pr.get("head_sha"),
                "head_ref": pr.get("headRefName"),
                "is_draft": bool(pr.get("isDraft")),
                "match": how,
            })
    return linked


def _explicit_duplicates(body: str, number: int, full_repo: Optional[str]) -> list[dict[str, Any]]:
    duplicate_of: list[dict[str, Any]] = []
    for m in _DUPLICATE_OF_RE.finditer(body):
        other = int(m.group(2))
        if other != number and same_repo(m.group(1), full_repo) and all(d["number"] != other for d in duplicate_of):
            duplicate_of.append({"number": other, "reason": "explicit_duplicate_of", "score": 1.0})
    return duplicate_of


def _find_similar_issues(
    mine: set[str],
    open_issues: Sequence[Mapping[str, Any]],
    number: int,
    threshold: float,
    duplicate_of: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Title look-alikes, best first; an older look-alike is also appended to ``duplicate_of``."""
    similar: list[dict[str, Any]] = []
    for other_issue in open_issues:
        try:
            other_num = issue_number_of(other_issue)
        except ValueError:
            continue
        if other_num == number or other_issue.get("pull_request"):
            continue
        score = _similarity(mine, _title_tokens(other_issue.get("title")))
        if score >= threshold:
            similar.append({"number": other_num, "score": round(score, 3), "url": other_issue.get("url") or other_issue.get("html_url")})
            # The older issue is canonical; a newer look-alike is reported but never marks this one duplicate.
            if other_num < number and all(d["number"] != other_num for d in duplicate_of):
                duplicate_of.append({"number": other_num, "reason": "title_similarity", "score": round(score, 3)})
    similar.sort(key=lambda s: (-s["score"], s["number"]))
    return similar


def detect_duplicates_and_linked_prs(
    issue: Mapping[str, Any],
    *,
    repo_slug: Optional[str] = None,
    full_repo: Optional[str] = None,
    open_issues: Optional[Sequence[Mapping[str, Any]]] = None,
    open_prs: Optional[Sequence[Mapping[str, Any]]] = None,
    kanban_db_path: Optional[str | Path] = None,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> dict[str, Any]:
    """Find active `<slug>-i<N>` workstreams, open PRs that close the issue, and duplicate issues (read-only)."""
    number = issue_number_of(issue)
    if full_repo and not repo_slug:
        full_repo, repo_slug = normalize_repo(full_repo)
    threshold = float(similarity_threshold)
    if not 0.0 < threshold <= 1.0:
        raise ValueError("similarity_threshold must be in (0, 1]")

    workstream = issue_workstream(repo_slug, number) if repo_slug else None
    db = Path(kanban_db_path) if kanban_db_path else _default_kanban_db()
    cards, kanban_error = _active_workstream_cards(db, workstream) if workstream else ([], None)

    linked = _collect_linked_prs(open_prs or [], number, full_repo)
    duplicate_of = _explicit_duplicates(str(issue.get("body") or ""), number, full_repo)
    similar = _find_similar_issues(
        _title_tokens(issue.get("title")), open_issues or [], number, threshold, duplicate_of
    )

    return {
        "number": number,
        "workstream": workstream,
        "active_workstreams": cards,
        "in_progress": bool(cards),
        "kanban_error": kanban_error,
        "linked_prs": linked,
        "has_linked_pr": bool(linked),
        "duplicate_of": duplicate_of,
        "is_duplicate": bool(duplicate_of),
        "similar_issues": similar,
        "similarity_threshold": threshold,
    }
