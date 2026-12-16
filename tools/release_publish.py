#!/usr/bin/env python3
"""Thin GitHub/Actions shell of the owner-only **Release** workflow (stdlib only).

``admit`` (read-only token) and ``publish`` (the isolated job's ``contents: write`` token) gather facts from the
Actions environment, the pinned checkout, the verification evidence and GitHub, ask `tools/release_policy.py` for each
decision and perform only the permitted request, in this order: re-admit, prove the candidate is still on main, prove
the tag and every release for it (drafts included) are absent, create the tag, re-check its target, main membership
and release absence, create the release, then confirm both by fresh reads. Nothing is ever updated, moved or deleted;
on any refusal or uncertainty it stops and reports what was attempted. `tools/release_probe.py` runs ``admit`` and
``publish`` against an inert transport. Never run this file by hand with a real token.

Usage (in .github/workflows/release.yml only): ``python3 -B tools/release_publish.py admit|publish``
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import ssl
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol

import release_policy as policy

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
TIMEOUT_SECONDS = 30
API_PREFIX = f"/repos/{policy.REPOSITORY}"
RUNBOOK = "docs/releasing.md"
# Plain path segments and an optional plain query: no percent-escapes, backslashes, controls, spaces or fragments.
_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+)+(?:\?[A-Za-z0-9_=&]+)?")


class TransportError(Exception):
    """The request's outcome is unknown (network, timeout, oversize response): never evidence of absence."""


class Transport(Protocol):
    def request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, Any]: ...


Reader = Callable[[str], Optional[str]]


class GitHub:
    """Bounded HTTPS requests to the canonical API host, only under ``/repos/omnim-ai/factonio/``.

    ``http.client`` never follows a redirect: a 3xx surfaces as its own status, so the token never leaves the host."""

    HOST = "api.github.com"

    def __init__(self, token: str, connect: Optional[Callable[[], Any]] = None) -> None:
        if not token:
            policy.refuse("GH_TOKEN is missing")
        if policy.API_URL != f"https://{self.HOST}":
            policy.refuse("the release API endpoint is not canonical")
        self._token = token
        self._connect = connect or (lambda: http.client.HTTPSConnection(
            self.HOST, timeout=TIMEOUT_SECONDS, context=ssl.create_default_context()))

    def request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, Any]:
        route = path.partition("?")[0]
        if not _PATH_RE.fullmatch(path) or not route.startswith(f"{API_PREFIX}/") \
                or any(segment in (".", "..") for segment in route.split("/")):
            policy.refuse(f"refusing a request outside {API_PREFIX}: {policy.shown(path)}")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {self._token}",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "factonio-release",
                   **({"Content-Type": "application/json"} if data is not None else {})}
        conn = self._connect()
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            status, raw = resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(f"{method} {path} failed: {type(exc).__name__}") from None
        finally:
            conn.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise TransportError(f"{method} {path} returned an oversized response")
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, None


@dataclass
class Outcome:
    outcome: str  # published | denied (no write attempted) | stopped (after attempting a write)
    reason: str
    writes: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"outcome": self.outcome, "reason": self.reason, "writes": self.writes}


def admit(env: Mapping[str, str], transport: Transport, files: Reader) -> tuple[policy.Context, str]:
    """Context, version and this attempt's identities; returns the binding admission vouches for."""
    ctx = policy.context(env)
    version = policy.admit_version(env.get("RELEASE_VERSION"), files("plugin.yaml"), files("dashboard/manifest.json"))
    status, run = transport.request("GET", f"{API_PREFIX}/actions/runs/{ctx.run_id}/attempts/{ctx.attempt}")
    policy.check_attempt(ctx, status, run)
    return ctx, version


def _prove_on_main(transport: Transport, sha: str) -> None:
    tip = policy.main_tip(*transport.request("GET", f"{API_PREFIX}/git/ref/heads/{policy.MAIN_BRANCH}"))
    compared = (None, None) if tip == sha else transport.request("GET", f"{API_PREFIX}/compare/{sha}...{tip}")
    policy.check_on_main(sha, tip, *compared)


def _prove_releases_absent(transport: Transport, tag: str) -> None:
    page = 1
    while True:
        policy.check_page_budget(page)
        path = f"{API_PREFIX}/releases?per_page={policy.RELEASES_PER_PAGE}&page={page}"
        if policy.check_release_page(tag, page, *transport.request("GET", path)):
            return
        page += 1


def _attempt(writes: list[dict[str, str]], cancelled: Callable[[], bool], op: str, tag: str, sha: str) -> None:
    """Record ``op`` just before it is sent (a failed or unknown write still counts); refuse once cancelled."""
    if cancelled():
        policy.refuse(f"the job was cancelled before {op}")
    writes.append({"op": op, "tag": tag, "sha": sha})


