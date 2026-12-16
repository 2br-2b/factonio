// Minimal Bun render harness for src/desktop/ rendered tests (verification code; never bundled).
//
// `mock.module` replaces `react`, `react/jsx-runtime` and `@hermes/plugin-sdk` with in-memory
// stubs before the plugin entry is imported, so components run as plain functions: `expand()`
// renders an element tree into host nodes, hooks keep state per component path across renders
// (setState in a handler shows up on the next `render()`), and queries answer from `queryData`.
// `renderDirty()` re-invokes only components whose state changed (and their subtrees), reusing the
// cached output of clean ancestors, so tests can assert which components a state update re-renders.
// Every mount's effect cleanups run when its test (or describe / file) ends: no leaked intervals.
import { afterAll, mock } from 'bun:test'
import type { PluginContext, PluginContribution, PluginRestOptions, QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'

export type Props = Record<string, unknown>
type Component = (props: Props) => unknown

/** An expanded host element: `type` is a tag name (or `fragment`), children are expanded too. */
export interface HostNode {
  readonly type: string
  readonly props: Props
  readonly key: string | null
}

export interface Hit {
  readonly node: HostNode
  readonly anc: readonly HostNode[]
}

interface Element {
  readonly type: string | Component
  readonly props: Props
  readonly key: string | null
}

// --- hooks ------------------------------------------------------------------------------------

type Deps = readonly unknown[] | undefined
interface DepsSlot { deps: Deps; value?: unknown; cleanup?: (() => void) | undefined }

const sameDeps = (a: Deps, b: Deps): boolean =>
  a !== undefined && b !== undefined && a.length === b.length && a.every((d, i) => Object.is(d, b[i]))

const ownerOf = (slotKey: string): string => slotKey.slice(0, slotKey.lastIndexOf('#'))

/** Path-keyed hook slots persisted across renders of one mount, like React state identity. */
export class Hooks {
  readonly store = new Map<string, unknown>()
  /** Times each component (by function name) was invoked. */
  readonly renderCounts = new Map<string, number>()
  /** Component paths whose state changed since the last render pass. */
  readonly dirty = new Set<string>()
  /** Each component path's last returned element tree, reused by `renderDirty` for clean components. */
  readonly outputs = new Map<string, unknown>()
  private readonly effects = new Set<string>()
  private readonly visited = new Set<string>()
  private pending: (() => unknown)[] = []
  private path = 'root'
  private idx = 0

  private slot(): string {
    return `${this.path}#${this.idx++}`
  }

  useState<T>(init: T | (() => T)): [T, (v: T | ((prev: T) => T)) => void] {
    const k = this.slot()
    if (!this.store.has(k)) this.store.set(k, typeof init === 'function' ? (init as () => T)() : init)
    const set = (v: T | ((prev: T) => T)) => {
      if (!this.store.has(k)) return
      const prev = this.store.get(k) as T
      const next = typeof v === 'function' ? (v as (prev: T) => T)(prev) : v
      if (Object.is(prev, next)) return
      this.store.set(k, next)
      this.dirty.add(ownerOf(k))
    }
    return [this.store.get(k) as T, set]
  }

  useRef<T>(init: T): { current: T } {
    const k = this.slot()
    if (!this.store.has(k)) this.store.set(k, { current: init })
    return this.store.get(k) as { current: T }
  }

  /** Re-run on a deps change, first calling the previous run's cleanup; unmount runs the last cleanup. */
  useEffect(fn: () => unknown, deps?: Deps): void {
    const k = this.slot()
    this.effects.add(k)
    const prev = this.store.get(k) as DepsSlot | undefined
    const slot: DepsSlot = { deps, cleanup: prev?.cleanup }
    this.store.set(k, slot)
    if (prev !== undefined && sameDeps(deps, prev.deps)) return
    this.pending.push(() => {
      slot.cleanup?.()
      const out = fn()
      slot.cleanup = typeof out === 'function' ? out as () => void : undefined
    })
  }

  useMemo<T>(fn: () => T, deps?: Deps): T {
    const k = this.slot()
    const prev = this.store.get(k) as DepsSlot | undefined
    if (prev !== undefined && sameDeps(deps, prev.deps)) return prev.value as T
    const value = fn()
    this.store.set(k, { deps, value })
    return value
  }

  /** Run queued effects after refs are attached (React's commit phase). */
  flush(): void {
    const queue = this.pending
    this.pending = []
    for (const fn of queue) fn()
  }

  private drop(k: string): void {
    const slot = this.store.get(k) as DepsSlot | undefined
    this.store.delete(k)
    if (!this.effects.delete(k)) return
    const cleanup = slot?.cleanup
    if (slot) slot.cleanup = undefined
    cleanup?.()
  }

  /** Drop hook state of components not rendered this pass, running their effect cleanups (unmount). */
  gc(): void {
    for (const k of [...this.store.keys()]) if (!this.visited.has(ownerOf(k))) this.drop(k)
    for (const p of [...this.outputs.keys()]) if (!this.visited.has(p)) this.outputs.delete(p)
    this.visited.clear()
  }

  /** Unmount everything: run every effect cleanup and forget all state. */
  unmount(): void {
    this.pending = []
    for (const k of [...this.store.keys()]) this.drop(k)
    this.outputs.clear()
    this.dirty.clear()
  }

  /** Count one invocation of the component `name`. */
  rendered(name: string): void {
    this.renderCounts.set(name, (this.renderCounts.get(name) ?? 0) + 1)
  }

  enter(path: string): [string, number] {
    const prev: [string, number] = [this.path, this.idx]
    this.path = path
    this.idx = 0
    this.visited.add(path)
    return prev
  }

  leave(prev: [string, number]): void {
    [this.path, this.idx] = prev
  }
}

// --- mocked host modules ------------------------------------------------------------------------

export interface QueryResult {
  data?: unknown
  isLoading?: boolean
  isError?: boolean
  error?: unknown
  refetch?: () => unknown
  dataUpdatedAt?: number
}
export type QueryAnswer = QueryResult | ((opts: UseQueryOptions<unknown>) => QueryResult)

export interface RecordedQuery {
  readonly key: QueryKey
  readonly enabled: boolean
  readonly fn: UseQueryOptions<unknown>['queryFn']
  readonly interval: UseQueryOptions<unknown>['refetchInterval']
}

export interface FakeQueryClient {
  readonly invalidated: string[]
  invalidateQueries(filters: { queryKey: QueryKey }): Promise<void>
}

const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }

