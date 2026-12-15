"""Read-only trail facts of the one Workstream closure rule (`metrics.workstream_closure.workstream_closure`)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Optional

from .audit import read_rows_ro, wanted_workstreams
from .store import parse_iso, resolve_db_path


def workstream_closure_marks_from_trail(workstreams: Iterable[str], *, db_path: Optional[Path] = None,
                                        conn: Optional[sqlite3.Connection] = None) -> dict[str, dict[str, Any]]:
    """``{workstream: {quick, marked_done_at, marked_done_id, card_ids}}``: the newest ``start_workstream`` row's
    ``skip_define is True`` and the newest ``close_workstream`` row (epoch seconds, id and its evidence ``card_ids``,
    the cards observed at Done; ``None`` without one or on a legacy row).

    Strictly read-only like `workstream_modes_from_trail` (absent / unreadable: ``{}``; a borrowed ``conn``'s
    ``sqlite3.Error`` propagates)."""
    wanted = wanted_workstreams(workstreams)
    rows = read_rows_ro(
        resolve_db_path(db_path),
        "SELECT {ws} AS workstream, decision, id, ts, evidence_json FROM decisions WHERE decision IN "
        f"('start_workstream', 'close_workstream') AND {{ws}} IN ({','.join('?' for _ in wanted)}) "
        "ORDER BY ts DESC, rowid DESC", wanted, conn,
    ) if wanted else None
    out: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        entry = out.setdefault(str(row["workstream"]), {"quick": None, "marked_done_at": None, "marked_done_id": None,
                                                        "card_ids": None})
        try:
            ev = json.loads(row["evidence_json"] or "{}")
        except ValueError:
            ev = None
        ev = ev if isinstance(ev, dict) else {}
        if row["decision"] == "close_workstream" and entry["marked_done_id"] is None:
            try:
                entry["marked_done_at"] = parse_iso(str(row["ts"])).timestamp()
            except ValueError:
                continue
            entry["marked_done_id"], entry["card_ids"] = str(row["id"]), ev.get("card_ids")
        elif row["decision"] == "start_workstream" and entry["quick"] is None:
            entry["quick"] = ev.get("skip_define") is True
    return {ws: {**e, "quick": e["quick"] is True} for ws, e in out.items()}
