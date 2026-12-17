"""Shared clean-room HERMES_HOME fixture helper for Factonio tests.

Never touches the operator's real ~/.hermes or kanban.db.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _join_gate_refresher() -> None:
    """Wait for a background Merge Gate refresher kicked by ``GET /cards`` inside this home: it persists its
    snapshot under ``HERMES_HOME``, so outliving the fixture races the temp-dir cleanup (or writes elsewhere)."""
    for name, module in list(sys.modules.items()):
        if name.endswith("repos.gate_refresh"):
            worker = getattr(module, "_WORKER", {}).get("thread")
            if worker is not None:
                worker.join()


ANYIO_WORKER = "AnyIO worker thread"  # TestClient runs sync routes on it; it exits when its request loop closes


def leaked_threads(before: set[Any], timeout: float = 10.0) -> list[str]:
    """Names of the threads started since ``before`` (thread idents) that are still alive: each `ANYIO_WORKER` is
    first joined (its stop is asynchronous to the request returning); any other new thread counts at once."""
    new = [t for t in threading.enumerate() if t.ident not in before]
    for thread in new:
        if thread.name == ANYIO_WORKER:
            thread.join(timeout)
    return sorted(t.name for t in new if t.name != ANYIO_WORKER or t.is_alive())


def profile_free_temp_root() -> Path:
    """A temp root with no ``profiles`` path segment: a HERMES_HOME under ``<hermes-root>/profiles/<name>/...``
    (e.g. a worker's scratch TMPDIR) can resolve to that live root, so fresh-profile tests must not use one."""
    for root in (Path(tempfile.gettempdir()), Path.home() / ".cache"):
        if root.is_dir() and "profiles" not in root.resolve().parts:
            return root
    raise RuntimeError("no temp root without a `profiles` path segment; set TMPDIR to one")


@contextlib.contextmanager
def isolated_hermes_home(root: Path | None = None, *, stores: bool = False, fresh: bool = False) -> Iterator[Path]:
    """Run inside a brand-new temporary HERMES_HOME (under ``root`` when given) with isolated Kanban env vars: a home
    whose empty `trail.db` exists (Trail writers append only to an existing one; only Workstream start creates it),
    with ``stores`` an installed one whose empty `kanban.db` exists too (Factonio creates a Card only on both), or with
    ``fresh`` a fresh install with neither store."""
    with tempfile.TemporaryDirectory(prefix="factonio-test-home-", dir=root) as tmp:
        fake_user_home = Path(tmp)
        home = fake_user_home / ".hermes"
        home.mkdir(parents=True, exist_ok=True)
        kanban_db = home / "kanban.db"
        ws_root = home / "kanban" / "workspaces"
        ws_root.mkdir(parents=True, exist_ok=True)

        keys = [
            "HOME",
            "HERMES_HOME",
            "HERMES_PROFILE",
            "HERMES_KANBAN_DB",
            "HERMES_KANBAN_BOARD",
            "HERMES_KANBAN_WORKSPACES_ROOT",
            "HERMES_KANBAN_TASK",
            "HERMES_KANBAN_WORKSPACE",
            "HERMES_KANBAN_RUN_ID",
            "XDG_CACHE_HOME",  # the projection store then lives under the fake HOME, never a real user cache
            *(k for k in os.environ if k.startswith("HERMES_SESSION_")),
        ]
        saved = {k: os.environ.get(k) for k in keys}
        os.environ["HOME"] = str(fake_user_home)
        os.environ["HERMES_HOME"] = str(home)
        os.environ["HERMES_KANBAN_DB"] = str(kanban_db)
        os.environ["HERMES_KANBAN_BOARD"] = "default"
        os.environ["HERMES_KANBAN_WORKSPACES_ROOT"] = str(ws_root)
        os.environ.pop("HERMES_PROFILE", None)
        os.environ.pop("HERMES_KANBAN_TASK", None)
        os.environ.pop("HERMES_KANBAN_WORKSPACE", None)
        os.environ.pop("HERMES_KANBAN_RUN_ID", None)
        os.environ.pop("XDG_CACHE_HOME", None)
        for k in list(os.environ):
            if k.startswith("HERMES_SESSION_"):
                os.environ.pop(k, None)

        # Reset Hermes's cached HERMES_HOME override / kanban init cache if loaded.
        try:
            from hermes_cli import kanban_db_connect as kdc

            kdc._INITIALIZED_PATHS.clear()
        except Exception:
            pass
        try:
            from hermes_cli import projects_db as pdb

            pdb._INITIALIZED_PATHS.clear()
        except Exception:
            pass

        # Test seam: the owner-only `/proc` ancestry probe would see the Kanban worker running this suite.
        try:
            with mock.patch("factonio.config.config._ancestor_environs", return_value=[]):
                if stores:
                    init_land_stores()
                elif not fresh:
                    init_trail_store()
                yield home
        finally:
            _join_gate_refresher()
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def init_trail_store(db_path: Path | None = None, *, absent: bool = False) -> Path:
    """Create the active home's (or ``db_path``'s) empty `trail.db` (schema only), as Workstream start does on a
    fresh install, and return its path; an existing store is left as it is, unless ``absent`` (nothing before created
    one) makes it an ``AssertionError``."""
    from factonio.trail.store import connect, resolve_db_path

    path = resolve_db_path(db_path)
    if absent and os.path.lexists(path):
        raise AssertionError(f"{path.name} already exists: a read or refused write created it")
    connect(db_path, create=True).close()
    return path


def init_land_stores() -> None:
    """Create the active home's empty `kanban.db` and `trail.db` (schemas only)."""
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing():
        pass
    init_trail_store()
