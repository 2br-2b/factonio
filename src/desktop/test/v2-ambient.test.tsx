// Ambient surfaces kept in step with the Inbox: the Beacon's global Inbox popover, the `::your-turn` card and their
// needs-you rows revealing the item in the session rail (end to end). No JSX: views load after ./harness mocks the
// jsx-runtime.
import { afterEach, describe, expect, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult } from './harness'
import type { Storage } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, keydown, makeStorage, mountArea, must, normText, patchHost, registerPlugin, Hooks, expand, tick } from './harness'

const { beaconTitle } = await import('../views/ambient/Beacon')

type Rec = Record<string, unknown>
type Opts = UseQueryOptions<unknown>

const S = 'sess_rail'
const CAPS = ['v2_events', 'v2_inbox', 'v2_workstreams', 'v2_refresh']
const ok = (data: unknown): QueryResult => ({ data, isLoading: false, isError: false })
const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }

const TAXONOMY = {
  version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [],
  // Served like the backend: the framing stage first, then the four unit stages a spine names (S1).
  stages: [{ code: 'framing', label: 'Define / Design' }, { code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }],
  inbox_kinds: [{ code: 'land_change', label: 'Ready to land' }, { code: 'approve_design', label: 'Approve design' }, { code: 'review_rejection', label: 'Review rejection' }],
  card_phases: [{ code: 'build', label: 'Build' }, { code: 'verify-code', label: 'Code Check' }, { code: 'verify-behavior', label: 'Behavior Check' }],
  results: [{ code: 'pass', label: 'Pass', tone: 'ok' }, { code: 'reject', label: 'Reject', tone: 'bad' }],
}
const BADGE: Rec = { merged: 'Merged', queued: 'Queued', running: 'Running', gate_wait: 'Waiting on CI' }
const unit = (key: string, state: string, title = `Unit ${key}`, o: Rec = {}) => ({
  key, title, state, spine: ['pass', 'pass', state === 'running' ? 'running' : 'pending', 'pending'], badge: BADGE[state] ?? state, tone: 'info',
  change: null, featured_stage: state === 'running' ? 'ai_verification' : 'merge_gate', ...o,
})
const ws = (workstream: string, status: string, units: Rec[], o: Rec = {}) => ({
  workstream, title: `WS ${workstream}`, repo: 'acme', mode: 'feature', status, status_label: status === 'needs_you' ? 'Needs you' : status, tone: 'warn',
  framing: { define: 'done', design: 'done' }, planned_units: units.length, done_units: 0, running_count: 0, needs_you_count: 0,
  latest_activity_ms: 1, created_ms: 1, version: 'v', units, ...o,
})
const MERGED = [unit('m1', 'merged'), unit('m2', 'merged'), unit('m3', 'merged')]
const WORKSTREAMS = {
  scope: 'session', next_cursor: null, has_more: false, total_count: 3, counts: { needs_you: 1, attention: 0, in_progress: 1, waiting: 0, done: 1 },
  workstreams: [
    ws('alpha', 'needs_you', [unit('pr:1', 'gate_wait', 'Land me', { change: { forge: 'github', change_id: 41, url: null, head_sha: null } }), unit('pr:2', 'running', 'Busy one')]),
    ws('beta', 'in_progress', [...MERGED, unit('pr:9', 'queued')]),
    ws('gamma', 'done', [unit('m4', 'merged'), unit('m5', 'merged')]),
  ],
}
const item = (id: string, kind: string, needs: boolean, o: Rec = {}) => ({
  id, kind, needs_you: needs, title: `Item ${id}`, sentence: 's', context: `ctx ${id}`, workstream: 'alpha', unit_key: 'pr:1', repo: 'acme',
  card_id: null, created_ms: 1, deep_link: '/v2/workstreams/alpha', actions: [], ...o,
})
const LAND = {
  kind: 'land_change', label: 'Land #41', consequence_label: 'Squash-merges #41.', enabled: true, disabled_reason: null, endpoint: '/v2/land', method: 'POST',
  pins: { expected_head_sha: 'abcdef1234567890' }, inputs: [], confirmation: 'hold_or_sha', accepts_idempotency_key: true,
}
const SESSION_INBOX = { scope: 'session', version: 'i', summary: { need_you_count: 2, running_count: 1, preview: [], outside_need_you_count: 3 }, items: [item('land:1', 'land_change', true, { actions: [LAND] }), item('design:a', 'approve_design', true, { unit_key: null }), item('fyi:1', 'land_change', false)] }
const status = (attention: unknown, caps: string[] = CAPS) => ({ ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: caps, attention })
const ATT = (need: number) => ({ need_you_count: need, running_count: 1, preview: [] })

interface Answers { [key: string]: unknown }

