// The Unit rail's retry history (sidebar-history): the head's one retry line from the served `retry_summary`, one row
// grammar for Build, Mechanical Verification and AI Verification (current rows, the folded `Rerun K · after` line,
// earlier rounds under one hairline), the `Specialist reviews` disclosure, the 24×24 dashboard icons, and an older
// backend without the additions. Renders served fields only: every count, mark, verdict and fold below is served.
// No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, beforeEach, describe, expect, spyOn, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, keydown, makeStorage, mountArea, normText } from './harness'

const { STYLES } = await import('../styles/styles')
const { pageHref, readRoute, specialistsHref } = await import('../api/routes')

type Rec = Record<string, unknown>

const S = 'sess_h'
const NOW = 1_800_000_000_000
const TAXONOMY = {
  version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [], inbox_kinds: [],
  stages: [{ code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }],
  card_phases: [{ code: 'build', label: 'Build' }, { code: 'verify-code', label: 'Code Check' }, { code: 'verify-behavior', label: 'Behavior Check' }],
  results: [{ code: 'pass', label: 'Pass', tone: 'ok' }, { code: 'reject', label: 'Reject', tone: 'bad' }, { code: 'inconclusive', label: 'Inconclusive', tone: 'warn' }, { code: 'pending', label: 'Pending', tone: 'warn' }],
  merge_states: [['not_started', 'Not started'], ['held', 'Held'], ['ready', 'Ready to merge'], ['merged', 'Merged']].map(([code, label]) => ({ code, label })),
}

let ids = 0
/** A served Card (served `superseded` and `earlier_runs` unless `legacy`). */
const card = (phase: string, status: string, verdict: string | null, secs: number | null, o: Rec = {}) =>
  ({ id: `c${++ids}`, phase, title: `[${phase}]`, status, verdict, vendor: 'openai', model_short: 'gpt-6', active_seconds: status === 'running' ? 0 : secs, anchor_epoch_ms: status === 'running' ? NOW - (secs ?? 0) * 1000 : null, panel_id: null, superseded: false, earlier_runs: [], ...o })
const build = (status: string, secs: number, earlier: Rec[] = []) => card('build', status, null, secs, { earlier_runs: earlier })
const code = (status: string, verdict: string | null, secs: number, o: Rec = {}) => card('verify-code', status, verdict, secs, o)
const beh = (status: string, verdict: string | null, secs: number, o: Rec = {}) => card('verify-behavior', status, verdict, secs, o)
const OLD = { superseded: true }
const run = (passed: number, total: number, secs: number | null, formal: string | null = null) => ({ state: passed === total ? 'pass' : 'fail', harness_passed: passed, harness_total: total, formal, duration_seconds: secs })
const mech = (passed: number, total: number, secs: number | null, formal: string | null = null, earlier: Rec[] = []) => ({ ...run(passed, total, secs, formal), earlier_runs: earlier })
const round = (index: number, cards: Rec[], mechanical: Rec | null = null, verdicts: Rec | null = null) => ({ index, started_ms: NOW - 9_000_000, ended_ms: null, duration_seconds: null,
  verdicts: verdicts ?? Object.fromEntries(cards.filter(c => c['verdict'] !== null && c['superseded'] !== true && c['phase'] !== 'build').map(c => [c['phase'], c['verdict']])), cards, mechanical })
const stage = (c: string, label: string, status: string) => ({ stage: c, label, status, started_ms: null, ended_ms: null })
const flow = (b: string, m: string, a: string, g = 'pending') => [stage('build', 'Build', b), stage('mechanical_verification', 'Mechanical Verification', m), stage('ai_verification', 'AI Verification', a), stage('merge_gate', 'Merge Gate', g)]
const reviewer = (name: string, role: string, state: string, findings: string[] = []) => {
  const [label, tone] = ({ pending: ['Running', 'info'], pass: ['Passed', 'ok'], reject: ['Rejected', 'bad'], stale: ['Stale', 'warn'] } as Record<string, [string, string]>)[state] ?? ['?', 'muted']
  return { id: name.toLowerCase().replace(/\W+/gu, '-'), name, role, state, label, tone, verdict: null, reason: null, findings, model: { provider: 'openai', model: 'gpt-6' }, card_id: null, head_sha: null, brief_sha256: 'b'.repeat(64), action: null }
}
const srRound = (index: number) => ({ id: `r${index}`, index, ts: null, head_sha: null, base_branch: null, policy_revision: null, pr_number: null, branch: null, workstream: null, rostered: true })
const review = (state: string, reviewers: Rec[], history: [number, Rec[]][] = [], o: Rec = {}) => {
  const [label, tone] = ({ blocked: ['Blocked', 'bad'], pass: ['Passed', 'ok'], countersigned: ['Countersigned', 'info'], not_applicable: ['Not required', 'muted'], not_recorded: ['Not recorded', 'warn'] } as Record<string, [string, string]>)[state] ?? ['?', 'muted']
  return { state, label, tone, reason: 'r', policy_revision: null, head_sha: null, base_branch: null, round: srRound(9), countersignable: false, failing_reviewer_ids: [], countersign_id: null,
    reviewers, history: history.map(([i, rs]) => ({ ...srRound(i), reviewers: rs })), actions: [], ...o }
}
const CHANGE = { forge: 'github', change_id: 41, url: 'https://github.com/acme/x/pull/41', head_sha: 'a'.repeat(40), state: 'open', merged_ms: null }
const SUMMARY_KEYS = ['key', 'title', 'state', 'spine', 'badge', 'tone', 'change', 'featured_stage', 'merge_state', 'activity', 'retry_summary', 'status_line', 'active_seconds', 'live_anchors_ms', 'need']

