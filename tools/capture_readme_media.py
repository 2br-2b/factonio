#!/usr/bin/env python3
"""Render the real Factonio Desktop plugin (`desktop/plugin.js`) to generate README screenshots and GIFs.

Usage:
    # Preview every scene live in any browser (zero external dependencies):
    python3 tools/capture_readme_media.py --serve-only --port 18432
    # ... through the host's real React reconciler instead of the shim (after `bun install`):
    python3 tools/capture_readme_media.py --serve-only --port 18432 --react real

    # Capture the README PNGs plus every QA preview; each intervention and Insights scene's data-qa-overflow must be empty:
    python3 tools/capture_readme_media.py --capture --only sidebar,dashboard,inbox --out /tmp/media --qa-dir /tmp/media/qa

    # Build GIFs from captured frame directories (requires ffmpeg):
    python3 tools/capture_readme_media.py --encode-gifs --frames-dir /tmp/factonio-frames --out docs/images

The harness loads the unmodified ES module `desktop/plugin.js` in Chromium using an
import map pointing `@hermes/plugin-sdk`, `react`, and `react/jsx-runtime` to small
zero-dependency local shims, themed with authentic Hermes Desktop GitHub Dark + green accent tokens
(`?theme=light` on any harness page serves the GitHub Light preset instead).
"""

from __future__ import annotations

import argparse
import glob
import html
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# The stdlib-only asset modules sit next to this script; tests exec it by path (`spec_from_file_location`).
_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from capture_readme_media_insights import INSIGHTS_SCENES
from capture_readme_media_interventions import INTERVENTION_SCENES, MISSING_ITEMS
from capture_readme_media_mock import SHARED_MOCK_DATA_JS
from capture_readme_media_verify import VERIFY_SCENES
from capture_readme_media_scenes import (
    DASHBOARD_HTML,
    RAIL_LAYOUT_HTML,
    REPO_EDITOR_DEMO_HTML,
    SETTINGS_HTML,
    SIDEBAR_HTML,
    WORKFLOW_DEMO_HTML,
)
from capture_readme_media_shims import (
    BOOT_SNIPPET as BOOT_SNIPPET,
    DESKTOP_SHELL_CSS as DESKTOP_SHELL_CSS,
    JSX_RUNTIME_SHIM_JS,
    PLUGIN_SDK_SHIM_JS,
    REACT_SHIM_JS,
    THEME_BOOT_JS as THEME_BOOT_JS,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


VIRTUAL_ROUTES: dict[str, tuple[str, str]] = {
    "/__harness/react.js": ("application/javascript; charset=utf-8", REACT_SHIM_JS),
    "/__harness/jsx-runtime.js": ("application/javascript; charset=utf-8", JSX_RUNTIME_SHIM_JS),
    "/__harness/plugin-sdk.js": ("application/javascript; charset=utf-8", PLUGIN_SDK_SHIM_JS),
    "/__harness/mock-data.js": ("application/javascript; charset=utf-8", SHARED_MOCK_DATA_JS),
    "/__harness/dashboard.html": ("text/html; charset=utf-8", DASHBOARD_HTML),
    "/__harness/sidebar.html": ("text/html; charset=utf-8", SIDEBAR_HTML),
    "/__harness/rail-layout.html": ("text/html; charset=utf-8", RAIL_LAYOUT_HTML),
    "/__harness/settings.html": ("text/html; charset=utf-8", SETTINGS_HTML),
    "/__harness/workflow-demo.html": ("text/html; charset=utf-8", WORKFLOW_DEMO_HTML),
    "/__harness/repo-editor-demo.html": ("text/html; charset=utf-8", REPO_EDITOR_DEMO_HTML),
}


class HarnessHandler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[str, str]] = VIRTUAL_ROUTES

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in self.routes:
            ctype, body = self.routes[path]
            self._send_bytes(ctype, body.encode("utf-8"))
        else:
            self._serve_repo_file(path)

    def _serve_repo_file(self, path: str) -> None:
        target = _contained_repo_file(path)
        if target is None:
            self.send_error(404)
            return
        with open(target, "rb") as fh:
            data = fh.read()
        self._send_bytes(_file_content_type(target), data)

    def _send_bytes(self, ctype: str, data: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


_REPO_ROOT_STR = os.path.realpath(REPO_ROOT)

# Constant Content-Type values keyed by suffix, so no request bytes ever reach a response header.
_CONTENT_TYPES: dict[str, str] = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".gif": "image/gif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}


def _contained_repo_file(url_path: str) -> str | None:
    """Return the real path of a regular file under REPO_ROOT for `url_path`, else None."""
    rel = url_path.lstrip("/")
    if not rel or "\\" in rel or "\0" in rel:
        return None
    fullpath = os.path.realpath(os.path.join(_REPO_ROOT_STR, rel))
    if not fullpath.startswith(_REPO_ROOT_STR + os.sep):
        return None
    return fullpath if os.path.isfile(fullpath) else None


def _file_content_type(target: str) -> str:
    return _CONTENT_TYPES.get(os.path.splitext(target)[1].lower(), "application/octet-stream")


def encode_gif(frame_paths: list[Path], durations_s: list[float], out_gif: Path, width: int = 960) -> None:
    """Encode PNG frames into a high-quality, compact 2-pass palette GIF via ffmpeg."""
    concat_file = out_gif.with_suffix(".concat.txt")
    palette_file = out_gif.with_suffix(".palette.png")
    lines: list[str] = []
    for p, dur in zip(frame_paths, durations_s, strict=False):
        lines.append(f"file '{p.resolve()}'")
        lines.append(f"duration {dur:.2f}")
    # Repeat last frame per ffmpeg concat demuxer requirement
    lines.append(f"file '{frame_paths[-1].resolve()}'")
    concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
                "-vf", f"scale={width}:-1:flags=lanczos,palettegen=max_colors=256:stats_mode=diff",
                str(palette_file),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
                "-i", str(palette_file),
                "-lavfi", f"scale={width}:-1:flags=lanczos[x];[x][1:v]paletteuse=dither=sierra2_4a",
                "-loop", "0",
                str(out_gif),
            ],
            check=True,
            capture_output=True,
        )
    finally:
        concat_file.unlink(missing_ok=True)
        palette_file.unlink(missing_ok=True)