describe('ambient rows reveal a blocked card\'s intervention row', () => {
  const IV_TAXONOMY = { ...TAXONOMY, intervention_types: [{ code: 'decision', label: 'Decision' }, { code: 'blocker', label: 'Blocker' }, { code: 'message', label: 'Message' }] }
  const intervention = { type: 'decision', provenance: 'structured', unavailable_reason: null, headline: 'Which store holds the signing keys for every staging and production deploy?', why: 'w',
    who_can_act: 'The Repository owner.', options: [{ id: 'vault', label: 'Vault', consequence: 'c', recommended: true }], recommendation: { option_id: 'vault', why: 'r' }, condition: null, parked: null,
    replies_since: 0, message_clipped: false, request_key: 'rk', responses: [{ id: 'vault', label: 'Draft answer: Vault', effect: 'e', draft: 'd' }] }
  const dec = item('dec:7', 'reply_blocked', true, { title: 'Pick a key \u202estore', card_id: 't_7', context: 'A clipped worker message', in_session: true, intervention })
  const items = [dec, ...COCKPIT_INBOX.items.slice(0, 2)]
  const answers = () => cockpit({ status: status(ATT(3), [...CAPS, 'v2_interventions']), 'meta/taxonomy': IV_TAXONOMY, [`inbox/session/${S}`]: { ...COCKPIT_INBOX, items },
    'inbox/global': { ...GLOBAL_INBOX, items }, 'workstreams/global/in_progress': RUNNING })
  const reads = () => [...new Set(env.queries.filter(q => q.key[3] === 'item' && q.enabled).map(q => String(q.key[4])))]

  test('Beacon and ::your-turn rows show served text through the marker renderer; a blocked card\'s popover line is its type, never its clipped message', () => {
    const pop = get(openBeacon(answers()).tree, byAttr('role', 'dialog'))
    const row = revealRow(pop, 'dec:7').node
    expect([normText(row), find(row, byAttr('data-mark', 'U+202E')) !== null]).toEqual(['Pick a key U+202E store Decision', true])
    const yt = revealRow(renderYourTurn({ attrs: { do: 'x' }, sessionId: S }, {}, { focused: S })(), 'dec:7').node
    expect([normText(yt), find(yt, byAttr('data-mark', 'U+202E')) !== null]).toEqual(['Pick a key U+202E store', true])
  })

  // F2: a decision and a draft-less blocker past the three-row fold; each reveal opens its card.
  const RECHECK = { ...LAND, kind: 'recheck_blocker', label: 'Check again', consequence_label: 'Reads git status. Changes nothing.', endpoint: '/v2/inbox/blk:8/recheck', pins: {}, confirmation: 'none', accepts_idempotency_key: false }
  const blk = item('blk:8', 'reply_blocked', true, { title: 'Role drift', card_id: 't_8', in_session: true, actions: [RECHECK], intervention: { ...intervention, type: 'blocker', headline: 'Role drift stopped this card',
    options: [], recommendation: null, responses: [], request_key: 'rk8', condition: { code: 'role_drift', reported_ms: Date.now(), check: 'not_checked', checked_ms: null, repo: 'acme', facts: ['AGENTS.md'], facts_withheld: 0 } } })
  const folded = [...COCKPIT_INBOX.items.slice(0, 3), dec, blk]
  const foldedAnswers = (o: Answers = {}) => cockpit({ status: status(ATT(5), [...CAPS, 'v2_interventions']), 'meta/taxonomy': IV_TAXONOMY, [`inbox/session/${S}`]: { ...COCKPIT_INBOX, items: folded.map(i => ({ ...i })) },
    'inbox/global': { ...GLOBAL_INBOX, items: folded }, 'workstreams/global/in_progress': RUNNING, ...o })
  const detail = (it: Rec) => ({ item: it, message: null, attempts: [], evidence: [], runs: [], meta: {}, version: 'v', comments: [], comments_total: 0, prior: [], prior_total: 0, prior_next: null,
    request_key: (it['intervention'] as Rec)['request_key'] })
  const settled = { 'inbox/item/dec:7//': detail(dec), 'inbox/item/blk:8//': detail(blk) }

  test('a reveal past the fold opens the card (one detail read) and focuses its first draft, else its action; it stays open through a refresh, a settled read and a remount', async () => {
    const reveals = [
      ['beacon', (storage: Storage) => { fire(revealRow(openBeacon(foldedAnswers(), { focused: S, storage }).tree, 'dec:7')) }, 'dec:7', `Draft answer: Vault: ${String(dec['title'])}`],
      ['your-turn', (storage: Storage) => { fire(revealRow(renderYourTurn({ attrs: { do: 'x' }, sessionId: S }, {}, { focused: S, storage })(), 'dec:7')) }, 'dec:7', `Draft answer: Vault: ${String(dec['title'])}`],
      ['blocker', (storage: Storage) => { fire(revealRow(openBeacon(foldedAnswers(), { focused: S, storage }).tree, 'blk:8')) }, 'blk:8', 'Check again: Role drift'],
    ] as const
    for (const width of [260, 320, 560]) {
      for (const [name, click, id, target] of reveals) {
        const storage = makeStorage()
        const rail = mountRail({ width, storage, answers: foldedAnswers() })
        rail.render()
        withReveal(() => { click(storage) })
        rail.render()
        rail.render()
        await settle()
        const row = () => stackItem(rail.render(), id)
        const state = () => [row().props['data-open'], get(row(), byAttr('data-action', 'toggle-item')).props['aria-expanded'], find(row(), hasCls('fc2-iv')) !== null]
        expect([width, name, ...state(), rail.focusLog.at(-1), storage.data['rail.focus'], reads()]).toEqual([width, name, 'true', 'true', true, target, null, [id]])
        // A list refresh (a new answer), then the detail settles: still open, nothing else read.
        serve(foldedAnswers())
        rail.render()
        serve(foldedAnswers(settled))
        rail.render()
        await settle()
        expect([width, name, ...state(), get(row(), hasCls('fc2-iv')).props['data-read'], reads()]).toEqual([width, name, 'true', 'true', true, 'settled', [id]])
        // A remount (a host that rebuilds the sidebar, or a list that reloads from empty) keeps it open.
        rail.unmount()
        const again = mountRail({ width, storage, answers: foldedAnswers(settled) })
        fire(find(again.render(), byAttr('data-action', 'fold-needs')))
        expect([width, name, stackItem(again.render(), id).props['data-open'], reads()]).toEqual([width, name, 'true', [id]])
        again.unmount()
      }
    }
  })
})

