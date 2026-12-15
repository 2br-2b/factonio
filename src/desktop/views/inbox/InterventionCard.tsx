// The shared intervention card: one inbox item as the decision it needs. It renders served fields only, in a fixed
// order: headline, lead (comments since, parked), a notice of missing context, the blocker's condition, why it matters,
// who can act, the recommendation, the options with their consequences, the actions and draft buttons, then the lazy
// supporting material and `Technical details` last. The one client-built text is an older backend's generic draft.
// Every served prose string renders through `marked`, so an invisible format character shows as a marker.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'
import { prefillReply, useFocusWhen } from '../../api/host'
import type { ReplyPlacement } from '../../api/host'
import { actionId } from '../../api/actions'
import { laneOf } from '../../api/lanes'
import { useRef, useState } from '../../api/runtime'
import { taxonomyLabel } from '../../api/v2'
import { ActionControl } from '../../components/ActionControl'
import { marked } from '../../components/Marked'
import { plural } from '../../pure/formatters'
import type { ActionV2, InboxItemV2, InterventionConditionV2, InterventionResponseV2, InterventionV2, TaxonomyResponse } from '../../types/api.generated'
import { useTaxonomy } from '../workstreams/data'
import { Comments, DetailStatus, Disc, MessageBlock, Prior, Technical, Tried, useInterventionDetail } from './InterventionMore'
import { itemSig, useOpenDiscs, useSnapshot } from './snapshot'
import type { CardSnapshot, DetailState, Open } from './snapshot'
import { FileName, Tone, createdAgo } from './text'

// The open enums' values this card knows (spec: an unknown one presents the card as a `message` / `legacy` one).
const TYPES: ReadonlySet<string> = new Set(['decision', 'blocker', 'message', 'gate'])
const PROVENANCES: ReadonlySet<string> = new Set(['structured', 'projected', 'legacy', 'unavailable'])
const CONDITION_CODES: ReadonlySet<string> = new Set(['role_drift'])
const CHECKS: ReadonlySet<string> = new Set(['not_checked', 'present', 'cleared', 'unavailable'])
const PARKED_CODES: ReadonlySet<string> = new Set(['block_loop'])

const NOTICE = {
  legacy: 'The worker left a message, not a structured request. No options or recommendation were recorded.',
  invalid_request: 'The worker\u2019s request could not be read, so its options are not shown. Its message is below.',
  unsupported_schema: 'The worker\u2019s request uses a newer format than this Factonio reads. Update Factonio to see its options. Its message is below.',
  withheld: 'Part of the worker\u2019s request is withheld by the information barrier, so the request is not shown. What can be shown of its message is below.',
  older: 'This Factonio backend does not serve decision details. Update Factonio, then reload Hermes. Below is what it did serve.',
} as const

/** Whether every open-enum value of `iv` is one this card knows. */
const knownEnums = (iv: InterventionV2) => TYPES.has(iv.type) && PROVENANCES.has(iv.provenance)
  && (iv.condition === null || (CONDITION_CODES.has(iv.condition.code) && CHECKS.has(iv.condition.check)))
  && (iv.parked === null || PARKED_CODES.has(iv.parked.code))

/** Whether the server marked `r` as the item's one generic draft (an older backend marks none). */
const isGeneric = (r: InterventionResponseV2) => r.generic === true

/** The one served generic draft (none when the server serves none, or more than one). */
function genericDraft(iv: InterventionV2): InterventionResponseV2[] {
  const kept = iv.responses.filter(isGeneric)
  return kept.length === 1 ? kept : []
}

/**
 * The intervention as the card presents it (every reader of the card goes through this). Any unknown open-enum value
 * presents the whole card as a legacy message: no headline, why, recommendation, options or condition, and only the
 * draft the server marks `generic` (never one picked by id: `reply` is a legal option id); an `unavailable` request
 * keeps its reason.
 */
