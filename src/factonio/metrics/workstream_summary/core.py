"""Workstream summary core: wire helpers, delivery-unit keys, verification panels and publish eligibility
(desktop `deliveryUnitKey`, `computeWorkstreamPanels`, `publishEligibility`). Zero I/O.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime
from collections.abc import Mapping
from typing import Any, Iterable, Optional, Sequence

from ...foundation.validators import FULL_SHA_RE, validate_repo_path
from ...foundation.vocabulary import (
    INCONCLUSIVE_VERDICTS,
    REJECT_VERDICTS,
    SPECIALIST_PHASE,
    contains_holdout_reference,
    normalize_card_phase,
)


Card = Mapping[str, Any]

UNIT_PHASES = frozenset({"build", "verify-code", "verify-behavior"})
FRAMING_PHASES = frozenset({"define", "design"})
ATTENTION_STATUSES = frozenset({"blocked", "triage"})
OPEN_VERDICTS = REJECT_VERDICTS | INCONCLUSIVE_VERDICTS
EMPTY_COUNTS = {"all": 0, "active": 0, "attention": 0, "done": 0, "unresolved_attention": 0, "total_cards": 0}
MAX_NAME_CHARS = 55
MAX_HEADLINE_CHARS = 80


# --- Small wire helpers --------------------------------------------------------------------------------------


def norm_phase(card: Card) -> Any:
    """``card["phase"]`` with canonical / legacy spellings folded onto the canonical key (raw value otherwise)."""
    phase = card.get("phase")
    try:
        return normalize_card_phase(phase)
    except ValueError:
        return phase


def barrier_str(value: Any) -> Optional[str]:
    """``value`` when it is a non-blank string that does not mention holdout (desktop `barrierStr`)."""
    if isinstance(value, str) and value.strip() and not contains_holdout_reference(value):
        return value
    return None


def positive_int(value: Any) -> Optional[int]:
    return value if type(value) is int and value >= 1 else None


def low_text(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def verdict_tone(verdict: Any) -> Optional[str]:
    """Desktop `verdictTone`: ``reject`` / ``pass`` / ``warn`` (inconclusive) / ``None``."""
    v = verdict.lower() if isinstance(verdict, str) else ""
    if v in REJECT_VERDICTS:
        return "reject"
    return {"pass": "pass", "inconclusive": "warn"}.get(v)


def raises_attention(card: Card) -> bool:
    """Only Unit and Framing Cards can raise card-level Workstream Attention (an allowlist: any other phase's
    reject, inconclusive, block or triage stays visible history, never Attention)."""
    return norm_phase(card) in UNIT_PHASES or norm_phase(card) in FRAMING_PHASES


def needs_input(card: Card) -> bool:
    return card.get("status") == "blocked" and card.get("block_kind") == "needs_input"


def num_or_zero(value: Any) -> float:
    return float(value) if type(value) in (int, float) and value == value else 0.0


def chrono_key(card: Card) -> tuple[float, float, str]:
    """Card creation order (`verification.rounds.card_age_key`): a same-second tie by the board's insertion order
    (``seq``; a card without one sorts after those with one), then id."""
    seq = card.get("seq")
    return (num_or_zero(card.get("created_at")), float(seq) if type(seq) is int else math.inf, str(card.get("id")))


def repo_key(repo: Any) -> str:
    """A repository spelling folded to its canonical receipt key (``owner-repo``, lowercase; ``""`` without one)."""
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9-]+", "-", low_text(repo)))[:64]


def latest_card(cards: Iterable[Card]) -> Optional[Card]:
    return max(cards, key=chrono_key, default=None)


def ts_seconds(value: Any) -> Optional[float]:
    """Trail ``ts`` (ISO-8601 string or epoch number) as epoch seconds; ``None`` when absent or unparseable."""
    if type(value) in (int, float):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def newest_row(rows: Iterable[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    return max(rows, key=lambda d: ts_seconds(d.get("ts")) or 0.0, default=None)


def list_or_empty(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def is_str_in(value: Any, table: Any) -> bool:
    """``value in table`` for a string ``value`` only (an unhashable or non-string wire value never matches)."""
    return isinstance(value, str) and value in table


def strip_tags(title: Any) -> str:
    """``title`` without ALL leading ``[...]`` tags (desktop `stripTag`); a non-string title reads as ``""``."""
    return re.sub(r"^(?:\s*\[[^\]]+\])+\s*", "", title) if isinstance(title, str) else ""


# --- Delivery units (desktop `deliveryUnitKey`) ---------------------------------------------------------------


def pr_unit_key(card: Card) -> Optional[str]:
    pr = card.get("pr")
    if isinstance(pr, Mapping) and positive_int(pr.get("number")) is not None:
        return f"pr:{(barrier_str(pr.get('repo')) or '').strip().lower()}#{pr['number']}"
    return None


def _target_unit_key(card: Card) -> Optional[str]:
    """``pr:<repo_lower>#<n>``, else ``local:<branch>``, else ``None``."""
    pr_key = pr_unit_key(card)
    if pr_key:
        return pr_key
    local = card.get("local_target")
    branch = barrier_str(local.get("branch")) if isinstance(local, Mapping) else None
    return f"local:{branch}" if branch else None


