"""Read-only I/O shell of `POST /v2/trail/evidence-draft`: store reads, one optional model call, single flight.

Reads `trail.db` and `kanban.db` only through their ``mode=ro`` openers, session transcripts only through the host's
public ``dispatch_tool("session_search", ...)``, and never writes any store. Every decision (closability, candidate
rows, grounding, status, served text) is `projections.evidence`'s.
"""

from __future__ import annotations

import copy
import importlib
import json
import sqlite3
import threading
from typing import Any, Callable, Mapping, Optional

from . import bootstrap

_config = importlib.import_module(f"{bootstrap.PKG_NAME}.config.config")
_core = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.evidence")
_ledger = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.ledger")
_watermark = importlib.import_module(f"{bootstrap.PKG_NAME}.projections.watermark")
_store_kanban = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.store_kanban")
_vocabulary = importlib.import_module(f"{bootstrap.PKG_NAME}.foundation.vocabulary")
_summaries = importlib.import_module(f"{bootstrap.PKG_NAME}.summaries")

CALL_TIMEOUT_S = 20.0
MAX_TOKENS = 800
MAX_RUNS = 5
MAX_SESSION_EXCERPTS = 6
RETRY_AFTER_S = 5
# At most one evidence model call in flight; a call that outlives its timeout keeps the slot until it exits.
MODEL_SLOTS = _summaries.InFlightSlots(1)
_SESSION_TEXT_KEYS = ("snippet", "content", "text", "summary", "preview")


class DraftNotFound(LookupError):
    """No decision has that id."""


class DraftConflict(RuntimeError):
    """The decision is not (or no longer) flagged, or it is superseded."""


class DraftBusy(RuntimeError):
    """The model slot is held by a draft of another decision."""


class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[dict[str, Any]] = None
        self.error: Optional[BaseException] = None


_FLIGHTS: dict[str, _Flight] = {}
_FLIGHTS_LOCK = threading.Lock()


