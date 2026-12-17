"""Retry limit (Pure Core, zero I/O): the Retry allowance under the owner's recorded decision, the assessment Card's
outcome contract, its trusted header stamps and the Markdown of the assessment Card and the `## Fix Inventory`.

- **Allowance** (`retry_allowance`): with no governing decision the existing budget (`check_unit_retry_budget`)
  decides. The governing decision is the Unit's newest valid ``retry_limit_decision`` row (`governing_decision`):
  ``complete_fix`` allows exactly one Build stamped with it, ``verification_problem`` none, ``different_approach`` /
  ``spec_conflict`` none until a Card stamped ``- Amendment for decision:`` with it is ``done``, then the existing
  budget (`summarize_unit_retries` / `check_unit_retry_budget`) over only the Builds stamped with it: a fresh
  ``max_retries`` Retries after the first. A refusal that is not the owner's choice is the **limit**: the shell then
  assesses.
- **Assessment** (`assessment_handoff_failures`): exactly one outcome with a non-blank ``why`` and ``recommendation``;
  ``complete_fix`` also needs an inventory whose ``finding_ids`` cover every open-code id of the Card's own ledger
  (`ledger_open_code_ids`). The owner's ``complete_fix`` needs that inventory whatever the outcome
  (`retry_choice_failures`).
- **Binding** (`decision_binding_failures`): a decision authorizes only the Repository, Workstream and Unit its
  assessment Card is stamped for, and only a choice that Card's outcome backs; checked before it is recorded and
  again whenever the Build guard reads it (`bound_decision`), so a mismatched Trail row authorizes nothing.
- **Stamps** are read only from `card_header_block`, so text below the header can never forge one.
"""

from __future__ import annotations

import re
import shlex
from typing import Any, Mapping, Optional, Sequence

from ..foundation.vocabulary import ASSESS_PHASE, contains_holdout_reference
from .findings_ledger import GROUP_OPEN_CODE, LEDGER_HEADING, WITHHELD_BARRIER
from .panel import (
    check_unit_retry_budget, classify_phase_from_card, parse_json_dict, parse_unit_slug, summarize_unit_retries,
)
from .panel_parts.stamps import REPO_LINE_RE, card_header_block
from .rounds import board_order

ASSESS_SKILL = f"factonio:{ASSESS_PHASE}"
RETRY_LIMIT_DECISION = "retry_limit_decision"
OUTCOMES: tuple[str, ...] = ("complete_fix", "different_approach", "spec_conflict", "verification_problem")
AMENDMENT_CHOICES: tuple[str, ...] = ("different_approach", "spec_conflict")
AWAITING: tuple[str, ...] = ("verify", "assessment", "owner_decision", "amendment", "none")
INVENTORY_FIELDS: tuple[str, ...] = ("location", "violation", "fix")
FIX_INVENTORY_HEADING = "## Fix Inventory"
_DECISION_ID = r"d_[0-9a-f]{12}"
_RETRY_DECISION_RE = re.compile(rf"^- Retry decision: `({_DECISION_ID})`[ \t]*$", re.MULTILINE)
_AMENDMENT_RE = re.compile(rf"^- Amendment for decision: `({_DECISION_ID})`[ \t]*$", re.MULTILINE)
_ENTRY_ID_RE = re.compile(r"^- `([^`\n]+)` \(lane `", re.MULTILINE)
_WORKSTREAM_RE = re.compile(r"^- Workstream: `([^`\n]+)`[ \t]*$", re.MULTILINE)


# --- Trusted header stamps ---------------------------------------------------------------------------------------


def _one(pattern: re.Pattern[str], body: Any) -> Optional[str]:
    found = pattern.findall(card_header_block(body))
    return found[0] if len(found) == 1 else None


def parse_retry_decision_stamp(body: Any) -> Optional[str]:
    """The decision id of a Build Card's one ``- Retry decision:`` header stamp, else ``None``."""
    return _one(_RETRY_DECISION_RE, body)


def parse_amendment_stamp(body: Any) -> Optional[str]:
    """The decision id of a Card's one ``- Amendment for decision:`` header stamp, else ``None``."""
    return _one(_AMENDMENT_RE, body)


