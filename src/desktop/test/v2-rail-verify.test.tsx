// The open Unit's verification stages (rail verification clarity): a panel's served consensus and lane progress in
// place of per-check summaries, waiting vs not started, spinners only on served running items, Merge Gate evidence vs
// readiness to land, lanes under check headings, `Earlier rounds (N)`, the Re-evaluate panel action, one Inspector
// link per address and the backend without the three additive fields. Each goal group runs at 320px and 560px.
// No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, beforeEach, describe, expect, spyOn, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { Mounted, QueryResult } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, keydown, makeStorage, mountArea, normText, tick } from './harness'

const { STYLES } = await import('../styles/styles')

type Rec = Record<string, unknown>

const S = 'sess_v'
const NOW = 1_800_000_000_000
const WIDTHS = [320, 560] as const
const PANEL = 'vp_41a3ce9b2c'
const HEAD = 'a3ce9b2d17e5b40c'
const TAXONOMY = {
  version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [], inbox_kinds: [],
  stages: [{ code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }],
  card_phases: [{ code: 'build', label: 'Build' }, { code: 'verify-code', label: 'Code Check' }, { code: 'verify-behavior', label: 'Behavior Check' }],
  results: [{ code: 'pass', label: 'Pass', tone: 'ok' }, { code: 'reject', label: 'Reject', tone: 'bad' }, { code: 'pending', label: 'Pending', tone: 'warn' }, { code: 'inconclusive', label: 'Inconclusive', tone: 'warn' }],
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

function withWidth(width: number) {
  ;(globalThis as Rec)['ResizeObserver'] = class {
    constructor(private readonly cb: (e: unknown[]) => void) {}
    observe() { this.cb([{ contentRect: { width } }]) }
    disconnect() { /* nothing to release */ }
  }
}

/** The rail at `width` with `u` open. */
function open(u: Rec, width: number): Mounted {
  withWidth(width)
  serve(u)
  const m = mountArea('pane', { focused: S, storage: makeStorage({ 'rail.open': ['ws\u0000pr:41'] }), rest: () => ({ ok: true }) })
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
  Reflect.deleteProperty(globalThis, 'ResizeObserver')
})

