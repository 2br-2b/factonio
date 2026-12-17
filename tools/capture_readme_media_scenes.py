"""README capture harness scenes: the dashboard, sidebar, settings, workflow-demo and repo-editor-demo HTML
pages that boot the real `desktop/plugin.js` (`tools/capture_readme_media.py`).
"""

from __future__ import annotations

from capture_readme_media_shims import BOOT_SNIPPET, DESKTOP_SHELL_CSS


# ---------------------------------------------------------------------------
# Scene 1: Dashboard screenshot (/factonio)
# ---------------------------------------------------------------------------

DASHBOARD_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Factonio Dashboard</title>
  <style>{DESKTOP_SHELL_CSS}</style>
  {BOOT_SNIPPET}
</head>
<body>
  <div class="hd-frame">
    <div class="hd-titlebar">
      <div class="hd-dots"><span></span><span></span><span></span></div>
      <span>Hermes Desktop</span>
      <span class="hd-crumb-sep">/</span>
      <span class="hd-crumb">Factonio</span>
      <span class="hd-profile-pill">worker: factonio · cross-model verify</span>
    </div>
    <div class="hd-main">
      <aside class="hd-nav">
        <div class="hd-nav-sec">Workspace</div>
        <div class="hd-nav-item">Chat</div>
        <div class="hd-nav-item">Kanban</div>
        <div class="hd-nav-item">Sessions</div>
        <div class="hd-nav-sec">Plugins</div>
        <div class="hd-nav-item active">Factonio</div>
        <div class="hd-nav-sec">System</div>
        <div class="hd-nav-item">Capabilities</div>
        <div class="hd-nav-item">Settings</div>
      </aside>
      <main class="hd-content" id="page-mount"></main>
    </div>
    <div class="hd-statusbar">
      <div class="hd-statusbar-left">
        <span>omnim-ai/factonio</span>
        <span>branch: main</span>
      </div>
      <div class="hd-statusbar-right" id="pill-mount"></div>
    </div>
  </div>
  <script type="module">
    import {{ __mount }} from 'react';
    import {{ bootPlugin, insightsScene, interventionScene, laneScene, qaOverflow, V2_DRAFT_STATES, v2DraftScene }} from '/__harness/mock-data.js';

    window.__fcMock = {{ sessionId: 'sess_dash', visible: true, __version: 1 }};
    // QA-only: `?scene=calm|blocking` serves inbox lanes (calm: five maintenance items, nothing blocking; blocking: the
    // blockers, then the same five); calm lands on the Work list with nothing selected.
    // `?scene=decision|recovery|recovery-cleared|long|missing` serves intervention cards and lands on the Work tab with
    // the first one selected (`interventionScene`; `&check=present|unavailable` on `recovery`, `&tab=work&item=<id>`).
    const qs = new URLSearchParams(location.search);
    const cards = interventionScene(qs.get('scene'), 'dashboard', qs.get('check') ?? undefined);
    // `?tab=insights&scene=insights-legacy|loading|empty|calls-unavailable|error|refresh-error`: Insights from an older backend,
    // a pending, empty, call-less or failing (retryable) performance answer, or a live refresh that fails over loaded plots
    // (`insightsScene`). Requests: `window.__harnessRequests`.
    const lanes = cards?.answer ?? laneScene(qs.get('scene'), 'dashboard') ?? insightsScene(qs.get('scene'));
    if (lanes) window.__fcV2Scene = lanes;
    // QA-only: `?tab=ledger&draft=ready|partial|unconfigured` opens `Add evidence` on the first flagged row and
    // drafts it (`ready` with a model, `partial` the model timed out, `unconfigured` no evidence model).
    const draftState = new URLSearchParams(location.search).get('draft');
    const drafting = V2_DRAFT_STATES.includes(draftState);
    if (drafting) {{
      const scene = v2DraftScene(draftState);
      window.__fcV2Scene = (route, query) => scene(route) ?? (lanes ? lanes(route, query) : undefined);
    }}

    const {{ regs }} = await bootPlugin((path, opts) => {{
      if (path.startsWith('/repos/') && path.endsWith('/harness/audit')) return {{
        ok: true, severity: 'stale', drifted: true, mode: 'advisory', present: true, head_commit: '9c4e1a27d3',
        drift_classification: {{ classification: 'doc_drift' }},
        uncovered_changed_files: ['desktop/plugin.js', 'tools/capture_readme_media.py'],
        stale_invariants: [{{ name: 'readme-media', changed_files: ['docs/images/dashboard.png'] }}],
        gate_loosening: {{ loosened: false, findings: [] }}, manifest_errors: [],
        recommendations: ['Run `hermes factonio harness sync` to refresh the feature map.'],
      }};
      return {{}};
    }});

    // dashboard.png is the Work tab with PR #352 open in the Inspector beside the list, unless the URL names a tab
    // (`?tab=work&item=` is inbox.png: the selected gate). The status-bar Beacon reads GET /status.attention.
    if (!qs.has('tab')) history.replaceState(null, '', location.pathname + (cards || qs.get('scene') === 'calm' ? '?tab=work' : '?tab=work&ws=omnim-ai-factonio-ui-v2-w2-thin-desktop-ui&unit=pr%3A352'));
    if (drafting && !new URLSearchParams(location.search).has('preset')) history.replaceState(null, '', `${{location.pathname}}${{location.search}}&preset=flagged`);
    __mount(document.getElementById('page-mount'), () => regs.page.render());
    __mount(document.getElementById('pill-mount'), () => regs['status-pill'].render());
    await new Promise(r => setTimeout(r, 80));
    if (drafting) {{
      document.querySelector('[data-action="add-evidence"]')?.click();
      await new Promise(r => setTimeout(r, 40));
      document.querySelector('[data-action="draft-evidence"]')?.click();
      await new Promise(r => setTimeout(r, 80));
    }}
    // Controls clipped by the Work columns, a horizontally scrolling column and clipped card text land in data-qa-overflow
    // (no card rendered: `fc2-iv:missing`); `?qa=1` measures every card disclosure open.
    if (cards) {{
      const settle = () => new Promise(r => setTimeout(r, 80));
      await settle();
      const found = await qaOverflow(['.fc2-work-list', '.fc2-work-detail'], settle, qs.get('qa') === '1');
      if (!document.querySelector('.fc2-work-detail .fc2-iv')) found.push('fc2-iv:missing');
      document.body.dataset.qaOverflow = found.join(',');
    }} else if (qs.get('tab') === 'insights') {{
      // `refresh-error`: ready once the failed refresh's note shows over the loaded plots (at most 5 s).
      for (let i = 0; qs.get('scene') === 'insights-refresh-error' && i < 50 && !document.querySelector('.fc2-ins .fc2-content > .fc2-note'); i++) {{
        await new Promise(r => setTimeout(r, 100));
      }}
      // Insights: controls clipped by the view and a horizontally scrolling view or page (`fc2-ins:missing`: not rendered).
      const found = await qaOverflow(['.fc2-ins'], () => new Promise(r => setTimeout(r, 80)));
      if (!document.querySelector('.fc2-ins')) found.push('fc2-ins:missing');
      if (document.documentElement.scrollWidth > document.documentElement.clientWidth + 1) found.push('page:scroll-x');
      document.body.dataset.qaOverflow = found.join(',');
    }}
    window.__ready = true;
  </script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Scene 2: Sidebar screenshot (Chat + docked Factonio right-sidebar tab)
