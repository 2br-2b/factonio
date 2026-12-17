// The open Unit's verification stages (rail verification clarity): a panel's served consensus and lane progress in
// place of per-check summaries, waiting vs not started, spinners only on served running items, the served Merge Gate
// word, lanes named by phase and lane number (no models, no panel re-check in the rail), one dashboard icon per
// address and the backend without the additive fields. One layout at every width.
// No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, beforeEach, describe, expect, spyOn, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, keydown, makeStorage, mountArea, normText } from './harness'

const { STYLES } = await import('../styles/styles')

type Rec = Record<string, unknown>

const S = 'sess_v'
const NOW = 1_800_000_000_000
const WIDTHS = [320] as const
const PANEL = 'vp_41a3ce9b2c'
const HEAD = 'a3ce9b2d17e5b40c'
const TAXONOMY = {
  version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [], inbox_kinds: [],
  stages: [{ code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }],
  card_phases: [{ code: 'build', label: 'Build' }, { code: 'verify-code', label: 'Code Check' }, { code: 'verify-behavior', label: 'Behavior Check' }],
  results: [{ code: 'pass', label: 'Pass', tone: 'ok' }, { code: 'reject', label: 'Reject', tone: 'bad' }, { code: 'pending', label: 'Pending', tone: 'warn' }, { code: 'inconclusive', label: 'Inconclusive', tone: 'warn' }],
  merge_states: [['not_started', 'Not started'], ['checking', 'Checking'], ['held', 'Held'], ['ready', 'Ready to merge'], ['merged', 'Merged']].map(([code, label]) => ({ code, label })),
}
const card = (id: string, phase: string, status: string, verdict: string | null, model: string, active: number | null, anchor: number | null = null) =>
  ({ id, phase, title: `[${phase}] ${id}`, status, verdict, vendor: model === 'gpt' ? 'openai' : 'xai', model_short: model, active_seconds: active, anchor_epoch_ms: anchor, panel_id: PANEL })
const round = (index: number, cards: Rec[], secs: number | null) => ({ index, started_ms: NOW - 9_000_000 + index * 1000, ended_ms: secs === null ? null : NOW, duration_seconds: secs,
  verdicts: Object.fromEntries(cards.filter(c => c['verdict'] !== null).map(c => [c['phase'], c['verdict']])), cards })
const build = (id: string) => ({ ...card(id, 'build', 'done', null, 'sonnet', 261), panel_id: null })
const EARLIER = [round(1, [build('b1'), card('c1', 'verify-code', 'done', 'reject', 'gpt', 140), card('d1', 'verify-behavior', 'done', 'pass', 'grok', 170)], 492),
  round(2, [build('b2'), card('c2', 'verify-code', 'done', 'pass', 'gpt', 120), card('d2', 'verify-behavior', 'done', 'reject', 'grok', 150)], 414),
  round(3, [build('b3')], 190), round(4, [build('b4')], 263)]
const lanes = (codeGrok: Rec, behaviorGrok: Rec) => [card('ca', 'verify-code', 'done', 'pass', 'gpt', 134), card('da', 'verify-behavior', 'done', 'pass', 'gpt', 186), codeGrok, behaviorGrok]
const QUEUED = lanes(card('cb', 'verify-code', 'ready', null, 'grok', null), card('db', 'verify-behavior', 'ready', null, 'grok', null))
const panelOf = (ls: Rec[], consensus: string, o: Rec = {}) => ({ id: PANEL, consensus, has_disagreement: false, dissent_lead: null, expected_lanes: 4,
  decided_lanes: ls.filter(l => l['verdict'] !== null).length, lanes: ls.map(l => ({ card_id: l['id'], phase: l['phase'], status: l['status'], verdict: l['verdict'], vendor: l['vendor'], model_short: l['model_short'] })), ...o })
