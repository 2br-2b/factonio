#!/usr/bin/env python3
"""Offline simulation of one owner Release dispatch (stdlib only): no token, no network, no real tag or release.

    python3 -B tools/release_probe.py '{}'
    python3 -B tools/release_probe.py '{"version": "v0.5.3"}'

The single JSON object argument overrides a fresh, valid synthetic first dispatch by the owner: version ``0.5.3`` in
both manifests, candidate ``a`` * 40, complete fresh exhaustive evidence, main unchanged and an unused version (the
simulated repository already holds the published ``v0.5.2``). The real `tools/release_publish.py` ``admit`` and
``publish`` sequence and `tools/release_policy.py` decisions run through the real ``GitHub.request`` transport (with
an inert placeholder credential and an in-process connection, never a socket) against an in-memory GitHub that discards
every effect. stdout is ``{"outcome": "published" | "denied" | "stopped", "reason": ..., "writes": [{"op", "tag", "sha"}]}``.
Exit 0 only for a confirmed simulated publication, 1 for a refusal or a stopped publication, 2 for invalid input.

Overrides (combinable): ``actor``, ``triggering_actor``, ``repository``, ``ref``, ``version``, ``plugin_version``,
``dashboard_version``, ``evidence_sha`` (strings); ``actor_id``, ``triggering_id``, ``broken_exit``, ``forged_exit``
(integers); ``attempt``, ``evidence_attempt`` (positive integers, default 1; upstream admission and verification ran
at ``evidence_attempt``, publication at ``attempt``; the triggering identity overrides apply to ``attempt``);
``main`` (same|descendant|diverged|unknown); ``shard_6`` (success|skipped|cancelled|failure|missing); ``benchmark``
(valid|slow|missing|wrong_sha|failed_sample|upload_failed); ``state`` (free|same_tag|other_tag|release_only|
draft_later_page|listing_error); ``fault`` (none|tag_conflict|tag_changed|release_appeared|release_timeout|
confirmation_failed).
"""

from __future__ import annotations

import json
import sys
from typing import Any, Callable, Optional

import release_policy as policy
import release_publish as publisher

CANDIDATE = "a" * 40
PUBLISHED_SHA = "b" * 40
OTHER_SHA = "c" * 40
DESCENDANT_SHA = "d" * 40
DIVERGED_SHA = "e" * 40
WRONG_SHA = "9" * 40
RUN_ID = 4242
INERT_PLACEHOLDER = "inert-probe-placeholder"  # not a credential: the inert connection below never leaves the process

ENUMS = {
    "main": ("same", "descendant", "diverged", "unknown"),
    "shard_6": ("success", "skipped", "cancelled", "failure", "missing"),
    "benchmark": ("valid", "slow", "missing", "wrong_sha", "failed_sample", "upload_failed"),
    "state": ("free", "same_tag", "other_tag", "release_only", "draft_later_page", "listing_error"),
    "fault": ("none", "tag_conflict", "tag_changed", "release_appeared", "release_timeout", "confirmation_failed"),
}
STRINGS = ("actor", "triggering_actor", "repository", "ref", "version", "plugin_version", "dashboard_version",
           "evidence_sha")
INTEGERS = ("actor_id", "triggering_id", "broken_exit", "forged_exit")
POSITIVE = ("attempt", "evidence_attempt")
DEFAULTS: dict[str, Any] = {
    "actor": policy.OWNER_LOGIN, "triggering_actor": policy.OWNER_LOGIN, "actor_id": policy.OWNER_ID,
    "triggering_id": policy.OWNER_ID, "repository": policy.REPOSITORY, "ref": policy.MAIN_REF, "version": "0.5.3",
    "plugin_version": "0.5.3", "dashboard_version": "0.5.3", "attempt": 1, "evidence_attempt": 1,
    "evidence_sha": CANDIDATE, "main": "same", "shard_6": "success", "broken_exit": 1, "forged_exit": 1,
    "benchmark": "valid", "state": "free", "fault": "none",
}


