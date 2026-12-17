import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent } from 'react'
import { isStaleState, refreshStale } from '../../api/actions'
import { usePendingLocks, useRefusals } from '../../api/locks'
import { inspectorHref } from '../../api/routes'
import { host, useEffect, useQueryClient, useRef, useState } from '../../api/runtime'
import { useStatusQuery } from '../../api/live'
import { V2_KEY, hasCapability, parseV2Error } from '../../api/v2'
import { framingStepView, legacyFramingStatus } from '../../components/Spine'
import { plural } from '../../pure/formatters'
import { PAUSE_COPY, PauseConfirm, PauseOutcome, pauseOffered, usePauseAction } from './PauseControls'
import type { PauseActionState, PauseAnswer, PauseKind } from './PauseControls'
import type { FramingV2, WorkstreamDetailResponse, WorkstreamSummaryV2 } from '../../types/api.generated'

/** A summary (list, rail) or detail (Inspector) workstream; the menu reads only its id and title. */
export type WorkstreamRef = Pick<WorkstreamSummaryV2 | WorkstreamDetailResponse, 'workstream' | 'title'>

/** The zero-unit copy: units only appear after design approval while that approval is awaited (served framing). */
export const noUnitsCopy = (framing: FramingV2): string =>
  framing.design === 'awaiting' ? 'Units appear when the design is approved.' : 'No delivery units yet.'

/** The two confirmed workstream actions: `POST /workstreams/{ws}/archive` and `POST /workstreams/{ws}/done`. */
type WsAction = 'archive' | 'done'
type MenuState = 'closed' | 'open' | WsAction | PauseKind

const COPY: Readonly<Record<WsAction, { label: string; busy: string; ok: string; consequence: string }>> = {
  archive: { label: 'Archive', busy: 'Archiving\u2026', ok: 'Workstream archived',
    consequence: 'Archive this workstream? Its cards leave the board; Changes and branches are untouched.' },
  done: { label: 'Mark Done', busy: 'Marking Done\u2026', ok: 'Workstream marked Done',
    consequence: 'Mark this workstream Done? It leaves Active. A new unit reopens it.' },
}

const MENU_ICON = <svg className="fc2-g" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><circle cx={3} cy={8} r={1.4} /><circle cx={8} cy={8} r={1.4} /><circle cx={13} cy={8} r={1.4} /></svg>

const PATHS: Readonly<Record<WsAction, (ws: string) => string>> = {
  archive: ws => `/workstreams/${ws}/archive`,
  done: ws => `/workstreams/${ws}/done`,
}
const actionPath = (workstream: string, kind: WsAction) => PATHS[kind](encodeURIComponent(workstream))

/** The owner `POST /workstreams/{ws}/<kind>` (explicit confirmation), single-flight per workstream; the server's
 * refusal (a running card, an open Change) is kept per workstream, outside the row, for the inline confirmation until
 * dismissed: the refetch a `409` triggers may remount the row. */
function useWsAction(ctx: PluginContext, workstream: string, kind: WsAction) {
  const client = useQueryClient()
  const locks = usePendingLocks(ctx, kind)
  const refusals = useRefusals(ctx, kind)
  const setError = (message: string | null) => refusals.set(workstream, message)
  const run = async (): Promise<boolean> => {
    if (!locks.claim(workstream)) return false
    setError(null)
    try {
      await ctx.rest(actionPath(workstream, kind), { method: 'POST', body: { confirmed: true } })
      host.notify({ kind: 'success', message: COPY[kind].ok })
      client.invalidateQueries({ queryKey: V2_KEY }).catch(() => undefined)
      return true
    } catch (err) {
      const error = parseV2Error(err)
      setError(error.message)
      if (isStaleState(error)) refreshStale(client, error.message)
      return false
    } finally {
      locks.release(workstream)
    }
  }
  return { kind, busy: locks.has(workstream), error: refusals.get(workstream), run, reset: () => setError(null) }
}

type WsActionState = ReturnType<typeof useWsAction>

interface ConfirmProps { action: WsActionState; ws: WorkstreamRef; onDone: () => void; onCancel?: () => void; eligible?: boolean }

/** The inline confirmation; once the action is no longer `eligible` (a refresh served `done`), only a kept refusal
 * and Cancel remain, so it cannot post again. */
function ActionConfirm({ action, ws, onDone, onCancel = onDone, eligible = true }: ConfirmProps) {
  const copy = COPY[action.kind]
  const confirm = async () => { if (await action.run()) onDone() }
  return <div className="fc2-confirm fc2-rws-confirm" role="group" aria-label={`${copy.label} ${ws.title}`}>
    {eligible ? <p key="c" className="fc2-act-consequence">{copy.consequence}</p> : null}
    <div key="row" className="fc2-act-row">
      {eligible ? <button key="ok" type="button" className="fc2-btn fc2-btn--sm fc2-btn--pri" data-action={`confirm-${action.kind}`} disabled={action.busy} onClick={() => { void confirm() }}>{action.busy ? copy.busy : copy.label}</button> : null}
      <button key="no" type="button" className="fc2-btn fc2-btn--sm" data-action={`cancel-${action.kind}`} onClick={() => { action.reset(); onCancel() }}>{'Cancel'}</button>
    </div>
    {action.error ? <p key="e" className="fc2-err" role="alert">{action.error}</p> : null}
  </div>
}

