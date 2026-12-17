"""One Unit's round plan and the Mechanical Verification receipt each round's Build window attributes. Zero I/O.

`round_plan` decides, once per round (`unit_rounds`), what every later fold reads: the validated Build creation that
opens its window, the exact repository and target its receipts must name, the heads it proves (superseded Cards and
its Build's earlier runs included), its one governing head and its governing check Cards (`active_checks`).
`attribute` then assigns each scoped receipt of a `ReceiptIndex` to the round whose window holds it, oldest first in
trail order, and picks each round's governing receipt at its governing head; the current round compares that
recording with the live run at the same head (`live_progress.merge_live_gates` precedence). Missing or ambiguous
scope, window or head attributes nothing: no receipt is borrowed between repositories, targets, revisions or rounds.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple, Optional

from ...foundation.validators import FULL_SHA_RE
from .core import Card, low_text, norm_phase, positive_int, repo_key, ts_seconds

BUILTIN_CHECKS: tuple[str, ...] = ("verify-code", "verify-behavior")
Target = tuple[str, str, Any]  # (canonical repo key, target_mode, pr_number | branch)
UNIT_EVIDENCE = "unit_evidence"  # the private `meta` key `build_unit` reads a `UnitEvidence` under


class ReceiptIndex(NamedTuple):
    """A workstream's receipts by `Target`: recorded ones in trail order (each non-null ``decision_id`` once, its
    newest copy) and live runs."""

    recorded: Mapping[Target, Sequence[Mapping[str, Any]]]
    live: Mapping[Target, Sequence[Mapping[str, Any]]]


class UnitEvidence(NamedTuple):
    """What `build_unit` attributes a Unit's rounds from: its workstream's `ReceiptIndex` and each Card's run heads."""

    receipts: ReceiptIndex
    run_heads: Mapping[str, frozenset[str]]  # card id -> every full head its kanban runs recorded


def receipt_target(receipt: Mapping[str, Any]) -> Optional[Target]:
    """The `Target` a receipt names; ``None`` without a repository or a valid PR number / branch."""
    repo, mode = repo_key(receipt.get("repo_slug") or receipt.get("repo")), receipt.get("target_mode")
    if not repo:
        return None
    if mode == "pr":
        number = positive_int(receipt.get("pr_number"))
        return (repo, "pr", number) if number is not None and receipt.get("pr_number") == number else None
    branch = receipt.get("branch")
    return (repo, "local", branch) if mode == "local" and isinstance(branch, str) and branch else None


def receipt_index(receipts: Iterable[Any]) -> ReceiptIndex:
    """`ReceiptIndex` of ``receipts`` (oldest first, live runs anywhere among them)."""
    recorded: dict[Target, list[Mapping[str, Any]]] = {}
    live: dict[Target, list[Mapping[str, Any]]] = {}
    seen: set[str] = set()
    for receipt in reversed([r for r in receipts if isinstance(r, Mapping)]):
        target, did = receipt_target(receipt), receipt.get("decision_id")
        if target is None or (isinstance(did, str) and did in seen):
            continue
        if isinstance(did, str):
            seen.add(did)
        (live if receipt.get("live") is True else recorded).setdefault(target, []).append(receipt)
    return ReceiptIndex({k: v[::-1] for k, v in recorded.items()}, {k: v[::-1] for k, v in live.items()})


EMPTY_EVIDENCE = UnitEvidence(ReceiptIndex({}, {}), {})


def attributable(by_ws: Mapping[Any, Sequence[Card]], runs: Mapping[str, Sequence[Mapping[str, Any]]]
                 ) -> Callable[[str, Mapping[str, Any], Any], bool]:
    """Whether a workstream's receipt (its evidence and ``ts``) could be attributed to any of its rounds (`attribute`):
    at a head its Cards or runs record, recorded no earlier than its first Build; a reader summarizes no other."""
    scope: dict[str, tuple[set[str], float]] = {}
    for ws, cards in by_ws.items():
        heads = set().union(*(card_target_heads(c) for c in cards), *(
            {r["head_sha"] for r in runs.get(str(c.get("id")), ()) if isinstance(r.get("head_sha"), str)} for c in cards))
        starts = [_start(c) for c in cards if norm_phase(c) == "build"]
        scope[str(ws)] = heads, min((s for s in starts if s is not None), default=math.inf)

    def keep(ws: str, evidence: Mapping[str, Any], ts: Any) -> bool:
        heads, since = scope.get(ws, (set(), math.inf))
        at = ts_seconds(ts)
        return str(evidence.get("head_sha") or "").lower() in heads and at is not None and at >= since
    return keep