export function presentedIntervention(item: InboxItemV2): InterventionV2 | null {
  const iv = item.intervention ?? null
  if (iv === null || knownEnums(iv)) return iv
  const unavailable = iv.provenance === 'unavailable'
  return {
    ...iv, type: 'message', provenance: unavailable ? 'unavailable' : 'legacy', unavailable_reason: unavailable ? iv.unavailable_reason : null,
    headline: null, why: null, options: [], recommendation: null, condition: null, parked: null,
    responses: genericDraft(iv),
  }
}

const ivOf = presentedIntervention

/** What structured context is missing, in words; null when the served intervention is complete. */
export function noticeOf(item: InboxItemV2): string | null {
  const iv = ivOf(item)
  if (iv === null) return NOTICE.older
  if (iv.provenance === 'unavailable') return iv.unavailable_reason === 'unsupported_schema' || iv.unavailable_reason === 'withheld' ? NOTICE[iv.unavailable_reason] : NOTICE.invalid_request
  return iv.provenance === 'legacy' ? NOTICE.legacy : null
}

/** The type word: a gate's served kind label, a blocked card's served intervention type (unknown: `Message`). */
export function typeLabel(item: InboxItemV2, taxonomy: TaxonomyResponse | undefined): string {
  const type = ivOf(item)?.type
  if (item.kind !== 'reply_blocked') return taxonomyLabel(taxonomy, 'inbox_kinds', item.kind)
  return type !== undefined && type !== 'gate' ? taxonomyLabel(taxonomy, 'intervention_types', type) : 'Message'
}

const OLDER_EFFECT = 'Puts this draft in the chat composer. Nothing is sent or changed until you send it.'

/** The served draft responses, the generic one last; an older backend's blocked card gets one generic draft naming the
 * card (nothing quoted). */
function responsesOf(item: InboxItemV2): readonly InterventionResponseV2[] {
  const iv = ivOf(item)
  if (iv !== null) return [...iv.responses.filter(r => !isGeneric(r)), ...genericDraft(iv)]
  if (item.kind !== 'reply_blocked' || item.card_id === null) return []
  return [{ id: 'reply', label: 'Draft a reply', effect: OLDER_EFFECT, draft: `Re: Factonio card ${item.card_id} (${item.title})\n\nMy reply: `, generic: true }]
}

const PLACED: Readonly<Record<ReplyPlacement, string>> = {
  composer: 'In the chat composer. Not sent.',
  clipboard: 'Copied. No chat composer is open.',
  failed: 'Could not copy the draft.',
}

/** Which draft is filled: with `fill`, the recommended option's, else a lone specific draft, else a lone generic one
 * (the generic draft is secondary beside any other). */
function filledBy(item: InboxItemV2, list: readonly InterventionResponseV2[], fill: boolean) {
  const rec = ivOf(item)?.recommendation?.option_id ?? null
  const specific = list.filter(r => !isGeneric(r))
  const lone = specific.find(r => r.id === rec) ?? (specific.length === 1 ? specific[0] : specific.length === 0 && list.length === 1 ? list[0] : undefined)
  return (r: InterventionResponseV2) => fill && r === lone
}

interface DraftProps { ctx: PluginContext; item: InboxItemV2; fill?: boolean; compact?: boolean; focus?: unknown }

/**
 * Draft buttons, all from the list's item: each shows its served label, the served effect is visible under the group
 * before any press, and a press puts the served draft in the chat composer (else the clipboard); nothing is sent.
 * `fill`: one draft (`filledBy`) is the card's one filled button. `compact`: the sidebar's small buttons.
 */