/** One Unit (`pr:41`): its served detail; its list summary is the same fields. */
const unit = (o: Rec = {}) => ({
  key: 'pr:41', title: 'Retry limit', state: 'running', spine: ['pass', 'pass', 'running', 'pending'], badge: 'Verifying', tone: 'info', change: CHANGE, featured_stage: 'ai_verification',
  merge_state: 'held', activity: 'running', retry_summary: null, status_line: 'AI Verification', active_seconds: 0, live_anchors_ms: [NOW - 5000], need: null,
  fast_path: false, retry: null, checks: [], merge_gate: null, rounds: [round(1, [build('done', 600), code('done', 'pass', 120), beh('running', null, 30)], mech(7, 7, 78))], panel: null, countersign: null,
  actions: [], wall_seconds: 900, anchor_epoch_ms: null, stage_flow: flow('pass', 'pass', 'running'), specialist_review: null, ...o,
})
const without = (o: Rec, keys: readonly string[]) => Object.fromEntries(Object.entries(o).filter(([k]) => !keys.includes(k)))
const summary = (u: Rec) => Object.fromEntries(Object.entries(u).filter(([k]) => SUMMARY_KEYS.includes(k)))
const ws = (units: Rec[]) => ({ workstream: 'ws', title: 'Retries', repo: 'acme', mode: 'feature', status: 'in_progress', status_label: 'In progress', tone: 'info',
  framing: { define: 'done', design: 'done' }, planned_units: 1, done_units: 0, running_count: 1, needs_you_count: 0, latest_activity_ms: 1, created_ms: 1, version: 'v', units })

/** Serves the list (`units`' summaries) and their detail; `listed` overrides the list's unit summaries. */
function serve(units: Rec[], listed?: Rec[]) {
  const answers: Rec = { status: { ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: ['v2_inbox', 'v2_workstreams'], attention: { need_you_count: 0, running_count: 0, preview: [] } },
    'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: { scope: 'session', next_cursor: null, has_more: false, total_count: 1, counts: { in_progress: 1 }, workstreams: [ws(listed ?? units.map(summary))] },
    [`inbox/session/${S}`]: { scope: 'session', version: 'i', summary: { need_you_count: 0, running_count: 0, preview: [] }, items: [] },
    'workstream/ws': { ...ws([]), arenas: [], actions: [], framing_cards: [], audit_count: 0, units } }
  env.queryData = { v2: (o: UseQueryOptions<unknown>) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return (Object.hasOwn(answers, k) ? { data: answers[k], isLoading: false, isError: false } : { data: undefined, isLoading: true, isError: false }) as QueryResult
  } }
}
const OPENED = (open: boolean) => ({ 'rail.disclosure': [{ id: 'ws\u0000pr:41', open, status_at_toggle: 'running' }] })
function mount(u: Rec, { open = true, listed }: { open?: boolean; listed?: Rec[] } = {}): Mounted {
  serve([u], listed)
  const m = mountArea('pane', { focused: S, storage: makeStorage(OPENED(open)), rest: () => ({ ok: true }) })
  m.render()
  return m
}
const li = (m: Mounted) => get(m.render(), n => n.type === 'li' && n.props['data-unit'] === 'pr:41')
const rt = (m: Mounted) => find(li(m), hasCls('fc2-rt'))?.node ?? null
const stageLi = (m: Mounted, c: string) => get(li(m), n => n.type === 'li' && n.props['data-stage'] === c, `stage ${c}`)
const stageBtn = (m: Mounted, c: string) => get(stageLi(m, c), byAttr('data-action', 'stage'))
const openStage = (m: Mounted, c: string) => { if (stageBtn(m, c).props['aria-expanded'] !== 'true') fire(find(stageLi(m, c), byAttr('data-action', 'stage'))) }
const rows = (n: HostNode) => findAll(n, n2 => n2.type === 'li' && (n2.props['className'] === 'fc2-ln')).map(h => normText(h.node))
const peek = (m: Mounted, c: string) => get(stageLi(m, c), hasCls('fc2-sp-peek'))
const live = (m: Mounted, c: string) => get(stageLi(m, c), hasCls('fc2-sp-live'))
const table = (n: HostNode) => findAll(get(n, n2 => n2.type === 'table'), n2 => n2.type === 'tr').map(h => findAll(h.node, c => c.type === 'th' || c.type === 'td').map(c => normText(c.node)))
const detailReads = () => env.queries.filter(q => String(q.key[2]) === 'workstream' && q.enabled).length

let clock: ReturnType<typeof spyOn<DateConstructor, 'now'>> | null = null
beforeEach(() => { clock = spyOn(Date, 'now').mockReturnValue(NOW) })
afterEach(() => {
  clock?.mockRestore()
  env.queryData = {}
  env.navigations.length = 0
})

