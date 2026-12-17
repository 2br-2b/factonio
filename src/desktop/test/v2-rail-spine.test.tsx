// A unit's Signal Spine opened in place from its rail disclosure row (two columns from 560px): the featured stage
// detail (remembered across remounts), the need strip and served actions, workstream Decisions, Show unit,
// rollout skew, live framing from the summary and the Define / Design rows (served `framing_steps`), the pointer to the
// `Needs you` stack and the counted Decisions.
// Split from v2-rail.test.tsx. No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, beforeEach, describe, expect, spyOn, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { Mounted, QueryResult } from './harness'
import type { Storage } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, keydown, makeStorage, mountArea, normText, servedSpines, tick } from './harness'

const { STYLES } = await import('../styles/styles')
const { framingSettled, stepWord } = await import('../views/rail/FramingRows')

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
// A fixed clock: every anchor and every exact timer below reads this instant, however long the run takes.
const NOW = 1_800_000_000_000
const LIVE_ANCHOR = NOW - 30_000
const ws = (workstream: string, status: string, units: Rec[], o: Rec = {}) => ({
  workstream, title: `WS ${workstream}`, repo: 'acme', mode: 'feature', status, status_label: status === 'needs_you' ? 'Needs you' : status, tone: 'warn',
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
function serve(served: Answers) {
  const answers = servedSpines(served)
  env.queryData = { v2: (o: Opts) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
  } }
}
const sessionAnswers = (o: Answers = {}): Answers => ({
  status: status(ATT(5)), 'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: WORKSTREAMS, [`inbox/session/${S}`]: SESSION_INBOX,
  'workstream/alpha': DETAIL(NOW - 30_000), ...o,
})

let clock: ReturnType<typeof spyOn<DateConstructor, 'now'>> | null = null
beforeEach(() => { clock = spyOn(Date, 'now').mockReturnValue(NOW) })
afterEach(() => {
  clock?.mockRestore()
  clock = null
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
const settle = async () => { for (let i = 0; i < 5; i++) await tick() }
const row = (id: string, label: string) => ({ id, ts: new Date(NOW - 3_600_000).toISOString(), ts_ms: null, code: 'c', canonical_code: 'c', label, category: 'human', importance: 'key', kind: 'decision', result: null, result_label: 'Accepted', result_tone: 'ok', actor: 'owner', actor_kind: 'human', workstream: 'alpha', repo: 'acme', repo_registered: true, card_id: null, phase: null, why: `why ${id}`, evidence: {}, supersedes_id: null, superseded_by: [], is_superseded: false, flagged: false, flag_kinds: [] })
const page = (items: Rec[], next: string | null) => ({ items, next_cursor: next, has_more: next !== null, total_count: 3, facets: { by_category: {} } })
const trailReads = () => env.queries.filter(q => String(q.key[2]) === 'trail' && q.enabled)

describe('unit Signal Spine', () => {
  const toggle = (m: Mounted, key: string) => fire(find(section(m.render(), 'alpha'), n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === key))
  const expanded = (tree: unknown) => findAll(tree, byAttr('data-action', 'toggle-unit')).filter(h => h.node.props['aria-expanded'] === 'true').map(h => h.node.props['data-unit'])
  const stageRow = (tree: unknown, code: string) => get(tree, n => n.props['data-action'] === 'stage' && n.props['data-stage'] === code, `stage ${code}`)
  const detailQueries = () => env.queries.filter(q => (q.key as unknown[]).join('/') === 'factonio/v2/workstream/alpha' && q.enabled).length
  /** Opens `code`'s detail unless its served status already opened it. */
  const openStage = (m: Mounted, code: string) => {
    if (stageRow(m.render(), code).props['aria-expanded'] !== 'true') fire(find(m.render(), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === code))
  }
  const peekAt = (m: Mounted, code: string) => get(m.render(), n => n.props['className'] === 'fc2-sp-peek' && n.props['data-stage'] === code, `${code} detail`)

  test('a unit row opens its Signal Spine in place and never navigates; the open override survives a remount', () => {
    const storage = makeStorage()
    const m = mountRail({ storage })
    m.render()
    toggle(m, 'pr:1')
    toggle(m, 'pr:2')
    const tree = m.render()
    // This fixture serves no `activity` (an older backend): closed by default, so each open is an override.
    expect([env.navigations, expanded(tree)]).toEqual([[], ['pr:1', 'pr:2']])
    expect(storage.data['rail.disclosure']).toEqual([{ id: 'alpha\u0000pr:1', open: true, status_at_toggle: '' }, { id: 'alpha\u0000pr:2', open: true, status_at_toggle: '' }])
    // One workstream detail query for the open section, however many of its rows are open.
    expect(detailQueries()).toBe(1)
    const body = get(tree, byAttr('id', 'fc2-ub-alpha-pr_3a_1'))
    expect([body.props['data-layout'], get(section(tree, 'alpha'), n => n.props['aria-controls'] === 'fc2-ub-alpha-pr_3a_1').props['data-unit']]).toEqual([undefined, 'pr:1'])
    // Four stage rows, each named by its served label and state for screen readers: no round chip, duration or
    // repeated check cells (only the Merge Gate's served words); no stage is in trouble, so every detail is closed.
    const stages = findAll(body, byAttr('data-action', 'stage')).map(h => h.node)
    expect(stages.map(n => get(n, byAttr('role', 'img')).props['aria-label'])).toEqual(['Build passed', 'Mechanical Verification passed', 'AI Verification passed', 'Merge Gate running'])
    expect(stages.map(normText)).toEqual(['Build Passed', 'Mechanical Verification Passed', 'AI Verification Passed', 'Merge Gate Running CI Running Reviews Approved Branch Up to date'])
    expect(stages.map(n => n.props['aria-label'])).toEqual(['Build Passed', 'Mechanical Verification Passed', 'AI Verification Passed', 'Merge Gate Running'])
    expect([stages.map(n => n.props['aria-expanded']), find(body, hasCls('fc2-sp-peek'))]).toEqual([['false', 'false', 'false', 'false'], null])
    // This list serves no `retry_summary` (an older backend): the open unit's head says only its served round count.
    const head = (key: string) => get(tree, n => n.type === 'li' && n.props['data-unit'] === key)
    expect([normText(get(head('pr:1'), hasCls('fc2-rt'))), find(head('pr:2'), hasCls('fc2-rt'))]).toEqual(['Round 2', null])
    // A running or failing stage shows its live strip without a click: the CI checks that are not green.
    expect(findAll(get(body, hasCls('fc2-sp-live')), hasCls('fc2-ck')).map(h => normText(h.node))).toEqual(['e2e', 'unit 1m 15s Open the run'])
    // Remount with the same storage: still open. A second click returns to the default and deletes the entry.
    const again = mountRail({ storage })
    again.render()
    expect(expanded(again.render())).toEqual(['pr:1', 'pr:2'])
    toggle(again, 'pr:1')
    expect([expanded(again.render()), storage.data['rail.disclosure'], env.navigations]).toEqual([['pr:2'], [{ id: 'alpha\u0000pr:2', open: true, status_at_toggle: '' }], []])
  })

  test('a stage row opens its flat detail under it with its served facts; details open independently; Escape closes one', () => {
    const m = mountRail()
    m.render()
    toggle(m, 'pr:1')
    fire(find(m.render(), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === 'merge_gate'))
    let tree = m.render()
    const peek = get(tree, hasCls('fc2-sp-peek'))
    expect([stageRow(tree, 'merge_gate').props['aria-expanded'], stageRow(tree, 'merge_gate').props['aria-controls'], peek.props['id']]).toEqual(['true', 'fc2-ub-alpha-pr_3a_1-merge_gate', 'fc2-ub-alpha-pr_3a_1-merge_gate'])
    expect([normText(peek), find(peek, n => n.type === 'a')]).toEqual(['1 of 3 CI checks passed. squash Head abcdef123456', null])
    // One layout: the detail sits under its own stage row, never in a side column; its dashboard icon is on the row.
    const gateLi = get(tree, n => n.type === 'li' && n.props['data-stage'] === 'merge_gate')
    const icon = get(get(gateLi, hasCls('fc2-sp-hd')), byAttr('data-action', 'open-dashboard'))
    expect([icon.props['href'], icon.props['aria-label'], icon.props['title']]).toEqual(['/factonio?tab=work&ws=alpha&unit=pr%3A1&stage=merge_gate', 'Open Merge Gate in dashboard', 'Open Merge Gate in dashboard'])
    expect([find(tree, hasCls('fc2-u-side')), find(gateLi, hasCls('fc2-sp-peek')) !== null]).toEqual([null, true])
    // Another stage opens beside it (each its own detail); the unit's foot links the Unit, each detail its stage. Lanes
    // are named by phase (models stay in the Inspector) and earlier rounds are not repeated in the rail.
    fire(find(tree, n => n.props['data-action'] === 'stage' && n.props['data-stage'] === 'build'))
    tree = m.render()
    expect(findAll(tree, hasCls('fc2-sp-peek')).map(h => h.node.props['data-stage'])).toEqual(['build', 'merge_gate'])
    const buildPeek = () => get(m.render(), n => n.props['className'] === 'fc2-sp-peek' && n.props['data-stage'] === 'build')
    expect(normText(buildPeek())).toBe('Build Done 30s Earlier rounds, oldest first Round Build Time 1 Done 30s')
    expect(find(m.render(), hasCls('fc2-u-foot'))).toBeNull()
    const unitIcon = get(get(m.render(), hasCls('fc2-urow-sub')), byAttr('data-action', 'open-dashboard'))
    expect([unitIcon.props['href'], unitIcon.props['aria-label']]).toEqual(['/factonio?tab=work&ws=alpha&unit=pr%3A1', 'Open Land me in dashboard'])
    // Escape in an open stage closes that one detail and hands focus back to its stage row.
    const stageLi = (code: string) => get(m.render(), n => n.type === 'li' && n.props['data-stage'] === code)
    expect(keydown(stageLi('build'), 'Escape').prevented).toBe(true)
    tree = m.render()
    expect([findAll(tree, hasCls('fc2-sp-peek')).map(h => h.node.props['data-stage']), m.focused()?.startsWith('Build'), env.navigations]).toEqual([['merge_gate'], true, []])
    expect(keydown(get(tree, hasCls('fc2-u-body')), 'Enter').prevented).toBe(false)
    // Escape in the other open stage closes it too, focus on its row; in a closed stage Escape is left to the host
    // (neither prevented nor stopped), and other keys never close.
    expect(keydown(stageLi('merge_gate'), 'Enter')).toEqual({ stopped: false, prevented: false })
    expect(keydown(stageLi('merge_gate'), 'Escape')).toEqual({ stopped: true, prevented: true })
    tree = m.render()
    expect([stageRow(tree, 'merge_gate').props['aria-expanded'], find(tree, hasCls('fc2-sp-peek')), m.focused()?.startsWith('Merge Gate'), expanded(tree)]).toEqual(['false', null, true, ['pr:1']])
    expect(keydown(stageLi('merge_gate'), 'Escape')).toEqual({ stopped: false, prevented: false })
  })

  test('the Merge Gate detail says Not started only for a pending stage; a merged unit reads as settled; Checked only with a snapshot', () => {
    const NOT_STARTED = 'Not started. CI, reviews and branch freshness are checked after AI Verification.'
    const SETTLED = { state: 'pass', method: 'squash', head_sha: 'abcdef1234567890', snapshot_ms: null, stale: false, cells: [] }
    const peekOf = (o: Rec, status: string) => {
      const base = DETAIL(NOW - 30_000)
      const units = base.units.map(u => (u.key !== 'pr:1' ? u : { ...u, checks: [check('harness', 'h1', 'pass')], ...o,
        stage_flow: u.stage_flow.map(s => (s.stage === 'merge_gate' ? { ...s, status } : s)) }))
      const m = mountRail({ answers: sessionAnswers({ 'workstream/alpha': { ...base, units } }) })
      m.render()
      toggle(m, 'pr:1')
      openStage(m, 'merge_gate')
      return normText(peekAt(m, 'merge_gate'))
    }
    const cases: [Rec, string, string][] = [
      [{ state: 'merged', merge_gate: null }, 'pass', 'Merged. The Merge Gate settled when this change landed.'],
      [{ state: 'merged', merge_gate: null }, 'pending', 'Merged. The Merge Gate settled when this change landed.'],
      [{ state: 'done', merge_gate: null }, 'pass', 'Merge Gate passed.'],
      [{ state: 'attention', merge_gate: null }, 'fail', 'Merge Gate rejected.'],
      [{ merge_gate: null }, 'pending', NOT_STARTED],
      [{ state: 'merged', merge_gate: SETTLED }, 'pass', 'Merged. The Merge Gate settled when this change landed. squash Head abcdef123456'],
      [{ state: 'merged', merge_gate: { ...SETTLED, snapshot_ms: NOW - 120_000 } }, 'pass', 'squash Head abcdef123456 Checked '],
    ]
    for (const [o, status, want] of cases) {
      const text = peekOf(o, status)
      expect([o, status, text.includes(want), text.includes('Not started') === (want === NOT_STARTED)]).toEqual([o, status, true, true])
    }
    expect(peekOf({ state: 'merged', merge_gate: SETTLED }, 'pass')).not.toContain('Checked')
    // The settled sentence stands in only for an empty settled gate; stored cells render under the stage row.
    const CELLS = [{ key: 'ci', label: 'CI', value: '3 of 3', state: 'pass' }]
    const withCells = peekOf({ state: 'merged', merge_gate: { ...SETTLED, cells: CELLS, snapshot_ms: NOW - 120_000 } }, 'pass')
    expect(withCells).toBe('squash Head abcdef123456 Checked 2m ago')
  })

  test('need line: an item the stack holds has no line in the unit (one hold per screen), stray unit actions stay; Action in dashboard otherwise; foot', () => {
    const COUNTERSIGN = { ...LAND, kind: 'countersign', label: 'Countersign', confirmation: 'confirm', endpoint: '/countersign', accepts_idempotency_key: false, inputs: [{ name: 'reason', label: 'Reason', type: 'multiline', required: true, max_length: 500 }] }
    const rejected = item('rej:2', 'review_rejection', true, { unit_key: 'pr:2', sentence: 'Code Check rejected round 1.', actions: [COUNTERSIGN] })
    const list = { ...WORKSTREAMS, workstreams: WORKSTREAMS.workstreams.map(w => (w.workstream !== 'alpha' ? w : { ...w, units: w.units.map(u => (u.key === 'pr:2' ? { ...u, need: { item_id: 'rej:2', kind: 'review_rejection' } } : u)) })) }
    const PUBLISH_UNIT = { ...LAND, kind: 'publish_change', label: 'Publish change', endpoint: '/changes/publish', pins: { expected_digest: '0123abcd99' }, accepts_idempotency_key: false }
    const base = DETAIL(NOW - 30_000)
    const detail = { ...base, units: base.units.map(u => (u.key === 'pr:1' ? { ...u, actions: [LAND, PUBLISH_UNIT, { ...PUBLISH_UNIT, kind: 'countersign', enabled: false }] } : u)) }
    const m = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: list, [`inbox/session/${S}`]: { ...SESSION_INBOX, items: [...SESSION_INBOX.items, rejected] }, 'workstream/alpha': detail }) })
    Object.assign(detail.units[1] ?? {}, { need: { item_id: 'rej:2', kind: 'review_rejection' } })
    m.render()
    toggle(m, 'pr:1')
    toggle(m, 'pr:2')
    let tree = m.render()
    const body = (key: string) => get(m.render(), byAttr('id', `fc2-ub-alpha-${key.replace(':', '_3a_')}`))
    // The stack holds both items: no pointer row in either unit, so the sidebar shows the one Land hold (in the stack).
    expect([find(body('pr:1'), hasCls('fc2-u-pointer')), find(body('pr:2'), hasCls('fc2-u-pointer')), find(tree, byAttr('data-action', 'jump-to-need'))]).toEqual([null, null, null])
    const holds = (t: unknown) => findAll(t, hasCls('fc2-hold')).map(h => h.node.props['aria-label'])
    expect([holds(tree), holds(get(tree, hasCls('fc2-needs'))), find(body('pr:2'), hasCls('fc2-u-need')), find(body('pr:2'), byAttr('name', 'reason'))])
      .toEqual([['Land #41: Item land:1', 'Publish change: Land me'], ['Land #41: Item land:1'], null, null])
    // The unit's enabled Publish the item does not serve stays inline; never the disabled Countersign, never a link out.
    const strip = get(body('pr:1'), hasCls('fc2-u-need'))
    expect([findAll(strip, hasCls('fc2-act')).map(h => h.node.props['data-kind']), find(strip, n => n.type === 'a')]).toEqual([['publish_change'], null])
    // A need the scope's inbox does not hold: one `Action in dashboard ↗` line to its gate (the unit's own actions inline).
    serve(sessionAnswers({ [`workstreams/session/${S}`]: list, [`inbox/session/${S}`]: { ...SESSION_INBOX, items: [] }, 'workstream/alpha': detail }))
    const away = get(body('pr:2'), hasCls('fc2-u-pointer'))
    expect([normText(away), get(away, n => n.type === 'a').props['href']]).toEqual(['Action in dashboard ↗', '/factonio?tab=work&item=rej%3A2'])
    serve(sessionAnswers({ [`workstreams/session/${S}`]: list, [`inbox/session/${S}`]: { ...SESSION_INBOX, items: [...SESSION_INBOX.items, rejected] }, 'workstream/alpha': detail }))
    tree = m.render()
    // No foot: the unit's dashboard icon is on line 2 (beside the change), head and method in the Merge Gate detail.
    expect(find(get(tree, byAttr('id', 'fc2-ub-alpha-pr_3a_1')), n => n.props['className'] === 'fc2-u-foot' || n.props['data-action'] === 'open-dashboard' && n.props['href'] === '/factonio?tab=work&ws=alpha&unit=pr%3A1')).toBeNull()
    // Without a served need the spine has no strip; the running AI stage shows its lanes named by served phase, in one
    // grid: the running lane's word and live clock, the decided lane's verdict and frozen time (no model names).
    serve(sessionAnswers({ 'workstream/alpha': detail }))
    tree = m.render()
    expect(find(get(tree, byAttr('id', 'fc2-ub-alpha-pr_3a_2')), hasCls('fc2-u-need'))).toBeNull()
    const ai = get(get(tree, byAttr('id', 'fc2-ub-alpha-pr_3a_2')), n => n.props['data-stage'] === 'ai_verification' && n.type === 'li')
    const lanes = get(ai, hasCls('fc2-lanes'))
    expect(normText(lanes)).toMatch(/^Code Check Running 1m \d+s Behavior Check Pass 30s$/)
    // The running lane spins (decorative: its visible word names the state); the decided lane does not.
    expect([findAll(lanes, byAttr('data-glyph', 'spinner')).map(h => h.node.props['aria-hidden']), findAll(lanes, byAttr('data-glyph', 'run')).length]).toEqual([['true'], 0])
  })

  test('served Refresh gate (Merge Gate) runs in place; Re-check panel stays in the Inspector (never in the rail); nothing navigates', async () => {
    const none = { enabled: true, disabled_reason: null, method: 'POST', inputs: [], confirmation: 'none', accepts_idempotency_key: false }
    const REFRESH = { ...none, kind: 'refresh_gate', label: 'Refresh gate', consequence_label: 'Re-reads the CI and review state of change 41 from the forge.', endpoint: '/changes/acme/41/refresh-gate', pins: { expected_head_sha: 'abcdef1234567890', workstream: 'alpha' } }
    const RECHECK = { ...none, kind: 'recheck_panel', label: 'Re-check panel', consequence_label: 'Re-aggregates the verification panel.', endpoint: '/panels/evaluate', pins: { panel_id: 'vp_0123abcd', workstream: 'alpha' } }
    const base = DETAIL(NOW)
    const detail = { ...base, units: base.units.map(u => (u.key === 'pr:1' ? { ...u, actions: [REFRESH, RECHECK] } : u)) }
    const m = mountRail({ answers: sessionAnswers({ 'workstream/alpha': detail }), rest: () => ({ ok: true }) })
    m.render()
    toggle(m, 'pr:1')
    // The Merge Gate detail carries Refresh gate; the need strip never repeats stage actions.
    openStage(m, 'merge_gate')
    expect([findAll(peekAt(m, 'merge_gate'), hasCls('fc2-act')).map(h => h.node.props['data-kind']), find(m.render(), hasCls('fc2-u-need'))]).toEqual([['refresh_gate'], null])
    fire(find(peekAt(m, 'merge_gate'), byAttr('data-action', 'run')))
    await tick()
    openStage(m, 'ai_verification')
    expect([findAll(m.render(), byAttr('data-kind', 'recheck_panel')), normText(m.render()).includes('Re-check panel')]).toEqual([[], false])
    expect(m.posts()).toEqual([
      { path: '/changes/acme/41/refresh-gate', opts: { method: 'POST', body: { expected_head_sha: 'abcdef1234567890', workstream: 'alpha', confirmed: true } } },
    ])
    expect([env.navigations, m.client.invalidated.includes('factonio/v2')]).toEqual([[], true])
  })

  test('an open unit has no Decisions of its own at 320px and 600px, and reads no unit Ledger rows', () => {
    for (const width of [320, 600]) {
      const m = mountRail({ width })
      m.render()
      toggle(m, 'pr:1')
      const body = get(m.render(), byAttr('id', 'fc2-ub-alpha-pr_3a_1'))
      expect([width, find(body, hasCls('fc2-u-dec')), find(body, byAttr('data-note', 'decisions')), normText(body).includes('Decisions'), trailReads()]).toEqual([width, null, null, false, []])
    }
  })

  test('merged and done rows lead with a Completed dot; every row\'s line 2 carries its served badge word; no merge icon', () => {
    const extra = [unit('m7', 'merged'), unit('d7', 'done', 'Done one', { badge: 'Done', status_line: 'Done' }), unit('q7', 'queued')]
    const list = { ...WORKSTREAMS, workstreams: WORKSTREAMS.workstreams.map(w => (w.workstream === 'alpha' ? { ...w, units: [...w.units, ...extra] } : w)) }
    const merged = DETAIL(NOW, { units: DETAIL(NOW).units.map(u => (u.key === 'pr:1' ? { ...u, state: 'merged', need: null } : u)) })
    const m = mountRail({ width: 320, answers: sessionAnswers({ [`workstreams/session/${S}`]: list, 'workstream/alpha': merged }) })
    const alpha = section(m.render(), 'alpha')
    const row = (key: string) => get(alpha, n => n.props['data-unit'] === key && n.props['data-action'] === 'toggle-unit')
    const dot = (key: string) => findAll(get(row(key), hasCls('fc2-urow-title')), byAttr('aria-label', 'Completed')).map(h => [h.node.props['data-glyph'], h.node.props['role']])
    expect(['m7', 'd7', 'q7', 'pr:1', 'pr:2'].map(dot)).toEqual([[['dot', 'img']], [['dot', 'img']], [], [], []])
    expect(get(get(row('m7'), hasCls('fc2-urow-title')), hasCls('fc2-spine-step')).props['data-tone']).toBe('ok')
    // The toggle is the title (and a running spinner or Needs you); the served word sits on line 2 of every row.
    const line2 = (key: string) => get(get(alpha, n => n.type === 'li' && n.props['data-unit'] === key), hasCls('fc2-urow-sub'))
    expect(['m7', 'd7', 'q7'].map(k => [normText(row(k)), normText(get(line2(k), hasCls('fc2-urow-badge')))])).toEqual([['Unit m7', 'Merged'], ['Done one', 'Done'], ['Unit q7', 'Queued']])
    expect(find(alpha, byAttr('data-glyph', 'merge'))).toBe(null)
    // Every row's line 2 ends in its dashboard icon (a closed one too); no foot when open, no merge icon.
    expect(['m7', 'd7', 'q7'].map(k => get(line2(k), byAttr('data-action', 'open-dashboard')).props['aria-label'])).toEqual(['Open Unit m7 in dashboard', 'Open Done one in dashboard', 'Open Unit q7 in dashboard'])
    toggle(m, 'pr:1')
    expect([find(m.render(), hasCls('fc2-u-foot')), find(m.render(), byAttr('data-glyph', 'merge'))]).toEqual([null, null])
    expect([STYLES.includes('.fc2-dots'), STYLES.includes('.fc2-u-dec')]).toEqual([false, false])
  })

  test('without a served receipt the Harness row is one glyph and passed/total: fail, else running, else warn, else waiting, else passed', () => {
    const cell = (states: string[]) => {
      const checks = states.map((s, i) => check('harness', `h${i}`, s))
      const answers = sessionAnswers({ 'workstream/alpha': DETAIL(NOW, { units: DETAIL(NOW).units.map(u => (u.key === 'pr:1' ? { ...u, checks } : u)) }) })
      const m = mountRail({ width: 600, answers })
      m.render()
      toggle(m, 'pr:1')
      openStage(m, 'mechanical_verification')
      const row = find(peekAt(m, 'mechanical_verification'), n => n.type === 'li' && n.props['data-name'] === 'Harness')
      return row === null ? ['', ''] : [normText(row.node), findAll(row.node, byAttr('role', 'img')).map(h => h.node.props['aria-label']).join('|')]
    }
    expect(cell(['pass', 'warn', 'pending', 'running', 'fail'])).toEqual(['Harness 1/5 —', 'Harness rejected'])
    expect(cell(['pass', 'warn', 'pending', 'running'])).toEqual(['Harness 1/4 —', 'Harness running'])
    expect(cell(['pass', 'pending', 'warn'])).toEqual(['Harness 1/3 —', 'Harness needs attention'])
    expect(cell(['skipped', 'pending', 'pass'])).toEqual(['Harness 1/3 —', 'Harness waiting'])
    expect(cell(['pass', 'skipped'])).toEqual(['Harness 1/2 —', 'Harness passed'])
    expect(cell(Array<string>(25).fill('pass'))).toEqual(['Harness 25/25 —', 'Harness passed'])
    expect(cell([])).toEqual(['', ''])
  })

  test('a stage override survives a remount and holds only while its served status does; a fail or warn stage opens by default', () => {
    const U1 = 'alpha\u0000pr:1'
    const storage = makeStorage({ 'rail.disclosure': [{ id: U1, open: true, status_at_toggle: '' }] })
    const peeks = (mm: Mounted) => findAll(mm.render(), hasCls('fc2-sp-peek')).map(h => h.node.props['data-stage'])
    const m = mountRail({ storage })
    expect(peeks(m)).toEqual([])
    openStage(m, 'ai_verification')
    expect(storage.data['rail.disclosure']).toEqual([{ id: U1, open: true, status_at_toggle: '' }, { id: `${U1}\u0000ai_verification`, open: true, status_at_toggle: 'pass' }])
    expect(peeks(mountRail({ storage }))).toEqual(['ai_verification'])
    // Served AI Verification turns `fail`: the `pass` entry no longer applies (fail opens by default) and is deleted.
    const failing = (status: string) => sessionAnswers({ 'workstream/alpha': DETAIL(NOW, { units: DETAIL(NOW).units.map(u => (u.key !== 'pr:1' ? u
      : { ...u, stage_flow: u.stage_flow.map(f => (f.stage === 'ai_verification' ? { ...f, status } : f)) })) }) })
    const f = mountRail({ storage, answers: failing('fail') })
    expect(peeks(f)).toEqual(['ai_verification'])
    f.render()
    expect(storage.data['rail.disclosure']).toEqual([{ id: U1, open: true, status_at_toggle: '' }])
    // Closed while failing: held at `fail`; a served `warn` drops it and the stage opens again.
    fire(find(f.render(), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === 'ai_verification'))
    expect([peeks(f), (storage.data['rail.disclosure'] as unknown[]).at(-1)]).toEqual([[], { id: `${U1}\u0000ai_verification`, open: false, status_at_toggle: 'fail' }])
    expect(peeks(mountRail({ storage, answers: failing('fail') }))).toEqual([])
    expect(peeks(mountRail({ storage, answers: failing('warn') }))).toEqual(['ai_verification'])
    // A defensive guard, not recency: only well-formed entries (one per id) are read, at most 500.
    const junk = [...Array.from({ length: 600 }, (_, i) => ({ id: `w\u0000u${i}`, open: true, status_at_toggle: 'x' })), { id: '', open: true, status_at_toggle: '' },
      { id: 'alpha\u0000pr:2', open: 'yes', status_at_toggle: '' }, 'x', [U1, true], { id: U1, open: true, status_at_toggle: '' }]
    const stored = makeStorage({ 'rail.disclosure': junk })
    const g = mountRail({ storage: stored })
    expect(expanded(g.render())).toEqual(['pr:1'])
    toggle(g, 'pr:2')
    const kept = stored.data['rail.disclosure'] as { id: string }[]
    expect([kept.length, kept.at(-2)?.id, kept.at(-1)?.id]).toEqual([500, U1, 'alpha\u0000pr:2'])
    expect(mountRail({ storage: makeStorage({ 'rail.disclosure': 'alpha' }) }).render()).toBeTruthy()
  })

  test('every open workstream (all units closed, or none yet) has a closed Decisions: opening reads GET /v2/trail?workstream=&preset=human&limit=5, newest 5 and All in Ledger', async () => {
    const delta = ws('delta', 'in_progress', [], { planned_units: null })
    const rows6 = ['d6', 'd5', 'd4', 'd3', 'd2', 'd1'].map(id => row(id, `Decided ${id}`))
    const list = { ...WORKSTREAMS, workstreams: [WORKSTREAMS.workstreams[0], delta] }
    const m = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: list, 'trail/workstream/alpha': page(rows6, 'cur'), 'trail/workstream/delta': page([], null) }) })
    for (const [id, shown] of [['alpha', ['d6', 'd5', 'd4', 'd3', 'd2']], ['delta', []]] as const) {
      const dec = () => get(section(m.render(), id), hasCls('fc2-rws-dec'))
      const buttons = findAll(section(m.render(), id), n => n.type === 'button' && normText(n) === 'Decisions')
      expect([id, buttons.length, get(dec(), hasCls('fc2-disc-btn')).props['aria-expanded'], trailReads().filter(q => q.key[4] === id)]).toEqual([id, 1, 'false', []])
      fire(find(dec(), hasCls('fc2-disc-btn')))
      m.render()
      const reads = trailReads().filter(q => q.key[4] === id)
      expect(reads.map(q => (q.key as unknown[]).join('/'))).toEqual([`factonio/v2/trail/workstream/${id}`])
      await reads[0]?.fn?.({} as never)
      expect(m.rests.at(-1)?.path).toBe(`/v2/trail?limit=5&preset=human&workstream=${id}`)
      expect(findAll(dec(), hasCls('fc2-decision')).map(h => h.node.props['data-id'])).toEqual([...shown])
      const link = get(dec(), n => n.type === 'a')
      expect([normText(link), link.props['href']]).toEqual(['All in Ledger ↗', `/factonio?tab=ledger&workstream=${id}`])
      fire(find(dec(), n => n.type === 'a'))
      expect(env.navigations.at(-1)).toBe(`/factonio?tab=ledger&workstream=${id}`)
    }
    expect(normText(get(section(m.render(), 'delta'), hasCls('fc2-rws-dec')))).toContain('No one has had to decide anything in this workstream yet.')
  })

  test('Show unit (Being handled or Needs you) opens that unit\'s Signal Spine in place: lists and opens its workstream, scrolls and focuses the row (merged units included)', async () => {
    const handled = [item('fyi:9', 'review_rejection', false, { workstream: 'gamma', unit_key: 'm4', title: 'Gamma gate' }), item('fyi:8', 'review_rejection', false, { workstream: 'beta', unit_key: 'm2', title: 'Beta gate' })]
    const storage = makeStorage()
    const m = mountRail({ width: 320, storage, answers: cockpit({ [`inbox/session/${S}`]: { ...COCKPIT_INBOX, items: [...COCKPIT_INBOX.items, ...handled] } }) })
    let tree = m.render()
    expect(wsIds(tree)).toEqual(['alpha', 'beta'])
    const showFrom = (id: string) => {
      const box = () => get(m.render(), hasCls('fc2-handled'))
      if (get(box(), hasCls('fc2-disc-btn')).props['aria-expanded'] !== 'true') fire(find(box(), hasCls('fc2-disc-btn')))
      if (find(get(box(), byAttr('data-id', id)), byAttr('data-action', 'show-unit')) === null) fire(find(get(box(), byAttr('data-id', id)), byAttr('data-action', 'toggle-item')))
      fire(find(get(box(), byAttr('data-id', id)), byAttr('data-action', 'show-unit')))
    }
    showFrom('fyi:9')
    m.render()
    await settle()
    tree = m.render()
    // gamma (done: filtered out by Active, closed by default) is listed and opened; its unit's spine is open in place.
    expect([wsIds(tree), get(section(tree, 'gamma'), byAttr('data-action', 'toggle-ws')).props['aria-expanded'], expanded(section(tree, 'gamma'))]).toEqual([['alpha', 'beta', 'gamma'], 'true', ['m4']])
    // Both opens are overrides at their served status (done gamma; a unit without served activity), kept like a click.
    expect([storage.data['rail.disclosure'], m.focusLog.at(-1), env.scrolls.at(-1), env.navigations])
      .toEqual([[{ id: 'gamma', open: true, status_at_toggle: 'done' }, { id: 'gamma\u0000m4', open: true, status_at_toggle: '' }], 'Unit m4', 'Unit m4', []])
    expect(env.queries.filter(q => String(q.key[2]) === 'workstream' && q.enabled).map(q => q.key[3])).toEqual(['gamma'])
    // A merged unit is listed inline (no fold): it opens and takes focus directly.
    showFrom('fyi:8')
    m.render()
    await settle()
    tree = m.render()
    expect([find(section(tree, 'beta'), byAttr('data-action', 'fold-merged')), expanded(section(tree, 'beta')), m.focusLog.at(-1)]).toEqual([null, ['m2'], 'Unit m2'])
    // Needs you items that name a unit offer it too.
    fire(find(stackItem(m.render(), 'land:1'), byAttr('data-action', 'toggle-item')))
    fire(find(stackItem(m.render(), 'land:1'), byAttr('data-action', 'show-unit')))
    m.render()
    await settle()
    expect([expanded(section(m.render(), 'alpha')), m.focusLog.at(-1)?.startsWith('Land me'), env.navigations]).toEqual([['pr:1'], true, []])
  })

  test('an opened Mechanical Verification or Merge Gate detail lists the failing checks past the live strip\'s three, with their run links', async () => {
    const fails = (group: string) => [1, 2, 3, 4, 5].map(n => check(group, `${group}${n}`, 'fail', { url: `https://ci.example/${group}/${n}`, duration_seconds: n }))
    const flow = [stage('build', 'Build', 'pass', 0, 1), stage('mechanical_verification', 'Mechanical Verification', 'fail', 1, 2), stage('ai_verification', 'AI Verification', 'pass', 2, 3), stage('merge_gate', 'Merge Gate', 'fail', 3, 4)]
    const base = DETAIL(NOW)
    const detail = { ...base, units: base.units.map(u => (u.key === 'pr:1' ? { ...u, checks: [...fails('harness'), ...fails('ci')], stage_flow: flow } : u)) }
    for (const [code, group] of [['mechanical_verification', 'harness'], ['merge_gate', 'ci']] as const) {
      const opened: string[] = []
      const m = mountRail({ answers: sessionAnswers({ 'workstream/alpha': detail }), ctx: { os: { openExternal: async (u: string) => { opened.push(u); return true } } } })
      m.render()
      toggle(m, 'pr:1')
      // Both stages are served `fail`: their details are open by default.
      const tree = m.render()
      const names = (n: unknown) => findAll(n, hasCls('fc2-ck')).map(h => h.node.props['data-name'])
      const li = get(tree, n => n.type === 'li' && n.props['data-stage'] === code)
      const peek = get(li, hasCls('fc2-sp-peek'))
      if (code === 'merge_gate') {
        // The Merge Gate keeps its strip open: the first three, then the rest in its detail.
        const live = get(li, hasCls('fc2-sp-live'))
        expect([code, names(live), normText(live)]).toEqual([code, [1, 2, 3].map(n => `${group}${n}`), expect.stringContaining('and 2 more in the Inspector')])
        expect([code, names(peek)]).toEqual([code, [`${group}4`, `${group}5`]])
      } else {
        // An open Mechanical Verification carries its rows in its detail: every failing check, once.
        expect([code, find(li, hasCls('fc2-sp-live')), names(peek)]).toEqual([code, null, [1, 2, 3, 4, 5].map(n => `${group}${n}`)])
      }
      const fifth = get(peek, n => n.props['data-name'] === `${group}5`)
      expect(normText(fifth)).toBe(`${group}5 5s Open the run`)
      fire(find(fifth, byAttr('data-action', 'open-run')))
      await tick()
      expect(opened).toEqual([`https://ci.example/${group}/5`])
    }
  })

  test('rollout skew: an older backend without the newer additive fields renders every row, spine and stage detail without crashing', () => {
    const drop = (o: Rec, keys: string[]) => Object.fromEntries(Object.entries(o).filter(([k]) => !keys.includes(k)))
    const RAIL = ['status_line', 'active_seconds', 'live_anchors_ms', 'need']
    const SUMMARY = ['badge', 'tone', 'change', 'featured_stage', ...RAIL]
    const legacyList = { ...WORKSTREAMS, workstreams: WORKSTREAMS.workstreams.map(w => drop({ ...w, units: w.units.map(u => drop(u, SUMMARY)) }, ['needs', 'audit_count'])) }
    const base = DETAIL(NOW)
    const legacyUnit = (u: Rec) => ({
      ...drop(u, [...SUMMARY, 'fast_path', 'retry']),
      checks: (u['checks'] as Rec[]).map(c => drop(c, ['duration_seconds'])),
      merge_gate: u['merge_gate'] === null ? null : { ...(u['merge_gate'] as Rec), cells: ((u['merge_gate'] as Rec)['cells'] as Rec[]).map(c => drop(c, ['value'])) },
    })
    const legacyDetail = { ...drop(base, ['framing_cards', 'audit_count']), units: base.units.map(u => legacyUnit(u as Rec)) }
    const answers = sessionAnswers({ 'meta/taxonomy': drop(TAXONOMY, ['card_phases']), [`workstreams/session/${S}`]: legacyList, 'workstream/alpha': legacyDetail })
    // A backend without only the rail fields: line 2 still says the served badge word, no timer, no need cue.
    const railless = { ...WORKSTREAMS, workstreams: WORKSTREAMS.workstreams.map(w => ({ ...w, units: w.units.map(u => drop(u, RAIL)) })) }
    const before = section(mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: railless }) }).render(), 'alpha')
    const rowAndLine = (k: string) => [normText(get(before, n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === k)), normText(get(get(before, n => n.type === 'li' && n.props['data-unit'] === k), hasCls('fc2-urow-sub')))]
    expect(['pr:1', 'pr:2'].map(rowAndLine)).toEqual([['Land me', 'Waiting on CI #41'], ['Busy one', 'Running']])
    for (const width of [320, 600]) {
      const m = mountRail({ width, answers })
      expect(rows(section(m.render(), 'alpha'))).toEqual(['pr:1', 'pr:2'])
      toggle(m, 'pr:1')
      toggle(m, 'pr:2')
      for (const key of ['pr:1', 'pr:2']) for (const code of ['build', 'mechanical_verification', 'ai_verification', 'merge_gate']) {
        fire(find(get(m.render(), byAttr('id', `fc2-ub-alpha-${key.replace(':', '_3a_')}`)), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === code))
        const text = normText(m.render())
        expect([width, key, code, /undefined|NaN|\[object/.test(text)]).toEqual([width, key, code, false])
      }
      // Absent additive fields render nothing: no badge word, no change number, no retry chip, no cell words.
      const tree = m.render()
      expect(normText(get(section(tree, 'alpha'), n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === 'pr:1'))).toBe('Land me')
      expect(normText(stageRow(tree, 'merge_gate'))).toBe('Merge Gate Running CI Reviews Branch')
    }
  })

  test('distinct unit keys keep distinct disclosure ids; a completed Build card is Done, not Waiting; a formal-only Mechanical Verification failure is shown', () => {
    const base = DETAIL(NOW)
    const [land] = base.units as Rec[]
    const flow = [stage('build', 'Build', 'pass', 0, 1), stage('mechanical_verification', 'Mechanical Verification', 'fail', 1, 2), stage('ai_verification', 'AI Verification', 'pending'), stage('merge_gate', 'Merge Gate', 'pending')]
    const keys = ['local:feat/x', 'local:feat-x']
    const list = { ...WORKSTREAMS, workstreams: [ws('alpha', 'needs_you', keys.map(k => unit(k, 'gate_wait', k)))] }
    const units = keys.map(key => ({ ...land, key, title: key, checks: [check('formal', 'Formal Check', 'fail')], stage_flow: flow }))
    const m = mountRail({ width: 320, answers: sessionAnswers({ [`workstreams/session/${S}`]: list, 'workstream/alpha': { ...base, units } }) })
    m.render()
    for (const key of keys) toggle(m, key)
    let tree = m.render()
    const controls = findAll(tree, byAttr('data-action', 'toggle-unit')).map(h => h.node.props['aria-controls'] as string)
    const bodies = findAll(tree, hasCls('fc2-u-body')).map(h => h.node.props['id'])
    expect([new Set(controls).size, bodies]).toEqual([2, controls])
    const body = (key: string) => get(m.render(), byAttr('data-unit', key))
    fire(find(body(keys[0] ?? ''), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === 'build'))
    fire(find(body(keys[1] ?? ''), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === 'build'))
    tree = m.render()
    const peeks = findAll(tree, n => n.props['className'] === 'fc2-sp-peek' && n.props['data-stage'] === 'build').map(h => h.node.props['id'])
    expect([new Set(peeks).size, peeks.every((id, i) => id === `${controls[i] ?? ''}-build`)]).toEqual([2, true])
    // b2 is a finished Build card with no verdict: Done in words beside a done dot.
    const lane = get(tree, byAttr('data-id', 'b2'))
    expect([normText(get(lane, hasCls('fc2-ln-word'))), get(lane, byAttr('data-glyph', 'dot')).props['aria-hidden']]).toEqual(['Done', 'true'])
    // No harness rows but a failed Formal outcome (a failed pin checkout): shown (open by default), never "Not started".
    const opened = body(keys[0] ?? '')
    expect(normText(get(opened, n => n.props['className'] === 'fc2-sp-peek' && n.props['data-stage'] === 'mechanical_verification'))).not.toContain('Not started')
    expect(findAll(opened, hasCls('fc2-ck')).map(h => h.node.props['data-name'])).toEqual(['Formal Check'])
    expect(normText(get(opened, n => n.props['className'] === 'fc2-sp-peek' && n.props['data-stage'] === 'mechanical_verification'))).toContain('Formal Check Rejected')
  })

  test('a detail payload without units renders its rows and an open unit calmly instead of throwing', () => {
    const m = mountRail({ answers: sessionAnswers({ 'workstream/alpha': DETAIL(NOW, { units: null }) }) })
    expect(rows(section(m.render(), 'alpha'))).toEqual(['pr:1', 'pr:2'])
    toggle(m, 'pr:1')
    expect(normText(section(m.render(), 'alpha'))).toContain('That unit is not in this workstream.')
  })

  test('older gateway (no framing_steps): the live Define row ticks, the design need points at the stack; closed units read no detail', async () => {
    const anchor = NOW - 65_000
    const ACTIVE = { phase: 'define', label: 'Define', vendor: 'acme', model_short: 'opus', active_seconds: 10, anchor_epoch_ms: anchor }
    const framing = ws('alpha', 'in_progress', [], { framing: { define: 'running', design: null }, planned_units: null, framing_active: ACTIVE, framing_need: null })
    const running = ws('beta', 'in_progress', [unit('pr:7', 'running', 'Live one', { status_line: 'Build · opus', active_seconds: 5, live_anchors_ms: [anchor] })])
    const list = { ...WORKSTREAMS, workstreams: [framing, running] }
    const m = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: list }) })
    let tree = m.render()
    const live = get(section(tree, 'alpha'), byAttr('aria-label', 'Framing in progress'))
    expect(findAll(live, n => n.type === 'li').map(h => normText(h.node))).toEqual(['Define acme · opus 1m 15s'])
    expect(get(live, byAttr('data-glyph', 'spinner')).props['aria-label']).toBe('Running')
    expect(normText(section(tree, 'alpha'))).not.toContain('No delivery units yet.')
    expect(normText(get(section(tree, 'beta'), byAttr('data-unit', 'pr:7')))).toBe('Live one 1m 10s Running')
    // Served unavailable execution time (null seconds, no anchor): both running rows show no clock, never a `0s`.
    const unknown = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: { ...list, workstreams: [{ ...framing, framing_active: { ...ACTIVE, active_seconds: null, anchor_epoch_ms: null } },
      ws('beta', 'in_progress', [unit('pr:7', 'running', 'Live one', { status_line: 'Build · opus', active_seconds: null, live_anchors_ms: [] })])] } }) }).render()
    expect([normText(get(section(unknown, 'alpha'), byAttr('aria-label', 'Framing in progress'))), normText(get(section(unknown, 'beta'), byAttr('data-unit', 'pr:7')))])
      .toEqual(['Define acme · opus', 'Live one Running'])
    // REST log: every enabled read runs, and none is a workstream detail (live timers and framing included).
    for (const q of env.queries.filter(r => r.enabled)) {
      try { await q.fn?.({} as never) } catch { /* a stub answer is enough */ }
    }
    expect([m.rests.map(r => r.path).filter(p => /^\/v2\/workstreams\/[^?]/.test(p)), env.queries.filter(q => String(q.key[2]) === 'workstream' && q.enabled)]).toEqual([[], []])
    // A design awaiting approval whose item sits in the stack: no line here, never a second control (it acts there).
    const awaiting = ws('alpha', 'needs_you', [], { framing: { define: 'done', design: 'awaiting' }, framing_need: { item_id: 'design:a', kind: 'approve_design' } })
    const box = { ...SESSION_INBOX, items: [item('design:a', 'approve_design', true, { unit_key: null, sentence: 'The design waits for you.', actions: [APPROVE, REVISE] })] }
    const d = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: { ...list, workstreams: [awaiting] }, [`inbox/session/${S}`]: box }) })
    const alpha = section(d.render(), 'alpha')
    expect([find(alpha, hasCls('fc2-u-pointer')), find(alpha, hasCls('fc2-rws-need')), find(alpha, hasCls('fc2-u-need')), find(alpha, byAttr('data-action', 'open-confirm'))]).toEqual([null, null, null, null])
    expect(normText(alpha)).toContain('Units appear when the design is approved.')
    // A need whose item the inbox in scope lacks: its served kind and the one way out (↗).
    tree = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: { ...list, workstreams: [{ ...awaiting, framing_need: { item_id: 'design:x', kind: 'approve_design' } }] } }) }).render()
    const far = get(section(tree, 'alpha'), hasCls('fc2-rws-need'))
    expect([normText(far), get(far, n => n.type === 'a').props['href']]).toEqual(['Approve design Action in dashboard ↗', '/factonio?tab=work&item=design%3Ax'])
    tree = mountRail({ answers: sessionAnswers({ [`workstreams/session/${S}`]: { ...list, workstreams: [{ ...framing, framing: { define: 'done', design: null }, framing_active: null }] } }) }).render()
    expect(normText(section(tree, 'alpha'))).toContain('No delivery units yet.')
  })
})

