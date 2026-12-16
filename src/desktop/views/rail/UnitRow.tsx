import type { PluginContext } from '@hermes/plugin-sdk'
import { useCardClock } from '../../api/clock'
import { openExternalUrl, useFocusWhen } from '../../api/host'
import type { Disclosure } from '../../api/host'
import { PAGE_TABS, resolveTab, useRoute } from '../../api/routes'
import { Glyph } from '../../components/Glyph'
import type { ScreenQuery } from '../../components/ScreenState'
import { ScreenState } from '../../components/ScreenState'
import { Spine, StateGlyph } from '../../components/Spine'
import { fmtDur } from '../../pure/formatters'
import type { ChangeV2, InboxItemV2, StageV2, TaxonomyResponse, UnitDetailV2, UnitSummaryV2, WorkstreamDetailResponse } from '../../types/api.generated'
import { liveSeconds, stageId, stageLabels, stageOpenRule } from './railData'
import { domId, UnitSpine } from './UnitSpine'
import type { StageDisclosure } from './UnitSpine'

const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>

/** Merged and done rows carry the completed dot the finished Define / Design rows carry. */
const isComplete = (u: UnitSummaryV2) => u.state === 'merged' || u.state === 'done'

const text = (v: unknown): string => (typeof v === 'string' ? v.trim() : '')

type TimedUnit = UnitSummaryV2 & { active_seconds: number }

/** A served clock (null `active_seconds`: execution time unavailable; a backend without timers): else no timer. */
const hasTimer = (u: UnitSummaryV2): u is TimedUnit => typeof u.active_seconds === 'number' && Array.isArray(u.live_anchors_ms)

function UnitTime({ unit }: { unit: TimedUnit }) {
  const text = fmtDur(liveSeconds(unit, useCardClock(unit.live_anchors_ms.length > 0)))
  return <span className="fc2-urow-time" title="Active time">{text}</span>
}

/** Running: the spinner and the served live active time; a served need: a flat `◆ Needs you` (the amber head is the
 * chip); else nothing. */
function RightSlot({ unit }: { unit: UnitSummaryV2 }) {
  if (unit.state === 'running') {
    return <span className="fc2-urow-run">
      <span key="g" className="fc2-tone" data-tone="info"><Glyph kind="spin" label="Running" /></span>
      {hasTimer(unit) ? <UnitTime key="t" unit={unit} /> : null}
    </span>
  }
  return unit.need ? <span className="fc2-urow-need" data-tone="warn"><Glyph key="g" kind="dia" label={null} />{'Needs you'}</span> : null
}

/** The change: a forge number as `#<n> ↗` opening its served URL outside the app; a local branch by name, no link. */
function ChangeRef({ ctx, change, title }: { ctx: PluginContext; change: ChangeV2; title: string }) {
  const name = typeof change.change_id === 'number' ? `#${change.change_id}` : String(change.change_id)
  const url = text(change.url)
  if (url === '') return <code className="fc2-mono fc2-urow-pr">{name}</code>
  return <button type="button" className="fc2-link fc2-mono fc2-urow-pr" data-action="open-change" title={`Open ${name} of ${title} on the forge`}
    onClick={() => openExternalUrl(ctx, url)}>{`${name} \u2197`}</button>
}

const DAY = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short' })
const FULL = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })

/** The served merge date (`change.merged_ms`, recorded by the Decision Trail); nothing when none is served. */
function MergedOn({ ms }: { ms: number | null | undefined }) {
  if (typeof ms !== 'number' || !Number.isFinite(ms)) return null
  const at = new Date(ms)
  if (Number.isNaN(at.getTime())) return null
  return <time className="fc2-urow-date" dateTime={at.toISOString()} title={`Merged ${FULL.format(at)}`}>{DAY.format(at)}</time>
}

/** Line 2, on every unit: the four-stage spine, the served badge word, the change and the served merge date. A running
 * unit's one spinner sits in its header, so its spine marks a running stage still. */
function Line2({ ctx, unit, taxonomy }: { ctx: PluginContext; unit: UnitSummaryV2; taxonomy: TaxonomyResponse | null }) {
  const badge = text(unit.badge)
  const line = text(unit.status_line)
  return <div className="fc2-urow-sub">
    <Spine key="s" states={unit.spine} labels={stageLabels(taxonomy)} still={unit.state === 'running'} />
    {badge === '' ? null : <span key="b" className="fc2-urow-badge" data-tone={unit.tone ?? undefined} title={line || undefined}>{badge}</span>}
    {unit.change ? <ChangeRef key="c" ctx={ctx} change={unit.change} title={unit.title} /> : null}
    <MergedOn key="d" ms={unit.change?.merged_ms} />
  </div>
}

