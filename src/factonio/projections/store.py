"""Thin shell of the persisted projection store: one strict-JSON file per memo entry (`store_codec`), outside the
Hermes home, in ``${XDG_CACHE_HOME:-$HOME/.cache}/factonio/projections/<sha256(home)[:16]>/``.

The store never decides freshness: `load` seeds the in-process `memo` with every entry `store_codec` accepts for
the running `Header` under the version it was stored at, and the normal read then hits or misses exactly as if the
process that wrote it had stayed alive. It is used only when every directory below the cache base is a real
(never symlinked) directory owned by the current user, the leaf exactly ``0700`` (private, readable and writable)
and outside the Hermes home; every file is opened ``O_NOFOLLOW`` relative to it. Any `OSError` or codec error means "no entry": a rejected file is
deleted, an unusable directory is an empty store, and a read never fails because of the store.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import stat
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Hashable, Optional

from ..config.config import get_root_hermes_home_path
from .store_codec import MAX_ENTRY_BYTES, Entry, EntryError, Header, decode_entry, encode_entry, entry_name

_ENTRY_RE = re.compile(r"[0-9a-f]{32}\.json")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SOURCE_ROOTS = (Path(__file__).resolve().parents[1], Path(__file__).resolve().parents[3] / "dashboard")
_LOCK = threading.Lock()
_LOADED: set[str] = set()
_CODE: list[str] = []
_CODE_LOCK = threading.Lock()
_WRITTEN: dict[str, dict[str, tuple[Header, Hashable, Any]]] = {}  # store dir -> entry file -> what this process wrote
STATS = {"used": 0, "rejected": 0}  # entries this process seeded into the memo / refused (deleted)


def source_digest() -> str:
    """SHA-256 over every ``src/factonio/**/*.py`` and ``dashboard/**/*.py`` (relative path and bytes), once per
    process: concurrent first reads wait for one hash instead of each hashing the sources."""
    with _CODE_LOCK:
        if not _CODE:
            digest = hashlib.sha256()
            for root in _SOURCE_ROOTS:
                for path in sorted(root.rglob("*.py")):
                    digest.update(os.fsencode(f"{root.name}/{path.relative_to(root).as_posix()}\0"))
                    digest.update(hashlib.sha256(path.read_bytes()).digest())
            _CODE.append(digest.hexdigest())
        return _CODE[0]


def header(schemas: tuple[Optional[int], Optional[int]], stores: tuple[str, str]) -> Optional[Header]:
    """The running process's `Header` for the given store schema cookies and file identities, else ``None``
    (sources unreadable)."""
    try:
        home = os.path.realpath(get_root_hermes_home_path())
        return Header(source_digest(), f"{sys.version_info[0]}.{sys.version_info[1]}", schemas, stores, home)
    except OSError:
        return None


def store_dir(home: str) -> Optional[Path]:
    """The store directory of ``home`` (not created), else ``None`` when it would lie inside a Hermes home."""
    base = os.environ.get("XDG_CACHE_HOME") or ""
    if not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".cache")
    path = Path(base, "factonio", "projections", hashlib.sha256(os.fsencode(home)).hexdigest()[:16])
    real = os.path.realpath(path)
    homes = {home, os.path.realpath(os.environ.get("HERMES_HOME") or home)}
    if any(real == h or real.startswith(h.rstrip(os.sep) + os.sep) for h in homes):
        return None
    return path


def _open_dir(path: Path, create: bool) -> int:
    """A descriptor of ``path``: every component below the cache base walked ``O_NOFOLLOW`` (created ``0700`` when
    ``create``) and owned by the current user, the leaf exactly ``0700``; `OSError` otherwise."""
    base = path.parents[2]
    if create:
        os.makedirs(base, mode=0o700, exist_ok=True)
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.relative_to(base).parts:
            fd = _child(fd, part, create)
        if stat.S_IMODE(os.fstat(fd).st_mode) & 0o777 != 0o700:  # unreadable or unwritable is an empty store too
            raise OSError(errno.EPERM, "store directory is not private and usable")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _child(fd: int, part: str, create: bool) -> int:
    """The owned real directory ``part`` below ``fd`` (created ``0700`` when ``create``); ``fd`` is consumed on
    success."""
    if create:
        try:
            os.mkdir(part, 0o700, dir_fd=fd)
        except FileExistsError:
            pass
    child = os.open(part, _DIR_FLAGS, dir_fd=fd)
    st = os.fstat(child)
    if st.st_uid != os.getuid() or not stat.S_ISDIR(st.st_mode):
        os.close(child)
        raise OSError(errno.EPERM, "store directory is not owned by the current user")
    os.close(fd)
    return child


def _read(fd: int, name: str) -> bytes:
    entry = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)  # a FIFO never blocks
    try:
        st = os.fstat(entry)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_ENTRY_BYTES:
            raise OSError(errno.EINVAL, "not a regular entry file")
        with os.fdopen(entry, "rb", closefd=False) as fh:
            return fh.read(MAX_ENTRY_BYTES + 1)
    finally:
        os.close(entry)


def _unlink(fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=fd)
    except OSError:
        pass


def _names(fd: int, keep: int, fresh: frozenset[str] = frozenset()) -> list[str]:
    """Entry file names, ``fresh`` then newest first; beyond ``keep`` the rest are deleted (mtimes are coarse, so a
    file just written may share its timestamp with older ones)."""
    found = []
    os.lseek(fd, 0, os.SEEK_SET)  # a listing resumes where it stopped: rewind to see files created since the open
    with os.scandir(fd) as it:
        for item in it:
            if _ENTRY_RE.fullmatch(item.name):
                try:
                    found.append((item.name in fresh, item.stat(follow_symlinks=False).st_mtime_ns, item.name))
                except OSError:
                    found.append((item.name in fresh, 0, item.name))
    found.sort(reverse=True)
    for *_, name in found[keep:]:
        _unlink(fd, name)
    return [name for *_, name in found[:keep]]


def _decode_all(fd: int, head: Header, keep: int) -> tuple[list[Entry], list[str]]:
    """``(entries head accepts, names of the refused files)`` of the newest ``keep`` entry files."""
    entries, refused = [], []
    for name in _names(fd, keep):
        try:
            entry = decode_entry(head, _read(fd, name))
            if entry_name(entry.key) != name:
                raise EntryError("entry stored under another key")
            entries.append(entry)
        except (OSError, EntryError):
            refused.append(name)
    return entries, refused


def load(head: Header, keep: int, seed: Callable[[list[Entry]], int]) -> None:
    """Once per process and home: decode every entry ``head`` accepts and hand them to ``seed`` (which returns how
    many it could not use); every refused file is deleted. Never raises for a store problem."""
    with _LOCK:
        if head.home in _LOADED:
            return
        _LOADED.add(head.home)
        path = store_dir(head.home)
        if path is not None:
            _WRITTEN.pop(str(path), None)
        try:
            fd = _open_dir(path, create=False) if path is not None else None
        except OSError:
            fd = None
        if fd is None:
            return
        try:
            entries, refused = _decode_all(fd, head, keep)
            for name in refused:
                _unlink(fd, name)
            unused = seed(entries) if entries else 0
            STATS["used"] += len(entries) - unused
            STATS["rejected"] += len(refused) + unused
        except OSError:
            pass
        finally:
            os.close(fd)


def save(head: Header, entries: Iterable[Entry], keep: int) -> None:
    """Write each of ``entries`` atomically (temp file + rename, no fsync, last writer wins), then keep at most
    ``keep`` entry files (these first, then the newest); never raises for a store or encoding problem. An entry this
    process already wrote under the same header, version and grain since it loaded the store, and that is still
    kept, holds the same bytes (one memo version, one value) and is not rewritten."""
    path = store_dir(head.home)
    if path is None:
        return
    written = _WRITTEN.setdefault(str(path), {})
    pending = [(name, entry) for entry in entries if (name := _name(entry.key)) is not None
               and written.get(name) != (head, entry.version, entry.grain)]
    if not pending:
        return
    try:
        fd = _open_dir(path, create=True)
    except OSError:
        return
    try:
        fresh = set()
        for name, entry in pending:
            if _write(fd, head, name, entry):
                written[name] = (head, entry.version, entry.grain)
                fresh.add(name)
        if fresh:
            kept = set(_names(fd, keep, frozenset(fresh)))
            for name in [n for n in list(written) if n not in kept]:  # a snapshot: concurrent saves share `written`
                written.pop(name, None)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write(fd: int, head: Header, name: str, entry: Entry) -> bool:
    """Write ``entry`` as ``name`` below ``fd`` atomically; ``False`` (nothing left behind) when it cannot."""
    try:
        raw = encode_entry(head, entry)
    except EntryError:
        return False
    tmp = f".{name}.{secrets.token_hex(6)}.tmp"
    try:
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            _write_all(out, raw)
        finally:
            os.close(out)
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        return True
    except OSError:
        _unlink(fd, tmp)
        return False


def _name(key: Hashable) -> Optional[str]:
    try:
        return entry_name(key)
    except EntryError:
        return None


def _write_all(fd: int, raw: bytes) -> None:
    """Write all of ``raw`` (short writes resumed); `OSError` when a write makes no progress."""
    view = memoryview(raw)
    while view:
        done = os.write(fd, view)
        if done <= 0:
            raise OSError(errno.EIO, "entry write made no progress")
        view = view[done:]
