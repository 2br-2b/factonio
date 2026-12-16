"""Harness schema v4 end to end: reserved hook kinds run as command hooks, `init` writes v4, v3 and v4 behave
identically at every v3+ predicate site, a live v2 harness fails closed, `harness migrate` upgrades v2/v3 -> v4 and an
added or widened gap waiver is gate loosening (the pure in-memory rules live in `tests/test_harness_schema_v4_core.py`)."""

from __future__ import annotations

import itertools
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import (
    _commit_all, _git, _harnessed_repo, _make_repo, approve_test_repo, as_v2_manifest, harness_cli,
)
from tests.test_harness_schema_v4_core import TOOLKIT, V2_RETIRED, WAIVERS, _report_hook, _v3

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import approval as ha
from factonio.harness import runtime as hr
from factonio.harness import schema as hs


def _manifest_path(repo: Path) -> Path:
    return repo / ".factonio" / "harness.json"


def _load(repo: Path) -> dict[str, Any]:
    return json.loads(_manifest_path(repo).read_text(encoding="utf-8"))


def _save(repo: Path, data: dict[str, Any]) -> None:
    _manifest_path(repo).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class TestSchemaV4Harness(unittest.TestCase):
    """Schema v4 end to end: reserved kinds run as command hooks, `init` writes v4 and `--force` keeps v4 fields."""

    def test_reserved_kinds_run_as_command_hooks_only_in_a_v4_harness(self) -> None:
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            self.assertEqual(data["schema_version"], 4)
            hooks = [*data["hooks"], {"name": "obs", "kind": "o11y_check", "command": "true"},
                     {"name": "flags", "kind": "flag_audit", "command": "false", "optional": True}]
            _save(repo, {**data, "hooks": hooks})
            _commit_all(repo, "reserved kinds")
            approve_test_repo(repo)
            res = check_harness(str(repo), run_hooks=True)
            self.assertTrue(res["ok"], res["errors"])
            by_name = {h["name"]: h for h in res["hook_results"]["results"]}
            self.assertEqual((by_name["obs"]["ok"], by_name["flags"]["ok"]), (True, False))
            _save(repo, {**data, "schema_version": 3, "hooks": hooks})
            res = check_harness(str(repo))
            self.assertFalse(res["ok"])
            self.assertIn("harness.json hooks[2].kind 'o11y_check' requires a schema_version 4 harness.json",
                          res["errors"])

    def test_verify_md_only_reserved_kinds_fail_closed_on_check_audit_and_show(self) -> None:
        from factonio.harness import audit_harness, check_harness, render_verify_md

        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            _manifest_path(repo).unlink()
            for kind in ("o11y_check", "flag_audit"):
                with self.subTest(kind=kind):
                    hooks = [*data["hooks"], {"name": "reserved", "kind": kind, "command": "true", "optional": True}]
                    (repo / ".factonio" / "verify.md").write_text(render_verify_md({**data, "hooks": hooks}),
                                                                  encoding="utf-8")
                    _commit_all(repo, f"verify.md-only {kind}")
                    want = f"hooks[2].kind '{kind}' requires a schema_version 4 harness.json"
                    res = check_harness(str(repo))
                    self.assertFalse(res["ok"])
                    self.assertTrue(any(want in e for e in res["errors"]), res["errors"])
                    audit = audit_harness(str(repo))
                    self.assertTrue(any(want in e for e in audit["manifest_errors"]), audit)
                    for verb in ("check", "audit"):
                        code, out, _ = run("harness", verb, str(repo), "--json")
                        self.assertEqual(code, 1, (verb, out))
                        self.assertIn(want, out, verb)
                    code, out, _ = run("harness", "show", str(repo), "--json")
                    self.assertEqual((code, json.loads(out)["hooks"][2]["kind"]), (0, kind))

    def test_init_writes_v4_and_force_keeps_toolkit_and_gap_waivers_verbatim(self) -> None:
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            md = (repo / ".factonio" / "verify.md").read_text(encoding="utf-8")
            self.assertIn("- Schema: `.factonio/harness.json` (schema_version 4)\n", md)
            data = _load(repo)
            self.assertEqual((data["schema_version"], data["stack"][0]), (4, "python"))
            _save(repo, {**data, "toolkit": TOOLKIT, "gap_waivers": WAIVERS})
            _commit_all(repo, "v4 fields")
            res = bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(res["written"], res)
            after = _load(repo)
            self.assertEqual((after["toolkit"], after["gap_waivers"]), (TOOLKIT, WAIVERS))
            self.assertEqual(json.dumps(after["gap_waivers"]), json.dumps(WAIVERS))
            self.assertEqual(check_harness(str(repo))["errors"], [])
            _save(repo, {**data, "toolkit": {"python": {"adopted": ["b", "a"]}}})
            with self.assertRaisesRegex(ValueError, "Refusing to regenerate over invalid setup fields: harness.json "
                                                    "toolkit"):
                bootstrap_verify_harness(str(repo), force=True)

    def test_force_keeps_declared_stack_packs_its_v4_fields_reference(self) -> None:
        from factonio.harness import bootstrap_verify_harness, check_harness

        toolkit = {"go": {"adopted": ["go-vet"]}, "js_ts": {"recommended": ["tsc"]}, "python": {"adopted": ["ruff"]}}
        waivers = [{"gap": "mutation", "reason": "no mutation tool", "stack": "go"},
                   {"gap": "property_test", "reason": "no fuzzing yet", "stack": "js_ts"}]
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            detected = data["stack"]
            self.assertNotIn("go", detected)
            _save(repo, {**data, "stack": [*detected, "go", "rust", "node"], "toolkit": toolkit, "gap_waivers": waivers})
            _commit_all(repo, "explicit packs")
            self.assertEqual(check_harness(str(repo))["errors"], [])
            dry = bootstrap_verify_harness(str(repo), force=True, dry_run=True)
            self.assertEqual(dry["manifest"]["stack"], [*detected, "go", "node"])
            self.assertEqual(json.loads(dry["harness_json_content"])["stack"], [*detected, "go", "node"])
            res = bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(res["written"], res)
            after = _load(repo)
            self.assertEqual((after["stack"], after["toolkit"], after["gap_waivers"]),
                             ([*detected, "go", "node"], toolkit, waivers))
            self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_force_keeps_a_generic_stack_its_v4_fields_reference(self) -> None:
        from factonio.harness import bootstrap_verify_harness, check_harness

        generic = {"toolkit": {"generic": {"adopted": ["make"]}},
                   "gap_waivers": [{"gap": "mutation", "reason": "no mutation tool", "stack": "generic"}]}
        run = harness_cli()
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            self.assertIn("python", data["stack"])
            base = {k: v for k, v in data.items() if k != "stack" and k not in hs.V4_ONLY_MANIFEST_KEYS}
            for (key, value), prior in itertools.product(generic.items(), (["github-actions"], [], "omitted")):
                with self.subTest(key=key, prior=prior):
                    _save(repo, {**base, key: value, **({} if prior == "omitted" else {"stack": prior})})
                    _commit_all(repo, f"generic {key} {prior}")
                    self.assertEqual(check_harness(str(repo))["errors"], [])
                    want = [] if prior == "omitted" else prior
                    files = {p: p.read_bytes() for p in (repo / ".factonio").iterdir()}
                    dry = bootstrap_verify_harness(str(repo), force=True, dry_run=True)
                    self.assertEqual((dry["manifest"]["stack"], dry["manifest"][key]), (want, value))
                    code, out, _ = run("harness", "init", str(repo), "--force", "--dry-run", "--json")
                    self.assertEqual((code, json.loads(out)["manifest"]["stack"]), (0, want), out)
                    self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, files)
                    code, out, _ = run("harness", "init", str(repo), "--force", "--json")
                    self.assertEqual((code, json.loads(out)["written"]), (0, True), out)
                    after = _load(repo)
                    self.assertEqual((after["stack"], after[key]), (want, value))
                    self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_force_refuses_unrepresentable_carried_metadata_without_writing(self) -> None:
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = _load(repo)
            _save(repo, {**data, "toolkit": {"generic": {"adopted": ["make"]}}})
            _commit_all(repo, "generic pack beside a concrete one")
            files = {p: p.read_bytes() for p in (repo / ".factonio").iterdir()}
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run), self.assertRaisesRegex(
                        ValueError, r"^Refusing to regenerate over invalid setup fields: harness.json toolkit\['generic'\] "
                                    r"is not an effective Stack Pack id"):
                    bootstrap_verify_harness(str(repo), force=True, dry_run=dry_run)
                self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, files)

    def test_force_refuses_an_invalid_assembled_manifest_without_writing(self) -> None:
        from factonio.harness import bootstrap_verify_harness, prove

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            files = {p: p.read_bytes() for p in (repo / ".factonio").iterdir()}
            with mock.patch.object(prove, "validate_manifest", return_value=["bad a", "bad b"]), \
                    self.assertRaisesRegex(ValueError, r"^Refusing to write an invalid harness.json: bad a; bad b$"):
                bootstrap_verify_harness(str(repo), force=True)
            self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, files)

    def test_force_refuses_an_explicit_malformed_prior_stack_beside_v4_fields(self) -> None:
        from factonio.harness import bootstrap_verify_harness

        run = harness_cli()
        generic_toolkit = {"toolkit": {"generic": {"adopted": ["make"]}}}
        generic_waiver = {"gap_waivers": [{"gap": "mutation", "reason": "r", "stack": "generic"}]}
        all_stacks_waiver = {"gap_waivers": [{"gap": "mutation", "reason": "r"}]}
        malformed = (None, 123, "python", ["make", 1])
        with isolated_hermes_home() as home:
            python_repo = _harnessed_repo(home)
            generic_repo = home / "generic"
            generic_repo.mkdir()
            _git(generic_repo, "init", "-q")
            (generic_repo / "README.md").write_text("docs\n", encoding="utf-8")
            self.assertTrue(bootstrap_verify_harness(str(generic_repo))["written"])
            _commit_all(generic_repo, "harness")
            self.assertEqual(_load(generic_repo)["stack"], [])
            cases = [(python_repo, None, fields) for fields in (generic_toolkit, generic_waiver)]
            cases += [(python_repo, ["python", 1], {"toolkit": {"python": {"adopted": ["ruff"]}}})]
            cases += [(generic_repo, stack, fields) for stack in (123, "python", ["make", 1])
                      for fields in (generic_toolkit, generic_waiver)]
            cases += [(repo, stack, all_stacks_waiver) for repo in (python_repo, generic_repo) for stack in malformed]
            for repo, stack, fields in cases:
                data = {k: v for k, v in _load(repo).items() if k not in hs.V4_ONLY_MANIFEST_KEYS}
                _save(repo, {**data, "stack": stack, **fields})
                files = {p: p.read_bytes() for p in (repo / ".factonio").iterdir()}
                for extra in (("--dry-run",), ()):
                    with self.subTest(repo=repo.name, stack=stack, fields=fields, extra=extra):
                        with self.assertRaisesRegex(ValueError, r"^Refusing to regenerate over invalid setup fields: "
                                                                r"harness.json `stack` must be a list of strings$"):
                            bootstrap_verify_harness(str(repo), force=True, dry_run=bool(extra))
                        code, out, err = run("harness", "init", str(repo), "--force", "--json", *extra)
                        self.assertEqual(code, 1, out)
                        self.assertNotIn("Traceback", err)
                        self.assertIn("`stack` must be a list of strings", out)
                        self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, files)
                _save(repo, data)

    def test_force_still_regenerates_a_malformed_stack_without_v4_fields(self) -> None:
        from factonio.harness import bootstrap_verify_harness, check_harness

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = {k: v for k, v in _load(repo).items() if k not in hs.V4_ONLY_MANIFEST_KEYS}
            for stack in (None, 123, ["python", 1]):
                with self.subTest(stack=stack):
                    _save(repo, {**data, "stack": stack})
                    self.assertTrue(bootstrap_verify_harness(str(repo), force=True)["written"])
                    self.assertEqual(_load(repo)["stack"], data["stack"])
                    self.assertEqual(check_harness(str(repo))["errors"], [])

    def test_init_refuses_malformed_v4_fields_under_an_unsupported_version_as_json(self) -> None:
        run = harness_cli()
        bad_fields = ({"toolkit": 123}, {"toolkit": [["x"]]}, {"gap_waivers": [123]}, {"gap_waivers": [None]},
                      {"gap_waivers": [{"gap": "mutation", "reason": "ok", "stack": ["python"]}]})
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            data = {k: v for k, v in _load(repo).items() if k not in hs.V3_ONLY_MANIFEST_KEYS}
            for version in ("4", 5, None, "omitted"):
                for bad in bad_fields:
                    manifest = {**data, **bad, "schema_version": version}
                    if version == "omitted":
                        del manifest["schema_version"]
                    _save(repo, manifest)
                    files = {p: p.read_bytes() for p in (repo / ".factonio").iterdir()}
                    for extra in (("--dry-run",), ()):
                        with self.subTest(version=version, bad=bad, extra=extra):
                            code, out, err = run("harness", "init", str(repo), "--force", "--json", *extra)
                            self.assertEqual(code, 1)
                            self.assertNotIn("Traceback", err)
                            payload = json.loads(out)
                            self.assertFalse(payload["ok"])
                            self.assertRegex(payload["error"], r"^Refusing to regenerate over invalid setup fields: "
                                                               r"harness.json schema_version must be ")
                            self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, files)