/** Answer `['factonio','v2',...rest]` queries by `rest.join('/')`; anything unlisted stays loading. */
function serve(answers: Answers) {
  env.queryData = { v2: (o: Opts) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
  } }
}
const sessionAnswers = (o: Answers = {}): Answers => ({
  status: status(ATT(5)), 'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: WORKSTREAMS, [`inbox/session/${S}`]: SESSION_INBOX,
  ...o,
})

afterEach(() => {
  env.queryData = {}
  env.navigations.length = 0
  Reflect.deleteProperty(globalThis, 'ResizeObserver')
})

function withWidth(width: number) {
  ;(globalThis as Rec)['ResizeObserver'] = class {
    constructor(private readonly cb: (e: unknown[]) => void) {}
    observe() { this.cb([{ contentRect: { width } }]) }
    disconnect() { /* nothing to release */ }
  }
}

function mountRail(opts: { focused?: string | null; width?: number; answers?: Answers; storage?: Storage; rest?: (p: string, o?: unknown) => unknown; ctx?: Rec } = {}): Mounted {
  if (opts.width !== undefined) withWidth(opts.width)
  serve(opts.answers ?? sessionAnswers())
  return mountArea('pane', { focused: opts.focused === undefined ? S : opts.focused, storage: opts.storage ?? makeStorage(), ...(opts.rest ? { rest: opts.rest } : {}), ...(opts.ctx ? { ctx: opts.ctx } : {}) })
}

const link = (tree: unknown, text: string) => get(tree, n => n.type === 'a' && normText(n).startsWith(text), `link ${text}`)
const hit = (tree: unknown, pred: (n: HostNode) => boolean) => must(find(tree, pred), 'target')
const segBtn = (tree: unknown, v: string) => hit(tree, n => n.props['className'] === 'fc2-seg-btn' && n.props['data-value'] === v)

// --- sidebar fixtures (as in v2-rail.test.tsx) ----------------------------------------------------------

const WHY = [{ name: 'reason', label: 'Why', type: 'multiline', required: true, max_length: 500 }]
const APPROVE = { ...LAND, kind: 'approve_design', label: 'Approve design', consequence_label: 'Units are planned from this design.', endpoint: '/designs/approve', pins: { workstream: 'alpha' }, inputs: WHY, confirmation: 'confirm', accepts_idempotency_key: false }
const REVISE = { ...APPROVE, kind: 'reject_design', label: 'Request revision', consequence_label: 'Design runs again with your note.', endpoint: '/designs/reject' }
const PUBLISH = { ...LAND, kind: 'publish_change', label: 'Publish change', consequence_label: 'Pushes the branch.', endpoint: '/changes/publish', pins: { expected_digest: '0123abcd99' }, accepts_idempotency_key: false }
const COCKPIT_INBOX = { ...SESSION_INBOX, summary: { ...SESSION_INBOX.summary, need_you_count: 6 }, items: [
  item('land:1', 'land_change', true, { actions: [LAND] }),
  item('design:a', 'approve_design', true, { unit_key: null, title: 'Approve the export design', actions: [APPROVE, REVISE] }),
  item('reply:1', 'reply_blocked', true, { unit_key: 'pr:2', title: 'Pick a key store', context: 'Which store holds the keys?', card_id: 't_77' }),
  item('pub:1', 'publish_change', true, { unit_key: null, workstream: null, actions: [PUBLISH] }),
  item('land:5', 'land_change', true, { unit_key: 'pr:9', actions: [{ ...LAND, label: 'Land #45', pins: { expected_head_sha: 'feedbeef00' } }] }),
  item('fyi:1', 'review_rejection', false, { sentence: 'Retry 2 of 3 is running.', context: 'Retry 2 of 3 is running' }),
] }
const cockpit = (o: Answers = {}) => sessionAnswers({ [`inbox/session/${S}`]: COCKPIT_INBOX, ...o })
const stackItem = (tree: unknown, id: string) => get(get(tree, hasCls('fc2-needs')), n => n.type === 'li' && n.props['data-id'] === id, `item ${id}`)
const ids = (tree: unknown) => findAll(get(tree, hasCls('fc2-needs')), n => n.type === 'li' && n.props['data-variant'] === 'rail').map(h => h.node.props['data-id'])
const act = (n: HostNode, handler: string, ev: unknown = {}) => (n.props[handler] as (e: unknown) => unknown)(ev)
const settle = async () => { for (let i = 0; i < 5; i++) await tick() }