describe('the Unit head: one retry line from the served retry_summary', () => {
  const said = (m: Mounted) => {
    const line = rt(m)
    return line === null ? null : [normText(line), findAll(line, hasCls('fc2-spine-step')).length, find(line, hasCls('fc2-rt-marks'))?.node.props['aria-label'] ?? null]
  }
  test('every count branch, closed and open alike; N is the served round count, never budget used plus one', () => {
    const cases: [Rec | null, (string | number | null)[] | null][] = [
      [{ used: 3, limit: 3, rounds: ['fail', 'fail', 'warn', 'running'], reruns: 0 }, ['Round 4 · Retries 3 of 3', 4, 'Rounds, oldest to newest: 1 rejected, 2 rejected, 3 needs attention, 4 running']],
      [{ used: 5, limit: 3, rounds: ['fail', 'warn', 'fail', 'fail', 'warn', 'pass'], reruns: 4 }, ['Round 6 · Retries 5 · limit 3', 6, expect.stringContaining('6 passed')]],
      [{ used: 2, limit: null, rounds: ['fail', 'fail', 'running'], reruns: 1 }, ['Round 3 · Retries 2', 3, expect.any(String)]],
      // Retries counted against the round count the server serves (a restart can spend budget without a new round).
      [{ used: 2, limit: 3, rounds: ['fail', 'running'], reruns: 0 }, ['Round 2 · Retries 2 of 3', 2, expect.any(String)]],
      [{ used: 0, limit: 3, rounds: ['running'], reruns: 3 }, ['Round 1 · Reruns 3', 0, null]],
      [null, null],
    ]
    for (const [s, want] of cases) {
      for (const open of [false, true]) {
        const m = mount(unit({ retry_summary: s }), { open })
        expect([s, open, said(m)]).toEqual([s, open, want])
        // No Build chip or second total anywhere else.
        expect(normText(li(m)).split(/Retries|Reruns/u).length - 1).toBe(want === null ? 0 : 1)
      }
    }
    const marks = (m: Mounted) => findAll(get(rt(m) as HostNode, hasCls('fc2-rt-marks')), hasCls('fc2-spine-step')).map(h => h.node.props['data-state'])
    expect(marks(mount(unit({ retry_summary: { used: 2, limit: 3, rounds: ['fail', 'warn', 'running'], reruns: 0 } }), { open: false }))).toEqual(['fail', 'warn', 'running'])
    expect(STYLES).toContain('.fc2-rt-marks .fc2-g { width: 10px; height: 10px; }')
  })

  test('the closed line reads the list summary alone: no detail request', () => {
    mount(unit({ retry_summary: { used: 1, limit: 3, rounds: ['fail', 'running'], reruns: 0 } }), { open: false })
    expect(detailReads()).toBe(0)
  })

  test('an older backend without retry_summary: only an open unit says Round N of M (served retry) or Round N; never counts or marks', () => {
    const legacy = (o: Rec) => without(unit(o), ['retry_summary'])
    const two = [round(1, [build('done', 60)]), round(2, [build('running', 30)])]
    const cases: [Rec, string | null][] = [
      [legacy({ retry: { round: 2, max_rounds: 4 }, rounds: two }), 'Round 2 of 4'],
      [legacy({ retry: { round: 3, max_rounds: null }, rounds: two }), 'Round 3'],
      [legacy({ rounds: two }), 'Round 2'],
      [legacy({}), null],
      // A malformed summary is never read as counts.
      [unit({ retry_summary: { used: 'x', limit: 3, rounds: [], reruns: 0 }, rounds: two }), 'Round 2'],
    ]
    for (const [u, want] of cases) {
      expect([want, rt(mount(u, { open: false }))]).toEqual([want, null])
      const line = rt(mount(u))
      expect([want, line === null ? null : normText(line), line === null ? null : find(line, hasCls('fc2-rt-marks'))]).toEqual([want, want, null])
    }
  })
})

