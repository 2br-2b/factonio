"""README capture harness assets: offline `react` / `react/jsx-runtime` / `@hermes/plugin-sdk` ES module shims,
the Hermes Desktop shell theme CSS and the import-map boot snippet (`tools/capture_readme_media.py`).
"""

from __future__ import annotations


# ---------------------------------------------------------------------------
# Minimal offline React + jsx-runtime ES module shim (supports desktop/plugin.js)
# ---------------------------------------------------------------------------

REACT_SHIM_JS = r"""
const SVG_NS = 'http://www.w3.org/2000/svg';
const SVG_TAGS = new Set([
  'svg', 'path', 'circle', 'rect', 'line', 'polyline', 'polygon', 'g', 'defs', 'use'
]);

// Mounted roots in mount order (a scene may mount the page and the status-bar Beacon side by side).
let roots = [];
let hookStore = new Map();
let refStore = new Map();
let effectStore = new Map();
let memoStore = new Map();
let activePath = 'root';
let hookIdx = 0;
let pendingEffects = [];
// Refs attach after the rebuilt tree is in the document (React's commit), children first.
let pendingRefs = [];
let rerenderQueued = false;
// Host node identity, like React's: render path, tag and key. `built` maps each identity of the latest render to its
// node (null when two nodes share one, so neither is guessed); `identity` reads a node's back.
let built = new Map();
const identity = new WeakMap();

function scheduleRender() {
  if (rerenderQueued) return;
  rerenderQueued = true;
  Promise.resolve().then(() => {
    rerenderQueued = false;
    renderNow();
  });
}

export function __rerender() {
  renderNow();
}

export function __reset() {
  hookStore = new Map();
  refStore = new Map();
  effectStore = new Map();
  memoStore = new Map();
}

export function useState(init) {
  const key = activePath + '#s' + (hookIdx++);
  if (!hookStore.has(key)) {
    hookStore.set(key, typeof init === 'function' ? init() : init);
  }
  const setState = (next) => {
    const prev = hookStore.get(key);
    const value = typeof next === 'function' ? next(prev) : next;
    if (!Object.is(prev, value)) {
      hookStore.set(key, value);
      scheduleRender();
    }
  };
  return [hookStore.get(key), setState];
}

export function useRef(init) {
  const key = activePath + '#r' + (hookIdx++);
  if (!refStore.has(key)) {
    refStore.set(key, { current: init });
  }
  return refStore.get(key);
}

export function useEffect(fn, deps) {
  const key = activePath + '#e' + (hookIdx++);
  const prev = effectStore.get(key);
  let changed = true;
  if (prev && Array.isArray(deps) && Array.isArray(prev.deps) && deps.length === prev.deps.length) {
    changed = deps.some((d, i) => !Object.is(d, prev.deps[i]));
  }
  if (changed) {
    pendingEffects.push({ key, fn, deps: Array.isArray(deps) ? [...deps] : null });
  }
}

export function useMemo(factory, deps) {
  const key = activePath + '#m' + (hookIdx++);
  const prev = memoStore.get(key);
  if (prev && Array.isArray(deps) && Array.isArray(prev.deps) && deps.length === prev.deps.length
      && deps.every((d, i) => Object.is(d, prev.deps[i]))) {
    return prev.value;
  }
  const value = factory();
  memoStore.set(key, { value, deps: Array.isArray(deps) ? [...deps] : null });
  return value;
}

function setRef(ref, el) {
  if (!ref) return;
  if (typeof ref === 'function') ref(el);
  else if (typeof ref === 'object') ref.current = el;
}

function applyProps(el, props, isSvg) {
  for (const [k, v] of Object.entries(props || {})) {
    if (k === 'children' || k === 'key' || k === 'ref' || v === undefined || v === null) continue;
    if (k === 'className') {
      if (isSvg) el.setAttribute('class', String(v));
      else el.className = String(v);
    } else if (k === 'style' && typeof v === 'object') {
      for (const [sk, sv] of Object.entries(v)) {
        if (sv !== undefined && sv !== null) el.style[sk] = String(sv);
      }
    } else if (k === 'htmlFor') {
      el.setAttribute('for', String(v));
    } else if (k === 'colSpan') {
      el.setAttribute('colspan', String(v));
    } else if (k === 'noValidate') {
      if (v) el.setAttribute('novalidate', '');
    } else if (k === 'spellCheck') {
      el.setAttribute('spellcheck', String(v));
    } else if (k === 'autoComplete') {
      el.setAttribute('autocomplete', String(v));
    } else if (k === 'inputMode') {
      el.setAttribute('inputmode', String(v));
    } else if (k === 'strokeWidth') {
      el.setAttribute('stroke-width', String(v));
    } else if (k === 'strokeLinecap') {
      el.setAttribute('stroke-linecap', String(v));
    } else if (k === 'strokeLinejoin') {
      el.setAttribute('stroke-linejoin', String(v));
    } else if (k === 'fillRule') {
      el.setAttribute('fill-rule', String(v));
    } else if (k === 'clipRule') {
      el.setAttribute('clip-rule', String(v));
    } else if (k === 'strokeDasharray') {
      el.setAttribute('stroke-dasharray', String(v));
    } else if (k === 'strokeOpacity') {
      el.setAttribute('stroke-opacity', String(v));
    } else if (k === 'viewBox') {
      el.setAttribute('viewBox', String(v));
    } else if (k === 'onChange') {
      const tag = el.tagName.toLowerCase();
      el.addEventListener(tag === 'select' ? 'change' : 'input', v);
    } else if ((k === 'onFocus' || k === 'onBlur') && typeof v === 'function') {
      // React's onFocus / onBlur bubble (focusin / focusout), so a container sees its descendants' focus.
      el.addEventListener(k === 'onFocus' ? 'focusin' : 'focusout', v);
    } else if (k.startsWith('on') && typeof v === 'function') {
      el.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (k === 'disabled' || k === 'checked' || k === 'selected' || k === 'readOnly') {
      el[k] = Boolean(v);
      if (v) el.setAttribute(k.toLowerCase(), '');
    } else if (k === 'value') {
      el.value = String(v);
    } else if (typeof v === 'boolean') {
      if (v) el.setAttribute(k, '');
    } else {
      el.setAttribute(k, String(v));
    }
  }
}

function buildDom(vnode, path, inSvg = false) {
  if (vnode === null || vnode === undefined || typeof vnode === 'boolean') {
    return document.createTextNode('');
  }
  if (typeof vnode === 'string' || typeof vnode === 'number') {
    return document.createTextNode(String(vnode));
  }
  if (Array.isArray(vnode)) {
    const frag = document.createDocumentFragment();
    vnode.forEach((child, i) => {
      const ck = child && typeof child === 'object' && child.key != null ? `k:${child.key}` : `i:${i}`;
      frag.appendChild(buildDom(child, `${path}/${ck}`, inSvg));
    });
    return frag;
  }
  if (vnode.type === 'fragment') {
    return buildDom(vnode.props?.children, path, inSvg);
  }
  if (typeof vnode.type === 'function') {
    const prevPath = activePath;
    const prevIdx = hookIdx;
    const name = vnode.type.name || 'Fn';
    const keyPart = vnode.key != null ? `:${vnode.key}` : '';
    activePath = `${path}/${name}${keyPart}`;
    hookIdx = 0;
    const rendered = vnode.type(vnode.props || {});
    const dom = buildDom(rendered, activePath, inSvg);
    activePath = prevPath;
    hookIdx = prevIdx;
    return dom;
  }
  const tag = String(vnode.type);
  const isSvg = inSvg || SVG_TAGS.has(tag);
  const el = isSvg ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
  const id = `${path}|${tag}${vnode.key != null ? `#${vnode.key}` : ''}`;
  identity.set(el, id);
  built.set(id, built.has(id) ? null : el);
  const props = vnode.props || {};
  applyProps(el, props, isSvg);
  if (props.children !== undefined) {
    el.appendChild(buildDom(props.children, `${path}/${tag}`, isSvg));
  }
  // Re-apply value after <option> children exist for <select>
  if (tag === 'select' && props.value !== undefined && props.value !== null) {
    el.value = String(props.value);
  }
  if (props.ref) pendingRefs.push([props.ref, el]);
  return el;
}

/**
 * Every render rebuilds the DOM, which drops the focus; React instead keeps a node whose path, type and key survive,
 * so its focus stays. Hand a focus the rebuild dropped to the new node of the same identity. A removed, re-keyed,
 * re-parented or now disabled control stays unfocused (as in the browser), a focus elsewhere is left alone, and
 * effects run after this, so their deliberate focus moves (Escape's return to the stage row) still win.
 */
function keepFocus(prev, id) {
  const now = document.activeElement;
  if (id === undefined || prev.isConnected || (now && now !== document.body)) return;
  const next = built.get(id);
  if (next && next.isConnected && !next.disabled) next.focus({ preventScroll: true });
}

/**
 * React keeps a surviving node, so its scroll offsets and the CSS custom properties effects set on it (the rail's
 * measured heights) survive a render; carry both from each old node to the new node of the same identity.
 */
function scrolledNodes(nodes) {
  return [...nodes].filter(([, el]) => el && (el.scrollTop || el.scrollLeft)).map(([id, el]) => [id, el.scrollLeft, el.scrollTop]);
}

function keepCustomProperties(prev) {
  for (const [id, el] of built) {
    const old = prev.get(id);
    if (!old || !el) continue;
    for (const name of Array.from(old.style ?? [])) {
      if (name.startsWith('--') && !el.style.getPropertyValue(name)) el.style.setProperty(name, old.style.getPropertyValue(name));
    }
  }
}

function renderNow() {
  if (!roots.length) return;
  pendingEffects = [];
  const focused = document.activeElement;
  const focusedId = focused ? identity.get(focused) : undefined;
  const prev = built;
  const scrolled = scrolledNodes(prev);
  built = new Map();
  pendingRefs = [];
  roots.forEach((r, i) => r.container.replaceChildren(buildDom(r.component(), i ? `root:${i}` : 'root', false)));
  keepCustomProperties(prev);
  for (const [ref, el] of pendingRefs) setRef(ref, el);
  pendingRefs = [];
  for (const [id, left, top] of scrolled) built.get(id)?.scrollTo(left, top);
  keepFocus(focused, focusedId);
  const effects = pendingEffects;
  pendingEffects = [];
  for (const eff of effects) {
    const prev = effectStore.get(eff.key);
    if (prev && typeof prev.cleanup === 'function') {
      try { prev.cleanup(); } catch {}
    }
    const cleanup = eff.fn();
    effectStore.set(eff.key, { deps: eff.deps, cleanup: typeof cleanup === 'function' ? cleanup : null });
  }
}

export function __mount(container, componentFn) {
  const root = roots.find(r => r.container === container);
  if (root) root.component = componentFn;
  else roots.push({ container, component: componentFn });
  renderNow();
}

export default { useState, useRef, useEffect, useMemo };
"""

