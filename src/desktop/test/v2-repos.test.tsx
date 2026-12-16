// The Settings tab (was Repositories & policy) on /v2: repo cards with served policy sources, the read-only harness drawer
// (zero requests on open, served approve / revoke actions, a separate Run audit), the repo policy editor
// (minimal PATCH, dirty fields kept across a background refresh, the discard guard), Factory policy & Doctor,
// the capability gate and Settings → Plugins → Factonio rendering the same policy section. No JSX: this module loads before the harness mocks it.
import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import type { UseQueryOptions } from '@hermes/plugin-sdk'
import type { HostNode, Mounted, QueryResult, RestHandler } from './harness'
import { byAttr, deferred, env, find, findAll, fire, get, hasCls, keydown, makeEvent, mountArea, must, normText, setLocation, tick } from './harness'
import type { ActionV2, PolicyFieldV2, PolicyResponse, RepoV2, ReposResponse, TelemetryPolicyV2 } from '../types/api.generated'

// --- fixtures ------------------------------------------------------------------------------------------

const DIGEST = 'feedbeef0123456789abcdef'
const pf = (effective: string | number | null, source: PolicyFieldV2['source'] = 'default', value: string | number | null = null, inherited: string | number | null = effective): PolicyFieldV2 =>
  ({ value, inherited, effective, source })
const DEFAULTS = {
  merge_policy: pf('ask', 'global', 'ask'), merge_method: pf('squash'), publish_policy: pf('ask'), max_retries: pf(3),
  gate_verify_on_ci: pf('auto'), overlap_rebase_policy: pf('strict'), default_rigor: pf('standard'), design_provider: pf('hermes'), design_approval: pf('ask'),
  o11y_check: pf('off'), flag_audit: pf('off'),
}
const repoDefaults = { ...DEFAULTS, merge_policy: pf('ask', 'global', null, 'ask') }
const act = (o: Partial<ActionV2>): ActionV2 => ({
  kind: 'x', label: 'X', consequence_label: 'Does X.', enabled: true, disabled_reason: null, endpoint: '/x', method: 'POST', pins: {}, inputs: [],
  confirmation: 'confirm', accepts_idempotency_key: false, ...o,
})
const APPROVE = act({ kind: 'approve_harness', label: 'Approve harness', consequence_label: 'Approves the reviewed digest.', endpoint: '/repos/acme-api/harness/approve', pins: { expected_digest: DIGEST }, confirmation: 'hold_or_sha' })
const REVOKE = act({ kind: 'revoke_harness', label: 'Revoke harness approval', consequence_label: 'Revokes the approval.', endpoint: '/repos/acme-api/harness/approve', pins: { revoke: true } })
const WORKER_REASON = 'Harness approval is owner-only.'

const API: RepoV2 = {
  slug: 'acme-api', repo: 'acme/api', forge: 'github', host: null, url: null, default_branch: 'main', has_required_checks: true,
  ...repoDefaults, merge_method: pf('rebase', 'repo', 'rebase', 'squash'), publish_policy: pf('ask', 'invalid', 'sometimes', 'ask'), max_retries: pf(5, 'repo', 5, 3),
  models: {},
  harness: {
    present: true, approved: false, reason: 'the harness commands changed since the approval', live_digest: DIGEST, approved_digest: '0123abcd9999',
    approved_at: '2026-12-01T10:00:00Z', approved_by: 'tozes', commands: ['bun test', 'bunx oxlint .'], added_commands: ['bunx oxlint .'],
    removed_commands: ['eslint .'], actions: [APPROVE, REVOKE],
  },
}
const WEB: RepoV2 = {
  ...API, slug: 'grp-web', repo: 'grp/web', forge: 'gitlab', host: 'gitlab.internal:8443', default_branch: 'develop', ...repoDefaults,
  harness: { ...API.harness, approved: true, reason: null, approved_digest: DIGEST, added_commands: [], removed_commands: [], actions: [{ ...REVOKE, endpoint: '/repos/grp-web/harness/approve', enabled: false, disabled_reason: WORKER_REASON }] },
}
const REPOS: ReposResponse = { repos: [API, WEB], defaults: DEFAULTS }

const HEADER_ENV = ['OTEL_EXPORTER_OTLP_TRACES_HEADERS', 'OTEL_EXPORTER_OTLP_HEADERS']
const TELEMETRY_OFF: TelemetryPolicyV2 = {
  otlp_export: { value: null, inherited: 'off', effective: 'off', source: 'default' },
  otlp_endpoint: { value: null, effective: null, source: 'default' },
  file_sink: 'default', sinks: [], auth_header_env: HEADER_ENV, auth_headers_configured: 0, warnings: [],
}
const POLICY: PolicyResponse = {
  defaults: { ...DEFAULTS, merge_method: pf(null, 'invalid', 'zip', 'squash') }, precedence: ['repo', 'global', 'default'],
  phase_models: {
    build: { value: 'anthropic/claude-x', inherited: null, effective: 'anthropic/claude-x', source: 'global', vendor: 'anthropic', model_short: 'claude-x', reasoning_effort: null, reasoning_effort_source: 'default' },
    design: { value: null, inherited: 'anthropic/claude-x', effective: 'anthropic/claude-x', source: 'default', vendor: 'anthropic', model_short: 'claude-x', reasoning_effort: 'xhigh', reasoning_effort_source: 'global' },
    verify: { value: null, inherited: 'anthropic/claude-x', effective: 'anthropic/claude-x', source: 'default', vendor: 'anthropic', model_short: 'claude-x', reasoning_effort: null, reasoning_effort_source: 'invalid' },
  },
  verify_panel: { source: 'global', valid: false, warning: 'The panel collapses to one vendor.', advisories: ['Ignored 1 malformed entry.'], members: [{ label: 'openai/gpt-5', vendor: 'openai', model_short: 'gpt-5', reasoning_effort: null }, { label: 'openai/o3', vendor: 'openai', model_short: 'o3', reasoning_effort: 'high' }] },
  watchdog: { interval_minutes: 5, stale_heartbeat_minutes: 30, initial_progress_minutes: 1 }, telemetry: TELEMETRY_OFF,
  resources: { tab: false, name_hint: 'n', slot_hint: 's', items: [], error: null },
  doctor: { ok: false, failing: ['gh auth'], warnings_count: 2, checks: [{ name: 'kanban', ok: true }, { name: 'gh auth', ok: false }, { name: 'trail', ok: true }] },
}

const CAPS = ['v2_repos', 'v2_policy']
const ok = (data: unknown): QueryResult => ({ data, isLoading: false, isError: false })
const LOADING: QueryResult = { data: undefined, isLoading: true, isError: false }

/** Answers `['factonio','v2',<entity>]` queries; the live feed stays off (no `v2_events`). */
function answer(over: Readonly<Record<string, QueryResult>> = {}, caps: readonly string[] = CAPS): void {
  const table: Record<string, QueryResult> = { status: ok({ capabilities: caps, attention: null }), repos: ok(REPOS), policy: ok(POLICY), ...over }
  env.queryData = { v2: (o: UseQueryOptions<unknown>) => table[String(o.queryKey[2])] ?? LOADING }
}

/** The /factonio page at `#/factonio?tab=settings<query>`; `render()` re-renders under the live route. */
function mountRepos(query = '', rest?: RestHandler): Mounted & { tree: () => unknown } {
  const m = mountArea('page', rest === undefined ? {} : { rest })
  setLocation(`#/factonio?tab=settings${query}`)
  const render = () => { m.render(); return m.render() }
  return { ...m, render, tree: render }
}

beforeEach(() => {
  env.navigations.length = 0
  env.notifications.length = 0
})
afterEach(() => { env.queryData = {} })

const card = (tree: unknown, slug: string): HostNode => get(tree, n => n.type === 'article' && n.props['data-slug'] === slug, `card ${slug}`)
const btn = (tree: unknown, action: string): HostNode => get(tree, byAttr('data-action', action), action)
const click = (tree: unknown, node: HostNode) => fire(must(find(tree, n => n === node)))
const polText = (tree: unknown, slug: string) => Object.fromEntries(findAll(card(tree, slug), hasCls('fc2-pol-item')).map(h => [h.node.props['data-field'], normText(get(h.node, n => n.type === 'dd'))]))
const drawerOf = (tree: unknown): HostNode | null => find(tree, byAttr('data-drawer', 'harness'))?.node ?? null
const editor = (tree: unknown): HostNode => get(tree, n => n.type === 'form' && n.props['data-editor'] !== undefined, 'editor')
const control = (tree: unknown, name: string): HostNode => get(editor(tree), n => (n.type === 'select' || n.type === 'input') && n.props['name'] === name, name)
const restLog = (m: Mounted) => m.rests.map(r => ({ path: r.path, method: r.opts?.method ?? 'GET', body: r.opts?.body ?? null }))

function choose(tree: unknown, name: string, value: string): void {
  (control(tree, name).props['onChange'] as (e: { target: { value: string } }) => void)({ target: { value } })
}

async function submit(m: { render: () => unknown }): Promise<unknown> {
  const form = editor(m.render())
  ;(form.props['onSubmit'] as (e: unknown) => void)(makeEvent())
  await tick()
  await tick()
  return m.render()
}

// --- repositories ----------------------------------------------------------------------------------------

