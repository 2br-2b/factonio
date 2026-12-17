// Insights Performance (`GET /v2/insights?performance=1`, `v2_insights_performance`): the section between the quality
// tiles and Phase durations, aligned worker-run and Verification plots of served medians / P90s with gaps, the shared
// 24 hours range, worker-only phase / route filters, the day-to-hour zoom with Back, the data table and the legacy
// fallback. No JSX: this module loads before the harness mocks the jsx-runtime.
import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import type { UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult, RecordedQuery } from './harness'
import { byAttr, env, find, findAll, get, hasCls, keydown, makeEvent, mountArea, must, normText, setLocation } from './harness'
import type { InsightsBucket, InsightsPerformancePoint, InsightsPerformanceResponse, InsightsPerformanceSeries, InsightsResponse } from '../types/api.generated'

const perf = await import('../views/insights/perf')

const HOUR = 3_600_000
const DAY = 86_400_000
const T0 = Date.UTC(2026, 11, 1)

const bucket = (start: number, width = DAY): InsightsBucket => ({
  start_ms: start, end_ms: start + width, code_check: { pass: 1, total: 1 }, behavior_check: { pass: 1, total: 1 },
  escapes: { escaped: 0, verified: 1 }, retries: { retries: 0, units: 1 }, workstreams_started: 1,
})
const point = (b: InsightsBucket, median: number | null, p90: number | null = median, count = median === null ? 0 : 3): InsightsPerformancePoint =>
  ({ start_ms: b.start_ms, end_ms: b.end_ms, state: count === 0 ? 'empty' : 'ok', count, median, p90 })

const DAILY = [0, 1, 2, 3, 4].map(i => bucket(T0 + i * DAY))
const series = (metric: string, unit: InsightsPerformanceSeries['unit'], values: (number | null)[], o: Partial<InsightsPerformanceSeries> = {}): InsightsPerformanceSeries => ({
  metric, unit, state: 'ok', count: 12, median: 30, p90: 90, previous_median: 25, change_pct: 20,
  points: values.map((v, i) => point(DAILY[i] as InsightsBucket, v, v === null ? null : v * 2)), ...o,
})
const SERIES = [
  series('calls_per_run', 'calls', [10, 12, 9, 11, 14], { median: 11, p90: 14.5, change_pct: -3.6 }),
  series('run_seconds', 'seconds', [600, null, 700, null, 650], { median: 650, p90: 1200 }),
  series('step_seconds', 'seconds', [20, 22, 24, 26, 28], { median: 4.25, change_pct: null }),
  series('mystery_metric', 'seconds', [1, 1, 1, 1, 1]),
  series('formal_seconds', 'seconds', [null, null, null, null, null], { state: 'unavailable', count: 0, median: null, p90: null, change_pct: null }),
  series('mechanical_seconds', 'seconds', [200, 210, null, 190, 205], { state: 'partial', count: 9 }),
]
const LEGACY: InsightsResponse = {
  range: '30d', repo: null, generated_ms: T0 + 4 * DAY + 3 * HOUR, buckets: DAILY,
  tiles: [{ key: 'workstreams_count', label: 'Workstreams started', value: 5, previous: 4, delta: 1, numerator: 5, denominator: 1 }],
  phase_durations: [{ phase: 'build', label: 'Build', median_seconds: 1800, p90_seconds: 5400, count: 12 }],
}
const PERF: InsightsPerformanceResponse = {
  ...LEGACY, performance: { snapshot: 'p1.1.x', phase: null, route: null, phases: ['build', 'verify:code'], routes: ['anthropic', 'vertex'], series: SERIES },
}
const HOURLY: InsightsPerformanceResponse = {
  ...PERF, range: '24h', buckets: Array.from({ length: 24 }, (_, i) => bucket(T0 + 2 * DAY + i * HOUR, HOUR)),
  performance: { ...PERF.performance, series: [] },
}

type Opts = UseQueryOptions<unknown>
const ok = (data: unknown): QueryResult => ({ data, isLoading: false, isError: false })
const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }
const CAPS = ['v2_events', 'v2_insights', 'v2_insights_performance', 'v2_repos']