def unit_slug(card: Card) -> Optional[str]:
    raw = barrier_str(card.get("unit"))
    return raw.strip().lower() if raw else None


def _can_inherit_parent(node: Card, parent: Card, active_unit: Optional[str]) -> bool:
    """Distinct slugs never fold; build -> build needs equal slugs, or (both unstamped) a parent with no target."""
    parent_unit = unit_slug(parent)
    if active_unit and parent_unit and active_unit != parent_unit:
        return False
    if norm_phase(node) != "build" or norm_phase(parent) != "build":
        return True
    if active_unit or parent_unit:
        return active_unit == parent_unit
    return _target_unit_key(parent) is None


def _next_unit_parent(node: Card, parents: Iterable[Any], cards_by_id: Mapping[str, Card], seen: set[str],
                      active_unit: Optional[str]) -> Optional[Card]:
    for pid in parents:
        parent = cards_by_id.get(str(pid))
        if (
            parent is not None
            and norm_phase(parent) in UNIT_PHASES
            and str(parent.get("id")) not in seen
            and _can_inherit_parent(node, parent, active_unit)
        ):
            return parent
    return None


def parse_pr_unit_key(unit_key: Optional[str]) -> Optional[tuple[str, int]]:
    """``(repo_lower, number)`` of a ``pr:<repo_lower>#<n>`` unit key, else ``None``."""
    if not isinstance(unit_key, str) or not unit_key.startswith("pr:"):
        return None
    repo, _, number = unit_key[3:].rpartition("#")
    return (repo, int(number)) if number.isdigit() and int(number) >= 1 else None


def _merged_pr_matches(entry: Any, repo: str, number: int) -> bool:
    """A ``merged_prs`` ``{number, repo}`` entry names PR ``number``; a blank repo on either side matches."""
    if not isinstance(entry, Mapping) or positive_int(entry.get("number")) != number:
        return False
    other = low_text(entry.get("repo"))
    return not repo or not other or other == repo


def merged_pr_entry(unit_key: Optional[str], merged_prs: Iterable[Any]) -> Optional[Mapping[str, Any]]:
    """The ``merged_prs`` entry settling the ``pr:<repo>#<n>`` unit key (`_merged_pr_matches`), else ``None``."""
    ref = parse_pr_unit_key(unit_key)
    return None if ref is None else next((e for e in merged_prs if _merged_pr_matches(e, *ref)), None)


def key_is_merged(unit_key: Optional[str], merged_prs: Iterable[Any]) -> bool:
    return merged_pr_entry(unit_key, merged_prs) is not None


