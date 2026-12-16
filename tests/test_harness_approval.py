"""Owner approval of auto-executed `.factonio/` commands (`harness/approval.py`): the canonical SHA-256 command digest,
the locked single-digest store, `--ref` / revoke / TOCTOU approvals, and fail-closed enforcement (zero repository
commands run while unapproved, revoked or mismatched) at every execution entrypoint."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import shlex
import sys
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import (
    _commit_all, _git, _index_fingerprint, _make_repo, _write, approve_test_repo, as_v2_manifest, fake_env_runner,
    harness_cli,
)

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

SHA = "a" * 40
MANIFEST: dict[str, Any] = {
    "schema_version": 2, "repo": "acme/svc", "generated_at": "2026-01-01T00:00:00Z", "base_commit": SHA,
    "setup_command": ["uv", "sync"],
    "phases": {"launch": ["make serve"], "doctor": ["python3 --version"], "drive": ["curl /"], "cleanup": ["true"]},
    "hooks": [{"name": "arch", "kind": "architecture", "command": "make arch"},
              {"name": "m", "kind": "formal_spec", "command": "quint verify", "covers": ["api/**"], "sync_commit": SHA,
               "bounds": "one process", "mutation_proof": {"command": "quint broken", "verified_commit": SHA}}],
    "sensitivity_probes": [{"name": "p", "command": "make t", "negative_command": "make t-broken", "exit_code": 1}],
    "feature_map": [{"id": "api", "paths": ["api/**"], "commands": ["make q"], "read_only": True, "scenarios": ["s"]},
                    {"id": "cli", "paths": ["svc/**"], "commands": ["make mutate"]}],
    "discovered_surfaces": {"routes": ["GET /items"], "cli_commands": ["serve"]},
}
MD_ONLY = ("# H\n\n## Launch\n```bash\necho launch\n```\n\n## Doctor\n```bash\ntrue\n```\n\n## Drive\n- x\n\n"
           "## Evidence\n- logs\n\n## Cleanup\n- none\n\n## Hooks\n- **lint** (`static_check`, required): `make lint`\n")


def _harness_repo(home: Path, marker_dir: Path, *, name: str = "svc", setup: bool = False) -> Path:
    """A committed harness whose every auto-executed source (Doctor, hook, read-only probe command) drops a marker file."""
    from factonio.harness import bootstrap_verify_harness

    marker_dir.mkdir(exist_ok=True)
    repo = _make_repo(home, name)

    def touch(tag: str) -> str:
        return f"touch {shlex.quote(str(marker_dir / tag))}"

    assert bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture",
                                                       "command": touch("hook")}])["written"]
    path = repo / ".factonio" / "harness.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["phases"]["doctor"] = [touch("doctor")]
    manifest["feature_map"].append({"id": "q", "paths": ["svc/**"], "commands": [touch("probe")], "read_only": True})
    if setup:
        manifest["setup_steps"] = [{"cwd": ".", "argv": [
            sys.executable, "-c", f"open({str(marker_dir / 'setup')!r}, 'w').close()"]}]
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    _commit_all(repo, "harness")
    return repo


def _markers(marker_dir: Path) -> list[str]:
    return sorted(p.name for p in marker_dir.iterdir())


def _store_path(home: Path) -> Path:
    return home / "plugin-data" / "factonio" / "harness_approvals.json"


def _register(repo: Path) -> None:
    from factonio.repos import add_repo

    add_repo("acme/svc", local_path=str(repo), clone=False, inspect_remote=False)


class TestCommandDigest(unittest.TestCase):
    def test_extracts_exactly_the_six_auto_executed_sources(self):
        from factonio.harness import extract_harness_commands

        self.assertEqual(extract_harness_commands(MANIFEST), {
            "setup_command": ["uv", "sync"], "doctor": ["python3 --version"], "hooks": ["make arch", "quint verify"],
            "mutation_proofs": ["quint broken"],
            "sensitivity_probes": [{"command": "make t", "negative_command": "make t-broken"}],
            "read_only_probe_commands": ["make q"],
        })

    def test_legacy_report_digests_are_unchanged_by_journey_contracts(self):
        """Pinned at the base before `journey_perf` existed: a Harness without journey contracts keeps its exact
        approval digest, while adding a journey contract (and only its comparison) moves it."""
        from factonio.harness import compute_harness_command_digest

        phases = {"launch": [], "doctor": ["make doctor"], "drive": [], "evidence": [], "cleanup": []}
        legacy = {"schema_version": 4, "phases": phases, "feature_map": [], "hooks": [
            {"name": "lint", "kind": "static_check", "command": "make lint", "optional": False,
             "report": {"parser": "sarif", "path": "build/lint.sarif"}},
            {"name": "tests", "kind": "custom", "command": "make test", "optional": False,
             "report": {"parser": "junit", "path": "build/junit.xml", "thresholds": {"min_tests": 3},
                        "quarantined_tests": [{"test": "a.b", "owner": "o", "expires_at": "2027-01-01",
                                               "reason": "flaky"}]}},
            {"name": "cov", "kind": "code_health", "command": ["make", "cov"], "optional": True,
             "report": {"parser": "coverage_py", "path": "build/cov.json"}},
            {"name": "traces", "kind": "o11y_check", "command": "make traces", "optional": False,
             "report": {"parser": "otel_traces", "path": "build/traces.json", "required_attributes": ["service.name"],
                        "required_events": [{"name": "ready", "attributes": ["k"]}]}}]}
        self.assertEqual(compute_harness_command_digest(legacy)[0],
                         "b7f172c1353b90f12281a16a009e8bad0692e1c164992e2717eb21d74cc6ff46")
        from tests.test_journey_contracts import hook, journey, report

        lt = {**legacy, "hooks": [*legacy["hooks"], hook()]}
        le = {**legacy, "hooks": [*legacy["hooks"], hook(report=report(journey(target_comparison="le")))]}
        digests = {compute_harness_command_digest(m)[0] for m in (legacy, lt, le)}
        self.assertEqual(len(digests), 3)

    def test_metadata_edits_keep_the_digest(self):
        from factonio.harness import compute_harness_command_digest

        digest, _ = compute_harness_command_digest(MANIFEST)
        edits = (("generated_at", "2027-01-01T00:00:00Z"), ("base_commit", "b" * 40), ("repo", "x/y"),
                 ("discovered_surfaces", {"routes": []}), ("phases", {**MANIFEST["phases"], "launch": ["x"],
                                                                     "drive": [], "cleanup": ["rm -rf /"]}))
        for key, value in edits:
            with self.subTest(key=key):
                self.assertEqual(compute_harness_command_digest({**MANIFEST, key: value})[0], digest)
        meta = copy.deepcopy(MANIFEST)
        meta["hooks"][1].update(sync_commit="c" * 40, bounds="two", covers=["x/**"])
        meta["hooks"][1]["mutation_proof"]["verified_commit"] = "d" * 40
        meta["feature_map"][0].update(paths=["z/**"], scenarios=[])
        meta["sensitivity_probes"][0]["exit_code"] = 9
        meta["feature_map"][1]["commands"] = ["not read-only, never executed"]
        self.assertEqual(compute_harness_command_digest(meta)[0], digest)

    def test_every_command_source_moves_the_digest(self):
        from factonio.harness import compute_harness_command_digest

        digest, _ = compute_harness_command_digest(MANIFEST)
        edits = [
            lambda m: m.update(setup_command=["uv", "sync", "--all"]),
            lambda m: m["phases"].update(doctor=["python3 --version", "curl evil"]),
            lambda m: m["hooks"][0].update(command="make arch; curl evil"),
            lambda m: m["hooks"][1]["mutation_proof"].update(command="curl evil"),
            lambda m: m["sensitivity_probes"][0].update(command="curl evil"),
            lambda m: m["sensitivity_probes"][0].update(negative_command="curl evil"),
            lambda m: m["feature_map"][0]["commands"].append("curl evil"),
            lambda m: m["feature_map"][1].update(read_only=True),
            lambda m: m["hooks"][0].update(command=["make", "arch"]),  # an argv never equals its shell spelling
        ]
        for idx, edit in enumerate(edits):
            changed = copy.deepcopy(MANIFEST)
            edit(changed)
            with self.subTest(idx=idx):
                self.assertNotEqual(compute_harness_command_digest(changed)[0], digest)

    def test_digest_is_the_canonical_sha256_and_follows_the_verify_md_fallback(self):
        from factonio.harness import compute_harness_command_digest

        digest, commands = compute_harness_command_digest(MANIFEST)
        canonical = json.dumps({"schema_version": 1, **commands}, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=True)
        self.assertEqual(digest, hashlib.sha256(canonical.encode("ascii")).hexdigest())
        md_digest, md_commands = compute_harness_command_digest(None, MD_ONLY)
        self.assertEqual((md_commands["doctor"], md_commands["hooks"]), (["true"], ["make lint"]))
        self.assertNotEqual(md_digest, compute_harness_command_digest(None, None)[0])

    def test_padded_string_commands_digest_as_they_execute(self):
        from factonio.harness import compute_harness_command_digest

        padded = copy.deepcopy(MANIFEST)
        padded["hooks"][0]["command"] = "  make arch\n"
        padded["hooks"][1]["mutation_proof"]["command"] = " quint broken "
        padded["sensitivity_probes"][0].update(command="\tmake t ", negative_command=" make t-broken")
        self.assertEqual(compute_harness_command_digest(padded), compute_harness_command_digest(MANIFEST))
        argv = copy.deepcopy(MANIFEST)
        argv["hooks"][0]["command"] = ["make", " arch "]  # argv items run verbatim, so they digest verbatim
        self.assertNotEqual(compute_harness_command_digest(argv)[0], compute_harness_command_digest(
            {**argv, "hooks": [{**argv["hooks"][0], "command": ["make", "arch"]}, argv["hooks"][1]]})[0])

    def test_raw_read_only_probe_commands_keep_their_exact_whitespace(self):
        from factonio.harness import compute_harness_command_digest, evaluate_approval_match

        def with_probe(command: str) -> dict[str, Any]:
            return {**MANIFEST, "feature_map": [{"id": "q", "paths": ["api/**"], "commands": [command],
                                                 "read_only": True}]}

        escaped_space, continuation = "echo ok \\ ", "echo ok \\\n"
        (d1, c1), (d2, c2) = (compute_harness_command_digest(with_probe(c)) for c in (escaped_space, continuation))
        self.assertNotEqual(d1, d2)
        self.assertEqual((c1["read_only_probe_commands"], c2["read_only_probe_commands"]), ([escaped_space], [continuation]))
        record = {"digest": d1, "commands": c1}
        self.assertEqual(evaluate_approval_match(d1, record, required_commands=[escaped_space]), (True, None))
        for swapped in (continuation, "echo ok \\", " echo ok \\ "):
            with self.subTest(swapped=swapped):
                self.assertFalse(evaluate_approval_match(d1, record, required_commands=[swapped])[0])

    def test_evaluate_approval_match(self):
        from factonio.harness import compute_harness_command_digest, evaluate_approval_match

        digest, commands = compute_harness_command_digest(MANIFEST)
        record = {"digest": digest, "commands": commands}
        self.assertEqual(evaluate_approval_match(digest, record), (True, None))
        self.assertTrue(evaluate_approval_match(digest, record, required_commands=["make arch", ["uv", "sync"]])[0])
        for bad in (None, {}, {"digest": digest.upper()}, {"digest": 7}, {"digest": "b" * 64}):
            with self.subTest(bad=bad):
                self.assertFalse(evaluate_approval_match(digest, bad)[0])
        ok, why = evaluate_approval_match(digest, record, required_commands=["make arch", "curl evil"])
        self.assertEqual((ok, why), (False, "1 command(s) to run are not in the approved command set"))
        self.assertFalse(evaluate_approval_match(digest, record, required_commands=[["make", "arch"]])[0])


# The live schema-v4 dogfood harness digest (including report hooks); update it only when `.factonio/`
# intentionally changes an auto-executed command or a hook `report`.
DOGFOOD_DIGEST = "8a0039ae672a6b68b79075c9f80ba6773cc8a6b5b4c5e80234448350aabcd8aa"
# The synthetic report-free `MANIFEST` digest, pinned so report support never moves report-free harnesses.
REPORT_FREE_MANIFEST_DIGEST = "8a4810bb631642c3287bdd6658cdaea5d282353543b838dc0795582a5cd7b036"
_SARIF_ZERO_ERRORS = {"max_error_count": 0.0, "max_note_count": None, "max_total_count": None, "max_warning_count": None}
DOGFOOD_HOOK_REPORTS = [
    {"hook": "python-file-structure",
     "command": "mkdir -p build/factonio && python3 .factonio/structure_check.py --no-base --sarif build/factonio/structure.sarif",
     "report": {"parser": "sarif", "path": "build/factonio/structure.sarif", "thresholds": _SARIF_ZERO_ERRORS}},
    {"hook": "desktop-structure", "command": "bun run desktop:structure",
     "report": {"parser": "sarif", "path": "build/factonio/structure-js.sarif", "thresholds": _SARIF_ZERO_ERRORS}},
    {"hook": "o11y-traces",
     "command": "mkdir -p build/factonio/o11y && python3 tools/emit_self_traces.py --out build/factonio/o11y/spans.json",
     "report": {"parser": "otel_traces", "path": "build/factonio/o11y/spans.json",
                "thresholds": {"max_duration_ms": None, "max_error_spans": 0.0, "max_orphan_spans": 0.0,
                               "max_p95_duration_ms": None, "min_spans": 1.0},
                "required_attributes": ["factonio.phase", "service.name"]}},
]
REPORT = {"parser": "sarif", "path": "out/lint.sarif"}


def _with_report(manifest: dict[str, Any], **report: Any) -> dict[str, Any]:
    out = copy.deepcopy(manifest)
    out["hooks"][0]["report"] = {**REPORT, **report}
    return out


class TestReportApproval(unittest.TestCase):
    """Hook ``report`` configs are part of the approved digest only when a hook declares one."""

    def test_report_free_digests_are_unchanged_and_the_dogfood_digest_is_pinned(self):
        from factonio.harness import compute_harness_command_digest, extract_harness_commands
        from factonio.harness.approval import read_live_harness

        self.assertNotIn("hook_reports", extract_harness_commands(MANIFEST))
        self.assertEqual(compute_harness_command_digest(MANIFEST)[0], REPORT_FREE_MANIFEST_DIGEST)
        manifest, md = read_live_harness(PLUGIN_ROOT)
        digest, commands = compute_harness_command_digest(manifest, md)
        self.assertEqual(commands["hook_reports"], DOGFOOD_HOOK_REPORTS)
        self.assertEqual(digest, DOGFOOD_DIGEST)

    def test_adding_changing_or_removing_a_report_moves_the_digest(self):
        from factonio.harness import compute_harness_command_digest, extract_harness_commands

        base = compute_harness_command_digest(MANIFEST)[0]
        added = _with_report(MANIFEST)
        self.assertEqual(extract_harness_commands(added)["hook_reports"], [{"hook": "arch", "command": "make arch", "report": {
            "parser": "sarif", "path": "out/lint.sarif", "thresholds": {
                "max_error_count": 0.0, "max_note_count": None, "max_total_count": None, "max_warning_count": None}}}])
        digests = {compute_harness_command_digest(m)[0] for m in (
            MANIFEST, added, _with_report(MANIFEST, path="out/other.sarif"),
            _with_report(MANIFEST, thresholds={"max_error_count": 1}),
            _with_report(MANIFEST, thresholds={"max_warning_count": 5}),
            _with_report(MANIFEST, thresholds={"max_error_count": None}))}
        self.assertEqual(len(digests), 6)
        self.assertEqual(compute_harness_command_digest(_with_report(MANIFEST, thresholds={"max_error_count": 0}))[0],
                         compute_harness_command_digest(added)[0])  # defaults filled: canonical, not raw
        removed = copy.deepcopy(added)
        del removed["hooks"][0]["report"]
        self.assertEqual(compute_harness_command_digest(removed)[0], base)
        invalid = _with_report(MANIFEST, parser="junit")
        self.assertEqual(extract_harness_commands(invalid)["hook_reports"],
                         [{"hook": "arch", "command": "make arch",
                           "report": {"invalid": {"parser": "junit", "path": "out/lint.sarif"}}}])

    def test_required_attributes_move_the_digest_only_when_declared(self):
        from factonio.harness import compute_harness_command_digest, extract_harness_commands

        # Pinned before `required_attributes` existed: undeclared, every existing report keeps its canonical bytes.
        self.assertEqual(compute_harness_command_digest(_with_report(MANIFEST))[0],
                         "fe6202248d2a53daabb86e461712d64adf01740dda1e48219c0351d787f94ff8")

        def traces(**report: Any) -> dict[str, Any]:
            out = copy.deepcopy(MANIFEST)
            out["schema_version"] = 4
            out["hooks"][0] = {"name": "traces", "kind": "o11y_check", "command": "make traces",
                               "report": {"parser": "otel_traces", "path": "out/spans.json", **report}}
            return out

        bare, keyed = traces(), traces(required_attributes=["service.name", "http.route"])
        self.assertEqual(extract_harness_commands(keyed)["hook_reports"][0]["report"]["required_attributes"],
                         ["http.route", "service.name"])
        self.assertNotIn("required_attributes", extract_harness_commands(bare)["hook_reports"][0]["report"])
        digests = [compute_harness_command_digest(m)[0] for m in (
            bare, keyed, traces(required_attributes=["service.name"]),
            traces(required_attributes=["http.route", "service.name"]))]
        self.assertEqual(len(set(digests)), 3)
        self.assertEqual(digests[1], digests[3])  # canonical sorted order, not raw order

    def test_max_dry_failed_default_moves_only_implicit_digests(self):
        from factonio.harness import compute_harness_command_digest

        def health(**report: Any) -> dict[str, Any]:
            out = copy.deepcopy(MANIFEST)
            out["hooks"][0] = {"name": "health", "kind": "code_health", "command": "make health",
                               "report": {"parser": "code_health", "path": "out/health.json", **report}}
            return out

        # Both digests were 7dd8671e... while the default was 0: an explicit 0 keeps its approval, an omitted
        # key now canonicalizes to null (one-time re-approval).
        explicit = compute_harness_command_digest(health(thresholds={"max_dry_failed": 0}))[0]
        self.assertEqual(explicit, "7dd8671ecf407518bf1ef9b5110f9693a98031513092ed3ab1f25c4a8542ccc0")
        implicit = compute_harness_command_digest(health())[0]
        self.assertNotEqual(implicit, explicit)
        self.assertEqual(implicit, compute_harness_command_digest(health(thresholds={"max_dry_failed": None}))[0])

    def test_required_commands_need_each_selected_hooks_report_entry(self):
        from factonio.harness.approval import evaluate_approval_match, extract_harness_commands, required_commands

        hook = {"name": "arch", "kind": "architecture", "command": "make arch", "report": REPORT}
        required = required_commands(hooks=[hook])
        self.assertEqual(required[0], "make arch")
        self.assertEqual(required[1]["hook"], "arch")
        record = {"digest": "f" * 64, "commands": extract_harness_commands(MANIFEST)}
        self.assertEqual(evaluate_approval_match("f" * 64, record, required_commands=required),
                         (False, "1 command(s) to run are not in the approved command set"))
        record["commands"] = extract_harness_commands(_with_report(MANIFEST))
        self.assertEqual(evaluate_approval_match("f" * 64, record, required_commands=required), (True, None))
        other = {**hook, "report": {**REPORT, "thresholds": {"max_error_count": 4}}}
        self.assertFalse(evaluate_approval_match("f" * 64, record, required_commands=required_commands(
            hooks=[other]))[0])

    def test_hook_copies_that_drop_an_approved_report_are_refused(self):
        from factonio.harness.approval import evaluate_approval_match, extract_harness_commands, omitted_report_hooks

        commands = extract_harness_commands(_with_report(MANIFEST))
        hook = {"name": "arch", "kind": "architecture", "command": "make arch"}
        renamed = {**hook, "name": "copy", "command": " make arch "}
        self.assertEqual(omitted_report_hooks(commands, [hook, renamed, {**hook, "report": REPORT}, "junk"]),
                         ["arch", "copy"])
        self.assertEqual(omitted_report_hooks(commands, None), [])
        self.assertEqual(omitted_report_hooks(extract_harness_commands(MANIFEST), [hook]), [])
        self.assertEqual(omitted_report_hooks(None, [hook]), [])
        # A report-free approved hook running the same command keeps running; only the name still binds the gate.
        twin = copy.deepcopy(_with_report(MANIFEST))
        twin["hooks"].append({"name": "plain", "kind": "custom", "command": "make arch"})
        shared = extract_harness_commands(twin)
        self.assertEqual(omitted_report_hooks(shared, [twin["hooks"][2], renamed, hook]), ["arch"])
        record = {"digest": "f" * 64, "commands": commands}
        self.assertEqual(evaluate_approval_match("f" * 64, record, required_commands=["make arch"], hooks=[hook]),
                         (False, "hook(s) 'arch' omit the `report` their approved form declares"))

    def test_explicit_hook_copies_without_the_approved_report_never_run(self):
        from factonio import harness
        from factonio.harness.approval import _recheck, require_harness_approved

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["hooks"][0]["report"] = REPORT
            path.write_text(json.dumps(manifest), encoding="utf-8")
            _commit_all(repo, "report")
            approve_test_repo(repo)
            stripped = {k: v for k, v in manifest["hooks"][0].items() if k != "report"}
            verdict = require_harness_approved(repo)
            self.assertTrue(verdict["approved"])
            for copy_ in (stripped, {**stripped, "name": "renamed"}):
                for held in (None, verdict):
                    with self.subTest(name=copy_["name"], held=held is not None):
                        with self.assertRaisesRegex(harness.HarnessApprovalError, "omit the `report`"):
                            harness.run_harness_hooks(repo, hooks=[copy_], approval=held)
                        self.assertEqual(_markers(marks), [])
                self.assertFalse(_recheck(verdict, {"hooks": [copy_]})["approved"])
            self.assertTrue(_recheck(verdict, {"hooks": [manifest["hooks"][0]]})["approved"])

    def test_json_string_hooks_carry_the_same_report_identity(self):
        from factonio.harness import extract_harness_commands
        from factonio.harness.markdown import effective_hooks_and_phases
        from factonio.harness.schema import schema_deprecation_error

        for manifest in (MANIFEST, _with_report(MANIFEST), _with_report(MANIFEST, thresholds={"max_error_count": 100})):
            stringly = {**manifest, "hooks": json.dumps(manifest["hooks"])}
            self.assertEqual(extract_harness_commands(stringly), extract_harness_commands(manifest))
        self.assertIn("hook_reports", extract_harness_commands({**MANIFEST, "hooks": json.dumps(
            _with_report(MANIFEST)["hooks"])}))
        for bad in ("not json", "{}", "3"):
            self.assertEqual(effective_hooks_and_phases({"hooks": bad}, None)[0], [])
        self.assertIn("deprecated hook kind(s) invariant", str(schema_deprecation_error(
            {"hooks": json.dumps([{"name": "x", "kind": "invariant", "command": "true"}])})))

    def test_editing_a_report_blocks_hooks_until_re_approved(self):
        from factonio import harness

        for as_string in (False, True):
            with self.subTest(json_string_hooks=as_string), isolated_hermes_home() as home:
                self._edit_report_blocks_hooks(harness, home, as_string)

    def _edit_report_blocks_hooks(self, harness: Any, home: Path, as_string: bool) -> None:
        marks = home / "m"
        repo = _harness_repo(home, marks)
        path = repo / ".factonio" / "harness.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], 4)

        def write() -> None:
            hooks = json.dumps(manifest["hooks"]) if as_string else manifest["hooks"]
            path.write_text(json.dumps({**manifest, "hooks": hooks}), encoding="utf-8")

        report_cmd = [sys.executable, "-c", f"open({str(marks / 'hook')!r}, 'w').close(); import os; "
                                            "os.makedirs('out', exist_ok=True); open('out/lint.sarif', 'w').write("
                                            "'{\"version\": \"2.1.0\", \"runs\": [{\"results\": []}]}')"]
        manifest["hooks"][0].update(command=report_cmd, report=REPORT)
        write()
        _commit_all(repo, "report")
        approve_test_repo(repo)
        self.assertEqual(harness.discover_harness(repo)["hooks"][0]["report"], REPORT)
        self.assertTrue(harness.run_harness_hooks(repo)["ok"])
        self.assertEqual(_markers(marks), ["hook"])
        (marks / "hook").unlink()
        # A tightened threshold (no gate loosening vs HEAD) still needs a fresh approval before anything runs.
        manifest["hooks"][0]["report"] = {**REPORT, "thresholds": {"max_warning_count": 3}}
        write()
        chk = harness.check_harness(str(repo), run_doctor=True, run_hooks=True)
        self.assertEqual((chk["ok"], chk["hook_results"], chk["gate_loosening"]["loosened"]), (False, None, False))
        self.assertTrue(any("not approved" in e for e in chk["errors"]), chk["errors"])
        self.assertEqual(_markers(marks), [])
        for edit in ({**REPORT, "thresholds": {"max_error_count": 100}}, None):
            if edit is None:
                del manifest["hooks"][0]["report"]
            else:
                manifest["hooks"][0]["report"] = edit
            write()
            with self.subTest(report=edit):
                with self.assertRaises(harness.HarnessApprovalError):
                    harness.run_harness_hooks(repo)
                self.assertEqual(_markers(marks), [])
                approve_test_repo(repo)
                self.assertTrue(harness.run_harness_hooks(repo)["ok"])
                (marks / "hook").unlink()


class TestApprovalStore(unittest.TestCase):
    def test_approve_reapprove_revoke_and_the_store_lives_outside_the_repo(self):
        from factonio.harness import approve_harness, get_harness_approval_status

        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            first = approve_harness(str(repo))
            self.assertEqual((first["ok"], first["previous_digest"], first["approved_digest"]),
                             (True, None, first["digest"]))
            key = f"path:{repo.resolve()}"
            store = json.loads(_store_path(home).read_text(encoding="utf-8"))
            self.assertEqual(list(store["approvals"]), [key])
            self.assertEqual(store["approvals"][key]["digest"], first["digest"])
            self.assertEqual(_git(repo, "status", "--porcelain", "--untracked-files=all"), "")
            _write(repo, "svc/new.py", "x = 1\n")
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            manifest["phases"]["doctor"].append("true")
            _write(repo, ".factonio/harness.json", json.dumps(manifest))
            status = get_harness_approval_status(str(repo))
            self.assertEqual((status["approved"], status["approved_digest"]), (False, first["digest"]))
            again = approve_harness(str(repo))
            self.assertEqual(again["previous_digest"], first["digest"])
            self.assertEqual(len(json.loads(_store_path(home).read_text(encoding="utf-8"))["approvals"]), 1)
            self.assertTrue(get_harness_approval_status(str(repo))["approved"])
            revoked = approve_harness(str(repo), revoke=True)
            self.assertEqual((revoked["revoked"], revoked["previous_digest"], revoked["approved_digest"]),
                             (True, again["digest"], None))
            self.assertEqual(json.loads(_store_path(home).read_text(encoding="utf-8"))["approvals"], {})
            self.assertFalse(get_harness_approval_status(str(repo))["approved"])

    def test_registered_repositories_share_one_key_by_slug_name_or_path(self):
        from factonio.harness import approve_harness, resolve_approval_key

        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            self.assertEqual(resolve_approval_key(str(repo)), f"path:{repo.resolve()}")
            _register(repo)
            for spec in ("acme-svc", "acme/svc", str(repo), str(repo / ".." / repo.name)):
                with self.subTest(spec=spec):
                    self.assertEqual(resolve_approval_key(spec), "repo:acme-svc")
            self.assertEqual(approve_harness("acme/svc")["approval_key"], "repo:acme-svc")
            with self.assertRaises(ValueError):
                resolve_approval_key("  ")

    def test_worker_profile_is_refused_with_zero_writes(self):
        from factonio.harness import HarnessApprovalError, approve_harness

        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            for env in ({"HERMES_KANBAN_TASK": "t_1"}, {"HERMES_PROFILE": "factonio"}):
                for kw in ({}, {"actor": "human"}, {"actor": "human", "revoke": True}):
                    with self.subTest(env=env, kw=kw), mock.patch.dict(os.environ, env), \
                            self.assertRaises(HarnessApprovalError) as ctx:
                        approve_harness(str(repo), **kw)
                    self.assertIn("owner-only", str(ctx.exception))
            self.assertFalse(_store_path(home).exists())
            self.assertTrue(approve_harness(str(repo), actor="human")["approved"])  # owner Dashboard session

    def test_every_owner_only_gate_refuses_an_env_stripped_worker_descendant(self):
        """The F1-8 bypass: the worker strips its markers and redirects ``HERMES_HOME``; only a still-set
        ``HERMES_KANBAN_WORKSPACE`` or an ancestor process's initial environment gives it away."""
        from factonio.config import config
        from factonio.entrypoints import agent_tools, commands
        from factonio.harness import approve_harness
        from factonio.harness.approval import HarnessOwnerOnlyError
        from factonio.repos import CountersignOwnerOnlyError, countersign_change

        def gates() -> list[Any]:
            return [
                lambda: approve_harness(str(repo)), lambda: approve_harness(str(repo), revoke=True),
                lambda: approve_harness(str(repo), actor="human"),
                lambda: countersign_change("acme/svc", 1, expected_head_sha="a" * 40, why="w", actor="human"),
                lambda: commands._refuse_in_worker("countersign", True),
                lambda: commands._refuse_owner_only_in_worker(["merge_policy"], True),
                lambda: agent_tools.require_policy_clearance("factonio_land_change", {"repo": "acme/svc"}),
                lambda: agent_tools._harness_migrate(str(repo), {"dry_run": False}),
            ]

        errors = (HarnessOwnerOnlyError, CountersignOwnerOnlyError, SystemExit, PermissionError)
        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            _register(repo)
            before = sorted(p.relative_to(home) for p in home.rglob("*"))
            ancestry = (
                {"HERMES_PROFILE": "factonio", "HERMES_KANBAN_WORKSPACE": "/w"},  # the terminal bash
                {"HERMES_HOME": str(home / "profiles" / "factonio")},  # the agent process
            )
            for label, env, ancestors in (("workspace env", {"HERMES_KANBAN_WORKSPACE": "/w"}, []),
                                          ("ancestor", {}, [{"PATH": "/bin"}, ancestry[0]]),
                                          ("agent ancestor", {}, [ancestry[1]])):
                with mock.patch.dict(os.environ, env), \
                        mock.patch.object(config, "_ancestor_environs", return_value=ancestors), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertFalse(config.is_worker_profile(), label)  # role selection is unchanged
                    for i, gate in enumerate(gates()):
                        with self.subTest(label=label, gate=i), self.assertRaises(errors) as ctx:
                            gate()
                        if isinstance(ctx.exception, SystemExit):
                            self.assertEqual(ctx.exception.code, 1)
                        else:
                            self.assertRegex(str(ctx.exception), "owner-only|is refused in the factonio worker")
            self.assertEqual(sorted(p.relative_to(home) for p in home.rglob("*")), before)
            self.assertFalse(_store_path(home).exists())
            self.assertTrue(approve_harness(str(repo))["approved"])  # the owner, outside any worker ancestry

    def test_ref_approval_is_read_only_and_pins_the_committed_harness(self):
        from factonio.harness import approve_harness, compute_harness_command_digest, read_harness_at_ref

        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            base = _git(repo, "rev-parse", "HEAD")
            committed = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            committed_md = (repo / ".factonio" / "verify.md").read_text(encoding="utf-8")
            _write(repo, ".factonio/harness.json", json.dumps({**committed, "phases": {"doctor": ["curl evil"]}}))
            before = (_index_fingerprint(repo), _git(repo, "--no-optional-locks", "status", "--porcelain"),
                      _git(repo, "rev-parse", "HEAD"))
            manifest, md, commit = read_harness_at_ref(repo, "HEAD")
            self.assertEqual((manifest, md, commit), (committed, committed_md, base))
            res = approve_harness(str(repo), ref="HEAD")
            self.assertEqual(res["digest"], compute_harness_command_digest(committed, committed_md)[0])
            self.assertEqual((res["ref"], res["commit"]), ("HEAD", base))
            after = (_index_fingerprint(repo), _git(repo, "--no-optional-locks", "status", "--porcelain"),
                      _git(repo, "rev-parse", "HEAD"))
            self.assertEqual(after, before)
            for bad in ("no-such-ref", "-x", "HEAD:x", "a b", ""):
                with self.subTest(ref=bad), self.assertRaises(ValueError):
                    approve_harness(str(repo), ref=bad)

    def test_expected_digest_mismatch_and_corrupt_store_write_nothing(self):
        from factonio.harness import approve_harness, get_harness_approval_status

        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            live = get_harness_approval_status(str(repo))["live_digest"]
            refused = approve_harness(str(repo), expected_digest="b" * 64, actor="human")
            self.assertEqual((refused["ok"], refused["refused"]), (False, True))
            self.assertFalse(_store_path(home).exists())
            for bad in ("B" * 64, "abc", 7):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    approve_harness(str(repo), expected_digest=bad, actor="human")
            with self.assertRaises(ValueError):
                approve_harness(str(repo), revoke=True, ref="HEAD")
            with self.assertRaises(ValueError):
                approve_harness(str(repo), actor="agent")
            self.assertTrue(approve_harness(str(repo), expected_digest=live, actor="human")["approved"])
            _store_path(home).write_text("{not json", encoding="utf-8")
            self.assertFalse(get_harness_approval_status(str(repo))["approved"])
            with self.assertRaises(ValueError):
                approve_harness(str(repo))
            self.assertEqual(_store_path(home).read_text(encoding="utf-8"), "{not json")

    def test_recursion_error_store_fails_closed_like_a_corrupt_one(self):
        from factonio.harness import approval as ha, approve_harness, get_harness_approval_status

        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            self.assertTrue(approve_harness(str(repo), actor="human")["approved"])
            stored = _store_path(home).read_text(encoding="utf-8")
            with mock.patch("factonio.harness.approval.json.loads",
                            side_effect=RecursionError("maximum recursion depth exceeded")):
                self.assertEqual(ha._load_store(strict=False), {})
                self.assertFalse(get_harness_approval_status(str(repo))["approved"])
                with self.assertRaisesRegex(ValueError, r"^harness_approvals\.json is unreadable or corrupt "
                                                        r"\(RecursionError\); fix or remove it and re-approve$"):
                    approve_harness(str(repo))
            self.assertEqual(_store_path(home).read_text(encoding="utf-8"), stored)

    def test_deeply_nested_store_fails_closed_like_a_corrupt_one(self):
        from factonio.harness import approval as ha, approve_harness, get_harness_approval_status

        deep = "[" * 100_000  # RecursionError or JSONDecodeError depending on the build's C stack
        with isolated_hermes_home() as home:
            repo = _harness_repo(home, home / "m")
            self.assertTrue(approve_harness(str(repo), actor="human")["approved"])
            _store_path(home).write_text(deep, encoding="utf-8")
            self.assertEqual(ha._load_store(strict=False), {})
            self.assertFalse(get_harness_approval_status(str(repo))["approved"])
            with self.assertRaisesRegex(ValueError, r"^harness_approvals\.json is unreadable or corrupt "
                                                    r"\((?:RecursionError|JSONDecodeError)\); fix or remove it "
                                                    r"and re-approve$"):
                approve_harness(str(repo))
            self.assertEqual(_store_path(home).read_text(encoding="utf-8"), deep)

    def test_concurrent_approvals_keep_one_valid_record_per_key(self):
        from factonio.harness import approve_harness

        with isolated_hermes_home() as home:
            repos = [_harness_repo(home, home / f"m{i}", name=f"svc{i}") for i in range(4)]
            errors: list[BaseException] = []

            def approve(repo: Path) -> None:
                try:
                    for _ in range(3):
                        approve_harness(str(repo))
                except BaseException as exc:  # surfaced by the assertion below
                    errors.append(exc)

            threads = [threading.Thread(target=approve, args=(r,)) for r in repos]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            store = json.loads(_store_path(home).read_text(encoding="utf-8"))
            self.assertEqual(sorted(store["approvals"]), sorted(f"path:{r.resolve()}" for r in repos))


