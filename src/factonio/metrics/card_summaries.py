"""Opt-in `summaries.db` enrichment of Thread Cards: read-only, barrier re-checked, fail closed.

Adds ``display_name`` / ``unit_names`` / ``panel_summaries`` / ``gate_summaries`` to each workstream and
``display_title`` / ``attention_summary`` / ``watchdog_alert`` to each card. Every value comes from a `ready`
row that `summaries.read_ready_details` has already re-validated against the information barrier; a
missing, unreadable or corrupt store yields ``None`` / ``{}``. Never creates `summaries.db`, never enqueues
(no backfill) and never starts a thread. Raw card fields are left untouched.

Entity keys: ``workstream_name`` -> workstream; ``unit_name`` -> ``<workstream>::<stable_unit_key>``; ``card_name`` /
``card_attention`` / ``watchdog_alert`` -> card id; ``panel_disagreement`` -> panel id; ``gate_hold`` ->
``<repo_lower>#<pr_number>``. The seam ``read_summary_details`` is looked up on the `metrics` facade.
"""

from __future__ import annotations

import math
import sys
from types import ModuleType
from collections.abc import Mapping
from typing import Any, Iterable, Optional

from ..summaries import stable_unit_key, unit_entity_key
from ..foundation.vocabulary import GLOSSARY_CANONICAL_PHASES, INCONCLUSIVE_VERDICTS, REJECT_VERDICTS, VERIFY_PHASES

_UNIT_PHASES = frozenset({"build", "verify-code", "verify-behavior"})
_ATTENTION_STATUSES = frozenset({"blocked", "triage"})
_SETTLED_STATUSES = frozenset({"done", "archived"})
_OPEN_VERDICTS = REJECT_VERDICTS | INCONCLUSIVE_VERDICTS

Details = dict[str, dict[str, Any]]


def _facade() -> ModuleType:
    return sys.modules[__name__.rpartition(".")[0]]


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _read(kind: str, keys: Iterable[str]) -> Details:
    wanted = sorted({k for k in keys if k})
    return _facade().read_summary_details(kind, wanted) if wanted else {}


def card_phase(card: Mapping[str, Any]) -> Optional[str]:
    """The card's canonical wire phase: canonical and historical spellings of one phase compare equal."""
    phase = card.get("phase")
    return GLOSSARY_CANONICAL_PHASES.get(phase, phase) if isinstance(phase, str) else None


def is_boilerplate_verify(card: Mapping[str, Any]) -> bool:
    """Code / Behavior / Formal Check cards keep their deterministic labels (never a summary name)."""
    return card_phase(card) in VERIFY_PHASES or str(card.get("title") or "").lower().startswith("[verify")


def needs_attention(card: Mapping[str, Any]) -> bool:
    return (card.get("status") in _ATTENTION_STATUSES or card.get("verdict") in _OPEN_VERDICTS
            or bool(card.get("last_error")))


def is_fresh(entry: Mapping[str, Any], run_started: Optional[float]) -> bool:
    """A row created no earlier than the card's latest run started; older runs' summaries are stale."""
    if run_started is None:
        return True
    created = _number(entry.get("created_at"))
    return created is not None and created >= run_started


def unit_key_candidates(card: Mapping[str, Any]) -> set[str]:
    """Every `stable_unit_key` form a delivery card can contribute (slug, root Build card, PR, branch)."""
    phase = card_phase(card)
    if phase not in _UNIT_PHASES:
        return set()
    pr, local = card.get("pr"), card.get("local_target")
    pr = pr if isinstance(pr, Mapping) else {}
    local = local if isinstance(local, Mapping) else {}
    forms: tuple[dict[str, Any], ...] = (
        {"unit_slug": card.get("unit")},
        {"earliest_impl_card_id": card.get("id")} if phase == "build" else {},
        {"repo": pr.get("repo"), "pr_number": pr.get("number")},
        {"branch": local.get("branch")},
    )
    return {key for key in (stable_unit_key(**form) for form in forms) if key}


def gate_key(card: Mapping[str, Any]) -> Optional[str]:
    pr = card.get("pr")
    if not isinstance(pr, Mapping):
        return None
    repo, number = _text(pr.get("repo")), pr.get("number")
    if repo is None or isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return None
    return f"{repo.lower()}#{number}"


def watchdog_alert(card: Mapping[str, Any], entry: Optional[Mapping[str, Any]],
                   run_started: Optional[float]) -> Optional[dict[str, Any]]:
    """``{kind, headline, detail, raw_reason, updated_at}`` for a live card's current-run alert, else ``None``."""
    if entry is None or card.get("status") in _SETTLED_STATUSES or not is_fresh(entry, run_started):
        return None
    fields, payload = entry.get("fields") or {}, entry["payload"]
    return {
        "kind": _text(fields.get("kind")) or "watchdog",
        "headline": payload["headline"],
        "detail": payload["detail"],
        "raw_reason": _text(fields.get("reason")) or "",
        "updated_at": _number(entry.get("updated_at")),
    }


