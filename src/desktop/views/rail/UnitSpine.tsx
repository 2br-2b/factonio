// The rail's Signal Spine: an open unit's need strip, its four served stage rows (state word, chips, cells, a live
// strip while running, in trouble or holding undecided panel lanes) with one flat stage detail and a footer. Renders
// served fields and served actions only (no client tally). Below 560px the detail opens under its stage row; from
// 560px it moves beside the spine (same state).
import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent, ReactNode } from 'react'
import { actionId } from '../../api/actions'
import { openExternalUrl } from '../../api/host'
import type { RailScope } from '../../api/host'
import { laneOf } from '../../api/lanes'
import { gateHref, inspectorHref } from '../../api/routes'
import { useEffect, useRef, useState } from '../../api/runtime'
import { ActionControl } from '../../components/ActionControl'
import { Cell, ToneGlyph } from '../../components/Cell'
import { CopyCommand } from '../../components/CopyCommand'
import { Glyph, MergeIcon } from '../../components/Glyph'
import { GATE_SETTLED, StateGlyph, gateIdle, stageStateWord } from '../../components/Spine'
import { fmtAgo, fmtDur, plural, shortSha } from '../../pure/formatters'
import type { ActionV2, ChangeV2, CheckV2, InboxItemV2, StageV2, UnitDetailV2 } from '../../types/api.generated'
import { NavLink } from './NavLink'
import { NeedPointer } from './NeedPointer'
import { EarlierRounds, LaneGroups, LaneRow, aiLanes, cardLane, isBuild, laneWord, newestCards, phaseName, verdictLabel, verdictTone } from './SpineLanes'
import type { LaneView, Tax } from './SpineLanes'

export type StageCode = StageV2['stage']

const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>
const LIVE: ReadonlySet<string> = new Set(['running', 'fail', 'warn'])
/** A live strip lists at most this many checks that are not green. */
const LIVE_MAX = 3

const isPass = (c: CheckV2) => c.state === 'pass'
const checksOf = (u: UnitDetailV2, group: string) => u.checks.filter(c => c.group === group)
/** Mechanical Verification's rows: harness commands, then the Formal outcome (a failed checkout records only that). */
const mechChecks = (u: UnitDetailV2) => [...checksOf(u, 'harness'), ...checksOf(u, 'formal')]
const notGreen = (rows: readonly CheckV2[]) => rows.filter(c => c.state !== 'pass' && c.state !== 'skipped')
/** Served unit actions that render inside a stage detail rather than in the need strip. */
const STAGE_ACTIONS: Readonly<Record<string, StageCode>> = { recheck_panel: 'ai_verification', revoke_countersign: 'ai_verification', refresh_gate: 'merge_gate' }
const idPart = (part: string) => part.replace(/[^A-Za-z0-9]/gu, ch => `_${(ch.codePointAt(0) ?? 0).toString(16)}_`)
/** A collision-free DOM id from served parts: each part escapes anything outside `[A-Za-z0-9]` as `_<hex>_`. */
export const domId = (...parts: string[]) => ['fc2', ...parts.map(idPart)].join('-')

/** One served card as a lane row (Define / Design cards): glyph, model, its served word and its served timer. */
export const Lane = ({ card, taxonomy }: { card: Parameters<typeof cardLane>[0]; taxonomy: Tax }) =>
  <LaneRow lane={cardLane(card)} taxonomy={taxonomy} check={false} />

/** Undecided lanes (no verdict yet): what a waiting or running panel still holds. */
const undecided = (lanes: readonly LaneView[]) => lanes.filter(l => l.verdict === null)

function CheckList({ ctx, checks }: { ctx: PluginContext; checks: readonly CheckV2[] }) {
  if (checks.length === 0) return null
  return <ul className="fc2-ck-list">
    {checks.map(c => <li key={`${c.group}/${c.name}`} className="fc2-ck" data-state={c.state} data-name={c.name}>
      <StateGlyph key="g" state={c.state} label={`${c.name} ${stageStateWord(c.state)}`} />
      <code key="n" className="fc2-mono">{c.name}</code>
      <span key="x" className="fc2-ck-x">
        {c.duration_seconds == null ? null : <span key="d">{fmtDur(c.duration_seconds)}</span>}
        {c.url ? <button key="u" type="button" className="fc2-link" data-action="open-run" onClick={() => openExternalUrl(ctx, c.url ?? '')}>{'Open the run'}</button> : null}
      </span>
    </li>)}
  </ul>
}