def harness_handler(react: str = "shim") -> type[HarnessHandler]:
    """The request handler serving `react` as the zero-dependency shim, or (`real`) the host's React reconciler."""
    if react == "shim":
        return HarnessHandler
    if react != "real":
        raise ValueError(f"unknown --react {react!r}: expected shim or real")
    from capture_readme_media_react import real_react_routes

    class RealReactHarnessHandler(HarnessHandler):
        routes = {**VIRTUAL_ROUTES, **real_react_routes()}

    return RealReactHarnessHandler


def serve(port: int, react: str = "shim") -> None:
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("127.0.0.1", port), harness_handler(react)) as httpd:
        print(f"Serving Factonio Desktop capture harness on http://127.0.0.1:{port}", flush=True)
        for route in [r for r in sorted(VIRTUAL_ROUTES) if r.endswith(".html")]:
            print(f"  http://127.0.0.1:{port}{route}", flush=True)
        httpd.serve_forever()


VALID_TARGETS = ("dashboard", "inbox", "sidebar", "settings", "workflow", "repo-editor", "architecture")
DEFAULT_CAPTURE_TARGETS = ("dashboard", "inbox", "sidebar", "settings", "workflow", "repo-editor")
GIF_TARGETS = frozenset({"workflow", "repo-editor"})


def find_chrome() -> str:
    """Locate a headless Chromium / Chrome binary across Linux, macOS, and Playwright caches."""
    found = _chrome_from_env() or _chrome_on_path() or _chrome_mac_app() or _chrome_playwright_cache()
    if found:
        return found
    raise FileNotFoundError(
        "Could not find Chrome/Chromium. Install chromium/google-chrome, run `npx playwright install chromium`, "
        "or set CHROME_BIN=/path/to/chrome."
    )


def _chrome_from_env() -> str | None:
    """``CHROME_BIN`` when set (a missing file is an error), else None."""
    env_chrome = os.environ.get("CHROME_BIN", "").strip()
    p = Path(env_chrome).expanduser()
    if not env_chrome:
        return None
    elif p.is_file():
        return str(p)
    else:
        raise FileNotFoundError(f"CHROME_BIN points to a missing file: {env_chrome}")


def _chrome_on_path() -> str | None:
    names = (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
        "chrome-headless-shell",
        "brave-browser",
        "microsoft-edge",
    )
    return next((hit for name in names if (hit := shutil.which(name))), None)


def _chrome_mac_app() -> str | None:
    mac_paths = (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    )
    return next((mp for mp in mac_paths if Path(mp).is_file()), None)


