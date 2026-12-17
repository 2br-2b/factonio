"""`orchestrator/` subpackage facade: public re-exports, legacy names, and call-time patch seams."""

from __future__ import annotations

import ast
import importlib
import shutil
import sys
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

SUBMODULES = (
    "common", "contracts", "guards", "start", "design", "build", "verify_cards", "mechanical_verify", "verify", "panel",
    "define_guardrails", "specialists", "pause", "pause_actions", "pause_owner", "pause_resume", "workstream_done",
    "verify_prior", "retry_limit",
)
SEAMS = {
    "run_mechanical_verify", "acceptance_file_path", "get_repo", "_format_impl_verification_contract",
    "_format_harness_section", "_closure_snapshot", "_mv_log", "render_recall_markdown", "load_panel_lanes",
    "summarize_panel", "expected_panel_lane_ids", "discover_harness", "auto_subscribe_task", "logger",
    "spawn_verification_pair", "needs_you_total",
}
# Legacy private name -> (owning submodule, public definition).
LEGACY_PRIVATE = {
    "_FAST_PATH_KEYS": ("verify_cards", "FAST_PATH_KEYS"),
    "_build_define_card": ("start", "build_define_card"),
    "_closure_snapshot": ("guards", "closure_snapshot"),
    "_completion_contract_for_repo": ("common", "completion_contract_for_repo"),
    "_contract_hooks_line": ("contracts", "contract_hooks_line"),
    "_contract_relpath": ("contracts", "contract_relpath"),
    "_contract_token": ("contracts", "contract_token"),
    "_discover_formal_contract_paths": ("contracts", "discover_formal_contract_paths"),
    "_enqueue_panel_attention": ("panel", "enqueue_panel_attention"),
    "_format_harness_section": ("verify_cards", "format_harness_section"),
    "_format_impl_verification_contract": ("contracts", "format_impl_verification_contract"),
    "_has_acceptance_file": ("verify_cards", "has_acceptance_file"),
    "_mv_log": ("mechanical_verify", "mv_log"),
    "_render_impl_repro_section": ("contracts", "render_impl_repro_section"),
    "_render_impl_verification_contract": ("contracts", "render_impl_verification_contract"),
    "_safe_inline_token": ("contracts", "safe_inline_token"),
}
# Public name -> owning submodule.
PUBLIC = {
    "BENCHMARK_MEASUREMENT_MANTRAS": "common", "BENCHMARK_PRE_OPT_QUESTIONS": "common",
    "FormalContractEntry": "contracts", "IMPL_PREFLIGHT_COMMANDS": "contracts", "RECALL_SECTION_MAX_CHARS": "start",
    "evaluate_verification_panel": "panel", "local_only_delivery_section": "common", "logger": "common",
    "mode_contract_section": "common", "run_mechanical_verification": "mechanical_verify",
    "run_mechanical_verify": "mechanical_verify", "spawn_design_card": "design", "spawn_build_card": "build",
    "spawn_verification_pair": "verify", "start_workstream": "start", "verification_gap_section": "common",
    "workstream_closure_status": "guards", "workstream_status": "panel",
    "pause_workstream": "pause_actions", "resume_workstream": "pause_resume", "pause_fields": "panel",
    "listed_paused": "panel", "detail_pause_fields": "panel",
}
# Names the former ``orchestrator.py`` imported from other factonio modules; still importable from the facade.
LEGACY_REEXPORTS = {
    "config.config": (
        "PLUGIN_ID", "WORKER_PROFILE", "WORKSTREAM_MODES", "acceptance_file_path", "design_dir_path", "get_repo",
        "get_root_hermes_home_path", "holdout_dir_path", "investigation_report_path", "kanban_spawn_lock",
        "list_repos", "load_settings", "repro_dir_path", "resolve_default_gate_verify_on_ci",
        "resolve_default_merge_method", "resolve_default_publish_policy", "resolve_design_provider",
        "resolve_gate_verify_on_ci", "resolve_phase_model", "resolve_publish_policy", "resolve_repo_max_retries",
        "resolve_rigor", "resolve_verify_panel", "run_data_dir", "spec_file_path",
    ),
    "verification.formal": (
        "build_mechanical_verify_evidence", "ci_pre_gate_required", "derive_fast_path_from_receipt",
        "evaluate_ci_pre_gate", "evaluate_verification_fast_path", "mechanical_verify_blocking_reasons",
        "validate_mechanical_verify_receipt",
    ),
    "foundation.git_cli": ("run_git",),
    "harness": (
        "DEFAULT_HOOK_TIMEOUT", "HARNESS_DIR_NAME", "HOOK_KINDS", "REQUIRED_SECTIONS", "VERIFY_MD_NAME",
        "discover_harness", "normalize_setup_receipt", "resolve_holdout_scope", "run_mechanical_verify_local",
    ),
    "metrics": ("capture_metrics_snapshot", "merged_prs_from_trail", "thread_cards", "workstream_modes_from_trail"),
    "foundation.store_kanban": (
        "auto_subscribe_task", "find_idempotent_task", "query_workstream_cards", "resolve_calling_session_id",
        "resolve_kanban_db_path",
    ),
    "summaries": ("enqueue_best_effort", "stable_unit_key", "unit_entity_key"),
    "trail": (
        "LiveCheckTracker", "contains_holdout_reference", "find_mechanical_verify_receipt", "log_decision",
        "query_decisions", "recall_decisions", "record_transition", "render_recall_markdown", "scrub_public",
    ),
    "foundation.validators": (
        "is_full_sha", "make_workstream", "require_clean_str", "safe_workstream_dirname", "stamp_token",
        "validate_branch_field", "validate_default_branch", "validate_full_sha", "validate_git_ref_name",
        "validate_pr_number", "validate_unit_slug",
    ),
    "verification.panel": (
        "BEHAVIOR_CHECK_MODE_FULL", "BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY", "aggregate_panel_verdicts",
        "card_targets", "check_unit_retry_budget", "evaluate_workstream_closure", "expected_panel_lane_ids",
        "load_panel_lanes", "parse_unit_slug", "parse_workstream_mode", "summarize_panel", "summarize_unit_retries",
        "valid_mechanical_checks_receipt",
    ),
    "foundation.vocabulary": ("MECHANICAL_VERIFY_DECISION", "canonical_glossary_phase"),
}
LEGACY_STDLIB = {
    "inspect": "inspect", "json": "json", "logging": "logging", "os": "os", "re": "re", "stat": "stat",
    "shlex": "shlex", "time": "time", "unicodedata": "unicodedata", "uuid": "uuid", "Path": "pathlib",
    "Any": "typing", "Callable": "typing", "Mapping": "typing", "Optional": "typing",
}
SENTINEL = "orchestrator-seam-reached"


