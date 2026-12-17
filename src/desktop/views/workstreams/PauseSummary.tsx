// The Dashboard Workstream view's pause (#476): the pause confirmation under the header, the served pause summary (who
// and when, Still running, Held, Waiting for your decision, Already sent to the forge, the full review link, Resume)
// and the resume result until `Close`. Every list and count is served; card titles are only looked up in the cards
// the detail already serves, and an id it does not hold is counted, never printed.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'
import { openExternalUrl } from '../../api/host'
import { useStatusQuery } from '../../api/live'
import { pageHref } from '../../api/routes'
import { useEffect, useRef, useState } from '../../api/runtime'
import { taxonomyLabel } from '../../api/v2'
import { fmtAgo, plural, shortSha } from '../../pure/formatters'
import type { PauseForgeOperationV2, PauseRunningV2, ResumeResponse, TaxonomyResponse, WorkstreamDetailResponse, WorkstreamPauseV2 } from '../../types/api.generated'
import { NavLink } from '../rail/NavLink'
import { PauseConfirm, RECALL, ServedList, pauseOffered, usePauseAction, waitingSentence } from '../rail/PauseControls'
import type { PauseAnswer, PauseKind } from '../rail/PauseControls'
import { phaseName } from '../rail/SpineLanes'

const focusOn = (el: { focus?: () => void } | null | undefined) => { try { el?.focus?.() } catch { /* focus is best-effort */ } }

/** The Dashboard's open confirmation, the resume answer (until `Close` or the view is left) and the focus moves. */
export function usePausePanel() {
  const [confirm, setConfirm] = useState<PauseKind | null>(null)
  const [answer, setAnswer] = useState<ResumeResponse | null>(null)
  const [focusHead, setFocusHead] = useState(false)
  const openerRef = useRef<(() => void) | null>(null)
  const [back, setBack] = useState(0)
  // After Cancel or Escape re-renders, focus returns to the control that opened the confirmation.
  useEffect(() => { if (back > 0) openerRef.current?.() }, [back])
  return {
    confirm, answer, focusHead,
    open: (kind: PauseKind, refocus: () => void) => { openerRef.current = refocus; setAnswer(null); setConfirm(kind) },
    cancel: () => { setConfirm(null); setBack(n => n + 1) },
    done: (a: PauseAnswer) => {
      setConfirm(null)
      if (a.kind === 'resume') setAnswer(a.result)
      else setFocusHead(true)
    },
    headFocused: () => setFocusHead(false),
    closeResult: () => setAnswer(null),
  }
}

export type PausePanel = ReturnType<typeof usePausePanel>

/** Served card ids to titles, from the cards the detail already serves (Define / Design cards and every unit round). */
function cardTitles(detail: WorkstreamDetailResponse): ReadonlyMap<string, string> {
  const cards = [...(detail.framing_cards ?? []), ...detail.units.flatMap(u => (u.rounds ?? []).flatMap(r => r.cards))]
  return new Map(cards.map(c => [c.id, c.title]))
}

/** One row per served id whose title the detail holds, then the rest counted: "and 9 other cards", or "9 cards". */
function TitledRows({ ids, titles }: { ids: readonly string[]; titles: ReadonlyMap<string, string> }) {
  const known = ids.filter(id => titles.has(id))
  const rest = ids.length - known.length
  return <ul className="fc2-cards">
    {known.map(id => <li key={id} className="fc2-card" data-id={id}><span className="fc2-card-title">{titles.get(id)}</span></li>)}
    {rest > 0 ? <li key="rest" className="fc2-card"><span className="fc2-card-title">{known.length > 0 ? `and ${plural(rest, 'other card', 'other cards')}` : plural(rest, 'card', 'cards')}</span></li> : null}
  </ul>
}

const Group = ({ title, note, children }: { title: string; note?: ReactNode; children?: ReactNode }) =>
  <div className="fc2-stage-group">
    <h4 key="h" className="fc2-stage-sub">{title}</h4>
    {children}
    {note === undefined ? null : <p key="n" className="fc2-help">{note}</p>}
  </div>