describe('Repositories (GET /v2/repos)', () => {
  test('one card per repository: name, forge and default branch, never a checkout path', () => {
    answer()
    const tree = mountRepos().tree()
    expect(findAll(tree, n => n.type === 'article').map(h => h.node.props['data-slug'])).toEqual(['acme-api', 'grp-web'])
    expect(normText(get(card(tree, 'acme-api'), n => n.type === 'h3'))).toBe('acme/api')
    expect(normText(get(card(tree, 'acme-api'), byAttr('data-field', 'meta')))).toBe('GitHub · default branch main')
    expect(normText(get(card(tree, 'grp-web'), byAttr('data-field', 'meta')))).toBe('GitLab · gitlab.internal:8443 · default branch develop')
    expect(normText(tree)).not.toContain('/home/')
    expect(normText(get(tree, hasCls('fc2-repos-defaults')))).toBe('Global defaults: merge policy ask · merge method squash · publish policy ask · max retries 3 · Factory policy')
  })

  test('every policy field shows the effective value and its served source; an invalid value fails closed', () => {
    answer()
    const pol = polText(mountRepos().tree(), 'acme-api')
    expect(Object.keys(pol)).toEqual(['merge_policy', 'merge_method', 'publish_policy', 'max_retries', 'gate_verify_on_ci', 'overlap_rebase_policy', 'default_rigor', 'design_provider', 'design_approval', 'o11y_check', 'flag_audit'])
    expect([pol['merge_policy'], pol['merge_method'], pol['publish_policy'], pol['max_retries'], pol['default_rigor']]).toEqual([
      'ask inherited from global', 'rebase set here', 'Invalid value · using ask', '5 set here', 'standard inherited from default',
    ])
  })

  test('opt-ins: off · inherited from default when unset, on · set here once saved, the invalid warning for a stored invalid value', () => {
    answer()
    const unset = polText(mountRepos().tree(), 'acme-api')
    expect([unset['o11y_check'], unset['flag_audit']]).toEqual(['off inherited from default', 'off inherited from default'])
    answer({ repos: ok({ ...REPOS, repos: [{ ...API, o11y_check: pf('on', 'repo', 'on', 'off'), flag_audit: pf('off', 'invalid', 'maybe', 'off') }, WEB] }) })
    const set = polText(mountRepos().tree(), 'acme-api')
    expect([set['o11y_check'], set['flag_audit']]).toEqual(['on set here', 'Invalid value · using off'])
  })

  test('rollout skew: an older backend without o11y_check / flag_audit omits both rows and keeps every other field', () => {
    const { o11y_check: _o, flag_audit: _f, ...legacyDefaults } = DEFAULTS
    const legacy = (r: RepoV2) => { const { o11y_check: _a, flag_audit: _b, ...rest } = r; return rest }
    answer({ repos: ok({ repos: [legacy(API), legacy(WEB)], defaults: legacyDefaults }), policy: ok({ ...POLICY, defaults: legacyDefaults }) })
    const m = mountRepos()
    let tree = m.tree()
    const pol = polText(tree, 'acme-api')
    expect(Object.keys(pol)).toEqual(['merge_policy', 'merge_method', 'publish_policy', 'max_retries', 'gate_verify_on_ci', 'overlap_rebase_policy', 'default_rigor', 'design_provider', 'design_approval'])
    expect(pol['publish_policy']).toBe('Invalid value · using ask')
    click(tree, get(card(tree, 'acme-api'), byAttr('data-action', 'edit-policy')))
    tree = m.render()
    expect(findAll(editor(tree), hasCls('fc2-field')).map(h => h.node.props['data-field'])).toEqual(Object.keys(pol))
    const defaults = findAll(get(mountRepos('&section=policy').tree(), byAttr('data-section', 'fc2-pg-h')), hasCls('fc2-pol-item')).map(h => h.node.props['data-field'])
    expect(defaults).toEqual(Object.keys(pol))
  })

  test('the harness badge comes only from harness.approved / reason', () => {
    answer()
    const tree = mountRepos().tree()
    const trust = (slug: string) => normText(get(card(tree, slug), hasCls('fc2-repo-trust')))
    expect(trust('acme-api')).toBe('Harness not approved the harness commands changed since the approval')
    expect(trust('grp-web')).toBe('Harness approved')
  })

  test('an unapproved harness follows the lane of its served approve_harness item: maintenance is muted with lane_reason', () => {
    const harnessItem = (lane: string | undefined) => ({
      id: 'approve_harness-1', kind: 'approve_harness', needs_you: lane === 'needs_you', title: 'Approve the harness of acme-api', sentence: 's', context: null, workstream: null,
      unit_key: null, repo: 'acme-api', card_id: null, created_ms: null, deep_link: '/v2/repos/acme-api/harness', actions: [APPROVE],
      ...(lane === undefined ? {} : { lane, lane_reason: lane === 'maintenance' ? 'No workstream is waiting on this harness.' : null }),
    })
    const badge = (items: unknown[]) => {
      answer({ inbox: ok({ scope: 'global', version: 'i', summary: { need_you_count: 0, running_count: 0, preview: [] }, items }) }, [...CAPS, 'v2_inbox'])
      const trust = get(card(mountRepos().tree(), 'acme-api'), hasCls('fc2-repo-trust'))
      return [normText(trust), get(trust, hasCls('fc2-badge')).props['data-tone'], trust.props['data-lane']]
    }
    expect(badge([harnessItem('maintenance')])).toEqual(['Harness not approved No workstream is waiting on this harness.', 'muted', 'maintenance'])
    // Needs you, an older gateway without a lane, or no served item: the warn badge and the served harness reason.
    for (const items of [[harnessItem('needs_you')], [harnessItem(undefined)], [], [{ ...harnessItem('maintenance'), repo: 'grp-web' }]]) {
      expect(badge(items)).toEqual(['Harness not approved the harness commands changed since the approval', 'warn', undefined])
    }
  })

  test('Add a repository shows the copyable registration command (there is no add route)', () => {
    answer()
    const m = mountRepos()
    let tree = m.tree()
    expect(find(tree, hasCls('fc2-cmd'))).toBeNull()
    click(tree, btn(tree, 'add-repo'))
    tree = m.render()
    expect(normText(get(get(tree, hasCls('fc2-cmd')), n => n.type === 'code'))).toBe('hermes factonio add owner/repo')
    expect(m.rests).toEqual([])
  })

  test('loading, error (served message), empty and older-backend states', () => {
    answer({ repos: LOADING })
    expect(get(mountRepos().tree(), byAttr('data-state', 'loading'))).toBeTruthy()
    answer({ repos: { data: undefined, isError: true, error: { status: 503, body: { detail: { code: 'store_unavailable', message: 'repos.json is unreadable.' } } } } as QueryResult })
    expect(normText(get(mountRepos().tree(), byAttr('data-state', 'error')))).toBe('repos.json is unreadable.')
    answer({ repos: ok({ repos: [], defaults: DEFAULTS }) })
    expect(normText(get(mountRepos().tree(), byAttr('data-state', 'empty')))).toBe('No repositories are registered yet.')
    answer({}, ['v2_policy'])
    expect(normText(get(mountRepos().tree(), byAttr('data-state', 'unsupported')))).toContain('Repositories needs a newer Factonio backend.')
  })
})

// --- harness drawer --------------------------------------------------------------------------------------