describe('one row grammar for Build, Mechanical Verification and AI Verification', () => {
  test('Build: the current row first, a restart in place folded as Rerun K · after its served earlier runs, oldest first', () => {
    const u = unit({ spine: ['running', 'pending', 'pending', 'pending'], stage_flow: flow('running', 'pending', 'pending'), retry_summary: { used: 1, limit: 3, rounds: ['fail', 'running'], reruns: 2 },
      rounds: [round(1, [build('done', 1166), code('done', 'reject', 247), beh('done', 'pass', 362)], mech(9, 9, 79, 'pass')),
        round(2, [build('running', 252, [{ label: 'Blocked', tone: 'bad', active_seconds: 125 }, { label: 'Crashed', tone: 'bad', active_seconds: null }])])] })
    const m = mount(u)
    // Running: live without a click; the fold sits under its row (one row, never a sibling).
    expect(rows(live(m, 'build'))).toEqual(['Build Running 4m 12s Rerun 2 · after Blocked 2m 5s Crashed'])
    expect(get(live(m, 'build'), hasCls('fc2-ln-sub')).props['data-rerun']).toBe(2)
    openStage(m, 'build')
    expect([find(stageLi(m, 'build'), hasCls('fc2-sp-live')), rows(peek(m, 'build'))[0]]).toEqual([null, 'Build Running 4m 12s Rerun 2 · after Blocked 2m 5s Crashed'])
    expect(table(get(peek(m, 'build'), hasCls('fc2-hist')))).toEqual([['Round', 'Build', 'Time'], ['1', 'Done', '19m 26s']])
    // During the Build retry, stages that ran in an earlier round wait; AI Verification names what the retry answers.
    expect([stageBtn(m, 'mechanical_verification').props['aria-label'], stageBtn(m, 'ai_verification').props['aria-label'], stageBtn(m, 'merge_gate').props['aria-label']])
      .toEqual(['Mechanical Verification Waiting', 'AI Verification Waiting', 'Merge Gate Held'])
    expect(normText(live(m, 'ai_verification'))).toBe('Round 1 · Code Check Rejected')
  })

  test('Mechanical Verification: Harness passed/total and time from the governing receipt, replaced receipts folded, a timeless Formal flush right', () => {
    const u = unit({ spine: ['pass', 'fail', 'pending', 'pending'], stage_flow: flow('pass', 'fail', 'pending'),
      rounds: [round(1, [build('done', 600)], mech(6, 7, 64, 'pass', [run(5, 7, 70), run(6, 7, null)]))] })
    const m = mount(u)
    const p = peek(m, 'mechanical_verification')
    expect(rows(p)).toEqual(['Harness 6/7 1m 4s Rerun 2 · after 5/7 1m 10s 6/7', 'Formal Passed'])
    const formal = get(p, n => n.props['data-name'] === 'Formal')
    expect([findAll(formal, hasCls('fc2-timer')).length, get(formal, hasCls('fc2-ln-word')).props['data-span'], get(formal, hasCls('fc2-ln-word')).props['data-tone']]).toEqual([0, 'end', 'ok'])
    expect(get(get(p, n => n.props['data-name'] === 'Harness'), byAttr('role', 'img')).props['aria-label']).toBe('Harness rejected')
    // A round without Formal: no Formal row; an unknown time is `—`, a zero time is 0s.
    expect(rows(peek(mount(unit({ spine: ['pass', 'fail', 'pending', 'pending'], stage_flow: flow('pass', 'fail', 'pending'), rounds: [round(1, [], mech(1, 2, null))] })), 'mechanical_verification'))).toEqual(['Harness 1/2 —'])
    expect(rows(peek(mount(unit({ spine: ['pass', 'fail', 'pending', 'pending'], stage_flow: flow('pass', 'fail', 'pending'), rounds: [round(1, [], { ...mech(1, 2, 0, 'skipped') })] })), 'mechanical_verification'))).toEqual(['Harness 1/2 0s', 'Formal Skipped'])
  })

  test('AI Verification: served superseded Cards fold under the current one (use case: Behavior Check ran three times)', () => {
    const u = unit({ retry_summary: { used: 0, limit: 3, rounds: ['running'], reruns: 3 },
      rounds: [round(1, [build('done', 600), code('done', 'reject', 205, OLD), beh('done', 'reject', 242, OLD), beh('done', 'inconclusive', 471, OLD), code('done', 'pass', 114), beh('running', null, 346)], mech(7, 7, 78), { 'verify-code': 'pass' })] })
    const m = mount(u)
    expect(rows(live(m, 'ai_verification'))).toEqual(['Code Check Pass 1m 54s Rerun 1 · after Rejected 3m 25s', 'Behavior Check Running 5m 46s Rerun 2 · after Rejected 4m 2s Inconclusive 7m 51s'])
    openStage(m, 'ai_verification')
    // One current row per check; the earlier runs keep a toned glyph and a neutral word, oldest first.
    const sub = findAll(peek(m, 'ai_verification'), hasCls('fc2-ln-sub'))[1]?.node as HostNode
    expect([rows(peek(m, 'ai_verification')).length, findAll(sub, hasCls('fc2-was')).map(h => [normText(h.node), get(h.node, hasCls('fc2-tone')).props['data-tone']])])
      .toEqual([2, [['Rejected 4m 2s', 'bad'], ['Inconclusive 7m 51s', 'warn']]])
    expect(find(sub, n => n.props['data-tone'] !== undefined && n.props['className'] === 'fc2-ln-word')).toBeNull()
    expect(normText(li(m))).not.toMatch(/gpt|openai/u)
  })

  test('AI Verification: a Card restarted in place folds its served earlier runs; a replaced Card keeps its own, oldest first', () => {
    const blocked = [{ label: 'Blocked', tone: 'bad', active_seconds: 10 }]
    for (const [phase, name] of [['verify-code', 'Code Check'], ['verify-behavior', 'Behavior Check']]) {
      const c = (o: Rec) => card(phase as string, 'done', 'pass', 30, o)
      const at = (cards: Rec[]) => {
        const m = mount(unit({ stage_flow: flow('pass', 'pass', 'pass'), rounds: [round(1, [build('done', 600), ...cards], mech(7, 7, 78))] }))
        openStage(m, 'ai_verification')
        return rows(peek(m, 'ai_verification'))
      }
      // A restarted current Card: one row, its earlier attempt folded under it.
      expect(at([c({ earlier_runs: blocked })])).toEqual([`${name} Pass 30s Rerun 1 · after Blocked 10s`])
      // A replaced Card with its own restart, then a restarted current one: one fold, oldest first, no duplicate rows.
      expect(at([c({ ...OLD, verdict: 'reject', earlier_runs: blocked }), c({ earlier_runs: [{ label: 'Crashed', tone: 'bad', active_seconds: 5 }] })]))
        .toEqual([`${name} Pass 30s Rerun 3 · after Blocked 10s Rejected 30s Crashed 5s`])
    }
  })

  test('Harness reads its own counts: a receipt failing only on Formal keeps Harness green and the failure on Formal', () => {
    const failing = (passed: number, total: number, formal: string | null) => ({ ...run(passed, total, 40, formal), state: 'fail' })
    const u = unit({ spine: ['pass', 'fail', 'pending', 'pending'], stage_flow: flow('pass', 'fail', 'pending'),
      rounds: [round(1, [build('done', 600)], failing(1, 1, 'fail')), round(2, [build('done', 300)], { ...failing(1, 1, 'fail'), earlier_runs: [failing(2, 2, 'fail'), failing(1, 2, null)] })] })
    const m = mount(u)
    const p = peek(m, 'mechanical_verification')
    const state = (name: string) => get(get(p, n => n.props['data-name'] === name), hasCls('fc2-spine-step')).props['data-state']
    expect([get(get(p, n => n.props['data-name'] === 'Harness'), byAttr('role', 'img')).props['aria-label'], state('Harness'), state('Formal')]).toEqual(['Harness passed', 'pass', 'fail'])
    expect(findAll(get(p, hasCls('fc2-ln-sub')), hasCls('fc2-was')).map(h => get(h.node, hasCls('fc2-spine-step')).props['data-state'])).toEqual(['pass', 'fail'])
    const hist = get(p, hasCls('fc2-hist'))
    const cells = findAll(get(hist, n => n.type === 'tbody'), hasCls('fc2-hc')).map(h => get(h.node, hasCls('fc2-spine-step')).props['data-state'])
    expect([table(hist), cells]).toEqual([[['Round', 'Harness', 'Formal'], ['1', '1/1', 'Rejected']], ['pass', 'fail']])
  })

  test('AI earlier rounds always show Round | Code Check | Behavior Check; a check a round did not run is unclaimed', () => {
    for (const [cards, want] of [[[code('done', 'reject', 60)], ['1', 'Rejected', '—']], [[beh('done', 'reject', 60)], ['1', '—', 'Rejected']]] as [Rec[], string[]][]) {
      const m = mount(unit({ rounds: [round(1, [build('done', 600), ...cards], mech(7, 7, 78)), round(2, [build('done', 300), code('done', 'pass', 30), beh('running', null, 10)], mech(7, 7, 70))] }))
      openStage(m, 'ai_verification')
      expect(table(get(peek(m, 'ai_verification'), hasCls('fc2-hist')))).toEqual([['Round', 'Code Check', 'Behavior Check'], want])
    }
  })

  test('earlier rounds: one hairline, the three newest with evidence ascending and the rest counted above; Formal or Time; unclaimed —', () => {
    const r = (i: number, cards: Rec[], m: Rec | null) => round(i, cards, m)
    const rounds = [r(1, [build('done', 1862), code('done', 'reject', 191), beh('done', 'reject', 580)], mech(8, 8, 80, 'pass')), r(2, [build('done', 764), code('done', 'pass', 140), beh('done', 'inconclusive', 485)], mech(8, 8, 84, 'skipped')),
      r(3, [build('done', 492), code('done', 'reject', 177)], mech(9, 9, 89)), r(4, [build('done', 890), code('done', 'inconclusive', 255, OLD), beh('done', 'pass', 418), code('done', 'reject', 216)], null),
      r(5, [build('done', 605), code('done', 'pass', 168), beh('done', 'inconclusive', 552)], mech(9, 9, 87, null)), r(6, [build('done', 680), code('done', 'pass', 151), beh('done', 'pass', 400)], mech(9, 9, 91, 'pass'))]
    const u = unit({ state: 'gate_wait', spine: ['pass', 'pass', 'pass', 'pending'], stage_flow: flow('pass', 'pass', 'pass'), rounds,
      retry_summary: { used: 5, limit: 3, rounds: ['fail', 'warn', 'fail', 'fail', 'warn', 'pass'], reruns: 1 } })
    const m = mount(u)
    for (const c of ['build', 'mechanical_verification', 'ai_verification']) openStage(m, c)
    // Use case: Round 6 has used 5 retries against a limit of 3; the current row stays first, the notice precedes 3, 4, 5.
    expect(normText(rt(m) as HostNode)).toBe('Round 6 · Retries 5 · limit 3')
    const hist = (c: string) => get(peek(m, c), hasCls('fc2-hist'))
    expect([rows(peek(m, 'build'))[0], normText(get(hist('build'), hasCls('fc2-hist-more'))), table(hist('build'))])
      .toEqual(['Build Done 11m 20s', '2 earlier rounds in the Inspector', [['Round', 'Build', 'Time'], ['3', 'Done', '8m 12s'], ['4', 'Done', '14m 50s'], ['5', 'Done', '10m 5s']]])
    // Round 4 served no receipt: Mechanical Verification's rows are rounds 1, 2, 3, 5 (newest three: 2, 3, 5).
    expect([normText(get(hist('mechanical_verification'), hasCls('fc2-hist-more'))), table(hist('mechanical_verification'))])
      .toEqual(['1 earlier round in the Inspector', [['Round', 'Harness', 'Formal'], ['2', '8/8', 'Skipped'], ['3', '9/9', '—'], ['5', '9/9', '—']]])
    // Round 3 ran no Behavior Check: its cell claims nothing; round 4's governing verdicts, not its superseded run.
    expect(table(hist('ai_verification'))).toEqual([['Round', 'Code Check', 'Behavior Check'], ['3', 'Rejected', '—'], ['4', 'Rejected', 'Pass'], ['5', 'Pass', 'Inconclusive']])
    expect(get(get(hist('ai_verification'), n => n.type === 'table'), n => n.type === 'table').props['data-eq']).toBe('true')
    // Without Formal in the shown rounds: Time, right-aligned.
    const noFormal = mount(unit({ spine: ['pass', 'fail', 'pending', 'pending'], stage_flow: flow('pass', 'fail', 'pending'), rounds: [r(1, [], mech(6, 7, 64)), r(2, [], mech(7, 7, 60))] }))
    expect(table(get(peek(noFormal, 'mechanical_verification'), hasCls('fc2-hist')))).toEqual([['Round', 'Harness', 'Time'], ['1', '6/7', '1m 4s']])
    expect(STYLES).toContain('.fc2-hist { margin-top: 2px; padding-top: 4px; border-top: 1px solid var(--fc2-hair); }')
    expect(STYLES).toContain('.fc2-hist-t [data-kind="time"] { text-align: right; white-space: nowrap; }')
  })

  test('a Panel: Consensus without a click, lanes as Lane 1, Lane 2 under each check (never reruns), no model names', () => {
    const lane = (c: Rec) => ({ ...c, panel_id: 'p1' })
    const lanes: Rec[] = [lane(code('done', 'pass', 190)), lane(code('done', 'reject', 164)), lane(beh('done', 'pass', 312)), lane(beh('running', null, 130))]
    const panel = { id: 'p1', consensus: 'reject', has_disagreement: true, dissent_lead: 'openai reject vs anthropic pass', expected_lanes: 4, decided_lanes: 3,
      lanes: lanes.map(l => ({ card_id: l['id'], phase: l['phase'], status: l['status'], verdict: l['verdict'], vendor: l['vendor'], model_short: l['model_short'] })) }
    const m = mount(unit({ panel, countersign: { id: 'cs', panel_id: 'p1' }, rounds: [round(1, [build('done', 600), ...lanes], mech(7, 7, 58), { 'verify-code': 'reject', 'verify-behavior': 'pass' })] }))
    expect(normText(get(stageBtn(m, 'ai_verification'), hasCls('fc2-sp-name')))).toBe('AI Verification Panel Countersigned Running')
    expect(normText(live(m, 'ai_verification'))).toBe('Consensus: Rejected 3 of 4 lanes decided A lane disagrees. Behavior Check Lane 2 Running 2m 10s')
    openStage(m, 'ai_verification')
    expect(rows(peek(m, 'ai_verification'))).toEqual(['Lane 1 Pass 3m 10s', 'Lane 2 Rejected 2m 44s', 'Lane 1 Pass 5m 12s', 'Lane 2 Running 2m 10s'])
    expect([find(li(m), hasCls('fc2-ln-sub')), normText(li(m))]).toEqual([null, expect.not.stringMatching(/openai|anthropic|gpt/u)])
  })
})