# ---------------------------------------------------------------------------

SIDEBAR_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Factonio Right Sidebar</title>
  <style>{DESKTOP_SHELL_CSS}
    .hd-yt {{ max-width: 560px; }}
  </style>
  {BOOT_SNIPPET}
</head>
<body>
  <div class="hd-frame">
    <div class="hd-titlebar">
      <div class="hd-dots"><span></span><span></span><span></span></div>
      <span>Hermes Desktop</span>
      <span class="hd-crumb-sep">/</span>
      <span class="hd-crumb">omnim-ai/factonio</span>
      <span class="hd-profile-pill">Factonio Orchestrator</span>
    </div>
    <div class="hd-main">
      <div class="hd-chat">
        <div class="hd-msg">
          <div class="hd-msg-user">
            Ship UI-v2 Wave 2: a thin desktop client of the /v2 projections, with a sidebar I can act from.
          </div>
        </div>
        <div class="hd-msg">
          <div class="hd-msg-role">Hermes · factonio:orchestrator</div>
          <div class="hd-msg-bot">
            <div class="hd-tool-chip"><span class="dot"></span>factonio_start · repo=omnim-ai/factonio · 4 units</div>
            <div>Definition and the approved design are shared by every unit. <strong>PR #352</strong> passed every gate and waits for you to land it; two more units are building.</div>
            <div class="hd-tool-chip"><span class="dot run"></span>PR #354 · AI Verification running · PR #355 · Build running</div>
            <div>A design and a worker's question also wait on you. Land, approve or draft your answer in the Factonio sidebar without leaving this chat; the Beacon below counts what needs you in every chat.</div>
            <div class="hd-yt" id="yt-mount"></div>
          </div>
        </div>
      </div>
      <aside class="hd-right-pane">
        <div class="hd-tabs">
          <div class="hd-tab">Files</div>
          <div class="hd-tab active">Factonio</div>
        </div>
        <div class="hd-pane-mount" id="pane-mount"></div>
      </aside>
    </div>
    <div class="hd-statusbar">
      <div class="hd-statusbar-left">
        <span>omnim-ai/factonio</span>
        <span>model: anthropic/claude-sonnet-5-5</span>
      </div>
      <div class="hd-statusbar-right" id="pill-mount"></div>
    </div>
  </div>
  <script type="module">
    import {{ __mount }} from 'react';
    import {{ bootPlugin, cardsScene, interventionScene, laneScene, markDoneScene, qaOverflow, railFault, retryScene, verifyScene, RAIL_GLOBAL_INBOX, RAIL_ITEMS_OPEN, RAIL_OPEN, RAIL_SESSION, RAIL_STATUS, RAIL_TAXONOMY }} from '/__harness/mock-data.js';

    // Global reads of this scene: 4 need you across chats (3 here), with the real inbox-kind labels.
    window.__fcV2Scene = (route, query) => {{
      if (route === '/status') return RAIL_STATUS;
      if (route === '/v2/meta/taxonomy') return RAIL_TAXONOMY;
      if (route === '/v2/inbox' && !query.includes('scope=session')) return RAIL_GLOBAL_INBOX;
      return undefined;
    }};
    // QA-only: `?pane=260|280|480|560` render narrow and wide panes (the registered default is 320px); `?archive=1` opens the first workstream's Archive confirmation; `?popover=1` opens the
    // Beacon; `?idle=1` focuses no session over an empty store (the idle watermark); `?session=none` focuses no chat;
    // `?scene=calm|blocking` serves inbox lanes (calm: five maintenance items and nothing blocking, so no warn tone and
    // no hold control; blocking: the blockers, one hold control in the sidebar, then the same five);
    // `?scene=verify-<name>` serves one Workstream whose Unit opens on its verification state (`verifyScene`);
    // `?scene=cards` serves the Workstream and Unit card states the default sidebar never shows together (`cardsScene`);
    // `?scene=retry-1`…`retry-7` serve the approved retry / rerun / Specialist reviews cases, `retry-all` all seven and
    // `retry-fallback` Cases 1, 3 and 6 as an older backend serves them, `retry-reruns` Case 1 with Behavior Check run
    // three times (`retryScene`);
    // `?scene=decision|recovery|recovery-cleared|long|missing` serves intervention cards, opened in the stack
    // (`interventionScene`; `&check=present|unavailable` on `recovery`);
    // `?scene=mark-done` advertises `workstream_done`: the workstream menu offers `Mark Done`, whose POST succeeds, or
    // with `&refuse=1` is refused inline (`markDoneScene`);
    // `?status=pending|legacy|error` and `?v2=missing|error` fail the `/status` and rail list reads (`railFault`).
    const qs = new URLSearchParams(location.search);
    window.__fcRestFault = railFault(qs.get('status'), qs.get('v2'));
    const verify = verifyScene(qs.get('scene'));
    const cards = interventionScene(qs.get('scene'), 'sidebar', qs.get('check') ?? undefined);
    const markDone = markDoneScene(qs.get('scene'), qs.get('refuse') === '1');
    const qaCards = cardsScene(qs.get('scene')) ?? retryScene(qs.get('scene'));
    const lanes = verify?.answer ?? cards?.answer ?? markDone?.answer ?? qaCards?.answer ?? laneScene(qs.get('scene'), 'sidebar');
    if (lanes) {{
      const base = window.__fcV2Scene;
      window.__fcV2Scene = (route, query) => lanes(route, query) ?? base(route, query);
    }}
    const idle = qs.get('idle') === '1';
    const unfocused = idle || qs.get('session') === 'none';
    if (idle) window.__fcV2Scene = (route) => route === '/v2/workstreams' ? {{ scope: 'global', workstreams: [], next_cursor: null, has_more: false, total_count: 0,
      counts: {{ needs_you: 0, attention: 0, in_progress: 0, waiting: 0, done: 0 }} }} : undefined;
    window.__fcMock = {{ sessionId: unfocused ? null : RAIL_SESSION, visible: true, __version: 1 }};
    const {{ regs }} = await bootPlugin((path) => {{
      if (path.startsWith('/workstreams/') && path.endsWith('/archive')) return {{ ok: true, archived: true, archived_count: 0 }};
      return markDone?.rest(path) ?? {{}};
    }}, verify?.stored ?? cards?.stored ?? qaCards?.stored ?? {{ 'rail.disclosure': RAIL_OPEN, 'rail.items': RAIL_ITEMS_OPEN }});

    const paneW = Number(qs.get('pane'));
    if ([260, 280, 320, 344, 480, 560].includes(paneW)) document.documentElement.style.setProperty('--hd-pane-w', `${{paneW}}px`);
    __mount(document.getElementById('pane-mount'), () => regs.pane.render());
    __mount(document.getElementById('pill-mount'), () => regs['status-pill'].render());
    const yt = {{ do: 'Rotate the staging signing key', where: 'terminal', cmd: 'vault rotate --env staging' }};
    __mount(document.getElementById('yt-mount'), () => regs['your-turn'].data.render({{ attrs: yt, sessionId: RAIL_SESSION }}));
    const settle = (ms = 60) => new Promise(r => setTimeout(r, ms));
    await settle(120);
    // A verify scene's Workstream is not Active (waiting / done): open its section so the stored Unit shows.
    if (verify) document.querySelectorAll('[data-action="toggle-ws"][aria-expanded="false"]').forEach(b => b.click());
    if (verify) await settle(120);
    // An intervention scene opens more items than the stack's fold shows: unfold it.
    if (cards?.unfold) document.querySelector('[data-action="fold-needs"][aria-expanded="false"]')?.click();
    if (cards?.unfold) await settle(120);
    if (qs.get('archive') === '1') {{
      document.querySelector('[data-action="ws-menu"]')?.click();
      await settle();
      document.querySelector('[data-action="ws-archive"]')?.click();
      await settle();
    }}
    // The first workstream's `Decisions` disclosure opens (its newest human Ledger rows).
    document.querySelector('.fc2-rws-dec .fc2-disc-btn')?.click();
    await settle();
    if (qs.get('popover') === '1') {{
      document.querySelector('.fc2-beacon')?.click();
      await settle(120);
    }}
    // Controls clipped by the pane edge, a horizontally scrolling rail and clipped card text land in data-qa-overflow
    // (an intervention scene with no card rendered: `fc2-iv:missing`); `?qa=1` measures every card disclosure open.
    const found = await qaOverflow(['.fc2-rail'], settle, qs.get('qa') === '1');
    if (cards && !document.querySelector('.fc2-rail .fc2-iv')) found.push('fc2-iv:missing');
    document.body.dataset.qaOverflow = found.join(',');
    window.__ready = true;
  </script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Rail header layout probe (QA, not a README capture): real-browser geometry of Workstream headers