def retry_decision_stamp_line(decision_id: str) -> str:
    """The ``- Retry decision:`` header line; ``ValueError`` unless it parses back to ``decision_id``."""
    line = f"- Retry decision: `{decision_id}`\n"
    if parse_retry_decision_stamp(line) != decision_id:
        raise ValueError(f"retry decision id {decision_id!r} is not a Decision Trail id")
    return line


def assessment_idempotency_key(workstream: str, unit: Optional[str], newest_build_id: str) -> str:
    """One assessment Card per budget state: the Workstream, the Unit (``-``: implicit) and its newest Build Card."""
    return f"retry-assessment:{workstream}:{unit or '-'}:{newest_build_id}"


def newest_assessment(tasks: Any, unit: Optional[str]) -> Optional[dict[str, Any]]:
    """The Unit's newest assessment Card (archived too) in Kanban Card order, else ``None``."""
    cards = [t for t in tasks if isinstance(t, Mapping) and classify_phase_from_card(t) == ASSESS_PHASE
             and parse_unit_slug(t.get("body")) == unit] if isinstance(tasks, (list, tuple)) else []
    ordered = board_order(cards)
    return ordered[-1] if ordered else None


def assessment_metadata(runs: Any) -> dict[str, Any]:
    """The completion metadata of an assessment Card: its newest run's, ``{}`` without runs."""
    rows = [r for r in runs if isinstance(r, Mapping)] if isinstance(runs, (list, tuple)) else []
    return parse_json_dict(rows[-1].get("metadata")) if rows else {}


def change_diff_command(pr: Optional[Mapping[str, Any]], local: Optional[Mapping[str, Any]], *, forge: str,
                        repo_path: str, default_branch: str) -> str:
    """The command printing the cumulative diff of a Build Card's Change (PR / MR, else ``git diff base...head``)."""
    q = shlex.quote
    if pr is not None:
        tool = "glab mr diff" if forge == "gitlab" else "gh pr diff"
        return f"{tool} {int(pr['number'])} --repo {q(str(pr['repo']))}"
    if local is not None:
        base = str(local.get("base_branch") or default_branch)
        return f"git -C {q(repo_path)} diff {q(base)}...{q(str(local['head_sha']))}"
    return "(no Change is recorded on the newest Build Card)"


# --- Owner decisions ---------------------------------------------------------------------------------------------


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def valid_retry_decision(row: Any, unit: Optional[str]) -> bool:
    """A ``retry_limit_decision`` row of ``unit`` (``None``: the implicit Unit) with schema-1 evidence."""
    if not isinstance(row, Mapping) or row.get("decision") != RETRY_LIMIT_DECISION or _blank(row.get("id")):
        return False
    ev = row.get("evidence")
    return isinstance(ev, Mapping) and ev.get("schema") == 1 and ev.get("unit") == unit \
        and ev.get("choice") in OUTCOMES and not _blank(ev.get("assessment_card_id"))


def governing_decision(rows: Sequence[Any], unit: Optional[str]) -> Optional[dict[str, Any]]:
    """The newest valid decision of ``unit`` among ``rows`` (Decision Trail append order, oldest first)."""
    valid = [r for r in rows if valid_retry_decision(r, unit)]
    if not valid:
        return None
    row = valid[-1]
    return {"id": str(row["id"]), "choice": row["evidence"]["choice"],
            "assessment_card_id": str(row["evidence"]["assessment_card_id"]), "why": row.get("why") or ""}


def _assessment_card(tasks: Sequence[Any], card_id: str) -> Optional[Mapping[str, Any]]:
    card = next((t for t in tasks if isinstance(t, Mapping) and str(t.get("id")) == card_id), None)
    return card if card is not None and classify_phase_from_card(card) == ASSESS_PHASE else None


