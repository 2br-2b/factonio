import type { HostComposer, PluginContext, ReadableAtom } from '@hermes/plugin-sdk'
import { canonicalParam, safeHttpsUrl } from '../pure/formatters'
import { PANE_ID, ROUTE_PATH } from '../pure/constants'
import { host, useEffect, useRef, useState } from './runtime'

const NO_FOCUSED_SESSION: ReadableAtom<string | null> = { get: () => null, subscribe: () => () => undefined }

// The focused stored session atom; an older or minimal host without `host.state` reads as unfocused.
export const focusedSessionAtom = (): ReadableAtom<string | null> => host.state?.focusedStoredSessionId ?? NO_FOCUSED_SESSION

const currentRoute = (): string => {
  try {
    const loc = globalThis.location
    return `${String(loc?.search ?? '')}${String(loc?.hash ?? '')}`
  } catch { return '' }
}

type RouteListener = (value: string) => void

/**
 * The page route as a host-compatible atom (`useValue(ROUTE)` re-renders on a route change). The host's
 * `useValue` is nanostores' `useStore`, which reads `value` and calls `listen`, so both are served.
 * shortcut: only `hashchange` / `popstate` are seen; a host `history.pushState` to another `/factonio` query
 * stays invisible until the SDK serves a route atom of its own.
 */
export const ROUTE: ReadableAtom<string> & { readonly value: string; listen(listener: RouteListener): () => void } = {
  get: currentRoute,
  get value() { return currentRoute() },
  listen(listener) {
    const target = globalThis as { addEventListener?: unknown; removeEventListener?: unknown }
    if (typeof target.addEventListener !== 'function' || typeof target.removeEventListener !== 'function') return () => undefined
    const on = () => listener(currentRoute())
    globalThis.addEventListener('hashchange', on)
    globalThis.addEventListener('popstate', on)
    return () => {
      globalThis.removeEventListener('hashchange', on)
      globalThis.removeEventListener('popstate', on)
    }
  },
  subscribe(listener) {
    listener(currentRoute())
    return ROUTE.listen(listener)
  },
}

// `?workstream=` from the hash route (`#/factonio?workstream=…`) or the plain search string; a deep link
// naming only the historical `legacy` key (`?tenant=`) still resolves.
export function routeQueryParam(name: string, legacy: string = name) {
  try {
    const loc = globalThis.location
    const hash = String(loc?.hash || '')
    const q = hash.includes('?') ? hash.slice(hash.indexOf('?') + 1) : String(loc?.search || '').replace(/^\?/, '')
    return canonicalParam(new URLSearchParams(q), name, legacy)
  } catch {
    return null
  }
}

// Factonio right-sidebar tab (docked in the Files tab strip); older hosts open the page instead.
export function revealSidebar() {
  if (typeof host.revealPane === 'function') host.revealPane(PANE_ID)
  else host.navigate(ROUTE_PATH)
}

/** The sidebar's scope: the focused chat, or every chat. */
export const RAIL_SCOPES = ['session', 'global'] as const
export type RailScope = (typeof RAIL_SCOPES)[number]

/** A pending "reveal this item in the sidebar" request (`ctx.storage` key `rail.focus`), consumed once by the rail. */
export interface RailFocus { readonly itemId: string; readonly scope: RailScope; readonly at: number }
export const RAIL_FOCUS_KEY = 'rail.focus'

const railFocusListeners = new Set<() => void>()

function isRailFocus(v: unknown): v is RailFocus {
  if (typeof v !== 'object' || v === null) return false
  const { itemId, scope, at } = v as Record<string, unknown>
  return typeof itemId === 'string' && itemId.trim() !== '' && RAIL_SCOPES.includes(scope as RailScope) && typeof at === 'number' && Number.isFinite(at)
}

/** The stored focus request, or null when absent or malformed. */
export function readRailFocus(ctx: PluginContext): RailFocus | null {
  try {
    const v: unknown = typeof ctx?.storage?.get === 'function' ? ctx.storage.get<unknown>(RAIL_FOCUS_KEY, null) : null
    return isRailFocus(v) ? { itemId: v.itemId, scope: v.scope, at: v.at } : null
  } catch { return null }
}

export function clearRailFocus(ctx: PluginContext): void {
  try {
    if (typeof ctx?.storage?.set === 'function') ctx.storage.set(RAIL_FOCUS_KEY, null)
  } catch { /* storage is best-effort */ }
}

/** Called whenever `revealItem` stores a new request (a mounted rail reads it at once). */
export function onRailFocus(listener: () => void): () => void {
  railFocusListeners.add(listener)
  return () => { railFocusListeners.delete(listener) }
}

/**
 * Reveal one inbox item in the Factonio sidebar: store `{itemId, scope, at}` under `rail.focus`, then reveal the
 * pane; the rail switches scope, scrolls the item into view and focuses its first action. A host that cannot
 * reveal panes opens the item on the page instead.
 */
