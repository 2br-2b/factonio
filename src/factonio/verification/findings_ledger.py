"""Findings ledger of one Unit (Pure Core, zero I/O): every recorded finding of every round and lane, with its status.

The shells pass the Workstream's Kanban cards (chronological, as `query_workstream_cards` returns them), their runs and
the Workstream's Mechanical Verification receipts (oldest first); nothing here reads a store or asks the orchestrator.

- **Identity** is recorded, never matched on text: ``<source>#<n>``, the Verify Card id (or Mechanical receipt id) and
  the 1-based index in that Verdict's ``findings`` (receipt: ``public_errors``).
- **Lanes:** ``code``, ``behavior``, ``mechanical`` and ``specialist:<reviewer_id>`` (required reviewers only).
- **Unit:** the card's ``- Unit:`` stamp; unstamped cards and receipts form the Workstream's implicit Unit (``None``).
- **Order** is Kanban Card creation order (`board_order`: ``created_at``, then the board rowid): a finding's status is decided only by a same-lane Verdict on a Card created
  after the finding's Card (re-verifying the same Build counts), never by a sibling of its own panel. Fail closed: a
  Card linked to a Build older than the one the finding's Card verified (its **round**, `unit_rounds`) may set the
  finding ``open`` but never ``fixed``.
- **Head** is the one the Verify Card was created to verify (its target stamp); Verdict metadata only fills a gap.
- **Status** is exactly ``fixed`` or ``open`` (`_verify_status`, `_mechanical_status`); a required
  specialist's finding follows the same Card-order rule per reviewer, ``fixed`` only by that reviewer's ``pass``.
- **Barrier:** a Behavior Check entry carries only ``rule``, ``input``, ``observed`` and ``expected``; any of them that
  mentions a holdout, or contains the basename of a restricted scenario file (the shell's listing of the Workstream's
  hidden scenarios, plus every file a holdout path in the finding names), is withheld; with no listing (``None``)
  every one is. Over-long text is cut with a visible marker naming the finding id.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Collection, Iterator, Mapping, Optional, Sequence

# Foundation names come through the `panel` facade, which already imports them (one edge, a stable module).
from .panel import (
    FULL_SHA_RE, INACTIVE_CARD_STATUSES, SPECIALIST_PHASE, classify_phase_from_card, contains_holdout_reference,
    explicit_verify_verdict, local_target_from_body, parse_json_dict, parse_panel_tag, parse_unit_slug,
)
from .panel_parts.stamps import card_header_block, parse_specialist_stamp
from .rounds import board_order, unit_rounds

LEDGER_HEADING = "## Findings Ledger"
FINDING_KINDS = ("code", "scenario", "verification")
FINDING_STATUSES = ("fixed", "open")
BEHAVIOR_SYMPTOMS = ("input", "observed", "expected")
RULE_NOT_STATED = "(not stated)"
WITHHELD_BARRIER = "[withheld: barrier]"
WITHHELD_UNSTRUCTURED = "[withheld: unstructured Behavior Check finding]"
MAX_TEXT_CHARS = 800
GROUP_OPEN_CODE = "Open: fix in this Change"
GROUP_OPEN_NON_CODE = "Open: routed to a scenario or verification fix (change no code for these)"
GROUP_FIXED = "Fixed in earlier rounds (keep fixed)"
NO_UNREQUESTED_SURFACE = ("This Retry adds no public parameter, route, tool or CLI flag that the Specification does "
                          "not ask for.")
_LANE_OF_PHASE = {"verify-code": "code", "verify-behavior": "behavior"}
_COMPLETED_STATUSES = ("done", "archived")
_EXPECTED_HEAD_LABEL = "- Expected HEAD SHA:"
_PATH_TOKEN_RE = re.compile(r"[^\s'\"`()<>\[\]{},;]+")


# --- Cards of one Unit -------------------------------------------------------------------------------------------


def card_lane(card: Mapping[str, Any]) -> Optional[str]:
    """The ledger lane of a Verify Card: ``code``, ``behavior``, ``specialist:<id>`` (required only), else ``None``."""
    phase = classify_phase_from_card(card)
    if phase in _LANE_OF_PHASE:
        return _LANE_OF_PHASE[phase]
    stamp = parse_specialist_stamp(card.get("body")) if phase == SPECIALIST_PHASE else None
    if stamp is not None and stamp["role"] == "required":
        return f"specialist:{stamp['reviewer_id']}"
    return None


def unit_cards(tasks: Any, unit: Optional[str]) -> list[dict[str, Any]]:
    """The Build and ledger-lane Verify Cards stamped ``unit`` (``None``: unstamped), input order, with ``phase``."""
    out: list[dict[str, Any]] = []
    for task in tasks if isinstance(tasks, (list, tuple)) else []:
        if not isinstance(task, Mapping) or task.get("id") is None or parse_unit_slug(task.get("body")) != unit:
            continue
        projected = {**task, "phase": classify_phase_from_card(task)}
        if projected["phase"] == "build" or card_lane(projected) is not None:
            out.append(projected)
    return out


def has_build_card(tasks: Any, unit: Optional[str]) -> bool:
    """Does ``unit`` already have a Build Card (archived or not), whatever Retry budget its runs spent?"""
    return any(c["phase"] == "build" for c in unit_cards(tasks, unit))


def unfinished_verify_cards(tasks: Any, unit: Optional[str]) -> list[str]:
    """Ids of the Unit's ledger-lane Verify Cards that are not ``done``, ``archived`` or ``cancelled``."""
    return [str(c["id"]) for c in unit_cards(tasks, unit)
            if c["phase"] != "build" and str(c.get("status") or "").strip().lower() not in INACTIVE_CARD_STATUSES]


