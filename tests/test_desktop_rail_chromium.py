"""The Desktop rail laid out by headless Chromium with the host's real React reconciler. The pinned `Needs you` stack
sticks right under the dynamically sized top bar while the pane scrolls, is capped at half the pane with every action
still reachable inside it, and `Show unit` lands below the whole pinned area, at a narrow and a wide pane. Real key
presses: Escape closes an open stage's detail from its row or its detail, and a control Tab focuses inside the capped
stack stays in its visible box through a re-render, under both renderers. A live Define row is one line; its model shows
once the step is opened."""

from __future__ import annotations

import importlib.util
import unittest
from collections.abc import Callable
from typing import Any

from tests._env import PLUGIN_ROOT

PANES = (260, 560)
HEIGHT = 550  # px: the reviewed short pane, so both stacks below sit in a scrolling rail


def _probe(react: str, run: Callable[[Any, Any, str], dict[Any, Any]]) -> dict[Any, Any]:
    """`run(mod, page, base)` against the capture harness served with `react` in one headless Chromium page."""
    spec = importlib.util.spec_from_file_location("capture_readme_media_focus", PLUGIN_ROOT / "tools" / "capture_readme_media_focus.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
        chrome = mod.media.find_chrome()
    except FileNotFoundError as exc:
        raise unittest.SkipTest(str(exc)) from exc
    httpd, base = mod.media._start_capture_server(mod.media.harness_handler(react))
    try:
        page = mod.CdpPipe(chrome, 1400, 1600)
        try:
            page.open_page()
            return run(mod, page, base)
        finally:
            page.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def _pinned_rows() -> dict[tuple[str, int], dict[str, Any]]:
    def run(mod: Any, page: Any, base: str) -> dict[Any, Any]:
        rows: dict[tuple[str, int], dict[str, Any]] = {}
        for pane in PANES:
            # verify-failure serves one 78px card; the default sidebar serves three, past half the pane even shut.
            rows[("short", pane)] = mod.run_pinned(page, base, "verify-failure", pane, HEIGHT)
            rows[("oversized", pane)] = mod.run_pinned(page, base, "", pane, HEIGHT)
            rows[("oversized-open", pane)] = mod.run_pinned(page, base, "", pane, HEIGHT, grow=True)
        return rows

    return _probe("real", run)


class TestPinnedNeedsStackInChromium(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = _pinned_rows()

    def test_the_stack_sticks_right_under_the_top_bar_however_tall_the_bar_wraps(self):
        for (kind, pane), r in self.rows.items():
            with self.subTest(kind=kind, pane=pane):
                top, end = r["top"], r["end"]
                self.assertEqual((top["position"], top["rail"]["height"]), ("sticky", HEIGHT))
                self.assertGreater(end["scroll"], 0)  # the rail really scrolled under it
                self.assertEqual(end["head"], top["head"])
                self.assertEqual(end["needs"]["top"], end["head"]["bottom"])
                self.assertEqual(end["needs"]["height"], top["needs"]["height"])
        # The bar wraps taller at the narrow pane, and the stack's offset follows it.
        self.assertGreater(self.rows[("short", 260)]["end"]["head"]["height"], self.rows[("short", 560)]["end"]["head"]["height"])

    def test_a_short_stack_keeps_its_full_height_without_scrolling_inside(self):
        for pane in PANES:
            with self.subTest(pane=pane):
                r = self.rows[("short", pane)]
                self.assertLess(r["top"]["needs"]["height"], HEIGHT / 2)
                self.assertEqual(r["end"]["inner"][0], r["end"]["inner"][1])

    def test_an_oversized_stack_is_capped_at_half_the_pane_and_scrolls_inside_with_every_action_reachable(self):
        for kind in ("oversized", "oversized-open"):
            for pane in PANES:
                with self.subTest(kind=kind, pane=pane):
                    r = self.rows[(kind, pane)]
                    end, last = r["end"], r["last"]
                    self.assertLessEqual(end["needs"]["height"], HEIGHT / 2 + 0.5)
                    self.assertGreater(end["inner"][0], end["inner"][1])
                    self.assertGreaterEqual(end["rail"]["bottom"] - end["needs"]["bottom"], HEIGHT / 4)  # workstreams stay usable
                    self.assertTrue(last["focused"])
                    self.assertGreaterEqual(last["box"]["top"], last["needs"]["top"])
                    self.assertLessEqual(last["box"]["bottom"], last["needs"]["bottom"])

    def test_show_unit_lands_the_focused_unit_below_the_pinned_area(self):
        for kind in ("oversized", "oversized-open"):
            for pane in PANES:
                with self.subTest(kind=kind, pane=pane):
                    shown = self.rows[(kind, pane)]["shown"]
                    self.assertIsNotNone(shown)
                    self.assertEqual(shown["action"], "toggle-unit")
                    self.assertGreaterEqual(shown["box"]["top"], shown["needs"]["bottom"])
                    self.assertLessEqual(shown["box"]["bottom"], shown["rail"]["bottom"])


# AI Verification rejected (open by default) and waiting (closed by default), at the reviewed narrow pane.
ESCAPE_SCENES = ("verify-failure", "verify-pending")


class TestStageEscapeInChromium(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = _probe("real", lambda mod, page, base: {s: mod.run_stage_escape(page, base, s, 320) for s in ESCAPE_SCENES})

    def test_escape_on_an_open_stage_row_or_inside_its_detail_closes_it_and_keeps_focus_on_its_row(self):
        for scene in ESCAPE_SCENES:
            for where in ("row", "detail"):
                with self.subTest(scene=scene, where=where):
                    r = self.rows[scene][where]
                    self.assertEqual(r["was"]["expanded" if where == "row" else "peek"], "true" if where == "row" else "ai_verification")
                    f = r["focus"]
                    self.assertEqual((f["action"], f["stage"], f["expanded"], f["peek"], f["focus_visible"]), ("stage", "ai_verification", "false", None, True))
                    # The unit and its workstream stay open, and the host never sees the Escape the stage consumed.
                    self.assertEqual(r["after"], r["before"])

    def test_escape_on_a_closed_stage_row_is_left_to_the_host(self):
        for scene in ESCAPE_SCENES:
            with self.subTest(scene=scene):
                r = self.rows[scene]["closed"]
                self.assertEqual((r["was"]["expanded"], r["focus"]["expanded"]), ("false", "false"))
                self.assertEqual(r["after"], {**r["before"], "host": r["before"]["host"] + 1})


class TestCappedStackFocusInChromium(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = {react: _probe(react, lambda mod, page, base: {"rows": mod.run_stack_tab(page, base, 320, HEIGHT)})["rows"] for react in ("shim", "real")}

    def test_a_tab_focused_control_stays_inside_the_capped_stacks_visible_box_through_a_re_render(self):
        for react, rows in self.rows.items():
            with self.subTest(react=react):
                self.assertGreaterEqual(len(rows), 10)  # every opened card's controls were traversed
                self.assertTrue(all(r["capped"] for r in rows))
                self.assertGreater(rows[-1]["scroll"], 0)  # the stack really scrolled inside itself
                hidden = [r["label"] for r in rows if not (r["inside"] and r["box"]["top"] >= r["needs"]["top"] - 0.5 and r["box"]["bottom"] <= r["needs"]["bottom"] + 0.5)]
                self.assertEqual(hidden, [])


# `?scene=cards`' Workstream with Define running (served model metadata) and Design queued: its closed rows' boxes, the
# model text on the Define row, the visible spinners, then the opened Define detail's models.
FRAMING_WS = "omnim-ai-factonio-assisted-evidence-drafting"
FRAMING_ROW_JS = r"""(async ws => {
  const box = el => { const r = el.getBoundingClientRect(); return { top: r.top, bottom: r.bottom, height: r.height }; };
  const shown = el => el.getClientRects().length > 0;
  const sec = document.querySelector(`.fc2-rws[data-ws="${ws}"]`);
  const row = phase => sec.querySelector(`.fc2-sp--framing [data-action="framing-step"][data-stage="${phase}"]`);
  const define = row('define');
  const closed = { expanded: define.getAttribute('aria-expanded'), define: box(define), design: box(row('design')),
    parts: ['.fc2-sp-name', '.fc2-sp-word', '.fc2-sp-time'].map(s => box(define.querySelector(s))),
    models: define.querySelectorAll('[data-chip="vendor"], .fc2-ln-model').length, text: define.textContent,
    spinners: [...sec.querySelectorAll('[data-glyph="spinner"]')].filter(shown).length };
  define.click();
  await new Promise(r => setTimeout(r, 300));
  const peek = sec.querySelector('[aria-label="Define detail"]');
  return { closed, opened: { expanded: row('define').getAttribute('aria-expanded'),
    models: peek === null ? null : [...peek.querySelectorAll('.fc2-ln-model')].filter(shown).map(e => e.textContent) } };
})"""


class TestLiveFramingRowInChromium(unittest.TestCase):
    """A live Define row is one line (glyph, name, state word, clock); its model shows only once the step is opened."""

    @classmethod
    def setUpClass(cls) -> None:
        def run(mod: Any, page: Any, base: str) -> dict[Any, Any]:
            out = {}
            for pane in (260, 320):
                page.goto(f"{base}/__harness/sidebar.html?scene=cards&pane={pane}")
                out[pane] = page.evaluate(f"{FRAMING_ROW_JS}({FRAMING_WS!r})")
            return out

        cls.rows = _probe("real", run)

    def test_a_closed_running_define_row_is_one_line_without_its_model(self):
        for pane, r in self.rows.items():
            with self.subTest(pane=pane):
                c = r["closed"]
                self.assertEqual((c["expanded"], c["models"], c["spinners"]), ("false", 0, 1))
                self.assertNotIn("claude-opus-5-5", c["text"])
                self.assertEqual(c["define"]["height"], c["design"]["height"])  # one row height, as the queued Design
                self.assertLessEqual(c["define"]["height"], 28)
                self.assertEqual({(p["top"], p["height"]) for p in c["parts"]}, {(c["parts"][0]["top"], 20)})  # one 20px line

    def test_opening_define_shows_its_cards_models(self):
        for pane, r in self.rows.items():
            with self.subTest(pane=pane):
                self.assertEqual(r["opened"], {"expanded": "true", "models": ["gpt-6.1", "claude-opus-5-5"]})


if __name__ == "__main__":
    unittest.main()