export function revealItem(ctx: PluginContext, itemId: string, scope: RailScope): 'revealed' | 'navigated' {
  if (typeof host.revealPane !== 'function') {
    host.navigate(`${ROUTE_PATH}?${new URLSearchParams({ tab: 'work', item: itemId }).toString()}`)
    return 'navigated'
  }
  try {
    if (typeof ctx?.storage?.set === 'function') ctx.storage.set(RAIL_FOCUS_KEY, { itemId, scope, at: Date.now() })
  } catch { /* storage is best-effort */ }
  for (const listener of [...railFocusListeners]) listener()
  host.revealPane(PANE_ID)
  return 'revealed'
}

/** A ref whose element scrolls into view and takes focus each time `trigger` (or `also`) changes to a truthy value. */
export function useFocusWhen<T extends { focus?: () => void; scrollIntoView?: (o?: ScrollIntoViewOptions) => void }>(trigger: unknown, also?: unknown) {
  const ref = useRef<T | null>(null)
  const take = (on: unknown) => {
    if (!on) return
    try {
      ref.current?.scrollIntoView?.({ block: 'nearest' })
      ref.current?.focus?.()
    } catch { /* focus is best-effort */ }
  }
  useEffect(() => { take(trigger) }, [trigger])
  useEffect(() => { take(also) }, [also])
  return ref
}

// Only a barrier-clean `https:` URL (`safeHttpsUrl`) is ever opened; anything else is dropped silently.
export function openExternalUrl(ctx: PluginContext, raw: string) {
  const url = safeHttpsUrl(raw)
  if (url === null) return
  const fallback = () => {
    try { globalThis.window?.open?.(url, '_blank', 'noopener,noreferrer') } catch { /* ignore */ }
  }
  if (typeof ctx?.os?.openExternal === 'function') {
    Promise.resolve()
      .then(() => ctx.os.openExternal(url))
      .then(ok => { if (ok === false) fallback() }, fallback)
  } else {
    fallback()
  }
}

// ctx.os clipboard door (feature-detected); a throw or an explicit `false` means not copied.
async function writeOsClipboard(ctx: PluginContext, text: string) {
  try {
    return typeof ctx?.os?.writeClipboard === 'function' ? (await ctx.os.writeClipboard(text)) !== false : false
  } catch { return false }
}

async function writeNavigatorClipboard(text: string) {
  try {
    const clip = globalThis.navigator?.clipboard
    if (typeof clip?.writeText === 'function') {
      await clip.writeText(text)
      return true
    }
  } catch { /* not copied */ }
  return false
}

export async function copyText(ctx: PluginContext, text: string, what: string) {
  const ok = (await writeOsClipboard(ctx, text)) || (await writeNavigatorClipboard(text))
  host.notify(ok ? { kind: 'info', message: `Copied ${what}` } : { kind: 'error', message: `Failed to copy ${what}` })
  return ok
}

type MaybeComposer = Partial<HostComposer> | null | undefined

// insertText first, then setDraft; a throw from either leaves the prompt unplaced.
async function placeInComposer(composer: MaybeComposer, text: string) {
  let placed = false
  try {
    if (typeof composer?.insertText === 'function') placed = (await composer.insertText(null, text, { mode: 'block' })) === true
    if (!placed && typeof composer?.setDraft === 'function') placed = (await composer.setDraft(null, text)) === true
  } catch { placed = false }
  return placed
}

function focusComposer(composer: MaybeComposer) {
  try { if (typeof composer?.focus === 'function') composer.focus(null) } catch { /* focus is best-effort */ }
}

async function prefillComposer(composer: MaybeComposer, text: string) {
  if (!(await placeInComposer(composer, text))) return false
  focusComposer(composer)
  return true
}

const hasComposerPrefill = (composer: MaybeComposer) => typeof composer?.insertText === 'function' || typeof composer?.setDraft === 'function'

// Clipboard fallback for the reply prompt: ctx.os first, then navigator; any throw means not copied.
async function copyReplyPrompt(ctx: PluginContext, text: string) {
  try {
    let copied = typeof ctx?.os?.writeClipboard === 'function' ? (await ctx.os.writeClipboard(text)) !== false : false
    if (!copied && typeof globalThis.navigator?.clipboard?.writeText === 'function') {
      await globalThis.navigator.clipboard.writeText(text)
      copied = true
    }
    return copied
  } catch { return false }
}

export type ReplyPlacement = 'composer' | 'clipboard' | 'failed'

/** Prefill + focus the active composer with `text` (never submits), else copy it to the clipboard. */
export async function prefillReply(ctx: PluginContext, text: string): Promise<ReplyPlacement> {
  if (await prefillComposer(host.composer, text)) return 'composer'
  return (await copyReplyPrompt(ctx, text)) ? 'clipboard' : 'failed'
}

export type MarkStepDoneResult = 'composer' | 'clipboard' | 'submitted' | 'failed'