function DraftResponses({ ctx, item, fill = false, compact = false, focus }: DraftProps) {
  const [placed, setPlaced] = useState<ReplyPlacement | null>(null)
  const first = useFocusWhen<HTMLButtonElement>(focus)
  // Each press's number: only the latest press's placement is shown (an earlier one can settle after it).
  const pressesRef = useRef(0)
  const press = (draft: string) => {
    const n = ++pressesRef.current
    void prefillReply(ctx, draft).then(p => { if (pressesRef.current === n) setPlaced(p) })
  }
  const list = responsesOf(item)
  if (list.length === 0) return null
  const filled = filledBy(item, list, fill)
  return <div className="fc2-iv-act" data-part="responses">
    <div key="r" className="fc2-iv-resp">
      {list.map((r, i) => <button key={r.id} ref={i === 0 ? first : undefined} type="button" className={`fc2-btn${compact ? ' fc2-btn--sm' : ''}${filled(r) ? ' fc2-btn--pri' : ''}`} data-action="draft-response" data-response={r.id}
        aria-label={compact ? `${r.label}: ${item.title}` : undefined} onClick={() => { press(r.draft) }}>{marked(r.label)}</button>)}
    </div>
    {[...new Set(list.map(r => r.effect))].map(e => <p key={e} className="fc2-help" data-part="effect">{marked(e)}</p>)}
    <p key="s" className={placed === 'failed' ? 'fc2-err fc2-iv-status' : 'fc2-help fc2-iv-status'} role="status" data-placed={placed ?? undefined}>{placed === null ? '' : PLACED[placed]}</p>
  </div>
}

interface CheckView { tone: string; kind: 'dia' | 'dot' | 'ring'; words: string; files: string | null }

const at = (ms: number | null) => { const a = createdAgo(ms); return a ? ` ${a}` : '' }

/** The state line of a `check` (`not_checked`, or no registered Repository: as reported). */
function checkView(check: string, c: InterventionConditionV2): CheckView {
  if (check === 'present') return { tone: 'warn', kind: 'dia', words: `Still present. Checked${at(c.checked_ms)}.`, files: 'Modified now' }
  if (check === 'cleared') return { tone: 'ok', kind: 'dot', words: `Cleared. Checked${at(c.checked_ms)}. This report is out of date.`, files: null }
  if (check === 'unavailable') return { tone: 'muted', kind: 'ring', words: `The checkout could not be read. Checked${at(c.checked_ms)}.`, files: 'Last reported as modified' }
  return { tone: 'warn', kind: 'dia', words: `Reported${at(c.reported_ms)}. Not checked since.`, files: 'Reported as modified' }
}

/** The served file names under the state line and how many were withheld; cleared: that none is modified now. */
function Files({ c, label }: { c: InterventionConditionV2; label: string | null }) {
  const where = c.repo === null ? '' : ` in ${c.repo}`
  if (label === null) return <p className="fc2-iv-files">{marked(`No tracked file is modified${where} now.`)}</p>
  return <>
    {c.facts.length > 0
      ? <p key="f" className="fc2-iv-files"><span key="l">{marked(`${label}${where}:`)}</span>{c.facts.map((f, i) => <FileName key={i} name={f} />)}</p>
      : null}
    {c.facts_withheld > 0
      ? <p key="w" className="fc2-iv-files fc2-help" data-part="facts-withheld">{`${c.facts.length > 0 ? plural(c.facts_withheld, 'more file name is', 'more file names are') : plural(c.facts_withheld, 'file name is', 'file names are')} withheld by the information barrier.`}</p>
      : null}
  </>
}

/** A blocker's reported condition: one state line (its checked age is a re-check's feedback), then its files. */
function Condition({ c }: { c: InterventionConditionV2 }) {
  // No registered Repository: nothing was or can be checked, so it reads as reported.
  const check = c.repo === null ? 'not_checked' : c.check
  const v = checkView(check, c)
  return <div className="fc2-iv-sec" data-check={check} data-repo={c.repo === null ? 'none' : 'known'}>
    <p key="s" className="fc2-iv-state"><Tone key="g" tone={v.tone} kind={v.kind} /><span key="t">{v.words}</span></p>
    <Files key="files" c={c} label={v.files} />
  </div>
}

const Sec = ({ label, children }: { label: string; children: ReactNode }) =>
  <section className="fc2-iv-sec" data-sec={label}><h3 key="h" className="fc2-stage-sub">{label}</h3>{children}</section>

