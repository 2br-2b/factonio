// The rail unit header and copy (sidebar clarity pass 3): line 2 on every unit (spine, served badge word, `#N ↗` to the
// forge, the served merge date), the Needs you card's served reason beside its action, the renamed dashboard links and
// neutral link / timer colours; and pass 4's level shapes (workstream rule and status row, unit cards, stage trays). No JSX: views load after ./harness mocks the jsx-runtime.
import { afterEach, describe, expect, test } from 'bun:test'
import type { QueryKey, UseQueryOptions } from '@hermes/plugin-sdk'
import type { Mounted, QueryResult } from './harness'
import { byAttr, env, find, findAll, fire, get, hasCls, makeStorage, mountArea, must, normText, tick } from './harness'

const { STYLES } = await import('../styles/styles')

type Rec = Record<string, unknown>

const S = 'sess_head'
const CAPS = ['v2_inbox', 'v2_workstreams', 'v2_interventions']
const TAXONOMY = { version: '1', decision_types: [], categories: [], phases: [], workstream_statuses: [], inbox_kinds: [], card_phases: [], results: [],
  stages: [{ code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }],
  intervention_types: [{ code: 'decision', label: 'Decision' }] }
const change = (id: number | string, url: string | null, state: string, mergedMs: number | null = null) => ({ forge: typeof id === 'number' ? 'github' : 'local', change_id: id, url, head_sha: null, state, merged_ms: mergedMs })
const unit = (key: string, badge: string, o: Rec = {}) => ({
  key, title: `Unit ${key}`, state: badge === 'Merged' ? 'merged' : 'gate_wait', spine: ['pass', 'pass', 'pass', badge === 'Merged' ? 'pass' : 'pending'], badge, tone: badge === 'Merged' ? 'ok' : 'warn',
  change: null, featured_stage: 'merge_gate', status_line: badge, active_seconds: null, live_anchors_ms: [], need: null, merge_state: badge === 'Merged' ? 'merged' : 'held', activity: 'waiting', ...o,
})
const ws = (units: Rec[]) => ({ workstream: 'alpha', title: 'WS alpha', repo: 'acme', mode: 'feature', status: 'in_progress', status_label: 'In progress', status_reason: null, tone: 'info',
  framing: { define: 'done', design: 'done' }, planned_units: units.length, done_units: 0, running_count: 0, needs_you_count: 0, latest_activity_ms: 1, created_ms: 1, version: 'v', units })
const LIST = (units: Rec[], o: Rec = {}) => ({ scope: 'session', next_cursor: null, has_more: false, total_count: 1, counts: { in_progress: 1 }, workstreams: [ws(units)], ...o })
const item = (id: string, kind: string, needs: boolean, reason: string | null, o: Rec = {}) => ({
  id, kind, needs_you: needs, lane: needs ? 'needs_you' : 'handled', lane_reason: null, title: `Item ${id}`, sentence: 's', context: null, workstream: 'alpha', unit_key: null, repo: 'acme',
  card_id: null, created_ms: 1, deep_link: '/v2/workstreams/alpha', actions: [], in_session: null, intervention: null, reason, ...o,
})
const LAND = { kind: 'land_change', label: 'Land #41', consequence_label: 'Squash-merges #41.', enabled: true, disabled_reason: null, endpoint: '/v2/land', method: 'POST',
  pins: { expected_head_sha: 'abcdef1234567890' }, inputs: [], confirmation: 'hold_or_sha', accepts_idempotency_key: true }
const INBOX = (items: Rec[]) => ({ scope: 'session', version: 'i', summary: { need_you_count: items.filter(i => i['needs_you']).length, running_count: 0, preview: [] }, items })

interface Served { list?: Rec; items?: Rec[]; ctx?: Rec }

function mountRail({ list = LIST([]), items = [], ctx }: Served = {}): Mounted {
  const status = { ok: true, repos_count: 1, counts: {}, models: {}, cross_model_warning: null, api_version: 1, capabilities: CAPS, attention: { need_you_count: 0, running_count: 0, preview: [] } }
  const answers: Rec = { status, 'meta/taxonomy': TAXONOMY, [`workstreams/session/${S}`]: list, [`inbox/session/${S}`]: INBOX(items) }
  env.queryData = { v2: (o: UseQueryOptions<unknown>) => {
    const k = (o.queryKey as QueryKey).slice(2).join('/')
    return (Object.hasOwn(answers, k) ? { data: answers[k], isLoading: false, isError: false } : { data: undefined, isLoading: true, isError: false }) as QueryResult
  } }
  return mountArea('pane', { focused: S, storage: makeStorage(), ...(ctx ? { ctx } : {}) })
}

