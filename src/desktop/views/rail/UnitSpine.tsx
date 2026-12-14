// The rail's Signal Spine: an open unit's need strip, its four served stage rows (chips, cells, a live strip while
// running or in trouble) with one flat stage detail and a footer. Renders served fields and served
// actions only (no client tally). Below 560px the detail opens under its stage row; from 560px it moves beside the
// spine (same state).
import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent, ReactNode } from 'react'
import { actionId } from '../../api/actions'
import { openExternalUrl } from '../../api/host'
import type { RailScope } from '../../api/host'
import { laneOf } from '../../api/lanes'
import { gateHref, inspectorHref } from '../../api/routes'
import { useRef } from '../../api/runtime'
import { taxonomyLabel } from '../../api/v2'
import { ActionControl } from '../../components/ActionControl'
import type { Tone } from '../../components/Badge'
import { Cell, ToneGlyph } from '../../components/Cell'
import { CopyCommand } from '../../components/CopyCommand'
import { Glyph, MergeIcon } from '../../components/Glyph'
import { GATE_SETTLED, StateGlyph, gateIdle, stageStateWord } from '../../components/Spine'
import { fmtAgo, fmtDur, groupBy, plural, shortSha } from '../../pure/formatters'
import type { ActionV2, CardV2, ChangeV2, CheckV2, InboxItemV2, RoundV2, StageV2, TaxonomyResponse, UnitDetailV2 } from '../../types/api.generated'
import { CardTime } from '../workstreams/Rounds'
import { NavLink } from './NavLink'
import { NeedPointer } from './NeedPointer'

export type StageCode = StageV2['stage']
type Tax = TaxonomyResponse | null

const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>
const LIVE: ReadonlySet<string> = new Set(['running', 'fail', 'warn'])
/** A live strip lists at most this many checks that are not green. */
const LIVE_MAX = 3

const isBuild = (c: CardV2) => c.phase === 'build'
const isVerify = (c: CardV2) => c.phase !== null && c.phase !== 'build'
const isPass = (c: CheckV2) => c.state === 'pass'
const lastRound = (u: UnitDetailV2): RoundV2 | null => u.rounds.at(-1) ?? null
/** The newest served round's cards. */
const newestCards = (u: UnitDetailV2): readonly CardV2[] => lastRound(u)?.cards ?? []
/** Served cards grouped by served phase for layout, in first-seen order. */
const byPhase = (cards: readonly CardV2[]) => [...groupBy(cards, c => c.phase ?? '')]
const checksOf = (u: UnitDetailV2, group: string) => u.checks.filter(c => c.group === group)
/** Mechanical Verification's rows: harness commands, then the Formal outcome (a failed checkout records only that). */
const mechChecks = (u: UnitDetailV2) => [...checksOf(u, 'harness'), ...checksOf(u, 'formal')]
const notGreen = (rows: readonly CheckV2[]) => rows.filter(c => c.state !== 'pass' && c.state !== 'skipped')
const decided = (c: { readonly verdict: string | null }) => c.verdict !== null
/** Served unit actions that render inside a stage detail rather than in the need strip. */
const STAGE_ACTIONS: Readonly<Record<string, StageCode>> = { recheck_panel: 'ai_verification', revoke_countersign: 'ai_verification', refresh_gate: 'merge_gate' }
const idPart = (part: string) => part.replace(/[^A-Za-z0-9]/gu, ch => `_${(ch.codePointAt(0) ?? 0).toString(16)}_`)
/** A collision-free DOM id from served parts: each part escapes anything outside `[A-Za-z0-9]` as `_<hex>_`. */
export const domId = (...parts: string[]) => ['fc2', ...parts.map(idPart)].join('-')

const verdictTone = (taxonomy: Tax, verdict: string): Tone => taxonomy?.results.find(r => r.code === verdict)?.tone ?? 'muted'
const verdictLabel = (taxonomy: Tax, verdict: string) => taxonomyLabel(taxonomy, 'results', verdict)
/** The served card-phase label (the raw code until the taxonomy loads or for an unknown phase). */
const phaseName = (taxonomy: Tax, phase: string) => taxonomy?.card_phases?.find(p => p.code === phase)?.label ?? phase

function LaneGlyph({ card, taxonomy }: { card: CardV2; taxonomy: Tax }) {
  if (card.status === 'running') return <span className="fc2-tone" data-tone="info"><Glyph kind="spin" label="Running" /></span>
  if (card.verdict) return <ToneGlyph tone={verdictTone(taxonomy, card.verdict)} label={verdictLabel(taxonomy, card.verdict)} />
  if (card.status === 'done') return <ToneGlyph tone="ok" label="Done" />
  return <ToneGlyph tone="muted" label="Waiting" />
}

/** One served card as a lane: verdict glyph or spinner, model, verdict (`status`: else its served status word) and
 * its live or final timer. */
