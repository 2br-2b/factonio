"""One delivery unit: unit-scoped attention (desktop `isAttention` / `isSupersededVerdict` /
`isSupersededBlock`), verify rounds, owner countersigns (desktop `countersign.ts`) and `build_unit`. Zero I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Container, Optional

from ...foundation.vocabulary import canonical_or_legacy
from ...trail.countersign import COUNTERSIGN_DECISION, countersign_covers
from ...verification.rounds import unit_rounds as unit_rounds
from .core import (
    ATTENTION_STATUSES,
    Card,
    OPEN_VERDICTS,
    Panels,
    UNIT_PHASES,
    barrier_str,
    can_publish,
    card_unit_key,
    chrono_key,
    compute_panels,
    is_str_in,
    key_is_merged,
    latest_card,
    local_round_landed,
    local_target_landed,
    needs_input,
    newest_row,
    norm_phase,
    num_or_zero,
    positive_int,
    pr_unit_key,
    raises_attention,
    strip_tags,
    unit_is_settled,
    unit_slug,
    verdict_tone,
)
from .evidence import UNIT_EVIDENCE, UnitEvidence, attribute, card_target_heads, round_plan
from .holds import round_checks, status_row, unit_checks, unit_gate_hold


# --- Unit-scoped attention (desktop `isAttention` / `isSupersededVerdict` / `isSupersededBlock`) --------------


def _is_superseded_in_unit(card: Card, unit_cards: Iterable[Card]) -> bool:
    """A Build of a later round than ``card`` (its linked Build, else the newest Build created no later than it, so a
    same-second Build never supersedes whatever the id order) or a strictly newer same-phase card of ``card``'s
    unit exists (panel peers never count)."""
    cards = list(unit_cards)
    panel_id = card.get("panel_id")
    mine = chrono_key(card)
    phase = norm_phase(card)
    builds = sorted((c for c in cards if norm_phase(c) == "build"), key=chrono_key)
    round_of = {str(b.get("id")): i for i, b in enumerate(builds)}
    linked = [round_of[str(p)] for p in card.get("parents") or () if str(p) in round_of]
    my_round = round_of[str(card.get("id"))] if phase == "build" and str(card.get("id")) in round_of else \
        max(linked) if linked else \
        max((j for j, b in enumerate(builds) if num_or_zero(b.get("created_at")) <= num_or_zero(card.get("created_at"))), default=-1)

    def supersedes(other: Card) -> bool:
        if other.get("id") == card.get("id") or (panel_id and other.get("panel_id") == panel_id):
            return False
        if norm_phase(other) == "build" and phase != "build":
            return round_of.get(str(other.get("id")), -1) > my_round
        return norm_phase(other) == phase and chrono_key(other) > mine

    return any(supersedes(other) for other in cards)


def is_superseded_verdict(card: Card, unit_cards: Iterable[Card]) -> bool:
    return card.get("verdict") in OPEN_VERDICTS and _is_superseded_in_unit(card, unit_cards)


def is_hard_block(card: Card) -> bool:
    status = card.get("status")
    return status == "triage" or (status == "blocked" and card.get("block_kind") != "needs_input")


def is_superseded_block(card: Card, unit_cards: Iterable[Card]) -> bool:
    return is_hard_block(card) and norm_phase(card) in UNIT_PHASES and _is_superseded_in_unit(card, unit_cards)


def _is_block_peer_slug(peer: Optional[str], mine: Optional[str], unlinked: bool) -> bool:
    if unlinked:
        return mine is not None and peer == mine
    return peer is None or mine is None or peer == mine


def _block_peers(card: Card, unit_key: str, unit_cards: Sequence[Card]) -> list[Card]:
    mine = unit_slug(card)
    unlinked = unit_key == "unlinked"
    return [other for other in unit_cards if _is_block_peer_slug(unit_slug(other), mine, unlinked)]


def _unresolved_block(card: Card, unit_key: str, unit_cards: Sequence[Card]) -> bool:
    return card.get("status") in ATTENTION_STATUSES and not is_superseded_block(
        card, _block_peers(card, unit_key, unit_cards)
    )


def _unresolved_verdict(card: Card, unit_cards: Sequence[Card], tone: str) -> bool:
    return verdict_tone(card.get("verdict")) == tone and not is_superseded_verdict(card, unit_cards)


def card_needs_attention(card: Card, unit_key: str, unit_cards: Sequence[Card], covered: Container[str] = ()) -> bool:
    """An attention-eligible card (`raises_attention`) with an unresolved block, or an unsuperseded reject /
    inconclusive verdict no countersign ``covered`` (card ids)."""
    if not raises_attention(card):
        return False
    if _unresolved_block(card, unit_key, unit_cards):
        return True
    return (is_str_in(card.get("verdict"), OPEN_VERDICTS) and str(card.get("id")) not in covered
            and not is_superseded_verdict(card, unit_cards))


def unresolved_count(cards: Sequence[Card], merged_prs: Sequence[Any], covered: Container[str]) -> int:
    by_id = {str(c.get("id")): c for c in cards}
    keyed = [(c, card_unit_key(c, by_id, merged_prs=merged_prs)) for c in cards]
    units: dict[str, list[Card]] = {}
    for card, key in keyed:
        units.setdefault(key, []).append(card)
    settled = {key: unit_is_settled(key, unit, merged_prs) for key, unit in units.items()}
    return sum(
        1 for card, key in keyed
        if not settled[key] and card_needs_attention(card, key, units[key], covered)
    )


def workstream_unresolved_attention(workstream_cards: Sequence[Card], merged_prs: Sequence[Any] = (),
                                    governing_rows: Optional[Sequence[Mapping[str, Any]]] = None,
                                    coverage_cards: Optional[Sequence[Card]] = None) -> int:
    """Cards of one workstream needing attention, each counted once; merged PR / landed local units are settled and
    verdicts covered by an owner countersign in ``governing_rows`` (`countersigned_card_ids`) are resolved.
    Coverage is decided over ``coverage_cards`` (default ``workstream_cards``): the complete workstream when
    ``workstream_cards`` is a page, so an off-page pending / failing lane still voids the countersign."""
    covered = countersigned_card_ids(workstream_cards if coverage_cards is None else coverage_cards,
                                     governing_rows, None, merged_prs)
    return unresolved_count(workstream_cards, merged_prs, covered)


class Scope:
    """One workstream's cards with lazily resolved unit keys, merge-aware (``merged=True``) or not; ``covered`` maps
    the card ids an owner countersign covers to that countersign (`countersigned_card_ids`)."""

    def __init__(self, cards: Sequence[Card], merged_prs: Sequence[Any],
                 covered: Optional[Mapping[str, Mapping[str, Any]]] = None) -> None:
        self.cards = list(cards)
        self.by_id = {str(c.get("id")): c for c in self.cards}
        self.merged_prs = tuple(merged_prs)
        self.covered: Mapping[str, Mapping[str, Any]] = covered or {}
        self._keys: dict[bool, dict[int, str]] = {}
        self._units: dict[bool, dict[str, list[Card]]] = {}
        self._settled: dict[str, bool] = {}  # merged unit key -> `unit_is_settled` (a pure function of this scope)

    def _index(self, merged: bool) -> dict[int, str]:
        if merged not in self._keys:
            prs = self.merged_prs if merged else ()
            keys = {id(c): card_unit_key(c, self.by_id, merged_prs=prs) for c in self.cards}
            units: dict[str, list[Card]] = {}
            for card in self.cards:
                units.setdefault(keys[id(card)], []).append(card)
            self._keys[merged], self._units[merged] = keys, units
        return self._keys[merged]

    def key(self, card: Card, merged: bool = True) -> str:
        return self._index(merged)[id(card)]

    def unit_cards(self, card: Card, merged: bool = True) -> list[Card]:
        key = self.key(card, merged)
        return self._units[merged][key]

    def in_merged_unit(self, card: Card) -> bool:
        key = self.key(card)
        if key not in self._settled:
            self._settled[key] = unit_is_settled(key, self.unit_cards(card), self.merged_prs)
        return self._settled[key]

    def unresolved(self, card: Card, kind: str, merged: bool = False) -> bool:
        """``kind``: ``reject`` / ``inconclusive`` (unsuperseded verdict) or ``block`` (any unresolved block) of an
        attention-eligible card (`raises_attention`)."""
        if not raises_attention(card):
            return False
        unit = self.unit_cards(card, merged)
        if kind == "block":
            return _unresolved_block(card, self.key(card, merged), unit)
        tone = "reject" if kind == "reject" else "warn"
        return str(card.get("id")) not in self.covered and _unresolved_verdict(card, unit, tone)

    def is_attention(self, card: Card, merged: bool = False) -> bool:
        return card_needs_attention(card, self.key(card, merged), self.unit_cards(card, merged), self.covered)

    def bucket(self, card: Card) -> str:
        """Desktop `statusBucket`: merged unit -> done, attention, done / superseded hard block, else active."""
        if self.in_merged_unit(card):
            return "done"
        if self.is_attention(card, True):
            return "attention"
        return "done" if card.get("status") == "done" or is_hard_block(card) else "active"


# --- One delivery unit (desktop `buildUnit`) ------------------------------------------------------------------


def _last_round_verify(cards: Sequence[Card]) -> list[Card]:
    """The verify cards of a unit's newest round."""
    rounds = unit_rounds(cards)
    return [c for c in rounds[-1] if norm_phase(c) != "build"] if rounds else []