/** Mutable per-test state the mocked modules read; `mountArea` resets the per-mount parts. */
export const env = {
  hooks: new Hooks(),
  focused: null as string | null,
  /** What `host.paneVisibility` reports for the right-sidebar pane. */
  paneVisible: true,
  notifications: [] as unknown[],
  navigations: [] as string[],
  /** Accessible names of the elements `scrollIntoView` was called on. */
  scrolls: [] as string[],
  /** Answers by `queryKey[1]` (`v2`, ...); anything else stays loading. */
  queryData: {} as Record<string, QueryAnswer>,
  queries: [] as RecordedQuery[],
  client: makeClient(),
}

type Row = Record<string, unknown>
const rowsOf = (v: unknown): Row[] | null => (Array.isArray(v) ? v as Row[] : null)

/**
 * The server derives each list unit's `spine` from its detail `stage_flow`: answers whose `workstream/<ws>` detail
 * serves a unit's `stage_flow` get that unit's list `spine` from it, so a fixture cannot serve the two inconsistently.
 */
export function servedSpines<T extends Record<string, unknown>>(answers: T): T {
  const flowOf = (ws: unknown, key: unknown): string[] | null => {
    const unit = rowsOf((answers[`workstream/${String(ws)}`] as Row | undefined)?.['units'])?.find(u => u['key'] === key)
    return rowsOf(unit?.['stage_flow'])?.map(s => String(s['status'])) ?? null
  }
  const list = (v: unknown): unknown => {
    const all = rowsOf((v as Row | null)?.['workstreams'])
    return all === null ? v : { ...(v as Row), workstreams: all.map(w => ({ ...w, units: rowsOf(w['units'])?.map(u => {
      const spine = flowOf(w['workstream'], u['key'])
      return spine === null ? u : { ...u, spine }
    }) ?? w['units'] })) }
  }
  return Object.fromEntries(Object.entries(answers).map(([k, v]) => [k, k.startsWith('workstreams/') ? list(v) : v])) as T
}

