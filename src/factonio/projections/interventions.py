"""The `GET /v2/inbox` ``intervention`` of every item (pure, zero I/O): what the owner is asked, why, who can act, the
options and the draft-only responses.

A needs-input card's current block is the newest ``blocked`` / ``block_loop_detected`` event of the card. A Decision
Trail row binds to it only when ``row.evidence.run_id == event.run_id`` (both integers) and the row is not
superseded, so a request raised in an earlier run never becomes the current intervention of a later block. A bound
``role_drift`` row is a ``blocker``; a bound ``intervention_request`` row is a ``decision`` / ``blocker`` when it
validates (`validate_request`), else ``unavailable``; no bound row is a ``legacy`` ``message`` (nothing is inferred
from the reason text). Gate items are ``projected`` from the facts the inbox already holds. Responses are drafts:
nothing here (or in any client) sends, comments on, unblocks or edits a Card. Every ``decision`` and ``message`` of
a card serves one ``generic`` draft naming the card, after any option draft; a ``blocker`` (no one waits for an
answer) and a gate serve none. Each item's `request_key` tells clients whether two reads describe one request
without comparing served wording.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Optional, TypeGuard

from ..foundation.vocabulary import contains_holdout_reference
from . import taxonomy
from .served import RUNS_MARKER, ServedLines, path_bytes, path_markers, serve_path, served_lines, served_text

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
    "specialist_rejection": "The Repository owner, by countersigning the failing specialist reviews.",
    "approve_harness": "The Repository owner. Workers cannot approve a harness.",
}
ROLE_DRIFT_TEXT: dict[bool, tuple[str, str]] = {  # copies reported -> (headline, why), both about the past report
    False: ("A guard stopped this card after it reported modified tracked files in its checkout",
            "A Define card may not edit the Repository. When the guard ran, it reported modified tracked files and "
            "refused the card's tool calls."),
    True: ("A guard stopped this card after it reported a copy of a registered Repository without .git",
           "A Define card may not edit the Repository, and git status cannot see edits in a copy. When the guard ran, "
           "it reported the copy and refused the card's tool calls."),
}
ROLE_DRIFT_CHECK_WHY: dict[str, str] = {  # condition.check -> how the why ends
    "not_checked": " That report has not been re-checked: the checkout may have changed since.",
    "present": " A re-check found modified tracked files in the checkout now.",
    "cleared": " A re-check found no modified tracked files: this report is out of date.",
    "unavailable": " A re-check could not read the checkout, so the report is not confirmed.",
}
RESUME_DRAFT = "The reported condition was checked again and is cleared. Please resume this card."
COPY_UNCHECKED_WHY = " That report has not been re-checked: the copy may have changed since."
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


REQUEST_KEY_HEX = 20


def request_key(*parts: Any) -> Optional[str]:
    """The opaque ``request_key`` of one request: a SHA-256 prefix of what identifies it (never an id itself), so two
    reads of one request share it and any other request differs. ``None`` when a part is unknown (``None``): such a
    request has no stable identity."""
    if any(p is None for p in parts):
        return None
    digest = hashlib.sha256(json.dumps(["request", *parts], default=str).encode("utf-8")).hexdigest()
    return f"k{digest[:REQUEST_KEY_HEX]}"


def _base(type_: str, provenance: str, **kw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"type": type_, "provenance": provenance, "unavailable_reason": None, "headline": None,
                           "why": None, "who_can_act": OWNER, "options": [], "recommendation": None,
                           "condition": None, "parked": None, "replies_since": 0, "message_clipped": False,
                           "responses": [], "request_key": None}
    out.update(kw)
    return out


def _draft_head(card_id: str, title: Optional[str]) -> str:
    return f"Re: Factonio card {card_id}" + (f" ({title})" if title else "")


GENERIC_IDS = ("reply", "_reply")  # the second is no option slug (`OPTION_ID_RE`): used when an option is `reply`


def message_responses(card_id: Optional[str], title: Optional[str], taken: Sequence[str] = ()
                      ) -> list[dict[str, Any]]:
    """The one ``generic`` draft naming the card (none without a card id: a draft always names the card); its id
    is the first of `GENERIC_IDS` no other draft of the item (``taken``) uses."""
    if card_id is None:
        return []
    return [{"id": next(i for i in GENERIC_IDS if i not in taken), "label": "Draft a reply", "effect": EFFECT,
             "draft": f"{_draft_head(card_id, title)}\n\nMy reply: ", "generic": True}]


def with_generic(card_id: Optional[str], title: Optional[str], drafts: Sequence[Mapping[str, Any]]
                 ) -> list[dict[str, Any]]:
    """``drafts`` (none ``generic``), then the item's one generic draft (`message_responses`)."""
    return [*({**d, "generic": False} for d in drafts), *message_responses(card_id, title, [d["id"] for d in drafts])]