def _tree(mod: str) -> ast.Module:
    return ast.parse((PLUGIN_ROOT / "src/factonio/orchestrator" / f"{mod}.py").read_text(encoding="utf-8"))


def _is_facade_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "facade"


class TestFacadeSurface(unittest.TestCase):
    def test_monolith_is_gone_and_every_submodule_stays_small(self):
        self.assertFalse((PLUGIN_ROOT / "orchestrator.py").exists())
        self.assertEqual(sorted(p.stem for p in (PLUGIN_ROOT / "src/factonio/orchestrator").glob("*.py")),
                         sorted((*SUBMODULES, "__init__")))
        for name in SUBMODULES:
            lines = (PLUGIN_ROOT / "src/factonio/orchestrator" / f"{name}.py").read_text(encoding="utf-8").count("\n")
            self.assertLess(lines, 600, name)

    def test_all_is_the_public_api_plus_legacy_reexports(self):
        from factonio import orchestrator

        reexports = {name for names in LEGACY_REEXPORTS.values() for name in names}
        self.assertEqual(len(PUBLIC), 23)
        self.assertEqual(len(reexports), 89)
        self.assertEqual(len(orchestrator.__all__), len(set(orchestrator.__all__)))
        # The former ``orchestrator.py`` had no ``__all__``: ``import *`` exported every public module name.
        self.assertEqual(set(orchestrator.__all__), set(PUBLIC) | reexports | set(LEGACY_STDLIB) | {"annotations"})
        self.assertEqual(len(orchestrator.__all__), 128)
        for name, sub in PUBLIC.items():
            owner = importlib.import_module(f"factonio.orchestrator.{sub}")
            target = "run_mechanical_verify" if name == "run_mechanical_verification" else name
            self.assertIs(getattr(orchestrator, name), getattr(owner, target), name)

    def test_legacy_reexports_are_the_source_objects(self):
        from factonio.config import config
        from factonio import orchestrator
        from factonio.foundation import validators
        from factonio.verification import panel as verification

        for module_name, names in LEGACY_REEXPORTS.items():
            source = importlib.import_module(f"factonio.{module_name}")
            for name in names:
                self.assertIs(getattr(orchestrator, name), getattr(source, name), name)
        self.assertIs(orchestrator.repro_dir_path, config.repro_dir_path)
        self.assertIs(orchestrator.aggregate_panel_verdicts, verification.aggregate_panel_verdicts)
        self.assertIs(orchestrator.make_workstream, validators.make_workstream)

    def test_star_import_and_stdlib_attributes(self):
        from factonio import orchestrator

        namespace: dict[str, Any] = {}
        exec("from factonio.orchestrator import *\nprobe = Path('.'), json.dumps({}), Any", namespace)
        self.assertEqual(set(namespace) - {"__builtins__", "probe"}, set(orchestrator.__all__))
        self.assertEqual(namespace["probe"], (Path("."), "{}", Any))
        self.assertIs(namespace["spawn_verification_pair"], orchestrator.spawn_verification_pair)
        self.assertIs(namespace["annotations"], __import__("__future__").annotations)
        self.assertEqual(len(LEGACY_STDLIB), 15)
        for name, module_name in LEGACY_STDLIB.items():
            module = importlib.import_module(module_name)
            expected = module if module.__name__ == name else getattr(module, name)
            self.assertIs(getattr(orchestrator, name), expected, name)
            self.assertIs(namespace[name], expected, name)
        self.assertEqual(orchestrator.logger.name, "factonio.orchestrator")

    def test_legacy_private_names_alias_their_submodule_definitions(self):
        from factonio import orchestrator

        self.assertEqual(len(LEGACY_PRIVATE), 16)
        for name, (sub, target) in LEGACY_PRIVATE.items():
            owner = importlib.import_module(f"factonio.orchestrator.{sub}")
            self.assertIs(getattr(orchestrator, name), getattr(owner, target), name)
        for name in SEAMS:
            self.assertTrue(hasattr(orchestrator, name), name)

    def test_facade_resolves_the_package(self):
        from factonio import orchestrator
        from factonio.orchestrator import common

        self.assertIs(common.facade(), orchestrator)