def _round_numbers(cards: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    return {str(card.get("id")): number for number, rnd in enumerate(unit_rounds(cards), start=1) for card in rnd}


def _verdict_run(runs: Any) -> tuple[Optional[str], dict[str, Any]]:
    """``(verdict, metadata)`` of the newest run with an explicit ``metadata.verdict``; only when no run has one, of
    the newest run whose outcome alone carries a verdict (so an outcome-only run never replaces a recorded Verdict);
    else ``(None, {})``."""
    newest_first = [dict(r) for r in reversed(runs if isinstance(runs, (list, tuple)) else []) if isinstance(r, Mapping)]
    for strip_outcome in (True, False):
        for run in newest_first:
            verdict = explicit_verify_verdict([{**run, "outcome": None} if strip_outcome else run])
            if verdict:
                return verdict, parse_json_dict(run.get("metadata"))
    return None, {}


def _full_sha(value: Any) -> Optional[str]:
    return value.lower() if isinstance(value, str) and FULL_SHA_RE.fullmatch(value.lower()) else None


def card_target_head(body: Any) -> Optional[str]:
    """The full head SHA a Verify Card was created to verify: its header's ``- Local branch target:`` head, else its
    one ``- Expected HEAD SHA:`` stamp; missing, malformed or conflicting stamps -> ``None``."""
    local = local_target_from_body(body)
    if local is not None:
        return _full_sha(local["head_sha"])
    values = {line.strip()[len(_EXPECTED_HEAD_LABEL):].strip() for line in card_header_block(body).splitlines()
              if line.strip().startswith(_EXPECTED_HEAD_LABEL)}
    value = values.pop() if len(values) == 1 else ""
    return _full_sha(value[1:-1]) if value[:1] == value[-1:] == "`" else None


def _verdicts(cards: Sequence[Mapping[str, Any]], runs_by_task: Mapping[Any, Any], rounds: Mapping[str, int]
              ) -> list[dict[str, Any]]:
    out = []
    for index, card in enumerate(cards):
        lane = card_lane(card) if card["phase"] != "build" else None
        verdict, meta = _verdict_run(runs_by_task.get(card["id"])) if lane else (None, {})
        if verdict is None:
            continue
        panel = parse_panel_tag(card.get("body"))
        out.append({"index": index, "card_id": str(card["id"]), "lane": lane, "verdict": verdict, "meta": meta,
                    "round": rounds[str(card["id"])], "panel_id": panel["panel_id"] if panel else None,
                    "head_sha": card_target_head(card.get("body")) or _full_sha(meta.get("head_sha")),
                    "completed": str(card.get("status") or "").strip().lower() in _COMPLETED_STATUSES})
    return out


# --- Status rules ------------------------------------------------------------------------------------------------


def _prior_mark(meta: Mapping[str, Any], finding_id: str) -> Optional[str]:
    """``open`` when any ``prior_findings`` item lists ``finding_id`` open, ``fixed`` when one lists it fixed."""
    items = meta.get("prior_findings")
    marks = {item.get("status") for item in items if isinstance(item, Mapping) and item.get("id") == finding_id} \
        if isinstance(items, list) else set()
    if "open" in marks:
        return "open"
    return "fixed" if "fixed" in marks else None


def _decides_after(verdict: Mapping[str, Any], source: Mapping[str, Any]) -> bool:
    """``verdict`` may decide ``source``'s findings: same lane, a later Card, outside ``source``'s panel."""
    return verdict["lane"] == source["lane"] and verdict["index"] > source["index"] \
        and (source["panel_id"] is None or verdict["panel_id"] != source["panel_id"])


def _outcome(finding_id: str, deciding: Sequence[Mapping[str, Any]]) -> str:
    """Any lane marking the id ``open`` -> ``open``; every lane marking it ``fixed`` or passing unmarked -> ``fixed``."""
    marks = [(_prior_mark(v["meta"], finding_id), v["verdict"]) for v in deciding]
    if any(mark == "open" for mark, _ in marks):
        return "open"
    return "fixed" if all(mark == "fixed" or (mark is None and verdict == "pass") for mark, verdict in marks) \
        else "open"


def _specialist_outcome(_finding_id: str, deciding: Sequence[Mapping[str, Any]]) -> str:
    """A specialist finding is ``fixed`` only by a ``pass`` of the same reviewer."""
    return "fixed" if all(v["verdict"] == "pass" for v in deciding) else "open"


def _verify_status(finding_id: str, source: Mapping[str, Any], verdicts: Sequence[Mapping[str, Any]],
                   outcome_of: Callable[[str, Sequence[Mapping[str, Any]]], str] = _outcome) -> str:
    """The newest completed deciding Verdict (Card order) decides, together with every completed lane of its panel
    (even one created before ``source``'s Card); a ``fixed`` outcome from a Card on an older Build is skipped for the
    next older decider. With none: ``open``."""
    later = [v for v in verdicts if v["completed"] and _decides_after(v, source)]
    for decider in sorted(later, key=lambda v: v["index"], reverse=True):
        deciding = [v for v in verdicts if v["completed"] and v["lane"] == decider["lane"]
                    and v["panel_id"] == decider["panel_id"]] if decider["panel_id"] else [decider]
        outcome = outcome_of(finding_id, deciding)
        if outcome == "open" or all(v["round"] >= source["round"] for v in deciding):
            return outcome
    return "open"


def _mechanical_status(position: int, receipts: Sequence[Mapping[str, Any]]) -> str:
    return "fixed" if any(_receipt_evidence(r).get("status") == "pass" for r in receipts[position + 1:]) else "open"


# --- Entry projection --------------------------------------------------------------------------------------------


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)


