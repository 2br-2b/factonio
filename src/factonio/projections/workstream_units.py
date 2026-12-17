"""`/v2` workstream unit detail (pure): `WorkstreamFacts`, stage flow, Merge Gate / checks / rounds / panel / Change
views of one delivery unit. Zero I/O: unit states, holds and panels come from `metrics.workstream_summary`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property
from collections.abc import Mapping, Set as AbstractSet
from typing import Any, Optional, Sequence

from ..foundation.validators import FULL_SHA_RE
from ..foundation.vocabulary import HOLDOUT_REDACTED, canonical_or_legacy, duration_or_none
from ..metrics.workstream_summary import (
    PANEL_SEVERITY,
    LandingIndex,
    change_lifecycle,
    chrono_key,
    local_round_current,
    norm_phase,
    strip_tags,
    ts_seconds,
    unit_head,
    unit_rounds,
    verdict_tone,
)
from ..metrics.workstream_summary.core import low_text
from ..metrics.workstream_summary.evidence import (
    EMPTY_EVIDENCE, RoundPlan, UnitEvidence, active_checks, receipt_index, round_plan,
)
from ..verification.land_gate import SPECIALIST_CLEAR_STATES
from ..verification.panel import summarize_unit_retries
from . import taxonomy
from .served import TITLE_MAX_CHARS, served_text


Card = Mapping[str, Any]
Policy = tuple[str, Optional[str], Optional[str]]  # (effective merge_policy, merge_method, registered repo slug)


UNIT_STAGES: tuple[tuple[str, str], ...] = taxonomy.STAGES[1:]  # build .. merge_gate (Define/Design is framing)


_CARD_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


# Fail-closed verdict fold of one phase in one round: reject > inconclusive > any other non-pass verdict > pass.
_VERDICT_SEVERITY: dict[Optional[str], int] = {"reject": 3, "warn": 2, None: 1, "pass": 0}
CARD_STAGE = {"running": "running", "done": "pass", "blocked": "fail", "triage": "fail"}
CHECK_STAGE = {"pass": "pass", "fail": "fail", "pending": "pending", "skipped": "skipped", "running": "running",
                "queued": "running"}


# --- pure helpers ---------------------------------------------------------------------------------------------


def epoch_ms(seconds: Any) -> Optional[int]:
    """Epoch seconds (a finite positive number or an ISO-8601 string) as integer epoch milliseconds."""
    value = ts_seconds(value=seconds) if not isinstance(seconds, bool) else None
    return int(value * 1000) if value is not None and 0 < value < 1e13 else None


def safe_card_id(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _CARD_ID_RE.fullmatch(value) else None


def workstream_title(workstream: str, name: Any, start_why: Any, cards: Sequence[Card],
                     roots: Sequence[str] = ()) -> str:
    """Never a truncated slug: the ready `summaries.db` name, else the ``start_workstream`` ``why`` first line, else
    the earliest Define card title without its ``[tag]`` prefix, else the slug (served whole up to 200 chars)."""
    why = start_why.strip().splitlines()[0] if isinstance(start_why, str) and start_why.strip() else None
    defines = sorted((c for c in cards if norm_phase(c) == "define"), key=chrono_key)
    define = strip_tags(defines[0].get("title")) if defines else None
    for candidate in (name, why, define):
        title = served_text(candidate, TITLE_MAX_CHARS, roots)
        if title:
            return title
    return workstream


def vendor_of(card: Card, roots: Sequence[str] = ()) -> dict[str, Optional[str]]:
    """``{vendor, model_short}``: the card's server-inferred vendor (`config.infer_model_vendor`, panel stamp first)
    and its model id after the last ``/``."""
    model = card.get("model")
    short = model.strip().rsplit("/", 1)[-1] if isinstance(model, str) else None
    return {"vendor": served_text(card.get("vendor"), 40, roots), "model_short": served_text(short, 80, roots)}


def _epoch(value: Any) -> Optional[float]:
    return float(value) if type(value) in (int, float) and 0 < value < 1e11 else None


def run_seconds(run: Mapping[str, Any]) -> Optional[int]:
    """The floored execution span of one ended kanban run; ``None`` for an open, reversed or malformed span."""
    started, ended = _epoch(run.get("started_at")), _epoch(run.get("ended_at"))
    return int(ended - started) if started is not None and ended is not None and ended >= started else None


Attempt = tuple[Optional[int], Optional[int]]  # (started_ms, ended_ms) of a card's current attempt
QUEUED = frozenset({"todo", "ready", "scheduled"})


def current_attempt(runs: Sequence[tuple[Any, Any]], status: Any) -> Attempt:
    """``(started_ms, ended_ms)`` of a card's current attempt: its newest ``(started_at, ended_at)`` run only, so an
    earlier attempt of a restarted card and the queue gap before the run never count. A queued card (``todo`` /
    ``ready`` / ``scheduled``) has none yet; a running card's newest run must be open, any other card's closed and
    not before its start. Anything else is unavailable ``(None, None)``, never an earlier run or the card's age."""
    if status in QUEUED or not runs:
        return None, None
    start, end = _epoch(runs[-1][0]), _epoch(runs[-1][1])
    if start is None or (status == "running") != (end is None) or (end is not None and end < start):
        return None, None
    return int(start * 1000), None if end is None else int(end * 1000)