/** Why, who can act, the recommendation and the options with their consequences (each served in full). */
function Decision({ iv }: { iv: InterventionV2 }) {
  const by = iv.provenance === 'structured' && iv.condition === null ? 'worker' : undefined
  const rec = iv.recommendation === null ? undefined : iv.options.find(o => o.id === iv.recommendation?.option_id)
  return <>
    {iv.why === null ? null : <Sec key="why" label="Why it matters"><p className="fc2-iv-text" data-by={by}>{marked(iv.why)}</p></Sec>}
    {iv.who_can_act ? <Sec key="who" label="Who can act"><p className="fc2-iv-text">{marked(iv.who_can_act)}</p></Sec> : null}
    {iv.recommendation === null ? null : <Sec key="rec" label={'Worker\u2019s recommendation'}><p className="fc2-iv-text">
      {rec === undefined ? null : <strong key="l" data-by={by}>{marked(`${rec.label}. `)}</strong>}
      <span key="w" data-by={by}>{marked(iv.recommendation.why)}</span>
    </p></Sec>}
    {iv.options.length === 0 ? null : <Sec key="opts" label="Options"><ul className="fc2-iv-opts">{iv.options.map(o => <li key={o.id} className="fc2-iv-opt" data-option={o.id}>
      <span key="h" className="fc2-iv-opt-h"><span key="l" data-by={by} data-part="option-label">{marked(o.label)}</span>{o.recommended ? <span key="r" className="fc2-iv-rec">{'Recommended'}</span> : null}</span>
      <span key="c" className="fc2-iv-opt-c" data-by={by}>{marked(o.consequence)}</span>
    </li>)}</ul></Sec>}
  </>
}

interface ActsProps { ctx: PluginContext; actions: readonly ActionV2[]; fill: boolean; onDone: (result: unknown) => void; compact: boolean; target: string; focus: unknown }

/** The served actions (`Check again`, a gate's action); with `fill` the first is the card's one filled button;
 * `compact`: the sidebar's small buttons, each named with what it acts on; `focus` goes to the first. */
function ServedActions({ ctx, actions, fill, onDone, compact, target, focus }: ActsProps) {
  if (actions.length === 0) return null
  return <div className="fc2-item-act" data-part="actions" data-emphasis={fill ? 'primary' : undefined}>
    {actions.map((a, i) => <ActionControl key={actionId(a)} ctx={ctx} action={a} onDone={onDone} explain density={compact ? 'compact' : 'regular'}
      target={compact ? target : undefined} focus={i === 0 ? focus : undefined} />)}
  </div>
}

/** A re-check's served result and the snapshot (`itemSig`) it was issued against. */
interface Checked { readonly sig: string; readonly check: string; readonly checked_ms: number }

function checkedOf(sig: string, result: unknown): Checked | null {
  const r = typeof result === 'object' && result !== null ? result as { check?: unknown; checked_ms?: unknown } : {}
  return typeof r.check === 'string' && typeof r.checked_ms === 'number' && Number.isFinite(r.checked_ms) ? { sig, check: r.check, checked_ms: r.checked_ms } : null
}

/**
 * `item` with a re-check's age, only while it is the snapshot the re-check was issued against and the check is the
 * one it shows (the result carries no file names, so another check waits for the refreshed item).
 */
function withCheck(item: InboxItemV2, c: Checked | null): InboxItemV2 {
  const iv = item.intervention
  const cond = iv?.condition
  if (c === null || iv == null || cond == null || c.sig !== itemSig(item) || c.check !== cond.check) return item
  return c.checked_ms > (cond.checked_ms ?? 0) ? { ...item, intervention: { ...iv, condition: { ...cond, checked_ms: c.checked_ms } } } : item
}

type Variant = 'page' | 'insp' | 'rail'

interface CardProps {
  ctx: PluginContext
  item: InboxItemV2
  /** `page`: the Work tab's detail column; `insp`: the Inspector's owner action block; `rail`: a sidebar item opened in
   * place (small draft buttons, none filled). */
  variant?: Variant
  /** The actions to offer for the shown item (default: its served `actions[]`). */
  actions?: (item: InboxItemV2) => readonly ActionV2[]
  /** Truthy (and changed): a sidebar reveal; the first draft button takes focus, else the first action (`revealControl`). */
  focus?: unknown
}

/** The header: the headline in full (else the title; in the rail the row's head carries it), type · title ·
 * repository · age, then the lead. */
