// The opened intervention card's refresh machine under a stateful host query cache (the capture host's, whose
// invalidation drops the cached data, and a TanStack-like one, which keeps it while refetching) and fake timers, with a counter of every
// request: a re-check settles in a bounded number of reads and stays idle, a failed list refresh keeps the list and the
// card, a detail of another request key stops at the back-off cap, and a double press posts once.
import { afterEach, beforeEach, describe, expect, jest, test } from 'bun:test'
import type { PluginRestOptions, UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, mountArea, normText, setLocation } from './harness'

type Rec = Record<string, unknown>
const NOW = Date.now()
const CAPS = ['v2_inbox', 'v2_meta_taxonomy', 'v2_workstreams', 'v2_interventions']
const STATUS = { ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: CAPS, attention: null }
const TAXONOMY = { version: '1', decision_types: [], results: [], categories: [], stages: [], workstream_statuses: [], phases: [], inbox_kinds: [], intervention_types: [] }
const B_ID = 'reply_blocked-00000000000000b1'
const RECHECK = { kind: 'recheck_blocker', label: 'Check again', consequence_label: 'Reads git status. Changes nothing.', enabled: true, disabled_reason: null,
  endpoint: `/v2/inbox/${B_ID}/recheck`, method: 'POST', pins: {}, inputs: [], confirmation: 'none', accepts_idempotency_key: false }
const RESUME = { id: 'resume', label: 'Draft resume request', effect: 'Puts this draft in the chat composer.', draft: 'Please resume.' }
const OPTIONS = [{ id: 'a', label: 'Keep it', consequence: 'Nothing changes.', recommended: true }, { id: 'b', label: 'Drop it', consequence: 'It goes.', recommended: false }]

const blocker = (check: string, checked: number | null, over: Rec = {}): Rec => ({
  id: B_ID, kind: 'reply_blocked', needs_you: true, lane: 'needs_you', lane_reason: null, title: 'Define: budget', sentence: 'A guard stopped this card.', context: 'Refused.',
  workstream: 'ws', unit_key: 'pr:1', repo: 'r', card_id: 't_b', created_ms: NOW - 60000, deep_link: '/v2/workstreams/ws', actions: [RECHECK], in_session: null,
  intervention: { type: 'blocker', provenance: 'structured', unavailable_reason: null, headline: 'A guard stopped this card', why: 'A Define card may not edit files.', who_can_act: 'The owner.',
    options: [], recommendation: null, parked: null, replies_since: 0, message_clipped: false, responses: check === 'cleared' ? [RESUME] : [], request_key: 'k-blocker',
    condition: { code: 'role_drift', reported_ms: NOW - 60000, check, checked_ms: checked, repo: 'r', facts: check === 'cleared' ? [] : ['AGENTS.md'], facts_withheld: 0 } },
  ...over,
})
const decision = (): Rec => ({ ...blocker('not_checked', null), actions: [],
  intervention: { type: 'decision', provenance: 'structured', unavailable_reason: null, headline: 'Which cases?', why: 'Why.', who_can_act: 'The owner.', options: OPTIONS,
    recommendation: { option_id: 'a', why: 'Safe.' }, condition: null, parked: null, replies_since: 0, message_clipped: false, request_key: 'k-decision',
    responses: OPTIONS.map(o => ({ id: o.id, label: `Draft: ${o.label}`, effect: 'Puts this draft in the chat composer.', draft: o.label })) } })
const detailOf = (it: Rec, version: string) => ({
  item: it, message: { text: 'The worker message.', truncated: false, withheld_lines: 0, author: 'w', created_ms: NOW }, attempts: [], evidence: [], runs: [],
  meta: { card_id: 't_b', run_id: 1, request_id: 'q1', workstream: 'ws', unit_key: 'pr:1', repo: 'r' }, version, comments: [], comments_total: 0, prior: [], prior_total: 0, prior_next: null,
})
const inboxOf = (items: unknown[]) => ({ scope: 'global', version: 'l', summary: { need_you_count: items.length, running_count: 0, preview: [] }, items })

const HOST_KEYS = new Set(['status', 'taxonomy', 'inbox'])
interface Entry { readonly data: unknown; readonly isError: boolean; readonly error: unknown; readonly updated: number; readonly fetching: boolean; readonly stale?: boolean }