def resume_responses(card_id: Optional[str], title: Optional[str]) -> list[dict[str, Any]]:
    """The one draft of a ``blocker`` whose re-check reads ``cleared``: a resume request naming the card."""
    if card_id is None:
        return []
    return [{"id": "resume", "label": "Draft resume request", "effect": EFFECT,
             "draft": f"{_draft_head(card_id, title)}\n{RESUME_DRAFT}", "generic": False}]


def decision_responses(card_id: Optional[str], title: Optional[str], options: Sequence[Mapping[str, Any]]
                       ) -> list[dict[str, Any]]:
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
                 responses=with_generic(card_id, title, decision_responses(card_id, title, shown)))


def _served_paths(raws: Sequence[Optional[bytes]], roots: Sequence[str]) -> tuple[list[str], int]:
    """``(served names, withheld count)`` of raw file names (``None``: unreadable), in order, each through
    `serve_path` alone: whole and lossless, or withheld and counted."""
    served = [s for s in (serve_path(r, roots) for r in raws) if s is not None]
    return served, len(raws) - len(served)


def _reported_bytes(name: str) -> Optional[bytes]:
    """The raw name of a guard-reported file (stored as git status decoded it), else ``None``."""
    try:
        return name.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return None


def _unstored(total: Any, stored: int) -> int:
    return total - stored if _int(total) and total > stored else 0


def _reported(checkout: Mapping[str, Any]) -> tuple[list[str], int]:
    """``(stored names, names not stored)`` of one reported checkout: ``count`` (uncapped) less the string names the
    row stores. A missing or malformed ``files`` / ``count`` (not an int at least the stored list) fails closed: at
    least one name counts as not stored (a valid ``count`` still bounds it from below), so the list never reads as
    complete."""
    files, count = checkout.get("files"), checkout.get("count")
    stored = files if isinstance(files, list) else []
    names = [f for f in stored if isinstance(f, str)]
    if isinstance(files, list) and _int(count) and count >= len(stored):
        return names, count - len(names)
    return names, max(len(stored) - len(names) + 1, count - len(names) if _int(count) else 0)


def _condition(row: Mapping[str, Any], roots: Sequence[str], rows: Sequence[Mapping[str, Any]] = ()
               ) -> dict[str, Any]:
    """The ``role_drift`` condition: reported time, the registered slug every reported checkout resolves to (the
    loader replaces each checkout ``path`` by its registered ``repo`` or ``None``; never a host path) and the
    reported file names (`_served_paths`); ``facts_withheld`` counts the names not served (withheld, or beyond what the row
    stores: `_reported`). The newest re-check of the row (`latest_recheck` over ``rows``) sets ``check`` and ``checked_ms``:
    ``present`` serves the files modified at that check, ``cleared`` none, ``unavailable`` keeps the reported
    names."""
    evidence = row["evidence"]
    checkouts = [c for c in evidence.get("checkouts") or () if isinstance(c, Mapping)]
    slugs = {c.get("repo") for c in checkouts}
    repo = slugs.pop() if len(slugs) == 1 and not evidence.get("copies") else None
    reported = [_reported(c) for c in checkouts]
    facts, withheld = _served_paths([_reported_bytes(f) for names, _ in reported for f in names], roots)
    out = {"code": ROLE_DRIFT_DECISION, "reported_ms": row.get("ts_ms"), "check": "not_checked",
           "checked_ms": None, "repo": served_text(repo, 100, roots), "facts": facts,
           "facts_withheld": withheld + sum(missing for _, missing in reported)}
    latest = None if evidence.get("copies") else latest_recheck(rows, str(row.get("id")))
    if latest is None:
        return out
    if latest["check"] != "unavailable":
        facts, withheld = _served_paths([path_bytes(f) for f in latest["files"]], roots)
        out.update(facts=facts, facts_withheld=withheld + _unstored(latest["total"], len(latest["files"])))
    return {**out, "check": latest["check"], "checked_ms": latest["ts_ms"]}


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
    item's served context. Its ``request_key`` is `block_key`."""
    block = block or {}
    event = block.get("event") if isinstance(block.get("event"), Mapping) else None
    row = bind(event, block.get("rows") or ())
    if row is None:
        out = _base("message", "legacy", responses=message_responses(card_id, title))
    elif row["decision"] == ROLE_DRIFT_DECISION:
        copies = bool(row["evidence"].get("copies"))
        headline, why = ROLE_DRIFT_TEXT[copies]
        condition = _condition(row, roots, block.get("rows") or ())
        out = _base("blocker", "structured", headline=headline, who_can_act=ROLE_DRIFT_WHO, condition=condition,
                    why=why + (COPY_UNCHECKED_WHY if copies else ROLE_DRIFT_CHECK_WHY[condition["check"]]),
                    responses=resume_responses(card_id, title) if condition["check"] == "cleared" else [])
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
    return {**out, "request_key": block_key(card_id, event, row),
            "parked": _parked(status, payload if isinstance(payload, Mapping) else {}),
            "replies_since": replies if _int(replies) and replies >= 0 else 0,
            "message_clipped": _clipped(reason, context, roots)}