describe('read-only harness drawer', () => {
  test('opening it makes zero requests and writes the deep link; the route opens it directly', () => {
    answer()
    const m = mountRepos()
    let tree = m.tree()
    expect(drawerOf(tree)).toBeNull()
    click(tree, get(card(tree, 'acme-api'), byAttr('data-action', 'harness-open')))
    tree = m.render()
    expect(drawerOf(tree)?.props['aria-label']).toBe('Harness status for acme/api')
    expect(m.rests).toEqual([])
    expect(env.navigations).toEqual(['/factonio?tab=settings&repo=acme-api&harness=1'])
    click(tree, btn(tree, 'close-harness'))
    expect([drawerOf(m.render()), env.navigations.at(-1)]).toEqual([null, '/factonio?tab=settings'])
    const deep = mountRepos('&repo=grp-web&harness=1')
    expect(drawerOf(deep.tree())?.props['aria-label']).toBe('Harness status for grp/web')
    expect(deep.rests).toEqual([])
  })

  test('approval by/at, live vs approved digest, commands and the added / removed diff', () => {
    answer()
    const d = must(drawerOf(mountRepos('&repo=acme-api&harness=1').tree()))
    const kv = findAll(get(d, hasCls('fc2-kv')), n => n.type === 'dd').map(h => normText(h.node))
    expect(kv[0]).toMatch(/^Approved by tozes \d+d ago$/)
    expect(kv.slice(1)).toEqual(['feedbeef0123…', '0123abcd9999'])
    expect(normText(get(d, hasCls('fc2-note')))).toBe('the harness commands changed since the approval')
    expect(findAll(get(d, hasCls('fc2-cmds')), n => n.type === 'code').map(h => normText(h.node))).toEqual(['bun test', 'bunx oxlint .'])
    expect(findAll(get(d, hasCls('fc2-diff')), n => n.type === 'li').map(h => [h.node.props['data-op'], normText(h.node)])).toEqual([['added', '+ bunx oxlint .'], ['removed', '− eslint .']])
    expect(normText(get(d, hasCls('fc2-audit')))).toContain('adds one Harness audit row to the Ledger')
  })

  test('served actions: approve pins expected_digest by typed SHA prefix; revoke confirms; a disabled action shows its reason', async () => {
    answer()
    const m = mountRepos('&repo=acme-api&harness=1', () => ({ ok: true }))
    let tree = m.tree()
    click(tree, btn(must(drawerOf(tree)), 'type-sha'))
    tree = m.render()
    expect(normText(btn(must(drawerOf(tree)), 'hold'))).toBe('Approve harness')
    const sha = get(must(drawerOf(tree)), byAttr('data-action', 'sha'))
    ;(sha.props['onChange'] as (e: unknown) => void)({ target: { value: DIGEST.slice(0, 7) } })
    await tick()
    tree = m.render()
    click(tree, btn(tree, 'open-confirm'))
    tree = m.render()
    expect(normText(get(tree, hasCls('fc2-act-consequence')))).toBe('Revokes the approval.')
    click(tree, btn(tree, 'confirm'))
    await tick()
    expect(restLog(m)).toEqual([
      { path: '/repos/acme-api/harness/approve', method: 'POST', body: { expected_digest: DIGEST, confirmed: true } },
      { path: '/repos/acme-api/harness/approve', method: 'POST', body: { revoke: true, confirmed: true } },
    ])
    const web = must(drawerOf(mountRepos('&repo=grp-web&harness=1').tree()))
    expect(normText(get(web, hasCls('fc2-act-reason')))).toBe(WORKER_REASON)
    expect(get(web, n => n.type === 'button' && normText(n) === 'Revoke harness approval').props['disabled']).toBe(true)
  })

  test('Run audit alone posts the audit route; its result or server error shows inline', async () => {
    answer()
    let fail = false
    const m = mountRepos('&repo=acme-api&harness=1', () => (fail ? Promise.reject({ status: 409, body: { detail: 'Local checkout for acme-api is missing.' } }) : { ok: true, drifted: true }))
    let tree = m.tree()
    click(tree, btn(tree, 'run-audit'))
    await tick()
    tree = m.render()
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api/harness/audit', method: 'POST', body: {} }])
    expect(normText(get(tree, byAttr('data-audit', 'done')))).toBe('Audit recorded in the Ledger: the harness has drifted.')
    expect(m.client.invalidated).toEqual(['factonio/v2/trail'])
    fail = true
    click(tree, btn(tree, 'run-audit'))
    await tick()
    tree = m.render()
    expect(normText(get(tree, byAttr('data-audit', 'error')))).toBe('Local checkout for acme-api is missing.')
  })
})

// --- single-flight across remounts ------------------------------------------------------------------------

const tabBtn = (tree: unknown, tab: string): HostNode => get(tree, n => n.props['role'] === 'tab' && n.props['data-tab'] === tab, `tab ${tab}`)

/** Switches to another tab (unmounting Repositories), then back to Repositories. */
function viaTab(m: { render: () => unknown }, tab: string): unknown {
  let tree = m.render()
  click(tree, tabBtn(tree, tab))
  tree = m.render()
  expect([tabBtn(tree, tab).props['aria-selected'], find(tree, n => n.type === 'article' && n.props['data-slug'] === 'acme-api')]).toEqual(['true', null])
  click(tree, tabBtn(tree, 'settings'))
  return m.render()
}

const openDrawer = (m: { render: () => unknown }): unknown => {
  const tree = m.render()
  click(tree, get(card(tree, 'acme-api'), byAttr('data-action', 'harness-open')))
  return m.render()
}

const auditState = (tree: unknown) => {
  const b = btn(tree, 'run-audit')
  return { disabled: b.props['disabled'], busy: b.props['aria-busy'], text: normText(b) }
}

describe('pending repository mutations stay single-flight across drawer, editor and tab remounts', () => {
  const BUSY = { disabled: true, busy: 'true', text: 'Auditing…' }
  const IDLE = { disabled: false, busy: 'false', text: 'Run audit' }
  const AUDIT = { path: '/repos/acme-api/harness/audit', method: 'POST', body: {} }

  for (const [how, away] of [
    ['closing and reopening the drawer', (m: { render: () => unknown }) => { const t = m.render(); click(t, btn(t, 'close-harness')); expect(drawerOf(m.render())).toBeNull() }],
    ['switching Repos → Work → Repos', (m: { render: () => unknown }) => { viaTab(m, 'work') }],
    ['switching Repos → Ledger → Repos', (m: { render: () => unknown }) => { viaTab(m, 'ledger') }],
  ] as const) {
    test(`a pending Run audit survives ${how}: still busy, a click posts nothing, settling re-enables it`, async () => {
      answer()
      const gate = deferred<unknown>()
      const m = mountRepos('', () => gate.promise)
      let tree = openDrawer(m)
      click(tree, btn(tree, 'run-audit'))
      expect(auditState(m.render())).toEqual(BUSY)
      away(m)
      tree = drawerOf(m.render()) === null ? openDrawer(m) : m.render()
      expect(auditState(tree)).toEqual(BUSY)
      click(tree, btn(tree, 'run-audit'))
      expect(restLog(m)).toEqual([AUDIT])
      gate.resolve({ ok: true, drifted: false })
      await tick()
      await tick()
      tree = m.render()
      expect(auditState(tree)).toEqual(IDLE)
      click(tree, btn(tree, 'run-audit'))
      expect(restLog(m)).toEqual([AUDIT, AUDIT])
    })
  }

  test('a pending Approve survives closing and reopening the drawer: disabled, a retyped SHA posts nothing, a failure re-enables it', async () => {
    answer()
    const gate = deferred<unknown>()
    const m = mountRepos('', () => gate.promise)
    const typeSha = (tree: unknown) => {
      click(tree, btn(must(drawerOf(tree)), 'type-sha'))
      ;(get(must(drawerOf(m.render())), byAttr('data-action', 'sha')).props['onChange'] as (e: unknown) => void)({ target: { value: DIGEST.slice(0, 7) } })
    }
    const hold = () => btn(must(drawerOf(m.render())), 'hold').props['disabled']
    typeSha(openDrawer(m))
    expect(hold()).toBe(true)
    const tree = m.render()
    click(tree, btn(tree, 'close-harness'))
    typeSha(openDrawer(m))
    expect(hold()).toBe(true)
    const APPROVE_POST = { path: '/repos/acme-api/harness/approve', method: 'POST', body: { expected_digest: DIGEST, confirmed: true } }
    expect(restLog(m)).toEqual([APPROVE_POST])
    gate.reject({ status: 409, body: { detail: 'digest moved' } })
    await tick()
    await tick()
    expect([hold(), restLog(m)]).toEqual([false, [APPROVE_POST]])
  })

  test('a failed audit releases the lock for a remounted drawer too', async () => {
    answer()
    const gate = deferred<unknown>()
    const m = mountRepos('', () => gate.promise)
    let tree = openDrawer(m)
    click(tree, btn(tree, 'run-audit'))
    viaTab(m, 'work')
    if (drawerOf(m.render()) === null) openDrawer(m)
    gate.reject({ status: 503, body: { detail: 'busy' } })
    await tick()
    await tick()
    expect(auditState(m.render())).toEqual(IDLE)
  })

  test('the audit lock is per repository: another repository audits while acme-api is pending', () => {
    answer()
    const m = mountRepos('', () => deferred<unknown>().promise)
    let tree = openDrawer(m)
    click(tree, btn(tree, 'run-audit'))
    tree = m.render()
    click(tree, get(card(tree, 'grp-web'), byAttr('data-action', 'harness-open')))
    tree = m.render()
    expect(drawerOf(tree)?.props['aria-label']).toBe('Harness status for grp/web')
    expect(auditState(tree)).toEqual(IDLE)
    click(tree, btn(tree, 'run-audit'))
    expect(restLog(m).map(r => r.path)).toEqual(['/repos/acme-api/harness/audit', '/repos/grp-web/harness/audit'])
  })

  test('a pending policy Save survives a tab switch: the reopened editor is locked and a second submit PATCHes nothing', async () => {
    const gate = deferred<unknown>()
    const m = openEditor(() => gate.promise)
    choose(m.render(), 'merge_policy', 'auto')
    let tree = await submit(m)
    expect(get(editor(tree), n => n.type === 'fieldset').props['disabled']).toBe(true)
    viaTab(m, 'work')
    tree = m.render()
    click(tree, get(card(tree, 'acme-api'), byAttr('data-action', 'edit-policy')))
    tree = m.render()
    const locked = () => {
      const t = m.render()
      return { fieldset: get(editor(t), n => n.type === 'fieldset').props['disabled'], save: btn(t, 'save-policy').props['disabled'], busy: editor(t).props['aria-busy'] }
    }
    expect(locked()).toEqual({ fieldset: true, save: true, busy: 'true' })
    choose(tree, 'design_provider', 'off')
    await submit(m)
    keydown(editor(m.render()), 'Escape')
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api', method: 'PATCH', body: { merge_policy: 'auto', confirmed: true } }])
    expect(find(m.render(), n => n.type === 'form')).not.toBeNull()
    gate.resolve({ ok: true })
    await tick()
    await tick()
    tree = m.render()
    // The first editor's onClose may target the remounted card in this path-keyed harness; React drops it.
    if (find(tree, n => n.type === 'form') === null) click(tree, get(card(tree, 'acme-api'), byAttr('data-action', 'edit-policy')))
    choose(m.render(), 'design_provider', 'off')
    expect(locked()).toEqual({ fieldset: false, save: false, busy: 'false' })
    await submit(m)
    expect(restLog(m).map(r => r.body)).toEqual([{ merge_policy: 'auto', confirmed: true }, { design_provider: 'off', confirmed: true }])
  })
})