export function makeClient(): FakeQueryClient {
  const invalidated: string[] = []
  return { invalidated, invalidateQueries: ({ queryKey }) => { invalidated.push(queryKey.join('/')); return Promise.resolve() } }
}

const atom = <T>(get: () => T) => ({ get, subscribe: () => () => undefined })

/** Set the page location (`#/factonio?…`) and fire `hashchange`, like a link, Back or Forward. */
export function setLocation(hash: string, search = ''): void {
  Object.defineProperty(globalThis, 'location', { value: { hash, search }, configurable: true, writable: true })
  globalThis.dispatchEvent(new Event('hashchange'))
}

/** The mocked `host`; `navigate` moves the hash like the host does. Patch fields for one test with `patchHost`. */
export const host: Record<string, unknown> = {
  navigate: (p: string) => {
    env.navigations.push(p)
    setLocation(`#${p.startsWith('#') ? p.slice(1) : p}`)
  },
  notify: (n: unknown) => { env.notifications.push(n); return 'n' },
  composer: { submit: () => true },
  revealPane: () => undefined,
  paneVisibility: () => atom(() => env.paneVisible),
  state: { focusedStoredSessionId: atom(() => env.focused), focusedSessionId: atom(() => env.focused) },
}

/** Override `host` fields (e.g. `composer`, `revealPane`); the returned function restores them. */
export function patchHost(over: Record<string, unknown>): () => void {
  const prev = Object.keys(over).map(k => [k, Object.hasOwn(host, k), host[k]] as const)
  Object.assign(host, over)
  return () => {
    for (const [k, had, v] of prev) {
      if (had) host[k] = v
      else Reflect.deleteProperty(host, k)
    }
  }
}

function useQuery(opts: UseQueryOptions<unknown>): QueryResult {
  env.queries.push({ key: opts.queryKey, enabled: opts.enabled !== false, fn: opts.queryFn, interval: opts.refetchInterval })
  const name = String(opts.queryKey[1])
  const answer = env.queryData[name]
  if (answer === undefined) return LOADING
  return typeof answer === 'function' ? answer(opts) : answer
}

interface Atom { get: () => unknown; listen?: (l: () => void) => () => void; subscribe?: (l: () => void) => () => void }

const isAtom = (v: unknown): v is Atom =>
  typeof v === 'object' && v !== null && typeof (v as { get?: unknown }).get === 'function'

/** The host's `useValue`: read the atom, and mark the reader dirty when it changes (`listen`, else `subscribe`). */
function useValue(v: unknown): unknown {
  if (!isAtom(v)) return v
  const [, bump] = env.hooks.useState<number>(0)
  env.hooks.useEffect(() => {
    const on = () => { bump(n => n + 1) }
    if (typeof v.listen === 'function') return v.listen(on)
    return typeof v.subscribe === 'function' ? v.subscribe(on) : undefined
  }, [v])
  return v.get()
}

const jsx = (type: string | Component, props: Props | null, key?: unknown): Element =>
  ({ type, props: props ?? {}, key: key === undefined || key === null ? null : String(key) })

mock.module('react', () => ({
  useState: (init: unknown) => env.hooks.useState(init),
  useRef: (init: unknown) => env.hooks.useRef(init),
  useEffect: (fn: () => unknown, deps?: Deps) => { env.hooks.useEffect(fn, deps) },
  useMemo: (fn: () => unknown, deps?: Deps) => env.hooks.useMemo(fn, deps),
}))
mock.module('react/jsx-runtime', () => ({ jsx, jsxs: jsx, Fragment: 'fragment' }))
mock.module('react/jsx-dev-runtime', () => ({ jsxDEV: jsx, Fragment: 'fragment' }))
mock.module('@hermes/plugin-sdk', () => ({
  ROUTES_AREA: 'routes',
  SIDEBAR_NAV_AREA: 'sidebar-nav',
  PALETTE_AREA: 'palette',
  PANES_AREA: 'panes',
  STATUSBAR_AREAS: { left: 'statusbar-left', right: 'statusbar-right' },
  TRANSCRIPT_DIRECTIVE_AREA: 'transcript-directive',
  EmptyState: (p: Props) => jsx('div', { children: [p['title'], p['description']] }),
  host,
  useQuery,
  useQueryClient: () => env.client,
  useValue,
}))