describe('Specialist reviews: an independent disclosure', () => {
  const MAINT = 'Maintainability'
  const SEC = 'Security'
  const SDK = 'SDK compatibility'
  const order = (m: Mounted) => findAll(li(m), byAttr('data-action', 'stage')).map(h => h.node.props['data-stage'])
  const word = (m: Mounted) => [normText(get(stageBtn(m, 'specialist_reviews'), hasCls('fc2-sp-state'))), stageLi(m, 'specialist_reviews').props['data-status']]

  test('between AI Verification and the Merge Gate only while served; no fifth pip; closed by default', () => {
    const m = mount(unit({ specialist_review: review('pass', [reviewer(SEC, 'required', 'pass')]) }))
    expect([order(m), findAll(get(li(m), hasCls('fc2-spine')), hasCls('fc2-spine-step')).length, stageBtn(m, 'specialist_reviews').props['aria-expanded']])
      .toEqual([['build', 'mechanical_verification', 'ai_verification', 'specialist_reviews', 'merge_gate'], 4, 'false'])
    expect(order(mount(unit({ specialist_review: null })))).toEqual(['build', 'mechanical_verification', 'ai_verification', 'merge_gate'])
    expect(order(mount(without(unit(), ['specialist_review'])))).toEqual(['build', 'mechanical_verification', 'ai_verification', 'merge_gate'])
  })

  test('its word: Running while a reviewer runs, the served Blocked / Countersigned, amber advisory findings alone, Passed; unknown never Passed', () => {
    const cases: [Rec, string[]][] = [
      [review('blocked', [reviewer(SDK, 'required', 'reject', ['x']), reviewer(MAINT, 'advisory', 'pending')]), ['Running', 'running']],
      [review('blocked', [reviewer(SDK, 'required', 'reject', ['x'])]), ['Blocked', 'fail']],
      [review('countersigned', [reviewer(SDK, 'required', 'reject', ['x'])]), ['Countersigned', 'pass']],
      [review('not_applicable', [reviewer(MAINT, 'advisory', 'reject', ['a', 'b']), reviewer(SEC, 'advisory', 'reject', ['c'])]), ['3 advisory findings', 'warn']],
      [review('not_applicable', [reviewer(MAINT, 'advisory', 'reject', ['a']), reviewer(SEC, 'advisory', 'pass')]), ['1 advisory finding', 'warn']],
      [review('not_applicable', [reviewer(MAINT, 'advisory', 'stale')]), ['Stale', 'warn']],
      [review('pass', [reviewer(SEC, 'required', 'pass'), reviewer(MAINT, 'advisory', 'pass')]), ['Passed', 'pass']],
      [review('not_recorded', []), ['Not recorded', 'warn']],
      [review('pass', []), ['Passed', 'pending']],
    ]
    for (const [rv, want] of cases) expect([rv['state'], word(mount(unit({ specialist_review: rv })))]).toEqual([rv['state'], want])
  })

  test('closed: only reviewers not green; open: Required (red, what it blocks) and Advisory, the first finding and the Inspector count; history', () => {
    const rv = review('blocked', [reviewer(SDK, 'required', 'reject', ['Removed exported type `PluginHostV2`', 'Renamed register', 'Dropped a default']), reviewer(MAINT, 'advisory', 'pass')],
      [[1, [reviewer(SDK, 'required', 'reject', ['x']), reviewer(MAINT, 'advisory', 'reject', ['y'])]]])
    // Use case: both checks pass but a required specialist rejects: AI stays passed, the block is clear, no owner control here.
    const m = mount(unit({ spine: ['pass', 'pass', 'pass', 'fail'], stage_flow: flow('pass', 'pass', 'pass', 'pending'), specialist_review: rv }))
    expect([stageBtn(m, 'ai_verification').props['aria-label'], normText(live(m, 'specialist_reviews'))])
      .toEqual(['AI Verification Passed', 'Required · blocks landing SDK compatibility Rejected Removed exported type `PluginHostV2` + 2 more in the Inspector'])
    openStage(m, 'specialist_reviews')
    const p = peek(m, 'specialist_reviews')
    expect([findAll(p, hasCls('fc2-ln-grp')).map(h => [normText(h.node), h.node.props['data-tone']]), rows(p).map(t => t.split(' Removed')[0])])
      .toEqual([[['Required · blocks landing', 'bad'], ['Advisory', undefined]], ['SDK compatibility Rejected', 'Maintainability Passed']])
    expect(table(get(p, hasCls('fc2-hist')))).toEqual([['Round', 'Passed', 'Not passed'], ['1', '0/2', 'SDK compatibility, Maintainability']])
    expect([findAll(stageLi(m, 'specialist_reviews'), n => n.type === 'button' && n.props['data-action'] !== 'stage').length, normText(p)]).toEqual([0, expect.not.stringMatching(/gpt|openai|b{8}/u)])
    expect(STYLES).toContain('.fc2-fnd { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2;')
    // Before publication the block names publication; an advisory red is the amber diamond, never red.
    const local = mount(unit({ change: { ...CHANGE, forge: 'local', change_id: 'feat/x', url: null }, specialist_review: rv }))
    expect(normText(get(live(local, 'specialist_reviews'), hasCls('fc2-ln-grp')))).toBe('Required · blocks publication')
    const adv = mount(unit({ specialist_review: review('not_applicable', [reviewer(MAINT, 'advisory', 'reject', ['Duplicated lookup']), reviewer(SEC, 'advisory', 'pass')]) }))
    const r = get(live(adv, 'specialist_reviews'), byAttr('data-reviewer', 'maintainability'))
    // Use case: only an advisory reviewer objects; closed, the amber finding stays visible without the passing reviewer.
    expect([rows(live(adv, 'specialist_reviews')), get(r, byAttr('data-glyph', 'dia')) !== null, get(r, hasCls('fc2-ln-word')).props['data-tone']])
      .toEqual([['Maintainability Rejected Duplicated lookup'], true, 'warn'])
  })

  test('closed, a countersigned review keeps its green word and still shows its non-green reviewers with their first finding', () => {
    const rv = review('countersigned', [reviewer(SEC, 'required', 'reject', ['Unsafe shell interpolation']), reviewer(MAINT, 'advisory', 'pass')])
    const m = mount(unit({ specialist_review: rv }))
    expect([stageBtn(m, 'specialist_reviews').props['aria-expanded'], word(m), rows(live(m, 'specialist_reviews'))])
      .toEqual(['false', ['Countersigned', 'pass'], ['Security Rejected Unsafe shell interpolation']])
    // All green: nothing under the closed row.
    expect(find(stageLi(mount(unit({ specialist_review: review('pass', [reviewer(SEC, 'required', 'pass')]) })), 'specialist_reviews'), hasCls('fc2-sp-live'))).toBeNull()
  })

  test('the history caps at three earlier rounds by served index, ascending, with the pass fraction or a dash', () => {
    const hist: [number, Rec[]][] = [5, 4, 3, 2, 1].map(i => [i, [reviewer(SEC, 'required', i === 1 ? 'reject' : 'pass', ['x']), reviewer(MAINT, 'advisory', i <= 3 ? 'reject' : 'pass', ['y'])]])
    const m = mount(unit({ specialist_review: review('pass', [reviewer(SEC, 'required', 'pass')], hist) }))
    openStage(m, 'specialist_reviews')
    const h = get(peek(m, 'specialist_reviews'), hasCls('fc2-hist'))
    expect([normText(get(h, hasCls('fc2-hist-more'))), table(h)]).toEqual(['2 earlier rounds in the Inspector', [['Round', 'Passed', 'Not passed'], ['3', '1/2', 'Maintainability'], ['4', '2/2', '—'], ['5', '2/2', '—']]])
  })
})

