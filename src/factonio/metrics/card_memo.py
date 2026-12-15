"""Per-read memo of the pure per-card parses a Thread Card read repeats (pure core, zero I/O).

One `kanban.db` read transaction sees exactly one task row and one run list per card id, so a card's targets,
workstream-mode stamp and each run's decoded ``metadata`` are computed once per read and shared by the page, the
workstream snapshots and the coverage cards. The memo is a plain dict owned by one read (never module state).
"""

from __future__ import annotations

from functools import partial
from typing import Any, Callable, Optional

from ..foundation.store_kanban import CARD_KEYS, KnownCards
from ..verification.panel import card_targets, parse_json_dict, parse_unit_slug, parse_workstream_mode
from ..verification.panel_parts.stamps import card_header_block

Targets = tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]
# ``(kind, card or run id)`` -> parse result of one read.
CardMemo = dict[tuple[str, Any], Any]


def _once(memo: Optional[CardMemo], key: tuple[str, Any], compute: Callable[[], Any]) -> Any:
    if memo is None:
        return compute()
    if key not in memo:
        memo[key] = compute()
    return memo[key]


def header_once(task: dict[str, Any], memo: Optional[CardMemo]) -> Optional[str]:
    """`card_header_block` of a ``str`` body without ``\\r`` (then a prefix of it), cut once per card per read; else
    ``None`` (callers cut their own)."""
    body = task.get("body")
    if not isinstance(body, str) or "\r" in body:
        return None
    header: str = _once(memo, ("header", task["id"]), partial(card_header_block, body))
    return header if body.startswith(header) else None


def targets_once(task: dict[str, Any], runs: list[dict[str, Any]], memo: Optional[CardMemo]) -> Targets:
    """`card_targets` resolved at most once per card per read; every caller gets its own ``pr`` / ``local_target``
    dict copies (they are embedded in, and may be stamped on, distinct card rows)."""
    def resolve() -> Targets:
        header = header_once(task, memo)
        return card_targets(task, runs, header=header)

    pr, local = _once(memo, ("targets", task["id"]), resolve)
    return (None if pr is None else dict(pr), None if local is None else dict(local))


def workstream_mode_once(task: dict[str, Any], runs: list[dict[str, Any]], memo: Optional[CardMemo]
                         ) -> Optional[dict[str, Any]]:
    """`parse_workstream_mode` parsed at most once per card per read (callers only read the result)."""
    mode: Optional[dict[str, Any]] = _once(memo, ("mode", task["id"]), lambda: parse_workstream_mode(
        task, runs, header=header_once(task, memo)))
    return mode


def with_units(rows: list[dict[str, Any]], memo: Optional[CardMemo]) -> list[dict[str, Any]]:
    """``rows`` with each memoized header's `parse_unit_slug` as a copied row's ``unit``: exactly the slug the Unit
    readers (`summarize_unit_retries`, `evaluate_workstream_closure`) parse from its body (`validate_unit_slug` is
    idempotent), without cutting the body again. Rows that already carry ``unit``, or whose header is not memoized
    (``\\r`` bodies), are kept as they are."""
    if memo is None:
        return rows
    out = []
    for row in rows:
        header = None if "unit" in row else header_once(row, memo)
        out.append(row if header is None else {**row, "unit": parse_unit_slug(header)})
    return out


def decoded_metadata(run_id: Any, raw: Any, memo: Optional[CardMemo]) -> Any:
    """`parse_json_dict` of run ``run_id``'s ``metadata`` ``raw``, decoded once per run per read (read-only)."""
    return _once(memo, ("metadata", run_id), partial(parse_json_dict, raw))


def decode_run_metadata(runs_by_task: dict[str, list[dict[str, Any]]], memo: Optional[CardMemo] = None
                        ) -> dict[str, list[dict[str, Any]]]:
    """Replace each run's ``metadata`` JSON text by its `parse_json_dict` value, decoded once per run per read (every
    reader parses it through `parse_json_dict`, which returns a dict as-is); the decoded dicts are read-only."""
    for runs in runs_by_task.values():
        for run in runs:
            run["metadata"] = decoded_metadata(run["id"], run.get("metadata"), memo)
    return runs_by_task


def remember_cards(rows: list[dict[str, Any]], runs_by_task: dict[str, list[dict[str, Any]]],
                   memo: Optional[CardMemo]) -> None:
    """Record each read card row (its `CARD_KEYS` values, copied now) and its runs for `known_cards`."""
    if memo is not None:
        for row in rows:
            memo[("card", row["id"])] = ({k: row[k] for k in CARD_KEYS}, runs_by_task.get(row["id"], []))


def known_cards(memo: Optional[CardMemo]) -> KnownCards:
    """Every card `remember_cards` recorded in this read, keyed by task id."""
    return {key[1]: value for key, value in (memo or {}).items() if key[0] == "card"}