def _safe(value: Any, finding_id: str, hidden: Optional[Collection[str]] = ()) -> str:
    """``value`` as text: withheld when it mentions a holdout or contains a casefolded ``hidden`` name (``None``:
    always), cut with a visible marker when over-long."""
    text = _text(value)
    if hidden is None or contains_holdout_reference(text) or any(name in text.casefold() for name in hidden):
        return WITHHELD_BARRIER
    if len(text) > MAX_TEXT_CHARS:
        return f"{text[:MAX_TEXT_CHARS]} [truncated: {finding_id}]"
    return text


def _kind(item: Any) -> str:
    kind = item.get("kind") if isinstance(item, Mapping) else None
    return kind if kind in FINDING_KINDS else "code"


def _rule(item: Any, finding_id: str, hidden: Optional[Collection[str]] = ()) -> str:
    rule = item.get("rule") if isinstance(item, Mapping) else None
    return _safe(rule, finding_id, hidden) if isinstance(rule, str) and rule.strip() else RULE_NOT_STATED


def _strings(value: Any) -> Iterator[str]:
    """Every string key and value at any depth of JSON-decoded ``value`` (iterative, so depth never overflows)."""
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            yield current
        elif isinstance(current, Mapping):
            stack += [part for pair in current.items() for part in pair]
        elif isinstance(current, (list, tuple)):
            stack += current


def hidden_names(item: Any, restricted_names: Optional[Sequence[str]]) -> Optional[frozenset[str]]:
    """Casefolded basenames a Behavior finding must never show: ``restricted_names`` plus the last segment of every
    holdout path anywhere in ``item``; ``None`` (withhold everything) when ``restricted_names`` is not a list of
    strings."""
    if not isinstance(restricted_names, (list, tuple, set, frozenset)) \
            or not all(isinstance(n, str) for n in restricted_names):
        return None
    names = {n.strip().casefold() for n in restricted_names}
    for token in (t for text in _strings(item) for t in _PATH_TOKEN_RE.findall(text)):
        if contains_holdout_reference(token):
            names.add(re.split(r"[/\\]", token.rstrip("/\\.:!?"))[-1].casefold())
    return frozenset(n for n in names if n and not contains_holdout_reference(n))