def block_key(card_id: Optional[str], event: Optional[Mapping[str, Any]], row: Optional[Mapping[str, Any]]
              ) -> Optional[str]:
    """The `request_key` of a card's current block: its card, block event, run (none: a run-less block) and bound
    Trail row (none: a ``legacy`` message). ``None`` only without a card id or a block event carrying an integer id:
    every block has its own key, so two blocks of one card never share one."""
    event_id, run_id = (event or {}).get("id"), (event or {}).get("run_id")
    if not (isinstance(card_id, str) and card_id and _int(event_id)):
        return None
    return request_key("reply_blocked", card_id, event_id, run_id if _int(run_id) else "",
                       "" if row is None else str(row.get("id")))


# --- detail (pure): `GET /v2/inbox/{item_id}` -----------------------------------------------------------------

BLOCK_KINDS: tuple[str, ...] = ("blocked", "block_loop_detected")
CLOSE_HOW: dict[str, str] = {"unblocked": "unblocked", "specified": "specified", "promoted_manual": "promoted",
                             "completed": "completed", "archived": "archived"}  # event kind -> how a block closed
DETAIL_EVENT_KINDS: tuple[str, ...] = (*BLOCK_KINDS, *CLOSE_HOW)
MESSAGE_MAX_BYTES = 64 * 1024
COMMENT_MAX_BYTES = 8 * 1024
COMMENTS_MAX = 50
PRIOR_MAX = 20
DECISIONS_MAX = 20
_DETAIL_SKIP = frozenset({*BOUND_DECISIONS, RECHECK_DECISION})  # the request rows themselves are not decisions


def _markers(roots: Sequence[str]) -> tuple[str, ...]:
    """Withholding markers: host roots and the runs directory."""
    return path_markers([*roots, RUNS_MARKER])


def _lines(value: Any, markers: Sequence[str], max_bytes: int = MESSAGE_MAX_BYTES, complete: bool = True
           ) -> Optional[ServedLines]:
    """`served_lines` of a non-blank string (host paths, host roots, controls and holdout withheld line by line;
    ``complete=False``: a bounded read cut it, so its last line is withheld too)."""
    if not isinstance(value, str) or not value.strip():
        return None
    return served_lines(value, markers, max_bytes=max_bytes, host_paths=True, complete=complete)


def message_lines(value: Any, roots: Sequence[str]) -> Optional[ServedLines]:
    """A worker message as served everywhere (the list ``context`` previews its `safe_lines`; the detail serves it
    whole): `_lines` with the host ``roots`` and the runs directory as markers."""
    return _lines(value, _markers(roots))


def _line(value: Any, markers: Sequence[str], limit: int) -> Optional[str]:
    """One served line of free text that no `_lines` policy line withholds, else ``None``."""
    served = _lines(value, markers)
    return served_text(served.text, limit) if served is not None and not served.withheld_lines else None


