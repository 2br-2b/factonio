// The session watch rail (`/v2/workstreams` + `/v2/inbox` scoped to the focused session): unit disclosure rows that
// open their Signal Spine in place (two columns from 560px), live framing and the no-session state; the sidebar
// cockpit. The Beacon and `::your-turn` live in v2-ambient.test.tsx. No JSX: views load after ./harness mocks the
// jsx-runtime.
import { afterEach, describe, expect, spyOn, test } from 'bun:test'
import type { PluginContext, QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult } from './harness'
import type { Storage } from './harness'
import { Hooks, byAttr, env, expand, find, findAll, fire, get, hasCls, keydown, makeClient, makeStorage, mountArea, must, normText, patchHost, setLocation, tick } from './harness'

const { liveSeconds } = await import('../views/rail/railData')
const { readRailFocus, revealItem } = await import('../api/host')
const { focusInside } = await import('../views/rail/NeedsStack')
const { InboxItem } = await import('../views/inbox/InboxItem')
const { STYLES } = await import('../styles/styles')
const { WATERMARK_MASK } = await import('../styles/watermark.generated')

type Rec = Record<string, unknown>
type Opts = UseQueryOptions<unknown>

const S = 'sess_rail'
const CAPS = ['v2_events', 'v2_inbox', 'v2_workstreams', 'v2_refresh', 'v2_trail']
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
  change: null, featured_stage: state === 'running' ? 'ai_verification' : 'merge_gate', status_line: BADGE[state] ?? state, active_seconds: 0, live_anchors_ms: [], need: null, ...o,
})
const LIVE_ANCHOR = Date.now() - 30_000
/** The served status tones (`projections/workstreams.py` `STATUS_TONES`). */
const STATUS_TONES: Rec = { needs_you: 'warn', attention: 'bad', in_progress: 'info', waiting: 'muted', done: 'ok' }
const ws = (workstream: string, status: string, units: Rec[], o: Rec = {}) => ({
  workstream, title: `WS ${workstream}`, repo: 'acme', mode: 'feature', status, status_label: status === 'needs_you' ? 'Needs you' : status, tone: STATUS_TONES[status],
  framing: { define: 'done', design: 'done' }, planned_units: units.length, done_units: 0, running_count: 0, needs_you_count: 0,
  latest_activity_ms: 1, created_ms: 1, version: 'v', units, ...o,
})
const MERGED = [unit('m1', 'merged'), unit('m2', 'merged'), unit('m3', 'merged')]
const WORKSTREAMS = {
  scope: 'session', next_cursor: null, has_more: false, total_count: 3, counts: { needs_you: 1, attention: 0, in_progress: 1, waiting: 0, done: 1 },
  workstreams: [
    ws('alpha', 'needs_you', [
      unit('pr:1', 'gate_wait', 'Land me', { change: { forge: 'github', change_id: 41, url: null, head_sha: null }, status_line: 'Ready to land #41', need: { item_id: 'land:1', kind: 'land_change' } }),
      unit('pr:2', 'running', 'Busy one', { status_line: 'AI Verification · Code 0/1 · Behavior 1/1', active_seconds: 3600, live_anchors_ms: [LIVE_ANCHOR] }),
    ]),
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
const stage = (code: string, label: string, status: string, started_ms: number | null = null, ended_ms: number | null = null) => ({ stage: code, label, status, started_ms, ended_ms })
const card = (id: string, phase: string, status: string, verdict: string | null, model: string, o: Rec = {}) => ({
  id, phase, title: `Card ${id}`, status, verdict, vendor: 'acme', model_short: model, active_seconds: 30, anchor_epoch_ms: null, panel_id: null, ...o,
})
const check = (group: string, name: string, state: string, o: Rec = {}) => ({ group, name, state, url: null, repro_command: null, duration_seconds: null, ...o })
const DETAIL_UNIT = { panel: null, countersign: null, actions: [], fast_path: false, retry: null, wall_seconds: 10, anchor_epoch_ms: null, live_anchors_ms: [] }
const DETAIL = (anchorMs: number, o: Rec = {}) => ({
  ...ws('alpha', 'needs_you', []), arenas: [], actions: [], framing_cards: [], audit_count: 0,
  units: [
    { ...unit('pr:1', 'gate_wait', 'Land me'), ...DETAIL_UNIT, badge: 'Ready', tone: 'warn', active_seconds: 10,
      change: { forge: 'github', change_id: 41, url: 'https://github.com/acme/x/pull/41', head_sha: 'abcdef1234567890' },
      checks: [check('harness', 'h1', 'pass'), check('harness', 'h2', 'pass'), check('ci', 'lint', 'pass'), check('ci', 'e2e', 'running'), check('ci', 'unit', 'fail', { url: 'https://ci.example/run/7', duration_seconds: 75 })],
      merge_gate: { state: 'running', method: 'squash', head_sha: 'abcdef1234567890', snapshot_ms: null, stale: false, cells: [
        { key: 'ci', label: 'CI', state: 'info', value: 'Running' }, { key: 'reviews', label: 'Reviews', state: 'ok', value: 'Approved' }, { key: 'branch', label: 'Branch', state: 'ok', value: 'Up to date' }] },
      rounds: [
        { index: 1, started_ms: 0, ended_ms: 1, duration_seconds: 414, verdicts: { 'verify-code': 'reject' }, cards: [card('b1', 'build', 'done', null, 'sonnet'), card('v1', 'verify-code', 'done', 'reject', 'opus')] },
        { index: 2, started_ms: 1, ended_ms: 2, duration_seconds: 300, verdicts: { 'verify-code': 'pass', 'verify-behavior': 'pass' }, cards: [card('b2', 'build', 'done', null, 'sonnet'), card('v2', 'verify-code', 'done', 'pass', 'opus'), card('v3', 'verify-behavior', 'done', 'pass', 'gpt')] },
      ],
      stage_flow: [stage('build', 'Build', 'pass', 0, 90_000), stage('mechanical_verification', 'Mechanical Verification', 'pass', 90_000, 158_000), stage('ai_verification', 'AI Verification', 'pass', 158_000, 200_000), stage('merge_gate', 'Merge Gate', 'running', 200_000)] },
    { ...unit('pr:2', 'running', 'Busy one'), ...DETAIL_UNIT, badge: 'Running', change: null, checks: [check('harness', 'h1', 'pass')], merge_gate: null,
      active_seconds: 3600, anchor_epoch_ms: anchorMs, live_anchors_ms: [anchorMs],
      rounds: [{ index: 1, started_ms: 0, ended_ms: null, duration_seconds: null, verdicts: { 'verify-behavior': 'pass' }, cards: [
        card('b9', 'build', 'done', null, 'sonnet'), card('c9', 'verify-code', 'running', null, 'gpt-6', { anchor_epoch_ms: anchorMs }), card('d9', 'verify-behavior', 'done', 'pass', 'opus')] }],
      stage_flow: [stage('build', 'Build', 'pass', 0, 60_000), stage('mechanical_verification', 'Mechanical Verification', 'pass', 60_000, 70_000), stage('ai_verification', 'AI Verification', 'running', 70_000), stage('merge_gate', 'Merge Gate', 'pending')] },
  ],
  ...o,
})

interface Answers { [key: string]: unknown }

/** Answer `['factonio','v2',...rest]` queries by `rest.join('/')`; anything unlisted stays loading. */
function serve(answers: Answers) {
  env.queryData = { v2: (o: Opts) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
  } }
}
const sessionAnswers = (o: Answers = {}): Answers => ({
  status: status(ATT(5)), 'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: WORKSTREAMS, [`inbox/session/${S}`]: SESSION_INBOX,
  'workstream/alpha': DETAIL(Date.now() - 30_000), ...o,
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

const sections = (tree: unknown) => findAll(tree, n => n.type === 'section' && typeof n.props['data-ws'] === 'string').map(h => h.node)
const wsIds = (tree: unknown) => sections(tree).map(n => n.props['data-ws'])
const section = (tree: unknown, id: string) => get(tree, n => n.type === 'section' && n.props['data-ws'] === id, `workstream ${id}`)
const rows = (n: unknown) => findAll(n, byAttr('data-action', 'toggle-unit')).map(h => h.node.props['data-unit'])
const link = (tree: unknown, text: string) => get(tree, n => n.type === 'a' && normText(n).startsWith(text), `link ${text}`)
const hit = (tree: unknown, pred: (n: HostNode) => boolean) => must(find(tree, pred), 'target')
const segBtn = (tree: unknown, v: string) => hit(tree, n => n.props['className'] === 'fc2-seg-btn' && n.props['data-value'] === v)
const toggleUnit = (m: Mounted, key: string) => fire(find(section(m.render(), 'alpha'), n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === key))

describe('session watch rail', () => {
  test('top bar: Active · All, This chat · All chats with served counts and Dashboard ↗ in one sticky row, never the session id; Active · All persists', async () => {
    const storage = makeStorage()
    const m = mountRail({ storage })
    let tree = m.render()
    // One bar: no Factonio heading, no Workstreams section bar; the filter, the quiet scope, then the only way out (↗).
    const head = get(tree, hasCls('fc2-rail-head'))
    expect([normText(head), find(tree, n => ['h2', 'h3'].includes(String(n.type)) && normText(n) === 'Factonio'), find(tree, n => normText(n) === 'Workstreams')]).toEqual(['Active 2 All 3 This chat 2 All chats 5 Dashboard ↗', null, null])
    expect(findAll(head, byAttr('role', 'group')).map(h => h.node.props['aria-label'])).toEqual(['Workstreams shown', 'Scope'])
    expect(normText(head)).not.toContain(S)
    expect(link(tree, 'Dashboard').props['href']).toBe('/factonio')
    // This chat = the session's served need-you count, All = /status attention (no client arithmetic).
    expect(['session', 'global'].map(v => [normText(segBtn(tree, v).node), segBtn(tree, v).node.props['aria-label'], segBtn(tree, v).node.props['aria-pressed']]))
      .toEqual([['This chat 2', 'This chat, 2 need you', 'true'], ['All chats 5', 'All chats, 5 need you', 'false']])
    expect(findAll(get(tree, hasCls('fc2-rail-scope')), byAttr('data-glyph', 'dia')).length).toBe(2)
    expect(['active', 'all'].map(v => normText(segBtn(tree, v).node))).toEqual(['Active 2', 'All 3'])
    expect(wsIds(tree)).toEqual(['alpha', 'beta'])
    fire(segBtn(tree, 'all'))
    tree = m.render()
    expect([wsIds(tree), segBtn(tree, 'all').node.props['aria-pressed'], storage.data['rail.filter']]).toEqual([['alpha', 'beta', 'gamma'], 'true', 'all'])
    // The request paths: only the documented session parameters.
    for (const q of env.queries.filter(r => ['workstreams', 'inbox'].includes(String(r.key[2])))) await q.fn?.({} as never)
    await tick()
    expect(m.rests.map(r => r.path)).toEqual(expect.arrayContaining([`/v2/workstreams?scope=session&session_id=${S}`, `/v2/inbox?scope=session&session_id=${S}`]))
    // The filter survives a remount; while the list loads it shows no counts.
    expect(segBtn(mountRail({ storage }).render(), 'all').node.props['aria-pressed']).toBe('true')
    const loading = Object.fromEntries(Object.entries(sessionAnswers()).filter(([k]) => k !== `workstreams/session/${S}`))
    expect(['active', 'all'].map(v => normText(segBtn(mountRail({ answers: loading }).render(), v).node))).toEqual(['Active', 'All'])
  })

  test('pinned Needs you at 320px: each item is its title and served actions inline; nothing navigates', () => {
    const m = mountRail({ width: 320 })
    const tree = m.render()
    const needs = get(tree, hasCls('fc2-needs'))
    const items = findAll(needs, n => n.type === 'li' && n.props['data-variant'] === 'rail').map(h => h.node)
    // V1: collapsed, the head is the title alone; the repository shows nowhere in the item until it opens.
    expect(items.map(n => normText(get(n, byAttr('data-action', 'toggle-item'))))).toEqual(['Item land:1', 'Item design:a'])
    expect(items.map(n => normText(n).includes('acme'))).toEqual([false, false])
    // Expanded, the body carries the intervention card (sentence, context, kind · repository · age) and the way out; the repository once.
    fire(find(stackItem(m.render(), 'land:1'), byAttr('data-action', 'toggle-item')))
    const open = stackItem(m.render(), 'land:1')
    expect([normText(get(open, byAttr('data-action', 'toggle-item'))), normText(open).split('acme').length - 1]).toEqual(['Item land:1', 1])
    expect(normText(get(open, hasCls('fc2-item-body')))).toContain('ctx land:1')
    expect(normText(get(open, hasCls('fc2-item-body')))).toContain('Action in dashboard')
    expect(normText(get(open, hasCls('fc2-iv-meta')))).toMatch(/^land_change · acme · \d+d ago$/)
    expect(get(items[0], byAttr('data-action', 'hold')).props['aria-label']).toBe('Land #41: Item land:1')
    // V2: the typed SHA hides behind "Type SHA instead": one button high, no text field yet.
    expect([normText(get(items[0], byAttr('data-action', 'type-sha'))), findAll(needs, n => n.type === 'input' || n.type === 'textarea').length]).toEqual(['Type SHA instead', 0])
    expect(find(needs, n => n.type === 'a')).toBeNull()
    expect(env.navigations).toEqual([])
    // Session 2 of 5: the served outside count (3) switches scope in place; it is a button, never a link.
    const other = get(needs, byAttr('data-action', 'other-chats'))
    expect([other.type, normText(other)]).toEqual(['button', '3 more in other chats'])
    serve(sessionAnswers({ [`inbox/session/${S}`]: { ...SESSION_INBOX, summary: { ...SESSION_INBOX.summary, outside_need_you_count: 0 } } }))
    expect(find(m.render(), byAttr('data-action', 'other-chats'))).toBeNull()
  })

  test('an empty Needs you renders nothing; in This chat with served outside_need_you_count only a quiet N need you in other chats switch', () => {
    const storage = makeStorage()
    const box = (outside: number) => ({ ...SESSION_INBOX, summary: { ...SESSION_INBOX.summary, need_you_count: 0, outside_need_you_count: outside }, items: [item('fyi:1', 'land_change', false)] })
    const m = mountRail({ width: 320, storage, answers: sessionAnswers({ [`inbox/session/${S}`]: box(3) }) })
    const note = get(m.render(), byAttr('data-note', 'needs'))
    expect([note.type, note.props['className'], normText(note), findAll(note, n => n.type === 'button').length, find(m.render(), hasCls('fc2-needs'))]).toEqual(['p', 'fc2-rail-calm', '3 need you in other chats', 1, null])
    fire(find(note, byAttr('data-action', 'other-chats')))
    expect([segBtn(m.render(), 'global').node.props['aria-pressed'], storage.data['rail.scope'], env.navigations]).toEqual(['true', 'global', []])
    const none = mountRail({ answers: sessionAnswers({ [`inbox/session/${S}`]: box(0) }) }).render()
    expect([find(none, byAttr('data-note', 'needs')), wsIds(get(none, hasCls('fc2-rail-list')))]).toEqual([null, ['alpha', 'beta']])
  })

  test('unit disclosure rows from the summary alone: chevron, title and right slot, then line 2 on every row (spine, served badge, #N); the stock spinner while running', () => {
    const now = spyOn(performance, 'now').mockReturnValue(3_700)
    const m = mountRail()
    const tree = m.render()
    const alpha = section(tree, 'alpha')
    const row = (key: string) => get(alpha, n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === key)
    const line2 = (scope: unknown, key: string) => get(get(scope, n => n.type === 'li' && n.props['data-unit'] === key), hasCls('fc2-urow-sub'))
    expect(get(line2(alpha, 'pr:1'), byAttr('role', 'img')).props['aria-label']).toBe('Build passed, Mechanical Verification passed, AI Verification waiting, Merge Gate waiting')
    // A served need: the `Needs you` cue in the slot; line 2 (outside the toggle) is the served badge word, then #N.
    expect([normText(row('pr:1')), row('pr:1').props['aria-expanded'], find(row('pr:1'), hasCls('fc2-chev')) !== null, find(row('pr:1'), hasCls('fc2-spine'))]).toEqual(['Land me Needs you', 'false', true, null])
    // The cue is a flat diamond and word (the amber head is the chip), never the bordered badge.
    const cue = get(row('pr:1'), hasCls('fc2-urow-need'))
    expect([cue.props['data-tone'], get(cue, n => n.type === 'svg').props['data-glyph'], normText(cue), find(row('pr:1'), hasCls('fc2-badge'))]).toEqual(['warn', 'dia', 'Needs you', null])
    expect([normText(line2(alpha, 'pr:1')), get(line2(alpha, 'pr:1'), hasCls('fc2-urow-badge')).props['title']]).toEqual(['Waiting on CI #41', 'Ready to land #41'])
    // Running: spinner + live active time from the summary's served active_seconds + live anchors.
    expect([normText(row('pr:2')), normText(line2(alpha, 'pr:2'))]).toEqual(['Busy one 1h 0m', 'Running'])
    // Nothing reads the workstream detail while every unit is closed.
    expect(env.queries.filter(q => String(q.key[2]) === 'workstream' && q.enabled)).toEqual([])
    // Queued and merged rows keep line 2 too: the spine and the served badge.
    const beta = section(tree, 'beta')
    expect(['pr:9', 'm1'].map(k => [normText(get(beta, n => n.props['data-unit'] === k && n.props['data-action'] === 'toggle-unit')), normText(line2(beta, k)), find(line2(beta, k), hasCls('fc2-spine')) !== null]))
      .toEqual([['Unit pr:9', 'Queued', true], ['Unit m1', 'Merged', true]])
    // A folded unit's line 2 ends in its one dashboard icon (no text, no foot, no extra row).
    expect([find(alpha, hasCls('fc2-u-open')), find(alpha, hasCls('fc2-u-foot')), findAll(alpha, byAttr('data-action', 'open-dashboard')).map(h => [h.node.props['href'], h.node.props['aria-label'], normText(h.node)])])
      .toEqual([null, null, [['/factonio?tab=work&ws=alpha&unit=pr%3A1', 'Open Land me in dashboard', ''], ['/factonio?tab=work&ws=alpha&unit=pr%3A2', 'Open Busy one in dashboard', '']]])
    // The right slot spinner is an image named "Running"; the spine's running step spins too, decorative (no still mark).
    expect(findAll(alpha, byAttr('data-glyph', 'spinner')).map(h => [h.node.props['role'], h.node.props['aria-label'], h.node.props['aria-hidden']])).toEqual([['img', 'Running', undefined], [undefined, undefined, 'true']])
    expect([get(line2(alpha, 'pr:2'), hasCls('fc2-spine')).props['aria-label'], findAll(line2(alpha, 'pr:2'), byAttr('data-glyph', 'spinner')).length, findAll(alpha, byAttr('data-glyph', 'run'))]).toEqual([expect.stringContaining('running'), 1, []])
    const spin = findAll(row('pr:2'), byAttr('aria-label', 'Running'))[0]!.node
    expect([spin.props['className'], spin.props['viewBox'], spin.props['role'], spin.props['style']]).toEqual(['fc2-g fc2-spin', '0 0 10 10', 'img', { animationDelay: '-100ms' }])
    expect(findAll(spin, n => n.type === 'circle' || n.type === 'path').map(h => h.node.props)).toEqual([
      { cx: 5, cy: 5, fill: 'none', r: 4, stroke: 'currentColor', strokeOpacity: 0.25, strokeWidth: 1.6, children: null },
      { d: 'M5 1a4 4 0 0 1 4 4', fill: 'none', stroke: 'currentColor', strokeLinecap: 'round', strokeWidth: 1.6, children: null },
    ])
    // Phase-locked at mount: a later render keeps the same negative delay, so the rotation never restarts.
    now.mockReturnValue(5_000)
    expect(findAll(section(m.render(), 'alpha'), byAttr('data-glyph', 'spinner')).map(h => h.node.props['style'])).toEqual([{ animationDelay: '-100ms' }, { animationDelay: '-100ms' }])
    now.mockRestore()
    expect(normText(get(alpha, hasCls('fc2-frame')))).toBe('Define · done Design · done 2 units')
    expect(liveSeconds({ active_seconds: 10, live_anchors_ms: [1_000, 3_000] }, 5_000)).toBe(16)
    // The unit's dashboard icon is marked current while the Inspector shows that unit.
    const unitLink = () => get(get(section(m.render(), 'alpha'), n => n.type === 'li' && n.props['data-unit'] === 'pr:1'), byAttr('data-action', 'open-dashboard'))
    toggleUnit(m, 'pr:1')
    expect([unitLink().props['href'], unitLink().props['aria-label'], unitLink().props['aria-current']])
      .toEqual(['/factonio?tab=work&ws=alpha&unit=pr%3A1', 'Open Land me in dashboard', undefined])
    setLocation('#/factonio?tab=work&ws=alpha&unit=pr%3A1')
    expect(unitLink().props['aria-current']).toBe('page')
    // A routed gate (`item`) is the detail then, even with the same `ws`+`unit` in the URL.
    setLocation('#/factonio?tab=work&item=land_change-1&ws=alpha&unit=pr%3A1')
    expect(unitLink().props['aria-current']).toBeUndefined()
  })

  test('styles: the spinner turns 1.2s and stops for reduced motion or paused renderers; idle states carry the watermark', () => {
    const rule = (sel: string) => must(STYLES.split('\n').find(l => l.startsWith(`${sel} {`)), sel)
    expect(rule('.fc2-spin')).toContain('transform-origin: 50% 50%; animation: fc2-spin 1.2s linear infinite;')
    expect(rule(':root[data-renderer-animations-paused] .fc2-spin')).toContain('animation: none !important;')
    expect(STYLES).toMatch(/@media \(prefers-reduced-motion: reduce\) \{[^@]*\n {2}\.fc2-spin \{ animation: none; \}/)
    expect(STYLES).not.toMatch(/fc2-rs\b/)
    // One layout at every width: no rail-level side pane and no two-column unit.
    expect(STYLES).not.toMatch(/fc2-rd\b|fc2-rd-|fc2-rail-body|data-layout|fc2-u-main|fc2-u-side/)
    expect(STYLES).toContain('--fc2-fg-2: color-mix(in srgb, var(--ui-text-primary) 70%, transparent);')
    expect(STYLES).toContain('--fc2-ok: var(--ui-success, var(--ui-green, var(--ui-text-secondary)));')
    // The mask is the generated inline PNG: no request, and it is painted in a theme colour, never a literal.
    expect(WATERMARK_MASK).toMatch(/^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/)
    expect([...STYLES.matchAll(/url\(([^)]*)\)/g)].map(m => m[1])).toEqual([`"${WATERMARK_MASK}"`])
    expect(STYLES).not.toMatch(/#[0-9a-f]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(/i)
    const idle = ':is(.fc2-calm[data-empty="inbox"], .fc2-calm[data-empty="workstreams"], .fc2-rail-empty, .fc2-rail-list > .fc2-rail-calm:last-child):not(.fc2-rail-empty *)'
    const after = STYLES.slice(STYLES.indexOf(`\n${idle}::after {`))
    expect(after.slice(0, after.indexOf('}'))).toContain('background: color-mix(in srgb, var(--foreground, var(--ui-text-primary)) 10%, transparent);')
    expect(after).toContain('mask-image: var(--fc2-wm);')
    expect(STYLES).toContain(`@media (forced-colors: active) {\n  ${idle}::after { display: none; }\n}`)
  })

  test('styles: line 2 wraps (never cut); Maintenance is one step quieter; the need line is one 24px line; one filled action', () => {
    const rule = (sel: string) => must(STYLES.split('\n').find(l => l.startsWith(`${sel} {`)), sel)
    expect(rule('.fc2-urow-sub')).not.toMatch(/ellipsis|nowrap|overflow: hidden/)
    expect([rule('.fc2-urow-sub'), rule('.fc2-urow-meta')]).toEqual([expect.stringContaining('grid-template-columns: minmax(0, 1fr) auto;'), expect.stringContaining('flex-wrap: wrap;')])
    expect(rule('.fc2-urow-badge')).toContain('overflow-wrap: anywhere;')
    expect(rule('.fc2-handled[data-lane="maintenance"] .fc2-disc-btn')).toContain('color: var(--fc2-fg-2); font-weight: 500;')
    expect(rule('.fc2-u-pointer')).toContain('min-height: 24px;')
    expect(rule('.fc2-pop-row .fc2-nav-title')).toContain('-webkit-line-clamp: 2;')
    const primary = STYLES.split('\n').filter(l => l.startsWith(':is(.fc2-item-act, .fc2-acts)[data-emphasis="primary"]'))
    expect([primary.length, primary[0]]).toEqual([3, expect.stringContaining('background: var(--fc2-fg-0); border-color: var(--fc2-fg-0);')])
  })

  test('styles: the worker message prose rule wins over the report rule wherever both match', () => {
    // Each declaration on a `.fc2-report fc2-report--prose` element: the highest specificity (class count), then the later rule.
    const rules = [...STYLES.matchAll(/^((?:\.fc2-report(?:--prose)?)+) \{([^}]*)\}/gm)].map((r, order) => ({ classes: (r[1] ?? '').split('.').length - 1, order, body: r[2] ?? '' }))
    const won = new Map<string, { classes: number; order: number; value: string }>()
    for (const r of rules) for (const d of r.body.split(';')) {
      const [prop = '', ...v] = d.split(':')
      const cur = won.get(prop.trim())
      if (prop.trim() && (!cur || r.classes > cur.classes || (r.classes === cur.classes && r.order > cur.order))) won.set(prop.trim(), { classes: r.classes, order: r.order, value: v.join(':').trim() })
    }
    expect(['max-height', 'font-family', 'font-size', 'line-height'].map(p => won.get(p)?.value)).toEqual(['70vh', 'inherit', 'var(--fc2-t13)', '20px'])
  })

  test('styles: the Decisions foot spans the card under a hairline, its chevron flush with the unit rows (±2px, rows at most 24px in); no merged fold', () => {
    const rule = (sel: string) => must(STYLES.split('\n').find(l => l.startsWith(`${sel} {`)), sel)
    const left = (sel: string, side: 'padding' | 'padding-left') => {
      // CSS shorthand: the left value is the 4th of four, the only one of one, else the 2nd.
      const v = must(rule(sel).match(new RegExp(`(?:^|[ ;{])${side}: ([^;]+);`))?.[1], sel).split(' ')
      return Number.parseInt(must(side === 'padding-left' ? v[0] : v[v.length === 4 ? 3 : v.length === 1 ? 0 : 1], sel), 10)
    }
    // The Signal Spine's `.fc2-urow` grid rule (the later of two) puts a unit row's chevron 6px inside its card's 1px outline.
    expect(STYLES).toContain('.fc2-urow { display: grid; grid-template-columns: 14px minmax(0, 1fr) auto; align-items: start; gap: 0 5px; padding: 2px 6px; min-height: 24px; font-weight: 600; }')
    expect(rule('.fc2-u')).toContain('border: 1px solid var(--fc2-edge);')
    const unitChevron = left('.fc2-rws-body', 'padding') + 1 + 6
    const decChevron = left('.fc2-rws-dec', 'padding') + left('.fc2-disc-btn', 'padding')
    expect(Math.abs(decChevron - unitChevron)).toBeLessThanOrEqual(2)
    expect(left('.fc2-rws-dec', 'padding') + left('.fc2-rws-dec .fc2-disc-body', 'padding')).toBeLessThanOrEqual(24)
    // Full width: the foot's negative side margins cancel the body's padding exactly, under the one hairline.
    expect([rule('.fc2-rws-body'), rule('.fc2-rws-dec')]).toEqual(['.fc2-rws-body { padding: 3px 3px 6px; }', expect.stringContaining('margin: 6px -3px -6px; padding: 1px 3px 2px 6px; border-top: 1px solid var(--fc2-hair);')])
    expect(rule('.fc2-rws-dec .fc2-disc-btn')).toBe('.fc2-rws-dec .fc2-disc-btn { width: 100%; min-height: 26px; }')
    expect(STYLES).not.toContain('fc2-rws-fold')
  })

  test('merged units render inline in served order at any count; the header shows the served status and x/y, open or collapsed', () => {
    const m = mountRail()
    let tree = m.render()
    fire(segBtn(tree, 'all'))
    tree = m.render()
    expect([find(tree, byAttr('data-action', 'fold-merged')), rows(section(tree, 'beta'))]).toEqual([null, ['m1', 'm2', 'm3', 'pr:9']])
    const meta = (t: unknown, w: string) => get(section(t, w), hasCls('fc2-rws-meta'))
    const count = (t: unknown, w: string) => find(meta(t, w), hasCls('fc2-rws-count'))
    // beta is open, gamma (done) is collapsed: both headers carry the toned status and the count.
    expect(['beta', 'gamma'].map(w => [get(section(tree, w), byAttr('data-action', 'toggle-ws')).props['aria-expanded'], normText(meta(tree, w)),
      get(meta(tree, w), hasCls('fc2-badge')).props['data-tone'], count(tree, w)?.node.props['aria-label']]))
      .toEqual([['true', 'in_progress Units 0/4', 'info', '0 of 4 units done'], ['false', 'done Units 0/2', 'ok', '0 of 2 units done']])
    // The collapsed-only summary line is gone.
    expect(find(section(tree, 'gamma'), hasCls('fc2-rws-sum'))).toBeNull()
    fire(find(section(tree, 'gamma'), byAttr('data-action', 'toggle-ws')))
    tree = m.render()
    expect([normText(meta(tree, 'gamma')), rows(section(tree, 'gamma'))]).toEqual(['done Units 0/2', ['m4', 'm5']])
  })

  test('status-line spinner: one decorative stock spinner for a collapsed workstream with served running work and no tone glyph; open, its children carry it', () => {
    const now = spyOn(performance, 'now').mockReturnValue(3_700)
    const runningSteps = [{ phase: 'define', label: 'Define', status: 'running', card_count: 1, latest: null, wall_seconds: null, started_ms: null, ended_ms: null, need: null, arena_count: 0 },
      { phase: 'design', label: 'Design', status: 'pending', card_count: 0, latest: null, wall_seconds: null, started_ms: null, ended_ms: null, need: null, arena_count: 0 }]
    const list = { ...WORKSTREAMS, workstreams: [
      ws('alpha', 'in_progress', [unit('a1', 'queued')], { status_label: 'In progress' }),
      ws('beta', 'in_progress', [unit('b1', 'running'), unit('b2', 'running')], { status_label: 'In progress', running_count: 2 }),
      // Served running work drives it, never the label: a running unit under `waiting`; a running card alone; Define running.
      ws('gamma', 'waiting', [unit('g1', 'running')], { status_label: 'In progress', running_count: 1 }),
      ws('theta', 'in_progress', [unit('t1', 'gate_wait')], { running_count: 1 }),
      ws('iota', 'in_progress', [], { planned_units: null, framing_steps: runningSteps }),
      // A tone glyph wins over the spinner.
      ws('delta', 'attention', [unit('d1', 'running')], { status_label: 'In progress', running_count: 1 }),
      ws('eps', 'needs_you', [unit('e1', 'running')], { running_count: 1 }), ws('zeta', 'done', [unit('z1', 'merged')]),
    ] }
    const m = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: list }) })
    let tree = m.render()
    fire(segBtn(tree, 'all'))
    tree = m.render()
    const head = (w: string) => get(section(tree, w), hasCls('fc2-rws-head'))
    const metaRow = (w: string) => get(section(tree, w), hasCls('fc2-rws-meta'))
    const badge = (w: string) => get(metaRow(w), hasCls('fc2-badge'))
    const spinners = (n: unknown) => findAll(n, byAttr('data-glyph', 'spinner')).length
    const toggleWs = (w: string) => { fire(find(section(tree, w), byAttr('data-action', 'toggle-ws'))); tree = m.render() }
    const all = ['alpha', 'beta', 'gamma', 'theta', 'iota', 'delta', 'eps']
    // Open: no status-line spinner anywhere; beta's two running units each carry theirs in their header and
    // on their spine's running step.
    expect(all.map(w => [w, spinners(metaRow(w))])).toEqual(all.map(w => [w, 0]))
    expect([spinners(section(tree, 'beta')), normText(metaRow('beta'))]).toEqual([4, 'In progress Units 0/2'])
    for (const w of all) toggleWs(w)
    expect(all.map(w => get(section(tree, w), byAttr('data-action', 'toggle-ws')).props['aria-expanded'])).toEqual(all.map(() => 'false'))
    // Collapsed: one spinner replaces the unit spinners; the status and Units count stay.
    expect([spinners(section(tree, 'beta')), normText(metaRow('beta'))]).toEqual([1, 'In progress Units 0/2'])
    expect(all.map(w => [w, spinners(metaRow(w))])).toEqual([['alpha', 0], ['beta', 1], ['gamma', 1], ['theta', 1], ['iota', 1], ['delta', 0], ['eps', 0]])
    expect(['delta', 'eps', 'zeta'].map(w => find(badge(w), n => n.type === 'svg')?.node.props['data-glyph'] ?? null)).toEqual(['x', 'dia', 'dot'])
    const spin = get(badge('beta'), byAttr('data-glyph', 'spinner'))
    expect([badge('beta').props['data-tone'], spin.type, spin.props['className'], spin.props['role'], spin.props['aria-label'], spin.props['aria-hidden'], spin.props['style']])
      .toEqual(['info', 'svg', 'fc2-g fc2-spin', undefined, undefined, 'true', { animationDelay: '-100ms' }])
    expect(findAll(metaRow('beta'), byAttr('role', 'img'))).toEqual([])
    // The cap holds the title row (toggle, then menu) over the status row: glyph, text, then the count.
    expect(find(head('beta'), hasCls('fc2-rws-meta'))).toBeNull()
    expect(normText(badge('beta'))).toBe('In progress')
    expect(findAll(metaRow('beta'), n => n.props['className'] === 'fc2-badge fc2-badge--sm' || n.props['className'] === 'fc2-rws-count').map(h => h.node.props['className'])).toEqual(['fc2-badge fc2-badge--sm', 'fc2-rws-count'])
    expect(find(head('beta'), byAttr('data-action', 'ws-menu'))).not.toBeNull()
    // No title ellipsizes now that the status sits under it (real-browser geometry: tests/test_cli_and_tools.py): no hover title.
    expect(['alpha', 'gamma', 'zeta'].map(w => get(head(w), hasCls('fc2-rws-name')).props['title'])).toEqual([undefined, undefined, undefined])
    // Synchronized: a later render keeps the mount phase; the shared .fc2-spin rule owns pause and reduced motion.
    now.mockReturnValue(5_000)
    tree = m.render()
    expect(get(badge('beta'), byAttr('data-glyph', 'spinner')).props['style']).toEqual({ animationDelay: '-100ms' })
    now.mockRestore()
    // Reopened, the status line drops its spinner again and the running units carry theirs.
    toggleWs('beta')
    expect([spinners(metaRow('beta')), spinners(section(tree, 'beta'))]).toEqual([0, 4])
    const rule = (sel: string) => must(STYLES.split('\n').find(l => l.startsWith(`${sel} {`)), sel)
    // Layout (rule shape only; the geometry runs in Chromium): the shared badge keeps its 20px pill; in the status row it is
    // a flat 12px word that may wrap, its glyph hangs in the gutter under the chevron, and Units x/y sits at the row's end.
    expect([rule('.fc2-badge'), rule('.fc2-g'), rule('.fc2-rws-title'), rule('.fc2-rws-meta > .fc2-badge')].map(r => [r.includes('height: 20px;'), r.includes('gap: 4px;'), r.includes('min-width: 0;'), r.includes('flex: none;')]))
      .toEqual([[true, true, false, true], [false, false, false, true], [false, false, true, false], [false, false, true, false]])
    expect([rule('.fc2-rws-meta > .fc2-badge'), rule('.fc2-rws-count'), rule('.fc2-rws-meta > .fc2-badge > .fc2-g'), rule('.fc2-rws-meta')])
      .toEqual([expect.stringContaining('border: 0; background: none; color: color-mix(in srgb, var(--fc2-tone) 40%, var(--fc2-fg-0)); font-size: inherit;'), expect.stringContaining('margin-left: auto;'),
        '.fc2-rws-meta > .fc2-badge > .fc2-g { position: absolute; left: 7.5px; top: 2.5px; }', expect.stringContaining('position: relative;')])
    expect(rule('.fc2-rws-meta')).toContain('font-size: var(--fc2-t12);')
  })

  test('x/y reads done_units over planned_units (else the served unit count) and is omitted when y is 0', () => {
    const list = { ...WORKSTREAMS, workstreams: [
      ws('alpha', 'in_progress', [unit('a1', 'merged'), unit('a2', 'queued')], { planned_units: 5, done_units: 1 }),
      ws('beta', 'in_progress', [unit('b1', 'merged'), unit('b2', 'merged'), unit('b3', 'queued')], { planned_units: null, done_units: 2 }),
      ws('gamma', 'in_progress', [], { planned_units: null, done_units: 0 }),
    ] }
    const m = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: list }) })
    const tree = m.render()
    const meta = (w: string) => get(section(tree, w), hasCls('fc2-rws-meta'))
    expect(['alpha', 'beta', 'gamma'].map(w => [normText(meta(w)), find(meta(w), hasCls('fc2-rws-count'))?.node.props['aria-label'] ?? null]))
      .toEqual([['in_progress Units 1/5', '1 of 5 units done'], ['in_progress Units 2/3', '2 of 3 units done'], ['in_progress', null]])
    // The numbers read at full strength after their quiet word.
    expect(normText(get(get(meta('beta'), hasCls('fc2-rws-count')), n => n.type === 'b'))).toBe('2/3')
  })

  test('the overflow menu opens the workstream or archives it after an inline confirmation', async () => {
    const m = mountRail({ rest: () => ({ ok: true, archived: true }) })
    const menu = (t: unknown) => get(section(t, 'alpha'), byAttr('data-action', 'ws-menu'))
    let tree = m.render()
    fire(find(section(tree, 'alpha'), byAttr('data-action', 'ws-menu')))
    tree = m.render()
    expect([menu(tree).props['aria-expanded'], findAll(section(tree, 'alpha'), byAttr('role', 'menuitem')).map(h => normText(h.node))]).toEqual(['true', ['Open in page ↗', 'Archive']])
    fire(find(section(tree, 'alpha'), byAttr('data-action', 'ws-open')))
    expect(env.navigations).toEqual(['/factonio?tab=work&ws=alpha'])
    fire(find(section(m.render(), 'alpha'), byAttr('data-action', 'ws-menu')))
    fire(find(section(m.render(), 'alpha'), byAttr('data-action', 'ws-archive')))
    tree = m.render()
    expect(m.posts()).toEqual([])
    fire(find(section(tree, 'alpha'), byAttr('data-action', 'confirm-archive')))
    await tick()
    expect(m.posts()).toEqual([{ path: '/workstreams/alpha/archive', opts: { method: 'POST', body: { confirmed: true } } }])
    expect([m.client.invalidated, env.notifications.at(-1)]).toEqual([['factonio/v2'], { kind: 'success', message: 'Workstream archived' }])
    // Escape closes an open menu and hands focus back to its button.
    fire(find(section(m.render(), 'alpha'), byAttr('data-action', 'ws-menu')))
    keydown(get(section(m.render(), 'alpha'), hasCls('fc2-rws-menu-wrap')), 'Escape')
    expect([menu(m.render()).props['aria-expanded'], m.focusLog.at(-1)]).toEqual(['false', 'Actions for WS alpha'])
  })

  test('a refused archive shows the server message inline and posts nothing else; a 404/409 refetches /v2', async () => {
    const refuse = (status: number, detail: unknown) => {
      const m = mountRail({ rest: () => Promise.reject({ status, body: { detail } }) })
      fire(find(section(m.render(), 'alpha'), byAttr('data-action', 'ws-menu')))
      fire(find(section(m.render(), 'alpha'), byAttr('data-action', 'ws-archive')))
      fire(find(section(m.render(), 'alpha'), byAttr('data-action', 'confirm-archive')))
      return m
    }
    for (const [status, detail, msg, refetch] of [
      [409, { code: 'conflict', message: 'A card is running.' }, 'A card is running.', true],
      [409, { ok: false, refused: true, error: 'The workstream has running cards.' }, 'The workstream has running cards.', true],
      [404, 'Unknown workstream.', 'Unknown workstream.', true],
      [503, { code: 'unavailable', message: 'trail.db is unreadable.' }, 'trail.db is unreadable.', false],
    ] as const) {
      env.notifications.length = 0
      const m = refuse(status, detail)
      await tick()
      expect([status, normText(get(section(m.render(), 'alpha'), byAttr('role', 'alert')))]).toEqual([status, msg])
      expect([status, m.posts().length, m.client.invalidated, env.notifications]).toEqual([status, 1, refetch ? ['factonio/v2'] : [], refetch ? [{ kind: 'error', message: msg }] : []])
    }
  })

  test('an in-flight archive stays single-flight across Cancel and reopening the menu', async () => {
    let settle: (v: unknown) => void = () => undefined
    const m = mountRail({ rest: () => new Promise(r => { settle = r }) })
    const at = (action: string) => find(section(m.render(), 'alpha'), byAttr('data-action', action))
    fire(at('ws-menu'))
    fire(at('ws-archive'))
    fire(at('confirm-archive'))
    fire(at('cancel-archive'))
    fire(at('ws-menu'))
    const item = must(at('ws-archive'), 'archive item').node
    expect([normText(item), item.props['disabled']]).toEqual(['Archiving…', true])
    fire(at('ws-archive'))
    const again = at('confirm-archive')
    if (again !== null) fire(again)
    await tick()
    expect(m.posts().length).toBe(1)
    settle({ ok: true, archived: true })
    await tick()
    // The reopened menu stays open: a settling request closes only the confirmation that started it.
    const done = must(at('ws-archive'), 'archive item').node
    expect([normText(done), done.props['disabled'], m.posts().length]).toEqual(['Archive', false, 1])
  })

  test('an in-flight archive stays single-flight when a refresh unmounts its row and All remounts it', async () => {
    let settle: (v: unknown) => void = () => undefined
    const answers = sessionAnswers()
    const m = mountRail({ answers, rest: () => new Promise(r => { settle = r }) })
    const at = (action: string) => find(section(m.render(), 'alpha'), byAttr('data-action', action))
    fire(at('ws-menu'))
    fire(at('ws-archive'))
    fire(at('confirm-archive'))
    // A background refresh moves alpha to done: the Active filter drops its row, unmounting its menu.
    answers[`workstreams/session/${S}`] = { ...WORKSTREAMS, workstreams: WORKSTREAMS.workstreams.map(w => (w.workstream === 'alpha' ? { ...w, status: 'done' } : w)) }
    expect(wsIds(m.render())).toEqual(['beta'])
    fire(segBtn(m.render(), 'all'))
    fire(at('ws-menu'))
    const item = must(at('ws-archive'), 'archive item').node
    expect([normText(item), item.props['disabled']]).toEqual(['Archiving…', true])
    fire(at('ws-archive'))
    const again = at('confirm-archive')
    if (again !== null) fire(again)
    await tick()
    expect(m.posts().length).toBe(1)
    settle({ ok: true, archived: true })
    await tick()
    fire(at('ws-menu'))
    const done = must(at('ws-archive'), 'archive item').node
    expect([normText(done), done.props['disabled'], m.posts().length]).toEqual(['Archive', false, 1])
  })

  test('an older backend gets the per-surface notice instead of the rail', () => {
    const tree = mountRail({ answers: { status: status(ATT(0), ['v2_inbox']) } }).render()
    expect(get(tree, byAttr('data-state', 'unsupported')).props['data-missing']).toBe('v2_workstreams')
    expect(normText(tree)).toContain('The Factonio rail needs a newer Factonio backend.')
  })

  test('/status pending: the rail reads and taxonomy are requested on the first render and the rail renders; All shows no count', () => {
    const { status: _pending, ...answers } = sessionAnswers()
    const tree = mountRail({ answers }).render()
    const keys = env.queries.map(q => (q.key as QueryKey).slice(2).join('/'))
    expect(keys).toEqual(expect.arrayContaining(['status', `workstreams/session/${S}`, `inbox/session/${S}`, 'meta/taxonomy']))
    expect([wsIds(tree), find(tree, byAttr('data-state', 'unsupported'))]).toEqual([['alpha', 'beta'], null])
    expect([normText(segBtn(tree, 'global').node), normText(segBtn(tree, 'session').node)]).toEqual(['All chats', 'This chat 2'])
  })

  test('a rail read refused with 404 / 405 is the capability notice; a 5xx or network error never is', () => {
    const fail = (error: unknown): QueryResult => ({ data: undefined, isLoading: false, isError: true, error })
    const http = (status: number) => ({ status, body: { detail: { code: 'x', message: `HTTP ${status} from the backend.` } } })
    const mount = (k: string, error: unknown, base: Answers = sessionAnswers()) => {
      env.queryData = { v2: (o: Opts) => {
        const key = (o.queryKey as QueryKey).slice(2).join('/')
        if (key === k) return fail(error)
        return Object.hasOwn(base, key) ? ok(base[key]) : LOADING
      } }
      return mountArea('pane', { focused: S, storage: makeStorage() }).render()
    }
    const { status: _pending, ...noStatus } = sessionAnswers()
    for (const [read, cap] of [[`workstreams/session/${S}`, 'v2_workstreams'], [`inbox/session/${S}`, 'v2_inbox']] as const) {
      for (const code of [404, 405]) {
        for (const base of [sessionAnswers(), noStatus]) {
          const tree = mount(read, http(code), base)
          expect([read, code, get(tree, byAttr('data-state', 'unsupported')).props['data-missing']]).toEqual([read, code, cap])
          expect(normText(tree)).toContain('The Factonio rail needs a newer Factonio backend.')
        }
      }
      for (const error of [http(500), http(503), new Error('fetch failed')]) {
        const tree = mount(read, error)
        expect([read, find(tree, byAttr('data-state', 'unsupported')), get(tree, byAttr('role', 'alert')).props['className']]).toEqual([read, null, 'fc2-state'])
      }
    }
    // /status itself failing renders the rail from its own reads.
    const tree = mount('status', http(500))
    expect([wsIds(tree), find(tree, byAttr('data-state', 'unsupported'))]).toEqual([['alpha', 'beta'], null])
  })
})