# ---------------------------------------------------------------------------

RAIL_LAYOUT_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Factonio rail header layout probe</title>
  <style>{DESKTOP_SHELL_CSS}
    .hd-right-pane {{ height: 1400px; }}
  </style>
  {BOOT_SNIPPET}
</head>
<body>
  <aside class="hd-right-pane"><div class="hd-pane-mount" id="pane-mount"></div></aside>
  <pre id="qa-layout"></pre>
  <script type="module">
    import {{ __mount }} from 'react';
    import {{ bootPlugin, railInbox, railList, railUnit, railWs, RAIL_SESSION, RAIL_STATUS, RAIL_TAXONOMY }} from '/__harness/mock-data.js';

    // Running headers (short, the Code Check `0/1` case, no units, long; each with served running work) beside the
    // other statuses with the same titles; the attention header's running card shows that its tone glyph wins.
    const LONG = 'Token-bucket rate limiting for /v1/events with Retry-After headers';
    const q = (k) => railUnit(k, `Unit ${{k}}`, 'queued', ['pending', 'pending', 'pending', 'pending']);
    const m = (k) => railUnit(k, `Unit ${{k}}`, 'merged', ['pass', 'pass', 'pass', 'pass']);
    const running = {{ running_count: 1 }};
    const list = railList('session', [
      railWs('run-short', 'Rail', 'in_progress', [q('a')], running),
      railWs('run-badge', 'Fix Workstream badge', 'in_progress', [q('b')], running),
      railWs('run-nounits', 'Assisted evidence drafting', 'in_progress', [], {{ planned_units: null, ...running }}),
      railWs('run-long', LONG, 'in_progress', [m('c'), m('d'), m('e'), q('f')], running),
      railWs('wait-badge', 'Fix Workstream badge', 'waiting', [q('g')], {{ status_reason: 'Between units' }}),
      railWs('attn-long', LONG, 'attention', [q('h')], running),
      railWs('done-badge', 'Fix Workstream badge', 'done', [m('i')]),
    ]);
    window.__fcV2Scene = (route, query) => {{
      if (route === '/status') return RAIL_STATUS;
      if (route === '/v2/meta/taxonomy') return RAIL_TAXONOMY;
      if (route === '/v2/workstreams' && query.includes('scope=session')) return list;
      if (route === '/v2/inbox') return railInbox(query.includes('scope=session') ? 'session' : 'global', []);
      return undefined;
    }};
    window.__fcMock = {{ sessionId: RAIL_SESSION, visible: true, __version: 1 }};
    // The waiting header starts closed (a stored override), so each flip leaves enough open to scroll at every width.
    const {{ regs }} = await bootPlugin(() => ({{}}), {{ 'rail.filter': 'all', 'rail.disclosure': [{{ id: 'wait-badge', open: false, status_at_toggle: 'waiting' }}] }});
    __mount(document.getElementById('pane-mount'), () => regs.pane.render());
    const settle = (ms = 80) => new Promise(r => setTimeout(r, ms));
    const box = (el) => {{
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return Object.fromEntries(['left', 'top', 'right', 'bottom'].map(k => [k, Math.round(b[k] * 10) / 10]));
    }};
    const measure = (font, pane) => [...document.querySelectorAll('.fc2-rws')].map(sec => {{
      const name = sec.querySelector('.fc2-rws-name');
      const badge = sec.querySelector('.fc2-rws-meta .fc2-badge');
      const cs = getComputedStyle(name);
      return {{ font, pane, ws: sec.dataset.ws, status: sec.dataset.status,
        expanded: sec.querySelector('[data-action="toggle-ws"]').getAttribute('aria-expanded'),
        rail: box(sec.closest('.fc2-rail')), head: box(sec.querySelector('.fc2-rws-head')), name: box(name), badge: box(badge),
        count: box(sec.querySelector('.fc2-rws-count')), menu: box(sec.querySelector('[data-action="ws-menu"]')),
        spinners: [...badge.querySelectorAll('svg')].map(g => [g.dataset.glyph, g.getAttribute('aria-hidden'), g === badge.firstElementChild]),
        badgeText: badge.textContent, nameText: name.textContent, toggleText: sec.querySelector('[data-action="toggle-ws"]').textContent,
        title: name.getAttribute('title'), scrollWidth: name.scrollWidth, clientWidth: name.clientWidth,
        whiteSpace: cs.whiteSpace, textOverflow: cs.textOverflow, overflowX: cs.overflowX }};
    }});
    const flipAll = () => document.querySelectorAll('[data-action="toggle-ws"]').forEach(b => b.click());
    const rows = [];
    // `?fonts=` and `?panes=` narrow the sweep; by default the host font and Arial at 260 to 560 px.
    const qs = new URLSearchParams(location.search);
    const fonts = (qs.get('fonts') ?? 'host,Arial').split(',');
    const panes = (qs.get('panes') ?? '260,280,320,344,480,560').split(',').map(Number);
    await settle(150);
    for (const font of fonts) {{
      if (font === 'host') document.documentElement.style.removeProperty('--dt-font-sans');
      else document.documentElement.style.setProperty('--dt-font-sans', `${{font}}, sans-serif`);
      for (const pane of panes) {{
        document.documentElement.style.setProperty('--hd-pane-w', `${{pane}}px`);
        await settle();
        rows.push(...measure(font, pane));
        flipAll();
        await settle();
        rows.push(...measure(font, pane));
        flipAll();
        await settle();
      }}
    }}
    document.getElementById('qa-layout').textContent = JSON.stringify(rows);
    window.__ready = true;
  </script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Scene 3: Settings -> Plugins -> Factonio screenshot
