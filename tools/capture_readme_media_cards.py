"""README capture harness: the QA-only `?scene=cards` sidebar scene of the Workstream and Unit cards.

Appended to `/__harness/mock-data.js` (it reuses that module's fixture helpers). One served session list covering what
the default sidebar never shows together: an amber Unit with its inline need panel (its need is not in the pinned
stack), a `needs_you` `Ready to merge` Unit served with an informational tone, a `needs_you` Unit with the red
`Rejected` word, a running `Held` Unit (amber word, paper head, live timer), a passed / skipped Define and Design pair,
a Quick Workstream with both skipped, live Define and Design rows, and every served Workstream status. Not a
production route and not a README capture.
"""

from __future__ import annotations

CARDS_SCENE_JS = r"""
// ===== v2 fixtures: `?scene=cards` (Workstream and Unit cards QA) =====
const CW_BILLING = 'omnim-ai-factonio-billing-webhooks';
const CW_EXPORTS = 'omnim-ai-factonio-report-exports';
const CW_UPLOADS = 'omnim-ai-factonio-retry-failed-uploads';
const CW_DRAFT = 'omnim-ai-factonio-assisted-evidence-drafting';
const CW_SEARCH = 'omnim-ai-factonio-search-history';
const CW_KEYS = 'omnim-ai-factonio-keyboard-shortcuts';
const CARDS_LAND_ID = `land_change:${V2_REPO}:521`;
const CARDS_REJECT_ID = `review_rejection:${V2_REPO}:511`;
const cChange = (n, merged = null) => ({ forge: 'github', change_id: n, url: `https://github.com/omnim-ai/factonio/pull/${n}`, head_sha: V2_HEAD,
  state: merged === null ? 'open' : 'merged', merged_ms: merged === null ? null : V2_NOW - merged * 86400000 });
/** A unit with its served badge, tone, Merge Gate readiness and activity written out (served as is). */
const cUnit = (key, title, state, spine, badge, tone, merge_state, activity, o = {}) => railUnit(key, title, state, spine,
  { badge, tone, merge_state, activity, change: cChange(Number(key.split(':')[1])), ...o });
const cMerged = (key, title, days) => cUnit(key, title, 'merged', ['pass', 'pass', 'pass', 'pass'], 'Merged', 'ok', 'merged', 'merged',
  { change: cChange(Number(key.split(':')[1]), days) });
const cSteps = (define, design) => [frameStep('define', define, [], { wall_seconds: define === 'pass' ? 754 : null }),
  frameStep('design', design, [], { wall_seconds: design === 'pass' ? 495 : null })];
const COUNTERSIGN_511 = v2Action({ kind: 'countersign', label: 'Countersign', consequence_label: 'Records your countersignature; the Merge Gate may proceed.',
  endpoint: '/countersign', pins: { workstream: CW_EXPORTS, change_id: 511 }, inputs: [{ name: 'reason', label: 'Reason', type: 'multiline', required: true, max_length: 500 }] });
const CARDS_LIST = railList('session', [
  railWs(CW_BILLING, 'Billing webhooks', 'needs_you', [
    cMerged('pr:519', 'Store delivery log', 2),
    cUnit('pr:521', 'Verify webhook signatures', 'gate_wait', ['pass', 'pass', 'pass', 'pending'], 'Ready to merge', 'info', 'ready', 'needs_you',
      { status_line: 'Land #521', need: { item_id: CARDS_LAND_ID, kind: 'land_change' } }),
    cUnit('pr:523', 'Retry failed deliveries', 'running', ['running', 'pending', 'pending', 'pending'], 'Building', 'info', 'not_started', 'running',
      { live: 134, active_seconds: 0, status_line: 'Build \u00b7 claude-sonnet-5-5' }),
  ], { framing: { define: 'done', design: 'skipped' }, framing_steps: cSteps('pass', 'skipped'), planned_units: 3, needs_you_count: 1, human_decision_count: 3,
    needs: [{ item_id: CARDS_LAND_ID, kind: 'land_change', title: 'Verify webhook signatures', unit_key: 'pr:521' }] }),
  railWs(CW_EXPORTS, 'Report exports', 'needs_you', [
    cUnit('pr:511', 'Check export permissions', 'needs_input', ['pass', 'pass', 'fail', 'pending'], 'Rejected', 'bad', 'held', 'needs_you',
      { status_line: 'Rejected', need: { item_id: CARDS_REJECT_ID, kind: 'review_rejection' } }),
    cUnit('pr:524', 'Sign payloads', 'running', ['pass', 'pass', 'running', 'pending'], 'Held', 'warn', 'held', 'running',
      { live: 75, active_seconds: 1310, status_line: 'AI Verification \u00b7 Code 1/1 \u00b7 Behavior 0/1' }),
  ], { framing_steps: cSteps('pass', 'pass'), planned_units: 3, done_units: 1, needs_you_count: 1, human_decision_count: 0,
    needs: [{ item_id: CARDS_REJECT_ID, kind: 'review_rejection', title: 'Check export permissions', unit_key: 'pr:511' }] }),
  railWs(CW_UPLOADS, 'Retry failed uploads', 'attention', [
    cUnit('pr:514', 'Retry on timeout', 'attention', ['pass', 'pass', 'fail', 'pending'], 'Rejected', 'bad', 'held', 'attention', { status_line: 'Rejected \u00b7 Code Check' }),
  ], { mode: 'quick', framing: { define: 'skipped', design: 'skipped' }, framing_steps: cSteps('skipped', 'skipped'), human_decision_count: null }),
  railWs(CW_DRAFT, 'Assisted evidence drafting', 'in_progress', [], { framing: { define: 'running', design: 'queued' }, planned_units: null, human_decision_count: 0,
    framing_steps: [frameStep('define', 'running', RF_EVID_CARDS, { started_ms: V2_NOW - 724000 }), frameStep('design', 'pending', [])] }),
  railWs(CW_SEARCH, 'Search history', 'waiting', [cMerged('pr:498', 'Store recent searches', 3)],
    { status_reason: 'Between units', framing_steps: cSteps('pass', 'skipped'), planned_units: 2 }),
  railWs(CW_KEYS, 'Keyboard shortcuts', 'done', [cMerged('pr:475', 'Map shortcuts', 7), cMerged('pr:476', 'Show shortcut help', 6)],
    { framing_steps: cSteps('pass', 'pass'), human_decision_count: 1 }),
]);
const CARDS_DETAILS = Object.fromEntries(CARDS_LIST.workstreams.map(w => [`/v2/workstreams/${w.workstream}`, railDetail(w, {
  'pr:511': { served: { actions: [COUNTERSIGN_511] } },
}, w.workstream === CW_DRAFT ? { framing_cards: RF_EVID_CARDS } : {})]));
const CARDS_INBOX = railInbox('session', [{ ...railItem(CARDS_LAND_ID, 'land_change', true, 'Verify webhook signatures', { workstream: CW_BILLING, unit_key: 'pr:521',
  context: 'Billing webhooks', sentence: 'A verified Change with a green Merge Gate waits for you to land it.' }), lane: 'needs_you',
  reason: 'Merge Gate ready: land #521', actions: [{ ...LAND, label: 'Land #521', consequence_label: `Merges change 521 of omnim-ai/factonio at ${V2_HEAD.slice(0, 7)} (squash).`,
    pins: { ...LAND.pins, change_id: 521, workstream: CW_BILLING } }] }]);

/** `?scene=cards`: its `__fcV2Scene` answer and stored choices (served defaults, every Workstream listed), else undefined. */
export function cardsScene(scene) {
  if (scene !== 'cards') return undefined;
  const answer = (route, query = '') => {
    const q = new URLSearchParams(query);
    if (route === '/v2/workstreams') return q.has('status') ? railList('global', []) : CARDS_LIST;
    if (route === '/v2/inbox') return q.get('scope') === 'session' ? CARDS_INBOX : { ...CARDS_INBOX, scope: 'global' };
    if (route === '/v2/trail' && !q.has('unit')) return { ...RAIL_TRAIL, items: RAIL_TRAIL.items.map(i => ({ ...i, workstream: q.get('workstream') })) };
    return CARDS_DETAILS[route];
  };
  return { answer, stored: { 'rail.disclosure': [], 'rail.filter': 'all' } };
}
/** `[cards <path>, [model, payload]]` for every scene path (validated like `V2_SCHEMAS`). */
export const cardsSceneFixtures = () => {
  const { answer } = cardsScene('cards');
  return [['/v2/workstreams', 'scope=session', 'WorkstreamListResponse'], ['/v2/inbox', 'scope=session', 'InboxResponse'],
    ...CARDS_LIST.workstreams.map(w => [`/v2/workstreams/${w.workstream}`, '', 'WorkstreamDetailResponse'])]
    .map(([route, query, model]) => [`cards ${route}${query ? `?${query}` : ''}`, [model, servedPayload(answer(route, query))]]);
};
"""
