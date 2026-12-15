"""Collapsed workstream projection: state, attention subtitle, completion duration, pre-PR fallback name
and the public sidebar row (desktop `workstreams.ts`, `summaries.ts`, `sidebar.ts`). Zero I/O.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from collections.abc import Mapping
from typing import Any, Iterable, Optional, Sequence, Union

from ...foundation.validators import WORKSTREAM_RE
from ...foundation.vocabulary import canonical_or_legacy, contains_holdout_reference
from .core import (
    Card,
    MAX_HEADLINE_CHARS,
    MAX_NAME_CHARS,
    Panels,
    UNIT_PHASES,
    barrier_str,
    can_publish,
    chrono_key,
    clip_line,
    compute_panels,
    is_repo_path,
    is_str_in,
    latest_card,
    list_or_empty,
    local_target_landed,
    low_text,
    needs_input,
    norm_phase,
    num_or_zero,
    positive_int,
    strip_tags as strip_tags,
    verdict_tone,
)
from .units import Scope, build_unit, countersigned_card_ids, is_hard_block, unresolved_count


# --- Workstream projection ------------------------------------------------------------------------------------


def _shared_step(scope: Scope, cards: Sequence[Card]) -> Optional[str]:
    last = latest_card(cards)
    if last is None:
        return None
    if scope.is_attention(last):
        return "attention"
    if last.get("status") == "running":
        return "running"
    return "done" if last.get("status") == "done" else "queued"


_APPROVE_DESIGN = frozenset({"approve_design", "design_approved"})
_DESIGN_DECISIONS = _APPROVE_DESIGN | {"request_design_revision", "design_revision_requested"}


def design_awaiting(card: Card, cards: Sequence[Card], trail_rows: Optional[Sequence[Mapping[str, Any]]]) -> bool:
    """Desktop `designApprovalState(...) === 'awaiting'` (``trail_rows`` ``None``: trail unknown, never awaiting)."""
    if trail_rows is None or card.get("phase") != "design" or card.get("arena_role") == "candidate":
        return False
    if card.get("status") not in ("done", "review"):
        return False
    if any(
        isinstance(d, Mapping) and not d.get("is_superseded") and low_text(d.get("decision")) in _DESIGN_DECISIONS
        and (d.get("card_id") == card.get("id") or (not d.get("card_id") and low_text(d.get("phase")) == "design"))
        for d in trail_rows
    ):
        return False
    created = num_or_zero(card.get("created_at"))
    return not any(norm_phase(c) == "build" and num_or_zero(c.get("created_at")) >= created and c.get("id") != card.get("id")
                   for c in cards)


def _framing(scope: Scope, shared: Sequence[Card], has_units: bool,
             trail_rows: Optional[Sequence[Mapping[str, Any]]]) -> dict[str, Optional[str]]:
    design_cards = [c for c in shared if c.get("phase") == "design"]
    define = _shared_step(scope, [c for c in shared if c.get("phase") == "define"])
    if not design_cards:
        return {"define": define, "design": "skipped" if has_units and define else None}
    awaiting = any(design_awaiting(c, scope.cards, trail_rows) for c in design_cards)
    return {"define": define, "design": "awaiting" if awaiting else _shared_step(scope, design_cards)}


def _ws_state(scope: Scope) -> str:
    buckets = {scope.bucket(c) for c in scope.cards}
    return "attention" if "attention" in buckets else "active" if "active" in buckets else "completed"


def _unit_hold(unit: Mapping[str, Any]) -> Optional[str]:
    if unit["merged"]:
        return None
    checks = unit["checks"]
    return unit["panel_hold"] or (checks["status"] if checks and checks["blocked"] else None)


def initiative_state(state: str, units: Sequence[Mapping[str, Any]]) -> str:
    """Desktop `initiativeState`: an all-done workstream stays open while a unit is held or unfinished."""
    if state != "completed":
        return state
    holds = [h for h in (_unit_hold(u) for u in units) if h]
    if any(h != "pending" for h in holds) or any(u["state"] in ("attention", "needs_input") for u in units):
        return "attention"
    live = any(not u["merged"] and (u["checks"] or {}).get("live") is True for u in units)
    unfinished = any(not u["is_complete"] and u["state"] != "human" for u in units)
    return "active" if holds or live or unfinished else state


def _human_badge(scope: Scope, publishable: bool, awaiting: bool) -> Optional[str]:
    if any(needs_input(c) and not scope.in_merged_unit(c) for c in scope.cards):
        return "Needs reply"
    return "Ready to publish" if publishable else "Approve design" if awaiting else None


def _shared_attention(scope: Scope, shared: Sequence[Card]) -> Optional[str]:
    for kind in ("reject", "block", "inconclusive"):
        if any(scope.unresolved(c, kind) for c in shared):
            return kind
    return None


def _repo_gate_merged(gate: Mapping[str, Any], merged_prs: Sequence[Any]) -> bool:
    number = positive_int(gate.get("pr_number"))
    repo = gate.get("repo_slug") or gate.get("repo")

    def same_repo(other: Any) -> bool:
        if not other or not repo or not isinstance(other, str) or not isinstance(repo, str):
            return True
        return re.sub(r"[^a-z0-9]+", "-", low_text(other)) == re.sub(r"[^a-z0-9]+", "-", low_text(repo))

    return number is not None and any(
        isinstance(e, Mapping) and e.get("number") == number and same_repo(e.get("repo")) for e in merged_prs)


def has_live_checks(meta: Mapping[str, Any]) -> bool:
    """A running live Mechanical Verification run on a PR that is not merged yet (desktop `hasLiveChecks`)."""
    gates = canonical_or_legacy(meta, "mechanical_verifications", "deterministic_gates")
    merged = list_or_empty(meta.get("merged_prs"))
    return any(isinstance(g, Mapping) and g.get("live") is True and g.get("status") == "running"
               and not _repo_gate_merged(g, merged) for g in list_or_empty(gates))


# --- Collapsed attention subtitle (desktop `collapsedWorkstreamAttentionSubtitle`) ----------------------------


def served_line(value: Any, limit: int) -> Optional[str]:
    """A served summary string: trimmed, non-blank, one line, at most ``limit`` code points, barrier-clean."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or len(s) > limit or contains_holdout_reference(s):
        return None
    if any(ch != " " and unicodedata.category(ch)[0] in "CZ" for ch in s):
        return None
    return s