const Empty = ({ children }: { children: string }) => <p className="fc2-help" data-empty="pause">{children}</p>

function RunningRow({ card }: { card: PauseRunningV2 }) {
  const ref = [card.branch, card.head_sha === null ? null : shortSha(card.head_sha)].filter(Boolean).join(' @ ')
  return <li className="fc2-card" data-id={card.card_id}>
    <span key="t" className="fc2-card-title">{card.title}</span>
    {ref === '' ? null : <code key="r" className="fc2-mono fc2-pause-ref">{ref}</code>}
  </li>
}

function SentRow({ ctx, op, titles, taxonomy }: { ctx: PluginContext; op: PauseForgeOperationV2; titles: ReadonlyMap<string, string>; taxonomy: TaxonomyResponse | undefined }) {
  const title = op.card_id === null ? undefined : titles.get(op.card_id)
  const url = op.url
  return <li className="fc2-card">
    <span key="k" className="fc2-card-status">{taxonomyLabel(taxonomy, 'decision_types', op.kind)}</span>
    {title === undefined ? null : <span key="t" className="fc2-card-title">{title}</span>}
    {op.head_sha === null ? null : <code key="s" className="fc2-mono">{shortSha(op.head_sha)}</code>}
    {url === null ? null : <span key="f" className="fc2-pause-ref">
      <button type="button" className="fc2-link" data-action="open-forge" onClick={() => openExternalUrl(ctx, url)}>{'Open on the forge'}</button>
    </span>}
  </li>
}

interface GroupsProps { ctx: PluginContext; pause: WorkstreamPauseV2; titles: ReadonlyMap<string, string>; taxonomy: TaxonomyResponse | undefined }

/** One of the four pause groups: `<label> · n` with its rows and note, or its empty sentence (always shown). */
function PauseGroup({ label, count, note, empty, children }: { label: string; count: number; note: string; empty: string; children: ReactNode }) {
  return <Group title={`${label} \u00b7 ${count}`} note={count > 0 ? note : undefined}>{count > 0 ? children : <Empty>{empty}</Empty>}</Group>
}

/** Owner decisions still open: a served count (null when it could not be read), listed in Needs you. */
function Waiting({ pending }: { pending: number | null }) {
  if (pending === 0) return <PauseGroup label="Waiting for your decision" count={0} note="" empty="Nothing is waiting for you.">{null}</PauseGroup>
  return <Group title={pending === null ? 'Waiting for your decision' : `Waiting for your decision \u00b7 ${pending}`}
    note="You can still approve a design, countersign or add a note; that starts nothing. Publishing and landing are refused while paused.">
    <p>{pending === 1 ? 'It is listed in Needs you.' : 'They are listed in Needs you.'}</p>
  </Group>
}

/** The four groups, always present, in the served order; an empty one says so. */
function PauseGroups({ ctx, pause, titles, taxonomy }: GroupsProps) {
  return <div className="fc2-pause-groups">
    <PauseGroup key="r" label="Still running" count={pause.running.length} note="Not stopped. Each one finishes on its own and keeps its commit." empty="Nothing is running.">
      <ul className="fc2-cards">{pause.running.map(c => <RunningRow key={c.card_id} card={c} />)}</ul>
    </PauseGroup>
    <PauseGroup key="h" label="Held" count={pause.held.length} note="Starts when you resume, if it still applies." empty="Nothing is held.">
      <TitledRows ids={pause.held} titles={titles} />
    </PauseGroup>
    <Waiting key="w" pending={pause.pending_decisions} />
    <PauseGroup key="f" label="Already sent to the forge" count={pause.forge_operations.length} note={RECALL} empty="Nothing was sent to the forge before the pause.">
      <ul className="fc2-cards">{pause.forge_operations.map((op, i) => <SentRow key={String(i)} ctx={ctx} op={op} titles={titles} taxonomy={taxonomy} />)}</ul>
    </PauseGroup>
  </div>
}