const stage = (code: string, label: string, status: string, started: number | null = null, ended: number | null = null) => ({ stage: code, label, status, started_ms: started, ended_ms: ended })
const flow = (ai: string, gate: string) => [stage('build', 'Build', 'pass', NOW - 1_500_000, NOW - 1_239_000), stage('mechanical_verification', 'Mechanical Verification', 'pass', NOW - 1_230_000, NOW - 1_100_000),
  stage('ai_verification', 'AI Verification', ai), stage('merge_gate', 'Merge Gate', gate)]
const GATE = { state: 'pass', method: 'squash', head_sha: HEAD, snapshot_ms: NOW - 120_000, stale: false, ready_to_land: false, cells: [
  { key: 'ci', label: 'CI', state: 'ok', value: 'Passed' }, { key: 'reviews', label: 'Reviews', state: 'ok', value: 'Approved' }, { key: 'branch', label: 'Branch', state: 'ok', value: 'Up to date' }] }
const RECHECK = { kind: 'recheck_panel', label: 'Re-evaluate panel', consequence_label: "Recomputes consensus from the lanes' current verdicts. Starts no new checks.", enabled: true, disabled_reason: null,
  endpoint: '/panels/evaluate', method: 'POST', pins: { panel_id: PANEL, workstream: 'ws' }, inputs: [], confirmation: 'none', accepts_idempotency_key: false }
const check = (group: string, name: string) => ({ group, name, state: 'pass', url: null, repro_command: null, duration_seconds: 20 })
const CHECKS = [check('harness', 'tests'), check('harness', 'lint'), check('formal', 'Formal'), check('ci', 'test'), check('ci', 'lint')]

/** One Unit detail (`pr:41`) in the before case, with overrides. */
const detailUnit = (o: Rec = {}) => ({
  key: 'pr:41', title: 'Restore the search filter', state: 'gate_wait', spine: ['pass', 'pass', 'pending', 'pass'], badge: 'Pending', tone: 'muted',
  change: { forge: 'github', change_id: 41, url: null, head_sha: HEAD }, featured_stage: 'merge_gate', status_line: 'AI Verification · 2 of 4 lanes decided', active_seconds: 581,
  live_anchors_ms: [], need: null, fast_path: false, retry: null, checks: CHECKS, merge_gate: GATE, countersign: null, actions: [RECHECK], wall_seconds: 9000, anchor_epoch_ms: null,
  rounds: [...EARLIER, round(5, [build('b5'), ...QUEUED], null)], panel: panelOf(QUEUED, 'pending'), stage_flow: flow('pending', 'pass'), ...o,
})
const ws = (units: Rec[]) => ({ workstream: 'ws', title: 'Search filters', repo: 'acme', mode: 'feature', status: 'in_progress', status_label: 'In progress', tone: 'info',
  framing: { define: 'done', design: 'done' }, planned_units: 1, done_units: 0, running_count: 0, needs_you_count: 0, latest_activity_ms: 1, created_ms: 1, version: 'v', units })
const summary = (u: Rec) => Object.fromEntries(Object.entries(u).filter(([k]) => ['key', 'title', 'state', 'spine', 'badge', 'tone', 'change', 'featured_stage', 'status_line', 'active_seconds', 'live_anchors_ms', 'need'].includes(k)))
const LIST = (u: Rec) => ({ scope: 'session', next_cursor: null, has_more: false, total_count: 1, counts: { in_progress: 1 }, workstreams: [ws([summary(u)])] })

function serve(u: Rec) {
  const answers: Rec = { status: { ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: ['v2_inbox', 'v2_workstreams'], attention: { need_you_count: 0, running_count: 0, preview: [] } },
    'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: LIST(u), [`inbox/session/${S}`]: { scope: 'session', version: 'i', summary: { need_you_count: 0, running_count: 0, preview: [] }, items: [] },
    'workstream/ws': { ...ws([]), arenas: [], actions: [], framing_cards: [], audit_count: 0, units: [u] } }
  env.queryData = { v2: (o: UseQueryOptions<unknown>) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return (Object.hasOwn(answers, k) ? { data: answers[k], isLoading: false, isError: false } : { data: undefined, isLoading: true, isError: false }) as QueryResult
  } }
}