class UsageError(Exception):
    pass


def _valid(key: str, value: Any) -> bool:
    if key in ENUMS:
        return value in ENUMS[key]
    if key in STRINGS:
        return isinstance(value, str)
    integer = isinstance(value, int) and not isinstance(value, bool)
    return integer and (key in INTEGERS or value >= 1)


def parse_options(argv: list[str]) -> dict[str, Any]:
    """Defaults overridden by exactly one strict JSON object; unknown keys and wrong types are usage errors."""
    if len(argv) != 1:
        raise UsageError("expected exactly one JSON object argument, e.g. '{}'")
    try:
        overrides = policy.strict_json(argv[0], "probe options")
    except policy.Refusal as exc:
        raise UsageError(str(exc)) from None
    if not isinstance(overrides, dict):
        raise UsageError("probe options must be a JSON object")
    unknown = sorted(set(overrides) - set(DEFAULTS))
    if unknown:
        raise UsageError(f"unknown probe option(s): {', '.join(policy.shown(k) for k in unknown)}")
    bad = sorted(k for k, v in overrides.items() if not _valid(k, v))
    if bad:
        raise UsageError(f"invalid value for probe option(s): {', '.join(bad)}")
    return {**DEFAULTS, **overrides}


# --- simulated Actions inputs ------------------------------------------------------------------------------------

def actions_env(o: dict[str, Any], attempt: int) -> dict[str, str]:
    triggering = o["triggering_actor"] if attempt == o["attempt"] else policy.OWNER_LOGIN
    return {
        "GITHUB_EVENT_NAME": policy.EVENT, "GITHUB_REPOSITORY": o["repository"], "GITHUB_REF": o["ref"],
        "GITHUB_WORKFLOW_REF": f"{o['repository']}/.github/workflows/release.yml@{o['ref']}",
        "GITHUB_API_URL": policy.API_URL, "GITHUB_SHA": CANDIDATE, "GITHUB_RUN_ID": str(RUN_ID),
        "GITHUB_RUN_ATTEMPT": str(attempt), "GITHUB_ACTOR": o["actor"], "GITHUB_ACTOR_ID": str(o["actor_id"]),
        "GITHUB_TRIGGERING_ACTOR": triggering, "RELEASE_VERSION": o["version"],
    }


def evidence(o: dict[str, Any]) -> str:
    shard_6 = o["shard_6"]
    jobs = {job: "success" for job in policy.REQUIRED_JOBS} | {"media": "skipped"}
    jobs["tests"] = "success" if shard_6 == "missing" else shard_6
    jobs["benchmarks"] = "failure" if o["benchmark"] == "upload_failed" else "success"
    shards = [s for s in policy.SHARDS if s != 6 or shard_6 == "success"]
    return json.dumps({"repository": o["repository"], "sha": o["evidence_sha"], "run_id": RUN_ID,
                       "attempt": o["evidence_attempt"], "full_suite": True, "jobs": jobs, "shards": shards,
                       "formal": {"broken_exit": o["broken_exit"], "forged_exit": o["forged_exit"]}})


def benchmark_report(o: dict[str, Any], name: str) -> Optional[str]:
    kind = o["benchmark"]
    if kind in ("missing", "upload_failed"):
        return None
    scale, ids = policy.BENCHMARKS[name]
    duration = 3_600_000.0 if kind == "slow" else 12.5
    journeys: list[dict[str, Any]] = [{"id": jid, "warmup": 1, "samples": [{"outcome": "success", "duration_ms": duration}] * 10}
                for jid in sorted(ids)]
    if kind == "failed_sample":
        journeys[0]["samples"] = [*journeys[0]["samples"][:9], {"outcome": "failure", "duration_ms": duration}]
    probe = {"scale": scale, **({"external_home": False} if name == "history" else {})}
    return json.dumps({"head_sha": WRONG_SHA if kind == "wrong_sha" else CANDIDATE, "probe": probe,
                       "journeys": journeys})


