// The typed /v2 client (api/v2.ts) and the single live change feed (api/live.ts): error parsing for both
// rejection shapes, documented query parameters only, the capability gate, the session taxonomy cache,
// the throttled POST /v2/refresh and the feed's invalidation, reset / 422 handling, backoff, health,
// dispose and idle request budget (fake clock). No JSX: this module loads before the harness mocks the jsx-runtime.
import { afterEach, describe, expect, test } from 'bun:test'
import type { PluginContext, PluginRestOptions, UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, QueryResult } from './harness'
import { Hooks, atLocation, byAttr, env, expand, find, findAll, fire, get, makeClient, mountArea, normText, setLocation, tick } from './harness'
import type { FeedDeps, FeedHealth } from '../api/live'

// Host-runtime modules load only after ./harness has mocked react, the jsx-runtime and @hermes/plugin-sdk.
const { CapabilityGate } = await import('../components/Capability')
const { Badge } = await import('../components/Badge')
const { Spine } = await import('../components/Spine')
const { Seg } = await import('../components/Seg')
const { Disclosure } = await import('../components/Disclosure')
const { KeyValue } = await import('../components/KeyValue')
const { CopyCommand } = await import('../components/CopyCommand')
const { Beacon } = await import('../views/ambient/Beacon')
const { inboxItemHref, itemHref, navigatePage, pageHref, readRoute, resolveTab } = await import('../api/routes')
const { ROUTE } = await import('../api/host')
const { PAUSED_NOTE, ScreenState } = await import('../components/ScreenState')
const { BACKOFF_CAP_MS, EVENTS_TIMEOUT_MS, FALLBACK_REFETCH_MS, IDLE_MIN_CYCLE_MS, LiveFeed, backoffMs, invalidationKeys, isEventsResponse } = await import('../api/live')
const {
  REFRESH_WORKSTREAM_MS, getEvents, getInbox, getInboxItem, getInsights, getPolicy, getRepo, getRepoHarness, getRepos, getStatus, getTaxonomy, getTrail,
  getWorkstream, getWorkstreams, hasCapability, missingCapabilities, parseV2Error, postRefresh, postTrailDecision, refreshOnOpen,
  refreshWorkstream, taxonomyLabel, taxonomyOnce, withQuery,
} = await import('../api/v2')

type Rec = Record<string, unknown>
interface Call { path: string; opts: PluginRestOptions | null }

function fakeCtx(handler: (path: string, opts?: PluginRestOptions) => unknown = () => ({})) {
  const calls: Call[] = []
  const ctx = {
    rest: async (path: string, opts?: PluginRestOptions) => {
      calls.push({ path, opts: opts ?? null })
      return handler(path, opts)
    },
    onDispose: () => undefined,
  }
  return { ctx: ctx as unknown as PluginContext, calls }
}

const hostError = (status: number, body: string, statusCode: number | undefined = status) =>
  Object.assign(new Error(`${status}: ${body}`), statusCode === undefined ? {} : { statusCode })

afterEach(() => { env.queryData = {} })

// --- errors -------------------------------------------------------------------------------------

describe('parseV2Error', () => {
  const v2 = JSON.stringify({ detail: { code: 'invalid_request', message: 'Unknown query parameter; allowed: scope.' } })

  test('the host Error: `.statusCode` and the "<status>: <body>" message, v2 envelope or v1 string detail', () => {
    expect(parseV2Error(hostError(422, v2))).toEqual({ status: 422, code: 'invalid_request', message: 'Unknown query parameter; allowed: scope.' })
    // A message-only Error (no `.statusCode`) still parses.
    expect(parseV2Error(hostError(422, v2, undefined))).toEqual({ status: 422, code: 'invalid_request', message: 'Unknown query parameter; allowed: scope.' })
    expect(parseV2Error(hostError(404, '{"detail":"Not Found"}'))).toEqual({ status: 404, code: 'not_found', message: 'Not Found' })
    expect(parseV2Error(hostError(403, '{"detail":{"code":"forbidden","message":"Overrides are owner-only."}}'))).toEqual({ status: 403, code: 'forbidden', message: 'Overrides are owner-only.' })
    // A non-JSON body is never echoed: the status-derived code and a generic message.
    expect(parseV2Error(hostError(502, '<html>bad gateway</html>'))).toEqual({ status: 502, code: 'server_error', message: 'Factonio answered HTTP 502.' })
    expect(parseV2Error(hostError(418, ''))).toEqual({ status: 418, code: 'http_error', message: 'Factonio answered HTTP 418.' })
    expect(parseV2Error(hostError(409, '{"detail":{"code":"conflict","message":"   "}}')).code).toBe('conflict')
  })

  test('the Electron IPC wrapper around the host Error message still yields the HTTP status and detail', () => {
    const ipc = (message: string) => new Error(`Error invoking remote method 'hermes:api': Error: ${message}`)
    expect(parseV2Error(ipc(`422: ${v2}`))).toEqual({ status: 422, code: 'invalid_request', message: 'Unknown query parameter; allowed: scope.' })
    expect(parseV2Error(ipc('404: {"detail":"Not Found"}'))).toEqual({ status: 404, code: 'not_found', message: 'Not Found' })
    expect(parseV2Error(ipc('connect ECONNREFUSED 127.0.0.1:9119')))
      .toEqual({ status: null, code: 'network', message: 'Factonio could not be reached. Check that Hermes is running.' })
  })

  test('the capture / Bun harness `{status, body: {detail}}` rejection', () => {
    expect(parseV2Error({ status: 503, body: { detail: { code: 'store_unavailable', message: 'trail.db is unreadable.' } } }))
      .toEqual({ status: 503, code: 'store_unavailable', message: 'trail.db is unreadable.' })
    expect(parseV2Error({ status: 409, body: '{"detail":{"code":"conflict","message":"Key reused."}}'})).toEqual({ status: 409, code: 'conflict', message: 'Key reused.' })
    expect(parseV2Error({ status: 404, body: { detail: 'Not Found' } })).toEqual({ status: 404, code: 'not_found', message: 'Not Found' })
    expect(parseV2Error({ status: 500 })).toEqual({ status: 500, code: 'server_error', message: 'Factonio answered HTTP 500.' })
  })

  test('a v1 dict detail surfaces its `error` text: the first non-blank of detail.message, then detail.error', () => {
    const countersign = { ok: false, error: 'The unit moved: expected head a1b2c3d.', expected: { head_sha: 'a1b2c3d' } }
    expect(parseV2Error({ status: 409, body: { detail: countersign } })).toEqual({ status: 409, code: 'conflict', message: 'The unit moved: expected head a1b2c3d.' })
    expect(parseV2Error(hostError(409, JSON.stringify({ detail: countersign })))).toEqual({ status: 409, code: 'conflict', message: 'The unit moved: expected head a1b2c3d.' })
    const both = (message: unknown, error: unknown) => parseV2Error({ status: 409, body: { detail: { code: 'conflict', message, error } } }).message
    expect([both('Served message.', 'Old error.'), both('  ', 'Old error.'), both(null, 'Old error.'), both(42, ' '), both(undefined, ['x'])])
      .toEqual(['Served message.', 'Old error.', 'Old error.', 'Factonio answered HTTP 409.', 'Factonio answered HTTP 409.'])
  })

  test('anything without an HTTP status is a network failure', () => {
    const network = { status: null, code: 'network', message: 'Factonio could not be reached. Check that Hermes is running.' }
    for (const err of [new TypeError('Failed to fetch'), new Error('timeout'), null, undefined, 'boom', 42, { status: 99 }, { status: 600 }, { statusCode: 'x' }]) {
      expect([err, parseV2Error(err)]).toEqual([err, network])
    }
  })
})

