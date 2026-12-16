// The sidebar's pinned `Needs you` stack and its closed `Being handled · N` and `Maintenance · N` disclosures: the
// shared inbox item in its rail variant, every served action inline in the stack (V1: title + actions; the sentence
// and context open with the item). Lanes, membership (`in_session`) and counts are served; the rail only groups and
// folds them.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { FocusEvent, RefObject } from 'react'
import { usePinnedHeight } from '../../api/host'
import type { RailFocus, RailScope } from '../../api/host'
import { useEffect, useRef, useState } from '../../api/runtime'
import { Disclosure } from '../../components/Disclosure'
import type { InboxItemV2, TaxonomyResponse } from '../../types/api.generated'
import { InboxItem } from '../inbox/InboxItem'
import type { ShowUnit } from '../inbox/InboxItem'

/** Items shown per group before `N more` folds the rest. */
export const NEEDS_FOLD = 3

interface Group { readonly key: string; readonly label: string | null; readonly items: readonly InboxItemV2[] }

/** `In this chat` then `Other chats` when the server marked membership; otherwise one unlabelled group. */
function groupsOf(items: readonly InboxItemV2[], grouped: boolean): Group[] {
  if (!grouped) return [{ key: 'all', label: null, items }]
  const mine = items.filter(i => i.in_session === true)
  const other = items.filter(i => i.in_session !== true)
  return [{ key: 'mine', label: 'In this chat', items: mine }, { key: 'other', label: 'Other chats', items: other }].filter(g => g.items.length > 0)
}

/** True when the server marked chat membership on this list (global scope with a focused chat). */
export const isMarked = (rows: readonly { in_session: boolean | null }[]): boolean => rows.some(r => typeof r.in_session === 'boolean')

/** The open item ids (any number at once), one set for every lane and kept by the rail's owner (`ctx.storage`), so an
 * opened card stays open across a list refresh, a remount and a move between lanes. */
export interface OpenItems { has: (id: string) => boolean; toggle: (id: string) => void; add: (id: string) => void }

/** A reveal opens a blocked card's intervention card (its response is in there); a gate's actions stay on its row,
 * any open form and typed text kept. */
const opensOnReveal = (item: InboxItemV2) => item.kind === 'reply_blocked'

interface ItemsProps {
  ctx: PluginContext
  taxonomy: TaxonomyResponse | null
  /** A pending sidebar reveal: its item is unfolded, scrolled into view and its first action focused. */
  reveal: RailFocus | null
  /** The revealed item's row and head, so its consumption can check where focus landed. */
  revealRefs: RevealRefs
  /** `Show unit`: opens the item's unit in place. */
  onShowUnit: ShowUnit
  open: OpenItems
}

interface RevealRefs { readonly row: RefObject<HTMLLIElement | null>; readonly head: RefObject<HTMLButtonElement | null> }

function GroupRows({ ctx, taxonomy, reveal, revealRefs, onShowUnit, group, open }: ItemsProps & { group: Group }) {
  const [unfolded, setUnfolded] = useState(false)
  const all = group.items
  const revealAt = reveal === null ? -1 : all.findIndex(i => i.id === reveal.itemId)
  const showAll = unfolded || revealAt >= NEEDS_FOLD
  // A revealed item past the fold keeps the group open after the request is consumed.
  useEffect(() => { if (revealAt >= NEEDS_FOLD) setUnfolded(true) }, [revealAt])
  const shown = showAll ? all : all.slice(0, NEEDS_FOLD)
  return <>
    {group.label === null ? null : <li key="h" className="fc2-rail-group" role="presentation">{group.label}</li>}
    {shown.map(i => <InboxItem key={i.id} ctx={ctx} item={i} variant="rail" open={open.has(i.id) || (i.id === reveal?.itemId && opensOnReveal(i))} onToggle={() => open.toggle(i.id)} taxonomy={taxonomy ?? undefined} onShowUnit={onShowUnit}
      {...(i.id === reveal?.itemId ? { focus: reveal.at, rowRef: revealRefs.row, headRef: revealRefs.head } : {})} />)}
    {all.length > NEEDS_FOLD ? <li key="fold" className="fc2-needs-fold">
        <button type="button" className="fc2-link" data-action="fold-needs" aria-expanded={showAll ? 'true' : 'false'} onClick={() => setUnfolded(!showAll)}>
          {showAll ? 'Show fewer' : `${all.length - NEEDS_FOLD} more`}
        </button>
      </li> : null}
  </>
}

interface StackProps extends Omit<ItemsProps, 'revealRefs'> {
  items: readonly InboxItemV2[]
  scope: RailScope
  /** Served `summary.outside_need_you_count` (session scope): `N more in other chats` switches scope in place. */
  outside: number | null
  onOtherChats: () => void
  /** The reveal (`at`) a fresh inbox read confirmed absent from this scope: it expires instead of waiting. */
  absent: number | null
  /** Consumes the reveal, once its item rendered here and took focus, or once it was confirmed absent. */
  onRevealed: () => void
}

/** `N more in other chats` / `N need you in other chats`: a scope switch, never a navigation. */
function OtherChats({ text, onOtherChats }: { text: string; onOtherChats: () => void }) {
  return <button type="button" className="fc2-link" data-action="other-chats" onClick={onOtherChats}>{text}</button>
}

/**
 * Real DOM focus inside the revealed row: kept when one of its controls already holds it (its own effect focused it),
 * else moved to the row's head (a disabled or missing action control cannot take it), so a reveal never leaves focus
 * outside the item.
 */
