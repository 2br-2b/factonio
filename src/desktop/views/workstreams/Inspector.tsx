// The routed Unit Inspector (`?tab=work&ws=<ws>[&unit=<key>][&stage=<stage>]`, `GET /v2/workstreams/{ws}`): breadcrumb,
// header, the owner action block, merged recap line, the stepper (Define, Design, then the unit's stages) and its
// panel, an investigation's report, rounds history and unit decisions.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent, ReactNode } from 'react'
import { actionId } from '../../api/actions'
import { openExternalUrl } from '../../api/host'
import { useStatusQuery, useV2Query } from '../../api/live'
import { useRoute } from '../../api/routes'
import { useEffect, useState } from '../../api/runtime'
import { getReport, hasCapability, parseV2Error, refreshWorkstream, v2Key } from '../../api/v2'
import type { ReportResponse } from '../../api/v2'
import { Badge, pausedGlyph } from '../../components/Badge'
import { CapabilityGate } from '../../components/Capability'
import { Glyph } from '../../components/Glyph'
import { ScreenState } from '../../components/ScreenState'
import { FramingGlyph, Spine, framingStepView, legacyFramingStatus } from '../../components/Spine'
import { shortSha } from '../../pure/formatters'
import type { ActionV2, FramingStepV2, InboxItemV2, UnitDetailV2, WorkstreamDetailResponse } from '../../types/api.generated'
import { useGlobalInbox } from '../inbox/data'
import { InterventionCard } from '../inbox/InterventionCard'
import { UnitDecisionPages } from '../rail/Decisions'
import { StepTime, framingStepsOf } from '../rail/FramingRows'
import { AuditLink } from '../rail/NavLink'
import { domId } from '../rail/UnitSpine'
import { WorkstreamMenu, noUnitsCopy } from '../rail/WorkstreamMenu'
import { useTaxonomy, useWorkstreamDetail } from './data'
import { PauseBlock, PauseButton, PausedNote, usePausePanel } from './PauseSummary'
import type { PausePanel } from './PauseSummary'
import type { Go, WsRoute } from './route'
import { RoundsHistory } from './Rounds'
import { SpecialistReviews } from './SpecialistReviews'
import { Actions, STAGE_ACTION_KINDS, StagePanel, stageSub } from './StagePanels'
import { UnitList, unitStageLabels } from './UnitRow'

interface Step { readonly stage: string; readonly label: string; readonly reached: boolean; readonly glyph: ReactNode; readonly sub: ReactNode }

const QUIET: ReadonlySet<string> = new Set(['pending', 'skipped'])
const PHASES = [['define', 'Define'], ['design', 'Design']] as const

/** The served Define and Design steps; an older gateway's from its `framing` codes and cards (the word only). */
function framingOf(detail: WorkstreamDetailResponse): readonly FramingStepV2[] {
  const served = framingStepsOf(detail)
  if (served !== null) return served
  return PHASES.map(([phase, label]) => ({
    phase, label, status: legacyFramingStatus(detail.framing[phase]) as FramingStepV2['status'], latest: null, need: null, arena_count: 0,
    card_count: (detail.framing_cards ?? []).filter(c => c.phase === phase).length, wall_seconds: null, started_ms: null, ended_ms: null,
  }))
}

/** `<word>` or `<word> · <time>`; a running step's time ticks. */
function FramingSub({ step }: { step: FramingStepV2 }) {
  const word = framingStepView(step.status).word
  const timed = (step.status === 'running' && step.latest !== null) || step.wall_seconds !== null
  return timed ? [`${word} · `, <StepTime key="t" step={step} />] : word
}

/** Define, Design, then the unit's served `stage_flow` (oldest → newest). */
function stepsOf(framing: readonly FramingStepV2[], unit: UnitDetailV2 | null): Step[] {
  return [
    ...framing.map(s => ({ stage: s.phase, label: s.label, reached: !QUIET.has(s.status), sub: <FramingSub step={s} />,
      glyph: <span className="fc2-spine"><FramingGlyph status={s.status} label={s.label} /></span> })),
    ...(unit?.stage_flow ?? []).map(s => ({ stage: s.stage, label: s.label, reached: !QUIET.has(s.status), sub: stageSub(s),
      glyph: <Spine states={[s.status]} labels={[s.label]} /> })),
  ]
}

