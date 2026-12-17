// The sidebar row's Pause / Resume (#476): one menu item by served `paused` above Archive, the served `Paused` status in
// the existing slot, the inline confirmation, the archive pending-lock posting, the outcome box with served counts and
// lists, and a served 409 refusal kept verbatim with Resume still offered. The Dashboard side lives in
// v2-inspector.test.tsx. No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, describe, expect, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { Mounted, QueryResult } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, keydown, makeStorage, mountArea, must, normText, tick } from './harness'

type Rec = Record<string, unknown>
type Answers = Record<string, unknown>

const S = 'sess_pause'
const CAPS = ['v2_events', 'v2_inbox', 'v2_workstreams', 'v2_refresh', 'v2_trail']
const ok = (data: unknown): QueryResult => ({ data, isLoading: false, isError: false })
const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }
const TAXONOMY = { version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [], stages: [], inbox_kinds: [], card_phases: [], results: [] }
const STATUS_TONES: Rec = { needs_you: 'warn', in_progress: 'info', done: 'ok' }
const ws = (workstream: string, status: string) => ({
  workstream, title: `WS ${workstream}`, repo: 'acme', mode: 'feature', status, status_label: status === 'needs_you' ? 'Needs you' : status, tone: STATUS_TONES[status],
  framing: { define: 'done', design: 'done' }, planned_units: 0, done_units: 0, running_count: 0, needs_you_count: 0, latest_activity_ms: 1, created_ms: 1, version: 'v', units: [],
})
const WORKSTREAMS = { scope: 'session', next_cursor: null, has_more: false, total_count: 2, counts: { needs_you: 1, in_progress: 1 },
  workstreams: [ws('alpha', 'needs_you'), ws('beta', 'in_progress')] }
const INBOX = { scope: 'session', version: 'i', summary: { need_you_count: 0, running_count: 0, preview: [], outside_need_you_count: 0 }, items: [] }
const status = (caps: string[]) => ({ ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: caps,
  attention: { need_you_count: 0, running_count: 0, preview: [] } })

afterEach(() => { env.queryData = {} })

/** Answer `['factonio','v2',...rest]` queries by `rest.join('/')`; anything unlisted stays loading. */
function mountRail(opts: { answers: Answers; rest?: (p: string, o?: unknown) => unknown }): Mounted {
  env.queryData = { v2: (o: UseQueryOptions<unknown>) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return Object.hasOwn(opts.answers, k) ? ok(opts.answers[k]) : LOADING
  } }
  return mountArea('pane', { focused: S, storage: makeStorage(), ...(opts.rest ? { rest: opts.rest } : {}) })
}
const section = (tree: unknown, id: string) => get(tree, n => n.type === 'section' && n.props['data-ws'] === id, `workstream ${id}`)
const sessionAnswers = (o: Answers): Answers => ({ 'meta/taxonomy': TAXONOMY, [`inbox/session/${S}`]: INBOX, ...o })