def _attention_line(value: Any) -> Optional[str]:
    """The headline of a ready ``{headline, detail}`` summary, else ``None``."""
    if not isinstance(value, Mapping):
        return None
    headline = served_line(value.get("headline"), MAX_HEADLINE_CHARS)
    return headline if headline and served_line(value.get("detail"), 320) else None


def _token(value: Any) -> Optional[str]:
    s = value.strip() if isinstance(value, str) else ""
    return s if s and not any(ch.isspace() or unicodedata.category(ch)[0] == "C" for ch in s) else None


def _meta_map(meta: Mapping[str, Any], field: str) -> Mapping[str, Any]:
    value = meta.get(field)
    return value if isinstance(value, Mapping) else {}


def _open_panels(unit: Mapping[str, Any], panels: Panels) -> list[dict[str, Any]]:
    """The unit's active governing panels (newest first) that still disagree, reject or are inconclusive, minus
    the panel its owner countersign covers (settled: it never leads attention)."""
    return [p for pid, p in panels.items() if pid in unit["panel_ids"] and pid != unit["covered_panel_id"]
            and (p["has_disagreement"] or p["consensus"] in ("reject", "inconclusive"))]


def _gate_summary(unit: Mapping[str, Any], meta: Mapping[str, Any]) -> Any:
    repo = _token(unit["repo"])
    if unit["kind"] != "pr" or unit["merged"] or not repo or not unit["number"]:
        return None
    return _meta_map(meta, "gate_summaries").get(f"{repo.lower()}#{unit['number']}")


