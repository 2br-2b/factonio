// One coherent snapshot of an opened intervention card. The list (`GET /v2/inbox`) and the detail
// (`GET /v2/inbox/{item_id}`) are read independently, and an item id is stable across a card's runs, so they can
// describe different requests. The list is authoritative: the card always renders the list's item, and the detail
// adds supporting material only. Reads are matched by their served `request_key`, never by served wording or by when
// they were read; a detail of another request is dropped and read again a bounded number of times (`retryDelay`), and
// a detail is never shown when either read serves no key. Each item's last good detail of its listed request, and its
// card's open disclosures, outlive the card (`cardMemory`), so a remount or a refresh that drops cached data keeps them.
import { useEffect, useQueryClient, useState } from '../../api/runtime'
import { v2Key } from '../../api/v2'
import type { InboxItemV2, InterventionDetailResponse } from '../../types/api.generated'

/** Which page of earlier blocks (`prior_before`) and of one block's decisions (`decisions_before`) is shown. */
export interface Cursor { readonly prior: string | null; readonly decisions: string | null }

/** A failed refresh, shown in place (`retry`: read again). */
export interface DetailError { readonly message: string; readonly retry: () => void }

/** `unkeyed`: a detail was read but cannot be matched to the listed request (`reconcile`), so none is shown. */
export type DetailState =
  | { readonly state: 'off' | 'loading' | 'closed' | 'unkeyed' }
  | { readonly state: 'error' } & DetailError
  /** `at`: when `data` was read; `error`: its last refresh failed (`data` is the last good read); `stale`: paused feed. */
  | { readonly state: 'ready'; readonly data: InterventionDetailResponse; readonly at: number; readonly error: DetailError | null; readonly stale: boolean; readonly cursor: Cursor; readonly page: (c: Cursor) => void }

/** An item's served content without its placement (the list's scope decides that): what a re-check result is for. */
export const itemSig = (item: InboxItemV2): string =>
  JSON.stringify({ ...item, needs_you: null, lane: null, lane_reason: null, in_session: null })

/** A served `request_key` (null: none, or not a non-empty string). */
const key = (value: unknown): string | null => (typeof value === 'string' && value !== '' ? value : null)

/** The served `request_key` of an item (null: no stable identity, or an older backend that serves none). */
export const keyOf = (item: InboxItemV2 | null | undefined): string | null => key(item?.intervention?.request_key)

/** The served `request_key` of a detail: its item's, else the response's. */
export const detailKey = (d: InterventionDetailResponse): string | null => keyOf(d.item) ?? key(d.request_key)

/** A good detail read of the request `key` (null: none served), of page `page`, read at `at`. */
export interface Good { readonly key: string | null; readonly page: string; readonly data: InterventionDetailResponse; readonly at: number }

export type Open = Readonly<Record<string, boolean>>

/**
 * What one item's card keeps across remounts: its latest good detail read (`good`, of any request: `reconcile` shows
 * it only while its key is the listed one), the listed request it was kept under (`listed`) and its open disclosures.
 */
export interface CardMemory { good: Good | null; listed: string | null; open: Open }

/** Items remembered per `register(ctx)`, the most recently used kept. */
export const MEMORY_MAX = 64
const memories = new WeakMap<object, Map<string, CardMemory>>()
const blank = (): CardMemory => ({ good: null, listed: null, open: {} })

/** The memory of item `id` under this plugin context (a fresh, unshared one without a context object). */
export function cardMemory(ctx: unknown, id: string): CardMemory {
  if (typeof ctx !== 'object' || ctx === null) return blank()
  let all = memories.get(ctx)
  if (all === undefined) {
    all = new Map()
    memories.set(ctx, all)
  }
  const kept = all.get(id) ?? blank()
  all.delete(id)
  all.set(id, kept)
  for (const old of all.keys()) {
    if (all.size <= MEMORY_MAX) break
    all.delete(old)
  }
  return kept
}

/** The remembered read shown while a refresh loads or fails: the latest one of `page`, kept under the listed request
 * `listed` (`reconcile` then shows it only when it is of that request; another one stays withheld and is read again). */
export const recall = (memory: CardMemory, listed: string | null, page: string): Good | null => {
  const good = memory.good
  return good !== null && memory.listed === listed && good.page === page ? good : null
}

/**
 * Remember `fresh` (the query's data, if any) as the latest read; forget the kept read once the list serves another
 * request (`listed`) or the item closed (`gone`, a 404). Nothing else clears it: a refresh that loads, fails or drops
 * cached data keeps it.
 */
export function remember(memory: CardMemory, listed: string | null, fresh: Good | null, gone: boolean): void {
  if (gone || memory.listed !== listed) memory.good = null
  memory.listed = listed
  if (!gone && fresh !== null) memory.good = fresh
}

/** A card's open disclosures, kept in its item's memory so they survive a remount. */
export function useOpenDiscs(ctx: unknown, id: string): readonly [Open, (next: (o: Open) => Open) => void] {
  const memory = cardMemory(ctx, id)
  const [open, setOpen] = useState<Open>(memory.open)
  const update = (next: (o: Open) => Open) => {
    memory.open = next(memory.open)
    setOpen(memory.open)
  }
  return [open, update]
}

