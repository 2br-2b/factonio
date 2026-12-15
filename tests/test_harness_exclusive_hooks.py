"""Schema-v3 hook ``exclusive``: strict-boolean, v3-only validation (`harness/schema.py`), solo scheduling under
parallel hooks (`runtime.hook_schedule` / `run_harness_hooks`, real hook timestamps), session-failure stops, and
neutrality to the owner approval digest and gate loosening; the read-only `FACTONIO_CHANGED_FILES_FILE` hand-off
every hook of one run shares (`runtime.write_changed_files_file`); and opt-in ``flake_runs`` sequential flake detection
(`runtime.run_flake_attempts`), its approval binding and its gate loosening."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _git, _make_repo, approval_stub, fake_env_runner, start_approval_stub

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.foundation.ports import EnvRunnerError
from factonio.harness import approval as ha
from factonio.harness import runtime as hr
from factonio.harness.approval import evaluate_approval_match as real_evaluate_approval_match  # before the stub
from factonio.harness import schema as hs
from tests.test_harness_v3_and_migrate import DEVCONTAINER, MISE, _py, _report_hook, _runtime_repo, _v2, _v3


def setUpModule() -> None:
    start_approval_stub()


TIMED_HOOK = """import pathlib, sys, time
logs, me, partner = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
(logs / (me + ".start")).write_text(repr(time.time()))
deadline = time.time() + 10
while partner != "-" and not (logs / (partner + ".start")).exists() and time.time() < deadline:
    time.sleep(0.02)
time.sleep(0.2)
(logs / (me + ".end")).write_text(repr(time.time()))
sys.exit(0 if partner == "-" or (logs / (partner + ".start")).exists() else 1)
"""


def _harness_repo(home: Path) -> tuple[Path, str]:
    """A repository with a committed schema-v3+ harness of hooks ``arch`` / ``props`` and that commit's sha."""
    from factonio.harness import bootstrap_verify_harness

    repo = _make_repo(home)
    res = bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture", "command": "true"},
                                                     {"name": "props", "kind": "property_test", "command": "true"}])
    if not res["written"]:
        raise AssertionError(res)
    return repo, _commit_all(repo, "harness")


def _set_hooks(repo: Path, hooks: list[dict[str, Any]]) -> dict[str, Any]:
    path = repo / ".factonio" / "harness.json"
    manifest = {**json.loads(path.read_text(encoding="utf-8")), "hooks": hooks}
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


