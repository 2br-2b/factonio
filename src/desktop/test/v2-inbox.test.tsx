// The Work tab's gates (page-work-tab): landing tab with the global need-you badge, "Needs you · N" then the
// collapsible "Being handled · N" as rows that select a gate, the master-detail selection (default, `?item=`, the
// `inbox` / `workstreams` aliases, Back to Work, a closed gate), the gate detail (the shared intervention card: served
// text, actions, draft buttons, lazy detail, technical details last; its links and "Archive workstream…"), the empty
// state and the loading / error / unsupported states.
import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import type { UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult } from './harness'
import { atLocation, byAttr, env, find, findAll, fire, get, hasCls, mountArea, must, normText, patchHost, text, tick } from './harness'

type Opts = UseQueryOptions<unknown>
type Rec = Record<string, unknown>

const WS = 'acme-api-i42'
// One clock for every fixture: a list item and a detail built from the same fixture serve the same item.
const NOW = Date.now()
const ok = (data: unknown): QueryResult => ({ data, isLoading: false, isError: false })
const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }
const CAPS = ['v2_inbox', 'v2_meta_taxonomy', 'v2_workstreams']
const statusOf = (caps: string[] = CAPS) => ({ ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: caps, attention: null })
const TAXONOMY = {
  version: '1', decision_types: [], results: [], categories: [], stages: [], workstream_statuses: [], phases: [],
  inbox_kinds: [{ code: 'land_change', label: 'Land change' }, { code: 'reply_blocked', label: 'Blocked card' }],
  intervention_types: [{ code: 'decision', label: 'Decision' }, { code: 'blocker', label: 'Blocker' }, { code: 'gate', label: 'Gate' }, { code: 'message', label: 'Message' }],
}

const action = (over: Rec = {}) => ({
  kind: 'land_change', label: 'Land change', consequence_label: 'Merges change 42.', enabled: true, disabled_reason: null, endpoint: '/land-change',
  method: 'POST', pins: { repo: 'acme/api', change_id: 42 }, inputs: [], confirmation: 'none', accepts_idempotency_key: false, ...over,
})

/** A served intervention names its request (a detail built from the same fixture serves the same one). */
const withKey = <T extends Rec>(it: T): T => {
  const iv = it['intervention'] as Rec | undefined
  return iv === undefined || 'request_key' in iv ? it : { ...it, intervention: { ...iv, request_key: `k-${String(it['id'])}-${String(iv['type'])}` } }
}

const item = (over: Rec = {}) => withKey({
  id: 'land_change-0000000000000001', kind: 'land_change', needs_you: true, title: 'PR #42 is ready to land',
  sentence: 'A verified Change with a green Merge Gate waits for you to land it.', context: 'Acme API retries', workstream: WS,
  unit_key: 'pr:42', repo: 'acme-api', card_id: 't_aaaa1111', created_ms: NOW - 5 * 60000, deep_link: `/v2/workstreams/${WS}`,
  actions: [action()], ...over,
})

const LAND = item()
const REPLY = item({
  id: 'reply_blocked-0000000000000002', kind: 'reply_blocked', title: 'Which retry budget applies?', sentence: 'A worker is blocked and waits for your reply.',
  context: 'Blocked: 3 or 5 retries?', unit_key: 'pr:43', card_id: 't_bbbb2222', actions: [],
})
const REPLY_2 = { ...REPLY, id: 'reply_blocked-0000000000000007', title: 'Which base branch?', card_id: 't_cccc3333' }
const HARNESS = item({
  id: 'approve_harness-0000000000000003', kind: 'approve_harness', title: 'Approve the harness of acme-api', workstream: null, unit_key: null, card_id: null,
  sentence: 'The live .factonio/ harness is not approved; Mechanical Verification waits for you.', context: null, created_ms: null,
  actions: [action({ kind: 'approve_harness', label: 'Approve harness', endpoint: '/repos/acme-api/harness/approve', pins: { expected_digest: 'feedbeef00' } })],
})
const AUDIT = item({ id: 'audit_finding-0000000000000004', kind: 'audit_finding', title: 'Override (gate loosening)', unit_key: null, actions: [] })
const AUDIT_LOOSE = item({ id: 'audit_finding-0000000000000005', kind: 'audit_finding', title: 'Accept risk (weak evidence)', workstream: null, unit_key: null, actions: [] })
const HANDLED = item({
  id: 'review_rejection-0000000000000006', kind: 'review_rejection', needs_you: false, title: 'Rail unit', sentence: 'Verification did not pass this unit; countersign the round to accept it.',
  context: 'A Build retry is running.', unit_key: 'pr:44',
  actions: [action({ kind: 'countersign', label: 'Countersign', enabled: false, disabled_reason: 'A Build retry is running; countersign opens when it ends.', endpoint: '/countersign' })],
})

const inboxOf = (items: unknown[], need = items.filter(i => (i as Rec)['needs_you']).length, running = 0) =>
  ({ scope: 'global', version: 'i1', summary: { need_you_count: need, running_count: running, preview: [] }, items })

let seen: Opts[] = []

/** Answer `/status`, the taxonomy and the global inbox; every other `/v2` query stays loading. */
function v2Env(inbox: QueryResult, { caps = CAPS }: { caps?: string[] } = {}): void {
  seen = []
  const answers: Record<string, QueryResult> = { status: ok(statusOf(caps)), taxonomy: ok(TAXONOMY), inbox }
  env.queryData = { v2: (o: Opts) => { seen.push(o); return answers[String(o.queryKey[2])] ?? LOADING } }
}

/** Re-render under the live route (twice, so effects settle). */
const again = (m: Mounted): unknown => { m.render(); return m.render() }

/** Move to `hash`, then render. */
const at = (m: Mounted, hash: string): unknown => atLocation(hash, () => again(m))

const panel = (tree: unknown): HostNode => get(tree, byAttr('role', 'tabpanel'), 'tab panel')
const list = (tree: unknown): HostNode => get(tree, hasCls('fc2-work-list'), 'work list')
const detail = (tree: unknown): HostNode => get(tree, hasCls('fc2-work-detail'), 'work detail')
const picks = (tree: unknown) => findAll(tree, hasCls('fc2-pick')).map(h => h.node)
const pickById = (tree: unknown, id: string) => get(tree, n => hasCls('fc2-pick')(n) && n.props['data-id'] === id, `pick ${id}`)
const gateSections = (tree: unknown) => findAll(list(tree), n => hasCls('fc2-sec')(n) && n.props['data-section'] !== 'workstreams').map(h => ({
  section: h.node.props['data-section'], head: normText(get(h.node, hasCls('fc2-sec-head'))), ids: picks(h.node).map(n => n.props['data-id']),
}))
const links = (n: HostNode) => findAll(n, byAttr('data-action', 'open-link')).map(h => [normText(h.node), h.node.props['data-href']])
const picked = (tree: unknown) => get(tree, hasCls('fc2-work')).props['data-picked']
const gate = (tree: unknown) => get(detail(tree), hasCls('fc2-work-item'), 'gate detail')

beforeEach(() => {
  env.navigations.length = 0
  env.notifications.length = 0
})
afterEach(() => { env.queryData = {} })