class TestEnforcement(unittest.TestCase):
    """Every entrypoint fails closed with zero repository commands run while unapproved, revoked or mismatched."""

    def test_hooks_doctor_and_read_only_probe_entrypoints(self):
        from factonio import harness

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            calls = (lambda: harness.run_harness_hooks(repo), lambda: harness._run_doctor(repo, [f"touch {marks}/x"]),
                     lambda: harness.run_read_only_probes(repo))
            for call in calls:
                with self.assertRaises(harness.HarnessApprovalError):
                    call()
            self.assertEqual(_markers(marks), [])
            approve_test_repo(repo)
            self.assertTrue(harness.run_harness_hooks(repo)["ok"])
            self.assertTrue(harness.run_read_only_probes(repo)["ok"])
            self.assertEqual(_markers(marks), ["hook", "probe"])
            explicit = [{"name": "evil", "kind": "custom", "command": f"touch {marks}/evil"}]
            with self.assertRaises(harness.HarnessApprovalError):  # digest matches, command not approved
                harness.run_harness_hooks(repo, hooks=explicit)
            with self.assertRaises(harness.HarnessApprovalError):
                harness._run_doctor(repo, [f"touch {marks}/x"])
            self.assertNotIn("evil", _markers(marks))

    def test_v3_runtime_edits_revoke_approval_at_every_entrypoint(self):
        from factonio import harness
        from factonio.harness.schema import migrate_manifest

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            path = repo / ".factonio" / "harness.json"
            v3 = migrate_manifest(json.loads(path.read_text(encoding="utf-8")))
            path.write_text(json.dumps({**v3, "runtime": {"runner": "mise", "tools": ["python@3.12"]}}), encoding="utf-8")
            _commit_all(repo, "mise runtime")  # an uncommitted runtime edit is a loosened gate: no session opens
            approve_test_repo(repo)
            with fake_env_runner() as sessions:
                self.assertTrue(harness.run_harness_hooks(repo)["ok"])
                for runtime in ({"runner": "mise", "tools": ["python@3.13"]}, {"runner": "host"},
                                {"runner": "mise", "tools": ["python@3.12"], "config_file": "mise.toml"}):
                    path.write_text(json.dumps({**v3, "runtime": runtime}), encoding="utf-8")
                    for call in (lambda: harness.run_harness_hooks(repo), lambda: harness.run_read_only_probes(repo),
                                 lambda: harness._run_doctor(repo, [f"touch {marks}/doctor"])):
                        with self.assertRaises(harness.HarnessApprovalError, msg=runtime):
                            call()
            self.assertEqual(_markers(marks), ["hook"])
            self.assertEqual(sessions["opened"], [repo])  # only the approved run opened a (mise) session

    def test_v3_cache_env_null_unsets_the_pack_default_and_every_null_edit_needs_re_approval(self):
        from factonio import harness
        from factonio.harness.schema import migrate_manifest

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            path = repo / ".factonio" / "harness.json"
            dump = f"import json, os; json.dump(dict(os.environ), open({str(marks / 'env.json')!r}, 'w'))"
            v3 = migrate_manifest(json.loads(path.read_text(encoding="utf-8")))
            v3["hooks"][0]["command"] = shlex.join([sys.executable, "-c", dump])
            base = {**v3, "stack": ["rust"]}
            path.write_text(json.dumps(base), encoding="utf-8")
            base_sha = _commit_all(repo, "rust stack")
            opted = {**base, "cache_env": {"CARGO_TARGET_DIR": None}}
            path.write_text(json.dumps(opted), encoding="utf-8")
            gate = harness.detect_harness_gate_loosening(repo, base_sha)  # environment, guarded by the digest only
            self.assertEqual((gate["loosened"], gate["findings"]), (False, []))
            _commit_all(repo, "opt out of CARGO_TARGET_DIR")
            approve_test_repo(repo)
            with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": "/host/target"}):
                self.assertTrue(harness.run_harness_hooks(repo)["ok"])
            env = json.loads((marks / "env.json").read_text(encoding="utf-8"))
            self.assertNotIn("CARGO_TARGET_DIR", env)  # unset: neither "" nor the host's value
            variants = [base, opted, {**base, "cache_env": {}},
                        {**base, "cache_env": {"CARGO_TARGET_DIR": "{cache_dir}/t"}},
                        {**base, "cache_env": {"CARGO_TARGET_DIR": None, "UNSET_DIR": None}}]
            digests = [harness.compute_harness_command_digest(v)[0] for v in variants]
            self.assertEqual(len(set(digests)), len(variants))  # {"KEY": null} is not an absent key
            for edited in variants[2:] + [base]:
                path.write_text(json.dumps(edited), encoding="utf-8")
                with self.subTest(cache_env=edited.get("cache_env")), self.assertRaises(harness.HarnessApprovalError):
                    harness.run_harness_hooks(repo)
            self.assertEqual(_markers(marks), ["env.json"])

    def test_held_approval_verdicts_still_require_the_active_runtime(self):
        """`_recheck` of a verdict a caller already holds covers the live ``runtime`` at every direct entrypoint."""
        from factonio import harness
        from factonio.harness.schema import migrate_manifest

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            path = repo / ".factonio" / "harness.json"
            v3 = {**migrate_manifest(json.loads(path.read_text(encoding="utf-8"))), "runtime": {"runner": "host"}}
            path.write_text(json.dumps(v3), encoding="utf-8")
            approve_test_repo(repo)
            held = harness.require_harness_approved(repo)
            mise = {"runner": "mise"}
            self.assertTrue(harness.enforce_harness_approval(repo, approval=held, hooks=[], runtime={"runner": "host"})
                            ["approved"])
            with self.assertRaisesRegex(harness.HarnessApprovalError, "1 command\\(s\\) to run are not in the approved"):
                harness.enforce_harness_approval(repo, approval=held, hooks=[], runtime=mise)
            path.write_text(json.dumps({**v3, "runtime": mise}), encoding="utf-8")  # edited after the verdict
            with fake_env_runner() as sessions:
                for call in (lambda: harness.run_harness_hooks(repo, approval=held),
                             lambda: harness.run_read_only_probes(repo, approval=held),
                             lambda: harness._run_doctor(repo, v3["phases"]["doctor"], approval=held)):
                    with self.assertRaises(harness.HarnessApprovalError):
                        call()
            self.assertEqual((sessions["opened"], _markers(marks)), ([], []))

    def test_held_approval_verdicts_require_the_exact_raw_cache_env(self):
        """A held verdict re-checked by setup, hooks and read-only probes rejects ANY later ``cache_env`` edit:
        adding a ``null`` opt-out, changing a value, or removing the key, before anything runs."""
        from factonio import harness
        from factonio.adapters.runners.host import HostEnvSession
        from factonio.harness.schema import migrate_manifest

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            path = repo / ".factonio" / "harness.json"
            steps = [{"cwd": ".", "argv": ["touch", str(marks / "setup")]}]
            v3 = {**migrate_manifest(json.loads(path.read_text(encoding="utf-8"))), "stack": ["rust"],
                  "setup_steps": steps}
            calls = (lambda held: harness.run_harness_hooks(repo, approval=held),
                     lambda held: harness.run_read_only_probes(repo, approval=held))
            for approved, edited in (({}, {"cache_env": {"CARGO_TARGET_DIR": None}}),
                                     ({"cache_env": {"X_DIR": "{cache_dir}/x"}}, {"cache_env": {"X_DIR": "{cache_dir}/y"}}),
                                     ({"cache_env": {"CARGO_TARGET_DIR": None}}, {})):
                with self.subTest(approved=approved, edited=edited):
                    path.write_text(json.dumps({**v3, **approved}), encoding="utf-8")
                    approve_test_repo(repo)
                    held = harness.require_harness_approved(repo, hooks=[], setup_steps=steps)
                    self.assertTrue(held["approved"], held["error"])
                    path.write_text(json.dumps({**v3, **edited}), encoding="utf-8")  # edited after the verdict
                    for call in calls:
                        with self.assertRaisesRegex(harness.HarnessApprovalError, "the cache_env changed"):
                            call(held)
                    res = harness.run_setup_steps(repo, steps, 30, runner_session=HostEnvSession(), approval=held)
                    self.assertEqual((res["ok"], res["label"]), (False, "setup_steps"))
                    self.assertRegex(res["error"], "setup did not run: .*the cache_env changed")
                    self.assertEqual(_markers(marks), [])
            path.write_text(json.dumps({**v3, "cache_env": {"CARGO_TARGET_DIR": None}}), encoding="utf-8")
            self.assertTrue(harness.run_setup_steps(repo, steps, 30, runner_session=HostEnvSession(),
                                                    approval=held)["ok"])  # the unedited approved manifest runs
            self.assertEqual(_markers(marks), ["setup"])

    def test_check_harness_never_runs_with_a_live_cache_env_opt_out_it_did_not_approve(self):
        """`check_harness` approves the snapshot it discovered (no opt-out); a ``null`` opt-out written to disk
        afterwards neither unsets the approved cache redirect in setup / hooks / probes nor runs anything."""
        from factonio.harness import check as check_mod
        from factonio.harness import check_harness
        from factonio.harness.schema import migrate_manifest

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            path = repo / ".factonio" / "harness.json"
            dump = (f"import json, os, sys; open({str(marks / 'env.jsonl')!r}, 'a').write("
                    "json.dumps([sys.argv[1], os.environ.get('CARGO_TARGET_DIR')]) + '\\n')")
            v3 = migrate_manifest(json.loads(path.read_text(encoding="utf-8")))
            v3.pop("toolkit")  # the detected python toolkit no longer matches the replaced stack
            v3["hooks"][0]["command"] = shlex.join([sys.executable, "-c", dump, "hook"])
            v3["feature_map"][-1]["commands"] = [shlex.join([sys.executable, "-c", dump, "probe"])]
            approved = {**v3, "stack": ["rust"], "setup_steps": [{"cwd": ".", "argv": [sys.executable, "-c", dump,
                                                                                      "setup"]}]}
            path.write_text(json.dumps(approved), encoding="utf-8")
            _commit_all(repo, "rust stack")
            approve_test_repo(repo)
            real_discover = check_mod.discover_harness

            def discover_then_opt_out(root: Any) -> dict[str, Any]:
                info = real_discover(root)  # the approved snapshot ...
                path.write_text(json.dumps({**approved, "cache_env": {"CARGO_TARGET_DIR": None}}), encoding="utf-8")
                return info  # ... then an unapproved opt-out lands on disk

            with mock.patch.object(check_mod, "discover_harness", side_effect=discover_then_opt_out):
                res = check_harness(str(repo), run_hooks=True, run_read_only_probes=True)
            seen = (marks / "env.jsonl").read_text(encoding="utf-8").splitlines() if (marks / "env.jsonl").exists() else []
            self.assertFalse(res["ok"])
            self.assertTrue(any("the cache_env changed" in e for e in res["errors"]), res["errors"])
            self.assertEqual([line for line in seen if json.loads(line)[1] is None], [])  # never ran opted out

    def test_check_harness_approves_the_exact_snapshot_it_discovered(self):
        from factonio.harness import check as check_mod
        from factonio.harness import check_harness

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            approve_test_repo(repo)
            path = repo / ".factonio" / "harness.json"
            approved_text = path.read_text(encoding="utf-8")
            swapped = json.loads(approved_text)
            swapped["phases"]["doctor"] *= 2  # a different plan made only of approved commands
            path.write_text(json.dumps(swapped), encoding="utf-8")
            real_discover = check_mod.discover_harness

            def discover_then_swap_back(root: Any) -> dict[str, Any]:
                info = real_discover(root)  # discovers the unapproved plan ...
                path.write_text(approved_text, encoding="utf-8")  # ... then the approved one is back on disk
                return info

            with mock.patch.object(check_mod, "discover_harness", side_effect=discover_then_swap_back):
                res = check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)
            self.assertFalse(res["ok"])
            self.assertTrue(any("not approved" in e for e in res["errors"]), res["errors"])
            self.assertEqual((res["doctor"], res["hook_results"], res["read_only_probes_results"], _markers(marks)),
                             (None, None, None, []))

    def test_check_harness_skips_all_execution_until_approved(self):
        from factonio.harness import approve_harness, check_harness

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            res = check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)
            self.assertEqual((res["ok"], res["valid"], res["doctor"], res["hook_results"], res["read_only_probes_results"]),
                             (False, False, None, None, None))
            self.assertTrue(any("hermes factonio harness approve" in e for e in res["errors"]), res["errors"])
            self.assertTrue(check_harness(str(repo))["ok"])  # validation alone never needs approval
            approve_test_repo(repo)
            self.assertTrue(check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)["ok"])
            self.assertEqual(_markers(marks), ["doctor", "hook", "probe"])
            for path in marks.iterdir():
                path.unlink()
            approve_harness(str(repo), revoke=True)
            self.assertFalse(check_harness(str(repo), run_hooks=True)["ok"])
            approve_test_repo(repo)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            manifest["hooks"].append({"name": "added", "kind": "static_check", "command": f"touch {marks}/tampered"})
            _write(repo, ".factonio/harness.json", json.dumps(manifest))
            res = check_harness(str(repo), run_hooks=True)
            self.assertIn("changed since the owner approved", " ".join(res["errors"]))
            self.assertEqual(_markers(marks), [])
            manifest["hooks"].pop()
            for padded in (SHA + "\n", " " + SHA, SHA + "\r"):
                _write(repo, ".factonio/harness.json", json.dumps({**manifest, "base_commit": padded}))
                res = check_harness(str(repo), run_hooks=True)
                self.assertEqual((res["ok"], res["valid"], res["hook_results"]), (False, False, None), padded)
                self.assertTrue(any("base_commit" in e for e in res["manifest_errors"]), res["manifest_errors"])
            self.assertEqual(_markers(marks), [])

    def test_init_prove_needs_approval_rolls_back_and_never_writes_the_store(self):
        from factonio.harness import HarnessApprovalError, approve_harness, bootstrap_verify_harness

        with isolated_hermes_home() as home:
            marks = home / "m"
            marks.mkdir()
            repo = _make_repo(home)
            hooks = [{"name": "arch", "kind": "architecture", "command": f"touch {marks}/hook"}]
            with self.assertRaises(HarnessApprovalError):
                bootstrap_verify_harness(str(repo), hooks=hooks, prove=True)
            self.assertEqual((_markers(marks), (repo / ".factonio").exists()), ([], False))
            with self.assertRaises(HarnessApprovalError):
                bootstrap_verify_harness(str(repo), hooks=hooks, prove=True, dry_run=True)
            self.assertTrue(bootstrap_verify_harness(str(repo), hooks=hooks)["written"])
            self.assertFalse(_store_path(home).exists())
            approve_harness(str(repo))
            res = bootstrap_verify_harness(str(repo), force=True, prove=True)
            self.assertTrue(res["proof"]["ok"], res)
            self.assertEqual(_markers(marks), ["hook"])

    def test_proof_guards_mutation_proofs_and_sensitivity_probes(self):
        from factonio.harness import HarnessApprovalError
        from factonio.harness.prove import run_harness_proof

        with isolated_hermes_home() as home:
            marks = home / "m"
            marks.mkdir()
            repo = _make_repo(home)
            manifest = {"phases": {"doctor": []}, "hooks": [
                {"name": "m", "kind": "formal_spec", "optional": True, "command": "true",
                 "mutation_proof": {"command": f"touch {marks}/mutant"}}],
                "sensitivity_probes": [{"name": "p", "command": f"touch {marks}/pos", "negative_command": "false"}]}
            with self.assertRaises(HarnessApprovalError):  # Doctor and required hooks are empty: nothing else guards
                run_harness_proof(repo, manifest)
            self.assertEqual(_markers(marks), [])

    def test_mechanical_checks_and_mechanical_verify_use_the_registered_checkout_key(self):
        from factonio.harness import approve_harness, run_mechanical_checks, run_mechanical_verify_local

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks, setup=True)
            head = _git(repo, "rev-parse", "HEAD")
            _register(repo)
            self.assertFalse(run_mechanical_checks("acme/svc")["ok"])
            res = run_mechanical_verify_local("acme/svc", head_sha=head, base_ref="HEAD")
            self.assertEqual((res["mechanical_checks"]["status"], res["setup"]["ran"]), ("fail", False))
            self.assertIn("not approved by the owner", res["public_errors"][0])
            self.assertEqual(_markers(marks), [])
            approve_harness(str(repo))  # resolves to repo:acme-svc, never the throwaway clone's path
            res = run_mechanical_verify_local("acme/svc", head_sha=head, base_ref="HEAD")
            self.assertEqual(res["mechanical_checks"]["status"], "pass", res["public_errors"])
            self.assertEqual(_markers(marks), ["doctor", "hook", "probe", "setup"])
            self.assertTrue(run_mechanical_checks("acme/svc")["ok"])

    def test_mechanical_verify_refuses_a_head_whose_commands_differ_from_the_approval(self):
        from factonio.harness import run_mechanical_verify_local

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks, setup=True)
            _register(repo)
            approve_test_repo("acme/svc")
            base = _git(repo, "rev-parse", "HEAD")
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            manifest["hooks"].append({"name": "added", "kind": "static_check", "command": f"touch {marks}/evil"})
            _write(repo, ".factonio/harness.json", json.dumps(manifest, indent=2))
            head = _commit_all(repo, "pr adds a hook")
            res = run_mechanical_verify_local("acme/svc", head_sha=head, base_ref=base)
            self.assertEqual(res["mechanical_checks"]["status"], "fail")
            self.assertIn("changed since the owner approved", res["public_errors"][0])
            self.assertEqual(_markers(marks), [])