def decision_binding_failures(row: Any, *, repo: Mapping[str, Any], workstream: str, unit: Optional[str],
                              tasks: Sequence[Any], runs: Mapping[str, Any]) -> list[str]:
    """Why a ``retry_limit_decision`` row does not authorize Builds of ``unit`` in ``workstream`` of ``repo``
    (``slug`` and full ``repo`` name): its Repository, Workstream and Unit must be the ones its assessment Card (a Card
    of ``tasks``) is stamped for, and that Card's outcome must back its choice (`retry_choice_failures`). ``[]``: it
    binds."""
    if not valid_retry_decision(row, unit):
        return [f"it is no schema-1 Retry-limit decision of {unit or 'the implicit Unit'}"]
    ev = row["evidence"]
    out = [f"its {name} {got!r} is not {want!r}" for name, got, want in (
        ("Repository", row.get("repo_slug"), repo["slug"]), ("Workstream", ev.get("workstream"), workstream)
    ) if got != want]
    card = _assessment_card(tasks, str(ev["assessment_card_id"]))
    if card is None:
        return out + [f"{ev['assessment_card_id']} is no assessment Card of Workstream {workstream}"]
    body = card.get("body")
    stamped = (_one(REPO_LINE_RE, body), _one(_WORKSTREAM_RE, body), parse_unit_slug(body))
    if stamped != (repo["repo"], workstream, unit):
        out.append(f"assessment Card {card['id']} is stamped for Repository {stamped[0]!r}, Workstream "
                   f"{stamped[1]!r}, Unit {stamped[2]!r}, not {repo['repo']!r}, {workstream!r}, {unit!r}")
    return out + retry_choice_failures(assessment_metadata(runs.get(card["id"])), ledger_open_code_ids(body),
                                       ev["choice"])


