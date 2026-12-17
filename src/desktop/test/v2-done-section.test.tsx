// The trailing `Done · N` disclosure in the rail, the Dashboard Work list and the Workstream overview: served order
// above, exactly served `merged` / `closed` activity inside, mixed collapsed / all-Done expanded / none no control,
// the rail's mix-keyed override, lazy rail detail and `Show unit` into a collapsed Done.
// No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, describe, expect, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult, Storage } from './harness'
import { atLocation, byAttr, env, find, findAll, fire, get, hasCls, makeStorage, mountArea, normText, tick } from './harness'

type Rec = Record<string, unknown>
type Opts = UseQueryOptions<unknown>

const S = 'sess_done'
const DONE_ID = (ws: string) => `\u0001done\u0000${ws}`
const ok = (data: unknown): QueryResult => ({ data, isLoading: false, isError: false })
const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }
const CAPS = ['v2_inbox', 'v2_workstreams', 'v2_meta_taxonomy', 'v2_trail']
const STATUS = { ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: CAPS, attention: { need_you_count: 0, running_count: 0, preview: [] } }
const TAXONOMY = { version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [], inbox_kinds: [], card_phases: [], results: [],
  stages: [{ code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }] }
/** A unit served at `activity` (`undefined`: an older backend without it); `state` may look finished regardless. */
const unit = (key: string, activity: string | undefined, state = 'gate_wait') => ({
  key, title: `Unit ${key}`, state, spine: ['pass', 'pass', 'pass', 'pending'], badge: state, tone: 'info', change: null, featured_stage: 'merge_gate',
  status_line: state, active_seconds: null, live_anchors_ms: [], need: null, ...(activity === undefined ? {} : { activity }),
})
const ws = (workstream: string, units: Rec[], o: Rec = {}) => ({
  workstream, title: `WS ${workstream}`, repo: 'acme', mode: 'feature', status: 'in_progress', status_label: 'In progress', status_reason: null, tone: 'info',
  framing: { define: 'done', design: 'done' }, planned_units: 6, done_units: 2, running_count: 0, needs_you_count: 0, latest_activity_ms: 1, created_ms: 1, version: 'v', units, ...o,
})
const LIST = (workstreams: Rec[]) => ({ scope: 'session', next_cursor: null, has_more: false, total_count: workstreams.length, counts: { in_progress: workstreams.length }, workstreams })
// Skewed, interleaved served order (an older server): merged first, a finished-looking unit without activity, an unknown code.
const MIXED = [unit('u1', 'merged', 'merged'), unit('u2', 'waiting'), unit('u3', 'closed', 'done'), unit('u4', 'mystery', 'merged'), unit('u5', undefined, 'merged')]
const ALL_DONE = [unit('d1', 'merged', 'merged'), unit('d2', 'closed', 'done')]
const handled = (id: string, workstream: string, unitKey: string) => ({ id, kind: 'review_rejection', needs_you: false, lane: 'handled', lane_reason: null, title: `Item ${id}`,
  sentence: 's', context: null, workstream, unit_key: unitKey, repo: 'acme', card_id: null, created_ms: 1, deep_link: '', actions: [], in_session: null, intervention: null })
const INBOX = (items: Rec[] = []) => ({ scope: 'session', version: 'i', summary: { need_you_count: 0, running_count: 0, preview: [] }, items })

afterEach(() => {
  env.queryData = {}
  env.navigations.length = 0
})

const section = (tree: unknown, id: string) => get(tree, n => n.type === 'section' && n.props['data-ws'] === id, `workstream ${id}`)
const doneBtn = (n: unknown) => find(get(n, byAttr('data-section', 'done'), 'Done section'), hasCls('fc2-disc-btn'))
const doneState = (n: unknown) => {
  const hit = find(n, byAttr('data-section', 'done'))
  if (hit === null) return null
  const btn = get(hit.node, hasCls('fc2-disc-btn'))
  return [normText(btn), btn.props['aria-expanded'], btn.props['aria-controls']]
}

