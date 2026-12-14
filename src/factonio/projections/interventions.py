"""The `GET /v2/inbox` ``intervention`` of every item (pure, zero I/O): what the owner is asked, why, who can act, the
options and the draft-only responses.

A needs-input card's current block is the newest ``blocked`` / ``block_loop_detected`` event of the card. A Decision
Trail row binds to it only when ``row.evidence.run_id == event.run_id`` (both integers) and the row is not
superseded, so a request raised in an earlier run never becomes the current intervention of a later block. A bound
``role_drift`` row is a ``blocker``; a bound ``intervention_request`` row is a ``decision`` / ``blocker`` when it
validates (`validate_request`), else ``unavailable``; no bound row is a ``legacy`` ``message`` (nothing is inferred
from the reason text). Gate items are ``projected`` from the facts the inbox already holds. Responses are drafts:
nothing here (or in any client) sends, comments on, unblocks or edits a Card.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Optional, TypeGuard

from ..foundation.vocabulary import contains_holdout_reference
from . import taxonomy
from .served import served_text

TYPES: tuple[str, ...] = tuple(code for code, _ in taxonomy.INTERVENTION_TYPES)

REQUEST_DECISION = "intervention_request"
RECHECK_DECISION = "blocker_recheck"
ROLE_DRIFT_DECISION = "role_drift"
BOUND_DECISIONS: tuple[str, ...] = (REQUEST_DECISION, ROLE_DRIFT_DECISION)
REQUEST_SCHEMA = 1
SENTENCES: dict[str, str] = {
    "decision": "A worker needs your decision to continue.",
    "blocker": "A guard stopped this card. No one is waiting for an answer.",
    "message": "A worker is blocked and left a message.",
}
EFFECT = "Puts this draft in the chat composer. Nothing is sent or changed until you send it."
OWNER = "The Repository owner."
GATE_WHO: dict[str, str] = {
    "approve_design": OWNER,
    "publish_change": "The Repository owner. The publish policy of {repo} is \u201cask\u201d.",
    "land_change": "The Repository owner. The landing policy of {repo} is \u201cask\u201d.",
    "review_rejection": "The Repository owner, by countersigning the round.",
    "approve_harness": "The Repository owner. Workers cannot approve a harness.",
}
ROLE_DRIFT_TEXT: dict[bool, tuple[str, str]] = {  # copies reported -> (headline, why), both about the past report
    False: ("A guard stopped this card after it reported modified tracked files in its checkout",
            "A Define card may not edit the Repository. When the guard ran, it reported modified tracked files and "
            "refused the card's tool calls. That report has not been re-checked: the checkout may have changed since."),
    True: ("A guard stopped this card after it reported a copy of a registered Repository without .git",
           "A Define card may not edit the Repository, and git status cannot see edits in a copy. When the guard ran, "
           "it reported the copy and refused the card's tool calls. That report has not been re-checked: the copy "
           "may have changed since."),
}
ROLE_DRIFT_WHO = ("The Repository owner, or whoever changed files in that checkout. Factonio changes nothing "
                  "there.")
OPTION_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# (min, max) characters of each request string after whitespace folding.
LIMITS: dict[str, tuple[int, int]] = {"headline": (1, 300), "why": (1, 600), "id": (1, 40), "label": (1, 80),
                                      "consequence": (1, 300), "what": (1, 200), "result": (1, 300),
                                      "detail": (1, 600)}
_REQUEST_KEYS = frozenset({"schema", "run_id", "kind", "headline", "why", "options", "recommendation", "attempts",
                           "evidence"})
_LIST_MAX = 8

Request = dict[str, Any]


# --- the producer request ---------------------------------------------------------------------------------------


def _int(value: Any) -> TypeGuard[int]:
    return type(value) is int


def fold(value: Any) -> Optional[str]:
    """A request string as one line (every whitespace run one space, trimmed); ``None`` for a non-string or one with
    a NUL or another non-whitespace control character."""
    if not isinstance(value, str) or any((ord(c) < 32 or 0x7F <= ord(c) < 0xA0) and not c.isspace() for c in value):
        return None
    return " ".join(value.split())


def _text(obj: Mapping[str, Any], key: str, path: str, errors: list[str], limit: str = "") -> str:
    lo, hi = LIMITS[limit or key]
    text = fold(obj.get(key))
    if text is None or not lo <= len(text) <= hi:
        errors.append(f"{path}{key}: a single-line string of {lo}..{hi} characters")
        return ""
    return text


def _rows(value: Any, keys: tuple[str, ...], path: str, errors: list[str], hi: int = _LIST_MAX
          ) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > hi:
        errors.append(f"{path}: a list of at most {hi} entries")
        return []
    out = []
    for i, entry in enumerate(value):
        if not isinstance(entry, Mapping) or set(entry) != set(keys):
            errors.append(f"{path}[{i}]: an object with exactly {', '.join(keys)}")
            continue
        out.append({k: _text(entry, k, f"{path}[{i}].", errors) for k in keys})
    return out


def _options(kind: str, raw: Mapping[str, Any], errors: list[str]) -> list[dict[str, str]]:
    value = raw.get("options")
    if kind == "blocker":
        if value not in (None, []):
            errors.append("options: a blocker has no options")
        return []
    if not isinstance(value, list) or not 2 <= len(value) <= 6:
        errors.append("options: a decision has 2..6 options")
        return []
    options = _rows(value, ("id", "label", "consequence"), "options", errors, 6)
    ids = [o["id"] for o in options]
    if any(not OPTION_ID_RE.fullmatch(i) for i in ids) or len(set(ids)) != len(ids):
        errors.append("options[].id: unique lowercase slugs of 1..40 characters")
    return options


def _recommendation(kind: str, raw: Mapping[str, Any], ids: Sequence[str], errors: list[str]
                    ) -> Optional[dict[str, str]]:
    value = raw.get("recommendation")
    if kind == "blocker":
        if value is not None:
            errors.append("recommendation: a blocker has no recommendation")
        return None
    if not isinstance(value, Mapping) or set(value) != {"option_id", "why"}:
        errors.append("recommendation: an object with exactly option_id, why")
        return None
    if value.get("option_id") not in ids:
        errors.append("recommendation.option_id: one of the options' ids")
    return {"option_id": str(value.get("option_id")), "why": _text(value, "why", "recommendation.", errors)}


def validate_request(raw: Any) -> tuple[Optional[Request], list[str]]:
    """``(request, [])`` of one valid ``intervention_request`` evidence object (strings folded), else ``(None,
    errors)`` naming each failed field. Unknown keys, a non-integer ``run_id`` and any schema but `REQUEST_SCHEMA`
    fail closed; the first error is ``schema: ...`` exactly when the schema is the cause."""
    if not isinstance(raw, Mapping):
        return None, ["request: an object"]
    if not _int(raw.get("schema")) or raw.get("schema") != REQUEST_SCHEMA:
        return None, [f"schema: must be {REQUEST_SCHEMA}"]
    errors = [f"{key}: unknown field" for key in sorted(set(raw) - _REQUEST_KEYS, key=str)]
    if not _int(raw.get("run_id")) or raw["run_id"] < 1:
        errors.append("run_id: a positive integer")
    kind = raw.get("kind")
    if kind not in ("decision", "blocker"):
        errors.append("kind: decision or blocker")
        kind = "blocker"
    request: Request = {"schema": REQUEST_SCHEMA, "run_id": raw.get("run_id"), "kind": kind,
                        "headline": _text(raw, "headline", "", errors), "why": _text(raw, "why", "", errors)}
    request["options"] = _options(kind, raw, errors)
    request["recommendation"] = _recommendation(kind, raw, [o["id"] for o in request["options"]], errors)
    request["attempts"] = _rows(raw.get("attempts"), ("what", "result"), "attempts", errors)
    request["evidence"] = _rows(raw.get("evidence"), ("label", "detail"), "evidence", errors)
    return (None, errors) if errors else (request, [])


# --- the producer tool and the kanban_block handoff check (pure) -----------------------------------------------

RUNTIME_KEYS = ("schema", "run_id")  # bound by `factonio_request_intervention` from the worker run, never supplied
HANDOFF_MAX_REFUSALS = 2


def parse_run_id(raw: Any) -> Optional[int]:
    """A positive decimal run id (``HERMES_KANBAN_RUN_ID``), else ``None``."""
    text = raw.strip() if isinstance(raw, str) else ""
    return int(text) if text.isascii() and text.isdigit() and int(text) > 0 else None


def _request_strings(request: Request) -> Iterator[tuple[str, str]]:
    yield "headline", request["headline"]
    yield "why", request["why"]
    for key in ("options", "attempts", "evidence"):
        for i, row in enumerate(request[key]):
            yield from ((f"{key}[{i}].{field}", text) for field, text in row.items())
    if request["recommendation"] is not None:
        yield "recommendation.why", request["recommendation"]["why"]


def request_from_args(args: Any, run_id: int) -> tuple[Optional[Request], list[str]]:
    """The ``intervention_request`` evidence of one tool call: the worker's fields bound to ``run_id`` and validated
    (`validate_request`), else ``(None, errors)``. A supplied ``schema`` / ``run_id`` and any string naming a
    restricted scenario term are errors (each names its field, never the text)."""
    if not isinstance(args, Mapping):
        return None, ["request: an object"]
    errors = [f"{key}: bound from the worker run; do not supply it" for key in RUNTIME_KEYS if key in args]
    fields = {k: v for k, v in args.items() if k not in RUNTIME_KEYS}
    request, invalid = validate_request({**fields, "schema": REQUEST_SCHEMA, "run_id": run_id})
    errors += invalid
    if request is not None:
        errors += [f"{path}: names a restricted scenario term; rephrase it" for path, text in _request_strings(request)
                   if contains_holdout_reference(text)]
    return (request, []) if request is not None and not errors else (None, errors)


def current_request_id(rows: Sequence[Mapping[str, Any]], card_id: str, run_id: int) -> Optional[str]:
    """The id of the unsuperseded ``intervention_request`` row of ``card_id`` raised in run ``run_id`` (``rows``
    newest first, as `trail.query_decisions_by_name` returns them), else ``None``."""
    for row in rows:
        evidence = row.get("evidence")
        if (row.get("decision") == REQUEST_DECISION and row.get("card_id") == card_id
                and not row.get("is_superseded") and isinstance(evidence, Mapping)
                and _int(evidence.get("run_id")) and evidence["run_id"] == run_id):
            return str(row["id"])
    return None


_CORRECTABLE_BLOCKS = {"blocked": "blocked", "block_loop_detected": "triage"}  # block event kind -> Card status


def request_window(card: Mapping[str, Any], block: Optional[Mapping[str, Any]], latest_run: Any, run_id: int
                   ) -> Optional[str]:
    """Whether run ``run_id`` of ``card`` (its ``tasks`` row) may record a request now: ``"running"`` while it is the
    Card's live current run; ``"blocked"`` (correction only: the run must already hold a request) while the Card is
    still parked by that run's own ``needs_input`` block, i.e. ``block`` (the Card's newest ``blocked`` /
    ``block_loop_detected`` event) carries ``run_id`` and kind ``needs_input``, ``run_id`` is the Card's newest run
    (``latest_run``) and no run is live. Anything else (another, stale, resumed or closed run, an unrelated block):
    ``None``."""
    status = card.get("status")
    if status == "running":
        return "running" if card.get("current_run_id") == run_id else None
    payload = block.get("payload") if block is not None else None
    if (block is None or not isinstance(payload, Mapping) or card.get("current_run_id") is not None
            or _CORRECTABLE_BLOCKS.get(str(block.get("kind"))) != status):
        return None
    same_run = _int(block.get("run_id")) and block["run_id"] == run_id and _int(latest_run) and latest_run == run_id
    return "blocked" if same_run and payload.get("kind") == "needs_input" else None


def factonio_card(skills: Sequence[str]) -> bool:
    """Whether a Card is a Factonio worker Card: it carries a bundled ``factonio:*`` skill."""
    return any(s.strip().lower().startswith("factonio:") for s in skills)


def handoff_check_due(kind: Any, run_id: Optional[int], *, drift_refused: bool, refusals: int) -> bool:
    """Whether a worker's ``kanban_block`` must first prove a request for its run: kind ``needs_input``, a run id, no
    role-drift refusal in this process and fewer than `HANDOFF_MAX_REFUSALS` refusals so far (so a worker is never
    stranded)."""
    return (kind == "needs_input" and run_id is not None and not drift_refused
            and refusals < HANDOFF_MAX_REFUSALS)


def decide_block_handoff(*, due: bool, factonio: bool, has_request: bool, refusals: int) -> Optional[str]:
    """The refusal message of a due ``kanban_block`` on a Factonio Card with no request for the current run, else
    ``None``. The message carries the whole instruction (no skill text is needed)."""
    if not due or not factonio or has_request:
        return None
    n = refusals + 1
    return (f"BLOCKED: kanban_block needs_input handoff ({n} of {HANDOFF_MAX_REFUSALS}): this run recorded no "
            "factonio_request_intervention request, so the owner would get only free prose. First call "
            "factonio_request_intervention with a one-line headline (the question or blocker in plain language), why "
            "it matters, and kind \"decision\" (2..6 options, each {id, label, consequence}, plus a recommendation "
            "{option_id, why}) or kind \"blocker\" (no options or recommendation); optional attempts [{what, result}] "
            "and evidence [{label, detail}]. Then call kanban_block again with the same reason. "
            + ("This is the last refusal: a further kanban_block proceeds without a request."
               if n >= HANDOFF_MAX_REFUSALS else ""))


# --- binding (pure) ---------------------------------------------------------------------------------------------


def bind(event: Optional[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """The Trail row bound to the current block ``event``: an unsuperseded `BOUND_DECISIONS` row whose
    ``evidence.run_id`` is the event's integer ``run_id`` (a ``role_drift`` row first, then the newest). ``None``
    without an event, a run id or such a row."""
    run_id = (event or {}).get("run_id")
    if not _int(run_id):
        return None
    bound = [r for r in rows if r.get("decision") in BOUND_DECISIONS and r.get("superseded") is not True
             and isinstance(r.get("evidence"), Mapping) and _int(r["evidence"].get("run_id"))
             and r["evidence"]["run_id"] == run_id]
    drift = [r for r in bound if r["decision"] == ROLE_DRIFT_DECISION]
    return (drift or bound)[-1] if bound else None


# --- briefs (pure) ----------------------------------------------------------------------------------------------


def _base(type_: str, provenance: str, **kw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"type": type_, "provenance": provenance, "unavailable_reason": None, "headline": None,
                           "why": None, "who_can_act": OWNER, "options": [], "recommendation": None,
                           "condition": None, "parked": None, "replies_since": 0, "message_clipped": False,
                           "responses": []}
    out.update(kw)
    return out


def _draft_head(card_id: str, title: Optional[str]) -> str:
    return f"Re: Factonio card {card_id}" + (f" ({title})" if title else "")


def message_responses(card_id: Optional[str], title: Optional[str]) -> list[dict[str, str]]:
    """The one generic draft of a ``message`` (none without a card id: a draft always names the card)."""
    if card_id is None:
        return []
    return [{"id": "reply", "label": "Draft a reply", "effect": EFFECT,
             "draft": f"{_draft_head(card_id, title)}\n\nMy reply: "}]


def decision_responses(card_id: Optional[str], title: Optional[str], options: Sequence[Mapping[str, Any]]
                       ) -> list[dict[str, str]]:
    """One draft per option of a ``decision``, each naming the card and the chosen option's label."""
    if card_id is None:
        return []
    head = _draft_head(card_id, title)
    return [{"id": o["id"], "label": f"Draft answer: {o['label']}", "effect": EFFECT,
             "draft": f"{head}\nDecision: {o['label']}\n\nNotes: "} for o in options]


