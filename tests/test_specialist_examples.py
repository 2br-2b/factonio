"""Offline walkthrough of the example specialist reviewers (#471 Unit 8).

The two briefs in ``docs/examples/specialist-reviewers/`` are configured with the owner CLI on disposable local Git
Repositories built from ``walkthrough-fixture.json``. Every step after that is a real Factonio decision path: ``verify``
(Mechanical Verification plus Card spawn), ``specialists status``, ``land-change`` and ``countersign --specialist``.
Only the specialist workers' judgment is replaced, by `_stand_in_review`, a deterministic script that applies each
brief's rule with nothing but the Card body, the base branch and checked-in files. No forge, network or SDK download is
used, and the isolated Hermes home is deleted afterwards.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

EXAMPLES = PLUGIN_ROOT / "docs" / "examples" / "specialist-reviewers"
FIXTURE = EXAMPLES / "walkthrough-fixture.json"
BASELINE = "api/public-api.txt"
WORKSTREAM = "ws-specialist-examples"
POLICY = (("sdk-compat", "SDK compatibility", "required", "sdk-compatibility.md"),
          ("maintainability", "Maintainability", "advisory", "maintainability.md"))
NETWORK_GIT = frozenset({"fetch", "push", "clone", "pull", "ls-remote"})


def _cli(*argv: str) -> tuple[int, Any]:
    """One in-process ``hermes factonio`` call: ``(exit code, parsed JSON stdout)``."""
    import argparse

    from factonio.entrypoints.commands import handle_cli, setup_parser

    parser = argparse.ArgumentParser(prog="hermes factonio")
    setup_parser(parser)
    out, code = io.StringIO(), 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            handle_cli(parser.parse_args(list(argv)), PLUGIN_ROOT)
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, json.loads(out.getvalue())


def _git(repo: Path, *args: str) -> str:
    """``git`` in ``repo``, never redirected by an inherited ``GIT_DIR``-style variable (a caller's Git hook)."""
    from factonio.foundation.git_cli import clean_git_env

    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=clean_git_env()).stdout


def _show(repo: Path, rev: str, path: str) -> str | None:
    from factonio.foundation.git_cli import clean_git_env

    done = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True, text=True,
                          env=clean_git_env())
    return done.stdout if done.returncode == 0 else None


def _python_files(repo: Path, rev: str) -> dict[str, str]:
    names = _git(repo, "ls-tree", "-r", "-z", "--name-only", rev).split("\0")
    return {n: _show(repo, rev, n) or "" for n in names if n.endswith(".py")}


def _public_names(files: dict[str, str]) -> dict[str, tuple[str, int]]:
    """Every public dotted name defined or re-exported by the Python modules, with its ``(file, line)``."""
    found: dict[str, tuple[str, int]] = {}
    for path, text in files.items():
        module = path[:-3].replace("/", ".").removesuffix(".__init__")
        for node in ast.parse(text).body:
            if isinstance(node, ast.ImportFrom):
                names = [(a.asname or a.name, node) for a in node.names]
            elif isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                names = [(node.name, node)]
                if isinstance(node, ast.ClassDef):
                    names += [(f"{node.name}.{m.name}", m) for m in node.body if isinstance(m, ast.FunctionDef)]
            else:
                continue
            for name, where in names:
                if not any(part.startswith("_") for part in name.split(".")):
                    found[f"{module}.{name}"] = (path, where.lineno)
    return found


def _functions(files: dict[str, str]) -> Iterator[tuple[str, str, int, str]]:
    """``(file, qualified name, line, body dump)`` of every function with three or more statements."""
    for path, text in files.items():
        for node in ast.walk(ast.parse(text)):
            for fn in getattr(node, "body", []):
                if isinstance(fn, ast.FunctionDef) and len(fn.body) >= 3:
                    owner = f"{node.name}." if isinstance(node, ast.ClassDef) else ""
                    yield path, owner + fn.name, fn.lineno, ast.dump(ast.Module(body=fn.body, type_ignores=[]))


