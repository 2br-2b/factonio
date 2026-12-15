// The lazy half of the intervention card: `GET /v2/inbox/{item_id}` read only while the card is shown (an item opened
// or selected), with its loading, error (cached content kept), closed-item and capability-missing states, then one
// closed disclosure per kind of supporting material and `Technical details` last.
import type { PluginContext, UseQueryResult } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'
import { useStatusQuery, useV2Query } from '../../api/live'
import { useEffect, useState } from '../../api/runtime'
import { getInboxItem, hasCapability, parseV2Error, v2Key } from '../../api/v2'
import type { V2ClientError } from '../../api/v2'
import { CHEVRON } from '../../components/Disclosure'
import { KeyValue } from '../../components/KeyValue'
import { marked } from '../../components/Marked'
import { PAUSED_NOTE } from '../../components/ScreenState'
import type { InboxItemV2, InterventionCommentV2, InterventionDetailResponse, InterventionMessageV2, InterventionPriorV2 } from '../../types/api.generated'
import { Tone, createdAgo } from './text'

/** Which page of earlier blocks (`prior_before`) and of one block's decisions (`decisions_before`) is shown. */
interface Cursor { readonly prior: string | null; readonly decisions: string | null }
const FIRST: Cursor = { prior: null, decisions: null }

/** A failed refresh, shown in place (`retry`: read again). */
export interface DetailError { readonly message: string; readonly retry: () => void }

/** `unkeyed`: a detail was read but cannot be matched to the listed request (`reconcile`), so none is shown. */
export type DetailState =
  | { readonly state: 'off' | 'loading' | 'closed' | 'unkeyed' }
  | { readonly state: 'error' } & DetailError
  /** `at`: when `data` was read; `error`: its last refresh failed (`data` is the last good read); `stale`: paused feed. */
  | { readonly state: 'ready'; readonly data: InterventionDetailResponse; readonly at: number; readonly error: DetailError | null; readonly stale: boolean; readonly cursor: Cursor; readonly page: (c: Cursor) => void }

interface Good { readonly key: string; readonly data: InterventionDetailResponse; readonly at: number }

/**
 * The detail of `item`, read only when the backend advertises `v2_interventions` and serves `intervention` (an older
 * backend: `off`, never a request). A `404` means the item closed since the list was read (a `405`: no detail route,
 * `off`); a `422` on a later page means the history moved, so the reader restarts from the first page. The last good
 * read of the shown page stays readable while a refresh loads or fails, even when the host dropped its cached data.
 * `busy`: a read is in flight.
 */
export function useInterventionDetail(ctx: PluginContext, item: InboxItemV2): { detail: DetailState; busy: boolean } {
  const { status } = useStatusQuery(ctx)
  const [cursor, setCursor] = useState<Cursor>(FIRST)
  const enabled = hasCapability(status.data, 'v2_interventions') && item.intervention != null
  const queryKey = v2Key('inbox', 'item', item.id, cursor.prior ?? '', cursor.decisions ?? '')
  const { query, paused } = useV2Query<InterventionDetailResponse>(ctx, {
    queryKey,
    queryFn: () => getInboxItem(ctx, item.id, { prior_before: cursor.prior, decisions_before: cursor.decisions }),
    enabled,
  })
  const kept = useLastGood(JSON.stringify(queryKey), query)
  const failed = enabled && query.isError ? parseV2Error(query.error) : null
  const restart = failed?.status === 422 && cursor !== FIRST
  useEffect(() => { if (restart) setCursor(FIRST) }, [restart])
  if (!enabled) return { detail: { state: 'off' }, busy: false }
  return { detail: detailState(query, failed, { kept, cursor, page: setCursor, paused }), busy: query.isFetching === true || query.isLoading === true }
}

/** The query's data with when it was read, else the last good read under the same `key` (a host that drops cached
 * data on invalidation still shows it while the refresh loads or fails). */
function useLastGood(key: string, query: UseQueryResult<InterventionDetailResponse>): Good | null {
  const [last, setLast] = useState<Good | null>(null)
  const data = query.data
  const at = typeof query.dataUpdatedAt === 'number' ? query.dataUpdatedAt : 0
  useEffect(() => { if (data !== undefined) setLast({ key, data, at }) }, [key, data, at])
  if (data !== undefined) return { key, data, at }
  return last?.key === key ? last : null
}

interface At { kept: Good | null; cursor: Cursor; page: (c: Cursor) => void; paused: boolean }

/** The read's state from an enabled query, its parsed failure (`null`: none) and the last good read of its page. */
function detailState(query: UseQueryResult<InterventionDetailResponse>, failed: V2ClientError | null, at: At): DetailState {
  if (failed?.status === 405) return { state: 'off' }
  if (failed?.status === 404) return { state: 'closed' }
  const error = failed === null ? null : { message: failed.message, retry: () => { Promise.resolve().then(() => query.refetch()).catch(() => undefined) } }
  if (at.kept !== null) return { state: 'ready', data: at.kept.data, at: at.kept.at, error, stale: at.paused, cursor: at.cursor, page: at.page }
  if (error !== null) return { state: 'error', ...error }
  return { state: 'loading' }
}

