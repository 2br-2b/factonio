// The Work tab's workstreams and the routed Unit Inspector beside them: the 5-status seg (taxonomy labels, served
// counts), repo select and keyset "Load more" without duplicates; workstream cards with unit spines (no need lines,
// DESIGN V4); the Inspector's breadcrumb, header, stepper, all five stage panels with their served stage actions, merged
// recap, the served Specialist reviews section, rounds history, server-filtered unit decisions, an investigation's report, the sticky owner bar (V3),
// not-found states and the throttled POST /v2/refresh {workstream}.
import { afterEach, beforeEach, describe, expect, spyOn, test } from 'bun:test'
import type { UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult } from './harness'
import { atLocation, byAttr, env, find, findAll, fire, get, hasCls, keydown, mountArea, must, normText, tick } from './harness'

type Opts = UseQueryOptions<unknown>
type Rec = Record<string, unknown>

const WS = 'acme-api-i42'
const ok = (data: unknown): QueryResult => ({ data, isLoading: false, isError: false })
const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }
const CAPS = ['v2_inbox', 'v2_meta_taxonomy', 'v2_refresh', 'v2_repos', 'v2_trail', 'v2_workstreams']
const statusOf = (caps: string[] = CAPS) => ({ ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: caps, attention: null })
const STATUSES = [['needs_you', 'Needs you'], ['attention', 'Attention'], ['in_progress', 'In progress'], ['waiting', 'Waiting'], ['done', 'Done']]
const STAGES = [['define_design', 'Define/Design'], ['build', 'Build'], ['mechanical_verification', 'Mechanical Verification'], ['ai_verification', 'AI Verification'], ['merge_gate', 'Merge Gate']]
const entries = (xs: string[][]) => xs.map(([code, label]) => ({ code, label }))
const TAXONOMY = {
  version: '1', decision_types: [], results: [], categories: [], inbox_kinds: [], phases: [],
  stages: entries(STAGES), workstream_statuses: entries(STATUSES),
}
const REPOS = { defaults: {}, repos: [{ slug: 'acme-api', repo: 'acme/api' }, { slug: 'acme-web', repo: null }] }

const summary = (ws: string, over: Rec = {}) => ({
  workstream: ws, title: `Title of ${ws}`, repo: 'acme/api', mode: 'feature', status: 'needs_you', status_label: 'Needs you', tone: 'warn',
  framing: { define: 'done', design: 'awaiting' }, planned_units: 3, done_units: 1, running_count: 0, needs_you_count: 1,
  latest_activity_ms: null, created_ms: null, version: 'v1',
  units: [{ key: 'pr:42', title: 'Retry budget', state: 'gate_wait', spine: ['pass', 'pass', 'pass', 'running'] }], ...over,
})
const listOf = (workstreams: unknown[], over: Rec = {}) => ({
  scope: 'global', workstreams, next_cursor: null, has_more: false, total_count: workstreams.length,
  counts: { needs_you: 2, attention: 0, in_progress: 5, waiting: 1, done: 3 }, ...over,
})

const action = (over: Rec = {}) => ({
  kind: 'land_change', label: 'Land change', consequence_label: 'Merges change 42.', enabled: true, disabled_reason: null, endpoint: '/land-change',
  method: 'POST', pins: { change_id: 42 }, inputs: [], confirmation: 'none', accepts_idempotency_key: false, ...over,
})
// A fixed clock: every anchor and every exact timer below reads this instant, however long the run takes.
const NOW = 1_800_000_000_000
const card = (id: string, phase: string, over: Rec = {}) => ({
  id, phase, title: `[${phase}] ${id}`, status: 'done', verdict: null, vendor: 'anthropic', model_short: 'opus', active_seconds: 600, anchor_epoch_ms: null, panel_id: null, ...over,
})
const stage = (s: string, label: string, status: string, started: number | null = null, ended: number | null = null) => ({ stage: s, label, status, started_ms: started, ended_ms: ended })
const UNIT = {
  key: 'pr:42', title: 'Retry budget', state: 'gate_wait', spine: ['pass', 'pass', 'pass', 'running'], badge: 'Ready to land', tone: 'warn',
  change: { forge: 'github', change_id: 42, url: 'https://forge.example/acme/api/pull/42', head_sha: 'abcdef0123456789abcdef' },
  stage_flow: [
    stage('build', 'Build', 'pass', NOW - 3_600_000, NOW - 1_800_000), stage('mechanical_verification', 'Mechanical Verification', 'pass'),
    stage('ai_verification', 'AI Verification', 'pass'), stage('merge_gate', 'Merge Gate', 'running'),
  ],
  checks: [
    { group: 'python', name: 'tests', state: 'fail', url: 'https://ci.example/run/7', repro_command: 'python3 tools/run_tests.py' },
    { group: 'desktop', name: 'lint', state: 'pass', url: null, repro_command: null },
  ],
  merge_gate: { state: 'running', method: 'squash', head_sha: 'abcdef0123456789abcdef', cells: [{ key: 'ci', label: 'CI', state: 'ok', value: 'Passed' }, { key: 'reviews', label: 'Reviews', state: 'warn', value: 'Changes requested' }], snapshot_ms: null, stale: true },
  rounds: [
    { index: 1, started_ms: null, ended_ms: null, duration_seconds: 900, verdicts: { 'verify-code': 'reject' }, cards: [card('t_build1', 'build'), card('t_code1', 'verify-code', { verdict: 'reject', vendor: 'openai', model_short: 'gpt-5' })] },
    { index: 2, started_ms: null, ended_ms: null, duration_seconds: null, verdicts: {}, cards: [card('t_build2', 'build', { status: 'running', active_seconds: 60, anchor_epoch_ms: NOW - 120_000 })] },
  ],
  panel: { id: 'p_1', consensus: 'pass', has_disagreement: true, dissent_lead: 'Behavior lane saw a flaky retry.', lanes: [
    { card_id: 't_code1', phase: 'verify-code', status: 'done', verdict: 'pass', vendor: 'openai', model_short: 'gpt-5' },
    { card_id: 't_beh1', phase: 'verify-behavior', status: 'done', verdict: 'reject', vendor: 'google', model_short: 'gemini' },
  ] },
  countersign: { id: 't_cs1', panel_id: 'p_1' },
  actions: [action()], active_seconds: 660, wall_seconds: 900, anchor_epoch_ms: null, live_anchors_ms: [],
}
const MERGED = { ...UNIT, key: 'pr:40', title: 'Old unit', state: 'merged', badge: 'Merged', tone: 'ok', actions: [] }
const DESIGN = action({ kind: 'approve_design', label: 'Approve design', endpoint: '/trail/decisions', pins: { workstream: WS, card_id: 't_design' } })
const detailOf = (over: Rec = {}) => ({ ...summary(WS), arenas: [], actions: [DESIGN], units: [UNIT, MERGED], ...over })
const ledgerItem = (id: string, cardId: string | null, ts: number, over: Rec = {}) => ({
  id, ts: new Date(ts).toISOString(), ts_ms: ts, code: 'accept_risk', canonical_code: 'accept_risk', label: 'Accepted risk', category: 'human', importance: 'key',
  kind: 'accept_risk', result: null, result_label: 'Recorded', result_tone: 'info', actor: 'tozes', actor_kind: 'human', workstream: WS, repo: 'acme/api',
  repo_registered: true, card_id: cardId, phase: 'gate', why: `why ${id}`, evidence: {}, supersedes_id: null, superseded_by: [], is_superseded: false, flagged: false, flag_kinds: [], ...over,
})
const TRAIL = { items: [ledgerItem('d_3', 't_build2', NOW - 1000), ledgerItem('d_other', 't_elsewhere', NOW - 500), ledgerItem('d_1', 't_code1', NOW - 9000)], next_cursor: null, has_more: false, total_count: 3, facets: {} }
const INBOX = { scope: 'global', version: 'i', summary: { need_you_count: 1, running_count: 0, preview: [] }, items: [{
  id: 'land_change-1', kind: 'land_change', needs_you: true, title: 'PR #42', sentence: 'A verified Change waits for you to land it.', context: 'Acme retries',
  workstream: WS, unit_key: 'pr:42', repo: 'acme-api', card_id: null, created_ms: null, deep_link: '', actions: [],
}] }

let seen: Opts[] = []
type Answer = QueryResult | ((o: Opts) => QueryResult)

/** Answer `/v2` queries by family (`queryKey[2]`); unanswered families stay loading. */
function v2Env(answers: Record<string, Answer>, caps: string[] = CAPS): void {
  seen = []
  const all: Record<string, Answer> = { status: ok(statusOf(caps)), taxonomy: ok(TAXONOMY), repos: ok(REPOS), ...answers }
  env.queryData = {
    v2: (o: Opts) => {
      seen.push(o)
      const a = all[String(o.queryKey[2])]
      return a === undefined ? LOADING : typeof a === 'function' ? a(o) : a
    },
  }
}

/** Re-render under the live route (twice, so effects settle). */
const again = (m: Mounted): unknown => { m.render(); return m.render() }

/** Move to `hash`, then render. */
const at = (m: Mounted, hash: string): unknown => atLocation(hash, () => again(m))

const INSPECT = `#/factonio?tab=work&ws=${WS}`
const NO_DECISIONS = 'No one has had to decide anything on this unit.'
const panel = (tree: unknown): HostNode => get(tree, byAttr('role', 'tabpanel'), 'tab panel')
const segOf = (tree: unknown) => findAll(get(tree, byAttr('aria-label', 'Status')), n => n.type === 'button').map(h => [h.node.props['data-value'], normText(h.node), h.node.props['aria-pressed']])
const cardIds = (tree: unknown) => findAll(tree, hasCls('fc2-ws')).map(h => h.node.props['data-ws'])
const steps = (tree: unknown) => findAll(get(tree, byAttr('aria-label', 'Stages, oldest to newest')), byAttr('role', 'tab')).map(h => [h.node.props['data-stage'], normText(h.node), h.node.props['aria-selected']])
const stagePanel = (tree: unknown) => get(tree, n => n.props['id'] === 'fc2-stage-panel', 'stage panel')
const queryPath = async (m: Mounted, pred: (o: Opts) => boolean) => {
  m.rests.length = 0
  await seen.filter(pred).at(-1)?.queryFn({} as never)
  return m.rests.map(r => r.path)
}

let clock: ReturnType<typeof spyOn<DateConstructor, 'now'>> | null = null
beforeEach(() => {
  clock = spyOn(Date, 'now').mockReturnValue(NOW)
  env.navigations.length = 0
  env.notifications.length = 0
})
afterEach(() => {
  clock?.mockRestore()
  clock = null
  env.queryData = {}
})

