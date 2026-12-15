"""README capture harness: the intervention card scenes `?scene=<name>` of `sidebar.html` and `dashboard.html`.

Appended to `/__harness/mock-data.js` (it reuses that module's fixture helpers). Every scene serves synthetic
`GET /v2/inbox` items with their `intervention` and the `GET /v2/inbox/{item_id}` detail of each one:

* `decision`: a worker's real choice (three options, a recommendation, one supporting comment), beside two gates.
* `recovery`: the role-drift blocker of a card parked after two blocks, its answered question under `Earlier on this
  card`; `&check=present|unavailable` serves that re-check state (default `not_checked`). `Check again` re-checks.
* `recovery-cleared`: the same blocker after a re-check read `cleared` (the resume draft).
* `long`: a legacy 1500-character worker message, with the comments since it was raised.
* `missing`: what an item without structured context shows: `legacy`, `unavailable` (`invalid_request`,
  `unsupported_schema`, `withheld`) and an item from an older backend (no `intervention`).
"""

from __future__ import annotations

import json

# The scene names (`?scene=<name>`), in capture order.
INTERVENTION_SCENES = ("decision", "recovery", "recovery-cleared", "long", "missing")
# `?scene=missing&tab=work&item=<id>` on the dashboard selects one of its items; the first one (legacy) is the default.
MISSING_ITEMS = (
    ("invalid", "reply_blocked-c2e81a07b6d94f36"),
    ("schema", "reply_blocked-c2e81a07b6d94f37"),
    ("withheld", "reply_blocked-c2e81a07b6d94f38"),
    ("older", "reply_blocked-c2e81a07b6d94f39"),
)

