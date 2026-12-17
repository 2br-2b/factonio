"""Mechanical Verification (``mechanical_verify``) and CI pre-gate on the Dashboard HTTP API.

``GET /repos`` / ``PATCH /repos/{slug}`` ``gate_verify_on_ci`` (set, clear, 422 without mutating ``repos.json``)
and the read-only, barrier-scrubbed ``workstreams[workstream].mechanical_verifications`` on ``GET /cards``. The Desktop
renders the served ``/v2`` projections of this state; its suites live under
``src/desktop/test/`` (``bun run desktop:test``).
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any

from tests._env import isolated_hermes_home
from tests._mechanical_verify import MECHANICAL_CHECKS, SHA, _ci, _receipt, _register, _store
from tests.test_watchdog_metrics_api import _client, _load_plugin_api

BASE = "/api/plugins/factonio"


class TestReposGateVerifyOnCiApi(unittest.TestCase):
    def _client(self, name: str):
        return _client(_load_plugin_api(name))

    def test_get_repos_exposes_default_override_and_effective_policy(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            _register(home)
            client = self._client("factonio_test_mv_repos_get")
            body = client.get(f"{BASE}/repos").json()
            self.assertEqual(body["defaults"]["gate_verify_on_ci"], "auto")
            repo = body["repos"][0]
            self.assertIsNone(repo["gate_verify_on_ci"])
            self.assertEqual(repo["effective_gate_verify_on_ci"], "auto")
            save_settings({"default_gate_verify_on_ci": "never"})
            body = client.get(f"{BASE}/repos").json()
            self.assertEqual(body["defaults"]["gate_verify_on_ci"], "never")
            self.assertEqual(body["repos"][0]["effective_gate_verify_on_ci"], "never")

    def test_patch_sets_and_clears_the_override(self):
        with isolated_hermes_home() as home:
            _register(home)
            client = self._client("factonio_test_mv_repos_patch")
            r = client.patch(f"{BASE}/repos/acme-sample", json={"confirmed": True, "gate_verify_on_ci": "always"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["repo"]["gate_verify_on_ci"], r.json()["repo"]["effective_gate_verify_on_ci"]),
                             ("always", "always"))
            self.assertEqual(_store(home)["acme-sample"]["gate_verify_on_ci"], "always")
            for clear in (None, "inherit"):
                client.patch(f"{BASE}/repos/acme-sample", json={"confirmed": True, "gate_verify_on_ci": "never"})
                r = client.patch(f"{BASE}/repos/acme-sample", json={"confirmed": True, "gate_verify_on_ci": clear})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertIsNone(r.json()["repo"]["gate_verify_on_ci"])
                self.assertEqual(r.json()["repo"]["effective_gate_verify_on_ci"], "auto")
                self.assertNotIn("gate_verify_on_ci", _store(home)["acme-sample"])

    def test_invalid_values_are_422_and_never_touch_repos_json(self):
        with isolated_hermes_home() as home:
            _register(home)
            client = self._client("factonio_test_mv_repos_422")
            client.patch(f"{BASE}/repos/acme-sample", json={"confirmed": True, "gate_verify_on_ci": "always"})
            path = home / "plugin-data" / "factonio" / "repos.json"
            before = path.read_bytes()
            for bad in ("", "  ", "sometimes", 5, True, ["auto"], {"policy": "auto"}, "auto\x00"):
                r = client.patch(f"{BASE}/repos/acme-sample", json={"confirmed": True, "gate_verify_on_ci": bad})
                self.assertEqual(r.status_code, 422, (bad, r.text))
                r = client.patch(f"{BASE}/repos/acme-sample", json={"confirmed": True, "merge_policy": "ask", "gate_verify_on_ci": bad})
                self.assertEqual(r.status_code, 422, (bad, r.text))
                self.assertEqual(path.read_bytes(), before, bad)

    def test_corrupted_persisted_value_fails_closed_to_unknown(self):
        from factonio.config.config import save_settings

        with isolated_hermes_home() as home:
            _register(home)
            path = home / "plugin-data" / "factonio" / "repos.json"
            for corrupt in ("", None, "sometimes", 3):
                data = json.loads(path.read_text(encoding="utf-8"))
                data["acme-sample"]["gate_verify_on_ci"] = corrupt
                path.write_text(json.dumps(data), encoding="utf-8")
                repo = self._client(f"factonio_test_mv_corrupt_{corrupt!s}").get(f"{BASE}/repos").json()["repos"][0]
                self.assertIsNone(repo["gate_verify_on_ci"], corrupt)
                self.assertIsNone(repo["effective_gate_verify_on_ci"], corrupt)
            save_settings({"default_gate_verify_on_ci": ""})
            body = self._client("factonio_test_mv_corrupt_default").get(f"{BASE}/repos").json()
            self.assertIsNone(body["defaults"]["gate_verify_on_ci"])


def _log_receipt(trail: Any, receipt: dict[str, Any], workstream: str = "t1", repo_slug: str = "acme-sample") -> dict[str, Any]:
    return trail.log_decision("mechanical_verify", workstream=workstream, repo_slug=repo_slug, phase="verify",
                              why="Mechanical Verification on the exact head", evidence=receipt, result=receipt["status"])


class TestCardsMechanicalVerifications(unittest.TestCase):
    def test_absent_trail_is_never_created(self):
        with isolated_hermes_home(fresh=True) as home:
            client = _client(_load_plugin_api("factonio_test_mv_cards_absent"))
            body = client.get(f"{BASE}/cards?workstream=t1").json()
            self.assertEqual(body["workstreams"]["t1"]["mechanical_verifications"], [])
            from factonio import trail

            self.assertFalse(trail.trail_db_path().exists())
            self.assertFalse((home / "kanban.db").exists())

    def test_gates_are_read_only_typed_counts_and_barrier_clean(self):
        from factonio import trail

        with isolated_hermes_home():
            _log_receipt(trail, _receipt())
            failing = _receipt(pr_number=8, public_errors=["holdout/s1.py failed: secret output"],
                               formal_spec={"status": "fail", "in_sync": False, "checked": True,
                                                          "hook_count": 2, "stale_count": 1, "errors": ["stale"]},
                               gate_loosening={"checked": True, "loosened": True, "findings": [{"kind": "threshold"}]})
            fail_row = _log_receipt(trail, failing)
            gate = _ci(policy="always", pr_gate_result={"ok": True, "head_sha": SHA, "head_rollup_state": "PENDING",
                                                         "checks": {"passed": ["a"], "failed": [], "pending": ["b", "c"]},
                                                         "approval_gates": []}, expected_head_sha=SHA)
            _log_receipt(trail, _receipt(pr_number=9, ci_gate=gate))
            db = trail.trail_db_path()
            mtime = db.stat().st_mtime_ns
            client = _client(_load_plugin_api("factonio_test_mv_cards_gates"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
            self.assertEqual(db.stat().st_mtime_ns, mtime)
            self.assertEqual(set(gates), {7, 8, 9})
            ok = gates[7]
            self.assertEqual((ok["status"], ok["mechanical_checks"], ok["formal_spec"], ok["ci_gate"]["status"]),
                             ("pass", "pass", "pass", "skipped"))
            self.assertEqual((ok["head_sha"], ok["gate_loosening"], ok["formal_in_sync"], ok["blackbox_mode"]),
                             (SHA, False, True, None))
            self.assertEqual(ok["counts"], {"harness_passed": 2, "harness_total": 2, "formal_hooks": 1, "formal_stale": 0,
                                            "ci_passed": 0, "ci_failed": 0, "ci_pending": 0,
                                            "gate_loosening_findings": 0})
            self.assertEqual(ok["mechanical_checks_failed"], [])
            bad = gates[8]
            self.assertEqual((bad["status"], bad["decision_id"], bad["gate_loosening"], bad["formal_in_sync"]),
                             ("fail", fail_row["id"], True, False))
            self.assertEqual((bad["counts"]["formal_stale"], bad["counts"]["formal_hooks"],
                              bad["counts"]["gate_loosening_findings"]), (1, 2, 1))
            wait = gates[9]
            self.assertEqual((wait["status"], wait["ci_gate"], wait["counts"]["ci_pending"], wait["counts"]["ci_passed"]),
                             ("pending", {"policy": "always", "required": True, "status": "pending"}, 2, 1))
            text = json.dumps(gates)
            for leaked in ("holdout", "s1.py", "secret output", "scenario-01", "validators.py", "public_errors",
                           "changed_files", '"stale"'):
                self.assertNotIn(leaked, text)

    def test_same_number_prs_in_distinct_repositories_keep_separate_receipts(self):
        from factonio import trail

        fast = {"blackbox_mode": "mechanical_only", "verify_blackbox_task_id": None}
        pending = _ci(policy="always", pr_gate_result={"ok": True, "head_sha": SHA, "head_rollup_state": "PENDING",
                                                         "checks": {"passed": [], "failed": [], "pending": ["b"]},
                                                         "approval_gates": []}, expected_head_sha=SHA)
        cases = {"fail": _receipt(mechanical_checks={"status": "fail"}), "pending": _receipt(ci_gate=pending), "pass": _receipt()}
        for status, api_receipt in cases.items():
            with self.subTest(status=status), isolated_hermes_home():
                web = _log_receipt(trail, _receipt(), repo_slug="acme-web")
                _log_receipt(trail, _receipt(mechanical_checks={"status": "fail"}), repo_slug="acme/api")
                api = _log_receipt(trail, api_receipt, repo_slug="acme-api")
                # Unpinned by id but on the same full SHA: under a repo-blind key it would fast-path acme-web too.
                trail.log_decision("spawn_verify", workstream="t1", repo_slug="acme-api", phase="verify", why="spawned",
                                   evidence={"pr_number": 7, "head_sha": SHA, **fast}, result="spawned")
                client = _client(_load_plugin_api(f"factonio_test_mv_xrepo_{status}"))
                cards_gates = client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]["mechanical_verifications"]
                for gates in (trail.mechanical_verify_from_trail(["t1"])["t1"], cards_gates):
                    by_repo = {g["repo_slug"]: g for g in gates}
                    self.assertEqual(set(by_repo), {"acme-api", "acme-web"})
                    self.assertEqual({g["pr_number"] for g in gates}, {7})
                    self.assertEqual((by_repo["acme-api"]["decision_id"], by_repo["acme-api"]["status"]), (api["id"], status))
                    self.assertEqual(by_repo["acme-api"]["blackbox_mode"],
                                     "mechanical_only" if status == "pass" else None)
                    self.assertEqual((by_repo["acme-web"]["decision_id"], by_repo["acme-web"]["status"],
                                      by_repo["acme-web"]["blackbox_mode"]), (web["id"], "pass", None))

    def test_blackbox_mode_only_for_a_fast_path_spawn_on_the_passing_receipt(self):
        from factonio import trail

        with isolated_hermes_home():
            row = _log_receipt(trail, _receipt())
            _log_receipt(trail, _receipt(pr_number=8))
            _log_receipt(trail, _receipt(pr_number=10, mechanical_checks={"status": "fail"}))
            spawn = {"blackbox_mode": "mechanical_only", "verify_blackbox_task_id": None}
            trail.log_decision("spawn_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="spawned",
                               evidence={"pr_number": 7, "mechanical_verify_decision_id": row["id"], **spawn}, result="spawned")
            trail.log_decision("spawn_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="spawned",
                               evidence={"pr_number": 8, "blackbox_mode": "full"}, result="spawned")
            trail.log_decision("spawn_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="spawned",
                               evidence={"pr_number": 10, "head_sha": SHA, **spawn}, result="spawned")
            trail.log_decision("spawn_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="spawned",
                               evidence={"pr_number": 9, "head_sha": "c" * 40, **spawn}, result="spawned")
            out = {g["pr_number"]: g["blackbox_mode"] for g in trail.mechanical_verify_from_trail(["t1"])["t1"]}
            self.assertEqual(out, {7: "mechanical_only", 8: None, 10: None})

    def test_receipts_dedupe_before_scrubbing_and_a_newer_rejected_receipt_falls_through(self):
        from unittest import mock

        from factonio import trail
        from factonio.trail import decisions
        from factonio.trail import live_progress as trail_live

        with isolated_hermes_home():
            oldest = _log_receipt(trail, _receipt())
            older = _log_receipt(trail, _receipt())
            _log_receipt(trail, {**_receipt(), "head_sha": "abc123"})  # malformed: not a full SHA
            tainted = _log_receipt(trail, _receipt())
            kept8 = _log_receipt(trail, _receipt(pr_number=8))
            _log_receipt(trail, {**_receipt(pr_number=8), "status": "bogus"})
            only9 = _log_receipt(trail, _receipt(pr_number=9))
            _log_receipt(trail, _receipt(pr_number=9), workstream="unwanted")
            real = decisions.public_gate

            def gate(row: Any, *ev: Any) -> Any:  # a barrier-tainted receipt is one `public_gate` rejects
                return None if row["id"] == tainted["id"] else real(row, *ev)

            with mock.patch.object(decisions, "public_gate", side_effect=gate) as calls:
                out = trail.mechanical_verify_from_trail(["t1"])
            self.assertEqual({g["pr_number"]: g["decision_id"] for g in out["t1"]},
                             {7: older["id"], 8: kept8["id"], 9: only9["id"]})
            self.assertEqual(calls.call_count, 3 + 3, "3 accepted keys + 3 rejected rows; `oldest` is never scrubbed")
            self.assertNotIn(oldest["id"], {c.args[0]["id"] for c in calls.call_args_list})
            with mock.patch.object(decisions, "row_to_dict", wraps=decisions.row_to_dict) as receipt_decodes, \
                    mock.patch.object(trail_live, "row_to_dict", wraps=trail_live.row_to_dict) as gate_decodes:
                ids = {g["pr_number"]: g["decision_id"] for g in trail.mechanical_verify_from_trail(["t1"])["t1"]}
            self.assertEqual(ids, {7: tainted["id"], 8: kept8["id"], 9: only9["id"]})
            self.assertEqual((receipt_decodes.call_count, gate_decodes.call_count), (7, 0),
                             "each wanted receipt's evidence is decoded once, never again by `public_gate`")

    def test_fast_path_requires_receipt_id_or_full_matching_head_sha(self):
        from factonio import trail

        fast = {"blackbox_mode": "mechanical_only", "verify_blackbox_task_id": None}
        spawns: dict[int, dict[str, Any]] = {
            21: {},  # no head_sha, no receipt id
            22: {"head_sha": None},
            23: {"head_sha": ""},
            24: {"head_sha": "   "},
            25: {"head_sha": "b" * 40},  # another commit
            26: {"head_sha": SHA[:12]},  # abbreviated
            27: {"mechanical_verify_decision_id": "d_000000000000"},  # another receipt
            28: {"head_sha": SHA, "mechanical_verify_decision_id": "d_000000000000"},  # id mismatch wins over SHA
            31: {"head_sha": SHA},
            32: {"head_sha": SHA.upper()},
        }
        with isolated_hermes_home():
            rows = {pr: _log_receipt(trail, _receipt(pr_number=pr)) for pr in [*spawns, 30]}
            spawns[30] = {"mechanical_verify_decision_id": rows[30]["id"]}
            for pr, extra in spawns.items():
                trail.log_decision("spawn_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="spawned",
                                   evidence={"pr_number": pr, **fast, **extra}, result="spawned")
            out = {g["pr_number"]: g["blackbox_mode"] for g in trail.mechanical_verify_from_trail(["t1"])["t1"]}
        unpinned = {pr: None for pr in range(21, 29)}
        self.assertEqual(out, {**unpinned, 30: "mechanical_only", 31: "mechanical_only",
                               32: "mechanical_only"})


_FLAGS_OK = {"ran": True, "ok": False, "harness_valid": True, "doctor_ok": True, "hooks_ok": True, "read_only_probes_ok": True,
             "formal_specs_in_sync": True, "scripts_ok": True, "repo_clean": True}


def _raw_gate(pr: int, local: Any, harness_present: bool = True) -> dict[str, Any]:
    return {"target_mode": "pr", "pr_number": pr, "head_sha": SHA, "status": "fail", "harness_present": harness_present,
            "mechanical_checks": local, "gate_loosening": {"checked": True, "loosened": False, "findings": []},
            "hook_results": [{"name": "h", "ok": True}]}


class TestCardsMechanicalChecksFailures(unittest.TestCase):
    """`mechanical_checks_failed` and `counts.scripts_*` on GET /cards gate summaries: allowlisted tokens only."""

    CASES: tuple[tuple[Any, bool, list[str]], ...] = (
        ({**_FLAGS_OK, "status": "fail", "read_only_probes_ok": False}, True, ["read_only_probes"]),
        ({**_FLAGS_OK, "status": "fail", "ran": False, "read_only_probes_ok": False}, True, ["not_run"]),
        ({**_FLAGS_OK, "status": "fail", "repo_clean": 0, "scripts_ok": None, "harness_valid": "true",
          "doctor_ok": False, "formal_specs_in_sync": [], "read_only_probes_ok": 1}, True,
         ["harness_valid", "doctor", "read_only_probes", "formal_specs_in_sync", "scripts", "repo_clean"]),
        ({**_FLAGS_OK, "status": "fail", "doctor_ok": False, "scripts_ok": False, "failed_sub_checks": ["read_only_probes"]}, False,
         ["scripts", "other"]),
        ({**_FLAGS_OK, "status": "fail", "failed_sub_checks": ["doctor_ok", "doctor", "scripts", "repo_clean",
                                                                "executable_holdouts_ok", "secret_path.py", 3, None]},
         True, ["doctor", "scripts", "repo_clean", "other"]),
        ({**_FLAGS_OK, "status": "fail", "failed_sub_checks": "holdout/s1.py"}, True, ["other"]),
        ({**_FLAGS_OK, "status": "fail", "failed_sub_checks": None}, True, ["other"]),
        ({**_FLAGS_OK, "status": "fail", "failed_sub_checks": []}, True, []),
        ({**_FLAGS_OK, "status": "fail", "lint_ok": False}, True, ["other"]),
        ({**_FLAGS_OK, "status": "fail", "lint_ok": True, "note": False}, True, []),
        ({**_FLAGS_OK, "status": "fail", "ok": False, "hooks_ok": False}, True, []),
        ({"status": "fail"}, True, []),
        ({**_FLAGS_OK, "status": "pass", "read_only_probes_ok": False}, True, []),
        ({**_FLAGS_OK, "status": "skipped", "doctor_ok": False}, True, []),
        ("fail", True, []),
    )

    def _gates(self, receipts: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        from factonio import trail

        for receipt in receipts:
            _log_receipt(trail, receipt)
        return {g["pr_number"]: g for g in trail.mechanical_verify_from_trail(["t1"])["t1"]}

    def test_tokens_are_allowlisted_ordered_and_fail_closed(self):
        with isolated_hermes_home():
            gates = self._gates([_raw_gate(i + 1, local, present) for i, (local, present, _) in enumerate(self.CASES)])
            for i, (local, present, want) in enumerate(self.CASES):
                self.assertEqual(gates[i + 1]["mechanical_checks_failed"], want, (local, present))
            text = json.dumps(gates)
            for leaked in ("lint_ok", "secret_path", "executable_holdouts_ok", "holdout", "doctor_ok", "read_only_probes_ok"):
                self.assertNotIn(leaked, text)

    def test_script_counts_only_when_scripts_ran_and_clamped(self):
        cases = (({"scripts_run": 3, "scripts_passed": 1}, {"scripts_passed": 1, "scripts_run": 3}),
                 ({"scripts_run": 2, "scripts_passed": 5}, {"scripts_passed": 2, "scripts_run": 2}),
                 ({"scripts_run": 2, "scripts_passed": "2"}, {"scripts_passed": 0, "scripts_run": 2}),
                 ({"scripts_run": 0, "scripts_passed": 0}, {}),
                 ({"scripts_run": -1, "scripts_passed": 1}, {}),
                 ({"scripts_run": True, "scripts_passed": True}, {}),
                 ({"scripts_run": 2.0}, {}),
                 ({}, {}))
        with isolated_hermes_home():
            gates = self._gates([_raw_gate(i + 1, {**_FLAGS_OK, "status": "fail", **extra}) for i, (extra, _) in enumerate(cases)])
            for i, (extra, want) in enumerate(cases):
                got = {k: v for k, v in gates[i + 1]["counts"].items() if k.startswith("scripts_")}
                self.assertEqual(got, want, extra)
                self.assertEqual((gates[i + 1]["counts"]["harness_passed"], gates[i + 1]["counts"]["harness_total"]), (1, 1))


def _live_snapshot(started: Any, **over: Any) -> dict[str, Any]:
    from factonio.trail.live_progress import apply_progress_event, iso_utc, new_live_snapshot, set_check_group

    now = iso_utc(started)
    kw: dict[str, Any] = {"workstream": "t1", "repo": "acme-sample", "repo_slug": "acme-sample", "target_mode": "pr",
                          "pr_number": 7, "branch": None, "base_branch": "main", "head_sha": SHA, "ci_policy": "auto",
                          "ci_required": False, "writer_pid": os.getpid(), "now_iso": now}
    kw.update(over)
    snap = new_live_snapshot(**kw)
    snap = set_check_group(snap, "ci", "skipped", now)
    snap = set_check_group(snap, "harness", "running", now)
    snap = apply_progress_event(snap, {"event": "hooks_planned", "hooks": [
        {"name": "arch", "kind": "architecture", "optional": False, "timeout_s": 120},
        {"name": "model", "kind": "formal_spec", "optional": False, "timeout_s": 600}]}, now)
    return apply_progress_event(snap, {"event": "hook_started", "name": "arch"}, now)


class TestCardsMechanicalVerificationTimings(unittest.TestCase):
    def test_completed_receipts_expose_timings_and_legacy_receipts_null_them(self):
        from factonio import trail

        timed_hooks = [{"name": "arch", "kind": "architecture", "ok": True, "duration_s": 1.5, "timeout_s": 120,
                        "stdout": "secret output", "command": "pytest holdout/s1.py"},
                       {"name": "props", "kind": "property_test", "ok": False, "duration_s": 2.25, "timeout_s": 600}]
        with isolated_hermes_home():
            _log_receipt(trail, _receipt(pr_number=7, duration_s=10.5, hook_results=timed_hooks,
                                         mechanical_checks={"status": "pass", "duration_s": 8.0},
                                         ci_gate={**_ci(), "duration_s": 0.5}))
            _log_receipt(trail, _receipt(pr_number=8))
            client = _client(_load_plugin_api("factonio_test_mv_cards_timings"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
            timed, legacy = gates[7], gates[8]
            self.assertEqual((timed["live"], timed["duration_s"]), (False, 10.5))
            self.assertEqual(timed["check_group_durations"], {"harness": 8.0, "formal": None, "ci": 0.5})
            self.assertEqual(timed["hooks"], [
                {"name": "arch", "kind": "architecture", "optional": False, "status": "pass", "duration_s": 1.5,
                 "timeout_s": 120},
                {"name": "props", "kind": "property_test", "optional": False, "status": "fail", "duration_s": 2.25,
                 "timeout_s": 600}])
            self.assertEqual((legacy["live"], legacy["duration_s"]), (False, None))
            self.assertEqual(legacy["check_group_durations"], {"harness": None, "formal": None, "ci": None})
            self.assertEqual([(h["name"], h["status"], h["duration_s"], h["timeout_s"]) for h in legacy["hooks"]],
                             [("arch", "pass", None, None), ("props", "pass", None, None)])
            text = json.dumps(gates)
            for leaked in ("secret output", "pytest", "holdout", "s1.py", "stdout", "command"):
                self.assertNotIn(leaked, text)

    def test_live_run_overrides_an_older_receipt_and_a_newer_receipt_wins(self):
        from datetime import datetime, timedelta, timezone

        from factonio import trail
        from factonio.trail.live_progress import live_checks_dir, write_live_check_progress

        with isolated_hermes_home():
            client = _client(_load_plugin_api("factonio_test_mv_cards_live"))
            body = client.get(f"{BASE}/cards?workstream=t1").json()
            self.assertEqual(body["workstreams"]["t1"]["mechanical_verifications"], [])
            self.assertFalse(live_checks_dir().exists())
            _log_receipt(trail, _receipt(pr_number=7))
            _log_receipt(trail, _receipt(pr_number=8))
            now = datetime.now(timezone.utc)  # after the receipts above, before the final one below
            write_live_check_progress(_live_snapshot(now))
            write_live_check_progress(_live_snapshot(now - timedelta(hours=1), pr_number=8))  # orphaned + older
            write_live_check_progress(_live_snapshot(now, repo="acme-web", repo_slug="acme-web"))
            gates = client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]["mechanical_verifications"]
            by_key = {(g["repo_slug"], g["pr_number"]): g for g in gates}
            self.assertEqual(set(by_key), {("acme-sample", 7), ("acme-sample", 8), ("acme-web", 7)})
            live = by_key[("acme-sample", 7)]
            self.assertEqual((live["live"], live["status"], live["ok"], live["decision_id"], live["duration_s"]),
                             (True, "running", False, None, None))
            self.assertEqual((live["mechanical_checks"], live["formal_spec"], live["ci_gate"]["status"]),
                             ("running", "queued", "skipped"))
            self.assertEqual([(h["name"], h["status"]) for h in live["hooks"]], [("arch", "running"), ("model", "pending")])
            self.assertEqual(live["check_groups"]["harness"]["state"], "running")
            self.assertEqual((by_key[("acme-sample", 8)]["live"], by_key[("acme-sample", 8)]["status"]), (False, "pass"))
            self.assertTrue(by_key[("acme-web", 7)]["live"])
            # the run finished: its newer receipt beats the leftover snapshot
            _log_receipt(trail, _receipt(pr_number=7, mechanical_checks={"status": "fail"}))
            client2 = _client(_load_plugin_api("factonio_test_mv_cards_live_after"))
            gates = client2.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]["mechanical_verifications"]
            by_key = {(g["repo_slug"], g["pr_number"]): g for g in gates}
            self.assertEqual((by_key[("acme-sample", 7)]["live"], by_key[("acme-sample", 7)]["status"]), (False, "fail"))


def _legacy_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """A receipt as a pre-rename writer persisted it (``local_layer_a`` instead of ``mechanical_checks``)."""
    return {("local_layer_a" if k == "mechanical_checks" else k): v for k, v in receipt.items()}


def _log_legacy(trail: Any, receipt: dict[str, Any]) -> dict[str, Any]:
    return trail.log_decision("deterministic_verify", workstream="t1", repo_slug="acme-sample", phase="verify",
                              why="Phase 3a on the exact head", evidence=_legacy_receipt(receipt),
                              result=receipt["status"])


def _as_status(checks: Any) -> Any:
    return checks.get("status") if isinstance(checks, dict) else None


class TestHistoricalTrailRows(unittest.TestCase):
    """Pre-rename `trail.db` rows project to `GET /cards` exactly like canonical rows (zero drift)."""

    @staticmethod
    def _strip(gate: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in gate.items() if k not in ("decision_id", "ts", "pr_number")}

    def test_legacy_rows_project_identically_and_fail_closed(self):
        from factonio import trail

        failing = {**_FLAGS_OK, "status": "fail", "ok": False, "read_only_probes_ok": False, "scripts_ok": False, "duration_s": 3.0}
        variants = {
            1: {}, 2: {"mechanical_checks": failing},
            3: {"mechanical_checks": {**MECHANICAL_CHECKS, "duration_s": 8.0}, "duration_s": 9.5},
        }
        with isolated_hermes_home():
            for pr, over in variants.items():
                _log_receipt(trail, _receipt(pr_number=pr, **over))
                _log_legacy(trail, _receipt(pr_number=pr + 10, **over))
            client = _client(_load_plugin_api("factonio_test_mv_cards_legacy"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
            self.assertEqual(set(gates), {1, 2, 3, 11, 12, 13})
            for pr in variants:
                self.assertEqual(self._strip(gates[pr + 10]), self._strip(gates[pr]), pr)
            self.assertEqual((gates[12]["status"], gates[12]["mechanical_checks"], gates[12]["mechanical_checks_failed"]),
                             ("fail", "fail", ["read_only_probes", "scripts"]))
            self.assertEqual(gates[13]["check_group_durations"], {"harness": 8.0, "formal": None, "ci": None})
            text = json.dumps(gates)
            for retired in ("local_layer_a", "deterministic", "pillar", "layer_a"):
                self.assertNotIn(retired, text)

    def test_historical_cqs_ok_validates_fail_closed_and_projects_as_read_only_probes(self):
        from factonio.verification import formal as fv
        from factonio import trail

        def old(pr: int, present: bool = True, **flags: Any) -> dict[str, Any]:
            row = _receipt(pr_number=pr)
            checks = {k: v for k, v in row["mechanical_checks"].items() if k != "read_only_probes_ok"}
            return {**row, "harness_present": present, "mechanical_checks": {**checks, **flags}}

        def valid(receipt: dict[str, Any]) -> bool:
            return fv.validate_mechanical_verify_receipt(receipt, target_mode="pr", head_sha=SHA, pr_number=1,
                                                         base_branch="main")[0]

        for shape in (dict, _legacy_receipt):
            self.assertFalse(valid(shape(old(1))), "harnessed receipt without any read-only probe flag")
            for present in (True, False):
                self.assertTrue(valid(shape(old(1, present, cqs_ok=True))), present)
                for bad in (False, None, 0, 1, "true"):
                    self.assertFalse(valid(shape(old(1, present, cqs_ok=bad))), (present, bad))
                    self.assertFalse(valid(shape(old(1, present, cqs_ok=bad, read_only_probes_ok=True))), (present, bad))
        failing = {"status": "fail", "ok": False}
        cases = {1: (old(1, cqs_ok=True), "pass", []), 2: (old(2, cqs_ok=False, **failing), "fail", ["read_only_probes"]),
                 3: (old(3, cqs_ok=1, **failing), "fail", ["read_only_probes"]),
                 4: (old(4, cqs_ok=True, failed_sub_checks=["cqs", "cqs_ok"], **failing), "fail", ["read_only_probes"]),
                 5: (old(5, False, cqs_ok=True, failed_sub_checks=["cqs", "cqs_ok"], **failing), "fail", ["other"])}
        with isolated_hermes_home():
            for pr, (receipt, _, _) in cases.items():
                _log_receipt(trail, {**receipt, "pr_number": pr})
                _log_legacy(trail, {**receipt, "pr_number": pr + 10})
            client = _client(_load_plugin_api("factonio_test_mv_cards_historical_cqs"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
            for pr, (_, status, tokens) in cases.items():
                for got in (gates[pr], gates[pr + 10]):
                    self.assertEqual((got["status"], got["mechanical_checks_failed"]), (status, tokens), pr)
            self.assertNotIn("cqs", json.dumps(gates))

    def test_failed_sub_checks_fail_closed_beside_contradictory_passing_flags(self):
        from factonio.verification import formal as fv
        from factonio import trail

        def receipt(pr: int, present: bool, extra: Any, probe_key: str = "read_only_probes_ok") -> dict[str, Any]:
            row = _receipt(pr_number=pr)
            checks = {k: v for k, v in row["mechanical_checks"].items() if k != "read_only_probes_ok"}
            return {**row, "status": "pass", "ok": True, "harness_present": present,
                    "mechanical_checks": {**checks, "status": "pass", "ok": True, probe_key: True, "failed_sub_checks": extra}}

        cases = {1: (receipt(1, True, ["cqs"], "cqs_ok"), ["read_only_probes"]),
                 2: (receipt(2, True, ["cqs"]), ["read_only_probes"]),
                 3: (receipt(3, True, ["read_only_probes"]), ["read_only_probes"]),
                 4: (receipt(4, False, ["cqs"]), ["other"]), 5: (receipt(5, True, None), ["other"])}
        with isolated_hermes_home():
            for pr, (row, _) in cases.items():
                self.assertFalse(fv.validate_mechanical_verify_receipt(
                    row, target_mode="pr", head_sha=SHA, pr_number=pr, base_branch="main")[0], pr)
                _log_receipt(trail, row)
                _log_legacy(trail, {**row, "pr_number": pr + 10})
            _log_receipt(trail, receipt(6, True, []))
            client = _client(_load_plugin_api("factonio_test_mv_cards_failed_sub_checks"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
        for pr, (_, tokens) in cases.items():
            for got in (gates[pr], gates[pr + 10]):
                self.assertEqual((got["status"], got["ok"], got["mechanical_checks"], got["mechanical_checks_failed"]),
                                 ("fail", False, "fail", tokens), pr)
        clean = gates[6]
        self.assertEqual((clean["status"], clean["ok"], clean["mechanical_checks"], clean["mechanical_checks_failed"]),
                         ("pass", True, "pass", []))

    def test_historical_cqs_ok_not_true_fails_closed_beside_contradictory_passing_flags(self):
        from factonio.verification import formal as fv
        from factonio import trail

        def receipt(pr: int, present: bool, **flags: Any) -> dict[str, Any]:
            row = _receipt(pr_number=pr)
            checks = {k: v for k, v in row["mechanical_checks"].items() if k != "read_only_probes_ok"}
            return {**row, "status": "pass", "ok": True, "harness_present": present,
                    "mechanical_checks": {**checks, "status": "pass", "ok": True, "failed_sub_checks": [], **flags}}

        cases: dict[int, tuple[dict[str, Any], tuple[Any, ...]]] = {}
        for i, bad in enumerate((False, None, 0, 1, "true")):
            cases[1 + 2 * i] = (receipt(1 + 2 * i, True, cqs_ok=bad), ("fail", False, "fail", ["read_only_probes"]))
            cases[2 + 2 * i] = (receipt(2 + 2 * i, False, cqs_ok=bad), ("fail", False, "fail", ["other"]))
        mixed = {"cqs_ok": False, "read_only_probes_ok": True}
        cases[11] = (receipt(11, True, **mixed), ("fail", False, "fail", ["read_only_probes"]))
        cases[12] = (receipt(12, False, **mixed), ("fail", False, "fail", ["other"]))
        cases[13] = (receipt(13, True, cqs_ok=True), ("pass", True, "pass", []))
        cases[14] = (receipt(14, False, cqs_ok=True), ("pass", True, "pass", []))
        with isolated_hermes_home():
            for pr, (row, want) in cases.items():
                self.assertEqual(fv.validate_mechanical_verify_receipt(
                    row, target_mode="pr", head_sha=SHA, pr_number=pr, base_branch="main")[0], want[1], pr)
                _log_receipt(trail, row)
                _log_legacy(trail, {**row, "pr_number": pr + 100})
            client = _client(_load_plugin_api("factonio_test_mv_cards_historical_cqs_pass"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
        for pr, (_, want) in cases.items():
            for got in (gates[pr], gates[pr + 100]):
                self.assertEqual((got["status"], got["ok"], got["mechanical_checks"], got["mechanical_checks_failed"]),
                                 want, pr)
        self.assertNotIn("cqs", json.dumps(gates))

    def test_canonical_key_presence_wins_over_a_legacy_block(self):
        from factonio import trail

        with isolated_hermes_home():
            row = _receipt(pr_number=5)
            mixed = {**row, "mechanical_checks": None, "local_layer_a": dict(MECHANICAL_CHECKS)}
            trail.log_decision("deterministic_verify", workstream="t1", repo_slug="acme-sample", phase="verify",
                               why="mixed", evidence=mixed, result="pass")
            gate = trail.mechanical_verify_from_trail(["t1"])["t1"][0]
            self.assertEqual((gate["mechanical_checks"], gate["check_group_durations"]["harness"]), (None, None))

    def test_outer_pass_never_survives_non_passing_mechanical_checks(self):
        from factonio import trail

        failed = {**MECHANICAL_CHECKS, "status": "fail", "ok": False, "doctor_ok": False}
        bad = (None, {}, False, "pass", failed, {**MECHANICAL_CHECKS, "status": "pending"})
        with isolated_hermes_home():
            want: dict[int, str] = {}
            for i, (checks, stale, decision) in enumerate(
                    (c, s, d) for c in bad for s in (False, True) for d in ("mechanical_verify", "deterministic_verify")):
                ev = {**_receipt(pr_number=i + 1), "mechanical_checks": checks}
                if stale:
                    ev["local_layer_a"] = dict(MECHANICAL_CHECKS)
                trail.log_decision(decision, workstream="t1", repo_slug="acme-sample", phase="verify", why="tampered",
                                   evidence=ev, result="pass")
                want[i + 1] = "pending" if _as_status(checks) == "pending" else "fail"
            _log_legacy(trail, _receipt(pr_number=90))
            trail.log_decision("deterministic_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="x",
                               evidence={**_legacy_receipt(_receipt(pr_number=91)), "local_layer_a": failed}, result="pass")
            want[91] = "fail"
            _log_receipt(trail, _receipt(pr_number=92))
            client = _client(_load_plugin_api("factonio_test_mv_cards_outer_pass"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
            for pr, status in want.items():
                self.assertEqual((gates[pr]["status"], gates[pr]["ok"]), (status, False), (pr, gates[pr]))
            self.assertEqual(gates[3]["mechanical_checks"], None)
            self.assertEqual((gates[17]["mechanical_checks"], gates[17]["mechanical_checks_failed"]), ("fail", ["doctor"]))
            for pr in (90, 92):
                self.assertEqual((gates[pr]["status"], gates[pr]["ok"], gates[pr]["mechanical_checks"]),
                                 ("pass", True, "pass"), pr)

    def test_no_harness_skipped_checks_keep_a_pass_and_harnessed_or_untyped_skips_fail_closed(self):
        from factonio import trail

        skipped = {**MECHANICAL_CHECKS, "status": "skipped", "ran": False}
        cases = {1: (False, "pass", True), 2: (True, "fail", False), 3: (None, "fail", False),
                 4: ("false", "fail", False)}
        with isolated_hermes_home():
            for pr, (present, _, _) in cases.items():
                ev = {**_receipt(pr_number=pr), "mechanical_checks": skipped, "status": "pass", "ok": True}
                if present is None:
                    ev.pop("harness_present")
                else:
                    ev["harness_present"] = present
                _log_receipt(trail, ev)
            no_harness = {**_receipt(pr_number=11), "harness_present": False, "mechanical_checks": skipped,
                          "status": "pass", "ok": True}
            _log_legacy(trail, no_harness)
            cases[11] = (False, "pass", True)
            client = _client(_load_plugin_api("factonio_test_mv_cards_no_harness_skip"))
            gates = {g["pr_number"]: g for g in client.get(f"{BASE}/cards?workstream=t1").json()["workstreams"]["t1"]
                     ["mechanical_verifications"]}
            for pr, (_, status, ok) in cases.items():
                self.assertEqual((gates[pr]["status"], gates[pr]["ok"], gates[pr]["mechanical_checks"]),
                                 (status, ok, "skipped"), (pr, gates[pr]))

    def test_legacy_spawn_rows_pin_the_fast_path_and_lookup_finds_legacy_receipts(self):
        from factonio import trail

        with isolated_hermes_home():
            legacy = _log_legacy(trail, _receipt(pr_number=7))
            _log_legacy(trail, _receipt(pr_number=8))
            _log_receipt(trail, _receipt(pr_number=9))
            for pr, ev in ((7, {"phase_3a_decision_id": legacy["id"]}), (8, {"phase_3a_decision_id": "d_000000000000"}),
                           (9, {"head_sha": SHA})):
                trail.log_decision("spawn_verify", workstream="t1", repo_slug="acme-sample", phase="verify", why="spawned",
                                   evidence={"pr_number": pr, "blackbox_mode": "layer_a_deterministic", **ev},
                                   result="spawned")
            out = {g["pr_number"]: g["blackbox_mode"] for g in trail.mechanical_verify_from_trail(["t1"])["t1"]}
            self.assertEqual(out, {7: "mechanical_only", 8: None, 9: "mechanical_only"})
            found = trail.find_mechanical_verify_receipt(workstream="t1", repo_slug="acme-sample", target_mode="pr",
                                                         head_sha=SHA, pr_number=7, base_branch="main")
            self.assertEqual((found["id"], found["decision"]), (legacy["id"], "deterministic_verify"))
            newer = _log_receipt(trail, _receipt(pr_number=7))
            found = trail.find_mechanical_verify_receipt(workstream="t1", repo_slug="acme-sample", target_mode="pr",
                                                         head_sha=SHA, pr_number=7, base_branch="main")
            self.assertEqual((found["id"], found["decision"]), (newer["id"], "mechanical_verify"))

    def test_legacy_blocking_receipts_stay_non_enacting_in_the_audit(self):
        from factonio import trail

        with isolated_hermes_home():
            loosened = {"checked": True, "loosened": True, "findings": [{"kind": "threshold"}]}
            ids = [log(trail, _receipt(pr_number=pr, gate_loosening=loosened))["id"]
                   for pr, log in ((1, _log_receipt), (2, _log_legacy))]
            findings = trail.audit_trail_evidence(workstream="t1")["findings"]
            kinds = [sorted(f["kind"] for f in findings if f["decision_id"] == i) for i in ids]
            self.assertEqual(kinds[0], kinds[1], findings)
            self.assertNotIn("gate_loosening", kinds[1])


# --- remote Merge Gate snapshots on `GET /cards` and the manual refresh route ----------------------------------------

GATE_HEAD = "c" * 40


def _seed_change_cards(home: Any, workstream: str = "ws-ci", session: str = "sess-ci") -> None:
    """A Build card (``acme/sample#7`` at ``GATE_HEAD``), a merged one (``#8``) and a local-repo card (``#9``)."""
    import time

    from hermes_cli.kanban_db_connect import connect_closing

    now = time.time()
    rows = (("t_b7", "[build] Unit 1", {"repo": "acme/sample", "pr_number": 7, "head_sha": GATE_HEAD.upper()}),
            ("t_b8", "[build] Unit 2", {"repo": "acme/sample", "pr_number": 8, "head_sha": "abc"}),
            ("t_b9", "[build] Unit 3", {"repo": "local/app", "pr_number": 9}))
    with connect_closing(db_path=home / "kanban.db") as conn:
        for tid, title, meta in rows:
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at,"
                " body) VALUES (?, ?, 'factonio', 'done', ?, ?, ?, ?, ?, 'body')",
                (tid, title, workstream, session, json.dumps(["factonio:build"]), now - 60, now - 60))
            conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                         " VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                         (tid, now - 50, now - 40, json.dumps(meta)))


