"""The `trail/` package: facade parity, call-time seam resolution, layering, and `python3 -S` imports."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

SUBMODULES = ("store", "live_progress", "decisions", "audit", "snapshots", "recall", "render", "countersign", "loosening_acceptance")

# Every public name the monolithic `trail.py` exposed (incl. config/validators imports), plus private names callers use.
LEGACY_PUBLIC = (
    "AUDIT_FINDING_KINDS", "BEST_EFFORT_BUDGET_S", "DEFAULT_LIMIT", "GATE_LOOSENING_TOKENS", "HOLDOUT_RE",
    "HOLDOUT_REDACTED", "MAX_LIMIT", "MAX_QUERY_CHARS", "RECALL_CATEGORIES", "RECALL_DEFAULT_LIMIT",
    "RECALL_MAX_LIMIT", "SCHEMA_VERSION", "SNAPSHOT_COLUMNS", "SNAPSHOT_KPI_COLUMNS", "TRAIL_PHASES", "TRAIL_SIGNALS",
    "audit_trail_evidence", "best_effort", "contains_holdout_reference", "flatten_metrics", "fold_text",
    "fold_text_plain", "get_decision", "has_holdout_reference", "log_decision", "logger", "metrics_history_payload",
    "norm_token_text", "query_decisions", "query_metric_snapshots", "recall_decisions", "record_metric_snapshot",
    "record_transition", "redact_holdout_text", "render_metric_snapshots_text", "render_recall_markdown",
    "render_recall_text", "render_trail_audit_markdown", "render_trail_audit_text", "render_trail_markdown",
    "render_trail_text", "resolve_since", "scrub_loosening_hints", "scrub_public", "summarize_metric_snapshots",
    "summarize_trail", "trail_db_path", "trail_payload", "workstream_modes_from_trail",
    "PLUGIN_ID", "WORKSTREAM_MODES", "get_root_hermes_home_path", "normalize_repo",
)
# Public names added after the package split.
ADDED_PUBLIC = ("merged_prs_from_trail", "workstream_repos_from_trail", "mechanical_verify_from_trail",
                "find_mechanical_verify_receipt", "LiveCheckTracker", "merge_live_gates", "read_live_check_progress",
                "RESERVED_SYSTEM_DECISIONS", "validate_user_decision", "find_active_spawn_verify", "workstream_column",
                "governing_decisions_from_trail", "query_decisions_by_name", "DecisionNotFoundError",
                "IdempotencyConflictError", "log_decision_idempotent", "trail_writable", "MAX_GATE_CHECKS",
                "PENDING_TTL_S", "TERMINAL_TTL_S", "capture_gate_snapshot", "is_gate_snapshot_due",
                "public_gate_snapshot", "read_gate_snapshot", "read_gate_snapshots_for_targets", "write_gate_snapshot",
                "published_changes_from_trail", "log_decision_once", "gate_snapshots_dir",
                "read_trail_snapshot", "gate_snapshot_tokens", "journey_acceptances", "workstream_closure_marks_from_trail")
# Stdlib/typing names `trail.py` had at module scope (reachable as `factonio.trail.<name>`, e.g. by `mock.patch`).
LEGACY_MODULE_SCOPE = (
    "Any", "Callable", "ContextVar", "Counter", "Iterable", "Iterator", "Mapping", "Optional", "Path", "TypeVar",
    "Union", "closing", "contextmanager", "dataclass", "datetime", "fcntl", "json", "logging", "os", "random", "re",
    "sqlite3", "stat", "threading", "time", "timedelta", "timezone", "uuid",
)
LEGACY_PRIVATE = (
    "_BUSY_TIMEOUT_MS", "_DURABLE_DEADLINE_S", "_RETRY_ATTEMPTS", "_INIT_LOCK", "_SCHEMA_SQL", "_MIGRATION_V2_SQL",
    "_connect", "_open", "_open_trail_ro", "_iso", "_now_iso", "_parse_iso", "_GATE_LOOSENING_TOKENS",
    "_norm_token_text", "_HOLDOUT_RE", "_HOLDOUT_REDACTED", "_recall_fold", "_recall_fold_plain",
    "_recall_has_holdout", "_recall_redact_text",
)


class TestFacadeParity(unittest.TestCase):
    def test_every_legacy_name_is_exported(self):
        from factonio import trail

        missing = [n for n in LEGACY_PUBLIC + ADDED_PUBLIC + LEGACY_PRIVATE + LEGACY_MODULE_SCOPE if not hasattr(trail, n)]
        self.assertEqual(missing, [])
        self.assertEqual(sorted(trail.__all__), sorted(LEGACY_PUBLIC + ADDED_PUBLIC))

    def test_config_and_validators_names_import_from_facade(self):
        from factonio.config import config
        from factonio.foundation import validators
        from factonio.trail import PLUGIN_ID, WORKSTREAM_MODES, get_root_hermes_home_path, normalize_repo

        self.assertIs(normalize_repo, validators.normalize_repo)
        self.assertIs(get_root_hermes_home_path, config.get_root_hermes_home_path)
        self.assertIs(PLUGIN_ID, config.PLUGIN_ID)
        self.assertIs(WORKSTREAM_MODES, config.WORKSTREAM_MODES)
        self.assertEqual(normalize_repo("Omnim-AI/Factonio"), ("Omnim-AI/Factonio", "omnim-ai-factonio"))

    def test_facade_names_are_the_submodule_objects(self):
        from factonio import trail
        from factonio.trail import audit, decisions, recall, render, snapshots, store

        self.assertIs(trail._INIT_LOCK, store.INIT_LOCK)
        self.assertIs(trail._connect, store.connect)
        self.assertIs(trail._open, store.open_store)
        self.assertIs(trail.log_decision, decisions.log_decision)
        self.assertIs(trail.audit_trail_evidence, audit.audit_trail_evidence)
        self.assertIs(trail.record_metric_snapshot, snapshots.record_metric_snapshot)
        self.assertIs(trail.recall_decisions, recall.recall_decisions)
        self.assertIs(trail.render_trail_text, render.render_trail_text)
        self.assertIs(store.facade(), trail)


class TestTrailWritable(unittest.TestCase):
    def test_probe_writes_nothing_and_refuses_a_read_only_store(self):
        from factonio import trail

        with isolated_hermes_home():
            trail.log_decision("note", why="seed")
            db = trail.trail_db_path()
            self.assertTrue(trail.trail_writable())
            self.assertEqual(len(trail.query_decisions(limit=10)), 1)
            if os.geteuid() != 0:  # root ignores file modes
                db.chmod(0o444)
                try:
                    self.assertFalse(trail.trail_writable())
                finally:
                    db.chmod(0o644)
            with mock.patch.object(trail, "_connect", side_effect=OSError("disk gone")):
                self.assertFalse(trail.trail_writable())


class TestSeamsResolveThroughFacade(unittest.TestCase):
    def test_patched_trail_db_path_reaches_every_reader_and_writer(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            db = home / "elsewhere" / "trail.db"
            with mock.patch("factonio.trail.trail_db_path", return_value=db):
                row = trail.log_decision("seam_probe", workstream="t1", phase="verify", result="reject")
                trail.record_metric_snapshot({"totals": {"cards": 3}}, source="manual")
                self.assertEqual([r["id"] for r in trail.query_decisions()], [row["id"]])
                self.assertEqual(trail.get_decision(row["id"])["decision"], "seam_probe")
                self.assertEqual(trail.summarize_trail()["total"], 1)
                self.assertEqual(trail.audit_trail_evidence()["active_inspected"], 1)
                self.assertEqual(trail.recall_decisions()["count"], 1)
                self.assertEqual(len(trail.query_metric_snapshots()), 1)
            self.assertTrue(db.is_file())
            self.assertFalse(trail.trail_db_path().exists())

    def test_patched_connect_open_and_tunables_are_used(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            db = home / "trail.db"
            real_open = trail._open
            opened = []

            def spy(path):
                opened.append(path)
                return real_open(path)

            with mock.patch("factonio.trail._open", side_effect=spy):
                trail.log_decision("via_open", db_path=db)
            self.assertEqual(opened, [db])
            with mock.patch("factonio.trail._connect", side_effect=PermissionError("ro fs")):
                with self.assertRaises(PermissionError):
                    trail.record_metric_snapshot({}, db_path=db)
            locked = sqlite3.OperationalError("database is locked")
            with mock.patch.object(trail, "_RETRY_ATTEMPTS", 1), \
                    mock.patch("factonio.trail._open", side_effect=locked) as failing:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    trail.log_decision("no_retry", db_path=db)
            self.assertEqual(failing.call_count, 1)

    def test_patched_public_functions_are_called_by_composites(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            db = home / "trail.db"
            trail.log_decision("seed", db_path=db)
            with mock.patch("factonio.trail.log_decision", side_effect=RuntimeError("boom")), \
                    self.assertLogs("factonio.trail", level="WARNING"):
                self.assertIsNone(trail.record_transition("x", db_path=db))
            with mock.patch("factonio.trail.query_decisions", return_value=["sentinel"]):
                self.assertEqual(trail.trail_payload(db_path=db)["decisions"], ["sentinel"])
            with mock.patch("factonio.trail.summarize_metric_snapshots", return_value={"sentinel": True}):
                self.assertEqual(trail.metrics_history_payload(db_path=db)["summary"], {"sentinel": True})
            fake_audit = {"findings": []}
            with mock.patch("factonio.trail.audit_trail_evidence", return_value=fake_audit) as audit:
                self.assertEqual(trail.query_decisions(signal="attention", db_path=db), [])
            audit.assert_called_once()

    def test_find_active_spawn_verify_fails_closed_on_a_non_regular_trail_db(self):
        from factonio import trail

        with isolated_hermes_home() as home:
            self.assertIsNone(trail.find_active_spawn_verify("acme/sample", 21, db_path=home / "absent.db"))
            (home / "dir.db").mkdir()
            (home / "dangling.db").symlink_to(home / "missing-target.db")
            for name in ("dir.db", "dangling.db"):
                with self.subTest(name=name), self.assertRaises(OSError):
                    trail.find_active_spawn_verify("acme/sample", 21, db_path=home / name)


def _imports(path: Path) -> set[str]:
    """Resolved relative-import targets of one `trail/*.py` file (`..x` -> `x`, `.x` -> `trail.x`)."""
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level:
            base = "trail" if node.level == 1 else ""
            mod = ".".join(p for p in (base, node.module or "") if p)
            if node.module is None:
                out.update(f"{base}.{a.name}" if base else a.name for a in node.names)
            else:
                out.add(mod)
    return out


class TestPackageLayering(unittest.TestCase):
    def test_submodules_import_only_layer0_config_and_lower_trail_modules(self):
        allowed_external = {"config.config", "foundation.vocabulary", "foundation.validators"}
        order = ["trail.store", "trail.live_progress", "trail.audit", "trail.decisions", "trail.snapshots", "trail.recall", "trail.render",
                 "trail.countersign", "trail.loosening_acceptance"]
        for name in SUBMODULES:
            deps = _imports(PLUGIN_ROOT / "src/factonio/trail" / f"{name}.py")
            internal = {d for d in deps if d.startswith("trail")}
            self.assertEqual(deps - internal - allowed_external, set(), name)
            self.assertNotIn("trail", deps, f"{name} must not import the facade package")
            mine = order.index(f"trail.{name}")
            self.assertTrue(all(order.index(d) < mine for d in internal), (name, internal))

    def test_monolith_is_gone(self):
        self.assertFalse((PLUGIN_ROOT / "trail.py").exists())
        for name in SUBMODULES:
            self.assertTrue((PLUGIN_ROOT / "src/factonio/trail" / f"{name}.py").is_file(), name)


class TestStandaloneNoSite(unittest.TestCase):
    def test_trail_imports_and_writes_under_python_dash_S(self):
        code = textwrap.dedent(
            """
            import importlib, json, sys, types
            from pathlib import Path
            root, db = sys.argv[1], Path(sys.argv[2])
            pkg = types.ModuleType("_factonio_eval_standalone")
            pkg.__path__ = [root]
            sys.modules["_factonio_eval_standalone"] = pkg
            trail = importlib.import_module("_factonio_eval_standalone.trail")
            importlib.import_module("_factonio_eval_standalone.evals.eval_skills")
            from _factonio_eval_standalone.trail import get_root_hermes_home_path, normalize_repo
            row = trail.log_decision("standalone", db_path=db)
            print(json.dumps({
                "id": row["id"],
                "rows": len(trail.query_decisions(db_path=db)),
                "facade": trail.store.facade() is trail,
                "repo": normalize_repo("Omnim-AI/Factonio"),
                "root_home": get_root_hermes_home_path is sys.modules["_factonio_eval_standalone.config.config"].get_root_hermes_home_path,
                "site": "site" in sys.modules,
                "hermes": sorted(m for m in sys.modules if m.startswith(("hermes", "yaml"))),
            }))
            """
        )
        with isolated_hermes_home() as home:
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            proc = subprocess.run(
                [sys.executable, "-S", "-c", code, str(PLUGIN_ROOT / "src" / "factonio"), str(home / "trail.db")],
                capture_output=True, text=True, timeout=60, env=env,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["rows"], 1)
        self.assertTrue(out["facade"])
        self.assertEqual(out["repo"], ["Omnim-AI/Factonio", "omnim-ai-factonio"])
        self.assertTrue(out["root_home"])
        self.assertFalse(out["site"])
        self.assertEqual(out["hermes"], [])


if __name__ == "__main__":
    unittest.main()
