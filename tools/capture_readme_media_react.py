"""README capture harness: the real React 19 reconciler (`react-dom/client`) behind the harness's `react` import.

`python3 tools/capture_readme_media.py --serve-only --react real` (and the focus probe's `--react real`) serve this
instead of the zero-dependency shim: every scene then renders the unmodified `desktop/plugin.js` through the same
React the Hermes Desktop host ships (exact `react` / `react-dom` devDependencies, `bun install` first), so DOM node
identity and focus behave as in the host. The plugin SDK shim and mock data are unchanged; `__mount` / `__rerender`
keep the shim's contract (synchronous, every mounted root re-renders) on top of `createRoot` + `flushSync`.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_JS = "application/javascript; charset=utf-8"

# The host's React surface in one ES module, so the plugin, the SDK shim and the scenes share one React instance.
_VENDOR_ENTRY = """
import * as React from '{react}/index.js';
export const {{ Children, Fragment, StrictMode, createContext, createElement, forwardRef, memo, startTransition, useCallback,
  useContext, useDeferredValue, useEffect, useId, useImperativeHandle, useLayoutEffect, useMemo, useReducer, useRef,
  useState, useSyncExternalStore, useTransition }} = React;
export {{ jsx, jsxs }} from '{react}/jsx-runtime.js';
export {{ createRoot }} from '{react_dom}/client.js';
export {{ flushSync }} from '{react_dom}/index.js';
export default React;
"""

REAL_REACT_JS = r"""
import React, { createElement, createRoot, flushSync } from '/__harness/react-vendor.js';
export * from '/__harness/react-vendor.js';
export default React;

// Mounted roots in mount order, like the shim; `render` is the scene's root function (it may call hooks).
const roots = [];
function Root({ render }) { return render(); }

function renderRoot(r) {
  flushSync(() => r.root.render(createElement(Root, { render: r.component, tick: ++r.tick })));
}

/** Re-render every mounted root synchronously (the shim's contract): React reconciles, so unchanged nodes stay. */
export function __rerender() {
  roots.forEach(renderRoot);
}

export function __reset() {}

export function __mount(container, componentFn) {
  let r = roots.find(x => x.container === container);
  if (r) r.component = componentFn;
  else roots.push(r = { container, root: createRoot(container), component: componentFn, tick: 0 });
  renderRoot(r);
}
"""

REAL_JSX_RUNTIME_JS = "export { Fragment, jsx, jsxs } from '/__harness/react-vendor.js';\n"


def build_react_vendor(repo_root: Path = REPO_ROOT) -> str:
    """Bundle the installed `react` + `react-dom` (production build) into one browser ES module with `bun build`."""
    modules = repo_root / "node_modules"
    react, react_dom = modules / "react", modules / "react-dom"
    if not (react / "package.json").is_file() or not (react_dom / "package.json").is_file():
        raise FileNotFoundError(f"react / react-dom are not installed under {modules}: run `bun install` first")
    bun = shutil.which("bun")
    if bun is None:
        raise FileNotFoundError("bun is required to bundle the real React reconciler")
    with tempfile.TemporaryDirectory(prefix="factonio-react-") as tmp:
        entry, out = Path(tmp) / "entry.mjs", Path(tmp) / "react-vendor.js"
        entry.write_text(_VENDOR_ENTRY.format(react=react.as_posix(), react_dom=react_dom.as_posix()), encoding="utf-8")
        cmd = [bun, "build", str(entry), "--target=browser", "--format=esm", "--minify",
               "--define", 'process.env.NODE_ENV="production"', "--outfile", str(out)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=repo_root)
        if proc.returncode != 0 or not out.is_file():
            raise RuntimeError(f"bun build of the React vendor bundle failed ({proc.returncode}):\n{proc.stderr[-2000:]}")
        return out.read_text(encoding="utf-8")


def real_react_routes(repo_root: Path = REPO_ROOT) -> dict[str, tuple[str, str]]:
    """The virtual routes that swap the harness's `react` / `react/jsx-runtime` shims for the real reconciler."""
    return {
        "/__harness/react-vendor.js": (_JS, build_react_vendor(repo_root)),
        "/__harness/react.js": (_JS, REAL_REACT_JS),
        "/__harness/jsx-runtime.js": (_JS, REAL_JSX_RUNTIME_JS),
    }
