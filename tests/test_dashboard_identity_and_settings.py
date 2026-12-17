"""Dashboard package identity (no split `config`/`trail` locks), `_kanban_db()` resolution, and
atomic, lock-serialized `config.save_settings()` writes."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX-only lock semantics
    fcntl = None  # type: ignore[assignment]


def _load_plugin_api(name: str):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@contextlib.contextmanager
def _isolated_factonio_modules() -> Iterator[None]:
    """Hide every loaded copy of this checkout, restoring the originals (and dropping new copies) after."""
    import factonio  # noqa: F401 - make sure the canonical copy exists before snapshotting

    saved = dict(sys.modules)
    root = PLUGIN_ROOT.resolve()

    def _is_ours(mod: object) -> bool:
        paths = list(getattr(mod, "__path__", None) or [])
        file = getattr(mod, "__file__", None)
        if file:
            paths.append(str(Path(file).parent))
        for p in paths:
            try:
                resolved = Path(p).resolve()
            except (OSError, TypeError, ValueError):
                continue
            if resolved == root or root in resolved.parents:
                return True
        return False

    for key in [k for k, m in sys.modules.items() if m is not None and (k == "factonio" or _is_ours(m))]:
        sys.modules.pop(key, None)
    try:
        yield
    finally:
        for key in [k for k in sys.modules if k not in saved]:
            sys.modules.pop(key, None)
        sys.modules.update(saved)


class TestDashboardPackageIdentity(unittest.TestCase):
    def test_reuses_canonical_factonio_package_and_its_locks(self):
        import factonio.config.config as config
        import factonio.trail as trail

        mod = _load_plugin_api("factonio_test_identity_api")
        self.assertEqual(mod._PKG_NAME, "factonio")
        self.assertIs(mod._config, config)
        self.assertIs(mod._trail, trail)
        self.assertIs(mod._config._REPOS_STORE_THREAD_LOCK, config._REPOS_STORE_THREAD_LOCK)
        self.assertIs(mod._config._REPOS_STORE_LOCK_STATE, config._REPOS_STORE_LOCK_STATE)
        self.assertIs(mod._config._SETTINGS_THREAD_LOCK, config._SETTINGS_THREAD_LOCK)
        self.assertIs(mod._trail._INIT_LOCK, trail._INIT_LOCK)
        self.assertIs(mod._repos.inspect_pr_gate, sys.modules["factonio.repos"].inspect_pr_gate)
        self.assertNotIn("factonio_dashboard_pkg", sys.modules)

        again = _load_plugin_api("factonio_test_identity_api_again")
        self.assertIs(again._config, config)

    def test_binds_factonio_when_absent(self):
        with _isolated_factonio_modules():
            self.assertNotIn("factonio", sys.modules)
            mod = _load_plugin_api("factonio_test_identity_absent")
            self.assertEqual(mod._PKG_NAME, "factonio")
            pkg = sys.modules["factonio"]
            self.assertEqual([Path(p).resolve() for p in pkg.__path__], [(PLUGIN_ROOT / "src" / "factonio").resolve()])
            self.assertIs(sys.modules["factonio.config.config"], mod._config)
            self.assertIs(sys.modules["factonio.trail"], mod._trail)
            self.assertTrue(callable(getattr(pkg, "register", None)), "the bound package is fully initialized")

    def test_reuses_host_loaded_copy_of_this_checkout(self):
        """Hermes loads plugins as `hermes_plugins.<slug>` (package at `<slug>.src.factonio`); the dashboard must share it."""
        with _isolated_factonio_modules():
            parent = types.ModuleType("factonio_test_host_ns")
            parent.__path__ = []  # type: ignore[attr-defined]
            sys.modules["factonio_test_host_ns"] = parent
            name = "factonio_test_host_ns.factonio"
            spec = importlib.util.spec_from_file_location(
                name, PLUGIN_ROOT / "__init__.py", submodule_search_locations=[str(PLUGIN_ROOT)]
            )
            assert spec is not None and spec.loader is not None
            host = importlib.util.module_from_spec(spec)
            sys.modules[name] = host
            spec.loader.exec_module(host)

            mod = _load_plugin_api("factonio_test_identity_host")
            self.assertEqual(mod._PKG_NAME, f"{name}.src.factonio")
            self.assertIs(mod._config, sys.modules[f"{name}.src.factonio.config.config"])
            self.assertIs(mod._trail._INIT_LOCK, sys.modules[f"{name}.src.factonio.trail"]._INIT_LOCK)
            self.assertNotIn("factonio", sys.modules)

    def test_path_keyed_fallback_only_for_a_different_checkout(self):
        with _isolated_factonio_modules(), tempfile.TemporaryDirectory() as other:
            foreign = types.ModuleType("factonio")
            foreign.__path__ = [other]  # type: ignore[attr-defined]
            sys.modules["factonio"] = foreign

            first = _load_plugin_api("factonio_test_identity_foreign_a")
            second = _load_plugin_api("factonio_test_identity_foreign_b")
            self.assertTrue(first._PKG_NAME.startswith("factonio_checkout_"), first._PKG_NAME)
            self.assertEqual(first._PKG_NAME, second._PKG_NAME, "the fallback name is deterministic")
            self.assertIs(first._config, second._config)
            self.assertIs(sys.modules["factonio"], foreign, "a foreign checkout is never replaced")

    def test_unresolvable_package_spec_fails_closed_with_import_error(self):
        mod = _load_plugin_api("factonio_test_identity_unbindable")
        name = "factonio_test_unbindable_pkg"
        no_loader = importlib.util.spec_from_loader(name, loader=None)
        for spec in (None, no_loader):
            with self.subTest(spec=spec), \
                    mock.patch("importlib.util.spec_from_file_location", return_value=spec):
                with self.assertRaisesRegex(ImportError, "Could not load Factonio package"):
                    mod._bind_package(name)
                self.assertEqual([k for k in sys.modules if k == name or k.startswith(name + ".")], [])

    def test_unresolvable_package_spec_fails_closed_under_python_optimize(self):
        child = (
            "import importlib.util, sys\n"
            "from unittest import mock\n"
            "assert False, 'asserts must be stripped under -O'\n"
            f"spec = importlib.util.spec_from_file_location('api_o', {str(PLUGIN_ROOT / 'dashboard' / 'plugin_api.py')!r})\n"
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
            "with mock.patch('importlib.util.spec_from_file_location', return_value=None):\n"
            "    try:\n"
            "        mod._bind_package('factonio_o_pkg')\n"
            "    except ImportError:\n"
            "        sys.exit(0 if 'factonio_o_pkg' not in sys.modules else 3)\n"
            "sys.exit(2)\n"
        )
        with isolated_hermes_home():
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
            proc = subprocess.run([sys.executable, "-O", "-c", child], env=env, capture_output=True, text=True,
                                  timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_cold_sidebar_read_imports_no_hermes_kanban_or_profile_module(self):
        """Loading the router imports the Hermes modules every sidebar read resolves, so the first (concurrent)
        requests of a fresh process never import them under the interpreter's import lock."""
        child = (
            "import importlib.util, json, sys\n"
            "from fastapi import FastAPI\nfrom fastapi.testclient import TestClient\n"
            f"spec = importlib.util.spec_from_file_location('api_cold', {str(PLUGIN_ROOT / 'dashboard' / 'plugin_api.py')!r})\n"
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
            "app = FastAPI(); app.include_router(mod.router, prefix='/api'); client = TestClient(app)\n"
            "before = set(sys.modules)\n"
            "codes = [client.get('/api' + p).status_code for p in ('/status', '/v2/workstreams?scope=global', "
            "'/v2/inbox?scope=global')]\n"
            "print(json.dumps({'codes': codes, 'imported': sorted(set(sys.modules) - before)}))\n"
        )
        with isolated_hermes_home():
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
            proc = subprocess.run([sys.executable, "-c", child], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(out["codes"], [200, 200, 200])
        late = [m for m in out["imported"] if m.startswith(("hermes_cli.kanban_db", "hermes_cli.profiles"))]
        self.assertEqual(late, [])


class TestDashboardKanbanDb(unittest.TestCase):
    def test_kanban_db_matches_store_resolver_and_honors_env(self):
        from factonio.foundation import store_kanban

        with isolated_hermes_home() as home:
            mod = _load_plugin_api("factonio_test_kanban_db_api")
            pinned = home / "boards" / "pinned.db"
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_DB": str(pinned)}):
                self.assertEqual(mod._kanban_db(), pinned)
                self.assertEqual(mod._kanban_db(), store_kanban.resolve_kanban_db_path())

    def test_kanban_db_uses_root_home_inside_a_profile(self):
        from factonio.foundation import store_kanban

        with isolated_hermes_home() as home:
            profile = home / "profiles" / "factonio"
            profile.mkdir(parents=True)
            mod = _load_plugin_api("factonio_test_kanban_db_profile")
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(profile)}):
                os.environ.pop("HERMES_KANBAN_DB", None)
                with mock.patch("hermes_cli.kanban_db.kanban_db_path", side_effect=RuntimeError("no hermes")):
                    self.assertEqual(mod._kanban_db(), home / "kanban.db")
                self.assertEqual(mod._kanban_db(), store_kanban.resolve_kanban_db_path())