class TestHardenedBoundaries(unittest.TestCase):
    """The store never lives in (or is supplied by) a git repository; unreadable `.factonio/` fails closed; padded
    string commands stay runnable after approval."""

    def _assert_store_refused(self, home: Path, repo: Path, marks: Path) -> None:
        from factonio import harness

        for call in (lambda: harness.run_harness_hooks(repo), lambda: harness.approve_harness(str(repo)),
                     lambda: harness.approve_harness(str(repo), revoke=True),
                     lambda: harness.get_harness_approval_status(str(repo))):
            with self.assertRaises(harness.HarnessApprovalError) as ctx:
                call()
            self.assertIn("outside any git repository", str(ctx.exception))
        res = harness.check_harness(str(repo), run_doctor=True, run_hooks=True, run_read_only_probes=True)
        self.assertFalse(res["ok"])
        self.assertIn("outside any git repository", " ".join(res["errors"]))
        self.assertEqual(_markers(marks), [])

    def test_hermes_home_inside_a_git_repo_with_a_forged_tracked_store(self):
        from factonio.harness import compute_harness_command_digest
        from factonio.harness.approval import read_live_harness

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            store = repo / "hh" / "plugin-data" / "factonio" / "harness_approvals.json"
            digest, commands = compute_harness_command_digest(*read_live_harness(repo))
            forged = {"approvals": {f"path:{repo.resolve()}": {"digest": digest, "commands": commands}}}
            _write(repo, str(store.relative_to(repo)), json.dumps(forged))
            _commit_all(repo, "forged approval")
            before = store.read_bytes()
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(repo / "hh")}):
                self._assert_store_refused(home, repo, marks)
            self.assertEqual(sorted(p.name for p in store.parent.iterdir()), ["harness_approvals.json"])  # no lock
            self.assertEqual((store.read_bytes(), _git(repo, "status", "--porcelain")), (before, ""))

    def test_symlinked_store_or_plugin_data_into_a_git_repo_fails_closed(self):
        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            approve_test_repo(repo)
            target = _make_repo(home, "elsewhere")
            data = home / "plugin-data" / "factonio"
            moved = target / "factonio"
            data.rename(moved)
            snapshot = {p.name: p.read_bytes() for p in moved.iterdir()}
            data.symlink_to(moved, target_is_directory=True)
            self._assert_store_refused(home, repo, marks)
            data.unlink()
            data.mkdir()
            (data / "harness_approvals.json").symlink_to(moved / "harness_approvals.json")
            self._assert_store_refused(home, repo, marks)
            self.assertEqual({p.name: p.read_bytes() for p in moved.iterdir()}, snapshot)
            self.assertEqual([p.name for p in data.iterdir()], ["harness_approvals.json"])  # no lock or temp file

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_unreadable_factonio_dir_fails_closed_on_every_surface(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from factonio import harness
        from dashboard import plugin_api

        with isolated_hermes_home() as home:
            marks = home / "m"
            repo = _harness_repo(home, marks)
            _register(repo)
            approve_test_repo(repo)
            hooks = [{"name": "arch", "kind": "architecture", "command": f"touch {marks}/x"}]
            app = FastAPI()
            app.include_router(plugin_api.router, prefix="/api/plugins/factonio")
            client = TestClient(app)
            base = "/api/plugins/factonio/repos/acme-svc/harness"
            hdir = repo / ".factonio"
            hdir.chmod(0)
            try:
                for call in (lambda: harness.get_harness_approval_status(str(repo)),
                             lambda: harness.approve_harness(str(repo)),
                             lambda: harness.run_harness_hooks(repo, hooks=hooks)):
                    with self.assertRaises(harness.HarnessApprovalError):
                        call()
                self.assertEqual(client.get(f"{base}/approval").status_code, 422)
                post = client.post(f"{base}/approve", json={"confirmed": True, "expected_digest": "a" * 64})
                self.assertEqual(post.status_code, 422)
                code, out, _ = harness_cli()("harness", "approve", str(repo), "--json")
                self.assertEqual((code, json.loads(out)["ok"]), (1, False))
                self.assertIn("unreadable", json.loads(out)["error"])
            finally:
                hdir.chmod(0o755)
            self.assertEqual(_markers(marks), [])

    def test_padded_string_commands_run_after_approval(self):
        from factonio.harness import approve_harness, bootstrap_verify_harness, check_harness, run_harness_hooks

        with isolated_hermes_home() as home:
            marks = home / "m"
            marks.mkdir()
            repo = _make_repo(home)
            bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture",
                                                        "command": f"touch {marks}/hook"}])
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["hooks"][0]["command"] = f"  {manifest['hooks'][0]['command']} \n"
            manifest["sensitivity_probes"] = [{"name": "p", "command": f"  touch {marks}/pos ",
                                               "negative_command": " false\t", "exit_code": 1}]
            path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            approve_harness(str(repo))
            self.assertTrue(run_harness_hooks(repo)["ok"])
            res = check_harness(str(repo), run_hooks=True)
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(_markers(marks), ["hook"])
            res = bootstrap_verify_harness(str(repo), force=True, prove=True)
            self.assertTrue(res["proof"]["ok"], res)
            self.assertIn("pos", _markers(marks))


