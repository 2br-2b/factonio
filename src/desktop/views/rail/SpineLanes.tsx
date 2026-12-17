// The open Unit's lanes: served cards (or a panel's served lanes matched to their served card timers), each named by
// its phase (model names stay in the Inspector), in served order. Words come from the served verdict (taxonomy
// label; a rejecting verdict reads `Rejected`) or the served card status; time, age and absence never select a state.
import { taxonomyLabel } from '../../api/v2'
import type { Tone } from '../../components/Badge'
import { RunningGlyph, ToneGlyph } from '../../components/Cell'
import type { ReactNode } from 'react'
import { groupBy } from '../../pure/formatters'
import type { CardV2, TaxonomyResponse, UnitDetailV2 } from '../../types/api.generated'
import { CardTime, liveAnchor } from '../workstreams/Rounds'

export type Tax = TaxonomyResponse | null

/** One lane as the rail shows it: served card fields and its served current-attempt timer. */
export interface LaneView {
  id: string; phase: string | null; status: string; verdict: string | null; model: string
  active: number | null; anchor: number | null
}

export const isBuild = (c: CardV2) => c.phase === 'build'
export const isVerify = (c: CardV2) => c.phase !== null && c.phase !== 'build'
/** The newest served round's cards. */
export const newestCards = (u: UnitDetailV2): readonly CardV2[] => u.rounds.at(-1)?.cards ?? []

export const verdictTone = (taxonomy: Tax, verdict: string): Tone => taxonomy?.results.find(r => r.code === verdict)?.tone ?? 'muted'
/** The rail's one word for a rejecting verdict (never `Reject` or `Fail`). */
const REJECTED: ReadonlySet<string> = new Set(['reject', 'fail'])
export const verdictLabel = (taxonomy: Tax, verdict: string) => (REJECTED.has(verdict) ? 'Rejected' : taxonomyLabel(taxonomy, 'results', verdict))
/** The served card-phase label (the raw code until the taxonomy loads or for an unknown phase). */
export const phaseName = (taxonomy: Tax, phase: string) => taxonomy?.card_phases?.find(p => p.code === phase)?.label ?? phase

const STATUS_WORD: Readonly<Record<string, string>> = { running: 'Running', ready: 'Queued', todo: 'Queued', blocked: 'Blocked', triage: 'Blocked' }

/** A lane's word: its served verdict's label, else its served card status in words (`done`: `No verdict` on a check
 * lane, `Done` otherwise); any other status as served. */
export function laneWord(l: Pick<LaneView, 'status' | 'verdict'>, taxonomy: Tax, check: boolean): string {
  if (l.verdict) return verdictLabel(taxonomy, l.verdict)
  if (l.status === 'done') return check ? 'No verdict' : 'Done'
  return STATUS_WORD[l.status] ?? l.status
}

export const cardLane = (c: CardV2): LaneView => ({
  id: c.id, phase: c.phase, status: c.status, verdict: c.verdict, model: c.model_short ?? c.vendor ?? c.title, active: c.active_seconds, anchor: c.anchor_epoch_ms,
})

/** AI Verification's lanes: the served panel's lanes (each timed by its served card, never a manufactured lane), else
 * the newest round's check cards. */
export function aiLanes(unit: UnitDetailV2): LaneView[] {
  if (unit.panel === null) return newestCards(unit).filter(isVerify).map(cardLane)
  const cards = new Map(unit.rounds.flatMap(r => r.cards).map(c => [c.id, c]))
  return unit.panel.lanes.map(l => {
    const c = cards.get(l.card_id)
    return { id: l.card_id, phase: l.phase, status: l.status, verdict: l.verdict, model: l.model_short ?? l.vendor ?? l.card_id, active: c?.active_seconds ?? null, anchor: c?.anchor_epoch_ms ?? null }
  })
}

const CHECKS: readonly string[] = ['verify-code', 'verify-behavior']

/** Check phases first (Code Check, Behavior Check), then any other served phase in first-seen order. */
export const phaseOrder = (phases: Iterable<string>): string[] => {
  const seen = [...new Set(phases)]
  return [...CHECKS.filter(p => seen.includes(p)), ...seen.filter(p => !CHECKS.includes(p))]
}

/** Decorative (the visible word names the state): the spinner on a served running card, the verdict's tone, a
 * finished non-check card's done dot, else a muted ring. */
function LaneGlyph({ lane, taxonomy, check }: { lane: LaneView; taxonomy: Tax; check: boolean }) {
  if (lane.status === 'running') return <RunningGlyph />
  if (lane.verdict) return <ToneGlyph tone={verdictTone(taxonomy, lane.verdict)} />
  return <ToneGlyph tone={!check && lane.status === 'done' ? 'ok' : 'muted'} />
}

/** The served timer (live only on a running lane), else `—` named as unavailable. */
function LaneTime({ lane }: { lane: LaneView }) {
  const running = lane.status === 'running'
  if (lane.active === null && liveAnchor(running, lane.anchor) === null) return <span className="fc2-timer" data-live="false" aria-label="Duration unavailable">{'\u2014'}</span>
  return <CardTime active={lane.active} anchor={lane.anchor} running={running} />
}

/** Decorative glyph of a lane that is no longer current (an earlier run): its result's tone, never a running mark. */
export const EarlierGlyph = ({ lane, taxonomy }: { lane: LaneView; taxonomy: Tax }) =>
  <ToneGlyph tone={lane.verdict ? verdictTone(taxonomy, lane.verdict) : 'muted'} />

interface LaneRowProps {
  lane: LaneView; taxonomy: Tax; check: boolean
  /** A Define / Design card names its model; else the row is named `name`, or its served phase. */
  model?: boolean; name?: string | undefined
  /** The quiet line folded under the row (its earlier runs in this round). */
  sub?: ReactNode
}

/** One lane: glyph, its name, word and timer, then any folded line under it. */
export function LaneRow({ lane, taxonomy, check, model = false, name, sub = null }: LaneRowProps) {
  const tone = lane.verdict ? verdictTone(taxonomy, lane.verdict) : lane.status === 'running' ? 'info' : undefined
  return <li className="fc2-ln" data-id={lane.id} data-status={lane.status}>
    <LaneGlyph key="g" lane={lane} taxonomy={taxonomy} check={check} />
    {model ? <code key="m" className="fc2-mono fc2-ln-model">{lane.model}</code> : <span key="m" className="fc2-ln-name">{name ?? phaseName(taxonomy, lane.phase ?? '')}</span>}
    <span key="w" className="fc2-ln-word" data-tone={tone}>{laneWord(lane, taxonomy, check)}</span>
    <LaneTime key="t" lane={lane} />
    {sub}
  </li>
}

/** Lanes in one aligned grid, one list per served phase (check phases first), each in served order. */
export function LaneGroups({ lanes, taxonomy, check }: { lanes: readonly LaneView[]; taxonomy: Tax; check: boolean }) {
  const groups = groupBy(lanes, l => l.phase ?? '')
  return <div className="fc2-lanes">
    {phaseOrder(groups.keys()).map(phase => <ul key={`l/${phase}`} className="fc2-lanes-l" aria-label={`${phaseName(taxonomy, phase)} lanes`}>
      {(groups.get(phase) ?? []).map(l => <LaneRow key={l.id} lane={l} taxonomy={taxonomy} check={check} />)}
    </ul>)}
  </div>
}