def _blocks(events: Sequence[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], Optional[Mapping[str, Any]]]]:
    """``(block event, closing event or None)`` of every block of a card, oldest first: a block is closed by the first
    `CLOSE_HOW` event after it and before the next block."""
    ordered = sorted(events, key=lambda e: e["id"])
    starts = [i for i, e in enumerate(ordered) if e["kind"] in BLOCK_KINDS]
    out = []
    for n, i in enumerate(starts):
        stop = starts[n + 1] if n + 1 < len(starts) else len(ordered)
        out.append((ordered[i], next((e for e in ordered[i + 1:stop] if e["kind"] in CLOSE_HOW), None)))
    return out


def _ms(event: Optional[Mapping[str, Any]]) -> Optional[int]:
    value = (event or {}).get("created_ms")
    return value if _int(value) else None


def _author(row: Mapping[str, Any]) -> Optional[str]:
    raw = row.get("author")
    return raw.strip() if isinstance(raw, str) else None


def _by_worker(row: Mapping[str, Any], assignee: Optional[str]) -> bool:
    author = _author(row)
    return author is not None and author == assignee


def _comment(row: Mapping[str, Any], assignee: Optional[str], markers: Sequence[str]) -> dict[str, Any]:
    """``truncated`` when the read cut the stored body (``cut``: its last line is withheld, never seen whole) or
    serving cut it to `COMMENT_MAX_BYTES`."""
    served = _lines(row.get("body"), markers, COMMENT_MAX_BYTES, complete=row.get("cut") is not True)
    author = _author(row)
    return {"author": served_text(author, 80), "created_ms": row.get("created_ms"),
            "text": served.text if served else "",
            "truncated": row.get("cut") is True or bool(served and served.truncated),
            "by_worker": _by_worker(row, assignee)}


def _between(rows: Sequence[Mapping[str, Any]], key: str, lo: Optional[int], hi: Optional[int],
             hi_inclusive: bool = False) -> list[Mapping[str, Any]]:
    """Rows whose integer ``key`` is in ``[lo, hi)`` (``[lo, hi]`` with ``hi_inclusive``; an open end when ``None``).
    shortcut: Kanban comments and events carry second-resolution times, so a comment written in the very second a
    block closed is counted on both sides of it; order by event id if comments ever gain one."""
    def keep(value: Any) -> bool:
        return _int(value) and (lo is None or value >= lo) and \
            (hi is None or value < hi or (hi_inclusive and value == hi))
    return [r for r in rows if keep(r.get(key))]


class CursorError(ValueError):
    """A ``decisions_before`` / ``prior_before`` value that is not a cursor this detail served (its message names the
    parameter and never echoes the value)."""


_CURSOR_ID_MAX = 64
_CURSOR_TEXT_MAX = 256
_CURSOR_TEXT_RE = re.compile(r"[A-Za-z0-9_-]+")
DecisionsCursor = tuple[int, int, str]  # (block event id, ts_ms, decision id) of the last decision of a page


def _encode_cursor(body: Mapping[str, Any]) -> str:
    """Base64url (unpadded) compact, key-sorted JSON."""
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(text: Any, keys: Sequence[str], error: CursorError) -> dict[str, Any]:
    """The object of a canonical `_encode_cursor` value with exactly ``keys``; anything else (tampered, re-padded,
    other shape) raises ``error``."""
    if not isinstance(text, str) or not 0 < len(text) <= _CURSOR_TEXT_MAX or not _CURSOR_TEXT_RE.fullmatch(text):
        raise error
    try:
        body = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise error from None
    if not isinstance(body, dict) or sorted(body) != sorted(keys) or _encode_cursor(body) != text:
        raise error
    return body


def encode_decisions_cursor(block_id: int, ts_ms: int, decision_id: str) -> str:
    """The cursor of the last decision of a served page of one earlier block."""
    return _encode_cursor({"b": block_id, "id": decision_id, "t": ts_ms})


def decode_decisions_cursor(text: Any) -> DecisionsCursor:
    """``(block id, ts_ms, decision id)`` of a canonical `encode_decisions_cursor` value; anything else (tampered,
    re-padded, other shape or types) raises `CursorError`."""
    error = CursorError("decisions_before must be a decisions_next value returned by this detail")
    body = _decode_cursor(text, ("b", "id", "t"), error)
    if not _int(body["b"]) or not _int(body["t"]) or not isinstance(body["id"], str) \
            or not 0 < len(body["id"]) <= _CURSOR_ID_MAX:
        raise error
    return body["b"], body["t"], body["id"]


