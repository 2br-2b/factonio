// The Unit Inspector's stage panels: Define and Design (one per phase), Build, Mechanical Verification, AI
// Verification and Merge Gate, each rendering only served fields.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'
import { actionId } from '../../api/actions'
import { openExternalUrl } from '../../api/host'
import { ActionControl } from '../../components/ActionControl'
import { Cell, ToneGlyph } from '../../components/Cell'
import { CopyCommand } from '../../components/CopyCommand'
import { KeyValue } from '../../components/KeyValue'
import { GATE_SETTLED, Spine, gateIdle, stageStateWord } from '../../components/Spine'
import { fmtAgo, fmtDur, plural, shortSha } from '../../pure/formatters'
import type { ActionV2, CheckV2, FramingStepV2, InboxItemV2, MergeGateV2, PanelV2, StageV2, UnitDetailV2, WorkstreamDetailResponse } from '../../types/api.generated'
import { framingIdle } from '../rail/FramingRows'
import { CardRow, RoundList, VendorChip } from './Rounds'

/** Served actions; `emphasis`: the first is the one filled button (the selected needs-you item's). */
export const Actions = ({ ctx, actions, emphasis = false }: { ctx: PluginContext; actions: readonly ActionV2[]; emphasis?: boolean }) =>
  <div className="fc2-acts" data-emphasis={emphasis ? 'primary' : undefined}>{actions.map(a => <ActionControl key={actionId(a)} ctx={ctx} action={a} />)}</div>

/** Served unit action kinds that render in their stage panel (not in the owner bar), by stage. */
const STAGE_ACTIONS: Readonly<Record<string, string>> = { recheck_panel: 'ai_verification', refresh_gate: 'merge_gate' }
export const STAGE_ACTION_KINDS: readonly string[] = Object.keys(STAGE_ACTIONS)

/** The unit's served actions that belong to `stage` (`Re-check panel`, `Refresh gate`); nothing when none is served. */
function StageActions({ ctx, unit, stage }: { ctx: PluginContext; unit: UnitDetailV2; stage: string }) {
  const actions = unit.actions.filter(a => Object.hasOwn(STAGE_ACTIONS, a.kind) && STAGE_ACTIONS[a.kind] === stage)
  return actions.length > 0 ? <Actions ctx={ctx} actions={actions} /> : null
}

const NotStarted = ({ children }: { children: string }) => <p className="fc2-help" data-empty="stage">{children}</p>

const msAgo = (ms: number | null): string => (ms === null ? '—' : fmtAgo(new Date(ms).toISOString()))

/** `<status> · <duration>` of one served stage. */
export function stageSub(stage: Pick<StageV2, 'status' | 'started_ms' | 'ended_ms'>): string {
  const word = stageStateWord(stage.status)
  return stage.started_ms !== null && stage.ended_ms !== null ? `${word} · ${fmtDur((stage.ended_ms - stage.started_ms) / 1000)}` : word
}

const Group = ({ title, children }: { title: string; children: ReactNode }) =>
  <div className="fc2-stage-group"><h4 key="h" className="fc2-stage-sub">{title}</h4>{children}</div>

/** The design decision: the workstream's served actions (else its item's); while its item needs you, its sentence and
 * the filled first action. */
function DesignDecision({ ctx, actions, item }: { ctx: PluginContext; actions: readonly ActionV2[]; item: InboxItemV2 | undefined }) {
  const needs = item?.needs_you === true
  const acts = actions.length > 0 ? actions : item?.actions ?? []
  if (!needs && acts.length === 0) return null
  return <div className="fc2-stage-group" data-lane={needs ? 'needs_you' : undefined}>
    {needs ? <p key="s">{item.sentence}</p> : null}
    {acts.length > 0 ? <Actions key="a" ctx={ctx} actions={acts} emphasis={needs} /> : null}
  </div>
}

export interface FramingPanelProps { ctx: PluginContext; detail: WorkstreamDetailResponse; step: FramingStepV2; item: InboxItemV2 | undefined }

