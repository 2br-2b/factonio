"""Real `hermes factonio` CLI subprocesses on the owner-only surfaces (`harness approve`, `cache prune`,
`specialists set|remove`, `pause`, `resume`).

The worker-context refusal controls always run, Kanban workers included (the worker-ancestor ones need Linux
`/proc`). The owner-context flows (register ->
approve -> setup -> check -> cache status / prune) run only outside a Kanban worker, since `in_worker_context()`
refuses them by design; ``FACTONIO_REQUIRE_OWNER_CLI_TESTS=1`` (set in CI) turns that skip into a failure.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Iterator

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _make_repo

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.config.config import in_worker_context  # noqa: E402
from factonio.harness import bootstrap_verify_harness  # noqa: E402

CLI = (sys.executable, "-m", "hermes_cli.main", "factonio")
CLI_TIMEOUT = 300
# The setup step: fills the `node_modules` dep_cache tree from deps.lock and writes into the shared tool cache.
INSTALL = """import os
os.makedirs("node_modules/pkg", exist_ok=True)
open("node_modules/pkg/index.js", "w").write(open("deps.lock").read())
os.makedirs(os.environ["FIXTURE_CACHE_DIR"], exist_ok=True)
open(os.path.join(os.environ["FIXTURE_CACHE_DIR"], "blob"), "w").write("x" * 100)
"""
# Holds a shared flock on argv[1] until stdin closes (a live run using a cache root).
HOLD_LOCK = """import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_SH)
print("locked", flush=True)
sys.stdin.read()
"""
# Runs argv (JSON) with env (JSON) and exits with its code: an ancestor whose own environment marks a worker.
RELAY = "import json, subprocess, sys; sys.exit(subprocess.run(json.loads(sys.argv[1]), env=json.loads(sys.argv[2])).returncode)"
OWNER_ONLY_SKIP = ("owner-context CLI e2e runs outside Kanban worker context (enforced in CI via "
                   "FACTONIO_REQUIRE_OWNER_CLI_TESTS=1)")


def _tree(top: Path) -> dict[str, tuple[int, int, int]]:
    """Every path below ``top`` (never followed) with its mode, size and mtime: any write changes it."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(top):
        for name in [*dirnames, *filenames]:
            st = os.lstat(os.path.join(dirpath, name))
            out[os.path.relpath(os.path.join(dirpath, name), top)] = (st.st_mode, st.st_size, st.st_mtime_ns)
    return out


