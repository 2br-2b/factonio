"""Read-only investigation report viewer (`GET /workstreams/{workstream}/report`): confined, bounded, redacted."""

from __future__ import annotations

import importlib
import os
import stat
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException

from . import bootstrap, validation

_config = importlib.import_module(f"{bootstrap.PKG_NAME}.config.config")
_served = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.served")
_validators = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.validators")


_REPORT_NAME = "investigation.md"


_REPORT_MAX_BYTES = 256 * 1024


def _hermes_path_markers() -> tuple[str, ...]:
    home = _config.get_root_hermes_home_path()
    return _served.path_markers((str(home), str(home.resolve()), _served.RUNS_MARKER))


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def _read_confined_report(workstream_dir: str) -> Optional[tuple[bytes, os.stat_result]]:
    """Read ``<hermes_home>/plugin-data/factonio/runs/<workstream>/investigation.md`` through pinned dir fds.

    No component below the Hermes home may be a symlink or change identity mid-walk (``403``); a
    missing component returns ``None``. Every descriptor is closed before returning.
    """
    forbidden = HTTPException(status_code=403, detail="The investigation report is not a regular file.")
    parts = ("plugin-data", _config.PLUGIN_ID, "runs", workstream_dir)
    fds: list[int] = []
    try:
        try:
            fds.append(os.open(_config.get_root_hermes_home_path(), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)))
            for name in parts:
                fds.append(os.open(name, _DIR_FLAGS, dir_fd=fds[-1]))
            fds.append(os.open(_REPORT_NAME, _FILE_FLAGS, dir_fd=fds[-1]))
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise forbidden from exc
        st = os.fstat(fds[-1])
        if not stat.S_ISREG(st.st_mode):
            raise forbidden
        # Re-check every pinned component still names the opened inode (no swap during the walk).
        for parent, name, fd in zip(fds, (*parts, _REPORT_NAME), fds[1:], strict=False):
            try:
                now = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except OSError as exc:
                raise forbidden from exc
            pinned = os.fstat(fd)
            if (now.st_dev, now.st_ino) != (pinned.st_dev, pinned.st_ino):
                raise forbidden
        with os.fdopen(fds.pop(), "rb") as fh:
            return fh.read(_REPORT_MAX_BYTES + 1), st
    finally:
        for fd in fds:
            os.close(fd)


def workstream_report(workstream: str) -> Any:
    safe = _validators.safe_workstream_dirname(validation.validate_workstream_slug(workstream))
    result: dict[str, Any] = {
        "ok": True, "exists": False, "workstream": workstream, "filename": _REPORT_NAME, "content": None,
        "updated_at": None, "size_bytes": 0, "truncated": False, "redacted": False,
    }
    read = _read_confined_report(safe)
    if read is None:
        return result
    data, st = read
    if b"\x00" in data:
        raise validation.unprocessable("The investigation report contains binary (NUL) data.")
    # Fail-closed line policy (decision d_fc009afdf6ad): prose is never parsed for paths (`served.served_lines`).
    # A read past the limit is a bounded prefix: its final line was never seen whole, so it is withheld too.
    served = _served.served_lines(data, _hermes_path_markers(), max_bytes=_REPORT_MAX_BYTES,
                                  complete=len(data) <= _REPORT_MAX_BYTES)
    result.update(
        exists=True,
        content=served.text,
        updated_at=datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
        size_bytes=int(st.st_size),
        truncated=served.truncated,  # an incomplete read is truncated even when withholding shortened the excerpt
        redacted=served.withheld_lines > 0,
    )
    return result
