// The rail's Signal Spine: an open unit's need line, its four served stage rows (state word, chips, cells, a live
// strip while running, in trouble or holding undecided panel lanes) with flat stage details under their rows and the
// `Unit in dashboard ↗` link, in one column at every width. Running stages, checks and lanes carry the spinner.
// Renders served fields and served actions only (no client tally); round history, models and the panel re-check stay
// in the Inspector.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent, ReactNode } from 'react'
import { actionId } from '../../api/actions'
import { openExternalUrl } from '../../api/host'
import { laneOf } from '../../api/lanes'
import { gateHref, inspectorHref } from '../../api/routes'
import { useEffect, useRef, useState } from '../../api/runtime'
import { taxonomyLabel } from '../../api/v2'
import { ActionControl } from '../../components/ActionControl'
import { Cell, RunningGlyph, ToneGlyph } from '../../components/Cell'
import { CopyCommand } from '../../components/CopyCommand'
import { Glyph } from '../../components/Glyph'
import { GATE_SETTLED, StateGlyph, gateIdle, stageStateWord } from '../../components/Spine'
import { fmtAgo, fmtDur, plural, shortSha } from '../../pure/formatters'
import type { ActionV2, CheckV2, InboxItemV2, StageV2, UnitDetailV2 } from '../../types/api.generated'
import { NavLink } from './NavLink'
import { LaneGlyph, LaneGroups, LaneRow, aiLanes, cardLane, isBuild, laneWord, newestCards, phaseName, verdictLabel, verdictTone } from './SpineLanes'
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
/** Served unit actions that render inside a stage detail rather than in the need strip; `null`: Inspector only. */
const STAGE_ACTIONS: Readonly<Record<string, StageCode | null>> = { recheck_panel: null, revoke_countersign: 'ai_verification', refresh_gate: 'merge_gate' }
const idPart = (part: string) => part.replace(/[^A-Za-z0-9]/gu, ch => `_${(ch.codePointAt(0) ?? 0).toString(16)}_`)
/** A collision-free DOM id from served parts: each part escapes anything outside `[A-Za-z0-9]` as `_<hex>_`. */
export const domId = (...parts: string[]) => ['fc2', ...parts.map(idPart)].join('-')

/** One served card as a lane row (Define / Design cards): glyph, model, its served word and its served timer. */
export const Lane = ({ card, taxonomy }: { card: Parameters<typeof cardLane>[0]; taxonomy: Tax }) =>
  <LaneRow lane={cardLane(card)} taxonomy={taxonomy} check={false} model />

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

interface StateView { glyph: ReactNode; word: string; tone: string | undefined }

const WORDS: Readonly<Record<string, string>> = { running: 'Running', pass: 'Passed', fail: 'Rejected', warn: 'Needs attention', skipped: 'Skipped' }

/** The Merge Gate's word: the served `merge_state` label (`Held`, `Ready to merge`, …). A backend without it: none for
 * a `pass` gate (it may be green yet unmerged), else `fallback`, the stage's own word. */
function gateWord(unit: UnitDetailV2, s: StageV2, taxonomy: Tax, fallback: string): string {
  if (typeof unit.merge_state === 'string') return taxonomyLabel(taxonomy, 'merge_states', unit.merge_state)
  return s.status === 'pass' ? '' : fallback
}

/** The stage's glyph and visible word from its served status (and, for `pending`, whether anything is served); the
 * Merge Gate's word is its served `merge_state` label. */
