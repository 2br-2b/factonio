// Rail disclosure from served status (sidebar clarity pass 2): workstreams, units and stage details open or closed by
// default from their served `status` / `activity`, one status-keyed `ctx.storage` override store (`rail.disclosure`),
// the `Active` filter with `waiting`, the served `status_reason` in the header, the shared menu's `Mark Done` and one
// layout at every width. No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, describe, expect, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { Mounted, QueryResult, Storage } from './harness'
import { Hooks, byAttr, env, find, findAll, fire, get, makeStorage, mountArea, normText, servedSpines, tick } from './harness'

const { usePendingLocks, useRefusals } = await import('../api/locks')

type Rec = Record<string, unknown>

const S = 'sess_disc'
const CAPS = ['v2_inbox', 'v2_workstreams', 'workstream_done']
const TAXONOMY = { version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [], inbox_kinds: [], card_phases: [], results: [],
  stages: [{ code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }] }
const LABEL: Rec = { needs_you: 'Needs you', attention: 'Attention', in_progress: 'In progress', waiting: 'Waiting', done: 'Done' }
const unit = (key: string, activity: string | undefined) => ({
  key, title: `Unit ${key}`, state: 'running', spine: ['pass', 'pass', 'pending', 'pending'], badge: 'Verifying', tone: 'info', change: null, featured_stage: 'build',
  status_line: 'Verifying', active_seconds: null, live_anchors_ms: [], need: null, merge_state: 'not_started', ...(activity === undefined ? {} : { activity }),
})
const ws = (workstream: string, status: string, units: Rec[], o: Rec = {}) => ({
  workstream, title: `WS ${workstream}`, repo: 'acme', mode: 'feature', status, status_label: LABEL[status], status_reason: null, tone: 'info',
  framing: { define: 'done', design: 'done' }, planned_units: units.length, done_units: 0, running_count: 0, needs_you_count: 0, latest_activity_ms: 1,
  created_ms: 1, version: 'v', units, ...o,
})
const ACTIVITIES = ['needs_you', 'attention', 'running', 'waiting', 'queued', 'merged', 'closed', undefined]
const LIST = (workstreams: Rec[]) => ({ scope: 'session', next_cursor: null, has_more: false, total_count: workstreams.length,
  counts: Object.fromEntries(Object.keys(LABEL).map(s => [s, workstreams.filter(w => w['status'] === s).length])), workstreams })
const WORKSTREAMS = [
  ws('n', 'needs_you', []), ws('a', 'attention', []), ws('p', 'in_progress', ACTIVITIES.map((act, i) => unit(`u${i}`, act))),
  ws('w', 'waiting', [], { status_reason: 'Between units', planned_units: 4, done_units: 1 }), ws('d', 'done', []),
]
const stage = (code: string, status: string) => ({ stage: code, label: code, status, started_ms: null, ended_ms: null })
const detailUnit = (key: string, flow: string[]) => ({ ...unit(key, 'running'), panel: null, countersign: null, actions: [], fast_path: false, retry: null, wall_seconds: 1,
  anchor_epoch_ms: null, checks: [], merge_gate: null, rounds: [], stage_flow: ['build', 'mechanical_verification', 'ai_verification', 'merge_gate'].map((c, i) => stage(c, flow[i] ?? 'pending')) })
const INBOX = { scope: 'session', version: 'i', summary: { need_you_count: 0, running_count: 0, preview: [] }, items: [] }

interface Served { list?: Rec[]; detail?: Rec; caps?: string[] }

function serve({ list = WORKSTREAMS, detail, caps = CAPS }: Served = {}) {
  const status = { ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: caps, attention: { need_you_count: 0, running_count: 0, preview: [] } }
  const answers: Rec = servedSpines({ status, 'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: LIST(list), [`workstreams/global/focus/${S}`]: LIST(list), [`inbox/session/${S}`]: INBOX,
    [`inbox/global/focus/${S}`]: INBOX, ...(detail === undefined ? {} : { 'workstream/p': detail }) })
  env.queryData = { v2: (o: UseQueryOptions<unknown>) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return (Object.hasOwn(answers, k) ? { data: answers[k], isLoading: false, isError: false } : { data: undefined, isLoading: true, isError: false }) as QueryResult
  } }
}

function mountRail(storage: Storage, served: Served = {}, rest?: (p: string) => unknown): Mounted {
  serve(served)
  return mountArea('pane', { focused: S, storage, ...(rest ? { rest } : {}) })
}