def behavior_details(item: Any, finding_id: str, hidden: Optional[Collection[str]] = ()) -> dict[str, str]:
    """The Behavior Check symptom projection: only ``input`` / ``observed`` / ``expected``, never another key."""
    if not isinstance(item, Mapping) or not any(isinstance(item.get(k), str) for k in BEHAVIOR_SYMPTOMS):
        return {"finding": WITHHELD_UNSTRUCTURED}
    return {k: _safe(item[k], finding_id, hidden) if isinstance(item.get(k), str) and item[k].strip()
            else RULE_NOT_STATED for k in BEHAVIOR_SYMPTOMS}


def recorded_details(item: Any, finding_id: str) -> dict[str, str]:
    """Code Check, Mechanical and specialist details as recorded (keys and values barrier-checked, length-capped)."""
    if not isinstance(item, Mapping):
        return {"finding": _safe(item, finding_id)}
    out: dict[str, str] = {}
    for key, value in item.items():
        if key in ("rule", "kind"):
            continue
        base = _safe(str(key), finding_id)
        label, n = base, 1
        while label in out:  # two withheld or cut keys stay two visible details
            n += 1
            label = f"{base} ({n})"
        out[label] = _safe(value, finding_id)
    return out


def _entry(finding_id: str, lane: str, item: Any, *, round_no: Optional[int], head_sha: Optional[str],
           status: str, restricted_names: Optional[Sequence[str]] = ()) -> dict[str, Any]:
    hidden = hidden_names(item, restricted_names) if lane == "behavior" else ()
    details = behavior_details(item, finding_id, hidden) if lane == "behavior" else recorded_details(item, finding_id)
    return {"id": finding_id, "lane": lane, "round": round_no, "head_sha": head_sha, "kind": _kind(item),
            "rule": _rule(item, finding_id, hidden), "status": status, "details": details}


def _findings(meta: Mapping[str, Any]) -> list[Any]:
    found = meta.get("findings")
    return found if isinstance(found, list) else []


def _card_entries(source: Mapping[str, Any], verdicts: Sequence[Mapping[str, Any]], rounds: Mapping[str, int],
                  restricted_names: Optional[Sequence[str]]) -> list[dict[str, Any]]:
    lane = source["lane"]
    head = source["head_sha"]
    out = []
    for n, item in enumerate(_findings(source["meta"]), start=1):
        fid = f"{source['card_id']}#{n}"
        status = _verify_status(fid, source, verdicts,
                                _specialist_outcome if lane.startswith("specialist:") else _outcome)
        out.append(_entry(fid, lane, item, round_no=rounds.get(source["card_id"]), head_sha=head, status=status,
                          restricted_names=restricted_names))
    return out


# --- Mechanical receipts -----------------------------------------------------------------------------------------


def _receipt_evidence(row: Mapping[str, Any]) -> Mapping[str, Any]:
    evidence = row.get("evidence")
    return evidence if isinstance(evidence, Mapping) else {}


def unit_receipts(receipts: Any, unit: Optional[str]) -> list[Mapping[str, Any]]:
    """The Unit's receipts among the Mechanical Verification rows the shell read (input order); an unstamped receipt
    is the implicit Unit's."""
    return [r for r in (receipts if isinstance(receipts, (list, tuple)) else [])
            if isinstance(r, Mapping) and isinstance(r.get("id"), str) and _receipt_evidence(r).get("unit") == unit]


def _build_heads(cards: Sequence[Mapping[str, Any]], runs_by_task: Mapping[Any, Any],
                 rounds: Mapping[str, int]) -> dict[str, int]:
    heads: dict[str, int] = {}
    for card in cards:
        runs = runs_by_task.get(card["id"])
        for run in runs if card["phase"] == "build" and isinstance(runs, (list, tuple)) else []:
            sha = _full_sha(parse_json_dict(run.get("metadata") if isinstance(run, Mapping) else None).get("head_sha"))
            if sha is not None:
                heads[sha] = rounds[str(card["id"])]
    return heads


def _receipt_round(row: Mapping[str, Any], cards: Sequence[Mapping[str, Any]], rounds: Mapping[str, int],
                   heads: Mapping[str, int]) -> Optional[int]:
    """The round of the receipt's Build Card (``card_id``), else of the Build that reported its head, else ``None``."""
    builds = {str(c["id"]) for c in cards if c["phase"] == "build"}
    card_id = str(row.get("card_id") or "")
    if card_id in builds:
        return rounds[card_id]
    sha = _full_sha(_receipt_evidence(row).get("head_sha"))
    return heads.get(sha) if sha is not None else None