// --- sidebar cockpit: scope, Needs you actions, Being handled, reveal --------------------------------------------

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
const GLOBAL_FOCUS = (items: Rec[]) => ({ scope: 'global', version: 'gf', summary: { need_you_count: 5, running_count: 1, audit_count: 0, preview: [], outside_need_you_count: null }, items })

describe('sidebar cockpit', () => {
  test('This chat | All switches in place, persists, and in All groups In this chat / Other chats by served in_session', async () => {
    const storage = makeStorage()
    const globalWs = { ...WORKSTREAMS, scope: 'global', workstreams: [{ ...WORKSTREAMS.workstreams[0], in_session: true }, ws('other', 'in_progress', [unit('o1', 'running')], { in_session: false })] }
    const globalBox = GLOBAL_FOCUS([item('land:1', 'land_change', true, { in_session: true, actions: [LAND] }), item('far:1', 'approve_design', true, { workstream: 'other', unit_key: null, in_session: false, title: 'Elsewhere' })])
    const answers = sessionAnswers({ [`workstreams/global/focus/${S}`]: globalWs, [`inbox/global/focus/${S}`]: globalBox })
    const m = mountRail({ storage, answers })
    fire(find(m.render(), byAttr('data-action', 'other-chats')))
    let tree = m.render()
    expect([segBtn(tree, 'global').node.props['aria-pressed'], storage.data['rail.scope'], env.navigations]).toEqual(['true', 'global', []])
    const needs = get(tree, hasCls('fc2-needs'))
    expect(findAll(needs, hasCls('fc2-rail-group')).map(h => normText(h.node))).toEqual(['In this chat', 'Other chats'])
    expect([ids(tree), find(needs, byAttr('data-action', 'other-chats'))]).toEqual([['land:1', 'far:1'], null])
    expect(findAll(tree, n => n.type === 'h4').map(h => normText(h.node))).toEqual(['In this chat', 'Other chats'])
    expect(wsIds(tree)).toEqual(['alpha', 'other'])
    for (const q of env.queries.filter(r => ['workstreams', 'inbox'].includes(String(r.key[2])))) await q.fn?.({} as never)
    await tick()
    expect(m.rests.map(r => r.path)).toEqual(expect.arrayContaining([`/v2/workstreams?scope=global&focus_session=${S}`, `/v2/inbox?scope=global&focus_session=${S}`]))
    // The choice survives a remount; This chat switches back in place.
    tree = mountRail({ storage, answers }).render()
    expect(segBtn(tree, 'global').node.props['aria-pressed']).toBe('true')
    fire(segBtn(tree, 'session'))
    expect([storage.data['rail.scope'], env.navigations]).toEqual(['session', []])
  })

  test('no focused chat: All pressed, This chat disabled with the hint, the plain global reads and a flat list', () => {
    const list = { ...WORKSTREAMS, scope: 'global', workstreams: [ws('other', 'needs_you', [], { in_session: null })] }
    for (const focused of [null, '   ']) {
      const tree = mountRail({ focused, answers: { status: status(ATT(1)), 'meta/taxonomy': TAXONOMY, 'workstreams/global//': list, 'inbox/global': GLOBAL_FOCUS([item('far:1', 'approve_design', true, { workstream: 'other', unit_key: null })]) } }).render()
      expect([segBtn(tree, 'session').node.props['disabled'], segBtn(tree, 'session').node.props['aria-pressed'], segBtn(tree, 'global').node.props['aria-pressed']]).toEqual([true, 'false', 'true'])
      expect([normText(segBtn(tree, 'session').node), normText(get(tree, hasCls('fc2-rail-hint')))]).toEqual(['This chat', 'No chat is focused, so every chat is shown.'])
      expect([ids(tree), find(tree, hasCls('fc2-rail-group')), wsIds(tree)]).toEqual([['far:1'], null, ['other']])
      expect(normText(tree)).not.toContain('No session focused')
    }
    const idle = mountRail({ focused: null, answers: { status: status(ATT(0)), 'workstreams/global//': { ...list, total_count: 0, workstreams: [] }, 'inbox/global': GLOBAL_FOCUS([]) } }).render()
    expect([normText(get(idle, hasCls('fc2-rail-list'))).startsWith('No workstreams yet'), find(idle, byAttr('data-note', 'needs'))]).toEqual([true, null])
    expect(find(idle, hasCls('fc2-rail-empty'))).not.toBeNull()
  })

  test('a backend that refuses focus_session (422) gets the flat global list; other failures are surfaced', () => {
    const refused = { data: undefined, isLoading: false, isError: true, error: { status: 422, body: { detail: { code: 'invalid_request', message: 'Unknown query parameter: focus_session' } } } }
    const flat = { ...WORKSTREAMS, scope: 'global' }
    for (const [code, expectText] of [[422, null], [503, 'kanban.db is unreadable.']] as const) {
      const answers = sessionAnswers({ 'workstreams/global//': flat, 'inbox/global': GLOBAL_FOCUS([]) })
      env.queryData = { v2: (o: Opts) => {
        const k = (o.queryKey as QueryKey).slice(2).join('/')
        if (k.includes('/focus/')) return code === 422 ? refused : { ...refused, error: { status: 503, body: { detail: { code: 'store_unavailable', message: 'kanban.db is unreadable.' } } } }
        return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
      } }
      const tree = mountArea('pane', { focused: S, storage: makeStorage({ 'rail.scope': 'global' }) }).render()
      if (expectText === null) expect([wsIds(tree), find(tree, hasCls('fc2-rail-group'))]).toEqual([['alpha', 'beta'], null])
      else expect(normText(get(tree, byAttr('role', 'alert')))).toBe(expectText)
    }
  })

  test('more than 3 fold behind N more (in place); V1 expands the served sentence, context and Action in dashboard ↗', () => {
    const m = mountRail({ width: 320, answers: cockpit() })
    let tree = m.render()
    expect(ids(tree)).toEqual(['land:1', 'design:a', 'reply:1'])
    const fold = get(tree, byAttr('data-action', 'fold-needs'))
    expect([normText(fold), fold.props['aria-expanded']]).toEqual(['2 more', 'false'])
    fire(find(tree, byAttr('data-action', 'fold-needs')))
    tree = m.render()
    expect([ids(tree), normText(get(tree, byAttr('data-action', 'fold-needs')))]).toEqual([['land:1', 'design:a', 'reply:1', 'pub:1', 'land:5'], 'Show fewer'])
    // Closed, an older backend's blocked card reads its title and served sentence; expanding it opens its intervention
    // card in place (its notice, sentence, draft and message start; the head keeps the title), then the one ↗.
    expect(normText(get(stackItem(tree, 'reply:1'), byAttr('data-action', 'toggle-item')))).toBe('Pick a key store s')
    fire(find(stackItem(tree, 'reply:1'), byAttr('data-action', 'toggle-item')))
    tree = m.render()
    const reply = stackItem(tree, 'reply:1')
    expect([get(reply, byAttr('data-action', 'toggle-item')).props['aria-expanded'], normText(get(reply, byAttr('data-action', 'toggle-item')))]).toEqual(['true', 'Pick a key store'])
    expect(normText(get(reply, hasCls('fc2-item-body')))).toMatch(/^Message · acme · \d+d ago This Factonio backend does not serve decision details\. Update Factonio, then reload Hermes\. Below is what it did serve\. s Draft a reply Puts this draft in the chat composer\. Nothing is sent or changed until you send it\. Worker message Which store holds the keys\? Technical details Show unit Action in dashboard ↗$/)
    expect(get(reply, n => n.type === 'a').props['href']).toBe('/factonio?tab=work&item=reply%3A1')
    expect(env.navigations).toEqual([])
    fire(find(reply, n => n.type === 'a'))
    expect(env.navigations).toEqual(['/factonio?tab=work&item=reply%3A1'])
  })

  test('V2: Type SHA instead opens the field (focused); a matching prefix lands once, a mismatch says so; digest pins say digest', async () => {
    const m = mountRail({ width: 320, answers: cockpit() })
    m.render()
    fire(find(stackItem(m.render(), 'land:1'), byAttr('data-action', 'type-sha')))
    let tree = m.render()
    const land = stackItem(tree, 'land:1')
    expect([find(land, byAttr('data-action', 'type-sha')), normText(get(land, hasCls('fc2-label')))]).toEqual([null, 'First 7 characters of the head SHA'])
    expect([m.focusLog.at(-1), get(land, byAttr('data-action', 'sha')).props['id']]).toEqual([expect.stringMatching(/-sha$/), m.focusLog.at(-1)])
    act(get(land, byAttr('data-action', 'sha')), 'onChange', { target: { value: 'abcdef0' } })
    expect(normText(get(stackItem(m.render(), 'land:1'), byAttr('role', 'alert')))).toBe('That SHA does not match')
    act(get(stackItem(m.render(), 'land:1'), byAttr('data-action', 'sha')), 'onChange', { target: { value: 'ABCDEF1' } })
    await settle()
    expect(m.posts()).toEqual([{ path: '/v2/land', opts: { method: 'POST', body: { expected_head_sha: 'abcdef1234567890', confirmed: true, idempotency_key: expect.stringMatching(/^ak_/) } } }])
    fire(find(m.render(), byAttr('data-action', 'fold-needs')))
    tree = m.render()
    expect(normText(get(stackItem(tree, 'pub:1'), byAttr('data-action', 'type-sha')))).toBe('Type digest instead')
    expect(normText(get(stackItem(tree, 'pub:1'), hasCls('fc2-help')))).toBe('Pushes the branch. Press and hold for 1 second.')
    expect(env.navigations).toEqual([])
  })

  test('inline Why form: opens in the item (field focused), refuses a blank Why, posts the note; a 409 shows the server message in place', async () => {
    let answer: () => unknown = () => ({ ok: true })
    const m = mountRail({ width: 320, answers: cockpit(), rest: () => answer() })
    m.render()
    const design = () => stackItem(m.render(), 'design:a')
    expect(findAll(design(), byAttr('data-action', 'open-confirm')).map(h => [normText(h.node), h.node.props['aria-label']]))
      .toEqual([['Approve design', 'Approve design: Approve the export design'], ['Request revision', 'Request revision: Approve the export design']])
    fire(find(design(), byAttr('data-action', 'open-confirm')))
    const form = get(design(), byAttr('role', 'group'))
    expect([form.props['data-density'], normText(form)]).toEqual(['compact', 'Units are planned from this design. Why (required) Confirm Cancel'])
    m.render()
    expect(m.focusLog.at(-1)).toMatch(/^fc2-act-.*approve.*-in-reason$/)
    fire(find(design(), byAttr('data-action', 'confirm')))
    await settle()
    expect([m.posts(), normText(get(design(), byAttr('role', 'alert')))]).toEqual([[], 'Why is required.'])
    // The refusal hands focus back to the field.
    expect(m.focusLog.filter(n => n.endsWith('-in-reason')).length).toBe(2)
    act(get(design(), byAttr('name', 'reason')), 'onChange', { target: { value: 'Ship it' } })
    answer = () => Promise.reject({ status: 409, body: { detail: { code: 'conflict', message: 'The design changed; review it again.' } } })
    fire(find(design(), byAttr('data-action', 'confirm')))
    await settle()
    expect(m.posts()).toEqual([{ path: '/designs/approve', opts: { method: 'POST', body: { workstream: 'alpha', reason: 'Ship it', confirmed: true } } }])
    expect([normText(get(design(), byAttr('role', 'alert'))), env.notifications.at(-1), m.client.invalidated]).toEqual(['The design changed; review it again.', { kind: 'error', message: 'The design changed; review it again.' }, ['factonio/v2']])
    expect(env.navigations).toEqual([])
  })

  test('a blocked card\'s draft sits in the opened item (never the closed row): it prefills and focuses the composer; nothing is sent, the chat never moves', async () => {
    const drafts: unknown[] = []
    const focused: unknown[] = []
    const restore = patchHost({ composer: { insertText: (_s: unknown, text: string) => { drafts.push(text); return true }, focus: (s: unknown) => { focused.push(s) } } })
    try {
      const m = mountRail({ width: 320, answers: cockpit() })
      expect(find(stackItem(m.render(), 'reply:1'), byAttr('data-action', 'draft-response'))).toBeNull()
      fire(find(stackItem(m.render(), 'reply:1'), byAttr('data-action', 'toggle-item')))
      const btn = get(stackItem(m.render(), 'reply:1'), byAttr('data-action', 'draft-response'))
      expect([normText(btn), btn.props['aria-label'], btn.props['className']]).toEqual(['Draft a reply', 'Draft a reply: Pick a key store', 'fc2-btn fc2-btn--sm'])
      expect(normText(stackItem(m.render(), 'reply:1'))).not.toContain('Reply in chat')
      fire(find(stackItem(m.render(), 'reply:1'), byAttr('data-action', 'draft-response')))
      await settle()
      expect([drafts, focused, env.navigations, m.posts()]).toEqual([['Re: Factonio card t_77 (Pick a key store)\n\nMy reply: '], [null], [], []])
      expect(normText(get(stackItem(m.render(), 'reply:1'), n => n.props['data-placed'] !== undefined))).toBe('In the chat composer. Not sent.')
    } finally { restore() }
  })

  test('an opened decision shows its full brief before its drafts at 320 and 260 px, with one detail read; closed, none', async () => {
    const opt = (id: string, label: string, consequence: string, recommended = false) => ({ id, label, consequence, recommended })
    const options = [opt('one', 'Restart at 1x only', 'One contract per run.'), opt('two', 'Restart at 1x and 2x', 'Two contracts per run.', true), opt('all', 'Restart and rebuild', 'The gate fails until rebuild is faster.')]
    const intervention = { type: 'decision', provenance: 'structured', unavailable_reason: null, headline: 'Which cold cases must stay under 2 seconds?', why: 'The journey contract gates only the cases it names.',
      who_can_act: 'The Repository owner.', options, recommendation: { option_id: 'two', why: 'It covers the cases people meet most.' }, condition: null, parked: null, replies_since: 0, message_clipped: false,
      responses: options.map(o => ({ id: o.id, label: `Draft answer: ${o.label}`, effect: 'Puts this draft in the chat composer.', draft: `Decision: ${o.label}` })) }
    const decision = item('dec:1', 'reply_blocked', true, { title: 'Define: cold budget', card_id: 't_88', intervention })
    const answers = sessionAnswers({ status: status(ATT(1), [...CAPS, 'v2_interventions']), [`inbox/session/${S}`]: { ...SESSION_INBOX, items: [decision] } })
    const reads = () => [...new Set(env.queries.filter(q => q.key[3] === 'item' && q.enabled).map(q => JSON.stringify(q.key)))]
    for (const width of [320, 260]) {
      const m = mountRail({ width, answers })
      const closed = find(stackItem(m.render(), 'dec:1'), byAttr('data-action', 'draft-response'))
      expect([reads(), closed]).toEqual([[], null])
      // Closed, the head is the question in full and what can be read before opening (the recommended option).
      expect(normText(get(stackItem(m.render(), 'dec:1'), byAttr('data-action', 'toggle-item')))).toBe(`${intervention.headline} decision · Recommended: Restart at 1x and 2x`)
      fire(find(stackItem(m.render(), 'dec:1'), byAttr('data-action', 'toggle-item')))
      // Opened, the head keeps the question alone (the card never repeats it); the card's meta names the item.
      expect([normText(get(stackItem(m.render(), 'dec:1'), byAttr('data-action', 'toggle-item'))), find(stackItem(m.render(), 'dec:1'), hasCls('fc2-iv-headline'))]).toEqual([intervention.headline, null])
      const body = normText(stackItem(m.render(), 'dec:1'))
      const at = [intervention.headline, 'Define: cold budget', intervention.why, intervention.recommendation.why, ...options.map(o => o.consequence), 'Draft answer:'].map(t => body.indexOf(t))
      expect([at.every(i => i >= 0), at.every((i, k) => k === 0 || i > (at[k - 1] ?? 0))]).toEqual([true, true])
      expect(findAll(stackItem(m.render(), 'dec:1'), byAttr('data-action', 'draft-response')).length).toBe(3)
      expect(reads()).toEqual([JSON.stringify(['factonio', 'v2', 'inbox', 'item', 'dec:1', '', ''])])
      m.rests.length = 0
      await env.queries.find(q => q.key[3] === 'item')?.fn?.({} as never)
      expect(m.rests.map(r => r.path)).toEqual(['/v2/inbox/dec%3A1'])
      m.unmount()
    }
  })

  test('each served action renders exactly once, on its row, whether the item is closed or opened (rail and page items)', () => {
    const RECHECK = { ...LAND, kind: 'recheck_blocker', label: 'Check again', consequence_label: 'Reads git status. Changes nothing.', endpoint: '/v2/recheck', pins: {}, confirmation: 'none', accepts_idempotency_key: false }
    const intervention = { type: 'decision', provenance: 'structured', unavailable_reason: null, headline: 'Pick one', why: 'w', who_can_act: 'The owner.', options: [], recommendation: null,
      condition: null, parked: null, replies_since: 0, message_clipped: false, responses: [] }
    const dec = item('dec:2', 'reply_blocked', true, { title: 'Decide', card_id: 't_89', intervention, actions: [RECHECK, APPROVE] })
    const inbox = { ...COCKPIT_INBOX, items: [dec, ...COCKPIT_INBOX.items.filter(i => i.needs_you).slice(0, 2)] }
    const answers = cockpit({ status: status(ATT(3), [...CAPS, 'v2_interventions']), [`inbox/session/${S}`]: inbox })
    const counts = (n: unknown, it: { actions: readonly Rec[] }) => it.actions.map(a => findAll(n, n2 => hasCls('fc2-act')(n2) && n2.props['data-kind'] === a['kind']).length)
    const m = mountRail({ width: 320, answers })
    for (const it of inbox.items) {
      expect([it.id, counts(stackItem(m.render(), it.id), it)]).toEqual([it.id, it.actions.map(() => 1)])
      fire(find(stackItem(m.render(), it.id), byAttr('data-action', 'toggle-item')))
      const open = stackItem(m.render(), it.id)
      expect([it.id, open.props['data-open'], counts(open, it)]).toEqual([it.id, 'true', it.actions.map(() => 1)])
    }
    m.unmount()
    // The page item applies the same rule: its opened card offers none of the row's served actions.
    serve(answers)
    const hooks = new Hooks()
    env.hooks = hooks
    env.client = makeClient()
    const ctx = { rest: () => Promise.resolve({}), onDispose: () => undefined, storage: makeStorage() } as unknown as PluginContext
    for (const open of [false, true]) {
      const tree = expand({ type: InboxItem, props: { ctx, item: dec, open, onToggle: () => undefined, taxonomy: TAXONOMY }, key: null })
      expect([open, counts(tree, dec), find(tree, hasCls('fc2-item-body')) !== null]).toEqual([open, [1, 1], open])
    }
    hooks.unmount()
  })

  test('Being handled · N is a closed disclosure under the stack: served sentence per item, no action control', () => {
    const m = mountRail({ width: 320, answers: cockpit() })
    let tree = m.render()
    const disc = get(get(tree, hasCls('fc2-handled')), hasCls('fc2-disc-btn'))
    expect([normText(disc), disc.props['aria-expanded'], find(get(tree, hasCls('fc2-handled')), byAttr('data-id', 'fyi:1'))]).toEqual(['Being handled · 1', 'false', null])
    fire(find(get(tree, hasCls('fc2-handled')), hasCls('fc2-disc-btn')))
    tree = m.render()
    const row = get(get(tree, hasCls('fc2-handled')), byAttr('data-id', 'fyi:1'))
    expect([normText(row), findAll(row, n => n.type === 'button').map(h => h.node.props['data-action'])]).toEqual(['Item fyi:1 Retry 2 of 3 is running.', ['toggle-item']])
    expect(env.navigations).toEqual([])
  })

  test('reveal: revealItem stores rail.focus and reveals the pane; the rail switches scope, unfolds and focuses the item\'s first action once', async () => {
    const storage = makeStorage({ 'rail.scope': 'global' })
    const m = mountRail({ width: 320, storage, answers: cockpit() })
    m.render()
    const reveals: unknown[] = []
    const restore = patchHost({ revealPane: (id: unknown) => { reveals.push(id) } })
    try {
      expect(revealItem({ storage } as never, 'land:5', 'session')).toBe('revealed')
    } finally { restore() }
    expect([reveals, (storage.data['rail.focus'] as Rec)['itemId']]).toEqual([['factonio:pane'], 'land:5'])
    m.render()
    m.render()
    await settle()
    const tree = m.render()
    // Folded fifth item: shown, scrolled into view, its hold focused; the request is consumed and the scope kept.
    expect([ids(tree).includes('land:5'), m.focusLog.at(-1), env.scrolls.at(-1)]).toEqual([true, 'Land #45: Item land:5', 'Land #45: Item land:5'])
    expect([storage.data['rail.focus'], storage.data['rail.scope'], segBtn(tree, 'session').node.props['aria-pressed'], env.navigations]).toEqual([null, 'session', 'true', []])
    // A malformed request is ignored; a host without revealPane opens the item on the page instead.
    expect(readRailFocus({ storage: makeStorage({ 'rail.focus': { itemId: ' ', scope: 'session', at: 1 } }) } as never)).toBeNull()
    expect(readRailFocus({ storage: makeStorage({ 'rail.focus': { itemId: 'x', scope: 'elsewhere', at: 1 } }) } as never)).toBeNull()
    const old = patchHost({ revealPane: undefined })
    try {
      expect(revealItem({ storage } as never, 'land:5', 'global')).toBe('navigated')
    } finally { old() }
    expect([env.navigations, storage.data['rail.focus']]).toEqual([['/factonio?tab=work&item=land%3A5'], null])
  })

  test('reveal of an item whose form is open: focus leaves the composer for its first field (else Confirm; no action: its head), typed text and form kept; consumed after', async () => {
    const BARE = { ...APPROVE, label: 'Approve plain', inputs: [] }
    // The action-less item sits past the fold: the reveal unfolds it.
    const inbox = { ...COCKPIT_INBOX, items: [item('bare:1', 'approve_design', true, { unit_key: null, actions: [BARE] }), ...COCKPIT_INBOX.items, item('quiet:1', 'approve_design', true, { unit_key: null, title: 'Nothing to press' })] }
    // [variant, item, open its form, where focus lands, the typed text kept, the open form's marker]
    const variants: [string, string, (m: Mounted) => void, string | RegExp, string | null, string | null][] = [
      ['why', 'design:a', m => {
        fire(find(stackItem(m.render(), 'design:a'), byAttr('data-action', 'open-confirm')))
        act(get(stackItem(m.render(), 'design:a'), byAttr('name', 'reason')), 'onChange', { target: { value: 'Ship it' } })
      }, /^fc2-act-.*approve.*-in-reason$/, 'Ship it', 'confirm'],
      ['sha', 'land:1', m => {
        fire(find(stackItem(m.render(), 'land:1'), byAttr('data-action', 'type-sha')))
        act(get(stackItem(m.render(), 'land:1'), byAttr('data-action', 'sha')), 'onChange', { target: { value: 'abc' } })
      }, /^fc2-act-.*-sha$/, 'abc', 'sha'],
      ['zero-input', 'bare:1', m => { fire(find(stackItem(m.render(), 'bare:1'), byAttr('data-action', 'open-confirm'))) }, 'Confirm', null, 'confirm'],
      ['no action', 'quiet:1', m => { m.focusLog.push('elsewhere') }, /Nothing to press/, null, null],
    ]
    for (const [how, id, open, target, typed, marker] of variants) {
      const storage = makeStorage()
      const consumed: string[][] = []
      const set = storage.set
      storage.set = (k, v) => { if (k === 'rail.focus' && v === null) consumed.push([...m.focusLog]); set(k, v) }
      const m = mountRail({ width: 320, storage, answers: cockpit({ [`inbox/session/${S}`]: inbox }) })
      m.render()
      open(m)
      m.render()
      // The owner moves on to the chat composer; an opened form's opener is unmounted, its ref null.
      m.focusLog.push('composer')
      revealItem({ storage } as never, id, 'session')
      m.render()
      m.render()
      await settle()
      const tree = m.render()
      const field = typed === null ? null : get(stackItem(tree, id), n => n.type === 'textarea' || n.type === 'input').props['value']
      const form = marker === null ? null : find(stackItem(tree, id), byAttr('data-action', marker)) !== null
      expect([how, m.focusLog.at(-1), field, form]).toEqual([how, expect.stringMatching(target), typed, marker === null ? null : true])
      expect([how, storage.data['rail.focus'], consumed.length, consumed[0]?.at(-1)]).toEqual([how, null, 1, expect.stringMatching(target)])
      m.unmount()
    }
  })

  test('focusInside: a reveal keeps focus already inside its row, else hands it to the row\'s head', () => {
    const focused: unknown[] = []
    const inside = {} as Node
    const row = { contains: (o: Node | null) => o === inside }
    const head = { focus: () => { focused.push('head') } }
    focusInside(row, head, inside)
    focusInside(null, head, null)
    focusInside({}, head, null)
    expect(focused).toEqual([])
    focusInside(row, head, {} as Node)
    focusInside(row, null, {} as Node)
    expect(focused).toEqual(['head'])
  })

  test('reveal of an item a cached inbox lacks: pending until the fresh read serves it (in the top 3 or past the fold), then unfolded, focused and consumed', async () => {
    const NEW = item('new:1', 'land_change', true, { unit_key: 'pr:7', actions: [{ ...LAND, label: 'Land #7' }] })
    const needs = COCKPIT_INBOX.items.filter(i => i.needs_you)
    for (const [where, fresh] of [['top 3', [needs[0], NEW, ...needs.slice(1)]], ['past the fold', [...needs, NEW]]] as const) {
      const storage = makeStorage()
      const consumed: string[][] = []
      const set = storage.set
      storage.set = (k, v) => { if (k === 'rail.focus' && v === null) consumed.push([...m.focusLog]); set(k, v) }
      let box: Rec = COCKPIT_INBOX
      let arrive: (r: unknown) => void = () => undefined
      const refetch = () => new Promise(r => { arrive = r })
      const answers = cockpit()
      env.queryData = { v2: (o: Opts) => {
        const k = (o.queryKey as QueryKey).slice(2).join('/')
        if (k === `inbox/session/${S}`) return { ...ok(box), refetch }
        return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
      } }
      const m = mountArea('pane', { focused: S, storage })
      m.render()
      revealItem({ storage } as never, 'new:1', 'session')
      m.render()
      await settle()
      m.render()
      // The cached list lacks the item: the request stays pending and nothing is focused.
      expect([where, (storage.data['rail.focus'] as Rec)['itemId'], m.focusLog, consumed]).toEqual([where, 'new:1', [], []])
      box = { ...COCKPIT_INBOX, items: fresh }
      arrive({ data: box })
      const tree = m.render()
      expect([where, ids(tree).includes('new:1'), m.focusLog.at(-1), env.scrolls.at(-1)]).toEqual([where, true, 'Land #7: Item new:1', 'Land #7: Item new:1'])
      await settle()
      // Consumed only after the item took focus; past the fold the group stays unfolded.
      const after = m.render()
      expect([where, storage.data['rail.focus'], consumed]).toEqual([where, null, [['Land #7: Item new:1']]])
      expect(get(after, byAttr('data-action', 'fold-needs')).props['aria-expanded']).toBe(where === 'top 3' ? 'false' : 'true')
      m.unmount()
    }
  })

  test('reveal of an item the fresh read confirms absent (closed or elsewhere) expires cleanly; stale lists never expire it', async () => {
    const storage = makeStorage()
    const answers = cockpit()
    let answer: unknown = { data: COCKPIT_INBOX }
    const refetches: number[] = []
    const refetch = () => { refetches.push(1); return answer instanceof Error ? Promise.reject(answer) : Promise.resolve(answer) }
    env.queryData = { v2: (o: Opts) => {
      const k = (o.queryKey as QueryKey).slice(2).join('/')
      return Object.hasOwn(answers, k) ? { ...ok(answers[k]), refetch } : LOADING
    } }
    const m = mountArea('pane', { focused: S, storage })
    m.render()
    // A fresh answer serving the item only as being handled (not in Needs you) also confirms it absent.
    for (const fresh of [{ data: COCKPIT_INBOX, isSuccess: true, isError: false, error: null }, { data: { ...COCKPIT_INBOX, items: [item('gone:1', 'land_change', false)] } }]) {
      answer = fresh
      revealItem({ storage } as never, 'gone:1', 'session')
      m.render()
      await settle()
      m.render()
      await settle()
      expect([storage.data['rail.focus'], m.focusLog]).toEqual([null, []])
    }
    expect(refetches.length).toBe(2)
    // Without a fresh read (no refetch door) a stale list keeps the request pending instead of dropping it.
    env.queryData = { v2: (o: Opts) => {
      const k = (o.queryKey as QueryKey).slice(2).join('/')
      return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
    } }
    revealItem({ storage } as never, 'gone:1', 'session')
    m.render()
    await settle()
    m.render()
    expect((storage.data['rail.focus'] as Rec)['itemId']).toBe('gone:1')
    m.unmount()
  })

  test('reveal survives a failed fresh read (error result or rejection): the recovered feed unfolds and focuses it past the fold', async () => {
    const NEW = item('new:1', 'land_change', true, { unit_key: 'pr:7', actions: [{ ...LAND, label: 'Land #7' }] })
    const failures: [string, (box: unknown) => Promise<unknown>][] = [
      ['error result', box => Promise.resolve({ data: box, isError: true, isSuccess: false, error: new Error('503 offline') })],
      ['rejected', () => Promise.reject(new Error('offline'))],
    ]
    for (const [how, fail] of failures) {
      const storage = makeStorage()
      let box: Rec = COCKPIT_INBOX
      const answers = cockpit()
      env.queryData = { v2: (o: Opts) => {
        const k = (o.queryKey as QueryKey).slice(2).join('/')
        if (k === `inbox/session/${S}`) return { ...ok(box), refetch: () => fail(box) }
        return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
      } }
      const m = mountArea('pane', { focused: S, storage })
      m.render()
      revealItem({ storage } as never, 'new:1', 'session')
      m.render()
      await settle()
      m.render()
      await settle()
      m.render()
      // The failed read proves nothing: the request stays pending.
      expect([how, (storage.data['rail.focus'] as Rec)['itemId'], m.focusLog]).toEqual([how, 'new:1', []])
      box = { ...COCKPIT_INBOX, items: [...COCKPIT_INBOX.items, NEW] }
      const tree = m.render()
      expect([how, ids(tree).includes('new:1'), m.focusLog.at(-1), env.scrolls.at(-1)]).toEqual([how, true, 'Land #7: Item new:1', 'Land #7: Item new:1'])
      await settle()
      const after = m.render()
      expect([how, storage.data['rail.focus'], get(after, byAttr('data-action', 'fold-needs')).props['aria-expanded']]).toEqual([how, null, 'true'])
      m.unmount()
    }
  })

  test('a manual scope change (All, N more in other chats) cancels a reveal pending after a failed read; a remount keeps the choice', async () => {
    const globalBox = GLOBAL_FOCUS([item('far:1', 'approve_design', true, { workstream: 'other', unit_key: null, in_session: false })])
    const answers = cockpit({ [`workstreams/global/focus/${S}`]: { ...WORKSTREAMS, scope: 'global' }, [`inbox/global/focus/${S}`]: globalBox })
    env.queryData = { v2: (o: Opts) => {
      const k = (o.queryKey as QueryKey).slice(2).join('/')
      return Object.hasOwn(answers, k) ? { ...ok(answers[k]), refetch: () => Promise.reject(new Error('offline')) } : LOADING
    } }
    for (const control of ['scope', 'other-chats']) {
      const storage = makeStorage({ 'rail.scope': 'global' })
      const m = mountArea('pane', { focused: S, storage })
      m.render()
      revealItem({ storage } as never, 'gone:1', 'session')
      m.render()
      await settle()
      const before = m.render()
      expect([control, (storage.data['rail.focus'] as Rec)['itemId'], storage.data['rail.scope'], segBtn(before, 'session').node.props['aria-pressed']]).toEqual([control, 'gone:1', 'session', 'true'])
      fire(control === 'scope' ? segBtn(before, 'global') : hit(before, byAttr('data-action', 'other-chats')))
      m.render()
      await settle()
      const tree = m.render()
      expect([control, segBtn(tree, 'global').node.props['aria-pressed'], storage.data['rail.scope'], storage.data['rail.focus']]).toEqual([control, 'true', 'global', null])
      m.unmount()
      const again = mountArea('pane', { focused: S, storage })
      again.render()
      await settle()
      expect([control, segBtn(again.render(), 'global').node.props['aria-pressed']]).toEqual([control, 'true'])
      again.unmount()
    }
  })

  test('a reveal pending after a failed read expires once a later settled successful read lacks the item; stale or in-flight reads keep it', async () => {
    const storage = makeStorage()
    const answers = cockpit()
    let feed: Rec = {}
    env.queryData = { v2: (o: Opts) => {
      const k = (o.queryKey as QueryKey).slice(2).join('/')
      if (k === `inbox/session/${S}`) return { ...ok(COCKPIT_INBOX), ...feed, refetch: () => Promise.reject(new Error('offline')) }
      return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
    } }
    const m = mountArea('pane', { focused: S, storage })
    m.render()
    revealItem({ storage } as never, 'gone:1', 'session')
    m.render()
    await settle()
    const at = (storage.data['rail.focus'] as Rec)['at'] as number
    for (const notYet of [{ isSuccess: true, dataUpdatedAt: at - 1 }, { isSuccess: true, isFetching: true, dataUpdatedAt: at + 1 }, { isSuccess: false, isError: true, dataUpdatedAt: at + 1 }]) {
      feed = notYet
      m.render()
      await settle()
      m.render()
      expect([notYet, (storage.data['rail.focus'] as Rec)['itemId']]).toEqual([notYet, 'gone:1'])
    }
    feed = { isSuccess: true, isFetching: false, dataUpdatedAt: at + 1 }
    m.render()
    await settle()
    m.render()
    await settle()
    expect([storage.data['rail.focus'], m.focusLog, segBtn(m.render(), 'session').node.props['aria-pressed']]).toEqual([null, [], 'true'])
    m.unmount()
  })

  test('calm (five maintenance items): no Needs you block, no scope count, closed Maintenance · 5 after Being handled; its rows hold no action', () => {
    const COUNTERSIGN = { ...LAND, kind: 'countersign', label: 'Countersign', confirmation: 'none', endpoint: '/countersign' }
    const maint = Array.from({ length: 5 }, (_, i) => ({ ...item(`rej:${i}`, 'review_rejection', false, { title: `Merged ${i}`, actions: [COUNTERSIGN] }),
      lane: 'maintenance', lane_reason: `Change #${300 + i} was merged on the forge without a countersign.` }))
    const box = { ...SESSION_INBOX, summary: { need_you_count: 0, running_count: 1, preview: [], outside_need_you_count: 0, maintenance_count: 5 }, items: [{ ...item('fyi:1', 'land_change', false), lane: 'handled', lane_reason: null }, ...maint] }
    const calmList = { ...WORKSTREAMS, workstreams: WORKSTREAMS.workstreams.map(w => ({ ...w, status: w.status === 'needs_you' ? 'in_progress' : w.status, tone: w.status === 'needs_you' ? 'info' : w.tone, units: w.units.map(u => ({ ...u, need: null })) })) }
    const m = mountRail({ width: 320, answers: sessionAnswers({ status: status({ ...ATT(0), maintenance_count: 5 }), [`inbox/session/${S}`]: box, [`workstreams/session/${S}`]: calmList }) })
    let tree = m.render()
    const quiet = () => get(m.render(), n => hasCls('fc2-handled')(n) && n.props['data-lane'] === 'maintenance')
    expect([find(tree, byAttr('data-note', 'needs')), find(tree, hasCls('fc2-needs')), findAll(tree, byAttr('data-tone', 'warn')).length, findAll(tree, hasCls('fc2-hold')).length]).toEqual([null, null, 0, 0])
    expect(normText(tree)).not.toContain('Nothing needs you')
    expect(['session', 'global'].map(v => [normText(segBtn(tree, v).node), segBtn(tree, v).node.props['aria-label']])).toEqual([['This chat', undefined], ['All chats', undefined]])
    // The workstreams start right under the quiet lanes: no calm line and no section bar between.
    const list = get(tree, hasCls('fc2-rail-list'))
    expect(findAll(list, n => typeof n.props['data-note'] === 'string' && n.type !== 'li').map(h => h.node.props['data-note']).slice(0, 2)).toEqual(['handled', 'maintenance'])
    expect(wsIds(list)).toEqual(['alpha', 'beta'])
    const disc = get(quiet(), hasCls('fc2-disc-btn'))
    expect([quiet().props['data-note'], normText(disc), disc.props['aria-expanded'], disc.props['aria-controls']]).toEqual(['maintenance', 'Maintenance · 5', 'false', 'fc2-maintenance-list'])
    fire(find(quiet(), hasCls('fc2-disc-btn')))
    const row = () => get(quiet(), byAttr('data-id', 'rej:0'))
    expect([row().props['data-lane'], normText(row()), findAll(quiet(), byAttr('data-glyph', 'dash')).length, findAll(quiet(), hasCls('fc2-item-act')), findAll(quiet(), hasCls('fc2-act'))])
      .toEqual(['maintenance', 'Merged 0 Change #300 was merged on the forge without a countersign.', 5, [], []])
    // Opened: its intervention card (kind · repository · age, its lane reason) and its gate in Work (where its actions
    // live); never an action control or a draft in the sidebar.
    fire(find(row(), byAttr('data-action', 'toggle-item')))
    tree = m.render()
    expect([link(row(), 'Action in dashboard').props['href'], find(row(), byAttr('data-action', 'show-unit')), findAll(tree, hasCls('fc2-act')), findAll(tree, byAttr('data-action', 'draft-response')), env.navigations]).toEqual(['/factonio?tab=work&item=rej%3A0', null, [], [], []])
    expect([normText(get(row(), byAttr('data-action', 'toggle-item'))), normText(get(row(), hasCls('fc2-iv-meta'))), normText(get(row(), hasCls('fc2-lane-reason')))])
      .toEqual(['Merged 0', expect.stringMatching(/^review_rejection · acme · \d+d ago$/), 'Change #300 was merged on the forge without a countersign.'])
    // An older gateway (no lane): the stack and Being handled only, no Maintenance block.
    expect(find(mountRail({ width: 320, answers: cockpit() }).render(), n => n.props['data-note'] === 'maintenance')).toBeNull()
  })

  test('blocking: one hold control in the whole sidebar at 320 and 560 px; the open unit has no pointer row to its stack item', () => {
    for (const width of [320, 560]) {
      const m = mountRail({ width, answers: cockpit() })
      m.render()
      toggleUnit(m, 'pr:1')
      const tree = m.render()
      const alpha = section(tree, 'alpha')
      expect([width, findAll(tree, hasCls('fc2-hold')).map(h => h.node.props['aria-label']), find(alpha, hasCls('fc2-u-pointer')), find(alpha, byAttr('data-action', 'jump-to-need')), normText(alpha).includes('Needs you above')])
        .toEqual([width, ['Land #41: Item land:1'], null, null, false])
      m.unmount()
    }
  })

  test('↗ contract: every link in the sidebar carries ↗; scope, folds, disclosures and item toggles never navigate', () => {
    const m = mountRail({ width: 320, answers: cockpit() })
    fire(find(m.render(), byAttr('data-action', 'fold-needs')))
    for (const id of ['land:1', 'design:a', 'reply:1', 'pub:1', 'land:5']) fire(find(stackItem(m.render(), id), byAttr('data-action', 'toggle-item')))
    fire(find(get(m.render(), hasCls('fc2-handled')), hasCls('fc2-disc-btn')))
    fire(find(get(m.render(), hasCls('fc2-handled')), byAttr('data-action', 'toggle-item')))
    fire(segBtn(m.render(), 'all'))
    toggleUnit(m, 'pr:1')
    fire(segBtn(m.render(), 'global'))
    fire(segBtn(m.render(), 'session'))
    const tree = m.render()
    expect(env.navigations).toEqual([])
    // Text links end in ↗; a dashboard icon is a named open-in-box arrow instead (the name is its tooltip).
    const anchors = findAll(tree, n => n.type === 'a').map(h => h.node)
    const icon = (n: HostNode) => n.props['data-action'] === 'open-dashboard'
    expect([anchors.filter(n => !icon(n)).length > 4, anchors.filter(icon).length > 5, anchors.filter(n => (icon(n) ? !/^Open .+ in dashboard$/u.test(String(n.props['title'])) || n.props['title'] !== n.props['aria-label'] || find(n, hasCls('fc2-dash-svg')) === null : !normText(n).endsWith('↗')))]).toEqual([true, true, []])
  })
})

