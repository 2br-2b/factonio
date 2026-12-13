"""Advisory storage diagnostics: the read-only shell of the pure `profiles.storage_advisories`.

`harness check` reports `storage_diagnostics` as ``storage`` and `harness init` the `profiles.static_storage_advisories`
of `storage_repo_facts` as ``storage_advisories``. Nothing here ever writes to the Repository checkout (``stat`` and
``O_NOFOLLOW`` reads only); the copy-on-write probe (`dep_snapshot.probe_cow`) writes and removes one small file each,
only below the Factonio-owned ``<P>/work/`` and ``{cache_dir}``, reached component by component from ``<P>`` through
verified ``O_NOFOLLOW`` directory descriptors. No result ever feeds ``ok``, ``errors`` or
``warnings``.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..foundation.validators import validate_dep_cache
from ..foundation.vocabulary import is_v3_plus_manifest
from .dep_policy import effective_trees
from .dep_snapshot import probe_cow
from .profiles import (
    PLAYWRIGHT_CACHE_ENV,
    cargo_config_sets_wrapper,
    cargo_target_dir_mode,
    dep_cache_plan_state,
    lockfile_package_count,
    memory_backed_mount,
    runs_npm_install,
    sets_rustc_wrapper,
    storage_advisories,
    uses_playwright,
    uv_install_steps,
)
from .schema import normalize_setup_steps
from .work_root import owned_dir_device, work_root_device, work_root_path

try:
    import tomllib
    _toml_loads: Optional[Callable[[str], Any]] = tomllib.loads
except ModuleNotFoundError:  # Python < 3.11: a Cargo config is unknown
    _toml_loads = None

LOCKFILE_CAP_BYTES = 32 * 1024 * 1024
PACKAGE_JSON_CAP_BYTES = 1024 * 1024
CARGO_CONFIG_CAP_BYTES = 1024 * 1024
CARGO_CONFIG_NAMES: tuple[str, ...] = ("config.toml", "config")
_READ_CHUNK = 1 << 20
MOUNTINFO = Path("/proc/self/mountinfo")
TEMP_DIRS: tuple[str, ...] = ("/tmp", "/var/tmp", "/usr/tmp")
STORAGE_FACT_KEYS: tuple[str, ...] = ("checkout_fs_matches_cache", "work_root_fs_matches_cache",
                                      "temp_is_memory_backed", "cow_clone", "js_lockfile_packages",
                                      "dep_cache_plan", "cargo_target_dir")
WARM_CACHE_FACT_KEYS: tuple[str, ...] = (
    "setup_steps_count", "effective_cache_env_keys", "dep_cache_plan", "dep_cache_default_plan", "uv_steps",
    "uv_steps_unpinned", "go_module", "cargo_manifest", "cargo_wrapper", "cargo_target_dir")


def read_capped_nofollow(path: Path, cap: int) -> tuple[Optional[bytes], bool]:
    """``(content, over_cap)`` of the regular file ``path`` opened read-only, ``O_NOFOLLOW`` and non-blocking (a FIFO
    never stalls): ``(None, False)`` when absent, a symlink, not a regular file or unreadable; ``(None, True)`` above
    ``cap`` bytes, never reading more than ``cap + 1`` of them."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None, False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, False
        chunks: list[bytes] = []
        total = 0
        while st.st_size <= cap and total <= cap and (chunk := os.read(fd, min(_READ_CHUNK, cap + 1 - total))):
            chunks.append(chunk)
            total += len(chunk)
        return (None, True) if st.st_size > cap or total > cap else (b"".join(chunks), False)
    except OSError:
        return None, False
    finally:
        os.close(fd)


def _json_or_none(raw: Optional[bytes]) -> Any:
    try:
        return None if raw is None else json.loads(raw)
    except (ValueError, RecursionError):
        return None


def storage_commands(manifest: Any) -> list[str]:
    """The setup commands a manifest runs: each ``setup_steps`` / ``setup_command`` argv joined by spaces (none when
    invalid) and every ``phases.launch`` command."""
    if not isinstance(manifest, dict):
        return []
    try:
        steps = [" ".join(step["argv"]) for step in normalize_setup_steps(manifest)]
    except ValueError:
        steps = []
    phases = manifest.get("phases")
    launch = phases.get("launch") if isinstance(phases, dict) else None
    return steps + ([c for c in launch if isinstance(c, str)] if isinstance(launch, list) else [])