def encode_prior_cursor(block_id: int) -> str:
    """The cursor of the last (oldest) earlier block of a served ``prior`` page: its block event id."""
    return _encode_cursor({"p": block_id})


def decode_prior_cursor(text: Any) -> int:
    """The block event id of a canonical `encode_prior_cursor` value; anything else raises `CursorError`."""
    error = CursorError("prior_before must be a prior_next value returned by this detail")
    body = _decode_cursor(text, ("p",), error)
    if not _int(body["p"]):
        raise error
    return body["p"]


def _on_boundary(newest_first: Sequence[Any], anchor: Any, size: int) -> bool:
    """Whether ``anchor`` is the last entry of a full page of ``newest_first`` (its ``size``-th, ``2 * size``-th, ...
    entry) with older entries remaining: the only positions a served ``*_next`` cursor names while the history is
    unchanged. A newer entry shifts every boundary, so a stranded cursor fails and the client restarts."""
    at = [n for n, key in enumerate(newest_first, 1) if key == anchor]
    return len(at) == 1 and at[0] % size == 0 and at[0] < len(newest_first)


def _decisions(rows: Sequence[Mapping[str, Any]], lo: Optional[int], hi: Optional[int], block_id: Any,
               before: Optional[DecisionsCursor], markers: Sequence[str]) -> dict[str, Any]:
    """One page of the block's decisions in ``[lo, hi)``, newest first by ``(ts_ms, id)`` (the id breaks ties), at
    most `DECISIONS_MAX` strictly older than ``before`` (when it names this block), with ``decisions_total`` and the
    ``decisions_next`` cursor of the next older page (``None`` on the last page). A ``before`` naming this block
    must sit on a page boundary of its current history (`_on_boundary`), else `CursorError`: following
    ``decisions_next`` then never repeats or skips one."""
    later = sorted((r for r in _between(rows, "ts_ms", lo, hi) if r.get("decision") not in _DETAIL_SKIP),
                   key=lambda r: (r["ts_ms"], str(r["id"])), reverse=True)
    at = before[1:] if before is not None and before[0] == block_id else None
    if at is not None and not _on_boundary([(r["ts_ms"], str(r["id"])) for r in later], at, DECISIONS_MAX):
        raise CursorError("decisions_before names no decision this block served")
    older = [r for r in later if at is None or (r["ts_ms"], str(r["id"])) < at]
    page = older[:DECISIONS_MAX]
    last = page[-1] if len(older) > DECISIONS_MAX else None
    return {"decisions": [{"id": str(r["id"]),
                           "label": taxonomy.classify(str(r.get("decision") or ""), r.get("actor")).label,
                           "why": _line(r.get("why"), markers, 600), "result": served_text(r.get("result"), 80),
                           "ts_ms": r["ts_ms"]} for r in page],
            "decisions_total": len(later),
            "decisions_next": encode_decisions_cursor(block_id, last["ts_ms"], str(last["id"]))
            if last is not None and _int(block_id) else None}


def _asked(event: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], roots: Sequence[str]
           ) -> tuple[str, Optional[str]]:
    """``(type, headline)`` an earlier block asked: its bound request's, else a ``message`` without a headline."""
    row = bind(event, rows)
    if row is None:
        return "message", None
    if row["decision"] == ROLE_DRIFT_DECISION:
        return "blocker", ROLE_DRIFT_TEXT[bool(row["evidence"].get("copies"))][0]
    request, _ = validate_request(row["evidence"])
    headline = _served_all([request["headline"]], roots) if request is not None else None
    return (request["kind"], headline[0]) if request is not None and headline else ("message", None)