def _chrome_playwright_cache() -> str | None:
    cache_roots = (
        Path.home() / ".cache" / "ms-playwright",
        Path.home() / "Library" / "Caches" / "ms-playwright",
    )
    binaries = ("chrome-headless-shell", "chrome", "Google Chrome for Testing")
    candidates = [
        hit
        for root in cache_roots
        if root.is_dir()
        for binary in binaries
        for hit in glob.glob(str(root / "chromium*" / "**" / binary), recursive=True)
    ]
    return next((path for path in sorted(candidates, reverse=True) if Path(path).is_file()), None)


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def check_deps() -> int:
    """Report availability of headless Chrome/Chromium and ffmpeg."""
    ok = _check_chrome()
    _check_ffmpeg()
    return 0 if ok else 1


def _check_chrome() -> bool:
    try:
        chrome = find_chrome()
        print(f"  [OK  ] chrome: {chrome}")
    except FileNotFoundError as exc:
        print(f"  [FAIL] chrome: {exc}")
        return False
    return True


def _check_ffmpeg() -> None:
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        print(f"  [OK  ] ffmpeg: {ffmpeg}")
    else:
        print("  [WARN] ffmpeg: not found on PATH (needed only for GIF targets: workflow, repo-editor)")
        print("         Install with: brew install ffmpeg | sudo apt install ffmpeg | sudo dnf install ffmpeg")


def _verify_image(path: Path, expected_magic: bytes) -> None:
    data = path.read_bytes()
    if len(data) < len(expected_magic) or not data.startswith(expected_magic):
        raise RuntimeError(f"Generated file {path} failed {expected_magic!r} header validation ({len(data)} bytes)")


def parse_targets(raw_only: list[str] | None) -> list[str]:
    selected: list[str] = []
    tokens = (name for item in raw_only or [] for tok in item.split(",") if (name := tok.strip().lower()))
    for name in tokens:
        _select_target(selected, name)
    return selected or list(DEFAULT_CAPTURE_TARGETS)


def _select_target(selected: list[str], name: str) -> None:
    if name == "all":
        _merge_targets(selected, DEFAULT_CAPTURE_TARGETS)
    elif name not in VALID_TARGETS:
        raise ValueError(f"Unknown target {name!r}. Valid targets: all, {', '.join(VALID_TARGETS)}")
    else:
        _merge_targets(selected, (name,))


def _merge_targets(selected: list[str], names: tuple[str, ...]) -> None:
    selected.extend([t for t in names if t not in selected])