def storage_repo_facts(root: Path, commands: list[str], cache_env: Any) -> dict[str, Any]:
    """The Repository-file facts of `profiles.storage_advisories`: the root ``package-lock.json`` ``packages`` count
    (read up to `LOCKFILE_CAP_BYTES`; above it ``js_lockfile_over_cap``), whether ``commands`` run an npm install,
    Playwright use (root ``package.json`` or ``playwright install``) and whether the effective ``cache_env``
    already declares `PLAYWRIGHT_CACHE_ENV`."""
    lockfile, over_cap = read_capped_nofollow(root / "package-lock.json", LOCKFILE_CAP_BYTES)
    package_json, _ = read_capped_nofollow(root / "package.json", PACKAGE_JSON_CAP_BYTES)
    return {
        "js_lockfile_packages": lockfile_package_count(_json_or_none(lockfile)),
        "js_lockfile_over_cap": over_cap,
        "npm_install": runs_npm_install(commands),
        "playwright": uses_playwright(_json_or_none(package_json), commands),
        "playwright_cache_configured": isinstance(cache_env, dict) and PLAYWRIGHT_CACHE_ENV in cache_env,
    }


def _readonly_temp_dir() -> Optional[str]:
    """Realpath of `tempfile`'s cached temp directory, else of the first ``TMPDIR`` / ``TEMP`` / ``TMP`` /
    `TEMP_DIRS` entry that is a writable, searchable directory per ``access`` (None when none is). Never calls
    ``tempfile.gettempdir()``: on a cold cache it creates a probe file in ``$TMPDIR``, possibly the checkout. A
    ``bytes`` / path-like cached value is ``os.fsdecode``d (None when it is no path at all)."""
    cached = tempfile.tempdir
    try:
        names: list[Optional[str]] = [os.fsdecode(cached)] if cached else [*(os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")), *TEMP_DIRS]
    except TypeError:
        return None
    for name in names:
        if name and os.path.isdir(name) and os.access(name, os.W_OK | os.X_OK):
            return os.path.realpath(name)
    return None


def temp_is_memory_backed(mountinfo: Path = MOUNTINFO) -> Optional[bool]:
    """Whether the system temp directory (`_readonly_temp_dir`) is on ``tmpfs`` / ``ramfs`` per ``mountinfo``
    (`memory_backed_mount`); ``None`` off Linux, when unreadable or with no usable temp directory."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        text = mountinfo.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None
    temp = _readonly_temp_dir()
    return None if temp is None else memory_backed_mount(text, temp)


def _same_device(a: Optional[int], b: Optional[int]) -> Optional[bool]:
    return None if a is None or b is None else a == b


def checkout_device(root: Path) -> Optional[int]:
    try:
        return os.stat(root).st_dev
    except OSError:
        return None


def _regular_file(path: Path) -> bool:
    """Whether ``path`` itself (``lstat``: never a symlink) is a regular file."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _toml_or_none(raw: Optional[bytes]) -> Any:
    if raw is None or _toml_loads is None:
        return None
    try:
        return _toml_loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # UnicodeDecodeError and TOMLDecodeError are ValueErrors
        return None


def cargo_config_wrapper(root: Path) -> Optional[bool]:
    """Whether the checkout's ``.cargo/config.toml`` or legacy ``.cargo/config`` sets a rustc wrapper
    (`cargo_config_sets_wrapper`): ``False`` when neither exists, ``None`` (unknown) when ``.cargo`` is no real
    directory, or an existing config is unreadable, not a regular file, above `CARGO_CONFIG_CAP_BYTES` or malformed
    TOML and none sets one."""
    cargo = root / ".cargo"
    try:
        if not stat.S_ISDIR(os.lstat(cargo).st_mode):
            return None
    except FileNotFoundError:
        return False
    except OSError:
        return None
    unknown = False
    for name in CARGO_CONFIG_NAMES:
        try:
            os.lstat(cargo / name)
        except FileNotFoundError:
            continue
        except OSError:
            unknown = True
            continue
        config = _toml_or_none(read_capped_nofollow(cargo / name, CARGO_CONFIG_CAP_BYTES)[0])
        if config is None:
            unknown = True
        elif cargo_config_sets_wrapper(config):
            return True
    return None if unknown else False


def _command_text(command: Any) -> str:
    if isinstance(command, list):
        return " ".join(c for c in command if isinstance(c, str))
    return command if isinstance(command, str) else ""


def manifest_commands(manifest: Mapping[str, Any], steps: list[dict[str, Any]]) -> list[str]:
    """Every command a manifest runs: the setup ``steps`` argvs, its ``hooks`` commands and its ``phases`` commands
    (each joined by spaces)."""
    hooks = manifest.get("hooks")
    phases = manifest.get("phases")
    return [
        *(" ".join(step["argv"]) for step in steps),
        *(_command_text(h.get("command")) for h in (hooks if isinstance(hooks, list) else []) if isinstance(h, dict)),
        *(_command_text(c) for cmds in (phases.values() if isinstance(phases, dict) else []) if isinstance(cmds, list)
          for c in cmds),
    ]


def warm_cache_facts(root: Path, manifest: Any, effective: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """The `WARM_CACHE_FACT_KEYS` of `profiles.storage_advisories`, all ``None`` when ``manifest`` is invalid (no
    ``effective`` metadata, invalid ``setup_steps`` or ``dep_cache``): the setup step count, the sorted effective
    ``cache_env`` names, the ``dep_cache`` plan state and the Stack Packs' default-tree plan size, the ``uv`` steps
    (and those without ``--link-mode``), regular root ``go.mod`` / ``Cargo.toml`` files and, with a ``Cargo.toml``,
    whether a rustc wrapper is configured and how ``CARGO_TARGET_DIR`` is declared. Carries no path, file content
    or command text."""
    unknown: dict[str, Any] = dict.fromkeys(WARM_CACHE_FACT_KEYS)
    if effective is None or not isinstance(manifest, dict):
        return unknown
    try:
        steps = normalize_setup_steps(manifest)
        config = validate_dep_cache(manifest.get("dep_cache")) if is_v3_plus_manifest(manifest) else None
    except ValueError:
        return unknown
    pack_trees, regenerable = effective["pack_trees"], effective["regenerable_dirs"]
    default_plan = effective_trees({}, pack_trees, steps, regenerable)
    uv_steps, uv_unpinned = uv_install_steps(steps)
    cargo = _regular_file(root / "Cargo.toml")
    wrapper = (sets_rustc_wrapper(manifest_commands(manifest, steps)) or cargo_config_wrapper(root)) if cargo else None
    return {
        "setup_steps_count": len(steps),
        "effective_cache_env_keys": sorted(effective["cache_env"]),
        "dep_cache_plan": dep_cache_plan_state(
            config is not None, effective_trees(config, pack_trees, steps, regenerable) if config else []),
        "dep_cache_default_plan": len(default_plan) if isinstance(default_plan, list) else 0,
        "uv_steps": uv_steps,
        "uv_steps_unpinned": uv_unpinned,
        "go_module": _regular_file(root / "go.mod"),
        "cargo_manifest": cargo,
        "cargo_wrapper": wrapper,
        "cargo_target_dir": cargo_target_dir_mode(effective["cache_env"], effective["slotted_cache_env"])
        if cargo else None,
    }


def storage_diagnostics(root: Path, manifest: Any, cache_dir: Path, cache_env: Mapping[str, Any],
                        effective: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """`harness check`'s ``storage``: whether the checkout and the throwaway checkout root ``<P>/work`` share the
    filesystem of the Repository's ``cache_dir`` (an absent directory counts as the existing owned parent it would be
    created on; an unusable one is ``None``), a memory-backed temp directory, `probe_cow`, the `storage_repo_facts`
    of ``manifest`` under its legacy effective ``cache_env`` and the `warm_cache_facts` under its ``effective``
    ``{cache_env, slotted_cache_env, regenerable_dirs, pack_trees}`` (``None`` when invalid), plus the
    `storage_advisories` they warrant. Either chain unusable: ``cow_clone`` is ``unknown`` and nothing is probed;
    otherwise the probe walks both from ``<P>``."""
    chain = ((cache_dir.parent.parent, 0o022), (cache_dir.parent, 0o077), (cache_dir, 0o077))
    cache_unusable, cache_dev = owned_dir_device(chain)
    work_unusable, work_dev = work_root_device()
    work = work_root_path()
    facts = {
        "checkout_fs_matches_cache": _same_device(checkout_device(root), cache_dev),
        "work_root_fs_matches_cache": _same_device(work_dev, cache_dev),
        "work_root_unusable": work_unusable,
        "temp_is_memory_backed": temp_is_memory_backed(),
        "cow_clone": "unknown" if work_unusable or cache_unusable else probe_cow(work, cache_dir, work.parent),
        **storage_repo_facts(root, storage_commands(manifest), cache_env),
        **warm_cache_facts(root, manifest, effective),
    }
    return {**{key: facts[key] for key in STORAGE_FACT_KEYS}, "advisories": storage_advisories(facts)}