class TestDogfoodSchemaV4Harness(unittest.TestCase):
    """The committed `omnim-ai/factonio` harness dogfoods schema v4: its structure, formal and o11y gates are
    required, report through the host parsers, ship the bundled kits verbatim and `verify.md` is its exact render."""

    def setUp(self) -> None:
        self.factonio = PLUGIN_ROOT / ".factonio"
        self.manifest = json.loads((self.factonio / "harness.json").read_text(encoding="utf-8"))
        self.hooks = {h["name"]: h for h in self.manifest["hooks"]}

    def test_report_hooks_are_required_v4_gates_and_build_is_regenerable(self) -> None:
        self.assertEqual(self.manifest["schema_version"], 4)
        self.assertEqual(hs.validate_manifest(self.manifest), [])
        reported = {n: (h["kind"], h["optional"], h["report"]) for n, h in self.hooks.items() if "report" in h}
        self.assertEqual(reported, {
            "python-file-structure": ("static_check", False, {"parser": "sarif", "path": "build/factonio/structure.sarif"}),
            "desktop-structure": ("static_check", False, {"parser": "sarif", "path": "build/factonio/structure-js.sarif"}),
            "o11y-traces": ("o11y_check", False, {"parser": "otel_traces", "path": "build/factonio/o11y/spans.json",
                                                  "required_attributes": ["service.name", "factonio.phase"]}),
        })
        self.assertIn("build", self.manifest["regenerable_dirs"])

    def test_desktop_suite_runs_once_and_tests_remain_required(self) -> None:
        from factonio.harness.gaps import hook_categories

        desktop = [h for h in self.manifest["hooks"] if h["command"] == "bun run desktop:test"]
        self.assertEqual([(h["name"], h["kind"], h["optional"]) for h in desktop],
                         [("desktop-property-tests", "property_test", False)])
        self.assertNotIn("tests-js", self.hooks)
        self.assertIn("tests", hook_categories(self.hooks["tests-python"]))
        self.assertIs(self.hooks["tests-python"]["optional"], False)

    def test_publish_merge_formal_spec_and_its_sensitivity_probe(self) -> None:
        hook = self.hooks["publish-merge-formal"]
        self.assertEqual((hook["kind"], hook["optional"], hook["command"], hook["covers"], hook["trace_config"]), (
            "formal_spec", False, "python3 tools/formal_trace_check.py --spec publish-merge --json",
            ["src/factonio/verification/land_gate.py"], ".factonio/formal/publish_merge_trace.json"))
        self.assertIn("--spec .factonio/formal/publish_merge_broken.qnt --module publish_merge_broken",
                      hook["mutation_proof"]["command"])
        self.assertEqual(hook["mutation_proof"]["exit_code"], 1)
        probe = {p["name"]: p for p in self.manifest["sensitivity_probes"]}["publish-merge-trace-sensitivity"]
        self.assertIn("--trace .factonio/formal/publish_merge_invalid_trace.jsonl", probe["negative_command"])
        self.assertTrue((self.factonio / "formal" / "publish_merge_invalid_trace.jsonl").is_file())

    def test_structure_kit_matches_the_bundled_templates(self) -> None:
        templates = PLUGIN_ROOT / "src" / "factonio" / "harness" / "templates"
        for name in ("structure_check.py", "oxlint-structure.json"):
            self.assertEqual((self.factonio / name).read_bytes(), (templates / name).read_bytes(), name)
        config = json.loads((self.factonio / "structure.json").read_text(encoding="utf-8"))
        self.assertEqual((config["max_file_loc"], config["include"]),
                         (1000, ["src/factonio/**/*.py", "dashboard/**/*.py", "tools/**/*.py"]))
        self.assertIn("src/factonio/harness/templates/**", config["exclude"])

    def test_verify_md_is_the_exact_render_of_harness_json(self) -> None:
        from factonio.harness import render_verify_md

        self.assertEqual((self.factonio / "verify.md").read_text(encoding="utf-8"), render_verify_md(self.manifest))