// --- Beacon popover ---------------------------------------------------------------------------------

const GLOBAL_INBOX = { scope: 'global', version: 'g', summary: { need_you_count: 2, running_count: 9, preview: [] }, items: [
  item('land:1', 'land_change', true), item('harness:acme', 'approve_harness', true, { workstream: null, unit_key: null }), item('fyi:2', 'land_change', false, { context: null }),
] }
const RUNNING = { scope: 'global', next_cursor: null, has_more: false, total_count: 2, counts: {}, workstreams: [
  ws('r1', 'in_progress', Array.from({ length: 6 }, (_, i) => unit(`a${i}`, 'running')).concat([unit('q', 'queued')])),
  ws('r2', 'in_progress', Array.from({ length: 3 }, (_, i) => unit(`b${i}`, 'running'))),
] }
const BEACON_ATT = { need_you_count: 2, running_count: 9, preview: [] }
const BEACON_LABEL = 'Factonio: 2 need you · 9 running. Open the global inbox'
const beaconAnswers = (o: Answers = {}): Answers => ({ status: status(BEACON_ATT), 'meta/taxonomy': TAXONOMY, 'inbox/global': GLOBAL_INBOX, 'workstreams/global/in_progress': RUNNING, ...o })
const beaconBtn = (tree: unknown) => get(tree, hasCls('fc2-beacon'))
const revealRows = (tree: unknown) => findAll(tree, byAttr('data-action', 'reveal-item')).map(h => [h.node.type, h.node.props['data-id'], h.node.props['href']])
const revealRow = (tree: unknown, id: string) => hit(tree, n => n.props['data-action'] === 'reveal-item' && n.props['data-id'] === id)

function openBeacon(answers: Answers = beaconAnswers(), opts: Parameters<typeof mountArea>[1] = {}) {
  serve(answers)
  const m = mountArea('status-pill', opts)
  fire(find(m.render(), hasCls('fc2-beacon')))
  return { m, tree: m.render() }
}

/** Run `fn` with `host.revealPane` recording its pane ids (or absent, for an older host). */
function withReveal<T>(fn: (reveals: unknown[]) => T, supported = true): T {
  const reveals: unknown[] = []
  const restore = patchHost({ revealPane: supported ? (id: unknown) => { reveals.push(id) } : undefined })
  try { return fn(reveals) } finally { restore() }
}