// --- repo policy editor ----------------------------------------------------------------------------------

function openEditor(rest?: RestHandler) {
  answer()
  const m = mountRepos('', rest)
  const tree = m.tree()
  click(tree, get(card(tree, 'acme-api'), byAttr('data-action', 'edit-policy')))
  return m
}

const optionsOf = (sel: HostNode) => findAll(sel, n => n.type === 'option').map(h => [h.node.props['value'], normText(h.node)])
const CLEARABLE = ['merge_method', 'gate_verify_on_ci', 'overlap_rebase_policy', 'default_rigor', 'design_provider', 'design_approval'] as const
const MANDATORY = ['merge_policy', 'publish_policy', 'max_retries', 'o11y_check', 'flag_audit'] as const
const dirtyFields = (tree: unknown) => findAll(editor(tree), byAttr('data-dirty', 'true')).map(h => h.node.props['data-field'])

describe('repo policy editor (PATCH /repos/{slug})', () => {
  test('clearable fields offer Inherit (global: <inherited>); mandatory fields edit their explicit value; starts from the served override', () => {
    const tree = openEditor().render()
    expect(optionsOf(control(tree, 'merge_method'))).toEqual([['', 'Inherit (global: squash)'], ['squash', 'squash'], ['merge', 'merge'], ['rebase', 'rebase']])
    for (const k of CLEARABLE) expect([k, optionsOf(control(tree, k))[0]]).toEqual([k, ['', `Inherit (global: ${String(DEFAULTS[k].inherited)})`]])
    expect(optionsOf(control(tree, 'merge_policy'))).toEqual([['ask', 'ask'], ['auto', 'auto']])
    expect(optionsOf(control(tree, 'publish_policy'))).toEqual([['ask', 'ask'], ['auto', 'auto'], ['sometimes', 'sometimes']])
    const retries = control(tree, 'max_retries')
    expect([retries.type, retries.props['type'], retries.props['min'], retries.props['step'], retries.props['value'], optionsOf(retries)]).toEqual(['input', 'number', 1, 1, '5', []])
    expect(findAll(editor(tree), n => n.type === 'option' && normText(n).startsWith('Inherit')).length).toBe(CLEARABLE.length)
    expect(findAll(editor(tree), n => n.type === 'select').map(h => [h.node.props['name'], h.node.props['value']])).toEqual([
      ['merge_policy', 'ask'], ['merge_method', 'rebase'], ['publish_policy', 'sometimes'], ['gate_verify_on_ci', ''],
      ['overlap_rebase_policy', ''], ['default_rigor', ''], ['design_provider', ''], ['design_approval', ''], ['o11y_check', 'off'], ['flag_audit', 'off'],
    ])
    for (const k of ['o11y_check', 'flag_audit']) expect([k, optionsOf(control(tree, k))]).toEqual([k, [['off', 'off'], ['on', 'on']]])
    expect(['o11y_check', 'flag_audit'].map(k => normText(get(editor(tree), n => n.type === 'label' && n.props['htmlFor'] === `fc2-pe-acme-api-${k}`)))).toEqual(['O11y Tracing', 'Feature Flags'])
    expect(normText(get(get(editor(tree), byAttr('data-field', 'publish_policy')), hasCls('fc2-err')))).toBe('Invalid value · using ask')
  })

  test('all six clearable fields send null on Inherit; mandatory fields send explicit values, never null', async () => {
    const stored = Object.fromEntries(CLEARABLE.map(k => [k, pf(DEFAULTS[k].effective, 'repo', 'x', DEFAULTS[k].inherited)]))
    const m = openEditor(() => ({ ok: true }))
    answer({ repos: ok({ ...REPOS, repos: [{ ...API, ...stored }, WEB] }) })
    for (const k of CLEARABLE) choose(m.render(), k, '')
    choose(m.render(), 'merge_policy', 'auto')
    choose(m.render(), 'publish_policy', 'ask')
    choose(m.render(), 'max_retries', '1')
    await submit(m)
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api', method: 'PATCH', body: {
      merge_policy: 'auto', merge_method: null, publish_policy: 'ask', max_retries: 1, gate_verify_on_ci: null,
      overlap_rebase_policy: null, default_rigor: null, design_provider: null, design_approval: null, confirmed: true,
    } }])
  })

  test('an emptied mandatory field blocks Save: no PATCH, the error names it, the editor and every edit stay', async () => {
    const m = openEditor(() => ({ ok: true }))
    for (const k of MANDATORY) choose(m.render(), k, '')
    choose(m.render(), 'default_rigor', 'high')
    const tree = await submit(m)
    expect([restLog(m), env.notifications]).toEqual([[], []])
    expect(normText(get(editor(tree), byAttr('role', 'alert')))).toBe('Merge policy is required. Publish policy is required. Max retries must be a positive integer. O11y Tracing is required. Feature Flags is required.')
    expect(dirtyFields(tree)).toEqual(['merge_policy', 'publish_policy', 'max_retries', 'default_rigor', 'o11y_check', 'flag_audit'])
  })

  test('clearing max_retries alongside a valid edit blocks Save until a whole number is typed, then PATCHes both', async () => {
    const m = openEditor(() => ({ ok: true }))
    choose(m.render(), 'merge_method', 'merge')
    choose(m.render(), 'max_retries', '')
    let tree = await submit(m)
    expect([restLog(m), env.notifications, m.client.invalidated]).toEqual([[], [], []])
    expect(normText(get(editor(tree), byAttr('role', 'alert')))).toBe('Max retries must be a positive integer.')
    expect(['merge_method', 'max_retries'].map(k => control(tree, k).props['value'])).toEqual(['merge', ''])
    expect(dirtyFields(tree)).toEqual(['merge_method', 'max_retries'])
    choose(m.render(), 'max_retries', '7')
    tree = await submit(m)
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api', method: 'PATCH', body: { merge_method: 'merge', max_retries: 7, confirmed: true } }])
    expect(find(tree, n => n.type === 'form')).toBeNull()
  })

  test('0, -1, 2.5 and abc for max_retries never PATCH; the edit stays as typed', async () => {
    const m = openEditor(() => ({ ok: true }))
    for (const bad of ['0', '-1', '2.5', 'abc', ' 3']) {
      choose(m.render(), 'max_retries', bad)
      const tree = await submit(m)
      expect([bad, normText(get(editor(tree), byAttr('role', 'alert'))), control(tree, 'max_retries').props['value']]).toEqual([bad, 'Max retries must be a positive integer.', bad])
    }
    expect(restLog(m)).toEqual([])
  })

  test('max_retries above Number.MAX_SAFE_INTEGER never PATCHes a rounded number; the edit stays as typed', async () => {
    const m = openEditor(() => ({ ok: true }))
    const range = `Max retries must be ${Number.MAX_SAFE_INTEGER} or less.`
    for (const bad of ['9007199254740992', '9007199254740993', '9999999999999999999999']) {
      choose(m.render(), 'max_retries', bad)
      const tree = await submit(m)
      expect([bad, normText(get(editor(tree), byAttr('role', 'alert'))), control(tree, 'max_retries').props['value'], dirtyFields(tree)]).toEqual([bad, range, bad, ['max_retries']])
    }
    expect(restLog(m)).toEqual([])
    choose(m.render(), 'max_retries', String(Number.MAX_SAFE_INTEGER))
    await submit(m)
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api', method: 'PATCH', body: { max_retries: Number.MAX_SAFE_INTEGER, confirmed: true } }])
  })

  test('editsBody only turns max_retries into a number JS represents exactly', async () => {
    const { editErrors, editsBody } = await import('../views/repos/RepoPolicyEditor')
    expect([editErrors({ max_retries: '9007199254740991' }), editsBody({ max_retries: '9007199254740991' })]).toEqual([[], { max_retries: 9007199254740991 }])
    for (const bad of ['9007199254740992', '9007199254740993', '9999999999999999999999']) {
      expect([editErrors({ max_retries: bad }), editsBody({ max_retries: bad })]).toEqual([[`Max retries must be ${Number.MAX_SAFE_INTEGER} or less.`], { max_retries: bad }])
    }
  })

  test('max_retries takes any typed whole number, not just presets: 7 PATCHes { max_retries: 7 }', async () => {
    const m = openEditor(() => ({ ok: true }))
    // A closed <select> of presets cannot reach 7 in a real browser; the control must be a typeable number input.
    expect([control(m.render(), 'max_retries').type, control(m.render(), 'max_retries').props['type']]).toEqual(['input', 'number'])
    choose(m.render(), 'max_retries', '7')
    const tree = m.render()
    expect([control(tree, 'max_retries').props['value'], dirtyFields(tree)]).toEqual(['7', ['max_retries']])
    await submit(m)
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api', method: 'PATCH', body: { max_retries: 7, confirmed: true } }])
  })

  test('only changed fields are PATCHed (Inherit is null, retries a number); dirty fields survive a background refresh', async () => {
    const m = openEditor(() => ({ ok: true }))
    choose(m.render(), 'merge_policy', 'auto')
    choose(m.render(), 'merge_method', '')
    choose(m.render(), 'max_retries', '8')
    choose(m.render(), 'default_rigor', 'high')
    choose(m.render(), 'default_rigor', '')
    let tree = m.render()
    expect(dirtyFields(tree)).toEqual(['merge_policy', 'merge_method', 'max_retries'])
    expect(normText(get(tree, byAttr('data-field', 'merge_policy')))).toContain('changed')
    // A background refresh moves untouched fields and never the user's edits.
    answer({ repos: ok({ ...REPOS, repos: [{ ...API, merge_policy: pf('ask', 'repo', 'ask'), design_approval: pf('auto', 'repo', 'auto') }, WEB] }) })
    tree = m.render()
    expect(['merge_policy', 'merge_method', 'design_approval'].map(k => control(tree, k).props['value'])).toEqual(['auto', '', 'auto'])
    tree = await submit(m)
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api', method: 'PATCH', body: { merge_policy: 'auto', merge_method: null, max_retries: 8, confirmed: true } }])
    expect([m.client.invalidated, env.notifications]).toEqual([['factonio/v2/repos'], [{ kind: 'success', message: 'Saved policy for acme/api' }]])
    expect(find(tree, n => n.type === 'form')).toBeNull()
  })

  test('an opt-in toggle PATCHes only itself plus confirmed; a 422 detail shows inline and the draft stays', async () => {
    let reject = true
    const m = openEditor(() => (reject ? Promise.reject({ status: 422, body: { detail: "o11y_check must be one of off, on; got 'on'" } }) : { ok: true }))
    choose(m.render(), 'o11y_check', 'on')
    let tree = await submit(m)
    expect(restLog(m)).toEqual([{ path: '/repos/acme-api', method: 'PATCH', body: { o11y_check: 'on', confirmed: true } }])
    expect(normText(get(editor(tree), byAttr('role', 'alert')))).toBe("o11y_check must be one of off, on; got 'on'")
    expect([control(tree, 'o11y_check').props['value'], dirtyFields(tree), env.notifications]).toEqual(['on', ['o11y_check'], []])
    reject = false
    tree = await submit(m)
    expect(restLog(m).map(r => r.body)).toEqual([{ o11y_check: 'on', confirmed: true }, { o11y_check: 'on', confirmed: true }])
    expect(find(tree, n => n.type === 'form')).toBeNull()
  })

  test('server validation text shows inline on save and the edits stay', async () => {
    const m = openEditor(() => Promise.reject({ status: 422, body: { detail: 'merge_policy must be one of: auto, ask.' } }))
    choose(m.render(), 'merge_policy', 'auto')
    const tree = await submit(m)
    expect(normText(get(editor(tree), byAttr('role', 'alert')))).toBe('merge_policy must be one of: auto, ask.')
    expect(control(tree, 'merge_policy').props['value']).toBe('auto')
    expect(env.notifications).toEqual([])
  })

  test('Escape / Close with unsaved edits asks "Discard N unsaved changes?"; Keep editing keeps them, Discard closes', () => {
    const m = openEditor()
    choose(m.render(), 'merge_policy', 'auto')
    choose(m.render(), 'design_provider', 'off')
    keydown(editor(m.render()), 'Escape')
    let tree = m.render()
    const guard = get(tree, byAttr('role', 'alertdialog'))
    expect(normText(guard)).toBe('Discard 2 unsaved changes? Keep editing Discard')
    click(tree, btn(tree, 'keep-editing'))
    tree = m.render()
    expect([find(tree, byAttr('role', 'alertdialog')), dirtyFields(tree)]).toEqual([null, ['merge_policy', 'design_provider']])
    click(tree, btn(tree, 'close-editor'))
    tree = m.render()
    click(tree, btn(tree, 'discard'))
    tree = m.render()
    expect(find(tree, n => n.type === 'form')).toBeNull()
    expect(m.rests).toEqual([])
    // Without edits, Escape closes at once.
    click(tree, get(card(tree, 'acme-api'), byAttr('data-action', 'edit-policy')))
    keydown(editor(m.render()), 'Escape')
    expect(find(m.render(), n => n.type === 'form')).toBeNull()
  })

  test('two open editors share no ids; every label targets a control in its own form', () => {
    const m = openEditor()
    let tree = m.render()
    click(tree, get(card(tree, 'grp-web'), byAttr('data-action', 'edit-policy')))
    tree = m.render()
    const forms = findAll(tree, n => n.type === 'form')
    expect(forms.map(f => f.node.props['data-editor'])).toEqual(['acme-api', 'grp-web'])
    const ids = findAll(tree, n => typeof n.props['id'] === 'string').map(h => String(h.node.props['id']))
    expect(ids.filter((id, i) => ids.indexOf(id) !== i)).toEqual([])
    for (const f of forms) {
      const own = findAll(f.node, n => n.type === 'select' || n.type === 'input').map(h => h.node.props['id'])
      const fors = findAll(f.node, n => n.type === 'label').map(h => h.node.props['htmlFor'])
      expect([f.node.props['data-editor'], fors.length, fors]).toEqual([f.node.props['data-editor'], 11, own])
    }
  })
})

