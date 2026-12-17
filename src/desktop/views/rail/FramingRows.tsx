// Define and Design in a rail workstream: while live, a two-row mini Signal Spine from the served `framing_steps`, each
// row one line (glyph, label, state word, ticking or final time); once both are passed or skipped, one compact line of
// two controls (a served Quick workstream with both skipped shows none). Either opens one step at a time in place to its
// cards with their models (from the workstream detail, one row from `latest` until it arrives), its Arenas and its `<Step> in dashboard ↗`
// link; then the framing need unless the scope's `Needs you` stack holds it. An older gateway without `framing_steps`
// keeps the stage line and the running framing card. Served fields only.
import type { KeyboardEvent, RefObject } from 'react'
import { gateHref, inspectorHref } from '../../api/routes'
import { useRef } from '../../api/runtime'
import { Badge } from '../../components/Badge'
import { Glyph } from '../../components/Glyph'
import { FramingGlyph, framingStepView } from '../../components/Spine'
import { fmtDur, plural } from '../../pure/formatters'
import type { CardV2, FramingActiveV2, FramingStepV2, InboxItemV2, TaxonomyResponse, UnitNeedRefV2, WorkstreamDetailResponse, WorkstreamSummaryV2 } from '../../types/api.generated'
import { CardTime, VendorChip } from '../workstreams/Rounds'
import { NavLink } from './NavLink'
import { kindLabel } from './railData'
import { Lane, domId } from './UnitSpine'
import { FramingLine } from './WorkstreamMenu'

export type FramingPhase = FramingStepV2['phase']

const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>

/** The served framing steps, or null on an older gateway that serves none. */
export const framingStepsOf = (ws: object): readonly FramingStepV2[] | null => {
  const steps = (ws as { framing_steps?: unknown }).framing_steps
  return Array.isArray(steps) && steps.length > 0 ? steps as FramingStepV2[] : null
}

/** True while Define or Design runs (served framing steps, or a served running framing card). */
export const framingRunning = (ws: WorkstreamSummaryV2): boolean =>
  ws.framing.define === 'running' || ws.framing.design === 'running' || (ws.framing_active ?? null) !== null
  || (framingStepsOf(ws) ?? []).some(s => s.status === 'running')

const IDLE: Readonly<Record<string, string>> = {
  'define:queued': 'Not started.', 'define:skipped': 'Skipped for this workstream.',
  'design:queued': 'Starts when Define finishes.', 'design:skipped': 'Skipped: this workstream changes no user interface.',
}

/** The one line of a queued or skipped step with no card yet; null otherwise. */
export const framingIdle = (step: Pick<FramingStepV2, 'phase' | 'status'>): string | null =>
  IDLE[`${step.phase}:${step.status === 'pending' ? 'queued' : step.status}`] ?? null

/** A step's served state word, as a rail row reads it (`Awaiting your approval`). */
export const stepWord = (status: string): string => {
  const word = framingStepView(status).word
  return word.charAt(0).toUpperCase() + word.slice(1)
}

/** True once both steps are settled (passed or skipped): the pair condenses to one line. */
export const framingSettled = (steps: readonly FramingStepV2[]): boolean => steps.length === 2 && steps.every(s => s.status === 'pass' || s.status === 'skipped')

/** A step's time: its running latest card ticking from its served open run, else its served span, else nothing. */
export function StepTime({ step }: { step: FramingStepV2 }) {
  const latest = step.latest
  if (step.status === 'running' && latest?.status === 'running' && latest.anchor_epoch_ms !== null) return <CardTime active={latest.active_seconds} anchor={latest.anchor_epoch_ms} running />
  return step.wall_seconds === null ? null : <span className="fc2-timer" data-live="false">{fmtDur(step.wall_seconds)}</span>
}

/** The step's latest card as a served card row (shown until the detail's cards arrive). */
const latestCard = (step: FramingStepV2): CardV2[] => (step.latest === null ? [] : [{
  id: step.latest.card_id, phase: step.phase, title: step.latest.title, status: step.latest.status, verdict: null, vendor: step.latest.vendor,
  model_short: step.latest.model_short, active_seconds: step.latest.active_seconds, anchor_epoch_ms: step.latest.anchor_epoch_ms, panel_id: null,
  superseded: false, earlier_runs: [],
}])

interface PeekProps { ws: string; step: FramingStepV2; detail: WorkstreamDetailResponse | undefined; taxonomy: TaxonomyResponse | null }

