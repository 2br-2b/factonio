import type { PluginContext } from '@hermes/plugin-sdk'
import type { Disclosure, RailScope } from '../../api/host'
import { useState } from '../../api/runtime'
import { Badge } from '../../components/Badge'
import type { InboxItemV2, TaxonomyResponse, UnitSummaryV2, WorkstreamDetailResponse, WorkstreamSummaryV2 } from '../../types/api.generated'
import type { ScreenQuery } from '../../components/ScreenState'
import { WorkstreamDecisions } from './Decisions'
import { FramingRows, framingRunning } from './FramingRows'
import type { FramingPhase } from './FramingRows'
import { unitId, unitOpenRule, useWorkstreamDetail, workstreamOpenRule } from './railData'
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
  /** The rail's scope (a framing pointer reveals its stack item there). */
  scope: RailScope
  taxonomy: TaxonomyResponse | null
  /** The rail's status-keyed open/closed overrides (workstreams, units, stages). */
  open: Disclosure
  shown: ShownUnit | null
}

/** Whether `u` is open: its default from served `activity`, unless an override made at that activity applies. */
const unitOpen = (open: Disclosure, workstream: string, u: UnitSummaryV2) => open.isOpen(unitId(workstream, u.key), ...unitOpenRule(u))

/** The header's served status and served reason (`Waiting · Between units`; the stock spinner while served
 * `in_progress`) and `x/y` units done (the count is omitted with no units), open or collapsed. */
function Meta({ ws }: { ws: WorkstreamSummaryV2 }) {
  const total = ws.planned_units ?? ws.units.length
  const reason = typeof ws.status_reason === 'string' && ws.status_reason.trim() !== '' ? ws.status_reason : null
  return <span className="fc2-rws-meta" data-reason={reason === null ? undefined : 'true'}>
    <Badge key="s" tone={ws.tone} glyph={ws.status === 'in_progress' ? 'spin' : undefined}>{reason === null ? ws.status_label : `${ws.status_label} \u00b7 ${reason}`}</Badge>
    {total === 0 ? null : <span key="n" className="fc2-rws-count" aria-label={`${ws.done_units} of ${total} units done`}>{`${ws.done_units}/${total}`}</span>}
  </span>
}

type UnitsProps = SectionProps & { detail: ScreenQuery<WorkstreamDetailResponse>; paused: boolean }

function Units({ ctx, ws, items, scope, taxonomy, open, detail, paused, shown }: UnitsProps) {
  return <ul className="fc2-rws-units">
    {ws.units.map(u => {
      const id = unitId(ws.workstream, u.key)
      const [status, fallback] = unitOpenRule(u)
      return <UnitRow key={u.key} ctx={ctx} workstream={ws.workstream} unit={u} id={id} detail={detail} paused={paused} item={items.find(i => i.id === u.need?.item_id)} scope={scope}
        taxonomy={taxonomy} open={open.isOpen(id, status, fallback)} onOpen={next => open.set(id, status, fallback, next)} disclosure={open} focus={shown?.id === id ? shown.at : null} />
    })}
  </ul>
}

/**
 * An open section, from the list summary: Define and Design, the unit rows or the empty copy, then its Decisions. The
 * one workstream detail query (shared by its rows) is enabled only while one of its units or framing rows is open:
 * closed rows never read it.
 */
function Body(p: SectionProps) {
  const [framing, setFraming] = useState<FramingPhase | null>(null)
  const anyOpen = framing !== null || p.ws.units.some(u => unitOpen(p.open, p.ws.workstream, u))
  const { query, paused } = useWorkstreamDetail(p.ctx, p.ws.workstream, anyOpen)
  return <div className="fc2-rws-body">
    <FramingRows key="r" ctx={p.ctx} ws={p.ws} items={p.items} scope={p.scope} taxonomy={p.taxonomy} detail={query.data} open={framing} onOpen={setFraming} />
    {p.ws.units.length > 0 ? <Units key="u" {...p} detail={query} paused={paused} />
      : framingRunning(p.ws) ? null : <p key="e" className="fc2-rws-sum">{noUnitsCopy(p.ws.framing)}</p>}
    <WorkstreamDecisions key="d" ctx={p.ctx} workstream={p.ws.workstream} count={p.ws.human_decision_count} id={domId('wd', p.ws.workstream)} />
  </div>
}

/** A workstream: a collapsible header (open by default until served `done`; a manual choice, or a `Show unit`, holds
 * while its served status does), its framing and its unit disclosure rows. */
export function RailWorkstream(p: SectionProps) {
  const [status, fallback] = workstreamOpenRule(p.ws)
  const open = p.open.isOpen(p.ws.workstream, status, fallback)
  const setOpen = (next: boolean) => p.open.set(p.ws.workstream, status, fallback, next)
  return <section className="fc2-rws" data-ws={p.ws.workstream} data-status={p.ws.status}>
    <div key="h" className="fc2-rws-head">
      <h3 key="t" className="fc2-rws-title">
        <button type="button" className="fc2-rws-toggle" data-action="toggle-ws" aria-expanded={open ? 'true' : 'false'} onClick={() => setOpen(!open)}>
          {CHEVRON}
          <span key="t" className="fc2-rws-name" title={p.ws.status === 'in_progress' ? p.ws.title : undefined}>{p.ws.title}</span>
        </button>
      </h3>
      <Meta key="s" ws={p.ws} />
      <WorkstreamMenu key="m" ctx={p.ctx} ws={p.ws} />
    </div>
    {open ? <Body key="b" {...p} /> : null}
  </section>
}