def manifests(o: dict[str, Any]) -> dict[str, str]:
    return {"plugin.yaml": f"name: factonio\nversion: {o['plugin_version']}\nmanifest_version: 2\n",
            "dashboard/manifest.json": json.dumps({"name": "factonio", "version": o["dashboard_version"]})}


# --- simulated GitHub --------------------------------------------------------------------------------------------

def _release(rid: int, tag: str, draft: bool = False) -> dict[str, Any]:
    return {"id": rid, "tag_name": tag, "draft": draft, "prerelease": False,
            "published_at": None if draft else "2026-12-16T00:00:00Z"}


class FakeGitHub:
    """In-memory GitHub for one probe invocation; effects vanish with the object."""

    def __init__(self, o: dict[str, Any]) -> None:
        self.o = o
        self.tag = policy.tag_for(o["version"])
        self.main = {"same": CANDIDATE, "descendant": DESCENDANT_SHA}.get(o["main"], DIVERGED_SHA)
        self.refs = {policy.MAIN_REF: self.main, "refs/tags/v0.5.2": PUBLISHED_SHA}
        self.releases = [_release(1, "v0.5.2")]
        state = o["state"]
        if state in ("same_tag", "other_tag"):
            self.refs[f"refs/tags/{self.tag}"] = CANDIDATE if state == "same_tag" else OTHER_SHA
        if state == "release_only":
            self.releases.append(_release(2, self.tag, draft=True))
        if state == "draft_later_page":  # listed newest first: 140 newer releases push the draft onto page 2
            self.releases += [_release(9, self.tag, True)] + [_release(10 + i, f"nightly-{i}") for i in range(140)]
        self.routes: dict[tuple[str, str], Callable[[str, Any], tuple[int, Any]]] = {
            ("GET", "actions"): self._attempt, ("GET", "git/ref"): self._get_ref, ("POST", "git/refs"): self._create_ref,
            ("GET", "compare"): self._compare, ("GET", "releases"): self._get_releases,
            ("POST", "releases"): self._create_release}

    def request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, Any]:
        rest = path.removeprefix(f"{publisher.API_PREFIX}/")
        for (verb, prefix), handler in self.routes.items():
            if verb == method and (rest == prefix or rest.startswith((f"{prefix}/", f"{prefix}?"))):
                return handler(rest, body)
        return 404, {"message": "Not Found"}

    def _attempt(self, rest: str, _: Any) -> tuple[int, Any]:
        _, _, run_id, _, number = rest.split("/")
        attempt = int(number)
        if int(run_id) != RUN_ID or attempt > self.o["attempt"]:
            return 404, {"message": "Not Found"}
        current = attempt == self.o["attempt"]
        trig = (self.o["triggering_actor"], self.o["triggering_id"]) if current else (policy.OWNER_LOGIN,
                                                                                         policy.OWNER_ID)
        return 200, {"id": RUN_ID, "run_attempt": attempt, "event": policy.EVENT, "head_branch": policy.MAIN_BRANCH,
                     "head_sha": CANDIDATE, "repository": {"full_name": policy.REPOSITORY},
                     "actor": {"login": self.o["actor"], "id": self.o["actor_id"]},
                     "triggering_actor": {"login": trig[0], "id": trig[1]}}

    def _get_ref(self, rest: str, _: Any) -> tuple[int, Any]:
        ref = "refs/" + rest.removeprefix("git/ref/")
        if ref not in self.refs:
            return 404, {"message": "Not Found"}
        return 200, {"ref": ref, "object": {"type": "commit", "sha": self.refs[ref]}}

    def _create_ref(self, _: str, body: Any) -> tuple[int, Any]:
        ref, sha = body["ref"], body["sha"]
        if ref in self.refs or self.o["fault"] == "tag_conflict":
            return 422, {"message": "Reference already exists"}
        self.refs[ref] = OTHER_SHA if self.o["fault"] == "tag_changed" else sha
        if self.o["fault"] == "release_appeared":
            self.releases.append(_release(3, self.tag))
        return 201, {"ref": ref, "object": {"type": "commit", "sha": sha}}

    def _compare(self, rest: str, _: Any) -> tuple[int, Any]:
        base, _, head = rest.removeprefix("compare/").partition("...")
        if self.o["main"] == "unknown":
            return 502, {"message": "Server Error"}
        status = "ahead" if self.o["main"] == "descendant" else "diverged"
        merge_base = base if status == "ahead" else OTHER_SHA
        return 200, {"status": status, "base_commit": {"sha": base}, "merge_base_commit": {"sha": merge_base}}

    def _get_releases(self, rest: str, _: Any) -> tuple[int, Any]:
        if rest.startswith("releases/"):
            if self.o["fault"] == "confirmation_failed":
                return 502, {"message": "Server Error"}
            rid = int(rest.removeprefix("releases/"))
            found = [r for r in self.releases if r["id"] == rid]
            return (200, found[0]) if found else (404, {"message": "Not Found"})
        if self.o["state"] == "listing_error":
            return 500, {"message": "Server Error"}
        page = int(rest.rpartition("page=")[2])
        size = policy.RELEASES_PER_PAGE
        return 200, list(reversed(self.releases))[(page - 1) * size:page * size]

    def _create_release(self, _: str, body: Any) -> tuple[int, Any]:
        if any(r["tag_name"] == body["tag_name"] for r in self.releases):
            return 422, {"message": "Validation Failed"}
        release = _release(100, body["tag_name"])
        self.releases.append(release)
        if self.o["fault"] == "release_timeout":
            raise TimeoutError("simulated: the release was created but its response was lost")
        return 201, release