/** The not-green checks an open detail lists: all of them, or while the live strip shows the first three, the rest. */
const detailChecks = (open: readonly CheckV2[], live: boolean) => (live ? open.slice(LIVE_MAX) : open)

/** Up to three checks that are not green, then "and N more in the Inspector"; nothing when all are green. */
function OpenChecks({ ctx, checks }: { ctx: PluginContext; checks: readonly CheckV2[] }) {
  const open = notGreen(checks)
  if (open.length === 0) return null
  return [
    <CheckList key="l" ctx={ctx} checks={open.slice(0, LIVE_MAX)} />,
    open.length > LIVE_MAX ? <p key="m" className="fc2-sp-more">{`and ${open.length - LIVE_MAX} more in the Inspector`}</p> : null,
  ]
}

interface StageProps { ctx: PluginContext; unit: UnitDetailV2; stage: StageV2; taxonomy: Tax }

function buildChips(unit: UnitDetailV2, stage: StageV2): string[] {
  const r = unit.retry
  if (r) return [r.max_rounds === null ? `Retry ${r.round}` : `Retry ${r.round} of ${r.max_rounds}`]
  const n = unit.rounds.length
  if (n < 2) return []
  return [stage.status === 'running' || stage.status === 'pending' ? `Round ${n}` : plural(n, 'round', 'rounds')]
}

function aiChips(unit: UnitDetailV2): string[] {
  const out = unit.panel === null ? [] : ['Panel']
  return unit.countersign === null ? out : [...out, 'Countersigned']
}

/** The served-flag chips of one stage row. */
function chips(unit: UnitDetailV2, stage: StageV2): string[] {
  if (stage.stage === 'build') return buildChips(unit, stage)
  if (stage.stage === 'mechanical_verification') return unit.fast_path ? ['Fast path'] : []
  if (stage.stage === 'ai_verification') return aiChips(unit)
  return unit.merge_gate?.stale === true ? ['Stale'] : []
}

/** Served evidence for a stage (newest Build card, newest check cards or a panel, harness / formal rows, a Merge Gate
 * snapshot): a pending stage with any reads `waiting`, without any `not started`. */
function hasEvidence(unit: UnitDetailV2, code: StageCode): boolean {
  if (code === 'build') return newestCards(unit).some(isBuild)
  if (code === 'mechanical_verification') return mechChecks(unit).length > 0
  if (code === 'ai_verification') return unit.panel !== null || newestCards(unit).some(c => !isBuild(c))
  return unit.merge_gate !== null
}

/** A served `pass` Merge Gate whose served readiness says the unit may not land yet. */
const holdsLanding = (unit: UnitDetailV2, s: StageV2) => s.stage === 'merge_gate' && s.status === 'pass' && unit.merge_gate?.ready_to_land === false

interface StateView { glyph: ReactNode; word: string; tone: string | undefined }

const WORDS: Readonly<Record<string, string>> = { running: 'Running', pass: 'Passed', fail: 'Failed', warn: 'Needs attention', skipped: 'Skipped' }

/** The stage's glyph and visible word from its served status (and, for `pending`, whether anything is served). */
function stateView(unit: UnitDetailV2, s: StageV2): StateView {
  const name = (word: string) => `${s.label} ${word.toLowerCase()}`
  if (holdsLanding(unit, s)) return { glyph: <span className="fc2-spine-step" data-tone="muted" data-state="hold"><Glyph kind="half" label={name('Not ready to land')} /></span>, word: 'Not ready to land', tone: 'hold' }
  if (s.status === 'pending') {
    const waiting = hasEvidence(unit, s.stage)
    const word = waiting ? 'Waiting' : 'Not started'
    return { glyph: <span className="fc2-spine-step" data-tone="muted" data-state="pending"><Glyph kind={waiting ? 'half' : 'ring'} label={name(word)} /></span>, word, tone: waiting ? 'hold' : 'idle' }
  }
  const word = WORDS[s.status] ?? stageStateWord(s.status)
  return { glyph: <StateGlyph state={s.status} label={name(word)} />, word, tone: s.status }
}