const IV_TAXONOMY = { ...TAXONOMY, intervention_types: [{ code: 'decision', label: 'Decision' }, { code: 'blocker', label: 'Blocker' }, { code: 'message', label: 'Message' }] }
const iv = (o: Rec = {}) => ({ type: 'message', provenance: 'legacy', unavailable_reason: null, headline: null, why: null, who_can_act: 'The Repository owner.', options: [],
  recommendation: null, condition: null, parked: null, replies_since: 0, message_clipped: false, request_key: 'rk', responses: [], ...o })
const cond = (check: string, o: Rec = {}) => ({ code: 'role_drift', reported_ms: Date.now() - 5 * 60_000, check, checked_ms: check === 'not_checked' ? null : Date.now(), repo: 'acme', facts: ['AGENTS.md'], facts_withheld: 0, ...o })
const blocker = (o: Rec = {}) => iv({ type: 'blocker', provenance: 'structured', headline: 'Role drift stopped this card', why: 'Files outside the Unit were modified.', ...o })
const DECISION_IV = iv({ type: 'decision', provenance: 'structured', headline: 'Which cold cases must stay under 2 seconds, at 1x and 2x scale, for every journey the owner named in the contract?',
  why: 'w', options: [{ id: 'a', label: 'Restart only', consequence: 'c', recommended: true }, { id: 'b', label: 'Rebuild', consequence: 'd', recommended: false }], recommendation: { option_id: 'a', why: 'r' } })