describe('open-in-dashboard icons', () => {
  test('each stage row carries its icon beside the chevron (Specialist reviews reach the Inspector section); following one never toggles', () => {
    const m = mount(unit({ specialist_review: review('pass', [reviewer('Security', 'required', 'pass')]) }))
    const icon = (c: string) => get(get(stageLi(m, c), hasCls('fc2-sp-hd')), byAttr('data-action', 'open-dashboard'))
    const BASE = '/factonio?tab=work&ws=ws&unit=pr%3A41'
    expect(['build', 'ai_verification', 'specialist_reviews'].map(c => [icon(c).props['href'], icon(c).props['title']])).toEqual([
      [`${BASE}&stage=build`, 'Open Build in dashboard'], [`${BASE}&stage=ai_verification`, 'Open AI Verification in dashboard'], [`${BASE}&section=specialist_reviews`, 'Open Specialist reviews in dashboard']])
    // A sibling of the toggle, never inside it; activation navigates and stops there.
    expect(find(stageBtn(m, 'build'), byAttr('data-action', 'open-dashboard'))).toBeNull()
    const before = stageBtn(m, 'specialist_reviews').props['aria-expanded']
    expect(fire(find(stageLi(m, 'specialist_reviews'), byAttr('data-action', 'open-dashboard')))).toMatchObject({ stopped: true, prevented: true })
    expect([env.navigations, stageBtn(m, 'specialist_reviews').props['aria-expanded']]).toEqual([[`${BASE}&section=specialist_reviews`], before])
    // The unit's own icon on line 2 navigates without toggling the unit either.
    expect(fire(find(get(li(m), hasCls('fc2-urow-sub')), byAttr('data-action', 'open-dashboard')))).toMatchObject({ stopped: true, prevented: true })
    expect([env.navigations.at(-1), get(li(m), byAttr('data-action', 'toggle-unit')).props['aria-expanded']]).toEqual([BASE, 'true'])
    // Shown on an open stage, or on hover / keyboard focus of a closed one; at least 24×24.
    expect(STYLES).toContain('.fc2-sp-stage[data-open="false"] > .fc2-sp-hd:is(:hover, :focus-within) > .fc2-dash-ic { visibility: visible; }')
    expect(STYLES).toMatch(/\.fc2-dash-ic \{[^}]*width: 24px; height: 24px; min-width: 24px; min-height: 24px;/u)
    expect(STYLES).toContain('.fc2-dash-svg { width: 11px; height: 11px;')
  })

  test('Escape in an open Specialist reviews closes only it and returns focus to its row', () => {
    const m = mount(unit({ specialist_review: review('pass', [reviewer('Security', 'required', 'pass')]) }))
    openStage(m, 'specialist_reviews')
    openStage(m, 'build')
    expect(keydown(stageLi(m, 'specialist_reviews'), 'Escape')).toEqual({ stopped: true, prevented: true })
    expect([stageBtn(m, 'specialist_reviews').props['aria-expanded'], stageBtn(m, 'build').props['aria-expanded'], m.focusLog.at(-1)]).toEqual(['false', 'true', expect.stringMatching(/^Specialist reviews/u)])
  })

  test('routes: the Specialist reviews section is a Work-tab section; Settings reads only its own sections', () => {
    expect(specialistsHref('w s', 'pr:1')).toBe('/factonio?tab=work&ws=w+s&unit=pr%3A1&section=specialist_reviews')
    expect(pageHref({ tab: 'settings', section: 'policy' })).toBe('/factonio?tab=settings&section=policy')
    const at = (hash: string) => {
      const loc = globalThis.location
      try {
        Object.defineProperty(globalThis, 'location', { value: { hash, search: '' }, configurable: true })
        return readRoute().section
      } finally { Object.defineProperty(globalThis, 'location', { value: loc, configurable: true }) }
    }
    expect([at('#/factonio?tab=work&section=specialist_reviews'), at('#/factonio?section=policy'), at('#/factonio?section=bogus')]).toEqual(['specialist_reviews', 'policy', null])
  })
})

