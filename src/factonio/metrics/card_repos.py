"""Thread Card repo resolution over `kanban.db` rows (read-only): each workstream's repo, fix-round budget and
published / remote Change targets (`promote_published_cards`, `change_gate_targets`).

Patchable seams (``list_repos``, ``resolve_default_max_retries``, ``published_changes_from_trail``, ``logger``) are
looked up on the `metrics` facade at call time, so ``mock.patch("factonio.metrics.<name>")`` reaches them.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import sys
from pathlib import Path
from types import ModuleType
from collections.abc import Mapping
from typing import Any, Iterable, Optional, Sequence

from ..config.config import resolve_repo_max_retries
from ..foundation.registries import resolve_repo_forge_id
from ..foundation.validators import (
    OWNER_REPO_RE,
    SLUG_RE,
    is_full_sha,
    is_local_only_entry,
    safe_workstream_dirname,
    validate_repo_path,
)
from ..foundation.vocabulary import HOLDOUT_REDACTED, contains_holdout_reference
from .observation import PHASES, RunContext
from .workstream_summary.core import positive_int


def _facade() -> ModuleType:
    """The `metrics` package facade: patchable seams resolve there at call time."""
    return sys.modules[__name__.rpartition(".")[0]]


_REPO_STAMP_RE = re.compile(r"^- Repository: `([^`\n]+)`", re.MULTILINE)


_REPORT_NAME = "investigation.md"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def investigation_report_exists(runs_root: Path, workstream: str) -> bool:
    """True when ``<runs_root>/<safe workstream>/investigation.md`` is a non-empty regular file.

    Only the trusted ``runs_root`` anchor is resolved (``realpath``); the workstream directory and the report are
    opened relative to pinned descriptors with ``O_NOFOLLOW`` and checked with ``fstat``, so a card can never
    point this check at another path and a symlink, directory or FIFO reads as absent (``False``).
    """
    fds: list[int] = []
    try:
        fds.append(os.open(os.path.realpath(runs_root), _DIR_FLAGS))
        fds.append(os.open(safe_workstream_dirname(workstream), _DIR_FLAGS, dir_fd=fds[-1]))
        fds.append(os.open(_REPORT_NAME, _FILE_FLAGS, dir_fd=fds[-1]))
        st = os.fstat(fds[-1])
        return stat.S_ISREG(st.st_mode) and st.st_size > 0
    except (OSError, ValueError, NotImplementedError):
        return False
    finally:
        for fd in fds:
            os.close(fd)


def _card_repo(card: Mapping[str, Any]) -> Optional[str]:
    for target in (card.get("pr"), card.get("local_target")):
        repo = target.get("repo") if isinstance(target, Mapping) else None
        if isinstance(repo, str) and repo.strip():
            return repo.strip()
    return None


def _registered_repo(needle: Optional[str], repos: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The registry entry whose slug or ``owner/repo`` equals ``needle`` (case-insensitive)."""
    key = (needle or "").strip().lower()
    if not key:
        return None
    for slug, info in repos.items():
        if isinstance(info, Mapping) and key in (str(slug).lower(), str(info.get("repo") or "").lower()):
            return info
    return None