def _landed_local_matches(entry: Any, target: Mapping[str, Any]) -> bool:
    """A landed local branch entry (``number`` ``None``) at exactly the target's branch and head; the target's repo
    and destination branch must agree when the target names them."""
    if not isinstance(entry, Mapping) or entry.get("number") is not None:
        return False
    if entry.get("change_id") != target.get("branch") or low_text(entry.get("head_sha")) != low_text(target.get("head_sha")):
        return False
    repo, base = low_text(target.get("repo")), target.get("base_branch")
    return (not repo or low_text(entry.get("repo")) == repo) and (not base or entry.get("base_branch") == base)


def _landable_local_target(card: Card) -> Optional[Mapping[str, Any]]:
    """``card``'s local branch target when it names a branch and a full head SHA, else ``None``."""
    target = card.get("local_target")
    if not isinstance(target, Mapping) or not barrier_str(target.get("branch")):
        return None
    return target if FULL_SHA_RE.fullmatch(low_text(target.get("head_sha"))) else None


def landed_local_entry(card: Card, merged_prs: Iterable[Any]) -> Optional[Mapping[str, Any]]:
    """The merged local ``land_change`` entry of ``card``'s local branch target at its exact head, else ``None``."""
    target = _landable_local_target(card)
    return None if target is None else next((e for e in merged_prs if _landed_local_matches(e, target)), None)


def local_target_landed(card: Card, merged_prs: Iterable[Any]) -> bool:
    """``card``'s local branch target already landed at its exact head (a merged local ``land_change`` row)."""
    return landed_local_entry(card, merged_prs) is not None


class LandingIndex:
    """``merged_prs`` indexed in one pass so each lookup returns exactly the entry `merged_pr_entry` /
    `landed_local_entry` would (the first matching one in list order) without rescanning the list."""

    def __init__(self, merged_prs: Iterable[Any]) -> None:
        self._prs: dict[tuple[int, str], tuple[int, Mapping[str, Any]]] = {}  # (number, repo_lower) -> first
        self._numbers: dict[int, tuple[int, Mapping[str, Any]]] = {}  # number -> first entry of any repo
        self._local: dict[tuple[str, str], list[Mapping[str, Any]]] = {}  # (branch, head_lower) -> entries
        for pos, entry in enumerate(merged_prs):
            if not isinstance(entry, Mapping):
                continue
            number, change_id = positive_int(entry.get("number")), entry.get("change_id")
            if number is not None:
                self._prs.setdefault((number, low_text(entry.get("repo"))), (pos, entry))
                self._numbers.setdefault(number, (pos, entry))
            elif isinstance(change_id, str):  # `_landed_local_matches` rechecks the rest in-bucket
                self._local.setdefault((change_id, low_text(entry.get("head_sha"))), []).append(entry)

    def pr_entry(self, unit_key: Optional[str]) -> Optional[Mapping[str, Any]]:
        """`merged_pr_entry` by lookup: a blank repo on either side matches (`_merged_pr_matches`)."""
        ref = parse_pr_unit_key(unit_key)
        if ref is None:
            return None
        repo, number = ref
        hits = [self._numbers.get(number)] if not repo else [self._prs.get((number, repo)), self._prs.get((number, ""))]
        first = min((hit for hit in hits if hit is not None), key=lambda hit: hit[0], default=None)
        return first[1] if first is not None else None

    def local_entry(self, card: Card) -> Optional[Mapping[str, Any]]:
        """`landed_local_entry` by lookup on the target's exact branch + head, then its repo / base agreement."""
        target = _landable_local_target(card)
        if target is None:
            return None
        bucket = self._local.get((target["branch"], low_text(target["head_sha"])), ())
        return next((entry for entry in bucket if _landed_local_matches(entry, target)), None)


