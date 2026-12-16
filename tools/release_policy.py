#!/usr/bin/env python3
"""Pure release policy for the owner-only **Release** workflow (stdlib only, no I/O, no network).

Every function takes facts that `tools/release_publish.py` already gathered (Actions environment, pinned files,
verification evidence, benchmark reports, GitHub responses) and either returns the validated value or raises
``Refusal`` with a specific reason that never echoes raw untrusted input. The publisher applies only the write a
decision permits; `tools/release_probe.py` drives the same sequence against an inert, simulated GitHub.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, NoReturn, Optional

REPOSITORY = "omnim-ai/factonio"
MAIN_BRANCH = "main"
MAIN_REF = f"refs/heads/{MAIN_BRANCH}"
EVENT = "workflow_dispatch"
WORKFLOW_REF = f"{REPOSITORY}/.github/workflows/release.yml@{MAIN_REF}"
API_URL = "https://api.github.com"
OWNER_LOGIN = "tozes"
OWNER_ID = 1515772

SHARDS = (1, 2, 3, 4, 5, 6)
REQUIRED_JOBS = ("lint", "tests", "harness", "code_health", "benchmarks")
PR_ONLY_JOBS = ("media",)
FORMAL_CONTROLS = ("broken_exit", "forged_exit")
EVIDENCE_KEYS = frozenset({"repository", "sha", "run_id", "attempt", "full_suite", "jobs", "shards", "formal"})

_KINDS = ("first-useful", "complete", "concurrent-batch")
_HISTORY_CASES = ("restart-1x", "restart-2x", "rebuild-1x", "rebuild-2x")
# name -> (probe scale, expected journey ids); mirrors the validation in ci.yml's `benchmarks` job.
BENCHMARKS: dict[str, tuple[str, frozenset[str]]] = {
    "cold": ("proposal", frozenset(f"factonio.sidebar.cold.{k}" for k in _KINDS)),
    "history": ("contract", frozenset(f"factonio.sidebar.history.{c}.{k}" for c in _HISTORY_CASES for k in _KINDS)),
}
BENCHMARK_WARMUP = 1
BENCHMARK_SAMPLES = 10

RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 30
CREATE_TAG = "create_tag"
CREATE_RELEASE = "create_release"

_VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_POSITIVE_RE = re.compile(r"[1-9][0-9]{0,18}")
_YAML_VERSION_KEY_RE = re.compile(r"""(?:["']?version["']?|<<)[ \t]*:""")
_YAML_VERSION_RE = re.compile(r"""version: (?P<q>["']?)(?P<v>[0-9.]+)(?P=q)""")


class Refusal(Exception):
    """A specific reason the release must not start, or must stop; safe to log (no raw untrusted bytes)."""


def refuse(reason: str) -> NoReturn:
    raise Refusal(reason)


def shown(value: Any) -> str:
    """Bounded ASCII rendering of an untrusted value: control bytes, NUL and non-ASCII are escaped."""
    text = ascii(value)
    return text if len(text) <= 60 else f"{text[:57]}..."


def tag_for(version: str) -> str:
    return f"v{version}"


# --- Actions context ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Context:
    """Validated facts of this run attempt; every field already equals the trusted constant or a checked value."""
    sha: str
    run_id: int
    attempt: int


_FIXED_ENV = (
    ("GITHUB_EVENT_NAME", EVENT, "event"),
    ("GITHUB_REPOSITORY", REPOSITORY, "repository"),
    ("GITHUB_REF", MAIN_REF, "ref"),
    ("GITHUB_WORKFLOW_REF", WORKFLOW_REF, "workflow"),
    ("GITHUB_API_URL", API_URL, "API endpoint"),
    ("GITHUB_ACTOR", OWNER_LOGIN, "original actor"),
    ("GITHUB_ACTOR_ID", str(OWNER_ID), "original actor id"),
    ("GITHUB_TRIGGERING_ACTOR", OWNER_LOGIN, "triggering actor"),
)


def _positive(env: Mapping[str, str], name: str) -> int:
    raw = env.get(name)
    if not isinstance(raw, str) or not _POSITIVE_RE.fullmatch(raw):
        refuse(f"{name} {shown(raw)} is not a positive decimal")
    return int(raw)


def context(env: Mapping[str, str]) -> Context:
    """Admit only a dispatch of the main-branch Release workflow on this repository by the owner."""
    for name, want, what in _FIXED_ENV:
        got = env.get(name)
        if got != want:
            refuse(f"{what} {shown(got)} is not {want!r} ({name})")
    sha = env.get("GITHUB_SHA")
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        refuse(f"GITHUB_SHA {shown(sha)} is not a full lowercase commit SHA")
    return Context(sha=sha, run_id=_positive(env, "GITHUB_RUN_ID"), attempt=_positive(env, "GITHUB_RUN_ATTEMPT"))


def _identity(run: Mapping[str, Any], key: str) -> tuple[str, int]:
    who = run.get(key)
    login = who.get("login") if isinstance(who, dict) else None
    uid = who.get("id") if isinstance(who, dict) else None
    if not isinstance(login, str) or type(uid) is not int:
        refuse(f"run attempt {key} is missing or malformed")
    return login, uid


def check_attempt(ctx: Context, status: int, run: Any) -> None:
    """The current attempt, read from GitHub, matches this run and both identities are the owner's."""
    if status != 200 or not isinstance(run, dict):
        refuse(f"cannot read run attempt {ctx.run_id}/{ctx.attempt} (HTTP {status})")
    repo = run.get("repository")
    facts = (("id", run.get("id"), ctx.run_id), ("run_attempt", run.get("run_attempt"), ctx.attempt),
             ("event", run.get("event"), EVENT), ("head_branch", run.get("head_branch"), MAIN_BRANCH),
             ("head_sha", run.get("head_sha"), ctx.sha),
             ("repository", repo.get("full_name") if isinstance(repo, dict) else None, REPOSITORY))
    for name, got, want in facts:
        if type(got) is not type(want) or got != want:
            refuse(f"run attempt {name} {shown(got)} does not match {want!r}")
    for key in ("actor", "triggering_actor"):
        login, uid = _identity(run, key)
        if (login, uid) != (OWNER_LOGIN, OWNER_ID):
            refuse(f"{key} {shown(login)} (id {uid}) is not the owner {OWNER_LOGIN} ({OWNER_ID})")


# --- Version -----------------------------------------------------------------------------------------------------

def parse_version(raw: Any) -> str:
    """A bare stable ``X.Y.Z``: three ASCII decimals, no leading zeros, no ``v``, no whitespace or coercion."""
    if not isinstance(raw, str) or not _VERSION_RE.fullmatch(raw):
        refuse(f"version {shown(raw)} is not a bare stable X.Y.Z")
    return raw


def strict_json(text: str, what: str) -> Any:
    """JSON without duplicate keys or non-finite constants (``NaN``/``Infinity``)."""
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in items:
            if key in out:
                refuse(f"{what} has a duplicate key {shown(key)}")
            out[key] = value
        return out

    def constant(name: str) -> NoReturn:
        refuse(f"{what} contains the non-finite number {name}")

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError):
        refuse(f"{what} is not valid JSON")


def plugin_version(text: str) -> str:
    """The single top-level ``version`` scalar of `plugin.yaml` (no YAML library: anything unusual refuses)."""
    lines = text.split("\n")
    keys = [line for line in lines if _YAML_VERSION_KEY_RE.match(line)]
    if len(keys) != 1 or any(line.startswith("---") for line in lines[1:]):
        refuse(f"plugin.yaml must have exactly one top-level version key in one document (found {len(keys)})")
    match = _YAML_VERSION_RE.fullmatch(keys[0])
    if not match:
        refuse("plugin.yaml version is not a plain version string")
    return match.group("v")


def dashboard_version(text: str) -> str:
    manifest = strict_json(text, "dashboard/manifest.json")
    version = manifest.get("version") if isinstance(manifest, dict) else None
    if not isinstance(version, str):
        refuse("dashboard/manifest.json has no top-level version string")
    return version


def admit_version(raw: Any, plugin_yaml: Optional[str], manifest_json: Optional[str]) -> str:
    """The requested version, equal to both reviewed manifests at the candidate commit."""
    version = parse_version(raw)
    if plugin_yaml is None or manifest_json is None:
        refuse("plugin.yaml or dashboard/manifest.json is missing at the candidate")
    for name, found in (("plugin.yaml", plugin_version(plugin_yaml)),
                        ("dashboard/manifest.json", dashboard_version(manifest_json))):
        if found != version:
            refuse(f"requested version {version} does not equal the {name} version {shown(found)}")
    return version


def binding(ctx: Context, version: str) -> str:
    """What admission vouches for: repository, candidate, run, attempt and tag."""
    return f"{REPOSITORY}@{ctx.sha}#run-{ctx.run_id}-attempt-{ctx.attempt}/{tag_for(version)}"


def check_admitted(admitted: Any, ctx: Context, version: str) -> None:
    expected = binding(ctx, version)
    if admitted != expected:
        refuse(f"admission {shown(admitted)} does not cover this attempt ({expected}); rerun all jobs")


# --- Verification evidence ---------------------------------------------------------------------------------------

def _check_jobs(jobs: Any) -> None:
    if not isinstance(jobs, dict) or set(jobs) != {*REQUIRED_JOBS, *PR_ONLY_JOBS}:
        refuse("verification evidence does not list exactly the expected CI jobs")
    for job in REQUIRED_JOBS:
        if jobs[job] != "success":
            refuse(f"required job {job} is {shown(jobs[job])}, not success")
    for job in PR_ONLY_JOBS:
        if jobs[job] != "skipped":
            refuse(f"pull-request-only job {job} is {shown(jobs[job])}, not skipped")


def _check_shards(shards: Any) -> None:
    if not isinstance(shards, list) or any(type(s) is not int for s in shards):
        refuse("verification evidence shards are malformed")
    missing = [s for s in SHARDS if s not in shards]
    if missing:
        refuse(f"full test shard(s) {missing} have no evidence for this attempt")
    if sorted(shards) != list(SHARDS):
        refuse(f"verification evidence has unexpected or duplicate shards {shown(shards)}")


def _check_formal(formal: Any) -> None:
    if not isinstance(formal, dict) or set(formal) != set(FORMAL_CONTROLS):
        refuse("verification evidence lacks both formal negative controls")
    for name in FORMAL_CONTROLS:
        if type(formal[name]) is not int or formal[name] != 1:
            refuse(f"formal negative control {name} is {shown(formal[name])}, expected exit 1")


def check_evidence(raw: Any, ctx: Context) -> None:
    """Strict exhaustive-CI evidence bound to this repository, candidate, run and attempt."""
    if not isinstance(raw, str) or not raw:
        refuse("verification evidence is missing")
    evidence = strict_json(raw, "verification evidence")
    if not isinstance(evidence, dict) or set(evidence) != EVIDENCE_KEYS:
        refuse("verification evidence does not have the expected fields")
    for key, want in (("repository", REPOSITORY), ("sha", ctx.sha), ("run_id", ctx.run_id),
                      ("attempt", ctx.attempt)):
        got = evidence[key]
        if type(got) is not type(want) or got != want:
            refuse(f"verification evidence covers {key} {shown(got)}, not {want}")
    if evidence["full_suite"] is not True:
        refuse("verification evidence is not from the exhaustive suite")
    _check_jobs(evidence["jobs"])
    _check_shards(evidence["shards"])
    _check_formal(evidence["formal"])


def _check_samples(name: str, journey: dict[str, Any]) -> None:
    samples = journey.get("samples")
    if type(journey.get("warmup")) is not int or journey["warmup"] != BENCHMARK_WARMUP:
        refuse(f"{name} benchmark journey {shown(journey.get('id'))} did not run exactly one warmup")
    if not isinstance(samples, list) or len(samples) != BENCHMARK_SAMPLES:
        refuse(f"{name} benchmark journey {shown(journey.get('id'))} does not have {BENCHMARK_SAMPLES} samples")
    for sample in samples:
        duration = sample.get("duration_ms") if isinstance(sample, dict) else None
        if not isinstance(sample, dict) or sample.get("outcome") != "success":
            refuse(f"{name} benchmark journey {shown(journey.get('id'))} has an unsuccessful sample")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) \
                or duration < 0:
            refuse(f"{name} benchmark journey {shown(journey.get('id'))} has an invalid duration")