def capture_url(chrome: str, url: str, dest: Path, width: int, height: int, scale: int = 2) -> None:
    """Render a URL in headless Chromium and save a crisp PNG screenshot."""
    subprocess.run(
        [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--hide-scrollbars",
            f"--force-device-scale-factor={scale}",
            f"--window-size={width},{height}",
            "--virtual-time-budget=2500",
            f"--screenshot={dest}",
            url,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    _verify_image(dest, b"\x89PNG")


# target -> (harness page, viewport width, viewport height) for the static PNG captures.
STATIC_CAPTURES = {
    "dashboard": ("dashboard.html", 1440, 1160),
    "inbox": ("dashboard.html?scene=decision", 1440, 1160),
    "sidebar": ("sidebar.html", 1100, 1760),
    "settings": ("settings.html", 980, 1660),
}
# target -> further committed captures (file name, harness page, viewport) written to docs/images beside `<target>.png`.
PUBLISHED_EXTRA_CAPTURES = {
    "dashboard": (("insights.png", "dashboard.html?tab=insights", 1440, 1160),),
}
# target -> QA-only variants (file name, harness page, viewport) written to --qa-dir, never docs/images.
QA_STATIC_CAPTURES = {
    "sidebar": (
        ("sidebar-260.png", "sidebar.html?pane=260", 1040, 1560),
        ("sidebar-280.png", "sidebar.html?pane=280", 1060, 1560),
        ("sidebar-480.png", "sidebar.html?pane=480", 1260, 1560),
        ("sidebar-560.png", "sidebar.html?pane=560", 1340, 1560),
        ("sidebar-260-archive.png", "sidebar.html?pane=260&archive=1", 1040, 1560),
        ("sidebar-280-archive.png", "sidebar.html?pane=280&archive=1", 1060, 1560),
        ("sidebar-320-archive.png", "sidebar.html?pane=320&archive=1", 1100, 1560),
        ("sidebar-480-archive.png", "sidebar.html?pane=480&archive=1", 1260, 1560),
        ("sidebar-560-archive.png", "sidebar.html?pane=560&archive=1", 1340, 1560),
        # Inbox lanes: calm (nothing blocks, five maintenance items) and blocking (one hold control) at 320 and 560 px.
        ("sidebar-320-calm.png", "sidebar.html?pane=320&scene=calm&popover=1", 1100, 1560),
        ("sidebar-560-calm.png", "sidebar.html?pane=560&scene=calm", 1340, 1560),
        ("sidebar-320-blocking.png", "sidebar.html?pane=320&scene=blocking", 1100, 1560),
        ("sidebar-560-blocking.png", "sidebar.html?pane=560&scene=blocking", 1340, 1560),
        # `?theme=light` serves the GitHub Light host tokens on every page.
        ("sidebar-320-calm-light.png", "sidebar.html?pane=320&scene=calm&popover=1&theme=light", 1100, 1560),
        ("sidebar-320-blocking-light.png", "sidebar.html?pane=320&scene=blocking&theme=light", 1100, 1560),
        # The open Unit's verification states (`?scene=verify-<name>`): all eight at 320 px, `pending` narrow, wide, light.
        *((f"sidebar-320-verify-{n}.png", f"sidebar.html?pane=320&scene=verify-{n}", 1100, 1560) for n in VERIFY_SCENES),
        ("sidebar-260-verify-pending.png", "sidebar.html?pane=260&scene=verify-pending", 1040, 1560),
        ("sidebar-560-verify-pending.png", "sidebar.html?pane=560&scene=verify-pending", 1340, 1560),
        ("sidebar-320-verify-pending-light.png", "sidebar.html?pane=320&scene=verify-pending&theme=light", 1100, 1560),
    ),
    "dashboard": (
        ("dashboard-calm.png", "dashboard.html?scene=calm", 1440, 1160),
        ("dashboard-blocking.png", "dashboard.html?scene=blocking", 1440, 1160),
        ("dashboard-blocking-light.png", "dashboard.html?scene=blocking&theme=light", 1440, 1160),
        ("dashboard-ledger-ready-light.png", "dashboard.html?tab=ledger&draft=ready&theme=light", 1440, 1160),
    ),
    "settings": (("settings-light.png", "settings.html?theme=light", 980, 1660),),
}
# The intervention card scenes (`?scene=`, plus the recovery's `present` re-check): each at 1440 px (the Work tab) and
# in a 320 and a 260 px sidebar, then the dashboard's other `missing` items. Each is also read for its
# `data-qa-overflow`, which must be empty (`qa-overflow.json` in --qa-dir).
_IV_QUERIES = tuple((s, f"scene={s}") for s in INTERVENTION_SCENES[:2]) + (("recovery-present", "scene=recovery&check=present"),) \
    + tuple((s, f"scene={s}") for s in INTERVENTION_SCENES[2:])
INTERVENTION_QA = {
    "sidebar": tuple((f"sidebar-{w}-{name}.png", f"sidebar.html?pane={w}&{query}", w + 780, 3600 if name == "missing" else 2400)
                     for name, query in _IV_QUERIES for w in (320, 260)),
    "dashboard": tuple((f"dashboard-{name}.png", f"dashboard.html?{query}", 1440, 1600) for name, query in _IV_QUERIES)
    + tuple((f"dashboard-missing-{name}.png", f"dashboard.html?scene=missing&tab=work&item={item}", 1440, 1600) for name, item in MISSING_ITEMS),
}
# The Insights scenes: Performance wide and dark, narrow and light, then each `?scene=insights-<name>` (an older
# backend's legacy Insights, pending, empty, call data unavailable, a retryable failure, a failed live refresh over
# loaded plots); also read for `data-qa-overflow`.
INSIGHTS_QA = {
    "dashboard": (("dashboard-insights.png", "dashboard.html?tab=insights", 1440, 2200),
                  ("dashboard-insights-390-light.png", "dashboard.html?tab=insights&theme=light", 390, 3600),
                  ("dashboard-insights-legacy.png", "dashboard.html?tab=insights&scene=insights-legacy&range=24h", 1440, 1400),
                  *((f"dashboard-insights-{s}.png", f"dashboard.html?tab=insights&scene=insights-{s}", 1440, 2200) for s in INSIGHTS_SCENES[1:])),
}
_QA_OVERFLOW_RE = re.compile(r'\bdata-qa-overflow="([^"]*)"')


QaPage = tuple[str, str, int, int]  # (QA file name, harness page, viewport width, viewport height)


def _page_overflow(chrome: str, url: str, width: int, height: int) -> str | None:
    """The `data-qa-overflow` one harness page sets once rendered in headless Chromium (None: the page set none)."""
    proc = subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars", f"--window-size={width},{height}",
         "--virtual-time-budget=5000", "--dump-dom", url],
        check=True, capture_output=True, text=True, timeout=120,
    )
    found = _QA_OVERFLOW_RE.search(proc.stdout)
    return html.unescape(found.group(1)) if found else None