# ---------------------------------------------------------------------------

SETTINGS_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Settings -> Plugins -> Factonio</title>
  <style>{DESKTOP_SHELL_CSS}</style>
  {BOOT_SNIPPET}
</head>
<body>
  <div class="hd-frame">
    <div class="hd-titlebar">
      <div class="hd-dots"><span></span><span></span><span></span></div>
      <span>Settings</span>
      <span class="hd-crumb-sep">/</span>
      <span>Plugins</span>
      <span class="hd-crumb-sep">/</span>
      <span class="hd-crumb">Factonio</span>
    </div>
    <div class="hd-main">
      <aside class="hd-nav">
        <div class="hd-nav-sec">Settings</div>
        <div class="hd-nav-item">General</div>
        <div class="hd-nav-item">Model</div>
        <div class="hd-nav-item">Appearance</div>
        <div class="hd-nav-sec">Plugins</div>
        <div class="hd-nav-item active">Factonio</div>
      </aside>
      <main class="hd-content" style="overflow:auto;">
        <div class="hd-settings-wrap">
          <h1 class="hd-settings-h1">Factonio</h1>
          <p class="hd-settings-sub">Pure-Hermes, phase-based software factory plugin for any GitHub, GitLab or local Git repository.</p>
          <div id="settings-mount"></div>
          <div class="hd-agent-settings">
            <h3>Agent settings</h3>
            <div class="hd-kv-grid">
              <div class="hd-kv"><span>Repositories directory</span><code>~/dev</code></div>
              <div class="hd-kv"><span>Max concurrent workers</span><code>4</code></div>
              <div class="hd-kv"><span>Default merge policy</span><code>ask</code></div>
              <div class="hd-kv"><span>Default merge method</span><code>squash</code></div>
              <div class="hd-kv"><span>Default publish policy</span><code>ask</code></div>
              <div class="hd-kv"><span>Default max retries</span><code>3</code></div>
              <div class="hd-kv"><span>Design provider</span><code>hermes</code></div>
              <div class="hd-kv"><span>Design approval</span><code>ask</code></div>
            </div>
          </div>
        </div>
      </main>
    </div>
  </div>
  <script type="module">
    import {{ __mount }} from 'react';
    import {{ bootPlugin }} from '/__harness/mock-data.js';

    window.__fcMock = {{ sessionId: 'sess_set', visible: true, __version: 1 }};
    // The page renders Factory policy & Doctor (GET /v2/policy) above the host's Agent settings.
    const {{ settingsPage }} = await bootPlugin(() => ({{}}));

    __mount(document.getElementById('settings-mount'), () => settingsPage.render());
    window.__ready = true;
  </script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Scene 4: Animated Workflow Demo (driven step-by-step via window.__demo.setStep)
# ---------------------------------------------------------------------------

WORKFLOW_DEMO_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Factonio End-to-End Workflow Demo</title>
  <style>{DESKTOP_SHELL_CSS}</style>
  {BOOT_SNIPPET}