/** Harness: one summary cell (glyph, `<passed>/<total>`); then each Formal outcome. */
const HARNESS_ORDER: readonly CheckV2['state'][] = ['fail', 'running', 'warn', 'pending']
const harnessState = (checks: readonly CheckV2[]): CheckV2['state'] => HARNESS_ORDER.find(s => checks.some(c => c.state === s)) ?? 'pass'

function MechCells({ unit }: { unit: UnitDetailV2 }) {
  const harness = checksOf(unit, 'harness')
  const state = harnessState(harness)
  return [
    harness.length > 0 ? <Cell key="h" glyph={<StateGlyph state={state} label={`Harness ${stageStateWord(state)}`} />} label="Harness" value={`${harness.filter(isPass).length}/${harness.length}`} /> : null,
    ...checksOf(unit, 'formal').map(c => <Cell key={`f/${c.name}`} glyph={<StateGlyph state={c.state} />} label={c.name} value={stageStateWord(c.state)} />),
  ]
}

/** Without a panel: Code Check / Behavior Check, the newest round's served verdict per phase, else the newest check
 * card's served status in words. */
function CheckCells({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) {
  const verdicts = unit.rounds.at(-1)?.verdicts ?? {}
  const lanes = aiLanes(unit)
  return [...new Set(lanes.map(l => l.phase ?? ''))].map(phase => {
    const v = verdicts[phase]
    const last = lanes.filter(l => l.phase === phase).at(-1)
    const word = v !== undefined ? verdictLabel(taxonomy, v) : last ? laneWord(last, taxonomy, true) : null
    return <Cell key={phase} glyph={<ToneGlyph tone={v === undefined ? 'muted' : verdictTone(taxonomy, v)} />} label={phaseName(taxonomy, phase)} value={word} />
  })
}

/** With a panel: `Consensus <served word>`, `<decided> of <expected> lanes decided` (when served), then the served
 * shortfall (`N lanes missing`) and the served dissent once. */
function PanelSummary({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) {
  const p = unit.panel
  if (p === null) return null
  const counted = typeof p.expected_lanes === 'number' && typeof p.decided_lanes === 'number'
  const missing = counted ? (p.expected_lanes ?? 0) - p.lanes.length : 0
  return [
    <span key="c" className="fc2-sp-cons">{'Consensus '}<b>{verdictLabel(taxonomy, p.consensus)}</b></span>,
    counted ? <span key="n" className="fc2-sp-count">{`${p.decided_lanes} of ${p.expected_lanes} lanes decided`}</span> : null,
    missing > 0 ? <span key="m" className="fc2-sp-note">{`${plural(missing, 'lane', 'lanes')} missing`}</span> : null,
    p.has_disagreement ? <span key="d" className="fc2-sp-note">{p.dissent_lead ?? 'A lane disagrees.'}</span> : null,
  ]
}

/** CI, Reviews, Branch: the served Merge Gate cells and their served words. */
function GateCells({ unit }: { unit: UnitDetailV2 }) {
  return (unit.merge_gate?.cells ?? []).map(c => <Cell key={c.key} glyph={<ToneGlyph tone={c.state} />} label={c.label} value={c.value} tone={c.state} />)
}

/** The one-line cells under a stage row: model / Harness, Formal / consensus or per-check words / CI, Reviews, Branch. */
function StageCells({ unit, stage, taxonomy }: Omit<StageProps, 'ctx'>) {
  if (stage.stage === 'mechanical_verification') return <MechCells unit={unit} />
  if (stage.stage === 'merge_gate') return <GateCells unit={unit} />
  if (stage.stage === 'ai_verification') return unit.panel === null ? <CheckCells unit={unit} taxonomy={taxonomy} /> : <PanelSummary unit={unit} taxonomy={taxonomy} />
  return newestCards(unit).filter(isBuild).map(c => <span key={c.id} className="fc2-cell"><code className="fc2-mono">{c.model_short ?? c.vendor ?? ''}</code></span>)
}

/** What a stage shows without a click while it runs or is in trouble (and, for a panel, while lanes are undecided):
 * its lanes (a panel: only the undecided ones), or the checks that are not green. */
function StageLive({ ctx, unit, stage, taxonomy }: StageProps) {
  if (stage.stage === 'build') return <LaneGroups lanes={newestCards(unit).filter(isBuild).map(cardLane)} taxonomy={taxonomy} headings={false} check={false} />
  if (stage.stage === 'ai_verification') return <LaneGroups lanes={unit.panel === null ? aiLanes(unit) : undecided(aiLanes(unit))} taxonomy={taxonomy} headings check />
  return <OpenChecks ctx={ctx} checks={stage.stage === 'merge_gate' ? checksOf(unit, 'ci') : mechChecks(unit)} />
}

/** A strip shows without a click: a running / failing / attention stage, or a panel still holding undecided lanes. */
const showsLive = (unit: UnitDetailV2, s: StageV2) =>
  LIVE.has(s.status) || (s.stage === 'ai_verification' && unit.panel !== null && undecided(aiLanes(unit)).length > 0)

/** A settled stage's served duration (never ticking, never on a running stage); nothing when either end is missing. */
const stageTime = (s: StageV2) =>
  s.status !== 'running' && s.started_ms !== null && s.ended_ms !== null ? fmtDur((s.ended_ms - s.started_ms) / 1000) : ''

const More = ({ children }: { children: string }) => <p className="fc2-sp-more">{children}</p>

interface DetailHist { earlier: boolean; onEarlier: () => void; histId: string }
type BodyProps = StageProps & DetailHist & { live: boolean }

function BuildDetail({ unit, live, taxonomy, earlier, onEarlier, histId }: Omit<BodyProps, 'ctx' | 'stage'>) {
  const cards = newestCards(unit).filter(isBuild)
  return [
    cards.length > 0 && !live ? <LaneGroups key="l" lanes={cards.map(cardLane)} taxonomy={taxonomy} headings={false} check={false} /> : null,
    cards.length === 0 ? <More key="n">{'Not started. Build begins when the unit is planned.'}</More> : null,
    <EarlierRounds key="e" unit={unit} taxonomy={taxonomy} id={histId} open={earlier} onToggle={onEarlier} />,
  ]
}

function MechDetail({ ctx, unit, live }: { ctx: PluginContext; unit: UnitDetailV2; live: boolean }) {
  const rows = mechChecks(unit)
  if (rows.length === 0) return <More>{'Not started. It runs the approved harness commands and the Formal Check when Build finishes.'}</More>
  const harness = checksOf(unit, 'harness')
  const open = notGreen(rows)
  const fast = unit.fast_path ? '. Fast path earned: Code Check runs in fast-path mode' : ''
  return [
    <CheckList key="l" ctx={ctx} checks={detailChecks(open, live)} />,
    ...open.filter(c => c.repro_command).map(c => <CopyCommand key={`r/${c.name}`} ctx={ctx} command={c.repro_command ?? ''} what="repro command" />),
    harness.length > 0 ? <More key="n">{`${harness.filter(isPass).length} of ${plural(harness.length, 'harness command', 'harness commands')} passed${fast}.`}</More> : null,
  ]
}

/** The served unit actions placed in `stage`'s detail (`Re-evaluate panel`, `Revoke countersign`, `Refresh gate`). */
function StageActions({ ctx, unit, stage }: { ctx: PluginContext; unit: UnitDetailV2; stage: StageCode }) {
  const mine = (unit.actions ?? []).filter(a => STAGE_ACTIONS[a.kind] === stage)
  if (mine.length === 0) return null
  return <div className="fc2-item-act">{mine.map(a => <ActionControl key={actionId(a)} ctx={ctx} action={a} density="compact" target={unit.title} help={a.kind === 'recheck_panel'} />)}</div>
}

function AiDetail({ ctx, unit, taxonomy, earlier, onEarlier, histId }: Omit<BodyProps, 'stage' | 'live'>) {
  const lanes = aiLanes(unit)
  const idle = unit.rounds.length > 1 ? 'Not started in this round yet.' : 'Not started. Code Check and Behavior Check run after Mechanical Verification.'
  return [
    lanes.length > 0 ? <LaneGroups key="l" lanes={lanes} taxonomy={taxonomy} headings check /> : <More key="n">{idle}</More>,
    <StageActions key="a" ctx={ctx} unit={unit} stage="ai_verification" />,
    <EarlierRounds key="e" unit={unit} taxonomy={taxonomy} id={histId} open={earlier} onToggle={onEarlier} />,
  ]
}

const msAgo = (ms: number | null) => (ms === null ? '—' : fmtAgo(new Date(ms).toISOString()))

function GateDetail({ ctx, unit, live }: { ctx: PluginContext; unit: UnitDetailV2; live: boolean }) {
  const g = unit.merge_gate
  if (g === null) return [<More key="n">{gateIdle(unit)}</More>, <StageActions key="a" ctx={ctx} unit={unit} stage="merge_gate" />]
  const ci = checksOf(unit, 'ci')
  const open = notGreen(ci)
  return [
    g.stale ? <p key="s" className="fc2-note" data-tone="warn" role="status">{'This Merge Gate snapshot is stale; a refresh is under way.'}</p> : null,
    <CheckList key="l" ctx={ctx} checks={detailChecks(open, live)} />,
    ci.length > 0 ? <More key="n">{`${ci.filter(isPass).length} of ${plural(ci.length, 'CI check', 'CI checks')} passed.`}</More> : null,
    unit.state === 'merged' && g.cells.length === 0 ? <More key="m">{GATE_SETTLED}</More> : null,
    <p key="f" className="fc2-facts">
      <span key="m">{g.method ?? 'No method'}</span>
      {g.head_sha ? <span key="h">{'Head '}<code className="fc2-mono">{shortSha(g.head_sha)}</code></span> : null}
      {g.snapshot_ms === null ? null : <span key="c">{`Checked ${msAgo(g.snapshot_ms)}`}</span>}
    </p>,
    <StageActions key="a" ctx={ctx} unit={unit} stage="merge_gate" />,
  ]
}

function DetailBody(p: StageProps & DetailHist) {
  const live = LIVE.has(p.stage.status)
  if (p.stage.stage === 'build') return <BuildDetail {...p} live={live} />
  if (p.stage.stage === 'mechanical_verification') return <MechDetail ctx={p.ctx} unit={p.unit} live={live} />
  if (p.stage.stage === 'ai_verification') return <AiDetail {...p} />
  return <GateDetail ctx={p.ctx} unit={p.unit} live={live} />
}

interface DetailProps extends StageProps, DetailHist { id: string; workstream: string; heading: boolean; onClose: () => void }

/** The one flat stage detail (its rows never expand); Escape closes it and returns focus to its stage row. */
function StageDetail({ id, workstream, heading, onClose, ...p }: DetailProps) {
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key !== 'Escape') return
    e.preventDefault()
    e.stopPropagation()
    onClose()
  }
  return <div className="fc2-sp-peek" id={id} role="group" aria-label={`${p.stage.label} detail`} data-stage={p.stage.stage} onKeyDown={onKeyDown}>
    {heading ? <h4 key="h" className="fc2-sp-peek-h">{p.stage.label}</h4> : null}
    <DetailBody key="b" {...p} />
    <NavLink key="i" href={inspectorHref(workstream, p.unit.key, p.stage.stage)}>{`Open ${p.stage.label} in Inspector`}</NavLink>
  </div>
}