def qa_overflow(chrome: str, pages: Sequence[QaPage], base: str | None = None) -> dict[str, str | None]:
    """Each page's `data-qa-overflow` by QA file name with every card disclosure open (`&qa=1`), read four at a time;
    without `base` the harness is served here. Every intervention page carries a query, so `&qa=1` appends to it."""
    httpd, served = (None, base) if base is not None else _start_capture_server()
    try:
        with ThreadPoolExecutor(4) as pool:
            found = pool.map(lambda p: _page_overflow(chrome, f"{served}/__harness/{p[1]}&qa=1", p[2], p[3]), pages)
            return dict(zip([p[0] for p in pages], found, strict=True))
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()


def _capture_interventions(chrome: str, base: str, targets: list[str], qa_dir: Path) -> dict[str, str | None]:
    """Capture every intervention and Insights scene variant of `targets` into `qa_dir`; return each one's `data-qa-overflow`."""
    pages = [v for t in targets for v in (*INTERVENTION_QA.get(t, ()), *INSIGHTS_QA.get(t, ()))]
    for name, page, width, height in pages:
        capture_url(chrome, f"{base}/__harness/{page}", qa_dir / name, width, height, scale=2)
        print(f"Wrote QA preview {qa_dir / name}")
    report = qa_overflow(chrome, pages, base)
    for name, found in report.items():
        print(f"data-qa-overflow {name}: {found!r}")
    (qa_dir / "qa-overflow.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def _capture_static(chrome: str, base: str, out_dir: Path, targets: list[str], qa_dir: Path | None) -> dict[str, str | None]:
    """Static PNG screenshots plus the QA previews; returns the intervention scenes' `data-qa-overflow` (with --qa-dir)."""
    for target, (page, width, height) in STATIC_CAPTURES.items():
        if target in targets:
            dest = out_dir / f"{target}.png"
            capture_url(chrome, f"{base}/__harness/{page}", dest, width, height, scale=2)
            print(f"Wrote {dest} ({dest.stat().st_size} bytes)")
    for name, page, width, height in (v for t in targets for v in PUBLISHED_EXTRA_CAPTURES.get(t, ())):
        dest = out_dir / name
        capture_url(chrome, f"{base}/__harness/{page}", dest, width, height, scale=2)
        print(f"Wrote {dest} ({dest.stat().st_size} bytes)")
    qa_variants = [v for t in targets for v in QA_STATIC_CAPTURES.get(t, ())] if qa_dir is not None else []
    for name, page, width, height in qa_variants:
        qa_dest = (qa_dir or out_dir) / name
        capture_url(chrome, f"{base}/__harness/{page}", qa_dest, width, height, scale=2)
        print(f"Wrote QA preview {qa_dest}")
    if "architecture" in targets or qa_dir is not None:
        arch_dest = (qa_dir or out_dir) / "architecture.png"
        if "architecture" in targets or (REPO_ROOT / "docs" / "images" / "architecture.svg").is_file():
            capture_url(chrome, f"{base}/docs/images/architecture.svg", arch_dest, 1080, 530, scale=2)
            print(f"Wrote QA preview {arch_dest} ({arch_dest.stat().st_size} bytes)")
    return _capture_interventions(chrome, base, targets, qa_dir) if qa_dir is not None else {}


def _capture_gif_demo(
    chrome: str,
    base: str,
    tmp_path: Path,
    out_dir: Path,
    qa_dir: Path | None,
    *,
    name: str,
    page: str,
    size: tuple[int, int],
    durations: list[float],
    keyframes: tuple[int, ...],
) -> None:
    """Capture one stepped demo page frame-by-frame, encode `demo-<name>.gif`, and copy QA keyframes."""
    frames_dir = tmp_path / name
    frames_dir.mkdir()
    frames = _capture_frames(chrome, base, frames_dir, page, size, len(durations))
    out_gif = out_dir / f"demo-{name}.gif"
    encode_gif(frames, durations, out_gif, width=size[0])
    _verify_image(out_gif, b"GIF89a")
    print(f"Wrote {out_gif} ({out_gif.stat().st_size} bytes)")
    if qa_dir is not None:
        _copy_keyframes(qa_dir, name, frames, keyframes)


def _capture_frames(
    chrome: str, base: str, frames_dir: Path, page: str, size: tuple[int, int], count: int
) -> list[Path]:
    width, height = size
    frames: list[Path] = []
    for i in range(count):
        frame = frames_dir / f"frame_{i:02d}.png"
        capture_url(chrome, f"{base}/__harness/{page}?step={i}", frame, width, height, scale=2)
        frames.append(frame)
    return frames


def _copy_keyframes(qa_dir: Path, name: str, frames: list[Path], keyframes: tuple[int, ...]) -> None:
    for idx in keyframes:
        qa_dest = qa_dir / f"{name}_step{idx}.png"
        shutil.copy2(frames[idx], qa_dest)
        print(f"Wrote QA keyframe {qa_dest}")


def capture_selected(out_dir: Path, targets: list[str], qa_dir: Path | None = None) -> dict[str, str | None]:
    """Render the requested static screenshots and animated GIFs into `out_dir`; returns `_capture_static`'s report."""
    chrome = find_chrome()
    _require_ffmpeg_for(targets)
    _prepare_output_dirs(out_dir, qa_dir)
    httpd, base = _start_capture_server()
    try:
        report = _capture_static(chrome, base, out_dir, targets, qa_dir)
        if any(t in GIF_TARGETS for t in targets):
            _capture_gifs(chrome, base, out_dir, targets, qa_dir)
    finally:
        httpd.shutdown()
    return report


def _require_ffmpeg_for(targets: list[str]) -> None:
    if any(t in GIF_TARGETS for t in targets) and not find_ffmpeg():
        raise FileNotFoundError(
            "ffmpeg is required to encode GIF targets (workflow, repo-editor). "
            "Install ffmpeg or restrict capture to static PNGs with --only dashboard,sidebar,settings."
        )


def _prepare_output_dirs(out_dir: Path, qa_dir: Path | None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    if qa_dir is not None:
        qa_dir.mkdir(parents=True, exist_ok=True)


def _start_capture_server(handler: type[HarnessHandler] = HarnessHandler) -> tuple[socketserver.TCPServer, str]:
    """Serve the harness on an ephemeral loopback port in a daemon thread; return the server and base URL."""

    class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    httpd = ThreadedServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{port}"


# Marketplace gallery stills exported alongside demo-workflow.gif (Hermes catalog caps screenshots at 6).
WORKFLOW_STILLS: tuple[tuple[int, str, str], ...] = (
    (1, "workflow-1-define-design.png", "STEP 1 / 6"),
    (2, "workflow-2-parallel-build.png", "STEP 2 / 6"),
    (3, "workflow-3-isolated-verify.png", "STEP 3 / 6"),
    (4, "workflow-4-behavior-catch.png", "STEP 4 / 6"),
    (5, "workflow-5-bounded-retry.png", "STEP 5 / 6"),
    (7, "workflow-6-merged-drawer.png", "STEP 6 / 6"),
)


def _capture_workflow_stills(chrome: str, base: str, out_dir: Path, size: tuple[int, int]) -> None:
    """Render the 6 Marketplace workflow stills with STEP 1..6 / 6 badges into `out_dir`."""
    from urllib.parse import urlencode

    width, height = size
    for step_idx, filename, badge in WORKFLOW_STILLS:
        dest = out_dir / filename
        query = urlencode({"step": step_idx, "badge": badge})
        capture_url(chrome, f"{base}/__harness/workflow-demo.html?{query}", dest, width, height, scale=2)
        print(f"Wrote {dest} ({dest.stat().st_size} bytes)")


def _capture_gifs(chrome: str, base: str, out_dir: Path, targets: list[str], qa_dir: Path | None) -> None:
    demos: tuple[tuple[str, str, tuple[int, int], list[float], tuple[int, ...]], ...] = (
        ("workflow", "workflow-demo.html", (960, 840), [2.2, 2.6, 2.0, 2.2, 3.0, 2.0, 2.8, 3.2], (0, 1, 4, 6, 7)),
        ("repo-editor", "repo-editor-demo.html", (1080, 640), [2.0, 1.8, 1.5, 1.5, 2.0, 3.0], (0, 1, 2, 3, 4, 5)),
    )
    with tempfile.TemporaryDirectory(prefix="factonio-media-") as tmp:
        tmp_path = Path(tmp)
        for name, page, size, durations, keyframes in [d for d in demos if d[0] in targets]:
            _capture_gif_demo(
                chrome, base, tmp_path, out_dir, qa_dir,
                name=name, page=page, size=size, durations=durations, keyframes=keyframes,
            )
            if name == "workflow":
                _capture_workflow_stills(chrome, base, out_dir, size)


def capture_all(out_dir: Path) -> None:
    """Backwards-compatible helper capturing all README PNGs and GIFs."""
    capture_selected(out_dir, list(DEFAULT_CAPTURE_TARGETS))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Factonio README media harness and GIF encoder.")
    parser.add_argument("--check-deps", action="store_true", help="Check Chrome/Chromium and ffmpeg availability.")
    parser.add_argument("--capture", action="store_true", help="Capture README screenshots and animated GIFs.")
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        help="Comma-separated target(s) for --capture: all, dashboard, inbox, sidebar, settings, workflow, repo-editor, architecture.",
    )
    parser.add_argument(
        "--qa-dir",
        type=Path,
        default=None,
        help="Optional scratch directory for the QA previews (GIF keyframes, architecture.svg, the intervention and Insights scenes); its "
             "qa-overflow.json lists each scene's data-qa-overflow, and a non-empty one exits 1.",
    )
    parser.add_argument("--serve-only", action="store_true",
                        help="Serve the live HTML harness for browser inspection/capture. Insights states: dashboard.html?tab=insights&scene="
                             f"insights-{{{','.join(INSIGHTS_SCENES)}}}; every page lists its mocked API requests in window.__harnessRequests.")
    parser.add_argument("--port", type=int, default=18432, help="Loopback port (default: 18432).")
    parser.add_argument("--react", choices=("shim", "real"), default="shim",
                        help="--serve-only renderer: the zero-dependency shim (default) or the host's real React (bun install first).")
    parser.add_argument("--encode-gifs", action="store_true", help="Encode GIFs from captured PNG frames.")
    parser.add_argument("--frames-dir", type=Path, default=None, help="Directory containing workflow/ and repo-editor/ PNG frames.")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "docs" / "images", help="Output directory for PNGs and GIFs.")
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if args.check_deps:
        return check_deps()
    elif args.capture:
        return _run_capture(args)
    elif args.serve_only:
        serve(args.port, args.react)
        return 0
    elif args.encode_gifs:
        return _run_encode_gifs(args)
    parser.print_help()
    return 0