/** The routed stage when it exists here; else the served `featured_stage`; else the last step reached; else Define. */
function selectedStage(steps: readonly Step[], routed: string | null, featured: string | undefined): string {
  for (const want of [routed, featured]) if (want != null && steps.some(s => s.stage === want)) return want
  return steps.filter(s => s.reached).at(-1)?.stage ?? 'define'
}

const ARROWS: Readonly<Record<string, number>> = { ArrowLeft: -1, ArrowRight: 1 }

function Stepper({ steps, stage, go }: { steps: readonly Step[]; stage: string; go: Go }) {
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const step = Object.hasOwn(ARROWS, e.key) ? ARROWS[e.key] ?? 0 : 0
    const next = steps[(steps.findIndex(s => s.stage === stage) + step + steps.length) % steps.length]
    if (step === 0 || next === undefined) return
    e.preventDefault()
    go({ stage: next.stage })
    try { globalThis.document?.getElementById?.(`fc2-step-${next.stage}`)?.focus?.() } catch { /* focus is best-effort */ }
  }
  return <div className="fc2-stepper" role="tablist" aria-label="Stages, oldest to newest" onKeyDown={onKeyDown}>
    {steps.map(s => <button key={s.stage} type="button" role="tab" id={`fc2-step-${s.stage}`} className="fc2-step" data-stage={s.stage} aria-selected={s.stage === stage ? 'true' : 'false'}
      aria-controls="fc2-stage-panel" tabIndex={s.stage === stage ? 0 : -1} onClick={() => go({ stage: s.stage })}>
      {s.glyph}
      <span key="n" className="fc2-step-name">{s.label}</span>
      <span key="s" className="fc2-step-sub">{s.sub}</span>
    </button>)}
  </div>
}

function ChangeLink({ ctx, unit }: { ctx: PluginContext; unit: UnitDetailV2 }) {
  const change = unit.change
  if (change === null) return null
  const label = `#${String(change.change_id)}`
  return change.url
    ? <button type="button" className="fc2-link" data-action="open-change" onClick={() => openExternalUrl(ctx, change.url ?? '')}>{label}</button>
    : <code className="fc2-mono">{label}</code>
}

/** The merged unit's one-line recap above its stepper: badge, change, merge method and head. */
function Recap({ ctx, unit }: { ctx: PluginContext; unit: UnitDetailV2 }) {
  const sha = unit.merge_gate?.head_sha ?? unit.change?.head_sha ?? null
  return <section className="fc2-recap" aria-label="Merge recap">
    <Badge key="b" tone="ok" size="md">{unit.badge}</Badge>
    <span key="t" className="fc2-recap-text">
      <ChangeLink key="c" ctx={ctx} unit={unit} />
      {unit.merge_gate?.method ? <span key="m">{` · ${unit.merge_gate.method}`}</span> : null}
      {sha ? <code key="s" className="fc2-mono">{` ${shortSha(sha)}`}</code> : null}
    </span>
  </section>
}

/** Rows per keyset page of the Inspector's unit decisions. */
export const UNIT_DECISIONS_PAGE = 20

/** This unit's decisions by people from the server unit filter (`/v2/trail?workstream=&unit=`), newest first. */
function UnitDecisions({ ctx, ws, unit }: { ctx: PluginContext; ws: string; unit: UnitDetailV2 }) {
  const { status } = useStatusQuery(ctx)
  return <section className="fc2-sec" aria-labelledby="fc2-dec-h" data-section="decisions">
    <div key="h" className="fc2-sec-head">
      <h3 key="t" id="fc2-dec-h">{'Decisions on this unit'}</h3>
      <span key="m" className="fc2-sec-note">{'by people, newest first'}</span>
    </div>
    <CapabilityGate key="g" status={status} requires={['v2_trail']} surface="Unit decisions">
      {() => <UnitDecisionPages ctx={ctx} workstream={ws} unitKey={unit.key} limit={UNIT_DECISIONS_PAGE} />}
    </CapabilityGate>
  </section>
}

const NO_REPORT = 'The investigation has not written its report yet. It appears here when the investigate card finishes.'

