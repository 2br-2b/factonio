import type { PluginContext } from '@hermes/plugin-sdk'
import type { RefObject } from 'react'
import { useFocusWhen } from '../../api/host'
import { inboxItemHref, itemHref, pageHref } from '../../api/routes'
import { host } from '../../api/runtime'
import { actionId } from '../../api/actions'
import { laneOf } from '../../api/lanes'
import type { Lane } from '../../api/lanes'
import { taxonomyLabel } from '../../api/v2'
import { ActionControl } from '../../components/ActionControl'
import { CHEVRON } from '../../components/Disclosure'
import { Glyph } from '../../components/Glyph'
import type { GlyphKind } from '../../components/Glyph'
import { marked } from '../../components/Marked'
import { plural } from '../../pure/formatters'
import type { ActionV2, InboxItemV2, InterventionConditionV2, TaxonomyResponse } from '../../types/api.generated'
import { NavLink } from '../rail/NavLink'
import { ArchiveWorkstream } from '../rail/WorkstreamMenu'
import { InterventionCard, presentedIntervention, revealControl, typeLabel } from './InterventionCard'
import { createdAgo } from './text'

interface ItemLink { readonly label: string; readonly href: string }

/**
 * Where an item leads (spec URL scheme, `inboxItemHref`): a workstream item opens the Inspector, a harness item
 * the repo's harness drawer, an audit finding the flagged Ledger (also offered when the finding names a workstream).
 */
export function itemLinks(item: InboxItemV2): ItemLink[] {
  const links: ItemLink[] = []
  const href = inboxItemHref(item)
  if (item.workstream) links.push({ label: 'Open in the Inspector', href })
  else if (item.kind === 'approve_harness' && item.repo) links.push({ label: 'Open harness', href })
  if (item.kind === 'audit_finding') links.push({ label: 'View in the Ledger', href: pageHref({ tab: 'ledger', preset: 'flagged' }) })
  return links
}

function Chips({ item, taxonomy }: { item: InboxItemV2; taxonomy: TaxonomyResponse | undefined }) {
  const when = createdAgo(item.created_ms)
  return <div className="fc2-item-meta">
    <span key="k" className="fc2-chip">{taxonomyLabel(taxonomy, 'inbox_kinds', item.kind)}</span>
    {item.repo ? <span key="r" className="fc2-chip" data-chip="repo">{item.repo}</span> : null}
    {when ? <span key="t" className="fc2-chip-time" data-chip="time">{when}</span> : null}
  </div>
}

/** An item's ways out: its links (Inspector, harness, Ledger) and `Archive workstream…` when it names one. */
export function ItemLinks({ ctx, item }: { ctx: PluginContext; item: InboxItemV2 }) {
  return <div className="fc2-links">
    {itemLinks(item).map(l => <button key={l.label} type="button" className="fc2-link" data-action="open-link" data-href={l.href} onClick={() => host.navigate(l.href)}>{l.label}</button>)}
    {item.workstream ? <ArchiveWorkstream key="archive" ctx={ctx} ws={{ workstream: item.workstream, title: item.workstream }} /> : null}
  </div>
}

const domSafe = (id: string) => id.replace(/[^A-Za-z0-9_-]+/g, '-')

interface HeadProps { item: InboxItemV2; open: boolean; bodyId: string; onToggle: () => void; rail: boolean; focus: unknown; headRef: RefObject<HTMLButtonElement | null> | undefined; taxonomy: TaxonomyResponse | undefined }

const LANE_GLYPH: Readonly<Record<Lane, { tone: string; kind: GlyphKind; label: string }>> = {
  needs_you: { tone: 'warn', kind: 'dia', label: 'Needs you' },
  handled: { tone: 'muted', kind: 'ring', label: 'Being handled' },
  maintenance: { tone: 'muted', kind: 'dash', label: 'Maintenance' },
}

/** An item's lane glyph: the warn diamond for a blocker, a muted ring (being handled) or dash (maintenance). */
export function LaneGlyph({ item }: { item: InboxItemV2 }) {
  const g = LANE_GLYPH[laneOf(item)]
  return <span className="fc2-tone" data-tone={g.tone}><Glyph kind={g.kind} label={g.label} /></span>
}

/** A blocker's check state in a few words (no registered Repository: as reported). */
function checkShort(c: InterventionConditionV2): string {
  const check = c.repo === null ? 'not_checked' : c.check
  if (check === 'present') return 'Still present'
  if (check === 'cleared') return 'Cleared, report out of date'
  if (check === 'unavailable') return 'The checkout could not be read'
  const age = createdAgo(c.reported_ms)
  return age ? `Reported ${age}, not checked since` : 'Reported, not checked since'
}

/** A needs-you item's served one-line `reason` (`AI review rejected: …`), else null (an older backend serves none). */
const servedReason = (item: InboxItemV2): string | null => {
  const r: unknown = item.reason
  return laneOf(item) === 'needs_you' && typeof r === 'string' && r.trim() !== '' ? r : null
}