def _active_panel_ids(verify_cards: Sequence[Card]) -> list[str]:
    out: list[str] = []
    for phase in ("verify-code", "verify-behavior"):
        newest = latest_card(c for c in verify_cards if norm_phase(c) == phase)
        if newest is not None and newest.get("panel_id") and str(newest["panel_id"]) not in out:
            out.append(str(newest["panel_id"]))
    return out


_HOLD_RANK = {"reject": 3, "inconclusive": 2, "pending": 1}


def _panel_hold(panel_ids: Sequence[str], panels: Panels) -> Optional[str]:
    hold: Optional[str] = None
    for pid in panel_ids:
        consensus = (panels.get(pid) or {}).get("consensus")
        h = None if consensus == "pass" else consensus if is_str_in(consensus, _HOLD_RANK) else "pending"
        if h and (not hold or _HOLD_RANK[h] > _HOLD_RANK[hold]):
            hold = h
    return hold


def verify_panel_hold(verify_cards: Sequence[Card], panels: Panels) -> Optional[str]:
    """The Panel hold (``reject`` > ``inconclusive`` > ``pending``; ``None`` once passed or without a Panel) of one
    round's verify Cards: the Panels of each check phase's newest lane."""
    return _panel_hold(_active_panel_ids(verify_cards), panels)