def _register_local(home: Any) -> None:
    """Register ``local/app`` on the local forge against a real Git checkout."""
    from factonio.repos import add_repo
    from tests.test_local_and_ghes_repos import _local_git

    add_repo("local/app", local_path=str(_local_git(home)))


def _gate_result(**over: Any) -> dict[str, Any]:
    return {"ok": True, "repo": "acme/sample", "state": "OPEN", "head_sha": GATE_HEAD, "base_branch": "main",
            "head_rollup_state": "SUCCESS", "review_decision": "APPROVED", "unresolved_threads": [],
            "mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "ready_to_merge": True,
            "check_details": [{"name": "unit", "status": "pass", "optional": False, "duration_s": 4.0},
                              {"name": "holdout/s1.py", "status": "pass", "optional": False, "duration_s": 1.0}],
            **over}


class TestCardsChangeGates(unittest.TestCase):
    def test_cards_project_snapshots_and_kick_only_for_an_expanded_workstream(self):
        from unittest import mock

        from factonio.trail import capture_gate_snapshot

        with isolated_hermes_home() as home:
            _register(home)
            _register_local(home)
            _seed_change_cards(home)
            capture_gate_snapshot(_gate_result(), repo_slug="acme-sample", forge="github", change_id=7)
            api = _load_plugin_api("factonio_test_change_gates")
            client = _client(api)
            with mock.patch.object(api._repos, "kick_gate_refresh_if_due") as kick:
                body = client.get(f"{BASE}/cards?workstream=ws-ci").json()
                self.assertEqual(kick.call_count, 1)
                targets = {t["change_id"]: t for t in kick.call_args.args[0]}
                self.assertEqual(set(targets), {7, 8})  # the local-forge repository never refreshes
                self.assertEqual((targets[7]["forge"], targets[7]["repo_slug"], targets[7]["head_sha"],
                                  targets[7]["merged"]), ("github", "acme-sample", GATE_HEAD, False))
                self.assertIsNone(targets[8]["head_sha"])
                client.get(f"{BASE}/cards?session_id=sess-ci")
                client.get(f"{BASE}/cards?workstream=%20")
                summary = client.get(f"{BASE}/workstreams?session_id=sess-ci").json()
                self.assertEqual(kick.call_count, 1)
            gates = body["workstreams"]["ws-ci"]["change_gates"]
            self.assertEqual([(g["change_id"], g["change_ref"], g["ok"]) for g in gates], [(7, "#7", True)])
            self.assertEqual([c["name"] for c in gates[0]["ci"]["checks"]], ["unit", "Check name withheld"])
            self.assertNotIn("holdout", json.dumps(body))
            cards = {c["id"]: c for c in body["cards"]}
            self.assertEqual((cards["t_b7"]["pr"]["head_sha"], cards["t_b8"]["pr"]["head_sha"]), (GATE_HEAD, None))
            self.assertTrue(summary["workstreams"])
            self.assertNotIn("change_gates", json.dumps(summary))

    def test_merged_changes_are_never_kicked(self):
        from unittest import mock

        from factonio import trail

        with isolated_hermes_home() as home:
            _register(home)
            _seed_change_cards(home)
            trail.log_decision("land_change", workstream="ws-ci", repo_slug="acme-sample", phase="merge",
                               why="merged", evidence={"change_id": 8, "repo": "acme/sample"}, result="merged")
            api = _load_plugin_api("factonio_test_change_gates")
            with mock.patch.object(api._repos, "kick_gate_refresh_if_due") as kick:
                _client(api).get(f"{BASE}/cards?workstream=ws-ci")
            merged = {t["change_id"]: t["merged"] for t in kick.call_args.args[0]}
            self.assertEqual(merged, {7: False, 8: True})

    def test_a_paginated_expanded_workstream_kicks_every_change_of_the_workstream(self):
        from datetime import datetime, timedelta, timezone
        from unittest import mock

        from factonio.trail import capture_gate_snapshot

        with isolated_hermes_home() as home:
            _register(home)
            _seed_change_cards(home)
            stale = datetime.now(timezone.utc) - timedelta(days=2)
            for change_id in (7, 8):
                capture_gate_snapshot(_gate_result(), repo_slug="acme-sample", forge="github", change_id=change_id,
                                      now=stale)
            api = _load_plugin_api("factonio_test_change_gates")
            with mock.patch.object(api._repos, "kick_gate_refresh_if_due") as kick:
                body = _client(api).get(f"{BASE}/cards?workstream=ws-ci&limit=1").json()
            self.assertEqual(len(body["cards"]), 1)
            self.assertEqual(sorted(g["change_id"] for g in body["workstreams"]["ws-ci"]["change_gates"]), [7, 8])
            self.assertEqual(kick.call_count, 1)
            self.assertEqual(sorted(t["change_id"] for t in kick.call_args.args[0]), [7, 8])