/** A disclosure whose open state lives in the card (the lead's comment count opens `Comments`). */
export function Disc({ id, name, open, onToggle, children }: { id: string; name: string; open: boolean; onToggle: () => void; children: () => ReactNode }) {
  return <div className="fc2-disc" data-open={open ? 'true' : 'false'} data-disc={name}>
    <button key="b" type="button" className="fc2-disc-btn" aria-expanded={open ? 'true' : 'false'} aria-controls={id} onClick={onToggle}>
      {CHEVRON}
      {name}
    </button>
    <div key="c" id={id} className="fc2-disc-body" hidden={!open}>{open ? children() : null}</div>
  </div>
}

const by = (author: string | null, byWorker: boolean) => (byWorker ? 'worker' : author ?? 'someone')
const stamp = (who: string, ms: number | null) => marked([who, createdAgo(ms)].filter(Boolean).join(' \u00b7 '))

const Rows = <T,>({ list, row }: { list: readonly T[]; row: (x: T) => ReactNode }) =>
  <ul className="fc2-iv-rows">{list.map((x, i) => <li key={i} className="fc2-iv-row">{row(x)}</li>)}</ul>

/** The worker's own message in full (it scrolls inside past 70% of the window), with what was cut or withheld. */
export function MessageBlock({ m }: { m: InterventionMessageV2 }) {
  return <>
    {m.truncated ? <p key="t" className="fc2-note" data-tone="warn">{'Truncated at 64 KiB; the end of the message is not shown.'}</p> : null}
    {m.withheld_lines > 0 ? <p key="w" className="fc2-note">{`${m.withheld_lines === 1 ? '1 line' : `${m.withheld_lines} lines`} the information barrier restricts ${m.withheld_lines === 1 ? 'was' : 'were'} withheld.`}</p> : null}
    <pre key="m" className="fc2-report fc2-report--prose" tabIndex={0} aria-label="Worker message" data-by="worker">{marked(m.text, true)}</pre>
    <p key="s" className="fc2-help">{stamp(m.author ?? 'worker', m.created_ms)}</p>
  </>
}

const Comment = ({ c }: { c: InterventionCommentV2 }) => [
  <span key="h" className="fc2-help">{stamp(by(c.author, c.by_worker), c.created_ms)}</span>,
  <span key="t" className="fc2-iv-opt-c fc2-iv-pre" data-by={c.by_worker ? 'worker' : 'person'}>{marked(c.text, true)}</span>,
  c.truncated ? <span key="x" className="fc2-help">{'Shortened; the rest is on the card.'}</span> : null,
]

export function Comments({ d }: { d: InterventionDetailResponse }) {
  return <>
    <Rows key="r" list={d.comments} row={c => <Comment c={c} />} />
    {d.comments_total > d.comments.length ? <p key="n" className="fc2-help">{`Showing the first ${d.comments.length} of ${d.comments_total}.`}</p> : null}
  </>
}

export function Tried({ d }: { d: InterventionDetailResponse }) {
  return <>
    {d.attempts.length > 0 ? <Rows key="a" list={d.attempts} row={a => [<span key="w" className="fc2-iv-text" data-by="worker">{marked(a.what)}</span>, <span key="r" className="fc2-iv-opt-c" data-by="worker">{marked(a.result)}</span>]} /> : null}
    {d.evidence.length > 0 ? [<h3 key="h" className="fc2-stage-sub">{'Evidence'}</h3>,
      <Rows key="e" list={d.evidence} row={e => [<span key="l" className="fc2-iv-text" data-by="worker">{marked(e.label)}</span>, <span key="d" className="fc2-iv-opt-c" data-by="worker">{marked(e.detail)}</span>]} />] : null}
  </>
}

const PAGE_BTN = (action: string, label: string, onClick: () => void) =>
  <button key={action} type="button" className="fc2-link" data-action={action} onClick={onClick}>{label}</button>