describe('sidebar pause and resume (served `paused`)', () => {
  const PAUSE_CAPS = [...CAPS, 'workstream_pause', 'workstream_resume']
  const PAUSED = { paused: true, status: 'waiting', status_label: 'Paused', tone: 'muted', status_reason: null }
  /** alpha with `over` merged in; every other row as served. */
  const withAlpha = (over: Rec, caps: string[] = PAUSE_CAPS) => sessionAnswers({
    status: status(caps),
    [`workstreams/session/${S}`]: { ...WORKSTREAMS, workstreams: WORKSTREAMS.workstreams.map(w => (w.workstream === 'alpha' ? { ...w, ...over } : { ...w, paused: false })) },
  })
  const menuItems = (m: Mounted) => {
    fire(find(section(m.render(), 'alpha'), byAttr('data-action', 'ws-menu')))
    return findAll(section(m.render(), 'alpha'), byAttr('role', 'menuitem')).map(h => [h.node.props['data-action'], normText(h.node)])
  }
  const PAUSE_ANSWER = { ok: true, workstream: 'alpha', paused: true, already_paused: false, decision_id: 'd_p1',
    running: [{ card_id: 't_r1', phase: 'build', title: 'Build one', branch: 'b', head_sha: 'abc' }], held: ['t_h1', 't_h2'], pending_decisions: 2,
    forge_operations: [{ card_id: 't_r1', kind: 'publish_change', url: null, head_sha: 'abc' }] }
  const RESUME_ANSWER = { ok: true, workstream: 'alpha', paused: false, already_resumed: false, resume_incomplete: false, decision_id: 'd_r1',
    released: ['t_h1'], invalidated: [{ card_id: 't_v1', reason: 'Branch head moved from abc1234 to def5678.' }], started: [{ card_id: 't_s1', phase: 'verify-code' }],
    unblocked: [], incomplete: [], pending_decisions: 1, next_steps: ['Approve the design of alpha.'], warnings: ['The inbox could not be read.'] }

  test('one item by served paused, directly above Archive: Pause (false), Resume (true), neither (null or no capabilities)', () => {
    const items = (over: Rec, caps?: string[]) => menuItems(mountRail({ answers: withAlpha(over, caps) }))
    expect(items({ paused: false })).toEqual([['ws-open', 'Open in page ↗'], ['ws-pause', 'Pause'], ['ws-archive', 'Archive']])
    expect(items(PAUSED)).toEqual([['ws-open', 'Open in page ↗'], ['ws-resume', 'Resume'], ['ws-archive', 'Archive']])
    expect(items({ paused: null })).toEqual([['ws-open', 'Open in page ↗'], ['ws-archive', 'Archive']])
    expect(items({ paused: false }, CAPS)).toEqual([['ws-open', 'Open in page ↗'], ['ws-archive', 'Archive']])
    expect(items({ paused: false }, [...CAPS, 'workstream_pause'])).toEqual([['ws-open', 'Open in page ↗'], ['ws-archive', 'Archive']])
  })

  test('a paused row shows the served Paused status in the existing slot with the two-bar glyph and reads nothing more', () => {
    const plain = mountRail({ answers: withAlpha({ paused: false }) })
    plain.render()
    const before = env.queries.map(q => (q.key as QueryKey).join('/')).sort()
    const m = mountRail({ answers: withAlpha(PAUSED) })
    const meta = get(section(m.render(), 'alpha'), hasCls('fc2-rws-meta'))
    const badge = get(meta, hasCls('fc2-badge'))
    expect([normText(badge), findAll(meta, hasCls('fc2-badge')).length, find(badge, n => n.type === 'svg') === null]).toEqual(['Paused', 1, false])
    expect(env.queries.map(q => (q.key as QueryKey).join('/')).sort()).toEqual(before)
    // After resume the fresh served status returns as it is: Needs you, no glyph of its own beyond its tone.
    const back = get(section(mountRail({ answers: withAlpha({ paused: false }) }).render(), 'alpha'), hasCls('fc2-rws-meta'))
    expect(normText(get(back, hasCls('fc2-badge')))).toBe('Needs you')
  })

  test('Pause: the inline confirmation posts {confirmed: true}, refetches /v2, then the outcome shows the four served counts until Close', async () => {
    const m = mountRail({ answers: withAlpha({ paused: false }), rest: () => PAUSE_ANSWER })
    const at = (action: string) => find(section(m.render(), 'alpha'), byAttr('data-action', action))
    menuItems(m)
    fire(at('ws-pause'))
    const group = get(section(m.render(), 'alpha'), byAttr('role', 'group'))
    expect([group.props['aria-label'], normText(get(group, hasCls('fc2-act-consequence'))), m.focusLog.at(-1), m.posts()]).toEqual(['Pause WS alpha',
      'Pause this workstream? No new card starts, and Factonio publishes and lands nothing, until you resume. A card that is already running is not stopped: it finishes and keeps its commit.', 'Pause', []])
    fire(at('confirm-pause'))
    await tick()
    expect([m.posts(), m.client.invalidated, env.notifications]).toEqual([[{ path: '/workstreams/alpha/pause', opts: { method: 'POST', body: { confirmed: true } } }], ['factonio/v2'], []])
    const out = get(section(m.render(), 'alpha'), byAttr('data-outcome', 'pause'))
    expect([out.props['role'], normText(out)]).toEqual(['status', 'Paused. No new card starts until you resume. Still running 1 Held 2 Waiting for your decision 2 Already sent to the forge 1 Factonio cannot recall what was already sent. Open in page ↗ Close'])
    expect(get(out, n => n.type === 'a').props['href']).toBe('/factonio?tab=work&ws=alpha')
    fire(at('close-outcome'))
    expect(find(section(m.render(), 'alpha'), byAttr('data-outcome', 'pause'))).toBeNull()
    // A repeat says nothing changed; no recall sentence without a sent operation.
    const again = mountRail({ answers: withAlpha({ paused: false }), rest: () => ({ ...PAUSE_ANSWER, already_paused: true, forge_operations: [], pending_decisions: null }) })
    fire(find(section(again.render(), 'alpha'), byAttr('data-action', 'ws-menu')))
    fire(find(section(again.render(), 'alpha'), byAttr('data-action', 'ws-pause')))
    fire(find(section(again.render(), 'alpha'), byAttr('data-action', 'confirm-pause')))
    await tick()
    expect(normText(get(section(again.render(), 'alpha'), byAttr('data-outcome', 'pause'))))
      .toBe('Already paused. Nothing changed. Still running 1 Held 2 Waiting for your decision — Already sent to the forge 0 Open in page ↗ Close')
  })

  test('Pause in flight: the confirm reads Pausing…, Cancel and Escape do nothing, and it stays single-flight', async () => {
    let settle: (v: unknown) => void = () => undefined
    const m = mountRail({ answers: withAlpha({ paused: false }), rest: () => new Promise(r => { settle = r }) })
    const at = (action: string) => find(section(m.render(), 'alpha'), byAttr('data-action', action))
    menuItems(m)
    fire(at('ws-pause'))
    fire(at('confirm-pause'))
    const busy = must(at('confirm-pause'), 'confirm').node
    expect([normText(busy), busy.props['disabled'], busy.props['aria-busy'], must(at('cancel-pause'), 'cancel').node.props['disabled']]).toEqual(['Pausing…', true, 'true', true])
    keydown(get(section(m.render(), 'alpha'), byAttr('role', 'group')), 'Escape')
    fire(must(at('confirm-pause'), 'confirm'))
    await tick()
    expect([at('confirm-pause') === null, m.posts().length]).toEqual([false, 1])
    settle(PAUSE_ANSWER)
    await tick()
    expect([at('confirm-pause'), find(section(m.render(), 'alpha'), byAttr('data-outcome', 'pause')) === null]).toEqual([null, false])
  })

  test('Cancel or Escape closes a confirmation without a post and hands focus back to the menu button', () => {
    const m = mountRail({ answers: withAlpha(PAUSED) })
    const at = (action: string) => find(section(m.render(), 'alpha'), byAttr('data-action', action))
    menuItems(m)
    fire(at('ws-resume'))
    fire(at('cancel-resume'))
    expect([at('confirm-resume'), m.focusLog.at(-1)]).toEqual([null, 'Actions for WS alpha'])
    menuItems(m)
    fire(at('ws-resume'))
    keydown(get(section(m.render(), 'alpha'), byAttr('role', 'group')), 'Escape')
    expect([at('confirm-resume'), m.focusLog.at(-1), m.posts()]).toEqual([null, 'Actions for WS alpha', []])
  })

  test('Resume: the outcome shows the served counts, out-of-date reasons, next steps and warnings, and approves nothing', async () => {
    const m = mountRail({ answers: withAlpha(PAUSED), rest: () => RESUME_ANSWER })
    const at = (action: string) => find(section(m.render(), 'alpha'), byAttr('data-action', action))
    menuItems(m)
    fire(at('ws-resume'))
    expect(normText(get(section(m.render(), 'alpha'), hasCls('fc2-act-consequence')))).toBe('Resume this workstream? Factonio first checks the current branches, cards and approvals. Held cards that still apply are released. A check held for a commit that is no longer the branch head is not run. Resuming approves nothing.')
    fire(at('confirm-resume'))
    await tick()
    expect(m.posts()).toEqual([{ path: '/workstreams/alpha/resume', opts: { method: 'POST', body: { confirmed: true } } }])
    const out = get(section(m.render(), 'alpha'), byAttr('data-outcome', 'resume'))
    expect(normText(out)).toBe('Resumed. No approval was given. 1 decision is still waiting in Needs you. Released 1 Out of date 1 Started 1 Out of date, so not run'
      + ' Branch head moved from abc1234 to def5678. Next steps Approve the design of alpha. Warnings The inbox could not be read. All in Ledger ↗ Close')
    expect(get(out, n => n.type === 'a').props['href']).toBe('/factonio?tab=ledger&workstream=alpha')
    for (const [answer, text] of [[{ ...RESUME_ANSWER, already_resumed: true }, 'Already resumed. Nothing else was started. All in Ledger ↗ Close'],
      [{ ...RESUME_ANSWER, released: [], invalidated: [], started: [], pending_decisions: 0, next_steps: [], warnings: [] }, 'Resumed. No approval was given. Nothing was held, so nothing was released. All in Ledger ↗ Close']] as const) {
      const r = mountRail({ answers: withAlpha(PAUSED), rest: () => answer })
      fire(find(section(r.render(), 'alpha'), byAttr('data-action', 'ws-menu')))
      fire(find(section(r.render(), 'alpha'), byAttr('data-action', 'ws-resume')))
      fire(find(section(r.render(), 'alpha'), byAttr('data-action', 'confirm-resume')))
      await tick()
      expect(normText(get(section(r.render(), 'alpha'), byAttr('data-outcome', 'resume')))).toBe(text)
    }
  })

  test('a 409 refusal (resume_incomplete, state_unknown, other_board) shows the served message verbatim; the row stays Paused and Resume stays offered', async () => {
    for (const blocked of ['resume_incomplete', 'state_unknown', 'other_board']) {
      const message = `Resume of alpha (pause d_p1) was refused: ${blocked}.`
      const detail = { ...RESUME_ANSWER, ok: false, paused: true, resume_incomplete: blocked === 'resume_incomplete', incomplete: ['CI is pending.'], blocked_by: blocked, code: 'conflict', error: message, message }
      const m = mountRail({ answers: withAlpha(PAUSED), rest: () => Promise.reject({ status: 409, body: { detail } }) })
      const at = (action: string) => find(section(m.render(), 'alpha'), byAttr('data-action', action))
      menuItems(m)
      fire(at('ws-resume'))
      fire(at('confirm-resume'))
      await tick()
      const row = section(m.render(), 'alpha')
      expect([blocked, normText(get(row, byAttr('role', 'alert'))), find(row, byAttr('data-outcome', 'resume')), normText(get(get(row, hasCls('fc2-rws-meta')), hasCls('fc2-badge')))])
        .toEqual([blocked, message, null, 'Paused'])
      expect([normText(must(at('confirm-resume'), 'confirm').node), m.client.invalidated]).toEqual(['Resume', ['factonio/v2']])
      expect(menuItems(m).map(([a]) => a)).toEqual(['ws-open', 'ws-resume', 'ws-archive'])
    }
  })
})