function v2Env(caps = CAPS, insights: (q: Record<string, unknown>) => QueryResult = q => ok(q['day'] ? HOURLY : PERF)): void {
  const answers: Record<string, (o: Opts) => QueryResult> = {
    status: () => ok({ capabilities: caps, attention: null }), insights: o => insights(o.queryKey[3] as Record<string, unknown>),
    repos: () => ok({ defaults: {}, repos: [{ slug: 'omnim-ai-factonio' }, { slug: 'acme-api' }] }),
  }
  env.queryData = { v2: (o: Opts) => answers[String(o.queryKey[2])]?.(o) ?? LOADING }
}

interface Page extends Mounted { at: () => unknown }
function mountInsights(query = ''): Page {
  const m = mountArea('page')
  setLocation(`#/factonio?tab=insights${query}`)
  return { ...m, at: () => { m.render(); return m.render() } }
}
const lastInsights = (): RecordedQuery => must(env.queries.filter(q => q.key[1] === 'v2' && q.key[2] === 'insights').at(-1), 'insights query')
async function request(m: Mounted): Promise<string> {
  m.rests.length = 0
  await lastInsights().fn?.({} as never)
  return must(m.rests.find(r => !r.path.startsWith('/v2/events')), 'request').path
}
const click = (n: HostNode) => (n.props['onClick'] as (e: unknown) => unknown)(makeEvent())
const change = (n: HostNode, value: string) => (n.props['onChange'] as (e: unknown) => void)({ target: { value } })
const row = (tree: unknown, metric: string) => get(tree, n => n.type === 'article' && n.props['data-metric'] === metric, metric)
const field = (n: HostNode, f: string) => normText(get(n, byAttr('data-field', f), f))
const hits = (n: HostNode) => findAll(n, hasCls('fc2-ins-hit')).map(h => h.node)

beforeEach(() => { env.navigations.length = 0 })
afterEach(() => { env.queryData = {} })

describe('performance presentation (served values only)', () => {
  test('values read in their unit; change, counts and unknown metrics', () => {
    expect([perf.perfValue('seconds', 4.25), perf.perfValue('seconds', 650), perf.perfValue('tokens', 1234.4), perf.perfValue('calls', 12.5), perf.perfValue('seconds', null), perf.perfValue('calls', Number.NaN)])
      .toEqual(['4.3s', '10m 50s', '1,234 tokens', '12.5 calls', '—', '—'])
    expect([perf.changeText(20), perf.changeText(-3.6), perf.changeText(0.2), perf.changeText(null)]).toEqual(['+20% median', '−4% median', '±0% median', 'No comparison'])
    expect([perf.countText('workers', 1), perf.countText('checks', 9)]).toEqual(['1 run', '9 receipts'])
    const p = must(perf.performanceOf(PERF))
    expect(perf.rowsOf(p, 'workers').map(r => r.view.id)).toEqual(['run_seconds', 'step_seconds', 'calls_per_run'])
    expect(perf.rowsOf(p, 'checks').map(r => r.view.id)).toEqual(['mechanical_seconds', 'formal_seconds'])
    expect([perf.performanceOf(LEGACY), perf.performanceOf({ performance: { series: 'x' } }), perf.performanceOf(null)]).toEqual([null, null, null])
  })

  test('aligned bucket-centred x, gaps break the trace, UTC labels, ticks and the days of a wider bucket', () => {
    const pts = (SERIES[1] as InsightsPerformanceSeries).points
    expect(perf.plotTop(pts)).toBe(1400)
    expect(perf.tracePoints(pts, 'median', 1400).map(p => p?.[0] ?? null)).toEqual([60, null, 300, null, 540])
    expect(perf.tracePath(perf.tracePoints(pts, 'median', 1400)).match(/M/g)?.length).toBe(3)
    expect(perf.plotTop([point(DAILY[0] as InsightsBucket, null)])).toBeNull()
    expect([perf.grainOf(bucket(T0, HOUR)), perf.grainOf(bucket(T0)), perf.grainOf(bucket(T0, 3 * DAY))]).toEqual(['hourly', 'daily', 'wide'])
    expect([perf.periodLabel(bucket(T0 + 14 * HOUR, HOUR)), perf.periodLabel(bucket(T0)), perf.periodLabel(bucket(T0, 3 * DAY))])
      .toEqual(['2026-12-01 14:00 UTC', '2026-12-01', '2026-12-01 to 2026-12-03'])
    expect([perf.tickLabel(T0 + 14 * HOUR, 'hourly'), perf.tickLabel(T0, 'daily')]).toEqual(['14:00', 'Dec 1'])
    expect([perf.tickIndexes(3), perf.tickIndexes(24), perf.tickIndexes(30)]).toEqual([[0, 1, 2], [0, 6, 12, 18, 23], [0, 8, 16, 24, 29]])
    expect(perf.daysIn(bucket(T0, 3 * DAY), T0 + DAY + 5)).toEqual(['2026-12-01', '2026-12-02'])
    expect(perf.daysIn(bucket(T0, 3 * DAY), T0 - 1)).toEqual([])
  })
})