</head>
<body>
  <div class="hd-frame">
    <div class="hd-titlebar">
      <div class="hd-dots"><span></span><span></span><span></span></div>
      <span>Hermes Desktop</span>
      <span class="hd-crumb-sep">/</span>
      <span class="hd-crumb">acme/payments-api</span>
      <span class="hd-profile-pill">Factonio Software Factory</span>
    </div>
    <div class="hd-main">
      <div class="hd-chat" id="chat-area"></div>
      <aside class="hd-right-pane">
        <div class="hd-tabs">
          <div class="hd-tab">Files</div>
          <div class="hd-tab active">Factonio</div>
        </div>
        <div class="hd-pane-mount" id="pane-mount"></div>
      </aside>
    </div>
    <div class="hd-statusbar">
      <div class="hd-statusbar-left">
        <span>acme/payments-api</span>
        <span>cross-model: claude-sonnet-5-5 → gpt-6.1 + gemini-4-pro</span>
      </div>
      <div class="hd-statusbar-right" id="pill-mount"></div>
    </div>
  </div>
  <script type="module">
    import {{ __mount, __rerender }} from 'react';
    import {{ bootPlugin, railCard, railCi, railDesignActions, railDetail, railGate, railInbox, railItem, railList, railOpened, railRound, railUnit, railWs, v2Action, RAIL_MECH_PASS, RAIL_TAXONOMY }} from '/__harness/mock-data.js';

    const SESSION = 'sess_demo';
    const WS = 'acme-payments-api-rate-limit-i42';
    const REPO = 'acme-payments-api';
    const TITLE = 'Token-bucket rate limiting for /v1/events';
    const P = 'pass', W = 'pending', R = 'running';
    const HEAD = 'f8b30d9a41c27e5b6d0f3a9c8e7b1d2f4a6c5e90';
    const CHANGE = {{ forge: 'github', change_id: 42, url: 'https://github.com/acme/payments-api/pull/42', head_sha: HEAD, state: 'open' }};
    const UNIT = 'Token-bucket middleware & UI quota badge';
    // Served framing cards (Define, then Design) and per-step detail of PR #42: its rounds, checks and Merge Gate.
    const DEFINE_RUN = railCard('t_def42', 'define', 'running', 'claude-opus-5-5', {{ title: 'spec.md', active_seconds: 95, agoSecs: 132 }});
    const DEFINE_DONE = {{ ...DEFINE_RUN, status: 'done', active_seconds: 412, anchor_epoch_ms: null }};
    const DESIGN_DONE = railCard('t_des42', 'design', 'done', 'claude-sonnet-5-5', {{ title: 'Previews', active_seconds: 1260 }});
    /** The served `framing_active` of a running framing card. */
    const activeOf = (c) => ({{ phase: c.phase, label: c.phase === 'define' ? 'Define' : 'Design', vendor: c.vendor, model_short: c.model_short,
      active_seconds: c.active_seconds, anchor_epoch_ms: c.anchor_epoch_ms }});
    const build1 = (status, o = {{}}) => railCard('t_b42', 'build', status, 'claude-sonnet-5-5', {{ active_seconds: 1310, ...o }});
    const code = (status, verdict, o = {{}}) => railCard('t_vc42', 'verify-code', status, 'gpt-6.1', {{ verdict, active_seconds: 402, ...o }});
    const behavior = (status, verdict, o = {{}}) => railCard('t_vb42', 'verify-behavior', status, 'gemini-4-pro', {{ verdict, active_seconds: 655, ...o }});
    const ROUND1_REJECT = railRound(1, [build1('done'), code('done', 'pass'), behavior('done', 'reject')], [46, 18]);
    const ROUND2_PASS = railRound(2, [railCard('t_b42r', 'build', 'done', 'claude-sonnet-5-5', {{ active_seconds: 980 }}),
      code('done', 'pass', {{ id: 't_vc42r', active_seconds: 377 }}), behavior('done', 'pass', {{ id: 't_vb42r', active_seconds: 702 }})], [17, 3]);
    const SERVED = {{
      verify: {{ checks: RAIL_MECH_PASS, rounds: [railRound(1, [build1('done'), code('running', null, {{ active_seconds: 0, agoSecs: 145 }}),
        behavior('running', null, {{ active_seconds: 0, agoSecs: 131 }})], [46, null])] }},
      reject: {{ checks: RAIL_MECH_PASS, rounds: [ROUND1_REJECT] }},
      retry: {{ checks: [], retry: {{ round: 2, max_rounds: 6 }}, rounds: [ROUND1_REJECT, railRound(2, [railCard('t_b42r', 'build', 'running', 'claude-sonnet-5-5', {{ active_seconds: 0, agoSecs: 145 }})], [6, null])] }},
      merged: {{ checks: [...RAIL_MECH_PASS, ...railCi('pass')], merge_gate: railGate('pass', HEAD), rounds: [ROUND1_REJECT, ROUND2_PASS] }},
    }};
    // The served needs-you items: the design's approval, then the verified Change to land (press and hold, or type the SHA).
    const DESIGN_ITEM = {{ ...railItem(`approve_design:${{REPO}}:42`, 'approve_design', true, 'Quota badge design', {{ workstream: WS, repo: REPO, context: TITLE,
      sentence: 'A design waits for your approval before Build starts.' }}), actions: railDesignActions(WS) }};
    const LAND_ITEM = {{ ...railItem(`land_change:${{REPO}}:42`, 'land_change', true, 'PR #42 is ready to land', {{ workstream: WS, unit_key: 'pr:42', repo: REPO, context: TITLE,
      sentence: 'A verified Change with a green Merge Gate waits for you to land it.' }}), actions: [v2Action({{ kind: 'land_change', label: 'Land #42',
      consequence_label: `Merges change 42 of acme/payments-api at ${{HEAD.slice(0, 7)}} (squash).`, endpoint: '/land-change', confirmation: 'hold_or_sha',
      pins: {{ repo: 'acme/payments-api', change_id: 42, expected_head_sha: HEAD, method: 'squash', workstream: WS }} }})] }};
    const RETRY_LINE = 'Retry 2 of 6 is queued.';
    const USER = `<div class="hd-msg"><div class="hd-msg-user">Add token-bucket rate limiting to <code>POST /v1/events</code> with a status header and UI quota badge (issue #42).</div></div>`;
    const bot = (body) => `${{USER}}<div class="hd-msg"><div class="hd-msg-role">Hermes · factonio:orchestrator</div><div class="hd-msg-bot">${{body}}</div></div>`;
    // One step per frame: the chat, then the served /v2 state of the session's one workstream.
    const STEPS = [
      {{ badge: 'STEP 1 / 8', caption: 'Phase 1 · Definition explores the repo, writes spec.md + hidden holdout/ checks; the sidebar shows it live', chat: bot(`
            <div class="hd-tool-chip"><span class="dot run"></span>factonio_start · repo=acme/payments-api · mode=feature · issue=#42</div>
            <div>Spawned <strong>Phase 1 Definition</strong> on the headless <code>factonio</code> worker profile (<code>claude-opus-5-5</code>).</div>
            <div style="color:var(--ui-text-secondary);">Authoring <code>spec.md</code> (acceptance criteria + parallel task DAG) and private behavior checks under <code>holdout/</code>.</div>`),
        status: 'in_progress', framing: {{ define: 'running', design: null }}, framingCards: [DEFINE_RUN], active: DEFINE_RUN, units: [] }},
      {{ badge: 'STEP 2 / 8', caption: 'Phase 1b · Design previews (blind to holdout/) wait for you: Approve design right in the sidebar, beside the chat', chat: bot(`
            <div class="hd-tool-chip"><span class="dot"></span>Definition complete · spec.md + private holdout/ ready · has_ui=true</div>
            <div class="hd-tool-chip"><span class="dot"></span>factonio_spawn_design · provider=claude-design · DESIGN.md + previews ready</div>
            <div>The quota badge design is ready. Approve it or request a revision in the Factonio sidebar; you never leave this chat. <code>holdout/</code> remains strictly hidden.</div>`),
        status: 'needs_you', framing: {{ define: 'done', design: 'awaiting' }}, framingCards: [DEFINE_DONE, DESIGN_DONE], items: [DESIGN_ITEM], need: DESIGN_ITEM, units: [] }},
      {{ badge: 'STEP 3 / 8', caption: 'Phase 2 · Parallel Build runs in isolated git worktrees and opens PR #42', chat: bot(`
            <div class="hd-tool-chip"><span class="dot"></span>Design approved · attached design/DESIGN.md</div>
            <div class="hd-tool-chip"><span class="dot run"></span>factonio_spawn_build × 2 (parallel git worktrees)</div>
            <div>Two scoped units are building concurrently from <code>spec.md</code> and <code>design/</code> — zero access to <code>holdout/</code>.</div>`), status: 'in_progress', units: [
        railUnit('pr:42', UNIT, 'running', [R, W, W, W], {{ live: 145, active_seconds: 1167, status_line: 'Build · claude-sonnet-5-5', change: CHANGE }}),
        railUnit('branch:quota-badge', 'Live quota badge component', 'running', [R, W, W, W], {{ live: 280, status_line: 'Build · claude-sonnet-5-5' }}),
      ] }},
      {{ badge: 'STEP 4 / 8', caption: 'Phase 3 · Isolated Parallel Verification launches Code Check and Behavior Check on a separate model', chat: bot(`
            <div class="hd-tool-chip"><span class="dot"></span>PR #42 opened · unit tests green (head 9c4e1a2)</div>
            <div class="hd-tool-chip"><span class="dot run"></span>factonio_spawn_verify · cross-model gpt-6.1 + gemini-4-pro</div>
            <div><strong>Information Barrier active:</strong><br/>• <code>verify-code</code> inspects <code>spec.md</code> + <code>git diff</code> (blind to <code>holdout/</code>)<br/>• <code>verify-behavior</code> runs the live server + <code>holdout/</code> (blind to <code>git diff</code>)</div>`),
        status: 'in_progress', open: true, served: SERVED.verify, units: [railUnit('pr:42', UNIT, 'running', [P, P, R, W], {{ live: 145, active_seconds: 1567,
          status_line: 'AI Verification · Code 0/1 · Behavior 0/1', change: CHANGE }})] }},
      {{ badge: 'STEP 5 / 8', caption: 'Information Barrier in action: Code Check PASSES, while Behavior Check catches a burst-concurrency bug!', chat: bot(`
            <div class="hd-tool-chip"><span class="dot"></span>verify-code · PASS (PR #42)</div>
            <div class="hd-tool-chip"><span class="dot err"></span>verify-behavior · REJECT (observable failure on concurrent burst)</div>
            <div>Behavior Check caught a race condition under simultaneous requests: two burst calls both received <code>200 OK</code> when only 1 token remained, and <code>Retry-After</code> was <code>0</code>.</div>
            <div style="color:var(--ui-text-secondary);">Dispatching bounded Retry 2 of 6 (reporting observable symptom only — never leaking <code>holdout/</code>).</div>`), status: 'attention', open: true, served: SERVED.reject,
        units: [railUnit('pr:42', UNIT, 'attention', [P, P, 'fail', W], {{ badge: 'Retry 2 of 6', tone: 'bad', active_seconds: 2367, status_line: RETRY_LINE, change: CHANGE }})],
        items: [railItem(`review_rejection:${{REPO}}:42`, 'review_rejection', false, 'Behavior Check rejected PR #42', {{ workstream: WS, unit_key: 'pr:42', repo: REPO,
          context: RETRY_LINE, sentence: RETRY_LINE }})] }},
      {{ badge: 'STEP 6 / 8', caption: 'Bounded Retry 2 of 6 fixes the atomic token debit on PR #42 and pushes a new HEAD', chat: bot(`
            <div class="hd-tool-chip"><span class="dot run"></span>factonio_spawn_build · Retry 2 of 6 · PR #42</div>
            <div>Worker is patching token consumption with an atomic lock + regression test for concurrent burst requests and clamping <code>Retry-After &gt;= 1</code>.</div>`),
        status: 'in_progress', open: true, served: SERVED.retry, units: [railUnit('pr:42', UNIT, 'running', [R, W, W, W], {{ badge: 'Retry 2 of 6', live: 145, active_seconds: 2367,
          status_line: 'Build · claude-sonnet-5-5', change: CHANGE }})] }},
      {{ badge: 'STEP 7 / 8', caption: 'Re-Verify: Code Check and Behavior Check PASS on the exact HEAD → CI green → press and hold Land #42 in the sidebar', chat: bot(`
            <div class="hd-tool-chip"><span class="dot"></span>verify-code PASS + verify-behavior PASS (round 2 · head f8b30d9)</div>
            <div class="hd-tool-chip"><span class="dot"></span>factonio_change_gate → ready_to_merge: true (CI green, exact HEAD match)</div>
            <div><strong>PR #42 is ready to land.</strong> Merge policy is <code>ask</code>: press and hold <strong>Land #42</strong> in the Factonio sidebar (or type the first 7 characters of the head SHA).</div>`),
        status: 'needs_you', served: SERVED.merged, items: [LAND_ITEM], units: [railUnit('pr:42', UNIT, 'gate_wait', [P, P, P, P], {{ badge: 'Ready to land', tone: 'warn',
          active_seconds: 3749, status_line: 'Land #42', change: CHANGE, need: {{ item_id: LAND_ITEM.id, kind: 'land_change' }} }})] }},
      {{ badge: 'STEP 8 / 8', caption: 'Landed: PR #42’s Signal Spine opens in place, one column at any width; Unit in dashboard ↗ for the full history', chat: bot(`
            <div class="hd-tool-chip"><span class="dot"></span>Land #42 held · factonio_land_change → squash-merged acme/payments-api#42</div>
            <div><strong>Shipped!</strong> PR #42 passed CI, independent Code Check and hidden Behavior Check on commit <code>f8b30d9</code> and was squash-merged to <code>main</code>.</div>
            <div style="color:var(--ui-text-secondary);">Open any unit in the Factonio sidebar to read its stages, verdicts and timings in place.</div>`),
        status: 'done', all: true, wide: true, open: true, served: SERVED.merged, units: [railUnit('pr:42', UNIT, 'merged', [P, P, P, P], {{ badge: 'Merged', tone: 'ok',
          active_seconds: 3749, change: {{ ...CHANGE, state: 'merged' }} }})] }},
    ];

    let current = STEPS[0];
    const needRef = (item) => ({{ item_id: item.id, kind: item.kind }});
    const wsOf = step => {{
      const needs = (step.items || []).filter(i => i.needs_you);
      return railWs(WS, TITLE, step.status, step.units, {{ repo: REPO, framing: step.framing || {{ define: 'done', design: 'done' }},
        planned_units: step.units.length || null, needs_you_count: needs.length,
        needs: needs.map(i => ({{ ...needRef(i), title: i.title, unit_key: i.unit_key }})),
        framing_need: step.need ? needRef(step.need) : null, framing_active: step.active ? activeOf(step.active) : null }});
    }};
    const runningOf = step => step.units.filter(u => u.state === 'running').length + (step.active ? 1 : 0);
    // This scene answers every `/status` and `/v2/*` read from the current step.
    window.__fcV2Scene = (route, query) => {{
      const ws = wsOf(current);
      const items = current.items || [];
      const needs = items.filter(i => i.needs_you);
      if (route === '/status') return {{ ok: true, repos_count: 1, counts: {{}}, models: {{}}, cross_model_warning: null, api_version: 1,
        capabilities: ['v2_events', 'v2_inbox', 'v2_meta_taxonomy', 'v2_refresh', 'v2_workstreams'],
        attention: {{ need_you_count: needs.length, running_count: runningOf(current), audit_count: 0,
          preview: needs.map(i => ({{ kind: i.kind, title: i.title }})), outside_need_you_count: null, maintenance_count: 0 }} }};
      if (route === '/v2/meta/taxonomy') return RAIL_TAXONOMY;
      if (route === '/v2/inbox') return railInbox(query.includes('scope=session') ? 'session' : 'global', items);
      if (route === '/v2/workstreams') {{
        if (query.includes('scope=session')) return railList('session', [ws]);
        return railList('global', ws.status === 'in_progress' ? [ws] : []);
      }}
      if (route === `/v2/workstreams/${{WS}}`) return railDetail(ws, {{ 'pr:42': {{ starts: [46, 24, 21, 6], served: current.served }} }},
        {{ framing_cards: current.framingCards || [DEFINE_DONE, DESIGN_DONE] }});
      return undefined;
    }};

    window.__fcMock = {{ sessionId: SESSION, visible: true, __version: 1 }};
    const stepParam = Number(new URLSearchParams(location.search).get('step') ?? '0');
    const stepAt = Number.isFinite(stepParam) ? Math.max(0, Math.min(STEPS.length - 1, stepParam)) : 0;
    // Each frame is its own page load: a step that shows PR #42's Signal Spine boots with that unit open.
    const {{ regs }} = await bootPlugin(() => ({{}}), {{ 'rail.disclosure': STEPS[stepAt].open ? railOpened(STEPS[stepAt].units.map(u => [WS, u])) : [] }});
    __mount(document.getElementById('pane-mount'), () => regs.pane.render());
    __mount(document.getElementById('pill-mount'), () => regs['status-pill'].render());

    const badgeOverride = new URLSearchParams(location.search).get('badge');
    const settle = (ms = 60) => new Promise(r => setTimeout(r, ms));

    function renderChat(step) {{
      const chat = document.getElementById('chat-area');
      chat.innerHTML = step.chat + `<div class="hd-step-banner"><span>${{step.caption}}</span><span class="hd-step-badge">${{badgeOverride || step.badge}}</span></div>`;
    }}

    window.__demo = {{
      count: STEPS.length,
      async setStep(i) {{
        current = STEPS[i];
        window.__fcMock.__version++;
        document.documentElement.style.setProperty('--hd-pane-w', current.wide ? '600px' : '360px');
        renderChat(current);
        __rerender();
        await settle();
        // A merged workstream leaves the Active filter: show All, as the owner would.
        const all = document.querySelector('.fc2-seg-btn[data-value="all"]');
        if (current.all && all?.getAttribute('aria-pressed') === 'false') all.click();
        await settle();
        // A done workstream starts folded: unfold it where the step shows PR #42's Signal Spine.
        if (current.open) document.querySelector('[data-action="toggle-ws"][aria-expanded="false"]')?.click();
        await settle(80);
      }}
    }};

    await window.__demo.setStep(stepAt);
    window.__ready = true;
  </script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Scene 5: Animated Inline Repo Editor Demo (real desktop/plugin.js PATCH flow)