def card_attempts(cards: Sequence[Card], runs: Mapping[str, Sequence[tuple[Any, Any]]]) -> dict[str, Attempt]:
    """Each card's `current_attempt` from its kanban runs (oldest first), keyed by card id."""
    return {str(c.get("id")): current_attempt(runs.get(str(c.get("id")), ()), c.get("status")) for c in cards}


def attempt_timer(attempt: Attempt) -> tuple[Optional[int], Optional[int]]:
    """``(active_seconds, anchor_epoch_ms)`` of one current attempt: its floored span once it ended, ``0`` and its
    start while it runs (clients add ``now - anchor``), ``(None, None)`` without one."""
    started, ended = attempt
    if started is None:
        return None, None
    return ((ended - started) // 1000, None) if ended is not None else (0, started)


def attempts_span(cards: Sequence[Card], attempts: Mapping[str, Attempt], running: bool
                  ) -> tuple[Optional[int], Optional[int]]:
    """``(started_ms, ended_ms)`` of ``cards``' current attempts: the earliest start, and the latest end once nothing
    runs and every card has an ended attempt (else ``None``: never a partial span)."""
    spans = [attempts.get(str(c.get("id")), (None, None)) for c in cards]
    ends = [end for _, end in spans]
    ended = max(e for e in ends if e is not None) if ends and not running and None not in ends else None
    return min((s for s, _ in spans if s is not None), default=None), ended


def current_iteration(cards: Sequence[Card], attempts: Mapping[str, Attempt]) -> list[Card]:
    """A round's cards of its Build's current execution: the Build and every lane whose current attempt did not start
    before the Build's, so a same-Card Build restart drops the checks that ran before it. A queued Build has not
    started its iteration (only queued lanes stay); a round without a Build or a recorded Build start keeps every
    card, and a lane without a recorded start stays, so missing evidence stays unavailable downstream."""
    build = next((c for c in cards if norm_phase(c) == "build"), None)
    if build is None:
        return list(cards)
    if build.get("status") in QUEUED:
        return [c for c in cards if c.get("status") in QUEUED]
    started = attempts.get(str(build.get("id")), (None, None))[0]
    if started is None:
        return list(cards)
    starts = {str(c.get("id")): attempts.get(str(c.get("id")), (None, None))[0] for c in cards}
    return [c for c in cards if c is build or (s := starts[str(c.get("id"))]) is None or s >= started]


def round_clock(cards: Sequence[Card], attempts: Mapping[str, Attempt]) -> tuple[Optional[int], list[int]]:
    """``(active_seconds, live_anchors_ms)`` summed over ``cards``' current attempts; a queued card has not run yet
    and adds a known nothing. Unavailable ``(None, [])`` once any other card lacks its recorded current attempt, so
    missing evidence never reads as a measured zero or lets a partial sum undercount."""
    timers = [attempt_timer(attempts.get(str(c.get("id")), (None, None))) for c in cards if c.get("status") not in QUEUED]
    if any(active is None for active, _ in timers):
        return None, []
    return sum(active or 0 for active, _ in timers), sorted(a for _, a in timers if a is not None)


# --- unit detail ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkstreamFacts:
    """Everything `project_workstream` reads, already loaded (no I/O in the core)."""

    workstream: str
    cards: list[dict[str, Any]]
    meta: Mapping[str, Any]
    arenas: list[Mapping[str, Any]] = field(default_factory=list)
    start_why: Optional[str] = None
    attempts: Mapping[str, Attempt] = field(default_factory=dict)  # card id -> its `current_attempt`
    merge_policy: str = "ask"  # these 3: the `Policy` of the workstream repository (``meta["repo"]``)
    merge_method: Optional[str] = None
    registered_repo: Optional[str] = None  # registry slug of the workstream repository
    changes: Mapping[tuple[str, int], Mapping[str, Any]] = field(default_factory=dict)
    version: str = "k0"
    repo_policies: Mapping[str, Policy] = field(default_factory=dict)  # lowercase unit repo -> its `Policy`
    host_roots: tuple[str, ...] = ()  # absolute host prefixes no served text may contain
    block_reasons: Mapping[str, Any] = field(default_factory=dict)  # card id -> `intervention_reads.load_blocks` fact
    audit: Sequence[Mapping[str, Any]] = ()  # this workstream's open `trail --audit` rows (`ledger.flagged_on`)
    gate_targets: Sequence[Mapping[str, Any]] = ()  # `metrics.open_gate_targets` of the workstream's remote Changes
    human_decisions: Optional[int] = None  # `ledger.human_counts_on` of the workstream (``None``: no trail store)
    specialist_reviews: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # `specialists.with_reviews`
    runs: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)  # card id -> kanban runs, oldest first
    receipts: Sequence[Mapping[str, Any]] = ()  # every active recorded receipt (oldest first) and live run of it

    @cached_property
    def evidence(self) -> UnitEvidence:
        """The `UnitEvidence` every Unit attributes its rounds from (``receipts``, else the ``meta`` receipts)."""
        receipts = self.receipts or canonical_or_legacy(self.meta, "mechanical_verifications", "deterministic_gates") or ()
        heads = {cid: frozenset(r["head_sha"] for r in runs if isinstance(r.get("head_sha"), str))
                 for cid, runs in self.runs.items()}
        return UnitEvidence(receipt_index(receipts), heads)

    @cached_property
    def budgets(self) -> dict[str, Mapping[str, Any]]:
        """Each counted Build Card's stamped Unit retry entry (``meta["units"]``: `summarize_unit_retries` over every
        card, archived ones included; else over ``cards``), indexed once by card id."""
        units = self.meta.get("units")
        if not isinstance(units, Mapping):
            units = summarize_unit_retries(sorted(self.cards, key=chrono_key), self.runs)["by_unit"]
        return {str(cid): entry for entry in units.values() if isinstance(entry, Mapping)
                for cid in entry.get("card_ids") or ()}

    @cached_property
    def landings(self) -> LandingIndex:
        """``meta["merged_prs"]`` indexed once per projection, so each unit's `merged_ms` is a lookup."""
        merged = self.meta.get("merged_prs")
        return LandingIndex(merged if isinstance(merged, (list, tuple)) else ())