def _prior(blocks: Sequence[tuple[Mapping[str, Any], Optional[Mapping[str, Any]]]], facts: Mapping[str, Any],
           roots: Sequence[str], markers: Sequence[str], until: Optional[int],
           before: Optional[DecisionsCursor] = None) -> list[dict[str, Any]]:
    """The earlier ``blocks``, newest first: each one's interval ends where the next block starts, the newest one's
    where the current one starts (``until``); each serves one `_decisions` page (``before`` pages one block).
    shortcut: Kanban events carry second-resolution times and Trail rows milliseconds, so a decision in the very second
    the current block started stays on the newest earlier block; bound by event id if the Trail ever gains one."""
    assignee, comments, rows = facts.get("assignee"), facts.get("comments") or (), facts.get("rows") or ()
    out = []
    for n, (event, closed) in enumerate(blocks):
        last = n + 1 == len(blocks)
        start, end = _ms(event), until if last else _ms(blocks[n + 1][0])
        decided = end + 1000 if last and end is not None else end
        replies = _between(comments, "created_ms", start, _ms(closed) if closed else end, closed is not None)
        type_, headline = _asked(event, rows, roots)
        message = _lines(event.get("payload", {}).get("reason"), markers)
        shown = [r for r in replies if not _by_worker(r, assignee)]
        out.append({"asked_ms": start, "type": type_, "headline": headline, "message": message.text if message else None,
                    "closed": {"at_ms": _ms(closed), "how": CLOSE_HOW[closed["kind"]]} if closed else None,
                    "replies": [_comment(r, assignee, markers) for r in shown[:COMMENTS_MAX]],
                    "replies_total": len(shown),
                    **_decisions(rows, start, decided, event.get("id"), before, markers)})
    return out[::-1]


def _support(row: Optional[Mapping[str, Any]], brief: Mapping[str, Any]) -> tuple[list[Any], list[Any]]:
    """``(attempts, evidence)`` of the bound request of a ``structured`` brief: the brief is ``structured`` only when
    every one of these strings is served whole (`_structured`), so they are served as validated."""
    request = validate_request(row["evidence"])[0] if row is not None and row["decision"] == REQUEST_DECISION \
        and brief.get("provenance") == "structured" else None
    return (request["attempts"], request["evidence"]) if request is not None else ([], [])


def _runs(runs: Sequence[Mapping[str, Any]], markers: Sequence[str]) -> list[dict[str, Any]]:
    """Every run of a card (``runs`` oldest first), oldest first, each with its 1-based index (the whole history:
    the spec bounds no run list, and a card's runs grow only with its retries)."""
    return [{"index": n, **{k: r.get(k) for k in ("outcome", "started_ms", "ended_ms")},
             "summary": _line(r.get("summary"), markers, 600)} for n, r in enumerate(runs, 1)]


def _prior_page(earlier: Sequence[tuple[Mapping[str, Any], Optional[Mapping[str, Any]]]], after: Optional[int]
                ) -> tuple[list[int], Optional[str]]:
    """``(the block event ids of one served prior page, prior_next)``: at most `PRIOR_MAX` ``earlier`` blocks newest
    first by event id, strictly older than the ``after`` block (a `decode_prior_cursor` id on a page boundary of the
    current history, `_on_boundary`, else `CursorError`), so following ``prior_next`` reaches every earlier block
    once."""
    ids = sorted((e["id"] for e, _ in earlier if _int(e.get("id"))), reverse=True)
    if after is not None and not _on_boundary(ids, after, PRIOR_MAX):
        raise CursorError("prior_before names no earlier block this item served")
    older = [i for i in ids if after is None or i < after]
    return older[:PRIOR_MAX], encode_prior_cursor(older[PRIOR_MAX - 1]) if len(older) > PRIOR_MAX else None