def check_benchmark(name: str, raw: Optional[str], sha: str) -> None:
    """A complete report for the candidate: workload, every journey once, one warmup, ten successful samples.

    Durations are advisory: any finite nonnegative value passes."""
    scale, ids = BENCHMARKS[name]
    if raw is None:
        refuse(f"{name} benchmark report is missing for this attempt")
    report = strict_json(raw, f"{name} benchmark report")
    probe = report.get("probe") if isinstance(report, dict) else None
    if not isinstance(report, dict) or report.get("head_sha") != sha:
        refuse(f"{name} benchmark report is not for the candidate {sha}")
    if not isinstance(probe, dict) or probe.get("scale") != scale:
        refuse(f"{name} benchmark report did not run the {scale} workload")
    if name == "history" and probe.get("external_home") is not False:
        refuse("history benchmark report used an external history home")
    journeys = report.get("journeys")
    if not isinstance(journeys, list) or not all(isinstance(j, dict) for j in journeys):
        refuse(f"{name} benchmark report journeys are malformed")
    found = [j.get("id") for j in journeys]
    if len(found) != len(ids) or set(found) != ids:
        refuse(f"{name} benchmark report does not cover every expected journey exactly once")
    for journey in journeys:
        _check_samples(name, journey)


# --- GitHub state ------------------------------------------------------------------------------------------------

