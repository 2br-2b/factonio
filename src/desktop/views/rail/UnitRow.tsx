import type { PluginContext } from '@hermes/plugin-sdk'
import { useCardClock } from '../../api/clock'
import { useFocusWhen } from '../../api/host'
import type { Disclosure, RailScope } from '../../api/host'
import { PAGE_TABS, inspectorHref, resolveTab, useRoute } from '../../api/routes'
import { Badge } from '../../components/Badge'
import { Glyph, MergeIcon } from '../../components/Glyph'
import type { ScreenQuery } from '../../components/ScreenState'
import { ScreenState } from '../../components/ScreenState'
import { Spine, StateGlyph } from '../../components/Spine'
import { fmtDur } from '../../pure/formatters'
import type { InboxItemV2, StageV2, TaxonomyResponse, UnitDetailV2, UnitSummaryV2, WorkstreamDetailResponse } from '../../types/api.generated'
import { NavLink } from './NavLink'
import { liveSeconds, stageId, stageLabels, stageOpenRule } from './railData'
import { domId, UnitSpine } from './UnitSpine'
import type { StageDisclosure } from './UnitSpine'

const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>

/** Queued and merged rows are one line: the spine appears only where it carries information. */
const isQuiet = (u: UnitSummaryV2) => u.state === 'queued' || u.state === 'merged'
/** Merged and done rows carry the completed dot the finished Define / Design rows carry. */
const isComplete = (u: UnitSummaryV2) => u.state === 'merged' || u.state === 'done'

const text = (v: unknown): string => (typeof v === 'string' ? v.trim() : '')

/** The served status line; a backend without `status_line` falls back to the served badge word (else nothing). */
const lineOf = (u: UnitSummaryV2): string => text(u.status_line) || text(u.badge)

type TimedUnit = UnitSummaryV2 & { active_seconds: number }

/** A served clock (null `active_seconds`: execution time unavailable; a backend without timers): else no timer. */
const hasTimer = (u: UnitSummaryV2): u is TimedUnit => typeof u.active_seconds === 'number' && Array.isArray(u.live_anchors_ms)

function UnitTime({ unit }: { unit: TimedUnit }) {
  const text = fmtDur(liveSeconds(unit, useCardClock(unit.live_anchors_ms.length > 0)))
  return <span className="fc2-urow-time" title="Active time">{text}</span>
}

/** Running: the spinner and the served live active time; a served need: `Needs you`; merged: the merge icon; else the
 * muted served badge word when the status line does not already say it. */
function RightSlot({ unit }: { unit: UnitSummaryV2 }) {
  if (unit.state === 'running') {
    return <span className="fc2-urow-run">
      <span key="g" className="fc2-tone" data-tone="info"><Glyph kind="spin" label="Running" /></span>
      {hasTimer(unit) ? <UnitTime key="t" unit={unit} /> : null}
    </span>
  }
  if (unit.need) return <Badge tone="warn">{'Needs you'}</Badge>
  if (unit.state === 'merged') return <span className="fc2-urow-muted"><MergeIcon /></span>
  const badge = text(unit.badge)
  return badge !== '' && (isQuiet(unit) || !lineOf(unit).includes(badge)) ? <span className="fc2-urow-muted">{badge}</span> : null
}

/** Line 2: the four-stage spine, the served status line and the change number. */
function Line2({ unit, taxonomy }: { unit: UnitSummaryV2; taxonomy: TaxonomyResponse | null }) {
  const line = lineOf(unit)
  return <span className="fc2-urow-sub">
    <Spine key="s" states={unit.spine} labels={stageLabels(taxonomy)} />
    <span key="p" className="fc2-urow-phase" title={line}>{line}</span>
    {unit.change ? <span key="c" className="fc2-mono fc2-urow-pr">{`#${unit.change.change_id}`}</span> : null}
  </span>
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
  /** The rail's scope (the need pointer reveals its stack item there). */
  scope: RailScope
  taxonomy: TaxonomyResponse | null
  open: boolean
  onOpen: (open: boolean) => void
  /** The rail's open/closed overrides (this unit's stages are keyed under `id`). */
  disclosure: Disclosure
  /** Changed and truthy (a `Show unit`): the row scrolls into view and takes focus. */
  focus: unknown
}

/** The row's `↗`: an open Unit leads to the Unit (its stage details link their stages); a folded one to its served
 * featured stage. */
const unitHref = (p: UnitRowProps) => inspectorHref(p.workstream, p.unit.key, p.open ? null : p.unit.featured_stage)

/** Each stage's detail: open by default while its served spine status is in trouble, else as last toggled at that status. */
const stageDisclosure = (d: Disclosure, id: string, unit: UnitSummaryV2): StageDisclosure => {
  const rule = (s: StageV2) => [stageId(id, s.stage), ...stageOpenRule(unit, s.stage, s.status)] as const
  return {
    isOpen: s => d.isOpen(...rule(s)),
    set: (s, open) => d.set(...rule(s), open),
  }
}

/**
 * A unit disclosure row rendered from the list summary alone: a click opens or closes its Signal Spine in place and
 * never navigates, at any width. Only the `↗` (and "Open in Inspector ↗" inside the spine) changes the main canvas.
 */
export function UnitRow(p: UnitRowProps) {
  const route = useRoute()
  const ref = useFocusWhen<HTMLButtonElement>(p.focus)
  const key = p.unit.key
  const bodyId = domId('ub', p.workstream, key)
  const shown = inInspector(route, p.workstream, key)
  const live = p.open ? servedUnit(p.detail.data, key) : undefined
  return <li className="fc2-u" data-unit={key} data-state={p.unit.state} data-open={p.open ? 'true' : 'false'}>
    <div key="top" className="fc2-u-top">
      <button key="row" ref={ref} type="button" className="fc2-urow" data-action="toggle-unit" data-unit={key} data-state={p.unit.state}
        aria-expanded={p.open ? 'true' : 'false'} aria-controls={p.open ? bodyId : undefined} onClick={() => p.onOpen(!p.open)}>
        {CHEVRON}
        <span key="t" className="fc2-urow-title">{isComplete(p.unit) ? <StateGlyph key="d" state="pass" label="Completed" /> : null}{p.unit.title}</span>
        <RightSlot key="r" unit={p.unit} />
        {isQuiet(p.unit) ? null : <Line2 key="l2" unit={p.unit} taxonomy={p.taxonomy} />}
      </button>
      <NavLink key="open" className="fc2-u-open" href={unitHref(p)}
        label={`Open ${p.unit.title} in the Inspector`} current={shown}>{null}</NavLink>
    </div>
    {p.open ? <ScreenState key="body" query={p.detail} paused={p.paused}>
      {() => (live === undefined ? <p className="fc2-rail-calm">{'That unit is not in this workstream.'}</p>
        : <UnitSpine ctx={p.ctx} workstream={p.workstream} unit={live} item={p.item} scope={p.scope} taxonomy={p.taxonomy} stages={stageDisclosure(p.disclosure, p.id, p.unit)} bodyId={bodyId} />)}
    </ScreenState> : null}
  </li>
}