# --- Owner countersigns (desktop `countersign.ts` + `workstreams.ts` `countersignCoverage`) ---------------------


def unit_change(key: str, cards: Sequence[Card]) -> Optional[tuple[str, int | str]]:
    """``(repo, change_id)`` of a PR unit (its number) or a local unit (its branch, repo from a local target): the
    Change an owner countersign of the unit pins and revokes (`POST /countersign`)."""
    kind = key.partition(":")[0]
    if kind == "pr":
        number, repo = _unit_pr(key, cards)
        return (repo, number) if number is not None and repo else None
    if kind != "local":
        return None
    targets = [c.get("local_target") for c in cards]
    local_repo = next((r for t in targets if isinstance(t, Mapping) for r in (barrier_str(t.get("repo")),) if r), None)
    return (local_repo, key[len("local:"):]) if local_repo else None


def _round_superseded_verdicts(cards: Sequence[Card]) -> set[str]:
    """Ids of cards in one round (`RoundPlan.cards`: at most one Build) whose open verdict a strictly newer
    same-phase card in that round (outside its own Panel) supersedes, in O(len(cards))."""
    top: dict[str, tuple[tuple[float, float, str], Any]] = {}
    for c in cards:
        phase, ck = norm_phase(c), chrono_key(c)
        if phase not in top or ck > top[phase][0]:
            top[phase] = (ck, c.get("panel_id"))
    alt: dict[str, tuple[float, float, str]] = {}
    for c in cards:
        phase, ck = norm_phase(c), chrono_key(c)
        if c.get("panel_id") != top[phase][1] and (phase not in alt or ck > alt[phase]):
            alt[phase] = ck
    out: set[str] = set()
    for c in cards:
        if c.get("verdict") not in OPEN_VERDICTS:
            continue
        phase, ck, pid = norm_phase(c), chrono_key(c), c.get("panel_id")
        top_ck, top_pid = top[phase]
        other_ck = top_ck if pid is None or pid != top_pid else alt.get(phase)
        if other_ck is not None and other_ck > ck:
            out.add(str(c.get("id")))
    return out