// --- query parameters and wrappers ---------------------------------------------------------------

describe('typed wrappers send only documented query parameters', () => {
  test('withQuery keeps allowlisted, non-blank values in allowlist order', () => {
    expect(withQuery('/v2/x', ['a', 'b', 'n'], { b: 'two', a: 'one', z: 'drop', n: 3 })).toBe('/v2/x?a=one&b=two&n=3')
    expect(withQuery('/v2/x', ['a', 'n'], { a: '  ', n: -1 })).toBe('/v2/x')
    expect(withQuery('/v2/x', ['n'], { n: Number.NaN })).toBe('/v2/x')
    expect(withQuery('/v2/x', ['n'], { n: 1.5 })).toBe('/v2/x')
    expect(withQuery('/v2/x', ['a'], { a: 'a b&c' })).toBe('/v2/x?a=a+b%26c')
    expect(withQuery('/v2/x', ['a'], undefined)).toBe('/v2/x')
  })

  test('every route path, with undocumented parameters dropped', async () => {
    const { ctx, calls } = fakeCtx()
    const loose = (q: Rec) => q as never
    await getStatus(ctx)
    await getTaxonomy(ctx)
    await getEvents(ctx)
    await getEvents(ctx, { since: 'c:1', wait: 20 }, { timeoutMs: EVENTS_TIMEOUT_MS })
    await getWorkstreams(ctx, loose({ scope: 'session', session_id: 'sess_1', q: 'text', status: 'needs_you', limit: 50, before: 'cur', repo: 'acme', archived: '1' }))
    await getWorkstream(ctx, 'ws/../x y')
    await getInbox(ctx, loose({ scope: 'global', item: 'x' }))
    await getTrail(ctx, loose({ q: 'gate', preset: 'human', after: 'x', repo_scope: 'other', since: '2026-12-01', until: '2026-12-09', workstream: 'w', repo: 'r', limit: 60, before: 'b' }))
    await getRepos(ctx)
    await getRepo(ctx, 'omnim-ai-factonio')
    await getRepoHarness(ctx, 'a/b')
    await getPolicy(ctx)
    await getInsights(ctx, loose({ range: '7d', repo: 'acme', bucket: 'day' }))
    await postTrailDecision(ctx, { kind: 'note' })
    await postRefresh(ctx)
    await postRefresh(ctx, 'ws-a')
    expect(calls.map(c => c.path)).toEqual([
      '/status', '/v2/meta/taxonomy', '/v2/events', '/v2/events?since=c%3A1&wait=20',
      '/v2/workstreams?scope=session&session_id=sess_1&limit=50&before=cur&status=needs_you&repo=acme',
      '/v2/workstreams/ws%2F..%2Fx%20y', '/v2/inbox?scope=global',
      '/v2/trail?limit=60&before=b&preset=human&since=2026-12-01&until=2026-12-09&repo=r&repo_scope=other&workstream=w&q=gate',
      '/v2/repos', '/v2/repos/omnim-ai-factonio', '/v2/repos/a%2Fb/harness', '/v2/policy', '/v2/insights?range=7d&repo=acme',
      '/v2/trail/decisions', '/v2/refresh', '/v2/refresh',
    ])
    expect(calls[3]?.opts).toEqual({ timeoutMs: 30000 })
    expect(calls.slice(-3).map(c => c.opts)).toEqual([
      { method: 'POST', body: { kind: 'note' } }, { method: 'POST', body: {} }, { method: 'POST', body: { workstream: 'ws-a' } },
    ])
  })

  test('GET /v2/inbox/{item_id}: the id as one path segment, only served cursors (blank or null dropped), in documented order', async () => {
    const { ctx, calls } = fakeCtx()
    await getInboxItem(ctx, 'reply_blocked-00000000000000b1')
    await getInboxItem(ctx, 'x/../y z', { prior_before: null, decisions_before: '  ' })
    await getInboxItem(ctx, 'reply_blocked-00000000000000b1', { decisions_before: 'd:2', prior_before: 'p:1', item: 'x' } as never)
    expect(calls.map(c => [c.path, c.opts])).toEqual([
      ['/v2/inbox/reply_blocked-00000000000000b1', null], ['/v2/inbox/x%2F..%2Fy%20z', null],
      ['/v2/inbox/reply_blocked-00000000000000b1?prior_before=p%3A1&decisions_before=d%3A2', null],
    ])
  })

  test('GET /v2/inbox/{item_id}: a served message whose text is not a string is no message; a valid one keeps its served fields', async () => {
    const MSG = { text: 'Line 1\nline 2', truncated: true, withheld_lines: 2, author: 'w', created_ms: 5 }
    const read = async (message: unknown) => ((await getInboxItem(fakeCtx(() => ({ item: {}, message, comments: [] })).ctx, 'i')) as unknown as Rec)['message']
    for (const bad of [{ ...MSG, text: 42 }, { ...MSG, text: null }, { ...MSG, text: ['a'] }, { truncated: false }, 'text', 7, null, undefined, ['text']]) {
      expect(await read(bad)).toBeNull()
    }
    expect(await read(MSG)).toEqual(MSG)
    expect(await read({ text: '', truncated: 'yes', withheld_lines: Number.NaN, author: 7, created_ms: Number.POSITIVE_INFINITY }))
      .toEqual({ text: '', truncated: false, withheld_lines: 0, author: null, created_ms: null })
    expect(await read({ ...MSG, withheld_lines: -1 })).toEqual({ ...MSG, withheld_lines: 0 })
    expect(await read({ ...MSG, withheld_lines: 1.5 })).toEqual({ ...MSG, withheld_lines: 0 })
    // The rest of the body is untouched; a body that is not an object passes through for the caller's own state.
    expect(await getInboxItem(fakeCtx(() => ({ item: { id: 'i' }, message: MSG, comments: [1] })).ctx, 'i')).toEqual({ item: { id: 'i' }, message: MSG, comments: [1] } as never)
    expect(await getInboxItem(fakeCtx(() => null).ctx, 'i')).toBeNull()
  })
})