class TestSeamsGoThroughTheFacade(unittest.TestCase):
    """A bare seam name in a submodule binds at import time and escapes `mock.patch`."""

    def test_no_submodule_imports_or_reads_a_bare_seam(self):
        for mod in SUBMODULES:
            tree = _tree(mod)
            imported = sorted({
                a.asname or a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in n.names if (a.asname or a.name) in SEAMS
            })
            self.assertEqual(imported, [], mod)
            bare = sorted({
                n.id for n in ast.walk(tree)
                if isinstance(n, ast.Name) and n.id in SEAMS and isinstance(n.ctx, ast.Load)
            })
            self.assertEqual(bare, [], mod)

    def test_only_owners_bind_a_seam_definition(self):
        bound = {}
        for mod in SUBMODULES:
            for node in _tree(mod).body:
                names = [node.name] if isinstance(node, (ast.FunctionDef, ast.ClassDef)) else [
                    t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)
                ]
                for name in names:
                    if name in SEAMS:
                        bound.setdefault(name, []).append(mod)
        self.assertEqual(bound, {"logger": ["common"], "run_mechanical_verify": ["mechanical_verify"],
                                 "spawn_verification_pair": ["verify"]})

    def test_facade_attributes_are_seams_and_resolve_on_the_package(self):
        from factonio import orchestrator

        used: set[str] = set()
        for mod in SUBMODULES:
            nodes = list(ast.walk(_tree(mod)))
            derefs = [n for n in nodes if isinstance(n, ast.Attribute) and _is_facade_call(n.value)]
            used.update(n.attr for n in derefs)
            # every facade() call is dereferenced at its call site: no cached `pkg = facade()` binding
            self.assertEqual(sum(1 for n in nodes if _is_facade_call(n)), len(derefs), mod)
        self.assertEqual(used, SEAMS)
        for name in used:
            self.assertTrue(hasattr(orchestrator, name), name)


