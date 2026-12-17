// Performance plot presentation: which served metric IDs the Insights page draws (in which section, with which
// label), how a served value reads in its unit, the plot geometry of the served points and the UTC period labels.
// Every number is served (`GET /v2/insights?performance=1`); nothing here computes a statistic.
import { fmtDur, plural, sparkPath } from '../../pure/formatters'
import type { InsightsPerformance, InsightsPerformancePoint, InsightsPerformanceSeries } from '../../types/api.generated'

export type PerfSection = 'workers' | 'checks'

export interface MetricView { readonly id: string; readonly section: PerfSection; readonly label: string; readonly help: string }

/** The metrics drawn, in display order; any other served metric is ignored (additive rollout). */
export const METRIC_VIEWS: readonly MetricView[] = [
  { id: 'run_seconds', section: 'workers', label: 'Run duration', help: 'Wall time from start to end, including tools.' },
  { id: 'step_seconds', section: 'workers', label: 'Time per step', help: 'Run wall time including tools, divided by its model calls.' },
  { id: 'call_seconds', section: 'workers', label: 'Model call duration', help: 'Measured request time of the model calls alone, without tools.' },
  { id: 'output_tokens_per_call', section: 'workers', label: 'Output tokens per call', help: 'Reported output tokens, averaged within each run.' },
  { id: 'calls_per_run', section: 'workers', label: 'Calls per run', help: 'Completed model calls of each run.' },
  { id: 'mechanical_seconds', section: 'checks', label: 'Mechanical wall time', help: 'Local Mechanical Checks wall time, excluding CI.' },
  { id: 'formal_seconds', section: 'checks', label: 'Formal hook time · sum', help: 'Measured Formal hook times added up; hooks overlap, so the sum can exceed the wall time it is part of.' },
]

const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)

const isSeries = (s: unknown): s is InsightsPerformanceSeries => isRecord(s) && typeof s['metric'] === 'string' && Array.isArray(s['points'])

/** The served `performance` block, or null when a response has none (an older backend): Insights stays legacy. */
export function performanceOf(data: unknown): InsightsPerformance | null {
  const perf = isRecord(data) ? data['performance'] : undefined
  if (!isRecord(perf) || !Array.isArray(perf['series']) || !Array.isArray(perf['phases']) || !Array.isArray(perf['routes'])) return null
  return perf as unknown as InsightsPerformance
}

export interface MetricRow { readonly view: MetricView; readonly series: InsightsPerformanceSeries }

/** The drawn rows of `section`: each known metric the response serves, in display order. */
export function rowsOf(perf: InsightsPerformance, section: PerfSection): MetricRow[] {
  const served = new Map(perf.series.filter(isSeries).map(s => [s.metric, s]))
  return METRIC_VIEWS.filter(v => v.section === section && served.has(v.id)).map(view => ({ view, series: served.get(view.id) as InsightsPerformanceSeries }))
}

const finite = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)

const oneDp = (v: number) => String(Math.round(v * 10) / 10)

/** A served value in its unit (`2.4s`, `3m 10s`, `423 tokens`, `12.5 calls`); null or non-finite reads "—". */
export function perfValue(unit: string, v: number | null | undefined): string {
  if (!finite(v)) return '—'
  if (unit === 'seconds') return v < 10 ? `${oneDp(v)}s` : fmtDur(v)
  if (unit === 'tokens') return `${Math.round(v).toLocaleString('en-US')} tokens`
  if (unit === 'calls') return `${oneDp(v)} calls`
  return oneDp(v)
}

/** The served `change_pct` of the median against the previous period; null reads "No comparison". */
export function changeText(pct: number | null | undefined): string {
  if (!finite(pct)) return 'No comparison'
  const r = Math.round(pct)
  return `${r === 0 ? '±' : r > 0 ? '+' : '−'}${Math.abs(r)}% median`
}

/** `n runs` (workers) or `n receipts` (Verification): the served sample count. */
export const countText = (section: PerfSection, n: number) => (section === 'workers' ? plural(n, 'run', 'runs') : plural(n, 'receipt', 'receipts'))