class TestV3AndV4BehaveIdentically(unittest.TestCase):
    """Every "has v3 features" site goes through `is_v3_plus_manifest`, so a v4 manifest keeps every v3 gate."""

    def _twins(self) -> tuple[dict[str, Any], dict[str, Any]]:
        v3 = _v3(stack=["python"], runtime={"runner": "mise", "config_file": "mise.toml", "tools": ["python@3.12"]},
                 setup_steps=[{"cwd": ".", "argv": ["uv", "sync"]}], cache_env={"UV_CACHE_DIR": "{cache_dir}/uv"},
                 dep_cache={}, hooks=[_report_hook()])
        return v3, {**v3, "schema_version": 4}

    def test_every_predicate_site_agrees(self) -> None:
        from factonio.harness.loosening import canonical_dep_cache
        from factonio.orchestrator.contracts import contract_runtime_lines

        v3, v4 = self._twins()
        self.assertEqual((hs.validate_manifest(v3), hs.validate_manifest(v4)), ([], []))
        md = "## Doctor\n\n```bash\ntrue\n```\n"
        self.assertEqual(ha.compute_harness_command_digest(v3, md), ha.compute_harness_command_digest(v4, md))
        self.assertTrue(ha.declares_v3_execution(v4))
        self.assertIn("runtime", ha.compute_harness_command_digest(v4)[1])
        self.assertEqual(canonical_dep_cache(v3), canonical_dep_cache(v4))
        self.assertIsNotNone(canonical_dep_cache(v4))
        self.assertEqual(contract_runtime_lines(v3), contract_runtime_lines(v4))
        self.assertTrue(contract_runtime_lines(v4))
        self.assertEqual(hr.effective_stack_metadata(v3), hr.effective_stack_metadata(v4))
        self.assertTrue(hr.effective_stack_metadata(v4)["cache_env"])
        self.assertEqual(hr.effective_pack_dep_trees(v3), hr.effective_pack_dep_trees(v4))
        self.assertEqual((hs.hook_report_version_errors(v3, v3["hooks"]), hs.hook_report_version_errors(v4, v4["hooks"])),
                         ([], []))
        self.assertEqual(hs.version_key_errors(v3), hs.version_key_errors(v4))
        v2 = {**v3, "schema_version": 2}
        self.assertNotEqual(hs.hook_report_version_errors(v2, v2["hooks"]), [])
        self.assertEqual(contract_runtime_lines(v2), [])