export function focusInside(row: { contains?: (other: Node | null) => boolean } | null, head: { focus?: () => void } | null, active: Node | null | undefined): void {
  if (typeof row?.contains !== 'function' || row.contains(active ?? null)) return
  head?.focus?.()
}

/**
 * Consume a reveal once its item is in `items` (so rendered, unfolded, scrolled and focused by its own effects, real
 * focus then checked inside its row) or confirmed absent; a stale list without the item keeps it pending. Consumed a
 * task later, after those effects ran (effect order across components is not relied upon).
 */
function useConsumeReveal(reveal: RailFocus | null, items: readonly InboxItemV2[], absent: number | null, onRevealed: () => void): RevealRefs {
  const consumeRef = useRef(onRevealed)
  const row = useRef<HTMLLIElement | null>(null)
  const head = useRef<HTMLButtonElement | null>(null)
  useEffect(() => { consumeRef.current = onRevealed })
  const at = reveal?.at ?? null
  const found = reveal !== null && items.some(i => i.id === reveal.itemId)
  useEffect(() => {
    if (at === null || !(found || absent === at)) return undefined
    const t = setTimeout(() => {
      if (found) focusInside(row.current, head.current, globalThis.document?.activeElement)
      consumeRef.current()
    }, 0)
    return () => { clearTimeout(t) }
  }, [at, found, absent])
  return { row, head }
}

/** A revealed blocked card renders open at once (`GroupRows`) and joins the open items, so it stays open after the
 * reveal is consumed. */
function useRevealOpens(reveal: RailFocus | null, items: readonly InboxItemV2[], open: OpenItems) {
  const addRef = useRef(open.add)
  useEffect(() => { addRef.current = open.add })
  const id = reveal !== null && items.some(i => i.id === reveal.itemId && opensOnReveal(i)) ? reveal.itemId : null
  const at = reveal?.at ?? null
  useEffect(() => { if (id !== null) addRef.current(id) }, [id, at])
}

/** A control focused inside the capped stack scrolls into the stack's visible box (also when a renderer restores the
 * focus after rebuilding the stack, which resets its inner scroll). */
const keepFocusedInView = (e: FocusEvent) => {
  const el = e.target as { scrollIntoView?: (o?: ScrollIntoViewOptions) => void }
  el.scrollIntoView?.({ block: 'nearest' })
}

/**
 * The pinned `Needs you` stack (first block of the sidebar at every width), stuck under the top bar while the rail
 * scrolls; past half the pane it scrolls inside itself. Empty, it renders nothing, except in
 * `This chat` when other chats serve needs-you items: one quiet `N need you in other chats` scope switch.
 */
export function NeedsStack({ items, scope, outside, onOtherChats, absent, onRevealed, ...rest }: StackProps) {
  const revealRefs = useConsumeReveal(rest.reveal, items, absent, onRevealed)
  useRevealOpens(rest.reveal, items, rest.open)
  const pin = usePinnedHeight('--fc2-needs-h')
  const others = scope === 'session' && outside !== null && outside > 0 ? outside : 0
  if (items.length === 0) {
    return others === 0 ? null : <p className="fc2-rail-calm" data-note="needs"><OtherChats text={`${others} need you in other chats`} onOtherChats={onOtherChats} /></p>
  }
  return <section ref={pin} className="fc2-needs" aria-labelledby="fc2-needs-h" data-note="needs" onFocus={keepFocusedInView}>
    <h3 key="h" id="fc2-needs-h" className="fc2-needs-h">{'Needs you'}</h3>
    <ul key="l" className="fc2-items">
      {groupsOf(items, scope === 'global' && isMarked(items)).map(g => <GroupRows key={g.key} {...rest} revealRefs={revealRefs} group={g} />)}
    </ul>
    {others === 0 ? null : <div key="o" className="fc2-needs-fold"><OtherChats text={`${others} more in other chats`} onOtherChats={onOtherChats} /></div>}
  </section>
}

interface QuietProps {
  ctx: PluginContext
  items: readonly InboxItemV2[]
  taxonomy: TaxonomyResponse | null
  onShowUnit: ShowUnit
  open: OpenItems
  /** The open lane disclosures (kept by the rail's owner, like `open`). */
  lanes: OpenItems
}

/** `Being handled · N`: closed by default; each row its served sentence and no action (`Show unit` opens its unit). */
export function BeingHandled(p: QuietProps) {
  return <QuietLane {...p} lane="handled" label="Being handled" />
}

/** `Maintenance · N`: closed by default, one step quieter; each row its served `lane_reason` and no action (its
 * actions live in `Work`, `Open in Work ↗`). */
export function Maintenance(p: QuietProps) {
  return <QuietLane {...p} lane="maintenance" label="Maintenance" />
}

const QUIET_ID = { handled: 'fc2-handled-list', maintenance: 'fc2-maintenance-list' } as const

/** One closed lane disclosure; absent when its served lane is empty. */
function QuietLane({ ctx, items, taxonomy, onShowUnit, open, lanes, lane, label }: QuietProps & { lane: keyof typeof QUIET_ID; label: string }) {
  if (items.length === 0) return null
  return <div className="fc2-handled" data-note={lane} data-lane={lane === 'maintenance' ? lane : undefined}>
    <Disclosure id={QUIET_ID[lane]} summary={`${label} · ${items.length}`} open={lanes.has(lane)} onToggle={() => lanes.toggle(lane)}>
      <ul className="fc2-items fc2-handled-list">
        {items.map(i => <InboxItem key={i.id} ctx={ctx} item={i} variant="rail" open={open.has(i.id)} onToggle={() => open.toggle(i.id)} taxonomy={taxonomy ?? undefined} onShowUnit={onShowUnit} />)}
      </ul>
    </Disclosure>
  </div>
}