const ROWS: readonly (readonly [string, Rec, string])[] = [
  ['dec', DECISION_IV, `${String(DECISION_IV['headline'])} Decision · Recommended: Restart only`],
  ['rep', blocker({ condition: cond('not_checked') }), 'Role drift stopped this card Blocker · Reported 5m ago, not checked since'],
  ['pre', blocker({ condition: cond('present'), parked: { code: 'block_loop', recurrences: 3, limit: 3 }, replies_since: 2 }), 'Role drift stopped this card Blocker · Still present · 2 comments since this was raised · Parked after 3 blocks'],
  ['clr', blocker({ condition: cond('cleared') }), 'Role drift stopped this card Blocker · Cleared, report out of date'],
  ['una', blocker({ condition: cond('unavailable') }), 'Role drift stopped this card Blocker · The checkout could not be read'],
  // No registered Repository: nothing was or can be checked, so it reads as reported.
  ['nor', blocker({ condition: cond('present', { repo: null }) }), 'Role drift stopped this card Blocker · Reported 5m ago, not checked since'],
  ['msg', iv({ replies_since: 1 }), 'Item msg Message · 1 comment since this was raised'],
  // An unknown open-enum value presents the card as a message: the title, no recommendation, no parked.
  ['unk', iv({ type: 'survey', headline: 'Never shown', parked: { code: 'block_loop', recurrences: 2, limit: null } }), 'Item unk Message'],
  ['bidi', iv({ type: 'decision', provenance: 'structured', headline: 'Ship \u202eit?' }), 'Ship U+202E it? Decision'],
]