describe('an older backend without the additions', () => {
  test('no counts, marks or folds it does not serve; standard checks fold by creation order; a Panel keeps its lanes', () => {
    const legacyCard = (c: Rec) => without(c, ['superseded', 'earlier_runs'])
    const legacyRound = (r: Rec) => ({ ...without(r, ['mechanical']), cards: (r['cards'] as Rec[]).map(legacyCard) })
    const u = without(unit({ checks: [{ group: 'harness', name: 'tests', state: 'pass', url: null, repro_command: null, duration_seconds: 9 }, { group: 'formal', name: 'Formal', state: 'pass', url: null, repro_command: null, duration_seconds: null }],
      rounds: [legacyRound(round(1, [build('done', 60, [{ label: 'Blocked', tone: 'bad', active_seconds: 5 }]), code('done', 'reject', 205), beh('done', 'reject', 242), code('done', 'pass', 114), beh('running', null, 346)], mech(1, 1, 9)))] }), ['retry_summary'])
    const m = mount(u)
    expect(rt(m)).toBeNull()
    for (const c of ['build', 'mechanical_verification', 'ai_verification']) openStage(m, c)
    expect([rows(peek(m, 'build')), rows(peek(m, 'mechanical_verification')), find(peek(m, 'mechanical_verification'), hasCls('fc2-hist'))]).toEqual([['Build Done 1m 0s'], ['Harness 1/1 —', 'Formal Passed'], null])
    expect(rows(peek(m, 'ai_verification'))).toEqual(['Code Check Pass 1m 54s Rerun 1 · after Rejected 3m 25s', 'Behavior Check Running 5m 46s Rerun 1 · after Rejected 4m 2s'])
    // Use case: the server omits the additions and serves a Panel: parallel lanes stay separate, nothing invented.
    const lanes: Rec[] = [{ ...code('done', 'pass', 190), panel_id: 'p1' }, { ...code('done', 'reject', 164), panel_id: 'p1' }].map(legacyCard)
    const panel = { id: 'p1', consensus: 'reject', has_disagreement: true, dissent_lead: null, expected_lanes: 2, decided_lanes: 2,
      lanes: lanes.map(l => ({ card_id: l['id'], phase: l['phase'], status: l['status'], verdict: l['verdict'], vendor: null, model_short: null })) }
    const p = mount(without(unit({ panel, stage_flow: flow('pass', 'pass', 'fail'), rounds: [legacyRound(round(1, [build('done', 60), ...lanes]))] }), ['retry_summary']))
    openStage(p, 'ai_verification')
    expect([rows(peek(p, 'ai_verification')), find(li(p), hasCls('fc2-ln-sub')), normText(li(p))]).toEqual([['Lane 1 Pass 3m 10s', 'Lane 2 Rejected 2m 44s'], null, expect.not.stringMatching(/Retries|Reruns|Rerun/u)])
  })
})