def _seam_error() -> RuntimeError:
    return RuntimeError(SENTINEL)


class TestSeamsReachEverySubmodule(unittest.TestCase):
    def test_get_repo_patch_reaches_every_entry_point(self):
        from factonio import orchestrator

        calls = {
            "start": lambda: orchestrator.start_workstream("acme/svc", "req"),
            "design": lambda: orchestrator.spawn_design_card("acme/svc", "t-seam"),
            "build": lambda: orchestrator.spawn_build_card("acme/svc", "t-seam", "U", "body"),
            "mechanical_verify": lambda: orchestrator.run_mechanical_verify("acme/svc", "t-seam", 1),
            "verify": lambda: orchestrator.spawn_verification_pair("acme/svc", "t-seam", 1),
        }
        with isolated_hermes_home(stores=True), mock.patch("factonio.orchestrator.get_repo", side_effect=_seam_error()) as seam:
            for sub, call in calls.items():
                with self.subTest(submodule=sub), self.assertRaisesRegex(RuntimeError, SENTINEL):
                    call()
        self.assertEqual(seam.call_count, len(calls))

    def test_closure_snapshot_patch_reaches_guards(self):
        from factonio import orchestrator

        closed = {"ok": True, "closed": True, "reason": "all_units_merged"}
        with mock.patch.object(orchestrator, "_closure_snapshot", return_value=(closed, [], {})):
            self.assertIs(orchestrator.workstream_closure_status("t-seam"), closed)
            with self.assertRaisesRegex(ValueError, "is closed"):
                orchestrator.guards.guard_closed_workstream("t-seam", None, False)

    def test_discover_harness_and_logger_patches_reach_contracts_and_verify_cards(self):
        from factonio import orchestrator

        with mock.patch("factonio.orchestrator.discover_harness", side_effect=OSError("boom")) as seam, \
                mock.patch("factonio.orchestrator.logger") as log:
            self.assertEqual(orchestrator._format_impl_verification_contract("/nonexistent"), "")
            self.assertEqual(orchestrator._format_harness_section("/nonexistent"), "")
        self.assertEqual(seam.call_count, 2)
        log.warning.assert_called_once()

    def test_format_harness_section_patch_reaches_verify_cards(self):
        from factonio import orchestrator

        with mock.patch.object(orchestrator, "_format_harness_section", return_value=SENTINEL) as seam:
            hint, section = orchestrator.verify_cards.verify_harness_hint("/nonexistent", None, None)
        self.assertEqual(section, SENTINEL)
        self.assertIn(SENTINEL, hint)
        seam.assert_called_once()

    def test_acceptance_file_path_patch_reaches_verify_cards(self):
        from factonio import orchestrator

        with isolated_hermes_home(stores=True) as home:
            missing = Path(home) / "absent" / "acceptance.md"
            with mock.patch("factonio.orchestrator.acceptance_file_path", return_value=missing) as seam:
                self.assertIsNone(orchestrator._has_acceptance_file("t-seam"))
        seam.assert_called_once_with("t-seam")

    def test_render_recall_and_logger_patches_reach_start(self):
        from factonio import orchestrator

        recall = {"ok": True, "items": [{"id": "d1"}]}
        with mock.patch.object(orchestrator.start, "recall_decisions", return_value=recall):
            with mock.patch("factonio.orchestrator.render_recall_markdown", return_value=SENTINEL):
                self.assertEqual(orchestrator.start.definition_recall(["acme/svc"], "req", "t-seam"), (SENTINEL, 1))
            with mock.patch("factonio.orchestrator.render_recall_markdown", return_value="see holdout/x"), \
                    mock.patch("factonio.orchestrator.logger") as log:
                self.assertEqual(orchestrator.start.definition_recall(["acme/svc"], "req", "t-seam"), ("", 0))
        log.warning.assert_called_once()

    def test_panel_seams_reach_panel(self):
        from factonio import orchestrator

        summary = {"panel_id": "p1", "consensus": "pending", "lanes": [], "created_at": 1}
        with mock.patch.object(orchestrator, "load_panel_lanes", return_value={"p1": [{"task_id": "x"}]}) as load, \
                mock.patch.object(orchestrator, "summarize_panel", return_value=summary) as summarize, \
                mock.patch.object(orchestrator, "expected_panel_lane_ids", return_value=None) as expected:
            res = orchestrator.evaluate_verification_panel(panel_id="p1", record_trail=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["panel_id"], res["recorded"], res["other_panel_ids"]), ("p1", False, []))
        for seam in (load, summarize, expected):
            seam.assert_called_once()

    def test_spawn_seams_reach_start_design_build_and_verify(self):
        from factonio import orchestrator
        from tests._mechanical_verify import skipped_mechanical_verify
        from tests.test_verify_panel import _register

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            with mock.patch("factonio.orchestrator.auto_subscribe_task", return_value=True) as sub, \
                    mock.patch("factonio.orchestrator.run_mechanical_verify", side_effect=skipped_mechanical_verify) as gate, \
                    mock.patch.object(orchestrator, "_format_impl_verification_contract", return_value="") as contract:
                started = orchestrator.start_workstream("acme/svc", "req", session_id="s")
                workstream = started["workstream"]
                orchestrator.spawn_design_card("acme/svc", workstream, session_id="s")
                orchestrator.spawn_build_card("acme/svc", workstream, "U", "body", session_id="s")
                pair = orchestrator.spawn_verification_pair("acme/svc", workstream, 5, session_id="s")
        gate.assert_called_once()
        contract.assert_called_once()
        subscribed = [c.args[1] for c in sub.call_args_list]
        self.assertEqual(len(subscribed), 5)
        self.assertEqual(subscribed[-2:], [pair["verify_code_task_id"], pair["verify_behavior_task_id"]])


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestMechanicalVerifyLogSeam(unittest.TestCase):
    def test_mv_log_patch_reaches_mechanical_verify(self):
        from factonio.orchestrator import run_mechanical_verify
        from tests._mechanical_verify import WORKSTREAM, _feature_repo, _register_repo

        with isolated_hermes_home(stores=True) as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            with mock.patch("factonio.orchestrator._mv_log", side_effect=_seam_error()) as seam:
                with self.assertRaisesRegex(RuntimeError, SENTINEL):
                    run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
        seam.assert_called_once()