/** An investigation's report as plain text (`GET /workstreams/{ws}/report`): barrier-scrubbed, bounded, read-only. */
function Report({ ctx, ws }: { ctx: PluginContext; ws: string }) {
  const { query, paused } = useV2Query<ReportResponse>(ctx, { queryKey: v2Key('workstream', ws, 'report'), queryFn: () => getReport(ctx, ws) })
  const missing = (r: ReportResponse) => r.exists !== true || typeof r.content !== 'string'
  return <section className="fc2-sec" aria-labelledby="fc2-rep-h" data-section="report">
    <div key="h" className="fc2-sec-head">
      <h3 key="t" id="fc2-rep-h">{'Report'}</h3>
      <span key="m" className="fc2-sec-note">{'read-only investigation'}</span>
    </div>
    <ScreenState key="s" query={query} paused={paused} isEmpty={missing} empty={NO_REPORT}>
      {r => <>
        {r.truncated ? <p key="t" className="fc2-note" data-tone="warn">{'Truncated at 256 KiB; the end of the report is not shown.'}</p> : null}
        {r.redacted ? <p key="r" className="fc2-note">{'Lines the information barrier restricts were withheld.'}</p> : null}
        <pre key="p" className="fc2-report" tabIndex={0} aria-label="Investigation report">{r.content}</pre>
      </>}
    </ScreenState>
  </section>
}

const UNSETTLED: ReadonlySet<string | null> = new Set(['bad', 'warn'])

/** Served unit actions that render in their stage panel (AI Verification, Merge Gate), not in the action block. */
const IN_STAGE_PANEL: ReadonlySet<string> = new Set(STAGE_ACTION_KINDS)

/** An item's served `lane` and `lane_reason`, when this gateway serves them. */
const laneOf = (item: InboxItemV2 | undefined): string | undefined => {
  const lane = (item as { lane?: unknown } | undefined)?.lane
  return typeof lane === 'string' ? lane : undefined
}
const laneReason = (item: InboxItemV2 | undefined): string | null => {
  const reason = (item as { lane_reason?: unknown } | undefined)?.lane_reason
  return typeof reason === 'string' && reason.trim() !== '' ? reason : null
}

interface ActProps { ctx: PluginContext; actions: readonly ActionV2[]; item: InboxItemV2 | undefined; tone: string | null; onReviews: () => void }

/** Not needed from you: a maintenance item's reason, then its served actions without emphasis (a disabled one shows its
 * served reason), else a being-handled item's sentence. */
function QuietAct({ ctx, item, acts }: { ctx: PluginContext; item: InboxItemV2 | undefined; acts: readonly ActionV2[] }) {
  const reason = laneReason(item)
  return <div className="fc2-insp-act" data-lane={laneOf(item)} role="region" aria-label="Owner action">
    {reason === null ? null : <p key="r" className="fc2-lane-reason"><span key="g" className="fc2-tone" data-tone="muted"><Glyph kind="dash" label="Maintenance" /></span><span key="t">{reason}</span></p>}
    {acts.length === 0 && item !== undefined ? <p key="s">{item.sentence}</p> : null}
    {acts.length > 0 ? <Actions key="a" ctx={ctx} actions={acts} /> : null}
  </div>
}

/**
 * The owner action block under the header: a needs-you item's intervention card with the unit's served actions; else
 * `QuietAct`; with neither item nor action, "Nothing needed from you" unless the served tone is `bad`/`warn` (a
 * rejected unit without an action is not settled).
 */
function ActionBlock({ ctx, actions, item, tone, onReviews }: ActProps) {
  const acts = actions.filter(a => !IN_STAGE_PANEL.has(a.kind))
  if (item?.needs_you === true && item.kind === SPECIALIST_KIND) return <ReviewsPointer ctx={ctx} item={item} acts={acts} onReviews={onReviews} />
  if (item?.needs_you === true) {
    // A blocked card's own served action (`Check again`) is the shown item's, not the unit's.
    const own = (it: InboxItemV2) => (it.kind === 'reply_blocked' ? it.actions.filter(a => !acts.some(b => actionId(b) === actionId(a))) : [])
    return <div className="fc2-insp-act" data-lane="needs_you" role="region" aria-label="Owner action">
      <InterventionCard key={item.id} ctx={ctx} item={item} variant="insp" actions={it => [...acts, ...own(it)]} />
    </div>
  }
  if (item !== undefined || acts.length > 0) return <QuietAct ctx={ctx} item={item} acts={acts} />
  return UNSETTLED.has(tone) ? null : <p className="fc2-insp-calm">{'Nothing needed from you'}</p>
}

