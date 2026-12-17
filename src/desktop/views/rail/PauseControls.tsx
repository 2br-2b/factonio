// Pause and Resume of one workstream (#476): the owner `POST /workstreams/{ws}/pause` and `/resume` with the archive
// pending-lock pattern, the inline confirmation and the sidebar / Work list outcome box. Every word, count and list is
// served (`PauseResponse`, `ResumeResponse`); the client decides nothing about what is held, eligible or paused.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent, ReactNode } from 'react'
import { isStaleState, refreshStale } from '../../api/actions'
import { usePendingLocks, useRefusals } from '../../api/locks'
import { inspectorHref, pageHref } from '../../api/routes'
import { useEffect, useQueryClient, useRef } from '../../api/runtime'
import { V2_KEY, hasCapability, parseV2Error } from '../../api/v2'
import { KeyValue } from '../../components/KeyValue'
import type { PauseResponse, ResumeResponse, StatusResponse } from '../../types/api.generated'
import { NavLink } from './NavLink'

export type PauseKind = 'pause' | 'resume'
export type PauseAnswer = { readonly kind: 'pause'; readonly result: PauseResponse } | { readonly kind: 'resume'; readonly result: ResumeResponse }

export const PAUSE_COPY: Readonly<Record<PauseKind, { label: string; busy: string; consequence: string }>> = {
  pause: { label: 'Pause', busy: 'Pausing\u2026',
    consequence: 'Pause this workstream? No new card starts, and Factonio publishes and lands nothing, until you resume. A card that is already running is not stopped: it finishes and keeps its commit.' },
  resume: { label: 'Resume', busy: 'Resuming\u2026',
    consequence: 'Resume this workstream? Factonio first checks the current branches, cards and approvals. Held cards that still apply are released. A check held for a commit that is no longer the branch head is not run. Resuming approves nothing.' },
}

const PATHS: Readonly<Record<PauseKind, (ws: string) => string>> = {
  pause: ws => `/workstreams/${ws}/pause`,
  resume: ws => `/workstreams/${ws}/resume`,
}

export const RECALL = 'Factonio cannot recall what was already sent.'

/** The one control a workstream offers by its served `paused`: Resume (true), Pause (false), neither while its state is
 * unknown (`null`) or `/status` does not advertise both `workstream_pause` and `workstream_resume`. */
export function pauseOffered(paused: boolean | null | undefined, status: Pick<StatusResponse, 'capabilities'> | null | undefined): PauseKind | null {
  if (!hasCapability(status, 'workstream_pause') || !hasCapability(status, 'workstream_resume')) return null
  if (paused === true) return 'resume'
  return paused === false ? 'pause' : null
}

/** "2 decisions are still waiting in Needs you." for a served count above zero. */
export function waitingSentence(pending: number | null): string | null {
  if (pending === null || pending <= 0) return null
  return `${pending === 1 ? '1 decision is' : `${pending} decisions are`} still waiting in Needs you.`
}

/** The owner pause or resume of `workstream` (`{confirmed: true}`), single-flight per workstream across every surface.
 * On `200` it stays in flight until the `/v2` refetch settles (success or failure), so no surface offers the old
 * action in between; no toast, the outcome is the confirmation. A refusal is kept per workstream until dismissed. */
export function usePauseAction(ctx: PluginContext, workstream: string, kind: PauseKind) {
  const client = useQueryClient()
  const locks = usePendingLocks(ctx, kind)
  const refusals = useRefusals(ctx, kind)
  const run = async (): Promise<PauseAnswer | null> => {
    if (!locks.claim(workstream)) return null
    refusals.set(workstream, null)
    try {
      const result = await ctx.rest<PauseResponse & ResumeResponse>(PATHS[kind](encodeURIComponent(workstream)), { method: 'POST', body: { confirmed: true } })
      await client.invalidateQueries({ queryKey: V2_KEY }).catch(() => undefined)
      return kind === 'pause' ? { kind: 'pause', result } : { kind: 'resume', result }
    } catch (err) {
      const error = parseV2Error(err)
      refusals.set(workstream, error.message)
      if (isStaleState(error)) refreshStale(client, error.message)
      return null
    } finally {
      locks.release(workstream)
    }
  }
  return { kind, busy: locks.has(workstream), error: refusals.get(workstream), run, reset: () => refusals.set(workstream, null) }
}

export type PauseActionState = ReturnType<typeof usePauseAction>

interface ConfirmProps { action: PauseActionState; title: string; eligible?: boolean; onDone: (answer: PauseAnswer) => void; onCancel: () => void }

/** The confirmation: focus moves to its confirm button; while in flight both buttons are disabled and Escape is
 * ignored. Once the action is no longer offered (`eligible`), only a kept refusal and Cancel remain. */