/** The unit's open override (this fixture serves no `activity`: closed by default). */
const OPENED = { 'rail.disclosure': [{ id: 'ws\u0000pr:41', open: true, status_at_toggle: '' }] }

/** The rail with `u` open (`_width` labels the case: one layout at every width). */
function open(u: Rec, _width: number): Mounted {
  serve(u)
  const m = mountArea('pane', { focused: S, storage: makeStorage(OPENED), rest: () => ({ ok: true }) })
  m.render()
  return m
}
const body = (m: Mounted) => get(m.render(), hasCls('fc2-u-body'))
const stageLi = (m: Mounted, code: string) => get(body(m), n => n.type === 'li' && n.props['data-stage'] === code, `stage ${code}`)
const stageBtn = (m: Mounted, code: string) => get(body(m), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === code)
const openStage = (m: Mounted, code: string) => { if (stageBtn(m, code).props['aria-expanded'] !== 'true') fire(find(body(m), n => n.props['data-action'] === 'stage' && n.props['data-stage'] === code)) }
const count = (hay: string, needle: string) => hay.split(needle).length - 1
const spinners = (n: unknown) => findAll(n, byAttr('data-glyph', 'spinner')).length

let clock: ReturnType<typeof spyOn<DateConstructor, 'now'>> | null = null
beforeEach(() => { clock = spyOn(Date, 'now').mockReturnValue(NOW) })
afterEach(() => {
  clock?.mockRestore()
  env.queryData = {}
  env.navigations.length = 0
})