# --- one round plan -------------------------------------------------------------------------------------------


def superseded_ids(rnd: Sequence[Card]) -> frozenset[str]:
    """Ids of the round's non-Panel built-in check Cards replaced by a later non-Panel Card of the same check in the
    same round (``rnd`` in `unit_rounds` order); Panel lanes never replace or are replaced."""
    later: set[str] = set()
    out: set[str] = set()
    for card in reversed(rnd):
        phase = norm_phase(card)
        if phase in BUILTIN_CHECKS and not card.get("panel_id"):
            if phase in later:
                out.add(str(card.get("id")))
            later.add(str(phase))
    return frozenset(out)


def active_checks(rnd: Sequence[Card]) -> tuple[Card, ...]:
    """The round's governing check Cards: of each built-in check its newest Card, with every lane of its Panel when
    it is a Panel lane, and every other non-Build Card. A replaced Card or an earlier Panel's lane never governs."""
    newest = {norm_phase(c): c for c in rnd if norm_phase(c) in BUILTIN_CHECKS}
    out = []
    for card in rnd:
        top = newest.get(norm_phase(card))
        if norm_phase(card) != "build" and (top is None or card is top or (
                bool(top.get("panel_id")) and card.get("panel_id") == top.get("panel_id"))):
            out.append(card)
    return tuple(out)


def card_target_heads(card: Card) -> set[str]:
    """The lowercase full head SHAs ``card``'s ``pr`` / ``local_target`` name (abbreviated or absent heads: none)."""
    heads = set()
    for field in ("pr", "local_target"):
        ref = card.get(field)
        head = low_text(ref.get("head_sha")) if isinstance(ref, Mapping) else ""
        if FULL_SHA_RE.fullmatch(head):
            heads.add(head)
    return heads


def _start(build: Optional[Card]) -> Optional[float]:
    """A Build's creation (epoch seconds) when it is a finite positive number, else ``None`` (no window)."""
    at = build.get("created_at") if build is not None else None
    return float(at) if isinstance(at, (int, float)) and type(at) is not bool and math.isfinite(at) and at > 0 \
        else None


def _round_target_base(kind: str, number: Optional[int], branch: Optional[str], sources: Sequence[Card]
                       ) -> tuple[Optional[Target], Optional[str]]:
    """``(target, base)`` from the round's governing ``sources``: one matching repository gives ``target``, one
    non-blank ``base_branch`` gives ``base``, conflicting bases give ``""`` (never treated as unknown ``None``)."""
    field, mode, want = ("pr", "pr", number) if kind == "pr" else ("local_target", "local", branch)
    repos, bases = set(), set()
    for card in sources:
        ref = card.get(field)
        if isinstance(ref, Mapping) and ref.get("number" if mode == "pr" else "branch") == want:
            repos.add(repo_key(ref.get("repo")))
            if isinstance(base := ref.get("base_branch"), str) and base.strip():
                bases.add(base.strip())
    target = (repos.pop(), mode, want) if want is not None and len(repos) == 1 and "" not in repos else None
    base = bases.pop() if len(bases) == 1 else "" if len(bases) > 1 else None
    return target, base


class RoundPlan(NamedTuple):
    cards: tuple[Card, ...]  # the round in `unit_rounds` order, Build first
    build: Optional[Card]
    start: Optional[float]  # validated Build creation: its window opens here and closes at the next known one
    target: Optional[Target]
    heads: frozenset[str]  # every head the round proves: its Cards' and its Build's earlier runs'
    proven: frozenset[str]  # the heads its governing sources prove: its Build's (runs too) and its active checks'
    head: Optional[str]  # its one exact governing head: Build + active checks (none or several: ``None``)
    superseded: frozenset[str]
    active: tuple[Card, ...]
    base: Optional[str] = None  # one governing base_branch, "" on conflicting bases, else None