/** Cards, Arenas, the idle line and the Inspector link of one opened step. */
function PeekBody({ ws, step, detail, taxonomy }: PeekProps) {
  const cards = detail === undefined ? latestCard(step) : (detail.framing_cards ?? []).filter(c => c.phase === step.phase)
  const arenas = (detail?.arenas ?? []).filter(a => a.target === step.phase)
  const idle = framingIdle(step)
  return [
    cards.length > 0 ? <ul key="c" className="fc2-lanes-l" aria-label={`${step.label} cards`}>{cards.map(c => <Lane key={c.id} card={c} taxonomy={taxonomy} />)}</ul> : null,
    ...arenas.map(a => <p key={`a/${a.arena_id}`} className="fc2-facts" data-arena={a.arena_id}>
      <span key="t">{a.title ?? a.arena_id}</span><span key="s">{a.status}</span><span key="n">{plural(a.candidate_count, 'candidate', 'candidates')}</span>
    </p>),
    detail === undefined && step.arena_count > 0 ? <p key="an" className="fc2-facts"><span>{plural(step.arena_count, 'Arena', 'Arenas')}</span></p> : null,
    step.card_count === 0 && idle !== null ? <p key="i" className="fc2-sp-more">{idle}</p> : null,
    <NavLink key="o" href={inspectorHref(ws, null, step.phase)}>{`${step.label} in dashboard`}</NavLink>,
  ]
}

interface RowProps extends PeekProps { open: boolean; id: string; onToggle: () => void }

/** Escape inside an opened step closes it and returns focus to its row. */
function closeOnEscape(e: KeyboardEvent, row: RefObject<HTMLButtonElement | null>, onToggle: () => void) {
  if (e.key !== 'Escape') return
  e.preventDefault()
  e.stopPropagation()
  onToggle()
  try { row.current?.focus() } catch { /* focus is best-effort */ }
}

/** An opened step's detail, in place. */
const Peek = ({ id, onKeyDown, ...p }: PeekProps & { id: string; onKeyDown: (e: KeyboardEvent) => void }) =>
  <div className="fc2-sp-peek" id={id} role="group" aria-label={`${p.step.label} detail`} data-stage={p.step.phase} onKeyDown={onKeyDown}>
    <PeekBody {...p} />
  </div>

/** One live Define / Design row on one line: glyph, label, state word, time and chevron; opened, its detail in place
 * (the model lives there, not on the row). */
function StepRow({ open, id, onToggle, ...p }: RowProps) {
  const row = useRef<HTMLButtonElement | null>(null)
  const s = p.step
  const onKeyDown = (e: KeyboardEvent) => closeOnEscape(e, row, onToggle)
  return <li className="fc2-sp-stage" data-stage={s.phase} data-status={s.status}>
    <button key="r" ref={row} type="button" className="fc2-sp-row" data-action="framing-step" data-stage={s.phase}
      aria-expanded={open ? 'true' : 'false'} aria-controls={open ? id : undefined} onClick={onToggle} onKeyDown={open ? onKeyDown : undefined}>
      <FramingGlyph key="g" status={s.status} label={s.label} />
      <span key="n" className="fc2-sp-name">
        <span key="l">{s.label}</span>
        <span key="w" className="fc2-sp-word">{stepWord(s.status)}</span>
      </span>
      <span key="t" className="fc2-sp-time"><StepTime step={s} /></span>
      {CHEVRON}
    </button>
    {open ? <Peek key="p" {...p} id={id} onKeyDown={onKeyDown} /> : null}
  </li>
}

interface SettledProps { ws: string; steps: readonly FramingStepV2[]; detail: WorkstreamDetailResponse | undefined; taxonomy: TaxonomyResponse | null
  open: FramingPhase | null; onOpen: (phase: FramingPhase | null) => void }

/** Both steps settled: one line of two controls (glyph and label; a skipped step also says so), then the opened step's
 * detail under the whole line. */
