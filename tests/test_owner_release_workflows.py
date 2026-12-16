"""Offline contract tests for the Release and CI workflows (stdlib only; `actionlint` checks the syntax separately).

They load `.github/workflows/{release,ci}.yml` with a small YAML-subset reader, evaluate the release gating
conditions, and execute the real CI shell steps (job-result strictness, formal negative controls, shard evidence,
everyday versus full test selection, benchmark validation) with negative controls. Each verdict is cross-checked with
`tools/release_policy.py`, so CI and the publisher cannot drift apart.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = PLUGIN_ROOT / ".github" / "workflows"

sys.path.insert(0, str(PLUGIN_ROOT / "tools"))
try:
    import release_policy as policy
finally:
    sys.path.pop(0)
from tests.test_owner_release_policy import BENCHMARK_VALID, SHA, benchmark_cases

FULL = "github.event_name == 'workflow_dispatch' && inputs.full_suite"
ATTEMPT_SUFFIX = f"${{{{ {FULL} && format('-attempt-{{0}}', github.run_attempt) || '' }}}}"
PINNED_USES = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
BASH = shutil.which("bash")


# --- YAML subset reader ------------------------------------------------------------------------------------------

_KEY = re.compile(r"(?P<key>[A-Za-z0-9_-]+):(?:[ ]+(?P<rest>.*))?")


def _strip_comment(text: str) -> str:
    quote = ""
    for i, ch in enumerate(text):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
    return text.rstrip()


def _scalar(text: str) -> Any:
    if text.startswith("[") and text.endswith("]"):
        return [_scalar(part.strip()) for part in text[1:-1].split(",") if part.strip()]
    if text == "{}":
        return {}
    if text.startswith('"'):
        return json.loads(text)
    if text.startswith("'"):
        return text[1:-1].replace("''", "'")
    if text in ("true", "false"):
        return text == "true"
    return int(text) if re.fullmatch(r"-?[0-9]+", text) else text


class _Reader:
    """Block mappings and sequences, plain/quoted/flow scalars and ``|``/``>`` block scalars (what workflows use)."""

    def __init__(self, text: str) -> None:
        self.lines, self.i = text.split("\n"), 0

    def _next(self) -> tuple[int, str] | None:
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if line.strip() and not line.lstrip().startswith("#"):
                return len(line) - len(line.lstrip(" ")), line.strip()
            self.i += 1
        return None

    def node(self, min_indent: int) -> Any:
        nxt = self._next()
        if nxt is None or nxt[0] < min_indent:
            return None
        return self.sequence(nxt[0]) if nxt[1] == "-" or nxt[1].startswith("- ") else self.mapping(nxt[0])

    def mapping(self, indent: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while (nxt := self._next()) and nxt[0] == indent and not nxt[1].startswith("- "):
            match = _KEY.fullmatch(nxt[1])
            if not match or match["key"] in out:
                raise ValueError(f"line {self.i + 1}: unsupported or duplicate key {nxt[1]!r}")
            rest = _strip_comment(match["rest"] or "")
            self.i += 1
            if rest in ("|", "|-", ">", ">-"):
                out[match["key"]] = self.block_scalar(indent, rest)
            elif rest:
                out[match["key"]] = _scalar(rest)
            else:
                after = self._next()
                same_indent_seq = after is not None and after[0] == indent and after[1].startswith("- ")
                out[match["key"]] = self.sequence(indent) if same_indent_seq else self.node(indent + 1)
        if nxt and nxt[0] > indent:
            raise ValueError(f"line {self.i + 1}: unexpected indentation")
        return out

    def sequence(self, indent: int) -> list[Any]:
        out: list[Any] = []
        while (nxt := self._next()) and nxt[0] == indent and nxt[1].startswith("- "):
            content = nxt[1][2:]
            if _KEY.fullmatch(content):
                self.lines[self.i] = " " * (indent + 2) + content
                out.append(self.mapping(indent + 2))
            else:
                out.append(_scalar(_strip_comment(content)))
                self.i += 1
        return out

    def block_scalar(self, parent: int, style: str) -> str:
        body: list[str] = []
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if line.strip() and len(line) - len(line.lstrip(" ")) <= parent:
                break
            body.append(line)
            self.i += 1
        while body and not body[-1].strip():
            body.pop()
        first = next(line for line in body if line.strip())
        cut = len(first) - len(first.lstrip(" "))
        rows = [line[cut:] for line in body]
        if style.startswith(">"):
            return " ".join(row.strip() for row in rows if row.strip()) + ("" if style.endswith("-") else "\n")
        return "\n".join(rows) + ("" if style.endswith("-") else "\n")


def load_workflow(name: str) -> dict[str, Any]:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    reader = _Reader(text)
    doc = reader.mapping(0)
    if reader._next() is not None:
        raise ValueError(f"{name}: unparsed content at line {reader.i + 1}")
    return doc


RELEASE = load_workflow("release.yml")
CI = load_workflow("ci.yml")


def _step(job: dict[str, Any], *, name: str | None = None, step_id: str | None = None) -> dict[str, Any]:
    found = [s for s in job["steps"] if (name and s.get("name", "").startswith(name)) or (step_id and
                                                                                        s.get("id") == step_id)]
    assert len(found) == 1, (name, step_id, found)
    return found[0]


def _all_jobs() -> list[tuple[str, str, dict[str, Any]]]:
    return [(wf, jid, job) for wf, doc in (("release.yml", RELEASE), ("ci.yml", CI)) for jid, job in doc["jobs"].items()]


# --- gating conditions -------------------------------------------------------------------------------------------

_TERM = re.compile(r"(?P<lhs>[a-z][\w.-]*) (?P<op>==|!=) '(?P<lit>[^']*)'")


def condition_terms(expr: str) -> set[tuple[str, str, str]]:
    """``a == 'x' && b != 'y'`` as a set of terms; anything else (``||``, functions, parentheses) is refused."""
    terms = set()
    for part in expr.split("&&"):
        match = _TERM.fullmatch(part.strip())
        if not match:
            raise ValueError(f"unsupported gating term {part.strip()!r}")
        terms.add((match["lhs"], match["op"], match["lit"]))
    return terms


def evaluate(expr: str, ctx: dict[str, Any]) -> bool:
    """Actions semantics for these terms: a missing context value is ``''`` and string equality ignores case."""
    for lhs, op, lit in condition_terms(expr):
        value = "" if ctx.get(lhs) is None else str(ctx[lhs])
        if (value.lower() == lit.lower()) != (op == "=="):
            return False
    return True


OWNER_TERMS = {
    ("github.event_name", "==", policy.EVENT), ("github.repository", "==", policy.REPOSITORY),
    ("github.ref", "==", policy.MAIN_REF), ("github.actor", "==", policy.OWNER_LOGIN),
    ("github.actor_id", "==", str(policy.OWNER_ID)), ("github.triggering_actor", "==", policy.OWNER_LOGIN),
}
OWNER_CTX = {"github.event_name": "workflow_dispatch", "github.repository": "omnim-ai/factonio",
             "github.ref": "refs/heads/main", "github.actor": "tozes", "github.actor_id": "1515772",
             "github.triggering_actor": "tozes", "needs.admission.result": "success",
             "needs.admission.outputs.admitted": "bound", "needs.verify.result": "success"}
NEGATIVE_CTX = {
    "github.event_name": ("push", "pull_request", "workflow_call", "schedule", ""),
    "github.repository": ("fork/factonio", ""), "github.ref": ("refs/heads/dev", "refs/tags/v0.5.3", ""),
    "github.actor": ("mallory", ""), "github.actor_id": ("1", ""), "github.triggering_actor": ("mallory", ""),
}


class TestReleaseGating(unittest.TestCase):
    def test_admission_and_publish_each_gate_on_the_owner_dispatch_on_main(self) -> None:
        jobs = RELEASE["jobs"]
        self.assertEqual(condition_terms(jobs["admission"]["if"]), OWNER_TERMS)
        self.assertEqual(condition_terms(jobs["publish"]["if"]), OWNER_TERMS | {
            ("needs.admission.result", "==", "success"), ("needs.verify.result", "==", "success")})
        self.assertEqual(condition_terms(jobs["verify"]["if"]), {("needs.admission.result", "==", "success"),
                                                                 ("needs.admission.outputs.admitted", "!=", "")})

    def test_the_real_conditions_allow_only_the_owner_and_refuse_every_other_context(self) -> None:
        for job in ("admission", "verify", "publish"):
            self.assertTrue(evaluate(RELEASE["jobs"][job]["if"], OWNER_CTX), job)
        for job in ("admission", "publish"):
            expr = RELEASE["jobs"][job]["if"]
            for key, values in NEGATIVE_CTX.items():
                for value in values:
                    with self.subTest(job=job, key=key, value=value):
                        self.assertFalse(evaluate(expr, {**OWNER_CTX, key: value}))
            ctx = dict(OWNER_CTX)
            del ctx["github.triggering_actor"]
            self.assertFalse(evaluate(expr, ctx))
        for key, value in (("needs.admission.result", "skipped"), ("needs.verify.result", "failure"),
                           ("needs.verify.result", "cancelled"), ("needs.admission.result", "")):
            self.assertFalse(evaluate(RELEASE["jobs"]["publish"]["if"], {**OWNER_CTX, key: value}), (key, value))
        self.assertFalse(evaluate(RELEASE["jobs"]["verify"]["if"], {**OWNER_CTX, "needs.admission.outputs.admitted": ""}))

    def test_loose_actions_equality_is_backed_by_exact_checks_in_the_publisher(self) -> None:
        ctx = {**OWNER_CTX, "github.triggering_actor": "TOZES"}
        self.assertTrue(evaluate(RELEASE["jobs"]["publish"]["if"], ctx))  # Actions compares strings ignoring case
        env = {"GITHUB_EVENT_NAME": policy.EVENT, "GITHUB_REPOSITORY": policy.REPOSITORY, "GITHUB_REF": policy.MAIN_REF,
               "GITHUB_WORKFLOW_REF": policy.WORKFLOW_REF, "GITHUB_API_URL": policy.API_URL, "GITHUB_ACTOR": "tozes",
               "GITHUB_ACTOR_ID": "1515772", "GITHUB_TRIGGERING_ACTOR": "TOZES", "GITHUB_SHA": SHA,
               "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1"}
        with self.assertRaises(policy.Refusal):
            policy.context(env)
        self.assertEqual(policy.context({**env, "GITHUB_TRIGGERING_ACTOR": "tozes"}).sha, SHA)


class TestReleaseWorkflowShape(unittest.TestCase):
    def test_only_an_explicit_dispatch_with_a_required_version_starts_a_release(self) -> None:
        self.assertEqual(list(RELEASE["on"]), ["workflow_dispatch"])
        inputs = RELEASE["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(list(inputs), ["version"])
        self.assertEqual({k: inputs["version"][k] for k in ("required", "type")}, {"required": True, "type": "string"})
        self.assertNotIn("default", inputs["version"])
        self.assertNotIn("concurrency", RELEASE)  # an unauthorized dispatch cannot displace a pending publisher

    def test_one_verification_graph_is_the_shared_exhaustive_ci(self) -> None:
        jobs = RELEASE["jobs"]
        self.assertEqual(list(jobs), ["admission", "verify", "publish"])
        verify = jobs["verify"]
        self.assertEqual(verify["uses"], "./.github/workflows/ci.yml")
        self.assertEqual(verify["with"], {"full_suite": True})
        self.assertEqual(verify["needs"], ["admission"])
        self.assertNotIn("secrets", verify)
        self.assertEqual(jobs["publish"]["needs"], ["admission", "verify"])
        self.assertEqual(jobs["publish"]["concurrency"], {"group": "release-publish-omnim-ai-factonio",
                                                          "cancel-in-progress": False})
        ci_groups = str(CI["concurrency"]["group"])
        self.assertFalse(ci_groups.startswith("release-publish"))

    def test_only_the_publish_job_can_write_and_only_contents(self) -> None:
        self.assertEqual(RELEASE["permissions"], {})
        self.assertEqual(CI["permissions"], {"contents": "read"})
        perms = {jid: job.get("permissions") for jid, job in RELEASE["jobs"].items()}
        self.assertEqual(perms, {"admission": {"contents": "read", "actions": "read"},
                                 "verify": {"contents": "read", "pull-requests": "read"},
                                 "publish": {"contents": "write", "actions": "read"}})
        for wf, jid, job in _all_jobs():
            writes = [k for k, v in (job.get("permissions") or {}).items() if v == "write"]
            self.assertEqual(writes, ["contents"] if (wf, jid) == ("release.yml", "publish") else [], (wf, jid))
        for name in ("release.yml", "ci.yml"):
            text = (WORKFLOWS / name).read_text(encoding="utf-8")
            self.assertNotIn("secrets.", text, name)
            self.assertNotIn("secrets: inherit", text, name)

    def test_every_action_is_pinned_and_checkouts_drop_credentials(self) -> None:
        for wf, jid, job in _all_jobs():
            for step in job.get("steps", []):
                if "uses" in step:
                    self.assertRegex(step["uses"], PINNED_USES, (wf, jid))
        for jid in ("admission", "publish"):
            steps = RELEASE["jobs"][jid]["steps"]
            checkout = steps[0]
            self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
            self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
            self.assertIs(checkout["with"]["persist-credentials"], False)
            self.assertEqual(checkout["with"]["sparse-checkout"].split(), ["tools/release_policy.py",
                                                                          "tools/release_publish.py", "plugin.yaml",
                                                                          "dashboard/manifest.json"])

    def test_the_publisher_runs_no_tests_installs_nothing_and_executes_no_artifact(self) -> None:
        steps = RELEASE["jobs"]["publish"]["steps"]
        self.assertEqual([s.get("uses", "").split("@")[0] for s in steps],
                         ["actions/checkout", "actions/download-artifact", ""])
        self.assertEqual(steps[2]["run"].strip(), "python3 -B tools/release_publish.py publish")
        self.assertEqual(steps[1]["with"]["path"], "${{ runner.temp }}/sidebar-reports")
        self.assertEqual(steps[2]["env"]["RELEASE_REPORTS"], steps[1]["with"]["path"])
        self.assertEqual(_step(RELEASE["jobs"]["admission"], step_id="admit")["run"].strip(),
                         "python3 -B tools/release_publish.py admit")

    def test_dispatch_values_and_the_token_reach_only_the_policy_steps_as_data(self) -> None:
        for jid, job in RELEASE["jobs"].items():
            for step in job.get("steps", []):
                self.assertNotIn("${{", step.get("run", ""), (jid, step.get("name")))
                env = step.get("env", {})
                if "GH_TOKEN" in env:
                    self.assertEqual(env["GH_TOKEN"], "${{ github.token }}")
                    self.assertIn("tools/release_publish.py", step["run"])
        token_steps = [(jid, s.get("id") or s.get("name")) for jid, job in RELEASE["jobs"].items()
                       for s in job.get("steps", []) if "GH_TOKEN" in s.get("env", {})]
        self.assertEqual(len(token_steps), 2)
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        self.assertEqual(text.count("${{ inputs.version }}"), 2)
        self.assertEqual(re.findall(r"(\w+): \$\{\{ inputs\.version \}\}", text), ["RELEASE_VERSION"] * 2)

    def test_publish_consumes_this_attempts_admission_evidence_and_reports(self) -> None:
        env = RELEASE["jobs"]["publish"]["steps"][2]["env"]
        self.assertEqual(env["RELEASE_ADMITTED"], "${{ needs.admission.outputs.admitted }}")
        self.assertEqual(env["RELEASE_EVIDENCE"], "${{ needs.verify.outputs.evidence }}")
        self.assertEqual(RELEASE["jobs"]["admission"]["outputs"], {"admitted": "${{ steps.admit.outputs.admitted }}"})
        upload = _step(CI["jobs"]["benchmarks"], name="Upload raw synthetic pilot results")
        download = RELEASE["jobs"]["publish"]["steps"][1]
        self.assertEqual(upload["with"]["name"], "sidebar-reports-${{ github.run_id }}-${{ github.run_attempt }}")
        self.assertEqual(download["with"]["name"], upload["with"]["name"])
        self.assertEqual(upload["with"]["if-no-files-found"], "error")


class TestCiWorkflowWiring(unittest.TestCase):
    def test_everyday_triggers_are_preserved_and_the_call_is_typed(self) -> None:
        on = CI["on"]
        self.assertEqual(list(on), ["push", "pull_request", "workflow_dispatch", "workflow_call"])
        self.assertEqual(on["push"], {"branches": ["main"]})
        self.assertEqual(on["pull_request"], {"types": ["opened", "synchronize", "reopened", "ready_for_review"]})
        manual = on["workflow_dispatch"]["inputs"]["full_suite"]
        self.assertEqual((manual["type"], manual["default"]), ("boolean", False))
        call = on["workflow_call"]
        self.assertEqual({k: call["inputs"]["full_suite"][k] for k in ("type", "required")},
                         {"type": "boolean", "required": True})
        self.assertEqual(call["outputs"]["evidence"]["value"], "${{ jobs.result.outputs.evidence }}")
        self.assertEqual(CI["concurrency"], {
            "group": "ci-${{ github.ref }}${{ inputs.full_suite && format('-full-{0}', github.run_id) || '' }}",
            "cancel-in-progress": True})

    def test_job_names_selection_and_the_required_check_are_unchanged(self) -> None:
        jobs = CI["jobs"]
        self.assertEqual(list(jobs), ["lint", "media", "tests", "benchmarks", "harness", "code-health", "result"])
        self.assertEqual(jobs["result"]["name"], "CI passed")
        self.assertEqual(jobs["result"]["needs"], ["lint", "media", "tests", "harness", "code-health", "benchmarks"])
        self.assertEqual(jobs["benchmarks"]["if"], FULL)
        self.assertTrue(jobs["media"]["if"].startswith("github.event_name == 'pull_request' &&"))
        ready = "github.event_name != 'pull_request' || github.event.pull_request.draft == false"
        for jid in ("lint", "tests", "harness", "code-health"):
            self.assertEqual(jobs[jid]["if"], ready, jid)
        self.assertEqual(jobs["result"]["if"], f"always() && ({ready})")
        tests = jobs["tests"]
        self.assertEqual(tuple(tests["strategy"]["matrix"]["shard"]), policy.SHARDS)
        self.assertIs(tests["strategy"]["fail-fast"], False)
        self.assertEqual(tests["timeout-minutes"], "${{ inputs.full_suite && 45 || 15 }}")
        run = _step(tests, name="Run Factonio test suite shard")
        self.assertEqual(run["env"]["FULL_SUITE"], f"${{{{ {FULL} }}}}")
        self.assertEqual(run["env"]["FACTONIO_REQUIRE_OWNER_CLI_TESTS"], "1")

    def test_exhaustive_artifacts_are_scoped_to_the_run_attempt(self) -> None:
        upload = _step(CI["jobs"]["tests"], name="Upload coverage shard")
        self.assertEqual(upload["with"]["name"], "coverage-shard-${{ matrix.shard }}" + ATTEMPT_SUFFIX)
        download = _step(CI["jobs"]["code-health"], name="Download test coverage shards")
        self.assertEqual(download["with"]["pattern"], "coverage-shard-*" + ATTEMPT_SUFFIX)
        self.assertIs(download["with"]["merge-multiple"], True)

    def test_strict_evidence_outputs_are_wired_from_the_jobs_that_prove_them(self) -> None:
        jobs = CI["jobs"]
        self.assertEqual(jobs["result"]["outputs"], {"evidence": "${{ steps.check.outputs.evidence }}"})
        self.assertEqual(jobs["code-health"]["outputs"], {"shards": "${{ steps.shards.outputs.shards }}"})
        self.assertEqual(jobs["harness"]["outputs"], {
            "broken_exit": "${{ steps.formal-controls.outputs.broken_exit }}",
            "forged_exit": "${{ steps.formal-controls.outputs.forged_exit }}"})
        env = _step(jobs["result"], step_id="check")["env"]
        self.assertEqual({k: env[k] for k in ("LINT", "MEDIA", "TESTS", "HARNESS", "CODE_HEALTH", "BENCHMARKS")},
                         {"LINT": "${{ needs.lint.result }}", "MEDIA": "${{ needs.media.result }}",
                          "TESTS": "${{ needs.tests.result }}", "HARNESS": "${{ needs.harness.result }}",
                          "CODE_HEALTH": "${{ needs.code-health.result }}",
                          "BENCHMARKS": "${{ needs.benchmarks.result }}"})
        self.assertEqual(env["SHARDS"], "${{ needs.code-health.outputs.shards }}")
        self.assertEqual(env["FULL_SUITE"], f"${{{{ {FULL} }}}}")
        steps = jobs["code-health"]["steps"]
        names = [s.get("id") or s.get("name") for s in steps]
        self.assertLess(names.index("shards"), names.index("Combine coverage shards to coverage.json"))


def _shim_dir(test: unittest.TestCase) -> Path:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return Path(tmp.name)


def _bash(script: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """A `run:` block the way Actions runs it: ``bash --noprofile --norc -eo pipefail``."""
    path = cwd / "step.sh"
    path.write_text(script, encoding="utf-8")
    assert BASH is not None
    return subprocess.run([BASH, "--noprofile", "--norc", "-eo", "pipefail", str(path)], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=60)


def _outputs(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    return dict(line.split("=", 1) for line in text.splitlines() if line)


GREEN = {"LINT": "success", "MEDIA": "skipped", "TESTS": "success", "HARNESS": "success", "CODE_HEALTH": "success",
         "BENCHMARKS": "success", "SHARDS": "1 2 3 4 5 6", "BROKEN_EXIT": "1", "FORGED_EXIT": "1"}
RESULT_CASES: dict[str, dict[str, str]] = {
    "green": {}, **{f"{job.lower()} {r}": {job: r} for job in ("LINT", "TESTS", "HARNESS", "CODE_HEALTH",
                                                               "BENCHMARKS")
                    for r in ("skipped", "cancelled", "failure", "")},
    "media ran": {"MEDIA": "success"}, "shard 6 missing": {"SHARDS": "1 2 3 4 5"}, "no shards": {"SHARDS": ""},
    "extra shard": {"SHARDS": "1 2 3 4 5 6 7"}, "broken 0": {"BROKEN_EXIT": "0"}, "forged 2": {"FORGED_EXIT": "2"},
    "broken missing": {"BROKEN_EXIT": ""}, "forged 0 broken 1": {"FORGED_EXIT": "0"},
}


def _facts_evidence(facts: dict[str, str], attempt: int = 1) -> str:
    """What the result step would emit for ``facts`` (for comparison with the policy when the step refuses)."""
    return json.dumps({"repository": policy.REPOSITORY, "sha": SHA, "run_id": 77, "attempt": attempt,
                       "full_suite": True, "jobs": {"lint": facts["LINT"], "media": facts["MEDIA"],
                                                    "tests": facts["TESTS"], "harness": facts["HARNESS"],
                                                    "code_health": facts["CODE_HEALTH"],
                                                    "benchmarks": facts["BENCHMARKS"]},
                       "shards": [int(s) for s in facts["SHARDS"].split()],
                       "formal": {"broken_exit": int(facts["BROKEN_EXIT"] or -1),
                                  "forged_exit": int(facts["FORGED_EXIT"] or -1)}})


@unittest.skipIf(BASH is None, "bash is required to execute workflow steps")
class TestCiShellSteps(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _shim_dir(self)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "python3").symlink_to(sys.executable)
        self.base_env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "LANG": "C.UTF-8"}

    def _result(self, facts: dict[str, str], full: bool, attempt: int = 1) -> tuple[int, dict[str, str]]:
        out = self.tmp / "github_output"
        out.unlink(missing_ok=True)
        results = " ".join(facts[k] for k in ("LINT", "MEDIA", "TESTS", "HARNESS", "CODE_HEALTH", "BENCHMARKS"))
        env = {**self.base_env, **facts, "RESULTS": results, "FULL_SUITE": "true" if full else "false",
               "GITHUB_OUTPUT": str(out), "GITHUB_REPOSITORY": policy.REPOSITORY, "GITHUB_SHA": SHA,
               "GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": str(attempt)}
        proc = _bash(_step(CI["jobs"]["result"], step_id="check")["run"], env, self.tmp)
        return proc.returncode, _outputs(out)

    def test_everyday_ci_keeps_success_or_skipped_semantics(self) -> None:
        everyday = {**GREEN, "BENCHMARKS": "skipped", "SHARDS": "", "BROKEN_EXIT": "", "FORGED_EXIT": ""}
        self.assertEqual(self._result(everyday, full=False), (0, {}))
        self.assertEqual(self._result({**everyday, "MEDIA": "success"}, full=False), (0, {}))
        self.assertEqual(self._result({**everyday, "LINT": "skipped", "TESTS": "skipped"}, full=False), (0, {}))
        for job in ("LINT", "MEDIA", "TESTS", "HARNESS", "CODE_HEALTH"):
            for r in ("failure", "cancelled"):
                self.assertEqual(self._result({**everyday, job: r}, full=False)[0], 1, (job, r))

    def test_the_exhaustive_result_and_the_publisher_policy_agree_on_every_case(self) -> None:
        ctx = policy.Context(sha=SHA, run_id=77, attempt=1)
        for label, change in RESULT_CASES.items():
            facts = {**GREEN, **change}
            code, outputs = self._result(facts, full=True)
            with self.subTest(case=label):
                if label == "green":
                    self.assertEqual(code, 0)
                    policy.check_evidence(outputs["evidence"], ctx)
                    self.assertEqual(json.loads(outputs["evidence"]), json.loads(_facts_evidence(facts)))
                    continue
                self.assertEqual((code, outputs), (1, {}))
                if "" not in (facts["BROKEN_EXIT"], facts["FORGED_EXIT"]):
                    with self.assertRaises(policy.Refusal):
                        policy.check_evidence(_facts_evidence(facts), ctx)

    def test_evidence_records_the_attempt_that_produced_it(self) -> None:
        code, outputs = self._result(GREEN, full=True, attempt=3)
        self.assertEqual(code, 0)
        policy.check_evidence(outputs["evidence"], policy.Context(sha=SHA, run_id=77, attempt=3))
        with self.assertRaises(policy.Refusal):
            policy.check_evidence(outputs["evidence"], policy.Context(sha=SHA, run_id=77, attempt=4))

    def test_both_formal_negative_controls_must_exit_one_independently(self) -> None:
        shim = self.tmp / "fake-bin"
        shim.mkdir()
        fake = shim / "python3"
        fake.write_text('#!/bin/sh\ncase "$*" in\n  *panel_consensus_broken.qnt*) exit "$BROKEN" ;;\n'
                        '  *panel_consensus_invalid_trace.jsonl*) exit "$FORGED" ;;\nesac\nexit 99\n', encoding="utf-8")
        fake.chmod(0o755)
        script = _step(CI["jobs"]["harness"], step_id="formal-controls")["run"]
        for broken, forged in ((1, 1), (0, 1), (1, 0), (2, 1), (1, 2), (0, 0), (2, 2)):
            out = self.tmp / "formal_output"
            out.unlink(missing_ok=True)
            env = {"PATH": f"{shim}{os.pathsep}{os.environ.get('PATH', '')}", "BROKEN": str(broken),
                   "FORGED": str(forged), "GITHUB_OUTPUT": str(out)}
            proc = _bash(script, env, self.tmp)
            with self.subTest(broken=broken, forged=forged):
                self.assertEqual(proc.returncode == 0, (broken, forged) == (1, 1), proc.stdout + proc.stderr)
                self.assertEqual(_outputs(out), {"broken_exit": str(broken), "forged_exit": str(forged)})

    def test_shard_evidence_lists_only_nonempty_numbered_shards_present(self) -> None:
        script = _step(CI["jobs"]["code-health"], step_id="shards")["run"]
        for present, empty, expected in (([1, 2, 3, 4, 5, 6], [], "1 2 3 4 5 6"), ([1, 2, 3, 4, 5], [6], "1 2 3 4 5"),
                                         ([6, 2, 10, 1], [], "1 2 6 10"), ([], [], "")):
            cov = self.tmp / f"cov-{len(present)}-{len(empty)}"
            cov.mkdir()
            for n in present:
                (cov / f"coverage.shard-{n}").write_text("data", encoding="utf-8")
            for n in empty:
                (cov / f"coverage.shard-{n}").write_text("", encoding="utf-8")
            (cov / "coverage.shard-x").write_text("data", encoding="utf-8")
            (cov / "coverage.shard-3.bak").write_text("data", encoding="utf-8")
            out = self.tmp / "shards_output"
            out.unlink(missing_ok=True)
            proc = _bash(script, {**self.base_env, "COV_DIR": str(cov), "GITHUB_OUTPUT": str(out)}, self.tmp)
            with self.subTest(present=present, empty=empty):
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(_outputs(out), {"shards": expected})

    def test_everyday_runs_select_affected_tests_and_full_runs_select_everything(self) -> None:
        step = _step(CI["jobs"]["tests"], name="Run Factonio test suite shard")
        workspace = self.tmp / "ws"
        py = workspace / "hermes-agent" / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True)
        argv_file = self.tmp / "argv"
        py.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{argv_file}"\n', encoding="utf-8")
        py.chmod(0o755)
        values = {"github.workspace": str(workspace), "matrix.shard": "2", "strategy.job-total": "6"}

        def substitute(match: re.Match[str]) -> str:
            return values[match.group(1)]  # an unknown expression fails the test instead of passing silently

        script = re.sub(r"\$\{\{ ([\w.-]+) \}\}", substitute, step["run"])
        self.assertNotIn("${{", script)
        for full, base, selection in (("true", "", ["--full"]), ("true", "abc123", ["--full"]),
                                      ("false", "abc123", ["--affected-base", "abc123"]), ("false", "", []),
                                      ("", "abc123", ["--affected-base", "abc123"])):
            env = {**self.base_env, "FULL_SUITE": full, "BASE": base, "COV_DIR": str(self.tmp / "cov")}
            proc = _bash(script, env, self.tmp)
            with self.subTest(full=full, base=base):
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv = argv_file.read_text(encoding="utf-8").splitlines()
                self.assertEqual(argv[:argv.index("--shard")], ["tools/run_tests.py", *selection])
                self.assertEqual(argv[argv.index("--shard") + 1], "2/6")

    def test_ci_benchmark_validation_and_the_publisher_policy_agree(self) -> None:
        script = _step(CI["jobs"]["benchmarks"], name="Measure cold and history journeys")["run"]
        validator = script.split("<<'PY'\n")[2].split("\nPY")[0]
        valid = {name: json.loads(json.dumps(report)) for label, (name, report) in benchmark_cases().items()
                 if label in ("valid cold", "valid history")}
        for label, (name, report) in benchmark_cases().items():
            reports = self.tmp / "reports"
            shutil.rmtree(reports, ignore_errors=True)
            reports.mkdir()
            for other, body in {**valid, name: report}.items():
                (reports / f"{other}.json").write_text(json.dumps(body), encoding="utf-8")
            env = {**self.base_env, "REPORTS": str(reports), "GITHUB_SHA": SHA,
                   "GITHUB_STEP_SUMMARY": str(self.tmp / "summary")}
            proc = subprocess.run([sys.executable, "-c", validator], env=env, capture_output=True, text=True,
                                  timeout=60)
            with self.subTest(case=label):
                self.assertEqual(proc.returncode == 0, label in BENCHMARK_VALID, proc.stderr[-400:])
                try:
                    policy.check_benchmark(name, json.dumps(report), SHA)
                    accepted = True
                except policy.Refusal:
                    accepted = False
                self.assertEqual(accepted, proc.returncode == 0)


class TestWorkflowReader(unittest.TestCase):
    def test_reader_covers_the_constructs_the_workflows_use(self) -> None:
        doc = _Reader("a: 1  # c\nb: 'x # y'\nc: [x, 'y']\nd:\n  - k: v\n    l: |\n      one\n        two\n"
                      "  - plain\ne: >-\n  f\n  g\nf: {}\ng:\n- s\nh: \"q\"\n").mapping(0)
        self.assertEqual(doc, {"a": 1, "b": "x # y", "c": ["x", "y"], "d": [{"k": "v", "l": "one\n  two\n"}, "plain"],
                               "e": "f g", "f": {}, "g": ["s"], "h": "q"})
        for bad in ("a: 1\na: 2\n", "a: 1\n   b: 2\n", "? complex\n"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _Reader(bad).mapping(0)

    def test_condition_parser_refuses_what_it_cannot_evaluate(self) -> None:
        for bad in ("always()", "a == 'x' || b == 'y'", "(a == 'x')", "a == x", "!cancelled() && a == 'x'"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                condition_terms(bad)
        self.assertFalse(evaluate("a == 'x'", {}))
        self.assertTrue(evaluate("a != ''", {"a": "v"}))


if __name__ == "__main__":
    unittest.main()