def stage_row(stage: str, label: str, status: str, started: Optional[int] = None,
           ended: Optional[int] = None) -> dict[str, Any]:
    """One `StageV2`; a pair whose end precedes its start is served as both ``None`` (never a negative span)."""
    if started is not None and ended is not None and ended < started:
        started = ended = None
    return {"stage": stage, "label": label, "status": status, "started_ms": started, "ended_ms": ended}


def _build_stage(cards: Sequence[Card], attempts: Mapping[str, Attempt]) -> tuple[str, Optional[int], Optional[int]]:
    """The newest Build's status, timed by its current attempt only (never an earlier round or the queue gap)."""
    builds = [c for c in cards if norm_phase(c) == "build"]
    if not builds:
        return "pending", None, None
    status = CARD_STAGE.get(str(builds[-1].get("status")), "pending")
    return (status, *attempts_span(builds[-1:], attempts, status == "running"))


def fold_verify(verify: Sequence[Card], tones: AbstractSet[Optional[str]], hold: Any = None) -> str:
    """The fail-closed AI Verification fold of check Cards and their governing verdict ``tones`` (``hold``: a Panel
    hold): ``running`` while any runs, then ``fail`` > ``warn``; ``pass`` once every Card is done and nothing holds,
    else ``pending``."""
    if any(c.get("status") == "running" for c in verify):
        return "running"
    if hold == "reject" or "reject" in tones or any(CARD_STAGE.get(str(c.get("status"))) == "fail" for c in verify):
        return "fail"
    if hold == "inconclusive" or "warn" in tones:
        return "warn"
    return "pass" if all(c.get("status") == "done" for c in verify) and not hold else "pending"


def unit_plan(unit: Mapping[str, Any], rounds: Optional[Sequence[Sequence[Card]]] = None) -> tuple[RoundPlan, ...]:
    """The Unit's `evidence.round_plan` (as `build_unit` decided it), else planned from ``rounds`` without evidence."""
    plan = unit.get("round_plan")
    if plan is not None:
        return tuple(plan)
    key = str(unit.get("key") or "")
    rounds = unit_rounds(sorted(unit["cards"], key=chrono_key)) if rounds is None else rounds
    branch = key[len("local:"):] if key.startswith("local:") else None
    return round_plan(str(unit.get("kind") or ""), unit.get("number"), branch, rounds, EMPTY_EVIDENCE.run_heads)