describe('Beacon global Inbox popover', () => {
  test('need-you rows are reveal buttons (no href, no ↗); Being handled, Running · N (at most 8) and Open page keep ↗ links', () => {
    const { tree } = openBeacon()
    const pop = get(tree, byAttr('role', 'dialog'))
    expect([beaconBtn(tree).props['aria-expanded'], beaconBtn(tree).props['aria-haspopup']]).toEqual(['true', 'dialog'])
    expect(findAll(pop, n => n.type === 'h2' || n.type === 'h3').map(h => normText(h.node))).toEqual(['2 need you', 'Being handled · nothing needed from you', 'Running · 9'])
    // D2: a needs-you row reveals the item in the sidebar; only a link carrying ↗ changes the canvas.
    expect(revealRows(pop)).toEqual([['button', 'land:1', undefined], ['button', 'harness:acme', undefined]])
    // A blocker row: the warn diamond (no kind badge), the title, then `<kind label> · <context>`.
    expect(findAll(pop, byAttr('data-action', 'reveal-item')).map(h => normText(h.node))).toEqual(['Item land:1 Ready to land · ctx land:1', 'Item harness:acme approve_harness · ctx harness:acme'])
    expect([findAll(pop, hasCls('fc2-badge')).length, findAll(revealRow(tree, 'land:1').node, byAttr('data-glyph', 'dia')).length, normText(get(pop, hasCls('fc2-pop-head')))]).toEqual([0, 1, '2 need you All chats, all repositories Open page ↗'])
    const hrefs = findAll(pop, n => n.type === 'a' && String(n.props['className']).includes('fc2-pop-row')).map(h => h.node.props['href'])
    // K6: a being-handled row opens where it is watched (the Inspector).
    expect(hrefs[0]).toBe('/factonio?tab=work&ws=alpha&unit=pr%3A1')
    expect(hrefs.length).toBe(1 + 8)
    const anchors = findAll(pop, n => n.type === 'a').map(h => normText(h.node))
    expect([anchors.filter(t => !t.endsWith('↗')), link(pop, 'Open page').props['href']]).toEqual([[], '/factonio?tab=work'])
    // S1: a running unit's spine names the four unit stages, never the framing stage.
    expect(String(findAll(pop, hasCls('fc2-spine'))[0]?.node.props['aria-label'])).toMatch(/^Build \w+, Mechanical Verification \w+, AI Verification \w+, Merge Gate \w+$/)
    expect(normText(pop)).toContain('and 1 more in Work')
    expect([normText(pop).includes('maintenance item'), normText(pop).includes('All sessions')]).toEqual([false, false])
  })

  test('Running · N is the served /status running_count, never page 1 of the paginated list', () => {
    const page = { ...RUNNING, has_more: true, next_cursor: 'c50', total_count: 65, workstreams: Array.from({ length: 50 }, (_, i) => ws(`w${i}`, 'in_progress', [unit(`u${i}`, 'running')])) }
    const { tree } = openBeacon(beaconAnswers({ status: status({ ...BEACON_ATT, running_count: 65 }), 'workstreams/global/in_progress': page }))
    const pop = get(tree, byAttr('role', 'dialog'))
    expect(findAll(pop, n => n.type === 'h3').map(h => normText(h.node))).toContain('Running · 65')
    expect(link(pop, 'and 57 more in Work').props['href']).toBe('/factonio?tab=work&status=in_progress')
    // A stale count lower than what is listed still points at the rest while the server says has_more.
    const stale = openBeacon(beaconAnswers({ status: status({ ...BEACON_ATT, running_count: 3 }), 'workstreams/global/in_progress': page })).tree
    expect(link(get(stale, byAttr('role', 'dialog')), 'More in Work').props['href']).toBe('/factonio?tab=work&status=in_progress')
  })

  test('a needs-you row closes and reveals the item in the sidebar (This chat when served in_session, else All chats), never navigating', () => {
    const inbox = { ...GLOBAL_INBOX, items: [item('land:1', 'land_change', true, { in_session: true }), item('harness:acme', 'approve_harness', true, { in_session: false }), item('far:9', 'land_change', true, { in_session: null })] }
    for (const [id, scope] of [['land:1', 'session'], ['harness:acme', 'global'], ['far:9', 'global']] as const) {
      const storage = makeStorage()
      const { m, tree } = openBeacon(beaconAnswers({ 'inbox/global': inbox }), { storage })
      withReveal(reveals => {
        fire(revealRow(tree, id))
        expect([id, reveals, env.navigations, storage.data['rail.focus']]).toEqual([id, ['factonio:pane'], [], { itemId: id, scope, at: expect.any(Number) }])
      })
      // Closed without taking focus back: the sidebar item takes it.
      expect([find(m.render(), byAttr('role', 'dialog')), m.focusLog.at(-1)]).toEqual([null, 'dialog'])
    }
    // A host that cannot reveal panes opens the item on the page instead.
    const storage = makeStorage()
    const { m, tree } = openBeacon(beaconAnswers({ 'inbox/global': inbox }), { storage })
    withReveal(reveals => { fire(revealRow(tree, 'harness:acme')); expect(reveals).toEqual([]) }, false)
    expect([env.navigations, storage.data['rail.focus'], find(m.render(), byAttr('role', 'dialog'))]).toEqual([['/factonio?tab=work&item=harness%3Aacme'], undefined, null])
  })

  test('a ↗ row navigates and closes; Escape and an outside pointer close and restore focus to the Beacon', async () => {
    let { m, tree } = openBeacon()
    fire(find(tree, n => n.type === 'a' && normText(n).startsWith('Item fyi:2')))
    tree = m.render()
    expect([env.navigations, find(tree, byAttr('role', 'dialog'))]).toEqual([['/factonio?tab=work&ws=alpha&unit=pr%3A1'], null])
    ;({ m, tree } = openBeacon())
    expect(m.focusLog.at(-1)).toBe('dialog')
    keydown(get(tree, byAttr('role', 'dialog')), 'Escape')
    tree = m.render()
    expect([find(tree, byAttr('role', 'dialog')), m.focusLog.at(-1)]).toEqual([null, BEACON_LABEL])
    const listeners: Record<string, (e: unknown) => void> = {}
    const doc = globalThis.document as unknown as Rec
    const body = { tag: 'BODY' }
    doc['body'] = body
    doc['addEventListener'] = (type: string, fn: (e: unknown) => void) => { listeners[type] = fn }
    doc['removeEventListener'] = (type: string) => { Reflect.deleteProperty(listeners, type) }
    // A pointer on non-focusable chat text: the browser's own mousedown then drops focus to BODY.
    const outside = (activeAfter: unknown, label: string) => {
      must(listeners['pointerdown'], 'pointerdown listener')({ target: {} })
      doc['activeElement'] = activeAfter
      m.focusLog.push(label)
    }
    try {
      ;({ m, tree } = openBeacon())
      outside(body, 'BODY')
      await tick()
      tree = m.render()
      expect([find(tree, byAttr('role', 'dialog')), m.focusLog.at(-1), Object.keys(listeners)]).toEqual([null, BEACON_LABEL, []])
      // A pointer onto another focusable control keeps that focus.
      ;({ m, tree } = openBeacon())
      outside({ tag: 'INPUT' }, 'composer')
      await tick()
      expect([find(m.render(), byAttr('role', 'dialog')), m.focusLog.at(-1)]).toEqual([null, 'composer'])
    } finally {
      for (const k of ['addEventListener', 'removeEventListener', 'activeElement', 'body']) Reflect.deleteProperty(doc, k)
    }
  })

  test('attention: null with v2_inbox is a temporarily unavailable store, not an older backend; previews are guarded', () => {
    serve({ status: status(null) })
    const gone = beaconBtn(mountArea('status-pill').render())
    expect([gone.props['data-state'], gone.props['title']]).toEqual(['unavailable', 'Factonio counts are temporarily unavailable; retrying.'])
    serve({ status: status(ATT(1), ['v2_refresh']) })
    const old = beaconBtn(mountArea('status-pill').render())
    expect([old.props['data-state'], old.props['title']]).toEqual(['unsupported', 'The Beacon needs a newer Factonio backend.'])
    expect(beaconTitle({ need_you_count: 1, running_count: 0, audit_count: 0, preview: null as never, outside_need_you_count: null, maintenance_count: 0 })).toBe('1 needs you · nothing running')
    // The popover of an older backend names what is missing instead of probing.
    const { tree } = openBeacon({ status: status(ATT(1), ['v2_inbox']) })
    expect(normText(get(tree, byAttr('role', 'dialog')))).toContain('The global Inbox needs a newer Factonio backend.')
  })
})