def _receipt_entries(receipts: Sequence[Mapping[str, Any]], cards: Sequence[Mapping[str, Any]],
                     runs_by_task: Mapping[Any, Any], rounds: Mapping[str, int]) -> list[dict[str, Any]]:
    heads = _build_heads(cards, runs_by_task, rounds)
    out = []
    for position, row in enumerate(receipts):
        evidence = _receipt_evidence(row)
        errors = evidence.get("public_errors")
        round_no = _receipt_round(row, cards, rounds, heads)
        status = _mechanical_status(position, receipts)
        for n, item in enumerate(errors if isinstance(errors, list) else [], start=1):
            out.append(_entry(f"{row['id']}#{n}", "mechanical", item, round_no=round_no,
                              head_sha=_full_sha(evidence.get("head_sha")), status=status))
    return out


# --- Assembly and rendering --------------------------------------------------------------------------------------


def build_findings_ledger(tasks: Any, runs_by_task: Any, receipts: Any, *, unit: Optional[str],
                          restricted_names: Optional[Sequence[str]] = ()) -> dict[str, Any]:
    """``{unit, entries}``: one entry ``{id, lane, round, head_sha, kind, rule, status, details}`` per finding.

    ``tasks`` are the Workstream's cards in creation order, ``receipts`` its Mechanical Verification trail rows
    oldest first, ``restricted_names`` the basenames of its hidden scenario files (``None``: unknown). Entries list
    Verify Card findings in card order, then receipt findings in receipt order.
    """
    runs = runs_by_task if isinstance(runs_by_task, Mapping) else {}
    cards = board_order(unit_cards(tasks, unit))
    rounds = _round_numbers(cards)
    verdicts = _verdicts(cards, runs, rounds)
    entries = [e for source in verdicts for e in _card_entries(source, verdicts, rounds, restricted_names)]
    entries += _receipt_entries(unit_receipts(receipts, unit), cards, runs, rounds)
    return {"unit": unit, "entries": entries}


def ledger_groups(ledger: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Entries by Build-facing group: open ``code`` kind, open non-code kinds, then fixed."""
    entries = list(ledger.get("entries") or [])
    return {
        GROUP_OPEN_CODE: [e for e in entries if e["status"] == "open" and e["kind"] == "code"],
        GROUP_OPEN_NON_CODE: [e for e in entries if e["status"] == "open" and e["kind"] != "code"],
        GROUP_FIXED: [e for e in entries if e["status"] == "fixed"],
    }


def _indented(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\n      ")


def render_entry(entry: Mapping[str, Any]) -> str:
    """One entry as a Markdown list item; every continuation line is indented, so it cannot forge a stamp."""
    head = entry["head_sha"][:12] if entry.get("head_sha") else "unknown"
    round_no = entry["round"] if entry.get("round") is not None else "unknown"
    lines = [f"- `{entry['id']}` (lane `{entry['lane']}`, round {round_no}, head `{head}`, kind `{entry['kind']}`): "
             f"rule: {_indented(entry['rule'])}"]
    lines += [f"  - {_indented(key)}: {_indented(value)}" for key, value in entry["details"].items()]
    return "\n".join(lines)


def render_findings_ledger(ledger: Mapping[str, Any], *, retry_number: int, max_retries: Optional[int]) -> str:
    """The generated ``## Findings Ledger`` section of a Retry Build Card (counts line, then three groups)."""
    groups = ledger_groups(ledger)
    counts = (f"Counts: open code {len(groups[GROUP_OPEN_CODE])}, open non-code {len(groups[GROUP_OPEN_NON_CODE])}, "
              f"fixed {len(groups[GROUP_FIXED])}; this is Retry {retry_number} of max_retries {max_retries}.")
    parts = [
        f"\n{LEDGER_HEADING}\n",
        "Generated by Factonio from the recorded Verdicts and Mechanical Verification receipts of this Unit.\n",
        f"{counts}\n",
        f"Resolve every `{GROUP_OPEN_CODE}` entry (each with a test or a stated proof) and keep every `Fixed` entry "
        f"fixed. {NO_UNREQUESTED_SURFACE}\n",
    ]
    for title, entries in groups.items():
        body = "\n".join(render_entry(e) for e in entries) if entries else "none"
        parts.append(f"\n### {title}\n{body}\n")
    return "".join(parts)