describe('running marks (#599): every running row spins in one phase; history stays still', () => {
  test('the current round mark, running stages, checks and reviewers spin (decorative unless the word is a count); earlier rounds and history tables never do', () => {
    const glyphs = (n: HostNode) => findAll(n, h => typeof h.props['data-glyph'] === 'string').map(h => h.node.props['data-glyph'])
    const spins = (n: HostNode) => findAll(n, byAttr('data-glyph', 'spinner')).map(h => h.node)
    const m = mount(unit({ retry_summary: { used: 1, limit: 3, rounds: ['fail', 'running'], reruns: 0 }, stage_flow: flow('pass', 'running', 'running', 'pending'),
      rounds: [round(1, [build('done', 60), code('done', 'reject', 120)], mech(6, 7, 70)), round(2, [build('done', 60), code('done', 'pass', 90), beh('running', null, 30)], { ...mech(7, 7, 78), state: 'running' })],
      specialist_review: review('blocked', [reviewer('Security', 'required', 'pending'), reviewer('Maintainability', 'advisory', 'pass')], [[1, [reviewer('Security', 'required', 'reject', ['x'])]]]) }))
    for (const c of ['build', 'mechanical_verification', 'ai_verification', 'specialist_reviews']) openStage(m, c)
    expect(glyphs(get(rt(m) as HostNode, hasCls('fc2-rt-marks')))).toEqual(['x', 'spinner'])
    const running = (c: string, sel: (n: HostNode) => boolean) => spins(get(peek(m, c), sel)).map(s => s.props['aria-label'] ?? s.props['aria-hidden'])
    expect([running('mechanical_verification', byAttr('data-name', 'Harness')), running('ai_verification', byAttr('data-status', 'running')), running('specialist_reviews', byAttr('data-reviewer', 'security'))])
      .toEqual([['Harness running'], ['true'], ['true']])
    expect(findAll(li(m), hasCls('fc2-hist')).flatMap(h => spins(h.node))).toEqual([])
    expect(new Set(spins(li(m)).map(s => JSON.stringify(s.props['style']))).size).toBe(1)
    expect(findAll(li(m), byAttr('data-glyph', 'run'))).toEqual([])
  })
})