// --- served lanes: blockers only; maintenance is one quiet line ------------------------------------------

const lane = (o: Rec, served: string) => ({ ...o, lane: served, lane_reason: served === 'maintenance' ? `Change ${String(o['id'])} was merged on the forge without a countersign.` : null })
const MAINTENANCE = Array.from({ length: 5 }, (_, i) => lane(item(`rej:${i}`, 'review_rejection', false, { workstream: null, unit_key: null }), 'maintenance'))
const CALM_ATT = { need_you_count: 0, running_count: 3, audit_count: 0, preview: [], maintenance_count: 5 }
const CALM_INBOX = { ...GLOBAL_INBOX, summary: CALM_ATT, items: [lane(item('fyi:2', 'land_change', false), 'handled'), ...MAINTENANCE] }

describe('served lanes in the Beacon, its popover and ::your-turn', () => {
  test('calm (five maintenance items): no diamond, no warn tone, no blocker row; one quiet `5 maintenance items ↗` to the first in Work', () => {
    const { tree } = openBeacon(beaconAnswers({ status: status(CALM_ATT), 'inbox/global': CALM_INBOX }))
    const pop = get(tree, byAttr('role', 'dialog'))
    expect([normText(beaconBtn(tree)), findAll(beaconBtn(tree), byAttr('data-glyph', 'dia')).length, findAll(tree, byAttr('data-tone', 'warn')).length]).toEqual(['Nothing needs you · 3 running', 0, 0])
    expect([normText(get(pop, hasCls('fc2-pop-head'))), revealRows(pop), findAll(pop, hasCls('fc2-badge')).length]).toEqual(['Nothing needs you All chats, all repositories Open page ↗', [], 0])
    // `Being handled` lists the handled lane only; maintenance rows are summarized at the foot, after `Running`.
    const rows = findAll(pop, n => n.type === 'a' && String(n.props['className']).includes('fc2-pop-row')).map(h => normText(h.node))
    expect([rows[0], rows.some(t => t.startsWith('Item rej:'))]).toEqual(['Item fyi:2 ctx fyi:2 ↗', false])
    const foot = link(pop, '5 maintenance items')
    expect([foot.props['href'], normText(pop).endsWith('5 maintenance items ↗')]).toEqual(['/factonio?tab=work&item=rej%3A0', true])
    // Absent at zero, and on a gateway that serves no count.
    for (const summary of [{ ...CALM_ATT, maintenance_count: 0 }, { need_you_count: 0, running_count: 3, preview: [] }]) {
      const again = get(openBeacon(beaconAnswers({ status: status(CALM_ATT), 'inbox/global': { ...CALM_INBOX, summary } })).tree, byAttr('role', 'dialog'))
      expect(normText(again).includes('maintenance item')).toBe(false)
    }
  })

  test('blocking: `◆ N need you · M running`; a needs_you-lane row is a blocker, a maintenance one never is', () => {
    const items = [lane(item('land:1', 'land_change', true), 'needs_you'), ...MAINTENANCE]
    const att = { ...CALM_ATT, need_you_count: 1 }
    const { tree } = openBeacon(beaconAnswers({ status: status(att), 'inbox/global': { ...CALM_INBOX, summary: att, items } }))
    expect([normText(beaconBtn(tree)), findAll(beaconBtn(tree), byAttr('data-glyph', 'dia')).length, revealRows(get(tree, byAttr('role', 'dialog')))]).toEqual(['1 needs you · 3 running', 1, [['button', 'land:1', undefined]]])
    serve({ status: status(att), 'meta/taxonomy': TAXONOMY, [`inbox/session/${S}`]: { ...SESSION_INBOX, items } })
    const list = get(renderYourTurn({ attrs: { do: 'x' }, sessionId: S })(), hasCls('fc2-yt-items'))
    expect(revealRows(list)).toEqual([['button', 'land:1', undefined]])
    serve({ status: status(CALM_ATT), [`inbox/session/${S}`]: { ...SESSION_INBOX, items: MAINTENANCE } })
    expect(normText(renderYourTurn({ attrs: { do: 'x' }, sessionId: S })())).toContain('Nothing else needs you in this chat.')
  })
})