JSX_RUNTIME_SHIM_JS = r"""
export const Fragment = 'fragment';
export function jsx(type, props, key) {
  return { type, props: props || {}, key: key !== undefined ? key : (props && props.key !== undefined ? props.key : null) };
}
export const jsxs = jsx;
"""

PLUGIN_SDK_SHIM_JS = r"""
import { __rerender } from 'react';
import { jsx, jsxs } from 'react/jsx-runtime';

export const ROUTES_AREA = 'routes';
export const SIDEBAR_NAV_AREA = 'sidebar-nav';
export const PALETTE_AREA = 'palette';
export const PANES_AREA = 'panes';
export const STATUSBAR_AREAS = { left: 'statusbar-left', right: 'statusbar-right' };
export const TRANSCRIPT_DIRECTIVE_AREA = 'transcript-directive';

export function EmptyState({ title, description }) {
  return jsxs('div', {
    className: 'fc-empty-fallback',
    style: { padding: '24px 16px', textAlign: 'center', color: 'var(--ui-text-secondary)' },
    children: [
      jsx('div', { style: { fontWeight: 600, color: 'var(--ui-text-primary)', marginBottom: '4px' }, children: title }),
      jsx('div', { style: { fontSize: '12px' }, children: description })
    ]
  });
}

const state = window.__fcMock || {
  sessionId: 'sess_demo',
  visible: true,
  routes: {},
  toasts: [],
  onPatchRepo: null,
};
window.__fcMock = state;

const cache = new Map();

export const host = {
  // Like the host: the route moves in the hash, so ROUTE readers re-render on `hashchange`.
  navigate(path) {
    state.lastNav = path;
    location.hash = '#' + String(path).replace(/^#/, '');
  },
  notify(n) {
    state.toasts = [...(state.toasts || []), n];
    if (typeof window.__fcOnNotify === 'function') window.__fcOnNotify(n);
  },
  composer: {
    submit(sid, msg) {
      state.lastSubmit = { sid, msg };
    },
    // `Reply in chat` prefills (never sends): the draft is recorded for Behavior Checks.
    insertText(sid, text) {
      state.lastDraft = text;
      return true;
    },
    setDraft(sid, text) {
      state.lastDraft = text;
      return true;
    },
    focus() {}
  },
  state: {
    focusedStoredSessionId: { get: () => state.sessionId }
  },
  revealPane(id) {
    state.lastReveal = id;
  },
  paneVisibility() {
    return { get: () => state.visible !== false };
  }
};

// Like the host's nanostores `useStore`: read the atom and re-render when it emits (atoms with `listen`).
const listenedAtoms = new WeakSet();
export function useValue(v) {
  if (!v || typeof v !== 'object' || typeof v.get !== 'function') return v;
  if (typeof v.listen === 'function' && !listenedAtoms.has(v)) {
    listenedAtoms.add(v);
    v.listen(() => __rerender());
  }
  return v.get();
}

export function useQuery({ queryKey, queryFn, enabled = true }) {
  if (!enabled) {
    return { data: undefined, isLoading: false, isError: false, dataUpdatedAt: 0 };
  }
  const key = JSON.stringify(queryKey);
  if (!cache.has(key) || state.__version !== cache.get(key).version) {
    try {
      const res = queryFn();
      if (res && typeof res.then === 'function') {
        const prev = cache.get(key)?.data;
        cache.set(key, { data: prev, version: state.__version, isLoading: prev === undefined, isError: false, updated: Date.now() });
        res.then((val) => {
          cache.set(key, { data: val, version: state.__version, isLoading: false, isError: false, updated: Date.now() });
          __rerender();
        }).catch((error) => {
          cache.set(key, { data: prev, version: state.__version, isLoading: false, isError: true, error, updated: Date.now() });
          __rerender();
        });
      } else {
        cache.set(key, { data: res, version: state.__version, isLoading: false, isError: false, updated: Date.now() });
      }
    } catch (error) {
      cache.set(key, { data: undefined, version: state.__version, isLoading: false, isError: true, error, updated: Date.now() });
    }
  }
  const hit = cache.get(key);
  // Like the host's `refetch`: run `queryFn` again on the next render, keeping the cached data meanwhile.
  const refetch = () => { cache.set(key, { ...cache.get(key), version: -1 }); __rerender(); return Promise.resolve(); };
  return { data: hit.data, isLoading: hit.isLoading, isError: hit.isError, error: hit.error ?? null, dataUpdatedAt: hit.updated, refetch };
}

export function useQueryClient() {
  return {
    setQueryData(queryKey, updater) {
      const key = JSON.stringify(queryKey);
      const prev = cache.get(key)?.data;
      const next = typeof updater === 'function' ? updater(prev) : updater;
      cache.set(key, { data: next, version: state.__version, isLoading: false, isError: false, updated: Date.now() });
      __rerender();
    },
    // Like the host's: matching queries refetch on their next render and keep their cached data meanwhile.
    invalidateQueries({ queryKey } = {}) {
      const prefix = queryKey ? JSON.stringify(queryKey).slice(0, -1) : '';
      for (const [k, hit] of [...cache.entries()]) {
        if (k.startsWith(prefix)) cache.set(k, { ...hit, version: -1 });
      }
      __rerender();
      return Promise.resolve();
    }
  };
}
"""

