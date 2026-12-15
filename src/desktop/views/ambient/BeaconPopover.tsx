import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent } from 'react'
import { revealItem } from '../../api/host'
import { inLane } from '../../api/lanes'
import { useStatusQuery, useV2Query } from '../../api/live'
import { gateHref, inspectorHref, itemHref, pageHref } from '../../api/routes'
import { getInbox, getWorkstreams, v2Key } from '../../api/v2'
import { CapabilityGate } from '../../components/Capability'
import { Glyph } from '../../components/Glyph'
import { marked } from '../../components/Marked'
import { ScreenState } from '../../components/ScreenState'
import { Spine } from '../../components/Spine'
import { plural } from '../../pure/formatters'
import type { InboxItemV2, InboxResponse, TaxonomyResponse, WorkstreamListResponse } from '../../types/api.generated'
import { typeLabel } from '../inbox/InterventionCard'
import { NavLink } from '../rail/NavLink'
import { kindLabel, stageLabels, useTaxonomy } from '../rail/railData'

/** At most this many running unit rows; the rest are counted. */
export const RUNNING_MAX = 8
export const POPOVER_REQUIRES = ['v2_inbox', 'v2_workstreams'] as const

const needPhrase = (n: number) => (n > 0 ? `${n} ${n === 1 ? 'needs' : 'need'} you` : 'Nothing needs you')

/** The title (up to two lines) over its second line (`sub`, else the served context). */
function RowText({ item, sub = item.context }: { item: InboxItemV2; sub?: string | null }) {
  return <span className="fc2-pop-text">
    <span key="t" className="fc2-nav-title">{marked(item.title)}</span>
    {sub ? <span key="c" className="fc2-pop-sub">{marked(sub)}</span> : null}
  </span>
}

/** A being-handled row: watched where it lives (`↗`). */
function ItemRow({ item, onNavigate }: { item: InboxItemV2; onNavigate: () => void }) {
  return <li>
    <NavLink className="fc2-nav-row fc2-pop-row" href={itemHref(item)} onNavigate={onNavigate}>
      <span key="b" className="fc2-tone" data-tone="muted"><Glyph kind="ring" /></span>
      <RowText key="t" item={item} />
    </NavLink>
  </li>
}

/** A needs-you row's second line: a blocked card's type (its card says the rest), else the kind and served context. */
const needSub = (item: InboxItemV2, taxonomy: TaxonomyResponse | null) => (item.kind === 'reply_blocked'
  ? typeLabel(item, taxonomy ?? undefined)
  : [kindLabel(taxonomy, item.kind), item.context].filter(Boolean).join(' · '))

/** A needs-you row: closes the popover and reveals the item in the sidebar (`This chat` when served in the focused
 *  chat, else `All chats`); the canvas never changes. */
function NeedRow({ ctx, item, taxonomy, onReveal }: { ctx: PluginContext; item: InboxItemV2; taxonomy: TaxonomyResponse | null; onReveal: () => void }) {
  const reveal = () => {
    onReveal()
    revealItem(ctx, item.id, item.in_session === true ? 'session' : 'global')
  }
  return <li>
    <button type="button" className="fc2-nav-row fc2-pop-row" data-action="reveal-item" data-id={item.id} onClick={reveal}>
      <span key="g" className="fc2-tone" data-tone="warn"><Glyph kind="dia" label="Needs you" /></span>
      <RowText key="t" item={item} sub={needSub(item, taxonomy)} />
    </button>
  </li>
}

const RUNNING_HREF = pageHref({ tab: 'work', status: 'in_progress' })

/** "and N more" from the served total; a stale total below what is listed still points at the rest on `has_more`. */
function moreText(total: number | null, shown: number, hasMore: boolean): string | null {
  const more = total === null ? 0 : total - shown
  if (more > 0) return `and ${more} more in Work`
  return hasMore ? 'More in Work' : null
}

/** Up to 8 running units from page 1 of `/v2/workstreams`; the count is `/status.attention.running_count`
 *  (`total`, null while the store is unreadable), never the paginated page. */
