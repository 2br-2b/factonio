import type { PluginContext } from '@hermes/plugin-sdk'
import type { RailScope } from '../../api/host'
import { useEffect, useState } from '../../api/runtime'
import { Badge } from '../../components/Badge'
import type { InboxItemV2, TaxonomyResponse, WorkstreamDetailResponse, WorkstreamSummaryV2 } from '../../types/api.generated'
import type { ScreenQuery } from '../../components/ScreenState'
import { WorkstreamDecisions } from './Decisions'
import { FramingRows, framingRunning } from './FramingRows'
import type { FramingPhase } from './FramingRows'
import { ACTIVE_STATUSES, useWorkstreamDetail } from './railData'
import { UnitRow } from './UnitRow'
import { domId } from './UnitSpine'
import { WorkstreamMenu, noUnitsCopy } from './WorkstreamMenu'

const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>

/** The rail's persisted set of open units (`unitId`s), shared by every section. */
export interface OpenUnits {
  has(id: string): boolean
  toggle(id: string): void
}

/** A `Show unit` request: open that unit's section, scroll its row into view and focus it. */
export interface ShownUnit { readonly workstream: string; readonly id: string; readonly at: number }

interface SectionProps {
  ctx: PluginContext
  ws: WorkstreamSummaryV2
  items: readonly InboxItemV2[]
  /** The rail's scope (a framing pointer reveals its stack item there). */
  scope: RailScope
  taxonomy: TaxonomyResponse | null
  open: OpenUnits
  /** Pane >= 560px: an open unit shows two columns (placement only). */
  wide: boolean
  shown: ShownUnit | null
}

/** A unit's identity across workstreams (unit keys repeat between workstreams). */
export const unitId = (workstream: string, unitKey: string) => `${workstream}\u0000${unitKey}`

/** The header's served status (with the stock spinner while served `in_progress`) and `x/y` units done (the count is
 * omitted with no units), open or collapsed. */
function Meta({ ws }: { ws: WorkstreamSummaryV2 }) {
  const total = ws.planned_units ?? ws.units.length
  return <span className="fc2-rws-meta">
    <Badge key="s" tone={ws.tone} glyph={ws.status === 'in_progress' ? 'spin' : undefined}>{ws.status_label}</Badge>
    {total === 0 ? null : <span key="n" className="fc2-rws-count" aria-label={`${ws.done_units} of ${total} units done`}>{`${ws.done_units}/${total}`}</span>}
  </span>
}

/** The `at` of a `Show unit` aimed at this section, else null. */
const shownAt = (p: Pick<SectionProps, 'ws' | 'shown'>) => (p.shown?.workstream === p.ws.workstream ? p.shown.at : null)

type UnitsProps = SectionProps & { detail: ScreenQuery<WorkstreamDetailResponse>; paused: boolean }

function Units({ ctx, ws, items, scope, taxonomy, open, wide, detail, paused, shown }: UnitsProps) {
  return <ul className="fc2-rws-units">
    {ws.units.map(u => {
      const id = unitId(ws.workstream, u.key)
      return <UnitRow key={u.key} ctx={ctx} workstream={ws.workstream} unit={u} id={id} detail={detail} paused={paused} item={items.find(i => i.id === u.need?.item_id)} scope={scope}
        taxonomy={taxonomy} open={open.has(id)} onToggle={() => open.toggle(id)} wide={wide} focus={shown?.id === id ? shown.at : null} />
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
  const anyOpen = framing !== null || p.ws.units.some(u => p.open.has(unitId(p.ws.workstream, u.key)))
  const { query, paused } = useWorkstreamDetail(p.ctx, p.ws.workstream, anyOpen)
  return <div className="fc2-rws-body">
    <FramingRows key="r" ctx={p.ctx} ws={p.ws} items={p.items} scope={p.scope} taxonomy={p.taxonomy} detail={query.data} open={framing} onOpen={setFraming} />
    {p.ws.units.length > 0 ? <Units key="u" {...p} detail={query} paused={paused} />
      : framingRunning(p.ws) ? null : <p key="e" className="fc2-rws-sum">{noUnitsCopy(p.ws.framing)}</p>}
    <WorkstreamDecisions key="d" ctx={p.ctx} workstream={p.ws.workstream} count={p.ws.human_decision_count} id={domId('wd', p.ws.workstream)} />
  </div>
}

/** A workstream: a collapsible header (open by default while active, or once a unit in it is shown), its framing
 * and its unit disclosure rows. */
export function RailWorkstream(p: SectionProps) {
  const [open, setOpen] = useState(() => ACTIVE_STATUSES.has(p.ws.status))
  const at = shownAt(p)
  useEffect(() => { if (at !== null) setOpen(true) }, [at])
  return <section className="fc2-rws" data-ws={p.ws.workstream} data-status={p.ws.status}>
    <div key="h" className="fc2-rws-head">
      <h3 key="t" className="fc2-rws-title">
        <button type="button" className="fc2-rws-toggle" data-action="toggle-ws" aria-expanded={open ? 'true' : 'false'} onClick={() => setOpen(o => !o)}>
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
