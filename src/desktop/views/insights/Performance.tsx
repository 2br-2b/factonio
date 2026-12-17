import type { ChangeEvent, KeyboardEvent } from 'react'
import { useState } from '../../api/runtime'
import type { InsightsBucket, InsightsPerformance, InsightsPerformancePoint } from '../../types/api.generated'
import type { Grain, MetricRow, PerfSection, Trace } from './perf'
import {
  PLOT, bucketX, changeText, countText, daysIn, grainOf, periodLabel, perfValue, plotTop, rowsOf, tickIndexes, tickLabel,
  tracePath, tracePoints,
} from './perf'

/** The worker-only narrowing: `''` is every served choice. */
export interface PerfFilters { readonly phase: string; readonly route: string }

export interface PerformanceProps {
  /** The request scope: a selection belongs to it and drops when it changes. */
  readonly scope: string
  readonly perf: InsightsPerformance
  readonly buckets: readonly InsightsBucket[]
  readonly nowMs: number
  readonly filters: PerfFilters
  readonly onFilters: (next: PerfFilters) => void
  /** Open the hourly view of one UTC day (`YYYY-MM-DD`); absent while already hourly. */
  readonly onZoom: ((day: string) => void) | null
  /** The UTC day of the hourly view (its Back lives with the page scope), or null when not zoomed. */
  readonly day: string | null
}

const GRAIN_TEXT: Readonly<Record<Grain, string>> = { hourly: 'Hourly', daily: 'Daily', wide: 'Multi-day buckets' }

function Key({ trace, label }: { trace: Trace; label: string }) {
  return <span className="fc2-ins-key">
    <svg key="s" className="fc2-ins-trace" data-trace={trace} viewBox="0 0 24 8" width={24} height={8} aria-hidden="true">
      <path key="l" className="fc2-ins-tline" d="M0,4H24" />
      <path key="d" className="fc2-ins-tdot" d="M12,4h0" />
    </svg>
    {label}
  </span>
}

function Legend() {
  return <p className="fc2-ins-legend">
    <Key key="m" trace="median" label="Median" />
    <Key key="p" trace="p90" label="P90" />
    <span key="g" className="fc2-ins-key">
      <svg key="s" viewBox="0 0 24 8" width={24} height={8} aria-hidden="true"><path className="fc2-ins-gap" d="M2,6H22" /></svg>
      {'No samples'}
    </span>
  </p>
}

function Period({ grain, day, zoomable }: { grain: Grain; day: string | null; zoomable: boolean }) {
  return <p className="fc2-help fc2-ins-period" data-field="period">
    {`${GRAIN_TEXT[grain]}${day === null ? '' : ` · ${day}`} · UTC · Median change against the previous period.${zoomable ? ' Select a period to view it hourly.' : ''}`}
  </p>
}

interface ChoiceProps { readonly name: string; readonly label: string; readonly all: string | null; readonly value: string; readonly choices: readonly string[]; readonly onChange: (v: string) => void }

/** A served-choices select; `all` (when given) is the `''` option, every served choice. */
function Choice({ name, label, all, value, choices, onChange }: ChoiceProps) {
  return <select className="fc2-in" name={name} aria-label={label} value={value} onChange={(e: ChangeEvent<HTMLSelectElement>) => onChange(String(e.target.value))}>
    {all === null ? null : <option key="" value="">{all}</option>}
    {choices.map(c => <option key={c} value={c}>{c}</option>)}
  </select>
}

function Marks({ points, trace, top }: { points: readonly InsightsPerformancePoint[]; trace: Trace; top: number }) {
  const at = tracePoints(points, trace, top)
  return <g className="fc2-ins-trace" data-trace={trace}>
    <path key="l" className="fc2-ins-tline" d={tracePath(at)} />
    {at.map((p, i) => (p === null ? null : <path key={String(i)} className="fc2-ins-tdot" d={`M${p[0]},${p[1]}h0`} />))}
  </g>
}