describe('Insights Performance section', () => {
  test('one performance request; Performance sits between the quality tiles and Phase durations', async () => {
    v2Env()
    const m = mountInsights()
    const tree = m.at()
    expect(await request(m)).toBe('/v2/insights?range=30d&performance=1')
    const content = get(tree, byAttr('data-state', 'content'))
    const order = findAll(content, n => n.props['data-action'] === 'toggle-table' || hasCls('fc2-ins-perf')(n) || n.props['data-table'] === 'phases' || hasCls('fc2-ins-tiles')(n))
      .map(h => String(h.node.props['data-action'] ?? h.node.props['data-table'] ?? h.node.props['className']))
    expect(order).toEqual(['fc2-ins-tiles', 'toggle-table', 'fc2-ins-perf', 'phases'])
    const groups = findAll(tree, hasCls('fc2-ins-pgroup')).map(h => [h.node.props['data-section'], findAll(h.node, n => n.type === 'article').map(a => a.node.props['data-metric'])])
    expect(groups).toEqual([['workers', ['run_seconds', 'step_seconds', 'calls_per_run']], ['checks', ['mechanical_seconds', 'formal_seconds']]])
  })

  test('each row: served median, P90, count and change; gaps are marked and never bridged; states are visible', () => {
    v2Env()
    const tree = mountInsights().at()
    const run = row(tree, 'run_seconds')
    expect([field(run, 'median'), field(run, 'p90'), field(run, 'summary')]).toEqual(['10m 50s', 'P90 20m 0s', '12 runs · +20% median'])
    expect(field(row(tree, 'calls_per_run'), 'summary')).toBe('12 runs · −4% median')
    expect(field(row(tree, 'step_seconds'), 'summary')).toBe('12 runs · No comparison')
    const median = get(run, n => n.props['data-trace'] === 'median' && n.type === 'g')
    expect(String(get(median, hasCls('fc2-ins-tline')).props['d']).match(/M/g)?.length).toBe(3)
    expect(findAll(run, hasCls('fc2-ins-gap')).map(h => h.node.props['data-gap'])).toEqual([1, 3])
    expect(findAll(median, hasCls('fc2-ins-tdot')).length).toBe(3)
    expect(field(row(tree, 'formal_seconds'), 'none')).toBe('Unavailable: these measurements could not be read.')
    expect(field(row(tree, 'mechanical_seconds'), 'state')).toBe('Partial: some samples lack this measurement and are left out.')
    expect(field(tree as HostNode, 'formal-note')).toBe('Formal hook time is part of the Mechanical wall time, never added to it.')
    expect(normText(get(row(tree, 'step_seconds'), hasCls('fc2-ins-def')))).toContain('including tools')
    expect(normText(get(tree, hasCls('fc2-ins-legend')))).toBe('Median P90 No samples')
  })

  test('24 hours joins the shared range; phase and route narrow only the worker request and drop on a repo change', async () => {
    v2Env()
    const m = mountInsights()
    let tree = m.at()
    expect(findAll(get(tree, byAttr('aria-label', 'Range')), n => n.type === 'button').map(h => h.node.props['data-value'])).toEqual(['24h', '7d', '30d', 'all'])
    expect(findAll(get(tree, byAttr('name', 'phase')), n => n.type === 'option').map(h => normText(h.node))).toEqual(['All phases', 'build', 'verify:code'])
    change(get(tree, byAttr('name', 'phase')), 'build')
    tree = m.at()
    change(get(tree, byAttr('name', 'route')), 'vertex')
    tree = m.at()
    expect(await request(m)).toBe('/v2/insights?range=30d&performance=1&phase=build&route=vertex')
    change(get(tree, byAttr('name', 'repo')), 'acme-api')
    m.at()
    expect(await request(m)).toBe('/v2/insights?range=30d&repo=acme-api&performance=1')
    click(get(m.at(), n => n.props['data-value'] === '24h'))
    m.at()
    expect(env.navigations.at(-1)).toBe('/factonio?tab=insights&repo=acme-api&range=24h')
    expect(await request(m)).toBe('/v2/insights?range=24h&repo=acme-api&performance=1')
  })

  test('a selected day is marked in every row; View hourly opens its 24 UTC hours and Back restores window, filters and selection', async () => {
    v2Env()
    const m = mountInsights('&range=7d')
    let tree = m.at()
    change(get(tree, byAttr('name', 'phase')), 'build')
    tree = m.at()
    click(must(hits(row(tree, 'run_seconds'))[2]))
    tree = m.at()
    expect(findAll(tree, hasCls('fc2-ins-selband')).length).toBe(4)
    expect(normText(get(tree, byAttr('data-field', 'selection')))).toBe('Selected 2026-12-03 View hourly Clear')
    click(get(tree, byAttr('data-action', 'view-hourly')))
    tree = m.at()
    expect(await request(m)).toBe('/v2/insights?range=24h&performance=1&day=2026-12-03&phase=build')
    expect(normText(get(tree, byAttr('id', 'fc2-ins-scope-h')))).toBe('2026-12-03 · hourly · All repositories')
    expect(field(tree as HostNode, 'period')).toBe('Hourly · 2026-12-03 · UTC · Median change against the previous period.')
    expect(normText(get(tree, byAttr('data-action', 'zoom-back')))).toBe('← Back to 7 days')
    expect(find(tree, byAttr('data-action', 'view-hourly'))).toBeNull()
    change(get(tree, byAttr('name', 'phase')), 'verify:code')
    tree = m.at()
    click(get(tree, byAttr('data-action', 'zoom-back')))
    tree = m.at()
    expect(await request(m)).toBe('/v2/insights?range=7d&performance=1&phase=build')
    expect([field(tree as HostNode, 'selection'), get(tree, byAttr('name', 'phase')).props['value']]).toEqual(['Selected 2026-12-03 View hourly Clear', 'build'])
    click(get(tree, byAttr('data-action', 'clear-selection')))
    expect(find(m.at(), byAttr('data-field', 'selection'))).toBeNull()
    expect(env.navigations).toEqual([])
  })

  test('Back stays while the hourly reply loads, fails, is empty or has no performance, and restores without retrying the day', async () => {
    let retried = 0
    const failed: QueryResult = { data: undefined, isError: true, error: new Error('503: {"detail":{"code":"store_unavailable","message":"Hourly data unavailable"}}'), refetch: () => { retried++; return Promise.resolve() } }
    const replies: [string, QueryResult][] = [['loading', LOADING], ['error', failed], ['empty', ok({ ...HOURLY, tiles: [] })], ['no performance', ok({ ...LEGACY, range: '24h', buckets: HOURLY.buckets })]]
    for (const [name, hourly] of replies) {
      v2Env(CAPS, q => (q['day'] ? hourly : ok(PERF)))
      const m = mountInsights('&range=7d')
      change(get(m.at(), byAttr('name', 'phase')), 'build')
      click(must(hits(row(m.at(), 'run_seconds'))[2]))
      click(get(m.at(), byAttr('data-action', 'view-hourly')))
      const tree = m.at()
      expect([name, await request(m)]).toEqual([name, '/v2/insights?range=24h&performance=1&day=2026-12-03&phase=build'])
      expect([name, find(tree, hasCls('fc2-ins-perf')), normText(get(tree, byAttr('id', 'fc2-ins-scope-h')))]).toEqual([name, null, '2026-12-03 · hourly · All repositories'])
      click(get(tree, byAttr('data-action', 'zoom-back')))
      const back = m.at()
      expect([name, await request(m), get(back, byAttr('name', 'phase')).props['value'], find(back, byAttr('data-action', 'zoom-back'))])
        .toEqual([name, '/v2/insights?range=7d&performance=1&phase=build', 'build', null])
      expect([name, normText(get(back, byAttr('id', 'fc2-ins-scope-h'))), lastInsights().key[3]]).toEqual([name, 'Last 7 days · All repositories', { range: '7d', repo: '', performance: '1', phase: 'build', route: '' }])
    }
    expect([retried, env.navigations]).toEqual([0, []])
  })

  test('a shared range or repository choice leaves the hourly view; returning to the origin never revives it', async () => {
    v2Env()
    const m = mountInsights('&range=7d')
    const zoomIn = async () => {
      click(must(hits(row(m.at(), 'run_seconds'))[2]))
      click(get(m.at(), byAttr('data-action', 'view-hourly')))
      m.at()
      expect(await request(m)).toContain('day=2026-12-03')
    }
    const pick = async (value: string) => { click(get(m.at(), n => n.props['data-value'] === value)); m.at(); return request(m) }
    await zoomIn()
    expect(await pick('30d')).toBe('/v2/insights?range=30d&performance=1')
    expect(await pick('7d')).toBe('/v2/insights?range=7d&performance=1')
    expect(normText(get(m.at(), byAttr('id', 'fc2-ins-scope-h')))).toBe('Last 7 days · All repositories')
    await zoomIn()
    expect(await pick('7d')).toBe('/v2/insights?range=7d&performance=1')
    expect(find(m.at(), byAttr('data-action', 'zoom-back'))).toBeNull()
    await zoomIn()
    change(get(m.at(), byAttr('name', 'repo')), 'acme-api')
    m.at()
    expect(await request(m)).toBe('/v2/insights?range=7d&repo=acme-api&performance=1')
    change(get(m.at(), byAttr('name', 'repo')), '')
    m.at()
    expect(await request(m)).toBe('/v2/insights?range=7d&performance=1')
    expect(find(m.at(), byAttr('data-action', 'zoom-back'))).toBeNull()
  })

  test('filters dropped by a repository change stay dropped when the repository comes back', async () => {
    v2Env()
    const m = mountInsights()
    change(get(m.at(), byAttr('name', 'phase')), 'build')
    change(get(m.at(), byAttr('name', 'repo')), 'acme-api')
    change(get(m.at(), byAttr('name', 'repo')), '')
    m.at()
    expect(await request(m)).toBe('/v2/insights?range=30d&performance=1')
    expect(get(m.at(), byAttr('name', 'phase')).props['value']).toBe('')
  })

  test('a wider all-time bucket offers its own days; the plots are one keyboard slider each', async () => {
    const wide = { ...PERF, range: 'all' as const, buckets: [bucket(T0, 3 * DAY), bucket(T0 + 3 * DAY, 3 * DAY)] }
    wide.performance = { ...PERF.performance, series: [series('run_seconds', 'seconds', [600, 700])] }
    v2Env(CAPS, q => ok(q['day'] ? HOURLY : wide))
    const m = mountInsights('&range=all')
    let tree = m.at()
    const plot = get(row(tree, 'run_seconds'), n => n.type === 'svg')
    expect([plot.props['role'], plot.props['tabIndex'], plot.props['aria-valuetext']]).toEqual(['slider', 0, 'No period selected'])
    expect(keydown(plot, 'End').prevented).toBe(true)
    tree = m.at()
    const slider = get(row(tree, 'run_seconds'), n => n.type === 'svg')
    expect([slider.props['aria-valuenow'], slider.props['aria-valuetext']]).toEqual([1, '2026-12-04 to 2026-12-06: median 11m 40s, P90 23m 20s, 3 samples'])
    keydown(slider, 'Home')
    tree = m.at()
    const day = get(tree, byAttr('name', 'day'))
    expect(findAll(day, n => n.type === 'option').map(h => h.node.props['value'])).toEqual(['2026-12-01', '2026-12-02', '2026-12-03'])
    change(day, '2026-12-02')
    tree = m.at()
    click(get(tree, byAttr('data-action', 'view-hourly')))
    m.at()
    expect(await request(m)).toBe('/v2/insights?range=24h&performance=1&day=2026-12-02')
  })

  test('the performance table holds the same served values per UTC period', () => {
    v2Env()
    const m = mountInsights()
    click(get(m.at(), byAttr('data-action', 'toggle-perf-table')))
    const table = get(m.at(), byAttr('data-table', 'performance'))
    expect(findAll(get(table, n => n.type === 'thead'), n => n.props['scope'] === 'colgroup').map(h => normText(h.node)))
      .toEqual(['Run duration', 'Time per step', 'Calls per run', 'Mechanical wall time', 'Formal hook time · sum'])
    const body = findAll(get(table, n => n.type === 'tbody'), n => n.type === 'tr').map(h => normText(h.node))
    expect(body[1]).toBe('2026-12-02 — — 0 22s 44s 3 12 calls 24 calls 3 3m 30s 7m 0s 3 — — 0')
  })
})