Object.defineProperty(globalThis, 'document', {
  value: { createElement: () => ({ textContent: '', remove: () => undefined }), head: { appendChild: () => undefined } },
  configurable: true,
  writable: true,
})

interface Plugin { register(ctx: PluginContext): void }
export const plugin: Plugin = ((await import('../index')) as { default: Plugin }).default

// --- rendering ----------------------------------------------------------------------------------

const isElement = (v: unknown): v is Element => typeof v === 'object' && v !== null && 'type' in v && 'props' in v

function childPath(p: string, n: unknown, i: number): string {
  const key = isElement(n) ? n.key ?? n.props['key'] : undefined
  return `${p}[${key === undefined || key === null ? i : `k:${String(key)}`}]`
}

/** The dirty component paths a `renderDirty` pass re-invokes; null while every component renders. */
let dirtyPass: ReadonlySet<string> | null = null

function renderComponent(el: Element & { type: Component }, p: string, force: boolean): unknown {
  const hooks = env.hooks
  const name = el.type.name || 'anon'
  const path = `${p}/${name}`
  const call = force || dirtyPass === null || dirtyPass.has(path) || !hooks.outputs.has(path)
  const prev = hooks.enter(path)
  let out: unknown
  try {
    out = call ? el.type(el.props) : hooks.outputs.get(path)
  } finally { hooks.leave(prev) }
  if (call) {
    hooks.rendered(name)
    hooks.outputs.set(path, out)
  }
  return expand(out, path, call)
}

/**
 * Render an element tree into host nodes, running function components with the current hooks.
 * During a `renderDirty` pass a clean component (not `force`d by a re-rendered ancestor) reuses
 * its cached output instead of being invoked.
 */
export function expand(node: unknown, p = 'root', force = false): unknown {
  if (node === null || node === undefined || typeof node === 'boolean') return null
  if (Array.isArray(node)) return node.map((n: unknown, i) => expand(n, childPath(p, n, i), force))
  if (!isElement(node)) return node
  if (typeof node.type === 'function') return renderComponent(node as Element & { type: Component }, p, force)
  const props = { ...node.props, children: expand(node.props['children'], `${p}/${node.type}`, force) }
  return { type: node.type, props, key: node.key }
}

const isHost = (v: unknown): v is HostNode => isElement(v) && typeof v.type === 'string'

export function walk(node: unknown, visit: (n: HostNode, anc: readonly HostNode[]) => void, anc: readonly HostNode[] = []): void {
  if (Array.isArray(node)) {
    for (const n of node) walk(n, visit, anc)
    return
  }
  if (!isHost(node)) return
  visit(node, anc)
  walk(node.props['children'], visit, [...anc, node])
}

export function findAll(tree: unknown, pred: (n: HostNode) => boolean): Hit[] {
  const out: Hit[] = []
  walk(tree, (node, anc) => { if (pred(node)) out.push({ node, anc }) })
  return out
}

export const find = (tree: unknown, pred: (n: HostNode) => boolean): Hit | null => findAll(tree, pred)[0] ?? null

/** The value, or fail the test when it is null or undefined. */
export function must<T>(v: T | null | undefined, what = 'value'): T {
  if (v === null || v === undefined) throw new Error(`${what} missing`)
  return v
}

/** Like `find`, but a missing node fails the test with `what`. */
export function get(tree: unknown, pred: (n: HostNode) => boolean, what = 'node'): HostNode {
  const hit = find(tree, pred)
  if (hit === null) throw new Error(`${what} not found`)
  return hit.node
}

export function text(node: unknown): string {
  if (node === null || node === undefined || typeof node === 'boolean') return ''
  if (Array.isArray(node)) return node.map(text).join(' ')
  if (!isHost(node)) return String(node)
  return text(node.props['children'])
}