def _failing_set(cards: Sequence[Card], panels: Panels, *, single_round: bool = False
                 ) -> Optional[tuple[list[str], Optional[str], list[Card]]]:
    """``(failing card ids, failing panel id, covered cards)`` of a unit's current round, else ``None``.

    Only a settled round has one: every current-round verify card ``done``, no pending panel and at most one
    rejecting / inconclusive panel. Failing cards are the unsuperseded reject / inconclusive verdicts outside that
    panel; the covered cards add the panel's lanes. An empty failing set is ``None``.
    """
    verify = [c for c in cards if norm_phase(c) != "build"] if single_round else _last_round_verify(cards)
    if any(c.get("status") != "done" for c in verify):
        return None
    holds = {pid: _panel_hold([pid], panels) for pid in _active_panel_ids(verify)}
    failing_panels = [pid for pid, hold in holds.items() if hold]
    if "pending" in holds.values() or len(failing_panels) > 1:
        return None
    panel = failing_panels[0] if failing_panels else None
    lanes = [c for c in cards if panel is not None and c.get("panel_id") == panel]
    superseded = _round_superseded_verdicts(cards) if single_round else None
    failing = [c for c in cards if not (panel is not None and c.get("panel_id") == panel)
               and verdict_tone(c.get("verdict")) in ("reject", "warn")
               and (str(c.get("id")) not in superseded if superseded is not None
                    else not is_superseded_verdict(c, cards))]
    if not failing and panel is None:
        return None
    return sorted(str(c.get("id")) for c in failing), panel, failing + lanes


def _matching_countersign(change: tuple[str, int | str], failing: tuple[list[str], Optional[str], list[Card]],
                          rows: Sequence[Mapping[str, Any]]) -> Optional[tuple[Mapping[str, Any], list[Card]]]:
    card_ids, panel, covered = failing
    heads = set().union(*(card_target_heads(c) for c in covered))
    if len(heads) > 1:
        return None

    def covers(row: Mapping[str, Any]) -> bool:
        ev = row.get("evidence")
        head = next(iter(heads)) if heads else ev.get("head_sha") if isinstance(ev, Mapping) else None
        return countersign_covers(row, repo=change[0], change_id=change[1], head_sha=head,
                                  failing_card_ids=card_ids, panel_id=panel)

    row = newest_row(r for r in rows if covers(r))
    return (row, covered) if row is not None else None


def _unit_countersign(key: str, cards: Sequence[Card], rows: Sequence[Mapping[str, Any]], panels: Panels
                      ) -> Optional[tuple[Mapping[str, Any], list[Card]]]:
    """The newest countersign covering the unit's current failing set (`countersign_covers`) and the cards it
    covers. A covered card's full head must equal the countersign's (two distinct heads never match)."""
    change, failing = unit_change(key, cards), _failing_set(cards, panels)
    return None if change is None or failing is None else _matching_countersign(change, failing, rows)


def _index_countersigns(rows: Sequence[Mapping[str, Any]]
                        ) -> tuple[dict[str, list[Mapping[str, Any]]], dict[str, list[Mapping[str, Any]]]]:
    by_panel: dict[str, list[Mapping[str, Any]]] = {}
    by_card: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        ev = row.get("evidence")
        if not isinstance(ev, Mapping):
            continue
        if isinstance(pid := ev.get("panel_id"), str):
            by_panel.setdefault(pid, []).append(row)
        for cid in ev.get("verify_card_ids") or ():
            if isinstance(cid, str):
                by_card.setdefault(cid, []).append(row)
    return by_panel, by_card


CountersignIndex = tuple[dict[str, list[Mapping[str, Any]]], dict[str, list[Mapping[str, Any]]]]


def index_countersigns(governing_rows: Any) -> CountersignIndex:
    """Index active built-in ``countersign_rejection`` rows once per Workstream by panel id and failing card id."""
    rows = [r for r in governing_rows or () if isinstance(r, Mapping) and r.get("decision") == COUNTERSIGN_DECISION]
    return _index_countersigns(rows) if rows else ({}, {})


def countersigned_rounds(key: str, plan: Sequence[Any], governing_rows: Any, panels: Panels, *,
                         indexed: Optional[CountersignIndex] = None) -> set[int]:
    """Indexes of earlier rounds in ``plan`` (``plan[:-1]``) whose settled failing set an owner countersign covers,
    computed in one O(cards + countersigns) pass without copying prefixes or rebuilding a shared Workstream index."""
    if len(plan) < 2:
        return set()
    by_panel_row, by_card_row = index_countersigns(governing_rows) if indexed is None else indexed
    if not by_panel_row and not by_card_row:
        return set()
    out: set[int] = set()
    change: Optional[tuple[str, int | str]] = None
    panel_lanes: dict[str, list[Card]] = {}
    for i, rnd in enumerate(plan[:-1]):
        change = change or unit_change(key, rnd.cards)
        for card in rnd.cards:
            if isinstance(pid := card.get("panel_id"), str):
                panel_lanes.setdefault(pid, []).append(card)
        if change is None or (failing := _failing_set(rnd.cards, panels, single_round=True)) is None:
            continue
        card_ids, panel, covered = failing
        if panel is not None and len(panel_lanes.get(panel, ())) > len(covered):
            covered = [c for c in covered if c.get("panel_id") != panel] + panel_lanes[panel]
        bucket = by_panel_row.get(panel, ()) if panel is not None else by_card_row.get(card_ids[0], ())
        if bucket and _matching_countersign(change, (card_ids, panel, covered), bucket) is not None:
            out.add(i)
    return out