// --- capability gate ----------------------------------------------------------------------------

const status = (capabilities: unknown) => ({ capabilities }) as never

/** A JSX-free element for the render harness (the test module is imported before the jsx-runtime mock). */
const h = (type: unknown, props: Rec): unknown => ({ type, props, key: null })

function renderOnce(el: () => unknown): unknown {
  env.hooks = new Hooks()
  env.client = makeClient()
  return expand(el())
}

describe('capability gate', () => {
  test('only an advertised capability passes; a missing or malformed list fails closed', () => {
    expect(hasCapability(status(['v2_inbox']), 'v2_inbox')).toBe(true)
    for (const s of [status(['v2_inbox_x']), status('v2_inbox'), status(null), null, undefined]) expect(hasCapability(s, 'v2_inbox')).toBe(false)
    expect(missingCapabilities(status(['v2_trail']), ['v2_inbox', 'v2_trail', 'v2_events'])).toEqual(['v2_inbox', 'v2_events'])
  })

  test('a missing capability renders the per-surface notice instead of the surface; loading and error states stay distinct', () => {
    const gate = (q: QueryResult) => renderOnce(() => h(CapabilityGate, { status: q, requires: ['v2_inbox'], surface: 'Inbox', children: () => h('p', { className: 'surface', children: 'inbox' }) }))
    const missing = gate({ data: status(['v2_trail']), isError: false })
    expect(normText(get(missing, n => n.props['data-state'] === 'unsupported'))).toBe('Inbox needs a newer Factonio backend. Update Factonio, then reload Hermes. Nothing is shown until then.')
    expect(normText(gate({ data: status(['v2_inbox']), isError: false }))).toBe('inbox')
    expect(get(gate({ data: undefined, isError: false }), n => n.props['role'] === 'status').props['data-state']).toBe('loading')
    const failed = gate({ data: undefined, isError: true, error: { status: 503, body: { detail: { code: 'store_unavailable', message: 'kanban.db is unreadable.' } } } } as QueryResult)
    expect([get(failed, n => n.props['role'] === 'alert').props['data-state'], normText(failed)]).toEqual(['error', 'kanban.db is unreadable.'])
  })

  test('ScreenState: empty copy, and a failed refresh or paused feed over cached content keeps it with a non-alert note', () => {
    const list = (d: number[]) => h('ul', { children: d.map(x => h('li', { children: String(x) })) })
    const screen = (q: QueryResult, paused = false) => renderOnce(() => h(ScreenState, { query: q, paused, isEmpty: (d: number[]) => d.length === 0, empty: 'Nothing needs you', children: list }))
    const states = [screen({ data: [], isError: false }), screen({ data: [1, 2], isError: false }), screen({ data: [1], isError: true }), screen({ data: [1] }, true), screen({ data: [], isError: true })]
    expect(states.map(t => [get(t, n => typeof n.props['data-state'] === 'string').props['data-state'], normText(t)])).toEqual([
      ['empty', 'Nothing needs you'], ['content', '1 2'], ['content', `${PAUSED_NOTE} 1`], ['content', `${PAUSED_NOTE} 1`], ['empty', `${PAUSED_NOTE} Nothing needs you`],
    ])
    expect(get(states[2], n => n.props['className'] === 'fc2-note').props['role']).toBe('status')
  })
})