def ai_status(active: Sequence[Card], hold: Any, countersigned: bool) -> str:
    """AI Verification of one round's governing checks (`evidence.active_checks`) under its Panel ``hold``; an owner
    countersign covering the round reads ``warn`` once nothing runs."""
    status = fold_verify(active, {verdict_tone(c.get("verdict")) for c in active}, hold)
    return "warn" if countersigned and status != "running" else status


def _ai_stage(unit: Mapping[str, Any], plan: Sequence[RoundPlan], attempts: Mapping[str, Attempt]
              ) -> tuple[str, Optional[int], Optional[int]]:
    """The newest round's `ai_status`, timed by the current attempts of its governing checks in the
    `current_iteration`."""
    verify = plan[-1].active if plan else ()
    if not verify:
        return ("skipped" if unit["merged"] else "pending"), None, None
    status = ai_status(verify, unit["panel_hold"], unit["countersigned"])
    active_ids = {id(a) for a in verify}
    timed = [c for c in current_iteration(plan[-1].cards, attempts) if id(c) in active_ids]
    return (status, *attempts_span(timed, attempts, status == "running"))


def _gate_stage(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]]) -> str:
    if unit["merged"]:
        return "pass"
    fresh = gate is not None and not gate["stale"]
    if fresh and gate is not None and gate["snapshot"].get("ok") is True and gate["ci"] == "fail":
        return "fail"
    if specialist_hold(unit):  # a required specialist hold shows with or without a fresh snapshot
        return "warn"
    if gate is None or gate["stale"]:
        return "pending"
    if gate["snapshot"].get("ok") is not True:
        return "warn"
    if gate["ci"] in ("running", "pending"):
        return "running"
    return "pending"  # green but unmerged: the fourth dot passes only once the Change merged


def specialist_hold(unit: Mapping[str, Any]) -> bool:
    """An unmerged Unit whose served specialist review does not clear landing (`land_gate.SPECIALIST_CLEAR_STATES`;
    an unknown state holds, fail closed)."""
    review = unit.get("specialist_review")
    return not unit["merged"] and isinstance(review, Mapping) and review.get("state") not in SPECIALIST_CLEAR_STATES


def gate_green(gate: Optional[Mapping[str, Any]]) -> bool:
    """A stored Merge Gate snapshot pinned to the unit's current head that the forge reports ready to merge."""
    return (gate is not None and not gate["stale"] and gate["snapshot"].get("ok") is True
            and gate["ci"] in ("pass", "none") and gate["snapshot"].get("ready_to_merge") is True)


def mv_receipt(unit: Mapping[str, Any]) -> Mapping[str, Any]:
    """The governing Mechanical Verification receipt of the unit (`unit_checks` ``receipt``), ``{}`` when none."""
    return _mapping(_mapping(unit["checks"]).get("receipt"))


def _mv_times(receipt: Mapping[str, Any]) -> tuple[Optional[int], Optional[int]]:
    """``(started_ms, ended_ms)`` of a recorded receipt: its recorded time, minus its wall ``duration_s`` when that is
    a finite number >= 0 shorter than ``ended`` in milliseconds (a huge ``1e308`` leaves ``started_ms`` ``None``);
    a live progress entry is not a recorded receipt (both ``None``)."""
    ended = None if receipt.get("live") is True else epoch_ms(receipt.get("ts"))
    duration = duration_or_none(receipt.get("duration_s"))
    if ended is None or duration is None or duration * 1000 >= ended:
        return None, ended
    return ended - round(duration * 1000), ended


def _gate_ended(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]], status: str) -> Optional[int]:
    """The Merge Gate snapshot time once the gate settled (``pass`` / ``fail``) or the unit merged, else ``None``."""
    settled = status in ("pass", "fail") or unit["merged"]
    return epoch_ms(_mapping(gate["snapshot"]).get("checked_at")) if gate is not None and settled else None


def stage_flow(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]],
               attempts: Optional[Mapping[str, Attempt]] = None,
               rounds: Optional[Sequence[Sequence[Card]]] = None) -> list[dict[str, Any]]:
    """The unit's 4 stages (`taxonomy.STAGES` after Define/Design) with a `STAGE_STATES` status each; Build and AI
    Verification are timed by the current attempts (``attempts``) of their newest round's cards, Mechanical
    Verification by its receipt and the Merge Gate from the end of AI Verification to its settled snapshot
    (``rounds``: the unit's `unit_rounds`, when already computed)."""
    attempts = attempts or {}
    cards = sorted(unit["cards"], key=chrono_key)
    checks = unit["checks"]
    mechanical = ("skipped" if unit["merged"] else "pending") if checks is None else \
        CHECK_STAGE.get(str(checks.get("status")), "pending")
    (build, b_label), (mv, mv_label), (ai_stage, ai_label), (mg, mg_label) = UNIT_STAGES
    ai, ai_started, ai_ended = _ai_stage(unit, unit_plan(unit, rounds), attempts)
    gate_status = _gate_stage(unit, gate)
    return [
        stage_row(build, b_label, *_build_stage(cards, attempts)),
        stage_row(mv, mv_label, mechanical, *_mv_times(mv_receipt(unit))),
        stage_row(ai_stage, ai_label, ai, ai_started, ai_ended),
        stage_row(mg, mg_label, gate_status, ai_ended, _gate_ended(unit, gate, gate_status)),
    ]


