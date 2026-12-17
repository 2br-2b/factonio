import { WATERMARK_MASK } from './watermark.generated'

// The idle/empty states that carry the watermark (fc2:watermark); nested calm lines inside the no-session rail do not.
const IDLE = ':is(.fc2-calm[data-empty="inbox"], .fc2-calm[data-empty="workstreams"], .fc2-rail-empty, .fc2-rail-list > .fc2-rail-calm:last-child):not(.fc2-rail-empty *)'

export const STYLES = `
/* ===================================================================================================
   v2 design system (prefix fc2-). Host theme tokens + color-mix only. Type scale 11/12/13/15/18, 24px
   targets, shape glyphs that survive forced colours. Each surface keeps its rules inside its own
   "fc2:<surface>" section.
   =================================================================================================== */

/* == fc2:base == */
.fc2-page, .fc2-beacon-wrap, .fc2-root {
  --fc2-t11: 11px; --fc2-t12: 12px; --fc2-t13: 13px; --fc2-t15: 15px; --fc2-t18: 18px;
  --fc2-r1: 4px; --fc2-r2: 6px; --fc2-r3: 10px;
  --fc2-ease: cubic-bezier(.23, 1, .32, 1); --fc2-dur: 160ms;
  --fc2-fg-0: var(--ui-text-primary); --fc2-fg-1: var(--ui-text-secondary); --fc2-fg-2: color-mix(in srgb, var(--ui-text-primary) 70%, transparent);
  --fc2-bg-1: var(--ui-bg-elevated, transparent); --fc2-bg-2: var(--ui-row-hover-background); --fc2-sel: var(--ui-row-active-background);
  --fc2-line: var(--ui-stroke-secondary); --fc2-line-2: var(--ui-stroke-primary); --fc2-focus: var(--ui-accent);
  --fc2-ok: var(--ui-success, var(--ui-green, var(--ui-text-secondary)));
  --fc2-bad: var(--dt-destructive);
  --fc2-warn: var(--ui-warning, var(--ui-yellow, color-mix(in srgb, var(--dt-destructive) 55%, var(--ui-success))));
  --fc2-info: var(--ui-info, var(--ui-accent));
  --fc2-muted: var(--ui-text-secondary);
  --fc2-tone: var(--fc2-muted);
}
:is(.fc2-badge, .fc2-tone, .fc2-spine-step, .fc2-note)[data-tone="ok"] { --fc2-tone: var(--fc2-ok); }
:is(.fc2-badge, .fc2-tone, .fc2-spine-step, .fc2-note)[data-tone="bad"] { --fc2-tone: var(--fc2-bad); }
:is(.fc2-badge, .fc2-tone, .fc2-spine-step, .fc2-note)[data-tone="warn"] { --fc2-tone: var(--fc2-warn); }
:is(.fc2-badge, .fc2-tone, .fc2-spine-step, .fc2-note)[data-tone="info"] { --fc2-tone: var(--fc2-info); }
:is(.fc2-badge, .fc2-tone, .fc2-spine-step, .fc2-note)[data-tone="muted"] { --fc2-tone: var(--fc2-muted); }
.fc2-tone, .fc2-spine-step { display: inline-flex; align-items: center; color: color-mix(in srgb, var(--fc2-tone) 82%, var(--fc2-fg-0)); }
.fc2-sr-only { position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0; }
.fc2-mono, .fc2-cmd code { font-family: var(--dt-font-mono, ui-monospace, monospace); font-size: var(--fc2-t12); font-variant-ligatures: none; }
.fc2-g { width: 11px; height: 11px; flex: none; fill: currentColor; overflow: visible; }
.fc2-g .fc2-g-s { fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; }
.fc2-spin { fill: none; transform-origin: 50% 50%; animation: fc2-spin 1.2s linear infinite; }
@keyframes fc2-spin { to { transform: rotate(360deg); } }
:root[data-renderer-animations-paused] .fc2-spin { animation: none !important; }
.fc2-chev { width: 14px; height: 14px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; transition: transform var(--fc2-dur) var(--fc2-ease); }
[aria-expanded="true"] > .fc2-chev { transform: rotate(90deg); }
.fc2-badge { display: inline-flex; align-items: center; gap: 4px; height: 20px; padding: 0 6px; flex: none; border: 1px solid color-mix(in srgb, var(--fc2-tone) 40%, transparent); border-radius: var(--fc2-r1); background: color-mix(in srgb, var(--fc2-tone) 12%, transparent); color: color-mix(in srgb, var(--fc2-tone) 82%, var(--fc2-fg-0)); font-size: var(--fc2-t11); font-weight: 500; line-height: 16px; white-space: nowrap; }
.fc2-badge--md { height: 24px; padding: 0 8px; font-size: var(--fc2-t12); }
.fc2-spine { display: inline-flex; align-items: center; gap: 3px; flex: none; }
.fc2-btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 28px; min-width: 28px; padding: 3px 10px; flex: none; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r2); background: var(--fc2-bg-1); color: var(--fc2-fg-0); font: inherit; font-size: var(--fc2-t13); font-weight: 500; line-height: 20px; white-space: nowrap; cursor: pointer; user-select: none; transition: background-color var(--fc2-dur) var(--fc2-ease), border-color var(--fc2-dur) var(--fc2-ease); }
.fc2-btn:hover:not(:disabled) { background: var(--fc2-bg-2); }
.fc2-btn:disabled { opacity: .55; cursor: default; }
.fc2-btn--pri { background: var(--fc2-fg-0); border-color: var(--fc2-fg-0); color: var(--ui-bg-chrome, var(--ui-chat-surface-background)); }
.fc2-btn--pri:hover:not(:disabled) { background: var(--fc2-fg-0); opacity: .9; }
.fc2-btn--sm { min-height: 24px; min-width: 24px; padding: 1px 8px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-btn--ghost { border-color: transparent; background: none; }
:is(.fc2-btn, .fc2-tab, .fc2-seg-btn, .fc2-disc-btn, .fc2-beacon, .fc2-in):focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: 2px; }
.fc2-hold { position: relative; overflow: hidden; touch-action: none; }
.fc2-hold::before { content: ""; position: absolute; inset: 0; background: currentColor; opacity: .2; transform: scaleX(0); transform-origin: left; pointer-events: none; }
.fc2-hold[data-holding="true"]::before { transform: scaleX(1); transition: transform 1000ms linear; }
.fc2-field { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.fc2-label { font-size: var(--fc2-t12); font-weight: 500; line-height: 16px; color: var(--fc2-fg-1); }
.fc2-req { font-weight: 400; color: var(--fc2-fg-2); }
.fc2-in { min-height: 30px; max-width: 100%; padding: 4px 8px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r2); background: var(--ui-chat-surface-background); color: var(--fc2-fg-0); font: inherit; font-size: var(--fc2-t13); line-height: 20px; }
textarea.fc2-in { width: 100%; min-height: 64px; resize: vertical; }
.fc2-in[aria-invalid="true"] { border: 2px solid var(--fc2-bad); padding: 3px 7px; }
.fc2-help { font-size: var(--fc2-t12); line-height: 16px; color: var(--fc2-fg-2); }
.fc2-err { display: flex; align-items: center; gap: 4px; margin: 0; font-size: var(--fc2-t12); line-height: 16px; color: color-mix(in srgb, var(--fc2-bad) 72%, var(--fc2-fg-0)); }
.fc2-seg { display: inline-flex; gap: 2px; padding: 2px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r2); background: var(--fc2-bg-1); }
.fc2-seg-btn { display: inline-flex; align-items: center; gap: 6px; min-height: 24px; min-width: 24px; padding: 0 8px; border: 0; border-radius: var(--fc2-r1); background: none; color: var(--fc2-fg-2); font: inherit; font-size: var(--fc2-t12); font-weight: 500; line-height: 16px; white-space: nowrap; cursor: pointer; }
.fc2-seg-btn:hover { color: var(--fc2-fg-0); }
.fc2-seg-btn[aria-pressed="true"] { background: var(--fc2-sel); color: var(--fc2-fg-0); }
.fc2-seg-n { font-variant-numeric: tabular-nums; color: var(--fc2-fg-2); }
.fc2-disc-btn { display: inline-flex; align-items: center; gap: 6px; min-height: 24px; padding: 0 4px; border: 0; border-radius: var(--fc2-r1); background: none; color: inherit; font: inherit; cursor: pointer; }
.fc2-disc-btn:hover { background: var(--fc2-bg-2); }
.fc2-disc-body { padding: 6px 0 0 20px; }
.fc2-state { padding: 32px 16px; text-align: center; color: var(--fc2-fg-1); font-size: var(--fc2-t13); }
.fc2-state[data-state="error"] .fc2-state-msg { color: color-mix(in srgb, var(--fc2-bad) 72%, var(--fc2-fg-0)); }
.fc2-state-msg { margin: 0 0 4px; font-weight: 500; }
.fc2-empty { color: var(--fc2-fg-1); }
.fc2-note { margin: 0 0 8px; padding: 6px 12px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r2); background: var(--fc2-bg-2); color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-kv { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 4px 16px; margin: 0; }
.fc2-kv dt { color: var(--fc2-fg-2); }
.fc2-kv dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.fc2-cmd { display: inline-flex; align-items: center; gap: 8px; max-width: 100%; padding: 2px 2px 2px 8px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r2); background: var(--ui-chat-surface-background); }
.fc2-cmd code { overflow-x: auto; white-space: nowrap; }
.fc2-act { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; min-width: 0; }
.fc2-confirm { gap: 10px; padding: 10px 12px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r2); background: var(--fc2-bg-1); }
.fc2-act-row { display: flex; flex-wrap: wrap; gap: 8px; }
.fc2-act-consequence { margin: 0; color: var(--fc2-fg-0); }
.fc2-act-reason { margin: 0; font-size: var(--fc2-t12); line-height: 16px; color: var(--fc2-fg-1); }
/* One hover / press vocabulary: colour only, nothing moves. :not(:disabled) outranks the later per-row :hover. */
:is(.fc2-disc-btn, .fc2-seg-btn, .fc2-rws-toggle, .fc2-rws-menu-item, .fc2-led-main, .fc2-tab) { transition: background-color var(--fc2-dur) var(--fc2-ease), color var(--fc2-dur) var(--fc2-ease); }
.fc2-btn:active:not(:disabled) { background: var(--fc2-sel); }
.fc2-btn--pri:active:not(:disabled) { background: var(--fc2-fg-0); opacity: .82; }
:is(.fc2-pick, .fc2-unit-row, .fc2-urow, .fc2-sp-row, .fc2-item-head, .fc2-nav-row, .fc2-led-main, .fc2-rws-toggle, .fc2-disc-btn, .fc2-step, .fc2-rws-menu-item):active:not(:disabled) { background: var(--fc2-sel); }

/* == fc2:shell == */
.fc2-page { height: 100%; overflow: auto; scrollbar-gutter: stable; background: var(--ui-chat-surface-background); color: var(--fc2-fg-0); font-size: var(--fc2-t13); line-height: 1.45; }
.fc2-wrap { max-width: 1320px; margin: 0 auto; padding: 20px 28px 48px; container-type: inline-size; }
.fc2-page-head { margin-bottom: 14px; }
.fc2-title { margin: 0; font-size: var(--fc2-t18); font-weight: 600; line-height: 24px; letter-spacing: -.012em; }
.fc2-sub { margin: 2px 0 0; font-size: var(--fc2-t13); color: var(--fc2-fg-1); }
.fc2-tabs { display: flex; gap: 2px; margin-top: 12px; border-bottom: 1px solid var(--fc2-line); overflow-x: auto; }
.fc2-tab { position: relative; display: inline-flex; align-items: center; gap: 6px; min-height: 36px; padding: 0 10px; flex: none; border: 0; background: none; color: var(--fc2-fg-2); font: inherit; font-size: var(--fc2-t13); font-weight: 500; line-height: 20px; white-space: nowrap; cursor: pointer; }
.fc2-tab:hover { color: var(--fc2-fg-0); }
.fc2-tab[aria-selected="true"] { color: var(--fc2-fg-0); font-weight: 600; }
.fc2-tab[aria-selected="true"]::after { content: ""; position: absolute; left: 8px; right: 8px; bottom: 0; height: 2px; background: var(--fc2-fg-0); }
.fc2-tab:focus-visible { outline-offset: -2px; }
.fc2-tab-n { display: inline-flex; align-items: center; height: 18px; padding: 0 5px; border-radius: var(--fc2-r1); background: color-mix(in srgb, var(--fc2-warn) 16%, transparent); color: color-mix(in srgb, var(--fc2-warn) 60%, var(--fc2-fg-0)); font-size: var(--fc2-t11); font-variant-numeric: tabular-nums; }
.fc2-panel { padding-top: 4px; }
/* Ledger, Insights and Settings keep their 992 px measure on the shared left edge; the tab strip never moves. */
.fc2-panel:not([data-tab="work"]) { max-width: 992px; }
@container (max-width: 640px) { .fc2-wrap { padding: 16px 16px 40px; } }

/* == fc2:beacon == */
.fc2-beacon-wrap { display: inline-flex; align-items: center; }
.fc2-beacon { display: inline-flex; align-items: center; gap: 6px; min-height: 24px; padding: 0 8px; border: 1px solid transparent; border-radius: var(--fc2-r1); background: none; color: var(--fc2-fg-0); font: inherit; font-size: var(--fc2-t12); font-weight: 500; line-height: 16px; white-space: nowrap; font-variant-numeric: tabular-nums; cursor: pointer; transition: background-color var(--fc2-dur) var(--fc2-ease); }
.fc2-beacon:hover { background: var(--fc2-bg-2); }
.fc2-beacon[data-state="loading"], .fc2-beacon[data-state="unsupported"], .fc2-beacon-part[data-muted="true"] { color: var(--fc2-fg-2); }
.fc2-beacon[data-state="error"] { color: color-mix(in srgb, var(--fc2-warn) 60%, var(--fc2-fg-0)); }
.fc2-beacon-part { display: inline-flex; align-items: center; gap: 6px; }
.fc2-sep { color: var(--fc2-fg-2); }
.fc2-beacon[aria-expanded="true"] { background: var(--fc2-bg-2); }
.fc2-pop { position: fixed; right: 8px; bottom: 38px; z-index: 40; display: flex; flex-direction: column; width: min(420px, calc(100vw - 16px)); max-height: min(560px, calc(100vh - 120px)); overflow: auto; padding: 4px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r3); background: var(--ui-bg-elevated, var(--ui-chat-surface-background)); color: var(--fc2-fg-0); font-size: var(--fc2-t13); line-height: 20px; text-align: left; white-space: normal; box-shadow: 0 18px 48px light-dark(color-mix(in srgb, var(--ui-text-primary) 26%, transparent), color-mix(in srgb, var(--ui-bg-sidebar, var(--ui-bg-chrome)) 68%, transparent)); }
.fc2-pop:focus { outline: none; }
.fc2-pop-head { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; padding: 8px; }
.fc2-pop-title { margin: 0; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; }
.fc2-pop-head .fc2-pop-sub { flex: 1 1 auto; }
.fc2-pop-h { margin: 0; padding: 10px 8px 2px; color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-weight: 600; line-height: 16px; }
.fc2-pop-list { margin: 0; padding: 0; list-style: none; }
.fc2-pop-row { align-items: flex-start; }
.fc2-pop-text { display: flex; flex-direction: column; min-width: 0; flex: 1 1 auto; }
.fc2-pop-sub { color: var(--fc2-fg-2); font-size: var(--fc2-t12); line-height: 16px; overflow-wrap: anywhere; }
.fc2-pop-more { margin: 0; padding: 4px 8px 8px; }
/* A long served context (a block reason) stays two lines; the sidebar item has the full text. */
.fc2-pop-row .fc2-pop-sub { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
/* A popover title wraps to two lines instead of ending in an ellipsis. */
.fc2-pop-row .fc2-nav-title { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; white-space: normal; overflow-wrap: anywhere; }
.fc2-pop-row > .fc2-tone { margin-top: 5px; }
.fc2-pop-row > .fc2-spine { margin-top: 5px; }
.fc2-pop .fc2-state { padding: 16px 8px; }

/* == fc2:inbox == */
.fc2-view-head { margin: 8px 0 16px; }
.fc2-view-title { margin: 0; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; text-wrap: balance; }
.fc2-link { display: inline-flex; align-items: center; min-height: 24px; padding: 0; border: 0; background: none; color: var(--ui-accent, var(--fc2-fg-0)); font: inherit; font-weight: 500; text-align: left; text-decoration: underline; text-decoration-color: color-mix(in srgb, currentColor 40%, transparent); text-underline-offset: 3px; cursor: pointer; }
.fc2-link:hover { text-decoration-color: currentColor; }
.fc2-link:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: 2px; border-radius: var(--fc2-r1); }
.fc2-chip { display: inline-flex; align-items: center; height: 20px; padding: 0 6px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r1); background: var(--fc2-bg-1); color: var(--fc2-fg-1); font-size: var(--fc2-t11); line-height: 16px; white-space: nowrap; }
.fc2-chip-time { font-size: var(--fc2-t11); line-height: 20px; color: var(--fc2-fg-2); }
.fc2-sec { margin-top: 24px; }
.fc2-sec:first-child { margin-top: 0; }
.fc2-sec-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; margin: 0 0 8px; font-size: var(--fc2-t13); font-weight: 600; line-height: 20px; }
.fc2-sec-head h3 { margin: 0; font-size: inherit; }
.fc2-sec-note { font-size: var(--fc2-t12); font-weight: 400; color: var(--fc2-fg-2); }
.fc2-calm { padding: 20px 16px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-calm-title { margin: 0 0 4px; font-size: var(--fc2-t13); font-weight: 600; color: var(--fc2-fg-0); }
.fc2-items { display: flex; flex-direction: column; gap: 8px; margin: 0; padding: 0; list-style: none; }
.fc2-item { padding: 4px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-item[data-needs="true"] { border-color: color-mix(in srgb, var(--fc2-warn) 35%, var(--fc2-line)); }
.fc2-item-main { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 0 16px; align-items: start; }
.fc2-item-head { display: flex; align-items: flex-start; gap: 10px; width: 100%; min-height: 32px; padding: 6px 8px; border: 0; border-radius: var(--fc2-r2); background: none; color: inherit; font: inherit; text-align: left; cursor: pointer; transition: background-color var(--fc2-dur) var(--fc2-ease); }
.fc2-item-head:hover { background: var(--fc2-bg-2); }
.fc2-item-head:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
.fc2-item-head > .fc2-tone { margin-top: 4px; }
.fc2-item-head > .fc2-chev { margin-top: 3px; color: var(--fc2-fg-2); }
.fc2-item-text { flex: 1 1 auto; min-width: 0; }
.fc2-item-title { display: block; font-size: var(--fc2-t13); font-weight: 600; line-height: 20px; }
.fc2-item-sub, .fc2-item-ctx { display: block; font-size: var(--fc2-t13); line-height: 20px; color: var(--fc2-fg-1); text-wrap: pretty; }
.fc2-item-ctx { font-size: var(--fc2-t12); line-height: 16px; color: var(--fc2-fg-2); }
.fc2-item-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; padding: 0 8px 6px 37px; }
.fc2-item-act { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; max-width: 400px; padding: 6px 8px; }
.fc2-item-body { display: flex; flex-direction: column; gap: 12px; margin: 4px 4px 0; padding: 12px 8px 8px 33px; border-top: 1px solid var(--fc2-line); font-size: var(--fc2-t13); }
.fc2-item-context { margin: 0; color: var(--fc2-fg-1); text-wrap: pretty; }
.fc2-links { display: flex; flex-wrap: wrap; gap: 4px 16px; }
/* The one filled action of a page detail: the first served action of the selected needs-you item. */
:is(.fc2-item-act, .fc2-acts)[data-emphasis="primary"] > .fc2-act:first-child:not(.fc2-confirm) .fc2-btn:is([data-action="run"], [data-action="hold"], [data-action="open-confirm"]) { background: var(--fc2-fg-0); border-color: var(--fc2-fg-0); color: var(--ui-bg-chrome, var(--ui-chat-surface-background)); }
:is(.fc2-item-act, .fc2-acts)[data-emphasis="primary"] > .fc2-act:first-child:not(.fc2-confirm) .fc2-btn:is([data-action="run"], [data-action="hold"], [data-action="open-confirm"]):hover:not(:disabled) { background: var(--fc2-fg-0); opacity: .9; }
:is(.fc2-item-act, .fc2-acts)[data-emphasis="primary"] .fc2-hold::before { opacity: .28; }
/* Why an item is maintenance, not a blocker: the served lane_reason. */
.fc2-lane-reason { display: flex; align-items: flex-start; gap: 8px; margin: 0; color: var(--fc2-fg-1); text-wrap: pretty; }
.fc2-lane-reason > .fc2-tone { margin-top: 4px; }
@container (max-width: 640px) {
  .fc2-item-main { grid-template-columns: minmax(0, 1fr); }
  .fc2-item-act { align-items: flex-start; max-width: none; padding-left: 37px; }
}

/* == fc2:intervention == The shared intervention card (Work tab detail, Inspector owner action block): every served
   text wraps in full at any width (no ellipsis, clamp or horizontal scroll); at most one filled button. */
.fc2-iv { display: flex; flex-direction: column; gap: 20px; min-width: 0; font-size: var(--fc2-t13); }
.fc2-iv :is(p, ul, ol, dl, h2, h3) { margin: 0; }
.fc2-iv :is(ul, ol) { padding: 0; list-style: none; }
.fc2-iv > * { max-width: 72ch; }
.fc2-iv-head { display: flex; flex-direction: column; gap: 4px; }
.fc2-iv-headline { font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; text-wrap: balance; overflow-wrap: anywhere; }
.fc2-iv-meta { color: var(--fc2-fg-2); font-size: var(--fc2-t12); line-height: 16px; overflow-wrap: anywhere; text-wrap: pretty; }
.fc2-iv-lead { display: flex; flex-wrap: wrap; align-items: center; gap: 0 12px; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-iv-lead .fc2-link { min-height: 24px; font-size: var(--fc2-t12); font-weight: 400; }
.fc2-iv-lead > span { display: inline-flex; align-items: center; min-height: 24px; }
.fc2-iv .fc2-link { min-width: 0; max-width: 100%; overflow-wrap: anywhere; }
.fc2-iv-sec { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.fc2-iv-text { color: var(--fc2-fg-0); text-wrap: pretty; overflow-wrap: anywhere; }
.fc2-iv-text strong { font-weight: 600; }
.fc2-iv-pre { white-space: pre-wrap; }
.fc2-iv-opts { display: flex; flex-direction: column; gap: 10px; }
.fc2-iv-opt { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.fc2-iv-opt-h { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 8px; font-weight: 600; overflow-wrap: anywhere; }
.fc2-iv-rec { color: var(--fc2-fg-1); font-size: var(--fc2-t12); font-weight: 400; line-height: 16px; }
.fc2-iv-opt-c { color: var(--fc2-fg-1); text-wrap: pretty; overflow-wrap: anywhere; }
.fc2-iv-state { display: flex; align-items: flex-start; gap: 8px; color: var(--fc2-fg-0); font-weight: 500; overflow-wrap: anywhere; }
.fc2-iv-state > .fc2-tone { height: 20px; }
.fc2-iv-files { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 12px; padding-left: 19px; color: var(--fc2-fg-1); }
/* A served file name: verbatim text, spaces kept, isolated from its neighbours; a format character shows as a marker. */
.fc2-iv-file { padding: 0 4px; border-radius: var(--fc2-r1); background: var(--fc2-bg-2); white-space: pre-wrap; overflow-wrap: anywhere; unicode-bidi: plaintext; }
.fc2-iv-mark { margin: 0 1px; padding: 0 3px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r1); color: var(--fc2-fg-1); font-size: var(--fc2-t11); unicode-bidi: isolate; }
.fc2-iv .fc2-kv { align-items: baseline; }
.fc2-iv .fc2-kv dd { overflow-wrap: anywhere; }
.fc2-iv-act { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; min-width: 0; }
/* One column, every button as wide as the widest (never wider than the card); a long label wraps inside its button. */
.fc2-iv-resp { display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; width: fit-content; max-width: 100%; min-width: 0; }
.fc2-iv-resp .fc2-btn { min-width: 0; white-space: normal; overflow-wrap: anywhere; text-wrap: balance; }
.fc2-iv-act > p { margin: 0; }
.fc2-iv-status:empty { display: none; }
.fc2-iv .fc2-item-act { align-items: flex-start; max-width: none; padding: 0; }
.fc2-iv .fc2-act .fc2-btn { white-space: normal; overflow-wrap: anywhere; }
.fc2-iv-more { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.fc2-iv-more .fc2-disc-btn { margin-left: -4px; color: var(--fc2-fg-1); font-size: var(--fc2-t12); font-weight: 500; }
.fc2-iv-more .fc2-disc-body:not([hidden]) { display: flex; flex-direction: column; gap: 8px; padding: 4px 0 10px 16px; }
.fc2-iv .fc2-state { padding: 4px 0; text-align: left; font-size: var(--fc2-t12); }
.fc2-iv .fc2-note { margin: 0; text-wrap: pretty; overflow-wrap: anywhere; }
/* The worker's own words: the report block with the UI font; in full up to 70% of the window height, then it scrolls. */
.fc2-report.fc2-report--prose { max-height: 70vh; font-family: inherit; font-size: var(--fc2-t13); line-height: 20px; }
.fc2-iv-rows { display: flex; flex-direction: column; gap: 8px; }
.fc2-iv-row { display: flex; flex-direction: column; gap: 2px; min-width: 0; overflow-wrap: anywhere; }
.fc2-iv-row > .fc2-help { margin: 0; }
.fc2-iv-prior { display: flex; flex-direction: column; gap: 6px; padding-left: 10px; border-left: 2px solid var(--fc2-line); }
.fc2-iv-prior > :is(.fc2-iv-opt-c, .fc2-help, .fc2-iv-row) { padding-left: 19px; }
.fc2-iv-prior > .fc2-link { align-self: flex-start; margin-left: 19px; }
.fc2-insp-act > .fc2-iv { align-self: stretch; }
@media (forced-colors: active) { .fc2-iv-prior, .fc2-iv-mark { border-color: CanvasText; } }

/* == fc2:workstreams == */
.fc2-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; margin-bottom: 12px; }
.fc2-field--inline { flex-direction: row; align-items: center; gap: 8px; }
.fc2-spacer { margin-left: auto; }
.fc2-ws-list { display: flex; flex-direction: column; gap: 8px; }
.fc2-ws { padding: 4px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-ws-head { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; padding: 6px 8px; }
.fc2-ws-title { flex: 1 1 280px; min-width: 0; margin: 0; font-size: var(--fc2-t13); font-weight: 600; line-height: 20px; text-wrap: balance; }
.fc2-ws-title .fc2-link { color: var(--fc2-fg-0); font-weight: 600; text-decoration: none; }
.fc2-ws-title .fc2-link:hover { text-decoration: underline; }
.fc2-ws-meta { font-size: var(--fc2-t12); color: var(--fc2-fg-2); }
.fc2-ws-pad { margin: 0; padding: 0 8px 8px; }
.fc2-audit-link { color: var(--fc2-fg-2); font-weight: 400; }
.fc2-ws > .fc2-audit-link { margin: 0 8px 6px; }
.fc2-units { display: flex; flex-direction: column; margin: 0; padding: 0; list-style: none; }
.fc2-unit-row { display: flex; align-items: center; gap: 10px; width: 100%; min-height: 32px; padding: 4px 8px; border: 0; border-top: 1px solid var(--fc2-line); background: none; color: inherit; font: inherit; font-size: var(--fc2-t13); text-align: left; cursor: pointer; transition: background-color var(--fc2-dur) var(--fc2-ease); }
.fc2-unit-row:hover { background: var(--fc2-bg-2); }
.fc2-unit-row:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
.fc2-unit-title { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fc2-unit-state { flex: none; font-size: var(--fc2-t12); color: var(--fc2-fg-2); }
.fc2-ws .fc2-done, .fc2-sec .fc2-done { border-top: 1px solid var(--fc2-line); }
:is(.fc2-ws, .fc2-sec) .fc2-done .fc2-disc-btn { width: 100%; min-height: 28px; padding: 0 8px; color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-weight: 600; }
:is(.fc2-ws, .fc2-sec) .fc2-done .fc2-disc-body { padding: 0; }
.fc2-more { align-self: center; margin-top: 4px; }

/* == fc2:inspector == */
.fc2-bc { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 6px; margin-bottom: 8px; font-size: var(--fc2-t12); line-height: 16px; color: var(--fc2-fg-2); }
.fc2-bc .fc2-link { font-weight: 400; }
.fc2-insp-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; margin-top: 6px; }
.fc2-insp-meta > .fc2-rws-menu-wrap { margin-left: auto; }
.fc2-stepper { display: grid; grid-auto-flow: column; grid-auto-columns: minmax(0, 1fr); overflow: hidden; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-step { position: relative; display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 2px 8px; align-content: start; align-items: center; min-height: 60px; padding: 10px 12px; border: 0; border-left: 1px solid var(--fc2-line); background: none; color: var(--fc2-fg-1); font: inherit; text-align: left; cursor: pointer; transition: background-color var(--fc2-dur) var(--fc2-ease); }
.fc2-step:first-child { border-left: 0; }
.fc2-step:hover { background: var(--fc2-bg-2); }
.fc2-step[aria-selected="true"] { background: var(--fc2-sel); color: var(--fc2-fg-0); }
.fc2-step[aria-selected="true"]::after { content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 2px; background: var(--fc2-fg-0); }
.fc2-step:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
.fc2-step-name { font-size: var(--fc2-t12); font-weight: 500; line-height: 16px; }
.fc2-step-sub { grid-column: 2; min-height: 16px; font-size: var(--fc2-t11); line-height: 16px; color: var(--fc2-fg-2); }
.fc2-stage-panel { display: flex; flex-direction: column; gap: 12px; margin-top: 8px; padding: 16px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); font-size: var(--fc2-t13); }
.fc2-stage-title { margin: 0; font-size: var(--fc2-t13); font-weight: 600; }
.fc2-acts { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 8px; }
.fc2-checks, .fc2-rounds, .fc2-cards, .fc2-decisions { display: flex; flex-direction: column; gap: 6px; margin: 0; padding: 0; list-style: none; }
.fc2-check { display: grid; grid-template-columns: auto minmax(0, 1fr) auto auto; gap: 6px 12px; align-items: center; }
.fc2-check-name { display: inline-flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; min-width: 0; }
.fc2-cells { display: flex; flex-wrap: wrap; gap: 4px 16px; }
.fc2-round { display: flex; flex-direction: column; gap: 6px; }
.fc2-round-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; }
.fc2-round-name { font-weight: 600; }
.fc2-card { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; min-height: 28px; padding: 2px 8px; border-left: 2px solid var(--fc2-line); }
.fc2-card-status { min-width: 56px; font-size: var(--fc2-t12); color: var(--fc2-fg-2); }
.fc2-card-title { flex: 1 1 200px; min-width: 0; }
.fc2-timer { font-size: var(--fc2-t12); font-variant-numeric: tabular-nums; color: var(--fc2-fg-1); }
.fc2-timer[data-live="true"] { color: color-mix(in srgb, var(--fc2-info) 70%, var(--fc2-fg-0)); }
.fc2-recap { display: flex; align-items: center; gap: 8px; min-height: 32px; padding: 4px 12px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-recap-text { flex: 1 1 auto; min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; color: var(--fc2-fg-1); }
.fc2-decision { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; min-height: 28px; }
.fc2-decision-label { font-weight: 500; }
.fc2-decision-why { flex: 1 1 100%; color: var(--fc2-fg-1); }
/* The unit's action block, directly under its header, in the normal flow. */
.fc2-insp-act { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; margin: 0 0 12px; font-size: var(--fc2-t13); }
.fc2-insp-act > p { margin: 0; text-wrap: pretty; }
.fc2-insp-act[data-lane="needs_you"] { padding: 12px 16px; border: 1px solid color-mix(in srgb, var(--fc2-warn) 35%, var(--fc2-line)); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-insp-act .fc2-item-act { align-items: flex-start; max-width: none; padding: 0; }
.fc2-insp-calm { margin: 0 0 12px; color: var(--fc2-fg-2); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-change-state { color: var(--fc2-fg-2); font-size: var(--fc2-t12); }
/* A Define / Design step panel: its title, then Cards, Arenas and the design decision. */
.fc2-stage-sub { margin: 0; color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-weight: 600; line-height: 16px; }
.fc2-stage-group { display: flex; flex-direction: column; gap: 6px; }
.fc2-stage-group > p { margin: 0; }
/* A served cell (glyph, label, value): the sidebar Cell, also the Inspector Merge Gate cells. */
.fc2-cells .fc2-cell { font-size: var(--fc2-t13); line-height: 20px; color: var(--fc2-fg-1); }
/* The hold help sits tight under its button, and Type SHA instead beside the hold button, at every density. */
.fc2-act > .fc2-help { margin: 0; }
.fc2-act > .fc2-act-row { align-items: center; gap: 4px 12px; }
/* A unit's Specialist reviews: a compact state badge beside its sentence, toned reviewer rows, earlier rounds. */
.fc2-sr-state { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; margin: 0 0 8px; }
.fc2-sr-why { flex: 1 1 240px; min-width: 0; text-wrap: pretty; }
.fc2-sr-list { display: flex; flex-direction: column; gap: 14px; margin: 8px 0 0; padding: 0; list-style: none; }
.fc2-sr { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.fc2-sr .fc2-card-status.fc2-tone { gap: 6px; min-width: 96px; color: color-mix(in srgb, var(--fc2-tone) 82%, var(--fc2-fg-0)); }
.fc2-sr-body { display: flex; flex-direction: column; gap: 4px; padding-left: 10px; }
.fc2-sr-body > p { margin: 0; text-wrap: pretty; }
.fc2-sr-reason { color: var(--fc2-fg-1); }
.fc2-sr-findings { display: flex; flex-direction: column; gap: 2px; margin: 0; padding-left: 18px; color: var(--fc2-fg-0); overflow-wrap: anywhere; }
.fc2-sr-round { display: flex; flex-direction: column; gap: 6px; margin-top: 16px; }
.fc2-sr-acts { margin-top: 12px; }
.fc2-sr .fc2-chip, .fc2-sr-acts .fc2-btn { max-width: 100%; }
.fc2-sr .fc2-chip { overflow: hidden; text-overflow: ellipsis; }
.fc2-sr-acts .fc2-btn { white-space: normal; text-align: left; }
@container (max-width: 640px) {
  .fc2-sr .fc2-card-status.fc2-tone { min-width: 0; }
  .fc2-stepper { grid-auto-flow: row; }
  .fc2-step { border-left: 0; border-top: 1px solid var(--fc2-line); min-height: 44px; }
  .fc2-step:first-child { border-top: 0; }
  .fc2-check { grid-template-columns: auto minmax(0, 1fr); }
}
@media (forced-colors: active) {
  .fc2-step[aria-selected="true"] { outline: 2px solid Highlight; outline-offset: -2px; }
  .fc2-item, .fc2-ws, .fc2-stepper, .fc2-stage-panel, .fc2-recap, .fc2-insp-act[data-lane="needs_you"], .fc2-chip { border-color: CanvasText; }
}

/* == fc2:work == The Work tab: list (gates, workstreams) beside the selected gate or the Inspector from 1100 px. */
.fc2-work { display: grid; grid-template-columns: minmax(0, 1fr); gap: 24px; }
.fc2-work-list, .fc2-work-detail { min-width: 0; }
.fc2-work-detail:focus { outline: none; }
.fc2-work-list > .fc2-content > .fc2-audit-link { margin-top: 12px; }
.fc2-work-list .fc2-filters { gap: 8px; }
.fc2-work-list .fc2-filters > .fc2-seg { flex-wrap: nowrap; max-width: 100%; overflow-x: auto; scrollbar-width: none; }
.fc2-work-list .fc2-filters > .fc2-in { flex: 1 1 140px; min-width: 0; }
/* In the narrow list column the card header wraps; its menu stays at the end of the last line. */
.fc2-work-list .fc2-ws-head > .fc2-rws-menu-wrap { margin-left: auto; }
.fc2-picks { display: flex; flex-direction: column; gap: 2px; margin: 0; padding: 4px; list-style: none; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-picks[data-needs="true"] { border-color: color-mix(in srgb, var(--fc2-warn) 35%, var(--fc2-line)); }
.fc2-pick { display: flex; align-items: flex-start; gap: 10px; width: 100%; min-height: 32px; padding: 6px 8px; border: 0; border-radius: var(--fc2-r2); background: none; color: inherit; font: inherit; text-align: left; cursor: pointer; transition: background-color var(--fc2-dur) var(--fc2-ease); }
.fc2-pick:hover { background: var(--fc2-bg-2); }
.fc2-pick:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
.fc2-pick[aria-current="true"] { background: var(--fc2-sel); }
.fc2-pick > .fc2-tone { margin-top: 4px; }
.fc2-pick-text { flex: 1 1 auto; min-width: 0; }
.fc2-pick-title { display: block; font-size: var(--fc2-t13); font-weight: 600; line-height: 20px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fc2-pick-sub { display: block; color: var(--fc2-fg-2); font-size: var(--fc2-t12); line-height: 16px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fc2-unit-row[aria-current="true"], .fc2-ws[data-current="true"] > .fc2-ws-head { background: var(--fc2-sel); }
.fc2-ws[data-current="true"] > .fc2-ws-head { border-radius: var(--fc2-r2); }
.fc2-work-item { display: flex; flex-direction: column; gap: 12px; padding: 16px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-work-item[data-needs="true"] { border-color: color-mix(in srgb, var(--fc2-warn) 35%, var(--fc2-line)); }
.fc2-work-item .fc2-sub { margin: 4px 0 0; }
.fc2-work-item .fc2-item-context { margin: 0; }
.fc2-work-item .fc2-item-act { align-items: flex-start; max-width: none; padding: 0; }
.fc2-report { max-height: 420px; margin: 0; padding: 12px 16px; overflow: auto; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); color: var(--fc2-fg-0); font-family: var(--dt-font-mono, ui-monospace, monospace); font-size: var(--fc2-t12); line-height: 18px; white-space: pre-wrap; overflow-wrap: anywhere; }
.fc2-report:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: 2px; }
@container (min-width: 1100px) {
  .fc2-work { grid-template-columns: minmax(320px, 400px) minmax(0, 1fr); gap: 24px 28px; align-items: start; }
  .fc2-work-back { display: none; }
}
@container (max-width: 1099.98px) {
  .fc2-work[data-picked="true"] > .fc2-work-list { display: none; }
  .fc2-work[data-picked="false"] > .fc2-work-detail { display: none; }
  /* Stacked: the default selection has no detail on screen, so no row reads as current. */
  .fc2-work[data-picked="false"] :is(.fc2-pick, .fc2-unit-row)[aria-current="true"]:not(:hover) { background: none; }
}
@media (forced-colors: active) {
  .fc2-picks, .fc2-work-item, .fc2-report { border-color: CanvasText; }
  .fc2-pick[aria-current="true"] { outline: 2px solid Highlight; outline-offset: -2px; }
}

/* == fc2:ledger == */
.fc2-led { display: flex; flex-direction: column; gap: 12px; }
.fc2-led-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 16px; }
.fc2-led-head .fc2-sub { flex: 1 1 320px; }
.fc2-led-h, .fc2-led-composer-title { margin: 0; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; }
.fc2-led-filters { display: flex; flex-direction: column; gap: 8px; }
.fc2-led-filters > .fc2-seg { align-self: flex-start; flex-wrap: wrap; }
.fc2-led-fields { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 8px 12px; }
.fc2-led-q { flex: 1 1 240px; }
.fc2-led-date { display: inline-flex; align-items: center; gap: 6px; }
.fc2-led-scope { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.fc2-led-list { border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); overflow: clip; }
.fc2-led-total { margin: 0; padding: 8px 12px; border-bottom: 1px solid var(--fc2-line); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-led-day { position: sticky; top: 0; z-index: 1; margin: 0; padding: 6px 12px; border-bottom: 1px solid var(--fc2-line); background: var(--ui-chat-surface-background, var(--fc2-bg-1)); color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-weight: 500; line-height: 16px; }
.fc2-led-rows { margin: 0; padding: 0; list-style: none; }
.fc2-led-row { border-bottom: 1px solid var(--fc2-line); }
.fc2-led-row[data-superseded="true"] .fc2-led-title { color: var(--fc2-fg-2); }
.fc2-led-row[data-flash="true"] { animation: fc2-led-flash 2.4s var(--fc2-ease); }
@keyframes fc2-led-flash { 0%, 40% { background: var(--fc2-sel); } 100% { background: transparent; } }
.fc2-led-main { display: grid; grid-template-columns: 44px minmax(0, 1fr) auto 96px minmax(0, 148px); gap: 10px; align-items: center; width: 100%; min-height: 36px; padding: 6px 12px; border: 0; background: none; color: inherit; font: inherit; font-size: var(--fc2-t13); text-align: left; cursor: pointer; }
.fc2-led-main:hover { background: var(--fc2-bg-2); }
.fc2-led-main:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
.fc2-led-time, .fc2-led-actor, .fc2-led-repo { color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-variant-numeric: tabular-nums; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fc2-led-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fc2-led-why { color: var(--fc2-fg-1); }
.fc2-led-badges { display: inline-flex; gap: 4px; }
.fc2-led-detail { display: flex; flex-direction: column; gap: 12px; padding: 8px 12px 14px 66px; font-size: var(--fc2-t13); }
.fc2-led-pager { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 8px; padding: 10px 12px; }
.fc2-led-composer { display: flex; flex-direction: column; gap: 10px; padding: 12px 16px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-led-composer[data-mode="override"] { border-color: color-mix(in srgb, var(--fc2-warn) 55%, var(--fc2-line-2)); }
.fc2-led-guard { align-items: center; padding: 6px 8px; border: 1px solid color-mix(in srgb, var(--fc2-warn) 55%, var(--fc2-line-2)); border-radius: var(--fc2-r2); }
.fc2-led-guard-msg { flex: 1 1 auto; font-weight: 600; }
.fc2-led-guard [data-action="modal-discard"] { border-color: color-mix(in srgb, var(--fc2-bad) 55%, transparent); color: var(--fc2-bad); }
.fc2-led-target { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.fc2-led-kind, .fc2-led-ev { display: flex; flex-direction: column; gap: 6px; margin: 0; padding: 0; border: 0; min-width: 0; }
.fc2-led-kind { flex-direction: row; flex-wrap: wrap; gap: 6px 16px; }
.fc2-led-ev-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 2fr) auto; gap: 6px; }
.fc2-led-ev[aria-invalid="true"] .fc2-in { border-color: var(--fc2-bad); }
.fc2-led-ev > .fc2-btn { align-self: flex-start; }
.fc2-led .fc2-check { display: inline-flex; align-items: center; gap: 6px; min-height: 24px; font-size: var(--fc2-t13); }
/* A flagged row's finding line: what is wrong in words, whether a correction closes it, and the way to act. */
.fc2-led-finding { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; padding: 0 12px 8px 66px; }
.fc2-led-finding-text { flex: 1 1 280px; min-width: 0; margin: 0; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; text-wrap: pretty; }
/* The composer opened from a row sits in that row, on the title column. */
.fc2-led-row[data-composing="true"] { background: color-mix(in srgb, var(--fc2-bg-2) 62%, transparent); }
.fc2-led-row > .fc2-led-composer { max-width: 720px; margin: 0 12px 12px 66px; }
.fc2-led-draft { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; }
.fc2-led-draft .fc2-help { flex: 1 1 260px; margin: 0; }
.fc2-led-draft .fc2-help .fc2-nav-link { display: inline; min-height: 0; }
.fc2-led-draft-status { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 8px; margin: 0; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-led-sources { display: flex; flex-wrap: wrap; align-items: center; gap: 0 12px; margin: 0; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 20px; }
.fc2-led-sources > span { display: inline-flex; align-items: center; gap: 4px; }
.fc2-led-ev-row[data-drafted="true"] { row-gap: 2px; }
.fc2-led-prov { grid-column: 1 / -1; display: flex; flex-wrap: wrap; align-items: center; gap: 2px 6px; margin: 0 0 4px; padding-left: 8px; border-left: 2px solid color-mix(in srgb, var(--fc2-info) 55%, var(--fc2-line)); color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 20px; }
@media (forced-colors: active) { .fc2-led-prov { border-color: CanvasText; } }
.fc2-led-prov-h { font-weight: 600; color: var(--fc2-fg-0); }
.fc2-led-prov q { min-width: 0; color: var(--fc2-fg-0); overflow-wrap: anywhere; quotes: "\\201C" "\\201D"; }
.fc2-led-unv-group { display: flex; flex-direction: column; gap: 6px; }
.fc2-led-unv-group > :is(h4, p) { margin: 0; }
.fc2-led-unv { display: flex; flex-direction: column; gap: 4px; margin: 0; padding: 0; list-style: none; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-led-unv-reason { color: var(--fc2-fg-2); }
.fc2-led-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
.fc2-led-foot .fc2-help { margin: 0; }
@container (max-width: 720px) {
  .fc2-led-main { grid-template-columns: 44px minmax(0, 1fr) auto; }
  .fc2-led-actor, .fc2-led-repo { display: none; }
  .fc2-led-detail { padding-left: 12px; }
  .fc2-led-finding { padding-left: 12px; }
  .fc2-led-row > .fc2-led-composer { margin-left: 12px; }
  /* Narrow: the key keeps a readable width; its value takes the next line. */
  .fc2-led-ev-row { grid-template-columns: minmax(0, 1fr) auto; }
  .fc2-led-ev-row > .fc2-in:nth-of-type(2) { grid-column: 1 / -1; grid-row: 2; }
  .fc2-led-ev-row > .fc2-led-prov { grid-row: 3; }
}
@media (prefers-reduced-motion: reduce) { .fc2-led-row[data-flash="true"] { animation: none; background: var(--fc2-sel); } }
@media (forced-colors: active) { .fc2-led-row[data-flash="true"] { outline: 2px solid Highlight; outline-offset: -2px; } }

/* == fc2:insights == */
.fc2-ins { display: flex; flex-direction: column; gap: 16px; }
.fc2-ins-head { display: flex; flex-direction: column; gap: 2px; }
.fc2-ins-title { margin: 0; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; }
.fc2-ins-h { margin: 0; font-size: var(--fc2-t13); font-weight: 600; line-height: 20px; }
.fc2-ins-policy { margin: 0; font-size: var(--fc2-t13); color: var(--fc2-fg-1); }
.fc2-ins-policy .fc2-link { display: inline; min-height: 0; }
.fc2-ins-scope { display: flex; flex-direction: column; gap: 12px; padding: 16px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); }
.fc2-ins-scope > .fc2-content { display: flex; flex-direction: column; gap: 16px; }
.fc2-ins-scope > .fc2-btn { align-self: flex-start; }
.fc2-ins-scope-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
.fc2-ins-scope-head .fc2-ins-h { flex: 1 1 auto; }
.fc2-ins-scope-head > .fc2-seg { flex-wrap: wrap; }
.fc2-ins-tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(176px, 100%), 1fr)); gap: 12px; }
.fc2-ins-tile { display: flex; flex-direction: column; gap: 4px; min-width: 0; padding: 12px 14px 10px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-ins-tile-h { margin: 0; color: var(--fc2-fg-1); font-size: var(--fc2-t12); font-weight: 500; line-height: 16px; }
.fc2-ins-val { margin: 0; font-size: var(--fc2-t18); font-weight: 600; line-height: 24px; letter-spacing: -.012em; font-variant-numeric: tabular-nums; }
.fc2-ins-delta, .fc2-ins-frac { margin: 0; font-size: var(--fc2-t11); line-height: 16px; font-variant-numeric: tabular-nums; }
.fc2-ins-spark { display: block; width: 100%; height: 52px; margin-top: auto; color: var(--fc2-fg-0); overflow: visible; }
.fc2-ins-base { stroke: var(--fc2-line); stroke-width: 1; vector-effect: non-scaling-stroke; }
.fc2-ins-line { fill: none; stroke: currentColor; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; vector-effect: non-scaling-stroke; }
.fc2-ins-dot { fill: currentColor; }
.fc2-ins-sec { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; }
.fc2-ins-sec > div { align-self: stretch; overflow-x: auto; }
.fc2-ins-sec > .fc2-btn { white-space: normal; text-align: left; }
.fc2-ins-table { width: 100%; border-collapse: collapse; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-ins-table th, .fc2-ins-table td { padding: 6px 10px; border-bottom: 1px solid var(--fc2-line); text-align: left; white-space: nowrap; }
.fc2-ins-table thead th { color: var(--fc2-fg-2); font-weight: 500; }
.fc2-ins-table tbody th { font-weight: 500; }
.fc2-ins-table .fc2-num { text-align: right; font-variant-numeric: tabular-nums; }
@media (forced-colors: active) { .fc2-ins-tile, .fc2-ins-scope { border-color: CanvasText; } .fc2-ins-line { stroke: CanvasText; } .fc2-ins-dot { fill: CanvasText; } }
.fc2-ins-perf { display: flex; flex-direction: column; gap: 10px; min-width: 0; padding-top: 12px; border-top: 1px solid var(--fc2-line); }
.fc2-ins-pgroup { display: flex; flex-direction: column; min-width: 0; }
.fc2-ins-pgroup-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; }
.fc2-ins-pgroup-head > .fc2-ins-h { flex: 1 1 auto; }
.fc2-ins-pgroup-head .fc2-in { max-width: 100%; }
.fc2-ins-legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 0; font-size: var(--fc2-t12); color: var(--fc2-fg-1); }
.fc2-ins-key { display: inline-flex; align-items: center; gap: 6px; }
.fc2-ins-key > svg { flex: none; overflow: visible; }
.fc2-ins-trace[data-trace="median"] { --fc2-ins-c: var(--fc2-fg-0); }
.fc2-ins-trace[data-trace="p90"], .fc2-ins-p90 { --fc2-ins-c: color-mix(in srgb, var(--fc2-info) 70%, var(--fc2-fg-0)); }
.fc2-ins-period { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; margin: 0; }
.fc2-ins-selbar .fc2-btn { white-space: normal; text-align: left; }
.fc2-ins-selbar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; padding: 6px 10px; border-radius: var(--fc2-r2); background: var(--fc2-sel); font-size: var(--fc2-t12); }
.fc2-ins-prow { display: grid; grid-template-columns: minmax(180px, 230px) minmax(0, 1fr); align-items: start; gap: 4px 16px; padding: 10px 0; border-top: 1px solid var(--fc2-line); }
.fc2-ins-pstat { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.fc2-ins-pstat > p { margin: 0; }
.fc2-ins-pval { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; font-variant-numeric: tabular-nums; }
.fc2-ins-p90 { color: var(--fc2-ins-c); font-size: var(--fc2-t12); font-weight: 500; }
.fc2-ins-def { text-wrap: pretty; }
.fc2-ins-pplot { min-width: 0; }
.fc2-ins-plot { display: block; width: 100%; height: 72px; overflow: visible; border-radius: var(--fc2-r1); }
.fc2-ins-plot:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: 2px; }
.fc2-ins-trace { color: var(--fc2-ins-c); }
.fc2-ins-tline { fill: none; stroke: currentColor; stroke-width: 2; stroke-linejoin: round; vector-effect: non-scaling-stroke; }
.fc2-ins-trace[data-trace="p90"] .fc2-ins-tline { stroke-dasharray: 5 4; }
.fc2-ins-tdot { fill: none; stroke: currentColor; stroke-width: 6; stroke-linecap: round; vector-effect: non-scaling-stroke; }
.fc2-ins-trace[data-trace="p90"] .fc2-ins-tdot { stroke-width: 5; stroke-linecap: square; }
.fc2-ins-gap { fill: none; stroke: var(--fc2-fg-2); stroke-width: 2; stroke-dasharray: 2 3; vector-effect: non-scaling-stroke; }
.fc2-ins-selband { fill: var(--fc2-sel); stroke: var(--fc2-focus); stroke-width: 1; vector-effect: non-scaling-stroke; }
.fc2-ins-hit { fill: transparent; cursor: pointer; }
.fc2-ins-hit:hover { fill: var(--fc2-bg-2); }
.fc2-ins-axis { position: relative; height: 16px; margin-top: 2px; color: var(--fc2-fg-2); font-size: var(--fc2-t11); line-height: 16px; font-variant-numeric: tabular-nums; }
.fc2-ins-axis > span { position: absolute; top: 0; transform: translateX(-50%); white-space: nowrap; }
.fc2-ins-axis > span[data-edge="start"] { transform: none; }
.fc2-ins-axis > span[data-edge="end"] { transform: translateX(-100%); }
.fc2-ins-none { margin: 0; }
@container (max-width: 640px) { .fc2-ins-prow { grid-template-columns: minmax(0, 1fr); } }
@container (max-width: 420px) { .fc2-ins-axis > span:not([data-edge]) { display: none; } }
@media (forced-colors: active) { .fc2-ins-trace { color: CanvasText; } .fc2-ins-selband { fill: Highlight; } }

/* == fc2:repos == */
.fc2-repos-tab { display: flex; flex-direction: column; gap: 16px; padding-top: 12px; font-size: var(--fc2-t13); color: var(--fc2-fg-0); }
.fc2-repos-nav { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; }
.fc2-repos-tab .fc2-sub { margin: 0; }
.fc2-repos { display: flex; flex-direction: column; gap: 12px; }
.fc2-repos > .fc2-content { display: flex; flex-direction: column; gap: 12px; }
.fc2-repos-tab .fc2-link { display: inline; padding: 0; border: 0; background: none; color: var(--fc2-info); font: inherit; text-decoration: underline; text-underline-offset: 3px; cursor: pointer; }
.fc2-repos-tab .fc2-link:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: 2px; }
:is(.fc2-repo, .fc2-repos-tab .fc2-card) { border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-repo-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 12px 16px; border-bottom: 1px solid var(--fc2-line); }
.fc2-repo-id { flex: 1 1 220px; min-width: 0; }
.fc2-repo-t { margin: 0; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; overflow-wrap: anywhere; }
.fc2-repo-id .fc2-help { margin: 2px 0 0; }
.fc2-repo-trust { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; min-width: 0; }
.fc2-repo-acts { display: flex; flex-wrap: wrap; gap: 6px; }
.fc2-pol { display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 12px 16px; margin: 0; padding: 12px 16px; }
.fc2-pol dt { font-size: var(--fc2-t12); line-height: 16px; color: var(--fc2-fg-2); }
.fc2-pol dd { margin: 2px 0 0; min-width: 0; }
.fc2-pol-v { display: inline-flex; flex-wrap: wrap; align-items: baseline; gap: 2px 6px; }
.fc2-pol-eff { font-weight: 500; overflow-wrap: anywhere; }
.fc2-pol-src { font-size: var(--fc2-t11); color: var(--fc2-fg-2); }
.fc2-pol-v[data-source="repo"] .fc2-pol-src { color: color-mix(in srgb, var(--fc2-info) 70%, var(--fc2-fg-0)); }
.fc2-repos-tab .fc2-drawer { display: flex; flex-direction: column; gap: 12px; margin: 0; padding: 12px 16px; border: 0; border-top: 1px solid var(--fc2-line); }
.fc2-repos-tab .fc2-drawer-head { display: flex; align-items: center; gap: 8px; }
.fc2-repos-tab .fc2-drawer-t { flex: 1; margin: 0; font-size: var(--fc2-t13); font-weight: 600; }
.fc2-repos-tab .fc2-drawer-sub { margin: 0 0 4px; font-size: var(--fc2-t12); font-weight: 500; color: var(--fc2-fg-1); }
.fc2-repos-tab .fc2-drawer .fc2-note { display: flex; align-items: center; gap: 6px; margin: 0; }
.fc2-repos-tab .fc2-note[data-tone="warn"] { border-color: color-mix(in srgb, var(--fc2-tone) 45%, transparent); background: color-mix(in srgb, var(--fc2-tone) 10%, transparent); color: var(--fc2-fg-0); }
.fc2-repos-tab .fc2-cmds, .fc2-repos-tab .fc2-diff-l, .fc2-repos-tab .fc2-vp-adv, .fc2-repos-tab .fc2-vp-members, .fc2-repos-tab .fc2-doc { display: flex; flex-direction: column; gap: 4px; margin: 0; padding: 0; list-style: none; }
.fc2-repos-tab .fc2-diff { padding: 8px 12px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r2); background: var(--fc2-bg-2); }
.fc2-repos-tab .fc2-diff-h { margin: 0 0 6px; font-size: var(--fc2-t12); font-weight: 500; }
.fc2-repos-tab .fc2-diff-l li { display: flex; align-items: baseline; gap: 8px; }
.fc2-repos-tab .fc2-diff-sign { width: 12px; flex: none; font-weight: 600; text-align: center; }
.fc2-repos-tab .fc2-diff-l li[data-op="added"] .fc2-diff-sign { color: color-mix(in srgb, var(--fc2-ok) 80%, var(--fc2-fg-0)); }
.fc2-repos-tab .fc2-diff-l li[data-op="removed"] .fc2-diff-sign { color: color-mix(in srgb, var(--fc2-bad) 72%, var(--fc2-fg-0)); }
.fc2-repos-tab .fc2-drawer-acts { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 12px 16px; }
.fc2-audit, .fc2-add-repo, .fc2-add-repo-body { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; }
.fc2-audit-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; }
.fc2-audit .fc2-help, .fc2-add-repo-body .fc2-help { margin: 0; }
.fc2-add-repo-body { padding: 12px 16px; border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); }
.fc2-repos-tab .fc2-form-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 12px 16px; margin: 0; padding: 0; border: 0; min-width: 0; }
.fc2-repos-tab .fc2-form-grid .fc2-in { width: 100%; }
.fc2-repos-tab .fc2-field[data-dirty="true"] .fc2-in { border-color: var(--fc2-info); }
.fc2-repos-tab .fc2-changed { font-weight: 600; color: var(--fc2-fg-0); }
.fc2-repos-tab .fc2-savebar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 8px 12px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r2); background: var(--fc2-bg-2); }
.fc2-repos-tab .fc2-savebar[data-guard="true"] { border-color: color-mix(in srgb, var(--fc2-warn) 55%, transparent); background: color-mix(in srgb, var(--fc2-warn) 10%, transparent); }
.fc2-repos-tab .fc2-savebar-t { flex: 1; min-width: 0; color: var(--fc2-fg-1); }
.fc2-repos-tab .fc2-savebar[data-guard="true"] .fc2-savebar-t { font-weight: 600; color: var(--fc2-fg-0); }
.fc2-policy > .fc2-content { display: flex; flex-direction: column; gap: 12px; }
.fc2-policy-lead { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
.fc2-policy-lead .fc2-sub { flex: 1; }
.fc2-repos-tab .fc2-card { display: flex; flex-direction: column; flex-wrap: nowrap; align-items: stretch; gap: 10px; padding: 12px 16px; }
.fc2-repos-tab .fc2-card-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.fc2-repos-tab .fc2-card-t { flex: 1; margin: 0; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; }
.fc2-repos-tab .fc2-card .fc2-pol { padding: 0; }
.fc2-repos-tab .fc2-tbl { width: 100%; border-collapse: collapse; font-size: var(--fc2-t13); }
.fc2-repos-tab .fc2-tbl :is(th, td) { padding: 6px 8px; border-bottom: 1px solid var(--fc2-line); text-align: left; vertical-align: top; }
.fc2-repos-tab .fc2-tbl thead th { font-size: var(--fc2-t12); font-weight: 500; color: var(--fc2-fg-2); }
.fc2-repos-tab .fc2-tbl tbody th { font-weight: 500; }
.fc2-repos-tab .fc2-vp { display: flex; flex-direction: column; gap: 8px; }
.fc2-repos-tab .fc2-vp .fc2-note { display: flex; align-items: center; gap: 6px; margin: 0; }
.fc2-repos-tab .fc2-vp-adv li { font-size: var(--fc2-t12); color: var(--fc2-fg-1); }
.fc2-repos-tab .fc2-vp-members li, .fc2-repos-tab .fc2-doc li { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; }
.fc2-repos-tab .fc2-doc-tally { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 0; }
.fc2-repos-tab .fc2-doc li { min-height: 24px; }
/* A card's Specialist reviewers drawer: reviewer rows, the inline form, the save confirmation. */
.fc2-rv-editor, .fc2-rv-set { display: flex; flex-direction: column; gap: 12px; margin: 0; padding: 0; border: 0; min-width: 0; }
.fc2-repos-tab .fc2-drawer :is(.fc2-help, .fc2-err) { margin: 0; }
.fc2-rv-list { display: flex; flex-direction: column; gap: 16px; margin: 0; padding: 0; list-style: none; }
.fc2-rv { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.fc2-rv-head { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 10px; min-height: 24px; }
.fc2-rv-name { font-weight: 600; overflow-wrap: anywhere; }
.fc2-rv-role { color: var(--fc2-fg-1); }
.fc2-rv-acts { display: flex; flex-wrap: wrap; gap: 6px; margin-left: auto; }
.fc2-rv-brief { margin: 0; color: var(--fc2-fg-1); white-space: pre-wrap; overflow-wrap: anywhere; text-wrap: pretty; }
.fc2-rv-brief[data-clamp="true"] { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.fc2-rv[data-draft="removed"] .fc2-rv-name { color: var(--fc2-fg-2); text-decoration: line-through; }
.fc2-rv-form { display: flex; flex-direction: column; gap: 12px; margin: 0; padding: 0; border: 0; min-width: 0; }
.fc2-rv-form .fc2-in { box-sizing: border-box; width: 100%; }
.fc2-rv-form textarea.fc2-in { min-height: 132px; }
.fc2-rv-pair { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(200px, 100%), 1fr)); gap: 12px 16px; }
.fc2-rv-id { min-height: 30px; display: flex; align-items: center; }
.fc2-repos-tab .fc2-drawer .fc2-rv-conflict { flex-wrap: wrap; gap: 6px 8px; padding: 8px 12px; }
.fc2-rv-conflict > p { flex: 1 1 100%; margin: 0; text-wrap: pretty; overflow-wrap: anywhere; }
.fc2-rv-remote { font-weight: 600; white-space: nowrap; color: color-mix(in srgb, var(--fc2-warn) 60%, var(--fc2-fg-0)); }
.fc2-rv-changes { display: flex; flex-direction: column; gap: 2px; flex: 1 1 100%; margin: 0; padding: 0; list-style: none; color: var(--fc2-fg-0); }
.fc2-repos-tab .fc2-savebar[data-guard="true"] > p { flex: 1 1 100%; margin: 0; text-wrap: pretty; }
@container (max-width: 640px) { .fc2-repo-head, .fc2-pol, .fc2-repos-tab .fc2-drawer { padding-left: 12px; padding-right: 12px; } }

/* == fc2:settings == */
.fc2-settings { max-width: 640px; color: var(--fc2-fg-0); font-size: var(--fc2-t13); }
.fc2-settings .fc2-sub { margin: 0; font-size: var(--fc2-t13); line-height: 20px; color: var(--fc2-fg-1); }
.fc2-settings a.fc2-btn, .fc2-repos-tab a.fc2-btn { text-decoration: none; }

/* == fc2:rail == */
.fc2-nav-link { display: inline-flex; align-items: center; gap: 4px; min-height: 24px; color: var(--ui-accent); font-size: var(--fc2-t12); font-weight: 500; text-decoration: none; }
.fc2-nav-link:hover { text-decoration: underline; }
.fc2-nav-arrow { flex: none; font-size: var(--fc2-t12); line-height: 1; }
.fc2-nav-row { display: flex; align-items: center; gap: 8px; min-width: 0; min-height: 32px; padding: 4px 8px; border-radius: var(--fc2-r2); color: var(--fc2-fg-0); font-size: var(--fc2-t13); text-decoration: none; transition: background-color var(--fc2-dur) var(--fc2-ease); }
button.fc2-nav-row { width: 100%; border: 0; background: none; font: inherit; font-size: var(--fc2-t13); text-align: left; cursor: pointer; }
.fc2-nav-row:hover { background: var(--fc2-bg-2); }
.fc2-nav-row > .fc2-nav-arrow { margin-left: auto; color: var(--fc2-fg-2); }
.fc2-nav-title { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
:is(.fc2-rail, .fc2-pop, .fc2-yt) a.fc2-btn { text-decoration: none; align-self: flex-start; }
:is(.fc2-nav-link, .fc2-nav-row, .fc2-urow, .fc2-rws-toggle, .fc2-rws-menu-item):focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
/* The gutter is reserved, so opening or closing a block never moves the header controls when the rail starts or stops
   scrolling. */
.fc2-rail { height: 100%; overflow: auto; scrollbar-gutter: stable; color: var(--fc2-fg-0); font-size: var(--fc2-t13); line-height: 20px; }
/* Green only for passed or done: links, running timers and the spinner are neutral in the rail (a host info colour
   still applies; the accent never stands in for it). */
.fc2-rail { --fc2-info: var(--ui-info, var(--fc2-fg-1)); }
/* Level shapes (owner-approved Workstream and Unit cards): neutral base-mix edges, rules, focus and head plate over
   paper (the sidebar background). Only a head carries a status fill; bodies and stage trays stay paper. */
.fc2-rail { --fc2-focus: var(--ui-base, var(--fc2-fg-0)); --fc2-edge: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 23%, transparent); --fc2-rail-bg: var(--ui-bg-sidebar, var(--ui-chat-surface-background)); }
.fc2-rail { --fc2-ws-edge: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 30%, var(--fc2-rail-bg)); --fc2-ws-head: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 8%, var(--fc2-rail-bg)); --fc2-ws-mark: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 65%, var(--fc2-rail-bg)); --fc2-hair: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 14%, transparent); }
/* Rail words in a served tone read at AA on the light and dark hosts: about half tone, half text. */
.fc2-rail .fc2-badge, .fc2-rail .fc2-seg-n[data-need="true"] { color: color-mix(in srgb, var(--fc2-tone) 53%, var(--fc2-fg-0)); }
.fc2-rail .fc2-seg-n[data-need="true"] { --fc2-tone: var(--fc2-warn); }
.fc2-rail .fc2-nav-link { text-decoration: underline; text-decoration-color: color-mix(in srgb, var(--ui-base, var(--fc2-fg-0)) 45%, transparent); text-underline-offset: 3px; }
.fc2-rail :is(.fc2-link, .fc2-nav-link) { color: var(--fc2-fg-0); }
.fc2-rail .fc2-timer[data-live="true"] { color: var(--fc2-fg-1); }
.fc2-rail-head { position: sticky; top: 0; z-index: 2; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; min-width: 0; padding: 6px 8px; border-bottom: 1px solid var(--fc2-line); background: var(--ui-bg-sidebar, var(--ui-chat-surface-background)); }
.fc2-rail-list { min-width: 0; padding: 7px 8px 24px; }
.fc2-rail-calm { margin: 0 0 8px; padding: 8px 12px; color: var(--fc2-fg-1); }
.fc2-rail-calm[data-note="needs"] { margin-bottom: 4px; padding: 2px 12px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-rail-more { margin: 4px 8px; }
.fc2-rail .fc2-state { padding: 24px 12px; }
/* Pinned, it masks what scrolls under it: a 7px rail-coloured ring, its rounded corners squared off by four sideways
   copies so no card outline or head peeks out under its corners. */
.fc2-needs { position: sticky; top: var(--fc2-head-h, 0px); z-index: 1; max-height: calc(var(--fc2-rail-h, 100vh) / 2); overflow-y: auto; overscroll-behavior: contain; margin: 0 0 7px; padding: 4px; border: 1px solid color-mix(in srgb, var(--fc2-warn) 40%, transparent); border-radius: var(--fc2-r3); background: color-mix(in srgb, var(--fc2-warn) 8%, var(--fc2-rail-bg)); box-shadow: 0 0 0 7px var(--fc2-rail-bg), -9px 0 0 7px var(--fc2-rail-bg), 9px 0 0 7px var(--fc2-rail-bg), -15px 0 0 7px var(--fc2-rail-bg), 15px 0 0 7px var(--fc2-rail-bg); }
.fc2-rail-list :not(.fc2-needs, .fc2-needs *) { scroll-margin-top: calc(var(--fc2-head-h, 0px) + var(--fc2-needs-h, 0px) + 7px); }
.fc2-needs-h { margin: 0; padding: 4px 8px 2px; color: color-mix(in srgb, var(--fc2-warn) 48%, var(--fc2-fg-0)); font-size: var(--fc2-t12); font-weight: 600; line-height: 16px; }
.fc2-rail-head > .fc2-nav-link { margin-left: auto; flex: none; }
.fc2-rail-scope { display: flex; min-width: 0; }
.fc2-rail-scope > .fc2-seg { border-color: transparent; background: none; }
.fc2-rail-scope .fc2-seg-btn { font-weight: 400; }
.fc2-rail .fc2-seg-btn:disabled { opacity: .55; cursor: default; }
.fc2-rail .fc2-seg-btn:disabled:hover { color: var(--fc2-fg-2); }
.fc2-seg-n[data-need="true"] { display: inline-flex; align-items: center; gap: 3px; color: color-mix(in srgb, var(--fc2-warn) 60%, var(--fc2-fg-0)); }
.fc2-rail-hint { flex: 1 0 100%; margin: 0; color: var(--fc2-fg-2); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-rail-group { margin: 0; padding: 8px 8px 2px; color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-weight: 600; line-height: 16px; list-style: none; }
.fc2-needs .fc2-rail-group { padding: 6px 8px 0; font-weight: 500; }
/* The shared inbox item, variant="rail": flat inside the Needs you stack; ActionControl density="compact". */
.fc2-needs .fc2-items { gap: 6px; }
.fc2-item[data-variant="rail"] { min-width: 0; padding: 0; border: 0; border-radius: var(--fc2-r2); background: none; }
.fc2-item[data-variant="rail"] .fc2-item-main { grid-template-columns: minmax(0, 1fr); }
.fc2-item[data-variant="rail"] .fc2-item-head { gap: 8px; min-height: 28px; padding: 4px 8px; }
.fc2-item[data-variant="rail"] .fc2-item-head > .fc2-tone { margin-top: 5px; }
.fc2-item[data-variant="rail"] :is(.fc2-item-title, .fc2-item-sub, .fc2-item-context, .fc2-help, .fc2-err) { overflow-wrap: anywhere; }
.fc2-item[data-variant="rail"] .fc2-item-sub { font-size: var(--fc2-t12); line-height: 16px; color: var(--fc2-fg-2); }
.fc2-item-reason { margin: 0; padding: 0 8px 2px 27px; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; overflow-wrap: anywhere; }
.fc2-item[data-variant="rail"] .fc2-item-act { flex-direction: row; flex-wrap: wrap; align-items: flex-start; gap: 6px 8px; min-width: 0; max-width: none; padding: 2px 8px 6px 27px; }
.fc2-item[data-variant="rail"] .fc2-item-act > :is(.fc2-confirm, [data-confirmation="hold_or_sha"], [data-state="disabled"]) { flex: 1 1 100%; }
.fc2-item[data-variant="rail"] .fc2-item-body { gap: 10px; margin: 0; padding: 0 8px 6px 27px; border-top: 0; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-item[data-variant="rail"] .fc2-item-context { margin: 0; }
.fc2-item[data-variant="rail"] .fc2-item-meta { padding: 0; }
.fc2-item[data-variant="rail"] .fc2-confirm { padding: 2px 0 4px; border: 0; background: none; }
/* An opened rail item: its intervention card (the row's head carries the headline in full), one step tighter. */
.fc2-item[data-variant="rail"] .fc2-iv { gap: 14px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-item[data-variant="rail"] .fc2-iv-opts { gap: 8px; }
.fc2-item[data-variant="rail"] .fc2-iv-resp { gap: 6px; }
/* An opened rail item's actions sit in its card, after the brief, aligned with it. */
.fc2-item[data-variant="rail"] .fc2-iv .fc2-item-act { padding: 0; }
/* An open item reads as one block, as an open unit does: the same tint, nothing else. */
.fc2-item[data-variant="rail"][data-open="true"] { margin: 2px 0 6px; background: color-mix(in srgb, var(--fc2-bg-2) 62%, transparent); }
.fc2-item[data-variant="rail"] .fc2-iv-more .fc2-disc-body:not([hidden]) { padding: 2px 0 8px; }
.fc2-item[data-variant="rail"] .fc2-report--prose { padding: 8px 10px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-item[data-variant="rail"] .fc2-iv-state > .fc2-tone { height: 16px; }
.fc2-act[data-density="compact"] { gap: 4px; align-items: stretch; }
.fc2-act[data-density="compact"] > .fc2-btn { align-self: flex-start; }
.fc2-act[data-density="compact"] > .fc2-act-row { align-items: center; gap: 4px 12px; }
.fc2-act[data-density="compact"] .fc2-help { margin: 0; }
.fc2-act[data-density="compact"].fc2-confirm { gap: 8px; }
.fc2-act[data-density="compact"] :is(.fc2-in, textarea.fc2-in) { width: 100%; }
.fc2-act[data-density="compact"] textarea.fc2-in { min-height: 56px; }
.fc2-act-alt { align-self: flex-start; font-size: var(--fc2-t12); font-weight: 400; }
.fc2-rail .fc2-btn[aria-busy="true"] { cursor: progress; }
.fc2-needs-fold { display: flex; flex-direction: column; align-items: flex-start; gap: 0; padding: 2px 8px 2px 27px; list-style: none; }
.fc2-needs-fold .fc2-link { font-size: var(--fc2-t12); }
.fc2-handled { margin: 0 0 4px; padding: 0 4px; }
.fc2-handled .fc2-disc-btn { color: var(--fc2-fg-1); font-size: var(--fc2-t12); font-weight: 600; }
.fc2-handled .fc2-disc-body { padding: 2px 0 4px; }
.fc2-handled-list { gap: 2px; }
/* Maintenance · N: the Being handled disclosure, one step quieter. */
.fc2-handled[data-lane="maintenance"] .fc2-disc-btn { color: var(--fc2-fg-2); font-weight: 500; }
.fc2-item[data-lane="maintenance"] .fc2-item-title { font-weight: 500; color: var(--fc2-fg-1); }
/* A workstream card: a 10px outline spending 4px of the rail gutter (unit cards keep their width), 14px of clear rail
   between cards, then a head plate with a neutral start mark over a paper body. */
.fc2-rws { margin: 14px -4px 0; border: 1px solid var(--fc2-ws-edge); border-radius: var(--fc2-r3); }
.fc2-rws-cap { position: relative; padding: 5px 5px 7px 4px; border-radius: 9px 9px 0 0; background: var(--fc2-ws-head); }
.fc2-rws-cap:last-child { padding-block: 2px 5px; border-radius: 9px; }
.fc2-rws-cap::before { content: ""; position: absolute; left: 0; top: 8px; bottom: 8px; width: 4px; border-radius: 0 3px 3px 0; background: var(--fc2-ws-mark); }
/* The head carries the served status (never derived): needs_you amber, attention red, done a quiet green; light / dark. */
.fc2-rws[data-status="needs_you"] > .fc2-rws-cap { background: light-dark(color-mix(in srgb, var(--fc2-warn) 11%, var(--fc2-ws-head)), color-mix(in srgb, var(--fc2-warn) 14%, var(--fc2-ws-head))); }
.fc2-rws[data-status="attention"] > .fc2-rws-cap { background: light-dark(color-mix(in srgb, var(--fc2-bad) 6%, var(--fc2-ws-head)), color-mix(in srgb, var(--fc2-bad) 10%, var(--fc2-ws-head))); }
.fc2-rws[data-status="done"] > .fc2-rws-cap { background: light-dark(color-mix(in srgb, var(--fc2-ok) 5%, var(--fc2-ws-head)), color-mix(in srgb, var(--fc2-ok) 6%, var(--fc2-ws-head))); }
.fc2-rws-head { display: flex; align-items: flex-start; gap: 2px; }
.fc2-rws-title { flex: 1 1 auto; min-width: 0; margin: 0; font-size: 16px; }
.fc2-rws-toggle { display: flex; align-items: flex-start; gap: 6px; width: 100%; min-height: 28px; padding: 4px 4px 4px 6px; border: 0; border-radius: var(--fc2-r2); background: none; color: var(--fc2-fg-0); font: inherit; font-weight: 700; line-height: 21px; letter-spacing: -.25px; text-align: left; cursor: pointer; }
.fc2-rws-toggle:hover { background: var(--fc2-bg-2); }
.fc2-rws-toggle > .fc2-chev { margin-top: 4px; color: var(--fc2-fg-2); }
.fc2-rws-name { min-width: 0; overflow-wrap: anywhere; }
/* The served status · reason (a flat word, its tone glyph or a collapsed workstream's one spinner in the gutter under
   the chevron) and Units x/y at the end, open or collapsed; a long reason wraps in its row. Words on a tinted head mix
   less tone than the rail's 53% so they stay AA (about 5.6:1 or more) over the amber, red and green plates. */
.fc2-rws-meta { position: relative; display: flex; flex-wrap: wrap; align-items: center; gap: 2px 6px; min-width: 0; min-height: 18px; padding: 0 5px 0 26px; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; font-variant-numeric: tabular-nums; }
.fc2-rws-meta > .fc2-badge { flex: 0 1 auto; min-width: 0; height: auto; padding: 0; border: 0; background: none; color: color-mix(in srgb, var(--fc2-tone) 40%, var(--fc2-fg-0)); font-size: inherit; font-weight: 600; white-space: normal; }
.fc2-rws-meta > .fc2-badge > .fc2-g { position: absolute; left: 7.5px; top: 2.5px; }
.fc2-rws-count { margin-left: auto; white-space: nowrap; }
.fc2-rws-count > b { color: var(--fc2-fg-0); font-weight: 600; }
.fc2-rws-menu-wrap { position: relative; display: flex; flex-direction: column; align-items: flex-end; flex: none; }
.fc2-rws-menu-wrap:has(> .fc2-rws-confirm) { flex: 1 1 100%; }
.fc2-rws-menu-btn { min-width: 28px; padding: 1px 4px; color: var(--fc2-fg-2); }
.fc2-rws-menu { position: absolute; top: 28px; right: 0; z-index: 5; display: flex; flex-direction: column; min-width: 200px; padding: 4px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r3); background: var(--ui-bg-elevated, var(--ui-chat-surface-background)); box-shadow: 0 4px 12px light-dark(color-mix(in srgb, var(--ui-text-primary) 14%, transparent), color-mix(in srgb, var(--ui-bg-sidebar, var(--ui-bg-chrome)) 42%, transparent)); }
.fc2-rws-menu-item { min-height: 28px; padding: 4px 8px; border: 0; border-radius: var(--fc2-r2); background: none; color: var(--fc2-fg-0); font: inherit; font-size: var(--fc2-t13); text-align: left; cursor: pointer; }
.fc2-rws-menu-item:hover { background: var(--fc2-bg-2); }
.fc2-rws-head:has(.fc2-rws-confirm) { flex-wrap: wrap; }
.fc2-rws-confirm { align-self: stretch; margin: 4px 0; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-rws-sum { margin: 0; padding: 0 8px 4px 30px; color: var(--fc2-fg-2); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-frame { display: flex; flex-wrap: wrap; gap: 0 6px; margin: 0; padding: 0 8px 4px 30px; list-style: none; color: var(--fc2-fg-2); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-frame li + li::before { content: "\\2192"; margin-right: 6px; }
/* The paper body: unit cards 3px inside the outline (the gutter the card spent), the Decisions foot full width. */
.fc2-rws-body { padding: 3px 3px 6px; }
.fc2-rws-units { margin: 0; padding: 0; list-style: none; }
/* Done · N: the trailing group of served merged / closed units, a quiet disclosure under the rest. */
.fc2-rws-body .fc2-done { margin-top: 4px; }
.fc2-rws-body .fc2-done .fc2-disc-btn { width: 100%; min-height: 26px; padding: 0 7px; color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-weight: 600; }
.fc2-rws-body .fc2-done .fc2-disc-body { padding: 0; }
.fc2-urow { display: flex; align-items: center; gap: 8px; width: 100%; min-width: 0; min-height: 32px; padding: 4px 8px; border: 0; border-radius: var(--fc2-r2); background: none; color: var(--fc2-fg-0); font: inherit; font-size: var(--fc2-t13); text-align: left; cursor: pointer; transition: background-color var(--fc2-dur) var(--fc2-ease); }
.fc2-urow:hover { background: var(--fc2-bg-2); }
.fc2-urow-title { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
.fc2-urow-run { display: inline-flex; align-items: center; gap: 6px; flex: none; }
.fc2-urow-time { flex: none; color: var(--fc2-fg-2); font-size: var(--fc2-t12); font-variant-numeric: tabular-nums; }
/* Signal Spine (fc2 ROUND 2): a unit is a disclosure row (opens in place) with line 2 (its open-in-dashboard icon at
   the right) and its retry line under it. */
.fc2-rail { container: fc2rail / inline-size; }
.fc2-u { margin-top: 7px; padding: 2px 0; border: 1px solid var(--fc2-edge); border-radius: var(--fc2-r2); background: var(--fc2-rail-bg); }
/* A unit head (title row and line 2) carries its served activity (never its tone): needs_you amber (the Needs you
   stack's fill), attention red, merged a quiet green; light / dark. The tray paints paper over the rest. */
.fc2-u[data-activity="needs_you"] { background: color-mix(in srgb, var(--fc2-warn) 8%, var(--fc2-rail-bg)); }
.fc2-u[data-activity="attention"] { background: light-dark(color-mix(in srgb, var(--fc2-bad) 5%, var(--fc2-rail-bg)), color-mix(in srgb, var(--fc2-bad) 8%, var(--fc2-rail-bg))); }
.fc2-u[data-activity="merged"] { background: light-dark(color-mix(in srgb, var(--fc2-ok) 4%, var(--fc2-rail-bg)), color-mix(in srgb, var(--fc2-ok) 5%, var(--fc2-rail-bg))); }
.fc2-urow-need { display: inline-flex; align-items: center; gap: 4px; flex: none; margin-top: 2px; color: color-mix(in srgb, var(--fc2-warn) 40%, var(--fc2-fg-0)); font-size: var(--fc2-t11); font-weight: 600; line-height: 16px; white-space: nowrap; }
.fc2-urow-need > .fc2-g { width: 9px; height: 9px; }
.fc2-urow { display: grid; grid-template-columns: 14px minmax(0, 1fr) auto; align-items: start; gap: 0 5px; padding: 2px 6px; min-height: 24px; font-weight: 600; }
.fc2-urow > .fc2-chev { margin-top: 3px; color: var(--fc2-fg-2); }
.fc2-urow-time { color: var(--fc2-fg-1); }
/* Line 2 on every unit, aligned under its title (outside the toggle): spine, served word, change, merge date. It wraps
   within the row; it is never cut. */
.fc2-urow-sub { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; gap: 0 2px; min-width: 0; min-height: 24px; padding: 0 2px 0 25px; color: var(--fc2-fg-1); font-size: var(--fc2-t11); line-height: 16px; }
.fc2-urow-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 0 6px; min-width: 0; min-height: 24px; }
.fc2-urow-meta > .fc2-spine { height: 16px; }
.fc2-urow-badge { min-width: 0; font-weight: 600; overflow-wrap: anywhere; }
.fc2-urow-badge[data-tone="ok"] { color: color-mix(in srgb, var(--fc2-ok) 53%, var(--fc2-fg-0)); }
.fc2-urow-badge[data-tone="bad"] { color: color-mix(in srgb, var(--fc2-bad) 53%, var(--fc2-fg-0)); }
.fc2-urow-badge[data-tone="warn"] { color: color-mix(in srgb, var(--fc2-warn) 53%, var(--fc2-fg-0)); }
.fc2-urow-pr { flex: 0 1 auto; min-width: 0; color: var(--fc2-fg-1); overflow-wrap: anywhere; }
.fc2-urow-meta > .fc2-link.fc2-urow-pr { min-height: 24px; font-size: var(--fc2-t11); }
.fc2-urow-date { flex: none; font-variant-numeric: tabular-nums; }
/* A merged or done unit's completed dot leads its title (the finished Define / Design rows' dot). */
.fc2-urow-title > .fc2-spine-step { margin-right: 6px; vertical-align: -1px; }
.fc2-sp-row:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
.fc2-u-body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 2px; margin: 3px 0 -2px; padding: 2px 5px; border-top: 1px solid var(--fc2-edge); border-radius: 0 0 5px 5px; background: var(--fc2-rail-bg); }
.fc2-u-body .fc2-sp-row { grid-template-columns: 12px minmax(0, 1fr) 10px; gap: 0 4px; min-height: 24px; padding: 2px 0; font-size: var(--fc2-t11); letter-spacing: -.15px; }
.fc2-u-body .fc2-sp-row > .fc2-chev { width: 10px; height: 10px; margin-top: 5px; }
.fc2-u-body .fc2-sp-row[aria-expanded="true"] { background: none; box-shadow: none; }
.fc2-u-body .fc2-sp-row[aria-expanded="true"] .fc2-sp-name { color: var(--fc2-fg-0); font-weight: 600; }
.fc2-u-body .fc2-sp-state { font-size: inherit; }
.fc2-u-body .fc2-sp-stage[data-tone="pass"] .fc2-sp-state { color: color-mix(in srgb, var(--fc2-ok) 53%, var(--fc2-fg-0)); font-weight: 500; }
.fc2-u-body .fc2-sp-live:empty { display: none; }
/* A shut stage is one line: its cells and settled time show with its detail. */
.fc2-u-body .fc2-sp-row[aria-expanded="false"] > .fc2-sp-cells { display: none; }
.fc2-u-body :is(.fc2-sp-live, .fc2-sp-peek) { margin: 0 0 4px 16px; }
.fc2-u-body :is(.fc2-sp-cells, .fc2-sp-live, .fc2-sp-peek, .fc2-lanes, .fc2-ln, .fc2-ck, .fc2-sp-more, .fc2-facts, .fc2-nav-link, .fc2-pn, .fc2-ctx) { font-size: var(--fc2-t11); }
.fc2-u-need { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; margin: 0 2px; padding: 8px 10px; border: 1px solid color-mix(in srgb, var(--fc2-warn) 40%, transparent); border-radius: var(--fc2-r2); background: color-mix(in srgb, var(--fc2-warn) 8%, transparent); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-u-need > p { margin: 0; }
.fc2-rws-body > .fc2-u-need { margin: 0 8px 6px 30px; }
/* The card's foot under a full-width hairline; its chevron flush with the unit rows' (6px + the button's 4px, as 3px +
   a unit's 1px outline + its row's 6px); rows at 16px. */
.fc2-rws-dec { margin: 6px -3px -6px; padding: 1px 3px 2px 6px; border-top: 1px solid var(--fc2-hair); font-size: var(--fc2-t12); }
.fc2-rws-dec .fc2-disc-btn { width: 100%; min-height: 26px; }
.fc2-rws-dec .fc2-disc-body { padding: 0 0 4px 14px; }
.fc2-rws-dec .fc2-decisions { margin: 0; padding: 0; list-style: none; }
.fc2-sp { margin: 0; padding: 0; list-style: none; }
.fc2-sp-stage { position: relative; }
.fc2-sp--framing .fc2-sp-stage:not(:last-child)::before { content: ""; position: absolute; left: 10px; top: 23px; bottom: -5px; width: 1px; background: var(--fc2-line-2); }
.fc2-sp-row { display: grid; grid-template-columns: 11px minmax(0, 1fr) 14px; gap: 0 8px; align-items: start; width: 100%; min-height: 28px; padding: 4px 4px 4px 5px; border: 0; border-radius: var(--fc2-r2); background: none; color: var(--fc2-fg-0); font: inherit; font-size: var(--fc2-t13); text-align: left; cursor: pointer; transition: background-color var(--fc2-dur) var(--fc2-ease); }
.fc2-sp-row > .fc2-spine-step { height: 20px; }
.fc2-sp-row[aria-expanded="true"] { background: var(--fc2-bg-2); box-shadow: inset 0 0 0 1px var(--fc2-line); }
.fc2-sp-row:hover { background: var(--fc2-bg-2); }
.fc2-sp-row > .fc2-chev { margin-top: 3px; color: var(--fc2-fg-2); }
/* Title, served chips, then the state word at the end of the line; chips and the word wrap as whole items. */
.fc2-sp-name { display: flex; flex-wrap: wrap; align-items: center; gap: 0 6px; min-width: 0; font-weight: 500; line-height: 20px; }
.fc2-sp-name > span:first-child { min-width: 0; overflow-wrap: anywhere; }
.fc2-sp-state { margin-left: auto; color: var(--fc2-fg-0); font-size: var(--fc2-t12); font-weight: 500; white-space: nowrap; }
.fc2-sp-stage[data-tone="pass"] .fc2-sp-state, .fc2-sp-stage[data-tone="skipped"] .fc2-sp-state { color: var(--fc2-fg-1); font-weight: 400; }
.fc2-sp-stage[data-tone="hold"] .fc2-sp-state { font-weight: 600; }
.fc2-sp-stage[data-tone="fail"] .fc2-sp-state { color: color-mix(in srgb, var(--fc2-bad) 53%, var(--fc2-fg-0)); }
.fc2-sp-stage[data-tone="warn"] .fc2-sp-state { color: color-mix(in srgb, var(--fc2-warn) 53%, var(--fc2-fg-0)); }
.fc2-sp-stage:is([data-status="pending"], [data-status="skipped"]) .fc2-sp-name { color: var(--fc2-fg-1); font-weight: 400; }
/* A waiting stage (something served, nothing running) keeps full-strength text; only a stage with nothing yet mutes. */
.fc2-sp-stage[data-tone="hold"] .fc2-sp-name { color: var(--fc2-fg-0); font-weight: 500; }
.fc2-sp-stage[data-tone="idle"] .fc2-sp-state { color: var(--fc2-fg-1); font-weight: 400; }
.fc2-sp-time { margin-left: auto; font-size: var(--fc2-t12); font-variant-numeric: tabular-nums; color: var(--fc2-fg-1); }
.fc2-sp-cells { grid-column: 2 / -1; display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 10px; min-width: 0; padding: 0 2px 2px 0; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 18px; font-variant-numeric: tabular-nums; }
/* The Merge Gate evidence: label above its word, three columns; only a served ok cell's word is green. */
.fc2-sp-cells[data-stage="merge_gate"] { align-items: start; gap: 2px 12px; }
.fc2-sp-cells[data-stage="merge_gate"] > .fc2-cell { display: grid; grid-template-columns: auto minmax(0, auto); column-gap: 4px; align-items: center; max-width: 100%; white-space: normal; overflow-wrap: anywhere; }
.fc2-sp-cells[data-stage="merge_gate"] > .fc2-cell > span:not(.fc2-tone):not(.fc2-cell-v) { grid-row: 1; grid-column: 1 / -1; }
.fc2-sp-cells[data-stage="merge_gate"] > .fc2-cell > .fc2-tone { grid-row: 2; }
.fc2-sp-cells[data-stage="merge_gate"] > .fc2-cell > .fc2-cell-v { grid-row: 2; }
.fc2-sp-cells[data-stage="merge_gate"] > .fc2-cell[data-tone="ok"] > .fc2-cell-v { color: color-mix(in srgb, var(--fc2-ok) 53%, var(--fc2-fg-0)); }
.fc2-sp-cells:empty { display: none; }
.fc2-cell { display: inline-flex; align-items: center; gap: 4px; min-width: 0; white-space: nowrap; }
.fc2-cell-v { color: var(--fc2-fg-0); font-variant-numeric: tabular-nums; }
.fc2-sp-live, .fc2-sp-peek { min-width: 0; margin: 0 4px 4px 24px; }
.fc2-sp-peek { display: flex; flex-direction: column; align-items: stretch; gap: 6px; padding: 2px 0 6px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-sp-peek > :is(p, ul, ol) { margin: 0; }
.fc2-sp-more { margin: 0; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-facts { display: flex; flex-wrap: wrap; align-items: center; gap: 0 6px; margin: 0; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 20px; }
.fc2-facts > span + span::before { content: "\\00b7"; margin-right: 6px; color: var(--fc2-fg-2); }
/* Lanes: one grid across every check group (glyph / name / word / end-aligned duration), so durations line up. */
.fc2-lanes { display: grid; grid-template-columns: 11px minmax(0, 1fr) fit-content(40%) max-content; gap: 0 6px; align-items: center; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-lanes > .fc2-lanes-l { grid-column: 1 / -1; display: grid; grid-template-columns: subgrid; }
.fc2-lanes-l, .fc2-ck-list { min-width: 0; margin: 0; padding: 0; list-style: none; }
.fc2-ln { display: grid; grid-template-columns: 11px minmax(0, 1fr) auto auto; gap: 0 6px; align-items: center; min-height: 20px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-lanes .fc2-ln { grid-column: 1 / -1; grid-template-columns: subgrid; }
.fc2-ln-name { padding-block: 2px; overflow-wrap: anywhere; }
.fc2-ln-model { padding-block: 2px; font: 400 var(--fc2-t12)/16px var(--dt-font-mono, ui-monospace, monospace); overflow-wrap: anywhere; }
.fc2-ln-word { color: var(--fc2-fg-1); overflow-wrap: anywhere; }
.fc2-ln-word:is([data-tone="ok"], [data-tone="bad"], [data-tone="warn"]) { color: color-mix(in srgb, var(--fc2-tone, var(--fc2-fg-1)) 53%, var(--fc2-fg-0)); }
.fc2-ln-word[data-tone="ok"] { --fc2-tone: var(--fc2-ok); }
.fc2-ln-word[data-tone="bad"] { --fc2-tone: var(--fc2-bad); }
.fc2-ln-word[data-tone="warn"] { --fc2-tone: var(--fc2-warn); }
.fc2-ln-word[data-tone="info"] { color: var(--fc2-fg-0); font-weight: 600; }
.fc2-ln > .fc2-timer { justify-self: end; white-space: nowrap; }
.fc2-sp-peek .fc2-item-act { align-items: flex-start; max-width: none; padding: 0; }
.fc2-sp-peek .fc2-act > .fc2-help { color: var(--fc2-fg-1); }
.fc2-ck { display: grid; grid-template-columns: 11px minmax(0, 1fr) auto; gap: 0 6px; align-items: center; min-height: 20px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-ck > code { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fc2-ck-x { display: inline-flex; align-items: center; gap: 6px; color: var(--fc2-fg-1); font-variant-numeric: tabular-nums; }
.fc2-ck-x .fc2-link { min-height: 20px; font-size: var(--fc2-t12); }
.fc2-sp-peek .fc2-cmd { align-self: flex-start; }
.fc2-rws-need { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 8px; margin: 0; padding: 0 8px 6px 30px; }
/* A need the pinned stack does not hold: one "Action in dashboard" line, never a second control. First child of the
   unit body. */
.fc2-u-pointer { display: flex; flex-wrap: wrap; align-items: center; gap: 0 6px; min-height: 24px; margin: 0 2px; padding: 0 8px; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; }
.fc2-u-pointer .fc2-link { min-height: 24px; font-size: var(--fc2-t12); }
.fc2-rws-body > .fc2-u-pointer { margin: 0 8px 2px 22px; }
.fc2-rws-live { padding: 0 8px 4px 30px; }
/* == fc2:rail-history == One home for a unit's round and retry counts (its head's third line), one row grammar for
   Build, Mechanical Verification and AI Verification (current rows, a quiet rerun line, earlier rounds under one
   hairline), Specialist reviews, and 24×24 open-in-dashboard icons that add no row. */
.fc2-dash-ic { display: inline-flex; align-items: center; justify-content: center; flex: none; width: 24px; height: 24px; min-width: 24px; min-height: 24px; padding: 0; border-radius: var(--fc2-r1); color: var(--fc2-fg-1); }
.fc2-dash-ic:hover, .fc2-dash-ic:focus-visible { color: var(--fc2-fg-0); background: var(--fc2-bg-2); }
.fc2-dash-ic:focus-visible { outline: 2px solid var(--fc2-focus); outline-offset: -2px; }
.fc2-dash-ic[aria-current="page"] { color: var(--fc2-fg-0); }
.fc2-dash-svg { width: 11px; height: 11px; fill: none; stroke: currentColor; stroke-width: 1.45; stroke-linecap: round; stroke-linejoin: round; }
.fc2-sp-hd { display: flex; align-items: flex-start; gap: 2px; min-width: 0; }
.fc2-sp-hd > .fc2-sp-row { flex: 1 1 auto; min-width: 0; }
.fc2-sp-stage[data-open="false"] > .fc2-sp-hd > .fc2-dash-ic { visibility: hidden; }
.fc2-sp-stage[data-open="false"] > .fc2-sp-hd:is(:hover, :focus-within) > .fc2-dash-ic { visibility: visible; }
.fc2-rt { display: flex; flex-wrap: wrap; align-items: center; gap: 0 8px; min-height: 18px; margin: -2px 0 0; padding: 0 6px 3px 25px; color: var(--fc2-fg-1); font-size: var(--fc2-t11); line-height: 16px; }
.fc2-rt b { color: var(--fc2-fg-0); font-weight: 600; font-variant-numeric: tabular-nums; }
.fc2-rt-marks { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 3px 4px; min-height: 16px; }
.fc2-rt-marks .fc2-g { width: 10px; height: 10px; }
.fc2-u-body .fc2-lanes { grid-template-columns: 11px minmax(0, 1fr) max-content max-content; }
.fc2-u-body .fc2-lanes[data-timed="false"] { grid-template-columns: 11px minmax(0, 1fr) max-content; }
.fc2-u-body .fc2-ln-word { justify-self: end; text-align: right; font-variant-numeric: tabular-nums; }
.fc2-u-body .fc2-ln-word[data-span="end"] { grid-column: 3 / -1; }
.fc2-ln-sub { grid-column: 2 / -1; display: flex; flex-wrap: wrap; align-items: center; gap: 0 5px; margin-top: -3px; padding-bottom: 3px; min-width: 0; color: var(--fc2-fg-1); line-height: 16px; }
.fc2-ln-sub > b { color: var(--fc2-fg-0); font-weight: 600; }
.fc2-was { display: inline-flex; align-items: center; gap: 3px; white-space: nowrap; font-variant-numeric: tabular-nums; }
:is(.fc2-was, .fc2-hc) .fc2-g { width: 9px; height: 9px; }
.fc2-ln-grp { grid-column: 1 / -1; padding-top: 1px; color: var(--fc2-fg-1); font-weight: 500; line-height: 17px; }
.fc2-ln-grp[data-tone="bad"] { color: color-mix(in srgb, var(--fc2-bad) 53%, var(--fc2-fg-0)); font-weight: 600; }
.fc2-fnd { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; overflow-wrap: anywhere; }
.fc2-ctx { display: flex; flex-wrap: wrap; align-items: center; gap: 0 4px; margin: 0; color: var(--fc2-fg-1); line-height: 16px; }
.fc2-pn { display: flex; flex-wrap: wrap; gap: 0 8px; margin: 0; color: var(--fc2-fg-1); line-height: 18px; }
.fc2-pn-cons { color: var(--fc2-fg-0); font-weight: 600; white-space: nowrap; }
.fc2-pn-cons:is([data-tone="ok"], [data-tone="bad"], [data-tone="warn"]) { color: color-mix(in srgb, var(--fc2-tone) 53%, var(--fc2-fg-0)); }
.fc2-pn-cons[data-tone="ok"] { --fc2-tone: var(--fc2-ok); }
.fc2-pn-cons[data-tone="bad"] { --fc2-tone: var(--fc2-bad); }
.fc2-pn-cons[data-tone="warn"] { --fc2-tone: var(--fc2-warn); }
.fc2-pn-note { flex: 1 1 100%; min-width: 0; overflow-wrap: anywhere; }
.fc2-hist { margin-top: 2px; padding-top: 4px; border-top: 1px solid var(--fc2-hair); }
.fc2-hist-more { margin: 0; color: var(--fc2-fg-1); line-height: 18px; }
.fc2-hist-t { width: 100%; border-collapse: collapse; color: var(--fc2-fg-1); font-size: var(--fc2-t11); line-height: 18px; font-variant-numeric: tabular-nums; }
.fc2-hist-t :is(th, td) { padding: 0 10px 0 0; font-weight: 400; text-align: left; vertical-align: top; }
.fc2-hist-t :is(th, td):last-child { padding-right: 0; }
.fc2-hist-t :is(th, td):first-child { width: 1%; white-space: nowrap; }
.fc2-hist-t thead th { font-weight: 500; white-space: nowrap; }
.fc2-hist-t tbody th { color: var(--fc2-fg-0); font-weight: 600; }
.fc2-hist-t[data-eq="true"] :is(th, td):nth-child(2) { width: 46%; }
.fc2-hist-t [data-kind="time"] { text-align: right; white-space: nowrap; }
.fc2-hist-t [data-kind="names"] { overflow-wrap: anywhere; }
.fc2-hc { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
@media (forced-colors: active) { .fc2-hist { border-color: CanvasText; } }
@container fc2rail (max-width: 299px) {
  .fc2-sp-cells { column-gap: 6px; }
  .fc2-sp-cells[data-stage="merge_gate"] { column-gap: 6px; font-size: var(--fc2-t11); }
}
@media (forced-colors: active) { :is(.fc2-u-need, .fc2-u, .fc2-u-body, .fc2-rws, .fc2-rws-dec) { border-color: CanvasText; } :is(.fc2-sp-stage:not(:last-child), .fc2-rws-cap)::before { background: CanvasText; } }
.fc2-rail-empty { display: flex; flex-direction: column; gap: 12px; margin: 8px; padding: 28px 16px; }
.fc2-rail-empty .fc2-help { margin: 4px 0 0; }

/* == fc2:rail-framing == Define and Design as a two-row Signal Spine (the unit stage-row geometry, reused). */
.fc2-sp--framing { padding: 0 0 0 6px; }
/* The chip follows the state word while it fits and drops to a second line when it does not; glyph, time and
   chevron stay on the first line either way. */
.fc2-sp--framing .fc2-sp-row { grid-template-columns: 11px minmax(0, 1fr) auto 14px; align-content: center; align-items: start; padding-block: 2px; }
.fc2-sp--framing .fc2-sp-row > .fc2-spine-step { height: 20px; }
/* The time column is as wide as its longest reading (23h 59m), so a tick never re-wraps the row. */
.fc2-sp--framing .fc2-sp-row > .fc2-sp-time { min-width: 7.5ch; line-height: 20px; text-align: right; }
.fc2-sp--framing .fc2-sp-row > .fc2-chev { margin-top: 3px; }
.fc2-sp--framing .fc2-sp-name { flex-wrap: wrap; gap: 0 6px; }
.fc2-sp-word { color: var(--fc2-fg-1); font-size: var(--fc2-t12); font-weight: 400; white-space: nowrap; }
/* Settled Define and Design: one line of two controls (label, then its glyph; a skipped step says so), the opened
   step's detail under the whole line. */
.fc2-sp--pair { display: flex; flex-wrap: wrap; gap: 0 12px; padding: 0 0 2px 3px; }
.fc2-sp--pair .fc2-sp-stage:not(:last-child)::before { content: none; }
.fc2-sp--pair .fc2-sp-row { display: inline-flex; align-items: center; gap: 5px; width: auto; min-height: 26px; padding: 3px 4px; font-size: var(--fc2-t12); line-height: 16px; }
.fc2-sp--pair .fc2-sp-row > .fc2-spine-step { order: 1; height: 16px; }
.fc2-sp--pair .fc2-sp-row > .fc2-sp-word { order: 2; }
.fc2-sp--pair .fc2-sp-name { display: inline; color: var(--fc2-fg-1); font-weight: 500; line-height: 16px; text-decoration: underline; text-decoration-color: var(--fc2-edge); text-underline-offset: 3px; }
.fc2-sp--pair .fc2-sp-row[aria-expanded="true"] { background: none; box-shadow: none; }
.fc2-sp--pair .fc2-sp-row[aria-expanded="true"] > .fc2-sp-name { color: var(--fc2-fg-0); text-decoration-color: currentColor; }
/* vendor · model: the full text stays in the chip's title. */
.fc2-chip-vendor { white-space: pre; }
/* Decisions: subordinate to the Define and Design rows and to the workstream chevron. */
.fc2-rws-dec .fc2-disc-btn { color: var(--fc2-fg-2); font-weight: 400; }

/* == fc2:watermark == Idle states (the empty Inbox and Workstreams, the no-session rail, an empty session list)
   carry the faint Factonio hand-and-orb: the generated logo mask painted in the theme foreground, framed by a
   drafting double hairline. No colour literal and no request: the mask is an inline data URI. */
${IDLE} {
  --fc2-wm: url("${WATERMARK_MASK}");
  position: relative; isolation: isolate; overflow: hidden; min-height: 128px;
  border: 1px solid var(--fc2-line); border-radius: var(--fc2-r3); outline: 1px dashed var(--fc2-line); outline-offset: -5px;
}
${IDLE}::after {
  content: ""; position: absolute; z-index: -1; right: 8px; bottom: 8px; width: 112px; height: 112px; pointer-events: none;
  background: color-mix(in srgb, var(--foreground, var(--ui-text-primary)) 10%, transparent);
  -webkit-mask-image: var(--fc2-wm); mask-image: var(--fc2-wm);
  -webkit-mask-size: contain; mask-size: contain; -webkit-mask-repeat: no-repeat; mask-repeat: no-repeat; -webkit-mask-position: center; mask-position: center;
}
@media (forced-colors: active) {
  ${IDLE}::after { display: none; }
}

/* == fc2:directives == */
.fc2-yt { display: flex; flex-direction: column; gap: 10px; max-width: 560px; padding: 12px 14px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r3); background: var(--ui-bg-elevated, var(--ui-chat-surface-background)); color: var(--fc2-fg-0); font-size: var(--fc2-t13); line-height: 20px; }
.fc2-yt-head { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 10px; }
.fc2-yt-h { margin: 0; font-size: var(--fc2-t15); font-weight: 600; line-height: 20px; }
.fc2-yt-step { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; overflow-wrap: anywhere; }
.fc2-yt-items { margin: 0; padding: 0; list-style: none; border-top: 1px solid var(--fc2-line); padding-top: 6px; }
.fc2-yt .fc2-state { padding: 8px 0 0; text-align: left; }

/* == fc2:pause == Pause and resume of a workstream: the confirmation and outcome boxes reuse .fc2-act.fc2-confirm.fc2-rws-confirm. */
.fc2-rws-confirm > .fc2-act-row { align-items: center; }
.fc2-rws-confirm > .fc2-kv { align-self: stretch; grid-template-columns: minmax(0, max-content) max-content; color: var(--fc2-fg-1); }
.fc2-rws-confirm > .fc2-kv dd { color: var(--fc2-fg-0); font-variant-numeric: tabular-nums; }
/* Lists inside an outcome or a result (out-of-date reasons, next steps). */
.fc2-pause-list { display: flex; flex-direction: column; gap: 2px; margin: 0; padding: 0 0 0 16px; color: var(--fc2-fg-1); overflow-wrap: anywhere; }
/* Dashboard: the pause summary and the resume result, under the Workstream header, above the owner action block. */
.fc2-pause { display: flex; flex-direction: column; gap: 12px; margin: 0 0 12px; padding: 12px 16px; border: 1px solid var(--fc2-line-2); border-radius: var(--fc2-r3); background: var(--fc2-bg-1); font-size: var(--fc2-t13); }
.fc2-pause > p { margin: 0; text-wrap: pretty; }
/* Short helper lines break evenly, so no line ends in one stray word. */
.fc2-pause .fc2-help, .fc2-pause-reason { text-wrap: balance; }
/* The full review link closes the box; the rule keeps it from reading as part of the last group. */
.fc2-pause-foot { display: flex; padding-top: 10px; border-top: 1px solid var(--fc2-line); }
.fc2-pause-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; }
.fc2-pause-head > .fc2-btn { margin-left: auto; }
.fc2-pause > .fc2-rws-confirm { margin: 0; font-size: var(--fc2-t13); line-height: 20px; }
/* The pause confirmation alone (nothing is paused yet): its own box is the frame. */
.fc2-pause[data-state="confirm"] { padding: 0; border: 0; background: none; }
.fc2-pause[data-state="confirm"] > .fc2-rws-confirm { padding: 12px 16px; border-radius: var(--fc2-r3); }
.fc2-pause-groups { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px 24px; }
.fc2-pause-groups > * { min-width: 0; }
.fc2-pause .fc2-card { align-items: baseline; }
.fc2-pause .fc2-card-title { flex: 1 1 160px; overflow-wrap: anywhere; }
.fc2-pause-reason { flex: 1 1 100%; color: var(--fc2-fg-1); font-size: var(--fc2-t12); line-height: 16px; }
/* A running card's branch and commit always sit on their own line under the title, at every width. */
.fc2-pause-ref { flex: 1 1 100%; overflow-wrap: anywhere; }
/* Dashboard header: Pause sits at the end of the line, beside the menu. */
.fc2-insp-meta > [data-action="pause"] { margin-left: auto; }
.fc2-insp-meta > [data-action="pause"] + .fc2-rws-menu-wrap { margin-left: 0; }
/* The unit page's one-line pointer to the pause summary: the existing .fc2-note with an inline link. */
.fc2-note[data-note="paused"] { margin: 0 0 12px; }
.fc2-note[data-note="paused"] .fc2-link { display: inline; min-height: 0; margin-left: 4px; }
@container (max-width: 640px) { .fc2-pause-groups { grid-template-columns: minmax(0, 1fr); } }
@media (forced-colors: active) { .fc2-pause { border-color: CanvasText; } }

/* == fc2:a11y == */
@media (forced-colors: active) {
  .fc2-page, .fc2-beacon-wrap, .fc2-root { --fc2-ok: CanvasText; --fc2-bad: CanvasText; --fc2-warn: CanvasText; --fc2-info: CanvasText; --fc2-muted: CanvasText; --fc2-focus: Highlight; }
  .fc2-badge, .fc2-seg, .fc2-note, .fc2-cmd, .fc2-confirm { border-color: CanvasText; background: Canvas; color: CanvasText; }
  .fc2-seg-btn[aria-pressed="true"], .fc2-tab[aria-selected="true"] { outline: 2px solid Highlight; outline-offset: -2px; }
  .fc2-hold::before { background: Highlight; }
  .fc2-btn:disabled { color: GrayText; border-color: GrayText; }
}
@media (prefers-reduced-motion: reduce) {
  :is(.fc2-page, .fc2-beacon-wrap, .fc2-root) *, :is(.fc2-page, .fc2-beacon-wrap, .fc2-root) *::before { transition-duration: 0ms !important; }
  .fc2-spin { animation: none; }
  .fc2-hold[data-holding="true"]::before { transition: transform 1000ms steps(4) !important; }
}
:root[data-renderer-animations-paused] :is(.fc2-page, .fc2-beacon-wrap, .fc2-root) :is(*, *::before) { transition-duration: 0ms !important; }
:root[data-renderer-animations-paused] .fc2-hold[data-holding="true"]::before { transition: transform 1000ms steps(4) !important; }
`
