import { useEffect, useState } from './runtime'

/** Listeners re-rendered on every change of a context-wide store. */
class Emitter {
  private readonly listeners = new Set<() => void>()
  /** Bumped on every change: a consumer that subscribes after rendering detects a change it missed. */
  private changes = 0
  get version(): number { return this.changes }
  subscribe(listener: () => void): () => void {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }
  protected emit(): void {
    this.changes++
    for (const listener of [...this.listeners]) listener()
  }
}

/** In-flight mutations of one `register(ctx)` and one kind, keyed by target (workstream, repository slug): the
 *  lock outlives any row, drawer, editor or tab, so a remounted control shows the pending request and cannot
 *  post a second one until it settles. */
export class PendingLocks extends Emitter {
  private readonly pending = new Set<string>()
  has(key: string): boolean { return this.pending.has(key) }
  /** Take the lock; false while a request for `key` is already in flight. */
  claim(key: string): boolean {
    if (this.pending.has(key)) return false
    this.pending.add(key)
    this.emit()
    return true
  }
  release(key: string): void {
    this.pending.delete(key)
    this.emit()
  }
}

/** One store per `register(ctx)` and kind, created on first use. */
function storeFor<T>(registry: WeakMap<object, Map<string, T>>, ctx: object, kind: string, make: () => T): T {
  let kinds = registry.get(ctx)
  if (kinds === undefined) {
    kinds = new Map()
    registry.set(ctx, kinds)
  }
  let store = kinds.get(kind)
  if (store === undefined) {
    store = make()
    kinds.set(kind, store)
  }
  return store
}

const registry = new WeakMap<object, Map<string, PendingLocks>>()

/** The locks of mutation `kind` for this plugin context, created on first use. */
export const pendingLocksFor = (ctx: object, kind: string): PendingLocks => storeFor(registry, ctx, kind, () => new PendingLocks())

/** Re-render the caller on every change of `store`, including one made between its render and its subscription. */
function useSubscribed<T extends Emitter>(store: T): T {
  const [, setVersion] = useState(0)
  const rendered = store.version
  useEffect(() => {
    const bump = () => setVersion(v => v + 1)
    const unsubscribe = store.subscribe(bump)
    if (store.version !== rendered) bump()
    return unsubscribe
  }, [store, rendered])
  return store
}

/** `pendingLocksFor`, re-rendering the caller whenever a lock of this kind is taken or released. */
export const usePendingLocks = (ctx: object, kind: string): PendingLocks => useSubscribed(pendingLocksFor(ctx, kind))

/** The last server refusal per target of one `register(ctx)` and one kind, kept until dismissed: a row remounted by
 *  the refetch a refusal triggers (a `409` refreshes every read) still shows why the request did not take effect. */
class Refusals extends Emitter {
  private readonly messages = new Map<string, string>()
  get(key: string): string | null { return this.messages.get(key) ?? null }
  set(key: string, message: string | null): void {
    if (message === null) this.messages.delete(key)
    else this.messages.set(key, message)
    this.emit()
  }
}

const refusals = new WeakMap<object, Map<string, Refusals>>()

/** This context's refusals of mutation `kind`, re-rendering the caller whenever one is set or dismissed. */
export const useRefusals = (ctx: object, kind: string): Refusals => useSubscribed(storeFor(refusals, ctx, kind, () => new Refusals()))