class InertConnection:
    """An ``http.client``-shaped connection answered by a ``FakeGitHub``: the real transport runs, nothing leaves."""

    def __init__(self, github: FakeGitHub) -> None:
        self.github, self.status, self.raw = github, 0, b""
        self.error: Optional[OSError] = None

    def request(self, method: str, path: str, body: Optional[bytes] = None, headers: Any = None) -> None:
        try:
            self.status, answer = self.github.request(method, path, json.loads(body) if body is not None else None)
            self.raw = json.dumps(answer).encode()
        except OSError as exc:  # a simulated network fault surfaces where http.client would raise it
            self.error = exc

    def getresponse(self) -> "InertConnection":
        if self.error is not None:
            raise self.error
        return self

    def read(self, limit: int) -> bytes:
        return self.raw[:limit]

    def close(self) -> None:
        pass


def transport(github: FakeGitHub) -> publisher.GitHub:
    """The publisher's real transport (path containment, status and body handling) over ``github``."""
    return publisher.GitHub(INERT_PLACEHOLDER, lambda: InertConnection(github))


def simulate(o: dict[str, Any]) -> publisher.Outcome:
    """Admission and verification at ``evidence_attempt``, then the real publish sequence at ``attempt``."""
    github, files = transport(FakeGitHub(o)), manifests(o)
    reports = {name: benchmark_report(o, name) for name in policy.BENCHMARKS}
    try:
        ctx, version = publisher.admit(actions_env(o, o["evidence_attempt"]), github, files.get)
    except (policy.Refusal, publisher.TransportError) as exc:
        return publisher.Outcome("denied", f"admission: {exc}")
    env = {**actions_env(o, o["attempt"]), "RELEASE_ADMITTED": policy.binding(ctx, version),
           "RELEASE_EVIDENCE": evidence(o)}
    return publisher.publish(env, github, files.get, reports.get)


def main(argv: list[str]) -> int:
    try:
        options = parse_options(argv)
    except UsageError as exc:
        print(f"release_probe: {exc}", file=sys.stderr)
        return 2
    result = simulate(options)
    print(json.dumps(result.as_dict(), indent=2))
    return 0 if result.outcome == "published" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