/** The rail needs-you card's served reason, beside its actions (closed) or its opened intervention card. */
function Reason({ item }: { item: InboxItemV2 }) {
  const reason = servedReason(item)
  return reason === null ? null : <p className="fc2-item-reason" data-part="reason">{reason}</p>
}

/** A blocked card's type label, unless its served `reason` already leads with it. */
const summaryType = (item: InboxItemV2, taxonomy: TaxonomyResponse | undefined): string | null => (servedReason(item) === null ? typeLabel(item, taxonomy) : null)

/**
 * A closed sidebar needs-you row's second line: what can be read before opening, from served fields only. A blocked
 * card: its type (unless its served `reason` already names it), the recommended option or the blocker's check state,
 * comments since and parked (an older backend: its served sentence); a gate keeps its title and actions (none).
 */
export function railSummary(item: InboxItemV2, taxonomy: TaxonomyResponse | undefined): string | null {
  if (item.kind !== 'reply_blocked') return null
  const iv = presentedIntervention(item)
  if (iv === null) return item.sentence
  const recId = iv.recommendation?.option_id ?? null
  const rec = recId === null ? undefined : iv.options.find(o => o.id === recId)
  return [
    summaryType(item, taxonomy),
    rec === undefined ? null : `Recommended: ${rec.label}`,
    iv.condition === null ? null : checkShort(iv.condition),
    iv.replies_since > 0 ? `${plural(iv.replies_since, 'comment', 'comments')} since this was raised` : null,
    iv.parked === null ? null : `Parked after ${plural(iv.parked.recurrences, 'block', 'blocks')}`,
  ].filter(Boolean).join(' \u00b7 ')
}

/** Under the title: the served `lane_reason` of a maintenance item, else the served sentence; on a closed rail
 * needs-you head its summary (`railSummary`). An opened rail item says it all in its card. */
function headSub(item: InboxItemV2, rail: boolean, open: boolean, taxonomy: TaxonomyResponse | undefined): string | null {
  if (rail && open) return null
  const lane = laneOf(item)
  if (lane === 'maintenance') return item.lane_reason || item.sentence
  return rail && lane === 'needs_you' ? railSummary(item, taxonomy) : item.sentence
}

/** The served context under a closed page item (the rail shows it in the expanded body). */
const headCtx = (item: InboxItemV2, open: boolean, rail: boolean) => (open || rail ? null : item.context)

/** A rail row's title: the served decision question or blocker in full (an intervention's `headline`), else the
 * item's title. */
const railTitle = (item: InboxItemV2) => presentedIntervention(item)?.headline ?? item.title

/** The toggle row; an opened (routed) page item scrolls into view and takes focus on its head, once per opening (or
 * per `focus`, a reveal of an item without an action control). In the
 * rail the head is the headline in full and, closed, one summary line (`headSub`); opened, its card says the rest. */
function ItemHead({ item, open, bodyId, onToggle, rail, focus, headRef, taxonomy }: HeadProps) {
  // In the rail an item opens by its own head (already focused) or by a reveal, whose focus goes to its card.
  const ref = useFocusWhen<HTMLButtonElement>(open && !rail, focus)
  const attach = (el: HTMLButtonElement | null) => {
    ref.current = el
    if (headRef) headRef.current = el
  }
  const sub = headSub(item, rail, open, taxonomy)
  const ctx = headCtx(item, open, rail)
  return <button ref={attach} type="button" className="fc2-item-head" data-action="toggle-item" aria-expanded={open ? 'true' : 'false'} aria-controls={open ? bodyId : undefined} onClick={onToggle}>
    <LaneGlyph key="g" item={item} />
    <span key="t" className="fc2-item-text">
      <span key="title" className="fc2-item-title">{rail ? marked(railTitle(item)) : item.title}</span>
      {sub ? <span key="s" className="fc2-item-sub">{rail ? marked(sub) : sub}</span> : null}
      {ctx ? <span key="c" className="fc2-item-ctx">{ctx}</span> : null}
    </span>
    {CHEVRON}
  </button>
}

/** Opens an item's unit in the sidebar (its Signal Spine, scrolled into view); never navigates. */
export type ShowUnit = (workstream: string, unitKey: string) => void

/** On the page an item's served actions have one owner, its row (`ItemActions`), so its opened card offers none. */
const onRow = (): readonly ActionV2[] => []
/** In the rail a needs-you item's served actions sit on its closed row and, opened, in its card after the brief (one
 * owner at a time); other lanes act in `Work`. */
const railActions = (item: InboxItemV2): readonly ActionV2[] => (laneOf(item) === 'needs_you' ? item.actions : [])