class TestExclusiveHooks(unittest.TestCase):
    """Schema-v3 ``exclusive`` hooks run alone under parallel hooks, and are neutral to approval and the gate."""

    _repo = staticmethod(_harness_repo)
    _set_hooks = staticmethod(_set_hooks)

    def test_hook_schedule(self) -> None:
        from factonio.harness.runtime import hook_schedule

        hooks = [{"name": "p"}, {"exclusive": True}, {"exclusive": False}, {"exclusive": True}, {"exclusive": 1}]
        self.assertEqual(hook_schedule(hooks, False), [(0,), (1,), (2,), (3,), (4,)])
        self.assertEqual(hook_schedule(hooks, True), [(1,), (3,), (0, 2, 4)])
        self.assertEqual(hook_schedule(hooks[:2], True), [(1,), (0,)])
        self.assertEqual(hook_schedule([hooks[1], hooks[3]], True), [(0,), (1,)])
        self.assertEqual(hook_schedule([hooks[0], hooks[2]], True), [(0, 1)])
        self.assertEqual((hook_schedule([], True), hook_schedule([], False)), ([], []))

    def test_exclusive_hooks_run_alone_first_while_the_others_still_pool(self) -> None:
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            logs, script = home / "logs", home / "timed.py"
            logs.mkdir()
            script.write_text(TIMED_HOOK, encoding="utf-8")

            def hook(name: str, partner: str, exclusive: bool) -> dict[str, Any]:
                return {"name": name, "kind": "custom", "command": [sys.executable, str(script), str(logs), name,
                                                                     partner], "exclusive": exclusive}

            # `pool-a` / `pool-b` each pass only once the other started: they must still run concurrently.
            hooks = [hook("pool-a", "pool-b", False), hook("solo-1", "-", True), hook("pool-b", "pool-a", False),
                     hook("solo-2", "-", True)]
            self._set_hooks(repo, hooks)
            with mock.patch("os.cpu_count", return_value=8):
                res = run_harness_hooks(repo, parallel_hooks=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual([r["name"] for r in res["results"]], ["pool-a", "solo-1", "pool-b", "solo-2"])
            span = {h["name"]: tuple(float((logs / f"{h['name']}.{e}").read_text()) for e in ("start", "end"))
                    for h in hooks}
            for solo in ("solo-1", "solo-2"):
                for other, (start, end) in span.items():
                    if other != solo:
                        with self.subTest(solo=solo, other=other):
                            self.assertTrue(end <= span[solo][0] or start >= span[solo][1], span)
            self.assertLessEqual(span["solo-1"][1], span["solo-2"][0])
            self.assertLessEqual(span["solo-2"][1], min(span["pool-a"][0], span["pool-b"][0]))

    def test_exclusive_is_neutral_to_the_approval_digest_and_the_gate(self) -> None:
        from factonio.harness import approval as ha
        from factonio.harness import detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo, base = self._repo(home)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            hooks, digest = manifest["hooks"], ha.compute_harness_command_digest(manifest)[0]
            for variant in ({"exclusive": True}, {"exclusive": False}):
                with self.subTest(variant=variant):
                    live = self._set_hooks(repo, [{**hooks[0], **variant}, {**hooks[1], **variant}])
                    self.assertEqual(ha.compute_harness_command_digest(live)[0], digest)
                    gate = detect_harness_gate_loosening(repo, base)
                    self.assertEqual((gate["loosened"], gate["findings"]), (False, []), gate)
            self._set_hooks(repo, [{**hooks[0], "exclusive": True}, hooks[1]])
            exclusive_base = _commit_all(repo, "exclusive arch")
            self._set_hooks(repo, hooks)
            gate = detect_harness_gate_loosening(repo, exclusive_base)
            self.assertEqual((gate["loosened"], gate["findings"]), (False, []), gate)


class TestExclusiveHookSchema(unittest.TestCase):
    """Schema-v3 hook ``exclusive``: a boolean that normalizes away when false, refused outside schema v3."""

    PLAIN = {"name": "plain", "kind": "custom", "command": "x"}

    def test_exclusive_is_a_boolean_kept_only_when_true(self) -> None:
        hooks = [self.PLAIN, {**self.PLAIN, "name": "solo", "exclusive": True},
                 {**self.PLAIN, "name": "off", "exclusive": False}]
        self.assertEqual(hs.validate_manifest(_v3(hooks=hooks)), [])
        plain, solo, off = hs.validate_hooks(hooks)
        self.assertEqual(solo, {"name": "solo", "kind": "custom", "command": "x", "optional": False, "exclusive": True})
        self.assertEqual(json.dumps(off), json.dumps({**plain, "name": "off"}))
        self.assertNotIn("exclusive", plain)
        for bad in (None, 1, 0, "true", "false", [], {}, 1.0):
            with self.subTest(bad=bad):
                errors = hs.validate_manifest(_v3(hooks=[self.PLAIN, {**self.PLAIN, "name": "b", "exclusive": bad}]))
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("hooks[1].exclusive must be a boolean", errors[0])
                with self.assertRaisesRegex(ValueError, r"^hooks\[0\]\.exclusive must be a boolean$"):
                    hs.validate_hooks([{**self.PLAIN, "exclusive": bad}])

    def test_exclusive_is_schema_v3_only(self) -> None:
        hint = f"requires a schema_version 3 harness.json ({hs.MIGRATE_HINT})"
        for value in (True, False):
            with self.subTest(value=value):
                hooks = [self.PLAIN, {**self.PLAIN, "name": "solo", "exclusive": value}]
                self.assertEqual(hs.validate_manifest(_v2(hooks=hooks), allow_legacy_v2=True),
                                 [f"harness.json hooks[1].exclusive {hint}"])
                self.assertEqual(hs.validate_manifest(_v2(hooks=json.dumps(hooks)), allow_legacy_v2=True),
                                 [f"harness.json hooks[1].exclusive {hint}"])
                with self.assertRaises(ValueError):
                    hs.migrate_manifest(_v2(hooks=hooks))
        both = {**_report_hook(), "exclusive": True}
        self.assertEqual(hs.hook_report_version_errors(None, [both]),
                         [f"hooks[0].report {hint}", f"hooks[0].exclusive {hint}"])
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 3}, [both]), [])
        for manifest, errors in ((None, 1), (_v2(), 1), (_v3(), 0)):
            with self.subTest(manifest=manifest):
                info = {"present": True, "hooks": [{**self.PLAIN, "exclusive": True}], "manifest": manifest}
                self.assertEqual(hr.verify_md_hook_errors(info), [f"verify.md hooks[0].exclusive {hint}"] * errors)
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            with self.assertRaisesRegex(ValueError, r"^hooks\[0\]\.exclusive requires a schema_version 3"):
                hr.selected_hooks(repo, [{**self.PLAIN, "exclusive": True}], None, _v2())
            self.assertIs(hr.selected_hooks(repo, [{**self.PLAIN, "exclusive": True}], None, _v3())[0]["exclusive"],
                          True)


