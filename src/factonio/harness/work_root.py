"""Throwaway checkout root: per-run private directories under ``<root HERMES_HOME>/plugin-data/factonio/work/``.

Keeping Mechanical Verification and ``prove-red`` clones on the same filesystem as the persistent ``{cache_dir}``
lets package managers (``uv``, ``pnpm``, ``bun``, ``yarn``) hardlink or clone from their caches instead of copying.
Each run directory is paired with a ``<name>.lock`` its owner holds an exclusive ``flock`` on for the whole run, so a
later run sweeps only directories whose owner died (the kernel drops the lock with the process; PID reuse cannot
fool it). An unusable root falls back to the system temp directory; nothing is created through it.

Mechanical Verification instead reuses one of a Repository's ``work/mv-slots/<sha256(key)[:16]>/slot-<n>/`` slots
(`slot_run_dir`), so build tools keyed on the checkout path (Cargo fingerprints) find their earlier work; a slot is
held by an ``flock`` on its sibling ``slot-<n>.lock`` AND on the slot directory itself (so replacing the lock file
cannot hand a live slot out twice), and is emptied before use and again before those locks are released, always
through directory descriptors re-verified (``(st_dev, st_ino)``) from ``work/`` down.
`sweep_stale` never looks inside ``mv-slots/``.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from ..config.config import PLUGIN_ID, get_root_hermes_home_path
from ..foundation.vocabulary import WORK_ROOT_WARNING as WORK_ROOT_WARNING
from .checked_directory import Ident, open_checked_dir, owned_dir

LOCK_SUFFIX = ".lock"
_ALLOC_ATTEMPTS = 3
SLOT_COUNT = 8
_LOCK_NAME = re.compile(r"[a-z]+-[0-9]+-[a-z0-9_]+\.lock")
# The symlink-safe tree remover (`mechanical_checks.remove_temp_dir`): True only when nothing is left. Injected so
# this low-level module stays free of the volatile harness runtime.
Remover = Callable[[Path], bool]


class RunDir(NamedTuple):
    """A private run directory, its held owner-lock fd (``None`` on the fallback), its ``root_kind`` (``"work"`` or
    ``"temp_fallback"``, `vocabulary.CHECKOUT_ROOT_KINDS`), whether it is a reusable `slot_run_dir` slot and that
    slot's ``(st_dev, st_ino)`` identities of ``work/``, ``mv-slots/``, ``<key16>/`` and ``slot-<n>/`` plus the
    held ``flock``ed descriptor of ``slot-<n>/`` itself."""
    path: Path
    owner_lock_fd: Optional[int]
    root_kind: str
    slot: bool = False
    idents: tuple[tuple[int, int], ...] = ()
    slot_lock_fd: Optional[int] = None


def work_root_path() -> Path:
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / "work"


def work_root_spellings() -> tuple[str, ...]:
    """Every spelling of the work root a public message could carry: as given, its realpath and the macOS
    ``/private`` alias of either (``/var`` -> ``/private/var`` and back)."""
    work = str(work_root_path())
    out: list[str] = []
    for path in (work, os.path.realpath(work)):
        out.append(path)
        if path.startswith("/private/"):
            out.append(path[len("/private"):])
        elif path.startswith(("/var/", "/tmp/", "/etc/")):
            out.append("/private" + path)
    return tuple(dict.fromkeys(out))


def _require_owned_dir(path: Path, forbidden_bits: int) -> os.stat_result:
    """`OSError` unless ``path`` (``lstat``, never followed) is a real directory owned by the current uid, with none
    of ``forbidden_bits`` set, that the current user can write and enter (its ``lstat``). Never changes its
    permissions."""
    st = os.lstat(path)
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & forbidden_bits
            or not os.access(path, os.W_OK | os.X_OK)):
        raise PermissionError(f"unusable throwaway checkout root component: {path.name}")
    return st


def owned_dir_device(chain: tuple[tuple[Path, int], ...]) -> tuple[bool, Optional[int]]:
    """``(unusable, st_dev)`` of the deepest existing ``(path, forbidden_bits)`` component of ``chain`` (outermost
    first), read-only (``lstat`` only, nothing created): ``(True, None)`` once an existing component fails
    `_require_owned_dir`, ``(False, None)`` when none exists. An absent component reports the device of the
    existing parent it would be created on."""
    dev: Optional[int] = None
    for path, forbidden_bits in chain:
        try:
            dev = _require_owned_dir(path, forbidden_bits).st_dev
        except FileNotFoundError:
            break
        except OSError:
            return True, None
    return False, dev


def work_root_device() -> tuple[bool, Optional[int]]:
    """`owned_dir_device` of ``<P>`` (no group/other write bits) and ``<P>/work`` (no group/other bits), the checks
    `private_run_dir` applies before falling back to the system temp directory."""
    work = work_root_path()
    return owned_dir_device(((work.parent, 0o022), (work, 0o077)))


def _usable_work_root() -> Path:
    """``<P>/work`` once ``<P>`` has no group/other write bits (``0755``, what other Factonio writers create, is fine)
    and ``work/`` has no group/other bits at all, both owned, writable, real directories (each created ``0700`` when
    absent, ``<P>`` checked before ``work/`` is created in it); `OSError` otherwise, before anything is written below
    an unusable component."""
    work = work_root_path()
    os.makedirs(work.parent.parent, mode=0o700, exist_ok=True)
    for part, forbidden_bits in ((work.parent, 0o022), (work, 0o077)):
        with contextlib.suppress(FileExistsError):
            os.mkdir(part, 0o700)
        _require_owned_dir(part, forbidden_bits)
    return work


def _same_file(fd: int, path: str) -> bool:
    try:
        held, named = os.fstat(fd), os.lstat(path)
    except OSError:
        return False
    return (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino)


def _locked_run_dir(work: Path, prefix: str) -> RunDir:
    """Create and ``flock`` ``work/<name>.lock`` (``O_EXCL | O_NOFOLLOW``, ``0600``, close-on-exec) BEFORE its paired
    ``0700`` directory, so a sweeper never sees an unlocked live directory. The lock is re-checked to still be the
    named file after locking (a sweeper may have unlinked it in between)."""
    import fcntl

    for _ in range(_ALLOC_ATTEMPTS):
        fd, lock_path = tempfile.mkstemp(prefix=f"{prefix}-{os.getpid()}-", suffix=LOCK_SUFFIX, dir=work)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # a sweeper holds a fresh lock only to unlink it
            if _same_file(fd, lock_path):
                path = Path(lock_path[:-len(LOCK_SUFFIX)])
                os.mkdir(path, 0o700)
                return RunDir(path, fd, "work")
        except BaseException:
            with contextlib.suppress(OSError):
                if _same_file(fd, lock_path):
                    os.unlink(lock_path)
            os.close(fd)
            raise
        os.close(fd)
    raise OSError("could not hold a throwaway checkout owner lock")


def sweep_stale(work: Path, remove: Remover) -> list[str]:
    """Remove (``remove``) every run directory below ``work`` whose owner lock is free (its process ended), then that
    lock; a held lock (a live run) is never touched, nor is anything but a regular ``<prefix>-<pid>-<random>.lock``
    file. Returns the swept run directory names; best effort, never raises."""
    import fcntl

    swept: list[str] = []
    try:
        entries = sorted(e.name for e in os.scandir(work) if _LOCK_NAME.fullmatch(e.name))
    except OSError:
        return swept
    for name in entries:
        lock_path = os.path.join(work, name)
        try:
            fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            continue
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue  # a live owner holds it
            run = work / name[:-len(LOCK_SUFFIX)]
            if remove(run) and _same_file(fd, lock_path):
                os.unlink(lock_path)
                swept.append(run.name)
        except OSError:
            continue
        finally:
            os.close(fd)
    return swept


def private_run_dir(prefix: str, remove: Remover) -> RunDir:
    """A fresh private ``<prefix>-<pid>-<random>`` run directory (mode ``0700``) under `work_root_path`, after
    `sweep_stale` with ``remove``, with its owner lock held; on ANY failure a system temp directory with
    ``root_kind="temp_fallback"`` (the caller reports `WORK_ROOT_WARNING` once)."""
    try:
        work = _usable_work_root()
        sweep_stale(work, remove)
        return _locked_run_dir(work, prefix)
    except (OSError, ImportError):
        return RunDir(Path(tempfile.mkdtemp(prefix=f"{prefix}-{os.getpid()}-")), None, "temp_fallback")


def slot_key_name(key: str) -> str:
    """The ``<prefix>-slots/`` subdirectory name of a Repository ``key``: ``sha256(key)[:16]`` (hex)."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _open_dir_at(parent_fd: Optional[int], name: str | Path, forbidden_bits: int, ident: Optional[Ident],
                 need: int = 0) -> int:
    """`open_checked_dir` of ``name`` (relative to ``parent_fd``) with this store's error text."""
    return open_checked_dir(parent_fd, name, forbidden_bits, ident, need,
                            f"unusable throwaway checkout slot component: {os.path.basename(name)}")


