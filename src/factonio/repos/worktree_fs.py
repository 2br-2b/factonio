"""Race-safe directory-fd primitives: pinned, same-device, no-follow walks and unchanged-only removal."""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from pathlib import Path
from typing import Callable, Generator, Iterator, Optional, Sequence



def _is_real_entry(path: Path, want_dir: bool) -> bool:
    if path.is_symlink():
        return False
    return path.is_dir() if want_dir else path.is_file()


def is_real_path_chain(rel: str, worktree_path: Path) -> bool:
    """Never follow symlinks: validate the FULL reported path (not just a matched prefix). Every ancestor must be a
    real directory and the reported leaf a real directory ("/"-suffixed) or regular file, so a symlink anywhere in
    the path never authorizes removal."""
    parts = [p for p in rel.strip("/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return False
    leaf_is_dir = rel.endswith("/")
    current = worktree_path
    for i, part in enumerate(parts):
        current = current / part
        if not _is_real_entry(current, want_dir=(leaf_is_dir or i < len(parts) - 1)):
            return False
    return True


ROOT_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
SUBDIR_FLAGS = ROOT_DIR_FLAGS | getattr(os, "O_NOFOLLOW", 0)


def plain_subdirs(fd: int) -> Optional[list[str]]:
    """Subdirectory names of the directory ``fd``; None when it holds a symlink or special file."""
    subdirs: list[str] = []
    with os.scandir(fd) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(entry.name)
            elif not entry.is_file(follow_symlinks=False):
                return None
    return subdirs


@contextlib.contextmanager
def parent_dir_fd(wt_path: Path, parts: Sequence[str]) -> Iterator[int]:
    """The directory holding ``parts[-1]``, every component from ``wt_path`` down opened ``O_NOFOLLOW`` relative to
    its parent (`OSError` on a symlink, a missing component or one on another filesystem than ``wt_path``)."""
    fd = os.open(wt_path, SUBDIR_FLAGS)
    try:
        wt_dev = os.fstat(fd).st_dev
        for name in parts[:-1]:
            child = os.open(name, SUBDIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            _same_device(os.fstat(fd), wt_dev)
        yield fd
    finally:
        os.close(fd)


def leaf_ident(dir_fd: int, name: str, is_dir: bool) -> tuple[int, int, int]:
    """``(st_dev, st_ino, st_size)`` of ``name`` (never followed); `OSError` unless a real directory (``is_dir``) or a
    regular file on the filesystem of ``dir_fd``."""
    st = os.lstat(name, dir_fd=dir_fd)
    if not (stat.S_ISDIR if is_dir else stat.S_ISREG)(st.st_mode):
        raise OSError(errno.EPERM, "not a real directory or regular file")
    _same_device(st, os.fstat(dir_fd).st_dev)
    return st.st_dev, st.st_ino, st.st_size


def _same_device(st: os.stat_result, dev: int) -> None:
    """`OSError` (``EXDEV``) unless ``st`` lies on the filesystem ``dev``: a strip never crosses into a mount."""
    if st.st_dev != dev:
        raise OSError(errno.EXDEV, "it crosses a filesystem mount boundary")


def _holds_bare_repo(dir_fd: int) -> bool:
    """Whether the directory ``dir_fd`` is a bare Git repository: a regular ``HEAD`` beside real ``objects/`` and
    ``refs/`` directories (none followed)."""
    try:
        return all(kind(os.lstat(entry, dir_fd=dir_fd).st_mode)
                   for entry, kind in (("HEAD", stat.S_ISREG), ("objects", stat.S_ISDIR), ("refs", stat.S_ISDIR)))
    except FileNotFoundError:
        return False


class PartlyRemoved(OSError):
    """An `OSError` raised after a directory's deletion began: unlike a refusal, part of it may already be gone."""


_O_PATH = getattr(os, "O_PATH", 0)
_PIN_FLAGS = _O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC if _O_PATH else SUBDIR_FLAGS
_NESTED_GIT = ".git"


def _pin_dir(parent_fd: int, name: str, ident: tuple[int, int], flags: int) -> int:
    """``name`` of ``parent_fd`` opened with ``flags`` (never followed) once it is the real directory ``ident``;
    `OSError` (``ESTALE``) otherwise."""
    fd = os.open(name, flags, dir_fd=parent_fd)
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != ident:
        os.close(fd)
        raise OSError(errno.ESTALE, "it changed since it was scanned")
    return fd


def _keep_mode(parent_fd: int, name: str, ident: tuple[int, int]) -> None:
    """The `_tree_at` ``prepare`` of a read-only walk."""


def owner_rwx(parent_fd: int, name: str, ident: tuple[int, int]) -> None:
    """``chmod u+rwx`` the directory ``name`` of ``parent_fd`` once it is ``ident`` (`_pin_dir`; ``O_PATH`` where
    available, so an unreadable directory can be changed too)."""
    pin = _pin_dir(parent_fd, name, ident, _PIN_FLAGS)
    try:
        mode = stat.S_IMODE(os.fstat(pin).st_mode)
        if mode & 0o700 != 0o700:
            os.chmod(f"/dev/fd/{pin}" if _O_PATH else pin, mode | 0o700)
    finally:
        os.close(pin)


def tree_at(parent_fd: int, name: str, ident: tuple[int, int],
             prepare: Callable[[int, str, tuple[int, int]], None]) -> Generator[os.stat_result, None, None]:
    """The ``lstat`` of every entry below the real directory ``name`` of ``parent_fd`` (only while it is ``ident``),
    depth-first, each directory ``prepare``d and then opened ``O_NOFOLLOW`` relative to its verified parent (one
    descriptor per depth level; a symlink is never followed). `OSError` on any entry it cannot read or verify, on
    one on another filesystem, and on a nested ``.git`` or bare repository (Git reports a repository inside an
    ignored directory as that one directory)."""
    stack: list[tuple[int, Iterator[str]]] = []

    def push(dir_fd: int, child: str, child_ident: tuple[int, int]) -> None:
        prepare(dir_fd, child, child_ident)
        stack.append(dir_listing(dir_fd, child, child_ident))
        if _holds_bare_repo(stack[-1][0]):
            raise OSError(errno.EEXIST, "it holds a nested bare Git repository")

    try:
        push(parent_fd, name, ident)
        while stack:
            fd, names = stack[-1]
            child = next(names, None)
            if child is None:
                os.close(stack.pop()[0])
                continue
            if child == _NESTED_GIT:
                raise OSError(errno.EEXIST, "it holds a nested .git repository")
            st = os.lstat(child, dir_fd=fd)
            _same_device(st, ident[0])
            yield st
            if stat.S_ISDIR(st.st_mode):
                push(fd, child, (st.st_dev, st.st_ino))
    finally:
        for fd, _ in stack:
            os.close(fd)


def inspected_size(parent_fd: int, name: str, ident: tuple[int, int]) -> int:
    """Exact logical bytes below the verified directory ``name`` of ``parent_fd`` (an inode with several links
    counts once), read entirely through `_tree_at`: `OSError` when any of it cannot be read or it holds a nested
    ``.git``, so such an entry is never stripped."""
    total, seen = 0, set()
    with contextlib.closing(tree_at(parent_fd, name, ident, _keep_mode)) as entries:
        for st in entries:
            if stat.S_ISDIR(st.st_mode) or (st.st_nlink > 1 and (st.st_dev, st.st_ino) in seen):
                continue
            seen.add((st.st_dev, st.st_ino))
            total += st.st_size
    return total


def dir_listing(parent_fd: int, name: str, ident: tuple[int, int]) -> tuple[int, Iterator[str]]:
    """The `_pin_dir` descriptor of ``name`` (``ident``) and its entry names; nothing left open on `OSError`."""
    fd = _pin_dir(parent_fd, name, ident, SUBDIR_FLAGS)
    try:
        return fd, iter(os.listdir(fd))
    except OSError:
        os.close(fd)
        raise


def remove_tree(parent_fd: int, name: str, ident: tuple[int, int], listed: tuple[int, Iterator[str]]) -> None:
    """Delete the directory ``name`` of ``parent_fd`` (``ident``, its `_listing` ``listed``, closed here), all of it
    already made writable. Every entry is unlinked relative to a descriptor pinned to its verified directory, never
    by re-resolving a path, and each directory is re-checked right before its own ``rmdir``: one swapped in meanwhile
    is refused (``ESTALE``) and never touched."""
    stack = [(parent_fd, name, ident, *listed)]
    try:
        while stack:
            up, own, own_ident, fd, names = stack[-1]
            child = next(names, None)
            if child is None:
                os.close(stack.pop()[3])
                if leaf_ident(up, own, True)[:2] != own_ident:
                    raise OSError(errno.ESTALE, "it changed since it was scanned")
                os.rmdir(own, dir_fd=up)
                continue
            st = os.lstat(child, dir_fd=fd)
            _same_device(st, ident[0])
            if stat.S_ISDIR(st.st_mode):
                stack.append((fd, child, (st.st_dev, st.st_ino), *dir_listing(fd, child, (st.st_dev, st.st_ino))))
            else:
                os.unlink(child, dir_fd=fd)
    finally:
        for entry in stack:
            os.close(entry[3])