# ---------------------------------------------------------------------------

REPO_EDITOR_DEMO_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Factonio Settings · Repositories Demo</title>
  <style>{DESKTOP_SHELL_CSS}
    .fc2-page-head, .fc-gov {{ display: none !important; }}
    .fc2-wrap {{ padding: 14px 24px 28px !important; }}
  </style>
  {BOOT_SNIPPET}
</head>
<body>
  <div class="hd-frame">
    <div class="hd-titlebar">
      <div class="hd-dots"><span></span><span></span><span></span></div>
      <span>Hermes Desktop</span>
      <span class="hd-crumb-sep">/</span>
      <span class="hd-crumb">Factonio · Settings · Repositories</span>
      <span class="hd-profile-pill">GET /v2/repos · PATCH /repos/:slug</span>
    </div>
    <div class="hd-main">
      <main class="hd-content" id="page-mount"></main>
    </div>
    <div class="hd-statusbar">
      <div class="hd-statusbar-left">
        <span id="demo-caption">Per-repository policy and harness trust</span>
      </div>
      <div class="hd-statusbar-right">
        <span id="demo-badge" class="hd-step-badge">STEP 1 / 6</span>
      </div>
    </div>
  </div>
  <div id="toast-root"></div>
  <script type="module">
    import {{ __mount }} from 'react';
    import {{ V2_REPOS, bootPlugin }} from '/__harness/mock-data.js';

    window.__fcMock = {{ sessionId: 'sess_ed', visible: true, __version: 1 }};
    window.__fcOnNotify = (n) => {{
      document.getElementById('toast-root').innerHTML = `<div class="hd-toast">✓ ${{n.message}}</div>`;
    }};

    // PATCH /repos/:slug applies the sent fields to the /v2/repos fixture, as the server would re-project them.
    const {{ regs }} = await bootPlugin((path, opts) => {{
      if (path.startsWith('/repos/') && opts?.method === 'PATCH') {{
        const slug = decodeURIComponent(path.slice('/repos/'.length));
        const i = V2_REPOS.repos.findIndex(r => r.slug === slug);
        const next = {{ ...V2_REPOS.repos[i] }};
        for (const [k, v] of Object.entries(opts.body || {{}})) {{
          if (k === 'confirmed') continue;
          const global = V2_REPOS.defaults[k];
          next[k] = v === null ? {{ ...global, value: null, inherited: global.effective }} : {{ value: v, inherited: global.effective, effective: v, source: 'repo' }};
        }}
        V2_REPOS.repos[i] = next;
        return Promise.resolve({{ ok: true }});
      }}
      return {{}};
    }});

    history.replaceState(null, '', location.pathname + location.search + '#/factonio?tab=settings');
    __mount(document.getElementById('page-mount'), () => regs.page.render());

    const wait = (ms) => new Promise(r => setTimeout(r, ms));
    const card = () => document.querySelector('article[data-slug="omnim-ai-factonio"]');
    function setCaption(step, text) {{
      document.getElementById('demo-badge').textContent = `STEP ${{step}} / 6`;
      document.getElementById('demo-caption').textContent = text;
    }}
    function keepInView(sel) {{
      const page = document.querySelector('.fc2-page');
      const el = document.querySelector(sel);
      if (!page || !el) return;
      const top = el.getBoundingClientRect().top - page.getBoundingClientRect().top + page.scrollTop;
      page.scrollTop = Math.max(0, top - 12);
    }}
    function choose(name, value) {{
      const el = document.querySelector(`form[data-editor] select[name="${{name}}"]`);
      if (!el) return;
      el.value = value;
      el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }}
    const press = (sel) => document.querySelector(sel)?.click();

    window.__demo = {{
      count: 6,
      async setStep(i) {{
        await wait(40);
        if (i === 0) {{
          document.getElementById('toast-root').innerHTML = '';
          setCaption(1, 'Every policy field shows its effective value and where it comes from: set here, inherited, or an invalid value that fails closed');
        }} else if (i === 1) {{
          setCaption(2, 'Harness status is read-only: opening it sends no request; Approve pins the reviewed digest, Run audit is its own button');
          press('article[data-slug="omnim-ai-factonio"] button[data-action="harness-open"]');
          await wait(40);
          keepInView('[data-drawer="harness"]');
        }} else if (i === 2) {{
          setCaption(3, 'Edit policy: optional fields offer Inherit (global: …); merge/publish policy and max retries are set explicitly per repository');
          press('button[data-action="close-harness"]');
          await wait(40);
          press('article[data-slug="omnim-ai-factonio"] button[data-action="edit-policy"]');
          await wait(40);
          keepInView('article[data-slug="omnim-ai-factonio"]');
        }} else if (i === 3) {{
          setCaption(4, 'Override Merge method to rebase and Rigor to high: changed fields are marked, a background refresh never resets them');
          choose('merge_method', 'rebase');
          await wait(20);
          choose('default_rigor', 'high');
          await wait(40);
          keepInView('article[data-slug="omnim-ai-factonio"]');
        }} else if (i === 4) {{
          setCaption(5, 'Escape with unsaved edits asks first: Discard 2 unsaved changes? Keep editing or Discard');
          document.querySelector('form[data-editor]')?.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Escape', bubbles: true }}));
          await wait(40);
          keepInView('article[data-slug="omnim-ai-factonio"]');
        }} else if (i === 5) {{
          setCaption(6, 'Keep editing, then Save policy: PATCH sends only the two changed fields; the card now reads "set here"');
          press('button[data-action="keep-editing"]');
          await wait(40);
          press('button[data-action="save-policy"]');
          await wait(120);
          keepInView('article[data-slug="omnim-ai-factonio"]');
        }}
        await wait(30);
      }}
    }};

    const targetStep = Number(new URLSearchParams(location.search).get('step') ?? '0');
    const clamped = Number.isFinite(targetStep) ? Math.max(0, Math.min(5, targetStep)) : 0;
    for (let s = 0; s <= clamped; s++) {{
      await window.__demo.setStep(s);
    }}
    window.__ready = true;
  </script>
</body>
</html>
"""
