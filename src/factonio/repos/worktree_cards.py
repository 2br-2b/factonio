"""Worktree porcelain listings, active Kanban card ownership, audit safety buckets, and fail-closed removal refusals."""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable, Optional

from ..foundation.git_cli import git_err
from ..foundation.store_kanban import open_kanban_ro, resolve_kanban_db_path, table_columns
from ..foundation.validators import normalize_repo
from ..foundation.vocabulary import INACTIVE_CARD_STATUSES

# Patch seams (`factonio.repos._run_gh`, ...) resolve through the package facade at call time.
_facade = sys.modules[__package__]


Refusal = tuple[Optional[tuple[str, str]], str, Optional[str]]
MANAGED_WORKTREE_RE = re.compile(r"\At_[0-9a-f]+\Z")  # a Factonio Build workspace name: `.worktrees/t_<hex>`
# `_recheck_before_removal`: ``(hold, dropped_scratch, kanban_error)``.
Recheck = tuple[Optional[tuple[str, str]], list[str], Optional[str]]


def _apply_porcelain_line(current: dict[str, Any], key: str, value: str) -> None:
    if key == "HEAD":
        current["head_sha"] = value
    elif key == "branch":
        current["branch"] = value[len("refs/heads/"):] if value.startswith("refs/heads/") else value
    elif key in ("detached", "bare"):
        current[key] = True
    elif key in ("locked", "prunable"):
        current[key] = value or True