def featured_stage(flow: Sequence[Mapping[str, Any]]) -> str:
    """The stage a unit is shown at: the first ``running`` stage, else the first ``fail``, else the first ``warn``,
    else the furthest stage that is neither ``pending`` nor ``skipped``, else ``build``."""
    for status in ("running", "fail", "warn"):
        hit = next((s["stage"] for s in flow if s["status"] == status), None)
        if hit is not None:
            return str(hit)
    reached = [s["stage"] for s in flow if s["status"] not in ("pending", "skipped")]
    return str(reached[-1]) if reached else "build"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


_CI_CELL = {"pass": ("ok", "Passed"), "none": ("ok", "No checks"), "fail": ("bad", "Rejected"),
            "running": ("info", "Running"), "pending": ("info", "Running")}


def gate_cells(snap: Mapping[str, Any], ci: str) -> list[dict[str, Optional[str]]]:
    """The CI, Reviews and Branch cells of a Merge Gate snapshot: a tone ``state`` and a ``value`` word each."""
    reviews, branch = _mapping(snap.get("reviews")), _mapping(snap.get("branch"))
    ci_tone, ci_word = _CI_CELL.get(ci, ("warn", None))
    review_tone, review_word = ("ok", "Approved") if reviews.get("clear_confirmed") is True else \
        ("warn", "Pending") if reviews.get("review_decision") == "REVIEW_REQUIRED" else \
        ("bad", "Changes requested") if reviews.get("approved") is False else ("warn", "Pending")
    branch_tone, branch_word = ("bad", "Conflicts") if branch.get("conflicts") is True else \
        ("warn", "Behind") if branch.get("behind") is True else \
        ("ok", "Up to date") if branch.get("mergeable") is True else ("muted", None)
    return [{"key": "ci", "label": "CI", "state": ci_tone, "value": ci_word},
            {"key": "reviews", "label": "Reviews", "state": review_tone, "value": review_word},
            {"key": "branch", "label": "Branch", "state": branch_tone, "value": branch_word}]


def merge_gate_view(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]], method: Optional[str]
                    ) -> Optional[dict[str, Any]]:
    """The served ``merge_gate``: a merged Unit always reads the settled ``pass`` view (its pinned snapshot's cells,
    else none); an open Unit reads its stored snapshot, else ``None``."""
    if unit["merged"]:
        if gate is None:
            return {"state": "pass", "method": method, "head_sha": unit_head(unit["cards"]), "cells": [],
                    "snapshot_ms": None, "stale": False}
        return {"state": "pass", "method": method, "head_sha": gate["head_sha"],
                "cells": gate_cells(gate["snapshot"], gate["ci"]),
                "snapshot_ms": epoch_ms(gate["snapshot"].get("checked_at")), "stale": False}
    if gate is None:
        return None
    snap = gate["snapshot"]
    return {"state": _gate_stage(unit, gate), "method": method, "head_sha": gate["head_sha"],
            "cells": gate_cells(snap, gate["ci"]), "snapshot_ms": epoch_ms(snap.get("checked_at")),
            "stale": gate["stale"] is True}


_URL_MAX_CHARS = 2048


def _https_url(value: Any, roots: Sequence[str]) -> Optional[str]:
    """A forge-reported ``https:`` link served whole (never clipped, never another scheme), else ``None``."""
    ok = isinstance(value, str) and value.startswith("https://") and len(value) <= _URL_MAX_CHARS
    return value if ok and served_text(value, _URL_MAX_CHARS, roots) == value else None