# ---------------------------------------------------------------------------
# Shared Hermes Desktop GitHub Dark (default) / GitHub Light (`?theme=light`) + Green Accent Theme CSS + Shell Chrome
# Mirrors apps/shared/src/theme-presets.ts (`github.darkColors` / `github.lightColors`),
# apps/desktop/src/themes/accents.ts (`green` = #2ea043), and
# apps/desktop/src/styles.css token derivation.
# ---------------------------------------------------------------------------

DESKTOP_SHELL_CSS = r"""
:root {
  color-scheme: dark;
  --ui-base: #e6edf3;
  --ui-accent: #2ea043;
  --ui-bg-chrome: color-mix(in srgb, #0d1117 74%, #0d0d0e);
  --ui-chat-surface-background: var(--ui-bg-chrome);
  --ui-bg-sidebar: #010409;
  --ui-bg-elevated: color-mix(in srgb, #161b22 46%, #161618);
  --ui-bg-card: color-mix(in srgb, var(--ui-accent) 4%, color-mix(in srgb, var(--ui-base) 4%, transparent));
  --ui-text-primary: color-mix(in srgb, var(--ui-base) 94%, transparent);
  --ui-text-secondary: color-mix(in srgb, var(--ui-base) 74%, transparent);
  --ui-text-tertiary: color-mix(in srgb, var(--ui-base) 54%, transparent);
  --ui-stroke-primary: color-mix(in srgb, var(--ui-accent) 24%, color-mix(in srgb, var(--ui-base) 10%, transparent));
  --ui-stroke-secondary: color-mix(in srgb, var(--ui-accent) 16%, color-mix(in srgb, var(--ui-base) 7%, transparent));
  --ui-stroke-tertiary: color-mix(in srgb, var(--ui-accent) 10%, color-mix(in srgb, var(--ui-base) 5%, transparent));
  --ui-success: #2cb879;
  --ui-yellow: #c08532;
  --dt-destructive: #f85149;
  --ui-row-hover-background: color-mix(in srgb, var(--ui-accent) 4%, color-mix(in srgb, var(--ui-base) 3%, transparent));
  --ui-row-active-background: color-mix(in srgb, var(--ui-accent) 8%, color-mix(in srgb, var(--ui-base) 5%, transparent));
  --dt-font-sans: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif;
  --dt-font-mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
:root[data-theme="light"] {
  color-scheme: light;
  --ui-base: #1f2328;
  --ui-accent: #2ea043;
  --ui-bg-chrome: color-mix(in srgb, #ffffff 92%, #f3f3f3);
  --ui-bg-sidebar: #f6f8fa;
  --ui-bg-elevated: color-mix(in srgb, #ffffff 28%, #fcfcfc);
  --ui-success: #12a66d;
  --dt-destructive: #cf222e;
}

/* Subtle scrollbars across every pane (tinted from --ui-base, so they follow the theme) */
*::-webkit-scrollbar { width: 6px; height: 6px; }
*::-webkit-scrollbar-track { background: transparent; }
*::-webkit-scrollbar-thumb { background: color-mix(in srgb, var(--ui-base) 20%, transparent); border-radius: 999px; }

/* Pause infinite CSS animations during deterministic frame capture */
*, *::before, *::after { animation: none !important; transition: none !important; }

* { box-sizing: border-box; }
html, body {
  margin: 0; padding: 0; width: 100%; height: 100%;
  background: var(--ui-bg-sidebar);
  color: var(--ui-text-primary);
  font-family: var(--dt-font-sans);
  -webkit-font-smoothing: antialiased;
  overflow: hidden;
}

.hd-frame {
  width: 100%; height: 100%;
  display: flex; flex-direction: column;
  background: var(--ui-bg-chrome);
}

.hd-titlebar {
  height: 36px; flex: none;
  display: flex; align-items: center; gap: 10px;
  padding: 0 14px;
  background: var(--ui-bg-sidebar);
  border-bottom: 1px solid var(--ui-stroke-tertiary);
  font-size: 12px; color: var(--ui-text-secondary);
}

.hd-dots { display: flex; gap: 7px; margin-right: 6px; }
.hd-dots span { width: 11px; height: 11px; border-radius: 999px; display: block; }
.hd-dots span:nth-child(1) { background: #ff5f57; }
.hd-dots span:nth-child(2) { background: #febc2e; }
.hd-dots span:nth-child(3) { background: #28c840; }

.hd-crumb { font-weight: 600; color: var(--ui-text-primary); }
.hd-crumb-sep { opacity: 0.45; }
.hd-profile-pill {
  margin-left: auto;
  font-family: var(--dt-font-mono); font-size: 10.5px;
  padding: 2px 8px; border-radius: 999px;
  background: color-mix(in srgb, var(--ui-accent) 16%, transparent);
  border: 1px solid color-mix(in srgb, var(--ui-accent) 42%, transparent);
  color: color-mix(in srgb, var(--ui-accent) 70%, var(--ui-text-primary));
}

.hd-main {
  flex: 1; min-height: 0; display: flex; overflow: hidden;
}

.hd-nav {
  width: 172px; flex: none;
  background: var(--ui-bg-sidebar);
  border-right: 1px solid var(--ui-stroke-tertiary);
  padding: 10px 8px;
  display: flex; flex-direction: column; gap: 2px;
}

.hd-nav-item {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 10px; border-radius: 6px;
  font-size: 12px; color: var(--ui-text-secondary);
}
.hd-nav-item.active {
  background: var(--ui-row-active-background);
  color: var(--ui-text-primary); font-weight: 600;
}
.hd-nav-sec {
  font-size: 10px; font-weight: 600; letter-spacing: 0.06em;
  text-transform: uppercase; color: var(--ui-text-tertiary);
  padding: 10px 10px 4px;
}

.hd-content {
  flex: 1; min-width: 0; min-height: 0; overflow: hidden;
  display: flex; flex-direction: column;
  background: var(--ui-chat-surface-background);
}

/* The pane is exactly --hd-pane-w wide: like the host's zone seam, the hairline is painted outside it, never a border
   that takes a pixel from the plugin. */
.hd-right-pane {
  width: var(--hd-pane-w, 320px); flex: none;
  display: flex; flex-direction: column;
  background: var(--ui-bg-sidebar);
  box-shadow: -1px 0 0 var(--ui-stroke-secondary);
}

.hd-tabs {
  height: 33px; flex: none;
  display: flex; align-items: stretch; gap: 2px;
  padding: 0 8px;
  border-bottom: 1px solid var(--ui-stroke-tertiary);
  background: var(--ui-bg-sidebar);
}
.hd-tab {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 0 10px; font-size: 11.5px; color: var(--ui-text-secondary);
  border-bottom: 2px solid transparent;
}
.hd-tab.active {
  color: var(--ui-text-primary); font-weight: 600;
  border-bottom-color: var(--ui-accent);
}
.hd-pane-mount { flex: 1; min-height: 0; overflow: hidden; }

.hd-statusbar {
  height: 28px; flex: none;
  display: flex; align-items: center; justify-content: space-between;
  padding: 0 12px;
  background: var(--ui-bg-sidebar);
  border-top: 1px solid var(--ui-stroke-tertiary);
  font-size: 11px; color: var(--ui-text-secondary);
}
.hd-statusbar-left { display: flex; align-items: center; gap: 12px; }
.hd-statusbar-right { display: flex; align-items: center; gap: 10px; }

/* Chat column for split-view / workflow demo */
.hd-chat {
  flex: 1; min-width: 0; min-height: 0;
  display: flex; flex-direction: column;
  padding: 18px 22px 14px; gap: 12px; overflow: hidden;
}
.hd-msg { display: flex; flex-direction: column; gap: 6px; max-width: 100%; }
.hd-msg-user {
  align-self: flex-end; max-width: 86%;
  background: color-mix(in srgb, var(--ui-accent) 14%, var(--ui-bg-elevated));
  border: 1px solid color-mix(in srgb, var(--ui-accent) 34%, transparent);
  border-radius: 10px; padding: 9px 12px;
  font-size: 12.5px; line-height: 1.45; color: var(--ui-text-primary);
}
.hd-msg-role {
  font-size: 10.5px; font-weight: 600; color: var(--ui-text-tertiary);
  text-transform: uppercase; letter-spacing: 0.05em;
}
.hd-msg-bot {
  font-size: 12.5px; line-height: 1.5; color: color-mix(in srgb, var(--ui-base) 88%, transparent);
  display: flex; flex-direction: column; gap: 8px;
}
.hd-tool-chip {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 9px; border-radius: 6px; width: fit-content;
  background: var(--ui-bg-elevated);
  border: 1px solid var(--ui-stroke-secondary);
  font-family: var(--dt-font-mono); font-size: 11px;
  color: color-mix(in srgb, var(--ui-accent) 68%, var(--ui-text-primary));
}
.hd-tool-chip .dot { width: 6px; height: 6px; border-radius: 999px; background: var(--ui-success); }
.hd-tool-chip .dot.run { background: var(--ui-accent); }
.hd-tool-chip .dot.err { background: var(--dt-destructive); }
.hd-step-banner {
  margin-top: auto;
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 9px 12px; border-radius: 8px;
  background: linear-gradient(90deg, color-mix(in srgb, var(--ui-accent) 16%, transparent), color-mix(in srgb, var(--ui-success) 9%, transparent));
  border: 1px solid color-mix(in srgb, var(--ui-accent) 38%, transparent);
  font-size: 12px; color: var(--ui-text-primary);
}
.hd-step-badge {
  font-family: var(--dt-font-mono); font-size: 10.5px; font-weight: 700;
  padding: 2px 7px; border-radius: 999px;
  background: color-mix(in srgb, var(--ui-accent) 26%, transparent);
  color: color-mix(in srgb, var(--ui-accent) 60%, var(--ui-text-primary));
  flex: none;
}

/* Toast notification overlay for repo editor demo */
.hd-toast {
  position: fixed; bottom: 38px; right: 20px; z-index: 99;
  display: flex; align-items: center; gap: 8px;
  padding: 8px 13px; border-radius: 8px;
  background: color-mix(in srgb, var(--ui-success) 14%, var(--ui-bg-elevated));
  border: 1px solid color-mix(in srgb, var(--ui-success) 52%, transparent);
  color: color-mix(in srgb, var(--ui-success) 55%, var(--ui-text-primary)); font-size: 12px; font-weight: 500;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
}

/* Settings shell */
.hd-settings-wrap {
  max-width: 820px; margin: 0 auto; padding: 22px 28px; width: 100%;
}
.hd-settings-h1 { font-size: 17px; font-weight: 600; margin: 0 0 4px; }
.hd-settings-sub { font-size: 12px; color: var(--ui-text-secondary); margin: 0 0 16px; }
.hd-agent-settings {
  margin-top: 10px; padding-top: 14px;
  border-top: 1px solid var(--ui-stroke-tertiary);
}
.hd-agent-settings h3 { font-size: 12.5px; font-weight: 600; margin: 0 0 10px; color: var(--ui-text-primary); }
.hd-kv-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.hd-kv {
  border: 1px solid var(--ui-stroke-tertiary); border-radius: 7px;
  padding: 8px 10px; background: var(--ui-bg-elevated);
  display: flex; justify-content: space-between; align-items: center; font-size: 12px;
}
.hd-kv span:first-child { color: var(--ui-text-secondary); }
.hd-kv code { font-family: var(--dt-font-mono); font-size: 11px; color: var(--ui-text-primary); }
"""

# ---------------------------------------------------------------------------
# Shared Boot Helper (loads real /desktop/plugin.js and collects registrations)
# ---------------------------------------------------------------------------

THEME_BOOT_JS = "if (new URLSearchParams(location.search).get('theme') === 'light') document.documentElement.dataset.theme = 'light';"

BOOT_SNIPPET = r"""
  <script type="importmap">
  {
    "imports": {
      "@hermes/plugin-sdk": "/__harness/plugin-sdk.js",
      "react": "/__harness/react.js",
      "react/jsx-runtime": "/__harness/jsx-runtime.js"
    }
  }
  </script>
""" + f"  <script>{THEME_BOOT_JS}</script>\n"