describe('rail verification clarity', () => {
  test('a panel: consensus word and decided count once each, folded and open; undecided lanes visible folded; no per-check summary', () => {
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      const cells = normText(get(stageLi(m, 'ai_verification'), hasCls('fc2-sp-cells')))
      expect([width, cells]).toEqual([width, 'Consensus Pending 2 of 4 lanes decided'])
      expect(normText(stageLi(m, 'ai_verification'))).not.toMatch(/Code Check (Pass|Reject)|Behavior Check (Pass|Reject)/)
      // Folded: only the undecided lanes, each with its model and status word, under check headings.
      const live = get(stageLi(m, 'ai_verification'), hasCls('fc2-sp-live'))
      expect(normText(live)).toBe('Code Check grok Queued — Behavior Check grok Queued —')
      for (const state of ['folded', 'open']) {
        if (state === 'open') openStage(m, 'ai_verification')
        const all = normText(body(m))
        expect([width, state, count(all, 'Consensus Pending'), count(all, 'lanes decided')]).toEqual([width, state, 1, 1])
      }
      // Open: every lane in one stable model order per heading (gpt before grok, finished or not).
      const lanes = findAll(get(body(m), hasCls('fc2-sp-peek')), hasCls('fc2-ln')).map(h => normText(h.node))
      expect(lanes).toEqual(['gpt Pass 2m 14s', 'grok Queued —', 'gpt Pass 3m 6s', 'grok Queued —'])
    }
  })

  test('missing lanes and the served dissent are said once; without the counts no count or shortfall is claimed', () => {
    const three = QUEUED.slice(0, 3).map(l => ({ ...l, status: 'done', verdict: 'pass', active_seconds: 100 }))
    const missing = detailUnit({ panel: { ...panelOf(three, 'inconclusive'), expected_lanes: 4 }, stage_flow: flow('warn', 'pass') })
    const dissent = detailUnit({ panel: panelOf(QUEUED, 'reject', { has_disagreement: true, dissent_lead: 'grok: the filter is dropped.' }), stage_flow: flow('fail', 'pass') })
    const silent = detailUnit({ panel: panelOf(QUEUED, 'reject', { has_disagreement: true }), stage_flow: flow('fail', 'pass') })
    for (const width of WIDTHS) {
      expect(normText(get(stageLi(open(missing, width), 'ai_verification'), hasCls('fc2-sp-cells')))).toBe('Consensus Inconclusive 3 of 4 lanes decided 1 lane missing')
      const m = open(dissent, width)
      openStage(m, 'ai_verification')
      expect([count(normText(body(m)), 'grok: the filter is dropped.'), normText(get(stageLi(m, 'ai_verification'), hasCls('fc2-sp-cells')))])
        .toEqual([1, 'Consensus Reject 2 of 4 lanes decided grok: the filter is dropped.'])
      expect(normText(get(stageLi(open(silent, width), 'ai_verification'), hasCls('fc2-sp-cells')))).toBe('Consensus Reject 2 of 4 lanes decided A lane disagrees.')
    }
  })

  test('states: spinners only on served running items; waiting full-strength vs not started muted; red only for a newest-round failure', () => {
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
      expect([spinners(get(ai, hasCls('fc2-sp-row'))), spinners(get(ai, hasCls('fc2-sp-live'))), spinners(body(m))]).toEqual([1, 1, 2])
      // The queued lane has a recorded duration but neither a spinner nor a ticking timer.
      const queued = get(ai, n => n.props['data-id'] === 'cb')
      expect([spinners(queued), get(queued, hasCls('fc2-timer')).props['data-live'], normText(queued)]).toEqual([0, 'false', 'grok Queued 15m 0s'])
      const p = open(plain, width)
      expect([stageBtn(p, 'merge_gate').props['aria-label'], stageLi(p, 'merge_gate').props['data-tone'], get(stageBtn(p, 'merge_gate'), byAttr('data-glyph', 'ring')).props['aria-label']])
        .toEqual(['Merge Gate Not started', 'idle', 'Merge Gate not started'])
      expect(normText(get(stageLi(p, 'ai_verification'), hasCls('fc2-sp-cells')))).toBe('Code Check Pass Behavior Check Queued')
      const failed = open(detailUnit({ panel: panelOf(QUEUED, 'reject'), stage_flow: flow('fail', 'pass') }), width)
      expect([stageBtn(failed, 'ai_verification').props['aria-label'], get(stageBtn(failed, 'ai_verification'), byAttr('data-glyph', 'x')).props['aria-label']])
        .toEqual(['AI Verification Failed', 'AI Verification failed'])
    }
    // Waiting keeps full-strength text; only not started mutes, and reduced motion stops the spinner.
    expect(STYLES).toContain('.fc2-sp-stage[data-tone="hold"] .fc2-sp-name { color: var(--fc2-fg-0); font-weight: 500; }')
    expect(STYLES).toContain('.fc2-sp-stage[data-tone="idle"] .fc2-sp-state { color: var(--fc2-fg-1); font-weight: 400; }')
    expect(STYLES).toMatch(/prefers-reduced-motion: reduce\) \{[^}]*\{[^}]*\}\s*\.fc2-spin \{ animation: none; \}/)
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

  test('Merge Gate: green evidence with ready_to_land false is Not ready to land (never passed); ready reads Passed', () => {
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      const row = stageBtn(m, 'merge_gate')
      expect([width, row.props['aria-label'], normText(get(row, hasCls('fc2-sp-cells'))), get(row, byAttr('data-glyph', 'half')).props['aria-label']])
        .toEqual([width, 'Merge Gate Not ready to land', 'CI Passed Reviews Approved Branch Up to date', 'Merge Gate not ready to land'])
      const ready = open(detailUnit({ state: 'done', merge_gate: { ...GATE, ready_to_land: true }, panel: panelOf(QUEUED, 'pass'), stage_flow: flow('pass', 'pass') }), width)
      expect(stageBtn(ready, 'merge_gate').props['aria-label']).toBe('Merge Gate Passed')
    }
  })

  test('Merge Gate evidence: each word carries its served cell tone; only an ok word is green (failed/running CI, blocked reviews, conflicts stay neutral)', () => {
    const cell = (key: string, label: string, state: string, value: string) => ({ key, label, state, value })
    const cases = [[cell('ci', 'CI', 'bad', 'Failed'), cell('reviews', 'Reviews', 'bad', 'Changes requested'), cell('branch', 'Branch', 'bad', 'Conflicts')],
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

  test('Earlier rounds: one counted closed disclosure in Build and AI details; each round its number, words and duration; kept across a refresh', () => {
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      for (const code of ['build', 'ai_verification']) {
        openStage(m, code)
        const btn = get(body(m), byAttr('data-action', 'earlier-rounds'))
        expect([width, code, normText(btn), btn.type, btn.props['aria-expanded'], get(body(m), byAttr('id', btn.props['aria-controls'] as string)).props['hidden']])
          .toEqual([width, code, 'Earlier rounds (4)', 'button', 'false', true])
      }
      fire(find(body(m), byAttr('data-action', 'earlier-rounds')))
      const entries = () => findAll(body(m), hasCls('fc2-round-e')).map(h => normText(h.node))
      expect(entries()).toEqual(['Round 1 8m 12s Code Check: Reject Behavior Check: Pass', 'Round 2 6m 54s Code Check: Pass Behavior Check: Reject', 'Round 3 3m 10s Build only', 'Round 4 4m 23s Build only'])
      // Past rejects are muted words, never a red glyph; a check card without a verdict says No verdict.
      expect(findAll(get(body(m), hasCls('fc2-hist')), byAttr('data-glyph', 'x'))).toEqual([])
      serve(detailUnit({ rounds: [round(1, [build('b1'), { ...card('c1', 'verify-code', 'done', null, 'gpt', 1), panel_id: null }], 60), round(2, [build('b5'), ...QUEUED], null)] }))
      expect(entries()).toEqual(['Round 1 1m 0s Code Check: No verdict'])
    }
  })

  test('Re-evaluate panel: visible help describes it; one activation posts once to /panels/evaluate with the served panel_id', async () => {
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      openStage(m, 'ai_verification')
      const isRun = (n: { props: Rec }) => n.props['data-action'] === 'run' && n.props['aria-label'] === 'Re-evaluate panel: Restore the search filter'
      const btn = get(body(m), isRun)
      const help = get(body(m), byAttr('id', btn.props['aria-describedby'] as string))
      expect([width, normText(btn), normText(help)]).toEqual([width, 'Re-evaluate panel', "Recomputes consensus from the lanes' current verdicts. Starts no new checks."])
      fire(find(body(m), isRun))
      await tick()
      expect(m.posts().map(p => [p.path, (p.opts as Rec)['body']])).toEqual([['/panels/evaluate', { panel_id: PANEL, workstream: 'ws', confirmed: true }]])
    }
  })

  test('no two Inspector links in the open Unit lead to the same address: its ↗ is the Unit, the detail its stage; the folded Unit keeps its target', () => {
    const UNIT = '/factonio?tab=work&ws=ws&unit=pr%3A41'
    const hrefs = (m: Mounted) => findAll(get(m.render(), hasCls('fc2-u')), n => n.type === 'a').map(h => h.node.props['href'] as string)
    const toggleUnit = (m: Mounted) => fire(find(m.render(), byAttr('data-action', 'toggle-unit')))
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      expect([width, hrefs(m)]).toEqual([width, [UNIT, `${UNIT}&stage=merge_gate`]])
      for (const code of ['build', 'mechanical_verification', 'ai_verification', 'merge_gate']) {
        openStage(m, code)
        expect([width, code, hrefs(m), new Set(hrefs(m)).size]).toEqual([width, code, [UNIT, `${UNIT}&stage=${code}`], 2])
      }
      expect(keydown(get(body(m), hasCls('fc2-sp-peek')), 'Escape').prevented).toBe(true)
      expect([find(body(m), hasCls('fc2-sp-peek')), m.focusLog.at(-1)?.startsWith('Merge Gate'), hrefs(m)]).toEqual([null, true, [UNIT]])
      toggleUnit(m)
      expect([width, hrefs(m)]).toEqual([width, [`${UNIT}&stage=merge_gate`]])
      toggleUnit(m)
      expect([width, hrefs(m)]).toEqual([width, [UNIT, `${UNIT}&stage=merge_gate`]])
    }
  })

  test('Escape from the focused Earlier rounds closes AI Verification and its row holds focus after the rebuild', () => {
    for (const width of WIDTHS) {
      const m = open(detailUnit(), width)
      openStage(m, 'ai_verification')
      fire(find(body(m), byAttr('data-action', 'earlier-rounds')))
      expect(keydown(get(body(m), hasCls('fc2-sp-peek')), 'Escape')).toEqual({ stopped: true, prevented: true })
      expect([width, find(body(m), hasCls('fc2-sp-peek')), m.focused()?.startsWith('AI Verification')]).toEqual([width, null, true])
      expect(stageBtn(m, 'ai_verification').props['aria-expanded']).toBe('false')
    }
  })

  test('the pane width is its border box: from 560px the open Unit is two columns even when a vertical scrollbar narrows its content box', () => {
    // [border box, content box (minus a 6px scrollbar), two columns]
    for (const [border, content, side] of [[559, 553, false], [560, 554, true], [561, 555, true]] as const) {
      ;(globalThis as Rec)['ResizeObserver'] = class {
        constructor(private readonly cb: (e: unknown[]) => void) {}
        observe() { this.cb([{ contentRect: { width: content }, borderBoxSize: [{ inlineSize: border, blockSize: 900 }] }]) }
        disconnect() { /* nothing to release */ }
      }
      serve(detailUnit())
      const m = mountArea('pane', { focused: S, storage: makeStorage({ 'rail.open': ['ws\u0000pr:41'] }), rest: () => ({ ok: true }) })
      m.render()
      openStage(m, 'ai_verification')
      const b = body(m)
      expect([border, b.props['data-layout'], find(b, hasCls('fc2-u-side')) !== null]).toEqual([border, side ? 'side' : undefined, side])
    }
  })

  test('a backend without the three fields renders every stage: the consensus word without a count, the Merge Gate from its served state', () => {
    const { expected_lanes: _e, decided_lanes: _d, ...legacyPanel } = panelOf(QUEUED, 'pending')
    const { ready_to_land: _r, ...legacyGate } = GATE
    for (const width of WIDTHS) {
      const m = open(detailUnit({ panel: legacyPanel, merge_gate: legacyGate, actions: [{ ...RECHECK, label: 'Re-check panel' }] }), width)
      expect(normText(get(stageLi(m, 'ai_verification'), hasCls('fc2-sp-cells')))).toBe('Consensus Pending')
      expect(stageBtn(m, 'merge_gate').props['aria-label']).toBe('Merge Gate Passed')
      for (const code of ['build', 'mechanical_verification', 'ai_verification', 'merge_gate']) {
        openStage(m, code)
        expect([width, code, /undefined|NaN|\[object/.test(normText(body(m)))]).toEqual([width, code, false])
      }
    }
  })
})