// --- taxonomy and refresh ------------------------------------------------------------------------

const TAXONOMY = { version: '1', decision_types: [], results: [{ code: 'pass', label: 'Passed', tone: 'ok' }], categories: [], stages: [], workstream_statuses: [{ code: 'needs_you', label: 'Needs you' }], inbox_kinds: [], phases: [{ code: 'build', label: 'Build' }] }

describe('taxonomy cache', () => {
  test('GET /v2/meta/taxonomy once per session; a failure is forgotten so a retry refetches', async () => {
    let fail = true
    const { ctx, calls } = fakeCtx(() => { if (fail) throw new Error('503: {}'); return TAXONOMY })
    await expect(taxonomyOnce(ctx)).rejects.toThrow('503')
    fail = false
    const [a, b] = await Promise.all([taxonomyOnce(ctx), taxonomyOnce(ctx)])
    await taxonomyOnce(ctx)
    expect<unknown[]>([a, b === a, calls.length]).toEqual([TAXONOMY, true, 2])
    expect(fakeCtx().calls).toEqual([])
  })

  test('labels come from the served taxonomy; an unknown code (or none loaded) renders the raw code', () => {
    const t = TAXONOMY as never
    expect([taxonomyLabel(t, 'results', 'pass'), taxonomyLabel(t, 'workstream_statuses', 'needs_you'), taxonomyLabel(t, 'phases', 'build')]).toEqual(['Passed', 'Needs you', 'Build'])
    expect([taxonomyLabel(t, 'results', 'brand_new'), taxonomyLabel(null, 'phases', 'build'), taxonomyLabel(t, 'stages', 'build')]).toEqual(['brand_new', 'build', 'build'])
  })
})

describe('throttled POST /v2/refresh', () => {
  const caps = status(['v2_refresh'])

  test('{} once per session on open, only when v2_refresh is advertised', () => {
    const { ctx, calls } = fakeCtx()
    expect([refreshOnOpen(ctx, status(['v2_events'])), refreshOnOpen(ctx, undefined)]).toEqual([false, false])
    expect([refreshOnOpen(ctx, caps), refreshOnOpen(ctx, caps)]).toEqual([true, false])
    expect(calls).toEqual([{ path: '/v2/refresh', opts: { method: 'POST', body: {} } }])
  })

  test('{workstream} at most once per 60 s per workstream; a failed post is swallowed', async () => {
    const { ctx, calls } = fakeCtx(() => { throw new Error('404: {"detail":{"code":"not_found","message":"No live workstream with that name."}}') })
    const t0 = 1_000_000
    const sent = [
      refreshWorkstream(ctx, caps, 'ws-a', t0), refreshWorkstream(ctx, caps, 'ws-a', t0 + REFRESH_WORKSTREAM_MS - 1), refreshWorkstream(ctx, caps, 'ws-b', t0 + 1),
      refreshWorkstream(ctx, caps, 'ws-a', t0 + REFRESH_WORKSTREAM_MS), refreshWorkstream(ctx, status([]), 'ws-c', t0), refreshWorkstream(ctx, caps, '  ', t0),
    ]
    await tick()
    expect(sent).toEqual([true, false, true, true, false, false])
    expect(calls.map(c => c.opts?.body)).toEqual([{ workstream: 'ws-a' }, { workstream: 'ws-b' }, { workstream: 'ws-a' }])
  })
})

// --- live feed ------------------------------------------------------------------------------------

type Answer = (path: string, opts?: PluginRestOptions) => unknown

/** A feed on a fake clock: `sleep` advances time at once; `answers` reply in order, then the feed is disposed. */
function runFeed(answers: Answer[], { random = 0.5, latency = (_p: string): number => 0 }: { random?: number; latency?: (path: string) => number } = {}) {
  const calls: { path: string; opts: PluginRestOptions | null; at: number }[] = []
  const invalidated: string[] = []
  const sleeps: number[] = []
  const health: FeedHealth[] = []
  let clock = 0
  let feed: InstanceType<typeof LiveFeed> | null = null
  const deps: FeedDeps = {
    rest: (async (path: string, opts?: PluginRestOptions) => {
      calls.push({ path, opts: opts ?? null, at: clock })
      const answer = answers[calls.length - 1]
      if (answer === undefined) {
        feed?.dispose()
        return new Promise(() => undefined)
      }
      clock += latency(path)
      return answer(path, opts)
    }) as PluginContext['rest'],
    invalidate: k => { invalidated.push(k.join('/')) },
    sleep: ms => { sleeps.push(ms); clock += ms; return { promise: Promise.resolve(), cancel: () => undefined } },
    now: () => clock,
    random: () => random,
  }
  feed = new LiveFeed(deps)
  feed.subscribe(h => { health.push(h) })
  return { calls, invalidated, sleeps, health, feed }
}

