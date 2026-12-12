"""`GET /status` per-workstream count shares a cold `/v2` read decided (`workstreams.load_scope`), reused by
`GET /status` only at exactly the store state that read saw (process-local `memo` slot, no disk I/O)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Optional

from .. import trail
from ..foundation.store_kanban import resolve_kanban_db_path
from ..metrics.card_scope import StatusShare
from . import memo
from .watermark import Watermark, status_shares_key, status_version


def status_shares(mark: Watermark) -> Optional[Mapping[str, StatusShare]]:
    """``{workstream: StatusShare}`` a read decided at exactly ``mark``'s store state, else ``None``."""
    paths = (os.path.realpath(resolve_kanban_db_path()), os.path.realpath(trail.trail_db_path()))
    shares: Optional[Mapping[str, StatusShare]] = memo.peek(status_shares_key(paths), status_version(mark))
    return shares
