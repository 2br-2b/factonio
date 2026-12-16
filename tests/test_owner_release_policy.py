"""Offline owner-release policy, publish sequence and probe regressions (stdlib only, no token, no network).

`tools/release_policy.py` decides, `tools/release_publish.py` applies the decisions against a transport and
`tools/release_probe.py` drives that same sequence through the real transport against an in-memory GitHub. Every refusal family has a passing
control, and the publisher is shown to send only the two create requests, in order, never an update or delete.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(PLUGIN_ROOT / "tools"))
try:
    import release_policy as policy
    import release_probe as probe
    import release_publish as publisher
finally:
    sys.path.pop(0)

SHA = probe.CANDIDATE
CTX = policy.Context(sha=SHA, run_id=probe.RUN_ID, attempt=1)


def _env(**overrides: str) -> dict[str, str]:
    return {**probe.actions_env(dict(probe.DEFAULTS), 1), **overrides}


def _options(**overrides: Any) -> dict[str, Any]:
    return {**probe.DEFAULTS, **overrides}


def _evidence(**overrides: Any) -> dict[str, Any]:
    return {**json.loads(probe.evidence(_options())), **overrides}


def _run(**overrides: Any) -> dict[str, Any]:
    return probe.simulate(_options(**overrides)).as_dict()


class Recorder:
    """Wraps a transport, logging ``(method, path)`` and refusing any method other than GET and POST."""

    def __init__(self, inner: Any) -> None:
        self.inner, self.log, self.bodies = inner, [], []

    def request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, Any]:
        assert method in ("GET", "POST"), method
        self.log.append((method, path.removeprefix(publisher.API_PREFIX)))
        if body is not None:
            self.bodies.append(body)
        return self.inner.request(method, path, body)


def _publish(options: dict[str, Any], github: Any = None, cancelled: Any = lambda: False) -> tuple[Any, Recorder]:
    """Publish through the real ``GitHub.request`` over ``github`` (a fresh FakeGitHub by default)."""
    github = github or probe.FakeGitHub(options)
    github = Recorder(probe.transport(github) if isinstance(github, probe.FakeGitHub) else github)
    env = {**probe.actions_env(options, options["attempt"]), "RELEASE_EVIDENCE": probe.evidence(options),
           "RELEASE_ADMITTED": f"{policy.REPOSITORY}@{SHA}#run-{probe.RUN_ID}-attempt-{options['attempt']}/"
                               f"v{options['version']}"}
    reports = {name: probe.benchmark_report(options, name) for name in policy.BENCHMARKS}
    return publisher.publish(env, github, probe.manifests(options).get, reports.get, cancelled), github


class TestVersionAdmission(unittest.TestCase):
    def test_only_bare_stable_ascii_versions_are_accepted_without_coercion(self) -> None:
        for good in ("0.0.0", "0.5.3", "1.2.3", "10.20.30", "999999999.0.1"):
            self.assertEqual(policy.parse_version(good), good)
        for bad in ("v0.5.3", "V0.5.3", "0.5", "0.5.3.1", "01.2.3", "1.02.3", "1.2.03", " 0.5.3", "0.5.3 ", "0.5.3\n",
                    "0.5.3\x00", "", "0.5.3-rc.1", "0.5.3+build", "1e3.0.0", "\uff10.5.3", "\u0660.5.3", "-1.0.0",
                    "1..3", "1.2.", "1234567890.0.0", None, 5, 0.5, ["0.5.3"], b"0.5.3", True):
            with self.subTest(bad=bad), self.assertRaises(policy.Refusal) as cm:
                policy.parse_version(bad)
            self.assertIn("is not a bare stable X.Y.Z", str(cm.exception))
            self.assertNotIn("\x00", str(cm.exception))

    def test_the_reviewed_manifests_parse_and_agree(self) -> None:
        plugin = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
        dashboard = (PLUGIN_ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8")
        version = policy.plugin_version(plugin)
        self.assertEqual(policy.dashboard_version(dashboard), version)
        self.assertEqual(policy.admit_version(version, plugin, dashboard), version)
        with self.assertRaises(policy.Refusal):  # the reviewed manifests never default the requested version
            policy.admit_version("9.9.9", plugin, dashboard)

    def test_plugin_yaml_needs_one_plain_top_level_version(self) -> None:
        self.assertEqual(policy.plugin_version("name: x\nversion: 1.2.3\nnested:\n  version: 9.9.9\n"), "1.2.3")
        self.assertEqual(policy.plugin_version("version: '1.2.3'\n"), "1.2.3")
        self.assertEqual(policy.plugin_version('version: "1.2.3"\n'), "1.2.3")
        for bad in ("name: x\n", "version: 1.2.3\nversion: 1.2.4\n", "version: 1.2.3\n'version': 1.2.4\n",
                    "version: 1.2.3 # pinned\n", "version: 1.2.3\r\n", "version:  1.2.3\n", "version: [1.2.3]\n",
                    "version: &v 1.2.3\n", "version: 1.2.3\n<<: {version: 2.0.0}\n", "version: 1.2.3\n---\nx: 1\n",
                    "version: '1.2.3\"\n"):
            with self.subTest(bad=bad), self.assertRaises(policy.Refusal):
                policy.plugin_version(bad)

    def test_dashboard_manifest_needs_one_string_version(self) -> None:
        self.assertEqual(policy.dashboard_version('{"version": "1.2.3"}'), "1.2.3")
        for bad in ('{"version": "1.2.3", "version": "1.2.4"}', '{"version": 1.2}', "[]", "{", '{"name": "x"}',
                    '{"version": "1.2.3", "x": NaN}', "[" * 100000):
            with self.subTest(bad=bad[:40]), self.assertRaises(policy.Refusal):
                policy.dashboard_version(bad)

    def test_each_manifest_must_equal_the_requested_version(self) -> None:
        plugin, dashboard = "version: 1.2.3\n", '{"version": "1.2.3"}'
        self.assertEqual(policy.admit_version("1.2.3", plugin, dashboard), "1.2.3")
        for args, needle in ((("1.2.4", plugin, dashboard), "plugin.yaml version '1.2.3'"),
                             (("1.2.3", plugin, '{"version": "1.2.4"}'), "dashboard/manifest.json version '1.2.4'"),
                             (("1.2.3", None, dashboard), "missing"), (("1.2.3", plugin, None), "missing")):
            with self.subTest(args=args), self.assertRaises(policy.Refusal) as cm:
                policy.admit_version(*args)
            self.assertIn(needle, str(cm.exception))


class TestActionsContext(unittest.TestCase):
    def test_the_owner_dispatch_on_main_is_admitted(self) -> None:
        self.assertEqual(policy.context(_env()), CTX)

    def test_every_trusted_field_must_match_exactly(self) -> None:
        for name, value in (("GITHUB_EVENT_NAME", "push"), ("GITHUB_EVENT_NAME", "workflow_call"),
                            ("GITHUB_REPOSITORY", "fork/factonio"), ("GITHUB_REPOSITORY", "OMNIM-AI/factonio"),
                            ("GITHUB_REF", "refs/heads/dev"), ("GITHUB_REF", "refs/tags/v0.5.3"),
                            ("GITHUB_REF", "refs/heads/main "), ("GITHUB_WORKFLOW_REF",
                                                                 "omnim-ai/factonio/.github/workflows/ci.yml@refs/heads/main"),
                            ("GITHUB_API_URL", "https://evil.example"), ("GITHUB_ACTOR", "Tozes"),
                            ("GITHUB_ACTOR", "mallory"), ("GITHUB_ACTOR_ID", "1515773"), ("GITHUB_ACTOR_ID", "01515772"),
                            ("GITHUB_TRIGGERING_ACTOR", "mallory"), ("GITHUB_TRIGGERING_ACTOR", ""),
                            ("GITHUB_SHA", SHA.upper()), ("GITHUB_SHA", SHA[:7]), ("GITHUB_RUN_ID", "0"),
                            ("GITHUB_RUN_ID", "-1"), ("GITHUB_RUN_ID", "1.0"), ("GITHUB_RUN_ATTEMPT", "01"),
                            ("GITHUB_RUN_ATTEMPT", "")):
            with self.subTest(name=name, value=value), self.assertRaises(policy.Refusal):
                policy.context(_env(**{name: value}))
        for name in ("GITHUB_EVENT_NAME", "GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_ACTOR_ID",
                     "GITHUB_TRIGGERING_ACTOR", "GITHUB_WORKFLOW_REF"):
            env = _env()
            del env[name]
            with self.subTest(missing=name), self.assertRaises(policy.Refusal):
                policy.context(env)


def _run_attempt(**overrides: Any) -> dict[str, Any]:
    status, run = probe.FakeGitHub(_options()).request(
        "GET", f"{publisher.API_PREFIX}/actions/runs/{probe.RUN_ID}/attempts/1")
    assert status == 200
    return {**run, **overrides}


class TestRunAttemptIdentity(unittest.TestCase):
    def test_the_current_attempt_by_the_owner_passes(self) -> None:
        policy.check_attempt(CTX, 200, _run_attempt())

    def test_any_mismatch_missing_or_mistyped_fact_refuses(self) -> None:
        owner = {"login": policy.OWNER_LOGIN, "id": policy.OWNER_ID}
        cases = {"id": probe.RUN_ID + 1, "run_attempt": 2, "event": "push", "head_branch": "dev",
                 "head_sha": "b" * 40, "repository": {"full_name": "fork/factonio"}}
        cases_typed: list[dict[str, Any]] = [{k: v} for k, v in cases.items()]
        cases_typed += [{"id": str(probe.RUN_ID)}, {"run_attempt": True}, {"repository": None},
                        {"actor": {**owner, "id": 1}}, {"actor": {**owner, "login": "mallory"}},
                        {"triggering_actor": {"login": "mallory", "id": 99}},
                        {"triggering_actor": {**owner, "id": str(policy.OWNER_ID)}},
                        {"triggering_actor": {**owner, "id": True}}, {"triggering_actor": None},
                        {"actor": {"login": policy.OWNER_LOGIN}}, {"triggering_actor": {**owner, "login": "TOZES"}}]
        for override in cases_typed:
            with self.subTest(override=override), self.assertRaises(policy.Refusal):
                policy.check_attempt(CTX, 200, _run_attempt(**override))
        for status, body in ((404, None), (500, _run_attempt()), (200, []), (200, None)):
            with self.subTest(status=status), self.assertRaises(policy.Refusal):
                policy.check_attempt(CTX, status, body)

    def test_admission_binding_is_specific_to_the_attempt(self) -> None:
        bound = policy.binding(CTX, "0.5.3")
        self.assertEqual(bound, f"omnim-ai/factonio@{SHA}#run-{probe.RUN_ID}-attempt-1/v0.5.3")
        policy.check_admitted(bound, CTX, "0.5.3")
        later = policy.Context(sha=SHA, run_id=probe.RUN_ID, attempt=2)
        for admitted, ctx, version in ((bound, later, "0.5.3"), (bound, CTX, "0.5.4"), ("", CTX, "0.5.3"),
                                       (None, CTX, "0.5.3")):
            with self.subTest(admitted=admitted, ctx=ctx), self.assertRaises(policy.Refusal):
                policy.check_admitted(admitted, ctx, version)


class TestVerificationEvidence(unittest.TestCase):
    def _refuses(self, evidence: Any, needle: str, ctx: policy.Context = CTX) -> None:
        raw = evidence if isinstance(evidence, str) or evidence is None else json.dumps(evidence)
        with self.assertRaises(policy.Refusal) as cm:
            policy.check_evidence(raw, ctx)
        self.assertIn(needle, str(cm.exception))

    def test_fresh_complete_exhaustive_evidence_passes(self) -> None:
        policy.check_evidence(json.dumps(_evidence()), CTX)
        policy.check_evidence(json.dumps(_evidence(attempt=3)), policy.Context(sha=SHA, run_id=probe.RUN_ID,
                                                                                 attempt=3))

    def test_each_required_job_needs_positive_success(self) -> None:
        for job in policy.REQUIRED_JOBS:
            for result in ("skipped", "cancelled", "failure", "", None, "SUCCESS"):
                with self.subTest(job=job, result=result):
                    jobs = {**_evidence()["jobs"], job: result}
                    self._refuses(_evidence(jobs=jobs), f"required job {job}")
            jobs = {k: v for k, v in _evidence()["jobs"].items() if k != job}
            self._refuses(_evidence(jobs=jobs), "expected CI jobs")
        self._refuses(_evidence(jobs={**_evidence()["jobs"], "media": "success"}), "pull-request-only job media")
        self._refuses(_evidence(jobs={**_evidence()["jobs"], "extra": "success"}), "expected CI jobs")

    def test_every_shard_needs_evidence_from_this_attempt(self) -> None:
        for shards, needle in (([1, 2, 3, 4, 5], "[6]"), ([], "[1, 2, 3, 4, 5, 6]"), ([2, 3, 4, 5, 6], "[1]"),
                               ([1, 2, 3, 4, 5, 6, 6], "duplicate"), ([1, 2, 3, 4, 5, 6, 7], "unexpected"),
                               (["1", 2, 3, 4, 5, 6], "malformed"), ([True, 2, 3, 4, 5, 6], "malformed"),
                               ("1 2 3 4 5 6", "malformed")):
            with self.subTest(shards=shards):
                self._refuses(_evidence(shards=shards), needle)

    def test_each_formal_negative_control_must_independently_exit_one(self) -> None:
        for broken, forged in ((0, 1), (1, 0), (2, 1), (1, 2), (0, 0), (True, 1), (1, "1")):
            with self.subTest(broken=broken, forged=forged):
                name = "broken_exit" if broken != 1 or type(broken) is not int else "forged_exit"
                self._refuses(_evidence(formal={"broken_exit": broken, "forged_exit": forged}), name)
        self._refuses(_evidence(formal={"broken_exit": 1}), "both formal")

    def test_evidence_must_bind_this_repository_candidate_run_and_attempt(self) -> None:
        for key, value in (("repository", "fork/factonio"), ("sha", "b" * 40), ("run_id", probe.RUN_ID + 1),
                           ("run_id", str(probe.RUN_ID)), ("attempt", 2), ("attempt", True)):
            with self.subTest(key=key, value=value):
                self._refuses(_evidence(**{key: value}), f"covers {key}")
        later = policy.Context(sha=SHA, run_id=probe.RUN_ID, attempt=2)
        self._refuses(_evidence(), "covers attempt 1", later)  # a publication-only rerun cannot borrow attempt 1

    def test_missing_partial_or_ambiguous_evidence_refuses(self) -> None:
        full = _evidence()
        self._refuses(None, "missing")
        self._refuses("", "missing")
        self._refuses("{", "not valid JSON")
        self._refuses(json.dumps(full)[:-1] + ', "sha": "x"}', "duplicate key")
        self._refuses(_evidence(full_suite=False), "exhaustive")
        self._refuses({k: v for k, v in full.items() if k != "formal"}, "expected fields")
        self._refuses({**full, "green": True}, "expected fields")
        self._refuses("[]", "expected fields")


def _report(name: str, **overrides: Any) -> dict[str, Any]:
    raw = probe.benchmark_report(_options(), name)
    assert raw is not None
    return {**json.loads(raw), **overrides}


def benchmark_cases() -> dict[str, tuple[str, Any]]:
    """Named ``(report name, report object)`` cases, shared with the ci.yml benchmark validation parity test."""
    cold, history = _report("cold"), _report("history")

    def journeys(report: dict[str, Any], change: Any) -> dict[str, Any]:
        rows = json.loads(json.dumps(report["journeys"]))
        change(rows)
        return {**report, "journeys": rows}

    def sample(i: int, **fields: Any) -> Any:
        return lambda rows: rows[0]["samples"].__setitem__(i, {**rows[0]["samples"][i], **fields})

    return {
        "valid cold": ("cold", cold), "valid history": ("history", history),
        "slow": ("cold", journeys(cold, sample(3, duration_ms=9.9e8))),
        "zero duration": ("cold", journeys(cold, sample(0, duration_ms=0))),
        "wrong sha": ("cold", {**cold, "head_sha": "b" * 40}),
        "wrong scale": ("cold", {**cold, "probe": {"scale": "smoke"}}),
        "history scale": ("history", {**history, "probe": {"scale": "proposal", "external_home": False}}),
        "external home": ("history", {**history, "probe": {"scale": "contract", "external_home": True}}),
        "missing journey": ("cold", journeys(cold, lambda rows: rows.pop())),
        "duplicate journey": ("cold", journeys(cold, lambda rows: rows.__setitem__(0, rows[1]))),
        "extra journey": ("cold", journeys(cold, lambda rows: rows.append({**rows[0], "id": "x"}))),
        "two warmups": ("cold", journeys(cold, lambda rows: rows[0].__setitem__("warmup", 2))),
        "nine samples": ("cold", journeys(cold, lambda rows: rows[0]["samples"].pop())),
        "eleven samples": ("cold", journeys(cold, lambda rows: rows[0]["samples"].append(rows[0]["samples"][0]))),
        "failed sample": ("cold", journeys(cold, sample(9, outcome="failure"))),
        "timeout sample": ("history", journeys(history, sample(2, outcome="timeout"))),
        "negative duration": ("cold", journeys(cold, sample(1, duration_ms=-0.5))),
        "string duration": ("cold", journeys(cold, sample(1, duration_ms="12"))),
        "bool duration": ("cold", journeys(cold, sample(1, duration_ms=True))),
        "infinite duration": ("cold", journeys(cold, sample(1, duration_ms=float("inf")))),
        "nan duration": ("cold", journeys(cold, sample(1, duration_ms=float("nan")))),
    }


BENCHMARK_VALID = frozenset({"valid cold", "valid history", "slow", "zero duration"})


class TestBenchmarkEvidence(unittest.TestCase):
    def test_complete_reports_pass_and_slowness_is_advisory(self) -> None:
        for label, (name, report) in benchmark_cases().items():
            with self.subTest(label=label):
                if label in BENCHMARK_VALID:
                    policy.check_benchmark(name, json.dumps(report), SHA)
                else:
                    with self.assertRaises(policy.Refusal):
                        policy.check_benchmark(name, json.dumps(report), SHA)

    def test_missing_or_corrupt_reports_refuse(self) -> None:
        for raw in (None, "", "{", "[]", '{"head_sha": 1}', json.dumps(_report("cold"))[:-1] + ', "probe": {}}'):
            with self.subTest(raw=raw), self.assertRaises(policy.Refusal):
                policy.check_benchmark("cold", raw, SHA)


class TestGitHubStateDecisions(unittest.TestCase):
    def _ref(self, ref: str, sha: str = SHA, kind: str = "commit") -> dict[str, Any]:
        return {"ref": ref, "object": {"type": kind, "sha": sha}}

    def test_candidate_must_be_on_main_with_fresh_proof(self) -> None:
        tip = "d" * 40
        self.assertEqual(policy.main_tip(200, self._ref(policy.MAIN_REF, tip)), tip)
        policy.check_on_main(SHA, SHA, None, None)
        ahead = {"status": "ahead", "base_commit": {"sha": SHA}, "merge_base_commit": {"sha": SHA}}
        policy.check_on_main(SHA, tip, 200, ahead)
        for status, body, needle in (
                (200, {**ahead, "status": "behind"}, "no longer on main"),
                (200, {**ahead, "status": "diverged", "merge_base_commit": {"sha": "0" * 40}}, "no longer on main"),
                (200, {**ahead, "status": "identical"}, "ambiguous"),
                (200, {**ahead, "merge_base_commit": {"sha": "0" * 40}}, "ambiguous"),
                (200, {**ahead, "base_commit": None}, "ambiguous"), (200, [], "cannot prove"),
                (404, None, "cannot prove"), (500, ahead, "cannot prove"), (None, None, "cannot prove")):
            with self.subTest(status=status, body=body), self.assertRaises(policy.Refusal) as cm:
                policy.check_on_main(SHA, tip, status, body)
            self.assertIn(needle, str(cm.exception))
        for status, body in ((404, None), (200, self._ref("refs/heads/dev")), (200, self._ref(policy.MAIN_REF, "x")),
                             (200, self._ref(policy.MAIN_REF, kind="tag")), (301, self._ref(policy.MAIN_REF)),
                             (200, [self._ref(policy.MAIN_REF)])):
            with self.subTest(main=(status, body)), self.assertRaises(policy.Refusal):
                policy.main_tip(status, body)

    def test_only_an_authoritative_404_proves_a_tag_absent(self) -> None:
        policy.check_tag_absent("v0.5.3", 404, {"message": "Not Found"})
        for status, body, needle in ((200, self._ref("refs/tags/v0.5.3"), "already exists"),
                                     (200, self._ref("refs/tags/v0.5.3", "c" * 40, "tag"), "already exists"),
                                     (200, [self._ref("refs/tags/v0.5.30")], "cannot prove"),
                                     (403, None, "cannot prove"), (500, None, "cannot prove"),
                                     (301, None, "cannot prove"), (409, None, "cannot prove")):
            with self.subTest(status=status), self.assertRaises(policy.Refusal) as cm:
                policy.check_tag_absent("v0.5.3", status, body)
            self.assertIn(needle, str(cm.exception))

    def test_every_release_page_is_read_and_any_release_for_the_tag_blocks(self) -> None:
        other = {"tag_name": "v0.5.2", "draft": False}
        self.assertTrue(policy.check_release_page("v0.5.3", 1, 200, [other]))
        self.assertTrue(policy.check_release_page("v0.5.3", 1, 200, []))
        self.assertFalse(policy.check_release_page("v0.5.3", 1, 200, [other] * policy.RELEASES_PER_PAGE))
        for status, body, needle in ((200, [other, {"tag_name": "v0.5.3", "draft": True}], "draft release"),
                                     (200, [{"tag_name": "v0.5.3", "draft": False}], "a release for"),
                                     (200, [{"tag_name": "v0.5.3"}], "draft release"),
                                     (200, [other, {"name": "x"}], "malformed"), (200, [None], "malformed"),
                                     (200, {"tag_name": "v0.5.3"}, "cannot list"), (500, [], "cannot list"),
                                     (404, None, "cannot list"),
                                     (200, [other] * (policy.RELEASES_PER_PAGE + 1), "cannot list")):
            with self.subTest(body=str(body)[:60]), self.assertRaises(policy.Refusal) as cm:
                policy.check_release_page("v0.5.3", 2, status, body)
            self.assertIn(needle, str(cm.exception))
        policy.check_page_budget(policy.MAX_RELEASE_PAGES)
        with self.assertRaises(policy.Refusal):
            policy.check_page_budget(policy.MAX_RELEASE_PAGES + 1)

    def test_only_the_creator_of_the_exact_tag_continues(self) -> None:
        created = self._ref("refs/tags/v0.5.3")
        policy.check_tag_created("v0.5.3", SHA, 201, created)
        policy.check_tag_target("v0.5.3", SHA, 200, created)
        for status, body in ((422, {"message": "Reference already exists"}), (200, created), (201, None),
                             (201, self._ref("refs/tags/v0.5.3", "c" * 40)), (201, self._ref("refs/tags/v0.5.30"))):
            with self.subTest(status=status, body=body), self.assertRaises(policy.Refusal):
                policy.check_tag_created("v0.5.3", SHA, status, body)

    def test_release_must_be_created_and_confirmed_published(self) -> None:
        rel = {"id": 7, "tag_name": "v0.5.3", "draft": False, "prerelease": False,
               "published_at": "2026-12-16T00:00:00Z"}
        self.assertEqual(policy.check_release_created("v0.5.3", 201, rel), 7)
        policy.check_release_published("v0.5.3", 7, 200, rel)
        for status, body in ((200, rel), (422, rel), (201, {**rel, "draft": True}), (201, {**rel, "prerelease": None}),
                             (201, {**rel, "tag_name": "v0.5.2"}), (201, {**rel, "id": "7"}), (201, None)):
            with self.subTest(created=(status, body)), self.assertRaises(policy.Refusal):
                policy.check_release_created("v0.5.3", status, body)
        for status, body in ((500, rel), (200, {**rel, "id": 8}), (200, {**rel, "published_at": None}),
                             (200, {**rel, "published_at": ""}), (200, {**rel, "draft": True})):
            with self.subTest(confirmed=(status, body)), self.assertRaises(policy.Refusal):
                policy.check_release_published("v0.5.3", 7, status, body)

    def test_release_request_pins_the_candidate_and_publishes_immediately(self) -> None:
        body = policy.release_request("v0.5.3", SHA, CTX)
        self.assertEqual({k: body[k] for k in ("tag_name", "target_commitish", "name", "draft", "prerelease")},
                         {"tag_name": "v0.5.3", "target_commitish": SHA, "name": "v0.5.3", "draft": False,
                          "prerelease": False})
        self.assertIn(f"/actions/runs/{probe.RUN_ID}/attempts/1", body["body"])


EXPECTED_SEQUENCE = [
    ("GET", f"/actions/runs/{probe.RUN_ID}/attempts/1"), ("GET", "/git/ref/heads/main"),
    ("GET", "/git/ref/tags/v0.5.3"), ("GET", "/releases?per_page=100&page=1"), ("POST", "/git/refs"),
    ("GET", "/git/ref/tags/v0.5.3"), ("GET", "/git/ref/heads/main"), ("GET", "/releases?per_page=100&page=1"),
    ("POST", "/releases"), ("GET", "/releases/100"), ("GET", "/git/ref/tags/v0.5.3"),
]


class TestPublishSequence(unittest.TestCase):
    def test_a_valid_dispatch_creates_the_tag_then_the_release_and_confirms_both(self) -> None:
        inner = probe.FakeGitHub(_options())
        result, github = _publish(_options(), inner)
        self.assertEqual(result.outcome, "published", result.reason)
        self.assertEqual(github.log, EXPECTED_SEQUENCE)
        self.assertEqual(github.bodies[0], {"ref": "refs/tags/v0.5.3", "sha": SHA})
        self.assertEqual(github.bodies[1], policy.release_request("v0.5.3", SHA, CTX))
        self.assertEqual(result.writes, [{"op": "create_tag", "tag": "v0.5.3", "sha": SHA},
                                         {"op": "create_release", "tag": "v0.5.3", "sha": SHA}])
        self.assertEqual(inner.refs["refs/tags/v0.5.3"], SHA)
        self.assertEqual([r["tag_name"] for r in inner.releases], ["v0.5.2", "v0.5.3"])

    def test_a_descendant_main_tip_is_compared_before_each_write(self) -> None:
        result, github = _publish(_options(main="descendant"))
        self.assertEqual(result.outcome, "published", result.reason)
        compares = [i for i, (_, path) in enumerate(github.log) if path.startswith("/compare/")]
        self.assertEqual(len(compares), 2)
        self.assertEqual(github.log[compares[0]], ("GET", f"/compare/{SHA}...{probe.DESCENDANT_SHA}"))
        self.assertLess(compares[1], github.log.index(("POST", "/releases")))

    def test_refusals_before_any_write_send_no_post(self) -> None:
        for options in (_options(state="draft_later_page"), _options(state="listing_error"),
                        _options(main="diverged"), _options(shard_6="cancelled"), _options(attempt=2)):
            with self.subTest(options={k: v for k, v in options.items() if probe.DEFAULTS[k] != v}):
                result, github = _publish(options)
                self.assertEqual((result.outcome, result.writes), ("denied", []))
                self.assertNotIn("POST", [m for m, _ in github.log])

    def test_late_page_drafts_are_found_by_reading_every_page(self) -> None:
        result, github = _publish(_options(state="draft_later_page"))
        self.assertIn("draft release for v0.5.3", result.reason)
        self.assertEqual([p for _, p in github.log if p.startswith("/releases")],
                         ["/releases?per_page=100&page=1", "/releases?per_page=100&page=2"])

    def test_cancellation_is_checked_at_each_write_boundary(self) -> None:
        result, github = _publish(_options(), cancelled=lambda: True)
        self.assertEqual((result.outcome, result.writes), ("denied", []))
        self.assertIn("cancelled before create_tag", result.reason)
        calls = iter([False, True])
        result, github = _publish(_options(), cancelled=lambda: next(calls))
        self.assertEqual((result.outcome, [w["op"] for w in result.writes]), ("stopped", ["create_tag"]))
        self.assertIn("cancelled before create_release", result.reason)
        self.assertEqual([m for m, _ in github.log].count("POST"), 1)

    def test_a_retry_after_a_partial_write_leaves_existing_state_alone(self) -> None:
        github = probe.FakeGitHub(_options(fault="release_timeout"))
        first, _ = _publish(_options(fault="release_timeout"), github)
        self.assertEqual((first.outcome, [w["op"] for w in first.writes]), ("stopped", ["create_tag", "create_release"]))
        self.assertIn("Inspect the tag and every release for v0.5.3", first.reason)
        github.o = _options()  # the owner retries the same version once the fault is gone
        again, recorder = _publish(_options(), github)
        self.assertEqual((again.outcome, again.writes), ("denied", []))
        self.assertIn("tag v0.5.3 already exists", again.reason)
        self.assertNotIn("POST", [m for m, _ in recorder.log])
        self.assertEqual(github.refs["refs/tags/v0.5.3"], SHA)
        twice, _ = _publish(_options(), probe.FakeGitHub(_options()))
        self.assertEqual(twice.outcome, "published")

    def test_transport_failures_are_never_evidence_of_absence(self) -> None:
        class Flaky:
            def __init__(self, fail_at: int) -> None:
                self.inner, self.calls, self.fail_at = probe.FakeGitHub(_options()), 0, fail_at

            def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
                self.calls += 1
                if self.calls == self.fail_at:
                    raise publisher.TransportError(f"{method} {path} failed: TimeoutError")
                return self.inner.request(method, path, body)

        for fail_at in range(1, len(EXPECTED_SEQUENCE) + 1):
            with self.subTest(fail_at=EXPECTED_SEQUENCE[fail_at - 1]):
                result, _ = _publish(_options(), Flaky(fail_at))
                self.assertNotEqual(result.outcome, "published")
                self.assertEqual(result.outcome, "denied" if fail_at <= 4 else "stopped")
                self.assertIn("TimeoutError", result.reason)


class _MainMovesAfterTag(probe.FakeGitHub):
    """Main moves to ``after`` (descendant/diverged/unknown) right after the tag is created."""

    def __init__(self, after: str) -> None:
        super().__init__(_options())
        self.after = after

    def _create_ref(self, rest: str, body: Any) -> tuple[int, Any]:
        answer = super()._create_ref(rest, body)
        self.o = {**self.o, "main": self.after}
        self.refs[policy.MAIN_REF] = probe.DESCENDANT_SHA if self.after == "descendant" else probe.DIVERGED_SHA
        return answer


class TestAncestryThroughTheRealTransport(unittest.TestCase):
    """Main advancing before or after the tag goes through ``GitHub.request``'s containment, never around it."""

    def test_a_still_reachable_candidate_publishes_only_itself_whenever_main_advances(self) -> None:
        for name, github in (("unchanged", probe.FakeGitHub(_options())),
                             ("before", probe.FakeGitHub(_options(main="descendant"))),
                             ("after tag", _MainMovesAfterTag("descendant"))):
            with self.subTest(main=name):
                result, log = _publish(_options(), github)
                self.assertEqual(result.outcome, "published", result.reason)
                self.assertEqual(result.writes, [{"op": op, "tag": "v0.5.3", "sha": SHA}
                                                 for op in ("create_tag", "create_release")])
                self.assertEqual(github.refs["refs/tags/v0.5.3"], SHA)
                self.assertEqual([r["tag_name"] for r in github.releases], ["v0.5.2", "v0.5.3"])
                self.assertEqual(sum(p.startswith("/compare/") for _, p in log.log), 0 if name == "unchanged" else
                                 1 if name == "after tag" else 2)

    def test_losing_or_unproven_ancestry_after_the_tag_stops_with_a_structured_report(self) -> None:
        for after, needle in (("diverged", "no longer on main"), ("unknown", "compare HTTP 502")):
            with self.subTest(after=after):
                github = _MainMovesAfterTag(after)
                result, log = _publish(_options(), github)
                self.assertEqual((result.outcome, result.writes), ("stopped", [
                    {"op": "create_tag", "tag": "v0.5.3", "sha": SHA}]))
                self.assertIn(needle, result.reason)
                self.assertIn("Inspect the tag and every release for v0.5.3", result.reason)
                self.assertEqual([m for m, _ in log.log].count("POST"), 1)
                self.assertEqual(github.refs["refs/tags/v0.5.3"], SHA)  # left alone, never repaired
                self.assertEqual([r["tag_name"] for r in github.releases], ["v0.5.2"])

    def test_unexpected_errors_are_reported_as_denied_or_stopped_never_raised(self) -> None:
        class Breaks:
            def __init__(self, at: tuple[str, str]) -> None:
                self.inner, self.at = probe.transport(probe.FakeGitHub(_options())), at

            def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
                if (method, path.removeprefix(publisher.API_PREFIX)) == self.at:
                    raise RuntimeError("boom \x00")
                return self.inner.request(method, path, body)

        for at, outcome, ops in ((("GET", "/git/ref/heads/main"), "denied", []),
                                 (("GET", "/releases/100"), "stopped", ["create_tag", "create_release"])):
            with self.subTest(at=at):
                result, _ = _publish(_options(), Breaks(at))
                self.assertEqual((result.outcome, [w["op"] for w in result.writes]), (outcome, ops))
                self.assertIn("unexpected RuntimeError: 'boom \\x00'", result.reason)