export const normText = (node: unknown): string => text(node).replace(/\s+/g, ' ').trim()

/** First class token of a node's className. */
export const cls = (n: HostNode): string => String(n.props['className'] ?? '')
export const hasCls = (name: string) => (n: HostNode): boolean => cls(n).split(' ').includes(name)
export const byCls = (name: string) => (n: HostNode): boolean => n.props['className'] === name
export const byAttr = (k: string, v: unknown) => (n: HostNode): boolean => n.props[k] === v

// --- events -------------------------------------------------------------------------------------

export interface FakeEvent {
  key?: string
  stopped: boolean
  prevented: boolean
  stopPropagation(): void
  preventDefault(): void
}

export function makeEvent(key?: string): FakeEvent {
  const ev: FakeEvent = {
    stopped: false,
    prevented: false,
    stopPropagation() { ev.stopped = true },
    preventDefault() { ev.prevented = true },
  }
  if (key !== undefined) ev.key = key
  return ev
}

function call(node: HostNode, handler: string, ev: FakeEvent): unknown {
  const fn = node.props[handler]
  return typeof fn === 'function' ? (fn as (e: FakeEvent) => unknown)(ev) : undefined
}

/** Click `hit` and bubble to its ancestors until a handler stops propagation. */
export function fire(hit: Hit | null): { stopped: boolean; prevented: boolean; results: unknown[] } {
  if (hit === null) throw new Error('click target not found')
  const ev = makeEvent()
  const results = [call(hit.node, 'onClick', ev)]
  for (const a of [...hit.anc].reverse()) {
    if (ev.stopped) break
    results.push(call(a, 'onClick', ev))
  }
  return { stopped: ev.stopped, prevented: ev.prevented, results }
}

export function keydown(node: HostNode, key: string): { stopped: boolean; prevented: boolean } {
  const ev = makeEvent(key)
  call(node, 'onKeyDown', ev)
  return { stopped: ev.stopped, prevented: ev.prevented }
}

export const tick = (): Promise<void> => new Promise(r => setTimeout(r, 0))

