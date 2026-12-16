"""README capture harness: the eight `?scene=verify-<name>` sidebar scenes of the open Unit's verification stages.

Appended to `/__harness/mock-data.js` (it reuses that module's fixture helpers). Each scene serves one Workstream with
one open Unit (`pr:41`) in a served state: panel consensus pending / running / pass / disagreement / failure / missing
lanes, and the panel-less `plain` and `fastpath` Units.
"""

from __future__ import annotations

# The README scene names (`?scene=verify-<name>`), in capture order; `VERIFY` below serves each, plus the QA-only
# `blocked` (failing Merge Gate evidence), `stale` (queued lanes served with stale execution anchors), `legacy` (an
# older backend: no `merge_state` or `activity`) and `local` (a local-branch Change, no link; the list `has_more`, so
# the rail shows `View all in dashboard ↗`).
VERIFY_SCENES = ("pending", "running", "pass", "disagreement", "failure", "missing", "plain", "fastpath")

VERIFY_SCENES_JS = r"""
// ===== v2 fixtures: `?scene=verify-<name>` (rail verification clarity) =====
const VW = 'omnim-ai-factonio-search-filters';
const VU = 'pr:41';
const VLOCAL = 'local:factonio/restore-search-filter';
const VHEAD = 'a3ce9b2d17e5b40c8916f2a7d3e0b5c4f1e2d3c4';
const VPANEL = 'vp_41a3ce9b2c';
const VCHANGE = { forge: 'github', change_id: 41, url: 'https://github.com/acme/search/pull/41', head_sha: VHEAD, state: 'open' };
/** The served results this rail needs beyond the shared fixture: the consensus words `Pending` and `Inconclusive`. */
const VERIFY_TAXONOMY = { ...RAIL_TAXONOMY, results: [...RAIL_TAXONOMY.results, { code: 'pending', label: 'Pending', tone: 'warn' },
  { code: 'inconclusive', label: 'Inconclusive', tone: 'warn' }] };
const VENDOR = { gpt: 'openai', grok: 'xai', sonnet: 'anthropic' };
const secsAgo = (s) => V2_NOW - s * 1000;
/** A served card whose current attempt ran `[from, from - secs]` seconds ago (`secs` null: still running; `from`
 * null: queued, no attempt yet). */
const vCard = (id, phase, status, model, verdict, from, secs, o = {}) => ({ ...railCard(id, phase, status, model, { vendor: VENDOR[model],
  verdict, active_seconds: from === null ? null : secs ?? 0, anchor_epoch_ms: from !== null && secs === null ? secsAgo(from) : null }), ...o });
const vLane = (id, phase, status, model, verdict, from, secs) => vCard(id, phase, status, model, verdict, from, secs, { panel_id: VPANEL });
/** One served round from `start` seconds ago lasting `secs` (null: open). */
const vRound = (index, cards, start, secs) => ({ index, started_ms: secsAgo(start), ended_ms: secs === null ? null : secsAgo(start - secs),
  duration_seconds: secs, verdicts: Object.fromEntries(cards.filter(c => c.verdict !== null).map(c => [c.phase, c.verdict])), cards });
const vBuild = (id, start, secs) => vCard(id, 'build', 'done', 'sonnet', null, start, secs);
/** Rounds 1-4 of the before case: two rejected, then two Build-only rounds. */
const EARLIER = [
  vRound(1, [vBuild('t_41b1', 9000, 300), vCard('t_41c1', 'verify-code', 'done', 'gpt', 'reject', 8690, 140), vCard('t_41d1', 'verify-behavior', 'done', 'grok', 'pass', 8690, 170)], 9000, 492),
  vRound(2, [vBuild('t_41b2', 8000, 250), vCard('t_41c2', 'verify-code', 'done', 'gpt', 'pass', 7740, 120), vCard('t_41d2', 'verify-behavior', 'done', 'grok', 'reject', 7740, 150)], 8000, 414),
  vRound(3, [vBuild('t_41b3', 6000, 190)], 6000, 190),
  vRound(4, [vBuild('t_41b4', 4000, 263)], 4000, 263),
];
const NEWEST_BUILD = vBuild('t_41b5', 1500, 261);
const MECH = [...['python3 tools/run_tests.py', 'uvx ruff check .', 'uvx mypy', 'bun run desktop:test', 'bun run desktop:lint', 'bun run desktop:arch',
  'node --check desktop/plugin.js', 'python3 tools/check_repo_integrity.py'].map((n, i) => railCheck('harness', n, 'pass', 20 + i * 9)), railCheck('formal', 'Formal', 'pass', 12)];
const CI = ['test-core', 'test-desktop', 'lint', 'mutation', 'typecheck', 'media'].map((n, i) => railCheck('ci', n, 'pass', 120 + i * 31));
const vGate = (ready) => ({ ...railGate('pass', VHEAD), snapshot_ms: secsAgo(120), ready_to_land: ready });
/** A failing gate with the longest served evidence words. */
const BLOCKED_GATE = { ...railGate('fail', VHEAD), snapshot_ms: secsAgo(120), ready_to_land: false, cells: [{ key: 'ci', label: 'CI', state: 'bad', value: 'Rejected' },
  { key: 'reviews', label: 'Reviews', state: 'bad', value: 'Changes requested' }, { key: 'branch', label: 'Branch', state: 'bad', value: 'Conflicts' }] };
/** A queued lane still served an execution anchor `1000` seconds old (and its recorded `secs`). */
const staleLane = (lane, secs) => ({ ...lane, active_seconds: secs, anchor_epoch_ms: secsAgo(1000) });
const stageRow = (stage, label, status, from, to) => ({ stage, label, status, started_ms: from === null ? null : secsAgo(from), ended_ms: to === null ? null : secsAgo(to) });
/** The four served stages: Build, Mechanical Verification, AI Verification `[from, to]` and the Merge Gate. */
const vFlow = (ai, aiFrom, aiTo, gate) => [stageRow('build', 'Build', 'pass', 1500, 1239), stageRow('mechanical_verification', 'Mechanical Verification', 'pass', 1230, 1100),
  stageRow('ai_verification', 'AI Verification', ai, aiFrom, aiTo), stageRow('merge_gate', 'Merge Gate', gate, gate === 'pending' ? null : aiTo, null)];
const RECHECK = v2Action({ kind: 'recheck_panel', label: 'Re-evaluate panel', consequence_label: "Recomputes consensus from the lanes' current verdicts. Starts no new checks.",
  endpoint: '/panels/evaluate', pins: { panel_id: VPANEL, workstream: VW }, confirmation: 'none' });
const REFRESH = v2Action({ kind: 'refresh_gate', label: 'Refresh gate', consequence_label: 'Re-reads the CI and review state of change 41 from the forge.',
  endpoint: '/changes/omnim-ai-factonio/41/refresh-gate', pins: { expected_head_sha: VHEAD, workstream: VW }, confirmation: 'none' });
const vPanel = (lanes, consensus, expected, o = {}) => ({ id: VPANEL, consensus, has_disagreement: false, dissent_lead: null, expected_lanes: expected,
  decided_lanes: lanes.filter(l => l.verdict !== null).length,
  lanes: lanes.map(l => ({ card_id: l.id, phase: l.phase, status: l.status, verdict: l.verdict, vendor: l.vendor, model_short: l.model_short })), ...o });
const codeLane = (model, status, verdict, from, secs) => vLane(`t_41c5${model === 'gpt' ? 'a' : 'b'}`, 'verify-code', status, model, verdict, from, secs);
const behaviorLane = (model, status, verdict, from, secs) => vLane(`t_41d5${model === 'gpt' ? 'a' : 'b'}`, 'verify-behavior', status, model, verdict, from, secs);
const PASSED = [codeLane('gpt', 'done', 'pass', 1090, 134), behaviorLane('gpt', 'done', 'pass', 1088, 186)];
const NEED_ID = `review_rejection:${V2_REPO}:41`;
const NEED_ITEM = { ...railItem(NEED_ID, 'review_rejection', true, 'Panel rejected PR #41', { workstream: VW, unit_key: VU, context: 'Restore the search filter',
  sentence: 'All four lanes rejected PR #41 and its retries are spent; decide how it continues.' }), lane: 'needs_you' };
/** Each scene: its unit summary fields and its served detail fields. */
const VERIFY = {
  pending: () => ({ unit: { state: 'gate_wait', badge: 'Pending', tone: 'muted', status_line: 'AI Verification · 2 of 4 lanes decided' },
    lanes: [...PASSED, codeLane('grok', 'ready', null, null), behaviorLane('grok', 'ready', null, null)], consensus: 'pending', ai: 'pending', aiTo: null, gate: true }),
  running: () => ({ unit: { state: 'running', badge: 'Running', tone: 'info', status_line: 'AI Verification · 2 of 4 lanes decided', live: 37 },
    lanes: [...PASSED, codeLane('grok', 'ready', null, null), behaviorLane('grok', 'running', null, 37, null)], consensus: 'pending', ai: 'running', aiTo: null, gate: true }),
  pass: () => ({ unit: { state: 'done', badge: 'Verified', tone: 'ok', status_line: 'Verified · ready to land' },
    lanes: [...PASSED, codeLane('grok', 'done', 'pass', 1085, 108), behaviorLane('grok', 'done', 'pass', 1084, 167)], consensus: 'pass', ai: 'pass', aiTo: 902, gate: true, ready: true }),
  disagreement: () => ({ unit: { state: 'attention', badge: 'Rejected', tone: 'bad', status_line: 'Rejected · a lane disagrees' },
    lanes: [...PASSED, codeLane('grok', 'done', 'reject', 1085, 108), behaviorLane('grok', 'done', 'pass', 1084, 167)], consensus: 'reject', ai: 'fail', aiTo: 902, gate: true,
    panel: { has_disagreement: true, dissent_lead: 'grok: clearing the query drops the saved filter instead of restoring it.' } }),
  failure: () => ({ unit: { state: 'needs_input', badge: 'Needs you', tone: 'warn', status_line: 'Rejected', need: { item_id: NEED_ID, kind: 'review_rejection' } },
    lanes: [codeLane('gpt', 'done', 'reject', 1090, 134), behaviorLane('gpt', 'done', 'reject', 1088, 186), codeLane('grok', 'done', 'reject', 1085, 108),
      behaviorLane('grok', 'done', 'reject', 1084, 167)], consensus: 'reject', ai: 'fail', aiTo: 902, gate: true, need: true }),
  missing: () => ({ unit: { state: 'attention', badge: 'Inconclusive', tone: 'warn', status_line: 'Inconclusive · 1 lane missing' },
    lanes: [...PASSED, codeLane('grok', 'done', 'pass', 1085, 108)], consensus: 'inconclusive', ai: 'warn', aiTo: 902, gate: true }),
  plain: () => ({ unit: { state: 'running', badge: 'Verifying', tone: 'info', status_line: 'AI Verification · Code 1/1 · Behavior 0/1', live_anchors_ms: [] },
    lanes: [vCard('t_41c5a', 'verify-code', 'done', 'gpt', 'pass', 1090, 134), vCard('t_41d5b', 'verify-behavior', 'ready', 'grok', null, null)], ai: 'pending', aiTo: null, gate: false }),
  blocked: () => ({ unit: { state: 'attention', badge: 'Blocked', tone: 'bad', status_line: 'Merge Gate · Branch Conflicts' },
    lanes: [...PASSED, codeLane('grok', 'done', 'pass', 1085, 108), behaviorLane('grok', 'done', 'pass', 1084, 167)], consensus: 'pass', ai: 'pass', aiTo: 902, gate: true,
    gateState: 'fail', gateServed: BLOCKED_GATE }),
  stale: () => ({ unit: { state: 'running', badge: 'Running', tone: 'info', status_line: 'AI Verification · 1 of 4 lanes decided', live: 37 },
    lanes: [PASSED[0], staleLane(behaviorLane('gpt', 'ready', null, null), 0), staleLane(codeLane('grok', 'ready', null, null), 17), behaviorLane('grok', 'running', null, 37, null)],
    consensus: 'pending', ai: 'running', aiTo: null, gate: true }),
  fastpath: () => ({ unit: { state: 'done', badge: 'Verified', tone: 'ok', status_line: 'Verified · ready to land' }, fast: true,
    lanes: [vCard('t_41c5a', 'verify-code', 'done', 'gpt', 'pass', 1090, 134)], ai: 'pass', aiTo: 956, gate: true, ready: true }),
  legacy: () => ({ unit: { state: 'done', badge: 'Verified', tone: 'ok', status_line: 'Verified · ready to land', older_backend: true },
    lanes: [...PASSED, codeLane('grok', 'done', 'pass', 1085, 108), behaviorLane('grok', 'done', 'pass', 1084, 167)], consensus: 'pass', ai: 'pass', aiTo: 902, gate: true, ready: true }),
  local: () => ({ key: VLOCAL, unit: { state: 'running', badge: 'Verifying', tone: 'info', status_line: 'AI Verification · 2 of 4 lanes decided', live: 37,
    change: { forge: 'local', change_id: 'factonio/restore-search-filter', url: null, head_sha: VHEAD, state: 'open' } },
    lanes: [...PASSED, codeLane('grok', 'ready', null, null), behaviorLane('grok', 'running', null, 37, null)], consensus: 'pending', ai: 'running', aiTo: null, gate: false, more: true }),
};

function verifyState(name) {
  const s = VERIFY[name]();
  const flow = vFlow(s.ai, s.lanes.some(l => l.active_seconds !== null) ? 1090 : null, s.aiTo, s.gate ? s.gateState ?? 'pass' : 'pending');
  // The unit clock: the newest round's current attempts (ended ones summed; a running one anchors the live part).
  const active = [NEWEST_BUILD, ...s.lanes].reduce((n, c) => n + (c.status === 'running' ? 0 : c.active_seconds ?? 0), 0);
  const gate = s.gate ? s.gateServed ?? vGate(s.ready === true) : null;
  const key = s.key ?? VU;
  const unit = railUnit(key, 'Restore the search filter', s.unit.state, flow.map(f => f.status), { change: VCHANGE, active_seconds: active,
    landable: gate?.ready_to_land === true, ...s.unit });
  const panel = s.consensus ? vPanel(s.lanes, s.consensus, 4, s.panel) : null;
  const served = { stage_flow: flow, fast_path: s.fast === true, checks: [...MECH, ...(s.gate ? CI : [])], merge_gate: gate,
    rounds: [...EARLIER, vRound(5, [NEWEST_BUILD, ...s.lanes], 1500, null)], panel, actions: [...(panel ? [RECHECK] : []), ...(s.gate ? [REFRESH] : [])] };
  const status = s.need ? 'needs_you' : s.unit.state === 'done' ? 'waiting' : s.ai === 'fail' || s.ai === 'warn' ? 'attention' : s.unit.state === 'running' ? 'in_progress' : 'waiting';
  const ws = railWs(VW, 'Search filters', status, [unit], { needs_you_count: s.need ? 1 : 0, framing: { define: 'done', design: 'done' },
    needs: s.need ? [{ item_id: NEED_ID, kind: 'review_rejection', title: NEED_ITEM.title, unit_key: VU }] : [] });
  return { list: { ...railList('session', [ws]), ...(s.more ? { has_more: true, next_cursor: 'c1', total_count: 51 } : {}) }, detail: railDetail(ws, { [key]: { served, wall: 9000 } }), inbox: railInbox('session', s.need ? [NEED_ITEM] : []) };
}

/** `?scene=verify-<name>`: its `__fcV2Scene` answer and the rail's stored choices (its Unit open, every Workstream
 * listed: a waiting one is not Active), else undefined. */
export function verifyScene(scene) {
  const name = String(scene ?? '').replace(/^verify-/u, '');
  if (!String(scene ?? '').startsWith('verify-') || !Object.hasOwn(VERIFY, name)) return undefined;
  const { list, detail, inbox } = verifyState(name);
  const answer = (route, query = '') => {
    if (route === '/v2/meta/taxonomy') return VERIFY_TAXONOMY;
    if (route === '/v2/workstreams') return new URLSearchParams(query).has('status') ? railList('global', []) : list;
    if (route === `/v2/workstreams/${VW}`) return detail;
    if (route === '/v2/inbox') return new URLSearchParams(query).get('scope') === 'session' ? inbox : { ...inbox, scope: 'global' };
    return undefined;
  };
  return { answer, stored: { 'rail.disclosure': railOpened([[VW, list.workstreams[0].units[0]]]), 'rail.filter': 'all' } };
}
/** `[verify-<name> <path>, [model, payload]]` for every verify scene path (validated like `V2_SCHEMAS`); `legacy` is
 * an older backend's payload, which today's schemas reject by design. */
export const verifySceneFixtures = () => Object.keys(VERIFY).filter(name => name !== 'legacy').flatMap(name => {
  const { answer } = verifyScene(`verify-${name}`);
  return [['/v2/workstreams', 'scope=session', 'WorkstreamListResponse'], [`/v2/workstreams/${VW}`, '', 'WorkstreamDetailResponse'],
    ['/v2/inbox', 'scope=session', 'InboxResponse'], ['/v2/meta/taxonomy', '', 'TaxonomyResponse']]
    .map(([route, query, model]) => [`verify-${name} ${route}${query ? `?${query}` : ''}`, [model, servedPayload(answer(route, query))]]);
});
"""