/** Arrow keys, Home and End move the selected period; the selection is shared by every plot. */
function stepKey(key: string, sel: number | null, n: number): number | null {
  const last = n - 1
  if (key === 'Home') return 0
  if (key === 'End') return last
  if (key === 'ArrowLeft' || key === 'ArrowDown') return sel === null ? last : Math.max(0, sel - 1)
  if (key === 'ArrowRight' || key === 'ArrowUp') return sel === null ? last : Math.min(last, sel + 1)
  return null
}

interface PlotProps { readonly row: MetricRow; readonly buckets: readonly InsightsBucket[]; readonly sel: number | null; readonly onSelect: (i: number) => void }

function valueText({ row, buckets, sel }: Omit<PlotProps, 'onSelect'>): string {
  const p = sel === null ? undefined : row.series.points[sel]
  const b = sel === null ? undefined : buckets[sel]
  if (p === undefined || b === undefined) return 'No period selected'
  const unit = row.series.unit
  return `${periodLabel(b)}: ${p.count === 0 ? 'no samples' : `median ${perfValue(unit, p.median)}, P90 ${perfValue(unit, p.p90)}, ${p.count} samples`}`
}

function Plot(props: PlotProps) {
  const { row, sel, onSelect } = props
  const points = row.series.points
  const n = points.length
  const top = plotTop(points)
  if (top === null) return <p className="fc2-help fc2-ins-none" data-field="none">{row.series.state === 'unavailable' ? 'Unavailable: these measurements could not be read.' : 'No measured samples in this range.'}</p>
  const onKeyDown = (e: KeyboardEvent) => {
    const next = stepKey(e.key, sel, n)
    if (next !== null) { e.preventDefault(); onSelect(next) }
  }
  const slot = PLOT.W / n
  return <svg className="fc2-ins-plot" viewBox={`0 0 ${PLOT.W} ${PLOT.H}`} preserveAspectRatio="none" role="slider" tabIndex={0} data-points={n}
    aria-label={`${row.view.label} per period`} aria-valuemin={0} aria-valuemax={n - 1} aria-valuenow={sel ?? undefined} aria-valuetext={valueText(props)} onKeyDown={onKeyDown}>
    <line key="b" className="fc2-ins-base" x1={0} x2={PLOT.W} y1={PLOT.H - PLOT.PB} y2={PLOT.H - PLOT.PB} />
    {sel === null ? null : <rect key="s" className="fc2-ins-selband" x={sel * slot} y={0} width={slot} height={PLOT.H} />}
    {points.map((p, i) => (p.count === 0 ? <path key={`g${i}`} className="fc2-ins-gap" data-gap={i} d={`M${(i * slot + 2).toFixed(1)},${PLOT.H - 2}H${((i + 1) * slot - 2).toFixed(1)}`} /> : null))}
    <Marks key="p" points={points} trace="p90" top={top} />
    <Marks key="m" points={points} trace="median" top={top} />
    {points.map((_, i) => <rect key={`h${i}`} className="fc2-ins-hit" data-index={i} x={i * slot} y={0} width={slot} height={PLOT.H} onClick={() => onSelect(i)} />)}
  </svg>
}

function Axis({ buckets }: { buckets: readonly InsightsBucket[] }) {
  const n = buckets.length
  const grain = grainOf(buckets[0])
  return <div className="fc2-ins-axis" aria-hidden="true">
    {tickIndexes(n).map(i => <span key={String(i)} data-edge={i === 0 ? 'start' : i === n - 1 ? 'end' : undefined}
      style={{ left: `${((bucketX(i, n) / PLOT.W) * 100).toFixed(2)}%` }}>{tickLabel((buckets[i] as InsightsBucket).start_ms, grain)}</span>)}
  </div>
}

const STATE_NOTE: Readonly<Record<string, string>> = {
  partial: 'Partial: some samples lack this measurement and are left out.',
  unavailable: 'Unavailable: these measurements could not be read.',
}