describe('Define and Design rows', () => {
  const STEP = (phase: string, label: string, status: string, o: Rec = {}) => ({
    phase, label, status, card_count: 0, latest: null, wall_seconds: null, started_ms: null, ended_ms: null, need: null, arena_count: 0, ...o,
  })
  const anchor = NOW - 65_000
  const LATEST = { card_id: 't_d1', title: '[define] Spec', status: 'running', vendor: 'anthropic', model_short: 'opus', active_seconds: 10, anchor_epoch_ms: anchor }
  const RUNNING = [STEP('define', 'Define', 'running', { card_count: 2, latest: LATEST, arena_count: 1 }), STEP('design', 'Design', 'pending')]
  const framed = (steps: Rec[], o: Rec = {}) => ws('alpha', 'in_progress', [], { framing: { define: 'running', design: null }, planned_units: null, framing_steps: steps, framing_active: null, framing_need: null, ...o })
  const answers = (w: Rec, o: Answers = {}) => sessionAnswers({ [`workstreams/session/${S}`]: { ...WORKSTREAMS, workstreams: [w] }, ...o })
  const spine = (tree: unknown) => get(section(tree, 'alpha'), byAttr('aria-label', 'Define and Design, oldest to newest'))
  const isRow = (phase: string) => (n: { props: Rec }) => n.props['data-action'] === 'framing-step' && n.props['data-stage'] === phase
  const stepRow = (tree: unknown, phase: string) => get(spine(tree), isRow(phase), `row ${phase}`)
  const toggle = (tree: unknown, phase: string) => fire(find(spine(tree), isRow(phase)))
  const detailReads = () => env.queries.filter(q => (q.key as unknown[]).join('/') === 'factonio/v2/workstream/alpha' && q.enabled).length

  test('every served status has its glyph, tone and word (the shared framingStepView); queued and skipped rows are quiet', () => {
    const want: [string, string, string, string][] = [
      ['pending', 'ring', 'muted', 'queued'], ['running', 'spinner', 'info', 'running'], ['pass', 'dot', 'ok', 'done'],
      ['awaiting', 'half', 'warn', 'awaiting your approval'], ['warn', 'dia', 'warn', 'needs attention'], ['fail', 'x', 'bad', 'blocked'], ['skipped', 'dash', 'muted', 'skipped'],
    ]
    for (const [status, glyph, tone, word] of want) {
      const tree = mountRail({ answers: answers(framed([STEP('define', 'Define', status), STEP('design', 'Design', 'pending')])) }).render()
      const li = get(spine(tree), n => n.type === 'li' && n.props['data-stage'] === 'define')
      const g = get(li, n => n.props['data-glyph'] !== undefined)
      expect([li.props['className'], li.props['data-status'], g.props['data-glyph'], get(li, hasCls('fc2-spine-step')).props['data-tone'], g.props['aria-label'], normText(get(li, hasCls('fc2-sp-word')))])
        .toEqual(['fc2-sp-stage', status, glyph, tone, `Define ${word}`, word.charAt(0).toUpperCase() + word.slice(1)])
    }
    expect(stepWord('awaiting')).toBe('Awaiting your approval')
    expect(STYLES).toContain('.fc2-sp-stage:is([data-status="pending"], [data-status="skipped"]) .fc2-sp-name { color: var(--fc2-fg-1); font-weight: 400; }')
  })

  test('a row is one line: label, state word and the ticking time of a running step, else its wall time; no model on the row', () => {
    const steps = [RUNNING[0] ?? {}, STEP('design', 'Design', 'pass', { card_count: 1, wall_seconds: 754, latest: { ...LATEST, card_id: 't_g1', status: 'done', anchor_epoch_ms: null, vendor: null, model_short: 'gpt-6.1' } })]
    // Capture the shared 1s card clock's tick so the clock advances on demand, not in real time.
    const ticks: (() => void)[] = []
    const interval = spyOn(globalThis, 'setInterval').mockImplementation(((fn: () => void) => { ticks.push(fn); return 0 }) as unknown as typeof setInterval)
    let m: Mounted
    let tree: unknown
    try {
      m = mountRail({ answers: answers(framed(steps)) })
      tree = m.render()
    } finally {
      interval.mockRestore()
    }
    const define = stepRow(tree, 'define')
    expect([normText(get(define, hasCls('fc2-sp-name'))), find(define, byAttr('data-chip', 'vendor')), find(define, hasCls('fc2-ln-model'))]).toEqual(['Define Running', null, null])
    expect([normText(get(define, hasCls('fc2-sp-time'))), get(define, hasCls('fc2-timer')).props['data-live']]).toEqual(['1m 15s', 'true'])
    const design = stepRow(tree, 'design')
    expect([normText(design), find(design, byAttr('data-chip', 'vendor')), get(design, hasCls('fc2-timer')).props['data-live']]).toEqual(['Design Done 12m 34s', null, 'false'])
    // The old line and running row are gone; nothing reads the workstream detail while every row is closed.
    expect([find(section(tree, 'alpha'), hasCls('fc2-frame')), find(section(tree, 'alpha'), byAttr('aria-label', 'Framing in progress')), detailReads()]).toEqual([null, null, 0])
    // The clock advances 5s: the running Define ticks to exactly 1m 20s; Design's wall time stays put.
    clock?.mockReturnValue(NOW + 5_000)
    for (const t of ticks) t()
    tree = m.render()
    expect([ticks.length, normText(get(stepRow(tree, 'define'), hasCls('fc2-sp-time'))), normText(get(stepRow(tree, 'design'), hasCls('fc2-timer')))]).toEqual([1, '1m 20s', '12m 34s'])
  })

  test('the model lives in the opened step detail, not on its row', () => {
    const m = mountRail({ answers: answers(framed(RUNNING), { 'workstream/alpha': undefined }) })
    const models = (n: unknown) => findAll(n, hasCls('fc2-ln-model')).map(h => normText(h.node))
    expect([models(stepRow(m.render(), 'define')), find(section(m.render(), 'alpha'), byAttr('aria-label', 'Define detail'))]).toEqual([[], null])
    toggle(m.render(), 'define')
    const tree = m.render()
    expect([models(get(section(tree, 'alpha'), byAttr('aria-label', 'Define detail'))), models(stepRow(tree, 'define')), find(stepRow(tree, 'define'), byAttr('data-chip', 'vendor'))])
      .toEqual([['opus'], [], null])
  })

  test('a row opens in place: its cards (one row from latest until the detail arrives), Arenas, the idle line and its Inspector link', () => {
    const detail = { ...DETAIL(anchor), framing_steps: RUNNING, framing_cards: [card('t_d0', 'define', 'done', null, 'sonnet'), card('t_d1', 'define', 'running', null, 'opus', { anchor_epoch_ms: anchor })],
      arenas: [{ arena_id: 'a1', title: 'Spec shoot-out', status: 'judging', target: 'define', created_ms: null, candidate_count: 3 }, { arena_id: 'a2', title: 'Look', status: 'open', target: 'design', created_ms: null, candidate_count: 2 }] }
    const loading = mountRail({ answers: answers(framed(RUNNING), { 'workstream/alpha': undefined }) })
    let tree = loading.render()
    toggle(tree, 'define')
    tree = loading.render()
    const row = stepRow(tree, 'define')
    const peek = get(section(tree, 'alpha'), byAttr('aria-label', 'Define detail'))
    expect([row.props['aria-expanded'], row.props['aria-controls'], peek.props['id'], peek.props['role'], detailReads() > 0, env.navigations]).toEqual(['true', peek.props['id'], row.props['aria-controls'], 'group', true, []])
    expect([findAll(get(peek, byAttr('aria-label', 'Define cards')), n => n.type === 'li').map(h => normText(h.node)), findAll(peek, hasCls('fc2-facts')).map(h => normText(h.node))])
      .toEqual([['opus Running 1m 15s'], ['1 Arena']])
    const m = mountRail({ answers: answers(framed(RUNNING), { 'workstream/alpha': detail }) })
    toggle(m.render(), 'define')
    let open = get(section(m.render(), 'alpha'), byAttr('aria-label', 'Define detail'))
    expect([findAll(get(open, byAttr('aria-label', 'Define cards')), n => n.type === 'li').map(h => h.node.props['data-id']), findAll(open, hasCls('fc2-facts')).map(h => normText(h.node))])
      .toEqual([['t_d0', 't_d1'], ['Spec shoot-out judging 3 candidates']])
    expect([normText(get(open, n => n.type === 'a')), get(open, n => n.type === 'a').props['href']]).toEqual(['Define in dashboard ↗', '/factonio?tab=work&ws=alpha&stage=define'])
    // One row open at a time: Design replaces Define; its queued idle line; Escape closes it.
    toggle(m.render(), 'design')
    open = get(section(m.render(), 'alpha'), byAttr('aria-label', 'Design detail'))
    expect([find(section(m.render(), 'alpha'), byAttr('aria-label', 'Define detail')), normText(open)]).toEqual([null, 'Look open 2 candidates Starts when Define finishes. Design in dashboard ↗'])
    keydown(open, 'Escape')
    expect([stepRow(m.render(), 'design').props['aria-expanded'], find(section(m.render(), 'alpha'), byAttr('role', 'group'))]).toEqual(['false', null])
    // Escape on the open step's own row closes it as well; on the closed row it is left to the host.
    toggle(m.render(), 'design')
    expect(keydown(stepRow(m.render(), 'design'), 'Escape')).toEqual({ stopped: true, prevented: true })
    expect([stepRow(m.render(), 'design').props['aria-expanded'], keydown(stepRow(m.render(), 'design'), 'Escape').prevented]).toEqual(['false', false])
  })

  test('a step need held by the stack has no line in the workstream (it acts there); otherwise Action in dashboard ↗', () => {
    const steps = [STEP('define', 'Define', 'pass', { card_count: 1 }), STEP('design', 'Design', 'awaiting', { card_count: 1, need: { item_id: 'design:a', kind: 'approve_design' } })]
    const box = { ...SESSION_INBOX, items: [item('design:a', 'approve_design', true, { unit_key: null, actions: [APPROVE, REVISE] })] }
    const m = mountRail({ answers: answers(framed(steps, { status: 'needs_you', framing: { define: 'done', design: 'awaiting' } }), { [`inbox/session/${S}`]: box }) })
    const alpha = section(m.render(), 'alpha')
    expect([find(alpha, hasCls('fc2-u-pointer')), find(alpha, hasCls('fc2-rws-need')), find(alpha, byAttr('data-action', 'jump-to-need')), findAll(alpha, byAttr('data-action', 'open-confirm')).length]).toEqual([null, null, null, 0])
    const elsewhere = [steps[0] ?? {}, { ...steps[1], need: { item_id: 'design:x', kind: 'approve_design' } }]
    const far = section(mountRail({ answers: answers(framed(elsewhere)) }).render(), 'alpha')
    expect([normText(get(far, hasCls('fc2-rws-need'))), find(far, hasCls('fc2-u-pointer'))]).toEqual(['Approve design Action in dashboard ↗', null])
  })

  test('Decisions is the card foot: counted when served, absent at a served zero, unnumbered when unknown; subordinate (12px, weight 400, --fc2-fg-2)', () => {
    const body = (w: Rec) => get(section(mountRail({ answers: answers(w) }).render(), 'alpha'), hasCls('fc2-rws-body'))
    const summary = (w: Rec) => normText(get(get(body(w), hasCls('fc2-rws-dec')), hasCls('fc2-disc-btn')))
    expect([summary(framed(RUNNING, { human_decision_count: 7 })), summary(framed(RUNNING, { human_decision_count: null })), summary(framed(RUNNING))])
      .toEqual(['Decisions · 7', 'Decisions', 'Decisions'])
    // A known zero: no Decisions row and no hairline (the rule is the foot's own top border).
    expect([find(body(framed(RUNNING, { human_decision_count: 0 })), hasCls('fc2-rws-dec')), find(body(framed(RUNNING, { human_decision_count: 0 })), byAttr('data-note', 'decisions'))]).toEqual([null, null])
    // The foot is the body's last child, after the steps and units.
    const kids = ([] as unknown[]).concat(body(framed(RUNNING, { human_decision_count: 2 })).props['children']).flat(3).filter(Boolean) as { props: Rec }[]
    expect(kids.at(-1)?.props['className']).toBe('fc2-rws-dec')
    expect(STYLES).toContain('.fc2-rws-dec .fc2-disc-btn { color: var(--fc2-fg-2); font-weight: 400; }')
    expect(STYLES).toMatch(/\n\.fc2-rws-dec \{[^}]*font-size: var\(--fc2-t12\)/)
  })

  test('settled Define and Design: one compact line of two controls (a skipped step says so); one opens at a time in place; Escape closes it', () => {
    const steps = [STEP('define', 'Define', 'pass', { card_count: 1, wall_seconds: 754 }), STEP('design', 'Design', 'skipped')]
    expect([framingSettled(steps as never), framingSettled([steps[0], STEP('design', 'Design', 'pending')] as never), framingSettled([steps[0]] as never)]).toEqual([true, false, false])
    const m = mountRail({ answers: answers(framed(steps)) })
    const pair = () => get(section(m.render(), 'alpha'), hasCls('fc2-sp--pair'))
    expect(findAll(pair(), isRow('define')).length + findAll(pair(), isRow('design')).length).toBe(2)
    // Label then glyph by CSS order; a passed step is its label, a skipped step also says Skipped; no clocks, chips or chevrons.
    expect(['define', 'design'].map(ph => normText(get(pair(), isRow(ph))))).toEqual(['Define', 'Design Skipped'])
    expect([find(pair(), hasCls('fc2-sp-time')), find(pair(), hasCls('fc2-chip-vendor')), find(pair(), hasCls('fc2-chev'))]).toEqual([null, null, null])
    expect(get(get(pair(), isRow('define')), n => n.props['data-glyph'] !== undefined).props['aria-label']).toBe('Define done')
    // Opening Design shows its skipped explanation and dashboard link under the whole line, without opening Define.
    fire(find(pair(), isRow('design')))
    let alpha = section(m.render(), 'alpha')
    const peek = get(alpha, byAttr('aria-label', 'Design detail'))
    expect([get(pair(), isRow('design')).props['aria-expanded'], get(pair(), isRow('design')).props['aria-controls'], get(pair(), isRow('define')).props['aria-expanded'], find(alpha, byAttr('aria-label', 'Define detail'))])
      .toEqual(['true', peek.props['id'], 'false', null])
    expect([normText(get(peek, n => n.type === 'a')), env.navigations]).toEqual(['Design in dashboard ↗', []])
    expect(normText(peek)).toContain('Skipped')
    // One at a time: Define replaces Design; Escape closes it.
    fire(find(pair(), isRow('define')))
    alpha = section(m.render(), 'alpha')
    expect([find(alpha, byAttr('aria-label', 'Design detail')), find(alpha, byAttr('aria-label', 'Define detail')) !== null]).toEqual([null, true])
    expect(keydown(get(alpha, byAttr('aria-label', 'Define detail')), 'Escape')).toEqual({ stopped: true, prevented: true })
    expect([get(pair(), isRow('define')).props['aria-expanded'], find(section(m.render(), 'alpha'), byAttr('role', 'group'))]).toEqual(['false', null])
    // Any live step keeps the full rows (no pair): pending, running, awaiting, warn, fail.
    for (const live of ['pending', 'running', 'awaiting', 'warn', 'fail']) {
      const tree = mountRail({ answers: answers(framed([steps[0] ?? {}, STEP('design', 'Design', live)])) }).render()
      expect([live, find(section(tree, 'alpha'), hasCls('fc2-sp--pair')), findAll(spine(tree), n => n.props['data-action'] === 'framing-step').length]).toEqual([live, null, 2])
    }
  })

  test('Quick with both steps skipped omits the pair and keeps the Quick cue; Standard with both skipped keeps it', () => {
    const skipped = [STEP('define', 'Define', 'skipped'), STEP('design', 'Design', 'skipped')]
    const quick = section(mountRail({ answers: answers(framed(skipped, { mode: 'quick' })) }).render(), 'alpha')
    expect([find(quick, byAttr('data-action', 'framing-step')), normText(get(quick, hasCls('fc2-rws-mode')))]).toEqual([null, '· Quick'])
    const standard = section(mountRail({ answers: answers(framed(skipped)) }).render(), 'alpha')
    expect([findAll(standard, byAttr('data-action', 'framing-step')).length, find(standard, hasCls('fc2-rws-mode'))]).toEqual([2, null])
    // A Quick workstream with a live step keeps its rows.
    const live = section(mountRail({ answers: answers(framed([STEP('define', 'Define', 'skipped'), STEP('design', 'Design', 'running')], { mode: 'quick' })) }).render(), 'alpha')
    expect(findAll(live, byAttr('data-action', 'framing-step')).length).toBe(2)
  })

  test('Unit 5 styles add no motion of their own; reduced motion and a paused renderer zero every transition; the sticky bar is gone', () => {
    const section5 = STYLES.slice(STYLES.indexOf('/* == fc2:rail-framing =='), STYLES.indexOf('/* == fc2:watermark =='))
    const inspector = STYLES.slice(STYLES.indexOf('/* == fc2:inspector =='), STYLES.indexOf('/* == fc2:work =='))
    expect([section5.length > 0, /transition|animation|@keyframes/.test(section5), /fc2-insp-act[^}]*transition/.test(inspector)]).toEqual([true, false, false])
    expect(STYLES).toMatch(/@media \(prefers-reduced-motion: reduce\) \{\n {2}:is\(\.fc2-page, \.fc2-beacon-wrap, \.fc2-root\) \*, [^\n]*transition-duration: 0ms !important; \}/)
    expect(STYLES).toContain(':root[data-renderer-animations-paused] :is(.fc2-page, .fc2-beacon-wrap, .fc2-root) :is(*, *::before) { transition-duration: 0ms !important; }')
    expect([/fc2-actbar/.test(STYLES), /querySelector/.test(STYLES)]).toEqual([false, false])
  })
})