def _subtitle_sources(units: Sequence[Mapping[str, Any]], meta: Mapping[str, Any], panels: Panels
                      ) -> tuple[list[Any], list[Any]]:
    """Ready panel then Merge Gate summaries, and dissent then Mechanical Verification leads, of attention units."""
    attention = [u for u in units if u["state"] in ("attention", "needs_input")]
    panel_map = _meta_map(meta, "panel_summaries")
    summaries = [panel_map.get(p["id"]) for u in attention for p in _open_panels(u, panels)]
    summaries += [_gate_summary(u, meta) for u in attention]
    leads: list[Any] = [p["dissent_lead"] for u in attention for p in _open_panels(u, panels)]
    leads += ["AI checks held" for u in attention if u["checks"] and u["checks"]["status"] == "fail"]
    return summaries, leads


def _headline(cards: Sequence[Card], summaries: Sequence[Any], fallbacks: Sequence[Any]) -> Optional[str]:
    ready = [c.get("watchdog_alert") for c in cards] + [c.get("attention_summary") for c in cards] + list(summaries)
    line = next((h for h in map(_attention_line, ready) if h), None)
    if line:
        return line
    verdicts = [c for c in cards if verdict_tone(c.get("verdict")) in ("reject", "warn")]
    raw = [c.get("block_reason") for c in cards] + [c.get("last_error") for c in cards] + list(fallbacks)
    raw += [(c.get("attention_summary") or {}).get("headline") if isinstance(c.get("attention_summary"), Mapping)
            else None for c in verdicts] + [c.get("summary") for c in verdicts]
    return next((s for s in (clip_line(r, MAX_HEADLINE_CHARS) for r in raw) if s), None)


def attention_subtitle(scope: Scope, state: str, units: Sequence[Mapping[str, Any]], meta: Mapping[str, Any],
                       panels: Panels) -> Optional[dict[str, str]]:
    """``{text, tone}`` for a collapsed ``attention`` workstream, else ``None`` (merged units are history)."""
    if state != "attention":
        return None
    settled = {id(c) for u in units if u["merged"] for c in u["cards"]}
    cards = [c for c in scope.cards if id(c) not in settled and scope.is_attention(c)]
    text = _headline(cards, *_subtitle_sources(units, meta, panels))
    if not text:
        return None
    bad = any(scope.unresolved(c, "reject") or is_hard_block(c) and c.get("status") == "blocked" for c in cards)
    return {"text": text, "tone": "bad" if bad or not cards else "warn"}


# --- Public projection ----------------------------------------------------------------------------------------

# Opt-in meta fields copied verbatim from `GET /cards` ``workstreams[workstream]`` (``mode`` is projected explicitly).
_META_FIELDS = ("read_only", "report_exists", "planned_units", "max_retries", "closed", "closed_reason",
                "waiting_reason", "merged_prs")


def _latest_activity(cards: Sequence[Card]) -> float:
    return max((num_or_zero(c.get("started_at")) or num_or_zero(c.get("created_at")) for c in cards), default=0.0)


def _created_at(cards: Sequence[Card]) -> Optional[float]:
    """Workstream creation time: the smallest positive finite card ``created_at``, else ``None``."""
    return min((t for c in cards if 0 < (t := num_or_zero(c.get("created_at"))) < math.inf), default=None)


# --- Completion duration (desktop `workstreamCompletion`) ---------------------------------------------------

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_LANDING_DECISIONS = ("land_change", "merge_pr")
# Extended ISO-8601 date-time with an explicit ``Z`` / ``±HH:MM`` offset (offset-less local times never count).
# Offsets are range-checked (00-23 : 00-59) because `fromisoformat` normalizes ``+00:60`` where `Date.parse` rejects it.
_OFFSET_TS_RE = re.compile(
    r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)\Z", re.ASCII
)


def _finite(value: Any) -> Optional[Union[int, Fraction]]:
    """A non-bool finite JSON number as an exact rational (no float overflow on scaling or summing), else ``None``.

    Floats go through ``str`` (the shortest round-trip decimal, as serialized in JSON) so decimal sums such as
    0.3 + 0.7 are exactly 1 rather than the binary 0.99999...; ints stay exact (as themselves: callers only compare,
    add, multiply by ints and floor, never divide)."""
    if type(value) is int:
        return value
    return Fraction(str(value)) if type(value) is float and math.isfinite(value) else None