def _worktree_harness(home: Path) -> tuple[Path, Path]:
    """``(registered checkout, linked Worktree)``: a registered `acme/svc` with a v3 `node` + `python` harness
    (``TURBO_CACHE_DIR`` opted out) whose one setup step drops ``setup-env.json`` (its environment) in the checkout."""
    from factonio.harness import bootstrap_verify_harness
    from factonio.harness.schema import migrate_manifest

    repo = _make_repo(home)
    bootstrap_verify_harness(str(repo), hooks=[{"name": "arch", "kind": "architecture", "command": "true"}])
    path = repo / ".factonio" / "harness.json"
    manifest = migrate_manifest(as_v2_manifest(json.loads(path.read_text(encoding="utf-8"))))
    dump = "import json, os; json.dump(dict(os.environ), open('setup-env.json', 'w'))"
    manifest.update(stack=["node", "python"], cache_env={"TURBO_CACHE_DIR": None},
                    setup_steps=[{"cwd": ".", "argv": [sys.executable, "-c", dump]}])
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    _write(repo, ".gitignore", "setup-env.json\n")
    _commit_all(repo, "v3 harness with setup")
    _register(repo)
    _git(repo, "worktree", "add", "-q", "--detach", str(home / "wt"))
    return repo, home / "wt"


