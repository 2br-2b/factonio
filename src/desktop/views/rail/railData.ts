// Rail, Beacon popover and `::your-turn` reads: the scoped `/v2` queries (session, or global with `focus_session`),
// the taxonomy cache and the served live-timer arithmetic. Keys sit under the feed's invalidation prefixes
// (`inbox`, `workstreams`, `workstream/<ws>`), so a change event refetches exactly these.
import type { PluginContext } from '@hermes/plugin-sdk'
import { useV2Query } from '../../api/live'
import { useQuery } from '../../api/runtime'
import type { RailScope } from '../../api/host'
import { getInbox, getWorkstream, getWorkstreams, parseV2Error, taxonomyOnce, taxonomyLabel, v2Key } from '../../api/v2'
import type { InboxQuery, WorkstreamsQuery } from '../../api/v2'
import type { InboxResponse, TaxonomyResponse, UnitSummaryV2, WorkstreamDetailResponse, WorkstreamListResponse } from '../../types/api.generated'
import { unitStageLabels } from '../workstreams/UnitRow'

/** The rail's `Active` filter: the served statuses that still move or wait on you. */
export const ACTIVE_STATUSES: ReadonlySet<string> = new Set(['needs_you', 'attention', 'in_progress'])

export function useTaxonomy(ctx: PluginContext): TaxonomyResponse | null {
  return useQuery<TaxonomyResponse>({ queryKey: v2Key('meta', 'taxonomy'), queryFn: () => taxonomyOnce(ctx) }).data ?? null
}

/** The served inbox-kind label (raw code until the taxonomy loads or for an unknown kind). */
export const kindLabel = (taxonomy: TaxonomyResponse | null, kind: string) => taxonomyLabel(taxonomy, 'inbox_kinds', kind)

/** The four unit-spine labels (Build … Merge Gate), never the Define / Design framing stage. */
export const stageLabels = (taxonomy: TaxonomyResponse | null): string[] => unitStageLabels(taxonomy ?? undefined)

export const useSessionInbox = (ctx: PluginContext, session: string, enabled = true) => useV2Query<InboxResponse>(ctx, {
  queryKey: v2Key('inbox', 'session', session),
  queryFn: () => getInbox(ctx, { scope: 'session', session_id: session }),
  enabled,
})

type RailRead = 'workstreams' | 'inbox'
type Answer<K extends RailRead> = K extends 'inbox' ? InboxResponse : WorkstreamListResponse

const fetchRead = <K extends RailRead>(ctx: PluginContext, kind: K, query: InboxQuery & WorkstreamsQuery) =>
  (kind === 'inbox' ? getInbox(ctx, query) : getWorkstreams(ctx, query)) as Promise<Answer<K>>

/** The unfiltered global read's key: the same request (and cache entry) as the page's Inbox / Workstreams list. */
const globalKey = (kind: RailRead) => (kind === 'inbox' ? v2Key('inbox', 'global') : v2Key('workstreams', 'global', '', ''))

/**
 * One rail read in scope: `session` reads the focused chat; `global` reads every chat and, with a focused chat,
 * asks the server to mark `in_session` (`focus_session`). A backend that refuses `focus_session` (422) gets the
 * plain global read instead, so the rail shows a flat list; any other failure is surfaced as is.
 */
export function useRailRead<K extends RailRead>(ctx: PluginContext, kind: K, scope: RailScope, focused: string | null) {
  const marked = scope === 'global' && focused !== null
  const primary = useV2Query<Answer<K>>(ctx, {
    queryKey: scope === 'session' ? v2Key(kind, 'session', focused) : marked ? v2Key(kind, 'global', 'focus', focused) : globalKey(kind),
    queryFn: () => fetchRead(ctx, kind, scope === 'session' && focused !== null
      ? { scope: 'session', session_id: focused }
      : { scope: 'global', ...(focused === null ? {} : { focus_session: focused }) }),
  })
  const refused = marked && primary.query.data === undefined && primary.query.isError && parseV2Error(primary.query.error).status === 422
  const flat = useV2Query<Answer<K>>(ctx, { queryKey: globalKey(kind), queryFn: () => fetchRead(ctx, kind, { scope: 'global' }), enabled: refused })
  return refused ? flat : primary
}

/** One workstream's detail, read only while `enabled` (a section with an open unit). */
export const useWorkstreamDetail = (ctx: PluginContext, workstream: string, enabled: boolean) => useV2Query<WorkstreamDetailResponse>(ctx, {
  queryKey: v2Key('workstream', workstream),
  queryFn: () => getWorkstream(ctx, workstream),
  enabled,
})

/** Served live active seconds: `active_seconds + sum(now - anchor)` over the open runs (parallel lanes each count);
 * only for a served clock (a null `active_seconds` is unavailable and shows no time). */
export function liveSeconds(unit: { active_seconds: number; live_anchors_ms: UnitSummaryV2['live_anchors_ms'] }, nowMs: number): number {
  let ms = 0
  for (const a of unit.live_anchors_ms) ms += Math.max(0, nowMs - a)
  return unit.active_seconds + Math.floor(ms / 1000)
}