class TestAtomicSaveSettings(unittest.TestCase):
    def _settings(self, path: Path) -> dict:
        import hermes_yaml as yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data["plugins"]["entries"]["factonio"]["settings"]

    def test_concurrent_writers_lose_no_updates(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            cfg = home / "config.yaml"
            cfg.write_text("model: keep-me\n", encoding="utf-8")
            errors: list[BaseException] = []
            barrier = threading.Barrier(8)

            def writer(i: int) -> None:
                try:
                    barrier.wait()
                    for j in range(5):
                        save_settings({f"k{i}_{j}": j})
                except BaseException as exc:  # surfaced below
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(errors, [])
            settings = self._settings(cfg)
            for i in range(8):
                for j in range(5):
                    self.assertEqual(settings.get(f"k{i}_{j}"), j)
            import hermes_yaml as yaml

            self.assertEqual(yaml.safe_load(cfg.read_text(encoding="utf-8"))["model"], "keep-me")
            self.assertEqual(sorted(p.name for p in home.glob(".config.*.tmp")), [])
            self.assertTrue((home / "config.yaml.lock").is_file())

    @unittest.skipIf(fcntl is None, "POSIX flock required")
    def test_waits_for_lockfile_held_by_another_writer(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            cfg = home / "config.yaml"
            save_settings({"seed": 1})
            before = cfg.read_bytes()
            fd = os.open(str(home / "config.yaml.lock"), os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                done = threading.Event()
                worker = threading.Thread(target=lambda: (save_settings({"blocked": True}), done.set()))
                worker.start()
                self.assertFalse(done.wait(0.5), "save_settings must wait for the lockfile holder")
                self.assertEqual(cfg.read_bytes(), before)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            worker.join(10)
            self.assertTrue(done.is_set())
            self.assertIs(self._settings(cfg)["blocked"], True)

    def test_failed_replace_keeps_original_and_cleans_temp(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            cfg = home / "config.yaml"
            save_settings({"seed": 1})
            os.chmod(cfg, 0o640)
            before = cfg.read_bytes()
            with mock.patch("factonio.config.config.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    save_settings({"seed": 2})
            self.assertEqual(cfg.read_bytes(), before)
            self.assertEqual(list(home.glob(".config.*.tmp")), [])
            save_settings({"seed": 3})
            self.assertEqual(self._settings(cfg)["seed"], 3)
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o640, "an existing file keeps its permissions")

    def test_explicit_and_symlinked_targets_lock_beside_the_real_file(self):
        from factonio.config.config import save_settings, settings_lock

        with isolated_hermes_home() as home:
            explicit = home / "custom" / "settings.yaml"
            save_settings({"a": 1}, config_path=explicit)
            self.assertEqual(self._settings(explicit)["a"], 1)
            self.assertTrue((home / "custom" / "settings.yaml.lock").is_file())

            real = home / "real" / "config.yaml"
            real.parent.mkdir()
            real.write_text("{}\n", encoding="utf-8")
            (home / "config.yaml").symlink_to(real)
            save_settings({"b": 2})
            self.assertTrue((home / "config.yaml").is_symlink(), "the symlink itself is preserved")
            self.assertEqual(self._settings(real)["b"], 2)
            self.assertTrue((home / "real" / "config.yaml.lock").is_file())

            with settings_lock(), settings_lock():  # re-entrant in one thread
                save_settings({"c": 3})
            self.assertEqual(self._settings(real)["c"], 3)


_SETTINGS_CHILD = """
import sys
from pathlib import Path
from factonio.config.config import save_settings, settings_lock

outer, inner, key = sys.argv[1:4]
if outer == "-":
    save_settings({key: True}, config_path=Path(inner))
else:
    with settings_lock(Path(outer)):
        save_settings({key: True}, config_path=Path(inner))
"""


class TestSettingsLockCanonicalPath(unittest.TestCase):
    """Every spelling of one config file shares one lock: nested holders never self-deadlock."""

    def _layout(self, home: Path) -> tuple[Path, Path]:
        work = home / "work"
        (work / "sub").mkdir(parents=True)
        (work / "config.yaml").write_text("{}\n", encoding="utf-8")
        alias = home / "alias"
        alias.symlink_to(work, target_is_directory=True)
        return work, alias

    def _child(self, work: Path, *args: str) -> subprocess.Popen:
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
        return subprocess.Popen(
            [sys.executable, "-c", _SETTINGS_CHILD, *args], cwd=work, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def _settings(self, path: Path) -> dict:
        import hermes_yaml as yaml

        return yaml.safe_load(path.read_text(encoding="utf-8"))["plugins"]["entries"]["factonio"]["settings"]

    def test_nested_lock_and_save_across_equivalent_spellings_complete(self):
        with isolated_hermes_home() as home:
            work, alias = self._layout(home)
            cfg = work / "config.yaml"
            cases = {
                "relative_vs_absolute": ("config.yaml", str(cfg)),
                "absolute_vs_relative": (str(cfg), "config.yaml"),
                "lexical_alias": ("./config.yaml", "sub/../config.yaml"),
                "symlinked_parent": (str(alias / "config.yaml"), str(cfg)),
                "symlinked_parent_relative": ("config.yaml", str(alias / "sub" / ".." / "config.yaml")),
            }
            for key, (outer, inner) in cases.items():
                with self.subTest(key):
                    proc = self._child(work, outer, inner, key)
                    try:
                        _, err = proc.communicate(timeout=20)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                        self.fail(f"{key}: nested settings_lock + save_settings deadlocked")
                    self.assertEqual(proc.returncode, 0, err)
                    self.assertIs(self._settings(cfg)[key], True)
            self.assertEqual(sorted(p.name for p in work.glob("*.lock")), ["config.yaml.lock"])
            self.assertEqual(list(alias.glob("sub/*.lock")), [])

    @unittest.skipIf(fcntl is None, "POSIX flock required")
    def test_other_process_still_waits_on_an_aliased_lock(self):
        from factonio.config.config import settings_lock

        with isolated_hermes_home() as home:
            work, alias = self._layout(home)
            cfg = work / "config.yaml"
            with settings_lock(alias / "sub" / ".." / "config.yaml"):
                proc = self._child(work, "-", "config.yaml", "late")
                try:
                    with self.assertRaises(subprocess.TimeoutExpired, msg="the other process must wait"):
                        proc.wait(timeout=1.0)
                    self.assertEqual(cfg.read_text(encoding="utf-8"), "{}\n")
                except BaseException:
                    proc.kill()
                    proc.communicate()
                    raise
            _, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, err)
            self.assertIs(self._settings(cfg)["late"], True)


class TestFailClosedRegistryRigorAndLocks(unittest.TestCase):
    """A corrupt `config.yaml` never downgrades rigor, a corrupt `repos.json` is never read as (or replaced by) an
    empty registry, and both lockfiles are owner-only and never opened through a symlink."""

    def test_corrupt_config_yaml_fails_rigor_resolution_closed(self):
        from factonio.config.config import resolve_rigor, save_settings

        with isolated_hermes_home() as home:
            self.assertEqual(resolve_rigor(), "standard")
            save_settings({"default_rigor": "high"})
            self.assertEqual(resolve_rigor(), "high")
            (home / "config.yaml").write_text(": : bad yaml [", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "refusing to fall back to 'standard'"):
                resolve_rigor()
            self.assertEqual(resolve_rigor(override="high"), "high")

    def test_corrupt_repos_json_raises_and_is_never_wiped(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from factonio.config.config import list_repos
        from dashboard import plugin_api
        from factonio.repos import add_repo

        with isolated_hermes_home(fresh=True) as home:
            store = home / "plugin-data" / "factonio" / "repos.json"
            store.parent.mkdir(parents=True)
            (home / "dev" / "sample" / ".git").mkdir(parents=True)
            app = FastAPI()
            app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
            client = TestClient(app)
            for corrupt in ("{not json", "[]", "\xff"):
                store.write_bytes(corrupt.encode("latin-1"))
                with self.subTest(corrupt=corrupt):
                    with self.assertRaisesRegex(ValueError, "repository registry repos.json"):
                        list_repos()
                    with self.assertRaises(ValueError):
                        add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False,
                                 inspect_remote=False)
                    self.assertEqual(store.read_bytes(), corrupt.encode("latin-1"))
                    for route in ("/status", "/repos", "/repos/acme-app", "/models?repo=acme-app"):
                        res = client.get(f"/api/plugins/factonio{route}")
                        self.assertEqual(res.status_code, 503, (route, res.text))
                        self.assertNotIn(str(home), res.text)
                    self.assertEqual(client.get("/api/plugins/factonio/models").status_code, 200)
            with mock.patch("factonio.setup.profile_setup._cmd_check", return_value={"name": "x", "ok": True, "detail": ""}):
                res = client.get("/api/plugins/factonio/doctor")
            self.assertEqual(res.status_code, 200, res.text)
            self.assertTrue(any("repository registry repos.json" in w for w in res.json()["warnings"]), res.text)

    def test_lockfiles_are_owner_only_and_never_follow_a_symlink(self):
        from factonio.config.config import repos_store_lock, settings_lock

        with isolated_hermes_home() as home:
            with repos_store_lock(), settings_lock():
                pass
            locks = (home / "plugin-data" / "factonio" / "repos.json.lock", home / "config.yaml.lock")
            for lock in locks:
                self.assertEqual(lock.stat().st_mode & 0o777, 0o600, lock)
                lock.unlink()
                lock.symlink_to(home / f"{lock.name}.target")
            for acquire in (repos_store_lock, settings_lock):
                with self.subTest(acquire.__name__), self.assertRaises(OSError):
                    with acquire():
                        pass
            self.assertFalse(any((home / f"{lock.name}.target").exists() for lock in locks))


class TestHarnessApprovalRoutes(unittest.TestCase):
    """`GET /repos/{slug}/harness/approval` (read-only) and confirmation-gated `POST /repos/{slug}/harness/approve`."""

    def test_status_approve_toctou_revoke_and_validation(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio.harness import bootstrap_verify_harness
        from factonio.repos import add_repo
        from tests._harness_fixtures import _commit_all, _make_repo

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture", "command": "true"}])
            _commit_all(repo, "harness")
            add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False)
            app = FastAPI()
            app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
            client = TestClient(app)
            base = "/api/plugins/factonio/repos/acme-svc/harness"
            store = home / "plugin-data" / "factonio" / "harness_approvals.json"
            status = client.get(f"{base}/approval").json()
            self.assertEqual((status["approved"], status["approval_key"], status["commands"]["hooks"]),
                             (False, "repo:acme-svc", ["true"]))
            self.assertNotIn("repo_path", status)
            live = status["live_digest"]
            bad_bodies = ({"expected_digest": live}, {"confirmed": "true", "expected_digest": live},
                          {"confirmed": True}, {"confirmed": True, "expected_digest": live, "revoke": True},
                          {"confirmed": True, "revoke": "yes"}, {"confirmed": True, "actor": "human", "revoke": True},
                          {"confirmed": True, "expected_digest": "nothex"})
            for body in bad_bodies:
                with self.subTest(body=body):
                    self.assertEqual(client.post(f"{base}/approve", json=body).status_code, 422)
            stale = client.post(f"{base}/approve", json={"confirmed": True, "expected_digest": "b" * 64})
            self.assertEqual((stale.status_code, stale.json()["detail"]["refused"], store.exists()), (409, True, False))
            ok = client.post(f"{base}/approve", json={"confirmed": True, "expected_digest": live}).json()
            self.assertEqual((ok["approved"], ok["actor"], ok["digest"], ok["approved_digest"]),
                             (True, "human", live, live))
            self.assertTrue(client.get(f"{base}/approval").json()["approved"])
            revoked = client.post(f"{base}/approve", json={"confirmed": True, "revoke": True}).json()
            self.assertEqual((revoked["revoked"], revoked["approved_digest"]), (True, None))
            self.assertFalse(client.get(f"{base}/approval").json()["approved"])
            before = store.read_bytes()
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                for body in ({"confirmed": True, "expected_digest": live}, {"confirmed": True, "revoke": True}):
                    with self.subTest(worker_body=body):
                        denied = client.post(f"{base}/approve", json=body)
                        self.assertEqual(denied.status_code, 403)
                        self.assertIn("owner-only", denied.json()["detail"])
                with mock.patch.object(plugin_api._config, "is_worker_profile", return_value=False):
                    domain = client.post(f"{base}/approve", json={"confirmed": True, "expected_digest": live})
                self.assertEqual(domain.status_code, 403)  # the domain refusal maps to 403 too
            self.assertEqual(store.read_bytes(), before)
            missing = "/api/plugins/factonio/repos/nope/harness"
            self.assertEqual(client.get(f"{missing}/approval").status_code, 404)
            self.assertEqual(client.post(f"{missing}/approve", json={"confirmed": True, "revoke": True}).status_code,
                             404)


class TestLandChangeRoute(unittest.TestCase):
    """Confirmation-gated owner `POST /land-change` (actor human): strict validation and 404 / 409 / 502 / 200."""

    def test_validation_status_codes_and_end_to_end_merge(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from factonio import trail
        from dashboard import plugin_api
        from factonio.repos import add_repo
        from tests._repo_fixtures import HEAD_SHA, FakeGh, _pr

        with isolated_hermes_home(stores=True) as home:
            (home / "dev" / "sample" / ".git").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            (home / "dev" / "sample" / ".git").rmdir()  # no readable checkout: the pinned formal_spec gate is skipped
            app = FastAPI()
            app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
            post = TestClient(app).post
            url = "/api/plugins/factonio/land-change"
            good = {"confirmed": True, "repo": "acme/sample", "change_id": 12, "expected_head_sha": HEAD_SHA.upper()}
            gh = FakeGh(_pr())
            with mock.patch("factonio.repos._run_gh", gh):
                for bad in ({**good, "confirmed": "true"}, {k: v for k, v in good.items() if k != "confirmed"},
                            {**good, "actor": "orchestrator"}, {**good, "change_id": "12"}, {**good, "change_id": True},
                            {**good, "expected_head_sha": "abc123"}, {**good, "method": "octopus"},
                            {**good, "delete_branch": "no"}, {**good, "repo": "a\x00b"}, ["not", "an", "object"]):
                    with self.subTest(bad=bad):
                        self.assertEqual(post(url, json=bad).status_code, 422)
                self.assertEqual(post(url, json={**good, "repo": "nope/missing"}).status_code, 404)
                no_sha = {k: v for k, v in good.items() if k != "expected_head_sha"}
                self.assertEqual(post(url, json={**no_sha, "repo": "nope/missing"}).status_code, 404)
                self.assertEqual(post(url, json=no_sha).status_code, 422)
                self.assertEqual(post(url, json={**good, "expected_head_sha": "  "}).status_code, 422)
                self.assertEqual(gh.calls, [])
                drift = post(url, json={**good, "expected_head_sha": "b" * 40})
                self.assertEqual((drift.status_code, drift.json()["detail"]["refused"]), (409, True))
            with mock.patch("factonio.repos._run_gh", FakeGh(_pr(), merge_rc=1)):
                self.assertEqual(post(url, json=good).status_code, 502)
            merged_view = {"state": "MERGED", "mergedAt": "2026-12-01T12:00:00Z", "baseRefName": "main"}
            gh = FakeGh(_pr(), readback=merged_view)
            with mock.patch("factonio.repos._run_gh", gh):
                res = post(url, json={**good, "method": "rebase", "delete_branch": False})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertTrue(res.json()["merged"])
            merge_call = next(c for c in gh.calls if c[:2] == ["pr", "merge"])
            self.assertIn("--rebase", merge_call)
            self.assertNotIn("--delete-branch", merge_call)
            rows = [r for r in trail.query_decisions(limit=20) if r["decision"] == "land_change"]
            self.assertEqual(rows[0]["actor"], "human")
            self.assertEqual(rows[0]["evidence"]["expected_head_sha"], HEAD_SHA)

    def test_local_forge_refusal_is_409_and_gh_failure_is_502(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio.repos import add_repo
        from tests._harness_fixtures import _make_repo
        from tests._repo_fixtures import HEAD_SHA, FakeGh, _pr

        with isolated_hermes_home(stores=True) as home:
            gh = FakeGh(_pr())
            with mock.patch("factonio.repos._run_gh", gh):
                slug = add_repo(local_only=True, local_path=str(_make_repo(home, "solo")))["repo"]["slug"]
                (home / "dev" / "sample" / ".git").mkdir(parents=True)
                add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
                post = TestClient(FastAPI(routes=plugin_api.router.routes)).post
                local = post("/land-change", json={"confirmed": True, "repo": slug, "change_id": "feat/missing",
                                                "expected_head_sha": HEAD_SHA})
            self.assertEqual(local.status_code, 409, local.text)
            self.assertIs(local.json()["detail"]["refused"], True)  # a missing local branch is refused, no gh call
            self.assertEqual(gh.calls, [])
            down = subprocess.CompletedProcess([], 1, "", "gh: connection refused")
            with mock.patch("factonio.repos._run_gh", return_value=down):
                failed = post("/land-change", json={"confirmed": True, "repo": "acme/sample", "change_id": 3,
                                                 "expected_head_sha": HEAD_SHA})
            self.assertEqual(failed.status_code, 502, failed.text)
            self.assertNotIn("refused", failed.json()["detail"])
            board = Path(os.environ["HERMES_KANBAN_DB"])
            board.unlink()  # owner store-loss rule: refused before any forge call, the store is never re-created
            with mock.patch("factonio.repos._run_gh", FakeGh(_pr())) as lost_gh:
                lost = post("/land-change", json={"confirmed": True, "repo": "acme/sample", "change_id": 12,
                                                  "expected_head_sha": HEAD_SHA})
            self.assertEqual((lost.status_code, lost.json()["detail"]["check"]), (409, "verify_state"), lost.text)
            self.assertIn("kanban.db is missing", lost.json()["detail"]["error"])
            self.assertEqual((lost_gh.calls, board.exists()), ([], False))


class TestCountersignRoute(unittest.TestCase):
    """Owner `POST /countersign` (actor human): 403 first, strict 422s, 404 / 409 / 502 / 503, 201 / 200."""

    def test_status_codes_and_owner_only_write(self):
        import sqlite3

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio import trail
        from factonio.repos import add_repo
        from factonio.repos import countersign as cs
        from tests.test_countersign import _FakeForge
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _spawn_row, _verify_card

        sha = "a" * 40
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_KANBAN_TASK", None)
            (home / "dev" / "sample").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            code, behavior = _verify_card("code"), _verify_card("behavior")
            _complete(code, "pass")
            _complete(behavior, "inconclusive")
            _spawn_row(verify_code_task_id=code, verify_behavior_task_id=behavior, head_sha=sha)
            post = TestClient(FastAPI(routes=plugin_api.router.routes)).post
            good = {"confirmed": True, "repo": "acme/sample", "change_id": 21, "expected_head_sha": sha,
                    "verify_card_ids": [behavior], "why": "owner accepts the inconclusive Behavior Check"}

            def rows() -> list[dict]:
                return [r for r in trail.query_decisions(limit=50) if r["decision"] == "countersign_rejection"]

            forge = _FakeForge()
            with mock.patch.object(cs, "repo_forge", forge):
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                    self.assertEqual(post("/countersign", json=["not", "an", "object"]).status_code, 403)
                for bad in ([1], {**good, "actor": "human"}, {**good, "confirmed": "true"}, {**good, "extra": 1},
                            {k: v for k, v in good.items() if k != "confirmed"}, {**good, "change_id": "21"},
                            {**good, "expected_head_sha": "abc"}, {**good, "verify_card_ids": "t_1"},
                            {**good, "verify_card_ids": []}, {**good, "verify_card_ids": ["a b"]},
                            {**good, "panel_id": 7}, {**good, "why": "   "}, {**good, "why": "x" * 4001},
                            {**good, "revoke": "d_1"}, {**good, "workstream": "../x"},
                            {**good, "idempotency_key": "has space"}):
                    with self.subTest(bad=bad):
                        self.assertEqual(post("/countersign", json=bad).status_code, 422)
                self.assertEqual(post("/countersign", json={**good, "repo": "nope/missing"}).status_code, 404)
                self.assertEqual(forge.calls, 0)
                conflict = post("/countersign", json={**good, "verify_card_ids": [code]})
                self.assertEqual(conflict.status_code, 409, conflict.text)
                detail = conflict.json()["detail"]
                self.assertEqual({k: detail[k] for k in ("ok", "code", "expected")},
                                 {"ok": False, "code": "conflict",
                                  "expected": {"verify_card_ids": [behavior], "panel_id": None}})
                self.assertTrue(detail["error"].strip())
                self.assertEqual(detail["message"], detail["error"])
                with mock.patch.object(cs, "repo_forge", _FakeForge(error=True)):
                    self.assertEqual(post("/countersign", json=good).status_code, 502)
                with mock.patch.object(cs, "log_decision_once", side_effect=sqlite3.OperationalError("ro")):
                    self.assertEqual(post("/countersign", json=good).status_code, 503)
                self.assertEqual(rows(), [])
                created = post("/countersign", json=good, headers={"Idempotency-Key": "k-1"})
                self.assertEqual(created.status_code, 201, created.text)
                body = created.json()
                self.assertEqual((body["ok"], body["countersign"]["actor"], body["reconciled"]), (True, "human", None))
                replay = post("/countersign", json=good, headers={"Idempotency-Key": "k-1"})
                self.assertEqual((replay.status_code, replay.json()["replayed"]), (200, True))
                other = post("/countersign", json={**good, "why": "changed"}, headers={"Idempotency-Key": "k-1"})
                self.assertEqual(other.status_code, 409)
                again = post("/countersign", json={**good, "idempotency_key": "k-2"})
                self.assertEqual((again.status_code, again.json()["already_countersigned"]), (200, True))
                self.assertEqual(len(rows()), 1)
                decision_id = body["countersign"]["id"]
                revoke = {"confirmed": True, "repo": "acme/sample", "change_id": 21, "revoke": decision_id, "why": "no"}
                gone = post("/countersign", json=revoke)
                self.assertEqual((gone.status_code, gone.json()["revoked"]["supersedes_id"]), (201, decision_id))
                self.assertEqual(post("/countersign", json=revoke).status_code, 409)
                registry = home / "plugin-data" / "factonio" / "repos.json"
                registry.write_text("{corrupt", encoding="utf-8")
                self.assertEqual(post("/countersign", json=good).status_code, 503)

    def test_specialist_countersign_fields_are_strict_and_owner_only(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio import trail
        from factonio.repos import add_repo
        from factonio.repos import countersign as cs
        from tests._repo_fixtures import _set_repo_field
        from tests.test_countersign import _FakeForge
        from tests.test_land_gate_wiring import POLICY, _finish, _review, _revision, _round

        sha = "a" * 40
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_KANBAN_TASK", None)
            (home / "dev" / "sample").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            _set_repo_field("acme-sample", specialist_reviewers=POLICY)
            cards = _round(POLICY)
            _finish(cards["sdk"], "inconclusive", "sdk", reason="no SDK baseline is checked in")
            post = TestClient(FastAPI(routes=plugin_api.router.routes)).post
            good = {"confirmed": True, "repo": "acme/sample", "change_id": 21, "expected_head_sha": sha,
                    "specialist_reviewer_ids": ["sdk"], "policy_revision": _revision(POLICY),
                    "why": "owner accepts the missing baseline"}

            def rows() -> list[dict]:
                return [r for r in trail.query_decisions(limit=50) if r["decision"] == "countersign_specialist"]

            forge = _FakeForge()
            with mock.patch.object(cs, "repo_forge", forge):
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                    self.assertEqual(post("/countersign", json=good).status_code, 403)
                for bad in ({**good, "verify_card_ids": [cards["sdk"]]}, {**good, "panel_id": "vp_1"},
                            {**good, "workstream": "t-sp"}, {**good, "change_id": "21"}, {**good, "change_id": True},
                            {**good, "specialist_reviewer_ids": []}, {**good, "specialist_reviewer_ids": ["sdk", "sdk"]},
                            {**good, "policy_revision": "x"}, {**good, "revoke": "d_1"},
                            {k: v for k, v in good.items() if k != "expected_head_sha"}):
                    with self.subTest(bad=bad):
                        self.assertEqual(post("/countersign", json=bad).status_code, 422)
                self.assertEqual(forge.calls, 0)
                conflict = post("/countersign", json={**good, "specialist_reviewer_ids": ["maint"]})
                self.assertEqual(conflict.status_code, 409, conflict.text)
                expected = conflict.json()["detail"]["expected"]
                self.assertEqual((expected["specialist_reviewer_ids"], expected["policy_revision"]),
                                 (["sdk"], _revision(POLICY)))
                self.assertEqual(rows(), [])
                created = post("/countersign", json=good, headers={"Idempotency-Key": "sk-1"})
                self.assertEqual(created.status_code, 201, created.text)
                row = created.json()["countersign"]
                self.assertEqual((row["actor"], row["evidence"]["reviewers"][0]["verdict"]), ("human", "inconclusive"))
                replay = post("/countersign", json=good, headers={"Idempotency-Key": "sk-1"})
                self.assertEqual((replay.status_code, replay.json()["replayed"]), (200, True))
                self.assertEqual(_review({"pr_number": 21})["state"], "countersigned")
                revoke = {"confirmed": True, "repo": "acme/sample", "change_id": 21, "revoke": row["id"],
                          "why": "baseline found"}
                gone = post("/countersign", json=revoke)
                self.assertEqual((gone.status_code, gone.json()["revoked"]["supersedes_id"]), (201, row["id"]))
                self.assertEqual(post("/countersign", json=revoke).status_code, 409)
                self.assertEqual(_review({"pr_number": 21})["state"], "blocked")
                self.assertEqual(len(rows()), 2)

    def test_a_digit_only_branch_is_a_specialist_target_only_on_the_local_forge(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio.repos import add_repo
        from tests._repo_fixtures import _commit, _git, _git_env, _set_repo_field
        from tests.test_land_gate_wiring import POLICY, _finish, _revision, _round
        from tests.test_local_and_ghes_repos import _local_git

        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {}, clear=False), _git_env():
            os.environ.pop("HERMES_KANBAN_TASK", None)
            repo = _local_git(home, branch="main")
            _git(repo, "checkout", "-q", "-b", "123")
            sha = _commit(repo, {"sdk.py": "def close(): ...\n"}, "drop close")
            _git(repo, "checkout", "-q", "main")
            add_repo("local/app", local_path=str(repo))
            _set_repo_field("local-app", specialist_reviewers=POLICY)
            cards = _round(POLICY, pr=None, branch="123", head=sha, repo="local/app", slug="local-app")
            _finish(cards["sdk"], "reject", "sdk", head=sha)
            post = TestClient(FastAPI(routes=plugin_api.router.routes)).post
            good = {"confirmed": True, "repo": "local/app", "change_id": "123", "expected_head_sha": sha,
                    "specialist_reviewer_ids": ["sdk"], "policy_revision": _revision(POLICY), "why": "accepted"}
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                self.assertEqual(post("/countersign", json=good).status_code, 403)
            self.assertEqual(post("/countersign", json={**good, "change_id": 123}).status_code, 422)
            created = post("/countersign", json=good)
            self.assertEqual(created.status_code, 201, created.text)
            row = created.json()["countersign"]
            self.assertEqual((row["evidence"]["change_id"], row["evidence"]["forge"]), ("123", "local"))
            revoke = {"confirmed": True, "repo": "local/app", "change_id": "123", "revoke": row["id"], "why": "no"}
            self.assertEqual(post("/countersign", json={**revoke, "change_id": 123}).status_code, 422)
            gone = post("/countersign", json=revoke)
            self.assertEqual((gone.status_code, gone.json()["revoked"]["supersedes_id"]), (201, row["id"]), gone.text)
            (home / "dev" / "sample").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            numbered = {**good, "repo": "acme/sample", "change_id": "21"}
            self.assertEqual(post("/countersign", json=numbered).status_code, 422)  # a numbered forge: never Change 21
            self.assertEqual(post("/countersign", json={**revoke, "repo": "acme/sample", "change_id": "21"}).status_code,
                             422)

    def test_unreadable_specialist_evidence_stores_are_503_not_a_review_conflict(self):
        import sqlite3
        from contextlib import closing

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio import trail
        from factonio.foundation.store_kanban import resolve_kanban_db_path
        from factonio.repos import add_repo
        from factonio.repos import countersign as cs
        from factonio.repos import specialist_gate as sg
        from tests._repo_fixtures import _set_repo_field
        from tests.test_countersign import _FakeForge
        from tests.test_land_gate_wiring import POLICY, _finish, _revision, _round

        sha = "a" * 40
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_KANBAN_TASK", None)
            (home / "dev" / "sample").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            _set_repo_field("acme-sample", specialist_reviewers=POLICY)
            cards = _round(POLICY)
            _finish(cards["sdk"], "inconclusive", "sdk", reason="no SDK baseline is checked in")
            post = TestClient(FastAPI(routes=plugin_api.router.routes)).post
            good = {"confirmed": True, "repo": "acme/sample", "change_id": 21, "expected_head_sha": sha,
                    "specialist_reviewer_ids": ["sdk"], "policy_revision": _revision(POLICY),
                    "why": "owner accepts the missing baseline"}
            board = resolve_kanban_db_path()
            with closing(sqlite3.connect(board)) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            healthy = board.read_bytes()

            def rows() -> list[dict]:
                return [r for r in trail.query_decisions(limit=50) if r["decision"] == "countersign_specialist"]

            def corrupt_board() -> contextlib.AbstractContextManager:
                for suffix in ("-wal", "-shm"):
                    board.with_name(board.name + suffix).unlink(missing_ok=True)
                board.write_bytes(b"not a sqlite database" * 64)
                return contextlib.nullcontext()

            broken = {
                "kanban.db": corrupt_board,
                "registry": lambda: mock.patch.object(sg, "get_repo", side_effect=ValueError("corrupt registry")),
                "trail.db": lambda: mock.patch.object(sg, "_trail_rows", side_effect=sqlite3.DatabaseError("locked")),
            }
            with mock.patch.object(cs, "repo_forge", _FakeForge()):
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}), corrupt_board():
                    self.assertEqual(post("/countersign", json=good).status_code, 403, "worker origin first")
                board.write_bytes(healthy)
                for store, breakage in broken.items():
                    with self.subTest(store=store), breakage():
                        refused = post("/countersign", json=good)
                        self.assertEqual(refused.status_code, 503, refused.text)
                        self.assertNotIn("expected", refused.text)
                    board.write_bytes(healthy)
                    self.assertEqual(rows(), [])
                created = post("/countersign", json=good)
                self.assertEqual(created.status_code, 201, created.text)
                self.assertEqual(len(rows()), 1)

    def test_unavailable_trail_storage_is_503_before_any_forge_read(self):
        import shutil

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio import trail
        from factonio.repos import add_repo
        from factonio.repos import countersign as cs
        from tests.test_countersign import _FakeForge
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _spawn_row, _verify_card

        sha = "a" * 40
        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_KANBAN_TASK", None)
            (home / "dev" / "sample").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            code, behavior = _verify_card("code"), _verify_card("behavior")
            _complete(code, "pass")
            _complete(behavior, "reject")
            _spawn_row(verify_code_task_id=code, verify_behavior_task_id=behavior, head_sha=sha)
            post = TestClient(FastAPI(routes=plugin_api.router.routes)).post
            good = {"confirmed": True, "repo": "acme/sample", "change_id": 21, "expected_head_sha": sha,
                    "verify_card_ids": [behavior], "why": "owner accepts the rejected Behavior Check"}
            db = trail.trail_db_path()
            for broken in ("directory", "corrupt"):
                for path in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
                    shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
                db.mkdir() if broken == "directory" else db.write_bytes(b"not a sqlite database" * 64)
                forge = _FakeForge()
                with self.subTest(trail_db=broken), mock.patch.object(cs, "repo_forge", forge):
                    unavailable = post("/countersign", json={**good, "idempotency_key": f"k-{broken}"})
                    self.assertEqual(unavailable.status_code, 503, unavailable.text)
                    self.assertEqual(forge.calls, 0, "storage is checked before the forge read")


if __name__ == "__main__":
    unittest.main()


class TestSpecialistPolicyPatchRoute(unittest.TestCase):
    """Owner `PATCH /repos/{slug}` of the full `specialist_reviewers` list: 403 first, 422 / 404 / 409 / 503, 200."""

    def test_status_codes_owner_only_and_unchanged_state_on_refusal(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api
        from factonio import trail
        from factonio.config.config import specialists as sp
        from factonio.repos import add_repo, registry

        def reviewer(rid: str, role: str, brief: str = "Flag removed public methods.") -> dict:
            return {"id": rid, "name": rid.upper(), "role": role, "brief": brief, "model": None}

        with isolated_hermes_home() as home, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_KANBAN_TASK", None)
            (home / "dev" / "sample").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            patch = TestClient(FastAPI(routes=plugin_api.router.routes)).patch
            store = home / "plugin-data" / "factonio" / "repos.json"
            empty = sp.policy_digest([])
            advisory = [reviewer("maint", "advisory")]
            good = {"confirmed": True, "specialist_reviewers": advisory, "expected_specialist_policy_digest": empty}

            def rows() -> list[dict]:
                return [r for r in trail.query_decisions(limit=50) if r["decision"] == "update_specialist_policy"]

            before = store.read_bytes()
            with mock.patch.object(registry, "list_repos", side_effect=AssertionError("read")) as read:
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
                    for body in (good, {"specialist_reviewers": "x"}, {"expected_specialist_policy_digest": 1}):
                        res = patch("/repos/acme-sample", json=body)
                        self.assertEqual(res.status_code, 403, res.text)
                        self.assertIn("owner-only", res.json()["detail"])
                with mock.patch("factonio.config.config._ancestor_environs",
                                return_value=[{"HERMES_KANBAN_TASK": "t_parent"}]):
                    res = patch("/repos/acme-sample", json={"specialist_reviewers": []})
                    self.assertEqual((res.status_code, "owner-only" in res.json()["detail"]), (403, True), res.text)
                read.assert_not_called()
            res = patch("/repos/acme-sample", json={**good, "\x1b[31mholdout/x": 1})
            self.assertEqual(res.status_code, 422, res.text)
            self.assertNotIn("\x1b", res.json()["detail"])
            self.assertNotIn("holdout", res.json()["detail"])
            bad_policy = [reviewer("maint", "optional")]
            for bad in ({**good, "confirmed": "true"}, {k: v for k, v in good.items() if k != "confirmed"},
                        {k: v for k, v in good.items() if k != "expected_specialist_policy_digest"},
                        {"confirmed": True, "expected_specialist_policy_digest": empty},
                        {**good, "merge_policy": "auto"}, {**good, "expected_specialist_policy_digest": "abc"},
                        {**good, "expected_specialist_policy_digest": None},
                        {**good, "specialist_reviewers": bad_policy},
                        {**good, "specialist_reviewers": [reviewer("maint", "advisory", "see holdout/ files")]},
                        {**good, "specialist_reviewers": [reviewer(f"r{i}", "advisory") for i in range(9)]},
                        {**good, "specialist_reviewers": advisory * 2}, {**good, "specialist_reviewers": {}}):
                with self.subTest(bad=bad):
                    self.assertEqual(patch("/repos/acme-sample", json=bad).status_code, 422)
            self.assertEqual(patch("/repos/nope-missing", json=good).status_code, 404)
            self.assertEqual((store.read_bytes(), rows()), (before, []))

            ok = patch("/repos/acme-sample", json=good)
            self.assertEqual(ok.status_code, 200, ok.text)
            body = ok.json()
            self.assertEqual((body["changed"], body["repo"]["slug"], body["required_policy_revision"]),
                             (True, "acme-sample", None))
            self.assertEqual(body["repo"]["merge_policy"], json.loads(before)["acme-sample"]["merge_policy"])
            (row,) = rows()
            self.assertEqual((row["id"], row["actor"]), (body["decision_id"], "human"))
            digest = body["specialist_policy"]["policy_digest"]

            stale = patch("/repos/acme-sample", json=good)
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(stale.json()["detail"]["expected"], {"policy_digest": digest})
            required = {**good, "specialist_reviewers": [*advisory, reviewer("sdk", "required")],
                        "expected_specialist_policy_digest": digest}
            after = patch("/repos/acme-sample", json=required).json()
            self.assertIsNotNone(after["required_policy_revision"])
            self.assertEqual([r["id"] for r in after["changed_reviewers"]], ["sdk"])
            self.assertEqual(len(rows()), 2)

            written = store.read_bytes()
            store.write_text("{not json", encoding="utf-8")
            self.assertEqual(patch("/repos/acme-sample", json=required).status_code, 503)
            store.write_bytes(written)
            db = trail.trail_db_path()
            db.unlink()
            db.mkdir()
            clear = {**good, "specialist_reviewers": [], "expected_specialist_policy_digest": after["specialist_policy"][
                "policy_digest"]}
            self.assertEqual(patch("/repos/acme-sample", json=clear).status_code, 503)
            self.assertEqual(store.read_bytes(), written)
            db.rmdir()  # a Repository-level owner write recreates the missing Trail (owner decision d_7dfac9ffd32a)
            rows_before = rows()
            if os.name == "posix" and os.geteuid() != 0:
                for mode in (0, 0o500):  # an inaccessible, then a readable but unwritable, registry directory
                    store.parent.chmod(mode)
                    try:
                        res = patch("/repos/acme-sample", json=clear)
                    finally:
                        store.parent.chmod(0o700)
                    self.assertEqual(res.status_code, 503, res.text)
                    self.assertNotIn(str(home), res.text)
                    self.assertEqual((store.read_bytes(), rows()), (written, rows_before))
            ok = patch("/repos/acme-sample", json=clear)
            self.assertEqual((ok.status_code, len(rows()), db.is_file()), (200, len(rows_before) + 1, True), ok.text)


class TestCardsMetricsAndPanelRouteBarrier(unittest.TestCase):
    """`GET /cards` scrubs its whole payload, `GET /metrics/history` errors are opaque, `panel_id` is strict."""

    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api

        app = FastAPI()
        app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
        return plugin_api, TestClient(app)

    def test_cards_scrubs_every_raw_kanban_field_and_keeps_ints(self):
        tainted = "see /runs/x/hold-out/case.md"
        card = {"id": "t_1", "title": tainted, "block_reason": tainted, "summary": tainted, "last_error": tainted,
                "pr": {"repo": "o/r", "number": 7, "url": f"https://github.com/o/r/pull/7?{tainted}"},
                "local_target": {"branch": tainted, "head_sha": "a" * 40}, "runs": 2, "duration": float("nan")}
        payload = {"cards": [card], "counts": {"running": 1, "total": 3}, "arenas": [{"arena_id": "ar_1", "target": tainted}],
                   "workstreams": {"ws": {"kind": "feature", "report_exists": False, "holdout_dir": "/x", "note": tainted}}}
        with isolated_hermes_home():
            api, client = self._client()
            with mock.patch.object(api._metrics, "thread_cards", return_value=payload):
                body = client.get("/api/plugins/factonio/cards").json()
        self.assertNotIn("hold", json.dumps(body).lower())
        self.assertEqual({k: body["cards"][0][k] for k in ("title", "block_reason", "summary", "last_error")},
                         dict.fromkeys(("title", "block_reason", "summary", "last_error"), "[redacted]"))
        self.assertEqual((body["cards"][0]["pr"]["url"], body["cards"][0]["local_target"]["branch"]), ("[redacted]", "[redacted]"))
        self.assertEqual((body["counts"], body["cards"][0]["runs"], body["cards"][0]["duration"]), ({"running": 1, "total": 3}, 2, None))
        self.assertEqual((body["arenas"][0]["target"], body["workstreams"]["ws"]), ("[redacted]", {"kind": "feature", "report_exists": False, "note": "[redacted]"}))

    def test_metrics_history_failures_are_an_opaque_503(self):
        import sqlite3

        with isolated_hermes_home():
            api, client = self._client()
            for exc in (sqlite3.OperationalError("unable to open /home/u/.hermes/trail.db"), PermissionError("/secret/trail.db")):
                with self.subTest(exc=type(exc).__name__), mock.patch.object(api._trail, "metrics_history_payload", side_effect=exc):
                    r = client.get("/api/plugins/factonio/metrics/history")
                    self.assertEqual((r.status_code, r.json()), (503, {"detail": "trail.db metric history unavailable"}))

    def test_panel_id_must_be_vp_and_lowercase_hex(self):
        with isolated_hermes_home():
            api, client = self._client()
            url = "/api/plugins/factonio/panels/evaluate"
            with mock.patch.object(api._orchestrator, "evaluate_verification_panel", return_value={"ok": True}) as ev:
                for bad in ("vp_%", "vp__", "vp_abc", "vp_" + "a" * 33, "vp_ABCDEF", "vp_abcdeg", "xp_abcdef", "vp_abcdef\n",
                            " vp_abcdef", "vp_abc def", "vp_abcdef%", "ar_abcdef", 7):
                    with self.subTest(bad=bad):
                        self.assertEqual(client.post(url, json={"panel_id": bad}).status_code, 422)
                ev.assert_not_called()
                for good in ("vp_abcdef", "vp_8c9d16e48b", "vp_" + "0" * 32):
                    self.assertEqual(client.post(url, json={"panel_id": good}).status_code, 200)
            self.assertEqual([c.kwargs["panel_id"] for c in ev.call_args_list], ["vp_abcdef", "vp_8c9d16e48b", "vp_" + "0" * 32])


class TestStatusCapabilitiesAndSchemas(unittest.TestCase):
    """`GET /status` api_version + capability manifest, and the `dashboard/schemas.py` wire models."""

    CAPABILITIES = ("arena_evaluate", "countersign", "harness_approve", "harness_audit", "land_change",
                    "metrics_history", "panel_evaluate", "publish_change", "record_decision", "refresh_gate",
                    "repo_settings", "specialist_reviewers", "trail_audit", "v2_events", "v2_evidence_draft", "v2_inbox",
                    "v2_insights", "v2_insights_performance", "v2_interventions", "v2_meta_taxonomy", "v2_policy", "v2_recheck_blocker",
                    "v2_refresh", "v2_repos", "v2_trail", "v2_trail_decisions", "v2_workstreams",
                    "workstream_archive", "workstream_done", "workstream_pause", "workstream_report", "workstream_resume")

    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from dashboard import plugin_api

        app = FastAPI()
        app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
        return plugin_api, TestClient(app)

    def test_status_keeps_legacy_fields_and_adds_api_version_and_capabilities(self):
        import re

        with isolated_hermes_home():
            _api, client = self._client()
            res = client.get("/api/plugins/factonio/status")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(set(body), {"ok", "repos_count", "counts", "models", "cross_model_warning", "api_version",
                                     "capabilities", "attention"})
        self.assertEqual(body["attention"], {"need_you_count": 0, "running_count": 0, "audit_count": 0, "preview": [],
                                             "outside_need_you_count": None, "maintenance_count": 0})
        self.assertEqual((body["ok"], body["repos_count"], body["cross_model_warning"], body["api_version"]),
                         (True, 0, None, 1))
        self.assertEqual((body["counts"]["total"], body["models"]["build"]["phase"]), (0, "build"))
        caps = body["capabilities"]
        self.assertEqual(caps, sorted(set(caps)))
        self.assertTrue(all(re.fullmatch(r"[a-z][a-z0-9_]*", c) for c in caps), caps)
        self.assertEqual(tuple(caps), self.CAPABILITIES)

    def test_every_capability_names_an_existing_route_with_that_method(self):
        from dashboard import plugin_api

        routes = {(m, r.path) for r in plugin_api.router.routes for m in getattr(r, "methods", ())}
        self.assertEqual(tuple(sorted(plugin_api._CAPABILITY_ROUTES)), self.CAPABILITIES)
        for cap, (method, path) in plugin_api._CAPABILITY_ROUTES.items():
            with self.subTest(cap=cap):
                self.assertIn((method, path), routes)

    def test_status_payload_drift_is_a_server_error_not_a_coerced_response(self):
        from pydantic import ValidationError

        with isolated_hermes_home():
            api, client = self._client()
            for patch in (mock.patch.object(api._metrics, "status_counts_or_raise", return_value={"total": True}),
                          mock.patch.object(api._config, "check_cross_model_warning", return_value=7)):
                with self.subTest(patch=patch.attribute), patch, self.assertRaises(ValidationError):
                    client.get("/api/plugins/factonio/status")

    def _card(self, title: str) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        with connect_closing() as conn:
            kb.create_task(conn, title=title, assignee="factonio", tenant="ws-memo")

    def test_warm_status_reuses_counts_until_kanban_trail_or_repos_change(self):
        from factonio import metrics, trail

        with isolated_hermes_home() as home:
            api, client = self._client()
            self._card("[build] one")
            core = mock.patch.object(api._metrics, "status_counts_or_raise", wraps=api._metrics.status_counts_or_raise)

            def counts() -> dict:
                res = client.get("/api/plugins/factonio/status")
                self.assertEqual(res.status_code, 200, res.text)
                return res.json()["counts"]

            with core as spy:
                self.assertEqual(counts()["total"], 1)
                self.assertEqual(counts()["total"], 1)
                self.assertEqual(spy.call_count, 1, "a warm GET /status never re-runs the counts core")
                self._card("[build] two")
                self.assertEqual((counts()["total"], spy.call_count), (2, 2))
                trail.log_decision("note", workstream="ws-memo")
                self.assertEqual((counts()["total"], spy.call_count), (2, 3))
                (home / "plugin-data" / "factonio" / "repos.json").write_text("{}", encoding="utf-8")
                self.assertEqual((counts(), spy.call_count), (metrics.status_counts(home / "kanban.db", repos={}), 4))
                counts()
                self.assertEqual(spy.call_count, 4)

    def test_status_count_errors_fall_back_unmemoized(self):
        import sqlite3

        with isolated_hermes_home() as home:
            api, client = self._client()
            self._card("[build] one")
            plain = api._metrics.status_counts(home / "kanban.db", repos={})
            for boom in (sqlite3.OperationalError("database is locked"), OSError("repos.json is unreadable")):
                with self.subTest(error=type(boom).__name__), \
                        mock.patch.object(api._metrics, "status_counts_or_raise", side_effect=boom) as failing:
                    for _ in range(2):
                        res = client.get("/api/plugins/factonio/status")
                        self.assertEqual((res.status_code, res.json()["counts"]), (200, plain))
                    self.assertEqual(failing.call_count, 2, "a failed count is recomputed, never served from the memo")
            self.assertEqual(client.get("/api/plugins/factonio/status").json()["counts"]["total"], 1)
            unavailable = api._projection_watermark.StoreUnavailableError("x")
            # Every watermark read fails: the attention read's (its counts key) and the counts' own fallback read.
            with mock.patch.object(api._projection_watermark, "read_watermark", side_effect=unavailable), \
                    mock.patch.object(api._projection_workstreams, "watermark_on", side_effect=unavailable), \
                    mock.patch.object(api._metrics, "status_counts", wraps=api._metrics.status_counts) as plain, \
                    mock.patch.object(api._metrics, "status_counts_or_raise") as memoized:
                self.assertEqual(client.get("/api/plugins/factonio/status").json()["counts"]["total"], 1)
            self.assertEqual((plain.call_count, memoized.call_count), (1, 0))

    def test_transient_nested_trail_error_is_never_memoized(self):
        import sqlite3
        import time

        from factonio import metrics, trail
        from hermes_cli.kanban_db_connect import connect_closing

        with isolated_hermes_home() as home:
            api, client = self._client()
            now = time.time()
            with connect_closing() as conn:
                for tid, status, kind, skill in (("t_b", "done", None, "build"), ("t_v", "blocked", "transient", "verify-code")):
                    conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, skills, block_kind, created_at,"
                                 " started_at) VALUES (?, ?, 'factonio', ?, 'ws-merged', ?, ?, ?, ?)",
                                 (tid, f"[{skill}] #7", status, json.dumps([f"factonio:{skill}"]), kind, now, now))
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                             " VALUES ('t_b', 'factonio', 'completed', ?, ?, 'completed', ?)",
                             (now, now + 1, json.dumps({"repo": "omnim-ai/factonio", "pr_number": 7})))
                conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES ('t_b', 't_v')")
                conn.commit()
            trail.log_decision("land_change", workstream="ws-merged", repo_slug="omnim-ai/factonio",
                               evidence={"repo": "omnim-ai/factonio", "change_id": 7}, result="merged")
            url, db = "/api/plugins/factonio/status", home / "kanban.db"
            healthy = client.get(url).json()["counts"]
            self.assertEqual((healthy["blocked"], healthy["unresolved_attention"]), (1, 0), "merged unit settles")
            locked = mock.patch.object(trail, "_open_trail_ro", side_effect=sqlite3.OperationalError("database is locked"))
            with locked:
                self.assertEqual(metrics.status_counts(db)["unresolved_attention"], 1, "legacy read degrades")
                with self.assertRaises(sqlite3.OperationalError):
                    metrics.status_counts_or_raise(db)
            api._projection_memo.clear()
            real = api._metrics.status_counts_or_raise

            def fault_after_watermark(*args, **kwargs):
                with locked:
                    return real(*args, **kwargs)

            with mock.patch.object(api._metrics, "status_counts_or_raise", side_effect=fault_after_watermark) as core:
                self.assertEqual(client.get(url).status_code, 200)
            self.assertEqual(core.call_count, 1)
            with mock.patch.object(api._metrics, "status_counts_or_raise", wraps=real) as recovered:
                self.assertEqual(client.get(url).json()["counts"], healthy)
                self.assertEqual(client.get(url).json()["counts"], healthy)
            self.assertEqual(recovered.call_count, 1, "the failed read was never memoized; the healthy one is")

    def test_action_descriptor_validation(self):
        from pydantic import ValidationError

        from dashboard import plugin_api

        action = plugin_api._schemas.ActionDescriptor
        good = {"kind": "land_change", "label": "Land", "enabled": True, "disabled_reason": None,
                "endpoint": "/land-change", "pins": {"head_sha": "a" * 40, "pr": 7, "draft": False, "base": None}}
        self.assertEqual(action.model_validate(good).model_dump(mode="json"), good)
        disabled = {**good, "kind": "some_future_kind", "enabled": False, "disabled_reason": "CI is pending"}
        self.assertEqual(action.model_validate(disabled).kind, "some_future_kind")
        bad = (
            {**good, "extra": 1}, {**good, "disabled_reason": "why"}, {**good, "enabled": False},
            {**good, "enabled": False, "disabled_reason": "  "}, {**good, "enabled": "true"}, {**good, "enabled": 1},
            {**good, "label": " "}, {**good, "label": "a\x00b"}, {**good, "kind": ""}, {**good, "endpoint": "land-change"},
            {**good, "endpoint": "//evil.example/x"}, {**good, "endpoint": "https://evil.example/"},
            {**good, "endpoint": "/repos/../x"}, {**good, "endpoint": "/a b"}, {**good, "pins": {"n": 1.5}},
            {**good, "pins": {"n": [1]}}, {k: v for k, v in good.items() if k != "disabled_reason"},
        )
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                action.model_validate(payload)

    def test_schemas_load_by_file_path_once_under_any_import_name(self):
        import ast

        from dashboard import plugin_api

        schemas_path = (PLUGIN_ROOT / "dashboard" / "schemas.py").resolve()
        first = _load_plugin_api("factonio_test_schemas_api_a")
        second = _load_plugin_api("factonio_test_schemas_api_b")
        self.assertIs(first._schemas, second._schemas)
        self.assertIs(first._schemas, plugin_api._schemas)
        self.assertEqual(Path(first._schemas.__file__).resolve(), schemas_path)
        with _isolated_factonio_modules():  # hides every loaded copy of this checkout, schemas included
            fresh = _load_plugin_api("factonio_test_schemas_api_fresh")
            self.assertIsNot(fresh._schemas, first._schemas)
            self.assertIs(sys.modules[fresh._schemas.__name__], fresh._schemas)
            self.assertEqual(Path(fresh._schemas.__file__).resolve(), schemas_path)
            self.assertEqual(fresh._schemas.API_VERSION, 1)
        history_path = schemas_path.with_name("schemas_history.py")
        self.assertEqual(fresh._schemas.MechanicalRoundV2.__module__, fresh._schemas.__name__)  # run in its namespace
        self.assertTrue(fresh._schemas.__doc__.startswith("Pydantic wire schemas"))  # the sibling keeps its docstring
        for path, typing_only in ((schemas_path, "dashboard.schemas_history"), (history_path, "dashboard.schemas")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            guarded = [n for n in tree.body if isinstance(n, ast.If) and ast.unparse(n.test) == "TYPE_CHECKING"]
            self.assertEqual([(n.body[0].module, n.orelse) for n in guarded if isinstance(n.body[0], ast.ImportFrom)
                              and len(n.body) == 1], [(typing_only, [])], path)  # mypy-only names of the sibling
            roots = {(n.module if isinstance(n, ast.ImportFrom) else a.name).split(".")[0]
                     for n in ast.walk(ast.Module(body=[n for n in tree.body if n not in guarded], type_ignores=[]))
                     if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
            self.assertEqual(roots, {"typing", "pydantic"}, path)


class TestRepoViewsConfigReads(unittest.TestCase):
    """`GET /v2/repos` (`load_repos`) parses each config file a bounded number of times, whatever the repo count."""

    def _yaml_parses(self, repo_count: int) -> tuple[int, int]:
        import hermes_yaml

        from factonio.projections import memo, repos
        from factonio.repos import add_repo

        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text("model: m\nauxiliary:\n  factonio_build:\n    model: x\n", encoding="utf-8")
            for i in range(repo_count):
                (home / "dev" / f"r{i}").mkdir(parents=True)
                add_repo(f"acme/r{i}", local_path=str(home / "dev" / f"r{i}"), clone=False, inspect_remote=False)
            memo.clear()
            with mock.patch.object(hermes_yaml, "safe_load", side_effect=hermes_yaml.safe_load) as parses:
                payload = repos.load_repos()
            memo.clear()
        return len(payload["repos"]), parses.call_count

    def test_load_repos_parses_config_yaml_a_constant_number_of_times(self):
        one, five = self._yaml_parses(1), self._yaml_parses(5)
        self.assertEqual((one[0], five[0]), (1, 5))
        self.assertEqual(five[1], one[1])  # O(1) per call, never O(repos x phases)
        self.assertLessEqual(five[1], 6)

    def test_cached_yaml_parses_are_returned_as_independent_deep_copies(self):
        from factonio.config.config import settings

        path, text = Path("/nonexistent/config.yaml"), "a: &x {l: [1, {d: 2}]}\nb: *x\nc: !!set {k: null}\n"
        first = settings.load_yaml_text(path, text)
        first["a"]["l"][1]["d"] = 9  # nested, aliased and non-plain nodes of a caller's copy
        first["b"]["l"].append(3)
        first["c"].add("z")
        self.assertEqual(settings.load_yaml_text(path, text), {"a": {"l": [1, {"d": 2}]}, "b": {"l": [1, {"d": 2}]},
                                                                "c": {"k"}})

    _RECURSIVE = "extra: &a [*a]\nloop: &m {self: *m, k: 1}\n"
    _SETTINGS = "plugins: {entries: {factonio: {settings: {default_max_retries: 4}}}}\n"

    def test_recursive_and_shared_yaml_aliases_load_cold_and_cached_as_deepcopy_graphs(self):
        from factonio.config import config
        from factonio.config.config import settings

        text = self._RECURSIVE + "a: &x {l: [1]}\nb: *x\n" + self._SETTINGS
        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text(text, encoding="utf-8")
            for load in ("cold", "cached"):
                self.assertEqual(config.read_plugin_settings_strict(), {"default_max_retries": 4}, load)
                node = settings.load_yaml_text(home / "config.yaml", text)
                self.assertIs(node["extra"][0], node["extra"], load)  # cycles and sharing kept, as deepcopy keeps
                self.assertIs(node["loop"]["self"], node["loop"], load)
                self.assertIs(node["a"], node["b"], load)
                node["loop"]["k"], node["a"]["l"] = 2, []  # a caller's copy never reaches the cache
            again = settings.load_yaml_text(home / "config.yaml", text)
            self.assertEqual([again["loop"]["k"], again["a"]["l"], again["b"]["l"]], [1, [1], [1]])

    def test_a_recursive_alias_in_an_unrelated_config_value_keeps_v2_reads_identical(self):
        from factonio.projections import memo
        from tests.test_v2_foundation import API, _client

        with isolated_hermes_home(stores=True) as home:
            bodies = []
            for text in (self._SETTINGS, self._RECURSIVE + self._SETTINGS):
                (home / "config.yaml").write_text(text, encoding="utf-8")
                memo.clear()
                _, client = _client()
                with client:
                    replies = [client.get(API + route) for route in ("/v2/repos", "/v2/inbox")]
                bodies.append([(reply.status_code, reply.json()) for reply in replies])
            memo.clear()
        self.assertEqual([code for code, _ in bodies[1]], [200, 200])
        self.assertEqual(bodies[1], bodies[0])

    def test_config_yaml_is_parsed_once_per_exact_text_never_stale_or_shared_mutably(self):
        import hermes_yaml

        from factonio.config import config

        with isolated_hermes_home() as home:
            cfg = home / "config.yaml"
            cfg.write_text("plugins: {entries: {factonio: {settings: {default_max_retries: 4}}}}\n", encoding="utf-8")
            with mock.patch.object(hermes_yaml, "safe_load", side_effect=hermes_yaml.safe_load) as parses:
                first = config.read_plugin_settings_strict()
                first["default_max_retries"] = 99  # a caller's copy: never reaches the next reader
                self.assertEqual([config.read_plugin_settings_strict(), parses.call_count],
                                 [{"default_max_retries": 4}, 1])
                cfg.write_text("plugins: {entries: {factonio: {settings: {default_max_retries: 6}}}}\n",
                               encoding="utf-8")
                self.assertEqual([config.resolve_default_max_retries(), parses.call_count], [6, 2])
                cfg.write_text(": : bad yaml [", encoding="utf-8")  # a parse error is never cached
                self.assertEqual([config.read_plugin_settings_strict(), config.read_plugin_settings_strict()],
                                 [None, None])
                self.assertEqual(parses.call_count, 4)