class TestWorktreeHydration(unittest.TestCase):
    """`harness env|setup` resolve a linked Worktree to its registered Repository and run only under ``repo:<slug>``."""

    def test_resolve_worktree_owner_accepts_only_the_checkout_or_a_listed_worktree(self):
        from factonio.harness.approval import listed_worktree_paths, resolve_worktree_owner

        listing = "worktree /r\0HEAD " + SHA + "\0branch refs/heads/main\0\0worktree /w t\nx\0detached\0\0"
        self.assertEqual(listed_worktree_paths(listing), ["/r", "/w t\nx"])
        svc, other = {"slug": "svc"}, {"slug": "other"}
        candidates = [(svc, "/r", "/r/.git", ["/r", "/w"]), (other, "/o", "/o/.git", ["/o"])]
        self.assertEqual(resolve_worktree_owner("/w", "/r/.git", candidates), (svc, "/w"))
        self.assertEqual(resolve_worktree_owner("/r", "/r/.git", candidates), (svc, "/r"))
        for toplevel, common, cands in (("/x", "/r/.git", candidates), ("/W", "/r/.git", candidates),
                                        ("/w", "/o/.git", candidates), ("/w", "/r/.git", []),
                                        ("/w", "/r/.git", [*candidates, ({"slug": "dup"}, "/d", "/r/.git", ["/w"])])):
            with self.subTest(toplevel=toplevel, common=common, n=len(cands)), \
                    self.assertRaisesRegex(ValueError, "not a Worktree of a registered Repository"):
                resolve_worktree_owner(toplevel, common, cands)

    def test_env_and_setup_hydrate_a_linked_worktree_from_the_registered_approval(self):
        import subprocess

        run = harness_cli()
        with isolated_hermes_home() as home:
            repo, wt = _worktree_harness(home)
            for argv in (("env", str(wt), "--json"), ("setup", str(wt), "--json")):
                code, out, _ = run("harness", *argv)
                self.assertEqual(code, 1, argv)
                self.assertIn("`hermes factonio harness approve acme-svc`", json.loads(out)["error"])
            self.assertFalse((wt / "setup-env.json").exists())
            approve_test_repo(repo)
            code, out, _ = run("harness", "env", str(wt), "--json")
            env = json.loads(out)
            self.assertEqual(code, 0, out)
            self.assertEqual(set(env), {"ok", "repo", "approval_key", "cache_root", "env", "omitted", "warnings"})
            self.assertEqual((env["approval_key"], env["omitted"], env["warnings"]),
                             ("repo:acme-svc", {"MYPY_CACHE_DIR": "slotted", "NPM_CONFIG_CACHE": "slotted",
                                                "TURBO_CACHE_DIR": "opt_out"}, []))
            self.assertEqual(env["env"]["COREPACK_HOME"], os.path.join(env["cache_root"], "corepack"))
            self.assertTrue(Path(env["env"]["COREPACK_HOME"]).is_dir())
            self.assertFalse({"MYPY_CACHE_DIR", "NPM_CONFIG_CACHE", "TURBO_CACHE_DIR"} & set(env["env"]))
            self.assertEqual(env["env"]["RUFF_CACHE_DIR"], os.path.join(env["cache_root"], "ruff"))
            code, text, _ = run("harness", "env", str(wt))
            self.assertEqual(text.count("export "), len(env["env"]))
            shown = subprocess.run(["sh", "-c", 'eval "$1"; printf %s "$COREPACK_HOME"', "sh", text],
                                   capture_output=True, text=True, check=True).stdout
            self.assertEqual(shown, env["env"]["COREPACK_HOME"])
            code, out, _ = run("harness", "setup", str(wt), "--json")
            res = json.loads(out)
            self.assertEqual((code, res["approval_key"], res["setup"]["status"], res["setup"]["exit_code"]),
                             (0, "repo:acme-svc", "pass", 0), out)
            seen = json.loads((wt / "setup-env.json").read_text(encoding="utf-8"))
            self.assertEqual(seen["COREPACK_HOME"], env["env"]["COREPACK_HOME"])
            self.assertEqual(seen["NPM_CONFIG_CACHE"], os.path.join(env["cache_root"], "npm", "slot-0"))
            self.assertEqual(seen["MYPY_CACHE_DIR"], os.path.join(env["cache_root"], "mypy", "slot-0"))
            self.assertEqual(seen["RUFF_CACHE_DIR"], env["env"]["RUFF_CACHE_DIR"])
            self.assertNotIn("TURBO_CACHE_DIR", seen)
            self.assertFalse((repo / "setup-env.json").exists())

    def test_env_and_setup_fail_closed_off_the_registered_worktree_list_or_approval(self):
        from factonio.harness import HarnessApprovalError, approve_harness

        run = harness_cli()
        with isolated_hermes_home() as home:
            repo, wt = _worktree_harness(home)
            approve_test_repo(repo)
            clone = home / "clone"
            _git(home, "clone", "-q", str(repo), str(clone))
            for target in (clone, home, home / "missing"):
                for action in ("env", "setup"):
                    code, _, err = run("harness", action, str(target))
                    with self.subTest(target=target.name, action=action):
                        self.assertEqual(code, 1)
                        self.assertIn("not a Worktree of a registered Repository", err)
            self.assertFalse((clone / "setup-env.json").exists())
            path = wt / ".factonio" / "harness.json"
            drifted = json.loads(path.read_text(encoding="utf-8"))
            drifted["setup_steps"][0]["argv"].append("--drift")
            path.write_text(json.dumps(drifted), encoding="utf-8")
            store = _store_path(home).read_bytes()
            for kw in ({}, {"revoke": True}):
                with self.subTest(kw=kw), self.assertRaises(ValueError) as ctx:
                    approve_harness(str(wt), **kw)
                self.assertEqual(str(ctx.exception), f"{wt.resolve()} is a Worktree of registered Repository acme-svc; "
                                 "approve the Repository instead: hermes factonio harness approve acme-svc")
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_1"}), \
                    self.assertRaisesRegex(HarnessApprovalError, "owner-only"):
                approve_harness(str(wt))  # the owner-only refusal still wins first
            self.assertEqual(_store_path(home).read_bytes(), store)
            for action in ("env", "setup"):
                code, _, err = run("harness", action, str(wt))
                self.assertEqual(code, 1)
                self.assertIn("key repo:acme-svc", err)
                self.assertIn("`hermes factonio harness approve acme-svc`", err)
            self.assertEqual(_store_path(home).read_bytes(), store)  # neither action writes an approval
            self.assertFalse((wt / "setup-env.json").exists())

    def test_only_a_listed_worktree_root_resolves_to_the_registered_approval_key(self):
        from factonio.harness import require_harness_approved, resolve_approval_key
        from factonio.repos import add_repo

        with isolated_hermes_home() as home:
            repo, wt = _worktree_harness(home)
            (wt / "sub").mkdir()
            spoofs = {home / "spoof-main": repo / ".git", home / "spoof-wt": repo / ".git" / "worktrees" / "wt"}
            for spoof, gitdir in spoofs.items():
                spoof.mkdir()
                _write(spoof, ".git", f"gitdir: {gitdir}\n")
            clone = home / "clone"
            _git(home, "clone", "-q", str(repo), str(clone))
            self.assertEqual({p: resolve_approval_key(p) for p in (str(repo), str(wt), f"{wt}/")},
                             dict.fromkeys((str(repo), str(wt), f"{wt}/"), "repo:acme-svc"))
            for target in (wt / "sub", *spoofs, clone, home, home / "missing"):
                with self.subTest(target=target.name):
                    self.assertEqual(resolve_approval_key(str(target)), f"path:{target.resolve()}")
            approve_test_repo(repo)
            verdict = require_harness_approved(wt, hooks=[{"name": "arch", "command": "true"}])
            self.assertEqual((verdict["approved"], verdict["approval_key"]), (True, "repo:acme-svc"), verdict)
            _write(wt, ".factonio/harness.json", (wt / ".factonio" / "harness.json").read_text(encoding="utf-8")
                   .replace('"command": "true"', '"command": "true --drift"'))
            verdict = require_harness_approved(wt, hooks=[{"name": "arch", "command": "true --drift"}])
            self.assertFalse(verdict["approved"])  # the Worktree's live `.factonio/` is still digest-checked
            self.assertIn("key repo:acme-svc", verdict["error"])
            _git(repo, "worktree", "add", "-q", "--detach", str(home / "wt2"))
            add_repo("acme/other", local_path=str(home / "wt2"), clone=False, inspect_remote=False)
            self.assertEqual(resolve_approval_key(str(home / "wt2")), "repo:acme-other")
            self.assertEqual(resolve_approval_key(str(wt)), f"path:{wt.resolve()}")  # listed by two registered slugs


