import type { PluginContext } from '@hermes/plugin-sdk'
import { inLane } from '../../api/lanes'
import { RAIL_SCOPES, clearRailFocus, focusedSessionAtom, onRailFocus, readRailFocus, usePersistedChoice, usePersistedSet } from '../../api/host'
import type { RailFocus, RailScope } from '../../api/host'
import { useStatusQuery } from '../../api/live'
import { pageHref } from '../../api/routes'
import { useEffect, useRef, useState, useValue } from '../../api/runtime'
import { parseV2Error, missingCapabilities } from '../../api/v2'
import { CapabilityNotice } from '../../components/Capability'
import { ScreenState } from '../../components/ScreenState'
import type { ScreenQuery } from '../../components/ScreenState'
import { Seg } from '../../components/Seg'
import type { InboxResponse, TaxonomyResponse, WorkstreamListResponse, WorkstreamSummaryV2 } from '../../types/api.generated'
import { NavLink } from './NavLink'
import { BeingHandled, Maintenance, NeedsStack, isMarked } from './NeedsStack'
import { RailWorkstream, unitId } from './RailWorkstream'
import type { OpenUnits, ShownUnit } from './RailWorkstream'
import { ACTIVE_STATUSES, useRailRead, useSessionInbox, useTaxonomy } from './railData'

/** From this pane width an open unit shows two columns (placement only; the open/selected state is the same). */
export const TWO_COLUMN_MIN_PX = 560
/** Open units, and open inbox items (`rail.items`), remembered across rail remounts (`ctx.storage` `rail.open`, most
 * recent kept). */
const OPEN_MAX = 24
export const RAIL_REQUIRES = ['v2_workstreams', 'v2_inbox'] as const
const FILTERS = ['active', 'all'] as const
const WHERE: Readonly<Record<RailScope, string>> = { session: 'in this chat', global: 'in any chat' }

type PaneBox = { contentRect: { width: number }; borderBoxSize?: ReadonlyArray<{ inlineSize: number }> }

/** The rail root's own (border-box) width: its vertical scrollbar never narrows the pane it measures. */
const boxWidth = (e: PaneBox | undefined) => e?.borderBoxSize?.[0]?.inlineSize ?? e?.contentRect.width

/** The pane's width (0 until measured), from a ResizeObserver on the rail root. */
function usePaneWidth() {
  const el = useRef<HTMLDivElement | null>(null)
  const [width, setWidth] = useState(0)
  // Re-observed after every render: a host that rebuilds DOM nodes hands over a new element each time.
  useEffect(() => {
    const node = el.current
    const RO = globalThis.ResizeObserver
    if (node === null || typeof RO !== 'function') return undefined
    const ro = new RO(entries => {
      const w = boxWidth(entries[0])
      if (typeof w === 'number' && Number.isFinite(w)) setWidth(Math.round(w))
    })
    ro.observe(node)
    return () => ro.disconnect()
  })
  return { ref: el, width }
}

/** The pending `rail.focus` reveal: read at mount and whenever `revealItem` stores one; `done` consumes it. */
function useRailFocus(ctx: PluginContext) {
  const [focus, setFocus] = useState<RailFocus | null>(() => readRailFocus(ctx))
  useEffect(() => onRailFocus(() => setFocus(readRailFocus(ctx))), [ctx])
  const done = () => {
    clearRailFocus(ctx)
    setFocus(null)
  }
  return { focus, done }
}

/**
 * True only when a successful inbox read lists its items and none serves `id` as needing you. A failed read (an
 * error result carrying the cached list, or no list at all) proves nothing, so the reveal stays pending.
 */
const confirmsAbsent = (answer: unknown, id: string): boolean => {
  const r = answer as { data?: { items?: unknown }; isError?: unknown; isSuccess?: unknown; error?: unknown } | null
  const items = r?.data?.items
  if (r === null || r.isError === true || r.isSuccess === false || r.error != null || !Array.isArray(items)) return false
  return !items.some((i: unknown) => {
    const row = i as { id?: unknown; needs_you?: unknown } | null
    return row?.id === id && row.needs_you === true
  })
}