/** A Define or Design panel: `Mode` (Define), its served cards and Arenas (else the idle line), and on Design its decision. */
function FramingPanel({ ctx, detail, step, item }: FramingPanelProps) {
  const cards = (detail.framing_cards ?? []).filter(c => c.phase === step.phase)
  const arenas = (detail.arenas ?? []).filter(a => a.target === step.phase)
  const idle = framingIdle(step)
  return <>
    {step.phase === 'define' && detail.mode ? <p key="m" className="fc2-facts"><span>{`Mode: ${detail.mode}`}</span></p> : null}
    {cards.length > 0
      ? <Group key="c" title="Cards"><ul className="fc2-cards">{cards.map(c => <CardRow key={c.id} card={c} />)}</ul></Group>
      : idle === null ? null : <NotStarted key="i">{idle}</NotStarted>}
    {arenas.length > 0 ? <Group key="a" title="Arenas"><ul className="fc2-cards" aria-label="Arenas">
      {arenas.map(a => <li key={a.arena_id} className="fc2-card" data-arena={a.arena_id} data-status={a.status}>
        <span key="s" className="fc2-card-status">{a.status}</span>
        <span key="t" className="fc2-card-title">{a.title ?? a.arena_id}</span>
        <span key="n" className="fc2-help">{plural(a.candidate_count, 'candidate', 'candidates')}</span>
      </li>)}
    </ul></Group> : null}
    {step.phase === 'design' ? <DesignDecision key="d" ctx={ctx} actions={detail.actions} item={item} /> : null}
  </>
}

function BuildPanel({ unit }: { unit: UnitDetailV2 }) {
  const isBuild = (c: { phase: string | null }) => c.phase === 'build'
  const rounds = unit.rounds.filter(r => r.cards.some(isBuild))
  return rounds.length > 0 ? <RoundList rounds={rounds} keep={isBuild} /> : <NotStarted>{'Not started. Build begins when the unit is planned.'}</NotStarted>
}

function CheckRow({ ctx, check }: { ctx: PluginContext; check: CheckV2 }) {
  return <li className="fc2-check" data-state={check.state} data-name={check.name}>
    <Spine key="g" states={[check.state]} labels={[check.name]} />
    <span key="n" className="fc2-check-name">
      <span key="g" className="fc2-help">{check.group}</span>
      <code key="c" className="fc2-mono">{check.name}</code>
    </span>
    {check.status_text ? <span key="w" className="fc2-help" data-role="check-status">{check.status_text}</span> : null}
    {check.url ? <button key="u" type="button" className="fc2-link" data-action="open-run" onClick={() => openExternalUrl(ctx, check.url ?? '')}>{'Open the run'}</button> : null}
    {check.repro_command ? <CopyCommand key="r" ctx={ctx} command={check.repro_command} what="repro command" /> : null}
  </li>
}

function MechanicalPanel({ ctx, unit }: { ctx: PluginContext; unit: UnitDetailV2 }) {
  if (unit.checks.length === 0) return <NotStarted>{'Not started. It runs the approved harness commands and the Formal Check when Build finishes.'}</NotStarted>
  return <ul className="fc2-checks">{unit.checks.map(c => <CheckRow key={`${c.group}/${c.name}`} ctx={ctx} check={c} />)}</ul>
}

function PanelLanes({ panel }: { panel: PanelV2 }) {
  const rows: [string, ReactNode][] = [['Consensus', panel.consensus]]
  if (panel.has_disagreement) rows.push(['Dissent', panel.dissent_lead ?? 'A lane disagrees.'])
  return <>
    <KeyValue key="kv" rows={rows} />
    <ul key="l" className="fc2-cards" aria-label="Verification Panel lanes">
      {panel.lanes.map(l => <li key={l.card_id} className="fc2-card" data-id={l.card_id} data-status={l.status}>
        <span key="p" className="fc2-card-status">{l.phase ?? l.status}</span>
        <VendorChip key="v" vendor={l.vendor} model={l.model_short} />
        <span key="vd" className="fc2-card-title">{l.verdict ?? l.status}</span>
      </li>)}
    </ul>
  </>
}

