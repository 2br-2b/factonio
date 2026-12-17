import type { PluginContext } from '@hermes/plugin-sdk'
import type { Disclosure } from '../../api/host'
import { useState } from '../../api/runtime'
import { Badge, TONE_GLYPH, pausedGlyph } from '../../components/Badge'
import { DoneSection, isDone, splitDone } from '../../components/DoneSection'
import type { InboxItemV2, TaxonomyResponse, UnitSummaryV2, WorkstreamDetailResponse, WorkstreamSummaryV2 } from '../../types/api.generated'
import type { ScreenQuery } from '../../components/ScreenState'
import { WorkstreamDecisions } from './Decisions'
import { FramingRows, framingRunning } from './FramingRows'
import type { FramingPhase } from './FramingRows'
import { doneId, doneOpenRule, unitId, unitOpenRule, useWorkstreamDetail, workstreamOpenRule } from './railData'
import { UnitRow } from './UnitRow'
import { domId } from './UnitSpine'
import { WorkstreamMenu, noUnitsCopy } from './WorkstreamMenu'

const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>

/** A `Show unit` request: open that unit's section, scroll its row into view and focus it. */
export interface ShownUnit { readonly workstream: string; readonly id: string; readonly at: number }

interface SectionProps {
  ctx: PluginContext
  ws: WorkstreamSummaryV2
  items: readonly InboxItemV2[]
  taxonomy: TaxonomyResponse | null
  /** The rail's status-keyed open/closed overrides (workstreams, units, stages). */
  open: Disclosure
  shown: ShownUnit | null
}

/** Whether `u` is open: its default from served `activity`, unless an override made at that activity applies. */
const unitOpen = (open: Disclosure, workstream: string, u: UnitSummaryV2) => open.isOpen(unitId(workstream, u.key), ...unitOpenRule(u))

/** Served running work: a running card, unit or Define / Design step. */
const isRunning = (ws: WorkstreamSummaryV2) => ws.running_count > 0 || ws.units.some(u => u.state === 'running') || framingRunning(ws)

/** The row under the title, open or collapsed: the served status (its tone glyph in the gutter under the chevron) and
 * served reason, `· Quick` for a served Quick workstream, then `Units x/y` done at its end (omitted with no units). A
 * collapsed workstream with running work and no tone glyph shows the one stock spinner there (a served paused one the
 * two-bar glyph instead); open, its running phase
 * or unit carries it. */
const statusGlyph = (ws: WorkstreamSummaryV2, open: boolean) => pausedGlyph(ws.paused) ?? TONE_GLYPH[ws.tone] ?? (!open && isRunning(ws) ? 'spin' : null)

function Meta({ ws, open }: { ws: WorkstreamSummaryV2; open: boolean }) {
  const total = ws.planned_units ?? ws.units.length
  const reason = typeof ws.status_reason === 'string' && ws.status_reason.trim() !== '' ? ws.status_reason : null
  const glyph = statusGlyph(ws, open)
  return <div className="fc2-rws-meta">
    <Badge key="s" tone={ws.tone} glyph={glyph}>{reason === null ? ws.status_label : `${ws.status_label} \u00b7 ${reason}`}</Badge>
    {ws.mode === 'quick' ? <span key="q" className="fc2-rws-mode">{'\u00b7 Quick'}</span> : null}
    {total === 0 ? null : <span key="n" className="fc2-rws-count" aria-label={`${ws.done_units} of ${total} units done`}>{'Units '}<b>{`${ws.done_units}/${total}`}</b></span>}
  </div>
}

type UnitsProps = SectionProps & { units: readonly UnitSummaryV2[]; detail: ScreenQuery<WorkstreamDetailResponse>; paused: boolean }