describe('Workstreams list', () => {
  test('status seg: All + the taxonomy labels with a served count above zero; filters write the route and the query', async () => {
    v2Env({ workstreams: o => ok(listOf([summary('ws-a')], o.queryKey[4] === 'counts' ? {} : { total_count: 11 })) })
    const m = mountArea('page')
    let tree = at(m, '#/factonio?tab=work')
    expect(segOf(tree)).toEqual([
      ['all', 'All 11', 'true'], ['needs_you', 'Needs you 2', 'false'],
      ['in_progress', 'In progress 5', 'false'], ['waiting', 'Waiting 1', 'false'], ['done', 'Done 3', 'false'],
    ])
    expect(await queryPath(m, o => o.queryKey[2] === 'workstreams' && o.enabled !== false)).toEqual(['/v2/workstreams?scope=global'])
    fire(find(get(tree, byAttr('aria-label', 'Status')), byAttr('data-value', 'in_progress')))
    seen.length = 0
    tree = again(m)
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work&status=in_progress')
    // Filtered: the list asks for the status; the counts come from one status-less response (All = its total).
    expect(segOf(tree)[0]).toEqual(['all', 'All 1', 'false'])
    expect([segOf(tree)[2]?.[0], segOf(tree)[2]?.[2]]).toEqual(['in_progress', 'true'])
    const keys = seen.filter(o => o.queryKey[2] === 'workstreams').map(o => [JSON.stringify(o.queryKey), o.enabled !== false])
    expect(new Set(keys.map(k => k.join(' ')))).toEqual(new Set(['["factonio","v2","workstreams","global","in_progress",""] true', '["factonio","v2","workstreams","global","counts",""] true']))
    expect(await queryPath(m, o => o.queryKey[4] === 'counts')).toEqual(['/v2/workstreams?scope=global&limit=1'])
    expect(await queryPath(m, o => o.queryKey[4] === 'in_progress')).toEqual(['/v2/workstreams?scope=global&status=in_progress'])
    // A selected status keeps its option at zero; other zero-count statuses stay hidden.
    expect(segOf(at(m, '#/factonio?tab=work&status=attention')).map(o => o[1])).toEqual(['All 1', 'Needs you 2', 'Attention 0', 'In progress 5', 'Waiting 1', 'Done 3'])
    // An unknown ?status= is ignored (never sent).
    v2Env({ workstreams: ok(listOf([])) })
    at(mountArea('page'), '#/factonio?tab=work&status=bogus')
    expect(seen.filter(o => o.queryKey[2] === 'workstreams' && o.enabled !== false).map(o => o.queryKey[4])).not.toContain('bogus')
  })

  test('repo select lists registered repos and filters by slug; there is no text search', async () => {
    v2Env({ workstreams: ok(listOf([summary('ws-a')])) })
    const m = mountArea('page')
    const tree = at(m, '#/factonio?tab=work')
    const select = get(tree, byAttr('data-filter', 'repo'))
    expect(findAll(select, n => n.type === 'option').map(h => [h.node.props['value'], normText(h.node)])).toEqual([['', 'All repositories'], ['acme-api', 'acme/api'], ['acme-web', 'acme-web']])
    expect(findAll(panel(tree), n => n.type === 'input')).toEqual([])
    ;(select.props['onChange'] as (e: unknown) => void)({ target: { value: 'acme-web' } })
    again(m)
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work&repo=acme-web')
    expect(await queryPath(m, o => o.queryKey[4] === '' && o.queryKey[5] === 'acme-web')).toEqual(['/v2/workstreams?scope=global&repo=acme-web'])
  })

  test('keyset Load more appends the next page without duplicates; a broken cursor chain collapses to page 1', async () => {
    let first = listOf([summary('ws-a'), summary('ws-b')], { has_more: true, next_cursor: 'c1', total_count: 4 })
    v2Env({ workstreams: () => ok(first) })
    const pages: Record<string, unknown> = {
      '/v2/workstreams?scope=global&before=c1': listOf([summary('ws-b'), summary('ws-c')], { has_more: true, next_cursor: 'c2' }),
      '/v2/workstreams?scope=global&before=c2': listOf([summary('ws-d')]),
    }
    const m = mountArea('page', { rest: path => pages[path] ?? {} })
    let tree = at(m, '#/factonio?tab=work')
    expect(cardIds(tree)).toEqual(['ws-a', 'ws-b'])
    for (const want of [['ws-a', 'ws-b', 'ws-c'], ['ws-a', 'ws-b', 'ws-c', 'ws-d']]) {
      fire(find(tree, byAttr('data-action', 'load-more')))
      await tick()
      tree = at(m, '#/factonio?tab=work')
      expect(cardIds(tree)).toEqual(want)
    }
    expect(m.rests.map(r => r.path)).toEqual(['/v2/workstreams?scope=global&before=c1', '/v2/workstreams?scope=global&before=c2'])
    expect(find(tree, byAttr('data-action', 'load-more'))).toBeNull()
    // A feed refresh whose page 1 has another next cursor drops the loaded pages.
    first = listOf([summary('ws-z'), summary('ws-a')], { has_more: true, next_cursor: 'c9' })
    tree = at(m, '#/factonio?tab=work')
    expect([cardIds(tree), find(tree, byAttr('data-action', 'load-more')) !== null]).toEqual([['ws-z', 'ws-a'], true])
  })

  test('one card per workstream: title, status badge, repo, done/planned and unit spines that open the Inspector', () => {
    v2Env({ workstreams: ok(listOf([summary('ws-a'), summary('ws-b', { status: 'done', status_label: 'Done', tone: 'ok', planned_units: null, done_units: 2, repo: null, units: [] })])) })
    const m = mountArea('page')
    const tree = at(m, '#/factonio?tab=work')
    const [a, b] = findAll(tree, hasCls('fc2-ws')).map(h => h.node)
    expect(normText(get(a, hasCls('fc2-ws-head')))).toBe('Title of ws-a Needs you acme/api · 1 of 3 units done')
    expect(get(a, hasCls('fc2-badge')).props['data-tone']).toBe('warn')
    const spine = get(a, hasCls('fc2-spine'))
    expect([spine.props['aria-label'], findAll(spine, hasCls('fc2-spine-step')).length]).toEqual(['Build passed, Mechanical Verification passed, AI Verification passed, Merge Gate running', 4])
    expect(normText(get(a, hasCls('fc2-unit')))).toBe('Retry budget gate wait')
    expect(normText(get(b, hasCls('fc2-ws-head')))).toBe('Title of ws-b Done No repository · 2 units done')
    expect(normText(b)).toContain('Units appear when the design is approved.')
    fire(find(a, byAttr('data-action', 'open-ws')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work&ws=ws-a')
    fire(find(a, byAttr('data-action', 'open-unit')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work&ws=ws-a&unit=pr%3A42')
    // Master-detail: the selected workstream and unit read as current in the list that stays beside the Inspector.
    const cur = (hash: string) => {
      const t = at(mountArea('page'), hash)
      const card = get(t, n => hasCls('fc2-ws')(n) && n.props['data-ws'] === 'ws-a')
      return [card.props['data-current'], get(card, byAttr('data-action', 'open-unit')).props['aria-current'], find(t, hasCls('fc2-inspector')) !== null]
    }
    expect([cur('#/factonio?tab=work&ws=ws-a'), cur('#/factonio?tab=work&ws=ws-a&unit=pr%3A42'), cur('#/factonio?tab=work')])
      .toEqual([['true', undefined, true], ['false', 'true', true], ['false', undefined, false]])
  })

  test('V4: cards carry no need lines (Needs you heads the same column); a quiet audit link; zero-unit copy follows the design gate', () => {
    const needs = [{ item_id: 'land_change-0001', kind: 'land_change', title: 'PR #42 is ready', unit_key: 'pr:42' }]
    v2Env({ workstreams: ok(listOf([
      summary('ws-a', { needs, needs_you_count: 4, audit_count: 2 }),
      summary('ws-b', { status: 'done', status_label: 'Done', tone: 'ok', needs: [], needs_you_count: 0, audit_count: 1, framing: { define: 'done', design: 'done' }, units: [] }),
      summary('ws-c', { needs, needs_you_count: 1, audit_count: 0, units: [] }),
    ])) })
    const tree = at(mountArea('page'), '#/factonio?tab=work')
    const [a, b, c] = findAll(tree, hasCls('fc2-ws')).map(h => h.node)
    const navs = (n: unknown) => findAll(n, hasCls('fc2-nav-link')).map(h => [normText(h.node), h.node.props['href']])
    expect(navs(a)).toEqual([['2 audit findings \u2197', '/factonio?tab=ledger&preset=flagged&workstream=ws-a']])
    expect(navs(b)).toEqual([['1 audit finding \u2197', '/factonio?tab=ledger&preset=flagged&workstream=ws-b']])
    expect([navs(c), normText(a).includes('PR #42 is ready'), find(tree, hasCls('fc2-ws-needs'))]).toEqual([[], false, null])
    // Units appear after design approval only while that approval is awaited.
    expect([normText(get(b, hasCls('fc2-ws-pad'))), normText(get(c, hasCls('fc2-ws-pad')))]).toEqual(['No delivery units yet.', 'Units appear when the design is approved.'])
    // An older backend without audit_count renders no link.
    v2Env({ workstreams: ok(listOf([summary('ws-old')])) })
    expect(findAll(get(at(mountArea('page'), '#/factonio?tab=work'), byAttr('data-section', 'workstreams')), hasCls('fc2-nav-link'))).toEqual([])
  })

  test('the card menu archives with an inline confirmation (no "Open in Workstreams"); a refusal shows the server message and refetches', async () => {
    v2Env({ workstreams: ok(listOf([summary('ws-a')])) })
    const refusal = { status: 409, body: { detail: { ok: false, refused: true, error: 'The workstream has running cards.', code: 'conflict', message: 'The workstream has running cards.' } } }
    const m = mountArea('page', { rest: () => Promise.reject(refusal) })
    const card = () => get(at(m, '#/factonio?tab=work'), hasCls('fc2-ws'))
    fire(find(card(), byAttr('data-action', 'ws-menu')))
    expect(findAll(card(), byAttr('role', 'menuitem')).map(h => normText(h.node))).toEqual(['Archive'])
    fire(find(card(), byAttr('data-action', 'ws-archive')))
    expect(m.posts()).toEqual([])
    fire(find(card(), byAttr('data-action', 'confirm-archive')))
    await tick()
    expect(m.posts().map(r => r.path)).toEqual(['/workstreams/ws-a/archive'])
    expect([normText(get(card(), byAttr('role', 'alert'))), m.client.invalidated]).toEqual(['The workstream has running cards.', ['factonio/v2']])
  })

  test('empty, filtered-empty, loading, error and older-backend states', () => {
    const view = (answers: Record<string, Answer>, hash = '#/factonio?tab=work', caps?: string[]) => {
      v2Env(answers, caps)
      return panel(at(mountArea('page'), hash))
    }
    expect(normText(get(view({ workstreams: ok(listOf([])) }), byAttr('data-empty', 'workstreams')))).toBe('No workstreams yet Start one from a chat; it appears here at once.')
    const filtered = view({ workstreams: ok(listOf([])) }, '#/factonio?tab=work&status=done')
    fire(find(filtered, byAttr('data-action', 'clear-filters')))
    expect([normText(get(filtered, hasCls('fc2-calm-title'))), env.navigations.at(-1)]).toEqual(['No workstreams match', '/factonio?tab=work'])
    expect(get(view({}), hasCls('fc2-state')).props['data-state']).toBe('loading')
    const err = { data: undefined, isLoading: false, isError: true, error: { status: 503, body: { detail: { code: 'store_unavailable', message: 'trail.db is unreadable.' } } } } as QueryResult
    expect(normText(get(view({ workstreams: err }), byAttr('data-state', 'error')))).toBe('trail.db is unreadable.')
    expect(normText(get(view({ workstreams: ok(listOf([])) }, undefined, ['v2_inbox']), byAttr('data-state', 'unsupported')))).toStartWith('Workstreams needs a newer Factonio backend.')
  })
})

describe('Unit Inspector', () => {
  const env3 = (detail: QueryResult = ok(detailOf()), caps?: string[]) => v2Env({ workstream: detail, trail: ok(TRAIL), inbox: ok(INBOX) }, caps)

  test('breadcrumb, header and the stepper: Define, Design + stage_flow oldest → newest, routable via &stage=', () => {
    env3()
    const m = mountArea('page')
    let tree = at(m, `${INSPECT}&unit=pr%3A42`)
    expect(normText(get(tree, byAttr('aria-label', 'Breadcrumb')))).toBe(`Work / Title of ${WS} / Retry budget`)
    expect(normText(get(tree, hasCls('fc2-insp-head')))).toBe('Retry budget Ready to land #42 acme/api')
    expect(steps(tree)).toEqual([
      ['define', 'Define done', 'false'], ['design', 'Design awaiting your approval', 'false'], ['build', 'Build passed · 30m 0s', 'false'],
      ['mechanical_verification', 'Mechanical Verification passed', 'false'], ['ai_verification', 'AI Verification passed', 'false'],
      ['merge_gate', 'Merge Gate running', 'true'],
    ])
    expect(stagePanel(tree).props['data-stage']).toBe('merge_gate')
    fire(find(get(tree, byAttr('aria-label', 'Stages, oldest to newest')), byAttr('data-stage', 'build')))
    tree = again(m)
    expect([env.navigations.at(-1), stagePanel(tree).props['data-stage']]).toEqual([`/factonio?tab=work&ws=${WS}&unit=pr%3A42&stage=build`, 'build'])
    // Arrow keys move along the stepper (wrapping) and route the stage.
    const stepper = get(tree, byAttr('aria-label', 'Stages, oldest to newest'))
    expect([keydown(stepper, 'ArrowLeft').prevented, keydown(stepper, 'a').prevented]).toEqual([true, false])
    tree = again(m)
    expect([stagePanel(tree).props['data-stage'], env.navigations.at(-1)]).toEqual(['design', `/factonio?tab=work&ws=${WS}&unit=pr%3A42&stage=design`])
    keydown(get(tree, byAttr('aria-label', 'Stages, oldest to newest')), 'ArrowLeft')
    tree = again(m)
    expect(stagePanel(tree).props['data-stage']).toBe('define')
    keydown(get(tree, byAttr('aria-label', 'Stages, oldest to newest')), 'ArrowLeft')
    tree = again(m)
    expect(stagePanel(tree).props['data-stage']).toBe('merge_gate')
    // An old `stage=framing` link is an unknown stage: the default selection.
    expect(stagePanel(at(m, `${INSPECT}&unit=pr%3A42&stage=framing`)).props['data-stage']).toBe('merge_gate')
    fire(find(get(tree, byAttr('aria-label', 'Breadcrumb')), byAttr('data-action', 'crumb-ws')))
    expect(env.navigations.at(-1)).toBe(`/factonio?tab=work&ws=${WS}`)
    tree = again(m)
    expect(normText(get(tree, byAttr('aria-label', 'Breadcrumb')))).toBe(`Work / Title of ${WS}`)
    fire(find(get(tree, byAttr('aria-label', 'Breadcrumb')), byAttr('data-action', 'crumb-work')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work')
    expect([find(again(m), hasCls('fc2-inspector')), find(again(m), byAttr('aria-label', 'Status')) !== null]).toEqual([null, true])
    // Master-detail: the Inspector opens beside the list, never instead of it; the legacy alias keeps every parameter.
    tree = at(m, `#/factonio?tab=workstreams&ws=${WS}&unit=pr%3A42&stage=build&status=done`)
    expect([find(get(tree, hasCls('fc2-work-list')), byAttr('aria-label', 'Status')) !== null, get(tree, hasCls('fc2-work')).props['data-picked'], stagePanel(tree).props['data-stage']]).toEqual([true, 'true', 'build'])
    fire(find(get(tree, byAttr('aria-label', 'Breadcrumb')), byAttr('data-action', 'crumb-ws')))
    expect(env.navigations.at(-1)).toBe(`/factonio?tab=work&status=done&ws=${WS}`)
    fire(find(tree, n => n.props['role'] === 'tab' && n.props['data-tab'] === 'work'))
    expect([env.navigations.at(-1), find(again(m), hasCls('fc2-inspector'))]).toEqual(['/factonio?tab=work', null])
    // Workstream level: only Define and Design, its units, and a stage param that does not exist falls back.
    const ws = at(mountArea('page'), `${INSPECT}&stage=build`)
    expect(normText(get(ws, byAttr('aria-label', 'Breadcrumb')))).toBe(`Work / Title of ${WS}`)
    expect(steps(ws).map(s => s[0])).toEqual(['define', 'design'])
    expect(findAll(get(ws, byAttr('data-section', 'units')), hasCls('fc2-unit')).map(h => h.node.props['data-unit'])).toEqual(['pr:42', 'pr:40'])
  })

  test('stage panels: Define, Design, Build, Mechanical Verification, AI Verification, Merge Gate', () => {
    env3()
    const opened: string[] = []
    const m = mountArea('page', { ctx: { os: { openExternal: async (u: string) => { opened.push(u); return true } } } })
    const show = (s: string) => stagePanel(at(m, `${INSPECT}&unit=pr%3A42&stage=${s}`))
    expect([normText(show('define')), findAll(show('define'), hasCls('fc2-act')).length]).toEqual(['Define Mode: feature', 0])
    const design = show('design')
    expect([normText(get(design, hasCls('fc2-stage-title'))), findAll(design, hasCls('fc2-act')).map(h => h.node.props['data-kind'])]).toEqual(['Design', ['approve_design']])
    const build = show('build')
    expect(findAll(build, hasCls('fc2-card')).map(h => h.node.props['data-id'])).toEqual(['t_build1', 't_build2'])
    const live = findAll(build, hasCls('fc2-timer')).map(h => [h.node.props['data-live'], normText(h.node)])
    expect(live[0]).toEqual(['false', '10m 0s'])
    expect(live[1]?.[0]).toBe('true')
    expect(live[1]?.[1]).toMatch(/^3m [0-2]s$/)
    expect(normText(get(build, byAttr('data-chip', 'vendor')))).toBe('anthropic · opus')
    const mech = show('mechanical_verification')
    const checks = findAll(mech, hasCls('fc2-check')).map(h => h.node)
    expect(checks.map(c => [c.props['data-name'], find(c, byAttr('data-action', 'open-run')) !== null, find(c, hasCls('fc2-cmd')) === null ? null : normText(get(c, n => n.type === 'code' && !hasCls('fc2-mono')(n)))]))
      .toEqual([['tests', true, 'python3 tools/run_tests.py'], ['lint', false, null]])
    fire(find(must0(checks), byAttr('data-action', 'open-run')))
    const ai = show('ai_verification')
    expect(normText(ai)).toContain('Consensus pass Dissent Behavior lane saw a flaky retry.')
    expect(findAll(ai, hasCls('fc2-card')).map(h => [h.node.props['data-id'], normText(h.node)])).toEqual([['t_code1', 'verify-code openai · gpt-5 pass'], ['t_beh1', 'verify-behavior google · gemini reject']])
    expect(get(ai, byAttr('data-countersign', 't_cs1')).props['className']).toBe('fc2-note')
    const gate = show('merge_gate')
    expect(normText(get(gate, byAttr('role', 'status')))).toBe('This Merge Gate snapshot is stale; a refresh is under way.')
    expect(normText(gate)).toContain('State running Method squash Head abcdef012345')
    // Merge Gate cells are the rail's Cell: state glyph, label and served value (no badges).
    expect([findAll(gate, hasCls('fc2-cell')).map(h => [normText(h.node), get(h.node, hasCls('fc2-tone')).props['data-tone']]), find(gate, hasCls('fc2-badge'))])
      .toEqual([[['CI Passed', 'ok'], ['Reviews Changes requested', 'warn']], null])
    return tick().then(() => expect(opened).toEqual(['https://ci.example/run/7']))
  })

  test('merged unit: a recap line above the same stepper, &stage= honored; history oldest → newest; unit decisions', async () => {
    env3()
    const m = mountArea('page')
    let tree = at(m, `${INSPECT}&unit=pr%3A40`)
    const recap = get(tree, byAttr('aria-label', 'Merge recap'))
    expect(normText(recap)).toBe('Merged #42 · squash abcdef012345')
    expect(find(tree, byAttr('data-action', 'show-stages'))).toBeNull()
    expect([steps(tree).length, stagePanel(tree).props['data-stage']]).toEqual([6, 'merge_gate'])
    expect(stagePanel(at(m, `${INSPECT}&unit=pr%3A40&stage=build`)).props['data-stage']).toBe('build')
    fire(find(get(tree, byAttr('aria-label', 'Stages, oldest to newest')), byAttr('data-stage', 'ai_verification')))
    expect(stagePanel(again(m)).props['data-stage']).toBe('ai_verification')
    tree = at(mountArea('page'), `${INSPECT}&unit=pr%3A42`)
    const hist = get(tree, byAttr('data-section', 'history'))
    expect(findAll(hist, hasCls('fc2-round')).map(h => normText(get(h.node, hasCls('fc2-round-head'))))).toEqual(['Round 1 15m 0s verify-code: reject', 'Round 2'])
    expect(findAll(hist, hasCls('fc2-card')).map(h => h.node.props['data-id'])).toEqual(['t_build1', 't_code1', 't_build2'])
    // Decisions: the server unit filter's rows as served (newest first); no client filtering by card.
    expect(findAll(get(tree, byAttr('data-section', 'decisions')), hasCls('fc2-decision')).map(h => h.node.props['data-id'])).toEqual(['d_3', 'd_other', 'd_1'])
    expect(normText(get(get(tree, byAttr('data-section', 'decisions')), hasCls('fc2-sec-head')))).toBe('Decisions on this unit by people, newest first')
    const m2 = mountArea('page')
    at(m2, `${INSPECT}&unit=pr%3A42`)
    expect(seen.filter(o => o.queryKey[2] === 'trail').map(o => JSON.stringify(o.queryKey)).at(-1)).toBe(JSON.stringify(['factonio', 'v2', 'trail', 'unit', WS, 'pr:42', 20]))
    expect(await queryPath(m2, o => o.queryKey[2] === 'trail')).toEqual([`/v2/trail?limit=20&preset=human&workstream=${WS}&unit=pr%3A42`])
    expect(await queryPath(m2, o => o.queryKey[2] === 'workstream')).toEqual([`/v2/workstreams/${WS}`])
  })

  test('unit decisions page by keyset with Show more (unit filter kept); there is no "newest N rows" message', async () => {
    v2Env({ workstream: ok(detailOf()), inbox: ok(INBOX), trail: ok({ ...TRAIL, items: [ledgerItem('d_new', 't_build2', NOW)], has_more: true, next_cursor: 'older', total_count: 2 }) })
    const pages: Record<string, unknown> = { [`/v2/trail?limit=20&before=older&preset=human&workstream=${WS}&unit=pr%3A42`]: { ...TRAIL, items: [ledgerItem('d_old', 't_code1', NOW - 99_000)] } }
    const m = mountArea('page', { rest: path => pages[path] ?? {} })
    let dec = get(at(m, `${INSPECT}&unit=pr%3A42`), byAttr('data-section', 'decisions'))
    expect([findAll(dec, hasCls('fc2-decision')).map(h => h.node.props['data-id']), normText(dec).includes('newest 20'), find(dec, byAttr('data-empty', 'window'))]).toEqual([['d_new'], false, null])
    fire(find(dec, byAttr('data-action', 'more-decisions')))
    await tick()
    dec = get(again(m), byAttr('data-section', 'decisions'))
    expect(m.rests.map(r => r.path).filter(p => p.startsWith('/v2/trail'))).toEqual(Object.keys(pages))
    expect(findAll(dec, hasCls('fc2-decision')).map(h => h.node.props['data-id'])).toEqual(['d_new', 'd_old'])
    expect([find(dec, byAttr('data-action', 'more-decisions')), normText(dec).includes(NO_DECISIONS)]).toEqual([null, false])
  })

  test('unit decisions: loading, server error, empty success, cached refresh failure and an older backend', () => {
    const dec = (trail: QueryResult, caps?: string[]) => {
      v2Env({ workstream: ok(detailOf()), inbox: ok(INBOX), trail }, caps)
      return get(at(mountArea('page'), `${INSPECT}&unit=pr%3A42`), byAttr('data-section', 'decisions'))
    }
    expect(get(dec(LOADING), hasCls('fc2-state')).props['data-state']).toBe('loading')
    const down = { status: 503, body: { detail: { code: 'store_unavailable', message: 'Decision store offline' } } }
    const failed = dec({ data: undefined, isLoading: false, isError: true, error: down } as QueryResult)
    expect([normText(get(failed, byAttr('data-state', 'error'))), normText(failed).includes(NO_DECISIONS)]).toEqual(['Decision store offline', false])
    expect(normText(get(dec(ok({ ...TRAIL, items: [], total_count: 0 })), byAttr('data-state', 'empty')))).toBe(NO_DECISIONS)
    const stale = dec({ data: TRAIL, isLoading: false, isError: true, error: down } as QueryResult)
    expect(findAll(stale, hasCls('fc2-decision')).map(h => h.node.props['data-id'])).toEqual(['d_3', 'd_other', 'd_1'])
    expect(normText(get(stale, hasCls('fc2-note')))).toBe('Live updates paused · retrying')
    expect(normText(get(dec(ok(TRAIL), CAPS.filter(c => c !== 'v2_trail')), byAttr('data-state', 'unsupported')))).toStartWith('Unit decisions needs a newer Factonio backend.')
  })

  /** The action block's own sentence (an unclassed `p`; a disabled action's reason has its own class). */
  const sentence = (n: unknown) => find(n, x => x.type === 'p' && x.props['className'] === undefined)?.node ?? null

  test('owner action block under the header: a needs-you item\'s intervention card with the unit\'s actions (first filled), else "Nothing needed from you"', () => {
    env3()
    const tree = at(mountArea('page'), `${INSPECT}&unit=pr%3A42`)
    const unit = get(tree, byAttr('aria-label', 'Owner action'))
    expect([unit.props['className'], unit.props['data-lane'], unit.props['role'], get(unit, hasCls('fc2-iv')).props['data-variant'], normText(get(unit, byAttr('data-part', 'sentence'))), get(unit, hasCls('fc2-item-act')).props['data-emphasis']])
      .toEqual(['fc2-insp-act', 'needs_you', 'region', 'insp', 'A verified Change waits for you to land it.', 'primary'])
    expect([get(unit, hasCls('fc2-iv-headline')).type, normText(get(unit, hasCls('fc2-iv-headline')))]).toEqual(['h3', 'PR #42'])
    expect(findAll(unit, hasCls('fc2-act')).map(h => h.node.props['data-kind'])).toEqual(['land_change'])
    // Breadcrumb, header, action block, stepper, step panel, History, Decisions on this unit; no sticky bar.
    const order = [hasCls('fc2-bc'), hasCls('fc2-insp-head'), hasCls('fc2-insp-act'), hasCls('fc2-stepper'), hasCls('fc2-stage-panel'), byAttr('data-section', 'history'), byAttr('data-section', 'decisions')]
    const all = findAll(tree, () => true).map(h => h.node)
    const at0 = order.map(pred => all.findIndex(pred))
    expect([at0.every(i => i >= 0), at0.every((i, k) => k === 0 || i > (at0[k - 1] ?? -1)), find(tree, hasCls('fc2-actbar'))]).toEqual([true, true, null])
    const calm = get(at(mountArea('page'), `${INSPECT}&unit=pr%3A40`), hasCls('fc2-insp-calm'))
    expect([calm.type, normText(calm)]).toEqual(['p', 'Nothing needed from you'])
  })

  test('a design awaiting approval: its decision sits in the Design step (filled Approve); other steps point there', () => {
    const design = { ...INBOX.items[0], id: 'approve_design-1', kind: 'approve_design', title: 'Approve design', sentence: 'The design waits for your approval.', unit_key: null, actions: [DESIGN] }
    v2Env({ workstream: ok(detailOf()), trail: ok(TRAIL), inbox: ok({ ...INBOX, items: [...INBOX.items, design] }) })
    const m = mountArea('page')
    let tree = at(m, INSPECT)
    expect([stagePanel(tree).props['data-stage'], find(tree, byAttr('aria-label', 'Owner action')), find(tree, hasCls('fc2-insp-calm'))]).toEqual(['design', null, null])
    const decide = get(stagePanel(tree), byAttr('data-lane', 'needs_you'))
    expect([normText(sentence(decide)), get(decide, hasCls('fc2-acts')).props['data-emphasis'], findAll(decide, hasCls('fc2-act')).map(h => h.node.props['data-kind'])])
      .toEqual(['The design waits for your approval.', 'primary', ['approve_design']])
    tree = at(m, `${INSPECT}&stage=define`)
    const pointer = get(tree, byAttr('aria-label', 'Owner action'))
    expect([normText(pointer), findAll(tree, hasCls('fc2-act')).length]).toEqual(['The design waits for your approval. Open the Design step', 0])
    fire(find(pointer, byAttr('data-action', 'open-design')))
    expect(env.navigations.at(-1)).toBe(`/factonio?tab=work&ws=${WS}&stage=design`)
    // No served workstream action: the Design step offers its item's served actions.
    v2Env({ workstream: ok(detailOf({ actions: [] })), trail: ok(TRAIL), inbox: ok({ ...INBOX, items: [{ ...design, actions: [DESIGN, { ...DESIGN, kind: 'request_design_revision', label: 'Request revision' }] }] }) })
    const own = get(stagePanel(at(mountArea('page'), INSPECT)), byAttr('data-lane', 'needs_you'))
    expect(findAll(own, hasCls('fc2-act')).map(h => h.node.props['data-kind'])).toEqual(['approve_design', 'request_design_revision'])
  })

  test('V3: a being-handled unit shows its served actions only (each disabled reason once); without one, its sentence once; a maintenance item its reason first', () => {
    const SAME = 'A Build retry is running.'
    const handled = { id: 'review_rejection-1', kind: 'review_rejection', needs_you: false, title: 'Retry budget', sentence: SAME, context: SAME, workstream: WS, unit_key: 'pr:42', repo: 'acme-api', card_id: null, created_ms: null, deep_link: '', actions: [] }
    const countersign = action({ kind: 'countersign', label: 'Countersign', enabled: false, disabled_reason: SAME, endpoint: '/countersign' })
    const bar = (actions: unknown[], item: Rec = handled) => {
      v2Env({ workstream: ok(detailOf({ units: [{ ...UNIT, tone: 'warn', actions }] })), trail: ok(TRAIL), inbox: ok({ ...INBOX, items: [item] }) })
      return get(at(mountArea('page'), `${INSPECT}&unit=pr%3A42`), byAttr('aria-label', 'Owner action'))
    }
    const acting = bar([countersign])
    expect([sentence(acting), acting.props['data-lane'], findAll(acting, hasCls('fc2-act')).map(h => h.node.props['data-state']), normText(acting).split(SAME).length - 1]).toEqual([null, undefined, ['disabled'], 1])
    expect(normText(sentence(bar([])))).toBe(SAME)
    const why = 'Change #42 was merged on the forge without a countersign.'
    const maint = bar([action({ kind: 'countersign', label: 'Countersign', endpoint: '/countersign' })], { ...handled, lane: 'maintenance', lane_reason: why })
    expect([maint.props['data-lane'], normText(get(maint, hasCls('fc2-lane-reason'))), get(maint, hasCls('fc2-acts')).props['data-emphasis'], sentence(maint)]).toEqual(['maintenance', why, undefined, null])
  })

  test('the action block of a blocked unit is its intervention card: the condition, the item\'s Check again (filled), no reply wording; detail read once open', () => {
    const recheck = action({ kind: 'recheck_blocker', label: 'Check again', consequence_label: 'Reads git status in the reported checkout. Changes nothing.', endpoint: '/v2/inbox/reply_blocked-0000000000000001/recheck', pins: {} })
    const intervention = {
      type: 'blocker', provenance: 'structured', unavailable_reason: null, headline: 'A guard stopped this card after it reported modified tracked files in its checkout', why: 'A Define card may not edit the Repository.',
      who_can_act: 'The Repository owner.', options: [], recommendation: null, parked: null, replies_since: 0, message_clipped: false, responses: [],
      condition: { code: 'role_drift', reported_ms: NOW - 5 * 60000, check: 'not_checked', checked_ms: null, repo: 'acme-api', facts: ['AGENTS.md'], facts_withheld: 0 },
    }
    const blocked = { ...INBOX.items[0], id: 'reply_blocked-0000000000000001', kind: 'reply_blocked', title: 'Which budget?', sentence: 'A guard stopped this card. No one is waiting for an answer.', context: 'Refused.', actions: [recheck], intervention }
    v2Env({ workstream: ok(detailOf({ units: [{ ...UNIT, actions: [] }] })), trail: ok(TRAIL), inbox: (o: Opts) => (o.queryKey[3] === 'item' ? LOADING : ok({ ...INBOX, items: [blocked] })) }, [...CAPS, 'v2_interventions'])
    const bar = get(at(mountArea('page'), `${INSPECT}&unit=pr%3A42`), byAttr('aria-label', 'Owner action'))
    expect([normText(get(bar, hasCls('fc2-iv-headline'))), normText(get(bar, byAttr('data-check', 'not_checked'))), findAll(bar, hasCls('fc2-act')).map(h => h.node.props['data-kind']), get(bar, hasCls('fc2-item-act')).props['data-emphasis']])
      .toEqual([intervention.headline, 'Reported 5m ago. Not checked since. Reported as modified in acme-api: AGENTS.md', ['recheck_blocker'], 'primary'])
    expect([normText(bar).includes('Reply in chat'), find(bar, byAttr('data-action', 'draft-response')), normText(get(bar, byAttr('data-state', 'loading')))]).toEqual([false, null, 'Loading the rest\u2026'])
    expect(seen.filter(o => o.queryKey[3] === 'item').map(o => [o.queryKey[4], o.enabled])).toContainEqual(['reply_blocked-0000000000000001', true])
  })

  const STEP = (phase: string, label: string, status: string, over: Rec = {}) => ({
    phase, label, status, card_count: 0, latest: null, wall_seconds: null, started_ms: null, ended_ms: null, need: null, arena_count: 0, ...over,
  })

  test('served framing_steps: Define and Design are two steps (a running Define never reads queued; its time ticks); each panel lists its cards and Arenas', () => {
    const anchor = NOW - 65_000
    const latest = { card_id: 't_def1', title: '[define] Spec', status: 'running', vendor: 'anthropic', model_short: 'opus', active_seconds: 10, anchor_epoch_ms: anchor }
    const framing_steps = [STEP('define', 'Define', 'running', { card_count: 2, latest, arena_count: 1 }), STEP('design', 'Design', 'pending')]
    const framing_cards = [card('t_def0', 'define'), card('t_def1', 'define', { status: 'running', active_seconds: 10, anchor_epoch_ms: anchor })]
    const arenas = [{ arena_id: 'a1', title: 'Spec shoot-out', status: 'judging', target: 'define', created_ms: null, candidate_count: 3 }, { arena_id: 'a2', title: 'Look', status: 'open', target: 'design', created_ms: null, candidate_count: 2 }]
    env3(ok(detailOf({ framing: { define: 'running', design: null }, framing_steps, framing_cards, arenas, actions: [] })))
    const m = mountArea('page')
    const tree = at(m, `${INSPECT}&unit=pr%3A42`)
    const st = steps(tree)
    expect([st.length, st.slice(0, 2).map(x => x[0]), st[1]?.[1]]).toEqual([6, ['define', 'design'], 'Design queued'])
    expect(st[0]?.[1]).toBe('Define running · 1m 15s')
    const defineTab = get(tree, n => n.props['role'] === 'tab' && n.props['data-stage'] === 'define')
    expect([get(defineTab, byAttr('data-glyph', 'spinner')).props['aria-label'], get(defineTab, hasCls('fc2-timer')).props['data-live']]).toEqual(['Define running', 'true'])
    const def = stagePanel(at(m, `${INSPECT}&unit=pr%3A42&stage=define`))
    expect([normText(get(def, hasCls('fc2-facts'))), findAll(def, hasCls('fc2-stage-sub')).map(h => normText(h.node))]).toEqual(['Mode: feature', ['Cards', 'Arenas']])
    expect(findAll(get(def, hasCls('fc2-stage-group')), hasCls('fc2-card')).map(h => h.node.props['data-id'])).toEqual(['t_def0', 't_def1'])
    expect([findAll(def, n => n.props['data-arena'] !== undefined).map(h => normText(h.node))]).toEqual([['judging Spec shoot-out 3 candidates']])
    const des = stagePanel(at(m, `${INSPECT}&unit=pr%3A42&stage=design`))
    expect(normText(des)).toBe('Design Starts when Define finishes. Arenas open Look 2 candidates')
    // Skipped Design with no card: its one idle line, no Mode.
    env3(ok(detailOf({ framing_steps: [STEP('define', 'Define', 'pass', { card_count: 1, wall_seconds: 754 }), STEP('design', 'Design', 'skipped')], actions: [] })))
    const ws = at(mountArea('page'), `${INSPECT}&stage=design`)
    expect([steps(ws).map(x => x[1]), normText(stagePanel(ws))]).toEqual([['Define done · 12m 34s', 'Design skipped'], 'Design Skipped: this workstream changes no user interface.'])
  })

  test('header: the served merged / closed change.state word; a hold action offers Type SHA instead at page density', () => {
    const hold = action({ label: 'Land #42', confirmation: 'hold_or_sha', pins: { expected_head_sha: 'abcdef0123456789' } })
    const closed = { ...UNIT, key: 'pr:43', change: { ...UNIT.change, state: 'closed' } }
    env3(ok(detailOf({ units: [{ ...UNIT, change: { ...UNIT.change, state: 'open' }, actions: [hold] }, closed] })))
    const m = mountArea('page')
    const state = (key: string) => find(get(at(m, `${INSPECT}&unit=${key}`), hasCls('fc2-insp-head')), hasCls('fc2-change-state'))
    expect([state('pr%3A42'), normText(state('pr%3A43')?.node)]).toEqual([null, 'closed'])
    const block = () => get(at(m, `${INSPECT}&unit=pr%3A42`), byAttr('aria-label', 'Owner action'))
    expect([find(block(), n => n.type === 'input'), normText(get(block(), byAttr('data-action', 'type-sha'))), normText(get(block(), hasCls('fc2-help')))])
      .toEqual([null, 'Type SHA instead', 'Merges change 42. Press and hold for 1 second.'])
    fire(find(block(), byAttr('data-action', 'type-sha')))
    const shaId = String(get(block(), byAttr('data-action', 'sha')).props['id'])
    expect([find(block(), byAttr('data-action', 'type-sha')), normText(get(block(), hasCls('fc2-label'))), m.focusLog.at(-1)])
      .toEqual([null, 'First 7 characters of the head SHA', shaId])
  })

  test('served Refresh gate and Re-check panel render in their stage panels (not the owner bar), also before a gate snapshot', () => {
    const refresh = action({ kind: 'refresh_gate', label: 'Refresh gate', endpoint: '/changes/acme-api/42/refresh-gate', pins: {} })
    const recheck = action({ kind: 'recheck_panel', label: 'Re-check panel', endpoint: '/panels/evaluate', pins: { workstream: WS } })
    const kinds = (n: unknown) => findAll(n, hasCls('fc2-act')).map(h => h.node.props['data-kind'])
    const show = (unit: Rec, stage: string) => {
      env3(ok(detailOf({ units: [{ ...UNIT, actions: [action(), refresh, recheck], ...unit }] })))
      const tree = at(mountArea('page'), `${INSPECT}&unit=pr%3A42&stage=${stage}`)
      return [kinds(stagePanel(tree)), kinds(get(tree, byAttr('aria-label', 'Owner action')))]
    }
    expect(show({}, 'merge_gate')).toEqual([['refresh_gate'], ['land_change']])
    expect(show({}, 'ai_verification')).toEqual([['recheck_panel'], ['land_change']])
    expect(show({}, 'build')).toEqual([[], ['land_change']])
    expect(show({ merge_gate: null }, 'merge_gate')).toEqual([['refresh_gate'], ['land_change']])
  })

  test('a null Merge Gate says Not started only while its served stage is pending; a merged unit reads as settled', () => {
    const NOT_STARTED = 'Not started. CI, reviews and branch freshness are checked after AI Verification.'
    const panel = (o: Rec, status: string) => {
      const flow = UNIT.stage_flow.map(s => (s.stage === 'merge_gate' ? { ...s, status } : s))
      env3(ok(detailOf({ units: [{ ...UNIT, actions: [], merge_gate: null, stage_flow: flow, ...o }] })))
      return normText(stagePanel(at(mountArea('page'), `${INSPECT}&unit=pr%3A42&stage=merge_gate`)))
    }
    const MERGED = 'Merge Gate Merged. The Merge Gate settled when this change landed.'
    expect([panel({ state: 'merged' }, 'pass'), panel({ state: 'merged' }, 'pending')]).toEqual([MERGED, MERGED])
    expect([panel({}, 'pass'), panel({}, 'running'), panel({}, 'warn')]).toEqual(['Merge Gate Merge Gate passed.', 'Merge Gate Merge Gate running.', 'Merge Gate Merge Gate needs attention.'])
    expect(panel({}, 'pending')).toBe(`Merge Gate ${NOT_STARTED}`)
    // The served settled gate of a merged unit renders its facts (no cells without a snapshot).
    const settled = { state: 'pass', method: 'squash', head_sha: 'abcdef0123456789abcdef', cells: [], snapshot_ms: null, stale: false }
    expect(panel({ state: 'merged', merge_gate: settled }, 'pass')).toBe('Merge Gate State passed Method squash Head abcdef012345 Checked — Merged. The Merge Gate settled when this change landed.')
    const cells = [{ key: 'ci', label: 'CI', value: '3 of 3', state: 'pass' }]
    expect(panel({ state: 'merged', merge_gate: { ...settled, cells } }, 'pass')).toBe('Merge Gate State passed Method squash Head abcdef012345 Checked — CI 3 of 3')
  })

  test('an investigation shows its report as plain text (GET /workstreams/{ws}/report); missing, error and other modes', async () => {
    const REPORT = { ok: true, exists: true, workstream: WS, filename: 'investigation.md', content: '# Findings\n<b>not html</b>', updated_at: null, size_bytes: 30, truncated: false, redacted: false }
    const view = (report: QueryResult, over: Rec = {}) => {
      v2Env({ workstream: o => (o.queryKey[4] === 'report' ? report : ok(detailOf({ mode: 'investigate', units: [], ...over }))), trail: ok(TRAIL), inbox: ok(INBOX) })
      const m = mountArea('page', { rest: () => REPORT })
      return { m, tree: at(m, INSPECT) }
    }
    const { m, tree } = view(ok(REPORT))
    const sec = get(tree, byAttr('data-section', 'report'))
    const pre = get(sec, n => n.type === 'pre')
    expect([normText(get(sec, hasCls('fc2-sec-head'))), pre.props['children'], pre.props['tabIndex'], find(sec, hasCls('fc2-note'))]).toEqual(['Report read-only investigation', REPORT.content, 0, null])
    expect([find(tree, byAttr('data-section', 'units')), normText(tree).includes('No delivery units yet.')]).toEqual([null, false])
    expect(await queryPath(m, o => o.queryKey[4] === 'report')).toEqual([`/workstreams/${WS}/report`])
    const notes = (r: Rec) => findAll(get(view(ok({ ...REPORT, ...r })).tree, byAttr('data-section', 'report')), hasCls('fc2-note')).map(h => normText(h.node))
    expect(notes({ truncated: true, redacted: true })).toEqual(['Truncated at 256 KiB; the end of the report is not shown.', 'Lines the information barrier restricts were withheld.'])
    const missing = get(view(ok({ ...REPORT, exists: false, content: null })).tree, byAttr('data-section', 'report'))
    expect(normText(get(missing, byAttr('data-state', 'empty')))).toBe('The investigation has not written its report yet. It appears here when the investigate card finishes.')
    const err = { data: undefined, isLoading: false, isError: true, error: { status: 403, body: { detail: 'The investigation report is not a regular file.' } } } as QueryResult
    expect(normText(get(get(view(err).tree, byAttr('data-section', 'report')), byAttr('data-state', 'error')))).toBe('The investigation report is not a regular file.')
    // Another mode, or a unit of an investigation, reads no report.
    seen = []
    const other = view(ok(REPORT), { mode: 'feature' }).tree
    expect([find(other, byAttr('data-section', 'report')), seen.some(o => o.queryKey[4] === 'report')]).toEqual([null, false])
  })

  test('X6: a bad/warn unit without an action or inbox item never says "Nothing needed from you"', () => {
    const rejected = { ...UNIT, key: 'pr:41', title: 'Rejected unit', state: 'attention', badge: 'Rejected', tone: 'bad', actions: [] }
    const waiting = { ...rejected, key: 'pr:43', tone: 'warn' }
    env3(ok(detailOf({ units: [UNIT, MERGED, rejected, waiting] })))
    for (const key of ['pr%3A41', 'pr%3A43']) {
      const tree = at(mountArea('page'), `${INSPECT}&unit=${key}`)
      expect([find(tree, byAttr('aria-label', 'Owner action')), normText(tree).includes('Nothing needed from you')]).toEqual([null, false])
    }
    expect(normText(get(at(mountArea('page'), `${INSPECT}&unit=pr%3A40`), hasCls('fc2-insp-calm')))).toBe('Nothing needed from you')
  })

  test('the default stage is the served featured_stage; &stage= still wins; an unknown one falls back to the furthest reached', () => {
    const selected = (unit: Rec, hash = '') => {
      env3(ok(detailOf({ units: [{ ...UNIT, ...unit }] })))
      return steps(at(mountArea('page'), `${INSPECT}&unit=pr%3A42${hash}`)).filter(s => s[2] === 'true').map(s => s[0])
    }
    expect(selected({ featured_stage: 'ai_verification' })).toEqual(['ai_verification'])
    expect(selected({ featured_stage: 'ai_verification' }, '&stage=build')).toEqual(['build'])
    expect(selected({ featured_stage: 'bogus' })).toEqual(['merge_gate'])
    expect(selected({})).toEqual(['merge_gate'])
  })

  test('workstream header: a quiet audit link, the workstream menu (Archive, no "Open in Workstreams"); zero-unit copy follows the design gate', () => {
    env3(ok(detailOf({ audit_count: 3 })))
    const m = mountArea('page')
    const head = () => get(at(m, INSPECT), hasCls('fc2-insp-head'))
    const audit = get(head(), hasCls('fc2-audit-link'))
    expect([normText(audit), audit.props['href']]).toEqual(['3 audit findings \u2197', `/factonio?tab=ledger&preset=flagged&workstream=${WS}`])
    fire(find(head(), byAttr('data-action', 'ws-menu')))
    expect(findAll(head(), byAttr('role', 'menuitem')).map(h => normText(h.node))).toEqual(['Archive'])
    // A unit header carries neither; without audit findings the workstream header has no link.
    env3()
    const unitHead = get(at(mountArea('page'), `${INSPECT}&unit=pr%3A42`), hasCls('fc2-insp-head'))
    expect([find(unitHead, hasCls('fc2-audit-link')), find(unitHead, byAttr('data-action', 'ws-menu'))]).toEqual([null, null])
    expect(find(get(at(mountArea('page'), INSPECT), hasCls('fc2-insp-head')), hasCls('fc2-audit-link'))).toBeNull()
    const empty = (framing: Rec) => { env3(ok(detailOf({ units: [], framing }))); return normText(panel(at(mountArea('page'), INSPECT))) }
    expect(empty({ define: 'done', design: 'awaiting' })).toContain('Units appear when the design is approved.')
    const framing = empty({ define: 'running', design: null })
    expect([framing.includes('No delivery units yet.'), framing.includes('Units appear when the design is approved.')]).toEqual([true, false])
  })

  test('an Archive confirmation opened for one workstream never carries over to the next cached Inspector', async () => {
    v2Env({ workstream: o => ok(detailOf({ ...summary(String(o.queryKey[3])), units: [] })), trail: ok(TRAIL), inbox: ok(INBOX) })
    const m = mountArea('page', { rest: () => ({ ok: true }) })
    const head = (ws: string) => get(at(m, `#/factonio?tab=work&ws=${ws}`), hasCls('fc2-insp-head'))
    head('ws-b')
    fire(find(head('ws-a'), byAttr('data-action', 'ws-menu')))
    fire(find(head('ws-a'), byAttr('data-action', 'ws-archive')))
    expect(find(head('ws-a'), byAttr('data-action', 'confirm-archive'))).not.toBeNull()
    const b = head('ws-b')
    expect([normText(get(b, hasCls('fc2-view-title'))), find(b, byAttr('data-action', 'confirm-archive')), find(b, byAttr('role', 'menu'))]).toEqual(['Title of ws-b', null, null])
    await tick()
    expect(m.posts().filter(r => r.path.endsWith('/archive'))).toEqual([])
    fire(find(head('ws-b'), byAttr('data-action', 'ws-menu')))
    fire(find(head('ws-b'), byAttr('data-action', 'ws-archive')))
    fire(find(head('ws-b'), byAttr('data-action', 'confirm-archive')))
    await tick()
    expect(m.posts().filter(r => r.path.endsWith('/archive')).map(r => r.path)).toEqual(['/workstreams/ws-b/archive'])
  })

  test('unknown workstream (404) and unknown unit; loading and unsupported', () => {
    const notFound = { data: undefined, isLoading: false, isError: true, error: new Error('404: {"detail":{"code":"not_found","message":"No such workstream."}}') } as QueryResult
    env3(notFound)
    const m = mountArea('page')
    const tree = at(m, INSPECT)
    expect(normText(get(tree, byAttr('data-empty', 'not-found')))).toBe('That workstream is not here Back to Work')
    fire(find(tree, byAttr('data-action', 'back-to-work')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work')
    env3()
    expect(normText(get(at(mountArea('page'), `${INSPECT}&unit=pr%3A99`), byAttr('data-empty', 'not-found')))).toBe('That unit is not in this workstream Back to Work')
    env3(LOADING)
    expect(get(get(at(mountArea('page'), INSPECT), hasCls('fc2-inspector')), hasCls('fc2-state')).props['data-state']).toBe('loading')
    env3(ok(detailOf()), ['v2_inbox'])
    expect(normText(get(get(at(mountArea('page'), INSPECT), hasCls('fc2-inspector')), byAttr('data-state', 'unsupported')))).toStartWith('The Unit Inspector needs a newer Factonio backend.')
  })

  test('opening the Inspector posts POST /v2/refresh {workstream} once per 60 s, only when v2_refresh is served', async () => {
    env3()
    const m = mountArea('page', { rest: () => ({ summaries_kicked: true, gate_refresh_kicked: true }) })
    for (let i = 0; i < 3; i++) at(m, `${INSPECT}&unit=pr%3A42`)
    at(m, INSPECT)
    await tick()
    expect(m.posts()).toEqual([{ path: '/v2/refresh', opts: { method: 'POST', body: { workstream: WS } } }])
    env3(ok(detailOf()), CAPS.filter(c => c !== 'v2_refresh'))
    const off = mountArea('page', { rest: () => ({}) })
    at(off, INSPECT)
    await tick()
    expect(off.posts()).toEqual([])
  })
})

// --- Specialist reviews (#471) ---------------------------------------------------------------------------------

const HEAD_A = '4c1d9e27a0b35f6e8d21c0a947be3315f2d6a8c4'
const HEAD_B = '9e07b51c3d48a2f17b6059ce4d1a8f03e7c2b596'
const REV = '3fa94c18e7b2d05a6c4f19b83e7d2a10c5f6b9e847d3a2c1b0f9e8d7c6b5a493'
const SR_CAPS = [...CAPS, 'specialist_reviewers']
const reviewer = (id: string, name: string, role: string, state: string, label: string, tone: string, over: Rec = {}) => ({
  id, name, role, state, label, tone, verdict: null, reason: null, findings: [], model: { provider: 'anthropic', model: 'claude-sonnet-4-5', reasoning_effort: null, source: 'inherit:global' },
  card_id: null, head_sha: HEAD_A, brief_sha256: `${id.slice(0, 2)}${'0'.repeat(62)}`, action: null, ...over,
})
const SDK_REJECT = reviewer('sdk-compat', 'SDK compatibility', 'required', 'reject', 'Rejected', 'bad', {
  verdict: 'reject', card_id: 't_8c41f0a2', reason: 'A public method was removed without a deprecation entry.',
  findings: ['LegacyClient.fetch_all() is gone; the base branch exports it.', '<b>CHANGELOG.md</b> has no deprecation entry.'], action: 'Countersign it as an intended break, or restore the method and verify again.',
})
const MAINT_RUNNING = reviewer('maintainability', 'Maintainability', 'advisory', 'pending', 'Running', 'info', { card_id: 't_b7e2d915', model: { provider: 'openai', model: 'gpt-5.1-codex', reasoning_effort: null, source: 'specialist:maintainability' } })
const WHY = { name: 'why', label: 'Why', type: 'multiline', required: true, max_length: 4000 }
const SR_PINS = { repo: 'acme-api', change_id: 42, expected_head_sha: HEAD_A, specialist_reviewer_ids: ['sdk-compat'], policy_revision: REV, base_branch: 'main' }
const COUNTERSIGN_SR = action({ kind: 'countersign_specialists', label: 'Countersign 1 specialist review', consequence_label: 'Accepts the failing required specialist reviews (sdk-compat) of change 42.', endpoint: '/countersign', pins: SR_PINS, inputs: [WHY], confirmation: 'confirm', accepts_idempotency_key: true })
const roundOf = (index: number | null, head: string | null) => ({ id: `d_r${String(index)}`, index, ts: null, head_sha: head, base_branch: 'main', policy_revision: REV, pr_number: 42, branch: null, workstream: WS, rostered: true })
const review = (over: Rec = {}) => ({
  state: 'blocked', label: 'Blocked', tone: 'bad', reason: 'SDK compatibility rejected this Change.', policy_revision: REV, head_sha: HEAD_A, base_branch: 'main',
  round: roundOf(2, HEAD_A), countersignable: true, failing_reviewer_ids: ['sdk-compat'], countersign_id: null, reviewers: [SDK_REJECT, MAINT_RUNNING], history: [], actions: [COUNTERSIGN_SR], ...over,
})
const SR_ITEM = { id: 'specialist_rejection-1', kind: 'specialist_rejection', needs_you: true, title: 'Retry budget', sentence: 'A required specialist reviewer rejected this unit or was inconclusive; countersign the failing reviews or fix the Change.',
  context: 'SDK compatibility rejected this Change.', workstream: WS, unit_key: 'pr:42', repo: 'acme-api', card_id: null, created_ms: null, deep_link: '', actions: [COUNTERSIGN_SR] }

describe('Unit Inspector: Specialist reviews', () => {
  const envSr = (rv: unknown, { caps = SR_CAPS, items = [] as unknown[], unit = {} as Rec } = {}) => v2Env({
    workstream: ok(detailOf({ units: [{ ...UNIT, actions: [], specialist_review: rv, ...unit }, MERGED] })), trail: ok(TRAIL), inbox: ok({ ...INBOX, items }),
  }, caps)
  const open = (m = mountArea('page')) => at(m, `${INSPECT}&unit=pr%3A42`)
  const section = (tree: unknown) => find(tree, byAttr('data-section', 'specialist-reviews'))?.node ?? null
  const rows = (n: HostNode) => findAll(n, hasCls('fc2-sr')).map(h => h.node)
  const head = (r: HostNode) => normText(get(r, hasCls('fc2-card')))

  test('its own section after the stage panel and before History; the AI Verification panel lists no specialist', () => {
    envSr(review())
    const tree = open()
    const sec = must(section(tree))
    expect([sec.props['aria-labelledby'], normText(get(sec, hasCls('fc2-sec-head')))]).toEqual(['fc2-sr-h', 'Specialist reviews separate from Code Check, Behavior Check and the Verification Panel'])
    const all = findAll(tree, () => true).map(h => h.node)
    const order = [hasCls('fc2-stage-panel'), byAttr('data-section', 'specialist-reviews'), byAttr('data-section', 'history')].map(p => all.findIndex(p))
    expect(order.every((i, k) => i >= 0 && (k === 0 || i > (order[k - 1] ?? -1)))).toBe(true)
    const ai = get(at(mountArea('page'), `${INSPECT}&unit=pr%3A42&stage=ai_verification`), n => n.props['id'] === 'fc2-stage-panel')
    expect(normText(ai)).not.toContain('SDK compatibility')
  })

  test('state badge and sentence, round · head · required revision, then one row per reviewer as served', () => {
    envSr(review())
    const sec = must(section(open()))
    const state = get(sec, hasCls('fc2-sr-state'))
    expect([get(state, hasCls('fc2-badge')).props['data-tone'], normText(state)]).toEqual(['bad', 'Blocked SDK compatibility rejected this Change.'])
    expect(normText(get(sec, hasCls('fc2-facts')))).toBe('Round 2 head 4c1d9e27a0b3 required revision 3fa94c18e7b2')
    const [sdk, maint] = rows(sec)
    expect([head(must(sdk)), head(must(maint))]).toEqual(['Rejected SDK compatibility required anthropic · claude-sonnet-4-5', 'Running Maintainability advisory openai · gpt-5.1-codex'])
    expect([get(must(sdk), hasCls('fc2-card-status')).props['data-tone'], find(must(maint), byAttr('data-glyph', 'spinner')) !== null]).toEqual(['bad', true])
    const findings = get(must(sdk), hasCls('fc2-sr-findings'))
    expect([findings.props['aria-label'], findAll(findings, n => n.type === 'li').map(h => normText(h.node))]).toEqual(['Findings of SDK compatibility', ['LegacyClient.fetch_all() is gone; the base branch exports it.', '<b>CHANGELOG.md</b> has no deprecation entry.']])
    expect([normText(get(must(sdk), hasCls('fc2-sr-reason'))), normText(get(must(sdk), hasCls('fc2-sr-next')))]).toEqual([String(SDK_REJECT['reason']), String(SDK_REJECT['action'])])
  })

  test('Details opens the ID, Card, head and brief digest; a verdict that differs from the status shows as a chip', () => {
    envSr(review({ reviewers: [reviewer('sdk-compat', 'SDK compatibility', 'required', 'stale', 'Stale', 'warn', { verdict: 'pass', card_id: 't_8c41f0a2', action: 'Run a full Verify on this head.' })], actions: [], countersignable: false }))
    const m = mountArea('page')
    let tree = open(m)
    const row = must(rows(must(section(tree)))[0])
    expect([normText(get(row, byAttr('data-chip', 'verdict'))), normText(get(row, hasCls('fc2-sr-next')))]).toEqual(['pass', 'Run a full Verify on this head.'])
    fire(find(row, hasCls('fc2-disc-btn')))
    tree = open(m)
    expect(normText(get(must(section(tree)), hasCls('fc2-kv')))).toBe(`ID sdk-compat Card t_8c41f0a2 Head 4c1d9e27a0b3 Brief digest sd0000000000`)
    expect(find(must(section(tree)), hasCls('fc2-act'))).toBeNull()
  })

  test('the served countersign is the one filled control: it requires Why and posts the served pins', async () => {
    envSr(review())
    const m = mountArea('page', { rest: () => ({ ok: true }) })
    let tree = open(m)
    const acts = get(must(section(tree)), hasCls('fc2-sr-acts'))
    expect([get(acts, hasCls('fc2-acts')).props['data-emphasis'], findAll(acts, hasCls('fc2-act')).map(h => h.node.props['data-kind'])]).toEqual(['primary', ['countersign_specialists']])
    fire(find(acts, byAttr('data-action', 'open-confirm')))
    tree = open(m)
    fire(find(must(section(tree)), byAttr('data-action', 'confirm')))
    await tick()
    tree = open(m)
    const signs = () => m.posts().filter(p => p.path === '/countersign')
    expect([signs(), normText(get(must(section(tree)), byAttr('role', 'alert')))]).toEqual([[], 'Why is required.'])
    ;(get(must(section(tree)), byAttr('name', 'why')).props['onChange'] as (e: unknown) => void)({ target: { value: 'Intended break.' } })
    tree = open(m)
    fire(find(must(section(tree)), byAttr('data-action', 'confirm')))
    await tick()
    const sent: unknown[] = signs().map(p => [p.path, { ...(p.opts?.body as Rec), idempotency_key: 'k' }])
    expect(sent).toEqual([['/countersign', { ...SR_PINS, why: 'Intended break.', confirmed: true, idempotency_key: 'k' }]])
  })

  test('countersigned: the record line and the served Revoke countersign, never a countersign', () => {
    const revoke = action({ kind: 'revoke_countersign', label: 'Revoke countersign', endpoint: '/countersign', pins: { repo: 'acme-api', change_id: 42, revoke: 'd_5e2a91c07b3f' }, inputs: [WHY], confirmation: 'confirm' })
    envSr(review({ state: 'countersigned', label: 'Countersigned', tone: 'info', countersignable: false, countersign_id: 'd_5e2a91c07b3f', actions: [revoke] }))
    const sec = must(section(open()))
    expect(normText(get(sec, byAttr('data-countersign', 'd_5e2a91c07b3f')))).toBe('Countersigned by the owner · record d_5e2a91c07b3f')
    expect([findAll(sec, hasCls('fc2-act')).map(h => h.node.props['data-kind']), get(sec, hasCls('fc2-acts')).props['data-emphasis']]).toEqual([['revoke_countersign'], undefined])
  })

  test('a late result sits under the round and head it reviewed, never among the current rows; no round reads No round', () => {
    const late = reviewer('maintainability', 'Maintainability', 'advisory', 'reject', 'Rejected', 'bad', { verdict: 'reject', reason: 'The retry loop is duplicated.' })
    envSr(review({ round: roundOf(3, HEAD_B), head_sha: HEAD_B, actions: [], reviewers: [{ ...MAINT_RUNNING, head_sha: HEAD_B }], history: [{ ...roundOf(2, HEAD_A), reviewers: [late] }] }))
    const sec = must(section(open()))
    expect(rows(get(sec, hasCls('fc2-sr-list'))).map(head)).toEqual(['Running Maintainability advisory openai · gpt-5.1-codex'])
    const past = get(sec, hasCls('fc2-sr-round'))
    expect([normText(get(past, n => n.type === 'h4')), rows(past).map(r => normText(get(r, hasCls('fc2-sr-reason'))))]).toEqual(['Earlier round 2 · head 4c1d9e27a0b3 · not the current head', ['The retry loop is duplicated.']])
    envSr(review({ round: null, actions: [], countersignable: false }))
    expect(normText(get(must(section(open())), hasCls('fc2-facts')))).toBe('No round required revision 3fa94c18e7b2')
  })

  test('a needs-you specialist rejection: the owner block shows the served sentence and Go to Specialist reviews, no second control', () => {
    envSr(review(), { items: [SR_ITEM] })
    const m = mountArea('page')
    let tree = open(m)
    const block = get(tree, byAttr('aria-label', 'Owner action'))
    expect([block.props['data-lane'], normText(block), findAll(block, hasCls('fc2-act'))]).toEqual(['needs_you', `${SR_ITEM.sentence} Go to Specialist reviews`, []])
    env.scrolls.length = 0
    fire(find(block, byAttr('data-action', 'open-specialist-reviews')))
    tree = open(m)
    expect([env.scrolls.at(-1), m.focusLog.at(-1)]).toEqual(['fc2-sr', 'fc2-sr'])
    // Running reviews alone are no needs-you item: the block stays calm.
    envSr(review({ state: 'blocked', reviewers: [MAINT_RUNNING], actions: [], countersignable: false }), { unit: { tone: 'info', badge: 'Verifying' } })
    expect(normText(get(open(), hasCls('fc2-insp-calm')))).toBe('Nothing needed from you')
  })

  test('a sidebar link to ?section=specialist_reviews scrolls to and focuses the section once it mounts', () => {
    envSr(review())
    env.scrolls.length = 0
    const m = mountArea('page')
    at(m, `${INSPECT}&unit=pr%3A42&section=specialist_reviews`)
    expect([section(at(m, `${INSPECT}&unit=pr%3A42&section=specialist_reviews`)) !== null, env.scrolls.at(-1), m.focusLog.at(-1)]).toEqual([true, 'fc2-sr', 'fc2-sr'])
    // Without the section the unit opens at its top (no jump).
    env.scrolls.length = 0
    const plain = mountArea('page')
    at(plain, `${INSPECT}&unit=pr%3A42`)
    expect([env.scrolls.includes('fc2-sr'), plain.focusLog.includes('fc2-sr')]).toEqual([false, false])
  })

  test('nothing applies (null review) or an older backend: no section', () => {
    envSr(null)
    expect(section(open())).toBeNull()
    envSr(review(), { caps: CAPS })
    expect(section(open())).toBeNull()
  })
})

function must0<T>(xs: readonly T[]): T {
  const x = xs[0]
  if (x === undefined) throw new Error('empty')
  return x
}

describe('Workstream view: pause and resume (served `paused` and `pause`)', () => {
  const PAUSE_CAPS = [...CAPS, 'workstream_pause', 'workstream_resume']
  const TAX = { ...TAXONOMY, decision_types: [{ code: 'publish_change', label: 'Change published' }], card_phases: [{ code: 'verify-code', label: 'Code Check' }] }
  const PAUSE = {
    decision_id: 'd_p1', paused_at_ms: NOW - 12 * 60_000, actor: 'tozes', why: null, pending_decisions: 2, review_href: `/factonio?tab=ledger&preset=flagged&workstream=${WS}`,
    running: [{ card_id: 't_build2', phase: 'build', title: 'Build round 2', branch: 'feat/retry-budget', head_sha: '5b7d3f0123456789' }],
    held: ['t_code1', 't_gone1', 't_gone2'],
    forge_operations: [{ card_id: 't_build1', kind: 'publish_change', url: 'https://forge.example/acme/api/pull/42', head_sha: 'abcdef0123456789' },
      { card_id: null, kind: 'push', url: null, head_sha: null }],
  }
  const PAUSED = { paused: true, status: 'waiting', status_label: 'Paused', tone: 'muted', pause: PAUSE }
  const RUNNING = { paused: false, pause: null }
  const envP = (over: Rec, caps: string[] = PAUSE_CAPS) => {
    const detail = { current: detailOf(over) }
    v2Env({ workstream: () => ok(detail.current), trail: ok(TRAIL), inbox: ok(INBOX), taxonomy: ok(TAX), workstreams: ok(listOf([summary(WS, over)])) }, caps)
    return detail
  }
  /** Answers only the pause / resume POSTs (the Inspector's own POST /v2/refresh gets `{}`). */
  const owner = (fn: () => unknown) => (path: string) => (/\/(pause|resume)$/.test(path) ? fn() : {})
  const ownerPosts = (m: Mounted) => m.posts().filter(r => /\/(pause|resume)$/.test(r.path))
  const head = (m: Mounted) => get(at(m, INSPECT), hasCls('fc2-insp-head'))
  const act = (tree: unknown, action: string) => find(tree, byAttr('data-action', action))
  const summaryOf = (tree: unknown) => get(tree, byAttr('data-state', 'paused'), 'pause summary')
  const RESUMED = { ok: true, workstream: WS, paused: false, already_resumed: false, resume_incomplete: false, decision_id: 'd_r1',
    released: ['t_code1', 't_gone1'], unblocked: [], invalidated: [{ card_id: 't_build1', reason: 'The branch head moved from abcdef0 to 9f8e7d6.' }],
    started: [{ card_id: 't_new', phase: 'verify-code' }], incomplete: [], pending_decisions: 2, next_steps: ['Land change 42 when its checks pass.'], warnings: [] }

  test('running: the header offers Pause before the menu, the menu Pause above Archive; nothing with paused null or without capabilities', () => {
    envP(RUNNING)
    const m = mountArea('page')
    const meta = get(head(m), hasCls('fc2-insp-meta'))
    expect(findAll(meta, n => typeof n.props['data-action'] === 'string').map(h => h.node.props['data-action'])).toEqual(['pause', 'ws-menu'])
    fire(act(head(m), 'ws-menu'))
    expect(findAll(head(m), byAttr('role', 'menuitem')).map(h => normText(h.node))).toEqual(['Pause', 'Archive'])
    expect(find(at(m, INSPECT), hasCls('fc2-pause'))).toBeNull()
    for (const [over, caps] of [[{ paused: null, pause: null }, PAUSE_CAPS], [RUNNING, CAPS]] as const) {
      envP(over, caps)
      const n = mountArea('page')
      fire(act(head(n), 'ws-menu'))
      expect([act(head(n), 'pause'), findAll(head(n), byAttr('role', 'menuitem')).map(h => normText(h.node))]).toEqual([null, ['Archive']])
    }
  })

  test('Pause from the header: the confirmation under the header hides the button; Cancel returns focus; confirm posts, refetches and focuses the summary', async () => {
    const detail = envP(RUNNING)
    const m = mountArea('page', { rest: owner(async () => { detail.current = detailOf(PAUSED); return { ok: true } }) })
    fire(act(head(m), 'pause'))
    let tree = at(m, INSPECT)
    const box = get(tree, byAttr('data-state', 'confirm'))
    expect([act(head(m), 'pause'), get(box, byAttr('role', 'group')).props['aria-label'], m.focusLog.at(-1)]).toEqual([null, `Pause Title of ${WS}`, 'Pause'])
    fire(act(tree, 'cancel-pause'))
    tree = at(m, INSPECT)
    expect([find(tree, byAttr('data-state', 'confirm')), act(head(m), 'pause') === null, m.focusLog.at(-1), ownerPosts(m)]).toEqual([null, false, 'Pause', []])
    // The menu's Pause opens the same confirmation; Escape hands focus back to the menu button.
    fire(act(head(m), 'ws-menu'))
    fire(act(head(m), 'ws-pause'))
    tree = at(m, INSPECT)
    keydown(get(get(tree, byAttr('data-state', 'confirm')), byAttr('role', 'group')), 'Escape')
    tree = at(m, INSPECT)
    expect([find(tree, byAttr('data-state', 'confirm')), m.focusLog.at(-1)]).toEqual([null, `Actions for Title of ${WS}`])
    fire(act(head(m), 'pause'))
    fire(act(at(m, INSPECT), 'confirm-pause'))
    await tick()
    tree = at(m, INSPECT)
    expect([ownerPosts(m), m.client.invalidated, env.notifications]).toEqual([[{ path: `/workstreams/${WS}/pause`, opts: { method: 'POST', body: { confirmed: true } } }], ['factonio/v2'], []])
    expect([normText(get(summaryOf(tree), n => n.type === 'h3')), m.focusLog.at(-1), find(tree, byAttr('data-outcome', 'pause'))]).toEqual(['Paused', 'fc2-pause-h', null])
  })

  test('paused: the served summary with who and when, the four groups, the sent rows, the recall sentence and the full review link', () => {
    envP(PAUSED)
    const m = mountArea('page')
    const tree = at(m, INSPECT)
    const badge = get(head(m), hasCls('fc2-badge'))
    expect([normText(badge), find(badge, n => n.type === 'svg') === null, act(head(m), 'pause')]).toEqual(['Paused', false, null])
    const sum = summaryOf(tree)
    expect([sum.type, sum.props['aria-labelledby'], normText(get(sum, hasCls('fc2-pause-head')))]).toEqual(['section', 'fc2-pause-h', 'Paused tozes · 12m ago Resume'])
    expect(findAll(sum, n => n.type === 'h4').map(h => normText(h.node))).toEqual(['Still running · 1', 'Held · 3', 'Waiting for your decision · 2', 'Already sent to the forge · 2'])
    const groups = findAll(sum, hasCls('fc2-stage-group')).map(h => normText(h.node))
    expect(groups).toEqual([
      'Still running · 1 Build round 2 feat/retry-budget @ 5b7d3f012345 Not stopped. Each one finishes on its own and keeps its commit.',
      'Held · 3 [verify-code] t_code1 and 2 other cards Starts when you resume, if it still applies.',
      'Waiting for your decision · 2 They are listed in Needs you. You can still approve a design, countersign or add a note; that starts nothing. Publishing and landing are refused while paused.',
      'Already sent to the forge · 2 Change published [build] t_build1 abcdef012345 Open on the forge push Factonio cannot recall what was already sent.',
    ])
    expect(normText(sum)).toContain('No new card starts, and Factonio publishes and lands nothing, until you resume.')
    expect(normText(sum)).not.toMatch(/t_gone|d_p1|forge_operations|pending_decisions/)
    expect(findAll(sum, byAttr('data-action', 'open-forge')).length).toBe(1)
    fire(act(sum, 'open-forge'))
    const review = get(get(sum, hasCls('fc2-pause-foot')), n => n.type === 'a')
    // Exactly the served route, filters included: the Desktop builds no review URL of its own.
    expect([normText(review), review.props['href']]).toEqual(['Open the full review ↗', PAUSE.review_href])
    // The menu offers Resume, not Pause.
    fire(act(head(m), 'ws-menu'))
    expect(findAll(head(m), byAttr('role', 'menuitem')).map(h => normText(h.node))).toEqual(['Resume', 'Archive'])
  })

  test('paused with nothing to report: every group stays and says so; an unread decision count shows no number', () => {
    envP({ ...PAUSED, pause: { ...PAUSE, running: [], held: [], pending_decisions: 0, forge_operations: [] } })
    const sum = summaryOf(at(mountArea('page'), INSPECT))
    expect(findAll(sum, hasCls('fc2-stage-group')).map(h => normText(h.node))).toEqual(['Still running · 0 Nothing is running.', 'Held · 0 Nothing is held.',
      'Waiting for your decision · 0 Nothing is waiting for you.', 'Already sent to the forge · 0 Nothing was sent to the forge before the pause.'])
    envP({ ...PAUSED, pause: { ...PAUSE, held: ['t_gone1'], pending_decisions: null } })
    const unread = summaryOf(at(mountArea('page'), INSPECT))
    expect(findAll(unread, n => n.type === 'h4').map(h => normText(h.node)).slice(1, 3)).toEqual(['Held · 1', 'Waiting for your decision'])
    expect(normText(get(unread, hasCls('fc2-cards')))).toContain('Build round 2')
    expect(normText(findAll(unread, hasCls('fc2-stage-group'))[1]?.node)).toContain('1 card')
  })

  test('Resume from the summary: the confirmation inside it; the served result lists until Close; nothing approved', async () => {
    const detail = envP(PAUSED)
    const m = mountArea('page', { rest: owner(async () => { detail.current = detailOf({ ...RUNNING, status: 'needs_you' }); return RESUMED }) })
    fire(act(summaryOf(at(m, INSPECT)), 'resume'))
    let tree = at(m, INSPECT)
    const sum = summaryOf(tree)
    expect([act(sum, 'resume'), get(sum, byAttr('role', 'group')).props['aria-label'], m.focusLog.at(-1)]).toEqual([null, `Resume Title of ${WS}`, 'Resume'])
    fire(act(tree, 'confirm-resume'))
    await tick()
    tree = at(m, INSPECT)
    expect([ownerPosts(m).map(r => [r.path, r.opts?.body]), find(tree, byAttr('data-state', 'paused')), normText(get(head(m), hasCls('fc2-badge')))])
      .toEqual([[[`/workstreams/${WS}/resume`, { confirmed: true }]], null, 'Needs you'])
    const result = get(tree, byAttr('data-state', 'resumed'))
    expect(result.props['role']).toBe('status')
    expect(normText(result)).toBe('Resumed Close No approval was given. 2 decisions are still waiting in Needs you.'
      + ' Released · 2 [verify-code] t_code1 and 1 other card Held during the pause; starting now.'
      + ' Out of date · 1 [build] t_build1 The branch head moved from abcdef0 to 9f8e7d6.'
      + ' Started · 1 Code Check Verification for the current branch head. Next steps Land change 42 when its checks pass. All in Ledger ↗')
    expect(get(result, n => n.type === 'a').props['href']).toBe(`/factonio?tab=ledger&workstream=${WS}`)
    fire(act(result, 'close-result'))
    expect(find(at(m, INSPECT), byAttr('data-state', 'resumed'))).toBeNull()
  })

  test('an out-of-date check at an unchanged head shows its served reason, never a branch-head claim', async () => {
    const reason = "Resume starts a fresh full Verification round for this Card's Unit and head; this Card belongs to an earlier round that never completed."
    envP(PAUSED)
    const m = mountArea('page', { rest: owner(() => ({ ...RESUMED, released: [], started: [], invalidated: [{ card_id: 't_build1', reason }] })) })
    fire(act(summaryOf(at(m, INSPECT)), 'resume'))
    fire(act(at(m, INSPECT), 'confirm-resume'))
    await tick()
    const group = get(get(at(m, INSPECT), byAttr('data-state', 'resumed')), hasCls('fc2-stage-group'))
    expect(normText(group)).toBe(`Out of date · 1 [build] t_build1 ${reason}`)
  })

  test('a repeated or empty resume says so, without groups', async () => {
    for (const [answer, text] of [[{ ...RESUMED, already_resumed: true }, 'Resumed Close This workstream was already resumed. Nothing else was started. All in Ledger ↗'],
      [{ ...RESUMED, released: [], invalidated: [], started: [], pending_decisions: 0, next_steps: [], warnings: ['The inbox could not be read.'] },
        'Resumed Close No approval was given. Nothing was held, so nothing was released. Warnings The inbox could not be read. All in Ledger ↗']] as const) {
      envP(PAUSED)
      const m = mountArea('page', { rest: owner(() => answer) })
      fire(act(summaryOf(at(m, INSPECT)), 'resume'))
      fire(act(at(m, INSPECT), 'confirm-resume'))
      await tick()
      expect(normText(get(at(m, INSPECT), byAttr('data-state', 'resumed')))).toBe(text)
    }
  })

  test('a refused resume (409) keeps the served message verbatim in the summary, which stays with Resume offered', async () => {
    const message = `Resume of ${WS} (pause d_p1) could not finish: CI is pending on change 42.`
    envP(PAUSED)
    const m = mountArea('page', { rest: owner(() => Promise.reject({ status: 409, body: { detail: { ...RESUMED, ok: false, paused: true, resume_incomplete: true, blocked_by: 'resume_incomplete', code: 'conflict', error: message, message } } })) })
    fire(act(summaryOf(at(m, INSPECT)), 'resume'))
    fire(act(at(m, INSPECT), 'confirm-resume'))
    await tick()
    const sum = summaryOf(at(m, INSPECT))
    expect([normText(get(sum, byAttr('role', 'alert'))), normText(must(act(sum, 'confirm-resume'), 'confirm').node), find(at(m, INSPECT), byAttr('data-state', 'resumed'))])
      .toEqual([message, 'Resume', null])
    expect([env.notifications, m.client.invalidated]).toEqual([[{ kind: 'error', message }], ['factonio/v2']])
  })

  test('a unit of a paused workstream: its own badge, the served Paused status beside it and a note leading to the summary', () => {
    envP(PAUSED)
    const m = mountArea('page')
    const tree = at(m, `${INSPECT}&unit=pr%3A42`)
    const unitHead = get(tree, hasCls('fc2-insp-head'))
    expect(findAll(unitHead, hasCls('fc2-badge')).map(h => normText(h.node))).toEqual(['Ready to land', 'Paused'])
    expect([act(unitHead, 'pause'), find(tree, byAttr('data-state', 'paused'))]).toEqual([null, null])
    const note = get(tree, byAttr('data-note', 'paused'))
    expect([note.props['role'], normText(note)]).toEqual(['status', 'This workstream is paused. Factonio publishes and lands nothing until you resume it. Open the pause summary'])
    fire(act(note, 'open-pause'))
    expect(env.navigations.at(-1)).toBe(`/factonio?tab=work&ws=${WS}`)
    envP(RUNNING)
    expect(find(at(mountArea('page'), `${INSPECT}&unit=pr%3A42`), byAttr('data-note', 'paused'))).toBeNull()
  })

  test('the Work list card: Paused in its status slot; its menu pauses in place with the card outcome', async () => {
    envP(PAUSED)
    const card = (m: Mounted) => get(at(m, '#/factonio?tab=work'), hasCls('fc2-ws'))
    expect(normText(get(card(mountArea('page')), hasCls('fc2-badge')))).toBe('Paused')
    envP(RUNNING)
    const m = mountArea('page', { rest: owner(() => ({ ok: true, workstream: WS, paused: true, already_paused: false, decision_id: 'd_p1', running: [], held: ['t_code1'], pending_decisions: 0, forge_operations: [] })) })
    fire(act(card(m), 'ws-menu'))
    expect(findAll(card(m), byAttr('role', 'menuitem')).map(h => normText(h.node))).toEqual(['Pause', 'Archive'])
    fire(act(card(m), 'ws-pause'))
    fire(act(card(m), 'confirm-pause'))
    await tick()
    expect(normText(get(card(m), byAttr('data-outcome', 'pause'))))
      .toBe('Paused. No new card starts until you resume. Still running 0 Held 1 Waiting for your decision 0 Already sent to the forge 0 Open in page ↗ Close')
  })
})
