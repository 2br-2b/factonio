"""Live Mechanical Verification progress snapshots, receipt timings and the ``GET /cards`` live merge.

Pure contracts: `formal_verification` timing normalization (``duration_s`` / ``timeout_s``), `trail.live_progress`
snapshot normalization, progress events, staleness and the receipt-vs-live merge. Shells: atomic snapshot files
(read-only reads, symlink / malformed / dead-writer / stale fail-closed), harness ``progress_cb`` emission, and the
`orchestrator.run_mechanical_verify` lifecycle (published while running, always removed, timings persisted).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from tests._env import isolated_hermes_home
from tests._harness_fixtures import approval_stub
from tests._mechanical_verify import MECHANICAL_CHECKS, SHA, WORKSTREAM, _ci, _feature_repo, _receipt, _register_repo
from tests.test_verify_harness import _make_repo

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    from factonio.trail.live_progress import iso_utc

    return iso_utc(dt)


def _snap(**over: Any) -> dict[str, Any]:
    from factonio.trail.live_progress import new_live_snapshot

    kw: dict[str, Any] = {"workstream": "t1", "repo": "acme-sample", "repo_slug": "acme-sample", "target_mode": "pr",
                          "pr_number": 7, "branch": None, "base_branch": "main", "head_sha": SHA, "ci_policy": "auto",
                          "ci_required": False, "writer_pid": os.getpid(), "now_iso": _iso(NOW)}
    kw.update(over)
    return new_live_snapshot(**kw)


def _planned(*hooks: tuple[str, str, bool, int]) -> dict[str, Any]:
    return {"event": "hooks_planned",
            "hooks": [{"name": n, "kind": k, "optional": o, "timeout_s": t} for n, k, o, t in hooks]}


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class TestReceiptTimings(unittest.TestCase):
    def test_valid_timings_are_kept_and_rounded(self):
        hooks = [{"name": "arch", "kind": "architecture", "ok": True, "duration_s": 1.23456, "timeout_s": 120},
                 {"name": "props", "kind": "property_test", "ok": True, "duration_s": 0, "timeout_s": 600}]
        rec = _receipt(duration_s=12.3456, hook_results=hooks, mechanical_checks={**MECHANICAL_CHECKS, "duration_s": 9.5},
                       formal_spec={"status": "pass", "in_sync": True, "checked": True, "hook_count": 1,
                                    "stale_count": 0, "errors": [], "duration_s": 2},
                       ci_gate={**_ci(), "duration_s": 0.25})
        self.assertEqual(rec["duration_s"], 12.346)
        self.assertEqual((rec["mechanical_checks"]["duration_s"], rec["formal_spec"]["duration_s"],
                          rec["ci_gate"]["duration_s"]), (9.5, 2.0, 0.25))
        self.assertEqual(rec["hook_results"], [
            {"name": "arch", "kind": "architecture", "ok": True, "duration_s": 1.235, "timeout_s": 120},
            {"name": "props", "kind": "property_test", "ok": True, "duration_s": 0.0, "timeout_s": 600}])
        self.assertEqual(rec["status"], "pass")

    def test_invalid_or_absent_timings_are_omitted_and_legacy_receipts_are_unchanged(self):
        legacy = _receipt()
        for key in ("mechanical_checks", "formal_spec", "ci_gate"):
            self.assertNotIn("duration_s", legacy[key])
        self.assertNotIn("duration_s", legacy)
        for bad in (float("nan"), float("inf"), -1, -0.001, True, False, "3", None, [1], {"s": 1}):
            hooks = [{"name": "arch", "kind": "architecture", "ok": True, "duration_s": bad, "timeout_s": bad},
                     {"name": "props", "kind": "property_test", "ok": True}]
            rec = _receipt(duration_s=bad, hook_results=hooks, mechanical_checks={**MECHANICAL_CHECKS, "duration_s": bad},
                           ci_gate={**_ci(), "duration_s": bad})
            self.assertNotIn("duration_s", rec, bad)
            self.assertNotIn("duration_s", rec["mechanical_checks"], bad)
            self.assertNotIn("duration_s", rec["ci_gate"], bad)
            self.assertEqual(rec["hook_results"][0], {"name": "arch", "kind": "architecture", "ok": True}, bad)
            self.assertEqual({k: v for k, v in rec.items()}, {**legacy, "hook_results": rec["hook_results"]}, bad)
        for bad_timeout in (0, -5, 1.5, 120.0, True, "120"):
            hooks = [{"name": "arch", "kind": "architecture", "ok": True, "timeout_s": bad_timeout}]
            self.assertNotIn("timeout_s", _receipt(hook_results=hooks)["hook_results"][0], bad_timeout)

    def test_validate_accepts_timed_and_legacy_but_rejects_malformed_timings(self):
        from factonio.verification.formal import validate_mechanical_verify_receipt

        kw = {"target_mode": "pr", "head_sha": SHA, "pr_number": 7}
        hooks = [{"name": "arch", "kind": "architecture", "ok": True, "duration_s": 1.0, "timeout_s": 60},
                 {"name": "props", "kind": "property_test", "ok": True}]
        timed = _receipt(duration_s=3.0, hook_results=hooks, mechanical_checks={**MECHANICAL_CHECKS, "duration_s": 2.0})
        self.assertEqual(validate_mechanical_verify_receipt(timed, **kw), (True, []))
        self.assertTrue(validate_mechanical_verify_receipt(_receipt(), **kw)[0])
        tampered = [
            {**timed, "duration_s": -1},
            {**timed, "duration_s": "3"},
            {**timed, "mechanical_checks": {**timed["mechanical_checks"], "duration_s": True}},
            {**timed, "formal_spec": {**timed["formal_spec"], "duration_s": -0.5}},
            {**timed, "ci_gate": {**timed["ci_gate"], "duration_s": None}},
            {**timed, "hook_results": [{**hooks[0], "timeout_s": 0}, hooks[1]]},
            {**timed, "hook_results": [{**hooks[0], "timeout_s": 1.5}, hooks[1]]},
            {**timed, "hook_results": [{**hooks[0], "duration_s": [1]}, hooks[1]]},
        ]
        for receipt in tampered:
            ok, errors = validate_mechanical_verify_receipt(receipt, **kw)
            self.assertFalse(ok, receipt)
            self.assertTrue(any("duration_s" in e or "timeout_s" in e for e in errors), errors)

    def test_timings_never_change_the_fast_path(self):
        from factonio.verification.formal import derive_fast_path_from_receipt

        hooks = [{"name": "arch", "kind": "architecture", "ok": True, "duration_s": 1.0, "timeout_s": 60},
                 {"name": "props", "kind": "property_test", "ok": True, "duration_s": 0.0, "timeout_s": 60}]
        timed = _receipt(duration_s=3.0, hook_results=hooks, mechanical_checks={**MECHANICAL_CHECKS, "duration_s": 0.0})
        self.assertEqual(derive_fast_path_from_receipt(timed, rigor="standard"),
                         derive_fast_path_from_receipt(_receipt(), rigor="standard"))


class TestLiveSnapshotCore(unittest.TestCase):
    def test_keys_are_distinct_per_workstream_repo_and_target(self):
        from factonio.trail.live_progress import live_check_key

        keys = {
            live_check_key("t1", "acme-api", "pr", 7), live_check_key("t1", "acme-web", "pr", 7),
            live_check_key("t2", "acme-api", "pr", 7), live_check_key("t1", "acme-api", "pr", 8),
            live_check_key("t1", "acme-api", "local", "7"), live_check_key("t1", "acme-api", "local", "feat"),
            live_check_key("t1", "acme-web", "local", "feat"),
        }
        self.assertEqual(len(keys), 7)
        self.assertEqual(live_check_key("t1", "acme/api", "pr", 7), live_check_key("t1", "acme-api", "pr", 7))
        self.assertRegex(live_check_key("t1", "acme-api", "pr", 7), r"^[0-9a-f]{64}$")

    def test_normalize_fails_closed(self):
        from factonio.trail.live_progress import normalize_live_snapshot

        good = _snap()
        self.assertEqual(normalize_live_snapshot(good), good)
        bad_cases = [
            None, [], {**good, "schema_version": 2}, {**good, "schema_version": True}, {**good, "writer_pid": 0},
            {**good, "writer_pid": True}, {**good, "workstream": ""}, {**good, "workstream": "holdout-x"},
            {**good, "repo": " x"}, {**good, "repo_slug": ""}, {**good, "target_mode": "branch"},
            {**good, "pr_number": 0}, {**good, "pr_number": True}, {**good, "target_mode": "local", "branch": None},
            {**good, "head_sha": "abc"}, {**good, "started_at": "yesterday"}, {**good, "updated_at": None},
            {**good, "ci_policy": "sometimes"}, {**good, "ci_required": 1}, {**good, "harness_present": None},
            {**good, "active_timeout_s": 0}, {**good, "check_groups": {}},
            {**good, "check_groups": {**good["check_groups"], "ci": {"state": "done", "started_at": None, "duration_s": None}}},
            {**good, "check_groups": {**good["check_groups"], "ci": {"state": "pass", "started_at": None, "duration_s": -1}}},
            {**good, "hooks": "x"}, {**good, "hooks": [{"name": "a"}]},
            {**good, "hooks": [{"name": "holdout/s1.py", "kind": None, "optional": False, "status": "pending"}]},
            {**good, "hooks": [{"name": "a\x00", "kind": None, "optional": False, "status": "pending"}]},
            {**good, "hooks": [{"name": "a", "kind": "bogus", "optional": False, "status": "pending"}]},
            {**good, "hooks": [{"name": "a", "kind": None, "optional": False, "status": "pending", "timeout_s": 1.5}]},
            {**good, "hooks": [{"name": "a", "kind": None, "optional": False, "status": "pending"}] * 2},
        ]
        for raw in bad_cases:
            self.assertIsNone(normalize_live_snapshot(raw), raw)

    def test_progress_events_drive_hooks_and_the_formal_check_group(self):
        from factonio.trail.live_progress import apply_progress_event, live_gate_entry, set_check_group

        t0, t1, t2 = _iso(NOW), _iso(NOW + timedelta(seconds=5)), _iso(NOW + timedelta(seconds=9))
        snap = apply_progress_event(_snap(), _planned(("arch", "architecture", False, 120),
                                                      ("model", "formal_spec", False, 600),
                                                      ("lint", "static_check", True, 30)), t0)
        self.assertTrue(snap["harness_present"])
        self.assertEqual([h["status"] for h in snap["hooks"]], ["pending"] * 3)
        self.assertEqual(snap["check_groups"]["formal"]["state"], "queued")
        snap = apply_progress_event(snap, {"event": "hook_started", "name": "model"}, t1)
        self.assertEqual((snap["check_groups"]["formal"]["state"], snap["check_groups"]["formal"]["started_at"]), ("running", t1))
        self.assertEqual((snap["hooks"][1]["status"], snap["hooks"][1]["started_at"], snap["active_timeout_s"]),
                         ("running", t1, 600))
        snap = apply_progress_event(snap, {"event": "hook_finished", "name": "model", "ok": True, "duration_s": 4.0}, t2)
        self.assertEqual(snap["check_groups"]["formal"], {"state": "pass", "started_at": t1, "duration_s": 4.0})
        self.assertIsNone(snap["active_timeout_s"])
        snap = apply_progress_event(snap, {"event": "hook_finished", "name": "arch", "ok": False, "duration_s": 1}, t2)
        snap = apply_progress_event(snap, {"event": "hook_started", "name": "unknown"}, t2)
        snap = apply_progress_event(snap, "garbage", t2)
        self.assertEqual([h["status"] for h in snap["hooks"]], ["fail", "pass", "pending"])
        snap = set_check_group(snap, "harness", "running", t2)
        snap = set_check_group(snap, "ci", "pass", t2, 0.5)
        entry = live_gate_entry(snap)
        self.assertEqual((entry["live"], entry["status"], entry["ok"], entry["decision_id"], entry["duration_s"]),
                         (True, "running", False, None, None))
        self.assertEqual((entry["ts"], entry["started_at"], entry["updated_at"]), (t0, t0, t2))
        self.assertEqual((entry["mechanical_checks"], entry["formal_spec"], entry["ci_gate"]),
                         ("running", "pass", {"policy": "auto", "required": False, "status": "pass"}))
        self.assertEqual(entry["check_group_durations"], {"harness": None, "formal": 4.0, "ci": 0.5})
        self.assertEqual(entry["counts"]["harness_total"], 2)
        self.assertEqual(entry["counts"]["harness_passed"], 1)
        self.assertEqual(entry["counts"]["formal_hooks"], 1)
        self.assertEqual(set(entry["hooks"][0]), {"name", "kind", "optional", "status", "started_at", "duration_s",
                                                  "timeout_s", "waiting_message"})

    def test_hook_waiting_shows_its_message_until_the_hook_starts(self):
        from factonio.trail.live_progress import apply_progress_event, normalize_live_snapshot

        t0, t1, t2 = _iso(NOW), _iso(NOW + timedelta(seconds=5)), _iso(NOW + timedelta(seconds=9))
        snap = apply_progress_event(_snap(), _planned(("e2e", "static_check", False, 600)), t0)
        self.assertIsNone(snap["hooks"][0]["waiting_message"])
        msg = "Waiting for browser resource: 1 ahead in the queue"
        snap = apply_progress_event(snap, {"event": "hook_waiting", "name": "e2e", "resource": "browser",
                                           "message": msg}, t1)
        self.assertEqual((snap["hooks"][0]["status"], snap["hooks"][0]["waiting_message"]), ("pending", msg))
        self.assertEqual(normalize_live_snapshot(snap)["hooks"][0]["waiting_message"], msg)
        for bad in ("", "Waiting for " + "x" * 200, 7, "Not a wait", "Waiting for a\x00b"):
            same = apply_progress_event(snap, {"event": "hook_waiting", "name": "e2e", "message": bad}, t1)
            self.assertIsNone(same["hooks"][0]["waiting_message"], bad)
            self.assertIsNone(normalize_live_snapshot({**snap, "hooks": [{**snap["hooks"][0], "waiting_message": bad}]}))
        snap = apply_progress_event(snap, {"event": "hook_started", "name": "e2e"}, t2)
        self.assertEqual((snap["hooks"][0]["status"], snap["hooks"][0]["waiting_message"]), ("running", None))

    def test_failed_formal_hook_fails_the_check_group_and_no_formal_hooks_skip_it(self):
        from factonio.trail.live_progress import apply_progress_event

        t0 = _iso(NOW)
        snap = apply_progress_event(_snap(), _planned(("m1", "formal_spec", False, 60), ("m2", "formal_spec", False, 60)), t0)
        snap = apply_progress_event(snap, {"event": "hook_finished", "name": "m1", "ok": True, "duration_s": 1}, t0)
        self.assertEqual(snap["check_groups"]["formal"]["state"], "running")
        snap = apply_progress_event(snap, {"event": "hook_finished", "name": "m2", "ok": False, "duration_s": 2}, t0)
        self.assertEqual((snap["check_groups"]["formal"]["state"], snap["check_groups"]["formal"]["duration_s"]), ("fail", 3.0))
        skipped = apply_progress_event(_snap(), _planned(("arch", "architecture", False, 60)), t0)
        self.assertEqual(skipped["check_groups"]["formal"]["state"], "skipped")

    def test_staleness_window(self):
        from factonio.trail.live_progress import is_stale_snapshot, max_stale_s

        self.assertEqual(max_stale_s(_snap()), 180)
        self.assertEqual(max_stale_s({**_snap(), "active_timeout_s": 600}), 660)
        self.assertEqual(max_stale_s({**_snap(), "active_timeout_s": 5000}), 1800)
        running = {**_snap(), "hooks": [{"name": "a", "status": "running", "timeout_s": 300}]}
        self.assertEqual(max_stale_s(running), 360)
        fresh = _snap()
        self.assertFalse(is_stale_snapshot(fresh, NOW + timedelta(seconds=180), writer_alive=True))
        self.assertTrue(is_stale_snapshot(fresh, NOW + timedelta(seconds=181), writer_alive=True))
        self.assertTrue(is_stale_snapshot(fresh, NOW, writer_alive=False))
        self.assertTrue(is_stale_snapshot({**fresh, "updated_at": "nope"}, NOW, writer_alive=True))

    def test_merge_prefers_the_newer_of_receipt_and_live_run(self):
        from factonio.trail.live_progress import live_gate_entry, merge_live_gates

        receipt = {"live": False, "repo_slug": "acme-sample", "target_mode": "pr", "pr_number": 7, "branch": None,
                   "ts": _iso(NOW), "status": "pass"}
        other = {**receipt, "pr_number": 8}
        live_new = live_gate_entry(_snap(now_iso=_iso(NOW + timedelta(seconds=1))))
        live_old = live_gate_entry(_snap(now_iso=_iso(NOW - timedelta(seconds=1))))
        self.assertEqual(merge_live_gates([receipt, other], [live_new]), [live_new, other])
        self.assertEqual(merge_live_gates([receipt, other], [live_old]), [receipt, other])
        same = live_gate_entry(_snap())
        self.assertEqual(merge_live_gates([receipt], [same]), [same])
        other_repo = live_gate_entry(_snap(repo_slug="acme-web", repo="acme-web"))
        self.assertEqual(merge_live_gates([receipt], [other_repo]), [receipt, other_repo])
        local = live_gate_entry(_snap(target_mode="local", pr_number=None, branch="feat"))
        self.assertEqual(merge_live_gates([receipt], [local]), [receipt, local])


class TestLiveSnapshotFiles(unittest.TestCase):
    def test_write_read_roundtrip_and_reads_never_create_the_directory(self):
        from factonio.trail.live_progress import live_checks_dir, read_live_check_progress, write_live_check_progress

        with isolated_hermes_home():
            self.assertEqual(read_live_check_progress(["t1"]), {"t1": []})
            self.assertFalse(live_checks_dir().exists())
            path = write_live_check_progress(_snap(now_iso=_iso(datetime.now(timezone.utc))))
            self.assertEqual(path.parent, live_checks_dir())
            self.assertEqual(list(live_checks_dir().iterdir()), [path])
            out = read_live_check_progress(["t1", "t2", "holdout-x", "", None])
            self.assertEqual(set(out), {"t1", "t2"})
            self.assertEqual(len(out["t1"]), 1)
            self.assertEqual((out["t1"][0]["live"], out["t1"][0]["pr_number"]), (True, 7))
            self.assertEqual(out["t2"], [])
            with self.assertRaises(ValueError):
                write_live_check_progress({**_snap(), "hooks": [{"name": "holdout/s1.py"}]})

    def test_same_number_targets_in_distinct_repos_and_workstreams_never_overwrite(self):
        from factonio.trail.live_progress import live_checks_dir, read_live_check_progress, write_live_check_progress

        with isolated_hermes_home():
            now = _iso(datetime.now(timezone.utc))
            for workstream, repo in (("t1", "acme-api"), ("t1", "acme-web"), ("t2", "acme-api")):
                write_live_check_progress(_snap(workstream=workstream, repo=repo, repo_slug=repo, now_iso=now))
            self.assertEqual(len(list(live_checks_dir().iterdir())), 3)
            out = read_live_check_progress(["t1", "t2"])
            self.assertEqual(sorted(g["repo_slug"] for g in out["t1"]), ["acme-api", "acme-web"])
            self.assertEqual([g["repo_slug"] for g in out["t2"]], ["acme-api"])

    def test_reads_fail_closed_on_irregular_files(self):
        from factonio.trail.live_progress import (
            live_check_key,
            live_checks_dir,
            read_live_check_progress,
            write_live_check_progress,
        )

        with isolated_hermes_home() as home:
            now = datetime.now(timezone.utc)
            path = write_live_check_progress(_snap(now_iso=_iso(now)))
            d = live_checks_dir()
            # malformed JSON, NaN, wrong name, symlink, and a valid snapshot stored under another target's key
            (d / f"{'1' * 64}.json").write_text("{", encoding="utf-8")
            (d / f"{'2' * 64}.json").write_text('{"x": NaN}', encoding="utf-8")
            (d / "notes.json").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            outside = home / "outside.json"
            outside.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            key = live_check_key("t1", "acme-sample", "pr", 99)
            os.symlink(outside, d / f"{key}.json")
            (d / f"{'3' * 64}.json").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(len(read_live_check_progress(["t1"])["t1"]), 1)
            self.assertEqual(read_live_check_progress(["t1"], pid_alive=lambda pid: False), {"t1": []})
            self.assertEqual(read_live_check_progress(["t1"], now=now + timedelta(seconds=181)), {"t1": []})

    def test_symlinked_live_directory_is_ignored_and_never_written(self):
        from factonio.trail.live_progress import live_checks_dir, read_live_check_progress, write_live_check_progress

        with isolated_hermes_home() as home:
            real = home / "elsewhere"
            real.mkdir()
            live_checks_dir().parent.mkdir(parents=True, exist_ok=True)
            os.symlink(real, live_checks_dir())
            with self.assertRaises(OSError):
                write_live_check_progress(_snap(now_iso=_iso(datetime.now(timezone.utc))))
            self.assertEqual(read_live_check_progress(["t1"]), {"t1": []})

    def test_dead_writer_pid_is_never_running(self):
        from factonio.trail.live_progress import read_live_check_progress, write_live_check_progress

        with isolated_hermes_home():
            write_live_check_progress(_snap(writer_pid=_dead_pid(), now_iso=_iso(datetime.now(timezone.utc))))
            self.assertEqual(read_live_check_progress(["t1"]), {"t1": []})

    def test_tracker_clears_only_its_own_snapshot_and_never_raises(self):
        from factonio.trail.live_progress import LiveCheckTracker, live_checks_dir, write_live_check_progress

        target = {"workstream": "t1", "repo": "acme-sample", "repo_slug": "acme-sample", "target_mode": "pr",
                  "pr_number": 7, "branch": None, "base_branch": None, "head_sha": None, "ci_policy": "auto",
                  "ci_required": True}
        with isolated_hermes_home():
            tracker = LiveCheckTracker.start(**target)
            tracker.check_group("ci", "running")
            tracker.check_group("ci", "pass")
            self.assertIsNotNone(tracker.snapshot["check_groups"]["ci"]["duration_s"])
            tracker.progress({"event": "hooks_planned", "hooks": "not a list"})
            tracker.progress(None)  # type: ignore[arg-type]  # malformed events are ignored, never raised
            # a newer run of the same target took over the file: this tracker must not delete it
            newer = {**tracker.snapshot, "started_at": _iso(datetime.now(timezone.utc) + timedelta(seconds=1))}
            path = write_live_check_progress(newer)
            tracker.clear()
            self.assertTrue(path.exists())
            path.unlink()
            tracker.publish()
            tracker.clear()
            self.assertEqual(list(live_checks_dir().iterdir()), [])
            with mock.patch("factonio.trail.live_progress.write_live_check_progress", side_effect=OSError("disk")):
                LiveCheckTracker.start(**target).clear()


class TestHarnessProgress(unittest.TestCase):
    def test_run_harness_hooks_emits_public_events_and_timings(self):
        from factonio.harness import run_harness_hooks

        # Explicit hooks on a harness-less checkout: the subject is progress events, not owner approval.
        with isolated_hermes_home() as home, approval_stub():
            repo = _make_repo(home)
            hooks = [{"name": "ok-hook", "kind": "architecture", "command": "true", "timeout": 30},
                     {"name": "bad-hook", "kind": "static_check", "command": "false", "optional": True}]
            events: list[dict[str, Any]] = []
            res = run_harness_hooks(repo, hooks=hooks, timeout=45, progress_cb=events.append)
            self.assertEqual([e["event"] for e in events],
                             ["hooks_planned", "hook_started", "hook_finished", "hook_started", "hook_finished"])
            self.assertEqual(events[0]["hooks"], [
                {"name": "ok-hook", "kind": "architecture", "optional": False, "timeout_s": 30},
                {"name": "bad-hook", "kind": "static_check", "optional": True, "timeout_s": 45}])
            self.assertEqual((events[2]["ok"], events[4]["ok"]), (True, False))
            for event in events:
                self.assertNotIn("command", json.dumps(event))
                self.assertNotIn("stdout", event)
            self.assertEqual([r["timeout_s"] for r in res["results"]], [30, 45])
            self.assertTrue(all(isinstance(r["duration_s"], float) and r["duration_s"] >= 0 for r in res["results"]))

            def boom(event: dict[str, Any]) -> None:
                raise RuntimeError("display broke")

            again = run_harness_hooks(repo, hooks=hooks, timeout=45, progress_cb=boom)
            self.assertEqual((again["ok"], again["ran"], again["passed"]), (True, 2, 1))


class _Observer:
    """A ``**kwargs`` runner that records the live ``GET /cards`` view while the real Mechanical Verification local run executes."""

    def __init__(self) -> None:
        self.seen: list[list[dict[str, Any]]] = []
        self.got_progress_cb = False

    def __call__(self, repo_spec: str, **kw: Any) -> dict[str, Any]:
        from factonio.harness import run_mechanical_verify_local
        from factonio.trail import read_live_check_progress

        self.got_progress_cb = callable(kw.get("progress_cb"))
        inner = kw.get("progress_cb")

        def spy(event: dict[str, Any]) -> None:
            if inner is not None:
                inner(event)
            self.seen.append(read_live_check_progress([WORKSTREAM])[WORKSTREAM])

        return run_mechanical_verify_local(repo_spec, **{**kw, "progress_cb": spy})


class TestOrchestratorLifecycle(unittest.TestCase):
    def test_live_snapshot_is_published_while_running_and_removed_after(self):
        from factonio.orchestrator import run_mechanical_verify
        from factonio.trail.live_progress import live_checks_dir

        with isolated_hermes_home() as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            observer = _Observer()
            res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=observer)
            self.assertEqual(res["status"], "pass")
            self.assertTrue(observer.got_progress_cb)
            self.assertTrue(observer.seen and all(len(view) == 1 for view in observer.seen))
            last = observer.seen[-1][0]
            self.assertEqual((last["live"], last["status"], last["target_mode"], last["branch"], last["head_sha"]),
                             (True, "running", "local", "feat", head))
            self.assertEqual((last["mechanical_checks"], last["ci_gate"]["status"]), ("running", "skipped"))
            self.assertEqual({h["name"]: h["status"] for h in last["hooks"]}, {"arch": "pass", "props": "pass"})
            self.assertEqual(list(live_checks_dir().iterdir()), [])
            receipt = res["receipt"]
            self.assertIsInstance(receipt["duration_s"], float)
            self.assertIsInstance(receipt["mechanical_checks"]["duration_s"], float)
            self.assertNotIn("duration_s", receipt["ci_gate"])  # the CI pre-gate is not required here
            self.assertTrue(all(isinstance(h["duration_s"], float) and h["timeout_s"] > 0
                                for h in receipt["hook_results"]))

    def test_fixed_signature_runner_never_receives_progress_cb(self):
        from factonio.orchestrator import run_mechanical_verify

        calls: list[dict[str, Any]] = []

        def fixed(repo_spec, *, head_sha, base_ref, holdout_dir, timeout):  # no progress_cb, no **kwargs
            calls.append({"head_sha": head_sha})
            from factonio.harness import run_mechanical_verify_local

            return run_mechanical_verify_local(repo_spec, head_sha=head_sha, base_ref=base_ref, holdout_dir=holdout_dir,
                                      timeout=timeout)

        with isolated_hermes_home() as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=fixed)
            self.assertEqual((res["status"], len(calls)), ("pass", 1))
            self.assertIsInstance(res["receipt"]["mechanical_checks"]["duration_s"], float)

    def test_snapshot_is_removed_when_the_run_raises(self):
        from factonio.orchestrator import run_mechanical_verify
        from factonio.trail.live_progress import live_checks_dir

        with isolated_hermes_home() as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            with mock.patch("factonio.orchestrator._mv_log", side_effect=RuntimeError("trail down")):
                with self.assertRaises(RuntimeError):
                    run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
            self.assertTrue(live_checks_dir().is_dir())
            self.assertEqual(list(live_checks_dir().iterdir()), [])

    def test_required_ci_pre_gate_is_timed(self):
        from factonio.orchestrator import run_mechanical_verify

        def pending_gate(full_repo: str, pr: int, **kw: Any) -> dict[str, Any]:
            return {"ok": True, "head_sha": SHA, "base_branch": "main", "head_rollup_state": "PENDING",
                    "checks": {"passed": [], "failed": [], "pending": ["ci"]}, "approval_gates": []}

        with isolated_hermes_home() as home:
            repo, _, _ = _feature_repo(home)
            _register_repo(repo)
            res = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=SHA, gate_verify_on_ci="always",
                                           pr_gate_fn=pending_gate)
            self.assertEqual(res["status"], "pending")
            self.assertIsInstance(res["receipt"]["ci_gate"]["duration_s"], float)
            self.assertIsInstance(res["receipt"]["duration_s"], float)


class TestOversizedNumbersFailClosed(unittest.TestCase):
    """A valid JSON integer beyond IEEE-754 float range (``10**400``) is malformed timing, never an exception."""

    HUGE = 10 ** 400

    def test_duration_or_none_is_total(self):
        from factonio.foundation.vocabulary import duration_or_none

        for bad in (self.HUGE, -self.HUGE, float("nan"), float("inf"), -1, True, "1", None):
            self.assertIsNone(duration_or_none(bad), bad)
        self.assertEqual(duration_or_none(10 ** 300), float(10 ** 300))
        self.assertEqual(str(duration_or_none(-0.0)), "0.0")
        self.assertEqual(str(duration_or_none(0.0001)), "0.0")

    def test_parse_iso_utc_rejects_out_of_range_offsets(self):
        from factonio.trail.live_progress import parse_iso_utc

        for bad in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
            self.assertIsNone(parse_iso_utc(bad), bad)

    def _plant(self, mutate: Any) -> None:
        from factonio.trail.live_progress import LiveCheckTracker, live_checks_dir

        tracker = LiveCheckTracker.start(
            workstream="t1", repo="acme-sample", repo_slug="acme-sample", target_mode="pr", pr_number=7, branch=None,
            base_branch="main", head_sha=SHA, ci_policy="auto", ci_required=True)
        tracker.check_group("ci", "running")
        tracker.check_group("ci", "pass")
        tracker.progress(_planned(("arch", "architecture", False, 60)))
        tracker.progress({"event": "hook_started", "name": "arch"})
        (path,) = live_checks_dir().iterdir()
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_reader_and_get_cards_ignore_an_oversized_duration(self):
        from tests.test_mechanical_verify_dashboard import BASE
        from tests.test_watchdog_metrics_api import _client, _load_plugin_api

        from factonio.trail.live_progress import read_live_check_progress

        mutations = (
            lambda d: d["check_groups"]["ci"].update(duration_s=self.HUGE),
            lambda d: d["hooks"][0].update(duration_s=self.HUGE),
            lambda d: d["hooks"][0].update(timeout_s=self.HUGE, started_at="0001-01-01T00:00:00+01:00"),
            lambda d: d.update(writer_pid=self.HUGE),
            lambda d: d.update(updated_at="9999-12-31T23:59:59-01:00"),
        )
        for i, mutate in enumerate(mutations):
            with self.subTest(i=i), isolated_hermes_home():
                self._plant(mutate)
                self.assertEqual(read_live_check_progress(["t1"]), {"t1": []})
                client = _client(_load_plugin_api(f"factonio_test_mv_overflow_{i}"))
                resp = client.get(f"{BASE}/cards?workstream=t1")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["workstreams"]["t1"]["mechanical_verifications"], [])

    def test_validate_receipt_rejects_oversized_timings_without_raising(self):
        from factonio.verification.formal import validate_mechanical_verify_receipt

        kw = {"target_mode": "pr", "head_sha": SHA, "pr_number": 7}
        hooks = [{"name": "arch", "kind": "architecture", "ok": True}, {"name": "props", "kind": "property_test", "ok": True}]
        timed = _receipt(hook_results=hooks)
        self.assertEqual(validate_mechanical_verify_receipt(timed, **kw), (True, []))
        for receipt in ({**timed, "duration_s": self.HUGE},
                        {**timed, "mechanical_checks": {**timed["mechanical_checks"], "duration_s": self.HUGE}},
                        {**timed, "hook_results": [{**hooks[0], "duration_s": self.HUGE}, hooks[1]]},
                        {**timed, "optional_hook_results": [{"name": "lint", "ok": True, "duration_s": self.HUGE}]}):
            ok, errors = validate_mechanical_verify_receipt(receipt, **kw)
            self.assertFalse(ok)
            self.assertTrue(any("duration_s" in e for e in errors), errors)
        self.assertNotIn("duration_s", _receipt(duration_s=self.HUGE))


TAINTED_BASE = "fix/holdout-barrier"


def _tainted_base_gate(head: str) -> Any:
    def gate(full_repo: str, pr: int, **kw: Any) -> dict[str, Any]:
        return {"ok": True, "head_sha": head, "base_branch": TAINTED_BASE, "head_rollup_state": "SUCCESS",
                "checks": {"passed": ["ci"], "failed": [], "pending": []}, "approval_gates": []}
    return gate


class TestTrackerNeverPoisonsCleanup(unittest.TestCase):
    """A field that does not normalize (a stacked PR's holdout-named base) never leaks the live snapshot file."""

    def test_update_drops_invalid_fields_keeps_valid_ones_and_clear_removes_the_file(self):
        from factonio.trail.live_progress import LiveCheckTracker, live_checks_dir, read_live_check_progress

        with isolated_hermes_home():
            tracker = LiveCheckTracker.start(
                workstream="t1", repo="acme-sample", repo_slug="acme-sample", target_mode="pr", pr_number=7, branch=None,
                base_branch=None, head_sha=None, ci_policy="auto", ci_required=False)
            tracker.update(head_sha=SHA, base_branch=TAINTED_BASE)
            self.assertEqual((tracker.snapshot["head_sha"], tracker.snapshot["base_branch"]), (SHA, None))
            tracker.update(pr_number=8)  # retargeting would orphan the published file: dropped
            self.assertEqual(tracker.snapshot["pr_number"], 7)
            tracker.check_group("harness", "running")
            (entry,) = read_live_check_progress(["t1"])["t1"]
            self.assertEqual((entry["head_sha"], entry["base_branch"], entry["mechanical_checks"]), (SHA, None, "running"))
            tracker.snapshot = {**tracker.snapshot, "base_branch": TAINTED_BASE}  # even a poisoned state clears
            tracker.clear()
            self.assertEqual(list(live_checks_dir().iterdir()), [])

    def _assert_not_stuck_running(self, home: Any) -> None:
        from tests.test_mechanical_verify_dashboard import BASE
        from tests.test_watchdog_metrics_api import _client, _load_plugin_api

        from factonio.trail.live_progress import live_checks_dir

        self.assertEqual(list(live_checks_dir().iterdir()), [])
        client = _client(_load_plugin_api(f"factonio_test_mv_tainted_{id(home)}"))
        resp = client.get(f"{BASE}/cards?workstream={WORKSTREAM}")
        self.assertEqual(resp.status_code, 200)
        gates = resp.json()["workstreams"][WORKSTREAM]["mechanical_verifications"]
        self.assertFalse(any(g.get("live") or g.get("status") == "running" for g in gates), gates)

    def test_run_with_a_holdout_named_stacked_base_leaks_nothing(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home() as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            res = run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, gate_verify_on_ci="never",
                                           pr_gate_fn=_tainted_base_gate(head))
            self.assertIn(res["status"], ("pass", "fail", "pending"))
            self._assert_not_stuck_running(home)

    def test_raising_run_with_a_holdout_named_stacked_base_leaks_nothing(self):
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home() as home:
            repo, _, head = _feature_repo(home)
            _register_repo(repo)
            with mock.patch("factonio.orchestrator._mv_log", side_effect=RuntimeError("trail down")):
                with self.assertRaises(RuntimeError):
                    run_mechanical_verify("acme/svc", WORKSTREAM, 7, head_sha=head, gate_verify_on_ci="never",
                                             pr_gate_fn=_tainted_base_gate(head))
            self._assert_not_stuck_running(home)


def _optional_hooks_repo(home: Any) -> tuple[Any, str]:
    """``(repo, head_sha)``: like `_feature_repo` with two required plus one passing and one failing optional hook."""
    from factonio.harness import bootstrap_verify_harness
    from tests.test_verify_harness import _commit_all, _git, _write

    repo = _make_repo(home)
    res = bootstrap_verify_harness(str(repo), hooks=[
        {"name": "arch", "kind": "architecture", "command": "true"},
        {"name": "props", "kind": "property_test", "command": "true"},
        {"name": "opt-ok", "kind": "static_check", "command": "true", "optional": True, "timeout": 30},
        {"name": "opt-bad", "kind": "static_check", "command": "false", "optional": True, "timeout": 40},
    ])
    assert res["written"], res
    _commit_all(repo, "harness")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, "svc/core.py", "X = 1\n")
    head = _commit_all(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    return repo, head


class TestOptionalHooksLiveToCompleted(unittest.TestCase):
    def test_executed_optional_hooks_survive_into_the_completed_card_without_gating(self):
        from tests.test_mechanical_verify_dashboard import BASE
        from tests.test_watchdog_metrics_api import _client, _load_plugin_api

        from factonio.verification.formal import derive_fast_path_from_receipt
        from factonio.orchestrator import run_mechanical_verify

        with isolated_hermes_home() as home:
            repo, head = _optional_hooks_repo(home)
            _register_repo(repo)
            observer = _Observer()
            res = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head, run_mechanical_checks_fn=observer)
            self.assertEqual(res["status"], "pass")  # (a) a failing optional hook never fails the gate
            live = {h["name"]: h for h in observer.seen[-1][0]["hooks"]}
            self.assertEqual({n: (h["optional"], h["status"]) for n, h in live.items()},
                             {"arch": (False, "pass"), "props": (False, "pass"), "opt-ok": (True, "pass"),
                              "opt-bad": (True, "fail")})
            receipt = res["receipt"]
            self.assertEqual([h["name"] for h in receipt["hook_results"]], ["arch", "props"])
            self.assertEqual([(h["name"], h["ok"]) for h in receipt["optional_hook_results"]],
                             [("opt-ok", True), ("opt-bad", False)])
            without = {k: v for k, v in receipt.items() if k != "optional_hook_results"}
            self.assertEqual(derive_fast_path_from_receipt(receipt, rigor="standard"),
                             derive_fast_path_from_receipt(without, rigor="standard"))
            client = _client(_load_plugin_api("factonio_test_mv_optional_hooks"))
            (gate,) = client.get(f"{BASE}/cards?workstream={WORKSTREAM}").json()["workstreams"][WORKSTREAM]["mechanical_verifications"]
            self.assertEqual((gate["live"], gate["status"]), (False, "pass"))
            # (b) the harness counts stay required-only
            self.assertEqual((gate["counts"]["harness_passed"], gate["counts"]["harness_total"]), (2, 2))
            # (c) the completed hooks keep every executed optional hook, typed and timed
            done = {h["name"]: h for h in gate["hooks"]}
            self.assertEqual(list(done), ["arch", "props", "opt-ok", "opt-bad"])
            for name, status, timeout in (("opt-ok", "pass", 30), ("opt-bad", "fail", 40)):
                self.assertEqual((done[name]["optional"], done[name]["status"], done[name]["timeout_s"]),
                                 (True, status, timeout))
                self.assertIsInstance(done[name]["duration_s"], float)
                self.assertEqual((live[name]["timeout_s"], live[name]["status"]), (timeout, status))
                self.assertIsInstance(live[name]["duration_s"], float)
            self.assertFalse(done["arch"]["optional"])

    def test_receipt_keeps_only_well_formed_optional_results_and_legacy_receipts_are_unchanged(self):
        legacy = _receipt()
        self.assertNotIn("optional_hook_results", legacy)
        self.assertEqual(_receipt(optional_hook_results=[None, {"name": " x", "ok": True}, {"name": "y"}]), legacy)
        rec = _receipt(optional_hook_results=[{"name": "lint", "kind": "static_check", "ok": False, "duration_s": 1,
                                               "timeout_s": 5, "stdout": "secret"}])
        self.assertEqual(rec["optional_hook_results"],
                         [{"name": "lint", "kind": "static_check", "ok": False, "duration_s": 1.0, "timeout_s": 5}])
        self.assertEqual((rec["status"], rec["ok"]), ("pass", True))