/** True when a successful read that settled after the reveal (`at`) is the query's current answer. */
const settledAfter = (q: unknown, at: number): boolean => {
  const r = q as { isSuccess?: unknown; isFetching?: unknown; dataUpdatedAt?: unknown } | null
  return r !== null && r.isSuccess === true && r.isFetching !== true && typeof r.dataUpdatedAt === 'number' && r.dataUpdatedAt > at
}

/**
 * A reveal starts a fresh inbox read (TanStack's `refetch` cancels one already in flight); the reveal whose fresh
 * read, or any later settled successful read of the feed, lists its items without its item is returned, so that
 * request expires rather than waiting forever. A failed or rejected read keeps it pending until the feed recovers.
 */
function useAbsentReveal(focus: RailFocus | null, query: { refetch(): Promise<unknown> }): number | null {
  const [absent, setAbsent] = useState<number | null>(null)
  const queryRef = useRef(query)
  useEffect(() => { queryRef.current = query })
  const at = focus?.at ?? null
  const id = focus?.itemId ?? null
  useEffect(() => {
    const q = queryRef.current
    if (at === null || id === null || typeof q.refetch !== 'function') return undefined
    let live = true
    q.refetch().then(answer => { if (live && confirmsAbsent(answer, id)) setAbsent(at) }, () => undefined)
    return () => { live = false }
  }, [at, id])
  const recovered = at !== null && id !== null && settledAfter(query, at) && confirmsAbsent(query, id)
  useEffect(() => { if (recovered) setAbsent(at) }, [recovered, at])
  return absent
}

const activeCount = (counts: Readonly<Record<string, number>>) => [...ACTIVE_STATUSES].reduce((n, s) => n + (counts[s] ?? 0), 0)

interface ListProps {
  ctx: PluginContext
  scope: RailScope
  filter: string
  data: WorkstreamListResponse
  taxonomy: TaxonomyResponse | null
  wide: boolean
}

interface WorkstreamsProps extends ListProps { items: InboxResponse['items']; open: OpenUnits; shown: ShownUnit | null }

/** The workstreams the top bar's `Active | All` filter shows (a shown unit's workstream always listed); grouped
 * `In this chat` / `Other chats` when the server marked them. */
function Workstreams({ ctx, scope, filter, data, taxonomy, wide, items, open, shown }: WorkstreamsProps) {
  const list = data.workstreams.filter(ws => filter === 'all' || ACTIVE_STATUSES.has(ws.status) || ws.workstream === shown?.workstream)
  const section = (ws: WorkstreamSummaryV2) => <RailWorkstream key={ws.workstream} ctx={ctx} ws={ws} items={items} scope={scope} taxonomy={taxonomy} open={open} wide={wide} shown={shown} />
  const group = (label: string, rows: readonly WorkstreamSummaryV2[]) => (rows.length === 0 ? [] : [<h4 key={label} className="fc2-rail-group">{label}</h4>, ...rows.map(section)])
  const body = scope === 'global' && isMarked(list)
    ? [...group('In this chat', list.filter(w => w.in_session === true)), ...group('Other chats', list.filter(w => w.in_session !== true))]
    : list.map(section)
  return [
    list.length === 0 ? <p key="none" className="fc2-rail-calm">{`Nothing is moving ${WHERE[scope]}. Describe a goal in chat to start a workstream.`}</p> : null,
    ...body,
    data.has_more ? <NavLink key="more" className="fc2-nav-link fc2-rail-more" href={pageHref({ tab: 'work' })}>{'More in page'}</NavLink> : null,
  ]
}

interface CockpitProps extends ListProps {
  box: InboxResponse
  reveal: RailFocus | null
  absent: number | null
  onRevealed: () => void
  onOtherChats: () => void
}