def _open_chain(top: Path, names: tuple[str, ...], idents: tuple[Ident, ...] = (),
                create: bool = False) -> tuple[int, tuple[Ident, ...]]:
    """``(fd, identities)`` of ``top/names...``, each component opened relative to its verified parent
    (`_open_dir_at`: no group/other bits, ``idents[i]`` when given; with ``create`` (allocation) created ``0700``
    first and required to keep owner ``rwx``): a symlinked, foreign, read-only or replaced component raises `OSError`
    and nothing below it is ever reached. Release (no ``create``) may still traverse a read-only key directory."""
    need = 0o700 if create else 0
    fd = _open_dir_at(None, top, 0o077, idents[0] if idents else None, need)
    seen: list[Ident] = []
    try:
        for i, name in enumerate(names, 1):
            st = os.fstat(fd)
            seen.append((st.st_dev, st.st_ino))
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=fd)
            child = _open_dir_at(fd, name, 0o077, idents[i] if idents else None, need)
            os.close(fd)
            fd = child
        st = os.fstat(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd, (*seen, (st.st_dev, st.st_ino))


def _owner_rwx_at(parent_fd: int, name: str, forbidden_bits: int, ident: Optional[Ident]) -> Optional[Ident]:
    """``chmod 0700`` the real owned directory ``name`` of ``parent_fd`` (`owned_dir`) WITHOUT needing read access
    to it first (``O_PATH`` on Linux, else a ``dir_fd`` `os.lstat` + ``follow_symlinks=False`` chmod); its identity,
    or None (nothing changed) for a symlink or any other entry."""
    o_path = getattr(os, "O_PATH", 0)
    if not o_path:
        st = os.lstat(name, dir_fd=parent_fd)
        if not owned_dir(st, forbidden_bits, ident):
            return None
        os.chmod(name, 0o700, dir_fd=parent_fd, follow_symlinks=False)
        return st.st_dev, st.st_ino
    fd = os.open(name, o_path | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    try:
        st = os.fstat(fd)
        if not owned_dir(st, forbidden_bits, ident):
            return None
        os.chmod(f"/proc/self/fd/{fd}", 0o700)
        return st.st_dev, st.st_ino
    finally:
        os.close(fd)


def _wipe_at(dir_fd: int) -> None:
    """Remove every entry of the directory ``dir_fd`` relative to it: symlinks and files are unlinked, never followed;
    a real owned directory is made ``0700``, wiped and removed. `OSError` on anything it cannot remove."""
    for name in os.listdir(dir_fd):
        if not stat.S_ISDIR(os.lstat(name, dir_fd=dir_fd).st_mode):
            os.unlink(name, dir_fd=dir_fd)
            continue
        ident = _owner_rwx_at(dir_fd, name, 0, None)
        if ident is None:
            raise PermissionError(f"cannot empty a throwaway checkout slot entry: {name}")
        child = _open_dir_at(dir_fd, name, 0, ident)
        try:
            _wipe_at(child)
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=dir_fd)


def _empty_slot(key_fd: int, name: str, forbidden_bits: int, ident: Optional[Ident]) -> Optional[Ident]:
    """Identity of the real owned slot directory ``name`` of ``key_fd`` (none of ``forbidden_bits``; ``ident`` when
    given) once restored to ``0700``, wiped (`_wipe_at`) and found empty through a FRESH descriptor (btrfs never lists
    entries created after a directory fd was opened); None (fail closed) otherwise."""
    try:
        ident = _owner_rwx_at(key_fd, name, forbidden_bits, ident)
        if ident is None:
            return None
        fd = _open_dir_at(key_fd, name, 0o077, ident)
        try:
            _wipe_at(fd)
        finally:
            os.close(fd)
        check = _open_dir_at(key_fd, name, 0o077, ident)
        try:
            return None if os.listdir(check) else ident
        finally:
            os.close(check)
    except (OSError, RecursionError):
        return None


def _lock_slot_dir(key_fd: int, name: str) -> tuple[int, Ident]:
    """``(fd, identity)`` of the real owned slot directory ``name`` (no group/other bits) with a non-blocking
    exclusive ``flock`` held on that fd; `OSError` (fd closed) when busy or unusable. Owner access is restored first
    only for an unreadable (crashed ``0o000``-``0o300``) slot, which no live run leaves behind."""
    import fcntl

    try:
        fd = _open_dir_at(key_fd, name, 0o077, None)
    except PermissionError:
        ident = _owner_rwx_at(key_fd, name, 0o077, None)
        if ident is None:
            raise
        fd = _open_dir_at(key_fd, name, 0o077, ident)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # busy: a live run holds this slot directory
        st = os.fstat(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd, (st.st_dev, st.st_ino)


def _close_fds(*fds: Optional[int]) -> None:
    for fd in fds:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _held_slot(key_fd: int, key_dir: Path, n: int, ancestors: tuple[Ident, ...]) -> Optional[RunDir]:
    """Slot ``n`` of ``key_dir`` (open as ``key_fd``) with its owned private regular ``slot-<n>.lock`` and then its
    directory (created ``0700`` when absent; no group/other bits; `_lock_slot_dir`) ``flock``ed by us, and only then
    wiped empty; else None with nothing held or wiped."""
    import fcntl

    name = f"slot-{n}"
    try:
        lock_fd = os.open(name + LOCK_SUFFIX, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                          dir_fd=key_fd)
    except OSError:
        return None
    held: list[Optional[int]] = [lock_fd]
    try:
        st = os.fstat(lock_fd)
        if not (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077):
            return None
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # busy: a live run holds this slot
        if not _same_file(key_fd, str(key_dir)):  # `cache prune` renamed the key directory away before this lock
            return None
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=key_fd)
        dir_fd, ident = _lock_slot_dir(key_fd, name)
        held.append(dir_fd)
        if _empty_slot(key_fd, name, 0o077, ident) is None:
            return None
        held = []
        return RunDir(key_dir / name, lock_fd, "work", slot=True, idents=(*ancestors, ident), slot_lock_fd=dir_fd)
    except OSError:
        return None
    finally:
        _close_fds(*held)


def _acquire_slot(work: Path, names: tuple[str, str], slots: int) -> Optional[RunDir]:
    """The lowest free slot below ``work/names...`` (`_held_slot`), every component created / verified first."""
    key_fd, idents = _open_chain(work, names, create=True)
    try:
        for n in range(slots):
            run = _held_slot(key_fd, work.joinpath(*names), n, idents)
            if run is not None:
                return run
        return None
    finally:
        os.close(key_fd)


def slot_run_dir(prefix: str, key: str, remove: Remover, slots: int = SLOT_COUNT) -> RunDir:
    """After `sweep_stale` with ``remove``, the lowest free, empty reusable slot
    ``work/<prefix>-slots/<slot_key_name(key)>/slot-<n>/`` (``n < slots``) with its ``slot-<n>.lock`` ``flock`` held;
    every component is an owned real directory without group/other bits, opened relative to its verified parent and
    never written through otherwise, and its identity is kept for `release_run_dir`. No usable slot (all busy,
    unusable, or not empty after wiping) -> `private_run_dir`."""
    try:
        work = _usable_work_root()
        sweep_stale(work, remove)
        run = _acquire_slot(work, (f"{prefix}-slots", slot_key_name(key)), slots)
        if run is not None:
            return run
    except (OSError, ImportError):
        pass
    return private_run_dir(prefix, remove)


def _release_slot(run: RunDir) -> bool:
    """Wipe ``run``'s slot reached from its work root one verified component at a time, each the very directory
    (``(st_dev, st_ino)``) `slot_run_dir` acquired; a replaced or symlinked component -> False, nothing touched."""
    try:
        key_fd = _open_chain(run.path.parents[2], (run.path.parents[1].name, run.path.parent.name),
                             run.idents[:3])[0]
    except OSError:
        return False
    try:
        return _empty_slot(key_fd, run.path.name, 0, run.idents[3]) is not None
    finally:
        os.close(key_fd)


def release_run_dir(run: RunDir, remove: Remover) -> bool:
    """Remove (``remove``) ``run``'s directory, then unlink and release its owner lock; the lock is kept (so the next
    sweep retries) when the directory could not be removed. True only when the directory is gone. A slot instead
    keeps its directory and lock file: every child is removed BEFORE both its locks are released; True only when
    empty."""
    if run.slot:
        try:
            return _release_slot(run)
        finally:
            _close_fds(run.slot_lock_fd, run.owner_lock_fd)
    removed = remove(run.path)
    if run.owner_lock_fd is not None:
        lock_path = f"{run.path}{LOCK_SUFFIX}"
        with contextlib.suppress(OSError):
            if removed and _same_file(run.owner_lock_fd, lock_path):
                os.unlink(lock_path)
        with contextlib.suppress(OSError):
            os.close(run.owner_lock_fd)
    return removed