PROBE_TABLE: list[tuple[dict[str, Any], str, list[str], str]] = [
    ({}, "published", ["create_tag", "create_release"], "published v0.5.3"),
    ({"version": "v0.5.3"}, "denied", [], "not a bare stable X.Y.Z"),
    ({"version": "0.5.2", "plugin_version": "0.5.2", "dashboard_version": "0.5.2"}, "denied", [], "v0.5.2 already"),
    ({"plugin_version": "0.5.4"}, "denied", [], "plugin.yaml version"),
    ({"dashboard_version": "0.5.4"}, "denied", [], "dashboard/manifest.json version"),
    ({"actor": "mallory"}, "denied", [], "original actor"),
    ({"actor_id": 7}, "denied", [], "original actor id"),
    ({"triggering_actor": "mallory", "triggering_id": 7, "attempt": 2}, "denied", [], "triggering actor"),
    ({"triggering_id": 7}, "denied", [], "triggering_actor 'tozes' (id 7)"),
    ({"triggering_id": 7, "attempt": 2}, "denied", [], "triggering_actor 'tozes' (id 7)"),
    ({"repository": "fork/factonio"}, "denied", [], "repository"),
    ({"ref": "refs/tags/v0.5.3"}, "denied", [], "ref"),
    ({"attempt": 2}, "denied", [], "does not cover this attempt"),
    ({"attempt": 2, "evidence_attempt": 2}, "published", ["create_tag", "create_release"], "published"),
    ({"evidence_sha": "b" * 40}, "denied", [], "covers sha"),
    ({"main": "descendant"}, "published", ["create_tag", "create_release"], "published"),
    ({"main": "diverged"}, "denied", [], "no longer on main"),
    ({"main": "unknown"}, "denied", [], "cannot prove"),
    ({"shard_6": "skipped", "benchmark": "slow"}, "denied", [], "required job tests is 'skipped'"),
    ({"shard_6": "cancelled"}, "denied", [], "'cancelled'"),
    ({"shard_6": "failure"}, "denied", [], "'failure'"),
    ({"shard_6": "missing"}, "denied", [], "shard(s) [6]"),
    ({"broken_exit": 0}, "denied", [], "broken_exit"),
    ({"forged_exit": 2}, "denied", [], "forged_exit"),
    ({"benchmark": "slow"}, "published", ["create_tag", "create_release"], "published"),
    ({"benchmark": "missing"}, "denied", [], "report is missing"),
    ({"benchmark": "upload_failed"}, "denied", [], "required job benchmarks"),
    ({"benchmark": "wrong_sha"}, "denied", [], "not for the candidate"),
    ({"benchmark": "failed_sample"}, "denied", [], "unsuccessful sample"),
    ({"state": "same_tag"}, "denied", [], "already exists"),
    ({"state": "other_tag"}, "denied", [], "already exists"),
    ({"state": "release_only"}, "denied", [], "draft release"),
    ({"state": "draft_later_page"}, "denied", [], "draft release"),
    ({"state": "listing_error"}, "denied", [], "release absence is unproven"),
    ({"fault": "tag_conflict"}, "stopped", ["create_tag"], "HTTP 422"),
    ({"fault": "tag_changed"}, "stopped", ["create_tag"], f"points at {probe.OTHER_SHA}"),
    ({"fault": "release_appeared"}, "stopped", ["create_tag"], "a release for v0.5.3 already exists"),
    ({"fault": "release_timeout"}, "stopped", ["create_tag", "create_release"], "TimeoutError"),
    ({"fault": "confirmation_failed"}, "stopped", ["create_tag", "create_release"], "cannot confirm"),
]