function Units({ ctx, ws, units, items, taxonomy, open, detail, paused, shown }: UnitsProps) {
  return <ul className="fc2-rws-units">
    {units.map(u => {
      const id = unitId(ws.workstream, u.key)
      const [status, fallback] = unitOpenRule(u)
      return <UnitRow key={u.key} ctx={ctx} workstream={ws.workstream} unit={u} id={id} detail={detail} paused={paused} item={items.find(i => i.id === u.need?.item_id)}
        taxonomy={taxonomy} open={open.isOpen(id, status, fallback)} onOpen={next => open.set(id, status, fallback, next)} disclosure={open} focus={shown?.id === id ? shown.at : null} />
    })}
  </ul>
}

/** The served units not done, then the trailing `Done · N` (its open state a status-keyed override at its mix). */
function UnitGroups(p: Omit<UnitsProps, 'units'>) {
  const { rest, done } = splitDone(p.ws.units)
  const [mix, fallback] = doneOpenRule(p.ws)
  const id = doneId(p.ws.workstream)
  const open = p.open.isOpen(id, mix, fallback)
  return [
    rest.length > 0 ? <Units key="u" {...p} units={rest} /> : null,
    mix === 'none' ? null : <DoneSection key="d" id={domId('done', p.ws.workstream)} count={done.length} open={open} onToggle={() => p.open.set(id, mix, fallback, !open)}>
      <Units {...p} units={done} />
    </DoneSection>,
  ]
}

/**
 * An open section, from the list summary: Define and Design, the unit rows or the empty copy, then its Decisions. The
 * one workstream detail query (shared by its rows) is enabled only while one of its visible units (a collapsed Done
 * hides its own) or framing rows is open: closed or hidden rows never read it.
 */
function Body(p: SectionProps) {
  const [framing, setFraming] = useState<FramingPhase | null>(null)
  const doneShown = p.open.isOpen(doneId(p.ws.workstream), ...doneOpenRule(p.ws))
  const visible = doneShown ? p.ws.units : p.ws.units.filter(u => !isDone(u))
  const anyOpen = framing !== null || visible.some(u => unitOpen(p.open, p.ws.workstream, u))
  const { query, paused } = useWorkstreamDetail(p.ctx, p.ws.workstream, anyOpen)
  return <div className="fc2-rws-body">
    <FramingRows key="r" ws={p.ws} items={p.items} taxonomy={p.taxonomy} detail={query.data} open={framing} onOpen={setFraming} />
    {p.ws.units.length > 0 ? <UnitGroups key="u" {...p} detail={query} paused={paused} />
      : framingRunning(p.ws) ? null : <p key="e" className="fc2-rws-sum">{noUnitsCopy(p.ws.framing)}</p>}
    <WorkstreamDecisions key="d" ctx={p.ctx} workstream={p.ws.workstream} count={p.ws.human_decision_count} id={domId('wd', p.ws.workstream)} />
  </div>
}

/** A workstream card: its head plate (the collapsible title, open by default until served `done`; a manual choice, or
 * a `Show unit`, holds while its served status does; the menu; the status row) over its paper body (framing, unit
 * cards, the Decisions foot). */
export function RailWorkstream(p: SectionProps) {
  const [status, fallback] = workstreamOpenRule(p.ws)
  const open = p.open.isOpen(p.ws.workstream, status, fallback)
  const setOpen = (next: boolean) => p.open.set(p.ws.workstream, status, fallback, next)
  return <section className="fc2-rws" data-ws={p.ws.workstream} data-status={p.ws.status}>
    <div key="c" className="fc2-rws-cap">
      <div key="h" className="fc2-rws-head">
        <h3 key="t" className="fc2-rws-title">
          <button type="button" className="fc2-rws-toggle" data-action="toggle-ws" aria-expanded={open ? 'true' : 'false'} onClick={() => setOpen(!open)}>
            {CHEVRON}
            <span key="t" className="fc2-rws-name">{p.ws.title}</span>
          </button>
        </h3>
        <WorkstreamMenu key="m" ctx={p.ctx} ws={p.ws} />
      </div>
      <Meta key="s" ws={p.ws} open={open} />
    </div>
    {open ? <Body key="b" {...p} /> : null}
  </section>
}