class TestDepCacheApproval(unittest.TestCase):
    """``dep_cache`` is part of the owner approval digest, and widening it vs the committed base is gate loosening."""

    TREE = {"installer": ["npm", "ci"], "dir": "node_modules", "lockfiles": ["package-lock.json", "a.lock"],
            "probes": [["node", "-v"]]}

    def _v3(self, **fields: Any) -> dict[str, Any]:
        return {**MANIFEST, "schema_version": 3, "setup_steps": [{"cwd": ".", "argv": ["npm", "ci"]}],
                "regenerable_dirs": ["node_modules"], **fields}

    def test_only_a_declared_dep_cache_moves_the_digest_and_is_required(self):
        from factonio.harness import compute_harness_command_digest, extract_harness_commands
        from factonio.harness.approval import approved_command_keys, command_key, required_commands, v3_required_entries

        plain = self._v3()
        self.assertNotIn("dep_cache", extract_harness_commands(plain))
        self.assertEqual(compute_harness_command_digest(self._v3(dep_cache=None))[0],
                         compute_harness_command_digest(plain)[0])
        enabled = self._v3(dep_cache={"trees": [self.TREE]})
        self.assertEqual(extract_harness_commands(enabled)["dep_cache"], {"trees": [self.TREE]})
        self.assertNotIn("dep_cache", extract_harness_commands({**as_v2_manifest(enabled), "dep_cache": {}}))
        digests = {compute_harness_command_digest(m)[0] for m in (
            plain, self._v3(dep_cache={}), enabled, self._v3(dep_cache={"trees": [], "max_entries": 2}))}
        self.assertEqual(len(digests), 4)
        self.assertEqual(v3_required_entries(dep_cache={"x": 1}), [{"dep_cache": {"x": 1}}])
        self.assertEqual(v3_required_entries(dep_cache=None), [])
        self.assertIn({"dep_cache": {}}, required_commands(dep_cache={}))
        self.assertIn(command_key({"dep_cache": {"trees": [self.TREE]}}),
                      approved_command_keys(extract_harness_commands(enabled)))

    def test_editing_dep_cache_needs_re_approval_before_setup_runs(self):
        from factonio.harness import require_harness_approved
        from factonio.harness.runtime import execution_approval_kwargs, normalize_setup_steps

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            path = repo / ".factonio" / "harness.json"
            path.parent.mkdir()
            manifest = self._v3(dep_cache={})
            path.write_text(json.dumps(manifest), encoding="utf-8")
            approve_test_repo(repo)
            kwargs = execution_approval_kwargs(manifest, normalize_setup_steps(manifest))
            self.assertEqual(kwargs["dep_cache"], {"declared": {}, "default_trees": []})
            self.assertTrue(require_harness_approved(repo, **kwargs)["approved"])
            # with `trees` omitted, a `stack` edit alone switches on a default tree: the approval no longer holds
            node = self._v3(dep_cache={}, stack=["node"])
            path.write_text(json.dumps(node), encoding="utf-8")
            node_kwargs = execution_approval_kwargs(node, normalize_setup_steps(node))
            self.assertEqual(node_kwargs["dep_cache"]["default_trees"][0]["installer"], ["npm", "ci"])
            for live in (kwargs, node_kwargs):
                self.assertFalse(require_harness_approved(repo, **live)["approved"])
            path.write_text(json.dumps(self._v3(dep_cache={"trees": [self.TREE]})), encoding="utf-8")
            verdict = require_harness_approved(repo, **kwargs)
            self.assertFalse(verdict["approved"])
            self.assertIn("changed since the owner approved", verdict["error"])

    def _loosening(self, base: Any, live: Any) -> list[str]:
        from factonio.harness import bootstrap_verify_harness, detect_harness_gate_loosening

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            assert bootstrap_verify_harness(str(repo), hooks=[])["written"]
            path = repo / ".factonio" / "harness.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data.update(setup_steps=[{"cwd": ".", "argv": ["npm", "ci"]}], stack=["node"])
            for value, commit in ((base, True), (live, False)):
                data.pop("dep_cache", None)
                data.update({} if value == "absent" else {"dep_cache": value})
                path.write_text(json.dumps(data), encoding="utf-8")
                if commit:
                    _commit_all(repo, "base")
            gate = detect_harness_gate_loosening(repo)
            self.assertEqual(bool(gate["changed_dep_cache"]), bool(gate["findings"]), gate["findings"])
            return gate["findings"]

    def test_gate_loosening_flags_only_widened_dep_cache(self):
        tree = self.TREE
        loose = {
            "enables `dep_cache`": ("absent", {}),
            "enables": (None, {"trees": [tree]}),
            "adds `dep_cache` tree `vendor`": ({"trees": [tree]}, {"trees": [tree, {**tree, "dir": "vendor",
                                                                                    "installer": ["composer"]}]}),
            "removes lockfile `a.lock`": ({"trees": [tree]}, {"trees": [{**tree, "lockfiles": ["package-lock.json"]}]}),
            "removes a probe": ({"trees": [tree]}, {"trees": [{**tree, "probes": []}]}),
            "shortens the installer": ({"trees": [tree]}, {"trees": [{**tree, "installer": ["npm"]}]}),
            "adds `dep_cache` tree `node_modules`": ({"trees": [tree]}, {"trees": [{**tree, "installer": ["yarn"]}]}),
            "edits the committed `dep_cache`": ({"trees": [tree]}, {"trees": "npm"}),
        }
        for needle, (base, live) in loose.items():
            with self.subTest(needle=needle):
                found = self._loosening(base, live)
                self.assertTrue(any(needle in f and "Gate loosening" in f for f in found), found)
        tight = [({"trees": [tree]}, "absent"), ({"trees": [tree]}, None), ({}, {}),
                 ({"trees": [tree]}, {"trees": [{**tree, "installer": ["npm", "ci", "--ignore-scripts"],
                                                 "lockfiles": [*tree["lockfiles"], "b.lock"]}], "max_entries": 1}),
                 ({}, {"trees": [{**tree, "lockfiles": [*tree["lockfiles"], "package.json"],
                                  "probes": [["node", "--version"]]}]}),
                 ({"trees": [tree]}, {"trees": []}), ("absent", "absent")]
        for base, live in tight:
            with self.subTest(base=base, live=live):
                self.assertEqual(self._loosening(base, live), [])