// `::your-turn` Mark Done: on hosts with a draft API, prefill + focus the composer (never sends) like
// prefillReply, copying to the clipboard when no composer is open; direct submit only on older hosts.
export async function markStepDone(text: string, sessionId: string | null | undefined): Promise<MarkStepDoneResult> {
  const composer: MaybeComposer = host.composer
  if (hasComposerPrefill(composer)) {
    if (await prefillComposer(composer, text)) return 'composer'
    const copied = await writeNavigatorClipboard(text)
    host.notify(copied
      ? { kind: 'info', message: 'No chat composer is open; copied the reply. Paste it into the thread.' }
      : { kind: 'error', message: 'No chat composer is open and the reply could not be copied.' })
    return copied ? 'clipboard' : 'failed'
  }
  try {
    if (typeof composer?.submit === 'function' && composer.submit(sessionId ?? null, text) !== false) return 'submitted'
  } catch { /* fall through to the error notice */ }
  host.notify({ kind: 'error', message: 'Could not send the reply to the chat.' })
  return 'failed'
}

const isAllowedChoice = (v: unknown, allowed: readonly string[]): v is string => typeof v === 'string' && allowed.includes(v)

// Scope + filters persist through the curated ctx.storage door (feature-detected).
export function usePersistedChoice<F extends string | null>(ctx: PluginContext, key: string, allowed: readonly string[], fallback: F) {
  const storage = ctx?.storage
  const [value, setValue] = useState<string | F>(() => {
    let v: unknown = fallback
    try {
      if (typeof storage?.get === 'function') v = storage.get<unknown>(key, fallback)
    } catch {
      v = fallback
    }
    if (v === fallback) return fallback
    return isAllowedChoice(v, allowed) ? v : fallback
  })
  const update = (next: string) => {
    setValue(next)
    try {
      if (typeof storage?.set === 'function') storage.set(key, next)
    } catch { /* storage is best-effort */ }
  }
  return [value, update] as const
}

/** The stored id list under `key`: non-blank strings only, the `cap` most recent; anything else reads as empty. */
function readIds(storage: PluginContext['storage'] | undefined, key: string, cap: number): readonly string[] {
  try {
    const v: unknown = typeof storage?.get === 'function' ? storage.get<unknown>(key, []) : []
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string' && x.trim() !== '').slice(-cap) : []
  } catch { return [] }
}

/** A set of ids persisted through the same ctx.storage door (the `cap` most recently opened kept), read at mount.
 * Each change applies to the latest set, so two changes before the next render both land. */
export function usePersistedSet(ctx: PluginContext, key: string, cap: number) {
  const storage = ctx?.storage
  const [ids, setIds] = useState<readonly string[]>(() => readIds(storage, key, cap))
  const latestRef = useRef(ids)
  const toggle = (id: string) => {
    const cur = latestRef.current
    const next = cur.includes(id) ? cur.filter(x => x !== id) : [...cur, id].slice(-cap)
    latestRef.current = next
    setIds(next)
    try {
      if (typeof storage?.set === 'function') storage.set(key, next)
    } catch { /* storage is best-effort */ }
  }
  const add = (id: string) => { if (!latestRef.current.includes(id)) toggle(id) }
  return { has: (id: string) => ids.includes(id), toggle, add }
}

type Entry<T> = readonly [string, T | null]

/** The stored `[id, choice | null]` pairs under `key`: non-blank ids and allowed choices only, the `cap` most recent. */
function readEntries<T extends string>(storage: PluginContext['storage'] | undefined, key: string, cap: number, allowed: readonly T[]): readonly Entry<T>[] {
  try {
    const v: unknown = typeof storage?.get === 'function' ? storage.get<unknown>(key, []) : []
    if (!Array.isArray(v)) return []
    return v.filter((e: unknown): e is Entry<T> => Array.isArray(e) && e.length === 2 && typeof e[0] === 'string' && e[0].trim() !== ''
      && (e[1] === null || isAllowedChoice(e[1], allowed))).slice(-cap)
  } catch { return [] }
}

/**
 * One id's choice (or `null`: chosen none) in a map persisted through the same ctx.storage door as `[id, choice]`
 * pairs, the `cap` most recently set kept; `undefined` while nothing is stored. Writes re-read storage, so the
 * components sharing `key` never overwrite each other; setting `undefined` forgets the id.
 */
export function usePersistedEntry<T extends string>(ctx: PluginContext, key: string, id: string, cap: number, allowed: readonly T[]) {
  const storage = ctx?.storage
  const [value, setValue] = useState<T | null | undefined>(() => readEntries(storage, key, cap, allowed).find(e => e[0] === id)?.[1])
  const update = (next: T | null | undefined) => {
    setValue(next)
    const rest = readEntries(storage, key, cap, allowed).filter(e => e[0] !== id)
    try {
      if (typeof storage?.set === 'function') storage.set(key, next === undefined ? rest : [...rest, [id, next]].slice(-cap))
    } catch { /* storage is best-effort */ }
  }
  return [value, update] as const
}