function Head({ item, variant, taxonomy, lead }: { item: InboxItemV2; variant: Variant; taxonomy: TaxonomyResponse | undefined; lead: ReactNode }) {
  const iv = ivOf(item)
  const headline = iv?.headline ?? item.title
  const by = iv?.provenance === 'structured' && iv.condition === null ? 'worker' : undefined
  const meta = [typeLabel(item, taxonomy), headline === item.title ? null : item.title, item.repo, createdAgo(item.created_ms)].filter(Boolean).join(' \u00b7 ')
  const H = variant === 'page' ? 'h2' : 'h3'
  return <header className="fc2-iv-head">
    {variant === 'rail' ? null : <H key="h" className="fc2-iv-headline" data-by={by}>{marked(headline)}</H>}
    <p key="m" className="fc2-iv-meta">{marked(meta)}</p>
    {lead}
  </header>
}

/** `N comments since this was raised` (a link that opens Comments once they are loaded) and `Parked after N blocks`. */
function Lead({ iv, detail, openComments }: { iv: InterventionV2 | null; detail: DetailState; openComments: () => void }) {
  if (iv === null || (iv.replies_since <= 0 && iv.parked === null)) return null
  const since = `${plural(iv.replies_since, 'comment', 'comments')} since this was raised`
  const loaded = detail.state === 'ready' && detail.data.comments.length > 0
  return <p className="fc2-iv-lead">
    {iv.replies_since > 0 && loaded ? <button key="c" type="button" className="fc2-link" data-action="show-comments" onClick={openComments}>{since}</button> : null}
    {iv.replies_since > 0 && !loaded ? <span key="c" data-part="comments-since">{since}</span> : null}
    {iv.parked === null ? null : <span key="p" data-part="parked">{`Parked after ${plural(iv.parked.recurrences, 'block', 'blocks')}`}</span>}
  </p>
}

/** A quiet lane's reason (Maintenance: its served `lane_reason`; Being handled: its sentence). */
function QuietReason({ item }: { item: InboxItemV2 }) {
  const lane = laneOf(item)
  if (lane === 'needs_you') return null
  return <p className="fc2-lane-reason">
    {lane === 'maintenance' ? <Tone key="g" tone="muted" kind="dash" label="Maintenance" /> : <Tone key="g" tone="muted" kind="ring" label="Being handled" />}
    <span key="t">{marked(item.lane_reason || item.sentence)}</span>
  </p>
}

/** Before the detail arrives (or without it): the served start of a message-only card's worker message. */
function MessageStart({ item, detail }: { item: InboxItemV2; detail: DetailState }) {
  const messageOnly = ivOf(item) === null ? item.kind === 'reply_blocked' : noticeOf(item) !== null
  if (!messageOnly || item.context === null) return null
  if (detail.state === 'ready' && detail.data.message !== null) return null
  return <Sec label="Worker message">
    <p key="t" className="fc2-iv-text fc2-iv-pre" data-by="worker">{marked(item.context, true)}</p>
    {ivOf(item)?.message_clipped === true ? <p key="c" className="fc2-help">{'This is the start of the message.'}</p> : null}
  </Sec>
}

interface MoreProps { item: InboxItemV2; detail: DetailState; open: Open; toggle: (k: string, dflt: boolean) => void; label: (t: string) => string }

/** A detail that cannot be matched to this request (`unkeyed`): the card shows the list's item alone. */
const Unkeyed = ({ detail }: { detail: DetailState }) =>
  detail.state === 'unkeyed' ? <p className="fc2-note" data-state="unkeyed" role="status">{'Details unavailable. The worker message, comments and history could not be matched to this request.'}</p> : null

/** The supporting disclosures from the detail (each only when it has content), then `Technical details`. */
function More({ item, detail, open, toggle, label }: MoreProps) {
  const id = (k: string) => `fc2-iv-${item.id.replace(/[^A-Za-z0-9_-]+/g, '-')}-${k}`
  const disc = (k: string, name: string, dflt: boolean, body: () => ReactNode) =>
    <Disc key={k} id={id(k)} name={name} open={open[k] ?? dflt} onToggle={() => toggle(k, dflt)}>{body}</Disc>
  return <div className="fc2-iv-more">
    <DetailStatus key="st" detail={detail} messageMissing={ivOf(item) !== null && item.kind === 'reply_blocked'} />
    <Unkeyed key="unkeyed" detail={detail} />
    {detail.state === 'ready' ? <Loaded key="loaded" item={item} detail={detail} disc={disc} label={label} /> : null}
    {disc('technical', 'Technical details', false, () => <Technical item={item} d={detail.state === 'ready' ? detail.data : null} />)}
  </div>
}