export function Lane({ card, taxonomy, status = false }: { card: CardV2; taxonomy: Tax; status?: boolean }) {
  return <li className="fc2-ln" data-id={card.id} data-status={card.status}>
    <LaneGlyph key="g" card={card} taxonomy={taxonomy} />
    <code key="m" className="fc2-mono fc2-ln-model">{card.model_short ?? card.vendor ?? card.title}</code>
    <span key="v" className="fc2-ln-verdict">{card.verdict ? verdictLabel(taxonomy, card.verdict) : status ? card.status : ''}</span>
    <CardTime key="t" active={card.active_seconds} anchor={card.anchor_epoch_ms} />
  </li>
}

/** Lanes, grouped by served phase (`phased`) with the phase word beside each group. */
function Lanes({ cards, taxonomy, phased = false }: { cards: readonly CardV2[]; taxonomy: Tax; phased?: boolean }) {
  const list = (cs: readonly CardV2[], label?: string) => <ul className="fc2-lanes-l" aria-label={label}>{cs.map(c => <Lane key={c.id} card={c} taxonomy={taxonomy} />)}</ul>
  if (!phased) return list(cards)
  return <div className="fc2-lanes">
    {byPhase(cards).map(([phase, cs]) => <div key={phase} className="fc2-lanes-g">
      <span key="k" className="fc2-lanes-k">{phaseName(taxonomy, phase)}</span>
      {list(cs, `${phaseName(taxonomy, phase)} lanes`)}
    </div>)}
  </div>
}

