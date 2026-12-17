"""Symlink-safe filesystem primitives of the harness runtime (stdlib only): confined reads, atomic writes,
tree snapshots / restores and the git-metadata fingerprints the setup mutation guards compare.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Optional, Sequence


def facade() -> ModuleType:
    """The `harness` package module (this subpackage's parent), where every patchable seam is looked up at call
    time."""
    return sys.modules[__name__.rsplit(".", 2)[0]]


def atomic_write(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    data = content.encode("utf-8") if isinstance(content, str) else content
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


TreeSnapshot = Optional[dict[str, tuple[Any, ...]]]


def lstat_entry(path: Path, strict: bool) -> tuple[Any, ...]:
    """One path's exact `lstat` state (never following a symlink). ``strict`` raises on an unreadable file or
    a special file (FIFO, socket, device); otherwise those become ``("error",)`` / ``("other", ...)``."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return ("link", os.readlink(path))
    if stat.S_ISDIR(st.st_mode):
        return ("dir", stat.S_IMODE(st.st_mode))
    if stat.S_ISREG(st.st_mode):
        try:
            return ("file", path.read_bytes(), stat.S_IMODE(st.st_mode))
        except OSError:
            if strict:
                raise
            return ("error",)
    if strict:
        raise OSError(f"cannot snapshot special file {path}")
    return ("other", stat.S_IFMT(st.st_mode))


def raise_walk_error(exc: OSError) -> None:
    raise exc


def snapshot_tree(top: Path, *, strict: bool = True) -> TreeSnapshot:
    """Exact `lstat` state of ``top`` itself (key ``""``) and everything under it (dirs + mode, regular-file
    bytes + mode, symlink targets; never following a symlink), or None when ``top`` does not exist.

    ``strict`` (the pre-proof snapshot) raises ``OSError`` on any unreadable directory, file, or special file:
    an incomplete snapshot would make `restore_tree` delete the entries it could not see."""
    if not os.path.lexists(top):
        return None
    if strict and (top.is_symlink() or not top.is_dir()):
        raise OSError(f"{top} is a symlink or non-directory")
    snap: dict[str, tuple[Any, ...]] = {"": lstat_entry(top, strict)}
    if snap[""][0] != "dir":
        return snap
    onerror = raise_walk_error if strict else None
    for dirpath, dirnames, filenames in os.walk(top, onerror=onerror, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            snap[path.relative_to(top).as_posix()] = lstat_entry(path, strict)
    return snap


LIVE_STATE_PROBES: tuple[tuple[str, ...], ...] = (
    ("rev-parse", "--verify", "-q", "HEAD^{commit}"),
    ("ls-files", "-s", "-v", "-z"),
    ("ls-files", "-z"),
    ("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)"),
    ("rev-parse", "--symbolic-full-name", "HEAD"),
)


def hashed_entry(path: Path) -> tuple[Any, ...]:
    """`lstat_entry` of ``path`` (``("missing",)`` only when absent: an unsearchable parent raises) with a regular
    file's bytes as their SHA-256."""
    try:
        entry = lstat_entry(path, True)
    except (FileNotFoundError, NotADirectoryError):
        return ("missing",)
    return (entry[0], hashlib.sha256(entry[1]).hexdigest(), *entry[2:]) if entry[0] == "file" else entry


def _git_meta_entry(path: Path) -> tuple[Any, ...]:
    """`_hashed_entry` of a git-dir entry, except a socket or FIFO (e.g. an fsmonitor IPC socket) is its type only."""
    mode = os.lstat(path).st_mode
    if stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
        return hashed_entry(path)
    return ("other", stat.S_IFMT(mode))


# Content-addressed object stores (new objects there change no history) and, at the top of the common dir, the
# private state of the OTHER linked worktrees (this checkout's own git dir is walked on its own).
_UNHASHED_GIT_DIRS = re.compile(r"(?:.+/)?objects/(?:[0-9a-f]{2}|pack)|worktrees")


_UNHASHED_GIT_FILES = frozenset({"index"})


# The private throwaway clone's own git state setup may write (Husky's core.hooksPath, `hooks/`, `info/exclude`):
# it vanishes with the clone and moves no ref, history or tracked content.
PRIVATE_CLONE_GIT_STATE = re.compile(r"config|hooks(?:/.*)?|info|info/exclude")


def git_meta_snapshot(git_dirs: Sequence[Path]) -> dict[str, tuple[Any, ...]]:
    """Every file, symlink and directory under each of ``git_dirs`` (`_git_meta_entry`: hashed bytes + mode, never
    following a symlink) except `_UNHASHED_GIT_DIRS`: ``HEAD``, ``index``, ``config``, ``packed-refs``, ``shallow``,
    ``refs/``, ``logs/``, ``hooks/``, ``info/`` (``grafts``, ``exclude``, ``attributes``), ``objects/info/``
    (``commit-graph``, ``alternates``) and anything else git may consult. `OSError` on any unreadable entry."""
    snap: dict[str, tuple[Any, ...]] = {}
    for idx, top in enumerate(dict.fromkeys(git_dirs)):
        for dirpath, dirnames, filenames in os.walk(top, onerror=raise_walk_error, followlinks=False):
            rel = Path(dirpath).relative_to(top)
            dirnames[:] = [d for d in dirnames if not _UNHASHED_GIT_DIRS.fullmatch((rel / d).as_posix())]
            for name in [*dirnames, *filenames]:
                key = (rel / name).as_posix()
                if key not in _UNHASHED_GIT_FILES:
                    snap[f"{idx}:{key}"] = _git_meta_entry(Path(dirpath) / name)
    return snap


def remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        facade().shutil.rmtree(path)
    else:
        path.unlink()


NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


_DIR_FLAGS = (getattr(os, "O_PATH", 0) or os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW


def _open_dir_chain(anchor: str | Path, parts: list[str]) -> int:
    """Descriptor of ``anchor/parts...`` opened one component at a time relative to its parent's descriptor with
    ``O_DIRECTORY | O_NOFOLLOW``: a symlink or non-directory ancestor raises `OSError`, never leads outside."""
    fd = os.open(anchor, _DIR_FLAGS)
    try:
        for comp in parts:
            child = os.open(comp, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _chmod_leaf_at(parent_fd: int, name: str, mode: int, directory: bool, add: bool) -> None:
    """Change the real directory / regular file ``name`` in the pinned ``parent_fd`` (symlinks and type mismatches
    are left untouched). Without ``O_PATH`` (macOS/BSD) a ``chmod 000`` entry cannot be opened: fall back to a
    ``dir_fd``-relative `os.lstat` type check plus ``follow_symlinks=False`` `os.chmod`."""
    o_path = getattr(os, "O_PATH", 0)
    want = stat.S_ISDIR if directory else stat.S_ISREG
    try:
        fd = os.open(name, (o_path or os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)) | NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return
        if o_path or exc.errno not in (errno.EACCES, errno.EPERM):
            raise
        st = os.lstat(name, dir_fd=parent_fd)
        if want(st.st_mode):
            new = (stat.S_IMODE(st.st_mode) | mode) if add else mode
            os.chmod(name, new, dir_fd=parent_fd, follow_symlinks=False)
        return
    try:
        st = os.fstat(fd)
        if not want(st.st_mode):
            return
        new = (stat.S_IMODE(st.st_mode) | mode) if add else mode
        if o_path:
            os.chmod(f"/dev/fd/{fd}", new)
        else:
            os.fchmod(fd, new)
    finally:
        os.close(fd)


def fchmod_nofollow(top: str | Path, rel: str, mode: int, *, directory: bool, add: bool = False) -> None:
    """``chmod`` the real directory / regular file ``top/rel`` (``rel == ""`` is ``top`` itself). The parent of
    ``top`` is realpath-resolved (symlinked ancestors such as macOS ``/tmp`` are fine) and pinned; ``top`` and every
    ancestor below it is opened relative to its validated parent descriptor with
    ``O_DIRECTORY | O_NOFOLLOW``, so a directory swapped for a symlink after an `lstat` (TOCTOU) raises instead of
    redirecting the change outside ``top``; a leaf symlink or type mismatch is left untouched. ``add`` ORs
    ``mode`` into the current permission bits."""
    top_abs = os.path.abspath(top)
    parts = [os.path.basename(top_abs), *(rel.split("/") if rel else [])]
    parent_fd = _open_dir_chain(os.path.realpath(os.path.dirname(top_abs)), parts[:-1])
    try:
        _chmod_leaf_at(parent_fd, parts[-1], mode, directory, add)
    finally:
        os.close(parent_fd)


def make_tree_writable(top: Path) -> None:
    """``chmod u+rwx`` ``top`` and every real directory below it (symlinks are never followed or chmodded)."""
    fchmod_nofollow(top, "", 0o700, directory=True, add=True)
    for dirpath, dirnames, _ in os.walk(top, followlinks=False):
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if stat.S_ISDIR(os.lstat(path).st_mode):
                fchmod_nofollow(top, Path(path).relative_to(top).as_posix(), 0o700, directory=True, add=True)


def restore_entry(top: Path, rel: str, want: tuple[Any, ...], current: Optional[tuple[Any, ...]]) -> None:
    path = top / rel if rel else top
    if want[0] == "dir":
        path.mkdir(exist_ok=True)
    elif want[0] == "link" and not os.path.lexists(path):
        os.symlink(want[1], path)
    elif want[0] == "file":
        if current != want:
            atomic_write(path, want[1])
        fchmod_nofollow(top, rel, want[2], directory=False)


def restore_tree(top: Path, snap: TreeSnapshot) -> None:
    """Restore ``top`` byte-for-byte to `snapshot_tree` state ``snap`` (removing it when ``snap`` is None). A
    ``top`` replaced by a symlink or file is unlinked, never followed."""
    _prepare_restore_root(top)
    if snap is None or snap[""][0] != "dir":
        if os.path.lexists(top):
            facade().shutil.rmtree(top)
        if snap is not None:
            restore_entry(top, "", snap[""], None)
        return
    current = snapshot_tree(top, strict=False) or {}
    _prune_unexpected_entries(top, current, snap)
    top.mkdir(exist_ok=True)
    for rel in sorted((r for r in snap if r), key=lambda r: r.count("/")):
        restore_entry(top, rel, snap[rel], current.get(rel))
    _restore_dir_modes(top, snap)


def _prepare_restore_root(top: Path) -> None:
    """Unlink a ``top`` replaced by a symlink or file (never followed); make a real directory writable."""
    if os.path.lexists(top) and (top.is_symlink() or not top.is_dir()):
        os.unlink(top)
    elif os.path.lexists(top):
        make_tree_writable(top)


def _prune_unexpected_entries(top: Path, current: dict[str, tuple[Any, ...]], snap: dict[str, tuple[Any, ...]]) -> None:
    """Remove (deepest first) every entry that is absent from ``snap`` or changed its type or symlink target."""
    for rel in sorted(current, key=lambda r: r.count("/"), reverse=True):
        cur, want = current[rel], snap.get(rel)
        if rel and (want is None or cur[0] != want[0] or (cur[0] == "link" and cur != want)):
            if os.path.lexists(top / rel):
                remove_path(top / rel)


def _restore_dir_modes(top: Path, snap: dict[str, tuple[Any, ...]]) -> None:
    """Restore directory modes last and deepest first, so a read-only directory never blocks its children."""
    for rel, want in sorted(snap.items(), key=lambda kv: kv[0].count("/") + bool(kv[0]), reverse=True):
        if want[0] == "dir":
            fchmod_nofollow(top, rel, want[1], directory=True)


def path_exists(path: Path) -> bool:
    """`os.stat` existence that never raises: an unreadable path or ancestor (``EACCES`` on Python 3.11, where
    `Path.exists` raises) is treated as absent, like Python 3.12+."""
    try:
        os.stat(path)
    except (OSError, ValueError):
        return False
    return True


def path_is_file(path: Path) -> bool:
    """`Path.is_file` that never raises (see `path_exists`)."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (OSError, ValueError):
        return False


ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})


def is_real_dir_under(base: Path, rel: str) -> bool:
    """Whether ``rel`` is ``"."`` or a real (never symlinked) directory chain below ``base``."""
    return rel == "." or is_real_file_under(base, rel, stat.S_ISDIR)


def path_fingerprint(path: Path) -> tuple[Any, ...]:
    """`lstat`-based identity of one path (never following a symlink): regular files and directories include their
    permission bits (a `chmod` is a mutation); regular files also include a SHA-256."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ("missing",)
    except OSError as exc:
        return ("error", exc.errno)
    if stat.S_ISLNK(st.st_mode):
        return ("link", os.readlink(path))
    if stat.S_ISDIR(st.st_mode):
        return ("dir", stat.S_IMODE(st.st_mode))
    if not stat.S_ISREG(st.st_mode):
        return ("other", stat.S_IFMT(st.st_mode))
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        return ("error", exc.errno)
    return ("reg", stat.S_IMODE(st.st_mode), st.st_size, st.st_mtime_ns, digest.hexdigest())


def read_confined_file(root: Path, rel: str, limit: Optional[int] = None) -> bytes:
    """Bytes (up to ``limit``) of the regular file at the normalized repo-relative ``rel`` below the real ``root``,
    opened one component at a time with ``O_NOFOLLOW`` relative to its parent's descriptor: every ancestor must be a
    real directory and the leaf a regular file (`os.fstat`), so a symlink anywhere below ``root`` or a swap after a
    check never leads outside it. ``OSError`` otherwise; callers validate ``rel`` (`validate_repo_file_path`)."""
    *parents, leaf = rel.split("/")
    fd = _open_dir_chain(os.path.realpath(root), parents)
    try:
        file_fd = os.open(leaf, os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(file_fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise OSError(errno.EINVAL, f"{rel} is not a regular file")
        return fh.read() if limit is None else fh.read(limit)


def is_real_file_under(base: Path, rel: str, leaf: Callable[[int], bool] = stat.S_ISREG) -> bool:
    """Whether every ancestor of ``rel`` below ``base`` is a real directory and the leaf a real regular file (or
    whatever ``leaf`` accepts, e.g. `stat.S_ISLNK`)."""
    cur = base
    parts = rel.split("/")
    try:
        for n, comp in enumerate(parts):
            cur = cur / comp
            mode = os.lstat(cur).st_mode
            if not (leaf(mode) if n == len(parts) - 1 else stat.S_ISDIR(mode)):
                return False
    except OSError:
        return False
    return True


def line_safe_path(path: str) -> bool:
    """Whether ``path`` is one strict-UTF-8 line: no ``\\n`` / ``\\r`` / NUL and no lone surrogate."""
    if "\n" in path or "\r" in path or "\x00" in path:
        return False
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