function SettledPair({ ws, steps, detail, taxonomy, open, onOpen }: SettledProps) {
  const rows: Readonly<Record<FramingPhase, RefObject<HTMLButtonElement | null>>> = { define: useRef<HTMLButtonElement | null>(null), design: useRef<HTMLButtonElement | null>(null) }
  const opened = steps.find(s => s.phase === open)
  const toggle = (phase: FramingPhase) => () => onOpen(open === phase ? null : phase)
  const onKeyDown = opened === undefined ? undefined : (e: KeyboardEvent) => closeOnEscape(e, rows[opened.phase], toggle(opened.phase))
  return <div className="fc2-sp-settled">
    <ol key="l" className="fc2-sp fc2-sp--framing fc2-sp--pair" aria-label="Define and Design, oldest to newest">
      {steps.map(s => <li key={s.phase} className="fc2-sp-stage" data-stage={s.phase} data-status={s.status}>
        <button ref={rows[s.phase]} type="button" className="fc2-sp-row" data-action="framing-step" data-stage={s.phase}
          aria-expanded={open === s.phase ? 'true' : 'false'} aria-controls={open === s.phase ? domId('fs', ws, s.phase) : undefined} onClick={toggle(s.phase)}
          onKeyDown={open === s.phase ? onKeyDown : undefined}>
          <FramingGlyph key="g" status={s.status} label={s.label} />
          <span key="n" className="fc2-sp-name">{s.label}</span>
          {s.status === 'skipped' ? <span key="w" className="fc2-sp-word">{stepWord(s.status)}</span> : null}
        </button>
      </li>)}
    </ol>
    {opened === undefined || onKeyDown === undefined ? null
      : <Peek key="p" ws={ws} step={opened} detail={detail} taxonomy={taxonomy} id={domId('fs', ws, opened.phase)} onKeyDown={onKeyDown} />}
  </div>
}

function ActiveRow({ active }: { active: FramingActiveV2 }) {
  return <ul className="fc2-lanes-l fc2-rws-live" aria-label="Framing in progress">
    <li className="fc2-ln" data-phase={active.phase}>
      <span key="g" className="fc2-tone" data-tone="info"><Glyph kind="spin" label="Running" /></span>
      <span key="t" className="fc2-ln-model">{active.label}</span>
      <VendorChip key="v" vendor={active.vendor} model={active.model_short} />
      <CardTime key="time" active={active.active_seconds} anchor={active.anchor_epoch_ms} running />
    </li>
  </ul>
}

/** A framing need the scope's `Needs you` stack does not hold (it acts there): its kind and `Action in dashboard ↗`. */
function NeedRow({ need, item, taxonomy }: { need: UnitNeedRefV2; item: InboxItemV2 | undefined; taxonomy: TaxonomyResponse | null }) {
  if (item?.needs_you === true) return null
  return <p className="fc2-rws-need">
    <Badge key="b" tone="warn">{kindLabel(taxonomy, need.kind)}</Badge>
    <NavLink key="l" href={gateHref(need.item_id)}>{'Action in dashboard'}</NavLink>
  </p>
}

/** The served framing needs, each once: the steps' needs, then the workstream's `framing_need`. */
function needsOf(ws: WorkstreamSummaryV2, steps: readonly FramingStepV2[]): UnitNeedRefV2[] {
  const out: UnitNeedRefV2[] = []
  for (const need of [...steps.map(s => s.need ?? null), ws.framing_need ?? null]) {
    if (need !== null && !out.some(n => n.item_id === need.item_id)) out.push(need)
  }
  return out
}

export interface FramingProps {
  ws: WorkstreamSummaryV2
  /** The inbox items in scope (a framing need points at its item by served id). */
  items: readonly InboxItemV2[]
  taxonomy: TaxonomyResponse | null
  /** The workstream detail once read (enabled while a row is open); undefined until then. */
  detail: WorkstreamDetailResponse | undefined
  /** The opened step (one at a time), owned by the workstream so its detail read follows it. */
  open: FramingPhase | null
  onOpen: (phase: FramingPhase | null) => void
}

export function FramingRows({ ws, items, taxonomy, detail, open, onOpen }: FramingProps) {
  const steps = framingStepsOf(ws)
  const active = ws.framing_active ?? null
  const needs = needsOf(ws, steps ?? []).map(n => <NeedRow key={`n/${n.item_id}`} need={n} item={items.find(i => i.id === n.item_id)} taxonomy={taxonomy} />)
  if (steps === null) return [<FramingLine key="f" ws={ws} />, active === null ? null : <ActiveRow key="c" active={active} />, ...needs]
  if (framingSettled(steps)) {
    const quick = ws.mode === 'quick' && steps.every(s => s.status === 'skipped')
    return [quick ? null : <SettledPair key="sp" ws={ws.workstream} steps={steps} detail={detail} taxonomy={taxonomy} open={open} onOpen={onOpen} />, ...needs]
  }
  return [
    <ol key="sp" className="fc2-sp fc2-sp--framing" aria-label="Define and Design, oldest to newest">
      {steps.map(s => <StepRow key={s.phase} ws={ws.workstream} step={s} detail={detail} taxonomy={taxonomy} open={open === s.phase}
        id={domId('fs', ws.workstream, s.phase)} onToggle={() => onOpen(open === s.phase ? null : s.phase)} />)}
    </ol>,
    ...needs,
  ]
}