def _commit_ref(status: int, body: Any, ref: str) -> str:
    """The commit SHA ``ref`` points at, from a 200 response for exactly that ref."""
    obj = body.get("object") if isinstance(body, dict) else None
    if status != 200 or not isinstance(body, dict) or body.get("ref") != ref:
        refuse(f"cannot read {ref} (HTTP {status})")
    if not isinstance(obj, dict) or obj.get("type") != "commit" or not isinstance(obj.get("sha"), str) \
            or not _SHA_RE.fullmatch(obj["sha"]):
        refuse(f"{ref} does not point at a commit")
    return obj["sha"]


def main_tip(status: int, body: Any) -> str:
    return _commit_ref(status, body, MAIN_REF)


def check_on_main(candidate: str, tip: str, status: Optional[int], body: Any) -> None:
    """The candidate is the main tip, or the tip is strictly ahead with the candidate as merge base.

    ``status``/``body`` are the ``compare/{candidate}...{tip}`` response; ``None`` when the tip is the candidate."""
    if tip == candidate:
        return
    if status != 200 or not isinstance(body, dict):
        refuse(f"cannot prove {candidate} is still on {MAIN_BRANCH} (compare HTTP {status})")
    base = body.get("base_commit")
    merge_base = body.get("merge_base_commit")
    if body.get("status") in ("behind", "diverged"):
        refuse(f"candidate {candidate} is no longer on {MAIN_BRANCH} (tip {tip})")
    if body.get("status") != "ahead" or not isinstance(base, dict) or not isinstance(merge_base, dict) \
            or base.get("sha") != candidate or merge_base.get("sha") != candidate:
        refuse(f"cannot prove {candidate} is still on {MAIN_BRANCH}: ambiguous compare result")