// --- plot geometry ---------------------------------------------------------------------------------------------

export const PLOT = { W: 600, H: 64, PT: 6, PB: 6 } as const

/** The x of bucket `i` of `n`: its centre, so every row's bucket `i` sits at the same x (aligned plots). */
export const bucketX = (i: number, n: number) => Number((((i + 0.5) * PLOT.W) / n).toFixed(1))

/** The y-domain top: the largest served median or P90 (null when no point has one). */
export function plotTop(points: readonly InsightsPerformancePoint[]): number | null {
  const values = points.flatMap(p => [p.median, p.p90]).filter(finite)
  return values.length === 0 ? null : Math.max(...values, Number.MIN_VALUE)
}

const plotY = (v: number, top: number) => Number((PLOT.PT + (1 - v / top) * (PLOT.H - PLOT.PT - PLOT.PB)).toFixed(1))

export type Trace = 'median' | 'p90'

/** One trace's points (null where the bucket has no value, so the path breaks there instead of bridging the gap). */
export function tracePoints(points: readonly InsightsPerformancePoint[], trace: Trace, top: number): ([number, number] | null)[] {
  return points.map((p, i) => (finite(p[trace]) ? [bucketX(i, points.length), plotY(p[trace], top)] : null))
}

/** The trace's path; a missing bucket starts a new segment. */
export const tracePath = (points: Iterable<readonly [number, number] | null>) => sparkPath(points)

// --- UTC periods ---------------------------------------------------------------------------------------------

const HOUR_MS = 3_600_000
const DAY_MS = 86_400_000

export type Grain = 'hourly' | 'daily' | 'wide'

/** A bucket's grain from its served bounds: an hour, a day, or a wider all-time bucket. */
export function grainOf(b: { readonly start_ms: number; readonly end_ms: number } | undefined): Grain {
  const width = b === undefined ? DAY_MS : b.end_ms - b.start_ms
  return width <= HOUR_MS ? 'hourly' : width <= DAY_MS ? 'daily' : 'wide'
}

export const isoDay = (ms: number) => new Date(ms).toISOString().slice(0, 10)
const hourOf = (ms: number) => new Date(ms).toISOString().slice(11, 16)
const monthDay = (ms: number) => new Date(ms).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })

/** The short axis label of a bucket start (`14:00`, `Dec 12`). */
export const tickLabel = (ms: number, grain: Grain) => (grain === 'hourly' ? hourOf(ms) : monthDay(ms))

/** The full UTC label of a bucket (`2026-12-12 14:00 UTC`, `2026-12-12`, `2026-12-01 to 2026-12-03`). */
export function periodLabel(b: { readonly start_ms: number; readonly end_ms: number }): string {
  const grain = grainOf(b)
  if (grain === 'hourly') return `${isoDay(b.start_ms)} ${hourOf(b.start_ms)} UTC`
  return grain === 'daily' ? isoDay(b.start_ms) : `${isoDay(b.start_ms)} to ${isoDay(b.end_ms - 1)}`
}

/** The axis ticks of `n` buckets: every bucket up to 8, else about five evenly spaced, always the first and last. */
export function tickIndexes(n: number): number[] {
  if (n <= 8) return Array.from({ length: n }, (_, i) => i)
  const step = Math.ceil((n - 1) / 4)
  const out = Array.from({ length: Math.ceil((n - 1) / step) }, (_, k) => k * step)
  return n - 1 - (out.at(-1) ?? 0) < step / 2 ? [...out.slice(0, -1), n - 1] : [...out, n - 1]
}

/** The UTC days (`YYYY-MM-DD`) a bucket covers up to `nowMs`: the days an hourly view can open from it. */
export function daysIn(b: { readonly start_ms: number; readonly end_ms: number }, nowMs: number): string[] {
  const first = Math.ceil(b.start_ms / DAY_MS) * DAY_MS
  const last = Math.min(b.end_ms - 1, nowMs)
  return last < first ? [] : Array.from({ length: Math.floor((last - first) / DAY_MS) + 1 }, (_, k) => isoDay(first + k * DAY_MS))
}