PATH_NAMES = ("/etc/passwd", "/Users/alice/secret.py", "C:\\Windows\\System32\\cmd.exe", "src/secret.py", "a..b")
SURROGATE = "\ud800"


def _cards(name: str) -> Any:
    from tests.test_mechanical_verify_dashboard import BASE
    from tests.test_watchdog_metrics_api import _client, _load_plugin_api

    resp = _client(_load_plugin_api(name)).get(f"{BASE}/cards?workstream=t1")
    resp.content.decode("utf-8")  # strictly valid UTF-8 JSON
    return resp


class TestUnicodeAndPathBarrier(unittest.TestCase):
    """Unpaired surrogates and path-like hook names never crash `GET /cards` nor reach it, the Decision Trail or a
    passing receipt: snapshots, completed receipts and receipt validation all fail closed."""

    def test_live_snapshot_with_a_surrogate_or_path_is_ignored_and_cards_stay_200(self):
        from factonio.trail.live_progress import normalize_live_snapshot, read_live_check_progress

        mutations = (
            lambda d: d["hooks"][0].update(name="lint" + SURROGATE),
            lambda d: d.update(repo="acme" + SURROGATE),
            lambda d: d.update(base_branch="main" + SURROGATE),
            lambda d: d.update(workstream="t1" + SURROGATE),
            lambda d: d.update(updated_at=d["updated_at"][:-1] + SURROGATE),
            lambda d: d["check_groups"]["ci"].update(started_at=SURROGATE),
            *(lambda d, n=n: d["hooks"][0].update(name=n) for n in PATH_NAMES),
        )
        for i, mutate in enumerate(mutations):
            with self.subTest(i=i), isolated_hermes_home():
                TestOversizedNumbersFailClosed()._plant(mutate)
                self.assertEqual(read_live_check_progress(["t1"]), {"t1": []})
                resp = _cards(f"factonio_test_mv_unicode_live_{i}")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["workstreams"]["t1"]["mechanical_verifications"], [])
        snap = _snap(branch=None)
        self.assertIsNotNone(normalize_live_snapshot(snap))
        self.assertIsNone(normalize_live_snapshot({**snap, "repo": "x" + SURROGATE}))

    def test_tracker_never_publishes_surrogates_and_drops_path_like_planned_hooks(self):
        from factonio.trail.live_progress import LiveCheckTracker, live_checks_dir

        base = {"workstream": "t1", "repo": "acme-sample", "repo_slug": "acme-sample", "target_mode": "pr",
                "pr_number": 7, "branch": None, "base_branch": "main", "head_sha": SHA, "ci_policy": "auto",
                "ci_required": False}
        for i, over in enumerate(({"repo": "acme" + SURROGATE}, {"branch": "feat" + SURROGATE},
                                  {"base_branch": "main" + SURROGATE})):
            with self.subTest(over=over), isolated_hermes_home():
                LiveCheckTracker.start(**{**base, **over})
                self.assertFalse(live_checks_dir().exists() and any(live_checks_dir().iterdir()))
                self.assertEqual(_cards(f"factonio_test_mv_unicode_start_{i}").status_code, 200)
        with isolated_hermes_home():
            tracker = LiveCheckTracker.start(**base)
            tracker.progress(_planned(("arch", "architecture", False, 60), *((n, "static_check", False, 60)
                                                                           for n in (*PATH_NAMES, "x" + SURROGATE))))
            tracker.progress({"event": "hook_started", "name": "/etc/passwd"})
            resp = _cards("factonio_test_mv_unicode_planned")
            (gate,) = resp.json()["workstreams"]["t1"]["mechanical_verifications"]
            self.assertEqual([h["name"] for h in gate["hooks"]], ["arch"])
            for leaked in ("passwd", "secret", "Windows", "a..b"):
                self.assertNotIn(leaked, resp.text)
            tracker.clear()

    def test_completed_receipts_with_surrogates_or_paths_never_break_or_reach_cards(self):
        from tests.test_mechanical_verify_dashboard import _log_receipt

        from factonio import trail

        good = _receipt(pr_number=7)
        hooks = [{"name": n, "kind": "static_check", "ok": True} for n in PATH_NAMES]
        with isolated_hermes_home():
            _log_receipt(trail, {**good, "pr_number": 7, "branch": "feat" + SURROGATE,
                                 "base_branch": "main" + SURROGATE})
            _log_receipt(trail, {**good, "pr_number": 8, "hook_results": [*good["hook_results"], *hooks],
                                 "optional_hook_results": [{"name": "lint" + SURROGATE, "ok": True}, *hooks],
                                 "public_errors": ["x" + SURROGATE]})
            _log_receipt(trail, {**good, "target_mode": "local", "pr_number": None, "branch": "f" + SURROGATE})
            resp = _cards("factonio_test_mv_unicode_receipts")
            self.assertEqual(resp.status_code, 200)
            gates = {g["pr_number"]: g for g in resp.json()["workstreams"]["t1"]["mechanical_verifications"]}
            self.assertEqual(set(gates), {7, 8, None})  # trail.db persists lone surrogates already replaced by "?"
            self.assertEqual((gates[7]["branch"], gates[7]["base_branch"], gates[None]["branch"]), ("feat?", "main?", "f?"))
            self.assertEqual([h["name"] for h in gates[8]["hooks"]], ["arch", "props", "lint?"])
            for leaked in ("passwd", "secret", "Windows", "a..b", "\\ud800"):
                self.assertNotIn(leaked, resp.text)
            from tests.test_mechanical_verify_dashboard import BASE
            from tests.test_watchdog_metrics_api import _client, _load_plugin_api

            trail_resp = _client(_load_plugin_api("factonio_test_mv_unicode_trail")).get(f"{BASE}/trail?workstream=t1")
            self.assertEqual(trail_resp.status_code, 200)
            trail_resp.content.decode("utf-8")

    def test_receipts_with_path_like_names_or_unknown_kinds_fail_validation(self):
        from factonio.verification.formal import validate_mechanical_verify_receipt

        kw = {"target_mode": "pr", "head_sha": SHA, "pr_number": 7}
        good = _receipt()
        self.assertEqual(validate_mechanical_verify_receipt(good, **kw), (True, []))
        bad_entries = [{"name": n, "kind": "static_check", "ok": True} for n in (*PATH_NAMES, "x" + SURROGATE)]
        bad_entries += [{"name": "lint", "kind": k, "ok": True} for k in ("not_a_valid_kind", None, 3)]
        for entry in bad_entries:
            for receipt in ({**good, "optional_hook_results": [entry]},
                            {**good, "hook_results": [*good["hook_results"], entry]},
                            {**good, "required_hooks": [*good["required_hooks"], {**entry, "optional": False}]}):
                with self.subTest(entry=entry):
                    ok, errors = validate_mechanical_verify_receipt(receipt, **kw)
                    self.assertFalse(ok)
                    self.assertTrue(errors)
        for key in ("branch", "base_branch"):
            ok, _ = validate_mechanical_verify_receipt({**good, key: "main" + SURROGATE}, **kw)
            self.assertFalse(ok)

    def test_builder_never_records_paths_or_surrogates(self):
        hooks = [{"name": "arch", "kind": "architecture", "optional": False},
                 {"name": "/etc/passwd", "kind": "static_check", "optional": False}]
        results = [{"name": "arch", "kind": "architecture", "ok": True},
                   {"name": "/etc/passwd", "kind": "static_check", "ok": True}]
        rec = _receipt(required_hooks=hooks, hook_results=results,
                       optional_hook_results=[{"name": "src/secret.py", "ok": True}, {"name": "lint", "ok": True}])
        self.assertNotIn("passwd", json.dumps(rec))
        self.assertNotIn("secret", json.dumps(rec))
        self.assertEqual([h["name"] for h in rec["hook_results"]], ["arch", None])
        self.assertEqual([h["name"] for h in rec["optional_hook_results"]], ["lint"])
        self.assertEqual((rec["status"], rec["ok"]), ("fail", False))
        for key in ("branch", "base_branch", "base_ref", "repo"):
            with self.assertRaises(ValueError):
                _receipt(**{key: "x" + SURROGATE})

    def test_real_harness_hook_named_like_a_path_fails_closed_and_never_leaks(self):
        from factonio.harness import bootstrap_verify_harness
        from factonio.orchestrator import run_mechanical_verify
        from tests.test_verify_harness import _commit_all, _git, _write

        with isolated_hermes_home() as home:
            repo = _make_repo(home)
            res = bootstrap_verify_harness(str(repo), hooks=[
                {"name": "arch", "kind": "architecture", "command": "true"},
                {"name": "/etc/passwd", "kind": "static_check", "command": "true"}])
            assert res["written"], res
            _commit_all(repo, "harness")
            _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
            _git(repo, "checkout", "-q", "-b", "feat")
            _write(repo, "svc/core.py", "X = 1\n")
            head = _commit_all(repo, "feature")
            _git(repo, "checkout", "-q", "main")
            _register_repo(repo)
            out = run_mechanical_verify("acme/svc", WORKSTREAM, branch="feat", head_sha=head)
            self.assertEqual(out["status"], "fail")
            self.assertNotIn("passwd", json.dumps(out["receipt"]))
            from tests.test_mechanical_verify_dashboard import BASE
            from tests.test_watchdog_metrics_api import _client, _load_plugin_api

            resp = _client(_load_plugin_api("factonio_test_mv_path_hook")).get(f"{BASE}/cards?workstream={WORKSTREAM}")
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("passwd", resp.text)