class TestMigrateToV4(unittest.TestCase):
    """`migrate_manifest` and `harness migrate` upgrade v2 and v3 to v4, keeping every key verbatim and in order."""

    def _v3_repo(self, home: Path) -> Path:
        repo = _harnessed_repo(home)
        _save(repo, {**{k: v for k, v in _load(repo).items() if k not in hs.V4_ONLY_MANIFEST_KEYS}, "schema_version": 3})
        md = repo / ".factonio" / "verify.md"
        md.write_text(md.read_text(encoding="utf-8").replace("(schema_version 4)", "(schema_version 3)"),
                      encoding="utf-8")
        _commit_all(repo, "v3 harness")
        approve_test_repo(repo)
        return repo

    def test_v3_migration_keeps_the_approval_and_reports_no_loosening(self) -> None:
        from factonio import trail
        from factonio.harness import check_harness, detect_harness_gate_loosening, migrate_harness

        with isolated_hermes_home() as home:
            repo = self._v3_repo(home)
            base, before = _git(repo, "rev-parse", "HEAD"), _load(repo)
            code, out, _ = harness_cli()("harness", "migrate", str(repo), "--dry-run", "--json")
            dry = json.loads(out)
            self.assertEqual(code, 0)
            self.assertEqual({k: dry[k] for k in ("from_schema_version", "schema_version", "already_current",
                                                  "changed", "written", "converted_setup_command",
                                                  "approval_reminder")},
                             {"from_schema_version": 3, "schema_version": 4, "already_current": False,
                              "changed": True, "written": False, "converted_setup_command": False,
                              "approval_reminder": None})
            self.assertEqual(dry["hooks"], ["arch", "props"])
            self.assertEqual(list(dry["manifest"].items()), list({**before, "schema_version": 4}.items()))
            code, out, _ = harness_cli()("harness", "migrate", str(repo), "--dry-run")
            self.assertEqual((code, out.splitlines()[0]),
                             (0, "WOULD MIGRATE: svc harness schema_version 3 -> 4"))
            self.assertEqual(_load(repo), before)
            res = migrate_harness(str(repo), workstream="ws-v4")
            self.assertTrue(res["written"])
            self.assertEqual(_load(repo), {**before, "schema_version": 4})
            self.assertIn("(schema_version 4)", (repo / ".factonio" / "verify.md").read_text(encoding="utf-8"))
            row = [r for r in trail.query_decisions(limit=50) if r["decision"] == "harness_migrate"][0]
            self.assertEqual((row["evidence"]["from_schema_version"], row["evidence"]["schema_version"]), (3, 4))
            self.assertIn("from schema_version 3 to 4", row["why"])
            self.assertEqual(detect_harness_gate_loosening(repo, base)["findings"], [])
            res = check_harness(str(repo), run_hooks=True)
            self.assertTrue(res["ok"], res["errors"])
            code, out, _ = harness_cli()("harness", "migrate", str(repo))
            self.assertEqual((code, out.strip()), (0, "OK: svc harness is already schema_version 4 "
                                                       "(nothing written)"))

    def test_v1_or_invalid_manifest_writes_nothing_and_exits_1(self) -> None:
        with isolated_hermes_home() as home:
            repo = self._v3_repo(home)
            for bad in ({**_load(repo), "schema_version": 1}, {**_load(repo), "toolkit": TOOLKIT}):
                with self.subTest(version=bad["schema_version"]):
                    _save(repo, bad)
                    before = _manifest_path(repo).read_bytes()
                    code, out, _ = harness_cli()("harness", "migrate", str(repo), "--json")
                    self.assertEqual(code, 1)
                    self.assertIn("cannot migrate an invalid harness.json", json.loads(out)["error"])
                    self.assertEqual(_manifest_path(repo).read_bytes(), before)


