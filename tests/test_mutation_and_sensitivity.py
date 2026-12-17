"""The declarative `mutation` hook contract, `mutation_tools` capabilities and optional scaffolding, probe
sensitivity proofs (`prove_probe_sensitivity`, `sensitivity_probes`, `init --prove`), the standalone
`tools/mutation_check.py` differential mutator on synthetic fixtures, and Factonio's own `mutation-core` /
`sensitivity_probes` manifest wiring (CI's `harness` job runs the live `mutation-core` hook on every PR)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
import unittest
from collections import Counter
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests import test_verify_harness
from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import start_approval_stub
from tests.test_verify_harness import _commit_all, _FakeCtx, _git, _index_fingerprint, _make_repo, _write

setUpModule = start_approval_stub

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


def _load_path(name: str, rel: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


mutation_check = _load_path("_mutation_check", "tools/mutation_check.py")
TOOL = str(PLUGIN_ROOT / "tools" / "mutation_check.py")


def _cli(*argv: str) -> tuple[int, str, str]:
    return test_verify_harness.TestSurfaces()._cli()(*argv)


def _mut(**meta: Any) -> dict[str, Any]:
    return {"name": "mutants", "kind": "mutation", "command": "true", "optional": False, **meta}


FULL = {"manifest_path": ".factonio/mutation_manifest.json", "min_kill_rate": 80, "max_mutants": 60,
        "changed_only": True}
# The stdlib-only helper modules behind the `harness.profiles` / `harness.schema` facades, mutated like their facade.
_PROFILES_PARTS = ("manifest_scan", "manifest_deps", "arch_baseline", "scaffold_rows")
_SCHEMA_PARTS = ("constants", "glob_fields", "hook_rules", "run_text")
# Manifest order: `projections/taxonomy.py` first (few mutation sites; an evenly spaced `--all` sample always takes
# index 0), the 5 tests.test_mutation_hardening targets, then the zero-I/O ones (tests.test_mutation_hardening_core,
# plus tests.test_mutation_hardening_profiles for the polyglot targets) with the report parsers
# (tests.test_mutation_hardening_reports) spread among them where the evenly spaced 60-mutant `--all` sample reaches
# their few mutants, dep_policy (tests.test_mutation_hardening_dep_cache) and the report gate's changed-line core
# (tests.test_mutation_hardening_reports).
PURE_CORE_TARGETS = [f"src/factonio/{p}" for p in (
    "projections/taxonomy.py", "foundation/ports.py", "foundation/registries.py", "foundation/validators.py",
    "foundation/vocabulary.py", "verification/panel.py", "verification/formal.py",
    "verification/formal_parts/contracts.py", "verification/panel_parts/stamps.py",
    "verification/panel_parts/consensus.py", "verification/panel_parts/refs.py", "adapters/reports/junit.py",
    "harness/profiles.py", *(f"harness/profiles_parts/{m}.py" for m in _PROFILES_PARTS), "trail/render.py",
    "adapters/reports/lcov.py", "harness/schema.py", *(f"harness/schema_parts/{m}.py" for m in _SCHEMA_PARTS),
    "adapters/reports/coverage_py.py", "adapters/reports/flag_audit.py", "adapters/reports/otel_traces.py",
    "adapters/reports/cobertura.py", "adapters/reports/jacoco.py",
    "harness/markdown.py", "summaries/core.py", "harness/dep_policy.py", "harness/reports.py", "harness/gaps.py",
    "harness/flags.py", "harness/o11y_starter.py", "harness/arch_starter.py",
    "harness/structure_starter.py", "metrics/otlp.py", "verification/land_gate.py",
    "verification/deferred_criteria.py", "metrics/build_progress.py", "verification/findings_ledger.py",
    "verification/rounds.py", "verification/retry_assessment.py")]
_HARDENING_TARGETS = [*PURE_CORE_TARGETS[1:6], *(p for p in PURE_CORE_TARGETS if "/panel_parts/" in p)]
# Dependency-rule suite (`architecture_linters` rows, Rust workspace hint), mutated against `harness/profiles*` only.
_ARCH_RULES = "tests.test_mutation_hardening_arch_rules"
# Targets the `dep_cache` changes reach, each also mutated against `tests.test_mutation_hardening_dep_cache`.
_DEP_CACHE_TARGETS = {f"src/factonio/{p}" for p in ("foundation/ports.py", "foundation/registries.py",
                                                     "foundation/validators.py", "harness/schema.py",
                                                     *(f"harness/schema_parts/{m}.py" for m in _SCHEMA_PARTS))}
# The line-coverage port seam, mutated against the fast `tests.test_mutation_hardening_reports` first (failfast).
_REPORT_PORT_TARGETS = set(PURE_CORE_TARGETS[1:3])


class TestMutationHookContract(unittest.TestCase):
    def test_metadata_validation_is_fail_closed(self):
        from factonio.harness import MUTATION_META_KEYS, validate_hooks

        self.assertEqual(MUTATION_META_KEYS, ("manifest_path", "min_kill_rate", "max_mutants", "changed_only"))
        ok = validate_hooks([_mut(**FULL)])[0]
        self.assertEqual({k: ok[k] for k in FULL}, FULL)
        self.assertEqual(validate_hooks([_mut(min_kill_rate=0, max_mutants=1, changed_only=False)])[0]["min_kill_rate"],
                         0)
        self.assertEqual(validate_hooks([_mut(min_kill_rate=99.5, manifest_path="a b/m.json")])[0]["min_kill_rate"],
                         99.5)
        bad_values = [{"min_kill_rate": v} for v in (-1, 100.01, True, None, float("nan"), float("inf"), "80")]
        bad_values += [{"max_mutants": v} for v in (0, -3, True, 2.0, None, "5")]
        bad_values += [{"changed_only": v} for v in (1, "true", None)]
        bad_values += [{"manifest_path": v} for v in (
            None, "", "/abs.json", "dir/", "a\\b.json", "a//b.json", "./m.json", "a/../m.json", "m*.json", "m?.json",
            "m[1].json", "a\nb", "a\x00b", "a`b", " m.json", "m.json ", "a /b.json", "a\tb.json", "a  b.json", 5)]
        for bad in bad_values:
            with self.assertRaises(ValueError, msg=bad):
                validate_hooks([_mut(**bad)])
        for kind in ("static_check", "architecture", "code_health", "property_test", "visual_diff", "custom"):
            for key, value in (("manifest_path", "m.json"), ("min_kill_rate", 80), ("max_mutants", 5)):
                with self.assertRaisesRegex(ValueError, "only allowed on `mutation` hooks", msg=(kind, key)):
                    validate_hooks([{**_mut(), "kind": kind, key: value}])
        with self.assertRaisesRegex(ValueError, "only allowed on `code_health` / `mutation` hooks"):
            validate_hooks([{**_mut(), "kind": "custom", "changed_only": True}])
        self.assertTrue(validate_hooks([{**_mut(), "kind": "code_health", "changed_only": True}])[0]["changed_only"])
        with self.assertRaisesRegex(ValueError, "only allowed on `code_health`"):
            validate_hooks([_mut(max_crap=10)])

    def test_verify_md_round_trip(self):
        from factonio.harness import effective_hooks_and_phases, render_verify_md, split_sections, validate_hooks

        for meta in (FULL, {"min_kill_rate": 72.5, "max_mutants": 7, "changed_only": False},
                     {"manifest_path": "cfg dir/mutants.json"}):
            hooks = validate_hooks([_mut(**meta)])
            md = render_verify_md({"hooks": hooks})
            parsed, _ = effective_hooks_and_phases(None, split_sections(md))
            self.assertEqual(validate_hooks(parsed), hooks, meta)
        md = render_verify_md({"hooks": validate_hooks([_mut(**FULL)])})
        self.assertIn("[changed_only: `true`; manifest_path: `.factonio/mutation_manifest.json`; min_kill_rate: `80`; "
                      "max_mutants: `60`]", md)
        for old, new in (("max_mutants: `60`", "max_mutants: `6.5`"), ("min_kill_rate: `80`", "min_kill_rate: `x`")):
            with self.assertRaises(ValueError):
                validate_hooks(effective_hooks_and_phases(None, split_sections(md.replace(old, new)))[0])

    def test_thresholds_reach_the_hook_environment(self):
        from factonio.harness import run_harness_hooks

        probe = ("printf '%s|%s|%s|%s|%s' \"$FACTONIO_MUTATION_MANIFEST\" \"$FACTONIO_MIN_KILL_RATE\" "
                 "\"$FACTONIO_MAX_MUTANTS\" \"$FACTONIO_CHANGED_ONLY\" \"${FACTONIO_BASE_REF-unset}\"")
        with isolated_hermes_home() as home:
            res = run_harness_hooks(home, hooks=[_mut(**FULL, command=probe)], base_ref="origin/main")
            self.assertEqual(res["results"][0]["stdout"], ".factonio/mutation_manifest.json|80|60|1|origin/main")
            env = {k: v for k, v in os.environ.items() if not k.startswith("FACTONIO_")}
            with mock.patch.dict(os.environ, env, clear=True):
                res = run_harness_hooks(home, hooks=[_mut(changed_only=False, min_kill_rate=72.5, command=probe)])
            self.assertEqual(res["results"][0]["stdout"], "|72.5||0|unset")

    def test_gate_loosening(self):
        from factonio.harness import bootstrap_verify_harness, check_harness, detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            committed_hook = _mut(**{**FULL, "changed_only": False})
            bootstrap_verify_harness(str(repo), hooks=[committed_hook])
            _commit_all(repo, "harness")
            path = repo / ".factonio" / "harness.json"
            committed = json.loads(path.read_text(encoding="utf-8"))

            def live(**hook: Any) -> dict[str, Any]:
                path.write_text(json.dumps({**committed, "hooks": [hook]}), encoding="utf-8")
                return detect_harness_gate_loosening(repo)

            tight = (committed_hook, _mut(**{**FULL, "changed_only": False, "min_kill_rate": 95, "max_mutants": 100}))
            for hook in tight:
                self.assertEqual(live(**hook)["loosened_mutation_hooks"], [], hook)
            base = {**FULL, "changed_only": False}
            loose = (
                ({**base, "min_kill_rate": 79.9}, "lowers `min_kill_rate` from 80 to 79.9"),
                ({**base, "min_kill_rate": "high"}, "lowers `min_kill_rate` from 80 to 'high'"),
                ({k: v for k, v in base.items() if k != "min_kill_rate"}, "removes its committed `min_kill_rate` (80)"),
                ({**base, "max_mutants": 59}, "lowers `max_mutants` from 60 to 59"),
                ({**base, "max_mutants": 60.5}, "lowers `max_mutants` from 60 to 60.5"),
                ({k: v for k, v in base.items() if k != "max_mutants"}, "removes its committed `max_mutants` (60)"),
                ({**base, "manifest_path": "other.json"}, "changes its committed `manifest_path`"),
                ({k: v for k, v in base.items() if k != "manifest_path"}, "changes its committed `manifest_path`"),
                ({**base, "changed_only": True}, "narrows `changed_only` from false to changed files only"),
                ({k: v for k, v in base.items() if k != "changed_only"}, "narrows `changed_only`"),
            )
            for meta, why in loose:
                res = live(**_mut(**meta))
                self.assertEqual(res["loosened_mutation_hooks"], ["mutants"], meta)
                self.assertTrue(any(why in f for f in res["findings"]), (why, res["findings"]))
            rekinded = live(**{**_mut(), "kind": "custom"})
            self.assertTrue(any("changes its kind from `mutation` to 'custom'" in f for f in rekinded["findings"]))
            live(**_mut(**{**base, "min_kill_rate": 10}))
            chk = check_harness(str(repo))
            self.assertFalse(chk["valid"])
            self.assertEqual(chk["gate_loosening"]["loosened_mutation_hooks"], ["mutants"])

    def test_gate_loosening_flags_out_of_range_percentages(self):
        from factonio.harness import bootstrap_verify_harness, detect_harness_gate_loosening

        health = {"name": "health", "kind": "code_health", "command": "true", "optional": False,
                  "max_crap": 10, "max_clone_percent": 5}
        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[_mut(**FULL), health])
            _commit_all(repo, "harness")
            path = repo / ".factonio" / "harness.json"
            committed = json.loads(path.read_text(encoding="utf-8"))

            def live(mut: dict[str, Any], hp: dict[str, Any]) -> dict[str, Any]:
                path.write_text(json.dumps({**committed, "hooks": [_mut(**{**FULL, **mut}), {**health, **hp}]}),
                                encoding="utf-8")
                return detect_harness_gate_loosening(repo)

            for rate in (80, 90, 100, 99.5):
                res = live({"min_kill_rate": rate}, {})
                self.assertFalse(res["loosened"], rate)
                self.assertEqual(res["loosened_mutation_hooks"], [], rate)
            for rate in (101, -5, "80", True, None, float("inf")):
                res = live({"min_kill_rate": rate}, {})
                self.assertTrue(res["loosened"], rate)
                self.assertEqual(res["loosened_mutation_hooks"], ["mutants"], rate)
                self.assertTrue(any("`min_kill_rate` from 80" in f for f in res["findings"]), (rate, res["findings"]))
            for hp in ({"max_clone_percent": 0}, {"max_clone_percent": 5}, {"max_crap": 1}):
                self.assertEqual(live({}, hp)["loosened_code_health_hooks"], [], hp)
            for hp in ({"max_clone_percent": -5}, {"max_clone_percent": True}, {"max_clone_percent": "5"},
                       {"max_crap": 0}, {"max_crap": -1}, {"max_crap": True}):
                res = live({}, hp)
                self.assertTrue(res["loosened"], hp)
                self.assertEqual(res["loosened_code_health_hooks"], ["health"], hp)

    def test_gate_merge_keys(self):
        from factonio.harness import _GATE_LIST_KEYS, _merge_gate, _unchecked_gate

        self.assertIn("loosened_mutation_hooks", _GATE_LIST_KEYS)
        self.assertIn("removed_sensitivity_probes", _GATE_LIST_KEYS)
        first = {**_unchecked_gate(None), "checked": True, "loosened_mutation_hooks": ["a"], "findings": ["f1"]}
        later = {**_unchecked_gate(None), "checked": True, "removed_sensitivity_probes": ["p"], "findings": ["f2"]}
        merged = _merge_gate(first, later)
        self.assertEqual((merged["loosened_mutation_hooks"], merged["removed_sensitivity_probes"]), (["a"], ["p"]))
        self.assertEqual((merged["findings"], merged["loosened"]), (["f1", "f2"], True))
        self.assertEqual(_merge_gate(first, _unchecked_gate(None)), first)


_SHA = "a" * 40
_FORMAL = {"name": "model", "kind": "formal_spec", "command": "true", "optional": False, "covers": ["svc/**"],
           "sync_commit": _SHA, "bounds": "<= 3 lanes", "mutation_proof": {
               "command": "false", "verified_commit": _SHA, "verified_at": "2026-01-01T00:00:00Z", "exit_code": 1}}
_HEALTH = {"name": "health", "kind": "code_health", "command": "true", "optional": False, "changed_only": False}


class TestGateLooseningCoversEveryCommittedGate(unittest.TestCase):
    """Edited committed commands (any hook kind, `setup_command`, sensitivity probes), formal `bounds` /
    `mutation_proof`, narrowed scopes, new threshold overrides and a corrupt live harness are all gate loosening."""

    def _repo(self, home: Path) -> tuple[Path, dict[str, Any]]:
        from factonio.harness import bootstrap_verify_harness

        repo = _make_repo(home)
        bootstrap_verify_harness(str(repo), hooks=[{"name": "lint", "kind": "static_check", "command": "true"}])
        path = repo / ".factonio" / "harness.json"
        committed = {**json.loads(path.read_text(encoding="utf-8")), "setup_command": ["true"],
                     "sensitivity_probes": [{"name": "p", "command": "true", "negative_command": "exit 3"}]}
        committed["hooks"] = [*committed["hooks"], _FORMAL, _HEALTH, _mut(changed_only=False)]
        path.write_text(json.dumps(committed), encoding="utf-8")
        _commit_all(repo, "harness")
        return repo, committed

    def test_every_weakened_gate_is_flagged(self):
        from factonio.harness import detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo, committed = self._repo(home)
            path = repo / ".factonio" / "harness.json"
            self.assertFalse(detect_harness_gate_loosening(repo)["loosened"])

            def live(edit: Any) -> dict[str, Any]:
                data = json.loads(json.dumps(committed))
                edit(data)
                path.write_text(json.dumps(data), encoding="utf-8")
                return detect_harness_gate_loosening(repo)

            def hook(data: dict[str, Any], name: str) -> dict[str, Any]:
                return next(h for h in data["hooks"] if h["name"] == name)

            cases = (
                (lambda d: hook(d, "lint").update(command="true # ok"), "loosened_hook_commands", "lint",
                 "hook 'lint' edits its committed command"),
                (lambda d: hook(d, "model").update(command="exit 0"), "loosened_hook_commands", "model", "'model'"),
                (lambda d: d.update(setup_command=["false"]), "changed_setup_command", "setup_command", "edits"),
                (lambda d: d.pop("setup_command"), "changed_setup_command", "setup_command", "removes"),
                (lambda d: d["sensitivity_probes"][0].update(command="exit 0"), "loosened_sensitivity_probes", "p",
                 "edits its committed `command`"),
                (lambda d: d["sensitivity_probes"][0].update(negative_command="false"), "loosened_sensitivity_probes",
                 "p", "edits its committed `negative_command`"),
                (lambda d: hook(d, "model").update(bounds="<= 1 lane"), "loosened_formal_hooks", "model",
                 "changes its committed `bounds`"),
                (lambda d: hook(d, "model").pop("bounds"), "loosened_formal_hooks", "model", "removes its committed"),
                (lambda d: hook(d, "model")["mutation_proof"].update(command="true"), "loosened_formal_hooks", "model",
                 "`mutation_proof.command`"),
                (lambda d: hook(d, "model")["mutation_proof"].pop("exit_code"), "loosened_formal_hooks", "model",
                 "`mutation_proof.exit_code`"),
                (lambda d: hook(d, "model")["mutation_proof"].pop("verified_commit"), "loosened_formal_hooks",
                 "model", "removes its committed `mutation_proof.verified_commit`"),
                (lambda d: hook(d, "model").pop("mutation_proof"), "loosened_formal_hooks", "model",
                 "removes its committed `mutation_proof`"),
                (lambda d: hook(d, "health").update(changed_only=True), "loosened_code_health_hooks", "health",
                 "narrows `changed_only`"),
                (lambda d: hook(d, "health").update(max_crap=1), "loosened_code_health_hooks", "health",
                 "adds `max_crap` (1)"),
                (lambda d: hook(d, "health").update(max_clone_percent=0), "loosened_code_health_hooks", "health",
                 "adds `max_clone_percent`"),
                (lambda d: hook(d, "mutants").update(min_kill_rate=99), "loosened_mutation_hooks", "mutants",
                 "adds `min_kill_rate` (99)"),
                (lambda d: hook(d, "mutants").update(max_mutants=5), "loosened_mutation_hooks", "mutants",
                 "adds `max_mutants`"),
            )
            for edit, key, name, why in cases:
                res = live(edit)
                self.assertTrue(res["loosened"], why)
                self.assertEqual(res[key], [name], (why, res["findings"]))
                self.assertTrue(any(why in f for f in res["findings"]), (why, res["findings"]))
            # re-proving the formal model at a new commit is no loosening
            fresh = live(lambda d: hook(d, "model")["mutation_proof"].update(verified_commit="b" * 40,
                                                                              verified_at="2027-01-01T00:00:00Z"))
            self.assertFalse(fresh["loosened"], fresh["findings"])
            path.write_text("{not json", encoding="utf-8")
            res = detect_harness_gate_loosening(repo)
            self.assertTrue(res["loosened"] and any("not valid JSON" in f for f in res["findings"]), res)

    def test_added_setup_command_and_a_corrupt_first_harness_fail_closed(self):
        from factonio.harness import bootstrap_verify_harness, detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[{"name": "lint", "kind": "static_check", "command": "true"}])
            path = repo / ".factonio" / "harness.json"
            committed = json.loads(path.read_text(encoding="utf-8"))
            _commit_all(repo, "harness")
            path.write_text(json.dumps({**committed, "setup_command": ["true"]}), encoding="utf-8")
            res = detect_harness_gate_loosening(repo)
            self.assertEqual(res["changed_setup_command"], ["setup_command"])
            self.assertTrue(any("adds the committed `setup_command`" in f for f in res["findings"]), res["findings"])
            fresh = _make_repo(home / "fresh")
            (fresh / ".factonio").mkdir()
            (fresh / ".factonio" / "harness.json").write_text("[]", encoding="utf-8")
            res = detect_harness_gate_loosening(fresh)  # nothing committed yet, but corrupt: fails closed
            self.assertTrue(res["checked"] and res["loosened"], res)

    def test_check_runs_no_repository_command_on_a_loosened_gate_or_corrupt_manifest(self):
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            repo, committed = self._repo(home)
            marks = home / "marks"
            marks.mkdir()
            path = repo / ".factonio" / "harness.json"
            data = {**committed, "phases": {**committed["phases"], "doctor": [f"touch {marks}/doctor"]},
                    "hooks": [{"name": "lint", "kind": "static_check", "command": f"touch {marks}/hook"}]}
            path.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch("factonio.harness.check.require_harness_approved") as approval:
                res = check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)
            approval.assert_not_called()
            self.assertEqual((res["ok"], res["doctor"], res["hook_results"], res["read_only_probes_results"]),
                             (False, None, None, None))
            self.assertTrue(any("edits its committed command" in e for e in res["errors"]), res["errors"])
            self.assertEqual(sorted(p.name for p in marks.iterdir()), [])
            (repo / ".factonio" / "verify.md").write_text(
                (repo / ".factonio" / "verify.md").read_text(encoding="utf-8").replace(
                    "## Doctor", f"## Doctor\n\n- `touch {marks}/md`\n", 1), encoding="utf-8")
            _commit_all(repo, "md doctor")
            path.write_text("{not json", encoding="utf-8")
            res = check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)
            self.assertEqual((res["ok"], res["doctor"], res["hook_results"]), (False, None, None))
            self.assertTrue(any("not valid JSON" in e for e in res["manifest_errors"]), res)
            self.assertEqual(sorted(p.name for p in marks.iterdir()), [])

@contextlib.contextmanager
def _which(found: bool) -> Iterator[None]:
    with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}" if found else None):
        yield


def _new_repo(root: Path, files: dict[str, str], name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    for rel, text in files.items():
        _write(repo, rel, text)
    _commit_all(repo, "initial")
    return repo


class TestMutationCapabilitiesAndScaffolding(unittest.TestCase):
    def _profile(self, home: Path, files: dict[str, str], name: str, *, found: bool) -> dict[str, Any]:
        from factonio.harness import detect_repo_profile

        with _which(found):
            return detect_repo_profile(_new_repo(home, files, name))

    def test_mutation_tools_detection(self):
        with isolated_hermes_home() as home:
            py = self._profile(home, {"pyproject.toml": "[project]\nname = \"p\"\ndependencies = [\"mutmut\"]\n",
                                      "tools/mutation_check.py": "x = 1\n"}, "py", found=True)
            names = {e["name"]: e for e in py["capabilities"]["mutation_tools"]}
            self.assertEqual(sorted(names), ["mutmut", "python-mutation-check"])
            self.assertTrue(names["mutmut"]["configured"] and names["mutmut"]["installed"])
            self.assertEqual(names["python-mutation-check"]["paths"], ["tools/mutation_check.py"])
            js = {"package.json": json.dumps({"name": "w", "devDependencies": {"@stryker-mutator/core": "^8"}})}
            dep_only = self._profile(home, js, "js", found=False)
            stryker = dep_only["capabilities"]["mutation_tools"][0]
            self.assertEqual((stryker["name"], stryker["configured"], stryker["installed"]), ("stryker", True, False))
            local = self._profile(home, {**js, "node_modules/@stryker-mutator/core/package.json": "{}",
                                         "stryker.config.json": "{}"}, "js2", found=False)
            stryker = local["capabilities"]["mutation_tools"][0]
            self.assertEqual((stryker["installed"], stryker["paths"]), (True, ["stryker.config.json"]))
            go = self._profile(home, {"go.mod": "module x\n", ".gremlins.yaml": "x: 1\n"}, "go", found=False)
            self.assertEqual([e["name"] for e in go["capabilities"]["mutation_tools"]], ["gremlins"])
            rust = self._profile(home, {"Cargo.toml": "[package]\nname = \"r\"\n", ".cargo/mutants.toml": ""},
                                 "rs", found=False)
            self.assertEqual([e["name"] for e in rust["capabilities"]["mutation_tools"]], ["cargo-mutants"])

    def test_npx_never_counts_as_installed(self):
        from factonio.harness.profiles import CAPABILITY_SPECS, LOCAL_INSTALL_PATHS, detect_capabilities

        spec = next(s for s in CAPABILITY_SPECS if s.name == "stryker")
        self.assertEqual(spec.binary, "stryker")
        self.assertIn("node_modules/@stryker-mutator/core/package.json", LOCAL_INSTALL_PATHS)
        caps = detect_capabilities({"stryker.conf.js"}, manifests={}, stack_profiles=["js_ts"],
                                   which=lambda b: "/usr/bin/npx" if b == "npx" else None)
        self.assertFalse(caps["mutation_tools"][0]["installed"])

    def test_scaffolded_mutation_hook_is_always_optional(self):
        from factonio.harness.profiles import MUTATION_DEFAULTS, STACK_STARTERS, scaffold_hooks_for_profile

        self.assertEqual(MUTATION_DEFAULTS, {"min_kill_rate": 80, "max_mutants": 50, "changed_only": True})
        ready = {"configured": True, "installed": True}
        cases = (
            (["python"], [{"name": "python-mutation-check", "stack": "python", "command": "python3 tools/mutation_check.py",
                           **ready}], {".factonio/mutation_manifest.json"}, "python3 tools/mutation_check.py", True),
            (["python"], [{"name": "mutmut", "stack": "python", "command": "mutmut run", **ready}], set(), "mutmut run",
             False),
            (["js_ts"], [], set(), "npx --no-install stryker run", False),
            (["go"], [], set(), "gremlins unleash", False),
            (["rust"], [], set(), "cargo mutants --in-place", False),
            (["generic"], [], set(), None, False),
        )
        for stacks, tools, files, command, has_manifest in cases:
            profile = {"stack_profiles": stacks, "capabilities": {"mutation_tools": tools}, "commands": {"test": []}}
            hooks, _ = scaffold_hooks_for_profile(profile, files=files, template_text="# t\n",
                                                  starter_texts={n: "" for s in stacks for n in STACK_STARTERS.get(s, ())})
            hook = hooks[-1]
            self.assertEqual((hook["name"], hook["kind"], hook["optional"]), ("mutation", "mutation", True), stacks)
            if command:
                self.assertEqual(hook["command"], command)
            else:
                self.assertIn("declare a real mutation check", hook["command"])
            self.assertEqual("manifest_path" in hook, has_manifest, stacks)
            self.assertEqual({k: hook[k] for k in MUTATION_DEFAULTS}, MUTATION_DEFAULTS)
            self.assertEqual("make it required once it passes" in hook["description"], bool(tools), stacks)

    def test_fresh_init_scaffolds_an_optional_mutation_hook_and_never_runs_it(self):
        from factonio.harness import bootstrap_verify_harness

        with isolated_hermes_home() as home:
            repo = _new_repo(home, {"pyproject.toml": "[project]\nname = \"p\"\ndependencies = [\"mutmut\"]\n",
                                    "pkg/__init__.py": ""}, "py")
            with _which(True):
                res = bootstrap_verify_harness(str(repo), prove=True)
            self.assertTrue(res["ok"], res.get("error"))
            hook = {h["name"]: h for h in res["manifest"]["hooks"]}["mutation"]
            self.assertEqual((hook["command"], hook["optional"]), ("mutmut run", True))
            self.assertNotIn("mutation", [r["name"] for r in res["proof"]["hooks"]["results"]])


PROBE = {"name": "probe", "command": "true", "negative_command": "exit 3"}


class TestSensitivityProbes(unittest.TestCase):
    def test_validation(self):
        from factonio.harness import SENSITIVITY_PROBE_KEYS, validate_sensitivity_probes

        self.assertEqual(SENSITIVITY_PROBE_KEYS, ("name", "command", "negative_command", "timeout", "description",
                                                  "verified_commit", "verified_at", "exit_code"))
        self.assertEqual(validate_sensitivity_probes(None), [])
        full = {**PROBE, "name": " p ", "timeout": 5, "description": "d", "verified_commit": "A" * 40,
                "verified_at": " now ", "exit_code": 1, "command": ["sh", "-c", "true"]}
        self.assertEqual(validate_sensitivity_probes([full]), [{**full, "name": "p", "verified_commit": "a" * 40,
                                                               "verified_at": "now"}])
        bad = ({"name": ""}, {"name": 5}, {"command": ""}, {"command": []}, {"negative_command": None},
               {"timeout": 0}, {"timeout": True}, {"description": 3}, {"verified_commit": "abc"},
               {"verified_at": " "}, {"exit_code": 0}, {"exit_code": 127}, {"exit_code": 126}, {"exit_code": True},
               {"extra": 1})
        for change in bad:
            with self.assertRaises(ValueError, msg=change):
                validate_sensitivity_probes([{**PROBE, **change}])
        for probes in ("x", {"a": 1}, [1], [PROBE, PROBE]):
            with self.assertRaises(ValueError, msg=probes):
                validate_sensitivity_probes(probes)

    def test_missing_negative_result_is_unrunnable_not_an_assert(self):
        from factonio.harness.prove import sensitivity_verdict

        verdict = sensitivity_verdict({"ok": True, "timed_out": False, "exit_code": 0}, None)
        self.assertEqual((verdict["ok"], verdict["vacuous"], verdict["unrunnable"]), (False, False, True))
        self.assertEqual(verdict["errors"],
                         ["the negative control result is missing: it proves nothing (unrunnable probe)"])
        child = ("import sys\nfrom factonio.harness.prove import sensitivity_verdict\n"
                 "r = sensitivity_verdict({'ok': True, 'timed_out': False, 'exit_code': 0}, None)\n"
                 "sys.exit(0 if sys.flags.optimize and r['unrunnable'] is True and r['ok'] is False else 1)\n")
        with isolated_hermes_home():
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
            proc = subprocess.run([sys.executable, "-O", "-c", child], env=env, capture_output=True, text=True,
                                  timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_prove_probe_sensitivity_flags_vacuous_and_unrunnable(self):
        from factonio.harness import prove_probe_sensitivity

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            status, index = _git(repo, "status", "--porcelain", "--ignored"), _index_fingerprint(repo)
            res = prove_probe_sensitivity(str(repo), command="true", negative_command="exit 4")
            self.assertEqual((res["ok"], res["sensitive"], res["vacuous"], res["unrunnable"]), (True, True, False, False))
            self.assertEqual((res["command"], res["negative_command"], res["errors"]), ("true", "exit 4", []))
            self.assertEqual((res["positive_result"]["exit_code"], res["negative_result"]["exit_code"]), (0, 4))
            self.assertEqual(res["positive_result"]["command"], "true")
            self.assertEqual(res["negative_result"]["command"], "exit 4")
            vacuous = prove_probe_sensitivity(str(repo), command="true", negative_command="true")
            self.assertEqual((vacuous["ok"], vacuous["vacuous"], vacuous["unrunnable"]), (False, True, False))
            self.assertIn("vacuous probe", vacuous["errors"][0])
            for negative in ("exit 127", "exit 126", "no-such-binary-factonio"):
                res = prove_probe_sensitivity(str(repo), command="true", negative_command=negative)
                self.assertEqual((res["ok"], res["unrunnable"], res["vacuous"]), (False, True, False), negative)
            slow = prove_probe_sensitivity(str(repo), command="true", negative_command="sleep 5", timeout=1)
            self.assertTrue(slow["unrunnable"])
            self.assertIn("timed out", slow["errors"][0])
            broken = prove_probe_sensitivity(str(repo), command="exit 1", negative_command="exit 2")
            self.assertEqual((broken["ok"], broken["negative_result"], broken["vacuous"]), (False, None, False))
            self.assertIn("positive control does not pass (exit 1)", broken["errors"][0])
            hung = prove_probe_sensitivity(str(repo), command="sleep 5", negative_command="exit 2", timeout=1)
            self.assertIn("positive control does not pass (timed out)", hung["errors"][0])
            for kwargs in ({"command": "", "negative_command": "x"}, {"command": "x", "negative_command": " "},
                           {"command": "x", "negative_command": "y", "timeout": 0}):
                with self.assertRaises(ValueError, msg=kwargs):
                    prove_probe_sensitivity(str(repo), **kwargs)
            self.assertEqual((_index_fingerprint(repo), _git(repo, "status", "--porcelain", "--ignored")), (index, status))

    def test_cli_and_tool_surfaces(self):
        from factonio.entrypoints.agent_tools import register_tools

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            code, out, _ = _cli("harness", "prove-sensitivity", str(repo), "--cmd", "true", "--negative-cmd", "exit 2",
                                "--json")
            self.assertEqual(code, 0, out)
            self.assertEqual((json.loads(out)["action"], json.loads(out)["sensitive"]), ("prove-sensitivity", True))
            code, out, _ = _cli("harness", "prove-sensitivity", str(repo), "--cmd", "true", "--negative-cmd", "true")
            self.assertEqual(code, 1)
            self.assertIn("NOT SENSITIVE (vacuous)", out)
            self.assertIn("negative: exit 0", out)
            code, out, _ = _cli("harness", "prove-sensitivity", str(repo), "--cmd", "true", "--negative-cmd",
                                "exit 127")
            self.assertIn("NOT SENSITIVE (unrunnable)", out)
            code, out, _ = _cli("harness", "prove-sensitivity", str(repo), "--cmd", "true", "--negative-cmd", "exit 9")
            self.assertEqual(code, 0)
            self.assertIn("SENSITIVE:", out)
            self.assertIn("positive: exit 0", out)
            code, _, err = _cli("harness", "prove-sensitivity", str(repo), "--cmd", "true")
            self.assertEqual(code, 1)
            self.assertIn("--negative-cmd", err)
            ctx = _FakeCtx()
            register_tools(ctx)
            tool = ctx.tools["factonio_bootstrap_verify"]
            props = tool["schema"]["parameters"]["properties"]
            self.assertEqual([k for k in ("cmd", "negative_cmd", "test_files") if k in props], [])
            self.assertIn("sensitivity_probes", props)
            res = json.loads(tool["handler"]({"action": "prove-sensitivity", "repo": str(repo), "cmd": "true",
                                              "negative_cmd": "exit 5", "timeout": 30}))
            self.assertFalse(res["ok"])
            self.assertIn("`hermes factonio harness prove-sensitivity <repo> ...` from the terminal", res["error"])


class TestSensitivityInitProve(unittest.TestCase):
    HOOKS = [{"name": "lint", "kind": "static_check", "command": "true"}]

    def _probes(self, repo: Path) -> list[dict[str, Any]]:
        return json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))["sensitivity_probes"]

    def test_init_prove_records_receipts_preserves_probes_and_rolls_back(self):
        from factonio.harness import bootstrap_verify_harness, check_harness
        from factonio.trail import query_decisions

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            head = _git(repo, "rev-parse", "HEAD")
            res = bootstrap_verify_harness(str(repo), hooks=self.HOOKS, sensitivity_probes=[PROBE], prove=True)
            self.assertTrue(res["ok"], res.get("error"))
            self.assertEqual([p["exit_code"] for p in res["proof"]["sensitivity_proofs"]], [3])
            saved = self._probes(repo)[0]
            self.assertEqual({k: saved[k] for k in ("name", "verified_commit", "exit_code")},
                             {"name": "probe", "verified_commit": head, "exit_code": 3})
            self.assertTrue(saved["verified_at"])
            rows = query_decisions(phase="harness")
            self.assertEqual(rows[0]["evidence"]["proof"]["sensitivity_proofs"], 1)
            _commit_all(repo, "proven harness")
            self.assertTrue(check_harness(str(repo))["valid"])
            kept = bootstrap_verify_harness(str(repo), force=True)
            self.assertEqual(self._probes(repo)[0]["name"], "probe")
            self.assertTrue(kept["ok"])
            _git(repo, "checkout", "--", ".factonio")

            before = {p: p.read_bytes() for p in (repo / ".factonio").iterdir()}
            for negative, flag in (("true", "vacuous probe"), ("exit 127", "unrunnable probe"),
                                   ("exit 126", "unrunnable probe")):
                with self.subTest(negative=negative):
                    bad = [{**PROBE, "negative_command": negative}]
                    res = bootstrap_verify_harness(str(repo), force=True, prove=True, sensitivity_probes=bad)
                    self.assertEqual((res["ok"], res["written"], res["rolled_back"]), (False, False, True))
                    self.assertIn(flag, res["error"])
                    self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, before)
            slow = [{**PROBE, "negative_command": "sleep 5", "timeout": 1}]
            res = bootstrap_verify_harness(str(repo), force=True, prove=True, sensitivity_probes=slow)
            self.assertIn("timed out", res["error"])
            broken = [{**PROBE, "command": "exit 1"}]
            res = bootstrap_verify_harness(str(repo), force=True, prove=True, sensitivity_probes=broken)
            self.assertIn("positive control does not pass", res["error"])
            self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, before)
            failed = [r for r in query_decisions(phase="harness") if r.get("result") == "proof_failed"]
            self.assertEqual(len(failed), 5)
            self.assertEqual(failed[0]["evidence"]["proof"]["failed_sensitivity_probes"], ["probe"])

            dry = bootstrap_verify_harness(str(repo), dry_run=True, prove=True)
            self.assertTrue(dry["ok"], dry.get("error"))
            self.assertEqual(json.loads(dry["harness_json_content"])["sensitivity_probes"][0]["exit_code"], 3)
            dry_bad = bootstrap_verify_harness(str(repo), dry_run=True, prove=True,
                                               sensitivity_probes=[{**PROBE, "negative_command": "true"}])
            self.assertFalse(dry_bad["ok"])
            self.assertEqual(dry_bad["proof"]["sensitivity_proofs"][0]["vacuous"], True)
            self.assertEqual({p: p.read_bytes() for p in (repo / ".factonio").iterdir()}, before)

    def test_invalid_probes_fail_closed(self):
        from factonio.harness import bootstrap_verify_harness, check_harness, discover_harness

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            with self.assertRaises(ValueError):
                bootstrap_verify_harness(str(repo), hooks=self.HOOKS, sensitivity_probes=[{"name": "x"}])
            bootstrap_verify_harness(str(repo), hooks=self.HOOKS, sensitivity_probes=[PROBE])
            self.assertEqual(discover_harness(repo)["sensitivity_probes"], [PROBE])
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(json.dumps({**manifest, "sensitivity_probes": [{"name": "x"}]}), encoding="utf-8")
            self.assertEqual(discover_harness(repo)["sensitivity_probes"], [])
            chk = check_harness(str(repo))
            self.assertFalse(chk["valid"])
            self.assertTrue(any("sensitivity_probes invalid" in e for e in chk["errors"]), chk["errors"])
            with self.assertRaisesRegex(ValueError, "Refusing to regenerate over invalid sensitivity_probes"):
                bootstrap_verify_harness(str(repo), force=True)
            self.assertTrue(bootstrap_verify_harness(str(repo), force=True, sensitivity_probes=[])["ok"])
            self.assertNotIn("sensitivity_probes", json.loads(path.read_text(encoding="utf-8")))

    def test_removing_a_committed_probe_is_gate_loosening(self):
        from factonio.harness import bootstrap_verify_harness, check_harness, detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            two = [PROBE, {**PROBE, "name": "second"}]
            bootstrap_verify_harness(str(repo), hooks=self.HOOKS, sensitivity_probes=two)
            _commit_all(repo, "harness")
            self.assertEqual(detect_harness_gate_loosening(repo)["removed_sensitivity_probes"], [])
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(json.dumps({**manifest, "sensitivity_probes": [PROBE, {**PROBE, "name": "third"}]}),
                            encoding="utf-8")
            res = detect_harness_gate_loosening(repo)
            self.assertEqual(res["removed_sensitivity_probes"], ["second"])
            self.assertTrue(any("sensitivity probe 'second'" in f for f in res["findings"]))
            path.write_text(json.dumps({k: v for k, v in manifest.items() if k != "sensitivity_probes"}),
                            encoding="utf-8")
            chk = check_harness(str(repo))
            self.assertFalse(chk["valid"])
            self.assertEqual(chk["gate_loosening"]["removed_sensitivity_probes"], ["probe", "second"])


# ---------------------------------------------------------------------------
# tools/mutation_check.py
# ---------------------------------------------------------------------------

CALC = "def is_adult(age):\n    return age >= 18\n\n\ndef total(a, b):\n    return a + b\n\n\ndef both(a, b):\n    return a and b\n"
WEAK = ("import unittest\n\nfrom pkg.calc import both, is_adult, total\n\n\nclass T(unittest.TestCase):\n"
        "    def test_runs(self):\n        is_adult(30)\n        total(1, 2)\n        both(True, True)\n")
STRONG = ("import unittest\n\nfrom pkg.calc import both, is_adult, total\n\n\nclass T(unittest.TestCase):\n"
          "    def test_exact(self):\n        self.assertTrue(is_adult(18))\n        self.assertFalse(is_adult(17))\n"
          "        self.assertEqual(total(2, 3), 5)\n        self.assertFalse(both(True, False))\n"
          "        self.assertTrue(both(True, True))\n")
MANIFEST = {"schema_version": 1, "min_kill_rate": 80, "max_mutants": 50, "workers": 2, "per_mutant_timeout_s": 20,
            "targets": [{"path": "pkg/calc.py", "tests": ["tests.test_calc"]}]}


def _fixture(home: Path, tests: str = STRONG, manifest: dict[str, Any] = MANIFEST, *, head: str = CALC,
             base: str = "def is_adult(age):\n    return age > 0\n") -> Path:
    files = {"pkg/__init__.py": "", "pkg/calc.py": base, "tests/__init__.py": "",
             "tests/test_calc.py": tests, ".factonio/mutation_manifest.json": json.dumps(manifest),
             ".gitignore": "__pycache__/\n"}
    repo = _new_repo(home, files, "calc")
    _git(repo, "branch", "-M", "main")
    _git(repo, "checkout", "-q", "-b", "feature")
    _write(repo, "pkg/calc.py", head)
    _commit_all(repo, "calc")
    return repo


def _tool(*argv: str) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = mutation_check.main([*argv, "--json"])
    return code, json.loads(out.getvalue()) if out.getvalue().strip() else {}


class TestMutationCheckCore(unittest.TestCase):
    def test_sites_skip_annotations_and_guards(self):
        import ast

        src = ("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    X = 1 + 2\n\n\n"
               "def f(a: 'x' == 'y', b=True) -> bool:\n    v: int = a in b\n    return not (a < 1 and b is None) - 1\n\n\n"
               "if __name__ == '__main__':\n    f(1 == 2)\n")
        ops = [(s.line, s.op) for s in mutation_check.collect_sites(ast.parse(src))]
        self.assertEqual(ops, [(6, "True->False"), (7, "In->NotIn"), (8, "remove-Not"), (8, "Sub->Add"),
                               (8, "And->Or"), (8, "Lt->LtE"), (8, "Is->IsNot")])
        compare = "def g(a, b):\n    return a == b != 3 > 1 >= 0 <= 2 not in [] is not None\n"
        got = [s.op for s in mutation_check.collect_sites(ast.parse(compare))]
        self.assertEqual(got, ["Eq->NotEq", "NotEq->Eq", "Gt->GtE", "GtE->Gt", "LtE->Lt", "NotIn->In", "IsNot->Is"])

    def test_apply_mutation(self):
        import ast

        src = "def f(a, b):\n    return not a or b + 1 > 2 is False\n"
        sites = mutation_check.collect_sites(ast.parse(src))
        rendered = {s.op: mutation_check.apply_mutation(src, s).splitlines()[1].strip() for s in sites}
        self.assertEqual(rendered, {
            "Or->And": "return not a and b + 1 > 2 is False",
            "remove-Not": "return a or b + 1 > 2 is False",
            "Gt->GtE": "return not a or b + 1 >= 2 is False",
            "Is->IsNot": "return not a or b + 1 > 2 is not False",
            "Add->Sub": "return not a or b - 1 > 2 is False",
            "False->True": "return not a or b + 1 > 2 is True",
        })
        self.assertEqual(mutation_check.apply_mutation(src, sites[0]), mutation_check.apply_mutation(src, sites[0]))

    def test_scope_selection_and_summary(self):
        import ast

        tree = ast.parse("X = 1 == 1\n\n\ndef f(a):\n    if a:\n        return a == 1\n    return a + 2\n\n\n"
                         "def g(b):\n    return b is None\n")
        self.assertEqual([r.start for r in mutation_check.function_ranges(tree)], [4, 10])
        self.assertIsNone(mutation_check.changed_target_lines(tree, None))
        self.assertEqual(mutation_check.changed_target_lines(tree, {5}), {4, 5, 6, 7})
        self.assertEqual(mutation_check.changed_target_lines(tree, {1}), {1})
        sites = mutation_check.collect_sites(tree)
        self.assertEqual([s.line for s in mutation_check.sites_in_scope(sites, {4, 5, 6, 7})], [6, 7])
        self.assertEqual(len(mutation_check.sites_in_scope(sites, None)), 4)
        self.assertEqual(mutation_check.select_mutants(list(range(5)), 10), [0, 1, 2, 3, 4])
        self.assertEqual(mutation_check.select_mutants(list(range(10)), 4), [0, 2, 5, 7])
        self.assertEqual(mutation_check.select_mutants([{"n": i} for i in range(10)], 4),
                         [{"n": 0}, {"n": 2}, {"n": 5}, {"n": 7}])

    def test_select_mutants_stratifies_plan_items_by_target_path(self):
        def plan(path, count):
            return [{"target": {"path": path}, "n": n} for n in range(count)]

        items = plan("huge.py", 3000) + plan("tiny.py", 2) + plan("huge.py", 2000) + plan("mid.py", 7)
        position = {id(m): i for i, m in enumerate(items)}
        selected = mutation_check.select_mutants(items, 60)
        self.assertEqual(selected, mutation_check.select_mutants(items, 60))
        self.assertEqual(len(selected), 60)
        order = [position[id(m)] for m in selected]
        self.assertEqual(order, sorted(set(order)))
        self.assertEqual(Counter(m["target"]["path"] for m in selected), {"huge.py": 58, "tiny.py": 1, "mid.py": 1})
        self.assertEqual(order[0], 0)
        self.assertEqual(mutation_check.select_mutants(plan("a.py", 3) + plan("b.py", 9), 4),
                         plan("a.py", 1) + [plan("b.py", 9)[i] for i in (0, 3, 6)])
        many = [m for i in range(10) for m in plan(f"t{i}.py", 2)]
        self.assertEqual([m["target"]["path"] for m in mutation_check.select_mutants(many, 4)],
                         ["t0.py", "t2.py", "t5.py", "t7.py"])
        self.assertEqual(mutation_check.hunk_lines("@@ -1,0 +2,3 @@\n+a\n@@ -9 +12 @@\n"), {2, 3, 4, 12})
        self.assertEqual(mutation_check.hunk_lines("@@ -12 +11,0 @@\n-z\n"), {11, 12})
        self.assertEqual(mutation_check.hunk_lines("@@ -1 +0,0 @@\n-z\n"), {1})
        for code, timed_out, status in ((1, False, "killed"), (-9, False, "killed"), (0, False, "survived"),
                                        (126, False, "error"), (127, False, "error"), (None, False, "error"),
                                        (None, True, "timed_out")):
            self.assertEqual(mutation_check.classify(code, timed_out), status)
        summary = mutation_check.compute_summary(["killed"] * 4 + ["survived"], min_kill_rate=80, baseline_ok=True)
        self.assertEqual((summary["kill_rate"], summary["total"], summary["ok"]), (80.0, 5, True))
        self.assertFalse(mutation_check.compute_summary(["killed", "timed_out"], min_kill_rate=80,
                                                        baseline_ok=True)["ok"])
        self.assertFalse(mutation_check.compute_summary(["killed", "error"], min_kill_rate=0, baseline_ok=True)["ok"])
        self.assertFalse(mutation_check.compute_summary([], min_kill_rate=80, baseline_ok=False)["ok"])
        empty = mutation_check.compute_summary([], min_kill_rate=80, baseline_ok=True)
        self.assertEqual((empty["kill_rate"], empty["total"], empty["ok"]), (100.0, 0, True))


class TestMutationCheckCli(unittest.TestCase):
    def test_weak_suite_fails_and_strong_suite_passes_on_the_changed_file(self):
        with isolated_hermes_home() as home:
            repo = _fixture(home, tests=WEAK)
            code, report = _tool("--root", str(repo), "--base", "main")
            self.assertEqual(code, 1, report)
            self.assertEqual((report["summary"]["killed"], report["summary"]["survived"]), (0, 3))
            self.assertTrue(report["baseline"]["ok"])
            _write(repo, "tests/test_calc.py", STRONG)
            _commit_all(repo, "strong tests")
            status = _git(repo, "status", "--porcelain", "--ignored")
            index = _index_fingerprint(repo)
            code, report = _tool("--root", str(repo), "--base", "main")
            self.assertEqual(code, 0, report)
            self.assertEqual((report["summary"]["kill_rate"], report["files"]), (100.0, ["pkg/calc.py"]))
            self.assertEqual(sorted(m["op"] for m in report["mutants"]), ["Add->Sub", "And->Or", "GtE->Gt"])
            self.assertEqual((_index_fingerprint(repo), _git(repo, "status", "--porcelain", "--ignored")), (index, status))
            self.assertEqual(_tool("--root", str(repo), "--base", "main", "--min-kill-rate", "100")[0], 0)
            self.assertEqual(_tool("--root", str(repo), "--base", "main", "--max-mutants", "1")[1]["summary"]["total"],
                             1)

    def test_source_root_puts_a_src_layout_package_on_the_mutant_path(self):
        manifest = {**MANIFEST, "source_root": "src", "targets": [{"path": "src/pkg/calc.py", "tests": ["tests.test_calc"]}]}
        files = {"src/pkg/__init__.py": "", "src/pkg/calc.py": CALC, "tests/__init__.py": "", "tests/test_calc.py": STRONG,
                 ".factonio/mutation_manifest.json": json.dumps(manifest), ".gitignore": "__pycache__/\n"}
        with isolated_hermes_home() as home:
            repo = _new_repo(home, files, "srclayout")
            code, report = _tool("--root", str(repo), "--all")
            self.assertEqual((code, report["baseline"]["ok"], report["summary"]["killed"]), (0, True, 3), report)
            _write(repo, ".factonio/mutation_manifest.json", json.dumps({**manifest, "source_root": None}))
            code, report = _tool("--root", str(repo), "--all")
            self.assertEqual((code, report["baseline"]["ok"]), (1, False), "without source_root nothing imports pkg")

    def test_empty_scope_and_environment_configuration(self):
        with isolated_hermes_home() as home:
            repo = _fixture(home, tests=WEAK)
            code, report = _tool("--root", str(repo))  # base HEAD: no working-tree edits
            self.assertEqual((code, report["summary"]["total"], report["mutants"]), (0, 0, []))
            _write(repo, "README.md", "x\n")
            self.assertEqual(_tool("--root", str(repo))[0], 0)
            env = {"FACTONIO_BASE_REF": "main", "FACTONIO_MIN_KILL_RATE": "0", "FACTONIO_MAX_MUTANTS": "2",
                   "FACTONIO_CHANGED_ONLY": "1", "FACTONIO_MUTATION_MANIFEST": ".factonio/mutation_manifest.json"}
            with mock.patch.dict(os.environ, env):
                code, report = _tool("--root", str(repo))
            self.assertEqual((code, report["summary"]["total"]), (0, 2))
            with mock.patch.dict(os.environ, {**env, "FACTONIO_MIN_KILL_RATE": "80"}):
                self.assertEqual(_tool("--root", str(repo))[0], 1)
            with mock.patch.dict(os.environ, {"FACTONIO_CHANGED_ONLY": "0", "FACTONIO_MIN_KILL_RATE": "50"}):
                code, report = _tool("--root", str(repo))
            self.assertEqual((code, report["base"], report["summary"]["total"]), (1, None, 3))
            _write(repo, "pkg/new.py", "def f(x):\n    return x == 1\n")
            manifest = {**MANIFEST, "targets": [*MANIFEST["targets"], {"path": "pkg/new.py", "tests": ["tests.test_calc"]}]}
            _write(repo, "m.json", json.dumps(manifest))
            code, report = _tool("--root", str(repo), "--manifest", "m.json", "--min-kill-rate", "0")
            self.assertEqual([m["path"] for m in report["mutants"]], ["pkg/new.py"])  # untracked target: whole file
            code, report = _tool("--root", str(repo), "--manifest", "m.json", "--files", "pkg/new.py", "--min-kill-rate",
                                 "0")
            self.assertEqual((code, report["files"]), (0, ["pkg/new.py"]))

    def test_baseline_errors_and_timeouts_fail_closed(self):
        with isolated_hermes_home() as home:
            broken = STRONG.replace("assertTrue(is_adult(18))", "assertTrue(is_adult(1))")
            repo = _fixture(home, tests=broken)
            code, report = _tool("--root", str(repo), "--base", "main")
            self.assertEqual((code, report["baseline"]["ok"], report["mutants"]), (1, False, []))
            self.assertEqual(report["summary"]["killed"], 0)
            exits = "import os, sys\nif os.environ.get('FACTONIO_MUTANT_FILE'):\n    sys.exit(127)\n" + STRONG
            _write(repo, "tests/test_calc.py", exits)
            code, report = _tool("--root", str(repo), "--base", "main")
            self.assertEqual((code, report["summary"]["error"], report["summary"]["killed"]), (1, 3, 0))
            sleeps = "import os, time\nif os.environ.get('FACTONIO_MUTANT_FILE'):\n    time.sleep(30)\n" + STRONG
            _write(repo, "tests/test_calc.py", sleeps)
            code, report = _tool("--root", str(repo), "--base", "main", "--timeout", "1", "--max-mutants", "1")
            self.assertEqual((code, report["summary"]["timed_out"], report["summary"]["killed"]), (1, 1, 0))
            self.assertEqual(report["mutants"][0]["status"], "timed_out")

    def test_invalid_configuration_exits_2(self):
        with isolated_hermes_home() as home:
            repo = _fixture(home)
            self.assertEqual(_tool("--root", str(repo), "--base", "no-such-ref")[0], 2)
            self.assertEqual(_tool("--root", str(repo), "--base=--evil")[0], 2)
            self.assertEqual(_tool("--root", str(home / "nope"))[0], 2)
            self.assertEqual(_tool("--root", str(repo), "--files", "pkg/__init__.py")[0], 2)
            self.assertEqual(_tool("--root", str(repo), "--all", "--workers", "0")[0], 2)
            self.assertEqual(_tool("--root", str(repo), "--all", "--min-kill-rate", "101")[0], 2)
            with mock.patch.dict(os.environ, {"FACTONIO_MAX_MUTANTS": "many"}):
                self.assertEqual(_tool("--root", str(repo), "--all")[0], 2)
            bad_manifests = ({}, {"schema_version": 2, "targets": MANIFEST["targets"]}, {**MANIFEST, "targets": []},
                             {**MANIFEST, "targets": [{"path": "../x.py", "tests": ["t"]}]},
                             {**MANIFEST, "targets": [{"path": "pkg/missing.py", "tests": ["t"]}]},
                             {**MANIFEST, "targets": [{"path": "pkg/calc.py", "tests": ["not a module"]}]},
                             {**MANIFEST, "targets": [{"path": "pkg/calc.py", "tests": []}]},
                             {**MANIFEST, "targets": ["pkg/calc.py"]},
                             {**MANIFEST, "package_alias": "no-dash"}, {**MANIFEST, "max_mutants": True},
                             {**MANIFEST, "min_kill_rate": float("nan")}, {**MANIFEST, "per_mutant_timeout_s": 0},
                             *({**MANIFEST, "source_root": bad} for bad in ("../x", "/tmp", "", "pkg/", "missing",
                                                                            "pkg/calc.py", "a b", 1, "link")))
            (repo / "link").symlink_to(repo / "pkg", target_is_directory=True)
            for manifest in bad_manifests:
                _write(repo, "bad.json", json.dumps(manifest))
                self.assertEqual(_tool("--root", str(repo), "--manifest", "bad.json", "--all")[0], 2, manifest)
            _write(repo, "bad.json", "{")
            self.assertEqual(_tool("--root", str(repo), "--manifest", "bad.json", "--all")[0], 2)
            self.assertEqual(_tool("--root", str(repo), "--manifest", str(home / "absent.json"), "--all")[0], 2)

    def test_text_output_and_mutation_hook_through_the_harness(self):
        from factonio.harness import run_harness_hooks

        with isolated_hermes_home() as home:
            repo = _fixture(home, tests=WEAK)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(mutation_check.main(["--root", str(repo), "--base", "main"]), 1)
            text = out.getvalue()
            self.assertIn("mutation: 0/3 killed (0.0%, floor 80%)", text)
            self.assertIn("SURVIVED pkg/calc.py:2 GtE->Gt", text)
            hook = _mut(command=f"{sys.executable} {TOOL} --json", manifest_path=".factonio/mutation_manifest.json",
                        min_kill_rate=80, max_mutants=10, changed_only=True)
            res = run_harness_hooks(repo, hooks=[hook], base_ref="main")
            self.assertEqual(res["failed_required"], ["mutants"])
            _write(repo, "tests/test_calc.py", STRONG)
            res = run_harness_hooks(repo, hooks=[hook], base_ref="main")
            self.assertTrue(res["ok"], res["results"][0]["stderr"])


def _adult_tests(call: str = "is_adult({})", *, strong: bool, imports: str = "") -> str:
    body = (f"        self.assertTrue({call.format(18)})\n        self.assertFalse({call.format(17)})\n" if strong
            else f"        {call.format(30)}\n")
    return f"import unittest\n{imports}\nfrom pkg.calc import is_adult\n\n\nclass T(unittest.TestCase):\n" \
           f"    def test_adult(self):\n{body}"


ADULT = "def is_adult(age):\n        return age >= 18\n"
GUARDED = {
    "name-ne-main": 'if __name__ != "__main__":\n    ' + ADULT + "else:\n    print(1 == 2)\n",
    "main-else": 'if "__main__" == __name__:\n    print(1 == 2)\nelse:\n    ' + ADULT,
    "type-checking-else": "import typing\n\nif typing.TYPE_CHECKING:\n    X = 1 == 2\nelse:\n    " + ADULT,
    "not-type-checking": "from typing import TYPE_CHECKING\n\nif not TYPE_CHECKING:\n    " + ADULT
                         + "else:\n    X = 1 == 2\n",
}
SYNC_DECORATED = "import functools\n\n\n@functools.lru_cache(maxsize={})\ndef is_adult(age):\n    return age >= 18\n"
ASYNC_DECORATED = ("def deco(*args):\n    return lambda fn: fn\n\n\n@deco(\n    {},\n    'multiline',\n)\n"
                   "async def is_adult(age):\n    return age >= 18\n")
METHOD_DECORATED = ("import functools\n\n\nclass C:\n    @staticmethod\n    @functools.lru_cache(maxsize={})\n"
                    "    def is_adult(age):\n        return age >= 18\n\n\nis_adult = C.is_adult\n")


class TestMutationCheckFixRound1(unittest.TestCase):
    """Fail-closed scope: canonical manifest paths, exact guard branches and decorator-inclusive functions."""

    def _weak_then_strong(self, repo: Path, argv: tuple[str, ...], strong_tests: str) -> None:
        code, report = _tool("--root", str(repo), *argv)
        self.assertEqual((code, [(m["op"], m["status"]) for m in report["mutants"]]), (1, [("GtE->Gt", "survived")]),
                         report)
        _write(repo, "tests/test_calc.py", strong_tests)
        code, report = _tool("--root", str(repo), *argv)
        self.assertEqual((code, report["summary"]["killed"], report["summary"]["total"]), (0, 1, 1), report)

    def test_guard_sites_keep_runtime_branches(self):
        import ast

        lines = {name: [(s.line, s.op) for s in mutation_check.collect_sites(ast.parse(src))]
                 for name, src in GUARDED.items()}
        self.assertEqual(lines, {"name-ne-main": [(3, "GtE->Gt")], "main-else": [(5, "GtE->Gt")],
                                 "type-checking-else": [(7, "GtE->Gt")], "not-type-checking": [(5, "GtE->Gt")]})
        other = mutation_check.collect_sites(ast.parse('if __name__ == "pkg.mod":\n    X = 1 == 2\n'))
        self.assertEqual([s.op for s in other], ["Eq->NotEq", "Eq->NotEq"])
        main = mutation_check.collect_sites(ast.parse('if __name__ == "__main__":\n    X = 1 == 2\nelse:\n    Y = 3 < 4\n'))
        self.assertEqual([(s.line, s.op) for s in main], [(4, "Lt->LtE")])

    def test_runtime_guard_branches_are_mutated_in_differential_and_all_modes(self):
        for name, head in GUARDED.items():
            for argv in (("--base", "main"), ("--all",)):
                with self.subTest(guard=name, mode=argv[0]), isolated_hermes_home() as home:
                    repo = _fixture(home, tests=_adult_tests(strong=False), head=head)
                    self._weak_then_strong(repo, argv, _adult_tests(strong=True))

    def test_decorator_only_edits_select_the_decorated_function(self):
        cases = {"sync": (SYNC_DECORATED, "is_adult({})", ""),
                 "async-multiline": (ASYNC_DECORATED, "asyncio.run(is_adult({}))", "import asyncio\n"),
                 "method": (METHOD_DECORATED, "is_adult({})", "")}
        tree = __import__("ast").parse(ASYNC_DECORATED.format(1))
        self.assertEqual([(r.start, r.stop) for r in mutation_check.function_ranges(tree)], [(1, 3), (5, 11)])
        for name, (template, call, imports) in cases.items():
            with self.subTest(case=name), isolated_hermes_home() as home:
                repo = _fixture(home, tests=_adult_tests(call, strong=False, imports=imports),
                                base=template.format(1), head=template.format(2))
                diff = _git(repo, "diff", "-U0", "main", "--", "pkg/calc.py")
                self.assertNotIn("+    return", diff)  # decorator-only edit
                self._weak_then_strong(repo, ("--base", "main"),
                                       _adult_tests(call, strong=True, imports=imports))

    def test_noncanonical_manifest_targets_exit_2(self):
        with isolated_hermes_home() as home:
            repo = _fixture(home, tests=WEAK)
            for path in ("./pkg/calc.py", "pkg//calc.py", "pkg/./calc.py", str(repo / "pkg" / "calc.py"),
                         "../escape.py", "pkg\\calc.py", "pkg/calc.py/", "pkg/*.py", " pkg/calc.py",
                         "pkg/calc.py\n", "pkg/calc.txt"):
                manifest = {**MANIFEST, "targets": [{"path": path, "tests": ["tests.test_calc"]}]}
                _write(repo, "bad.json", json.dumps(manifest))
                for argv in (("--base", "main"), ("--all",)):
                    self.assertEqual(_tool("--root", str(repo), "--manifest", "bad.json", *argv)[0], 2, (path, argv))

    def test_files_arguments_normalize_to_canonical_targets(self):
        with isolated_hermes_home() as home:
            repo = _fixture(home, tests=WEAK)
            reports = [_tool("--root", str(repo), *argv) for argv in
                       (("--base", "main"), ("--all",), ("--files", "pkg/calc.py"), ("--files", "./pkg/calc.py"),
                        ("--files", "pkg//calc.py"), ("--files", str(repo / "pkg" / "calc.py")))]
            self.assertEqual({(code, json.dumps(r["summary"], sort_keys=True), tuple(r["files"])) for code, r in reports},
                             {(1, json.dumps(reports[0][1]["summary"], sort_keys=True), ("pkg/calc.py",))})
            self.assertEqual(reports[0][1]["summary"]["survived"], 3)
            outside = home / "outside.py"
            outside.write_text("X = 1\n", encoding="utf-8")
            for bad in ("../outside.py", str(outside), "pkg", ".", "pkg/*.py", "pkg/__init__.py"):
                self.assertEqual(_tool("--root", str(repo), "--files", bad)[0], 2, bad)


class TestMutationManifestWiring(unittest.TestCase):
    def test_required_mutation_core_hook_and_manifest(self):
        from factonio.harness import validate_hooks, validate_sensitivity_probes

        manifest = json.loads((PLUGIN_ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        hook = {h["name"]: h for h in validate_hooks(manifest["hooks"])}["mutation-core"]
        self.assertEqual({k: hook[k] for k in ("kind", "optional", "command", *FULL)},
                         {"kind": "mutation", "optional": False, "command": "python3 tools/mutation_check.py", **FULL})
        mutants = json.loads((PLUGIN_ROOT / ".factonio" / "mutation_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([t["path"] for t in mutants["targets"]], PURE_CORE_TARGETS)
        self.assertEqual({k: mutants[k] for k in ("min_kill_rate", "max_mutants", "workers", "per_mutant_timeout_s")},
                         {"min_kill_rate": 80, "max_mutants": 60, "workers": 4, "per_mutant_timeout_s": 20})
        polyglot = {p for p in PURE_CORE_TARGETS if "/harness/profiles" in p or "/harness/schema" in p}
        dep, reports = ["tests.test_mutation_hardening_dep_cache"], ["tests.test_mutation_hardening_reports"]
        self.assertEqual({t["path"]: t["tests"] for t in mutants["targets"]},
                         {p: dep if p.endswith("dep_policy.py") else reports if "/reports" in p else
                          ["tests.test_v2_taxonomy"] if p.endswith("projections/taxonomy.py") else
                          ["tests.test_harness_gap_report"] if p.endswith("harness/gaps.py") else
                          ["tests.test_feature_flags"] if p.endswith("harness/flags.py") else
                          ["tests.test_o11y_starters"] if p.endswith("harness/o11y_starter.py") else
                          ["tests.test_python_architecture_rules"] if p.endswith("harness/arch_starter.py") else
                          ["tests.test_starter_helpers"] if p.endswith("harness/structure_starter.py") else
                          ["tests.test_otlp_core"] if p.endswith("metrics/otlp.py") else
                          ["tests.test_mutation_hardening_land_gate"] if p.endswith("verification/land_gate.py") else
                          ["tests.test_deferred_criteria"] if p.endswith("verification/deferred_criteria.py") else
                          ["tests.test_build_progress.TestBuildProgressCore"] if p.endswith("metrics/build_progress.py") else
                          ["tests.test_findings_ledger"] if p.endswith(("/findings_ledger.py", "/rounds.py")) else
                          ["tests.test_retry_limit"] if p.endswith("/retry_assessment.py") else [
                             *(reports if p in _REPORT_PORT_TARGETS else []),
                             *(["tests.test_mutation_hardening", *(["tests.test_findings_ledger"]
                                                                       if p.endswith("/panel.py") else [])]
                               if p in _HARDENING_TARGETS
                               else ["tests.test_mutation_hardening_core", *(["tests.test_mutation_hardening_profiles"]
                                                                              if p in polyglot else [])]),
                             *(dep if p in _DEP_CACHE_TARGETS else []),
                             *([_ARCH_RULES] if "/harness/profiles" in p else [])]
                          for p in PURE_CORE_TARGETS})
        probes = validate_sensitivity_probes(manifest["sensitivity_probes"])
        self.assertEqual([p["name"] for p in probes],
                         ["eval-skills-bloat-sensitivity", "panel-consensus-trace-sensitivity",
                          "fast-path-trace-sensitivity", "publish-merge-trace-sensitivity",
                          "desktop-arch-purity-sensitivity", "desktop-arch-sdk-sensitivity"])
        for desktop in probes[-2:]:
            self.assertEqual(desktop["command"], "bun run desktop:arch")
            self.assertIn('bun "$d/tools/desktop/desktop-gate.ts" arch', desktop["negative_command"])
        self.assertIn('@hermes/plugin-sdk', probes[-1]["negative_command"])
        self.assertIn('src/desktop/components/', probes[-1]["negative_command"])
        self.assertIn("mutation-core", (PLUGIN_ROOT / ".factonio" / "verify.md").read_text(encoding="utf-8"))

    def test_all_sample_plans_mutants_in_every_pure_core_target(self):
        # Plan only (no test runs): CI's `harness` job runs the live `mutation-core` hook on every PR.
        manifest = mutation_check.load_manifest(PLUGIN_ROOT / ".factonio" / "mutation_manifest.json", PLUGIN_ROOT)
        planned = mutation_check.plan_mutants(PLUGIN_ROOT, manifest["targets"], None)
        selected = mutation_check.select_mutants(planned, manifest["max_mutants"])
        self.assertEqual(len(selected), 60)
        self.assertEqual(sorted({m["target"]["path"] for m in selected}), sorted(PURE_CORE_TARGETS))
        for item in selected:
            mutated = mutation_check.apply_mutation(item["source"], item["site"])
            self.assertNotEqual(mutated, item["source"], item["target"]["path"])
            compile(mutated, item["target"]["path"], "exec")

    def test_committed_sensitivity_probe_is_sensitive_and_read_only(self):
        from factonio.harness import prove_probe_sensitivity

        manifest = json.loads((PLUGIN_ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        probe = manifest["sensitivity_probes"][0]
        res = prove_probe_sensitivity(str(PLUGIN_ROOT), command=probe["command"],
                                      negative_command=probe["negative_command"], timeout=probe.get("timeout", 120))
        self.assertTrue(res["sensitive"], res["errors"])
        self.assertEqual(res["negative_result"]["exit_code"], probe["exit_code"])


class TestMutationSkillContracts(unittest.TestCase):
    def _skill(self, name: str) -> str:
        return (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")

    def test_implement_separates_mutation_hardening_tests(self):
        section = self._skill("build").split("### 2b. Pre-PR Code and Comment Hygiene", 1)[1].split("### 2c.", 1)[0]
        for needle in ("**Mutation-hardening tests:**", "`mutation` hook", "dedicated test file"):
            self.assertIn(needle, section)

    def test_verify_blackbox_proves_probe_sensitivity(self):
        text = self._skill("verify-behavior")
        for needle in ("hermes factonio harness prove-sensitivity", "rigor: high", "vacuous", "unrunnable",
                       "flag it for removal"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