const page = (cursor: string, events: Rec[] = [], reset = false) => () => ({ cursor, reset, events })
const ev = (entity: string, id = 'x') => ({ seq: 1, entity, id, version: 'v' })
const fail = (err: unknown) => () => { throw err }
const settle = async () => { for (let i = 0; i < 40; i++) await tick() }

describe('live feed', () => {
  test('entity -> invalidated query prefix; unknown entity or reset refreshes every /v2 query', () => {
    expect(invalidationKeys([ev('workstream', 'ws-a'), ev('inbox'), ev('workstream', 'ws-a'), ev('status'), ev('trail'), ev('repos'), ev('policy'), ev('insights')], false)
      .map(k => k.join('/'))).toEqual([
      'factonio/v2/workstream/ws-a', 'factonio/v2/workstreams', 'factonio/v2/inbox', 'factonio/v2/status', 'factonio/v2/trail', 'factonio/v2/repos',
      'factonio/v2/policy', 'factonio/v2/insights',
    ])
    expect(invalidationKeys([ev('inbox'), ev('arena')], false)).toEqual([['factonio', 'v2']])
    expect(invalidationKeys([ev('inbox')], true)).toEqual([['factonio', 'v2']])
    expect(invalidationKeys([], false)).toEqual([])
    expect([isEventsResponse({ cursor: 'c', reset: false, events: [] }), isEventsResponse({ cursor: '', reset: false, events: [] }), isEventsResponse({ cursor: 'c', events: [] }), isEventsResponse({ cursor: 'c', reset: false, events: [{ entity: 1 }] })])
      .toEqual([true, false, false, false])
  })

  test('first call without since, then since=<cursor>&wait=20 with a 30 s timeout; events invalidate their families', async () => {
    const f = runFeed([page('c1'), page('c2', [ev('workstream', 'ws-a'), ev('inbox')]), page('c3', [ev('mystery')]), page('c4', [], true)])
    await settle()
    expect(f.calls.map(c => [c.path, c.opts])).toEqual([
      ['/v2/events', null],
      ['/v2/events?since=c1&wait=20', { timeoutMs: 30000 }],
      ['/v2/events?since=c2&wait=20', { timeoutMs: 30000 }],
      ['/v2/events?since=c3&wait=20', { timeoutMs: 30000 }],
      ['/v2/events?since=c4&wait=20', { timeoutMs: 30000 }],
    ])
    expect(f.invalidated).toEqual(['factonio/v2/workstream/ws-a', 'factonio/v2/workstreams', 'factonio/v2/inbox', 'factonio/v2', 'factonio/v2'])
    expect(f.health).toEqual([{ state: 'live' }])
  })

  test('a 422 cursor refreshes every /v2 query and starts over without since', async () => {
    const f = runFeed([page('c1'), fail(new Error('422: {"detail":{"code":"invalid_request","message":"since must be a cursor returned by GET /v2/events."}}')), page('c9')])
    await settle()
    expect(f.calls.map(c => c.path)).toEqual(['/v2/events', '/v2/events?since=c1&wait=20', '/v2/events', '/v2/events?since=c9&wait=20'])
    expect(f.invalidated).toEqual(['factonio/v2'])
    expect(f.health).toEqual([{ state: 'live' }])
  })

  test('network / 5xx errors back off 1 s doubling to a 30 s cap, paused(retryInMs), reset on success', async () => {
    const down = Array.from({ length: 7 }, (_, i) => fail(i % 2 ? new Error('503: {}') : new TypeError('Failed to fetch')))
    const f = runFeed([...down, page('c1'), fail(new TypeError('Failed to fetch'))])
    await settle()
    const backoff = [1000, 2000, 4000, 8000, 16000, 30000, 30000]
    // The bootstrap page that ends the outage is followed at once by the long poll (no idle rest).
    expect(f.sleeps.slice(0, 8)).toEqual([...backoff, 1000])
    expect<unknown[]>(f.health).toEqual([{ state: 'live' }, ...backoff.map(retryInMs => ({ state: 'paused', retryInMs })), { state: 'live' }, { state: 'paused', retryInMs: 1000 }])
    // A malformed page is a failure too (never a hot loop).
    const bad = runFeed([() => ({ cursor: 'c' }), () => 'nope'])
    await settle()
    expect(bad.sleeps.slice(0, 2)).toEqual([1000, 2000])
  })

  test('±20% jitter around the capped base', () => {
    expect([backoffMs(0, 0), backoffMs(0, 0.5), backoffMs(0, 0.999999)]).toEqual([800, 1000, 1200])
    expect([backoffMs(10, 0), backoffMs(10, 0.999999), backoffMs(-3, 0.5)]).toEqual([BACKOFF_CAP_MS * 0.8, BACKOFF_CAP_MS * 1.2, 1000])
  })

  test('wildcard workstream event invalidates every open workstream detail query', () => {
    // TanStack prefix match: a filter key matches every query key it is an element-wise prefix of.
    const matches = (filter: readonly unknown[], key: readonly unknown[]) => filter.every((part, i) => part === key[i])
    const open = ['factonio', 'v2', 'workstream', 'ws-open']
    for (const id of ['*', '']) {
      const keys = invalidationKeys([ev('workstream', id)], false)
      expect(keys.map(k => k.join('/'))).toEqual(['factonio/v2/workstream', 'factonio/v2/workstreams'])
      expect(keys.some(k => matches(k, open))).toBe(true)
    }
    const exact = invalidationKeys([ev('workstream', 'ws-a')], false)
    expect([exact.some(k => matches(k, open)), exact.some(k => matches(k, ['factonio', 'v2', 'workstream', 'ws-a']))]).toEqual([false, true])
  })

  test('the first long poll starts right after the cursor bootstrap; later quiet polls keep the idle budget', async () => {
    const f = runFeed(Array.from({ length: 12 }, (_, i) => page(`c${i + 1}`)))
    await settle()
    const [boot, first] = f.calls
    expect([boot?.path, first?.path]).toEqual(['/v2/events', '/v2/events?since=c1&wait=20'])
    expect((first?.at ?? Infinity) - (boot?.at ?? 0)).toBeLessThan(100)
    for (const start of f.calls.map(c => c.at)) {
      expect(f.calls.filter(c => c.at >= start && c.at < start + 60_000).length).toBeLessThanOrEqual(4)
    }
    expect(f.calls.slice(2).every((c, i) => c.at - (f.calls[i + 1]?.at ?? 0) >= IDLE_MIN_CYCLE_MS)).toBe(true)
  })

  test('idle: at most 4 requests per minute whether the server holds wait=20 or answers at once', async () => {
    const quiet = Array.from({ length: 40 }, (_, i) => page(`c${i}`))
    for (const latency of [(p: string) => (p.includes('wait=20') ? 20_000 : 0), () => 0]) {
      const f = runFeed(quiet, { latency })
      await settle()
      for (const start of [...f.calls.map(c => c.at), ...Array.from({ length: 60 }, (_, i) => i * 5_000)]) {
        expect(f.calls.filter(c => c.at >= start && c.at < start + 60_000).length).toBeLessThanOrEqual(4)
      }
      expect(f.calls.length).toBe(41)
    }
  })

  test('dispose stops the loop for good; the last unsubscribe stops it and a new subscriber resumes from the cursor', async () => {
    const pending: ((v: unknown) => void)[] = []
    const calls: string[] = []
    const feed = new LiveFeed({
      rest: ((path: string) => { calls.push(path); return new Promise<unknown>(r => { pending.push(r) }) }) as PluginContext['rest'],
      invalidate: () => undefined,
      sleep: () => ({ promise: Promise.resolve(), cancel: () => undefined }),
      now: () => 0,
      random: () => 0.5,
    })
    const off = feed.subscribe(() => undefined)
    pending[0]?.({ cursor: 'c1', reset: false, events: [] })
    await settle()
    off()
    pending[1]?.({ cursor: 'c2', reset: false, events: [ev('inbox')] })
    await settle()
    expect(calls).toEqual(['/v2/events', '/v2/events?since=c1&wait=20'])
    feed.subscribe(() => undefined)
    await settle()
    expect(calls.at(-1)).toBe('/v2/events?since=c1&wait=20')
    feed.dispose()
    pending.at(-1)?.({ cursor: 'c3', reset: false, events: [] })
    feed.subscribe(() => undefined)
    await settle()
    expect(calls).toHaveLength(3)
  })
})