def _formal_rows(receipt: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The receipt's formal outcome as one ``Formal`` row, only when it records one."""
    status = receipt.get("formal_spec")
    if not isinstance(status, str) or not status:
        return []
    return [{"name": "Formal", "status": status,
             "duration_s": _mapping(receipt.get("check_group_durations")).get("formal")}]


def checks_view(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]] = None, roots: Sequence[str] = ()
                ) -> list[dict[str, Any]]:
    """``harness`` rows (path-free hook names and statuses) of the one repo-scoped, retry-filtered Mechanical
    Verification receipt the unit's stage was decided from (`unit_checks` ``receipt``), its ``formal`` outcome row,
    then ``ci`` rows of the forge checks in the unit's Merge Gate snapshot when it is pinned to the unit's current
    head (never a stale one). Each row carries its wall ``duration_seconds``; a CI row its forge ``https:`` link.
    shortcut: ``repro_command`` stays ``None`` because neither the public receipt nor a snapshot this projection
    reads carries hook commands; serve it once one does."""
    receipt = mv_receipt(unit)
    ci = _mapping(_mapping(gate["snapshot"]).get("ci")).get("checks") or () if gate and not gate["stale"] else ()
    rows = []
    for group, items in (("harness", receipt.get("hooks") or ()), ("formal", _formal_rows(receipt)), ("ci", ci)):
        for item in map(_mapping, items if isinstance(items, (list, tuple)) else ()):
            name = served_text(item.get("name"), 120, roots)
            if name:
                rows.append({"group": group, "name": name, "repro_command": None,
                             "url": _https_url(item.get("url"), roots) if group == "ci" else None,
                             "duration_seconds": duration_or_none(item.get("duration_s")),
                             "state": CHECK_STAGE.get(str(item.get("status")), "pending")})
    return rows


def card_view(card: Card, attempts: Mapping[str, Attempt], roots: Sequence[str] = ()) -> dict[str, Any]:
    """One `CardV2`; its timer is its current attempt only (`attempt_timer`)."""
    cid = safe_card_id(card.get("id")) or "unknown"
    active, anchor = attempt_timer(attempts.get(cid, (None, None)))
    return {
        "id": cid, "phase": served_text(norm_phase(card), 40, roots),
        "title": served_text(strip_tags(card.get("title")), roots=roots) or cid,
        "status": served_text(card.get("status"), 40, roots) or "unknown",
        "verdict": served_text(card.get("verdict"), 40, roots), **vendor_of(card, roots), "active_seconds": active,
        "anchor_epoch_ms": anchor, "panel_id": safe_card_id(card.get("panel_id")),
    }


def round_verdicts(rnd: Sequence[Card], roots: Sequence[str] = ()) -> dict[str, str]:
    """``{verify phase: verdict}`` of one round (`unit_rounds` order), folded fail-closed per phase (`_VERDICT_SEVERITY`;
    the newest wins a tie) over its governing checks (`evidence.active_checks`: never a replaced Card or an earlier
    Panel's lane, and a running replacement has no verdict yet): a passing lane never hides a rejecting or
    inconclusive lane of the same phase."""
    out: dict[str, tuple[int, str]] = {}
    for card in active_checks(rnd):
        verdict = served_text(card.get("verdict"), 40, roots)
        phase = str(norm_phase(card))
        if not verdict:
            continue
        severity = _VERDICT_SEVERITY[verdict_tone(verdict)]
        if severity >= out.get(phase, (-1, ""))[0]:
            out[phase] = (severity, verdict)
    return {phase: verdict for phase, (_, verdict) in out.items()}


def rounds_view(cards: Sequence[Card], attempts: Mapping[str, Attempt], roots: Sequence[str] = (),
                rounds: Optional[Sequence[Sequence[Card]]] = None) -> list[dict[str, Any]]:
    """Every round oldest first with its cards, fail-closed verdict per verify phase and integer wall duration; each
    round's verdicts fold only its own cards (a same-round rerun supersedes, a later round never erases them)."""
    out = []
    for index, rnd in enumerate(unit_rounds(cards) if rounds is None else rounds, start=1):
        started = min((m for c in rnd if (m := epoch_ms(c.get("created_at")))), default=None)
        ends = [epoch_ms(c.get("completed_at")) if c.get("status") == "done" else None for c in rnd]
        ended = max(e for e in ends if e is not None) if ends and all(ends) else None
        out.append({"index": index, "started_ms": started, "ended_ms": ended,
                    "duration_seconds": (ended - started) // 1000 if started and ended and ended >= started else None,
                    "verdicts": round_verdicts(rnd, roots),
                    "cards": [card_view(c, attempts, roots) for c in rnd]})
    return out


def _panel_rank(panel: Mapping[str, Any]) -> int:
    """`PANEL_SEVERITY` of a panel's consensus; an unknown consensus ranks as ``inconclusive`` (fail closed)."""
    return PANEL_SEVERITY.get(str(panel.get("consensus")), PANEL_SEVERITY["inconclusive"])


def served_panel_id(unit: Mapping[str, Any], panels: Mapping[str, Mapping[str, Any]]) -> Optional[str]:
    """The id of the panel `panel_view` serves (the most severe active one), else ``None``."""
    known = [p for p in unit["panel_ids"] if p in panels and safe_card_id(p)]
    return max(known, key=lambda p: _panel_rank(panels[p]), default=None)


