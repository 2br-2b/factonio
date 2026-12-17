"""Bundle-and-capture contract of desktop/plugin.js (UI behavior: ``bun run desktop:test``): ``node --check``, SDK lint, imports, theme
tokens, manifest ``name`` == bundle ``id``, ``config_schema``, and ``tools/capture_readme_media.py`` targets, shims and intervention scenes."""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import hermes_yaml as yaml
except ImportError:
    import yaml

from tests._env import PLUGIN_ROOT

PLUGIN_JS = PLUGIN_ROOT / "desktop" / "plugin.js"
_HAS_NODE = shutil.which("node") is not None
_IMPORT_RE = re.compile(r"^(?:import [^;]*?|\}) from ['\"]([^'\"]+)['\"]", re.M)
_COLOR_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(")
IV_SHOTS = ("decision", "recovery", "recovery-present", "recovery-cleared", "long", "missing")  # intervention scene QA captures
# `bun run build:desktop` lowers module-scope `const` to `var`.
_STYLES_OPEN_RE = re.compile(r"(?:const|var)\s+STYLES\s*=\s*`")

THEME_SEARCHES = ["?pane=320&scene=calm&popover=1&theme=light", "?tab=ledger&draft=partial&theme=light", "?theme=light", "", "?theme=dark", "?scene=blocking&draft=ready"]
LIGHT_TOKENS = {"color-scheme": "light", "--ui-base": "#1f2328", "--ui-accent": "#2ea043", "--ui-bg-chrome": "color-mix(in srgb, #ffffff 92%, #f3f3f3)",
                "--ui-bg-sidebar": "#f6f8fa", "--ui-bg-elevated": "color-mix(in srgb, #ffffff 28%, #fcfcfc)", "--ui-success": "#12a66d", "--dt-destructive": "#cf222e"}
CAPTURE_SHIM_SCRIPT = r"""
import { registerHooks } from 'node:module'
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (Object.hasOwn(SHIMS, specifier)) return { url: 'shim:' + specifier, shortCircuit: true, format: 'module' }
    if (specifier === '/desktop/plugin.js') return nextResolve(process.env.FC_PLUGIN_URL, context)
    return nextResolve(specifier, context)
  },
  load: (url, context, nextLoad) => url.startsWith('shim:') ? { format: 'module', source: SHIMS[url.slice(5)], shortCircuit: true } : nextLoad(url, context)
})
globalThis.window = globalThis
globalThis.document = { createTextNode: t => ({ t }), createElement: () => ({ remove() {} }), head: { appendChild() {} } }
const React = await import('react')
const out = { exports: Object.keys(React).sort(), defaultKeys: Object.keys(React.default).sort() }
try {
  const plugin = await import(process.env.FC_PLUGIN_URL)
  out.plugin = { ok: typeof plugin.default?.register === 'function' || typeof plugin.register === 'function' }; out.id = plugin.default?.id ?? null
} catch (e) { out.plugin = { ok: false, error: String(e) } }
// useMemo caching across real shim re-renders (per-slot, Object.is deps).
let runs = 0; const deps = { a: 1, b: NaN }, counts = []
function Probe() { React.useMemo(() => { runs++; return {} }, [deps.a, deps.b]); return '' }
React.__mount({ replaceChildren() {} }, () => ({ type: Probe, props: {}, key: null })); counts.push(runs)
React.__rerender(); counts.push(runs); deps.a = 2; React.__rerender(); counts.push(runs); React.__rerender(); counts.push(runs); out.memoRuns = counts
// The `?theme=` switch every harness page runs in <head>, against composed query strings.
out.themes = JSON.parse(process.env.FC_SEARCHES).map(search => { const location = { search }, document = { documentElement: { dataset: {} } }; eval(process.env.FC_THEME_JS); return document.documentElement.dataset.theme ?? null })
// The capture harness /v2 fixtures, bootPlugin's REST log (`window.__fcRestLog`) and the sidebar's `?status=` / `?v2=` faults (`railFault`).
const mock = await import('mock-data')
out.v2 = Object.fromEntries([...Object.entries(mock.V2_SCHEMAS).map(([path, model]) => [path, [model, mock.v2Fixture(path)]]), ...mock.laneSceneFixtures(), ...mock.verifySceneFixtures(), ...mock.interventionSceneFixtures(), ...mock.cardsSceneFixtures(), ...mock.retrySceneFixtures(), ...mock.insightsSceneFixtures(), ['status=legacy /status', ['StatusResponse', mock.RAIL_LEGACY_STATUS]]])
const { ctx } = await mock.bootPlugin(() => 'scene')
out.restLog = [await ctx.rest('/repos/acme/harness/audit', { method: 'POST', body: {} }), await ctx.rest('/v2/refresh', { method: 'POST', body: {} }), window.__fcRestLog.map(({ at, ...r }) => [typeof at, r]), window.__harnessRequests === window.__fcRestLog]
const settled = (p) => Promise.race([p.then(() => 'ok', e => `err ${e.status}`), new Promise(r => setTimeout(() => r('pending'), 20))]), paths = ['/status', '/v2/workstreams?scope=session', '/v2/inbox', '/v2/workstreams/ws1', '/v2/meta/taxonomy']
out.faults = { legacy: mock.RAIL_LEGACY_STATUS.capabilities.filter(c => c === 'v2_workstreams' || c === 'v2_inbox') }; for (const m of ['pending/', 'legacy/', 'error/', '/missing', '/error']) { globalThis.__fcRestFault = mock.railFault(...m.split('/')); out.faults[m] = (await Promise.all(paths.map(p => settled(ctx.rest(p))))).join('|') }; out.faults.logged = window.__fcRestLog.length
process.stdout.write(JSON.stringify(out))
"""


def _capture_module(name: str):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "tools" / "capture_readme_media.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@functools.cache
def _shim_probe() -> dict:
    """Import the committed bundle under the README capture harness shims (once per run)."""
    mod = _capture_module("capture_readme_media")
    shims = {"react": mod.REACT_SHIM_JS, "react/jsx-runtime": mod.JSX_RUNTIME_SHIM_JS, "@hermes/plugin-sdk": mod.PLUGIN_SDK_SHIM_JS, "mock-data": mod.SHARED_MOCK_DATA_JS}
    env = {"PATH": os.environ.get("PATH", ""), "FC_PLUGIN_URL": PLUGIN_JS.as_uri(), "FC_SEARCHES": json.dumps(THEME_SEARCHES), "FC_THEME_JS": mod.THEME_BOOT_JS}
    # The shims go in on stdin (`const SHIMS`): one environment string is capped at 128 KiB and the mock data outgrew it.
    proc = subprocess.run(["node", "--input-type=module"], input=f"const SHIMS = {json.dumps(shims)}\n{CAPTURE_SHIM_SCRIPT}", capture_output=True, text=True, timeout=60, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"capture shim probe failed ({proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(_HAS_NODE, "node is required for desktop plugin checks")
class TestDesktopBundle(unittest.TestCase):
    def test_node_check_syntax(self):
        proc = subprocess.run(["node", "--check", str(PLUGIN_JS)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_desktop_sdk_surface_lint_clean(self):
        from hermes_cli.plugin_validate_desktop import desktop_review_findings, desktop_surface_findings

        source = PLUGIN_JS.read_text(encoding="utf-8")
        self.assertEqual(desktop_surface_findings(source), [])
        self.assertEqual(desktop_review_findings(source), [])
        for banned in ("window.hermesDesktop", "data-slot", "data-tour", "data-sidebar", "data-testid", "querySelector"):
            self.assertNotIn(banned, source)
        # Zero-build ESM: only host-provided modules, styled with host theme tokens (no colour literals).
        imports = _IMPORT_RE.findall(source)
        self.assertTrue(imports, "expected the bundle's static imports")
        self.assertLessEqual(set(imports), {"@hermes/plugin-sdk", "react", "react/jsx-runtime"})
        styles = _STYLES_OPEN_RE.search(source)
        self.assertIsNotNone(styles, "desktop/plugin.js has no STYLES template literal")
        assert styles is not None
        self.assertIsNone(_COLOR_LITERAL_RE.search(source[styles.end() : source.index("`", styles.end())]))

    def test_bundle_speaks_canonical_change_routes_and_never_synthesizes_forge_urls(self):
        source = PLUGIN_JS.read_text(encoding="utf-8")
        for route in ("/v2/inbox", "/v2/events"):
            self.assertIn(f'"{route}"', source)
        # Change / issue / repository links come only from forge-provided `url` DTOs: no hardcoded host.
        self.assertNotIn("github.com", source)
        for retired in ("pr_gate", "merge_pr", "publish_pr", "close_pr", "restack_pr"):
            self.assertNotIn(f"/{retired.replace('_', '-')}", source)
            self.assertNotIn(f"factonio_{retired}", source)
            # Historical `trail.db` codes are read-only: a quoted code appears only in the routine-tick set or a
            # read-side `decision === ...` comparison (display titles use bare object keys), never as a written value.
            for line in source.splitlines():
                if re.search(rf"[\"']{retired}[\"']", line):
                    self.assertRegex(line, rf"ROUTINE_DECISIONS = new Set\(|decision === \"{retired}\"", line)

    def test_bundle_never_offers_banned_override_wording(self):
        source = PLUGIN_JS.read_text(encoding="utf-8")
        for banned in ("Override check", "Accept failure", "Force merge", "Countersign rejection"):
            self.assertNotIn(banned, source)

    def test_plugin_id_matches_manifest_and_schema_intact(self):
        manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "factonio")
        self.assertEqual(_shim_probe()["id"], manifest["name"])
        schema = manifest.get("config_schema")
        self.assertIsInstance(schema, dict)
        self.assertLessEqual({"repos_root", "max_concurrent_workers", "default_merge_policy", "default_max_retries", "watchdog_interval_minutes", "stale_heartbeat_minutes", "blocked_reminder_minutes", "repos"}, set(schema))


class TestCaptureStaticTargets(unittest.TestCase):
    """`_capture_static` maps each README target to its harness page, viewport and output file."""

    def _run(self, targets, qa_dir=None):
        mod = _capture_module("capture_readme_media_static")
        calls = []
        mod.capture_url = lambda chrome, url, dest, width, height, scale=1: (dest.write_bytes(b"png"), calls.append((url, dest.name, width, height, scale)))
        mod.qa_overflow = lambda chrome, pages, base: {name: "" for name, *_ in pages}
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            mod._capture_static("chrome", "http://h", Path(tmp), targets, qa_dir and Path(tmp))
            return calls

    def test_static_targets_capture_their_own_page_and_viewport(self):
        self.assertEqual(self._run(["dashboard", "settings", "sidebar"]), [("http://h/__harness/dashboard.html", "dashboard.png", 1440, 1160, 2),
                         ("http://h/__harness/sidebar.html", "sidebar.png", 1100, 1760, 2), ("http://h/__harness/settings.html", "settings.png", 980, 1660, 2), ("http://h/__harness/dashboard.html?tab=insights", "insights.png", 1440, 1160, 2)])

    def test_sidebar_and_workflow_scenes_render_the_v2_rail_without_v1_card_fixtures(self):
        mod = _capture_module("capture_readme_media_rail")
        self.assertIn("regs['your-turn'].data.render", mod.SIDEBAR_HTML)
        for scene in (mod.SIDEBAR_HTML, mod.WORKFLOW_DEMO_HTML, mod.SHARED_MOCK_DATA_JS):
            self.assertIn("__fcV2Scene", scene)
            self.assertNotIn("/cards", scene)

    def test_unrequested_targets_are_skipped_and_qa_dir_adds_architecture_preview(self):
        self.assertEqual(self._run(["repo-editor"]), [])
        self.assertEqual([c[:2] for c in self._run(["settings"], qa_dir=True)], [("http://h/__harness/settings.html", "settings.png"),
                         ("http://h/__harness/settings.html?theme=light", "settings-light.png"), ("http://h/docs/images/architecture.svg", "architecture.png")])

    def test_qa_dir_adds_narrow_wide_and_archive_strip_sidebar_variants_only_when_requested(self):
        self.assertEqual([c[1] for c in self._run(["sidebar"])], ["sidebar.png"])
        calls = self._run(["sidebar"], qa_dir=True)
        self.assertEqual([c[1] for c in calls], ["sidebar.png", "sidebar-260.png", "sidebar-280.png", "sidebar-480.png", "sidebar-560.png",
            "sidebar-260-archive.png", "sidebar-280-archive.png", "sidebar-320-archive.png", "sidebar-480-archive.png", "sidebar-560-archive.png", "sidebar-320-calm.png",
            "sidebar-560-calm.png", "sidebar-320-blocking.png", "sidebar-560-blocking.png", "sidebar-320-calm-light.png", "sidebar-320-blocking-light.png", *(f"sidebar-320-verify-{n}.png" for n in ("pending", "running", "pass", "disagreement", "failure", "missing", "plain", "fastpath")), "sidebar-260-verify-pending.png", "sidebar-560-verify-pending.png", "sidebar-320-verify-pending-light.png", "architecture.png", *(f"sidebar-{w}-{n}.png" for n in IV_SHOTS for w in (320, 260))])
        dash = self._run(["dashboard"], qa_dir=True)
        self.assertEqual([c[1] for c in dash], ["dashboard.png", "insights.png", "dashboard-calm.png", "dashboard-blocking.png", "dashboard-blocking-light.png", "dashboard-ledger-ready-light.png", "architecture.png", *(f"dashboard-{n}.png" for n in IV_SHOTS), *(f"dashboard-missing-{n}.png" for n in ("invalid", "schema", "withheld", "older")), "dashboard-insights.png", "dashboard-insights-390-light.png", *(f"dashboard-insights-{n}.png" for n in ("legacy", "loading", "empty", "calls-unavailable", "error", "refresh-error"))])
        self.assertIn(("http://h/__harness/sidebar.html?pane=260&scene=recovery&check=present", "sidebar-260-recovery-present.png", 1040, 2400, 2), calls)
        self.assertIn(("http://h/__harness/dashboard.html?tab=ledger&draft=ready&theme=light", "dashboard-ledger-ready-light.png", 1440, 1160, 2), dash)
        self.assertIn(("http://h/__harness/sidebar.html?pane=320&scene=calm&popover=1&theme=light", "sidebar-320-calm-light.png", 1100, 1560, 2), calls)
        self.assertIn(("http://h/__harness/sidebar.html?pane=280", "sidebar-280.png", 1060, 1560, 2), calls)
        self.assertIn(("http://h/__harness/sidebar.html?pane=560", "sidebar-560.png", 1340, 1560, 2), calls)
        self.assertIn(("http://h/__harness/sidebar.html?pane=260&archive=1", "sidebar-260-archive.png", 1040, 1560, 2), calls)

    def test_intervention_scenes_render_their_cards_with_an_empty_qa_overflow_in_chromium(self):
        mod, pages = _capture_module("capture_readme_media_qa"), [f"{t}-{w}{n}.png" for n in IV_SHOTS for t, w in (("sidebar", "320-"), ("sidebar", "260-"), ("dashboard", ""))]
        try:  # `None`: a page set no `data-qa-overflow` (it rendered no intervention card)
            found = mod.qa_overflow(mod.find_chrome(), [v for t in ("sidebar", "dashboard") for v in mod.INTERVENTION_QA[t]])
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc)) from exc
        self.assertEqual(found, dict.fromkeys([*found, *pages], ""))

    def test_theme_light_overrides_the_dark_default_tokens_on_every_page_and_settings_show_plugin_yaml_defaults(self):
        mod = _capture_module("capture_readme_media_theme")
        dark, rest = mod.DESKTOP_SHELL_CSS.split("}", 1)
        light = rest.split(':root[data-theme="light"] {', 1)[1].split("}", 1)[0]
        self.assertEqual({k.strip(): v.strip() for k, _, v in (d.partition(":") for d in light.split(";") if d.strip())}, LIGHT_TOKENS)
        self.assertIn("color-scheme: dark;\n  --ui-base: #e6edf3;", dark)
        self.assertIn(f"<script>{mod.THEME_BOOT_JS}</script>", mod.BOOT_SNIPPET)
        self.assertEqual([p for p in ("sidebar", "dashboard", "settings") if mod.BOOT_SNIPPET not in mod.VIRTUAL_ROUTES[f"/__harness/{p}.html"][1]], [])
        schema = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))["config_schema"]
        keys = ("repos_root", "max_concurrent_workers", "default_merge_policy", "default_merge_method", "default_publish_policy", "default_max_retries", "design_provider", "design_approval")
        rows = re.findall(r'<div class="hd-kv"><span>([^<]+)</span><code>([^<]+)</code></div>', mod.SETTINGS_HTML)
        self.assertEqual(rows, [(schema[k]["label"], str(schema[k]["default"])) for k in keys])
        self.assertLessEqual({("Default merge policy", "ask"), ("Design provider", "hermes")}, set(rows))