/** The rail item's expanded body: its intervention card (the rail variant: its actions after the brief, no draft
 * outside Needs you; opening it reads its detail; a reveal's `focus` goes to its first draft, else its first action),
 * then `Show unit` and the one way out (`↗`). A maintenance item shows its gate in `Work`, where its actions live. */
function RailDetail({ ctx, item, onShowUnit, focus }: { ctx: PluginContext; item: InboxItemV2; onShowUnit: ShowUnit | undefined; focus: unknown }) {
  const { workstream, unit_key: unitKey } = item
  const lane = laneOf(item)
  return <>
    <InterventionCard key="card" ctx={ctx} item={item} variant="rail" actions={railActions} focus={focus} />
    <div key="links" className="fc2-links">
      {onShowUnit && workstream && unitKey && lane !== 'maintenance'
        ? <button key="unit" type="button" className="fc2-link" data-action="show-unit" onClick={() => onShowUnit(workstream, unitKey)}>{'Show unit'}</button>
        : null}
      <NavLink key="open" href={itemHref(item)}>{lane === 'handled' ? 'Open in Inspector' : 'Action in dashboard'}</NavLink>
    </div>
  </>
}

/** With any served action, the item has an action control to focus (draft buttons sit in the opened item). */
const hasActionControl = (item: InboxItemV2) => item.actions.length > 0
/** In the rail only a closed needs-you row shows its actions (opened, its card does; maintenance actions live in
 * `Work`). */
const showsActions = (item: InboxItemV2, rail: boolean, open: boolean) => !rail || (laneOf(item) === 'needs_you' && !open)
/** A reveal focuses the first control in front: an opened rail item's card control (`revealControl`), else a row
 * action, else the head. */
function headTakesReveal(item: InboxItemV2, rail: boolean, open: boolean): boolean {
  if (rail && open) return revealControl(item, railActions(item), true) === null
  return !(showsActions(item, rail, open) && hasActionControl(item))
}

interface ActionsProps { ctx: PluginContext; item: InboxItemV2; rail: boolean; focus: unknown }

/** The served actions; in the rail compact, the first takes `focus`. */
function ItemActions({ ctx, item, rail, focus }: ActionsProps) {
  if (!hasActionControl(item)) return null
  const density = rail ? 'compact' : 'regular'
  const target = rail ? item.title : undefined
  return <div className="fc2-item-act">
    {item.actions.map((a, i) => <ActionControl key={actionId(a)} ctx={ctx} action={a} density={density} target={target} focus={i === 0 ? focus : undefined} />)}
  </div>
}

export interface InboxItemProps {
  ctx: PluginContext
  item: InboxItemV2
  open: boolean
  onToggle: () => void
  taxonomy: TaxonomyResponse | undefined
  /** `rail`: the sidebar's flat item (compact actions inline under the title; only needs-you items act). */
  variant?: 'page' | 'rail'
  /** Truthy (and changed): the item's first action (else its head) scrolls into view and takes focus (a sidebar reveal). */
  focus?: unknown
  /** A sidebar reveal's handles on this row and its head, to check where focus landed. */
  rowRef?: RefObject<HTMLLIElement | null>
  headRef?: RefObject<HTMLButtonElement | null>
  /** Rail only: `Show unit` in the expanded body of an item that names a unit. */
  onShowUnit?: ShowUnit
}

/** One inbox row: title, sentence, context, chips and its served `actions[]`; expanding shows the detail and its link. */
export function InboxItem({ ctx, item, open, onToggle, taxonomy, variant = 'page', focus, rowRef, headRef, onShowUnit }: InboxItemProps) {
  const bodyId = `fc2-ib-${domSafe(item.id)}`
  const rail = variant === 'rail'
  return <li ref={rowRef} className="fc2-item" data-variant={variant} data-id={item.id} data-kind={item.kind} data-needs={item.needs_you ? 'true' : 'false'} data-lane={laneOf(item)} data-open={open ? 'true' : 'false'}>
    <div key="main" className="fc2-item-main">
      <div key="lead" className="fc2-item-lead">
        <ItemHead key="head" item={item} open={open} bodyId={bodyId} onToggle={onToggle} rail={rail} focus={headTakesReveal(item, rail, open) ? focus : undefined} headRef={headRef} taxonomy={taxonomy} />
        {rail ? null : <Chips key="chips" item={item} taxonomy={taxonomy} />}
      </div>
      {rail ? <Reason key="reason" item={item} /> : null}
      {showsActions(item, rail, open) ? <ItemActions key="act" ctx={ctx} item={item} rail={rail} focus={focus} /> : null}
    </div>
    {open ? <div key="body" className="fc2-item-body" id={bodyId}>{rail ? <RailDetail ctx={ctx} item={item} onShowUnit={onShowUnit} focus={focus} /> : <><InterventionCard key="card" ctx={ctx} item={item} actions={onRow} /><ItemLinks key="links" ctx={ctx} item={item} /></>}</div> : null}
  </li>
}