def _workstream_prefix_repo(workstream: str, repos: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """Longest registered ``slug-`` / ``owner-name-`` prefix of ``workstream`` (`make_workstream` naming)."""
    best: tuple[int, Optional[Mapping[str, Any]]] = (0, None)
    for slug, info in repos.items():
        if not isinstance(info, Mapping):
            continue
        for base in {SLUG_RE.sub("-", str(name).lower()).strip("-") for name in (slug, info.get("repo") or "")}:
            if base and (workstream == base or workstream.startswith(base + "-")) and len(base) > best[0]:
                best = (len(base), info)
    return best[1]


def _body_repo(card: Mapping[str, Any]) -> Optional[str]:
    """The orchestrator-stamped ``- Repository: `owner/repo``` line of a card body, else ``None``."""
    body = card.get("body")
    match = _REPO_STAMP_RE.search(body) if isinstance(body, str) else None
    return match.group(1).strip() if match else None


def _repo_needles(cards_newest_first: Sequence[Mapping[str, Any]], trail_repo: Optional[str]) -> Iterable[Optional[str]]:
    """The shared repo resolution chain: each card's PR / local target then ``- Repository:`` stamp, then the
    trail slug (the registered workstream prefix is the callers' last fallback)."""
    for card in cards_newest_first:
        yield _card_repo(card)
        yield _body_repo(card)
    yield trail_repo


def resolve_card_max_retries(
    workstream: str,
    cards_for_workstream: Sequence[Mapping[str, Any]],
    trail_repo: Optional[str],
    repos: Mapping[str, Any],
    default_max: Any,
) -> Optional[int]:
    """Retry budget of the workstream's registered repo: the newest card whose PR / local target or
    ``- Repository:`` stamp names a registered repo, else the trail slug, else the workstream prefix.

    ``None`` when no registered repo resolves or the configured budget is not a positive ``int``
    (``default_max`` is already ``None`` when config.yaml is corrupt or unreadable).
    """
    card_infos = (
        _registered_repo(needle, repos) for card in cards_for_workstream for needle in (_card_repo(card), _body_repo(card))
    )
    # Not `_repo_needles`: an empty (falsy) card-matched entry must still fall through to the trail slug.
    info = (
        next((i for i in card_infos if i is not None), None)
        or _registered_repo(trail_repo, repos)
        or _workstream_prefix_repo(workstream.lower(), repos)
    )
    if info is None:
        return None
    # A present key is authoritative (explicit null fails closed); only an omitted key inherits the default.
    return resolve_repo_max_retries(info, default_max=default_max)


def _repo_path(value: Any) -> Optional[str]:
    try:
        return validate_repo_path(value)
    except ValueError:
        return None


def resolve_workstream_repo(
    workstream: str,
    cards_for_workstream: Sequence[Mapping[str, Any]],
    trail_repo: Optional[str],
    repos: Mapping[str, Any],
) -> Optional[str]:
    """Public ``owner/repo`` of the workstream, PR or not: the first `_repo_needles` value that is (or names a
    registered slug of) a valid repo path, else the registered repo whose prefix names the workstream.

    Fails closed to ``None`` when nothing resolves or the first barrier-tainted candidate is reached (a
    ``HOLDOUT_REDACTED`` ``trail_repo`` marks a tainted newest trail slug: no older row or prefix stands in).
    """
    for needle in _repo_needles(cards_for_workstream, trail_repo):
        if needle is None:
            continue
        info = _registered_repo(needle, repos)
        candidate = info.get("repo") if info is not None else needle
        if needle == HOLDOUT_REDACTED or contains_holdout_reference(needle) or contains_holdout_reference(candidate):
            return None
        if (repo := _repo_path(candidate)) is not None:
            return repo
    info = _workstream_prefix_repo(workstream.lower(), repos)
    return _repo_path(info.get("repo")) if info is not None else None


def _observation_stamps(body: str) -> Iterable[str]:
    for line in body.splitlines():
        if line.startswith("- Repository:"):
            stamp = _REPO_STAMP_RE.match(line)
            yield stamp[1] if stamp else ""  # an invalid stamp must veto even a valid trail slug


def _observation_repo(cards: Sequence[Mapping[str, Any]], trail_repo: Optional[str],
                      repos: Mapping[str, Any]) -> Optional[str]:
    """Strict variant of Workstream resolution: every explicit stamp must name the same registered slug."""
    needles = [trail_repo] if trail_repo is not None else []
    for card in cards:
        body = card.get("body")
        if isinstance(body, str):
            needles.extend(_observation_stamps(body))
        for target in (card.get("pr"), card.get("local_target")):
            if target is not None:
                if not isinstance(target, Mapping) or not isinstance(target.get("repo"), str):
                    return None
                needles.append(target["repo"])
    selected = None
    for needle in needles:
        if not isinstance(needle, str) or not needle.strip() or contains_holdout_reference(needle):
            return None
        matches = [slug for slug, info in repos.items() if isinstance(info, Mapping)
                   and _repo_path(info.get("repo")) and _registered_repo(needle, {slug: info}) is not None]
        if len(matches) != 1 or selected not in (None, matches[0]):
            return None
        selected = matches[0]
    return selected


def _cards_by_workstream(cards: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    by_ws: dict[str, list[Mapping[str, Any]]] = {}
    for card in cards:
        ws = card.get("workstream")
        if isinstance(ws, str) and isinstance(card.get("id"), str):
            by_ws.setdefault(ws, []).append(card)
    return by_ws


def observation_workstream_repos(cards: Iterable[Mapping[str, Any]], trail_repos: Mapping[str, str],
                                 repos: Mapping[str, Any]) -> dict[str, Optional[str]]:
    """``{workstream: registered slug}`` from the complete Card set and explicit evidence only: ``None`` when the
    evidence is absent, prefix-only, ambiguous or conflicting."""
    return _matched_repos(_cards_by_workstream(cards), trail_repos, repos)


def _matched_repos(by_ws: Mapping[str, Sequence[Mapping[str, Any]]], trail_repos: Mapping[str, str],
                   repos: Mapping[str, Any]) -> dict[str, Optional[str]]:
    return {ws: _observation_repo(group, trail_repos.get(ws), repos) for ws, group in by_ws.items()}


def observation_run_keys(contexts: Iterable[RunContext], cards: Iterable[Mapping[str, Any]],
                         trail_repos: Mapping[str, str], repos: Mapping[str, Any], repo: Optional[str]) -> set[str]:
    """Reader handoff: scope board-proven runs using the complete Card set, never a page or a name prefix."""
    by_ws = _cards_by_workstream(cards)
    identities = {(ws, card["id"]) for ws, group in by_ws.items() for card in group}
    matched = _matched_repos(by_ws, trail_repos, repos)
    return {c.key for c in contexts if c.phase in PHASES and (c.workstream, c.task_id) in identities
            and matched[c.workstream] is not None and repo in (None, matched[c.workstream])}


def repo_inference_cards(snapshot: WorkstreamSnapshot, page_cards: Sequence[Mapping[str, Any]]) -> Sequence[Mapping[str, Any]]:
    """Newest-first cards for repo inference: the full workstream snapshot (never the ``limit`` page) when readable."""
    return list(reversed(snapshot[0])) if snapshot is not None else page_cards


def collect_card_prs_by_workstream(cards: Iterable[Mapping[str, Any]]) -> dict[str, set[tuple[str, int]]]:
    """``{workstream: {(owner/repo lowercase, pr_number)}}`` for the PRs present on each workstream's cards."""
    out: dict[str, set[tuple[str, int]]] = {}
    for card in cards:
        pr, workstream = card.get("pr"), card.get("workstream")
        if not isinstance(pr, Mapping) or not isinstance(workstream, str) or not workstream:
            continue
        repo, number = pr.get("repo"), positive_int(pr.get("number"))
        if isinstance(repo, str) and repo.strip() and number is not None:
            out.setdefault(workstream, set()).add((repo.strip().lower(), number))
    return out


def _published_match(target: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    """An exact ``(repo, branch, head_sha)`` match (repo case-insensitive, SHA lowercased; ``base_branch`` equal
    when both name one) of a local target against a published Change entry."""
    repo, branch, head, base = (target.get(k) for k in ("repo", "branch", "head_sha", "base_branch"))
    if not isinstance(repo, str) or not isinstance(branch, str) or not isinstance(head, str):
        return False
    if repo.strip().lower() != entry["repo"].lower() or branch != entry["branch"]:
        return False
    if head.strip().lower() != entry["head_sha"]:
        return False
    return not (isinstance(base, str) and base and entry.get("base_branch") and base != entry["base_branch"])


def promote_published_cards(
    cards: Iterable[dict[str, Any]], published_by_ws: Mapping[str, Sequence[Mapping[str, Any]]]
) -> None:
    """Stamp ``pr`` (``{repo, number, change_id, url, head_sha, published: True}``) onto each card without one whose
    dict ``local_target`` exactly matches one of its workstream's published Changes (`published_changes_from_trail`);
    ``local_target`` is kept. Pure and idempotent: mutates the freshly built card rows in place, no I/O."""
    for card in cards:
        target, workstream = card.get("local_target"), card.get("workstream")
        if card.get("pr") is not None or not isinstance(target, Mapping) or not isinstance(workstream, str):
            continue
        entry = next((e for e in published_by_ws.get(workstream) or () if _published_match(target, e)), None)
        if entry is not None:
            n = entry["change_id"]
            card["pr"] = {"repo": entry["repo"], "number": n, "change_id": n, "url": entry["url"],
                          "head_sha": entry["head_sha"], "published": True}


def lent_trail_conn(trail_conn: Optional[sqlite3.Connection]) -> dict[str, Any]:
    """``conn=`` for a `trail` reader only when the caller lends its open `trail.db` (patched seams keep their
    historical signature otherwise)."""
    return {"conn": trail_conn} if trail_conn is not None else {}


def promote_published_groups(
    workstream_ids: Sequence[str], trail_db: Optional[Path], *card_groups: Iterable[dict[str, Any]],
    trail_conn: Optional[sqlite3.Connection] = None,
) -> None:
    """`promote_published_cards` over every card group against the workstreams' published Changes (read-only)."""
    published = _facade().published_changes_from_trail(
        workstream_ids, db_path=trail_db, **lent_trail_conn(trail_conn)) if workstream_ids else {}
    if published:
        for group in card_groups:
            promote_published_cards(group, published)


def registered_repo_aliases(repos: Mapping[str, Any]) -> dict[str, str]:
    """Lowercase slug and ``owner/repo`` keys onto each registered repo's canonical ``owner/repo``."""
    aliases: dict[str, str] = {}
    for slug, info in repos.items():
        full = info.get("repo") if isinstance(info, Mapping) else None
        if isinstance(full, str) and OWNER_REPO_RE.match(full) and not contains_holdout_reference(full):
            aliases[str(slug).lower()] = full
            aliases[full.lower()] = full
    return aliases


_GATE_FORGES = ("github", "gitlab")


def _remote_repo_index(repos: Mapping[str, Any]) -> dict[str, tuple[str, str, str]]:
    """Lowercase ``owner/repo`` and slug keys onto ``(slug, forge, owner/repo)`` of each registered GitHub / GitLab repository
    (local-forge, local-only and unreadable entries are left out)."""
    index: dict[str, tuple[str, str, str]] = {}
    for slug, info in repos.items():
        if not isinstance(info, Mapping) or not isinstance(info.get("repo"), str) or is_local_only_entry(info):
            continue
        try:
            forge = resolve_repo_forge_id(info)
        except ValueError:
            continue
        if forge in _GATE_FORGES:
            hit = (str(info.get("slug") or slug), forge, info["repo"].strip())
            index[info["repo"].strip().lower()] = hit
            index.setdefault(str(slug).lower(), hit)
    return index


def change_gate_targets(cards: Iterable[Mapping[str, Any]], repos: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``{forge, repo, repo_slug, change_id, head_sha}`` of each distinct numbered remote Change (GitHub PR / GitLab MR) on
    ``cards`` whose repository is registered on a numbered forge; ``head_sha`` is the first full SHA in card order."""
    index = _remote_repo_index(repos)
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for card in cards:
        pr = card.get("pr")
        if not isinstance(pr, Mapping) or not isinstance(pr.get("repo"), str):
            continue
        hit, number = index.get(pr["repo"].strip().lower()), positive_int(pr.get("number"))
        if hit is None or number is None:
            continue
        target = out.setdefault((hit[0], number), {"forge": hit[1], "repo": hit[2], "repo_slug": hit[0],
                                                   "change_id": number, "head_sha": None})
        if target["head_sha"] is None and is_full_sha(pr.get("head_sha")):
            target["head_sha"] = str(pr["head_sha"]).lower()
    return list(out.values())


def open_gate_targets(entry: Mapping[str, Any], targets: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The `repos.kick_gate_refresh_if_due` targets of one `thread_cards` workstream ``entry``: none once it is
    ``closed``, else each of ``targets`` (`change_gate_targets`) flagged ``merged`` when its Change landed."""
    if entry.get("closed") is True:
        return []
    merged = {(str(m.get("repo") or "").lower(), m.get("number")) for m in entry.get("merged_prs") or ()
              if isinstance(m, Mapping)}
    return [{**t, "merged": (str(t["repo"]).lower(), t["change_id"]) in merged} for t in targets]


def registry_snapshot() -> tuple[Optional[dict[str, Any]], Any]:
    """``(repos, default_max_retries)`` read-only from the root profile; fail-closed ``(None, None)`` when the
    registry is unreadable (an absent ``repos.json`` reads as ``{}``)."""
    try:
        repos = _facade().list_repos()
        default_max = _facade().resolve_default_max_retries()
    except (ImportError, OSError, ValueError, TypeError) as exc:  # the enrichment degrades; /cards never fails
        _facade().logger.debug("factonio metrics: repo registry unavailable: %s", exc)
        return None, None
    return (repos if isinstance(repos, dict) else None), default_max


WorkstreamSnapshot = Optional[tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]]