def _sdk_compatibility(repo: Path, base: str, head: str, changed: list[str]) -> tuple[str, str, list[str]]:
    baseline = _show(repo, base, BASELINE)
    if baseline is None:
        return ("inconclusive", f"the base branch `{base}` has no checked-in `{BASELINE}`, so the released public API "
                "is unknown; no published SDK was downloaded to stand in for it", [])
    released = [line.strip() for line in baseline.splitlines() if line.strip()]
    before, after = _public_names(_python_files(repo, base)), _public_names(_python_files(repo, head))
    findings = [f"{':'.join(map(str, before.get(n, (BASELINE, i))))} removed public {n}, listed in {BASELINE}: "
                "callers of it break" for i, n in enumerate(released, start=1) if n not in after]
    if findings:
        return "reject", f"{len(findings)} name(s) of the released public API are gone at the head", findings
    scope = "a docs-only diff" if not any(p.endswith(".py") for p in changed) else "the diff"
    return "pass", (f"{scope} ({', '.join(changed)}) keeps all {len(released)} names of {BASELINE} on `{base}`"), []


def _maintainability(repo: Path, base: str, head: str, changed: list[str]) -> tuple[str, str, list[str]]:
    old = {(path, name) for path, name, _line, _dump in _functions(_python_files(repo, base))}
    seen: dict[str, tuple[str, str, int]] = {}
    findings = []
    for path, name, line, dump in _functions(_python_files(repo, head)):
        if dump in seen and (path, name) not in old:
            first = seen[dump]
            findings.append(f"{path}:{line} {name} repeats {first[0]}:{first[2]} {first[1]}; one shared request "
                            "helper would remove the copy")
        seen.setdefault(dump, (path, name, line))
    if findings:
        return "reject", "the diff adds duplicated request-building logic", findings
    return "pass", f"the diff ({', '.join(changed)}) adds no function that repeats existing logic", []


RULES: dict[str, Callable[[Path, str, str, list[str]], tuple[str, str, list[str]]]] = {
    "sdk-compatibility.md": _sdk_compatibility, "maintainability.md": _maintainability}


def _stand_in_review(repo: Path, body: str) -> dict[str, Any]:
    """The completion metadata a specialist worker would write, decided only from the Card body (its trusted target
    stamp and its brief), the base branch and checked-in files."""
    from factonio.orchestrator.specialists import BRIEF_HEADING
    from factonio.verification.panel_parts.stamps import parse_specialist_stamp

    target = re.search(r"- Local branch target: `[^`]+` \(base=`([^`]+)`, head=`([0-9a-f]{40})`\)", body)
    assert target is not None, "the Card names no local target"
    base, head = target.groups()
    assert f"diff refs/heads/{base}...{head}" in body, "the Card carries its diff command"
    brief = body.split(f"\n{BRIEF_HEADING}\n", 1)[1][:-1]
    rule = next(RULES[f] for f in RULES if (EXAMPLES / f).read_text(encoding="utf-8") == brief)
    changed = [p for p in _git(repo, "diff", "-z", "--name-only", f"{base}...{head}").split("\0") if p]
    verdict, reason, findings = rule(repo, base, head, changed)
    return {"verdict": verdict, "reviewer_id": parse_specialist_stamp(body)["reviewer_id"], "head_sha": head,
            "reason": reason, "findings": findings}