def bound_decision(rows: Sequence[Any], *, repo: Mapping[str, Any], workstream: str, unit: Optional[str],
                   tasks: Sequence[Any], runs: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The `governing_decision` among only the rows bound to this Repository, Workstream and Unit
    (`decision_binding_failures`): a mismatched row authorizes nothing."""
    return governing_decision([r for r in rows if not decision_binding_failures(
        r, repo=repo, workstream=workstream, unit=unit, tasks=tasks, runs=runs)], unit)


# --- Allowance ---------------------------------------------------------------------------------------------------


def _verdict(allowed: bool, reason: str, *, awaiting: Optional[str] = None, limit: bool = False,
             decision: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    return {"allowed": allowed, "reason": reason, "awaiting": awaiting, "limit": limit,
            "decision_id": decision["id"] if decision else None}


def _stamped(builds: Sequence[Mapping[str, Any]], decision_id: str) -> int:
    return sum(1 for b in builds if parse_retry_decision_stamp(b.get("body")) == decision_id)


def _fresh_budget(builds: Sequence[Mapping[str, Any]], runs: Mapping[str, Any], max_retries: Optional[int],
                  decision_id: str) -> tuple[bool, str]:
    """The existing Retry accounting over only the Builds stamped with ``decision_id``: dispatcher re-runs spend it,
    proven interruptions do not."""
    if type(max_retries) is not int or max_retries <= 0:
        return False, f"max_retries {max_retries!r} is not a positive integer"
    stamped = [b for b in builds if parse_retry_decision_stamp(b.get("body")) == decision_id]
    entries = summarize_unit_retries(stamped, runs, max_retries=max_retries, implicit_unit=True)["by_unit"]
    return check_unit_retry_budget(next(iter(entries.values()), None), max_retries)


def _decision_allowance(builds: Sequence[Mapping[str, Any]], runs: Mapping[str, Any], max_retries: Optional[int],
                        decision: Mapping[str, Any], amendment_done: bool) -> dict[str, Any]:
    choice = decision["choice"]
    if choice == "verification_problem":
        return _verdict(False, "the owner chose verification_problem: the fix is in verification, not a Build",
                        awaiting="none", decision=decision)
    if choice in AMENDMENT_CHOICES and not amendment_done:
        return _verdict(False, f"the owner chose {choice}: a Build waits for the done amendment Card stamped with "
                               f"decision {decision['id']}", awaiting="amendment", decision=decision)
    if choice == "complete_fix":
        stamped = _stamped(builds, decision["id"])
        allowed, why = stamped < 1, f"{stamped} of 1"
    else:
        allowed, why = _fresh_budget(builds, runs, max_retries, decision["id"])
    if allowed:
        return _verdict(True, "", decision=decision)
    return _verdict(False, f"the Builds the owner's {choice} decision {decision['id']} allows are spent ({why})",
                    limit=True, decision=decision)


def retry_allowance(builds: Sequence[Mapping[str, Any]], max_retries: Optional[int],
                    decision: Optional[Mapping[str, Any]], amendment_done: bool, *,
                    budget: tuple[bool, str], runs: Mapping[str, Any]) -> dict[str, Any]:
    """May another Build Card of the Unit be spawned? ``{allowed, reason, awaiting, limit, decision_id}``.

    ``builds`` are the Unit's Build Cards, ``runs`` the ``task_runs`` by Card id, ``decision`` its
    `governing_decision`, ``amendment_done`` whether a ``done`` Card carries that decision's amendment stamp and
    ``budget`` the `check_unit_retry_budget` result.
    ``limit`` marks a refusal the assessment flow answers; ``awaiting`` names the owner's choice that refuses.
    """
    if decision is None:
        allowed, reason = budget
        return _verdict(allowed, reason, limit=not allowed)
    return _decision_allowance(builds, runs, max_retries, decision, amendment_done)


def can_assess(newest_build: Optional[Mapping[str, Any]], *, has_evidence: bool, unfinished: Sequence[str]) -> bool:
    """Is there something to assess: the newest Build ``done`` with a completed Verdict or Mechanical Verification
    receipt of its round, and no unfinished Verify Card of the Unit?"""
    return newest_build is not None and str(newest_build.get("status") or "").strip().lower() == "done" \
        and has_evidence and not unfinished


def assessment_awaiting(card_status: Any) -> str:
    """``owner_decision`` once the assessment Card is ``done``, else ``assessment``."""
    return "owner_decision" if str(card_status or "").strip().lower() == "done" else "assessment"


# --- Assessment outcome ------------------------------------------------------------------------------------------


def ledger_open_code_ids(body: Any) -> list[str]:
    """The finding ids listed under the ``Open: fix in this Change`` group of the body's generated ledger."""
    text = body.replace("\r\n", "\n") if isinstance(body, str) else ""
    _, _, ledger = text.partition(f"\n{LEDGER_HEADING}\n")
    _, _, rest = f"\n{ledger}".partition(f"\n### {GROUP_OPEN_CODE}\n")
    section = rest.split("\n### ", 1)[0].split("\n## ", 1)[0]
    return _ENTRY_ID_RE.findall(section)


def _item_failures(n: int, item: Any) -> list[str]:
    if not isinstance(item, Mapping):
        return [f"inventory[{n}] must be an object with finding_ids, location, violation and fix"]
    ids = item.get("finding_ids")
    out = [] if isinstance(ids, list) and ids and not any(_blank(i) for i in ids) else \
        [f"inventory[{n}].finding_ids must be a non-empty list of finding ids"]
    return out + [f"inventory[{n}].{key} must be a non-blank string" for key in INVENTORY_FIELDS if _blank(item.get(key))]


def _inventory_failures(inventory: Any, open_code_ids: Sequence[str]) -> list[str]:
    if not isinstance(inventory, list) or not inventory:
        return ["complete_fix needs a non-empty inventory of every remaining violation"]
    out = [f for n, item in enumerate(inventory) for f in _item_failures(n, item)]
    covered = {i for item in inventory if isinstance(item, Mapping) and isinstance(item.get("finding_ids"), list)
               for i in item["finding_ids"] if isinstance(i, str)}
    missing = [i for i in open_code_ids if i not in covered]
    return out + ([f"inventory finding_ids miss open-code ledger ids: {', '.join(missing)}"] if missing else [])


def assessment_handoff_failures(metadata: Any, open_code_ids: Sequence[str]) -> list[str]:
    """Why an assessment Card's completion ``metadata`` is not a valid outcome (``[]`` when it is)."""
    meta = metadata if isinstance(metadata, Mapping) else {}
    outcome = meta.get("outcome")
    if outcome not in OUTCOMES:
        return [f"metadata.outcome must be exactly one of {', '.join(OUTCOMES)}"]
    out = [f"metadata.{key} must be a non-blank string" for key in ("why", "recommendation") if _blank(meta.get(key))]
    if outcome == "complete_fix":
        out += _inventory_failures(meta.get("inventory"), open_code_ids)
    return out


def retry_choice_failures(metadata: Any, open_code_ids: Sequence[str], choice: str) -> list[str]:
    """Why the owner cannot record ``choice`` on an assessment with this completion ``metadata`` (``[]``: can):
    a valid outcome, and for ``complete_fix`` the complete inventory whatever outcome the assessment recommended."""
    out = assessment_handoff_failures(metadata, open_code_ids)
    meta = metadata if isinstance(metadata, Mapping) else {}
    if choice == "complete_fix" and meta.get("outcome") != "complete_fix":
        out += _inventory_failures(meta.get("inventory"), open_code_ids)
    return out


# --- Rendering ---------------------------------------------------------------------------------------------------


def _shown(value: Any) -> str:
    """One holdout-scrubbed line: newlines folded to spaces, holdout text withheld."""
    text = " ".join(str(value).split())
    return WITHHELD_BARRIER if contains_holdout_reference(text) else text


def render_fix_inventory(inventory: Sequence[Mapping[str, Any]], why: str) -> str:
    """The ``## Fix Inventory`` of the one Build Card a ``complete_fix`` decision allows."""
    items = [f"- `{', '.join(_shown(i) for i in item['finding_ids'])}` at {_shown(item['location'])}: "
             f"{_shown(item['violation'])}\n  - fix: {_shown(item['fix'])}" for item in inventory]
    return (f"\n{FIX_INVENTORY_HEADING}\n"
            "The owner chose `complete_fix` after the Retry-limit assessment. Fix every item below in this Change.\n"
            f"Owner's why: {_shown(why)}\n\n" + ("\n".join(items) or "none") + "\n")


def render_assessment_card(*, header: Mapping[str, Any], builds: Sequence[tuple[str, str]], ledger: str) -> str:
    """The assessment Card body: trusted header, read-only deliverable, Information Barrier, then the full ledger.

    ``header`` carries ``full_repo``, ``repo_path``, ``workstream``, ``unit_line``, ``retries_used``,
    ``max_retries``, ``spec_path`` and ``diff_command``; ``builds`` every previous Build Card ``(id, title)``.
    """
    h = header
    previous = "".join(f"- Previous Build Card: `{cid}` ({_shown(title)})\n" for cid, title in builds)
    return (
        "## Factonio Retry Assessment Card\n"
        f"- Repository: `{h['full_repo']}` (`{h['repo_path']}`)\n"
        f"- Workstream: `{h['workstream']}`\n"
        f"{h['unit_line']}"
        f"- Retry assessment: retries {h['retries_used']} of {h['max_retries']}\n"
        f"- Specification: `{h['spec_path']}`\n"
        f"- Cumulative diff of the newest Change: `{h['diff_command']}`\n"
        f"{previous}\n"
        "## Assessment\n"
        "The Unit reached its Retry limit. Decide, read-only, exactly one outcome for the owner: `complete_fix` (one "
        "more Build can fix every remaining violation), `different_approach`, `spec_conflict` or "
        "`verification_problem`. Each previous Build Card body (`hermes kanban show <id>`) is an earlier Retry brief.\n"
        "Complete with metadata `outcome`, a non-blank `why` with its evidence, a one-paragraph `recommendation` the "
        "orchestrator puts to the owner once, and for `complete_fix` an `inventory` of every remaining violation, "
        "each `{finding_ids, location, violation, fix}`, whose `finding_ids` cover every open-code id of the ledger "
        "below.\n\n"
        "## Information Barrier\n"
        "Read only the repository, the Specification, the diff and the previous Build Cards. Do not search for or read "
        "any `holdout/` files. Change nothing: no commit, push, Change, Card or Decision Trail row.\n"
        f"{ledger}"
    )