describe('Work tab: gates', () => {
  test('lands on Work; the tab carries the global need-you count from GET /v2/inbox?scope=global', async () => {
    v2Env(ok(inboxOf([LAND, REPLY, HANDLED])))
    const m = mountArea('page')
    const tree = at(m, '#/factonio')
    expect(panel(tree).props['data-tab']).toBe('work')
    const tab = get(tree, byAttr('id', 'fc2-tab-work'))
    expect([normText(tab), get(tab, byAttr('data-badge', 'need-you')).props['aria-label']]).toEqual(['Work 2', '2 need you'])
    const q = seen.filter(o => o.queryKey[2] === 'inbox' && o.queryKey[3] !== 'item')
    expect(q.length).toBeGreaterThan(1)
    expect(new Set(q.map(o => JSON.stringify(o.queryKey)))).toEqual(new Set([JSON.stringify(['factonio', 'v2', 'inbox', 'global'])]))
    m.rests.length = 0
    await q[0]?.queryFn({} as never)
    expect(m.rests.map(r => r.path)).toEqual(['/v2/inbox?scope=global'])
    // Without `v2_interventions` the selected gate's detail is never read.
    expect(seen.filter(o => o.queryKey[3] === 'item').every(o => o.enabled === false)).toBe(true)
    // Zero (or not loaded) shows no badge.
    v2Env(ok(inboxOf([HANDLED])))
    expect(find(at(mountArea('page'), '#/factonio'), byAttr('data-badge', 'need-you'))).toBeNull()
    v2Env(LOADING)
    expect(normText(get(at(mountArea('page'), '#/factonio'), byAttr('id', 'fc2-tab-work')))).toBe('Work')
  })

  test('"Needs you · N" then the open, collapsible "Being handled · N (nothing needed from you)", in served order', () => {
    v2Env(ok(inboxOf([LAND, REPLY, HARNESS, HANDLED])))
    const m = mountArea('page')
    let tree = at(m, '#/factonio?tab=work')
    expect(gateSections(tree)).toEqual([
      { section: 'needs-you', head: 'Needs you · 3', ids: [LAND.id, REPLY.id, HARNESS.id] },
      { section: 'being-handled', head: 'Being handled · 1 (nothing needed from you)', ids: [HANDLED.id] },
    ])
    expect(find(tree, byAttr('data-empty', 'inbox'))).toBeNull()
    const handled = get(list(tree), byAttr('data-section', 'being-handled'))
    expect(get(handled, hasCls('fc2-disc-btn')).props['aria-expanded']).toBe('true')
    fire(find(handled, hasCls('fc2-disc-btn')))
    tree = again(m)
    expect([get(list(tree), hasCls('fc2-disc-btn')).props['aria-expanded'], find(list(tree), byAttr('data-id', HANDLED.id)), env.navigations]).toEqual(['false', null, []])
  })

  test('a row is its title over kind · repository · age (being handled: its served sentence); no actions in the list', () => {
    v2Env(ok(inboxOf([LAND, HARNESS, HANDLED])))
    const tree = at(mountArea('page'), '#/factonio?tab=work')
    const row = (id: string) => [normText(get(pickById(tree, id), hasCls('fc2-pick-title'))), normText(get(pickById(tree, id), hasCls('fc2-pick-sub'))), get(pickById(tree, id), n => n.type === 'svg').props['aria-label']]
    expect(row(LAND.id)).toEqual(['PR #42 is ready to land', 'Land change · acme-api · 5m ago', 'Needs you'])
    // An unknown kind label renders the raw code; a dateless item has no age.
    expect(row(HARNESS.id)).toEqual(['Approve the harness of acme-api', 'approve_harness · acme-api', 'Needs you'])
    expect(row(HANDLED.id)).toEqual(['Rail unit', HANDLED.sentence, 'Being handled'])
    expect(findAll(list(tree), hasCls('fc2-act'))).toEqual([])
  })

  test('master-detail: the first needs-you gate is the default detail; a row picks its gate and keeps the list filters', () => {
    v2Env(ok(inboxOf([HANDLED, LAND, HARNESS])))
    const m = mountArea('page')
    let tree = at(m, '#/factonio?tab=work&status=done')
    // Default: not picked (a narrow page shows the list alone), the first needs-you row reads as current.
    expect([picked(tree), gate(tree).props['data-id'], pickById(tree, LAND.id).props['aria-current'], m.focusLog]).toEqual(['false', LAND.id, 'true', []])
    fire(find(list(tree), n => hasCls('fc2-pick')(n) && n.props['data-id'] === HARNESS.id))
    expect(env.navigations.at(-1)).toBe(`/factonio?tab=work&item=${HARNESS.id}&status=done`)
    tree = at(m, `#/factonio?tab=work&item=${HARNESS.id}&status=done`)
    expect([picked(tree), gate(tree).props['data-id'], pickById(tree, HARNESS.id).props['aria-current'], pickById(tree, LAND.id).props['aria-current']]).toEqual(['true', HARNESS.id, 'true', undefined])
    // A pick moves focus to the detail once (the list it was made in may be hidden).
    expect(m.focusLog).toEqual(['Selected work'])
    again(m)
    expect(m.focusLog).toEqual(['Selected work'])
    fire(find(detail(tree), byAttr('data-action', 'back-to-work')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work&status=done')
    // Nothing needs you and nothing routed: nothing is selected.
    v2Env(ok(inboxOf([HANDLED])))
    expect(normText(get(detail(at(mountArea('page'), '#/factonio?tab=work')), byAttr('data-empty', 'not-found')))).toBe('Nothing is selected Pick a gate or a workstream on the left.')
  })

  test('legacy ?tab=inbox&item= opens the same gate in Work; a gate that has since closed says so', () => {
    v2Env(ok(inboxOf([LAND, HARNESS])))
    const legacy = at(mountArea('page'), `#/factonio?tab=inbox&item=${HARNESS.id}`)
    expect([panel(legacy).props['data-tab'], picked(legacy), gate(legacy).props['data-id']]).toEqual(['work', 'true', HARNESS.id])
    const m = mountArea('page')
    const closed = detail(at(m, '#/factonio?tab=work&item=gone-1'))
    expect(normText(closed)).toBe('Back to Work That gate is closed It was handled since this link was made.')
    fire(find(closed, byAttr('data-action', 'back-to-work')))
    expect(env.navigations.at(-1)).toBe('/factonio?tab=work')
  })

  test('the gate detail is its intervention card: title, kind, sentence, context, actions only when it needs you, ids last, ways out', () => {
    v2Env(ok(inboxOf([LAND, HARNESS, AUDIT, AUDIT_LOOSE, HANDLED])))
    const open = (id: string) => gate(at(mountArea('page'), `#/factonio?tab=work&item=${id}`))
    const land = open(LAND.id)
    expect([normText(get(land, hasCls('fc2-iv-headline'))), normText(get(land, hasCls('fc2-iv-meta'))), normText(get(land, byAttr('data-part', 'sentence'))), normText(get(land, hasCls('fc2-item-context')))])
      .toEqual(['PR #42 is ready to land', 'Land change · acme-api · 5m ago', LAND.sentence, 'Acme API retries'])
    // An older backend (no `intervention`) says what is missing; the ids sit in the closed Technical details.
    expect(normText(get(land, byAttr('data-part', 'notice')))).toContain('does not serve decision details')
    expect(normText(land)).not.toContain('t_aaaa1111')
    const tech = get(land, byAttr('data-disc', 'Technical details'))
    expect(get(tech, hasCls('fc2-disc-btn')).props['aria-expanded']).toBe('false')
    expect(findAll(land, hasCls('fc2-act')).map(h => [h.node.props['data-kind'], normText(get(h.node, n => n.type === 'button'))])).toEqual([['land_change', 'Land change']])
    expect(links(land)).toEqual([['Open in the Inspector', `/factonio?tab=work&ws=${WS}&unit=pr%3A42`]])
    fire(find(land, byAttr('data-action', 'open-link')))
    expect(env.navigations.at(-1)).toBe(`/factonio?tab=work&ws=${WS}&unit=pr%3A42`)
    const m = mountArea('page')
    fire(find(gate(at(m, `#/factonio?tab=work&item=${LAND.id}`)), n => hasCls('fc2-disc-btn')(n) && normText(n) === 'Technical details'))
    expect(normText(get(gate(at(m, `#/factonio?tab=work&item=${LAND.id}`)), byAttr('data-disc', 'Technical details')))).toContain('Card t_aaaa1111 Workstream acme-api-i42 Unit pr:42 Repository acme-api')
    // A being-handled gate shows its served sentence and no control.
    const handled = open(HANDLED.id)
    expect([handled.props['data-needs'], findAll(handled, hasCls('fc2-act')), normText(get(handled, hasCls('fc2-lane-reason')))]).toEqual(['false', [], HANDLED.sentence])
    // Deep links: harness → Open harness, audit → View in the Ledger (plus the Inspector when it names a workstream).
    expect(links(open(HARNESS.id))).toEqual([['Open harness', '/factonio?tab=settings&repo=acme-api&harness=1']])
    expect(links(open(AUDIT.id))).toEqual([['Open in the Inspector', `/factonio?tab=work&ws=${WS}`], ['View in the Ledger', '/factonio?tab=ledger&preset=flagged']])
    expect(links(open(AUDIT_LOOSE.id))).toEqual([['View in the Ledger', '/factonio?tab=ledger&preset=flagged']])
  })

  test('a specialist rejection gate: served kind, sentence and context, its countersign the one filled control, Open in the Inspector', () => {
    const sign = action({ kind: 'countersign_specialists', label: 'Countersign 1 specialist review', consequence_label: 'Accepts the failing required specialist reviews (sdk-compat) of change 42.',
      endpoint: '/countersign', pins: { repo: 'acme-api', change_id: 42, expected_head_sha: 'a'.repeat(40), specialist_reviewer_ids: ['sdk-compat'], policy_revision: 'b'.repeat(64), base_branch: 'main' },
      inputs: [{ name: 'why', label: 'Why', type: 'multiline', required: true, max_length: 4000 }], confirmation: 'confirm', accepts_idempotency_key: true })
    const SPECIALIST = item({ id: 'specialist_rejection-0000000000000009', kind: 'specialist_rejection', title: 'Retry budget', sentence: 'A required specialist reviewer rejected this unit or was inconclusive; countersign the failing reviews or fix the Change.',
      context: 'SDK compatibility rejected this Change.', actions: [sign] })
    seen = []
    const taxonomy = { ...TAXONOMY, inbox_kinds: [...TAXONOMY.inbox_kinds, { code: 'specialist_rejection', label: 'Specialist rejection' }] }
    env.queryData = { v2: (o: Opts) => ({ status: ok(statusOf()), taxonomy: ok(taxonomy), inbox: ok(inboxOf([SPECIALIST])) } as Record<string, QueryResult>)[String(o.queryKey[2])] ?? LOADING }
    const tree = at(mountArea('page'), `#/factonio?tab=work&item=${SPECIALIST.id}`)
    const g = gate(tree)
    expect([g.props['data-kind'], normText(get(g, hasCls('fc2-iv-meta'))), normText(get(g, byAttr('data-part', 'sentence'))), normText(get(g, hasCls('fc2-item-context')))])
      .toEqual(['specialist_rejection', 'Specialist rejection · acme-api · 5m ago', SPECIALIST.sentence, 'SDK compatibility rejected this Change.'])
    expect([findAll(g, hasCls('fc2-act')).map(h => h.node.props['data-kind']), get(g, hasCls('fc2-item-act')).props['data-emphasis']]).toEqual([['countersign_specialists'], 'primary'])
    expect(links(g)).toEqual([['Open in the Inspector', `/factonio?tab=work&ws=${WS}&unit=pr%3A42`]])
    expect(normText(get(list(tree), byAttr('data-section', 'needs-you')))).toContain('Retry budget')
  })

  test('an older backend\'s blocked card: the missing-context notice, its served message start and one generic draft naming the card', async () => {
    v2Env(ok(inboxOf([REPLY, REPLY_2, LAND])))
    const hash = `#/factonio?tab=work&item=${REPLY.id}`
    const draft = 'Re: Factonio card t_bbbb2222 (Which retry budget applies?)\n\nMy reply: '
    expect(find(at(mountArea('page'), `#/factonio?tab=work&item=${LAND.id}`), byAttr('data-action', 'draft-response'))).toBeNull()
    const drafts: unknown[][] = []
    const restore = patchHost({ composer: { insertText: async (...a: unknown[]) => { drafts.push(a); return true }, focus: () => undefined, submit: () => { throw new Error('never submit') } } })
    try {
      const m = mountArea('page')
      const card = gate(at(m, hash))
      expect([normText(get(card, byAttr('data-part', 'notice'))), normText(get(card, byAttr('data-sec', 'Worker message')))])
        .toEqual(['This Factonio backend does not serve decision details. Update Factonio, then reload Hermes. Below is what it did serve.', 'Worker message Blocked: 3 or 5 retries?'])
      const btn = get(card, byAttr('data-action', 'draft-response'))
      expect([normText(btn), btn.props['className'], normText(get(card, byAttr('data-part', 'effect')))])
        .toEqual(['Draft a reply', 'fc2-btn fc2-btn--pri', 'Puts this draft in the chat composer. Nothing is sent or changed until you send it.'])
      expect(normText(card)).not.toContain('Reply in chat')
      fire(find(card, byAttr('data-action', 'draft-response')))
      await tick()
      const fb = get(gate(at(m, hash)), n => n.props['data-placed'] !== undefined)
      expect([drafts, fb.props['data-placed'], normText(fb), m.posts()]).toEqual([[[null, draft, { mode: 'block' }]], 'composer', 'In the chat composer. Not sent.', []])
      // Another blocked gate in the same detail starts without the previous gate's status.
      const fresh = find(gate(at(m, `#/factonio?tab=work&item=${REPLY_2.id}`)), n => n.props['data-placed'] !== undefined)
      expect(fresh).toBeNull()
    } finally { restore() }
    const clip: string[] = []
    const noComposer = patchHost({ composer: {} })
    try {
      const m = mountArea('page', { ctx: { os: { writeClipboard: async (t: string) => { clip.push(t); return true } } } })
      fire(find(gate(at(m, hash)), byAttr('data-action', 'draft-response')))
      await tick()
      const fb = get(gate(at(m, hash)), n => n.props['data-placed'] !== undefined)
      expect([clip, fb.props['data-placed'], normText(fb)]).toEqual([[draft], 'clipboard', 'Copied. No chat composer is open.'])
    } finally { noComposer() }
  })

  test('empty: "Nothing needs you"; being-handled items still list under the calm card', () => {
    v2Env(ok(inboxOf([], 0, 3)))
    const empty = list(at(mountArea('page'), '#/factonio?tab=work'))
    expect(get(empty, byAttr('data-state', 'empty'))).toBeTruthy()
    expect(normText(get(empty, byAttr('data-empty', 'inbox')))).toBe('Nothing needs you 3 units are moving without you. New gates appear here and on the Beacon.')
    v2Env(ok(inboxOf([HANDLED], 0, 0)))
    const tree = at(mountArea('page'), '#/factonio?tab=work')
    expect(normText(get(list(tree), hasCls('fc2-calm-title')))).toBe('Nothing needs you')
    expect(normText(get(list(tree), byAttr('data-empty', 'inbox')))).toContain('The factory is idle.')
    expect(gateSections(tree).map(s => s.head)).toEqual(['Being handled · 1 (nothing needed from you)'])
  })

  test('the quiet audit link shows once under the gates when summary.audit_count > 0, also under the calm card', () => {
    const foot = (summary: Rec, items: unknown[] = [LAND]) => {
      v2Env(ok({ ...inboxOf(items), summary: { ...inboxOf(items).summary, ...summary } }))
      return findAll(list(at(mountArea('page'), '#/factonio?tab=work')), hasCls('fc2-audit-link')).map(h => [normText(h.node), h.node.props['href']])
    }
    expect(foot({ audit_count: 2 })).toEqual([['2 audit findings \u2197', '/factonio?tab=ledger&preset=flagged']])
    expect(foot({ audit_count: 1 }, [])).toEqual([['1 audit finding \u2197', '/factonio?tab=ledger&preset=flagged']])
    expect([foot({ audit_count: 0 }), foot({})]).toEqual([[], []])
  })

  test('a gate naming a workstream offers "Archive workstream…": inline confirmation, server refusal shown, /v2 refetched', async () => {
    const refusal = { status: 409, body: { detail: { ok: false, refused: true, error: 'The workstream has running cards.', code: 'conflict', message: 'The workstream has running cards.' } } }
    v2Env(ok(inboxOf([LAND, HARNESS])))
    const m = mountArea('page', { rest: () => Promise.reject(refusal) })
    const body = (id: string) => gate(at(m, `#/factonio?tab=work&item=${id}`))
    expect(find(body(HARNESS.id), byAttr('data-action', 'ws-archive'))).toBeNull()
    expect(normText(get(body(LAND.id), byAttr('data-action', 'ws-archive')))).toBe('Archive workstream\u2026')
    fire(find(body(LAND.id), byAttr('data-action', 'ws-archive')))
    expect(m.posts()).toEqual([])
    fire(find(body(LAND.id), byAttr('data-action', 'cancel-archive')))
    expect(find(body(LAND.id), byAttr('data-action', 'confirm-archive'))).toBeNull()
    fire(find(body(LAND.id), byAttr('data-action', 'ws-archive')))
    fire(find(body(LAND.id), byAttr('data-action', 'confirm-archive')))
    await tick()
    expect(m.posts()).toEqual([{ path: `/workstreams/${WS}/archive`, opts: { method: 'POST', body: { confirmed: true } } }])
    expect([normText(get(body(LAND.id), byAttr('role', 'alert'))), m.client.invalidated, env.notifications.at(-1)])
      .toEqual(['The workstream has running cards.', ['factonio/v2'], { kind: 'error', message: 'The workstream has running cards.' }])
  })

  test('loading, error (server message), stale content with the paused note, and an older backend', () => {
    const state = (r: QueryResult, caps?: string[]) => {
      v2Env(r, caps === undefined ? {} : { caps })
      return list(at(mountArea('page'), '#/factonio?tab=work'))
    }
    expect(get(state(LOADING), hasCls('fc2-state')).props['data-state']).toBe('loading')
    const err = { data: undefined, isLoading: false, isError: true, error: new Error('503: {"detail":{"code":"store_unavailable","message":"kanban.db is unreadable."}}') } as QueryResult
    const failed = get(state(err), hasCls('fc2-state'))
    expect([failed.props['data-state'], failed.props['role'], normText(failed)]).toEqual(['error', 'alert', 'kanban.db is unreadable.'])
    const stale = state({ data: inboxOf([LAND]), isLoading: false, isError: true } as QueryResult)
    expect([normText(get(stale, hasCls('fc2-note'))), picks(stale).length]).toEqual(['Live updates paused · retrying', 1])
    const old = get(state(ok(inboxOf([LAND])), ['v2_workstreams']), byAttr('data-state', 'unsupported'))
    expect([normText(old), old.props['data-missing']]).toEqual(['Needs you needs a newer Factonio backend. Update Factonio, then reload Hermes. Nothing is shown until then.', 'v2_inbox'])
    // The inbox query is never enabled without v2_inbox.
    expect(seen.filter(o => o.queryKey[2] === 'inbox').every(o => o.enabled === false)).toBe(true)
    // A routed gate keeps `Back to Work` (with the list filters) above its loading and error states.
    for (const r of [LOADING, err]) {
      v2Env(r)
      const d = detail(at(mountArea('page'), '#/factonio?tab=work&status=done&item=x'))
      expect(findAll(d, hasCls('fc2-state')).length).toBe(1)
      fire(find(d, byAttr('data-action', 'back-to-work')))
      expect(env.navigations.at(-1)).toBe('/factonio?tab=work&status=done')
    }
  })
})

// --- served lanes: Needs you, Being handled, Maintenance ---------------------------------------------------

const { laneOf, inLane } = await import('../api/lanes')
const lane = <T extends object>(o: T, served: string, reason: string | null = null) => ({ ...o, lane: served, lane_reason: reason })
const COUNTERSIGN = action({ kind: 'countersign', label: 'Countersign', endpoint: '/countersign' })
const MAINT = Array.from({ length: 4 }, (_, i) => lane(item({ id: `review_rejection-m${i}`, kind: 'review_rejection', needs_you: false, title: `Merged change ${i}`, actions: [COUNTERSIGN] }),
  'maintenance', `Change #${300 + i} was merged on the forge without a countersign.`))
const IDLE_HARNESS = lane({ ...HARNESS, id: 'approve_harness-m9', needs_you: false, actions: [action({ kind: 'approve_harness', label: 'Approve harness', confirmation: 'hold_or_sha', pins: { expected_digest: 'feedbeef00' } })] },
  'maintenance', 'No workstream is waiting on this harness.')
const CALM = [...MAINT, IDLE_HARNESS]
const calmInbox = (items: unknown[] = CALM) => ({ ...inboxOf(items, 0), summary: { ...inboxOf(items, 0).summary, maintenance_count: inLane(items as never[], 'maintenance').length } })

describe('Work tab: served lanes', () => {
  test('laneOf reads the served lane; an older gateway (no or unknown lane) splits by needs_you, never into maintenance', () => {
    expect([laneOf({ needs_you: true, lane: 'needs_you' }), laneOf({ needs_you: false, lane: 'handled' }), laneOf({ needs_you: false, lane: 'maintenance' })]).toEqual(['needs_you', 'handled', 'maintenance'])
    expect([laneOf({ needs_you: true }), laneOf({ needs_you: false }), laneOf({ needs_you: false, lane: 'later' }), laneOf({ needs_you: true, lane: null })]).toEqual(['needs_you', 'handled', 'handled', 'needs_you'])
    expect(inLane([LAND, HANDLED, ...CALM], 'maintenance').map(i => i.id)).toEqual(CALM.map(i => i.id))
  })

  test('calm (five maintenance items): Nothing needs you, a closed Maintenance · 5, no warn tone, no hold, no Work count', () => {
    v2Env(ok(calmInbox()))
    const tree = at(mountArea('page'), '#/factonio?tab=work')
    expect([normText(get(list(tree), hasCls('fc2-calm-title'))), gateSections(tree)]).toEqual(['Nothing needs you', [{ section: 'maintenance', head: 'Maintenance · 5 (nothing is waiting on these)', ids: [] }]])
    const maint = get(list(tree), byAttr('data-section', 'maintenance'))
    expect([get(maint, hasCls('fc2-disc-btn')).props['aria-expanded'], findAll(tree, byAttr('data-tone', 'warn')).length, findAll(tree, hasCls('fc2-hold')).length]).toEqual(['false', 0, 0])
    expect([find(tree, byAttr('data-badge', 'need-you')), normText(get(detail(tree), byAttr('data-empty', 'not-found')))]).toEqual([null, 'Nothing is selected Pick a gate or a workstream on the left.'])
    // An older gateway serving the same items without lanes: no Maintenance section, they read as being handled.
    v2Env(ok(inboxOf(CALM.map(({ lane: _l, lane_reason: _r, ...rest }) => rest), 0)))
    expect(gateSections(at(mountArea('page'), '#/factonio?tab=work')).map(s => s.section)).toEqual(['being-handled'])
  })

  test('Maintenance opens while its item is selected: dash glyph and lane_reason rows; the detail shows why and its served actions unfilled', () => {
    v2Env(ok(calmInbox([LAND, HANDLED, ...CALM])))
    const m = mountArea('page')
    let tree = at(m, `#/factonio?tab=work&item=${IDLE_HARNESS.id}`)
    expect(gateSections(tree).map(s => [s.head, s.ids.length])).toEqual([['Needs you · 1', 1], ['Being handled · 1 (nothing needed from you)', 1], ['Maintenance · 5 (nothing is waiting on these)', 5]])
    const row = pickById(tree, IDLE_HARNESS.id)
    expect([normText(get(row, hasCls('fc2-pick-sub'))), get(row, n => n.type === 'svg').props['aria-label'], get(row, n => n.type === 'svg').props['data-glyph']]).toEqual([IDLE_HARNESS.lane_reason, 'Maintenance', 'dash'])
    const g = gate(tree)
    const acts = get(g, hasCls('fc2-item-act'))
    expect([g.props['data-lane'], normText(get(g, hasCls('fc2-lane-reason'))), acts.props['data-emphasis'], findAll(acts, hasCls('fc2-hold')).length, findAll(g, hasCls('fc2-btn--pri')).length])
      .toEqual(['maintenance', 'No workstream is waiting on this harness.', undefined, 1, 0])
    // A blocker's first action is the page's one filled action; a being-handled gate has none.
    tree = at(m, `#/factonio?tab=work&item=${LAND.id}`)
    expect([gate(tree).props['data-lane'], get(gate(tree), hasCls('fc2-item-act')).props['data-emphasis'], get(list(tree), byAttr('data-section', 'maintenance')).props['data-section']]).toEqual(['needs_you', 'primary', 'maintenance'])
    expect(get(get(list(tree), byAttr('data-section', 'maintenance')), hasCls('fc2-disc-btn')).props['aria-expanded']).toBe('false')
    expect([gate(at(m, `#/factonio?tab=work&item=${HANDLED.id}`)).props['data-lane'], find(gate(at(m, `#/factonio?tab=work&item=${HANDLED.id}`)), hasCls('fc2-item-act'))]).toEqual(['handled', null])
  })
})

// --- the shared intervention card (served `intervention`, lazy `GET /v2/inbox/{item_id}`) -------------------------

const EFFECT = 'Puts this draft in the chat composer. Nothing is sent or changed until you send it.'
const LONG = 'Three contracts and about 70 seconds per run. Covers a loaded host and the first open after an update, '.repeat(4).trim()
const OPTIONS = [
  { id: 'one', label: 'Restart at 1x only', consequence: 'One contract and about 20 seconds of probe time per run.', recommended: false },
  { id: 'two', label: 'Restart at 1x and 2x, rebuild at 1x', consequence: LONG, recommended: true },
  { id: 'all', label: 'Restart and rebuild at 1x and 2x', consequence: 'Four contracts; the gate fails until rebuild at 2x is faster.', recommended: false },
]
const iv = (over: Rec = {}) => ({
  type: 'decision', provenance: 'structured', unavailable_reason: null, headline: null, why: null, who_can_act: 'The Repository owner.', options: [],
  recommendation: null, condition: null, parked: null, replies_since: 0, message_clipped: false, responses: [], ...over,
})
const draftOf = (o: { id: string; label: string }) => ({ id: o.id, label: `Draft answer: ${o.label}`, effect: EFFECT, draft: `Re: Factonio card t_dddd4444 (Define: cold-start budget)\nDecision: ${o.label}\n\nNotes: ` })
const DECISION = item({
  id: 'reply_blocked-00000000000000d1', kind: 'reply_blocked', title: 'Define: cold-start budget', sentence: 'A worker needs your decision to continue.', context: 'Which cold cases?',
  card_id: 't_dddd4444', actions: [],
  intervention: iv({ headline: 'Which cold cases must stay under 2 seconds?', why: 'The journey contract can only gate the cases it names.', options: OPTIONS,
    recommendation: { option_id: 'two', why: 'It covers the two cases people meet most and passes today.' }, replies_since: 1, responses: OPTIONS.map(draftOf) }),
})
const B_ID = 'reply_blocked-00000000000000b1'
const RECHECK = action({ kind: 'recheck_blocker', label: 'Check again', consequence_label: 'Reads git status in the reported checkout. Changes nothing.', endpoint: `/v2/inbox/${B_ID}/recheck`, pins: {} })
const RESUME = { id: 'resume', label: 'Draft resume request', effect: EFFECT, draft: 'Re: Factonio card t_bbbb1111 (Define: cold-start budget)\nPlease resume.' }
const blocker = (cond: Rec = {}, over: Rec = {}) => item({
  id: B_ID, kind: 'reply_blocked', title: 'Define: cold-start budget', sentence: 'A guard stopped this card. No one is waiting for an answer.', context: 'Refused: role drift.',
  card_id: 't_bbbb1111', actions: [RECHECK],
  intervention: iv({ type: 'blocker', headline: 'A guard stopped this card after it reported modified tracked files in its checkout', why: 'A Define card may not edit the Repository.',
    who_can_act: 'The Repository owner, or whoever changed files in that checkout.', parked: { code: 'block_loop', recurrences: 2, limit: null },
    condition: { code: 'role_drift', reported_ms: NOW - 42 * 60000, check: 'not_checked', checked_ms: null, repo: 'omnim-ai-factonio', facts: ['AGENTS.md', 'README.md'], facts_withheld: 0, ...cond },
    responses: cond['check'] === 'cleared' ? [RESUME] : [] }),
  ...over,
})
const legacy = (over: Rec = {}) => item({
  id: 'reply_blocked-00000000000000e1', kind: 'reply_blocked', title: 'Build: column order', sentence: 'A worker is blocked and left a message.', context: 'Should the export keep the old column order',
  card_id: 't_eeee5555', actions: [],
  intervention: iv({ type: 'message', provenance: 'legacy', message_clipped: true, responses: [{ id: 'reply', label: 'Draft a reply', effect: EFFECT, draft: 'Re: Factonio card t_eeee5555 (Build: column order)\n\nMy reply: ', generic: true }] }),
  ...over,
})
const detailOf = (it: Rec, over: Rec = {}) => ({
  item: it, message: { text: 'Should the export keep the old column order,\nor follow the new schema?', truncated: false, withheld_lines: 0, author: 'factonio', created_ms: Date.now() - 33 * 60000 },
  attempts: [{ what: 'Read the finance scripts', result: 'They read columns by position.' }], evidence: [], runs: [{ index: 1, outcome: 'blocked', started_ms: Date.now() - 40 * 60000, ended_ms: null, summary: 'asked' }],
  meta: { card_id: it['card_id'], run_id: 7, request_id: 'd_req1', workstream: WS, unit_key: 'pr:42', repo: 'acme-api' }, version: 'd1',
  comments: [{ author: 'tozes', created_ms: Date.now() - 60000, text: 'Restart at 1x and 2x.', truncated: false, by_worker: false }], comments_total: 1,
  prior: [], prior_total: 0, prior_next: null, ...over,
})
const IV_CAPS = [...CAPS, 'v2_interventions']

/** `/status` (with `v2_interventions`), taxonomy and inbox; `detail` answers every `inbox/item` query. */
function cardEnv(items: unknown[], detail: QueryResult | ((o: Opts) => QueryResult) = LOADING, caps: string[] = IV_CAPS, taxonomy: unknown = TAXONOMY): void {
  seen = []
  const answers: Record<string, QueryResult> = { status: ok(statusOf(caps)), taxonomy: ok(taxonomy), inbox: ok(inboxOf(items)) }
  env.queryData = { v2: (o: Opts) => {
    seen.push(o)
    if (o.queryKey[3] === 'item') return typeof detail === 'function' ? detail(o) : detail
    return answers[String(o.queryKey[2])] ?? LOADING
  } }
}
const card = (tree: unknown): HostNode => get(detail(tree), hasCls('fc2-iv'), 'intervention card')
const filled = (n: HostNode) => findAll(n, hasCls('fc2-btn--pri')).map(h => normText(h.node))
const primaryAction = (n: HostNode) => findAll(n, byAttr('data-emphasis', 'primary')).map(h => normText(get(h.node, n2 => n2.type === 'button')))
const order = (n: HostNode) => findAll(n, n2 => typeof n2.props['data-sec'] === 'string' || n2.props['data-part'] === 'responses' || n2.props['data-part'] === 'actions' || hasCls('fc2-iv-more')(n2))
  .map(h => String(h.node.props['data-sec'] ?? h.node.props['data-part'] ?? 'more'))
const itemQueries = () => seen.filter(o => o.queryKey[3] === 'item')
const discs = (n: HostNode) => findAll(n, n2 => typeof n2.props['data-disc'] === 'string').map(h => [h.node.props['data-disc'], h.node.props['data-open']])
const openDisc = (n: HostNode, name: string) => fire(find(n, n2 => hasCls('fc2-disc-btn')(n2) && normText(n2) === name))

describe('Work tab: the intervention card', () => {
  test('a decision: headline, why, who can act, recommendation, options with consequences, drafts; served text in full, one filled button', async () => {
    cardEnv([DECISION, LAND])
    const m = mountArea('page')
    const c = card(at(m, `#/factonio?tab=work&item=${DECISION.id}`))
    expect([normText(get(c, hasCls('fc2-iv-headline'))), normText(get(c, hasCls('fc2-iv-meta'))), normText(get(c, hasCls('fc2-iv-lead')))])
      .toEqual(['Which cold cases must stay under 2 seconds?', 'Decision · Define: cold-start budget · acme-api · 5m ago', '1 comment since this was raised'])
    expect(order(c)).toEqual(['Why it matters', 'Who can act', 'Worker\u2019s recommendation', 'Options', 'responses', 'more'])
    expect(findAll(c, byAttr('data-part', 'option-label')).map(h => normText(h.node))).toEqual(OPTIONS.map(o => o.label))
    expect(normText(c)).toContain(LONG)
    expect(normText(get(c, byAttr('data-sec', 'Worker\u2019s recommendation')))).toBe('Worker\u2019s recommendation Restart at 1x and 2x, rebuild at 1x. It covers the two cases people meet most and passes today.')
    expect(normText(get(c, byAttr('data-option', 'two')))).toBe(`Restart at 1x and 2x, rebuild at 1x Recommended ${LONG}`)
    // Each served label on its button, the served effect visible before any press; the recommended draft is the one filled button.
    expect(findAll(c, byAttr('data-action', 'draft-response')).map(h => normText(h.node))).toEqual(OPTIONS.map(o => `Draft answer: ${o.label}`))
    expect([findAll(c, byAttr('data-part', 'effect')).map(h => normText(h.node)), filled(c), primaryAction(c)]).toEqual([[EFFECT], ['Draft answer: Restart at 1x and 2x, rebuild at 1x'], []])
    expect([normText(c).includes('Reply in chat'), findAll(c, n => typeof n.props['data-sec'] === 'string').some(h => normText(h.node).includes('\u2026'))]).toEqual([false, false])
    const drafts: string[] = []
    const restore = patchHost({ composer: { insertText: async (_s: unknown, t: string) => { drafts.push(t); return true }, focus: () => undefined } })
    try {
      fire(find(c, n => n.props['data-response'] === 'all'))
      await tick()
    } finally { restore() }
    expect([drafts, m.posts(), normText(get(card(again(m)), n => n.props['data-placed'] !== undefined))]).toEqual([[draftOf(OPTIONS[2] as never).draft], [], 'In the chat composer. Not sent.'])
  })

  test('lazy detail: only the selected item is read; its message, comments, attempts and ids open in place; the lead opens Comments', async () => {
    cardEnv([LAND, DECISION], ok(detailOf(DECISION)))
    const m = mountArea('page')
    let c = card(at(m, `#/factonio?tab=work&item=${DECISION.id}`))
    expect(new Set(itemQueries().map(o => JSON.stringify([o.queryKey.slice(0, 5), o.enabled])))).toEqual(new Set([JSON.stringify([['factonio', 'v2', 'inbox', 'item', DECISION.id], true])]))
    m.rests.length = 0
    await itemQueries()[0]?.queryFn({} as never)
    expect(m.rests.map(r => r.path)).toEqual([`/v2/inbox/${DECISION.id}`])
    expect(discs(c)).toEqual([['Worker message', 'false'], ['Comments', 'false'], ['What the worker tried', 'false'], ['Technical details', 'false']])
    fire(find(c, byAttr('data-action', 'show-comments')))
    c = card(again(m))
    expect(normText(get(c, byAttr('data-disc', 'Comments')))).toMatch(/^Comments tozes · (1m ago|just now) Restart at 1x and 2x\.$/)
    openDisc(c, 'Worker message')
    openDisc(card(again(m)), 'Technical details')
    c = card(again(m))
    expect(get(get(c, byAttr('data-disc', 'Worker message')), n => n.type === 'pre').props['children']).toBe('Should the export keep the old column order,\nor follow the new schema?')
    expect(normText(get(c, byAttr('data-disc', 'Technical details')))).toMatch(/^Technical details Card t_dddd4444 Run 7 Request d_req1 Workstream acme-api-i42 Unit pr:42 Repository acme-api Since .+ Item reply_blocked-00000000000000d1 Run · 1 · blocked · 40m ago · asked$/)
    // The Work tab with nothing selected reads no detail.
    cardEnv([DECISION], ok(detailOf(DECISION)))
    at(mountArea('page'), `#/factonio?tab=work&item=${LAND.id}`)
    expect(itemQueries().every(o => o.queryKey[4] !== DECISION.id)).toBe(true)
  })

  test('detail states in place: loading, error with Try again, cached content kept on a failed refresh, closed (404), capability missing', () => {
    const hash = `#/factonio?tab=work&item=${DECISION.id}`
    cardEnv([DECISION])
    expect(normText(get(card(at(mountArea('page'), hash)), byAttr('data-state', 'loading')))).toBe('Loading the rest\u2026')
    let refetched = 0
    const err = (status: number, data?: unknown): QueryResult => ({ data, isLoading: false, isError: true, refetch: () => { refetched++; return Promise.resolve() },
      error: { status, body: { detail: { code: 'x', message: status === 404 ? 'No open inbox item has that id.' : 'kanban.db is unreadable.' } } } })
    cardEnv([DECISION], err(503))
    const m = mountArea('page')
    const failed = get(card(at(m, hash)), byAttr('data-state', 'error'))
    expect([failed.props['role'], normText(failed)]).toEqual(['alert', 'The rest could not be loaded: kanban.db is unreadable. Try again'])
    fire(find(failed, byAttr('data-action', 'retry-detail')))
    cardEnv([DECISION], err(503, detailOf(DECISION)))
    const stale = card(at(mountArea('page'), hash))
    expect(normText(get(stale, hasCls('fc2-iv-more'))).startsWith('Could not refresh the rest: kanban.db is unreadable. Try again Worker message')).toBe(true)
    cardEnv([DECISION], err(404))
    const closed = card(at(mountArea('page'), hash))
    expect([normText(get(closed, byAttr('data-state', 'closed'))), findAll(closed, byAttr('data-action', 'draft-response')).length, find(closed, hasCls('fc2-iv-lead'))])
      .toEqual(['Closed. This was handled since the list was read.', 0, null])
    cardEnv([DECISION], ok(detailOf(DECISION)), CAPS)
    const old = card(at(mountArea('page'), hash))
    expect([normText(get(old, byAttr('data-state', 'unsupported'))).startsWith('This Factonio backend does not serve the worker message'), itemQueries().every(o => o.enabled === false), discs(old)])
      .toEqual([true, true, [['Technical details', 'false']]])
    return Promise.resolve().then(() => tick()).then(() => { expect(refetched).toBe(1) })
  })

  test('paging restarts on 422: earlier blocks page newest first through prior_next / decisions_next; a 422 on a later page restarts from the first', async () => {
    const decision = (i: number) => ({ id: `d_${i}`, label: 'Note', why: `Decision ${i}`, result: 'Recorded', ts_ms: Date.now() - i * 60000 })
    const prior = { asked_ms: Date.now() - 190 * 60000, type: 'decision', headline: 'Which cold cases must stay under 2 seconds?', message: null, closed: { at_ms: Date.now() - 71 * 60000, how: 'Answered, then unblocked by the orchestrator' },
      replies: [{ author: 'tozes', created_ms: Date.now() - 74 * 60000, text: 'Restart at 1x and 2x.', truncated: false, by_worker: false }], replies_total: 1, decisions: [decision(1)], decisions_total: 21, decisions_next: 'dc:1' }
    let answer: (o: Opts) => QueryResult = () => ok(detailOf(blocker(), { prior: [prior], prior_total: 21, prior_next: 'pc:20' }))
    cardEnv([blocker()], o => answer(o))
    const m = mountArea('page')
    const hash = `#/factonio?tab=work&item=${B_ID}`
    let c = card(at(m, hash))
    // A blocker opens `Earlier on this card`: how the answered question closed, its reply and the decision recorded after it.
    expect(discs(c).find(d => d[0] === 'Earlier on this card')).toEqual(['Earlier on this card', 'true'])
    expect(normText(get(c, hasCls('fc2-iv-prior')))).toBe('Answered, then unblocked by the orchestrator 1h 11m ago Which cold cases must stay under 2 seconds? Decision · raised 3h 10m ago tozes · 1h 14m ago Restart at 1x and 2x. Ledger · Recorded · 1m ago Decision 1 Older decisions (21 in all)')
    expect(normText(get(c, byAttr('data-disc', 'Earlier on this card')))).toContain('Showing 1 of 21. Older blocks')
    fire(find(c, byAttr('data-action', 'older-decisions')))
    again(m)
    const last = () => itemQueries().at(-1)
    expect(last()?.queryKey.slice(3)).toEqual(['item', B_ID, '', 'dc:1'])
    m.rests.length = 0
    await last()?.queryFn({} as never)
    fire(find(card(again(m)), byAttr('data-action', 'older-prior')))
    again(m)
    expect(last()?.queryKey.slice(3)).toEqual(['item', B_ID, 'pc:20', ''])
    await last()?.queryFn({} as never)
    expect(m.rests.map(r => r.path)).toEqual([`/v2/inbox/${B_ID}?decisions_before=dc%3A1`, `/v2/inbox/${B_ID}?prior_before=pc%3A20`])
    // The history moved: the server refuses the cursor and the card reads the first page again.
    answer = o => (o.queryKey[5] === 'pc:20' ? { data: undefined, isLoading: false, isError: true, error: { status: 422, body: { detail: { code: 'invalid_request', message: 'stale' } } } } : ok(detailOf(blocker())))
    again(m)
    c = card(again(m))
    expect([last()?.queryKey.slice(5), find(c, byAttr('data-state', 'error'))]).toEqual([['', ''], null])
    // A later refresh of that page fails: the page read before stays, with the error in place above it.
    answer = () => ({ data: detailOf(blocker(), { prior: [prior], prior_total: 21, prior_next: 'pc:20' }), isLoading: false, isError: true, error: { status: 503, body: { detail: { code: 'x', message: 'down' } } } })
    c = card(again(m))
    expect([normText(get(c, byAttr('data-state', 'error'))), findAll(c, hasCls('fc2-iv-prior')).length, m.posts()])
      .toEqual(['Could not refresh the rest: down Try again', 1, []])
  })

  test('a blocker: reported with its age and files, Check again filled (its consequence shown), no reply wording; parked; shows throttled re-check as its checked age', async () => {
    cardEnv([blocker()])
    const m = mountArea('page', { rest: () => Promise.resolve({ ok: true, check: 'present', checked_ms: Date.now(), throttled: true }) })
    const hash = `#/factonio?tab=work&item=${B_ID}`
    let c = card(at(m, hash))
    const cond = get(c, n => n.props['data-check'] !== undefined)
    expect([cond.props['data-check'], normText(cond), normText(get(c, hasCls('fc2-iv-lead')))])
      .toEqual(['not_checked', 'Reported 42m ago. Not checked since. Reported as modified in omnim-ai-factonio: AGENTS.md README.md', 'Parked after 2 blocks'])
    expect([order(c), primaryAction(c), filled(c), findAll(c, byAttr('data-action', 'draft-response')).length]).toEqual([['Why it matters', 'Who can act', 'actions', 'more'], ['Check again'], [], 0])
    expect(normText(get(c, byAttr('data-part', 'consequence')))).toBe('Reads git status in the reported checkout. Changes nothing.')
    expect(normText(c)).not.toMatch(/repl(y|ies)/i)
    fire(find(c, byAttr('data-action', 'run')))
    await tick()
    c = card(again(m))
    // A result with another check than the shown one waits for the refreshed item (it serves no file names).
    expect([m.posts(), normText(get(c, byAttr('data-check', 'not_checked'))).startsWith('Reported 42m ago.'), m.client.invalidated]).toEqual([[{ path: `/v2/inbox/${B_ID}/recheck`, opts: { method: 'POST', body: { confirmed: true } } }], true, ['factonio/v2']])
  })

  test('shows throttled re-check: the stored check is its own feedback (its checked age), no separate throttle message', async () => {
    const checked = NOW - 60000
    cardEnv([blocker({ check: 'present', checked_ms: checked })])
    const m = mountArea('page', { rest: () => Promise.resolve({ ok: true, check: 'present', checked_ms: checked, throttled: true }) })
    const hash = `#/factonio?tab=work&item=${B_ID}`
    fire(find(card(at(m, hash)), byAttr('data-action', 'run')))
    await tick()
    const c = card(again(m))
    expect([m.posts().length, normText(get(c, byAttr('data-check', 'present'))), find(c, byAttr('data-part', 'throttled')), normText(c).includes('10 seconds')])
      .toEqual([1, 'Still present. Checked 1m ago. Modified now in omnim-ai-factonio: AGENTS.md README.md', null, false])
  })

  test('re-check results: still present (files now, withheld count), cleared (out of date, resume draft filled first), unreadable, no registered repository', () => {
    const shown = (cond: Rec) => {
      cardEnv([blocker(cond)])
      return card(at(mountArea('page'), `#/factonio?tab=work&item=${B_ID}`))
    }
    const checked = Date.now() - 60000
    const present = shown({ check: 'present', checked_ms: checked, facts: ['AGENTS.md'], facts_withheld: 2 })
    expect(normText(get(present, byAttr('data-check', 'present')))).toBe('Still present. Checked 1m ago. Modified now in omnim-ai-factonio: AGENTS.md 2 more file names are withheld by the information barrier.')
    const cleared = shown({ check: 'cleared', checked_ms: checked, facts_withheld: 3 })
    expect([normText(get(cleared, byAttr('data-check', 'cleared'))), order(cleared), filled(cleared), primaryAction(cleared)])
      .toEqual(['Cleared. Checked 1m ago. This report is out of date. No tracked file is modified in omnim-ai-factonio now.', ['Why it matters', 'Who can act', 'responses', 'actions', 'more'], ['Draft resume request'], []])
    expect(normText(get(shown({ check: 'present', checked_ms: checked, facts: [], facts_withheld: 1 }), byAttr('data-check', 'present')))).toBe('Still present. Checked 1m ago. 1 file name is withheld by the information barrier.')
    expect(normText(get(shown({ check: 'unavailable', checked_ms: checked }), byAttr('data-check', 'unavailable')))).toBe('The checkout could not be read. Checked 1m ago. Last reported as modified in omnim-ai-factonio: AGENTS.md README.md')
    // A report naming no registered Repository reads as reported.
    const none = get(shown({ check: 'present', repo: null }), n => n.props['data-check'] !== undefined)
    expect([none.props['data-repo'], normText(none)]).toEqual(['none', 'Reported 42m ago. Not checked since. Reported as modified: AGENTS.md README.md'])
  })

  test('file names render verbatim as text: spaces kept, every bidi or invisible format character a visible marker', () => {
    const names = ['  two  spaces.md', 'evil\u202Egnp.js', 'a\u2066b\u2069\u200e\u200f.md', 'x\\x0ay.md', '<b>tag</b>.md']
    cardEnv([blocker({ facts: names })])
    const files = findAll(card(at(mountArea('page'), `#/factonio?tab=work&item=${B_ID}`)), byAttr('data-part', 'file')).map(h => h.node)
    expect(files.map(f => [f.type, f.props['className']])).toEqual(names.map(() => ['code', 'fc2-mono fc2-iv-file']))
    const runs = (f: HostNode) => [f.props['children']].flat().filter(p => p !== '').map(p => (typeof p === 'string' ? p : `[${String((p as HostNode).props['data-mark'])}]`))
    expect(files.map(runs)).toEqual([['  two  spaces.md'], ['evil', '[U+202E]', 'gnp.js'], ['a', '[U+2066]', 'b', '[U+2069]', '[U+200E]', '[U+200F]', '.md'], ['x\\x0ay.md'], ['<b>tag</b>.md']])
    expect(files.some(f => /[\u200e\u200f\u202a-\u202e\u2066-\u2069]/.test(text(f).replace(/U\+[0-9A-F]{4}/g, '')))).toBe(false)
  })

  test('file names: every format (Cf), line / paragraph separator, control and default-ignorable code point is a visible marker', () => {
    const hidden: string[] = []
    for (let cp = 0; cp <= 0x10ffff; cp++) {
      if (cp >= 0xd800 && cp <= 0xdfff) continue
      const ch = String.fromCodePoint(cp)
      if (/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}]/u.test(ch) && !/\p{Cn}/u.test(ch)) hidden.push(ch)
    }
    const hex = (ch: string) => `U+${(ch.codePointAt(0) ?? 0).toString(16).toUpperCase().padStart(4, '0')}`
    // The ones a verifier found shown as nothing, among every Cf code point.
    expect(['\u061C', '\u00AD', '\u206A', '\u2028', '\u2029', '\u3164', '\uFE0F', '\u{E0041}'].every(ch => hidden.includes(ch))).toBe(true)
    expect(hidden.length).toBeGreaterThan(400)
    cardEnv([blocker({ facts: hidden.map(ch => `a${ch}b`) })])
    const files = findAll(card(at(mountArea('page'), `#/factonio?tab=work&item=${B_ID}`)), byAttr('data-part', 'file')).map(h => h.node)
    const runs = (f: HostNode) => (f.props['children'] as unknown[]).filter(p => p !== '').map(p => (typeof p === 'string' ? p : `[${String((p as HostNode).props['data-mark'])}]`))
    expect(files.map(runs)).toEqual(hidden.map(ch => ['a', `[${hex(ch)}]`, 'b']))
  })

  test('served prose: every invisible format character in each surface of the card is a visible marker; line breaks stay', () => {
    const odd = (t: string) => `${t} \u202Eab\u2066c\u200Bd\uFEFF`
    const MARKS = ['U+202E', 'U+2066', 'U+200B', 'U+FEFF']
    const opts = OPTIONS.map(o => ({ ...o, label: odd(o.label), consequence: odd(o.consequence) }))
    const it = { ...DECISION, intervention: { ...(DECISION as Rec)['intervention'] as Rec, headline: odd('Which?'), why: odd('Why'), who_can_act: odd('Who'),
      options: opts, recommendation: { option_id: 'two', why: odd('Because') }, responses: opts.map(draftOf) } }
    const reply = { author: 'tozes', created_ms: NOW, text: odd('Reply\nline 2'), truncated: false, by_worker: false }
    const prior = { asked_ms: NOW, type: 'decision', headline: null, message: odd('Asked\nbefore'), closed: null, replies: [reply], replies_total: 1,
      decisions: [{ id: 'd_1', label: 'Note', why: odd('Decided'), result: null, ts_ms: NOW }], decisions_total: 1, decisions_next: null }
    cardEnv([it], ok(detailOf(it, { message: { text: odd('Message\nline 2'), truncated: false, withheld_lines: 0, author: 'w', created_ms: NOW },
      attempts: [{ what: odd('Tried'), result: odd('Result') }], comments: [reply], prior: [prior], prior_total: 1 })))
    const m = mountArea('page')
    for (const name of ['Worker message', 'Comments', 'What the worker tried', 'Earlier on this card']) openDisc(card(at(m, `#/factonio?tab=work&item=${DECISION.id}`)), name)
    const c = card(again(m))
    const surfaces: [string, HostNode][] = [['headline', get(c, hasCls('fc2-iv-headline'))], ...['Why it matters', 'Who can act', 'Worker\u2019s recommendation'].map(k => [k, get(c, byAttr('data-sec', k))] as [string, HostNode]),
      ...findAll(c, n => n.props['data-option'] !== undefined).map(h => [String(h.node.props['data-option']), h.node] as [string, HostNode]),
      ...findAll(c, byAttr('data-action', 'draft-response')).map(h => [`draft ${String(h.node.props['data-response'])}`, h.node] as [string, HostNode]),
      ...['Worker message', 'Comments', 'What the worker tried', 'Earlier on this card'].map(k => [k, get(c, byAttr('data-disc', k))] as [string, HostNode])]
    const marks = (n: HostNode) => findAll(n, hasCls('fc2-iv-mark')).map(h => String(h.node.props['data-mark']))
    // Each served string carries the four markers (an option: its label and consequence; a recommendation: label and why).
    const per: Record<string, number> = { 'Worker\u2019s recommendation': 2, one: 2, two: 2, all: 2, 'What the worker tried': 2, 'Earlier on this card': 3 }
    expect(surfaces.map(([k, n]) => [k, marks(n).join(' ')])).toEqual(surfaces.map(([k]) => [k, Array(per[k] ?? 1).fill(MARKS.join(' ')).join(' ')]))
    expect(/[\u202E\u2066\u200B\uFEFF]/.test(text(c))).toBe(false)
    // A multi-line string keeps its line break as a line break, never a marker.
    expect(text(get(get(c, byAttr('data-disc', 'Worker message')), n => n.type === 'pre')).split('\n').length).toBe(2)
  })

  test('served text sweep: every served string of every card surface, in every state, renders through the marker renderer', async () => {
    // Every served string of the list, the detail and the taxonomy carries U+202E, except the codes and ids the card
    // reads as values (`KEEP`): any served string the card renders raw leaves the character itself in the page.
    const KEEP = new Set(['id', 'option_id', 'type', 'provenance', 'unavailable_reason', 'code', 'check', 'kind', 'lane', 'confirmation', 'method', 'endpoint', 'pins', 'deep_link', 'draft', 'version'])
    const poison = (v: unknown, k = ''): unknown => (KEEP.has(k) ? v : typeof v === 'string' ? `${v}\u202E` : Array.isArray(v) ? v.map(x => poison(x))
      : v !== null && typeof v === 'object' ? Object.fromEntries(Object.entries(v).map(([k2, x]) => [k2, poison(x, k2)])) : v)
    const reply = { author: 'tozes', created_ms: NOW, text: 'Reply', truncated: false, by_worker: false }
    const prior = { asked_ms: NOW, type: 'decision', headline: 'Asked', message: null, closed: { how: 'unblocked', at_ms: NOW }, replies: [reply], replies_total: 1,
      decisions: [{ id: 'd_1', label: 'Note', why: null, result: 'approved', ts_ms: NOW }, { id: 'd_2', label: 'Resumed', why: 'Go', result: null, ts_ms: NOW }], decisions_total: 2, decisions_next: null }
    const full = (it: Rec) => detailOf(it, { evidence: [{ label: 'Log', detail: 'line 3' }], comments: [reply, { ...reply, author: null, by_worker: true }], prior: [prior], prior_total: 1 })
    const ACTS = [action(), action({ kind: 'countersign', label: 'Countersign', enabled: false, disabled_reason: 'A Build retry is running.' }),
      action({ kind: 'archive', label: 'Archive', confirmation: 'confirm', inputs: [{ name: 'why', label: 'Why', type: 'text', required: true, max_length: 200 }] }),
      action({ kind: 'approve_harness', label: 'Approve harness', confirmation: 'hold_or_sha', pins: { expected_head_sha: 'abcdef0123' } })]
    const ERROR: QueryResult = { data: undefined, isLoading: false, isError: true, refetch: () => Promise.resolve(), error: { status: 500, body: { detail: { code: 'x', message: 'trail.db is unreadable.\u202E' } } } }
    const variants: [string, Rec, QueryResult][] = [
      ['decision', DECISION, ok(full(DECISION))],
      ['decision, detail failed', DECISION, ERROR],
      ['blocker present', blocker({ check: 'present', checked_ms: NOW }), ok(full(blocker()))],
      ['blocker cleared', blocker({ check: 'cleared', checked_ms: NOW, facts: [] }), LOADING],
      ['gate, older backend', item({ actions: ACTS }), LOADING],
      ['gate', item({ actions: ACTS, intervention: iv({ type: 'gate', provenance: 'projected', who_can_act: null }) }), LOADING],
      ['blocked card, older backend', { ...legacy(), intervention: null }, LOADING],
      ['maintenance', { ...DECISION, needs_you: false, lane: 'maintenance', lane_reason: 'No workstream is waiting on this.' }, ok(full(DECISION))],
      ['being handled', { ...HANDLED, lane: 'handled' }, LOADING],
    ]
    const seenParts = new Set<string>()
    const PARTS: [string, (n: HostNode) => boolean][] = [
      ['meta', hasCls('fc2-iv-meta')], ['effect', byAttr('data-part', 'effect')], ['condition repo', hasCls('fc2-iv-files')], ['quiet reason', hasCls('fc2-lane-reason')],
      ['sentence', byAttr('data-part', 'sentence')], ['gate context', hasCls('fc2-item-context')], ['action label', n => n.type === 'button' && hasCls('fc2-btn')(n)],
      ['action consequence', n => hasCls('fc2-act-consequence')(n) || byAttr('data-part', 'consequence')(n)], ['disabled reason', hasCls('fc2-act-reason')],
      ['input label', hasCls('fc2-label')], ['authors', n => hasCls('fc2-help')(n) && /tozes|factonio/.test(text(n))], ['closed state', n => hasCls('fc2-iv-state')(n) && text(n).includes('unblocked')],
      ['decision label', n => hasCls('fc2-help')(n) && text(n).startsWith('Ledger')], ['technical value', hasCls('fc2-mono')], ['run', n => n.type === 'span' && text(n).startsWith('Run ')],
      ['detail error', byAttr('data-state', 'error')], ['message', n => n.type === 'pre'],
    ]
    for (const [name, it, d] of variants) {
      cardEnv([poison(it)], d.data === undefined ? d : ok(poison(d.data)), IV_CAPS, poison(TAXONOMY))
      const m = mountArea('page')
      let c = card(at(m, `#/factonio?tab=work&item=${String(it['id'])}`))
      for (const opener of [(n: HostNode) => hasCls('fc2-disc-btn')(n) && n.props['aria-expanded'] === 'false', byAttr('data-action', 'open-confirm')]) {
        for (let hit = find(c, opener); hit !== null; hit = find(c, opener)) { fire(hit); c = card(again(m)) }
      }
      expect([name, text(c).includes('\u202E')]).toEqual([name, false])
      for (const [part, pred] of PARTS) if (findAll(c, pred).some(h => find(h.node, hasCls('fc2-iv-mark')) !== null)) seenParts.add(part)
    }
    // The fixtures reach every surface: each one rendered with its marker.
    expect(PARTS.map(([p]) => p).filter(p => !seenParts.has(p))).toEqual([])
  })

  test('overlapping draft presses: the status shows the latest press\u2019s placement, never an earlier press settling after it', async () => {
    cardEnv([DECISION])
    const m = mountArea('page')
    const c = card(at(m, `#/factonio?tab=work&item=${DECISION.id}`))
    // Press A finds no composer yet (it answers late, then falls back to the clipboard); press B places the draft.
    let late: (v: boolean) => void = () => undefined
    const answers = [new Promise<boolean>(r => { late = r }), Promise.resolve(true)]
    const restore = patchHost({ composer: { insertText: () => answers.shift(), focus: () => undefined } })
    try {
      fire(find(c, byAttr('data-response', 'one')))
      fire(find(c, byAttr('data-response', 'two')))
      await tick()
      late(false)
      await tick()
      await tick()
    } finally { restore() }
    expect(get(card(again(m)), n => n.props['role'] === 'status' && hasCls('fc2-iv-status')(n)).props['data-placed']).toBe('composer')
  })

  test('missing context: legacy and each unavailable reason say what is missing, show the served message and only the generic draft', () => {
    const notice = (it: Rec, d: QueryResult = LOADING) => {
      cardEnv([it], d)
      return card(at(mountArea('page'), `#/factonio?tab=work&item=${String(it['id'])}`))
    }
    const leg = notice(legacy())
    expect([normText(get(leg, byAttr('data-part', 'notice'))), normText(get(leg, byAttr('data-sec', 'Worker message'))), filled(leg), normText(get(leg, hasCls('fc2-iv-meta')))])
      .toEqual(['The worker left a message, not a structured request. No options or recommendation were recorded.', 'Worker message Should the export keep the old column order This is the start of the message.', ['Draft a reply'], 'Message · acme-api · 5m ago'])
    // With the detail, the full multi-line message replaces the served start and is open.
    const full = notice(legacy(), ok(detailOf(legacy())))
    expect([find(full, byAttr('data-sec', 'Worker message')), discs(full)[0], get(full, n => n.type === 'pre').props['children']]).toEqual([null, ['Worker message', 'true'], 'Should the export keep the old column order,\nor follow the new schema?'])
    const reasons: [string | null, string][] = [
      ['invalid_request', 'The worker\u2019s request could not be read, so its options are not shown. Its message is below.'],
      ['unsupported_schema', 'The worker\u2019s request uses a newer format than this Factonio reads. Update Factonio to see its options. Its message is below.'],
      ['withheld', 'Part of the worker\u2019s request is withheld by the information barrier, so the request is not shown. What can be shown of its message is below.'],
      ['something_new', 'The worker\u2019s request could not be read, so its options are not shown. Its message is below.'],
    ]
    for (const [reason, words] of reasons) {
      const c = notice(legacy({ intervention: { ...(legacy() as Rec)['intervention'] as Rec, provenance: 'unavailable', unavailable_reason: reason } }))
      expect([normText(get(c, byAttr('data-part', 'notice'))), findAll(c, byAttr('data-action', 'draft-response')).map(h => normText(h.node))]).toEqual([words, ['Draft a reply']])
    }
    // An unknown type or provenance reads as a message without structured context.
    const odd = notice(legacy({ intervention: { ...(legacy() as Rec)['intervention'] as Rec, type: 'poll', provenance: 'future' } }))
    expect([normText(get(odd, byAttr('data-part', 'notice'))).startsWith('The worker left a message'), normText(get(odd, hasCls('fc2-iv-meta'))).split(' · ')[0]]).toEqual([true, 'Message'])
  })

  // Every open enum filled in: a decision with a recommendation, options and their drafts, a condition, parked, a message.
  const REPLY_DRAFT = { id: 'reply', label: 'Draft a reply', effect: EFFECT, draft: 'Re: Factonio card t_dddd4444 (Define: cold-start budget)\n\nMy reply: ', generic: true }
  const COND: Rec = { code: 'role_drift', reported_ms: Date.now() - 60000, check: 'present', checked_ms: Date.now(), repo: 'omnim-ai-factonio', facts: ['AGENTS.md'], facts_withheld: 0 }
  const FULL: Rec = { ...(DECISION as Rec)['intervention'] as Rec, parked: { code: 'block_loop', recurrences: 2, limit: null }, condition: COND,
    responses: [...OPTIONS.map(draftOf), REPLY_DRAFT] }
  const shownWith = (over: Rec, d: (it: Rec) => QueryResult = () => LOADING) => {
    const it = { ...DECISION, intervention: { ...FULL, ...over } }
    cardEnv([it], d(it))
    const m = mountArea('page')
    return { m, c: card(at(m, `#/factonio?tab=work&item=${DECISION.id}`)) }
  }
  const structure = (c: HostNode) => ({
    options: findAll(c, n => n.props['data-option'] !== undefined).length,
    drafts: findAll(c, byAttr('data-action', 'draft-response')).map(h => String(h.node.props['data-response'])),
    secs: findAll(c, n => typeof n.props['data-sec'] === 'string').map(h => String(h.node.props['data-sec'])),
    condition: find(c, n => n.props['data-check'] !== undefined) !== null,
    parked: find(c, byAttr('data-part', 'parked')) !== null,
  })

  test('an unknown type, provenance, condition code or check, or parked code: the whole card is a message, its notice, the full message, one generic draft', () => {
    const unknowns: Rec[] = [{ type: 'future_choice' }, { provenance: 'future_source' }, { condition: { ...COND, check: 'later' } }, { condition: { ...COND, code: 'new_guard' } },
      { parked: { code: 'new_park', recurrences: 1, limit: null } }]
    for (const over of unknowns) {
      const { m, c } = shownWith(over, it => ok(detailOf(it)))
      expect([structure(c), normText(get(c, hasCls('fc2-iv-headline'))), normText(get(c, hasCls('fc2-iv-meta'))).split(' · ')[0], normText(get(c, byAttr('data-part', 'notice')))]).toEqual([
        { options: 0, drafts: ['reply'], secs: ['Who can act'], condition: false, parked: false }, DECISION.title, 'Message',
        'The worker left a message, not a structured request. No options or recommendation were recorded.'])
      expect([c.props['data-type'], discs(c)[0], get(c, n => n.type === 'pre').props['children'], filled(c), normText(c).includes('Restart at 1x'), m.posts()])
        .toEqual(['message', ['Worker message', 'true'], 'Should the export keep the old column order,\nor follow the new schema?', ['Draft a reply'], false, []])
    }
    // An unknown type on an unavailable request keeps its reason; the served start of the message shows before the detail.
    const { c } = shownWith({ type: 'future_choice', provenance: 'unavailable', unavailable_reason: 'withheld' })
    expect([structure(c).options, normText(get(c, byAttr('data-part', 'notice'))).startsWith('Part of the worker\u2019s request is withheld'), normText(get(c, byAttr('data-sec', 'Worker message')))])
      .toEqual([0, true, 'Worker message Which cold cases?'])
  })

  test('a fallback card offers exactly the draft the server marks generic, never one picked by id; none when none is served', async () => {
    // `reply` is a legal option id: the option's draft keeps that id, the generic draft another one.
    const [first, ...rest] = OPTIONS
    const opts = [{ ...must(first, 'option'), id: 'reply' }, ...rest]
    const collide: Rec = { options: opts, recommendation: { option_id: 'reply', why: 'x' }, responses: [...opts.map(draftOf), { ...REPLY_DRAFT, id: '_reply' }], condition: null, parked: null }
    const shown = (c: HostNode) => [structure(c).options, findAll(c, byAttr('data-action', 'draft-response')).map(h => [h.node.props['data-response'], normText(h.node)]), filled(c), normText(c).includes('Restart at 1x only')]
    for (const over of [{ type: 'future_choice' }, { provenance: 'future_source' }, { parked: { code: 'new_park', recurrences: 1, limit: null } }]) {
      for (const base of [{}, collide]) {
        const { m, c } = shownWith({ ...base, ...over }, it => ok(detailOf(it)))
        const id = base === collide ? '_reply' : 'reply'
        expect(shown(c)).toEqual([0, [[id, 'Draft a reply']], ['Draft a reply'], false])
        const drafts: string[] = []
        const restore = patchHost({ composer: { insertText: async (_s: unknown, t: string) => { drafts.push(t); return true }, focus: () => undefined } })
        try { fire(find(c, byAttr('data-response', id))); await tick() } finally { restore() }
        expect([drafts, m.posts()]).toEqual([[REPLY_DRAFT.draft], []])
      }
    }
    // An older backend marks no draft generic, or a malformed one marks two: the fallback offers none.
    for (const responses of [opts.map(draftOf), [{ ...REPLY_DRAFT, generic: undefined }], [REPLY_DRAFT, { ...REPLY_DRAFT, id: '_reply' }]]) {
      expect(shown(shownWith({ ...collide, type: 'future_choice', responses }).c)).toEqual([0, [], [], false])
    }
  })

  test('property: every known type, provenance and check keeps the served structure (options, drafts, condition, parked)', () => {
    for (const type of ['decision', 'blocker', 'message', 'gate']) {
      for (const provenance of ['structured', 'projected']) {
        for (const check of ['not_checked', 'present', 'cleared', 'unavailable']) {
          const { c } = shownWith({ type, provenance, condition: { ...COND, check } })
          const got = structure(c)
          expect([c.props['data-type'], c.props['data-provenance'], find(c, byAttr('data-part', 'notice')), got.options, got.drafts, got.condition, got.parked, get(c, n => n.props['data-check'] !== undefined).props['data-check']])
            .toEqual([type, provenance, null, OPTIONS.length, [...OPTIONS.map(o => o.id), 'reply'], true, true, check])
          // The generic draft is secondary, after the option drafts: the recommended one stays the one filled button.
          expect(filled(c)).toEqual(['Draft answer: Restart at 1x and 2x, rebuild at 1x'])
        }
      }
    }
  })
})

