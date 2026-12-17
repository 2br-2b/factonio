"""README capture harness: the `?tab=insights&scene=insights-<name>` dashboard scenes of Insights (QA, synthetic).

Appended to `/__harness/mock-data.js` (it reuses that module's Insights fixtures). Every scene renders the real
`InsightsView` against one answer of `GET /status` / `GET /v2/insights`; the page's mocked requests are listed in
order in `window.__harnessRequests` (`bootPlugin`).
"""

from __future__ import annotations

import json

# The scene names (`?scene=insights-<name>`), in capture order:
# `legacy` an older backend without `v2_insights_performance` (it rejects the new query options);
# `loading` the `performance=1` request never settles; `empty` no samples or quality activity in any range;
# `calls-unavailable` the per-call series are `unavailable` and `step_seconds` is `partial`;
# `error` each scope's first `performance=1` request fails as a retryable `503 store_unavailable` (its retry and any
# request without `performance=1` answer normally);
# `refresh-error` each scope loads, then the live feed's long poll reports an `insights` change (about 1 s after that
# first answer) and the page's own refresh of the same scope fails as a retryable `503`: the earlier plots stay, with
# the stale-content note (every later request of a loaded scope fails too).
INSIGHTS_SCENES = ("legacy", "loading", "empty", "calls-unavailable", "error", "refresh-error")

INSIGHTS_SCENES_JS = f"\nexport const INSIGHTS_SCENES = {json.dumps([f'insights-{s}' for s in INSIGHTS_SCENES])};" + r"""
// ===== v2 fixtures: `?scene=insights-<name>` (Insights states) =====
const INSIGHTS_CALL_METRICS = ['call_seconds', 'output_tokens_per_call', 'calls_per_run'];
/** Series `s` with no numeric evidence: every point and the window `state`, count 0, null statistics. */
const perfNone = (s, state) => ({ ...s, state, count: 0, median: null, p90: null, previous_median: null, change_pct: null,
  points: s.points.map(p => ({ ...p, state, count: 0, median: null, p90: null })) });
/** Series `s` where some samples lack the measurement: `partial`, odd measured points `partial` too. */
const perfPartial = (s) => ({ ...s, state: 'partial', points: s.points.map((p, i) => (p.count > 0 && i % 2 ? { ...p, state: 'partial' } : p)) });
const zeroBucket = ({ start_ms, end_ms }) => ({ start_ms, end_ms, code_check: { pass: 0, total: 0 }, behavior_check: { pass: 0, total: 0 },
  escapes: { escaped: 0, verified: 0 }, retries: { retries: 0, units: 0 }, workstreams_started: 0 });
/** `v2Insights(query)` with no activity: zero buckets, null tiles, no phase durations, every series `empty`. */
function insightsEmpty(query) {
  const full = v2Insights(query);
  // Rates have no denominator; the started-workstreams count (denominator 1) is a real 0.
  const tiles = full.tiles.map(t => ({ ...t, value: t.key === 'workstreams_count' ? 0 : null, previous: null, delta: null, numerator: 0,
    denominator: t.key === 'workstreams_count' ? 1 : 0 }));
  const empty = { ...full, buckets: full.buckets.map(zeroBucket), tiles, phase_durations: [] };
  return full.performance ? { ...empty, performance: { ...full.performance, series: full.performance.series.map(s => perfNone(s, 'empty')) } } : empty;
}
/** `v2Insights(query)` whose call observations could not be read: per-call series `unavailable`, steps `partial`. */
function insightsCallsUnavailable(query) {
  const full = v2Insights(query);
  if (!full.performance) return full;
  const series = full.performance.series.map(s => (INSIGHTS_CALL_METRICS.includes(s.metric) ? perfNone(s, 'unavailable')
    : s.metric === 'step_seconds' ? perfPartial(s) : s));
  return { ...full, performance: { ...full.performance, series } };
}
/** The `refresh-error` long-poll page: one change to Insights (the feed invalidates every Insights query). */
export const INSIGHTS_REFRESH_EVENTS = { cursor: 'c2', reset: false, events: [{ seq: 2, entity: 'insights', id: '*', version: 'v2' }] };
const storeUnavailable = () => Promise.reject({ status: 503, body: { detail: { code: 'store_unavailable', message: 'The Insights store is temporarily unavailable; retry.' } } });
/** `?scene=insights-refresh-error`: each scope's first answer is served, every later one fails; the first long poll
 * answers `INSIGHTS_REFRESH_EVENTS` 1 s after the first served answer, later long polls never settle. */
function insightsRefreshError() {
  const served = new Set();
  let loaded;
  const changed = new Promise(resolve => { loaded = resolve; });
  let polled = false;
  return (route, query = '') => {
    if (route === '/v2/events' && query.includes('since=')) {
      if (polled) return new Promise(() => {});
      polled = true;
      return changed.then(() => INSIGHTS_REFRESH_EVENTS);
    }
    if (route !== '/v2/insights') return undefined;
    if (served.has(query)) return storeUnavailable();
    served.add(query);
    setTimeout(loaded, 1000);
    return undefined;
  };
}
const isPerf = (query) => new URLSearchParams(query ?? '').get('performance') === '1';
/** The `__fcV2Scene` answer of `?scene=insights-<name>` (a fresh one per page load); undefined for any other scene. */
export function insightsScene(scene) {
  if (!INSIGHTS_SCENES.includes(scene)) return undefined;
  if (scene === 'insights-refresh-error') return insightsRefreshError();
  const failed = new Set();
  return (route, query = '') => {
    if (scene === 'insights-legacy' && route === '/status') return { ...V2_STATUS, capabilities: V2_CAPABILITIES.filter(c => c !== 'v2_insights_performance') };
    if (route !== '/v2/insights') return undefined;
    if (scene === 'insights-legacy') return /(^|&)(performance|day|phase|route)=|range=24h/u.test(query) ? httpReject(422, 'Unknown query parameter.') : V2_INSIGHTS;
    if (scene === 'insights-empty') return insightsEmpty(query);
    if (scene === 'insights-calls-unavailable') return insightsCallsUnavailable(query);
    if (!isPerf(query)) return undefined;
    if (scene === 'insights-loading') return new Promise(() => {});
    if (failed.has(query)) return undefined;
    failed.add(query);
    return storeUnavailable();
  };
}
/** `[<scene> <path>, [model, payload]]` for the served (settled, successful) Insights scene answers (validated like `V2_SCHEMAS`). */
export const insightsSceneFixtures = () => [['insights-legacy', 'range=30d', 'InsightsResponse'], ['insights-empty', 'range=30d', 'InsightsResponse'],
  ['insights-empty', 'range=30d&performance=1', 'InsightsPerformanceResponse'], ['insights-empty', 'range=24h&performance=1&day=2026-12-01', 'InsightsPerformanceResponse'],
  ['insights-calls-unavailable', 'range=7d&performance=1', 'InsightsPerformanceResponse'], ['insights-calls-unavailable', 'range=all&performance=1&phase=build', 'InsightsPerformanceResponse']]
  .map(([scene, query, model]) => [`${scene} /v2/insights?${query}`, [model, insightsScene(scene)('/v2/insights', query)]])
  .concat([['insights-refresh-error /v2/events?since=c1', ['EventsResponse', INSIGHTS_REFRESH_EVENTS]]]);
"""