/** The persisted open units (`rail.open`) and the latest `Show unit`, which opens that unit in place. */
function useUnits(ctx: PluginContext) {
  const open = usePersistedSet(ctx, 'rail.open', OPEN_MAX)
  const [shown, setShown] = useState<ShownUnit | null>(null)
  const show = (workstream: string, unitKey: string) => {
    const id = unitId(workstream, unitKey)
    open.add(id)
    setShown({ workstream, id, at: Date.now() })
  }
  return { open, shown, show }
}

/** The scoped body: `Needs you`, `Being handled · N`, `Maintenance · N`, then the workstreams (items by served
 * lane); an empty scope is the idle card. */
function Cockpit({ box, reveal, absent, onRevealed, onOtherChats, ...list }: CockpitProps) {
  const units = useUnits(list.ctx)
  const open = usePersistedSet(list.ctx, 'rail.items', OPEN_MAX)
  const lanes = usePersistedSet(list.ctx, 'rail.lanes', 2)
  const outside = list.scope === 'session' ? box.summary.outside_need_you_count ?? null : null
  const stack = <NeedsStack key="needs" ctx={list.ctx} items={inLane(box.items, 'needs_you')} scope={list.scope} outside={outside} onOtherChats={onOtherChats}
    taxonomy={list.taxonomy} reveal={reveal} absent={absent} onRevealed={onRevealed} onShowUnit={units.show} open={open} />
  if (list.data.total_count === 0 && box.items.length === 0) {
    return <div className="fc2-rail-list">
      {stack}
      <div key="idle" className="fc2-rail-empty" data-note="idle">
        <h3 key="h" className="fc2-calm-title">{list.scope === 'session' ? 'No workstreams in this chat yet' : 'No workstreams yet'}</h3>
        <p key="p" className="fc2-help">{'Describe a goal in chat to start one. Gates that need you appear here and on the Beacon.'}</p>
      </div>
    </div>
  }
  return <div className="fc2-rail-list">
    {stack}
    <BeingHandled key="handled" ctx={list.ctx} items={inLane(box.items, 'handled')} taxonomy={list.taxonomy} onShowUnit={units.show} open={open} lanes={lanes} />
    <Maintenance key="maintenance" ctx={list.ctx} items={inLane(box.items, 'maintenance')} taxonomy={list.taxonomy} onShowUnit={units.show} open={open} lanes={lanes} />
    <Workstreams key="ws" {...list} items={box.items} open={units.open} shown={units.shown} />
  </div>
}

type Status = ReturnType<typeof useStatusQuery>['status']['data']

/** `This chat · N` (the session's served count; disabled with no focused chat) and `All · N` (`/status`). */
const scopeOptions = (focused: string | null, session: InboxResponse | undefined, status: Status) => [
  { value: 'session', label: 'This chat', count: focused === null ? null : session?.summary.need_you_count ?? null, need: true, disabled: focused === null },
  { value: 'global', label: 'All', count: status?.attention?.need_you_count ?? null, need: true },
]

/** `Active · N` and `All · N` from the served workstream list; no counts while it loads. */
const filterOptions = (data: WorkstreamListResponse | undefined) => [
  { value: 'active', label: 'Active', count: data === undefined ? null : activeCount(data.counts) },
  { value: 'all', label: 'All', count: data?.total_count ?? null },
]

/**
 * The persisted scope (`rail.scope`); no focused chat forces `All`. A reveal shows the scope that holds its
 * item at once and persists it, once per reveal (`at`); a manual choice cancels the pending reveal and wins.
 */
function useScope(ctx: PluginContext, focused: string | null, focus: RailFocus | null, cancelReveal: () => void) {
  const [chosen, setScope] = usePersistedChoice(ctx, 'rail.scope', RAIL_SCOPES, 'session')
  const [applied, setApplied] = useState<number | null>(null)
  const pending = focus !== null && focus.at !== applied ? focus : null
  const at = pending?.at ?? null
  const scope = pending?.scope ?? null
  useEffect(() => {
    if (at === null || scope === null) return
    setApplied(at)
    if (focused !== null && scope !== chosen) setScope(scope)
  }, [at, scope, focused, chosen, setScope])
  const choose = (next: string) => {
    if (focus !== null) cancelReveal()
    setScope(next)
  }
  const wanted = pending === null ? chosen as RailScope : pending.scope
  return [focused === null ? 'global' : wanted, choose] as const
}

