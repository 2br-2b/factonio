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
import type { ActionV2, InboxItemV2, TaxonomyResponse } from '../../types/api.generated'
import { NavLink } from '../rail/NavLink'
import { ArchiveWorkstream } from '../rail/WorkstreamMenu'
import { InterventionCard } from './InterventionCard'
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

interface HeadProps { item: InboxItemV2; open: boolean; bodyId: string; onToggle: () => void; rail: boolean; focus: unknown; headRef: RefObject<HTMLButtonElement | null> | undefined }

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

/** Under the title: the served `lane_reason` of a maintenance item, else the served sentence; none on a rail
 * needs-you head (V1: title + actions only). */
function headSub(item: InboxItemV2, rail: boolean): string | null {
  const lane = laneOf(item)
  if (lane === 'maintenance') return item.lane_reason || item.sentence
  return rail && lane === 'needs_you' ? null : item.sentence
}

/** The served context under a closed page item (the rail shows it in the expanded body). */
const headCtx = (item: InboxItemV2, open: boolean, rail: boolean) => (open || rail ? null : item.context)

/** The toggle row; an opened (routed) item scrolls into view and takes focus on its head, once per opening (or per
 * `focus`, a reveal of an item without an action control). In the
 * rail a needs-you head is the title alone (V1: sentence, context and kind · repository · age open with the item);
 * a being-handled head keeps its served sentence. */
function ItemHead({ item, open, bodyId, onToggle, rail, focus, headRef }: HeadProps) {
  const ref = useFocusWhen<HTMLButtonElement>(open, focus)
  const attach = (el: HTMLButtonElement | null) => {
    ref.current = el
    if (headRef) headRef.current = el
  }
  const sub = headSub(item, rail)
  const ctx = headCtx(item, open, rail)
  return <button ref={attach} type="button" className="fc2-item-head" data-action="toggle-item" aria-expanded={open ? 'true' : 'false'} aria-controls={open ? bodyId : undefined} onClick={onToggle}>
    <LaneGlyph key="g" item={item} />
    <span key="t" className="fc2-item-text">
      <span key="title" className="fc2-item-title">{item.title}</span>
      {sub ? <span key="s" className="fc2-item-sub">{sub}</span> : null}
      {ctx ? <span key="c" className="fc2-item-ctx">{ctx}</span> : null}
    </span>
    {CHEVRON}
  </button>
}

/** Opens an item's unit in the sidebar (its Signal Spine, scrolled into view); never navigates. */
export type ShowUnit = (workstream: string, unitKey: string) => void

/** An item's served actions have one owner, its row (`ItemActions`, as on the closed row), so its opened card offers none. */
const onRow = (): readonly ActionV2[] => []

/** The rail item's expanded body: a needs-you item's intervention card (its full brief before any draft; opening it
 * reads its detail), else the served context and chips; then `Show unit` and the one way out (`↗`). A maintenance item
 * shows its gate in `Work`, where its actions live. */
function RailDetail({ ctx, item, taxonomy, onShowUnit }: { ctx: PluginContext; item: InboxItemV2; taxonomy: TaxonomyResponse | undefined; onShowUnit: ShowUnit | undefined }) {
  const { workstream, unit_key: unitKey } = item
  const lane = laneOf(item)
  return <>
    {lane === 'needs_you'
      ? <InterventionCard key="card" ctx={ctx} item={item} variant="rail" actions={onRow} />
      : [item.context && item.context !== item.sentence ? <p key="c" className="fc2-item-context">{item.context}</p> : null,
        <Chips key="chips" item={item} taxonomy={taxonomy} />]}
    <div key="links" className="fc2-links">
      {onShowUnit && workstream && unitKey && lane !== 'maintenance'
        ? <button key="unit" type="button" className="fc2-link" data-action="show-unit" onClick={() => onShowUnit(workstream, unitKey)}>{'Show unit'}</button>
        : null}
      <NavLink key="open" href={itemHref(item)}>{lane === 'handled' ? 'Open in Inspector' : 'Open in Work'}</NavLink>
    </div>
  </>
}

/** With any served action, the item has an action control to focus (draft buttons sit in the opened item). */
const hasActionControl = (item: InboxItemV2) => item.actions.length > 0
/** In the rail only a needs-you item acts (maintenance actions live in `Work`); a reveal of an item with no action
 * control focuses its head. */
const showsActions = (item: InboxItemV2, rail: boolean) => !rail || laneOf(item) === 'needs_you'
const headTakesReveal = (item: InboxItemV2, rail: boolean) => !(showsActions(item, rail) && hasActionControl(item))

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
        <ItemHead key="head" item={item} open={open} bodyId={bodyId} onToggle={onToggle} rail={rail} focus={headTakesReveal(item, rail) ? focus : undefined} headRef={headRef} />
        {rail ? null : <Chips key="chips" item={item} taxonomy={taxonomy} />}
      </div>
      {showsActions(item, rail) ? <ItemActions key="act" ctx={ctx} item={item} rail={rail} focus={focus} /> : null}
    </div>
    {open ? <div key="body" className="fc2-item-body" id={bodyId}>{rail ? <RailDetail ctx={ctx} item={item} taxonomy={taxonomy} onShowUnit={onShowUnit} /> : <><InterventionCard key="card" ctx={ctx} item={item} actions={onRow} /><ItemLinks key="links" ctx={ctx} item={item} /></>}</div> : null}
  </li>
}