const alpha = (tree: unknown) => get(tree, n => n.type === 'section' && n.props['data-ws'] === 'alpha', 'workstream alpha')
const line2 = (tree: unknown, key: string) => get(get(alpha(tree), n => n.type === 'li' && n.props['data-unit'] === key), hasCls('fc2-urow-sub'))
const stackItem = (tree: unknown, id: string) => get(get(tree, hasCls('fc2-needs')), n => n.type === 'li' && n.props['data-id'] === id, `item ${id}`)

afterEach(() => {
  env.queryData = {}
  env.navigations.length = 0
})

describe('rail unit header and copy', () => {
  test('line 2: #N ↗ opens the served forge URL outside the app (never in the toggle); a local branch reads its name; the merge date only when served', async () => {
    const MERGED_MS = Date.UTC(2026, 11, 12, 12)
    const list = LIST([
      unit('pr:7', 'Merged', { change: change(7, 'https://github.com/acme/x/pull/7', 'merged', MERGED_MS) }),
      unit('pr:8', 'Merged', { change: change(8, 'https://github.com/acme/x/pull/8', 'merged') }),
      unit('local:feat/x', 'Held', { change: change('feat/x', null, 'open') }),
      unit('pr:9', 'Merged', { change: change(9, null, 'merged', 1e20) }),
    ])
    const opened: string[] = []
    const m = mountRail({ list, ctx: { os: { openExternal: async (u: string) => { opened.push(u); return true } } } })
    const tree = m.render()
    const pr = get(line2(tree, 'pr:7'), byAttr('data-action', 'open-change'))
    const date = get(line2(tree, 'pr:7'), n => n.type === 'time')
    expect([normText(line2(tree, 'pr:7')), pr.type, normText(pr), date.props['dateTime']]).toEqual([`Merged #7 ↗ ${normText(date)}`, 'button', '#7 ↗', new Date(MERGED_MS).toISOString()])
    expect(normText(date)).toBe(new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short' }).format(new Date(MERGED_MS)))
    // No recorded merge: no date is guessed. A local branch: its name, no link.
    expect([normText(line2(tree, 'pr:8')), find(line2(tree, 'pr:8'), n => n.type === 'time')]).toEqual(['Merged #8 ↗', null])
    expect([normText(line2(tree, 'local:feat/x')), find(line2(tree, 'local:feat/x'), byAttr('data-action', 'open-change')), find(line2(tree, 'local:feat/x'), n => n.type === 'a' && n.props['data-action'] !== 'open-dashboard')]).toEqual(['Held feat/x', null, null])
    // A served time outside the Date range shows no date instead of breaking the row.
    expect([normText(line2(tree, 'pr:9')), find(line2(tree, 'pr:9'), n => n.type === 'time')]).toEqual(['Merged #9', null])
    // The served word keeps its served tone (green only for a served `ok`); the PR control is never inside the toggle.
    expect([get(line2(tree, 'pr:7'), hasCls('fc2-urow-badge')).props['data-tone'], get(line2(tree, 'local:feat/x'), hasCls('fc2-urow-badge')).props['data-tone']]).toEqual(['ok', 'warn'])
    expect(findAll(alpha(tree), byAttr('data-action', 'toggle-unit')).map(h => find(h.node, byAttr('data-action', 'open-change')))).toEqual([null, null, null, null])
    fire(find(line2(m.render(), 'pr:7'), byAttr('data-action', 'open-change')))
    await tick()
    const openRows = findAll(alpha(m.render()), n => n.props['data-action'] === 'toggle-unit' && n.props['aria-expanded'] === 'true')
    expect([opened, env.navigations, openRows.length]).toEqual([['https://github.com/acme/x/pull/7'], [], 0])
  })

  test('Needs you: each rail card shows its served one-line reason beside its action, closed or open; none outside Needs you or on an older backend', () => {
    const items = [
      item('rej:1', 'review_rejection', true, 'AI review rejected: openai reject vs anthropic pass', { actions: [LAND] }),
      item('land:2', 'land_change', true, null),
      item('fyi:1', 'land_change', false, 'Never shown'),
    ]
    const m = mountRail({ items })
    const reason = (id: string) => find(stackItem(m.render(), id), hasCls('fc2-item-reason'))?.node ?? null
    const rej = stackItem(m.render(), 'rej:1')
    // Closed: the head, then the reason, then the action (in that order, all in the one card).
    const parts = findAll(get(rej, hasCls('fc2-item-main')), n => ['fc2-item-lead', 'fc2-item-reason', 'fc2-item-act'].includes(String(n.props['className']))).map(h => h.node.props['className'])
    expect([normText(must(reason('rej:1'), 'reason')), parts]).toEqual(['AI review rejected: openai reject vs anthropic pass', ['fc2-item-lead', 'fc2-item-reason', 'fc2-item-act']])
    expect(normText(rej)).not.toMatch(/Review rejection|Consensus Reject|Failed/)
    fire(find(rej, byAttr('data-action', 'toggle-item')))
    expect(normText(must(reason('rej:1'), 'reason'))).toBe('AI review rejected: openai reject vs anthropic pass')
    expect(reason('land:2')).toBeNull()
    expect(normText(m.render())).not.toContain('Never shown')
  })

  test('a blocked card whose served reason names its type: the closed summary does not repeat the type', () => {
    const intervention = { type: 'decision', provenance: 'structured', unavailable_reason: null, headline: 'Pick one', why: 'w', who_can_act: 'The owner.', options: [{ id: 'a', label: 'Restart', consequence: 'c', recommended: true }],
      recommendation: { option_id: 'a', why: 'r' }, condition: null, parked: null, replies_since: 0, message_clipped: false, responses: [] }
    const head = (reason: string | null) => {
      const tree = mountRail({ items: [item('dec:1', 'reply_blocked', true, reason, { intervention })] }).render()
      return [normText(get(stackItem(tree, 'dec:1'), byAttr('data-action', 'toggle-item'))), normText(find(stackItem(tree, 'dec:1'), hasCls('fc2-item-reason'))?.node ?? null)]
    }
    expect([head('Decision · Define'), head(null)]).toEqual([['Pick one Recommended: Restart', 'Decision · Define'], ['Pick one Decision · Recommended: Restart', '']])
  })

  test('copy and colour: More in page reads View all in dashboard ↗; rail links, running timers and the spinner never take the green accent', () => {
    const tree = mountRail({ list: LIST([unit('pr:1', 'Held')], { has_more: true }) }).render()
    const more = get(tree, n => n.type === 'a' && normText(n).startsWith('View all in dashboard'))
    expect([normText(more), more.props['href'], normText(tree).includes('More in page')]).toEqual(['View all in dashboard ↗', '/factonio?tab=work', false])
    expect(STYLES).toContain('.fc2-rail { --fc2-info: var(--ui-info, var(--fc2-fg-1)); }')
    expect(STYLES).toContain('.fc2-rail :is(.fc2-link, .fc2-nav-link) { color: var(--fc2-fg-0); }')
    expect(STYLES).toContain('.fc2-rail .fc2-timer[data-live="true"] { color: var(--fc2-fg-1); }')
    // A long change reference (a local branch) wraps inside line 2 instead of widening the rail.
    expect(STYLES).toContain('.fc2-urow-pr { flex: 0 1 auto; min-width: 0; color: var(--fc2-fg-1); overflow-wrap: anywhere; }')
    // Green (--fc2-ok) on a line-2 word only for a served ok tone (Merged).
    expect(STYLES.match(/^\.fc2-urow-badge[^\n]*--fc2-ok[^\n]*$/gm)).toEqual(['.fc2-urow-badge[data-tone="ok"] { color: color-mix(in srgb, var(--fc2-ok) 53%, var(--fc2-fg-0)); }'])
  })

  test('level shapes: a workstream card is a head plate (title row: toggle, then menu; status row) over its body; every unit, open or shut, is one card keyed by served activity', () => {
    const list = LIST([unit('pr:1', 'Merged', { activity: 'merged' }), unit('pr:2', 'Rejected', { activity: 'attention', tone: 'bad' })])
    const m = mountRail({ list: { ...list, workstreams: [{ ...ws(list.workstreams[0]?.units ?? []), status: 'waiting', status_label: 'Waiting', status_reason: 'Between units', tone: 'muted' }] } })
    fire(find(get(m.render(), byAttr('data-section', 'done')), hasCls('fc2-disc-btn')))
    const tree = m.render()
    const kids = (n: { props: Record<string, unknown> }) => (Array.isArray(n.props['children']) ? n.props['children'] : [n.props['children']]).filter(Boolean) as { props: Record<string, unknown> }[]
    // Section order: the head plate, then the body; the plate holds the title row then the status row (served words, Units x/y).
    expect([alpha(tree).props['data-status'], kids(alpha(tree)).map(k => k.props['className'])]).toEqual(['waiting', ['fc2-rws-cap', 'fc2-rws-body']])
    const cap = get(alpha(tree), hasCls('fc2-rws-cap'))
    expect(kids(cap).map(k => k.props['className'])).toEqual(['fc2-rws-head', 'fc2-rws-meta'])
    const head = get(cap, hasCls('fc2-rws-head'))
    expect([find(head, hasCls('fc2-rws-meta')), find(head, byAttr('data-action', 'ws-menu')) !== null]).toEqual([null, true])
    expect(normText(get(cap, hasCls('fc2-rws-meta')))).toBe('Waiting · Between units Units 0/2')
    // Units: shut (merged, under an expanded Done) and open (attention) are the same card (`.fc2-u`), each carrying its served state and activity.
    expect(findAll(alpha(tree), n => n.type === 'li' && n.props['className'] === 'fc2-u').map(h => [h.node.props['className'], h.node.props['data-unit'], h.node.props['data-open'], h.node.props['data-activity']]))
      .toEqual([['fc2-u', 'pr:2', 'true', 'attention'], ['fc2-u', 'pr:1', 'false', 'merged']])
    // A backend without `activity` serves no attribute, so no tint applies.
    const older = mountRail({ list: LIST([unit('pr:3', 'Queued', { activity: undefined })]) }).render()
    expect(get(older, n => n.type === 'li' && n.props['data-unit'] === 'pr:3').props['data-activity']).toBeUndefined()
    // Activity, never tone, state or badge word: a needs_you `Ready to merge` served info is needs_you; a needs_you
    // `Rejected` served bad stays needs_you; a running `Held` served warn stays running (paper); unknown values pass through.
    const mixed = mountRail({ list: LIST([unit('pr:4', 'Ready to merge', { activity: 'needs_you', tone: 'info', state: 'gate_wait' }), unit('pr:5', 'Rejected', { activity: 'needs_you', tone: 'bad', state: 'needs_input' }),
      unit('pr:6', 'Held', { activity: 'running', tone: 'warn', state: 'running' }), unit('pr:9', 'Odd', { activity: 'mystery', tone: 'ok' })]) }).render()
    expect(['pr:4', 'pr:5', 'pr:6', 'pr:9'].map(k => get(mixed, n => n.type === 'li' && n.props['data-unit'] === k).props['data-activity'])).toEqual(['needs_you', 'needs_you', 'running', 'mystery'])
  })

  test('level shapes (styles): a card head carries its served status (workstream) or activity (unit) as a fill; bodies and trays stay paper', () => {
    const rule = (sel: string) => must(STYLES.split('\n').find(l => l.startsWith(`${sel} {`)), sel)
    const mix = (hue: string, light: number, dark: number, base: string) => `light-dark(color-mix(in srgb, var(${hue}) ${light}%, var(${base})), color-mix(in srgb, var(${hue}) ${dark}%, var(${base})))`
    // The card: a neutral 1px outline, 10px radius, 4px of the gutter spent, 14px of clear rail between cards.
    expect(rule('.fc2-rws')).toBe('.fc2-rws { margin: 14px -4px 0; border: 1px solid var(--fc2-ws-edge); border-radius: var(--fc2-r3); }')
    expect(STYLES).toContain('--fc2-ws-edge: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 30%, var(--fc2-rail-bg)); --fc2-ws-head: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 8%, var(--fc2-rail-bg)); --fc2-ws-mark: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 65%, var(--fc2-rail-bg));')
    // The head plate and its neutral 4px start mark, inset 8px top and bottom, never status-coloured.
    expect([rule('.fc2-rws-cap'), rule('.fc2-rws-cap::before')]).toEqual([
      '.fc2-rws-cap { position: relative; padding: 5px 5px 7px 4px; border-radius: 9px 9px 0 0; background: var(--fc2-ws-head); }',
      '.fc2-rws-cap::before { content: ""; position: absolute; left: 0; top: 8px; bottom: 8px; width: 4px; border-radius: 0 3px 3px 0; background: var(--fc2-ws-mark); }'])
    // Workstream heads: served status only; in_progress, waiting and anything else keep the neutral plate.
    const wsTints = STYLES.split('\n').filter(l => l.startsWith('.fc2-rws[data-status='))
    expect(wsTints).toEqual([
      `.fc2-rws[data-status="needs_you"] > .fc2-rws-cap { background: ${mix('--fc2-warn', 11, 14, '--fc2-ws-head')}; }`,
      `.fc2-rws[data-status="attention"] > .fc2-rws-cap { background: ${mix('--fc2-bad', 6, 10, '--fc2-ws-head')}; }`,
      `.fc2-rws[data-status="done"] > .fc2-rws-cap { background: ${mix('--fc2-ok', 5, 6, '--fc2-ws-head')}; }`])
    // Unit heads: served activity only (never tone, state or badge); running, waiting, queued, closed and unknown stay paper.
    expect(STYLES.split('\n').filter(l => l.startsWith('.fc2-u[data-'))).toEqual([
      '.fc2-u[data-activity="needs_you"] { background: color-mix(in srgb, var(--fc2-warn) 8%, var(--fc2-rail-bg)); }',
      `.fc2-u[data-activity="attention"] { background: ${mix('--fc2-bad', 5, 8, '--fc2-rail-bg')}; }`,
      `.fc2-u[data-activity="merged"] { background: ${mix('--fc2-ok', 4, 5, '--fc2-rail-bg')}; }`])
    // Paper: the untinted unit card and every stage tray; no permanent accent wash anywhere in the rail.
    expect(rule('.fc2-u')).toContain('border: 1px solid var(--fc2-edge); border-radius: var(--fc2-r2); background: var(--fc2-rail-bg);')
    expect(rule('.fc2-u-body')).toContain('border-top: 1px solid var(--fc2-edge); border-radius: 0 0 5px 5px; background: var(--fc2-rail-bg);')
    expect(STYLES).not.toMatch(/var\(--ui-accent, transparent\) [24]%/)
    expect(rule('.fc2-rail')).toBe('.fc2-rail { height: 100%; overflow: auto; scrollbar-gutter: stable; color: var(--fc2-fg-0); font-size: var(--fc2-t13); line-height: 20px; }')
    expect(STYLES).toContain('--fc2-edge: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 23%, transparent); --fc2-rail-bg: var(--ui-bg-sidebar, var(--ui-chat-surface-background));')
    // Forced colours: card outlines, the foot rule and the start mark draw in CanvasText.
    expect(STYLES).toContain('@media (forced-colors: active) { :is(.fc2-u-need, .fc2-u, .fc2-u-body, .fc2-rws, .fc2-rws-dec) { border-color: CanvasText; } :is(.fc2-sp-stage:not(:last-child), .fc2-rws-cap)::before { background: CanvasText; } }')
    // The pinned stack masks the card outlines scrolling under it: its 7px ring is squared off at the corners by four
    // sideways copies (the rendered pixel probe found outline and head pixels under the rounded ring's corners).
    const ring = (dx: number) => `${dx === 0 ? '0' : `${dx}px`} 0 0 7px var(--fc2-rail-bg)`
    expect(rule('.fc2-needs')).toContain(`position: sticky;`)
    expect(rule('.fc2-needs')).toContain(`box-shadow: ${[0, -9, 9, -15, 15].map(ring).join(', ')};`)
    // Stage rows are flat 24px lines: an open row is no nested card.
    expect([rule('.fc2-u-body .fc2-sp-row'), rule('.fc2-u-body .fc2-sp-row[aria-expanded="true"]')])
      .toEqual([expect.stringContaining('min-height: 24px; padding: 2px 0;'), '.fc2-u-body .fc2-sp-row[aria-expanded="true"] { background: none; box-shadow: none; }'])
    // The title is 16px bold; secondary workstream text is 12px.
    expect([rule('.fc2-rws-title'), rule('.fc2-rws-toggle'), rule('.fc2-rws-meta')]).toEqual([expect.stringContaining('font-size: 16px;'), expect.stringContaining('font-weight: 700;'), expect.stringContaining('font-size: var(--fc2-t12);')])
  })
})