type Ready = Extract<DetailState, { state: 'ready' }>
type DiscFn = (k: string, name: string, dflt: boolean, body: () => ReactNode) => ReactNode

/** The loaded detail's disclosures: worker message (open without structured context), comments, what the worker
 * tried, and earlier blocks (open on a blocker). */
function Loaded({ item, detail, disc, label }: { item: InboxItemV2; detail: Ready; disc: DiscFn; label: (t: string) => string }) {
  const d = detail.data
  const message = d.message
  return <>
    {message === null ? null : disc('message', 'Worker message', noticeOf(item) !== null, () => <MessageBlock m={message} />)}
    {d.comments.length > 0 ? disc('comments', 'Comments', false, () => <Comments d={d} />) : null}
    {d.attempts.length + d.evidence.length > 0 ? disc('tried', 'What the worker tried', false, () => <Tried d={d} />) : null}
    {d.prior.length > 0 ? disc('prior', 'Earlier on this card', ivOf(item)?.type === 'blocker', () => <Prior d={d} cursor={detail.cursor} page={detail.page} typeLabel={label} />) : null}
  </>
}

/** Which of actions and drafts is filled: a cleared blocker's resume draft, else the first served action, else a draft. */
function emphasis(item: InboxItemV2, actions: readonly ActionV2[]) {
  const needs = laneOf(item) === 'needs_you'
  const cleared = ivOf(item)?.condition?.check === 'cleared'
  return { cleared, acts: needs && !cleared, drafts: needs && (cleared || actions.length === 0) }
}

/** What the card says before the decision: the missing-context notice, a quiet lane's reason, the served sentence (a
 * gate, an older backend) and a gate's served context. */
function Says({ item }: { item: InboxItemV2 }) {
  const iv = ivOf(item)
  const notice = noticeOf(item)
  const plain = iv === null || (iv.why === null && notice === null && iv.condition === null)
  const gateContext = iv === null ? item.kind !== 'reply_blocked' : iv.type === 'gate'
  return <>
    {notice === null ? null : <p key="n" className="fc2-note" data-tone="muted" role="status" data-part="notice">{notice}</p>}
    <QuietReason key="q" item={item} />
    {plain && laneOf(item) === 'needs_you' ? <p key="s" className="fc2-iv-text" data-part="sentence">{marked(item.sentence)}</p> : null}
    {gateContext && item.context !== null ? <p key="ctx" className="fc2-item-context">{marked(item.context)}</p> : null}
  </>
}

interface BodyProps { ctx: PluginContext; item: InboxItemV2; actions: readonly ActionV2[]; detail: DetailState; compact: boolean; onDone: (r: unknown) => void; focus: unknown }

/** Whether the card offers draft buttons: never on a handled item; in the sidebar only on a needs-you item (a
 * maintenance item acts in `Work`). */
const offersDrafts = (item: InboxItemV2, compact: boolean) => {
  const lane = laneOf(item)
  return lane !== 'handled' && (!compact || lane === 'needs_you') && responsesOf(item).length > 0
}

/** Which control of an opened card a sidebar reveal focuses: its first draft button, else its first action (else
 * none: the row's head takes it). */
export function revealControl(item: InboxItemV2, actions: readonly ActionV2[], compact: boolean): 'draft' | 'action' | null {
  if (offersDrafts(item, compact)) return 'draft'
  return laneOf(item) !== 'handled' && actions.length > 0 ? 'action' : null
}

type RespondProps = Omit<BodyProps, 'detail'>

/** The actions and draft buttons, in order (a cleared blocker's resume draft first); the sidebar has no filled button
 * and a reveal's `focus` goes to `revealControl`'s pick. */