def draft(decision_id: str, registered: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The draft body for ``decision_id``; concurrent requests for the same id share one flight (and its outcome).

    Raises `DraftNotFound`, `DraftConflict`, `DraftBusy` or `watermark.StoreUnavailableError`."""
    with _FLIGHTS_LOCK:
        flight = _FLIGHTS.get(decision_id)
        leader = flight is None
        if flight is None:
            flight = _FLIGHTS[decision_id] = _Flight()
    if not leader:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return copy.deepcopy(flight.result or {})
    try:
        flight.result = _draft(decision_id, registered)
        return copy.deepcopy(flight.result)
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _FLIGHTS_LOCK:
            _FLIGHTS.pop(decision_id, None)
        flight.done.set()


def _card_runs(card_id: Optional[str]) -> tuple[list[dict[str, Any]], Optional[str]]:
    """``(newest runs first, unavailable reason)`` of the linked card from `kanban.db` (``mode=ro``)."""
    if not card_id:
        return [], "The row names no card."
    try:
        with _watermark.open_kanban() as conn:
            if conn is None or not _watermark.has_table(conn, "task_runs"):
                return [], "kanban.db has no runs."
            runs = _store_kanban.load_runs_by_task(conn, [card_id]).get(card_id, [])
    except (sqlite3.Error, OSError) as exc:
        raise _watermark.StoreUnavailableError(_watermark.STORE_UNAVAILABLE) from exc
    return list(reversed(runs))[:MAX_RUNS], None if runs else "The card has no runs."


def _run_metadata(run: Mapping[str, Any]) -> Any:
    raw = run.get("metadata")
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return None


def _secret_redactor(host: Any) -> Optional[Callable[[str], str]]:
    redact = getattr(host, "redact_text", None)
    return None if not callable(redact) else lambda text: str(redact(text, force=True))


def _session_excerpts(host: Any, query: str) -> tuple[list[Any], Optional[str]]:
    """``(excerpts, unavailable reason)`` from the host's public ``session_search`` tool (never `state.db` directly)."""
    dispatch = getattr(host, "dispatch_tool", None)
    if not callable(dispatch):
        return [], "Session search is unavailable in this process."
    try:
        body = json.loads(str(dispatch("session_search", {"query": query, "limit": 3})))
    except Exception:
        return [], "Session search failed."
    failed = isinstance(body, dict) and (body.get("error") or body.get("success") is False)
    if failed or not isinstance(body, (dict, list)):
        return [], "Session search failed."
    out: list[Any] = []
    todo: list[Any] = [body]
    while todo and len(out) < MAX_SESSION_EXCERPTS:
        node = todo.pop(0)
        if isinstance(node, list):
            todo.extend(node)
        elif isinstance(node, dict):
            ref = str(node.get("session_id") or "session")
            for key in _SESSION_TEXT_KEYS:
                out += _core.prose_excerpt(_core.SOURCE_SESSION, ref, node.get(key))
            todo.extend(v for v in node.values() if isinstance(v, (dict, list)))
    return out[:MAX_SESSION_EXCERPTS], None if out else "Session search found nothing for this card."


def _source(kind: str, available: bool, reason: Optional[str], dropped: int = 0) -> dict[str, Any]:
    if dropped:
        withheld = f"{dropped} excerpt(s) withheld by the Information Barrier."
        reason = f"{reason} {withheld}" if reason else withheld
    return {"kind": kind, "available": available, "reason": reason}


def _call_model(llm: Any, model_info: Mapping[str, Any], messages: list[dict[str, str]]) -> str:
    def call() -> str:
        return _summaries.plugin_llm_complete(llm, model_info, messages, task=_core.EVIDENCE_SLOT,
                                              max_tokens=MAX_TOKENS, timeout_s=CALL_TIMEOUT_S,
                                              purpose=_core.EVIDENCE_SLOT)
    try:
        return str(_summaries.call_with_timeout(call, CALL_TIMEOUT_S, MODEL_SLOTS))
    except _summaries.SlotsExhausted:
        raise DraftBusy("Another evidence draft is in progress.") from None


def _record_excerpts(item: Mapping[str, Any], siblings: list[dict[str, Any]], runs: list[dict[str, Any]]
                     ) -> dict[str, list[Any]]:
    """Unscrubbed excerpts per source kind: the row's own evidence and why, its card's run metadata and summaries,
    and its card's other active Trail rows."""
    card: list[Any] = []
    for run in runs:
        ref = f"{item['card_id']} run {run.get('id')}"
        meta = _vocabulary.scrub_host_paths(_vocabulary.scrub_public(_run_metadata(run)))
        card += [*_core.field_excerpts(_core.SOURCE_CARD, ref, meta),
                 *_core.prose_excerpt(_core.SOURCE_CARD, ref, run.get("summary"))]
    return {
        "row": [*_core.field_excerpts(_core.SOURCE_ROW, None, item["evidence"]),
                *_core.prose_excerpt(_core.SOURCE_ROW, item["id"], item["why"])],
        "card": card,
        "trail": [ex for s in siblings for ex in (*_core.field_excerpts(_core.SOURCE_TRAIL, s["id"], s["evidence"]),
                                                   *_core.prose_excerpt(_core.SOURCE_TRAIL, s["id"], s["why"]))],
    }


def _model_tier(item: Mapping[str, Any], excerpts: list[Any], llm: Any, model_info: Mapping[str, Any]
                ) -> tuple[Optional[str], list[dict[str, str]], list[dict[str, str]], Optional[str]]:
    """``(why, grounded rows, unverified, failure reason)`` of one bounded model call over ``excerpts``."""
    messages, context = _core.model_input(item, excerpts)
    try:
        reply = _call_model(llm, model_info, messages)
        why, grounded, unverified = _core.parse_model_output(reply, context)
        return why, grounded, unverified, None
    except DraftBusy:
        raise
    except TimeoutError:
        return None, [], [], "The evidence model timed out."
    except ValueError:
        return None, [], [], "The evidence model returned an invalid draft."
    except Exception:
        return None, [], [], "The evidence model failed."


def _draft(decision_id: str, registered: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    found = _ledger.load_draft_rows(decision_id, registered)
    if found is None:
        raise DraftNotFound(decision_id)
    item, siblings = found
    if not item["flagged"] or item["is_superseded"]:
        raise DraftConflict(decision_id)
    runs, card_reason = _card_runs(item["card_id"])
    public = _ledger.redactor(_ledger.path_prefixes(registered))
    model_info = _config.resolve_explicit_evidence_model()
    host, llm = _summaries.get_plugin_host(), _summaries.get_plugin_llm()
    secrets = _secret_redactor(host)
    refusal = _core.model_refusal(resolution=item["finding_resolution"], configured=model_info is not None,
                                  worker=_config.is_worker_profile(), bound=llm is not None and secrets is not None)

    def scrub(excerpts: list[Any]) -> tuple[list[Any], int]:
        return _core.scrub_excerpts(excerpts, lambda text: (secrets or str)(public(text)))

    kept = {kind: scrub(raw) for kind, raw in _record_excerpts(item, siblings, runs).items()}
    session: list[Any] = []
    session_dropped, session_reason = 0, refusal
    if refusal is None:
        raw_session, session_reason = _session_excerpts(host, item["card_id"] or item["workstream"] or item["id"])
        session, session_dropped = scrub(raw_session)
    records = [*kept["row"][0], *kept["card"][0], *kept["trail"][0]]
    sources = [_source("trail", True, None, kept["row"][1] + kept["trail"][1]),
               _source("card", card_reason is None, card_reason, kept["card"][1]),
               _source("session", bool(session), session_reason, session_dropped)]
    model_rows: list[dict[str, str]] = []
    unverified: list[dict[str, str]] = []
    why, failure, model = None, refusal if refusal in _core.PARTIAL_REFUSALS else None, None
    if refusal is None and model_info is not None:
        why, model_rows, unverified, failure = _model_tier(item, [*records, *session], llm, model_info)
        if failure is not None:
            sources.append(_source("model", False, failure))
        model = {"slot": _core.EVIDENCE_SLOT, "model_short": _config.bare_model_name(str(model_info["model"]))}
    return _core.assemble(item=item, rows=_core.merge_rows(_core.deterministic_rows(records), model_rows),
                          unverified=unverified, sources=sources, model=model, model_failed=failure is not None,
                          why=why, roots=_watermark.host_roots(registered))
