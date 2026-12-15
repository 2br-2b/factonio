// Define and Design in a rail workstream: a two-row mini Signal Spine from the served `framing_steps` (glyph, label,
// state word, vendor / model chip, ticking or final time), each row opening in place to its cards (from the workstream
// detail, one row from `latest` until it arrives), its Arenas and a link to its Inspector step; then the framing need,
// as a pointer to the `Needs you` stack when the scope's inbox holds it. An older gateway without `framing_steps` keeps
// the stage line and the running framing card. Served fields only.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent } from 'react'
import type { RailScope } from '../../api/host'
import { gateHref, inspectorHref } from '../../api/routes'
import { useRef } from '../../api/runtime'
import { Badge } from '../../components/Badge'
import { Glyph } from '../../components/Glyph'
import { FramingGlyph, framingStepView } from '../../components/Spine'
import { fmtDur, plural } from '../../pure/formatters'
import type { CardV2, FramingActiveV2, FramingStepV2, InboxItemV2, TaxonomyResponse, UnitNeedRefV2, WorkstreamDetailResponse, WorkstreamSummaryV2 } from '../../types/api.generated'
import { CardTime, VendorChip } from '../workstreams/Rounds'
import { NavLink } from './NavLink'
import { NeedPointer } from './NeedPointer'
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
    <NavLink key="o" href={inspectorHref(ws, null, step.phase)}>{`Open ${step.label} in Inspector`}</NavLink>,
  ]
}

interface RowProps extends PeekProps { open: boolean; id: string; onToggle: () => void }

/** One Define / Design row: glyph, label, state word, chip, time and chevron; opened, its detail in place. */
function StepRow({ open, id, onToggle, ...p }: RowProps) {
  const row = useRef<HTMLButtonElement | null>(null)
  const s = p.step
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key !== 'Escape') return
    e.preventDefault()
    e.stopPropagation()
    onToggle()
    try { row.current?.focus() } catch { /* focus is best-effort */ }
  }
  return <li className="fc2-sp-stage" data-stage={s.phase} data-status={s.status}>
    <button key="r" ref={row} type="button" className="fc2-sp-row" data-action="framing-step" data-stage={s.phase}
      aria-expanded={open ? 'true' : 'false'} aria-controls={open ? id : undefined} onClick={onToggle}>
      <FramingGlyph key="g" status={s.status} label={s.label} />
      <span key="n" className="fc2-sp-name">
        <span key="l">{s.label}</span>
        <span key="w" className="fc2-sp-word">{framingStepView(s.status).word}</span>
        {s.latest === null ? null : <VendorChip key="v" vendor={s.latest.vendor} model={s.latest.model_short} />}
      </span>
      <span key="t" className="fc2-sp-time"><StepTime step={s} /></span>
      {CHEVRON}
    </button>
    {open ? <div key="p" className="fc2-sp-peek" id={id} role="group" aria-label={`${s.label} detail`} data-stage={s.phase} onKeyDown={onKeyDown}>
      <PeekBody {...p} />
    </div> : null}
  </li>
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

/** A framing need: a pointer to its stack item when the scope's inbox holds it as needing you, else `Open in Work ↗`. */
function NeedRow({ ctx, need, item, scope, taxonomy }: { ctx: PluginContext; need: UnitNeedRefV2; item: InboxItemV2 | undefined; scope: RailScope; taxonomy: TaxonomyResponse | null }) {
  if (item?.needs_you === true) return <NeedPointer ctx={ctx} item={item} scope={scope} />
  return <p className="fc2-rws-need">
    <Badge key="b" tone="warn">{kindLabel(taxonomy, need.kind)}</Badge>
    <NavLink key="l" href={gateHref(need.item_id)}>{'Open in Work'}</NavLink>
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
  ctx: PluginContext
  ws: WorkstreamSummaryV2
  /** The inbox items in scope (a framing need points at its item by served id). */
  items: readonly InboxItemV2[]
  scope: RailScope
  taxonomy: TaxonomyResponse | null
  /** The workstream detail once read (enabled while a row is open); undefined until then. */
  detail: WorkstreamDetailResponse | undefined
  /** The opened step (one at a time), owned by the workstream so its detail read follows it. */
  open: FramingPhase | null
  onOpen: (phase: FramingPhase | null) => void
}

export function FramingRows({ ctx, ws, items, scope, taxonomy, detail, open, onOpen }: FramingProps) {
  const steps = framingStepsOf(ws)
  const active = ws.framing_active ?? null
  const needs = needsOf(ws, steps ?? []).map(n => <NeedRow key={`n/${n.item_id}`} ctx={ctx} need={n} item={items.find(i => i.id === n.item_id)} scope={scope} taxonomy={taxonomy} />)
  if (steps === null) return [<FramingLine key="f" ws={ws} />, active === null ? null : <ActiveRow key="c" active={active} />, ...needs]
  return [
    <ol key="sp" className="fc2-sp fc2-sp--framing" aria-label="Define and Design, oldest to newest">
      {steps.map(s => <StepRow key={s.phase} ws={ws.workstream} step={s} detail={detail} taxonomy={taxonomy} open={open === s.phase}
        id={domId('fs', ws.workstream, s.phase)} onToggle={() => onOpen(open === s.phase ? null : s.phase)} />)}
    </ol>,
    ...needs,
  ]
}