const SPECIALIST_KIND = 'specialist_rejection'

/**
 * A failing specialist review needs you: its countersign lives in `Specialist reviews`, so the block shows the served
 * sentence and leads there (never a second filled button), then any other served unit action.
 */
function ReviewsPointer({ ctx, item, acts, onReviews }: { ctx: PluginContext; item: InboxItemV2; acts: readonly ActionV2[]; onReviews: () => void }) {
  return <div className="fc2-insp-act" data-lane="needs_you" role="region" aria-label="Owner action">
    <p key="t">{item.sentence}</p>
    <button key="g" type="button" className="fc2-link" data-action="open-specialist-reviews" onClick={onReviews}>{'Go to Specialist reviews'}</button>
    {acts.length > 0 ? <Actions key="a" ctx={ctx} actions={acts} /> : null}
  </div>
}

interface UnitActionProps { ctx: PluginContext; detail: WorkstreamDetailResponse; unit: UnitDetailV2 | null; item: InboxItemV2 | undefined; onReviews: () => void }

/** The action block of a unit (its served actions) or of a workstream (whose served actions live in the Design step). */
const UnitAction = ({ ctx, detail, unit, item, onReviews }: UnitActionProps) =>
  <ActionBlock ctx={ctx} actions={unit === null ? [] : unit.actions} item={item} tone={unit === null ? detail.tone : unit.tone} onReviews={onReviews} />

/** A design awaiting approval: its decision lives in the Design step; elsewhere the block points there. */
function DesignPointer({ item, stage, go }: { item: InboxItemV2 | undefined; stage: string; go: Go }) {
  if (stage === 'design') return null
  return <div className="fc2-insp-act" data-lane="needs_you" role="region" aria-label="Owner action">
    {item === undefined ? null : <p key="t">{item.sentence}</p>}
    <button key="d" type="button" className="fc2-link" data-action="open-design" onClick={() => go({ stage: 'design' })}>{'Open the Design step'}</button>
  </div>
}

function NotHere({ title, go }: { title: string; go: Go }) {
  return <div className="fc2-calm" data-empty="not-found" role="status">
    <h3 key="h" className="fc2-calm-title">{title}</h3>
    <button key="b" type="button" className="fc2-link" data-action="back-to-work" onClick={() => go({ ws: null, unit: null, stage: null })}>{'Back to Work'}</button>
  </div>
}

function Breadcrumb({ detail, unit, go }: { detail: WorkstreamDetailResponse; unit: UnitDetailV2 | null; go: Go }) {
  return <nav className="fc2-bc" aria-label="Breadcrumb">
    <button key="w" type="button" className="fc2-link" data-action="crumb-work" onClick={() => go({ ws: null, unit: null, stage: null })}>{'Work'}</button>
    <span key="s1" aria-hidden="true">{'/'}</span>
    {unit === null
      ? <span key="t" aria-current="page">{detail.title}</span>
      : [<button key="t" type="button" className="fc2-link" data-action="crumb-ws" onClick={() => go({ unit: null, stage: null })}>{detail.title}</button>,
        <span key="s2" aria-hidden="true">{'/'}</span>, <span key="u" aria-current="page">{unit.title}</span>]}
  </nav>
}

const CLOSED_STATES: ReadonlySet<unknown> = new Set(['merged', 'closed'])

/** The served Change lifecycle word, when this gateway serves one and it is `merged` or `closed`. */
function ChangeState({ unit }: { unit: UnitDetailV2 }) {
  const state = (unit.change as { state?: unknown } | null)?.state
  return CLOSED_STATES.has(state) ? <span className="fc2-change-state">{String(state)}</span> : null
}

/** Unit header: badge (and, beside it, the served `Paused` workstream status while paused), change (and its served
 * `merged` / `closed` state), repo. Workstream header: badge, repo, audit link, `Pause` and the workstream menu. */