// --- Factory policy & Doctor -----------------------------------------------------------------------------

describe('Factory policy & Doctor (GET /v2/policy)', () => {
  test('section switch writes the route; ?section=policy renders the read-only policy', () => {
    answer()
    const m = mountRepos()
    const tree = m.tree()
    click(tree, get(tree, n => n.type === 'button' && n.props['data-value'] === 'policy'))
    expect(env.navigations).toEqual(['/factonio?tab=settings&section=policy'])
    expect(get(m.render(), hasCls('fc2-repos-tab')).props['data-section']).toBe('policy')
    expect(findAll(mountRepos('&section=policy').tree(), n => n.type === 'select')).toEqual([])
  })

  test('defaults with sources, phase models, Verification Panel, watchdog and the precedence line', () => {
    answer()
    const tree = mountRepos('&section=policy').tree()
    const sec = (id: string) => get(tree, byAttr('data-section', id))
    const defaults = Object.fromEntries(findAll(sec('fc2-pg-h'), hasCls('fc2-pol-item')).map(h => [h.node.props['data-field'], normText(get(h.node, n => n.type === 'dd'))]))
    expect([defaults['merge_policy'], defaults['merge_method'], defaults['max_retries']]).toEqual(['ask set globally', 'Invalid value · using —', '3 built-in default'])
    const pm = sec('fc2-pm-h')
    expect(findAll(get(pm, n => n.type === 'thead'), n => n.type === 'th').map(h => normText(h.node))).toEqual(['Phase', 'Model', 'Effort', 'Vendor', 'Short name'])
    expect(findAll(get(pm, n => n.type === 'tbody'), n => n.type === 'tr').map(h => normText(h.node))).toEqual([
      'build anthropic/claude-x — anthropic claude-x', 'design anthropic/claude-x xhigh anthropic claude-x', 'verify anthropic/claude-x Invalid anthropic claude-x',
    ])
    expect(normText(sec('fc2-pv-h'))).toBe('Verification Panel Needs attention The panel collapses to one vendor. Ignored 1 malformed entry. openai/gpt-5 openai · gpt-5 openai/o3 openai · o3 · effort high')
    expect(findAll(pm, n => ['select', 'input', 'textarea', 'button'].includes(String(n.type)))).toEqual([])
    expect(normText(sec('fc2-pw-h'))).toBe('Watchdog Check interval 5 minutes Stale heartbeat 30 minutes First progress within 1 minute')
    expect(normText(get(tree, hasCls('fc2-policy-lead')))).toBe('Read-only here. Precedence: Repository → Factory policy → Built-in default. Edit in Agent settings')
  })

  test('Doctor: failing names first, the warnings count, healthy checks folded, Re-check refetches', () => {
    answer()
    const m = mountRepos('&section=policy')
    let tree = m.tree()
    const doc = (t: unknown) => get(t, byAttr('data-section', 'fc2-doctor-h'))
    expect(normText(get(doc(tree), hasCls('fc2-doc-tally')))).toBe('1 failing 2 warnings')
    expect(normText(get(doc(tree), byAttr('aria-label', 'Failing checks')))).toBe('gh auth')
    expect(normText(doc(tree))).not.toContain('kanban')
    click(tree, get(doc(tree), hasCls('fc2-disc-btn')))
    tree = m.render()
    expect(findAll(doc(tree), byAttr('data-ok', 'true')).map(h => normText(h.node))).toEqual(['kanban', 'trail'])
    click(tree, btn(tree, 'recheck-doctor'))
    expect(m.client.invalidated).toEqual(['factonio/v2/policy'])
    expect(m.rests).toEqual([])
  })

  test('"Edit in Agent settings" opens the host Agent model editor, not the Plugins card that links back here', () => {
    answer()
    const tree = mountRepos('&section=policy').tree()
    const link = btn(tree, 'open-agent-settings')
    expect([link.type, link.props['href']]).toEqual(['a', '/settings?tab=config:model&aux=factonio_define'])
    const r = click(tree, link)
    expect([r.prevented, env.navigations]).toEqual([true, ['/settings?tab=config:model&aux=factonio_define']])
    expect(env.navigations).not.toContain('/settings?tab=plugins&plugin=factonio')
  })

  const traceSection = (telemetry?: TelemetryPolicyV2) => {
    const { telemetry: _omitted, ...legacy } = POLICY
    answer({ policy: ok(telemetry === undefined ? legacy : { ...POLICY, telemetry }) })
    const tree = mountRepos('&section=policy').tree()
    return { tree, sec: find(tree, byAttr('data-section', 'fc2-pt-h'))?.node ?? null }
  }
  const traceRows = (sec: HostNode | null) => {
    const kv = get(must(sec), hasCls('fc2-kv'))
    const terms = findAll(kv, n => n.type === 'dt').map(h => normText(h.node))
    const values = findAll(kv, n => n.type === 'dd').map(h => normText(h.node))
    return Object.fromEntries(terms.map((t, i) => [t, values[i]]))
  }

  test('Trace export (OTLP) defaults to off: no endpoint, no sinks, the header env note and the telemetry command', () => {
    const { sec } = traceSection(TELEMETRY_OFF)
    expect(normText(get(must(sec), n => n.type === 'h3'))).toBe('Trace export (OTLP)')
    expect(traceRows(sec)).toEqual({
      'Export mode': 'off built-in default', 'Collector endpoint': 'Not set', 'Trace file': 'Default location',
      'Active sinks': 'None', 'Auth headers': '0 headers configured',
    })
    expect(normText(get(must(sec), byAttr('data-note', 'headers')))).toBe('Read-only here. Auth headers come only from OTEL_EXPORTER_OTLP_TRACES_HEADERS / OTEL_EXPORTER_OTLP_HEADERS; their values are never shown.')
    expect(normText(get(must(sec), hasCls('fc2-cmd')))).toBe('hermes factonio telemetry Copy')
    expect(findAll(must(sec), byAttr('data-tone', 'warn'))).toEqual([])
  })

  test('Trace export (OTLP) configured as both: the served endpoint, traces URL, sinks and header count', () => {
    const { sec } = traceSection({
      ...TELEMETRY_OFF, otlp_export: { value: 'both', inherited: 'off', effective: 'both', source: 'global' },
      otlp_endpoint: { value: 'https://otel.example.com:4318', effective: 'https://otel.example.com:4318/v1/traces', source: 'global' },
      file_sink: 'custom', sinks: ['file', 'http'], auth_headers_configured: 1,
    })
    expect(traceRows(sec)).toEqual({
      'Export mode': 'both set globally', 'Collector endpoint': 'https://otel.example.com:4318', 'Traces URL': 'https://otel.example.com:4318/v1/traces',
      'Trace file': 'Custom path', 'Active sinks': 'file + http', 'Auth headers': '1 header configured',
    })
  })

  test('Trace export (OTLP) invalid values show the served warnings and fail-closed badges', () => {
    const warnings = ['otlp_export is invalid; trace export is off', 'otlp_endpoint is invalid; HTTP trace export is disabled']
    const { sec } = traceSection({
      ...TELEMETRY_OFF, otlp_export: { value: null, inherited: 'off', effective: 'off', source: 'invalid' },
      otlp_endpoint: { value: null, effective: null, source: 'invalid' }, file_sink: 'invalid', warnings,
    })
    expect(traceRows(sec)).toEqual({
      'Export mode': 'Invalid value · using off', 'Collector endpoint': 'Invalid value · HTTP export disabled',
      'Trace file': 'Invalid path · file export disabled', 'Active sinks': 'None', 'Auth headers': '0 headers configured',
    })
    expect(findAll(must(sec), hasCls('fc2-note')).map(h => normText(h.node))).toEqual(warnings)
  })

  test('Trace export (OTLP) is read-only: no form controls, only the Copy button', () => {
    const { sec } = traceSection({ ...TELEMETRY_OFF, sinks: ['file'] })
    expect(findAll(must(sec), n => ['select', 'input', 'textarea', 'form'].includes(String(n.type)))).toEqual([])
    expect(findAll(must(sec), n => n.type === 'button').map(h => h.node.props['data-action'])).toEqual(['copy'])
  })

  test('an older backend without telemetry hides Trace export (OTLP) and renders the rest', () => {
    const { tree, sec } = traceSection()
    expect(sec).toBeNull()
    expect(['fc2-pg-h', 'fc2-pw-h', 'fc2-doctor-h'].map(id => find(tree, byAttr('data-section', id)) !== null)).toEqual([true, true, true])
    expect(find(tree, byAttr('data-state', 'error'))).toBeNull()
  })

  test('an older backend without reasoning effort fields renders — for every Effort cell and the bare panel help', () => {
    const legacyModels = Object.fromEntries(Object.entries(POLICY.phase_models).map(([k, { reasoning_effort: _e, reasoning_effort_source: _s, ...m }]) => [k, m]))
    const legacyMembers = POLICY.verify_panel.members.map(({ reasoning_effort: _e, ...m }) => m)
    answer({ policy: ok({ ...POLICY, phase_models: legacyModels, verify_panel: { ...POLICY.verify_panel, members: legacyMembers } }) })
    const tree = mountRepos('&section=policy').tree()
    const rows = findAll(get(get(tree, byAttr('data-section', 'fc2-pm-h')), n => n.type === 'tbody'), n => n.type === 'tr')
    expect(rows.map(h => normText(findAll(h.node, n => n.type === 'td')[1]?.node))).toEqual(['—', '—', '—'])
    expect(findAll(get(tree, hasCls('fc2-vp-members')), hasCls('fc2-help')).map(h => normText(h.node))).toEqual(['openai · gpt-5', 'openai · o3'])
    expect(find(tree, byAttr('data-state', 'error'))).toBeNull()
  })

  test('an older backend without v2_policy shows the per-surface notice', () => {
    answer({}, ['v2_repos'])
    expect(normText(get(mountRepos('&section=policy').tree(), byAttr('data-state', 'unsupported')))).toContain('Factory policy & Doctor needs a newer Factonio backend.')
  })
})