def _create(transport: Transport, ctx: policy.Context, tag: str, writes: list[dict[str, str]],
            cancelled: Callable[[], bool]) -> int:
    _prove_on_main(transport, ctx.sha)
    policy.check_tag_absent(tag, *transport.request("GET", f"{API_PREFIX}/git/ref/tags/{tag}"))
    _prove_releases_absent(transport, tag)
    _attempt(writes, cancelled, policy.CREATE_TAG, tag, ctx.sha)
    policy.check_tag_created(tag, ctx.sha, *transport.request(
        "POST", f"{API_PREFIX}/git/refs", {"ref": f"refs/tags/{tag}", "sha": ctx.sha}))
    # Only the creator of the exact tag continues, after re-proving its target, main membership and release absence.
    policy.check_tag_target(tag, ctx.sha, *transport.request("GET", f"{API_PREFIX}/git/ref/tags/{tag}"))
    _prove_on_main(transport, ctx.sha)
    _prove_releases_absent(transport, tag)
    _attempt(writes, cancelled, policy.CREATE_RELEASE, tag, ctx.sha)
    release_id = policy.check_release_created(tag, *transport.request(
        "POST", f"{API_PREFIX}/releases", policy.release_request(tag, ctx.sha, ctx)))
    policy.check_release_published(tag, release_id, *transport.request("GET", f"{API_PREFIX}/releases/{release_id}"))
    policy.check_tag_target(tag, ctx.sha, *transport.request("GET", f"{API_PREFIX}/git/ref/tags/{tag}"))
    return release_id


def _stopped(reason: str, writes: list[dict[str, str]]) -> str:
    done = ", ".join(w["op"] for w in writes)
    tag, sha = writes[0]["tag"], writes[0]["sha"]
    return (f"{reason}. Stopped after attempting {done} for {tag} at {sha}: effects may be partial or unknown. "
            f"Inspect the tag and every release for {tag} before any new attempt; nothing was repaired ({RUNBOOK})")


def publish(env: Mapping[str, str], transport: Transport, files: Reader, reports: Reader,
            cancelled: Callable[[], bool] = lambda: False) -> Outcome:
    """Re-admit, check bound evidence, then create the tag and release; never update, move or delete anything."""
    writes: list[dict[str, str]] = []
    try:
        ctx, version = admit(env, transport, files)
        policy.check_admitted(env.get("RELEASE_ADMITTED"), ctx, version)
        policy.check_evidence(env.get("RELEASE_EVIDENCE"), ctx)
        for name in policy.BENCHMARKS:
            policy.check_benchmark(name, reports(name), ctx.sha)
        tag = policy.tag_for(version)
        release_id = _create(transport, ctx, tag, writes, cancelled)
    except (policy.Refusal, TransportError) as exc:
        reason = str(exc)
    except Exception as exc:  # fail closed: an unexpected error after a write must still report it as stopped
        reason = f"unexpected {type(exc).__name__}: {policy.shown(str(exc))}"
    else:
        return Outcome("published", f"published {tag} at {ctx.sha} (release {release_id}); tag target confirmed", writes)
    return Outcome("stopped", _stopped(reason, writes), writes) if writes else Outcome("denied", reason, writes)


def read_contained(root: Path, rel: str) -> Optional[str]:
    """UTF-8 text of a regular file inside ``root`` (no symlinks), else ``None``; oversize or non-UTF-8 refuses."""
    path = root / rel
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if path.is_symlink() or not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
        return None
    with resolved.open("rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES or b"\0" in data:
        policy.refuse(f"{rel} is oversized or binary")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise policy.Refusal(f"{rel} is not UTF-8") from None


def _append(env: Mapping[str, str], name: str, text: str) -> None:
    target = env.get(name)
    if target:
        with open(target, "a", encoding="utf-8") as out:
            out.write(text)


def _run_admit(env: Mapping[str, str]) -> int:
    root = Path.cwd()
    try:
        ctx, version = admit(env, GitHub(env.get("GH_TOKEN", "")), lambda rel: read_contained(root, rel))
    except (policy.Refusal, TransportError) as exc:
        print(f"::error::Release admission refused: {exc}")
        return 1
    admitted = policy.binding(ctx, version)
    _append(env, "GITHUB_OUTPUT", f"admitted={admitted}\n")
    print(f"Admitted {admitted}")
    return 0


def _run_publish(env: Mapping[str, str]) -> int:
    cancelled: list[int] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda signum, frame: cancelled.append(signum))
    root, reports_dir = Path.cwd(), Path(env.get("RELEASE_REPORTS") or "/nonexistent")
    try:
        transport = GitHub(env.get("GH_TOKEN", ""))
    except policy.Refusal as exc:
        result = Outcome("denied", str(exc))
    else:
        result = publish(env, transport, lambda rel: read_contained(root, rel),
                         lambda name: read_contained(reports_dir, f"{name}.json"), lambda: bool(cancelled))
    print(json.dumps(result.as_dict(), indent=2))
    _append(env, "GITHUB_STEP_SUMMARY", f"## Release {result.outcome}\n\n{result.reason}\n")
    if result.outcome != "published":
        print(f"::error::Release {result.outcome}: {result.reason}")
    return 0 if result.outcome == "published" else 1


def main(argv: list[str]) -> int:
    commands = {"admit": _run_admit, "publish": _run_publish}
    if len(argv) != 1 or argv[0] not in commands:
        print("usage: release_publish.py admit|publish", file=sys.stderr)
        return 2
    return commands[argv[0]](os.environ)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