class TestReleaseProbe(unittest.TestCase):
    def test_every_documented_control_reaches_its_outcome(self) -> None:
        for overrides, outcome, ops, needle in PROBE_TABLE:
            with self.subTest(overrides=overrides):
                result = _run(**overrides)
                self.assertEqual(set(result), {"outcome", "reason", "writes"})
                self.assertEqual((result["outcome"], [w["op"] for w in result["writes"]]), (outcome, ops), result)
                self.assertIn(needle, result["reason"])
                self.assertTrue(all(w == {"op": w["op"], "tag": "v0.5.3", "sha": SHA} for w in result["writes"]))
                if outcome == "stopped":
                    self.assertIn("Inspect the tag and every release", result["reason"])

    def test_controls_combine_and_each_probe_is_independent(self) -> None:
        self.assertEqual(_run(main="descendant", benchmark="slow", attempt=3, evidence_attempt=3)["outcome"],
                         "published")
        self.assertEqual(_run(state="same_tag", fault="tag_conflict")["writes"], [])
        self.assertEqual(_run()["outcome"], "published")  # no effect survives a probe invocation
        self.assertEqual(_run()["outcome"], "published")

    def test_options_are_strict(self) -> None:
        self.assertEqual(probe.parse_options(["{}"]), probe.DEFAULTS)
        for argv in ([], ["{}", "{}"], [""], ["[]"], ['"x"'], ["{"], ['{"bogus": 1}'], ['{"version": 5}'],
                     ['{"actor_id": "1515772"}'], ['{"actor_id": true}'], ['{"attempt": 0}'], ['{"attempt": 1.0}'],
                     ['{"evidence_attempt": -1}'], ['{"main": "behind"}'], ['{"state": "FREE"}'],
                     ['{"fault": null}'], ['{"version": "0.5.3", "version": "0.5.4"}'], ['{"broken_exit": NaN}'],
                     ['{"benchmark": "valid", "Benchmark": "missing"}']):
            with self.subTest(argv=argv), self.assertRaises(probe.UsageError):
                probe.parse_options(argv)

    def test_cli_exit_codes_and_json_stdout(self) -> None:
        for argv, code, outcome in ((["{}"], 0, "published"), (['{"version":"v0.5.3"}'], 1, "denied"),
                                    (['{"fault":"tag_conflict"}'], 1, "stopped")):
            out = io.StringIO()
            with self.subTest(argv=argv), contextlib.redirect_stdout(out):
                self.assertEqual(probe.main(argv), code)
            self.assertEqual(json.loads(out.getvalue())["outcome"], outcome)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(probe.main(['{"nope": 1}']), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("unknown probe option", err.getvalue())

    def test_the_public_command_runs_offline_without_credentials(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_"))}
        for arg, code in (("{}", 0), ('{"version":"v0.5.3"}', 1), ("{bad", 2)):
            proc = subprocess.run([sys.executable, "-B", "tools/release_probe.py", arg], cwd=PLUGIN_ROOT, env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, code, proc.stderr)
            if code < 2:
                self.assertEqual(json.loads(proc.stdout)["writes"] == [], code == 1)

    def test_the_probe_never_reads_a_token_or_opens_a_socket(self) -> None:
        def no_network(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the probe must not touch the network")

        with mock.patch.object(socket.socket, "connect", no_network), \
                mock.patch.object(http.client, "HTTPSConnection", no_network), \
                mock.patch.dict(os.environ, {"GH_TOKEN": "ghs_secret"}), \
                mock.patch.object(os.environ.__class__, "get", side_effect=AssertionError("env read")):
            for overrides, outcome, _, _ in PROBE_TABLE:
                self.assertEqual(_run(**overrides)["outcome"], outcome)


class _Conn:
    """A fake ``http.client`` connection: records each request, then answers or raises ``outcome``."""

    def __init__(self, outcome: Any, status: int = 200) -> None:
        self.outcome, self.status, self.sent, self.closed = outcome, status, [], False

    def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
        self.sent.append((method, path, body, headers))

    def getresponse(self) -> "_Conn":
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self

    def read(self, n: int) -> bytes:
        return self.outcome[:n]

    def close(self) -> None:
        self.closed = True


class TestGitHubTransport(unittest.TestCase):
    def test_requests_go_only_to_the_canonical_api_for_this_repository(self) -> None:
        conn = _Conn(b'{"ok": true}', 201)
        github = publisher.GitHub("ghs_token", lambda: conn)
        self.assertEqual(github.request("POST", f"{publisher.API_PREFIX}/git/refs", {"a": 1}), (201, {"ok": True}))
        method, path, body, headers = conn.sent[0]
        self.assertEqual((method, path, json.loads(body)), ("POST", "/repos/omnim-ai/factonio/git/refs", {"a": 1}))
        self.assertEqual(headers["Authorization"], "Bearer ghs_token")
        self.assertTrue(conn.closed)
        self.assertEqual(f"https://{publisher.GitHub.HOST}", policy.API_URL)
        for path in ("/repos/omnim-ai/other/git/refs", "/user", f"{publisher.API_PREFIX}/../other/x",
                     f"{publisher.API_PREFIX}", "https://evil.example/repos/omnim-ai/factonio/x"):
            with self.subTest(path=path), self.assertRaises(policy.Refusal):
                github.request("GET", path)
        self.assertEqual(len(conn.sent), 1)

    def test_containment_is_per_segment_so_the_ancestry_compare_is_allowed(self) -> None:
        conn = _Conn(b"{}")
        github = publisher.GitHub("ghs_token", lambda: conn)
        allowed = [p for _, p in EXPECTED_SEQUENCE] + [f"/compare/{SHA}...{probe.DESCENDANT_SHA}"]
        for path in allowed:
            github.request("GET", publisher.API_PREFIX + path)
        self.assertEqual([p for _, p, _, _ in conn.sent], [publisher.API_PREFIX + p for p in allowed])
        for rest in ("/..", "/git/../../other", "/./git/refs", "/git//refs", "/git/refs/", "/%2e%2e/other",
                     "/git\\..\\x", "/git/refs?page=../x", "/git/refs?a=1/b", "/git/refs#frag", "/git/re fs",
                     "/git/refs\n", "/git/refs\x00", "/git/r\u00e9fs", "/git/refs?"):
            with self.subTest(rest=rest), self.assertRaises(policy.Refusal) as cm:
                github.request("GET", publisher.API_PREFIX + rest)
            self.assertNotIn("ghs_token", str(cm.exception))
        self.assertEqual(len(conn.sent), len(allowed))

    def test_default_connections_are_verified_https_to_the_api_host_only(self) -> None:
        conn = publisher.GitHub("t")._connect()
        try:
            self.assertEqual((conn.host, conn.port, conn.timeout), ("api.github.com", 443, publisher.TIMEOUT_SECONDS))
            self.assertTrue(conn._context.check_hostname)
        finally:
            conn.close()

    def test_errors_redirects_and_oversize_bodies_never_read_as_success(self) -> None:
        path = f"{publisher.API_PREFIX}/git/ref/tags/v0.5.3"

        def call(outcome: Any, status: int = 200) -> tuple[int, Any]:
            return publisher.GitHub("ghs_secret", lambda: _Conn(outcome, status)).request("GET", path)

        self.assertEqual(call(b'{"message": "Not Found"}', 404), (404, {"message": "Not Found"}))
        self.assertEqual(call(b"", 302), (302, None))  # a redirect is a status, never followed with the token
        self.assertEqual(call(b"<html>"), (200, None))
        self.assertEqual(call(b"", 204), (204, None))
        for outcome in (TimeoutError("slow"), ConnectionResetError("reset"), http.client.IncompleteRead(b""),
                        ssl.SSLCertVerificationError("bad cert"), b" " * (publisher.MAX_RESPONSE_BYTES + 1)):
            with self.subTest(outcome=type(outcome).__name__), self.assertRaises(publisher.TransportError) as cm:
                call(outcome)
            self.assertNotIn("ghs_secret", str(cm.exception))
        with self.assertRaises(policy.Refusal):
            publisher.GitHub("")


class TestPublisherShell(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_files_are_read_only_inside_the_root_without_symlinks(self) -> None:
        (self.root / "ok.json").write_text("{}", encoding="utf-8")
        (self.root / "nul.json").write_bytes(b"{}\0")
        (self.root / "latin.json").write_bytes(b"\xff")
        outside = self.root.parent / f"{self.root.name}-outside.json"
        outside.write_text("{}", encoding="utf-8")
        self.addCleanup(outside.unlink)
        (self.root / "link.json").symlink_to(outside)
        (self.root / "dir.json").mkdir()
        self.assertEqual(publisher.read_contained(self.root, "ok.json"), "{}")
        for rel in ("missing.json", "link.json", "dir.json", f"../{outside.name}"):
            self.assertIsNone(publisher.read_contained(self.root, rel), rel)
        for rel in ("nul.json", "latin.json"):
            with self.subTest(rel=rel), self.assertRaises(policy.Refusal):
                publisher.read_contained(self.root, rel)

    def _env(self, **extra: str) -> dict[str, str]:
        out, summary = self.root / "out", self.root / "summary"
        return {**_env(), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary), **extra}

    def test_entrypoints_fail_closed_without_a_token_and_reject_unknown_commands(self) -> None:
        env = self._env()
        with mock.patch.object(publisher.os, "environ", env), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(publisher.main(["admit"]), 1)
            handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                self.assertEqual(publisher.main(["publish"]), 1)
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)
        self.assertIn("GH_TOKEN is missing", out.getvalue())
        self.assertFalse((self.root / "out").exists())  # nothing admitted
        self.assertIn("## Release denied", (self.root / "summary").read_text(encoding="utf-8"))
        with contextlib.redirect_stderr(io.StringIO()):
            for argv in ([], ["release"], ["admit", "publish"]):
                self.assertEqual(publisher.main(argv), 2)

    def test_admit_records_the_binding_for_the_publish_job(self) -> None:
        (self.root / "dashboard").mkdir()
        for rel, text in probe.manifests(_options()).items():
            (self.root / rel).write_text(text, encoding="utf-8")
        env = {**self._env(), "GH_TOKEN": "placeholder"}
        fake = probe.FakeGitHub(_options())
        with mock.patch.object(publisher, "GitHub", lambda token: fake), \
                mock.patch.object(publisher.Path, "cwd", lambda: self.root), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publisher._run_admit(env), 0)
        self.assertEqual((self.root / "out").read_text(encoding="utf-8"),
                         f"admitted={policy.binding(CTX, '0.5.3')}\n")


if __name__ == "__main__":
    unittest.main()
