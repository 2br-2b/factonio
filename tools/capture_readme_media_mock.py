"""README capture harness mock data: the shared `/v2` fixtures and `bootPlugin` helper served as
`/__harness/mock-data.js` (`tools/capture_readme_media.py`).
"""

from __future__ import annotations

from capture_readme_media_cards import CARDS_SCENE_JS
from capture_readme_media_insights import INSIGHTS_SCENES_JS
from capture_readme_media_interventions import INTERVENTION_SCENES_JS
from capture_readme_media_retry import RETRY_SCENES_JS
from capture_readme_media_verify import VERIFY_SCENES_JS


SHARED_MOCK_DATA_JS = r"""
// ---------------------------------------------------------------------------
// /v2 fixtures (shapes of dashboard/schemas.py, checked by tests/test_desktop_plugin.py). One section per
// surface: each Unit edits only its own section. `bootPlugin` answers `/status` and `/v2/*` from here.
// ---------------------------------------------------------------------------
const V2_NOW = Date.now();
const V2_REPO = 'omnim-ai-factonio';
const V2_WS = 'omnim-ai-factonio-ui-v2-w2-thin-desktop-ui';
const V2_HEAD = '9c4e1a27d3b5f6a7c8d9e0f1a2b3c4d5e6f7a8b9';
const pf = (effective, source = 'default', value = null) => ({ value, inherited: effective, effective, source });
/** Fixture `framing_steps` from a fixture `framing` (no cards, arenas or needs; a scene overrides `framing_steps`). */
const FRAMING_STEP = { queued: 'pending', running: 'running', done: 'pass', awaiting: 'awaiting', skipped: 'skipped', attention: 'warn' };
export const framingSteps = (framing) => [['define', 'Define'], ['design', 'Design']].map(([phase, label]) => ({ phase, label,
  status: FRAMING_STEP[framing[phase]] ?? 'pending', card_count: 0, latest: null, wall_seconds: null, started_ms: null, ended_ms: null,
  need: null, arena_count: 0 }));
export const v2Action = (o) => ({ enabled: true, disabled_reason: null, method: 'POST', pins: {}, inputs: [], confirmation: 'confirm', accepts_idempotency_key: false, ...o });
const LAND = v2Action({
  kind: 'land_change', label: 'Land #352', consequence_label: `Merges change 352 of omnim-ai/factonio at ${V2_HEAD.slice(0, 7)} (squash).`,
  endpoint: '/land-change', pins: { repo: 'omnim-ai/factonio', change_id: 352, expected_head_sha: V2_HEAD, method: 'squash', workstream: V2_WS }, confirmation: 'hold_or_sha',
});

// ===== v2 fixtures: status (Beacon, capability gate) =====
export const V2_CAPABILITIES = [
  'arena_evaluate', 'countersign', 'harness_approve', 'harness_audit', 'land_change', 'metrics_history', 'panel_evaluate', 'publish_change',
  'record_decision', 'refresh_gate', 'repo_settings', 'trail_audit', 'workstream_archive', 'workstream_report', 'v2_events', 'v2_inbox',
  'v2_insights', 'v2_insights_performance', 'v2_interventions', 'v2_meta_taxonomy', 'v2_policy', 'v2_recheck_blocker', 'v2_refresh', 'v2_repos', 'v2_trail', 'v2_trail_decisions',
  'v2_workstreams',
];
export const V2_ATTENTION = {
  need_you_count: 4, running_count: 3, audit_count: 1, outside_need_you_count: null, maintenance_count: 0,
  preview: [{ kind: 'land_change', title: 'PR #352 is ready to land' }, { kind: 'reply_blocked', title: 'Choose where the sidebar keeps open units' },
    { kind: 'approve_design', title: 'Quota badge design' }, { kind: 'approve_harness', title: 'Harness commands changed in omnim-ai/factonio' }],
};
export const V2_STATUS = {
  ok: true, repos_count: 3, counts: { running: 3, blocked: 1, triage: 0, unresolved_attention: 4 }, models: {}, cross_model_warning: null,
  api_version: 1, capabilities: V2_CAPABILITIES, attention: V2_ATTENTION,
};

// ===== v2 fixtures: meta, events, refresh =====
export const V2_TAXONOMY = {
  version: '1',
  decision_types: [{ code: 'land_change', label: 'Change landed', category: 'gate', importance: 'key', aliases: ['merge_pr'] }],
  results: [{ code: 'pass', label: 'Pass', tone: 'ok' }, { code: 'merged', label: 'Merged', tone: 'ok' }, { code: 'reject', label: 'Reject', tone: 'bad' }],
  categories: [{ code: 'gate', label: 'Gate' }, { code: 'human', label: 'Human' }],
  stages: [{ code: 'build', label: 'Build' }, { code: 'mechanical_verification', label: 'Mechanical Verification' }, { code: 'ai_verification', label: 'AI Verification' }, { code: 'merge_gate', label: 'Merge Gate' }],
  workstream_statuses: [{ code: 'needs_you', label: 'Needs you' }, { code: 'attention', label: 'Attention' }, { code: 'in_progress', label: 'In progress' }, { code: 'waiting', label: 'Waiting' }, { code: 'done', label: 'Done' }],
  inbox_kinds: [['land_change', 'Land change'], ['approve_design', 'Approve design'], ['approve_harness', 'Approve harness'], ['reply_blocked', 'Blocked card'],
    ['review_rejection', 'Rejected'], ['publish_change', 'Publish change'], ['audit_finding', 'Audit finding']].map(([code, label]) => ({ code, label })),
  inbox_lanes: [['needs_you', 'Needs you'], ['handled', 'Being handled'], ['maintenance', 'Maintenance']].map(([code, label]) => ({ code, label })),
  merge_states: [['not_started', 'Not started'], ['checking', 'Checking'], ['held', 'Held'], ['ready', 'Ready to merge'], ['merged', 'Merged']]
    .map(([code, label]) => ({ code, label })),
  intervention_types: [['decision', 'Decision'], ['blocker', 'Blocker'], ['gate', 'Gate'], ['message', 'Message']].map(([code, label]) => ({ code, label })),
  phases: [{ code: 'build', label: 'Build' }, { code: 'merge', label: 'Merge' }, { code: 'verify', label: 'Verify' }],
  card_phases: [['define', 'Define'], ['design', 'Design'], ['build', 'Build'], ['verify-code', 'Code Check'], ['verify-behavior', 'Behavior Check'],
    ['verify-formal', 'Formal Check']].map(([code, label]) => ({ code, label })),
  evidence_keys: ['change_id', 'pr_number', 'head_sha', 'commit', 'proof_command', 'url'],
};
export const V2_EVENTS_FIRST = { cursor: 'c1', reset: false, events: [] };
export const V2_REFRESH = { summaries_kicked: true, gate_refresh_kicked: false };

// ===== v2 fixtures: inbox (Unit 3) =====
// Four needs-you items (the V2_ATTENTION previews) and one being-handled rejection whose countersign waits on a retry;
// one open audit finding is counted (`summary.audit_count`), never listed.
const V2_LAND_ID = 'land_change-3f9a1c2b7d4e5f60';
const V2_REPLY_ID = 'reply_blocked-7a2e4c91d0b35f86';
const V2_DESIGN_ID = 'approve_design-2c5f8e0a91b4d736';
const V2_WS_RATE = 'acme-payments-api-rate-limit-i42';
const V2_HARNESS_ID = 'approve_harness-8c1d0e7a2b9f4a63';
/** Who can act on each gate kind (`interventions.GATE_WHO`). */
const GATE_WHO = { approve_design: 'The Repository owner.', publish_change: 'The Repository owner. The publish policy of {repo} is \u201cask\u201d.',
  land_change: 'The Repository owner. The landing policy of {repo} is \u201cask\u201d.', review_rejection: 'The Repository owner, by countersigning the round.',
  approve_harness: 'The Repository owner. Workers cannot approve a harness.' };
/** An opaque fixture `request_key` of item `id`. */
const fixtureKey = (id) => `k${[...String(id)].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 7).toString(16).padStart(8, '0')}`;
/** The served `intervention` of a gate item (`interventions.gate_brief`): its title as headline and who can act. */
const gateBrief = (id, kind, headline, repo) => ({ type: 'gate', provenance: 'projected', unavailable_reason: null, headline, why: null,
  who_can_act: (GATE_WHO[kind] ?? GATE_WHO.approve_design).replace('{repo}', repo ?? 'this Repository'), options: [], recommendation: null, condition: null,
  parked: null, replies_since: 0, message_clipped: false, responses: [], request_key: fixtureKey(id) });
/** The served `intervention` of a worker's structured `decision` on card `card` (`title`): option drafts, then the generic one. */
const decisionBrief = (id, card, title, headline, why, options, recommended, recWhy) => {
  const effect = 'Puts this draft in the chat composer. Nothing is sent or changed until you send it.';
  const head = `Re: Factonio card ${card} (${title})`;
  return { type: 'decision', provenance: 'structured', unavailable_reason: null, headline, why, who_can_act: 'The Repository owner.',
    options: options.map(([oid, label, consequence]) => ({ id: oid, label, consequence, recommended: oid === recommended })),
    recommendation: { option_id: recommended, why: recWhy }, condition: null, parked: null, replies_since: 0, message_clipped: false, request_key: fixtureKey(id),
    responses: [...options.map(([oid, label]) => ({ id: oid, label: `Draft answer: ${label}`, effect, draft: `${head}\nDecision: ${label}\n\nNotes: `, generic: false })),
      { id: 'reply', label: 'Draft a reply', effect, draft: `${head}\n\nMy reply: `, generic: true }] };
};
export const V2_INBOX = {
  scope: 'global', summary: V2_ATTENTION, version: 'i1',
  items: [{
    id: V2_LAND_ID, kind: 'land_change', needs_you: true, title: 'PR #352 is ready to land',
    sentence: 'A verified Change with a green Merge Gate waits for you to land it.', context: 'UI-v2 Wave 2: thin desktop UI', workstream: V2_WS,
    unit_key: 'pr:352', repo: V2_REPO, card_id: 't_9c9cc2a2', created_ms: V2_NOW - 600000, deep_link: `/v2/workstreams/${V2_WS}`, actions: [LAND], in_session: null,
    intervention: gateBrief(V2_LAND_ID, 'land_change', 'PR #352 is ready to land', V2_REPO),
  }, {
    id: V2_REPLY_ID, kind: 'reply_blocked', needs_you: true, title: 'Choose where the sidebar keeps open units',
    sentence: 'A worker needs your decision to continue.', context: 'Per session, or one set shared by every session?', workstream: V2_WS,
    unit_key: null, repo: V2_REPO, card_id: 't_1c246b01', created_ms: V2_NOW - 900000, deep_link: `/v2/workstreams/${V2_WS}`, actions: [], in_session: null,
    intervention: decisionBrief(V2_REPLY_ID, 't_1c246b01', 'Choose where the sidebar keeps open units', 'Should open units be remembered per chat or shared by every chat?',
      'The sidebar keeps the units you open across remounts. Where that set lives decides what a second chat shows when you switch to it.',
      [['per-chat', 'One set per chat', 'Each chat reopens its own units. A new chat starts with none open.'],
        ['shared', 'One set shared by every chat', 'Every chat shows the same open units, so opening one in a chat opens it everywhere.']],
      'per-chat', 'A chat is the owner\u2019s context: units opened for one goal should not crowd another.'),
  }, {
    id: V2_DESIGN_ID, kind: 'approve_design', needs_you: true, title: 'Quota badge design',
    sentence: 'A design waits for your approval before Build starts.', context: 'Token-bucket rate limiting for /v1/events', workstream: V2_WS_RATE,
    unit_key: null, repo: 'acme-payments-api', card_id: 't_des42', created_ms: V2_NOW - 1000000, deep_link: `/v2/workstreams/${V2_WS_RATE}`, actions: [], in_session: null,
    intervention: gateBrief(V2_DESIGN_ID, 'approve_design', 'Quota badge design', 'acme-payments-api'),
  }, {
    id: V2_HARNESS_ID, kind: 'approve_harness', needs_you: true, title: 'Harness commands changed in omnim-ai/factonio',
    sentence: 'The live .factonio/ harness is not approved; Mechanical Verification waits for you.', context: 'Two commands were added since the last approval.', workstream: null,
    unit_key: null, repo: V2_REPO, card_id: null, created_ms: V2_NOW - 1200000, deep_link: `/v2/repos/${V2_REPO}/harness`, actions: [v2Action({
      kind: 'approve_harness', label: 'Approve harness', consequence_label: 'Approves the reviewed .factonio/ command digest feedbeef00 of omnim-ai-factonio for Mechanical Verification.',
      endpoint: `/repos/${V2_REPO}/harness/approve`, pins: { expected_digest: 'feedbeef00' }, confirmation: 'hold_or_sha',
    })], in_session: null, intervention: gateBrief(V2_HARNESS_ID, 'approve_harness', 'Harness commands changed in omnim-ai/factonio', V2_REPO),
  }, {
    id: 'review_rejection-51b7e09c3a2d8f14', kind: 'review_rejection', needs_you: false, title: 'Rail, Beacon popover and ::your-turn',
    sentence: 'Retry 2 of 4 is running.', context: 'Build Retry 2 of 4 is running; countersign opens when it ends.',
    workstream: V2_WS, unit_key: 'pr:356', repo: V2_REPO, card_id: 't_6e2a90b1', created_ms: V2_NOW - 2400000, deep_link: `/v2/workstreams/${V2_WS}`, actions: [v2Action({
      kind: 'countersign', label: 'Countersign', consequence_label: 'Accepts the rejected round of change 356 at 51b7e09 and sends it to the Merge Gate.',
      endpoint: '/countersign', enabled: false, disabled_reason: 'A Build retry is running; countersign opens when it ends.', accepts_idempotency_key: true,
    })], in_session: null, intervention: gateBrief('review_rejection-51b7e09c3a2d8f14', 'review_rejection', 'Rail, Beacon popover and ::your-turn', V2_REPO),
  }],
};

// ===== v2 fixtures: workstreams + Unit Inspector (Unit 3) =====
const V2_CHANGE = { forge: 'github', change_id: 352, url: null, head_sha: V2_HEAD, state: 'open' };
const V2_UNIT = { key: 'pr:352', title: 'v2 client foundation', state: 'gate_wait', spine: ['pass', 'pass', 'pass', 'pass'], badge: 'Ready to land', tone: 'warn',
  change: V2_CHANGE, featured_stage: 'merge_gate', status_line: 'Land #352', active_seconds: 4300, live_anchors_ms: [],
  need: { item_id: V2_LAND_ID, kind: 'land_change' } };
const V2_SUMMARY = {
  workstream: V2_WS, title: 'UI-v2 Wave 2: thin desktop UI', repo: V2_REPO, mode: 'feature', status: 'needs_you', status_label: 'Needs you', status_reason: null,
  tone: 'warn', framing: { define: 'done', design: 'done' }, planned_units: 7, done_units: 1, running_count: 1, needs_you_count: 2, active: true, audit_count: 1,
  latest_activity_ms: V2_NOW - 600000, created_ms: V2_NOW - 86400000, version: 'w1', human_decision_count: 3,
  framing_steps: framingSteps({ define: 'done', design: 'done' }), paused: false,
  needs: [{ item_id: V2_LAND_ID, kind: 'land_change', title: 'PR #352 is ready to land', unit_key: 'pr:352' },
    { item_id: V2_REPLY_ID, kind: 'reply_blocked', title: 'Choose where the sidebar keeps open units', unit_key: null }],
  framing_need: { item_id: V2_REPLY_ID, kind: 'reply_blocked' }, framing_active: null, in_session: null,
  units: [V2_UNIT, { key: 'pr:356', title: 'Rail, Beacon popover and ::your-turn', state: 'running', spine: ['running', 'pending', 'fail', 'pending'],
    badge: 'Retry 2 of 4', tone: 'info', change: { ...V2_CHANGE, change_id: 356 }, featured_stage: 'build',
    status_line: 'Build Retry 2 of 4 is running; countersign opens when it ends.', active_seconds: 1500, live_anchors_ms: [V2_NOW - 252000], need: null }],
};
const V2_SUMMARY_DONE = {
  ...V2_SUMMARY, workstream: 'omnim-ai-factonio-ws6-stack-matrix', title: 'WS-6: stack support matrix', status: 'done', status_label: 'Done', tone: 'ok',
  planned_units: 3, done_units: 3, running_count: 0, needs_you_count: 0, active: false, audit_count: 0, created_ms: V2_NOW - 172800000, version: 'w2', needs: [], framing_need: null,
  units: [{ key: 'pr:350', title: 'README stack support matrix', state: 'merged', spine: ['pass', 'pass', 'pass', 'pass'], badge: 'Merged', tone: 'ok',
    change: { ...V2_CHANGE, change_id: 350, state: 'merged' }, featured_stage: 'merge_gate', status_line: 'Merged', active_seconds: 3900, live_anchors_ms: [], need: null }],
};
const V2_SUMMARY_DESIGN = {
  ...V2_SUMMARY_DONE, workstream: V2_WS_RATE, title: 'Token-bucket rate limiting for /v1/events', repo: 'acme-payments-api',
  status: 'needs_you', status_label: 'Needs you', tone: 'warn', framing: { define: 'done', design: 'awaiting' }, planned_units: null, done_units: 0,
  needs_you_count: 1, needs: [{ item_id: V2_DESIGN_ID, kind: 'approve_design', title: 'Quota badge design', unit_key: null }],
  framing_need: { item_id: V2_DESIGN_ID, kind: 'approve_design' }, human_decision_count: 0,
  framing_steps: framingSteps({ define: 'done', design: 'awaiting' }),
  latest_activity_ms: V2_NOW - 1000000, created_ms: V2_NOW - 3600000, version: 'w3', units: [],
};
export const V2_WORKSTREAMS = {
  scope: 'global', workstreams: [V2_SUMMARY, V2_SUMMARY_DESIGN, V2_SUMMARY_DONE], next_cursor: null, has_more: false, total_count: 3,
  counts: { needs_you: 2, attention: 0, in_progress: 0, waiting: 0, done: 1 },
};
const { needs: _v2Needs, framing_need: _v2FramingNeed, framing_active: _v2FramingActive, in_session: _v2InSession, ...V2_SUMMARY_FIELDS } = V2_SUMMARY;
export const V2_WORKSTREAM_DETAIL = {
  ...V2_SUMMARY_FIELDS, arenas: [], framing_cards: [], actions: [], pause: null, units: [{
    ...V2_UNIT, fast_path: false, retry: null,
    stage_flow: [
      { stage: 'build', label: 'Build', status: 'pass', started_ms: V2_NOW - 7200000, ended_ms: V2_NOW - 5400000 },
      { stage: 'mechanical_verification', label: 'Mechanical Verification', status: 'pass', started_ms: V2_NOW - 5400000, ended_ms: V2_NOW - 4800000 },
      { stage: 'ai_verification', label: 'AI Verification', status: 'pass', started_ms: V2_NOW - 4800000, ended_ms: V2_NOW - 3600000 },
      { stage: 'merge_gate', label: 'Merge Gate', status: 'pass', started_ms: V2_NOW - 3600000, ended_ms: V2_NOW - 600000 },
    ],
    checks: [{ group: 'desktop', name: 'desktop-test', state: 'pass', url: null, repro_command: 'bun run desktop:test', duration_seconds: 41.2 }],
    merge_gate: { state: 'pass', method: 'squash', head_sha: V2_HEAD, cells: [{ key: 'ci', label: 'CI', state: 'ok', value: 'Passed' }, { key: 'reviews', label: 'Reviews', state: 'ok', value: 'Approved' },
      { key: 'branch', label: 'Branch', state: 'ok', value: 'Up to date' }], snapshot_ms: V2_NOW - 60000, stale: false },
    rounds: [{ index: 1, started_ms: V2_NOW - 7200000, ended_ms: V2_NOW - 3600000, duration_seconds: 3600, verdicts: { 'verify-code': 'pass', 'verify-behavior': 'pass' }, cards: [
      { id: 't_9c9cc2a2', phase: 'build', title: '[build] v2 client foundation', status: 'done', verdict: null, vendor: 'anthropic', model_short: 'claude-sonnet-5-5', active_seconds: 3400, anchor_epoch_ms: null, panel_id: null },
      { id: 't_53ba982e', phase: 'verify-code', title: '[verify:code] #352', status: 'done', verdict: 'pass', vendor: 'openai', model_short: 'gpt-6.1', active_seconds: 900, anchor_epoch_ms: null, panel_id: null },
    ] }],
    panel: null, countersign: null, actions: [LAND], active_seconds: 4300, wall_seconds: 3600, anchor_epoch_ms: null, live_anchors_ms: [],
  }],
};
const { needs: _v2DesignNeeds, framing_need: _v2DesignFramingNeed, framing_active: _v2DesignFramingActive, in_session: _v2DesignInSession,
  ...V2_SUMMARY_DESIGN_FIELDS } = V2_SUMMARY_DESIGN;
export const V2_WORKSTREAM_DETAIL_RATE = { ...V2_SUMMARY_DESIGN_FIELDS, arenas: [], framing_cards: [], actions: [], pause: null, units: [] };

// ===== v2 fixtures: ledger (Unit 4) =====
const ledgerItem = (o) => ({
  ts: new Date(o.ts_ms).toISOString(), code: o.canonical_code, kind: o.canonical_code, category: 'gate', importance: 'key', result: null,
  result_label: 'Recorded', result_tone: 'info', actor: 'orchestrator', actor_kind: 'system', workstream: V2_WS, repo: V2_REPO, repo_registered: true,
  card_id: null, phase: null, evidence: {}, supersedes_id: null, superseded_by: [], is_superseded: false, flagged: false, flag_kinds: [], finding_resolution: null, ...o,
});
export const V2_TRAIL = {
  items: [
    ledgerItem({ id: 'd_v2fixture0003', ts_ms: V2_NOW - 300000, canonical_code: 'note', label: 'Note', category: 'human', actor: 'human', actor_kind: 'human', phase: 'merge', why: 'Checked the Insights capture against the prototype at 1240px.', evidence: { screenshot: 'docs/images/dashboard.png' } }),
    ledgerItem({ id: 'd_v2fixture0001', ts_ms: V2_NOW - 900000, canonical_code: 'land_change', label: 'Change landed', result: 'merged', result_label: 'Merged', result_tone: 'ok', card_id: 't_9c9cc2a2', phase: 'merge', why: 'PR #351 merged after every gate passed.', evidence: { change_id: 351, head_sha: '06c2ff04' } }),
    ledgerItem({ id: 'd_v2fixture0002', ts_ms: V2_NOW - 86400000 - 3600000, canonical_code: 'override_code_check', label: 'Override', category: 'human', importance: 'attention', actor: 'human', actor_kind: 'human', result_tone: 'warn', result_label: 'Override', phase: 'verify', why: 'Accepted a flaky e2e timeout on PR #349.', evidence: { failing_check: 'e2e-linux' }, flagged: true, flag_kinds: ['weak_evidence'], finding_resolution: 'note_only' }),
  ],
  next_cursor: null, has_more: false, total_count: 3,
  facets: { by_category: { gate: 1, human: 2 }, by_repo: { [V2_REPO]: 3 }, by_result_tone: { ok: 1, info: 1, warn: 1 }, by_actor_kind: { system: 1, human: 2 } },
  evidence_draft: { model_configured: false },
};

// ===== v2 fixtures: ledger evidence draft (`?tab=ledger&draft=ready|partial|unconfigured`) =====
// Three flagged rows (two a correction closes, one reserved), and the read-only `POST /v2/trail/evidence-draft`
// answer of each state: `ready` drafted with a model, `partial` the model timed out, `unconfigured` no model slot.
export const V2_DRAFT_STATES = ['ready', 'partial', 'unconfigured'];
export const V2_DRAFT_TRAIL = {
  items: [
    ledgerItem({ id: 'd_draftfixture01', ts_ms: V2_NOW - 600000, canonical_code: 'land_change', label: 'Change landed', result: 'merged', result_label: 'Merged', result_tone: 'ok', card_id: 't_9c9cc2a2', phase: 'merge', why: 'PR #349 merged after every gate passed.', evidence: { merged_pr: 349, pr_url: 'https://github.com/omnim-ai/factonio/pull/349' }, flagged: true, flag_kinds: ['weak_evidence'], finding_resolution: 'correction' }),
    ledgerItem({ id: 'd_draftfixture02', ts_ms: V2_NOW - 4200000, canonical_code: 'mechanical_verification', label: 'Mechanical Verification', result: 'pass', result_label: 'Passed', result_tone: 'ok', actor: 'factonio', phase: 'verify', why: 'Harness receipt for PR #344.', evidence: { receipt: 'd_bda968de6a29' }, flagged: true, flag_kinds: ['weak_evidence'], finding_resolution: 'note_only' }),
    ledgerItem({ id: 'd_draftfixture03', ts_ms: V2_NOW - 86400000, canonical_code: 'escalation', label: 'Escalation', result_label: 'Escalated', result_tone: 'warn', actor: 'watchdog', phase: 'build', why: 'Retry limit reached on the Ledger pager unit.', flagged: true, flag_kinds: ['missing_evidence', 'unclosed_escalation'], finding_resolution: 'correction' }),
  ],
  next_cursor: null, has_more: false, total_count: 3,
  facets: { by_category: { gate: 3 }, by_repo: { [V2_REPO]: 3 }, by_result_tone: { ok: 2, warn: 1 }, by_actor_kind: { system: 3 } },
  evidence_draft: { model_configured: true },
};
const draftedRow = (key, value, source, ref, quote, confidence) => ({ key, value, source, ref, quote, confidence });
const RECORD_ROWS = [
  draftedRow('pr_number', '349', 'Row evidence', 'merged_pr', 'merged_pr: 349', 'high'),
  draftedRow('url', 'https://github.com/omnim-ai/factonio/pull/349', 'Row evidence', 'pr_url', 'pr_url: https://github.com/omnim-ai/factonio/pull/349', 'high'),
];
const evidenceDraft = (status, rows, why, unverified, session, model) => ({
  decision_id: 'd_draftfixture01', status, closes_finding: rows.length > 0, draft: { kind: 'correction', phase: 'merge', why, evidence: rows }, unverified,
  sources: [{ kind: 'trail', available: true, reason: null }, { kind: 'card', available: true, reason: null }, session], model,
});
export const V2_EVIDENCE_DRAFTS = {
  ready: evidenceDraft('drafted', [...RECORD_ROWS, draftedRow('commit', '9c4e1a27d3b5e0f41a6c8d2b7e5f3a9c0d1b2e4f', 'Session', 'sess_7f21', 'landed at 9c4e1a27d3b5e0f41a6c8d2b7e5f3a9c0d1b2e4f after the squash', 'medium')],
    'PR #349 landed at 9c4e1a27d3b5; the row recorded it under merged_pr and pr_url.', [{ claim: 'CI run link', reason: 'no run URL appears in any excerpt.' }],
    { kind: 'session', available: true, reason: null }, { slot: 'factonio_evidence', model_short: 'claude-haiku-4-5' }),
  partial: evidenceDraft('partial', RECORD_ROWS, 'PR #349 is the merged Change; the row recorded it under merged_pr and pr_url.', [],
    { kind: 'session', available: false, reason: 'the evidence model timed out' }, null),
  unconfigured: evidenceDraft('drafted', RECORD_ROWS, 'PR #349 is the merged Change; the row recorded it under merged_pr and pr_url.', [],
    { kind: 'session', available: false, reason: 'no evidence model is set' }, null),
};
/** The `draft=<state>` scene: `/status` advertises `v2_evidence_draft`, the Ledger serves the flagged rows. */
export function v2DraftScene(state) {
  const status = { ...V2_STATUS, capabilities: [...V2_CAPABILITIES, 'v2_evidence_draft'] };
  const trail = state === 'unconfigured' ? { ...V2_DRAFT_TRAIL, evidence_draft: { model_configured: false } } : V2_DRAFT_TRAIL;
  const inbox = { ...V2_INBOX, summary: { ...V2_INBOX.summary, audit_count: V2_DRAFT_TRAIL.items.length } };
  const answers = { '/status': status, '/v2/trail': trail, '/v2/inbox': inbox, '/v2/trail/evidence-draft': V2_EVIDENCE_DRAFTS[state] };
  return (route) => answers[route];
}
const V2_DRAFT_ROUTES = { '/status': 'StatusResponse', '/v2/trail': 'LedgerResponse', '/v2/inbox': 'InboxResponse', '/v2/trail/evidence-draft': 'EvidenceDraftResponse' };
/** Fixture path -> model of every `draft=` scene answer: `<route>?draft=<state>` reads that scene. */
export const V2_DRAFT_SCHEMAS = Object.fromEntries(V2_DRAFT_STATES.flatMap(s => Object.entries(V2_DRAFT_ROUTES).map(([route, model]) => [`${route}?draft=${s}`, model])));

// `GET /v2/trail?workstream=<ws>&unit=pr:352&preset=human&limit=20`: the Inspector's `Decisions on this unit`.
export const V2_UNIT_TRAIL = { ...V2_TRAIL, total_count: 2, facets: { by_category: { human: 2 }, by_repo: { [V2_REPO]: 2 }, by_result_tone: { ok: 1, info: 1 }, by_actor_kind: { human: 2 } },
  items: [
    ledgerItem({ id: 'd_v2fixture0005', ts_ms: V2_NOW - 300000, canonical_code: 'note', label: 'Note', category: 'human', actor: 'tozes', actor_kind: 'human', card_id: 't_9c9cc2a2', phase: 'merge', why: 'Checked the Work tab capture against the prototype at 1440 px; ready to land.' }),
    ledgerItem({ id: 'd_v2fixture0004', ts_ms: V2_NOW - 5400000, canonical_code: 'reply', label: 'Reply', category: 'human', actor: 'tozes', actor_kind: 'human', card_id: 't_9c9cc2a2', phase: 'build', why: 'Keep the live feed cursor in memory; the server owns replay.' }),
  ] };

// ===== v2 fixtures: insights (Unit 4) =====
// 30 daily UTC buckets; the tiles are the window totals the server folds from them (value, previous window, delta).
const HOUR_MS = 3600000;
const DAY_MS = 86400000;
const qualityBucket = ([start_ms, end_ms], i) => {
  const units = 5 + ((i * 7) % 4);
  const codePass = Math.max(0, units - (i % 9 === 0 ? 1 : 0));
  const behPass = Math.max(0, units - (i % 7 === 3 ? 1 : 0));
  return {
    start_ms, end_ms,
    code_check: { pass: codePass, total: units }, behavior_check: { pass: behPass, total: units },
    escapes: { escaped: i === 11 || i === 23 ? 1 : 0, verified: units }, retries: { retries: i % 3 === 0 ? 1 : 0, units },
    workstreams_started: [1, 0, 1, 1, 0, 1][i % 6] + (i % 10 === 4 ? 1 : 0),
  };
};
/** Contiguous oldest-first edges: 24 hours of `day` (or the rolling 24 ending with this hour), 7 or 30 UTC days, or
 * 20 three-day all-time buckets. */
function insightsEdges(range, day) {
  const edges = (n, width, end) => Array.from({ length: n }, (_, i) => [end - (n - i) * width, end - (n - 1 - i) * width]);
  if (range === '24h') return edges(24, HOUR_MS, day ? Date.parse(`${day}T00:00:00Z`) + DAY_MS : Math.floor(V2_NOW / HOUR_MS) * HOUR_MS + HOUR_MS);
  const [n, width] = { '7d': [7, DAY_MS], all: [20, 3 * DAY_MS] }[range] ?? [30, DAY_MS];
  return edges(n, width, Math.floor(V2_NOW / DAY_MS) * DAY_MS + DAY_MS);
}
const insightsBuckets = insightsEdges('30d').map(qualityBucket);
const sumOf = (f) => insightsBuckets.reduce((n, b) => n + f(b), 0);
const insightsTile = (key, label, num, den, previous) => {
  const value = den ? num / den : null;
  return { key, label, value, previous, delta: value !== null && previous !== null ? value - previous : null, numerator: num, denominator: den };
};
const unitsTotal = sumOf(b => b.retries.units);
export const V2_INSIGHTS = {
  range: '30d', repo: null, generated_ms: V2_NOW, buckets: insightsBuckets,
  tiles: [
    insightsTile('code_check_pass_rate', 'Code Check pass rate', sumOf(b => b.code_check.pass), sumOf(b => b.code_check.total), 0.86),
    insightsTile('behavior_check_pass_rate', 'Behavior Check pass rate', sumOf(b => b.behavior_check.pass), sumOf(b => b.behavior_check.total), 0.9),
    insightsTile('escape_rate', 'Escape rate', sumOf(b => b.escapes.escaped), sumOf(b => b.escapes.verified), 0.03),
    insightsTile('avg_retries', 'Avg retries per unit', sumOf(b => b.retries.retries), unitsTotal, 0.14),
    { ...insightsTile('workstreams_count', 'Workstreams started', sumOf(b => b.workstreams_started), 1, 18), denominator: 1 },
  ],
  phase_durations: [
    { phase: 'define', label: 'Define', median_seconds: 370, p90_seconds: 842, count: 18 },
    { phase: 'design', label: 'Design', median_seconds: 1260, p90_seconds: 2400, count: 6 },
    { phase: 'build', label: 'Build', median_seconds: 1800, p90_seconds: 5400, count: unitsTotal },
    { phase: 'verify-code', label: 'Code Check', median_seconds: 540, p90_seconds: 1320, count: unitsTotal },
    { phase: 'verify-behavior', label: 'Behavior Check', median_seconds: 780, p90_seconds: 1800, count: unitsTotal },
  ],
};

// ===== v2 fixtures: insights performance (`performance=1`) =====
// Synthetic worker and Mechanical Verification series over the served buckets: a gap where a bucket has no samples
// (every 11th from the 7th, plus every 5th from the 3rd for Formal) and the worker phase / route narrowing.
const PERF_METRICS = [['run_seconds', 'seconds', 1180], ['step_seconds', 'seconds', 28], ['call_seconds', 'seconds', 9.4],
  ['output_tokens_per_call', 'tokens', 640], ['calls_per_run', 'calls', 34], ['mechanical_seconds', 'seconds', 212], ['formal_seconds', 'seconds', 96]];
const PERF_PHASES = { build: 1.25, define: 0.8, 'verify:code': 0.55, 'verify:behavior': 0.7 };
const PERF_ROUTES = { anthropic: 1.1, 'openai-codex': 0.75, vertex: 0.9 };
const round1 = (v) => Math.round(v * 10) / 10;
function perfSeries([metric, unit, base], k, edges, scale) {
  const worker = metric !== 'mechanical_seconds' && metric !== 'formal_seconds';
  const points = edges.map(([start_ms, end_ms], i) => {
    const gap = i % 11 === 6 || (metric === 'formal_seconds' && i % 5 === 2) || start_ms > V2_NOW;
    const median = round1(base * (worker ? scale : 1) * (1 + 0.28 * Math.sin(i / (1.7 + k / 3) + k) + 0.012 * i * (k % 3 - 1)));
    const count = gap ? 0 : 2 + ((i * 5) % 7);
    return gap ? { start_ms, end_ms, state: 'empty', count: 0, median: null, p90: null }
      : { start_ms, end_ms, state: 'ok', count, median, p90: round1(median * (1.45 + 0.2 * Math.cos(i))) };
  });
  const ok = points.filter(p => p.count > 0);
  const sorted = ok.map(p => p.median).sort((a, b) => a - b);
  return { metric, unit, state: ok.length ? 'ok' : 'empty', count: ok.reduce((n, p) => n + p.count, 0), median: sorted[sorted.length >> 1] ?? null,
    p90: ok.length ? Math.max(...ok.map(p => p.p90)) : null, previous_median: null, change_pct: null, points };
}
/** `GET /v2/insights` for `query`: the quality buckets of its range and, with `performance=1`, the performance block. */
export function v2Insights(query = '') {
  const q = new URLSearchParams(query);
  const range = q.get('range') ?? '30d';
  const edges = insightsEdges(range, q.get('day'));
  const legacy = { ...V2_INSIGHTS, range, repo: q.get('repo'), buckets: edges.map(qualityBucket) };
  if (q.get('performance') !== '1') return legacy;
  const scale = (PERF_PHASES[q.get('phase')] ?? 1) * (PERF_ROUTES[q.get('route')] ?? 1);
  const series = PERF_METRICS.map((m, k) => perfSeries(m, k, edges, scale)).map((s, k) => (range === 'all' || s.median === null ? s
    : { ...s, previous_median: round1(s.median / (1 + [8, 12, -6, 15, 4, -9, 3][k] / 100)), change_pct: [8, 12, -6, 15, 4, -9, 3][k] }));
  return { ...legacy, performance: { snapshot: `p1.${V2_NOW}.synthetic`, phase: q.get('phase'), route: q.get('route'),
    phases: Object.keys(PERF_PHASES), routes: Object.keys(PERF_ROUTES), series } };
}
// ===== v2 fixtures: repositories, policy and settings (Unit 5) =====
const V2_POLICY_DEFAULTS = {
  merge_policy: pf('ask', 'global', 'ask'), merge_method: pf('squash'), publish_policy: pf('ask', 'global', 'ask'), max_retries: pf(3),
  gate_verify_on_ci: pf('auto'), overlap_rebase_policy: pf('strict'), default_rigor: pf('standard'), design_provider: pf('hermes'), design_approval: pf('ask'),
  o11y_check: pf('off'), flag_audit: pf('off'),
};
// A repository field inheriting the global level, one set on the repository, one with an unreadable stored value.
const inh = (field) => ({ ...field, value: null, inherited: field.effective });
const own = (value, field) => ({ value, inherited: field.effective, effective: value, source: 'repo' });
const bad = (value, field) => ({ value, inherited: field.effective, effective: field.effective, source: 'invalid' });
const V2_REPO_INHERIT = Object.fromEntries(Object.entries(V2_POLICY_DEFAULTS).map(([k, f]) => [k, inh(f)]));
const V2_DIGEST = 'a3f9c2d17e5b40c8916f2a7d3e0b5c4f';
const harnessAction = (slug, o) => v2Action({ endpoint: `/repos/${slug}/harness/approve`, ...o });
const V2_HARNESS_OK = {
  present: true, approved: true, reason: null, live_digest: 'feedbeef00c0ffee', approved_digest: 'feedbeef00c0ffee', approved_at: '2026-12-02T10:00:00Z',
  approved_by: 'tozes', commands: ['bun test', 'bunx tsc --noEmit', 'bunx oxlint .'], added_commands: [], removed_commands: [], actions: [],
};
export const V2_REPOS = {
  defaults: V2_POLICY_DEFAULTS,
  repos: [{
    slug: V2_REPO, repo: 'omnim-ai/factonio', forge: 'github', host: null, url: null, default_branch: 'main', has_required_checks: true,
    ...V2_REPO_INHERIT, merge_policy: own('auto', V2_POLICY_DEFAULTS.merge_policy), models: {},
    harness: {
      present: true, approved: false, reason: 'the live .factonio/ commands differ from the approved digest', live_digest: V2_DIGEST,
      approved_digest: 'feedbeef00c0ffee', approved_at: '2026-12-07T09:30:00Z', approved_by: 'tozes',
      commands: ['python3 tools/run_tests.py', 'uvx ruff check .', 'bun run desktop:test', 'bun run desktop:mutation'],
      added_commands: ['bun run desktop:mutation'], removed_commands: ['node --check desktop/plugin.js'],
      actions: [
        harnessAction(V2_REPO, { kind: 'approve_harness', label: 'Approve harness', consequence_label: `Approves the reviewed .factonio/ command digest ${V2_DIGEST.slice(0, 12)} of ${V2_REPO} for Mechanical Verification.`, pins: { expected_digest: V2_DIGEST }, confirmation: 'hold_or_sha' }),
        harnessAction(V2_REPO, { kind: 'revoke_harness', label: 'Revoke harness approval', consequence_label: `Revokes the harness approval of ${V2_REPO}; Mechanical Verification stops until it is re-approved.`, pins: { revoke: true } }),
      ],
    },
  }, {
    slug: 'acme-payments-api', repo: 'acme/payments-api', forge: 'github', host: null, url: null, default_branch: 'main', has_required_checks: true,
    ...V2_REPO_INHERIT, publish_policy: own('auto', V2_POLICY_DEFAULTS.publish_policy), max_retries: own(5, V2_POLICY_DEFAULTS.max_retries), models: {},
    harness: V2_HARNESS_OK,
  }, {
    slug: 'platform-web', repo: 'platform/web', forge: 'gitlab', host: 'gitlab.internal', url: null, default_branch: 'develop', has_required_checks: false,
    ...V2_REPO_INHERIT, default_rigor: own('high', V2_POLICY_DEFAULTS.default_rigor), merge_method: bad('fast', V2_POLICY_DEFAULTS.merge_method), models: {},
    harness: { ...V2_HARNESS_OK, commands: ['pnpm test', 'pnpm lint'] },
  }],
};
const model = (effective, vendor, effort = null) => ({ value: effective, inherited: null, effective, source: 'global', vendor, model_short: effective.split('/').pop(), reasoning_effort: effort, reasoning_effort_source: effort === null ? 'default' : 'global' });
export const V2_POLICY = {
  defaults: V2_POLICY_DEFAULTS, precedence: ['repo', 'global', 'default'],
  phase_models: {
    define: model('anthropic/claude-opus-5-5', 'anthropic'), design: model('anthropic/claude-sonnet-5-5', 'anthropic', 'xhigh'), build: model('anthropic/claude-sonnet-5-5', 'anthropic'),
    verify: model('openai/gpt-6.1', 'openai'), watchdog: model('google/gemini-4-flash', 'google'),
  },
  verify_panel: { source: 'global', valid: true, warning: null, advisories: [], members: [{ label: 'openai/gpt-6.1', vendor: 'openai', model_short: 'gpt-6.1', reasoning_effort: 'high' }, { label: 'google/gemini-4-pro', vendor: 'google', model_short: 'gemini-4-pro', reasoning_effort: null }] },
  watchdog: { interval_minutes: 5, stale_heartbeat_minutes: 30, initial_progress_minutes: 15 },
  telemetry: {
    otlp_export: { value: 'both', inherited: 'off', effective: 'both', source: 'global' },
    otlp_endpoint: { value: 'http://localhost:4318', effective: 'http://localhost:4318/v1/traces', source: 'global' },
    file_sink: 'default', sinks: ['file', 'http'], auth_header_env: ['OTEL_EXPORTER_OTLP_TRACES_HEADERS', 'OTEL_EXPORTER_OTLP_HEADERS'],
    auth_headers_configured: 1, warnings: [],
  },
  doctor: {
    ok: false, failing: ['GitLab CLI signed in'], warnings_count: 1,
    checks: [{ name: 'Kanban database', ok: true }, { name: 'GitHub CLI signed in', ok: true }, { name: 'GitLab CLI signed in', ok: false }, { name: 'Decision trail', ok: true }, { name: 'Worker profile', ok: true }],
  },
};

// ===== v2 fixtures: rail, Beacon popover and ::your-turn (Unit 6) =====
// The focused session `sess_demo` watches four workstreams (the done one hides under Active). A scene may answer
// any `/status` or `/v2/*` read itself through `window.__fcV2Scene(route, query)` (sidebar and workflow scenes).
export const RAIL_SESSION = 'sess_demo';
const RAIL_LABEL = { needs_you: 'Needs you', attention: 'Attention', in_progress: 'In progress', waiting: 'Waiting', done: 'Done' };
const RAIL_TONE = { needs_you: 'warn', attention: 'bad', in_progress: 'info', waiting: 'muted', done: 'ok' };
const RAIL_STAGES = [['build', 'Build'], ['mechanical_verification', 'Mechanical Verification'], ['ai_verification', 'AI Verification'], ['merge_gate', 'Merge Gate']];
export const RAIL_TAXONOMY = V2_TAXONOMY;
/** The served `featured_stage` rule, for fixtures only: first running, else fail, else warn, else furthest reached. */
const railFeatured = (spine) => {
  for (const want of ['running', 'fail', 'warn']) { const at = spine.indexOf(want); if (at >= 0) return RAIL_STAGES[at][0]; }
  const reached = spine.map((s, i) => [s, i]).filter(([s]) => s !== 'pending' && s !== 'skipped');
  return reached.length ? RAIL_STAGES[reached[reached.length - 1][1]][0] : 'build';
};
/** The served `status_line` of a fixture unit without an inbox item (state word, or the running stage label). */
const railLine = (state, spine) => ({ queued: 'Queued', merged: 'Merged', gate_wait: 'Waiting on CI' })[state]
  ?? (state === 'running' ? RAIL_STAGES.find(([stage]) => stage === railFeatured(spine))[1] : RAIL_LABEL.in_progress);
/** A unit summary; a running unit's live anchor started `live` seconds ago (its detail serves the same timers). */
export const railUnit = (key, title, state, spine, { live = 60, ...o } = {}) => ({ key, title, state, spine, badge: RAIL_LABEL.in_progress,
  tone: 'info', change: null, featured_stage: railFeatured(spine), status_line: railLine(state, spine), active_seconds: 0,
  live_anchors_ms: state === 'running' ? [V2_NOW - live * 1000] : [], need: null, ...o });
export const railWs = (workstream, title, status, units, o = {}) => {
  const framing = o.framing ?? { define: 'done', design: 'done' };
  return { workstream, title, repo: V2_REPO, mode: 'feature', status, status_label: RAIL_LABEL[status], status_reason: null,
    tone: RAIL_TONE[status], framing, planned_units: units.length, done_units: units.filter(u => u.state === 'merged').length,
    running_count: units.filter(u => u.state === 'running').length, needs_you_count: 0, active: status !== 'done', audit_count: 0, latest_activity_ms: V2_NOW - 60000,
    created_ms: V2_NOW - 86400000, version: `rw-${workstream}`, human_decision_count: 0, framing_steps: framingSteps(framing), paused: false,
    needs: [], framing_need: null, framing_active: null, in_session: null, units, ...o };
};
/** `{scope, workstreams, counts}` with served per-status counts of the whole list. */
export const railList = (scope, workstreams) => ({
  scope, workstreams, next_cursor: null, has_more: false, total_count: workstreams.length,
  counts: Object.fromEntries(Object.keys(RAIL_LABEL).map(s => [s, workstreams.filter(w => w.status === s).length])),
});
/** A detail payload: each unit's 4 stages from its spine (`mins` ago per stage start) and its summary's timers;
 * `timing[key].served` adds that unit's served rounds, checks, Merge Gate, retry; `extra` adds framing cards and arenas. */
export function railDetail({ needs: _needs, framing_need: _framingNeed, framing_active: _framingActive, in_session: _inSession, ...summary }, timing = {}, extra = {}) {
  return {
    ...summary, arenas: [], framing_cards: [], actions: [], pause: null, ...extra,
    units: summary.units.map(u => {
      const t = timing[u.key] || {};
      const starts = t.starts || [140, 110, 80, 40];
      return { ...u,
        stage_flow: RAIL_STAGES.map(([stage, label], i) => ({ stage, label, status: u.spine[i],
          started_ms: u.spine[i] === 'pending' ? null : V2_NOW - starts[i] * 60000,
          ended_ms: ['pending', 'running'].includes(u.spine[i]) ? null : V2_NOW - (starts[i + 1] ?? 4) * 60000 })),
        fast_path: false, retry: null, checks: [], merge_gate: u.state === 'merged' ? railSettledGate(u.change?.head_sha ?? null) : null,
        rounds: [], panel: null, countersign: null, actions: [], wall_seconds: t.wall ?? 2400,
        anchor_epoch_ms: u.live_anchors_ms[0] ?? null, ...t.served };
    }),
  };
}
/** A served item; a gate kind carries its `gateBrief`, a blocked card the `o.intervention` given (none: an older backend). */
export const railItem = (id, kind, needs, title, o = {}) => ({
  id, kind, needs_you: needs, title, sentence: o.sentence || title, context: o.context ?? null, workstream: o.workstream ?? null, unit_key: o.unit_key ?? null,
  repo: o.repo ?? V2_REPO, card_id: o.card_id ?? null, created_ms: V2_NOW - (o.ago ?? 10) * 60000, deep_link: o.workstream ? `/v2/workstreams/${o.workstream}` : '/v2/inbox', actions: [], in_session: null,
  ...(kind !== 'reply_blocked' ? { intervention: gateBrief(id, kind, title, o.repo ?? V2_REPO) } : o.intervention ? { intervention: o.intervention } : {}),
});
/** A served card (`agoSecs` set: running since then, the live anchor). */
export const railCard = (id, phase, status, model, { agoSecs, ...o } = {}) => ({ id, phase, title: `[${phase}] ${id}`, status, verdict: null,
  vendor: model.startsWith('gpt') ? 'openai' : model.startsWith('gemini') ? 'google' : 'anthropic', model_short: model, active_seconds: 0,
  anchor_epoch_ms: agoSecs === undefined ? null : V2_NOW - agoSecs * 1000, panel_id: null, ...o });
export const railCheck = (group, name, state, secs, o = {}) => ({ group, name, state, url: null, repro_command: null, duration_seconds: secs, ...o });
/** One served round from its cards (`verdicts` of the decided ones). */
export const railRound = (index, cards, mins = [60, 20]) => ({ index, started_ms: V2_NOW - mins[0] * 60000, ended_ms: mins[1] === null ? null : V2_NOW - mins[1] * 60000,
  duration_seconds: mins[1] === null ? null : (mins[0] - mins[1]) * 60,
  verdicts: Object.fromEntries(cards.filter(c => c.verdict !== null).map(c => [c.phase, c.verdict])), cards });
/** The approved harness commands and the Formal outcome of a green Mechanical Verification. */
export const RAIL_MECH_PASS = [
  railCheck('harness', 'python3 tools/run_tests.py', 'pass', 214), railCheck('harness', 'uvx ruff check .', 'pass', 3),
  railCheck('harness', 'bun run desktop:test', 'pass', 41), railCheck('formal', 'Formal', 'pass', 12),
];
export const railCi = (state) => ['test-core', 'test-desktop', 'lint', 'mutation'].map((n, i) => railCheck('ci', n, state, 180 + i * 47));
export const railGate = (state, head) => ({ state, method: 'squash', head_sha: head, snapshot_ms: V2_NOW - 45000, stale: false, cells: [
  { key: 'ci', label: 'CI', state: 'ok', value: 'Passed' }, { key: 'reviews', label: 'Reviews', state: 'ok', value: 'Approved' },
  { key: 'branch', label: 'Branch', state: 'ok', value: 'Up to date' }] });
/** The served Merge Gate of a merged unit without a pinned snapshot: settled `pass`, no cells, never stale. */
const railSettledGate = (head) => ({ state: 'pass', method: 'squash', head_sha: head, cells: [], snapshot_ms: null, stale: false });
export const railInbox = (scope, items, outside = 0) => {
  const need = items.filter(i => i.needs_you);
  return { scope, version: `ri-${items.length}`, items, summary: { need_you_count: need.length, running_count: 0, audit_count: 0, preview: need.slice(0, 5).map(i => ({ kind: i.kind, title: i.title })),
    outside_need_you_count: scope === 'session' ? outside : null, maintenance_count: items.filter(i => i.lane === 'maintenance').length } };
};
const RW_UI = 'omnim-ai-factonio-ui-v2-w2';
const RW_PILL = 'omnim-ai-factonio-status-pill';
const RW_CHK = 'omnim-ai-factonio-checkout-retry';
const RW_TRAIL = 'omnim-ai-factonio-trail-keyset';
const RW_CACHE = 'omnim-ai-factonio-cache-miss-spike';
const RW_CLARITY = 'omnim-ai-factonio-sidebar-clarity';
const P = 'pass';
const RAIL_LAND_ID = `land_change:${V2_REPO}:352`;
const RAIL_DESIGN_ID = `approve_design:${V2_REPO}:pill`;
const RAIL_REPLY_ID = `reply_blocked:${V2_REPO}:idem`;
const RAIL_RETRY_LINE = 'Retry 2 of 4 is queued; countersign opens when it ends.';
/** The served design decisions (`approve_design` / `request_design_revision`): a Why form posted to `/trail/decisions`. */
const designAction = (kind, label, consequence_label, workstream) => v2Action({ kind, label, consequence_label, endpoint: '/trail/decisions',
  pins: { decision: kind, phase: 'design', workstream, card_id: 't_des_pill' },
  inputs: [{ name: 'why', label: 'Why', type: 'multiline', required: true, max_length: 4000 }] });
export const railDesignActions = (workstream) => [
  designAction('approve_design', 'Approve design', 'Records the design as approved; Build may start.', workstream),
  designAction('request_design_revision', 'Request revision', 'Records a design revision request; the design is reworked before Build.', workstream)];
// ===== v2 fixtures: Define and Design rows (UI-v2.2 Unit 5) =====
// Served `framing_steps` with cards, latest timers, Arenas and a need, `framing_cards` / `arenas` in the details, and
// `human_decision_count`: a running Define (queued Design) and a Design awaiting approval.
const RW_EVID = 'omnim-ai-factonio-evidence-drafting';
const frameLatest = (c) => ({ card_id: c.id, title: c.title, status: c.status, vendor: c.vendor, model_short: c.model_short,
  active_seconds: c.active_seconds, anchor_epoch_ms: c.anchor_epoch_ms });
const frameStep = (phase, status, cards, o = {}) => ({ phase, label: phase === 'define' ? 'Define' : 'Design', status, card_count: cards.length,
  latest: cards.length ? frameLatest(cards[cards.length - 1]) : null, wall_seconds: null, started_ms: null, ended_ms: null, need: null, arena_count: 0, ...o });
const frameArena = (arena_id, title, status, target, candidate_count) => ({ arena_id, title, status, target, created_ms: V2_NOW - 3600000, candidate_count });
const RF_EVID_CARDS = [railCard('t_def_evid_a', 'define', 'done', 'gpt-6.1', { active_seconds: 410 }),
  railCard('t_def_evid_b', 'define', 'running', 'claude-opus-5-5', { active_seconds: 600, agoSecs: 124 })];
const RF_EVID_ARENAS = [frameArena('arena_evid_spec', 'Evidence drafting spec', 'judging', 'define', 2)];
const RF_PILL_CARDS = [railCard('t_def_pill', 'define', 'done', 'claude-opus-5-5', { active_seconds: 754 }),
  railCard('t_des_pill', 'design', 'done', 'claude-opus-5-5', { active_seconds: 1630 })];
const RF_PILL_ARENAS = [frameArena('arena_pill_look', 'Status-bar pill look', 'decided', 'design', 3)];
const RAIL_FRAMING_DETAIL = {
  [RW_EVID]: { framing_cards: RF_EVID_CARDS, arenas: RF_EVID_ARENAS },
  [RW_PILL]: { framing_cards: RF_PILL_CARDS, arenas: RF_PILL_ARENAS },
};
export const RAIL_WORKSTREAMS = railList('session', [
  railWs(RW_UI, 'UI-v2 Wave 2: thin desktop UI', 'needs_you', [
    railUnit('pr:352', 'Client foundation: live feed and executor', 'gate_wait', [P, P, P, P], { badge: 'Ready to land', tone: 'warn',
      change: { forge: 'github', change_id: 352, url: 'https://github.com/omnim-ai/factonio/pull/352', head_sha: V2_HEAD, state: 'open' }, status_line: 'Land #352', active_seconds: 5200,
      need: { item_id: RAIL_LAND_ID, kind: 'land_change' } }),
    railUnit('pr:354', 'Session watch rail and Beacon popover', 'running', [P, P, 'running', 'pending'], { live: 252, active_seconds: 1500,
      status_line: 'AI Verification · Code 1/1 · Behavior 0/1', change: { forge: 'github', change_id: 354, url: 'https://github.com/omnim-ai/factonio/pull/354', head_sha: V2_HEAD, state: 'open' } }),
    railUnit('pr:355', 'Ledger and Insights', 'running', ['running', 'pending', 'pending', 'pending'], { live: 610,
      status_line: 'Build · claude-sonnet-5-5' }),
    railUnit('branch:repos', 'Repositories and policy', 'queued', ['pending', 'pending', 'pending', 'pending'], { badge: 'Queued', tone: 'muted' }),
  ], { needs_you_count: 1, needs: [{ item_id: RAIL_LAND_ID, kind: 'land_change', title: 'PR #352 is ready to land', unit_key: 'pr:352' }],
    human_decision_count: 3 }),
  railWs(RW_PILL, 'Status-bar pill redesign', 'needs_you', [], { framing: { define: 'done', design: 'awaiting' }, planned_units: null,
    needs_you_count: 1, needs: [{ item_id: RAIL_DESIGN_ID, kind: 'approve_design', title: 'Status-bar pill design', unit_key: null }],
    framing_need: { item_id: RAIL_DESIGN_ID, kind: 'approve_design' }, human_decision_count: 1, framing_steps: [
      frameStep('define', 'pass', RF_PILL_CARDS.slice(0, 1), { wall_seconds: 754, started_ms: V2_NOW - 5400000, ended_ms: V2_NOW - 4646000 }),
      frameStep('design', 'awaiting', RF_PILL_CARDS.slice(1), { wall_seconds: 1630, started_ms: V2_NOW - 4500000, ended_ms: V2_NOW - 2870000,
        need: { item_id: RAIL_DESIGN_ID, kind: 'approve_design' }, arena_count: 1 })] }),
  railWs(RW_EVID, 'Assisted evidence drafting', 'in_progress', [], { framing: { define: 'running', design: null }, planned_units: null,
    human_decision_count: 2, framing_steps: [frameStep('define', 'running', RF_EVID_CARDS, { started_ms: V2_NOW - 1134000, arena_count: 1 }),
      frameStep('design', 'pending', [])] }),
  railWs(RW_CHK, 'Idempotent checkout retries', 'attention', [
    railUnit('pr:68', 'Retry declined card captures', 'attention', [P, P, 'fail', 'pending'], { badge: 'Retry 2 of 4', tone: 'bad',
      status_line: RAIL_RETRY_LINE, change: { forge: 'github', change_id: 68, url: null, head_sha: V2_HEAD, state: 'open' } }),
    railUnit('branch:idem', 'Idempotency keys for capture retries', 'needs_input', ['warn', 'pending', 'pending', 'pending'], {
      status_line: 'Blocked card', need: { item_id: RAIL_REPLY_ID, kind: 'reply_blocked' } }),
  ], { needs_you_count: 1, needs: [{ item_id: RAIL_REPLY_ID, kind: 'reply_blocked', title: 'Choose where idempotency keys are stored',
    unit_key: 'branch:idem' }] }),
  railWs(RW_TRAIL, 'Trail keyset pagination', 'in_progress', [
    railUnit('pr:47', 'Keyset cursor for the trail', 'merged', [P, P, P, P], { badge: 'Merged', tone: 'ok',
      change: { forge: 'github', change_id: 47, url: 'https://github.com/omnim-ai/factonio/pull/47', head_sha: V2_HEAD, state: 'merged', merged_ms: V2_NOW - 3 * 86400000 } }),
    railUnit('pr:49', 'Decision type registry', 'merged', [P, P, P, P], { badge: 'Merged', tone: 'ok' }),
    railUnit('pr:51', 'Server facets', 'merged', [P, P, P, P], { badge: 'Merged', tone: 'ok' }),
    railUnit('pr:53', 'Change feed cursor', 'running', [P, 'running', 'pending', 'pending'], { live: 95, active_seconds: 2100,
      status_line: 'Mechanical Verification · Harness 2/4' }),
  ]),
  railWs(RW_CLARITY, 'Sidebar clarity', 'waiting', [
    railUnit('pr:527', 'One closure rule and manual Done', 'merged', [P, P, P, P], { badge: 'Merged', tone: 'ok',
      change: { forge: 'github', change_id: 527, url: 'https://github.com/omnim-ai/factonio/pull/527', head_sha: V2_HEAD, state: 'merged', merged_ms: V2_NOW - 86400000 } }),
  ], { status_reason: 'Between units', planned_units: 4 }),
  railWs(RW_CACHE, 'Cache-miss spike investigation', 'done', [], { mode: 'investigate', framing: { define: 'done', design: null }, planned_units: 0 }),
]);
export const RAIL_INBOX = railInbox('session', [
  { ...railItem(RAIL_LAND_ID, 'land_change', true, 'PR #352 is ready to land', { workstream: RW_UI, unit_key: 'pr:352', context: 'UI-v2 Wave 2: thin desktop UI',
    sentence: 'A verified Change with a green Merge Gate waits for you to land it.' }), actions: [{ ...LAND, pins: { ...LAND.pins, workstream: RW_UI } }] },
  { ...railItem(RAIL_DESIGN_ID, 'approve_design', true, 'Status-bar pill design', { workstream: RW_PILL, context: 'Status-bar pill redesign', ago: 25,
    sentence: 'A design waits for your approval before Build starts.' }), actions: railDesignActions(RW_PILL) },
  railItem(RAIL_REPLY_ID, 'reply_blocked', true, 'Choose where idempotency keys are stored', { workstream: RW_CHK, unit_key: 'branch:idem', ago: 40,
    card_id: 't_5e0b7d21', context: 'Per payment intent, or one key per capture attempt?', sentence: 'A worker needs your decision to continue.',
    intervention: decisionBrief(RAIL_REPLY_ID, 't_5e0b7d21', 'Choose where idempotency keys are stored', 'Should a capture retry reuse its payment intent\u2019s key or get its own?',
      'A retried capture must never charge twice. The key decides which retries the processor treats as the same request.',
      [['per-intent', 'One key per payment intent', 'Every retry of a capture is deduplicated, so a timed-out capture is safe to resend. A partial capture needs a new intent.'],
        ['per-attempt', 'One key per capture attempt', 'Partial captures work on one intent. A retry after a timeout can charge twice unless the attempt id is stored first.']],
      'per-intent', 'It makes the timeout retry safe today. Partial captures are not offered yet.') }),
  railItem(`review_rejection:${V2_REPO}:68`, 'review_rejection', false, 'Code Check rejected PR #68', { workstream: RW_CHK, unit_key: 'pr:68', ago: 50,
    context: RAIL_RETRY_LINE, sentence: RAIL_RETRY_LINE }),
], 1);
export const RAIL_GLOBAL_INBOX = railInbox('global', [
  RAIL_INBOX.items[0],
  railItem(`approve_harness:${V2_REPO}`, 'approve_harness', true, 'Harness commands changed in omnim-ai/factonio', { context: 'omnim-ai/factonio · Harness', ago: 20 }),
  ...RAIL_INBOX.items.slice(1),
].map(i => ({ ...i })));
// `GET /v2/workstreams?scope=global&status=in_progress`: this session's in-progress workstream plus another session's.
export const RAIL_RUNNING = railList('global', [
  railWs('acme-payments-api-rate-limit-i42', 'Token-bucket rate limiting for /v1/events', 'in_progress', [
    railUnit('pr:42', 'Token-bucket middleware and Retry-After', 'running', [P, P, 'running', 'pending'], { live: 140,
      status_line: 'AI Verification · Code 0/1 · Behavior 0/1' }),
    railUnit('branch:quota-badge', 'Live quota badge component', 'running', ['running', 'pending', 'pending', 'pending'], { live: 380,
      status_line: 'Build · claude-sonnet-5-5' }),
  ], { repo: 'acme-payments-api' }),
  ...RAIL_WORKSTREAMS.workstreams.filter(w => w.status === 'in_progress'),
]);
const railBuilt = (id, model, active) => railCard(id, 'build', 'done', model, { active_seconds: active });
const RAIL_REFRESH_GATE = v2Action({ kind: 'refresh_gate', label: 'Refresh gate', consequence_label: 'Re-reads the CI and review state of change 352 from the forge.',
  endpoint: `/changes/${V2_REPO}/352/refresh-gate`, pins: { expected_head_sha: V2_HEAD, workstream: RW_UI }, confirmation: 'none' });
export const RAIL_DETAILS = Object.fromEntries(RAIL_WORKSTREAMS.workstreams.map(w => [`/v2/workstreams/${w.workstream}`, railDetail(w, {
  'pr:352': { starts: [190, 150, 141, 96], wall: 7800, served: {
    checks: [...RAIL_MECH_PASS, ...railCi('pass')], merge_gate: railGate('pass', V2_HEAD), actions: [RAIL_REFRESH_GATE],
    rounds: [railRound(1, [railBuilt('t_9c9cc2a2', 'claude-sonnet-5-5', 3400),
      railCard('t_53ba982e', 'verify-code', 'done', 'gpt-6.1', { verdict: 'pass', active_seconds: 900 }),
      railCard('t_53ba982f', 'verify-behavior', 'done', 'gemini-4-pro', { verdict: 'pass', active_seconds: 1310 })], [190, 96])] } },
  'pr:354': { starts: [96, 58, 51, 4], served: {
    checks: RAIL_MECH_PASS, fast_path: true,
    rounds: [railRound(1, [railBuilt('t_e686e4e3', 'claude-sonnet-5-5', 2280),
      railCard('t_7ab97755', 'verify-code', 'done', 'gpt-6.1', { verdict: 'pass', active_seconds: 352 }),
      railCard('t_9eca521d', 'verify-behavior', 'running', 'gemini-4-pro', { active_seconds: 0, agoSecs: 252 })], [96, null])] } },
}, RAIL_FRAMING_DETAIL[w.workstream])]));
// `GET /v2/trail?workstream=<UI-v2 W2>&preset=human&limit=5`: the workstream's `Decisions` disclosure.
export const RAIL_TRAIL = { ...V2_TRAIL, total_count: 3, facets: { by_category: { human: 3 }, by_repo: { [V2_REPO]: 3 }, by_result_tone: { ok: 2, info: 1 }, by_actor_kind: { human: 3 } },
  items: [
    ledgerItem({ id: 'd_railfixture003', ts_ms: V2_NOW - 1500000, canonical_code: 'reply', label: 'Reply', category: 'human', actor: 'tozes', actor_kind: 'human', workstream: RW_UI, phase: 'build', why: 'One open set per chat; the sidebar remembers it across remounts.' }),
    ledgerItem({ id: 'd_railfixture002', ts_ms: V2_NOW - 7200000, canonical_code: 'approve_design', label: 'Design approved', category: 'human', actor: 'tozes', actor_kind: 'human', workstream: RW_UI, result: 'pass', result_label: 'Approved', result_tone: 'ok', phase: 'design', why: 'The 320 px previews read well in both themes.' }),
    ledgerItem({ id: 'd_railfixture001', ts_ms: V2_NOW - 86400000, canonical_code: 'approve_harness', label: 'Harness approved', category: 'human', actor: 'tozes', actor_kind: 'human', workstream: RW_UI, result: 'pass', result_label: 'Approved', result_tone: 'ok', phase: 'verify', why: 'Reviewed the four harness commands before Mechanical Verification.' }),
  ] };
export const RAIL_TRAIL_PATH = `/v2/trail?workstream=${RW_UI}&preset=human&limit=5`;
/** `ctx.storage` `rail.disclosure` overrides that open `[workstream, unit summary]` pairs at their served activity. */
export const railOpened = (pairs) => pairs.map(([ws, u]) => ({ id: `${ws}\u0000${u.key}`, open: true, status_at_toggle: servedUnit(u).activity ?? '' }));
/** The sidebar scene's stored overrides: none, so every workstream, unit and stage shows its served default. */
export const RAIL_OPEN = [];
/** The inbox items the sidebar scene opens in its stack (`ctx.storage` `rail.items`): the worker's decision. */
export const RAIL_ITEMS_OPEN = [RAIL_REPLY_ID];
export const RAIL_STATUS = { ...V2_STATUS, attention: { ...V2_ATTENTION, need_you_count: 4, running_count: 5, preview: RAIL_GLOBAL_INBOX.summary.preview } };
export const V2_RAIL_SCHEMAS = {
  [`/v2/workstreams?scope=session&session_id=${RAIL_SESSION}`]: 'WorkstreamListResponse', [`/v2/inbox?scope=session&session_id=${RAIL_SESSION}`]: 'InboxResponse',
  '/v2/workstreams?scope=global&status=in_progress': 'WorkstreamListResponse', [RAIL_TRAIL_PATH]: 'LedgerResponse',
  ...Object.fromEntries(Object.keys(RAIL_DETAILS).map(p => [p, 'WorkstreamDetailResponse'])),
};
/** A `/status` from a backend without the rail's routes (`?status=legacy`). */
export const RAIL_LEGACY_STATUS = { ...RAIL_STATUS, capabilities: V2_CAPABILITIES.filter(c => c !== 'v2_workstreams' && c !== 'v2_inbox') };
const RAIL_LIST_ROUTES = ['/v2/workstreams', '/v2/inbox'];
const httpReject = (status, message) => Promise.reject({ status, body: { detail: { code: status === 404 ? 'not_found' : 'server_error', message } } });
/**
 * The sidebar's `?status=pending|legacy|error` and `?v2=missing|error` answers: `/status` never settles, omits the
 * rail capabilities or rejects as `500`; the rail's `/v2/workstreams` and `/v2/inbox` reads reject as `404` or `500`.
 * Undefined for any other path or param (the fixtures answer).
 */
export const railFault = (status, v2) => (path) => {
  const route = String(path).split('?')[0];
  if (route === '/status' && status === 'pending') return new Promise(() => {});
  if (route === '/status' && status === 'legacy') return Promise.resolve(RAIL_LEGACY_STATUS);
  if (route === '/status' && status === 'error') return httpReject(500, 'Factonio answered HTTP 500.');
  if (RAIL_LIST_ROUTES.includes(route) && v2 === 'missing') return httpReject(404, 'Not Found');
  if (RAIL_LIST_ROUTES.includes(route) && v2 === 'error') return httpReject(500, 'Factonio answered HTTP 500.');
  return undefined;
};
const MARK_DONE_REFUSAL = 'Refusing to mark the workstream Done: live card(s) t_7c1d0a42';
/**
 * `?scene=mark-done` (QA): `/status` advertises `workstream_done`, so the waiting `Sidebar clarity` (and every other
 * workstream not done) offers `Mark Done`. Its `POST /workstreams/{ws}/done` succeeds and the session list then
 * serves that workstream `done`; with `refuse` it is refused as `409` (shown inline). Undefined for any other scene.
 */
export function markDoneScene(scene, refuse) {
  if (scene !== 'mark-done') return undefined;
  const done = new Set();
  const answer = (route, query) => {
    if (route === '/status') return { ...RAIL_STATUS, capabilities: [...RAIL_STATUS.capabilities, 'workstream_done'] };
    if (route !== '/v2/workstreams' || new URLSearchParams(query).get('scope') !== 'session' || done.size === 0) return undefined;
    return railList('session', RAIL_WORKSTREAMS.workstreams.map(w => (done.has(w.workstream)
      ? { ...w, status: 'done', status_label: RAIL_LABEL.done, status_reason: null, tone: 'ok' } : w)));
  };
  const rest = (path) => {
    const m = /^\/workstreams\/([^/]+)\/done$/u.exec(String(path));
    if (m === null) return undefined;
    if (refuse) return Promise.reject({ status: 409, body: { detail: { ok: false, code: 'conflict', refused: true, error: MARK_DONE_REFUSAL,
      message: MARK_DONE_REFUSAL, live_card_ids: ['t_7c1d0a42'], open_unit_keys: [] } } });
    done.add(decodeURIComponent(m[1]));
    return Promise.resolve({ ok: true, done: true, already_done: false, decision_id: 'd_mark_done' });
  };
  return { answer, rest };
}
/** Unit 6 answers: the scene override first, then the session-scoped and running reads and their details. */
export function v2RailFixture(route, query) {
  const scene = typeof globalThis.__fcV2Scene === 'function' ? globalThis.__fcV2Scene(route, query) : undefined;
  if (scene !== undefined) return scene;
  const q = new URLSearchParams(query);
  if (route === '/v2/workstreams' && q.get('scope') === 'session') return RAIL_WORKSTREAMS;
  if (route === '/v2/inbox' && q.get('scope') === 'session') return RAIL_INBOX;
  if (route === '/v2/workstreams' && q.get('status') === 'in_progress') return RAIL_RUNNING;
  if (route === '/v2/trail' && q.get('workstream') === RW_UI && !q.has('unit')) return RAIL_TRAIL;
  if (route === '/v2/trail' && q.get('workstream') === V2_WS && q.get('unit') === 'pr:352') return V2_UNIT_TRAIL;
  return RAIL_DETAILS[route];
}

// ===== v2 fixtures: served lanes, `?scene=calm|blocking` (UI-v2.2 Unit 4) =====
// Every inbox item carries its served `lane`; five maintenance items nothing waits on (Changes merged or closed on the
// forge without a countersign, a harness no workstream uses). `calm`: nothing blocks (no warn tone, no hold control);
// `blocking`: today's blockers, then the same five maintenance items. Sidebar and dashboard read the same answers.
const MAINT_COUNTERSIGN = (n) => v2Action({ kind: 'countersign', label: 'Countersign', endpoint: '/countersign', accepts_idempotency_key: true,
  consequence_label: `Accepts the rejected round of change ${n} without another Verify run.`, pins: { repo: 'omnim-ai/factonio', change_id: n },
  inputs: [{ name: 'reason', label: 'Why', type: 'multiline', required: true, max_length: 500 }] });
const maintRejection = (n, verb, ago) => ({ ...railItem(`review_rejection:${V2_REPO}:${n}`, 'review_rejection', false, `Code Check rejected PR #${n}`,
  { ago, sentence: 'Verification did not pass this unit; countersign the round to accept it.' }), actions: [MAINT_COUNTERSIGN(n)],
  lane: 'maintenance', lane_reason: `Change #${n} was ${verb} on the forge without a countersign.` });
export const LANE_MAINTENANCE = [maintRejection(314, 'merged', 2880), maintRejection(307, 'merged', 4320), maintRejection(52, 'closed', 20160),
  maintRejection(14, 'merged', 40320), { ...railItem('approve_harness:tozes-factonio', 'approve_harness', false, 'Approve the harness of tozes-factonio',
    { repo: 'tozes-factonio', ago: 10080, sentence: 'The live .factonio/ harness is not approved.' }),
  actions: V2_INBOX.items.find(i => i.kind === 'approve_harness').actions, lane: 'maintenance', lane_reason: 'No workstream is waiting on this harness.' }];
const laned = (i) => ({ ...i, lane: i.needs_you ? 'needs_you' : 'handled', lane_reason: null });
/** A unit with nothing waiting on the owner: no need, and no stage that needs attention (the calm scene has no warn tone). */
const calmUnit = (u) => ({ ...u, ...('merge_state' in u ? {} : { landable: fixtureLandable(u) }), need: null, spine: u.spine.map(s => (s === 'warn' ? 'pass' : s)),
  ...(u.stage_flow ? { stage_flow: u.stage_flow.map(s => (s.status === 'warn' ? { ...s, status: 'pass' } : s)) } : {}) });
/** A workstream (summary or detail) with nothing waiting on the owner: no needs, no unit need, not `needs_you`. */
const calmWs = (w) => {
  const status = w.status === 'needs_you' ? 'in_progress' : w.status;
  return { ...w, status, status_label: RAIL_LABEL[status], tone: RAIL_TONE[status], needs_you_count: 0,
    ...('needs' in w ? { needs: [], framing_need: null } : {}),
    framing_steps: (w.framing_steps ?? []).map(s => ({ ...s, need: null })), units: w.units.map(calmUnit) };
};
const calmList = (list) => railList(list.scope, list.workstreams.filter(w => w.framing?.design !== 'awaiting').map(calmWs));
const laneDetail = (route) => RAIL_DETAILS[route] ?? (route === `/v2/workstreams/${V2_WS}` ? V2_WORKSTREAM_DETAIL : undefined);
/** Paths a lane scene answers. */
export const LANE_SCENE_PATHS = [['/status', 'StatusResponse'], ['/v2/inbox?scope=global', 'InboxResponse'],
  [`/v2/inbox?scope=session&session_id=${RAIL_SESSION}`, 'InboxResponse'], [`/v2/workstreams?scope=session&session_id=${RAIL_SESSION}`, 'WorkstreamListResponse'],
  ['/v2/workstreams?scope=global', 'WorkstreamListResponse'],
  ...[...Object.keys(RAIL_DETAILS), `/v2/workstreams/${V2_WS}`].map(p => [p, 'WorkstreamDetailResponse'])];
/** `[<scene>/<surface> <path>, [model, payload]]` for every lane scene path (validated like `V2_SCHEMAS`). */
export const laneSceneFixtures = () => ['calm', 'blocking'].flatMap(scene => ['sidebar', 'dashboard'].flatMap(surface => {
  const answer = laneScene(scene, surface);
  return LANE_SCENE_PATHS.map(([path, model]) => [`${scene}/${surface} ${path}`, [model, servedPayload(answer(...path.split('?')) ?? v2Fixture(path))]]);
}));
/** The `__fcV2Scene` answer of `?scene=calm|blocking` on the sidebar or the dashboard; undefined for any other scene. */
export function laneScene(scene, surface) {
  if (scene !== 'calm' && scene !== 'blocking') return undefined;
  const calm = scene === 'calm';
  const inbox = (scope, items, outside) => railInbox(scope, [...(calm ? [] : items.filter(i => i.needs_you).map(laned)),
    ...items.filter(i => !i.needs_you).map(laned), ...LANE_MAINTENANCE], calm ? 0 : outside);
  const session = inbox('session', RAIL_INBOX.items, 1);
  const global = inbox('global', surface === 'sidebar' ? RAIL_GLOBAL_INBOX.items : V2_INBOX.items, 0);
  const base = surface === 'sidebar' ? RAIL_STATUS : V2_STATUS;
  const status = { ...base, attention: { ...base.attention, need_you_count: global.summary.need_you_count, maintenance_count: LANE_MAINTENANCE.length, preview: global.summary.preview } };
  return (route, query = '') => {
    const q = new URLSearchParams(query);
    if (route === '/status') return status;
    if (route === '/v2/inbox') return q.get('scope') === 'session' ? session : global;
    if (!calm || route !== '/v2/workstreams' && !route.startsWith('/v2/workstreams/')) return undefined;
    if (route === '/v2/workstreams') return q.has('status') ? undefined : calmList(q.get('scope') === 'session' ? RAIL_WORKSTREAMS : V2_WORKSTREAMS);
    const detail = laneDetail(route);
    return detail === undefined ? undefined : calmWs(detail);
  };
}

// ===== v2 served unit truth (fixtures only) =====
// The served `merge_state`, `activity`, closed `badge` vocabulary, `change.merged_ms` and inbox `reason` a fixture
// omits, derived from its state and spine the way `projections/workstream_units.py` serves them: the fourth dot and
// the Merge Gate read `pass` only once merged. A fixture that sets `merge_state` is served as written; one marked
// `older_backend` is served without `merge_state` and `activity`, as a backend before them serves it.
const SERVED_BADGES = new Set(['Queued', 'Building', 'Verifying', 'Rejected', 'Inconclusive', 'Blocked', 'Needs reply', 'Ready to publish',
  'Checking', 'Held', 'Ready to merge']);
const STATE_BADGE = { attention: 'Rejected', needs_input: 'Needs reply', human: 'Ready to publish', queued: 'Queued', gate_wait: 'Checking' };
const STATE_ACTIVITY = { attention: 'attention', running: 'running', gate_wait: 'running', queued: 'queued' };
const KIND_REASON = { land_change: 'Merge Gate ready: land #352', approve_design: 'Design waits for your approval',
  approve_harness: 'Harness waits for your approval', publish_change: 'Verified branch ready to publish', review_rejection: 'AI review rejected',
  reply_blocked: 'Decision \u00b7 Build' };
/** A fixture unit's Merge Gate readiness: its fixture-only `landable` fact, else its served `merge_gate.ready_to_land`,
 * else a `land_change` need (removing a need never removes readiness: `calmUnit` keeps it as `landable`). */
const fixtureLandable = (u) => u.landable ?? u.merge_gate?.ready_to_land ?? u.need?.kind === 'land_change';
const fixtureMergeState = (u, merged, change) => merged ? 'merged' : !change ? 'not_started' : u.spine[2] !== 'pass' ? 'held'
  : u.spine[3] === 'running' ? 'checking' : fixtureLandable(u) ? 'ready' : 'held';
const servedUnit = (fixture) => {
  if ('merge_state' in fixture) return fixture;
  const { landable: _landable, older_backend: older, ...u } = fixture;
  if (older) return u;
  const merged = u.state === 'merged' || u.change?.state === 'merged';
  const base = u.change ?? (merged ? { forge: 'github', change_id: Number(String(u.key).split(':')[1]) || 1, url: null, head_sha: null } : null);
  const change = base && { merged_ms: null, ...base, ...(merged ? { state: 'merged' } : {}) };
  const merge_state = fixtureMergeState(fixture, merged, change);
  const last = merged ? 'pass' : u.spine[3] === 'pass' ? 'pending' : u.spine[3];
  const badge = merged ? 'Merged' : change?.state === 'closed' ? 'Closed' : SERVED_BADGES.has(u.badge) ? u.badge
    : ({ ready: 'Ready to merge', checking: 'Checking' })[merge_state] ?? STATE_BADGE[u.state]
      ?? (u.state === 'running' && u.spine[0] === 'running' ? 'Building' : 'Verifying');
  const activity = merged ? 'merged' : u.need || ['human', 'needs_input'].includes(u.state) ? 'needs_you'
    : STATE_ACTIVITY[u.state] ?? (change?.state === 'closed' ? 'closed' : 'waiting');
  return { ...u, spine: [...u.spine.slice(0, 3), last], badge, tone: merged ? 'ok' : u.tone === 'ok' ? 'info' : u.tone, change, merge_state, activity,
    ...(u.stage_flow ? { stage_flow: u.stage_flow.map((s, i) => (i === 3 ? { ...s, status: last, ...(last === 'pending' ? { ended_ms: null } : {}) } : s)) } : {}),
    ...(u.merge_gate ? { merge_gate: { ...u.merge_gate, state: merged ? 'pass' : u.merge_gate.state === 'pass' ? 'pending' : u.merge_gate.state } } : {}) };
};
const servedItem = (i) => ('reason' in i ? i : { ...i, reason: i.needs_you ? KIND_REASON[i.kind] ?? null : null });
/** A `/v2` fixture payload with the served unit truth and inbox reasons filled in (anything else as is). */
export const servedPayload = (p) => {
  if (!p || typeof p !== 'object' || typeof p.then === 'function') return p;
  if (Array.isArray(p.workstreams)) return { ...p, workstreams: p.workstreams.map(servedPayload) };
  if (Array.isArray(p.units)) return { ...p, units: p.units.map(servedUnit) };
  if (Array.isArray(p.items) && p.summary) return { ...p, items: p.items.map(servedItem) };
  return p;
};

// ===== v2 router =====
// Fixture path -> dashboard/schemas.py model (tests/test_desktop_plugin.py validates every fixture).
export const V2_SCHEMAS = {
  '/status': 'StatusResponse', '/v2/meta/taxonomy': 'TaxonomyResponse', '/v2/events': 'EventsResponse', '/v2/refresh': 'V2RefreshResponse',
  '/v2/inbox': 'InboxResponse', '/v2/workstreams': 'WorkstreamListResponse', [`/v2/workstreams/${V2_WS}`]: 'WorkstreamDetailResponse',
  [`/v2/workstreams/${V2_WS_RATE}`]: 'WorkstreamDetailResponse',
  '/v2/trail': 'LedgerResponse', [`/v2/trail?limit=20&preset=human&workstream=${V2_WS}&unit=pr%3A352`]: 'LedgerResponse', '/v2/insights': 'InsightsResponse',
  '/v2/insights?range=30d&performance=1': 'InsightsPerformanceResponse', '/v2/insights?range=all&performance=1&phase=build&route=anthropic': 'InsightsPerformanceResponse',
  '/v2/insights?range=24h&performance=1&day=2026-12-01': 'InsightsPerformanceResponse', '/v2/repos': 'ReposResponse', [`/v2/repos/${V2_REPO}`]: 'RepoV2', '/v2/policy': 'PolicyResponse',
  ...V2_RAIL_SCHEMAS, ...V2_DRAFT_SCHEMAS,
};
const V2_ROUTES = {
  '/status': () => V2_STATUS, '/v2/meta/taxonomy': () => V2_TAXONOMY, '/v2/refresh': () => V2_REFRESH, '/v2/inbox': () => V2_INBOX,
  '/v2/workstreams': () => V2_WORKSTREAMS, [`/v2/workstreams/${V2_WS}`]: () => V2_WORKSTREAM_DETAIL,
  [`/v2/workstreams/${V2_WS_RATE}`]: () => V2_WORKSTREAM_DETAIL_RATE, '/v2/trail': () => V2_TRAIL,
  '/v2/insights': v2Insights, '/v2/repos': () => V2_REPOS, [`/v2/repos/${V2_REPO}`]: () => V2_REPOS.repos[0], '/v2/policy': () => V2_POLICY,
};
/** The `/status` or `/v2/*` answer for `path` (query ignored), else undefined; a long-poll never answers (an idle store)
 * unless the scene answers it. */
export function v2Fixture(path) {
  const [route, query = ''] = String(path).split('?');
  const scene = route === '/v2/events' && typeof globalThis.__fcV2Scene === 'function' ? globalThis.__fcV2Scene(route, query) : undefined;
  if (scene !== undefined) return scene;
  if (route === '/v2/events') return query.includes('since=') ? new Promise(() => {}) : V2_EVENTS_FIRST;
  const draft = new URLSearchParams(query).get('draft');
  if (V2_DRAFT_STATES.includes(draft) && V2_DRAFT_ROUTES[route]) return servedPayload(v2DraftScene(draft)(route));
  const rail = v2RailFixture(route, query);
  if (rail !== undefined) return servedPayload(rail);
  if (/^\/v2\/inbox\/[^/]+$/u.test(route)) return inboxDetail(decodeURIComponent(route.slice('/v2/inbox/'.length)));
  const answer = V2_ROUTES[route];
  return answer ? servedPayload(answer(query)) : undefined;
}

/** `GET /v2/inbox/{item_id}` of an item the page's inbox reads serve, without a scene detail: the item and its ids
 * and no supporting material; an unknown id answers `404` (a closed item). */
function inboxDetail(id) {
  const item = [v2Fixture('/v2/inbox?scope=global'), v2Fixture(`/v2/inbox?scope=session&session_id=${RAIL_SESSION}`)]
    .flatMap(box => box?.items ?? []).find(i => i.id === id);
  if (item === undefined) return httpReject(404, 'No such inbox item.');
  return { item, message: null, attempts: [], evidence: [], runs: [], comments: [], comments_total: 0, prior: [], prior_total: 0, prior_next: null,
    meta: { card_id: item.card_id, run_id: null, request_id: null, workstream: item.workstream, unit_key: item.unit_key, repo: item.repo },
    request_key: item.intervention?.request_key ?? null, version: `d-${id}` };
}

/**
 * What `data-qa-overflow` lists for each element matching `selectors` (the rail, or the page's Work columns): controls
 * clipped by its edges, a horizontally scrolling root, and inside every intervention card and item head a box whose
 * content is wider than it, that ellipsizes or that clamps lines. `expand` (`?qa=1`) first opens every closed
 * disclosure of every card, so the measure covers the worker message, comments, attempts and earlier blocks too; one
 * left closed is listed as `closed:<card>|<name>`. Roots are found again after each press: a re-render may replace them.
 */
export async function qaOverflow(selectors, settle, expand = false) {
  const roots = () => selectors.map(s => document.querySelector(s)).filter(Boolean);
  const closed = () => roots().flatMap(root => [...root.querySelectorAll('.fc2-iv')]).flatMap((card, i) =>
    [...card.querySelectorAll('.fc2-disc-btn[aria-expanded="false"]')].map(b => [`${i}|${b.closest('[data-disc]')?.dataset.disc}`, b]));
  const pressed = new Set();
  for (let next; expand && (next = closed().find(([key]) => !pressed.has(key)));) {
    pressed.add(next[0]);
    next[1].click();
    await settle();
  }
  const out = expand ? closed().map(([key]) => `closed:${key}`) : [];
  const name = (el) => el.dataset.action || el.dataset.part || el.dataset.sec || el.classList[0] || el.tagName;
  for (const root of roots()) {
    const edge = root.getBoundingClientRect();
    out.push(...[...root.querySelectorAll('button, a')].filter(b => {
      const r = b.getBoundingClientRect();
      return r.width > 0 && (r.left < edge.left - 0.5 || r.right > edge.right + 0.5);
    }).map(b => b.dataset.action || b.textContent.trim()));
    if (root.scrollWidth > root.clientWidth + 1) out.push(`${root.classList[0]}:scroll-x`);
    for (const el of root.querySelectorAll('.fc2-iv, .fc2-iv *, .fc2-item-head, .fc2-item-head *')) {
      const cs = getComputedStyle(el);
      if (el.clientWidth > 0 && el.scrollWidth > el.clientWidth + 1) out.push(`wide:${name(el)}`);
      if (cs.textOverflow === 'ellipsis' && cs.overflowX !== 'visible') out.push(`ellipsis:${name(el)}`);
      if ((cs.webkitLineClamp || 'none') !== 'none') out.push(`clamp:${name(el)}`);
    }
  }
  return [...new Set(out)];
}

/** Boots the bundle; `stored` seeds `ctx.storage` (for example the rail's open units). */
export async function bootPlugin(restHandler, stored = {}) {
  const mod = await import('/desktop/plugin.js');
  const plugin = mod.default;
  const regs = {};
  let settingsPage = null;
  const storage = new Map(Object.entries(stored));
  // Every mocked REST call, in order: `{at, method, path, body}` (inspect `window.__harnessRequests`, alias
  // `window.__fcRestLog`, in the served harness; harness-only, never in desktop/plugin.js).
  const restLog = (window.__harnessRequests = window.__fcRestLog = window.__fcRestLog || []);
  const ctx = {
    rest: (path, opts) => {
      restLog.push({ at: Date.now(), method: (opts && opts.method) || 'GET', path, body: opts && opts.body !== undefined ? opts.body : null });
      const fault = typeof globalThis.__fcRestFault === 'function' ? globalThis.__fcRestFault(path) : undefined;
      if (fault !== undefined) return fault;
      const v2 = v2Fixture(path);
      // The SDK's `rest` always answers with a promise.
      return Promise.resolve(v2 === undefined ? restHandler(path, opts) : v2);
    },
    storage: {
      get: (k) => storage.get(k),
      set: (k, v) => storage.set(k, v),
    },
    os: {
      openExternal: () => Promise.resolve(),
      writeClipboard: () => Promise.resolve(true),
    },
    onDispose: () => {},
    registerMany(items) {
      for (const item of items) regs[item.id] = item;
    },
    registerSettingsPage(cfg) {
      settingsPage = cfg;
    },
  };
  plugin.register(ctx);
  return { regs, settingsPage, ctx };
}
""" + VERIFY_SCENES_JS + INTERVENTION_SCENES_JS + CARDS_SCENE_JS + INSIGHTS_SCENES_JS + RETRY_SCENES_JS