def detail(item: Mapping[str, Any], facts: Optional[Mapping[str, Any]], roots: Sequence[str] = (),
           decisions_before: Optional[str] = None, prior_before: Optional[str] = None) -> dict[str, Any]:
    """The `GET /v2/inbox/{item_id}` body of one served inbox ``item`` and its card's ``facts`` (the loader's
    ``{assignee, reason, events, comments, runs, rows}`` from one read snapshot per store, else ``None``). The worker
    message is attributed to the profile of the run that raised the block.

    A ``reply_blocked`` item's current block is its card's newest block event: the full worker message (multi-line,
    at most `MESSAGE_MAX_BYTES`, ``truncated`` and ``withheld_lines`` explicit), the bound request's attempts and
    evidence, the comments created since the previous block closed (the oldest `COMMENTS_MAX`, oldest first, with
    ``comments_total``) and every earlier block (`PRIOR_MAX` newest first, with ``prior_total``), each with its oldest
    `COMMENTS_MAX` replies (``replies_total``), its newest `DECISIONS_MAX` decisions, ``decisions_total`` and a
    ``decisions_next`` cursor. ``prior_before`` (a served ``prior_next``) serves the next older page of earlier blocks
    (`_prior_page`); ``decisions_before`` (a served ``decisions_next``) pages one block of the served page to its older
    decisions; any other value raises `CursorError`. Every item serves its card's runs (all of them, oldest first, each
    with its 1-based index) and ``meta``."""
    before = decode_decisions_cursor(decisions_before) if decisions_before is not None else None
    after = decode_prior_cursor(prior_before) if prior_before is not None else None
    facts = facts or {}
    markers, assignee = _markers(roots), facts.get("assignee")
    blocks = _blocks(facts.get("events") or ()) if item.get("kind") == "reply_blocked" else []
    current = blocks[-1][0] if blocks else None
    earlier = blocks[:-1]
    page, prior_next = _prior_page(earlier, after)
    if before is not None and before[0] not in page:
        raise CursorError("decisions_before names no served earlier block of this item")
    row = bind(current, facts.get("rows") or ())
    attempts, evidence = _support(row, item.get("intervention") or {})
    run_id = (current or {}).get("run_id")
    message = None
    if item.get("kind") == "reply_blocked":
        reason = (current or {}).get("payload", {}).get("reason")
        served = message_lines(reason if isinstance(reason, str) and reason.strip() else facts.get("reason"), roots)
        author = next((r.get("profile") for r in facts.get("runs") or () if _int(run_id) and r.get("id") == run_id),
                      None)
        message = None if served is None else {
            "text": served.text, "truncated": served.truncated, "withheld_lines": served.withheld_lines,
            "author": served_text(author, 80, roots), "created_ms": _ms(current)}
    since = (earlier[-1][1] or earlier[-1][0]) if earlier else None
    comments = _between(facts.get("comments") or (), "created_ms", _ms(since), None) if current else []
    body = {"item": dict(item), "message": message, "attempts": attempts, "evidence": evidence,
            "runs": _runs(facts.get("runs") or (), markers),
            "comments": [_comment(c, assignee, markers) for c in comments[:COMMENTS_MAX]],
            "comments_total": len(comments),
            "prior": [p for e, p in zip(earlier[::-1], _prior(earlier, facts, roots, markers, _ms(current), before),
                                        strict=True) if e[0].get("id") in page],
            "prior_total": len(earlier), "prior_next": prior_next,
            "meta": {"card_id": item.get("card_id"), "run_id": run_id if _int(run_id) else None,
                     "request_id": str(row["id"]) if row is not None else None,
                     **{k: item.get(k) for k in ("workstream", "unit_key", "repo")}}}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
    return {**body, "request_key": (item.get("intervention") or {}).get("request_key"), "version": f"d{digest}"}


# --- re-check (pure): `POST /v2/inbox/{item_id}/recheck` --------------------------------------------------------

CHECK_STATES: tuple[str, ...] = ("present", "cleared", "unavailable")  # what a `blocker_recheck` row records
RECHECK_SCHEMA = 1
RECHECK_THROTTLE_MS = 10_000
RECHECK_MAX_FILES = 50  # file names stored per row; ``total`` counts them all
LOADED_DECISIONS: tuple[str, ...] = (*BOUND_DECISIONS, RECHECK_DECISION)  # the Trail rows the loaders read


def recheckable(brief: Mapping[str, Any]) -> bool:
    """Whether an item's ``intervention`` serves an enabled ``recheck_blocker`` action: a ``role_drift`` blocker
    whose every reported checkout resolves to one registered Repository (``condition.repo``; never a copy)."""
    condition = brief.get("condition")
    return brief.get("type") == "blocker" and isinstance(condition, Mapping) \
        and condition.get("code") == ROLE_DRIFT_DECISION and condition.get("repo") is not None


def recheck_target(event: Optional[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]]
                   ) -> Optional[tuple[str, list[str]]]:
    """``(role_drift row id, reported checkout paths)`` of the row bound to the current block ``event`` (``rows``:
    raw evidence) when it can be re-checked: no copy and at least one checkout, each with a non-blank string path;
    else ``None``. The shell still resolves each path against the registered roots before anything is read."""
    row = bind(event, rows)
    evidence = row["evidence"] if row is not None and row["decision"] == ROLE_DRIFT_DECISION else None
    checkouts = evidence.get("checkouts") if isinstance(evidence, Mapping) and not evidence.get("copies") else None
    if row is None or not isinstance(checkouts, list) or not checkouts:
        return None
    paths = [c.get("path") if isinstance(c, Mapping) else None for c in checkouts]
    clean = [p for p in paths if isinstance(p, str) and p.strip()]
    return (str(row["id"]), clean) if len(clean) == len(paths) else None