def _run_capture(args: argparse.Namespace) -> int:
    try:
        targets = parse_targets(args.only)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return _capture_and_report(args, targets)


def _capture_and_report(args: argparse.Namespace, targets: list[str]) -> int:
    try:
        report = capture_selected(args.out, targets, qa_dir=args.qa_dir)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    clipped = {name: found for name, found in report.items() if found != ""}
    for name, found in clipped.items():
        print(f"Error: {name} data-qa-overflow is {found!r}, expected empty", file=sys.stderr)
    return 1 if clipped else 0


def _run_encode_gifs(args: argparse.Namespace) -> int:
    if not args.frames_dir:
        print("Error: --frames-dir is required with --encode-gifs", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    _encode_frames_dir(args.frames_dir / "workflow", args.out / "demo-workflow.gif",
                       [2.1, 2.0, 2.0, 2.2, 2.8, 2.0, 2.4, 3.0], width=960)
    _encode_frames_dir(args.frames_dir / "repo-editor", args.out / "demo-repo-editor.gif",
                       [2.0, 1.8, 1.5, 1.5, 2.0, 2.8], width=1080)
    return 0


def _encode_frames_dir(frames_dir: Path, out_gif: Path, durations: list[float], *, width: int) -> None:
    frames = sorted(frames_dir.glob("frame_*.png"))
    if frames:
        encode_gif(frames, durations[: len(frames)], out_gif, width=width)
        print(f"Wrote {out_gif} ({out_gif.stat().st_size} bytes)")


if __name__ == "__main__":
    raise SystemExit(main())