describe('Insights without performance', () => {
  test('an older backend: legacy ranges and request, no Performance, and a 24 hours deep link falls back with a note', async () => {
    v2Env(['v2_events', 'v2_insights', 'v2_repos'], () => ok(LEGACY))
    const m = mountInsights('&range=24h')
    const tree = m.at()
    expect(await request(m)).toBe('/v2/insights?range=30d')
    expect(findAll(get(tree, byAttr('aria-label', 'Range')), n => n.type === 'button').map(h => h.node.props['data-value'])).toEqual(['7d', '30d', 'all'])
    expect(field(tree as HostNode, 'range-note')).toBe('24 hours needs a newer Factonio backend; showing the last 30 days.')
    expect([find(tree, hasCls('fc2-ins-perf')), find(tree, byAttr('name', 'phase'))]).toEqual([null, null])
  })

  test('an older backend says Performance is not served yet, sends no performance request and draws no chart', async () => {
    v2Env(['v2_events', 'v2_insights', 'v2_repos'], () => ok(LEGACY))
    const m = mountInsights()
    let tree = m.at()
    const note = get(tree, byAttr('data-field', 'perf-note'))
    expect([note.props['role'], normText(note)]).toEqual(['status', "This Factonio backend doesn't provide performance metrics yet; update it to see Performance."])
    expect(await request(m)).toBe('/v2/insights?range=30d')
    click(get(tree, n => n.props['data-value'] === 'all'))
    tree = m.at()
    expect(await request(m)).toBe('/v2/insights?range=all')
    expect([find(tree, hasCls('fc2-ins-perf')), find(tree, n => n.type === 'svg' && n.props['role'] === 'slider'), find(tree, byAttr('data-field', 'perf-note')) !== null])
      .toEqual([null, null, true])
    expect(findAll(tree, n => n.type === 'article').length).toBe(1)
  })

  test('a response without a performance block keeps legacy Insights; errors stay errors with a retry', () => {
    v2Env(CAPS, () => ok(LEGACY))
    const tree = mountInsights().at()
    expect([find(tree, hasCls('fc2-ins-perf')), findAll(tree, n => n.type === 'article').length]).toEqual([null, 1])
    let retried = 0
    v2Env(CAPS, () => ({ data: undefined, isError: true, error: new Error('503: {"detail":{"code":"store_unavailable","message":"Insights stores are unavailable."}}'), refetch: () => { retried++; return Promise.resolve() } }))
    const failed = mountInsights().at()
    expect(normText(get(failed, byAttr('data-state', 'error')))).toBe('Insights stores are unavailable.')
    click(get(failed, byAttr('data-action', 'retry')))
    expect(retried).toBe(1)
    v2Env(CAPS, () => ({ data: PERF, isError: true, error: new Error('network') }))
    const stale = mountInsights().at()
    expect([find(stale, hasCls('fc2-ins-perf')) !== null, find(stale, n => normText(n) === 'Live updates paused · retrying') !== null, find(stale, byAttr('data-action', 'retry'))]).toEqual([true, true, null])
  })

  test('every scope is its own query key, so a late reply for an old scope never renders in a new one', () => {
    v2Env()
    const m = mountInsights()
    const tree = m.at()
    expect(lastInsights().key.slice(2)).toEqual(['insights', { range: '30d', repo: '', performance: '1', phase: '', route: '' }])
    change(get(tree, byAttr('name', 'phase')), 'build')
    m.at()
    expect(lastInsights().key.slice(2)).toEqual(['insights', { range: '30d', repo: '', performance: '1', phase: 'build', route: '' }])
  })
})