def _served_all(values: Sequence[str], roots: Sequence[str]) -> Optional[list[str]]:
    """Each value served whole (never clipped: requests are already bounded), or ``None`` when the information barrier
    or a host path withholds any of them."""
    out = [served_text(v, max(len(v), 1), roots) for v in values]
    return None if any(s is None for s in out) else [s for s in out if s is not None]


def _structured(request: Request, roots: Sequence[str], card_id: Optional[str], title: Optional[str]
                ) -> dict[str, Any]:
    options, rec = request["options"], request["recommendation"]
    texts = [request["headline"], request["why"], *(t for o in options for t in (o["label"], o["consequence"]))]
    served = _served_all([*texts, *([rec["why"]] if rec else [])], roots)
    # Completeness is a property of the whole request: a withheld attempt or evidence line withholds the brief too.
    support = [t for key in ("attempts", "evidence") for row in request[key] for t in row.values()]
    if served is None or _served_all(support, roots) is None:
        return _base("message", "unavailable", unavailable_reason="withheld",
                     responses=message_responses(card_id, title))
    headline, why, *rest = served
    shown = [{"id": o["id"], "label": rest[2 * i], "consequence": rest[2 * i + 1],
              "recommended": rec is not None and o["id"] == rec["option_id"]} for i, o in enumerate(options)]
    if request["kind"] == "blocker":
        return _base("blocker", "structured", headline=headline, why=why)
    return _base("decision", "structured", headline=headline, why=why, options=shown,
                 recommendation={"option_id": rec["option_id"], "why": rest[-1]} if rec else None,
                 responses=decision_responses(card_id, title, shown))