export function PauseConfirm({ action, title, eligible = true, onDone, onCancel }: ConfirmProps) {
  const copy = PAUSE_COPY[action.kind]
  const ok = useRef<HTMLButtonElement | null>(null)
  useEffect(() => { try { ok.current?.focus() } catch { /* focus is best-effort */ } }, [])
  const confirm = async () => { const answer = await action.run(); if (answer !== null) onDone(answer) }
  const cancel = () => { action.reset(); onCancel() }
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key !== 'Escape') return
    e.preventDefault()
    e.stopPropagation()
    if (!action.busy) cancel()
  }
  return <div className="fc2-act fc2-confirm fc2-rws-confirm" role="group" aria-label={`${copy.label} ${title}`} onKeyDown={onKeyDown}>
    {eligible ? <p key="c" className="fc2-act-consequence">{copy.consequence}</p> : null}
    <div key="row" className="fc2-act-row">
      {eligible ? <button key="ok" ref={ok} type="button" className="fc2-btn fc2-btn--sm fc2-btn--pri" data-action={`confirm-${action.kind}`} disabled={action.busy}
        aria-busy={action.busy ? 'true' : 'false'} onClick={() => { void confirm() }}>{action.busy ? copy.busy : copy.label}</button> : null}
      <button key="no" type="button" className="fc2-btn fc2-btn--sm" data-action={`cancel-${action.kind}`} disabled={action.busy} onClick={cancel}>{'Cancel'}</button>
    </div>
    {action.error ? <p key="e" className="fc2-err" role="alert">{action.error}</p> : null}
  </div>
}

/** A served list under its label (out-of-date reasons, next steps, warnings); nothing when empty. */
export function ServedList({ label, items }: { label: string; items: readonly string[] }) {
  if (items.length === 0) return null
  return <>
    <p key="l" className="fc2-act-reason">{label}</p>
    <ul key="u" className="fc2-pause-list">{items.map((s, i) => <li key={String(i)}>{s}</li>)}</ul>
  </>
}

function PausedLines({ r }: { r: PauseResponse }) {
  return <>
    <p key="s" className="fc2-act-consequence">{r.already_paused ? 'Already paused. Nothing changed.' : 'Paused. No new card starts until you resume.'}</p>
    <KeyValue key="kv" rows={[['Still running', r.running.length], ['Held', r.held.length], ['Waiting for your decision', r.pending_decisions ?? '\u2014'],
      ['Already sent to the forge', r.forge_operations.length]]} />
    {r.forge_operations.length > 0 ? <p key="r" className="fc2-act-reason">{RECALL}</p> : null}
  </>
}

function ResumedLines({ r }: { r: ResumeResponse }) {
  if (r.already_resumed) return <p className="fc2-act-consequence">{'Already resumed. Nothing else was started.'}</p>
  const counts: [string, number][] = [['Released', r.released.length], ['Unblocked', r.unblocked.length], ['Out of date', r.invalidated.length], ['Started', r.started.length]]
  const shown = counts.filter(([, n]) => n > 0)
  return <>
    <p key="s" className="fc2-act-consequence">{['Resumed. No approval was given.', waitingSentence(r.pending_decisions)].filter(Boolean).join(' ')}</p>
    {shown.length > 0 ? <KeyValue key="kv" rows={shown} /> : <p key="kv" className="fc2-act-reason">{'Nothing was held, so nothing was released.'}</p>}
    <ServedList key="o" label="Out of date, so not run" items={r.invalidated.map(i => i.reason)} />
    <ServedList key="n" label="Next steps" items={r.next_steps} />
    <ServedList key="w" label="Warnings" items={r.warnings} />
  </>
}

/** The sidebar and Work list outcome of a pause (four served counts, `Open in page ↗`) or a resume (served counts and
 * lists, `All in Ledger ↗`), until `Close`. */
export function PauseOutcome({ answer, workstream, onClose }: { answer: PauseAnswer; workstream: string; onClose: () => void }) {
  const link: ReactNode = answer.kind === 'pause'
    ? <NavLink key="l" href={inspectorHref(workstream)}>{'Open in page'}</NavLink>
    : <NavLink key="l" href={pageHref({ tab: 'ledger', workstream })}>{'All in Ledger'}</NavLink>
  return <div className="fc2-act fc2-confirm fc2-rws-confirm" role="status" data-outcome={answer.kind}>
    {answer.kind === 'pause' ? <PausedLines key="b" r={answer.result} /> : <ResumedLines key="b" r={answer.result} />}
    <div key="row" className="fc2-act-row">
      {link}
      <button key="x" type="button" className="fc2-btn fc2-btn--sm" data-action="close-outcome" onClick={onClose}>{'Close'}</button>
    </div>
  </div>
}