describe('feed-aware queries', () => {
  test('one feed per register(ctx), lazily started by the Beacon; no query polls faster than 60 s and none while live', async () => {
    const seen: UseQueryOptions<unknown>[] = []
    const disposers: (() => void)[] = []
    const events: string[] = []
    env.queryData = { v2: (o: UseQueryOptions<unknown>) => { seen.push(o); return { data: { capabilities: ['v2_events', 'v2_inbox'], attention: { need_you_count: 0, running_count: 0, preview: [] } }, isError: false } } }
    const m = mountArea('status-pill', {
      rest: path => { events.push(path); return new Promise(() => undefined) },
      ctx: { onDispose: (fn: () => void) => { disposers.push(fn) } },
    })
    const registered = disposers.length
    m.render()
    m.render()
    await tick()
    expect([events, disposers.length - registered]).toEqual([['/v2/events'], 1])
    expect(seen.at(-1)?.refetchInterval).toBe(false)
    // ctx.onDispose stops the feed for good: a later subscriber starts nothing.
    for (const d of disposers) d()
    m.unmount()
    m.render()
    await tick()
    expect(events).toEqual(['/v2/events'])
    m.unmount()
    const intervals = seen.map(o => o.refetchInterval).filter((i): i is number => typeof i === 'number')
    expect(intervals.every(i => i >= FALLBACK_REFETCH_MS)).toBe(true)
  })

  test('a query client whose identity changes every render never restarts the feed', async () => {
    const calls: string[] = []
    const { ctx } = fakeCtx(path => { calls.push(path); return new Promise(() => undefined) })
    env.queryData = { v2: () => ({ data: { capabilities: ['v2_events'], attention: null }, isError: false }) }
    const hooks = new Hooks()
    const render = () => {
      env.hooks = hooks
      env.client = makeClient()
      expand(h(Beacon, { ctx }))
      hooks.gc()
      hooks.flush()
    }
    for (let i = 0; i < 5; i++) render()
    await tick()
    hooks.unmount()
    expect(calls).toEqual(['/v2/events'])
  })
})

// --- URL scheme -----------------------------------------------------------------------------------