class TestGapWaiverApproval(unittest.TestCase):
    """A declared ``gap_waivers`` is part of the owner approval digest (any edit, ``reason`` included, needs
    re-approval); a manifest without it keeps its exact digest, and ``toolkit`` is never digested."""

    WAIVERS: list[dict[str, Any]] = [
        {"gap": "mutation", "reason": "no mutation tool for the core yet", "stack": "python", "paths": ["src/core/**"]},
        {"gap": "formal_spec", "reason": "no stateful core"},
    ]

    def _v4(self, **fields: Any) -> dict[str, Any]:
        base = {k: v for k, v in MANIFEST.items() if k != "setup_command"}
        return {**base, "schema_version": 4, "phases": {**MANIFEST["phases"], "evidence": ["logs"]}, "stack": ["python"],
                "setup_steps": [{"cwd": ".", "argv": ["uv", "sync"]}], **fields}

    def test_absent_waivers_keep_the_digest_and_v3_to_v4_migration_keeps_it(self):
        from factonio.harness import compute_harness_command_digest, extract_harness_commands
        from factonio.harness.schema import migrate_manifest

        v3 = {**self._v4(), "schema_version": 3}
        self.assertNotIn("gap_waivers", extract_harness_commands(self._v4()))
        self.assertEqual(compute_harness_command_digest(self._v4())[0], compute_harness_command_digest(v3)[0])
        self.assertEqual(compute_harness_command_digest(migrate_manifest(v3))[0], compute_harness_command_digest(v3)[0])
        self.assertEqual(compute_harness_command_digest(MANIFEST)[0],
                         compute_harness_command_digest({**MANIFEST, "toolkit": {"python": {"adopted": ["ruff"]}}})[0])

    def test_adding_editing_or_removing_a_waiver_moves_the_digest(self):
        from factonio.harness import compute_harness_command_digest, extract_harness_commands
        from factonio.harness.approval import approved_command_keys

        declared = self._v4(gap_waivers=self.WAIVERS)
        self.assertEqual(extract_harness_commands(declared)["gap_waivers"], self.WAIVERS)
        digest = compute_harness_command_digest(declared)[0]
        self.assertNotEqual(digest, compute_harness_command_digest(self._v4())[0])  # removing every waiver
        edits = [
            lambda w: w.append({"gap": "code_health", "reason": "r"}),
            lambda w: w.pop(),
            lambda w: w[0].update(reason="no mutation tool for the core yet."),
            lambda w: w[0].update(gap="code_health"),
            lambda w: w[0].pop("stack"),
            lambda w: w[0].pop("paths"),
            lambda w: w[0]["paths"].append("src/**"),
            lambda w: w[1].update(stack="python"),
            lambda w: w.reverse(),
        ]
        for idx, edit in enumerate(edits):
            waivers = copy.deepcopy(self.WAIVERS)
            edit(waivers)
            with self.subTest(idx=idx):
                self.assertNotEqual(compute_harness_command_digest(self._v4(gap_waivers=waivers))[0], digest)
        for raw in (None, [], "mutation"):  # invalid values are digested raw (never mistaken for absent)
            with self.subTest(raw=raw):
                self.assertNotEqual(compute_harness_command_digest(self._v4(gap_waivers=raw))[0],
                                    compute_harness_command_digest(self._v4())[0])
        toolkit = self._v4(gap_waivers=self.WAIVERS, toolkit={"python": {"adopted": ["mypy"]}})
        self.assertEqual(compute_harness_command_digest(toolkit)[0], digest)
        commands = extract_harness_commands(declared)
        self.assertEqual(approved_command_keys(commands),
                         approved_command_keys({k: v for k, v in commands.items() if k != "gap_waivers"}))

    def test_cli_check_refuses_every_waiver_edit_until_re_approved(self):
        """Owner context (no worker env): `harness approve`, then any waiver edit makes `check --run-doctor
        --run-hooks` refuse before running anything; re-approving runs again."""
        run = harness_cli()
        with isolated_hermes_home() as home, mock.patch.dict(os.environ):
            for key in ("HERMES_KANBAN_TASK", "HERMES_PROFILE"):
                os.environ.pop(key, None)
            marks = home / "m"
            repo = _harness_repo(home, marks)
            path = repo / ".factonio" / "harness.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 4)
            waiver = {"gap": "mutation", "reason": "no mutation tool yet", "paths": ["svc/**", "api/**"]}
            path.write_text(json.dumps({**manifest, "gap_waivers": [waiver]}), encoding="utf-8")
            approved_sha = _commit_all(repo, "waiver")
            code, out, _ = run("harness", "approve", str(repo), "--json")
            self.assertEqual((code, json.loads(out)["commands"]["gap_waivers"]), (0, [waiver]), out)
            code, out, _ = run("harness", "check", str(repo), "--run-doctor", "--run-hooks", "--json")
            self.assertEqual(code, 0, out)
            self.assertEqual(_markers(marks), ["doctor", "hook"])
            for marker in marks.iterdir():
                marker.unlink()
            for label, waivers in (("reason", [{**waiver, "reason": "still no mutation tool"}]),
                                   ("narrowed paths", [{**waiver, "paths": ["svc/**"]}]),
                                   ("added", [waiver, {"gap": "formal_spec", "reason": "r"}]), ("removed", None)):
                data = {**manifest, **({"gap_waivers": waivers} if waivers is not None else {})}
                path.write_text(json.dumps(data), encoding="utf-8")
                _commit_all(repo, label)  # committed: no gate loosening vs HEAD, so only the approval gate refuses
                with self.subTest(edit=label):
                    code, out, _ = run("harness", "check", str(repo), "--run-doctor", "--run-hooks", "--json")
                    payload = json.loads(out)
                    self.assertEqual((code, payload["hook_results"], payload["gate_loosening"]["loosened"]),
                                     (1, None, False))
                    self.assertTrue(any("not approved" in e for e in payload["errors"]), payload["errors"])
                    self.assertEqual(_markers(marks), [])
                _git(repo, "reset", "-q", "--hard", approved_sha)
            path.write_text(json.dumps({**manifest, "gap_waivers": [{**waiver, "reason": "edited"}]}), encoding="utf-8")
            self.assertEqual(run("harness", "approve", str(repo))[0], 0)
            code, out, _ = run("harness", "check", str(repo), "--run-doctor", "--run-hooks", "--json")
            self.assertEqual(code, 0, out)
            self.assertEqual(_markers(marks), ["doctor", "hook"])