def countersign_target(key: str, cards: Sequence[Card], panels: Panels) -> Optional[dict[str, Any]]:
    """``{repo, change_id, head_sha, verify_card_ids, panel_id}`` an owner countersign of the unit's settled failing
    round must pin (`POST /countersign`), else ``None`` (no Change, no settled failing set, or not one full head)."""
    change, failing = unit_change(key, cards), _failing_set(cards, panels)
    if change is None or failing is None:
        return None
    card_ids, panel, covered = failing
    heads = set().union(*(card_target_heads(c) for c in covered))
    if len(heads) != 1:
        return None
    return {"repo": change[0], "change_id": change[1], "head_sha": heads.pop(), "verify_card_ids": card_ids,
            "panel_id": panel}


def countersigned_card_ids(cards: Sequence[Card], governing_rows: Optional[Sequence[Mapping[str, Any]]],
                           panels: Optional[Panels], merged_prs: Sequence[Any] = ()) -> dict[str, Mapping[str, Any]]:
    """``{card id: countersign row}`` of every card whose reject / inconclusive an owner ``countersign_rejection``
    in ``governing_rows`` covers: per merge-aware delivery unit, the newest unsuperseded countersign pinned to the
    unit's repo, Change, head and exact current-round failing set (`_unit_countersign`). ``panels`` defaults to
    `compute_panels` over ``governing_rows``. The single source of the summary's Countersigned state."""
    rows = [r for r in governing_rows or () if isinstance(r, Mapping) and r.get("decision") == COUNTERSIGN_DECISION]
    if not rows:
        return {}
    cards = [c for c in cards if isinstance(c, Mapping)]
    by_id = {str(c.get("id")): c for c in cards}
    units: dict[str, list[Card]] = {}
    for card in sorted(cards, key=chrono_key):
        if norm_phase(card) in UNIT_PHASES:
            units.setdefault(card_unit_key(card, by_id, merged_prs=merged_prs), []).append(card)
    panels = compute_panels(cards, governing_rows) if panels is None else panels
    out: dict[str, Mapping[str, Any]] = {}
    for key, unit in units.items():
        found = _unit_countersign(key, unit, rows, panels)
        if found is not None:
            out.update((str(c.get("id")), found[0]) for c in found[1])
    return out


def _attention_status(scope: Scope, cards: Sequence[Card]) -> Optional[dict[str, Any]]:
    for kind, tone, badge in (("reject", "bad", "Rejected"), ("block", "bad", "Blocked"),
                              ("inconclusive", "warn", "Inconclusive")):
        if any(scope.unresolved(c, kind, merged=True) for c in cards):
            return status_row("attention", tone, badge)
    return None


def _settled_status(cards: Sequence[Card], f: Mapping[str, Any]) -> dict[str, Any]:
    if f["checks"] == "fail":
        return status_row("attention", "bad", "Blocked")
    if f["checks"] == "pending":
        return status_row("gate_wait", "warn", "Waiting on CI")
    if f["panel_hold"] in ("reject", "inconclusive"):
        return status_row("attention", "bad" if f["panel_hold"] == "reject" else "warn",
                       "Rejected" if f["panel_hold"] == "reject" else "Inconclusive")
    running = latest_card(c for c in cards if c.get("status") == "running")
    if running is not None:
        return status_row("running", "info", "Building" if norm_phase(running) == "build" else "Verifying")
    if f["checks_running"]:
        return status_row("running", "info", "Verifying")
    if f["countersigned"]:
        return status_row("countersigned", "muted", "Countersigned")
    if f["panel_hold"]:
        return status_row("queued", None, "Pending")
    return status_row("done", "ok", "Passed") if f["all_done"] and f["verified"] else status_row("queued", None, "Queued")