function Header({ ctx, detail, unit, panel }: { ctx: PluginContext; detail: WorkstreamDetailResponse; unit: UnitDetailV2 | null; panel: PausePanel }) {
  const repo = <span key="r" className="fc2-help">{detail.repo ?? 'No repository'}</span>
  return <header className="fc2-view-head fc2-insp-head">
    <h2 key="t" className="fc2-view-title">{unit?.title ?? detail.title}</h2>
    {unit === null
      ? <div key="m" className="fc2-insp-meta">
        <Badge key="b" tone={detail.tone} glyph={pausedGlyph(detail.paused)}>{detail.status_label}</Badge>
        {repo}
        <AuditLink key="a" count={detail.audit_count} workstream={detail.workstream} />
        <PauseButton key="p" ctx={ctx} detail={detail} panel={panel} />
        <WorkstreamMenu key={`menu:${detail.workstream}`} ctx={ctx} ws={detail} inWorkstreams onPause={panel.open} />
      </div>
      : <div key="m" className="fc2-insp-meta">
        <Badge key="b" tone={unit.tone ?? 'muted'}>{unit.badge}</Badge>
        {detail.paused === true ? <Badge key="p" tone={detail.tone} glyph="pause">{detail.status_label}</Badge> : null}
        <ChangeLink key="c" ctx={ctx} unit={unit} />
        <ChangeState key="cs" unit={unit} />
        {repo}
      </div>}
  </header>
}

/** Under the header: the workstream's pause block, or on a unit of a paused workstream the note leading to it. */
function PauseArea({ ctx, detail, unit, panel, go }: { ctx: PluginContext; detail: WorkstreamDetailResponse; unit: UnitDetailV2 | null; panel: PausePanel; go: Go }) {
  const taxonomy = useTaxonomy(ctx)
  if (unit === null) return <PauseBlock ctx={ctx} detail={detail} panel={panel} taxonomy={taxonomy} />
  return detail.paused === true ? <PausedNote onOpen={() => go({ unit: null, stage: null })} /> : null
}

interface ContentProps { ctx: PluginContext; detail: WorkstreamDetailResponse; route: WsRoute; go: Go }

const INVESTIGATE = 'investigate'

function UnitsSection({ detail, go, labels }: { detail: WorkstreamDetailResponse; go: Go; labels: readonly string[] }) {
  if (detail.units.length === 0) return detail.mode === INVESTIGATE ? null : <p className="fc2-help">{noUnitsCopy(detail.framing)}</p>
  return <section className="fc2-sec" aria-labelledby="fc2-units-h" data-section="units">
    <h3 key="h" id="fc2-units-h" className="fc2-sec-head">{'Units'}</h3>
    <UnitList key="l" units={detail.units} labels={labels} doneId={domId('ovdone', detail.workstream)} current={() => false} onOpen={key => go({ unit: key, stage: null })} />
  </section>
}

/** Workstream level: an investigation's report, then its units. */
function WorkstreamSections({ ctx, detail, go, labels }: { ctx: PluginContext; detail: WorkstreamDetailResponse; go: Go; labels: readonly string[] }) {
  return <>
    {detail.mode === INVESTIGATE ? <Report key="report" ctx={ctx} ws={detail.workstream} /> : null}
    <UnitsSection key="units" detail={detail} go={go} labels={labels} />
  </>
}

interface StagesProps { ctx: PluginContext; detail: WorkstreamDetailResponse; unit: UnitDetailV2 | null; go: Go; steps: readonly Step[]; stage: string
  framing: readonly FramingStepV2[]; designItem: InboxItemV2 | undefined }

/** The stepper and the selected stage panel for every unit state; a merged unit adds its recap line above. */
function Stages({ ctx, detail, unit, go, steps, stage, framing, designItem }: StagesProps) {
  return <>
    {unit !== null && unit.state === 'merged' ? <Recap key="recap" ctx={ctx} unit={unit} /> : null}
    <Stepper key="steps" steps={steps} stage={stage} go={go} />
    <StagePanel key="panel" ctx={ctx} detail={detail} unit={unit} stage={stage} title={steps.find(s => s.stage === stage)?.label ?? ''} framing={framing} designItem={designItem} />
  </>
}

/** `Specialist reviews` (when the backend serves the capability and the unit a review), History, then decisions. */
function UnitSections({ ctx, detail, unit, jump }: { ctx: PluginContext; detail: WorkstreamDetailResponse; unit: UnitDetailV2; jump: number }) {
  const served = hasCapability(useStatusQuery(ctx).status.data, 'specialist_reviewers')
  const routed = useRoute().section === 'specialist_reviews'
  const review = served ? unit.specialist_review ?? null : null
  return <>
    {review === null ? null : <SpecialistReviews key="sr" ctx={ctx} review={review} focus={jump} routed={routed} />}
    <RoundsHistory key="hist" rounds={unit.rounds} />
    <UnitDecisions key="dec" ctx={ctx} ws={detail.workstream} unit={unit} />
  </>
}