def _positive_seconds(value: Any) -> Optional[Union[int, Fraction]]:
    t = _finite(value)
    return t if t is not None and t > 0 else None


def _offset_ts_ms(value: Any) -> Optional[int]:
    """Epoch milliseconds (sub-millisecond digits truncated, as JS `Date.parse`) of an offset-explicit ISO string."""
    if not isinstance(value, str) or not _OFFSET_TS_RE.match(value):
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return (dt - _EPOCH) // timedelta(milliseconds=1)


def _landing_ms(row: Any) -> Optional[int]:
    """The ``ts`` of an unsuperseded merged ``land_change`` / ``merge_pr`` row, else ``None``."""
    if not isinstance(row, Mapping) or row.get("is_superseded") is True or row.get("result") != "merged":
        return None
    return _offset_ts_ms(row.get("ts")) if is_str_in(row.get("decision"), _LANDING_DECISIONS) else None


def _wall_seconds(cards: Sequence[Card], trail_rows: Sequence[Any]) -> Optional[int]:
    # Exact start (not `_created_at`, whose float projection rounds integers above 2**53 and overflows on 10**400).
    start = min((t for c in cards if (t := _positive_seconds(c.get("created_at"))) is not None), default=None)
    ends = [t * 1000 for c in cards if (t := _positive_seconds(c.get("completed_at"))) is not None]
    ends += [Fraction(ms) for row in trail_rows if (ms := _landing_ms(row)) is not None]
    if start is None or not ends:
        return None
    return math.floor(Fraction(max(0, max(ends) - start * 1000), 1000))


def completion_durations(cards: Sequence[Card], trail_rows: Optional[Sequence[Any]]
                         ) -> tuple[Optional[int], Optional[int]]:
    """``(wall_seconds, active_seconds)`` of a workstream: wall runs from the smallest card ``created_at`` to the
    latest card ``completed_at`` or merged landing ``ts`` (``None`` when either end is missing or the trail is
    unknown, ``trail_rows is None``); active is the floored sum of valid ``active_duration_seconds`` (``None`` when
    no card has one)."""
    wall = None if trail_rows is None else _wall_seconds(cards, trail_rows)
    active = [a for c in cards if (a := _finite(c.get("active_duration_seconds"))) is not None and a >= 0]
    return wall, (math.floor(sum(active)) if active else None)


def _kebab(text: str) -> str:
    """`make_workstream`'s lowercase kebab base (desktop `kebabSlug`: ``Acme/My.API`` -> ``acme-my-api``)."""
    return re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")


def _ws_repo(workstream: str, meta: Mapping[str, Any], repos: Iterable[str]) -> Optional[str]:
    """`GET /cards` ``workstreams[workstream].repo`` when served (authoritative: ``null``, invalid or tainted fail
    closed), else the longest public repo whose kebab ``owner-name-`` prefix names ``workstream`` (desktop `wsName`)."""
    if "repo" in meta:
        resolved = meta["repo"]
        return resolved if isinstance(resolved, str) and is_repo_path(resolved) else None
    prefixed = ((len(base), repo) for repo in repos if isinstance(repo, str) and is_repo_path(repo)
                for base in (_kebab(repo) + "-",) if workstream.lower().startswith(base)
                and len(workstream) > len(base))
    return max(prefixed, default=(0, None))[1]


# --- Pre-PR fallback topic (desktop `workstreamFallbackTopic`) -----------------------------------------------

# `validators.make_workstream` keeps 24 characters of the label and 64 of the whole slug.
_TAIL_MAX = 24
_SLUG_MAX = 64
_FRAMING_PHASES = frozenset({"define", "design"})


def _name_parts(workstream: str, repos: Iterable[str]) -> tuple[Optional[str], str]:
    """Desktop `wsName`: ``(repo name, slug)`` with the FIRST matching ``<owner>-<repo>-`` prefix stripped."""
    low = workstream.lower()
    for repo in repos:
        owner, _, rest = repo.partition("/")
        name = rest.split("/", 1)[0]
        o, n = _kebab(owner), _kebab(name)
        prefix = f"{o}-{n}-"
        if o and n and low.startswith(prefix) and len(workstream) > len(prefix):
            return name, workstream[len(prefix):]
    return None, workstream