function CheckList({ ctx, checks }: { ctx: PluginContext; checks: readonly CheckV2[] }) {
  if (checks.length === 0) return null
  return <ul className="fc2-ck-list">
    {checks.map(c => <li key={`${c.group}/${c.name}`} className="fc2-ck" data-state={c.state} data-name={c.name}>
      <StateGlyph key="g" state={c.state} label={`${c.name} ${stageStateWord(c.state)}`} />
      <code key="n" className="fc2-mono">{c.name}</code>
      <span key="x" className="fc2-ck-x">
        {c.status_text ? <span key="w" data-role="check-status">{c.status_text}</span> : null}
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
  const out = unit.panel === null ? [] : [unit.panel.has_disagreement ? 'Panel: lanes disagree' : 'Panel']
  return unit.countersign === null ? out : [...out, 'Countersigned']
}

/** The served-flag chips of one stage row. */
function chips(unit: UnitDetailV2, stage: StageV2): string[] {
  if (stage.stage === 'build') return buildChips(unit, stage)
  if (stage.stage === 'mechanical_verification') return unit.fast_path ? ['Fast path'] : []
  if (stage.stage === 'ai_verification') return aiChips(unit)
  return unit.merge_gate?.stale === true ? ['Stale'] : []
}

/** The Harness summary glyph's state: any fail, else running, else warn, else pending (waiting); else passed. */
const HARNESS_ORDER: readonly CheckV2['state'][] = ['fail', 'running', 'warn', 'pending']
const harnessState = (checks: readonly CheckV2[]): CheckV2['state'] => HARNESS_ORDER.find(s => checks.some(c => c.state === s)) ?? 'pass'

/** Harness: one summary cell (glyph, `<passed>/<total>`); then each Formal outcome. */
function MechCells({ unit }: { unit: UnitDetailV2 }) {
  const harness = checksOf(unit, 'harness')
  const state = harnessState(harness)
  return [
    harness.length > 0 ? <Cell key="h" glyph={<StateGlyph state={state} label={`Harness ${stageStateWord(state)}`} />} label="Harness" value={`${harness.filter(isPass).length}/${harness.length}`} /> : null,
    ...checksOf(unit, 'formal').map(c => <Cell key={`f/${c.name}`} glyph={<StateGlyph state={c.state} />} label={c.name} value={stageStateWord(c.state)} />),
  ]
}

/** Code Check / Behavior Check: the newest round's served verdict per phase. */
function AiCells({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) {
  const verdicts = lastRound(unit)?.verdicts ?? {}
  return byPhase(newestCards(unit).filter(isVerify)).map(([phase]) => {
    const v = verdicts[phase]
    return <Cell key={phase} glyph={<ToneGlyph tone={v === undefined ? 'muted' : verdictTone(taxonomy, v)} />} label={phaseName(taxonomy, phase)} value={v === undefined ? null : verdictLabel(taxonomy, v)} />
  })
}

/** CI, Reviews, Branch: the served Merge Gate cells and their served words. */
function GateCells({ unit }: { unit: UnitDetailV2 }) {
  return (unit.merge_gate?.cells ?? []).map(c => <Cell key={c.key} glyph={<ToneGlyph tone={c.state} />} label={c.label} value={c.value} />)
}

/** The one-line cells under a stage row: model / Harness, Formal / Code, Behavior / CI, Reviews, Branch. */
function StageCells({ unit, stage, taxonomy }: Omit<StageProps, 'ctx'>) {
  if (stage.stage === 'mechanical_verification') return <MechCells unit={unit} />
  if (stage.stage === 'merge_gate') return <GateCells unit={unit} />
  if (stage.status === 'running') return null
  if (stage.stage === 'ai_verification') return <AiCells unit={unit} taxonomy={taxonomy} />
  return newestCards(unit).filter(isBuild).map(c => <span key={c.id} className="fc2-cell"><code className="fc2-mono">{c.model_short ?? c.vendor ?? ''}</code></span>)
}

/** What a stage in motion or in trouble shows without a click: its lanes, or the checks that are not green. */
function StageLive({ ctx, unit, stage, taxonomy }: StageProps) {
  if (stage.stage === 'build') return <Lanes cards={newestCards(unit).filter(isBuild)} taxonomy={taxonomy} />
  if (stage.stage === 'ai_verification') return <Lanes cards={newestCards(unit).filter(isVerify)} taxonomy={taxonomy} phased />
  return <OpenChecks ctx={ctx} checks={stage.stage === 'merge_gate' ? checksOf(unit, 'ci') : mechChecks(unit)} />
}

const stageTime = (s: StageV2) =>
  s.status !== 'running' && s.started_ms !== null && s.ended_ms !== null ? fmtDur((s.ended_ms - s.started_ms) / 1000) : ''

const More = ({ children }: { children: string }) => <p className="fc2-sp-more">{children}</p>

function RoundLine({ round, taxonomy }: { round: RoundV2; taxonomy: Tax }) {
  return <p className="fc2-facts" data-round={String(round.index)}>
    <span key="n">{`Round ${round.index}`}</span>
    {Object.entries(round.verdicts).map(([phase, v]) => <span key={phase} className="fc2-cell">
      <ToneGlyph key="g" tone={verdictTone(taxonomy, v)} />
      {`${phaseName(taxonomy, phase)}: ${verdictLabel(taxonomy, v)}`}
    </span>)}
    {round.duration_seconds === null ? null : <span key="d">{fmtDur(round.duration_seconds)}</span>}
  </p>
}

const Earlier = ({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) =>
  unit.rounds.slice(0, -1).map(r => <RoundLine key={String(r.index)} round={r} taxonomy={taxonomy} />)

function BuildDetail({ unit, live, taxonomy }: { unit: UnitDetailV2; live: boolean; taxonomy: Tax }) {
  const cards = newestCards(unit).filter(isBuild)
  return [
    cards.length > 0 && !live ? <Lanes key="l" cards={cards} taxonomy={taxonomy} /> : null,
    cards.length === 0 ? <More key="n">{'Not started. Build begins when the unit is planned.'}</More> : null,
    <Earlier key="e" unit={unit} taxonomy={taxonomy} />,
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

function PanelFacts({ unit }: { unit: UnitDetailV2 }) {
  const p = unit.panel
  if (p === null) return null
  const lanes = p.has_disagreement ? p.dissent_lead ?? 'A lane disagrees.' : `${p.lanes.filter(decided).length} of ${plural(p.lanes.length, 'lane', 'lanes')} decided`
  return <p className="fc2-facts"><span key="p">{'Verification Panel'}</span><span key="c">{`Consensus: ${p.consensus}`}</span><span key="l">{lanes}</span></p>
}

/** The served unit actions placed in `stage`'s detail (`Re-check panel`, `Revoke countersign`, `Refresh gate`). */
function StageActions({ ctx, unit, stage }: { ctx: PluginContext; unit: UnitDetailV2; stage: StageCode }) {
  const mine = (unit.actions ?? []).filter(a => STAGE_ACTIONS[a.kind] === stage)
  if (mine.length === 0) return null
  return <div className="fc2-item-act">{mine.map(a => <ActionControl key={actionId(a)} ctx={ctx} action={a} density="compact" target={unit.title} />)}</div>
}

function AiDetail({ ctx, unit, live, taxonomy }: { ctx: PluginContext; unit: UnitDetailV2; live: boolean; taxonomy: Tax }) {
  const cards = newestCards(unit).filter(isVerify)
  const idle = unit.rounds.length > 1 ? 'Not started in this round yet.' : 'Not started. Code Check and Behavior Check run after Mechanical Verification.'
  return [
    cards.length > 0 && !live ? <Lanes key="l" cards={cards} taxonomy={taxonomy} phased /> : null,
    cards.length === 0 ? <More key="n">{idle}</More> : null,
    <PanelFacts key="p" unit={unit} />,
    <Earlier key="e" unit={unit} taxonomy={taxonomy} />,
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

function DetailBody({ ctx, unit, stage, taxonomy }: StageProps) {
  const live = LIVE.has(stage.status)
  if (stage.stage === 'build') return <BuildDetail unit={unit} live={live} taxonomy={taxonomy} />
  if (stage.stage === 'mechanical_verification') return <MechDetail ctx={ctx} unit={unit} live={live} />
  if (stage.stage === 'ai_verification') return <AiDetail ctx={ctx} unit={unit} live={live} taxonomy={taxonomy} />
  return <GateDetail ctx={ctx} unit={unit} live={live} />
}

interface DetailProps extends StageProps { id: string; workstream: string; heading: boolean; onClose: () => void }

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

/** One stage: a disclosure row (status glyph, served label, chips, duration, cells), its live strip and inline detail. */
function StageRow({ open, controls, detail, rowRef, onToggle, ...p }: RowProps) {
  const s = p.stage
  return <li className="fc2-sp-stage" data-stage={s.stage} data-status={s.status}>
    <button key="r" ref={rowRef} type="button" className="fc2-sp-row" data-action="stage" data-stage={s.stage}
      aria-expanded={open ? 'true' : 'false'} aria-controls={open ? controls : undefined} onClick={onToggle}>
      <StateGlyph key="g" state={s.status} label={`${s.label} ${stageStateWord(s.status)}`} />
      <span key="n" className="fc2-sp-name">
        <span key="l">{s.label}</span>
        {chips(p.unit, s).map(c => <span key={c} className="fc2-chip">{c}</span>)}
      </span>
      <span key="t" className="fc2-sp-time">{stageTime(s)}</span>
      {CHEVRON}
      <span key="c" className="fc2-sp-cells"><StageCells unit={p.unit} stage={s} taxonomy={p.taxonomy} /></span>
    </button>
    {LIVE.has(s.status) ? <div key="live" className="fc2-sp-live"><StageLive {...p} /></div> : null}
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

function Foot({ ctx, workstream, unit, stage }: { ctx: PluginContext; workstream: string; unit: UnitDetailV2; stage: string }) {
  const head = unit.merge_gate?.head_sha ?? unit.change?.head_sha ?? null
  return <div className="fc2-u-foot">
    <p key="f" className="fc2-facts">
      {unit.state === 'merged' ? <span key="m"><MergeIcon /></span> : null}
      {unit.change ? <span key="c"><ChangeLink ctx={ctx} change={unit.change} /></span> : null}
      {head ? <span key="h"><code className="fc2-mono">{shortSha(head)}</code></span> : null}
      {unit.merge_gate?.method ? <span key="me">{unit.merge_gate.method}</span> : null}
    </p>
    <NavLink key="i" href={inspectorHref(workstream, unit.key, stage)}>{'Open in Inspector'}</NavLink>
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

/** An open unit: its need line (first, across both columns), stray unit actions, the four served stage rows on a
 * hairline, the open stage's detail and the footer. */
export function UnitSpine(p: SpineProps) {
  const rows = useRef<Partial<Record<string, HTMLButtonElement | null>>>({})
  const open = p.unit.stage_flow.find(s => s.stage === p.stage) ?? null
  const peekId = (s: StageV2) => `${p.bodyId}-${s.stage}`
  const close = () => {
    const at = p.stage
    p.onStage(null)
    try { if (at !== null) rows.current[at]?.focus() } catch { /* focus is best-effort */ }
  }
  const common = { ctx: p.ctx, unit: p.unit, taxonomy: p.taxonomy }
  const detail = open === null ? null : <StageDetail key="d" {...common} stage={open} id={peekId(open)} workstream={p.workstream} heading={p.wide} onClose={close} />
  const stages = <ol key="sp" className="fc2-sp" aria-label="Stages, oldest to newest">
    {p.unit.stage_flow.map(s => <StageRow key={s.stage} {...common} stage={s} open={s === open} controls={peekId(s)} detail={!p.wide && s === open ? detail : null}
      rowRef={el => { rows.current[s.stage] = el }} onToggle={() => p.onStage(s === open ? null : s.stage)} />)}
  </ol>
  const line = <NeedLine key="p" ctx={p.ctx} unit={p.unit} item={p.item} scope={p.scope} />
  const need = <NeedStrip key="n" ctx={p.ctx} unit={p.unit} item={p.item} />
  const foot = <Foot key="f" ctx={p.ctx} workstream={p.workstream} unit={p.unit} stage={p.stage ?? p.unit.featured_stage} />
  if (!p.wide) return <div className="fc2-u-body" id={p.bodyId}>{line}{need}{stages}{foot}</div>
  return <div className="fc2-u-body" id={p.bodyId} data-layout="side">
    {line}
    <div key="m" className="fc2-u-main">{stages}</div>
    <div key="s" className="fc2-u-side">{need}{detail}{foot}</div>
  </div>
}