describe('/factonio URL scheme', () => {
  const ALL = ['work', 'ledger', 'insights', 'settings'] as const
  const SHIPPED = ['ledger', 'insights', 'settings'] as const

  test('tabs, legacy aliases and ?workstream= resolve among the visible tabs', () => {
    const cases: [string | null, string | null, readonly ('work' | 'ledger' | 'insights' | 'settings')[], string | null][] = [
      ['work', null, ALL, 'work'], [null, null, ALL, 'work'], [null, null, SHIPPED, 'ledger'], ['overview', null, ALL, 'insights'],
      ['decisions', 'w', ALL, 'ledger'], [' Repositories ', null, ALL, 'settings'], ['repos', 'w', ALL, 'settings'], ['Settings', null, ALL, 'settings'],
      [null, 'acme-i42', ALL, 'ledger'], ['workstreams', 'w', ALL, 'work'],
      ['inbox', null, ALL, 'work'], [' Inbox ', 'w', ALL, 'work'], ['inbox', null, SHIPPED, 'ledger'], ['bogus', 'w', SHIPPED, 'ledger'], [null, '  ', SHIPPED, 'ledger'], [null, 'w', ['insights'], 'insights'], [null, null, [], null],
    ]
    for (const [tab, ws, visible, want] of cases) expect([tab, ws, visible, resolveTab(tab, ws, visible)]).toEqual([tab, ws, visible, want])
  })

  test('pageHref writes only documented, non-blank parameters in canonical order; navigatePage goes through host.navigate', () => {
    expect(pageHref({})).toBe('/factonio')
    expect(pageHref({ unit: 'unit a/b', ws: 'acme-i42', tab: 'work', stage: 'merge_gate', bogus: 'x', q: '  ' } as never))
      .toBe('/factonio?tab=work&ws=acme-i42&unit=unit+a%2Fb&stage=merge_gate')
    expect(pageHref({ tab: 'ledger', until: '2026-12-09', since: '2026-12-01', repo_scope: 'other', repo: 'r', q: 'gate', preset: 'human', workstream: 'w' }))
      .toBe('/factonio?tab=ledger&preset=human&q=gate&repo=r&repo_scope=other&since=2026-12-01&until=2026-12-09&workstream=w')
    expect(pageHref({ tab: 'settings', harness: '1', repo: 'acme', section: 'list' })).toBe('/factonio?tab=settings&repo=acme&section=list&harness=1')
    env.navigations.length = 0
    navigatePage({ tab: 'insights', range: '7d', repo: 'acme' })
    expect(env.navigations).toEqual(['/factonio?tab=insights&repo=acme&range=7d'])
    env.navigations.length = 0
  })

  test('inbox items navigate from their fields: Inspector, harness drawer, flagged Ledger, else the gate in Work', () => {
    const item = (o: Rec) => ({ id: 'i1', kind: 'land_change', workstream: null, unit_key: null, repo: null, ...o }) as never
    expect([
      inboxItemHref(item({ workstream: 'acme-i42', unit_key: 'pr:42' })), inboxItemHref(item({ workstream: 'acme-i42' })),
      inboxItemHref(item({ kind: 'approve_harness', repo: 'acme' })), inboxItemHref(item({ kind: 'approve_harness' })),
      inboxItemHref(item({ kind: 'audit_finding', repo: 'acme' })), inboxItemHref(item({ kind: 'publish_change' })),
    ]).toEqual([
      '/factonio?tab=work&ws=acme-i42&unit=pr%3A42', '/factonio?tab=work&ws=acme-i42', '/factonio?tab=settings&repo=acme&harness=1',
      '/factonio?tab=work&item=i1', '/factonio?tab=ledger&preset=flagged', '/factonio?tab=work&item=i1',
    ])
  })

  test('the link rule: a needs-you item opens its gate in Work; anything else opens where it is watched', () => {
    const item = (o: Rec) => ({ id: 'i1', kind: 'land_change', workstream: 'acme-i42', unit_key: 'pr:42', repo: 'acme', needs_you: true, ...o }) as never
    expect([
      itemHref(item({})), itemHref(item({ kind: 'approve_harness', workstream: null, unit_key: null })),
      itemHref(item({ needs_you: false })), itemHref(item({ needs_you: false, kind: 'approve_harness', workstream: null, unit_key: null })),
    ]).toEqual(['/factonio?tab=work&item=i1', '/factonio?tab=work&item=i1', '/factonio?tab=work&ws=acme-i42&unit=pr%3A42', '/factonio?tab=settings&repo=acme&harness=1'])
  })

  test('ROUTE: the live search + hash, heard on hashchange and popstate until unsubscribed; subscribe emits at once', () => {
    setLocation('#/factonio?tab=inbox')
    const heard: string[] = []
    const off = ROUTE.listen(v => heard.push(v))
    const offSub = ROUTE.subscribe(v => heard.push(`sub:${v}`))
    expect([ROUTE.get(), ROUTE.value, heard]).toEqual(['#/factonio?tab=inbox', '#/factonio?tab=inbox', ['sub:#/factonio?tab=inbox']])
    setLocation('#/factonio?tab=ledger', '?x=1')
    Object.defineProperty(globalThis, 'location', { value: { hash: '#/factonio?tab=repos', search: '' }, configurable: true, writable: true })
    globalThis.dispatchEvent(new Event('popstate'))
    off()
    offSub()
    setLocation('#/factonio?tab=insights')
    expect(heard).toEqual(['sub:#/factonio?tab=inbox', '?x=1#/factonio?tab=ledger', 'sub:?x=1#/factonio?tab=ledger', '#/factonio?tab=repos', 'sub:#/factonio?tab=repos'])
  })

  test('readRoute reads documented params (legacy tenant included); invalid enumerated values read as absent', () => {
    const r = atLocation('#/factonio?tab=workstreams&ws=w1&unit=u%2F1&stage=merge_gate&preset=bogus&range=90d&section=policy&harness=1&tenant=t1&repo_scope=other', readRoute)
    expect(r).toMatchObject({ tab: 'workstreams', ws: 'w1', unit: 'u/1', stage: 'merge_gate', preset: null, range: null, section: 'policy', harness: true, workstream: 't1', repo_scope: 'other' })
    const r2 = atLocation('#/factonio?stage=timeline&harness=true&range=7d&preset=flagged', readRoute)
    expect([r2.stage, r2.harness, r2.range, r2.preset, r2.tab]).toEqual([null, false, '7d', 'flagged', null])
  })
})