class TestSchemaV2Retired(unittest.TestCase):
    """A live schema v2 manifest fails closed on every surface before anything runs, while `harness migrate` still
    upgrades it and a committed v2 base still compares cleanly against its v4 migration."""

    def _v2_repo(self, home: Path) -> tuple[Path, Path, str]:
        """``(repo, marker dir, v2 commit)``: a committed live v2 harness whose setup, Doctor and hook drop markers."""
        from factonio.harness import bootstrap_verify_harness

        marks = home / "marks"
        marks.mkdir()
        repo = _make_repo(home)
        bootstrap_verify_harness(str(repo), hooks=[
            {"name": "arch", "kind": "architecture", "command": f"touch {marks / 'hook'}"}])
        path = repo / ".factonio" / "harness.json"
        manifest = as_v2_manifest(json.loads(path.read_text(encoding="utf-8")),
                                  setup_command=[sys.executable, "-c", f"open({str(marks / 'setup')!r}, 'w')"])
        manifest["phases"]["doctor"] = [f"touch {marks / 'doctor'}"]
        path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return repo, marks, _commit_all(repo, "live v2 harness")

    def test_live_v2_fails_closed_on_every_surface_before_anything_runs(self):
        from factonio import harness

        with isolated_hermes_home() as home:
            repo, marks, _ = self._v2_repo(home)
            self.assertEqual(harness.discover_harness(repo)["schema_error"], V2_RETIRED)
            chk = harness.check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)
            self.assertEqual((chk["valid"], chk["ok"], chk["doctor"], chk["hook_results"]), (False, False, None, None))
            self.assertIn(V2_RETIRED, chk["errors"])
            self.assertIn(V2_RETIRED, harness.audit_harness(str(repo))["manifest_errors"])
            for verb in ("check", "audit"):
                code, out, _ = harness_cli()("harness", verb, str(repo), "--json")
                self.assertEqual(code, 1, (verb, out))
                self.assertIn(V2_RETIRED, out, verb)
            code, out, _ = harness_cli()("harness", "show", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["schema_error"]), (0, V2_RETIRED))
            code, out, _ = harness_cli()("harness", "run-mechanical-checks", str(repo), "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"]), (1, False), payload)
            self.assertIn(V2_RETIRED, out)
            with self.assertRaisesRegex(ValueError, "schema_version 2 is retired"):
                harness.run_harness_hooks(repo)
            with self.assertRaisesRegex(ValueError, "Refusing to regenerate over a deprecated harness: harness.json "
                                                    "schema_version 2 is retired"):
                harness.bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(harness.summarize_harness_readonly(repo)["has_manifest_error"])
            self.assertEqual(sorted(p.name for p in marks.iterdir()), [], "no setup, Doctor or hook ran")

    def test_migrate_still_upgrades_v2_and_the_committed_v2_base_compares_clean(self):
        from factonio.harness import check_harness, detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo, _, base = self._v2_repo(home)
            before = (repo / ".factonio" / "harness.json").read_bytes()
            code, out, _ = harness_cli()("harness", "migrate", str(repo), "--dry-run", "--json")
            dry = json.loads(out)
            self.assertEqual((code, dry["from_schema_version"], dry["schema_version"], dry["written"],
                              dry["converted_setup_command"]), (0, 2, 4, False, True))
            self.assertIsInstance(dry["approval_reminder"], str)
            self.assertEqual((repo / ".factonio" / "harness.json").read_bytes(), before)
            self.assertNotIn("setup_command", dry["manifest"])
            path = repo / ".factonio" / "harness.json"
            path.write_text(json.dumps(dry["manifest"], indent=2), encoding="utf-8")
            gate = detect_harness_gate_loosening(repo, base)
            self.assertEqual((gate["checked"], gate["loosened"], gate["findings"]), (True, False, []))
            chk = check_harness(str(repo), base_ref=base)
            self.assertTrue(chk["valid"], chk["errors"])
            for label, mutate in (("removed", lambda m: m["hooks"].pop(0)),
                                  ("downgraded", lambda m: m["hooks"][0].update(optional=True)),
                                  ("setup dropped", lambda m: m.pop("setup_steps"))):
                with self.subTest(label=label):
                    changed = json.loads(json.dumps(dry["manifest"]))
                    mutate(changed)
                    path.write_text(json.dumps(changed, indent=2), encoding="utf-8")
                    self.assertTrue(detect_harness_gate_loosening(repo, base)["loosened"], label)


SECRET_REASON = "SECRET-REASON-TEXT"
STACKS = ["python", "go"]
MUT_PY = {"gap": "mutation", "reason": SECRET_REASON, "stack": "python", "paths": ["src/secret-glob/**", "lib/**"]}
FORMAL_ALL = {"gap": "formal_spec", "reason": SECRET_REASON}
MUT_GENERIC = {"gap": "mutation", "reason": SECRET_REASON, "stack": "generic"}