// --- Settings → Plugins → Factonio ---------------------------------------------------------------------

// --- shared resources (GET /v2/policy resources, PUT /v2/resources, the Resources tab) ------------------------

const NAME_HINT = 'Letters, digits and _, starting with a letter. Names may not differ only by case.'
const SLOT_HINT = 'Slot names are unique and contain no spaces or commas.'
const RESOURCES: PolicyResponse['resources'] = { tab: false, name_hint: NAME_HINT, slot_hint: SLOT_HINT, error: null, items: [
  { name: 'browser', slots: ['0'], in_use: 1, queued: 2, busy: ['0'] },
  { name: 'port', slots: ['10001', '10002'], in_use: 0, queued: 0, busy: [] },
  { name: 'display', slots: [':1', ':2'], in_use: 0, queued: 0, busy: [] },
] }

function openResources(rest?: RestHandler, resources: PolicyResponse['resources'] = RESOURCES) {
  answer({ policy: ok({ ...POLICY, resources }) })
  return mountRepos('&section=policy', rest)
}
const resSection = (tree: unknown) => get(tree, byAttr('data-section', 'fc2-pr-h'))
const resForm = (tree: unknown) => get(tree, byAttr('data-resources-editor', 'true'), 'resources form')
const resInput = (tree: unknown, name: string) => get(resForm(tree), n => n.type === 'input' && n.props['name'] === name, name)
const chips = (tree: unknown) => findAll(get(resForm(tree), hasCls('fc2-res-chips')), n => hasCls('fc2-chip')(n) || hasCls('fc2-res-gap')(n)).map(h => normText(h.node))
const named = (tree: unknown) => findAll(resForm(tree), n => n.type === 'input' && String(n.props['name']).startsWith('slot-')).map(h => h.node.props['value'])
const pressedNaming = (tree: unknown) => get(resForm(tree), n => n.props['data-value'] !== undefined && n.props['aria-pressed'] === 'true').props['data-value']
const saveBtn = (tree: unknown) => get(resForm(tree), byAttr('data-action', 'save-resources'))
const barHint = (tree: unknown) => normText(get(get(resForm(tree), hasCls('fc2-res-formbar')), hasCls('fc2-res-grow')))
function type(tree: unknown, name: string, value: string): void {
  (resInput(tree, name).props['onChange'] as (e: { target: { value: string } }) => void)({ target: { value } })
}
function press(m: { render: () => unknown }, action: string): unknown {
  const tree = m.render()
  click(tree, get(tree, byAttr('data-action', action), action))
  return m.render()
}
function edit(m: { render: () => unknown }, name: string): unknown {
  const tree = m.render()
  click(tree, get(tree, byAttr('aria-label', `Edit ${name}`)))
  return m.render()
}
function naming(m: { render: () => unknown }, value: string): unknown {
  const tree = m.render()
  click(tree, get(resForm(tree), n => n.props['data-value'] === value, value))
  return m.render()
}
async function settle(m: { render: () => unknown }): Promise<unknown> {
  await tick()
  await tick()
  return m.render()
}
async function saveResources(m: { render: () => unknown }): Promise<unknown> {
  ;(resForm(m.render()).props['onSubmit'] as (e: unknown) => void)(makeEvent())
  return settle(m)
}
const saved = { ok: true, resources: RESOURCES, stopping: 0 }