interface RowProps extends StageProps { open: boolean; controls: string; detail: ReactNode; rowRef: (el: HTMLButtonElement | null) => void; onToggle: () => void }

/** The Merge Gate's served cells describe its row (never part of its name). */
const describedBy = (s: StageV2, controls: string, unit: UnitDetailV2) => (s.stage === 'merge_gate' && (unit.merge_gate?.cells.length ?? 0) > 0 ? `${controls}-cells` : undefined)

/** One stage: a disclosure row (glyph, served label, chips, state word, duration, cells), its live strip and detail. */
function StageRow({ open, controls, detail, rowRef, onToggle, ...p }: RowProps) {
  const s = p.stage
  const view = stateView(p.unit, s)
  return <li className="fc2-sp-stage" data-stage={s.stage} data-status={s.status} data-tone={view.tone}>
    <button key="r" ref={rowRef} type="button" className="fc2-sp-row" data-action="stage" data-stage={s.stage}
      aria-label={`${s.label} ${view.word}`} aria-describedby={describedBy(s, controls, p.unit)}
      aria-expanded={open ? 'true' : 'false'} aria-controls={open ? controls : undefined} onClick={onToggle}>
      {view.glyph}
      <span key="n" className="fc2-sp-name">
        <span key="l">{s.label}</span>
        {chips(p.unit, s).map(c => <span key={c} className="fc2-chip">{c}</span>)}
        <span key="w" className="fc2-sp-state">{view.word}</span>
      </span>
      {CHEVRON}
      <span key="c" className="fc2-sp-cells" id={`${controls}-cells`} data-stage={s.stage}>
        <StageCells unit={p.unit} stage={s} taxonomy={p.taxonomy} />
        {stageTime(s) ? <span key="t" className="fc2-sp-time">{stageTime(s)}</span> : null}
      </span>
    </button>
    {showsLive(p.unit, s) && !(open && s.stage === 'ai_verification') ? <div key="live" className="fc2-sp-live"><StageLive {...p} /></div> : null}
    {detail}
  </li>
}