def attention_summary(card: Mapping[str, Any], entry: Optional[Mapping[str, Any]],
                      alert: Optional[Mapping[str, Any]], run_started: Optional[float]) -> Optional[dict[str, str]]:
    """The card's own attention summary while it needs attention, else its Watchdog alert, else ``None``."""
    if entry is not None and needs_attention(card) and is_fresh(entry, run_started):
        return {**entry["payload"], "kind": "card_attention"}
    if alert is not None:
        return {"headline": alert["headline"], "detail": alert["detail"], "kind": "watchdog_alert"}
    return None


def _payloads(details: Details, keys: Mapping[str, str]) -> dict[str, Any]:
    """``{public key: payload}`` for each ``{public key: entity key}`` that has a ready row."""
    return {pub: details[ent]["payload"] for pub, ent in sorted(keys.items()) if ent in details}


def _workstream_keys(cards: list[dict[str, Any]], workstream: str) -> dict[str, dict[str, str]]:
    mine = [c for c in cards if c.get("workstream") == workstream]
    units = {key for c in mine for key in unit_key_candidates(c)}
    return {
        "unit_names": {key: unit_entity_key(workstream, key) for key in units},
        "panel_summaries": {str(c["panel_id"]): str(c["panel_id"]) for c in mine if _text(c.get("panel_id"))},
        "gate_summaries": {key: key for key in (gate_key(c) for c in mine) if key},
    }


_WORKSTREAM_KINDS = {"unit_names": "unit_name", "panel_summaries": "panel_disagreement",
                     "gate_summaries": "gate_hold"}


WorkstreamKeys = dict[str, dict[str, str]]


def _enrich_workstreams(cards: list[dict[str, Any]], workstreams: dict[str, dict[str, Any]],
                        keys_out: Optional[dict[str, WorkstreamKeys]] = None) -> None:
    by_workstream: dict[Any, list[dict[str, Any]]] = {}
    for card in cards:
        by_workstream.setdefault(card.get("workstream"), []).append(card)
    keys = {workstream: _workstream_keys(by_workstream.get(workstream, []), workstream) for workstream in workstreams}
    if keys_out is not None:
        keys_out.update(keys)
    names = _read("workstream_name", workstreams)
    details = {
        field: _read(kind, (ent for per in keys.values() for ent in per[field].values()))
        for field, kind in _WORKSTREAM_KINDS.items()
    }
    for workstream, entry in workstreams.items():
        entry["display_name"] = (names.get(workstream) or {}).get("payload")
        for field in _WORKSTREAM_KINDS:
            entry[field] = _payloads(details[field], keys[workstream][field])


def card_summary_kinds(card: Mapping[str, Any]) -> tuple[str, ...]:
    """The card-keyed summary kinds the enrichment reads for ``card``."""
    return tuple(kind for kind, read in (("card_name", not is_boilerplate_verify(card)),
                                         ("card_attention", needs_attention(card)),
                                         ("watchdog_alert", card.get("status") not in _SETTLED_STATUSES)) if read)


def summary_read_set(cards: list[dict[str, Any]], workstream: str,
                     keys: Optional[WorkstreamKeys] = None) -> frozenset[tuple[str, str]]:
    """Every ``(kind, entity_key)`` `enrich_with_summaries` reads for ``workstream``'s entry and cards (the same
    `_workstream_keys` / `card_summary_kinds` selection), so a cached projection knows which rows it depends on.
    ``keys``: the `_workstream_keys` the same read's `enrich_with_summaries` already derived (``keys_out``)."""
    mine = [c for c in cards if c.get("workstream") == workstream]
    keys = _workstream_keys(mine, workstream) if keys is None else keys
    return frozenset({("workstream_name", workstream),
                      *((kind, ent) for field, kind in _WORKSTREAM_KINDS.items() for ent in keys[field].values()),
                      *((kind, str(c.get("id"))) for c in mine for kind in card_summary_kinds(c))})


def _enrich_cards(cards: list[dict[str, Any]], run_starts: Mapping[str, Optional[float]]) -> None:
    ids = {str(c.get("id")): c for c in cards}
    kinds = {cid: card_summary_kinds(c) for cid, c in ids.items()}
    names, attention, alerts = (_read(kind, (cid for cid, k in kinds.items() if kind in k))
                                for kind in ("card_name", "card_attention", "watchdog_alert"))
    for cid, card in ids.items():
        started = run_starts.get(cid)
        card["display_title"] = None if is_boilerplate_verify(card) else (names.get(cid) or {}).get("payload")
        card["watchdog_alert"] = watchdog_alert(card, alerts.get(cid), started)
        card["attention_summary"] = attention_summary(card, attention.get(cid), card["watchdog_alert"], started)


def enrich_with_summaries(cards: list[dict[str, Any]], workstreams: dict[str, dict[str, Any]],
                          run_starts: Mapping[str, Optional[float]],
                          keys_out: Optional[dict[str, WorkstreamKeys]] = None) -> None:
    """Add the additive summary fields in place (``run_starts``: card id -> latest run start); an optional
    ``keys_out`` sink receives each workstream's `_workstream_keys` (for `summary_read_set`)."""
    _enrich_workstreams(cards, workstreams, keys_out)
    _enrich_cards(cards, run_starts)


def latest_run_starts(runs_by_task: Mapping[str, list[dict[str, Any]]]) -> dict[str, Optional[float]]:
    return {str(tid): _number(runs[-1].get("started_at")) if runs else None for tid, runs in runs_by_task.items()}