describe('Shared resources (owner capacity)', () => {
  test('lists each resource with its slot names and live use under one line of help; no form until Add or Edit', () => {
    const tree = openResources().tree()
    expect(findAll(resSection(tree), hasCls('fc2-res-row')).map(h => normText(h.node))).toEqual([
      'browser 0 1 of 1 in use · 2 waiting Edit', 'port 10001 10002 0 of 2 in use Edit', 'display :1 :2 0 of 2 in use Edit',
    ])
    expect(normText(get(resSection(tree), hasCls('fc2-help')))).toBe('Hooks that claim a resource take turns for its slots across every Workstream on this host. Only the host owner can change them.')
    expect(find(tree, byAttr('data-resources-editor', 'true'))).toBeNull()
  })

  test('no resources, an invalid setting, and an older backend without resources', () => {
    expect(normText(resSection(openResources(undefined, { ...RESOURCES, items: [] }).tree()))).toContain('No shared resources are configured.')
    const broken = resSection(openResources(undefined, { ...RESOURCES, items: [], error: 'settings.resources.browser must be a positive integer' }).tree())
    expect(normText(get(broken, hasCls('fc2-note')))).toBe('settings.resources.browser must be a positive integer')
    const { resources: _r, ...older } = POLICY
    answer({ policy: ok(older) })
    expect(find(mountRepos('&section=policy').tree(), byAttr('data-section', 'fc2-pr-h'))).toBeNull()
  })

  test('Create numbers slots from a start number, says what is missing, and PUTs the whole set with the new resource', async () => {
    const m = openResources(() => saved)
    let tree = press(m, 'add-resource')
    expect(normText(get(resForm(tree), n => n.type === 'h4'))).toBe('New resource')
    expect(normText(get(resForm(tree), byAttr('id', 'fc2-res-name-hint')))).toBe(NAME_HINT)
    expect([pressedNaming(tree), chips(tree), saveBtn(tree).props['disabled'], barHint(tree)]).toEqual(['numbered', ['0'], true, 'Name the resource to continue.'])
    expect(find(resForm(tree), n => n.type === 'code' && normText(n) === 'FACTONIO_RESOURCE_DB')).toBeNull()
    type(tree, 'name', 'db')
    press(m, 'more-slots')
    tree = press(m, 'more-slots')
    expect(chips(tree)).toEqual(['0', '1', '2'])
    type(tree, 'start', '')
    tree = m.render()
    expect([chips(tree), saveBtn(tree).props['disabled'], barHint(tree)]).toEqual([['—', '—', '—'], true, 'Numbering starts from a whole number.'])
    type(tree, 'start', '10001')
    tree = m.render()
    expect([chips(tree), barHint(tree)]).toEqual([['10001', '10002', '10003'], ''])
    expect(normText(findAll(resForm(tree), hasCls('fc2-help')).map(h => h.node).find(n => normText(n).startsWith('Each hook')))).toBe('Each hook that claims db gets FACTONIO_RESOURCE_DB set to the slot it holds, for example 10001 .')
    tree = await saveResources(m)
    expect(restLog(m)).toEqual([{ path: '/v2/resources', method: 'PUT', body: {
      resources: { browser: ['0'], port: ['10001', '10002'], display: [':1', ':2'], db: ['10001', '10002', '10003'] }, confirmed: true } }])
    expect(m.client.invalidated).toEqual(['factonio/v2/policy', 'factonio/v2/resources'])
    expect(env.notifications).toEqual([{ kind: 'success', message: 'Saved db' }])
    expect(find(tree, byAttr('data-resources-editor', 'true'))).toBeNull()
  })

  test('Edit shows live use and reopens numbered or named; Save PUTs the set, and Remove asks first', async () => {
    const m = openResources(() => saved)
    let tree = edit(m, 'browser')
    expect([pressedNaming(tree), normText(get(resForm(tree), n => n.type === 'h4'))]).toEqual(['numbered', 'Edit browser · 1 of 1 in use · 2 waiting'])
    expect(pressedNaming(edit(m, 'display'))).toBe('named')
    tree = edit(m, 'port')
    expect([pressedNaming(tree), resInput(tree, 'start').props['value'], chips(tree), normText(saveBtn(tree))]).toEqual(['numbered', '10001', ['10001', '10002'], 'Save'])
    tree = press(m, 'fewer-slots')
    expect(get(resForm(tree), byAttr('data-action', 'fewer-slots')).props['disabled']).toBe(true)
    await saveResources(m)
    edit(m, 'browser')
    tree = press(m, 'remove-resource')
    expect(normText(get(resForm(tree), byAttr('aria-label', 'Confirm removal')))).toBe('Remove browser? 1 in use and 2 waiting. Hooks that claim it will wait until it is added back. Keep Remove when it finishes Remove and requeue it')
    tree = press(m, 'keep-resource')
    expect(find(resForm(tree), byAttr('aria-label', 'Confirm removal'))).toBeNull()
    press(m, 'remove-resource')
    press(m, 'confirm-remove')
    await settle(m)
    expect(restLog(m).map(r => r.body)).toEqual([
      { resources: { browser: ['0'], display: [':1', ':2'], port: ['10001'] }, confirmed: true },
      { resources: { port: ['10001', '10002'], display: [':1', ':2'] }, confirmed: true },
    ])
    expect(env.notifications).toEqual([{ kind: 'success', message: 'Saved port' }, { kind: 'success', message: 'Removed browser' }])
  })

  test('named slots start blank with their numbers shown in them; a blank saves as its number, and typed names survive a smaller count', async () => {
    const m = openResources(() => saved)
    const holders = (tree: unknown) => findAll(resForm(tree), n => n.type === 'input' && String(n.props['name']).startsWith('slot-')).map(h => h.node.props['placeholder'])
    let tree = press(m, 'add-resource')
    type(tree, 'name', 'gpu')
    press(m, 'more-slots')
    press(m, 'more-slots')
    type(m.render(), 'start', '10001')
    tree = naming(m, 'named')
    expect([named(tree), holders(tree), saveBtn(tree).props['disabled']]).toEqual([['', '', ''], ['10001', '10002', '10003'], false])
    expect(normText(findAll(resForm(tree), hasCls('fc2-help')).map(h => h.node).find(n => normText(n).startsWith('A blank slot')))).toBe(`A blank slot takes the number shown in it. ${SLOT_HINT}`)
    tree = press(m, 'more-slots')
    expect(holders(tree)).toEqual(['10001', '10002', '10003', '10004'])
    type(tree, 'slot-0', '9007199254740993')
    type(m.render(), 'slot-2', 'keep')
    tree = m.render()
    expect(holders(tree)).toEqual(['9007199254740993', '9007199254740994', '9007199254740995', '9007199254740996'])
    press(m, 'fewer-slots')
    press(m, 'fewer-slots')
    tree = press(m, 'more-slots')
    expect(named(tree)).toEqual(['9007199254740993', '', 'keep'])
    type(tree, 'slot-0', 'a')
    tree = await saveResources(m)
    expect(restLog(m).map(r => r.body)).toEqual([{ resources: { browser: ['0'], port: ['10001', '10002'], display: [':1', ':2'], gpu: ['a', '10002', 'keep'] }, confirmed: true }])
  })

  test('a taken name errors under Name and clears on the next edit; a server reason shows at the foot of the form', async () => {
    const m = openResources(() => Promise.reject({ status: 422, body: { detail: { code: 'invalid_request', message: "settings.resources: resource name must match [a-z][a-z0-9_]*; got 'IP Port'" } } }))
    let tree = press(m, 'add-resource')
    type(tree, 'name', 'browser')
    tree = await saveResources(m)
    expect(restLog(m)).toEqual([])
    expect([normText(get(resForm(tree), byAttr('id', 'fc2-res-name-err'))), resInput(tree, 'name').props['aria-invalid']]).toEqual(['Another resource is named browser.', 'true'])
    type(tree, 'name', 'IP Port')
    tree = m.render()
    expect([find(resForm(tree), byAttr('id', 'fc2-res-name-err')), resInput(tree, 'name').props['aria-invalid']]).toEqual([null, undefined])
    tree = await saveResources(m)
    const alerts = findAll(resForm(tree), byAttr('role', 'alert')).map(h => normText(h.node))
    expect(alerts).toEqual(["settings.resources: resource name must match [a-z][a-z0-9_]*; got 'IP Port'"])
    expect([resInput(tree, 'name').props['value'], env.notifications]).toEqual(['IP Port', []])
  })

  test('shrinking below the slots in use asks whether their hooks finish first or stop now', async () => {
    const busy = { ...RESOURCES, items: [{ name: 'port', slots: ['10001', '10002', '10003'], in_use: 2, queued: 0, busy: ['10001', '10003'] }] }
    const m = openResources(() => ({ ok: true, resources: busy, stopping: 1 }), busy)
    let tree = edit(m, 'port')
    expect(find(resForm(tree), byAttr('data-removed-busy', '10003'))).toBeNull()
    tree = press(m, 'fewer-slots')
    const box = get(resForm(tree), byAttr('data-removed-busy', '10003'))
    expect(normText(box)).toBe('A hook is using a slot this change removes (10003) Let it finish It keeps its slot until its hook ends. Meanwhile at most 2 slots are in use. Stop it now Its hook goes back in the queue at the front and runs again from the start.')
    const radios = () => findAll(get(resForm(m.render()), byAttr('data-removed-busy', '10003')), n => n.type === 'input').map(h => h.node)
    expect(radios().map(r => r.props['checked'])).toEqual([true, false])
    ;(must(radios()[1], 'stop radio').props['onChange'] as () => void)()
    expect(radios().map(r => r.props['checked'])).toEqual([false, true])
    await saveResources(m)
    expect(restLog(m).map(r => r.body)).toEqual([{ resources: { port: ['10001', '10002'] }, stop: true, confirmed: true }])
    expect(env.notifications).toEqual([{ kind: 'success', message: 'Saved port; stopping 1 hook' }])
    tree = openResources(undefined, { ...busy, items: [{ name: 'port', slots: ['10001'], in_use: 2, queued: 0, busy: ['10001', '10003'] }] }).tree()
    expect(normText(get(resSection(tree), byAttr('data-resource', 'port')))).toContain('2 of 1 in use · 1 removed slot finishing')
  })

  test('removing a resource in use can stop its hooks', async () => {
    const m = openResources(() => saved)
    edit(m, 'browser')
    press(m, 'remove-resource')
    press(m, 'confirm-remove-stop')
    await settle(m)
    expect(restLog(m).map(r => r.body)).toEqual([{ resources: { port: ['10001', '10002'], display: [':1', ':2'] }, stop: true, confirmed: true }])
    edit(m, 'port')
    const tree = press(m, 'remove-resource')
    expect(normText(get(resForm(tree), byAttr('aria-label', 'Confirm removal')))).toBe('Remove port? Hooks that claim it will wait until it is added back. Keep Remove')
  })

  test('a long numbered run collapses to its first slots and the last, in the rows and the form; named slots never do', () => {
    const many = Array.from({ length: 40 }, (_, i) => String(10001 + i))
    const names = Array.from({ length: 8 }, (_, i) => `:${i + 1}`)
    const m = openResources(undefined, { ...RESOURCES, items: [{ name: 'port', slots: many, in_use: 0, queued: 0, busy: [] }, { name: 'display', slots: names, in_use: 0, queued: 0, busy: [] }] })
    const rowChips = (name: string) => findAll(get(m.render(), byAttr('data-resource', name)), n => hasCls('fc2-chip')(n) || hasCls('fc2-res-gap')(n)).map(h => normText(h.node))
    expect(rowChips('port')).toEqual(['10001', '10002', '10003', '… 36 more …', '10040'])
    expect(rowChips('display')).toEqual(names)
    expect(chips(edit(m, 'port'))).toEqual(['10001', '10002', '10003', '… 36 more …', '10040'])
    press(m, 'fewer-slots')
    expect(chips(m.render()).length).toBe(5)
    for (let i = 0; i < 33; i++) press(m, 'fewer-slots')
    expect(chips(m.render())).toEqual(['10001', '10002', '10003', '10004', '10005', '10006'])
  })

  test('Cancel and Escape drop the form', () => {
    const m = openResources()
    let tree = edit(m, 'browser')
    type(tree, 'name', 'gpu')
    press(m, 'cancel-resources')
    expect(find(m.render(), byAttr('data-resources-editor', 'true'))).toBeNull()
    tree = edit(m, 'browser')
    expect(resInput(tree, 'name').props['value']).toBe('browser')
    const ev = makeEvent('Escape')
    ;(resForm(tree).props['onKeyDown'] as (e: unknown) => void)(ev)
    expect([find(m.render(), byAttr('data-resources-editor', 'true')), ev.prevented]).toEqual([null, true])
  })

  test('the owner switch PUTs only the Resources tab flag; an open link shows while it is on', async () => {
    const m = openResources(() => saved)
    const toggle = (tree: unknown) => get(resSection(tree), n => n.props['role'] === 'switch')
    let tree = m.render()
    expect([toggle(tree).props['checked'], find(resSection(tree), n => n.type === 'a')]).toEqual([false, null])
    ;(toggle(tree).props['onChange'] as () => void)()
    await settle(m)
    expect(restLog(m)).toEqual([{ path: '/v2/resources', method: 'PUT', body: { tab: true, confirmed: true } }])
    expect(env.notifications).toEqual([{ kind: 'success', message: 'Resources tab shown' }])
    tree = openResources(undefined, { ...RESOURCES, tab: true }).tree()
    expect([toggle(tree).props['checked'], get(resSection(tree), n => n.type === 'a').props['href']]).toEqual([true, '/factonio?tab=resources'])
  })
})