/** A host query cache: an invalidation drops the entry and its data (`keep`: marks it stale, its data kept); a read of a
 * missing or stale entry fetches once (a later result of a replaced fetch is discarded). Every other query stays
 * loading. */
function hostCache(m: Mounted, keep: boolean): void {
  const cache = new Map<string, Entry>()
  env.queryData = { v2: (o: UseQueryOptions<unknown>): QueryResult => {
    if (o.enabled === false || !HOST_KEYS.has(String(o.queryKey[2]))) return { data: undefined, isLoading: o.enabled !== false, isError: false }
    const k = JSON.stringify(o.queryKey)
    const was = cache.get(k)
    if (was === undefined || was.stale === true) {
      const e: Entry = { data: was?.data, isError: false, error: null, updated: was?.updated ?? Date.now(), fetching: true }
      cache.set(k, e)
      const put = (next: Omit<Entry, 'updated' | 'fetching'>, updated: number) => { if (cache.get(k) === e) cache.set(k, { ...next, updated, fetching: false }) }
      Promise.resolve(o.queryFn({} as never)).then(data => { put({ data, isError: false, error: null }, Date.now()) }, (error: unknown) => { put({ data: e.data, isError: true, error }, e.updated) })
    }
    const e = cache.get(k) as Entry
    return { data: e.data, isLoading: e.fetching && e.data === undefined, isFetching: e.fetching, isError: e.isError, error: e.error, dataUpdatedAt: e.updated, refetch: () => { cache.delete(k); return Promise.resolve() } } as QueryResult
  } }
  Object.assign(m.client, { invalidateQueries: ({ queryKey }: { queryKey: readonly unknown[] }) => {
    m.client.invalidated.push(queryKey.join('/'))
    const prefix = JSON.stringify(queryKey).slice(0, -1)
    for (const [k, e] of [...cache.entries()]) if (k.startsWith(prefix)) { if (keep) cache.set(k, { ...e, stale: true }); else cache.delete(k) }
    return Promise.resolve()
  } })
}

interface Served { list: () => unknown; detail: () => unknown; post?: () => Promise<unknown> }
interface Counts { list: number; detail: number; post: number }

/** Mount the Work tab on `B_ID` against `served` (`keep`: the host keeps cached data while refetching), counting each
 * list, detail and POST request. */
function mount(served: Served, keep = false): { m: Mounted; counts: Counts } {
  const counts: Counts = { list: 0, detail: 0, post: 0 }
  const m = mountArea('page', { rest: (path: string, o?: PluginRestOptions) => {
    if (path === '/status') return STATUS
    if (path.startsWith('/v2/meta/taxonomy')) return TAXONOMY
    if (o?.method === 'POST') { counts.post++; return served.post?.() ?? Promise.resolve({ ok: true }) }
    if (path.startsWith('/v2/inbox/')) { counts.detail++; return served.detail() }
    if (path.startsWith('/v2/inbox')) { counts.list++; return served.list() }
    return {}
  } })
  hostCache(m, keep)
  setLocation(`#/factonio?tab=work&item=${B_ID}`)
  return { m, counts }
}

/** Let every settled request land: microtasks only (timers are fake). */
async function flush(): Promise<void> { for (let i = 0; i < 20; i++) await Promise.resolve() }

/** Render and flush `n` times (a host re-renders on every cache change); the last tree. */
async function settle(m: Mounted, n = 12): Promise<unknown> {
  for (let i = 0; i < n; i++) { m.render(); await flush() }
  return m.render()
}

/** Advance fake time by `ms` in 250 ms steps, rendering each step. Once a settled tree has no timer pending (the card
 * reads only on a timer), the rest of `ms` passes in one step, so the real time a long idle takes stays bounded. */
async function idle(m: Mounted, ms: number): Promise<unknown> {
  const quiet = async () => {
    if (jest.getTimerCount() > 0) return false
    await settle(m)
    return jest.getTimerCount() === 0
  }
  for (let t = 0; t < ms; t += 250) {
    if (t > 0 && (await quiet())) {
      jest.advanceTimersByTime(ms - t)
      break
    }
    jest.advanceTimersByTime(250)
    await settle(m, 2)
  }
  return settle(m)
}
const CACHES = [false, true].map(keep => ({ keep, name: keep ? 'a kept cache' : 'a dropped cache' }))