type Route = ReturnType<typeof useRoute>

/**
 * True while the Inspector shows this unit (the `Work` tab, also through an alias or a bare `/factonio`); a routed
 * `item` wins over `ws`/`unit` (the gate is the detail then), so the Inspector link is not current.
 */
const inInspector = (route: Route, workstream: string, key: string) =>
  resolveTab(route.tab, route.workstream, PAGE_TABS) === 'work' && route.item === null && route.ws === workstream && route.unit === key

/** The unit's served detail; a payload without a `units` array (outside the contract) finds none rather than throwing. */
function servedUnit(detail: WorkstreamDetailResponse | undefined, key: string): UnitDetailV2 | undefined {
  const units: unknown = detail?.units
  return Array.isArray(units) ? (units as readonly UnitDetailV2[]).find(u => u.key === key) : undefined
}

export interface UnitRowProps {
  ctx: PluginContext
  workstream: string
  unit: UnitSummaryV2
  /** The unit's rail identity (`unitId`): keys its open override and its stages' overrides. */
  id: string
  /** The section's one workstream detail query (never one per row; enabled only while one of its units is open). */
  detail: ScreenQuery<WorkstreamDetailResponse>
  paused: boolean
  /** The unit's needs-you inbox item (served `need.item_id`), when the inbox in scope serves it. */
  item: InboxItemV2 | undefined
  taxonomy: TaxonomyResponse | null
  open: boolean
  onOpen: (open: boolean) => void
  /** The rail's open/closed overrides (this unit's stages are keyed under `id`). */
  disclosure: Disclosure
  /** Changed and truthy (a `Show unit`): the row scrolls into view and takes focus. */
  focus: unknown
}

/** Each stage's detail: open by default while its served spine status is in trouble, else as last toggled at that status. */
const stageDisclosure = (d: Disclosure, id: string, unit: UnitSummaryV2): StageDisclosure => {
  const rule = (s: StageV2) => [stageId(id, s.stage), ...stageOpenRule(unit, s.stage, s.status)] as const
  return {
    isOpen: s => d.isOpen(...rule(s)),
    set: (s, open) => d.set(...rule(s), open),
  }
}

/**
 * A unit disclosure row rendered from the list summary alone, with line 2 under it: a click opens or closes its Signal
 * Spine in place and never navigates, at any width. Only the open unit's `… in dashboard ↗` links change the main
 * canvas; `#<n> ↗` opens the forge outside the app.
 */
export function UnitRow(p: UnitRowProps) {
  const route = useRoute()
  const ref = useFocusWhen<HTMLButtonElement>(p.focus)
  const key = p.unit.key
  const bodyId = domId('ub', p.workstream, key)
  const shown = inInspector(route, p.workstream, key)
  const live = p.open ? servedUnit(p.detail.data, key) : undefined
  return <li className="fc2-u" data-unit={key} data-state={p.unit.state} data-activity={p.unit.activity} data-open={p.open ? 'true' : 'false'}>
    <button key="row" ref={ref} type="button" className="fc2-urow" data-action="toggle-unit" data-unit={key} data-state={p.unit.state}
      aria-expanded={p.open ? 'true' : 'false'} aria-controls={p.open ? bodyId : undefined} onClick={() => p.onOpen(!p.open)}>
      {CHEVRON}
      <span key="t" className="fc2-urow-title">{isComplete(p.unit) ? <StateGlyph key="d" state="pass" label="Completed" /> : null}{p.unit.title}</span>
      <RightSlot key="r" unit={p.unit} />
    </button>
    <Line2 key="l2" ctx={p.ctx} unit={p.unit} taxonomy={p.taxonomy} />
    {p.open ? <ScreenState key="body" query={p.detail} paused={p.paused}>
      {() => (live === undefined ? <p className="fc2-rail-calm">{'That unit is not in this workstream.'}</p>
        : <UnitSpine ctx={p.ctx} workstream={p.workstream} unit={live} item={p.item} taxonomy={p.taxonomy} current={shown} stages={stageDisclosure(p.disclosure, p.id, p.unit)} bodyId={bodyId} />)}
    </ScreenState> : null}
  </li>
}