/**
 * The card's read state: `idle` (no detail is read), `loading`, `settled` (the detail is of the listed request),
 * `unkeyed` (a read serves no key, so nothing says the detail is of the listed request: it is never shown and never
 * read again), `mismatch` (the detail is of another request: dropped, read again) and `error` (the detail could not be
 * read; its last good read, if any, stays shown with the error).
 */
export type ReadState = 'idle' | 'loading' | 'settled' | 'unkeyed' | 'mismatch' | 'error'

export interface Snapshot {
  /** The item every part of the card renders: always the list's. */
  readonly item: InboxItemV2
  /** Its supporting material: a detail of another request is never shown. */
  readonly detail: DetailState
  readonly state: ReadState
  /** No detail of another request: nothing is read again. */
  readonly settled: boolean
  /** While not `settled`: the two keys that differ (a new pair starts the bounded reads again). */
  readonly pair: string | null
}

const LOADING: DetailState = { state: 'loading' }
const UNKEYED: DetailState = { state: 'unkeyed' }

const stateOf = (detail: DetailState): ReadState => {
  if (detail.state === 'ready') return detail.error === null ? 'settled' : 'error'
  return detail.state === 'off' || detail.state === 'closed' ? 'idle' : detail.state
}

/**
 * The snapshot of the list's `item` and `detail`. They describe one request if and only if both serve a non-null,
 * equal `request_key`: only then is the detail shown. When either serves none (an older backend, no stable identity)
 * the detail is withheld (`unkeyed`) and not read again; when the keys differ, it is dropped (shown as loading, or
 * its error) and read again. The headline, options and drafts are the list's in every case.
 */
export function reconcile(item: InboxItemV2, detail: DetailState): Snapshot {
  if (detail.state !== 'ready') return { item, detail, state: stateOf(detail), settled: true, pair: null }
  const listed = keyOf(item)
  const served = detailKey(detail.data)
  if (listed === null || served === null) return { item, detail: UNKEYED, state: 'unkeyed', settled: true, pair: null }
  if (listed === served) return { item, detail, state: stateOf(detail), settled: true, pair: null }
  const dropped: DetailState = detail.error === null ? LOADING : { state: 'error', ...detail.error }
  return { item, detail: dropped, state: 'mismatch', settled: false, pair: `${listed} ${served}` }
}

/** Back-off before each read of one disagreement after the first (immediate) one; then the card stops reading. */
export const BACKOFF_MS: readonly number[] = [1000, 2000, 4000]

/** The delay before read `attempt` (0-based) of one disagreement; null once the cap is reached. */
export const retryDelay = (attempt: number): number | null => (attempt === 0 ? 0 : BACKOFF_MS[attempt - 1] ?? null)

export interface CardSnapshot extends Snapshot {
  /** The detail stayed of another request after every read: the card says so until a read ends it. */
  readonly stillUpdating: boolean
  /** A post for this snapshot succeeded (a re-check): the post itself refreshes the list and the detail once. */
  readonly onPosted: () => void
}

/**
 * `reconcile` for one card, plus its one read machine. A detail of another request is read again at once, again after
 * each `BACKOFF_MS` step while the same two keys differ, then no more (`stillUpdating`); another pair of keys, or the
 * same pair after the keys agreed, starts over. Nothing else reads: an agreeing read, a re-render or a cache update
 * never does. A detail read in flight
 * (`detailBusy`), or the refresh a successful post started (`onPosted`), stands for the read, so the card never starts
 * a second request beside it.
 */
export function useSnapshot(item: InboxItemV2, detail: DetailState, detailBusy: boolean): CardSnapshot {
  const client = useQueryClient()
  const snap = reconcile(item, detail)
  const { pair } = snap
  const [tries, setTries] = useState<{ readonly pair: string | null; readonly n: number }>({ pair: null, n: 0 })
  const attempt = tries.pair === pair ? tries.n : 0
  // Agreeing keys (the only snapshot whose detail is ready) end the disagreement: a later one gets a fresh budget.
  const agreed = snap.detail.state === 'ready'
  useEffect(() => { if (agreed && tries.pair !== null) setTries({ pair: null, n: 0 }) }, [agreed, tries.pair])
  // A successful post already reads the detail again, until the card's next read (a post whose refresh agreed only
  // delays a later disagreement's first read to its first back-off).
  const [posted, setPosted] = useState(false)
  useEffect(() => {
    if (pair === null) return undefined
    const delay = retryDelay(attempt)
    if (delay === null) return undefined
    const read = () => {
      if (!posted && !detailBusy) void client.invalidateQueries({ queryKey: v2Key('inbox', 'item', item.id) })
      setPosted(false)
      setTries({ pair, n: attempt + 1 })
    }
    if (delay === 0) {
      read()
      return undefined
    }
    const timer = setTimeout(read, delay)
    return () => { clearTimeout(timer) }
  }, [client, pair, attempt, posted, detailBusy, item.id])
  const onPosted = () => { setPosted(true) }
  return { ...snap, stillUpdating: pair !== null && retryDelay(attempt) === null, onPosted }
}