function Row({ row, section, ...plot }: PlotProps & { section: PerfSection }) {
  const { view, series } = row
  const id = `fc2-ins-perf-${view.id}`
  const note = series.state === 'partial' && series.count > 0 ? STATE_NOTE['partial'] : null
  return <article className="fc2-ins-prow" data-metric={view.id} data-state={series.state} aria-labelledby={id}>
    <div key="s" className="fc2-ins-pstat">
      <h5 key="h" id={id} className="fc2-ins-tile-h">{view.label}</h5>
      <p key="v" className="fc2-ins-pval">
        <span key="m" data-field="median">{perfValue(series.unit, series.median)}</span>
        <span key="p" className="fc2-ins-p90" data-field="p90">{`P90 ${perfValue(series.unit, series.p90)}`}</span>
      </p>
      <p key="c" className="fc2-help" data-field="summary">{`${countText(section, series.count)} · ${changeText(series.change_pct)}`}</p>
      <p key="d" className="fc2-help fc2-ins-def">{view.help}</p>
      {note === null ? null : <p key="n" className="fc2-help" data-field="state">{note}</p>}
    </div>
    <div key="p" className="fc2-ins-pplot">
      <Plot key="p" row={row} {...plot} />
      {plotTop(series.points) === null ? null : <Axis key="a" buckets={plot.buckets} />}
    </div>
  </article>
}

interface SelectionProps {
  readonly bucket: InsightsBucket
  readonly nowMs: number
  readonly onZoom: PerformanceProps['onZoom']
  readonly onClear: () => void
}

/** The selected period (marked in every plot) and, from a day or a wider bucket, its hourly view. */
function Selection({ bucket, nowMs, onZoom, onClear }: SelectionProps) {
  const grain = grainOf(bucket)
  const days = onZoom === null || grain === 'hourly' ? [] : daysIn(bucket, nowMs)
  const [day, setDay] = useState('')
  const chosen = days.includes(day) ? day : (days[0] ?? '')
  return <div className="fc2-ins-selbar" data-field="selection">
    <span key="l">{`Selected ${periodLabel(bucket)}`}</span>
    {days.length > 1 ? <Choice key="d" name="day" label="Day to view hourly" all={null} value={chosen} choices={days} onChange={setDay} /> : null}
    {onZoom === null || chosen === '' ? null
      : <button key="z" type="button" className="fc2-btn fc2-btn--sm" data-action="view-hourly" onClick={() => onZoom(chosen)}>{'View hourly'}</button>}
    <button key="c" type="button" className="fc2-btn fc2-btn--sm" data-action="clear-selection" onClick={onClear}>{'Clear'}</button>
  </div>
}

const cell = (row: MetricRow, i: number, field: 'median' | 'p90') => perfValue(row.series.unit, row.series.points[i]?.[field])

function PerfTable({ rows, buckets }: { rows: readonly MetricRow[]; buckets: readonly InsightsBucket[] }) {
  return <table className="fc2-ins-table" data-table="performance">
    <caption key="c" className="fc2-sr-only">{'Performance per UTC period: median, P90 and sample count of each measurement'}</caption>
    <thead key="h">
      <tr key="1"><th key="p" scope="col" rowSpan={2}>{'Period (UTC)'}</th>{rows.map(r => <th key={r.view.id} scope="colgroup" colSpan={3}>{r.view.label}</th>)}</tr>
      <tr key="2">{rows.flatMap(r => [['m', 'Median'], ['9', 'P90'], ['n', 'Samples']].map(([k, t]) => <th key={`${r.view.id}${k}`} scope="col" className="fc2-num">{t}</th>))}</tr>
    </thead>
    <tbody key="b">
      {buckets.map((b, i) => <tr key={String(b.start_ms)}>
        <th key="p" scope="row">{periodLabel(b)}</th>
        {rows.flatMap(r => [
          <td key={`${r.view.id}m`} className="fc2-num">{cell(r, i, 'median')}</td>,
          <td key={`${r.view.id}9`} className="fc2-num">{cell(r, i, 'p90')}</td>,
          <td key={`${r.view.id}n`} className="fc2-num">{String(r.series.points[i]?.count ?? '—')}</td>,
        ])}
      </tr>)}
    </tbody>
  </table>
}