/** One earlier block: how it closed, what was asked, its replies and the decisions recorded on the card after it. */
function PriorBlock({ p, typeLabel, older }: { p: InterventionPriorV2; typeLabel: (t: string) => string; older: (() => void) | null }) {
  const what = p.headline ?? p.message
  return <li className="fc2-iv-prior" data-closed={p.closed === null ? 'false' : 'true'}>
    <p key="s" className="fc2-iv-state">{p.closed === null ? <Tone key="g" tone="muted" kind="ring" /> : <Tone key="g" tone="ok" kind="dot" />}
      <span key="t">{p.closed === null ? 'Still open' : marked([p.closed.how, createdAgo(p.closed.at_ms)].filter(Boolean).join(' '))}</span></p>
    {what === null ? null : <p key="w" className="fc2-iv-opt-c fc2-iv-pre" data-by="worker">{marked(what, true)}</p>}
    <p key="m" className="fc2-help">{marked([typeLabel(p.type), p.asked_ms === null ? null : `raised ${createdAgo(p.asked_ms) ?? ''}`].filter(Boolean).join(' \u00b7 '))}</p>
    {p.replies.map((r, i) => <p key={`r${i}`} className="fc2-iv-row"><Comment c={r} /></p>)}
    {p.replies_total > p.replies.length ? <p key="rn" className="fc2-help">{`Showing the first ${p.replies.length} of ${p.replies_total} replies.`}</p> : null}
    {p.decisions.map(d => <p key={`d${d.id}`} className="fc2-iv-row" data-decision={d.id}>
      <span key="h" className="fc2-help">{marked(['Ledger', d.result ?? d.label, createdAgo(d.ts_ms)].filter(Boolean).join(' \u00b7 '))}</span>
      <span key="t" className="fc2-iv-opt-c" data-by="person">{marked(d.why ?? d.label)}</span>
    </p>)}
    {older === null ? null : PAGE_BTN('older-decisions', `Older decisions (${p.decisions_total} in all)`, older)}
  </li>
}

/** `Earlier on this card`: a page of earlier blocks (newest first), older pages through the served cursors. */
export function Prior({ d, cursor, page, typeLabel }: { d: InterventionDetailResponse; cursor: Cursor; page: (c: Cursor) => void; typeLabel: (t: string) => string }) {
  const next = d.prior_next
  return <>
    <ul key="l" className="fc2-iv-rows">{d.prior.map((p, i) => <PriorBlock key={i} p={p} typeLabel={typeLabel}
      older={p.decisions_next === null ? null : () => page({ prior: cursor.prior, decisions: p.decisions_next })} />)}</ul>
    {d.prior_total > d.prior.length ? <p key="n" className="fc2-help">{`Showing ${d.prior.length} of ${d.prior_total}.`}</p> : null}
    {next === null ? null : PAGE_BTN('older-prior', 'Older blocks', () => page({ prior: next, decisions: null }))}
    {cursor === FIRST ? null : PAGE_BTN('newest-prior', 'Back to the newest', () => page(FIRST))}
  </>
}

/** Ids and runs: the item's served references, plus the detail's run and request ids and the card's runs. */
export function Technical({ item, d }: { item: InboxItemV2; d: InterventionDetailResponse | null }) {
  const rows: [string, string][] = []
  const add = (k: string, v: string | number | null | undefined) => { if (v != null) rows.push([k, String(v)]) }
  add('Card', item.card_id)
  add('Run', d?.meta.run_id)
  add('Request', d?.meta.request_id)
  add('Workstream', item.workstream)
  add('Unit', item.unit_key)
  add('Repository', item.repo)
  add('Since', item.created_ms === null ? null : new Date(item.created_ms).toLocaleString())
  add('Item', item.id)
  return <>
    <KeyValue key="kv" rows={rows.map(([k, v]) => [k, <span key="v" className="fc2-mono">{marked(v)}</span>])} />
    {d !== null && d.runs.length > 0 ? <Rows key="runs" list={d.runs} row={r => <span>{marked(['Run', String(r.index), r.outcome, createdAgo(r.started_ms), r.summary].filter(Boolean).join(' \u00b7 '))}</span>} /> : null}
  </>
}

/** The in-place states of the read: loading, error (with `Try again`; above the last good content when a refresh
 * failed), paused, and a capability missing where it hides a worker message (`messageMissing`: a blocked card on a
 * backend that serves `intervention` but no detail). */
export function DetailStatus({ detail, messageMissing }: { detail: DetailState; messageMissing: boolean }) {
  if (detail.state === 'loading') return <div className="fc2-state" data-state="loading" role="status" aria-busy="true">{'Loading the rest\u2026'}</div>
  const failed = detail.state === 'error' ? detail : detail.state === 'ready' ? detail.error : null
  if (failed !== null) {
    return <div className="fc2-state" data-state="error" role="alert">
      <p key="m" className="fc2-state-msg">{marked(`${detail.state === 'ready' ? 'Could not refresh the rest' : 'The rest could not be loaded'}: ${failed.message}`)}</p>
      <button key="r" type="button" className="fc2-link" data-action="retry-detail" onClick={failed.retry}>{'Try again'}</button>
    </div>
  }
  if (detail.state === 'off' && messageMissing) {
    return <p className="fc2-note" data-state="unsupported" role="status">{'This Factonio backend does not serve the worker message, comments or history. Update Factonio, then reload Hermes.'}</p>
  }
  return detail.state === 'ready' && detail.stale ? <p className="fc2-note" role="status">{PAUSED_NOTE}</p> : null
}