function Respond({ ctx, item, actions, compact, onDone, focus }: RespondProps) {
  const fill = emphasis(item, actions)
  const takes = revealControl(item, actions, compact)
  const acts = <ServedActions key="acts" ctx={ctx} actions={laneOf(item) === 'handled' ? [] : actions} fill={fill.acts && !compact} onDone={onDone} compact={compact}
    target={item.title} focus={takes === 'action' ? focus : undefined} />
  const drafts = offersDrafts(item, compact)
    ? <DraftResponses key="drafts" ctx={ctx} item={item} fill={fill.drafts && !compact} compact={compact} focus={takes === 'draft' ? focus : undefined} />
    : null
  return fill.cleared ? [drafts, acts] : [acts, drafts]
}

/** The body under the header: what it says, the condition, the decision, the actions and drafts, the message start. */
function Body({ detail, ...respond }: BodyProps) {
  const { item } = respond
  const iv = ivOf(item)
  return <>
    <Says key="says" item={item} />
    {iv?.condition == null ? null : <Condition key="cond" c={iv.condition} />}
    {iv === null ? null : <Decision key="dec" iv={iv} />}
    <Respond key="respond" {...respond} />
    <MessageStart key="start" item={item} detail={detail} />
  </>
}

const servedActions = (item: InboxItemV2) => item.actions

/** The detail still describes another request after every read: say so (its material stays withheld). */
const StillUpdating = ({ snap }: { snap: CardSnapshot }) =>
  snap.stillUpdating && snap.detail.state !== 'closed' ? <p className="fc2-note" data-part="still-updating" role="status">{'Still updating. The worker message, comments and history return once the details match this request.'}</p> : null

/**
 * The shared intervention card of one inbox item (the Work tab's selected gate, the Inspector's owner action block, an
 * opened sidebar item).
 * Mounting it reads the item's detail (`GET /v2/inbox/{item_id}`); key it by item so switching items resets it. Every
 * part renders from one snapshot (`useSnapshot`): the list's item, with the detail's supporting material only while
 * it is of the same request (`request_key`); a detail of another request is read again a bounded number of times.
 */
export function InterventionCard({ ctx, item: listed, variant = 'page', actions: actionsOf = servedActions, focus }: CardProps) {
  const taxonomy = useTaxonomy(ctx)
  const read = useInterventionDetail(ctx, listed)
  const snap = useSnapshot(listed, read.detail, read.busy)
  const [open, setOpen] = useOpenDiscs(ctx, listed.id)
  const [checked, setChecked] = useState<Checked | null>(null)
  const toggle = (k: string, dflt: boolean) => setOpen(o => ({ ...o, [k]: !(o[k] ?? dflt) }))
  const { detail, settled } = snap
  const item = withCheck(snap.item, checked)
  const sig = itemSig(snap.item)
  const iv = ivOf(item)
  const closed = detail.state === 'closed'
  const lead = closed ? null : <Lead key="lead" iv={iv} detail={detail} openComments={() => setOpen(o => ({ ...o, comments: true }))} />
  const label = (t: string) => (TYPES.has(t) ? taxonomyLabel(taxonomy, 'intervention_types', t) : 'Message')
  const onDone = (r: unknown) => { snap.onPosted(); setChecked(checkedOf(sig, r)) }
  return <div className="fc2-iv" data-type={iv?.type ?? 'none'} data-provenance={iv?.provenance ?? 'none'} data-variant={variant} data-settled={settled ? 'true' : 'false'} data-read={snap.state}>
    <Head key="head" item={item} variant={variant} taxonomy={taxonomy} lead={lead} />
    <StillUpdating key="upd" snap={snap} />
    {closed
      ? <p key="closed" className="fc2-note" data-state="closed" role="status">{'Closed. This was handled since the list was read.'}</p>
      : [<Body key="body" ctx={ctx} item={item} actions={actionsOf(snap.item)} detail={detail} compact={variant === 'rail'} onDone={onDone} focus={focus} />,
        <More key="more" item={item} detail={detail} open={open} toggle={toggle} label={label} />]}
  </div>
}