interface SummaryProps { ctx: PluginContext; detail: WorkstreamDetailResponse; pause: WorkstreamPauseV2; panel: PausePanel; offered: PauseKind | null; taxonomy: TaxonomyResponse | undefined }

/** The served pause summary; `Resume` (when offered) opens its confirmation inside, and hides while it is open. */
function Summary({ ctx, detail, pause, panel, offered, taxonomy }: SummaryProps) {
  const resume = usePauseAction(ctx, detail.workstream, 'resume')
  const head = useRef<HTMLHeadingElement | null>(null)
  const button = useRef<HTMLButtonElement | null>(null)
  useEffect(() => { if (panel.focusHead) { focusOn(head.current); panel.headFocused() } })
  const who = [pause.actor, fmtAgo(new Date(pause.paused_at_ms).toISOString())].filter(Boolean).join(' \u00b7 ')
  return <section className="fc2-pause" data-state="paused" aria-labelledby="fc2-pause-h">
    <div key="h" className="fc2-pause-head">
      <h3 key="t" id="fc2-pause-h" ref={head} tabIndex={-1} className="fc2-stage-title">{'Paused'}</h3>
      {who === '' ? null : <span key="w" className="fc2-help">{who}</span>}
      {offered === 'resume' && panel.confirm !== 'resume'
        ? <button key="r" ref={button} type="button" className="fc2-btn fc2-btn--sm" data-action="resume" onClick={() => panel.open('resume', () => focusOn(button.current))}>{'Resume'}</button> : null}
    </div>
    {panel.confirm === 'resume' ? <PauseConfirm key="c" action={resume} title={detail.title} eligible={offered === 'resume'} onDone={panel.done} onCancel={panel.cancel} /> : null}
    <p key="s">{'No new card starts, and Factonio publishes and lands nothing, until you resume.'}</p>
    <PauseGroups key="g" ctx={ctx} pause={pause} titles={cardTitles(detail)} taxonomy={taxonomy} />
    <div key="f" className="fc2-pause-foot"><NavLink href={pause.review_href}>{'Open the full review'}</NavLink></div>
  </section>
}

interface ResultProps { detail: WorkstreamDetailResponse; r: ResumeResponse; taxonomy: TaxonomyResponse | undefined; onClose: () => void }

function ResumeGroups({ detail, r, taxonomy }: Omit<ResultProps, 'onClose'>) {
  const titles = cardTitles(detail)
  const groups = [
    r.released.length > 0 ? <Group key="r" title={`Released \u00b7 ${r.released.length}`} note="Held during the pause; starting now."><TitledRows ids={r.released} titles={titles} /></Group> : null,
    r.unblocked.length > 0 ? <Group key="u" title={`Unblocked \u00b7 ${r.unblocked.length}`} note="Stopped by the pause; ready to run again."><TitledRows ids={r.unblocked} titles={titles} /></Group> : null,
    r.invalidated.length > 0 ? <Group key="o" title={`Out of date \u00b7 ${r.invalidated.length}`}>
      <ul className="fc2-cards">{r.invalidated.map(i => <li key={i.card_id} className="fc2-card" data-id={i.card_id}>
        {titles.has(i.card_id) ? <span key="t" className="fc2-card-title">{titles.get(i.card_id)}</span> : null}
        <span key="r" className="fc2-pause-reason">{i.reason}</span>
      </li>)}</ul></Group> : null,
    r.started.length > 0 ? <Group key="s" title={`Started \u00b7 ${r.started.length}`} note="Verification for the current branch head.">
      <ul className="fc2-cards">{r.started.map(s => <li key={s.card_id} className="fc2-card" data-id={s.card_id}><span className="fc2-card-title">{phaseName(taxonomy ?? null, s.phase)}</span></li>)}</ul></Group> : null,
  ].filter(g => g !== null)
  return groups.length > 0 ? <div className="fc2-pause-groups">{groups}</div> : <p>{'Nothing was held, so nothing was released.'}</p>
}

