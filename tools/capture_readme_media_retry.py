"""README capture harness: the QA-only `?scene=retry-<n>` sidebar scenes of the approved retry, rerun and
Specialist reviews cases.

Appended to `/__harness/mock-data.js` (it reuses that module's fixture helpers). `retry-1` … `retry-7` each serve one
Workstream holding the approved Design's numbered case (served `retry_summary`, Card `superseded` / `earlier_runs`,
round `mechanical` receipts and `specialist_review`); `retry-all` serves all seven in the preview's two Workstreams;
`retry-fallback` serves Cases 1, 3 and 6 as an older backend does (none of those additions); `retry-reruns` serves Case 1
with a second earlier Behavior Check (`reruns: 4`, the preview's `scene=reruns`). Not a production route
and not a README capture.
"""

from __future__ import annotations

# The scene names (`?scene=retry-<name>`): the seven numbered cases, all of them together, the older backend, and Case
# 1 with Behavior Check run three times (`reruns`, the preview's `scene=reruns`).
RETRY_SCENES = ("1", "2", "3", "4", "5", "6", "7", "all", "fallback", "reruns")

RETRY_SCENES_JS = r"""
// ===== v2 fixtures: `?scene=retry-<n>` (sidebar retries, reruns and Specialist reviews) =====
const RT_LANDING = 'omnim-ai-factonio-landing-copy';
const RT_LIMITS = 'omnim-ai-factonio-retry-limits';
const RT_PANEL = 'rp_41b';
const rtSecs = (m, s = 0) => m * 60 + s;
const rtChange = (n, merged = null) => ({ forge: 'github', change_id: n, url: `https://github.com/omnim-ai/factonio/pull/${n}`, head_sha: V2_HEAD,
  state: merged === null ? 'open' : 'merged', merged_ms: merged === null ? null : V2_NOW - merged * 86400000 });
let rtId = 0;
/** A served Card (`running`: its live anchor `secs` ago), with the served `superseded` and `earlier_runs`. */
const rtCard = (phase, status, verdict, secs, o = {}) => {
  const id = `t_r${(++rtId).toString(16).padStart(3, '0')}`;
  return railCard(id, phase, status, 'claude-sonnet-5-5', { verdict, active_seconds: status === 'running' ? 0 : secs,
    anchor_epoch_ms: status === 'running' ? V2_NOW - secs * 1000 : null, superseded: false, earlier_runs: [], ...o });
};
const rtBuild = (status, secs, earlier = []) => rtCard('build', status, null, secs, { earlier_runs: earlier });
const rtCode = (status, verdict, secs, o) => rtCard('verify-code', status, verdict, secs, o);
const rtBeh = (status, verdict, secs, o) => rtCard('verify-behavior', status, verdict, secs, o);
const OLD = { superseded: true };
const rtRun = (passed, total, secs, formal = null) => ({ state: passed === total ? 'pass' : 'fail', harness_passed: passed, harness_total: total, formal, duration_seconds: secs });
const rtMech = (passed, total, secs, formal = null, earlier = []) => ({ ...rtRun(passed, total, secs, formal), earlier_runs: earlier });
/** One served round: its decided verdicts (or `verdicts` as given), Cards and governing receipt. */
const rtRound = (index, cards, mechanical = null, verdicts = null) => ({ index, started_ms: V2_NOW - (8 - index) * 3600000, ended_ms: null, duration_seconds: null,
  verdicts: verdicts ?? Object.fromEntries(cards.filter(c => c.verdict !== null && !c.superseded).map(c => [c.phase, c.verdict])), cards, mechanical });
/** The served checks of the newest receipt: its harness commands (passed first) and its Formal outcome. */
const rtChecks = (m) => m === null ? [] : [...Array.from({ length: m.harness_total }, (_, i) => railCheck('harness', `hook-${i + 1}`, i < m.harness_passed ? 'pass' : 'fail', 9 + i)),
  ...(m.formal === null ? [] : [railCheck('formal', 'Formal', m.formal, null)])];
const RV_LABEL = { pending: ['Running', 'info'], pass: ['Passed', 'ok'], reject: ['Rejected', 'bad'], inconclusive: ['Inconclusive', 'warn'] };
const rtReviewer = (name, role, state, findings = []) => ({ id: name.toLowerCase().replace(/\W+/gu, '-'), name, role, state, label: RV_LABEL[state][0],
  tone: RV_LABEL[state][1], verdict: state === 'pending' ? null : state, reason: null, findings, model: null, card_id: null, head_sha: V2_HEAD, brief_sha256: null, action: null });
const rtSrRound = (index) => ({ id: `sr${index}`, index, ts: null, head_sha: V2_HEAD, base_branch: 'main', policy_revision: null, pr_number: null, branch: null,
  workstream: null, rostered: true });
const REVIEW_LABEL = { blocked: ['Blocked', 'bad'], pass: ['Passed', 'ok'], countersigned: ['Countersigned', 'info'], not_applicable: ['Not required', 'muted'] };
const rtReview = (state, index, reviewers, history, o = {}) => ({ state, label: REVIEW_LABEL[state][0], tone: REVIEW_LABEL[state][1], reason: 'Specialist reviews of this Change.',
  policy_revision: null, head_sha: V2_HEAD, base_branch: 'main', round: rtSrRound(index), countersignable: false, failing_reviewer_ids: [], countersign_id: null,
  reviewers, history: history.map(([i, rs]) => ({ ...rtSrRound(i), reviewers: rs })), actions: [], ...o });
const MAINT = 'Maintainability', SEC = 'Security', EVI = 'Evidence Integrity', SDK = 'SDK compatibility';
const SR_ID = `specialist_rejection:${V2_REPO}:572`;
const LAND_ID = `land_change:${V2_REPO}:521`;

/** The seven approved cases: each its unit summary fields and its served detail fields. */
const RETRY_CASES = {
  // 1 · one round, no Build retry: Mechanical Verification, Code Check and Behavior Check each rerun once (`reruns2`:
  // the `retry-reruns` variant, where Behavior Check ran three times).
  1: (reruns2 = false) => {
    const m = rtMech(7, 7, rtSecs(1, 18), null, [rtRun(6, 7, rtSecs(1, 4))]);
    const second = reruns2 ? [rtBeh('done', 'reject', rtSecs(4, 2), OLD)] : [];
    return { key: 'local:landing-copy', title: '4 Landing copy: apply the plain-language deck', state: 'running', spine: ['pass', 'pass', 'running', 'pending'],
      unit: { badge: 'Verifying', live: rtSecs(5, 46), change: { forge: 'local', change_id: 'omnim-ai-factonio-site/t_20ca2454-build-4-landing-copy-apply-the-plain-lan', url: null, head_sha: V2_HEAD, state: 'open', merged_ms: null },
        retry_summary: { used: 0, limit: 3, rounds: ['running'], reruns: reruns2 ? 4 : 3 } },
      rounds: [rtRound(1, [rtBuild('done', rtSecs(22, 10)), rtCode('done', 'reject', rtSecs(3, 25), OLD), ...second, rtBeh('done', 'inconclusive', rtSecs(7, 51), OLD),
        rtCode('done', 'pass', rtSecs(1, 54)), rtBeh('running', null, rtSecs(5, 46))], m, { 'verify-code': 'pass' })], mech: m };
  },
  // 2 · round 4 of the limit, verifying: three advisory specialists, one with a finding.
  2: () => {
    const m = rtMech(9, 9, rtSecs(1, 26), 'pass');
    return { key: 'pr:565', title: 'Owner decision on the Retry limit', state: 'running', spine: ['pass', 'pass', 'running', 'pending'],
      unit: { badge: 'Verifying', live: rtSecs(3, 12), change: rtChange(565), retry_summary: { used: 3, limit: 3, rounds: ['fail', 'fail', 'warn', 'running'], reruns: 0 } },
      rounds: [rtRound(1, [rtBuild('done', rtSecs(27, 31)), rtCode('done', 'reject', rtSecs(3, 40)), rtBeh('done', 'reject', rtSecs(8, 2))], rtMech(8, 8, rtSecs(1, 22), 'pass')),
        rtRound(2, [rtBuild('done', rtSecs(12, 9)), rtCode('done', 'reject', rtSecs(2, 58)), rtBeh('done', 'inconclusive', rtSecs(7, 15))], rtMech(9, 9, rtSecs(1, 31), 'pass')),
        rtRound(3, [rtBuild('done', rtSecs(9, 47)), rtCode('done', 'pass', rtSecs(2, 41)), rtBeh('done', 'inconclusive', rtSecs(9, 30))], rtMech(9, 9, rtSecs(1, 24), 'skipped')),
        rtRound(4, [rtBuild('done', rtSecs(14, 2)), rtCode('done', 'pass', rtSecs(2, 50)), rtBeh('running', null, rtSecs(3, 12))], m)], mech: m,
      review: rtReview('not_applicable', 4, [rtReviewer(MAINT, 'advisory', 'reject', ['Duplicated card lookup in projections']), rtReviewer(SEC, 'advisory', 'pass'), rtReviewer(EVI, 'advisory', 'pass')],
        [[3, [rtReviewer(MAINT, 'advisory', 'pass'), rtReviewer(SEC, 'advisory', 'pass'), rtReviewer(EVI, 'advisory', 'pass')]],
          [2, [rtReviewer(MAINT, 'advisory', 'reject', ['x']), rtReviewer(SEC, 'advisory', 'pass'), rtReviewer(EVI, 'advisory', 'pass')]],
          [1, [rtReviewer(MAINT, 'advisory', 'reject', ['x']), rtReviewer(SEC, 'advisory', 'reject', ['x']), rtReviewer(EVI, 'advisory', 'pass')]]]) };
  },
  // 3 · a Build retry is running; its Build Card was restarted once in place.
  3: () => ({ key: 'pr:568', title: 'Assessment handoff after the last Retry', state: 'running', spine: ['running', 'pending', 'pending', 'pending'],
    unit: { badge: 'Building', live: rtSecs(4, 12), change: rtChange(568), retry_summary: { used: 1, limit: 3, rounds: ['fail', 'running'], reruns: 1 } },
    retry: { round: 2, max_rounds: 4 },
    rounds: [rtRound(1, [rtBuild('done', rtSecs(19, 26)), rtCode('done', 'reject', rtSecs(4, 7)), rtBeh('done', 'pass', rtSecs(6, 2))], rtMech(9, 9, rtSecs(1, 19), 'pass')),
      rtRound(2, [rtBuild('running', rtSecs(4, 12), [{ label: 'Blocked', tone: 'bad', active_seconds: rtSecs(2, 5) }])], null)], mech: null }),
  // 4 · six rounds, past the Retry limit, both checks rerun inside round 6; merged.
  4: () => {
    const m = rtMech(9, 9, rtSecs(1, 31), 'pass');
    return { key: 'pr:524', title: 'Journey acceptance for Retry', state: 'merged', spine: ['pass', 'pass', 'pass', 'pass'],
      unit: { change: rtChange(524, 5), retry_summary: { used: 5, limit: 3, rounds: ['fail', 'warn', 'fail', 'fail', 'warn', 'pass'], reruns: 4 } },
      rounds: [rtRound(1, [rtBuild('done', rtSecs(31, 2)), rtCode('done', 'reject', rtSecs(3, 11)), rtBeh('done', 'reject', rtSecs(9, 40))], rtMech(8, 8, rtSecs(1, 20), 'pass')),
        rtRound(2, [rtBuild('done', rtSecs(12, 44)), rtCode('done', 'pass', rtSecs(2, 20)), rtBeh('done', 'inconclusive', rtSecs(8, 5))], rtMech(8, 8, rtSecs(1, 24), 'skipped')),
        rtRound(3, [rtBuild('done', rtSecs(8, 12)), rtCode('done', 'reject', rtSecs(2, 57)), rtBeh('done', 'pass', rtSecs(7, 33))], rtMech(9, 9, rtSecs(1, 29), 'pass')),
        rtRound(4, [rtBuild('done', rtSecs(14, 50), [{ label: 'Blocked', tone: 'bad', active_seconds: rtSecs(5, 10) }]), rtCode('done', 'inconclusive', rtSecs(4, 15), OLD),
          rtBeh('done', 'pass', rtSecs(6, 58)), rtCode('done', 'reject', rtSecs(3, 36))], rtMech(9, 9, rtSecs(1, 33), 'skipped')),
        rtRound(5, [rtBuild('done', rtSecs(10, 5)), rtCode('done', 'pass', rtSecs(2, 48)), rtBeh('done', 'inconclusive', rtSecs(9, 12))], rtMech(9, 9, rtSecs(1, 27), 'skipped')),
        rtRound(6, [rtBuild('done', rtSecs(11, 20)), rtCode('done', 'reject', rtSecs(3, 2), OLD), rtBeh('done', 'inconclusive', rtSecs(8, 14), OLD), rtCode('done', 'pass', rtSecs(2, 31)),
          rtBeh('done', 'pass', rtSecs(6, 40))], m)], mech: m,
      review: rtReview('pass', 6, [rtReviewer(SEC, 'required', 'pass'), rtReviewer(MAINT, 'advisory', 'pass')],
        [5, 4, 3, 2, 1].map(i => [i, [rtReviewer(SEC, 'required', i === 1 ? 'reject' : 'pass', i === 1 ? ['x'] : []), rtReviewer(MAINT, 'advisory', i <= 3 ? 'reject' : 'pass', i <= 3 ? ['x'] : [])]])) };
  },
  // 5 · a clean first pass: nothing about retries, reruns or specialists anywhere.
  5: () => {
    const m = rtMech(9, 9, rtSecs(1, 12), 'pass');
    return { key: 'pr:521', title: 'Retry allowance projection', state: 'gate_wait', spine: ['pass', 'pass', 'pass', 'pending'],
      unit: { badge: 'Ready to merge', tone: 'info', merge_state: 'ready', activity: 'needs_you', change: rtChange(521), need: { item_id: LAND_ID, kind: 'land_change' }, retry_summary: null },
      rounds: [rtRound(1, [rtBuild('done', rtSecs(18, 3)), rtCode('done', 'pass', rtSecs(2, 5)), rtBeh('done', 'pass', rtSecs(4, 12))], m)], mech: m,
      gate: { ...railGate('pending', V2_HEAD), ready_to_land: true } };
  },
  // 6 · a Panel in round 2 (parallel lanes, never reruns) beside two advisory specialists, one still running.
  6: () => {
    const m = rtMech(7, 7, 58);
    const lane = (c) => ({ ...c, panel_id: RT_PANEL });
    const lanes = [lane(rtCode('done', 'pass', rtSecs(3, 10))), lane(rtCode('done', 'reject', rtSecs(2, 44))), lane(rtBeh('done', 'pass', rtSecs(5, 12))), lane(rtBeh('running', null, rtSecs(2, 10)))];
    return { key: 'pr:41', title: 'Docs nav: plain-language labels', state: 'running', spine: ['pass', 'pass', 'running', 'pending'],
      unit: { badge: 'Verifying', live: rtSecs(2, 10), change: rtChange(41), retry_summary: { used: 1, limit: 3, rounds: ['fail', 'running'], reruns: 0 } },
      rounds: [rtRound(1, [rtBuild('done', rtSecs(15, 40)), rtCode('done', 'reject', rtSecs(4, 2)), rtBeh('done', 'pass', rtSecs(6, 30))], rtMech(7, 7, rtSecs(1, 2))),
        rtRound(2, [rtBuild('done', rtSecs(9, 4)), ...lanes], m, { 'verify-code': 'reject', 'verify-behavior': 'pass' })], mech: m,
      panel: { id: RT_PANEL, consensus: 'reject', has_disagreement: true, dissent_lead: 'openai reject vs anthropic pass', expected_lanes: 4, decided_lanes: 3,
        lanes: lanes.map(l => ({ card_id: l.id, phase: l.phase, status: l.status, verdict: l.verdict, vendor: l.vendor, model_short: l.model_short })) },
      review: rtReview('not_applicable', 2, [rtReviewer(MAINT, 'advisory', 'pending'), rtReviewer(SEC, 'advisory', 'pass')],
        [[1, [rtReviewer(MAINT, 'advisory', 'pass'), rtReviewer(SEC, 'advisory', 'pass')]]]) };
  },
  // 7 · both built-in checks pass in round 2, the required specialist rejects: it blocks landing; the owner's action
  // is in the pinned stack.
  7: () => {
    const m = rtMech(9, 9, rtSecs(1, 17), 'pass');
    return { key: 'pr:572', title: 'Public SDK export check', state: 'needs_input', spine: ['pass', 'pass', 'pass', 'fail'],
      unit: { badge: 'Blocked', tone: 'bad', merge_state: 'held', activity: 'needs_you', change: rtChange(572), need: { item_id: SR_ID, kind: 'specialist_rejection' },
        retry_summary: { used: 1, limit: 3, rounds: ['fail', 'fail'], reruns: 0 } },
      rounds: [rtRound(1, [rtBuild('done', rtSecs(16, 48)), rtCode('done', 'reject', rtSecs(3, 20)), rtBeh('done', 'pass', rtSecs(5, 44))], rtMech(9, 9, rtSecs(1, 15), 'pass')),
        rtRound(2, [rtBuild('done', rtSecs(7, 36)), rtCode('done', 'pass', rtSecs(2, 12)), rtBeh('done', 'pass', rtSecs(5, 3))], m)], mech: m,
      gate: { ...railGate('pending', V2_HEAD), ready_to_land: false },
      review: rtReview('blocked', 2, [rtReviewer(SDK, 'required', 'reject', ['Removed exported type `PluginHostV2`', 'Renamed `register` export']), rtReviewer(MAINT, 'advisory', 'pass')],
        [[1, [rtReviewer(SDK, 'required', 'reject', ['x']), rtReviewer(MAINT, 'advisory', 'reject', ['x'])]]], { countersignable: true, failing_reviewer_ids: ['sdk-compatibility'] }) };
  },
};

/** An older backend's payload of a case: no `retry_summary`, `superseded`, `earlier_runs` or `mechanical`. */
const rtLegacy = (c) => {
  const { retry_summary: _summary, ...unit } = c.unit;
  return { ...c, unit, rounds: c.rounds.map(({ mechanical: _m, ...r }) => ({ ...r, cards: r.cards.map(({ superseded: _s, earlier_runs: _e, ...card }) => card) })) };
};

const rtUnit = (c) => railUnit(c.key, c.title, c.state, c.spine, { change: null, active_seconds: 0, ...c.unit });
const rtServed = (c) => ({ fast_path: false, retry: c.retry ?? null, checks: [...rtChecks(c.mech), ...(c.gate ? railCi('pass') : [])], ...(c.gate ? { merge_gate: c.gate } : {}),
  rounds: c.rounds, panel: c.panel ?? null, countersign: null, actions: [], specialist_review: c.review ?? null });
const RT_SR_ITEM = { ...railItem(SR_ID, 'specialist_rejection', true, 'Public SDK export check', { workstream: RT_LIMITS, unit_key: 'pr:572', context: 'Retry limit decisions',
  sentence: 'A required specialist rejected #572; countersign or send it back.' }), lane: 'needs_you', reason: 'Specialist rejection \u00b7 SDK compatibility' };
const RT_LAND_ITEM = { ...railItem(LAND_ID, 'land_change', true, 'Retry allowance projection', { workstream: RT_LIMITS, unit_key: 'pr:521', context: 'Retry limit decisions',
  sentence: 'A verified Change with a green Merge Gate waits for you to land it.' }), lane: 'needs_you', reason: 'Merge Gate ready: land #521' };

/** `[workstream, title, status, case numbers]` per scene (`retry-all`: the preview's two Workstreams). */
const RETRY_LAYOUT = {
  ...Object.fromEntries([1, 2, 3, 4, 5, 6, 7].map(n => [String(n), [[n === 1 || n === 6 ? RT_LANDING : RT_LIMITS, n === 1 || n === 6 ? '4 Landing copy plain language' : 'Retry limit decisions',
    n === 5 || n === 7 ? 'needs_you' : 'in_progress', [n]]]])),
  all: [[RT_LANDING, '4 Landing copy plain language', 'in_progress', [1, 6]], [RT_LIMITS, 'Retry limit decisions', 'needs_you', [4, 5, 7, 2, 3]]],
  fallback: [[RT_LANDING, '4 Landing copy plain language', 'in_progress', [1, 6, 3]]],
  reruns: [[RT_LANDING, '4 Landing copy plain language', 'in_progress', [1]]],
};

function retryState(name) {
  rtId = 0;
  const legacy = name === 'fallback';
  const made = (n) => (n === 1 ? RETRY_CASES[1](name === 'reruns') : RETRY_CASES[n]());
  const cases = Object.fromEntries([1, 2, 3, 4, 5, 6, 7].map(n => [n, legacy ? rtLegacy(made(n)) : made(n)]));
  const items = [];
  const wss = RETRY_LAYOUT[name].map(([ws, title, status, ns]) => {
    const units = ns.map(n => rtUnit(cases[n]));
    for (const n of ns) if (n === 7) items.push(RT_SR_ITEM); else if (n === 5) items.push(RT_LAND_ITEM);
    const needs = ns.filter(n => n === 5 || n === 7).map(n => ({ item_id: n === 7 ? SR_ID : LAND_ID, kind: n === 7 ? 'specialist_rejection' : 'land_change', title: cases[n].title, unit_key: cases[n].key }));
    return railWs(ws, title, status, units, { needs_you_count: needs.length, needs, done_units: units.filter(u => u.state === 'merged').length });
  });
  const details = Object.fromEntries(wss.map(w => [`/v2/workstreams/${w.workstream}`,
    railDetail(w, Object.fromEntries(RETRY_LAYOUT[name].find(([ws]) => ws === w.workstream)[3].map(n => [cases[n].key, { served: rtServed(cases[n]) }])))]));
  return { list: railList('session', wss), details, inbox: railInbox('session', items) };
}

/** `?scene=retry-<name>`: its `__fcV2Scene` answer and stored choices (served defaults), else undefined. */
export function retryScene(scene) {
  const name = String(scene ?? '').replace(/^retry-/u, '');
  if (!String(scene ?? '').startsWith('retry-') || !Object.hasOwn(RETRY_LAYOUT, name)) return undefined;
  const { list, details, inbox } = retryState(name);
  const answer = (route, query = '') => {
    const q = new URLSearchParams(query);
    if (route === '/v2/meta/taxonomy') return VERIFY_TAXONOMY;
    if (route === '/v2/workstreams') return q.has('status') ? railList('global', []) : list;
    if (route === '/v2/inbox') return q.get('scope') === 'session' ? inbox : { ...inbox, scope: 'global' };
    return details[route];
  };
  return { answer, stored: { 'rail.disclosure': [], 'rail.filter': 'all' } };
}
/** `[retry-<name> <path>, [model, payload]]` for every scene path (validated like `V2_SCHEMAS`). */
export const retrySceneFixtures = () => Object.keys(RETRY_LAYOUT).flatMap(name => {
  const { answer } = retryScene(`retry-${name}`);
  const paths = [['/v2/workstreams', 'scope=session', 'WorkstreamListResponse'], ['/v2/inbox', 'scope=session', 'InboxResponse'], ['/v2/meta/taxonomy', '', 'TaxonomyResponse'],
    ...answer('/v2/workstreams', 'scope=session').workstreams.map(w => [`/v2/workstreams/${w.workstream}`, '', 'WorkstreamDetailResponse'])];
  return paths.map(([route, query, model]) => [`retry-${name} ${route}${query ? `?${query}` : ''}`, [model, servedPayload(answer(route, query))]]);
});
"""