describe('rail verification clarity', () => {
  test('a panel: consensus word and decided count once each, folded and open; undecided lanes visible folded; no per-check summary', () => {
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      expect([width, find(stageLi(m, 'ai_verification'), hasCls('fc2-sp-cells'))]).toEqual([width, null])
      // Folded: the panel line, then only the undecided lanes under their check, numbered among all of its lanes.
      const live = get(stageLi(m, 'ai_verification'), hasCls('fc2-sp-live'))
      expect(normText(live)).toBe('Consensus: Pending 2 of 4 lanes decided Code Check Lane 2 Queued — Behavior Check Lane 2 Queued —')
      expect(get(live, hasCls('fc2-pn-cons')).props['data-tone']).toBeUndefined()
      for (const state of ['folded', 'open']) {
        if (state === 'open') openStage(m, 'ai_verification')
        const all = normText(body(m))
        expect([width, state, count(all, 'Pending'), count(all, 'lanes decided')]).toEqual([width, state, 1, 1])
      }
      // Open: every lane in served order under its check as Lane 1, Lane 2 (parallel peers, never reruns), no model name.
      const lanes = findAll(get(body(m), hasCls('fc2-sp-peek')), hasCls('fc2-ln')).map(h => normText(h.node))
      expect(lanes).toEqual(['Lane 1 Pass 2m 14s', 'Lane 2 Queued —', 'Lane 1 Pass 3m 6s', 'Lane 2 Queued —'])
      expect([find(body(m), hasCls('fc2-ln-sub')), normText(body(m))]).toEqual([null, expect.not.stringMatching(/\b(gpt|grok|sonnet|openai|xai)\b|Rerun/)])
    }
  })

  test('missing lanes and the served dissent are said once; without the counts no count or shortfall is claimed', () => {
    const three = QUEUED.slice(0, 3).map(l => ({ ...l, status: 'done', verdict: 'pass', active_seconds: 100 }))
    const missing = detailUnit({ panel: { ...panelOf(three, 'inconclusive'), expected_lanes: 4 }, stage_flow: flow('warn', 'pass') })
    const dissent = detailUnit({ panel: panelOf(QUEUED, 'reject', { has_disagreement: true, dissent_lead: 'grok: the filter is dropped.' }), stage_flow: flow('fail', 'pass') })
    const silent = detailUnit({ panel: panelOf(QUEUED, 'reject', { has_disagreement: true }), stage_flow: flow('fail', 'pass') })
    const line = (m: Mounted) => get(stageLi(m, 'ai_verification'), hasCls('fc2-pn'))
    for (const width of WIDTHS) {
      expect(normText(line(open(missing, width)))).toBe('Consensus: Inconclusive 3 of 4 lanes decided 1 lane missing')
      // A disagreeing rejection reads red without a click, with the fixed copy: never the model-bearing dissent.
      const m = open(dissent, width)
      expect([normText(line(m)), get(line(m), hasCls('fc2-pn-cons')).props['data-tone']]).toEqual(['Consensus: Rejected 2 of 4 lanes decided A lane disagrees.', 'bad'])
      openStage(m, 'ai_verification')
      expect([count(normText(body(m)), 'A lane disagrees.'), count(normText(body(m)), 'grok: the filter is dropped.')]).toEqual([1, 0])
      expect(normText(line(open(silent, width)))).toBe('Consensus: Rejected 2 of 4 lanes decided A lane disagrees.')
      expect(normText(body(m))).not.toMatch(/Reject\b|Failed/)
    }
  })

  test('states: spinners on served running items, all on one rotation; waiting full-strength vs not started muted; red only for a newest-round failure', () => {
    const running = lanes(card('cb', 'verify-code', 'ready', null, 'grok', 900), card('db', 'verify-behavior', 'running', null, 'grok', 0, NOW - 37_000))
    const live = detailUnit({ state: 'running', panel: panelOf(running, 'pending'), rounds: [...EARLIER, round(5, [build('b5'), ...running], null)], stage_flow: flow('running', 'pass') })
    const plain = detailUnit({ panel: null, merge_gate: null, actions: [], checks: CHECKS.filter(c => c.group !== 'ci'), stage_flow: flow('pending', 'pending'),
      rounds: [round(1, [build('b5'), { ...card('ca', 'verify-code', 'done', 'pass', 'gpt', 134), panel_id: null }, { ...card('db', 'verify-behavior', 'ready', null, 'grok', null), panel_id: null }], null)] })
    for (const width of WIDTHS) {
      const before = open(detailUnit(), width)
      expect([width, spinners(body(before)), stageBtn(before, 'ai_verification').props['aria-label'], stageLi(before, 'ai_verification').props['data-tone']])
        .toEqual([width, 0, 'AI Verification Waiting', 'hold'])
      expect(find(stageLi(before, 'ai_verification'), n => n.props['data-tone'] === 'bad' || n.props['data-tone'] === 'warn')).toBeNull()
      const m = open(live, width)
      const ai = stageLi(m, 'ai_verification')
      const names = (n: unknown) => findAll(n, byAttr('data-glyph', 'spinner')).map(h => h.node.props['aria-label'] ?? h.node.props['aria-hidden'])
      expect([names(get(ai, hasCls('fc2-sp-row'))), names(get(ai, hasCls('fc2-sp-live'))), spinners(body(m)), findAll(body(m), byAttr('data-glyph', 'run'))])
        .toEqual([['AI Verification running'], ['true'], 2, []])
      const unitSpins = findAll(get(m.render(), hasCls('fc2-u')), byAttr('data-glyph', 'spinner'))
      expect([unitSpins.length, new Set(unitSpins.map(h => JSON.stringify(h.node.props['style']))).size]).toEqual([3, 1])
      // The queued lane has a recorded duration but neither a spinner nor a ticking timer.
      const queued = get(ai, n => n.props['data-id'] === 'cb')
      expect([spinners(queued), get(queued, hasCls('fc2-timer')).props['data-live'], normText(queued)]).toEqual([0, 'false', 'Lane 2 Queued 15m 0s'])
      const p = open(plain, width)
      expect([stageBtn(p, 'merge_gate').props['aria-label'], stageLi(p, 'merge_gate').props['data-tone'], get(stageBtn(p, 'merge_gate'), byAttr('data-glyph', 'ring')).props['aria-label']])
        .toEqual(['Merge Gate Not started', 'idle', 'Merge Gate not started'])
      openStage(p, 'ai_verification')
      expect(findAll(get(stageLi(p, 'ai_verification'), hasCls('fc2-sp-peek')), hasCls('fc2-ln')).map(h => normText(h.node))).toEqual(['Code Check Pass 2m 14s', 'Behavior Check Queued —'])
      const failed = open(detailUnit({ panel: panelOf(QUEUED, 'reject'), stage_flow: flow('fail', 'pass') }), width)
      expect([stageBtn(failed, 'ai_verification').props['aria-label'], get(stageBtn(failed, 'ai_verification'), byAttr('data-glyph', 'x')).props['aria-label']])
        .toEqual(['AI Verification Rejected', 'AI Verification rejected'])
    }
    // Waiting keeps full-strength text; only not started mutes, and reduced motion stops the spinner.
    expect(STYLES).toContain('.fc2-sp-stage[data-tone="hold"] .fc2-sp-name { color: var(--fc2-fg-0); font-weight: 500; }')
    expect(STYLES).toContain('.fc2-sp-stage[data-tone="idle"] .fc2-sp-state { color: var(--fc2-fg-1); font-weight: 400; }')
    expect(STYLES).toMatch(/prefers-reduced-motion: reduce\) \{[^}]*\{[^}]*\}\s*\.fc2-spin \{ animation: none; \}/)
  })

  test('check rows and gate cells: a running check card and running CI spin; queued, verdict and other gate cells keep their glyphs', () => {
    const solo = (c: Rec) => ({ ...c, panel_id: null })
    const unit = (behavior: Rec, ci: Rec) => detailUnit({ state: 'running', panel: null, actions: [], merge_gate: { ...GATE, state: 'running', cells: [ci, ...GATE.cells.slice(1)] }, stage_flow: flow('running', 'running'),
      rounds: [round(1, [build('b5'), solo(card('ca', 'verify-code', 'done', 'pass', 'gpt', 134)), solo(behavior)], null)] })
    const glyphs = (hits: { node: HostNode }[]) => hits.map(h => [normText(h.node), ...findAll(h.node, n => typeof n.props['data-glyph'] === 'string').map(g => g.node.props['data-glyph'])])
    const rows = (m: Mounted) => { openStage(m, 'ai_verification'); return glyphs(findAll(get(stageLi(m, 'ai_verification'), hasCls('fc2-sp-peek')), hasCls('fc2-ln'))) }
    const cells = (m: Mounted) => glyphs(findAll(get(stageLi(m, 'merge_gate'), hasCls('fc2-sp-cells')), hasCls('fc2-cell')))
    const running = open(unit(card('db', 'verify-behavior', 'running', null, 'grok', 0, NOW - 37_000), { key: 'ci', label: 'CI', state: 'info', value: 'Running' }), 320)
    expect([cells(running), rows(running)]).toEqual([[['CI Running', 'spinner'], ['Reviews Approved', 'dot'], ['Branch Up to date', 'dot']],
      [['Code Check Pass 2m 14s', 'dot'], ['Behavior Check Running 37s', 'spinner']]])
    const queued = open(unit(card('db', 'verify-behavior', 'ready', null, 'grok', null), { key: 'ci', label: 'CI', state: 'bad', value: 'Rejected' }), 320)
    expect([cells(queued)[0], rows(queued)]).toEqual([['CI Rejected', 'x'], [['Code Check Pass 2m 14s', 'dot'], ['Behavior Check Queued \u2014', 'ring']]])
  })

  test('only a running lane ticks: queued lanes with stale served anchors keep their recorded time (genuine 0 included) or —, folded and open', () => {
    const STALE = NOW - 1_000_000
    const ticks: (() => void)[] = []
    const interval = spyOn(globalThis, 'setInterval').mockImplementation(((fn: () => void) => { ticks.push(fn); return 0 }) as unknown as typeof setInterval)
    try {
      const ls = [card('ca', 'verify-code', 'done', 'pass', 'gpt', 134, STALE), card('da', 'verify-behavior', 'ready', null, 'gpt', 0, STALE),
        card('cb', 'verify-code', 'ready', null, 'grok', 17, STALE), card('db', 'verify-behavior', 'running', null, 'grok', 0, NOW - 37_000), card('ex', 'verify-code', 'todo', null, 'xai', null, STALE)]
      const unit = detailUnit({ state: 'running', panel: panelOf(ls, 'pending', { expected_lanes: 5 }), rounds: [...EARLIER, round(5, [build('b5'), ...ls], null)], stage_flow: flow('running', 'pass') })
      for (const width of WIDTHS) {
        const m = open(unit, width)
        const times = (state: string) => {
          if (state === 'open') openStage(m, 'ai_verification')
          const root = state === 'open' ? get(body(m), hasCls('fc2-sp-peek')) : get(stageLi(m, 'ai_verification'), hasCls('fc2-sp-live'))
          return findAll(root, hasCls('fc2-ln')).map(h => [h.node.props['data-id'], normText(get(h.node, hasCls('fc2-timer'))), get(h.node, hasCls('fc2-timer')).props['data-live']])
        }
        expect([width, times('folded')]).toEqual([width, [['cb', '17s', 'false'], ['ex', '—', 'false'], ['da', '0s', 'false'], ['db', '37s', 'true']]])
        clock?.mockReturnValue(NOW + 3_000)
        for (const t of ticks) t()
        expect([width, times('folded')]).toEqual([width, [['cb', '17s', 'false'], ['ex', '—', 'false'], ['da', '0s', 'false'], ['db', '40s', 'true']]])
        expect([width, times('open')]).toEqual([width, [['ca', '2m 14s', 'false'], ['cb', '17s', 'false'], ['ex', '—', 'false'], ['da', '0s', 'false'], ['db', '40s', 'true']]])
        clock?.mockReturnValue(NOW)
      }
    } finally {
      interval.mockRestore()
    }
  })

  test('Merge Gate: its word is the served merge_state label (green evidence while AI Verification is pending reads Held), never Passed', () => {
    const held = detailUnit({ merge_state: 'held', merge_gate: { ...GATE, state: 'pending' }, stage_flow: flow('pending', 'pending') })
    const ready = detailUnit({ state: 'done', merge_state: 'ready', merge_gate: { ...GATE, state: 'pending', ready_to_land: true }, panel: panelOf(QUEUED, 'pass'), stage_flow: flow('pass', 'pending') })
    const merged = detailUnit({ state: 'merged', merge_state: 'merged', panel: panelOf(QUEUED, 'pass'), stage_flow: flow('pass', 'pass') })
    for (const width of WIDTHS) {
      const row = stageBtn(open(held, width), 'merge_gate')
      expect([width, row.props['aria-label'], normText(get(row, hasCls('fc2-sp-name'))), normText(get(row, hasCls('fc2-sp-cells'))), get(row, byAttr('data-glyph', 'half')).props['aria-label']])
        .toEqual([width, 'Merge Gate Held', 'Merge Gate Held', 'CI Passed Reviews Approved Branch Up to date', 'Merge Gate held'])
      expect([stageBtn(open(ready, width), 'merge_gate').props['aria-label'], stageBtn(open(merged, width), 'merge_gate').props['aria-label']]).toEqual(['Merge Gate Ready to merge', 'Merge Gate Merged'])
      // The client never derives a landing word from served readiness (`Not ready to land` is gone).
      expect(normText(open(detailUnit(), width).render())).not.toContain('Not ready to land')
    }
  })

  test('Merge Gate evidence: each word carries its served cell tone; only an ok word is green (failed/running CI, blocked reviews, conflicts stay neutral)', () => {
    const cell = (key: string, label: string, state: string, value: string) => ({ key, label, state, value })
    const cases = [[cell('ci', 'CI', 'bad', 'Rejected'), cell('reviews', 'Reviews', 'bad', 'Changes requested'), cell('branch', 'Branch', 'bad', 'Conflicts')],
      [cell('ci', 'CI', 'info', 'Running'), cell('reviews', 'Reviews', 'warn', 'Pending'), cell('branch', 'Branch', 'warn', 'Behind')], GATE.cells]
    for (const width of WIDTHS) {
      for (const cells of cases) {
        const m = open(detailUnit({ merge_gate: { ...GATE, state: 'fail', cells }, stage_flow: flow('pending', 'fail') }), width)
        const rendered = findAll(get(stageLi(m, 'merge_gate'), hasCls('fc2-sp-cells')), hasCls('fc2-cell')).map(h => [normText(h.node), h.node.props['data-tone']])
        expect([width, rendered]).toEqual([width, cells.map(c => [`${c.label} ${c.value}`, c.state])])
      }
    }
    expect(STYLES).toContain('.fc2-sp-cells[data-stage="merge_gate"] > .fc2-cell > .fc2-cell-v { grid-row: 2; }')
    expect(STYLES).toContain('.fc2-sp-cells[data-stage="merge_gate"] > .fc2-cell[data-tone="ok"] > .fc2-cell-v { color: color-mix(in srgb, var(--fc2-ok) 53%, var(--fc2-fg-0)); }')
    expect(STYLES.match(/[^\n]*--fc2-ok\) 53%[^\n]*/g)?.filter(r => r.includes('fc2-cell-v') && !r.includes('[data-tone="ok"]'))).toEqual([])
  })

  test('the rail keeps no panel re-check and no earlier round\'s reruns: Re-evaluate panel stays in the Inspector; tables hold one row per round', () => {
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      for (const code of ['build', 'ai_verification']) openStage(m, code)
      expect([width, find(body(m), byAttr('data-kind', 'recheck_panel')), /Re-evaluate panel/.test(normText(body(m)))]).toEqual([width, null, false])
      // Earlier rounds 2, 3, 4 (with Build evidence) under one hairline; round 1 is counted in the Inspector.
      const build = get(stageLi(m, 'build'), hasCls('fc2-hist'))
      expect([normText(get(build, hasCls('fc2-hist-more'))), findAll(build, n => n.type === 'tr').length]).toEqual(['1 earlier round in the Inspector', 4])
      expect(m.posts()).toEqual([])
    }
  })

  test('no two dashboard icons in a Unit lead to the same address: line 2 is the Unit (open or folded), each stage row its stage', () => {
    const UNIT = '/factonio?tab=work&ws=ws&unit=pr%3A41'
    const STAGES = ['build', 'mechanical_verification', 'ai_verification', 'merge_gate']
    const hrefs = (m: Mounted) => findAll(get(m.render(), hasCls('fc2-u')), n => n.type === 'a').map(h => h.node.props['href'] as string)
    const toggleUnit = (m: Mounted) => fire(find(m.render(), byAttr('data-action', 'toggle-unit')))
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      const all = [UNIT, ...STAGES.map(code => `${UNIT}&stage=${code}`)]
      expect([width, hrefs(m), new Set(hrefs(m)).size]).toEqual([width, all, 5])
      for (const code of STAGES) openStage(m, code)
      expect([width, hrefs(m)]).toEqual([width, all])
      expect(keydown(stageLi(m, 'merge_gate'), 'Escape').prevented).toBe(true)
      expect([stageBtn(m, 'merge_gate').props['aria-expanded'], m.focusLog.at(-1)?.startsWith('Merge Gate'), hrefs(m)]).toEqual(['false', true, all])
      toggleUnit(m)
      expect([width, hrefs(m)]).toEqual([width, [UNIT]])
      toggleUnit(m)
      expect([width, hrefs(m)]).toEqual([width, all])
    }
  })

  test('sweep: no Failed, Consensus Reject or Review rejection in any text, title or aria-label; spinners only in running units', () => {
    const BANNED = /Failed|Consensus Reject|Review rejection/u
    const verifying = lanes(card('cb', 'verify-code', 'running', null, 'grok', 0, NOW - 9_000), card('db', 'verify-behavior', 'running', null, 'grok', 0, NOW - 37_000))
    const runningChecks = CHECKS.map(c => (c.group === 'harness' ? { ...c, state: 'running' } : c))
    const failingCi = { ...GATE, state: 'fail', cells: [{ key: 'ci', label: 'CI', state: 'bad', value: 'Rejected' }, ...GATE.cells.slice(1)] }
    const scenes: Record<string, Rec> = {
      verifying: detailUnit({ state: 'running', panel: panelOf(verifying, 'pending'), rounds: [...EARLIER, round(5, [build('b5'), ...verifying], null)], stage_flow: flow('running', 'running'), checks: [...CHECKS, { ...check('ci', 'e2e'), state: 'running' }], live_anchors_ms: [NOW - 9_000] }),
      building: detailUnit({ state: 'running', spine: ['running', 'running', 'pending', 'pending'], panel: null, merge_gate: null, checks: runningChecks, live_anchors_ms: [NOW - 9_000],
        rounds: [round(1, [{ ...card('b1', 'build', 'running', null, 'sonnet', 0, NOW - 9_000), panel_id: null }], null)], stage_flow: [stage('build', 'Build', 'running'), stage('mechanical_verification', 'Mechanical Verification', 'running'), ...flow('pending', 'pending').slice(2)] }),
      rejected: detailUnit({ state: 'attention', badge: 'Rejected', status_line: 'Rejected · a lane disagrees', panel: panelOf(QUEUED, 'reject', { has_disagreement: true }), stage_flow: flow('fail', 'pass') }),
      failingCi: detailUnit({ merge_state: 'held', merge_gate: failingCi, checks: [...CHECKS, { ...check('ci', 'e2e'), state: 'fail' }], stage_flow: flow('pass', 'fail') }),
    }
    // Every running stage, check, lane and the header spin; nothing spins in a unit that is not running.
    const SPINS: Record<string, number> = { verifying: 6, building: 9, rejected: 0, failingCi: 0 }
    for (const [name, u] of Object.entries(scenes)) {
      const m = open(u, 320)
      for (const code of ['build', 'mechanical_verification', 'ai_verification', 'merge_gate']) openStage(m, code)
      const tree = m.render()
      const said = findAll(tree, () => true).flatMap(h => [h.node.props['title'], h.node.props['aria-label']]).filter(v => typeof v === 'string')
      expect([name, [normText(tree), ...said].filter(t => BANNED.test(String(t)))]).toEqual([name, []])
      const units = findAll(tree, hasCls('fc2-u'))
      expect([name, units.map(h => [h.node.props['data-state'], spinners(h.node)])]).toEqual([name, [[u['state'], SPINS[name]]]])
    }
  })

  test('a backend without the additive fields renders every stage: the consensus word without a count; a pass Merge Gate without merge_state has no word', () => {
    const { expected_lanes: _e, decided_lanes: _d, ...legacyPanel } = panelOf(QUEUED, 'pending')
    const { ready_to_land: _r, ...legacyGate } = GATE
    for (const width of WIDTHS) {
      const m = open(detailUnit({ panel: legacyPanel, merge_gate: legacyGate, actions: [{ ...RECHECK, label: 'Re-check panel' }] }), width)
      expect(normText(get(stageLi(m, 'ai_verification'), hasCls('fc2-pn')))).toBe('Consensus: Pending')
      expect([stageBtn(m, 'merge_gate').props['aria-label'], normText(get(stageBtn(m, 'merge_gate'), hasCls('fc2-sp-state')))]).toEqual(['Merge Gate', ''])
      for (const code of ['build', 'mechanical_verification', 'ai_verification', 'merge_gate']) {
        openStage(m, code)
        expect([width, code, /undefined|NaN|\[object/.test(normText(body(m)))]).toEqual([width, code, false])
      }
    }
  })
})