/**
 * The Define / Design steps and the design decision: a workstream whose design awaits approval keeps its decision
 * (served workstream actions) in the Design step; its item is the Design step's served need, else the workstream's.
 */
function designOf(detail: WorkstreamDetailResponse, unit: UnitDetailV2 | null, items: readonly InboxItemV2[], item: InboxItemV2 | undefined) {
  const framing = framingOf(detail)
  const design = framing.find(s => s.phase === 'design')
  const awaiting = unit === null && design?.status === 'awaiting'
  const needId = design?.need?.item_id
  const designItem = (needId === undefined ? undefined : items.find(i => i.id === needId)) ?? (awaiting ? item : undefined)
  return { framing, awaiting, designItem }
}

function InspectorContent({ ctx, detail, route, go }: ContentProps) {
  const unit = detail.units.find(u => u.key === route.unit) ?? null
  const taxonomy = useTaxonomy(ctx)
  // Counts `Go to Specialist reviews` presses: each one scrolls to and focuses the section.
  const [jump, setJump] = useState(0)
  const items = useGlobalInbox(ctx).inbox.data?.items ?? []
  const panel = usePausePanel()
  if (route.unit !== null && unit === null) return <NotHere title="That unit is not in this workstream" go={go} />
  const item = items.find(i => i.workstream === detail.workstream && i.unit_key === (unit === null ? null : unit.key))
  const { framing, awaiting, designItem } = designOf(detail, unit, items, item)
  const steps = stepsOf(framing, unit)
  const stage = selectedStage(steps, route.stage, unit === null ? undefined : unit.featured_stage)
  const onReviews = () => setJump(n => n + 1)
  return <>
    <Breadcrumb key="bc" detail={detail} unit={unit} go={go} />
    <Header key="h" ctx={ctx} detail={detail} unit={unit} panel={panel} />
    <PauseArea key="pause" ctx={ctx} detail={detail} unit={unit} panel={panel} go={go} />
    {awaiting ? <DesignPointer key="act" item={designItem} stage={stage} go={go} /> : <UnitAction key="act" ctx={ctx} detail={detail} unit={unit} item={item} onReviews={onReviews} />}
    <Stages key="stages" ctx={ctx} detail={detail} unit={unit} go={go} steps={steps} stage={stage} framing={framing} designItem={designItem} />
    {unit === null
      ? <WorkstreamSections key="ws" ctx={ctx} detail={detail} go={go} labels={unitStageLabels(taxonomy)} />
      : <UnitSections key="unit" ctx={ctx} detail={detail} unit={unit} jump={jump} />}
  </>
}

function InspectorBody({ ctx, ws, route, go }: { ctx: PluginContext; ws: string; route: WsRoute; go: Go }) {
  const { status } = useStatusQuery(ctx)
  const { query, paused } = useWorkstreamDetail(ctx, ws)
  const statusData = status.data
  // Opening the Inspector kicks the server's Merge Gate / summary refresh (throttled to once per 60 s per workstream).
  useEffect(() => { refreshWorkstream(ctx, statusData, ws) }, [ctx, statusData, ws])
  if (query.data === undefined && query.isError && parseV2Error(query.error).status === 404) return <NotHere title="That workstream is not here" go={go} />
  return <ScreenState query={query} paused={paused}>
    {detail => <InspectorContent key={`${detail.workstream}\u0000${route.unit ?? ''}`} ctx={ctx} detail={detail} route={route} go={go} />}
  </ScreenState>
}

/** The Unit Inspector for `ws`; needs `v2_workstreams` (and posts `POST /v2/refresh` only when `v2_refresh` is served). */
export function Inspector({ ctx, ws, route, go }: { ctx: PluginContext; ws: string; route: WsRoute; go: Go }) {
  const { status } = useStatusQuery(ctx)
  return <div className="fc2-inspector" data-ws={ws}>
    <CapabilityGate key="g" status={status} requires={['v2_workstreams']} surface="The Unit Inspector">
      {() => <InspectorBody ctx={ctx} ws={ws} route={route} go={go} />}
    </CapabilityGate>
  </div>
}