// --- ::your-turn ---------------------------------------------------------------------------------------

function renderYourTurn(props: Rec, ctx: Rec = {}, opts: { focused?: string | null; storage?: Storage } = {}) {
  const yt = must(registerPlugin({ ctx, ...opts }).regs.find(r => r.id === 'your-turn'))
  const hooks = new Hooks()
  const render = () => { env.hooks = hooks; const t = expand((yt.data as { render: (p: unknown) => unknown }).render(props)); hooks.flush(); return t }
  return render
}

describe('::your-turn card', () => {
  test('step, where and command (host clipboard door) plus this session\'s needs-you items, revealed in the sidebar', async () => {
    serve({ status: status(ATT(2)), 'meta/taxonomy': TAXONOMY, [`inbox/session/${S}`]: SESSION_INBOX })
    const copied: string[] = []
    const render = renderYourTurn({ attrs: { do: 'Rotate key', where: 'terminal', cmd: 'vault rotate' }, sessionId: S }, { os: { writeClipboard: async (t: string) => { copied.push(t); return true } } })
    const tree = render()
    expect(normText(get(tree, hasCls('fc2-yt-head')))).toBe('Your turn kept in step with the Inbox')
    expect(normText(get(tree, hasCls('fc2-yt-step')))).toBe('Rotate key terminal')
    const copy = fire(find(tree, byAttr('data-action', 'copy')))
    await Promise.all(copy.results)
    await tick()
    expect([copied, env.notifications.at(-1)]).toEqual([['vault rotate'], { kind: 'info', message: 'Copied command' }])
    const list = get(tree, hasCls('fc2-yt-items'))
    expect(revealRows(list)).toEqual([['button', 'land:1', undefined], ['button', 'design:a', undefined]])
    // Each a warn diamond and the title (no kind badge); a being-handled item is not listed.
    expect(findAll(list, byAttr('data-action', 'reveal-item')).map(h => normText(h.node))).toEqual(['Item land:1', 'Item design:a'])
    expect([findAll(list, byAttr('data-glyph', 'dia')).length, findAll(list, hasCls('fc2-badge')).length, findAll(list, n => n.type === 'a')]).toEqual([2, 0, []])
    serve({ status: status(ATT(0)), [`inbox/session/${S}`]: { ...SESSION_INBOX, items: [] } })
    expect(normText(renderYourTurn({ attrs: { do: 'x' }, sessionId: S })())).toContain('Nothing else needs you in this chat.')
    // No v2_inbox: the step card still works, without the list.
    serve({ status: status(ATT(0), []) })
    const old = renderYourTurn({ attrs: { do: 'x' }, sessionId: S })()
    expect([find(old, hasCls('fc2-yt-items')), find(old, byAttr('data-action', 'mark-done')) !== null]).toEqual([null, true])
  })

  test('a needs-you row reveals in the sidebar (This chat for the focused chat\'s card, else All chats); Mark Done stays', async () => {
    serve({ status: status(ATT(2)), 'meta/taxonomy': TAXONOMY, [`inbox/session/${S}`]: SESSION_INBOX })
    for (const [focused, scope] of [[S, 'session'], ['sess_other', 'global'], [null, 'global']] as const) {
      const storage = makeStorage()
      const tree = renderYourTurn({ attrs: { do: 'Rotate key' }, sessionId: S }, {}, { focused, storage })()
      withReveal(reveals => {
        fire(revealRow(tree, 'design:a'))
        expect([focused, reveals, env.navigations, storage.data['rail.focus']]).toEqual([focused, ['factonio:pane'], [], { itemId: 'design:a', scope, at: expect.any(Number) }])
      })
    }
    // No directive session: the focused chat's list, revealed in This chat.
    const storage = makeStorage()
    const render = renderYourTurn({ attrs: { do: 'Rotate key' } }, {}, { focused: S, storage })
    withReveal(() => { fire(revealRow(render(), 'land:1')) })
    expect((storage.data['rail.focus'] as Rec)['scope']).toBe('session')
    // An older host opens the item on the page; Mark Done still prefills the reply.
    withReveal(() => { fire(revealRow(render(), 'land:1')) }, false)
    expect(env.navigations).toEqual(['/factonio?tab=work&item=land%3A1'])
    const drafts: string[] = []
    const restore = patchHost({ composer: { setDraft: async (_s: unknown, t: string) => { drafts.push(t); return true } } })
    try {
      await Promise.all(fire(find(render(), byAttr('data-action', 'mark-done'))).results)
      await tick()
    } finally { restore() }
    expect([drafts, get(render(), byAttr('data-action', 'mark-done')).props['data-state']]).toEqual([['Done: Rotate key.'], 'composer'])
  })

  test('a failed, loading or older-backend /status is surfaced, never collapsed into an empty card', () => {
    const states = (tree: unknown) => findAll(tree, n => typeof n.props['data-state'] === 'string' && hasCls('fc2-state')(n)).map(h => h.node.props['data-state'])
    env.queryData = { v2: (o: Opts) => ((o.queryKey as QueryKey).slice(2).join('/') === 'status'
      ? { data: undefined, isLoading: false, isError: true, error: { status: 503, body: { detail: { code: 'unavailable', message: 'Factonio is restarting.' } } } }
      : LOADING) }
    const down = renderYourTurn({ attrs: { do: 'x' }, sessionId: S })()
    expect([states(down), normText(get(down, byAttr('role', 'alert')))]).toEqual([['error'], 'Factonio is restarting.'])
    expect(find(down, byAttr('data-action', 'mark-done'))).not.toBeNull()
    serve({})
    expect(states(renderYourTurn({ attrs: { do: 'x' }, sessionId: S })())).toEqual(['loading'])
    for (const caps of [[], ['v2_workstreams']]) {
      serve({ status: status(ATT(0), caps) })
      const old = renderYourTurn({ attrs: { do: 'x' }, sessionId: S })()
      expect([states(old), get(old, byAttr('data-state', 'unsupported')).props['data-missing']]).toEqual([['unsupported'], 'v2_inbox'])
      expect(normText(old)).toContain('This session\'s Inbox list needs a newer Factonio backend.')
    }
  })
})