def local_round_current(cards: Iterable[Card]) -> tuple[Optional[Card], list[Card]]:
    """``(current, later)``: a local unit's current-round card (its newest card targeting a not-yet-seen head) and
    the targetless cards after it. A late card targeting an already-seen head belongs to that earlier round."""
    current: Optional[Card] = None
    later: list[Card] = []
    heads: set[tuple[Any, Any, str]] = set()
    for card in sorted(cards, key=chrono_key):
        target = card.get("local_target")
        if not isinstance(target, Mapping):
            later.append(card)
        elif (head := (target.get("branch"), target.get("base_branch"), low_text(target.get("head_sha")))) not in heads:
            heads.add(head)
            current, later = card, []
    return current, later


def local_round_landed(cards: Iterable[Card], merged_prs: Sequence[Any]) -> bool:
    """A local unit's current round (`local_round_current`) landed at exactly its head and no newer card is in
    flight, so older landings on a kept/reused branch never settle a newer target, and a late card targeting an
    already-seen head never clears a later round's cards."""
    current, later = local_round_current(cards)
    return (current is not None and local_target_landed(current, merged_prs)
            and all(c.get("status") == "done" for c in later))


def unit_is_settled(unit_key: str, unit_cards: Iterable[Card], merged_prs: Sequence[Any]) -> bool:
    """A merged PR unit, or a local unit whose current round landed: its leftover attention is settled."""
    if unit_key.startswith("local:"):
        return local_round_landed(unit_cards, merged_prs)
    return key_is_merged(unit_key, merged_prs)


def _accept_inherited_key(node: Card, key: str, merged_prs: Sequence[Any]) -> bool:
    """Never ``unlinked``; a targetless Build never folds into an already-merged PR unit."""
    if key == "unlinked":
        return False
    return not (norm_phase(node) == "build" and key_is_merged(key, merged_prs))


def _exhausted_unit_key(node: Card) -> str:
    return f"card:{node.get('id')}" if norm_phase(node) == "build" else "unlinked"


def card_unit_key(card: Card, cards_by_id: Mapping[str, Card], *, merged_prs: Iterable[Any] = ()) -> str:
    """Delivery unit of ``card``: target key -> cycle-safe parent unit -> ``card:<id>`` (build) -> ``unlinked``.

    Iterative depth-first walk over ``parents`` with one shared ``seen`` set (no recursion limit); each hop must
    pass `_can_inherit_parent` against the first ``unit`` slug on the walk. Non-unit phases get
    ``other:<phase>`` so they never share a unit with delivery cards.
    """
    if norm_phase(card) not in UNIT_PHASES:
        return f"other:{card.get('phase')}"
    merged = tuple(merged_prs) if merged_prs else ()
    seen: set[str] = set()
    stack: list[tuple[Card, Optional[Iterable[Any]], Optional[str]]] = [(card, None, unit_slug(card))]
    resolved: Optional[str] = None
    while stack:
        node, parents, active_unit = stack[-1]
        if parents is None:
            resolved = _target_unit_key(node)
            if resolved:
                stack.pop()
                continue
            seen.add(str(node.get("id")))
            raw = node.get("parents")
            parents = iter(raw if isinstance(raw, list) else ())
            stack[-1] = (node, parents, active_unit)
        elif resolved is not None:
            if _accept_inherited_key(node, resolved, merged):
                stack.pop()
                continue
            resolved = None
        parent = _next_unit_parent(node, parents, cards_by_id, seen, active_unit)
        if parent is not None:
            stack.append((parent, None, active_unit or unit_slug(parent)))
            continue
        stack.pop()
        resolved = _exhausted_unit_key(node)
    return resolved or "unlinked"


# --- Verification panels (desktop `computeWorkstreamPanels`) --------------------------------------------------


PANEL_SEVERITY = {"reject": 3, "inconclusive": 2, "pending": 1, "pass": 0}
SPAWN_LANE_KEYS = ("verify_code_task_id", "verify_behavior_task_id", "verify_diff_task_id",
                    "verify_blackbox_task_id", "task_id")