def round_plan(kind: str, number: Optional[int], branch: Optional[str], rounds: Sequence[Sequence[Card]],
               run_heads: Mapping[str, frozenset[str]]) -> tuple[RoundPlan, ...]:
    """The `RoundPlan` of each of a Unit's ``rounds`` (oldest first)."""
    out = []
    for rnd in rounds:
        build = rnd[0] if rnd and norm_phase(rnd[0]) == "build" else None
        active = active_checks(rnd)
        sources = ([build] if build is not None else []) + list(active)
        ran = run_heads.get(str(build.get("id")), frozenset()) if build is not None else frozenset()
        governing = set().union(*(card_target_heads(c) for c in sources))
        target, base = _round_target_base(kind, number, branch, sources)
        out.append(RoundPlan(tuple(rnd), build, _start(build), target,
                             frozenset(ran.union(*(card_target_heads(c) for c in rnd))), frozenset(governing | ran),
                             governing.pop() if len(governing) == 1 else None, superseded_ids(rnd), active, base))
    return tuple(out)


# --- receipts per round ---------------------------------------------------------------------------------------


class RoundReceipts(NamedTuple):
    governing: Optional[Mapping[str, Any]]  # the round's governing receipt (the current round's may be live)
    earlier: tuple[Mapping[str, Any], ...]  # the distinct executions it replaced, oldest first


def _windows(plans: Sequence[RoundPlan]) -> tuple[list[float], list[int]]:
    """The known Build starts ascending and the round each opens (a later known start closes the window)."""
    known = sorted((p.start, i) for i, p in enumerate(plans) if p.start is not None)
    return [s for s, _ in known], [i for _, i in known]


def _bucket(plans: Sequence[RoundPlan], index: ReceiptIndex) -> list[list[Mapping[str, Any]]]:
    """Each round's recorded receipts in trail order: of its target, inside its window, at one of its heads."""
    starts, owner = _windows(plans)
    out: list[list[Mapping[str, Any]]] = [[] for _ in plans]
    for target in {p.target for p in plans if p.target is not None and p.start is not None}:
        for receipt in index.recorded.get(target, ()):
            at = ts_seconds(receipt.get("ts"))
            slot = bisect_right(starts, at) - 1 if at is not None else -1
            plan = plans[owner[slot]] if slot >= 0 else None
            if plan is not None and plan.target == target and str(receipt.get("head_sha") or "").lower() in plan.heads:
                out[owner[slot]].append(receipt)
    return out


def _live(plan: RoundPlan, index: ReceiptIndex) -> Optional[tuple[float, Mapping[str, Any]]]:
    """``(start, entry)`` of the newest live run of the current round's target at its governing head."""
    best: Optional[tuple[float, Mapping[str, Any]]] = None
    for entry in index.live.get(plan.target, ()) if plan.target is not None and plan.start is not None else ():
        at = ts_seconds(entry.get("started_at"))
        if at is not None and plan.start is not None and at >= plan.start and str(entry.get("head_sha") or "").lower() == plan.head \
                and (best is None or at >= best[0]):
            best = (at, entry)
    return best


def attribute(plans: Sequence[RoundPlan], index: ReceiptIndex) -> tuple[RoundReceipts, ...]:
    """Each round's `RoundReceipts`: its newest recorded receipt at its governing head and every distinct one before
    it in trail order; the current round's live run at that head replaces that recording (and every one recorded no
    later than its start) when it started no earlier, like `merge_live_gates`."""
    out = []
    for i, (plan, found) in enumerate(zip(plans, _bucket(plans, index), strict=True)):
        at = max((j for j, r in enumerate(found) if plan.head and str(r.get("head_sha")).lower() == plan.head),
                 default=None)
        live = _live(plan, index) if i == len(plans) - 1 else None
        recorded_at = ts_seconds(found[at].get("ts")) if at is not None else None
        if live is not None and (recorded_at is None or live[0] >= recorded_at):
            earlier = [r for r in found if (ts_seconds(r.get("ts")) or math.inf) <= live[0]]
            out.append(RoundReceipts(live[1], tuple(earlier)))
        else:
            out.append(RoundReceipts(found[at] if at is not None else None, tuple(found[:at] if at else ())))
    return tuple(out)