type MenuProps = { ctx: PluginContext; ws: WorkstreamRef & { status: string; mode?: string | null; paused?: boolean | null }; inWorkstreams?: boolean
  /** The Dashboard header: Pause / Resume open its own confirmation (under the header, in the summary); `refocus`
   * returns focus to this menu's button when that confirmation is cancelled. */
  onPause?: (kind: PauseKind, refocus: () => void) => void }

/** Per-workstream overflow menu: `Open in page ↗` and, for an investigation (served `mode`), `Open report ↗` (unless
 * `inWorkstreams`: already there), `Mark Done` (served status not `done` and `/status` advertises `workstream_done`),
 * `Pause` or `Resume` (by served `paused`, see `pauseOffered`) and Archive, each with an inline confirmation; a pause
 * or resume then shows its outcome in place until `Close`.
 * Keyed by workstream so an open confirmation or error never survives a switch to another workstream. */
export const WorkstreamMenu = (p: MenuProps) => <Menu key={p.ws.workstream} {...p} />

type ItemState = Pick<WsActionState | PauseActionState, 'kind' | 'busy' | 'reset'>
const LABELS: Readonly<Record<WsAction | PauseKind, { label: string; busy: string }>> = { ...COPY, ...PAUSE_COPY }

/** One confirmed action's menu item (its busy word while its request is in flight). */
function ActionItem({ action, onPick }: { action: ItemState; onPick: () => void }) {
  const copy = LABELS[action.kind]
  return <button type="button" role="menuitem" className="fc2-rws-menu-item" data-action={`ws-${action.kind}`}
    disabled={action.busy} onClick={() => { if (action.busy) return; action.reset(); onPick() }}>{action.busy ? copy.busy : copy.label}</button>
}

interface ListProps { ws: MenuProps['ws']; inWorkstreams: boolean; actions: readonly ItemState[]; onOpen: () => void; onPick: (kind: WsAction | PauseKind) => void }

/** The open menu: the page links, then each confirmed action offered. */
function MenuList({ ws, inWorkstreams, actions, onOpen, onPick }: ListProps) {
  const link = (key: string, action: string, label: string) => <button key={key} type="button" role="menuitem" className="fc2-rws-menu-item" data-action={action} onClick={onOpen}>
    {label}
    <span key="a" className="fc2-nav-arrow" aria-hidden="true">{'\u2197'}</span>
  </button>
  return <div className="fc2-rws-menu" role="menu" aria-label={`Actions for ${ws.title}`}>
    {inWorkstreams ? null : link('o', 'ws-open', 'Open in page')}
    {inWorkstreams || ws.mode !== 'investigate' ? null : link('r', 'ws-report', 'Open report')}
    {actions.map(a => <ActionItem key={a.kind} action={a} onPick={() => onPick(a.kind)} />)}
  </div>
}

const isPause = (a: WsActionState | PauseActionState): a is PauseActionState => a.kind === 'pause' || a.kind === 'resume'

/** Every action of the menu: the offered ones in menu order (Mark Done, Pause or Resume, Archive), and the ones whose
 * confirmation opens inline here (not Pause / Resume when the Dashboard hosts their confirmation). */
function useMenuActions(ctx: PluginContext, ws: MenuProps['ws'], dashboard: boolean) {
  const archive = useWsAction(ctx, ws.workstream, 'archive')
  const done = useWsAction(ctx, ws.workstream, 'done')
  const pause = usePauseAction(ctx, ws.workstream, 'pause')
  const resume = usePauseAction(ctx, ws.workstream, 'resume')
  const status = useStatusQuery(ctx).status.data
  const kind = pauseOffered(ws.paused, status)
  const offered: (WsActionState | PauseActionState)[] = [
    ...(ws.status !== 'done' && hasCapability(status, 'workstream_done') ? [done] : []),
    ...(kind === null ? [] : [kind === 'pause' ? pause : resume]),
    archive,
  ]
  const inline: (WsActionState | PauseActionState)[] = dashboard ? [done, archive] : [done, pause, resume, archive]
  return { offered, inline }
}

const Outcome = ({ answer, workstream, onClose }: { answer: PauseAnswer | null; workstream: string; onClose: () => void }) =>
  (answer === null ? null : <PauseOutcome answer={answer} workstream={workstream} onClose={onClose} />)

interface InlineProps { action: WsActionState | PauseActionState; ws: WorkstreamRef; eligible: boolean; onAnswer: (a: PauseAnswer) => void; onDone: () => void; onCancel: () => void }

