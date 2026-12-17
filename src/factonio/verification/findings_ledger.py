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
CODE_EVIDENCE = ("location", "issue", "repro", "attribution", "fix")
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


def _unit_rounds(tasks: Any, runs_by_task: Any, unit: Optional[str]
                 ) -> tuple[Mapping[Any, Any], list[dict[str, Any]], dict[str, int]]:
    """The runs, the Unit's Cards in Kanban Card order and each Card's round number."""
    runs = runs_by_task if isinstance(runs_by_task, Mapping) else {}
    cards = board_order(unit_cards(tasks, unit))
    return runs, cards, _round_numbers(cards)


def build_findings_ledger(tasks: Any, runs_by_task: Any, receipts: Any, *, unit: Optional[str],
                          restricted_names: Optional[Sequence[str]] = ()) -> dict[str, Any]:
    """``{unit, entries}``: one entry ``{id, lane, round, head_sha, kind, rule, status, details}`` per finding.

    ``tasks`` are the Workstream's cards in creation order, ``receipts`` its Mechanical Verification trail rows
    oldest first, ``restricted_names`` the basenames of its hidden scenario files (``None``: unknown). Entries list
    Verify Card findings in card order, then receipt findings in receipt order.
    """
    runs, cards, rounds = _unit_rounds(tasks, runs_by_task, unit)
    verdicts = _verdicts(cards, runs, rounds)
    entries = [e for source in verdicts for e in _card_entries(source, verdicts, rounds, restricted_names)]
    entries += _receipt_entries(unit_receipts(receipts, unit), cards, runs, rounds)
    return {"unit": unit, "entries": entries}


def unit_builds(tasks: Any, unit: Optional[str]) -> list[dict[str, Any]]:
    """The Unit's Build Cards (archived too), oldest first in Kanban Card order (`board_order`)."""
    return [c for c in board_order(unit_cards(tasks, unit)) if c["phase"] == "build"]


def newest_round_has_evidence(tasks: Any, runs_by_task: Any, receipts: Any, *, unit: Optional[str]) -> bool:
    """Does the round of the Unit's newest Build hold a completed Verdict or a Mechanical Verification receipt?"""
    runs, cards, rounds = _unit_rounds(tasks, runs_by_task, unit)
    newest = max((rounds[str(c["id"])] for c in cards if c["phase"] == "build"), default=None)
    if newest is None:
        return False
    if any(v["completed"] and v["round"] == newest for v in _verdicts(cards, runs, rounds)):
        return True
    heads = _build_heads(cards, runs, rounds)
    return any(_receipt_round(r, cards, rounds, heads) == newest for r in unit_receipts(receipts, unit))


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


# --- Verify Cards: Prior Findings and the Verify handoff ---------------------------------------------------------

PRIOR_FINDINGS_HEADING = "## Prior Findings"
PRIOR_FINDINGS_LABEL = "- Prior findings:"
SURFACE_RULE = "no unrequested public surface"
VERIFY_HANDOFF_PREFIX = "BLOCKED: kanban_complete verify handoff:"
VERIFY_LANES = ("code", "behavior")
LANE_VERDICTS = {"code": ("pass", "reject"), "behavior": ("pass", "reject", "inconclusive")}
LANE_KINDS = {"code": ("code",), "behavior": FINDING_KINDS}
SEVERITIES = ("blocking", "non-blocking")
_FINDING_ID = r"[td]_[A-Za-z0-9_]+#[1-9][0-9]*"
_FINDING_ID_RE = re.compile(_FINDING_ID)
_PRIOR_STAMP_RE = re.compile(rf"`({_FINDING_ID})`=({'|'.join(FINDING_KINDS)})/({'|'.join(SEVERITIES)})")


def completed_verdict_lanes(tasks: Any, runs_by_task: Any, *, unit: Optional[str]) -> frozenset[str]:
    """The ledger lanes in which ``unit`` already has a completed (``done`` / ``archived``) Verdict."""
    runs = runs_by_task if isinstance(runs_by_task, Mapping) else {}
    cards = board_order(unit_cards(tasks, unit))
    return frozenset(v["lane"] for v in _verdicts(cards, runs, _round_numbers(cards)) if v["completed"])


