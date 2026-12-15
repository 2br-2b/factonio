"""Positive proof that a checkout's git storage is self-contained, before any git process reads it (stdlib only).

Allowlist, never blocklist: a checkout is read only when its path and its registered root have no symlink component,
every entry of the root's ``.git`` directory is a real directory or regular file on its device (no symlink, FIFO,
socket or device node, within `MAX_STORAGE_ENTRIES`), and every pointer git follows from that storage (a linked
worktree's gitfile and ``commondir``) names a location inside it. Pointers that can only lead elsewhere (a main
``commondir``, ``objects/info/alternates``, ``info/grafts``, a config ``[include]``) are refused outright. Anything
not proven, including any ``OSError``, is ``None``: the caller reports ``unavailable`` and spawns nothing.
"""

from __future__ import annotations

import os
import re
import stat
from typing import NamedTuple, Optional

MAX_STORAGE_ENTRIES = 100_000
_POINTER_MAX_BYTES = 4096
_REFUSED_IN_COMMON = ("commondir", "objects/info/alternates", "objects/info/http-alternates", "info/grafts")
_INCLUDE_RE = re.compile(rb"\[\s*include", re.IGNORECASE)  # [include] / [includeIf "..."]: config from elsewhere


class GitStorage(NamedTuple):
    """The proven locations git is pinned to: the work tree, its git dir and the common dir holding the objects."""

    work_tree: str
    git_dir: str
    common_dir: str


def symlink_free(path: str) -> bool:
    """Whether no existing component of the absolute, normalized ``path`` is a symlink (``lstat``); a missing tail
    has none. Any other ``OSError`` is ``False``."""
    current = os.sep
    for part in path.split(os.sep):
        if not part:
            continue
        current = os.path.join(current, part)
        try:
            mode = os.lstat(current).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            return False
        if stat.S_ISLNK(mode):
            return False
    return True


def _is_dir(path: str) -> bool:
    return stat.S_ISDIR(os.lstat(path).st_mode)


def _pointer(path: str, prefix: str = "") -> Optional[str]:
    """The single-line target of a regular pointer file (``prefix`` stripped), else ``None``."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return None
    with open(path, "rb") as fh:
        raw = fh.read(_POINTER_MAX_BYTES + 1)
    text = raw.decode("utf-8", "strict")
    line = text[:-1] if text.endswith("\n") else text
    if len(raw) > _POINTER_MAX_BYTES or not line.startswith(prefix) or "\n" in line or "\0" in line:
        return None
    return line[len(prefix):].strip() or None


def _target(base: str, pointer: Optional[str]) -> Optional[str]:
    return None if pointer is None else os.path.normpath(os.path.join(base, pointer))


def _walk_contained(top: str) -> bool:
    """Every entry under ``top`` is a real directory on ``top``'s device or a regular file, within the budget."""
    device, stack, seen = os.lstat(top).st_dev, [top], 0
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                seen += 1
                if seen > MAX_STORAGE_ENTRIES:
                    return False
                if entry.is_dir(follow_symlinks=False):
                    if entry.stat(follow_symlinks=False).st_dev != device:
                        return False
                    stack.append(entry.path)
                elif not entry.is_file(follow_symlinks=False):
                    return False
    return True


def _linked_git_dir(checkout: str, common: str) -> Optional[str]:
    """The private git dir of the linked worktree ``checkout``: its gitfile must name ``<common>/worktrees/<id>``,
    whose ``commondir`` names ``common`` and whose ``gitdir`` names ``checkout``'s gitfile back."""
    git_dir = _target(checkout, _pointer(os.path.join(checkout, ".git"), "gitdir: "))
    if git_dir is None or os.path.dirname(git_dir) != os.path.join(common, "worktrees") or not _is_dir(git_dir):
        return None
    back = _target(git_dir, _pointer(os.path.join(git_dir, "gitdir")))
    shared = _target(git_dir, _pointer(os.path.join(git_dir, "commondir")))
    return git_dir if back == os.path.join(checkout, ".git") and shared == common else None


def _includes_elsewhere(*configs: str) -> bool:
    for path in configs:
        if os.path.lexists(path):
            with open(path, "rb") as fh:
                if _INCLUDE_RE.search(fh.read()):
                    return True
    return False


def _prove(checkout: str, root: str) -> Optional[GitStorage]:
    if not (symlink_free(checkout) and symlink_free(root) and _is_dir(checkout)):
        return None
    common = os.path.join(root, ".git")
    if not _is_dir(common) or any(os.path.lexists(os.path.join(common, p)) for p in _REFUSED_IN_COMMON):
        return None
    if not _walk_contained(common):  # before any pointer inside the storage is read
        return None
    git_dir = common if checkout == root else _linked_git_dir(checkout, common)
    if git_dir is None:
        return None
    configs = {os.path.join(common, "config"), os.path.join(common, "config.worktree"),
               os.path.join(git_dir, "config.worktree")}
    return None if _includes_elsewhere(*sorted(configs)) else GitStorage(checkout, git_dir, common)


def prove_storage(checkout: str, root: str) -> Optional[GitStorage]:
    """`GitStorage` of ``checkout`` (the registered ``root`` itself or a linked worktree of it, both absolute and
    normalized) when its git storage is proven self-contained (module docstring), else ``None``."""
    if not (os.path.isabs(checkout) and os.path.isabs(root)) or os.path.normpath(checkout) != checkout \
            or os.path.normpath(root) != root:
        return None
    try:
        return _prove(checkout, root)
    except (OSError, UnicodeDecodeError):
        return None