@unittest.skipUnless(_HAS_NODE, "node is required for desktop plugin checks")
class TestCaptureHarnessReactShim(unittest.TestCase):
    """The README capture harness must serve every React export desktop/plugin.js imports."""

    def test_shim_exports_every_react_import_of_plugin(self):
        named = set()
        for clause in re.findall(r"^import\s*\{([^}]*)\}\s*from\s*['\"]react['\"]", PLUGIN_JS.read_text(), re.M):
            named.update(part.split(" as ")[0].strip() for part in clause.split(",") if part.strip())
        self.assertIn("useMemo", named)
        self.assertLessEqual(named, set(_shim_probe()["exports"]))
        self.assertLessEqual(named, set(_shim_probe()["defaultKeys"]))

    def test_plugin_imports_cleanly_against_capture_shims(self):
        self.assertEqual(_shim_probe()["plugin"], {"ok": True})

    def test_shim_use_memo_caches_until_deps_change(self):
        self.assertEqual(_shim_probe()["memoRuns"], [1, 1, 2, 2])

    def test_theme_light_param_composes_with_every_other_harness_param(self):
        self.assertEqual(_shim_probe()["themes"], ["light", "light", "light", None, None, None])

    def test_v2_fixtures_match_the_wire_schemas_and_boot_logs_every_rest_call(self):
        from dashboard import schemas

        for path, (model, payload) in _shim_probe()["v2"].items():
            with self.subTest(path=path):
                getattr(schemas, model).model_validate(payload)
                merged = [u["merge_gate"] for u in payload["units"] if u["state"] == "merged"] if model == "WorkstreamDetailResponse" else []
                self.assertEqual([(g["state"], g["stale"]) for g in merged], [("pass", False)] * len(merged))  # settled, as merge_gate_view serves it
        self.assertTrue(any(u["state"] == "merged" for m, p in _shim_probe()["v2"].values() if m == "WorkstreamDetailResponse" for u in p["units"]))
        log = [["number", {"method": "POST", "path": "/repos/acme/harness/audit", "body": {}}], ["number", {"method": "POST", "path": "/v2/refresh", "body": {}}]]
        self.assertEqual(_shim_probe()["restLog"], ["scene", {"summaries_kicked": True, "gate_refresh_kicked": False}, log, True])
        lanes = {p.split(" ")[0]: (v[1]["summary"]["need_you_count"], v[1]["summary"]["maintenance_count"]) for p, v in _shim_probe()["v2"].items() if p.endswith(" /v2/inbox?scope=global")}
        self.assertEqual(lanes, {"calm/sidebar": (0, 5), "calm/dashboard": (0, 5), "blocking/sidebar": (4, 5), "blocking/dashboard": (4, 5), "iv-decision/not_checked": (3, 0), "iv-recovery/not_checked": (1, 0), "iv-recovery/present": (1, 0), "iv-recovery/unavailable": (1, 0), "iv-recovery-cleared/not_checked": (1, 0), "iv-long/not_checked": (1, 0), "iv-missing/not_checked": (5, 0)})
        self.assertEqual(_shim_probe()["faults"], {"pending/": "pending|ok|ok|ok|ok", "legacy/": "ok|ok|ok|ok|ok", "error/": "err 500|ok|ok|ok|ok", "/missing": "ok|err 404|err 404|ok|ok", "/error": "ok|err 500|err 500|ok|ok", "logged": 27, "legacy": []})


if __name__ == "__main__":
    unittest.main()