def recheck_verdict(results: Sequence[Optional[Sequence[bytes]]]) -> tuple[str, list[bytes]]:
    """``(check, files)`` of one re-check from each reported checkout's modified tracked files now (raw names;
    ``None``: it could not be read): ``unavailable`` with no files when there is no result or any is ``None``; else
    ``present`` with every raw name once, in first-seen order, or ``cleared``."""
    if not results or any(r is None for r in results):
        return "unavailable", []
    files = list(dict.fromkeys(f for r in results if r is not None for f in r))
    return ("present" if files else "cleared"), files


def recheck_evidence(request_id: str, check: str, files: Sequence[bytes]) -> dict[str, Any]:
    """The ``blocker_recheck`` row evidence, bound to the ``role_drift`` row ``request_id``: at most
    `RECHECK_MAX_FILES` of the raw ``files`` as `serve_path` stores them (a withheld one is not stored) and the
    ``total`` of every raw name."""
    if check not in CHECK_STATES:
        raise ValueError(f"check must be one of {', '.join(CHECK_STATES)}")
    return {"schema": RECHECK_SCHEMA, "request_id": request_id, "check": check,
            "files": _served_paths(files, ())[0][:RECHECK_MAX_FILES], "total": len(files)}


def _recheck(row: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """``{id, check, files, total, ts_ms}`` of a well-formed ``blocker_recheck`` row, else ``None``."""
    evidence, ts_ms = row.get("evidence"), row.get("ts_ms")
    if row.get("decision") != RECHECK_DECISION or not isinstance(evidence, Mapping) or not _int(ts_ms) \
            or evidence.get("schema") != RECHECK_SCHEMA or evidence.get("check") not in CHECK_STATES:
        return None
    files, total = evidence.get("files"), evidence.get("total")
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        return None
    return {"id": row.get("id"), "check": evidence["check"], "files": files, "ts_ms": ts_ms,
            "total": total if _int(total) and total >= len(files) else len(files)}


def latest_recheck(rows: Sequence[Mapping[str, Any]], request_id: str) -> Optional[dict[str, Any]]:
    """The newest (by ``ts_ms``, then row order) well-formed, unsuperseded ``blocker_recheck`` of the ``role_drift``
    row ``request_id`` in ``rows`` (oldest first), as `_recheck` reads it; ``None`` when there is none."""
    found = [(r["ts_ms"], n, r) for n, row in enumerate(rows) if row.get("superseded") is not True
             and isinstance(row.get("evidence"), Mapping) and row["evidence"].get("request_id") == request_id
             and (r := _recheck(row)) is not None]
    return max(found, key=lambda t: (t[0], t[1]))[2] if found else None


def recheck_throttled(latest: Optional[Mapping[str, Any]], now_ms: int) -> bool:
    """Whether a re-check at ``now_ms`` returns the stored ``latest`` instead: it is less than
    `RECHECK_THROTTLE_MS` old (or stamped in the future)."""
    return latest is not None and now_ms - latest["ts_ms"] < RECHECK_THROTTLE_MS


def recheck_result(latest: Mapping[str, Any], throttled: bool) -> dict[str, Any]:
    """The `POST /v2/inbox/{item_id}/recheck` body of a stored re-check."""
    return {"ok": True, "check": latest["check"], "checked_ms": latest["ts_ms"], "throttled": throttled}


def gate_brief(kind: str, title: str, repo: Optional[str], key: Optional[str] = None) -> dict[str, Any]:
    """The ``projected`` intervention of a gate item: its title as headline, who can act from the kind (and the
    Repository whose policy is ``ask``) and its ``request_key`` ``key``; its ``actions[]`` are the item's own."""
    who = GATE_WHO.get(kind, OWNER).format(repo=repo or "this Repository")
    return _base("gate", "projected", headline=title, who_can_act=who, request_key=key)


def sentence(intervention: Mapping[str, Any]) -> str:
    """The ``reply_blocked`` item sentence of an intervention type (an unknown type reads as a message)."""
    return SENTENCES.get(intervention["type"], SENTENCES["message"])