/** The inline confirmation of the picked (or refused) action: a pause / resume answer goes to `onAnswer`. */
const Confirm = ({ action, ws, eligible, onAnswer, onDone, onCancel }: InlineProps) => (isPause(action)
  ? <PauseConfirm action={action} title={ws.title} eligible={eligible} onDone={onAnswer} onCancel={onCancel} />
  : <ActionConfirm action={action} ws={ws} onDone={onDone} onCancel={onCancel} eligible={eligible} />)

function Menu({ ctx, ws, inWorkstreams = false, onPause }: MenuProps) {
  const [menu, setMenu] = useState<MenuState>('closed')
  const [outcome, setOutcome] = useState<PauseAnswer | null>(null)
  const { offered, inline } = useMenuActions(ctx, ws, onPause !== undefined)
  const button = useRef<HTMLButtonElement | null>(null)
  const menuRef = useRef<MenuState>(menu)
  useEffect(() => { menuRef.current = menu })
  const refocus = () => { try { button.current?.focus() } catch { /* focus is best-effort */ } }
  const close = () => { setMenu('closed'); refocus() }
  // A request settling after its confirmation was dismissed (Cancel, then another action) leaves the menu as it is.
  const closeFrom = (kind: MenuState) => () => { if (menuRef.current === kind) close() }
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key !== 'Escape') return
    e.preventDefault()
    close()
  }
  const open = () => {
    setMenu('closed')
    host.navigate(inspectorHref(ws.workstream))
  }
  const pick = (kind: WsAction | PauseKind) => {
    setOutcome(null)
    if (onPause !== undefined && (kind === 'pause' || kind === 'resume')) { setMenu('closed'); onPause(kind, refocus) } else setMenu(kind)
  }
  const onAnswer = (answer: PauseAnswer) => { closeFrom(answer.kind)(); setOutcome(answer) }
  // A kept refusal reopens its confirmation in a remounted row until dismissed, even once its action is no longer offered.
  const shown = (a: WsActionState | PauseActionState) => offered.includes(a) || a.error !== null
  const confirming = inline.find(a => a.kind === menu && shown(a)) ?? (menu === 'closed' ? inline.find(a => a.error !== null) ?? null : null)
  const below = confirming === null
    ? <Outcome key="o" answer={outcome} workstream={ws.workstream} onClose={() => setOutcome(null)} />
    : <Confirm key={`c-${confirming.kind}`} action={confirming} ws={ws} eligible={offered.includes(confirming)} onAnswer={onAnswer} onDone={closeFrom(confirming.kind)} onCancel={close} />
  return <div className="fc2-rws-menu-wrap" onKeyDown={onKeyDown}>
    <button key="b" ref={button} type="button" className="fc2-btn fc2-btn--sm fc2-btn--ghost fc2-rws-menu-btn" data-action="ws-menu" aria-haspopup="menu"
      aria-expanded={menu === 'open' ? 'true' : 'false'} aria-label={`Actions for ${ws.title}`} onClick={() => setMenu(m => (m === 'open' ? 'closed' : 'open'))}>
      {MENU_ICON}
    </button>
    {menu === 'open' ? <MenuList key="m" ws={ws} inWorkstreams={inWorkstreams} actions={offered} onOpen={open} onPick={pick} /> : null}
    {below}
  </div>
}

type ArchiveProps = { ctx: PluginContext; ws: WorkstreamRef }

/** A quiet "Archive workstream…" (expanded Inbox items) opening the same inline confirmation as the menu, keyed by workstream. */
export const ArchiveWorkstream = (p: ArchiveProps) => <ArchiveLink key={p.ws.workstream} {...p} />

function ArchiveLink({ ctx, ws }: ArchiveProps) {
  const [confirming, setConfirming] = useState(false)
  const archive = useWsAction(ctx, ws.workstream, 'archive')
  if (confirming || archive.error !== null) return <ActionConfirm action={archive} ws={ws} onDone={() => setConfirming(false)} />
  return <button type="button" className="fc2-link" data-action="ws-archive" disabled={archive.busy} onClick={() => { archive.reset(); setConfirming(true) }}>{'Archive workstream…'}</button>
}

/** "Define · done → Design · awaiting your approval → 3 units": an older gateway's served framing codes, oldest first. */
export function FramingLine({ ws }: { ws: WorkstreamSummaryV2 }) {
  const steps: string[] = []
  const word = (code: string) => framingStepView(legacyFramingStatus(code)).word
  if (ws.framing.define !== null) steps.push(`Define · ${word(ws.framing.define)}`)
  if (ws.framing.design !== null) steps.push(`Design · ${word(ws.framing.design)}`)
  const units = ws.planned_units ?? ws.units.length
  if (units > 0) steps.push(plural(units, 'unit', 'units'))
  return <ol className="fc2-frame" aria-label="Stages, oldest to newest">
    {steps.map(s => <li key={s}>{s}</li>)}
  </ol>
}