def check_tag_absent(tag: str, status: int, body: Any) -> None:
    """Only GitHub's 404 for the exact ref proves absence; an existing tag is never moved, adopted or reused."""
    if status == 404:
        return
    if status == 200 and isinstance(body, dict) and body.get("ref") == f"refs/tags/{tag}":
        refuse(f"tag {tag} already exists; it is never moved, adopted or reused")
    refuse(f"cannot prove tag {tag} is absent (HTTP {status})")


def check_release_page(tag: str, page: int, status: int, body: Any) -> bool:
    """Refuse a page that errs, is malformed or holds any release (draft included) for ``tag``; ``True`` when last."""
    if status != 200 or not isinstance(body, list) or len(body) > RELEASES_PER_PAGE:
        refuse(f"cannot list releases page {page} (HTTP {status}); release absence is unproven")
    for release in body:
        name = release.get("tag_name") if isinstance(release, dict) else None
        if not isinstance(name, str):
            refuse(f"releases page {page} is malformed; release absence is unproven")
        if name == tag:
            kind = "draft release" if release.get("draft") is not False else "release"
            refuse(f"a {kind} for {tag} already exists; it is never edited, adopted or replaced")
    return len(body) < RELEASES_PER_PAGE


def check_page_budget(page: int) -> None:
    if page > MAX_RELEASE_PAGES:
        refuse(f"more than {MAX_RELEASE_PAGES} release pages; release absence is unproven")


def check_tag_created(tag: str, sha: str, status: int, body: Any) -> None:
    if status != 201:
        refuse(f"creating tag {tag} was rejected (HTTP {status}); another writer may own it")
    check_tag_target(tag, sha, 200, body)


def check_tag_target(tag: str, sha: str, status: int, body: Any) -> None:
    target = _commit_ref(status, body, f"refs/tags/{tag}")
    if target != sha:
        refuse(f"tag {tag} points at {target}, not the candidate {sha}")


def release_request(tag: str, sha: str, ctx: Context) -> dict[str, Any]:
    run = f"https://github.com/{REPOSITORY}/actions/runs/{ctx.run_id}/attempts/{ctx.attempt}"
    return {"tag_name": tag, "target_commitish": sha, "name": tag, "draft": False, "prerelease": False,
            "body": f"Factonio {tag} at {sha}, verified by the exhaustive suite in {run}."}


def _check_release(tag: str, body: Any) -> int:
    if not isinstance(body, dict) or type(body.get("id")) is not int or body.get("tag_name") != tag:
        refuse(f"the release response is not the release for {tag}")
    if body.get("draft") is not False or body.get("prerelease") is not False:
        refuse(f"the release for {tag} is a draft or prerelease")
    return body["id"]


def check_release_created(tag: str, status: int, body: Any) -> int:
    if status != 201:
        refuse(f"creating the release for {tag} was rejected (HTTP {status})")
    return _check_release(tag, body)


def check_release_published(tag: str, release_id: int, status: int, body: Any) -> None:
    if status != 200:
        refuse(f"cannot confirm release {release_id} for {tag} (HTTP {status})")
    if _check_release(tag, body) != release_id or not isinstance(body.get("published_at"), str) \
            or not body["published_at"]:
        refuse(f"release {release_id} for {tag} is not confirmed as published")