class TestAlternatePackageRoot(unittest.TestCase):
    def test_facade_follows_the_package_it_was_imported_under(self):
        from factonio import orchestrator

        pkg_name = "_factonio_orchestrator_facade_probe"
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(PLUGIN_ROOT / "src" / "factonio")]
        sys.modules[pkg_name] = pkg
        try:
            alt = importlib.import_module(f"{pkg_name}.orchestrator")
            self.assertIsNot(alt, orchestrator)
            self.assertIs(alt.common.facade(), alt)
            self.assertIs(orchestrator.common.facade(), orchestrator)
            alt_closure = {"ok": True, "closed": False, "reason": "alt"}
            canonical = {"ok": True, "closed": False, "reason": "canonical"}
            with mock.patch.object(alt, "_closure_snapshot", return_value=(alt_closure, [], {})), \
                    mock.patch.object(orchestrator, "_closure_snapshot", return_value=(canonical, [], {})):
                self.assertIs(alt.workstream_closure_status("t-alt"), alt_closure)
                self.assertIs(orchestrator.workstream_closure_status("t-alt"), canonical)
        finally:
            for name in [m for m in sys.modules if m == pkg_name or m.startswith(pkg_name + ".")]:
                del sys.modules[name]


if __name__ == "__main__":
    unittest.main()