class TestSpecialistExampleWalkthrough(unittest.TestCase):
    """The four documented cases, end to end, over disposable evidence only."""

    def setUp(self) -> None:
        from factonio.foundation import git_cli
        from factonio.foundation.git_cli import GIT_LOCATION_ENV_VARS
        from factonio.repos import add_repo

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        home = stack.enter_context(isolated_hermes_home(stores=True))
        stack.enter_context(mock.patch.dict("os.environ", {
            "GIT_AUTHOR_NAME": "Walkthrough", "GIT_AUTHOR_EMAIL": "walkthrough@example.com",
            "GIT_COMMITTER_NAME": "Walkthrough", "GIT_COMMITTER_EMAIL": "walkthrough@example.com",
            "GIT_CONFIG_NOSYSTEM": "1"}))
        for name in GIT_LOCATION_ENV_VARS:  # also isolates Factonio's own git calls; the patch above restores them
            os.environ.pop(name, None)
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.repos: dict[str, Path] = {}
        for name, files in self.fixture["repositories"].items():
            repo = home / "work" / name
            repo.mkdir(parents=True)
            _git(repo, "init", "-q", "-b", "main")
            self._commit(repo, files, "Release 1.0")
            add_repo(f"local/{name}", local_path=str(repo))
            self.repos[name] = repo
            for rid, label, role, brief in POLICY:
                code, res = _cli("specialists", "set", f"local-{name}", rid, "--name", label, "--role", role,
                                 "--brief-file", str(EXAMPLES / brief), "--confirm", "--json")
                self.assertEqual((code, res["changed"]), (0, True), res)
        self.git_calls: list[list[str]] = []

        def offline(argv: list[str], **kw: Any) -> Any:
            self.git_calls.append(list(argv))
            if argv[0] != "git" or NETWORK_GIT & set(argv):
                raise AssertionError(f"walkthrough left the machine: {argv}")
            return subprocess.run(argv, **kw)

        def no_forge(args: list[str], **_kw: Any) -> Any:
            raise AssertionError(f"forge CLI called: {args}")

        stack.enter_context(git_cli.use_runner(offline))
        stack.enter_context(mock.patch("factonio.repos._run_gh", no_forge))

    @staticmethod
    def _commit(repo: Path, files: dict[str, str], message: str) -> str:
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", message)
        return _git(repo, "rev-parse", "HEAD").strip()

    def _case(self, case_id: str) -> dict[str, Any]:
        """Commit the case on its branch, run a full Verify and let each specialist Card complete."""
        from tests._repo_fixtures import _complete, _get_task

        case = next(c for c in self.fixture["cases"] if c["id"] == case_id)
        repo, slug = self.repos[case["repository"]], f"local-{case['repository']}"
        _git(repo, "checkout", "-q", "-b", case["branch"], "main")
        head = self._commit(repo, case["changes"], case["message"])
        _git(repo, "checkout", "-q", "main")
        code, verify = _cli("verify", slug, "--workstream", WORKSTREAM, "--branch", case["branch"],
                            "--head-sha", head, "--json")
        self.assertEqual(code, 0, verify)
        roster = verify["specialists"]["reviewers"]
        self.assertEqual([(r["id"], r["role"], r["status"]) for r in roster],
                         [("sdk-compat", "required", "pending"), ("maintainability", "advisory", "pending")])
        for card in verify["spawned_cards"]:
            _complete(card, "pass")  # the built-in checks pass in every case
        results = {}
        for entry in roster:
            body = _get_task(entry["card_id"]).body
            others = [f for rid, _name, _role, f in POLICY if rid != entry["id"]]
            self.assertFalse([f for f in others if (EXAMPLES / f).read_text(encoding="utf-8") in body])
            results[entry["id"]] = meta = _stand_in_review(repo, body)
            _complete(entry["card_id"], meta["verdict"], **{k: v for k, v in meta.items() if k != "verdict"})
        return {"slug": slug, "branch": case["branch"], "head": head, "verify": verify, "results": results}

    def _status(self, run: dict[str, Any]) -> dict[str, Any]:
        code, res = _cli("specialists", "status", run["slug"], "--branch", run["branch"], "--head-sha", run["head"],
                         "--json")
        self.assertEqual(code, 0, res)
        return res["specialist_review"]

    def _land(self, run: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return _cli("land-change", run["slug"], run["branch"], "--expected-head-sha", run["head"], "--keep-branch",
                    "--workstream", WORKSTREAM, "--json")

    @staticmethod
    def _states(review: dict[str, Any]) -> dict[str, tuple[str, str]]:
        return {r["id"]: (r["role"], r["state"]) for r in review["reviewers"]}

    def test_walkthrough(self) -> None:
        self._advisory_duplication_blocks_nothing()
        self._removed_method_is_rejected_then_countersigned()
        self._docs_only_is_reviewed_by_both()
        self._missing_baseline_is_inconclusive()
        for repo in self.repos.values():
            self.assertEqual(_git(repo, "status", "--porcelain"), "")  # no review wrote to a checkout
        self.assertTrue(self.git_calls)  # every Factonio git call went through the offline runner

    def _advisory_duplication_blocks_nothing(self) -> None:
        run = self._case("advisory-duplication")
        self.assertEqual(run["results"]["maintainability"]["findings"], [
            "acme_sdk/client.py:18 Client.fetch_json repeats acme_sdk/client.py:13 Client.get_json; one shared "
            "request helper would remove the copy"])
        review = self._status(run)
        self.assertEqual((review["state"], self._states(review)),
                         ("pass", {"sdk-compat": ("required", "pass"), "maintainability": ("advisory", "reject")}))
        code, landed = self._land(run)
        self.assertEqual((code, landed["merged"], landed["specialist_review"]["state"]), (0, True, "pass"), landed)

    def _removed_method_is_rejected_then_countersigned(self) -> None:
        from tests._repo_fixtures import _trail_rows

        run = self._case("removed-public-method")
        self.assertEqual(run["results"]["sdk-compat"]["findings"], [
            "acme_sdk/client.py:23 removed public acme_sdk.client.Client.close, listed in api/public-api.txt: "
            "callers of it break"])
        review = self._status(run)
        self.assertEqual((review["state"], review["countersignable"], review["failing_reviewer_ids"]),
                         ("blocked", True, ["sdk-compat"]))
        self.assertEqual(self._states(review)["sdk-compat"], ("required", "reject"))
        code, refused = self._land(run)
        self.assertEqual((code, refused["merged"], refused["check"]), (1, False, "specialist_review"), refused)
        sign = ("countersign", run["slug"], run["branch"], "--expected-head-sha", run["head"],
                "--policy-revision", review["policy_revision"], "--why", "Intentional break: 2.0 drops close()",
                "--confirm", "--json")
        code, wrong = _cli(*sign, "--specialist", "maintainability")  # an advisory reviewer is never failing
        self.assertEqual((code, wrong["ok"]), (1, False), wrong)
        self.assertIn("exactly the failing required reviewers ['sdk-compat']", wrong["error"])
        code, signed = _cli(*sign, "--specialist", "sdk-compat")
        self.assertEqual((code, signed["countersign"]["decision"]), (0, "countersign_specialist"), signed)
        self.assertEqual(self._status(run)["state"], "countersigned")
        code, landed = self._land(run)
        self.assertEqual((code, landed["merged"]), (0, True), landed)
        row = _trail_rows("land_change")[0]["evidence"]
        self.assertEqual((row["specialist_review"]["state"], row["specialist_countersign_decision_id"]),
                         ("countersigned", signed["countersign"]["id"]))

    def _docs_only_is_reviewed_by_both(self) -> None:
        run = self._case("docs-only")
        self.assertEqual(len(run["verify"]["specialist_cards"]), 2)
        self.assertEqual(run["results"]["sdk-compat"]["reason"],
                         "a docs-only diff (README.md) keeps all 3 names of api/public-api.txt on `main`")
        review = self._status(run)
        self.assertEqual((review["state"], self._states(review)),
                         ("pass", {"sdk-compat": ("required", "pass"), "maintainability": ("advisory", "pass")}))
        code, landed = self._land(run)
        self.assertEqual((code, landed["merged"]), (0, True), landed)

    def _missing_baseline_is_inconclusive(self) -> None:
        run = self._case("missing-baseline")
        self.assertIn("has no checked-in `api/public-api.txt`", run["results"]["sdk-compat"]["reason"])
        review = self._status(run)
        self.assertEqual((review["state"], review["countersignable"], self._states(review)),
                         ("blocked", True, {"sdk-compat": ("required", "inconclusive"),
                                            "maintainability": ("advisory", "pass")}))
        code, refused = self._land(run)
        self.assertEqual((code, refused["merged"], refused["check"]), (1, False, "specialist_review"), refused)


def _repo_state(repo: Path) -> tuple[str, str, str, str]:
    """HEAD, every ref, the index bytes' digest and ``status`` of ``repo``: what a stray Git write would change."""
    index = hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest()
    return (_git(repo, "rev-parse", "HEAD"), _git(repo, "for-each-ref"), index,
            _git(repo, "status", "--porcelain", "--untracked-files=all"))


class TestSpecialistExampleGitIsolation(unittest.TestCase):
    """Run from a caller's Git hook, the walkthrough never touches the caller's Repository and restores its env."""

    def test_inherited_git_location_variables_redirect_no_walkthrough_git_call(self) -> None:
        from factonio.foundation.git_cli import GIT_LOCATION_ENV_VARS

        for every in (False, True):  # what a pre-commit hook exports; then every location variable
            with self.subTest(every=every), tempfile.TemporaryDirectory(prefix="specialist-examples-caller-") as tmp:
                caller = Path(tmp) / "caller"  # a disposable sentinel, never the real checkout
                caller.mkdir()
                _git(caller, "init", "-q", "-b", "main")
                (caller / "tracked.txt").write_text("caller\n", encoding="utf-8")
                _git(caller, "add", "-A")
                _git(caller, "-c", "user.name=C", "-c", "user.email=c@example.com", "commit", "-q", "-m", "c")
                before = _repo_state(caller)
                git_dir = caller / ".git"
                env = {"GIT_DIR": str(git_dir), "GIT_INDEX_FILE": str(git_dir / "index")}
                if every:
                    env = {name: str(git_dir) for name in GIT_LOCATION_ENV_VARS} | env | {
                        "GIT_WORK_TREE": str(caller), "GIT_OBJECT_DIRECTORY": str(git_dir / "objects"),
                        "GIT_NAMESPACE": "caller", "GIT_PREFIX": "sub/"}
                with mock.patch.dict(os.environ, env):
                    snapshot = dict(os.environ)
                    result = unittest.TestResult()
                    TestSpecialistExampleWalkthrough("test_walkthrough").run(result)
                    self.assertEqual(dict(os.environ), snapshot)  # the walkthrough restored the caller's env
                self.assertEqual(_repo_state(caller), before)  # HEAD, refs, index and worktree untouched
                self.assertEqual((caller / "tracked.txt").read_text(encoding="utf-8"), "caller\n")
                self.assertEqual((result.testsRun, result.errors, result.failures), (1, [], []))


class TestSpecialistExampleDocs(unittest.TestCase):
    """The example directory, its README and the pipeline and threat-model pages describe what the walkthrough runs."""

    def test_briefs_are_valid_policy_entries_with_the_documented_roles(self) -> None:
        from factonio.config.config.specialists import required_policy_revision, validate_policy

        policy = validate_policy([{"id": rid, "name": name, "role": role, "brief": (EXAMPLES / f).read_text(
            encoding="utf-8"), "model": None} for rid, name, role, f in POLICY])
        self.assertEqual([(r["id"], r["role"]) for r in policy],
                         [("sdk-compat", "required"), ("maintainability", "advisory")])
        self.assertIsNotNone(required_policy_revision(policy))

    def test_readme_lists_every_fixture_case_and_brief(self) -> None:
        readme = (EXAMPLES / "README.md").read_text(encoding="utf-8")
        cases = [c["id"] for c in json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]]
        self.assertEqual(cases, ["advisory-duplication", "removed-public-method", "docs-only", "missing-baseline"])
        self.assertEqual(re.findall(r"^\| `([a-z-]+)` \| [A-Z]", readme, re.M), cases)
        for _rid, _name, _role, brief in POLICY:
            self.assertIn(f"--brief-file docs/examples/specialist-reviewers/{brief}", readme)
        self.assertIn("tests.test_specialist_examples", readme)

    def test_pipeline_and_threat_model_cover_specialist_reviewers(self) -> None:
        docs = PLUGIN_ROOT / "docs"
        pipeline = (docs / "pipeline.md").read_text(encoding="utf-8")
        self.assertIn("## Specialist reviewers", pipeline)
        self.assertIn("](examples/specialist-reviewers/README.md)", pipeline)
        threat = (docs / "THREAT_MODEL.md").read_text(encoding="utf-8")
        for needle in ("**Specialist reviewer briefs and results:**", "under `## Specialist Brief`",
                       "**No proof behind a specialist `pass`.**"):
            self.assertIn(needle, threat)