// --- ambient -> sidebar (end to end) ------------------------------------------------------------------

describe('ambient rows act in the sidebar', () => {
  const AMBIENT_GLOBAL = { ...GLOBAL_INBOX, items: COCKPIT_INBOX.items.map(i => ({ ...i, in_session: true })) }
  const answers = () => cockpit({ 'inbox/global': AMBIENT_GLOBAL, 'workstreams/global/in_progress': RUNNING })
  /** Click `id` on one ambient producer mounted beside the rail on the same `ctx.storage`. */
  const producers: [string, (storage: Storage, id: string) => void][] = [
    ['beacon', (storage, id) => { fire(revealRow(openBeacon(answers(), { focused: S, storage }).tree, id)) }],
    ['your-turn', (storage, id) => { fire(revealRow(renderYourTurn({ attrs: { do: 'x' }, sessionId: S }, {}, { focused: S, storage })(), id)) }],
  ]

  test('a Beacon or ::your-turn row reveals the sidebar, writes rail.focus, never navigates; the rail unfolds, scrolls and focuses the item once', async () => {
    for (const [name, click] of producers) {
      // The rail sits on All chats; the reveal switches it to This chat, where the item is served.
      const storage = makeStorage({ 'rail.scope': 'global' })
      const rail = mountRail({ width: 320, storage, answers: answers() })
      expect([name, find(rail.render(), byAttr('data-id', 'land:5'))]).toEqual([name, null])
      const seen: unknown[] = []
      const set = storage.set
      storage.set = (k, v) => { if (k === 'rail.focus') seen.push(v); set(k, v) }
      withReveal(reveals => {
        click(storage, 'land:5')
        expect([name, reveals, env.navigations]).toEqual([name, ['factonio:pane'], []])
      })
      rail.render()
      rail.render()
      await settle()
      const tree = rail.render()
      // The folded fifth item: shown, scrolled into view, its hold focused; the request written once, then consumed.
      expect([name, ids(tree).includes('land:5'), rail.focusLog.at(-1), env.scrolls.at(-1)]).toEqual([name, true, 'Land #45: Item land:5', 'Land #45: Item land:5'])
      expect([name, seen, storage.data['rail.scope'], segBtn(tree, 'session').node.props['aria-pressed'], env.navigations])
        .toEqual([name, [{ itemId: 'land:5', scope: 'session', at: expect.any(Number) }, null], 'session', 'true', []])
      rail.unmount()
    }
  })

  test('a row whose sidebar form is open moves focus from the composer to its field, keeping the typed text and the form', async () => {
    for (const [name, click] of producers) {
      const storage = makeStorage()
      const rail = mountRail({ width: 320, storage, answers: answers() })
      rail.render()
      fire(find(stackItem(rail.render(), 'land:1'), byAttr('data-action', 'type-sha')))
      act(get(stackItem(rail.render(), 'land:1'), byAttr('data-action', 'sha')), 'onChange', { target: { value: 'abc' } })
      rail.render()
      rail.focusLog.push('composer')
      withReveal(() => { click(storage, 'land:1') })
      rail.render()
      rail.render()
      await settle()
      const row = stackItem(rail.render(), 'land:1')
      expect([name, rail.focusLog.at(-1), get(row, byAttr('data-action', 'sha')).props['value'], storage.data['rail.focus'], env.navigations])
        .toEqual([name, expect.stringMatching(/^fc2-act-.*-sha$/), 'abc', null, []])
      rail.unmount()
    }
  })
})