describe('rail Done · N', () => {
  function serveRail(list: Rec[], items: Rec[] = [], detail: Rec = {}) {
    const answers: Rec = { status: STATUS, 'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: LIST(list), [`inbox/session/${S}`]: INBOX(items), ...detail }
    env.queryData = { v2: (o: Opts) => {
      const k = (o.queryKey as QueryKey).slice(2).join('/')
      return Object.hasOwn(answers, k) ? ok(answers[k]) : LOADING
    } }
  }
  const mountRail = (storage: Storage, list: Rec[], items: Rec[] = []): Mounted => {
    serveRail(list, items)
    return mountArea('pane', { focused: S, storage })
  }
  const rows = (n: unknown) => findAll(n, byAttr('data-action', 'toggle-unit')).map(h => h.node.props['data-unit'])
  const stored = (storage: Storage) => storage.data['rail.disclosure']
  const settle = (m: Mounted) => { m.render(); m.render() }
  const reserve = (m: Mounted, list: Rec[]) => { serveRail(list); settle(m) }

  test('served order above; exactly merged / closed inside; mixed collapsed, all-Done expanded, none no control; progress unchanged', () => {
    const m = mountRail(makeStorage(), [ws('p', MIXED), ws('q', ALL_DONE), ws('r', [unit('r1', 'queued')])])
    let tree = m.render()
    expect([rows(section(tree, 'p')), doneState(section(tree, 'p'))]).toEqual([['u2', 'u4', 'u5'], ['Done · 2', 'false', 'fc2-done-p']])
    expect([rows(section(tree, 'q')), doneState(section(tree, 'q')), doneState(section(tree, 'r'))]).toEqual([['d1', 'd2'], ['Done · 2', 'true', 'fc2-done-q'], null])
    const meta = normText(get(section(tree, 'p'), hasCls('fc2-rws-meta')))
    fire(doneBtn(section(tree, 'p')))
    tree = m.render()
    expect([rows(section(tree, 'p')), doneState(section(tree, 'p'))?.[1], doneState(section(tree, 'q'))?.[1]]).toEqual([['u2', 'u4', 'u5', 'u1', 'u3'], 'true', 'true'])
    expect([normText(get(section(tree, 'p'), hasCls('fc2-rws-meta'))), meta]).toEqual(['In progress Units 2/6', 'In progress Units 2/6'])
    // Valid list markup: the rows above and inside Done are each in their own list; the region carries the controlled id.
    const region = get(section(tree, 'p'), byAttr('id', 'fc2-done-p'))
    expect([region.props['hidden'], findAll(region, n => n.type === 'ul').length, findAll(region, n => n.type === 'li' && hasCls('fc2-u')(n)).length]).toEqual([false, 1, 2])
  })

  test('a manual choice survives remount, workstream collapse and a new N; a mix transition restores the new default and a return never revives it', () => {
    const storage = makeStorage()
    const m = mountRail(storage, [ws('p', MIXED)])
    fire(doneBtn(section(m.render(), 'p')))
    expect(stored(storage)).toEqual([{ id: DONE_ID('p'), open: true, status_at_toggle: 'mixed' }])
    const again = mountRail(storage, [ws('p', [...MIXED, unit('u6', 'closed')])])
    expect(doneState(section(again.render(), 'p'))?.slice(0, 2)).toEqual(['Done · 3', 'true'])
    fire(find(section(again.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    fire(find(section(again.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    expect(doneState(section(again.render(), 'p'))?.[1]).toBe('true')
    // Mixed → all-Done beneath a collapsed workstream: the entry goes; the all-Done default (expanded) applies.
    fire(find(section(again.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    reserve(again, [ws('p', ALL_DONE)])
    expect(stored(storage)).toEqual([{ id: 'p', open: false, status_at_toggle: 'in_progress' }])
    fire(find(section(again.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    expect(doneState(section(again.render(), 'p'))?.[1]).toBe('true')
    // A choice at all-Done (collapse), then back to mixed: collapsed by default, and all-Done again is expanded.
    fire(doneBtn(section(again.render(), 'p')))
    expect(stored(storage)).toEqual([{ id: DONE_ID('p'), open: false, status_at_toggle: 'all' }])
    reserve(again, [ws('p', MIXED)])
    expect([doneState(section(again.render(), 'p'))?.[1], stored(storage)]).toEqual(['false', []])
    reserve(again, [ws('p', ALL_DONE)])
    expect([doneState(section(again.render(), 'p'))?.[1], stored(storage)]).toEqual(['true', []])
    // No Done rows at all also invalidates a stored choice.
    fire(doneBtn(section(again.render(), 'p')))
    reserve(again, [ws('p', [unit('n1', 'queued')])])
    reserve(again, [ws('p', ALL_DONE)])
    expect([doneState(section(again.render(), 'p'))?.[1], stored(storage)]).toEqual(['true', []])
  })

  test('detail stays lazy: a remembered open row inside collapsed Done reads nothing; expanding Done reads only for an open visible row', () => {
    const detailReads = () => env.queries.filter(q => (q.key as unknown[]).join('/') === 'factonio/v2/workstream/z' && q.enabled).length
    const list = [ws('z', [unit('z1', 'merged', 'merged'), unit('z2', 'queued'), unit('z3', 'closed', 'done')])]
    const plain = mountRail(makeStorage(), list)
    plain.render()
    expect(detailReads()).toBe(0)
    fire(doneBtn(section(plain.render(), 'z')))
    plain.render()
    expect([rows(section(plain.render(), 'z')), detailReads()]).toEqual([['z2', 'z1', 'z3'], 0])
    const remembered = mountRail(makeStorage({ 'rail.disclosure': [{ id: 'z\u0000z1', open: true, status_at_toggle: 'merged' }] }), list)
    remembered.render()
    expect(detailReads()).toBe(0)
    fire(doneBtn(section(remembered.render(), 'z')))
    const tree = remembered.render()
    expect([find(tree, n => n.props['data-unit'] === 'z1' && n.props['aria-expanded'] === 'true') !== null, detailReads()]).toEqual([true, 1])
  })

  const showUnit = (m: Mounted, id: string) => {
    const box = () => get(m.render(), hasCls('fc2-handled'))
    if (get(box(), hasCls('fc2-disc-btn')).props['aria-expanded'] !== 'true') fire(find(box(), hasCls('fc2-disc-btn')))
    if (find(get(box(), byAttr('data-id', id)), byAttr('data-action', 'show-unit')) === null) fire(find(get(box(), byAttr('data-id', id)), byAttr('data-action', 'toggle-item')))
    fire(find(get(box(), byAttr('data-id', id)), byAttr('data-action', 'show-unit')))
  }

  test('Show unit on a done unit opens its collapsed workstream and Done, expands the row and focuses it; unfinished work leaves Done shut', async () => {
    const storage = makeStorage()
    const m = mountRail(storage, [ws('p', MIXED)], [handled('h:4', 'p', 'u4'), handled('h:1', 'p', 'u1')])
    showUnit(m, 'h:4')
    settle(m)
    await tick()
    let tree = m.render()
    expect([doneState(section(tree, 'p'))?.[1], rows(section(tree, 'p')), m.focusLog.at(-1)]).toEqual(['false', ['u2', 'u4', 'u5'], 'Unit u4'])
    fire(find(section(m.render(), 'p'), byAttr('data-action', 'toggle-ws')))
    expect(find(section(m.render(), 'p'), byAttr('data-section', 'done'))).toBeNull()
    showUnit(m, 'h:1')
    settle(m)
    await tick()
    tree = m.render()
    const open = findAll(section(tree, 'p'), byAttr('data-action', 'toggle-unit')).filter(h => h.node.props['aria-expanded'] === 'true').map(h => h.node.props['data-unit'])
    expect([get(section(tree, 'p'), byAttr('data-action', 'toggle-ws')).props['aria-expanded'], doneState(section(tree, 'p'))?.[1], open, m.focusLog.at(-1), env.scrolls.at(-1)])
      .toEqual(['true', 'true', ['u4', 'u1'], 'Unit u1', 'Unit u1'])
    expect(stored(storage)).toContainEqual({ id: DONE_ID('p'), open: true, status_at_toggle: 'mixed' })
  })
})

describe('Dashboard Work list and Workstream overview Done · N', () => {
  const pageUnit = (key: string, activity: string | undefined, state = 'gate_wait') => ({ key, title: `Unit ${key}`, state, spine: ['pass', 'pass', 'pass', 'pending'], ...(activity === undefined ? {} : { activity }) })
  const A = [pageUnit('a1', 'merged', 'merged'), pageUnit('a2', 'running', 'running'), pageUnit('a3', 'closed', 'done'), pageUnit('a4', 'mystery', 'merged'), pageUnit('a5', undefined, 'merged')]
  const card = (w: string, units: Rec[]) => ({ ...ws(w, units), scope: undefined, repo: 'acme/api', planned_units: 5, done_units: 2 })
  const listOf = (cards: Rec[]) => ({ scope: 'global', workstreams: cards, next_cursor: null, has_more: false, total_count: cards.length, counts: { in_progress: cards.length } })
  const detail = (units: Rec[]) => ({ ...card('ws-a', units), arenas: [], actions: [], framing_cards: [], audit_count: 0 })
  function servePage(cards: Rec[], units: Rec[] = A) {
    const all: Rec = { status: ok(STATUS), taxonomy: ok(TAXONOMY), repos: ok({ defaults: {}, repos: [] }), workstreams: ok(listOf(cards)), workstream: ok(detail(units)),
      inbox: ok({ ...INBOX(), scope: 'global' }), trail: ok({ items: [], next_cursor: null, has_more: false, total_count: 0, facets: {} }) }
    env.queryData = { v2: (o: Opts) => (all[String(o.queryKey[2])] as QueryResult | undefined) ?? LOADING }
  }
  const at = (m: Mounted, hash: string) => atLocation(hash, () => { m.render(); return m.render() })
  const wsCard = (tree: unknown, id: string) => get(tree, n => hasCls('fc2-ws')(n) && n.props['data-ws'] === id, `card ${id}`)
  const overview = (tree: unknown) => get(tree, byAttr('data-section', 'units'), 'overview units')
  const keys = (n: HostNode) => findAll(n, hasCls('fc2-unit')).map(h => h.node.props['data-unit'])

  test('Work list: served order above, Done · N per mix, independent controls; opening a done row selects it; a refresh keeps the choice, a new mix resets it', () => {
    servePage([card('ws-a', A), card('ws-b', [pageUnit('b1', 'merged', 'merged')]), card('ws-c', [pageUnit('c1', 'queued', 'queued')])])
    const m = mountArea('page')
    let tree = at(m, '#/factonio?tab=work')
    expect([keys(wsCard(tree, 'ws-a')), doneState(wsCard(tree, 'ws-a'))?.slice(0, 2), keys(wsCard(tree, 'ws-b')), doneState(wsCard(tree, 'ws-b'))?.slice(0, 2), doneState(wsCard(tree, 'ws-c'))])
      .toEqual([['a2', 'a4', 'a5'], ['Done · 2', 'false'], ['b1'], ['Done · 1', 'true'], null])
    const ids = [doneState(wsCard(tree, 'ws-a'))?.[2], doneState(wsCard(tree, 'ws-b'))?.[2]]
    expect(new Set(ids).size).toBe(2)
    fire(doneBtn(wsCard(tree, 'ws-a')))
    tree = at(m, '#/factonio?tab=work')
    expect([keys(wsCard(tree, 'ws-a')), doneState(wsCard(tree, 'ws-b'))?.[1], normText(get(wsCard(tree, 'ws-a'), hasCls('fc2-ws-meta')))]).toEqual([['a2', 'a4', 'a5', 'a1', 'a3'], 'true', 'acme/api · 2 of 5 units done'])
    fire(find(get(wsCard(tree, 'ws-a'), byAttr('data-unit', 'a3')), byAttr('data-action', 'open-unit')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work&ws=ws-a&unit=a3')
    servePage([card('ws-a', [...A, pageUnit('a6', 'closed', 'done')])])
    expect(doneState(wsCard(at(m, '#/factonio?tab=work'), 'ws-a'))?.slice(0, 2)).toEqual(['Done · 3', 'true'])
    servePage([card('ws-a', [pageUnit('a1', 'merged', 'merged')])])
    expect(doneState(wsCard(at(m, '#/factonio?tab=work'), 'ws-a'))?.[1]).toBe('true')
    servePage([card('ws-a', A)])
    expect(doneState(wsCard(at(m, '#/factonio?tab=work'), 'ws-a'))?.[1]).toBe('false')
  })

  test('Workstream overview: its own Done · N beside the Work list card, toggled independently; a done row opens that unit', () => {
    servePage([card('ws-a', A)])
    const m = mountArea('page')
    let tree = at(m, '#/factonio?tab=work&ws=ws-a')
    const listId = doneState(wsCard(tree, 'ws-a'))?.[2]
    expect([keys(overview(tree)), doneState(overview(tree))?.slice(0, 2)]).toEqual([['a2', 'a4', 'a5'], ['Done · 2', 'false']])
    expect([typeof listId, listId === doneState(overview(tree))?.[2]]).toEqual(['string', false])
    fire(doneBtn(overview(tree)))
    tree = at(m, '#/factonio?tab=work&ws=ws-a')
    expect([keys(overview(tree)), doneState(wsCard(tree, 'ws-a'))?.[1]]).toEqual([['a2', 'a4', 'a5', 'a1', 'a3'], 'false'])
    fire(find(get(overview(tree), byAttr('data-unit', 'a1')), byAttr('data-action', 'open-unit')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work&ws=ws-a&unit=a1')
    servePage([card('ws-a', [pageUnit('q1', 'queued', 'queued')])], [pageUnit('q1', 'queued', 'queued')])
    tree = at(m, '#/factonio?tab=work&ws=ws-a')
    expect([keys(overview(tree)), doneState(overview(tree))]).toEqual([['q1'], null])
  })
})