def panel_view(unit: Mapping[str, Any], panels: Mapping[str, Mapping[str, Any]], roots: Sequence[str] = ()
               ) -> Optional[dict[str, Any]]:
    """The unit's most severe active panel (reject > inconclusive > pending > pass; the first listed on a tie)."""
    pid = served_panel_id(unit, panels)
    if pid is None:
        return None
    panel = panels[pid]
    lanes = [c for c in unit["cards"] if c.get("panel_id") == pid]
    expected = max(int(panel.get("expected_lanes", 0)), len(lanes))
    return {"id": pid, "consensus": str(panel["consensus"]), "has_disagreement": panel["has_disagreement"] is True,
            "dissent_lead": served_text(panel.get("dissent_lead"), roots=roots), "expected_lanes": expected,
            "decided_lanes": min(int(panel.get("decided_lanes", 0)), expected),
            "lanes": [{"card_id": safe_card_id(c.get("id")) or "unknown", "phase": served_text(norm_phase(c), 40, roots),
                       "status": served_text(c.get("status"), 40, roots) or "unknown",
                       "verdict": served_text(c.get("verdict"), 40, roots), **vendor_of(c, roots)} for c in lanes]}


def merged_ms(unit: Mapping[str, Any], landings: LandingIndex, current: Optional[Card] = None) -> Optional[int]:
    """Epoch ms of the recorded landing (``ts``) of the `merged_prs_from_trail` entry settling ``unit`` (a PR by its
    repository + Change number through that reader's cross-workstream, alias-aware correlation; a local branch by
    the exact head of its ``current`` round card, `local_round_current`), looked up in ``landings``, else ``None``:
    never inferred."""
    if unit["kind"] == "pr":
        hit = landings.pr_entry(f"pr:{str(unit['repo']).lower()}#{unit['number']}")
    else:
        hit = landings.local_entry(current) if current is not None else None
    return epoch_ms(hit.get("ts")) if hit is not None else None


def _round_head(current: Optional[Card]) -> Optional[str]:
    """The full head SHA a local unit's current round card (`local_round_current`) targets, else ``None``."""
    head = low_text(current["local_target"].get("head_sha")) if current is not None else ""
    return head if FULL_SHA_RE.fullmatch(head) else None


def has_change(unit: Mapping[str, Any]) -> bool:
    """Whether `change_view` serves a Change for ``unit``: a numbered PR unit or a local unit with a branch."""
    if unit["kind"] == "pr":
        return unit["number"] is not None
    return unit["kind"] == "local" and bool(str(unit["key"])[len("local:"):].strip())


def change_view(unit: Mapping[str, Any], facts: WorkstreamFacts) -> Optional[dict[str, Any]]:
    """``{forge, change_id, url, head_sha, state, merged_ms}`` of a PR unit (forge / URL from the registry) or a
    local unit's branch; ``state`` is its `change_lifecycle`, ``merged_ms`` its recorded landing (`merged_ms`). A
    local unit's head and landing are both its current round's (`local_round_current`); a withheld branch name is
    served as `HOLDOUT_REDACTED`, never dropping the Change its merge truth rests on."""
    if not has_change(unit):
        return None
    state = change_lifecycle(unit, facts.meta.get("change_gates"))
    if unit["kind"] == "pr":
        hit = facts.changes.get((str(unit["repo"]).lower(), unit["number"])) or {}
        return {"forge": hit.get("forge"), "change_id": unit["number"], "url": hit.get("url"),
                "head_sha": unit_head(unit["cards"]), "state": state,
                "merged_ms": merged_ms(unit, facts.landings) if state == "merged" else None}
    raw = str(unit["key"])[len("local:"):]
    current, _ = local_round_current(unit["cards"])
    return {"forge": "local", "change_id": served_text(raw, 200, facts.host_roots) or HOLDOUT_REDACTED, "url": None,
            "head_sha": _round_head(current), "state": state,
            "merged_ms": merged_ms(unit, facts.landings, current) if state == "merged" else None}


def lifecycle_unit(unit: Mapping[str, Any], facts: WorkstreamFacts) -> Mapping[str, Any]:
    """``unit`` with ``merged`` as its Change's resolved lifecycle: the Trail fold, or merged on the forge outside
    Factonio (its stored Merge Gate snapshot, `change_lifecycle`); never merged without a servable Change
    (`has_change`, fail closed). The one resolution both its specialist review request and its detail read."""
    if not unit["merged"] and change_lifecycle(unit, facts.meta.get("change_gates")) == "merged":
        unit = {**unit, "merged": True}
    if unit["merged"] and not has_change(unit):
        unit = {**unit, "merged": False}
    return unit


