// The open Unit's lanes and round history: served cards (or a panel's served lanes matched to their served card
// timers) under their check headings in one stable model order, and the `Earlier rounds (N)` disclosure. Words come
// from the served verdict (taxonomy label) or the served card status; time, age and absence never select a state.
import { taxonomyLabel } from '../../api/v2'
import type { Tone } from '../../components/Badge'
import { ToneGlyph } from '../../components/Cell'
import { CHEVRON } from '../../components/Disclosure'
import { Glyph } from '../../components/Glyph'
import { fmtDur, groupBy } from '../../pure/formatters'
import type { CardV2, RoundV2, TaxonomyResponse, UnitDetailV2 } from '../../types/api.generated'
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
export const verdictLabel = (taxonomy: Tax, verdict: string) => taxonomyLabel(taxonomy, 'results', verdict)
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

/** One stable presentation order: by displayed model, the same in every group, whatever the lane's result. */
const byModel = (lanes: readonly LaneView[]) => [...lanes].sort((a, b) => a.model.localeCompare(b.model))

/** Decorative (the visible word names the state): a spinner only on a served running card, the verdict's tone, a
 * finished non-check card's done dot, else a muted ring. */
function LaneGlyph({ lane, taxonomy, check }: { lane: LaneView; taxonomy: Tax; check: boolean }) {
  if (lane.status === 'running') return <span className="fc2-tone" data-tone="info"><Glyph kind="spin" label={null} /></span>
  if (lane.verdict) return <ToneGlyph tone={verdictTone(taxonomy, lane.verdict)} />
  return <ToneGlyph tone={!check && lane.status === 'done' ? 'ok' : 'muted'} />
}

/** The served timer (live only on a running lane), else `—` named as unavailable. */
function LaneTime({ lane }: { lane: LaneView }) {
  const running = lane.status === 'running'
  if (lane.active === null && liveAnchor(running, lane.anchor) === null) return <span className="fc2-timer" data-live="false" aria-label="Duration unavailable">{'\u2014'}</span>
  return <CardTime active={lane.active} anchor={lane.anchor} running={running} />
}

export function LaneRow({ lane, taxonomy, check }: { lane: LaneView; taxonomy: Tax; check: boolean }) {
  const tone = lane.verdict ? verdictTone(taxonomy, lane.verdict) : lane.status === 'running' ? 'info' : undefined
  return <li className="fc2-ln" data-id={lane.id} data-status={lane.status}>
    <LaneGlyph key="g" lane={lane} taxonomy={taxonomy} check={check} />
    <code key="m" className="fc2-mono fc2-ln-model">{lane.model}</code>
    <span key="w" className="fc2-ln-word" data-tone={tone}>{laneWord(lane, taxonomy, check)}</span>
    <LaneTime key="t" lane={lane} />
  </li>
}

/** Lanes in one aligned grid: under a heading per served phase (`headings`), each group sorted by model. */
export function LaneGroups({ lanes, taxonomy, headings, check }: { lanes: readonly LaneView[]; taxonomy: Tax; headings: boolean; check: boolean }) {
  const groups = groupBy(lanes, l => l.phase ?? '')
  return <div className="fc2-lanes">
    {phaseOrder(groups.keys()).flatMap(phase => {
      const name = phaseName(taxonomy, phase)
      return [
        headings ? <h5 key={`h/${phase}`} className="fc2-lanes-h">{name}</h5> : null,
        <ul key={`l/${phase}`} className="fc2-lanes-l" aria-label={`${name} lanes`}>
          {byModel(groups.get(phase) ?? []).map(l => <LaneRow key={l.id} lane={l} taxonomy={taxonomy} check={check} />)}
        </ul>,
      ]
    })}
  </div>
}

/** One earlier round: its number, its served duration and each check's outcome in words (muted; `Build only` when it
 * holds no check card, `No verdict` for a check card without one). */
function RoundEntry({ round, taxonomy }: { round: RoundV2; taxonomy: Tax }) {
  const phases = phaseOrder([...round.cards.filter(isVerify).map(c => c.phase ?? ''), ...Object.keys(round.verdicts)])
  return <div className="fc2-round-e" data-round={String(round.index)}>
    <b key="n">{`Round ${round.index}`}</b>
    <span key="t" className="fc2-timer">{round.duration_seconds === null ? '\u2014' : fmtDur(round.duration_seconds)}</span>
    {phases.length === 0 ? <span key="b" className="fc2-round-w">{'Build only'}</span>
      : phases.map(p => <span key={p} className="fc2-round-w">{`${phaseName(taxonomy, p)}: ${round.verdicts[p] ? verdictLabel(taxonomy, round.verdicts[p]) : 'No verdict'}`}</span>)}
  </div>
}

export interface EarlierProps { unit: UnitDetailV2; taxonomy: Tax; id: string; open: boolean; onToggle: () => void }

/** Every round before the newest, oldest first, behind one counted disclosure (nothing without earlier rounds). */
export function EarlierRounds({ unit, taxonomy, id, open, onToggle }: EarlierProps) {
  const rounds = unit.rounds.slice(0, -1)
  if (rounds.length === 0) return null
  return <div className="fc2-hist">
    <button key="b" type="button" id={`${id}-b`} className="fc2-disc-btn" data-action="earlier-rounds" aria-expanded={open ? 'true' : 'false'} aria-controls={id} onClick={onToggle}>
      {CHEVRON}
      {`Earlier rounds (${rounds.length})`}
    </button>
    <div key="r" id={id} role="region" aria-labelledby={`${id}-b`} hidden={!open}>
      {open ? rounds.map(r => <RoundEntry key={String(r.index)} round={r} taxonomy={taxonomy} />) : null}
    </div>
  </div>
}