def _repo_candidates(repo: Optional[str], arenas: Sequence[Mapping[str, Any]], cards: Sequence[Card]) -> list[str]:
    """Desktop `workstreamRepoCandidates`: the row repo, this workstream's arena repos, then card PR / local repos."""
    raw: list[Any] = [repo, *(a.get("repo") for a in arenas)]
    for card in cards:
        for key in ("pr", "local_target"):
            ref = card.get(key)
            raw.append(ref.get("repo") if isinstance(ref, Mapping) else None)
    return list(dict.fromkeys(r for r in map(barrier_str, raw) if r is not None))


def _topic(cards: Sequence[Card], arenas: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """The first barrier-clean arena title, else the oldest framing card's tag-stripped barrier-clean title."""
    for arena in arenas:
        if title := barrier_str(arena.get("title")):
            return title
    framing = sorted((c for c in cards if norm_phase(c) in _FRAMING_PHASES), key=chrono_key)
    return next((t for c in framing if (t := barrier_str(strip_tags(c.get("title")))) is not None), None)


def _slug_hides_topic(workstream: str, repo_name: Optional[str], slug: str, k: str) -> bool:
    """Desktop `slugHidesTopic`: an unstripped ``<owner>-<repo>-<topic>`` slug (repo unknown), or a tail
    hard-truncated to a strict prefix of the kebabized topic ``k``."""
    def cut(tail: str) -> bool:
        return k != tail and k.startswith(tail) and (len(tail) >= _TAIL_MAX or len(workstream) >= _SLUG_MAX)

    if repo_name is not None:
        return cut(slug.lower())
    parts = workstream.lower().split("-")
    return any(tail == k or cut(tail) for tail in ("-".join(parts[i:]) for i in range(2, len(parts))))


def workstream_fallback_name(workstream: str, repo: Optional[str], cards: Sequence[Card],
                             arenas: Iterable[Any]) -> Optional[str]:
    """The barrier-clean topic the expanded desktop header shows instead of a slug that hides it, else ``None``."""
    own = [a for a in arenas if isinstance(a, Mapping) and a.get("workstream") == workstream]
    topic = _topic(cards, [a for a in own if barrier_str(a.get("arena_id"))])
    k = _kebab(topic or "")
    repo_name, slug = _name_parts(workstream, _repo_candidates(repo, own, cards))
    return topic if k and _slug_hides_topic(workstream, repo_name, slug, k) else None


def _partition(scope: Scope, meta: Mapping[str, Any], panels: Panels
               ) -> tuple[list[Card], list[dict[str, Any]]]:
    groups: dict[str, list[Card]] = {}
    for card in sorted(scope.cards, key=chrono_key):
        if norm_phase(card) in UNIT_PHASES:
            groups.setdefault(scope.key(card), []).append(card)
    shared = [c for c in scope.cards if norm_phase(c) not in UNIT_PHASES]
    # Groups are inserted in first-card chrono order, so reversing yields newest Unit first (tie: id DESC).
    return shared, [build_unit(key, cards, scope, meta, panels) for key, cards in reversed(groups.items())]


def _human_turn(scope: Scope, panels: Panels, trail_rows: Optional[Sequence[Mapping[str, Any]]],
                units: Sequence[Mapping[str, Any]]) -> tuple[bool, bool]:
    """Publication candidates come only from unsettled units: a superseded round of a landed unit never asks."""
    settled = {id(c) for u in units if u["merged"] for c in u["cards"]}
    publishable = any(id(c) not in settled and c.get("local_target") and not local_target_landed(c, scope.merged_prs)
                      and can_publish(c, scope.cards, panels) for c in scope.cards)
    awaiting = any(design_awaiting(c, scope.cards, trail_rows) for c in scope.cards)
    return publishable, awaiting


WorkstreamProjection = tuple[dict[str, Any], list[dict[str, Any]], Panels]


def summarize_workstream(workstream: str, cards: Sequence[Card], meta: Optional[Mapping[str, Any]],
                         trail_rows: Optional[Sequence[Mapping[str, Any]]], *, repos: Iterable[str] = (),
                         arenas: Iterable[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """One collapsed workstream summary from its live serialized cards, meta, trail rows (``None``: unknown) and
    the session's arena summaries (only this workstream's are read)."""
    return workstream_projection(workstream, cards, meta, trail_rows, repos=repos, arenas=arenas)[0]


def workstream_projection(workstream: str, cards: Sequence[Card], meta: Optional[Mapping[str, Any]],
                          trail_rows: Optional[Sequence[Mapping[str, Any]]], *, repos: Iterable[str] = (),
                          arenas: Iterable[Mapping[str, Any]] = ()) -> WorkstreamProjection:
    """``(summary, units, panels)``: the `summarize_workstream` summary plus the full `build_unit` facts of every
    unit (newest first, with their ``cards``) and the governing panels they were decided against."""
    meta = meta if isinstance(meta, Mapping) else {}
    merged_prs = list_or_empty(meta.get("merged_prs"))
    live = [c for c in cards if isinstance(c, Mapping)]
    panels = compute_panels(live, trail_rows)
    scope = Scope(live, merged_prs, countersigned_card_ids(live, trail_rows, panels, merged_prs))
    shared, units = _partition(scope, meta, panels)
    raw_state = _ws_state(scope)
    state = initiative_state(raw_state, units)
    human_badge = _human_badge(scope, *_human_turn(scope, panels, trail_rows, units))
    running = sum(1 for c in scope.cards if c.get("status") == "running")
    settled = {id(c) for u in units if u["merged"] for c in u["cards"]}
    held_attention = int(state != raw_state and state == "attention")
    wall, active = completion_durations(scope.cards, trail_rows) if state == "completed" else (None, None)
    display_name = served_line(meta.get("display_name"), MAX_NAME_CHARS)
    repo = _ws_repo(workstream, meta, repos)
    summary: dict[str, Any] = {
        "workstream": workstream,
        "display_name": display_name,
        "fallback_name": None if display_name else workstream_fallback_name(workstream, repo, live, arenas),
        "repo": repo,
        "mode": meta.get("mode"),
        **{field: meta.get(field) for field in _META_FIELDS},
        "read_only": meta.get("read_only") is True,
        "report_exists": meta.get("report_exists") is True,
        "closed": meta.get("closed") is True,
        "merged_prs": merged_prs,
        "card_count": len(scope.cards),
        "running_count": running,
        "can_archive": bool(WORKSTREAM_RE.fullmatch(workstream)) and bool(scope.cards) and running == 0,
        "latest_activity_at": _latest_activity(scope.cards),
        "created_at": _created_at(scope.cards),
        "has_live_checks": has_live_checks(meta),
        "state": state,
        "human_turn": human_badge is not None,
        "human_badge": human_badge,
        "unresolved_attention": unresolved_count(scope.cards, merged_prs, scope.covered) + held_attention,
        "attention_subtitle": attention_subtitle(scope, state, units, meta, panels),
        "framing": _framing(scope, shared, bool(units), trail_rows),
        "shared_attention": _shared_attention(scope, shared),
        "has_stray_running": any(c.get("status") == "running" and id(c) not in settled for c in scope.cards),
        "completion_wall_seconds": wall,
        "completion_active_seconds": active,
        "units": [{k: u[k] for k in ("key", "kind", "title", "state", "badge", "tone", "merged", "is_complete",
                                     "countersigned")}
                  for u in units],
    }
    return summary, units, panels


def order_workstreams(workstreams: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Newest first by ``created_at`` (``None`` last), then ``workstream`` ASC; status never affects position."""
    return sorted(workstreams, key=lambda w: (-(w.get("created_at") or 0), w["workstream"]))


def session_counts(workstreams: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Session ``{all, active, attention, done, unresolved_attention, total_cards}`` over workstream summaries."""
    states = [w["state"] for w in workstreams]
    return {
        "all": len(states),
        "active": sum(1 for s in states if s != "completed"),
        "attention": states.count("attention"),
        "done": states.count("completed"),
        "unresolved_attention": sum(int(w["unresolved_attention"]) for w in workstreams),
        "total_cards": sum(int(w["card_count"]) for w in workstreams),
    }