def settled_cards(units: Sequence[Mapping[str, Any]], snapshots: Any) -> set[int]:
    """``id()`` of every card of a Unit whose Change is settled by its resolved lifecycle (`change_lifecycle`): the
    Trail fold, or merged on the forge outside Factonio. A Trail-merged Unit that `lifecycle_unit` serves non-merged
    for lack of a servable Change stays settled here: that downgrade only withholds the merged claim."""
    return {id(c) for u in units if change_lifecycle(u, snapshots) == "merged" for c in u["cards"]}


# --- served unit truth: Merge Gate state, word and activity (`UnitSummaryV2` / `UnitDetailV2`) ----------------

MERGE_STATE_LABELS: dict[str, str] = dict(taxonomy.MERGE_STATES)
UNIT_BADGES: tuple[str, ...] = ("Queued", "Building", "Verifying", "Rejected", "Inconclusive", "Blocked", "Needs reply",
                                "Ready to publish", "Checking", "Held", "Ready to merge", "Merged", "Closed")
UNIT_ACTIVITIES: tuple[str, ...] = ("needs_you", "attention", "running", "waiting", "queued", "merged", "closed")
_KEPT_BADGES = frozenset(UNIT_BADGES[:8])  # served as `build_unit` decided them; every other word is remapped
_BADGE_TONES = {"Merged": "ok", "Closed": "muted", "Checking": "info", "Held": "warn", "Ready to merge": "info",
                "Verifying": "info"}
_STATE_ACTIVITY = {"attention": "attention", "running": "running", "gate_wait": "running", "queued": "queued"}
_ACTIVITY_RANK = {"needs_you": 0, "attention": 1, "running": 1, "waiting": 1, "queued": 2, "merged": 4, "closed": 4}


def merge_state(unit: Mapping[str, Any], gate: Optional[Mapping[str, Any]], ai_status: str, landable: bool,
                has_change: bool) -> str:
    """The unit's `taxonomy.MERGE_STATES` code, first match: ``merged`` (its Change landed); ``not_started`` (no
    Change or no Merge Gate snapshot); ``held`` while the governing AI Verification (``ai_status``) is not ``pass``
    and no owner countersign covers it, whatever the forge reports; ``checking`` (CI running / pending or a stale
    snapshot); ``held`` when the forge reports it not ``landable`` (`land_block_reason` under ``ask``); ``ready``."""
    if unit["merged"]:
        return "merged"
    if not has_change or gate is None:
        return "not_started"
    if ai_status != "pass" and not unit["countersigned"]:
        return "held"
    if gate["stale"] or gate["ci"] in ("running", "pending"):
        return "checking"
    return "ready" if landable else "held"


def unit_word(badge: Any, tone: Optional[str], state: str, change_state: Optional[str]) -> tuple[str, Optional[str]]:
    """``(badge, tone)`` in the closed `UNIT_BADGES` vocabulary for a unit at Merge Gate ``state`` (`merge_state`):
    ``Merged`` (the only ``ok`` tone) once merged, ``Closed`` for a closed unmerged Change, a pending panel reads
    ``Verifying``, and any other word outside the kept ones (``Passed``, ``Countersigned``, ``Waiting on CI``, ...)
    reads the Merge Gate state's label, else ``Verifying`` before the Merge Gate started."""
    if state == "merged":
        word = "Merged"
    elif change_state == "closed":
        word = "Closed"
    elif badge in _KEPT_BADGES:
        word = str(badge)
    elif badge != "Pending" and state in ("checking", "held", "ready"):
        word = MERGE_STATE_LABELS[state]
    else:
        word = "Verifying"
    return word, _BADGE_TONES.get(word, None if tone == "ok" else tone)


def unit_activity(unit: Mapping[str, Any]) -> str:
    """The served unit's coarse `UNIT_ACTIVITIES` code: ``merged``, ``needs_you`` (a needs-you ``need``, a
    publishable or needs-input unit), then the live unit ``state`` (``attention``, ``running`` for running or waiting
    on CI, ``queued``) over a ``closed`` unmerged Change, else ``waiting`` (verified or countersigned, not merged)."""
    if unit["merge_state"] == "merged":
        return "merged"
    if unit["need"] is not None or unit["state"] in ("human", "needs_input"):
        return "needs_you"
    if live := _STATE_ACTIVITY.get(str(unit["state"])):
        return live
    return "closed" if (unit["change"] or {}).get("state") == "closed" else "waiting"


def activity_rank(unit: Mapping[str, Any]) -> int:
    """The served Unit's priority group by its final ``activity``: needs you, then active (attention, running,
    waiting), queued, any unrecognized code, then done (merged, closed); a stable sort keeps order within a group."""
    activity = unit.get("activity")
    return _ACTIVITY_RANK.get(activity, 3) if isinstance(activity, str) else 3