describe('sidebar intervention rows', () => {
  const reads = () => [...new Set(env.queries.filter(q => q.key[3] === 'item' && q.enabled).map(q => String(q.key[4])))]
  const head = (tree: unknown, id: string) => normText(get(stackItem(tree, id), byAttr('data-action', 'toggle-item')))
  const blocked = ROWS.map(([id, intervention]) => item(id, 'reply_blocked', true, { title: `Item ${id}`, card_id: `t_${id}`, intervention }))
  const quiet = [{ ...item('hdl', 'land_change', false, { intervention: iv({ type: 'gate', provenance: 'projected', headline: 'Land #12 once CI is green' }) }), lane: 'handled', lane_reason: null },
    { ...item('mnt', 'review_rejection', false, { intervention: iv({ type: 'gate', provenance: 'projected', headline: 'Countersign the merged #9' }) }), lane: 'maintenance', lane_reason: 'Merged without a countersign.' }]
  const answers = (items: Rec[]) => sessionAnswers({ status: status(ATT(items.length), [...CAPS, 'v2_interventions']), 'meta/taxonomy': IV_TAXONOMY, [`inbox/session/${S}`]: { ...SESSION_INBOX, items } })

  test('closed rows at 560, 320 and 260 px: the headline in full, then what can be read before opening; nothing reads a detail until a row opens', () => {
    for (const width of [560, 320, 260]) {
      const m = mountRail({ width, answers: answers([...blocked, ...quiet]) })
      fire(find(m.render(), byAttr('data-action', 'fold-needs')))
      for (const disc of findAll(m.render(), n => hasCls('fc2-disc-btn')(n) && n.props['aria-controls'] !== undefined && String(n.props['aria-controls']).endsWith('-list'))) fire(disc)
      const tree = m.render()
      expect(ROWS.map(([id]) => [id, head(tree, id)])).toEqual(ROWS.map(([id, , text]) => [id, text]))
      // The question is never cut: the full served headline, wrapping; a hidden character shows as its marker.
      expect(find(get(stackItem(tree, 'bidi'), hasCls('fc2-item-title')), byAttr('data-mark', 'U+202E'))).not.toBeNull()
      // A blocker never reads as a reply; drafts sit only in an opened card; no filled button anywhere in the rail.
      for (const [id] of ROWS.filter(([, v]) => v['type'] === 'blocker')) expect(head(tree, id)).not.toMatch(/repl/i)
      expect([findAll(tree, byAttr('data-action', 'draft-response')).length, findAll(tree, hasCls('fc2-btn--pri')).length]).toEqual([0, 0])
      // Being handled and Maintenance rows: their headline and served lane wording.
      expect(['hdl', 'mnt'].map(id => normText(get(get(tree, n => n.type === 'li' && n.props['data-id'] === id), byAttr('data-action', 'toggle-item')))))
        .toEqual(['Land #12 once CI is green s', 'Countersign the merged #9 Merged without a countersign.'])
      expect(reads()).toEqual([])
      m.unmount()
    }
  })

  test('opening a row reads its detail once; an opened blocker reads its condition, never reply wording; any lane opens the shared card', async () => {
    const m = mountRail({ width: 320, answers: answers([...blocked.slice(1, 3), ...quiet]) })
    fire(find(stackItem(m.render(), 'pre'), byAttr('data-action', 'toggle-item')))
    let row = stackItem(m.render(), 'pre')
    expect([reads(), head(m.render(), 'pre'), find(row, hasCls('fc2-iv')) !== null]).toEqual([['pre'], 'Role drift stopped this card', true])
    expect(normText(get(row, hasCls('fc2-iv-lead')))).toBe('2 comments since this was raised Parked after 3 blocks')
    expect(normText(row)).not.toMatch(/repl/i)
    m.render()
    expect(reads()).toEqual(['pre'])
    for (const disc of findAll(m.render(), n => hasCls('fc2-disc-btn')(n) && String(n.props['aria-controls'] ?? '').endsWith('-list'))) fire(disc)
    fire(find(get(m.render(), n => n.type === 'li' && n.props['data-id'] === 'mnt'), byAttr('data-action', 'toggle-item')))
    row = get(m.render(), n => n.type === 'li' && n.props['data-id'] === 'mnt')
    expect([reads(), find(row, hasCls('fc2-iv')) !== null, findAll(row, byAttr('data-action', 'draft-response')).length]).toEqual([['pre', 'mnt'], true, 0])
    m.unmount()
  })

  const RECHECK = { ...LAND, kind: 'recheck_blocker', label: 'Check again', consequence_label: 'Reads git status. Changes nothing.', endpoint: '/v2/inbox/rep/recheck', pins: {}, confirmation: 'none', accepts_idempotency_key: false }
  const lane = (id: string) => (tree: unknown) => get(tree, n => n.type === 'li' && n.props['data-id'] === id, `item ${id}`)
  const rowActs = (row: HostNode) => findAll(row, hasCls('fc2-item-main')).flatMap(h => findAll(h.node, hasCls('fc2-item-act')))

  test('an opened blocker\'s served action sits in its card after the brief, before the disclosures; its closed row keeps it; never filled (560, 320, 260 px)', () => {
    const rep = { ...item('rep', 'reply_blocked', true, { title: 'Item rep', card_id: 't_rep', actions: [RECHECK], intervention: ROWS[1]?.[1] }) }
    for (const width of [560, 320, 260]) {
      const m = mountRail({ width, answers: answers([rep]) })
      const row = () => lane('rep')(m.render())
      expect([width, rowActs(row()).map(h => normText(h.node)), find(row(), hasCls('fc2-iv'))]).toEqual([width, ['Check again'], null])
      fire(find(row(), byAttr('data-action', 'toggle-item')))
      const text = normText(get(row(), hasCls('fc2-iv')))
      const at = ['Reported', 'Why it matters', 'Who can act', 'Check again', 'Reads git status. Changes nothing.', 'Technical details'].map(t => text.indexOf(t))
      expect([width, rowActs(row()), at.every((i, k) => i >= 0 && (k === 0 || i > (at[k - 1] ?? 0)))]).toEqual([width, [], true])
      const acts = get(get(row(), hasCls('fc2-iv')), byAttr('data-part', 'actions'))
      expect([acts.props['data-emphasis'], findAll(row(), hasCls('fc2-btn--pri')).length, findAll(row(), byAttr('data-action', 'run')).length]).toEqual([undefined, 0, 1])
      fire(find(row(), byAttr('data-action', 'toggle-item')))
      expect([width, rowActs(row()).map(h => normText(h.node))]).toEqual([width, ['Check again']])
      m.unmount()
    }
  })

  test('an opened card in any lane stays open through a list refresh, a settled detail, a list reload, a lane move and a remount; Being handled reads who can act, never an action (560, 320, 260 px)', async () => {
    const hdl = quiet[0] as Rec
    const items = [blocked[2] as Rec, ...quiet]
    const detail = (it: Rec) => ({ item: it, message: null, attempts: [], evidence: [], runs: [], meta: {}, version: 'v', comments: [], comments_total: 0, prior: [], prior_total: 0, prior_next: null, request_key: 'rk' })
    const settled = Object.fromEntries(items.map(it => [`inbox/item/${String(it['id'])}//`, detail(it)]))
    const open = (m: Mounted) => ['pre', 'hdl', 'mnt'].map(id => lane(id)(m.render()).props['data-open'])
    for (const width of [560, 320, 260]) {
      const storage = makeStorage()
      const m = mountRail({ width, storage, answers: answers(items) })
      for (const disc of findAll(m.render(), n => hasCls('fc2-disc-btn')(n) && String(n.props['aria-controls'] ?? '').endsWith('-list'))) fire(disc)
      for (const id of ['pre', 'hdl', 'mnt']) fire(find(lane(id)(m.render()), byAttr('data-action', 'toggle-item')))
      expect([width, open(m), reads()]).toEqual([width, ['true', 'true', 'true'], ['pre', 'hdl', 'mnt']])
      serve(answers(items.map(it => ({ ...it }))))
      m.render()
      serve({ ...answers(items), ...settled })
      m.render()
      await settle()
      const row = lane('hdl')(m.render())
      expect([width, open(m), get(row, hasCls('fc2-iv')).props['data-read'], normText(get(row, byAttr('data-sec', 'Who can act'))), findAll(row, hasCls('fc2-act')), findAll(row, byAttr('data-action', 'draft-response'))])
        .toEqual([width, ['true', 'true', 'true'], 'settled', 'Who can act The Repository owner.', [], []])
      // The list reloads from empty (a host that drops cached data): the cockpit remounts, the cards stay open.
      serve({ ...answers(items), [`inbox/session/${S}`]: undefined })
      m.render()
      serve({ ...answers(items), ...settled })
      expect([width, open(m)]).toEqual([width, ['true', 'true', 'true']])
      // A card that moves lane (Being handled now needs you) stays open.
      serve({ ...answers([...items, { ...hdl, id: 'mv', lane: 'needs_you', needs_you: true }]), ...settled })
      fire(find(lane('mv')(m.render()), byAttr('data-action', 'toggle-item')))
      serve({ ...answers([...items, { ...hdl, id: 'mv', lane: 'handled', needs_you: false }]), ...settled })
      expect([width, lane('mv')(m.render()).props['data-open']]).toEqual([width, 'true'])
      m.unmount()
      const again = mountRail({ width, storage, answers: { ...answers(items), ...settled } })
      expect([width, open(again)]).toEqual([width, ['true', 'true', 'true']])
      again.unmount()
    }
  })

  test('styles: a rail row\'s headline and summary wrap in full (no clamp, ellipsis or nowrap); an open row is one tinted block', () => {
    const rules = STYLES.split('\n').filter(l => /\.fc2-item(?:\[[^\]]*\])*[^{]*\.fc2-item-(?:title|sub|text)\b/.test(l) || /^\.fc2-item-(?:title|sub|text)\b/.test(l))
    expect(rules.length).toBeGreaterThan(0)
    for (const r of rules) expect([r, /line-clamp|ellipsis|nowrap|overflow: hidden/.test(r)]).toEqual([r, false])
    expect(STYLES).toContain('.fc2-item[data-variant="rail"] :is(.fc2-item-title, .fc2-item-sub, .fc2-item-context, .fc2-help, .fc2-err) { overflow-wrap: anywhere; }')
    expect(STYLES).toContain('.fc2-item[data-variant="rail"][data-open="true"] {')
    expect(STYLES).toContain('.fc2-item[data-variant="rail"] .fc2-iv .fc2-item-act { padding: 0; }')
  })
})