class TestGapWaiverGateLoosening(unittest.TestCase):
    """`gap_waiver_loosening`: adding or widening a waiver vs its covering committed waiver is gate loosening;
    removing or narrowing one, or editing only `reason`, is not; findings never echo `reason` or `paths`."""

    @staticmethod
    def _findings(base: Any, live: Any) -> list[tuple[str, str]]:
        from factonio.harness.loosening import canonical_gap_waivers, gap_waiver_loosening

        def canon(value: Any) -> Any:
            return canonical_gap_waivers({} if value == "absent" else {"stack": STACKS, "gap_waivers": value})

        return gap_waiver_loosening(canon(base), canon(live))

    def test_adds_retargets_and_widenings_are_loosening(self):
        all_stacks = {k: v for k, v in MUT_PY.items() if k != "stack"}
        cases = {
            "add to none": ("absent", [FORMAL_ALL], [("formal_spec", "adds gap waiver 'formal_spec'")]),
            "add": ([FORMAL_ALL], [FORMAL_ALL, MUT_PY], [("mutation@python", "adds gap waiver 'mutation@python'")]),
            "retarget gap": ([MUT_PY], [{**MUT_PY, "gap": "code_health"}],
                             [("code_health@python", "adds gap waiver 'code_health@python'")]),
            "retarget stack": ([MUT_PY], [{**MUT_PY, "stack": "go"}], [("mutation@go", "adds gap waiver 'mutation@go'")]),
            "drop stack": ([MUT_PY], [{k: v for k, v in MUT_PY.items() if k != "stack"}],
                           [("mutation", "adds gap waiver 'mutation'")]),
            "widen glob": ([MUT_PY], [{**MUT_PY, "paths": [*MUT_PY["paths"], "src/**"]}],
                           [("mutation@python", "widens the paths of gap waiver 'mutation@python'")]),
            "remove paths": ([MUT_PY], [{k: v for k, v in MUT_PY.items() if k != "paths"}],
                             [("mutation@python", "widens the paths of gap waiver 'mutation@python'")]),
            "invalid live": ([MUT_PY], [{**MUT_PY, "gap": "custom"}], [("gap_waivers", "edits the committed gap_waivers")]),
            "invalid base": ("not-a-list", [MUT_PY], [("gap_waivers", "edits the committed gap_waivers")]),
            "unknown stack": ([MUT_PY], [{**MUT_PY, "stack": "untrusted-secret"}],
                              [("gap_waivers", "edits the committed gap_waivers")]),
            "null live": ("absent", None, [("gap_waivers", "edits the committed gap_waivers")]),
            "narrow to stack, widen": ([all_stacks], [{**MUT_PY, "paths": ["other/**"]}],
                                       [("mutation@python", "widens the paths of gap waiver 'mutation@python'")]),
        }
        for label, (base, live, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(self._findings(base, live), expected)

    def test_removals_narrowings_and_reason_edits_are_not_loosening(self):
        all_stacks = {k: v for k, v in MUT_PY.items() if k != "stack"}
        cases = {
            "unchanged": ([MUT_PY, FORMAL_ALL], [FORMAL_ALL, MUT_PY]),
            "remove waiver": ([MUT_PY, FORMAL_ALL], [FORMAL_ALL]),
            "remove all": ([MUT_PY], "absent"),
            "remove an invalid list": ("not-a-list", "absent"),
            "narrow paths": ([MUT_PY], [{**MUT_PY, "paths": ["lib/**"]}]),
            "add paths to an all-paths waiver": ([FORMAL_ALL], [{**FORMAL_ALL, "paths": ["x/**"]}]),
            "narrow all-stacks to stack": ([all_stacks], [MUT_PY]),
            "narrow all-stacks to stack and paths": ([all_stacks], [{**MUT_PY, "paths": ["lib/**"]}]),
            "all-paths all-stacks to stack": ([FORMAL_ALL], [{**FORMAL_ALL, "stack": "python", "paths": ["a/**"]}]),
            "reason only": ([MUT_PY], [{**MUT_PY, "reason": "another reason"}]),
            "same invalid": ("not-a-list", "not-a-list"),
        }
        for label, (base, live) in cases.items():
            with self.subTest(label):
                self.assertEqual(self._findings(base, live), [])

    def test_canonical_gap_waivers(self):
        from factonio.harness.loosening import canonical_gap_waivers

        self.assertEqual(canonical_gap_waivers(None), [])
        self.assertEqual(canonical_gap_waivers({"schema_version": 3}), [])
        self.assertEqual(canonical_gap_waivers({"stack": STACKS, "gap_waivers": [MUT_PY, FORMAL_ALL]}),
                         [{"gap": "formal_spec"}, {"gap": "mutation", "stack": "python", "paths": MUT_PY["paths"]}])
        self.assertEqual(canonical_gap_waivers({"gap_waivers": [FORMAL_ALL]}), [{"gap": "formal_spec"}])
        for bad in (None, [], "x", [None], [{"gap": "mutation"}], [{**MUT_PY, "stack": None}], [MUT_PY, MUT_PY],
                    [FORMAL_ALL, {**FORMAL_ALL, "stack": "python"}], [{**MUT_PY, "paths": [".factonio/**"]}],
                    [{**MUT_PY, "stack": "untrusted-secret"}], [{**MUT_PY, "stack": ""}], [{**MUT_PY, "stack": "rust"}]):
            with self.subTest(bad=bad):
                canon = canonical_gap_waivers({"stack": STACKS, "gap_waivers": bad})
                self.assertIsInstance(canon, tuple)
                self.assertEqual(canon[0], "invalid")
        # Only the manifest's effective Stack Packs count; a malformed `stack` fails closed.
        for stack in (["go"], None, "python", ["python", 1]):
            with self.subTest(stack=stack):
                manifest = {"gap_waivers": [MUT_PY], **({} if stack is None else {"stack": stack})}
                self.assertEqual(canonical_gap_waivers(manifest)[0], "invalid")
        # An explicit `"stack": null` is malformed, unlike an omitted `stack` (the generic fallback).
        for waiver in (FORMAL_ALL, MUT_GENERIC):
            with self.subTest(null_stack=waiver):
                self.assertEqual(canonical_gap_waivers({"stack": None, "gap_waivers": [waiver]})[0], "invalid")
                self.assertIsInstance(canonical_gap_waivers({"gap_waivers": [waiver]}), list)

    @staticmethod
    def _repo(home: Path, waivers: Any) -> tuple[Path, str]:
        repo = _harnessed_repo(home)
        _save(repo, {**_load(repo), "stack": ["python"], "gap_waivers": waivers})
        return repo, _commit_all(repo, "waivers")

    def test_check_audit_and_mechanical_checks_block_an_added_or_widened_waiver(self):
        from factonio.harness import audit_harness, check_harness

        with isolated_hermes_home() as home:
            repo, base = self._repo(home, [MUT_PY])
            self.assertTrue(check_harness(str(repo))["ok"])
            run = harness_cli()
            _save(repo, {**_load(repo), "gap_waivers": [{**MUT_PY, "paths": [*MUT_PY["paths"], "src/**"]}, FORMAL_ALL]})
            short = base[:12]
            expected = [f"Gate loosening: harness.json widens the paths of gap waiver 'mutation@python' (vs {short})",
                        f"Gate loosening: harness.json adds gap waiver 'formal_spec' (vs {short})"]
            chk = check_harness(str(repo))
            gate = chk["gate_loosening"]
            self.assertEqual((chk["ok"], gate["loosened"], gate["loosened_gap_waivers"]),
                             (False, True, ["formal_spec", "mutation@python"]))
            self.assertEqual(sorted(gate["findings"]), sorted(expected))
            audit = audit_harness(str(repo))
            self.assertEqual(audit["gate_loosening"]["loosened_gap_waivers"], ["formal_spec", "mutation@python"])
            recs = [r for r in audit["recommendations"] if "gap waiver" in r]
            self.assertEqual(len(recs), 1, audit["recommendations"])
            for needle in ("`formal_spec`, `mutation@python`", "factonio_log_decision", "spec authorization",
                           "removing the waiver clears the Gate Loosening finding"):
                self.assertIn(needle, recs[0])

            code, out, _ = run("harness", "check", str(repo))
            self.assertEqual(code, 1)
            for line in expected:
                self.assertIn(f"Error: {line}", out)
            code, out, _ = run("harness", "audit", str(repo), "--base", "HEAD")
            self.assertEqual(code, 1)
            for line in expected:
                self.assertIn(f"Warning: {line}", out)
            self.assertIn("factonio_log_decision", out)
            _commit_all(repo, "loosen waivers")
            approve_test_repo(repo)
            code, out, _ = run("harness", "run-mechanical-checks", str(repo), "--base", base, "--json")
            payload = json.loads(out)
            self.assertEqual((code, payload["ok"]), (1, False))
            for line in expected:
                self.assertIn(line, payload["errors"])
            surfaced = [*chk["errors"], *audit["warnings"], *audit["recommendations"], *payload["errors"]]
            for secret in (SECRET_REASON, "secret-glob"):
                self.assertFalse([line for line in surfaced if secret in line], secret)

    def test_a_tightened_waiver_list_is_clean_and_absent_waivers_add_no_recommendation(self):
        from factonio.harness import audit_harness, check_harness

        with isolated_hermes_home() as home:
            repo, _ = self._repo(home, [MUT_PY, FORMAL_ALL])
            _save(repo, {**_load(repo), "gap_waivers": [{**MUT_PY, "paths": ["lib/**"], "reason": "narrowed"}]})
            chk = check_harness(str(repo))
            self.assertEqual((chk["ok"], chk["gate_loosening"]["loosened_gap_waivers"]), (True, []), chk["errors"])
            audit = audit_harness(str(repo))
            self.assertFalse(any("gap waiver" in r for r in audit["recommendations"]), audit["recommendations"])

    def test_a_committed_null_stack_is_an_invalid_base_unlike_an_omitted_one(self):
        from factonio.harness import check_harness

        for committed, ok in (({"stack": None}, False), ({}, True)):
            with self.subTest(committed=committed), isolated_hermes_home() as home:
                repo = _harnessed_repo(home)
                manifest = {k: v for k, v in _load(repo).items() if k != "stack" and k not in hs.V4_ONLY_MANIFEST_KEYS}
                _save(repo, {**manifest, **committed, "gap_waivers": [MUT_GENERIC]})
                base = _commit_all(repo, "generic waiver")
                _save(repo, {**manifest, "stack": [], "gap_waivers": [{**MUT_GENERIC, "reason": "edited"}]})
                chk = check_harness(str(repo))
                expected = [] if ok else [f"Gate loosening: harness.json edits the committed gap_waivers (vs {base[:12]})"]
                self.assertEqual((chk["ok"], chk["gate_loosening"]["findings"]), (ok, expected), chk["errors"])

    def test_an_unknown_waiver_stack_is_an_edit_that_never_echoes_it(self):
        from factonio.harness import audit_harness, check_harness

        with isolated_hermes_home() as home:
            repo, base = self._repo(home, [MUT_PY])
            for stack in ("untrusted-secret", "go"):
                with self.subTest(stack=stack):
                    _save(repo, {**_load(repo), "gap_waivers": [{**MUT_PY, "stack": stack}]})
                    chk = check_harness(str(repo))
                    gate = chk["gate_loosening"]
                    self.assertEqual((chk["ok"], gate["loosened_gap_waivers"]), (False, ["gap_waivers"]))
                    self.assertEqual(gate["findings"],
                                     [f"Gate loosening: harness.json edits the committed gap_waivers (vs {base[:12]})"])
                    recs = [r for r in audit_harness(str(repo))["recommendations"] if "gap waiver" in r]
                    self.assertEqual(len(recs), 1, recs)
                    for needle in ("`gap_waivers` in harness.json was edited", "invalid or non-canonical",
                                   "factonio_log_decision", "clears the Gate Loosening finding"):
                        self.assertIn(needle, recs[0])
                    self.assertNotIn("were added or widened", recs[0])
                    if stack == "untrusted-secret":
                        self.assertFalse([line for line in [*chk["errors"], *recs] if stack in line])


def _tree(repo: Path) -> dict[str, bytes]:
    return {str(p.relative_to(repo)): p.read_bytes() for p in sorted(repo.rglob("*")) if p.is_file()}


class TestAuditGapReport(unittest.TestCase):
    """`harness audit`'s advisory `gap_report` end to end (the pure rules live in `tests/test_harness_gap_report.py`)."""

    def test_honored_and_unhonored_waivers_text_json_and_read_only(self):
        from factonio.harness import audit_harness

        honored = {"gap": "mutation", "reason": "HONORED-REASON", "stack": "python"}
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _save(repo, {**_load(repo), "gap_waivers": [honored]})
            _commit_all(repo, "waiver")
            approve_test_repo(repo)
            clean = audit_harness(str(repo), record_trail=False)
            report = clean["gap_report"]
            self.assertEqual((clean["severity"], report["harness_present"], report["manifest_schema_version"],
                              report["stacks"], report["unhonored_waivers"]), ("clean", True, 4, ["python"], []))
            by_cat = {c["category"]: c for c in report["categories"]}
            self.assertEqual((by_cat["architecture"]["status"], by_cat["architecture"]["hooks"]), ("gated", ["arch"]))
            self.assertEqual(by_cat["mutation"]["waivers"], [{"label": "mutation@python", "gap": "mutation",
                                                             "stack": "python", "paths": None,
                                                             "reason": "HONORED-REASON"}])
            self.assertEqual((by_cat["mutation"]["status"], by_cat["tests"]["status"]), ("waived", "gap"))
            self.assertEqual(audit_harness(str(repo), record_trail=False)["gap_report"], report)

            _save(repo, {**_load(repo), "gap_waivers": [honored, {"gap": "code_health", "reason": SECRET_REASON}]})
            before = (_tree(repo), _git(repo, "status", "--porcelain", "--ignored"))
            code, out, _ = harness_cli()("harness", "audit", str(repo))
            self.assertEqual(code, 1)
            self.assertIn("  gap_report: 3 gap(s), 0 optional-only, 1 waived, 2 gated, 0 planned (advisory, "
                          "non-blocking)\n  gap: static_check (actions: scaffold, waive)\n  gap: tests (actions: "
                          "scaffold)\n  gap: code_health (actions: scaffold, waive)\n  waived: mutation "
                          "[mutation@python]: HONORED-REASON\n  toolkit: python static_check scaffold: - -> mypy, ruff\n",
                          out)
            self.assertNotIn("  planned: ", out)  # both Phase 2 kinds are delivered
            self.assertIn("  Warning: Gate loosening", out)
            code, raw, _ = harness_cli()("harness", "audit", str(repo), "--json")
            payload = json.loads(raw)
            self.assertEqual((code, payload["severity"], payload["gap_report"]["unhonored_waivers"]),
                             (1, "stale", ["code_health"]))
            self.assertEqual((before[0], before[1]), (_tree(repo), _git(repo, "status", "--porcelain", "--ignored")))
            for text in (out, raw):
                self.assertNotIn(SECRET_REASON, text)

    def test_missing_and_malformed_harnesses_still_carry_the_report(self):
        from factonio.harness import audit_harness

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            missing = audit_harness(str(repo), record_trail=False)
            report = missing["gap_report"]
            self.assertEqual((missing["severity"], report["harness_present"], report["manifest_schema_version"],
                              report["stacks"], report["summary"]["gap"]), ("missing", False, None, ["python"], 6))
            (repo / "package.json").write_text('{"devDependencies": {"playwright": "1"}}', encoding="utf-8")
            with mock.patch("factonio.harness.storage.probe_cow", side_effect=AssertionError("no CoW probe")):
                advisories = audit_harness(str(repo), record_trail=False)["gap_report"]["storage_advisories"]
            self.assertEqual(advisories, ["playwright_browsers_cache_opt_in"])
            harnessed = _harnessed_repo(home / "h")
            _manifest_path(harnessed).write_text("{not json", encoding="utf-8")
            broken = audit_harness(str(harnessed), record_trail=False)
            self.assertTrue(broken["manifest_errors"])
            self.assertEqual((broken["gap_report"]["harness_present"], broken["gap_report"]["manifest_schema_version"],
                              broken["gap_report"]["unhonored_waivers"]), (True, None, []))
            v3 = _harnessed_repo(home / "v3")
            _save(v3, {**_load(v3), "schema_version": 3})
            self.assertEqual(audit_harness(str(v3), record_trail=False)["gap_report"]["manifest_schema_version"], 3)

    def test_a_configured_stack_agnostic_tool_is_a_migration_opportunity(self):
        from factonio.harness import audit_harness

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            (repo / ".jscpd.json").write_text("{}", encoding="utf-8")
            report = audit_harness(str(repo), record_trail=False)["gap_report"]
            health = next(e for e in report["toolkit"] if (e["stack"], e["category"]) == ("python", "code_health"))
            self.assertEqual((health["status"], health["non_canonical"], health["action"]),
                             ("non_canonical", ["jscpd"], "migrate"))
            self.assertIn("migrate", next(c for c in report["categories"] if c["category"] == "code_health")["actions"])

    def test_malformed_carried_stack_metadata_still_returns_the_report(self):
        from factonio.harness import audit_harness

        bad_values = ({"cache_env": []}, {"cache_env": "NOT_A_DICT"}, {"regenerable_dirs": "bad"},
                      {"regenerable_dirs": ["../escape"]})
        with isolated_hermes_home() as home:
            for i, (bad, with_md) in enumerate(itertools.product(bad_values, (True, False))):
                with self.subTest(bad=bad, verify_md=with_md):
                    repo = _harnessed_repo(home / str(i))
                    _save(repo, {**_load(repo), **bad})
                    if not with_md:
                        (repo / ".factonio" / "verify.md").unlink()
                    result = audit_harness(str(repo), record_trail=False)
                    self.assertEqual((result["gap_report"]["harness_present"], result["gap_report"]["stacks"]),
                                     (with_md, ["python"]))
                    self.assertEqual((bool(result["manifest_errors"]), result["severity"]),
                                     (True, "stale") if with_md else (False, "missing"))

    def test_a_canonical_tool_configured_under_another_capability_is_adoptable(self):
        from factonio.harness import audit_harness

        fixtures = {"python": {"ruff.toml": ""},
                    "js_ts": {"package.json": '{"name": "w"}', "index.ts": "export {}\n", ".oxlintrc.json": "{}"},
                    "rust": {"Cargo.toml": '[package]\nname = "r"\n', "src/main.rs": "fn main() {}\n",
                             "clippy.toml": ""}}
        with isolated_hermes_home() as home:
            for stack, files in fixtures.items():
                with self.subTest(stack=stack):
                    repo = _make_repo(home, stack) if stack == "python" else home / stack
                    for rel, text in files.items():
                        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                        (repo / rel).write_text(text, encoding="utf-8")
                    report = audit_harness(str(repo), record_trail=False)["gap_report"]
                    health = next(e for e in report["toolkit"] if (e["stack"], e["category"]) == (stack, "code_health"))
                    self.assertEqual((health["status"], health["action"]), ("canonical", "adopt"))
                    category = next(c for c in report["categories"] if c["category"] == "code_health")
                    self.assertIn("adopt", category["actions"])

    def test_a_hook_omitting_kind_gates_tests_as_the_custom_starter(self):
        from factonio.harness import audit_harness

        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            _save(repo, {**_load(repo), "hooks": [*_load(repo)["hooks"], {"name": "tests-python", "command": "true"}]})
            self.assertEqual(hs.validate_hooks(_load(repo)["hooks"])[-1]["kind"], "custom")
            result = audit_harness(str(repo), record_trail=False)
            self.assertEqual(result["manifest_errors"], [])
            report = result["gap_report"]
            tests = next(c for c in report["categories"] if c["category"] == "tests")
            self.assertEqual((tests["status"], tests["hooks"]), ("gated", ["tests-python"]))
            toolkit = next(e for e in report["toolkit"] if (e["stack"], e["category"]) == ("python", "tests"))
            self.assertEqual((toolkit["status"], toolkit["action"]), ("starter", None))


if __name__ == "__main__":
    unittest.main()