function AiPanel({ ctx, unit }: { ctx: PluginContext; unit: UnitDetailV2 }) {
  const isVerify = (c: { phase: string | null }) => c.phase !== null && c.phase !== 'build'
  const rounds = unit.rounds.filter(r => r.cards.some(isVerify))
  const body = unit.panel !== null
    ? <PanelLanes key="p" panel={unit.panel} />
    : rounds.length > 0 ? <RoundList key="r" rounds={rounds} keep={isVerify} /> : <NotStarted key="n">{'Not started. Code Check and Behavior Check run after Mechanical Verification.'}</NotStarted>
  return <>
    {body}
    {unit.countersign
      ? <p key="cs" className="fc2-note" data-countersign={unit.countersign.id}>{`Countersigned by the owner · record ${unit.countersign.id}${unit.countersign.panel_id ? ` · panel ${unit.countersign.panel_id}` : ''}`}</p>
      : null}
    <StageActions key="acts" ctx={ctx} unit={unit} stage="ai_verification" />
  </>
}

function GateFacts({ gate }: { gate: MergeGateV2 }) {
  const rows: [string, ReactNode][] = [['State', stageStateWord(gate.state)], ['Method', gate.method ?? '—']]
  rows.push(['Head', gate.head_sha ? <code key="sha" className="fc2-mono">{shortSha(gate.head_sha)}</code> : '—'])
  rows.push(['Checked', msAgo(gate.snapshot_ms)])
  return <KeyValue rows={rows} />
}

function GatePanel({ ctx, unit }: { ctx: PluginContext; unit: UnitDetailV2 }) {
  const gate = unit.merge_gate
  const acts = <StageActions key="acts" ctx={ctx} unit={unit} stage="merge_gate" />
  if (gate === null) return <>{acts}<NotStarted key="n">{gateIdle(unit)}</NotStarted></>
  return <>
    {acts}
    {gate.stale ? <p key="stale" className="fc2-note" data-tone="warn" role="status">{'This Merge Gate snapshot is stale; a refresh is under way.'}</p> : null}
    <GateFacts key="f" gate={gate} />
    {unit.state === 'merged' && gate.cells.length === 0 ? <NotStarted key="m">{GATE_SETTLED}</NotStarted> : null}
    <div key="cells" className="fc2-cells">{gate.cells.map(c => <Cell key={c.key} glyph={<ToneGlyph tone={c.state} />} label={c.label} value={c.value} />)}</div>
  </>
}

export interface PanelProps { ctx: PluginContext; detail: WorkstreamDetailResponse; unit: UnitDetailV2 | null }

const PANELS: Readonly<Record<string, (p: PanelProps & { unit: UnitDetailV2 }) => ReactNode>> = {
  build: BuildPanel,
  mechanical_verification: MechanicalPanel,
  ai_verification: AiPanel,
  merge_gate: GatePanel,
}

type StagePanelProps = PanelProps & { stage: string; title: string; framing: readonly FramingStepV2[]; designItem: InboxItemV2 | undefined }

/** The selected step's panel (`role="tabpanel"` of the stepper): a Define / Design step, else a unit stage. */
export function StagePanel({ stage, title, framing, designItem, ...p }: StagePanelProps) {
  const step = framing.find(s => s.phase === stage)
  const Panel = p.unit === null || !Object.hasOwn(PANELS, stage) ? undefined : PANELS[stage]
  return <section className="fc2-stage-panel" id="fc2-stage-panel" role="tabpanel" aria-labelledby={`fc2-step-${stage}`} data-stage={stage}>
    <h3 key="h" className="fc2-stage-title">{title}</h3>
    {step !== undefined ? <FramingPanel key="b" ctx={p.ctx} detail={p.detail} step={step} item={designItem} />
      : Panel !== undefined && p.unit !== null ? <Panel key="b" {...p} unit={p.unit} /> : null}
  </section>
}