const section = (tree: unknown, id: string) => get(tree, n => n.type === 'section' && n.props['data-ws'] === id, `workstream ${id}`)
const wsOpen = (tree: unknown) => findAll(tree, byAttr('data-action', 'toggle-ws')).map(h => h.node.props['aria-expanded'])
const unitsOpen = (tree: unknown) => findAll(tree, byAttr('data-action', 'toggle-unit')).filter(h => h.node.props['aria-expanded'] === 'true').map(h => h.node.props['data-unit'])
const at = (tree: unknown, action: string) => find(tree, byAttr('data-action', action))
const stored = (storage: Storage) => storage.data['rail.disclosure']

afterEach(() => { env.queryData = {} })

describe('rail disclosure from served status', () => {
  test('workstreams open by default until done; units while served activity needs you or moves; Active counts waiting', () => {
    const storage = makeStorage({ 'rail.filter': 'all' })
    const tree = mountRail(storage).render()
    expect(wsOpen(tree)).toEqual(['true', 'true', 'true', 'true', 'false'])
    // needs_you, attention, running open; waiting, queued, merged, closed and a missing `activity` (older backend) closed.
    expect(unitsOpen(tree)).toEqual(['u0', 'u1', 'u2'])
    expect(normText(get(tree, byAttr('aria-label', 'Workstreams shown')))).toBe('Active 4 All 5')
    expect(stored(storage)).toBeUndefined()
    // Active lists the waiting workstream, not the done one.
    expect(findAll(mountRail(makeStorage()).render(), n => n.type === 'section').map(h => h.node.props['data-ws'])).toEqual(['n', 'a', 'p', 'w'])
  })

  test('the header shows the served status_label with the served status_reason; one layout at every width', () => {
    const tree = mountRail(makeStorage()).render()
    expect(normText(get(section(tree, 'w'), n => n.props['className'] === 'fc2-rws-meta'))).toBe('Waiting · Between units Units 1/4')
    expect(normText(get(section(tree, 'p'), n => n.props['className'] === 'fc2-rws-meta'))).toBe('In progress Units 0/8')
    const rail = get(tree, n => typeof n.props['className'] === 'string' && n.props['className'].includes('fc2-rail') && n.props['className'].includes('fc2-root'))
    expect([rail.props['data-wide'], find(tree, n => n.props['data-layout'] !== undefined)]).toEqual([undefined, null])
  })

  test('a manual toggle is stored with the served status; it survives a remount and a scope round trip; back to the default deletes it', () => {
    const storage = makeStorage()
    const m = mountRail(storage)
    const toggleUnit = (mm: Mounted, key: string) => fire(find(mm.render(), n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === key))
    const toggleWs = (mm: Mounted) => fire(find(section(mm.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    toggleUnit(m, 'u2')
    toggleUnit(m, 'u4')
    toggleWs(m)
    const U2 = { id: 'p\u0000u2', open: false, status_at_toggle: 'running' }
    const U4 = { id: 'p\u0000u4', open: true, status_at_toggle: 'queued' }
    expect([wsOpen(section(m.render(), 'p')), stored(storage)]).toEqual([['false'], [U2, U4, { id: 'p', open: false, status_at_toggle: 'in_progress' }]])
    // Remount: still closed. This chat | All chats and back keeps it: overrides live in storage, not component state.
    const again = mountRail(storage)
    expect(wsOpen(section(again.render(), 'p'))).toEqual(['false'])
    fire(find(again.render(), n => n.props['data-value'] === 'global'))
    expect(wsOpen(section(again.render(), 'p'))).toEqual(['false'])
    fire(find(again.render(), n => n.props['data-value'] === 'session'))
    // Back to the default (open) deletes the entry; the unit overrides still apply.
    toggleWs(again)
    expect([wsOpen(section(again.render(), 'p')), unitsOpen(again.render()), stored(storage)]).toEqual([['true'], ['u0', 'u1', 'u4'], [U2, U4]])
    toggleUnit(again, 'u4')
    toggleUnit(again, 'u2')
    expect([unitsOpen(again.render()), stored(storage)]).toEqual([['u0', 'u1', 'u2'], []])
  })

  test('an override is dropped once the served status differs: the default rule applies and the entry is deleted', () => {
    const storage = makeStorage({ 'rail.disclosure': [{ id: 'p', open: false, status_at_toggle: 'in_progress' }, { id: 'p\u0000u2', open: false, status_at_toggle: 'running' },
      { id: 'p\u0000u3', open: true, status_at_toggle: 'waiting' }] })
    const m = mountRail(storage)
    expect(wsOpen(section(m.render(), 'p'))).toEqual(['false'])
    // p moves to waiting: open by default again; its units' overrides still match their served activity.
    const moved = WORKSTREAMS.map(w => (w.workstream === 'p' ? { ...w, status: 'waiting' } : w))
    const n = mountRail(storage, { list: moved })
    let tree = n.render()
    expect([wsOpen(section(tree, 'p')), unitsOpen(tree)]).toEqual([['true'], ['u0', 'u1', 'u3']])
    tree = n.render()
    expect(stored(storage)).toEqual([{ id: 'p\u0000u2', open: false, status_at_toggle: 'running' }, { id: 'p\u0000u3', open: true, status_at_toggle: 'waiting' }])
    // u3 is served running now: open by default (needs no entry); u2 queued: closed by default.
    const units = (WORKSTREAMS[2]?.units ?? []) as Rec[]
    const later = moved.map(w => (w.workstream === 'p' ? { ...w, units: units.map(u => (u['key'] === 'u3' ? { ...u, activity: 'running' } : u['key'] === 'u2' ? { ...u, activity: 'queued' } : u)) } : w))
    const o = mountRail(storage, { list: later })
    expect(unitsOpen(o.render())).toEqual(['u0', 'u1', 'u3'])
    o.render()
    expect(stored(storage)).toEqual([])
  })

  test('a collapsed workstream still reconciles its units: queued deletes a running override, running then reopens by default', () => {
    const storage = makeStorage()
    const units = (WORKSTREAMS[2]?.units ?? []) as Rec[]
    const servedAs = (activity: string) => WORKSTREAMS.map(w => (w.workstream === 'p' ? { ...w, units: units.map(u => (u['key'] === 'u2' ? { ...u, activity } : u)) } : w))
    const m = mountRail(storage)
    fire(find(m.render(), n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === 'u2'))
    fire(find(section(m.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    expect(stored(storage)).toEqual([{ id: 'p\u0000u2', open: false, status_at_toggle: 'running' }, { id: 'p', open: false, status_at_toggle: 'in_progress' }])
    serve({ list: servedAs('queued') })
    m.render()
    m.render()
    expect([wsOpen(section(m.render(), 'p')), stored(storage)]).toEqual([['false'], [{ id: 'p', open: false, status_at_toggle: 'in_progress' }]])
    serve({ list: servedAs('running') })
    m.render()
    fire(find(section(m.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    expect([unitsOpen(m.render()), stored(storage)]).toEqual([['u0', 'u1', 'u2'], []])
  })

  test('one reconcile pass over the served list: a toggle then A→B→A beneath a collapsed or filtered parent deletes the entry at every level', () => {
    const AI = 'p\u0000u2\u0000ai_verification'
    const flow = (ai: string) => ({ ...ws('p', 'in_progress', []), arenas: [], actions: [], framing_cards: [], audit_count: 0, units: [detailUnit('u2', ['pass', 'pass', ai, 'pending'])] })
    const units = (WORKSTREAMS[2]?.units ?? []) as Rec[]
    const list = (status: string, u2: string) => WORKSTREAMS.map(w => (w.workstream === 'p' ? { ...w, status, units: units.map(u => (u['key'] === 'u2' ? { ...u, activity: u2 } : u)) } : w))
    const storage = makeStorage()
    const m = mountRail(storage, { detail: flow('fail') })
    const aiRow = (n: { props: Rec }) => n.props['data-action'] === 'stage' && n.props['data-stage'] === 'ai_verification'
    const stageOpen = () => find(get(m.render(), byAttr('data-unit', 'u2')), aiRow)?.node.props['aria-expanded']
    const flip = (statuses: [string, string, string][]) => {
      for (const [w, u, ai] of statuses) {
        serve({ list: list(w, u), detail: flow(ai) })
        m.render()
        m.render()
      }
    }
    // Stage: closed while failing, then its unit collapsed; served fail → running → fail beneath the collapsed unit.
    expect(stageOpen()).toBe('true')
    fire(find(get(m.render(), byAttr('data-unit', 'u2')), aiRow))
    expect([stageOpen(), stored(storage)]).toEqual(['false', [{ id: AI, open: false, status_at_toggle: 'fail' }]])
    fire(find(m.render(), n => n.props['data-action'] === 'toggle-unit' && n.props['data-unit'] === 'u2'))
    flip([['in_progress', 'running', 'running'], ['in_progress', 'running', 'fail']])
    expect(stored(storage)).toEqual([{ id: 'p\u0000u2', open: false, status_at_toggle: 'running' }])
    // Unit: its workstream collapsed; served running → queued → running beneath it.
    fire(find(section(m.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    flip([['in_progress', 'queued', 'fail'], ['in_progress', 'running', 'fail']])
    expect(stored(storage)).toEqual([{ id: 'p', open: false, status_at_toggle: 'in_progress' }])
    // Workstream: filtered out of Active while served done, then in progress again.
    flip([['done', 'running', 'fail'], ['in_progress', 'running', 'fail']])
    expect(stored(storage)).toEqual([])
    // Every level takes its default: the workstream, the running unit and the failing AI stage are open.
    expect([wsOpen(section(m.render(), 'p')), unitsOpen(m.render()).includes('u2'), stageOpen(), stored(storage)]).toEqual([['true'], true, 'true', []])
  })

  test('inside an open unit only fail and warn stage details open by default', () => {
    const detail = { ...ws('p', 'in_progress', []), arenas: [], actions: [], framing_cards: [], audit_count: 0, units: [detailUnit('u2', ['pass', 'fail', 'warn', 'running'])] }
    const tree = mountRail(makeStorage(), { detail }).render()
    const rows = findAll(get(tree, byAttr('data-unit', 'u2')), byAttr('data-action', 'stage')).map(h => [h.node.props['data-stage'], h.node.props['aria-expanded']])
    expect(rows).toEqual([['build', 'false'], ['mechanical_verification', 'true'], ['ai_verification', 'true'], ['merge_gate', 'false']])
  })
})

describe('Mark Done in the workstream menu', () => {
  const items = (tree: unknown, id: string) => findAll(section(tree, id), byAttr('role', 'menuitem')).map(h => normText(h.node))
  const openMenu = (m: Mounted, id: string) => { fire(find(section(m.render(), id), byAttr('data-action', 'ws-menu'))) }

  test('offered only while served status is not done and /status advertises workstream_done', () => {
    const all = makeStorage({ 'rail.filter': 'all' })
    const m = mountRail(all)
    openMenu(m, 'w')
    openMenu(m, 'd')
    expect([items(m.render(), 'w'), items(m.render(), 'd')]).toEqual([['Open in page ↗', 'Mark Done', 'Archive'], ['Open in page ↗', 'Archive']])
    const old = mountRail(all, { caps: ['v2_inbox', 'v2_workstreams'] })
    openMenu(old, 'w')
    expect(items(old.render(), 'w')).toEqual(['Open in page ↗', 'Archive'])
  })

  test('an inline confirmation posts once to /workstreams/{ws}/done; a refusal stays inline; single-flight while in flight', async () => {
    let release: (v: unknown) => void = () => undefined
    const posts: unknown[] = []
    const m = mountRail(makeStorage(), {}, () => new Promise(r => { posts.push(r); release = r }))
    openMenu(m, 'w')
    fire(at(section(m.render(), 'w'), 'ws-done'))
    expect(normText(get(section(m.render(), 'w'), byAttr('role', 'group')))).toBe('Mark this workstream Done? It leaves Active. A new unit reopens it. Mark Done Cancel')
    expect(m.posts()).toEqual([])
    fire(at(section(m.render(), 'w'), 'confirm-done'))
    fire(at(section(m.render(), 'w'), 'confirm-done'))
    expect([m.posts(), get(section(m.render(), 'w'), byAttr('data-action', 'confirm-done')).props['disabled']])
      .toEqual([[{ path: '/workstreams/w/done', opts: { method: 'POST', body: { confirmed: true } } }], true])
    release({ ok: true, done: true, already_done: false, decision_id: 'd_1' })
    await tick()
    expect([posts.length, env.notifications.at(-1), m.client.invalidated.includes('factonio/v2'), find(section(m.render(), 'w'), byAttr('role', 'group'))])
      .toEqual([1, { kind: 'success', message: 'Workstream marked Done' }, true, null])
    const refused = mountRail(makeStorage(), {}, () => Promise.reject({ status: 409, body: { detail: { ok: false, code: 'conflict', refused: true,
      error: 'Unit pr:7 has an open Change.', live_card_ids: [], open_unit_keys: ['pr:7'] } } }))
    openMenu(refused, 'w')
    fire(at(section(refused.render(), 'w'), 'ws-done'))
    fire(at(section(refused.render(), 'w'), 'confirm-done'))
    await tick()
    expect([normText(get(section(refused.render(), 'w'), byAttr('role', 'alert'))), refused.posts().length]).toEqual(['Unit pr:7 has an open Change.', 1])
  })

  test('a refusal survives the remount its refetch causes (as in real React) and stays inline until dismissed', async () => {
    const storage = makeStorage()
    const m = mountRail(storage, {}, () => {
      // The 409 refreshes every read: the list reloads and the whole rail body (menu included) unmounts.
      env.queryData = { v2: () => ({ data: undefined, isLoading: true, isError: false }) as QueryResult }
      return Promise.reject({ status: 409, body: { detail: { ok: false, code: 'conflict', refused: true, error: 'Refusing to mark the workstream Done: live card(s) t_1' } } })
    })
    openMenu(m, 'w')
    fire(at(section(m.render(), 'w'), 'ws-done'))
    fire(at(section(m.render(), 'w'), 'confirm-done'))
    await tick()
    expect(find(m.render(), n => n.type === 'section')).toBeNull()
    serve()
    const alert = () => find(section(m.render(), 'w'), byAttr('role', 'alert'))
    expect([alert() === null ? null : normText(alert()?.node), m.posts().length]).toEqual(['Refusing to mark the workstream Done: live card(s) t_1', 1])
    expect(alert()).not.toBeNull()
    fire(at(section(m.render(), 'w'), 'cancel-done'))
    expect([alert(), find(section(m.render(), 'w'), byAttr('role', 'group'))]).toEqual([null, null])
  })
})

describe('the shared mutation stores', () => {
  test('a change made between a render and its subscription still re-renders the consumer', () => {
    const RefusalsConsumer = (ctx: object) => useRefusals(ctx, 'done')
    const LocksConsumer = (ctx: object) => usePendingLocks(ctx, 'done')
    for (const Consumer of [RefusalsConsumer, LocksConsumer]) {
      const dirty = (change: boolean) => {
        const hooks = new Hooks()
        env.hooks = hooks
        const prev = hooks.enter('menu')
        const store = Consumer({})
        hooks.leave(prev)
        if (change) {
          if ('claim' in store) store.claim('w')
          else store.set('w', 'Refused')
        }
        hooks.flush()
        const out = [...hooks.dirty]
        hooks.unmount()
        return out
      }
      expect([dirty(true), dirty(false)]).toEqual([['menu'], []])
    }
  })
})

describe('Mark Done confirmations and kept refusals', () => {
  const openMenu = (m: Mounted, id: string) => { fire(find(section(m.render(), id), byAttr('data-action', 'ws-menu'))) }
  const refusal = { status: 409, body: { detail: { ok: false, code: 'conflict', refused: true, error: 'Unit pr:7 has an open Change.' } } }

  test('a Done request settling after Cancel leaves a newer Archive confirmation open', async () => {
    let release: (v: unknown) => void = () => undefined
    const m = mountRail(makeStorage(), {}, () => new Promise(r => { release = r }))
    openMenu(m, 'w')
    fire(at(section(m.render(), 'w'), 'ws-done'))
    fire(at(section(m.render(), 'w'), 'confirm-done'))
    fire(at(section(m.render(), 'w'), 'cancel-done'))
    openMenu(m, 'w')
    fire(at(section(m.render(), 'w'), 'ws-archive'))
    release({ ok: true, done: true, already_done: false, decision_id: 'd_1' })
    await tick()
    expect([m.posts().length, get(section(m.render(), 'w'), byAttr('role', 'group')).props['aria-label']]).toEqual([1, 'Archive WS w'])
  })

  const ineligible: [string, Served][] = [['served status turns done', { list: WORKSTREAMS.map(w => (w['workstream'] === 'w' ? { ...w, status: 'done' } : w)) }],
    ['workstream_done is no longer advertised', { caps: ['v2_inbox', 'v2_workstreams'] }]]
  for (const [why, served] of ineligible) {
    test(`a kept Done refusal stays with Cancel and no second POST once ${why}`, async () => {
      const storage = makeStorage({ 'rail.filter': 'all' })
      const m = mountRail(storage, {}, () => Promise.reject(refusal))
      openMenu(m, 'w')
      fire(at(section(m.render(), 'w'), 'ws-done'))
      fire(at(section(m.render(), 'w'), 'confirm-done'))
      await tick()
      serve(served)
      const group = () => find(section(m.render(), 'w'), byAttr('role', 'group'))
      expect([normText(group()?.node), at(section(m.render(), 'w'), 'confirm-done'), m.posts().length]).toEqual(['Cancel Unit pr:7 has an open Change.', null, 1])
      fire(at(section(m.render(), 'w'), 'cancel-done'))
      expect(group()).toBeNull()
    })
  }
})