def _lane_bucket(verdict: Any) -> Optional[str]:
    v = str(verdict if verdict is not None else "").strip().lower()
    if not v:
        return None
    return "reject" if v in REJECT_VERDICTS else "pass" if v == "pass" else "inconclusive"


def _known_vendor(value: Any) -> Optional[str]:
    v = str(value or "").strip().lower()
    return v if v and v not in ("unknown", "none") else None


def _bucket_lanes(lanes: Sequence[Card]) -> tuple[dict[str, list[Card]], list[str], bool]:
    buckets: dict[str, list[Card]] = {"pass": [], "reject": [], "inconclusive": [], "pending": []}
    vendors: list[str] = []
    incomplete = False
    for lane in lanes:
        vendor = _known_vendor(lane.get("panel_vendor"))
        if vendor and vendor not in vendors:
            vendors.append(vendor)
        bucket = _lane_bucket(lane.get("verdict"))
        complete = lane.get("status") == "done" and bucket is not None
        incomplete = incomplete or not complete
        buckets[bucket if bucket is not None and (complete or bucket != "pass") else "pending"].append(lane)
    return buckets, vendors, incomplete


def _live_consensus(buckets: Mapping[str, list[Card]], incomplete: bool, lanes: int, vendors: int) -> str:
    if buckets["reject"]:
        return "reject"
    if buckets["inconclusive"]:
        return "inconclusive"
    if incomplete:
        return "pending"
    return "pass" if lanes >= 2 and vendors >= 2 else "inconclusive"


def _lane_id(lane: Any) -> Optional[str]:
    if isinstance(lane, list):
        lane = lane[0] if lane else None
    elif isinstance(lane, Mapping):
        lane = lane.get("task_id") if lane.get("task_id") is not None else lane.get("id")
    return None if lane is None or lane == "" else str(lane)


def _lane_ids(value: Any) -> list[str]:
    return [i for i in (_lane_id(x) for x in value) if i] if isinstance(value, list) else []


def _lane_count(value: Any) -> int:
    return positive_int(value) or 0


def _spawn_lanes(ev: Mapping[str, Any], ids: set[str]) -> int:
    for lane in list_or_empty(ev.get("panel_lanes")):
        if isinstance(lane, Mapping):
            ids.update(str(lane[k]) for k in SPAWN_LANE_KEYS if lane.get(k))
    ids.update(_lane_ids(ev.get("expected_lane_ids")) + _lane_ids(ev.get("lanes")))
    return _lane_count(ev.get("expected_lane_count"))


def _expected_lanes(spawn_rows: Sequence[Mapping[str, Any]], row: Optional[Mapping[str, Any]]
                    ) -> tuple[set[str], int, Optional[set[str]]]:
    ids: set[str] = set()
    count = max((_spawn_lanes(d["evidence"], ids) for d in spawn_rows), default=0)
    recorded: Optional[set[str]] = None
    if row is not None:
        ev = row["evidence"]
        own = _lane_ids(ev.get("lanes")) + _lane_ids(ev.get("lane_fingerprint"))
        recorded = set(own) or None
        ids.update(own + _lane_ids(ev.get("expected_lane_ids")) + _lane_ids(ev.get("missing_lane_ids")))
        count = max(count, _lane_count(ev.get("expected_lane_count")), _lane_count(ev.get("lane_count")))
    return ids, max(count, len(ids)), recorded


def _combined_consensus(live: str, recorded: Optional[str], stale: bool) -> str:
    consensus = "pending" if live == "pass" and (not recorded or stale) else live
    return recorded if recorded and PANEL_SEVERITY[recorded] > PANEL_SEVERITY[consensus] else consensus