class TestRefreshGateRoute(unittest.TestCase):
    URL = f"{BASE}/changes/acme-sample/7/refresh-gate"

    def test_validation_registry_and_forge_errors_fail_closed(self):
        from unittest import mock

        with isolated_hermes_home() as home:
            api = _load_plugin_api("factonio_test_refresh_gate")
            client = _client(api)
            with mock.patch.object(api._repos, "refresh_change_gate") as refresh:
                self.assertEqual(client.post(self.URL).status_code, 404)
                _register(home)
                for path in ("0", "07", "-1", "abc", "1e3", "12345678901"):
                    with self.subTest(change_id=path):
                        self.assertEqual(client.post(f"{BASE}/changes/acme-sample/{path}/refresh-gate").status_code,
                                         422)
                for body in ([], "x", {"extra": 1}, {"expected_head_sha": "abc"}, {"expected_head_sha": None},
                             {"workstream": "../x"}, {"workstream": 3}):
                    with self.subTest(body=body):
                        self.assertEqual(client.post(self.URL, json=body).status_code, 422)
                _register_local(home)
                self.assertEqual(client.post(f"{BASE}/changes/local-app/7/refresh-gate").status_code, 422)
                refresh.assert_not_called()
                (home / "plugin-data" / "factonio" / "repos.json").write_text("{", encoding="utf-8")
                self.assertEqual(client.post(self.URL).status_code, 503)

    def test_success_and_forge_failure_return_scrubbed_snapshots(self):
        from unittest import mock

        from factonio.trail import capture_gate_snapshot

        with isolated_hermes_home() as home:
            _register(home)
            api = _load_plugin_api("factonio_test_refresh_gate")
            client = _client(api)
            ok_snap = capture_gate_snapshot(_gate_result(), repo_slug="acme-sample", forge="github", change_id=7,
                                            source="manual_refresh")
            with mock.patch.object(api._repos, "refresh_change_gate", return_value=(True, ok_snap, None)) as refresh:
                r = client.post(self.URL, json={"expected_head_sha": GATE_HEAD.upper(), "workstream": "ws-ci"})
            self.assertEqual(r.status_code, 200, r.text)
            refresh.assert_called_once_with("acme-sample", 7, source="manual_refresh")
            self.assertEqual((r.json()["ok"], r.json()["head_sha_matches"], r.json()["snapshot"]["change_ref"]),
                             (True, True, "#7"))
            err = capture_gate_snapshot({"ok": False, "repo": "acme/sample", "error": "timed out"},
                                        repo_slug="acme-sample", forge="github", change_id=7)
            failure = (False, err, "Merge Gate refresh failed (unreachable)")
            with mock.patch.object(api._repos, "refresh_change_gate", return_value=failure):
                r = client.post(self.URL, json={"expected_head_sha": "d" * 40})
            self.assertEqual(r.status_code, 502, r.text)
            detail = r.json()["detail"]
            self.assertEqual((detail["ok"], detail["error"], detail["head_sha_matches"], detail["snapshot"]["error_kind"]),
                             (False, "Merge Gate refresh failed (unreachable)", None, "unreachable"))
            self.assertEqual(detail["snapshot"]["last_ok_at"], ok_snap["checked_at"])
            with mock.patch.object(api._repos, "refresh_change_gate", return_value=(False, None, None)):
                r = client.post(self.URL)
            self.assertEqual((r.status_code, r.json()["detail"]["snapshot"]), (502, None))

    def _gate_views(self, client: Any, response: Any, change_id: int) -> list[dict[str, Any]]:
        """``response``'s snapshot, then the stored `GET /cards` projection of ``change_id``."""
        body = response.json()
        snap = body["detail"]["snapshot"] if response.status_code == 502 else body["snapshot"]
        gates = client.get(f"{BASE}/cards?workstream=ws-ci").json()["workstreams"]["ws-ci"]["change_gates"]
        return [snap, *[g for g in gates if g["change_id"] == change_id]]

    def test_timed_out_refresh_persists_and_returns_a_fail_closed_error_snapshot(self):
        import importlib
        import threading
        import time
        from unittest import mock

        from factonio.trail import capture_gate_snapshot

        with isolated_hermes_home() as home:
            _register(home)
            _seed_change_cards(home)
            healthy = capture_gate_snapshot(_gate_result(), repo_slug="acme-sample", forge="github", change_id=7)
            self.assertEqual((healthy["ok"], healthy["ready_to_merge"], healthy["ci"]["checks_passed"]), (True, True, 2))
            api = _load_plugin_api("factonio_test_refresh_gate")
            client = _client(api)
            refresher = importlib.import_module(f"{api._repos.__name__}.gate_refresh")
            release = threading.Event()

            def stuck_forge(*_a: Any, **_k: Any) -> dict[str, Any]:
                release.wait(5)
                return _gate_result()

            with mock.patch.object(api._repos, "inspect_pr_gate", side_effect=stuck_forge), \
                    mock.patch.object(refresher, "REFRESH_TIMEOUT_S", 0.1), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due"):
                r = client.post(self.URL)
                self.assertEqual(r.status_code, 502, r.text)
                self.assertEqual(r.json()["detail"]["error"], "Merge Gate refresh timed out")
                views = self._gate_views(client, r, 7)
                release.set()  # the abandoned query finishes green, but never overwrites the error snapshot
                for _ in range(100):
                    if not refresher._INFLIGHT:
                        break
                    time.sleep(0.02)
                views += self._gate_views(client, r, 7)[1:]
            self.assertEqual(len(views), 3)
            for view in views:
                ci = view["ci"]
                self.assertEqual((view["ok"], view["error_kind"], view["ready_to_merge"], view["last_ok_at"]),
                                 (False, "unreachable", False, healthy["checked_at"]))
                self.assertEqual((ci["checks"], ci["checks_passed"], ci["checks_failed"], ci["checks_pending"],
                                  ci["checks_skipped"]), ([], 0, 0, 0, 0))
            self.assertEqual((refresher._INFLIGHT, refresher.REFRESH_SLOTS.live), ({}, 0))

    def test_an_unsaved_refresh_never_returns_the_older_stored_ready_snapshot(self):
        import importlib
        from unittest import mock

        from factonio.trail import capture_gate_snapshot

        failed = _gate_result(head_rollup_state="FAILURE", ready_to_merge=False, merge_state_status="BLOCKED",
                              check_details=[{"name": "unit", "status": "fail", "optional": False, "duration_s": 4.0}])
        with isolated_hermes_home() as home:
            _register(home)
            _seed_change_cards(home)
            ready = capture_gate_snapshot(_gate_result(), repo_slug="acme-sample", forge="github", change_id=7)
            self.assertEqual((ready["ok"], ready["ready_to_merge"]), (True, True))
            api = _load_plugin_api("factonio_test_refresh_gate")
            client = _client(api)
            snapshots = importlib.import_module(f"{api._repos.__name__.rpartition('.')[0]}.trail.gate_snapshots")
            with mock.patch.object(api._repos, "inspect_pr_gate", return_value=failed), \
                    mock.patch.object(snapshots, "atomic_write_json", side_effect=OSError("disk full")), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due"):
                r = client.post(self.URL, json={"expected_head_sha": GATE_HEAD})
            self.assertEqual(r.status_code, 502, r.text)
            detail = r.json()["detail"]
            snap = detail["snapshot"]
            self.assertEqual((detail["ok"], detail["error"], snap["ok"], snap["ready_to_merge"], snap["ci"]["checks"],
                              snap["last_ok_at"]),
                             (False, "Merge Gate snapshot could not be saved", False, False, [], ready["checked_at"]))
            self.assertNotIn("disk full", r.text)

    def test_gitlab_change_with_unknown_prerequisites_is_never_ready(self):
        from unittest import mock

        from factonio.adapters.forges.gitlab import GitLabForgeAdapter
        from factonio.foundation.ports import ChangeState
        from factonio.repos import add_repo

        live = ChangeState(forge="gitlab", change_id=3, state="open", head_sha=GATE_HEAD, head_branch="f",
                           base_branch="main", mergeable=None, approved=None, checks=())
        with isolated_hermes_home() as home:
            (home / "gl" / ".git").mkdir(parents=True)
            add_repo("https://gitlab.com/grp/app", local_path=str(home / "gl"), clone=False, inspect_remote=False)
            registry = home / "plugin-data" / "factonio" / "repos.json"
            store = json.loads(registry.read_text(encoding="utf-8"))
            for entry in store.values():  # the required-check configuration was never inspected (unknown)
                entry.pop("has_required_checks", None)
            registry.write_text(json.dumps(store), encoding="utf-8")
            _seed_gitlab_card(home)
            api = _load_plugin_api("factonio_test_refresh_gate")
            client = _client(api)
            with mock.patch.object(GitLabForgeAdapter, "inspect_change", return_value=live), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due"):
                r = client.post(f"{BASE}/changes/grp-app/3/refresh-gate")
                self.assertEqual(r.status_code, 200, r.text)
                views = self._gate_views(client, r, 3)
        self.assertEqual(len(views), 2)
        for view in views:
            self.assertEqual((view["ok"], view["forge"], view["has_required_checks"], view["ci"]["checks"],
                              view["reviews"]["approved"], view["reviews"]["clear_confirmed"],
                              view["branch"]["mergeable"], view["ready_to_merge"]),
                             (True, "gitlab", None, [], None, False, None, False))


def _seed_gitlab_card(home: Any) -> None:
    """One ``ws-ci`` Build card for GitLab MR ``grp/app!3`` at ``GATE_HEAD``."""
    import time

    from hermes_cli.kanban_db_connect import connect_closing

    now = time.time()
    with connect_closing(db_path=home / "kanban.db") as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at,"
            " body) VALUES ('t_gl3', '[build] Unit 1', 'factonio', 'done', 'ws-ci', 'sess-ci', ?, ?, ?, 'body')",
            (json.dumps(["factonio:build"]), now - 60, now - 60))
        conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
                     " VALUES ('t_gl3', 'factonio', 'completed', ?, ?, 'completed', ?)",
                     (now - 50, now - 40, json.dumps({"repo": "grp/app", "pr_number": 3, "head_sha": GATE_HEAD})))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