/** Enabled served unit actions that neither the need item nor a stage detail already renders. */
const strayActions = (unit: UnitDetailV2, item: InboxItemV2 | undefined): ActionV2[] => {
  const shown = new Set((item?.actions ?? []).map(a => a.kind))
  return (unit.actions ?? []).filter(a => a.enabled && STAGE_ACTIONS[a.kind] === undefined && !shown.has(a.kind))
}

interface NeedProps { ctx: PluginContext; unit: UnitDetailV2; item: InboxItemV2 | undefined; scope: RailScope }

/** The unit's need item when the scope's inbox holds it as needing you (its actions live in the pinned stack). */
const stackItem = (item: InboxItemV2 | undefined) => (item !== undefined && laneOf(item) === 'needs_you' ? item : undefined)

/**
 * The unit's served need, one line: a pointer to its item in the pinned `Needs you` stack (one action control per
 * screen), or `Open in Work ↗` to its gate when the scope's inbox does not hold it; nothing without a need.
 */
function NeedLine({ ctx, unit, item, scope }: NeedProps) {
  const need = stackItem(item)
  if (need !== undefined) return <NeedPointer ctx={ctx} item={need} scope={scope} />
  return unit.need ? <p className="fc2-u-pointer" data-id={unit.need.item_id}><NavLink href={gateHref(unit.need.item_id)}>{'Open in Work'}</NavLink></p> : null
}