describe('Resources tab (GET /v2/resources)', () => {
  const now = Date.now() / 1000
  const user = (card_id: string | null, title: string, workstream: string, minutes: number) => ({ card_id, title, workstream, hook: 'e2e', repo: 'acme/web', since: now - minutes * 60 })
  const BOARD = { tab: true, error: null, items: [
    { name: 'browser', slots: [{ label: '0', holder: user('t_1', 'Build: checkout', 'checkout', 3) }], queue: [{ ...user('t_2', '', '', 1), needed: 1 }, { ...user(null, '', '', 0), needed: 2 }], retiring: [{ label: '1', holder: user('t_3', 'Verify: search', 'search', 9) }] },
    { name: 'port', slots: [{ label: '10001', holder: null }], retiring: [], queue: [] },
  ] }
  function openTab(board: unknown) {
    answer({ resources: ok(board) })
    const m = mountArea('page')
    setLocation('#/factonio?tab=resources')
    return { ...m, tree: () => { m.render(); return m.render() } }
  }
  const tabs = (tree: unknown) => findAll(tree, n => n.props['role'] === 'tab').map(h => h.node.props['data-tab'])

  test('stays hidden (and the route falls back) until the owner turns it on', () => {
    const tree = openTab({ ...BOARD, tab: false }).tree()
    expect(tabs(tree)).toEqual(['work', 'ledger', 'insights', 'settings'])
    expect(find(tree, byAttr('data-resource-detail', 'browser'))).toBeNull()
  })

  test('shows who holds each slot and the FIFO queue, linked to the Workstream', () => {
    const m = openTab(BOARD)
    let tree = m.tree()
    expect(tabs(tree)).toEqual(['work', 'ledger', 'insights', 'resources', 'settings'])
    expect(findAll(tree, n => n.props['role'] === 'option').map(h => normText(h.node))).toEqual(['browser 1/1 in use · 2 waiting', 'port 0/1 in use'])
    const detail = get(tree, byAttr('data-resource-detail', 'browser'))
    expect(normText(get(detail, hasCls('fc2-res-slot')))).toBe('0 Build: checkout acme/web · hook e2e · 3m ago')
    expect(get(detail, n => n.type === 'a').props['href']).toBe('/factonio?tab=work&ws=checkout')
    expect(findAll(get(detail, n => n.type === 'ol'), n => n.type === 'li').map(h => normText(h.node))).toEqual([
      't_2 acme/web · hook e2e · 1m ago', 'A hook run outside a Card acme/web · hook e2e · just now needs 2 slots',
    ])
    expect(findAll(get(detail, byAttr('aria-label', 'browser removed slots')), n => n.type === 'li').map(h => normText(h.node))).toEqual(['1 Verify: search acme/web · hook e2e · 9m ago'])
    click(tree, get(tree, byAttr('data-resource', 'port')))
    tree = m.tree()
    expect(normText(get(get(tree, byAttr('data-resource-detail', 'port')), hasCls('fc2-res-slot')))).toBe('10001 Free')
  })

  test('reloads when the tab opens and polls every 3 s while it is open', () => {
    openTab(BOARD).tree()
    expect(env.client.invalidated).toEqual(['factonio/v2/resources'])
    expect(env.queries.filter(q => q.key.join('/') === 'factonio/v2/resources').map(q => q.interval)).toContain(3000)
  })

  test('no resources points to Settings', () => {
    expect(normText(get(openTab({ tab: true, error: null, items: [] }).tree(), hasCls('fc2-res-board')))).toContain('No shared resources are configured. Add one in Settings')
  })
})

describe('Settings → Plugins → Factonio', () => {
  test('renders Factory policy & Doctor itself, with a Repositories ↗ link to the page Settings tab', () => {
    answer()
    const m = mountArea('settings')
    const tree = m.render()
    expect(find(tree, n => normText(n) === 'Factonio is configured in one place')).toBeNull()
    const nav = get(tree, hasCls('fc2-repos-nav'))
    expect(normText(get(nav, n => n.type === 'h2'))).toBe('Factory policy & Doctor')
    const link = get(nav, n => n.type === 'a')
    expect([normText(link), link.props['href']]).toEqual(['Repositories \u2197', '/factonio?tab=settings'])
    const r = click(tree, link)
    expect([r.prevented, env.navigations]).toEqual([true, ['/factonio?tab=settings']])
    // The same cards as the page tab, from GET /v2/policy only.
    expect(findAll(tree, n => n.type === 'section' && hasCls('fc2-card')(n)).map(h => h.node.props['data-section']))
      .toEqual(['fc2-pg-h', 'fc2-pm-h', 'fc2-pv-h', 'fc2-pw-h', 'fc2-pt-h', 'fc2-pr-h', 'fc2-doctor-h'])
    expect(normText(get(tree, hasCls('fc2-policy-lead')))).toBe('Read-only here. Precedence: Repository → Factory policy → Built-in default. Edit in Agent settings')
    expect(new Set(env.queries.filter(q => q.key[1] === 'v2').map(q => String(q.key[2])))).toEqual(new Set(['status', 'policy']))
    expect([m.rests, find(tree, n => n.type === 'select')]).toEqual([[], null])
  })

  test('an older backend without v2_policy shows the per-surface notice and keeps the Repositories link', () => {
    answer({}, ['v2_repos'])
    const tree = mountArea('settings').render()
    expect(normText(get(tree, byAttr('data-state', 'unsupported')))).toContain('Factory policy & Doctor needs a newer Factonio backend.')
    expect(get(get(tree, hasCls('fc2-repos-nav')), n => n.type === 'a').props['href']).toBe('/factonio?tab=settings')
  })
})