const cardOf = (tree: unknown): HostNode => get(get(tree, hasCls('fc2-work-detail')), hasCls('fc2-iv'), 'intervention card')
const checkOf = (c: HostNode) => find(c, n => n.props['data-check'] !== undefined)?.node.props['data-check'] ?? null
const drafts = (c: HostNode) => findAll(c, byAttr('data-action', 'draft-response')).map(h => String(h.node.props['data-response']))
const failure = (code: string, message: string) => ({ status: 500, body: { detail: { code, message } } })

beforeEach(() => { jest.useFakeTimers() })
afterEach(() => { jest.useRealTimers(); env.queryData = {} })

describe('the opened card reads a bounded number of times', () => {
  // A `not_checked` blocker whose one delayed re-check returns `cleared`; list and detail then serve the cleared item.
  const recheckCleared = async (keep: boolean, variant: { version: (check: string) => string; detailOver?: Rec }) => {
    const state = { check: 'not_checked', checked: null as number | null }
    let answer: () => void = () => undefined
    const { m, counts } = mount({
      list: () => inboxOf([blocker(state.check, state.checked)]),
      detail: () => detailOf(blocker(state.check, state.checked, state.check === 'cleared' ? variant.detailOver : {}), variant.version(state.check)),
      post: () => new Promise(resolve => { answer = () => { Object.assign(state, { check: 'cleared', checked: Date.now() }); resolve({ ok: true, check: 'cleared', checked_ms: state.checked, throttled: false }) } }),
    }, keep)
    let tree = await settle(m)
    expect([checkOf(cardOf(tree)), counts]).toEqual(['not_checked', { list: 1, detail: 1, post: 0 }])
    const run = find(cardOf(tree), byAttr('data-action', 'run'))
    fire(run)
    fire(run)
    await idle(m, 1500)
    answer()
    tree = await settle(m)
    const settled = { ...counts }
    tree = await idle(m, 60_000)
    const c = cardOf(tree)
    return { settled, idle: { ...counts }, check: checkOf(c), drafts: drafts(c), read: c.props['data-read'], updating: find(c, byAttr('data-part', 'still-updating')) !== null }
  }
  const CLEARED = { list: 2, detail: 2, post: 1 }

  const VARIANTS = [
    { name: 'a new version', version: (check: string) => `d${check.length}${check}` },
    { name: 'a new request id', version: (check: string) => (check === 'cleared' ? 'ri-2' : 'ri-1') },
    // The detail's served wording of the same request (one key) differs from the list's: still one request, still idle.
    { name: 'the same version, other wording', version: () => 'ri-1', detailOver: { sentence: 'The detail words this differently.', created_ms: NOW } },
  ]
  for (const variant of VARIANTS) {
    for (const { keep, name } of CACHES) {
      test(`(a)+(d) a delayed cleared re-check settles in 2 list and 2 detail reads, then stays idle 60 s; a double press posts once (${variant.name}, ${name})`, async () => {
        expect(await recheckCleared(keep, variant)).toEqual({ settled: CLEARED, idle: CLEARED, check: 'cleared', drafts: ['resume'], read: 'settled', updating: false })
      })
    }
  }

  for (const { keep, name } of CACHES) test(`(c) a detail of another request key is read again at once, then after 1 s, 2 s and 4 s, then stops; the list\u2019s card and drafts stay (${name})`, async () => {
    // The list keeps serving a decision; every detail read serves a blocker (another request key) of the same item.
    const { m, counts } = mount({ list: () => inboxOf([decision()]), detail: () => detailOf(blocker('not_checked', null), 'ri-9') }, keep)
    let tree = await settle(m)
    const reads = [counts.detail]
    for (const step of [1000, 2000, 4000]) {
      tree = await idle(m, step)
      reads.push(counts.detail)
    }
    tree = await idle(m, 60_000)
    const c = cardOf(tree)
    expect([reads, counts.list, counts.detail, c.props['data-type'], drafts(c), c.props['data-read'], find(c, byAttr('data-disc', 'Worker message')), normText(get(c, byAttr('data-part', 'still-updating')))])
      .toEqual([[2, 3, 4, 5], 1, 5, 'decision', ['a', 'b'], 'mismatch', null, 'Still updating. The worker message, comments and history return once the details match this request.'])
  })

  for (const { keep, name } of CACHES) test(`(c) agreeing keys end the disagreement: the same pair after an agreement gets a fresh bounded budget; without one the cap holds (${name})`, async () => {
    // The list keeps serving the decision; the detail serves the blocker (another key) unless `agree`.
    const state = { agree: false }
    const { m, counts } = mount({ list: () => inboxOf([decision()]), detail: () => (state.agree ? detailOf(decision(), 'ri-a') : detailOf(blocker('not_checked', null), 'ri-9')) }, keep)
    const reread = async () => { await m.client.invalidateQueries({ queryKey: ['factonio', 'v2', 'inbox', 'item', B_ID] }); return idle(m, 60_000) }
    let tree = await idle(m, 60_000)
    const capped = counts.detail
    // Still the same pair, no agreement in between: one read (the reread itself), the cap holds.
    tree = await reread()
    const held = counts.detail - capped
    state.agree = true
    tree = await reread()
    const agreed = [cardOf(tree).props['data-read'], find(cardOf(tree), byAttr('data-part', 'still-updating'))]
    const before = counts.detail
    state.agree = false
    tree = await reread()
    // The same pair again: the reread, then at once, after 1 s, 2 s and 4 s, then the cap.
    expect([capped, held, agreed, counts.detail - before, cardOf(tree).props['data-read'], normText(get(cardOf(tree), byAttr('data-part', 'still-updating'))).startsWith('Still updating.')])
      .toEqual([5, 1, ['settled', null], 5, 'mismatch', true])
  })

  test('a served message whose text is not a string is no message: the card renders the rest of the detail and never throws', async () => {
    // A legacy message opens its worker message by default, so a malformed one would render at once.
    const legacy = (): Rec => ({ ...decision(), intervention: { ...(decision()['intervention'] as Rec), type: 'message', provenance: 'legacy' } })
    for (const [it, text] of [legacy, decision].flatMap(f => [42, null, { a: 1 }, ['x']].map(t => [f(), t] as const))) {
      const { m } = mount({ list: () => inboxOf([it]), detail: () => ({ ...detailOf(it, 'ri-a'), message: { text, truncated: false, withheld_lines: 0, author: 'w', created_ms: NOW } }) })
      const c = cardOf(await settle(m))
      expect([c.props['data-read'], find(c, byAttr('data-disc', 'Worker message')), find(c, byAttr('data-disc', 'Technical details')) !== null]).toEqual(['settled', null, true])
    }
  })
})