def _unit_status(scope: Scope, cards: Sequence[Card], f: Mapping[str, Any]) -> dict[str, Any]:
    if f["human"]:
        return status_row("human", "warn", "Ready to publish")  # the Signal Spine `spineUnit` view
    if f["merged"]:
        return status_row("merged", "muted", "Countersigned") if f["countersigned"] else status_row("merged", "ok", "Merged")
    if any(needs_input(c) for c in cards):
        return status_row("needs_input", "warn", "Needs reply")
    return _attention_status(scope, cards) or _settled_status(cards, f)


def _is_complete(status: Mapping[str, Any], f: Mapping[str, Any]) -> bool:
    if f["human"] or status["state"] in ("needs_input", "countersigned"):
        return False
    return bool(f["merged"] or (f["all_done"] and f["verified"] and not f["panel_hold"] and not f["checks"]
                                and not f["checks_running"]))


def _unit_pr(key: str, cards: Sequence[Card]) -> tuple[Optional[int], str]:
    pr = next((c["pr"] for c in cards if pr_unit_key(c) == key), None)
    return (positive_int(pr.get("number")), barrier_str(pr.get("repo")) or "") if pr else (None, "")


def _countersign_panel_id(countersign: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The Verification Panel an owner countersign covers, else ``None`` (Desktop `countersignPanelId`)."""
    ev = countersign.get("evidence") if countersign else None
    pid = ev.get("panel_id") if isinstance(ev, Mapping) else None
    return pid if isinstance(pid, str) and pid else None


def build_unit(key: str, cards: list[Card], scope: Scope, meta: Mapping[str, Any],
               panels: Panels) -> dict[str, Any]:
    """One delivery unit's status facts (``state``/``badge``/``tone``/``merged``/``is_complete`` and holds)."""
    kind = key.partition(":")[0] if ":" in key else key
    number, repo = _unit_pr(key, cards)
    merged = kind == "pr" and number is not None and key_is_merged(f"pr:{repo.lower()}#{number}", scope.merged_prs)
    merged = merged or (kind == "local" and local_round_landed(cards, scope.merged_prs))
    verify = _last_round_verify(cards)
    panel_ids = _active_panel_ids(verify)
    gates = canonical_or_legacy(meta, "mechanical_verifications", "deterministic_gates")
    branch = key[len("local:"):] if kind == "local" else None
    # A local unit's receipt is scoped to its local target's repository, like a PR unit's to its PR's.
    scoped = str((unit_change(key, cards) or ("",))[0]) if kind == "local" else repo
    evidence, plan, receipts = meta.get(UNIT_EVIDENCE), None, None
    if isinstance(evidence, UnitEvidence):  # the current round's attributed receipt decides (`evidence.attribute`)
        plan = round_plan(kind, number, branch, unit_rounds(cards), evidence.run_heads)
        receipts = attribute(plan, evidence.receipts)
    checks = round_checks(receipts) if receipts is not None else \
        unit_checks({"kind": kind, "number": number, "repo": scoped, "branch": branch, "cards": cards}, gates)
    countersign = next((scope.covered[i] for i in (str(c.get("id")) for c in cards) if i in scope.covered), None)
    facts = {
        "human": kind == "local" and not merged and any(
            can_publish(c, scope.cards, panels) and not local_target_landed(c, scope.merged_prs) for c in cards),
        "merged": merged,
        "all_done": all(scope.bucket(c) == "done" for c in cards),
        "panel_hold": None if merged or countersign else _panel_hold(panel_ids, panels),
        "checks": checks["status"] if checks and checks["blocked"] and not merged else None,
        "verified": bool(verify),
        "checks_running": bool(checks and not merged and checks["live"] and checks["status"] == "running"),
        "countersigned": countersign is not None,
    }
    status = _unit_status(scope, cards, facts)
    complete = _is_complete(status, facts)
    if status["state"] in ("done", "countersigned"):
        held = unit_gate_hold({"kind": kind, "number": number, "repo": repo, "merged": merged, "cards": cards},
                              meta.get("change_gates"))
        status, complete = (held, False) if held else (status, complete)
    title_card = next((c for c in cards if norm_phase(c) == "build"), cards[0])
    return {
        "key": key, "kind": kind, "number": number, "repo": repo,
        "title": barrier_str(strip_tags(title_card.get("title"))) or "",
        **status, "merged": merged, "is_complete": complete,
        "countersigned": countersign is not None, "countersign_id": countersign.get("id") if countersign else None,
        "covered_panel_id": _countersign_panel_id(countersign),
        "cards": cards, "panel_ids": panel_ids, "panel_hold": facts["panel_hold"], "checks": checks,
        **({"round_plan": plan, "round_receipts": receipts} if receipts is not None else {}),
    }