def build_card_count(tasks: Any, unit: Optional[str]) -> int:
    """How many Build Cards ``unit`` has (archived ones included): more than one means a Retry is being verified."""
    return sum(1 for c in unit_cards(tasks, unit) if c["phase"] == "build")


def recorded_findings(tasks: Any, runs_by_task: Any, *, unit: Optional[str]) -> dict[str, Any]:
    """``{finding id: the finding exactly as its Verdict recorded it}`` for every Verify Card Verdict of ``unit`` (the
    same Verdicts and ids as `build_findings_ledger`, before any barrier projection: Verify lanes only)."""
    runs = runs_by_task if isinstance(runs_by_task, Mapping) else {}
    cards = board_order(unit_cards(tasks, unit))
    return {f"{v['card_id']}#{n}": item for v in _verdicts(cards, runs, _round_numbers(cards))
            for n, item in enumerate(_findings(v["meta"]), start=1)}


def recorded_severity(item: Any) -> str:
    """The severity a finding was recorded with: ``non-blocking`` only when recorded so explicitly; a legacy finding
    without one (or with an unknown value) stays ``blocking`` (fail closed)."""
    return "non-blocking" if isinstance(item, Mapping) and item.get("severity") == "non-blocking" else "blocking"


def prior_findings(ledger: Mapping[str, Any], lane: str, recorded: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ledger's ``open`` entries of ``lane`` (``code`` or ``behavior``), in ledger order, each with its
    ``recorded`` finding (`recorded_findings`; an id missing there raises ``KeyError``) and that finding's
    ``severity`` (`recorded_severity`)."""
    return [{**e, "recorded": recorded[e["id"]], "severity": recorded_severity(recorded[e["id"]])}
            for e in ledger.get("entries") or [] if e["lane"] == lane and e["status"] == "open"]


def _one_line(text: Any) -> str:
    return " ".join(str(text).split())


def _prior_text(entry: Mapping[str, Any]) -> str:
    """The finding as recorded, as one line of JSON (ASCII-escaped, so it cannot break the line); a Code Check Card
    whose recorded finding mentions a holdout gets the ledger's barrier-checked projection instead."""
    recorded = json.dumps(entry["recorded"], sort_keys=False, default=str)
    if entry["lane"] == "behavior" or not contains_holdout_reference(recorded):
        return f"recorded: {recorded}"
    details = "".join(f"; {_one_line(k)}: {_one_line(v)}" for k, v in entry["details"].items())
    return f"rule: {_one_line(entry['rule'])}{details}"


def render_prior_line(entry: Mapping[str, Any]) -> str:
    """One prior finding on one line, starting with its id in backticks, then the finding as its lane recorded it."""
    head = entry["head_sha"][:12] if entry.get("head_sha") else "unknown"
    round_no = entry["round"] if entry.get("round") is not None else "unknown"
    return f"`{entry['id']}` (round {round_no}, head `{head}`, kind `{entry['kind']}`): {_prior_text(entry)}"


def prior_findings_stamp(entries: Sequence[Mapping[str, Any]]) -> str:
    """The Card header stamp the Verify handoff gate reads: every listed id with its kind and severity, or
    ``none``."""
    tokens = " ".join(f"`{e['id']}`={e['kind']}/{e['severity']}" for e in entries)
    return f"{PRIOR_FINDINGS_LABEL} {tokens or 'none'}\n"


def parse_prior_findings_stamp(body: Any) -> Optional[dict[str, tuple[str, str]]]:
    """``{finding id: (kind, severity)}`` from the Card header's one ``- Prior findings:`` stamp (``{}`` for
    ``none``); ``None`` without a stamp. A repeated or malformed stamp raises ``ValueError`` (the gate fails
    closed)."""
    stamps = [line.strip() for line in card_header_block(body).splitlines()
              if line.strip().startswith(PRIOR_FINDINGS_LABEL)]
    if not stamps:
        return None
    rest = stamps[0][len(PRIOR_FINDINGS_LABEL):].strip()
    found = _PRIOR_STAMP_RE.findall(rest)
    if len(stamps) > 1 or (rest != "none" and (not found or " ".join(f"`{i}`={k}/{s}" for i, k, s in found) != rest)):
        raise ValueError("the Card's Prior findings stamp is malformed")
    return {i: (k, s) for i, k, s in found}


def render_prior_findings(entries: Sequence[Mapping[str, Any]]) -> str:
    """The generated ``## Prior Findings`` section of a Verify Card (one line per open finding of its lane)."""
    lines = "\n".join(render_prior_line(e) for e in entries) or "none"
    return (f"\n{PRIOR_FINDINGS_HEADING}\n"
            "Generated by Factonio: the open findings of this lane from earlier Verdicts of this Unit. Report a status "
            "for every id listed here in `metadata.prior_findings` as `{\"id\": \"<id>\", \"status\": \"fixed\" | "
            "\"open\", \"evidence\": \"<what you ran or observed>\"}`, and no other id.\n\n"
            f"{lines}\n")


def surface_rule_section(builds: int) -> str:
    """The Code Check section of a Retry round (decision 7)."""
    return ("\n## Retry Round: No Unrequested Public Surface\n"
            f"This Unit has {builds} Build Cards, so this Change is a Retry. Any public parameter, route, agent tool "
            "or CLI flag the Change adds and `spec.md` does not ask for is a blocking `code` finding with rule "
            f"`{SURFACE_RULE}`.\n")


_LANE_FINDING_FIELDS = {
    "code": "`kind: code` and non-blank `location`, `issue`, `repro`, `attribution` and `fix`",
    "behavior": "`kind` (`code` | `scenario` | `verification`) and non-blank `input`, `observed` and `expected` "
                "(observable symptoms only)",
}
_LANE_VERDICT_RULES = {
    "code": "",
    "behavior": " `inconclusive` allows no blocking `code` finding and needs at least one `scenario` or `verification` "
                "finding (new, or a prior finding reported `open`).",
}


def verdict_report_section(lane: str) -> str:
    """The ``## Verdict Report`` section of a ``lane`` Verify Card: the metadata the Verify handoff gate checks."""
    verdicts = " | ".join(f"`{v}`" for v in LANE_VERDICTS[lane])
    return ("\n## Verdict Report\n"
            "Report every confirmed violation (after the first, keep checking the broken rule across the Change's other "
            "inputs, paths and surfaces), plus what you checked and what you did not. `kanban_complete` is blocked "
            "until its `metadata` holds:\n"
            f"- `verdict`: {verdicts};\n"
            "- `findings`: one object per confirmed violation, each with non-blank `rule`, `severity` (`blocking` | "
            f"`non-blocking`) and {_LANE_FINDING_FIELDS[lane]}; only proven violations block;\n"
            "- `coverage`: `{\"checked\": [...], \"unchecked\": [...]}` (lists of strings, possibly empty); unchecked "
            "areas are never findings;\n"
            "- `prior_findings`: `[{\"id\", \"status\": \"fixed\" | \"open\", \"evidence\"}]` for exactly the ids of "
            f"this Card's `{PRIOR_FINDINGS_HEADING}` (empty or absent when it has none).\n"
            "`reject` needs at least one blocking `code` finding (new, or a prior one the Card's `- Prior findings:` "
            "stamp marks `code/blocking`, reported `open`); `pass` "
            f"allows no blocking finding and no prior finding reported `open`.{_LANE_VERDICT_RULES[lane]}\n")


def _nonblank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _shown_id(value: str) -> str:
    return f"`{value}`" if _FINDING_ID_RE.fullmatch(value) else "an id that is not a finding id"


_LANE_TEXT_FIELDS = {"code": CODE_EVIDENCE, "behavior": BEHAVIOR_SYMPTOMS}


def _finding_failures(lane: str, n: int, item: Any) -> list[str]:
    if not isinstance(item, Mapping):
        return [f"findings[{n}] must be an object with rule, severity and kind"]
    out = [] if _nonblank(item.get("rule")) else [f"findings[{n}].rule must be a non-blank string"]
    if item.get("severity") not in SEVERITIES:
        out.append(f"findings[{n}].severity must be blocking or non-blocking")
    if item.get("kind") not in LANE_KINDS[lane]:
        out.append(f"findings[{n}].kind must be {' | '.join(LANE_KINDS[lane])}")
    return out + [f"findings[{n}].{k} must be a non-blank string" for k in _LANE_TEXT_FIELDS[lane]
                  if not _nonblank(item.get(k))]


def _coverage_failures(coverage: Any) -> list[str]:
    if not isinstance(coverage, Mapping):
        return ['coverage must be {"checked": [...], "unchecked": [...]} (lists of strings, possibly empty)']
    return [f"coverage.{key} must be a list of strings" for key in ("checked", "unchecked")
            if not isinstance(coverage.get(key), list) or not all(isinstance(s, str) for s in coverage[key])]


def _prior_item_failures(n: int, item: Mapping[str, Any]) -> list[str]:
    out = [] if item.get("status") in FINDING_STATUSES else [f"prior_findings[{n}].status must be fixed or open"]
    return out + ([] if _nonblank(item.get("evidence")) else [f"prior_findings[{n}].evidence must be a non-blank string"])


def _reported_prior(items: Any) -> tuple[dict[str, Any], list[str]]:
    """``({id: reported status}, failures)`` of a ``prior_findings`` list (absent: empty)."""
    if not isinstance(items, list):
        return {}, [] if items is None else ['prior_findings must be a list of {"id", "status", "evidence"} objects']
    statuses: dict[str, Any] = {}
    failures: list[str] = []
    for n, item in enumerate(items, start=1):
        fid = item.get("id") if isinstance(item, Mapping) else None
        if not isinstance(item, Mapping) or not isinstance(fid, str):
            failures.append(f"prior_findings[{n}] must be an object with a string id")
        elif fid in statuses:
            failures.append(f"prior_findings[{n}] lists {_shown_id(fid)} twice")
        else:
            statuses[fid] = item.get("status")
            failures += _prior_item_failures(n, item)
    return statuses, failures


def _prior_id_failures(prior: Optional[Mapping[str, Any]], statuses: Mapping[str, Any]) -> list[str]:
    if prior is None:
        return [f"prior_findings must be empty or absent: this Card has no {PRIOR_FINDINGS_HEADING} section"] \
            if statuses else []
    missing = [f"`{i}`" for i in prior if i not in statuses]
    extra = sorted({_shown_id(i) for i in statuses if i not in prior})
    out = [f"prior_findings is missing {', '.join(missing)}: give every id of the Card's {PRIOR_FINDINGS_HEADING} "
           "a status"] if missing else []
    return out + ([f"prior_findings lists {', '.join(extra)}, not in the Card's {PRIOR_FINDINGS_HEADING}"]
                  if extra else [])


_NEW_OR_PRIOR = "(new, or a prior finding reported open)"
_NEW_OR_PRIOR_BLOCKER = "(new, or a blocking prior one reported open)"


def _verdict_failures(verdict: Optional[str], findings: Sequence[Any], open_prior: Mapping[str, tuple[str, str]]
                      ) -> list[str]:
    """The verdict rules over the object findings and the prior ids reported ``open`` (id -> (kind, severity))."""
    items = [f for f in findings if isinstance(f, Mapping)]
    code = ("code", "blocking") in open_prior.values() \
        or any(f.get("severity") == "blocking" and f.get("kind") == "code" for f in items)
    non_code = any(k != "code" for k, _ in open_prior.values()) \
        or any(f.get("kind") in FINDING_KINDS[1:] for f in items)
    listed = ", ".join(f"`{i}`" for i in open_prior)
    checks = {
        "reject": [(not code, f"reject needs at least one blocking code finding {_NEW_OR_PRIOR_BLOCKER}")],
        "pass": [(any(f.get("severity") == "blocking" for f in items), "pass allows no blocking finding"),
                 (bool(open_prior), f"pass allows no prior finding reported open ({listed})")],
        "inconclusive": [(code, f"inconclusive allows no blocking code finding {_NEW_OR_PRIOR_BLOCKER}"),
                         (not non_code, f"inconclusive needs at least one scenario or verification finding "
                                        f"{_NEW_OR_PRIOR}")],
    }
    return [line for failed, line in checks.get(verdict or "", []) if failed]


def verify_handoff_failures(lane: str, prior: Optional[Mapping[str, tuple[str, str]]], metadata: Any) -> list[str]:
    """Why a Code Check (``lane="code"``) or Behavior Check (``"behavior"``) Verdict cannot be handed off, one line per
    failed check (``[]``: it can). ``prior`` is the Card's Prior findings stamp (`parse_prior_findings_stamp`). Lines
    name fields, indexes and listed finding ids only, never a recorded value."""
    meta = metadata if isinstance(metadata, Mapping) else {}
    failures = [] if isinstance(metadata, Mapping) else ["metadata must be a JSON object"]
    verdict = meta.get("verdict") if meta.get("verdict") in LANE_VERDICTS[lane] else None
    if verdict is None:
        failures.append(f"verdict must be {' | '.join(LANE_VERDICTS[lane])}")
    findings = meta.get("findings")
    if not isinstance(findings, list):
        failures.append("findings must be a list of finding objects (empty when there is none)")
        findings = []
    failures += [line for n, item in enumerate(findings, start=1) for line in _finding_failures(lane, n, item)]
    failures += _coverage_failures(meta.get("coverage"))
    statuses, prior_failures = _reported_prior(meta.get("prior_findings"))
    failures += prior_failures + _prior_id_failures(prior, statuses)
    open_prior = {i: ks for i, ks in (prior or {}).items() if statuses.get(i) == "open"}
    return failures + _verdict_failures(verdict, findings, open_prior)


def verify_handoff_message(failures: Sequence[str]) -> str:
    """The ``kanban_complete`` block message: the prefix, then one line per failed check."""
    lines = "\n".join(f"- {line}" for line in failures)
    return (f"{VERIFY_HANDOFF_PREFIX} {len(failures)} check(s) failed.\n{lines}\n"
            "Fix each one in the kanban_complete metadata, then call kanban_complete again.")


# --- Non-code findings: never a Build Retry; a recurrence blocks Verify until its fix record -----------------------

VERIFICATION_FIX = "verification_fix"


def open_non_code_only(ledger: Mapping[str, Any]) -> list[str]:
    """Ids of the ledger's open ``scenario`` / ``verification`` findings when it has no open ``code`` finding (a Build
    cannot fix them), else ``[]``."""
    groups = ledger_groups(ledger)
    return [] if groups[GROUP_OPEN_CODE] else [e["id"] for e in groups[GROUP_OPEN_NON_CODE]]


def _non_code_findings(verdicts: Sequence[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], str]]:
    return [(v, f"{v['card_id']}#{n}") for v in verdicts for n, item in enumerate(_findings(v["meta"]), start=1)
            if _kind(item) != "code"]