/** The resume result: what the server released, unblocked, did not run and started, its next steps and warnings. */
function ResumeResult({ detail, r, taxonomy, onClose }: ResultProps) {
  return <section className="fc2-pause" data-state="resumed" role="status" aria-labelledby="fc2-resumed-h">
    <div key="h" className="fc2-pause-head">
      <h3 key="t" id="fc2-resumed-h" className="fc2-stage-title">{'Resumed'}</h3>
      <button key="x" type="button" className="fc2-btn fc2-btn--sm" data-action="close-result" onClick={onClose}>{'Close'}</button>
    </div>
    {r.already_resumed
      ? <p key="l">{'This workstream was already resumed. Nothing else was started.'}</p>
      : [<p key="l">{['No approval was given.', waitingSentence(r.pending_decisions)].filter(Boolean).join(' ')}</p>,
        <ResumeGroups key="g" detail={detail} r={r} taxonomy={taxonomy} />,
        <ServedList key="n" label="Next steps" items={r.next_steps} />,
        <ServedList key="w" label="Warnings" items={r.warnings} />]}
    <div key="f" className="fc2-pause-foot"><NavLink href={pageHref({ tab: 'ledger', workstream: detail.workstream })}>{'All in Ledger'}</NavLink></div>
  </section>
}

/** The header's quiet `Pause` (only while Pause is offered and no confirmation is open). */
export function PauseButton({ ctx, detail, panel }: { ctx: PluginContext; detail: WorkstreamDetailResponse; panel: PausePanel }) {
  const button = useRef<HTMLButtonElement | null>(null)
  if (pauseOffered(detail.paused, useStatusQuery(ctx).status.data) !== 'pause' || panel.confirm !== null) return null
  return <button ref={button} type="button" className="fc2-btn fc2-btn--sm" data-action="pause" onClick={() => panel.open('pause', () => focusOn(button.current))}>{'Pause'}</button>
}

function PauseConfirmBox({ ctx, detail, panel, offered }: { ctx: PluginContext; detail: WorkstreamDetailResponse; panel: PausePanel; offered: PauseKind | null }) {
  const pause = usePauseAction(ctx, detail.workstream, 'pause')
  return <div className="fc2-pause" data-state="confirm">
    <PauseConfirm action={pause} title={detail.title} eligible={offered === 'pause'} onDone={panel.done} onCancel={panel.cancel} />
  </div>
}

/** Under the Workstream header: the pause confirmation, the served pause summary, then any resume result. */
export function PauseBlock({ ctx, detail, panel, taxonomy }: { ctx: PluginContext; detail: WorkstreamDetailResponse; panel: PausePanel; taxonomy: TaxonomyResponse | undefined }) {
  const offered = pauseOffered(detail.paused, useStatusQuery(ctx).status.data)
  const pause = detail.paused === true ? detail.pause : null
  return <>
    {panel.confirm === 'pause' ? <PauseConfirmBox key="c" ctx={ctx} detail={detail} panel={panel} offered={offered} /> : null}
    {pause === null ? null : <Summary key="s" ctx={ctx} detail={detail} pause={pause} panel={panel} offered={offered} taxonomy={taxonomy} />}
    {panel.answer === null ? null : <ResumeResult key="r" detail={detail} r={panel.answer} taxonomy={taxonomy} onClose={panel.closeResult} />}
  </>
}

/** A unit of a paused workstream: one line under its header leading to the pause summary. */
export function PausedNote({ onOpen }: { onOpen: () => void }) {
  return <p className="fc2-note" data-note="paused" role="status">
    {'This workstream is paused. Factonio publishes and lands nothing until you resume it.'}
    <button key="l" type="button" className="fc2-link" data-action="open-pause" onClick={onOpen}>{'Open the pause summary'}</button>
  </p>
}