INTERVENTION_SCENES_JS = f"\nconst INTERVENTION_SCENES = {json.dumps(list(INTERVENTION_SCENES))};" + r"""
// ===== v2 fixtures: `?scene=decision|recovery|recovery-cleared|long|missing` (intervention cards) =====
// Served texts follow `projections/interventions.py`: sentences, drafts, who can act and the role-drift wording.
const IV_EFFECT = 'Puts this draft in the chat composer. Nothing is sent or changed until you send it.';
const IV_OWNER = 'The Repository owner.';
const IV_SENTENCE = { decision: 'A worker needs your decision to continue.', blocker: 'A guard stopped this card. No one is waiting for an answer.',
  message: 'A worker is blocked and left a message.' };
const ivAgo = (min) => V2_NOW - min * 60000;
const ivHead = (card, title) => `Re: Factonio card ${card} (${title})`;
/** A served `intervention` (`interventions._base` defaults). */
const ivBrief = (o) => ({ unavailable_reason: null, headline: null, why: null, who_can_act: IV_OWNER, options: [], recommendation: null, condition: null,
  parked: null, replies_since: 0, message_clipped: false, responses: [], request_key: null, ...o });
/** The one generic draft naming the card (`interventions.message_responses`). */
const ivGeneric = (card, title) => ({ id: 'reply', label: 'Draft a reply', effect: IV_EFFECT, draft: `${ivHead(card, title)}\n\nMy reply: `, generic: true });
/** The served list `context` of a worker message: whitespace folded, ellipsized past 200 characters (`served_text`). */
const ivClip = (text) => { const s = text.replace(/\s+/gu, ' ').trim(); return s.length > 200 ? `${s.slice(0, 199).trimEnd()}\u2026` : s; };
/** A `reply_blocked` item (needs you) of workstream `o.workstream`. */
const ivItem = (id, card, title, o) => ({ id, kind: 'reply_blocked', needs_you: true, lane: 'needs_you', lane_reason: null, title, context: null,
  unit_key: null, repo: V2_REPO, card_id: card, actions: [], in_session: null, ...o, deep_link: `/v2/workstreams/${o.workstream}` });
const ivRun = (index, outcome, min, summary) => ({ index, outcome, started_ms: ivAgo(min + 6), ended_ms: ivAgo(min), summary });
const ivComment = (author, min, text) => ({ author, created_ms: ivAgo(min), text, truncated: false, by_worker: false });
/** A detail body of `item` (`GET /v2/inbox/{item_id}`): its `request_key`, no supporting material unless given. */
const ivDetail = (item, o = {}) => ({ item, message: null, attempts: [], evidence: [], runs: [], comments: [], comments_total: 0, prior: [], prior_total: 0,
  prior_next: null, request_key: item.intervention?.request_key ?? null, version: `d-${item.id}`, ...o,
  meta: { card_id: item.card_id, run_id: null, request_id: null, workstream: item.workstream, unit_key: item.unit_key, repo: item.repo, ...o.meta } });
const ivMessage = (text, min, o = {}) => ({ text, truncated: false, withheld_lines: 0, author: 'factonio', created_ms: ivAgo(min), ...o });

// --- decision: the cold-case question, three options and the worker's recommendation ---
const IV_WS = 'omnim-ai-factonio-cold-start-budget';
const IV_CARD = 't_4d1e7a90';
const IV_TITLE = 'Define: cold-start budget for the sidebar';
const IV_DECISION_ID = 'reply_blocked-4d1e7a90c3b25f81';
const IV_OPTIONS = [
  { id: 'restart-1x', label: 'Restart at 1x only', recommended: false,
    consequence: 'One contract and about 20 seconds of probe time per run. A slow rebuild or a loaded host can regress without failing the gate.' },
  { id: 'restart-2x-rebuild-1x', label: 'Restart at 1x and 2x, rebuild at 1x', recommended: true,
    consequence: 'Three contracts and about 70 seconds per run. Covers a loaded host and the first open after an update. Rebuild under load stays unmeasured.' },
  { id: 'all-four', label: 'Restart and rebuild at 1x and 2x', recommended: false,
    consequence: 'Four contracts and about 2 minutes per run. Rebuild at 2x measured 2.4 seconds on this host, so the gate fails until that path is made faster.' },
];
const IV_ASK = 'Needs the owner\u2019s choice of cold cases before the contract can be written. The request with three options is recorded on this card.';
const IV_QUESTION = 'Which cold cases must stay under 2 seconds?';
const IV_DECISION = ivItem(IV_DECISION_ID, IV_CARD, IV_TITLE, { workstream: IV_WS, created_ms: ivAgo(15), sentence: IV_SENTENCE.decision, context: IV_ASK,
  intervention: ivBrief({ type: 'decision', provenance: 'structured', request_key: 'k4d1e7a90c3b25f81a0e1', headline: IV_QUESTION,
    why: 'The journey contract can only gate the cases it names. Each added case makes the probe slower and the gate stricter for every later change.',
    options: IV_OPTIONS, replies_since: 1,
    recommendation: { option_id: 'restart-2x-rebuild-1x', why: 'It covers the two cases people meet most and passes today, so the gate starts green. Rebuild at 2x can be added once it is under 2 seconds.' },
    responses: [...IV_OPTIONS.map(o => ({ id: o.id, label: `Draft answer: ${o.label}`, effect: IV_EFFECT, draft: `${ivHead(IV_CARD, IV_TITLE)}\nDecision: ${o.label}\n\nNotes: `,
      generic: false })), ivGeneric(IV_CARD, IV_TITLE)] }) });
const IV_DECISION_DETAIL = ivDetail(IV_DECISION, { message: ivMessage(IV_ASK, 15),
  attempts: [{ what: 'Ran the cold probe for all four cases, five runs each', result: 'Restart 1x 0.41 s, restart 2x 0.86 s, rebuild 1x 0.92 s, rebuild 2x 2.4 s' },
    { what: 'Looked for a contract that already names these cases', result: 'None. The three in force cover restart at 1x only.' }],
  evidence: [{ label: 'Probe output', detail: 'cold_sidebar_probe at proposal scale, 20 samples per case. The figures above are the maximum of each.' }],
  comments: [ivComment('orchestrator', 9, 'Rebuild at 2x was 2.4 seconds in all five runs on this host. The other three cases stayed between 0.4 and 0.9 seconds.')],
  comments_total: 1, runs: [ivRun(1, 'blocked', 15, 'Asked which cold cases to gate')], meta: { run_id: 5120, request_id: 'd_7c3e19a4b2f0' } });

// --- recovery: the role-drift blocker after the answered question (parked after two blocks) ---
const IV_RECHECK_PATH = `/v2/inbox/${IV_DECISION_ID}/recheck`;
const IV_CHECK_WHY = { not_checked: ' That report has not been re-checked: the checkout may have changed since.',
  present: ' A re-check found modified tracked files in the checkout now.', cleared: ' A re-check found no modified tracked files: this report is out of date.',
  unavailable: ' A re-check could not read the checkout, so the report is not confirmed.' };
const IV_CHECK_FACTS = { not_checked: ['AGENTS.md', 'README.md'], present: ['AGENTS.md'], cleared: [], unavailable: ['AGENTS.md', 'README.md'] };
/** The blocker as served after a re-check that read `check` at `checkedMs` (`not_checked`: never re-checked). */
const ivRecovery = (check, checkedMs = ivAgo(1)) => ivItem(IV_DECISION_ID, IV_CARD, IV_TITLE, { workstream: IV_WS, created_ms: ivAgo(42), sentence: IV_SENTENCE.blocker,
  actions: [v2Action({ kind: 'recheck_blocker', label: 'Check again', consequence_label: 'Reads git status in the reported checkout. Changes nothing.',
    endpoint: IV_RECHECK_PATH, confirmation: 'none' })],
  intervention: ivBrief({ type: 'blocker', provenance: 'structured', request_key: 'kb04f6e21c9d3a7e5f2c4', message_clipped: true,
    headline: 'A guard stopped this card after it reported modified tracked files in its checkout',
    why: `A Define card may not edit the Repository. When the guard ran, it reported modified tracked files and refused the card's tool calls.${IV_CHECK_WHY[check]}`,
    who_can_act: 'The Repository owner, or whoever changed files in that checkout. Factonio changes nothing there.',
    condition: { code: 'role_drift', reported_ms: ivAgo(42), check, checked_ms: check === 'not_checked' ? null : checkedMs, repo: V2_REPO,
      facts: IV_CHECK_FACTS[check], facts_withheld: 0 },
    parked: { code: 'block_loop', recurrences: 2, limit: 2 },
    responses: check === 'cleared' ? [{ id: 'resume', label: 'Draft resume request', effect: IV_EFFECT,
      draft: `${ivHead(IV_CARD, IV_TITLE)}\nThe reported condition was checked again and is cleared. Please resume this card.`, generic: false }] : [] }) });
const ivRecoveryDetail = (item) => ivDetail(item, {
  message: ivMessage('Stopped before writing the contract. The cold-case answer is on the card and is not needed again.', 42, { withheld_lines: 1 }),
  runs: [ivRun(1, 'blocked', 190, 'Asked which cold cases to gate'), ivRun(2, 'blocked', 42, 'Stopped by the role-drift guard')],
  prior: [{ asked_ms: ivAgo(190), type: 'decision', headline: IV_QUESTION, message: IV_ASK, closed: { at_ms: ivAgo(71), how: 'unblocked' },
    replies: [ivComment('tozes', 74, 'Restart at 1x and 2x, rebuild at 1x.')], replies_total: 1,
    decisions: [{ id: 'd_19be40c7a2e1', label: 'Cold case scope', result: 'recorded', ts_ms: ivAgo(73),
      why: 'The owner chose restart at 1x and 2x, rebuild at 1x.' }], decisions_total: 1, decisions_next: null }],
  prior_total: 1, meta: { run_id: 5127, request_id: 'd_b04f6e21c9d3' } });

// --- long: a legacy 1500-character worker message and three comments since ---
const IV_LONG_WS = 'acme-payments-api-consumer-retries';
const IV_LONG_CARD = 't_8b3f20c6';
const IV_LONG_TITLE = 'Build: retry policy for the events consumer';
const IV_LONG_TEXT = [
  'The events consumer retries a failed delivery with a fixed 5 second delay and no upper limit. During the staging incident on Tuesday, one poisoned message was retried 1,912 times in under three hours and held its partition for the whole period.',
  'I started on a bounded policy and then stopped, because two reasonable policies behave differently for the billing webhooks and I cannot tell from the Repository which behaviour the product wants.',
  'With exponential backoff capped at 5 minutes and 8 attempts, a message that still fails is parked after roughly 20 minutes. Billing webhooks that arrive during a 30 minute provider outage would be parked and need a manual replay. With the same backoff and 12 attempts the window is roughly 1 hour 5 minutes, which rides out the outages in the last quarter, but a poisoned message then holds its partition for an hour before it is parked.',
  'A third route is a per-topic limit, 12 for billing and 8 elsewhere. That needs a new configuration key and a migration note for the two self-hosted customers who override the consumer settings.',
  'What I checked: the retry loop lives in one function, there is a dead-letter topic already but nothing writes to it, and the replay command exists and is documented. What I did not check: whether the provider retries on its side, and whether support has a runbook for manual replay.',
  'I need to know which window to build for, and whether a new configuration key is acceptable in this release. Either answer lets me finish.',
].join('\n\n');
const IV_LONG = ivItem('reply_blocked-51c0d7e2a94b3f18', IV_LONG_CARD, IV_LONG_TITLE, { workstream: IV_LONG_WS, repo: 'acme-payments-api', unit_key: 'retry-policy',
  created_ms: ivAgo(126), sentence: IV_SENTENCE.message, context: ivClip(IV_LONG_TEXT),
  intervention: ivBrief({ type: 'message', provenance: 'legacy', request_key: 'k51c0d7e2a94b3f18c6d2', replies_since: 3, message_clipped: true,
    responses: [ivGeneric(IV_LONG_CARD, IV_LONG_TITLE)] }) });
const IV_LONG_DETAIL = ivDetail(IV_LONG, { message: ivMessage(IV_LONG_TEXT, 126), runs: [ivRun(1, 'blocked', 126, 'Stopped on the retry window')],
  comments: [ivComment('orchestrator', 118, 'The provider retries for 24 hours with its own backoff, per its delivery guide.'),
    ivComment('m.okafor', 96, 'Support has no replay runbook. The last manual replay took two people most of an afternoon.'),
    ivComment('orchestrator', 40, 'Both self-hosted customers pin the consumer settings file, so a new key would need a default that keeps today\u2019s behaviour for them.')],
  comments_total: 3, meta: { run_id: 5098 } });

// --- missing: legacy, unavailable (each reason) and an older backend ---
const IV_MISSING_WS = 'acme-payments-api-ledger-export';
/** `[item id, card, title, provenance, unavailable_reason, message]` of each item without structured context. */
const IV_MISSING_ROWS = [
  ['reply_blocked-c2e81a07b6d94f35', 't_e17a5d42', 'Build: column order of the ledger export', 'legacy', null,
    'Should the export keep the old column order, or follow the new schema? Finance scripts read columns by position.'],
  ['reply_blocked-c2e81a07b6d94f36', 't_e17a5d43', 'Build: rounding of partial refunds', 'unavailable', 'invalid_request',
    'Partial refunds round half up today and the ledger rounds half to even. Which one should the refund total follow?'],
  ['reply_blocked-c2e81a07b6d94f37', 't_e17a5d44', 'Define: signing secret rotation for webhooks', 'unavailable', 'unsupported_schema',
    'Rotating the webhook signing secret breaks receivers that pin it. Should the old secret stay valid for a grace period?'],
  ['reply_blocked-c2e81a07b6d94f38', 't_e17a5d45', 'Build: names of the settlement report fixtures', 'unavailable', 'withheld',
    'Should the settlement report keep its fixture names?'],
  ['reply_blocked-c2e81a07b6d94f39', 't_e17a5d46', 'Build: timeout of the ledger sync', null, null,
    'The ledger sync times out after 30 seconds on the largest tenant. Raise the timeout, or page the sync?'],
];
const IV_MISSING = IV_MISSING_ROWS.map(([id, card, title, provenance, reason, text], i) => {
  const item = ivItem(id, card, title, { workstream: IV_MISSING_WS, repo: 'acme-payments-api', unit_key: 'ledger-export', created_ms: ivAgo(33 + i * 7),
    sentence: provenance === null ? 'A worker is blocked and waits for your reply.' : IV_SENTENCE.message, context: text });
  if (provenance === null) return { item, detail: null };
  const full = { ...item, intervention: ivBrief({ type: 'message', provenance, unavailable_reason: reason, request_key: `k${id.slice(-16)}0000`,
    responses: [ivGeneric(card, title)] }) };
  return { item: full, detail: ivDetail(full, { message: ivMessage(text, 33 + i * 7, { withheld_lines: reason === 'withheld' ? 2 : 0 }),
    runs: [ivRun(1, 'blocked', 33 + i * 7, 'Stopped on a question for the owner')], meta: { run_id: 5111 + i, request_id: provenance === 'legacy' ? null : `d_55d0a9e31b7${i}` } }) };
});

const IV_WS_TITLES = { [IV_WS]: 'Cold-start budget for the sidebar', [IV_LONG_WS]: 'Retry policy for the events consumer', [IV_MISSING_WS]: 'Ledger export',
  [V2_WS]: 'UI-v2 Wave 2: thin desktop UI', [V2_WS_RATE]: 'Token-bucket rate limiting for /v1/events' };
const IV_GATES = V2_INBOX.items.filter(i => i.kind === 'land_change' || i.kind === 'approve_design').map(i => ({ ...i, lane: 'needs_you', lane_reason: null }));

/** `[items, details by item id, ids the sidebar opens]` of one scene (`check` at `checkedMs`: the recovery's re-check). */
function ivSceneItems(scene, check, checkedMs) {
  if (scene === 'decision') return [[IV_DECISION, ...IV_GATES], { [IV_DECISION_ID]: IV_DECISION_DETAIL }, [IV_DECISION_ID]];
  if (scene === 'recovery' || scene === 'recovery-cleared') {
    const item = ivRecovery(scene === 'recovery-cleared' ? 'cleared' : check, checkedMs);
    return [[item], { [IV_DECISION_ID]: ivRecoveryDetail(item) }, [IV_DECISION_ID]];
  }
  if (scene === 'long') return [[IV_LONG], { [IV_LONG.id]: IV_LONG_DETAIL }, [IV_LONG.id]];
  return [IV_MISSING.map(m => m.item), Object.fromEntries(IV_MISSING.filter(m => m.detail).map(m => [m.item.id, m.detail])), IV_MISSING.map(m => m.item.id)];
}

/** One needs-you Workstream per distinct workstream of `items`, each pointing to its items. */
const ivWorkstreams = (scope, items) => railList(scope, [...new Set(items.map(i => i.workstream))].map(ws => {
  const own = items.filter(i => i.workstream === ws);
  const needs = own.map(i => ({ item_id: i.id, kind: i.kind, title: i.title, unit_key: i.unit_key }));
  const loose = own.find(i => i.unit_key === null);
  return railWs(ws, IV_WS_TITLES[ws], 'needs_you', [], { repo: own[0].repo, planned_units: null, needs_you_count: needs.length, needs: needs.slice(0, 3),
    framing_need: loose ? { item_id: loose.id, kind: loose.kind } : null });
}));

/**
 * `?scene=decision|recovery|recovery-cleared|long|missing` on the sidebar or the dashboard: `{answer, stored, unfold}`
 * (`answer`: the scene's `__fcV2Scene`; `stored`: the sidebar's open items; `unfold`: the stack shows every item),
 * else undefined. `check` (`not_checked`, `present`, `unavailable`) is the recovery's re-check state; its `Check
 * again` (`POST .../recheck`) reads `present`.
 */
export function interventionScene(scene, surface, check = 'not_checked') {
  if (!INTERVENTION_SCENES.includes(scene)) return undefined;
  let state = ['present', 'unavailable'].includes(check) ? check : 'not_checked';
  let checkedMs;
  const read = () => ivSceneItems(scene, state, checkedMs);
  const base = surface === 'sidebar' ? RAIL_STATUS : V2_STATUS;
  const answer = (route, query = '') => {
    const [items, details] = read();
    const q = new URLSearchParams(query);
    const inbox = railInbox(q.get('scope') === 'session' ? 'session' : 'global', items);
    if (route === '/status') return { ...base, attention: { ...base.attention, need_you_count: inbox.summary.need_you_count, preview: inbox.summary.preview,
      maintenance_count: 0 } };
    if (route === '/v2/inbox') return inbox;
    if (route === IV_RECHECK_PATH && scene === 'recovery') {
      state = 'present';
      checkedMs = Date.now();
      return { ok: true, check: state, checked_ms: checkedMs, throttled: false };
    }
    if (route.startsWith('/v2/inbox/')) return details[decodeURIComponent(route.slice('/v2/inbox/'.length))] ?? ivClosed();
    if (route === '/v2/workstreams') return q.has('status') ? railList('global', []) : ivWorkstreams(q.get('scope') === 'session' ? 'session' : 'global', items);
    // Its Workstreams record no human decision yet (`human_decision_count` 0): an empty Ledger.
    if (route === '/v2/trail') return { ...V2_TRAIL, items: [], total_count: 0, facets: { by_category: {}, by_repo: {}, by_result_tone: {}, by_actor_kind: {} } };
    if (route.startsWith('/v2/workstreams/')) {
      const ws = ivWorkstreams('global', items).workstreams.find(w => route === `/v2/workstreams/${w.workstream}`);
      return ws === undefined ? undefined : railDetail(ws);
    }
    return undefined;
  };
  const [, , open] = read();
  // More open items than the stack's fold (3) shows: the scene unfolds it.
  return { answer, stored: { 'rail.items': open, 'rail.filter': 'all' }, unfold: open.length > 3 };
}
const ivClosed = () => Promise.reject({ status: 404, body: { detail: { code: 'not_found', message: 'No such inbox item.' } } });

/** `[iv-<scene>[/<check>] <path>, [model, payload]]` for every scene path (validated like `V2_SCHEMAS`). */
export const interventionSceneFixtures = () => INTERVENTION_SCENES.flatMap(scene => (scene === 'recovery' ? ['not_checked', 'present', 'unavailable'] : ['not_checked'])
  .flatMap(check => {
    const { answer } = interventionScene(scene, 'sidebar', check);
    const [items, details] = ivSceneItems(scene, check);
    const ws = ivWorkstreams('global', items).workstreams.map(w => [`/v2/workstreams/${w.workstream}`, 'WorkstreamDetailResponse']);
    return [['/status', 'StatusResponse'], ['/v2/inbox?scope=global', 'InboxResponse'], [`/v2/inbox?scope=session&session_id=${RAIL_SESSION}`, 'InboxResponse'],
      ['/v2/workstreams?scope=session', 'WorkstreamListResponse'], ...ws, ...Object.keys(details).map(id => [`/v2/inbox/${id}`, 'InterventionDetailResponse'])]
      .map(([path, model]) => [`iv-${scene}/${check} ${path}`, [model, answer(...path.split('?'))]]);
  }));
"""