/** `[capability]` when its read failed with `404` / `405` (an older backend without the route); never a 5xx or network error. */
const refusedRoute = (query: ScreenQuery<unknown>, capability: string): string[] => {
  const code = query.isError ? parseV2Error(query.error).status : null
  return code === 404 || code === 405 ? [capability] : []
}

/** The rail capabilities a loaded `/status` lacks, else those a rail read's `404` / `405` proves missing. */
function railMissing(status: Status, ws: ScreenQuery<unknown>, inbox: ScreenQuery<unknown>): string[] {
  const advertised = status === undefined ? [] : missingCapabilities(status, RAIL_REQUIRES)
  return advertised.length > 0 ? advertised : [...refusedRoute(ws, 'v2_workstreams'), ...refusedRoute(inbox, 'v2_inbox')]
}

/** Every read mounts at once: the rail renders from its own reads while `/status` is pending or failed. */
function ScopedRail({ ctx, focused, wide }: { ctx: PluginContext; focused: string | null; wide: boolean }) {
  const { status } = useStatusQuery(ctx)
  const { focus, done } = useRailFocus(ctx)
  const [scope, setScope] = useScope(ctx, focused, focus, done)
  const [filter, setFilter] = usePersistedChoice(ctx, 'rail.filter', FILTERS, 'active')
  const ws = useRailRead(ctx, 'workstreams', scope, focused)
  const inbox = useRailRead(ctx, 'inbox', scope, focused)
  const absent = useAbsentReveal(focus, inbox.query)
  const session = useSessionInbox(ctx, focused ?? '', focused !== null)
  const taxonomy = useTaxonomy(ctx)
  const missing = railMissing(status.data, ws.query, inbox.query)
  if (missing.length > 0) return <CapabilityNotice surface="The Factonio rail" missing={missing} />
  return [
    <header key="head" className="fc2-rail-head">
      <Seg key="f" label="Workstreams shown" options={filterOptions(ws.query.data)} value={filter} onChange={setFilter} />
      <div key="s" className="fc2-rail-scope"><Seg label="Scope" options={scopeOptions(focused, session.query.data, status.data)} value={scope} onChange={setScope} /></div>
      <NavLink key="a" href={pageHref({})}>{'Open page'}</NavLink>
      {focused === null ? <p key="hint" className="fc2-rail-hint">{'No chat is focused, so every chat is shown.'}</p> : null}
    </header>,
    <ScreenState key="body" query={ws.query} paused={ws.paused || inbox.paused}>
      {data => <ScreenState query={inbox.query}>
        {box => <Cockpit ctx={ctx} scope={scope} filter={filter} data={data} box={box} taxonomy={taxonomy} wide={wide} reveal={focus} absent={absent} onRevealed={done} onOtherChats={() => setScope('global')} />}
      </ScreenState>}
    </ScreenState>,
  ]
}

/**
 * The Factonio sidebar: a cockpit beside the chat at every width. One slim sticky bar (`Active | All` workstreams,
 * the quieter `This chat | All` scope, `Open page ↗`), the pinned
 * `Needs you` stack with every served action inline, `Being handled`, then the workstreams whose units open their
 * Signal Spine in place. Only controls bearing `↗` change the main canvas.
 */
export function RailPane({ ctx }: { ctx: PluginContext }) {
  const session = useValue(focusedSessionAtom())
  const pane = usePaneWidth()
  const wide = pane.width >= TWO_COLUMN_MIN_PX
  const focused = typeof session === 'string' && session.trim() !== '' ? session : null
  return <div ref={pane.ref} className="fc2-root fc2-rail" data-wide={wide ? 'true' : 'false'}>
    <ScopedRail ctx={ctx} focused={focused} wide={wide} />
  </div>
}