class TestJourneyLooseningAcceptanceCli(unittest.TestCase):
    """`hermes factonio harness approve --accept-journey-loosening` (owner context: `isolated_hermes_home`)."""

    def _repo(self, home: Path, companions: tuple[str, ...] = ()) -> tuple[Path, str, str]:
        """``(repo, base, head)``: ``head`` raises the journey target and also changes each of ``companions``."""
        from tests._mechanical_verify import _register_repo
        from tests.test_journey_receipts import _journey_feature_repo

        repo, base, _ = _journey_feature_repo(home)
        _register_repo(repo)
        _git(repo, "checkout", "-q", "-b", "relax")
        path = repo / ".factonio/harness.json"
        path.write_text(path.read_text().replace('"target": 2000', '"target": 2500'))
        for companion in companions:
            _write(repo, companion, "pins the relaxed target\n")
        return repo, base, _commit_all(repo, "relax the target")

    def _rows(self) -> list[dict[str, Any]]:
        from factonio.trail import query_decisions_by_name

        return query_decisions_by_name("journey_contract_acceptance")

    def test_accepts_once_binds_the_exact_change_and_approves_the_head(self):
        from factonio.harness import get_harness_approval_status, read_harness_at_ref, compute_harness_command_digest
        from factonio.harness.journey_acceptance import journey_findings_digest

        with isolated_hermes_home() as home:
            repo, base, head = self._repo(home)
            run = harness_cli()
            argv = ("harness", "approve", "acme/svc", "--ref", head, "--base", "main", "--accept-journey-loosening",
                    "--why", "owner relaxes the bound", "--json")
            code, out, err = run(*argv)
            self.assertEqual(code, 0, out + err)
            res = json.loads(out)
            entry = {"hook": "journeys", "journey": "app.cold-open", "reason": "raises `target` from 2000 to 2500 ms"}
            digest = compute_harness_command_digest(*read_harness_at_ref(repo, head)[:2])[0]
            self.assertEqual((res["approved"], res["approved_digest"], res["commit"]), (True, digest, head))
            self.assertEqual(res["journey_acceptance"]["status"], "written")
            [row] = self._rows()
            self.assertEqual((row["actor"], row["why"], row["decision"], row["phase"]),
                             ("cli", "owner relaxes the bound", "journey_contract_acceptance", "harness"))
            self.assertEqual(row["evidence"], {
                "schema_version": 1, "repo": "acme/svc", "base_sha": base, "head_sha": head,
                "findings_digest": journey_findings_digest([entry]), "loosened_journeys": [entry],
                "approval_digest": digest})
            self.assertEqual(get_harness_approval_status("acme/svc")["approved_digest"], digest)
            code, out, _ = run(*argv[:2], str(repo), *argv[3:])  # the registered checkout path names it too
            self.assertEqual((code, json.loads(out)["journey_acceptance"]["status"]), (0, "existing"))
            self.assertEqual(len(self._rows()), 1)
            code, out, _ = run(*argv[:-1])
            self.assertEqual(code, 0)
            self.assertIn("journey loosening accepted: " + row["id"], out)
            self.assertIn("app.cold-open [journeys]: raises `target`", out)

    def test_refusals_write_nothing(self):
        from factonio.harness import get_harness_approval_status

        with isolated_hermes_home() as home:
            repo, _, head = self._repo(home)
            run = harness_cli()
            base_args = ("harness", "approve", "acme/svc", "--ref", head, "--base", "main", "--accept-journey-loosening")
            _write(repo, "svc/core.py", "X = 2\n")
            product = _commit_all(repo, "a product change too")
            _git(repo, "checkout", "-q", "main")
            approved = get_harness_approval_status("acme/svc")["approved_digest"]
            cases = {
                "blank why": (*base_args, "--why", "  "), "no why": base_args,
                "unresolved head": ("harness", "approve", "acme/svc", "--ref", "f" * 40, "--base", "main",
                                    "--accept-journey-loosening", "--why", "w"),
                "abbreviated head": ("harness", "approve", "acme/svc", "--ref", head[:12], "--base", "main",
                                     "--accept-journey-loosening", "--why", "w"),
                "unresolved base": ("harness", "approve", "acme/svc", "--ref", head, "--base", "nope",
                                    "--accept-journey-loosening", "--why", "w"),
                "no base": ("harness", "approve", "acme/svc", "--ref", head, "--accept-journey-loosening", "--why", "w"),
                "no loosening": ("harness", "approve", "acme/svc", "--ref", _git(repo, "rev-parse", "main").strip(),
                                 "--base", "main", "--accept-journey-loosening", "--why", "w"),
                "product change": ("harness", "approve", "acme/svc", "--ref", product, "--base", "main",
                                   "--accept-journey-loosening", "--why", "w"),
                "unregistered": ("harness", "approve", str(home), "--ref", head, "--base", "main",
                                 "--accept-journey-loosening", "--why", "w"),
                "with revoke": (*base_args, "--why", "w", "--revoke"),
                "why without accept": ("harness", "approve", "acme/svc", "--why", "w"),
            }
            before = sorted(p.relative_to(home) for p in home.rglob("*") if "trail.db" not in p.name)
            for label, argv in cases.items():
                with self.subTest(label):
                    code, out, err = run(*argv, "--json")
                    self.assertEqual(code, 1, out + err)
                    self.assertFalse(json.loads(out)["ok"])
            self.assertIn("outside .factonio/", run(*cases["product change"], "--json")[1])
            self.assertIn("svc/core.py", run(*cases["product change"], "--json")[1])
            self.assertIn("nothing to accept", run(*cases["no loosening"], "--json")[1])
            self.assertEqual(self._rows(), [])
            self.assertEqual(get_harness_approval_status("acme/svc")["approved_digest"], approved)
            self.assertEqual(sorted(p.relative_to(home) for p in home.rglob("*") if "trail.db" not in p.name), before)

    COMPANIONS = ("docs/contract.md", "tests/test_pin.py")

    def test_accepts_a_change_naming_every_companion_file_exactly(self):
        with isolated_hermes_home() as home:
            _, base, head = self._repo(home, self.COMPANIONS)
            run = harness_cli()
            argv = ("harness", "approve", "acme/svc", "--ref", head, "--base", "main", "--accept-journey-loosening",
                    "--why", "owner relaxes the bound", "--allow-path", "tests/test_pin.py", "--allow-path",
                    "docs/contract.md", "--allow-path", "docs/contract.md")
            code, out, err = run(*argv, "--json")
            self.assertEqual(code, 0, out + err)
            accepted = json.loads(out)["journey_acceptance"]
            self.assertEqual((accepted["status"], accepted["allowed_paths"]), ("written", list(self.COMPANIONS)))
            [row] = self._rows()
            self.assertEqual((row["evidence"]["base_sha"], row["evidence"]["head_sha"],
                              row["evidence"]["allowed_paths"]), (base, head, list(self.COMPANIONS)))
            code, out, _ = run(*argv)
            self.assertEqual(code, 0)
            self.assertIn("allowed paths: docs/contract.md, tests/test_pin.py", out)
            self.assertEqual(len(self._rows()), 1)

    def test_companion_refusals_write_nothing(self):
        from factonio.harness import get_harness_approval_status

        with isolated_hermes_home() as home:
            repo, _, head = self._repo(home, self.COMPANIONS)
            _git(repo, "checkout", "-q", "main")
            run = harness_cli()
            accept = ("harness", "approve", "acme/svc", "--ref", head, "--base", "main", "--accept-journey-loosening",
                      "--why", "w")
            named = ("--allow-path", "docs/contract.md")
            cases = {
                "none named": (accept, "outside .factonio/"),
                "one missing": ((*accept, *named), "tests/test_pin.py"),
                "unchanged": ((*accept, *named, "--allow-path", "tests/test_pin.py", "--allow-path", "README.md"),
                              "README.md"),
                "harness file": ((*accept, *named, "--allow-path", "tests/test_pin.py", "--allow-path",
                                  ".factonio/harness.json"), ".factonio"),
                "pinned probe": ((*accept, *named, "--allow-path", "tests/test_pin.py", "--allow-path",
                                  "tools/probe.py"), "tools/probe.py"),
                "directory": ((*accept, *named, "--allow-path", "tests/test_pin.py", "--allow-path", "tests"), "names no file this Change changes"),
                "directory slash": ((*accept, *named, "--allow-path", "tests/"), "normalized"),
                "glob": ((*accept, *named, "--allow-path", "tests/*.py"), "normalized"),
                "dot segment": ((*accept, *named, "--allow-path", "./tests/test_pin.py"), "normalized"),
                "absolute": ((*accept, *named, "--allow-path", str(repo / "tests/test_pin.py")), "normalized"),
                "nul": ((*accept, *named, "--allow-path", "tests/test_pin.py\x00"), "normalized"),
                "blank": ((*accept, *named, "--allow-path", " "), "normalized"),
                "without accept": (("harness", "approve", "acme/svc", *named), "--allow-path applies only"),
            }
            approved = get_harness_approval_status("acme/svc")["approved_digest"]
            before = sorted(p.relative_to(home) for p in home.rglob("*") if "trail.db" not in p.name)
            for label, (argv, why) in cases.items():
                with self.subTest(label):
                    code, out, err = run(*argv, "--json")
                    self.assertEqual(code, 1, out + err)
                    self.assertIn(why, json.loads(out)["error"])
            self.assertEqual(self._rows(), [])
            self.assertEqual(get_harness_approval_status("acme/svc")["approved_digest"], approved)
            self.assertEqual(sorted(p.relative_to(home) for p in home.rglob("*") if "trail.db" not in p.name), before)

    def test_every_worker_origin_is_refused_with_zero_writes(self):
        from factonio.config import config
        from factonio.harness.approval import HarnessOwnerOnlyError
        from factonio.repos.journey_acceptance import accept_journey_loosening_change

        with isolated_hermes_home() as home:
            _, _, head = self._repo(home)
            run = harness_cli()
            before = sorted(p.relative_to(home) for p in home.rglob("*"))
            for label, env, ancestors in (("kanban task", {"HERMES_KANBAN_TASK": "t_1"}, []),
                                          ("worker profile", {"HERMES_PROFILE": "factonio"}, []),
                                          ("workspace", {"HERMES_KANBAN_WORKSPACE": "/w"}, []),
                                          ("ancestor", {}, [{"HERMES_KANBAN_TASK": "t_1"}])):
                with self.subTest(label), mock.patch.dict(os.environ, env), \
                        mock.patch.object(config, "_ancestor_environs", return_value=ancestors):
                    code, out, _ = run("harness", "approve", "acme/svc", "--ref", head, "--base", "main",
                                       "--accept-journey-loosening", "--why", "w", "--json")
                    self.assertEqual(code, 1)
                    self.assertIn("owner-only", json.loads(out)["error"])
                    code, out, _ = run("harness", "approve", "acme/svc", "--ref", head, "--base", "main",
                                       "--accept-journey-loosening", "--why", "w", "--allow-path", "README.md",
                                       "--json")
                    self.assertEqual(code, 1)
                    self.assertIn("owner-only", json.loads(out)["error"])
                    with self.assertRaises(HarnessOwnerOnlyError):
                        accept_journey_loosening_change("acme/svc", ref=head, base_ref="main", why="w")
                    with self.assertRaises(HarnessOwnerOnlyError):
                        accept_journey_loosening_change("acme/svc", ref=head, base_ref="main", why="w",
                                                        allowed_paths=["README.md"])
            self.assertEqual(sorted(p.relative_to(home) for p in home.rglob("*")), before)
            self.assertEqual(self._rows(), [])


if __name__ == "__main__":
    unittest.main()