def dissent_lead(buckets: Mapping[str, list[Card]]) -> Optional[str]:
    worst = "reject" if buckets["reject"] else "inconclusive"
    others = [b for b in ("pass", "reject", "inconclusive") if b != worst and buckets[b]]
    if not buckets[worst] or not others:
        return None

    def names(lanes: list[Card]) -> str:
        return ", ".join(dict.fromkeys(str(lane.get("panel_vendor") or "unknown") for lane in lanes))

    return f"{names(buckets[worst])} {worst} vs " + ", ".join(f"{names(buckets[b])} {b}" for b in others)


def _panel_row(rows: Sequence[Mapping[str, Any]], panel_id: str) -> Optional[Mapping[str, Any]]:
    return newest_row(d for d in rows if d["evidence"].get("panel_id") == panel_id)


def _build_panel(panel_id: str, lanes: list[Card], consensus_rows: Sequence[Mapping[str, Any]],
                 spawn_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    lanes = sorted(lanes, key=chrono_key)
    buckets, vendors, incomplete = _bucket_lanes(lanes)
    live = _live_consensus(buckets, incomplete, len(lanes), len(vendors))
    row = _panel_row(consensus_rows, panel_id)
    result = row.get("result") if row is not None else None
    recorded = result if is_str_in(result, PANEL_SEVERITY) and result != "pending" else None
    expected, count, recorded_ids = _expected_lanes(
        [d for d in spawn_rows if str(d["evidence"].get("panel_id") or "") == panel_id], row)
    live_ids = {str(lane.get("id")) for lane in lanes}
    stale = recorded == "pass" and recorded_ids is not None and recorded_ids != live_ids
    consensus = _combined_consensus(live, recorded, stale)
    short = bool(expected - live_ids) or count > len(lanes)
    decided = [b for b in ("pass", "reject", "inconclusive") if buckets[b]]
    disagree = len(decided) > 1 or bool(row is not None and row["evidence"].get("has_disagreement"))
    summary = row["evidence"].get("disagreement_summary") if row is not None else None
    lead = (str(summary) if summary else dissent_lead(buckets)) if disagree else None
    return {"id": panel_id, "consensus": "inconclusive" if short and consensus != "reject" else consensus,
            "has_disagreement": disagree, "dissent_lead": lead, "expected_lanes": max(count, len(lanes)),
            "decided_lanes": len(lanes) - len(buckets["pending"]),
            "created_at": max((num_or_zero(lane.get("created_at")) for lane in lanes), default=0.0)}


Panels = dict[str, dict[str, Any]]


def compute_panels(cards: Sequence[Card], trail_rows: Optional[Sequence[Mapping[str, Any]]]) -> Panels:
    """``{panel_id: {id, consensus, has_disagreement, dissent_lead, expected_lanes, decided_lanes, created_at}}``
    newest panel first, from the panel lanes and the `trail.db` ``verify_panel_consensus`` / ``spawn_verify`` rows
    (``expected_lanes``: the larger of the spawned and the present lanes; ``decided_lanes``: the lanes outside the
    pending bucket, the ones consensus counts)."""
    groups: dict[str, list[Card]] = {}
    for card in cards:
        if card.get("panel_id"):
            groups.setdefault(str(card["panel_id"]), []).append(card)
    rows = [d for d in trail_rows or () if isinstance(d, Mapping) and isinstance(d.get("evidence"), Mapping)]
    consensus = [d for d in rows if d.get("decision") == "verify_panel_consensus" and not d.get("is_superseded")]
    spawn = [d for d in rows if d.get("decision") == "spawn_verify"]
    built = [_build_panel(pid, lanes, consensus, spawn) for pid, lanes in groups.items()]
    built.sort(key=lambda p: (p["created_at"], p["id"]), reverse=True)
    return {p["id"]: p for p in built}


# --- Local publish eligibility (desktop `publishEligibility`) -------------------------------------------------


def _is_verify(card: Card) -> bool:
    return norm_phase(card) in ("verify-code", "verify-behavior")


def is_repo_path(repo: str) -> bool:
    try:
        validate_repo_path(repo)
    except ValueError:
        return False
    return True


def publish_target(card: Card) -> Optional[tuple[str, str, str]]:
    """``(repo, branch, head_sha)`` of an unpublished local Build target with a known repo, else ``None``."""
    target = card.get("local_target")
    if not isinstance(target, Mapping) or card.get("pr") or _is_verify(card) or norm_phase(card) == SPECIALIST_PHASE:
        return None
    branch, sha, repo = barrier_str(target.get("branch")), low_text(target.get("head_sha")), barrier_str(target.get("repo"))
    if not branch or not FULL_SHA_RE.fullmatch(sha) or not repo or not is_repo_path(repo):
        return None
    return repo, branch, sha


def _is_local_lane(card: Card, repo: str, branch: str, sha: str) -> bool:
    lt = card.get("local_target")
    if not isinstance(lt, Mapping) or not _is_verify(card):
        return False
    lane_repo = low_text(lt.get("repo"))
    return lt.get("branch") == branch and low_text(lt.get("head_sha")) == sha and (not lane_repo or lane_repo == low_text(repo))


def _standard_verified(standard: Sequence[Card]) -> bool:
    def passed(phase: str) -> bool:
        return any(norm_phase(c) == phase and c.get("status") == "done" and verdict_tone(c.get("verdict")) == "pass"
                   for c in standard)

    clean = all(c.get("status") == "done" and verdict_tone(c.get("verdict")) == "pass" for c in standard)
    return passed("verify-code") and passed("verify-behavior") and clean


def _newer_build_on_branch(card: Card, repo: str, branch: str, cards: Sequence[Card]) -> bool:
    """A chronologically newer Build card targets the same ``(repo, branch)`` (repo case-insensitive), whether it
    moved to a newer head or was promoted to its Change: ``card`` is an obsolete round of that branch."""
    mine, repo = chrono_key(card), low_text(repo)
    for other in cards:
        lt = other.get("local_target")
        if (norm_phase(other) == "build" and isinstance(lt, Mapping) and lt.get("branch") == branch
                and low_text(lt.get("repo")) == repo and chrono_key(other) > mine):
            return True
    return False


def can_publish(card: Card, cards: Sequence[Card], panels: Panels) -> bool:
    """The newest local Build target of its ``(repo, branch)``, verified at exactly its head (standard lanes pass,
    or its panel passed)."""
    target = publish_target(card)
    if target is not None and _newer_build_on_branch(card, target[0], target[1], cards):
        return False
    lanes = [c for c in cards if target is not None and _is_local_lane(c, *target)]
    if not lanes:
        return False
    standard = [c for c in lanes if not c.get("panel_id")]
    if any(verdict_tone(c.get("verdict")) in ("reject", "warn") for c in standard):
        return False
    panel_ids = {str(c["panel_id"]) for c in lanes if c.get("panel_id")}
    if panel_ids:
        newest = next((p for pid, p in panels.items() if pid in panel_ids), None)
        return newest is not None and newest["consensus"] == "pass"
    return _standard_verified(standard)


_ASCII_CONTROLS_TO_SPACE = {cp: " " for cp in (*range(0x20), 0x7F)}


def clip_line(value: Any, limit: int) -> Optional[str]:
    """One collapsed line of raw text: whitespace folded, barrier-checked, ellipsized past ``limit`` code points."""
    if not isinstance(value, str) or contains_holdout_reference(value):
        return None
    if value.isascii():  # every ASCII whitespace or control character is a C0 control, DEL or the space itself
        folded = value if value.isprintable() else value.translate(_ASCII_CONTROLS_TO_SPACE)
    else:
        folded = "".join(" " if ch.isspace() or unicodedata.category(ch)[0] == "C" else ch for ch in value)
    s = (re.sub(" +", " ", folded) if "  " in folded else folded).strip()
    return f"{s[:limit - 1].rstrip()}…" if len(s) > limit else s or None