def _bounded(test: unittest.TestCase, fn: Any, fifo: Any, timeout: float = 10.0) -> Any:
    """Run ``fn`` in a daemon thread; if it is still blocked after ``timeout``, open the FIFO's write end to release
    the blocked reader and fail (so a regression fails fast instead of hanging the suite)."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # surfaced to the test thread below
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(timeout)
        test.fail(f"blocked for {timeout}s on a FIFO snapshot")
    if "error" in box:
        raise box["error"]
    return box.get("value")


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs os.mkfifo")
class TestFifoSnapshotNeverBlocks(unittest.TestCase):
    """A FIFO planted under a canonical 64-hex snapshot name is skipped without blocking: the reader, the real
    ``GET /cards`` route and ``LiveCheckTracker.clear`` all return promptly while regular snapshots still load."""

    TARGET = {"workstream": "t1", "repo": "acme-sample", "repo_slug": "acme-sample", "target_mode": "pr",
              "pr_number": 7, "branch": None, "base_branch": "main", "head_sha": SHA, "ci_policy": "auto",
              "ci_required": False}

    def _fifo_beside_a_valid_snapshot(self) -> Any:
        from factonio.trail.live_progress import live_check_key, live_checks_dir, write_live_check_progress

        write_live_check_progress(_snap(now_iso=_iso(datetime.now(timezone.utc))))
        fifo = live_checks_dir() / f"{live_check_key('t1', 'acme-sample', 'pr', 99)}.json"
        os.mkfifo(fifo)
        return fifo

    def test_reader_skips_a_fifo_and_still_loads_regular_snapshots(self):
        from factonio.trail.live_progress import read_live_check_progress

        with isolated_hermes_home():
            fifo = self._fifo_beside_a_valid_snapshot()
            out = _bounded(self, lambda: read_live_check_progress(["t1"]), fifo)
            self.assertEqual([(g["live"], g["pr_number"]) for g in out["t1"]], [(True, 7)])

    def test_get_cards_returns_promptly_with_a_fifo_snapshot(self):
        with isolated_hermes_home():
            fifo = self._fifo_beside_a_valid_snapshot()
            resp = _bounded(self, lambda: _cards("factonio_test_mv_fifo"), fifo)
            self.assertEqual(resp.status_code, 200)
            gates = resp.json()["workstreams"]["t1"]["mechanical_verifications"]
            self.assertEqual([(g["live"], g["pr_number"]) for g in gates], [(True, 7)])

    def test_tracker_clear_returns_promptly_when_its_snapshot_became_a_fifo(self):
        from factonio.trail.live_progress import LiveCheckTracker, live_checks_dir

        with isolated_hermes_home():
            tracker = LiveCheckTracker.start(**self.TARGET)
            (path,) = live_checks_dir().iterdir()
            path.unlink()
            os.mkfifo(path)
            _bounded(self, tracker.clear, path)
            self.assertTrue(path.is_fifo())  # never unlinked: it is not this tracker's snapshot
            path.unlink()
            tracker.publish()
            tracker.clear()
            self.assertEqual(list(live_checks_dir().iterdir()), [])



# --- remote Merge Gate snapshots (`trail.gate_snapshots`) ----------------------------------------------------------

HEAD = "B" * 40


def _gh_gate(**over: Any) -> dict[str, Any]:
    """An `inspect_pr_gate`-shaped healthy GitHub result."""
    details = [
        {"name": "lint", "status": "pass", "optional": False, "duration_s": 12.5,
         "url": "https://github.com/acme/sample/actions/runs/9"},
        {"name": "build / test", "status": "fail", "optional": False, "duration_s": None, "url": "http://ci/9"},
        {"name": "e2e", "status": "running", "optional": False, "duration_s": None},
        {"name": "deploy", "status": "queued", "optional": False, "duration_s": None},
        {"name": "docs", "status": "skipped", "optional": False, "duration_s": 0},
        {"name": "holdout/s1.py", "status": "pass", "optional": False, "duration_s": 1},
        {"name": "run /home/me/.hermes/x", "status": "pass", "optional": False, "duration_s": 1},
        {"name": "bad\x1bname", "status": "pass", "optional": True, "duration_s": 1},
    ]
    return {"ok": True, "forge": "github", "repo": "acme/sample", "change_id": 7, "pr_number": 7, "state": "OPEN",
            "url": "https://github.com/acme/sample/pull/7", "head_sha": HEAD, "base_branch": "main", "is_draft": False,
            "mergeable": "MERGEABLE", "merge_state_status": "BEHIND", "review_decision": "APPROVED",
            "unresolved_threads": [], "threads_truncated": False, "approval_gates": [], "head_rollup_state": "PENDING",
            "contexts_truncated": False, "blocker_category": "ci_failed", "ready_to_merge": False,
            "checks": {"passed": ["lint"], "failed": ["build / test (failure)"], "pending": ["e2e"]},
            "check_details": details, "error": None, **over}


def _build(gate: dict[str, Any], **over: Any) -> Any:
    from factonio.trail.gate_snapshots import build_gate_snapshot

    kw: dict[str, Any] = {"repo_slug": "acme-sample", "forge": "github", "change_id": 7,
                          "url": "https://github.com/acme/sample/pull/7", "entry_has_required_checks": None,
                          "source": "change_gate", "checked_at": _iso(NOW), **over}
    return build_gate_snapshot(gate, **kw)


class TestGateSnapshotCore(unittest.TestCase):
    def test_build_pairs_counts_with_scrubbed_rows_and_drops_urls_and_errors(self):
        snap = _build(_gh_gate())
        ci = snap["ci"]
        self.assertEqual([c["name"] for c in ci["checks"]], ["lint", "build / test", "e2e", "deploy", "docs",
                                                             "Check name withheld", "Check name withheld",
                                                             "Check name withheld"])
        self.assertEqual((ci["checks_passed"], ci["checks_failed"], ci["checks_pending"], ci["checks_skipped"]),
                         (4, 1, 2, 1))
        self.assertEqual((ci["checks_truncated"], ci["head_rollup_state"]), (False, "PENDING"))
        self.assertEqual(ci["checks"][0], {"name": "lint", "status": "pass", "optional": False, "duration_s": 12.5,
                                           "url": "https://github.com/acme/sample/actions/runs/9"})
        self.assertEqual([c["url"] for c in ci["checks"][1:]], [None] * 7)  # http and missing links are dropped
        self.assertIs(ci["checks"][-1]["optional"], True)
        self.assertEqual((snap["forge_label"], snap["change_ref"], snap["state"], snap["head_sha"]),
                         ("GitHub", "#7", "open", HEAD.lower()))
        self.assertEqual((snap["ok"], snap["error_kind"], snap["checked_at"], snap["last_ok_at"], snap["source"]),
                         (True, None, _iso(NOW), _iso(NOW), "change_gate"))
        self.assertIs(snap["has_required_checks"], True)  # unknown registry value, but the rollup still expects checks
        self.assertEqual(snap["reviews"], {"approved": True, "review_decision": "APPROVED", "unresolved_threads": 0,
                                           "threads_truncated": False, "approval_gates": [], "clear_confirmed": True})
        self.assertEqual(snap["branch"], {"mergeable": True, "merge_state_status": "BEHIND", "conflicts": False,
                                          "behind": True, "draft": False})
        text = json.dumps(snap)
        for leaked in ("holdout", "/home/me", ".hermes", "\x1b", "failure)", "checks_green"):
            self.assertNotIn(leaked, text)

    def test_check_urls_keep_only_clean_https_links(self):
        from factonio.trail.gate_snapshots import public_check_url as url

        self.assertEqual(url("https://ci.example.com/r/1?a=b"), "https://ci.example.com/r/1?a=b")
        for bad in (None, 7, "", " ", "https://", "http://ci/1", "javascript:alert(1)", "HTTPS://ci/1",
                    " https://ci/1", "https://ci/1 x", "https://ci/\x1b1", "https://ci/\u20281", "https://ci/a\x00",
                    "https://ci/holdout/s1.py", "https://ci/" + "a" * 500,
                    "https://ci.example/?path=/home/alice/.hermes/logs/ci.log", "https://ci.example/r?log=~/ci.log"):
            self.assertIsNone(url(bad), bad)

    def test_checks_cap_at_200_with_explicit_truncation(self):
        from factonio.trail.gate_snapshots import MAX_GATE_CHECKS

        many = [{"name": f"c{i}", "status": "pass", "optional": False, "duration_s": None} for i in range(201)]
        snap = _build(_gh_gate(check_details=many))
        self.assertEqual((len(snap["ci"]["checks"]), snap["ci"]["checks_passed"], snap["ci"]["checks_truncated"]),
                         (MAX_GATE_CHECKS, MAX_GATE_CHECKS, True))
        self.assertIs(_build(_gh_gate(contexts_truncated=True))["ci"]["checks_truncated"], True)
        self.assertIs(_build(_gh_gate(check_details=many[:200]))["ci"]["checks_truncated"], False)

    def test_has_required_checks_is_truthful_and_tri_state(self):
        from factonio.trail.gate_snapshots import resolve_has_required_checks as req

        self.assertEqual([req(True, None), req(None, "EXPECTED"), req(False, "PENDING"), req(False, "SUCCESS"),
                          req(False, None), req(None, "SUCCESS"), req(None, None), req("yes", None)],
                         [True, True, True, False, False, None, None, None])

    def test_nullable_reviews_and_branch_stay_unknown_instead_of_guessed(self):
        snap = _build(_gh_gate(review_decision=None, mergeable="UNKNOWN", merge_state_status="UNKNOWN",
                               unresolved_threads=None, approval_gates=["owner approval"]),
                      forge="gitlab", repo_slug="grp-app")
        self.assertEqual(snap["reviews"], {"approved": None, "review_decision": None, "unresolved_threads": None,
                                           "threads_truncated": False, "approval_gates": ["owner approval"],
                                           "clear_confirmed": False})
        self.assertEqual(snap["branch"], {"mergeable": None, "merge_state_status": "UNKNOWN", "conflicts": None,
                                          "behind": None, "draft": False})
        self.assertEqual((snap["forge_label"], snap["change_ref"]), ("GitLab", "!7"))
        dirty = _build(_gh_gate(mergeable="CONFLICTING", merge_state_status="DIRTY", is_draft=True,
                                review_decision="CHANGES_REQUESTED", unresolved_threads=[{"id": "t"}]))
        self.assertEqual((dirty["branch"]["conflicts"], dirty["branch"]["behind"], dirty["branch"]["draft"]),
                         (True, False, True))
        self.assertEqual((dirty["reviews"]["approved"], dirty["reviews"]["unresolved_threads"],
                          dirty["reviews"]["clear_confirmed"]), (False, 1, False))
        drift = _build(_gh_gate(merge_state_status="CLEAN", trunk_drift={"ok": True, "rebase_required": True}))
        self.assertIs(drift["branch"]["behind"], True)
        # GitHub without a required review: no approval to report, but the review state is authoritatively clear.
        clear = _build(_gh_gate(review_decision=None))["reviews"]
        self.assertEqual((clear["approved"], clear["clear_confirmed"]), (None, True))

    def test_error_snapshot_clears_checks_classifies_and_keeps_last_ok_at_and_state(self):
        from factonio.trail.gate_snapshots import classify_gate_error

        previous = _build(_gh_gate(), checked_at=_iso(NOW - timedelta(minutes=5)))
        err = _build({"ok": False, "repo": "acme/sample", "pr_number": 7,
                      "error": "dial tcp: lookup api.github.com at /home/me/.hermes: no such host"}, previous=previous)
        self.assertEqual((err["ok"], err["error_kind"], err["head_sha"], err["state"], err["ready_to_merge"]),
                         (False, "unreachable", None, "open", False))  # a forge outage never erases the state
        self.assertEqual((err["ci"]["checks"], err["ci"]["checks_passed"], err["ci"]["checks_pending"]), ([], 0, 0))
        again = _build({"ok": False, "repo": "acme/sample", "error": "timed out"}, previous=err)
        self.assertEqual((again["state"], again["last_ok_at"]), ("open", previous["checked_at"]))
        merged = _build({"ok": False, "repo": "acme/sample", "error": "x"}, previous={**previous, "state": "merged"})
        self.assertEqual(merged["state"], "merged")
        self.assertEqual((err["checked_at"], err["last_ok_at"]), (_iso(NOW), previous["checked_at"]))
        self.assertNotIn("/home/me", json.dumps(err))
        first = _build({"ok": False, "repo": "acme/sample", "error": "x"})
        self.assertEqual((first["last_ok_at"], first["state"]), (None, None))
        self.assertIsNone(_build({"ok": False, "repo": "acme/sample", "error": "x"}, previous={"state": "OPEN"})["state"])
        self.assertEqual([classify_gate_error(m) for m in (
            "Could not resolve to a PullRequest", "HTTP 401: Bad credentials", "gh api graphql failed: timed out",
            "GraphQL error: weird", None)], ["not_found", "auth", "unreachable", "query_error", "query_error"])

    def test_normalize_fails_closed_on_malformed_identity_and_enums(self):
        from factonio.trail.gate_snapshots import normalize_gate_snapshot

        good = _build(_gh_gate())
        self.assertEqual(normalize_gate_snapshot(good), good)
        bad_cases = {
            "schema_version": 2, "head_sha": "abc123", "change_id": 0, "forge": "local", "error_kind": "unreachable",
            "checked_at": "yesterday", "last_ok_at": True, "source": "cron", "state": "OPEN", "repo": "holdout/x",
            "repo_slug": "Acme/Sample", "url": "javascript:alert(1)", "ok": 1, "ready_to_merge": None,
            "has_required_checks": "yes", "blocker_category": "Bad Category",
        }
        for key, value in bad_cases.items():
            with self.subTest(key=key):
                self.assertIsNone(normalize_gate_snapshot({**good, key: value}))
        self.assertIsNone(normalize_gate_snapshot({**good, "change_id": True}))
        self.assertIsNone(normalize_gate_snapshot({**good, "ci": {**good["ci"], "checks": [{"name": "x"}]}}))
        self.assertIsNone(normalize_gate_snapshot({**good, "ci": {**good["ci"], "checks": [
            {"name": "x", "status": "pass", "optional": False, "duration_s": float("nan")}]}}))
        self.assertIsNone(normalize_gate_snapshot({**good, "ok": False, "error_kind": "auth"}))  # error keeps checks
        self.assertIsNone(normalize_gate_snapshot({**good, "reviews": {**good["reviews"], "unresolved_threads": -1}}))
        self.assertIsNone(normalize_gate_snapshot({**good, "branch": {**good["branch"], "conflicts": "no"}}))
        self.assertIsNone(normalize_gate_snapshot([good]))
        # Counts are always recomputed from the stored rows, never trusted.
        forged = {**good, "ci": {**good["ci"], "checks_passed": 99}}
        self.assertEqual(normalize_gate_snapshot(forged)["ci"]["checks_passed"], 4)

    def test_ttl_is_short_while_pending_errored_or_mismatched_and_long_when_terminal(self):
        from factonio.trail.gate_snapshots import (
            PENDING_TTL_S,
            TERMINAL_TTL_S,
            gate_snapshot_ttl_s,
            is_gate_snapshot_due,
        )

        self.assertEqual((PENDING_TTL_S, TERMINAL_TTL_S), (25, 180))
        done = [{"name": "a", "status": "pass", "optional": False, "duration_s": None}]
        terminal = _build(_gh_gate(check_details=done, head_rollup_state="SUCCESS"))
        self.assertEqual(gate_snapshot_ttl_s(terminal), TERMINAL_TTL_S)
        self.assertEqual(gate_snapshot_ttl_s(terminal, HEAD), TERMINAL_TTL_S)
        self.assertEqual(gate_snapshot_ttl_s(terminal, "c" * 40), PENDING_TTL_S)
        self.assertEqual(gate_snapshot_ttl_s(_build(_gh_gate())), PENDING_TTL_S)
        self.assertEqual(gate_snapshot_ttl_s(_build({"ok": False, "repo": "acme/sample", "error": "x"})), PENDING_TTL_S)
        none_required = _build(_gh_gate(check_details=[], head_rollup_state=None), entry_has_required_checks=False)
        unknown_empty = _build(_gh_gate(check_details=[], head_rollup_state=None))
        self.assertEqual((gate_snapshot_ttl_s(none_required), gate_snapshot_ttl_s(unknown_empty)),
                         (TERMINAL_TTL_S, PENDING_TTL_S))
        self.assertTrue(is_gate_snapshot_due(None, NOW))
        self.assertTrue(is_gate_snapshot_due({**terminal, "checked_at": "bad"}, NOW))
        self.assertFalse(is_gate_snapshot_due(terminal, NOW + timedelta(seconds=179)))
        self.assertTrue(is_gate_snapshot_due(terminal, NOW + timedelta(seconds=180)))
        self.assertTrue(is_gate_snapshot_due(terminal, NOW - timedelta(seconds=1)))  # future-dated fails closed
        self.assertFalse(is_gate_snapshot_due(_build(_gh_gate()), NOW + timedelta(seconds=24)))
        self.assertTrue(is_gate_snapshot_due(_build(_gh_gate()), NOW + timedelta(seconds=25)))

    def test_ready_to_merge_fails_closed_unless_every_prerequisite_is_confirmed(self):
        from factonio.trail.gate_snapshots import normalize_gate_snapshot

        green = {"check_details": [{"name": "a", "status": "pass", "optional": False, "duration_s": None}],
                 "head_rollup_state": "SUCCESS", "merge_state_status": "CLEAN", "ready_to_merge": True,
                 "blocker_category": None}
        self.assertIs(_build(_gh_gate(**green))["ready_to_merge"], True)
        self.assertIs(_build(_gh_gate(**{**green, "review_decision": None}))["ready_to_merge"], True)
        no_checks = {**green, "check_details": [], "head_rollup_state": None}
        self.assertIs(_build(_gh_gate(**no_checks), entry_has_required_checks=False)["ready_to_merge"], True)
        unconfirmed: dict[str, dict[str, Any]] = {
            "mergeable unknown": {"mergeable": "UNKNOWN"}, "mergeable missing": {"mergeable": None},
            "conflicting": {"mergeable": "CONFLICTING"}, "dirty": {"merge_state_status": "DIRTY"},
            "draft": {"is_draft": True}, "no checks, requirement unknown": no_checks,
            "skipped only": {**green, "check_details": [{"name": "a", "status": "skipped", "optional": False}]},
            "failed check": {"check_details": [{"name": "a", "status": "fail", "optional": False}]},
            "pending check": {"check_details": [{"name": "a", "status": "running", "optional": False}]},
            "truncated checks": {"contexts_truncated": True}, "changes requested": {"review_decision": "CHANGES_REQUESTED"},
            "review required": {"review_decision": "REVIEW_REQUIRED"}, "threads unknown": {"unresolved_threads": None},
            "open thread": {"unresolved_threads": [{"id": "t"}]}, "threads truncated": {"threads_truncated": True},
            "approval gate": {"approval_gates": ["owner approval"]},
        }
        for label, over in unconfirmed.items():
            with self.subTest(label):
                self.assertIs(_build(_gh_gate(**{**green, **over}))["ready_to_merge"], False)
        self.assertIs(_build(_gh_gate(**no_checks), entry_has_required_checks=True)["ready_to_merge"], False)
        # GitLab never reports an unconfirmed approval as authoritatively clear.
        gitlab = _build(_gh_gate(**{**no_checks, "review_decision": None, "mergeable": "UNKNOWN"}), forge="gitlab",
                        repo_slug="grp-app")
        self.assertEqual((gitlab["ready_to_merge"], gitlab["has_required_checks"], gitlab["reviews"]["approved"],
                          gitlab["branch"]["mergeable"]), (False, None, None, None))
        self.assertIs(_build(_gh_gate(**green), forge="gitlab", repo_slug="grp-app")["ready_to_merge"], True)
        # A stored file claiming readiness is re-derived on every read.
        self.assertIs(normalize_gate_snapshot({**gitlab, "ready_to_merge": True})["ready_to_merge"], False)

    def test_keys_separate_repositories_and_change_numbers(self):
        from factonio.trail.gate_snapshots import gate_snapshot_key

        keys = {gate_snapshot_key(slug, n) for slug in ("acme-api", "acme-web") for n in (1, 2)}
        self.assertEqual(len(keys), 4)
        self.assertEqual(gate_snapshot_key("acme/api", 1), gate_snapshot_key("acme-api", 1))
        self.assertEqual([gate_snapshot_key(*bad) for bad in (("", 1), ("a", 0), ("a", True), ("a", "1"))],
                         [None] * 4)


class TestGateSnapshotFiles(unittest.TestCase):
    def test_write_read_roundtrip_dedupes_targets_and_reads_never_create_the_directory(self):
        from factonio.trail import read_gate_snapshots_for_targets, write_gate_snapshot
        from factonio.trail.gate_snapshots import gate_snapshots_dir, read_gate_snapshot

        with isolated_hermes_home():
            target = {"repo_slug": "acme-sample", "change_id": 7}
            self.assertEqual(read_gate_snapshots_for_targets([target]), [])
            self.assertIsNone(read_gate_snapshot("acme-sample", 7))
            self.assertFalse(gate_snapshots_dir().exists())
            path = write_gate_snapshot(_build(_gh_gate()))
            other = write_gate_snapshot(_build(_gh_gate(), repo_slug="acme-web", change_id=8))
            self.assertEqual(sorted(gate_snapshots_dir().iterdir()), sorted([path, other]))
            self.assertEqual(oct(gate_snapshots_dir().stat().st_mode & 0o777), "0o700")
            out = read_gate_snapshots_for_targets([target, {"repo_slug": "acme/sample", "change_id": 7}, None,
                                                    {"repo_slug": "acme-web", "change_id": 8},
                                                    {"repo_slug": "acme-web", "change_id": 9}])
            self.assertEqual([(s["repo_slug"], s["change_id"]) for s in out], [("acme-sample", 7), ("acme-web", 8)])
            self.assertEqual(read_gate_snapshot("acme-sample", 7)["head_sha"], HEAD.lower())
            with self.assertRaises(ValueError):
                write_gate_snapshot({**_build(_gh_gate()), "head_sha": "zz"})

    def test_reads_fail_closed_on_irregular_files_and_symlinked_directories(self):
        from factonio.trail import read_gate_snapshots_for_targets, write_gate_snapshot
        from factonio.trail.gate_snapshots import gate_snapshot_key, gate_snapshots_dir

        with isolated_hermes_home() as home:
            path = write_gate_snapshot(_build(_gh_gate()))
            d = gate_snapshots_dir()
            payload = path.read_text(encoding="utf-8")
            targets = [{"repo_slug": "acme-sample", "change_id": n} for n in (7, 8, 9, 10, 11)]
            (d / f"{gate_snapshot_key('acme-sample', 8)}.json").write_text("{", encoding="utf-8")
            (d / f"{gate_snapshot_key('acme-sample', 9)}.json").write_text(payload, encoding="utf-8")  # misnamed
            outside = home / "outside.json"
            outside.write_text(payload.replace('"change_id": 7', '"change_id": 10'), encoding="utf-8")
            os.symlink(outside, d / f"{gate_snapshot_key('acme-sample', 10)}.json")
            os.mkfifo(d / f"{gate_snapshot_key('acme-sample', 11)}.json")
            self.assertEqual([s["change_id"] for s in read_gate_snapshots_for_targets(targets)], [7])
            # A tainted name written straight to disk is withheld on read, never echoed.
            tainted = json.loads(payload)
            tainted["ci"]["checks"][0]["name"] = "holdout/scenario-01"
            path.write_text(json.dumps(tainted), encoding="utf-8")
            self.assertEqual(read_gate_snapshots_for_targets(targets[:1])[0]["ci"]["checks"][0]["name"],
                             "Check name withheld")
            moved = home / "real-pr-gates"
            os.rename(d, moved)
            os.symlink(moved, d)
            self.assertEqual(read_gate_snapshots_for_targets(targets), [])
            with self.assertRaises(OSError):
                write_gate_snapshot(_build(_gh_gate()))

    def test_capture_is_best_effort_skips_the_local_forge_and_keeps_last_ok_at(self):
        from factonio.trail import capture_gate_snapshot, read_gate_snapshot
        from factonio.trail.gate_snapshots import gate_snapshots_dir

        with isolated_hermes_home():
            self.assertIsNone(capture_gate_snapshot(_gh_gate(), repo_slug="acme-sample", forge="local", change_id=7))
            self.assertIsNone(capture_gate_snapshot(_gh_gate(), repo_slug="acme-sample", forge="github", change_id=0))
            self.assertIsNone(capture_gate_snapshot("nope", repo_slug="acme-sample", forge="github", change_id=7))
            self.assertFalse(gate_snapshots_dir().exists())
            ok = capture_gate_snapshot(_gh_gate(), repo_slug="acme-sample", forge="github", change_id=7, now=NOW,
                                       source="mechanical_verify")
            self.assertEqual((ok["source"], ok["last_ok_at"]), ("mechanical_verify", _iso(NOW)))
            later = NOW + timedelta(minutes=1)
            err = capture_gate_snapshot({"ok": False, "repo": "acme/sample", "error": "HTTP 403"},
                                        repo_slug="acme-sample", forge="github", change_id=7, now=later)
            self.assertEqual((err["error_kind"], err["last_ok_at"], err["checked_at"]), ("auth", _iso(NOW), _iso(later)))
            self.assertEqual(read_gate_snapshot("acme-sample", 7), err)
            with mock.patch("factonio.trail.gate_snapshots.atomic_write_json", side_effect=OSError("disk full")):
                self.assertIsNone(capture_gate_snapshot(_gh_gate(), repo_slug="acme-sample", forge="github",
                                                        change_id=7))


if __name__ == "__main__":
    unittest.main()
