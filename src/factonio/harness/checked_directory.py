"""Checked directory opens shared by the Harness's private stores (failure logs, throwaway checkout roots).

`owned_dir` is the pure decision on ``stat`` metadata; `open_checked_dir` opens a path (or a name relative to a
verified parent descriptor) exactly once without following symlinks and applies that decision to the descriptor's
own ``fstat``. Each caller keeps its own masks, error text and recovery strategy.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Optional

DIR_OPEN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
Ident = tuple[int, int]


def owned_dir(st: os.stat_result, forbidden_bits: int, ident: Optional[Ident], need: int = 0) -> bool:
    """Whether ``st`` is a real directory owned by the current uid, with none of ``forbidden_bits``, all of ``need``
    and (when given) the ``(st_dev, st_ino)`` identity ``ident``."""
    return (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & forbidden_bits
            and st.st_mode & need == need and ident in (None, (st.st_dev, st.st_ino)))


def open_checked_dir(parent_fd: Optional[int], name: str | Path, forbidden_bits: int, ident: Optional[Ident],
                     need: int, error: str) -> int:
    """The live descriptor of ``name`` (relative to ``parent_fd`` when given) opened once with `DIR_OPEN` and
    accepted by `owned_dir` on its own ``fstat``; the open's own `OSError` propagates unchanged, and a rejected
    descriptor is closed before `PermissionError` (``error``) is raised."""
    fd = os.open(name, DIR_OPEN, dir_fd=parent_fd)
    try:
        accepted = owned_dir(os.fstat(fd), forbidden_bits, ident, need)
    except BaseException:
        os.close(fd)
        raise
    if accepted:
        return fd
    os.close(fd)
    raise PermissionError(error)