def _condition(row: Mapping[str, Any], roots: Sequence[str]) -> dict[str, Any]:
    """The ``role_drift`` condition: reported time, the registered slug every reported checkout resolves to (the
    loader replaces each checkout ``path`` by its registered ``repo`` or ``None``; never a host path) and the
    reported file names: every name stored on the row, in order and whole (a host path or barrier-tainted name is
    dropped, never clipped)."""
    evidence = row["evidence"]
    checkouts = [c for c in evidence.get("checkouts") or () if isinstance(c, Mapping)]
    slugs = {c.get("repo") for c in checkouts}
    repo = slugs.pop() if len(slugs) == 1 and not evidence.get("copies") else None
    files = [f for c in checkouts if isinstance(c.get("files"), list) for f in c["files"] if isinstance(f, str)]
    facts = [s for s in (served_text(f, max(len(f), 1), roots) for f in files) if s is not None]
    return {"code": ROLE_DRIFT_DECISION, "reported_ms": row.get("ts_ms"), "check": "not_checked",
            "checked_ms": None, "repo": served_text(repo, 100, roots), "facts": facts}


def _parked(status: Any, payload: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """``{code: block_loop, recurrences, limit}`` of a ``triage`` card (``recurrences`` and ``limit`` from the block
    event: ``0`` / ``None`` when absent), else ``None``."""
    if status != "triage":
        return None
    count, limit = payload.get("recurrences"), payload.get("limit")
    return {"code": "block_loop", "recurrences": count if _int(count) and count >= 0 else 0,
            "limit": limit if _int(limit) and limit >= 0 else None}


def _clipped(reason: Any, context: Optional[str], roots: Sequence[str]) -> bool:
    """Whether the served ``context`` holds less than the whole worker message (clipped or withheld)."""
    if not isinstance(reason, str) or not reason.strip():
        return False
    return context is None or context != served_text(reason, max(len(reason), 1), roots)


def reply_brief(status: Any, card_id: Optional[str], title: Optional[str], block: Optional[Mapping[str, Any]],
                reason: Any, context: Optional[str], roots: Sequence[str] = ()) -> dict[str, Any]:
    """The ``intervention`` of one ``reply_blocked`` item. ``block`` is the loader's fact of the card's current block
    (``event``, ``rows``, ``replies_since``), ``reason`` the worker message after redaction and ``context`` the
    item's served context."""
    block = block or {}
    event = block.get("event") if isinstance(block.get("event"), Mapping) else None
    row = bind(event, block.get("rows") or ())
    if row is None:
        out = _base("message", "legacy", responses=message_responses(card_id, title))
    elif row["decision"] == ROLE_DRIFT_DECISION:
        headline, why = ROLE_DRIFT_TEXT[bool(row["evidence"].get("copies"))]
        out = _base("blocker", "structured", headline=headline, why=why, who_can_act=ROLE_DRIFT_WHO,
                    condition=_condition(row, roots))
    else:
        request, errors = validate_request(row["evidence"])
        if request is None:
            cause = "unsupported_schema" if errors[0].startswith("schema:") else "invalid_request"
            out = _base("message", "unavailable", unavailable_reason=cause,
                        responses=message_responses(card_id, title))
        else:
            out = _structured(request, roots, card_id, title)
    payload = (event or {}).get("payload")
    replies = block.get("replies_since")
    return {**out, "parked": _parked(status, payload if isinstance(payload, Mapping) else {}),
            "replies_since": replies if _int(replies) and replies >= 0 else 0,
            "message_clipped": _clipped(reason, context, roots)}


def gate_brief(kind: str, title: str, repo: Optional[str]) -> dict[str, Any]:
    """The ``projected`` intervention of a gate item: its title as headline, who can act from the kind (and the
    Repository whose policy is ``ask``); its ``actions[]`` are the item's own."""
    who = GATE_WHO.get(kind, OWNER).format(repo=repo or "this Repository")
    return _base("gate", "projected", headline=title, who_can_act=who)


def sentence(intervention: Mapping[str, Any]) -> str:
    """The ``reply_blocked`` item sentence of an intervention type (an unknown type reads as a message)."""
    return SENTENCES.get(intervention["type"], SENTENCES["message"])
