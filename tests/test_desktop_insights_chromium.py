"""The Insights preview scenes (`dashboard.html?tab=insights&scene=insights-<name>`) rendered by the host's real React
reconciler in headless Chromium: each state is visible through the real `InsightsView`, and the harness request log
(`window.__harnessRequests`) shows which `/v2/insights` requests the page sent. The capture tool's QA overflow report
reads every Insights scene clean."""

from __future__ import annotations

import importlib.util
import json
import unittest
from typing import Any

from tests._env import PLUGIN_ROOT

# The rendered Insights state, every row's served `data-state`, the `/v2/insights` requests sent and the visible text.
STATE_JS = """(() => {
  const ins = document.querySelector('.fc2-ins');
  return { state: ins?.querySelector('[data-state]')?.dataset.state ?? null, alert: ins?.querySelector('[role=alert]')?.innerText ?? null,
    rows: Object.fromEntries([...document.querySelectorAll('.fc2-ins-prow')].map(r => [r.dataset.metric, r.dataset.state])),
    none: [...document.querySelectorAll('[data-field=none]')].map(n => n.innerText), notes: [...document.querySelectorAll('[data-field=perf-note], [data-field=state]')].map(n => n.innerText),
    stale: ins?.querySelector('.fc2-content > .fc2-note')?.innerText ?? null, plots: document.querySelectorAll('.fc2-ins-prow').length,
    retry: !!document.querySelector('[data-action=retry]'), back: !!document.querySelector('[data-action=zoom-back]'),
    title: document.querySelector('#fc2-ins-scope-h')?.innerText ?? null, phase: document.querySelector('.fc2-ins select[name=phase]')?.value ?? null, sent: window.__harnessRequests.map(r => r.path).filter(p => p.startsWith('/v2/insights')) };
})()"""
# Picks the `select[name=<name>]` option `<value>` the way a user does (a native `change` event React listens to).
SELECT_JS = """(() => {{ const s = document.querySelector('.fc2-ins select[name={name}]');
  Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, {value}); s.dispatchEvent(new Event('change', {{ bubbles: true }})) }})()"""
# Fails every hourly (`day=`) Insights request with a retryable 503, then selects the first plotted period.
FAIL_HOURLY_JS = """window.__fcV2Scene = (route, query = '') => route === '/v2/insights' && new URLSearchParams(query).get('day')
  ? Promise.reject({ status: 503, body: { detail: { code: 'store_unavailable', message: 'Hourly data unavailable' } } }) : undefined;
document.querySelector('.fc2-ins-hit').dispatchEvent(new MouseEvent('click', { bubbles: true }))"""
RANGE_JS = "[...document.querySelectorAll('.fc2-ins button')].find(b => b.innerText.trim() === {label}).click()"


def _pick(name: str, value: str) -> str:
    return SELECT_JS.format(name=name, value=json.dumps(value))


def _range(label: str) -> str:
    return RANGE_JS.format(label=json.dumps(label))


