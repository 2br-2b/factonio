// The `/factonio` URL scheme (spec "URL scheme"): `?tab=work|ledger|insights|settings` plus each tab's
// documented parameters. Read through `useRoute` (the reactive `ROUTE` atom), written through `navigatePage`.
import type { InboxItemV2 } from '../types/api.generated'
import { ROUTE_PATH } from '../pure/constants'
import { ROUTE, routeQueryParam } from './host'
import { laneOf } from './lanes'
import type { LaneItem } from './lanes'
import { host, useValue } from './runtime'

export const PAGE_TABS = ['work', 'ledger', 'insights', 'settings'] as const
export type PageTab = (typeof PAGE_TABS)[number]

/** Historical `?tab=` values keep opening their successor tab (every other parameter keeps its meaning). */
export const TAB_ALIASES: Readonly<Record<string, PageTab>> = {
  inbox: 'work', workstreams: 'work', overview: 'insights', decisions: 'ledger', repos: 'settings', repositories: 'settings',
}

/** Inspector steps: Define and Design, then the four unit stages (an old `stage=framing` reads as absent). */
export const INSPECTOR_STAGES = ['define', 'design', 'build', 'mechanical_verification', 'ai_verification', 'merge_gate'] as const
export const LEDGER_PRESETS = ['mine', 'human', 'merges', 'overrides', 'flagged', 'all'] as const
export const LEDGER_REPO_SCOPES = ['all', 'registered', 'other'] as const
export const INSIGHT_RANGES = ['24h', '7d', '30d', 'all'] as const
export const REPO_SECTIONS = ['list', 'policy'] as const
/** `Work` sections an Inspector link can scroll to and focus once its unit mounts. */
export const INSPECTOR_SECTIONS = ['specialist_reviews'] as const

/** Every documented `/factonio` query parameter, in the order `pageHref` writes them. */
export const ROUTE_PARAMS = [
  'tab', 'item', 'status', 'ws', 'unit', 'stage', 'preset', 'q', 'repo', 'repo_scope', 'since', 'until', 'workstream',
  'range', 'section', 'harness',
] as const
export type RouteParam = (typeof ROUTE_PARAMS)[number]
export type RouteParams = Partial<Record<RouteParam, string | null | undefined>>

const tabOf = (raw: string | null): PageTab | null => {
  const t = (raw ?? '').trim().toLowerCase()
  if ((PAGE_TABS as readonly string[]).includes(t)) return t as PageTab
  return Object.hasOwn(TAB_ALIASES, t) ? TAB_ALIASES[t] ?? null : null
}

/**
 * The tab to show among the `visible` (shipped) tabs: a known `?tab=` (or alias); else `?workstream=` opens the
 * Ledger scoped to it; else the first visible tab. A tab that is not visible falls through the same way.
 */
export function resolveTab(tabParam: string | null, workstreamParam: string | null, visible: readonly PageTab[]): PageTab | null {
  const tab = tabOf(tabParam)
  if (tab !== null && visible.includes(tab)) return tab
  if ((workstreamParam ?? '').trim() !== '' && visible.includes('ledger')) return 'ledger'
  return visible[0] ?? null
}

const oneOf = <T extends string>(allowed: readonly T[], raw: string | null): T | null =>
  raw !== null && (allowed as readonly string[]).includes(raw) ? raw as T : null

/** The documented route state of the current location; invalid enumerated values read as absent. */
export function readRoute() {
  const p = (name: string, legacy?: string) => routeQueryParam(name, legacy)
  return {
    tab: p('tab'),
    workstream: p('workstream', 'tenant'),
    item: p('item'),
    status: p('status'),
    ws: p('ws'),
    unit: p('unit'),
    stage: oneOf(INSPECTOR_STAGES, p('stage')),
    preset: oneOf(LEDGER_PRESETS, p('preset')),
    q: p('q'),
    repo: p('repo'),
    repo_scope: oneOf(LEDGER_REPO_SCOPES, p('repo_scope')),
    since: p('since'),
    until: p('until'),
    range: oneOf(INSIGHT_RANGES, p('range')),
    section: oneOf([...REPO_SECTIONS, ...INSPECTOR_SECTIONS], p('section')),
    harness: p('harness') === '1',
  }
}
export type Route = ReturnType<typeof readRoute>

/** The documented route state, re-read whenever the route changes (hash change, Back, Forward). */
export function useRoute(): Route {
  useValue(ROUTE)
  return readRoute()
}

/** `/factonio?…` with only documented, non-blank parameters in canonical order. */
export function pageHref(params: RouteParams): string {
  const qs = new URLSearchParams()
  for (const key of ROUTE_PARAMS) {
    const v = params[key]
    if (typeof v === 'string' && v.trim() !== '') qs.set(key, v)
  }
  const s = qs.toString()
  return s ? `${ROUTE_PATH}?${s}` : ROUTE_PATH
}

export const navigatePage = (params: RouteParams): void => host.navigate(pageHref(params))

/** The Inspector in `Work` on a workstream (and its unit and stage, when given). */
export const inspectorHref = (ws: string, unit?: string | null, stage?: string | null): string => pageHref({ tab: 'work', ws, unit, stage })

/** A unit's `Specialist reviews` section in the Inspector (scrolled to and focused once it mounts). */
export const specialistsHref = (ws: string, unit: string): string => pageHref({ tab: 'work', ws, unit, section: 'specialist_reviews' })

/** One gate selected in `Work`. */
export const gateHref = (itemId: string): string => pageHref({ tab: 'work', item: itemId })

/**
 * Where an inbox item leads, from its fields alone: a workstream item opens the Inspector (on its unit),
 * `approve_harness` the repo's harness drawer, `audit_finding` the flagged Ledger; anything else its gate in `Work`.
 */
export function inboxItemHref(item: Pick<InboxItemV2, 'id' | 'kind' | 'workstream' | 'unit_key' | 'repo'>): string {
  if (item.workstream) return inspectorHref(item.workstream, item.unit_key)
  if (item.kind === 'approve_harness' && item.repo) return pageHref({ tab: 'settings', repo: item.repo, harness: '1' })
  if (item.kind === 'audit_finding') return pageHref({ tab: 'ledger', preset: 'flagged' })
  return gateHref(item.id)
}

/** The link rule: an item that needs you, or a maintenance item, opens its gate in `Work` (where its actions live);
 * a being-handled item opens where you watch it. */
export const itemHref = (item: Pick<InboxItemV2, 'id' | 'kind' | 'workstream' | 'unit_key' | 'repo'> & LaneItem): string =>
  (laneOf(item) === 'handled' ? inboxItemHref(item) : gateHref(item.id))