function stateView(unit: UnitDetailV2, s: StageV2, taxonomy: Tax): StateView {
  const name = (word: string) => [s.label, word.toLowerCase()].filter(Boolean).join(' ')
  const say = (fallback: string) => (s.stage === 'merge_gate' ? gateWord(unit, s, taxonomy, fallback) : fallback)
  if (s.status === 'pending') {
    const waiting = hasEvidence(unit, s.stage)
    const word = say(waiting ? 'Waiting' : 'Not started')
    return { glyph: <span className="fc2-spine-step" data-tone="muted" data-state="pending"><Glyph kind={waiting ? 'half' : 'ring'} label={name(word)} /></span>, word, tone: waiting ? 'hold' : 'idle' }
  }
  const word = say(WORDS[s.status] ?? stageStateWord(s.status))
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
 * card's served status in words and glyph (a running card spins). */
function CheckCells({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) {
  const verdicts = unit.rounds.at(-1)?.verdicts ?? {}
  const lanes = aiLanes(unit)
  return [...new Set(lanes.map(l => l.phase ?? ''))].map(phase => {
    const v = verdicts[phase]
    const last = lanes.filter(l => l.phase === phase).at(-1)
    const word = v !== undefined ? verdictLabel(taxonomy, v) : last ? laneWord(last, taxonomy, true) : null
    const glyph = v === undefined && last ? <LaneGlyph lane={last} taxonomy={taxonomy} check /> : <ToneGlyph tone={v === undefined ? 'muted' : verdictTone(taxonomy, v)} />
    return <Cell key={phase} glyph={glyph} label={phaseName(taxonomy, phase)} value={word} />
  })
}

/** With a panel: its served consensus word (a rejection reads `Rejected`), `<decided> of <expected> lanes decided`
 * (when served), then the served shortfall (`N lanes missing`) and the served dissent once. */
function PanelSummary({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) {
  const p = unit.panel
  if (p === null) return null
  const counted = typeof p.expected_lanes === 'number' && typeof p.decided_lanes === 'number'
  const missing = counted ? (p.expected_lanes ?? 0) - p.lanes.length : 0
  return [
    <span key="c" className="fc2-sp-cons"><b>{verdictLabel(taxonomy, p.consensus)}</b></span>,
    counted ? <span key="n" className="fc2-sp-count">{`${p.decided_lanes} of ${p.expected_lanes} lanes decided`}</span> : null,
    missing > 0 ? <span key="m" className="fc2-sp-note">{`${plural(missing, 'lane', 'lanes')} missing`}</span> : null,
    p.has_disagreement ? <span key="d" className="fc2-sp-note">{p.dissent_lead ?? 'A lane disagrees.'}</span> : null,
  ]
}

/** CI, Reviews, Branch: the served Merge Gate cells and their served words; an `info` cell (CI `Running`) spins. */
function GateCells({ unit }: { unit: UnitDetailV2 }) {
  return (unit.merge_gate?.cells ?? []).map(c => <Cell key={c.key} glyph={c.state === 'info' ? <RunningGlyph /> : <ToneGlyph tone={c.state} />} label={c.label} value={c.value} tone={c.state} />)
}

/** The one-line cells under a stage row: Harness, Formal / consensus or per-check words / CI, Reviews, Branch. */
function StageCells({ unit, stage, taxonomy }: Omit<StageProps, 'ctx'>) {
  if (stage.stage === 'mechanical_verification') return <MechCells unit={unit} />
  if (stage.stage === 'merge_gate') return <GateCells unit={unit} />
  if (stage.stage === 'ai_verification') return unit.panel === null ? <CheckCells unit={unit} taxonomy={taxonomy} /> : <PanelSummary unit={unit} taxonomy={taxonomy} />
  return null
}

/** What a stage shows without a click while it runs or is in trouble (and, for a panel, while lanes are undecided):
 * its lanes (a panel: only the undecided ones), or the checks that are not green. */
function StageLive({ ctx, unit, stage, taxonomy }: StageProps) {
  if (stage.stage === 'build') return <LaneGroups lanes={newestCards(unit).filter(isBuild).map(cardLane)} taxonomy={taxonomy} check={false} />
  if (stage.stage === 'ai_verification') return <LaneGroups lanes={unit.panel === null ? aiLanes(unit) : undecided(aiLanes(unit))} taxonomy={taxonomy} check />
  return <OpenChecks ctx={ctx} checks={stage.stage === 'merge_gate' ? checksOf(unit, 'ci') : mechChecks(unit)} />
}

/** A strip shows without a click: a running / failing / attention stage, or a panel still holding undecided lanes. */
const showsLive = (unit: UnitDetailV2, s: StageV2) =>
  LIVE.has(s.status) || (s.stage === 'ai_verification' && unit.panel !== null && undecided(aiLanes(unit)).length > 0)

/** A settled stage's served duration (never ticking, never on a running stage); nothing when either end is missing. */
const stageTime = (s: StageV2) =>
  s.status !== 'running' && s.started_ms !== null && s.ended_ms !== null ? fmtDur((s.ended_ms - s.started_ms) / 1000) : ''

const More = ({ children }: { children: string }) => <p className="fc2-sp-more">{children}</p>

function BuildDetail({ unit, live, taxonomy }: { unit: UnitDetailV2; live: boolean; taxonomy: Tax }) {
  const cards = newestCards(unit).filter(isBuild)
  if (cards.length === 0) return <More>{'Not started. Build begins when the unit is planned.'}</More>
  return live ? null : <LaneGroups lanes={cards.map(cardLane)} taxonomy={taxonomy} check={false} />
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

/** The served unit actions placed in `stage`'s detail (`Revoke countersign`, `Refresh gate`). */
function StageActions({ ctx, unit, stage }: { ctx: PluginContext; unit: UnitDetailV2; stage: StageCode }) {
  const mine = (unit.actions ?? []).filter(a => STAGE_ACTIONS[a.kind] === stage)
  if (mine.length === 0) return null
  return <div className="fc2-item-act">{mine.map(a => <ActionControl key={actionId(a)} ctx={ctx} action={a} density="compact" target={unit.title} />)}</div>
}

function AiDetail({ ctx, unit, taxonomy }: Omit<StageProps, 'stage'>) {
  const lanes = aiLanes(unit)
  const idle = unit.rounds.length > 1 ? 'Not started in this round yet.' : 'Not started. Code Check and Behavior Check run after Mechanical Verification.'
  return [
    lanes.length > 0 ? <LaneGroups key="l" lanes={lanes} taxonomy={taxonomy} check /> : <More key="n">{idle}</More>,
    <StageActions key="a" ctx={ctx} unit={unit} stage="ai_verification" />,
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

function DetailBody(p: StageProps) {
  const live = LIVE.has(p.stage.status)
  if (p.stage.stage === 'build') return <BuildDetail unit={p.unit} taxonomy={p.taxonomy} live={live} />
  if (p.stage.stage === 'mechanical_verification') return <MechDetail ctx={p.ctx} unit={p.unit} live={live} />
  if (p.stage.stage === 'ai_verification') return <AiDetail {...p} />
  return <GateDetail ctx={p.ctx} unit={p.unit} live={live} />
}

interface DetailProps extends StageProps { id: string; workstream: string; onClose: () => void }

/** Escape closes an open stage's detail (and stops there); other keys pass through to the host. */
const closeOnEscape = (onClose: () => void) => (e: KeyboardEvent) => {
  if (e.key !== 'Escape') return
  e.preventDefault()
  e.stopPropagation()
  onClose()
}

/** A flat stage detail (its rows never expand); Escape closes it and returns focus to its stage row. */
function StageDetail({ id, workstream, onClose, ...p }: DetailProps) {
  return <div className="fc2-sp-peek" id={id} role="group" aria-label={`${p.stage.label} detail`} data-stage={p.stage.stage} onKeyDown={closeOnEscape(onClose)}>
    <DetailBody key="b" {...p} />
    <NavLink key="i" href={inspectorHref(workstream, p.unit.key, p.stage.stage)}>{`${p.stage.label} in dashboard`}</NavLink>
  </div>
}

interface RowProps extends StageProps {
  open: boolean
  controls: string
  detail: ReactNode
  rowRef: (el: HTMLButtonElement | null) => void
  onToggle: () => void
  onClose: () => void
}

/** The Merge Gate's served cells describe its row (never part of its name). */
const describedBy = (s: StageV2, controls: string, unit: UnitDetailV2) => (s.stage === 'merge_gate' && (unit.merge_gate?.cells.length ?? 0) > 0 ? `${controls}-cells` : undefined)

/** One stage: a disclosure row (glyph, served label, chips, state word, duration, cells), its live strip and detail.
 * Escape on an open stage's row closes its detail; on a closed row it is left to the host. */
function StageRow({ open, controls, detail, rowRef, onToggle, onClose, ...p }: RowProps) {
  const s = p.stage
  const view = stateView(p.unit, s, p.taxonomy)
  return <li className="fc2-sp-stage" data-stage={s.stage} data-status={s.status} data-tone={view.tone}>
    <button key="r" ref={rowRef} type="button" className="fc2-sp-row" data-action="stage" data-stage={s.stage}
      aria-label={[s.label, view.word].filter(Boolean).join(' ')} aria-describedby={describedBy(s, controls, p.unit)}
      aria-expanded={open ? 'true' : 'false'} aria-controls={open ? controls : undefined} onClick={onToggle}
      onKeyDown={open ? closeOnEscape(onClose) : undefined}>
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

interface NeedProps { ctx: PluginContext; unit: UnitDetailV2; item: InboxItemV2 | undefined }

/** The unit's need item when the scope's inbox holds it as needing you (its actions live in the pinned stack). */
const stackItem = (item: InboxItemV2 | undefined) => (item !== undefined && laneOf(item) === 'needs_you' ? item : undefined)

/**
 * The unit's served need when the pinned `Needs you` stack does not hold it (one action control per screen): one line,
 * `Action in dashboard ↗` to its gate; nothing without a need or while the stack holds it.
 */
function NeedLine({ unit, item }: Omit<NeedProps, 'ctx'>) {
  if (stackItem(item) !== undefined || !unit.need) return null
  return <p className="fc2-u-pointer" data-id={unit.need.item_id}><NavLink href={gateHref(unit.need.item_id)}>{'Action in dashboard'}</NavLink></p>
}

/** Enabled served unit actions that neither the need item nor a stage detail renders, inline. */
export function NeedStrip({ ctx, unit, item }: NeedProps) {
  const stray = strayActions(unit, stackItem(item))
  if (stray.length === 0) return null
  return <div className="fc2-u-need" data-needs="true">
    <div className="fc2-item-act">{stray.map(a => <ActionControl key={actionId(a)} ctx={ctx} action={a} density="compact" target={unit.title} />)}</div>
  </div>
}

export interface SpineProps {
  ctx: PluginContext
  workstream: string
  unit: UnitDetailV2
  item: InboxItemV2 | undefined
  taxonomy: Tax
  /** True while the Inspector shows this unit (its `Unit in dashboard ↗` link is current). */
  current: boolean
  /** Each stage detail's open state (served-status default plus the rail's override). */
  stages: StageDisclosure
  bodyId: string
}

/** Whether each stage's detail is open, and a choice to open or close it. */
export interface StageDisclosure {
  isOpen(stage: StageV2): boolean
  set(stage: StageV2, open: boolean): void
}

/** An open unit: its need line, stray unit actions, the four served stage rows on a hairline (each open detail under
 * its row) and its `Unit in dashboard ↗` link. */
export function UnitSpine(p: SpineProps) {
  const rows = useRef<Partial<Record<string, HTMLButtonElement | null>>>({})
  const peekId = (s: StageV2) => `${p.bodyId}-${s.stage}`
  // Escape hands focus back to the closed stage's row after the commit, so a host that rebuilds the row still focuses it.
  const [refocus, setRefocus] = useState<{ stage: StageCode } | null>(null)
  useEffect(() => { if (refocus !== null) rows.current[refocus.stage]?.focus() }, [refocus])
  const close = (s: StageV2) => {
    setRefocus({ stage: s.stage })
    p.stages.set(s, false)
  }
  const common = { ctx: p.ctx, unit: p.unit, taxonomy: p.taxonomy }
  const detail = (s: StageV2) => <StageDetail key="d" {...common} stage={s} id={peekId(s)} workstream={p.workstream} onClose={() => close(s)} />
  const stages = <ol key="sp" className="fc2-sp" aria-label="Stages, oldest to newest">
    {p.unit.stage_flow.map(s => {
      const open = p.stages.isOpen(s)
      return <StageRow key={s.stage} {...common} stage={s} open={open} controls={peekId(s)} detail={open ? detail(s) : null}
        rowRef={el => { rows.current[s.stage] = el }} onToggle={() => p.stages.set(s, !open)} onClose={() => close(s)} />
    })}
  </ol>
  return <div className="fc2-u-body" id={p.bodyId}>
    <NeedLine key="p" unit={p.unit} item={p.item} />
    <NeedStrip key="n" ctx={p.ctx} unit={p.unit} item={p.item} />
    {stages}
    <div key="f" className="fc2-u-foot">
      <NavLink key="open" href={inspectorHref(p.workstream, p.unit.key, null)} label={`Unit in dashboard: ${p.unit.title}`} current={p.current}>{'Unit in dashboard'}</NavLink>
    </div>
  </div>
}