class _Hermes:
    """A disposable HERMES_HOME with the plugin enabled, plus a registered throwaway git fixture repo whose
    committed v3 harness has one no-op hook, a `dep_cache` setup step and a ``FIXTURE_CACHE_DIR`` tool cache."""

    def __init__(self, home: Path, fixtures: Path) -> None:
        self.home = home
        (home / "plugins").mkdir()
        (home / "plugins" / "factonio").symlink_to(PLUGIN_ROOT)
        (home / "config.yaml").write_text("plugins:\n  enabled: [factonio]\nsecurity:\n  allow_lazy_installs: false\n",
                                         encoding="utf-8")
        self.data = home / "plugin-data" / "factonio"
        self.repo = repo = _make_repo(fixtures)
        assert bootstrap_verify_harness(str(repo), hooks=[
            {"name": "arch", "kind": "architecture", "command": "true"}])["written"]
        path = repo / ".factonio" / "harness.json"
        argv = [sys.executable, "install.py"]
        manifest = {**json.loads(path.read_text(encoding="utf-8")), "setup_steps": [{"cwd": ".", "argv": argv}],
                    "regenerable_dirs": ["node_modules"],
                    "dep_cache": {"trees": [{"installer": argv, "dir": "node_modules", "lockfiles": ["deps.lock"]}]},
                    "cache_env": {"FIXTURE_CACHE_DIR": "{cache_dir}/fixture"}}
        path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (repo / "install.py").write_text(INSTALL, encoding="utf-8")
        (repo / "deps.lock").write_text("v1", encoding="utf-8")
        (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        _commit_all(repo, "harness")
        code, res = self.run("add", "--local", "--path", str(repo))
        assert code == 0 and res["ok"], res
        self.slug = res["repo"]["slug"]

    def env(self, **extra: str) -> dict[str, str]:
        """The test environment without any ``HERMES_*`` variable (no worker marker), pointed at this home."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
        return {**env, "HERMES_HOME": str(self.home), "HERMES_KANBAN_DB": str(self.home / "kanban.db"),
                "HERMES_DISABLE_LAZY_INSTALLS": "1", "PYTHONDONTWRITEBYTECODE": "1", **extra}

    def run(self, *argv: str, **extra: str) -> tuple[int, Any]:
        """``hermes factonio <argv> --json`` in a real subprocess: ``(exit code, parsed stdout)``."""
        proc = subprocess.run([*CLI, *argv, "--json"], env=self.env(**extra), capture_output=True, text=True,
                              timeout=CLI_TIMEOUT, check=False)
        try:
            return proc.returncode, json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise AssertionError(f"{argv}: exit {proc.returncode}, non-JSON stdout {proc.stdout[-2000:]!r}, "
                                 f"stderr {proc.stderr[-2000:]!r}") from None

    def via_worker_ancestor(self, *argv: str) -> tuple[int, Any]:
        """``hermes factonio <argv> --json`` with no ``HERMES_KANBAN_TASK`` / ``HERMES_PROFILE`` and this disposable
        ``HERMES_HOME``, spawned by a parent process whose own environment carries ``HERMES_KANBAN_TASK``."""
        child = self.env()
        self.assert_no_worker_marker(child)
        proc = subprocess.run([sys.executable, "-c", RELAY, json.dumps([*CLI, *argv, "--json"]), json.dumps(child)],
                              env={**child, "HERMES_KANBAN_TASK": "t_probe"}, capture_output=True, text=True,
                              timeout=CLI_TIMEOUT, check=False)
        return proc.returncode, json.loads(proc.stdout)

    @staticmethod
    def assert_no_worker_marker(env: dict[str, str]) -> None:
        assert not {"HERMES_KANBAN_TASK", "HERMES_PROFILE"} & set(env), env

    def approvals(self) -> dict[str, Any]:
        path = self.data / "harness_approvals.json"
        return json.loads(path.read_text(encoding="utf-8"))["approvals"] if path.exists() else {}


def _remove_home(home: Path) -> None:
    """Remove ``home`` (read-only snapshot directories included), retrying while a detached Hermes helper process
    that outlives its CLI call still writes below it."""
    for _ in range(40):
        for dirpath, _dirs, _files in os.walk(home):
            with contextlib.suppress(OSError):  # a helper may remove it meanwhile
                os.chmod(dirpath, stat.S_IRWXU, follow_symlinks=False)
        try:
            shutil.rmtree(home)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.25)
    shutil.rmtree(home)


@contextlib.contextmanager
def _hermes() -> Iterator[_Hermes]:
    """The subprocesses' HERMES_HOME lives outside `isolated_hermes_home` (which holds the fixture repo) so its
    cleanup can wait for detached Hermes helpers; both are removed unconditionally."""
    with isolated_hermes_home() as fixtures:
        home = Path(tempfile.mkdtemp(prefix="factonio-owner-cli-"))
        try:
            yield _Hermes(home, fixtures)
        finally:
            _remove_home(home)


@contextlib.contextmanager
def _lock_holder(path: Path) -> Iterator[None]:
    """A live child subprocess holding a shared flock on ``path`` until the block exits."""
    with subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            assert proc.stdout.readline().strip() == "locked"
            yield
        finally:
            proc.stdin.close()
            proc.wait(timeout=30)


class TestWorkerContextRefusal(unittest.TestCase):
    """Always runs: the owner-only CLI commands fail closed in a worker context and change nothing."""

    def _assert_refused(self, h: _Hermes, run: Any, name: str) -> None:
        before = (_tree(h.data), _tree(h.repo), h.approvals())
        for argv in (("harness", "approve", h.slug), ("cache", "prune", "--deps", "--orphans", "--work",
                                                       "--tool-caches"), ("pause", "acme-ws"), ("resume", "acme-ws")):
            code, res = run(*argv)
            self.assertEqual((code, res["ok"]), (1, False), (name, argv, res))
            self.assertIn("owner-only", res["error"], (name, argv))
        self.assertEqual((_tree(h.data), _tree(h.repo), h.approvals()), before, name)

    def test_a_worker_marker_refuses_approve_and_prune_with_zero_mutations(self) -> None:
        with _hermes() as h:
            orphan = h.data / "caches" / "0123456789abcdef"
            orphan.mkdir(parents=True)
            (orphan / "blob").write_text("keep", encoding="utf-8")
            self._assert_refused(h, lambda *argv: h.run(*argv, HERMES_KANBAN_TASK="t_probe"), "env marker")
            self.assertEqual(h.approvals(), {})
            self.assertTrue((orphan / "blob").is_file())

    @unittest.skipUnless(os.path.isdir("/proc"), "ancestor-environ check requires Linux /proc")
    def test_a_worker_ancestor_refuses_approve_and_prune_with_zero_mutations(self) -> None:
        with _hermes() as h:
            self._assert_refused(h, h.via_worker_ancestor, "ancestor marker")
            self.assertEqual(h.approvals(), {})

    @unittest.skipUnless(os.path.isdir("/proc"), "ancestor-environ check requires Linux /proc")
    def test_a_cleared_env_with_a_disposable_home_still_reads_as_worker_context_under_a_worker_ancestor(self) -> None:
        probe = "from factonio.config.config import in_worker_context; print(in_worker_context())"
        with _hermes() as h:
            child = {**h.env(), "PYTHONPATH": os.pathsep.join(filter(None, [
                str(PLUGIN_ROOT / "src"), os.environ.get("PYTHONPATH")]))}
            h.assert_no_worker_marker(child)
            proc = subprocess.run([sys.executable, "-c", RELAY, json.dumps([sys.executable, "-c", probe]),
                                   json.dumps(child)], env={**child, "HERMES_KANBAN_TASK": "t_probe"},
                                  capture_output=True, text=True, timeout=CLI_TIMEOUT, check=True)
            self.assertEqual(proc.stdout.strip(), "True")

    def test_a_worker_marker_refuses_a_specialist_countersign_and_its_revoke_with_zero_mutations(self) -> None:
        with _hermes() as h:
            before = (_tree(h.data), _tree(h.repo))
            sign = ("countersign", h.slug, "feat/x", "--expected-head-sha", "a" * 40, "--specialist", "sdk",
                    "--policy-revision", "b" * 64, "--why", "accept", "--confirm")
            for argv in (sign, ("countersign", h.slug, "feat/x", "--revoke", "d_0123456789ab", "--why", "no",
                                "--confirm")):
                code, res = h.run(*argv, HERMES_KANBAN_TASK="t_probe")
                self.assertEqual((code, res["ok"]), (1, False), (argv, res))
                self.assertIn("owner-only", res["error"], argv)
            self.assertEqual((_tree(h.data), _tree(h.repo)), before)
            self.assertFalse((h.data / "trail.db").exists())

    def test_a_worker_marker_or_ancestor_refuses_specialist_policy_writes_with_zero_mutations(self) -> None:
        with _hermes() as h:
            before = (_tree(h.data), _tree(h.repo))
            writes = (("specialists", "set", h.slug, "sdk", "--name", "SDK", "--role", "required", "--brief", "B",
                       "--confirm"), ("specialists", "remove", h.slug, "sdk", "--confirm"))
            runners: list[tuple[str, Any]] = [("env marker", lambda *argv: h.run(*argv, HERMES_KANBAN_TASK="t_probe"))]
            if os.path.isdir("/proc"):  # without /proc there is no ancestry to probe (see the skips above)
                runners.append(("ancestor marker", h.via_worker_ancestor))
            for name, run in runners:
                for argv in writes:
                    code, res = run(*argv)
                    self.assertEqual((code, res["ok"]), (1, False), (name, argv, res))
                    self.assertIn("owner-only", res["error"], (name, argv))
            self.assertEqual((_tree(h.data), _tree(h.repo)), before)
            self.assertFalse((h.data / "trail.db").exists())

    def test_a_worker_marker_or_ancestor_refuses_done_with_zero_mutations(self) -> None:
        with _hermes() as h:
            before = _tree(h.data)
            runners: list[tuple[str, Any]] = [("env marker", lambda *argv: h.run(*argv, HERMES_KANBAN_TASK="t_probe"))]
            if os.path.isdir("/proc"):
                runners.append(("ancestor marker", h.via_worker_ancestor))
            for name, run in runners:
                code, res = run("done", "acme-svc-ws", "--why", "scope complete")
                self.assertEqual((code, res["ok"]), (1, False), (name, res))
                self.assertIn("owner-only", res["error"], name)
            self.assertEqual(_tree(h.data), before)
            self.assertFalse((h.data / "trail.db").exists())

    def test_ci_never_skips_the_owner_context_flows(self) -> None:
        ci = (PLUGIN_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('FACTONIO_REQUIRE_OWNER_CLI_TESTS: "1"', ci)


class TestOwnerContextCli(unittest.TestCase):
    """Outside a Kanban worker only: the real owner flows end to end in a disposable HERMES_HOME."""

    def setUp(self) -> None:
        if in_worker_context():
            if os.environ.get("FACTONIO_REQUIRE_OWNER_CLI_TESTS") == "1":
                self.fail("FACTONIO_REQUIRE_OWNER_CLI_TESTS=1 requires running outside Kanban worker context")
            self.skipTest(OWNER_ONLY_SKIP)

    def _checkout_state(self, repo: Path) -> tuple[str, str]:
        def git(*argv: str) -> str:
            return subprocess.run(["git", *argv], cwd=repo, capture_output=True, text=True, check=True).stdout
        return git("rev-parse", "HEAD"), git("status", "--porcelain=v1", "-z", "--untracked-files=all")

    def test_done_marks_a_between_units_workstream_done_once(self) -> None:
        from factonio import trail
        from factonio.trail.store import bootstrap_store
        from hermes_cli.kanban_db_connect import connect_closing

        with _hermes() as h:
            with connect_closing(db_path=h.home / "kanban.db") as conn:
                conn.execute("INSERT INTO tasks (id, title, body, assignee, status, tenant, skills, created_at) VALUES "
                             "('t_a', '[build] A', '', 'factonio', 'done', 'acme-svc-ws', '[\"factonio:build\"]', 100)")
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
                             "VALUES ('t_a', 'factonio', 'completed', 100, 101, 'completed', ?)",
                             (json.dumps({"pr_number": 5, "repo": "acme/svc"}),))
                conn.commit()
            db = h.data / "trail.db"
            bootstrap_store(db)  # the Trail this Workstream's start created; Workstream writers never create it
            trail.log_decision("land_change", workstream="acme-svc-ws", repo_slug="acme/svc", phase="merge",
                               evidence={"change_id": 5}, result="merged", db_path=db)
            code, res = h.run("done", "acme-svc-ws", "--why", "No more units planned")
            self.assertEqual((code, res["ok"], res["done"], res["already_done"]), (0, True, True, False), res)
            code, again = h.run("done", "acme-svc-ws")
            self.assertEqual((code, again["already_done"], again["decision_id"]), (0, True, res["decision_id"]), again)
            rows = trail.query_decisions(workstream="acme-svc-ws", db_path=db)
            done = [r for r in rows if r["decision"] == "close_workstream"]
            self.assertEqual([(r["id"], r["actor"], r["why"]) for r in done],
                             [(res["decision_id"], "cli", "No more units planned")])
            code, missing = h.run("done", "acme-svc-none")
            self.assertEqual((code, missing["ok"], missing["not_found"]), (1, False, True), missing)

    def test_specialist_policy_set_list_and_remove(self) -> None:
        with _hermes() as h:
            code, res = h.run("specialists", "set", h.slug, "sdk", "--name", "SDK", "--role", "required", "--brief",
                              "Flag removed public methods.", "--confirm")
            self.assertEqual((code, res["ok"], res["changed"]), (0, True, True), res)
            revision = res["required_policy_revision"]
            code, listed = h.run("specialists", "list", h.slug)
            self.assertEqual((code, listed["specialist_policy"]["required_policy_revision"]), (0, revision), listed)
            code, res = h.run("specialists", "remove", h.slug, "sdk", "--expected-policy-digest",
                              listed["specialist_policy"]["policy_digest"], "--confirm")
            self.assertEqual((code, res["old_required_policy_revision"], res["required_policy_revision"]),
                             (0, revision, None), res)
            code, listed = h.run("specialists", "list", h.slug)
            self.assertEqual((code, listed["specialist_policy"]["reviewers"]), (0, []))

    def test_approve_setup_check_and_lock_safe_prune(self) -> None:
        with _hermes() as h:
            code, res = h.run("harness", "check", h.slug, "--run-hooks")
            self.assertEqual(code, 1, res)  # unapproved: no hook runs
            self.assertFalse(res["ok"])

            code, res = h.run("harness", "approve", h.slug)
            self.assertEqual((code, res["ok"], res["approved"]), (0, True, True), res)
            self.assertEqual(h.approvals()[res["approval_key"]]["digest"], res["approved_digest"])

            code, setup = h.run("harness", "setup", str(h.repo))
            self.assertEqual((code, setup["ok"], setup["setup"]["status"]), (0, True, "pass"), setup)
            sealed = setup["setup"]["dep_cache"]
            # Sealed on a reflink filesystem (btrfs / XFS / APFS); run uncached elsewhere (e.g. the CI ext4 runner).
            self.assertIn((sealed["status"], sealed["reason"]), [("miss_sealed", None), ("bypassed", "cow_unsupported")])

            # The regenerable tree goes, so the check's setup is served from the sealed snapshot when there is one.
            shutil.rmtree(h.repo / "node_modules")
            state = self._checkout_state(h.repo)
            code, check = h.run("harness", "check", h.slug, "--run-doctor", "--run-hooks")
            self.assertEqual((code, check["ok"]), (0, True), check)
            self.assertIn("storage", check)
            self.assertEqual((check["hook_results"]["ran"], check["hook_results"]["passed"]), (1, 1))
            self.assertEqual(self._checkout_state(h.repo), state)
            served = check["setup"]["dep_cache"]
            if sealed["status"] == "miss_sealed":
                self.assertEqual((served["status"], served["hydrated"]), ("hit", 1), served)
            else:
                self.assertEqual(served, sealed)
            self.assertEqual((h.repo / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8"), "v1")

            data_before = _tree(h.data)
            code, status = h.run("cache", "status", h.slug)
            self.assertEqual((code, status["ok"]), (0, True), status)
            self.assertEqual(_tree(h.data), data_before)  # read-only
            (repo_status,) = status["repos"]
            root = h.data / "caches" / repo_status["cache_root"]["id"]
            blob = root / "fixture" / "blob"
            self.assertTrue(blob.is_file())
            self.assertIn("fixture", [e["name"] for e in repo_status["cache_env"]])

            with _lock_holder(root / ".inuse.lock"):
                code, busy = h.run("cache", "prune", h.slug, "--tool-caches")
            self.assertEqual((code, busy["ok"], busy["removed"]), (0, True, []), busy)
            self.assertIn(("tool_caches", "fixture"), [(b["kind"], b["name"]) for b in busy["busy"]])
            self.assertTrue(blob.is_file())

            code, pruned = h.run("cache", "prune", h.slug, "--tool-caches", "--orphans", "--work", "--deps")
            self.assertEqual((code, pruned["ok"], pruned["busy"], pruned["errors"]), (0, True, [], []), pruned)
            removed = {(r["kind"], r["name"]) for r in pruned["removed"]}
            self.assertIn(("tool_caches", "fixture"), removed)
            self.assertFalse(blob.exists())
            snapshots = [n for n in os.listdir(root / "deps") if len(n) == 64] if (root / "deps").is_dir() else []
            self.assertEqual(snapshots, [])
            self.assertEqual(sealed["status"] == "miss_sealed", any(kind == "deps" for kind, _ in removed))


    def test_pause_holds_and_resume_releases_once_across_processes(self) -> None:
        with _hermes() as h:
            seed = ("from hermes_cli import kanban_db as kb\n"
                    "from hermes_cli.kanban_db_connect import connect_closing\n"
                    "from factonio import trail\n"  # as `start` does: create the Trail, its entry precedes the Card
                    "from factonio.trail.store import bootstrap_store\n"
                    "bootstrap_store()\n"
                    "trail.log_decision('start_workstream', workstream='acme-ws', phase='build', result='spawned')\n"
                    "with connect_closing() as c:\n"
                    "    print(kb.create_task(c, title='[build] q', assignee='factonio', tenant='acme-ws',"
                    " skills=['factonio:build']))\n")
            card = subprocess.run([sys.executable, "-c", seed], env=h.env(), capture_output=True, text=True,
                                  timeout=CLI_TIMEOUT, check=True).stdout.strip()
            code, paused = h.run("pause", "acme-ws", "--why", "owner check")
            self.assertEqual((code, paused["paused"], paused["held"]), (0, True, [card]), paused)
            code, again = h.run("pause", "acme-ws")
            self.assertEqual((code, again["already_paused"], again["decision_id"]), (0, True, paused["decision_id"]))
            code, status = h.run("status", "--workstream", "acme-ws")
            self.assertEqual((code, status["paused"], status["pause"]["held"]), (0, True, [card]), status)
            code, resumed = h.run("resume", "acme-ws")
            self.assertEqual((code, resumed["paused"], resumed["already_resumed"]), (0, False, False), resumed)
            code, repeat = h.run("resume", "acme-ws")
            self.assertEqual((code, repeat["already_resumed"], repeat["decision_id"]),
                             (0, True, resumed["decision_id"]))
            code, status = h.run("status", "--workstream", "acme-ws")
            self.assertEqual((code, status["paused"]), (0, False), status)


if __name__ == "__main__":
    unittest.main()