function TableToggle({ rows, buckets }: { rows: readonly MetricRow[]; buckets: readonly InsightsBucket[] }) {
  const [open, setOpen] = useState(false)
  return <div className="fc2-ins-sec">
    <button key="b" type="button" className="fc2-btn fc2-btn--sm" data-action="toggle-perf-table" aria-expanded={open ? 'true' : 'false'} aria-controls="fc2-ins-perf-table" onClick={() => setOpen(o => !o)}>
      {open ? 'Hide the performance table' : 'Show the performance table'}
    </button>
    <div key="t" id="fc2-ins-perf-table" role="region" aria-label="Performance table" tabIndex={open ? 0 : undefined} hidden={!open}>{open ? <PerfTable rows={rows} buckets={buckets} /> : null}</div>
  </div>
}

function WorkerHead({ perf, filters, onFilters }: Pick<PerformanceProps, 'perf' | 'filters' | 'onFilters'>) {
  return <div className="fc2-ins-pgroup-head">
    <h4 key="h" className="fc2-ins-h">{'Worker runs'}</h4>
    <Choice key="p" name="phase" label="Worker phase" all="All phases" value={filters.phase} choices={perf.phases} onChange={phase => onFilters({ ...filters, phase })} />
    <Choice key="r" name="route" label="Worker route" all="All routes" value={filters.route} choices={perf.routes} onChange={route => onFilters({ ...filters, route })} />
  </div>
}

/** Performance (served `performance`): aligned worker-run and Verification plots over the page's buckets. */
export function Performance(props: PerformanceProps) {
  const { perf, buckets, nowMs, onZoom } = props
  const [sel, setSel] = useState<{ readonly scope: string; readonly i: number } | null>(null)
  const at = sel !== null && sel.scope === props.scope && sel.i < buckets.length ? sel.i : null
  const plot = { buckets, sel: at, onSelect: (i: number) => setSel({ scope: props.scope, i }) }
  const workers = rowsOf(perf, 'workers')
  const checks = rowsOf(perf, 'checks')
  return <section className="fc2-ins-perf" aria-labelledby="fc2-ins-perf-h" data-grain={grainOf(buckets[0])}>
    <div key="h" className="fc2-ins-pgroup-head"><h3 key="h" id="fc2-ins-perf-h" className="fc2-ins-h">{'Performance'}</h3><Legend key="l" /></div>
    <Period key="p" grain={grainOf(buckets[0])} day={props.day} zoomable={onZoom !== null} />
    {at === null ? null : <Selection key="s" bucket={buckets[at] as InsightsBucket} nowMs={nowMs} onZoom={onZoom} onClear={() => setSel(null)} />}
    <div key="w" className="fc2-ins-pgroup" data-section="workers">
      <WorkerHead key="h" perf={perf} filters={props.filters} onFilters={props.onFilters} />
      {workers.map(row => <Row key={row.view.id} row={row} section="workers" {...plot} />)}
    </div>
    {checks.length === 0 ? null : <div key="c" className="fc2-ins-pgroup" data-section="checks">
      <div key="h" className="fc2-ins-pgroup-head"><h4 key="h" className="fc2-ins-h">{'Verification'}</h4><span key="s" className="fc2-help">{'Successful Mechanical Verification receipts'}</span></div>
      {checks.map(row => <Row key={row.view.id} row={row} section="checks" {...plot} />)}
      <p key="n" className="fc2-help" data-field="formal-note">{'Formal hook time is part of the Mechanical wall time, never added to it.'}</p>
    </div>}
    <TableToggle key="t" rows={[...workers, ...checks]} buckets={buckets} />
  </section>
}