def _media() -> Any:
    spec = importlib.util.spec_from_file_location("capture_readme_media_focus", PLUGIN_ROOT / "tools" / "capture_readme_media_focus.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_scenes() -> dict[str, Any]:
    mod = _media()
    try:
        chrome = mod.media.find_chrome()
    except FileNotFoundError as exc:
        raise unittest.SkipTest(str(exc)) from exc
    httpd, base = mod.media._start_capture_server(mod.media.harness_handler("real"))
    out: dict[str, Any] = {}
    try:
        page = mod.CdpPipe(chrome, 1440, 1600)
        try:
            page.open_page()

            def visit(scene: str, *acts: str) -> list[dict[str, Any]]:
                page.goto(f"{base}/__harness/dashboard.html?tab=insights" + (f"&scene={scene}" if scene else ""))
                page.settle(300)
                steps = [page.evaluate(STATE_JS)]
                for js in acts:
                    page.evaluate(js)
                    page.settle(300)
                    steps.append(page.evaluate(STATE_JS))
                return steps

            out["default"] = visit("", _range("7 days"), _pick("repo", "platform-web"), _pick("phase", "build"))
            out["legacy"] = visit("insights-legacy", _range("All time"))
            out["loading"] = visit("insights-loading")
            out["empty"] = visit("insights-empty")
            out["calls-unavailable"] = visit("insights-calls-unavailable")
            out["error"] = visit("insights-error", "document.querySelector('[data-action=retry]').click()")
            out["refresh-error"] = visit("insights-refresh-error")
            out["zoom-error"] = visit("", _range("7 days"), _pick("phase", "build"), FAIL_HOURLY_JS,
                                      "document.querySelector('[data-action=view-hourly]').click()", "document.querySelector('[data-action=zoom-back]')?.click()")
        finally:
            page.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    out["qa"] = mod.media.qa_overflow(chrome, mod.media.INSIGHTS_QA["dashboard"])
    return out


class TestInsightsScenesInChromium(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.runs = _run_scenes()

    def test_each_range_repository_or_worker_filter_change_sends_exactly_one_new_summary_request(self):
        sent = [s["sent"] for s in self.runs["default"]]
        self.assertEqual(sent[0], ["/v2/insights?range=30d&performance=1"])
        self.assertEqual([b[len(a):] for a, b in zip(sent, sent[1:], strict=False)], [["/v2/insights?range=7d&performance=1"],
            ["/v2/insights?range=7d&repo=platform-web&performance=1"], ["/v2/insights?range=7d&repo=platform-web&performance=1&phase=build"]])
        self.assertEqual({s["state"] for s in self.runs["default"]}, {"content"})

    def test_an_older_backend_shows_legacy_insights_with_a_notice_and_never_requests_performance(self):
        first, after = self.runs["legacy"]
        self.assertEqual((first["state"], first["rows"]), ("content", {}))
        self.assertEqual(first["notes"][0], "This Factonio backend doesn't provide performance metrics yet; update it to see Performance.")
        self.assertEqual(after["sent"], ["/v2/insights?range=30d", "/v2/insights?range=all"])

    def test_a_pending_performance_request_shows_loading(self):
        (run,) = self.runs["loading"]
        self.assertEqual((run["state"], run["sent"]), ("loading", ["/v2/insights?range=30d&performance=1"]))

    def test_a_range_without_samples_shows_every_series_empty(self):
        (run,) = self.runs["empty"]
        self.assertEqual(run["state"], "content")
        self.assertEqual(set(run["rows"].values()), {"empty"})
        self.assertEqual(set(run["none"]), {"No measured samples in this range."})

    def test_unavailable_call_data_leaves_the_other_series_usable(self):
        (run,) = self.runs["calls-unavailable"]
        self.assertEqual(run["rows"], {"run_seconds": "ok", "step_seconds": "partial", "call_seconds": "unavailable", "output_tokens_per_call": "unavailable",
                                       "calls_per_run": "unavailable", "mechanical_seconds": "ok", "formal_seconds": "ok"})
        self.assertEqual(run["none"], ["Unavailable: these measurements could not be read."] * 3)
        self.assertIn("Partial: some samples lack this measurement and are left out.", run["notes"])

    def test_a_retryable_server_error_is_shown_with_retry_which_recovers(self):
        failed, retried = self.runs["error"]
        self.assertEqual((failed["state"], failed["alert"], failed["retry"]), ("error", "The Insights store is temporarily unavailable; retry.", True))
        self.assertEqual((retried["state"], retried["retry"]), ("content", False))
        self.assertEqual(retried["sent"], ["/v2/insights?range=30d&performance=1"] * 2)

    def test_a_failed_live_refresh_of_the_same_scope_keeps_the_plots_with_the_stale_content_note(self):
        (run,) = self.runs["refresh-error"]
        self.assertEqual((run["state"], run["alert"], run["retry"]), ("content", None, False))
        self.assertEqual(run["stale"], "Live updates paused · retrying")
        self.assertEqual(run["plots"], 7)
        self.assertEqual(run["sent"], ["/v2/insights?range=30d&performance=1"] * 2)

    def test_back_survives_a_failed_hourly_request_and_restores_the_window_and_filters_without_retrying_the_day(self):
        *_, failed, back = self.runs["zoom-error"]
        day = failed["sent"][-1]
        self.assertRegex(day, r"^/v2/insights\?range=24h&performance=1&day=\d{4}-\d{2}-\d{2}&phase=build$")
        self.assertEqual((failed["state"], failed["alert"], failed["retry"], failed["back"], failed["plots"]), ("error", "Hourly data unavailable", True, True, 0))
        self.assertRegex(failed["title"], r"^\d{4}-\d{2}-\d{2} · hourly · All repositories$")
        self.assertEqual((back["state"], back["back"], back["title"], back["phase"]), ("content", False, "Last 7 days · All repositories", "build"))
        self.assertIn("/v2/insights?range=7d&performance=1&phase=build", failed["sent"])
        self.assertEqual(back["sent"][: len(failed["sent"])], failed["sent"])
        self.assertEqual([p for p in back["sent"] if "day=" in p], [day])

    def test_every_insights_scene_reads_clean_in_the_qa_overflow_report(self):
        self.assertEqual(self.runs["qa"], {name: "" for name, *_ in _media().media.INSIGHTS_QA["dashboard"]})


if __name__ == "__main__":
    unittest.main()