describe('a failed refresh keeps the card', () => {
  test('(b) a list refresh answering 500 after a re-check keeps the list, the selected card and its open disclosure, with the error in place', async () => {
    for (const keep of [false, true]) {
      const state = { check: 'not_checked', listFails: false }
      const { m, counts } = mount({
        list: () => (state.listFails ? Promise.reject(failure('store_unavailable', 'kanban.db is unreadable.')) : inboxOf([blocker(state.check, null)])),
        detail: () => detailOf(blocker(state.check, null), `ri-${state.check}`),
        post: () => { Object.assign(state, { check: 'present', listFails: true }); return Promise.resolve({ ok: true, check: 'present', checked_ms: Date.now(), throttled: false }) },
      }, keep)
      let tree = await settle(m)
      fire(find(cardOf(tree), n => hasCls('fc2-disc-btn')(n) && normText(n) === 'Worker message'))
      tree = await settle(m)
      fire(find(cardOf(tree), byAttr('data-action', 'run')))
      tree = await idle(m, 10_000)
      const c = cardOf(tree)
      const picks = findAll(get(tree, hasCls('fc2-work-list')), hasCls('fc2-pick')).map(h => h.node.props['data-id'])
      expect([picks, normText(get(tree, byAttr('data-part', 'list-error'))), find(c, byAttr('data-disc', 'Worker message'))?.node.props['data-open'], counts.post, normText(tree).includes('Nothing is selected')])
        .toEqual([[B_ID], 'Could not refresh the list: kanban.db is unreadable.', 'true', 1, false])
    }
  })
})