function Running({ ctx, taxonomy, total, onNavigate }: { ctx: PluginContext; taxonomy: TaxonomyResponse | null; total: number | null; onNavigate: () => void }) {
  const { query, paused } = useV2Query<WorkstreamListResponse>(ctx, {
    queryKey: v2Key('workstreams', 'global', 'in_progress'),
    queryFn: () => getWorkstreams(ctx, { scope: 'global', status: 'in_progress' }),
  })
  return <ScreenState query={query} paused={paused}>
    {data => {
      const rows = data.workstreams.flatMap(ws => ws.units.filter(u => u.state === 'running').map(u => ({ ws, u })))
      if (rows.length === 0 && (total ?? 0) === 0 && !data.has_more) return null
      const shown = rows.slice(0, RUNNING_MAX)
      const more = moreText(total, shown.length, data.has_more || rows.length > shown.length)
      return [
        <h3 key="h" className="fc2-pop-h">{total === null ? 'Running' : `Running · ${total}`}</h3>,
        <ul key="l" className="fc2-pop-list">
          {shown.map(({ ws, u }) => <li key={`${ws.workstream}/${u.key}`}>
            <NavLink className="fc2-nav-row fc2-pop-row" href={inspectorHref(ws.workstream, u.key)} onNavigate={onNavigate}>
              <Spine key="s" states={u.spine} labels={stageLabels(taxonomy)} />
              <span key="t" className="fc2-pop-text">
                <span key="t" className="fc2-nav-title">{u.title}</span>
                <span key="w" className="fc2-pop-sub">{ws.title}</span>
              </span>
            </NavLink>
          </li>)}
        </ul>,
        more === null ? null : <p key="more" className="fc2-pop-sub fc2-pop-more"><NavLink href={RUNNING_HREF} onNavigate={onNavigate}>{more}</NavLink></p>,
      ]
    }}
  </ScreenState>
}

function InboxRows({ ctx, inbox, taxonomy, onNavigate }: { ctx: PluginContext; inbox: InboxResponse; taxonomy: TaxonomyResponse | null; onNavigate: () => void }) {
  const need = inLane(inbox.items, 'needs_you')
  const handled = inLane(inbox.items, 'handled')
  return [
    <div key="head" className="fc2-pop-head">
      <h2 key="t" className="fc2-pop-title">{needPhrase(inbox.summary.need_you_count)}</h2>
      <span key="s" className="fc2-pop-sub">{'All chats, all repositories'}</span>
      <NavLink key="o" href={pageHref({ tab: 'work' })} onNavigate={onNavigate}>{'Open page'}</NavLink>
    </div>,
    need.length > 0 ? <ul key="need" className="fc2-pop-list">{need.map(i => <NeedRow key={i.id} ctx={ctx} item={i} taxonomy={taxonomy} onReveal={onNavigate} />)}</ul> : null,
    handled.length > 0 ? <h3 key="hh" className="fc2-pop-h">{'Being handled · nothing needed from you'}</h3> : null,
    handled.length > 0 ? <ul key="handled" className="fc2-pop-list">{handled.map(i => <ItemRow key={i.id} item={i} onNavigate={onNavigate} />)}</ul> : null,
  ]
}

/** `N maintenance items ↗` (served `maintenance_count`), one quiet line at the foot: Work with the first maintenance
 * item selected (its section opens); absent at zero or on a gateway that serves no count. */
function MaintenanceLink({ inbox, onNavigate }: { inbox: InboxResponse | undefined; onNavigate: () => void }) {
  const n = inbox?.summary.maintenance_count ?? 0
  if (inbox === undefined || n <= 0) return null
  const first = inLane(inbox.items, 'maintenance')[0]
  return <p className="fc2-pop-sub fc2-pop-more" data-note="maintenance">
    <NavLink href={first === undefined ? pageHref({ tab: 'work' }) : gateHref(first.id)} onNavigate={onNavigate}>{plural(n, 'maintenance item', 'maintenance items')}</NavLink>
  </p>
}

function PopoverContent({ ctx, total, onNavigate }: { ctx: PluginContext; total: number | null; onNavigate: () => void }) {
  const taxonomy = useTaxonomy(ctx)
  const { query, paused } = useV2Query<InboxResponse>(ctx, { queryKey: v2Key('inbox', 'global'), queryFn: () => getInbox(ctx, { scope: 'global' }) })
  return [
    <ScreenState key="inbox" query={query} paused={paused}>{data => <InboxRows ctx={ctx} inbox={data} taxonomy={taxonomy} onNavigate={onNavigate} />}</ScreenState>,
    <Running key="run" ctx={ctx} taxonomy={taxonomy} total={total} onNavigate={onNavigate} />,
    <MaintenanceLink key="maint" inbox={query.data} onNavigate={onNavigate} />,
  ]
}

/**
 * The global Inbox popover the Beacon opens: need-you rows, "Being handled", and up to 8 running units. A needs-you
 * row reveals its item in the sidebar and closes; a `↗` row navigates and closes; Escape closes and hands focus back
 * to the Beacon (`onClose`).
 */
export function BeaconPopover({ ctx, onClose, onNavigate, popRef }: { ctx: PluginContext; onClose: () => void; onNavigate: () => void; popRef: { current: HTMLDivElement | null } }) {
  const { status } = useStatusQuery(ctx)
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key !== 'Escape') return
    e.preventDefault()
    e.stopPropagation()
    onClose()
  }
  return <div ref={popRef} className="fc2-root fc2-pop" id="fc2-beacon-pop" role="dialog" aria-label="Global inbox" tabIndex={-1} onKeyDown={onKeyDown}>
    <CapabilityGate status={status} requires={POPOVER_REQUIRES} surface="The global Inbox">
      {() => <PopoverContent ctx={ctx} total={status.data?.attention?.running_count ?? null} onNavigate={onNavigate} />}
    </CapabilityGate>
  </div>
}