/** Enabled served unit actions that neither the need item nor a stage detail renders, inline. */
export function NeedStrip({ ctx, unit, item }: Omit<NeedProps, 'scope'>) {
  const stray = strayActions(unit, stackItem(item))
  if (stray.length === 0) return null
  return <div className="fc2-u-need" data-needs="true">
    <div className="fc2-item-act">{stray.map(a => <ActionControl key={actionId(a)} ctx={ctx} action={a} density="compact" target={unit.title} />)}</div>
  </div>
}

function ChangeLink({ ctx, change }: { ctx: PluginContext; change: ChangeV2 }) {
  const text = `#${change.change_id}`
  if (!change.url) return <code className="fc2-mono">{text}</code>
  return <button type="button" className="fc2-link fc2-mono" data-action="open-change" onClick={() => openExternalUrl(ctx, change.url ?? '')}>{text}</button>
}

/** The change, head and method; the way into the Inspector is the stage detail's link and the unit row's `↗`. */
function Foot({ ctx, unit }: { ctx: PluginContext; unit: UnitDetailV2 }) {
  const head = unit.merge_gate?.head_sha ?? unit.change?.head_sha ?? null
  return <div className="fc2-u-foot">
    <p key="f" className="fc2-facts">
      {unit.state === 'merged' ? <span key="m"><MergeIcon /></span> : null}
      {unit.change ? <span key="c"><ChangeLink ctx={ctx} change={unit.change} /></span> : null}
      {head ? <span key="h"><code className="fc2-mono">{shortSha(head)}</code></span> : null}
      {unit.merge_gate?.method ? <span key="me">{unit.merge_gate.method}</span> : null}
    </p>
  </div>
}

