"""Pure core of the workstream-first sidebar summary (`GET /workstreams`): zero I/O.

Mirrors the Desktop sidebar's collapsed-workstream projection (`src/desktop/pure/workstreams.ts`, `panels.ts`,
`publish.ts`, `checks.ts`, `summaries.ts`, `sidebar.ts`) over one workstream's serialized Thread Cards, its
`GET /cards` ``workstreams[workstream]`` meta and its `trail.db` rows, so a collapsed workstream renders exactly as
it would from its full card set. It also owns the delivery-unit key and unit-scoped attention rules shared
with `metrics.cards`.

Package facade: `core` (wire helpers, delivery-unit keys, panels, publish eligibility), `holds` (Mechanical
Verification and Merge Gate holds), `units` (unit-scoped attention, countersigns, `build_unit`), `projection`
(collapsed workstream row) and `governing` (public governing-trail rows) re-export every public name here.
"""

from __future__ import annotations

from .core import (
    Card as Card,
    EMPTY_COUNTS,
    LandingIndex as LandingIndex,
    MAX_HEADLINE_CHARS as MAX_HEADLINE_CHARS,
    MAX_NAME_CHARS as MAX_NAME_CHARS,
    PANEL_SEVERITY,
    Panels as Panels,
    UNIT_PHASES,
    barrier_str,
    can_publish,
    card_unit_key,
    chrono_key,
    clip_line,
    compute_panels,
    dissent_lead as dissent_lead,
    key_is_merged,
    local_round_current as local_round_current,
    local_target_landed as local_target_landed,
    needs_input as needs_input,
    norm_phase,
    parse_pr_unit_key,
    positive_int,
    publish_target as publish_target,
    ts_seconds as ts_seconds,
    unit_is_settled as unit_is_settled,
    verdict_tone as verdict_tone,
)
from .holds import (
    change_lifecycle as change_lifecycle,
    settled_gate_snapshot as settled_gate_snapshot,
    unit_checks,
    unit_gate_hold as unit_gate_hold,
    unit_gate_snapshot as unit_gate_snapshot,
    unit_head as unit_head,
)
from .units import (
    Scope as Scope,
    build_unit,
    card_needs_attention,
    countersign_target as countersign_target,
    countersigned_card_ids,
    is_superseded_block,
    is_superseded_verdict,
    unit_change,
    unit_rounds as unit_rounds,
    workstream_unresolved_attention,
)
from .projection import (
    WorkstreamProjection as WorkstreamProjection,
    attention_subtitle as attention_subtitle,
    completion_durations,
    design_awaiting,
    has_live_checks,
    initiative_state,
    order_workstreams,
    served_line,
    session_counts,
    strip_tags as strip_tags,
    summarize_workstream,
    workstream_fallback_name as workstream_fallback_name,
    workstream_projection as workstream_projection,
)
from .governing import empty_session, public_governing_row

# Legacy private name (tests).
_Scope = Scope

__all__ = [
    "EMPTY_COUNTS", "UNIT_PHASES", "barrier_str", "build_unit", "can_publish", "card_needs_attention",
    "card_unit_key", "chrono_key", "clip_line", "completion_durations", "compute_panels", "countersigned_card_ids", "design_awaiting", "empty_session",
    "has_live_checks", "initiative_state", "is_superseded_block", "is_superseded_verdict", "key_is_merged", "norm_phase", "order_workstreams", "parse_pr_unit_key",
    "positive_int", "public_governing_row", "served_line", "session_counts", "summarize_workstream", "workstream_unresolved_attention",
    "unit_checks", "unit_change", "PANEL_SEVERITY",
]