class TestExclusiveSessionFailure(unittest.TestCase):
    """A session failure stops every queued hook, exclusive or pooled, from starting."""

    def test_a_session_failure_stops_queued_exclusive_and_pooled_hooks(self) -> None:
        from factonio.harness import run_harness_hooks

        def hook(name: str, exclusive: bool) -> dict[str, Any]:
            return {"name": name, "kind": "architecture", "command": _py("pass"), "exclusive": exclusive}

        real, started = hr._execute_hook, []

        def execute(entry: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
            started.append(entry["name"])
            if entry["name"] == "b":
                raise EnvRunnerError("runner died")
            return real(entry, *args, **kwargs)

        # `b` fails as an exclusive hook (later exclusive and pooled hooks never start) and as a pooled one.
        cases = (([hook("p", False), hook("a", True), hook("b", True), hook("c", True), hook("q", False)],
                  ["a", "b"], ["a"]),
                 ([hook("a", True), hook("b", False), hook("c", False), hook("d", False)], ["a", "b"], ["a"]))
        for hooks, want_started, want_results in cases:
            started.clear()
            with self.subTest(hooks=[h["name"] for h in hooks]), isolated_hermes_home() as home:
                repo = _runtime_repo(home, home / "m", MISE, setup=False)
                with approval_stub(), fake_env_runner(), mock.patch.object(hr, "_execute_hook", execute), \
                        mock.patch.object(hr.os, "cpu_count", return_value=1):  # one worker: a deterministic queue
                    res = run_harness_hooks(repo, hooks=hooks, parallel_hooks=True)
                self.assertEqual(started, want_started)
                self.assertEqual(([r["name"] for r in res["results"]], res["ok"]), (want_results, False))
                self.assertEqual(res["error"], hr.SESSION_FAILED_ERROR.format("runner died"))


PROBE_HOOK = """import json, os, pathlib, stat, sys
path = os.environ.get("FACTONIO_CHANGED_FILES_FILE")
rec = {"path": path}
if path:
    rec.update(mode=stat.S_IMODE(os.stat(path).st_mode), content=pathlib.Path(path).read_bytes().decode("utf-8"),
               writable=os.access(path, os.W_OK))
pathlib.Path(sys.argv[1]).write_text(json.dumps(rec))
"""


class TestChangedFilesHandOff(unittest.TestCase):
    """`FACTONIO_CHANGED_FILES_FILE`: one ``0o400`` newline list of the changed paths shared by every host / mise hook
    of a run with a resolvable ``base_ref``, removed afterwards; unset (full suite) whenever it could be wrong."""

    def _repo(self, home: Path, names: tuple[str, ...] = ("probe",)) -> tuple[Path, Path]:
        from factonio.harness import bootstrap_verify_harness

        repo, logs, script = _make_repo(home), home / "logs", home / "probe.py"
        logs.mkdir()
        script.write_text(PROBE_HOOK, encoding="utf-8")
        self.assertTrue(bootstrap_verify_harness(str(repo), hooks=self._hooks(home, names))["written"])
        path = repo / ".factonio" / "harness.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(manifest["schema_version"], 3)  # regenerable_dirs is v3+
        path.write_text(json.dumps({**manifest, "regenerable_dirs": ["out"]}, indent=2) + "\n", encoding="utf-8")
        _commit_all(repo, "harness")
        return repo, logs

    @staticmethod
    def _hooks(home: Path, names: tuple[str, ...] = ("probe",)) -> list[dict[str, Any]]:
        return [{"name": n, "kind": "custom", "command": [sys.executable, str(home / "probe.py"),
                                                           str(home / "logs" / f"{n}.json")]} for n in names]

    @staticmethod
    def _record(home: Path, name: str = "probe") -> dict[str, Any]:
        rec: dict[str, Any] = json.loads((home / "logs" / f"{name}.json").read_text(encoding="utf-8"))
        return rec

    def _assert_list(self, rec: dict[str, Any], content: str) -> None:
        self.assertTrue(os.path.isabs(rec["path"]), rec)
        self.assertEqual(Path(rec["path"]).name, hr.CHANGED_FILES_FILE_NAME)
        self.assertEqual((rec["mode"], rec["content"]), (0o400, content), rec)
        if os.geteuid() != 0:  # root bypasses the mode bits
            self.assertFalse(rec["writable"], rec)
        self.assertFalse(os.path.lexists(rec["path"]), "the list outlives its run")

    def test_parallel_host_hooks_share_one_read_only_list_removed_after_the_run(self) -> None:
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home() as home:
            repo, _ = self._repo(home, ("a", "b"))
            base = _git(repo, "rev-parse", "HEAD")
            res = run_harness_hooks(repo, base_ref=base)  # base == HEAD, clean tree: an empty list
            self.assertTrue(res["ok"], res)
            self._assert_list(self._record(home, "a"), "")
            (repo / "api" / "server.py").write_text("changed = 1\n", encoding="utf-8")
            _commit_all(repo, "committed change")
            (repo / "svc" / "cli.py").write_text("dirty = 1\n", encoding="utf-8")
            for rel in ("new file.py", "out/gen.txt", ".factonio/notes.txt"):  # untracked regenerable/harness: noise
                (repo / rel).parent.mkdir(exist_ok=True)
                (repo / rel).write_text("x\n", encoding="utf-8")
            with mock.patch("os.cpu_count", return_value=8):
                res = run_harness_hooks(repo, base_ref=base, parallel_hooks=True)
            self.assertTrue(res["ok"], res)
            a, b = self._record(home, "a"), self._record(home, "b")
            self.assertEqual(a, b)
            self._assert_list(a, "api/server.py\nnew file.py\nsvc/cli.py\n")

    def test_the_list_is_unset_without_a_trustworthy_base(self) -> None:
        from factonio.harness import run_harness_hooks

        def changed(paths: list[str], fail: bool) -> Any:
            def fake(*args: Any, failed: list[str], **kwargs: Any) -> list[str]:
                failed.extend(["git status"] if fail else [])
                return paths
            return fake

        unsafe = [["ok.py", "a\nb.py"], ["a\rb.py"], ["a\x00b.py"], ["\udcff.py"]]
        cases = [("no base_ref", None, None), ("unresolvable base_ref", "refs/heads/missing", None),
                 ("failed git probe", "HEAD", changed(["ok.py"], True)),
                 *((f"unsafe {p!r}", "HEAD", changed(p, False)) for p in unsafe)]
        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            for label, base_ref, fake in cases:
                with self.subTest(label), mock.patch.dict(os.environ, {hr.CHANGED_FILES_FILE_ENV: "/ambient"}), \
                        mock.patch.object(hr, "changed_files", fake or hr.changed_files):
                    res = run_harness_hooks(repo, base_ref=base_ref)
                    self.assertTrue(res["ok"], res)
                    self.assertEqual(self._record(home), {"path": None})

    def test_mise_sessions_receive_the_list_and_devcontainer_sessions_never_do(self) -> None:
        from factonio.harness import run_harness_hooks

        for runtime, handed in ((MISE, True), (DEVCONTAINER, False)):
            with self.subTest(runner=runtime["runner"]), isolated_hermes_home() as home:
                (home / "logs").mkdir()
                (home / "probe.py").write_text(PROBE_HOOK, encoding="utf-8")
                repo = _runtime_repo(home, home / "m", runtime, setup=False)
                with approval_stub(), fake_env_runner(runtime["runner"]) as rec:
                    res = run_harness_hooks(repo, hooks=self._hooks(home), base_ref="HEAD")
                self.assertTrue(res["ok"], res)
                (env,) = [e for c, _, e in rec["runs"] if c == self._hooks(home)[0]["command"]]
                self.assertEqual(env.get("FACTONIO_BASE_REF"), "HEAD")
                if handed:
                    self.assertEqual(env[hr.CHANGED_FILES_FILE_ENV], self._record(home)["path"])
                    self._assert_list(self._record(home), "")
                else:
                    self.assertNotIn(hr.CHANGED_FILES_FILE_ENV, env)
                    self.assertEqual(self._record(home), {"path": None})


FLAKY_HOOK = """import pathlib, sys
state, steps = pathlib.Path(sys.argv[1]), sys.argv[2].split(",")
n = int(state.read_text()) if state.exists() else 0
state.write_text(str(n + 1))
step = steps[n]
if len(sys.argv) > 3:
    failures, errors = (int(x) for x in step.split(":"))
    cases = ["<testcase name='ok'/>"] + [f"<testcase name='f{i}'><failure message='f{i}'/></testcase>"
                                         for i in range(failures)] + [
        f"<testcase name='e{i}'><error message='e{i}'/></testcase>" for i in range(errors)]
    out = pathlib.Path(sys.argv[3])
    out.parent.mkdir(exist_ok=True)
    out.write_text("<testsuite>" + "".join(cases) + "</testsuite>")
    sys.exit(1 if failures or errors else 0)
sys.exit(0 if step == "P" else 1)
"""
JUNIT_REL = "out/junit.xml"


class TestFlakeRuns(unittest.TestCase):
    """Opt-in ``flake_runs``: sequential attempts stopped at the first divergent outcome, bound into the owner
    approval digest and protected against gate loosening."""

    _repo = staticmethod(_harness_repo)
    _set = staticmethod(_set_hooks)

    @staticmethod
    def _hook(home: Path, steps: str, n: int | None = None, junit: bool = False) -> dict[str, Any]:
        script, state = home / "flaky.py", home / f"state-{len(list(home.glob('state-*')))}"
        script.write_text(FLAKY_HOOK, encoding="utf-8")
        state.write_text("0")
        command = [sys.executable, str(script), str(state), steps, *([JUNIT_REL] if junit else [])]
        hook: dict[str, Any] = {"name": "props", "kind": "property_test", "command": command}
        if junit:
            hook["report"] = {"parser": "junit", "path": JUNIT_REL}
        return {**hook, "flake_runs": n} if n is not None else hook

    def _run(self, repo: Path, hook: dict[str, Any]) -> dict[str, Any]:
        from factonio.harness import run_harness_hooks

        res = run_harness_hooks(repo, hooks=[hook])
        (entry,) = res["results"]
        self.assertEqual(res["ok"], entry["ok"])
        return dict(entry)

    def test_attempts_stop_at_the_first_divergent_outcome(self) -> None:
        cases = (("P,P,P", 3, 3, False, True), ("P,P,P,P,P", 5, 5, False, True), ("F,F", 2, 2, False, False),
                 ("F,F,F,F,F", 5, 5, False, False), ("P,F,P,P,P", 5, 2, True, False), ("F,P,P", 3, 2, True, False),
                 ("P,P,P,F,P", 5, 4, True, False))
        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            for steps, n, executed, flaky, ok in cases:
                with self.subTest(steps=steps, n=n):
                    entry = self._run(repo, self._hook(home, steps, n))
                    flake = entry["flake_runs"]
                    self.assertEqual((flake["requested"], flake["executed"], flake["flaky"], entry["ok"]),
                                     (n, executed, flaky, ok), entry)
                    codes = [0 if s == "P" else 1 for s in steps.split(",")[:executed]]
                    self.assertEqual(flake["outcomes"], [
                        {"attempt": i + 1, "ok": c == 0, "exit_code": c, "failures": None, "errors": None}
                        for i, c in enumerate(codes)])
                    self.assertEqual(entry["exit_code"], codes[-1])
                    self.assertNotIn("flaky", entry)

    def test_hooks_without_flake_runs_run_once_and_are_unchanged(self) -> None:
        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            hook = self._hook(home, "F,P")
            entry = self._run(repo, hook)
            self.assertEqual((entry["ok"], entry["exit_code"]), (False, 1))
            self.assertEqual(sorted(entry), sorted(["name", "kind", "optional", "command", "exit_code", "ok",
                                                    "timed_out", "duration_s", "stdout", "stderr", "stdout_sha256",
                                                    "stderr_sha256", "timeout_s", "host"]))
            self.assertEqual(Path(hook["command"][2]).read_text(), "1")

    def test_report_hooks_consume_the_report_per_attempt_and_compare_counts(self) -> None:
        cases = (("0:0,0:0,0:0", 3, 3, False, True, [(0, 0)] * 3), ("1:0,1:0", 2, 2, False, False, [(1, 0)] * 2),
                 ("1:0,2:0,2:0", 3, 2, True, False, [(1, 0), (2, 0)]),
                 ("0:1,0:2", 2, 2, True, False, [(0, 1), (0, 2)]),
                 ("0:0,0:1,0:0", 3, 2, True, False, [(0, 0), (0, 1)]))
        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            for steps, n, executed, flaky, ok, counts in cases:
                with self.subTest(steps=steps):
                    entry = self._run(repo, self._hook(home, steps, n, junit=True))
                    flake = entry["flake_runs"]
                    self.assertEqual((flake["executed"], flake["flaky"], entry["ok"]), (executed, flaky, ok), entry)
                    self.assertEqual([(o["failures"], o["errors"]) for o in flake["outcomes"]], counts)
                    self.assertEqual(entry["report"]["metrics"]["failures"], counts[-1][0])
                    self.assertFalse((repo / JUNIT_REL).exists())
            # A stale report blocks every attempt before its command runs: a consistent failure, not a flake.
            (repo / JUNIT_REL).write_text("<testsuite><testcase name='ok'/></testsuite>")
            hook = self._hook(home, "0:0,0:0", 2, junit=True)
            entry = self._run(repo, hook)
            self.assertEqual((entry["ok"], entry["report"]["error_code"], entry["flake_runs"]["executed"],
                              entry["flake_runs"]["flaky"]), (False, "stale", 2, False))
            self.assertEqual(Path(hook["command"][2]).read_text(), "0")

    def test_flake_compares_every_failing_test_beyond_the_findings_cap(self) -> None:
        head = [f"<testcase classname='suite' name='t{i:02d}'><failure message='boom'/></testcase>" for i in range(20)]

        def xml(*cases: str) -> str:
            return "<testsuite>" + "".join(cases) + "</testsuite>"

        tail_a, tail_b = (f"<testcase classname='suite' name='tail_{x}'><failure message='boom'/></testcase>"
                          for x in "AB")
        same, reordered = xml(*head, tail_a), xml(tail_a, *reversed(head))
        cases = (((same, xml(*head, tail_b), same), 2, True), ((same, reordered, same), 3, False),
                 ((same, same, same), 3, False))
        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            script = home / "replay.py"
            script.write_text("import pathlib, shutil, sys\nstate = pathlib.Path(sys.argv[1])\n"
                              "n = int(state.read_text())\nstate.write_text(str(n + 1))\n"
                              "pathlib.Path(sys.argv[2]).parent.mkdir(exist_ok=True)\n"
                              "shutil.copyfile(sys.argv[3 + n], sys.argv[2])\n", encoding="utf-8")
            for i, (xmls, executed, flaky) in enumerate(cases):
                with self.subTest(i=i):
                    state, files = home / f"replay-{i}", [home / f"replay-{i}-{n}.xml" for n in range(3)]
                    state.write_text("0")
                    for path, text in zip(files, xmls, strict=True):
                        path.write_text(text, encoding="utf-8")
                    entry = self._run(repo, {
                        "name": "props", "kind": "property_test", "flake_runs": 3,
                        "command": [sys.executable, str(script), str(state), JUNIT_REL, *map(str, files)],
                        "report": {"parser": "junit", "path": JUNIT_REL, "thresholds": {"max_failures": 21}}})
                    flake = entry["flake_runs"]
                    self.assertEqual((flake["executed"], flake["flaky"], entry["ok"]), (executed, flaky, not flaky))
                    self.assertEqual((entry["report"]["finding_count"], len(entry["report"]["findings"])), (21, 20))
                    self.assertNotIn("findings_digest", entry["report"])

    def test_attempt_outcome_signature(self) -> None:
        report = {"ok": False, "metrics": {"failures": 2, "errors": 0},
                  "findings": [{"message": "b"}, {"message": "a"}, "junk"]}
        self.assertEqual(hr.attempt_outcome({"ok": False}, report), (False, 2, 0, ("a", "b")))
        self.assertEqual(hr.attempt_outcome({"ok": False}, report, "d" * 64),
                         (False, 2, 0, (f"findings_digest:{'d' * 64}",)))
        self.assertEqual(hr.attempt_outcome({"ok": True}, None), (True, None, None, ()))
        self.assertEqual(hr.attempt_outcome({"ok": True}, {"ok": False, "metrics": None, "findings": None}),
                         (False, None, None, ()))
        self.assertEqual(hr.attempt_outcome({"ok": 1}, None)[0], False)

    def test_flake_runs_binds_the_approval_digest_and_cannot_be_dropped(self) -> None:
        base = hs.migrate_manifest(_v2(hooks=[{"name": "props", "kind": "property_test", "command": " pytest "},
                                              {"name": "arch", "kind": "architecture", "command": "true"}]))
        digest, commands = ha.compute_harness_command_digest(base)
        self.assertNotIn("hook_flake_runs", commands)
        self.assertEqual(digest, hashlib.sha256(json.dumps(
            {"schema_version": ha.APPROVAL_SCHEMA_VERSION, **commands}, sort_keys=True, separators=(",", ":"),
            ensure_ascii=True).encode("ascii")).hexdigest())
        flaky = {**base, "hooks": [{**base["hooks"][0], "flake_runs": 3}, base["hooks"][1]]}
        flaky_digest, flaky_commands = ha.compute_harness_command_digest(flaky)
        self.assertEqual(flaky_commands["hook_flake_runs"], [{"hook": "props", "command": "pytest", "flake_runs": 3}])
        self.assertEqual({k: v for k, v in flaky_commands.items() if k != "hook_flake_runs"}, commands)
        self.assertNotEqual(flaky_digest, digest)
        edited = ha.compute_harness_command_digest({**flaky, "hooks": [{**flaky["hooks"][0], "flake_runs": 4},
                                                                       base["hooks"][1]]})[0]
        self.assertNotIn(edited, (digest, flaky_digest))
        self.assertIn({"hook": "props", "command": "pytest", "flake_runs": 3}, ha.flatten_commands(flaky_commands))
        record = {"digest": flaky_digest, "commands": flaky_commands}
        live = hs.validate_hooks(flaky["hooks"])

        def match(hooks: list[dict[str, Any]]) -> tuple[bool, Any]:
            return real_evaluate_approval_match(flaky_digest, record, hooks=hooks,
                                                required_commands=ha.required_commands(hooks=hooks))

        self.assertEqual(match(live), (True, None))
        dropped = [{k: v for k, v in live[0].items() if k != "flake_runs"}, live[1]]
        renamed = [{**dropped[0], "name": "copy"}]
        for hooks in (dropped, renamed):
            self.assertEqual(ha.omitted_flake_hooks(flaky_commands, hooks), [hooks[0]["name"]])
            self.assertEqual(real_evaluate_approval_match(flaky_digest, record, hooks=hooks), (
                False, f"hook(s) {hooks[0]['name']!r} omit the `flake_runs` their approved form declares"))
        self.assertEqual(match([{**live[0], "flake_runs": 2}, live[1]]),
                         (False, "1 command(s) to run are not in the approved command set"))
        self.assertEqual(ha.omitted_flake_hooks(commands, dropped), [])
        self.assertEqual(ha.omitted_flake_hooks(flaky_commands, None), [])
        self.assertEqual(ha.omitted_flake_hooks(flaky_commands, [live[1]]), [])

    def test_verify_md_only_flake_runs_is_parsed_then_refused_before_running(self) -> None:
        from factonio.harness import check_harness, run_harness_hooks
        from factonio.harness.markdown import render_verify_md

        hint = f"requires a schema_version 3 harness.json ({hs.MIGRATE_HINT})"
        with isolated_hermes_home() as home:
            repo, _ = self._repo(home)
            hook = self._hook(home, "P,P,P", 3)
            manifest = self._set(repo, [{"name": "arch", "kind": "architecture", "command": "true"}, hook])
            rendered = render_verify_md(manifest)
            self.assertIn("[flake_runs: `3`]", rendered)
            (repo / ".factonio" / "harness.json").unlink()
            for raw, parsed in (("3", 3), ("not-an-int", "not-an-int"), ("3.0", 3.0), ("", "")):
                with self.subTest(raw=raw):
                    (repo / ".factonio" / "verify.md").write_text(
                        rendered.replace("[flake_runs: `3`]", f"[flake_runs: `{raw}`]"), encoding="utf-8")
                    info = hr.discover_harness(repo)
                    self.assertIsNone(info["manifest"])
                    self.assertEqual(info["hooks"][1]["flake_runs"], parsed)
                    errors = hr.verify_md_hook_errors(info)
                    self.assertEqual(errors[0], f"verify.md hooks[1].flake_runs {hint}")
                    self.assertEqual(len(errors), 1 if raw == "3" else 2, errors)
                    if raw != "3":
                        self.assertIn("hooks[1] (props).flake_runs must be an integer from 2 to 5", errors[1])
                    res = check_harness(str(repo))
                    self.assertFalse(res["ok"])
                    self.assertIn(errors[0], res["errors"])
                    with self.assertRaisesRegex(ValueError, r"^hooks\[1\]\.flake_runs requires a schema_version 3"):
                        run_harness_hooks(repo)
                    self.assertEqual(Path(hook["command"][2]).read_text(), "0")

    def test_removing_or_lowering_flake_runs_is_gate_loosening(self) -> None:
        from factonio.harness import detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo, plain_base = self._repo(home)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            arch, props = manifest["hooks"]
            for n in (2, 5):  # adding `flake_runs` tightens the gate
                self._set(repo, [arch, {**props, "flake_runs": n}])
                gate = detect_harness_gate_loosening(repo, plain_base)
                self.assertEqual((gate["loosened"], gate["findings"]), (False, []), gate)
            self._set(repo, [arch, {**props, "flake_runs": 3}])
            base = _commit_all(repo, "flake runs")
            short = base[:12]
            cases = ((4, []), (5, []), (3, []), (2, ["lowers `flake_runs` from 3 to 2"]),
                     (None, ["removes its committed `flake_runs` (3)"]))
            for n, reasons in cases:
                with self.subTest(n=n):
                    self._set(repo, [arch, props if n is None else {**props, "flake_runs": n}])
                    gate = detect_harness_gate_loosening(repo, base)
                    self.assertEqual(gate["findings"], [f"Gate loosening: hook 'props' {why} (vs {short})"
                                                        for why in reasons], gate)
                    self.assertEqual((gate["loosened"], gate["loosened_hook_commands"]),
                                     (bool(reasons), ["props"] if reasons else []))


if __name__ == "__main__":
    unittest.main()