def parse_worktree_porcelain(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in text.splitlines():
        blank = not line.strip()
        key, _, value = line.partition(" ")
        if blank or key == "worktree":
            if current:
                entries.append(current)
            current = {} if blank else {"path": value}
        else:
            _apply_porcelain_line(current, key, value)
    if current:
        entries.append(current)
    return entries


def summarize_dirty_state(tracked: list[str], ignored_data: list[str], scratch: list[str]) -> tuple[str, str]:
    wip = len(tracked) + len(ignored_data)
    if wip:
        dirty = f"wip:{wip}"
        parts = []
        if tracked:
            parts.append(f"{len(tracked)} tracked edit(s)")
        if ignored_data:
            parts.append(f"{len(ignored_data)} ignored local data file(s), e.g. {ignored_data[0]}")
        return dirty, f"uncommitted work ({dirty}: {', '.join(parts)})"
    if scratch:
        return f"scratch:{len(scratch)}", ""
    return "clean", ""


def default_kanban_db_path() -> Optional[Path]:
    try:
        return resolve_kanban_db_path()
    except Exception:
        return None


def query_active_cards(
    kanban_db_path: Optional[Path], *, required: bool = False
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Read-only list of non-terminal Kanban cards plus an error when ownership cannot be verified.

    A missing DB only means "no cards" when ``required`` is false; destructive callers pass
    ``required=True`` whenever the DB is expected to exist, so a vanished/unreadable DB fails closed.
    """
    if kanban_db_path is None:
        return [], ("cannot resolve kanban.db path" if required else None)
    if not Path(kanban_db_path).is_file():
        if required:
            return [], f"{kanban_db_path} is missing or not a regular file"
        return [], None
    try:
        conn = open_kanban_ro(kanban_db_path)
    except (sqlite3.Error, OSError) as exc:
        return [], f"cannot open {kanban_db_path}: {exc}"
    if conn is None:  # vanished between the check above and the open
        return [], (f"{kanban_db_path} is missing or not a regular file" if required else None)
    try:
        with closing(conn):
            cols = table_columns(conn, "tasks", strict=True)
            if not {"id", "status"} <= cols:
                return [], f"{kanban_db_path} has no tasks(id, status) table"
            select = ", ".join(c if c in cols else f"NULL AS {c}"
                               for c in ("id", "status", "workspace_path", "workspace_kind", "branch_name"))
            placeholders = ", ".join("?" for _ in INACTIVE_CARD_STATUSES)
            rows = conn.execute(
                f"SELECT {select} FROM tasks WHERE status NOT IN ({placeholders})",
                INACTIVE_CARD_STATUSES,
            ).fetchall()
            return [dict(r) for r in rows], None
    except sqlite3.Error as exc:
        return [], f"cannot query {kanban_db_path}: {exc}"


def release_board(db_path: Optional[Path], named: bool) -> tuple[Optional[Path], bool]:
    """``(board path, required)``, resolved once per release: a board that existed (even as a dangling symlink) or
    was ``named`` explicitly stays required, so its later disappearance fails closed instead of reading as empty."""
    return db_path, named or db_path is None or os.path.lexists(db_path)


def active_kanban_cards(kanban_db_path: Optional[Path]) -> list[dict[str, Any]]:
    return query_active_cards(kanban_db_path)[0]


def _path_forms(path: str | Path) -> set[Path]:
    """Lexically-normalized absolute path plus its symlink-resolved real path."""
    lexical = Path(os.path.abspath(os.path.expanduser(str(path))))
    forms = {lexical}
    try:
        forms.add(lexical.resolve())
    except (OSError, RuntimeError):
        pass
    return forms


def is_within(inner: str | Path, outer: str | Path, *, strict: bool = False) -> bool:
    """Whether ``inner`` is (strictly, if asked) inside ``outer``, comparing lexical and real paths."""
    outer_forms, inner_forms = _path_forms(outer), _path_forms(inner)
    if strict and outer_forms & inner_forms:
        return False
    return any(i.is_relative_to(o) for i in inner_forms for o in outer_forms)


def _managed_workspace(card: dict[str, Any]) -> bool:
    """Whether ``card``'s workspace is a Kanban-managed one (a ``scratch`` workspace or a ``t_<hex>`` directory such
    as ``<repo>/.worktrees/t_<hex>``) that owns everything below it; never a repository checkout (a ``dir`` card on
    ``<repo>`` owns only ``<repo>`` itself)."""
    ws = Path(str(card.get("workspace_path")))
    managed = card.get("workspace_kind") == "scratch" or bool(MANAGED_WORKTREE_RE.fullmatch(ws.name))
    return managed and not (ws / ".git").is_dir()


def match_active_card(cards: list[dict[str, Any]], wt_path: Path, branch: Optional[str]) -> Optional[dict[str, Any]]:
    """Active card whose workspace is ``wt_path``, lies anywhere inside it, or is a managed workspace
    (`_managed_workspace`) containing it (else matching branch)."""
    nested: Optional[dict[str, Any]] = None
    for card in cards:
        ws = card.get("workspace_path")
        if ws and is_within(str(ws), wt_path):
            if not is_within(str(ws), wt_path, strict=True):
                return card
            nested = nested or card
        elif ws and is_within(wt_path, str(ws), strict=True) and _managed_workspace(card):
            nested = nested or card
    if nested is not None:
        return nested
    if branch:
        for card in cards:
            if branch in local_branch_names(card.get("branch_name")):
                return card
    return None


def local_branch_names(ref: Any, remotes: Iterable[str] = ("origin",)) -> frozenset[str]:
    """Pure: ``ref`` plus every local branch name it may qualify (``refs/heads/<b>``, ``heads/<b>``,
    ``refs/remotes/<remote>/<b>``, ``remotes/<remote>/<b>``, and ``<remote>/<b>`` for a ``remotes`` name), so no
    qualified spelling slips past a branch-name comparison; empty for a non-string or empty ``ref``."""
    if not isinstance(ref, str) or not ref:
        return frozenset()
    names = {ref}
    for prefix in ("refs/heads/", "heads/"):
        if ref.startswith(prefix):
            names.add(ref[len(prefix):])
    for prefix in ("refs/remotes/", "remotes/", ""):
        if ref.startswith(prefix):
            tail = ref[len(prefix):]
            known = {*remotes, tail.split("/", 1)[0]} if prefix else set(remotes)
            names.update(tail[len(r) + 1:] for r in known if r and tail.startswith(f"{r}/"))
    return frozenset(n for n in names if n)


def origin_full_repo(main_path: Path) -> Optional[str]:
    proc = _facade._run_git_ro(["remote", "get-url", "origin"], cwd=main_path)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return normalize_repo(proc.stdout.strip())[0]
    except ValueError:
        return None


def _hold_bucket_for(entry: dict[str, Any], dirty: str, pr_state: str) -> Optional[tuple[str, str]]:
    if dirty.startswith("wip:"):
        return "hold-wip", str(entry.get("dirty_reason") or f"uncommitted work ({dirty})")
    if entry.get("active_card"):
        where = f" via nested workspace {entry['active_card_workspace']}" if entry.get("active_card_workspace") else ""
        return "hold-active-card", f"active card {entry['active_card']} ({entry.get('active_card_status') or 'active'}){where}"
    if pr_state in ("OPEN", "DRAFT"):
        return "hold-open-pr", f"open PR {entry['pr'].split('/')[0]}"
    return None


def _structural_review_bucket(entry: dict[str, Any]) -> Optional[tuple[str, str]]:
    nested = entry.get("nested") or []
    if nested:
        more = f" (+{len(nested) - 1} more)" if len(nested) > 1 else ""
        return "review", f"contains nested worktree/repository {nested[0]}{more}; removal would delete it"
    if entry.get("locked"):
        return "review", "worktree is locked"
    if entry.get("prunable") or entry.get("exists") is False:
        return "review", "worktree directory is missing or prunable"
    return None


def _merge_bucket(entry: dict[str, Any], dirty: str, pr_state: str) -> tuple[str, str]:
    clean = dirty == "clean" or dirty.startswith("scratch:")
    if clean and (entry.get("merged") is True or pr_state in ("MERGED", "CLOSED")):
        return "safe", ""
    if entry.get("merged") is None:
        return "review", "merge state unknown (base ref unresolved)"
    return "review", "not merged into base and no merged/closed PR"


def bucket_for(entry: dict[str, Any], owned_missing: bool = False) -> tuple[str, str]:
    """``owned_missing``: the registration's path is gone and owned (`owned_worktree_label`), so only its admin dir
    remains; unless locked or owned by an active card it is ``safe`` to prune (targeted, never repository-wide)."""
    if owned_missing and not entry.get("active_card") and not entry.get("locked"):
        return "safe", ""
    dirty = str(entry.get("dirty") or "")
    pr_state = str(entry.get("pr_state") or "").upper()
    return (
        _hold_bucket_for(entry, dirty, pr_state)
        or _structural_review_bucket(entry)
        or _merge_bucket(entry, dirty, pr_state)
    )


def linked_worktree_admin_dir(wt_path: Path, main_path: Path) -> Optional[Path]:
    """Admin dir named by ``wt_path/.git`` if it lies under ``main_path``'s ``worktrees/``; else ``None``."""
    marker = wt_path / ".git"
    if marker.is_symlink() or not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    admin = Path(text[len("gitdir:"):].strip())
    if not admin.is_absolute():
        admin = (wt_path / admin)
    common = _facade._run_git_ro(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=main_path)
    if common.returncode != 0 or not common.stdout.strip():
        return None
    worktrees_root = Path(common.stdout.strip()).resolve() / "worktrees"
    try:
        admin.resolve().relative_to(worktrees_root)
    except ValueError:
        return None
    return admin


def live_worktree_listing(main_path: Path) -> tuple[list[dict[str, Any]], Optional[str]]:
    listing = _facade._run_git_ro(["worktree", "list", "--porcelain"], cwd=main_path)
    if listing.returncode != 0:
        return [], git_err(listing, "worktree list")
    return parse_worktree_porcelain(listing.stdout), None


def live_worktree_entry(main_path: Path, wt_path_str: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Current porcelain entry for ``wt_path_str`` (``None`` if unregistered) or an error string."""
    entries, err = live_worktree_listing(main_path)
    if err:
        return None, err
    return next((e for e in entries if e.get("path") == wt_path_str), None), None


def _checkout_layout_refusal(wt_path: Path, main_path: Path) -> Optional[Refusal]:
    wt_resolved, main_resolved = wt_path.resolve(), main_path.resolve()
    if wt_resolved == main_resolved or main_resolved.is_relative_to(wt_resolved):
        return None, "refusing rmtree: path is or contains the main checkout", None
    admin = linked_worktree_admin_dir(wt_path, main_path)
    if admin is None:
        return None, "refusing rmtree: not a linked worktree of this repository", None
    if admin.exists():
        # Admin dir (and any lock file in it) still present: git did not release this worktree.
        return None, f"refusing rmtree: worktree admin dir still exists ({admin})", None
    return None


def _nested_worktree_refusal(registered: list[dict[str, Any]], wt_path: Path) -> Optional[Refusal]:
    for other in registered:
        if other.get("path") and is_within(other["path"], wt_path, strict=True):
            return (("review", f"contains nested worktree {other['path']}; removal would delete it"), "", None)
    return None


def nested_repo_refusal(wt_path: Path) -> Optional[Refusal]:
    for root, dirs, files in os.walk(wt_path):
        if Path(root) != wt_path and (".git" in dirs or ".git" in files):
            return (("review", f"contains nested repository {root}; removal would delete it"), "", None)
    return None


def _nested_path_refusal(wt_path: Path, main_path: Path) -> Optional[Refusal]:
    registered, list_err = live_worktree_listing(main_path)
    if list_err:
        return None, f"refusing rmtree: {list_err}", None
    return _nested_worktree_refusal(registered, wt_path) or nested_repo_refusal(wt_path)


def _kanban_leftover_refusal(
    wt_path: Path, branch: Optional[str], db_path: Optional[Path], db_required: bool
) -> Optional[Refusal]:
    cards, kanban_err = query_active_cards(db_path, required=db_required)
    if kanban_err:
        return (
            ("hold-active-card", f"active-card ownership could not be verified (fail closed): {kanban_err}"),
            "", kanban_err,
        )
    card = match_active_card(cards, wt_path, branch)
    if card:
        return (("hold-active-card", f"active card {card.get('id')} claimed leftover directory"), "", None)
    return None


def fallback_refusal(
    wt_path: Path, main_path: Path, branch: Optional[str], db_path: Optional[Path], db_required: bool
) -> Optional[Refusal]:
    """Why leftover files of a git-de-registered worktree must NOT be rmtree'd, or ``None`` if allowed.

    Returns ``(hold, error_text, kanban_error)``.
    """
    return (
        _checkout_layout_refusal(wt_path, main_path)
        or _nested_path_refusal(wt_path, main_path)
        or _kanban_leftover_refusal(wt_path, branch, db_path, db_required)
    )


STRIP_REFUSAL = ("refusing --strip-regenerable: shutil.rmtree is not protected against symlink attacks on this "
                 "platform")

STRIP_LOCKED = "locked (git worktree lock)"


def lock_held(lock: Path) -> bool:
    """Whether the ``git worktree lock`` file ``lock`` exists (fail closed: one that cannot be checked counts)."""
    try:
        os.lstat(lock)
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def strip_skip_reason(raw: dict[str, Any], admin: Optional[Path], registered: set[Path],
                       board: tuple[Optional[Path], bool], kanban_errors: list[str]) -> Optional[str]:
    """Why a listed worktree (its `_linked_worktree_admin_dir` ``admin``) is never stripped, else ``None``."""
    wt_path = Path(raw["path"])
    if raw.get("bare") or wt_path.is_symlink() or not wt_path.is_dir():
        return "missing, bare or not a real directory"
    if wt_path.resolve() in registered:
        return "registered checkout"
    if raw.get("prunable") or admin is None or not admin.is_dir():
        # Without its own ``.git`` file git status walks up to an enclosing (or reads a standalone) repository.
        return "not a live linked worktree of this checkout"
    if lock_held(admin / "locked"):  # taken since the listing
        return STRIP_LOCKED
    cards, err = query_active_cards(board[0], required=board[1])
    if err:
        kanban_errors.extend([err] if err not in kanban_errors else [])
        return "active-card ownership could not be verified (fail closed)"
    card = match_active_card(cards, wt_path, raw.get("branch"))
    return f"active card {card.get('id')}" if card else None