def non_code_recurrences(tasks: Any, runs_by_task: Any, *, unit: Optional[str]) -> list[str]:
    """Every ``F@C`` token of ``unit``: a non-code finding ``F`` listed ``open`` in the ``prior_findings`` of a later
    completed (``done`` / ``archived``) Verdict ``C`` of the same lane (Card order, outside ``F``'s panel), the same
    deciders `_verify_status` counts; a reopened Card counts again once it completes. A first occurrence is never a
    token."""
    runs, cards, rounds = _unit_rounds(tasks, runs_by_task, unit)
    verdicts = [v for v in _verdicts(cards, runs, rounds) if v["completed"]]
    return [f"{fid}@{later['card_id']}" for source, fid in _non_code_findings(verdicts) for later in verdicts
            if _decides_after(later, source) and _prior_mark(later["meta"], fid) == "open"]


def resolved_recurrences(rows: Any, unit: Optional[str]) -> frozenset[str]:
    """The ``F@C`` tokens resolved by ``unit``'s ``verification_fix`` rows: each row resolves exactly the string tokens
    in its evidence ``resolves`` list, only with a non-blank ``fix`` (evidence ``unit`` omitted: the implicit Unit)."""
    resolved: set[str] = set()
    for row in (r for r in (rows if isinstance(rows, (list, tuple)) else []) if isinstance(r, Mapping)):
        evidence = _receipt_evidence(row)
        tokens = evidence.get("resolves")
        if row.get("decision") == VERIFICATION_FIX and evidence.get("unit") == unit \
                and _nonblank(evidence.get("fix")) and isinstance(tokens, list):
            resolved.update(t for t in tokens if isinstance(t, str))
    return frozenset(resolved)