export function deferred<T>(): { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void } {
  let resolve: (v: T) => void = () => undefined
  let reject: (e: unknown) => void = () => undefined
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

const setRef = (ref: unknown, el: unknown) => {
  if (typeof ref === 'function') ref(el)
  else (ref as { current: unknown }).current = el
}

/**
 * Hand every `ref` a fake element whose `focus()` logs its accessible name. Like React, a ref in `attached` (the last
 * pass) whose element left the tree is reset to null first, so an unmounted control is never focused.
 */
export function attachRefs(tree: unknown, focusLog: string[], attached: Set<unknown> = new Set()): void {
  const now: [unknown, HostNode][] = []
  walk(tree, n => {
    const ref = n.props['ref']
    if (ref !== undefined && ref !== null) now.push([ref, n])
  })
  const live = new Set(now.map(([ref]) => ref))
  for (const ref of attached) if (!live.has(ref)) setRef(ref, null)
  attached.clear()
  for (const [ref, n] of now) {
    attached.add(ref)
    const name = n.props['role'] === 'dialog' ? 'dialog' : String(n.props['id'] ?? n.props['aria-label'] ?? text(n).trim())
    setRef(ref, { tag: n.type, name, disabled: n.props['disabled'] === true, focus: () => { focusLog.push(name) }, scrollIntoView: () => { env.scrolls.push(name) } })
  }
}

// --- mounting -----------------------------------------------------------------------------------

export interface Storage {
  readonly data: Record<string, unknown>
  get<T>(k: string, fallback: T): T
  set(k: string, v: unknown): void
}

export function makeStorage(init: Record<string, unknown> = {}): Storage {
  const data = { ...init }
  return { data, get: <T>(k: string, fb: T) => (Object.hasOwn(data, k) ? data[k] as T : fb), set: (k, v) => { data[k] = v } }
}

export interface RestCall { readonly path: string; readonly opts: PluginRestOptions | null }
export type RestHandler = (path: string, opts?: PluginRestOptions) => unknown

export interface Mounted {
  readonly rests: RestCall[]
  readonly focusLog: string[]
  /**
   * The control holding focus on a host that rebuilds every element on each render (the README capture shim): the
   * last focus given after the latest pass attached its elements, else null (the document body).
   */
  focused(): string | null
  readonly client: FakeQueryClient
  /** Invocations per component name across this mount's renders. */
  readonly renderCounts: ReadonlyMap<string, number>
  render(): unknown
  /** Re-render only components whose state changed (and their subtrees), like a React state update. */
  renderDirty(): unknown
  /** Unmount: run every effect cleanup (intervals, subscriptions) and drop all hook state. */
  unmount(): void
  posts(): RestCall[]
}

export interface MountOptions {
  focused?: string | null
  storage?: Storage
  rest?: RestHandler
  /** Extra or overriding `ctx` members (`os`, `registerSettingsPage: undefined` for older hosts, ...). */
  ctx?: Record<string, unknown>
}

function makeCtx(rests: RestCall[], regs: PluginContribution[], opts: MountOptions): PluginContext {
  const rest = opts.rest ?? (() => ({}))
  const ctx = {
    source: 'test',
    rest: async (path: string, o?: PluginRestOptions) => {
      rests.push({ path, opts: o === undefined ? null : structuredClone(o) })
      return rest(path, o)
    },
    onDispose: () => undefined,
    register: () => () => undefined,
    registerMany: (items: PluginContribution[]) => { regs.push(...items); return () => undefined },
    registerSettingsPage: (page: PluginContribution) => { regs.push(page); return () => undefined },
    storage: opts.storage ?? makeStorage(),
    ...opts.ctx,
  }
  return ctx as unknown as PluginContext
}

/** Register the plugin against a fake ctx; the settings page lands in `regs` with id `settings`. */
export function registerPlugin(opts: MountOptions = {}): { regs: PluginContribution[]; rests: RestCall[] } {
  env.focused = opts.focused ?? null
  env.notifications.length = 0
  const rests: RestCall[] = []
  const regs: PluginContribution[] = []
  plugin.register(makeCtx(rests, regs, opts))
  return { regs, rests }
}

/** Mount one registered area (`pane`, `page`, `settings`, `status-pill`) with fresh hooks and client. */
export function mountArea(id: string, opts: MountOptions = {}): Mounted {
  const { regs, rests } = registerPlugin(opts)
  const area = regs.find(r => r.id === id)
  if (area?.render === undefined) throw new Error(`${id} not registered`)
  const areaRender = area.render
  const hooks = new Hooks()
  // Runs after the current test, or at the end of the describe / file that mounted it.
  afterAll(() => { hooks.unmount() })
  const client = makeClient()
  const focusLog: string[] = []
  const attached = new Set<unknown>()
  let rebuilt = 0
  Object.defineProperty(globalThis, 'location', { value: { hash: '', search: '' }, configurable: true, writable: true })
  const pass = (dirtyOnly: boolean) => {
    env.hooks = hooks
    env.client = client
    env.queries.length = 0
    dirtyPass = dirtyOnly ? new Set(hooks.dirty) : null
    hooks.dirty.clear()
    let tree: unknown
    try { tree = expand(areaRender()) } finally { dirtyPass = null }
    hooks.gc()
    attachRefs(tree, focusLog, attached)
    rebuilt = focusLog.length
    hooks.flush()
    return tree
  }
  const posts = () => rests.filter(r => r.opts?.method === 'POST')
  const focused = () => (focusLog.length > rebuilt ? focusLog.at(-1) ?? null : null)
  return { rests, focusLog, focused, client, renderCounts: hooks.renderCounts, render: () => pass(false), renderDirty: () => pass(true), unmount: () => hooks.unmount(), posts }
}


/** Move to `hash` (firing `hashchange`), then run `fn`: the route stays until the next navigation. */
export function atLocation<T>(hash: string, fn: () => T): T {
  setLocation(hash)
  return fn()
}

/** Mount the `/factonio` page routed to `tab`; later renders follow every navigation (the route is live). */
export function mountPage(tab: string, opts: MountOptions = {}): Mounted {
  const m = mountArea('page', opts)
  setLocation(`#/factonio?tab=${tab}`)
  return m
}