describe('Work tab: one coherent snapshot per opened card', () => {
  const hash = `#/factonio?tab=work&item=${DECISION.id}`
  const keyed = (it: Rec, request_key: string | null): Rec => ({ ...it, intervention: { ...(it['intervention'] as Rec), request_key } })
  // The next run of the same card: a guard stopped it, and the item id is stable across runs.
  const NEXT = blocker({}, { id: DECISION.id, card_id: 't_dddd4444' })
  const read = (data: unknown, at: number, over: Partial<QueryResult> = {}): QueryResult => ({ ...ok(data), dataUpdatedAt: at, ...over })
  const view = (c: HostNode) => ({
    headline: normText(get(c, hasCls('fc2-iv-headline'))),
    options: findAll(c, n => n.props['data-option'] !== undefined).length,
    drafts: findAll(c, byAttr('data-action', 'draft-response')).map(h => String(h.node.props['data-response'])),
    message: find(c, byAttr('data-disc', 'Worker message')) !== null,
  })
  const DETAIL_READ = `factonio/v2/inbox/item/${DECISION.id}`
  const DECISION_VIEW = { headline: 'Which cold cases must stay under 2 seconds?', options: OPTIONS.length, drafts: OPTIONS.map(o => o.id) }

  test('a newer list request with the same headline and option ids but another key shows and drafts the list\u2019s; the detail is dropped and read again', async () => {
    // Code Check's probe: the old request and its detail, then the list moves to a newer request of the same card.
    const request = (label: string, key: string) => keyed({ ...DECISION, intervention: { ...(DECISION as Rec)['intervention'] as Rec,
      options: OPTIONS.map((o, i) => (i === 0 ? { ...o, label } : o)), responses: OPTIONS.map((o, i) => draftOf(i === 0 ? { ...o, label } : o)) } }, key)
    const OLD = request('Keep private', 'k-old')
    const NEW = request('Make public', 'k-new')
    cardEnv([OLD], read(detailOf(OLD), Date.now() + 60000))
    const m = mountArea('page')
    let c = card(at(m, hash))
    expect([view(c).message, c.props['data-read'], m.client.invalidated]).toEqual([true, 'settled', []])
    cardEnv([NEW], read(detailOf(OLD), Date.now() + 60000))
    c = card(again(m))
    expect([normText(get(c, byAttr('data-option', 'one'))).startsWith('Make public'), normText(c).includes('Keep private'), view(c).message, c.props['data-read'], c.props['data-settled'], m.client.invalidated])
      .toEqual([true, false, false, 'mismatch', 'false', [DETAIL_READ]])
    const drafts: string[] = []
    const restore = patchHost({ composer: { insertText: async (_s: unknown, t: string) => { drafts.push(t); return true }, focus: () => undefined } })
    try { fire(find(c, byAttr('data-response', 'one'))); await tick() } finally { restore() }
    expect([drafts, m.posts()]).toEqual([[draftOf({ id: 'one', label: 'Make public' }).draft], []])
    // The detail read again is of the listed request: it settles, and nothing more is read.
    cardEnv([NEW], read(detailOf(NEW), Date.now() + 60000))
    c = card(again(m))
    expect([view(c).message, c.props['data-read'], m.client.invalidated]).toEqual([true, 'settled', [DETAIL_READ]])
  })

  test('the same key settles whatever either read says: the list\u2019s headline, options and drafts, the detail\u2019s message; nothing is read again', () => {
    const WORDED = { ...DECISION, intervention: { ...(DECISION as Rec)['intervention'] as Rec, headline: 'Which warm cases must stay under 1 second?' } }
    cardEnv([keyed(DECISION, 'k1')], read(detailOf(keyed(WORDED, 'k1')), 1))
    const c = card(at(mountArea('page'), hash))
    expect([view(c), c.props['data-settled']]).toEqual([{ ...DECISION_VIEW, message: true }, 'true'])
  })

  test('a key missing on either side never admits the detail: the list\u2019s message start, a details-unavailable note, no detail drafts, nothing read again', () => {
    // Code Check's probe: the list moved to a newer block while the old block's detail is cached (or arrives late).
    const CURRENT = 'CURRENT BLOCK MESSAGE'
    const OLD = 'OLD BLOCK MESSAGE'
    const msg = (key: string | null, context: string) => keyed(legacy({ context, intervention: { ...(legacy() as Rec)['intervention'] as Rec, message_clipped: false } }), key)
    for (const [listed, served] of [[null, null], ['k-current', null], [null, 'k-old']] as const) {
      cardEnv([msg(listed, CURRENT)], read(detailOf(msg(served, OLD), { message: { text: OLD, truncated: false, withheld_lines: 0, author: 'w', created_ms: 1 } }), Date.now() + 60000))
      const m = mountArea('page')
      const c = card(at(m, `#/factonio?tab=work&item=${String(legacy()['id'])}`))
      expect([normText(c).includes(CURRENT), normText(c).includes(OLD), normText(get(c, byAttr('data-sec', 'Worker message'))), normText(get(c, byAttr('data-state', 'unkeyed'))),
        discs(c).map(d => d[0]), findAll(c, byAttr('data-action', 'draft-response')).map(h => h.node.props['data-response']), c.props['data-read'], m.client.invalidated])
        .toEqual([true, false, `Worker message ${CURRENT}`, 'Details unavailable. The worker message, comments and history could not be matched to this request.', ['Technical details'], ['reply'], 'unkeyed', []])
    }
  })

  test('a run-less card moving from block 40 to block 41 (two keys) withholds block 40\u2019s detail and shows block 41\u2019s message', () => {
    const block = (event: number, context: string) => keyed(legacy({ context, intervention: { ...(legacy() as Rec)['intervention'] as Rec, message_clipped: false } }), `k-block-${event}`)
    cardEnv([block(41, 'Block 41 message')], read(detailOf(block(40, 'Block 40 message'), { message: { text: 'Block 40 message', truncated: false, withheld_lines: 0, author: 'w', created_ms: 1 } }), Date.now() + 60000))
    const m = mountArea('page')
    const c = card(at(m, `#/factonio?tab=work&item=${String(legacy()['id'])}`))
    expect([normText(get(c, byAttr('data-sec', 'Worker message'))), normText(c).includes('Block 40'), c.props['data-read'], m.client.invalidated])
      .toEqual(['Worker message Block 41 message', false, 'mismatch', [`factonio/v2/inbox/item/${String(legacy()['id'])}`]])
  })

  test('placement is the list\'s: a maintenance list item and a needs_you detail of the same request settle', () => {
    const QUIET = { needs_you: false, lane: 'maintenance', lane_reason: 'No workstream is waiting on this.' }
    cardEnv([keyed({ ...DECISION, ...QUIET }, 'k1')], read(detailOf(keyed(DECISION, 'k1')), Date.now() + 60000))
    const m = mountArea('page')
    const c = card(at(m, hash))
    expect([normText(get(c, hasCls('fc2-lane-reason'))), c.props['data-settled'], m.client.invalidated]).toEqual(['No workstream is waiting on this.', 'true', []])
  })

  test('a failed refresh keeps the last good detail readable (an open message stays open) with the error in place; another key still drops it', () => {
    cardEnv([keyed(DECISION, 'k1')], read(detailOf(keyed(DECISION, 'k1')), 1))
    const m = mountArea('page')
    openDisc(card(at(m, hash)), 'Worker message')
    // The host dropped its cached data on an events reset, then the refresh answered 500.
    const failed: QueryResult = { data: undefined, isLoading: false, isError: true, refetch: () => Promise.resolve(), error: { status: 500, body: { detail: { code: 'store_unavailable', message: 'trail.db is unreadable.' } } } }
    cardEnv([keyed(DECISION, 'k1')], failed)
    let c = card(again(m))
    expect([normText(get(c, byAttr('data-state', 'error'))), discs(c)[0], get(get(c, byAttr('data-disc', 'Worker message')), n => n.type === 'pre').props['children']])
      .toEqual(['Could not refresh the rest: trail.db is unreadable. Try again', ['Worker message', 'true'], 'Should the export keep the old column order,\nor follow the new schema?'])
    cardEnv([keyed(NEXT, 'k2')], failed)
    c = card(again(m))
    expect([view(c).headline, view(c).message, normText(get(c, byAttr('data-state', 'error')))])
      .toEqual(['A guard stopped this card after it reported modified tracked files in its checkout', false, 'The rest could not be loaded: trail.db is unreadable. Try again'])
  })

  test('a re-check result and a list refresh converge to the newest state in either order; a result for a moved snapshot is ignored', async () => {
    const t0 = NOW - 10 * 60000
    const t1 = Date.now() - 1000
    const B_HASH = `#/factonio?tab=work&item=${B_ID}`
    const shown = (c: HostNode) => normText(get(c, n => n.props['data-check'] !== undefined))
    const run = async (resultFirst: boolean) => {
      let answer: (v: unknown) => void = () => undefined
      cardEnv([blocker({ check: 'present', checked_ms: t0 })])
      const m = mountArea('page', { rest: () => new Promise(r => { answer = r }) })
      fire(find(card(at(m, B_HASH)), byAttr('data-action', 'run')))
      const result = async () => { answer({ ok: true, check: 'present', checked_ms: t1, throttled: false }); await tick() }
      const refresh = () => { cardEnv([blocker({ check: 'present', checked_ms: t1 })]) }
      if (resultFirst) {
        await result()
        const early = shown(card(again(m)))
        refresh()
        return [early, shown(card(again(m)))]
      }
      refresh()
      again(m)
      await result()
      return [null, shown(card(again(m)))]
    }
    const NEWEST = 'Still present. Checked 1s ago. Modified now in omnim-ai-factonio: AGENTS.md README.md'
    const fresh = (t: string | null) => t?.replace(/Checked (just now|\d+s ago)/, 'Checked 1s ago') ?? null
    expect((await run(true)).map(fresh)).toEqual([NEWEST, NEWEST])
    expect((await run(false)).map(fresh)).toEqual([null, NEWEST])
    // The snapshot moved on (cleared) before an older result arrived: the result is ignored.
    let answer: (v: unknown) => void = () => undefined
    cardEnv([blocker({ check: 'present', checked_ms: t0 })])
    const m = mountArea('page', { rest: () => new Promise(r => { answer = r }) })
    fire(find(card(at(m, B_HASH)), byAttr('data-action', 'run')))
    cardEnv([blocker({ check: 'cleared', checked_ms: t1 })])
    again(m)
    answer({ ok: true, check: 'cleared', checked_ms: t1 + 500, throttled: false })
    await tick()
    expect(fresh(shown(card(again(m))))).toBe('Cleared. Checked 1s ago. This report is out of date. No tracked file is modified in omnim-ai-factonio now.')
  })
})
