// Rail, Beacon popover and `::your-turn` reads: the scoped `/v2` queries (session, or global with `focus_session`),
// the taxonomy cache and the served live-timer arithmetic. Keys sit under the feed's invalidation prefixes
// (`inbox`, `workstreams`, `workstream/<ws>`), so a change event refetches exactly these.
import type { PluginContext } from '@hermes/plugin-sdk'
import { useV2Query } from '../../api/live'
import { useQuery } from '../../api/runtime'
import type { Disclosure, RailScope } from '../../api/host'
import { INSPECTOR_STAGES } from '../../api/routes'
import { doneMix } from '../../components/DoneSection'
import { getInbox, getWorkstream, getWorkstreams, parseV2Error, taxonomyOnce, taxonomyLabel, v2Key } from '../../api/v2'
import type { InboxQuery, WorkstreamsQuery } from '../../api/v2'
import type { InboxResponse, TaxonomyResponse, UnitSummaryV2, WorkstreamDetailResponse, WorkstreamListResponse, WorkstreamSummaryV2 } from '../../types/api.generated'
import { unitStageLabels } from '../workstreams/UnitRow'

/** The rail's `Active` filter, and the workstreams open by default: the served statuses not yet `done`. */
export const ACTIVE_STATUSES: ReadonlySet<string> = new Set(['needs_you', 'attention', 'in_progress', 'waiting'])
/** Units open by default: served `activity` that needs you or is moving (a backend without it: closed). */
export const OPEN_ACTIVITIES: ReadonlySet<string> = new Set(['needs_you', 'attention', 'running'])
/** Stage details open by default inside an open unit: served stage `status` in trouble. */
export const OPEN_STAGE_STATUSES: ReadonlySet<string> = new Set(['fail', 'warn'])
/** Manual open/closed overrides of workstreams, units and stages (`useDisclosure`). */
export const DISCLOSURE_KEY = 'rail.disclosure'
export const DISCLOSURE_MAX = 500
/** A served status code as stored with an override; a missing field (older backend) is the empty code. */
export const servedCode = (v: unknown): string => (typeof v === 'string' ? v : '')

/** `[override key status, default open]` of a workstream (served `status`) and of a unit (served `activity`). */
export const workstreamOpenRule = (ws: Pick<WorkstreamSummaryV2, 'status'>) => {
  const status = servedCode(ws.status)
  return [status, ACTIVE_STATUSES.has(status)] as const
}
export const unitOpenRule = (u: Pick<UnitSummaryV2, 'activity'>) => {
  const status = servedCode(u.activity)
  return [status, OPEN_ACTIVITIES.has(status)] as const
}

/** A workstream's `Done · N` identity: the leading control character keeps it apart from workstream, unit and stage ids. */
export const doneId = (workstream: string) => `\u0001done\u0000${workstream}`
/** `[override key status, default open]` of a workstream's Done group: its mix (`none`, `mixed`, `all`), never N or
 * the workstream status, so a choice holds while the mix does and a mix change restores the new default. */
export const doneOpenRule = (ws: Pick<WorkstreamSummaryV2, 'units'>) => {
  const mix = doneMix(ws.units)
  return [mix, mix === 'all'] as const
}

/** The four unit stages in served `spine` order (Build … Merge Gate). */
const SPINE_STAGES: readonly string[] = INSPECTOR_STAGES.slice(2)

/** A unit's identity across workstreams (unit keys repeat between workstreams), and one of its stages'. */
export const unitId = (workstream: string, unitKey: string) => `${workstream}\u0000${unitKey}`
export const stageId = (unit: string, stage: string) => `${unit}\u0000${stage}`

/** A spine stage's served list status; `undefined` when the list does not serve it (an older backend). */
const spineStatus = (u: Pick<UnitSummaryV2, 'spine'>, stage: string): string | undefined => {
  const i = SPINE_STAGES.indexOf(stage)
  return Array.isArray(u.spine) && i >= 0 && i < u.spine.length ? servedCode(u.spine[i]) : undefined
}

/** `[override key status, default open]` of a stage detail: its served list `spine` status (the same status the list
 * reconciles against), else the detail's own. */
export const stageOpenRule = (u: Pick<UnitSummaryV2, 'spine'>, stage: string, detailStatus: unknown) => {
  const status = spineStatus(u, stage) ?? servedCode(detailStatus)
  return [status, OPEN_STAGE_STATUSES.has(status)] as const
}

/**
 * The one reconciliation of every override against a served list: each workstream (`status`), its Done group (mix),
 * unit (`activity`) and spine stage, whether it renders, is collapsed or is filtered out (no detail read). Runs on every list render.
 */
export function reconcileDisclosure(open: Pick<Disclosure, 'observe'>, data: WorkstreamListResponse): void {
  for (const ws of data.workstreams) {
    open.observe(ws.workstream, workstreamOpenRule(ws)[0])
    open.observe(doneId(ws.workstream), doneOpenRule(ws)[0])
    for (const u of ws.units) {
      const id = unitId(ws.workstream, u.key)
      open.observe(id, unitOpenRule(u)[0])
      for (const code of SPINE_STAGES) {
        const status = spineStatus(u, code)
        if (status !== undefined) open.observe(stageId(id, code), status)
      }
    }
  }
}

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