// --- design-system primitives ----------------------------------------------------------------------

describe('design-system primitives', () => {
  test('Badge: two sizes, five tones, shape glyphs for ok / bad / warn only', () => {
    const badge = (props: Rec) => get(renderOnce(() => h(Badge, { ...props, children: 'Label' })), n => n.type === 'span')
    const read = (n: HostNode) => [n.props['className'], n.props['data-tone'], find(n, x => x.type === 'svg')?.node.props['data-glyph'] ?? null]
    expect([{ tone: 'ok' }, { tone: 'bad', size: 'md' }, { tone: 'warn' }, { tone: 'info' }, {}, { tone: 'ok', glyph: null }, { tone: 'info', glyph: 'spin' }].map(p => read(badge(p)))).toEqual([
      ['fc2-badge fc2-badge--sm', 'ok', 'dot'], ['fc2-badge fc2-badge--md', 'bad', 'x'], ['fc2-badge fc2-badge--sm', 'warn', 'dia'],
      ['fc2-badge fc2-badge--sm', 'info', null], ['fc2-badge fc2-badge--sm', 'muted', null], ['fc2-badge fc2-badge--sm', 'ok', null], ['fc2-badge fc2-badge--sm', 'info', 'spinner'],
    ])
  })

  test('Spine: one shape glyph per served stage state, named as one image', () => {
    const tree = renderOnce(() => h(Spine, { states: ['pass', 'running', 'pending', 'fail'], labels: ['Build', 'Mechanical Verification', 'AI Verification', 'Merge Gate'] }))
    const spine = get(tree, byAttr('role', 'img'))
    expect(spine.props['aria-label']).toBe('Build passed, Mechanical Verification running, AI Verification waiting, Merge Gate rejected')
    expect(findAll(spine, n => n.type === 'svg').map(x => x.node.props['data-glyph'])).toEqual(['dot', 'spinner', 'ring', 'x'])
    expect(get(renderOnce(() => h(Spine, { states: ['warn', 'skipped'], labels: [] })), byAttr('role', 'img')).props['aria-label']).toBe('Stage 1 needs attention, Stage 2 skipped')
  })

  test('Seg, Disclosure, KeyValue and CopyCommand', async () => {
    const picked: string[] = []
    const seg = renderOnce(() => h(Seg, { label: 'Status', value: 'all', onChange: (v: string) => picked.push(v), options: [{ value: 'all', label: 'All' }, { value: 'needs_you', label: 'Needs you', count: 3 }] }))
    expect(get(seg, byAttr('role', 'group')).props['aria-label']).toBe('Status')
    expect(findAll(seg, n => n.type === 'button').map(b => [normText(b.node), b.node.props['aria-pressed']])).toEqual([['All', 'true'], ['Needs you 3', 'false']])
    fire(find(seg, byAttr('data-value', 'needs_you')))
    expect(picked).toEqual(['needs_you'])

    env.hooks = new Hooks()
    const disc = () => expand(h(Disclosure, { id: 'd1', summary: 'Details', children: 'Body' }))
    let tree = disc()
    expect([get(tree, byAttr('aria-controls', 'd1')).props['aria-expanded'], get(tree, byAttr('id', 'd1')).props['hidden'], normText(tree)]).toEqual(['false', true, 'Details'])
    fire(find(tree, byAttr('aria-controls', 'd1')))
    tree = disc()
    expect([get(tree, byAttr('aria-controls', 'd1')).props['aria-expanded'], get(tree, byAttr('id', 'd1')).props['hidden'], normText(tree)]).toEqual(['true', false, 'Details Body'])

    const kv = get(renderOnce(() => h(KeyValue, { rows: [['Head', 'a1b2c3d'], ['Method', 'squash']] })), n => n.type === 'dl')
    expect(findAll(kv, n => n.type === 'dt' || n.type === 'dd').map(x => `${x.node.type}:${normText(x.node)}`)).toEqual(['dt:Head', 'dd:a1b2c3d', 'dt:Method', 'dd:squash'])

    const copied: string[] = []
    const ctx = { os: { writeClipboard: async (t: string) => { copied.push(t); return true } } }
    const cmd = renderOnce(() => h(CopyCommand, { ctx, command: 'hermes factonio harness approve .', what: 'approve command' }))
    expect(get(cmd, byAttr('data-action', 'copy')).props['aria-label']).toBe('Copy approve command')
    env.notifications.length = 0
    fire(find(cmd, byAttr('data-action', 'copy')))
    await tick()
    expect([copied, env.notifications]).toEqual([['hermes factonio harness approve .'], [{ kind: 'info', message: 'Copied approve command' }]])
  })
})