export interface SpineProps {
  ctx: PluginContext
  workstream: string
  unit: UnitDetailV2
  item: InboxItemV2 | undefined
  /** The rail's scope (the need pointer reveals its stack item there). */
  scope: RailScope
  taxonomy: Tax
  /** Pane >= 560px: two columns (spine left; need strip, open stage detail and footer right). */
  wide: boolean
  /** The open stage detail (one per unit), owned by the row so it survives a layout switch. */
  stage: StageCode | null
  onStage: (stage: StageCode | null) => void
  bodyId: string
}

/** Each stage's `Earlier rounds` disclosure, open or not; kept across data refreshes and layout moves of this unit. */
function useEarlier() {
  const [open, setOpen] = useState<Readonly<Partial<Record<StageCode, boolean>>>>({})
  return (s: StageCode) => ({ earlier: open[s] === true, onEarlier: () => setOpen(o => ({ ...o, [s]: o[s] !== true })) })
}

/** An open unit: its need line (first, across both columns), stray unit actions, the four served stage rows on a
 * hairline, the open stage's detail and the footer. */
export function UnitSpine(p: SpineProps) {
  const rows = useRef<Partial<Record<string, HTMLButtonElement | null>>>({})
  const earlier = useEarlier()
  const open = p.unit.stage_flow.find(s => s.stage === p.stage) ?? null
  const peekId = (s: StageV2) => `${p.bodyId}-${s.stage}`
  // Escape hands focus back to the closed stage's row after the commit, so a host that rebuilds the row still focuses it.
  const [refocus, setRefocus] = useState<{ stage: StageCode } | null>(null)
  useEffect(() => { if (refocus !== null) rows.current[refocus.stage]?.focus() }, [refocus])
  const close = () => {
    if (p.stage !== null) setRefocus({ stage: p.stage })
    p.onStage(null)
  }
  const common = { ctx: p.ctx, unit: p.unit, taxonomy: p.taxonomy }
  const detail = open === null ? null : <StageDetail key="d" {...common} {...earlier(open.stage)} histId={`${peekId(open)}-h`} stage={open} id={peekId(open)} workstream={p.workstream} heading={p.wide} onClose={close} />
  const stages = <ol key="sp" className="fc2-sp" aria-label="Stages, oldest to newest">
    {p.unit.stage_flow.map(s => <StageRow key={s.stage} {...common} stage={s} open={s === open} controls={peekId(s)} detail={!p.wide && s === open ? detail : null}
      rowRef={el => { rows.current[s.stage] = el }} onToggle={() => p.onStage(s === open ? null : s.stage)} />)}
  </ol>
  const line = <NeedLine key="p" ctx={p.ctx} unit={p.unit} item={p.item} scope={p.scope} />
  const need = <NeedStrip key="n" ctx={p.ctx} unit={p.unit} item={p.item} />
  const foot = <Foot key="f" ctx={p.ctx} unit={p.unit} />
  if (!p.wide) return <div className="fc2-u-body" id={p.bodyId}>{line}{need}{stages}{foot}</div>
  return <div className="fc2-u-body" id={p.bodyId} data-layout="side">
    {line}
    <div key="m" className="fc2-u-main">{stages}</div>
    <div key="s" className="fc2-u-side">{need}{detail}{foot}</div>
  </div>
}
